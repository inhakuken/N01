# -*- coding: utf-8 -*-
"""audio.py — 只依赖 numpy + 标准库的音频工具。

统一约定：链路内部一律用 **float32 单声道 [-1, 1]**，
只有和外部（WS / HTTP / wav）交界的地方才用 PCM16 字节。
"""

from __future__ import annotations

import wave

import numpy as np

# 阿里 flash-8k 只认 8000；TTS 是 24000
ASR_SR = 8000
TTS_SR = 24000


def pcm16_to_float(buf: bytes) -> np.ndarray:
    if not buf:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(buf, dtype="<i2").astype(np.float32) / 32768.0


def float_to_pcm16(x: np.ndarray) -> bytes:
    a = np.clip(np.asarray(x, dtype=np.float32), -1.0, 1.0)
    return (a * 32767.0).astype("<i2").tobytes()


def resample(x: np.ndarray, sr_in: int, sr_out: int) -> np.ndarray:
    """线性重采样。

    8k ↔ 16k 这种整数倍，线性插值的误差可以忽略；
    真要上电话线，这里是唯一该换成正经抗混叠滤波的地方。
    """
    x = np.asarray(x, dtype=np.float32)
    if sr_in == sr_out or x.size == 0:
        return x
    n_out = int(round(x.size * sr_out / sr_in))
    if n_out <= 0:
        return np.zeros(0, dtype=np.float32)
    fp = np.linspace(0.0, x.size - 1.0, n_out)
    return np.interp(fp, np.arange(x.size), x).astype(np.float32)


def read_wav(path: str) -> tuple[np.ndarray, int]:
    """读 16-bit PCM WAV，返回 (float32 单声道, sr)。"""
    with wave.open(path, "rb") as w:
        sr = w.getframerate()
        ch = w.getnchannels()
        width = w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if width != 2:
        raise ValueError(f"只支持 16-bit PCM，这个是 {width * 8}-bit：{path}")
    a = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if ch > 1:
        a = a.reshape(-1, ch).mean(axis=1)
    return a.astype(np.float32), sr


def write_wav(path: str, x: np.ndarray, sr: int) -> None:
    a = np.clip(np.asarray(x, dtype=np.float32), -1.0, 1.0)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((a * 32767.0).astype("<i2").tobytes())


def chunks(pcm: bytes, chunk_ms: int, sr: int) -> list[bytes]:
    """PCM16 字节流切成定长块（默认 100ms）。

    100ms 是流式 ASR 的甜点：再大首字延迟白送，再小包开销吃不消。
    """
    step = max(1, int(sr * chunk_ms / 1000) * 2)      # 2 字节/样本
    return [pcm[i:i + step] for i in range(0, len(pcm), step)]


def silence(ms: int, sr: int) -> bytes:
    """静音 PCM16，用来保活。"""
    return b"\x00\x00" * int(sr * ms / 1000)
