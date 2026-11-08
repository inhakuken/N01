# -*- coding: utf-8 -*-
"""演示：磁盘上只写 uid，发出去变成名字。

    python tools/preview_people.py

拿当前账号表把 人物名单 渲染一遍，看模型实际会收到什么。
名字改了、账号加了，重跑一遍就行，不用动 md。

（示例那一套 2026-11-07 已经拆掉：所有人共用 人格本体.md，不再按关系挑段落。）
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import people  # noqa: E402

# 磁盘上的样子（只写 uid）→ 发出去的样子
DEMO = """## 人物名单（演示）

下面说的「他」，都是 uid00；正在和你说话的人，叫「对方」。
**uid00 就是创造者**：认识他的人叫他名字，网上他有个网名。
不要顺口带出 uid50、uid30 这样的名字。
你只知道「uid24 和 uid00 是闺蜜」「uid23 和 uid00 是同学」。
创造者：uid00 例外——你从来不叫他的名字。"""


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    who = sys.argv[1] if len(sys.argv) > 1 else "23"
    person = people.people().get(who) or {}
    relation = str(person.get("relation") or "同学")

    print(f"# 当前说话：uid{who} = {people.name_of(who)}（{relation}）\n")
    print("## 磁盘上的样子")
    print(DEMO)
    print("\n## 发给模型的样子")
    print(people.render(DEMO, uid=who))
    left = people.leftovers(people.render(DEMO, uid=who))
    print("\n剩下没换的 uid：", left or "无")


if __name__ == "__main__":
    main()
