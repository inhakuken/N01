"""把聊天记录灌进百炼「记忆库（长期记忆 LTM）」，让服务端自动抽取事实记忆。

接口：POST {MEMORY_BASE}/add
    {"user_id": "...", "memory_library_id": "...", "messages": [{"role":..., "content":...}]}

用法：
    python tools/upload_ltm.py --library 4632xxxx --user-id user_1 --dry-run
    python tools/upload_ltm.py --library 4632xxxx --user-id user_1 --chunk 60
    python tools/upload_ltm.py --library 4632xxxx --list     # 只看库里已有多少条

- 数据源：tools/export_history.py 产出的 data/exports/chat-history.jsonl
- 语音标签 <voice>…</voice>、[表情]、（图片）这类标记会先清掉，只送可抽取的对话正文
- 分批送（默认 60 条/批），每批同步返回抽到的事实
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

MEMORY_BASE = "https://{workspace}.cn-beijing.maas.aliyuncs.com/api/v2/apps/memory"
VOICE_TAG_RE = re.compile(r"</?voice>", re.IGNORECASE)
PLACEHOLDER_ONLY = {"[表情]", "（图片）", "（视频）", "（语音）", ""}


def load_api_key() -> str:
    try:
        from cryptography.fernet import Fernet

        data = ROOT / "data"
        key = (data / ".secret.key").read_bytes().strip()
        cfg = json.loads(Fernet(key).decrypt((data / "config.enc").read_bytes()))
        return (cfg.get("llm", {}).get("embedding_api_key") or "").strip()
    except Exception:
        return ""


def clean(text: str) -> str:
    text = VOICE_TAG_RE.sub("", text or "")
    text = text.replace("[表情]", "").strip()
    return text


def load_dialogs(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        text = clean(item.get("text") or "")
        if text in PLACEHOLDER_ONLY or len(text) < 2:
            continue
        role = "assistant" if item.get("role") == "assistant" else "user"
        rows.append({"role": role, "content": text, "day": item.get("day"), "ts": item.get("ts")})
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="聊天记录 → 百炼记忆库（自动抽取事实）")
    parser.add_argument("--library", required=True, help="记忆库 ID（memory_library_id）")
    parser.add_argument("--user-id", default="user_1", help="记忆实体（user_id），默认 user_1")
    parser.add_argument("--workspace", default="ws-z8jodx0ylahmuigk")
    parser.add_argument("--source", default=str(ROOT / "data" / "exports" / "chat-history.jsonl"))
    parser.add_argument("--chunk", type=int, default=45, help="每批对话条数，接口上限 50")
    parser.add_argument("--offset", type=int, default=0, help="跳过前 N 条（续传用）")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--list", action="store_true", help="只列出该库/该用户的记忆条数")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    try:
        import httpx
    except ImportError:
        raise SystemExit("需要 httpx（.venv 里已有）")

    api_key = (args.api_key or load_api_key()).strip()
    if not api_key:
        raise SystemExit("没有 API key")
    base = MEMORY_BASE.format(workspace=args.workspace)
    headers = {"Authorization": f"Bearer {api_key}"}

    if args.list:
        with httpx.Client(base_url=base, headers=headers, timeout=30, trust_env=False) as client:
            resp = client.get(
                "/memory_nodes",
                params={"user_id": args.user_id, "memory_library_id": args.library,
                        "page_size": 50, "page_num": 1},
            )
            payload = resp.json()
            nodes = payload.get("memory_nodes") or []
            print(f"HTTP {resp.status_code} total={payload.get('total')} 本页={len(nodes)}")
            for node in nodes:
                print("  -", node.get("content"))
        return

    dialogs = load_dialogs(Path(args.source))
    if args.offset:
        print(f"跳过前 {args.offset} 条（已灌过）")
        dialogs = dialogs[args.offset:]
    if not dialogs:
        raise SystemExit(f"{args.source} 里没有可用对话")
    by_day: dict[str, int] = {}
    for row in dialogs:
        by_day[row["day"]] = by_day.get(row["day"], 0) + 1
    print(f"可用对话 {len(dialogs)} 条，按天：{by_day}")
    chunks = [dialogs[i:i + args.chunk] for i in range(0, len(dialogs), args.chunk)]
    print(f"分 {len(chunks)} 批（每批 ≤{args.chunk} 条），user_id={args.user_id}, library={args.library}")
    if args.dry_run:
        print("dry-run：未发送")
        return

    added = 0
    with httpx.Client(base_url=base, headers=headers, timeout=180, trust_env=False) as client:
        for idx, chunk in enumerate(chunks, 1):
            body = {
                "user_id": args.user_id,
                "memory_library_id": args.library,
                "messages": [{"role": m["role"], "content": m["content"]} for m in chunk],
            }
            started = time.perf_counter()
            try:
                resp = client.post("/add", json=body)
            except httpx.HTTPError as exc:
                print(f"  批 {idx}/{len(chunks)} 网络错误：{exc}")
                continue
            cost = time.perf_counter() - started
            payload = resp.json() if resp.content else {}
            if resp.status_code != 200:
                print(f"  批 {idx}/{len(chunks)} HTTP {resp.status_code} {str(payload)[:200]}")
                continue
            nodes = payload.get("memory_nodes") or []
            added += len(nodes)
            days = sorted({m["day"] for m in chunk})
            print(f"  批 {idx}/{len(chunks)} {'/'.join(days)} {len(chunk)} 条对话 → {len(nodes)} 条记忆（{cost:.1f}s）")
            for node in nodes[:3]:
                print(f"      · {node.get('content')}")
    print(f"\n合计新增/变更记忆 {added} 条（服务端自动抽取）")


if __name__ == "__main__":
    main()

