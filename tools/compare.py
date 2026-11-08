"""compare.py — 对比两次打分，看改动有没有效果。

调打分标准时用：改完 → 重打 → 跑这个，看分布往哪边挪了。

在程序根目录执行：

    python tools/compare.py data/scores.20261103-214409.jsonl

左边是那个备份（旧），右边是 data/scores.jsonl（当前）。
同一轮对话按 id 对上，所以能看出「同一句话，分数变了多少」。
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load(path: Path) -> dict[str, list[float]]:
    out: dict[str, list[float]] = defaultdict(list)
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        s = r.get("s")
        if s is not None and float(s) >= 0:
            out[str(r.get("id"))].append(float(s))
    return out


def mean(v: list[float]) -> float:
    return sum(v) / len(v)


def hist(d: dict[str, float], label: str) -> None:
    if not d:
        print(f"\n{label}：（空）")
        return
    print(f"\n{label}")
    for lo, hi in ((0.1, 0.3), (0.3, 0.5), (0.5, 0.7), (0.7, 0.9), (0.9, 9)):
        n = sum(1 for v in d.values() if lo - 1e-9 <= v < hi)
        pct = n / len(d) * 100
        print(f"  {lo:.1f}  {n:>4} 条 {pct:5.1f}%  " + "#" * int(pct))


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    if len(sys.argv) < 2:
        raise SystemExit("用法：python tools/compare.py <旧的 scores 文件>")
    old_path = Path(sys.argv[1])
    if not old_path.is_absolute():
        old_path = ROOT / old_path
    new_path = ROOT / "data" / "scores.jsonl"

    old = {k: mean(v) for k, v in load(old_path).items()}
    new = {k: mean(v) for k, v in load(new_path).items()}
    both = sorted(set(old) & set(new))

    print("=" * 60)
    print(f"{old_path.name}  →  scores.jsonl")
    print(f"旧 {len(old)} 轮   新 {len(new)} 轮   可比 {len(both)} 轮")
    print("=" * 60)
    hist(old, "旧")
    hist(new, "新")

    if not both:
        return

    deltas = [new[k] - old[k] for k in both]
    avg = sum(deltas) / len(deltas)
    print()
    print("=" * 60)
    print("同一轮对话的变化")
    print("=" * 60)
    print(f"  平均 {avg:+.3f}   升高 {sum(1 for d in deltas if d > 0.05)} 条   "
          f"降低 {sum(1 for d in deltas if d < -0.05)} 条")
    print(f"  均分 {sum(old[k] for k in both)/len(both):.3f} → "
          f"{sum(new[k] for k in both)/len(both):.3f}")

    print()
    print("够得上门槛的（决定她记得住多久）")
    for th in (0.5, 0.7, 0.8):
        o = sum(1 for k in both if old[k] >= th)
        n = sum(1 for k in both if new[k] >= th)
        print(f"  >= {th}   旧 {o:>4}   新 {n:>4}   ({n - o:+d})")


if __name__ == "__main__":
    main()
