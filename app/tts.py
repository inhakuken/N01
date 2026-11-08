"""tts.py — 把她的字变成声音。

她自己决定要不要“说”出来：正文里带 `[语音]` 就说明这一句是用声音发的，
engine 把这几个字摘掉，把剩下的文字丢进这里合成，网页和 QQ 各自去用。

两个 provider：

    qwen3        本地 Faster Qwen3-TTS（默认 127.0.0.1:9881）
                 端到端模型，语调和情绪是它自己生成的，克隆只换音色

配置全在 config.json 的 tts_* 里，改字不用碰代码。
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from .media import find_ffmpeg
from .paths import BASE as PROJECT

# 「[语音]」这三个字从正文里拿掉；真正的摘除在 stickers.MarkerFilter 里
VOICE_MARK = "[语音]"

# 她台词里的动作、颜文字、emoji，念出来会很怪 —— 合成前先清掉
_PAREN = re.compile(r"[（(][^）)]{0,24}[）)]")
_CJK = re.compile(r"[\u4e00-\u9fff]")
_EMOJI = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]")
_MULTI = re.compile(r"[，,]{2,}")
_MARK = re.compile(r"\[(?:表情|收藏)[:：][^\[\]\n]{0,80}\]")


def enabled(cfg: dict) -> bool:
    return bool(cfg.get("tts_enabled"))


def provider(cfg: dict) -> str:
    return str(cfg.get("tts_provider") or "qwen3").strip()


def _max_chars(cfg: dict) -> int:
    try:
        return max(10, int(cfg.get("tts_max_chars") or 120))
    except (TypeError, ValueError):
        return 120


def _speed(cfg: dict) -> float:
    try:
        return min(2.0, max(0.5, float(cfg.get("tts_speed") or 1.0)))
    except (TypeError, ValueError):
        return 1.0


def speakable(text: str, cfg: dict | None = None) -> str:
    """清成“能念的句子”：去动作、去颜文字、去 emoji，破折号换逗号。"""
    s = str(text or "")
    s = s.replace(VOICE_MARK, " ")
    s = _MARK.sub("", s)                 # 防御：万一标记没被过滤掉
    s = s.replace("——", "，").replace("—", "，")

    # 括号里的都是动作/颜文字，念出来很怪，整段去掉
    s = _PAREN.sub("", s)
    s = _EMOJI.sub("", s)
    s = re.sub(r"[「」『』]", "", s)
    s = re.sub(r"[…\.]{2,}", "…", s)
    s = re.sub(r"[！!]{2,}", "！", s)
    s = _MULTI.sub("，", s)
    s = re.sub(r"\s+", " ", s).strip(" ，,、")

    limit = _max_chars(cfg or {})
    if len(s) > limit:
        cut = s[:limit]
        for sep in ("。", "！", "？", "，", "…"):
            k = cut.rfind(sep)
            if k >= limit // 2:
                cut = cut[:k + 1]
                break
        s = cut
    return s


# ---------------------------------------------------------------- HTTP

def _post(url: str, payload: dict, headers: dict, timeout: int = 90) -> bytes:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _ref_path(cfg: dict, root: Path | None = None) -> str:
    """参考音频是**项目资源**：相对路径一律按项目根目录解，不跟 store 走。"""
    raw = str(cfg.get("tts_ref_audio") or "").strip()
    if not raw:
        return ""
    p = Path(raw)
    if not p.is_absolute():
        p = (Path(PROJECT) / p).resolve()
    return str(p).replace("\\", "/")


def _synth_qwen3(text: str, cfg: dict, root: Path | None = None) -> bytes:
    base = str(cfg.get("tts_qwen_url") or "http://127.0.0.1:9881").rstrip("/")
    payload = {
        "text": text,
        "ref_audio": _ref_path(cfg, root),
        "ref_text": str(cfg.get("tts_ref_text") or cfg.get("tts_prompt_text") or ""),
        "language": str(cfg.get("tts_language") or "Chinese"),
    }
    return _post(base + "/tts", payload, {}, timeout=180)


def _dashscope_key(cfg: dict) -> str:
    return str(cfg.get("tts_api_key") or cfg.get("omni_api_key")
               or cfg.get("call_api_key") or "").strip()


def _synth_dashscope(text: str, cfg: dict, root: Path | None = None) -> bytes:
    """云端 TTS：qwen-audio-3.1-tts-flash，支持复刻音色。

    复刻音色（qwen-audio-3.1-tts-flash-xxx-...）必须在**业务空间域名**上用
    SpeechSynthesizer 接口合成；omni 那套 qwen-omni-vc-* 音色这个模型不认。
    """
    key = _dashscope_key(cfg)
    if not key:
        raise RuntimeError("缺少 DashScope API key")
    ws = str(cfg.get("call_workspace_id") or "").strip()
    host = str(cfg.get("call_asr_host") or "cn-beijing.maas.aliyuncs.com").strip()
    if not ws:
        raise RuntimeError("缺少 call_workspace_id")
    model = str(cfg.get("tts_model") or "qwen-audio-3.1-tts-flash")
    voice = str(cfg.get("tts_voice") or "longanhuan_v3.1")
    url = f"https://{ws}.{host}/api/v1/services/audio/tts/SpeechSynthesizer"
    payload = {
        "model": model,
        "input": {"text": text, "voice": voice,
                  "format": "wav", "sample_rate": 24000},
    }
    raw = _post(url, payload, {"Authorization": f"Bearer {key}"}, timeout=120)
    data = json.loads(raw.decode("utf-8", "replace"))
    audio_url = ((data.get("output") or {}).get("audio") or {}).get("url") or ""
    if not audio_url:
        raise RuntimeError(f"没拿到音频地址：{str(data)[:200]}")
    with urllib.request.urlopen(audio_url, timeout=120) as r:
        return r.read()


def _to_mp3(data: bytes, out: Path) -> bool:
    """wav/mp3 都转成 mp3，网页和 QQ 都省流量。没有 ffmpeg 就原样落地。"""
    ff = find_ffmpeg()
    if not ff:
        return False
    tmp = out.with_suffix(out.suffix + ".raw")
    tmp.write_bytes(data)
    try:
        subprocess.run([ff, "-y", "-i", str(tmp), "-vn", "-ar", "32000",
                        "-ac", "1", "-b:a", "96k", str(out)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=60)
        return out.exists() and out.stat().st_size > 0
    finally:
        tmp.unlink(missing_ok=True)


def _voice_dir(base: Path) -> Path:
    d = base / "data" / "voice" / time.strftime("%Y-%m")
    d.mkdir(parents=True, exist_ok=True)
    return d


def speak(text: str, cfg: dict, base: Path) -> Path | None:
    """合成一句话，返回音频文件路径；失败返回 None（这一轮就只发文字）。"""
    said = speakable(text, cfg)
    if not said:
        return None

    prov = provider(cfg)
    tag = hashlib.md5(
        f"{prov}|{cfg.get('tts_voice') or cfg.get('tts_ref_audio')}|"
        f"{_speed(cfg)}|{said}".encode("utf-8")
    ).hexdigest()[:16]
    out = _voice_dir(base) / f"{tag}.mp3"
    if out.exists() and out.stat().st_size > 0:
        return out                       # 同一句话说过，直接用

    try:
        if prov == "dashscope":
            data = _synth_dashscope(said, cfg, base)
        else:
            data = _synth_qwen3(said, cfg, base)
        if not data:
            raise RuntimeError("空音频")
        if not _to_mp3(data, out):
            out.write_bytes(data)    # 没有 ffmpeg：原样存
        if out.exists() and out.stat().st_size > 0:
            return out
        raise RuntimeError("写文件失败")
    except Exception as e:           # noqa: BLE001
        print(f"[tts] 合成失败：{type(e).__name__}: {e}", flush=True)
        out.unlink(missing_ok=True)
        return None


def status(cfg: dict) -> dict:
    return {
        "enabled": enabled(cfg),
        "provider": provider(cfg),
        "has_key": bool(_dashscope_key(cfg)),
        "workspace": str(cfg.get("call_workspace_id") or ""),
        "voice": str(cfg.get("tts_voice") or ""),
        "has_ref": bool(str(cfg.get("tts_ref_audio") or "").strip()),
        "max_chars": _max_chars(cfg),
    }


class VoiceEvent(str):
    """她发了一条语音。内容是个空串（不污染正文），身上挂着音频路径。"""

    def __new__(cls, path: str):
        obj = super().__new__(cls, "")
        obj.path = str(path or "")
        return obj
