"""打电话专用的提示词拼装（只此一条路径，没有兜底）。

人设只有一个来源：prompts/call_<character_id>.md。
session / response 参数只有一个来源：config.enc 的 call.session / call.response。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

DIR = Path(__file__).resolve().parent
PROMPTS_DIR = DIR.parent / "prompts"
WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


class CallConfigError(RuntimeError):
    pass


def persona_path(cfg: dict) -> Path:
    cid = str(cfg.get("character_id") or "")
    if not cid:
        raise CallConfigError("call.character_id 没配")
    return PROMPTS_DIR / f"call_{cid}.md"


def load_persona(cfg: dict) -> str:
    path = persona_path(cfg)
    try:
        return path.read_text("utf-8").strip()
    except OSError as exc:
        raise CallConfigError(f"电话人设文件不存在或读不了：{path}") from exc


def _now_line() -> str:
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    return f"现在时间：{now.strftime('%Y-%m-%d')} {WEEKDAY_CN[now.weekday()]} {now.strftime('%H:%M')}"


def build_instructions(cfg: dict) -> str:
    parts = [
        load_persona(cfg),
        _now_line(),
        "你们在通电话：直接说话，不用打字。每次一到两句，说完就停，等对方回应；"
        "对方说话时不要抢，只有听到明显的停顿才接。",
    ]
    return "\n\n".join(parts)


def _require(cfg: dict, key: str) -> dict:
    value = cfg.get(key)
    if not isinstance(value, dict) or not value:
        raise CallConfigError(f"call.{key} 没配（session.update 的参数要写在 config.enc 里）")
    return dict(value)


def build_session(cfg: dict, mode: str) -> dict:
    session = _require(cfg, "session")
    session["instructions"] = build_instructions(cfg)
    session["voice"] = cfg.get("voice")
    if mode != "vad":
        session["turn_detection"] = None
    return session


def build_response(cfg: dict) -> dict:
    return _require(cfg, "response")
