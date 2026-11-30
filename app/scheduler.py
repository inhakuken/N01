"""极简调度器：替代 APScheduler（避免额外依赖）。

- interval：心跳/巡检
- daily：04:00 结算（支持错过补跑）
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from . import timeutil

log = logging.getLogger("scheduler")


class Scheduler:
    def __init__(self) -> None:
        self._tasks: list[asyncio.Task] = []
        self._stop = asyncio.Event()

    def every(self, seconds: float, func, name: str, run_immediately: bool = False) -> None:
        self._tasks.append(asyncio.create_task(self._interval(seconds, func, name, run_immediately), name=name))

    def daily(self, hour: int, minute: int, func, name: str, catch_up: bool = True) -> None:
        self._tasks.append(asyncio.create_task(self._daily(hour, minute, func, name, catch_up), name=name))

    async def _interval(self, seconds: float, func, name: str, run_immediately: bool) -> None:
        if run_immediately:
            await self._safe(func, name)
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=seconds)
                return
            except asyncio.TimeoutError:
                pass
            await self._safe(func, name)

    async def _daily(self, hour: int, minute: int, func, name: str, catch_up: bool) -> None:
        last_run: datetime | None = None
        while not self._stop.is_set():
            now = timeutil.now()
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            delay = max(1.0, (target - now).total_seconds())
            if catch_up and last_run is None and now.hour >= hour:
                # 启动时已过点且今天没跑过：立刻补
                delay = 1.0
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=min(delay, 3600))
                return
            except asyncio.TimeoutError:
                pass
            if self._stop.is_set():
                return
            now = timeutil.now()
            if now.hour == hour and now.minute >= minute and last_run != now.date():
                await self._safe(func, name)
                last_run = now.date()

    @staticmethod
    async def _safe(func, name: str) -> None:
        try:
            result = func()
            if asyncio.iscoroutine(result):
                await result
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("定时任务失败: %s", name)

    async def stop(self) -> None:
        self._stop.set()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
