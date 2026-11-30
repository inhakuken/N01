# -*- coding: utf-8 -*-
"""主观刻板印象验收脚本（无需网络、无需真实 Key）。

覆盖：
1. 严格解耦：干净解释器里 import memory.stereotype 不加载任何 app.*
2. 幂等建表：user_version=1 的旧库打开后自动建 user_stereotypes，原数据无损
3. 增量游标与跨天累计：6 轮跳过、累计 11 轮更新、再触发跳过
4. 多用户隔离：A/B 快照各含各的刻板印象，公共层不写
5. System Prompt 顺序：基础人设 → 刻板印象 → L1 → 日记
6. 回归：_test_multiuser_isolation.py / _test_multibot.py

运行：
    .\\.venv\\Scripts\\python.exe tools\\_test_stereotype.py
"""
from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import prompts, timeutil  # noqa: E402
from app.chat.context import ContextBuilder  # noqa: E402
from app.memory_bridge import MemoryBridge  # noqa: E402
from app.storage import Store  # noqa: E402
from memory import Memory  # noqa: E402
from memory.stereotype import (  # noqa: E402
    format_stereotype_block,
    update_user_stereotype,
)

FAILS: list[str] = []


def check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  [ok] {msg}")
    else:
        print(f"  [FAIL] {msg}")
        FAILS.append(msg)


def char(cid: str, name: str) -> dict:
    return {
        "id": cid, "name": name, "avatar_url": "", "bank_id": f"char_{cid}",
        "tts_enabled": False, "tts_voice": "XiaoKong", "tts_speed": 1.0,
        "heartbeat_enabled": False, "heartbeat_interval_minutes": 30,
        "heartbeat_active_start": "07:00", "heartbeat_active_end": "23:30",
        "max_daily_proactive_per_user": 2, "daily_token_budget": 200000,
        "created_at": timeutil.iso(),
    }


def user(uid: str, nick: str, cid: str) -> dict:
    return {
        "id": uid, "qq_openid": f"OPENID_{uid}", "nickname": nick,
        "character_id": cid, "active_character_id": cid,
        "is_bound": True, "is_rejected": False,
        "bind_code": {"code": None, "expires_at": None, "fail_count": 0, "locked_until": None},
        "proactive_blocked": False, "proactive_blocked_reason": None,
        "last_interaction_at": None, "last_proactive_at": None,
        "created_at": timeutil.iso(),
    }


def cfg_getter():
    return {
        "memory": {
            "stereotype_enabled": True,
            "stereotype_min_turns": 10,
            "old_prompt_enabled": True,
            "recall_enabled": False,
        },
        "limits": {"max_attachments_in_context": 3, "context_warn_tokens": 200000},
        "qq": {"input_notify_enabled": False, "input_notify_counts": False},
    }


class CountingLLM:
    def __init__(self, reply: str = "[对他贴的标签]\n- 测试标签\n[我的直觉反应]\n- 例外提醒：暂无"):
        self.calls = 0
        self.last_prompt = ""
        self.reply = reply

    async def complete(self, system, prompt, **_):
        self.calls += 1
        self.last_prompt = prompt
        return self.reply


def test_decoupled() -> None:
    print("\n[1] 严格解耦检查")
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "import memory.stereotype\n"
        "bad = [m for m in sys.modules if m == 'app' or m.startswith('app.')]\n"
        "print(bad)\n"
        "raise SystemExit(1 if bad else 0)\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                         text=True, encoding="utf-8", errors="replace", timeout=60)
    check(out.returncode == 0, "memory.stereotype 不加载任何 app.* 模块")
    if out.returncode != 0:
        print("   stdout:", out.stdout.strip()[:400])
        print("   stderr:", out.stderr.strip()[:400])


def test_idempotent_schema(tmp: Path) -> None:
    print("\n[2] 幂等建表（user_version=1 旧库）")
    db = tmp / "legacy" / "1.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.executescript(
        """
        CREATE TABLE dialogs(id INTEGER PRIMARY KEY AUTOINCREMENT, user_text TEXT NOT NULL,
          reply_text TEXT DEFAULT '', user_name TEXT DEFAULT '', assistant_name TEXT DEFAULT '',
          happened_at TEXT DEFAULT '', importance REAL DEFAULT 0.5, times TEXT DEFAULT '[]',
          day TEXT, created_at TEXT);
        INSERT INTO dialogs(user_text,reply_text,day) VALUES('旧对话','旧回复','2026-11-20');
        PRAGMA user_version=1;
        """
    )
    con.commit()
    con.close()

    mem = Memory(db_path=db, character="1")
    tables = {r[0] for r in mem._conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    check("user_stereotypes" in tables, "旧库自动创建 user_stereotypes")
    check(mem.count() == 1, "旧库原有对话无损")
    check(mem.get_stereotype("1")["stereotype_text"] == "", "新表默认可读")
    mem.close()


def minute_ts(day: str, minute: int) -> str:
    return f"{day}T{9 + minute // 60:02d}:{minute % 60:02d}:00+08:00"


async def test_incremental(tmp: Path) -> None:
    print("\n[3] 增量游标与跨天累计")
    day1, day2 = "2026-11-28", "2026-11-29"
    mem = Memory(db_path=tmp / "inc" / "1.db", character="1")
    for i in range(6):
        await mem.add(f"第一天的第{i}句", "嗯", day1, 0.5,
                      ts=minute_ts(day1, i), user_name="甲",
                      assistant_name="角色A", user_id="1")
    llm = CountingLLM()
    r1 = await update_user_stereotype(
        mem, llm, user_id="1", user_name="甲", character_name="角色A",
        character_persona="人设", min_new_turns=10)
    check(r1.get("updated") is False and r1.get("reason") == "insufficient_turns",
          "6 轮 < 10：跳过")
    check(llm.calls == 0, "未达到阈值时不调用 LLM")
    check(mem.get_stereotype("1")["last_analyzed_dialog_id"] == 0, "游标保持 0")

    for i in range(5):
        await mem.add(f"第二天的第{i}句", "好", day2, 0.5,
                      ts=minute_ts(day2, i), user_name="甲",
                      assistant_name="角色A", user_id="1")
    r2 = await update_user_stereotype(
        mem, llm, user_id="1", user_name="甲", character_name="角色A",
        character_persona="人设", min_new_turns=10)
    check(r2.get("updated") is True and r2.get("turns") == 11, "累计 11 轮触发更新")
    check(llm.calls == 1, "只调用一次 LLM")
    state = mem.get_stereotype("1")
    last_id = int(mem._conn.execute(
        "SELECT MAX(id) FROM dialogs WHERE user_id='1'").fetchone()[0])
    check(bool(state["stereotype_text"]), "刻板印象已落库")
    check(state["last_analyzed_dialog_id"] == last_id, "游标推进到第 11 轮 id")
    check("测试标签" in llm.last_prompt or "新增对话记录" in llm.last_prompt,
          "prompt 含新增对话段")

    r3 = await update_user_stereotype(
        mem, llm, user_id="1", user_name="甲", character_name="角色A",
        character_persona="人设", min_new_turns=10)
    check(r3.get("updated") is False and r3.get("pending_turns") == 0,
          "紧接着再触发：0 轮，跳过")
    check(llm.calls == 1, "跳过时不重复调用 LLM")

    empty = CountingLLM(reply="```\n\n```")
    await mem.add("第三句", "嗯", "2026-11-30", 0.5,
                  ts="2026-11-30T09:00:00+08:00", user_name="甲",
                  assistant_name="角色A", user_id="1")
    before = mem.get_stereotype("1")
    import logging
    stereotype_log = logging.getLogger("memory.stereotype")
    old_level = stereotype_log.level
    stereotype_log.setLevel(logging.CRITICAL)  # 这条用例会故意触发"空输出"告警
    try:
        r4 = await update_user_stereotype(
            mem, empty, user_id="1", user_name="甲", character_name="角色A",
            character_persona="人设", min_new_turns=1)
    finally:
        stereotype_log.setLevel(old_level)
    check(r4.get("updated") is False and r4.get("reason") == "empty_output",
          "空输出不覆盖旧值")
    check(mem.get_stereotype("1")["last_analyzed_dialog_id"]
          == before["last_analyzed_dialog_id"], "空输出不推进游标")
    check(format_stereotype_block("甲", "") == "", "空刻板印象不生成注入块")
    mem.close()


async def test_multi_user(tmp: Path) -> None:
    print("\n[4] 多用户严格隔离（快照）")
    day = "2026-11-29"
    store = Store(tmp / "mu" / "data")
    await store.save_character(char("1", "角色A"))
    await store.save_users({"users": [user("1", "甲", "1"), user("2", "乙", "1")]})
    bridge = MemoryBridge(store, cfg_getter, CountingLLM(), memory_dir=tmp / "mu" / "mem")
    mem = bridge.mem("1")
    await mem.add("甲喜欢蓝色", "蓝色好看", day, 0.7, ts=f"{day}T10:00:00+08:00",
                  user_name="甲", assistant_name="角色A", user_id="1")
    await mem.add("乙喜欢红色", "红色热烈", day, 0.7, ts=f"{day}T10:05:00+08:00",
                  user_name="乙", assistant_name="角色A", user_id="2")
    mem.save_l1_profile("甲的L1", day, "1")
    mem.save_l1_profile("乙的L1", day, "2")
    mem.save_stereotype("1", "A_STEREOTYPE", 0)
    mem.save_stereotype("2", "B_STEREOTYPE", 0)

    built = await bridge.rebuild_snapshots("1", day)
    check(built == 2, "按用户生成 2 份快照")
    base = tmp / "mu" / "data" / "store" / "char_1" / "memory_prompt"
    snap1 = base / "user_1" / f"{timeutil.logical_date()}.md"
    snap2 = base / "user_2" / f"{timeutil.logical_date()}.md"
    text1 = snap1.read_text("utf-8") if snap1.is_file() else ""
    text2 = snap2.read_text("utf-8") if snap2.is_file() else ""
    check(text1.startswith("[你对甲"), "A 快照顶部是 A 的刻板印象")
    check("A_STEREOTYPE" in text1 and "B_STEREOTYPE" not in text1, "A 快照不含 B 的刻板印象")
    check(text2.startswith("[你对乙"), "B 快照顶部是 B 的刻板印象")
    check("B_STEREOTYPE" in text2 and "A_STEREOTYPE" not in text2, "B 快照不含 A 的刻板印象")
    check(mem.get_stereotype("")["stereotype_text"] == "", "公共层不写刻板印象")
    public_path = base / "user_0" / f"{timeutil.logical_date()}.md"
    check(not public_path.is_file(), "公共层没有刻板印象快照")
    bridge.close_all()


async def test_prompt_order(tmp: Path) -> None:
    print("\n[5] System Prompt 注入顺序")
    day = "2026-11-29"
    store = Store(tmp / "order" / "data")
    await store.save_character(char("1", "角色A"))
    await store.save_users({"users": [user("1", "甲", "1")]})
    prompts_dir = tmp / "order" / "prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    (prompts_dir / "char_1.md").write_text("BASE_PERSONA\n基础人设正文。", "utf-8")
    old_dir = prompts.DIR
    prompts.DIR = prompts_dir
    try:
        bridge = MemoryBridge(store, cfg_getter, CountingLLM(),
                              memory_dir=tmp / "order" / "mem")
        mem = bridge.mem("1")
        await mem.add("今天聊了什么", "聊了聊", day, 0.6,
                      ts=f"{day}T21:00:00+08:00", user_name="甲",
                      assistant_name="角色A", user_id="1")
        mem.save_l1_profile("L1_TEXT", day, "1")
        mem.save_daily_summary(day, "DAY_TEXT", "1")
        mem.save_stereotype("1", "STEREOTYPE_TEXT", 0)
        builder = ContextBuilder(store, cfg_getter, llm=None, memory=bridge)
        built = await builder.build({"id": "1", "name": "角色A"},
                                    {"id": "1", "nickname": "甲"}, "你好")
        system = built.system
        i_base = system.find("BASE_PERSONA")
        i_st = system.find("[你对甲")
        i_l1 = system.find("L1_TEXT")
        i_day = system.find("DAY_TEXT")
        check(-1 not in (i_base, i_st, i_l1, i_day), "四段内容都进入了 system")
        check(i_base < i_st < i_l1 < i_day,
              f"顺序正确：人设({i_base}) < 刻板印象({i_st}) < L1({i_l1}) < 日记({i_day})")
        bridge.close_all()
    finally:
        prompts.DIR = old_dir


def run_script(rel: str) -> None:
    path = ROOT / "tools" / rel
    out = subprocess.run([sys.executable, str(path)], capture_output=True,
                         text=True, encoding="utf-8", errors="replace",
                         cwd=str(ROOT), timeout=300)
    tail = (out.stdout or "").strip().splitlines()[-3:]
    print("  " + " | ".join(tail))
    if out.returncode != 0:
        print((out.stdout or "")[-1500:])
        print((out.stderr or "")[-1500:])
    check(out.returncode == 0 and "ALL OK" in (out.stdout or ""), f"{rel} 继续通过")


def test_regressions() -> None:
    print("\n[6] 回归")
    run_script("_test_multiuser_isolation.py")
    run_script("_test_multibot.py")


async def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ac_stereotype_"))
    try:
        test_decoupled()
        test_idempotent_schema(tmp)
        await test_incremental(tmp)
        await test_multi_user(tmp)
        await test_prompt_order(tmp)
        test_regressions()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n" + "=" * 60)
    if FAILS:
        print(f"FAILED: {len(FAILS)} 项")
        for item in FAILS:
            print(" -", item)
        return 1
    print("ALL OK：解耦 / 幂等建表 / 增量游标 / 多用户隔离 / Prompt 顺序 / 回归 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
