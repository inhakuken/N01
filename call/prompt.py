# -*- coding: utf-8 -*-
"""prompt.py — 端到端通话的 instructions 拼装。

只管"把几块文字接起来"：
    人格 → 看法 → 说话 → 记忆 → 附加 → 电话提示

记忆不在这里算，交给 `call.voicemem`（语音专用的记忆桶）：
    voicemem.memory_block(engine, uid, profile)

人设/看法/说话/附加 默认读 系统提示词/独立端到端/ 下的同名文件，
没有就回退到主提示词。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Callable, Protocol

from .history import call_block
from .voicemem import memory_block

N01_ROOT = Path(__file__).resolve().parent.parent
END_DIR = N01_ROOT / "系统提示词" / "独立端到端"


def _override(name: str) -> str:
    """系统提示词/独立端到端/ 里的同名文件，有正文就覆盖默认。

    文件开头的 `<!-- ... -->` 是给自己看的说明，不算正文——
    剥掉之后还剩东西才算"填了"。
    """
    p = END_DIR / name
    try:
        if not p.is_file():
            return ""
        text = p.read_text(encoding="utf-8")
        text = re.sub(r"<!--.*?-->", "", text, flags=re.S).strip()
        return text
    except Exception:                                    # noqa: BLE001
        return ""


Messages = list[dict]
PromptFn = Callable[[str, Messages], Messages]

PHONE_NOTE = "（现在在打电话，句子比平时更短一些。）"

# 这些章节是"看图/发表情"用的，电话里没有画面，去掉
_DROP_SECTIONS = ("表情和图片", "看图或者视频")


class _EngineLike(Protocol):
    prompts: object

    def _build_messages(self, query: str, uid: str, profile: dict | None = ...,
                        images=None, real_media: bool = ...,
                        idle: bool = ...): ...

    def _sticker_block(self) -> str: ...


def _strip_media(engine, msgs: list[dict]) -> None:
    """从 system 里摘掉媒体与表情包相关的段落。"""
    try:
        for name in _DROP_SECTIONS:
            sec = engine.prompts.get_section("提示_媒体.md", name)
            if sec:
                for m in msgs:
                    if m.get("role") == "system" and sec in str(m.get("content")):
                        m["content"] = str(m["content"]).replace(sec, "").strip()
    except Exception:                                    # noqa: BLE001
        pass

    try:
        block = engine._sticker_block()          # 清单整段，含模板
        if block:
            for m in msgs:
                if m.get("role") == "system" and block in str(m.get("content")):
                    m["content"] = str(m["content"]).replace(block, "").strip()
    except Exception:                                    # noqa: BLE001
        pass


def make_prompt_fn(engine: _EngineLike, uid: str,
                   profile: dict | None = None,
                   call_history: int = 20) -> PromptFn:
    """级联模式用：(user_text, history) -> messages。"""

    def build(user_text: str, history: Messages) -> Messages:
        built = engine._build_messages(user_text, uid, profile)
        # _build_messages 返回 (messages, candidates)
        msgs = list(built[0] if isinstance(built, tuple) else built)
        if not msgs:
            return [{"role": "user", "content": user_text}]

        _strip_media(engine, msgs)

        head, last = msgs[:-1], msgs[-1]
        if history:
            head = head + list(history[-call_history:])
        # 之前电话里说过的，单独一段，标明来源
        try:
            calls = call_block()
        except Exception:                                # noqa: BLE001
            calls = ""
        if calls:
            head = head + [{"role": "system", "content": calls}]
        return head + [{"role": "system", "content": PHONE_NOTE}, last]

    return build


def make_instructions(engine, uid: str, profile: dict | None = None) -> str:
    """端到端模型只吃一段 instructions。

    顺序：人格 → 看法 → 说话 → 记忆 → 附加 → 电话提示。
    记忆由 call.voicemem 提供（更早只给要点，最近几天给原话）。
    """
    base = _override("人格.md")
    if not base:
        try:
            from app import persona
            base = persona.compose(engine.cfg, uid, profile) or ""
        except Exception:                                # noqa: BLE001
            base = ""

    rules: dict = {}
    try:
        rules = engine.prompts.get_sections("提示_规则.md") or {}
    except Exception:                                    # noqa: BLE001
        rules = {}

    style = _override("说话.md") or str(rules.get("说话", "") or "")
    views = _override("看法.md") or str(rules.get("看法", "") or "")
    extra = _override("附加.md")

    memory = ""
    try:
        memory = memory_block(engine, uid, profile)
    except Exception:                                    # noqa: BLE001
        memory = ""

    parts = [
        base,
        views,
        style,
        memory.strip(),
        extra,
        PHONE_NOTE,
    ]
    return "\n\n".join(p for p in parts if p and p.strip())
