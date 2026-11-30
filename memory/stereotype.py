# -*- coding: utf-8 -*-
"""主观刻板印象：从真实对话里增量提炼"角色对这个人的直觉"。

设计约束：
- 纯功能模块，不 import app.*，也不读 prompts/；角色名/人设摘要/LLM 都由宿主传入。
- 存储与游标由 Memory 负责（user_stereotypes 表），这里只做拼 prompt、调模型、清洗。
- 增量：last_analyzed_dialog_id 之后不足 min_new_turns 就不调用模型、不推进游标，
  让聊得少的用户跨天攒够轮数后再触发。
"""
from __future__ import annotations

import inspect
import logging
import re
import time

log = logging.getLogger("memory.stereotype")

STEREOTYPE_UPDATE_PROMPT = """你现在要扮演角色【{character_name}】（核心人设：{character_persona}）。
现在是深夜，你正在脑海里复盘最近和【{user_name}】的聊天，并在心里更新你对这个人的“主观刻板印象与相处直觉”。

【核心机制：像真人一样建立刻板印象】
人类认识一个人，不会写客观的心理分析报告，而是会根据对方的说话方式、情绪习惯和互动模式，用带有自己性格色彩的主观直觉给对方贴上几个核心标签，并形成条件反射（例如：知道他什么时候是在开玩笑、什么时候是真的累了、喜欢被顺着毛摸还是喜欢直接给建议）。

【严格约束】
1. 绝对客观观察，不预设性格：完全基于【旧的刻板印象】和【新增对话记录】提炼真实特征，他是什么样的人就总结成什么标签，不要脑补不存在的性格。
2. 极致精简扁平：输出纯文本列表，总字数严格控制在 150~200 字以内，绝不写废话或长篇大论。
3. 惯性优先 + 纠错补丁：已有的刻板印象不要轻易推翻。如果最近发生过“你按旧直觉回复结果没接住/误会了他的意思”，在例外提醒里补一句简短修正。
4. 禁止心理学术语：不准出现“防御机制”、“潜意识”、“情绪价值”、“回避型”等词汇，必须用符合你人设的鲜活大白话。

【旧的刻板印象】
{existing_stereotype}

【新增对话记录】
{new_dialogs}

【输出格式（严格按以下扁平结构输出纯文本，不要任何开场白、Markdown代码块或解释）】
[对他贴的标签]
- （用角色口吻总结他的核心性格与说话习惯，15~25字）
- （总结他表达情绪或真实想法时的典型特征，15~25字）
- （总结他在互动中最在意或最讨厌的点，15~25字）
[我的直觉反应]
- 当他（某种典型表现）时 -> 他其实是（真实状态），我直接（顺应他的接招方式，不拆穿不说教）。
- （可选，最多再加 1~2 条高频条件反射，总字数不得超 200 字）
- 例外提醒：（记录什么情况下不能按上述惯性理解，若无则写“暂无”）"""

STEREOTYPE_INJECT_TEMPLATE = """[你对{user_name}的刻板印象与直觉]
{stereotype_text}
（互动原则：按上述你对他的了解自然相处，顺着他的习惯接话，严禁在对话中直接点破或分析他的性格。）"""

FIRST_TIME_HINT = "暂无，这是你第一次在心里整理对他的印象"

_CODE_FENCE_HEAD = re.compile(r"^```[A-Za-z0-9_-]*\s*")
_QUOTES = ("“", "”", '"')


def format_stereotype_block(user_name: str, stereotype_text: str) -> str:
    """把刻板印象套成可注入 System Prompt 的块；空文本返回空串。"""
    text = (stereotype_text or "").strip()
    if not text:
        return ""
    return STEREOTYPE_INJECT_TEMPLATE.format(
        user_name=(user_name or "对方").strip() or "对方",
        stereotype_text=text,
    )


def _clean_output(raw) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.startswith("```"):
        text = _CODE_FENCE_HEAD.sub("", text)
    if text.endswith("```"):
        text = text[:-3]
    text = text.strip()
    # 模型偶尔会把整段再包一层引号
    while len(text) >= 2 and text[0] in _QUOTES and text[-1] in _QUOTES:
        text = text[1:-1].strip()
    return text


def _short(text, limit: int = 200) -> str:
    value = " ".join(str(text or "").split())
    return value[:limit] + ("…" if len(value) > limit else "")


def _clock(value) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) >= 16 and text[10] == "T":
        text = text[:16].replace("T", " ")
    return text[5:16] if len(text) >= 16 else text


def _format_dialogs(dialogs: list[dict], user_name: str, character_name: str) -> str:
    lines: list[str] = []
    for row in dialogs:
        who = (row.get("user_name") or "").strip() or user_name or "他"
        me = (row.get("assistant_name") or "").strip() or character_name or "我"
        when = _clock(row.get("happened_at"))
        user_text = _short(row.get("user_text"))
        reply_text = _short(row.get("reply_text"))
        if not user_text and not reply_text:
            continue
        head = f"[{when}] " if when else ""
        line = f"{head}{who}: {user_text}"
        if reply_text:
            line += f" / {me}: {reply_text}"
        lines.append(line)
    return "\n".join(lines) or "（没有新的对话）"


async def _complete(llm, prompt: str) -> str:
    if llm is None:
        return ""
    if hasattr(llm, "complete"):
        raw = llm.complete(
            "你只输出纯文本，不要 Markdown，不要解释。",
            prompt,
            max_output=600,
            temperature=0.4,
        )
    else:
        raw = llm(prompt)
    if inspect.isawaitable(raw):
        raw = await raw
    return _clean_output(raw)


async def update_user_stereotype(
    mem,
    llm,
    *,
    user_id: str,
    user_name: str,
    character_name: str,
    character_persona: str,
    min_new_turns: int = 10,
    max_turns_per_run: int = 80,
) -> dict:
    """按游标增量更新一个用户的刻板印象。

    返回：{"updated": bool, "reason": str, "pending_turns": int, ...}
    """
    uid = str(user_id or "").strip()
    if not uid:
        return {"updated": False, "reason": "no_user_id", "pending_turns": 0}

    state = mem.get_stereotype(uid)
    cursor = int(state.get("last_analyzed_dialog_id") or 0)
    pending = int(mem.count_dialogs_after(uid, cursor))
    threshold = max(1, int(min_new_turns))
    if pending < threshold:
        return {"updated": False, "reason": "insufficient_turns",
                "pending_turns": pending, "cursor": cursor}

    limit = max(1, int(max_turns_per_run))
    if pending > limit:
        # 只取最新的 limit 条；更早的跳过，游标直接推进到最后一条
        dialogs = mem.get_dialogs_after(uid, cursor, limit=pending)[-limit:]
    else:
        dialogs = mem.get_dialogs_after(uid, cursor, limit=limit)
    if not dialogs:
        return {"updated": False, "reason": "no_new_dialogs",
                "pending_turns": pending, "cursor": cursor}

    new_dialogs = _format_dialogs(dialogs, user_name, character_name)
    prompt = STEREOTYPE_UPDATE_PROMPT.format(
        character_name=(character_name or "角色").strip() or "角色",
        character_persona=(character_persona or "（人设未提供）").strip() or "（人设未提供）",
        user_name=(user_name or "对方").strip() or "对方",
        existing_stereotype=(state.get("stereotype_text") or "").strip() or FIRST_TIME_HINT,
        new_dialogs=new_dialogs,
    )
    started = time.time()
    text = await _complete(llm, prompt)
    if not text:
        log.warning("刻板印象模型输出为空 user=%s，保留旧值", uid)
        return {"updated": False, "reason": "empty_output",
                "pending_turns": pending, "cursor": cursor}

    new_cursor = max(int(row["id"]) for row in dialogs)
    mem.save_stereotype(uid, text, new_cursor)
    log.info("刻板印象已更新 user=%s turns=%d cursor=%s %.2fs",
             uid, len(dialogs), new_cursor, time.time() - started)
    return {"updated": True, "turns": len(dialogs), "cursor": new_cursor,
            "pending_turns": 0, "stereotype_text": text}
