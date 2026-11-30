"""发送预算：把一轮输出裁到平台允许的条数内。

平台事实：同一 msg_id 最多 4 次回复，输入中状态/语音/富媒体/重试都占额度。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
# 模型有时会模仿历史行的格式，吐出 "[12:31] [回复给 演示用户]：..."，这里剥掉
PREFIX_RE = re.compile(r"^\[?\d{1,2}:\d{2}\]?\s*(?:\[[^\]]{0,24}\]\s*)?[：:]\s*")
NAME_PREFIX_RE = re.compile(r"^[\u4e00-\u9fa5A-Za-z]{1,8}[：:]\s+")
# 另一种模仿：句子末尾补一个 " [21:35]"，发给对方一样很怪，一起剥掉
TAIL_STAMP_RE = re.compile(r"(?:\s*[\[【(]\s*\d{1,2}[:：]\d{2}\s*[\]】)])+\s*$")
MAX_TEXT_CHARS = 500


@dataclass
class Outbound:
    kind: str  # text | voice
    content: str
    meta: dict = field(default_factory=dict)


@dataclass
class SendPlan:
    items: list[Outbound] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    business_max: int = 3

    def __bool__(self) -> bool:
        return bool(self.items)


def business_budget(
    input_notify_enabled: bool,
    input_notify_counts: bool,
    retry_reserve: int = 0,
    hard_limit: int = 4,
) -> int:
    used = 1 if (input_notify_enabled and input_notify_counts) else 0
    return max(1, hard_limit - used - retry_reserve)


def clean_lines(text: str) -> list[str]:
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


def sanitize_text(text: str) -> str:
    text = (text or "").strip()
    text = PREFIX_RE.sub("", text)
    text = NAME_PREFIX_RE.sub("", text)
    text = TAIL_STAMP_RE.sub("", text)
    text = URL_RE.sub("[链接]", text)
    text = re.sub(r"[ \t]+", " ", text).strip()
    if len(text) > MAX_TEXT_CHARS:
        text = text[: MAX_TEXT_CHARS - 1].rstrip() + "…"
    return text


def plan_send(bubbles: list[str], voice: str | None, business_max: int) -> SendPlan:
    plan = SendPlan(business_max=max(1, business_max))
    lines = [sanitize_text(x) for x in clean_lines("\n".join(bubbles or []))]
    lines = [x for x in lines if x]

    if len(lines) > plan.business_max:
        if plan.business_max <= 1:
            # 只允许 1 条时，把所有行并成一条，而不是拆成两条超预算
            lines = [sanitize_text(" ".join(lines))]
        else:
            keep = lines[: plan.business_max - 1]
            tail = " ".join(lines[len(keep) :])
            keep.append(sanitize_text(tail))
            lines = keep
        plan.dropped.append("text_merged")

    for line in lines:
        plan.items.append(Outbound("text", line))

    # 优先级：文字 > 语音 > 表情（超出预算时低优先级先丢）
    if voice:
        line = sanitize_text(voice)
        if line:
            if len(plan.items) < plan.business_max:
                plan.items.append(Outbound("voice", line))
            else:
                plan.dropped.append("voice_no_budget")

    return plan
