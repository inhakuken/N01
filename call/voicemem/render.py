# -*- coding: utf-8 -*-
"""render.py — 把桶里的东西拼成给模型看的那一段。

结构（越往下越近）：

    ## 记得的事
    ## 更早以前（零散记得的）      ← 旧事快照，截断
    ## 更早那些天（要点）           ← 每天几条，来自 build.py
    ## 最近两天（明细）             ← 原话，带时间

明细只保留最近 memory_detail_days 天；更早一律只给要点。
这是为了控制体量：实测 8 万字的时候，模型"翻"不到某一天。
"""

from __future__ import annotations

from datetime import date, timedelta

from . import store

TODAY = date.today().isoformat()


def _ago(n: int) -> str:
    return (date.today() - timedelta(days=n)).isoformat()

DEFAULT_DETAIL_DAYS = 2
DEFAULT_SNAPSHOT_CHARS = 3000
DEFAULT_DAY_CHARS = 6000
SCORE_TAG = "（这句她记得住）"
TAG = SCORE_TAG


# ---------------------------------------------------------------- 电话

def _call_pairs(rows: list[dict]) -> list[tuple[dict | None, dict | None]]:
    """把 calls.jsonl 的行配成一问一答。分数按她回的那句取。"""
    pairs: list[tuple[dict | None, dict | None]] = []
    pending: dict | None = None
    for r in rows:
        if r.get("role") == "user":
            pending = r
        elif r.get("role") == "assistant":
            pairs.append((pending, r))
            pending = None
    if pending is not None:
        pairs.append((pending, None))
    return pairs


def _caller(row: dict) -> str:
    from ..history import caller_of
    try:
        return caller_of(row)
    except Exception:                                    # noqa: BLE001
        return "对方"


def _call_lines(engine, cutoff: str) -> list[tuple[str, str]]:
    """最近 cutoff 之后的电话记录；分数高的加标注。"""
    try:
        from ..history import load as load_calls
    except Exception:                                    # noqa: BLE001
        return []
    try:
        rows = [r for r in load_calls(limit=60)
                if store.day_of(r.get("ts")) >= cutoff]
    except Exception:                                    # noqa: BLE001
        return []
    if not rows:
        return []

    cfgd = getattr(getattr(engine, "cfg", None), "data", {}) or {}
    keep = int(cfgd.get("call_score_keep", 0) or 0)
    floor = float(cfgd.get("call_score_min", 0) or 0)
    tag_at = float(cfgd.get("call_score_tag", 0) or 0)
    try:
        scores = engine.store.scores()
    except Exception:                                    # noqa: BLE001
        scores = {}

    scored = []
    for u, a in _call_pairs(rows):
        mid = str((a or u or {}).get("mid") or "")
        scored.append((float(scores.get(mid, -1.0)), u, a))
    if keep > 0 and len(scored) > keep:
        best = {id(x) for x in sorted(scored, key=lambda x: x[0],
                                      reverse=True)[:keep]}
        scored = [x for x in scored if id(x) in best]
    if floor > 0:
        scored = [x for x in scored if x[0] < 0 or x[0] >= floor]

    cut = -1.0
    known = sorted((s for s, _, _ in scored if s >= 0), reverse=True)
    if tag_at > 0:
        cut = tag_at
    elif known:
        k = max(1, int(len(known) * 0.2))
        cut = known[min(k, len(known)) - 1]

    out: list[tuple[str, str]] = []
    for s, u, a in scored:
        for r in (u, a):
            if not r:
                continue
            ts = str(r.get("ts") or "")[:19].replace("T", " ")
            tag = TAG if (cut > 0 and s >= cut and r is a) else ""
            out.append((ts, f"[{ts}] 电话里{_caller(r)}说："
                            f"{r.get('text')}{tag}"))
    return out


# ---------------------------------------------------------------- 明细

def _detail_items(engine, uid, profile, cutoff: str) -> list[tuple[str, str]]:
    """聊天 + 电话的原始记录，只要 cutoff 之后。"""
    items: list[tuple[str, str]] = []

    try:
        last_ts = ""
        for row in engine._history_for(uid, profile):
            body = store.content_text(row.get("content")).strip()
            if not body:
                continue
            who = "对方" if row.get("role") == "user" else "空"
            m = store.TS_HEAD.match(body)
            if m:
                last_ts = m.group(1)
                if last_ts[:10] < cutoff:
                    continue
                items.append((last_ts, f"[{last_ts}] {m.group(2)}"))
            else:
                if last_ts and last_ts[:10] < cutoff:
                    continue
                line = (f"[{last_ts}] {who}：{body}" if last_ts
                        else f"{who}：{body}")
                items.append((last_ts, line))
    except Exception:                                    # noqa: BLE001
        pass

    items.extend(_call_lines(engine, cutoff))
    return items


# ---------------------------------------------------------------- 主入口

def memory_block(engine, uid: str, profile: dict | None = None) -> str:
    """拼出「## 记得的事」整段。没有记忆就返回空串。"""
    cfgd = getattr(getattr(engine, "cfg", None), "data", {}) or {}
    detail_days = int(cfgd.get("memory_detail_days", DEFAULT_DETAIL_DAYS) or 1)
    snap_chars = int(cfgd.get("memory_snapshot_chars",
                              DEFAULT_SNAPSHOT_CHARS) or 0)
    day_chars = int(cfgd.get("memory_day_chars", DEFAULT_DAY_CHARS) or 0)
    cutoff = store.cutoff(detail_days)

    parts: list[str] = []
    coverage: list[str] = []

    # 1) 更早那些天：要点（放在最前面，问旧事时第一眼就看到）
    bullets = store.load()
    old_days = [d for d in sorted(bullets) if d < cutoff]
    if old_days:
        chunk: list[str] = [
            "## 更早那些天（要点）",
            "（这里每天几句话，是你能记住的全部；问到更早的日子就看这里。",
            " 别因为下面「最近（明细）」里没有就说记不清——两处都要看。）",
        ]
        for d in old_days[-21:]:
            rel = store.relative(d)
            chunk.append(f"### {d}（{rel or '?'}）")
            chunk.extend(f"- {b}" for b in bullets[d])
            coverage.append(f"{d[5:]}（{rel or '?'}）")
        parts.append("\n".join(chunk))

    # 2) 旧事快照（更早以前，零散记得的）
    try:
        ctx, _ = engine._ctx_block(uid, profile)
        if isinstance(ctx, list):
            text = "\n".join(store.content_text(m.get("content"))
                             for m in ctx
                             if isinstance(m, dict) and m.get("content"))
        else:
            text = str(ctx or "")
        snap = store.clean_memory(text, snap_chars)
        if snap:
            parts.append("## 更早以前（零散记得的）\n" + snap)
    except Exception:                                    # noqa: BLE001
        pass

    # 3) 最近几天：明细
    items = _detail_items(engine, uid, profile, cutoff)
    if items:
        items.sort(key=lambda x: (x[0] == "", x[0]))
        groups: dict[str, list[str]] = {}
        order: list[str] = []
        for ts, text in items:
            line = store.clean_line(text)
            if not line:
                continue
            d = store.day_of(ts)
            if d not in groups:
                groups[d] = []
                order.append(d)
            groups[d].append(line)
        detail: list[str] = [
            "## 最近（明细）",
            "（这一节只有今天和昨天有原话。",
            " 问到更早的日子，回到上面的「更早那些天（要点）」去找，",
            " 不要因为这里没有就说记不清。）",
        ]
        for d in order:
            lines = groups[d]
            # 一天太多行就只留后面那段：最近说的更重要
            body = "\n".join(lines)
            if day_chars > 0 and len(body) > day_chars:
                cut = body[-day_chars:]
                k = cut.find("\n")
                if 0 <= k < len(cut) - 1:
                    cut = cut[k + 1:]
                body = "（这天的前面略过）\n" + cut
            if d:
                rel = store.relative(d)
                detail.append(f"### {d}（{rel or '?'}）")
                coverage.append(f"{d[5:]}（{rel or '?'}）")
            detail.append(body)
        parts.append("\n".join(detail))

    if not parts:
        return ""

    head = [
        "## 记得的事",
        f"（今天是 {TODAY}；昨天 {_ago(1)}；前天 {_ago(2)}；"
        f"大前天 {_ago(3)}。问哪一天就只看那一天，别答成别的日子。）",
        "（下面是你的记忆，分三段：",
        "   「更早以前」零散记得的；",
        "   「更早那些天（要点）」每天几句话；",
        "   「最近（明细）」只有今天和昨天有原话。",
        " 问到的日子在「最近（明细）」里，就用里面的原话回答；",
        " 问到的日子比那更早，就去「更早那些天」里那一天的要点找。",
        " 两段都翻过确实没有，才说记不清了。）",
    ]
    if coverage:
        head.append(f"（记忆覆盖：{'、'.join(coverage)}）")
    return "\n".join(head) + "\n\n" + "\n\n".join(parts)
