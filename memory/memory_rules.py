# -*- coding: utf-8 -*-
"""memory_rules.py — 记忆的「遗忘曲线」和「年龄分桶」，全系统只有这一份。

**要调记忆的行为，改这个文件就够了。**
主对话（app/）从这里读，只有这一套参数。

    D_MAX / D_MIN     衰减速度的两端：重要的事衰减慢，琐事沉得快
    SMOOTH            平滑秒数，防止「刚刚发生」的 B 变成巨大负数
    DEFAULT_BANDS     七个年龄桶：天数区间 + 每桶名额
    decay(s)          → 幂律指数 d
    activation(...)   → 此刻有多容易被想起来（B）
    day_label(...)    → 今天 / 昨天 / 前天 / N 天前

改完可以直接跑一遍看效果：

    python memory_rules.py

会打印几种典型记忆的 B 值，以及当前七个桶的配置。
"""

from __future__ import annotations

import math
from datetime import datetime

# ---------------------------------------------------------------- 参数
# 衰减速度：d = D_MAX - (D_MAX - D_MIN) * s
#   s = 0.1（琐事）→ d ≈ 0.56，掉得快
#   s = 0.9（重要）→ d ≈ 0.24，十年后还很热
# 想让「重要的事」记得更久，就把 D_MIN 调小。
D_MAX = 0.60
D_MIN = 0.20

# 平滑（秒）。刚说出口的事 age=0，没有它就会 (0)^(-d) 爆炸。
# 调大 = 新事没那么突出；调小 = 新事更容易压过旧事。
SMOOTH = 60.0

# ---------------------------------------------------------------- 七个桶
# from/to 是「距今天数」的半开区间：from <= d < to
# cap 是这一桶最多进多少轮；cap = 0 表示不限
#
# 加一桶：照格式往列表里加一行，保证区间首尾相接（中间空出来的年龄段永远进不来）。
# 改名额：只改 cap。名额越大，越容易被旧事挤爆上下文。
DEFAULT_BANDS = [
    {"label": "最近一周",     "from": 0,     "to": 7,       "cap": 300},
    {"label": "一周到一个月", "from": 7,     "to": 30,      "cap": 100},
    {"label": "一个月到一年", "from": 30,    "to": 365,     "cap": 80},
    {"label": "一到五年",     "from": 365,   "to": 1825,    "cap": 30},
    {"label": "五到十年",     "from": 1825,  "to": 3650,    "cap": 20},
    {"label": "十到二十年",   "from": 3650,  "to": 7300,    "cap": 12},
    {"label": "二十年以前",   "from": 7300,  "to": 999999,  "cap": 8},
]


# ---------------------------------------------------------------- 公式

def decay(score) -> float:
    """重要度 → 幂律指数。0.9 分几乎不衰减，0.1 分很快沉底。"""
    try:
        s = float(score or 0)
    except (TypeError, ValueError):
        s = 0.0
    s = 0.0 if s < 0 else (1.0 if s > 1 else s)
    return D_MAX - (D_MAX - D_MIN) * s


def epoch(value) -> float | None:
    """ISO 时间 / epoch 秒 → 秒。解析不了返回 None。"""
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return None


def activation(times, now: float, score) -> float:
    """B：这条记忆此刻有多容易被想起来。越大越热。

    times：这条记忆的全部访问时刻（编码那次 + 之后每次被想起）
    now：当前时刻（epoch 秒）

        B = ln( Σ (t − t_j + SMOOTH) ^ (−d) )

    幂律而不是指数：指数四十年后全归零，没法排序；幂律只掉两三个数量级。
    """
    d = decay(score)
    total = 0.0
    for t in times:
        age = now - float(t)
        if age < 0:
            age = 0.0
        total += (age + SMOOTH) ** (-d)
    return math.log(total) if total > 0 else float("-inf")


def day_label(when: datetime, now: datetime) -> str:
    """按自然日算标签：今天 / 昨天 / 前天 / N 天前。

    不能用 (now - when).days —— 凌晨刚过时，昨天 23:50 只差 10 分钟，
    .days 会是 0，昨天就被标成「今天」。
    """
    diff = (now.date() - when.date()).days
    if diff <= 0:
        return "今天"
    if diff == 1:
        return "昨天"
    if diff == 2:
        return "前天"
    return f"{diff} 天前"


# ---------------------------------------------------------------- 桶

def bands(cfg_data: dict | None = None) -> list[dict]:
    """从 config.json 取桶配置；没配就用 DEFAULT_BANDS。"""
    raw = (cfg_data or {}).get("ctx_bands")
    if isinstance(raw, list):
        good = [b for b in raw if isinstance(b, dict) and b.get("label")]
        if good:
            return good
    return [dict(b) for b in DEFAULT_BANDS]


def bucket_of(age_days: int, rules: list[dict] | None = None) -> int:
    """这个年龄落在第几个桶；落在所有桶之外返回 -1。

    区间是半开的：[from, to)
    """
    for i, rule in enumerate(rules or DEFAULT_BANDS):
        lo = int(rule.get("from", 0) or 0)
        hi = int(rule.get("to", 10 ** 9) or 10 ** 9)
        if lo <= age_days < hi:
            return i
    return -1


def cap_of(index: int, rules: list[dict] | None = None) -> int:
    """第几个桶的名额；0 表示不限。"""
    rules = rules or DEFAULT_BANDS
    if 0 <= index < len(rules):
        return int(rules[index].get("cap", 0) or 0)
    return 0


# ---------------------------------------------------------------- 自检

if __name__ == "__main__":
    import sys

    sys.stdout.reconfigure(encoding="utf-8")
    now = datetime.now().timestamp()
    DAY = 86400

    print("典型记忆的 B 值（越大越容易被想起来）")
    print(f"{'情形':<34}{'B':>8}")
    cases = [
        ("一小时前 · 0.5 分", [now - 3600], 0.5),
        ("昨天 · 0.5 分", [now - DAY], 0.5),
        ("昨天 · 0.5 分 · 想起过 2 次", [now - DAY, now - 3600, now - 600], 0.5),
        ("十年前 · 0.9 分 · 没再想起", [now - 3650 * DAY], 0.9),
        ("十年前 · 0.9 分 · 想起过 2 次", [now - 3650 * DAY, now - 30 * DAY, now - DAY], 0.9),
        ("十年前 · 0.3 分", [now - 3650 * DAY], 0.3),
        ("四十年前 · 0.9 分 · 想起过 3 次",
         [now - 14600 * DAY, now - 1000 * DAY, now - 100 * DAY, now - DAY], 0.9),
    ]
    for label, times, s in cases:
        print(f"{label:<34}{activation(times, now, s):>8.2f}")

    print()
    print("当前七个桶")
    for i, b in enumerate(DEFAULT_BANDS):
        print(f"  [{i}] {b['label']:<10} {b['from']:>6}–{b['to']:<8} 名额 {b['cap']}")
