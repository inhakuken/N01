"""memory.py — 打分相关的纯计算。

管三件事：
    pending_turns(turns, scores, dead)   还欠着分、而且还没放弃的对话
    failures(rows) / dead_turns(rows)    从原始行数出「每条失败了几次」「谁该放弃」

分数不吸档。模型每次仍然从五个候选里挑（0.1/0.3/0.5/0.7/0.9），但同一轮会被
滑动窗口反复打到，落盘的是每一次的原始分；读出时取平均、保留小数，直接和
context 里那三道门槛（0.5 / 0.7 / 0.8）比。

打分失败写一行 -1。**失败必须落盘**，否则重启之后这些记录看起来像「从没打过」，
「失败了几次」也没人记得 —— 一条永远打不出来的话就会被无限补下去。
-1 攒到 GIVE_UP_AFTER 次（且始终没拿到过有效分），就算放弃，不再排队。
"""

from __future__ import annotations

PENDING = -1.0        # 打分失败 / 还没打的标记

GIVE_UP_AFTER = 12    # 一条对话失败这么多次就不再补打了


def is_pending(v: float | None) -> bool:
    return v is None or float(v) < 0


def failures(rows: dict[str, list[float]]) -> dict[str, int]:
    """每条对话失败过几次（-1 的行数）。"""
    return {mid: sum(1 for v in vals if v < 0) for mid, vals in rows.items()}


def dead_turns(rows: dict[str, list[float]]) -> set[str]:
    """试够了、而且一次都没成的那些 —— 不再补打。

    条件里必须有「全是失败」：一条话可能先失败过几次、后来打出来了，
    那样的失败记录只是噪音，不能拿来判死刑。
    """
    return {mid for mid, vals in rows.items()
            if len(vals) >= GIVE_UP_AFTER and all(v < 0 for v in vals)}


def pending_turns(turns: list[dict], scores: dict[str, float],
                  dead: set[str] | None = None) -> list[dict]:
    """需要补打分的对话：还欠着分，而且没被放弃。"""
    dead = dead or set()
    return [t for t in turns
            if t["id"] not in dead and is_pending(scores.get(t["id"]))]
