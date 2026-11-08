# -*- coding: utf-8 -*-
"""wsbridge.py — 把「打电话」接到 N01 自己的网页服务（app/server.py，8765）。

不另起服务、不占新端口：

    GET /call          页面
    WS  /api/call      音频通道（握手后就是裸 WebSocket）

两种模式，前端在 hello 里选：

    cascade  VAD → ASR → DeepSeek → Qwen3-TTS   （四段可控，提示词跟主界面一致）
    omni     千问端到端实时语音                  （自带 VAD/打断，音色可复刻）

为什么要手写 WebSocket：server.py 用的是 BaseHTTPRequestHandler，没有
原生升级能力。这套帧编解码沿用 archive 里那版 bridge 的做法——服务端
发出的帧不加掩码，收到的帧一定带掩码。

协议：
    浏览器 → 服务端   二进制 float32 原始帧
                     文本 {"type":"hello"|"say"|"hangup", ...}
    服务端 → 浏览器   文本 JSON 事件
                     二进制 PCM16（cascade 24k / omni 24k）
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import struct

OP_TEXT, OP_BIN, OP_CLOSE, OP_PING, OP_PONG = 0x1, 0x2, 0x8, 0x9, 0xA
_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _flog(text: str) -> None:
    """通话诊断日志：打断、画面、VAD 都记一行，出问题能看出断在哪。"""
    try:
        from datetime import datetime
        import pathlib
        p = (pathlib.Path(__file__).resolve().parent.parent
             / "data" / "frames.log")
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}\n")
    except Exception:                                    # noqa: BLE001
        pass


# ---------------------------------------------------------------- 握手与帧

def accept(handler) -> None:
    """把已经发出 101 的连接交回调用方，之后当裸 socket 读写。"""
    key = str(handler.headers.get("Sec-WebSocket-Key") or "")
    acc = base64.b64encode(
        hashlib.sha1((key + _GUID).encode()).digest()).decode()
    handler.send_response(101, "Switching Protocols")
    handler.send_header("Upgrade", "websocket")
    handler.send_header("Connection", "Upgrade")
    handler.send_header("Sec-WebSocket-Accept", acc)
    handler.end_headers()
    handler.wfile.flush()


class Conn:
    """最小的 WebSocket 连接：只支持我们需要的几个 opcode。"""

    def __init__(self, handler):
        self.r = handler.rfile
        self.w = handler.wfile

    def recv(self):
        head = self.r.read(2)
        if len(head) < 2:
            return None
        op = head[0] & 0x0F
        masked = bool(head[1] & 0x80)
        n = head[1] & 0x7F
        if n == 126:
            n = struct.unpack("!H", self.r.read(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", self.r.read(8))[0]
        key = self.r.read(4) if masked else b""
        data = self.r.read(n) if n else b""
        if masked and key:
            data = bytes(b ^ key[i % 4] for i, b in enumerate(data))
        return op, data

    def send(self, op: int, payload: bytes) -> None:
        n = len(payload)
        head = bytearray([0x80 | op])
        if n < 126:
            head.append(n)
        elif n < (1 << 16):
            head.append(126)
            head += struct.pack("!H", n)
        else:
            head.append(127)
            head += struct.pack("!Q", n)
        self.w.write(bytes(head) + payload)
        self.w.flush()

    def text(self, obj: dict) -> None:
        self.send(OP_TEXT, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def binary(self, data: bytes) -> None:
        self.send(OP_BIN, data)


# ---------------------------------------------------------------- 入口

def serve_call(handler, engine=None, uid: str | None = None,
               profile: dict | None = None,
               caller_name: str = "") -> None:
    """在已经 Upgrade 的 handler 上跑完一通电话（阻塞到挂断）。

    engine/uid/profile 由 app/server.py 传进来；有了它们，
    电话用的提示词就和主界面发消息时完全一致。
    """
    accept(handler)
    try:
        handler.close_connection = True     # 已接管成 WebSocket，别再读 HTTP
    except Exception:                                   # noqa: BLE001
        pass
    conn = Conn(handler)
    try:
        asyncio.run(_session(conn, engine, uid, profile, caller_name))
    except Exception:                                   # noqa: BLE001
        pass
    finally:
        try:
            conn.send(OP_CLOSE, b"")
        except Exception:                               # noqa: BLE001
            pass


async def _session(conn: Conn, engine=None, uid: str | None = None,
                   profile: dict | None = None,
                   caller_name: str = "") -> None:
    """先握手拿到模式，再决定跑哪条链路。"""
    mode, sr = "omni", 48000

    while True:
        msg = await asyncio.to_thread(conn.recv)
        if msg is None:
            return
        op, data = msg
        if op == OP_CLOSE:
            return
        if op == OP_PING:
            await asyncio.to_thread(conn.send, OP_PONG, data)
            continue
        if op != OP_TEXT:
            continue
        try:
            cmd = json.loads(data.decode("utf-8"))
        except Exception:                               # noqa: BLE001
            continue
        if cmd.get("type") == "hello":
            mode = str(cmd.get("mode") or "cascade").lower()
            try:
                sr = int(cmd.get("sr") or 48000)
            except (TypeError, ValueError):
                sr = 48000
            break

    if mode == "omni":
        await _run_omni(conn, sr, engine, uid, profile, caller_name)
    else:
        await _run_cascade(conn, sr, engine, uid, profile, caller_name)


# ---------------------------------------------------------------- 端到端

async def _run_omni(conn: Conn, sr: int, engine=None, uid: str | None = None,
                    profile: dict | None = None,
                    caller_name: str = "") -> None:
    import numpy as np

    from .audio import float_to_pcm16, resample
    from .config import CallConfig
    from .history import append as record_turn, new_call_id
    from .omni import OmniCall, OmniConfig

    cfg = CallConfig.load()
    call_id = new_call_id()
    instructions = ""
    if engine is not None and uid:
        try:
            from .prompt import make_instructions
            instructions = make_instructions(engine, uid, profile)
        except Exception:                               # noqa: BLE001
            instructions = cfg.persona

    omni = OmniConfig(
        api_key=cfg.asr.api_key,
        workspace_id=cfg.asr.workspace_id,
        model=cfg.omni_model,
        voice=cfg.voice,
        instructions=instructions,
        silence_ms=cfg.omni_silence_ms,
        opening=cfg.opening,
    )

    state = {"injected": ""}

    async def maybe_inject(text: str) -> None:
        """听到"前天/大前天"就把那天要点递进去（提示词里她不去翻）。"""
        try:
            from .voicemem.inject import bullets_text, day_from_text
            day = day_from_text(text)
            if not day or day == state["injected"]:
                return
            note = bullets_text(day)
            if not note:
                return
            if await call.inject_memory(note):
                state["injected"] = day
                _flog(f"inject {day}（听到：{str(text)[:24]}）")
        except Exception:                                # noqa: BLE001
            pass

    async def on_text(ev: dict) -> None:
        # 电话里说的话单独记一份（data/calls.jsonl）
        kind = ev.get("type")
        if kind == "user_started":
            state["injected"] = ""
            _flog("server_vad speech_started")
        elif kind == "error":
            _flog(f"omni error: {str(ev.get('message'))[:120]}")
        elif kind in ("user", "user_partial") and ev.get("text"):
            await maybe_inject(str(ev.get("text")))
        if kind == "user" and ev.get("text"):
            record_turn("user", ev["text"], call_id, "omni", uid or "", caller_name)
        elif kind == "reply" and ev.get("text"):
            record_turn("assistant", ev["text"], call_id, "omni", uid or "", caller_name)
        try:
            await asyncio.to_thread(conn.text, ev)
        except Exception:                               # noqa: BLE001
            pass

    async def on_audio(pcm: bytes) -> None:
        try:
            await asyncio.to_thread(conn.binary, pcm)
        except Exception:                               # noqa: BLE001
            pass

    call = OmniCall(omni, on_text, on_audio)
    try:
        await call.start()
    except Exception as e:                              # noqa: BLE001
        await on_text({"type": "error",
                       "message": f"端到端起不来：{type(e).__name__}: {e}"})
        await on_text({"type": "closed"})
        return

    # 视频：限速 + 总量上限，别把会话撑爆
    frames = {"n": 0, "last": 0.0}
    MAX_FRAMES = 120
    MIN_GAP = 1.5

    def _flog_local(text: str) -> None:
        _flog(text)

    async def push_frame(raw: str, kind: str = "camera") -> None:
        import base64 as _b64
        import time as _t

        from .video import jpeg_to_mp4

        if not raw.startswith("data:image/"):
            _flog(f"skip: 前缀不对 ({raw[:20]!r})")
            return
        now = _t.monotonic()
        if frames["n"] >= MAX_FRAMES:
            _flog("skip: 到上限了")
            return
        if now - frames["last"] < MIN_GAP:
            _flog("skip: 太快")
            return
        try:
            jpeg = _b64.b64decode(raw.split(",", 1)[1])
        except Exception as e:                           # noqa: BLE001
            _flog(f"skip: base64 解不开 {type(e).__name__}")
            return
        mp4 = await asyncio.to_thread(jpeg_to_mp4, jpeg)
        if not mp4:
            _flog(f"fail: ffmpeg 没转出来（jpeg {len(jpeg)} 字节）")
            await on_text({"type": "warn",
                           "message": "画面编码失败（检查 ffmpeg）"})
            return
        hint = ("（对方把电脑屏幕共享给你看）" if kind == "screen"
                else "（对方把镜头对着自己）")
        ok = await call.send_video(mp4, hint)
        _flog(f"sent={ok} kind={kind} jpeg={len(jpeg)} mp4={len(mp4)} "
              f"n={frames['n']+1}")
        if ok:
            frames["n"] += 1
            frames["last"] = now
            await on_text({"type": "frame", "n": frames["n"],
                           "max": MAX_FRAMES})

    try:
        while True:
            msg = await asyncio.to_thread(conn.recv)
            if msg is None:
                break
            op, data = msg
            if op == OP_CLOSE:
                break
            if op == OP_PING:
                await asyncio.to_thread(conn.send, OP_PONG, data)
                continue
            if op == OP_BIN:
                x = np.frombuffer(data, dtype="<f4")
                x16 = resample(x, sr, 16000)
                await call.push(float_to_pcm16(x16))
                continue
            if op == OP_TEXT:
                try:
                    cmd = json.loads(data.decode("utf-8"))
                except Exception:                       # noqa: BLE001
                    continue
                if cmd.get("type") == "hangup":
                    break
                if cmd.get("type") == "interrupt":
                    _flog("cmd=interrupt (来自页面/✋按钮)")
                    await call.interrupt()
                elif cmd.get("type") == "barge":
                    _flog(f"cmd=barge peak={cmd.get('peak')} "
                          f"gate={cmd.get('gate')} noise={cmd.get('noise')}")
                elif cmd.get("type") == "frame":
                    await push_frame(str(cmd.get("data") or ""),
                                     str(cmd.get("kind") or "camera"))
    finally:
        await call.close()
        # 挂断之后补分：通话说过的内容也要进长期记忆，不能只在提示词里
        try:
            from .score import submit_call
            if engine is not None:
                await asyncio.to_thread(submit_call, engine, call_id)
        except Exception:                                # noqa: BLE001
            pass
        # 想起：判断她哪句话是从旧事里想起来的，和聊天用同一套
        try:
            from .recall import submit as submit_recall
            if engine is not None:
                await asyncio.to_thread(submit_recall, engine, call_id)
        except Exception:                                # noqa: BLE001
            pass


# ---------------------------------------------------------------- 级联

async def _run_cascade(conn: Conn, sr: int, engine=None, uid: str | None = None,
                       profile: dict | None = None,
                       caller_name: str = "") -> None:
    import numpy as np

    from .audio import float_to_pcm16
    from .config import CallConfig
    from .history import append as record_turn, new_call_id
    from .live import LiveSession
    from .pipeline import Pipeline

    cfg = CallConfig.load()
    call_id = new_call_id()

    prompt_fn = None
    if engine is not None and uid:
        try:
            from .prompt import make_prompt_fn
            prompt_fn = make_prompt_fn(engine, uid, profile)
        except Exception as e:                          # noqa: BLE001
            conn.text({"type": "error",
                       "message": f"提示词走本地规则（{type(e).__name__}: {e}）"})

    try:
        pipe = Pipeline(cfg, prompt_fn=prompt_fn)
    except Exception as e:                              # noqa: BLE001
        conn.text({"type": "error", "message": f"{type(e).__name__}: {e}"})
        return

    state = {"sr": sr, "say_sr": sr}

    async def on_text(ev: dict) -> None:
        ev.setdefault("mode", "cascade")
        kind = ev.get("type")
        if kind == "user" and ev.get("text"):
            record_turn("user", ev["text"], call_id, "cascade", uid or "", caller_name)
        elif kind == "reply" and ev.get("text"):
            record_turn("assistant", ev["text"], call_id, "cascade", uid or "", caller_name)
        try:
            await asyncio.to_thread(conn.text, ev)
        except Exception:                               # noqa: BLE001
            pass

    async def on_audio(pcm_or_wav) -> None:
        try:
            await asyncio.to_thread(conn.binary, float_to_pcm16(pcm_or_wav))
        except Exception:                               # noqa: BLE001
            pass

    await on_text({"type": "config", "asr": "aliyun", "model": cfg.asr.model,
                   "silence": cfg.asr.max_sentence_silence,
                   "decouple": pipe.decouple})

    session = LiveSession(pipe, on_text, on_audio)
    try:
        await session.start()
    except Exception as e:                              # noqa: BLE001
        await on_text({"type": "error",
                       "message": f"ASR 起不来：{type(e).__name__}: {e}"
                                  "（输入框仍可用，但它跳过 ASR，只走 LLM+TTS）"})
        await on_text({"type": "ready"})

    try:
        while True:
            msg = await asyncio.to_thread(conn.recv)
            if msg is None:
                break
            op, data = msg
            if op == OP_CLOSE:
                break
            if op == OP_PING:
                await asyncio.to_thread(conn.send, OP_PONG, data)
                continue
            if op == OP_BIN:
                x = np.frombuffer(data, dtype="<f4")
                await session.feed(x, state["sr"])
                continue
            if op == OP_TEXT:
                try:
                    cmd = json.loads(data.decode("utf-8"))
                except Exception:                       # noqa: BLE001
                    continue
                kind = cmd.get("type")
                if kind == "hello":
                    state["sr"] = int(cmd.get("sr") or state["sr"])
                elif kind == "say":
                    await session.say(str(cmd.get("text") or ""))
                elif kind == "hangup":
                    break
    finally:
        await session.stop()
