# -*- coding: utf-8 -*-
"""cli.py — 文件驱动的冒烟测试，不需要麦克风也不需要电话。

    python -m call.cli --wav ..\\qwen3_test.wav --asr mock --out out.wav
    python -m call.cli --wav ..\\qwen3_test.wav --asr aliyun

--asr mock 不需要任何账号；--asr aliyun 需要 config.json 里配好
call_api_key 和 call_workspace_id。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from .asr import make_asr
from .config import CallConfig
from .pipeline import Pipeline


def _parse(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser("call.cli", description="VAD? 不，端点交给服务端")
    ap.add_argument("--wav", required=True, help="输入音频（任意采样率，会转 8k）")
    ap.add_argument("--out", default="", help="输出 wav")
    ap.add_argument("--asr", default="mock", choices=["aliyun", "mock"])
    ap.add_argument("--mock-lines", default="", help="mock 台词，用 | 分隔")
    ap.add_argument("--fast", action="store_true", help="不按实时速度推流")
    ap.add_argument("--debounce", type=int, default=0, help="轮尾防抖 ms")
    ap.add_argument("--max-turns", type=int, default=3)
    ap.add_argument("--json", default="", help="逐轮结果写成 json")
    ap.add_argument("--check", action="store_true", help="只检查配置，不跑")
    ap.add_argument("--decouple", action="store_true",
                    help="TTS 合成与播放解耦（也可设 CALL_TTS_DECOUPLE=1）")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:                                    # noqa: BLE001
        pass

    args = _parse(argv)
    cfg = CallConfig.load()
    if args.debounce:
        cfg.debounce_ms = args.debounce

    lines = [s for s in args.mock_lines.split("|") if s] or None
    try:
        asr = make_asr(args.asr, cfg.asr, lines)
    except Exception as e:                               # noqa: BLE001
        print(f"× {e}", file=sys.stderr)
        return 2

    print(f"[cfg] asr={args.asr} llm={cfg.llm.model} tts={cfg.tts.url} "
          f"debounce={cfg.debounce_ms}ms")
    print(f"[asr] model={cfg.asr.model} sr={cfg.asr.sample_rate} "
          f"silence={cfg.asr.max_sentence_silence}ms")
    if args.asr == "aliyun":
        print(f"[asr] url={cfg.asr.url}")
        try:
            cfg.asr.check()
        except ValueError as e:
            print(f"× {e}", file=sys.stderr)
            return 2

    pipe = Pipeline(cfg, asr=asr, decouple=True if args.decouple else None)
    print(f"[mode] {'decoupled' if pipe.decouple else 'serial'}")
    health = getattr(pipe.tts, "health", lambda: {"ok": True})()
    print(f"[tts] {health}")
    if not health.get("ok"):
        print("× TTS 服务没起来（N01/tts/qwen3_server.py）", file=sys.stderr)
        return 2
    if args.check:
        return 0

    try:
        results = asyncio.run(pipe.run_file(
            args.wav,
            args.out or None,
            pace=not args.fast,
            max_turns=args.max_turns,
        ))
    except KeyboardInterrupt:
        return 130
    except Exception as e:                               # noqa: BLE001
        print(f"× {type(e).__name__}: {e}", file=sys.stderr)
        return 1

    if args.json:
        Path(args.json).write_text(json.dumps(
            [{"user": r.user, "reply": r.reply, "timings": r.timings}
             for r in results], ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[json] → {args.json}")

    if not results:
        print("× 一轮都没切出来：检查音频，或把 --debounce 调小")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
