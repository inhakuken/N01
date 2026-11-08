# -*- coding: utf-8 -*-
"""asr/aliyun.py — 阿里百炼 fun-asr-flash-8k-realtime。

协议（官方 WebSocket 接入指南）：
    连上 → run-task → task-started → 二进制 PCM 持续推
         → result-generated ×N → finish-task → task-finished

服务端事件只关心 result-generated 里的 sentence：
    sentence.sentence_end     true = 这句定了，false = 中间结果
    sentence.sentence_begin   新句子开始
    sentence.heartbeat        true = 心跳包，直接跳过
    sentence.sentence_id      句序号，从 1 开始

要点：
  · 8k 模型只支持 8000Hz + 中文，别传别的
  · heartbeat=true 且持续发静音，否则静音超时会断
  · max_sentence_silence 就是「服务端 VAD 断句」的旋钮
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import AsyncIterator

from ..config import ASRConfig
from ..events import ASREvent
from .base import ASRStream

try:
    import websockets
except ImportError:                                     # pragma: no cover
    websockets = None


class AliyunASRError(RuntimeError):
    pass


class AliyunASR(ASRStream):
    name = "aliyun"

    def __init__(self, cfg: ASRConfig):
        self.cfg = cfg
        self._task_id = str(uuid.uuid4())
        self._audio_q: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._event_q: asyncio.Queue[ASREvent | None] = asyncio.Queue()
        self._ws = None
        self._sender: asyncio.Task | None = None
        self._receiver: asyncio.Task | None = None

    # ---------------------------------------------------------------- 生命周期

    async def __aenter__(self) -> "AliyunASR":
        if websockets is None:
            raise AliyunASRError("没装 websockets：pip install websockets")
        self.cfg.check()

        headers = {"Authorization": f"Bearer {self.cfg.api_key}"}
        self._ws = await websockets.connect(
            self.cfg.url,
            additional_headers=headers,
            max_size=None,
            ping_interval=20,
            ping_timeout=20,
        )

        await self._ws.send(json.dumps(self._run_task_msg()))
        await self._wait_started()

        self._sender = asyncio.create_task(self._send_loop())
        self._receiver = asyncio.create_task(self._recv_loop())
        return self

    async def __aexit__(self, *exc) -> None:
        for t in (self._sender, self._receiver):
            if t and not t.done():
                t.cancel()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:                            # noqa: BLE001
                pass

    # ---------------------------------------------------------------- 对外

    async def push(self, pcm: bytes) -> None:
        if pcm:
            await self._audio_q.put(pcm)

    async def finish(self) -> None:
        await self._audio_q.put(None)
        if self._sender:
            await self._sender                     # 把缓冲发完再发 finish-task
        assert self._ws is not None
        await self._ws.send(json.dumps({
            "header": {"action": "finish-task", "task_id": self._task_id,
                       "streaming": "duplex"},
            "payload": {"input": {}},
        }))

    def events(self) -> AsyncIterator[ASREvent]:
        return self._iter_events()

    async def _iter_events(self) -> AsyncIterator[ASREvent]:
        while True:
            ev = await self._event_q.get()
            if ev is None:
                return
            yield ev

    # ---------------------------------------------------------------- 内部

    def _run_task_msg(self) -> dict:
        params: dict = {
            "format": "pcm",
            "sample_rate": self.cfg.sample_rate,
            "language_hints": [self.cfg.language],
            "max_sentence_silence": self.cfg.max_sentence_silence,
            "heartbeat": self.cfg.heartbeat,
        }
        if self.cfg.speech_noise_threshold is not None:
            params["speech_noise_threshold"] = self.cfg.speech_noise_threshold
        return {
            "header": {"action": "run-task", "task_id": self._task_id,
                       "streaming": "duplex"},
            "payload": {
                "task_group": "audio",
                "task": "asr",
                "function": "recognition",
                "model": self.cfg.model,
                "parameters": params,
                "input": {},
            },
        }

    async def _wait_started(self) -> None:
        assert self._ws is not None
        while True:
            msg = await asyncio.wait_for(self._ws.recv(), timeout=15)
            if isinstance(msg, bytes):
                continue
            ev = json.loads(msg)
            event = ev.get("header", {}).get("event")
            if event == "task-started":
                return
            if event == "task-failed":
                h = ev.get("header", {})
                raise AliyunASRError(
                    f"{h.get('error_code')}: {h.get('error_message')}")

    async def _send_loop(self) -> None:
        assert self._ws is not None
        try:
            while True:
                item = await self._audio_q.get()
                if item is None:
                    return
                await self._ws.send(item)
        except asyncio.CancelledError:
            raise
        except Exception:                                # noqa: BLE001
            pass

    async def _recv_loop(self) -> None:
        assert self._ws is not None
        try:
            async for msg in self._ws:
                if isinstance(msg, bytes):
                    continue
                ev = json.loads(msg)
                header = ev.get("header", {})
                event = header.get("event")

                if event == "result-generated":
                    parsed = self._parse_sentence(ev)
                    if parsed is not None:
                        await self._event_q.put(parsed)
                elif event == "task-finished":
                    await self._event_q.put(ASREvent("finished"))
                    return
                elif event == "task-failed":
                    await self._event_q.put(ASREvent(
                        "error",
                        text=f"{header.get('error_code')}: "
                             f"{header.get('error_message')}"))
                    return
        except asyncio.CancelledError:
            raise
        except Exception as e:                           # noqa: BLE001
            await self._event_q.put(ASREvent("error", text=f"{type(e).__name__}: {e}"))
        finally:
            await self._event_q.put(None)

    @staticmethod
    def _parse_sentence(ev: dict) -> ASREvent | None:
        out = (ev.get("payload") or {}).get("output") or {}
        s = out.get("sentence")
        if not isinstance(s, dict):
            return None
        if s.get("heartbeat"):                           # 心跳包，跳过
            return None
        text = str(s.get("text") or "")
        if not text.strip():
            return None
        return ASREvent(
            kind="final" if s.get("sentence_end") else "partial",
            text=text,
            sentence_id=int(s.get("sentence_id") or 0),
            begin_ms=int(s.get("begin_time") or 0),
            end_ms=int(s.get("end_time") or 0),
        )
