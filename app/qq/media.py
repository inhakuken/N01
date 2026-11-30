"""媒体处理：图片归一化、媒体落盘、DataURL、MIME 推断。"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import uuid
import wave
from pathlib import Path

from PIL import Image

log = logging.getLogger("media")

# QQ 表情片段，实测两种写法：
#   <faceType=1,faceId="13",ext="eyJ0ZXh0Ijoi5ZGy54mZIn0=">            小黄脸
#   <faceType=4,faceId="",ext="eyJ0ZXh0IjoiW+aRuOaRuOWwj+eMql0ifQ=="> 超级表情（faceId 是空的）
# 所以 faceId 不能要求 \d+，ext 也可能缺失。
FACE_RE = re.compile(
    r'<faceType=(\d+)(?:,\s*faceId="([^"]*)")?(?:,\s*ext="([^"]*)")?\s*/?>',
    re.IGNORECASE,
)


# 媒体消息的占位文字：用户在 QQ 里只发图/语音、一个字不打时，落库的就是这句话。
# 没有它，结算时 user_text 为空，整轮进不了记忆（视频早就这么干了，图/语音以前漏了）。
MEDIA_LABEL = {
    "image": "（发来一张图）",
    "voice": "（发来一段语音）",
    "video": "（发来一段视频）",
}

# 入站语音落库时加在正文前面的前缀（历史里会被换成 <voice>…</voice>）
VOICE_PREFIX = "（语音）"


def is_media_label(text: str) -> bool:
    return (text or "").strip() in MEDIA_LABEL.values()


MAX_EDGE = 1024                     # 图片最长边，超过就等比缩小
JPEG_QUALITY = 88                   # 归一化时的 JPEG 质量
MAX_IMAGE_BYTES = 5 * 1024 * 1024   # 归一化后的体积上限


class MediaError(RuntimeError):
    pass


def clean_incoming(text: str) -> str:
    """清理入站文本：去控制字符、压缩空白、去首尾。

    表情片段 `<faceType=...>` 按原样保留（主人要求，模型直接看原始标签）。
    """
    s = "".join(c for c in str(text or "") if c == "\n" or c >= " ")
    return re.sub(r"[ \t]{2,}", " ", s).strip()


def normalize_image(data: bytes) -> tuple[bytes, dict]:
    """缩放 + 转 JPEG/PNG，返回 (bytes, meta)。超限抛 MediaError。"""
    if len(data) > 20 * 1024 * 1024:
        raise MediaError("图片超过 20MB，已拒绝")
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception as exc:
        raise MediaError(f"无法解析图片: {exc}") from exc

    edge = MAX_EDGE
    width, height = img.size
    scale = min(1.0, edge / max(width, height, 1))
    if scale < 1.0:
        img = img.resize((max(1, int(width * scale)), max(1, int(height * scale))), Image.LANCZOS)
    if img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    fmt = "jpeg"
    out = buf.getvalue()
    if len(out) > MAX_IMAGE_BYTES:
        raise MediaError("图片压缩后仍然过大")
    return out, {"width": img.size[0], "height": img.size[1], "format": fmt, "bytes": len(out)}


def save_media(store, cid: str, logical: str, prefix: str, data: bytes, ext: str) -> Path:
    directory = store.media_dir(cid, logical)
    directory.mkdir(parents=True, exist_ok=True)
    name = f"{prefix}_{uuid.uuid4().hex[:10]}.{ext.lstrip('.')}"
    path = directory / name
    path.write_bytes(data)
    return path


def relative_media_path(store, cid: str, path: Path) -> str:
    try:
        return str(path.relative_to(store.char_dir(cid))).replace("\\", "/")
    except ValueError:
        return path.name


def guess_mime(path: Path) -> str:
    ext = path.suffix.lower()
    return {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".wav": "audio/wav",
        ".mp3": "audio/mpeg",
        ".silk": "audio/silk",
    }.get(ext, "application/octet-stream")


BLOCK_FILE = "blocked_media.json"


def media_key(url: str) -> str:
    """图片的稳定指纹（同一张图每次的 data URL 都一样）。"""
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]


def _blocked_path(store) -> Path:
    return Path(store.data_dir) / BLOCK_FILE


def load_blocked(store) -> set[str]:
    try:
        import json as _json
        raw = _blocked_path(store).read_text("utf-8")
        return set(_json.loads(raw).get("keys") or [])
    except Exception:
        return set()


def is_blocked(store, url: str) -> bool:
    return media_key(url) in load_blocked(store)


def block_media(store, url: str) -> str:
    """记下这张图（平台判定敏感），以后拼上下文时直接跳过。"""
    import json as _json
    key = media_key(url)
    keys = load_blocked(store)
    if key in keys:
        return key
    keys.add(key)
    try:
        _blocked_path(store).write_text(_json.dumps({"keys": sorted(keys)}, ensure_ascii=False), "utf-8")
    except Exception:
        log.warning("写敏感图黑名单失败", exc_info=True)
    return key


def data_url(mime: str, b64: str) -> str:
    """已经编码好的 base64 → data URL（库里取出来的就是这种字符串）。"""
    return f"data:{mime};base64,{b64}"


def pcm_to_wav(raw: bytes, rate: int = 24000, channels: int = 1, width: int = 2) -> bytes:
    """裸 PCM（16bit 小端）补一个标准 WAV 头。silk 解码和 TTS 兜底共用这一份。"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(width)
        out.setframerate(rate)
        out.writeframes(raw)
    return buf.getvalue()


def b64_url(data: bytes, mime: str) -> str:
    return data_url(mime, base64.b64encode(data).decode())


def media_part(data: bytes, mime: str) -> dict:
    """二进制图片 → 原生 OpenAI content part（image_url）。

    只处理图片：音频走 input_audio 这条路实测对话模型不收，已经不再发送。
    """
    return {"type": "image_url", "image_url": {"url": b64_url(data, mime)}}


def probe_video(data: bytes) -> dict:
    """ffprobe 读视频的宽高/时长，返回 {width, height, duration_ms}。

    先写临时文件：mp4 的 moov 常在文件尾部，管道读不了。
    """
    exe = shutil.which("ffprobe")
    if not exe or not data:
        return {}
    path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as fh:
            fh.write(data)
            path = fh.name
        out = subprocess.run(
            [exe, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height:format=duration",
             "-of", "json", path],
            capture_output=True, timeout=20,
        )
        raw = json.loads(out.stdout.decode("utf-8", "ignore") or "{}")
    except Exception:
        return {}
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass
    info: dict = {}
    streams = raw.get("streams") or []
    if streams:
        if streams[0].get("width"):
            info["width"] = int(streams[0]["width"])
        if streams[0].get("height"):
            info["height"] = int(streams[0]["height"])
    duration = (raw.get("format") or {}).get("duration")
    if duration:
        try:
            info["duration_ms"] = int(float(duration) * 1000)
        except ValueError:
            pass
    return info


def sniff_image_mime(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] == b"GIF8":
        return "image/gif"
    return "application/octet-stream"


