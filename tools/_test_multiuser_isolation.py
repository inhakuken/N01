# -*- coding: utf-8 -*-
"""多用户隔离验收脚本（不需要网络、不需要真实 Key）。

覆盖：
1. 实时上下文隔离：A/B 同角色同天，各自的 system/contents 不串。
2. 记忆写入与召回隔离：dialogs / vectors / L2 / 承诺 / L1 / 日记 按 user_id 过滤。
3. 精炼隔离：同一天触发结算 + 精炼，生成两份 L1 / 日记，互不混杂。
4. 并发无阻塞：A 的回合锁/结算锁被占用时，B 仍能正常跑完一轮。
5. 删角色不串记忆：库/outbox/联系人清理干净，角色 ID 不复用。
6. 回归：tools/_test_multibot.py 继续通过。

运行：
    .\\.venv\\Scripts\\python.exe tools\\_test_multiuser_isolation.py
"""
from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import prompts, timeutil  # noqa: E402
from app.chat.context import ContextBuilder  # noqa: E402
from app.chat.pipeline import Pipeline  # noqa: E402
from app.memory_bridge import MemoryBridge  # noqa: E402
from app.qq.gateway import Inbound, SendResult  # noqa: E402
from app.settler import Settler  # noqa: E402
from app.storage import Store  # noqa: E402
from memory import Memory  # noqa: E402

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


def user(uid: str, nick: str, cid: str, openid: str) -> dict:
    return {
        "id": uid, "qq_openid": openid, "nickname": nick,
        "character_id": cid, "active_character_id": cid,
        "is_bound": True, "is_rejected": False,
        "bind_code": {"code": None, "expires_at": None, "fail_count": 0, "locked_until": None},
        "proactive_blocked": False, "proactive_blocked_reason": None,
        "last_interaction_at": None, "last_proactive_at": None,
        "created_at": timeutil.iso(),
    }


def msg(mid: str, role: str, uid: str, nick: str, text: str, day: str) -> dict:
    return {
        "id": mid, "role": role, "user_id": uid, "user_nickname": nick,
        "content": text, "media_type": "text", "media_path": None,
        "media_desc": None, "media_meta": None, "is_proactive": False,
        "is_synthetic": False, "ref_idx": None, "qq_msg_id": None,
        "send_status": "sent" if role == "assistant" else None,
        "reply_status": None if role == "assistant" else "ok",
        "fail_reason": None,
        "created_at": f"{day}T12:00:0{1 if uid == '1' else 2}+08:00",
    }


class FakeHub:
    async def publish(self, event, data):
        return None


class FakeSender:
    def __init__(self):
        self.sent = []

    def next_seq(self, msg_id):
        return 1

    async def send_text(self, openid, content, *, msg_id=None, msg_seq=1, message_reference=None):
        self.sent.append((openid, content))
        return SendResult(True, "MOCK", None)

    async def send_typing(self, openid, msg_id, msg_seq, seconds=30):
        return SendResult(True, None, None)

    async def send_media(self, openid, data, file_type, *, msg_id=None, msg_seq=1, filename="file"):
        return SendResult(True, "MOCK_MEDIA", None)


class FakeTTS:
    def enabled(self):
        return False


class FakeLLM:
    async def stream(self, system, contents, **_):
        from app.chat.llm_router import Chunk
        yield Chunk("text", "<reply>收到</reply>")

    async def complete(self, system, prompt, **_):
        return "0.7"


class FakeContext:
    def __init__(self):
        self.calls = []

    async def build(self, char, user, text, media_parts=None, logical=None,
                    mode="chat", pulse=None, exclude_msg_id=None):
        from app.chat.context import BuiltContext
        self.calls.append((str(user.get("id")), text))
        return BuiltContext(
            system=f"你是{char['name']}。当前用户：{user.get('nickname')}",
            contents=[{"role": "user", "content": [{"type": "text", "text": text or ""}]}],
            logical_date=logical or timeutil.logical_date(),
            estimated_tokens=10,
        )


def cfg_getter():
    return {
        "qq": {"input_notify_enabled": False, "input_notify_counts": False,
               "enabled": False},
        "limits": {"inbound_per_minute": 100, "input_debounce_ms": 0,
                   "reply_max_bubbles": 2, "max_attachments_in_context": 3,
                   "max_recalled_images": 0, "context_warn_tokens": 200000},
        "memory": {"recall_enabled": False, "old_prompt_enabled": False},
    }


async def test_context_isolation(tmp: Path) -> None:
    print("\n[1] 实时上下文隔离")
    store = Store(tmp / "ctx")
    await store.save_character(char("1", "角色A"))
    await store.save_users({"users": [user("1", "甲", "1", "OPENID_A"),
                                      user("2", "乙", "1", "OPENID_B")]})
    day = timeutil.logical_date()
    await store.append_message("1", day, msg("a1", "user", "1", "甲", "甲的秘密是蓝色", day))
    await store.append_message("1", day, msg("a2", "assistant", "1", "甲", "记住了", day))
    await store.append_message("1", day, msg("b1", "user", "2", "乙", "乙的秘密是红色", day))

    builder = ContextBuilder(store, cfg_getter, llm=None, memory=None)
    built_a = await builder.build({"id": "1", "name": "角色A"}, {"id": "1", "nickname": "甲"}, "在吗")
    built_b = await builder.build({"id": "1", "name": "角色A"}, {"id": "2", "nickname": "乙"}, "在吗")
    text_a = json.dumps(built_a.contents, ensure_ascii=False) + built_a.system
    text_b = json.dumps(built_b.contents, ensure_ascii=False) + built_b.system
    check("甲的秘密是蓝色" in text_a, "A 的上下文包含 A 自己的历史")
    check("乙的秘密是红色" not in text_a, "A 的上下文不含 B 的文本")
    check("乙的秘密是红色" in text_b, "B 的上下文包含 B 自己的历史")
    check("甲的秘密是蓝色" not in text_b, "B 的上下文不含 A 的文本")


async def test_memory_isolation(tmp: Path) -> None:
    print("\n[2] 记忆写入与召回隔离")
    db = tmp / "mem" / "1.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    mem = Memory(db_path=db, character="1")
    mem.cfg.rewrite_enabled = False
    mem.cfg.rerank_enabled = False
    day = "2026-11-29"
    await mem.add("甲喜欢蓝色", "蓝色好看", day, 0.8, ts=f"{day}T10:00:00+08:00",
                  user_name="甲", user_id="1")
    await mem.add("乙喜欢红色", "红色热烈", day, 0.8, ts=f"{day}T10:05:00+08:00",
                  user_name="乙", user_id="2")
    await mem.add("公共公告：周末停服", "收到", day, 0.5, ts=f"{day}T10:10:00+08:00",
                  user_name="", user_id="")
    mem.add_attachment(msg_id="att_a", day=day, kind="image", mime="image/jpeg",
                       data_b64="YQ==", user_id="1")
    mem.add_attachment(msg_id="att_b", day=day, kind="image", mime="image/jpeg",
                       data_b64="Yg==", user_id="2")
    mem.set_attachment_vec("att_a", [0.1] * mem.cfg.dims)
    mem.set_attachment_vec("att_b", [0.2] * mem.cfg.dims)
    mem._apply_l2_operations(day, [
        {"action": "ADD", "type": "preference", "content": "甲爱蓝色", "importance": 0.7},
    ], [], "1")
    mem._apply_l2_operations(day, [
        {"action": "ADD", "type": "preference", "content": "乙爱红色", "importance": 0.7},
    ], [], "2")
    mem._apply_l2_operations(day, [
        {"action": "ADD", "type": "fact", "content": "周末停服", "importance": 0.5},
    ], [], "")
    mem._apply_promise_operations(day, [
        {"action": "ADD", "content": "甲答应周日交作业", "due_date": None},
    ], [], "1")
    mem._apply_promise_operations(day, [
        {"action": "ADD", "content": "乙答应周一交作业", "due_date": None},
    ], [], "2")
    mem.save_l1_profile("甲的画像", day, "1")
    mem.save_l1_profile("乙的画像", day, "2")
    mem.save_daily_summary(day, "甲的一天", "1")
    mem.save_daily_summary(day, "乙的一天", "2")

    cands = mem._candidates(time.time(), "1")
    texts = " ".join(str(c.get("user_text") or "") for c in cands)
    check("甲喜欢蓝色" in texts, "A 的候选池包含 A 的对话")
    check("乙喜欢红色" not in texts, "A 的候选池不含 B 的对话")
    check(any(str(c["id"]) == "att:att_a" for c in cands), "A 的候选池包含 A 的附件")
    check(not any(str(c["id"]) == "att:att_b" for c in cands), "A 的候选池不含 B 的附件")
    check("公共公告" in texts, "A 的候选池包含公共层")

    rows = await mem.recall("乙喜欢红色", min_rel=0.0, max_items=50,
                            budget_tokens=10000, user_id="1")
    got = " ".join(r["user_text"] for r in rows)
    check("乙喜欢红色" not in got, "A 召回不到 B 的对话")
    check("甲喜欢蓝色" in got, "A 能召回自己的对话")

    l2_a = mem.list_l2("active", 200, "1")
    l2_text = " ".join(r["content"] for r in l2_a)
    check("甲爱蓝色" in l2_text and "乙爱红色" not in l2_text, "A 的 L2 不含 B")
    check("周末停服" in l2_text, "A 的 L2 包含公共层")
    l2_b = mem.list_l2("active", 200, "2")
    check("乙爱红色" in " ".join(r["content"] for r in l2_b), "B 的 L2 正常")

    p_a = [p["content"] for p in mem.get_pending_promises("1")]
    check("甲答应周日交作业" in p_a and all("乙" not in p for p in p_a), "承诺按用户隔离")
    check(mem.get_l1_profile("1") == "甲的画像" and mem.get_l1_profile("2") == "乙的画像",
          "L1 画像按用户隔离")
    sums_a = [s["content"] for s in mem.get_recent_summaries(5, "1")]
    check(sums_a == ["甲的一天"], "日记按用户隔离")
    check(mem.list_users_meta() and {m["user_id"] for m in mem.list_users_meta()} >= {"1", "2"},
          "users_meta 自动登记联系人")
    mem.close()


class ScoreLLM:
    async def complete(self, system, prompt, **_):
        return "0.7"


class ConsolidateLLM:
    async def complete(self, system, prompt, **_):
        uid = "1" if "user_id=1" in prompt else ("2" if "user_id=2" in prompt else "")
        return json.dumps({
            "daily_summary": f"用户{uid}的一天",
            "l1_profile": f"用户{uid}的画像",
            "promise_operations": [],
            "vow_operations": [],
            "l2_operations": [
                {"action": "ADD", "type": "fact",
                 "content": f"用户{uid}的独有事实", "importance": 0.6}
            ],
        }, ensure_ascii=False)


async def test_consolidate_isolation(tmp: Path) -> None:
    print("\n[3] 结算 + 精炼按人分组")
    store = Store(tmp / "settle")
    await store.save_character(char("1", "角色A"))
    await store.save_users({"users": [user("1", "甲", "1", "A"), user("2", "乙", "1", "B")]})
    day = "2026-11-29"
    await store.append_message("1", day, msg("u1", "user", "1", "甲", "我是甲", day))
    await store.append_message("1", day, msg("r1", "assistant", "1", "甲", "你好甲", day))
    await store.append_message("1", day, msg("u2", "user", "2", "乙", "我是乙", day))
    await store.append_message("1", day, msg("r2", "assistant", "2", "乙", "你好乙", day))

    class BridgeCfg:
        def __call__(self):
            return {"memory": {"consolidate": {"temperature": 0.3,
                                              "max_output_tokens": 512,
                                              "extra_body": {}}}}

    bridge = MemoryBridge(store, cfg_getter, ScoreLLM(),
                          consolidate_llm=ConsolidateLLM(),
                          consolidate_cfg_getter=BridgeCfg(),
                          memory_dir=tmp / "settle_mem")
    added = await bridge.settle_day({"id": "1", "name": "角色A"}, day)
    check(added == 2, "结算写入两条对话（每用户一条）")

    mem = bridge.mem("1")
    stats = await bridge.consolidate({"id": "1", "name": "角色A"}, day)
    check(stats.get("users") == 2, "精炼覆盖两个用户")
    l1_1 = mem.get_l1_profile("1")
    l1_2 = mem.get_l1_profile("2")
    check(bool(l1_1) and bool(l1_2), "两个用户各自的 L1 已生成")
    check(l1_1 != l1_2, "两份 L1 内容不同")
    check("用户1" in l1_1 and "用户2" not in l1_1, "用户1 的 L1 不含用户2")
    check("用户2" in l1_2 and "用户1" not in l1_2, "用户2 的 L1 不含用户1")
    day1 = [s["content"] for s in mem.get_recent_summaries(5, "1")]
    day2 = [s["content"] for s in mem.get_recent_summaries(5, "2")]
    check(len(day1) == 1 and len(day2) == 1 and day1 != day2, "两个用户各一条日记")
    l2_1 = " ".join(r["content"] for r in mem.list_l2("active", 100, "1"))
    check("用户1" in l2_1 and "用户2" not in l2_1, "L2 按用户写入")
    built = await bridge.rebuild_snapshots("1", day)
    snap1 = (tmp / "settle" / "store" / "char_1" / "memory_prompt"
             / "user_1" / f"{timeutil.logical_date()}.md")
    snap2 = (tmp / "settle" / "store" / "char_1" / "memory_prompt"
             / "user_2" / f"{timeutil.logical_date()}.md")
    check(built == 2, "按用户生成长期记忆快照（2 份）")
    check(snap1.is_file() and "用户1" in snap1.read_text("utf-8")
          and "用户2" not in snap1.read_text("utf-8"), "用户1 的快照不含用户2")
    check(snap2.is_file() and "用户2" in snap2.read_text("utf-8")
          and "用户1" not in snap2.read_text("utf-8"), "用户2 的快照不含用户1")
    settler = Settler(store, memory=bridge)
    settled = await settler.run({"id": "1", "name": "角色A"}, day, force=True)
    check(settled.get("state") == "done", "Settler 结算 DAG（含按人快照）完成")
    bridge.close_all()


class FakeCfgStore:
    def __init__(self):
        self.data = {"qq": {"bots": {"1": {"app_id": "x"}}},
                     "llm": {"characters": {"1": {"model": "m"}}}}

    def load(self):
        return self.data

    def save(self, cfg):
        self.data = cfg


class FakeMemoryAdmin:
    def __init__(self):
        self.closed = []

    def close_memory(self, cid):
        self.closed.append(cid)


async def test_lock_and_delete(tmp: Path) -> None:
    print("\n[4] 并发锁：不同用户 / 结算不互相阻塞")
    store = Store(tmp / "lock")
    await store.save_character(char("1", "角色A"))
    await store.save_users({"users": [user("1", "甲", "1", "A"), user("2", "乙", "1", "B")]})
    sender = FakeSender()
    pipeline = Pipeline(
        store=store, cfg_getter=cfg_getter, hub=FakeHub(), llm=FakeLLM(),
        llm_for=lambda cid: FakeLLM(), context=FakeContext(), tts=FakeTTS(),
        sender=sender, memory=None,
    )
    lock_a = pipeline.lock("1", "1")
    await lock_a.acquire()
    try:
        check(not pipeline.lock("1", "2").locked(), "B 的锁没有被 A 占用")
        await asyncio.wait_for(pipeline.lock("1", "2").acquire(), timeout=1.0)
        pipeline.lock("1", "2").release()
        check(True, "B 的回合锁可立即获取")
    finally:
        lock_a.release()

    settler = Settler(store, memory=None)
    settle_lock = settler.lock("1")
    await settle_lock.acquire()
    try:
        inbound = Inbound(event_id="e1", openid="B", content="在吗",
                          msg_id="M1", character_id="1")
        await asyncio.wait_for(pipeline._process_inbound(inbound, 1), timeout=3.0)
        check(any(o == "B" for o, _ in sender.sent), "结算锁被占用时 B 仍能收到回复")
    finally:
        settle_lock.release()

    print("\n[5] 删角色：清理库/outbox/联系人，ID 不复用")
    from app.api.routes import purge_character

    data_dir = tmp / "del" / "data"
    mem_dir = tmp / "del" / "memory" / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    mem_dir.mkdir(parents=True, exist_ok=True)
    store2 = Store(data_dir)
    cid1 = await store2.next_character_id()
    await store2.save_character(char(cid1, "角色A"))
    await store2.save_users({"users": [user("1", "甲", cid1, "A")]})
    (data_dir / "outbox.json").write_text(
        json.dumps({f"char_{cid1}|2026-11-29": {"state": "done"}}), "utf-8")
    for suffix in ("", "-wal", "-shm"):
        (mem_dir / f"{cid1}.db{suffix}").write_bytes(b"x")

    # 不要动仓库里的真实 prompts/：把 prompts.DIR 临时指到沙盒
    prompts_sandbox = tmp / "del" / "prompts"
    prompts_sandbox.mkdir(parents=True, exist_ok=True)
    old_prompts_dir = prompts.DIR
    prompts.DIR = prompts_sandbox
    (prompts_sandbox / f"char_{cid1}.md").write_text("临时人设", "utf-8")
    (prompts_sandbox / f"call_{cid1}.md").write_text("临时电话人设", "utf-8")

    class Ctx:
        pass

    ctx = Ctx()
    ctx.store = store2
    ctx.config = FakeCfgStore()
    ctx.memory = FakeMemoryAdmin()
    async def _reload():
        return None
    ctx.reload_gateways = _reload

    try:
        out = await purge_character(ctx, cid1)
    finally:
        prompts.DIR = old_prompts_dir
    check(not (mem_dir / f"{cid1}.db").exists(), "记忆库主文件已删除")
    check(not (mem_dir / f"{cid1}.db-wal").exists(), "WAL 已删除")
    check(not (mem_dir / f"{cid1}.db-shm").exists(), "SHM 已删除")
    check(not (prompts_sandbox / f"call_{cid1}.md").exists(), "电话人设已删除")
    check(out["outbox_records"] == [f"char_{cid1}|2026-11-29"], "outbox 记录已清理")
    users = json.loads((data_dir / "users.json").read_text("utf-8"))["users"]
    check(users[0]["character_id"] is None and not users[0]["is_bound"], "联系人已解绑")
    check(cid1 not in ctx.config.load()["qq"]["bots"], "bot 配置已清理")
    check(cid1 not in ctx.config.load()["llm"]["characters"], "模型覆盖已清理")
    check(cid1 in ctx.memory.closed, "Memory 实例已关闭")
    new_id = await store2.next_character_id()
    check(new_id != cid1, f"新建角色 ID 不复用（{new_id}）")


def test_schema_migration(tmp: Path) -> None:
    print("\n[0] 旧库表结构幂等迁移")
    db = tmp / "old" / "9.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.executescript(
        """
        CREATE TABLE dialogs(id INTEGER PRIMARY KEY AUTOINCREMENT, user_text TEXT NOT NULL,
          reply_text TEXT DEFAULT '', user_name TEXT DEFAULT '', assistant_name TEXT DEFAULT '',
          happened_at TEXT DEFAULT '', importance REAL DEFAULT 0.5, times TEXT DEFAULT '[]',
          day TEXT, created_at TEXT);
        CREATE TABLE l1_profile(id INTEGER PRIMARY KEY CHECK (id = 1),
          content TEXT NOT NULL DEFAULT '', updated_day TEXT NOT NULL DEFAULT '',
          updated_at REAL NOT NULL DEFAULT 0);
        CREATE TABLE daily_summaries(day TEXT PRIMARY KEY, content TEXT NOT NULL,
          created_at REAL NOT NULL);
        INSERT INTO dialogs(user_text,reply_text,day) VALUES('旧对话','旧回复','2026-11-20');
        INSERT INTO l1_profile(id,content,updated_day,updated_at) VALUES(1,'旧画像','2026-11-20',1);
        INSERT INTO daily_summaries(day,content,created_at) VALUES('2026-11-20','旧日记',1);
        """
    )
    con.commit()
    con.close()
    mem = Memory(db_path=db, character="9")
    cols = {r[1] for r in mem._conn.execute("PRAGMA table_info(dialogs)")}
    check("user_id" in cols, "dialogs 已补 user_id 列")
    check(mem.get_l1_profile("") == "旧画像", "旧 L1 迁到公共层")
    check([s["content"] for s in mem.get_recent_summaries(5, "")] == ["旧日记"],
          "旧日记迁到公共层")
    mem.close()
    mem2 = Memory(db_path=db, character="9")
    check(mem2.get_l1_profile("") == "旧画像", "重复初始化不丢数据")
    mem2.close()


def run_multibot_regression() -> None:
    print("\n[6] 回归：tools/_test_multibot.py")
    out = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "_test_multibot.py")],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        cwd=str(ROOT), timeout=120,
    )
    print((out.stdout or "").strip())
    if out.stderr.strip():
        print((out.stderr or "").strip()[:2000])
    check(out.returncode == 0 and "ALL OK" in (out.stdout or ""),
          "_test_multibot.py 全部通过")


async def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ac_multiuser_"))
    try:
        test_schema_migration(tmp)
        await test_context_isolation(tmp)
        await test_memory_isolation(tmp)
        await test_consolidate_isolation(tmp)
        await test_lock_and_delete(tmp)
        run_multibot_regression()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n" + "=" * 60)
    if FAILS:
        print(f"FAILED: {len(FAILS)} 项")
        for item in FAILS:
            print(" -", item)
        return 1
    print("ALL OK：多用户隔离 / 并发 / 删除 / 旧库迁移 / 回归 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
