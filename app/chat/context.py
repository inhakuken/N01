"""三层上下文组装（追加优先 / 缓存友好）。

第 1 层：现场拼装（人格）
第 2 层：今日历史，严格追加，从不改写（不压缩、不摘要）
第 3 层：尾部瞬时动态区（时间、用户发言）

当前这一句只出现在第 3 层的 <user_speech> 里：它在上游已经先落盘了，
第 2 层要按 exclude_msg_id 把它排除，否则同一句话会被喂两遍。

附件（图片/语音/视频）统一走一个预算 limits.max_attachments_in_context（默认 3）：
当轮附件先占名额，剩余名额给历史里最近的几条；视频只留文字标记、不重放。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Callable

from .. import prompts, timeutil
from ..qq import faces as face_utils
from ..qq import media as media_utils

log = logging.getLogger("context")


HEARTBEAT_RULES = prompts.text("heartbeat")

def estimate_tokens(text: str) -> int:
    """快速预判：中文 ≈1.2、英文词 ≈1.3、其余 ≈0.35。"""
    if not text:
        return 0
    cjk = len(re.findall(r"[\u3400-\u9fff\uf900-\ufaff]", text))
    words = len(re.findall(r"[A-Za-z0-9_]+", text))
    others = max(0, len(text) - cjk - sum(len(w) for w in re.findall(r"[A-Za-z0-9_]+", text)))
    return int(cjk * 1.2 + words * 1.3 + others * 0.35) + 1




def _escape_speech(text: str) -> str:
    """用户输入消毒：尖括号转全角，控制字符剔除。"""
    text = text.replace("<", "＜").replace(">", "＞")
    text = "".join(ch for ch in text if ch == "\n" or ch == "\t" or ord(ch) >= 32)
    return text


@dataclass
class BuiltContext:
    system: str
    contents: list[dict]
    logical_date: str
    estimated_tokens: int
    counted_tokens: int | None = None
    degraded: bool = False
    prefix_version: int = 0
    notes: list[str] = field(default_factory=list)


class ContextBuilder:
    def __init__(self, store, cfg_getter: Callable[[], dict], llm, memory=None):
        self.store = store
        self._cfg = cfg_getter
        self.llm = llm
        self.memory = memory

    # ---------------- 第 1 层 ----------------
    def _flag(self, name: str, default: bool = True) -> bool:
        """记忆相关开关：读 memory.<name>，没配就当开。"""
        return bool((self._cfg().get("memory") or {}).get(name, default))

    async def render_layer1(self, char: dict) -> str:
        """系统提示词读当前角色的 prompts/char_<id>.md，下一轮生效。"""
        return self._compose_layer1(char)

    def _compose_layer1(self, char: dict) -> str:
        cid = str(char.get("id") or "")
        name = char.get("name") or "角色"
        return prompts.char_system(cid, name).replace("\r\n", "\n").replace("\r", "\n").strip()

    async def build(
        self,
        char: dict,
        user: dict,
        text: str,
        media_parts: list[dict] | None = None,
        logical: str | None = None,
        mode: str = "chat",
        pulse: dict | None = None,
        exclude_msg_id: str | None = None,
    ) -> BuiltContext:
        cid = str(char["id"])
        uid = str(user.get("id") or "")
        logical = logical or timeutil.logical_date()
        notes: list[str] = []
        degraded = False

        system = await self.render_layer1(char)
        if self.memory is not None and self._flag("old_prompt_enabled"):
            memory_text = await self.memory.old_prompt(cid, uid)
            if memory_text:
                system = system + "\n\n" + memory_text

        # 附件预算：当轮附件先占名额，剩下的才给历史里最近的几条（图片/语音，视频不重放）
        limit = int((self._cfg().get("limits") or {}).get("max_attachments_in_context", 3))
        attach_limit = max(0, limit - len(media_parts or []))

        # 只取当前用户当天的消息：同角色的其他用户是彼此独立的租户
        messages = await self.store.messages(cid, logical, user_id=uid)
        entries = await self._layer2_entries(
            cid, char, logical, messages, notes, exclude_msg_id, attach_limit
        )

        total_text = system + "\n".join(e[1] for e in entries)
        image_count = sum(len(e[2]) for e in entries)
        estimated = estimate_tokens(total_text) + image_count * 800  # 一张图粗算 800 token
        counted = None
        warn_at = int((self._cfg().get("limits") or {}).get("context_warn_tokens", 200000))
        if estimated > warn_at:
            notes.append(f"context_large:{estimated}")
            log.warning("上下文偏大：约 %s tokens（模型上限 1M）", estimated)

        contents = [
            {"role": r, "content": [{"type": "text", "text": t}] + extra} for r, t, extra in entries
        ]

        # 第 3 层：尾部动态区（聊天 / 心跳两种形态）
        last_at = await self._last_chat_at(cid, logical, exclude_msg_id, messages, uid)
        if mode == "heartbeat":
            tail = await self._compose_pulse_tail(cid, char, user, pulse or {}, last_at)
            contents.append({"role": "user", "content": [{"type": "text", "text": tail}]})
            system = system + "\n\n## 本轮是心跳时刻\n" + HEARTBEAT_RULES
        else:
            tail, recall_parts = await self._compose_tail(cid, char, user, text or "", last_at)
            # media_parts 已经是原生 OpenAI content part（image_url / video_url；音频不支持）
            contents.append({
                "role": "user",
                "content": [{"type": "text", "text": tail}] + recall_parts + list(media_parts or []),
            })
        contents = self._normalize(contents)

        estimated = estimate_tokens("\n".join(e[1] for e in entries) + tail) + len(system) // 2 + image_count * 800
        return BuiltContext(
            system=system,
            contents=contents,
            logical_date=logical,
            estimated_tokens=estimated,
            counted_tokens=counted,
            degraded=degraded,
            prefix_version=0,
            notes=notes,
        )

    # ---------------- 第 2 层 ----------------
    # 能"重放"的附件：只有图片。语音重放成 input_audio 也没用——实测对话模型
    # 不接收音频（payload 里带了等于白传几百 KB），视频则是 QQ 临时链接会过期。
    _REPLAYABLE = ("image", "mixed")

    def _replayable(self, msg: dict) -> bool:
        return msg.get("media_type") in self._REPLAYABLE and bool(msg.get("media_path"))

    async def _layer2_entries(
        self,
        cid: str,
        char: dict,
        logical: str,
        messages: list[dict],
        notes: list[str],
        exclude_msg_id: str | None = None,
        attach_limit: int = 0,
    ) -> list[tuple[str, str, list[dict]]]:
        # 只重放「最近的 N 个」附件，而不是当天每一张都塞——预算由第 3 层的当轮附件先占
        wanted: set[str] = set()
        if attach_limit > 0:
            ids = [
                m.get("id")
                for m in messages
                if m.get("id") != exclude_msg_id and self._replayable(m)
            ]
            wanted = set(i for i in ids[-attach_limit:] if i)
            if wanted:
                notes.append(f"attachments_replayed:{len(wanted)}")

        entries: list[tuple[str, str, list[dict]]] = []
        for msg in messages:
            # 当前这句已经在尾部 <user_speech> 里了，历史里不再重复一遍
            if exclude_msg_id and msg.get("id") == exclude_msg_id:
                continue
            role = "assistant" if msg.get("role") == "assistant" else "user"
            extra: list[dict] = []
            if msg.get("id") in wanted:
                part = self._load_media_part(cid, msg["media_path"])
                if part:
                    extra.append(part)
            # 附件真的附上了，纯表情标签的那条就不用再补（图片）/（语音）
            text = self._format_message(msg, attached=bool(extra))
            if not text and not extra:
                continue
            entries.append((role, text, extra))
            if role == "user" and msg.get("reply_status") == "failed":
                entries.append(("assistant", "[系统记录：上一条消息因网络波动未发出回复]", []))
                notes.append("placeholder_inserted")

        merged: list[tuple[str, str, list[dict]]] = []
        for role, text, extra in entries:
            if merged and merged[-1][0] == role:
                prev_role, prev_text, prev_extra = merged[-1]
                merged[-1] = (role, (prev_text + "\n" + text).strip(), prev_extra + extra)
                notes.append("merged_adjacent")
            else:
                merged.append((role, text, list(extra)))
        if merged and merged[0][0] == "assistant":
            merged.insert(0, ("user", "[今日开启]", []))
            notes.append("day_start_guard")
        return merged

    def _load_media_part(self, cid: str, rel_path: str) -> dict | None:
        try:
            path = self.store.char_dir(cid) / rel_path
            if not path.is_file():
                return None
            if path.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
                return None  # WAV 之类的不重放：模型不收音频
            mime = ".png" if path.suffix.lower() == ".png" else "image/jpeg"
            data = path.read_bytes()
            url = media_utils.b64_url(data, mime)
            if media_utils.is_blocked(self.store, url):
                return None  # 平台判过敏感的图，别再送第二次
            return {"type": "image_url", "image_url": {"url": url}}
        except Exception:
            return None

    def _format_message(self, msg: dict, attached: bool = False) -> str:
        dt = timeutil.parse_iso(msg.get("created_at"))
        clock = dt.strftime("%H:%M") if dt else "--:--"
        nickname = msg.get("user_nickname") or f"用户{msg.get('user_id')}"
        content = face_utils.render((msg.get("content") or "").strip())
        media_type = msg.get("media_type") or "text"
        marker = ""
        if media_type == "image":
            marker = "（图片）"
        elif media_type == "video":
            marker = "（视频）"
        elif media_type == "voice":
            # 语音在历史里统一成 <voice>…</voice>（不分你我），和模型自己要输出的格式完全一致：
            # 入站那条入库时被加过「（语音）」前缀，先剥掉再包标签，避免「（语音）…（语音）」双重标记。
            marker = ""
            spoken = content[len(media_utils.VOICE_PREFIX):].strip() if content.startswith(media_utils.VOICE_PREFIX) else content
            if spoken and not media_utils.is_media_label(spoken):
                content = f"<voice>{spoken}</voice>"
        # 整条消息就是一个 QQ 表情标签、且图/音频已经附上时，不再补标记——
        # 标签本身是 QQ 的表情编码，附件就是那个表情，两处都标反而重复。
        if attached and media_utils.FACE_RE.fullmatch(content):
            marker = ""
        # 入库时补的占位文字（（发来一张图））本身已经说明了类型，别再叠一个 marker
        if media_utils.is_media_label(content):
            marker = ""
            # 附件真的附上了就别再念一遍占位，否则同一条消息里出现两次「图片」
            if attached:
                content = ""
        if msg.get("role") == "assistant":
            # 助手的历史行不加 "[时间] [回复给 X]：" 前缀：模型会照着历史行复读这个格式，
            # 把前缀塞进真正发出去的消息里。历史里只留它会说出口的正文，等于每行都是示范。
            body = f"{content}{marker}"
            return body
        body = f"{content}{marker}"
        return f"[{clock}] {nickname}：{body}" if body else ""

    # ---------------- 上次聊天 ----------------
    async def _last_chat_at(
        self,
        cid: str,
        logical: str,
        exclude_msg_id: str | None,
        messages: list[dict],
        user_id: str | None = None,
    ):
        """上一条消息的时间：先今天（排掉当轮这句），再往前翻最近有流水的几天。"""
        for msg in reversed(messages):
            if exclude_msg_id and msg.get("id") == exclude_msg_id:
                continue
            dt = timeutil.parse_iso(msg.get("created_at"))
            if dt:
                return dt
        try:
            dates = [d for d in await self.store.list_dates(cid) if d < logical]
        except Exception:
            return None
        for day in dates[:10]:
            try:
                earlier = await self.store.messages(cid, day, user_id=user_id)
            except Exception:
                continue
            for msg in reversed(earlier):
                dt = timeutil.parse_iso(msg.get("created_at"))
                if dt:
                    return dt
        return None

    def _last_chat_line(self, last_at) -> str:
        if last_at is None:
            return "距离上次聊天：没有记录（这是你们第一次聊天）"
        now = timeutil.now()
        return (
            f"距离上次聊天：{timeutil.human_gap(now - last_at)}前"
            f"（上次说话 {timeutil.human_when(last_at, now)}）"
        )

    # ---------------- 压缩 ----------------
    async def _compose_tail(
        self,
        cid: str,
        char: dict,
        user: dict,
        text: str,
        last_at=None,
    ) -> tuple[str, list[dict]]:
        dt = timeutil.now()
        parts = [
            f"现在时间：{timeutil.human_day(dt)} {timeutil.clock(dt)}",
            self._last_chat_line(last_at),
            f"正在回复：【{user.get('nickname') or '对方'}】",
            f"这是你和【{user.get('nickname') or '对方'}】的私人单聊；不要提及、复述或暗示"
            f"你和其他人的聊天内容。",
        ]
        # 待办承诺放在“距离上次聊天”下面，先于相关记忆和本轮发言
        pending = await self._pending_promises_block(cid, str(user.get("id") or ""))
        if pending:
            parts.insert(2, pending)
        recall_parts: list[dict] = []
        if self.memory is not None and self._flag("recall_enabled"):
            block, recall_parts = await self.memory.recall_block(
                cid, text, str(user.get("id") or ""))
            if block:
                parts.append(block)
        parts.append(
            "<user_speech>\n"
            f"{_escape_speech(face_utils.render(text))}\n"
            "</user_speech>"
        )
        return "\n\n".join(parts), recall_parts

    async def _pending_promises_block(self, cid: str, user_id: str = "") -> str:
        """待办型承诺拼在最新 user 消息里，每轮都提醒一次。"""
        if self.memory is None:
            return ""
        try:
            promises = self.memory.mem(cid).get_pending_promises(user_id)
        except Exception:
            log.warning("待办承诺读取失败(cid=%s)", cid, exc_info=True)
            return ""
        lines: list[str] = []
        for p in promises:
            content = " ".join(str(p.get("content") or "").split())
            if not content:
                continue
            due = (p.get("due_date") or "").strip()
            lines.append(f"- {content}{f'（截止 {due}）' if due else ''}")
        if not lines:
            return ""
        return "\n".join(["【待办承诺】", *lines])

    # ---------------- 心跳脉冲 ----------------
    async def _compose_pulse_tail(self, cid: str, char: dict, user: dict, pulse: dict, last_at=None) -> str:
        dt = timeutil.now()
        if last_at is not None:
            gap = f"（{timeutil.human_gap(dt - last_at)}前）"
            last_line = f"你们上次说话：{timeutil.human_when(last_at, dt)}{gap}"
        else:
            last_line = f"你们上次说话：{pulse.get('last_interaction') or '记不清了'}"
        lines = [
            f"现在时间：{timeutil.human_day(dt)} {timeutil.clock(dt)}",
            f"你想到的人：【{user.get('nickname') or '对方'}】",
            last_line,
        ]
        if pulse.get("selected_by_self"):
            lines.append(
                f"你刚刚决定主动找【{user.get('nickname') or '对方'}】聊两句，"
                f"顺着这个念头自然开口；如果确实没话说，也可以继续 <skip/>。")
        pending = await self._pending_promises_block(cid, str(user.get("id") or ""))
        if pending:
            lines.append(pending)
        lines.append("现在没有人给你发消息。判断要不要主动开口。")
        return "\n\n".join(lines)

    # ---------------- 规范化 ----------------
    @staticmethod
    def _normalize(contents: list[dict]) -> list[dict]:
        out: list[dict] = []
        for item in contents:
            role = item.get("role")
            content = list(item.get("content") or [])
            if not content:
                continue
            if out and out[-1].get("role") == role:
                out[-1]["content"].extend(content)
            else:
                out.append({"role": role, "content": content})
        if not out or out[0].get("role") != "user":
            out.insert(0, {"role": "user", "content": [{"type": "text", "text": "[今日开启]"}]})
        return out
