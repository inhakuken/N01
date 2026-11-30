"""SILK v3 **解码**（只用于入站语音）。

出站语音已经改成直接发 WAV（24kHz），不再需要 SILK 编码器。
- graiax-silkcoder / pilk：有对应 Python 3.12 轮子时用
- tools/silk_v3_decoder.exe：Windows 预编译版（不需要编译环境）
"""
from __future__ import annotations

import io
import logging
import subprocess
import tempfile
import wave
from pathlib import Path

from .media import pcm_to_wav as _pcm_to_wav

log = logging.getLogger("silk")

TOOLS = Path(__file__).resolve().parents[2] / "tools"
DECODER = TOOLS / "silk_v3_decoder.exe"

_backend: str | None | bool = False


def backend() -> str | None:
    """解码器可用性（入站语音用；出站语音已不再依赖 SILK）。"""
    global _backend
    if _backend is not False:
        return _backend  # type: ignore[return-value]
    try:
        from graiax import silkcoder  # noqa: F401

        _backend = "graiax"
    except Exception:
        try:
            import pilk  # noqa: F401

            _backend = "pilk"
        except Exception:
            _backend = "exe" if DECODER.exists() else None
    return _backend  # type: ignore[return-value]


class SilkUnavailable(RuntimeError):
    pass


def strip_tencent_header(data: bytes) -> bytes:
    """QQ/微信语音文件开头会多一个 0x02 字节。"""
    if data[:1] == b"\x02" and data[1:10] == b"#!SILK_V3":
        return data[1:]
    if data[:9] == b"#!SILK_V3":
        return data
    idx = data.find(b"#!SILK_V3")
    return data[idx:] if idx > 0 else data


def wav_info(wav_bytes: bytes) -> dict:
    with wave.open(io.BytesIO(wav_bytes), "rb") as fh:
        return {
            "framerate": fh.getframerate(),
            "channels": fh.getnchannels(),
            "sampwidth": fh.getsampwidth(),
            "frames": fh.getnframes(),
            "duration_ms": int(fh.getnframes() / max(1, fh.getframerate()) * 1000),
        }


def _run(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, capture_output=True, timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(
            f"{Path(cmd[0]).name} 失败: {proc.stderr.decode('utf-8', 'ignore')[:200] or proc.stdout.decode('utf-8', 'ignore')[:200]}"
        )


def decode_silk_to_wav(silk_bytes: bytes) -> bytes:
    """腾讯 SILK v3 → 24kHz 单声道 WAV（同步，调用方负责线程卸载）。"""
    silk = strip_tencent_header(silk_bytes)
    be = backend()
    if be == "graiax":
        from graiax import silkcoder

        raw = silkcoder.decode(silk)
        return raw if raw[:4] == b"RIFF" else _pcm_to_wav(raw)
    if be == "pilk":
        import pilk

        return _pcm_to_wav(pilk.decode(silk, pcm_rate=24000))
    if be == "exe":
        with tempfile.TemporaryDirectory() as tmp:
            silk_path = Path(tmp) / "in.silk"
            pcm_path = Path(tmp) / "out.pcm"
            silk_path.write_bytes(silk)
            _run([str(DECODER), str(silk_path), str(pcm_path), "-Fs_API", "24000"])
            return _pcm_to_wav(pcm_path.read_bytes())
    raise SilkUnavailable("没有可用的 SILK 解码器（缺 graiax-silkcoder / pilk / tools 下的 exe）")


