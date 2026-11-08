# -*- coding: utf-8 -*-
"""video.py — 把一张 JPEG 变成模型能吃的「视频」。

端到端的实时接口只认 `input_video`，塞图片会报 "Invalid video file"。
所以每一帧都要先包成一小段 mp4（单帧、1 秒），再发过去。

用 ffmpeg 做，Windows/Linux 都有现成的。
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

_FFMPEG = shutil.which("ffmpeg") or "ffmpeg"


def available() -> bool:
    return shutil.which("ffmpeg") is not None


def jpeg_to_mp4(jpeg: bytes, seconds: float = 0.6, fps: int = 5,
                size: int = 320) -> bytes:
    """一张 JPEG → 一小段 mp4（默认 0.6 秒、320px）。

    压到 320px 是有意的：视频是给模型"看一眼"，不是给人看，
    分辨率再高只是多花 token 和带宽。
    """
    if not jpeg:
        return b""
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "in.jpg"
        dst = Path(td) / "out.mp4"
        src.write_bytes(jpeg)
        cmd = [
            _FFMPEG, "-y", "-loglevel", "error",
            "-loop", "1", "-i", str(src),
            "-t", str(seconds), "-r", str(fps),
            "-vf", f"scale='min({size},iw)':-2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            str(dst),
        ]
        try:
            subprocess.run(cmd, capture_output=True, timeout=20, check=True)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired,
                FileNotFoundError):
            return b""
        return dst.read_bytes() if dst.exists() else b""


def data_url(mp4: bytes) -> str:
    import base64
    return "data:video/mp4;base64," + base64.b64encode(mp4).decode()
