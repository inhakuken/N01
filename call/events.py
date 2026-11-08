# -*- coding: utf-8 -*-
"""events.py — 链路里流动的两种数据。

ASREvent 是「识别层往上吐的」；
Turn 是「装配层往上吐的」。
两者分清楚，上层就不用关心句子怎么拼的。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ASREvent:
    """一条识别事件。

    kind:
      started   任务已开，可以推音频了
      partial   中间结果（sentence_end=false）
      final     一句定了（sentence_end=true）
      finished  任务结束
      error     出错，text 里是原因
    """

    kind: str
    text: str = ""
    sentence_id: int = 0
    begin_ms: int = 0
    end_ms: int = 0

    def __str__(self) -> str:
        if self.kind in ("partial", "final"):
            return f"<{self.kind} #{self.sentence_id} {self.text!r}>"
        return f"<{self.kind}{' ' + self.text if self.text else ''}>"


@dataclass
class Turn:
    """一轮用户发言，可能由多句拼成。"""

    text: str
    sentences: list[str] = field(default_factory=list)
    begin_ms: int = 0
    end_ms: int = 0

    @property
    def dur_ms(self) -> int:
        return max(0, self.end_ms - self.begin_ms)
