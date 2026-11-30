"""语音合成：MiniMax T2A v2（speech-2.x-hd 系列）。

- 请求：POST https://api.minimaxi.com/v1/t2a_v2（不需要 GroupId）
- 响应：data.audio 是 **hex** 编码的音频；直接要 `format="wav"` + 24kHz，
  拿回来就是 QQ 语音要的 24kHz / 单声道 / 16bit WAV，**不需要 ffmpeg、也不需要 SILK 编码**。
"""
from __future__ import annotations

import asyncio
import io
import logging
import wave

import httpx

from .media import pcm_to_wav as _pcm_to_wav

log = logging.getLogger("tts")

MINIMAX_TTS_URL = "https://api.minimaxi.com/v1/t2a_v2"
# 直接问模型要 24kHz WAV：省掉 mp3 → ffmpeg → WAV 这一整步
MINIMAX_AUDIO_SETTING = {"sample_rate": 24000, "bitrate": 128000, "format": "wav", "channel": 1}
DEFAULT_MODEL = "speech-2.8-hd"
DEFAULT_VOICE = "XiaoKong"
MAX_VOICE_CHARS = 120
MAX_VOICE_SECONDS = 45


class TTSError(RuntimeError):
    pass


def _normalize_wav(wav_bytes: bytes) -> tuple[bytes, dict]:
    """按真实字节重写标准头，并统一成 24kHz / 单声道 / 16bit。

    MiniMax 直接给的就是 24k 单声道 WAV，这里主要做校验 + 兜住异常头（有些 TTS 的
    WAV 里 data 长度是占位值，直接读会算出几十小时）。
    """
    with wave.open(io.BytesIO(wav_bytes), "rb") as fh:
        rate, channels, width = fh.getframerate(), fh.getnchannels(), fh.getsampwidth()
        chunks: list[bytes] = []
        while True:
            block = fh.readframes(24000)  # 一秒一块，避开头部 nframes 是占位值的问题
            if not block:
                break
            chunks.append(block)
        raw = b"".join(chunks)
    if (rate, channels, width) != (24000, 1, 2):
        raise TTSError(f"WAV 格式不合格: {rate}Hz/{channels}ch/{width * 8}bit")
    if not raw:
        raise TTSError("WAV 没有音频数据")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(24000)
        out.writeframes(raw)
    fixed = buf.getvalue()
    info = {
        "framerate": 24000,
        "channels": 1,
        "sampwidth": 2,
        "duration_ms": int(len(raw) / (24000 * 2) * 1000),
    }
    return fixed, info


async def _synth_minimax(api_key: str, model: str, voice_id: str, speed: float, text: str) -> bytes:
    body = {
        "model": model,
        "text": text,
        "voice_setting": {
            "voice_id": voice_id,
            "speed": min(2.0, max(0.5, float(speed or 1.0))),
            "vol": 1,
            "pitch": 0,
        },
        "audio_setting": dict(MINIMAX_AUDIO_SETTING),
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10), trust_env=False) as client:
        resp = await client.post(MINIMAX_TTS_URL, json=body, headers=headers)
        if resp.status_code != 200:
            raise TTSError(f"MiniMax TTS HTTP {resp.status_code}: {resp.text[:180]}")
        data = resp.json()
    base = data.get("base_resp") or {}
    if base.get("status_code") not in (0, None):
        raise TTSError(f"MiniMax TTS {base.get('status_code')}: {base.get('status_msg')}")
    hex_audio = (data.get("data") or {}).get("audio") or ""
    if not hex_audio:
        raise TTSError("MiniMax TTS 没有返回音频")
    try:
        raw = bytes.fromhex(hex_audio)
    except ValueError as exc:
        raise TTSError(f"MiniMax 音频不是 hex: {exc}") from exc
    # 正常是 WAV；万一服务端退回裸 PCM，补头即可，不再依赖 ffmpeg
    return raw if raw[:4] == b"RIFF" else _pcm_to_wav(raw)


def _pick_voice(requested: str | None, fallback: str | None) -> str:
    """MiniMax 音色 id 形如 XiaoKong / female-shaonv。

    角色自己的音色优先，全局 tts.voice 只做兜底——一角色一音色靠的就是这个顺序。
    角色卡里可能残留 DashScope 时代的复刻音色（qwen-audio-… / cosyvoice / longxiaochun_v2），
    那些传过去必定报错，一律丢弃。
    """

    def usable(value: str | None) -> bool:
        return bool(value) and not value.startswith(("qwen-audio-", "cosyvoice", "long"))

    for candidate in (requested, fallback):
        voice = (candidate or "").strip()
        if usable(voice):
            return voice
    return DEFAULT_VOICE


class TTSService:
    def __init__(self, cfg_getter):
        self._cfg = cfg_getter

    def _key(self) -> str:
        cfg = self._cfg()
        return (cfg["tts"].get("minimax_api_key") or cfg["llm"].get("api_key") or "").strip()

    def enabled(self) -> bool:
        return bool(self._cfg()["tts"].get("enabled") and self._key())

    async def synthesize(self, text: str, *, voice: str | None = None, speed: float | None = None) -> dict:
        cfg = self._cfg()["tts"]
        text = (text or "").strip()[:MAX_VOICE_CHARS]
        if not text:
            raise TTSError("台词为空")
        api_key = self._key()
        if not api_key:
            raise TTSError("没有 MiniMax API Key")
        model = cfg.get("model") or DEFAULT_MODEL
        voice = _pick_voice(voice, cfg.get("voice"))
        rate = float(speed if speed is not None else (cfg.get("speed") or 1.0))
        log.info("TTS 合成 voice=%s model=%s chars=%d", voice, model, len(text))

        try:
            wav = await asyncio.wait_for(_synth_minimax(api_key, model, voice, rate, text), timeout=45)
        except asyncio.TimeoutError as exc:
            raise TTSError("语音合成超时") from exc

        wav, info = _normalize_wav(wav)
        if info["duration_ms"] > MAX_VOICE_SECONDS * 1000:
            raise TTSError(f"语音过长: {info['duration_ms']}ms")
        return {"wav": wav, **info}
