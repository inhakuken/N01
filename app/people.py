"""people.py — 提示词里只写 uid，发出去之前才换成名字。

背景
----
`系统提示词/` 里以前是拿真名写的（「张三」「李四」……）
名字在 accounts.json 里可以改，在提示词里却是死字，两边一改就对不上；
改一个人的名字要翻好几个 md 文件。

现在改成：**提示词里只写 uid，运行时换成名字**。

    磁盘上          发给模型
    uid00     →     张三
    uid23     →     李四

规则
----
· `uid00`、`uid 00` 这种「定死的 uid」→ 直接换成那个人的名字。
· `{uid}`、`{uid:00}` 是**占位符**：换成「当前正在说话的人」的名字。
  写 `{uid:00}` 表示「默认是 uid00」，没有 profile 时用它。
· `{uid:人物名单}` 是**称呼**：换成「当前说话人在人物名单里叫什么」——
  有 name 用 name；没名字就往 uid 里加下划线空间（`aa_bb`），
  免得昵称是纯 ASCII 时粘到编号上。人物名单每轮都随人设发出去，
  列的就是这个称呼，和这里一致。
· 缩进的行是「规则里的例子」，原样保留，不换成名字。
· `uid23` 后面紧跟数字/字母的不换（`uid230` 不是 uid23）——
  名字要是全是 ASCII，换个措辞也不会把编号粘进名字里。
· 不确定就原样保留，绝不抛异常：提示词拼不出来时宁可让模型看到 uid，
  也不能让整轮对话 500。

名字从哪来
----------
和 engine 一直用的那份名单同源：`accounts.profiles()` / `accounts.profile()`。
和 `engine._name_map()` 一个口径：**没名字就退回 uid00**。

缓存
----
账号文件按 mtime 缓存，改名字存盘下一轮就生效，跟提示词文件一样的做法。
"""

from __future__ import annotations

import re
from pathlib import Path

from . import accounts

# uid00 / uid 00 / uid:00  → 固定的 uid
_FIXED = re.compile(r"uid\s*[:：]?\s*([0-9A-Za-z]+)")

# {uid} / {uid:00} / {uid：00} → 当前说话人（可带默认值）
_SELF = re.compile(r"\{\s*uid\s*(?:[:：]\s*([0-9A-Za-z]+))?\s*\}")

# {uid:人物名单} → 称呼（可以用分词，绕开纯 ASCII 名字粘数字的问题）
_VOCATIVE = re.compile(r"\{\s*uid\s*[:：]\s*人物名单\s*\}")

_cache: dict[str, tuple[float, dict[str, dict]]] = {}


def _file_key(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def people() -> dict[str, dict]:
    """uid → {uid, name, relation, ...}。按 accounts.json 的 mtime 缓存。"""
    path = Path(accounts.FILE)
    mtime = _file_key(path)
    hit = _cache.get("people")
    if hit and hit[0] == mtime:
        return hit[1]
    users = accounts.load().get("users") or []
    table = {str(u.get("uid")): u for u in users if u.get("uid") is not None}
    _cache["people"] = (mtime, table)
    return table


def name_of(uid: str) -> str:
    """uid → 名字。没有这个人、或者没填名字，就原样返回 uid（和 _name_map 一样）。"""
    uid = str(uid)
    person = people().get(uid) or {}
    return str(person.get("name") or "") or f"uid{uid}"


def label_of(uid: str) -> str:
    """`名字（uid23）`。名单里给人看的写法。"""
    uid = str(uid)
    name = (people().get(uid) or {}).get("name") or ""
    return f"{name}（uid{uid}）" if name else f"uid{uid}"


def vocative(uid: str, profile: dict | None = None) -> str:
    """当前说话人在「人物名单」里叫什么。

    有名字就用名字；没有就往 uid 里加下划线空格（`aa_bb`），
    免得纯 ASCII 的昵称贴着后面的数字粘成一串。
    """
    uid = str(uid or "")
    if not uid:
        return ""
    name = str((profile or {}).get("name") or "") or str(
        (people().get(uid) or {}).get("name") or "")
    if name:
        return name
    return f"uid{'_'.join(uid)}"


def render(text: str, *, uid: str | None = None,
           profile: dict | None = None) -> str:
    """把一段提示词里的 uid 换成名字。

    uid      当前说话人；{uid} 用它，`uid00` 那种定死的照名字翻译
    profile  调用方当前手里的资料（可能比 accounts.json 新，比如刚改过关系）。
             只拿来给 {uid} 取名字，不用它当全名单。
    """
    if not text:
        return text

    table = people()

    def find(u: str) -> str:
        person = table.get(str(u)) or {}
        return str(person.get("name") or "")

    me = str(uid) if uid is not None else ""
    me_name = ""
    if me:
        me_name = str((profile or {}).get("name") or "") or find(me)

    def sub_fixed(m: re.Match) -> str:
        u = m.group(1)
        name = find(u)
        return name or m.group(0)

    def sub_self(m: re.Match) -> str:
        if me_name:
            return me_name
        fallback = m.group(1)
        if fallback:
            name = find(fallback)
            if name:
                return name
        # 谁都不知道就留 uid 编号，别丢信息
        return m.group(0)

    out = _VOCATIVE.sub(lambda m: vocative(me, profile), text)
    out = _SELF.sub(sub_self, out)
    out = _FIXED.sub(sub_fixed, out)
    return _tidy(out, text)


def _tidy(after: str, before: str) -> str:
    """换完名字以后，把中文旁边多出来的空格收掉。

    `和 uid00 是什么关系` 换完是 `和 张三 是什么关系` ——
    中文习惯不空格，模型读着也别扭，还会多占 token。

    换完直接在**名字出现的位置**上做判断，不去猜句子结构：

        `和 张三 是什么关系` → 名字右边跟着中文 → 删空格
        `### 关于别人的事`     → 名字不在这里，一个都不碰

    名字是英文的（`Sora`）一律不动：英文前后本来就该有空格。
    """
    if after == before:
        return after
    cjk = r"\u3000-\u303f\u4e00-\u9fff\uff00-\uffef"

    table = people()

    def cjk_name(name: str) -> bool:
        return bool(name) and all(ord(ch) > 0x2e80 or ch.isspace() for ch in name)

    # 这一轮真正换成名字的那些词
    names: set[str] = set()
    for person in table.values():
        n = str(person.get("name") or "")
        if cjk_name(n) and n in after and n not in before:
            names.add(n)
    if not names:
        return after

    out = after
    for name in sorted(names, key=len, reverse=True):
        n = re.escape(name)
        out = re.sub(rf"(?<=[{cjk}])[ \t]+{n}", name, out)
        out = re.sub(rf"{n}[ \t]+(?=[{cjk}])", name, out)
    return out


def leftovers(text: str) -> list[str]:
    """text 里还剩哪些 uid 没换掉。给 tools/check_names.py 用。"""
    return sorted({f"uid{m.group(1)}" for m in _FIXED.finditer(text or "")}
                  | {m.group(0) for m in _SELF.finditer(text or "")})


if __name__ == "__main__":
    import sys

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    sample = "uid00 是创造者；正在说话的是 {uid}；uid23 是同学；uid230 不该被换。"
    print("原样：", sample)
    print("换完：", render(sample, uid="23"))
    print("保留：", leftovers(render(sample, uid="23")))
