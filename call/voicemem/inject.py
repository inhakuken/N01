# -*- coding: utf-8 -*-
"""inject.py — 听到"前天/大前天"就当场把那天要点塞进去。

为什么不用提示词解决：
    实测「昨天」答完之后接「那前天呢」，模型总是答"记不清"；
    而单独问「前天我跟你说过什么」她能答对。
    所以问题不在记忆里有没有，而在多轮对话里她不会主动去翻。
    这里改成：一听到日期词，就在她开口之前把那天的几条要点作为一条
    新的用户消息插进会话，她照着念就行。

用法（在 wsbridge 里）：
    from .voicemem.inject import day_from_text, bullets_text
    day = day_from_text(transcript)
    if day:
        await call.inject_memory(bullets_text(day))
"""

from __future__ import annotations

import re

from . import store

# 中文日期词 → 天数差
_WORDS = {
    "今天": 0, "昨天": 1, "昨日": 1, "前天": 2, "大前天": 3,
    "大大前天": 4,
}

_MD = re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[号日]")
_ISO = re.compile(r"(20\d{2})-(\d{2})-(\d{2})")


def day_from_text(text: str) -> str:
    """从一句话里认出她说的"哪天"。认不出就返回空串。"""
    s = str(text or "")
    if not s:
        return ""

    m = _ISO.search(s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"

    # "11月5号" 这种，按今年补
    m = _MD.search(s)
    if m:
        from datetime import date
        year = date.today().year
        try:
            return f"{year}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
        except Exception:                                # noqa: BLE001
            return ""

    # 先匹配长的："大前天" 不能被 "前天" 抢走
    for word in sorted(_WORDS, key=len, reverse=True):
        if word in s:
            return store.cutoff(_WORDS[word] + 1) if _WORDS[word] else store.cutoff(1)
    return ""


def bullets_text(day: str, limit: int = 8) -> str:
    """某天的要点，拼成一句提示。没有就是空串。

    必须写明"不是刚才那件事"：
    实测只把要点贴过去，她会把追问理解成"刚才那件事更早的版本"，照样答记不清；
    点明"换了一天"之后才答对。
    """
    bullets = store.load().get(day) or []
    if not bullets:
        return ""
    rel = store.relative(day) or day
    body = "；".join(b.strip("。") for b in bullets[:limit])
    return (f"（对方问的是「{day}（{rel}）」那一天的事，"
            f"不是刚才我们说的那件事。那天你记得：{body}）")
