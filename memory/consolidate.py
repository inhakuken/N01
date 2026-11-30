# -*- coding: utf-8 -*-
"""离线记忆精炼的 Prompt、解析与校验工具。

本文件只做纯函数：Prompt 模板、模型输出的 JSON 解析、重要度/类型校验，
以及 L2 纯重排召回在离线状态下用的 bigram Jaccard 兜底打分和格式化。
落库（事务、建表、召回强化）由 memory.py 里的 Memory 方法负责。

这样拆分是为了让 memory.py 不继续膨胀，同时避免循环导入：
consolidate.py 不 import memory.py。
"""
from __future__ import annotations

import json
import logging
import math
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from string import Template
from typing import Any, Iterable, Sequence

log = logging.getLogger("memory.consolidate")

IMPORTANCE_MIN = 0.1
IMPORTANCE_MAX = 0.9
IMPORTANCE_DEFAULT = 0.5
L2_TYPES = ("fact", "preference")

# 注意：模板里有 JSON 的 {}，不能用 str.format；用 string.Template 的 $ 占位。
CONSOLIDATE_SYSTEM = Template("""你是 $assistant_name 的离线记忆整理引擎。现在是逻辑日 $day 结束后的凌晨整理时间。
你的任务是通读【今日完整对话】，结合现有的【L1核心画像】、【未兑现承诺】和【L2活跃记忆库】，输出一份精准的记忆更新指令（严格 JSON 格式）。

## 核心原则
1. 严格区分主体：绝不混淆 $user_name（用户）和 $assistant_name（AI）的经历、观点、情绪或承诺。
2. 绝对时间与去代词：将“明天、下周、刚才”换算为具体日期（基于今日日期 $day）；将“那个、他、这事”替换为具体指代对象。
3. 终态优先：同一件事在今天内有进展或反转，只记录最终状态。
4. 宁缺毋滥，拒绝脑补：
   - 日常寒暄、无实质内容的吐槽一律忽略。若今天没有值得长期记住的新事实，l2_operations 直接返回空数组 []。
   - 保持客观、克制、平实，严禁写心理分析或过度解读。
5. 善用已有权重信号：
   - 今日对话中标有高 importance（≥0.7）的轮次是重点关注对象，但也需结合全天上下文独立判断。
   - L2 旧记忆中带有 importance 和 recall_count（被想起次数）。长期未被想起且已过时的低分条目应主动 ARCHIVE；同类碎片应主动 MERGE。

## 五项输出任务规范
1. daily_summary（今日日记）：1–3 句话（50–100 字），客观概括今天发生的主线事件和整体氛围。
2. l1_profile（L1 核心画像）：控制在 300–500 字以内，分点陈述，直接用于常驻系统提示词。只写**客观、长期、可验证**的内容：身份背景、近期正在推进的 1–2 件大事、稳定偏好、重要人际关系、明确雷区。若无核心变化则原样保留。
   - 每一句话都不能省略主语。
   - 不要在 L1 里写泛泛的性格评价、心理分析或"怎么哄他/怎么接话"的相处套路——这些主观标签与情绪接招直觉由每日的「刻板印象」模块单独维护，这里重复只会和它打架。
3. promise_operations（待办型承诺）：只记双方明确说定、有具体动作或期限、需要对对方兑现的事。支持 ADD / COMPLETE / DROP。
   - 不记录单方面的个人计划、目标、愿望（例如“我下周要学完信号与系统”），这类内容放 L1 的「近期大事」或 L2。
   - content 必须写清谁答应谁，例如「$assistant_name 答应 $user_name……」「$user_name 答应 $assistant_name……」。
   - 能算出具体日期就填 `due_date`（YYYY-MM-DD），算不出就填 null。
   - COMPLETE / DROP 只针对待办型承诺。
4. vow_operations（关系型誓言）：记长期有效的关系承诺，不是待办、不设到期。支持 ADD / UPDATE / REVOKE。
   - 例如「$assistant_name 答应会一直陪着 $user_name」「$user_name 说不会离开 $assistant_name」。
   - 没有 `due_date`，不会到期，也不做 COMPLETE；只有一方明确反悔、改变心意或收回时才 REVOKE。
   - content 必须写清是谁对谁的承诺。
5. l2_operations（L2 细分事实/偏好库 CRUD）：
   - 严格只存两类带有明确实体的低频信息：`fact`（客观背景、设备、人际、历史项目）和 `preference`（对具体事物的喜恶）。互动习惯/性格标签一律不要放进 L2（主观相处直觉由刻板印象模块负责）。
   - 重要度 `importance` 按 0.1~0.9 打分（0.1/0.3/0.5/0.7/0.9）。
   - 支持 ADD / UPDATE / MERGE / ARCHIVE。**L2 活跃记忆上限为 $l2_max_active 条，当总数接近 90 条时，必须优先执行 MERGE 合并同类项并 ARCHIVE 归档低分冷门旧记忆，确保整理后总数不超过 $l2_max_active 条。**

## 输出格式（严格合法 JSON）
{
  "daily_summary": "字符串",
  "l1_profile": "字符串（300-500字）",
  "promise_operations": [
    {"action": "ADD", "content": "...", "due_date": "YYYY-MM-DD或null"},
    {"action": "COMPLETE", "target_id": 1},
    {"action": "DROP", "target_id": 2}
  ],
  "vow_operations": [
    {"action": "ADD", "content": "..."},
    {"action": "UPDATE", "target_id": 3, "content": "..."},
    {"action": "REVOKE", "target_id": 4}
  ],
  "l2_operations": [
    {"action": "ADD", "type": "fact|preference", "content": "...", "importance": 0.7},
    {"action": "UPDATE", "target_id": 12, "content": "...", "importance": 0.8},
    {"action": "MERGE", "source_ids": [3, 8], "type": "fact", "merged_content": "...", "importance": 0.8},
    {"action": "ARCHIVE", "target_ids": [5, 9], "reason": "已过时"}
  ]
}
""")


def _flat(value: Any) -> str:
    return " ".join(str(value or "").split())


def _fmt_epoch(ts: Any, cfg: Any = None) -> str:
    try:
        value = float(ts or 0)
    except (TypeError, ValueError):
        return "从未"
    if value <= 0:
        return "从未"
    tz = timezone(timedelta(hours=8.0))
    if cfg is not None and hasattr(cfg, "tz"):
        try:
            tz = cfg.tz()
        except Exception:
            pass
    return datetime.fromtimestamp(value, tz).strftime("%Y-%m-%d")


def _fmt_dialogs(dialogs: Sequence[dict], user_name: str, assistant_name: str) -> str:
    lines: list[str] = []
    for row in dialogs:
        when = _flat(row.get("ts") or row.get("happened_at"))
        who = _flat(row.get("user_name")) or user_name
        me = _flat(row.get("assistant_name")) or assistant_name
        try:
            importance = float(row.get("importance"))
        except (TypeError, ValueError):
            importance = IMPORTANCE_DEFAULT
        user_text = _flat(row.get("user_text"))
        reply_text = _flat(row.get("reply_text"))
        if not user_text and not reply_text:
            continue
        lines.append(f"[{when or '时间未知'}] importance={importance:.1f} {who}：{user_text}")
        if reply_text:
            lines.append(f"    {me}：{reply_text}")
    return "\n".join(lines) or "（今日没有可整理的对话）"


def _fmt_promises(promises: Sequence[dict]) -> str:
    lines: list[str] = []
    for p in promises:
        due = _flat(p.get("due_date"))
        content = _flat(p.get("content"))
        if not content:
            continue
        suffix = f"（截止 {due}）" if due else ""
        created = _flat(p.get("created_day"))
        lines.append(f"- id={p.get('id')} [{created}] {content}{suffix}")
    return "\n".join(lines) or "（无）"


def _fmt_vows(vows: Sequence[dict]) -> str:
    lines: list[str] = []
    for v in vows:
        content = _flat(v.get("content"))
        if not content:
            continue
        created = _flat(v.get("created_day"))
        lines.append(f"- id={v.get('id')} [{created}] {content}")
    return "\n".join(lines) or "（无）"


def _fmt_l2(rows: Sequence[dict], cfg: Any = None) -> str:
    lines: list[str] = []
    for r in rows:
        content = _flat(r.get("content"))
        if not content:
            continue
        try:
            importance = float(r.get("importance"))
        except (TypeError, ValueError):
            importance = IMPORTANCE_DEFAULT
        last = _fmt_epoch(r.get("last_recalled_at"), cfg)
        lines.append(
            f"- id={r.get('id')} [{_flat(r.get('type')) or 'fact'}] "
            f"importance={importance:.1f} 被想起={int(r.get('recall_count') or 0)}次 "
            f"上次想起={last}：{content}"
        )
    return "\n".join(lines) or "（空）"


def build_consolidate_messages(*, day: str, dialogs: Sequence[dict],
                               l1_profile: str = "", promises: Sequence[dict] = (),
                               vows: Sequence[dict] = (),
                               l2_memories: Sequence[dict] = (),
                               user_name: str = "用户", assistant_name: str = "助手",
                               l2_max_active: int = 100,
                               cfg: Any = None,
                               user_id: str = "") -> list[dict]:
    """拼出精炼用的 [system, user] 两条消息（与 memory.py 其它 build_* 一致）。

    一个角色库里可能有多个人；本函数一次只处理 user_id 对应的那一个人（库内分区），
    公共层（user_id='')不在每日自动精炼里写入。
    """
    system = CONSOLIDATE_SYSTEM.substitute(
        assistant_name=assistant_name or "助手",
        day=str(day or ""),
        user_name=user_name or "用户",
        l2_max_active=int(l2_max_active),
    )
    target = (
        f"## 本次整理对象\n{user_name or '用户'}（user_id={user_id or '公共层'}）。"
        f"你只能整理这一个人的对话与记忆；\n"
        f"绝不能把这个角色和其他人的聊天内容写进这个人的 L1 画像、日记、承诺或 L2。"
    )
    user = "\n".join([
        target,
        "",
        f"## 今日完整对话（逻辑日 {day}，按时间正序，共 {len(dialogs)} 条）",
        _fmt_dialogs(dialogs, user_name or "用户", assistant_name or "助手"),
        "",
        "## 当前 L1 核心画像",
        (l1_profile or "").strip() or "（空）",
        "",
        "## 未兑现承诺（pending）",
        _fmt_promises(promises),
        "",
        "## 关系型誓言（active）",
        _fmt_vows(vows),
        "",
        f"## L2 活跃记忆（当前 {len(l2_memories)} 条，上限 {int(l2_max_active)} 条）",
        _fmt_l2(l2_memories, cfg),
        "",
        "请严格按 System Prompt 中的 JSON 格式输出记忆更新指令，不要输出 JSON 以外的任何内容。",
    ])
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


_THINK_PAIR_RE = re.compile(r"<think(?:ing)?\b[^>]*>.*?</think(?:ing)?>", re.S | re.I)
_THINK_TAIL_RE = re.compile(r"</think(?:ing)?>", re.I)
_CODE_BLOCK_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)


def strip_think(raw: Any) -> str:
    """剥掉深度思考模型的 <think>...</think>（兼容只出现闭合标签的情况）。"""
    text = str(raw or "")
    text = _THINK_PAIR_RE.sub("", text)
    matches = list(_THINK_TAIL_RE.finditer(text))
    if matches:
        text = text[matches[-1].end():]
    return text.strip()


def parse_consolidate_result(raw_text: Any) -> dict:
    """从模型输出里解析精炼 JSON。

    顺序：剥思考标签 → ```json 代码块 → 首尾 { } 截取。失败时抛 ValueError，
    带原始输出；调用方拿到异常就不该写库（保证不污染数据库）。
    """
    raw = str(raw_text or "")
    text = strip_think(raw)
    if not text:
        raise ValueError(f"精炼结果为空（模型没有返回正文）；原始输出：{raw[:1000]}")
    candidates: list[str] = [block.strip() for block in _CODE_BLOCK_RE.findall(text)]
    candidates.append(text.strip())
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])

    last_error: Exception | None = None
    for candidate in candidates:
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except (TypeError, ValueError) as exc:
            last_error = exc
            continue
        if isinstance(data, dict):
            return data
        last_error = ValueError("顶层不是 JSON 对象")
    raise ValueError(f"精炼结果解析失败：{last_error}；原始输出：{raw[:1000]}")


def clamp_importance(value: Any) -> float:
    """重要度：能转 float 就钳到 [0.1, 0.9]，缺失/非法回退 0.5。"""
    if value is None or isinstance(value, bool):
        return IMPORTANCE_DEFAULT
    try:
        number = float(value)
    except (TypeError, ValueError):
        return IMPORTANCE_DEFAULT
    if not math.isfinite(number):
        return IMPORTANCE_DEFAULT
    return max(IMPORTANCE_MIN, min(IMPORTANCE_MAX, number))


_PREFERENCE_ALIASES = {"preference", "preferences", "prefer", "偏好", "喜好", "喜欢"}


def normalize_l2_type(value: Any) -> str:
    """L2 类型只允许 fact / preference，其它一律安全回退为 fact。"""
    text = str(value or "").strip().casefold()
    return "preference" if text in _PREFERENCE_ALIASES else "fact"


def _grams(text: Any) -> set[str]:
    normalized = unicodedata.normalize("NFKC", str(text or "")).casefold()
    normalized = re.sub(r"\s+", "", normalized)
    if len(normalized) < 2:
        return {normalized} if normalized else set()
    return {normalized[i:i + 2] for i in range(len(normalized) - 1)}


def bigram_jaccard(a: Any, b: Any) -> float:
    """字符二元组 Jaccard：没有 rerank_fn 时的离线兜底相关度。"""
    grams_a, grams_b = _grams(a), _grams(b)
    if not grams_a or not grams_b:
        return 0.0
    union = len(grams_a | grams_b)
    return len(grams_a & grams_b) / union if union else 0.0


def format_l2_block(rows: Sequence[dict], header: str = "你想起的相关背景：") -> str:
    """把 recall_l2 的结果排成可直接塞进提示词的一段文本。"""
    lines: list[str] = []
    for row in rows or ():
        content = _flat(row.get("content") if isinstance(row, dict) else row)
        if content:
            lines.append(f"- {content}")
    if not lines:
        return ""
    return "\n".join([header, *lines])


def as_int(value: Any) -> int | None:
    """模型给的 id 可能是 "12" / 12.0；非法或超出 SQLite 整数范围返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None
    return number if 0 < number <= 2 ** 63 - 1 else None


def as_id_list(value: Any) -> list[int] | None:
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        return None
    out: list[int] = []
    for item in value:
        number = as_int(item)
        if number is None:
            return None
        if number not in out:
            out.append(number)
    return out


def as_text(value: Any) -> str:
    return " ".join(str(value or "").split())
