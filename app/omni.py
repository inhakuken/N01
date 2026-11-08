"""omni.py — 让空“看”视频、“听”音频（通义 Qwen3.8-Omni-Flash）。

DeepSeek 的对话模型只收文字。所以发视频/音频时，这里先请
Qwen-Omni 用中文写一段「对方到底发了什么」的转述，
再把这段字塞进这一轮的消息里；原文件照旧留在 data/media。

走百炼的 OpenAI 兼容接口：
  1. 本地文件先传到百炼的临时存储，拿一个 oss:// 链接（48 小时有效）；
  2. 把链接和提示词发给 qwen3.8-omni-flash，要一段纯文字。

只用标准库，没 key 或断网都只是让描述缺失，不影响文字聊天。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from .paths import BASE

DEFAULT_MODEL = "qwen3.8-omni-flash"
DEFAULT_BASE = "https://dashscope.aliyuncs.com"

# 音频小于这个就直接 base64（官方限制 base64 后 < 10MB）；视频一律走临时存储。
AUDIO_INLINE_LIMIT = 7 * 1024 * 1024
MAX_MEDIA_BYTES = 500 * 1024 * 1024

# 提示词住在 系统提示词/独立媒体/，改字不用碰代码。
PROMPT_SUBDIR = "独立媒体"
PROMPT_FILES = {"image": "图片转述.md", "video": "视频转述.md",
                "audio": "音频转述.md"}

FALLBACK_PROMPTS = {
    "image": "用一句中文描述这张图，不超过三十字。",
    "video": "用中文转述这段视频：画面里发生了什么、说了什么或唱了什么、声音和氛围，150 字左右。",
    "audio": "用中文转述这段音频：是什么声音、说了什么或唱了什么、声音和氛围，150 字左右。",
}


class OmniError(RuntimeError):
    """视频/音频理解失败。message 只写日志，不弹给用户。"""


def prompt_path(kind: str, cfg: dict) -> Path:
    """提示词文件的真实路径；prompt_dir 可以相对 N01 根目录。"""
    root = Path(str(cfg.get("prompt_dir") or "系统提示词"))
    if not root.is_absolute():
        root = BASE / root
    return root / PROMPT_SUBDIR / PROMPT_FILES.get(kind, "")


def load_prompt(kind: str, cfg: dict) -> str:
    """config 里的 omni_*_prompt 优先，其次是 md，最后才是内置短句。"""
    explicit = str(cfg.get(f"omni_{kind}_prompt") or "").strip()
    if explicit:
        return explicit
    try:
        text = prompt_path(kind, cfg).read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    return text or FALLBACK_PROMPTS.get(kind, FALLBACK_PROMPTS["video"])


def ready() -> bool:
    # 现在只依赖标准库，永远可用；留着这个接口方便以后换实现。
    return True


def api_key(cfg: dict) -> str:
    return str(cfg.get("omni_api_key") or "").strip() or \
        str(os.environ.get("DASHSCOPE_API_KEY") or "").strip()


def enabled(cfg: dict) -> bool:
    return bool(cfg.get("omni_enabled", True)) and bool(api_key(cfg))


def status(cfg: dict) -> dict:
    return {
        "ready": ready(),
        "enabled": bool(cfg.get("omni_enabled", True)),
        "has_key": bool(api_key(cfg)),
        "model": str(cfg.get("omni_model") or DEFAULT_MODEL),
    }


# ---------------------------------------------------------------- HTTP

def _base(cfg: dict) -> str:
    return str(cfg.get("omni_base_url") or DEFAULT_BASE).strip().rstrip("/")


def _request(url: str, data: bytes | None = None,
             headers: dict | None = None, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        body = b""
        try:
            body = e.read()
        except Exception:
            pass
        text = body.decode("utf-8", "replace")[:400]
        raise OmniError(f"HTTP {e.code}：{text}") from e
    except Exception as e:
        raise OmniError(f"连接失败：{e}") from e


def _upload(path: Path, model: str, key: str, cfg: dict) -> str:
    """传到百炼临时存储，返回 oss:// 链接。"""
    base = _base(cfg)
    q = urllib.parse.urlencode({"action": "getPolicy", "model": model})
    raw = _request(f"{base}/api/v1/uploads?{q}",
                   headers={"Authorization": f"Bearer {key}",
                            "Content-Type": "application/json"},
                   timeout=30)
    try:
        pol = json.loads(raw)["data"]
    except Exception as e:
        raise OmniError(f"拿上传凭证失败：{e}") from e

    suffix = path.suffix.lower() or ".bin"
    object_key = f"{pol['upload_dir']}/{uuid.uuid4().hex}{suffix}"

    boundary = "----n01" + uuid.uuid4().hex
    fields = {
        "OSSAccessKeyId": pol["oss_access_key_id"],
        "Signature": pol["signature"],
        "policy": pol["policy"],
        "x-oss-object-acl": pol["x_oss_object_acl"],
        "x-oss-forbid-overwrite": pol["x_oss_forbid_overwrite"],
        "key": object_key,
        "success_action_status": "200",
    }
    body = bytearray()
    for k, v in fields.items():
        body += (f"--{boundary}\r\n"
                 f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                 f"{v}\r\n").encode("utf-8")
    body += (f"--{boundary}\r\n"
             f'Content-Disposition: form-data; name="file"; '
             f'filename="{path.name}"\r\n'
             f"Content-Type: application/octet-stream\r\n\r\n").encode("utf-8")
    body += path.read_bytes()
    body += f"\r\n--{boundary}--\r\n".encode("utf-8")

    _request(pol["upload_host"], data=bytes(body),
             headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
             timeout=600)
    return f"oss://{object_key}"


# ---------------------------------------------------------------- 描述

def _content_text(content) -> str:
    if isinstance(content, str):
        return content.strip()
    parts: list[str] = []
    for item in content or []:
        if isinstance(item, dict) and item.get("text"):
            parts.append(str(item["text"]))
    return "".join(parts).strip()


# ---------------------------------------------------------------- 描述缓存

CACHE_FILE = "data/desc_cache.json"
CACHE_MAX = 400
_CACHE_MB = 20          # 超过这个大小的文件不缓存（算 md5 太慢）
_cache: dict[str, dict] | None = None


def _prompt_hash(prompt: str) -> str:
    return hashlib.md5(prompt.encode("utf-8")).hexdigest()[:10]


def _md5_of(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 16), b""):
            h.update(block)
    return h.hexdigest()


def _load_cache() -> dict:
    global _cache
    if _cache is not None:
        return _cache
    try:
        data = json.loads((BASE / CACHE_FILE).read_text(encoding="utf-8"))
        _cache = data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        _cache = {}
    return _cache


def _save_cache() -> None:
    if not _cache:
        return
    p = BASE / CACHE_FILE
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(_cache, ensure_ascii=False, indent=0),
                       encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def _trim_cache() -> None:
    """超过上限就丢最老的。图会删，缓存条目留着也没用。"""
    cache = _load_cache()
    if len(cache) <= CACHE_MAX:
        return
    dead = sorted(cache.items(), key=lambda kv: kv[1].get("ts", 0))
    for k, _v in dead[:len(cache) - CACHE_MAX]:
        cache.pop(k, None)


def describe(path: str, kind: str, cfg: dict) -> str:
    """kind: "image" / "video" / "audio"。返回中文描述。失败抛 OmniError。

    图片按文件 md5 缓存：同一张发第二次直接返回上次的描述，不花钱也不花时间。
    缓存里记着模型和提示词的指纹 —— 换了模型或改了提示词，自动重新描述。
    """
    key = api_key(cfg)
    if not key:
        raise OmniError("没有配置通义 API key（omni_api_key）")

    p = Path(path).resolve()
    if not p.is_file():
        raise OmniError(f"文件不见了：{p}")
    size = p.stat().st_size
    if size > MAX_MEDIA_BYTES:
        raise OmniError(f"文件太大（{size // 1024 // 1024}MB）")

    model = str(cfg.get("omni_model") or DEFAULT_MODEL).strip()
    prompt = load_prompt(kind, cfg)
    phash = _prompt_hash(prompt)

    # 同一张图只描述一次：md5 命中就直接返回
    cache_key = ""
    if kind == "image" and size <= _CACHE_MB * 1024 * 1024:
        try:
            cache_key = _md5_of(p)
        except OSError:
            cache_key = ""
        if cache_key:
            hit = _load_cache().get(cache_key)
            if (hit and hit.get("prompt") == phash
                    and hit.get("model") == model and hit.get("desc")):
                hit["ts"] = time.time()
                return str(hit["desc"])

    if kind == "video":
        url = _upload(p, model, key, cfg)
        item = {"type": "video_url", "video_url": {"url": url}}
    elif kind == "image":
        if size <= AUDIO_INLINE_LIMIT:
            mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                    ".png": "image/png", ".webp": "image/webp",
                    ".gif": "image/gif"}.get(p.suffix.lower(), "image/jpeg")
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            url = f"data:{mime};base64,{b64}"
        else:
            url = _upload(p, model, key, cfg)
        item = {"type": "image_url", "image_url": {"url": url}}
    else:
        fmt = (p.suffix.lower().lstrip(".") or "mp3")
        if fmt == "m4a":
            fmt = "mp3"
        if size <= AUDIO_INLINE_LIMIT:
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            data_url = f"data:;base64,{b64}"
        else:
            data_url = _upload(p, model, key, cfg)
        item = {"type": "input_audio",
                "input_audio": {"data": data_url, "format": fmt}}

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": [item, {"type": "text", "text": prompt}]}],
        "modalities": ["text"],
        # 关掉「思考」：这句只要十几个字，开着思考光推理就要几百个 token，
        # 实测一张图 7.9 秒 → 1.2 秒。（有的模型不认这个参数，下面会退回）
        "enable_thinking": False,
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        raw = _request(f"{_base(cfg)}/compatible-mode/v1/chat/completions",
                       data=body,
                       headers={"Authorization": f"Bearer {key}",
                                "Content-Type": "application/json",
                                "X-DashScope-OssResourceResolve": "enable"},
                       timeout=300)
    except OmniError as e:
        # 模型/网关不认 enable_thinking 时，去掉它重来一次
        if "enable_thinking" not in str(e) and "thinking" not in str(e).lower():
            raise
        payload.pop("enable_thinking", None)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        raw = _request(f"{_base(cfg)}/compatible-mode/v1/chat/completions",
                       data=body,
                       headers={"Authorization": f"Bearer {key}",
                                "Content-Type": "application/json",
                                "X-DashScope-OssResourceResolve": "enable"},
                       timeout=300)

    try:
        obj = json.loads(raw)
        content = obj["choices"][0]["message"]["content"]
    except Exception as e:
        raise OmniError(f"返回格式看不懂：{e}；{raw[:200]!r}") from e

    text = _content_text(content)
    if not text:
        raise OmniError("模型没有返回描述")
    text = text[:1200]

    if cache_key:
        cache = _load_cache()
        cache[cache_key] = {"desc": text, "prompt": phash,
                            "model": model, "ts": time.time()}
        _trim_cache()
        _save_cache()
    return text
