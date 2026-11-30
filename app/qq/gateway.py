"""QQ 官方机器人 v2：WebSocket 长连接 + 被动/主动消息发送。

- intents = 1 << 25（GROUP_AND_C2C_EVENT）
- 被动回复：msg_id + 递增 msg_seq（同 msg_id 最多 4 次）
- 主动消息：无 msg_id、msg_seq=1
- 360 秒内未回复 → 由流水线标记失败，绝不自动转主动
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx
import websockets

log = logging.getLogger("qq")

API_BASE = "https://api.sgroup.qq.com"
TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
WS_URL = "wss://api.sgroup.qq.com/websocket"
WS_URL_SANDBOX = "wss://sandbox.api.sgroup.qq.com/websocket"
INTENTS = 1 << 25


@dataclass
class SendResult:
    ok: bool
    message_id: str | None = None
    ref_idx: str | None = None
    error_code: int | None = None
    error_message: str | None = None


@dataclass
class Inbound:
    event_id: str
    openid: str
    content: str
    msg_id: str | None
    timestamp: str | None = None
    ref_idx: str | None = None
    ref_msg_idx: str | None = None
    message_type: int = 0
    quote: dict | None = None
    attachments: list[dict] = field(default_factory=list)
    # 这个 bot 属于哪个角色（一角色一 bot：消息由谁收到，角色就是谁）
    character_id: str | None = None


# content_type 前缀 → 中文标记
_ATT_LABELS = (("image", "图片"), ("video", "视频"), ("voice", "语音"), ("audio", "语音"))


def attachment_marks(atts: list[dict] | None) -> str:
    """把附件压成「（图片、语音）」这样的标记，引用了纯图消息时至少有个交代。"""
    labels: list[str] = []
    for att in atts or []:
        ct = str((att or {}).get("content_type") or "").lower()
        label = next((zh for prefix, zh in _ATT_LABELS if ct.startswith(prefix)), "文件")
        if label not in labels:
            labels.append(label)
    return f"（{'、'.join(labels)}）" if labels else ""


def _parse_scene_ext(ext) -> tuple[str | None, str | None]:
    """message_scene.ext 是 key=value 字符串列表，官方定义了 msg_idx / ref_msg_idx / auth_token。"""
    msg_idx = ref_msg_idx = None
    for item in ext or []:
        if isinstance(item, dict):
            msg_idx = item.get("msg_idx") or msg_idx
            ref_msg_idx = item.get("ref_msg_idx") or ref_msg_idx
            continue
        if not isinstance(item, str):
            continue
        key, _, value = item.partition("=")
        key, value = key.strip(), value.strip()
        if key == "msg_idx":
            msg_idx = value or msg_idx
        elif key == "ref_msg_idx":
            ref_msg_idx = value or ref_msg_idx
    return msg_idx, ref_msg_idx


def _flatten_elements(elements, depth: int = 0) -> list[dict]:
    """msg_elements 允许嵌套（引用里再套聊天记录），压平两层够用。"""
    out: list[dict] = []
    for el in elements or []:
        if not isinstance(el, dict):
            continue
        out.append(
            {
                "msg_idx": str(el.get("msg_idx") or ""),
                "message_type": int(el.get("message_type") or 0),
                "content": str(el.get("content") or "").strip(),
                "attachments": [a for a in (el.get("attachments") or []) if isinstance(a, dict)],
            }
        )
        if depth < 1 and el.get("msg_elements"):
            out.extend(_flatten_elements(el["msg_elements"], depth + 1))
    return out


class QQAPI:
    def __init__(self, app_id: str, app_secret: str, sandbox: bool = False):
        self.app_id = app_id
        self.app_secret = app_secret
        self.base = API_BASE if not sandbox else "https://sandbox.api.sgroup.qq.com"
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()
        self._client: httpx.AsyncClient | None = None

    async def client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            # QQ 接口要求直连；顺便躲开用户环境里失效的 HTTP(S)_PROXY
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(30, connect=10), follow_redirects=True, trust_env=False
            )
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def token(self) -> str:
        async with self._lock:
            if self._token and time.time() < self._expires_at - 60:
                return self._token
            client = await self.client()
            resp = await client.post(
                TOKEN_URL,
                json={"appId": self.app_id, "clientSecret": self.app_secret},
            )
            data = resp.json() if resp.content else {}
            if resp.status_code != 200 or not data.get("access_token"):
                raise RuntimeError(f"获取 QQ access_token 失败: {resp.status_code} {data}")
            self._token = data["access_token"]
            self._expires_at = time.time() + int(data.get("expires_in", 7200))
            return self._token

    async def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"QQBot {await self.token()}",
            "X-Union-Appid": self.app_id,
            "Content-Type": "application/json",
        }

    async def post(self, path: str, payload: dict) -> tuple[int, dict]:
        client = await self.client()
        resp = await client.post(f"{self.base}{path}", json=payload, headers=await self.headers())
        try:
            data = resp.json() if resp.content else {}
        except json.JSONDecodeError:
            data = {"raw": resp.text[:300]}
        return resp.status_code, data


class QQGateway:
    """真实网关。on_message 负责把 Inbound 交给流水线；on_bind 处理 /绑定。

    一个实例 = 一个 QQ 机器人 = 一个角色。character_id 会跟着入站消息走，
    流水线据此选角色，而不是看联系人的 active_character_id。
    """

    def __init__(
        self,
        api: QQAPI,
        *,
        on_message: Callable[[Inbound], Awaitable[None]],
        on_bind: Callable[[str, str, str | None], Awaitable[str]],
        character_id: str | None = None,
        on_ready: Callable[[str | None], Awaitable[None]] | None = None,
        dedup: set[str] | None = None,
    ):
        self.api = api
        self.on_message = on_message
        self.on_bind = on_bind
        self.character_id = str(character_id) if character_id else None
        self.on_ready = on_ready
        self._dedup: set[str] = dedup or set()
        self._dedup_order: deque[str] = deque(self._dedup, maxlen=5000)
        self._seq = 0
        self._seq_map: dict[str, int] = {}
        self._running = False
        self._task: asyncio.Task | None = None
        self._ws: Any = None
        self._hb_task: asyncio.Task | None = None
        self._session_id: str | None = None
        self._last_seq: int | None = None

    # ---------------- 生命周期 ----------------
    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run(), name="qq-gateway")

    async def stop(self) -> None:
        self._running = False
        if self._hb_task:
            self._hb_task.cancel()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        await self.api.close()

    def _dedup_hit(self, event_id: str) -> bool:
        if event_id in self._dedup:
            return True
        self._dedup.add(event_id)
        self._dedup_order.append(event_id)
        if len(self._dedup) > 5000:
            self._dedup = set(list(self._dedup_order)[-5000:])
        return False

    async def _run(self) -> None:
        backoff = 3
        while self._running:
            try:
                token = await self.api.token()
                url = WS_URL_SANDBOX if self.api.base.startswith("https://sandbox") else WS_URL
                async with websockets.connect(
                    url,
                    max_size=8 * 1024 * 1024,
                    proxy=None,  # websockets 17 默认读 HTTPS_PROXY，会连到失效的本地代理
                ) as ws:
                    self._ws = ws
                    log.info("QQ 网关已连接（角色 %s）", self.character_id or "-")
                    backoff = 3
                    while self._running:
                        raw = await ws.recv()
                        payload = json.loads(raw)
                        await self._handle_payload(payload, ws, token)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("QQ 网关断开: %s: %s，%ss 后重连", type(exc).__name__, exc, backoff)
                await asyncio.sleep(backoff + random.random())
                backoff = min(backoff * 2, 60)

    async def _handle_payload(self, payload: dict, ws, token: str) -> None:
        op = payload.get("op")
        if payload.get("s") is not None:
            self._last_seq = payload["s"]
        if op == 10:
            interval = int(payload.get("d", {}).get("heartbeat_interval", 30000)) / 1000
            self._start_heartbeat(ws, interval)
            identify = {
                "op": 6 if self._session_id else 2,
                "d": (
                    {"token": f"QQBot {token}", "session_id": self._session_id, "seq": self._last_seq}
                    if self._session_id
                    else {
                        "token": f"QQBot {token}",
                        "intents": INTENTS,
                        "shard": [0, 1],
                        "properties": {"$os": "windows", "$browser": "ai-companion", "$device": "ai-companion"},
                    }
                ),
            }
            await ws.send(json.dumps(identify))
        elif op == 0:
            event = payload.get("t")
            data = payload.get("d") or {}
            if event == "READY":
                self._session_id = data.get("session_id")
                log.info("QQ 网关就绪（角色 %s）: %s", self.character_id or "-", data.get("user", {}).get("username"))
                if self.on_ready:
                    try:
                        await self.on_ready(self.character_id)
                    except Exception:
                        log.debug("on_ready 回调失败", exc_info=True)
            elif event == "C2C_MESSAGE_CREATE":
                await self._on_c2c(data)
            elif event == "RESUMED":
                log.info("QQ 网关已恢复会话")
        elif op == 11:
            pass
        elif op == 7:
            log.info("QQ 网关心跳要求重连")
            await ws.close()
        elif op == 9:
            log.warning("QQ 网关 invalid session")
            self._session_id = None
            await ws.close()

    def _start_heartbeat(self, ws, interval: float) -> None:
        if self._hb_task:
            self._hb_task.cancel()

        async def beat():
            while True:
                try:
                    await asyncio.sleep(interval)
                    await ws.send(json.dumps({"op": 1, "d": self._last_seq}))
                except asyncio.CancelledError:
                    return
                except Exception:
                    return

        self._hb_task = asyncio.create_task(beat())

    # ---------------- 入站 ----------------
    async def _on_c2c(self, data: dict) -> None:
        event_id = data.get("id") or ""
        if event_id and self._dedup_hit(event_id):
            return
        author = data.get("author") or {}
        openid = author.get("user_openid") or author.get("id") or ""
        content = (data.get("content") or "").strip()
        if not openid:
            return
        msg_idx, ref_msg_idx = _parse_scene_ext((data.get("message_scene") or {}).get("ext"))
        message_type = int(data.get("message_type") or 0)
        elements = _flatten_elements(data.get("msg_elements"))

        # 官方：message_type=103 是引用消息，被引用的原文直接放在 msg_elements[0] 里
        quote = None
        if message_type == 103 or ref_msg_idx:
            quote = elements[0] if elements else None
            if quote is None and ref_msg_idx:
                quote = {"msg_idx": ref_msg_idx, "message_type": 0, "content": "", "attachments": []}
        if message_type in (101, 102) and not content:
            # 并行消息 / 聊天记录：正文在 msg_elements 里
            content = "\n".join(e["content"] for e in elements if e["content"])
        if message_type or ref_msg_idx:
            log.info(
                "入站消息 type=%s msg_idx=%s ref_msg_idx=%s 引用元素=%d",
                message_type,
                (msg_idx or "")[:24],
                (ref_msg_idx or "")[:24],
                len(elements),
            )
        if content.startswith("/绑定"):
            code = content.replace("/绑定", "", 1).strip()
            reply = await self.on_bind(openid, code, self.character_id)
            if reply:
                await self.send_text(openid, reply, msg_id=data.get("id"), msg_seq=self.next_seq(data.get("id")))
            return
        inbound = Inbound(
            event_id=event_id,
            openid=openid,
            content=content,
            msg_id=data.get("id"),
            timestamp=data.get("timestamp"),
            ref_idx=msg_idx,
            ref_msg_idx=ref_msg_idx,
            message_type=message_type,
            quote=quote,
            attachments=data.get("attachments") or [],
            character_id=self.character_id,
        )
        asyncio.create_task(self.on_message(inbound))

    # ---------------- 出站 ----------------
    def next_seq(self, msg_id: str | None) -> int:
        """同一 msg_id 的递增序号。实例级字典 + 上限，避免类级共享与内存泄漏。"""
        if not msg_id:
            return 1
        self._seq_map[msg_id] = self._seq_map.get(msg_id, 0) + 1
        if len(self._seq_map) > 2048:
            # 只保留最近的一半：msg_seq 只在一个回合的发送窗口内有效
            for key in list(self._seq_map)[:1024]:
                self._seq_map.pop(key, None)
        return self._seq_map[msg_id]

    async def send_text(
        self, openid: str, content: str, *, msg_id: str | None = None, msg_seq: int = 1, message_reference: str | None = None
    ) -> SendResult:
        payload: dict[str, Any] = {"content": content, "msg_type": 0}
        if msg_id:
            payload["msg_id"] = msg_id
            payload["msg_seq"] = msg_seq
        if message_reference:
            payload["message_reference"] = {"message_id": message_reference}
        status, data = await self.api.post(f"/v2/users/{openid}/messages", payload)
        return _result(status, data)

    async def send_typing(self, openid: str, msg_id: str, msg_seq: int, seconds: int = 30) -> SendResult:
        payload = {"msg_type": 6, "input_notify": {"input_type": 1, "input_second": min(60, seconds)}, "msg_id": msg_id, "msg_seq": msg_seq}
        status, data = await self.api.post(f"/v2/users/{openid}/messages", payload)
        return _result(status, data)

    async def send_media(
        self, openid: str, data_bytes: bytes, file_type: int, *, msg_id: str | None = None, msg_seq: int = 1, filename: str = "file"
    ) -> SendResult:
        upload = {
            "file_type": file_type,
            "file_data": base64.b64encode(data_bytes).decode(),
            "srv_send_msg": False,
            "file_name": filename,
        }
        status, data = await self.api.post(f"/v2/users/{openid}/files", upload)
        if status not in (200, 201) or not data.get("file_info"):
            return _result(status, data)
        payload: dict[str, Any] = {"msg_type": 7, "media": {"file_info": data["file_info"]}}
        if msg_id:
            payload["msg_id"] = msg_id
            payload["msg_seq"] = msg_seq
        status, sent = await self.api.post(f"/v2/users/{openid}/messages", payload)
        return _result(status, sent)


def _result(status: int, data: dict) -> SendResult:
    if status in (200, 201) and data.get("id"):
        ext = data.get("ext_info") or {}
        return SendResult(True, data.get("id"), ext.get("ref_idx"))
    code = data.get("code") or data.get("err_code")
    message = data.get("message") or data.get("err_msg") or str(data)[:200]
    return SendResult(False, None, None, int(code) if str(code or "").isdigit() else None, message)


# ---------------- 演示/离线网关 ----------------
class MockSender:
    """本地演示用：不真发 QQ，只记录并广播，方便控制台联调。"""

    def __init__(self, hub=None, character_id: str | None = None):
        self.hub = hub
        self.character_id = str(character_id) if character_id else None
        self.sent: list[dict] = []
        self._seq: dict[str, int] = {}

    async def send_text(self, openid: str, content: str, *, msg_id=None, msg_seq=1, message_reference=None) -> SendResult:
        record = {"kind": "text", "character_id": self.character_id, "openid": openid, "content": content, "msg_id": msg_id, "seq": msg_seq}
        self.sent.append(record)
        if self.hub:
            await self.hub.publish("mock_send", record)
        await asyncio.sleep(0.05)
        return SendResult(True, f"MOCK_{len(self.sent)}", None)

    async def send_typing(self, openid: str, msg_id: str, msg_seq: int, seconds: int = 30) -> SendResult:
        record = {"kind": "typing", "openid": openid, "msg_id": msg_id, "seq": msg_seq}
        self.sent.append(record)
        if self.hub:
            await self.hub.publish("mock_send", record)
        return SendResult(True, None, None)

    async def send_media(self, openid: str, data_bytes: bytes, file_type: int, *, msg_id=None, msg_seq=1, filename="file") -> SendResult:
        record = {"kind": f"media{file_type}", "openid": openid, "bytes": len(data_bytes), "msg_id": msg_id, "seq": msg_seq}
        self.sent.append(record)
        if self.hub:
            await self.hub.publish("mock_send", record)
        return SendResult(True, f"MOCK_MEDIA_{len(self.sent)}", None)

    def next_seq(self, msg_id: str | None) -> int:
        if not msg_id:
            return 1
        self._seq[msg_id] = self._seq.get(msg_id, 0) + 1
        return self._seq[msg_id]
