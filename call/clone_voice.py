# -*- coding: utf-8 -*-
"""clone_voice.py — 用自己的录音复刻一个专属音色。

    python -m call.clone_voice data/voice/_ref/orig_19s.wav xiaokong
    python -m call.clone_voice 录音.wav xiaokong --write     # 顺手写进 config.json

成功会打印 `qwen-voice-xxxx`。端到端通话时把它填进 config.json：

    "call_voice": "qwen-voice-xxxx"

录音要求（官方）：
    · WAV(16bit) / MP3 / M4A
    · 10～20 秒最好，最长 60 秒
    · ≥24kHz、单声道、<10MB
    · 至少 3 秒连续清晰朗读，不能有背景音乐 / 噪音 / 别人说话
    · 别用唱歌

注意：`target_model` 必须和打电话用的模型一致，否则音色用不上。
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
import urllib.request
from pathlib import Path

N01 = Path(__file__).resolve().parent.parent
CONFIG = N01 / "config.json"

_MIME = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".m4a": "audio/mp4"}


def _cfg() -> dict:
    return json.loads(CONFIG.read_text(encoding="utf-8-sig"))


def _first(raw: dict, *keys: str) -> str:
    for k in keys:
        v = str(raw.get(k) or "").strip()
        if v:
            return v
    return ""


def create_voice(api_key: str, workspace: str, host: str,
                 target_model: str, audio: Path, name: str) -> str:
    mime = _MIME.get(audio.suffix.lower(), "audio/wav")
    data = base64.b64encode(audio.read_bytes()).decode()
    url = f"https://{workspace}.{host}/api/v1/services/audio/tts/customization"
    payload = {
        "model": "qwen-voice-enrollment",
        "parameters": {"voice_clone_mode": "normal"},
        "input": {
            "action": "create",
            "target_model": target_model,
            "preferred_name": name,
            "audio": {"data": f"data:{mime};base64,{data}"},
        },
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}",
                 "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        out = json.loads(r.read().decode("utf-8"))
    voice = (out.get("output") or {}).get("voice")
    if not voice:
        raise RuntimeError(
            f"没拿到 voice：{json.dumps(out, ensure_ascii=False)[:400]}")
    return str(voice)


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:                                   # noqa: BLE001
        pass

    ap = argparse.ArgumentParser("call.clone_voice")
    ap.add_argument("wav", help="录音文件（10–20 秒最好）")
    ap.add_argument("name", help="音色名，英文/数字，比如 xiaokong")
    ap.add_argument("--write", action="store_true", help="把结果写进 config.json")
    ap.add_argument("--target-model", default="",
                    help="登记给哪个模型用（默认取 config 的 call_model；"
                         "给 TTS 用就写 qwen3-tts-flash）")
    ap.add_argument("--write-key", default="call_voice",
                    help="写进 config.json 的哪个字段（默认 call_voice）")
    args = ap.parse_args(argv)

    audio = Path(args.wav)
    if not audio.is_absolute():
        audio = (N01 / audio).resolve()
    if not audio.is_file():
        print(f"× 找不到录音：{audio}", file=sys.stderr)
        return 2
    if audio.stat().st_size > 10 * 1024 * 1024:
        print("× 超过 10MB", file=sys.stderr)
        return 2

    raw = _cfg()
    key = _first(raw, "call_api_key", "omni_api_key")
    workspace = _first(raw, "call_workspace_id", "workspace_id")
    host = _first(raw, "call_asr_host") or "cn-beijing.maas.aliyuncs.com"
    model = args.target_model or _first(raw, "call_model") or "qwen3.8-omni-flash-realtime"

    if not key or not workspace:
        print("× config.json 里缺 call_api_key / call_workspace_id", file=sys.stderr)
        return 2

    print(f"[cfg] workspace={workspace} model={model}")
    print(f"[in ] {audio.name}  {audio.stat().st_size // 1024}KB")
    try:
        voice = create_voice(key, workspace, host, model, audio, args.name)
    except Exception as e:                              # noqa: BLE001
        print(f"× 复刻失败：{type(e).__name__}: {e}", file=sys.stderr)
        return 1

    print(f"\n✓ 音色 id：{voice}\n")
    if args.write:
        import re
        key_name = args.write_key
        text = CONFIG.read_text(encoding="utf-8")
        if f'"{key_name}"' in text:
            text = re.sub(rf'"{key_name}"\s*:\s*"[^"]*"',
                          f'"{key_name}": "{voice}"', text)
        else:
            text = text.replace(
                '"call_model"',
                f'"{key_name}": "{voice}",\n  "call_model"', 1)
        CONFIG.write_text(text, encoding="utf-8")
        print(f"已写入 config.json 的 {key_name} = {voice}")
    else:
        print(f'把它填进 config.json：\n  "{args.write_key}": "{voice}"')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
