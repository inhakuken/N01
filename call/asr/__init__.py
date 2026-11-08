# -*- coding: utf-8 -*-
"""asr — 流式识别层。

对外只有两样：ASRStream 协议 + make_asr 工厂。
"""

from __future__ import annotations

from ..config import ASRConfig
from .base import ASRStream
from .mock import MockASR

__all__ = ["ASRStream", "MockASR", "make_asr"]


def make_asr(kind: str = "aliyun", cfg: ASRConfig | None = None,
             lines: list[str] | None = None) -> ASRStream:
    """按名字造一个识别器。

    aliyun  真识别（要 key + workspace_id）
    mock    假识别（测试用，不需要账号）
    """
    kind = (kind or "aliyun").lower()
    if kind == "mock":
        return MockASR(lines)
    if kind == "aliyun":
        from .aliyun import AliyunASR       # 延迟导入：没装 websockets 也能用 mock
        return AliyunASR(cfg or ASRConfig())
    raise ValueError(f"不认识的 ASR 后端：{kind}（可选 aliyun / mock）")
