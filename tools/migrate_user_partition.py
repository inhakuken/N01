# -*- coding: utf-8 -*-
"""把 memory/data/<cid>.db 里"角色级"的存量记忆回填到 user_id 分区。

用法：
    python tools/migrate_user_partition.py                # 真正执行（先备份）
    python tools/migrate_user_partition.py --dry-run      # 只预演，不写任何东西
    python tools/migrate_user_partition.py --character 1  # 只迁移某个角色

规则：
- 先备份 memory/data/*.db（含 WAL 内容）到 memory/data/backup_<timestamp>/。
- 某角色只有 1 个联系人：该库所有存量行 user_id 统一回填为这个联系人。
- 某角色有多个联系人：dialogs 按 user_name 匹配昵称回填；vectros 跟随 dialogs；
  attachments 若当天只有一个人说话就归他，否则留公共层；无法匹配的留在 '' 并报告。
- l1_profile / daily_summaries 在只有 1 个联系人时同样回填；多联系人时留在公共层，
  等新代码按人重新精炼。
- 用 PRAGMA user_version 标记已迁移；重复执行会跳过（除非 --force）。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from memory import Memory  # noqa: E402

BACKUP_PREFIX = "backup_"
MIGRATION_VERSION = 1


def log(msg: str) -> None:
    print(msg, flush=True)


def backup_db(db: Path, target_dir: Path) -> Path:
    """用 sqlite 的 backup API 备份（会把 WAL 里的内容一起带上）。"""
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / db.name
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    try:
        with dst:
            src.backup(dst)
    finally:
        src.close()
        dst.close()
    return target


def load_users(path: Path) -> dict[str, list[dict]]:
    """character_id -> 联系人列表（按 id 升序）。"""
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    grouped: dict[str, list[dict]] = defaultdict(list)
    for user in data.get("users") or []:
        cid = str(user.get("character_id") or user.get("active_character_id") or "")
        if cid:
            grouped[cid].append(user)
    for users in grouped.values():
        users.sort(key=lambda u: int(u.get("id") or 0))
    return dict(grouped)


def table_counts(db: Path) -> dict[str, int]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        out = {}
        for table in ("dialogs", "attachments", "vectors", "l2_memories",
                      "promises", "l1_profile", "daily_summaries"):
            try:
                out[table] = int(con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            except sqlite3.DatabaseError:
                out[table] = 0
        return out
    finally:
        con.close()


def plan_for(db: Path, users: list[dict]) -> dict:
    """不写库，只算"这个库准备怎么分"。"""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        version = int(con.execute("PRAGMA user_version").fetchone()[0])
        has_user_col = "user_id" in {r[1] for r in con.execute("PRAGMA table_info(dialogs)")}
        names = Counter()
        if has_user_col:
            rows = con.execute(
                "SELECT user_name, COUNT(*) c FROM dialogs WHERE user_id=''"
                " GROUP BY user_name ORDER BY c DESC").fetchall()
            names = Counter({(r["user_name"] or ""): int(r["c"]) for r in rows})
        return {
            "version": version,
            "has_user_col": has_user_col,
            "single_user": len(users) == 1,
            "names": names,
        }
    finally:
        con.close()


def _connect(db: Path) -> sqlite3.Connection:
    """统一连接参数：Windows 的 TEMP 短路径会让 SQLite 建临时文件失败。"""
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA temp_store=MEMORY")
    con.execute("PRAGMA busy_timeout=10000")
    return con


def fill_single(db: Path, uid: str) -> dict[str, int]:
    """单联系人：所有还没归属的行都归他。"""
    con = _connect(db)
    changed: dict[str, int] = {}
    try:
        with con:
            for table in ("dialogs", "attachments", "vectors",
                          "l2_memories", "promises", "l1_profile", "daily_summaries"):
                cur = con.execute(
                    f"UPDATE {table} SET user_id=? WHERE user_id=''", (uid,))
                changed[table] = cur.rowcount
    finally:
        con.close()
    return changed


def fill_multi(db: Path, users: list[dict]) -> dict:
    """多联系人：能确定归属的回填，确定不了的留在公共层并报告。"""
    nick_to_uid: dict[str, str] = {}
    duplicated: list[str] = []
    for user in users:
        nick = (user.get("nickname") or "").strip()
        uid = str(user.get("id"))
        if not nick:
            continue
        if nick in nick_to_uid and nick_to_uid[nick] != uid:
            duplicated.append(nick)
            continue
        nick_to_uid[nick] = uid

    con = _connect(db)
    report: dict = {"dialogs": 0, "vectors": 0, "attachments": 0,
                    "att_single_day": 0, "unmatched": 0}
    try:
        with con:
            # 1) dialogs 按昵称
            for nick, uid in nick_to_uid.items():
                cur = con.execute(
                    "UPDATE dialogs SET user_id=? WHERE user_id='' AND user_name=?",
                    (uid, nick))
                report["dialogs"] += cur.rowcount
            report["unmatched"] = int(con.execute(
                "SELECT COUNT(*) FROM dialogs WHERE user_id=''").fetchone()[0])

            # 2) 文本向量跟随对应 dialog
            cur = con.execute(
                "UPDATE vectors SET user_id=("
                "  SELECT d.user_id FROM dialogs d WHERE CAST(d.id AS TEXT)=vectors.owner_id"
                ") WHERE kind='text' AND user_id='' AND owner_id IN ("
                "  SELECT CAST(id AS TEXT) FROM dialogs WHERE user_id<>'')")
            report["vectors"] += cur.rowcount

            # 3) 附件：当天只有一个人说话 → 归他；否则留公共层
            days = con.execute(
                "SELECT day, user_id, COUNT(*) c FROM dialogs"
                " WHERE user_id<>'' GROUP BY day, user_id").fetchall()
            by_day: dict[str, set[str]] = defaultdict(set)
            for row in days:
                by_day[str(row["day"])].add(str(row["user_id"]))
            for day, owners in by_day.items():
                if len(owners) != 1:
                    continue
                uid = next(iter(owners))
                cur = con.execute(
                    "UPDATE attachments SET user_id=? WHERE user_id='' AND day=?",
                    (uid, day))
                report["att_single_day"] += cur.rowcount
            cur = con.execute(
                "UPDATE vectors SET user_id=("
                "  SELECT a.user_id FROM attachments a WHERE a.msg_id=vectors.owner_id"
                ") WHERE kind IN ('image','voice','video') AND user_id='' AND owner_id IN ("
                "  SELECT msg_id FROM attachments WHERE user_id<>'')")
            report["vectors"] += cur.rowcount
            report["attachments"] = int(con.execute(
                "SELECT COUNT(*) FROM attachments WHERE user_id=''").fetchone()[0])
    finally:
        con.close()
    report["duplicated_nicks"] = duplicated
    return report


def upsert_users_meta(db: Path, users: list[dict], all_user_ids: set[str]) -> int:
    con = _connect(db)
    written = 0
    try:
        with con:
            nick_by_id = {str(u.get("id")): (u.get("nickname") or "") for u in users}
            for uid in sorted(all_user_ids):
                row = con.execute(
                    "SELECT MIN(day) a, MAX(day) b FROM dialogs WHERE user_id=?",
                    (uid,)).fetchone()
                first, last = (row["a"] or ""), (row["b"] or "")
                nick = nick_by_id.get(uid) or ""
                if not nick:
                    r = con.execute(
                        "SELECT user_name FROM dialogs WHERE user_id=? AND user_name<>''"
                        " ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
                    nick = r["user_name"] if r else ""
                con.execute(
                    "INSERT INTO users_meta(user_id,nickname,relation_summary,"
                    "first_seen_day,last_seen_day,updated_at) VALUES(?,?,'',?,?,?)"
                    " ON CONFLICT(user_id) DO UPDATE SET"
                    " nickname=excluded.nickname,"
                    " first_seen_day=CASE WHEN excluded.first_seen_day<>'' THEN excluded.first_seen_day"
                    "   ELSE users_meta.first_seen_day END,"
                    " last_seen_day=CASE WHEN excluded.last_seen_day<>'' THEN excluded.last_seen_day"
                    "   ELSE users_meta.last_seen_day END,"
                    " updated_at=excluded.updated_at",
                    (uid, nick, first, last, time.time()))
                written += 1
    finally:
        con.close()
    return written


def migrate_one(db: Path, chars_users: list[dict], dry_run: bool,
                backup_dir: Path | None, force: bool) -> dict:
    plan = plan_for(db, chars_users)
    result = {"db": db.name, "users": len(chars_users), **plan}

    if plan["version"] >= MIGRATION_VERSION and not force:
        result["action"] = "skip (already migrated)"
        return result
    if not chars_users:
        result["action"] = "skip (no contacts)"
        return result

    if dry_run:
        result["action"] = (
            "would backfill -> user " + str(chars_users[0]["id"])
            if plan["single_user"] else
            "would backfill by nickname -> " +
            ", ".join(f"{u.get('nickname')}={u.get('id')}" for u in chars_users)
        )
        result["names"] = dict(plan["names"])
        return result

    if backup_dir is not None:
        result["backup"] = str(backup_db(db, backup_dir))

    before = table_counts(db)

    # 先让 Memory 建/升级 schema（幂等），再回填数据
    mem = Memory(db_path=db, character=db.stem)
    mem.checkpoint()
    mem.close()

    if plan["single_user"]:
        uid = str(chars_users[0]["id"])
        result["action"] = f"backfill all -> user {uid}"
        result["updated"] = fill_single(db, uid)
    else:
        result["action"] = "backfill by nickname"
        result["updated"] = fill_multi(db, chars_users)

    # users_meta：联系人与库里实际出现的 user_id 都写进去
    con = sqlite3.connect(db)
    try:
        found = {str(r[0]) for r in con.execute(
            "SELECT DISTINCT user_id FROM dialogs WHERE user_id<>''")}
    finally:
        con.close()
    known = {str(u.get("id")) for u in chars_users}
    result["users_meta"] = upsert_users_meta(db, chars_users, found | known)

    after = table_counts(db)
    result["counts_before"] = before
    result["counts_after"] = after
    result["counts_ok"] = before == after
    if result["counts_ok"]:
        con = sqlite3.connect(db)
        try:
            with con:
                con.execute(f"PRAGMA user_version={MIGRATION_VERSION}")
        finally:
            con.close()
    else:
        log(f"  [!] {db.name} 行数校验失败，不写 user_version，可重跑修复")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="把存量记忆回填到 user_id 分区")
    parser.add_argument("--data", default=str(ROOT / "data"), help="运行时数据目录")
    parser.add_argument("--memory", default=str(ROOT / "memory" / "data"), help="记忆库目录")
    parser.add_argument("--character", default="", help="只迁移指定角色 id")
    parser.add_argument("--dry-run", action="store_true", help="只预演，不写库")
    parser.add_argument("--force", action="store_true", help="已迁移过也重跑")
    args = parser.parse_args()

    data_dir = Path(args.data).resolve()
    mem_dir = Path(args.memory).resolve()
    users_by_char = load_users(data_dir / "users.json")

    dbs = sorted(mem_dir.glob("*.db"))
    if args.character:
        dbs = [p for p in dbs if p.stem == str(args.character)]
    if not dbs:
        log("没有找到需要迁移的记忆库。")
        return 1

    backup_dir = None
    if not args.dry_run:
        pending = [
            db for db in dbs
            if args.force or plan_for(db, users_by_char.get(db.stem, []))["version"] < MIGRATION_VERSION
        ]
        if pending:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup_dir = mem_dir / f"{BACKUP_PREFIX}{stamp}"
            log(f"备份目录：{backup_dir}")
        else:
            log("所有角色库都已迁移过（user_version>=1），无需备份。")

    log(f"模式：{'DRY-RUN（不写库）' if args.dry_run else '执行'}")
    log(f"记忆库：{len(dbs)} 个；users.json 里有角色的联系人：{len(users_by_char)} 组\n")

    results = []
    for db in dbs:
        cid = db.stem
        chars_users = users_by_char.get(cid, [])
        log(f"=== char_{cid} ===")
        log(f"  联系人：{[(u.get('id'), u.get('nickname')) for u in chars_users] or '（无）'}")
        try:
            result = migrate_one(db, chars_users, args.dry_run, backup_dir, args.force)
        except Exception as exc:  # noqa: BLE001 - 单个库失败不影响其它库
            log(f"  [×] 失败：{type(exc).__name__}: {exc}")
            results.append({"db": db.name, "error": str(exc)})
            continue
        results.append(result)
        log(f"  动作：{result.get('action')}")
        if result.get("names"):
            log(f"  存量昵称分布：{result['names']}")
        if result.get("updated"):
            log(f"  回填：{result['updated']}")
        if result.get("users_meta") is not None:
            log(f"  users_meta：{result['users_meta']} 条")
        if result.get("backup"):
            log(f"  备份：{result['backup']}")
        if "counts_ok" in result:
            log(f"  行数校验：{'OK' if result['counts_ok'] else '不一致！'}"
                f" before={result['counts_before']} after={result['counts_after']}")
        if result.get("duplicated_nicks"):
            log(f"  [!] 昵称重复，未自动归属：{result['duplicated_nicks']}")
        log("")

    bad = [r for r in results if r.get("error") or r.get("counts_ok") is False]
    log(f"完成：{len(results)} 个库，异常 {len(bad)} 个。")
    if backup_dir and any("backup" in r for r in results):
        log(f"如需回滚：把 {backup_dir} 下的 .db 覆盖回 {mem_dir}")
    return 0 if not bad else 2


if __name__ == "__main__":
    raise SystemExit(main())
