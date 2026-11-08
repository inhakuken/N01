"""server.py — 网页版界面 + 账号登录。

    启动：python server.py        （或双击 启动网页.bat）
    访问：http://127.0.0.1:8765

账号：accounts.json，密码存 PBKDF2 哈希。角色 admin / user。
首次启动若没有账号，会自动建 uid00（admin）并在控制台打印一次性随机密码。
用 python accounts.py 增删账号、改密码、改角色。

记忆不按账号隔离 —— 她记得所有人的话，只在「说什么」上自己拿捏。
会话上下文（最近几条消息）也是共享一份。

接口：
    POST /api/login     {uid,password}  -> 设置会话 cookie
    POST /api/logout
    GET  /api/me
    POST /api/chat      {text}          -> SSE 流
    GET  /api/history
    GET  /api/stats
    POST /api/bot/chat                  QQ 私聊对话（可被下一条打断）
    POST /api/bot/interrupted           补记一条被打断的消息
    POST /api/bot/lookup                按 QQ ref_idx 查引用
    POST /api/bot/sent                  记录 QQ 已发消息 id
    GET  /api/admin/users               （仅管理员）
    POST /api/admin/openid             （仅管理员）
"""

from __future__ import annotations

import json
import os
import random
import secrets
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

from . import accounts, draw, media, omni, stickers, tts, tts_launcher
from .config import Config
from .engine import Engine, GenerationCancelled
from .llm import CancelToken, DeepSeekClient, MultiClient
from .paths import BASE, WEB
from .store import Store, face_ids

PORT = 8765
SESSION_TTL = 7 * 24 * 3600           # 7 天

_engine: Engine | None = None
_sessions: dict[str, dict] = {}       # sid -> {uid, role, exp}
_locks: dict[str, threading.Lock] = {}   # 每个 uid 一把，不同人互不阻塞
_locks_guard = threading.Lock()

# 所有对话模型严格串行：一轮里的上传、Omni 转述、抽帧、DeepSeek 生成
# 都在这把锁里一步一步走。异步打分不走这里，照常后台跑。
_turn_lock = threading.Lock()


def lock_for(uid: str) -> threading.Lock:
    """同一个人的消息要排队（保证上下文顺序），不同的人并行。"""
    key = str(uid)
    with _locks_guard:
        lk = _locks.get(key)
        if lk is None:
            lk = _locks[key] = threading.Lock()
        return lk


# 网页端「同一个人发了新消息」：取消旧轮的生成，但旧轮会把媒体转述做完、
# 写一条 interrupted 再退出。QQ 那边用的是 _BotGeneration.cancel。
_chat_tokens: dict[str, CancelToken] = {}
_chat_tokens_lock = threading.Lock()


def begin_chat_turn(uid: str) -> CancelToken:
    with _chat_tokens_lock:
        old = _chat_tokens.get(str(uid))
        if old is not None:
            old.cancel()
        tok = CancelToken()
        _chat_tokens[str(uid)] = tok
        return tok


def end_chat_turn(uid: str, tok: CancelToken) -> None:
    with _chat_tokens_lock:
        if _chat_tokens.get(str(uid)) is tok:
            _chat_tokens.pop(str(uid), None)


class _BotGeneration:
    def __init__(self, uid: str, media: bool = False,
                 qq: dict | None = None):
        self.uid = uid
        self.cancel = CancelToken()
        self.done = threading.Event()
        self.media = bool(media)
        self.qq = dict(qq or {})
        self.owner_msg_id = str(self.qq.get("msg_id") or "")
        self._state_lock = threading.Lock()
        self._started = False
        self._extra_texts: list[str] = []

    def add_text(self, text: str) -> bool:
        """还没开始生成时，把紧跟图片的文字并进来。"""
        text = str(text or "").strip()
        if not text:
            return False
        with self._state_lock:
            if not self.media or self._started or self.cancel.is_set():
                return False
            self._extra_texts.append(text)
            return True

    def mark_started(self) -> None:
        with self._state_lock:
            self._started = True

    def take_texts(self) -> list[str]:
        with self._state_lock:
            out = self._extra_texts
            self._extra_texts = []
            return out


_bot_gens: dict[str, _BotGeneration] = {}
_bot_gens_lock = threading.Lock()
# 所有 QQ 对话一次只跑一轮：按请求到达顺序排队，像真人不能同时回两个人。
_chat_cond = threading.Condition()
_chat_next = 0
_chat_serving = 0


def begin_bot_generation(uid: str, *, media: bool = False,
                         qq: dict | None = None) -> _BotGeneration:
    """所有 QQ 对话按到达顺序串行；同一个人发新消息时取消旧轮。

    取消只是让它别再生成；旧轮如果正在做 Omni 转述，会先把转述做完、
    写一条带媒体描述的 interrupted，再结束。
    """
    global _chat_next
    key = str(uid)
    with _chat_cond:
        ticket = _chat_next
        _chat_next += 1

    with _bot_gens_lock:
        old = _bot_gens.get(key)
        if old is not None and not old.done.is_set():
            old.cancel.cancel()
        gen = _BotGeneration(key, media=media, qq=qq)
        _bot_gens[key] = gen
    if old is not None and not old.done.is_set():
        old.done.wait()

    with _chat_cond:
        while ticket != _chat_serving:
            _chat_cond.wait()
    return gen


def try_merge_bot_text(uid: str, text: str) -> _BotGeneration | None:
    """图片还在下载/3 秒延迟里时，紧跟的文字并进同一轮，不取消图片。"""
    with _bot_gens_lock:
        gen = _bot_gens.get(str(uid))
    if gen is None or gen.done.is_set():
        return None
    return gen if gen.add_text(text) else None


def end_bot_generation(gen: _BotGeneration) -> None:
    global _chat_serving
    gen.done.set()
    with _bot_gens_lock:
        if _bot_gens.get(gen.uid) is gen:
            _bot_gens.pop(gen.uid, None)
    with _chat_cond:
        _chat_serving += 1
        _chat_cond.notify_all()


IDLE_A, IDLE_B = 8, 23       # 空闲时间：早上 8 点到晚上 11 点
IDLE_MIN_MINUTES, IDLE_MAX_MINUTES = 20, 40

# 「没人跟她说话」从什么时候算起：任何一轮对话都会刷新这个时间
_last_active = time.time()
_active_lock = threading.Lock()


def touch_activity() -> None:
    """有人跟她说话了 —— 空闲计时重新开始。"""
    global _last_active
    with _active_lock:
        _last_active = time.time()


def _idle_seconds() -> float:
    with _active_lock:
        return time.time() - _last_active


class _IdleWorker:
    """8–23 点之间每 40–80 分钟给她一次自己的时间。"""

    def __init__(self, engine: Engine):
        self._engine = engine
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.gen: _BotGeneration | None = None
        self.active = False
        self.thread = threading.Thread(target=self._run, daemon=True,
                                       name="idle")

    @property
    def engine(self) -> Engine:
        """每次都拿当前的引擎 —— 换了模型/配置之后，空闲轮也跟着换。"""
        return _engine or get_engine()

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()

    def interrupt(self, uid: str) -> bool:
        """有人发消息：取消正在进行的空闲轮。"""
        with self.lock:
            if not self.active or self.gen is None:
                return False
            self.gen.cancel.cancel()
            return True

    @staticmethod
    def _in_window(now: datetime | None = None) -> bool:
        now = now or datetime.now()
        return IDLE_A <= now.hour < IDLE_B

    def _wait_window(self) -> bool:
        while not self.stop_event.is_set():
            now = datetime.now()
            if self._in_window(now):
                return True
            if now.hour < IDLE_A:
                target = now.replace(hour=IDLE_A, minute=0, second=0, microsecond=0)
            else:
                target = (now + timedelta(days=1)).replace(
                    hour=IDLE_A, minute=0, second=0, microsecond=0)
            wait = max(1, min(60, int((target - now).total_seconds())))
            if self.stop_event.wait(wait):
                return False
        return False

    def _queue_free(self) -> bool:
        with _chat_cond:
            if _chat_next != _chat_serving:
                return False
        with _bot_gens_lock:
            for key, gen in _bot_gens.items():
                if key != "__idle__" and not gen.done.is_set():
                    return False
        return True

    def _run_once(self) -> None:
        gen = begin_bot_generation("__idle__", media=False, qq={})
        with self.lock:
            self.gen = gen
            self.active = True
        try:
            if gen.cancel.is_set():
                return
            rows = accounts.load().get("users") or []
            roster = [{k: u.get(k) for k in ("uid", "name", "relation")}
                      for u in rows if u.get("uid")]
            _turn_lock.acquire()
            try:
                list(self.engine.chat_stream(
                    "（现在没人跟你说话，你自己待一会儿。）",
                    uid="__idle__",
                    profile={"name": "空", "relation": "本人", "roster": roster},
                    idle=True, no_store=True, cancel=gen.cancel))
            finally:
                _turn_lock.release()
        except Exception:
            pass
        finally:
            with self.lock:
                self.active = False
                self.gen = None
            end_bot_generation(gen)

    def _run(self) -> None:
        while not self.stop_event.is_set():
            if not self._wait_window():
                return
            wait = random.randint(IDLE_MIN_MINUTES, IDLE_MAX_MINUTES) * 60
            while not self.stop_event.is_set() and self._in_window():
                # 有人说过话就重新等：空闲的前提是「真的冷场了」
                if _idle_seconds() < wait:
                    if self.stop_event.wait(30):
                        return
                    continue
                if not self._queue_free():
                    if self.stop_event.wait(60):
                        return
                    continue
                self._run_once()
                # 这一轮也算一次活动，免得刚发完又马上来一轮
                touch_activity()
                wait = random.randint(IDLE_MIN_MINUTES, IDLE_MAX_MINUTES) * 60
                if self.stop_event.wait(30):
                    return


_idle_worker: _IdleWorker | None = None


# ---------------------------------------------------------------- 单例

def get_engine() -> Engine:
    global _engine
    if _engine is None:
        cfg = Config(BASE / "config.json")
        providers = cfg.providers()
        if not providers:
            raise RuntimeError("没有可用的模型（在网页里填一次 API key 就行）")
        client = MultiClient(providers)
        _engine = Engine(cfg, Store(BASE), client)
        _engine.retry_pending()
        _engine.start_retry_loop(float(cfg.data.get("retry_interval", 600)))
        global _idle_worker
        if _idle_worker is None:
            _idle_worker = _IdleWorker(_engine)
            _idle_worker.start()
    return _engine


QQ_CONFIG = BASE / "qqbot" / "config.json"


def setup_status() -> dict:
    """给网页判断「要不要显示初始化向导」。密钥只回「有没有」，不回内容。"""
    cfg = Config(BASE / "config.json")
    qq = {}
    if QQ_CONFIG.exists():
        try:
            qq = json.loads(QQ_CONFIG.read_text(encoding="utf-8-sig"))
        except Exception:
            qq = {}
    return {
        "needed": not bool(cfg.api_key_value() or cfg.data.get("api_key")),
        "has_key": bool(cfg.api_key_value()),
        "model": cfg.data.get("model", ""),
        "base_url": cfg.data.get("base_url", ""),
        # 多模型：列表 + 当前优先的那个。密钥只回「有没有」。
        "models": [{
            "id": str(m.get("id") or ""),
            "label": str(m.get("label") or m.get("id") or ""),
            "model": str(m.get("model") or ""),
            "base_url": str(m.get("base_url") or ""),
            "has_key": bool(str(m.get("api_key") or "").strip()
                            or cfg.api_key_value()),
            "enabled": m.get("enabled") is not False,
        } for m in (cfg.data.get("models") or []) if isinstance(m, dict)],
        "model_prefer": str(cfg.data.get("model_prefer") or ""),
        "qq": {
            "appid": str(qq.get("appid") or ""),
            "has_secret": bool(str(qq.get("secret") or "").strip()),
            "bot_token": str(qq.get("bot_token") or ""),
        },
        "omni": omni.status(cfg.data),
        "draw": draw.status(cfg.data),
        "tts": tts.status(cfg.data),
    }


def save_setup(d: dict) -> dict:
    """把网页填的东西写进 config.json 和 qqbot/config.json。

    只覆盖传进来的字段 —— 空字符串表示「清空这一项」，
    没传的字段保持不动，免得保存一次就把别的配置抹了。
    """
    cfg_path = BASE / "config.json"
    cfg = Config(cfg_path)

    key = str(d.get("api_key") or "").strip()
    if key:
        cfg.data["api_key"] = key
    elif d.get("clear_api_key"):
        cfg.data["api_key"] = ""

    for field in ("model", "base_url"):
        if field in d and str(d[field]).strip():
            cfg.data[field] = str(d[field]).strip()

    # 优先用哪个模型（下拉框）—— 没返回会自动换列表里的下一个
    if "model_prefer" in d:
        cfg.data["model_prefer"] = str(d["model_prefer"] or "").strip()

    omni_key = str(d.get("omni_api_key") or "").strip()
    if omni_key:
        cfg.data["omni_api_key"] = omni_key
        cfg.data["omni_enabled"] = True      # 填了 key 就等于打开，不用另设开关
    elif d.get("clear_omni_key"):
        cfg.data["omni_api_key"] = ""
    if "omni_model" in d and str(d["omni_model"]).strip():
        cfg.data["omni_model"] = str(d["omni_model"]).strip()
    if "omni_enabled" in d:
        cfg.data["omni_enabled"] = bool(d["omni_enabled"])

    # 画画：同样是「填了 key 就等于打开」
    draw_key = str(d.get("draw_api_key") or "").strip()
    if draw_key:
        cfg.data["draw_api_key"] = draw_key
        cfg.data["draw_enabled"] = True
    elif d.get("clear_draw_key"):
        cfg.data["draw_api_key"] = ""
        cfg.data["draw_enabled"] = False
    if "draw_enabled" in d:
        cfg.data["draw_enabled"] = bool(d["draw_enabled"])
    if "draw_model" in d and str(d["draw_model"]).strip():
        cfg.data["draw_model"] = str(d["draw_model"]).strip()

    # 语音：填了音色 ID 就等于打开云端 TTS（本地 Qwen3 还是走 config.json）
    ws = str(d.get("call_workspace_id") or "").strip()
    if ws:
        cfg.data["call_workspace_id"] = ws
    voice = str(d.get("tts_voice") or "").strip()
    if voice:
        cfg.data["tts_voice"] = voice
        cfg.data["tts_provider"] = "dashscope"
        cfg.data["tts_enabled"] = True
    if "tts_enabled" in d:
        cfg.data["tts_enabled"] = bool(d["tts_enabled"])

    cfg.save()

    qq: dict = {}
    if QQ_CONFIG.exists():
        try:
            qq = json.loads(QQ_CONFIG.read_text(encoding="utf-8-sig"))
        except Exception:
            qq = {}
    changed = False
    for field in ("appid", "secret", "bot_token"):
        if field in d:
            val = str(d[field] or "").strip()
            if qq.get(field) != val:
                qq[field] = val
                changed = True
    if changed or not QQ_CONFIG.exists():
        qq.setdefault("api_base", "https://api.bot.qq.com")
        qq.setdefault("forward_url", f"http://127.0.0.1:{PORT}/api/bot/chat")
        qq.setdefault("intents", 33554432)
        QQ_CONFIG.parent.mkdir(parents=True, exist_ok=True)
        QQ_CONFIG.write_text(json.dumps(qq, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")

    # 让新 key 立刻生效：清掉旧引擎，下次调用重建
    global _engine
    _engine = None
    return setup_status()


def test_key(d: dict) -> dict:
    """拿填进去的 key 真调一次，确认能不能用。"""
    key = str(d.get("api_key") or "").strip()
    cfg = Config(BASE / "config.json")
    key = key or cfg.api_key_value()
    if not key:
        return {"ok": False, "error": "没填 key"}
    base = str(d.get("base_url") or cfg.data.get("base_url") or
               "https://api.deepseek.com").strip()
    model = str(d.get("model") or cfg.data.get("model") or "deepseek-chat").strip()
    try:
        client = DeepSeekClient(key, base, model, timeout=30)
        reply = client.chat([{"role": "user", "content": "回一个字：好"}],
                            temperature=0, max_tokens=8)
        return {"ok": True, "reply": (reply or "").strip()[:20]}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


def new_session(uid: str, role: str) -> str:
    sid = secrets.token_urlsafe(24)
    _sessions[sid] = {"uid": str(uid), "role": role,
                      "exp": time.time() + SESSION_TTL}
    return sid


def session_of(cookie_header: str | None) -> dict | None:
    if not cookie_header:
        return None
    for part in cookie_header.split(";"):
        k, _, v = part.strip().partition("=")
        if k == "sid" and v in _sessions:
            s = _sessions[v]
            if s["exp"] < time.time():
                _sessions.pop(v, None)
                return None
            s["exp"] = time.time() + SESSION_TTL     # 滑动续期
            return {"sid": v, **s}
    return None


# ---------------------------------------------------------------- 路由

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # ------------------------------------------------------------ 工具

    def _send(self, code: int, body: bytes, ctype: str, headers: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200, headers: dict | None = None) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", headers)

    MAX_JSON_BODY = 64 * 1024 * 1024      # JSON 请求体上限，超了直接拒

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        if n > self.MAX_JSON_BODY:
            self._json({"error": "请求体太大"}, 413)
            raise ConnectionAbortedError("body too large")
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _me(self) -> dict | None:
        return session_of(self.headers.get("Cookie"))

    def _require(self, admin: bool = False) -> dict | None:
        me = self._me()
        if not me:
            self._json({"error": "未登录"}, 401)
            return None
        if admin and me.get("role") != "admin":
            self._json({"error": "需要管理员权限"}, 403)
            return None
        return me

    # ------------------------------------------------------------ GET

    def handle_error(self, request, client_address) -> None:
        """客户端提前断开是常态，别把 traceback 刷到控制台。

        浏览器预连接、页面刷新、关标签页、电话挂断，都会让 base handler 在
        读下一个请求时撞上 ConnectionAborted/Reset。这不是故障。
        """
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError,
                            BrokenPipeError)):
            return
        super().handle_error(request, client_address)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                self._send(200, (WEB / "index.html").read_bytes(),
                           "text/html; charset=utf-8")
                return

            # ---- 打电话页面（call/ 包提供，跟主界面共用这个端口）
            if path == "/call":
                page = WEB / "call.html"
                if not page.is_file():
                    self._send(404, b"call.html missing",
                               "text/plain; charset=utf-8")
                    return
                self._send(200, page.read_bytes(), "text/html; charset=utf-8")
                return

            if path == "/api/call":
                if self.headers.get("Upgrade", "").lower() != "websocket":
                    self._json({"error": "需要 WebSocket"}, 400)
                    return
                try:
                    from call.wsbridge import serve_call
                    me = self._me()
                    if not me:
                        self._json({"error": "未登录"}, 401)
                        return
                    eng = get_engine()
                    acct = accounts.find(accounts.load(), me["uid"]) or {}
                    profile = self._profile_for(
                        acct or {"uid": me["uid"], "role": me["role"]})
                except Exception as e:              # noqa: BLE001
                    self._json({"error": f"call 准备失败：{e}"}, 500)
                    return
                serve_call(self, engine=eng, uid=me["uid"], profile=profile,
                           caller_name=str(acct.get("name") or ""))
                return

            if path.startswith("/media/"):
                # 只把 data/media 下的文件吐出去，别的路径一律拒
                if not self._require():
                    return
                rel = unquote(path[len("/media/"):])
                root = (BASE / "data" / "media").resolve()
                try:
                    f = (root / rel).resolve()
                    f.relative_to(root)
                except (ValueError, OSError):
                    self._send(404, b"not found", "text/plain; charset=utf-8")
                    return
                if not f.is_file():
                    self._send(404, b"not found", "text/plain; charset=utf-8")
                    return
                ext = f.suffix.lower()
                ctype = {".png": "image/png", ".webp": "image/webp",
                         ".gif": "image/gif", ".mp4": "video/mp4",
                         ".webm": "video/webm", ".mp3": "audio/mpeg",
                         ".m4a": "audio/mp4", ".wav": "audio/wav",
                         ".ogg": "audio/ogg", ".opus": "audio/ogg"}.get(
                             ext, "image/jpeg")
                self._send(200, f.read_bytes(), ctype)
                return

            if path.startswith("/voice/"):
                # 她的语音：只吐 data/voice 下的文件
                if not self._require():
                    return
                rel = unquote(path[len("/voice/"):])
                root = (BASE / "data" / "voice").resolve()
                try:
                    f = (root / rel).resolve()
                    f.relative_to(root)
                except (ValueError, OSError):
                    self._send(404, b"not found", "text/plain; charset=utf-8")
                    return
                if not f.is_file():
                    self._send(404, b"not found", "text/plain; charset=utf-8")
                    return
                ctype = {".mp3": "audio/mpeg", ".wav": "audio/wav",
                         ".ogg": "audio/ogg"}.get(f.suffix.lower(),
                                                  "application/octet-stream")
                self._send(200, f.read_bytes(), ctype)
                return

            if path.startswith("/drawings/"):
                # 她自己画的图：单独一块，不跟聊天媒体/表情包混
                if not self._require():
                    return
                rel = unquote(path[len("/drawings/"):])
                root = (BASE / "drawings").resolve()
                try:
                    f = (root / rel).resolve()
                    f.relative_to(root)
                except (ValueError, OSError):
                    self._send(404, b"not found", "text/plain; charset=utf-8")
                    return
                if not f.is_file():
                    self._send(404, b"not found", "text/plain; charset=utf-8")
                    return
                ctype = {".png": "image/png", ".jpg": "image/jpeg",
                         ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(
                             f.suffix.lower(), "image/jpeg")
                self._send(200, f.read_bytes(), ctype)
                return

            if path.startswith("/stickers/"):
                # 她的表情包单独放一块：项目根目录的 stickers/，不跟聊天媒体混
                if not self._require():
                    return
                rel = unquote(path[len("/stickers/"):])
                root = (BASE / "stickers").resolve()
                try:
                    f = (root / rel).resolve()
                    f.relative_to(root)
                except (ValueError, OSError):
                    self._send(404, b"not found", "text/plain; charset=utf-8")
                    return
                if not f.is_file():
                    self._send(404, b"not found", "text/plain; charset=utf-8")
                    return
                ext = f.suffix.lower()
                ctype = {".png": "image/png", ".webp": "image/webp",
                         ".gif": "image/gif", ".jpg": "image/jpeg",
                         ".jpeg": "image/jpeg"}.get(ext, "application/octet-stream")
                self._send(200, f.read_bytes(), ctype)
                return

            if path == "/api/tts/status":
                self._json(tts_launcher.status())
                return

            if path == "/api/setup":
                # 只回「有没有」，不回密钥内容，所以不用登录
                self._json(setup_status())
                return

            if path == "/api/me":
                me = self._me()
                if not me:
                    self._json({"error": "未登录"}, 401)
                    return
                acct = accounts.find(accounts.load(), me["uid"]) or {}
                self._json({"uid": me["uid"], "role": me["role"],
                            "name": acct.get("name", f"uid{me['uid']}"),
                            "relation": acct.get("relation", "")})
                return

            if path == "/api/history":
                me = self._require()
                if not me:
                    return
                self._json({"turns": _history(me["uid"])})
                return

            if path == "/api/stats":
                if not self._require():
                    return
                self._json(get_engine().stats())
                return

            if path == "/api/admin/users":
                if not self._require(admin=True):
                    return
                self._json({"users": accounts.public_list()})
                return

            if path == "/api/admin/bands":
                if not self._require(admin=True):
                    return
                cfg = Config(BASE / "config.json")
                self._json({"bands": cfg.data.get("ctx_bands") or []})
                return

            self._send(404, b"not found", "text/plain; charset=utf-8")
        except (BrokenPipeError, ConnectionResetError):
            pass          # 打电话挂断时很常见，别当错误回 500
        except Exception as e:
            try:
                self._json({"error": str(e)}, 500)
            except Exception:
                pass

    # ------------------------------------------------------------ POST

    def _setup_allowed(self) -> bool:
        """能不能改设置。

        还没配 key 的时候：只允许本机改（不然谁先访问谁就能把你的 key 换掉）。
        配好之后：只有管理员能改。
        """
        if not setup_status()["has_key"]:
            return self.client_address[0] in ("127.0.0.1", "::1")
        me = self._me()
        return bool(me and me.get("role") == "admin")

    def _setup(self) -> None:
        if not self._setup_allowed():
            self._json({"error": "没有权限（配好之后只有管理员能改）"}, 403)
            return
        d = self._body()
        try:
            status = save_setup(d)      # 里面会把 _engine 清掉，下一轮按新配置重建
            self._json({"ok": True, "status": status})
        except Exception as e:
            self._json({"error": f"保存失败：{e}"}, 500)

    def _setup_test(self) -> None:
        if not self._setup_allowed():
            self._json({"error": "没有权限"}, 403)
            return
        self._json(test_key(self._body()))

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            if path == "/api/setup":
                self._setup()
                return
            if path == "/api/setup/test":
                self._setup_test()
                return
            if path == "/api/login":
                self._login()
                return
            if path == "/api/logout":
                me = self._me()
                if me:
                    _sessions.pop(me["sid"], None)
                self._json({"ok": True},
                           headers={"Set-Cookie": "sid=; Path=/; Max-Age=0"})
                return
            if path == "/api/chat":
                self._chat()
                return
            if path == "/api/reset":
                self._reset()
                return

            if path == "/api/admin/users/add":
                self._admin_add()
                return
            if path == "/api/admin/users/passwd":
                self._admin_passwd()
                return
            if path == "/api/admin/users/remove":
                self._admin_remove()
                return
            if path == "/api/admin/users/role":
                self._admin_role()
                return
            if path == "/api/admin/users/relation":
                self._admin_relation()
                return
            if path == "/api/admin/users/openid":
                self._admin_openid()
                return
            if path == "/api/admin/bands":
                self._admin_bands()
                return
            if path == "/api/bot/chat":
                self._bot_chat()
                return
            if path == "/api/bot/interrupted":
                self._bot_interrupted()
                return
            if path == "/api/bot/lookup":
                self._bot_lookup()
                return
            if path == "/api/bot/sent":
                self._bot_sent()
                return
            if path == "/api/bot/recalled":
                self._bot_recalled()
                return
            if path == "/api/bot/partial":
                self._bot_partial()
                return
            if path == "/api/upload":
                self._upload()
                return
            if path == "/api/me/passwd":
                self._self_passwd()
                return

            self._json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                self._json({"error": str(e)}, 500)
            except Exception:
                pass

    # ------------------------------------------------------------ 具体处理

    def _login(self) -> None:
        data = self._body()
        uid = str(data.get("uid") or "").strip().lstrip("u").lstrip("i").lstrip("d")
        pwd = str(data.get("password") or "")
        user = accounts.find(accounts.load(), uid)
        if not user or not accounts.verify(user, pwd):
            time.sleep(0.4)                       # 减速暴力尝试
            self._json({"error": "账号或密码不对"}, 401)
            return

        sid = new_session(uid, user.get("role", "user"))
        self._json({"uid": user["uid"], "role": user["role"],
                    "name": user.get("name", f"uid{uid}")},
                   headers={"Set-Cookie":
                            f"sid={sid}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL}"})

    def _profile_for(self, user: dict) -> dict:
        """拼出这一轮对话要带的个人信息。

        名单**所有人一样**：每个说话的人，她都知道全部账号。
        能不能把某个人的事讲出去，不看名单给不给，看提示词里那三层判断
        （见 系统提示词/对话本体/提示_规则.md）——给全名单不等于见人就说。

        资料从 accounts.json 取（和重启后补打分的是同一份）；
        session 里的名字可能刚改过，账号里没有名字时才拿它兜底。
        """
        p = accounts.profile(str(user["uid"]))
        if not p.get("name"):
            p["name"] = user.get("name", "")
        if not p.get("relation"):
            p["relation"] = user.get("relation", "")
        return p

    def _bot_auth(self) -> bool:
        """本机来的放行；外部必须带对 bot_token。"""
        eng = get_engine()
        token = str(eng.cfg.data.get("bot_token") or "")
        local = self.client_address[0] in ("127.0.0.1", "::1", "localhost")
        if local:
            return True
        if not token:
            self._json({"error": "没设置 bot_token，外部不能调这个接口"}, 403)
            return False
        if self.headers.get("X-Bot-Token") != token:
            self._json({"error": "token 不对"}, 401)
            return False
        return True

    def _bot_chat(self) -> None:
        touch_activity()          # QQ 上有人说话
        """给 QQ 官方机器人用的接口。

        识别人靠 openid（单聊事件里的 author.user_openid），不是 QQ 号。
        也接受 union_openid。返回整段回复和本地 turn id，不流式。
        """
        d = self._body()
        openid = str(d.get("openid") or d.get("union_openid") or "").strip()
        # 原样保留 QQ 表情标签（<faceType=...>）—— 落盘存原始数据，
        # 转成 [表情：名字] 是读的时候才做的（见 store.turns / engine._build_messages）。
        text = str(d.get("text") or "").strip()
        has_img = bool(d.get("images"))
        has_vid = bool(d.get("video_path"))
        has_aud = bool(d.get("audio_path"))
        if not openid:
            return self._json({"error": "需要 openid"}, 400)
        # 视频/语音也要算「有内容」—— QQ 发这些时没有文字，
        # 只看 text/images 会把整条消息打回 400。
        if not text and not has_img and not has_vid and not has_aud:
            return self._json({"error": "需要 text、图片、视频或语音"}, 400)

        user = accounts.find_by_openid(openid)
        if not user:
            return self._json({"error": f"openid {openid} 还没绑定账号",
                               "openid": openid}, 404)
        if not self._bot_auth():
            return

        eng = get_engine()
        qq = d.get("qq") if isinstance(d.get("qq"), dict) else {}
        uid_s = str(user["uid"])
        # 有人来了：如果她正在自己待着，取消这一轮空闲，并记一笔。
        if _idle_worker is not None and _idle_worker.interrupt(uid_s):
            eng.note_idle_interrupted(uid_s)
        incoming_media = bool(
            has_img or has_vid or has_aud
            or any(tag in text for tag in ("[表情", "[图片", "[大表情"))
        )
        # 图片还在下载/延迟里时，紧跟的文字并进图片这一轮，不要取消图片。
        if not has_img and not has_vid:
            merged = try_merge_bot_text(uid_s, text)
            if merged is not None:
                self._json({"uid": uid_s, "name": user.get("name", ""),
                            "reply": "", "turn_id": "",
                            "merged": True,
                            "owner_msg_id": merged.owner_msg_id})
                return
        gen = begin_bot_generation(uid_s, media=incoming_media, qq=qq)
        _turn_lock.acquire()
        try:
            # 这一轮已经被同一个人的新消息顶掉：不再生成回复，
            # 但图片/视频仍然下载、落库、写描述，留下完整的一条「没来得及回」。
            if gen.cancel.is_set():
                # 这一轮不再回复，但图片/视频仍然下载、落盘、写描述，
                # 这样 chatlog 里留下的是完整的一条「没来得及回」。
                cancel_urls, cancel_metas = self._images(d, uid_s)
                cancel_vurls, cancel_vmetas = self._videos(d, uid_s)
                cancel_aurls, cancel_ametas = self._audios(d, uid_s)
                cancel_urls += cancel_vurls + cancel_aurls
                cancel_metas += cancel_vmetas + cancel_ametas
                cancel_media: list[dict] = eng.describe_media(cancel_metas)
                if not cancel_media and cancel_urls:
                    cancel_media = [{"type": "image", "desc": "（没看清）"}
                                    for _ in cancel_urls]
                fallback = text or ("（图片）" if has_img else
                                    "（视频）" if has_vid else
                                    "（语音）" if has_aud else "（一条消息）")
                stored = eng.stored_user_text(text, cancel_media) or fallback
                eng.store.add_interrupted(uid_s, stored, qq=qq,
                                          media=cancel_media or None, model_text=stored)
                self._json({"uid": uid_s, "name": user.get("name", ""),
                            "reply": "", "turn_id": "",
                            "interrupted": True})
                return
            profile = self._profile_for(user)
            urls, metas = self._images(d, uid_s)
            vurls, vmetas = self._videos(d, uid_s)
            aurls, ametas = self._audios(d, uid_s)
            urls += vurls + aurls
            metas += vmetas + ametas
            # 小表情也渲染成图，但不和真实图片混在一起：
            # 它只是给模型看「表情长什么样」，不进记忆、不触发看图提示。
            faces = self._faces(text)
            record_text = text or ("（图片）" if has_img else
                                   "（视频）" if has_vid else
                                   "（语音）" if has_aud else
                                   "（表情）" if faces else "（一条消息）")
            # 转写（Omni/图片）已经做完了，这时才看取消：
            # 旧轮不再生成，但把媒体描述完整写进 interrupted，下一轮历史看得到。
            if gen.cancel.is_set():
                cancel_media: list[dict] = eng.describe_media(metas)
                if not cancel_media and urls:
                    cancel_media = [{"type": "image", "desc": "（没看清）"}
                                    for _ in urls]
                stored = eng.stored_user_text(text, cancel_media) or record_text
                eng.store.add_interrupted(uid_s, stored, qq=qq,
                                          media=cancel_media or None, model_text=stored)
                self._json({"uid": uid_s, "name": user.get("name", ""),
                            "reply": "", "turn_id": "",
                            "interrupted": True})
                return
            # 下载媒体期间跟上的文字并进来：图片和「想买」算同一轮。
            gen.mark_started()
            extra = gen.take_texts()
            if extra:
                add = "\n".join(x for x in extra if x.strip()).strip()
                if add:
                    text = f"{text}\n{add}".strip() if text.strip() else add
                    record_text = text

            parts: list[str] = []
            marks: list[dict] = []
            voice: dict | None = None
            drawing: dict | None = None
            stream = eng.chat_stream(text, uid=uid_s, profile=profile,
                                     images=urls, image_meta=metas,
                                     faces=faces, qq=qq, cancel=gen.cancel,
                                     media_key=str(id(gen)))
            try:
                for chunk in stream:
                    if gen.cancel.is_set():
                        raise GenerationCancelled()
                    if isinstance(chunk, stickers.StickerEvent):
                        marks.append({"path": chunk.path, "name": chunk.name})
                        continue
                    if isinstance(chunk, tts.VoiceEvent):
                        voice = {"path": chunk.path}
                        continue
                    if isinstance(chunk, draw.DrawEvent):
                        drawing = {"path": chunk.path, "prompt": chunk.prompt}
                        continue
                    parts.append(chunk)
                if gen.cancel.is_set():
                    raise GenerationCancelled()
            except GenerationCancelled:
                try:
                    stream.close()
                except Exception:
                    pass
                cancel_media = eng.take_cancel_media(str(id(gen)))
                stored = eng.stored_user_text(text, cancel_media) or record_text
                eng.store.add_interrupted(uid_s, stored, qq=qq,
                                          media=cancel_media or None, model_text=stored)
                self._json({"uid": uid_s, "name": user.get("name", ""),
                            "reply": "", "turn_id": "",
                            "interrupted": True})
                return
            reply = "".join(parts)
            # 她可能照抄历史里的「（语音）」标注：发出去之前去掉
            for tail in ("（语音）", "(语音)"):
                if reply.rstrip().endswith(tail):
                    reply = reply.rstrip()[:-len(tail)].rstrip()
            eng.take_cancel_media(str(id(gen)))
            turn_id = eng.take_last_turn(uid_s)
            self._json({"uid": uid_s, "name": user.get("name", ""),
                        "reply": reply, "turn_id": turn_id,
                        # 她这一轮要发的表情包：qqbot 拿这些路径去传图
                        "stickers": marks,
                        # 这一轮是语音：qqbot 转成 SILK 再发
                        "voice": voice,
                        # 这一轮画了张图：qqbot 当图片发
                        "draw": drawing})
        finally:
            _turn_lock.release()
            end_bot_generation(gen)

    def _bot_interrupted(self) -> None:
        """qqbot 在还没转发前就被下一条消息顶掉时，直接补一条未回复记录。"""
        d = self._body()
        openid = str(d.get("openid") or "").strip()
        text = str(d.get("text") or "").strip()
        if not openid or not text:
            return self._json({"error": "需要 openid 和 text"}, 400)
        if not self._bot_auth():
            return
        user = accounts.find_by_openid(openid)
        if not user:
            return self._json({"error": f"openid {openid} 还没绑定账号"}, 404)
        qq = d.get("qq") if isinstance(d.get("qq"), dict) else {}
        get_engine().store.add_interrupted(str(user["uid"]), text, qq=qq)
        self._json({"ok": True})

    def _bot_lookup(self) -> None:
        """按 QQ 的 ref_idx 在本地 chatlog 里找被引用的消息。"""
        d = self._body()
        ref = str(d.get("ref_idx") or "").strip()
        openid = str(d.get("openid") or "").strip()
        if not ref:
            return self._json({"text": "", "who": ""})
        if not self._bot_auth():
            return
        user = accounts.find_by_openid(openid) if openid else None
        hit = get_engine().store.find_quote(
            ref, str(user["uid"]) if user else None)
        text = " ".join(str((hit or {}).get("text") or "").split())
        if not text:
            return self._json({"text": "", "who": ""})
        if len(text) > 240:
            text = text[:239] + "…"
        try:
            when = datetime.fromisoformat(
                str((hit or {}).get("ts") or "")).strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError):
            when = ""
        uid = str((hit or {}).get("uid") or "")
        role = str((hit or {}).get("role") or "")
        if role == "assistant" or uid == "char":
            who = "你之前说的"
        elif user and uid == str(user.get("uid")):
            who = "自己之前说的"
        else:
            name = str(accounts.profile(uid).get("name") or "") if uid else ""
            who = f"「{name}」之前说的" if name else "之前的一条消息"
        self._json({"text": text, "who": who, "ts": when})

    def _bot_sent(self) -> None:
        """qqbot 发完消息后，把 QQ 返回的 id / ref_idx 补进本地 chatlog。"""
        d = self._body()
        if not self._bot_auth():
            return
        turn_id = str(d.get("turn_id") or "").strip()
        items = d.get("items")
        if not turn_id or not isinstance(items, list):
            return self._json({"error": "需要 turn_id 和 items"}, 400)
        get_engine().store.add_qq_sent(turn_id, items[:10])
        self._json({"ok": True})

    def _bot_recalled(self) -> None:
        """她说完之后被新消息顶掉、把已发的段撤回了 —— 在记忆里标一笔。

        不标的话，她下一轮以为自己那句话还在，对方却从没看到过。
        """
        d = self._body()
        if not self._bot_auth():
            return
        turn_id = str(d.get("turn_id") or "").strip()
        if not turn_id:
            return self._json({"error": "需要 turn_id"}, 400)
        get_engine().store.mark_recalled(turn_id)
        self._json({"ok": True})

    def _bot_partial(self) -> None:
        """她本来要说三段，只来得及发出去一段就被打断了。

        记忆里只留真正发出去的那些字，后面加一句「没说完」。
        不然下一轮她以为自己三句都说了。
        """
        d = self._body()
        if not self._bot_auth():
            return
        turn_id = str(d.get("turn_id") or "").strip()
        if not turn_id:
            return self._json({"error": "需要 turn_id"}, 400)
        try:
            sent = int(d.get("sent") or 0)
            total = int(d.get("total") or 0)
        except (TypeError, ValueError):
            sent, total = 0, 0
        get_engine().store.mark_partial(
            turn_id, str(d.get("sent_text") or ""), sent, total)
        self._json({"ok": True})

    def _faces(self, text: str) -> list[str]:
        """QQ 系统小表情 → data URL。

        文字里已经有 `[表情：微笑]` 这种名字，图是补上「表情长什么样」——
        有些表情光看名字会有歧义。拿不到就跳过，不阻塞对话。
        一条消息最多补两张，免得一口气塞进去七八张图。
        """
        out: list[str] = []
        for fid in face_ids(text)[:2]:
            try:
                item = media.qq_face(fid, BASE)
            except Exception as e:
                print(f"[media] 表情 {fid} 取不到：{e}", flush=True)
                continue
            if item:
                out.append(item["data_url"])
        return out

    def _images(self, d: dict, tag: str) -> tuple[list[str], list[dict]]:
        """收下客户端传来的图片：压缩 → 落盘 → 返回 (data_url, 元数据)。

        压不压只看字节数（media.prepare 说了算）。动画 GIF 另走一条：
        抽几帧当图片发给模型，存档里留的还是那张 GIF。
        """
        raw = d.get("images") or []
        if not isinstance(raw, list):
            return [], []
        urls, metas = [], []
        for item in raw[:2]:                    # 一轮最多两张
            try:
                mime, blob = media.split_data_url(str(item))
                frames = media.gif_frames(blob) if mime == "image/gif" else []
                prepared = media.prepare(str(item))
                rel = media.save(BASE, prepared, tag)
            except Exception as e:
                print(f"[media] 图片被跳过：{e}", flush=True)
                continue
            print(f"[media] {media.describe(prepared)} → {rel}", flush=True)
            if frames:
                # 模型看的是帧；存档和网页缩略图用的还是原 GIF
                urls.extend(f["data_url"] for f in frames)
                print(f"[media] 动画 GIF → 抽了 {len(frames)} 帧", flush=True)
            else:
                urls.append(prepared["data_url"])
            metas.append({
                "type": "image",
                "path": rel,
                "w": prepared["w"], "h": prepared["h"],
                "bytes": len(prepared["bytes"]),
                "orig_bytes": prepared["orig_bytes"],
                "orig_w": prepared["orig_w"], "orig_h": prepared["orig_h"],
                "compressed": prepared["compressed"],
                "why": prepared["why"],
            })
        return urls, metas

    def _omni_desc(self, rel: str, kind: str, notify) -> str:
        """让 Qwen3-Omni 写一段转述；失败就返回空，不打断对话。"""
        try:
            cfg = get_engine().cfg.data
        except Exception:
            return ""
        if not omni.enabled(cfg):
            return ""
        if notify:
            notify("正在看视频…" if kind == "video" else "正在听音频…")
        try:
            desc = omni.describe(str((BASE / rel).resolve()), kind, cfg)
        except Exception as e:
            print(f"[omni] {kind} 描述失败：{e}", flush=True)
            return ""
        print(f"[omni] {kind} 转述 {len(desc)} 字 → {rel}", flush=True)
        return desc

    def _videos(self, d: dict, tag: str,
                notify=None) -> tuple[list[str], list[dict]]:
        """收视频：有 Omni 就整段转述，有 ffmpeg 就再抽几帧，两样都给空。

        两种来源：
          · video_path：已经在 data/media/ 里的文件（机器人走这条，1GB 也不吃内存）
          · videos：base64（网页小文件兜底）

        Omni 失败或没配 key 时，只剩抽帧；ffmpeg 也没有时留一条
        「看不清内容」的记录，不阻塞对话。
        """
        frames: list[str] = []
        metas: list[dict] = []

        rels = [str(x) for x in (d.get("video_path") or [])][:1]
        media_root = (BASE / "data" / "media").resolve()
        for rel in rels:
            p = (BASE / rel).resolve()
            # rel 是客户端给的，必须落在 data/media 里 —— 不然 ../../ 能指到任何文件
            try:
                p.relative_to(media_root)
            except ValueError:
                print(f"[media] 拒绝越界路径：{rel}", flush=True)
                metas.append({"type": "video", "path": rel,
                              "error": "路径不对", "frames": []})
                continue
            if not p.is_file():
                print(f"[media] 找不到视频：{rel}", flush=True)
                # 也要留一条记录：不然她完全不知道对方发过视频，
                # 只会当成「对方什么也没说」。
                metas.append({"type": "video", "path": rel,
                              "error": "文件不见了", "frames": []})
                continue

            od = self._omni_desc(rel, "video", notify)
            got = media.video_frames_file(p)
            frame_paths: list[str] = []
            if got.get("ok"):
                for b in got["frames"]:
                    it = media.prepare(media.to_data_url("image/jpeg", b))
                    frame_paths.append(media.save(BASE, it, tag))
                    frames.append(it["data_url"])
                print(f"[media] 视频 {got['dur']:.1f}s {got['w']}×{got['h']} "
                      f"→ {len(frame_paths)} 帧 → {rel}", flush=True)
            else:
                print(f"[media] 视频抽帧失败：{got.get('error')}", flush=True)

            meta = {"type": "video", "path": rel,
                    "dur": round(float(got.get("dur", 0) or 0), 1),
                    "w": int(got.get("w", 0) or 0),
                    "h": int(got.get("h", 0) or 0),
                    "bytes": p.stat().st_size, "frames": frame_paths}
            if od:
                meta["omni"] = od
            elif not frame_paths:
                meta["error"] = got.get("error") or "没有画面"
            metas.append(meta)

        raw = d.get("videos") or []
        if isinstance(raw, list):
            for item in raw[:1]:                # base64 兜底，只支持小文件
                got = media.prepare_video(str(item))
                if got.get("raw"):
                    ext = {"video/quicktime": "mov", "video/webm": "webm"}.get(
                        got.get("mime", ""), "mp4")
                    rel = media.save_raw(BASE, got["raw"], ext, tag)
                else:
                    rel = ""
                od = self._omni_desc(rel, "video", notify) if rel else ""
                fp: list[str] = []
                if got.get("ok"):
                    for b in got["frame_bytes"]:
                        it = media.prepare(media.to_data_url("image/jpeg", b))
                        fp.append(media.save(BASE, it, tag))
                        frames.append(it["data_url"])
                else:
                    print(f"[media] 视频抽帧失败：{got.get('error')}", flush=True)
                meta = {"type": "video", "path": rel,
                        "dur": round(float(got.get("dur", 0) or 0), 1),
                        "w": int(got.get("w", 0) or 0),
                        "h": int(got.get("h", 0) or 0),
                        "bytes": len(got.get("raw") or b""), "frames": fp}
                if od:
                    meta["omni"] = od
                elif not fp:
                    meta["error"] = got.get("error") or "没有画面"
                metas.append(meta)
        return frames, metas

    def _audios(self, d: dict, tag: str,
                notify=None) -> tuple[list[str], list[dict]]:
        """收语音/音频：有 Qwen3-Omni 就转述，没有就只留一条记录。"""
        metas: list[dict] = []
        rels = [str(x) for x in (d.get("audio_path") or [])][:1]
        media_root = (BASE / "data" / "media").resolve()
        for rel in rels:
            p = (BASE / rel).resolve()
            try:
                p.relative_to(media_root)
            except ValueError:
                print(f"[media] 拒绝越界音频路径：{rel}", flush=True)
                continue
            if not p.is_file():
                print(f"[media] 找不到音频：{rel}", flush=True)
                metas.append({"type": "audio", "path": rel,
                              "error": "文件不见了"})
                continue
            od = self._omni_desc(rel, "audio", notify)
            metas.append({"type": "audio", "path": rel,
                          "bytes": p.stat().st_size, "omni": od})
        return [], metas

    def _upload(self) -> None:
        """流式收一个视频/大文件，边收边写盘 —— 不经过 base64，不吃内存。

        谁可以调：已登录用户，或者带对 bot_token 的机器人，或者本机。
        """
        eng = get_engine()
        token = str(eng.cfg.data.get("bot_token") or "")
        ok = bool(self._me()) or self.client_address[0] in ("127.0.0.1", "::1")
        if not ok and token and self.headers.get("X-Bot-Token") == token:
            ok = True
        if not ok:
            return self._json({"error": "没有权限"}, 401)

        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return self._json({"error": "空文件"}, 400)
        if n > media.MAX_VIDEO:
            return self._json({"error": f"文件太大（上限 "
                               f"{media.MAX_VIDEO // 1024 // 1024}MB）"}, 413)

        name = str(self.headers.get("X-Filename") or "video.mp4")
        ext = "".join(c for c in name.rsplit(".", 1)[-1].lower() if c.isalnum())[:5] or "mp4"
        dest, rel = media.new_path(BASE, ext)

        left = n
        try:
            with dest.open("wb") as f:
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
        except Exception as e:
            dest.unlink(missing_ok=True)
            return self._json({"error": f"写入失败：{e}"}, 500)

        print(f"[media] 收到上传 {name} {(n - left) // 1024}KB → {rel}", flush=True)
        self._json({"path": rel, "bytes": n - left})

    def _chat(self) -> None:
        me = self._require()
        if not me:
            return
        d = self._body()
        text = (d.get("text") or "").strip()
        if (not text and not d.get("images")
                and not d.get("video_path") and not d.get("audio_path")):
            self._json({"error": "empty"}, 400)
            return

        touch_activity()          # 有人说话了：空闲计时重新开始
        tok = begin_chat_turn(me["uid"])
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        def status(s: str) -> None:
            try:
                self._sse({"status": s})
            except Exception:
                pass

        if _idle_worker is not None:
            _idle_worker.interrupt(me["uid"])

        if not _turn_lock.acquire(blocking=False):
            status("前面还有一轮，排队中…")
            _turn_lock.acquire()
        try:
            eng = get_engine()
            acct = accounts.find(accounts.load(), me["uid"]) or {}
            profile = self._profile_for(acct or {"uid": me["uid"], "role": me["role"]})

            urls, metas = self._images(d, me["uid"])
            vurls, vmetas = self._videos(d, me["uid"], notify=status)
            aurls, ametas = self._audios(d, me["uid"], notify=status)
            urls += vurls + aurls
            metas += vmetas + ametas
            if not text and not urls and not metas:
                self._sse({"error": "empty"})
                return

            # 转写已经做完，这时才看「有没有被同一个人更新的消息顶掉」：
            # 不生成回复，但把媒体描述完整写进 interrupted，下一轮看得到。
            if tok.is_set():
                cancel_media = eng.describe_media(metas)
                if not cancel_media and urls:
                    cancel_media = [{"type": "image", "desc": "（没看清）"}
                                    for _ in urls]
                stored = (eng.stored_user_text(text, cancel_media)
                          or text or "（一条消息）")
                eng.store.add_interrupted(me["uid"], stored,
                                          media=cancel_media or None,
                                          model_text=stored)
                self._sse({"interrupted": True})
                return

            with lock_for(me["uid"]):              # 只锁自己这一条对话
                for chunk in eng.chat_stream(
                        text, uid=me["uid"], profile=profile,
                        on_tool=lambda q: self._sse({"tool": q}),
                        images=urls, image_meta=metas, cancel=tok):
                    # 她发了个表情包：不是文字，单独发一个事件，前端拿去贴图
                    if isinstance(chunk, stickers.StickerEvent):
                        self._sse({"sticker": {"path": chunk.path,
                                               "name": chunk.name}})
                        continue
                    if isinstance(chunk, tts.VoiceEvent):
                        self._sse({"voice": {"path": chunk.path}})
                        continue
                    if isinstance(chunk, draw.DrawEvent):
                        self._sse({"draw": {"path": chunk.path,
                                            "prompt": chunk.prompt}})
                        continue
                    self._sse({"t": chunk})
            self._sse({"done": True})
        except GenerationCancelled:
            cancel_media = eng.take_cancel_media(me["uid"])
            stored = (eng.stored_user_text(text, cancel_media)
                      or text or "（一条消息）")
            eng.store.add_interrupted(me["uid"], stored,
                                      media=cancel_media or None,
                                      model_text=stored)
            try:
                self._sse({"interrupted": True})
            except Exception:
                pass
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                self._sse({"error": str(e)})
            except Exception:
                pass
        finally:
            end_chat_turn(me["uid"], tok)
            _turn_lock.release()

    def _sse(self, obj: dict) -> None:
        self.wfile.write(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n")
                         .encode("utf-8"))
        self.wfile.flush()

    # ------------------------------------------------------------ 账号管理

    @staticmethod
    def _norm_uid(v) -> str:
        s = str(v or "").strip().lower()
        if s.startswith("uid"):
            s = s[3:]
        return s.strip()

    def _users(self) -> list[dict]:
        return accounts.load()["users"]

    def _admin_count(self) -> int:
        return sum(1 for u in self._users() if u.get("role") == "admin")

    def _admin_add(self) -> None:
        if not self._require(admin=True):
            return
        d = self._body()
        uid = self._norm_uid(d.get("uid"))
        name = str(d.get("name") or "").strip() or f"uid{uid}"
        role = str(d.get("role") or "user")
        relation = str(d.get("relation") or "").strip()
        openid = str(d.get("openid") or "").strip()
        union_openid = str(d.get("union_openid") or "").strip()
        pwd = str(d.get("password") or "")

        if not uid:
            return self._json({"error": "uid 不能为空"}, 400)
        if len(pwd) < 4:
            return self._json({"error": "密码至少 4 位"}, 400)
        if role not in accounts.ROLES:
            return self._json({"error": "角色只能是 admin 或 user"}, 400)
        if accounts.find(accounts.load(), uid):
            return self._json({"error": f"uid{uid} 已存在"}, 400)
        if openid and accounts.find_by_openid(openid):
            return self._json({"error": "这个 openid 已经绑给别的账号了"}, 400)

        accounts.add(uid, name, role, pwd, relation, openid, union_openid)
        self._json({"ok": True, "users": accounts.public_list()})

    def _admin_openid(self) -> None:
        if not self._require(admin=True):
            return
        d = self._body()
        uid = self._norm_uid(d.get("uid"))
        openid = str(d.get("openid") or "").strip()
        union_openid = str(d.get("union_openid") or "").strip()
        if not accounts.find(accounts.load(), uid):
            return self._json({"error": f"没有 uid{uid}"}, 404)
        other = accounts.find_by_openid(openid) if openid else None
        if other and str(other["uid"]) != str(uid):
            return self._json({"error": f"这个 openid 已经绑给 uid{other['uid']}"}, 400)
        accounts.set_openid(uid, openid, union_openid)
        self._json({"ok": True, "users": accounts.public_list()})

    def _admin_relation(self) -> None:
        if not self._require(admin=True):
            return
        d = self._body()
        uid = self._norm_uid(d.get("uid"))
        if not accounts.find(accounts.load(), uid):
            return self._json({"error": f"没有 uid{uid}"}, 404)
        accounts.set_relation(uid, str(d.get("relation") or ""))
        self._json({"ok": True, "users": accounts.public_list()})

    def _admin_bands(self) -> None:
        """改记忆分桶：每桶的年龄区间（天）和名额。

        只校验形状。区间首尾没接上的地方不拦，但会在返回里提醒 ——
        空出来的那段年龄谁也进不去。
        """
        if not self._require(admin=True):
            return
        raw = self._body().get("bands")
        if not isinstance(raw, list) or not raw:
            return self._json({"error": "bands 需要是非空数组"}, 400)

        out: list[dict] = []
        for item in raw:
            if not isinstance(item, dict):
                return self._json({"error": "每个桶都得是对象"}, 400)
            label = str(item.get("label") or "").strip()
            try:
                lo = int(item.get("from"))
                hi = int(item.get("to"))
                cap = int(item.get("cap") or 0)
            except (TypeError, ValueError):
                return self._json(
                    {"error": f"桶「{label or '?'}」的 from / to / cap 不是数字"}, 400)
            if not label:
                return self._json({"error": "每个桶都要有名字"}, 400)
            if lo < 0 or hi <= lo or cap < 0:
                return self._json(
                    {"error": f"桶「{label}」不对：from ≥ 0、to > from、cap ≥ 0"}, 400)
            out.append({"label": label, "from": lo, "to": hi, "cap": cap})

        out.sort(key=lambda b: b["from"])
        gaps = [f"{a['to']}–{b['from']} 天"
                for a, b in zip(out, out[1:]) if a["to"] != b["from"]]

        cfg = Config(BASE / "config.json")
        cfg.data["ctx_bands"] = out
        cfg.save()

        # 线上那份快照是按旧桶缓存的（一天重建一次），改完必须清掉
        global _engine
        if _engine is not None:
            _engine.cfg.data["ctx_bands"] = out
            _engine.reset_session()

        self._json({"ok": True, "bands": out,
                    "warning": (f"区间没接上：{'、'.join(gaps)}，"
                                f"这几段年龄不会进快照") if gaps else ""})

    def _admin_passwd(self) -> None:
        if not self._require(admin=True):
            return
        d = self._body()
        uid = self._norm_uid(d.get("uid"))
        pwd = str(d.get("password") or "")
        if len(pwd) < 4:
            return self._json({"error": "密码至少 4 位"}, 400)
        if not accounts.set_password(uid, pwd):
            return self._json({"error": f"没有 uid{uid}"}, 404)
        self._json({"ok": True})

    def _admin_remove(self) -> None:
        me = self._require(admin=True)
        if not me:
            return
        uid = self._norm_uid(self._body().get("uid"))
        user = accounts.find(accounts.load(), uid)
        if not user:
            return self._json({"error": f"没有 uid{uid}"}, 404)
        if uid == str(me["uid"]):
            return self._json({"error": "不能删除自己"}, 400)
        if user.get("role") == "admin" and self._admin_count() <= 1:
            return self._json({"error": "至少要留一个管理员"}, 400)

        accounts.remove(uid)
        for sid, s in list(_sessions.items()):      # 踢掉他的会话
            if str(s["uid"]) == uid:
                _sessions.pop(sid, None)
        self._json({"ok": True, "users": accounts.public_list()})

    def _reset(self) -> None:
        """丢掉旧事快照和对话缓存，下次请求重新读文件、重新筛一遍。

        改完提示词、或者把分数重打了一遍之后点这个，不用重启服务。
        开销只是重读一次聊天记录（两万轮约 80 毫秒）。
        """
        if not self._require(admin=True):
            return
        get_engine().reset_session()
        self._json({"ok": True})

    def _admin_role(self) -> None:
        if not self._require(admin=True):
            return
        d = self._body()
        uid = self._norm_uid(d.get("uid"))
        role = str(d.get("role") or "")
        user = accounts.find(accounts.load(), uid)
        if not user:
            return self._json({"error": f"没有 uid{uid}"}, 404)
        if role not in accounts.ROLES:
            return self._json({"error": "角色只能是 admin 或 user"}, 400)
        if (user.get("role") == "admin" and role == "user"
                and self._admin_count() <= 1):
            return self._json({"error": "至少要留一个管理员"}, 400)

        accounts.set_role(uid, role)
        self._json({"ok": True, "users": accounts.public_list()})

    def _self_passwd(self) -> None:
        me = self._require()
        if not me:
            return
        pwd = str(self._body().get("password") or "")
        if len(pwd) < 4:
            return self._json({"error": "密码至少 4 位"}, 400)
        accounts.set_password(me["uid"], pwd)
        self._json({"ok": True})


def _history(uid: str, limit: int = 40) -> list[dict]:
    """只返回这个 uid 自己的对话。

    记忆检索仍然是全局的 —— 她记得所有人的话，
    但界面上不把别人的聊天记录摊出来。
    """
    try:
        eng = get_engine()
        mine = [t for t in eng.store.turns() if str(t["uid"]) == str(uid)]

        def _shown(t: dict) -> str:
            """网页上显示的那句：只发出去一半的，别把没发出去的也摆出来。"""
            half = t.get("partial")
            if half:
                said = str((half or {}).get("sent_text") or "").strip()
                return (said + "（后面的话还没说完就被打断了）").strip() if said \
                    else "（这句话还没发出去）"
            if t.get("recalled"):
                return (str(t.get("reply") or "").strip()
                        + "（这句发出去之后又撤回了）").strip()
            return t["reply"]

        return [{"ts": t["ts"], "uid": t["uid"], "user": t["user"],
                 "reply": _shown(t),
                 "media": [{"type": m.get("type"), "path": m.get("path")}
                           for m in (t.get("media") or []) if m.get("path")],
                 "reply_media": [{"type": m.get("type"), "path": m.get("path")}
                                 for m in (t.get("reply_media") or [])
                                 if m.get("path")],
                 "voice": t.get("voice"),
                 "draw": t.get("draw")}
                for t in mine[-limit:]]
    except Exception:
        return []


def _boot_log(line: str) -> None:
    """把「服务起来 / 停了」写进 data/server.log。

    为什么要它：服务端一停，浏览器的 WebSocket 会报「连接断开了」，
    但分不清是 Ctrl+C、崩了、还是被系统回收。有这条日志就能对上时间。
    """
    try:
        d = BASE / "data"
        d.mkdir(parents=True, exist_ok=True)
        from datetime import datetime
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        with (d / "server.log").open("a", encoding="utf-8", newline="\n") as f:
            f.write(f"{stamp}  {line}\n")
    except Exception:
        pass


class _QuietServer(ThreadingHTTPServer):
    """连接被客户端提前关掉时不要打印 traceback。

    Handler.handle_error 只能拦住 handler 内部的异常；读请求行时撞上的
    ConnectionReset 会冒到 socketserver 的 process_request_thread，
    走的是 **server** 的 handle_error —— 所以这里也要兜一层。
    """

    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError,
                            BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    port = PORT
    host = "127.0.0.1"
    for a in sys.argv[1:]:
        if a.isdigit():
            port = int(a)
        elif a.startswith("--host="):
            host = a.split("=", 1)[1].strip() or host
    # 命令行没给就看配置：云端要对外时设 "bind_host": "0.0.0.0"
    if host == "127.0.0.1":
        try:
            host = str(Config(BASE / "config.json").data.get("bind_host") or host)
        except Exception:                                # noqa: BLE001
            pass

    pwd = accounts.seed_if_empty("00", "管理员")
    if pwd:
        print("=" * 52)
        print("  首次启动，已创建管理员账号")
        print("    uid      00")
        print(f"    密码     {pwd}")
        print("  这个密码只显示这一次，请立刻记下。")
        print("  改密码：python accounts.py passwd --uid 00")
        print("=" * 52)

    # 启动时就初始化引擎和空闲计时器；没有 key 也不要拦着网页启动。
    try:
        get_engine()
    except Exception:
        pass

    # 本地 GPT-SoVITS：在后台拉起来，网页不用等它
    try:
        _cfg0 = Config(BASE / "config.json")
        if _cfg0.data.get("tts_enabled"):
            tts_launcher.start_async(_cfg0.data, BASE)
    except Exception as e:
        print(f"[tts] 启动失败：{e}", flush=True)

    srv = _QuietServer((host, port), Handler)
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}"
    print(f"空 · Kong   {url}")
    print("Ctrl+C 停止")
    _boot_log(f"启动 pid={os.getpid()} port={port}")

    if "--no-browser" not in sys.argv:
        import webbrowser
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
        _boot_log("正常停止（Ctrl+C）")
    finally:
        srv.server_close()
        try:
            tts_launcher.stop()
        except Exception:
            pass
        if _engine:
            _engine.close()
        _boot_log("进程退出（可能是被系统回收，不是 Ctrl+C）")


if __name__ == "__main__":
    main()
