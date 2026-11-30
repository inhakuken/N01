"""心跳引擎：周期唤醒 → 过滤 → 自主选人（0/1/N）→ 生成或沉默。

行为约定（v3.4）：
- 固定 heartbeat_interval_minutes 唤醒，沉默不再拉长间隔；
- 没有每日条数上限，只保留主动冷却（默认 20 分钟，可配）与未回复熔断两道防骚扰闸门；
- 1 个候选人直接进入生成，0 额外 Token；≥2 人才调用一次轻量选人回合；
- 选人阶段只拿公开摘要（昵称/间隔/关系/今日待办），绝不接触任何私聊内容。
"""
from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import Any

from .. import timeutil

log = logging.getLogger("heartbeat")

_DT = timeutil.time  # datetime.time
_EPOCH = timeutil.parse_iso("1970-01-01T00:00:00+08:00")


class HeartbeatEngine:
    def __init__(self, *, store, cfg_getter, pipeline, hub):
        self.store = store
        self._cfg = cfg_getter
        self.pipeline = pipeline
        self.hub = hub
        self._next_due: dict[str, float] = {}
        self.proactive_channel = "unknown"  # ok | no_permission | unknown
        self.channel_message = ""

    # ---------------- 周期入口 ----------------
    async def tick(self) -> None:
        for char in await self.store.characters():
            try:
                await self._maybe_pulse(char)
            except Exception:
                log.exception("心跳失败 char=%s", char.get("id"))

    async def trigger_now(self, char_id: str, user_id: str | None = None) -> dict:
        char = await self.store.character(str(char_id))
        if not char:
            return {"error": "角色不存在"}
        return await self._pulse(char, manual=True, target_user_id=user_id)

    # ---------------- 预检 ----------------
    async def _maybe_pulse(self, char: dict) -> None:
        cid = str(char["id"])
        if not char.get("heartbeat_enabled", True):
            return
        now_ts = time.time()
        due = self._next_due.get(cid)
        if due is None:
            self._next_due[cid] = now_ts + self._interval(char)
            return
        if now_ts < due:
            return
        await self._pulse(char)
        planned = time.time() + self._interval(char)
        # _pulse 里遇到 40034100 会把 _next_due 推迟 1 小时，不能被这里覆盖回去
        self._next_due[cid] = max(self._next_due.get(cid, 0), planned)

    def _interval(self, char: dict) -> float:
        """固定周期：不再因为连续沉默而翻倍。"""
        minutes = max(5, int(char.get("heartbeat_interval_minutes", 30)))
        return minutes * 60

    # ---------------- 过滤与选人 ----------------
    async def _pulse(self, char: dict, manual: bool = False,
                     target_user_id: str | None = None) -> dict:
        cid = str(char["id"])
        if not manual:
            start = timeutil.parse_hhmm(char.get("heartbeat_active_start", "07:00"), _DT(7, 0))
            end = timeutil.parse_hhmm(char.get("heartbeat_active_end", "23:30"), _DT(23, 30))
            if not timeutil.in_active_window(timeutil.now().time(), start, end):
                return {"decision": "skip", "reason": "outside_window"}

        users = await self.store.users()
        # 只给"这个角色的 bot 认识的人"发：openid 是 bot 维度的，
        # 拿角色 A 的网关给角色 B 的联系人发必然失败。
        candidates = [
            u for u in users["users"]
            if u.get("is_bound")
            and not u.get("proactive_blocked")
            and str(u.get("character_id") or u.get("active_character_id") or "") == cid
        ]
        wanted = str(target_user_id or "").strip()
        if wanted:
            candidates = [u for u in candidates if str(u.get("id") or "") == wanted]
            if not candidates:
                return {"decision": "skip", "reason": "target_not_available",
                        "eligible_count": 0, "filtered_summary": {wanted: "not_candidate"}}
        if not candidates:
            return {"decision": "skip", "reason": "no_user",
                    "eligible_count": 0, "filtered_summary": {}}

        logical = timeutil.logical_date()
        messages = await self.store.messages(cid, logical)
        eligible: list[dict] = []
        filtered: dict[str, str] = {}
        for user in candidates:
            uid = str(user.get("id") or "")
            # 只有这个用户自己的回合在跑才跳过，不要因为别的用户在生成就放弃整轮
            if self.pipeline.lock(cid, uid).locked():
                filtered[uid] = "busy"
                continue
            reason = await self._gate(char, user, messages, manual=manual)
            if reason is None:
                eligible.append(user)
            else:
                filtered[uid] = reason
        if not eligible:
            result = {"decision": "skip", "reason": "all_filtered",
                      "eligible_count": 0, "filtered_summary": filtered}
            await self._record_skip(char, result)
            return result

        picked_by_model = False
        pick_thought = ""
        if len(eligible) == 1:
            target = eligible[0]
        else:
            summaries = await self._candidate_summaries(cid, eligible)
            try:
                picked = await self.pipeline.select_heartbeat_target(char, summaries)
            except Exception:
                log.warning("心跳选人回合异常 cid=%s，本轮按沉默处理", cid, exc_info=True)
                picked = {"user_id": None, "thought": "", "raw": "", "skipped": True}
            pick_thought = (picked.get("thought") or "")[:200]
            chosen = str(picked.get("user_id") or "").strip()
            by_id = {str(u.get("id") or ""): u for u in eligible}
            if not chosen or chosen not in by_id:
                result = {
                    "decision": "skip",
                    "reason": "model_skip_pick",
                    "eligible_count": len(eligible),
                    "filtered_summary": filtered,
                    "pick_thought": pick_thought,
                    "picked_user_id": chosen or None,
                }
                await self._record_skip(char, result)
                log.info("心跳选人：模型选择沉默 cid=%s 候选=%d thought=%s",
                         cid, len(eligible), pick_thought[:80])
                return result
            target = by_id[chosen]
            picked_by_model = True
            log.info("心跳选人：模型选中 cid=%s user=%s（候选 %d 人）",
                     cid, chosen, len(eligible))

        pulse = await self._build_pulse(char, target)
        pulse["selected_by_self"] = picked_by_model
        extra = {
            "eligible_count": len(eligible),
            "filtered_summary": filtered,
            "pick_thought": pick_thought,
            "picked_user_id": str(target.get("id") or ""),
        }
        result = await self._run(char, target, pulse, extra)
        result.update(extra)
        return result

    async def _gate(self, char: dict, user: dict, messages: list[dict],
                    manual: bool = False) -> str | None:
        """两道防骚扰闸门；每日主动上限已取消。"""
        last = timeutil.parse_iso(user.get("last_interaction_at"))
        try:
            cooldown_min = max(1, int(char.get("heartbeat_cooldown_minutes", 20)))
        except (TypeError, ValueError):
            cooldown_min = 20
        if not manual and last and (timeutil.now() - last) < timedelta(minutes=cooldown_min):
            return "cooldown"
        # 未回复熔断：最后一条发给该用户的消息是主动消息，且其后没有用户消息
        mine = [m for m in messages if str(m.get("user_id")) == str(user.get("id"))]
        for msg in reversed(mine):
            if msg.get("role") == "user":
                break
            if msg.get("role") == "assistant" and msg.get("is_proactive"):
                if msg.get("send_status") == "sent":
                    return "unanswered_proactive"
                break
        return None

    # ---------------- 选人摘要（只含公开信息） ----------------
    def _user_meta_map(self, cid: str) -> dict[str, dict]:
        bridge = getattr(self.pipeline, "memory", None)
        if bridge is None or not hasattr(bridge, "mem"):
            return {}
        try:
            return {str(m.get("user_id") or ""): m for m in bridge.mem(cid).list_users_meta()}
        except Exception:
            log.debug("读取 users_meta 失败 cid=%s", cid, exc_info=True)
            return {}

    @staticmethod
    def _ago(dt, empty: str) -> str:
        if dt is None:
            return empty
        return f"{timeutil.human_gap(timeutil.now() - dt)}前"

    def _due_titles(self, cid: str, uid: str) -> str:
        bridge = getattr(self.pipeline, "memory", None)
        if bridge is None or not hasattr(bridge, "mem"):
            return ""
        try:
            promises = bridge.mem(cid).get_pending_promises(uid)
        except Exception:
            return ""
        today = timeutil.logical_date()
        titles = []
        for p in promises:
            due = str(p.get("due_date") or "").strip()
            if due != today:
                continue
            content = " ".join(str(p.get("content") or "").split())
            if content:
                titles.append(content[:30])
            if len(titles) >= 2:
                break
        return "、".join(titles)

    async def _candidate_summaries(self, cid: str, eligible: list[dict]) -> list[dict]:
        """构造选人阶段可见的公开摘要：昵称/关系/间隔/今日待办，绝不含聊天内容。"""
        meta = self._user_meta_map(cid)
        ordered = sorted(eligible, key=lambda u: (
            timeutil.parse_iso(u.get("last_proactive_at")) or _EPOCH,
            timeutil.parse_iso(u.get("last_interaction_at")) or _EPOCH,
        ))
        summaries: list[dict] = []
        for user in ordered:
            uid = str(user.get("id") or "")
            m = meta.get(uid) or {}
            relation = " ".join(str(m.get("relation_summary") or "").split())[:80]
            summaries.append({
                "user_id": uid,
                "nickname": (user.get("nickname") or m.get("nickname") or "对方"),
                "relation": relation,
                "last_chat": self._ago(timeutil.parse_iso(user.get("last_interaction_at")),
                                       "还没聊过"),
                "last_proactive": self._ago(timeutil.parse_iso(user.get("last_proactive_at")),
                                            "还没主动找过"),
                "due_today": self._due_titles(cid, uid),
            })
        return summaries

    # ---------------- 执行 ----------------
    async def _run(self, char: dict, user: dict, pulse: dict,
                   extra: dict | None = None) -> dict:
        cid = str(char["id"])
        started = time.time()
        result: dict[str, Any]
        try:
            result = await self.pipeline.run_heartbeat_turn(char, user, pulse)
        except Exception as exc:
            log.warning("心跳回合异常: %s", exc)
            result = {"decision": "error", "thought": "", "error": str(exc)[:200]}

        await self._write_heartbeat(char, user, result, extra or {}, started)
        decision = result.get("decision", "error")

        if decision == "proactive_failed":
            code = result.get("code")
            if code == 40054013:
                await self._block_user(user, "rejected")
            elif code == 40054004:
                await self._block_user(user, "no_friend")
            elif code == 40034105:
                self.proactive_channel = "no_permission"
                self.channel_message = "开放平台未开通单聊主动消息权限"
            elif code == 40034100:
                # 平台频率/额度类错误：只推迟 1 小时，不做角色级沉默退避
                self._next_due[cid] = time.time() + 60 * 60
        elif decision == "proactive":
            self.proactive_channel = "ok"
            await self._mark_proactive(user)
        return result

    async def _record_skip(self, char: dict, result: dict,
                           extra: dict | None = None) -> None:
        await self._write_heartbeat(char, None, result, extra or {}, time.time())

    async def _write_heartbeat(self, char: dict, user: dict | None, result: dict,
                               extra: dict, started: float) -> None:
        cid = str(char["id"])
        decision = result.get("decision", "error")
        await self.store.append_heartbeat(
            cid,
            timeutil.logical_date(),
            {
                "id": f"hb_{timeutil.now().strftime('%Y%m%dT%H%M%S')}",
                "at": timeutil.iso(),
                "target_user_id": str(user.get("id")) if user else "",
                "target_nickname": (user.get("nickname") or "") if user else "",
                "gate": "passed" if user else "filtered",
                "gate_reason": None if user else result.get("reason"),
                "decision": decision,
                "reason": result.get("reason"),
                "eligible_count": int(extra.get("eligible_count")
                                      or result.get("eligible_count") or 0),
                "filtered_summary": extra.get("filtered_summary") or result.get("filtered_summary") or {},
                "pick_thought": (extra.get("pick_thought") or result.get("pick_thought") or "")[:200],
                "picked_user_id": extra.get("picked_user_id") or result.get("picked_user_id"),
                "reply_text": (result.get("parsed").reply_text[:600] if result.get("parsed") else None),
                "send_status": "sent" if decision == "proactive" else (
                    "failed" if decision in ("proactive_failed", "error") else "skipped"),
                "error": result.get("error"),
                "code": result.get("code"),
                "is_synthetic": False,
                "tokens_in": None,
                "tokens_out": None,
                "elapsed_ms": int((time.time() - started) * 1000),
            },
        )
        await self.hub.publish(
            "heartbeat",
            {"character_id": cid,
             "user_id": user.get("id") if user else None,
             "decision": decision,
             "reason": result.get("reason"),
             "thought": (result.get("thought") or "")[:200]},
        )

    async def _mark_proactive(self, user: dict) -> None:
        """记录最近一次主动消息时间，供下一轮公平展示顺序使用。"""
        try:
            def mutate(users: dict):
                for item in users.get("users") or []:
                    if item.get("id") == user.get("id"):
                        item["last_proactive_at"] = timeutil.iso()
                        break
                return None

            await self.store.update_users(mutate)
        except Exception:
            log.warning("记录 last_proactive_at 失败 user=%s", user.get("id"), exc_info=True)

    async def _block_user(self, user: dict, reason: str) -> None:
        def mutate(users: dict):
            for item in users.get("users") or []:
                if item.get("id") == user.get("id"):
                    item["proactive_blocked"] = True
                    item["proactive_blocked_reason"] = reason
                    break

        await self.store.update_users(mutate)
        log.info("已停用主动消息 user=%s reason=%s", user.get("id"), reason)

    async def _build_pulse(self, char: dict, user: dict) -> dict:
        last = timeutil.parse_iso(user.get("last_interaction_at"))
        return {
            "last_interaction": f"{timeutil.human_day(last)} {timeutil.clock(last)}" if last else "很久没聊了",
        }
