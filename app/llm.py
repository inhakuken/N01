"""llm.py — DeepSeek 客户端。只用标准库，方便打包。

对外两个方法：
    chat(messages)          -> str            一次性返回
    chat_stream(messages)   -> Iterator[str]  逐段返回

换模型/换网关只改 config，不动调用方。
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request


class LLMError(RuntimeError):
    pass

class CancelToken:
    """取消一次流式请求：停止本地等待，并尽量关掉远端连接。"""

    def __init__(self):
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._resp = None

    def is_set(self) -> bool:
        return self._event.is_set()

    def wait(self, timeout: float) -> bool:
        return self._event.wait(timeout)

    def cancel(self) -> None:
        self._event.set()
        with self._lock:
            resp = self._resp
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass

    def bind(self, resp) -> None:
        with self._lock:
            self._resp = resp
            cancelled = self._event.is_set()
        if cancelled:
            try:
                resp.close()
            except Exception:
                pass

    def unbind(self) -> None:
        with self._lock:
            self._resp = None



class DeepSeekClient:
    def __init__(self, api_key: str, base_url: str = "https://api.deepseek.com",
                 model: str = "deepseek-chat", timeout: int = 120):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout

    def _request(self, payload: dict):
        req = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.api_key}"},
            method="POST",
        )
        try:
            return urllib.request.urlopen(req, timeout=self.timeout)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            raise LLMError(f"HTTP {e.code}: {body}") from e
        except urllib.error.URLError as e:
            raise LLMError(f"连不上 {self.base_url}：{e.reason}") from e

    def chat(self, messages: list[dict], temperature: float = 1.0,
             max_tokens: int = 800) -> str:
        payload = {"model": self.model, "messages": messages,
                   "temperature": temperature, "max_tokens": max_tokens,
                   "stream": False}
        with self._request(payload) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        try:
            return body["choices"][0]["message"]["content"]
        except (KeyError, IndexError) as e:
            raise LLMError(f"返回格式异常：{body}") from e

    def chat_stream_ex(self, messages: list[dict], tools: list[dict], sink: dict,
                       temperature: float = 1.0, max_tokens: int = 800,
                       tool_choice: str = "auto", cancel: CancelToken | None = None):
        """流式 + 工具。内容逐段 yield，工具调用写进 sink["tool_calls"]。

        sink 用来带回结束时的状态，因为生成器没法方便地返回值。
        """
        payload = {"model": self.model, "messages": messages,
                   "temperature": temperature, "max_tokens": max_tokens,
                   "stream": True, "tools": tools, "tool_choice": tool_choice}
        calls: dict[int, dict] = {}

        with self._request(payload) as resp:
            if cancel is not None:
                cancel.bind(resp)
            try:
                for raw in resp:
                    if cancel is not None and cancel.is_set():
                        break
                    line = raw.decode("utf-8", "replace").strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    choices = obj.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}

                    chunk = delta.get("content")
                    if chunk:
                        yield chunk

                    for tc in delta.get("tool_calls") or []:
                        i = tc.get("index", 0)
                        slot = calls.setdefault(i, {"id": "", "name": "", "arguments": ""})
                        if tc.get("id"):
                            slot["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            slot["name"] = fn["name"]
                        if fn.get("arguments"):
                            slot["arguments"] += fn["arguments"]
            finally:
                if cancel is not None:
                    cancel.unbind()

        if calls:
            sink["tool_calls"] = [
                {"id": v["id"] or f"call_{i}", "type": "function",
                 "function": {"name": v["name"], "arguments": v["arguments"]}}
                for i, v in sorted(calls.items())
            ]

    def chat_stream(self, messages: list[dict], temperature: float = 1.0,
                    max_tokens: int = 800, cancel: CancelToken | None = None):
        payload = {"model": self.model, "messages": messages,
                   "temperature": temperature, "max_tokens": max_tokens,
                   "stream": True}
        with self._request(payload) as resp:
            if cancel is not None:
                cancel.bind(resp)
            try:
                for raw in resp:
                    if cancel is not None and cancel.is_set():
                        break
                    line = raw.decode("utf-8", "replace").strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    choices = obj.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    chunk = delta.get("content")
                    if chunk:
                        yield chunk
            finally:
                if cancel is not None:
                    cancel.unbind()

class MultiClient:
    """按顺序试模型：优先的没返回，就换下一个。

    「没返回」包括：连不上、超时、HTTP 报错、一个字都没吐。
    已经吐了一半再出错就不换 —— 那半段已经送到用户眼前了，重来只会重复。
    """

    def __init__(self, providers: list[dict], timeout: int = 120):
        self.providers = list(providers or [])
        self.timeout = timeout
        self.failed: list[str] = []      # 最近一轮里谁失败了（调试用）

    # ---------------------------------------------------------------- 内部

    def _client(self, p: dict) -> DeepSeekClient:
        return DeepSeekClient(p["api_key"], p["base_url"], p["model"],
                              timeout=self.timeout)

    def has_models(self) -> bool:
        return bool(self.providers)

    def __getattr__(self, name):
        # 外面偶尔会读 client.model 之类，给个不炸的兜底
        if name == "model":
            return self.providers[0]["model"] if self.providers else ""
        raise AttributeError(name)

    # ---------------------------------------------------------------- 三种调用

    @staticmethod
    def _mt(p: dict, default: int) -> int:
        """这个模型自己的 token 预算（思考型模型要留够，不然正文一个字都出不来）。"""
        try:
            return int(p.get("max_tokens") or default)
        except (TypeError, ValueError):
            return default

    def chat(self, messages: list[dict], temperature: float = 1.0,
             max_tokens: int = 800) -> str:
        last: Exception | None = None
        self.failed = []
        for p in self.providers:
            try:
                text = self._client(p).chat(messages, temperature=temperature,
                                            max_tokens=self._mt(p, max_tokens))
                if (text or "").strip():
                    return text
                last = LLMError(f"{p['label']} 返回了空内容")
            except Exception as e:      # noqa: BLE001 —— 换下一个，别在这里断
                last = e
            self.failed.append(str(p.get("label") or p.get("id") or "?"))
        raise last or LLMError("没有可用的模型（检查 config.json 的 models）")

    def chat_stream(self, messages: list[dict], temperature: float = 1.0,
                    max_tokens: int = 800, cancel: CancelToken | None = None):
        last: Exception | None = None
        self.failed = []
        for p in self.providers:
            if cancel is not None and cancel.is_set():
                return                  # 已经取消了，交给上层收尾
            got = 0
            try:
                for chunk in self._client(p).chat_stream(
                        messages, temperature=temperature,
                        max_tokens=self._mt(p, max_tokens), cancel=cancel):
                    if chunk:
                        got += len(chunk)
                        yield chunk
                if got:
                    return
                last = LLMError(f"{p['label']} 一个字都没吐")
            except Exception as e:      # noqa: BLE001
                last = e
                if got:                 # 已经吐过内容，不能换模型重来
                    raise
            self.failed.append(str(p.get("label") or p.get("id") or "?"))
        raise last or LLMError("没有可用的模型")

    def chat_stream_ex(self, messages: list[dict], tools: list[dict], sink: dict,
                       temperature: float = 1.0, max_tokens: int = 800,
                       tool_choice: str = "auto",
                       cancel: CancelToken | None = None):
        last: Exception | None = None
        self.failed = []
        for p in self.providers:
            sink.pop("tool_calls", None)
            got = 0
            try:
                for chunk in self._client(p).chat_stream_ex(
                        messages, tools, sink, temperature=temperature,
                        max_tokens=self._mt(p, max_tokens), tool_choice=tool_choice,
                        cancel=cancel):
                    if chunk:
                        got += len(chunk)
                        yield chunk
                if got or sink.get("tool_calls"):
                    return
                last = LLMError(f"{p['label']} 一个字都没吐")
            except Exception as e:      # noqa: BLE001
                last = e
                if got:
                    raise
            sink.pop("tool_calls", None)
            self.failed.append(str(p.get("label") or p.get("id") or "?"))
        raise last or LLMError("没有可用的模型")
