"""OpenAI 兼容 / 演示用 Mock 的流式调用层（Gemini 原生通道已移除）。"""
from __future__ import annotations

import asyncio
import json
import random
import re
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable

import httpx


class LLMError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


@dataclass
class Chunk:
    kind: str  # thought | text
    text: str


_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"


def _held_tail(text: str, tag: str) -> int:
    """text 末尾属于 tag 前缀的字符数（被 SSE 切断的半个标签，先扣住别吐）。"""
    for size in range(min(len(tag) - 1, len(text)), 0, -1):
        if text.endswith(tag[:size]):
            return size
    return 0


class ThinkStreamSplitter:
    """把内联的 <think>…</think> 从正文流里切出来，分别当 thought / text 输出。

    MiniMax-M3 不返回 reasoning_content，思考直接内联在 content 里。标签本身可能被
    SSE 分块切断（"<thi" + "nk>"），所以标签两侧都留一个半标签尾巴，等下一块再判断。
    """

    def __init__(self) -> None:
        self._buf = ""
        self._in_think = False

    def feed(self, text: str) -> list[Chunk]:
        self._buf += text
        out: list[Chunk] = []
        while self._buf:
            tag = _THINK_CLOSE if self._in_think else _THINK_OPEN
            idx = self._buf.find(tag)
            if idx < 0:
                keep = _held_tail(self._buf, tag)
                cut = len(self._buf) - keep
                head, self._buf = self._buf[:cut], self._buf[cut:]
                if head:
                    out.append(Chunk("thought" if self._in_think else "text", head))
                break
            if idx:
                out.append(Chunk("thought" if self._in_think else "text", self._buf[:idx]))
            self._buf = self._buf[idx + len(tag):]
            self._in_think = not self._in_think
        return out

    def flush(self) -> list[Chunk]:
        """流结束时吐出扣住的那几个字符（正常情况只有半标签以内的残留）。"""
        rest, self._buf = self._buf, ""
        return [Chunk("thought" if self._in_think else "text", rest)] if rest else []


class LLMClient:
    """按 config.llm.provider 分派；未配置 key 时抛 LLMError。"""

    def __init__(self, cfg_getter: Callable[[], dict[str, Any]]):
        self._cfg = cfg_getter

    # ---------------- 公共 ----------------
    async def stream(
        self,
        system: str,
        contents: list[dict],
        *,
        max_output: int | None = None,
        temperature: float | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> AsyncIterator[Chunk]:
        cfg = self._cfg()["llm"]
        provider = (cfg.get("provider") or "openai").lower()
        if provider == "mock":
            async for chunk in MockLLM(cfg).stream(system, contents, max_output=max_output or 2048):
                yield chunk
            return
        if provider != "openai":
            raise LLMError(f"不支持的协议: {provider}（只剩 OpenAI 兼容 / Mock）")
        if not cfg.get("api_key"):
            raise LLMError("尚未配置模型 API Key（设置 → 模型）")
        effort = reasoning_effort if reasoning_effort is not None else cfg.get("reasoning_effort")
        async for chunk in self._stream_openai(cfg, system, contents, max_output, temperature, model, effort):
            yield chunk

    async def complete(
        self,
        system: str,
        prompt: str,
        *,
        max_output: int = 1024,
        temperature: float = 0.4,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> str:
        """一次性生成（记忆打分 / 复评 / 检索式改写等后台任务）。

        默认沿用配置里的 reasoning_effort（当前 low）；MiniMax-M3.1-Flash
        不允许 none，传 none 会直接 400。
        """
        parts: list[str] = []
        async for chunk in self.stream(
            system,
            [{"role": "user", "content": [{"type": "text", "text": prompt}]}],
            max_output=max_output,
            temperature=temperature,
            model=model,
            reasoning_effort=reasoning_effort,
        ):
            if chunk.kind == "text":
                parts.append(chunk.text)
        return "".join(parts).strip()

    # ---------------- OpenAI 兼容 ----------------
    async def _stream_openai(
        self,
        cfg: dict,
        system: str,
        contents: list[dict],
        max_output: int | None,
        temperature: float | None,
        model: str | None,
        reasoning_effort: str | None = None,
    ) -> AsyncIterator[Chunk]:
        base = (cfg.get("base_url") or "").rstrip("/")
        url = f"{base}/chat/completions"
        messages = [{"role": "system", "content": system}] + _wire_messages(contents)
        body = {
            "model": model or cfg["model"],
            "messages": messages,
            "stream": True,
            "max_tokens": int(max_output or cfg.get("max_output_tokens") or 2048),
            "temperature": float(temperature if temperature is not None else cfg.get("temperature", 0.9)),
        }
        if reasoning_effort:
            body["reasoning_effort"] = reasoning_effort
        extra = cfg.get("extra_body") or {}
        if isinstance(extra, dict):
            body.update(extra)
        # 百炼要求 max_completion_tokens 严格大于 thinking_budget，
        # 否则整条请求直接 400（"max_completion_tokens [64] must be greater than thinking_budget [150]"）。
        # 后台小调用（记忆改写 / 设置页测试）只要几十个 token，这里替它把上限抬到预算之上。
        budget = body.get("thinking_budget")
        if isinstance(budget, int) and not isinstance(budget, bool) and body.get("max_tokens", 0) <= budget:
            body["max_tokens"] = budget + 128
        attempt = 0
        while True:
            emitted = False
            try:
                headers = {"Authorization": f"Bearer {cfg['api_key']}"}
                splitter = ThinkStreamSplitter()
                async with httpx.AsyncClient(timeout=httpx.Timeout(180, connect=20), proxy=cfg.get("proxy") or None, trust_env=False) as client:
                    async with client.stream("POST", url, json=body, headers=headers) as resp:
                        if resp.status_code != 200:
                            raw = (await resp.aread()).decode("utf-8", "replace")
                            raise LLMError(
                                f"LLM {resp.status_code}: {raw[:400]}",
                                resp.status_code,
                                resp.status_code in (429, 500, 502, 503, 504),
                            )
                        async for line in resp.aiter_lines():
                            if not line.startswith("data:"):
                                continue
                            payload = line[5:].strip()
                            if payload == "[DONE]":
                                break
                            try:
                                data = json.loads(payload)
                            except json.JSONDecodeError:
                                continue
                            for choice in data.get("choices", []):
                                delta = choice.get("delta") or {}
                                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                                if reasoning:
                                    emitted = True
                                    yield Chunk("thought", reasoning)
                                content = delta.get("content")
                                if content:
                                    emitted = True
                                    for piece in splitter.feed(content):
                                        yield piece
                        for piece in splitter.flush():
                            yield piece
                return
            except LLMError as exc:
                attempt += 1
                if exc.retryable and not emitted and attempt <= 2:
                    await asyncio.sleep(1.0 * attempt)
                    continue
                raise
            except (httpx.HTTPError, asyncio.TimeoutError) as exc:
                attempt += 1
                if not emitted and attempt <= 2:
                    await asyncio.sleep(1.0 * attempt)
                    continue
                raise LLMError(f"网络错误: {exc}", None, True) from exc


# ---------------- 格式转换 ----------------
# 内层统一是原生 OpenAI 的 content 数组：
#   {"role": "user"|"assistant", "content": str | [
#       {"type": "text", "text": ...},
#       {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,..."}},
#       {"type": "video_url", "video_url": {"url": "https://..."}},   # DashScope 扩展
#   ]}
# OpenAI 兼容通道直接发这个结构。
# 没有 input_audio：实测对话模型不接收音频（payload 里带了等于白传），语音只走占位文字。


def _parts_of(item: dict) -> list[dict]:
    """把一条 message 的 content 统一成 part 列表（容忍纯字符串写法）。"""
    content = item.get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    return [part for part in (content or []) if isinstance(part, dict)]


def _wire_messages(contents: list[dict]) -> list[dict]:
    """原样交给 OpenAI 兼容端点。纯文字消息塌回字符串，和各家端点最兼容。"""
    out = []
    for item in contents:
        parts = _parts_of(item)
        if not parts:
            continue
        media = [part for part in parts if part.get("type") != "text"]
        texts = [part.get("text") or "" for part in parts if part.get("type") == "text"]
        texts = [text for text in texts if text]
        if not media:
            if texts:
                out.append({"role": item["role"], "content": "\n".join(texts)})
            continue
        # 有些兼容端点会拒掉空的 text part，没文字时干脆不塞
        head = [{"type": "text", "text": "\n".join(texts)}] if texts else []
        out.append({"role": item["role"], "content": head + media})
    return out



# ---------------- Mock（--demo / 无 Key 时的手动演示） ----------------
MOCK_REPLIES = [
    "刚下课回来，路上买了杯热美式，差点被风吹洒。",
    "这个点还在忙？我以为你早睡了。",
    "你说的那个事我记着呢，就是一时想不起来细节了。",
    "嗯……那你后来怎么处理的？",
]


class MockLLM:
    """用于无 Key 演示：模拟原生思考 + 标签协议输出。"""

    def __init__(self, cfg: dict | None = None):
        self.cfg = cfg or {}

    async def stream(self, system: str, contents: list[dict], max_output: int = 2048, **_: Any) -> AsyncIterator[Chunk]:
        heartbeat = "本轮是心跳时刻" in (system or "")
        user_text = ""
        for item in reversed(contents):
            if item.get("role") in ("user", "assistant"):
                for part in _parts_of(item):
                    if part.get("type") == "text" and part.get("text"):
                        user_text += part["text"]
                break
        user_text = re.sub(r"<[^>]+>", "", user_text)
        snippet = user_text.strip().splitlines()[-1][:40] if user_text.strip() else ""

        if heartbeat:
            # 演示模式：大多数时候沉默，偶尔主动说一句
            if random.random() < 0.65:
                thought = "这会儿没什么特别想说的，对方也没在等我，先不打扰。"
                text = "<skip/>"
            else:
                thought = "刚看完小说的结局，想起之前跟这个人聊过这本书，可以顺口说一句。"
                text = "<proactive><reply>那本推理小说我看完了，凶手居然真是最不起眼的那个</reply></proactive>"
        else:
            thought = (
                f"对方说的是「{snippet}」，语气挺放松的，不像有事。"
                "我这边刚上完课，先接着这个话头随口聊两句，别显得太刻意。"
            )
            reply = random.choice(MOCK_REPLIES)
            if snippet:
                reply = f"说到「{snippet[:12]}」，{reply}"
            text = (
                f"<action><reply>好</reply></action>"
                f"<reply>{reply}\n那你呢，今天过得怎么样？</reply>"
            )
        for ch in thought:
            yield Chunk("thought", ch)
            await asyncio.sleep(0.004)
        for ch in text:
            yield Chunk("text", ch)
            await asyncio.sleep(0.002)
