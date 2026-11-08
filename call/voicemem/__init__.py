# -*- coding: utf-8 -*-
"""voicemem — 语音模型专用的记忆桶。

    from .voicemem import memory_block, refresh, stale

    memory_block(engine, uid, profile)   拼出「## 记得的事」整段
    refresh(engine)                      重算每天要点（调模型）
    stale(engine)                        有没有哪天需要重算

数据：data/voice/daily.jsonl
    {"date": "2026-11-05", "n": 213, "bullets": ["…", "…"]}

为什么单独一个桶：端到端模型面对 8 万字平铺记忆，翻不到"大前天"
（实测给它 11-06 那 17 条能复述，给 11-05 那 200 多条就说想不起来）。
"""

from __future__ import annotations

from .build import refresh, stale
from .render import memory_block
from .store import DATA, DAILY, load, rows_by_day

__all__ = ["memory_block", "refresh", "stale", "load", "rows_by_day",
           "DATA", "DAILY"]


def main(argv: list[str] | None = None) -> int:
    import sys
    from pathlib import Path

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:                                    # noqa: BLE001
        pass

    root = Path(__file__).resolve().parent.parent.parent
    sys.path.insert(0, str(root))
    from app.config import Config
    from app.engine import Engine
    from app.llm import MultiClient
    from app.store import Store

    cfg = Config(root / "config.json")
    eng = Engine(cfg, Store(root), MultiClient(cfg.providers()))
    refresh(eng, force="--force" in (argv or sys.argv[1:]))
    return 0
