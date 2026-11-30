"""时间与逻辑日工具（全项目唯一时间来源）。

约定：所有时间戳带时区；逻辑日以 Asia/Shanghai 04:00 为界。
"""
from __future__ import annotations

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
DAY_START_HOUR = 4
WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def now() -> datetime:
    return datetime.now(TZ)


def iso(dt: datetime | None = None) -> str:
    return (dt or now()).astimezone(TZ).isoformat(timespec="seconds")


def parse_iso(value: str | datetime | None) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.astimezone(TZ)
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def logical_date(dt: datetime | None = None) -> str:
    """04:00 之前的时刻归属前一个逻辑日。"""
    dt = (dt or now()).astimezone(TZ)
    return (dt - timedelta(hours=DAY_START_HOUR)).strftime("%Y-%m-%d")


def day_bounds(logical: str) -> tuple[datetime, datetime]:
    start = datetime.strptime(logical, "%Y-%m-%d").replace(tzinfo=TZ) + timedelta(hours=DAY_START_HOUR)
    return start, start + timedelta(days=1)


def human_day(dt: datetime | None = None) -> str:
    dt = (dt or now()).astimezone(TZ)
    return f"{dt.strftime('%Y-%m-%d')} {WEEKDAY_CN[dt.weekday()]}"


def clock(dt: datetime | None = None) -> str:
    return (dt or now()).astimezone(TZ).strftime("%H:%M")


def human_gap(delta: timedelta | None) -> str:
    """时间差的粗糙口语化：不到 1 分钟 / 18 分钟 / 2 小时 5 分钟 / 3 天。"""
    if delta is None:
        return ""
    secs = int(max(0, delta.total_seconds()))
    if secs < 60:
        return "不到 1 分钟"
    minutes = secs // 60
    if minutes < 60:
        return f"{minutes} 分钟"
    hours, rem_minutes = divmod(minutes, 60)
    if hours < 24:
        # 只差几十分钟时补上分钟，差得久了没必要
        tail = f" {rem_minutes} 分钟" if rem_minutes and hours < 6 else ""
        return f"{hours} 小时{tail}"
    days, rem_hours = divmod(hours, 24)
    tail = f" {rem_hours} 小时" if rem_hours and days < 3 else ""
    return f"{days} 天{tail}"


def human_when(dt: datetime | None, ref: datetime | None = None) -> str:
    """相对逻辑日的口语化时刻：今天 16:47 / 昨天 23:10 / 11-24 08:12。"""
    if dt is None:
        return ""
    dt = dt.astimezone(TZ)
    ref = (ref or now()).astimezone(TZ)
    days = (
        datetime.strptime(logical_date(ref), "%Y-%m-%d")
        - datetime.strptime(logical_date(dt), "%Y-%m-%d")
    ).days
    if days <= 0:
        label = "今天"
    elif days == 1:
        label = "昨天"
    elif days == 2:
        label = "前天"
    else:
        label = dt.strftime("%m-%d")
    return f"{label} {dt.strftime('%H:%M')}"


def today_str() -> str:
    return now().strftime("%Y-%m-%d")


def parse_hhmm(value: str, fallback: time) -> time:
    try:
        hh, mm = value.split(":", 1)
        return time(int(hh), int(mm))
    except Exception:
        return fallback


def in_active_window(current: time, start: time, end: time) -> bool:
    """支持跨午夜的作息窗口。"""
    if start == end:
        return True
    if start < end:
        return start <= current < end
    return current >= start or current < end
