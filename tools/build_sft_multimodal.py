"""导出阿里百炼（DashScope）多模态 SFT 数据集：data.jsonl + 图片，打成 zip。

官方格式要点（https://help.aliyun.com/zh/model-studio/text-generation-tuning-data-upload-rules）：
- 多模态 SFT 用 zip：根目录放 data.jsonl，图片文件与它同级
- messages[].content 是数组，元素为 {"image": "文件名"} 或 {"text": "..."}
- data.jsonl 里只写文件名（不能带路径），文件名全局唯一、仅 ASCII
- 单图 ≤1024px、≤10MB，格式 bmp/jpeg/jpg/png/tif/tiff/webp

用法：
  python tools/build_sft_multimodal.py --cid 1
  python tools/build_sft_multimodal.py --cid 1 --system full   # system 用 layer1 快照
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import zipfile
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import timeutil  # noqa: E402

DATA = ROOT / "data"
OUT = ROOT / "exports"


def persona_of(char: dict) -> str:
    return (char.get("system_prompt") or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def load_layer1(cid: str, day: str) -> str:
    p = DATA / "store" / f"char_{cid}" / "layer1" / f"{day}.json"
    if p.exists():
        return json.loads(p.read_text("utf-8")).get("system_instruction") or ""
    return ""


def hhmm(created: str) -> str:
    dt = timeutil.parse_iso(created)
    return dt.strftime("%H:%M") if dt else ""


def build(cid: str, system_mode: str) -> tuple[list[dict], int, int]:
    char = json.loads((DATA / "characters" / f"char_{cid}.json").read_text("utf-8"))
    media_root = DATA / "store" / f"char_{cid}" / "media"
    img_dir = OUT / "multimodal_sft"
    img_dir.mkdir(parents=True, exist_ok=True)

    seen: dict[str, str] = {}
    records: list[dict] = []
    images = 0

    for path in sorted((DATA / "store" / f"char_{cid}" / "chats").rglob("*.json")):
        day = path.stem
        system = load_layer1(cid, day) or persona_of(char)
        if system_mode == "persona":
            system = persona_of(char)
        messages = json.loads(path.read_text("utf-8")).get("messages", [])
        pending = None
        for msg in messages:
            if msg.get("role") == "user":
                pending = msg
                continue
            if msg.get("role") != "assistant" or not pending:
                continue
            reply = (msg.get("content") or "").strip()
            if not reply or pending.get("reply_status") in ("failed", "ignored", "superseded"):
                pending = None
                continue

            import re
            raw_text = (pending.get("content") or "").strip()
            raw_text = re.sub(r'<faceType=\d+,faceId="(\d+)",ext="([^"]*)"\s*/?>', "", raw_text)
            content: list[dict] = []
            rel = pending.get("media_path")
            has_image = False
            if rel and pending.get("media_type") in ("image", "sticker", "mixed"):
                src = (DATA / "store" / f"char_{cid}") / rel if rel.startswith("media/") else media_root / rel
                if src.is_file():
                    digest = hashlib.sha1(src.read_bytes()).hexdigest()[:12]
                    name = seen.get(digest)
                    if not name:
                        name = f"img_{len(seen) + 1:04d}{src.suffix.lower()}"
                        shutil.copyfile(src, img_dir / name)
                        seen[digest] = name
                    content.append({"image": name})
                    has_image = True
                    images += 1
            if not raw_text and not has_image:
                pending = None
                continue
            content.insert(0, {"text": f"现在时间：{hhmm(pending.get('created_at') or '')}" + (f"\n\n{raw_text}" if raw_text else "")})
            records.append(
                {
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": content},
                        {"role": "assistant", "content": [{"text": reply}]},
                    ]
                }
            )
            pending = None
    return records, images, len(seen)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cid", default="1")
    ap.add_argument("--system", choices=["persona", "full"], default="persona")
    args = ap.parse_args()

    records, images, unique = build(args.cid, args.system)
    out_dir = OUT / "multimodal_sft"
    jsonl = out_dir / "data.jsonl"
    with jsonl.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    zip_path = OUT / f"sft_multimodal_char_{args.cid}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(jsonl, "data.jsonl")
        for img in sorted(out_dir.glob("img_*")):
            zf.write(img, img.name)

    print(f"样本：{len(records)} 条（含图 {images} 处，去重后 {unique} 张）")
    print(f"目录：{out_dir}")
    print(f"zip ：{zip_path}  {zip_path.stat().st_size / 1024 / 1024:.1f} MB")


if __name__ == "__main__":
    main()
