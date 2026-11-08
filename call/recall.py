# -*- coding: utf-8 -*-
"""recall.py — 电话里的「想起」判断。

和聊天用同一个判断器（engine.recollect）、同一份提示词（独立想起/想起.md）、
同一个文件（data/recall.jsonl）。

差别只在候选从哪来：
    聊天   用当时拼进上下文的那些旧事
    电话   用时间线里的旧话（聊天记录 + 更早的电话）

挂断后跑一遍，不挡通话。
"""

from __future__ import annotations

import sys
from pathlib import Path

from . import history

MAX_CANDIDATES = 40        # 一次判断最多给多少句旧话


def _recall_path() -> Path:
    return history.N01 / "data" / "recall.jsonl"


def judged_ids() -> set[str]:
    """已经判断过的通话轮次（recall.jsonl 里的 from）。"""
    out: set[str] = set()
    p = _recall_path()
    if not p.exists():
        return out
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            if '"from"' not in line:
                continue
            try:
                import json
                row = json.loads(line)
            except Exception:                        # noqa: BLE001
                continue
            fid = str(row.get("from") or "")
            if "-" in fid:                           # 只有通话轮次长这样
                out.add(fid)
    except Exception:                                # noqa: BLE001
        pass
    return out


def _chat_candidates(engine, before_ts: str) -> list[dict]:
    """聊天记录里的旧话，只要在这条时间之前的。"""
    out: list[dict] = []
    try:
        for t in engine.store.turns()[-400:]:
            ts = str(t.get("ts") or "")
            if before_ts and ts >= before_ts:
                continue
            text = str(t.get("user") or "").strip()
            if not text:
                continue
            out.append({"id": str(t.get("id") or ""), "at": ts, "text": text,
                        "uid": str(t.get("uid") or ""), "who": ""})
    except Exception:                                # noqa: BLE001
        pass
    return out


def submit(engine, call_id: str = "") -> int:
    """给这通电话里她说的每一句排一次想起判断。返回排了几条。"""
    if engine is None or not getattr(engine, "recollect", None):
        return 0

    history.ensure_ids()
    rows = [r for r in history.load() if not call_id or r.get("call_id") == call_id]
    if not rows:
        return 0

    done = judged_ids()
    # 电话里对方说过的旧话，也能被想起来
    call_users = [
        {"id": str(r.get("mid") or ""), "at": str(r.get("ts") or ""),
         "text": str(r.get("text") or ""), "uid": str(r.get("uid") or ""),
         "who": str(r.get("name") or "")}
        for r in rows if r.get("role") == "user"
    ]

    n = 0
    pending_user = ""
    for r in rows:
        if r.get("role") == "user":
            pending_user = str(r.get("text") or "")
            continue
        if r.get("role") != "assistant":
            continue
        mid = str(r.get("mid") or "")
        ts = str(r.get("ts") or "")
        reply = str(r.get("text") or "")
        pending = pending_user
        pending_user = ""
        if not mid or not reply or mid in done:
            continue

        cands = [c for c in call_users if c["at"] < ts and c["id"] != mid and c["text"]]
        cands += _chat_candidates(engine, ts)
        cands.sort(key=lambda c: c["at"])
        cands = cands[-MAX_CANDIDATES:]
        if not cands:
            continue
        try:
            engine.recollect.submit(reply=reply, message=pending,
                                    candidates=cands, turn_id=mid,
                                    ts=ts, uid=str(r.get("uid") or ""))
            n += 1
        except Exception:                            # noqa: BLE001
            continue
    return n


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:                                # noqa: BLE001
        pass

    root = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(root))
    from app.config import Config
    from app.engine import Engine
    from app.llm import MultiClient
    from app.store import Store

    cfg = Config(root / "config.json")
    eng = Engine(cfg, Store(root), MultiClient(cfg.providers()))
    n = submit(eng)
    print(f"排进想起判断: {n} 条")

    if n:
        import time
        q = getattr(eng.recollect, "q", None)
        t0 = time.time()
        while q is not None and getattr(q, "unfinished_tasks", 0) > 0:
            if time.time() - t0 > 300:
                print("等太久，先退出")
                break
            time.sleep(0.5)
        print(f"判断完成，用时 {time.time() - t0:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
