# -*- coding: utf-8 -*-
"""history.py — 打电话说过的话，单独存一份。

和主动消息（data/proactive.jsonl）一样，不混进 chatlog：
电话是另一种场合，混进聊天记录会让"她记得你说过"变得分不清来源。

文件：data/calls.jsonl，一行一轮
    {"ts":"2026-11-08T02:30:00+08:00","call_id":"ab12cd34",
     "mode":"omni","role":"user","text":"今天有点累"}

拼提示词时用 call_block() 取最近几轮，带「电话里」的标记，
让模型知道自己是在回忆一通电话，而不是聊天记录。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from pathlib import Path

N01 = Path(__file__).resolve().parent.parent
CALLS = N01 / "data" / "calls.jsonl"

# 提示词里最多带这么多轮（不是全部，太多会挤掉别的东西）
PROMPT_TURNS = 60


def new_call_id() -> str:
    return uuid.uuid4().hex[:8]


def _next_mid(call_id: str) -> str:
    """给这一轮一个稳定 id：call_id + 序号。

    打分器按 id 记分，没有 id 的通话永远打不了分。
    """
    if not call_id:
        call_id = new_call_id()
    n = sum(1 for r in load() if r.get("call_id") == call_id) + 1
    return f"{call_id}-{n:03d}"


def append(role: str, text: str, call_id: str = "", mode: str = "",
           uid: str = "", name: str = "") -> None:
    """记一轮。role 只接受 user / assistant。

    uid/name 是**来电人**：不同人打进来，记录里必须分得清是谁。
    """
    text = (text or "").strip()
    if not text or role not in ("user", "assistant"):
        return
    call_id = call_id or new_call_id()
    row = {
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mid": _next_mid(call_id),
        "call_id": call_id,
        "mode": mode or "",
        "uid": str(uid or ""),
        "name": str(name or ""),
        "role": role,
        "text": text,
    }
    try:
        CALLS.parent.mkdir(parents=True, exist_ok=True)
        with CALLS.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:                                    # noqa: BLE001
        pass


def ensure_ids() -> int:
    """给老记录补 mid。返回补了几条。"""
    rows = load()
    fixed = 0
    seq: dict[str, int] = {}
    for r in rows:
        cid = str(r.get("call_id") or "") or new_call_id()
        seq[cid] = seq.get(cid, 0) + 1
        if not r.get("mid"):
            r["mid"] = f"{cid}-{seq[cid]:03d}"
            r["call_id"] = cid
            fixed += 1
    if fixed:
        try:
            CALLS.write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                encoding="utf-8")
        except Exception:                                # noqa: BLE001
            return 0
    return fixed


def caller_of(row: dict) -> str:
    """这条记录是谁说的。"""
    if row.get("role") != "user":
        return "你"
    name = str(row.get("name") or "").strip()
    if name:
        return name
    uid = str(row.get("uid") or "").strip()
    return f"uid{uid}" if uid else "某位来电者"


def load(limit: int = 0) -> list[dict]:
    if not CALLS.exists():
        return []
    try:
        lines = CALLS.read_text(encoding="utf-8").splitlines()
    except Exception:                                    # noqa: BLE001
        return []
    rows: list[dict] = []
    for line in lines[-limit:] if limit else lines:
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def call_block(limit: int = PROMPT_TURNS) -> str:
    """拼成提示词里的一段。没有记录就返回空串。"""
    rows = load(limit=limit)
    if not rows:
        return ""
    lines = ["## 之前打电话说过的", "（下面是电话里说的，不是发消息）"]
    for r in rows:
        ts = str(r.get("ts") or "")[:16].replace("T", " ")
        text = str(r.get("text") or "").strip()
        if not text:
            continue
        who = caller_of(r)
        lines.append(f"[{ts}] 电话里{who}说：{text}")
    if len(lines) <= 2:
        return ""
    return "\n".join(lines)
