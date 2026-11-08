# -*- coding: utf-8 -*-
"""pipeline.py — 把四层接起来。

    wav → 8k PCM → 分块推 → ASR 事件流 → 轮次装配 → LLM 流式 → 按句 TTS → wav

这层只做编排，不认识任何具体实现：
ASR / LLM / TTS 都可以从外面注进来。

两种合成模式（`CALL_TTS_DECOUPLE` 开关，默认关）：

    serial       LLM 读一句 → 合成一句 → 再读下一句
                 简单，但合成期间不读流，且全部合成完才交付音频

    decoupled    LLM 读一句 → 丢给 TTS 队列（立即返回）
                 TTS worker 独立合成，做完一段立刻交给播放
                 首声只取决于第一句，不取决于最后一句

当前 TTS 服务是串行的（qwen3_server 里有锁），所以解耦不会让两句同时合成，
它让「合成第 2 句」和「播放第 1 句」重叠，并且不阻塞 LLM 读取。
"""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

import numpy as np

from .asr import ASRStream, make_asr
from .audio import chunks, float_to_pcm16, read_wav, resample, write_wav
from .config import CallConfig, system_messages
from .llm import DeepSeekLLM, LLM, SentenceSplitter, Timer
from .tts import Qwen3TTS, TTS
from .turns import assemble

# 播放回调：拿到一段 PCM 就去播，返回 awaitable 也行
AudioSink = Callable[[np.ndarray], "Awaitable[None] | None"]

# 首句超过这个长度就在逗号处切开：第一段音频越短，出声越快
_FIRST_LIMIT = 12


def split_first_sentence(sentence: str) -> list[str]:
    """首句太长就切一刀。

    TTS 是整句合成，句子越长首包越晚。prompt 里已经要求「第一句 ≤ 8 字」，
    但模型不一定听话，这里做硬兜底：超过 12 字就在第一个停顿处切开。
    """
    s = (sentence or "").strip()
    if not s:
        return []
    if len(s) <= _FIRST_LIMIT:
        return [s]
    for sep in ("——", "，", "、", ","):
        i = s.find(sep)
        if 0 < i < len(s) - len(sep):
            cut = i + len(sep)
            return [s[:cut], s[cut:]]
    return [s]


@dataclass
class TurnResult:
    user: str
    reply: str
    audio: np.ndarray
    sr: int
    timings: dict = field(default_factory=dict)


def decouple_enabled() -> bool:
    return os.environ.get("CALL_TTS_DECOUPLE", "0").strip().lower() in (
        "1", "true", "yes", "on")


class Pipeline:
    def __init__(self, cfg: CallConfig | None = None,
                 asr: ASRStream | None = None,
                 llm: LLM | None = None,
                 tts: TTS | None = None,
                 asr_kind: str = "aliyun",
                 asr_lines: list[str] | None = None,
                 decouple: bool | None = None,
                 prompt_fn=None):
        self.cfg = cfg or CallConfig.load()
        self.asr = asr or make_asr(asr_kind, self.cfg.asr, asr_lines)
        self.llm = llm or DeepSeekLLM(self.cfg.llm)
        self.tts = tts or Qwen3TTS(self.cfg.tts)
        self.decouple = decouple_enabled() if decouple is None else decouple
        self.prompt_fn = prompt_fn          # 给了就用主界面的拼装，否则用本地规则
        self.history: list[dict] = []
        self._system = system_messages(self.cfg)

    # ---------------------------------------------------------------- 一轮

    async def respond(self, user_text: str,
                      on_audio: AudioSink | None = None) -> TurnResult:
        """一句话 → 她的回复。

        on_audio 给了就边合成边回吐（真打电话时往 RTP 写）；
        不给就把整段音频收在 TurnResult 里（文件测试用）。
        """
        t = Timer()
        if self.prompt_fn is not None:
            messages = self.prompt_fn(user_text, self.history)
        else:
            messages = (self._system + self.history[-20:]
                        + [{"role": "user", "content": user_text}])

        if self.decouple:
            reply, audio, said = await self._turn_decoupled(messages, t, on_audio)
        else:
            reply, audio, said = await self._turn_serial(messages, t, on_audio)
        t.mark("done")

        self.history.append({"role": "user", "content": user_text})
        self.history.append({"role": "assistant", "content": reply})
        self.history = self.history[-40:]

        timings = t.report()
        timings["tts"] = getattr(self.tts, "name", "?")
        timings["mode"] = "decoupled" if self.decouple else "serial"
        timings["audio_s"] = round(audio.size / self.tts.sr, 2) if audio.size else 0.0
        if audio.size and timings["done"]:
            timings["x_real"] = round(audio.size / self.tts.sr
                                      / (timings["done"] / 1000), 2)
        return TurnResult(user_text, reply, audio, self.tts.sr, timings)

    # ---------------------------------------------------------------- 串行

    async def _turn_serial(self, messages: list[dict], t: Timer,
                           on_audio: AudioSink | None = None):
        loop = asyncio.get_running_loop()
        deltas, errors, _ = self._start_llm(messages, loop)

        splitter = SentenceSplitter()
        pieces: list[np.ndarray] = []
        said: list[str] = []
        first = True

        async def deliver(wav: np.ndarray) -> None:
            if on_audio is not None:
                r = on_audio(wav)
                if asyncio.iscoroutine(r):
                    await r

        while True:
            delta = await deltas.get()
            if delta is None:
                break
            if first:
                t.mark("llm_ttft")
                first = False
            for sentence in splitter.push(delta):
                batch = split_first_sentence(sentence) if not said else [sentence]
                for piece in batch:
                    if not said:
                        t.mark("first_sentence")
                    wav = await asyncio.to_thread(self.tts.speak, piece)
                    if not pieces:
                        t.mark("tts_first")
                    pieces.append(wav)
                    said.append(piece)
                    await deliver(wav)          # 串行也交付，只是交付得晚

        if errors:
            raise errors[0]

        tail = splitter.flush()
        if tail:
            wav = await asyncio.to_thread(self.tts.speak, tail)
            if not pieces:
                t.mark("tts_first")
            pieces.append(wav)
            said.append(tail)
            await deliver(wav)

        audio = np.concatenate(pieces) if pieces else np.zeros(0, dtype=np.float32)
        return "".join(said).strip(), audio, said

    # ---------------------------------------------------------------- 解耦

    async def _turn_decoupled(self, messages: list[dict], t: Timer,
                              on_audio: AudioSink | None):
        loop = asyncio.get_running_loop()
        deltas, errors, _ = self._start_llm(messages, loop)

        tts_q: asyncio.Queue[str | None] = asyncio.Queue()
        audio_q: asyncio.Queue[np.ndarray | None] = asyncio.Queue()
        splitter = SentenceSplitter()
        pieces: list[np.ndarray] = []
        said: list[str] = []

        async def tts_worker() -> None:
            """只做一件事：拿句子，合成，交付。不等播放。"""
            try:
                while True:
                    sentence = await tts_q.get()
                    if sentence is None:
                        return
                    wav = await asyncio.to_thread(self.tts.speak, sentence)
                    await audio_q.put(wav)
            except Exception as e:                       # noqa: BLE001
                errors.append(e)
            finally:
                await audio_q.put(None)

        async def feed() -> None:
            """只做一件事：读 LLM 流，切句，投递。合成多慢都不等。"""
            first = True
            while True:
                delta = await deltas.get()
                if delta is None:
                    break
                if first:
                    t.mark("llm_ttft")
                    first = False
                for sentence in splitter.push(delta):
                    batch = split_first_sentence(sentence) if not said else [sentence]
                    for piece in batch:
                        if not said:
                            t.mark("first_sentence")
                        said.append(piece)
                        await tts_q.put(piece)
            tail = splitter.flush()
            if tail:
                said.append(tail)
                await tts_q.put(tail)
            await tts_q.put(None)

        async def drain() -> None:
            """只做一件事：音频一到就交给播放。"""
            first = True
            while True:
                wav = await audio_q.get()
                if wav is None:
                    return
                if first:
                    t.mark("tts_first")
                    first = False
                pieces.append(wav)
                if on_audio is not None:
                    r = on_audio(wav)
                    if asyncio.iscoroutine(r):
                        await r

        worker = asyncio.create_task(tts_worker())
        await asyncio.gather(feed(), drain())
        await worker                          # 让 finally 里的错误处理跑完

        if errors:
            raise errors[0]

        audio = np.concatenate(pieces) if pieces else np.zeros(0, dtype=np.float32)
        return "".join(said).strip(), audio, said

    # ---------------------------------------------------------------- 共用

    def _start_llm(self, messages: list[dict], loop: asyncio.AbstractEventLoop):
        """LLM 是阻塞的，丢线程里跑，delta 通过线程安全队列回流。"""
        deltas: asyncio.Queue = asyncio.Queue()
        errors: list[Exception] = []

        def worker() -> None:
            try:
                self.llm.stream(
                    messages,
                    on_delta=lambda d: loop.call_soon_threadsafe(
                        deltas.put_nowait, d))
            except Exception as e:                       # noqa: BLE001
                errors.append(e)
            finally:
                loop.call_soon_threadsafe(deltas.put_nowait, None)

        task = asyncio.create_task(asyncio.to_thread(worker))
        return deltas, errors, task

    # ---------------------------------------------------------------- 整段文件

    async def _feed(self, parts: list[bytes], pace: bool, chunk_ms: int) -> None:
        for p in parts:
            await self.asr.push(p)
            if pace:
                await asyncio.sleep(chunk_ms / 1000.0)
        await self.asr.finish()

    async def run_file(self, wav_path: str, out_path: str | None = None,
                       pace: bool = True, max_turns: int = 99,
                       verbose: bool = True) -> list[TurnResult]:
        x, sr = read_wav(wav_path)
        sr_asr = self.cfg.asr.sample_rate
        x = resample(x, sr, sr_asr)
        parts = chunks(float_to_pcm16(x), self.cfg.asr.chunk_ms, sr_asr)

        if verbose:
            print(f"[in] {x.size / sr_asr:.1f}s @{sr_asr}Hz → {len(parts)} 块")

        results: list[TurnResult] = []
        async with self.asr:
            feeder = asyncio.create_task(
                self._feed(parts, pace and getattr(self.asr, "name", "") != "mock",
                           self.cfg.asr.chunk_ms))
            try:
                async for turn in assemble(self.asr.events(), self.cfg.debounce_ms):
                    if verbose:
                        print(f"[turn] 用户：{turn.text}")
                    t0 = time.monotonic()
                    r = await self.respond(turn.text)
                    r.timings["turn_ms"] = round((time.monotonic() - t0) * 1000, 1)
                    results.append(r)
                    if verbose:
                        print(f"        回复：{r.reply}")
                        print(f"        耗时：{r.timings}")
                    if len(results) >= max_turns:
                        break
            finally:
                feeder.cancel()

        if out_path and results:
            sr_out = results[0].sr
            gap = np.zeros(int(sr_out * 0.35), dtype=np.float32)
            merged: list[np.ndarray] = []
            for r in results:
                merged.append(r.audio)
                merged.append(gap)
            write_wav(out_path, np.concatenate(merged), sr_out)
            if verbose:
                print(f"[out] → {out_path}")
        return results
