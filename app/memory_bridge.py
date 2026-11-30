# -*- coding: utf-8 -*-
"""把 memory 包接进对话流程：结算时打分入库、复评、每日精炼、两种读取。"""
from __future__ import annotations

import asyncio
import base64
import copy
import logging
import os
import re
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import httpx

from .chat.llm_router import LLMClient

from memory import (
    Memory,
    bucket_of,
    build_rescore_messages,
    build_score_messages,
    format_block,
    format_l2_block,
    parse_rescore,
    parse_score,
)
from memory.stereotype import format_stereotype_block, update_user_stereotype

from . import prompts, timeutil
from .qq import media as media_utils
from .qq.media import data_url

log = logging.getLogger("memory")

# 向量嵌入：百炼原生多模态接口（图文同一空间）。不是 OpenAI 兼容的 /embeddings。
EMBED_URL = "https://dashscope.aliyuncs.com/api/v1/services/embeddings/multimodal-embedding/multimodal-embedding"
EMBED_MODEL = "qwen3-vl-embedding"
EMBED_DIMS = 1024  # 必须与 memory.cfg.dims 一致，否则 dialogs.vec 解出来是乱的

# 重排：qwen3-vl-rerank，和 embedding 共用同一把 DashScope key
RERANK_URL = "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
RERANK_MODEL = "qwen3-vl-rerank"

# L2 重排只在“当前句确实有指代”时补上下文；自包含查询带上下文会被历史带偏
_L2_CONTEXT_RE = re.compile(
    r"[这那哪谁啥他她它]|上次|上回|之前|刚才|以前|记得|提过|说过|那次|那个|这个")


async def embed_content(cfg: dict, item: dict, timeout: float = 25) -> list[float]:
    """调百炼多模态接口，item 形如 {"text": ...} 或 {"image": "data:image/jpeg;base64,..."}。"""
    key = (cfg.get("embedding_api_key") or "").strip()
    if not key:
        return []
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            resp = await client.post(
                EMBED_URL,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={
                    "model": cfg.get("embedding_model") or EMBED_MODEL,
                    "input": {"contents": [item]},
                    "parameters": {"dimension": EMBED_DIMS, "auto_truncation": True},
                },
            )
            if resp.status_code != 200:
                # 服务端的原话比 httpx 的 "400 Bad Request" 有用得多
                log.warning("embedding 失败（%s）: HTTP %s %s",
                            list(item)[0], resp.status_code, resp.text[:220])
                return []
            return resp.json()["output"]["embeddings"][0]["embedding"]
    except Exception as exc:
        log.warning("embedding 失败（%s）: %s", list(item)[0], str(exc)[:160])
        return []



class MemoryBridge:
    def __init__(self, store, cfg_getter, llm, consolidate_llm=None,
                 consolidate_cfg_getter=None, memory_dir: Path | None = None):
        self.store = store
        self._cfg = cfg_getter
        self.llm = llm
        self.consolidate_llm = consolidate_llm or llm
        self._consolidate_cfg = consolidate_cfg_getter
        self._cache: dict[str, Memory] = {}
        # 跟着数据目录走：默认 <app>/data → <app>/memory/data（与旧行为一致）；
        # 自定义 --data 时：如果目录本身叫 data 就放它旁边的 memory/data，
        # 否则放在它内部的 memory/data，避免写到工作区根目录。
        if memory_dir:
            mem_root = Path(memory_dir)
        else:
            base = Path(store.data_dir)
            mem_root = (base.parent / "memory" / "data"
                        if base.name.lower() == "data"
                        else base / "memory" / "data")
        self.memory_dir = mem_root.resolve()

    def mem(self, cid: str) -> Memory:
        cid = str(cid)
        if cid not in self._cache:
            # 必须 resolve 成绝对路径：memory 包会把**相对路径**按自己的目录解析，
            # 传相对路径会静默新建一个空库（踩过一次，排查半天）。
            path = (self.memory_dir / f"{cid}.db").resolve()
            mem = Memory(db_path=path, character=cid, embed=self._embed,
                         chat=self._chat_rewrite, rerank=self._rerank)
            recall_cfg = (self._cfg().get("memory") or {})
            mem.cfg.recall_max_items = int(recall_cfg.get("recall_max_items", 3))
            mem.cfg.recall_budget_tokens = int(recall_cfg.get("recall_budget_tokens", 450))
            mem.cfg.recall_max_chars = int(recall_cfg.get("recall_max_chars", 80))
            mem.cfg.recall_min_rel = float(recall_cfg.get("recall_min_rel", 0.3))
            mem.cfg.rerank_top = int(recall_cfg.get("rerank_top", 120))
            mem.cfg.l2_max_active = int(recall_cfg.get("l2_max_active", 100))
            mem.cfg.l2_max_items = int(recall_cfg.get("l2_max_items", 2))
            mem.cfg.l2_min_rel = float(recall_cfg.get("l2_min_rel", 0.8))
            mem.cfg.l2_context_turns = int(recall_cfg.get("l2_context_turns", 2))
            if ((self._cfg().get("llm") or {}).get("embedding_api_key") or "").strip():
                mem.cfg.rerank_enabled = True
            self._cache[cid] = mem
        return self._cache[cid]

    def checkpoint(self, cid: str) -> None:
        mem = self._cache.get(str(cid))
        if mem is not None:
            try:
                mem.checkpoint()
            except Exception:
                log.warning("记忆库 checkpoint 失败 cid=%s", cid, exc_info=True)

    def close_memory(self, cid: str) -> None:
        """关掉并移除某角色的 Memory 实例（删角色/备份前用）。"""
        mem = self._cache.pop(str(cid), None)
        if mem is not None:
            try:
                mem.close()
            except Exception:
                log.warning("关闭记忆库失败 cid=%s", cid, exc_info=True)

    def close_all(self) -> None:
        for cid in list(self._cache):
            self.close_memory(cid)

    async def _chat_rewrite(self, system: str, prompt: str) -> str:
        return await self.llm.complete(system, prompt, max_output=220, temperature=0.2)

    async def _consolidate_complete(self, system: str, prompt: str) -> str:
        """每日精炼用：独立的大模型配置，显式传高输出预算，不吃 complete() 的 1024 默认值。

        深度思考模型偶尔会只吐 thinking、正文为空（实测过一次）；空文本不值得直接
        让整天的结算失败，这里立刻重试一次，仍为空才交给上层记 failed。
        """
        cfg: dict = {}
        if self._consolidate_cfg is not None:
            try:
                cfg = self._consolidate_cfg() or {}
            except Exception:
                log.warning("读取精炼模型配置失败，按默认预算继续", exc_info=True)
        temperature = cfg.get("temperature")
        max_output = int(cfg.get("max_output_tokens") or 16384)
        temperature = 0.3 if temperature is None else float(temperature)
        for attempt in (1, 2):
            raw = await self.consolidate_llm.complete(
                system, prompt, max_output=max_output, temperature=temperature)
            if (raw or "").strip():
                return raw
            log.warning("精炼模型返回空正文（第 %d 次）", attempt)

        # qwen4-max 开 thinking 时偶尔会对敏感内容只吐思考、正文为空；
        # 自动退回无思考模式再试一次，避免整天的精炼白跑。
        extra = cfg.get("extra_body") or {}
        if isinstance(extra, dict) and extra.get("enable_thinking"):
            fallback_cfg = copy.deepcopy(cfg)
            fallback_cfg["extra_body"] = {**extra, "enable_thinking": False}
            fallback = LLMClient(lambda: {"llm": fallback_cfg})
            raw = await fallback.complete(
                system, prompt, max_output=max_output, temperature=temperature)
            if (raw or "").strip():
                log.warning("精炼开思考返回空正文，已自动退回无思考模式")
                return raw
            log.warning("精炼退回无思考模式后仍为空")
        return ""

    async def _rerank(self, query: str, docs: list[dict]) -> list[float]:
        """qwen3-vl-rerank：文本和图片混在一批文档里一起打分。

        docs 元素形如 {"text": ...} 或 {"image": "data:image/jpeg;base64,..."}。
        注意：返回的分数只在**本次请求内**可比，不能跨请求比较。
        """
        cfg = self._cfg().get("llm") or {}
        key = (cfg.get("embedding_api_key") or "").strip()
        if not key or not docs:
            return []
        body = {
            "model": cfg.get("rerank_model") or RERANK_MODEL,
            "input": {"query": {"text": query[:4000]}, "documents": docs},
            "parameters": {"top_n": len(docs), "return_documents": False},
        }
        try:
            async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
                resp = await client.post(
                    RERANK_URL,
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                    json=body,
                )
            if resp.status_code != 200:
                log.warning("重排接口失败: HTTP %s | docs=%d | %s",
                            resp.status_code, len(docs), resp.text[:240])
                return []
            data = resp.json()
        except Exception as exc:
            log.warning("重排接口失败: %s: %s", type(exc).__name__, str(exc)[:200])
            return []
        scores = [0.0] * len(docs)
        for item in (data.get("output") or {}).get("results") or []:
            idx = item.get("index")
            if isinstance(idx, int) and 0 <= idx < len(scores):
                scores[idx] = float(item.get("relevance_score") or 0.0)
        return scores

    async def _embed(self, text: str):
        """文本向量：qwen3-vl-embedding（图文同一空间）。"""
        return await embed_content(self._cfg().get("llm") or {}, {"text": text[:2000]})

    # ---------------- 附件（多模态） ----------------
    async def add_attachment(self, cid: str, *, msg_id: str, day: str, kind: str,
                             mime: str, data: bytes, meta: dict | None = None,
                             happened_at: str = "", caption: str = "",
                             user_id: str = "") -> None:
        """把附件以 base64 存进记忆库，图片同时排队算图向量。"""
        if not (msg_id and data):
            return
        mem = self.mem(cid)
        b64 = base64.b64encode(data).decode()
        try:
            mem.add_attachment(msg_id=msg_id, day=day, kind=kind, mime=mime, data_b64=b64,
                               happened_at=happened_at, meta=meta, caption=caption,
                               user_id=user_id)
        except Exception:
            log.warning("附件入库失败 msg=%s kind=%s", msg_id, kind, exc_info=True)
            return
        log.info("附件入库 %s %s %dKB", kind, msg_id, len(data) // 1024)
        # 语音没有"音频向量"（服务端不收音频），但有转写文字 → 用文字向量让它可检索
        if kind == "voice":
            if caption.strip():
                asyncio.create_task(self._caption_vector(cid, msg_id, caption))
            return
        # 图片 / 视频：直接编码本体
        asyncio.create_task(self._attach_vector(cid, msg_id, b64, mime, kind))

    async def _caption_vector(self, cid: str, msg_id: str, caption: str) -> None:
        """语音转写：把文字编码成向量，挂在这个附件上（kind=voice）。"""
        vec = await embed_content(self._cfg().get("llm") or {}, {"text": caption[:2000]})
        if not vec:
            return
        try:
            self.mem(cid).set_attachment_vec(msg_id, vec)
            log.info("语音转写向量已写 msg=%s（%d 维）", msg_id, len(vec))
        except Exception:
            log.warning("语音向量写入失败 msg=%s", msg_id, exc_info=True)

    async def _attach_vector(self, cid: str, msg_id: str, b64: str, mime: str, kind: str = "image") -> None:
        """
        - image：整张图直接算，几百毫秒
        - video：接口要求 24KB~50MB；视频按帧算 token，10 秒约 780 token，慢一些
        """
        size = len(b64) * 3 // 4
        if kind == "video" and not (24 * 1024 <= size <= 50 * 1000 * 1024):
            log.info("视频 %s 大小 %.1fMB 超出向量接口限制，跳过向量", msg_id, size / 1048576)
            return
        vec = await embed_content(
            self._cfg().get("llm") or {},
            {kind: data_url(mime, b64)},
            timeout=180 if kind == "video" else 30,
        )
        if not vec:
            return
        try:
            self.mem(cid).set_attachment_vec(msg_id, vec)
            log.info("%s向量已写 msg=%s（%d 维）", kind, msg_id, len(vec))
        except Exception:
            log.warning("%s向量写入失败 msg=%s", kind, msg_id, exc_info=True)

    def attachment_stats(self, cid: str) -> dict:
        try:
            return self.mem(cid).attachment_stats()
        except Exception:
            return {"count": 0, "b64_chars": 0, "with_vec": 0, "kinds": {}}

    # ---------------- 读取 ----------------
    async def _user_name(self, cid: str, user_id: str) -> str:
        if not user_id:
            return "对方"
        try:
            known = await self._known_names(cid)
        except Exception:
            known = {}
        return (known.get(str(user_id)) or "").strip() or "对方"

    async def _render_old_prompt(self, cid: str, user_id: str = "") -> str:
        try:
            mem = self.mem(cid)
        except Exception:
            log.exception("长期记忆读取失败(cid=%s)", cid)
            return ""
        stereotype_block = ""
        if user_id:
            try:
                state = mem.get_stereotype(user_id)
                stereotype_block = format_stereotype_block(
                    await self._user_name(cid, user_id),
                    state.get("stereotype_text") or "",
                )
            except Exception:
                log.warning("刻板印象读取失败(cid=%s user=%s)", cid, user_id, exc_info=True)
        try:
            l1 = (mem.get_l1_profile(user_id) or "").strip()
        except Exception:
            log.exception("L1 记忆读取失败(cid=%s)", cid)
            l1 = ""
        try:
            summaries = [
                {"day": s.get("day"), "content": " ".join(str(s.get("content") or "").split())}
                for s in mem.get_recent_summaries(3, user_id)
                if str(s.get("content") or "").strip()
            ]
        except Exception:
            log.exception("最近日记读取失败(cid=%s)", cid)
            summaries = []
        try:
            vows = mem.get_relationship_vows(user_id)
        except Exception:
            log.exception("关系型誓言读取失败(cid=%s)", cid)
            vows = []
        try:
            items = await mem.recall_old(max_items=100, user_id=user_id)
        except Exception:
            log.exception("旧桶记忆读取失败(cid=%s)", cid)
            items = []
        if not items and not l1 and not summaries and not vows and not stereotype_block:
            return ""

        lines: list[str] = []
        # 顺序固定：主观刻板印象 → L1 → 最近日记 → 关系誓言 → 旧桶对话
        if stereotype_block:
            lines.extend([stereotype_block, ""])
        if l1:
            lines.extend(["## L1记忆", l1, ""])
        if summaries:
            lines.append("## 最近三天日记")
            for s in summaries:
                lines.append(f"- {s['day']}：{s['content']}")
            lines.append("")
        # 关系型誓言长期有效，不参与分桶
        if vows:
            lines.append("## 关系型誓言")
            for v in vows:
                content = " ".join(str(v.get("content") or "").split())
                if content:
                    lines.append(f"- {content}")
            lines.append("")
        if items:
            groups: dict[int, list[dict]] = {}
            for item in items:
                key = bucket_of(int(item.get("age") or 0), mem.cfg.recent_bands)
                groups.setdefault(key, []).append(item)
            lines.append("## 你记得的对话内容")
            for key in sorted(groups):
                lines.append("")
                lines.append(f"### {mem.cfg.recent_bands[key].label}")
                for item in sorted(groups[key], key=lambda x: -(x.get("b") or 0)):
                    when = (item.get("happened_at") or "").strip()
                    if len(when) >= 16 and when[10] == "T":
                        when = when[:16].replace("T", " ")
                    who = (item.get("user_name") or "他").strip() or "他"
                    me = (item.get("assistant_name") or "我").strip() or "我"
                    user_text = " ".join(str(item.get("user_text") or "").split())
                    reply_text = " ".join(str(item.get("reply_text") or "").split())
                    if not user_text:
                        continue
                    lines.append(f"- {f'[{when}] ' if when else ''}{who}：{user_text}")
                    if reply_text:
                        lines.append(f"  {me}：{reply_text}")
        return "\n".join(lines).rstrip()

    def _old_prompt_path(self, cid: str, user_id: str = "", day: str = "") -> Path:
        # 按用户分目录：char_<id>/memory_prompt/user_<uid>/<day>.md
        safe = "".join(ch for ch in str(user_id or "") if ch.isalnum() or ch in "-_") or "0"
        return (Path(self.store.data_dir) / "store" / f"char_{cid}" / "memory_prompt"
                / f"user_{safe}" / f"{day}.md")

    async def build_old_prompt(self, cid: str, day: str | None = None,
                              user_id: str = "") -> str:
        day = day or timeutil.logical_date()
        text = await self._render_old_prompt(cid, user_id)
        path = self._old_prompt_path(cid, user_id, day)
        if not text:
            path.unlink(missing_ok=True)
            return ""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(text + "\n", encoding="utf-8", newline="\n")
        os.replace(tmp, path)
        return text

    async def old_prompt(self, cid: str, user_id: str = "") -> str:
        day = timeutil.logical_date()
        path = self._old_prompt_path(cid, user_id, day)
        if path.is_file():
            try:
                return path.read_text("utf-8").strip()
            except Exception:
                log.exception("长期记忆快照读取失败(cid=%s)", cid)
        return (await self.build_old_prompt(cid, day, user_id)).strip()

    async def rebuild_snapshots(self, cid: str, day: str | None = None) -> int:
        """结算后为当天有对话的每个用户重建长期记忆快照。"""
        day = day or timeutil.logical_date()
        profiles = await self._user_profiles(cid, day)
        known = await self._known_names(cid)
        for uid in self.mem(cid).day_user_ids(day):
            profiles.setdefault(uid, known.get(uid) or "用户")
        built = 0
        for uid in profiles:
            try:
                await self.build_old_prompt(cid, timeutil.logical_date(), uid)
                built += 1
            except Exception:
                log.warning("生成记忆快照失败 cid=%s user=%s", cid, uid, exc_info=True)
        return built

    # ---------------- 主观刻板印象 ----------------
    def _stereotype_cfg(self) -> tuple[bool, int]:
        cfg = self._cfg().get("memory") or {}
        enabled = bool(cfg.get("stereotype_enabled", True))
        try:
            min_turns = max(1, int(cfg.get("stereotype_min_turns", 10)))
        except (TypeError, ValueError):
            min_turns = 10
        return enabled, min_turns

    @staticmethod
    def _character_persona(char: dict) -> str:
        """取角色人设摘要：前 600 字，避免把整篇人设塞进刻板印象 prompt。"""
        cid = str(char.get("id") or "")
        try:
            text = prompts.char_system(cid, char.get("name") or "")
        except Exception:
            log.warning("读取角色人设失败 cid=%s", cid, exc_info=True)
            text = ""
        text = (text or "").strip()
        if len(text) > 600:
            text = text[:600].rstrip() + "…"
        return text or (char.get("name") or "角色")

    async def update_stereotypes_for_day(self, char: dict, day: str,
                                         user_ids: list[str] | None = None) -> dict:
        """04:00 结算时按用户增量更新主观刻板印象（单用户失败不影响其他人）。"""
        enabled, min_turns = self._stereotype_cfg()
        cid = str(char["id"])
        if not enabled:
            return {"enabled": False, "reason": "disabled", "users": 0,
                    "updated": 0, "results": []}

        if user_ids is None:
            profiles = await self._user_profiles(cid, day)
            known = await self._known_names(cid)
            for uid in self.mem(cid).day_user_ids(day):
                profiles.setdefault(uid, known.get(uid) or "用户")
            user_ids = list(profiles)
        names = await self._known_names(cid)
        persona = self._character_persona(char)
        character_name = (char.get("name") or "角色").strip() or "角色"

        results: list[dict] = []
        seen: set[str] = set()
        for raw_uid in user_ids or []:
            uid = str(raw_uid or "").strip()
            if not uid or uid in seen:
                continue
            seen.add(uid)
            user_name = (names.get(uid) or "用户").strip() or "用户"
            try:
                res = await update_user_stereotype(
                    self.mem(cid), self.consolidate_llm,
                    user_id=uid, user_name=user_name,
                    character_name=character_name, character_persona=persona,
                    min_new_turns=min_turns,
                )
            except Exception:
                log.warning("刻板印象更新失败 cid=%s user=%s（游标未推进，次日重试）",
                            cid, uid, exc_info=True)
                res = {"updated": False, "reason": "error"}
            result = {"user_id": uid, "user_name": user_name, **res}
            results.append(result)
            log.info("刻板印象 %s cid=%s user=%s",
                     "已更新" if res.get("updated") else "跳过",
                     cid, uid)
        return {
            "enabled": True,
            "min_turns": min_turns,
            "users": len(results),
            "updated": sum(1 for r in results if r.get("updated")),
            "results": results,
        }

    async def update_stereotype_for_user(self, cid: str, user_id: str,
                                         force: bool = False) -> dict:
        """控制台手动触发：force=True 时把阈值降到 1（仍要求有新对话）。"""
        uid = str(user_id or "").strip()
        if not uid:
            return {"updated": False, "reason": "no_user_id"}
        char = await self.store.character(cid)
        if not char:
            return {"updated": False, "reason": "no_character"}
        enabled, min_turns = self._stereotype_cfg()
        if not enabled:
            return {"updated": False, "reason": "disabled"}
        names = await self._known_names(cid)
        res = await update_user_stereotype(
            self.mem(cid), self.consolidate_llm,
            user_id=uid,
            user_name=(names.get(uid) or "用户"),
            character_name=(char.get("name") or "角色"),
            character_persona=self._character_persona(char),
            min_new_turns=1 if force else min_turns,
        )
        return {"user_id": uid, "user_name": names.get(uid) or "用户", **res}

    async def _l2_live_context(self, cid: str, query: str, turns: int,
                               user_id: str = "") -> str:
        """给 L2 重排取的“当天最近 N 轮”：直接从聊天实时存储读，不等 memory 结算。

        memory 自己的 dialogs 是凌晨批量写入前一天的，白天聊天时当天是空的，
        所以这里必须由宿主把实时上下文递过去。只取当前用户的消息，避免串台。
        """
        if turns <= 0:
            return ""
        # 自包含查询（“今天天气”“我的早八”）不要上下文：
        # rerank 会把最近对话里的词也当成 query，容易把无关 L2 拉到高分。
        if not _L2_CONTEXT_RE.search(query or ""):
            return ""
        try:
            messages = await self.store.messages(
                cid, timeutil.logical_date(), user_id=str(user_id or ""))
            char = await self.store.character(cid) or {}
        except Exception:
            log.warning("L2 上下文读取失败(cid=%s)", cid, exc_info=True)
            return ""
        assistant_name = (char.get("name") or "我").strip() or "我"
        clean = [
            m for m in messages
            if not m.get("is_synthetic")
            and m.get("role") in ("user", "assistant")
            and (m.get("content") or "").strip()
        ]
        # 当前这句通常已经落进 store 了；把它排除，只带它之前的最近 N 轮
        current = (query or "").strip()
        if clean and clean[-1].get("role") == "user" \
                and (clean[-1].get("content") or "").strip() == current:
            clean = clean[:-1]

        picked: list[dict] = []
        user_turns = 0
        for msg in reversed(clean):
            picked.append(msg)
            if msg.get("role") == "user":
                user_turns += 1
                if user_turns >= turns:
                    break
        picked.reverse()

        lines: list[str] = []
        for msg in picked:
            text = " ".join(str(msg.get("content") or "").split())
            if not text:
                continue
            if msg.get("role") == "user":
                who = (msg.get("user_nickname") or "").strip() or "他"
            else:
                who = assistant_name
            lines.append(f"{who}：{text}")
        return "\n".join(lines)

    async def recall_details_full(self, cid: str, query: str,
                                  user_id: str = "") -> tuple[list[dict], list[dict], str, list[dict]]:
        """召回完整结果：(语义条目, L2 条目, 拼好的记忆块, 多模态 part)。

        聊天只需要前三个里的第 1/3/4 项，走 recall_details()；
        控制台召回测试要单独展示 L2 分条结果，用这个方法。
        """
        uid = str(user_id or "")
        try:
            mem = self.mem(cid)
            recent = list(reversed(mem.list(mem.cfg.rewrite_context_turns, uid)))
            context = "\n".join(f"他：{r['user_text']}\n我：{r['reply_text']}" for r in recent)
            items = await mem.recall(query or "", context=context, user_id=uid)
            deduped = self._dedupe_labels(items)
            text = format_block(deduped, "相关记忆：") or "相关记忆：\n（暂无）"
            parts = self._recalled_image_parts(mem, items)
            l2_rows: list[dict] = []
            try:
                turns = max(0, int(getattr(mem.cfg, "l2_context_turns", 2)))
                l2_context = await self._l2_live_context(cid, query or "", turns, uid)
                l2_rows = await mem.recall_l2(query or "", context=l2_context, user_id=uid)
                l2_text = format_l2_block(l2_rows)
            except Exception:
                log.warning("L2 召回失败(cid=%s)", cid, exc_info=True)
                l2_rows, l2_text = [], ""
            if l2_text:
                text = f"{text}\n\n{l2_text}"
            return deduped, l2_rows, text, parts
        except Exception:
            log.exception("语义召回失败(cid=%s)", cid)
            return [], [], "相关记忆：\n（暂无）", []

    async def recall_details(self, cid: str, query: str,
                             user_id: str = "") -> tuple[list[dict], str, list[dict]]:
        """聊天侧用：返回 (条目, 拼好的记忆块, 多模态 part)。

        聊天拼 prompt 和控制台「召回测试」都走这里，保证两条路径完全一致
        （同样的改写上下文、同样的条数/阈值/预算、同样会附召回图）。

        记忆块里包含两块：
        - 相关记忆：原有 recall()，对话轮 / 附件的语义召回；
        - 你想起的相关背景：recall_l2()，L2 事实与偏好的纯重排召回。
        """
        items, _l2_rows, text, parts = await self.recall_details_full(cid, query, user_id)
        return items, text, parts

    async def recall_block(self, cid: str, query: str,
                           user_id: str = "") -> tuple[str, list[dict]]:
        """聊天侧用：只取文本块和附图。"""
        _, text, parts = await self.recall_details(cid, query, user_id)
        return text, parts

    @staticmethod
    def _dedupe_labels(items: list[dict]) -> list[dict]:
        """同一条消息会同时以「对话轮」和「附件」两条候选出现，文字一模一样。

        纯图轮次现在会把「（发来一张图）」写进 dialogs，附件又有同样的标签，
        不去重的话相关记忆里就是两行重复。按 (时间, 文本) 判重，保留对话轮
        （它有回复），图片本身照样由 _recalled_image_parts 附上。
        """
        def key(item: dict) -> tuple[str, str]:
            when = str(item.get("happened_at") or "")[:16].replace("T", " ")
            return when, str(item.get("user_text") or "").strip()

        seen = {key(it) for it in items if not it.get("attachment")}
        return [it for it in items if not it.get("attachment") or key(it) not in seen]

    def _recalled_image_parts(self, mem, items: list[dict]) -> list[dict]:
        """把命中的图片取出来变成 content part；视频/语音不处理。

        max_recalled_images：0 = 关掉，负数 = 不限（上限其实是 recall 返回的条数）。
        """
        cap = int((self._cfg().get("limits") or {}).get("max_recalled_images", 1))
        if cap == 0:
            return []
        unlimited = cap < 0
        parts: list[dict] = []
        for item in items:
            if not unlimited and len(parts) >= cap:
                break
            if item.get("attachment") != "image":
                continue
            msg_id = str(item.get("id") or "")[4:]  # "att:<msg_id>"
            if not msg_id:
                continue
            try:
                row = mem.get_attachment(msg_id)
            except Exception:
                row = None
            if not row or not row.get("b64"):
                continue
            url = data_url(row["mime"], row["b64"])
            if media_utils.is_blocked(self.store, url):
                continue
            parts.append({"type": "image_url", "image_url": {"url": url}})
        return parts

    # ---------------- 写入 ----------------
    async def _known_names(self, cid: str) -> dict[str, str]:
        """user_id → 昵称：users.json 优先，users_meta 兜底。"""
        names: dict[str, str] = {}
        try:
            for meta in self.mem(cid).list_users_meta():
                uid = str(meta.get("user_id") or "")
                if uid:
                    names[uid] = (meta.get("nickname") or "").strip()
        except Exception:
            log.debug("读取 users_meta 失败 cid=%s", cid, exc_info=True)
        try:
            for user in (await self.store.users()).get("users", []):
                uid = str(user.get("id") or "")
                nick = (user.get("nickname") or "").strip()
                if uid and nick:
                    names[uid] = nick
        except Exception:
            log.warning("读取联系人失败 cid=%s", cid, exc_info=True)
        return names

    async def _user_profiles(self, cid: str, day: str) -> dict[str, str]:
        """当天在这个角色身上出现过的 user_id → 昵称。

        只统计"当天确实说过话"的人；users.json / users_meta 仅用来补昵称，
        不能把历史所有用户都拉进当天的精炼。
        """
        profiles: dict[str, str] = {}
        try:
            for m in await self.store.messages(cid, day):
                if m.get("role") != "user":
                    continue
                uid = str(m.get("user_id") or "").strip()
                if not uid:
                    continue
                nick = (m.get("user_nickname") or "").strip()
                if nick:
                    profiles[uid] = nick
                else:
                    profiles.setdefault(uid, "")
        except Exception:
            log.warning("读取当日用户失败 cid=%s day=%s", cid, day, exc_info=True)
        known = await self._known_names(cid)
        for uid, nick in list(profiles.items()):
            if not nick:
                profiles[uid] = known.get(uid) or "用户"
        return {uid: (nick or "用户") for uid, nick in profiles.items() if uid}

    async def consolidate(self, char: dict, day: str) -> dict:
        """把某一天的对话按用户分别精炼成各自的 L1 / 日记 / 承诺 / L2。

        一个角色下可能有多个用户：必须逐个用户跑，绝不能取"当天最后一条消息的昵称"
        当成唯一对象，否则两个人的画像会被揉成一个人。
        """
        cid = str(char.get("id"))
        mem = self.mem(cid)
        profiles = await self._user_profiles(cid, day)
        known = await self._known_names(cid)
        for uid in mem.day_user_ids(day):
            profiles.setdefault(uid, known.get(uid) or "用户")
        if not profiles:
            return {"skipped": True, "reason": "no_users", "per_user": []}

        per_user: list[dict] = []
        for uid, nickname in profiles.items():
            try:
                stats = await mem.consolidate_day(
                    day, self._consolidate_complete, nickname,
                    char.get("name") or "助手", user_id=uid)
            except Exception:
                log.exception("记忆精炼失败 char=%s day=%s user=%s", cid, day, uid)
                per_user.append({"user_id": uid, "state": "failed"})
                continue
            stats["user_id"] = uid
            stats["user_name"] = nickname
            per_user.append(stats)
            log.info(
                "记忆精炼 char=%s day=%s user=%s added=%s updated=%s merged=%s "
                "archived=%s auto=%s promises=%s vows=%s warnings=%s",
                cid, day, uid, stats.get("added"), stats.get("updated"),
                stats.get("merged"), stats.get("archived"), stats.get("auto_archived"),
                stats.get("promises_changed"), stats.get("vows_changed"),
                len(stats.get("warnings") or []),
            )
        ok = [s for s in per_user if s.get("state") != "failed"]
        return {
            "day": day,
            "per_user": per_user,
            "users": len(profiles),
            "skipped": not ok and bool(per_user),
            "reason": "all_failed" if per_user and not ok else "",
            "added": sum(int(s.get("added") or 0) for s in per_user),
            "updated": sum(int(s.get("updated") or 0) for s in per_user),
            "merged": sum(int(s.get("merged") or 0) for s in per_user),
            "archived": sum(int(s.get("archived") or 0) for s in per_user),
        }

    async def settle_day(self, char: dict, day: str, progress: dict | None = None) -> int:
        """结算时把某一天的对话逐条打分并写入记忆库（每条都带真实 user_id）。"""
        cid = str(char.get("id"))
        messages = await self.store.messages(cid, day)
        pairs: list[tuple[dict, dict | None]] = []
        pending = None
        for m in messages:
            if m.get("is_synthetic"):
                continue
            if m.get("role") == "user":
                pending = m
            elif m.get("role") == "assistant" and pending:
                if m.get("send_status") == "ignored":
                    # 主动不回的那轮在流水里有一条 <ignore/> 的 assistant 记录（为了让人设看到自己跳过过），
                    # 但它并不是真的回复，别把 "<ignore/>" 当成 reply_text 写进记忆。
                    pending = None
                    continue
                pairs.append((pending, m))
                pending = None
        if pending:
            pairs.append((pending, None))

        mem = self.mem(cid)
        profiles = await self._user_profiles(cid, day)
        added, total = 0, max(1, len(pairs))
        last_by_user: dict[str, str] = {}
        for i, (u, a) in enumerate(pairs, 1):
            user_text = (u.get("content") or "").strip()
            reply_text = (a.get("content") or "").strip() if a else ""
            if not user_text or not reply_text:
                continue
            uid = str(u.get("user_id") or "").strip()
            nickname = (u.get("user_nickname") or profiles.get(uid) or "用户").strip()
            user = {"id": uid, "nickname": nickname}
            try:
                score = await self._score_turn(char, user, user_text, reply_text)
            except Exception:
                log.warning("打分失败，按 0.5 入库")
                score = 0.5
            ok = await mem.add(user_text, reply_text, day, score,
                               ts=u.get("created_at"),
                               user_name=nickname,
                               assistant_name=char.get("name") or "",
                               user_id=uid)
            added += 1 if ok else 0
            if uid:
                last_by_user[uid] = nickname
            if progress is not None:
                progress.update({"step": "写记忆", "percent": 20 + int(40 * i / total),
                                 "message": f"{i}/{total}"})
        for uid, nickname in last_by_user.items():
            await self._rescore_recent(char, {"id": uid, "nickname": nickname}, uid)
        return added

    async def _score_turn(self, char: dict, user: dict, user_text: str, reply_text: str) -> float:
        mem = self.mem(str(char.get("id")))
        uid = str(user.get("id") or "")
        recent = list(reversed(mem.list(mem.cfg.score_context_turns, uid)))
        context = "\n".join(f"他：{r['user_text']}\n我：{r['reply_text']}" for r in recent)
        messages = build_score_messages(
            context=context,
            target=f"他：{user_text}\n我：{reply_text}",
                        speaker=user.get("nickname") or "对方",
        )
        raw = await self.llm.complete(messages[0]["content"], messages[1]["content"],
                                      max_output=64, temperature=0.2)
        return parse_score(raw)

    async def _rescore_recent(self, char: dict, user: dict, user_id: str = "") -> None:
        cid = str(char.get("id"))
        uid = str(user_id or user.get("id") or "")
        try:
            mem = self.mem(cid)
            rows = list(reversed(mem.list(mem.cfg.rescore_turns, uid)))
            if len(rows) < 2:
                return
            lines = []
            for i, r in enumerate(rows, 1):
                lines.append(f"{i}. 上次={r['importance']:.1f} {r['happened_at']} "
                             f"他：{r['user_text']}｜我：{r['reply_text']}")
            messages = build_rescore_messages(
                turns="\n".join(lines),
                speaker=user.get("nickname") or "对方",
            )
            raw = await self.llm.complete(messages[0]["content"], messages[1]["content"],
                                          max_output=128, temperature=0.2)
            picked = parse_rescore(raw)
            for idx in picked:
                if not 1 <= idx <= len(rows):
                    continue
                row = rows[idx - 1]
                others = [x for j, x in enumerate(rows, 1) if j != idx]
                context = "\n".join(f"他：{x['user_text']}\n我：{x['reply_text']}" for x in others)
                msgs = build_score_messages(
                    context=context,
                    target=f"他：{row['user_text']}\n我：{row['reply_text']}",
                                        speaker=user.get("nickname") or "对方",
                )
                new_raw = await self.llm.complete(msgs[0]["content"], msgs[1]["content"],
                                                  max_output=8, temperature=0.2)
                self.mem(cid).set_score(row["id"], parse_score(new_raw))
            if picked:
                log.info("复评重打 %s 轮：%s", cid, picked)
        except Exception:
            log.exception("复评失败(cid=%s)", cid)
