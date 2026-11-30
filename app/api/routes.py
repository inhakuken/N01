"""REST API 与 SSE。

鉴权：X-Console-Token（或 ?token= / 一次性 ?ticket=，供 EventSource 与 <img>/<audio> 使用）
"""
from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import logging
import secrets
import shutil
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse

from .. import prompts, timeutil
from ..chat import budget as budget_mod
from ..qq import media as media_utils
from ..qq import silk

log = logging.getLogger("api")

router = APIRouter(prefix="/api")

TICKETS: dict[str, float] = {}
TICKET_TTL = 60


def _ctx(request: Request):
    return request.app.state.ctx


def _auth(request: Request) -> None:
    return  # 已移除控制台令牌校验


async def _json(request: Request) -> dict:
    try:
        return await request.json()
    except Exception:
        return {}


def _ok(data: Any = None) -> dict:
    return {"ok": True, "data": data}


def _find_user(users: dict, uid: str) -> dict:
    for user in users.get("users") or []:
        if str(user.get("id")) == uid:
            return user
    raise HTTPException(404, "联系人不存在")


def _prompt_text(cid: str, name: str = "") -> str:
    try:
        return prompts.char_prompt(cid, name)
    except Exception:
        return ""


def _prompt_system(cid: str, name: str = "") -> str:
    try:
        return prompts.char_system(cid, name)
    except Exception:
        return ""


def _with_prompt(char: dict) -> dict:
    out = dict(char)
    out["system_prompt"] = _prompt_text(str(char.get("id") or ""), char.get("name") or "")
    return out


def _mask_secret(value: str) -> str:
    return ("*" * 8 + value[-4:]) if value else ""


def _with_qq_bot(char: dict, ctx) -> dict:
    """把角色的 QQ bot 配置（脱敏）和目标网关状态一起给控制台。"""
    cfg = ctx.config.load()
    cid = str(char.get("id") or "")
    bot = ((cfg.get("qq") or {}).get("bots") or {}).get(cid) or {}
    out = dict(char)
    out["qq"] = {
        "enabled": bool(bot.get("enabled", True)),
        "app_id": bot.get("app_id") or "",
        "app_secret": _mask_secret(bot.get("app_secret") or ""),
        "sandbox": bool(bot.get("sandbox")),
        "configured": bool(bot.get("app_id") and bot.get("app_secret")),
        "status": (ctx.gateway_status or {}).get(cid, "disabled"),
    }
    return out


def _with_llm(char: dict, ctx) -> dict:
    """角色级模型覆盖（脱敏）+ 实际生效/全局模型，给角色页展示。"""
    cfg = ctx.config.load()
    llm_cfg = cfg.get("llm") or {}
    cid = str(char.get("id") or "")
    over = (llm_cfg.get("characters") or {}).get(cid) or {}
    effective = ctx.cfg_llm(cid)
    out = dict(char)
    out["llm"] = {
        "provider": over.get("provider") or "",
        "base_url": over.get("base_url") or "",
        "model": over.get("model") or "",
        "api_key": _mask_secret(over.get("api_key") or ""),
        "reasoning_effort": over.get("reasoning_effort") or "",
        "max_output_tokens": over.get("max_output_tokens"),
        "configured": bool(over),
        "effective_model": effective.get("model"),
        "effective_base_url": effective.get("base_url"),
        "global_model": llm_cfg.get("model") or "",
        "global_base_url": llm_cfg.get("base_url") or "",
    }
    return out


def _apply_llm_patch(ctx, cid: str, patch: dict | None) -> bool:
    """把角色页提交的模型字段写进加密配置；空值 = 沿用全局。

    patch 为 None / {} / {"reset": true} 都表示“删除该角色覆盖”，
    由调用方负责清掉 AppCtx 里的 LLMClient 缓存。
    """
    if patch is None:
        patch = {}
    if not isinstance(patch, dict):
        return False
    cfg = ctx.config.load()
    chars = cfg.setdefault("llm", {}).setdefault("characters", {})
    stored = dict(chars.get(str(cid)) or {})
    current = {} if patch.get("reset") else dict(stored)
    before = stored
    if patch.get("reset") or not patch:
        current = {}
    for key in ("provider", "base_url", "model", "reasoning_effort"):
        if key in patch:
            value = str(patch.get(key) or "").strip()
            if value:
                current[key] = value
            else:
                current.pop(key, None)
    for key in ("temperature", "max_output_tokens"):
        if key in patch:
            value = patch.get(key)
            if value in (None, ""):
                current.pop(key, None)
                continue
            try:
                current[key] = float(value) if key == "temperature" else int(value)
            except (TypeError, ValueError):
                pass
    secret = patch.get("api_key")
    if isinstance(secret, str) and secret.strip() and not secret.strip().startswith("********"):
        current["api_key"] = secret.strip()
    if isinstance(patch.get("extra_body"), dict):
        current["extra_body"] = patch["extra_body"]
    if current == before:
        return False
    if current:
        chars[str(cid)] = current
    else:
        chars.pop(str(cid), None)
    ctx.config.save(cfg)
    return True


def _set_char_llm(ctx, cid: str, patch: dict | None) -> bool:
    """写入/清除角色模型覆盖，并同步丢弃该角色的 LLMClient 缓存。"""
    changed = _apply_llm_patch(ctx, cid, patch)
    clearing = patch is None or (
        isinstance(patch, dict) and (not patch or bool(patch.get("reset"))))
    if changed or clearing:
        clear = getattr(ctx, "clear_char_llm", None)
        if callable(clear):
            clear(cid)
    return changed


def _apply_qq_patch(ctx, cid: str, patch: dict) -> bool:
    """把角色页提交的 bot 字段写进加密配置。返回是否真的有改动。"""
    if not isinstance(patch, dict):
        return False
    cfg = ctx.config.load()
    bots = cfg.setdefault("qq", {}).setdefault("bots", {})
    current = dict(bots.get(str(cid)) or {})
    before = dict(current)
    for key in ("enabled", "sandbox"):
        if key in patch:
            current[key] = bool(patch[key])
    if "app_id" in patch:
        current["app_id"] = str(patch.get("app_id") or "").strip()
    secret = patch.get("app_secret")
    if isinstance(secret, str) and secret.strip() and not secret.strip().startswith("********"):
        current["app_secret"] = secret.strip()
    if current == before:
        return False
    bots[str(cid)] = current
    ctx.config.save(cfg)
    return True


# ---------------- 状态 ----------------
@router.get("/health")
async def health(request: Request) -> dict:
    started = time.perf_counter()
    ctx = _ctx(request)
    raw = ctx.config.load()
    effective = ctx.cfg()
    try:
        users = await ctx.store.users()
        bound = sum(1 for u in users["users"] if u.get("is_bound") and u.get("qq_openid"))
    except Exception:
        bound = 0
    try:
        chars = await ctx.store.characters()
        media_db = ctx.memory.attachment_stats(str(chars[0]["id"])) if chars else {}
    except Exception:
        media_db = {}
    cost = time.perf_counter() - started
    if cost > 2.0:
        # health 都能慢成这样，说明后端在别处被堵住了（线程池/循环/磁盘）
        log.warning("health 响应 %.1fs（后端可能被堵住）", cost)
    return {
        "status": "ok",
        "version": ctx.version,
        "demo": ctx.demo,
        "qq": "connected" if ctx.gateway_running else "disconnected",
        # 一角色一 bot：每个角色的连接状态
        "qq_bots": dict(ctx.gateway_status or {}),
        "qq_enabled": bool((raw.get("qq") or {}).get("enabled")),
        # unknown 只代表"主动消息还没被真正试过"，界面不该把它当异常显示
        "proactive_channel": ctx.heartbeat.proactive_channel if ctx.heartbeat else "unknown",
        "channel_message": getattr(ctx.heartbeat, "channel_message", "") if ctx.heartbeat else "",
        "bound_users": bound,
        "media_db": media_db,
        "tts": "ready" if ctx.tts.enabled() else "disabled",
        "silk": silk.backend() or "unavailable",
        "chat_model": f"{raw['llm'].get('provider')}/{raw['llm'].get('model')}",
        "chat_ready": bool((raw["llm"].get("api_key") or "").strip()),
        "chat_effective": effective["llm"].get("provider"),
    }


@router.post("/ticket")
async def make_ticket(request: Request) -> dict:
    _auth(request)
    ticket = "T-" + secrets.token_urlsafe(18)
    TICKETS[ticket] = time.time() + TICKET_TTL
    for key, expires in list(TICKETS.items()):
        if expires < time.time():
            TICKETS.pop(key, None)
    return _ok({"ticket": ticket, "ttl": TICKET_TTL})


@router.get("/events/stream")
async def events(request: Request):
    _auth(request)
    ctx = _ctx(request)
    queue = await ctx.hub.subscribe()

    async def gen():
        try:
            yield "event: hello\ndata: {\"ok\": true}\n\n"
            async for payload in ctx.hub.stream(queue):
                yield payload
        finally:
            await ctx.hub.unsubscribe(queue)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


# ---------------- 诊断 ----------------
@router.get("/characters/{cid}/context-status")
async def context_status(request: Request, cid: str) -> dict:
    _auth(request)
    ctx = _ctx(request)
    logical = request.query_params.get("date") or timeutil.logical_date()
    uid = request.query_params.get("user_id")
    char = await ctx.store.character(cid)
    if not char:
        raise HTTPException(404, "角色不存在")
    messages = await ctx.store.messages(cid, logical, user_id=uid)
    return _ok(
        {
            "logical_date": logical,
            "user_id": uid,
            "message_count": len(messages),
            "biz_budget": budget_mod.business_budget(
                bool(ctx.config.get()["qq"].get("input_notify_enabled", True)),
                bool(ctx.config.get()["qq"].get("input_notify_counts", True)),
            ),
        }
    )


@router.get("/outbox")
async def get_outbox(request: Request) -> dict:
    _auth(request)
    ctx = _ctx(request)
    return _ok(await ctx.store.outbox())


@router.post("/outbox/retry")
async def outbox_retry(request: Request) -> dict:
    _auth(request)
    ctx = _ctx(request)
    result = await ctx.settler.run_all(force=True)
    return _ok(result)


@router.get("/settler/status")
async def settler_status(request: Request) -> dict:
    _auth(request)
    ctx = _ctx(request)
    return _ok(dict(ctx.settler.progress))


@router.post("/settler/run-now")
async def settler_run(request: Request) -> dict:
    _auth(request)
    ctx = _ctx(request)
    body = await _json(request)
    day = body.get("day") or None
    result = await ctx.settler.run_all(day=day, force=bool(body.get("force", True)))
    return _ok(result)


# ---------------- 角色 ----------------
def _char_default(cid: str, name: str) -> dict:
    return {
        "id": cid,
        "name": name,
        "avatar_url": "",
        "bank_id": f"char_{cid}",
        "tts_enabled": False,
        "tts_voice": "XiaoKong",
        "tts_speed": 1.0,
        "heartbeat_enabled": True,
        "heartbeat_interval_minutes": 30,
        "heartbeat_cooldown_minutes": 20,
        "heartbeat_active_start": "07:00",
        "heartbeat_active_end": "23:30",
        "daily_token_budget": 200000,
        "created_at": timeutil.iso(),
    }


@router.get("/characters")
async def list_characters(request: Request) -> dict:
    _auth(request)
    ctx = _ctx(request)
    chars = await ctx.store.characters()
    for char in chars:
        char["today_messages"] = len(await ctx.store.messages(str(char["id"]), timeutil.logical_date()))
    return _ok([_with_llm(_with_qq_bot(_with_prompt(c), ctx), ctx) for c in chars])


@router.post("/characters")
async def create_character(request: Request) -> dict:
    _auth(request)
    ctx = _ctx(request)
    body = await _json(request)
    cid = await ctx.store.next_character_id()
    char = _char_default(cid, (body.get("name") or "新角色").strip()[:24])
    for key in ("avatar_url", "tts_voice", "tts_speed",
                "heartbeat_enabled", "heartbeat_interval_minutes",
                "heartbeat_cooldown_minutes",
                "heartbeat_active_start", "heartbeat_active_end"):
        if key in body:
            char[key] = body[key]
    await ctx.store.save_character(char)
    if body.get("system_prompt"):
        prompts.write_char_prompt(cid, str(body["system_prompt"]))
    else:
        prompts.ensure_char_prompt(cid, char.get("name") or "角色")
    if _apply_qq_patch(ctx, cid, body.get("qq") or {}):
        await ctx.reload_gateways()
    _set_char_llm(ctx, cid, body.get("llm") or {})
    return _ok(_with_llm(_with_qq_bot(_with_prompt(char), ctx), ctx))


@router.put("/characters/{cid}")
async def update_character(request: Request, cid: str) -> dict:
    _auth(request)
    ctx = _ctx(request)
    char = await ctx.store.character(cid)
    if not char:
        raise HTTPException(404, "角色不存在")
    body = await _json(request)
    llm_present = "llm" in body
    if "system_prompt" in body:
        prompts.write_char_prompt(cid, str(body.pop("system_prompt") or ""))
    qq_patch = body.pop("qq", None)
    llm_patch = body.pop("llm", None)
    for key, value in body.items():
        if key in ("id", "created_at"):
            continue
        char[key] = value
    await ctx.store.save_character(char)
    if isinstance(qq_patch, dict) and _apply_qq_patch(ctx, cid, qq_patch):
        await ctx.reload_gateways()
    if llm_present:
        _set_char_llm(ctx, cid, llm_patch)
    return _ok(_with_llm(_with_qq_bot(_with_prompt(char), ctx), ctx))


async def purge_character(ctx, cid: str) -> dict:
    """彻底删除一个角色：网关/存储/人设/记忆库/配置/outbox/联系人绑定。

    记忆实例必须先关，否则 Windows 上删 .db 会被占用；删库要连 -wal/-shm 一起删。
    """
    cid = str(cid)
    ctx.memory.close_memory(cid)
    await ctx.store.delete_character(cid)
    prompts.delete_char_prompt(cid)
    (prompts.DIR / f"call_{cid}.md").unlink(missing_ok=True)

    removed_db: list[str] = []
    mem_dir = getattr(ctx.memory, "memory_dir", None)
    if mem_dir is None:
        mem_dir = Path(ctx.store.data_dir).parent / "memory" / "data"
    mem_dir = Path(mem_dir)
    for suffix in ("", "-wal", "-shm"):
        path = mem_dir / f"{cid}.db{suffix}"
        if path.exists():
            try:
                path.unlink()
                removed_db.append(path.name)
            except OSError:
                log.warning("删除记忆库文件失败: %s", path, exc_info=True)

    cfg = ctx.config.load()
    cfg_changed = False
    bots = cfg.setdefault("qq", {}).setdefault("bots", {})
    if bots.pop(cid, None) is not None:
        cfg_changed = True
    overrides = cfg.setdefault("llm", {}).setdefault("characters", {})
    if overrides.pop(cid, None) is not None:
        cfg_changed = True
    if cfg_changed:
        ctx.config.save(cfg)

    outbox = await ctx.store.outbox()
    dropped = [key for key in outbox if key.startswith(f"char_{cid}|")]
    for key in dropped:
        outbox.pop(key, None)
    if dropped:
        await ctx.store.save_outbox(outbox)

    def unbind(users: dict) -> list[str]:
        unbound: list[str] = []
        for user in users.get("users") or []:
            owner = str(user.get("character_id") or user.get("active_character_id") or "")
            if owner != cid:
                continue
            user.update({
                "character_id": None,
                "active_character_id": None,
                "qq_openid": "",
                "is_bound": False,
                "bind_code": {"code": None, "expires_at": None,
                              "fail_count": 0, "locked_until": None},
                "proactive_blocked": True,
                "proactive_blocked_reason": "character_deleted",
            })
            unbound.append(str(user.get("id")))
        return unbound

    unbound = await ctx.store.update_users(unbind)

    await ctx.reload_gateways()
    log.info("角色 %s 已删除：记忆库 %s、outbox %s 条、解绑联系人 %s",
             cid, removed_db, len(dropped), unbound)
    return {"deleted": cid, "memory_files": removed_db,
            "outbox_records": dropped, "unbound_users": unbound}


@router.delete("/characters/{cid}")
async def delete_character(request: Request, cid: str) -> dict:
    _auth(request)
    ctx = _ctx(request)
    if await ctx.store.character(cid) is None:
        raise HTTPException(404, "角色不存在")
    return _ok(await purge_character(ctx, cid))


@router.post("/characters/import")
async def import_character(request: Request, file: UploadFile) -> dict:
    _auth(request)
    ctx = _ctx(request)
    raw = await file.read()
    name, prompt = "导入的角色", ""
    if file.filename and file.filename.lower().endswith(".json"):
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise HTTPException(400, f"JSON 解析失败: {exc}") from exc
        name = data.get("name") or data.get("char_name") or name
        prompt = data.get("description") or data.get("system_prompt") or ""
        if isinstance(prompt, dict):
            prompt = json.dumps(prompt, ensure_ascii=False)
    else:
        try:
            from PIL import Image

            img = Image.open(io.BytesIO(raw))
            text = img.info.get("chara") or ""
            if text:
                import base64 as _b64

                data = json.loads(_b64.b64decode(text).decode("utf-8"))
                name = data.get("name") or name
                prompt = data.get("description") or ""
            if not prompt:
                raise HTTPException(400, "这张 PNG 里没有角色卡数据（chara 块）")
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(400, f"无法解析角色卡: {exc}") from exc
    chars = await ctx.store.characters()
    cid = await ctx.store.next_character_id()
    char = _char_default(cid, name)
    await ctx.store.save_character(char)
    if prompt:
        prompts.write_char_prompt(cid, prompt)
    else:
        prompts.ensure_char_prompt(cid, name)
    return _ok(_with_llm(_with_qq_bot(_with_prompt(char), ctx), ctx))


@router.get("/characters/{cid}/export-card")
async def export_card(request: Request, cid: str) -> dict:
    _auth(request)
    ctx = _ctx(request)
    char = await ctx.store.character(cid)
    if not char:
        raise HTTPException(404, "角色不存在")
    return _ok(
        {
            "name": char.get("name"),
            "description": _prompt_system(cid, char.get("name") or ""),
            "personality": "",
            "scenario": "",
            "first_mes": "",
            "mes_example": "",
            "creator_notes": "导出自 AI 陪伴",
            "spec": "chara_card_v2",
            "spec_version": "2.0",
        }
    )


@router.post("/characters/{cid}/tts-preview")
async def tts_preview(request: Request, cid: str) -> Response:
    _auth(request)
    ctx = _ctx(request)
    char = await ctx.store.character(cid)
    if not char:
        raise HTTPException(404, "角色不存在")
    body = await _json(request)
    text = (body.get("text") or "今天天气不错，出去走走吧。").strip()
    if not ctx.tts.enabled():
        raise HTTPException(400, "TTS 未启用（MiniMax Key）")
    try:
        audio = await ctx.tts.synthesize(text, voice=body.get("voice") or char.get("tts_voice"))
    except Exception as exc:
        raise HTTPException(400, f"合成失败: {exc}") from exc
    return Response(content=audio["wav"], media_type="audio/wav")


@router.post("/characters/{cid}/heartbeat/trigger")
async def heartbeat_trigger(request: Request, cid: str) -> dict:
    _auth(request)
    ctx = _ctx(request)
    body = await _json(request)
    uid = str(body.get("user_id") or "").strip() or None
    result = await ctx.heartbeat.trigger_now(cid, user_id=uid)
    sent_uid = result.get("picked_user_id") if result.get("decision") == "proactive" else None
    return _ok({
        "decision": result.get("decision"),
        "reason": result.get("reason"),
        "error": result.get("error"),
        "user_id": sent_uid or (uid if result.get("decision") == "proactive" else None),
        "eligible_count": result.get("eligible_count"),
        "filtered_summary": result.get("filtered_summary") or {},
        "pick_thought": result.get("pick_thought") or "",
    })


@router.get("/characters/{cid}/export-sft")
async def export_sft(request: Request, cid: str) -> Response:
    _auth(request)
    ctx = _ctx(request)
    char = await ctx.store.character(cid)
    if not char:
        raise HTTPException(404, "角色不存在")
    uid = request.query_params.get("user_id")
    records: list[str] = []
    system = _prompt_system(cid, char.get("name") or "")
    for day in await ctx.store.list_dates(cid):
        messages = await ctx.store.messages(cid, day, user_id=uid)
        pending_user: dict | None = None
        for msg in messages:
            if msg.get("is_synthetic"):
                continue
            if msg.get("role") == "user":
                pending_user = msg
                continue
            if msg.get("role") == "assistant" and pending_user:
                content = msg.get("content") or ""
                thought = msg.get("thought_summary") or ""
                assistant = f"<think>{thought}</think>\n{content}" if thought else content
                records.append(
                    json.dumps(
                        {
                            "messages": [
                                {"role": "system", "content": system},
                                {"role": "user", "content": pending_user.get("content") or ""},
                                {"role": "assistant", "content": assistant},
                            ]
                        },
                        ensure_ascii=False,
                    )
                )
                pending_user = None
    payload = "\n".join(records) + ("\n" if records else "")
    suffix = f"_user{uid}" if uid else ""
    return Response(
        content=payload.encode("utf-8"),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": f'attachment; filename="char_{cid}{suffix}_sft.jsonl"'},
    )


# ---------------- 旁观 ----------------
@router.get("/characters/{cid}/dates")
async def list_dates(request: Request, cid: str) -> dict:
    _auth(request)
    ctx = _ctx(request)
    return _ok(await ctx.store.list_dates(cid))


@router.get("/characters/{cid}/chats")
async def get_chats(request: Request, cid: str) -> dict:
    _auth(request)
    ctx = _ctx(request)
    date = request.query_params.get("date") or timeutil.logical_date()
    user_id = request.query_params.get("user_id") or "all"
    limit = int(request.query_params.get("limit") or 100)
    offset = int(request.query_params.get("offset") or 0)
    messages = await ctx.store.messages(cid, date)
    if user_id != "all":
        messages = [m for m in messages if str(m.get("user_id")) == str(user_id)]
    total = len(messages)
    window = messages[max(0, total - offset - limit) : total - offset]
    return _ok({"date": date, "total": total, "limit": limit, "offset": offset, "messages": window})


@router.get("/characters/{cid}/debug/{msg_id}")
async def get_prompt_debug(request: Request, cid: str, msg_id: str) -> dict:
    _auth(request)
    ctx = _ctx(request)
    data = await ctx.store.load(ctx.store.debug_path(cid, msg_id), None)
    if not data:
        raise HTTPException(404, "没有这一轮的提示词快照")
    return _ok(data)


@router.get("/characters/{cid}/heartbeats")
async def get_heartbeats(request: Request, cid: str) -> dict:
    _auth(request)
    ctx = _ctx(request)
    date = request.query_params.get("date") or timeutil.logical_date()
    data = await ctx.store.load(ctx.store.heartbeats_path(cid, date), {"pulses": []})
    return _ok(data)


# ---------------- 记忆 ----------------
def _memory_snapshot(mem, user_id: str, min_turns: int = 10) -> dict:
    """某用户的记忆视图（'' = 该角色的公共层）。"""
    uid = str(user_id or "")
    if uid:
        stereotype = mem.get_stereotype(uid)
        stereotype["pending_turns"] = mem.count_dialogs_after(
            uid, int(stereotype.get("last_analyzed_dialog_id") or 0))
    else:
        stereotype = {"user_id": "", "stereotype_text": "",
                      "last_analyzed_dialog_id": 0, "updated_at": 0.0,
                      "pending_turns": 0}
    stereotype["min_turns"] = max(1, int(min_turns))
    return {
        "user_id": uid,
        "stereotype": stereotype,
        "l1": mem.get_l1_profile(uid),
        "summaries": mem.get_recent_summaries(7, uid),
        "promises": mem.get_pending_promises(uid),
        "vows": mem.get_relationship_vows(uid),
        "l2": mem.list_l2("active", 200, uid),
        "l2_archived": mem.list_l2("archived", 200, uid),
    }


async def _memory_users(ctx, cid: str, mem) -> list[dict]:
    """users_meta + 联系人表：保证新建用户还没结算时控制台也能选到他。"""
    metas = {str(m["user_id"]): dict(m) for m in mem.list_users_meta()}
    try:
        contacts = (await ctx.store.users()).get("users", [])
    except Exception:
        contacts = []
    for user in contacts:
        owner = str(user.get("character_id") or user.get("active_character_id") or "")
        uid = str(user.get("id") or "")
        if owner != str(cid) or not uid:
            continue
        metas.setdefault(uid, {
            "user_id": uid,
            "nickname": user.get("nickname") or "",
            "relation_summary": "",
            "first_seen_day": "",
            "last_seen_day": (user.get("last_interaction_at") or "")[:10],
            "updated_at": 0,
        })
    return sorted(metas.values(), key=lambda m: (m.get("last_seen_day") or "", m.get("user_id") or ""),
                  reverse=True)


@router.get("/characters/{cid}/memory")
async def memory_stats(request: Request, cid: str) -> dict:
    _auth(request)
    ctx = _ctx(request)
    mem = ctx.memory.mem(cid)
    uid = request.query_params.get("user_id")
    payload = {"count": mem.count(uid), "db": mem.db_path, **mem.stats(uid),
               "users": await _memory_users(ctx, cid, mem)}
    return _ok(payload)


@router.get("/characters/{cid}/memory/overview")
async def memory_overview(request: Request, cid: str) -> dict:
    """控制台用：L1 画像、最近日记、pending 承诺、分条 L2。

    不传 user_id：返回公共层 + users + 每个用户的分组（groups）；
    传 user_id：严格只返回该用户（含公共层）的数据。
    """
    _auth(request)
    ctx = _ctx(request)
    mem = ctx.memory.mem(cid)
    users_meta = await _memory_users(ctx, cid, mem)
    try:
        min_turns = int((ctx.cfg().get("memory") or {}).get("stereotype_min_turns", 10))
    except (TypeError, ValueError):
        min_turns = 10
    raw_uid = request.query_params.get("user_id")
    if raw_uid is None:
        data = _memory_snapshot(mem, "", min_turns)
        data["users"] = users_meta
        data["groups"] = {
            str(meta["user_id"]): _memory_snapshot(mem, str(meta["user_id"]), min_turns)
            for meta in users_meta
        }
    else:
        data = _memory_snapshot(mem, raw_uid, min_turns)
        data["users"] = users_meta
        data["groups"] = {}
    return _ok(data)


@router.post("/characters/{cid}/memory/recall")
async def memory_recall(request: Request, cid: str) -> dict:
    _auth(request)
    ctx = _ctx(request)
    body = await _json(request)
    query = (body.get("query") or "").strip()
    if not query:
        raise HTTPException(400, "query 不能为空")
    uid = str(body.get("user_id") or "")
    # 严格复用聊天那条链路：改写、条数阈值、预算、召回图、L2 重排全在里面
    items, l2_rows, block, parts = await ctx.memory.recall_details_full(cid, query, uid)
    return _ok({
        "user_id": uid,
        "items": [
            {"user_text": r["user_text"], "reply_text": r["reply_text"],
             "happened_at": r["happened_at"], "user_name": r["user_name"],
             "assistant_name": r["assistant_name"],
             "score": round(r["score"], 3), "rel": round(r["rel"], 3), "age": r["age"]}
            for r in items
        ],
        "l2_items": [
            {"id": r["id"], "type": r["type"], "content": r["content"],
             "importance": r["importance"], "rel": round(r["rel"], 3),
             "score": round(r["score"], 3),
             "recall_count": r["recall_count"], "user_id": r.get("user_id", "")}
            for r in l2_rows
        ],
        "block": block,
        "images": len(parts),
    })


@router.get("/characters/{cid}/memory/list")
async def memory_list(request: Request, cid: str) -> dict:
    _auth(request)
    ctx = _ctx(request)
    limit = int(request.query_params.get("limit") or 50)
    uid = request.query_params.get("user_id")
    return _ok(ctx.memory.mem(cid).list(limit, uid))


@router.put("/characters/{cid}/memory/stereotype")
async def put_stereotype(request: Request, cid: str) -> dict:
    """手动修改/清空某个用户的刻板印象（保留游标），并立即刷新快照。"""
    _auth(request)
    ctx = _ctx(request)
    body = await _json(request)
    uid = str(body.get("user_id") or "").strip()
    if not uid:
        raise HTTPException(400, "user_id 不能为空（公共层不写刻板印象）")
    mem = ctx.memory.mem(cid)
    if uid not in {str(u["user_id"]) for u in await _memory_users(ctx, cid, mem)}:
        raise HTTPException(404, "该角色下没有这个联系人")
    text = str(body.get("stereotype_text") or "").strip()
    cursor = int(mem.get_stereotype(uid).get("last_analyzed_dialog_id") or 0)
    mem.save_stereotype(uid, text, cursor)
    try:
        await ctx.memory.build_old_prompt(cid, timeutil.logical_date(), uid)
    except Exception:
        log.warning("刷新刻板印象快照失败 cid=%s user=%s", cid, uid, exc_info=True)
    return _ok(_memory_snapshot(mem, uid,
                                int((ctx.cfg().get("memory") or {}).get("stereotype_min_turns", 10))))


@router.post("/characters/{cid}/memory/stereotype/run")
async def run_stereotype(request: Request, cid: str) -> dict:
    """手动立即触发一次刻板印象更新；force=true 忽略轮数阈值（仍要求有新对话）。"""
    _auth(request)
    ctx = _ctx(request)
    body = await _json(request)
    uid = str(body.get("user_id") or "").strip()
    if not uid:
        raise HTTPException(400, "user_id 不能为空")
    mem = ctx.memory.mem(cid)
    if uid not in {str(u["user_id"]) for u in await _memory_users(ctx, cid, mem)}:
        raise HTTPException(404, "该角色下没有这个联系人")
    result = await ctx.memory.update_stereotype_for_user(
        cid, uid, force=bool(body.get("force", True)))
    if result.get("updated"):
        try:
            await ctx.memory.build_old_prompt(cid, timeutil.logical_date(), uid)
        except Exception:
            log.warning("刷新刻板印象快照失败 cid=%s user=%s", cid, uid, exc_info=True)
    return _ok({**result, "stereotype": _memory_snapshot(
        mem, uid, int((ctx.cfg().get("memory") or {}).get("stereotype_min_turns", 10)))["stereotype"]})


# ---------------- 联系人 ----------------
@router.get("/users")
async def list_users(request: Request) -> dict:
    _auth(request)
    ctx = _ctx(request)
    users = await ctx.store.users()
    return _ok(users["users"])


@router.post("/users")
async def create_user(request: Request) -> dict:
    _auth(request)
    ctx = _ctx(request)
    body = await _json(request)
    chars = await ctx.store.characters()
    cid = str(body.get("character_id") or body.get("active_character_id")
              or (chars[0]["id"] if chars else ""))

    def mutate(users: dict) -> dict:
        uid = str(max([int(u["id"]) for u in users["users"]] or [0]) + 1)
        user = {
            "id": uid,
            "qq_openid": "",
            "nickname": (body.get("nickname") or "新朋友").strip()[:24],
            "character_id": cid or None,
            "active_character_id": cid or None,
            "is_bound": False,
            "is_rejected": False,
            "bind_code": {"code": None, "expires_at": None, "fail_count": 0, "locked_until": None},
            "proactive_blocked": False,
            "proactive_blocked_reason": None,
            "last_interaction_at": None,
            "last_proactive_at": None,
            "created_at": timeutil.iso(),
        }
        users.setdefault("users", []).append(user)
        return user

    return _ok(await ctx.store.update_users(mutate))


@router.put("/users/{uid}")
async def update_user(request: Request, uid: str) -> dict:
    _auth(request)
    ctx = _ctx(request)
    body = await _json(request)

    def mutate(users: dict) -> dict:
        user = _find_user(users, uid)
        new_cid = body.get("character_id") or body.get("active_character_id")
        if new_cid is not None and str(new_cid) != str(user.get("character_id") or ""):
            # 换角色 = 换 bot：旧 openid 在另一个 bot 下不存在，必须重新绑定
            user["character_id"] = str(new_cid)
            user["active_character_id"] = str(new_cid)
            user["qq_openid"] = ""
            user["is_bound"] = False
            user["bind_code"] = {"code": None, "expires_at": None,
                                 "fail_count": 0, "locked_until": None}
        for key in ("nickname", "is_rejected", "proactive_blocked", "proactive_blocked_reason"):
            if key in body:
                user[key] = body[key]
        return user

    return _ok(await ctx.store.update_users(mutate))


@router.delete("/users/{uid}")
async def delete_user(request: Request, uid: str) -> dict:
    _auth(request)
    ctx = _ctx(request)

    def mutate(users: dict):
        users["users"] = [u for u in users.get("users", []) if str(u.get("id")) != uid]

    await ctx.store.update_users(mutate)
    return _ok({"deleted": uid})


@router.post("/users/{uid}/bind-code")
async def make_bind_code(request: Request, uid: str) -> dict:
    _auth(request)
    ctx = _ctx(request)
    code = f"{secrets.randbelow(900000) + 100000}"
    expires = timeutil.iso(timeutil.now() + __import__("datetime").timedelta(minutes=15))

    def mutate(users: dict) -> dict:
        user = _find_user(users, uid)
        user["bind_code"] = {"code": code, "expires_at": expires,
                             "fail_count": 0, "locked_until": None}
        return user

    await ctx.store.update_users(mutate)
    return _ok({"code": code, "expires_at": expires})


@router.put("/users/{uid}/proactive-blocked")
async def set_proactive_blocked(request: Request, uid: str) -> dict:
    _auth(request)
    ctx = _ctx(request)
    body = await _json(request)

    def mutate(users: dict) -> dict:
        user = _find_user(users, uid)
        user["proactive_blocked"] = bool(body.get("blocked"))
        user["proactive_blocked_reason"] = body.get("reason") or (
            None if not body.get("blocked") else "manual")
        return user

    return _ok(await ctx.store.update_users(mutate))


# ---------------- 设置 ----------------
@router.get("/settings")
async def get_settings(request: Request) -> dict:
    _auth(request)
    ctx = _ctx(request)
    return _ok(ctx.config.public_view())


@router.put("/settings")
async def put_settings(request: Request) -> dict:
    _auth(request)
    ctx = _ctx(request)
    body = await _json(request)
    current = ctx.config.get()
    for section, values in body.items():
        if not isinstance(values, dict):
            continue
        for key, value in values.items():
            if key.endswith("_masked"):
                continue
            if isinstance(value, str) and set(value) == {"*"}:
                continue
            if isinstance(value, str) and value.startswith("********"):
                continue
            current.setdefault(section, {})[key] = value
    ctx.config.save(current)
    # QQ 总开关 / 默认 bot 改动后按角色重连，不用重启进程
    if isinstance(body.get("qq"), dict):
        await ctx.reload_gateways()
    return _ok(ctx.config.public_view())


@router.post("/settings/test-llm")
async def test_llm(request: Request) -> dict:
    _auth(request)
    ctx = _ctx(request)
    try:
        text = await asyncio.wait_for(ctx.llm.complete("你是一个测试助手。", "只回复两个字：可用", max_output=64), timeout=30)
        return _ok({"ok": True, "reply": text})
    except Exception as exc:
        return _ok({"ok": False, "error": str(exc)[:300]})


@router.post("/settings/test-tts")
async def test_tts(request: Request) -> Response:
    _auth(request)
    ctx = _ctx(request)
    if not ctx.tts.enabled():
        raise HTTPException(400, "TTS 未启用")
    audio = await ctx.tts.synthesize("你好，这是一次语音测试。")
    return Response(content=audio["wav"], media_type="audio/wav")


@router.post("/settings/cleanup-media")
async def cleanup_media(request: Request) -> dict:
    _auth(request)
    ctx = _ctx(request)
    body = await _json(request)
    keep = int(body.get("keep_days") or ctx.config.get()["limits"].get("media_keep_days", 90))
    total = 0
    for char in await ctx.store.characters():
        total += await ctx.store.cleanup_media(str(char["id"]), keep)
    return _ok({"removed": total, "keep_days": keep})


# ---------------- 备份 ----------------
@router.get("/backup/export")
async def backup_export(request: Request):
    _auth(request)
    ctx = _ctx(request)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in ctx.store.data_dir.rglob("*"):
            if not path.is_file():
                continue
            if path.name in (".secret.key", "app.pid", "console.token"):
                continue
            zf.write(path, path.relative_to(ctx.store.data_dir))
        # memory 库现在在 memory/data/（不在 data_dir 下），用 sqlite 的 backup 打进去，
        # 保证 WAL 已合并、备份可用
        mem_dir = Path(getattr(ctx.memory, "memory_dir", ctx.store.data_dir.parent / "memory" / "data"))
        for db in sorted(mem_dir.glob("*.db")):
            tmp = Path(tempfile.gettempdir()) / f"bk-{db.stem}-{secrets.token_hex(4)}.db"
            try:
                src_con = sqlite3.connect(db)
                dst_con = sqlite3.connect(tmp)
                with dst_con:
                    src_con.backup(dst_con)
                src_con.close(); dst_con.close()
                zf.write(tmp, f"memory/data/{db.name}")
            except Exception:
                pass
            finally:
                tmp.unlink(missing_ok=True)
        zf.writestr(
            "README-KEY.txt",
            "本备份不含 .secret.key；恢复配置时需要你单独保管的那把密钥，\n"
            "否则 config.enc 无法解密（系统会退回默认配置）。\n",
        )
    buffer.seek(0)
    return Response(
        content=buffer.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="ai-companion-{timeutil.today_str()}.zip"'},
    )


@router.post("/backup/import")
async def backup_import(request: Request, file: UploadFile) -> dict:
    _auth(request)
    ctx = _ctx(request)
    raw = await file.read()
    temp = Path(tempfile.mkdtemp(prefix="aic-import-"))
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            for member in zf.namelist():
                target = (temp / member).resolve()
                if not str(target).startswith(str(temp.resolve())):
                    raise HTTPException(400, "压缩包包含非法路径")
            zf.extractall(temp)
        copied = 0
        for path in temp.rglob("*"):
            if not path.is_file() or path.name == "README-KEY.txt":
                continue
            rel = path.relative_to(temp)
            target = ctx.store.data_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            copied += 1
        return _ok({"copied": copied})
    finally:
        shutil.rmtree(temp, ignore_errors=True)


# ---------------- 媒体 ----------------
@router.get("/characters/{cid}/media/{year}/{month}/{filename}")
async def get_media(request: Request, cid: str, year: str, month: str, filename: str):
    _auth(request)
    ctx = _ctx(request)
    root = (ctx.store.char_dir(cid) / "media").resolve()
    target = (root / year / month / filename).resolve()
    if not str(target).startswith(str(root)) or not target.is_file():
        raise HTTPException(404, "文件不存在")
    size = target.stat().st_size
    range_header = request.headers.get("range")
    media_type = media_utils.guess_mime(target)
    if range_header and range_header.startswith("bytes="):
        try:
            start_s, end_s = range_header[6:].split("-", 1)
            start = int(start_s or 0)
            end = int(end_s) if end_s else size - 1
        except ValueError:
            raise HTTPException(400, "Range 格式错误") from None
        start = max(0, start)
        end = min(size - 1, end)
        with open(target, "rb") as fh:
            fh.seek(start)
            chunk = fh.read(end - start + 1)
        return Response(
            content=chunk,
            status_code=206,
            media_type=media_type,
            headers={"Content-Range": f"bytes {start}-{end}/{size}", "Accept-Ranges": "bytes"},
        )
    return FileResponse(target, media_type=media_type, headers={"Accept-Ranges": "bytes"})


# ---------------- 演示 ----------------
@router.post("/demo/message")
async def demo_message(request: Request) -> dict:
    _auth(request)
    ctx = _ctx(request)
    if not ctx.demo:
        raise HTTPException(400, "仅 --demo 模式可用")
    body = await _json(request)
    from ..qq.gateway import Inbound

    chars = await ctx.store.characters()
    cid = str(body.get("character_id") or (chars[0]["id"] if chars else "")) or None
    inbound = Inbound(
        event_id=f"demo_{secrets.token_hex(6)}",
        openid=body.get("openid") or "demo-openid",
        content=body.get("content") or "在吗",
        msg_id=f"DEMO_MSG_{secrets.token_hex(4)}",
        character_id=cid,
    )
    asyncio.create_task(ctx.pipeline.handle_inbound(inbound))
    return _ok({"queued": True})
