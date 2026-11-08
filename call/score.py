# -*- coding: utf-8 -*-
"""score.py — 给电话里的回合打分。

和聊天用同一套打分提示词、同一个后台队列、同一个 scores 存储，
只是数据源换成 data/calls.jsonl。

    python -m call.score            # 给还没打分的通话补分
    python -m call.score --all      # 全部重打

一通电话的每一句"她说的"，都会被当成一轮去评：前面几轮当语境，
让她"越聊越放松""突然说到家里"这种事能被分数体现出来。
"""

from __future__ import annotations

import sys
from pathlib import Path

from app.scoring import (ScoreJob, score_persona, score_speaker,
                         score_text, turns_text)

from . import history

CONTEXT_TURNS = 9          # 前面带几轮当语境
FUTURE_TURNS = 2           # 后面带几轮当后文


def to_turns(rows: list[dict]) -> list[dict]:
    """calls.jsonl 的行 → 打分器认识的"轮"。

    一轮 = 对方那句话 + 她回的那句。没回上的（断了）就只留对方那句。
    """
    turns: list[dict] = []
    pending: dict | None = None
    for r in rows:
        role = str(r.get("role") or "")
        if role == "user":
            pending = r
        elif role == "assistant":
            turns.append({
                "id": str(r.get("mid") or ""),
                "ts": r.get("ts"),
                "user": (pending or {}).get("text") or "",
                "reply": r.get("text") or "",
                "uid": r.get("uid") or "",
                "name": r.get("name") or "",
                "call_id": r.get("call_id") or "",
            })
            pending = None
    if pending:
        turns.append({
            "id": str(pending.get("mid") or ""),
            "ts": pending.get("ts"),
            "user": pending.get("text") or "",
            "reply": "",
            "uid": pending.get("uid") or "",
            "name": pending.get("name") or "",
            "call_id": pending.get("call_id") or "",
        })
    return [t for t in turns if t["id"]]


def submit_call(engine, call_id: str = "", *, only_missing: bool = True) -> int:
    """把通话回合排进打分队列。返回排了几条。"""
    if engine is None or not getattr(engine, "scorer", None):
        return 0
    if not getattr(engine, "prompts", None) or not engine.prompts.score_ready():
        return 0

    history.ensure_ids()
    rows = [r for r in history.load() if not call_id or r.get("call_id") == call_id]
    if not rows:
        return 0

    grouped: dict[str, list[dict]] = {}
    for r in rows:
        grouped.setdefault(str(r.get("call_id") or ""), []).append(r)

    scores = engine.store.scores()
    n = 0
    for cid, grows in grouped.items():
        turns = to_turns(grows)
        if not turns:
            continue
        uid = str(turns[0].get("uid") or "")
        name = str(turns[0].get("name") or "")
        try:
            speaker = score_speaker(engine.cfg, uid) if uid else (name or "一位来电者")
            persona = score_persona(engine.cfg, uid, {}) if uid else ""
        except Exception:                                # noqa: BLE001
            speaker, persona = name or "一位来电者", ""

        for i, t in enumerate(turns):
            if only_missing and t["id"] in scores:
                continue
            ctx = turns[max(0, i - CONTEXT_TURNS):i]
            future = turns[i + 1:i + 1 + FUTURE_TURNS]
            try:
                body = engine.prompts.score_one(
                    turns_text(ctx), score_text(t),
                    future=turns_text(future),
                    speaker=speaker, persona=persona)
            except Exception:                            # noqa: BLE001
                continue
            if not body:
                continue
            job = ScoreJob(mid=t["id"], body=body,
                           context_paths=[], target_paths=[], future_paths=[])
            try:
                engine.scorer.submit(job, rev=engine.store.rev_of(job.mid) + 1,
                                     kind="call")
                n += 1
            except Exception:                            # noqa: BLE001
                continue
    return n


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:                                    # noqa: BLE001
        pass

    root = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(root))
    from app.config import Config
    from app.engine import Engine
    from app.llm import MultiClient
    from app.store import Store

    only_missing = "--all" not in (argv or sys.argv[1:])
    cfg = Config(root / "config.json")
    eng = Engine(cfg, Store(root), MultiClient(cfg.providers()))
    n = submit_call(eng, only_missing=only_missing)
    fixed = history.ensure_ids()
    print(f"补 id: {fixed} 条 | 排进打分: {n} 轮")

    if n:
        # 打分是后台线程，进程一退队列就没了 —— 必须等它跑完
        import time
        t0 = time.time()
        q = getattr(eng.scorer, "q", None)
        while q is not None and getattr(q, "unfinished_tasks", 0) > 0:
            if time.time() - t0 > 600:
                print("等了 10 分钟还没跑完，先退出（剩下的下次再补）")
                break
            time.sleep(0.5)
        print(f"打分完成，用时 {time.time() - t0:.0f}s")
    print("分数写进 data/scores.jsonl")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
