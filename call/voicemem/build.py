# -*- coding: utf-8 -*-
"""build.py — 把每天的原话压成几条要点。

这是唯一会调模型的地方。生成一次缓存下来，按「原始条数」判断要不要重做。
"""

from __future__ import annotations

from . import store

SYS = (
    "你把一天的聊天记录压成要点。规则：\n"
    "1. 只写具体发生过的事：谁说了什么、提到谁、约定了什么、发生了什么。\n"
    "2. 3 到 6 条，每条一行，不超过 25 个字。\n"
    "3. 不写评价、不写感受、不写「聊了很多」这种空话。\n"
    "4. 用第三人称，例如「他说明天要去北京」「她问起某个人」。\n"
    "5. 直接输出要点，每条以「- 」开头，不要标题、不要解释。"
)

MAX_LINES = 600        # 一天最多喂多少行（够了，别把上下文撑爆）
MAX_BULLETS = 8


def _bullets_from(raw: str) -> list[str]:
    out = [l.strip(" -\t") for l in str(raw or "").splitlines() if l.strip(" -\t")]
    return [b for b in out if len(b) >= 4][:MAX_BULLETS]


def refresh(engine, *, days: int = 21, force: bool = False,
            verbose: bool = True) -> int:
    """生成/更新最近 days 天的要点。返回更新了几天。"""
    todays = store.rows_by_day()
    cache = store.load_raw()
    floor = store.cutoff(days)          # 复用日期工具：days 天前
    changed = 0

    for day in sorted(todays):
        if day < floor:
            continue
        rows = todays[day]
        old = cache.get(day) or {}
        if not force and old.get("n") == len(rows) and old.get("bullets"):
            continue
        body = "\n".join(rows[-MAX_LINES:])
        try:
            raw = engine.client.chat(
                [{"role": "system", "content": SYS},
                 {"role": "user", "content": body}],
                temperature=0.2, max_tokens=320)
        except Exception as e:                           # noqa: BLE001
            if verbose:
                print(f"  {day}: 失败 {type(e).__name__}: {e}")
            continue
        bullets = _bullets_from(raw)
        if not bullets:
            continue
        cache[day] = {"date": day, "n": len(rows), "bullets": bullets}
        changed += 1
        if verbose:
            print(f"  {day}: {len(rows)} 条 → {len(bullets)} 条要点")

    store.save_raw(cache)
    if verbose:
        print(f"更新 {changed} 天，桶里共 {len(cache)} 天")
    return changed


def stale(engine, *, days: int = 21) -> bool:
    """有没有哪天的条数变了、需要重做。"""
    todays = store.rows_by_day()
    cache = store.load_raw()
    floor = store.cutoff(days)
    for day, rows in todays.items():
        if day < floor:
            continue
        old = cache.get(day) or {}
        if old.get("n") != len(rows) or not old.get("bullets"):
            return True
    return False
