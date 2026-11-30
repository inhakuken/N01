"""临时自检：一角色一 bot 的配置/用户/绑定/发送器路由。跑完可删。"""
from __future__ import annotations

import asyncio
import logging
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.main import AppCtx  # noqa: E402


def char(cid: str, name: str) -> dict:
    return {
        "id": cid, "name": name, "avatar_url": "", "bank_id": f"char_{cid}",
        "tts_enabled": False, "tts_voice": "XiaoKong", "tts_speed": 1.0,
        "heartbeat_enabled": False, "heartbeat_interval_minutes": 30,
        "heartbeat_active_start": "07:00", "heartbeat_active_end": "23:30",
        "max_daily_proactive_per_user": 2, "daily_token_budget": 200000,
        "created_at": "2026-11-29T00:00:00+08:00",
    }


def user(uid: str, nick: str, cid: str, openid: str, code: str | None = None) -> dict:
    return {
        "id": uid, "qq_openid": openid, "nickname": nick,
        "character_id": cid, "active_character_id": cid,
        "is_bound": bool(openid), "is_rejected": False,
        "bind_code": {
            "code": code, "expires_at": "2099-01-01T00:00:00+08:00" if code else None,
            "fail_count": 0, "locked_until": None,
        },
        "proactive_blocked": False, "proactive_blocked_reason": None,
        "last_interaction_at": None, "created_at": "2026-11-29T00:00:00+08:00",
    }


async def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ac_multibot_"))
    ctx = AppCtx(tmp)
    ok = True
    try:
        await ctx.store.save_character(char("1", "角色A"))
        await ctx.store.save_character(char("2", "角色B"))
        await ctx.store.save_users({"users": [
            user("1", "甲", "1", "OPENID_A"),
            user("2", "乙", "2", "OPENID_B"),
            user("3", "丙", "2", "", "123456"),
        ]})

        # 1. 联系人按 (角色, openid) 区分
        u_b = await ctx.pipeline._find_user("OPENID_B", "2")
        assert u_b and u_b["id"] == "2", "角色 2 的联系人没找到"
        assert await ctx.pipeline._find_user("OPENID_B", "1") is None, "跨角色不该匹配到"
        both = await ctx.pipeline._find_user("OPENID_A", "1")
        assert both and both["id"] == "1"

        # 2. bot 身份优先决定角色
        c2 = await ctx.pipeline._character_for(u_b, "2")
        assert c2 and c2["name"] == "角色B"
        c1 = await ctx.pipeline._character_for(u_b, "1")
        assert c1 and c1["name"] == "角色A", "bot 身份没有覆盖联系人的角色"

        # 3. 绑定码跨角色不生效，本角色生效
        wrong = await ctx.pipeline.handle_bind("OPENID_C", "123456", "1")
        assert "另一个角色" in wrong, f"跨角色绑定没拦住: {wrong}"
        right = await ctx.pipeline.handle_bind("OPENID_C", "123456", "2")
        assert "绑定成功" in right, f"本角色绑定失败: {right}"
        users = await ctx.store.users()
        u_c = next(u for u in users["users"] if u["id"] == "3")
        assert u_c["character_id"] == "2" and u_c["qq_openid"] == "OPENID_C"
        assert u_c["active_character_id"] == "2"

        # 4. 每角色一个发送器
        ctx.pipeline.senders = {"1": object(), "2": object()}
        assert ctx.pipeline.sender_for("2") is ctx.pipeline.senders["2"]
        assert ctx.pipeline.sender_for("9") is ctx.sender

        # 5. 配置脱敏 + 每角色 bot 视图
        cfg = ctx.config.load()
        cfg["qq"]["bots"]["2"] = {"enabled": True, "app_id": "1234567890",
                                  "app_secret": "test_secret_do_not_use", "sandbox": False}
        ctx.config.save(cfg)
        view = ctx.config.public_view()
        secret = view["qq"]["bots"]["2"]["app_secret"]
        assert secret == "*" * 8 + "_use", f"bot secret 脱敏不对: {secret}"

        # 6. 旧全局 bot 迁移到第一个角色
        cfg2 = ctx.config.load()
        cfg2["qq"]["bots"] = {}
        cfg2["qq"]["app_id"] = "1234567890"
        cfg2["qq"]["app_secret"] = "oldsecret"
        ctx.config.save(cfg2)
        await ctx._migrate_bot_config()
        assert ctx.config.load()["qq"]["bots"]["1"]["app_id"] == "1234567890", "迁移失败"

        print("ALL OK")
    except AssertionError as exc:
        ok = False
        print("FAIL:", exc)
    finally:
        await ctx.shutdown()
        # AppCtx 的日志文件句柄还在，不关掉 Windows 上 rmtree 会静默失败，留下 ac_multibot_* 残留
        for handler in list(logging.getLogger().handlers):
            filename = getattr(handler, "baseFilename", "")
            if filename and str(tmp) in filename:
                logging.getLogger().removeHandler(handler)
                try:
                    handler.close()
                except Exception:
                    pass
        shutil.rmtree(tmp, ignore_errors=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
