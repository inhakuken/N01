"""tools/activation_probe.py — 拿真实四天 + 合成的十年，试一下幂律记忆的选取效果。

只打印报告，不改线上、不写任何数据。

    python tools/activation_probe.py
"""

from __future__ import annotations

import random
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

from app import activation, recall                       # noqa: E402
from app.config import Config                            # noqa: E402
from app.store import Store                              # noqa: E402

DAYS = 3650          # 合成的历史长度：十年
PER_DAY = 25         # 每天多少轮
SEED = 20261106
GAP_DAYS = 10        # 合成数据停在十年前的第 10 天，别跟真实数据重叠

DAY = 86400.0
YEAR = 365.25 * DAY

SCORE_W = [0.45, 0.25, 0.15, 0.10, 0.05]
SCORE_V = [0.1, 0.3, 0.5, 0.7, 0.9]


# ---------------------------------------------------------------- 数据

def load_real(now: float):
    cfg = Config(BASE / "config.json")
    store = Store(BASE)
    store.set_score_weights(
        list(cfg.score_temps), list(cfg.score_weights),
        revise_old=float(cfg.score_revise_old_weight),
        revise_new=float(cfg.score_revise_new_weight),
        revise_step=float(cfg.score_revise_max_step))
    scores = store.scores()

    calls: dict[str, list[float]] = {}
    for row in recall.entries(BASE / "data" / "recall.jsonl"):
        t = activation.epoch(row.get("ts"))
        if t is not None:
            calls.setdefault(str(row.get("id")), []).append(t)

    rows = []
    for turn in store.turns():
        t = activation.epoch(turn.get("ts"))
        if t is None:
            continue
        mid = str(turn.get("id") or "")
        rows.append({
            "id": mid, "t": t, "s": float(scores.get(mid, 0) or 0),
            "chars": len(str(turn.get("user") or "")),
            "kind": "real", "calls": calls.get(mid, []),
        })
    return rows


def synth(now: float):
    """十年、每天 25 轮，外带 20 件「十年前的重要事」和 20 件琐事。"""
    rng = random.Random(SEED)
    start = now - DAYS * DAY
    stop = now - GAP_DAYS * DAY
    rows = []
    day = 0
    t = start
    while t < stop:
        for _ in range(PER_DAY):
            ts = t + rng.random() * DAY
            s = rng.choices(SCORE_V, weights=SCORE_W, k=1)[0]
            calls = []
            if rng.random() < 0.03:                 # 3% 被想起过 1~3 次
                for _ in range(rng.randint(1, 3)):
                    rt = ts + rng.expovariate(1 / (30 * DAY))
                    if rt < now:
                        calls.append(rt)
            rows.append({"id": f"S{day}-{len(rows)}", "t": ts, "s": s,
                         "chars": rng.randint(6, 40), "kind": "synth",
                         "calls": calls})
        day += 1
        t += DAY

    # 十年前：20 件重要的事（0.9，各被想起 1~3 次）、20 件琐事（0.3，从没被想起）
    span = stop - start
    pivot = []
    for i in range(20):
        ts = start + span * (0.003 + 0.01 * rng.random())
        calls = [ts + span * rng.random() for _ in range(rng.randint(1, 3))]
        row = {"id": f"P{i}", "t": ts, "s": 0.9, "chars": 30,
               "kind": "pivot", "calls": [c for c in calls if c < now]}
        rows.append(row)
        pivot.append(row)
    for i in range(20):
        ts = start + span * (0.003 + 0.01 * rng.random())
        rows.append({"id": f"T{i}", "t": ts, "s": 0.3, "chars": 30,
                     "kind": "trivial", "calls": []})
    return rows, pivot


def scores_of(rows, now: float):
    t = np.array([r["t"] for r in rows], dtype=float)
    s = np.array([r["s"] for r in rows], dtype=float)
    d = np.array([activation.decay(x) for x in s])
    total = (now - t + activation.SMOOTH) ** (-d)
    for i, r in enumerate(rows):
        for ct in r["calls"]:
            if ct < now:
                total[i] += (now - ct + activation.SMOOTH) ** (-d[i])
    return np.log(total), d


# ---------------------------------------------------------------- 三种选法

def scheme_now(rows, now, age):
    """现在的规则：7天内 ≥0.5 / 7–30 天 ≥0.7 / 30 天以上 ≥0.8，不设上限。"""
    s = np.array([r["s"] for r in rows])
    keep = ((age <= 7 * DAY) & (s >= 0.5)) | \
           ((age > 7 * DAY) & (age <= 30 * DAY) & (s >= 0.7)) | \
           ((age > 30 * DAY) & (s >= 0.8))
    return np.where(keep)[0]


def scheme_top(rows, now, age, b, k):
    return np.argsort(-b)[:k]


def scheme_bands(rows, age, b):
    """分桶配额：桶内按 B 排。这是给「四十年」留位置的关键。"""
    bands = [(2, 30, 60), (30, 365, 20), (365, 1825, 10), (1825, 10 ** 9, 5)]
    picked = []
    for lo, hi, quota in bands:
        idx = np.where((age > lo * DAY) & (age <= hi * DAY))[0]
        if len(idx) == 0:
            continue
        idx = idx[np.argsort(-b[idx])][:quota]
        picked.extend(idx.tolist())
    return np.array(picked, dtype=int)


def report(name, idx, rows, age, b, now, pivot_ids, trivial_ids):
    if len(idx) == 0:
        print(f"  {name}: 空")
        return
    a = age[idx] / DAY
    chars = sum(rows[i]["chars"] + 30 for i in idx)
    older = a > 1825
    print(f"  {name}: {len(idx)} 条 · 约 {chars/1.6:,.0f} tokens · "
          f"30天内 {int((a <= 30).sum())} / 1年内 {int(((a > 30) & (a <= 365)).sum())} / "
          f"1–5年 {int(((a > 365) & (a <= 1825)).sum())} / 5年以上 {int(older.sum())}")
    got = int(sum(1 for i in idx if rows[i]["id"] in pivot_ids))
    triv = int(sum(1 for i in idx if rows[i]["id"] in trivial_ids))
    print(f"      十年前的重要事 {got}/20 · 十年前的琐事 {triv}/20")


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    now = time.time()
    real = load_real(now)
    rows, pivot = synth(now)
    rows += real
    print(f"数据：真实 {len(real)} 轮 + 合成 {len(rows)-len(real)} 轮，"
          f"跨度 {(now - min(r['t'] for r in rows))/YEAR:.1f} 年")

    b, d = scores_of(rows, now)
    age = now - np.array([r["t"] for r in rows], dtype=float)
    pivot_ids = {r["id"] for r in pivot}
    trivial_ids = {r["id"] for r in rows if r["kind"] == "trivial"}

    print("\n=== 几个典型记忆的 B（越大越容易被想起来）===")
    def show(label, age_s, s, extra=()):
        times = [now - age_s] + [now - x for x in extra]
        print(f"  {label:26} B = {activation.activation(times, now, s):6.2f}")

    show("一小时前 · 0.5", 3600, 0.5)
    show("昨天 · 0.5", DAY, 0.5)
    show("十年前 · 0.9 · 没再想起", 10 * YEAR, 0.9)
    show("十年前 · 0.9 · 想起 2 次", 10 * YEAR, 0.9, (8 * YEAR, 5 * YEAR))
    show("十年前 · 0.5 · 没再想起", 10 * YEAR, 0.5)
    show("十年前 · 0.3 · 没再想起", 10 * YEAR, 0.3)

    print("\n=== 三种选法（都在「旧事」池子里选，2 天以内不进这里）===")
    report("A 现在的门槛（无上限）", scheme_now(rows, now, age), rows, age, b, now,
           pivot_ids, trivial_ids)
    for k in (100, 300):
        report(f"B 纯 top-{k}", scheme_top(rows, now, age, b, k), rows, age, b, now,
               pivot_ids, trivial_ids)
    report("C 分桶配额", scheme_bands(rows, age, b), rows, age, b, now,
           pivot_ids, trivial_ids)

    print("\n=== C 的「5 年以上」配额调大，能多保住几件老事 ===")
    for quota in (5, 10, 20, 40):
        bands = [(2, 30, 60), (30, 365, 20), (365, 1825, 10), (1825, 10 ** 9, quota)]
        picked = []
        for lo, hi, q in bands:
            idx = np.where((age > lo * DAY) & (age <= hi * DAY))[0]
            picked.extend(idx[np.argsort(-b[idx])][:q].tolist())
        report(f"  老事配额 {quota}", np.array(picked), rows, age, b, now,
               pivot_ids, trivial_ids)

    print("\n=== B 排前 8 的（看它偏不偏心）===")
    for i in np.argsort(-b)[:8]:
        r = rows[i]
        tag = {"real": "真实", "synth": "合成", "pivot": "重要", "trivial": "琐事"}[r["kind"]]
        print(f"  {b[i]:6.2f}  {age[i]/DAY:6.0f} 天前  s={r['s']:.1f}  "
              f"想起 {len(r['calls'])} 次  [{tag}]")


if __name__ == "__main__":
    main()
