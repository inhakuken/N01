"""Fernet 加密配置与本地密钥管理。

- data/.secret.key：Fernet 主密钥（首次生成）
- data/config.enc：加密后的 JSON 配置
- data/console.token：控制台访问令牌（持久化，不随重启变化）
"""
from __future__ import annotations

import copy
import json
import os
import secrets
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

DEFAULT_CONFIG: dict[str, Any] = {
    "llm": {
        # 只剩 OpenAI 兼容（百炼 / DeepSeek / 中转站都走这条）
        "provider": "openai",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen3.8-max",
        "api_key": "",
        "proxy": "",
        "temperature": 0.82,
        "max_output_tokens": 1024,
        "reasoning_effort": None,  # 百炼不允许它和 thinking_budget 同时传，用 budget 控思考强度
        # 原样并入请求体。thinking_budget=64 是"微思考"：思考会走 thought chunk，
        # max_output_tokens 要大于它（llm_router 里有兜底抬升）。
        "extra_body": {
            "top_p": 0.85,
            "presence_penalty": 0.65,
            "enable_thinking": False,
        },
        # 记忆用到的两把额外 key（以前只存在于 config.enc 里，界面上看不到）
        "embedding_model": "qwen3-vl-embedding",  # 百炼多模态向量，图文同一空间，1024 维
        "embedding_api_key": "",   # 向量嵌入
        "rerank_model": "qwen3-vl-rerank",  # 重排模型（文本/图片/视频同批）
        # 单个角色换模型：{ "<角色id>": {provider, base_url, model, api_key, ...} }
        # 只覆盖写了的字段，其余沿用上面这份全局配置
        "characters": {},
    },
    "memory": {
        "provider": "",
        "base_url": "",
        "model": "",
        "api_key": "",
        "temperature": 0.2,
        "max_output_tokens": 1024,
        "reasoning_effort": "low",
        "extra_body": {},
        # 每轮召回拼几条、预算多少（越小越快、越省 token，但可能漏记忆）
        "recall_max_items": 3,
        "recall_budget_tokens": 450,
        "recall_max_chars": 80,
        "recall_min_rel": 0.45,   # 相关度低于这个值的直接丢（宁缺勿滥）
        "rerank_top": 60,        # 进重排的候选上限（实测 20~60 条耗时一样）
        "l2_max_active": 100,    # L2 活跃记忆硬上限
        "l2_max_items": 2,       # L2 单次召回条数
        "l2_min_rel": 0.8,       # L2 相关度阈值（qwen3-vl-rerank 实测无关分约 0.45~0.5）
        "l2_context_turns": 2,   # L2 重排带的当天对话轮数
        # 记忆注入开关：recall = 每轮语义召回块（含召回图），old_prompt = 长期记忆快照塞进 system
        "recall_enabled": True,
        "old_prompt_enabled": True,
        # 主观刻板印象：每日 04:00 按 user 增量提炼，写进该用户的静态记忆快照
        "stereotype_enabled": True,
        "stereotype_min_turns": 10,   # 游标之后至少攒够多少轮才触发一次更新
        # 每日离线精炼：单独用旗舰模型 + 大输出/思考预算，不跟打分/改写抢 256 token
        "consolidate": {
            "provider": "openai",
            "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "model": "qwen4-max",
            "temperature": 0.3,
            "max_output_tokens": 16384,  # 输出上限（含思考 token），基本不截断
            "reasoning_effort": None,    # 百炼下用 thinking_budget 控思考，不开 effort
            "extra_body": {
                "enable_thinking": True,
                "thinking_budget": 8192,  # 深度思考预算
            },
        },
    },
    "qq": {
        # enabled 是总开关；下面 app_id/app_secret/sandbox 是"默认 bot"，
        # 只在 qq.bots 里没有对应角色时兜底（老版本配置迁移用）。
        "enabled": False,
        "app_id": "",
        "app_secret": "",
        "sandbox": False,
        # 一角色一 bot：{ "<角色id>": {enabled, app_id, app_secret, sandbox} }
        # 一个角色只连一个 QQ 机器人，网关按这个表逐个建立。
        "bots": {},
        "input_notify_enabled": True,
        "input_notify_counts": True,
        "passive_window_seconds": 285,
    },
    "tts": {
        "enabled": False,
        "api_key": "",
        "minimax_api_key": "",  # 留空则复用 llm.api_key（同一个 MiniMax 账号）
        "model": "speech-2.8-hd",
        "voice": "XiaoKong",
        "speed": 1.0,
    },
    "call": {
        # 网页电话：浏览器 ⇄ 本服务 ⇄ 百炼 realtime
        "model": "qwen3.5-omni-plus-realtime",
        "voice": "Tina",
        "character_id": "1",      # 用哪个角色的电话人设：prompts/call_<id>.md
        "mode": "vad",            # vad=免提全双工 / ptt=按住说话（页面可覆盖）
        # 原样深合并进 session.update.session：协议参数都在这里，随便加
        "session": {
            "modalities": ["text", "audio"],
            "audio": {
                "input": {"format": {"type": "pcm", "sample_rate": 16000}},
                "output": {"format": {"type": "pcm", "sample_rate": 24000}},
            },
            "input_audio_transcription": {"model": "qwen3-asr-flash-realtime"},
            "turn_detection": {
                "type": "server_vad",
                "threshold": 0.5,
                "prefix_padding_ms": 300,
                "silence_duration_ms": 600,
                "create_response": True,
                "interrupt_response": True,
            },
            "temperature": 0.8,
            "top_p": 0.9,
            "max_response_output_tokens": 512,
        },
        # 原样深合并进 response.create.response（每轮生成时的参数）
        "response": {"modalities": ["text", "audio"]},
    },
    "server": {"host": "127.0.0.1", "port": 0},
    "limits": {
        "inbound_per_minute": 20,
        "input_debounce_ms": 1200,
        "reply_max_bubbles": 3,
        "media_keep_days": 90,
        "max_attachments_in_context": 3,
        "max_recalled_images": -1,  # 召回命中图片时给模型看几张：0=关，负数=不限
        "context_warn_tokens": 200000,
    },
}


def _deep_merge(base: dict, patch: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (patch or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


class ConfigStore:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.key_path = self.data_dir / ".secret.key"
        self.enc_path = self.data_dir / "config.enc"
        self.token_path = self.data_dir / "console.token"
        self.pid_path = self.data_dir / "app.pid"
        self._fernet = Fernet(self._load_or_create_key())
        self._data: dict[str, Any] | None = None

    # ---------------- 密钥 ----------------
    def _load_or_create_key(self) -> bytes:
        if self.key_path.exists():
            raw = self.key_path.read_bytes().strip()
            if raw:
                return raw
        key = Fernet.generate_key()
        self.key_path.write_bytes(key)
        try:
            os.chmod(self.key_path, 0o600)
        except OSError:
            pass
        return key

    def console_token(self) -> str:
        if self.token_path.exists():
            token = self.token_path.read_text(encoding="utf-8").strip()
            if token:
                return token
        token = secrets.token_urlsafe(24)
        self.token_path.write_text(token, encoding="utf-8")
        try:
            os.chmod(self.token_path, 0o600)
        except OSError:
            pass
        return token

    # ---------------- 配置 ----------------
    def load(self) -> dict[str, Any]:
        if self._data is not None:
            return self._data
        if not self.enc_path.exists():
            self._data = copy.deepcopy(DEFAULT_CONFIG)
            self.save(self._data)
            return self._data
        try:
            plain = self._fernet.decrypt(self.enc_path.read_bytes())
            stored = json.loads(plain.decode("utf-8"))
        except (InvalidToken, json.JSONDecodeError, UnicodeDecodeError) as exc:
            # 不再静默回退到默认配置：那会让模型、采样参数、Key 在一夜之间换掉，
            # 而且没人知道。这里直接把问题甩给人，文件原样保留，方便恢复。
            raise RuntimeError(
                f"配置解密失败：{self.enc_path}（{type(exc).__name__}）。"
                f"多半是 {self.key_path} 换了或文件损坏。"
                f"确认要用默认配置的话，把 {self.enc_path.name} 改名或删掉再重启。"
            ) from exc
        self._data = _deep_merge(DEFAULT_CONFIG, stored)
        return self._data

    def save(self, cfg: dict[str, Any]) -> dict[str, Any]:
        merged = _deep_merge(DEFAULT_CONFIG, cfg or {})
        payload = json.dumps(merged, ensure_ascii=False, indent=2).encode("utf-8")
        tmp = self.enc_path.with_suffix(".tmp")
        tmp.write_bytes(self._fernet.encrypt(payload))
        os.replace(tmp, self.enc_path)
        self._data = merged
        return merged

    def get(self) -> dict[str, Any]:
        return self.load()

    # 脱敏视图（给 Web 设置页）
    def public_view(self) -> dict[str, Any]:
        cfg = copy.deepcopy(self.load())
        for section, field in (
            ("llm", "api_key"),
            ("llm", "embedding_api_key"),
            ("memory", "api_key"),
            ("tts", "api_key"),
            ("tts", "minimax_api_key"),
            ("qq", "app_secret"),
                ):
            value = cfg.get(section, {}).get(field) or ""
            cfg[section][field] = ("*" * 8 + value[-4:]) if value else ""
        # 每个角色的 bot 凭据也按同样的规则脱敏
        for bot in (cfg.get("qq", {}).get("bots") or {}).values():
            if isinstance(bot, dict):
                secret = bot.get("app_secret") or ""
                bot["app_secret"] = ("*" * 8 + secret[-4:]) if secret else ""
        # 单角色模型覆盖里的 api_key 同样脱敏
        for over in (cfg.get("llm", {}).get("characters") or {}).values():
            if isinstance(over, dict):
                key = over.get("api_key") or ""
                over["api_key"] = ("*" * 8 + key[-4:]) if key else ""
        return cfg








