# -*- coding: utf-8 -*-
"""rtc_agent.py — 用 LiveKit 把打电话搬到 WebRTC 上。

    python -m call.rtc_agent                 # 加入房间，等对方进来
    python -m call.rtc_agent --room call-01

它做的事只有桥接：
    房间里的对方麦克风 → 48k 重采样到 16k → omni.push()
    omni 吐出来的 24k 音频 → 重采样到 48k → 发布成一条音轨

ASR / LLM / TTS 一行没改，还是 call.omni 那套。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import numpy as np

N01 = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(N01))

from livekit import rtc                       # noqa: E402

from call.audio import resample              # noqa: E402
from call.config import CallConfig           # noqa: E402
from call.omni import OmniCall, OmniConfig   # noqa: E402
from call.rtc_token import creds, make_token  # noqa: E402

IN_SR = 16000      # omni 上行
OUT_SR = 24000     # omni 下行
RTC_SR = 48000     # 房间里的采样率
FRAME_MS = 10      # 发布音频的帧长


def _resample_i16(x: np.ndarray, sr_in: int, sr_out: int) -> np.ndarray:
    if sr_in == sr_out or x.size == 0:
        return x
    f = x.astype(np.float32) / 32768.0
    y = resample(f, sr_in, sr_out)
    return np.clip(y * 32767.0, -32768, 32767).astype(np.int16)


def _instructions() -> str:
    try:
        from app.config import Config
        from app.store import Store
        from app.llm import MultiClient
        from app.engine import Engine
        from call.prompt import make_instructions

        cfg = Config(N01 / "config.json")
        eng = Engine(cfg, Store(N01), MultiClient(cfg.providers()))
        return make_instructions(eng, "00", {})
    except Exception as e:                              # noqa: BLE001
        print(f"[warn] 拼提示词失败，用空 instructions：{type(e).__name__}: {e}")
        return ""


class Bridge:
    def __init__(self, room_name: str):
        self.room_name = room_name
        self.cfg = CallConfig.load()
        self.omni: OmniCall | None = None
        self.source: rtc.AudioSource | None = None
        self.room = rtc.Room()
        self._played = 0

    # ---------------------------------------------------------------- 启动

    async def start(self) -> None:
        url, _, _ = creds()
        token = make_token(self.room_name, "agent-空", "空", days=1)

        self.source = rtc.AudioSource(RTC_SR, 1)
        track = rtc.LocalAudioTrack.create_audio_track("voice", self.source)
        opts = rtc.TrackPublishOptions()
        opts.source = rtc.TrackSource.SOURCE_MICROPHONE

        self.omni = OmniCall(
            OmniConfig(
                api_key=self.cfg.asr.api_key,
                workspace_id=self.cfg.asr.workspace_id,
                model=self.cfg.omni_model,
                voice=self.cfg.voice,
                instructions=_instructions(),
                silence_ms=self.cfg.omni_silence_ms,
                opening=self.cfg.opening,
            ),
            on_text=self._on_text,
            on_audio=self._on_audio,
        )

        @self.room.on("track_subscribed")
        def _sub(track, pub, participant):
            if track.kind == rtc.TrackKind.KIND_AUDIO:
                print(f"[rtc] 收到 {participant.identity} 的音频")
                asyncio.create_task(self._consume(track))

        @self.room.on("participant_connected")
        def _join(p):
            print(f"[rtc] {p.identity} 进来了")

        @self.room.on("participant_disconnected")
        def _left(p):
            print(f"[rtc] {p.identity} 离开了")

        await self.room.connect(url, token)
        await self.room.local_participant.publish_track(track, opts)
        print(f"[rtc] 已加入房间 {self.room_name}，等对方进来…")

    # ---------------------------------------------------------------- 上行

    async def _consume(self, track) -> None:
        stream = rtc.AudioStream(track, sample_rate=RTC_SR, num_channels=1)
        async for ev in stream:
            frame = ev.frame
            x = np.frombuffer(bytes(frame.data), dtype=np.int16)
            x16 = _resample_i16(x, frame.sample_rate, IN_SR)
            if self.omni is not None:
                await self.omni.push(x16.tobytes())

    # ---------------------------------------------------------------- 下行

    async def _on_audio(self, pcm24: bytes) -> None:
        if self.source is None or not pcm24:
            return
        x = np.frombuffer(pcm24, dtype=np.int16)
        y = _resample_i16(x, OUT_SR, RTC_SR)
        step = RTC_SR * FRAME_MS // 1000
        for i in range(0, len(y), step):
            chunk = y[i:i + step]
            if chunk.size < step:
                chunk = np.pad(chunk, (0, step - chunk.size))
            frame = rtc.AudioFrame.create(RTC_SR, 1, step)
            try:
                np.frombuffer(frame.data, dtype=np.int16)[:] = chunk
            except Exception:                            # noqa: BLE001
                frame.data[:] = chunk.tobytes()
            await self.source.capture_frame(frame)
            self._played += chunk.size

    async def _on_text(self, ev: dict) -> None:
        kind = ev.get("type")
        if kind == "user":
            print(f"[对方] {ev.get('text')}")
        elif kind == "reply":
            print(f"[空]   {ev.get('text')}")
        elif kind == "error":
            print(f"[err]  {ev.get('message')}")

    async def run(self) -> None:
        await self.start()
        if self.omni is not None:
            await self.omni.start()
            print(f"[omni] 已连接，音色 {self.cfg.voice}")
        await asyncio.Event().wait()          # 一直挂着


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:                                    # noqa: BLE001
        pass
    ap = argparse.ArgumentParser("call.rtc_agent")
    ap.add_argument("--room", default="")
    args = ap.parse_args()

    room = args.room
    if not room:
        try:
            room = str(json.loads((N01 / "config.json").read_text(
                encoding="utf-8-sig")).get("livekit_room") or "call")
        except Exception:                                # noqa: BLE001
            room = "call"

    bridge = Bridge(room)
    try:
        asyncio.run(bridge.run())
    except KeyboardInterrupt:
        print("\n[rtc] 退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
