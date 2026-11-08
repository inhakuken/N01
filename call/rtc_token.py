# -*- coding: utf-8 -*-
"""rtc_token.py — 给 LiveKit 房间签发一个 token。

    python -m call.rtc_token --room call-01 --identity caller --name 你
    python -m call.rtc_token --room call-01 --identity agent --days 3650

token 里已经写死了房间和身份，页面拿到就能直接连。
个人自用可以签长一点（30 天），省得每次重新生成。

密钥从 config.json 读：
    "livekit_url": "wss://rtc.example.com"
    "livekit_api_key": "APIxxxxxxxx"
    "livekit_api_secret": "xxxxxxxx"
也用环境变量 LIVEKIT_URL / LIVEKIT_API_KEY / LIVEKIT_API_SECRET。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import timedelta
from pathlib import Path

N01 = Path(__file__).resolve().parent.parent
CONFIG = N01 / "config.json"


def _cfg() -> dict:
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8-sig"))
    except Exception:                                    # noqa: BLE001
        return {}


def creds() -> tuple[str, str, str]:
    raw = _cfg()
    url = os.environ.get("LIVEKIT_URL") or str(raw.get("livekit_url") or "")
    key = os.environ.get("LIVEKIT_API_KEY") or str(raw.get("livekit_api_key") or "")
    sec = os.environ.get("LIVEKIT_API_SECRET") or str(raw.get("livekit_api_secret") or "")
    if not (url and key and sec):
        raise SystemExit(
            "缺少 LiveKit 配置。在 config.json 里填：\n"
            '  "livekit_url": "wss://rtc.你的域名",\n'
            '  "livekit_api_key": "API...",\n'
            '  "livekit_api_secret": "..."\n'
            "或设环境变量 LIVEKIT_URL / LIVEKIT_API_KEY / LIVEKIT_API_SECRET。")
    return url, key, sec


def make_token(room: str, identity: str, name: str = "",
               days: float = 30, can_publish: bool = True) -> str:
    from livekit import api

    _, key, sec = creds()
    grants = api.VideoGrants(
        room_join=True,
        room=room,
        can_publish=can_publish,
        can_subscribe=True,
    )
    tok = (api.AccessToken(key, sec)
           .with_identity(identity)
           .with_name(name or identity)
           .with_grants(grants)
           .with_ttl(timedelta(days=days)))
    return tok.to_jwt()


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:                                    # noqa: BLE001
        pass

    ap = argparse.ArgumentParser("call.rtc_token")
    ap.add_argument("--room", default="call")
    ap.add_argument("--identity", default="caller")
    ap.add_argument("--name", default="")
    ap.add_argument("--days", type=float, default=30)
    ap.add_argument("--listen-only", action="store_true",
                    help="只收不发（给旁观/调试用）")
    args = ap.parse_args(argv)

    url, _, _ = creds()
    token = make_token(args.room, args.identity, args.name, args.days,
                       can_publish=not args.listen_only)
    print(f"url   : {url}")
    print(f"room  : {args.room}")
    print(f"身份  : {args.identity}")
    print(f"有效期: {args.days:g} 天")
    print()
    print(token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
