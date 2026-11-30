"""电话模块的路由（挂在主服务里，不单独起进程）。

- GET  /call             页面
- GET  /api/call/config  页面读默认值
- WS   /api/call/ws      浏览器 ⇄ 本服务 ⇄ 百炼 realtime

只依赖 call/ 自己的 prompt.py；不 import app/ 里发消息那套任何函数。
"""
from __future__ import annotations

import asyncio
import json
import logging

import websockets
from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response

from . import prompt as call_prompt

log = logging.getLogger("call")

router = APIRouter()

UPSTREAM = "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model={model}"

STATIC_DIR = call_prompt.DIR / "static"

_FORWARD = {
    "response.audio_transcript.delta",
    "response.text.delta",
    "conversation.item.input_audio_transcription.delta",
    "conversation.item.input_audio_transcription.completed",
    "input_audio_buffer.speech_started",
    "input_audio_buffer.speech_stopped",
    "input_audio_buffer.committed",
    "response.created",
    "session.updated",
}


def _call_cfg(cfg: dict) -> dict:
    return dict(cfg.get("call") or {})


@router.get("/call")
async def call_page() -> Response:
    target = STATIC_DIR / "index.html"
    if not target.is_file():
        return Response("call/static/index.html 缺失", status_code=500)
    return FileResponse(target, media_type="text/html",
                        headers={"Cache-Control": "no-store, must-revalidate"})


@router.get("/call/app.js")
async def call_js() -> Response:
    target = STATIC_DIR / "app.js"
    if not target.is_file():
        return Response("call/static/app.js 缺失", status_code=500)
    return FileResponse(target, media_type="application/javascript",
                        headers={"Cache-Control": "no-store, must-revalidate"})


@router.get("/api/call/config")
async def call_config(request: Request) -> dict:
    call = _call_cfg(request.app.state.ctx.cfg())
    return {k: call.get(k) for k in ("model", "voice", "mode", "character_id")}


@router.get("/api/call/debug")
async def call_debug(request: Request) -> dict:
    """控制台调试用：本次通话会下发给 realtime 的 instructions / session。"""
    call = _call_cfg(request.app.state.ctx.cfg())
    mode = str(call.get("mode") or "").lower()
    try:
        instructions = call_prompt.build_instructions(call)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    try:
        session = call_prompt.build_session(call, mode)
        session.pop("instructions", None)  # instructions 单独展示，避免面板里重复
    except Exception:
        session = None
    return {
        "ok": True,
        "character_id": call.get("character_id"),
        "model": call.get("model"),
        "voice": call.get("voice"),
        "mode": mode,
        "instructions": instructions,
        "session": session,
    }


@router.websocket("/api/call/ws")
async def call_ws(ws: WebSocket) -> None:
    await ws.accept()
    ctx = ws.app.state.ctx
    cfg = ctx.cfg()
    call = _call_cfg(cfg)
    mode = (ws.query_params.get("mode") or call.get("mode") or "").lower()
    if not mode:
        await ws.send_json({"type": "error", "error": {"message": "call.mode 没配（vad / ptt）"}})
        await ws.close()
        return
    # ?character_id=2 临时换角色，否则用配置里的
    call["character_id"] = (ws.query_params.get("character_id") or call.get("character_id") or "").strip()

    api_key = (cfg.get("llm", {}).get("api_key") or "").strip()
    if not api_key:
        await ws.send_json({"type": "error", "error": {"message": "没有配置百炼 API Key"}})
        await ws.close()
        return

    model = str(call.get("model") or "")
    if not model:
        await ws.send_json({"type": "error", "error": {"message": "call.model 没配"}})
        await ws.close()
        return
    url = UPSTREAM.format(model=model)

    try:
        async with websockets.connect(
            url,
            additional_headers={"Authorization": f"Bearer {api_key}"},
            max_size=32 * 1024 * 1024,
            proxy=None,
        ) as up:
            first = json.loads(await asyncio.wait_for(up.recv(), timeout=15))
            # 先把配置校验/组装完，缺东西就在告诉浏览器"ready"之前报错
            session = call_prompt.build_session(call, mode)
            response_cfg = call_prompt.build_response(call)

            log.info("通话上行已连接 model=%s mode=%s", model, mode)
            await ws.send_json(
                {"type": "ready", "model": model, "mode": mode, "session": first.get("session", {}).get("id")}
            )
            await up.send(json.dumps({"type": "session.update", "session": session}))
            log.info("通话参数已下发: %s", sorted(session.keys()))

            async def browser_to_upstream() -> None:
                while True:
                    msg = json.loads(await ws.receive_text())
                    kind = msg.get("type")
                    if kind == "audio":
                        await up.send(
                            json.dumps({"type": "input_audio_buffer.append", "audio": msg.get("data") or ""})
                        )
                    elif kind == "commit":
                        await up.send(json.dumps({"type": "input_audio_buffer.commit"}))
                        await asyncio.sleep(0.4)
                        await up.send(json.dumps({"type": "response.create", "response": response_cfg}))
                    elif kind == "text":
                        await up.send(
                            json.dumps(
                                {
                                    "type": "conversation.item.create",
                                    "item": {
                                        "type": "message",
                                        "role": "user",
                                        "content": [{"type": "input_text", "text": msg.get("text") or ""}],
                                    },
                                }
                            )
                        )
                        await up.send(json.dumps({"type": "response.create", "response": response_cfg}))
                    elif kind == "cancel":
                        await up.send(json.dumps({"type": "response.cancel"}))
                    elif kind == "hangup":
                        return

            async def upstream_to_browser() -> None:
                while True:
                    ev = json.loads(await up.recv())
                    kind = ev.get("type")
                    if kind == "response.audio.delta":
                        await ws.send_json({"type": "audio", "data": ev.get("delta")})
                    elif kind == "response.done":
                        await ws.send_json({"type": "done"})
                    elif kind == "error":
                        log.warning("通话上游错误: %s", json.dumps(ev, ensure_ascii=False)[:300])
                        await ws.send_json({"type": "error", "error": ev.get("error")})
                    elif kind in _FORWARD:
                        await ws.send_json({k: v for k, v in ev.items() if k != "event_id"})

            tasks = [asyncio.create_task(browser_to_upstream()), asyncio.create_task(upstream_to_browser())]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                exc = task.exception()
                if exc:
                    log.warning("通话任务结束: %s: %s", type(exc).__name__, exc)
            for task in pending:
                task.cancel()
    except WebSocketDisconnect:
        pass
    except call_prompt.CallConfigError as exc:
        log.warning("通话配置不完整: %s", exc)
        try:
            await ws.send_json({"type": "error", "error": {"message": str(exc)}})
        except Exception:
            pass
    except Exception as exc:
        log.warning("通话异常: %s", exc)
        try:
            await ws.send_json({"type": "error", "error": {"message": str(exc)[:200]}})
        except Exception:
            pass
    finally:
        try:
            await ws.close()
        except Exception:
            pass
