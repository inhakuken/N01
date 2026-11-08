"""persona.py — 人设加载。

2026-11-07 起只有一份人设：`人格本体.md`，所有人、所有身份都用它。
以前那种「按关系挑一段示例对话」的做法已经拆掉了 —— 口气的差别只由
「人物名单」里那句关系决定，不再靠换一份示例来演。

读进来的 md **只写 uid**（见 系统提示词/uid约定.md），这里换一次名字再交出去：
    人格本体：uid00 的设计  →  那个人的名字

全流程只有这一处换名；engine 那边拿到的已经是名字，不要再换一次
（再换的话英文名会被当成新名字再补一遍空格）。
"""

from __future__ import annotations

from pathlib import Path

from . import people

_cache: dict[str, tuple[float, str]] = {}


def _read(path) -> str:
    """读文件，带 mtime 缓存。文件改了下一轮自动生效。"""
    if not path:
        return ""
    p = Path(path)
    if not p.exists():
        return ""
    key = str(p)
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return ""
    hit = _cache.get(key)
    if hit and hit[0] == mtime:
        return hit[1]
    text = p.read_text(encoding="utf-8")
    _cache[key] = (mtime, text)
    return text


def compose(cfg, uid: str | None = None, profile: dict | None = None) -> str:
    """拼出这一轮要注入的人设：就是 人格本体.md 整篇。

    不按身份分示例了 —— 谁来都是这一个人格本体。关系只影响「人物名单」
    里写的那一句（那是他和你是什么关系），不换口气。

    uid 只用来换名字：uid00 → 那个人的名字。全流程只有这一处换名。
    """
    uid = str(uid if uid is not None else cfg.uid)
    profile = profile or {}
    body = _read(cfg.persona_file())
    if not body:
        return "你是空。用短句回答。"
    return people.render(body, uid=uid, profile=profile)


# stable 段里放在人设后面的规则，按阅读顺序。
RULE_SECTIONS = ("人物名单", "看法", "感知")


def text_parts(rules: dict[str, str], uid: str, profile: dict | None,
               web: str = "") -> str:
    """规则那几段（人物名单 / 看法 / 感知 / 上网），换完名字拼成一段。

    提醒：传进来的 rules 必须是**没换过名的原文**。换过头的话，
    里面已经找不到 uid 了，再换一次什么也不会发生（但英文名的空格也补不回来）。
    """
    uid = str(uid or "")
    profile = profile or {}
    segs = [rules.get(name, "") for name in RULE_SECTIONS]
    if web:
        segs.append(web)
    out = []
    for seg in segs:
        if not seg:
            continue
        out.append(people.render(seg, uid=uid, profile=profile))
    return "\n\n".join(out)


def report(cfg) -> str:
    """打印各部分的体量，调 token 时用。"""
    def tok(s: str) -> int:
        cjk = sum(1 for c in s if "\u4e00" <= c <= "\u9fff")
        return cjk + (len(s) - cjk) // 4

    body = _read(cfg.persona_file())
    lines = [f"人设主体   {len(body):>5} 字符  ~{tok(body)} tokens"]
    full = compose(cfg)
    lines.append(f"当前注入   {len(full):>5} 字符  ~{tok(full)} tokens")
    left = people.leftovers(full)
    if left:
        lines.append(f"没换掉的 uid：{', '.join(left[:8])}"
                     f"{' …' if len(left) > 8 else ''}（账号表里没有这个人？）")
    return "\n".join(lines)


if __name__ == "__main__":
    import sys

    from .config import Config
    from .paths import BASE

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    print(report(Config(BASE / "config.json")))
