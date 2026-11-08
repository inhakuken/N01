# -*- coding: utf-8 -*-
"""llm.py — LLM 协议 + DeepSeek 实现 + 按句切分。

只用 urllib 打 SSE：少一个依赖，也方便一眼看出卡在哪一层。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Callable, Protocol

from .config import LLMConfig


class LLMError(RuntimeError):
    pass


class LLM(Protocol):
    name: str

    def stream(self, messages: list[dict],
               on_delta: Callable[[str], None] | None = None) -> str: ...


class DeepSeekLLM:
    """DeepSeek 是 OpenAI 兼容接口，换 base_url + model 就能接别家。"""

    name = "deepseek"

    def __init__(self, cfg: LLMConfig):
        self.cfg = cfg

    def stream(self, messages: list[dict],
               on_delta: Callable[[str], None] | None = None) -> str:
        if not self.cfg.api_key:
            raise LLMError("缺少 LLM api_key（N01/config.json 的 api_key）")

        body = json.dumps({
            "model": self.cfg.model,
            "messages": messages,
            "stream": True,
            "temperature": self.cfg.temperature,
            "max_tokens": self.cfg.max_tokens,
        }).encode("utf-8")

        req = urllib.request.Request(
            self.cfg.base_url.rstrip("/") + "/chat/completions",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + self.cfg.api_key,
                "Accept": "text/event-stream",
            },
            method="POST",
        )

        out: list[str] = []
        try:
            resp = urllib.request.urlopen(req, timeout=self.cfg.timeout)
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            raise LLMError(f"HTTP {e.code}: {detail}") from e
        except Exception as e:                           # noqa: BLE001
            raise LLMError(f"{type(e).__name__}: {e}") from e

        with resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    obj = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                choices = obj.get("choices") or []
                if not choices:
                    continue
                delta = (choices[0].get("delta") or {}).get("content")
                if delta:
                    out.append(delta)
                    if on_delta:
                        on_delta(delta)
        return "".join(out)


# ---------------------------------------------------------------- 按句切分

_SENT_END = "。！？!?；;\n"
_SOFT_END = "，,、"


class SentenceSplitter:
    """流式 delta → 一句一句。

    句末标点立刻切；攒到 soft_max 遇逗号也切；到 hard_max 硬切兜底。
    """

    def __init__(self, soft_max: int = 18, hard_max: int = 40):
        self.soft_max = soft_max
        self.hard_max = hard_max
        self.buf = ""

    def push(self, delta: str) -> list[str]:
        self.buf += delta
        out: list[str] = []
        while True:
            cut = self._find_cut()
            if cut < 0:
                break
            piece = self.buf[:cut].strip()
            self.buf = self.buf[cut:]
            if piece and piece.strip("，,、。！？；; \n"):
                out.append(piece)
        return out

    def _find_cut(self) -> int:
        for i, ch in enumerate(self.buf):
            if ch in _SENT_END:
                return i + 1
        n = len(self.buf)
        if n >= self.soft_max:
            for i in range(n - 1, -1, -1):
                if self.buf[i] in _SOFT_END:
                    return i + 1
        if n >= self.hard_max:
            return self.hard_max
        return -1

    def flush(self) -> str:
        rest = self.buf.strip()
        self.buf = ""
        return rest


# ---------------------------------------------------------------- 打点

class Timer:
    def __init__(self):
        self.t0 = time.monotonic()
        self.marks: list[tuple[str, float]] = []

    def mark(self, name: str) -> float:
        dt = (time.monotonic() - self.t0) * 1000
        self.marks.append((name, dt))
        return dt

    def report(self) -> dict:
        return {name: round(dt, 1) for name, dt in self.marks}
