"""rescore.py — 作废一批打分，让它们按新标准重打。

改了 `系统提示词/独立打分/打分.md` 之后，库里那些老分数还是按旧措辞打的。
新旧混在一起取平均，分数就不代表任何一把尺子了。这个脚本把某个时间点
之前打出来的分删掉，剩下的交给后台补打（每 10 分钟补 50 条）。

在程序根目录执行：

    python tools/rescore.py                          看现状，什么都不改
    python tools/rescore.py --before 2026-11-03T21:40              预演
    python tools/rescore.py --before 2026-11-03T21:40 --apply      真改
    python tools/rescore.py --restore data/scores.20261103-214000.jsonl

`--before` 指的是**这条分是什么时候打出来的**，不是对话发生的时刻。
所以填「改完提示词的那一刻」，就会把之前打的全部作废。

真改之前自动备份到 `data/scores.<时间>.jsonl`，出问题用 `--restore` 换回来。

注意：真改的时候最好把服务停掉。服务在跑的话，它可能正往这个文件里追加。
"""

from __future__ import annotations

import json
import shutil
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SCORES = ROOT / "data" / "scores.jsonl"


def load(path: Path) -> list[dict]:
    rows: list[dict] = []
    if not path.exists():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def when(row: dict) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(row.get("ts")))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.astimezone()


def summarize(rows: list[dict]) -> None:
    if not rows:
        print("  （文件是空的，或者还不存在）")
        return

    by_id: dict[str, list[float]] = {}
    bad = 0
    for r in rows:
        s = r.get("s")
        if s is None:
            continue
        if float(s) < 0:
            bad += 1
            continue
        by_id.setdefault(str(r.get("id")), []).append(float(s))

    total = sum(len(v) for v in by_id.values())
    times = [t for t in (when(r) for r in rows) if t]

    print(f"  总行数      {len(rows)}")
    print(f"  失败标记 -1  {bad}")
    print(f"  有分的对话    {len(by_id)} 轮")
    print(f"  有效样本      {total} 个")
    if times:
        print(f"  打分时间      {min(times):%Y-%m-%d %H:%M}  →  {max(times):%Y-%m-%d %H:%M}")

    n = Counter(len(v) for v in by_id.values())
    print("  每条被打几次：", "  ".join(f"{k}次×{v}条" for k, v in sorted(n.items())))

    once = n.get(1, 0)
    if once:
        print(f"  ↑ 其中 {once} 轮只有 1 个样本 —— 那是「一锤定音」的旧口径，")
        print("    和现在滑动窗口打出来的分数不可比。")


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    args = sys.argv[1:]
    if not SCORES.exists() and "--restore" not in args:
        raise SystemExit(f"找不到 {SCORES}")

    # ---------------------------------------------------------- 还原
    if "--restore" in args:
        i = args.index("--restore")
        if i + 1 >= len(args):
            raise SystemExit("--restore 后面要跟备份文件名")
        src = Path(args[i + 1])
        if not src.is_absolute():
            src = ROOT / src
        if not src.exists():
            raise SystemExit(f"找不到备份：{src}")
        shutil.copy2(src, SCORES)
        print(f"已从 {src.name} 还原。重启服务后生效。")
        return

    rows = load(SCORES)
    print("=" * 58)
    print("现状")
    print("=" * 58)
    summarize(rows)

    # ---------------------------------------------------------- 预演 / 执行
    if "--before" not in args:
        print()
        print("要作废一部分，加 --before <时间>；只预演不加 --apply。")
        return

    i = args.index("--before")
    if i + 1 >= len(args):
        raise SystemExit("--before 后面要跟时间，例如 2026-11-03T21:40")
    cutoff = datetime.fromisoformat(args[i + 1])
    if cutoff.tzinfo is None:
        cutoff = cutoff.astimezone()          # 没写时区就按本机时间算

    keep, drop = [], []
    for r in rows:
        t = when(r)
        (keep if t is None or t >= cutoff else drop).append(r)

    print()
    print("=" * 58)
    print(f"作废 {cutoff:%Y-%m-%d %H:%M} 之前打出来的分")
    print("=" * 58)
    print(f"  保留 {len(keep)} 行，作废 {len(drop)} 行")
    kept_ids = {str(r.get("id")) for r in keep}
    dropped_ids = {str(r.get("id")) for r in drop} - kept_ids
    print(f"  作废之后，{len(dropped_ids)} 轮会变成「没分」，等后台重打")
    if dropped_ids:
        try:
            cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
        per_turn = (max(1, len(cfg.get("score_temps") or [0.0]))
                    * max(1, int(cfg.get("score_samples_per_temp", 1) or 1)))
        calls = len(dropped_ids) * per_turn
        minutes = max(1, (len(dropped_ids) + 49) // 50) * 10
        print(f"  重打大约 {calls} 次调用（{len(dropped_ids)} 轮 × 每轮 {per_turn} 次）；"
              f"每 10 分钟补 50 条，约 {minutes} 分钟补完")

    if "--apply" not in args:
        print()
        print("这是预演。真要改，把 --apply 加在命令最后。")
        return

    backup = SCORES.with_name(f"scores.{datetime.now():%Y%m%d-%H%M%S}.jsonl")
    shutil.copy2(SCORES, backup)
    tmp = SCORES.with_suffix(".tmp")
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in keep)
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(SCORES)

    print()
    print(f"已写入。备份在 {backup.relative_to(ROOT)}")
    print("接下来：重启服务（它会自动开始补打）。")
    print("补完之后记得让它重建快照，否则她还要等一天才用上新分。")


if __name__ == "__main__":
    main()
