# -*- coding: utf-8 -*-
"""omni.py — 千问端到端实时语音（qwen3.8-omni-flash-realtime）。

和级联那条路的区别：
    级联：VAD → ASR → DeepSeek → Qwen3-TTS，四段各自可控
    端到端：一个模型吃音频、吐音频，自带 VAD、打断、语气

协议（从归档的 call/client.py 里抠出来的）：
    连 wss://{workspace}.{host}/api-ws/v1/realtime
    → 等 session.created
    → session.update（音色、格式、instructions、服务端 VAD）
    → 二进制 PCM16 16k 持续上行
    → response.audio.delta（base64 PCM 24k）下行

音色：session.voice 既可以是预置名（Tina / Cici…），
也可以是自己复刻出来的 `qwen-voice-xxxx`（见 call/clone_voice.py）。
"""

from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import dataclass, field
from typing import Awaitable, Callable

try:
    import websockets
except ImportError:                                     # pragma: no cover
    websockets = None


@dataclass
class OmniConfig:
    api_key: str = ""
    workspace_id: str = ""
    host: str = "cn-beijing.maas.aliyuncs.com"
    model: str = "qwen3.8-omni-flash-realtime"
    voice: str = "Tina"
    instructions: str = ""
    temperature: float = 0.8
    silence_ms: int = 800            # 服务端 VAD：静音多久算说完
    asr_hint: str = "qwen3-asr-flash-realtime"
    # 接通后她先说一句。目的是把 instructions 的 prefill 放在"等接通"的时候，
    # 而不是等你开口之后。留空 = 不主动开口。
    opening: str = ""

    @property
    def url(self) -> str:
        # 必须带 ?model=，否则服务端不知道起哪个模型，握手后一条消息都不发
        from urllib.parse import quote
        return (f"wss://{self.workspace_id}.{self.host}/api-ws/v1/realtime"
                f"?model={quote(self.model)}")

    def check(self) -> None:
        if not self.api_key:
            raise ValueError("缺少 api_key（config.json 的 call_api_key / omni_api_key）")
        if not self.workspace_id:
            raise ValueError("缺少 workspace_id（config.json 的 call_workspace_id）")


TextSink = Callable[[dict], Awaitable[None]]
AudioSink = Callable[[bytes], Awaitable[None]]      # PCM16 24k


class OmniCall:
    name = "omni"

    def __init__(self, cfg: OmniConfig, on_text: TextSink, on_audio: AudioSink):
        self.cfg = cfg
        self.on_text = on_text
        self.on_audio = on_audio
        self._ws = None
        self._task: asyncio.Task | None = None
        self._reply: list[str] = []
        self._closed = False

    # ---------------------------------------------------------------- 生命周期

    async def start(self) -> None:
        if websockets is None:
            raise RuntimeError("没装 websockets")
        self.cfg.check()

        self._ws = await websockets.connect(
            self.cfg.url,
            additional_headers={
                "Authorization": f"Bearer {self.cfg.api_key}",
                "OpenAI-Beta": "realtime=v1",
            },
            max_size=None,
            ping_interval=20,
            ping_timeout=20,
        )

        # 必须等 session.created 之后再 update，否则改动会被忽略
        while True:
            raw = await asyncio.wait_for(self._ws.recv(), timeout=15)
            if isinstance(raw, bytes):
                continue
            ev = json.loads(raw)
            if ev.get("type") == "session.created":
                break
            if ev.get("type") == "error":
                raise RuntimeError(self._err_text(ev))

        await self._ws.send(json.dumps({"type": "session.update",
                                        "session": self._session()},
                                       ensure_ascii=False))
        self._task = asyncio.create_task(self._recv_loop())
        if self.cfg.opening:
            await self._opening(self.cfg.opening)
        await self.on_text({"type": "ready", "mode": "omni",
                            "voice": self.cfg.voice})

    async def close(self) -> None:
        self._closed = True
        if self._task is not None:
            self._task.cancel()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:                            # noqa: BLE001
                pass
        await self.on_text({"type": "closed"})

    async def push(self, pcm: bytes) -> None:
        """上行：PCM16 16k 单声道。

        注意**不能发二进制帧**，服务端会 1003 拒绝；
        音频必须 base64 塞进 input_audio_buffer.append。
        """
        if self._ws is None or not pcm or self._closed:
            return
        try:
            await self._ws.send(json.dumps({
                "type": "input_audio_buffer.append",
                "audio": base64.b64encode(pcm).decode("ascii"),
            }))
        except Exception:                                # noqa: BLE001
            pass

    async def interrupt(self) -> None:
        """主动打断（服务端 VAD 通常已经自己处理了）。"""
        if self._ws is not None:
            try:
                await self._ws.send(json.dumps({"type": "response.cancel"}))
            except Exception:                            # noqa: BLE001
                pass

    async def inject_memory(self, text: str) -> bool:
        """在她开口之前，把一条记忆作为用户消息插进会话。

        用于「那前天呢」这类追问：提示词里她不去翻，就当场把那天要点递过去。
        不触发回复——她的回答仍由她自己的 VAD 那轮产生。
        """
        if self._ws is None or not text:
            return False
        try:
            await self._ws.send(json.dumps({
                "type": "conversation.item.create",
                "item": {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": text}]},
            }, ensure_ascii=False))
            return True
        except Exception:                                # noqa: BLE001
            return False

    async def send_video(self, mp4: bytes, text: str = "",
                         respond: bool = False) -> bool:
        """往会话里塞一段视频（画面）。

        默认只塞不触发回复——她会在下一次开口时带着这个画面说话。
        想让她立刻反应就把 respond 设成 True。
        """
        if self._ws is None or not mp4:
            return False
        from .video import data_url
        content: list[dict] = []
        if text:
            content.append({"type": "input_text", "text": text})
        content.append({"type": "input_video", "video_url": data_url(mp4)})
        try:
            await self._ws.send(json.dumps({
                "type": "conversation.item.create",
                "item": {"type": "message", "role": "user", "content": content},
            }, ensure_ascii=False))
            if respond:
                await self._ws.send(json.dumps({"type": "response.create"}))
            return True
        except Exception:                                # noqa: BLE001
            return False

    async def _opening(self, text: str) -> None:
        """接通先让她开口。

        instructions 有 30k token 时，第一轮要 prefill 4 秒。
        把这句放在"接通"这一刻，用户还在等耳朵，4 秒就藏进去了；
        等他真正说话，上下文已经在 KV 里。
        """
        assert self._ws is not None
        try:
            await self._ws.send(json.dumps({
                "type": "conversation.item.create",
                "item": {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": text}]},
            }, ensure_ascii=False))
            await self._ws.send(json.dumps({"type": "response.create"}))
        except Exception:                                # noqa: BLE001
            pass

    # ---------------------------------------------------------------- 内部

    def _session(self) -> dict:
        session: dict = {
            "modalities": ["text", "audio"],
            "voice": self.cfg.voice,
            "temperature": self.cfg.temperature,
            "output_audio_format": "pcm",
            "input_audio_format": "pcm",
            "input_audio_transcription": {"model": self.cfg.asr_hint},
            "turn_detection": {
                "type": "server_vad",
                "threshold": 0.5,
                "prefix_padding_ms": 200,
                "silence_duration_ms": int(self.cfg.silence_ms),
            },
        }
        if self.cfg.instructions:
            session["instructions"] = self.cfg.instructions
        return session

    async def _recv_loop(self) -> None:
        assert self._ws is not None
        try:
            async for raw in self._ws:
                if isinstance(raw, bytes):
                    continue
                try:
                    ev = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                await self._handle(ev)
        except asyncio.CancelledError:
            raise
        except Exception as e:                           # noqa: BLE001
            if not self._closed:
                await self.on_text({"type": "error",
                                    "message": f"连接断开：{type(e).__name__}: {e}"})
        finally:
            if not self._closed:
                await self.on_text({"type": "closed"})

    async def _handle(self, ev: dict) -> None:
        kind = str(ev.get("type") or "")

        if kind == "response.audio.delta":
            data = base64.b64decode(ev.get("delta") or "")
            if data:
                await self.on_audio(data)

        elif kind == "response.audio_transcript.delta":
            d = str(ev.get("delta") or "")
            if d:
                self._reply.append(d)
                await self.on_text({"type": "reply_delta", "text": d})

        elif kind == "conversation.item.input_audio_transcription.completed":
            text = str(ev.get("transcript") or "").strip()
            if text:
                await self.on_text({"type": "user", "text": text,
                                    "source": "asr"})

        elif kind == "conversation.item.input_audio_transcription.delta":
            d = str(ev.get("delta") or "")
            if d:
                # 半截转写：让桥接层有机会在她开口前补记忆
                await self.on_text({"type": "user_partial", "text": d})

        elif kind == "input_audio_buffer.speech_started":
            await self.on_text({"type": "user_started"})

        elif kind == "response.done":
            text = "".join(self._reply).strip()
            self._reply = []
            resp = ev.get("response") or {}
            usage = resp.get("usage") or {}
            await self.on_text({"type": "reply", "text": text,
                                "timings": {"usage": usage},
                                "interrupted": bool(ev.get("interrupted"))})

        elif kind == "error":
            await self.on_text({"type": "error", "message": self._err_text(ev)})

    @staticmethod
    def _err_text(ev: dict) -> str:
        e = ev.get("error") or {}
        if isinstance(e, dict):
            return f"{e.get('code', '')} {e.get('message', '')}".strip()
        return str(e)
