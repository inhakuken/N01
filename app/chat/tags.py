"""统一输出标签协议的流式解析器。

必须做"半标签缓冲"：标签可能被 SSE 分块切开，逐块 replace 会漏字或误发。
解析结果同时服务三处：QQ 发送、落盘流水、Web 实时旁观。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_NAME_RE = re.compile(r"/?\s*([A-Za-z_]+)")

_TAGS = {
    "action", "reply", "voice", "skip", "proactive",
    "think", "aside", "心里话", "ignore",  # ignore = 这一轮真的不想理
}


@dataclass
class ParsedReply:
    reply_text: str = ""
    outside_text: str = ""
    voice: str | None = None
    aside: str | None = None
    skipped: bool = False
    ignored: bool = False
    proactive: bool = False
    saw_reply: bool = False
    saw_action: bool = False
    missing_reply_tag: bool = False
    unknown_tags: list[str] = field(default_factory=list)

    def bubbles(self) -> list[str]:
        text = self.reply_text if self.saw_reply else self.outside_text
        return [line.strip() for line in text.splitlines() if line.strip()]


class TagStreamParser:
    def __init__(self) -> None:
        self._buf = ""
        self._in_action = False
        self._in_think = False
        self._in_aside = False
        self._in_reply = False
        self._in_voice = False
        self._reply: list[str] = []
        self._voice: list[str] = []
        self._aside: list[str] = []
        self._outside: list[str] = []
        self.result = ParsedReply()

    # ---------------- 对外 ----------------
    def feed(self, chunk: str) -> list[str]:
        """喂入一段文本，返回可安全输出的正文片段（供抢发）。"""
        self._buf += chunk
        emitted: list[str] = []
        while True:
            idx = self._buf.find("<")
            if idx < 0:
                emitted.extend(self._take(self._buf))
                self._buf = ""
                break
            if idx > 0:
                emitted.extend(self._take(self._buf[:idx]))
                self._buf = self._buf[idx:]
            end = self._buf.find(">")
            if end < 0:
                if len(self._buf) > 64:  # 不像标签，当正文吐出
                    emitted.extend(self._take(self._buf))
                    self._buf = ""
                break
            tag = self._buf[: end + 1]
            self._buf = self._buf[end + 1 :]
            self._handle_tag(tag)
        return emitted

    def flush(self) -> ParsedReply:
        if self._buf:
            self._take(self._buf)
            self._buf = ""
        res = self.result
        res.reply_text = "".join(self._reply)
        res.outside_text = "".join(self._outside)
        if not res.saw_reply:
            res.missing_reply_tag = True
            # 没有 <reply> 时把 reply 外的正文当作兜底正文
            if res.outside_text.strip():
                res.reply_text = res.outside_text
                res.saw_reply = True
        voice = "".join(self._voice).strip()
        res.voice = voice or None
        aside = "".join(self._aside).strip()
        res.aside = aside or None
        return res

    # ---------------- 内部 ----------------
    def _take(self, text: str) -> list[str]:
        if not text:
            return []
        if self._in_action or self._in_think:
            return []
        if self._in_aside:
            self._aside.append(text)
            return []
        if self._in_voice:
            self._voice.append(text)
            return []
        if self._in_reply:
            self._reply.append(text)
            return [text]
        self._outside.append(text)
        return [text]

    def _handle_tag(self, tag: str) -> None:
        inner = tag[1:-1]
        match = _NAME_RE.match(inner)
        if not match:
            self.result.unknown_tags.append(tag[:24])
            return
        base = match.group(1).lower()
        closing = inner.strip().startswith("/")
        self_closing = inner.rstrip().endswith("/")
        if base not in _TAGS:
            self.result.unknown_tags.append(tag[:24])
            return
        if base == "action":
            self._in_action = not closing
            self.result.saw_action = True
        elif base == "think":
            self._in_think = not closing
        elif base in ("aside", "心里话"):
            self._in_aside = not closing
        elif base == "reply":
            self._in_reply = not closing
            if not closing:
                self.result.saw_reply = True
        elif base == "voice":
            self._in_voice = not closing
        elif base == "skip":
            self.result.skipped = True
        elif base == "ignore":
            self.result.ignored = True
        elif base == "proactive":
            self.result.proactive = not (closing or self_closing)


