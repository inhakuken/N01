# -*- coding: utf-8 -*-
"""store.py — 语音记忆桶的存储层。

只做三件事：文件在哪、原始数据怎么读、文本怎么洗。
不调模型，不拼提示词。
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

N01 = Path(__file__).resolve().parent.parent.parent
DATA = N01 / "data"
DAILY = DATA / "voice" / "daily.jsonl"
CHAT_DIR = DATA / "chatlog"
CALLS = DATA / "calls.jsonl"

_B64 = re.compile(r"[A-Za-z0-9+/]{200,}={0,2}")
_DATA_URL = re.compile(r"data:[a-zA-Z]+/[\w.+-]+;base64,[A-Za-z0-9+/=\s]+")
TS_LINE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s*(.+)$")
TS_HEAD = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+(.+)$")


# ---------------------------------------------------------------- 原始数据

def rows_by_day() -> dict[str, list[str]]:
    """按日期收集说过的每一句（聊天 + 电话）。"""
    days: dict[str, list[str]] = {}

    if CHAT_DIR.exists():
        for f in sorted(CHAT_DIR.glob("*.jsonl")):
            try:
                lines = f.read_text(encoding="utf-8").splitlines()
            except Exception:                            # noqa: BLE001
                continue
            for line in lines:
                try:
                    r = json.loads(line)
                except Exception:                        # noqa: BLE001
                    continue
                ts = str(r.get("ts") or "")[:10]
                if len(ts) != 10:
                    continue
                # 两种形状都认：
                #   {"user": "...", "reply": "..."}   一问一答
                #   {"role": "user", "text": "..."}   一条消息一行
                if "user" in r or "reply" in r:
                    u = str(r.get("user") or "").strip()
                    b = str(r.get("reply") or "").strip()
                    if u:
                        days.setdefault(ts, []).append(f"对方：{u}")
                    if b:
                        days.setdefault(ts, []).append(f"空：{b}")
                else:
                    who = "空" if r.get("role") == "assistant" else "对方"
                    txt = str(r.get("text") or "").strip()
                    if txt:
                        days.setdefault(ts, []).append(f"{who}：{txt}")

    if CALLS.exists():
        for line in CALLS.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except Exception:                            # noqa: BLE001
                continue
            ts = str(r.get("ts") or "")[:10]
            if len(ts) != 10:
                continue
            who = ("空" if r.get("role") == "assistant"
                   else str(r.get("name") or "对方"))
            txt = str(r.get("text") or "").strip()
            if txt:
                days.setdefault(ts, []).append(f"（电话）{who}：{txt}")
    return days


# ---------------------------------------------------------------- 要点缓存

def load_raw() -> dict[str, dict]:
    """{"2026-11-05": {"date":…, "n":213, "bullets":[…]}}"""
    out: dict[str, dict] = {}
    if not DAILY.exists():
        return out
    for line in DAILY.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except Exception:                                # noqa: BLE001
            continue
        d = str(r.get("date") or "")
        if d:
            out[d] = r
    return out


def load() -> dict[str, list[str]]:
    """{日期: 要点列表}"""
    out: dict[str, list[str]] = {}
    for d, r in load_raw().items():
        b = [str(x) for x in (r.get("bullets") or []) if str(x).strip()]
        if b:
            out[d] = b
    return out


def save_raw(cache: dict[str, dict]) -> None:
    DAILY.parent.mkdir(parents=True, exist_ok=True)
    with DAILY.open("w", encoding="utf-8") as f:
        for d in sorted(cache):
            f.write(json.dumps(cache[d], ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- 文本清洗

def content_text(content) -> str:
    """一条消息的 content → 纯文本，图片只留占位。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out: list[str] = []
        for part in content:
            if isinstance(part, dict):
                kind = part.get("type")
                if kind == "text":
                    out.append(str(part.get("text") or ""))
                elif kind in ("image_url", "image"):
                    out.append("[图片]")
                elif kind == "input_audio":
                    out.append("[语音]")
            elif isinstance(part, str):
                out.append(part)
        return "\n".join(x for x in out if x)
    return str(content or "")


def clean_line(text: str) -> str:
    """单行：去媒体载荷、去标签、压空格。"""
    s = _DATA_URL.sub("[媒体]", str(text or ""))
    s = _B64.sub("[媒体]", s)
    s = re.sub(r"<[^>]{1,40}>", " ", s)
    return re.sub(r"[ \t]+", " ", s).strip()


def clean_memory(text: str, limit: int = 0) -> str:
    """整段旧事：去载荷、丢掉纯占位行、（可选）超长截断。"""
    s = _DATA_URL.sub("[媒体]", text or "")
    s = _B64.sub("[媒体]", s)
    s = re.sub(r"<[^>]{1,40}>", " ", s)
    s = re.sub(r"[ \t]+", " ", s)

    keep: list[str] = []
    for line in s.splitlines():
        t = line.strip()
        if not t:
            continue
        if t in ("[图片]", "[媒体]", "[语音]"):
            continue
        if re.fullmatch(r"\[\d{4}-\d{2}-\d{2} [\d:]{5,8}\] ?的图：?", t):
            continue
        keep.append(t)
    s = "\n".join(keep)

    if limit > 0 and len(s) > limit:
        s = s[:limit].rstrip() + "\n…（更早的略过）"
    return s


# ---------------------------------------------------------------- 日期工具

def day_of(ts) -> str:
    d = str(ts or "")[:10]
    return d if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) else ""


def relative(day: str) -> str:
    """今天 / 昨天 / 前天 / N 天前"""
    try:
        delta = (date.today() - datetime.strptime(day, "%Y-%m-%d").date()).days
    except Exception:                                    # noqa: BLE001
        return ""
    return {0: "今天", 1: "昨天", 2: "前天"}.get(delta, f"{delta} 天前")


def cutoff(detail_days: int) -> str:
    """明细保留到哪一天（含）。detail_days=2 → 今天和昨天。"""
    n = max(1, int(detail_days or 1))
    return (date.today() - timedelta(days=n - 1)).isoformat()
