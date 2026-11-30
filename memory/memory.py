# -*- coding: utf-8 -*-
"""memory — SQLite 长期记忆（向量召回 + 每日离线 L1/L2 精炼）。

每个角色一个库：data/<角色>.db。表 dialogs 每行一轮问答。
写：add() / remember()；读：recall_old()（全部桶，放 history[0]）、
recall()（语义召回，放尾部）。
每日精炼：consolidate_day() 把当天对话整理成 L1 画像、日记、承诺和 L2；
L2 读取：get_l1_profile() / get_pending_promises() / get_recent_summaries()，
纯重排召回：recall_l2()。纯标准库，拷走即用。

    from memory import Memory
    mem = Memory(character="角色A")
    await mem.add("晚上吃啥", "整点炸鸡？", "2026-11-18", 0.7,
                  ts="2026-11-18T21:03:00+08:00", user_name="用户甲")
    print(format_block(await mem.recall_old(), "你心里记着的事："))
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import inspect
import json
import logging
import math
import os
import re
import sqlite3
import struct
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

try:
    from .consolidate import (
        as_id_list,
        as_int,
        as_text,
        bigram_jaccard,
        build_consolidate_messages,
        clamp_importance,
        format_l2_block,
        normalize_l2_type,
        parse_consolidate_result,
    )
except ImportError:  # 直接 `python memory.py` 时没有父包，退回同级模块导入
    from consolidate import (  # type: ignore[no-redef]
        as_id_list,
        as_int,
        as_text,
        bigram_jaccard,
        build_consolidate_messages,
        clamp_importance,
        format_l2_block,
        normalize_l2_type,
        parse_consolidate_result,
    )

__version__ = "2.3.1"

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DEFAULT_DB = DATA_DIR / "memory.db"
log = logging.getLogger("memory")


@dataclass(frozen=True)
class Band:
    label: str
    start: int
    end: int
    cap: int
    beta: float = 0.0


@dataclass
class Config:
    tz_offset_hours: float = 8.0
    day_start_hour: int = 4
    dims: int = 1024
    d_max: float = 0.60
    d_min: float = 0.20
    smooth: float = 60.0
    tau: float = 1.5
    touch_min_gap: int = 3600
    recall_budget_tokens: int = 450
    recall_max_items: int = 6
    recall_min_rel: float = 0.30
    recall_max_chars: int = 80
    # L2 细分事实/偏好：每日精炼后最多留多少条活跃记忆、单次召回几条、相关度门槛。
    l2_max_active: int = 100
    l2_max_items: int = 2
    l2_min_rel: float = 0.45
    # L2 重排时给 query 补几轮当天上下文（0 = 不带，避免跨天串味）
    l2_context_turns: int = 2
    dedupe_cosine: float = 0.92
    rewrite_enabled: bool = True
    rewrite_max: int = 3
    rewrite_timeout: float = 3.0
    # 极短句直接拿原句检索（"在吗""摸摸头""嗯嗯"），改写没收益还多花 0.5~1.3 秒。
    # 阈值别调太大：超过 4 字往往带实词（"我们复合吧"要靠改写补出"分手"这类反义词，
    # 否则关键词路失效——memory --selftest 里就有这条用例）。
    rewrite_skip_chars: int = 4
    rewrite_context_chars: int = 1200
    rewrite_context_turns: int = 6
    score_context_turns: int = 4
    rescore_turns: int = 9
    rrf_k: int = 60
    rrf_top: int = 20
    keyword_enabled: bool = True
    keyword_max: int = 50
    keyword_floor: float = 0.9
    rerank_enabled: bool = False
    rerank_top: int = 120
    rerank_weight: float = 0.3
    rerank_replace_rel: bool = False
    rerank_timeout: float = 15.0
    rerank_max_images: int = 6  # 每次重排最多带几张图（接口上限 40，多了只是烧 token）
    block_max_chars: int = 60
    recent_bands: tuple[Band, ...] = (
        Band("最近一周", 0, 7, 20),
        Band("一周到一个月", 7, 30, 12),
        Band("一个月到一年", 30, 365, 28),
        Band("一到五年", 365, 1825, 20),
        Band("五到十年", 1825, 3650, 10),
        Band("十到二十年", 3650, 7300, 6),
        Band("二十年以前", 7300, 10**9, 4),
    )
    recall_beta: float = 0.2
    score_system: str = (
        "你在给一段对话打分，判断这一轮值不值得被记住，不是判断它热不热闹。"
        "客气、字数多、聊得久，都不等于重要。只输出 0.1、0.3、0.5、0.7、0.9 中的一个数字，不解释。"
    )
    score_template: str = (
        "【这一轮是什么】\n"
        "你要打的是【要打分的这一轮】。前面的只是语境；后面的只是看这一轮后来有没有被改口。\n\n"
        "【分数】\n"
        "0.1 应答、语气词、寒暄\n0.3 日常琐事\n0.5 有情绪但不深，或具体的事\n"
        "0.7 明确的情绪、明确的喜欢/讨厌、双方说定的事\n"
        "0.9 表白、承诺、生病受伤家里出事钱、第一次看见自己的脸\n\n"
        "【谁在说】\n{speaker}\n\n【空是谁】\n{persona}\n\n"
        "【前面说过的】\n{context}\n\n【要打分的这一轮】\n{target}\n\n"
        "【这一轮之后发生的事】\n{future}\n\n只输出一个数字。"
    )

    rescore_system: str = "你只负责判断旧对话需不需要重新打分，不扮演任何角色。"
    rescore_template: str = (
        "下面是最近这些对话，从旧到新。标了「上次=」的是已经打过分的；"
        "标了「未打分」的只是给你看后文，不要选它。\n\n"
        "只判断：已经打过分的那些轮次里，哪几轮因为后文改变了意思，需要重新打分？\n"
        "只输出需要重打的编号，用逗号分隔；没有就输出 0。不要解释，不要输出分数。\n\n"
        "【正在说话的人】\n{speaker}\n\n{turns}"
    )

    def tz(self) -> timezone:
        return timezone(timedelta(hours=self.tz_offset_hours))


def sigmoid(x: float) -> float:
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    e = math.exp(x)
    return e / (1.0 + e)


def decay(importance: float, cfg: Config) -> float:
    s = max(0.0, min(1.0, float(importance or 0)))
    return cfg.d_max - (cfg.d_max - cfg.d_min) * s


def activation(times: Sequence[float], now: float, importance: float, cfg: Config) -> float:
    d = decay(importance, cfg)
    total = sum((max(0.0, now - float(t)) + cfg.smooth) ** (-d) for t in times)
    return math.log(total) if total > 0 else -30.0


def pack(vec: Sequence[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack(blob: bytes) -> list[float]:
    return list(struct.unpack(f"<{len(blob) // 4}f", blob))


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def parse_epoch(value: Any, cfg: Config) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=cfg.tz())).timestamp()


def logical_day(ts: float, cfg: Config) -> date:
    return (datetime.fromtimestamp(float(ts), cfg.tz()) - timedelta(hours=cfg.day_start_hour)).date()


def age_in_days(day_label: str, now_ts: float, cfg: Config) -> int:
    try:
        d = date.fromisoformat(str(day_label)[:10])
    except (TypeError, ValueError):
        return 0
    return max(0, (logical_day(now_ts, cfg) - d).days)


def bucket_of(age_days: int, bands: Sequence[Band]) -> int:
    for i, b in enumerate(bands):
        if b.start <= age_days < b.end:
            return i
    return len(bands) - 1


def format_block(items: Sequence[dict], header: str = "你心里记着的事：",
                 user_label: str = "他", assistant_label: str = "我") -> str:
    if not items:
        return ""
    def flat(x: Any) -> str:
        return " ".join(str(x or "").split())
    lines = [header]
    for r in items:
        when = (r.get("happened_at") or "").strip()
        who = (r.get("user_name") or user_label).strip() or user_label
        me = (r.get("assistant_name") or assistant_label).strip() or assistant_label
        lines.append(f"- {f'[{when}] ' if when else ''}{who}：{flat(r.get('user_text'))}")
        if r.get("reply_text"):
            lines.append(f"  {me}：{flat(r['reply_text'])}")
    return "\n".join(lines)


# 带这些词说明句子有指代/时间指代，必须改写才能检索（"上次那个""他说的"）
_ANAPHORA_RE = re.compile(r"[这那哪谁啥他她它]|上次|上回|之前|刚才|以前|记得|提过|说过|那次|那个|这个")


REWRITE_SYSTEM = (
    "你在把一句口语化、含糊的话拆成检索用的材料。不要回答问题。\n"
    "输出两部分：\n"
    "1. 检索式：1~3 条，每条一行，以「检索式：」开头；\n"
    "   - 结合前面几轮，把代词、省略、时间指代补全；\n"
    "   - 一条偏具体的人/物/地点，一条偏事件或场景，必要时再加一条偏情绪；\n"
    "   - 每条是一句自然短语，不超过 20 字。\n"
    "2. 关键词：1~6 个词，逗号分隔，以「关键词：」开头；\n"
    "   - 从原话和前几轮里挑关键名词、动词；\n"
    "   - 再补上它们的同义词、反义词、相关称呼；\n"
    "   - 只按这个格式输出：关键词：词1, 词2, 词3\n"
    "不要解释，不要编号列表，不要举例。"
)

REWRITE_TEMPLATE = """前面几轮：
{context}

当前这句话：{message}

写出用于检索记忆的检索式。"""


def build_rewrite_messages(*, message: str, context: str = "",
                           cfg: Config | None = None) -> list[dict]:
    cfg = cfg or Config()
    return [
        {"role": "system", "content": REWRITE_SYSTEM},
        {"role": "user", "content": REWRITE_TEMPLATE.format(
            context=(context or "（没有前文）")[: cfg.rewrite_context_chars],
            message=message,
        )},
    ]


def parse_rewrite_full(raw: Any, limit: int = 3,
                       kw_limit: int = 8) -> tuple[list[str], list[str]]:
    """把改写输出拆成 (检索式, 关键词)。没有标签时整行当检索式。"""
    queries: list[str] = []
    keywords: list[str] = []
    for line in str(raw or "").splitlines():
        text = line.strip()
        text = re.sub(r"^\s*(?:[-*•]|\d+[.)、])\s*", "", text)
        lab, sep, body = text.partition("：")
        if not sep:
            lab, sep, body = text.partition(":")
        if sep and ("检索式" in lab or "检索" in lab):
            body = body.strip(" \t\"'“”")
            if len(body) >= 2 and body not in queries and len(queries) < limit:
                queries.append(body)
            continue
        if sep and ("关键词" in lab or "关键字" in lab):
            for part in re.split(r"[,，、;；\s]+", body):
                part = part.strip(" \t\"'“”")
                if len(part) >= 2 and part not in keywords and len(keywords) < kw_limit:
                    keywords.append(part)
            continue
        body = text.strip(" \t\"'“”")
        if len(body) >= 2 and body not in queries and len(queries) < limit:
            queries.append(body)
    return queries, keywords


def parse_rewrite(raw: Any, limit: int = 3) -> list[str]:
    """兼容接口：只返回检索式。"""
    return parse_rewrite_full(raw, limit)[0]


SCORE_VALUES = (0.1, 0.3, 0.5, 0.7, 0.9)


def build_score_messages(*, target: str, context: str = "", future: str = "",
                         persona: str = "", speaker: str = "",
                         cfg: Config | None = None) -> list[dict]:
    cfg = cfg or Config()
    body = cfg.score_template.format(
        context=context or "（没有）", target=target, future=future or "（没有后文）",
        persona=persona or "（没提供人设）", speaker=speaker or "（不知道是谁）",
    )
    return [{"role": "system", "content": cfg.score_system}, {"role": "user", "content": body}]


def parse_score(raw: Any) -> float:
    text = str(raw or "")
    for value in SCORE_VALUES:
        if f"{value:g}" in text:
            return value
    for token in text.replace("，", " ").replace(",", " ").split():
        try:
            value = float(token)
        except ValueError:
            continue
        if 0.0 <= value <= 1.0:
            return round(value, 2)
    return 0.5


_DECIMAL = re.compile(r"\d+\.\d+")
_LIST_MARK = re.compile(r"(?m)^\s*\d+\s*[.)]\s+")
_TURN_REF = re.compile(r"第\s*(\d+(?:\s*[,，、]\s*\d+)*)\s*轮")


def build_rescore_messages(*, turns: str, speaker: str = "",
                           cfg: Config | None = None) -> list[dict]:
    cfg = cfg or Config()
    body = cfg.rescore_template.format(speaker=speaker or "（不知道是谁）", turns=turns)
    return [{"role": "system", "content": cfg.rescore_system},
            {"role": "user", "content": body}]


def parse_rescore(raw: Any) -> list[int]:
    """从复评输出里取出要重打的轮次编号（1 起，去重，0 视为没有）。"""
    s = unicodedata.normalize("NFKC", str(raw or ""))
    s = _DECIMAL.sub(" ", s)

    def uniq(nums: Iterable[str]) -> list[int]:
        out: list[int] = []
        for n in nums:
            v = int(n)
            if v > 0 and v not in out:
                out.append(v)
        return out

    if re.fullmatch(r"[\s\d,，、;；]*", s) and re.search(r"\d", s):
        return uniq(re.findall(r"\d+", s))
    refs = [x for one in _TURN_REF.findall(s) for x in re.findall(r"\d+", one)]
    if refs:
        return uniq(refs)
    return uniq(re.findall(r"\d+", _LIST_MARK.sub("", s)))


def _safe_name(name: str) -> str:
    clean = "".join(c for c in str(name) if c.isalnum() or c in "-_")
    return clean or "char_1"


def _db_path(db_path: str | Path | None, character: str) -> Path | str:
    if db_path is None:
        db_path = DATA_DIR / f"{_safe_name(character)}.db"
    if str(db_path) == ":memory:":
        return ":memory:"
    path = Path(db_path)
    if not path.is_absolute():
        path = BASE_DIR / path
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        probe = path.parent / ".write_test"
        probe.write_text("ok", "utf-8")
        probe.unlink()
        return path
    except OSError:
        for base in (os.environ.get("LOCALAPPDATA"), tempfile.gettempdir()):
            if not base:
                continue
            try:
                fallback = Path(base) / "memory" / path.name
                fallback.parent.mkdir(parents=True, exist_ok=True)
                return fallback
            except OSError:
                continue
    raise OSError(f"找不到可写目录：{path}")


class Memory:
    """SQLite 长期记忆。每个角色一个库，一个 Memory 实例对应一个角色。"""

    def __init__(self, db_path: str | Path | None = None, embed: Callable[[str], Any] | None = None,
                 config: Config | None = None, character: str = "char_1",
                 chat: Callable[[str, str], Any] | None = None,
                 rerank: Callable[[str, list[str]], Any] | None = None):
        self.cfg = config or Config()
        self.character = _safe_name(character)
        self.embed_fn = embed
        self.chat_fn = chat
        self.rerank_fn = rerank
        # L2 纯重排召回读取这个私有钩子；保留 rerank_fn 以兼容旧调用方。
        self._rerank = rerank
        self.db_path = str(_db_path(db_path, character))
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        # Windows 上 TEMP 常常是 8.3 短路径（INHAKU~1），SQLite 建临时文件会失败，
        # 大事务（比如整表回填/大批量更新）会报 "unable to open database file"。
        self._conn.execute("PRAGMA temp_store=MEMORY")
        self._create_schema()

    def __enter__(self) -> "Memory":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def close(self) -> None:
        self.checkpoint()
        self._conn.close()

    @staticmethod
    def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}

    def _ensure_column(self, table: str, column: str, ddl: str) -> bool:
        """幂等加列：已存在就跳过，返回是否真的加过。"""
        if column in self._columns(self._conn, table):
            return False
        self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
        return True

    def _rebuild_l1_profile(self) -> None:
        """旧表是 CHECK(id=1) 的单行表，升级为 user_id 主键的分区表。"""
        cols = self._columns(self._conn, "l1_profile")
        if not cols:
            self._conn.execute(
                "CREATE TABLE l1_profile("
                " user_id TEXT PRIMARY KEY,"
                " content TEXT NOT NULL DEFAULT '',"
                " updated_day TEXT NOT NULL DEFAULT '',"
                " updated_at REAL NOT NULL DEFAULT 0)")
            return
        if "user_id" in cols:
            return
        self._conn.executescript(
            """
            BEGIN IMMEDIATE;
            DROP TABLE IF EXISTS l1_profile_new;
            CREATE TABLE l1_profile_new(
                user_id TEXT PRIMARY KEY,
                content TEXT NOT NULL DEFAULT '',
                updated_day TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL DEFAULT 0
            );
            INSERT OR REPLACE INTO l1_profile_new(user_id,content,updated_day,updated_at)
                SELECT '',content,updated_day,updated_at FROM l1_profile;
            DROP TABLE l1_profile;
            ALTER TABLE l1_profile_new RENAME TO l1_profile;
            COMMIT;
            """
        )

    def _rebuild_daily_summaries(self) -> None:
        """旧表主键是 day，升级为 (day, user_id)。"""
        cols = self._columns(self._conn, "daily_summaries")
        if not cols:
            self._conn.execute(
                "CREATE TABLE daily_summaries("
                " day TEXT NOT NULL,"
                " user_id TEXT NOT NULL DEFAULT '',"
                " content TEXT NOT NULL,"
                " created_at REAL NOT NULL,"
                " PRIMARY KEY(day, user_id))")
            return
        if "user_id" in cols:
            return
        self._conn.executescript(
            """
            BEGIN IMMEDIATE;
            DROP TABLE IF EXISTS daily_summaries_new;
            CREATE TABLE daily_summaries_new(
                day TEXT NOT NULL,
                user_id TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY(day, user_id)
            );
            INSERT OR REPLACE INTO daily_summaries_new(day,user_id,content,created_at)
                SELECT day,'',content,created_at FROM daily_summaries;
            DROP TABLE daily_summaries;
            ALTER TABLE daily_summaries_new RENAME TO daily_summaries;
            COMMIT;
            """
        )

    def _create_schema(self) -> None:
        """建表 + 幂等迁移。

        分区模型：一个角色一个库（memory/data/<cid>.db），库内所有业务表用
        user_id 区分租户；user_id='' 是该角色的公共层，读取时用 IN ('', ?)。
        注意：vectors 原有的 owner_id 仍然指向 dialogs.id / attachments.msg_id，
        新增的 user_id 才是租户字段，两者语义不同。
        """
        conn = self._conn
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS dialogs(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_text TEXT NOT NULL,
                reply_text TEXT DEFAULT '',
                user_name TEXT DEFAULT '',
                assistant_name TEXT DEFAULT '',
                happened_at TEXT DEFAULT '',
                importance REAL DEFAULT 0.5,
                times TEXT DEFAULT '[]',
                day TEXT,
                created_at TEXT,
                user_id TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS attachments(
                msg_id TEXT PRIMARY KEY,
                day TEXT NOT NULL,
                happened_at TEXT DEFAULT '',
                kind TEXT NOT NULL,
                mime TEXT NOT NULL,
                b64 TEXT NOT NULL,
                width INTEGER,
                height INTEGER,
                duration_ms INTEGER,
                caption TEXT DEFAULT '',
                created_at TEXT,
                user_id TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS vectors(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                owner_id TEXT NOT NULL,
                day TEXT DEFAULT '',
                happened_at TEXT DEFAULT '',
                vec BLOB NOT NULL,
                user_id TEXT NOT NULL DEFAULT '',
                UNIQUE(kind, owner_id)
            );
            CREATE TABLE IF NOT EXISTS promises(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                content TEXT NOT NULL,
                due_date TEXT,
                kind TEXT NOT NULL DEFAULT 'todo',
                status TEXT NOT NULL DEFAULT 'pending',
                created_day TEXT NOT NULL,
                updated_day TEXT NOT NULL,
                user_id TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS l2_memories(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type TEXT NOT NULL,
                content TEXT NOT NULL,
                importance REAL NOT NULL DEFAULT 0.5,
                recall_count INTEGER NOT NULL DEFAULT 0,
                last_recalled_at REAL NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'active',
                created_day TEXT NOT NULL,
                updated_day TEXT NOT NULL,
                user_id TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS users_meta(
                user_id TEXT PRIMARY KEY,
                nickname TEXT NOT NULL DEFAULT '',
                relation_summary TEXT NOT NULL DEFAULT '',
                first_seen_day TEXT NOT NULL DEFAULT '',
                last_seen_day TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS user_stereotypes(
                user_id TEXT PRIMARY KEY,
                stereotype_text TEXT NOT NULL DEFAULT '',
                last_analyzed_dialog_id INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT 0
            );
            """
        )

        # ---- 存量库补列（顺序：先补列，再建依赖这些列的索引）----
        for table, column, ddl in (
            ("dialogs", "user_name", "TEXT DEFAULT ''"),
            ("dialogs", "assistant_name", "TEXT DEFAULT ''"),
            ("dialogs", "happened_at", "TEXT DEFAULT ''"),
            ("dialogs", "user_id", "TEXT NOT NULL DEFAULT ''"),
            ("attachments", "user_id", "TEXT NOT NULL DEFAULT ''"),
            ("vectors", "user_id", "TEXT NOT NULL DEFAULT ''"),
            ("promises", "kind", "TEXT NOT NULL DEFAULT 'todo'"),
            ("promises", "user_id", "TEXT NOT NULL DEFAULT ''"),
            ("l2_memories", "user_id", "TEXT NOT NULL DEFAULT ''"),
        ):
            self._ensure_column(table, column, ddl)

        idx = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_turn'").fetchone()
        if idx and "happened_at" not in (idx[0] or ""):
            conn.execute("DROP INDEX idx_turn")
        conn.executescript(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_turn
                ON dialogs(user_text, reply_text, happened_at);
            CREATE INDEX IF NOT EXISTS idx_att_day ON attachments(day);
            CREATE INDEX IF NOT EXISTS idx_vec_kind ON vectors(kind);
            CREATE INDEX IF NOT EXISTS idx_promise_status ON promises(status);
            CREATE INDEX IF NOT EXISTS idx_l2_status ON l2_memories(status);
            CREATE INDEX IF NOT EXISTS idx_dialogs_user_day ON dialogs(user_id, day);
            CREATE INDEX IF NOT EXISTS idx_attachments_user_day ON attachments(user_id, day);
            CREATE INDEX IF NOT EXISTS idx_vectors_user_kind ON vectors(user_id, kind, day);
            CREATE INDEX IF NOT EXISTS idx_l2_user_status ON l2_memories(user_id, status);
            CREATE INDEX IF NOT EXISTS idx_promises_user_status ON promises(user_id, status, kind);
            """
        )

        # ---- 单行/单日主键表重建 ----
        self._rebuild_l1_profile()
        self._rebuild_daily_summaries()
        conn.commit()

    # ---------------- 用户索引（角色认识的人） ----------------
    def touch_user(self, user_id: str, nickname: str = "", day: str = "") -> None:
        """写入/更新 users_meta：昵称最近一次非空值优先，首末见日取 min/max。"""
        uid = str(user_id or "").strip()
        if not uid:
            return
        day = day or logical_day(time.time(), self.cfg).isoformat()
        now = time.time()
        row = self._conn.execute(
            "SELECT nickname,first_seen_day,last_seen_day FROM users_meta WHERE user_id=?",
            (uid,),
        ).fetchone()
        if row is None:
            self._conn.execute(
                "INSERT INTO users_meta(user_id,nickname,relation_summary,"
                "first_seen_day,last_seen_day,updated_at) VALUES(?,?,'',?,?,?)",
                (uid, nickname or "", day, day, now),
            )
        else:
            first = row["first_seen_day"] or day
            last = row["last_seen_day"] or day
            if day and (not first or day < first):
                first = day
            if day and (not last or day > last):
                last = day
            nick = nickname or row["nickname"] or ""
            self._conn.execute(
                "UPDATE users_meta SET nickname=?,first_seen_day=?,last_seen_day=?,updated_at=?"
                " WHERE user_id=?",
                (nick, first, last, now, uid),
            )
        self._conn.commit()

    def get_user_meta(self, user_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT user_id,nickname,relation_summary,first_seen_day,last_seen_day,updated_at"
            " FROM users_meta WHERE user_id=?", (str(user_id or ""),)
        ).fetchone()
        return dict(row) if row else None

    def list_users_meta(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT user_id,nickname,relation_summary,first_seen_day,last_seen_day,updated_at"
            " FROM users_meta ORDER BY last_seen_day DESC, user_id ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def day_user_ids(self, day: str) -> list[str]:
        rows = self._conn.execute(
            "SELECT DISTINCT user_id FROM dialogs WHERE day=? AND user_id<>''"
            " ORDER BY user_id", (str(day),)
        ).fetchall()
        return [str(r[0]) for r in rows]

    # ---------------- 读写辅助 ----------------
    @staticmethod
    def _scope(user_id: str | None, column: str = "user_id") -> tuple[str, list]:
        """None = 不过滤（控制台/独立使用）；'' = 仅公共层；其它 = 公共层 + 本人。"""
        if user_id is None:
            return "", []
        return f" AND {column} IN ('', ?)", [str(user_id)]

    def checkpoint(self) -> None:
        """把 WAL 合并回主库并截断，避免 -wal 无限膨胀。"""
        try:
            self._conn.commit()
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        except Exception:
            log.warning("WAL checkpoint 失败: %s", self.db_path, exc_info=True)

    def save_l1_profile(self, content: str, day: str, user_id: str = "") -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO l1_profile(user_id,content,updated_day,updated_at)"
            " VALUES(?,?,?,?)",
            (str(user_id or ""), content or "", str(day or ""), time.time()),
        )
        self._conn.commit()

    def save_daily_summary(self, day: str, content: str, user_id: str = "") -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO daily_summaries(day,user_id,content,created_at)"
            " VALUES(?,?,?,?)",
            (str(day or ""), str(user_id or ""), content or "", time.time()),
        )
        self._conn.commit()

    # ---------------- 主观刻板印象 ----------------
    def get_stereotype(self, user_id: str) -> dict:
        """某用户当前的主观刻板印象与下一次增量分析的游标。"""
        row = self._conn.execute(
            "SELECT user_id,stereotype_text,last_analyzed_dialog_id,updated_at"
            " FROM user_stereotypes WHERE user_id=?",
            (str(user_id or ""),),
        ).fetchone()
        if not row:
            return {"user_id": str(user_id or ""), "stereotype_text": "",
                    "last_analyzed_dialog_id": 0, "updated_at": 0.0}
        return {
            "user_id": row["user_id"],
            "stereotype_text": row["stereotype_text"] or "",
            "last_analyzed_dialog_id": int(row["last_analyzed_dialog_id"] or 0),
            "updated_at": float(row["updated_at"] or 0),
        }

    def save_stereotype(self, user_id: str, stereotype_text: str,
                        last_analyzed_dialog_id: int) -> None:
        uid = str(user_id or "")
        if not uid:
            raise ValueError("user_id 不能为空：公共层不写刻板印象")
        self._conn.execute(
            "INSERT INTO user_stereotypes(user_id,stereotype_text,"
            "last_analyzed_dialog_id,updated_at) VALUES(?,?,?,?)"
            " ON CONFLICT(user_id) DO UPDATE SET"
            " stereotype_text=excluded.stereotype_text,"
            " last_analyzed_dialog_id=excluded.last_analyzed_dialog_id,"
            " updated_at=excluded.updated_at",
            (uid, stereotype_text or "", max(0, int(last_analyzed_dialog_id)), time.time()),
        )
        self._conn.commit()

    def get_dialogs_after(self, user_id: str, after_id: int,
                          limit: int = 80) -> list[dict]:
        """游标之后的对话，按 id 正序。"""
        rows = self._conn.execute(
            "SELECT id,user_text,reply_text,user_name,assistant_name,"
            "happened_at,importance,day FROM dialogs"
            " WHERE user_id=? AND id>? ORDER BY id ASC LIMIT ?",
            (str(user_id or ""), max(0, int(after_id)), max(1, int(limit))),
        ).fetchall()
        return [dict(r) for r in rows]

    def count_dialogs_after(self, user_id: str, after_id: int) -> int:
        return int(self._conn.execute(
            "SELECT COUNT(*) FROM dialogs WHERE user_id=? AND id>?",
            (str(user_id or ""), max(0, int(after_id))),
        ).fetchone()[0])

    async def embed(self, text: str) -> list[float]:
        if self.embed_fn:
            vec = await self.embed_fn(text)
            if vec:
                return vec
        vec = [0.0] * self.cfg.dims
        grams = list(text) + [text[i:i + 2] for i in range(max(1, len(text) - 1))]
        for g in grams:
            h = int(hashlib.md5(g.encode("utf-8")).hexdigest()[:8], 16)
            vec[h % self.cfg.dims] += 1.0 if (h >> 8) % 2 else -1.0
        return vec

    async def add(self, user_text: str, reply_text: str = "", day: str = "",
                  importance: float | None = None, ts: float | str | None = None,
                  user_name: str = "", assistant_name: str = "",
                  user_id: str = "") -> bool:
        user_text = (user_text or "").strip()
        reply_text = (reply_text or "").strip()
        uid = str(user_id or "")
        if len(user_text) < 2:
            return False
        importance = 0.5 if importance is None else max(0.1, min(1.0, float(importance)))
        when = (parse_epoch(ts, self.cfg) if ts is not None else None) or time.time()
        day = day or logical_day(when, self.cfg).isoformat()
        iso = datetime.fromtimestamp(when, self.cfg.tz()).strftime("%Y-%m-%d %H:%M")
        if self._conn.execute(
            "SELECT 1 FROM dialogs WHERE user_text=? AND reply_text=? AND happened_at=?",
            (user_text, reply_text, iso),
        ).fetchone():
            return False
        vec = await self.embed(user_text)
        cur = self._conn.execute(
            "INSERT INTO dialogs(user_text,reply_text,user_name,assistant_name,happened_at,"
            "importance,times,day,created_at,user_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (user_text, reply_text, user_name, assistant_name, iso,
             importance, json.dumps([when]), day, day, uid),
        )
        self._conn.execute(
            "INSERT OR REPLACE INTO vectors(kind,owner_id,day,happened_at,vec,user_id)"
            " VALUES('text',?,?,?,?,?)",
            (str(cur.lastrowid), day, iso, pack(vec), uid),
        )
        self._conn.commit()
        if uid:
            self.touch_user(uid, user_name, day)
        return True

    # ---------------- 附件（多模态） ----------------
    def add_attachment(self, *, msg_id: str, day: str, kind: str, mime: str, data_b64: str,
                       happened_at: str = "", meta: dict | None = None,
                       caption: str = "", vec: Sequence[float] | None = None,
                       user_id: str = "") -> bool:
        """把一条消息的附件（图片/语音）以 base64 存进同一个库。

        内容不进 dialogs：附件和"这一轮说了什么"是一对多关系，单独一张表更干净。
        vec 是附件本身的向量（qwen3-vl-embedding，图文同空间），没算就先留空。
        """
        if not (msg_id and day and kind and mime and data_b64):
            return False
        meta = meta or {}
        uid = str(user_id or "")
        self._conn.execute(
            "INSERT OR REPLACE INTO attachments(msg_id,day,happened_at,kind,mime,b64,"
            "width,height,duration_ms,caption,created_at,user_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                msg_id, day, happened_at, kind, mime, data_b64,
                meta.get("width"), meta.get("height"), meta.get("duration_ms"),
                (caption or "").strip(),
                datetime.fromtimestamp(time.time(), self.cfg.tz()).strftime("%Y-%m-%d %H:%M"),
                uid,
            ),
        )
        self._conn.commit()
        if uid:
            self.touch_user(uid, "", day)
        return True

    def set_attachment_vec(self, msg_id: str, vec: Sequence[float]) -> None:
        row = self._conn.execute(
            "SELECT kind,day,happened_at,user_id FROM attachments WHERE msg_id=?", (msg_id,)
        ).fetchone()
        if not row:
            return
        self._conn.execute(
            "INSERT OR REPLACE INTO vectors(kind,owner_id,day,happened_at,vec,user_id)"
            " VALUES(?,?,?,?,?,?)",
            (row["kind"], msg_id, row["day"] or "", row["happened_at"] or "",
             pack(vec), row["user_id"] or ""),
        )
        self._conn.commit()

    def list_attachments(self, day: str | None = None, limit: int = 200) -> list[dict]:
        sql = ("SELECT a.msg_id,a.day,a.happened_at,a.kind,a.mime,a.width,a.height,"
               "a.duration_ms,a.caption,length(a.b64) AS b64_len,"
               "(v.id IS NOT NULL) AS has_vec FROM attachments a"
               " LEFT JOIN vectors v ON v.owner_id=a.msg_id AND v.kind=a.kind")
        args: tuple = ()
        if day:
            sql += " WHERE a.day=?"
            args = (day,)
        rows = self._conn.execute(sql + " ORDER BY a.day DESC, a.happened_at DESC LIMIT ?", args + (limit,))
        return [dict(r) for r in rows]

    def get_attachment(self, msg_id: str) -> dict | None:
        row = self._conn.execute("SELECT * FROM attachments WHERE msg_id=?", (msg_id,)).fetchone()
        return dict(row) if row else None

    def attachment_stats(self) -> dict:
        row = self._conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(length(b64)),0) FROM attachments"
        ).fetchone()
        with_vec = self._conn.execute(
            "SELECT COUNT(*) FROM attachments a"
            " JOIN vectors v ON v.owner_id=a.msg_id AND v.kind=a.kind"
        ).fetchone()[0]
        kinds = {r[0]: r[1] for r in self._conn.execute(
            "SELECT kind, COUNT(*) FROM attachments GROUP BY kind")}
        return {
            "count": row[0] or 0,
            "b64_chars": row[1] or 0,
            "with_vec": with_vec or 0,
            "kinds": kinds,
        }

    async def remember(self, day: str, messages: Iterable[dict],
                       importance: float | None = None, user_id: str = "") -> int:
        pairs: list[tuple[str, str, Any]] = []
        pending, pending_ts = "", None
        for m in messages:
            text = (m.get("content") or "").strip()
            if not text:
                continue
            if m.get("role") == "user":
                if pending:
                    pairs.append((pending, "", pending_ts))
                pending, pending_ts = text, m.get("created_at")
            else:
                pairs.append((pending or "", text, pending_ts))
                pending, pending_ts = "", None
        if pending:
            pairs.append((pending, "", pending_ts))
        added = 0
        for user_text, reply, ts in pairs:
            if user_text and await self.add(user_text, reply, day, importance,
                                            ts=ts, user_id=user_id):
                added += 1
        return added

    def set_score(self, mid: int, importance: float) -> bool:
        cur = self._conn.execute("UPDATE dialogs SET importance=? WHERE id=?",
                                 (max(0.1, min(1.0, float(importance))), int(mid)))
        self._conn.commit()
        return cur.rowcount > 0

    def _candidates(self, now: float, user_id: str | None = None) -> list[dict]:
        """候选池：对话轮 + 附件（图/视频），同一个池子、同一套向量空间。

        附件是 qwen3-vl-embedding 直接编码的图/视频向量，和 query 文本同空间，
        所以能和对话轮一起参与余弦、RRF、重排；id 用 "att:<msg_id>" 与对话轮区分。

        user_id：None = 全库（控制台/旧调用）；'' = 仅公共层；其它 = 公共层 + 本人。
        向量必须在粗排前就按租户过滤，否则别人高相似度的向量会挤占 Top-K。
        """
        scope_dialog, args_dialog = self._scope(user_id, "d.user_id")
        scope_vec, args_vec = self._scope(user_id, "v.user_id")
        scope_att, args_att = self._scope(user_id, "a.user_id")
        scope_att_vec, args_att_vec = self._scope(user_id, "v.user_id")
        out = []
        for row in self._conn.execute(
            "SELECT d.id,d.user_text,d.reply_text,d.user_name,d.assistant_name,d.happened_at,"
            "d.importance,d.times,d.day,v.vec FROM dialogs d"
            " LEFT JOIN vectors v ON v.kind='text' AND v.owner_id=CAST(d.id AS TEXT)"
            + scope_vec
            + " WHERE 1=1" + scope_dialog,
            tuple(args_vec) + tuple(args_dialog),
        ):
            try:
                times = json.loads(row["times"] or "[]")
            except json.JSONDecodeError:
                times = []
            out.append({
                "id": row["id"], "user_text": row["user_text"], "reply_text": row["reply_text"],
                "user_name": row["user_name"], "assistant_name": row["assistant_name"],
                "happened_at": row["happened_at"],
                "vec": unpack(row["vec"]) if row["vec"] else [],
                "times": times, "importance": row["importance"],
                "b": activation(times, now, row["importance"], self.cfg),
                "age": age_in_days(row["day"], now, self.cfg),
            })
        for row in self._conn.execute(
            "SELECT a.msg_id,a.day,a.happened_at,a.kind,a.caption,v.vec FROM attachments a"
            " JOIN vectors v ON v.owner_id=a.msg_id AND v.kind=a.kind"
            + scope_att_vec
            + " WHERE 1=1" + scope_att,
            tuple(args_att_vec) + tuple(args_att),
        ):
            labels = {"image": "（发来一张图）", "voice": "（发来一段语音）", "video": "（发来一段视频）"}
            label = (row["caption"] or "").strip() or labels.get(row["kind"], "（附件）")
            # 附件也要有"活跃度"：拿它自己的时间当成"被见过一次"，
            # 否则 times 为空会让 activation 掉到 -30，永远排不到前面。
            when = parse_epoch(row["happened_at"], self.cfg) or 0.0
            shown = row["happened_at"] or ""
            if "T" in shown:
                try:
                    shown = datetime.fromisoformat(shown).strftime("%Y-%m-%d %H:%M")
                except ValueError:
                    pass
            out.append({
                "id": f"att:{row['msg_id']}",
                "user_text": label, "reply_text": "",
                "user_name": "", "assistant_name": "",
                "happened_at": shown,
                "vec": unpack(row["vec"]),
                "times": [when] if when else [], "importance": 0.5,
                "b": activation([when] if when else [], now, 0.5, self.cfg),
                "age": age_in_days(row["day"], now, self.cfg),
                "attachment": row["kind"],
            })
        return out

    def _rerank_docs(self, pool: list[dict]) -> list[dict]:
        """把候选转成重排器的文档：对话轮是文本，图/视频直接把内容送过去。

        多模态模型（qwen3-vl-rerank）能看图，所以附件不该只喂「（发来一张图）」这种占位。
        图片按 rerank_max_images 限个数（接口上限 40，实际也没必要全送）。
        """
        docs: list[dict] = []
        used_images = 0
        for c in pool:
            cid = str(c["id"])
            if c.get("attachment") and cid.startswith("att:"):
                row = self._conn.execute(
                    "SELECT kind,mime,b64 FROM attachments WHERE msg_id=?", (cid[4:],)
                ).fetchone()
                if row and row["kind"] == "image" and used_images < self.cfg.rerank_max_images:
                    docs.append({"image": f"data:{row['mime']};base64,{row['b64']}"})
                    used_images += 1
                    continue
                if row and row["kind"] == "video":
                    # 视频只收公网 URL，本地 base64 送不了，退化成文字标注
                    docs.append({"text": f"{c['happened_at']} （发来一段视频）"})
                    continue
            docs.append({"text": f"{c['happened_at']} {c['user_text']}｜{c['reply_text']}"})
        return docs

    def _needs_rewrite(self, query: str) -> bool:
        """短句且没有指代/时间指代时没必要改写——原句本身就是好检索式。"""
        q = (query or "").strip()
        if not q:
            return False
        if len(q) > self.cfg.rewrite_skip_chars:
            return True
        return bool(_ANAPHORA_RE.search(q))

    async def _rewrite_queries(self, query: str, context: str) -> tuple[list[str], list[str]]:
        if not (self.cfg.rewrite_enabled and self.chat_fn) or not self._needs_rewrite(query):
            return [query], []
        try:
            messages = build_rewrite_messages(message=query, context=context, cfg=self.cfg)
            raw = await asyncio.wait_for(
                self.chat_fn(messages[0]["content"], messages[1]["content"]),
                timeout=self.cfg.rewrite_timeout,
            )
            queries, keywords = parse_rewrite_full(raw, self.cfg.rewrite_max)
        except Exception:
            log.warning("检索式改写失败，退回原句")
            queries, keywords = [], []
        return (queries or [query]), keywords

    async def recall(self, query: str, budget_tokens: int | None = None,
                     max_items: int | None = None, min_rel: float | None = None,
                     max_chars: int | None = None, now: float | None = None,
                     context: str = "", touch: bool = True,
                     user_id: str | None = None) -> list[dict]:
        cfg = self.cfg
        budget = cfg.recall_budget_tokens if budget_tokens is None else budget_tokens
        limit = cfg.recall_max_items if max_items is None else max_items
        min_rel = cfg.recall_min_rel if min_rel is None else min_rel
        max_chars = cfg.recall_max_chars if max_chars is None else max_chars
        now = time.time() if now is None else float(now)

        cands = self._candidates(now, user_id)
        if not cands:
            return []
        queries, keywords = await self._rewrite_queries(query, context)
        # 多条检索式的向量并行算（原来是串行 await，3 条就白白多花 0.7 秒）
        vectors = await asyncio.gather(*(self.embed(q) for q in queries))

        # 每路各自打分，取各自 top，再按名次做 RRF
        per_query: list[list[tuple[float, dict]]] = []
        for v in vectors:
            scored = [(cosine(v, c["vec"]) if c["vec"] else 0.0, c) for c in cands]
            scored.sort(key=lambda x: -x[0])
            per_query.append(scored[: self.cfg.rrf_top])

        rrf: dict[int, float] = {}
        best_rel: dict[int, float] = {}
        for scored in per_query:
            for rank, (rel, c) in enumerate(scored, 1):
                cid_ = c["id"]
                rrf[cid_] = rrf.get(cid_, 0.0) + 1.0 / (self.cfg.rrf_k + rank)
                best_rel[cid_] = max(best_rel.get(cid_, 0.0), rel)
        # 关键词路：字面命中的记忆，按“最近优先”当作一路名次
        if self.cfg.keyword_enabled and keywords:
            hit_count = 0
            for kw in keywords:
                needle = kw.casefold()
                matches = sorted(
                    (c for c in cands
                     if needle in (c["user_text"] or "").casefold()),
                    key=lambda x: x["age"],
                )
                for rank, c in enumerate(matches, 1):
                    rrf[c["id"]] = rrf.get(c["id"], 0.0) + 1.0 / (self.cfg.rrf_k + rank)
                    c["kw"] = True
                    c["sim"] = max(c.get("sim", 0.0), self.cfg.keyword_floor)
                    hit_count += 1
                    if hit_count >= self.cfg.keyword_max:
                        break
                if hit_count >= self.cfg.keyword_max:
                    break

        top = max(rrf.values()) if rrf else 1.0
        for c in cands:
            c["rel"] = best_rel.get(c["id"], 0.0)
            c["sim"] = rrf.get(c["id"], 0.0) / top if top else 0.0

        # 重排：对进了 RRF 的候选再打一遍分
        if cfg.rerank_enabled and self.rerank_fn:
            pool = sorted((c for c in cands if c["id"] in rrf), key=lambda x: -x["sim"])
            pool = pool[: cfg.rerank_top]
            docs = self._rerank_docs(pool)
            try:
                scores = await asyncio.wait_for(
                    self.rerank_fn(query, docs), timeout=cfg.rerank_timeout
                )
            except Exception:
                log.warning("重排失败，沿用 RRF 排序")
                scores = []
            if isinstance(scores, list) and len(scores) == len(pool):
                for c, score in zip(pool, scores):
                    score = max(0.0, min(1.0, float(score)))
                    if cfg.rerank_replace_rel:
                        c["rel"] = score
                    c["sim"] = (1 - cfg.rerank_weight) * c["sim"] + cfg.rerank_weight * score

        med = sorted(c["b"] for c in cands)[len(cands) // 2]
        beta = cfg.recall_beta
        for c in cands:
            c["score"] = ((1 - beta) * max(0.0, min(1.0, c["sim"]))
                          + beta * sigmoid((c["b"] - med) / cfg.tau))
        order = sorted(cands, key=lambda x: -x["score"])

        picked, used = [], 0
        for c in order:
            if len(picked) >= limit:
                break
            if c["rel"] < min_rel and not c.get("kw"):
                continue
            if any(cosine(c["vec"], s["vec"]) > cfg.dedupe_cosine
                   for s in picked if s["vec"] and c["vec"]):
                continue
            user_text = c["user_text"][:max_chars] + ("…" if len(c["user_text"]) > max_chars else "")
            reply_text = c["reply_text"][:max_chars] + ("…" if len(c["reply_text"]) > max_chars else "")
            cost = len(user_text) + len(reply_text)
            if used + cost > budget:
                continue
            used += cost
            picked.append({**c, "user_text": user_text, "reply_text": reply_text})
        picked.sort(key=lambda x: -x["score"])

        if not touch:
            return picked
        for p in picked:
            if not isinstance(p["id"], int):
                continue  # 附件（"att:<msg_id>"）没有 times 字段，不参与"被翻出来"的计数
            last = p["times"][-1] if p["times"] else 0
            if now - float(last) < cfg.touch_min_gap:
                continue
            p["times"] = (p["times"] + [now])[-50:]
            self._conn.execute("UPDATE dialogs SET times=? WHERE id=?", (json.dumps(p["times"]), p["id"]))
        self._conn.commit()
        return picked

    async def recall_old(self, max_chars: int | None = None, now: float | None = None,
                         max_items: int | None = None,
                         user_id: str | None = None) -> list[dict]:
        cfg = self.cfg
        max_chars = cfg.block_max_chars if max_chars is None else max_chars
        now = time.time() if now is None else float(now)
        buckets: dict[int, list[dict]] = {}
        for c in self._candidates(now, user_id):
            buckets.setdefault(bucket_of(c["age"], cfg.recent_bands), []).append(c)
        out: list[dict] = []
        for key in sorted(buckets):
            group = sorted(buckets[key], key=lambda x: -x["b"])
            cap = cfg.recent_bands[key].cap
            for c in (group if cap <= 0 else group[:cap]):
                out.append({
                    **c,
                    "user_text": c["user_text"][:max_chars] + ("…" if len(c["user_text"]) > max_chars else ""),
                    "reply_text": c["reply_text"][:max_chars] + ("…" if len(c["reply_text"]) > max_chars else ""),
                })
        out.sort(key=lambda x: -x["b"])
        return out if max_items is None else out[:max_items]

    # ---------------- L1 / L2：每日离线精炼与分层读取 ----------------
    def _day_dialogs(self, day: str, user_id: str | None = None,
                     include_public: bool = True) -> list[dict]:
        """某天的对话。默认公共层 + 本人；精炼时 include_public=False 只取本人。"""
        if user_id is None:
            scope, args = "", []
        elif include_public:
            scope, args = self._scope(user_id, "user_id")
        else:
            scope, args = " AND user_id=?", [str(user_id)]
        rows = self._conn.execute(
            "SELECT id,user_text,reply_text,user_name,assistant_name,happened_at,"
            "importance FROM dialogs WHERE day=?" + scope + " ORDER BY happened_at ASC, id ASC",
            (str(day), *args),
        ).fetchall()
        return [{
            "id": r["id"],
            "ts": r["happened_at"] or "",
            "happened_at": r["happened_at"] or "",
            "importance": r["importance"],
            "user_text": r["user_text"] or "",
            "reply_text": r["reply_text"] or "",
            "user_name": r["user_name"] or "",
            "assistant_name": r["assistant_name"] or "",
        } for r in rows]

    def get_l1_profile(self, user_id: str = "") -> str:
        """本人 L1 优先；没有本人画像时退回该角色的公共层。"""
        uid = str(user_id or "")
        row = self._conn.execute(
            "SELECT content FROM l1_profile WHERE user_id IN ('', ?)"
            " ORDER BY CASE WHEN user_id=? THEN 0 ELSE 1 END LIMIT 1",
            (uid, uid),
        ).fetchone()
        return (row["content"] or "") if row else ""

    def get_pending_promises(self, user_id: str = "") -> list[dict]:
        """待办型承诺：双方说定、需要对对方兑现、可完成/到期的事。"""
        scope, args = self._scope(user_id, "user_id")
        rows = self._conn.execute(
            "SELECT id,content,due_date,created_day,user_id FROM promises"
            " WHERE status='pending' AND kind='todo'" + scope +
            " ORDER BY created_day ASC, id ASC",
            tuple(args),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_relationship_vows(self, user_id: str = "") -> list[dict]:
        """关系型誓言：没有 due_date、长期有效的关系承诺，只有明确反悔才撤销。"""
        scope, args = self._scope(user_id, "user_id")
        rows = self._conn.execute(
            "SELECT id,content,created_day,user_id FROM promises"
            " WHERE status='active' AND kind='vow'" + scope +
            " ORDER BY created_day ASC, id ASC",
            tuple(args),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_recent_summaries(self, limit: int = 5, user_id: str = "") -> list[dict]:
        limit = max(0, int(limit))
        if limit == 0:
            return []
        scope, args = self._scope(user_id, "user_id")
        rows = self._conn.execute(
            "SELECT day,user_id,content FROM daily_summaries WHERE 1=1" + scope +
            " ORDER BY day DESC LIMIT ?",
            (*args, limit),
        ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def list_l2(self, status: str = "active", limit: int = 200,
                user_id: str | None = None) -> list[dict]:
        """给控制台看的分条 L2：默认只列 active，也可传 archived / all。"""
        status = str(status or "active")
        if status not in ("active", "archived", "all"):
            status = "active"
        sql = ("SELECT id,type,content,importance,recall_count,last_recalled_at,"
               "status,created_day,updated_day,user_id FROM l2_memories WHERE 1=1")
        args: list = []
        if status != "all":
            sql += " AND status=?"
            args.append(status)
        scope, scope_args = self._scope(user_id, "user_id")
        sql += scope
        args.extend(scope_args)
        sql += " ORDER BY importance DESC, id ASC LIMIT ?"
        args.append(max(0, int(limit)))
        return [dict(r) for r in self._conn.execute(sql, tuple(args)).fetchall()]

    def _active_l2_rows(self, limit: int | None = None,
                        user_id: str | None = None) -> list[dict]:
        scope, scope_args = self._scope(user_id, "user_id")
        sql = ("SELECT id,type,content,importance,recall_count,last_recalled_at,"
               "created_day,updated_day,user_id"
               " FROM l2_memories WHERE status='active'" + scope +
               " ORDER BY importance DESC, id ASC")
        args: list = list(scope_args)
        if limit is not None:
            sql += " LIMIT ?"
            args.append(max(0, int(limit)))
        return [dict(r) for r in self._conn.execute(sql, tuple(args)).fetchall()]

    def _expire_overdue_promises(self, today: str | None = None) -> int:
        """带 due_date 且已过期的承诺自动关闭；没有 due_date 的一直 pending。"""
        today = today or logical_day(time.time(), self.cfg).isoformat()
        rows = self._conn.execute(
            "SELECT id,due_date FROM promises"
            " WHERE status='pending' AND kind='todo'"
            " AND due_date IS NOT NULL AND due_date<>''"
        ).fetchall()
        ids: list[int] = []
        for row in rows:
            try:
                due = date.fromisoformat(str(row["due_date"])[:10])
            except (TypeError, ValueError):
                continue
            if due.isoformat() < today:
                ids.append(int(row["id"]))
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        self._conn.execute(
            f"UPDATE promises SET status='done', updated_day=? WHERE id IN ({marks})",
            (today, *ids),
        )
        self._conn.commit()
        log.info("承诺到期自动关闭 %d 条", len(ids))
        return len(ids)

    def _apply_promise_operations(self, day: str, operations: Any,
                                  warnings: list[str], user_id: str = "") -> int:
        uid = str(user_id or "")
        if not isinstance(operations, list):
            if operations not in (None, []):
                warnings.append("promise_operations 不是数组，已忽略")
            return 0
        changed = 0
        for index, op in enumerate(operations):
            if not isinstance(op, dict):
                warnings.append(f"promise_operations[{index}] 不是对象，已跳过")
                continue
            action = as_text(op.get("action")).upper()
            if action == "ADD":
                content = as_text(op.get("content"))
                if not content:
                    warnings.append(f"promise_operations[{index}] ADD 缺少 content，已跳过")
                    continue
                due = as_text(op.get("due_date")) or None
                if due:
                    try:
                        date.fromisoformat(due[:10])
                    except ValueError:
                        due = None
                self._conn.execute(
                    "INSERT INTO promises(content,due_date,kind,status,created_day,updated_day,user_id)"
                    " VALUES(?,?,'todo','pending',?,?,?)",
                    (content, due, day, day, uid),
                )
                changed += 1
                continue
            if action in ("COMPLETE", "DROP"):
                target_id = as_int(op.get("target_id"))
                if target_id is None:
                    warnings.append(
                        f"promise_operations[{index}] {action} 缺少合法 target_id，已跳过")
                    continue
                row = self._conn.execute(
                    "SELECT id,kind FROM promises WHERE id=? AND user_id=?",
                    (target_id, uid)).fetchone()
                if not row or row["kind"] != "todo":
                    warnings.append(
                        f"promise_operations[{index}] {action} 目标 {target_id}"
                        f" 不存在或不是待办型承诺，已跳过")
                    continue
                self._conn.execute(
                    "UPDATE promises SET status=?, updated_day=? WHERE id=? AND user_id=?",
                    ("done" if action == "COMPLETE" else "dropped", day, target_id, uid),
                )
                changed += 1
                continue
            warnings.append(f"promise_operations[{index}] 未知 action={action!r}，已跳过")
        return changed

    def _apply_vow_operations(self, day: str, operations: Any,
                              warnings: list[str], user_id: str = "") -> int:
        uid = str(user_id or "")
        if not isinstance(operations, list):
            if operations not in (None, []):
                warnings.append("vow_operations 不是数组，已忽略")
            return 0
        changed = 0
        for index, op in enumerate(operations):
            if not isinstance(op, dict):
                warnings.append(f"vow_operations[{index}] 不是对象，已跳过")
                continue
            action = as_text(op.get("action")).upper()
            if action == "ADD":
                content = as_text(op.get("content"))
                if not content:
                    warnings.append(f"vow_operations[{index}] ADD 缺少 content，已跳过")
                    continue
                self._conn.execute(
                    "INSERT INTO promises(content,due_date,kind,status,created_day,updated_day,user_id)"
                    " VALUES(?,NULL,'vow','active',?,?,?)", (content, day, day, uid),
                )
                changed += 1
                continue
            if action in ("REVOKE", "DROP"):
                target_id = as_int(op.get("target_id"))
                if target_id is None:
                    warnings.append(
                        f"vow_operations[{index}] {action} 缺少合法 target_id，已跳过")
                    continue
                row = self._conn.execute(
                    "SELECT id,kind,status FROM promises WHERE id=? AND user_id=?",
                    (target_id, uid)).fetchone()
                if not row or row["kind"] != "vow" or row["status"] != "active":
                    warnings.append(
                        f"vow_operations[{index}] {action} 目标 {target_id}"
                        f" 不存在或不是有效誓言，已跳过")
                    continue
                self._conn.execute(
                    "UPDATE promises SET status='dropped', updated_day=? WHERE id=? AND user_id=?",
                    (day, target_id, uid),
                )
                changed += 1
                continue
            if action == "UPDATE":
                target_id = as_int(op.get("target_id"))
                content = as_text(op.get("content"))
                if target_id is None or not content:
                    warnings.append(
                        f"vow_operations[{index}] UPDATE 缺少 target_id 或 content，已跳过")
                    continue
                row = self._conn.execute(
                    "SELECT id,kind,status FROM promises WHERE id=? AND user_id=?",
                    (target_id, uid)).fetchone()
                if not row or row["kind"] != "vow" or row["status"] != "active":
                    warnings.append(
                        f"vow_operations[{index}] UPDATE 目标 {target_id}"
                        f" 不存在或不是有效誓言，已跳过")
                    continue
                self._conn.execute(
                    "UPDATE promises SET content=?, updated_day=? WHERE id=? AND user_id=?",
                    (content, day, target_id, uid),
                )
                changed += 1
                continue
            warnings.append(f"vow_operations[{index}] 未知 action={action!r}，已跳过")
        return changed

    def _apply_l2_operations(self, day: str, operations: Any,
                             warnings: list[str], user_id: str = "") -> tuple[int, int, int, int]:
        uid = str(user_id or "")
        if not isinstance(operations, list):
            if operations not in (None, []):
                warnings.append("l2_operations 不是数组，已忽略")
            return 0, 0, 0, 0
        added = updated = merged = archived = 0
        for index, op in enumerate(operations):
            if not isinstance(op, dict):
                warnings.append(f"l2_operations[{index}] 不是对象，已跳过")
                continue
            action = as_text(op.get("action")).upper()

            if action == "ADD":
                content = as_text(op.get("content"))
                if not content:
                    warnings.append(f"l2_operations[{index}] ADD 缺少 content，已跳过")
                    continue
                self._conn.execute(
                    "INSERT INTO l2_memories(type,content,importance,recall_count,"
                    "last_recalled_at,status,created_day,updated_day,user_id)"
                    " VALUES(?,?,?,0,0,'active',?,?,?)",
                    (normalize_l2_type(op.get("type")), content,
                     clamp_importance(op.get("importance")), day, day, uid),
                )
                added += 1
                continue

            if action == "UPDATE":
                target_id = as_int(op.get("target_id"))
                if target_id is None:
                    warnings.append(f"l2_operations[{index}] UPDATE 缺少合法 target_id，已跳过")
                    continue
                row = self._conn.execute(
                    "SELECT id,status FROM l2_memories WHERE id=? AND user_id=?",
                    (target_id, uid)).fetchone()
                if not row or row["status"] != "active":
                    warnings.append(
                        f"l2_operations[{index}] UPDATE 目标 {target_id} 不存在或已归档，已跳过")
                    continue
                content = as_text(op.get("content"))
                if not content:
                    warnings.append(f"l2_operations[{index}] UPDATE 缺少 content，已跳过")
                    continue
                # recall_count / last_recalled_at 原样保留，只改内容、权重和更新日
                self._conn.execute(
                    "UPDATE l2_memories SET content=?, importance=?, updated_day=?"
                    " WHERE id=? AND user_id=?",
                    (content, clamp_importance(op.get("importance")), day, target_id, uid),
                )
                updated += 1
                continue

            if action == "MERGE":
                source_ids = as_id_list(op.get("source_ids"))
                if not source_ids or len(source_ids) < 2:
                    warnings.append(
                        f"l2_operations[{index}] MERGE 缺少合法的 source_ids（至少 2 个），已跳过")
                    continue
                merged_content = as_text(op.get("merged_content") or op.get("content"))
                if not merged_content:
                    warnings.append(
                        f"l2_operations[{index}] MERGE 缺少 merged_content，已跳过")
                    continue
                marks = ",".join("?" * len(source_ids))
                rows = self._conn.execute(
                    f"SELECT id,recall_count,last_recalled_at,status FROM l2_memories"
                    f" WHERE id IN ({marks}) AND user_id=?", (*source_ids, uid),
                ).fetchall()
                found = {int(r["id"]) for r in rows if r["status"] == "active"}
                if found != set(source_ids):
                    missing = sorted(set(source_ids) - found)
                    warnings.append(
                        f"l2_operations[{index}] MERGE 源 {missing} 不存在或已归档，已跳过")
                    continue
                recall_count = max(int(r["recall_count"] or 0) for r in rows)
                last_recalled = max(float(r["last_recalled_at"] or 0) for r in rows)
                self._conn.execute(
                    f"UPDATE l2_memories SET status='archived', updated_day=?"
                    f" WHERE id IN ({marks}) AND user_id=?", (day, *source_ids, uid),
                )
                self._conn.execute(
                    "INSERT INTO l2_memories(type,content,importance,recall_count,"
                    "last_recalled_at,status,created_day,updated_day,user_id)"
                    " VALUES(?,?,?,?,?,'active',?,?,?)",
                    (normalize_l2_type(op.get("type")), merged_content,
                     clamp_importance(op.get("importance")), recall_count,
                     last_recalled, day, day, uid),
                )
                merged += 1
                continue

            if action == "ARCHIVE":
                target_ids = as_id_list(op.get("target_ids"))
                if not target_ids:
                    warnings.append(
                        f"l2_operations[{index}] ARCHIVE 缺少合法 target_ids，已跳过")
                    continue
                marks = ",".join("?" * len(target_ids))
                rows = self._conn.execute(
                    f"SELECT id FROM l2_memories WHERE id IN ({marks})"
                    f" AND status='active' AND user_id=?", (*target_ids, uid),
                ).fetchall()
                found = {int(r["id"]) for r in rows}
                if found != set(target_ids):
                    missing = sorted(set(target_ids) - found)
                    warnings.append(
                        f"l2_operations[{index}] ARCHIVE 目标 {missing} 不存在或已归档，已跳过")
                    continue
                self._conn.execute(
                    f"UPDATE l2_memories SET status='archived', updated_day=?"
                    f" WHERE id IN ({marks}) AND user_id=?", (day, *target_ids, uid),
                )
                archived += len(target_ids)
                continue

            warnings.append(f"l2_operations[{index}] 未知 action={action!r}，已跳过")
        return added, updated, merged, archived

    def _auto_archive_l2(self, day: str, user_id: str = "") -> int:
        """兜底：某个用户的活跃 L2 超过上限时，按权重/使用热度从末尾自动归档。"""
        uid = str(user_id or "")
        limit = max(0, int(self.cfg.l2_max_active))
        total = int(self._conn.execute(
            "SELECT COUNT(*) FROM l2_memories WHERE status='active' AND user_id=?",
            (uid,)).fetchone()[0])
        excess = total - limit
        if excess <= 0:
            return 0
        rows = self._conn.execute(
            "SELECT id FROM l2_memories WHERE status='active' AND user_id=?"
            " ORDER BY importance ASC, recall_count ASC, last_recalled_at ASC, id ASC"
            " LIMIT ?", (uid, excess),
        ).fetchall()
        ids = [int(r["id"]) for r in rows]
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        self._conn.execute(
            f"UPDATE l2_memories SET status='archived', updated_day=?"
            f" WHERE id IN ({marks}) AND user_id=?", (day, *ids, uid),
        )
        return len(ids)

    async def consolidate_day(self, day: str, llm_fn: Callable[[str, str], Any],
                              user_name: str = "用户",
                              assistant_name: str = "助手",
                              user_id: str = "") -> dict:
        """离线精炼某一天：只读该用户（+公共层）的对话，写回该用户自己的 L1/日记/承诺/L2。"""
        uid = str(user_id or "")
        day = str(day or "").strip()
        # 每天先关掉已经过期的承诺；没有 due_date 的不动，继续 pending 等模型/用户处理
        self._expire_overdue_promises()
        dialogs = self._day_dialogs(day, uid, include_public=False)
        if not dialogs:
            return {"skipped": True, "reason": "no_messages", "user_id": uid}

        l1_profile = self.get_l1_profile(uid)
        pending_promises = self.get_pending_promises(uid)
        active_vows = self.get_relationship_vows(uid)
        active_l2 = self._active_l2_rows(user_id=uid)
        messages = build_consolidate_messages(
            day=day, dialogs=dialogs, l1_profile=l1_profile,
            promises=pending_promises, vows=active_vows, l2_memories=active_l2,
            user_name=user_name or "用户", assistant_name=assistant_name or "助手",
            l2_max_active=int(self.cfg.l2_max_active), cfg=self.cfg,
            user_id=uid,
        )
        raw = llm_fn(messages[0]["content"], messages[1]["content"])
        if inspect.isawaitable(raw):
            raw = await raw
        # 解析失败会直接抛异常：此时一行都还没写，库保持干净。
        data = parse_consolidate_result(raw)

        warnings: list[str] = []
        now = time.time()
        added = updated = merged = archived = 0
        promises_changed = 0
        vows_changed = 0
        auto_archived = 0

        with self._conn:
            summary = data.get("daily_summary")
            if isinstance(summary, str) and summary.strip():
                self._conn.execute(
                    "INSERT OR REPLACE INTO daily_summaries(day,user_id,content,created_at)"
                    " VALUES(?,?,?,?)", (day, uid, summary.strip(), now),
                )

            profile = data.get("l1_profile")
            if isinstance(profile, str) and profile.strip():
                self._conn.execute(
                    "INSERT OR REPLACE INTO l1_profile(user_id,content,updated_day,updated_at)"
                    " VALUES(?,?,?,?)", (uid, profile.strip(), day, now),
                )

            promises_changed = self._apply_promise_operations(
                day, data.get("promise_operations"), warnings, uid)
            vows_changed = self._apply_vow_operations(
                day, data.get("vow_operations"), warnings, uid)
            added, updated, merged, archived = self._apply_l2_operations(
                day, data.get("l2_operations"), warnings, uid)
            auto_archived = self._auto_archive_l2(day, uid)

        return {
            "day": day,
            "user_id": uid,
            "added": added,
            "updated": updated,
            "merged": merged,
            "archived": archived,
            "auto_archived": auto_archived,
            "promises_changed": promises_changed,
            "vows_changed": vows_changed,
            "warnings": warnings,
        }

    def _l2_row_activation(self, row: dict, now: float) -> float:
        """给 L2 套用原来的遗忘曲线：创建日算一次，之后每次被想起算一次。"""
        times: list[float] = []
        try:
            day = date.fromisoformat(str(row.get("created_day") or "")[:10])
            start = datetime(day.year, day.month, day.day,
                             int(self.cfg.day_start_hour), tzinfo=self.cfg.tz())
            times.append(start.timestamp())
        except (TypeError, ValueError):
            pass
        last = float(row.get("last_recalled_at") or 0)
        if last > 0:
            hits = min(20, max(1, int(row.get("recall_count") or 0)))
            times.extend([last] * hits)
        try:
            importance = float(row.get("importance") or 0.5)
        except (TypeError, ValueError):
            importance = 0.5
        return activation(times, now, importance, self.cfg)

    def _l2_context_query(self, query: str, now: float,
                          context: str | None = None,
                          user_id: str | None = None) -> str:
        """给 L2 重排的 query 拼上下文。

        context 不为 None 时用外部模块给的实时对话（宿主自己取 store / 聊天窗口），
        context 为 None 时退回查自己的 dialogs 表，保证独立使用 memory 包也能跑。
        """
        if context is not None:
            text = str(context).strip()
            if not text:
                return query
            return f"最近对话：\n{text}\n当前：{query}"

        turns = max(0, int(getattr(self.cfg, "l2_context_turns", 2)))
        if turns <= 0:
            return query
        day = logical_day(now, self.cfg).isoformat()
        scope, args = self._scope(user_id, "user_id")
        rows = self._conn.execute(
            "SELECT user_name,assistant_name,user_text,reply_text FROM dialogs"
            " WHERE day=?" + scope + " ORDER BY happened_at DESC, id DESC LIMIT ?",
            (day, *args, turns),
        ).fetchall()
        if not rows:
            return query
        lines = ["最近对话："]
        for row in reversed(rows):  # 查出来是新→旧，拼回去要旧→新
            who = (row["user_name"] or "").strip() or "他"
            me = (row["assistant_name"] or "").strip() or "我"
            user_text = " ".join(str(row["user_text"] or "").split())
            reply_text = " ".join(str(row["reply_text"] or "").split())
            if user_text:
                lines.append(f"{who}：{user_text}")
            if reply_text:
                lines.append(f"{me}：{reply_text}")
        lines.append(f"当前：{query}")
        return "\n".join(lines)

    async def recall_l2(self, query: str, max_items: int | None = None,
                        min_rel: float | None = None,
                        now: float | None = None,
                        context: str | None = None,
                        user_id: str | None = None) -> list[dict]:
        """L2 纯重排召回：不走向量、不改写，只用 rerank 或 bigram 兜底排序。

        最终分数复用原 recall() 的加权公式：
            score = (1 - β) * rel + β * sigmoid((B - 中位数) / τ)
        其中 rel 是重排/兜底相关度，B 是 L2 自己的遗忘曲线激活值。

        context：可选，宿主实时给的当天最近几轮对话（纯文本，一行一句）。
        不传则自己查 dialogs；传空串表示明确不要上下文。
        user_id：None = 全库；'' = 仅公共层；其它 = 公共层 + 本人。
        """
        q = (query or "").strip()
        if len(q) < 2:
            return []
        limit = self.cfg.l2_max_items if max_items is None else int(max_items)
        threshold = self.cfg.l2_min_rel if min_rel is None else float(min_rel)
        now = time.time() if now is None else float(now)
        if limit <= 0:
            return []

        rows = self._active_l2_rows(min(100, max(0, int(self.cfg.l2_max_active))), user_id)
        if not rows:
            return []
        contents = [str(r.get("content") or "") for r in rows]

        scores: list[float] | None = None
        rerank = getattr(self, "_rerank", None) or self.rerank_fn
        if rerank:
            try:
                # 只给重排器补上下文：代词/省略句要靠当天最近几轮才解释得清。
                scoring_query = self._l2_context_query(q, now, context, user_id)
                raw_scores = rerank(scoring_query, contents)
                if inspect.isawaitable(raw_scores):
                    raw_scores = await raw_scores
                if isinstance(raw_scores, (list, tuple)) and len(raw_scores) == len(rows):
                    scores = []
                    for value in raw_scores:
                        try:
                            scores.append(max(0.0, min(1.0, float(value))))
                        except (TypeError, ValueError):
                            scores.append(0.0)
            except Exception:
                log.warning("L2 重排失败，退回 bigram 兜底", exc_info=True)
                scores = None
        if scores is None:
            # 离线/单测兜底：字符二元组 Jaccard，不发网络请求
            scores = [bigram_jaccard(q, content) for content in contents]

        scored = []
        beta = max(0.0, min(1.0, float(self.cfg.recall_beta)))
        tau = max(1e-6, float(self.cfg.tau))
        # L2 复用原来 recall() 的加权公式：相关度用重排分，激活值用 L2 自己的创建/召回时间。
        b_values = [self._l2_row_activation(row, now) for row in rows]
        median_b = sorted(b_values)[len(b_values) // 2]
        for rel, row, b in zip(scores, rows, b_values):
            if rel < threshold:
                continue
            final = (1 - beta) * rel + beta * sigmoid((b - median_b) / tau)
            scored.append((final, rel, b, row))
        scored.sort(key=lambda item: (-item[0], -item[1],
                                      -float(item[3].get("importance") or 0),
                                      int(item[3].get("id") or 0)))
        picked = [{**row, "rel": rel, "activation": b, "score": final}
                  for final, rel, b, row in scored[:limit]]

        for row in picked:
            last = float(row.get("last_recalled_at") or 0)
            if now - last < 3600:  # 1 小时防抖：同一段对话里反复召回不重复累加
                continue
            self._conn.execute(
                "UPDATE l2_memories SET recall_count=recall_count+1,"
                " last_recalled_at=? WHERE id=?", (now, int(row["id"])),
            )
            row["recall_count"] = int(row.get("recall_count") or 0) + 1
            row["last_recalled_at"] = now
        self._conn.commit()
        return picked

    def list(self, limit: int = 100, user_id: str | None = None) -> list[dict]:
        scope, args = self._scope(user_id, "user_id")
        rows = self._conn.execute(
            "SELECT id,user_text,reply_text,importance,happened_at,user_id FROM dialogs"
            " WHERE 1=1" + scope + " ORDER BY id DESC LIMIT ?",
            (*args, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def forget(self, mid: int, user_id: str | None = None) -> bool:
        if user_id is None:
            cur = self._conn.execute("DELETE FROM dialogs WHERE id=?", (int(mid),))
        else:
            cur = self._conn.execute(
                "DELETE FROM dialogs WHERE id=? AND user_id=?",
                (int(mid), str(user_id)),
            )
        self._conn.commit()
        return cur.rowcount > 0

    def count(self, user_id: str | None = None) -> int:
        scope, args = self._scope(user_id, "user_id")
        return int(self._conn.execute(
            "SELECT COUNT(*) FROM dialogs WHERE 1=1" + scope, tuple(args)
        ).fetchone()[0])

    def stats(self, user_id: str | None = None) -> dict:
        scope, args = self._scope(user_id, "user_id")
        row = self._conn.execute(
            "SELECT COUNT(*), MIN(day), MAX(day) FROM dialogs WHERE 1=1" + scope,
            tuple(args),
        ).fetchone()
        return {"character": self.character, "count": row[0], "first_day": row[1],
                "last_day": row[2], "path": self.db_path, "version": __version__}


def selftest() -> list[str]:
    errors: list[str] = []

    def check(cond: bool, msg: str) -> None:
        if not cond:
            errors.append(msg)

    async def run() -> None:
        cfg = Config()
        mem = Memory(":memory:", config=cfg)
        base = date(2026, 11, 18)
        for d in range(10, 0, -1):
            day = (base - timedelta(days=d - 1)).isoformat()
            ts = datetime.fromisoformat(day + "T21:00:00").replace(tzinfo=cfg.tz()).timestamp()
            for i in range(3):
                await mem.add(f"第{d}天的第{i}句", "嗯", day, 0.1 * ((i % 5) + 1), ts=ts)
        rows = await mem.recall("第1天", min_rel=0.0, max_items=6, budget_tokens=450)
        check(len(rows) <= 6, "recall 超条数")
        check(sum(len(r["user_text"]) + len(r["reply_text"]) for r in rows) <= 450, "recall 超预算")
        check(await mem.recall("完全无关", min_rel=0.99) == [], "阈值未生效")
        first = await mem.recall("第1天", min_rel=0.0)
        if first:
            mid = first[0]["id"]
            n1 = len(json.loads(mem._conn.execute("SELECT times FROM dialogs WHERE id=?", (mid,)).fetchone()[0]))
            await mem.recall("第1天", min_rel=0.0)
            n2 = len(json.loads(mem._conn.execute("SELECT times FROM dialogs WHERE id=?", (mid,)).fetchone()[0]))
            check(n1 == n2, "1 小时内重复强化")
        ts2 = datetime(2026, 11, 18, 2, 0, tzinfo=cfg.tz()).timestamp()
        check(logical_day(ts2, cfg) == date(2026, 11, 17), "02:00 逻辑日错误")
        check(age_in_days("2026-11-17", ts2, cfg) == 0, "逻辑日年龄错误")
        check(bucket_of(6, cfg.recent_bands) == 0 and bucket_of(7, cfg.recent_bands) == 1, "桶边界")
        check(parse_score("0.7") == 0.7 and parse_score("我觉得 0.9 吧") == 0.9, "parse_score")
        check(parse_rescore("3,7") == [3, 7], "parse_rescore 逗号")
        check(parse_rescore("第3、7轮") == [3, 7], "parse_rescore 轮次")
        check(parse_rescore("0") == [], "parse_rescore 没有")
        check(parse_rescore("1. 第3轮 2. 第5轮") == [3, 5], "parse_rescore 列表")
        q, kw = parse_rewrite_full("检索式：前任 分手后求复合\n检索式：挽回感情\n关键词：分手, 复合, 和好")
        check(q == ["前任 分手后求复合", "挽回感情"], "parse_rewrite_full 检索式")
        check(kw == ["分手", "复合", "和好"], "parse_rewrite_full 关键词")
        check(mem.set_score(mem.list(1)[0]["id"], 0.9), "set_score")
        expected = sum(min(b.cap, sum(1 for c in mem._candidates(time.time())
                                      if bucket_of(c["age"], cfg.recent_bands) == i))
                       for i, b in enumerate(cfg.recent_bands))
        check(len(await mem.recall_old()) == expected, "recall_old 条数不符")

        async def kw_chat(system: str, prompt: str) -> str:
            return "检索式：复合 和好\n关键词：分手"

        kmem = Memory(":memory:", chat=kw_chat)
        await kmem.add("我们分手吧", "想清楚了吗", "2026-11-12", 0.9, ts="2026-11-12T00:19:00+08:00")
        await kmem.add("今天吃了面", "好吃吗", "2026-11-13", 0.3, ts="2026-11-13T12:00:00+08:00")
        hit = await kmem.recall("我们复合吧", min_rel=0.9, max_items=3, context="")
        check([r["user_text"] for r in hit] == ["我们分手吧"], "关键词路未召回")
        kmem.close()

        # ---------------- 每日离线精炼 / L2 ----------------
        check(clamp_importance(0.95) == 0.9 and clamp_importance(0.0) == 0.1
              and clamp_importance("bad") == 0.5 and clamp_importance(None) == 0.5,
              "clamp_importance")
        check(normalize_l2_type("preference") == "preference"
              and normalize_l2_type("乱写") == "fact", "normalize_l2_type")
        check(bigram_jaccard("上海出差", "上海出差") == 1.0
              and bigram_jaccard("上海出差", "喜欢炸鸡") == 0.0, "bigram_jaccard")
        parsed = parse_consolidate_result(
            "<think>先想一下，这里也有 { 花括号 }</think>```json\n"
            '{"daily_summary": "今天"}\n```')
        check(parsed.get("daily_summary") == "今天", "parse_consolidate_result 思考块/代码块")
        try:
            parse_consolidate_result("不是 JSON")
        except ValueError as exc:
            check("原始输出" in str(exc), "解析失败异常未带原始输出")
        else:
            check(False, "解析失败未抛异常")

        cmem = Memory(":memory:")
        await cmem.add("我下周要去上海出差", "哪天", "2026-11-18", 0.9,
                       ts="2026-11-18T21:00:00+08:00", user_name="用户甲", assistant_name="角色A")

        async def _boom(system: str, prompt: str) -> str:
            raise AssertionError("当天没有对话时不应调用 LLM")

        skipped = await cmem.consolidate_day("2026-11-01", _boom)
        check(skipped.get("skipped") is True and skipped.get("reason") == "no_messages",
              "无对话未跳过")

        raw1 = """<think>整理一下今天</think>
```json
{
  "daily_summary": "用户甲说下周要去上海出差。",
  "l1_profile": "身份底色：用户甲，用户。核心雷区：别提加班。",
  "promise_operations": [
    {"action": "ADD", "content": "下周去上海出差", "due_date": "2099-01-01"},
    {"action": "COMPLETE", "target_id": 999}
  ],
  "vow_operations": [
    {"action": "ADD", "content": "角色A答应一直陪着用户甲"},
    {"action": "REVOKE", "target_id": 999}
  ],
  "l2_operations": [
    {"action": "ADD", "type": "preference", "content": "上海出差", "importance": 0.95},
    {"action": "ADD", "type": "乱写", "content": "喜欢炸鸡", "importance": "bad"},
    {"action": "UPDATE", "target_id": 999, "content": "不存在", "importance": 0.5}
  ]
}
```"""

        async def llm1(system: str, prompt: str) -> str:
            check("用户甲" in system and "角色A" in system and "2026-11-18" in system,
                  "精炼 System 占位符未替换")
            check("我下周要去上海出差" in prompt, "精炼 User 缺少当日对话")
            return raw1

        res1 = await cmem.consolidate_day("2026-11-18", llm1, "用户甲", "角色A")
        check(res1["added"] == 2 and res1["updated"] == 0, "精炼 ADD 计数")
        check(len(res1["warnings"]) == 3, "精炼 warnings 数量")
        check(cmem.get_l1_profile().startswith("身份底色"), "L1 画像未写入")
        check([p["content"] for p in cmem.get_pending_promises()] == ["下周去上海出差"],
              "承诺 ADD 未写入")
        check([v["content"] for v in cmem.get_relationship_vows()] == ["角色A答应一直陪着用户甲"],
              "关系型誓言 ADD 未写入")
        check(res1.get("vows_changed") == 1, "vows_changed 计数")
        summaries = cmem.get_recent_summaries(5)
        check([s["day"] for s in summaries] == ["2026-11-18"], "日记读取")
        l2rows = cmem._active_l2_rows()
        check(len(l2rows) == 2, "L2 ADD 条数")
        pref = next(r for r in l2rows if r["type"] == "preference")
        fact = next(r for r in l2rows if r["type"] == "fact")
        check(pref["importance"] == 0.9, "importance 未钳制到 0.9")
        check(fact["type"] == "fact" and fact["importance"] == 0.5,
              "非法 type/importance 未兜底")

        hit = await cmem.recall_l2("上海出差", now=100000.0)
        check([r["content"] for r in hit] == ["上海出差"], "recall_l2 兜底召回")
        check(hit[0]["recall_count"] == 1, "recall_l2 命中计数")
        hit = await cmem.recall_l2("上海出差", now=100500.0)
        check(hit[0]["recall_count"] == 1, "recall_l2 1 小时防抖")
        hit = await cmem.recall_l2("上海出差", now=104000.0)
        check(hit[0]["recall_count"] == 2, "recall_l2 防抖后累加")
        check(await cmem.recall_l2("x") == [], "recall_l2 过短查询")
        check(await cmem.recall_l2("完全无关", min_rel=0.99) == [], "recall_l2 阈值")
        check(format_l2_block(hit).startswith("你想起的相关背景："), "format_l2_block")

        raw2 = json.dumps({
            "daily_summary": "用户甲确认了出差安排。",
            "l1_profile": "身份底色：用户甲，用户。近期大事：去上海出差。",
            "promise_operations": [],
            "l2_operations": [
                {"action": "UPDATE", "target_id": pref["id"],
                 "content": "上海出差（2026-11-25）", "importance": 0.8},
                {"action": "ADD", "type": "fact", "content": "测试第三条", "importance": 0.3},
                {"action": "ADD", "type": "fact", "content": "测试第四条", "importance": 0.2},
            ],
        }, ensure_ascii=False)
        res2 = await cmem.consolidate_day("2026-11-18", lambda s, p: raw2, "用户甲", "角色A")
        check(res2["updated"] == 1 and res2["added"] == 2, "UPDATE/ADD 计数")
        pref_row = cmem._conn.execute(
            "SELECT recall_count,last_recalled_at FROM l2_memories WHERE id=?",
            (pref["id"],)).fetchone()
        check(pref_row["recall_count"] == 2 and pref_row["last_recalled_at"] == 104000.0,
              "UPDATE 未保留 recall_count/last_recalled_at")
        active_now = cmem._active_l2_rows()
        third = next(r for r in active_now if r["content"] == "测试第三条")

        raw3 = json.dumps({
            "daily_summary": "把出差和炸鸡合成一条。",
            "l1_profile": "",
            "promise_operations": [
                {"action": "COMPLETE", "target_id": cmem.get_pending_promises()[0]["id"]}
            ],
            "l2_operations": [
                {"action": "MERGE", "source_ids": [pref["id"], fact["id"]],
                 "type": "fact", "merged_content": "合并后的上海出差与炸鸡偏好",
                 "importance": 0.8},
                {"action": "ARCHIVE", "target_ids": [third["id"]], "reason": "已过时"},
            ],
        }, ensure_ascii=False)
        res3 = await cmem.consolidate_day("2026-11-18", lambda s, p: raw3, "用户甲", "角色A")
        check(res3["merged"] == 1 and res3["archived"] == 1, "MERGE/ARCHIVE 计数")
        check(res3["promises_changed"] == 1 and cmem.get_pending_promises() == [],
              "承诺 COMPLETE 未生效")
        merged_row = cmem._conn.execute(
            "SELECT recall_count,status FROM l2_memories WHERE content='合并后的上海出差与炸鸡偏好'"
        ).fetchone()
        check(merged_row is not None and merged_row["recall_count"] == 2,
              "MERGE 未继承最大 recall_count")
        check(cmem.get_l1_profile().startswith("身份底色"), "空 l1_profile 不应覆盖旧画像")
        cmem.close()

        amem = Memory(":memory:", config=Config(l2_max_active=2))
        await amem.add("今天装了个新显示器", "多大", "2026-11-18", 0.5,
                       ts="2026-11-18T20:00:00+08:00")
        raw4 = json.dumps({
            "daily_summary": "装了新显示器。",
            "l1_profile": "身份底色：用户。",
            "promise_operations": [],
            "l2_operations": [
                {"action": "ADD", "type": "fact", "content": "低分记忆", "importance": 0.2},
                {"action": "ADD", "type": "fact", "content": "高分记忆", "importance": 0.8},
                {"action": "ADD", "type": "fact", "content": "中分记忆", "importance": 0.5},
            ],
        }, ensure_ascii=False)
        res4 = await amem.consolidate_day("2026-11-18", lambda s, p: raw4)
        check(res4["added"] == 3 and res4["auto_archived"] == 1, "100 条兜底/自动归档")
        remaining = amem._active_l2_rows()
        check(len(remaining) == 2 and min(r["importance"] for r in remaining) == 0.5,
              "自动归档未按低分先裁")
        amem.close()

        seen: list[str] = []

        async def fake_rerank(query: str, docs: list[str]) -> list[float]:
            seen.append(query)
            return [0.9 for _ in docs]

        rmem = Memory(":memory:", rerank=fake_rerank)
        await rmem.add("我下周去上海出差", "好", "2026-11-18", 0.8,
                       ts="2026-11-18T20:00:00+08:00",
                       user_name="用户甲", assistant_name="角色A")
        await rmem.add("几点的车", "早上八点", "2026-11-18", 0.5,
                       ts="2026-11-18T21:00:00+08:00",
                       user_name="用户甲", assistant_name="角色A")
        await rmem.add("昨天的事", "嗯", "2026-11-17", 0.5,
                       ts="2026-11-17T21:00:00+08:00",
                       user_name="用户甲", assistant_name="角色A")
        rmem._conn.execute(
            "INSERT INTO l2_memories(type,content,importance,status,created_day,updated_day)"
            " VALUES('fact','2026-11-25 去上海出差',0.8,'active','2026-11-18','2026-11-18')")
        rmem._conn.commit()
        rnow = datetime(2026, 11, 18, 21, 30, tzinfo=cfg.tz()).timestamp()
        got = await rmem.recall_l2("几点的车", now=rnow)
        check(bool(got) and bool(seen), "L2 重排未执行")
        check("我下周去上海出差" in seen[-1] and "几点的车" in seen[-1],
              "L2 重排未带最近 2 轮对话")
        check("昨天的事" not in seen[-1], "L2 重排上下文跨天了")
        check(seen[-1].index("我下周去上海出差") < seen[-1].index("几点的车"),
              "L2 重排上下文不是旧→新")
        seen.clear()
        await rmem.recall_l2("几点的车", now=rnow,
                             context="用户甲：外部上下文测试\n角色A：收到")
        check(seen and "外部上下文测试" in seen[-1] and "最近对话" in seen[-1],
              "recall_l2 未使用外部 context")
        check("我下周去上海出差" not in seen[-1], "外部 context 仍混入 dialogs")
        seen.clear()
        await rmem.recall_l2("几点的车", now=rnow, context="")
        check(seen and "最近对话" not in seen[-1], "空 context 未关闭上下文")
        rmem.close()

        async def equal_scores(query: str, docs: list[str]) -> list[float]:
            return [0.9 for _ in docs]

        wmem = Memory(":memory:", rerank=equal_scores)
        wmem._conn.execute(
            "INSERT INTO l2_memories(type,content,importance,status,created_day,updated_day)"
            " VALUES('fact','近期记忆',0.9,'active','2026-11-18','2026-11-18')")
        wmem._conn.execute(
            "INSERT INTO l2_memories(type,content,importance,status,created_day,updated_day)"
            " VALUES('fact','陈旧记忆',0.9,'active','2026-01-01','2026-01-01')")
        wmem._conn.commit()
        wnow = datetime(2026, 11, 18, 21, 30, tzinfo=cfg.tz()).timestamp()
        wrows = await wmem.recall_l2("测试查询", now=wnow, context="")
        check([r["content"] for r in wrows] == ["近期记忆", "陈旧记忆"],
              "L2 加权公式未按激活值排序")
        check(abs(wrows[0]["rel"] - 0.9) < 1e-9, "L2 返回的 rel 不是重排分")
        check(wrows[0]["score"] > wrows[1]["score"], "L2 综合分未体现激活值")
        wmem.close()

        pmem = Memory(":memory:")
        for content, due in (("过期承诺", "2026-11-20"),
                             ("未来承诺", "2026-12-01"),
                             ("无期限承诺", None)):
            pmem._conn.execute(
                "INSERT INTO promises(content,due_date,status,created_day,updated_day)"
                " VALUES(?,?,'pending','2026-11-01','2026-11-01')", (content, due))
        pmem._conn.commit()
        check(pmem._expire_overdue_promises(today="2026-11-27") == 1,
              "过期承诺未自动关闭")
        statuses = {r["content"]: r["status"] for r in pmem._conn.execute(
            "SELECT content,status FROM promises")}
        check(statuses["过期承诺"] == "done", "过期承诺状态不是 done")
        check(statuses["未来承诺"] == "pending" and statuses["无期限承诺"] == "pending",
              "未到期/无期限承诺被误关")
        pmem.close()

        smem = Memory(":memory:")
        check(smem.get_stereotype("1")["stereotype_text"] == "",
              "刻板印象默认值为空")
        check(smem.count_dialogs_after("1", 0) == 0, "刻板印象游标初始计数应为 0")
        smem.save_stereotype("1", "旧标签", 0)
        check(smem.get_stereotype("1")["stereotype_text"] == "旧标签",
              "刻板印象写入/读取")
        await smem.add("第一句", "回复", "2026-11-18", 0.5,
                       ts="2026-11-18T21:00:00+08:00", user_name="甲",
                       assistant_name="角色A", user_id="1")
        check(smem.count_dialogs_after("1", 0) == 1, "游标之后对话计数")
        srows = smem.get_dialogs_after("1", 0)
        check(bool(srows) and srows[0]["user_text"] == "第一句",
              "按游标读取对话记录")
        cursor = int(srows[-1]["id"])
        smem.save_stereotype("1", "新标签", cursor)
        state = smem.get_stereotype("1")
        check(state["stereotype_text"] == "新标签"
              and state["last_analyzed_dialog_id"] == cursor,
              "刻板印象游标推进")
        try:
            smem.save_stereotype("", "公共层不该写", 0)
        except ValueError:
            check(True, "公共层拒绝写入刻板印象")
        else:
            check(False, "公共层拒绝了写入刻板印象")
        smem.close()

        mem.close()

    asyncio.run(run())
    return errors


def _demo() -> None:
    async def run() -> None:
        mem = Memory(":memory:")
        await mem.add("晚上不知道吃啥", "要不整点炸鸡？", "2026-11-16", 0.7,
                      ts="2026-11-16T21:03:00+08:00", user_name="用户甲", assistant_name="角色A")
        await mem.add("我今天好累啊", "累就瘫会儿", "2026-11-17", 0.6,
                      ts="2026-11-17T22:40:00+08:00", user_name="用户甲", assistant_name="角色A")
        await mem.add("我在看信号与系统", "我上学期背过这个", "2026-10-20", 0.4,
                      ts="2026-10-20T19:15:00+08:00", user_name="用户甲", assistant_name="角色A")
        print("== 分桶记忆（history[0]）==")
        print(format_block(await mem.recall_old()))
        print("\n== 语义召回（尾部）==")
        print(format_block(await mem.recall("晚上吃什么", min_rel=0.05), "相关记忆："))
        mem.close()

    asyncio.run(run())


def main() -> None:
    ap = argparse.ArgumentParser(description=f"memory v{__version__}")
    ap.add_argument("--db", default="", help="默认 data/<角色>.db")
    ap.add_argument("--character", default="char_1")
    ap.add_argument("--add", default="", help="对方说的话")
    ap.add_argument("--reply", default="")
    ap.add_argument("--day", default="")
    ap.add_argument("--score", type=float, default=None)
    ap.add_argument("--recall", default="")
    ap.add_argument("--old", action="store_true")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.demo:
        _demo()
        return
    if args.selftest:
        problems = selftest()
        if problems:
            print(f"发现 {len(problems)} 个问题：")
            for p in problems:
                print(" -", p)
            raise SystemExit(1)
        print("全部不变量通过")
        return

    mem = Memory(args.db or None, character=args.character)

    async def run() -> None:
        if args.add:
            print("added:", await mem.add(args.add, args.reply, args.day, args.score))
        if args.recall:
            for r in await mem.recall(args.recall):
                print(f"{r['score']:.3f}  {r['user_text']} → {r['reply_text']}")
        if args.old:
            print(format_block(await mem.recall_old()) or "（空）")
        if args.stats:
            print(json.dumps(mem.stats(), ensure_ascii=False, indent=1))
        mem.close()

    asyncio.run(run())


if __name__ == "__main__":
    main()
