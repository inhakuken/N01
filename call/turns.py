# -*- coding: utf-8 -*-
"""turns.py — 句子事件 → 一轮发言。

为什么需要这层：
服务端的 sentence_end 是**句级**的，一段话有三句就给你三次。
但对话的一轮是**人说话的一段**。所以这里做防抖：

    收到最后一句 → 等 debounce_ms → 期间没新句子 → 这一轮结束

这也是「沉默」的第一个旋钮：debounce 越大，越愿意等对方接着说。
"""

from __future__ import annotations

import asyncio
from typing import AsyncIterator

from .events import ASREvent, Turn


class TurnAssemblerError(RuntimeError):
    pass


async def assemble(events, debounce_ms: int = 600) -> AsyncIterator[Turn]:
    """把 ASREvent 流拼成 Turn 流。

    events 可以是任何 AsyncIterator[ASREvent]（协议实现自己决定）。
    """
    q: asyncio.Queue[ASREvent | None] = asyncio.Queue()

    async def pump() -> None:
        try:
            async for ev in events:
                await q.put(ev)
        except Exception as e:                          # noqa: BLE001
            await q.put(ASREvent("error", text=f"{type(e).__name__}: {e}"))
        finally:
            await q.put(None)

    pump_task = asyncio.create_task(pump())
    loop = asyncio.get_running_loop()

    buf: list[str] = []
    begin_ms = end_ms = 0
    deadline: float | None = None

    try:
        while True:
            timeout = None if deadline is None else max(0.0, deadline - loop.time())
            try:
                ev = await asyncio.wait_for(q.get(), timeout)
            except asyncio.TimeoutError:
                # 到点了：防抖窗口过去，这一轮结束
                if buf:
                    yield Turn(text="".join(buf).strip(),
                               sentences=list(buf), begin_ms=begin_ms, end_ms=end_ms)
                    buf.clear()
                    begin_ms = end_ms = 0
                deadline = None
                continue

            if ev is None:
                break
            if ev.kind == "error":
                raise TurnAssemblerError(ev.text)
            if ev.kind != "final" or not ev.text.strip():
                continue

            buf.append(ev.text)
            begin_ms = begin_ms or ev.begin_ms
            end_ms = ev.end_ms or end_ms
            deadline = loop.time() + debounce_ms / 1000.0
    finally:
        pump_task.cancel()

    if buf:
        yield Turn(text="".join(buf).strip(), sentences=list(buf),
                   begin_ms=begin_ms, end_ms=end_ms)
