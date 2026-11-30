# -*- coding: utf-8 -*-
"""心跳多用户重构验收（无网络、无真实 Key）。

覆盖：
1. 每日上限已移除：当天 5 条主动消息后 _gate 仍放行
2. 防骚扰底线：2h 冷却、未回复熔断
3. 固定周期无沉默退避：_interval 恒定，连续 skip 不翻倍
4. 单人零额外调用 / 多人由模型选人 / 模型 skip
5. 选人 Prompt 只含公开摘要，不含任何私聊文本
6. users.json 并发更新不丢字段
7. 回归：_test_multiuser_isolation.py / _test_multibot.py

运行：
    .\\.venv\\Scripts\\python.exe tools\\_test_heartbeat_multiuser.py
"""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import tempfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import timeutil  # noqa: E402
from app.chat.heartbeat import HeartbeatEngine  # noqa: E402
from app.chat.pipeline import Pipeline  # noqa: E402
from app.storage import Store  # noqa: E402

FAILS: list[str] = []


def check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  [ok] {msg}")
    else:
        print(f"  [FAIL] {msg}")
        FAILS.append(msg)


def iso_ago(hours: float = 0, minutes: float = 0) -> str:
    return timeutil.iso(timeutil.now() - timedelta(hours=hours, minutes=minutes))


def make_user(uid: str, nick: str, *, last_hours: float = 5,
              last_minutes: float = 0,
              last_proactive: str | None = None) -> dict:
    return {
        "id": uid, "qq_openid": f"OPENID_{uid}", "nickname": nick,
        "character_id": "1", "active_character_id": "1",
        "is_bound": True, "is_rejected": False,
        "bind_code": {"code": None, "expires_at": None, "fail_count": 0, "locked_until": None},
        "proactive_blocked": False, "proactive_blocked_reason": None,
        "last_interaction_at": iso_ago(hours=last_hours, minutes=last_minutes),
        "last_proactive_at": last_proactive,
        "created_at": timeutil.iso(),
    }


def make_char(**over) -> dict:
    char = {
        "id": "1", "name": "角色A", "heartbeat_enabled": True,
        "heartbeat_interval_minutes": 30,
        "heartbeat_active_start": "07:00", "heartbeat_active_end": "23:30",
        "max_daily_proactive_per_user": 2,   # 旧字段：应被忽略
    }
    char.update(over)
    return char


class LockStub:
    def locked(self) -> bool:
        return False


class HubStub:
    async def publish(self, *_a, **_kw):
        return None


class StoreStub:
    def __init__(self, users: list[dict], char: dict, messages: list[dict] | None = None):
        self._users = users
        self.char = char
        self.msgs = messages or []
        self.heartbeats: list[dict] = []

    async def characters(self):
        return [self.char]

    async def character(self, cid):
        return self.char if str(cid) == str(self.char["id"]) else None

    async def users(self):
        return {"users": [dict(u) for u in self._users]}

    async def messages(self, cid, logical, user_id=None):
        return self.msgs

    async def append_heartbeat(self, cid, day, payload):
        self.heartbeats.append(payload)

    async def update_users(self, mutator):
        data = {"users": [dict(u) for u in self._users]}
        result = mutator(data)
        self._users = data["users"]
        return result


class MemoryStub:
    def __init__(self, metas=None, promises=None):
        self.metas = metas or []
        self.promises = promises or {}

    def mem(self, cid):
        return self

    def list_users_meta(self):
        return self.metas

    def get_pending_promises(self, uid):
        return self.promises.get(str(uid), [])


class PipelineStub:
    def __init__(self):
        self.select_calls: list[list[dict]] = []
        self.run_calls: list[dict] = []
        self.select_result = {"user_id": None, "thought": "", "raw": "", "skipped": True}
        self.run_result: dict | None = None
        self.memory = MemoryStub()

    def lock(self, cid, uid):
        return LockStub()

    async def select_heartbeat_target(self, char, summaries):
        self.select_calls.append(summaries)
        return dict(self.select_result)

    async def run_heartbeat_turn(self, char, user, pulse):
        self.run_calls.append({"user": user, "pulse": pulse})
        if self.run_result is not None:
            return dict(self.run_result)
        return {"decision": "proactive", "thought": "想他了",
                "parsed": SimpleNamespace(reply_text="在吗")}


def cfg_getter():
    return {"memory": {}, "limits": {}, "qq": {}}


async def test_gate_no_daily_limit() -> None:
    print("\n[1] 每日上限已移除")
    user = make_user("1", "甲", last_hours=3)
    messages = []
    for _ in range(5):
        messages.append({"user_id": "1", "role": "assistant", "is_proactive": True,
                         "send_status": "sent"})
        messages.append({"user_id": "1", "role": "user", "content": "回一句"})
    store = StoreStub([user], make_char(), messages)
    hb = HeartbeatEngine(store=store, cfg_getter=cfg_getter,
                         pipeline=PipelineStub(), hub=HubStub())
    reason = await hb._gate(make_char(), user, messages)
    check(reason is None, "当天 5 条主动消息后仍能通过 _gate（不再有 daily_limit）")


async def test_gate_protections() -> None:
    print("\n[2] 防骚扰底线")
    store = StoreStub([make_user("1", "甲")], make_char())
    hb = HeartbeatEngine(store=store, cfg_getter=cfg_getter,
                         pipeline=PipelineStub(), hub=HubStub())
    fresh = make_user("1", "甲", last_hours=0, last_minutes=15)
    check(await hb._gate(make_char(), fresh, []) == "cooldown",
          "刚聊过 15 分钟 → cooldown（默认 20 分钟）")

    recent = make_user("1", "甲", last_hours=0, last_minutes=21)
    check(await hb._gate(make_char(), recent, []) is None,
          "距上次互动 21 分钟 → 通过冷却检查")

    custom = make_user("1", "甲", last_hours=0, last_minutes=25)
    check(await hb._gate(make_char(heartbeat_cooldown_minutes=30), custom, []) == "cooldown",
          "角色自定义 30 分钟冷却生效")

    old = make_user("1", "甲", last_hours=5)
    msgs = [
        {"user_id": "1", "role": "user", "content": "你好"},
        {"user_id": "1", "role": "assistant", "is_proactive": True, "send_status": "sent"},
    ]
    check(await hb._gate(make_char(), old, msgs) == "unanswered_proactive",
          "主动消息未回复 → unanswered_proactive")
    msgs.append({"user_id": "1", "role": "user", "content": "我回来了"})
    check(await hb._gate(make_char(), old, msgs) is None,
          "用户回复后熔断解除")


async def test_fixed_interval() -> None:
    print("\n[3] 固定周期，无沉默退避")
    pipeline = PipelineStub()
    pipeline.run_heartbeat_turn = _skip_turn
    store = StoreStub([make_user("1", "甲")], make_char())
    hb = HeartbeatEngine(store=store, cfg_getter=cfg_getter,
                         pipeline=pipeline, hub=HubStub())
    char = make_char()
    before = hb._interval(char)
    for _ in range(5):
        await hb._run(char, make_user("1", "甲"), {})
    after = hb._interval(char)
    check(before == after == 30 * 60, "连续 5 次 skip 后间隔仍为 30 分钟")
    check(not hasattr(hb, "_backoff") and not hasattr(hb, "_skip_streak"),
          "沉默退避状态已移除")

    # 40034100：只做临时推迟，不被固定周期覆盖
    pipeline2 = PipelineStub()
    pipeline2.run_result = {"decision": "proactive_failed", "thought": "",
                            "error": "frequency limit", "code": 40034100}
    store2 = StoreStub([make_user("1", "甲")],
                       make_char(heartbeat_active_start="00:00",
                                 heartbeat_active_end="23:59"))
    hb2 = HeartbeatEngine(store=store2, cfg_getter=cfg_getter,
                          pipeline=pipeline2, hub=HubStub())
    hb2._next_due["1"] = 0
    await hb2._maybe_pulse(make_char(heartbeat_active_start="00:00",
                                     heartbeat_active_end="23:59"))
    remain = hb2._next_due.get("1", 0) - __import__("time").time()
    check(remain > 3500, "40034100 后下一轮推迟约 1 小时（未被 30 分钟覆盖）")


async def _skip_turn(char, user, pulse):
    return {"decision": "skip", "thought": "这会儿不想说话"}


async def test_single_and_multi() -> None:
    print("\n[4] 单人零额外调用 / 多人自主选人")
    # 单人
    pipeline = PipelineStub()
    store = StoreStub([make_user("1", "甲")], make_char())
    hb = HeartbeatEngine(store=store, cfg_getter=cfg_getter,
                         pipeline=pipeline, hub=HubStub())
    r = await hb._pulse(make_char(), manual=True)
    check(r.get("decision") == "proactive", "单人直接进入生成")
    check(not pipeline.select_calls, "单人跳过选人阶段（0 额外调用）")
    check(len(pipeline.run_calls) == 1
          and pipeline.run_calls[0]["user"]["id"] == "1", "直接发给唯一候选人")

    # 多人：模型选 B
    pipeline = PipelineStub()
    pipeline.select_result = {"user_id": "2", "thought": "想找乙", "raw": '<pick user_id="2"/>',
                              "skipped": False}
    users = [make_user("1", "甲", last_hours=10),
             make_user("2", "乙", last_hours=8),
             make_user("3", "丙", last_hours=6)]
    store = StoreStub(users, make_char())
    hb = HeartbeatEngine(store=store, cfg_getter=cfg_getter,
                         pipeline=pipeline, hub=HubStub())
    pipeline.memory = MemoryStub(
        metas=[{"user_id": "2", "relation_summary": "同事"}],
        promises={"2": [{"due_date": timeutil.logical_date(), "content": "交作业"}]},
    )
    r = await hb._pulse(make_char(), manual=True)
    check(len(pipeline.select_calls) == 1, "多人只调用一次选人")
    check(pipeline.run_calls and pipeline.run_calls[0]["user"]["id"] == "2",
          "最终只给模型选中的 B 生成")
    check(r.get("eligible_count") == 3 and r.get("picked_user_id") == "2",
          "返回 selected/eligible 信息")
    summaries = pipeline.select_calls[0]
    allowed = {"user_id", "nickname", "relation", "last_chat", "last_proactive", "due_today"}
    check(all(set(s) <= allowed for s in summaries), "候选人摘要只含白名单字段")
    check(summaries[0]["user_id"] == "1", "摘要按 last_proactive/最后互动排序")
    check(summaries[1]["relation"] == "同事", "关系摘要来自 users_meta")
    check(summaries[1]["due_today"] == "交作业", "今日待办摘要")

    # 多人：模型 skip
    pipeline = PipelineStub()
    pipeline.select_result = {"user_id": None, "thought": "谁都不想找", "raw": "<skip/>",
                              "skipped": True}
    store = StoreStub([make_user("1", "甲", last_hours=10),
                       make_user("2", "乙", last_hours=8)], make_char())
    hb = HeartbeatEngine(store=store, cfg_getter=cfg_getter,
                         pipeline=pipeline, hub=HubStub())
    r = await hb._pulse(make_char(), manual=True)
    check(r.get("decision") == "skip" and r.get("reason") == "model_skip_pick",
          "模型 skip → 本轮安静结束")
    check(not pipeline.run_calls, "模型 skip 后不加载任何私密上下文")
    check(store.heartbeats and store.heartbeats[-1].get("pick_thought") == "谁都不想找",
          "心跳记录保存 pick_thought")
    check(store.heartbeats[-1].get("eligible_count") == 2,
          "心跳记录保存 eligible_count")


class PickLLM:
    def __init__(self, reply: str):
        self.reply = reply
        self.system = ""
        self.prompt = ""

    async def complete(self, system, prompt, **_):
        self.system = system
        self.prompt = prompt
        return self.reply


async def test_pick_prompt_privacy() -> None:
    print("\n[5] 选人 Prompt 只含公开摘要")
    llm = PickLLM('<pick user_id="B"/>')
    pipeline = Pipeline(
        store=StoreStub([], make_char()), cfg_getter=cfg_getter,
        hub=HubStub(), llm=llm, llm_for=lambda cid: llm,
        context=None, tts=None, sender=None,
    )
    summaries = [
        {"user_id": "A", "nickname": "甲", "relation": "同事",
         "last_chat": "10 小时前", "last_proactive": "还没主动找过", "due_today": ""},
        {"user_id": "B", "nickname": "乙", "relation": "",
         "last_chat": "8 小时前", "last_proactive": "2 天前", "due_today": "交作业"},
    ]
    out = await pipeline.select_heartbeat_target(make_char(), summaries)
    check(out.get("user_id") == "B", "解析 <pick user_id> 成功")
    merged = (llm.system or "") + "\n" + (llm.prompt or "")
    forbidden = ["私聊", "L1", "刻板印象", "昨天他说", "聊天记录"]
    check(all(word not in merged for word in forbidden),
          "Prompt 不含私聊/L1/刻板印象等隐私字样")
    check("昵称：甲" in merged and "今日待办：交作业" in merged,
          "Prompt 只使用公开字段")

    llm.reply = "<skip/>"
    out = await pipeline.select_heartbeat_target(make_char(), summaries)
    check(out.get("user_id") is None and out.get("skipped") is True,
          "解析 <skip/> 成功")

    llm.reply = "今天不想动"
    out = await pipeline.select_heartbeat_target(make_char(), summaries)
    check(out.get("user_id") is None, "无合法标签按沉默处理")


async def test_concurrent_users_update(tmp: Path) -> None:
    print("\n[6] users.json 并发更新不丢字段")
    store = Store(tmp / "conc")
    await store.save_users({"users": [make_user("1", "甲"), make_user("2", "乙")]})
    hb = HeartbeatEngine(store=store, cfg_getter=cfg_getter,
                         pipeline=PipelineStub(), hub=HubStub())
    pipeline = Pipeline(
        store=store, cfg_getter=cfg_getter, hub=HubStub(), llm=None,
        llm_for=lambda cid: None, context=None, tts=None, sender=None,
    )
    user_a = (await store.users())["users"][0]
    user_b = (await store.users())["users"][1]
    await asyncio.gather(
        *[hb._mark_proactive(user_a) for _ in range(10)],
        *[pipeline._update_user(user_b, nickname=f"乙{i}") for i in range(10)],
        *[store.update_users(lambda users, i=i: users["users"][0].__setitem__(f"x{i}", i))
          for i in range(10)],
    )
    users = (await store.users())["users"]
    a = next(u for u in users if u["id"] == "1")
    b = next(u for u in users if u["id"] == "2")
    check(bool(a.get("last_proactive_at")), "并发后 A 的 last_proactive_at 保留")
    check(all(f"x{i}" in a for i in range(10)), "并发后 A 的扩展字段全部保留")
    check(b.get("nickname", "").startswith("乙"), "并发后 B 的昵称是最后一次写入")
    check(len(users) == 2, "并发后用户数正确")


def run_script(rel: str) -> None:
    path = ROOT / "tools" / rel
    out = subprocess.run([sys.executable, str(path)], capture_output=True,
                         text=True, encoding="utf-8", errors="replace",
                         cwd=str(ROOT), timeout=300)
    tail = (out.stdout or "").strip().splitlines()[-3:]
    print("  " + " | ".join(tail))
    if out.returncode != 0:
        print((out.stdout or "")[-1200:])
        print((out.stderr or "")[-1200:])
    check(out.returncode == 0 and "ALL OK" in (out.stdout or ""), f"{rel} 继续通过")


def test_regressions() -> None:
    print("\n[7] 回归")
    run_script("_test_multiuser_isolation.py")
    run_script("_test_multibot.py")


async def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ac_hb_"))
    try:
        await test_gate_no_daily_limit()
        await test_gate_protections()
        await test_fixed_interval()
        await test_single_and_multi()
        await test_pick_prompt_privacy()
        await test_concurrent_users_update(tmp)
        test_regressions()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n" + "=" * 60)
    if FAILS:
        print(f"FAILED: {len(FAILS)} 项")
        for item in FAILS:
            print(" -", item)
        return 1
    print("ALL OK：无上限 / 防骚扰 / 固定周期 / 单人零调用 / 多人选人 / 隐私摘要 / 并发 / 回归 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
