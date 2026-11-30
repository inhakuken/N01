"""把某角色的聊天流水导出成可上传的纯文本（JSONL + Markdown）。

用法：
    python tools/export_history.py --char 1 [--out data/exports] [--days 2026-11-26,2026-11-27]

行为：
- 读 data/store/char_<id>/chats/YYYY/MM/YYYY-MM-DD.json
- 丢掉系统合成消息（is_synthetic），保留时间/角色/类型/正文
- 语音统一写成 <voice>转写文字</voice>，图片写 （图片）、视频写 （视频）
- 一天一个文件，方便按天当作一条记忆上传（接口单条 content 上限 100KB）
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CHAT_DIR = ROOT / "data" / "store"

# QQ 表情标签（<faceType=1,faceId="344",ext="...">）对上传没意义，统一折成 [表情]
FACE_RE = re.compile(r"<faceType=[^>]*>|<faceType=[^<]*$", re.IGNORECASE)


def _text_of(msg: dict) -> tuple[str, str]:
    """返回 (类型, 展示文本)。"""
    kind = msg.get("media_type") or "text"
    body = (msg.get("content") or "").strip()
    body = FACE_RE.sub("[表情]", body).strip()
    if kind == "voice":
        for prefix in ("（语音）",):
            if body.startswith(prefix):
                body = body[len(prefix):].strip()
        return "voice", f"<voice>{body}</voice>" if body else "（语音）"
    if kind == "image":
        return "image", body or "（图片）"
    if kind == "video":
        return "video", body or "（视频）"
    return "text", body


def load_messages(char_id: str, days: list[str] | None) -> list[dict]:
    root = CHAT_DIR / f"char_{char_id}" / "chats"
    if not root.exists():
        raise SystemExit(f"找不到聊天目录：{root}")
    out: list[dict] = []
    for path in sorted(root.rglob("*.json")):
        day = path.stem
        if days and day not in days:
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        for msg in data.get("messages") or []:
            if msg.get("is_synthetic"):
                continue
            kind, text = _text_of(msg)
            if not text:
                continue
            out.append(
                {
                    "ts": msg.get("created_at"),
                    "day": day,
                    "role": msg.get("role"),
                    "nickname": msg.get("user_nickname") or "",
                    "type": kind,
                    "text": text,
                }
            )
    out.sort(key=lambda m: m["ts"] or "")
    return out


def write_outputs(rows: list[dict], out_dir: Path, speaker: dict[str, str]) -> dict[str, int]:
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl = out_dir / "chat-history.jsonl"
    with jsonl.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    by_day: dict[str, list[dict]] = {}
    for row in rows:
        by_day.setdefault(row["day"], []).append(row)

    sizes: dict[str, int] = {}
    for day, items in by_day.items():
        lines = [f"# {day}"]
        for row in items:
            who = speaker.get(row["role"], row["role"])
            clock = (row["ts"] or "")[11:16]
            lines.append(f"{clock} {who}：{row['text']}")
        body = "\n".join(lines) + "\n"
        path = out_dir / f"{day}.md"
        path.write_text(body, encoding="utf-8", newline="\n")
        sizes[day] = len(body.encode("utf-8"))
    return sizes


def main() -> None:
    parser = argparse.ArgumentParser(description="导出聊天记录为可上传文本")
    parser.add_argument("--char", default="1")
    parser.add_argument("--out", default=str(ROOT / "data" / "exports"))
    parser.add_argument("--days", default="", help="逗号分隔的日期，默认全部")
    args = parser.parse_args()

    days = [d.strip() for d in args.days.split(",") if d.strip()] or None
    rows = load_messages(args.char, days)
    if not rows:
        raise SystemExit("没有可导出的消息")

    char_file = ROOT / "data" / "characters" / f"char_{args.char}.json"
    char_name = "她"
    if char_file.exists():
        char_name = json.loads(char_file.read_text(encoding="utf-8")).get("name") or char_name
    speaker = {"assistant": char_name, "user": "对方"}

    out_dir = Path(args.out)
    sizes = write_outputs(rows, out_dir, speaker)
    total_bytes = sum(sizes.values())
    kinds: dict[str, int] = {}
    for row in rows:
        kinds[row["type"]] = kinds.get(row["type"], 0) + 1

    print(f"导出目录：{out_dir}")
    print(f"消息总数：{len(rows)}  类型：{kinds}")
    print(f"文本总量：{total_bytes / 1024:.1f} KB（{total_bytes} 字节）")
    print("按天：")
    for day, size in sorted(sizes.items()):
        print(f"  {day}: {size / 1024:.1f} KB")


if __name__ == "__main__":
    main()
