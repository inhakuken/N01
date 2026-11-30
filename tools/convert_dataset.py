"""把纯文本对话 jsonl 转换成"带时间 / 可选记忆块"的训练格式。

用法：
  python tools/convert_dataset.py --input data/raw.jsonl --output data/exports/train.jsonl
  python tools/convert_dataset.py --input data/raw.jsonl --output data/exports/train.jsonl --memory data/exports/memories.json

规则：
- system 原样保留
- 每条 user 前面加 "现在时间：HH:MM"（同一段对话里时间递增）
- 可选：加 "相关记忆：" 块（从 --memory 给的字符串数组里随机抽 0~2 条）
- assistant 原样保留，不加任何标签
"""
from __future__ import annotations

import argparse
import json
import random
from datetime import datetime, timedelta
from pathlib import Path


def convert(record: dict, rng: random.Random, memories: list[str], add_time: bool, style: str = "runtime", nickname: str = "用户甲") -> dict:
    messages = record.get("messages") or []
    clock = datetime(2026, 11, 17, 13, 30) + timedelta(minutes=rng.randint(0, 120))
    out = []
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content") or ""
        if role == "user":
            if style == "runtime":
                content = f"[{clock.strftime('%H:%M')}] {nickname}：{content}"
                clock += timedelta(minutes=rng.randint(1, 6))
            else:
                blocks = []
                if add_time:
                    blocks.append(f"现在时间：{clock.strftime('%H:%M')}")
                    clock += timedelta(minutes=rng.randint(1, 6))
                if memories:
                    picked = rng.sample(memories, k=min(len(memories), rng.choice([0, 0, 1, 2])))
                    if picked:
                        blocks.append("相关记忆：\n" + "\n".join(f"- {m}" for m in picked))
                blocks.append(content)
                content = "\n\n".join(blocks)
        elif role == "assistant":
            clock += timedelta(minutes=1)
        out.append({"role": role, "content": content})
    return {"messages": out}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--memory", default="")
    ap.add_argument("--no-time", action="store_true")
    ap.add_argument("--style", choices=["runtime", "plain"], default="runtime")
    ap.add_argument("--nickname", default="用户甲")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()

    rng = random.Random(args.seed)
    memories = json.loads(Path(args.memory).read_text("utf-8")) if args.memory else []
    src = Path(args.input)
    dst = Path(args.output)
    dst.parent.mkdir(parents=True, exist_ok=True)

    total = 0
    with src.open("r", encoding="utf-8") as fh, dst.open("w", encoding="utf-8") as out:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            out.write(json.dumps(convert(record, rng, memories, not args.no_time, args.style, args.nickname), ensure_ascii=False) + "\n")
            total += 1
    print(f"转换完成：{total} 条 -> {dst}")


if __name__ == "__main__":
    main()
