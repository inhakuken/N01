# -*- coding: utf-8 -*-
"""memory — 记忆的规则层。

只有一份东西，改它：

    memory/memory_rules.py     遗忘曲线（B）+ 年龄分桶（七个桶 + 名额）

`app/`（主对话）从这里读，只有这一套参数。

    from memory import activation, decay, bands
    from memory.memory_rules import D_MAX, D_MIN, SMOOTH, DEFAULT_BANDS

想调「旧事记得多牢」：

    python memory/memory_rules.py     # 打印典型 B 值和当前七个桶
"""

from .memory_rules import (      # noqa: F401
    DEFAULT_BANDS,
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
    "bands", "bucket_of", "cap_of", "day_label", "DEFAULT_BANDS",
]
