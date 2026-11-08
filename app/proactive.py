"""proactive.py — 空主动给名单里的人发 QQ 私聊。

只有 accounts.json 里已经绑定了 openid 的人才能作为目标；不接受模型
自己编的 openid。发送用 QQ 官方 OpenAPI 的主动消息，不依赖 qqbot 进程。
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import accounts
from .paths import BASE
from .store import Store


class ProactiveSender:
    def __init__(self, store: Store):
        self.store = store
        self._lock = threading.Lock()
        self._last: dict[str, float] = {}
        self._token = ""
        self._expire_at = 0.0
        self._token_lock = threading.Lock()
        self._log_lock = threading.Lock()
        self.log_file = store.base / "data" / "proactive.jsonl"

    # ------------------------------------------------------------ 配置

    def _config(self) -> dict | None:
        path = BASE / "qqbot" / "config.json"
        try:
            cfg = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            return None
        if not cfg.get("appid") or not cfg.get("secret"):
            return None
        return cfg

    def _access_token(self, cfg: dict) -> str:
        with self._token_lock:
            if self._token and time.time() < self._expire_at - 60:
                return self._token
            base = str(cfg.get("api_base") or "https://api.bot.qq.com").rstrip("/")
            body = json.dumps({"appId": cfg["appid"],
                               "clientSecret": cfg["secret"]}).encode("utf-8")
            req = urllib.request.Request(
                base + "/app/getAppAccessToken", data=body,
                headers={"Content-Type": "application/json"}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                raise RuntimeError(f"QQ 登录失败（HTTP {e.code}）") from e
            except urllib.error.URLError as e:
                raise RuntimeError(f"连不上 QQ：{e.reason}") from e
            token = str(data.get("access_token") or "")
            if not token:
                raise RuntimeError(f"QQ 登录失败：{data.get('message') or data}")
            self._token = token
            self._expire_at = time.time() + float(data.get("expires_in") or 7200)
            return token

    def _log(self, record: dict) -> None:
        try:
            with self._log_lock:
                self.log_file.parent.mkdir(parents=True, exist_ok=True)
                with self.log_file.open("a", encoding="utf-8", newline="\n") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _audit(self, from_uid: str, target: str, text: str, *,
               target_uid: str = "", target_name: str = "",
               ok: bool = False, error: str = "") -> None:
        self._log({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "from_uid": str(from_uid),
            "target": str(target),
            "target_uid": str(target_uid),
            "target_name": str(target_name),
            "text": str(text),
            "ok": bool(ok),
            "error": str(error),
        })

    # ------------------------------------------------------------ 目标

    @staticmethod
    def resolve(target: str, from_uid: str) -> tuple[dict | None, str]:
        """只按 uid 匹配：30、uid30。名字不再做模糊匹配。"""
        target = str(target or "").strip()
        if not target:
            return None, "没说要找谁。"
        raw = target[3:].strip() if target.lower().startswith("uid") else target
        if not raw or not re.fullmatch(r"[0-9A-Za-z_]+", raw):
            return None, "目标要写 uid，比如 30 或 uid30；不要写名字。"
        data = accounts.load()
        for u in data.get("users") or []:
            if str(u.get("uid") or "") != raw:
                continue
            if str(u.get("uid")) == str(from_uid):
                return None, "这个人就是正在和你说话的，不用另外发。"
            if not str(u.get("openid") or "").strip():
                return None, f"uid{raw} 还没绑定 QQ，发不了。"
            return u, ""
        return None, f"名单里没有 uid{raw}。"

    # ------------------------------------------------------------ 发送

    def send(self, from_uid: str, target: str, text: str) -> str:
        text = str(text or "").strip()
        if not text:
            self._audit(from_uid, target, text, error="内容为空")
            return "（没写内容，没发。）"
        if len(text) > 300:
            text = text[:300].rstrip() + "…"

        u, err = self.resolve(target, from_uid)
        if u is None:
            self._audit(from_uid, target, text, error=str(err))
            return f"（没发：{err}）"
        uid = str(u.get("uid") or "")
        name = str(u.get("name") or uid)

        now = time.time()
        with self._lock:
            last = self._last.get(uid, 0.0)
            if now - last < 60:
                self._audit(from_uid, target, text, target_uid=uid,
                            target_name=name, error="60 秒内已发过")
                return f"（刚给{name}发过，别连着发。）"

        cfg = self._config()
        if cfg is None:
            self._audit(from_uid, target, text, target_uid=uid,
                        target_name=name, error="没配置 QQ 机器人")
            return "（没配置 QQ 机器人，主动消息发不了。）"
        base = str(cfg.get("api_base") or "https://api.bot.qq.com").rstrip("/")
        openid = str(u["openid"]).strip()
        body = json.dumps({"content": text, "msg_type": 0},
                          ensure_ascii=False).encode("utf-8")
        try:
            token = self._access_token(cfg)
            req = urllib.request.Request(
                base + "/v2/users/" + urllib.parse.quote(openid, safe="") + "/messages",
                data=body,
                headers={"Content-Type": "application/json",
                         "Authorization": f"QQBot {token}"},
                method="POST")
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")[:300]
            self._audit(from_uid, target, text, target_uid=uid,
                        target_name=name, error=f"HTTP {e.code}: {raw}")
            return f"（没发出去：QQ HTTP {e.code}）"
        except urllib.error.URLError as e:
            self._audit(from_uid, target, text, target_uid=uid,
                        target_name=name, error=f"URLError: {e.reason}")
            return f"（没发出去：{e.reason}）"
        except Exception as e:
            self._audit(from_uid, target, text, target_uid=uid,
                        target_name=name, error=str(e))
            return f"（没发出去：{e}）"
        if data.get("err_code") or data.get("code"):
            self._audit(from_uid, target, text, target_uid=uid,
                        target_name=name, error=str(data))
            return f"（没发出去：{data.get('message') or data}）"

        with self._lock:
            self._last[uid] = now
        try:
            self.store.add_proactive(uid, text, target_name=name)
        except Exception as e:
            self._audit(from_uid, target, text, target_uid=uid,
                        target_name=name, ok=True,
                        error=f"已发送但落盘失败：{e}")
            return f"（已发给{name}，但本地记录失败。）"
        self._audit(from_uid, target, text, target_uid=uid,
                    target_name=name, ok=True)
        return f"（已发给{name}。）"
