# -*- coding: utf-8 -*-
"""asr/base.py — 流式识别客户端的唯一契约。

上层（pipeline / turns）只认这个协议：
  · 进：PCM16 字节，随便切
  · 出：ASREvent 流
换供应商 = 再写一个实现，别的都不用动。
"""

from __future__ import annotations

from typing import AsyncIterator, Protocol, runtime_checkable

from ..events import ASREvent


@runtime_checkable
class ASRStream(Protocol):
    name: str

    async def __aenter__(self) -> "ASRStream": ...

    async def __aexit__(self, *exc) -> None: ...

    async def push(self, pcm: bytes) -> None:
        """推一段 PCM16。采样率由实现自己负责（8k / 16k）。"""
        ...

    async def finish(self) -> None:
        """告诉服务端音频完了，后面还会有收尾事件。"""
        ...

    def events(self) -> AsyncIterator[ASREvent]:
        """事件流，遇到 finished / error 后结束。"""
        ...
