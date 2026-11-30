"""JSON 存储引擎。

- 路径级 asyncio.Lock + `.tmp` + os.replace 原子写
- 逻辑日（04:00）与 YYYY/MM 分层
- 单进程假设：不支持多 worker
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

from . import timeutil

class Store:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.store_dir = self.data_dir / "store"
        self.chars_dir = self.data_dir / "characters"
        self._locks: dict[str, asyncio.Lock] = {}
        # users.json 的读-改-写必须串行，否则心跳标记 / 控制台编辑会互相覆盖
        self._users_lock = asyncio.Lock()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.store_dir.mkdir(parents=True, exist_ok=True)
        self.chars_dir.mkdir(parents=True, exist_ok=True)

    # ---------------- 基础 IO ----------------
    def _lock(self, path: Path) -> asyncio.Lock:
        key = str(path).lower()
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    @staticmethod
    def _atomic_write(path: Path, payload: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    @staticmethod
    def _read(path: Path, default: Any) -> Any:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            return default
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            # 损坏文件不静默丢弃：重命名保留现场
            try:
                os.replace(path, path.with_suffix(path.suffix + f".corrupt-{uuid.uuid4().hex[:6]}"))
            except OSError:
                pass
            raise RuntimeError(f"JSON 损坏: {path}: {exc}") from exc

    async def load(self, path: Path, default: Any = None) -> Any:
        async with self._lock(path):
            return await asyncio.to_thread(self._read, path, default)

    async def save(self, path: Path, data: Any) -> None:
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        async with self._lock(path):
            await asyncio.to_thread(self._atomic_write, path, payload)

    # ---------------- 路径 ----------------
    def char_dir(self, cid: str) -> Path:
        return self.store_dir / f"char_{cid}"

    def _dated(self, cid: str, kind: str, logical: str) -> Path:
        year, month = logical.split("-")[0], logical.split("-")[1]
        return self.char_dir(cid) / kind / year / month / f"{logical}.json"

    def debug_path(self, cid: str, msg_id: str) -> Path:
        return self.char_dir(cid) / "debug" / f"{msg_id}.json"

    def chats_path(self, cid: str, logical: str) -> Path:
        return self._dated(cid, "chats", logical)

    def heartbeats_path(self, cid: str, logical: str) -> Path:
        return self._dated(cid, "heartbeats", logical)

    
    def media_dir(self, cid: str, logical: str) -> Path:
        year, month = logical.split("-")[0], logical.split("-")[1]
        return self.char_dir(cid) / "media" / year / month

    def char_config_path(self, cid: str) -> Path:
        return self.chars_dir / f"char_{cid}.json"

    def users_path(self) -> Path:
        return self.data_dir / "users.json"

    def outbox_path(self) -> Path:
        return self.data_dir / "outbox.json"

    def dedup_path(self) -> Path:
        return self.data_dir / "qq_dedup.json"

    # ---------------- 领域读写 ----------------
    @staticmethod
    def _char_sort_key(path: Path) -> tuple[int, str]:
        try:
            return int(path.stem.split("_", 1)[1]), path.name
        except (IndexError, ValueError):
            return 10**9, path.name

    async def characters(self) -> list[dict]:
        out: list[dict] = []
        paths = sorted(self.chars_dir.glob("char_*.json"), key=self._char_sort_key)
        for p in paths:
            data = await self.load(p, None)
            if data:
                out.append(data)
        return out

    def next_character_path(self) -> Path:
        return self.data_dir / ".next_character_id"

    async def next_character_id(self) -> str:
        """持久化单调递增的角色 ID，删角色后也不复用。"""
        chars = await self.characters()
        highest = max([int(c["id"]) for c in chars if str(c.get("id", "")).isdigit()] or [0])

        async with self._lock(self.next_character_path()):
            current = 0
            try:
                current = int(self.next_character_path().read_text("utf-8").strip() or 0)
            except (OSError, ValueError):
                current = 0
            nxt = max(current, highest) + 1
            await asyncio.to_thread(
                self._atomic_write, self.next_character_path(), str(nxt))
        return str(nxt)

    async def character(self, cid: str) -> dict | None:
        return await self.load(self.char_config_path(cid), None)

    async def save_character(self, ch: dict) -> None:
        await self.save(self.char_config_path(str(ch["id"])), ch)

    async def delete_character(self, cid: str) -> None:
        path = self.char_config_path(cid)
        if path.exists():
            path.unlink()
        target = self.char_dir(cid)
        if target.exists():
            await asyncio.to_thread(shutil.rmtree, target, True)

    async def users(self) -> dict:
        data = await self.load(self.users_path(), {"users": []})
        if isinstance(data, list):  # 兼容早期格式
            data = {"users": data}
        data.setdefault("users", [])
        return data

    async def save_users(self, data: dict) -> None:
        await self.save(self.users_path(), data)

    async def update_users(self, mutator):
        """在进程级锁内完成 users.json 的读-改-写。

        mutator(users: dict) 是同步函数，可以直接修改传入的 dict，并返回任意结果；
        返回值会原样返回给调用方。mutator 抛异常时不会落盘。
        """
        async with self._users_lock:
            data = await self.users()
            result = mutator(data)
            await self.save_users(data)
            return result

    async def day(self, cid: str, logical: str) -> dict:
        data = await self.load(
            self.chats_path(cid, logical),
            {"logical_date": logical, "character_id": cid, "schema_version": 3, "messages": []},
        )
        data.setdefault("messages", [])
        data["schema_version"] = 3
        return data

    async def messages(self, cid: str, logical: str,
                       user_id: str | None = None) -> list[dict]:
        """当天消息。user_id=None 返回全部（控制台/旧调用）；传值则只返回该用户的。"""
        messages = (await self.day(cid, logical))["messages"]
        if user_id is None:
            return messages
        wanted = str(user_id)
        return [m for m in messages if str(m.get("user_id") or "") == wanted]

    async def append_message(self, cid: str, logical: str, msg: dict) -> dict:
        day = await self.day(cid, logical)
        day["messages"].append(msg)
        await self.save(self.chats_path(cid, logical), day)
        return msg

    async def remove_message(self, cid: str, logical: str, msg_id: str) -> None:
        day = await self.day(cid, logical)
        day["messages"] = [m for m in day.get("messages", []) if m.get("id") != msg_id]
        await self.save(self.chats_path(cid, logical), day)

    async def patch_message(self, cid: str, logical: str, msg_id: str, **fields: Any) -> dict | None:
        day = await self.day(cid, logical)
        for msg in day["messages"]:
            if msg.get("id") == msg_id:
                msg.update(fields)
                await self.save(self.chats_path(cid, logical), day)
                return msg
        return None

    async def list_dates(self, cid: str) -> list[str]:
        root = self.char_dir(cid) / "chats"
        if not root.exists():
            return []
        return sorted({p.stem for p in root.rglob("*.json")}, reverse=True)

    async def outbox(self) -> dict:
        return await self.load(self.outbox_path(), {})

    async def save_outbox(self, data: dict) -> None:
        await self.save(self.outbox_path(), data)

    async def append_heartbeat(self, cid: str, logical: str, pulse: dict) -> None:
        path = self.heartbeats_path(cid, logical)
        data = await self.load(path, {"logical_date": logical, "character_id": cid, "pulses": []})
        data.setdefault("pulses", []).append(pulse)
        await self.save(path, data)

    async def cleanup_media(self, cid: str, keep_days: int) -> int:
        """删除 keep_days 之前的媒体月份目录，返回删除文件数。"""
        root = self.char_dir(cid) / "media"
        if not root.exists():
            return 0
        cutoff = timeutil.now().date()
        removed = 0
        for month_dir in sorted(root.glob("*/*")):
            try:
                year, month = int(month_dir.parent.name), int(month_dir.name)
            except ValueError:
                continue
            # 保留最近 keep_days 覆盖到的月份
            from datetime import date as _date

            month_end = _date(year, month, 28)
            if (cutoff - month_end).days <= keep_days:
                continue
            removed += sum(1 for _ in month_dir.glob("*"))
            shutil.rmtree(month_dir, ignore_errors=True)
        return removed
