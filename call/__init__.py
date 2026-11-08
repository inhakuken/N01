# -*- coding: utf-8 -*-
"""call — 电话链路：流式 ASR → 轮次装配 → LLM → TTS。

分层（每层只依赖下一层的协议，不依赖实现）：

    audio      PCM / 重采样 / wav
    asr/       流式识别客户端（aliyun / mock），实现 ASRStream 协议
    turns      句级事件 → 轮级文本（防抖合并）
    llm        LLM 协议 + DeepSeek 实现 + 按句切分
    tts        TTS 协议 + 本机 Qwen3 实现
    pipeline   把上面四层接起来
    cli        文件驱动的冒烟测试

设计约束：
  · 端点判定交给服务端 VAD（阿里 flash-8k 的 max_sentence_silence）
  · 本地只做「句 → 轮」的防抖，不重复做 VAD
  · 不处理打断，不做并发合成——先把链路跑通
"""

__all__ = ["__version__"]
__version__ = "0.1.0"
