"""从 data/ 的对话历史导出纯文本 SFT 样本（不带 <aside>/<reply> 标签）。

用法：
  python tools/build_sft_plain.py                 # 人设 + 无记忆块
  python tools/build_sft_plain.py --memory        # user 里带"相关记忆"块（从 --memories 抽）
  python tools/build_sft_plain.py --memory --memories exports/memories.json

输出：exports/sft_plain_char_<id>.jsonl
每行：{"messages":[{"role":"system",...},{"role":"user",...},{"role":"assistant",...}]}
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import timeutil  # noqa: E402

DATA = ROOT / "data"
OUT = ROOT / "exports"


def load_char(cid: str) -> dict:
    return json.loads((DATA / "characters" / f"char_{cid}.json").read_text("utf-8"))


def persona_of(char: dict) -> str:
    return (char.get("system_prompt") or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def parse_hhmm(iso: str) -> str:
    dt = timeutil.parse_iso(iso)
    return dt.strftime("%H:%M") if dt else ""


def iter_days(cid: str):
    root = DATA / "store" / f"char_{cid}" / "chats"
    if not root.exists():
        return
    for path in sorted(root.rglob("*.json")):
        yield path.stem, json.loads(path.read_text("utf-8"))


def build(cid: str, with_memory: bool, memories: list[str], seed: int) -> list[dict]:
    char = load_char(cid)
    system = persona_of(char)
    rng = random.Random(seed)
    samples: list[dict] = []
    for day, payload in iter_days(cid):
        pending = None
        for msg in payload.get("messages", []):
            if msg.get("role") == "user":
                pending = msg
                continue
            if msg.get("role") != "assistant" or not pending:
                continue
            if pending.get("reply_status") in ("failed", "ignored", "superseded"):
                pending = None
                continue
            text = (msg.get("content") or "").strip()
            if not text:
                pending = None
                continue
            lines = [f"现在时间：{parse_hhmm(pending.get('created_at') or '')}"]
            if with_memory:
                picked = rng.sample(memories, k=min(len(memories), rng.choice([0, 1, 2]))) if memories else []
                if picked:
                    lines.append("相关记忆：\n" + "\n".join(f"- {m}" for m in picked))
            lines.append((pending.get("content") or "").strip())
            samples.append(
                {
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": "\n\n".join(x for x in lines if x)},
                        {"role": "assistant", "content": text},
                    ]
                }
            )
            pending = None
    return samples


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cid", default="1")
    ap.add_argument("--memory", action="store_true", help="user 里带相关记忆块")
    ap.add_argument("--memories", default="", help="记忆列表 json（字符串数组）")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()

    memories: list[str] = []
    if args.memories and Path(args.memories).exists():
        memories = json.loads(Path(args.memories).read_text("utf-8"))

    samples = build(args.cid, args.memory, memories, args.seed)
    OUT.mkdir(exist_ok=True)
    target = OUT / f"sft_plain_char_{args.cid}.jsonl"
    with target.open("w", encoding="utf-8") as fh:
        for item in samples:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    print(f"导出 {len(samples)} 条 -> {target}")
    if samples:
        print("样例：")
        print(json.dumps(samples[0], ensure_ascii=False, indent=2)[:1200])


if __name__ == "__main__":
    main()
