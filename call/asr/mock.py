# -*- coding: utf-8 -*-
"""asr/mock.py — 不需要账号、不需要网络的假识别器。

它按「推了多少音频」来吐句子，所以行为和真实流式 ASR 同构：
中间结果 → 最终结果 → 结束。用来跑通链路、写回归测试。
"""

from __future__ import annotations

import asyncio
from typing import AsyncIterator

from ..events import ASREvent
from .base import ASRStream


class MockASR(ASRStream):
    name = "mock"

    def __init__(self, lines: list[str] | None = None,
                 segment_ms: int = 2000, sr: int = 8000):
        self.lines = lines or ["今天有点累，不太想说话。", "嗯，还好。"]
        self.segment_ms = segment_ms
        self.sr = sr
        self._q: asyncio.Queue[ASREvent | None] = asyncio.Queue()
        self._ms = 0.0
        self._i = 0
        self._partial_done = False

    async def __aenter__(self) -> "MockASR":
        await self._q.put(ASREvent("started"))
        return self

    async def __aexit__(self, *exc) -> None:
        pass

    async def push(self, pcm: bytes) -> None:
        if not pcm:
            return
        self._ms += (len(pcm) / 2) / self.sr * 1000
        line = self.lines[min(self._i, len(self.lines) - 1)]

        # 60% 处吐一个中间结果
        if not self._partial_done and self._ms >= (self._i + 0.6) * self.segment_ms:
            self._partial_done = True
            await self._q.put(ASREvent("partial", text=line[:max(2, len(line) // 2)],
                                       sentence_id=self._i + 1))

        # 满一段吐最终结果
        while self._i < len(self.lines) and self._ms >= (self._i + 1) * self.segment_ms:
            await self._q.put(ASREvent(
                "final", text=self.lines[self._i],
                sentence_id=self._i + 1,
                begin_ms=int(self._i * self.segment_ms),
                end_ms=int((self._i + 1) * self.segment_ms)))
            self._i += 1
            self._partial_done = False

    async def finish(self) -> None:
        # 音频不够一整段也把当前这句吐出来，否则测试会少一轮
        if self._i < len(self.lines) and self._ms > 200:
            await self._q.put(ASREvent(
                "final", text=self.lines[self._i],
                sentence_id=self._i + 1,
                begin_ms=int(self._i * self.segment_ms),
                end_ms=int(self._ms)))
            self._i += 1
        await self._q.put(ASREvent("finished"))
        await self._q.put(None)

    async def _iter(self) -> AsyncIterator[ASREvent]:
        while True:
            ev = await self._q.get()
            if ev is None:
                return
            yield ev

    def events(self) -> AsyncIterator[ASREvent]:
        return self._iter()
