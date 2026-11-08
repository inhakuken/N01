"""main.py — QQ 官方机器人 <-> N-01 的桥。

它只做一件事：QQ 里有人跟她说话，就把话转给本地 N-01，再把回复发回去。

    python qqbot/main.py

流程：
    ① AppID + Secret 换 access_token（7200 秒，提前一分钟续）
    ② GET /gateway/bot 拿 wss 地址
    ③ 连上去，op=2 发 identify，intent = 1 << 25（只处理单聊）
    ④ 只处理 C2C_MESSAGE_CREATE（单聊）
    ⑤ 引用时 POST /api/bot/lookup，按 ref_msg_idx 查本地 chatlog
    ⑥ 转发到 /api/bot/chat，拿回复和本地 turn_id
    ⑦ 调 /v2/users/{openid}/messages 发回去；再 POST /api/bot/sent
       把 QQ 的 id / ref_idx 补进本地 chatlog（撤回、引用用）

凭据放在 qqbot/config.json，不要贴在聊天里。
"""

from __future__ import annotations

import base64
import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
_VENDOR = HERE / "vendor"           # silk-python（QQ 语音是 SILK）
if _VENDOR.is_dir():
    sys.path.insert(0, str(_VENDOR))

DEBUG = os.environ.get("N01_DEBUG", "").strip() in ("1", "true", "yes")

from ws import WSClient, WSError  # noqa: E402

CONFIG = HERE / "config.json"
STATE = HERE / "state.json"

INTENT_C2C = 1 << 25      # 官方把单聊和群聊放在同一个 intent；这里只处理单聊

# 收消息的主循环要保持轻（它还得发心跳），回复交给线程池
_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="reply")
_state_lock = threading.Lock()
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()
_latest_lock = threading.Lock()
_latest_msg: dict[str, str] = {}


def mark_latest(openid: str, token: str) -> None:
    with _latest_lock:
        _latest_msg[openid] = token


def is_latest(openid: str, token: str) -> bool:
    with _latest_lock:
        return _latest_msg.get(openid) == token


_pending_lock = threading.Lock()
_pending_media: dict[str, dict] = {}


def begin_pending_media(openid: str, token: str) -> None:
    """图片/视频还在下载时先登记，后面紧跟的文字可以并进来。"""
    with _pending_lock:
        _pending_media[openid] = {"token": token, "texts": []}


def pending_parent(openid: str, token: str) -> dict | None:
    with _pending_lock:
        p = _pending_media.get(openid)
        if p and p.get("token") != token:
            return p
        return None


def add_pending_text(openid: str, text: str, qq: dict | None) -> None:
    with _pending_lock:
        p = _pending_media.get(openid)
        if p is not None:
            p["texts"].append({"text": text, "qq": qq or {}})


def take_pending_texts(openid: str, token: str) -> list[dict]:
    with _pending_lock:
        p = _pending_media.get(openid)
        if p is None or p.get("token") != token:
            return []
        _pending_media.pop(openid, None)
        return list(p.get("texts") or [])


def clear_pending_media(openid: str, token: str) -> None:
    with _pending_lock:
        p = _pending_media.get(openid)
        if p is not None and p.get("token") == token:
            _pending_media.pop(openid, None)


def lock_for(key: str) -> threading.Lock:
    """同一个人的消息按顺序处理，不同的人并行。"""
    with _locks_guard:
        lk = _locks.get(key)
        if lk is None:
            lk = _locks[key] = threading.Lock()
        return lk


class QQAPIError(RuntimeError):
    """官方接口返回 err_code/code 时抛这个，带上 trace_id 方便查。"""

    def __init__(self, code, message: str = "", trace_id: str = ""):
        self.code = code
        self.trace_id = str(trace_id or "")
        text = f"QQ API {code}: {message or '未知错误'}"
        if self.trace_id:
            text += f"（trace {self.trace_id}）"
        super().__init__(text)


def checked(r: dict) -> dict:
    """普通 OpenAPI 的失败是 err_code；成功响应没有这个字段。"""
    if isinstance(r, dict) and r.get("err_code"):
        raise QQAPIError(r.get("err_code"), r.get("message", ""),
                         r.get("trace_id", ""))
    return r


def scene_ext(d: dict) -> dict[str, str]:
    """message_scene.ext 长这样：["msg_idx=...", "auth_token=..."]。"""
    scene = d.get("message_scene")
    if not isinstance(scene, dict):
        return {}
    ext = scene.get("ext")
    if not isinstance(ext, list):
        return {}
    out: dict[str, str] = {}
    for item in ext:
        key, _, value = str(item).partition("=")
        if key:
            out[key.strip()] = value.strip()
    return out


# ---------------------------------------------------------------- 配置

def load_config() -> dict:
    if not CONFIG.exists():
        raise SystemExit(
            f"缺少 {CONFIG}\n"
            '内容形如：\n'
            '{\n'
            '  "appid": "你的AppID",\n'
            '  "secret": "你的ClientSecret",\n'
            '  "forward_url": "http://127.0.0.1:8765/api/bot/chat",\n'
            '  "bot_token": "",\n'
            '  "quote_reply": false,\n'
            '  "recall_command": true\n'
            '}')
    cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
    for k in ("appid", "secret"):
        if not str(cfg.get(k) or "").strip():
            raise SystemExit(f"config.json 里缺 {k}")
    return cfg


def load_state() -> dict:
    if not STATE.exists():
        return {}
    try:
        return json.loads(STATE.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}


def save_state(st: dict) -> None:
    STATE.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- HTTP

def http_json(method: str, url: str, body: dict | None = None,
              headers: dict | None = None, timeout: int = 30) -> dict:
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json",
                                          **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        raise RuntimeError(f"HTTP {e.code} {url} -> {raw[:200]}") from e


class QQ:
    """token 管理 + 私聊发消息。"""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.base = str(cfg.get("api_base") or "https://api.bot.qq.com").rstrip("/")
        self._token = ""
        self._expire_at = 0.0

    def token(self) -> str:
        if self._token and time.time() < self._expire_at - 60:
            return self._token
        r = http_json("POST", self.base + "/app/getAppAccessToken",
                      {"appId": self.cfg["appid"],
                       "clientSecret": self.cfg["secret"]})
        tok = r.get("access_token")
        if not tok:
            # token 接口的失败字段是 code/message，不是 err_code
            raise QQAPIError(r.get("code") or r.get("err_code") or -1,
                             r.get("message", ""), r.get("trace_id", ""))
        self._token = tok
        self._expire_at = time.time() + float(r.get("expires_in") or 7200)
        log(f"拿到 access_token，有效 {int(self._expire_at - time.time())} 秒")
        return tok

    def _api(self, method: str, path: str, body: dict | None = None,
             timeout: int = 30) -> dict:
        """带 token 调一次 OpenAPI，并把 err_code 变成异常。"""
        return checked(http_json(method, self.base + path, body,
                                 {"Authorization": f"QQBot {self.token()}"},
                                 timeout=timeout))

    def gateway(self) -> str:
        r = self._api("GET", "/gateway/bot")
        url = r.get("url")
        if not url:
            raise RuntimeError(f"取网关失败：{r}")
        return url

    def send_c2c(self, openid: str, content: str, msg_id: str | None = None,
                 msg_seq: int = 1, quote_id: str | None = None) -> dict:
        body = {"content": content, "msg_type": 0}
        if msg_id:
            body["msg_id"] = msg_id
            body["msg_seq"] = msg_seq
        if quote_id:
            body["message_reference"] = {"message_id": str(quote_id)}
        return self._api("POST", f"/v2/users/{openid}/messages", body)

    def send_media(self, openid: str, file_info: str, msg_id: str | None = None,
                   msg_seq: int = 1) -> dict:
        """发一张图（msg_type=7）。file_info 来自 upload_image。"""
        body: dict = {"msg_type": 7, "media": {"file_info": file_info}}
        if msg_id:
            body["msg_id"] = msg_id
            body["msg_seq"] = msg_seq
        return self._api("POST", f"/v2/users/{openid}/messages", body)

    def upload_image(self, openid: str, data: bytes, filename: str) -> str:
        """二进制直传（5MB 以内），返回 file_info。

        表情包都在 500KB 以下，走这条最省事 —— 不用分片，也不用公网 URL。
        """
        body = {"file_type": 1, "file_name": filename or "sticker.gif",
                "file_data": base64.b64encode(data).decode("ascii")}
        r = self._api("POST", f"/v2/users/{openid}/files", body, timeout=40)
        info = r.get("file_info")
        if not info:
            raise RuntimeError(f"上传图片没拿到 file_info：{r}")
        return str(info)

    def upload_voice(self, openid: str, data: bytes,
                     filename: str = "voice.silk") -> str:
        """传一条语音（file_type=3，内容是 SILK_V3）。"""
        body = {"file_type": 3, "file_name": filename,
                "file_data": base64.b64encode(data).decode("ascii")}
        r = self._api("POST", f"/v2/users/{openid}/files", body, timeout=40)
        info = r.get("file_info")
        if not info:
            raise RuntimeError(f"上传语音没拿到 file_info：{r}")
        return str(info)

    def recall_c2c(self, openid: str, message_id: str) -> None:
        self._api("DELETE", f"/v2/users/{openid}/messages/{message_id}")


# ---------------------------------------------------------------- 图片

MAX_IMG = 4 * 1024 * 1024


def collect_images(d: dict) -> list[str]:
    """把事件里的图片下载下来，转成 data URL。

    QQ 给的 url 会过期，所以收到就得立刻下。
    content_type 可能是 image/jpeg，也可能只是 image —— 都认。
    """
    out: list[str] = []
    atts = d.get("attachments") or []
    for att in atts[:2]:
        ct = str(att.get("content_type") or "").lower()
        url = str(att.get("url") or "")
        if not url or not ct.startswith("image"):
            continue
        if "/" not in ct:
            ct = "image/jpeg"
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                raw = r.read(MAX_IMG + 1)
            if len(raw) > MAX_IMG:
                log(f"图片太大，跳过（{len(raw) // 1024}KB）", "WARN")
                continue
            out.append(f"data:{ct};base64," + base64.b64encode(raw).decode())
            log(f"图片 {len(raw) // 1024}KB", "MEDIA")
        except Exception as e:
            log(f"图片下载失败：{e}", "ERROR")
    return out


MAX_VIDEO_BYTES = 1024 * 1024 * 1024     # 1GB


def download_video(url: str) -> "Path | None":
    """把视频边下载边写盘，不整个读进内存 —— 1GB 也扛得住。"""
    tmpdir = Path(tempfile.mkdtemp(prefix="n01dl_"))
    dest = tmpdir / "v.mp4"
    total = 0
    try:
        with urllib.request.urlopen(url, timeout=120) as r, dest.open("wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_VIDEO_BYTES:
                    raise RuntimeError("超过 1GB")
                f.write(chunk)
        log(f"视频 {total // 1024 // 1024}MB" if total >= 1024 * 1024
            else f"视频 {total // 1024}KB", "MEDIA")
        return dest
    except Exception as e:
        log(f"视频下载失败：{e}", "ERROR")
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None


def upload_file(cfg: dict, path: Path) -> str | None:
    """把本地文件流式传给 N-01，拿回它在 data/media/ 里的相对路径。"""
    target = str(cfg.get("forward_url") or "http://127.0.0.1:8765/api/bot/chat")
    u = urlparse(target)
    size = path.stat().st_size
    conn = http.client.HTTPConnection(u.hostname or "127.0.0.1", u.port or 80,
                                      timeout=1800)
    try:
        conn.putrequest("POST", "/api/upload")
        conn.putheader("Content-Type", "application/octet-stream")
        conn.putheader("Content-Length", str(size))
        conn.putheader("X-Filename", path.name)
        if cfg.get("bot_token"):
            conn.putheader("X-Bot-Token", str(cfg["bot_token"]))
        conn.endheaders()
        with path.open("rb") as f:
            while True:
                b = f.read(1 << 20)
                if not b:
                    break
                conn.send(b)
        resp = conn.getresponse()
        data = json.loads(resp.read().decode() or "{}")
        if resp.status != 200 or not data.get("path"):
            log(f"上传失败：HTTP {resp.status} {data}", "ERROR")
            return None
        return str(data["path"])
    except Exception as e:
        log(f"上传失败：{e}", "ERROR")
        return None
    finally:
        conn.close()


def collect_videos(cfg: dict, d: dict) -> list[str]:
    """把事件里的视频下载到临时文件，再流式上传，返回相对路径列表。"""
    out: list[str] = []
    for att in (d.get("attachments") or [])[:1]:
        ct = str(att.get("content_type") or "").lower()
        url = str(att.get("url") or "")
        if not url or not ct.startswith("video"):
            continue
        tmp = download_video(url)
        if not tmp:
            continue
        try:
            rel = upload_file(cfg, tmp)
            if rel:
                out.append(rel)
        finally:
            shutil.rmtree(tmp.parent, ignore_errors=True)
    return out


def silk_to_wav(raw: bytes, dst: Path) -> bool:
    """QQ 语音是 SILK_V3；用 pysilk 解成 24k 单声道 PCM，再包 wav。"""
    try:
        import pysilk
        pcm = io.BytesIO()
        pysilk.decode(io.BytesIO(raw), pcm, 24000)
        data = pcm.getvalue()
        if not data:
            return False
        with wave.open(str(dst), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(24000)
            w.writeframes(data)
        return True
    except Exception as e:
        log(f"SILK 解码失败：{e}", "ERROR")
        return False


def voice_to_silk(path: Path) -> bytes | None:
    """mp3/wav → QQ 语音（SILK_V3，24k 单声道）。"""
    ff = _ffmpeg()
    if not ff:
        log("没有 ffmpeg，语音发不出去", "WARN")
        return None
    try:
        import pysilk
    except Exception as e:
        log(f"没有 pysilk：{e}", "WARN")
        return None
    tmp = path.with_name(path.stem + ".__tts.pcm")
    try:
        subprocess.run([ff, "-y", "-i", str(path), "-f", "s16le", "-ac", "1",
                        "-ar", "24000", str(tmp)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=60)
        pcm = tmp.read_bytes()
        if not pcm:
            return None
        out = io.BytesIO()
        pysilk.encode(io.BytesIO(pcm), out, 24000, 24000)
        return out.getvalue()
    except Exception as e:
        log(f"转 SILK 失败：{e}", "WARN")
        return None
    finally:
        tmp.unlink(missing_ok=True)


def voice_fallback_text(d: dict) -> str:
    """SILK 解不了时至少把 QQ 自带转写当文字带过去，别整条丢掉。"""
    for att in (d.get("attachments") or [])[:1]:
        if str(att.get("content_type") or "").lower() != "voice":
            continue
        asr = str(att.get("asr_refer_text") or "").strip()
        return f"[语音：{asr}]" if asr else "[语音]"
    return ""


def collect_audios(cfg: dict, d: dict) -> list[str]:
    """下载 QQ 语音，SILK → wav → /api/upload，返回 audio_path。"""
    out: list[str] = []
    for att in (d.get("attachments") or [])[:1]:
        ct = str(att.get("content_type") or "").lower()
        url = str(att.get("url") or "")
        if ct != "voice" or not url:
            continue
        tmpdir = Path(tempfile.mkdtemp(prefix="n01voice_"))
        try:
            try:
                with urllib.request.urlopen(url, timeout=20) as r:
                    raw = r.read(20 * 1024 * 1024 + 1)
            except Exception as e:
                log(f"语音下载失败：{e}", "ERROR")
                continue
            if len(raw) > 20 * 1024 * 1024:
                log("语音太大，跳过", "WARN")
                continue
            if b"#!SILK_V3" not in raw[:16]:
                log(f"语音不是 SILK（head={raw[:8]!r}），跳过", "WARN")
                continue
            wav = tmpdir / "voice.wav"
            if not silk_to_wav(raw, wav):
                continue
            rel = upload_file(cfg, wav)
            if rel:
                out.append(rel)
                try:
                    with wave.open(str(wav), "rb") as w:
                        sec = w.getnframes() / max(1, w.getframerate())
                except Exception:
                    sec = 0.0
                log(f"语音 {len(raw) // 1024}KB / {sec:.1f}s → {rel}", "MEDIA")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
    return out


def forward(cfg: dict, openid: str, text: str,
            images: list[str] | None = None,
            video_paths: list[str] | None = None,
            audio_paths: list[str] | None = None,
            qq: dict | None = None) -> tuple[str, str, bool, bool, str, list, dict | None, dict | None]:
    """把这句转给本地 N-01。

    返回 (她的回复, 本地 turn id, 是否被打断, 是否并进上一张图,
          被并掉的那条 msg_id, 她这一轮要发的表情包列表)。
    """
    headers = {}
    if cfg.get("bot_token"):
        headers["X-Bot-Token"] = str(cfg["bot_token"])
    url = str(cfg.get("forward_url") or "http://127.0.0.1:8765/api/bot/chat")
    payload: dict = {"openid": openid, "text": text}
    if images:
        payload["images"] = images
    if video_paths:
        payload["video_path"] = video_paths
    if audio_paths:
        payload["audio_path"] = audio_paths
    if qq:
        payload["qq"] = qq

    last = None
    for attempt in range(4):
        try:
            r = http_json("POST", url, payload, headers, timeout=180)
            if "reply" in r:
                return (str(r["reply"]), str(r.get("turn_id") or ""),
                        bool(r.get("interrupted")),
                        bool(r.get("merged")),
                        str(r.get("owner_msg_id") or ""),
                        [s for s in (r.get("stickers") or [])
                         if isinstance(s, dict) and s.get("path")],
                        r.get("voice") if isinstance(r.get("voice"), dict) else None,
                        r.get("draw") if isinstance(r.get("draw"), dict) else None)
            raise RuntimeError(f"N-01 返回异常：{r}")
        except RuntimeError as e:
            last = e
            msg = str(e)
            # 4xx 是「这条请求本身有问题」，重试不会变好 —— 直接报出来，
            # 省得日志里刷三行一样的错。只有连不上/服务没起来才值得重试。
            if any(code in msg for code in ("404", "400", "401", "403")) or attempt == 3:
                raise
            log(f"转发重试 {attempt + 1}/3（{e}）", "WARN")
            time.sleep(1.5)
    raise last or RuntimeError("转发失败")


def bot_url(cfg: dict, path: str) -> str:
    base = str(cfg.get("forward_url") or "http://127.0.0.1:8765/api/bot/chat")
    return base.split("/api/bot/")[0].rstrip("/") + path


def lookup_quote(cfg: dict, ref_idx: str, openid: str) -> dict | None:
    """按 QQ 的 ref_idx 去本地 chatlog 找被引用的消息（ID 匹配）。"""
    if not ref_idx:
        return None
    headers = {}
    if cfg.get("bot_token"):
        headers["X-Bot-Token"] = str(cfg["bot_token"])
    try:
        r = http_json("POST", bot_url(cfg, "/api/bot/lookup"),
                      {"ref_idx": ref_idx, "openid": openid},
                      headers, timeout=5)
    except Exception as e:
        log(f"引用查找失败：{e}", "WARN")
        return None
    text = str((r or {}).get("text") or "").strip()
    if not text:
        return None
    return {"text": text, "who": str(r.get("who") or "之前的一条消息"),
            "ts": str(r.get("ts") or "")}


def record_sent(cfg: dict, turn_id: str, entries: list[dict]) -> None:
    """把这一轮 QQ 返回的发消息 id/ref_idx 补进本地 chatlog。"""
    if not turn_id or not entries:
        return
    headers = {}
    if cfg.get("bot_token"):
        headers["X-Bot-Token"] = str(cfg["bot_token"])
    items = [{"id": e.get("id", ""), "ref_idx": e.get("ref", ""),
              "seq": i + 1, "text": str(e.get("text") or "")}
             for i, e in enumerate(entries)]
    try:
        http_json("POST", bot_url(cfg, "/api/bot/sent"),
                  {"turn_id": turn_id, "items": items}, headers, timeout=5)
    except Exception as e:
        log(f"记录 QQ 消息 id 失败：{e}", "WARN")


def post_partial(cfg: dict, turn_id: str, parts: list[str], sent: int) -> None:
    """她本要说几段，只发出去前面几段就被打断 —— 让记忆只留发出去的那些字。

    sent=0 也要发：一句都没出去，记忆里得知道「这句没说出口」。
    """
    if not turn_id:
        return
    headers = {}
    if cfg.get("bot_token"):
        headers["X-Bot-Token"] = str(cfg["bot_token"])
    body = {"turn_id": turn_id,
            "sent_text": "\n".join(str(p) for p in parts[:max(0, sent)]),
            "sent": int(sent), "total": len(parts)}
    try:
        http_json("POST", bot_url(cfg, "/api/bot/partial"), body, headers, timeout=5)
    except Exception as e:
        log(f"标记没发完失败：{e}", "WARN")


def post_recalled(cfg: dict, turn_id: str) -> None:
    """她说完之后被新消息顶掉、把已发的段撤回了 —— 让服务端在记忆里标一笔。"""
    if not turn_id:
        return
    headers = {}
    if cfg.get("bot_token"):
        headers["X-Bot-Token"] = str(cfg["bot_token"])
    try:
        http_json("POST", bot_url(cfg, "/api/bot/recalled"),
                  {"turn_id": turn_id}, headers, timeout=5)
    except Exception as e:
        log(f"标记撤回失败：{e}", "WARN")


def post_interrupted(cfg: dict, openid: str, text: str, qq: dict | None) -> None:
    """还没转发就被下一条顶掉：让服务端补一条未回复记录。"""
    headers = {}
    if cfg.get("bot_token"):
        headers["X-Bot-Token"] = str(cfg["bot_token"])
    try:
        http_json("POST", bot_url(cfg, "/api/bot/interrupted"),
                  {"openid": openid, "text": text, "qq": qq or {}},
                  headers, timeout=5)
    except Exception as e:
        log(f"记录未回复消息失败：{e}", "WARN")


# ---------------------------------------------------------------- 工具

def log(msg: str, level: str = "INFO") -> None:
    """统一输出模板：[HH:MM:SS] [LEVEL] 正文。

    level: INFO / EVENT / MEDIA / MSG / REPLY / SEND / WARN / ERROR / DEBUG
    DEBUG 只在 N01_DEBUG=1 时输出。
    """
    if level == "DEBUG" and not DEBUG:
        return
    text = str(msg).lstrip()
    print(f"[{time.strftime('%H:%M:%S')}] [{level:<5}] {text}", flush=True)


def follow_proactive_log(path: Path | None = None) -> None:
    """把 data/proactive.jsonl 的新记录打到 qqbot 控制台。

    主动发送发生在 N-01 服务进程里，qqbot 只负责 QQ 连接；
    这里 tail 文件，让两个窗口都能看到「她主动发了什么」。
    """
    path = path or (HERE.parent / "data" / "proactive.jsonl")
    try:
        pos = path.stat().st_size
    except OSError:
        pos = 0
    while True:
        time.sleep(0.5)
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size < pos:
            pos = 0
        if size == pos:
            continue
        try:
            with path.open("rb") as f:
                f.seek(pos)
                while True:
                    line = f.readline()
                    if not line:
                        break
                    if not line.endswith(b"\n"):
                        break                    # 半行，等下次写完再读
                    pos = f.tell()
                    try:
                        rec = json.loads(line.decode("utf-8"))
                    except Exception:
                        continue
                    name = (rec.get("target_name") or rec.get("target_uid")
                            or rec.get("target") or "?")
                    text = str(rec.get("text") or "").strip()
                    err = str(rec.get("error") or "").strip()
                    if err:
                        log(f"主动失败 → {name}：{err}", "WARN")
                    else:
                        log(f"主动 → {name}：{text}", "SEND")
        except OSError:
            continue


def event_brief(t: str, d: dict) -> str:
    """事件只打关键字段，不把整包 JSON（含带签名的 URL）倒出来。"""
    if t == "C2C_MESSAGE_CREATE":
        author = d.get("author") if isinstance(d.get("author"), dict) else {}
        oid = str(author.get("user_openid") or author.get("id") or "")
        text = str(d.get("content") or "").strip().replace("\n", " ")[:40]
        atts = d.get("attachments") or []
        kinds = ",".join(str(a.get("content_type") or "?") for a in atts) or "-"
        return f"openid={oid[:12]}… text={text!r} atts={len(atts)}({kinds})"
    return f"keys={','.join(sorted((d or {}).keys()))[:100]}"


def split_text(text: str, limit: int = 1200) -> list[str]:
    """QQ 单条消息有长度限制，太长的切开。"""
    text = text.strip()
    if len(text) <= limit:
        return [text] if text else []
    out, buf = [], ""
    for line in text.splitlines(keepends=True):
        if len(buf) + len(line) > limit and buf:
            out.append(buf)
            buf = ""
        buf += line
        while len(buf) > limit:
            out.append(buf[:limit])
            buf = buf[limit:]
    if buf:
        out.append(buf)
    return out


def bubbles(text: str, limit: int = 3) -> list[str]:
    """把回复按换行拆成几条，像真人连发。

    真人不会把三句话塞进一个气泡里。拆开之后每条单独发，
    条与条之间由发送方按字数等一会儿（见 typing_delay）。

    行数超过 limit 就先并成 limit 条，别一口气刷屏。
    单条超过 QQ 的长度限制再交给 split_text 切。
    """
    s = (text or "").strip()
    if not s:
        return []
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    if not lines:
        return []
    if len(lines) > limit:
        per = (len(lines) + limit - 1) // limit
        lines = ["\n".join(lines[i:i + per]) for i in range(0, len(lines), per)]
    out: list[str] = []
    for ln in lines:
        out.extend(split_text(ln))
    return out


def typing_delay(text: str, cps: float = 4.0,
                 lo: float = 0.6, hi: float = 4.0) -> float:
    """这条消息「打字」要多久。

    cps 是一秒钟打几个字：中文手机打字大概 3～5 个/秒，默认 4。
    夹在 lo～hi 之间 —— 太短看不出停顿，太长对方会以为她卡了。
    """
    n = len(str(text or "").strip())
    try:
        cps = float(cps) or 4.0
    except (TypeError, ValueError):
        cps = 4.0
    return max(lo, min(hi, n / max(cps, 0.5)))


def think_delay(text: str, base: float = 1.5, per: float = 0.15,
                hi: float = 12.0) -> float:
    """第一条发出前「看到消息、想一想」的时间。

    真人不会秒回：先愣一下，再开始打。字数越多，想得越久一点。
    1.5 秒 + 每字 0.15 秒，10 个字约 3 秒，封顶 12 秒。
    """
    n = len(str(text or "").strip())
    try:
        base = float(base)
        per = float(per)
    except (TypeError, ValueError):
        base, per = 1.5, 0.15
    return max(0.0, min(hi, base + n * per))


# ---------------------------------------------------------------- 已发消息

def chat_key(target: str) -> str:
    return f"c2c:{target}"


def remember_sent(st: dict, chat: str, target: str,
                  res: dict, text: str) -> dict | None:
    """把发消息返回的 id / ext_info.ref_idx 记下来，供撤回和引用。"""
    res = res or {}
    mid = str(res.get("id") or "")
    if not mid:
        return None
    entry = {
        "chat": chat,
        "target": target,
        "kind": "c2c",
        "id": mid,
        "ref": str(((res.get("ext_info") or {}).get("ref_idx")) or ""),
        "ts": int(time.time()),
        "text": text[:120],
    }
    with _state_lock:
        sent = st.setdefault("sent", [])
        sent.append(entry)
        del sent[:-200]
        save_state(st)
    return entry


def find_sent(st: dict, ref_idx: str) -> dict | None:
    """按 ext_info.ref_idx 找回她之前发的那条（用户引用它时用）。"""
    if not ref_idx:
        return None
    for entry in reversed(st.get("sent") or []):
        if entry.get("ref") == ref_idx:
            return entry
    return None


def remember_message(st: dict, idx: str, text: str, author: dict) -> None:
    """把收到的私聊消息按 msg_idx 记下来，以后被引用时能找回原文。"""
    idx = str(idx or "")
    if not idx:
        return
    entry = {
        "idx": idx,
        "kind": "c2c",
        "openid": _author_id(author),
        "name": str(author.get("username") or "").strip(),
        "ts": int(time.time()),
        "text": str(text or "")[:400],
    }
    with _state_lock:
        msgs = st.setdefault("messages", [])
        if any(m.get("idx") == idx for m in msgs):
            return
        msgs.append(entry)
        del msgs[:-300]
        save_state(st)


def find_message(st: dict, idx: str) -> dict | None:
    """按 msg_idx 找以前收到的私聊消息。"""
    if not idx:
        return None
    for entry in reversed(st.get("messages") or []):
        if entry.get("idx") == idx and entry.get("kind", "c2c") == "c2c":
            return entry
    return None


def _author_id(author: dict) -> str:
    if not isinstance(author, dict):
        return ""
    return str(author.get("user_openid") or author.get("id") or "")


def _attachment_label(att: dict) -> str:
    ct = str(att.get("content_type") or "").lower()
    name = str(att.get("filename") or "").strip()
    if ct.startswith("image"):
        return "[图片]"
    if ct.startswith("video"):
        return "[视频]"
    if ct == "voice":
        asr = str(att.get("asr_refer_text") or "").strip()
        return f"[语音：{asr}]" if asr else "[语音]"
    if ct == "file":
        return f"[文件：{name}]" if name else "[文件]"
    return f"[附件：{name}]" if name else "[附件]"


def _ark_label(ark: dict) -> str:
    if not isinstance(ark, dict):
        return ""
    fields = ark.get("fields") if isinstance(ark.get("fields"), dict) else {}
    title = str(fields.get("title") or ark.get("prompt") or "").strip()
    name = str(ark.get("ark_name") or "").strip()
    if title and name:
        return f"[{name}：{title}]"
    if title:
        return f"[卡片：{title}]"
    if name:
        return f"[{name}]"
    return ""


def _element_text(el: dict) -> str:
    """把 msg_elements 的一个元素压成一句话（引用消息的原文）。"""
    if not isinstance(el, dict):
        return ""
    parts: list[str] = []
    content = str(el.get("content") or "").strip()
    if content:
        parts.append(content)
    ark = el.get("ark_data")
    if isinstance(ark, dict):
        label = _ark_label(ark)
        if label:
            parts.append(label)
    for att in el.get("attachments") or []:
        if isinstance(att, dict):
            parts.append(_attachment_label(att))
    for nested in el.get("msg_elements") or []:
        text = _element_text(nested)
        if text:
            parts.append(text)
    return " ".join(p for p in parts if p).strip()


def _find_element(elements, ref_idx: str) -> dict | None:
    if not isinstance(elements, list):
        return None
    for el in elements:
        if not isinstance(el, dict):
            continue
        if ref_idx and str(el.get("msg_idx") or "") == ref_idx:
            return el
    for el in elements:
        if not isinstance(el, dict):
            continue
        found = _find_element(el.get("msg_elements") or [], ref_idx)
        if found:
            return found
    # 有些引用只给一个 msg_elements，不带 msg_idx；单元素时直接用它
    if ref_idx and len(elements) == 1 and isinstance(elements[0], dict):
        return elements[0]
    return None


def _when(ts) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))
    except (TypeError, ValueError, OSError):
        return ""


def resolve_quote(st: dict, d: dict, ref_idx: str,
                  author: dict) -> dict | None:
    """找出对方引用/回复的那条消息：msg_elements → 她发过的 → 收到过的。"""
    try:
        mtype = int(d.get("message_type") or 0)
    except (TypeError, ValueError):
        mtype = 0
    if not ref_idx and mtype != 103:
        return None

    elements = d.get("msg_elements") or []
    el = _find_element(elements, ref_idx) if elements else None
    if el is None and not ref_idx and isinstance(elements, list) and elements:
        # message_type=103 但没带 ref_msg_idx：把第一个元素当作被引用的内容
        el = elements[0] if isinstance(elements[0], dict) else None

    sent = find_sent(st, ref_idx) if ref_idx else None
    msg = find_message(st, ref_idx) if (ref_idx and not sent) else None
    text = _element_text(el) if el else ""
    if not text and sent:
        text = str(sent.get("text") or "")
    if not text and msg:
        text = str(msg.get("text") or "")

    ea = el.get("author") if isinstance(el, dict) else {}
    ea = ea if isinstance(ea, dict) else {}
    ename = str(ea.get("username") or "").strip()
    eid = _author_id(ea)
    cur = _author_id(author)

    if sent:
        who = "你之前说的"
    elif ea and (ea.get("bot") or ename or eid):
        if ea.get("bot"):
            who = "你之前说的"
        elif eid and cur and eid == cur:
            who = "自己之前说的"
        elif ename:
            who = f"「{ename}」之前说的"
        else:
            who = "之前的一条消息"
    elif msg:
        if msg.get("openid") and cur and msg["openid"] == cur:
            who = "自己之前说的"
        elif msg.get("name"):
            who = f"「{msg['name']}」之前说的"
        else:
            who = "之前的一条消息"
    else:
        who = "一条更早的消息"

    text = " ".join(text.split())
    if len(text) > 240:
        text = text[:239] + "…"
    when = _when((sent or {}).get("ts") or (msg or {}).get("ts"))
    return {"who": who, "text": text, "ts": when}


def quote_prefix(quote: dict | None) -> str:
    if not quote:
        return ""
    who = str(quote.get("who") or "一条更早的消息")
    text = str(quote.get("text") or "")
    when = f"（{quote['ts']}）" if quote.get("ts") else ""
    if text:
        return f"[对方引用了{who}{when}：「{text}」]\n"
    return f"[对方引用了{who}{when}（原文没找到）]\n"


def recall_entry(qq: QQ, entry: dict) -> None:
    qq.recall_c2c(str(entry["target"]), str(entry["id"]))


def recall_last(qq: QQ, st: dict, chat: str) -> tuple[dict | None, bool]:
    """撤回这个会话里她最后发的一条；返回 (那条记录, 是否成功)。"""
    entry = None
    with _state_lock:
        for e in reversed(st.get("sent") or []):
            if e.get("chat") == chat:
                entry = e
                break
    if not entry:
        return None, False
    ok = True
    try:
        recall_entry(qq, entry)
        log(f"已撤回 {entry.get('id')}", "INFO")
    except Exception as e:
        ok = False
        log(f"撤回失败：{e}", "WARN")
    with _state_lock:
        sent = st.setdefault("sent", [])
        try:
            sent.remove(entry)
        except ValueError:
            pass
        save_state(st)
    return entry, ok


# ---------------------------------------------------------------- 主循环

def dispatch(qq: QQ, cfg: dict, st: dict, event: dict) -> None:
    """在收消息的主循环里快速跑完：判断类型、去重，然后把慢活丢给线程池。

    主循环必须保持轻，否则心跳会被她那几十秒的回复卡住。
    """
    t = event.get("t")
    d = event.get("d") or {}
    if t in ("READY", "RESUMED"):
        return
    if t != "C2C_MESSAGE_CREATE":
        log(f"（这个事件我不处理：{t}）", "EVENT")
        return

    msg_id = str(d.get("id") or "")
    msg_idx = scene_ext(d).get("msg_idx") or ""
    key = f"{msg_id}|{msg_idx}" if msg_idx else msg_id
    with _state_lock:
        seen = st.setdefault("seen", [])
        if key and key in seen:
            return                          # 官方会重复推送，去重
        if key:
            seen.append(key)
            del seen[:-500]
            save_state(st)

    _pool.submit(handle_event, qq, cfg, st, event)


def handle_event(qq: QQ, cfg: dict, st: dict, event: dict) -> None:
    """真正干活的：转发给 N-01，再把回复发回 QQ。跑在线程池里。"""
    t = event.get("t")
    d = event.get("d") or {}
    content = str(d.get("content") or "").strip()
    raw_content = content
    author = d.get("author") or {}
    ext = scene_ext(d)
    msg_idx = str(ext.get("msg_idx") or "")
    ref_msg_idx = str(ext.get("ref_msg_idx") or "")

    if t != "C2C_MESSAGE_CREATE":
        return
    openid = str(author.get("user_openid") or "")
    if not openid:
        return
    who = f"单聊 {openid[:10]}…"

    msg_id = str(d.get("id") or "")
    token = msg_id or f"{time.time()}"
    mark_latest(openid, token)

    def send(text, seq=1, quote_id=None):
        return qq.send_c2c(openid, text, msg_id, seq, quote_id)

    # /撤回：撤回这个私聊里她最后发的一条
    if cfg.get("recall_command", True) and raw_content in ("/撤回", "/recall"):
        entry, ok = recall_last(qq, st, chat_key(openid))
        if entry and ok:
            note = "撤回了。"
        elif entry:
            note = "撤回失败（可能已经超过 2 分钟）。"
        else:
            note = "没有可撤回的。"
        try:
            send(note)
        except Exception as e:
            log(f"回消息失败：{e}", "ERROR")
        return

    if d.get("attachments"):
        begin_pending_media(openid, token)
    images = collect_images(d)
    videos = collect_videos(cfg, d)
    audios = collect_audios(cfg, d)
    if not audios and not content:
        content = voice_fallback_text(d)
    pending_texts = take_pending_texts(openid, token)
    if pending_texts:
        add = "\n".join(str(x.get("text") or "").strip()
                         for x in pending_texts if str(x.get("text") or "").strip())
        if add:
            content = f"{content}\n{add}".strip() if content.strip() else add

    # 对方引用/回复了哪条：先按 QQ id 查本地 chatlog；
    # 查不到再退回 msg_elements / 本地 state 里的文本。
    quote = lookup_quote(cfg, ref_msg_idx, openid) if ref_msg_idx else None
    if not quote:
        quote = resolve_quote(st, d, ref_msg_idx, author)
    prefix = quote_prefix(quote)
    if prefix:
        content = prefix + content

    if not content and not images and not videos and not audios:
        return

    summary = raw_content
    if not summary:
        if images and videos:
            summary = "（图片/视频）"
        elif images:
            summary = "（图片）"
        elif videos:
            summary = "（视频）"
        elif audios:
            summary = "（语音）"
        elif quote:
            summary = "（引用）"
    remember_message(st, msg_idx, summary, author)

    qq_meta = {"msg_id": msg_id, "msg_idx": msg_idx, "ref_idx": ref_msg_idx,
               "ts": str(d.get("timestamp") or d.get("time") or "")}
    if not images and not videos:
        parent = pending_parent(openid, token)
        if parent is not None:
            add_pending_text(openid, content, qq_meta)
            if is_latest(openid, token):
                mark_latest(openid, str(parent.get("token") or ""))
            log(f"并入正在下载的图片：{content[:30]}", "INFO")
            return
    log(f"{who}：{content[:40] or summary or '（消息）'}", "MSG")
    if not is_latest(openid, token):
        log("已有更新的消息，不转发这一条", "WARN")
        post_interrupted(cfg, openid, content or summary or "（一条消息）", qq_meta)
        return

    try:
        reply, turn_id, interrupted, merged, owner_msg, stickers_in, voice, drawing = forward(
            cfg, openid, content, images, videos, audios, qq=qq_meta)
    except Exception as e:
        if not is_latest(openid, token):
            log("已被下一条消息打断，丢弃旧请求的错误", "WARN")
            return
        log(f"转发失败：{e}", "ERROR")
        note = "（她好像没在。等一下再试。）"
        if "404" in str(e):
            note = "（我还不认识你。让管理员把这个 openid 登记一下。）"
            log("这个 openid 还没绑账号，复制它去管理面板绑定：", "WARN")
            log(f"{openid}", "WARN")
        try:
            send(note)
        except Exception:
            pass
        return

    if merged:
        # 这条文字已经并进前面那条图片；图片那一轮负责回。
        if owner_msg and is_latest(openid, token):
            mark_latest(openid, owner_msg)
        log("并入上一条图片消息", "INFO")
        return
    if interrupted:
        log("上一轮已打断，这条回复不发", "WARN")
        return
    if not is_latest(openid, token):
        log("已有更新的消息，丢弃这一轮回复", "WARN")
        return

    # 这一轮是语音：转成 SILK 发一条语音消息，文字就不重复发了
    if voice and voice.get("path"):
        vp = (HERE.parent / str(voice["path"])).resolve()
        try:
            vp.relative_to((HERE.parent / "data" / "voice").resolve())
        except (ValueError, OSError):
            log(f"语音路径不对，改成文字发：{voice.get('path')}", "WARN")
            vp = None
        if vp is not None and vp.is_file():
            silk = voice_to_silk(vp)
            if silk:
                try:
                    info = qq.upload_voice(openid, silk, vp.stem + ".silk")
                    qq.send_media(openid, info, msg_id, 1)
                    log(f"发语音 {len(silk)//1024}KB：{reply[:24]!r}", "SEND")
                    if turn_id:
                        record_sent(cfg, turn_id, [])
                    return
                except Exception as e:
                    log(f"发语音失败，改成文字：{e}", "WARN")
            else:
                log("语音转 SILK 失败，改成文字", "WARN")

    # 一句话一个气泡，像真人连发；超过 3 条就并起来，别刷屏
    parts = bubbles(reply)
    if not parts and not stickers_in:
        log("没有可发的内容", "WARN")
        return
    # 官方限制：单聊被动回复最多 4 次 —— 文字段和表情包共用这 4 次
    max_parts = max(1, 4 - len(stickers_in))
    if len(parts) > max_parts:
        parts = parts[:max_parts]
        parts[-1] = parts[-1].rstrip("…") + "…"
        log(f"回复太长，截到 {max_parts} 段", "WARN")

    quote_id = msg_idx if (cfg.get("quote_reply", False) and msg_idx) else ""
    # 打字速度：一条发完，下一条按字数等一会儿，看起来像人在敲
    typing = bool(cfg.get("typing_sim", True))
    try:
        cps = float(cfg.get("typing_cps", 4.0) or 4.0)
    except (TypeError, ValueError):
        cps = 4.0
    try:
        tmax = float(cfg.get("typing_max", 4.0) or 4.0)
    except (TypeError, ValueError):
        tmax = 4.0
    # 第一条之前的「想一想」
    think = bool(cfg.get("typing_think", True))
    try:
        think_base = float(cfg.get("typing_think_base", 1.5) or 1.5)
        think_per = float(cfg.get("typing_think_per_char", 0.15) or 0.15)
    except (TypeError, ValueError):
        think_base, think_per = 1.5, 0.15
    sent_entries: list[dict] = []
    for i, part in enumerate(parts):
        if typing:
            if i == 0 and think:
                time.sleep(think_delay(part, think_base, think_per))
            elif i:
                time.sleep(typing_delay(part, cps, hi=tmax))
        if not is_latest(openid, token):
            # 说出去的话不撤回；剩下的段不发了，记忆里只留发出去的
            log("发送途中被下一条消息打断，剩下的段不发了", "WARN")
            record_sent(cfg, turn_id, sent_entries)   # 发出去的也要记 id，不然 /撤回 找不到
            post_partial(cfg, turn_id, parts, i)
            return
        quote = quote_id if i == 0 else None
        try:
            try:
                res = send(part, i + 1, quote)
            except Exception as e:
                if not quote:
                    raise
                # 引用失败（比如 msg_idx 过期）就退一步，先保证话能发出去
                log(f"引用失败（{e}），改发普通消息", "WARN")
                res = send(part, i + 1, None)
        except Exception as e:
            log(f"回消息失败（第 {i + 1} 段）：{e}", "ERROR")
            # 发送出错是另一回事：把已经发出去的半截收回，
            # 别让人看到一串报错残骸。收回成功了就在记忆里标一笔。
            gone = True
            for entry in sent_entries:
                try:
                    recall_entry(qq, entry)
                except Exception as e2:
                    gone = False
                    log(f"撤回失败：{e2}", "WARN")
            if sent_entries and gone:
                post_recalled(cfg, turn_id)
            return
        entry = remember_sent(st, chat_key(openid), openid,
                              res, part)
        if entry:
            sent_entries.append(entry)
    if not is_latest(openid, token):
        # 全部段都发出去了，只是紧接着又来了新消息：留着，不撤
        log("发送完后已有更新消息，这一轮照旧留着", "INFO")
        record_sent(cfg, turn_id, sent_entries)
        return
    record_sent(cfg, turn_id, sent_entries)
    log(f"回 {len(parts)} 段 / {len(reply)} 字：{reply[:60]!r}", "REPLY")

    # 图片和表情包也要排队：不能打完字立刻糊一张上来。
    # 只有图没有字的时候，它自己就是"第一句"，照样先想一想。
    try:
        img_wait = float(cfg.get("typing_image_delay", 3.0))
        sticker_wait = float(cfg.get("typing_sticker_delay", 2.0))
    except (TypeError, ValueError):
        img_wait, sticker_wait = 3.0, 2.0
    sent_media = False

    def _pause_before_media(default_wait: float, sample: str) -> None:
        """发图/表情前等一会儿。设成 0 就是不等，直接跟着上一条发。"""
        nonlocal sent_media
        if not typing or default_wait <= 0:
            sent_media = True
            return
        if parts or sent_media:
            time.sleep(default_wait)
        else:
            time.sleep(think_delay(sample, think_base, think_per))
        sent_media = True

    # 她画了张图：当普通图片发出去
    if drawing and drawing.get("path"):
        dp = (HERE.parent / str(drawing["path"])).resolve()
        root_draw = (HERE.parent / "drawings").resolve()
        root_media = (HERE.parent / "data" / "media").resolve()
        try:
            dp.relative_to(root_draw)
        except (ValueError, OSError):
            try:
                dp.relative_to(root_media)
            except (ValueError, OSError):
                log(f"图片路径不对，跳过：{drawing.get('path')}", "WARN")
                dp = None
        if dp is not None and dp.is_file():
            try:
                _pause_before_media(img_wait, str(drawing.get("prompt") or "画"))
                data = dp.read_bytes()
                info = qq.upload_image(openid, data, dp.name)
                time.sleep(0.8)
                qq.send_media(openid, info, msg_id, len(parts) + 1)
                log(f"发画 {len(data)//1024}KB：{str(drawing.get('prompt'))[:20]}", "SEND")
            except Exception as e:
                log(f"发画失败：{e}", "WARN")

    # 她这一轮要发的表情包：先传到 QQ，再单独发一条图片消息。
    # 放在文字之后 —— 像真人说完话再补一张图。
    for k, s in enumerate(stickers_in):
        if not is_latest(openid, token):
            log("表情包没发：已经有更新的消息", "WARN")
            return
        _pause_before_media(sticker_wait, "表情包")
        p = HERE.parent / str(s.get("path"))
        try:
            # 只认表情包目录里的文件，别让一个怪路径读到别处去
            p = p.resolve()
            p.relative_to((HERE.parent / "stickers").resolve())
        except (ValueError, OSError):
            log(f"表情包路径不对，跳过：{s.get('path')}", "WARN")
            continue
        try:
            try:
                data, fname = p.read_bytes(), p.name
                if len(data) > MAX_UPLOAD:
                    shrunk = shrink_image(p)
                    if shrunk is None:
                        log(f"表情包太大（{len(data)//1024//1024}MB），缩不下来，跳过：{p.name}", "WARN")
                        continue
                    data, fname = shrunk
                    log(f"表情包太大，缩成 {len(data)//1024}KB 再发", "WARN")
                info = qq.upload_image(openid, data, fname)
            except Exception as e1:
                # 格式被拒（850019）：换成动图 webp / apng 再试，
                # 尽量别把动图弄成静图
                alt = reformat_sticker(p)
                if alt is None:
                    raise e1
                data2, fname2 = alt
                info = qq.upload_image(openid, data2, fname2)
                log(f"原格式传不上去，改用 {fname2.rsplit('.', 1)[-1]}"
                    f"（{len(data2)//1024}KB）", "WARN")
            qq.send_media(openid, info, msg_id, len(parts) + k + 1)
            log(f"发表情包 {s.get('name') or p.name}", "SEND")
        except Exception as e:
            log(f"发表情包失败：{e}", "WARN")


MAX_UPLOAD = 5 * 1024 * 1024      # 二进制直传的硬上限
_SHRINK_PLANS = ((320, 12), (240, 10), (180, 8), (140, 6))
_ANIM_EXT = (".gif", ".webp")


def _ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


def _run_ff(args: list[str], out: Path, timeout: int = 40) -> bool:
    ff = _ffmpeg()
    if not ff:
        return False
    try:
        subprocess.run([ff, "-y"] + args + [str(out)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=timeout)
        return out.exists() and out.stat().st_size > 0
    except Exception:
        return False


def _read_and_clean(out: Path) -> bytes | None:
    try:
        return out.read_bytes()
    except OSError:
        return None
    finally:
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass


def shrink_image(path: Path) -> tuple[bytes, str] | None:
    """图太大时缩一张，**动图还是动的**。

    逐档降尺寸和帧率，缩到二进制直传的 5MB 以内就返回。
    返回 (字节, 建议文件名)；缩不下来返回 None。
    """
    animated = path.suffix.lower() in _ANIM_EXT
    try:
        if path.stat().st_size <= MAX_UPLOAD:
            # 本来就不超，别用 ffmpeg 重压一遍 —— 重压可能反而更大
            return path.read_bytes(), path.name
    except OSError:
        return None
    for width, fps in _SHRINK_PLANS:
        if animated:
            out = path.with_name(path.stem + ".__tmp.gif")
            # min(…, iw)：只缩不放，别把 240px 的小图拉成 320px
            vf = (f"fps={fps},scale='min({width},iw)':-1:flags=lanczos,split[a][b];"
                  f"[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=bayer")
            ok = _run_ff(["-i", str(path), "-filter_complex", vf, "-loop", "0"], out)
        else:
            out = path.with_name(path.stem + ".__tmp.png")
            ok = _run_ff(["-i", str(path),
                          "-vf", f"scale='min({width},iw)':-2", "-frames:v", "1"], out)
        if not ok:
            try:
                out.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        if out.stat().st_size <= MAX_UPLOAD:
            data = _read_and_clean(out)
            if data:
                return data, path.stem + (".gif" if animated else ".png")
        else:
            try:
                out.unlink(missing_ok=True)
            except OSError:
                pass
    return None


def reformat_sticker(path: Path) -> tuple[bytes, str] | None:
    """QQ 拒了原格式时的退路：换成动图 webp，再不行才退成图。

    以前这里是「抽第一帧转 png」—— 动图会变成静图，太亏。
    """
    for ext, extra in ((".webp", ["-c:v", "libwebp_anim", "-loop", "0", "-q:v", "70"]),
                       (".png", ["-plays", "0", "-f", "apng"])):
        out = path.with_name(path.stem + ".__tmp" + ext)
        if not _run_ff(["-i", str(path)] + extra, out):
            try:
                out.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        data = _read_and_clean(out)
        if data:
            return data, path.stem + ext
    return None


def run() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    cfg = load_config()
    st = load_state()
    qq = QQ(cfg)
    intents = int(cfg.get("intents") or INTENT_C2C)

    threading.Thread(target=follow_proactive_log, daemon=True).start()

    backoff = 3
    while True:
        ws = None
        try:
            url = qq.gateway()
            log(f"连网关 {url}")
            ws = WSClient(url)
            ws.connect()

            # 等 hello
            hb = 30.0
            deadline = time.time() + 15
            while time.time() < deadline:
                text = ws.recv_text(timeout=3)
                if not text:
                    continue
                msg = json.loads(text)
                if msg.get("op") == 10:
                    hb = float((msg.get("d") or {}).get("heartbeat_interval") or 30000) / 1000
                    break

            ws.send_text(json.dumps({
                "op": 2,
                "d": {"token": f"QQBot {qq.token()}", "intents": intents,
                      "shard": [0, 1],
                      "properties": {"$os": "windows", "$browser": "n01"}},
            }, ensure_ascii=False))
            log(f"已 identify，心跳 {hb:.0f} 秒")

            last_hb = time.time()
            seq = 0
            backoff = 3

            while True:
                text = ws.recv_text(timeout=1.0)
                if text:
                    msg = json.loads(text)
                    op = msg.get("op")
                    if op == 0:
                        seq = msg.get("s") or seq
                        t = msg.get("t") or "?"
                        if t in ("READY", "RESUMED"):
                            log(f"会话就绪：{t}")
                        else:
                            # 只打关键字段；要整包 JSON 就设 N01_DEBUG=1
                            log(f"{t} {event_brief(t, msg.get('d') or {})}",
                                "EVENT")
                            if DEBUG:
                                log(json.dumps(msg.get("d"), ensure_ascii=False),
                                    "DEBUG")
                        dispatch(qq, cfg, st, msg)
                    elif op == 11:
                        pass                      # 心跳确认
                    elif op in (7, 9):
                        log("服务器要求重连", "WARN")
                        raise WSError("reconnect")
                    else:
                        log(f"收到 op={op}：{str(text)[:120]}", "DEBUG")
                if time.time() - last_hb >= hb:
                    ws.send_text(json.dumps({"op": 1, "d": seq}))
                    last_hb = time.time()

        except KeyboardInterrupt:
            log("手动停止")
            break
        except Exception as e:
            log(f"断开：{e}，{backoff} 秒后重连", "WARN")
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)
        finally:
            if ws:
                ws.close()


if __name__ == "__main__":
    run()




