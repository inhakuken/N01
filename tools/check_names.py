# -*- coding: utf-8 -*-
"""检查「系统提示词」里还写死了哪些名字。

用法（在 N01 目录下）：
    python tools/check_names.py            # 只报真正会发给模型的文件
    python tools/check_names.py --all      # 连「模块说明/」「提示词结构.md」一起查

判据
----
1. 账号表（accounts.json）里的名字出现在提示词里 → 应该改成 uidXX
2. `uidXX 就是<名字>` 这类「编号 + 名字」的对照句 → 名字从哪来

（以前还有第 3 类：示例对话的行首身份标签。示例那套 2026-11-07 已经拆掉，
 所有人共用 人格本体.md，所以这一条没有了。）

退出码：有第 1 类问题就返回 1，方便挂进启动脚本。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import accounts  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DIR = ROOT / "系统提示词"

# 运行时会读进来的文件（其余是给人看的说明）
LIVE = [
    "对话本体/人格本体.md",
    "对话本体/提示_规则.md",
    "对话本体/提示_媒体.md",
    "对话本体/提示_表情包.md",
    "对话本体/工具说明.md",
    "独立打分/打分.md",
    "独立想起/想起.md",
    "独立媒体/图片转述.md",
    "独立媒体/视频转述.md",
    "独立媒体/音频转述.md",
    "空闲/空闲.md",
]


def files(scan_all: bool) -> list[Path]:
    if scan_all:
        return sorted(DIR.rglob("*.md"))
    return [DIR / p for p in LIVE if (DIR / p).exists()]


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    scan_all = "--all" in sys.argv
    people = accounts.load().get("users") or []
    names = [(str(u.get("uid")), str(u.get("name") or "")) for u in people]
    names = [(uid, n) for uid, n in names if n]

    has_name = 0
    targets = files(scan_all)
    print(f"账号表：{len(people)} 人，有名字的 {len(names)} 个")
    print(f"扫描：{len(targets)} 个文件{'（含说明文档）' if scan_all else '（只扫会发给模型的）'}\n")

    for path in targets:
        text = path.read_text(encoding="utf-8")
        hits: list[str] = []
        for line_no, line in enumerate(text.splitlines(), 1):
            body = line.strip()
            if not body:
                continue
            # 1. 账号表里的名字
            for uid, name in names:
                if name and name in body:
                    # 「uid00 就是那个人」单独算对照句
                    if re.search(rf"uid{re.escape(uid)}[^。\n]{{0,6}}{re.escape(name)}", body):
                        hits.append(f"{line_no:>4}  对照句  uid{uid} ↔ {name}")
                    else:
                        has_name += 1
                        hits.append(f"{line_no:>4}  名字    uid{uid} = {name}")
        if hits:
            print(f"== {path.relative_to(DIR)} ==")
            for h in hits[:40]:
                print("   ", h)
            if len(hits) > 40:
                print(f"    ……还有 {len(hits) - 40} 处")
            print()

    print(f"写死的名字共 {has_name} 处。")
    if has_name:
        print("这些都该换成 uidXX；运行时由 app/people.py 换成名字。")
    return 1 if has_name else 0


if __name__ == "__main__":
    raise SystemExit(main())
