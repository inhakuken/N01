"""backfill.py — 并行补打所有还没分的对话。

服务自己补打是「每 10 分钟 50 条」，攒了几百条要等一个多小时。
这个脚本直接并发调接口，快很多。改完提示词、作废旧分之后用它。

在程序根目录执行：

    python tools/backfill.py                 并发 8
    python tools/backfill.py --workers 12    更凶一点
    python tools/backfill.py --dry-run       只看看要打多少，不调接口

它只补「还没分」的对话，已经打过的一个都不碰。
和 engine 共用 app/scoring.py：同样带前九轮语境、同样带时间戳和
speaker/persona，按 score_temps 每个温度各打一次。
"""

from __future__ import annotations

import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import accounts                            # noqa: E402
from app import memory as mem                       # noqa: E402
from app.config import Config                       # noqa: E402
from app.llm import DeepSeekClient                  # noqa: E402
from app.paths import BASE                          # noqa: E402
from app.prompts import Prompts                     # noqa: E402
from app.scoring import (ScoreJob, parse_scores,    # noqa: E402
                         score_body_of, score_persona, score_speaker)
from app.store import Store                         # noqa: E402


def plan(store: Store, prompts: Prompts, cfg,
         delay: int = 0) -> list[ScoreJob]:
    """还没分的对话 → [ScoreJob, ...]。

    speaker/persona 从 accounts.json 取，和 engine 在线打分一致；
    不传的话占位符会落成「不知道是谁」，两种分不可比。
    """
    turns = store.turns()
    todo = mem.pending_turns(turns, store.scores())

    pos: dict[str, tuple[str, int]] = {}
    by_uid: dict[str, list[dict]] = {}
    for t in turns:
        uid = str(t.get("uid"))
        rows = by_uid.setdefault(uid, [])
        pos[t["id"]] = (uid, len(rows))
        rows.append(t)

    profiles = accounts.profiles()
    speakers: dict[str, str] = {}
    personas: dict[str, str] = {}
    jobs: list[ScoreJob] = []
    for t in todo:
        uid, i = pos[t["id"]]
        if uid not in speakers:
            prof = profiles.get(uid) or {"uid": uid}
            speakers[uid] = score_speaker(cfg, uid, prof)
            personas[uid] = score_persona(cfg, uid, prof)
        jobs.append(score_body_of(
            prompts, by_uid[uid], i, lookahead=delay,
            speaker=speakers[uid], persona=personas[uid]))
    return jobs


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    args = sys.argv[1:]
    workers = 8
    if "--workers" in args:
        workers = max(1, int(args[args.index("--workers") + 1]))
    dry = "--dry-run" in args

    cfg = Config(BASE / "config.json")
    if not cfg.api_key_value():
        raise SystemExit("config.json 里没有 api_key")

    store = Store(BASE)
    prompts = Prompts(cfg)
    if not prompts.score_ready():
        raise SystemExit("打分提示词不齐，先补 系统提示词/独立打分/打分.md")
    temps = [float(x) for x in (cfg.data.get("score_temps") or [0.0])]
    samples = max(1, int(cfg.data.get("score_samples_per_temp", 1) or 1))
    weights = [float(x) for x in (cfg.data.get("score_weights") or [1.0] * len(temps))]
    store.set_score_weights(temps, weights)
    per_turn = max(1, len(temps)) * samples

    jobs = plan(store, prompts, cfg, int(cfg.data.get("score_delay_turns", 0) or 0))
    print(f"要补 {len(jobs)} 轮对话，每轮 {per_turn} 次请求，并发 {workers}")
    if dry or not jobs:
        return

    client = DeepSeekClient(cfg.api_key_value(),
                            cfg.data.get("base_url") or "https://api.deepseek.com")
    model = cfg.data.get("model") or "deepseek-chat"
    sys_prompt = prompts.score_system()

    write_lock = threading.Lock()
    counter = {"scores": 0, "failed": 0}
    t0 = time.time()

    def work(job: ScoreJob) -> None:
        last = "未知错误"
        for attempt in range(3):
            try:
                content = job.content(BASE)
                rows: list[dict] = []
                ok = False
                for temp in temps:
                    for sample in range(samples):
                        try:
                            raw = client.chat(
                                [{"role": "system", "content": sys_prompt},
                                 {"role": "user", "content": content}],
                                temperature=temp, max_tokens=16)
                            val = parse_scores(raw, 1)[0]
                            ok = True
                        except Exception:
                            val = mem.PENDING
                        rows.append({
                            "id": job.mid, "s": val, "temp": temp,
                            "sample": sample, "rev": 0, "kind": "initial",
                        })
                if not ok:
                    raise RuntimeError("这一轮所有温度都没打出来")
                with write_lock:
                    store.add_scores(rows, model)
                    counter["scores"] += len(rows)
                return
            except Exception as e:            # 网络抖动 / 解析失败，退一步再来
                last = f"{type(e).__name__}: {e}"
                time.sleep(1.5 * (attempt + 1))
        with write_lock:
            counter["failed"] += 1
            if counter["failed"] <= 3:
                print(f"  ✗ 一条没打成（{last[:60]}）")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(work, j) for j in jobs]
        for i, f in enumerate(as_completed(futures), 1):
            f.result()
            if i % 50 == 0 or i == len(futures):
                el = time.time() - t0
                print(f"  {i}/{len(futures)} 条 · 已写 {counter['scores']} 个分 "
                      f"· {el:.1f}s")

    print()
    print(f"完成：{counter['scores']} 个分，{counter['failed']} 条失败，"
          f"用时 {time.time() - t0:.1f}s")
    if counter["failed"]:
        print("失败的没写进去，再跑一次这个脚本就会补上。")


if __name__ == "__main__":
    main()
