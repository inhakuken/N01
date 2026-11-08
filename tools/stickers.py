# -*- coding: utf-8 -*-
"""把 stickers/ 里的图收拾成统一规格。

    python tools/stickers.py          # 压一遍，顺便列出还没登记的图
    python tools/stickers.py --dry    # 只报会做什么，不动文件

两件事：

  1. 清单里的图，压到 240px / 500KB（动图保持动）
  2. 目录里没登记的图，列出来 —— 起个名字写进 stickers.json 才算入库

入库规格跟手工处理那批一致：240 × 240、尽量 500KB 以内。
没有 ffmpeg 就只列不改。
"""

from __future__ import annotations

import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

from app import stickers  # noqa: E402

SKIP = {"stickers.json"}


def _is_image(p: Path) -> bool:
    return p.suffix.lower() in (".gif", ".png", ".jpg", ".jpeg", ".webp")


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    dry = "--dry" in sys.argv
    folder = stickers.root(BASE)
    if not folder.is_dir():
        print(f"没有这个目录：{folder}")
        return 1

    data = stickers.load(BASE)
    print(f"清单 {len(data)} 条，目录 {folder}\n")

    touched = 0
    for key, item in list(data.items()):
        name = str(item.get("name") or key)
        p = folder / str(item.get("file") or "")
        if not p.is_file():
            print(f"  [缺失] {name} → {item.get('file')}（文件不在了，这条发不出去）")
            continue
        before = p.stat().st_size
        if dry:
            if before > stickers.MAX_BYTES:
                print(f"  [会压] {name} {before // 1024}KB → 240px")
            continue
        new = stickers.normalize(p)
        after = new.stat().st_size if new.is_file() else before
        if new.name != item.get("file"):
            item["file"] = new.name
            touched += 1
            print(f"  [改名] {name} → {new.name}")
        if after != before:
            touched += 1
            print(f"  [压缩] {name} {before // 1024}KB → {after // 1024}KB")

    if touched and not dry:
        stickers.save(BASE, data)

    known = {str(v.get("file")) for v in data.values()}
    loose = [p for p in sorted(folder.iterdir())
             if p.is_file() and p.name not in known and p.name not in SKIP
             and _is_image(p) and not p.name.startswith("_")]
    if loose:
        print("\n还没登记的图（起个名字写进 stickers.json 才算入库）：")
        for p in loose:
            print(f"  {p.name:<22} {p.stat().st_size // 1024:>5}KB")

    print(f"\n改过 {touched} 处。" if touched else "\n没有需要改的。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
