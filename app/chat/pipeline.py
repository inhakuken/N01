"""回合流水线：入站 → 上下文 → 模型 → 标签解析 → 预算裁剪 → 发送 → 落盘。"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from datetime import timedelta
from typing import Any

import httpx

from .. import prompts, timeutil
from ..qq import media as media_utils
from ..qq import silk
from ..qq.gateway import Inbound, SendResult, attachment_marks
from . import budget as budget_mod
from . import tags
from .llm_router import LLMError

log = logging.getLogger("pipeline")

BIND_MAX_FAILS = 5
BIND_LOCK_MINUTES = 60
USER_REPLY_FAILED = "failed"



def _new_id(dt=None) -> str:
    dt = dt or timeutil.now()
    return f"msg_{dt.strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:4]}"


class Pipeline:
    def __init__(self, *, store, cfg_getter, hub, llm, context, tts, sender, memory=None, llm_for=None):
        self.store = store
        self._cfg = cfg_getter
        self.hub = hub
        self.llm = llm
        # 角色级模型：不传就所有角色共用同一个 client
        self.llm_for = llm_for or (lambda cid: self.llm)
        self.context = context
        self.tts = tts
        self.sender = sender          # 兜底发送器（离线 / 演示）
        self.senders: dict[str, Any] = {}  # 一角色一 bot：{cid: gateway}
        self._locks: dict[str, asyncio.Lock] = {}
        self._rate: dict[str, list[float]] = {}
        self._buffers: dict[str, list[Inbound]] = {}
        self._flush_tasks: dict[str, asyncio.Task] = {}
        self._epoch: dict[str, int] = {}
        self._active_task: dict[str, asyncio.Task] = {}
        self._active_inbound: dict[str, Inbound] = {}
        self._active_msg: dict[str, tuple[str, str, str]] = {}
        self.memory = memory  # 用来把附件（图/语音）存进记忆库
        # 诊断用：谁在跑、跑到哪一步、从什么时候开始的（卡住时 watchdog 会把阶段打出来）
        self._turn_started: dict[str, float] = {}
        self._phase: dict[str, str] = {}

    # ---------------- 锁与基础 ----------------
    def lock(self, cid: str, user_id: str | None = None) -> asyncio.Lock:
        """回合锁：有 user_id 时按 (角色, 用户) 分锁，不同用户互不阻塞。

        不传 user_id 时退回角色级锁（兼容旧调用/全局任务）。
        """
        key = f"{cid}:{user_id}" if user_id else str(cid)
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    def sender_for(self, cid: str | None):
        """发送器按角色取：每个角色的 bot 有自己的 token / 编号，不能混用。"""
        if cid is not None:
            sender = self.senders.get(str(cid))
            if sender is not None:
                return sender
        return self.sender

    def _rate_ok(self, openid: str) -> bool:
        limit = int(self._cfg().get("limits", {}).get("inbound_per_minute", 20))
        now = time.time()
        hits = [t for t in self._rate.get(openid, []) if now - t < 60]
        if len(hits) >= limit:
            self._rate[openid] = hits
            return False
        hits.append(now)
        self._rate[openid] = hits
        return True

    # ---------------- 用户与角色 ----------------
    async def _find_user(self, openid: str, character_id: str | None = None) -> dict | None:
        """联系人按 (角色, openid) 认。QQ 的 openid 是 bot 维度的：
        同一个人在不同 bot 下的 openid 不同，所以不能只按 openid 找人。"""
        users = await self.store.users()
        cid = str(character_id) if character_id else ""
        legacy: dict | None = None
        for user in users["users"]:
            if user.get("qq_openid") != openid:
                continue
            if not cid:
                return user
            if str(user.get("character_id") or "") == cid:
                return user
            if not user.get("character_id"):
                # 老数据没有 character_id：留作兜底，启动时会被补上
                legacy = legacy or user
        return legacy

    async def _character_for(self, user: dict, character_id: str | None = None) -> dict | None:
        """bot 身份优先：哪个 bot 收到的消息，就用哪个角色回。

        找不到对应角色时返回 None（由调用方提示），绝不静默回退到第一个角色——
        那会让"角色已删除"的联系人由另一个角色接管，造成跨角色串台。
        """
        cid = str(character_id or user.get("character_id") or user.get("active_character_id") or "")
        if cid:
            char = await self.store.character(cid)
            if char:
                return char
            log.warning("角色不存在，拒绝回退 cid=%s user=%s", cid, user.get("id"))
            return None
        log.warning("消息没有可用的角色归属 user=%s", user.get("id"))
        return None

    async def _update_user(self, user: dict, **fields: Any) -> None:
        def mutate(users: dict):
            for item in users.get("users") or []:
                if item.get("id") == user.get("id"):
                    item.update(fields)
                    break

        await self.store.update_users(mutate)

    # ---------------- 绑定 ----------------
    async def handle_bind(self, openid: str, code: str,
                          character_id: str | None = None) -> str:
        bound: dict = {}

        def mutate(users: dict) -> str:
            attempts = users.setdefault("bind_attempts", {})
            state = attempts.setdefault(openid, {"fail_count": 0, "locked_until": None})
            locked_until = timeutil.parse_iso(state.get("locked_until"))
            if locked_until and locked_until > timeutil.now():
                return "输错太多次了，一小时后再试吧。"
            if not code or len(code) != 6 or not code.isdigit():
                return "绑定码是 6 位数字，你发的这个不太对。"

            for user in users.get("users") or []:
                bc = user.get("bind_code") or {}
                if bc.get("code") != code:
                    continue
                expires = timeutil.parse_iso(bc.get("expires_at"))
                if not expires or expires < timeutil.now():
                    return "这个绑定码已经过期了，让对方重新生成一个。"
                # 绑定码属于某个角色；拿 A 角色的绑定码去跟 B 的 bot 说话不算数
                owner_char = str(user.get("character_id") or user.get("active_character_id") or "")
                if character_id and owner_char and owner_char != str(character_id):
                    return "这个绑定码是另一个角色的，去那个角色的机器人那里发。"
                if user.get("is_bound") and user.get("qq_openid") and user.get("qq_openid") != openid:
                    return "这个绑定码已经被用掉了。"
                if not user.get("character_id"):
                    user["character_id"] = owner_char or (str(character_id) if character_id else None)
                user["active_character_id"] = user.get("character_id") or user.get("active_character_id")
                user["qq_openid"] = openid
                user["is_bound"] = True
                user["is_rejected"] = False
                user["bind_code"] = {"code": None, "expires_at": None,
                                     "fail_count": 0, "locked_until": None}
                attempts.pop(openid, None)
                bound["user"] = user
                return "__BOUND__"

            state["fail_count"] = int(state.get("fail_count", 0)) + 1
            if state["fail_count"] >= BIND_MAX_FAILS:
                state["locked_until"] = timeutil.iso(
                    timeutil.now() + timedelta(minutes=BIND_LOCK_MINUTES))
                state["fail_count"] = 0
                return "输错太多次了，一小时后再试吧。"
            return "这个绑定码不对，再确认一下？"

        reply = await self.store.update_users(mutate)
        user = bound.get("user")
        if user is not None:
            char = await self._character_for(user, character_id)
            name = (char or {}).get("name") or "我"
            log.info("绑定成功 openid=%s user=%s character=%s",
                     openid[:8], user.get("id"), (char or {}).get("id"))
            return f"绑定成功，我是{name}。以后就在这儿聊吧。"
        return reply

    # ---------------- 入站 ----------------
    async def handle_inbound(self, inbound: Inbound) -> None:
        """输入缓冲：同一个人连着发，等他说完再合并成一条处理。"""
        openid = inbound.openid
        active = self._active_task.get(openid)
        if active and not active.done():
            active.cancel()
            prev = self._active_inbound.pop(openid, None)
            ctx = self._active_msg.pop(openid, None)
            if prev is not None:
                # 把被打断那条并回缓冲，稍后和新消息一起处理
                self._buffers.setdefault(openid, []).insert(0, prev)
            if ctx is not None:
                await self.store.remove_message(ctx[0], ctx[1], ctx[2])
            log.info("生成中被新消息打断，合并后重来")
        self._buffers.setdefault(openid, []).append(inbound)
        self._epoch[openid] = self._epoch.get(openid, 0) + 1
        old = self._flush_tasks.pop(openid, None)
        if old and not old.done():
            old.cancel()
        self._flush_tasks[openid] = asyncio.create_task(self._flush_buffer(openid))

    async def _flush_buffer(self, openid: str) -> None:
        # 去抖时长以前只读 qq.input_debounce_ms，但设置页写在 limits.input_debounce_ms，
        # 两边对不上（改设置没效果）。这里统一：limits 优先，退回 qq，默认 1200ms；0 = 关掉。
        limits = self._cfg().get("limits") or {}
        qq = self._cfg().get("qq") or {}
        debounce = int(limits.get("input_debounce_ms", qq.get("input_debounce_ms", 1200))) / 1000
        try:
            if debounce > 0:
                await asyncio.sleep(debounce)
        except asyncio.CancelledError:
            return
        items = self._buffers.pop(openid, [])
        self._flush_tasks.pop(openid, None)
        if not items:
            return
        merged = Inbound(
            event_id=items[-1].event_id,
            openid=openid,
            content="\n".join(i.content.strip() for i in items if (i.content or "").strip()),
            msg_id=items[-1].msg_id,
            timestamp=items[-1].timestamp,
            ref_idx=items[-1].ref_idx,
            ref_msg_idx=items[-1].ref_msg_idx,
            message_type=items[-1].message_type,
            quote=next((i.quote for i in reversed(items) if i.quote), None),
            attachments=[a for i in items for a in (i.attachments or [])],
            character_id=items[-1].character_id,
        )
        await self._process_inbound(merged, self._epoch.get(openid, 0))

    async def _process_inbound(self, inbound: Inbound, epoch: int) -> None:
        if not self._rate_ok(inbound.openid):
            log.info("限流丢弃 openid=%s", inbound.openid[:8])
            return
        user = await self._find_user(inbound.openid, inbound.character_id)
        if user is None:
            await self._notify(inbound.openid, "我还不认识你。让主人在控制台生成一个绑定码，发「/绑定 123456」给我。", inbound.msg_id, inbound.character_id)
            return
        if user.get("is_rejected"):
            return
        char = await self._character_for(user, inbound.character_id)
        if char is None:
            await self._notify(inbound.openid, "主人还没建好角色，等我准备一下。", inbound.msg_id, inbound.character_id)
            return

        logical = timeutil.logical_date()
        inbound_content = media_utils.clean_incoming(inbound.content)
        user_msg = {
            "id": _new_id(),
            "role": "user",
            "user_id": str(user.get("id")),
            "user_nickname": user.get("nickname") or "对方",
            "user_relation_tag": "",
            "content": inbound_content,
            "media_type": "text",
            "qq_msg_id": inbound.msg_id,
            "media_path": None,
            "media_desc": None,
            "media_meta": None,
            "is_proactive": False,
            "is_synthetic": False,
            "ref_idx": inbound.ref_idx,
            "send_status": None,
            "reply_status": "pending",
            "fail_reason": None,
            "created_at": timeutil.iso(),
        }

        # 入站媒体：先下载归一化，再落盘
        media_parts: list[dict] = []
        images: list[dict] = []
        failed_types: list[str] = []
        first_kind: str | None = None
        for att in inbound.attachments or []:
            try:
                kind, payload = await self._ingest_attachment(
                    att, str(char["id"]), logical, user_msg["id"], str(user.get("id") or ""))
            except Exception as exc:
                log.warning("附件处理失败: %s", exc)
                failed_types.append(str(att.get("content_type") or ""))
                continue
            if not kind:
                failed_types.append(str(att.get("content_type") or ""))
                continue
            first_kind = first_kind or kind
            if kind == "image":
                # 图片不在这里塞 inline：第 2 层会从磁盘重新附图，避免重复
                images.append(payload)
                if user_msg["media_type"] == "text":
                    user_msg.update(
                        {
                            "media_type": kind,
                            "media_path": payload["rel"],
                            "media_desc": payload["desc"],
                            "media_meta": payload["meta"],
                        }
                    )
                else:
                    user_msg["media_type"] = "mixed"
            elif kind == "video":
                # 视频只在当轮以链接形式给模型，历史里靠占位文字 + 记忆块
                media_parts.append({"type": "video_url", "video_url": {"url": payload["video_url"]}})
                user_msg.update({"media_type": "video", "media_path": None, "media_desc": None, "media_meta": payload["meta"]})
            elif kind == "voice":
                # 不发 input_audio：对话模型不接收音频，改为把转写结果写进正文
                say = payload.get("say") or ""
                if say:
                    spoken = f"{media_utils.VOICE_PREFIX}{say}"
                    inbound_content = spoken
                    user_msg["content"] = spoken
                    user_msg["media_desc"] = say
                user_msg.update({"media_type": "voice", "media_path": payload["rel"], "media_meta": payload["meta"]})

        # 只发多媒体不打字：统一补一次占位，否则结算时 user_text 为空、这一轮进不了记忆
        if not inbound_content and first_kind:
            inbound_content = media_utils.MEDIA_LABEL.get(first_kind, "")
            user_msg["content"] = inbound_content

        # 引用消息：官方在 message_type=103 时把被引用的原文放进 msg_elements[0]
        if inbound.quote:
            quoted = (inbound.quote.get("content") or "").strip()
            marks = attachment_marks(inbound.quote.get("attachments"))
            if quoted or marks:
                role = await self._quoted_role(
                    str(char["id"]), logical, inbound.quote.get("msg_idx") or "",
                    inbound.ref_msg_idx or "", user_id=str(user.get("id") or "")
                )
                who = user.get("nickname") or "对方"
                # 「自己」在第二人称提示词里会被读成角色本人，所以归属要说死
                what = {
                    "assistant": "你之前说过的一句话",
                    "user": f"{who}自己之前说过的一句话",
                }.get(role, "一条消息")
                inbound_content = f"（引用的是{what}：{quoted[:200]}{marks}）\n{inbound_content}"
                user_msg["content"] = inbound_content

        # 空消息 / 附件全没解析出来：给模型一个具体、人话的描述，而不是让它反问
        if not inbound_content and not media_parts and not images:
            if any("voice" in x or "audio" in x for x in failed_types):
                inbound_content = "（对方发来一条语音，我这边没声音）"
            elif any("image" in x for x in failed_types):
                inbound_content = "（对方发来一张图，没打开）"
            elif any("video" in x for x in failed_types):
                inbound_content = "（对方发来一段视频，我这边打不开）"
            elif failed_types:
                inbound_content = "（对方发来个东西，我这边打不开）"
            else:
                inbound_content = "（对方发来一条消息，但什么都没显示）"
            user_msg["content"] = inbound_content

        # 只发了图/语音、一个字没打：尾部 <user_speech> 给一句人话（只用于当轮提示，不写进历史）
        turn_text = inbound_content
        if not turn_text:
            if images:
                turn_text = "（对方发来一张图）"
            elif media_parts:
                turn_text = "（对方发来一段语音）"

        await self.store.append_message(str(char["id"]), logical, user_msg)
        await self.hub.publish("message_created", {"character_id": char["id"], "message": user_msg, "user_id": user.get("id")})
        await self._update_user(user, last_interaction_at=timeutil.iso())

        self._turn_started[str(char["id"])] = time.perf_counter()
        self._phase[str(char["id"])] = "等锁"
        token = self.lock(str(char["id"]), str(user.get("id") or ""))
        try:
            await asyncio.wait_for(token.acquire(), timeout=120)
        except asyncio.TimeoutError:
            self._turn_started.pop(str(char["id"]), None)
            self._phase.pop(str(char["id"]), None)
            await self._notify(inbound.openid, "我这边正忙，等我一下下再回你。", inbound.msg_id, char["id"])
            await self.store.patch_message(str(char["id"]), logical, user_msg["id"], reply_status=USER_REPLY_FAILED, fail_reason="lock_timeout")
            return

        self._active_task[inbound.openid] = asyncio.current_task()
        self._active_inbound[inbound.openid] = inbound
        self._active_msg[inbound.openid] = (str(char["id"]), logical, user_msg["id"])
        try:
            await self._run_turn(
                char=char,
                user=user,
                text=turn_text,
                images=images,
                media_parts=media_parts,
                logical=logical,
                openid=inbound.openid,
                user_msg_id=user_msg["id"],
                msg_id=inbound.msg_id,
                epoch=epoch,
            )
        except asyncio.CancelledError:
            log.info("本轮被新消息打断，已丢弃")
            raise
        except Exception as exc:
            log.exception("回合失败")
            await self.store.patch_message(
                str(char["id"]), logical, user_msg["id"], reply_status=USER_REPLY_FAILED, fail_reason=str(exc)[:200]
            )
            await self.hub.publish("message_updated", {"character_id": char["id"], "message_id": user_msg["id"], "reply_status": "failed"})
        finally:
            if self._active_task.get(inbound.openid) is asyncio.current_task():
                self._active_task.pop(inbound.openid, None)
            self._active_inbound.pop(inbound.openid, None)
            self._active_msg.pop(inbound.openid, None)
            token.release()
            cid = str(char["id"])
            elapsed = time.perf_counter() - self._turn_started.pop(cid, time.perf_counter())
            log.info("回合结束 cid=%s 耗时 %.2fs 末阶段=%s msg=%s", cid, elapsed, self._phase.pop(cid, "-"), user_msg["id"])

    async def watch_slow_turns(self, *, limit: float = 45.0, interval: float = 15.0) -> None:
        """诊断看门狗：回合跑太久就按阶段报一次，卡死时能看出停在哪。"""
        while True:
            await asyncio.sleep(interval)
            now = time.perf_counter()
            for cid, started in list(self._turn_started.items()):
                age = now - started
                if age >= limit:
                    log.warning("回合已运行 %.0fs 仍未结束 cid=%s 阶段=%s", age, cid, self._phase.get(cid, "-"))

    async def _notify(self, openid: str, text: str, msg_id: str | None, character_id: str | None = None) -> None:
        try:
            sender = self.sender_for(character_id)
            seq = sender.next_seq(msg_id)
            await sender.send_text(openid, text, msg_id=msg_id, msg_seq=seq)
        except Exception:
            pass

    async def _quoted_role(self, cid: str, logical: str, *ids: str,
                           user_id: str = "") -> str:
        """被引用的那句是「我说的」还是「对方说的」：按 ref_idx / qq_msg_id 在当天历史里认。

        user_id：只看当前用户的流水，避免多用户时认错人。
        """
        wanted = {i for i in ids if i}
        if not wanted:
            return ""
        try:
            for msg in await self.store.messages(cid, logical, user_id=user_id or None):
                if wanted & {(msg.get("qq_msg_id") or ""), (msg.get("ref_idx") or "")}:
                    return msg.get("role") or ""
        except Exception:
            log.debug("引用归属判定失败", exc_info=True)
        return ""

    # ---------------- 附件 ----------------
    async def _prepare_video(self, raw: bytes) -> dict:
        meta: dict = {"bytes": len(raw)}
        try:
            meta.update(await asyncio.to_thread(media_utils.probe_video, raw))
        except Exception:
            pass
        return meta

    async def _ingest_attachment(self, att: dict, cid: str, logical: str, msg_id: str = "",
                                 user_id: str = "") -> tuple[str | None, dict]:
        content_type = (att.get("content_type") or "").lower()
        url = att.get("url") or ""
        if url.startswith("//"):
            url = "https:" + url
        elif url and not url.startswith("http"):
            url = "https://" + url
        if not url:
            return None, {}
        async with httpx.AsyncClient(timeout=30, follow_redirects=True, trust_env=False) as client:
            resp = await client.get(url)
        if resp.status_code != 200:
            return None, {}
        raw = resp.content

        if content_type.startswith("image") or media_utils.sniff_image_mime(raw).startswith("image"):
            jpeg, meta = media_utils.normalize_image(raw)
            path = media_utils.save_media(self.store, cid, logical, "img", jpeg, "jpg")
            rel = media_utils.relative_media_path(self.store, cid, path)
            if self.memory is not None:
                await self.memory.add_attachment(
                    cid, msg_id=msg_id, day=logical, kind="image", mime="image/jpeg",
                    data=jpeg, meta=meta, happened_at=timeutil.iso(), user_id=user_id)
            return "image", {
                "inline": media_utils.media_part(jpeg, "image/jpeg"),
                "rel": rel,
                "desc": "",
                "meta": meta,
                "path": path,
            }

        if content_type.startswith("video") or raw[4:8] == b"ftyp":
            # 视频也存：QQ 链接会过期，而且现在要进记忆库 + 算向量
            meta = await self._prepare_video(raw)
            if self.memory is not None:
                await self.memory.add_attachment(
                    cid, msg_id=msg_id, day=logical, kind="video", mime="video/mp4",
                    data=raw, meta=meta, happened_at=timeutil.iso(), user_id=user_id)
            return "video", {
                "video_url": url,
                "rel": None,
                "desc": "",
                "meta": meta,
                "path": None,
            }

        if content_type.startswith("voice") or content_type.startswith("audio") or raw[:1] == b"\x02":
            try:
                wav = await asyncio.to_thread(silk.decode_silk_to_wav, raw)
            except Exception as exc:
                log.warning("SILK 解码失败（缺少编解码器？）: %s", exc)
                return None, {}
            info = silk.wav_info(wav)
            path = media_utils.save_media(self.store, cid, logical, "voice", wav, "wav")
            rel = media_utils.relative_media_path(self.store, cid, path)
            # 转写直接用 QQ 官方给的 ASR 结果（免费、即时，比自建准；只给文字，没有语气）
            say = str(att.get("asr_refer_text") or "").strip()
            if not say:
                log.info("QQ 没给 asr_refer_text，这条语音只有占位")
            if self.memory is not None:
                await self.memory.add_attachment(
                    cid, msg_id=msg_id, day=logical, kind="voice", mime="audio/wav",
                    data=wav, meta=info, happened_at=timeutil.iso(), caption=say,
                    user_id=user_id)
            return "voice", {
                "rel": rel,
                "meta": info,
                "path": path,
                "say": say,
            }
        return None, {}

    # ---------------- 主回合 ----------------
    async def _run_turn(
        self,
        *,
        char: dict,
        user: dict,
        text: str,
        images: list[dict],
        media_parts: list[dict],
        logical: str,
        openid: str,
        user_msg_id: str,
        msg_id: str | None,
        epoch: int | None = None,
        mode: str = "chat",
        pulse: dict | None = None,
    ) -> dict:
        cid = str(char["id"])
        sender = self.sender_for(cid)
        qq = self._cfg()["qq"]
        bmax = budget_mod.business_budget(
            bool(qq.get("input_notify_enabled", True)), bool(qq.get("input_notify_counts", True))
        )

        # 输入中状态（占用一个回复名额，失败静默）
        if msg_id and qq.get("input_notify_enabled", True) and mode == "chat":
            try:
                await sender.send_typing(openid, msg_id, sender.next_seq(msg_id), seconds=30)
            except Exception:
                pass

        # 当前这句只出现在尾部 <user_speech> 里（第 2 层会把它排除），
        # 所以当轮新发的图片必须在这里补成尾部附件，否则模型看不到刚发的图。
        tail_parts = list(media_parts)
        for image in images or []:
            inline = image.get("inline") if isinstance(image, dict) else None
            if inline:
                tail_parts.append(inline)

        self._phase[cid] = "建上下文"
        built = await self.context.build(
            char,
            user,
            text,
            tail_parts,
            logical=logical,
            mode=mode,
            pulse=pulse,
            exclude_msg_id=user_msg_id or None,
        )
        await self.hub.publish(
            "context_built",
            {
                "character_id": cid,
                "logical_date": built.logical_date,
                "prefix_version": built.prefix_version,
                "estimated_tokens": built.estimated_tokens,
                "degraded": built.degraded,
                "notes": built.notes,
            },
        )

        parser = tags.TagStreamParser()
        thought_parts: list[str] = []
        self._phase[cid] = "模型生成"
        assistant_msg_id = _new_id()
        try:
            await self.store.save(
                self.store.debug_path(cid, user_msg_id),
                self._debug_payload(built, char, logical, mode),
            )
            await self.store.patch_message(cid, logical, user_msg_id, debug_id=user_msg_id)
        except Exception as exc:
            log.debug("保存提示词快照失败: %s", exc)
        stream_parts = {"max_output": 1500 if mode == "heartbeat" else None}
        llm = self.llm_for(cid)
        raw_parts: list[str] = []

        async def consume(contents: list[dict]) -> None:
            async for chunk in llm.stream(built.system, contents, **stream_parts):
                if chunk.kind == "thought":
                    thought_parts.append(chunk.text)
                    await self.hub.publish(
                        "thought_chunk", {"character_id": cid, "text": chunk.text, "message_id": assistant_msg_id}
                    )
                else:
                    raw_parts.append(chunk.text)
                    parser.feed(chunk.text)

        # 重试循环：
        #  - 422 image is sensitive：平台图片审核。一张一张摘掉并拉黑，最多 6 次
        #    （一张图不进黑名单的话，只要它还在历史里重放，之后每一轮都会 422）
        #  - 400 且有附件：模型不认附件，全剥了再试一次
        dropped = 0
        stripped = False
        try:
            while True:
                try:
                    await consume(built.contents)
                    break
                except LLMError as exc:
                    text = str(exc)
                    if exc.status == 422 and "sensitive" in text.lower() and dropped < 6:
                        if self._drop_sensitive(built.contents, text):
                            dropped += 1
                            log.warning("图片被平台判定敏感，已丢弃并拉黑（第 %d 张），重试", dropped)
                            continue
                        log.warning("图片敏感但没定位到具体哪张，去掉全部图片重试")
                        for item in built.contents:
                            item["content"] = [p for p in (item.get("content") or [])
                                               if p.get("type") != "image_url"]
                        built.contents = [i for i in built.contents if i.get("content")]
                        dropped = 6
                        continue
                    has_media = any(
                        part.get("type") != "text"
                        for item in built.contents
                        for part in item.get("content") or []
                    )
                    if exc.status == 400 and has_media and not stripped:
                        stripped = True
                        log.warning("附件被拒（%s），去掉附件重试", text[:120])
                        built.contents = [
                            {"role": item["role"],
                             "content": [p for p in item["content"] if p.get("type") == "text"]}
                            for item in built.contents
                        ]
                        built.contents = [i for i in built.contents if i.get("content")]
                        continue
                    raise
        except Exception as exc:
            log.warning("模型调用失败: %s", exc)
            await self.hub.publish("status_changed", {"character_id": cid, "error": str(exc)[:200]})
            raise

        parsed = parser.flush()
        thought_text = "".join(thought_parts).strip()
        # 不想理就不回：完全由模型决定，代码不再设上限或替它拦。
        # 但要在流水里补一条 assistant 记录（内容就是模型原始输出，通常只有 <ignore/>），
        # 否则这条 user 消息后面没有 assistant，会跟下一轮的尾部提示合并成同一条 user 消息，
        # 模型就"看不见"自己跳过了一轮。
        if parsed.ignored and mode == "chat":
            fields = {"reply_status": "ignored"}
            if thought_text:
                fields["thought_summary"] = thought_text[:4000]
            await self.store.patch_message(cid, logical, user_msg_id, **fields)
            raw = "".join(raw_parts).strip()
            ignored_msg = {
                "id": _new_id(),
                "role": "assistant",
                "user_id": str(user.get("id")),
                "user_nickname": user.get("nickname") or "对方",
                "user_relation_tag": "",
                "content": raw or "<ignore/>",
                "media_type": "text",
                "media_path": None,
                "media_desc": None,
                "media_meta": None,
                "is_proactive": False,
                "is_synthetic": False,
                "thought_summary": thought_text[:4000],
                "ref_idx": None,
                "qq_msg_id": None,
                "send_status": "ignored",
                "reply_status": None,
                "fail_reason": None,
                "created_at": timeutil.iso(),
            }
            await self.store.append_message(cid, logical, ignored_msg)
            await self.hub.publish(
                "message_created", {"character_id": cid, "message": ignored_msg, "user_id": user.get("id")}
            )
            await self.hub.publish(
                "message_updated", {"character_id": cid, "message_id": user_msg_id, "reply_status": "ignored"}
            )
            log.info("这一轮选择不回，原始输出：%s", raw[:200])
            return {"ignored": True, "thought": thought_text}
        if mode == "heartbeat":
            return {"parsed": parsed, "thought": thought_text}

        if epoch is not None and self._epoch.get(openid, epoch) != epoch:
            # 生成期间又来了新消息：这一轮作废，不发、不留历史
            await self.store.remove_message(cid, logical, user_msg_id)
            log.info("输入被新消息顶掉，丢弃本轮")
            return {"discarded": True}

        reply_max = max(1, int((self._cfg().get("limits") or {}).get("reply_max_bubbles", 2)))
        extra = 1 if parsed.voice else 0
        plan = budget_mod.plan_send(parsed.bubbles(), parsed.voice, min(bmax, reply_max + extra))
        if not plan:
            raise RuntimeError("模型没有产出可发送内容")

        self._phase[cid] = "发送"
        await self._deliver(
            char, user, plan, parsed, logical, openid, msg_id, assistant_msg_id, user_msg_id,
            thought=thought_text,
        )
        return {"parsed": parsed, "plan": plan, "thought": thought_text}

    def _drop_sensitive(self, contents: list[dict], message: str) -> bool:
        """按报错里的 messages[N].content[M] 定位并摘掉那张图，同时拉黑。"""
        match = re.search(r"messages\[(\d+)\][^\[]*content\[(\d+)\]", message)
        if not match:
            return False
        n, m = int(match.group(1)), int(match.group(2))
        if not (0 <= n < len(contents)):
            return False
        parts = contents[n].get("content") or []
        if not (0 <= m < len(parts)) or parts[m].get("type") != "image_url":
            return False
        url = (parts[m].get("image_url") or {}).get("url") or ""
        if url:
            media_utils.block_media(self.store, url)
        parts.pop(m)
        return True

    def _debug_payload(self, built, char: dict, logical: str, mode: str) -> dict:
        def media_desc(part: dict) -> str:
            kind = part.get("type")
            if kind == "video_url":
                return "[视频链接]"
            url = (part.get("image_url") or {}).get("url") or ""
            mime = url[5:].split(";", 1)[0] if url.startswith("data:") else "image/*"
            size = len(url.split(",", 1)[-1]) * 3 // 4
            return f"[附件 {mime} {size // 1024}KB]"

        messages = []
        for item in built.contents:
            content = item.get("content")
            parts = [{"type": "text", "text": content}] if isinstance(content, str) else list(content or [])
            text = "\n".join(p.get("text", "") for p in parts if p.get("type") == "text")
            media = [media_desc(p) for p in parts if p.get("type") != "text"]
            messages.append({"role": item.get("role"), "text": text, "media": media})
        return {
            "logical_date": logical,
            "character": char.get("name"),
            "mode": mode,
            "created_at": timeutil.iso(),
            "estimated_tokens": built.estimated_tokens,
            "counted_tokens": built.counted_tokens,
            "prefix_version": built.prefix_version,
            "degraded": built.degraded,
            "notes": built.notes,
            "system": built.system,
            "messages": messages,
        }

    async def _deliver(
        self,
        char: dict,
        user: dict,
        plan: budget_mod.SendPlan,
        parsed: tags.ParsedReply,
        logical: str,
        openid: str,
        msg_id: str | None,
        assistant_msg_id: str,
        user_msg_id: str,
        thought: str = "",
    ) -> None:
        cid = str(char["id"])
        sender = self.sender_for(cid)
        thought_summary = (thought or "").strip()[:4000]
        first = True
        for index, item in enumerate(plan.items):
            seq = sender.next_seq(msg_id) if msg_id else 1
            result = SendResult(False, error_message="not_sent")
            payload: dict[str, Any] = {
                "content": item.content,
                "media_type": "text",
                "media_path": None,
                "media_desc": None,
                "media_meta": None,
            }

            if item.kind == "text":
                result = await sender.send_text(openid, item.content, msg_id=msg_id, msg_seq=seq)
            elif item.kind == "voice":
                result = await self._send_voice(char, openid, item.content, msg_id, seq)
                payload["media_type"] = "voice"

            if not result.ok:
                # 一次重试（新的 msg_seq）
                await asyncio.sleep(0.4)
                seq = sender.next_seq(msg_id) if msg_id else 1
                if item.kind == "text":
                    result = await sender.send_text(openid, item.content, msg_id=msg_id, msg_seq=seq)
                else:
                    result = await self._send_voice(char, openid, item.content, msg_id, seq)

            msg = {
                "id": assistant_msg_id if first else _new_id(),
                "role": "assistant",
                "user_id": str(user.get("id")),
                "user_nickname": user.get("nickname") or "对方",
                "user_relation_tag": "",
                "content": item.content,
                **payload,
                "is_proactive": False,
                "is_synthetic": False,
                "thought_summary": thought_summary if first else "",
                "ref_idx": result.ref_idx,
                "qq_msg_id": result.message_id,
                "send_status": "sent" if result.ok else "failed",
                "reply_status": None,
                "fail_reason": None if result.ok else f"{result.error_code}:{result.error_message}",
                "created_at": timeutil.iso(),
            }
            await self.store.append_message(cid, logical, msg)
            await self.hub.publish("message_created", {"character_id": cid, "message": msg, "user_id": user.get("id")})
            first = False
            if not result.ok:
                log.warning("发送失败 code=%s msg=%s", result.error_code, result.error_message)
                break

        await self.store.patch_message(cid, logical, user_msg_id, reply_status="ok")
        await self.hub.publish("message_updated", {"character_id": cid, "message_id": user_msg_id, "reply_status": "ok"})

    async def _send_voice(self, char: dict, openid: str, text: str, msg_id: str | None, seq: int) -> SendResult:
        sender = self.sender_for(str(char["id"]))
        if not self.tts.enabled():
            # 降级：语音台词改发文字
            return await sender.send_text(openid, text, msg_id=msg_id, msg_seq=seq)
        try:
            audio = await self.tts.synthesize(text, voice=char.get("tts_voice"), speed=char.get("tts_speed"))
        except Exception as exc:
            log.warning("TTS 失败，降级文字: %s", exc)
            return await sender.send_text(openid, text, msg_id=msg_id, msg_seq=seq)
        logical = timeutil.logical_date()
        media_utils.save_media(self.store, str(char["id"]), logical, "tts", audio["wav"], "wav")

        # 语音只发 WAV（24kHz）。QQ 的上传接口实测接受 file_type=3 + WAV；
        # 真发不出去就退回文字，不再走 SILK 编码。
        result = await sender.send_media(openid, audio["wav"], 3, msg_id=msg_id, msg_seq=seq, filename="voice.wav")
        if result.ok:
            return result
        log.warning("WAV 语音发送失败（%s），本条改发文字", result.error_message)
        return await sender.send_text(
            openid, text, msg_id=msg_id, msg_seq=sender.next_seq(msg_id) if msg_id else 1
        )

    # ---------------- 心跳回合 ----------------
    _PICK_RE = re.compile(
        r'<pick\b[^>]*?\buser_id\s*=\s*["\']?([A-Za-z0-9_\-]+)', re.IGNORECASE)

    async def select_heartbeat_target(self, char: dict,
                                      candidate_summaries: list[dict]) -> dict:
        """轻量选人回合：只给人设摘要 + 时间 + 公开候选人摘要，不加载任何私聊内容。

        输出 <pick user_id="xxx"/> 或 <skip/>；解析失败按沉默处理。
        """
        cid = str(char["id"])
        name = (char.get("name") or "角色").strip() or "角色"
        try:
            persona = (prompts.char_system(cid, name) or "").strip()
        except Exception:
            log.warning("选人回合读取人设失败 cid=%s", cid, exc_info=True)
            persona = ""
        persona = persona[:600] if persona else f"你是{name}。"

        now = timeutil.now()
        now_text = f"{timeutil.human_day(now)} {timeutil.clock(now)}"
        lines: list[str] = []
        for c in candidate_summaries or []:
            uid = str(c.get("user_id") or "").strip()
            if not uid:
                continue
            parts = [f'user_id={uid}', f'昵称：{c.get("nickname") or "对方"}']
            if c.get("relation"):
                parts.append(f'关系：{c["relation"]}')
            if c.get("last_chat"):
                parts.append(f'距上次聊天：{c["last_chat"]}')
            if c.get("last_proactive"):
                parts.append(f'距上次主动：{c["last_proactive"]}')
            if c.get("due_today"):
                parts.append(f'今日待办：{c["due_today"]}')
            lines.append("- " + "｜".join(parts))
        if not lines:
            return {"user_id": None, "thought": "", "raw": "", "skipped": True}

        try:
            prompt = prompts.text("heartbeat_pick", now_text=now_text,
                                  candidate_lines="\n".join(lines))
        except Exception:
            log.exception("缺少 prompts/heartbeat_pick.md，选人回合放弃")
            return {"user_id": None, "thought": "", "raw": "", "skipped": True}

        raw = ""
        try:
            raw = await self.llm_for(cid).complete(
                persona, prompt, max_output=400, temperature=0.7)
        except Exception:
            log.warning("选人回合模型调用失败 cid=%s，按沉默处理", cid, exc_info=True)
            return {"user_id": None, "thought": "", "raw": "", "skipped": True}

        text = str(raw or "").strip()
        thought = re.sub(r"<[^>]+>", " ", text)
        thought = " ".join(thought.split())[:200]
        match = self._PICK_RE.search(text)
        if match:
            return {"user_id": match.group(1).strip(), "thought": thought,
                    "raw": text, "skipped": False}
        skipped = bool(re.search(r"<skip\s*/?>", text, re.IGNORECASE))
        return {"user_id": None, "thought": thought, "raw": text,
                "skipped": skipped or not text}

    async def run_heartbeat_turn(self, char: dict, user: dict, pulse: dict) -> dict:
        cid = str(char["id"])
        lock = self.lock(cid, str(user.get("id") or ""))
        async with lock:
            result = await self._run_turn(
                char=char,
                user=user,
                text="",
                images=[],
                media_parts=[],
                logical=timeutil.logical_date(),
                openid=user.get("qq_openid") or "",
                user_msg_id="",
                msg_id=None,
                mode="heartbeat",
                pulse=pulse,
            )
            parsed: tags.ParsedReply = result["parsed"]
            thought = (result.get("thought") or "")[:4000]
            if parsed.skipped or not parsed.bubbles():
                return {"decision": "skip", "thought": thought, "parsed": parsed}

            plan = budget_mod.plan_send(parsed.bubbles(), parsed.voice, 3)
            openid = user.get("qq_openid") or ""
            if not openid:
                return {"decision": "skip", "thought": "", "parsed": parsed}
            sender = self.sender_for(cid)
            first = True
            for item in plan.items:
                result_msg: SendResult
                if item.kind == "text":
                    result_msg = await sender.send_text(openid, item.content, msg_id=None, msg_seq=1)
                else:
                    result_msg = await self._send_voice(char, openid, item.content, None, 1)
                msg = {
                    "id": _new_id(),
                    "role": "assistant",
                    "user_id": str(user.get("id")),
                    "user_nickname": user.get("nickname") or "对方",
                    "user_relation_tag": "",
                    "content": item.content,
                    "media_type": item.kind if item.kind != "voice" else "voice",
                    "media_path": None,
                    "media_desc": None,
                    "media_meta": None,
                    "is_proactive": True,
                    "is_synthetic": False,
                    "thought_summary": thought if first else "",
                    "ref_idx": result_msg.ref_idx,
                    "qq_msg_id": result_msg.message_id,
                    "send_status": "sent" if result_msg.ok else "failed",
                    "reply_status": None,
                    "fail_reason": None if result_msg.ok else f"{result_msg.error_code}:{result_msg.error_message}",
                    "created_at": timeutil.iso(),
                }
                await self.store.append_message(cid, timeutil.logical_date(), msg)
                await self.hub.publish("message_created", {"character_id": cid, "message": msg, "user_id": user.get("id")})
                first = False
                if not result_msg.ok:
                    return {
                        "decision": "proactive_failed",
                        "thought": thought,
                        "error": result_msg.error_message,
                        "code": result_msg.error_code,
                    }
            return {"decision": "proactive", "thought": thought, "parsed": parsed}
