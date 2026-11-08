# -*- coding: utf-8 -*-
"""config.py — 从 N01/config.json 读，环境变量可覆盖。

不新造配置文件：key、人设、TTS 端口本来就在那儿，
多一份就会漂。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

N01_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = N01_ROOT / "config.json"


def _raw() -> dict:
    try:
        # utf-8-sig：Windows 上用 PowerShell 写过的文件常带 BOM，
        # 用 utf-8 读会直接 json 解析失败，然后被当成"配置是空的"。
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
    except Exception:                                    # noqa: BLE001
        return {}


def _first(raw: dict, *keys: str) -> str:
    for k in keys:
        v = str(raw.get(k) or "").strip()
        if v:
            return v
    return ""


def _abs(p: str) -> str:
    """相对路径按 N01 根目录解析。"""
    if not p:
        return ""
    path = Path(p)
    return str(path if path.is_absolute() else (N01_ROOT / path))


@dataclass
class ASRConfig:
    """阿里 fun-asr-flash-8k-realtime 的连接参数。"""

    api_key: str = ""
    workspace_id: str = ""
    host: str = "cn-beijing.maas.aliyuncs.com"
    model: str = "fun-asr-flash-8k-realtime"
    sample_rate: int = 8000            # 8k 模型只认 8000
    language: str = "zh"               # 8k 模型只支持中文
    max_sentence_silence: int = 1300   # 服务端 VAD 断句，200~6000
    heartbeat: bool = True             # 不开会被静音超时踢掉
    speech_noise_threshold: float | None = None
    chunk_ms: int = 100

    @property
    def url(self) -> str:
        if self.workspace_id:
            return f"wss://{self.workspace_id}.{self.host}/api-ws/v1/inference"
        # 老域名，能用但不推荐
        return "wss://dashscope.aliyuncs.com/api-ws/v1/inference"

    def check(self) -> None:
        if not self.api_key:
            raise ValueError(
                "缺少 ASR api_key。\n"
                "在 N01/config.json 里填 call_api_key（或 omni_api_key），"
                "或设环境变量 ALIYUN_API_KEY。"
            )
        if not self.workspace_id:
            raise ValueError(
                "缺少 workspace_id。\n"
                "百炼控制台 → 业务空间 → 空间 ID，填进 N01/config.json 的 "
                "call_workspace_id，或设环境变量 ALIYUN_WORKSPACE。"
            )


@dataclass
class LLMConfig:
    api_key: str = ""
    base_url: str = "https://api.deepseek.com"
    model: str = "deepseek-chat"
    temperature: float = 0.9
    max_tokens: int = 200
    timeout: float = 30.0


@dataclass
class TTSConfig:
    url: str = "http://127.0.0.1:9881"
    ref_audio: str = ""
    ref_text: str = ""
    language: str = "Chinese"
    timeout: float = 60.0


@dataclass
class CallConfig:
    asr: ASRConfig = field(default_factory=ASRConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    tts: TTSConfig = field(default_factory=TTSConfig)
    debounce_ms: int = 600             # 最后一句之后等多久算这一轮说完
    persona: str = ""
    # 端到端模式（qwen3.8-omni-flash-realtime）
    voice: str = "Tina"                # 预置音色名，或复刻得到的 qwen-voice-xxxx
    omni_model: str = "qwen3.8-omni-flash-realtime"
    omni_silence_ms: int = 800         # 服务端 VAD 静音阈值
    opening: str = ""                  # 接通后她先说的一句（空 = 不主动开口）

    @classmethod
    def load(cls) -> "CallConfig":
        raw = _raw()
        cfg = cls()

        cfg.asr = ASRConfig(
            api_key=os.environ.get("ALIYUN_API_KEY")
            or _first(raw, "call_api_key", "omni_api_key"),
            workspace_id=os.environ.get("ALIYUN_WORKSPACE")
            or _first(raw, "call_workspace_id", "workspace_id"),
            host=os.environ.get("ALIYUN_ASR_HOST") or "cn-beijing.maas.aliyuncs.com",
            max_sentence_silence=int(
                os.environ.get("CALL_SENTENCE_SILENCE")
                or raw.get("call_max_sentence_silence") or 1300),
        )

        cfg.llm = LLMConfig(
            api_key=os.environ.get("DEEPSEEK_API_KEY") or _first(raw, "api_key"),
            base_url=os.environ.get("DEEPSEEK_BASE_URL")
            or _first(raw, "base_url") or "https://api.deepseek.com",
            model=os.environ.get("DEEPSEEK_MODEL")
            or _first(raw, "model") or "deepseek-chat",
            temperature=float(raw.get("temperature") or 0.9),
            max_tokens=int(raw.get("max_tokens") or 200),
        )

        cfg.tts = TTSConfig(
            url=os.environ.get("CALL_TTS_URL")
            or _first(raw, "tts_qwen_url") or "http://127.0.0.1:9881",
            # TTS 服务的工作目录不是 N01，相对路径会找不到——统一转绝对路径
            ref_audio=_abs(_first(raw, "tts_ref_audio")),
            ref_text=_first(raw, "tts_ref_text"),
            language=_first(raw, "tts_language") or "Chinese",
        )

        cfg.debounce_ms = int(os.environ.get("CALL_DEBOUNCE")
                              or raw.get("call_debounce_ms") or 600)
        cfg.persona = _read_persona(_first(raw, "persona_path"))

        cfg.voice = os.environ.get("CALL_VOICE") or _first(raw, "call_voice") or "Tina"
        cfg.omni_model = _first(raw, "call_model") or "qwen3.8-omni-flash-realtime"
        try:
            cfg.omni_silence_ms = int(raw.get("call_silence_ms") or 800)
        except (TypeError, ValueError):
            cfg.omni_silence_ms = 800
        if bool(raw.get("call_opening_enabled", True)):
            cfg.opening = (_first(raw, "call_opening")
                           or "（电话刚接通。你先开口，用很短的一句话打个招呼。）")
        else:
            cfg.opening = ""
        return cfg


def _read_persona(rel: str) -> str:
    if not rel:
        return ""
    p = N01_ROOT / rel
    if not p.exists():
        return ""
    try:
        # 人设太长会拖慢首 token，截前 4000 字
        return p.read_text(encoding="utf-8-sig")[:4000]
    except Exception:                                    # noqa: BLE001
        return ""


def system_messages(cfg: CallConfig) -> list[dict]:
    """固定内容在前，方便命中 DeepSeek 的 prompt 缓存。"""
    parts: list[str] = []
    if cfg.persona.strip():
        parts.append(cfg.persona.strip())
    parts.append(
        "你现在在打电话。规则：\n"
        "1. 第一句必须很短：不超过 8 个字，最好是一个反应（嗯、啊、抱抱、摸摸头）。\n"
        "2. 先接住情绪，再用第二句展开；一次最多两句。\n"
        "3. 口语、短句，不要书面语，不要列表，不要 Markdown。\n"
        "4. 不要每句都反问，允许只说「嗯」。"
    )
    return [{"role": "system", "content": "\n\n".join(parts)}]
