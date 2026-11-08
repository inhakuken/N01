"""tools/recall_backfill.py — 按对话的时间顺序，把历史里的「想起」补跑一遍。

和她在线时干的完全一样：同一套快照切分（ctx_days 个自然日前的 0 点）、
同一份 `独立想起/想起.md`、同一个去重窗口。区别只是「这一轮」换成历史里的
每一轮，按它自己的时间戳排。

分数用的是**现在**的分数，所以回放出来的快照和当时真正发出去的会有细微差别
（那时候这一轮可能还没打分）。

用法
    python tools/recall_backfill.py               全跑
    python tools/recall_backfill.py --limit 20    先试 20 轮
    python tools/recall_backfill.py --dry         只算不写
    python tools/recall_backfill.py --workers 8   并发数（默认 6）

可重复跑：已经记过的（旧话, 想起轮）不会写第二遍。
"""

from __future__ import annotations

import argparse
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

from app import accounts, recall                    # noqa: E402
from app.config import Config                           # noqa: E402
from app.engine import Engine                           # noqa: E402
from app.llm import DeepSeekClient                      # noqa: E402
from app.store import Store                             # noqa: E402

RECALL_FILE = BASE / "data" / "recall.jsonl"


def _epoch(value) -> float | None:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return None


def build_jobs(eng: Engine, turns: list[dict], names: dict[str, str],
               limit: int = 0, since: str = "") -> list[dict]:
    """每一轮能判断的，做成一个任务。没有旧事可看的轮次直接跳过。"""
    floor = _epoch(since) if since else None
    jobs: list[dict] = []
    for t in turns:
        reply = str(t.get("reply") or "").strip()
        ts = str(t.get("ts") or "")
        if not reply or not ts:
            continue
        at = _epoch(ts)
        if floor is not None and (at is None or at < floor):
            continue
        cands = eng.snapshot_candidates(ts, turns, names)
        if not cands:
            continue
        jobs.append({
            "ts": ts,
            "reply": reply,
            "message": str(t.get("user") or ""),
            "candidates": cands,
            "turn_id": str(t.get("id") or ""),
            "uid": str(t.get("uid") or ""),
        })
        if limit and len(jobs) >= limit:
            break
    return jobs


def judge_one(eng: Engine, job: dict) -> int:
    """问一次模型：这一轮是从第几句想起来的。返回编号，失败返回 0。"""
    body = eng.prompts.recall_body(
        reply=job["reply"], message=job["message"],
        candidates=recall.candidates_text(job["candidates"]))
    raw = eng.client.chat(
        [{"role": "system", "content": eng.prompts.recall_system()},
         {"role": "user", "content": body}],
        temperature=float(eng.cfg.data.get("recall_temperature", 0.2)),
        max_tokens=8)
    return recall.parse_choice(raw, len(job["candidates"]))


def replay(jobs: list[dict], picks: list[int], window_min: float,
           done: set[tuple[str, str]], names: dict[str, str]) -> list[dict]:
    """按时间顺序重放判断结果：同一个窗口里只留第一次。"""
    window = max(0.0, float(window_min)) * 60.0
    last: dict[str, float] = {}
    rows: list[dict] = []
    for job, n in sorted(zip(jobs, picks), key=lambda x: x[0]["ts"]):
        if n <= 0:
            continue
        c = job["candidates"][n - 1]
        mid = str(c.get("id") or "")
        key = (mid, str(job["turn_id"]))
        if key in done:
            continue
        # 和在线判断同一条兜底：对方这一轮几乎原样又说了一遍，不算想起
        if recall.is_echo(c.get("text"), job.get("message")):
            continue
        now = _epoch(job["ts"])
        if mid and now is not None and window > 0:
            prev = last.get(mid)
            if prev is not None and 0 <= now - prev < window:
                continue
        rows.append(recall.make(
            ts=job["ts"], text=c.get("text"), at=c.get("at"),
            uid=c.get("uid"), mem_id=mid, turn_id=job["turn_id"],
            kind="backfill"))
        done.add(key)
        if mid and now is not None:
            last[mid] = now
    return rows


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="最多跑几轮（0 = 全跑）")
    ap.add_argument("--workers", type=int, default=6, help="并发请求数")
    ap.add_argument("--dry", action="store_true", help="只算不写")
    ap.add_argument("--since", default="", help="只跑这个时间之后的轮次，如 2026-11-05")
    args = ap.parse_args()

    cfg = Config(BASE / "config.json")
    # 补跑时不要打分、也不要起在线判断线程，只借引擎拼快照
    cfg.data["score_async"] = False
    cfg.data["recall_judge"] = False
    eng = Engine(cfg, Store(BASE),
                 DeepSeekClient(cfg.api_key_value(), cfg.base_url, cfg.model))
    if not eng.prompts.recall_ready():
        print("提示词没配好：系统提示词/独立想起/想起.md 需要「系统」和「标准」两段")
        return

    turns = eng.store.turns()
    names = {str(p["uid"]): str(p.get("name") or "")
             for p in (accounts.profile("00").get("all_people") or [])}

    print("整理每一轮的旧事快照 …", flush=True)
    jobs = build_jobs(eng, turns, names, limit=args.limit, since=args.since)
    print(f"可判断 {len(jobs)} 轮（总 {len(turns)} 轮）", flush=True)
    if not jobs:
        print("没有可跑的历史。")
        return

    window = float(cfg.data.get("recall_dedupe_minutes", 30))
    existing = recall.entries(RECALL_FILE)
    done = {(str(r.get("id")), str(r.get("from"))) for r in existing}
    print(f"已有 {len(existing)} 条记录，窗口 {window:g} 分钟，"
          f"并发 {args.workers} …", flush=True)

    picks: list[int] = [0] * len(jobs)
    lock = threading.Lock()
    finished = 0
    started = datetime.now()

    def run(i: int) -> None:
        nonlocal finished
        picks[i] = judge_one(eng, jobs[i])
        with lock:
            finished += 1
            if finished % 50 == 0 or finished == len(jobs):
                pct = finished * 100 // len(jobs)
                print(f"  判断 {finished}/{len(jobs)}（{pct}%）", flush=True)

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(run, i) for i in range(len(jobs))]
        for f in as_completed(futures):
            f.result()

    rows = replay(jobs, picks, window, done, names)
    hit = sum(1 for n in picks if n > 0)
    print(f"判断命中 {hit} 次，窗口内重复压掉 {hit - len(rows)} 次，"
          f"新写入 {len(rows)} 行", flush=True)
    print(f"耗时 {(datetime.now() - started).total_seconds():.0f} 秒", flush=True)

    if args.dry:
        print("\n--dry，不写盘。前 10 行预览：")
        for r in rows[:10]:
            print("  " + recall.line(r, names))
        return

    recall.append(RECALL_FILE, rows)
    print(f"\n写入 {RECALL_FILE}")
    for r in rows[:5]:
        print("  " + recall.line(r, names))
    if len(rows) > 5:
        print(f"  …… 共 {len(rows)} 行")


if __name__ == "__main__":
    main()
