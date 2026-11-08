# -*- coding: utf-8 -*-
"""activation.py — 记忆「此刻有多容易被想起来」。

**公式和参数在 `memory/memory_rules.py`**，那是唯一要改的地方。
这里只做转出，保持原来的调用方式（app 里仍然是 `activation.activation(...)`）。

    from . import activation as act
    act.activation(times, now, score)
    act.epoch(value)

改衰减速度、加桶、改名额：去 `memory/memory_rules.py`。
"""

from __future__ import annotations

import sys
from pathlib import Path

# memory 包在程序根目录；app/ 是它的子包，正常启动时根目录已在 sys.path，
# 但被别的脚本 import 时不一定，所以补一次。
_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from memory.memory_rules import (   # noqa: E402,F401
    D_MAX,
    D_MIN,
    SMOOTH,
    activation,
    bands,
    bucket_of,
    cap_of,
    day_label,
    decay,
    epoch,
)

__all__ = [
    "D_MAX", "D_MIN", "SMOOTH",
    "activation", "decay", "epoch",
    "bands", "bucket_of", "cap_of", "day_label",
]
