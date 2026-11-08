# -*- coding: utf-8 -*-
"""live.py — 把「持续流进来的音频」接到链路上。

和 run_file 的区别：
  · 没有终点。音频一直来，轮次靠 ASR 的句子事件 + 防抖切
  · 音频边合成边往回调，不等整段

这层只做桥接，不实现任何识别/合成逻辑。
"""

from __future__ import annotations

import asyncio
from typing import Awaitable, Callable

import numpy as np

from .audio import float_to_pcm16, resample
from .pipeline import Pipeline
from .turns import assemble

TextSink = Callable[[dict], Awaitable[None]]
AudioSink = Callable[[np.ndarray], Awaitable[None]]


class LiveSession:
    """一通电话的运行时。start → feed* → stop。"""

    def __init__(self, pipeline: Pipeline, on_text: TextSink, on_audio: AudioSink):
        self.pipeline = pipeline
        self.on_text = on_text
        self.on_audio = on_audio
        self._asr = pipeline.asr
        self._sr = pipeline.cfg.asr.sample_rate
        self._task: asyncio.Task | None = None
        self._busy = asyncio.Lock()

    # ---------------------------------------------------------------- 生命周期

    async def start(self) -> None:
        await self._asr.__aenter__()
        self._task = asyncio.create_task(self._consume())
        await self.on_text({"type": "ready"})

    async def stop(self) -> None:
        try:
            await self._asr.finish()
        except Exception:                                # noqa: BLE001
            pass
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except (asyncio.TimeoutError, Exception):    # noqa: BLE001
                self._task.cancel()
        try:
            await self._asr.__aexit__(None, None, None)
        except Exception:                                # noqa: BLE001
            pass
        await self.on_text({"type": "closed"})

    # ---------------------------------------------------------------- 输入

    async def feed(self, x: np.ndarray, sr: int) -> None:
        """喂一段任意采样率的 float32 单声道。"""
        if x.size == 0:
            return
        x8 = resample(x, sr, self._sr)
        await self._asr.push(float_to_pcm16(x8))

    async def say(self, text: str) -> None:
        """跳过 ASR，直接当作用户说了一句（打字输入 / 联调）。"""
        text = (text or "").strip()
        if not text:
            return
        async with self._busy:
            await self.on_text({"type": "user", "text": text, "source": "text"})
            await self._respond(text)

    # ---------------------------------------------------------------- 内部

    async def _consume(self) -> None:
        try:
            async for turn in assemble(self._asr.events(),
                                       self.pipeline.cfg.debounce_ms):
                async with self._busy:
                    await self.on_text({"type": "user", "text": turn.text,
                                        "ms": turn.dur_ms, "source": "asr"})
                    await self._respond(turn.text)
        except asyncio.CancelledError:
            raise
        except Exception as e:                           # noqa: BLE001
            await self.on_text({"type": "error",
                                "message": f"{type(e).__name__}: {e}"})

    async def _respond(self, text: str) -> None:
        try:
            r = await self.pipeline.respond(text, on_audio=self.on_audio)
        except Exception as e:                           # noqa: BLE001
            await self.on_text({"type": "error",
                                "message": f"{type(e).__name__}: {e}"})
            return
        await self.on_text({"type": "reply", "text": r.reply,
                            "timings": r.timings})
