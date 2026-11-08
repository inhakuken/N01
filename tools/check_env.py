# -*- coding: utf-8 -*-
"""check_env.py — 换电脑/换环境之后先跑这个。

    python tools/check_env.py

逐项检查：Python、ffmpeg、密钥、语音服务、参考音频、SILK、磁盘。
缺什么会直接说该怎么办。全部通过 = 可以跑。
"""

from __future__ import annotations

import json
import shutil
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

OK, BAD, WARN = "✅", "❌", "⚠️"
problems: list[str] = []


def say(mark: str, title: str, detail: str = "") -> None:
    print(f"{mark}  {title}" + (f"  —— {detail}" if detail else ""))


def check_python() -> None:
    v = sys.version_info
    if v >= (3, 10):
        say(OK, f"Python {v.major}.{v.minor}.{v.micro}")
    else:
        say(BAD, f"Python {v.major}.{v.minor} 太旧", "要 3.10 以上")
        problems.append("python")


def check_ffmpeg() -> None:
    ff = shutil.which("ffmpeg")
    if ff:
        say(OK, "ffmpeg", ff)
    else:
        say(BAD, "找不到 ffmpeg", "装一个，或者把 ffmpeg.exe 放进 PATH")
        problems.append("ffmpeg")


def check_config() -> dict:
    p = ROOT / "config.json"
    if not p.exists():
        say(BAD, "没有 config.json", "跑一次 run.py 会生成，再在网页里填 key")
        problems.append("config")
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception as e:
        say(BAD, "config.json 读不了", str(e)[:60])
        problems.append("config")
        return {}
    say(OK, "config.json", f"{len(d)} 项")
    return d


def check_keys(cfg: dict) -> None:
    key = str(cfg.get("api_key") or "").strip()
    if key:
        say(OK, "对话模型 key", f"{key[:6]}…")
    else:
        models = cfg.get("models") or []
        has = any(str(m.get("api_key") or "").strip() for m in models
                  if isinstance(m, dict))
        if has:
            say(OK, "对话模型 key（在 models 里）")
        else:
            say(BAD, "没有对话模型的 key", "网页设置里填一次")
            problems.append("llm-key")

    omni = str(cfg.get("omni_api_key") or "").strip()
    say(OK if omni else WARN, "看图/听音频的 key（Qwen）",
        "已配置" if omni else "没配也不影响打字聊天，只是图片视频没描述")


def check_history() -> None:
    log = ROOT / "data" / "chatlog"
    if not log.exists():
        say(WARN, "没有聊天记录", "新环境正常，聊几句就有了")
        return
    n = sum(1 for f in log.glob("*.jsonl") for _ in f.open(encoding="utf-8"))
    say(OK, "聊天记录", f"{n} 行")


def check_stickers() -> None:
    folder = ROOT / "stickers"
    man = folder / "stickers.json"
    if not man.exists():
        say(WARN, "没有表情包库", "从旧电脑把 stickers/ 整个拷过来")
        return
    try:
        d = json.loads(man.read_text(encoding="utf-8"))
    except Exception:
        d = {}
    miss = [k for k, v in d.items()
            if not (folder / str(v.get("file") or "")).is_file()]
    if miss:
        say(WARN, "表情包有缺文件", f"{len(miss)} 张找不到")
    else:
        say(OK, "表情包", f"{len(d)} 张")


def check_tts(cfg: dict) -> None:
    if not cfg.get("tts_enabled"):
        say(WARN, "语音没开", "要用的话把 tts_enabled 设成 true")
        return
    home = cfg.get("tts_qwen_home") or "tts/qwen3"
    hp = Path(home)
    hp = hp if hp.is_absolute() else ROOT / hp
    if not (hp / "python").exists():
        say(BAD, "找不到本地语音环境", f"{hp}（要把整个 tts/ 拷过来）")
        problems.append("tts")
        return
    say(OK, "Qwen3-TTS", str(hp.relative_to(ROOT)))
    model = cfg.get("tts_qwen_model") or "checkpoints/qwen3tts-1.7b-base"
    mp = Path(model)
    mp = mp if mp.is_absolute() else hp / mp
    if mp.exists():
        gb = sum(f.stat().st_size for f in mp.rglob("*") if f.is_file()) / 1024**3
        say(OK, "语音模型", f"{mp.name}（{gb:.1f} GB）")
    else:
        say(BAD, "找不到语音模型", str(mp))
        problems.append("tts-model")
    ref = str(cfg.get("tts_ref_audio") or "")
    if ref:
        rp = Path(ref)
        rp = rp if rp.is_absolute() else ROOT / rp
        say(OK if rp.exists() else BAD, "音色参考",
            rp.name if rp.exists() else str(rp))
        if not rp.exists():
            problems.append("tts-ref")
    else:
        say(BAD, "没配 tts_ref_audio")
        problems.append("tts-ref")
    if not str(cfg.get("tts_ref_text") or "").strip():
        say(WARN, "没配 tts_ref_text", "参考音频的原话，不给的话音色会飘")
    port = int(cfg.get("tts_qwen_port") or 9881)
    s = socket.socket()
    s.settimeout(0.5)
    up = False
    try:
        s.connect(("127.0.0.1", port))
        up = True
    except Exception:
        up = False
    finally:
        s.close()
    say(OK if up else WARN, f"语音服务 127.0.0.1:{port}",
        "在跑" if up else "还没起（run.py 启动时会自己拉起来）")


def check_silk() -> None:
    vendor = ROOT / "qqbot" / "vendor"
    if not vendor.exists():
        say(WARN, "没有 qqbot/vendor", "QQ 发语音需要它（pysilk）")
        return
    sys.path.insert(0, str(vendor))
    try:
        import pysilk  # noqa: F401
        say(OK, "SILK 编解码（QQ 语音）")
    except Exception as e:
        say(BAD, "SILK 用不了", f"{type(e).__name__}：非 Windows 要重装 silk-python")
        problems.append("silk")


def check_gpu() -> None:
    smi = shutil.which("nvidia-smi")
    if not smi:
        say(WARN, "没检测到 N 卡", "GPT-SoVITS 会退回 CPU，很慢（一句十几秒）")
        return
    import subprocess
    try:
        out = subprocess.run([smi, "--query-gpu=name,memory.total",
                              "--format=csv,noheader"],
                             capture_output=True, text=True, timeout=10)
        say(OK, "显卡", (out.stdout or "").strip()[:60])
    except Exception:
        say(WARN, "nvidia-smi 调不动")


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    print(f"检查目录：{ROOT}\n")
    check_python()
    check_ffmpeg()
    check_gpu()
    cfg = check_config()
    if cfg:
        check_keys(cfg)
        check_history()
        check_stickers()
        check_silk()
        check_tts(cfg)
    print()
    if problems:
        print(f"{BAD} 有 {len(problems)} 项要处理：{', '.join(problems)}")
        return 1
    print(f"{OK} 全部通过，可以跑。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
