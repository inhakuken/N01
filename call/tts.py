# -*- coding: utf-8 -*-
"""tts.py — TTS 协议 + 本机 Qwen3-TTS 实现。

服务是整句接口（没有流式），所以「流式感」靠**按句合成**：
第 1 句在响的时候，第 2 句已经在合成了。
"""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
import wave
from typing import Protocol

import numpy as np

from .config import TTSConfig


class TTSError(RuntimeError):
    pass


class TTS(Protocol):
    name: str

    @property
    def sr(self) -> int: ...

    def speak(self, text: str) -> np.ndarray: ...


class Qwen3TTS:
    name = "qwen3"

    def __init__(self, cfg: TTSConfig):
        self.cfg = cfg
        self._sr = 24000

    @property
    def sr(self) -> int:
        return self._sr

    def health(self) -> dict:
        try:
            with urllib.request.urlopen(self.cfg.url.rstrip("/") + "/health",
                                        timeout=5) as r:
                return json.loads(r.read())
        except Exception as e:                           # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    def speak(self, text: str) -> np.ndarray:
        text = (text or "").strip()
        if not text:
            return np.zeros(0, dtype=np.float32)

        body = json.dumps({
            "text": text,
            "ref_audio": self.cfg.ref_audio,
            "ref_text": self.cfg.ref_text,
            "language": self.cfg.language,
        }, ensure_ascii=False).encode("utf-8")

        req = urllib.request.Request(
            self.cfg.url.rstrip("/") + "/tts",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.cfg.timeout) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            raise TTSError(
                f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:200]}") from e
        except Exception as e:                           # noqa: BLE001
            raise TTSError(f"{type(e).__name__}: {e}") from e

        return self._decode(data)

    def _decode(self, data: bytes) -> np.ndarray:
        with wave.open(io.BytesIO(data), "rb") as w:
            sr = w.getframerate()
            ch = w.getnchannels()
            width = w.getsampwidth()
            raw = w.readframes(w.getnframes())
        if width != 2:
            raise TTSError(f"TTS 返回 {width * 8}-bit，期望 16-bit")
        a = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        if ch > 1:
            a = a.reshape(-1, ch).mean(axis=1)
        self._sr = sr
        return a.astype(np.float32)
