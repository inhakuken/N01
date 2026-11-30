# -*- coding: utf-8 -*-
"""角色级主模型覆盖的保存 / 清除 / 缓存回归。

验证前端“关闭独立模型后保存 llm:{}”会让后端：
- 删除 llm.characters.<cid>
- 丢弃 AppCtx._char_llms 里的角色客户端
- GET /characters 返回的 effective_model 回到全局
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.api.routes import _set_char_llm, _with_llm  # noqa: E402
from app.main import AppCtx  # noqa: E402

FAILS: list[str] = []


def check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  [ok] {msg}")
    else:
        print(f"  [FAIL] {msg}")
        FAILS.append(msg)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ac_charllm_"))
    ctx = AppCtx(tmp)
    try:
        cid = "1"
        char = {"id": cid, "name": "角色A"}

        changed = _set_char_llm(ctx, cid, {
            "model": "role-model",
            "base_url": "https://role.example/v1",
            "reasoning_effort": "low",
            "max_output_tokens": 2048,
        })
        check(changed is True, "写入角色独立模型返回 changed=True")
        over = (ctx.config.load().get("llm") or {}).get("characters", {}).get(cid) or {}
        check(over.get("model") == "role-model", "llm.characters.1 已写入")
        view = _with_llm(char, ctx)["llm"]
        check(view["configured"] is True, "GET 视图 configured=True")
        check(view["model"] == "role-model", "GET 视图 model 为独立模型")
        check(view["global_model"] == (ctx.config.load()["llm"]["model"]),
              "GET 视图带 global_model")
        check(view["effective_model"] == "role-model", "effective_model 为角色模型")

        client = ctx.llm_for(cid)
        check(ctx._char_llms.get(cid) is client, "角色 LLMClient 已缓存")

        changed = _set_char_llm(ctx, cid, {})
        check(changed is True, "关闭独立模型（llm:{}）返回 changed=True")
        over = (ctx.config.load().get("llm") or {}).get("characters", {}) or {}
        check(cid not in over, "llm.characters.1 已删除")
        check(cid not in ctx._char_llms, "角色 LLMClient 缓存已清除")
        view = _with_llm(char, ctx)["llm"]
        check(view["configured"] is False, "GET 视图 configured=False")
        check(view["effective_model"] == ctx.config.load()["llm"]["model"],
              "effective_model 回到全局")

        _set_char_llm(ctx, cid, {"model": "again"})
        ctx.llm_for(cid)
        changed = _set_char_llm(ctx, cid, None)
        check(changed is True, "显式 llm:null 也可清除")
        check(cid not in (ctx.config.load().get("llm") or {}).get("characters", {}),
              "llm:null 后覆盖已删除")
        check(cid not in ctx._char_llms, "llm:null 后缓存已清除")

        _set_char_llm(ctx, cid, {"model": "x"})
        changed = _set_char_llm(ctx, cid, {"reset": True})
        check(changed is True, "llm:{reset:true} 兼容清除")
        check(cid not in (ctx.config.load().get("llm") or {}).get("characters", {}),
              "reset 后覆盖已删除")
    finally:
        ctx.memory.close_all()
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 60)
    if FAILS:
        print(f"FAILED: {len(FAILS)} 项")
        for item in FAILS:
            print(" -", item)
        return 1
    print("ALL OK：角色模型覆盖写入 / 视图字段 / 关闭清除 / 缓存失效 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
