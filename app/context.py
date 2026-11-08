"""context.py — 按人和重要度把旧对话组织成提示词里的两段。

设计来自需求：
  A 段 —— 最近 N 天说过的话，**按人分组**，同一个人说的话排在一起（按时间）
  B 段 —— 按重要度分层去捞（分数是多次打分的平均值，不吸档，保留小数）：
            7 天以内，  s >= 0.5
            7–30 天，   s >= 0.7
            30 天以上， s >= 0.8

为什么要分组：模型读「一人一段」比读「你跟一句我答一句」更容易分辨谁是谁。
为什么要分层：三天全量会把上下文撑爆（实测一天就 560 条 ≈ 1.3 万 token），
所以古老的话只挑重的捞，轻的放弃。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from . import activation as act
from .store import clean_face_tags, plain_reply


def _fmt(ts: str) -> str:
    """统一成 2026-11-03 14:02:11 —— 和 chatlog 里的时间一致，只去掉 T 和时区。"""
    try:
        d = datetime.fromisoformat(ts)
        return d.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return "????-??-?? ??:??:??"


def _cut(s: str, n: int) -> str:
    """压掉多余空白；n <= 0 表示不截断。"""
    s = " ".join(str(s).split())
    return s if n <= 0 or len(s) <= n else s[: n - 1] + "…"


def _pending(s) -> bool:
    return s is None or s < 0


def _media_paths(turn: dict) -> list[str]:
    """一轮里存过的图片/视频帧路径，按顺序。"""
    out: list[str] = []
    for m in turn.get("media") or []:
        typ = str(m.get("type") or "")
        if typ == "image" and m.get("path"):
            out.append(str(m["path"]))
        elif typ == "video":
            out.extend(str(x) for x in (m.get("frames") or []))
    return out


def _default_bands(tier_cap: int = 0) -> list[dict]:
    """旧的三档。没配 ctx_bands 时用它，行为和以前一样。"""
    return [
        {"label": "七天以内 · 重要度 0.5 以上", "from": 0, "to": 7,
         "min_score": 0.5, "cap": tier_cap},
        {"label": "七到三十天 · 重要度 0.7 以上", "from": 7, "to": 31,
         "min_score": 0.7, "cap": tier_cap},
        {"label": "三十天以前 · 重要度 0.8 以上", "from": 31, "to": 10 ** 9,
         "min_score": 0.8, "cap": tier_cap},
    ]


def build(turns: list[dict], scores: dict[str, float], *,
          names: dict[str, str], creator: str,
          days: int = 3, line_chars: int = 80,
          recent_ids: set[str] | None = None,
          tier_cap: int = 12, tier_chars: int = 2500,
          viewer: str | None = None, viewer_skip: int = 0,
          only_uid: str | None = None, start_index: int = 0,
          skip_ids: set[str] | None = None,
          cut_ts: datetime | None = None,
          bands: list[dict] | None = None,
          recalls: dict[str, list[float]] | None = None,
          min_b: float | None = None,
          now: datetime | None = None) -> tuple[str, list[dict], list[dict]]:
    """返回 (快照文本, 媒体分组, 选中了哪些旧轮)。

    第二项是 `[{ts, paths}]`，按时间正序、和文本里的行同序：
    engine 会把它拼成「[时间] 的图：」+ 几张图，逐组交错发给模型。
    第三项是给「想起」判断用的：这一轮她眼前到底有哪几句旧话，
    判断模型只能从这里面挑，不能凭空说她想起了没给她看的东西。

    bands 是年龄分桶：每桶 {label, from, to, cap}，天数半开区间。
    桶内**只看 B**（activation：幂律衰减 + 每次想起），名额之外的不进提示词。
    recalls 是「记忆 id → 被想起的时刻（epoch）」，没有就当只编码过一次。
    min_b 是遗忘线：B 低于它的不进，不管桶里还剩多少位置。

    最近几天的话不在这里 —— 它们由 engine._history_for 逐字装进 messages，
    两边的分界是同一个 cut_ts，所以不重叠也不留缝。

    viewer / viewer_skip：这个人最近的那几条已经在上面的滚动窗口里了，
    这里跳过，免得同一句出现两次。

    cut_ts：时间下界。早于它的才进快照。
    """
    now = now or datetime.now().astimezone()
    recent_ids = recent_ids or set()
    creator = str(creator)
    viewer = str(viewer) if viewer else None

    def is_recent(t: dict) -> bool:
        return t.get("id") in recent_ids

    # 计算「当前说话人最近 N 轮」的时间下界，比它新的不再重复放进来
    skip_after = None
    if viewer and viewer_skip > 0:
        mine = [t for t in turns if str(t.get("uid")) == viewer]
        if len(mine) > viewer_skip:
            skip_after = mine[-viewer_skip]["ts"]

    only_uid = str(only_uid) if only_uid else None

    def skip_it(t: dict, i: int = -1) -> bool:
        # 只给某个人看：别人的话整条不进上下文
        if only_uid and str(t.get("uid")) != only_uid:
            return True
        # 今天的话留给「历史」那一段，快照不要重复装（i 是它在 store 里的位置）
        if start_index > 0 and i >= start_index:
            return True
        if is_recent(t):
            return True
        if skip_after and str(t.get("uid")) == viewer and t["ts"] >= skip_after:
            return True
        return False

    def who(u: str) -> str:
        return names.get(str(u)) or f"uid{u}"

    # 时间下界：早于它的才进快照，之后的都在 messages 的历史里。
    cut_days = cut_ts or (now - timedelta(days=days))

    # ---------------- 按年龄分桶 ----------------
    # 每桶 = 年龄区间 + 名额。桶内**只看 B**（幂律衰减 + 每次想起），
    # 名额之外的不进提示词 —— B 决定谁进，名额决定最多进几个。
    #
    # min_score 只是可选的粗筛（默认 0 = 不看分数）；min_b 是「遗忘线」：
    # B 低于它的永远不进，不管桶里还有没有位置。
    #
    # 不传 bands 就退回旧的三档，行为和以前一模一样。
    rules = bands if bands else _default_bands(tier_cap)
    now_epoch = now.timestamp()

    def rank_of(t: dict, when: datetime, s: float) -> float:
        times = [when.timestamp()]
        times.extend((recalls or {}).get(str(t.get("id")), ()))
        return act.activation(times, now_epoch, s)

    def bucket(rule: dict) -> list[dict]:
        lo = int(rule.get("from", 0) or 0)
        hi = int(rule.get("to", 10 ** 9) or 10 ** 9)
        floor = float(rule.get("min_score", 0) or 0)
        cap = int(rule.get("cap", 0) or 0)
        out: list[tuple[dict, float]] = []
        for i, t in enumerate(turns):
            if skip_ids and str(t.get("id")) in skip_ids:
                continue
            if t.get("proactive"):
                continue
            if str(t.get("uid")) == "char" or skip_it(t, i):
                continue
            s = scores.get(t["id"], t.get("s"))
            if _pending(s) or float(s) < floor:
                continue
            try:
                when = datetime.fromisoformat(t["ts"])
            except Exception:
                continue
            if when >= cut_days:          # 已经进历史了，别重复
                continue
            d = (now - when).days
            if d < lo or d >= hi:
                continue
            r = rank_of(t, when, float(s))
            if min_b is not None and r < min_b:   # 遗忘线以下：永远不进
                continue
            out.append((t, r))
        # 名额有限时，B 高的先拿到；同分再看新旧
        out.sort(key=lambda x: (x[1], x[0]["ts"]), reverse=True)
        rows = [t for t, _ in out]
        if cap > 0:
            rows = rows[:cap]
        # 装进提示词时按时间正序：整段快照从最老读到最新，末尾正好接上历史
        rows.sort(key=lambda r: r["ts"])
        return rows

    # 第一档的下界是 0，不是 days：分界已经是 cut_days（自然日 0 点），
    # 再按滚动天数卡一次，两者错开的那几个小时会直接蒸发。
    tiers = [(str(r.get("label") or "旧事"), bucket(r)) for r in rules]

    # 从最老的一档开始装：那一档最稀有（只有 0.9 才活得下来），
    # 预算不够时该挨饿的是新的，不是它。
    # 装出来的顺序就是阅读顺序：最老的先，最近的后，读到最后一条离历史最近。
    # 每一行同时带一份媒体路径和它属于哪一轮，截断文字时两边跟着截。
    blocks: list[tuple[list[str], list[list[str]], list[dict | None]]] = []
    for title, rows in reversed(tiers):
        if not rows:
            continue
        block = [f"### {title}"]
        block_media: list[list[str]] = [[]]
        block_turns: list[dict | None] = [None]
        for r in rows:
            days_ago = (now - datetime.fromisoformat(r["ts"])).days
            when = _fmt(r["ts"])
            label = "今天" if days_ago == 0 else f"{days_ago} 天前"
            text = str(r.get("query") or "")
            if not text:            # 只有媒体的一轮，用存下来的「[图片] 描述」
                text = str(r.get("user") or "")
            text = clean_face_tags(text)      # 别把 <faceType=…> 那串 base64 带进快照
            block.append(f"[{when}]（{label}）{who(r['uid'])}：{_cut(text, line_chars)}")
            block_media.append(_media_paths(r))
            block_turns.append(r)
            half = r.get("partial")
            if half:
                said = str((half or {}).get("sent_text") or "").strip()
                if said:
                    reply = (_cut(plain_reply(said), line_chars)
                             + "（后面的话还没说完就被打断了）").strip()
                else:
                    reply = "（这句话还没发出去，对方又发了一条。）"
            else:
                raw = str(r.get("reply") or "").strip()
                reply = "" if r.get("interrupted") else _cut(
                    plain_reply(raw), line_chars)
                # 表情包也算她那句话的一部分，旧事快照里同样要带上
                marks = "".join(f"[表情:{m.get('name')}]"
                                for m in (r.get("reply_media") or [])
                                if isinstance(m, dict) and m.get("name"))
                if marks and not raw:
                    reply = marks
                elif marks:
                    reply = (reply + marks).strip()
                if r.get("recalled"):
                    reply = (reply + "（这句发出去之后又撤回了）").strip()
                if r.get("voice"):
                    reply = ("[语音]" + reply).strip()
                if r.get("draw"):
                    d = r.get("draw") or {}
                    when_d = str(r.get("reply_ts") or r.get("ts") or "")[:16].replace("T", " ")
                    reply = (reply + f"（{when_d} 画了一张："
                             f"{str(d.get('prompt') or '')[:60]}）").strip()
            if reply:
                block.append(f"[{when}]（{label}）空：{reply}")
                block_media.append([])
                block_turns.append(r)       # 她回的那句也属于这一轮

        if tier_chars > 0:                  # 0 表示不设上限：整档都要
            room = tier_chars - sum(len(x) + 1 for b, _, _ in blocks for x in b)
            take = [block[0]]               # 标题先占位
            take_media = [block_media[0]]
            take_turns = [block_turns[0]]
            room -= len(block[0]) + 1
            for line, paths, turn in zip(block[1:], block_media[1:],
                                         block_turns[1:]):
                if len(line) + 1 > room:    # 放不下就停，不整档丢掉
                    break
                take.append(line)
                take_media.append(paths)
                take_turns.append(turn)
                room -= len(line) + 1
            if len(take) == 1:              # 连一条都装不下，这一档不要了
                continue
            block, block_media, block_turns = take, take_media, take_turns
        blocks.append((block, block_media, block_turns))

    b_lines: list[str] = []
    b_media: list[dict] = []      # 每轮一组：{ts, paths}，和文字同序
    picked: list[dict] = []
    seen: set[str] = set()
    seen_media: set[str] = set()
    # blocks 里已经是「最老的在前」，直接按顺序拼，读完接上历史
    for block, block_media, block_turns in blocks:
        b_lines.extend(block)
        for turn in block_turns:
            if turn is None:
                continue
            key = str(turn.get("id") or "")
            if key and key not in seen:
                seen.add(key)
                picked.append(turn)
        for turn, paths in zip(block_turns, block_media):
            if turn is None or not paths:
                continue
            key = str(turn.get("id") or "")
            if key in seen_media:          # 同一轮出现两次（用户行 + 她的回复行）
                continue
            seen_media.add(key)
            b_media.append({"ts": str(turn.get("ts") or ""), "paths": list(paths)})

    out = []
    if b_lines:
        out.append(f"\n## 往前想起来的一些事\n" + "\n".join(b_lines) + "\n")
    return "".join(out), b_media, picked
