"""记忆召回小评测：人工标注的 12 条查询（8 文本 + 4 图片）。

用法：
    python tools/eval_recall.py

跑的是真实链路（检索式改写 + 多模态重排都开），对象是 char_1 的记忆库。
改 CASES 就能加用例；图片用例的 target 填 "att:<msg_id>"。

注意：n=12，单人标注，且部分查询本身有歧义（比如"晚安"有很多条），
结论只能当趋势看，别当准确率。
"""
import asyncio
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.chat.llm_router import LLMClient  # noqa: E402
from app.config import ConfigStore  # noqa: E402
from app.memory_bridge import MemoryBridge  # noqa: E402
from app.storage import Store  # noqa: E402

STORE = ConfigStore(ROOT / "data")


def cfg_memory() -> dict:
    base = dict(STORE.get().get("llm") or {})
    mem = STORE.get().get("memory") or {}
    for key in ("provider", "base_url", "api_key", "model"):
        if mem.get(key):
            base[key] = mem[key]
    for key in ("temperature", "max_output_tokens", "reasoning_effort"):
        if mem.get(key) not in (None, ""):
            base[key] = mem[key]
    base.setdefault("reasoning_effort", "low")
    base.setdefault("max_output_tokens", 256)
    return base


# (查询, 目标 id, 类型)
CASES = [
    ("你是不是程序做出来的", 126, "text"),
    ("上学好累啊", 114, "text"),
    ("我要把你删掉", 104, "text"),
    ("你自己有没有情绪", 119, "text"),
    ("人类的记忆不也是上下文记录吗", 131, "text"),
    ("你会不会也遗忘", 132, "text"),
    ("晚安啦", 140, "text"),
    ("你记得我给你写记忆系统花了多少心血吗", 135, "text"),
    ("我发你的那张白头发猫耳朵女孩的图", "att:msg_20261123T130443_d7d1", "image"),
    ("那个蓝色双马尾女仆装、面包车上的表情包", "att:msg_20261124T150350_ec3f", "image"),
    ("闭着眼睛笑、戴粉红发饰的小女孩表情包", "att:msg_20261124T153131_eebd", "image"),
    ("白头发紫眼睛、上下两格的那张图", "att:msg_20261124T185848_642a", "image"),
]


async def main():
    llm = LLMClient(lambda: {"llm": cfg_memory()})
    mb = MemoryBridge(Store(ROOT / "data"), STORE.get, llm)
    mem = mb.mem("1")
    print("rerank_enabled:", mem.cfg.rerank_enabled, "| max_items:", mem.cfg.recall_max_items)

    rows = []
    for query, target, kind in CASES:
        t0 = time.perf_counter()
        items = await mem.recall(query, touch=False)
        dt = time.perf_counter() - t0
        ids = [str(it["id"]) for it in items]
        rank = ids.index(str(target)) + 1 if str(target) in ids else None
        rows.append((query, kind, rank, dt, ids))

    print(f"\n{'查询':<34}{'类型':<7}{'命中':<6}{'耗时':<7} 返回的前几条")
    print("-" * 100)
    for query, kind, rank, dt, ids in rows:
        print(f"{query[:32]:<34}{kind:<7}{str(rank or '—'):<6}{dt:<7.2f} {', '.join(i[:14] for i in ids[:5])}")

    for kind in ("text", "image"):
        sub = [r for r in rows if r[1] == kind]
        hit1 = sum(1 for r in sub if r[2] == 1)
        hit5 = sum(1 for r in sub if r[2] and r[2] <= 5)
        mrr = sum(1 / r[2] for r in sub if r[2]) / len(sub)
        print(f"\n[{kind}] n={len(sub)}  hit@1={hit1}/{len(sub)}  hit@5={hit5}/{len(sub)}  MRR={mrr:.3f}")

    all_hit5 = sum(1 for r in rows if r[2] and r[2] <= 5)
    all_mrr = sum(1 / r[2] for r in rows if r[2]) / len(rows)
    print(f"\n[全部] n={len(rows)}  hit@5={all_hit5}/{len(rows)}  MRR={all_mrr:.3f}")
    print(f"平均耗时: {sum(r[3] for r in rows) / len(rows):.2f}s")


if __name__ == "__main__":
    asyncio.run(main())
