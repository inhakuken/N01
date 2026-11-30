"""每日 04:00 结算：把前一天的对话打分写入记忆，并离线精炼成 L1/L2。"""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any, Awaitable, Callable

from . import timeutil

log = logging.getLogger("settler")

BACKOFF_MINUTES = (5, 15, 60)


class Settler:
    def __init__(self, store, lock_for: Callable[[str], Awaitable[Any]] | None = None,
                 memory=None):
        self.store = store
        self.memory = memory
        self.lock_for = lock_for  # 兼容旧签名；结算用独立的锁，不再占用回合锁
        self._locks: dict[str, asyncio.Lock] = {}
        self.progress: dict = {"running": False, "step": "", "percent": 0, "message": "", "day": None}

    def lock(self, cid: str) -> asyncio.Lock:
        key = str(cid)
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    # ---------------- 入口 ----------------
    async def run(self, char: dict, day: str | None = None, *, force: bool = False) -> dict:
        cid = str(char["id"])
        day = day or (timeutil.parse_iso(timeutil.logical_date() + "T12:00:00+08:00") - timedelta(days=1)).strftime("%Y-%m-%d")
        key = f"char_{cid}|{day}"
        outbox = await self.store.outbox()
        record = outbox.get(key) or {"state": "pending", "attempts": 0, "steps_done": [], "backoff_stage": 0}
        if record.get("state") == "done" and not force:
            return {"skipped": True, "day": day, "reason": "already_done"}

        lock = self.lock(cid)
        async with lock:
            self.progress.update({"running": True, "day": day, "step": "准备", "percent": 2, "message": "", "started_at": timeutil.iso()})
            steps: dict[str, str] = {}
            record["state"] = "running"
            outbox[key] = record
            await self.store.save_outbox(outbox)

            self.progress.update({"step": "写记忆", "percent": 20, "message": "给昨天的对话打分并入库"})
            steps["step1_memory"] = "ok" if await self._step_memory(char, day) else "failed"
            if steps["step1_memory"] in ("ok", "skipped"):
                self.progress.update({"step": "精炼记忆", "percent": 50,
                                      "message": "整理 L1 画像 / 日记 / 承诺 / L2"})
                steps["step2_consolidate"] = await self._step_consolidate(char, day)
                self.progress.update({"step": "更新刻板印象", "percent": 70,
                                      "message": "按用户增量提炼主观直觉"})
                steps["step3_stereotype"] = await self._step_stereotype(char, day)
                self.progress.update({"step": "刷新长期记忆", "percent": 85, "message": "生成当天快照"})
                steps["step_memory_prompt"] = await self._step_memory_prompt(char, day)
            self.progress.update({"step": "完成", "percent": 100, "message": ""})

            ok = all(v in ("ok", "skipped") for v in steps.values())
            record.update(
                {
                    "state": "done" if ok else "pending",
                    "steps_done": [k for k, v in steps.items() if v in ("ok", "skipped")],
                    "last_steps": steps,
                    "updated_at": timeutil.iso(),
                }
            )
            self.progress.update({"running": False, "finished_at": timeutil.iso()})
            if not ok:
                stage = min(int(record.get("backoff_stage", 0)), len(BACKOFF_MINUTES) - 1)
                record["backoff_stage"] = min(stage + 1, len(BACKOFF_MINUTES) - 1)
                record["next_retry_at"] = timeutil.iso(timeutil.now() + timedelta(minutes=BACKOFF_MINUTES[stage]))
                record["attempts"] = int(record.get("attempts", 0)) + 1
            outbox[key] = record
            await self.store.save_outbox(outbox)
            if self.memory is not None:
                try:
                    self.memory.checkpoint(cid)
                except Exception:
                    log.warning("结算后 checkpoint 失败 cid=%s", cid, exc_info=True)
            return {"day": day, "steps": steps, "state": record["state"]}

    async def run_all(self, *, day: str | None = None, force: bool = False) -> list[dict]:
        results = []
        for char in await self.store.characters():
            try:
                results.append(await self.run(char, day, force=force))
            except Exception as exc:
                log.exception("结算失败 char=%s", char.get("id"))
                results.append({"character_id": char.get("id"), "error": str(exc)[:200]})
        return results

    async def ensure_today(self) -> None:
        """启动补跑：该结算却没结算的，补一次；失败只记日志，不挡启动。"""
        for char in await self.store.characters():
            try:
                await self.run(char)
            except Exception:
                log.exception("启动补结算失败 char=%s", char.get("id"))

    # ---------------- 步骤 ----------------
    async def _step_stereotype(self, char: dict, day: str) -> str:
        """按用户增量更新刻板印象；单用户失败只在 bridge 里记 warning，不拖垮结算。"""
        if self.memory is None or not hasattr(self.memory, "update_stereotypes_for_day"):
            return "skipped"
        try:
            result = await self.memory.update_stereotypes_for_day(char, day)
        except Exception:
            log.exception("刻板印象步骤失败 char=%s day=%s（不影响结算）", char.get("id"), day)
            return "skipped"
        if not result.get("enabled"):
            return "skipped"
        failed = [r for r in (result.get("results") or []) if r.get("reason") == "error"]
        if failed:
            log.warning("刻板印象部分用户失败 char=%s users=%s",
                        char.get("id"), [r.get("user_id") for r in failed])
        return "ok"

    async def _step_memory_prompt(self, char: dict, day: str | None = None) -> str:
        if self.memory is None:
            return "skipped"
        try:
            # 快照按用户分目录，必须逐个用户生成，不能只写公共层
            await self.memory.rebuild_snapshots(str(char["id"]), day)
            return "ok"
        except Exception:
            log.exception("长期记忆快照失败 char=%s", char.get("id"))
            return "skipped"

    async def _step_memory(self, char: dict, day: str) -> bool:
        if self.memory is None:
            return True
        try:
            n = await self.memory.settle_day(char, day, self.progress)
            log.info("记忆写入 %s 条 char=%s day=%s", n, char.get("id"), day)
            return True
        except Exception:
            log.exception("记忆写入失败 char=%s day=%s", char.get("id"), day)
            return False

    async def _step_consolidate(self, char: dict, day: str) -> str:
        """每日离线精炼。失败记为 failed，交给 outbox 的重试机制，而不是吞掉。"""
        if self.memory is None or not hasattr(self.memory, "consolidate"):
            return "skipped"
        try:
            result = await self.memory.consolidate(char, day)
        except Exception:
            log.exception("记忆精炼失败 char=%s day=%s", char.get("id"), day)
            return "failed"
        if result.get("skipped"):
            log.info("记忆精炼跳过 char=%s day=%s reason=%s",
                     char.get("id"), day, result.get("reason"))
            return "skipped"
        return "ok"

    
