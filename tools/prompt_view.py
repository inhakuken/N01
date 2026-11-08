"""tools/prompt_view.py — 把真正发给模型的提示词摊开看。

    python tools/prompt_view.py --real          真实数据（桶内只留头尾，中间省略）
    python tools/prompt_view.py --real --full   一点不省，全打
    python tools/prompt_view.py                 给空桶补假数据，看七个桶的边界

每行右边标绝对日期；桶标题标出天数区间和实际日期区间。
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

from app.config import Config                       # noqa: E402
from app.engine import Engine                       # noqa: E402
from app.llm import DeepSeekClient                  # noqa: E402
from app.store import Store                         # noqa: E402

DAY = 86400.0
FILL_TS: set[str] = set()

FILL_LINES = {
    (0, 7): [("你还记得我上次说的那个实验吗", 0.7), ("我把钥匙落在实验室了", 0.5),
             ("那天你说的话我想了很久", 0.9)],
    (7, 30): [("食堂的鸭排饭今天没了", 0.5), ("我妈又催我找对象", 0.7),
              ("周末要不要去爬山", 0.5)],
    (30, 365): [("期末周终于结束了", 0.7), ("下雪了，今年第一场", 0.9),
                ("你说人为什么会做梦", 0.5)],
    (365, 1825): [("我还是决定去读研了", 0.7), ("那只猫后来跑掉了", 0.5),
                  ("搬去南昌的第一天", 0.9)],
    (1825, 3650): [("第一次见你那天", 0.9), ("我把那本笔记本弄丢了", 0.5),
                   ("爷爷走的那年冬天", 0.7)],
    (3650, 7300): [("高考完那个暑假", 0.7), ("你说过要带我去看海", 0.9),
                   ("小时候住的那条巷子拆了", 0.5)],
    (7300, 999999): [("第一份工作第一天", 0.7), ("老照片里那个人是谁", 0.5),
                     ("三十年前那场雨", 0.9)],
}


def build_demo(eng: Engine, real_turns: list[dict]) -> list[dict]:
    """给每个空桶补 3 条假数据，便于检查边界。"""
    FILL_TS.clear()
    turns = list(real_turns)
    now = time.time()
    roll = 0
    for band in (eng._bands() or []):
        lo, hi = int(band["from"]), int(band["to"])
        key = next((k for k in FILL_LINES if k[0] == lo and k[1] == hi), None)
        if key is None:
            continue
        span = min(hi, 40 * 365) - lo
        for i, (text, score) in enumerate(FILL_LINES[key]):
            days = lo + span * (0.25 + 0.25 * i)
            dt = datetime.fromtimestamp(now - days * DAY)
            roll += 1
            FILL_TS.add(dt.strftime("%Y-%m-%d %H:%M:%S"))
            turns.append({
                "id": f"FILL{roll}",
                "ts": dt.astimezone().isoformat(timespec="seconds"),
                "uid": "00", "user": text, "reply": "嗯。", "s": score,
            })
    turns.sort(key=lambda t: str(t["ts"]))
    return turns


def abs_date(ts: str) -> str:
    try:
        d = datetime.fromisoformat(ts)
    except Exception:
        return ""
    return f"{d.year}年{d.month}月{d.day}日"


def annotate(line: str) -> str:
    m = re.match(r"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]", line)
    if not m:
        return line
    tag = "  （补的假数据）" if m.group(1) in FILL_TS else ""
    return f"{line[:72]:<72} ← {abs_date(m.group(1).replace(' ', 'T'))}{tag}"


def band_ranges(lines: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    cur = None
    for line in lines:
        if line.startswith("### "):
            cur = line[4:]
            out[cur] = ""
            continue
        m = re.match(r"\[(\d{4}-\d{2}-\d{2})", line)
        if cur and m:
            lo, hi = (out[cur].split(" ~ ") if " ~ " in out[cur]
                      else (m.group(1), m.group(1)))
            out[cur] = f"{min(lo, m.group(1))} ~ {max(hi, m.group(1))}"
    return out


def render_snapshot(lines: list[str], bands: list[dict], full: bool) -> None:
    ranges = band_ranges(lines)
    days_of = {str(b["label"]): (int(b["from"]), int(b["to"])) for b in bands}
    blocks: list[tuple[str, list[str]]] = []
    for line in lines:
        if line.startswith("### "):
            blocks.append((line[4:], []))
        elif line.startswith("["):
            if blocks:
                blocks[-1][1].append(line)
        else:
            print(line)
    for name, rows in blocks:
        lo, hi = days_of.get(name, ("?", "?"))
        rng = ranges.get(name, "")
        if rng:
            a, b = rng.split(" ~ ")
            day_txt = f"{abs_date(a + 'T00:00:00')} ~ {abs_date(b + 'T00:00:00')}"
        else:
            day_txt = "空"
        print(f"\n### {name}   ［{lo}–{hi} 天］   {day_txt}   {len(rows)//2} 轮 / {len(rows)} 行")
        show = rows if full else (rows[:4] + rows[-3:] if len(rows) > 8 else rows)
        for i, line in enumerate(show):
            if not full and len(rows) > 8 and i == 4:
                print(f"    …… 本桶中间省略 {len(rows) - 7} 行 ……")
            print("  " + annotate(line))


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--real", action="store_true", help="不补假数据")
    ap.add_argument("--full", action="store_true", help="不省略，全打")
    args = ap.parse_args()

    cfg = Config(BASE / "config.json")
    cfg.data["score_async"] = False
    cfg.data["recall_judge"] = False
    eng = Engine(cfg, Store(BASE),
                 DeepSeekClient(cfg.api_key_value(), cfg.base_url, cfg.model))

    real = list(eng.store.turns())
    turns = real if args.real else build_demo(eng, real)
    eng.store.turns = lambda: turns

    from app import accounts
    msgs, cands = eng._build_messages("今天好累", "00", accounts.profile("00"))

    def text(m):
        c = m.get("content")
        if isinstance(c, str):
            return c
        return "\n".join(p.get("text", "") for p in c if p.get("type") == "text")

    def imgs(m):
        c = m.get("content")
        return 0 if isinstance(c, str) else sum(1 for p in c if p.get("type") != "text")

    idx = 2
    while idx < len(msgs) - 2 and not re.match(r"^\d{4}-\d{2}-\d{2}", text(msgs[idx])):
        idx += 1
    body = msgs[idx:-2]
    snap_imgs = idx - 2
    n_img = sum(imgs(m) for m in msgs)
    print(f"真实 {len(real)} 轮"
          + ("" if args.real else f" + 补的 {len(turns)-len(real)} 轮")
          + f"，这次请求共 {len(msgs)} 条 messages，图片 {n_img} 张")
    print(f"分界：{eng._window_limit().strftime('%Y年%m月%d日 %H:%M')}"
          f"（ctx_days={cfg.data.get('ctx_days')}）之前进快照，之后进历史")

    print("\n" + "─" * 96)
    print(f"messages[0]  role=system（stable）  {len(text(msgs[0]))/1.6:,.0f} tokens")
    print("─" * 96)
    st = text(msgs[0]).splitlines()
    print("\n".join(st[:10]))
    print(f"……（省略 {len(st)-10} 行）……")

    print("\n" + "─" * 96)
    snap = text(msgs[1]).splitlines()
    print(f"messages[1]  role=user（旧事快照）  {len(snap)} 行 / "
          f"{len(text(msgs[1]))/1.6:,.0f} tokens / {len(cands)} 轮")
    print("─" * 96)
    render_snapshot(snap, eng._bands() or [], args.full)

    print("\n" + "─" * 96)
    print(f"messages[{idx}..{len(msgs)-3}]  历史  {len(body)} 条"
          + (f"（另有 {snap_imgs} 条快照附图消息，在 messages[2]）" if snap_imgs else ""))
    print("─" * 96)
    shown = body if args.full else (body[:4] + body[-4:] if len(body) > 8 else body)
    for i, m in enumerate(shown):
        if not args.full and len(body) > 8 and i == 4:
            print(f"    …… 中间省略 {len(body) - 8} 条 ……")
        t = text(m).replace("\n", " ")
        print(f"  {m['role']:9} {t[:84]}")

    print("\n" + "─" * 96)
    print(f"messages[{len(msgs)-2}]  role=system（tail）  {len(text(msgs[-2]))/1.6:,.0f} tokens")
    print("─" * 96)
    print(text(msgs[-2]).strip())

    print("\n" + "─" * 96)
    print(f"messages[{len(msgs)-1}]  role=user（这一句）")
    print("─" * 96)
    print(text(msgs[-1]))


if __name__ == "__main__":
    main()
