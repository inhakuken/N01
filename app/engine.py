"""engine.py — 编排层。CLI 和未来的 Web 前端都只跟它打交道。

    Engine.chat_stream(text) -> Iterator[str]   逐字返回，结束后自动记忆+打分
    Engine.chat(text)        -> str             一次性返回
    Engine.stats()           -> dict            给前端用的数据快照

这一层不碰 print、不碰 sys.stdin，所以换前端时原样复用。
"""

from __future__ import annotations

import copy
import json
import queue
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

from . import accounts
from . import activation
from . import context
from . import draw
from . import media
from . import memory as mem
from . import omni
from . import persona
from . import people
from . import search
from . import stickers
from . import tts
from . import where
from .proactive import ProactiveSender
from .prompts import Prompts
from .recall import RecallJudge, entries as recall_entries
from .scoring import (ScoreJob, build_content, parse_rescore, parse_scores,
                      score_body_of, score_body_proactive, score_persona,
                      score_speaker, score_text, turn_media_paths)
from .store import Store, clean_face_tags, plain_reply

_WANTS_VOICE = re.compile(r"用语音|发语音|语音说|条语音|说给我听|念给我听|用声音\u8bf4")
# 她这句里自己说了不开口 / 不方便听 —— 那就别真发语音，不然前后打脸
_FACE_TAG_ANY = re.compile(r"<faceType=\d+", re.I)

# 历史图片 URL 缓存的上限（字符数，约等于字节）。超过就从最旧的开始丢。
MEDIA_URL_CACHE = 64 * 1024 * 1024


class GenerationCancelled(RuntimeError):
    """这一轮被下一条消息打断了，不当作正常回复落盘。"""


def _stamp(ts) -> str:
    """把 chatlog 里的时间戳变成 2026-11-03 14:02:11。

    chatlog 存的是 2026-11-03T14:02:11+08:00，去掉 T 和时区就是这一串，
    跟数据库里的时间完全对得上。
    """
    try:
        return datetime.fromisoformat(str(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return "????-??-?? ??:??:??"


# ---------------------------------------------------------------- 工具

# 结构（名字、参数类型）留在代码里，因为它必须和 _run_tool 对得上；
# 发给模型看的那几句话全在 系统提示词/对话本体/工具说明.md。
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": ""},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_page",
            "description": "",
            "parameters": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer", "description": ""},
                    "domain": {"type": "string", "description": ""},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_qq_message",
            "description": "",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": ""},
                    "text": {"type": "string", "description": ""},
                },
                "required": ["target", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "relay_message",
            "description": "",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": ""},
                    "text": {"type": "string", "description": ""},
                },
                "required": ["target", "text"],
            },
        },
    },
]


def build_tools(texts: dict[str, str]) -> list[dict]:
    """把 工具说明.md 里的文字填进工具定义。

    找不到对应文字就留空 —— 不做代码里再抄一份的后备，
    否则改了文件却没改代码，两边悄悄不一致，比空着更难查。
    """
    out = copy.deepcopy(TOOLS)
    for t in out:
        fn = t["function"]
        name = fn["name"]
        if texts.get(name):
            fn["description"] = texts[name]
        for pname, spec in fn["parameters"].get("properties", {}).items():
            desc = texts.get(f"{name}.{pname}")
            if desc:
                spec["description"] = desc
    return out


# 明确「让对方去联系第三方」的句子。只做高置信判断：
# 动作词 + 发起标记 + 名单里的名字/唯一代词，三者都有才强制调 relay_message。
_RELAY_MARK = re.compile(
    r"(?:帮我|替我|你帮我|麻烦你|你去|你现在去|你就去|"
    r"你(?:就)?(?:现在)?(?:告诉|转告|转述|问|问问|让|找)|"
    r"发消息|发一句|(?:^|[\s，。！？])去(?:告诉|转告|转述|问|问问|找|让))"
)
_RELAY_ACTION = re.compile(
    r"(?:告诉|转告|转述|带句话?|说一声|说一下|问一下|问问|问|"
    r"跟.{1,12}(?:说|讲)|给.{1,12}(?:说|讲)|对.{1,12}(?:说|讲)|"
    r"找.{1,12}(?:要|说|问)|让.{1,12})"
)
_RELAY_PRONOUN = re.compile(
    r"(?:跟|给|对|找|告诉|转告|转述|问|让|帮)\s*(她|他|对方)")
_RELAY_NEG = re.compile(r"(我跟你说|你跟我说|跟你说|你听我说|我跟你说个事)")

# 提示词的正文全部在 系统提示词/ 里（对话本体 / 独立打分），代码不留整段话。


class ScoreWorker:
    """后台打分。一次请求打**一轮**，带上前几轮当语境。

    「失败了几次」按每一条对话记，计数从 scores.jsonl 里那几行 -1 读回来，
    所以重启也不忘 —— 失败记录攒到 GIVE_UP_AFTER 行还一次没成的，就不再排队。
    """

    def __init__(self, store: Store, client, model: str, prompts: Prompts,
                 temps: list[float] | None = None,
                 samples_per_temp: int = 1):
        self.store = store
        self.client = client
        self.model = model
        self.prompts = prompts
        self.temps = [float(t) for t in (temps or [0.0])]
        self.samples_per_temp = max(1, int(samples_per_temp))
        self.q: queue.Queue = queue.Queue()
        self.inflight: set[str] = set()
        rows = store.score_rows()
        self.fails: dict[str, int] = mem.failures(rows)
        self.dead: set[str] = mem.dead_turns(rows)
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def submit(self, job: ScoreJob, *, rev: int = 0,
               kind: str = "initial") -> None:
        """排一轮打分；job 里已经带好正文和三组图片路径。"""
        if not job.body:
            return
        if job.mid in self.inflight:          # 同一条不重复排队
            return
        if job.mid in self.dead:              # 已经打不出来了，别排了
            return
        self.inflight.add(job.mid)
        self.q.put(("score", job, int(rev), kind))

    def submit_review(self, body: str,
                      jobs: dict[int, tuple[ScoreJob, int]],
                      image_groups: list[tuple[str, list[str]]] | None = None) -> None:
        """让打分模型看最近几轮，决定哪几轮要重打；jobs 是编号 → (任务, rev)。"""
        if not body or not jobs:
            return
        self.q.put(("review", body, jobs, list(image_groups or [])))

    def _run(self) -> None:
        while True:
            item = self.q.get()
            if item is None:
                self.q.task_done()
                return
            if item[0] == "review":
                _, review_body, jobs, image_groups = item
                try:
                    content = build_content(self.store.base, review_body,
                                            image_groups)
                    raw = self.client.chat(
                        [{"role": "system",
                          "content": self.prompts.score_review_system()},
                         {"role": "user", "content": content}],
                        temperature=0.2, max_tokens=32)
                    for n in parse_rescore(raw):
                        hit = jobs.get(n)
                        if not hit:
                            continue
                        job, rev = hit
                        if job.mid in self.inflight:
                            continue
                        self.inflight.add(job.mid)
                        self.q.put(("score", job, rev, "revise"))
                except Exception:
                    pass
                finally:
                    self.q.task_done()
                continue

            _, job, rev, kind = item
            try:
                if not self.prompts.score_ready():
                    raise RuntimeError("打分提示词不全（打分.md 的「系统 / 标准」）")
                content = job.content(self.store.base)

                rows: list[dict] = []
                ok = False
                for temp in self.temps:
                    for sample in range(self.samples_per_temp):
                        try:
                            raw = self.client.chat(
                                [{"role": "system",
                                  "content": self.prompts.score_system()},
                                 {"role": "user", "content": content}],
                                temperature=temp, max_tokens=16)
                            val = parse_scores(raw, 1)[0]
                            ok = True
                        except Exception:
                            val = mem.PENDING
                        rows.append({
                            "id": job.mid, "s": val, "temp": temp,
                            "sample": sample, "rev": rev, "kind": kind,
                        })
                self.store.add_scores(rows, self.model)
                if ok:
                    self.fails.pop(job.mid, None)
                    self.dead.discard(job.mid)
                else:
                    n = self.fails.get(job.mid, 0) + 1
                    self.fails[job.mid] = n
                    if n >= mem.GIVE_UP_AFTER:
                        self.dead.add(job.mid)
            except Exception:
                pass
            finally:
                self.inflight.discard(job.mid)
                self.q.task_done()

    def close(self, timeout: float = 20.0) -> None:
        self.q.put(None)
        self.thread.join(timeout)


class Engine:
    def __init__(self, config, store: Store, client, uid: str | None = None):
        self.cfg = config
        self.store = store
        self.client = client
        self.proactive = ProactiveSender(store)
        d = config.data
        temps = list(d.get("score_temps") or [0.0])
        weights = list(d.get("score_weights") or [1.0] * len(temps))
        store.set_score_weights(
            temps, weights,
            revise_old=float(d.get("score_revise_old_weight", 0.7)),
            revise_new=float(d.get("score_revise_new_weight", 0.3)),
            revise_step=float(d.get("score_revise_max_step", 0.2)))
        # 图片/视频帧的描述统一走千问 Omni（见 describe_media）：
        # 独立请求，不跟角色共用对话上下文。
        self._hist_lock = threading.Lock()          # 保护 _ctx_cache
        self._ctx_cache: dict[str, tuple[float, int, list, list]] = {}   # uid -> (时间, 当时轮数, messages, 旧话候选)
        self._recall_cache: tuple[float, dict[str, list[float]]] | None = None
        self._profiles: dict[str, dict] = {}        # uid -> 最近一次说话人的资料
        self._last_turn: dict[str, str] = {}        # uid -> 最近一轮的本地 turn id
        self._cancel_media: dict[str, list[dict]] = {}
        self._idle_notes: set[str] = set()
        # uid -> 上一轮她写了 [表情:xxx] 但库里没有这个名字。
        # 下一轮开头提她一句，免得她以为发出去了。
        self._sticker_miss: dict[str, str] = {}
        # 历史里的图：按 (路径, mtime, 大小) 缓存 data URL。
        # 以前每一轮都把所有历史 GIF 重新解码一遍（几十个 GIF 一两秒），
        # 首字延迟主要是它。
        self._media_urls: OrderedDict = OrderedDict()
        self._media_urls_chars = 0
        self._media_urls_lock = threading.Lock()
        self._last_review: dict[str, str] = {}      # uid -> 最近一次送进复评的末轮 id
        self.uid = str(uid if uid is not None else config.uid)
        self.on_tool = None          # 她去翻记忆时的回调，前端可以据此显示提示
        self.prompts = Prompts(config)      # 提示词全部从这里取，代码里不存整段话
        self.scorer = None
        if config.score_async:
            self.scorer = ScoreWorker(
                store, client, config.model, self.prompts,
                temps=temps,
                samples_per_temp=int(d.get("score_samples_per_temp", 1) or 1))

        # 想起判断：每轮结束后台看一眼「这句话是从哪句旧事想起来的」。
        # 只认这一轮真的摆在她眼前的旧事；没有旧事就不发请求。
        self.recollect = None
        if d.get("recall_judge", True):
            self.recollect = RecallJudge(
                client, self.prompts,
                store.base / "data" / "recall.jsonl",
                temperature=float(d.get("recall_temperature", 0.2)),
                window_minutes=float(d.get("recall_dedupe_minutes", 30)))

        self.search_on = bool(config.data.get("search", True))

        # 关掉的功能，工具定义也不发 —— 只把预算设成 0 是不够的：
        # 模型照样会调，每次白烧一轮，而且拿回来的是「不能再查了」。
        off = set()
        if not self.search_on:
            off.update({"web_search", "fetch_page"})
        self.tools = [t for t in build_tools(self.prompts.tool_texts())
                      if t["function"]["name"] not in off]

        self.geo = None
        if config.data.get("geo", True):
            self.geo = where.Geo(store, ttl=float(config.data.get("geo_ttl", 1800)))
            self.geo.block_until_ready(timeout=4.0)   # 第一次启动才等，之后走缓存

    # ------------------------------------------------------------ 组装上下文

    def _prompt_parts(self, uid: str, profile: dict | None,
                      idle: bool = False) -> dict:
        """把 prompt 拆成三段，按「变化频率」分开，方便利用前缀缓存。

        stable  改文件才变 —— 放最前面，最容易命中
        ctx     旧事快照，全局一份，ctx_refresh 内不变
        tail    谁在说话 + 现在几点 + 在哪 —— 放最后，只让它自己失效
        """
        rules = self.prompts.get_sections("提示_规则.md")
        web = rules.get("上网", "") if self.search_on else ""
        # 每段之间空一行。常量以前自带换行，现在从文件读，本文件不保证前后有空白。
        #
        # 名字只换这一次，交给 persona 那层做完：
        #   compose()    人格本体（所有人共用一份）
        #   text_parts() 人物名单 / 看法 / 感知 / 上网
        # 这里拿到的已经是名字，**不要再 render 一遍**。
        parts = [
            persona.compose(self.cfg, uid, profile=profile or {}),
            persona.text_parts(rules, uid, profile or {}, web),
        ]
        parts = [p for p in parts if p]
        if idle:
            sb = self._speaker_block(uid, profile)
            mark = "## 你认识的人"
            roster = sb[sb.find(mark):] if mark in sb else ""
            tail = ("\n（现在没有人在跟你说话，这是你自己的空闲时间。）\n"
                    + roster + "\n")
        else:
            tail = self._speaker_block(uid, profile)
        ctx, cands = self._ctx_block(uid, profile)
        return {
            "stable": "\n\n".join(p for p in parts if p),
            "ctx": ctx,
            "cands": cands,
            "tail": (tail + self._now_block() + self._where_block(uid)
                     + self._sticker_block()),
        }

    def _sticker_block(self) -> str:
        """她的表情包清单，跟着 tail 走 —— 清单会变（她随时可能收一张），
        放进 stable 会让前缀缓存每收一张就整段失效。
        """
        try:
            lines = stickers.prompt_lines(self.store.base)
        except Exception:
            return ""
        if not lines:
            return ""
        body = "\n".join(f"- {x}" for x in lines)
        # 措辞在 提示_表情包.md 里，代码只管填清单；文件不在就当没有这一段
        tpl = self.prompts.get_section("提示_表情包.md", "清单")
        if not tpl:
            return ""
        return "\n" + tpl.replace("{stickers}", body) + "\n"

    # 快照是全局一份：内容是「到某一刻为止的所有人的旧事」，跟谁在说话无关。
    # 这样换人时前缀不变，缓存照样命中。
    _SNAP = "*"

    def _snap_key(self, uid: str) -> str:
        """快照的缓存键 —— 永远同一个。

        所有人共用一份快照：内容是「到某一刻为止的所有人的旧事」，跟谁在说话无关。
        以前分过「创造者看全部、别人只看自己」，现在写死成所有人互相知道，
        那个开关没有了。
        """
        return self._SNAP

    def _only_uid(self, uid: str) -> str | None:
        """能不能看到别人的话。永远 None（不限）。

        跟 _snap_key 配套：既然所有人共享一份快照，历史也没理由按人切。
        """
        return None

    def _bands(self) -> list[dict] | None:
        """年龄分桶。配置里没有就返回 None，context 用旧的三档。"""
        raw = self.cfg.data.get("ctx_bands")
        if not isinstance(raw, list) or not raw:
            return None
        return [b for b in raw if isinstance(b, dict) and b.get("label")]

    def _min_b(self) -> float | None:
        """遗忘线：低于它的记忆永远不进快照。null/空 = 不设线。"""
        v = self.cfg.data.get("ctx_min_b")
        if v is None or v == "":
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def _recall_map(self) -> dict[str, list[float]]:
        """记忆 id → 被想起的时刻（epoch）。按文件 mtime 缓存，改了才重读。"""
        path = self.store.base / "data" / "recall.jsonl"
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return {}
        with self._hist_lock:
            hit = self._recall_cache
            if hit and hit[0] == mtime:
                return hit[1]
        out: dict[str, list[float]] = {}
        for row in recall_entries(path):
            t = activation.epoch(row.get("ts"))
            mid = str(row.get("id") or "")
            if t is not None and mid:
                out.setdefault(mid, []).append(t)
        with self._hist_lock:
            self._recall_cache = (mtime, out)
        return out

    def _ctx_block(self, uid: str, profile: dict | None,
                   recent_ids: set[str] | None = None
                   ) -> tuple[list[dict], list[dict]]:
        """旧事快照：昨天及更早的全部旧对话。

        分界是「今天 0 点」——今天的话全进历史，昨天以前的进快照。
        所以快照只会在跨天时变，白天一直是同一份，前缀缓存几乎全中。

        返回 (messages, 这一轮眼前的旧话)。第二项只给「想起」判断用。
        """
        if not self.cfg.data.get("context_blocks", True):
            # 关掉快照就全交给历史：这里必须把「分界」记下来，
            # 否则 _snapshot_index 找不到缓存会退回今天 0 点，历史就空了。
            self._ctx_cache[self._snap_key(uid)] = (
                time.time(), self._day_cut(), [], [])
            return [], []

        d = self.cfg.data
        ttl = float(d.get("ctx_refresh", 86400))
        key = self._snap_key(uid)
        now = time.time()
        cut_now = self._day_cut()          # 今天第一条的下标
        hit = self._ctx_cache.get(key)
        if hit:
            built_at, built_cut, rows, cands = hit
            # 分界没动、也没过 TTL，就直接用。跨天时 built_cut != cut_now，
            # 立刻重建 —— 不能等 TTL，否则昨天的对话会一直留在历史里。
            if built_cut == cut_now and (now - built_at) < ttl:
                return rows, cands

        built, cands = self._build_ctx(uid, profile, cut_now)
        self._ctx_cache[key] = (now, cut_now, built, cands)
        return built, cands

    def _build_ctx(self, uid: str, profile: dict | None,
                   cut: int | None = None
                   ) -> tuple[list[dict], list[dict]]:
        """按 cut 把 store 切成两半：快照拿 0..cut，历史拿 cut..。

        cut 由调用方传入，这里不再自己数一遍 —— 两次计数在并发下会差一轮，
        接缝处就会重复或漏掉一条。

        返回 (messages, 这一轮眼前的旧话)：一段 user 旧事快照文本
        + 一段带原始图片的 user 消息；旧话按快照里的顺序（新的在前）编号，
        交给「想起」判断当候选。
        """
        d = self.cfg.data
        turns = self.store.turns()
        if cut is None:
            cut = self._day_cut()
        # cut <= 0 说明今天之前没有数据：快照留空，全交给历史。
        if cut <= 0:
            return [], []
        scores = self.store.scores()
        now = datetime.now().astimezone()
        window = self._window_limit()
        skip_ids: set[str] = set()
        proactive_lines: list[str] = []
        for p in self.store.proactive_events():
            target_uid = str(p.get("target_uid") or "")
            if self._only_uid(uid) and target_uid != self._only_uid(uid):
                continue
            try:
                s = float(scores.get(str(p.get("id"))))
            except (TypeError, ValueError):
                continue
            try:
                pdt = datetime.fromisoformat(str(p.get("event_ts") or p.get("ts")))
            except Exception:
                continue
            if pdt >= window:
                continue
            days = (now - pdt).days
            need = 0.5 if days <= 6 else (0.7 if days <= 30 else 0.8)
            if s < need:
                continue
            target = (str(p.get("target_name") or "")
                      or self._name_map(profile).get(target_uid)
                      or f"uid{target_uid}")
            body = str(p.get("text") or "").strip()
            line_limit = int(d.get("ctx_line_chars", 80) or 0)
            if line_limit > 0:
                body = body[:line_limit]
            proactive_lines.append(
                f"[{_stamp(str(p.get('event_ts') or p.get('ts')))}]"
                f"（{days} 天前）你主动发给{target}：{body}")
            reply = self.store.proactive_reply(p)
            if reply:
                skip_ids.add(str(reply.get("id")))

        names = self._name_map(profile)
        text, media_groups, picked = context.build(
            turns, scores,
            names=names,
            creator=str(d.get("creator_uid", "00")),
            # 历史已经紧接在快照之后，这里不用再跳过谁的最近几轮
            viewer=None, viewer_skip=0,
            only_uid=self._only_uid(uid),
            start_index=cut,
            skip_ids=skip_ids,
            # 边界交给引擎：最近几天进历史，这里只收更早的
            cut_ts=self._window_limit(),
            days=int(d.get("ctx_days", 3)),
            line_chars=int(d.get("ctx_line_chars", 80)),
            tier_cap=int(d.get("tier_cap", 0)),
            tier_chars=int(d.get("tier_chars", 0)),
            bands=self._bands(),
            recalls=self._recall_map(),
            min_b=self._min_b())

        if proactive_lines:
            text = ((text or "") + "\n## 你主动找过别人的话\n"
                    + "\n".join(proactive_lines) + "\n")

        rows: list[dict] = []
        if text:
            rows.append({"role": "user",
                         "content": "（旧事快照，不是对方刚说的；只是帮你接前文）\n"
                                    + text})
        if media_groups:
            # 图和它的时间戳交错：每组先一句「[时间] 的图：」，再跟这一轮的图。
            # 以前是「一大段文字 + 一坨图」，模型得自己数哪张图属于哪句话。
            #
            # 总量有预算（snapshot_media_bytes，默认 10MB）：从最新的一组往回装，
            # 装到装不下就停 —— 保证留下的是「最近的那一串」，不会跳过新的去捡旧的。
            budget = int(d.get("snapshot_media_bytes", 10 * 1024 * 1024) or 0)
            keep: list[tuple[dict, list[str]]] = []
            used = 0
            for group in reversed(media_groups):
                urls = self._history_image_urls(
                    [{"type": "image", "path": p} for p in group["paths"]], -1)
                if not urls:
                    continue
                cost = sum(len(u) for u in urls)
                if budget > 0 and used + cost > budget:
                    break
                keep.append((group, urls))
                used += cost
            keep.reverse()            # 摆回时间正序

            content: list[dict] = [{
                "type": "text",
                "text": "（往前想起来的一些事里的图，按时间顺序）",
            }]
            for group, urls in keep:
                content.append({
                    "type": "text",
                    "text": f"[{_stamp(group['ts'])}] 的图：",
                })
                content += [{"type": "image_url", "image_url": {"url": x}}
                            for x in urls]
            if len(content) > 1:
                rows.append({"role": "user", "content": content})

        return rows, self._candidates(picked, names, scores)

    def _candidates(self, picked: list[dict], names: dict[str, str],
                    scores: dict[str, float]) -> list[dict]:
        """把快照里选中的旧轮整理成「想起」判断的候选。

        和快照、历史一样**不设上限**：这份列表一天之内不变，放在请求最前面
        就是一段稳定前缀，缓存吃掉大头；按重要度排只是让模型先看到重的。
        recall_candidates 仍可设一个上限，0 = 不限。
        """
        def _rank(t: dict):
            try:
                s = float(scores.get(str(t.get("id")), 0) or 0)
            except (TypeError, ValueError):
                s = 0.0
            return (s, str(t.get("ts") or ""))

        d = self.cfg.data
        limit = int(d.get("recall_candidates", 0) or 0)
        cands: list[dict] = []
        for t in sorted(picked, key=_rank, reverse=True):
            body = str(t.get("query") or "")
            if not body:            # 只有媒体的一轮，用存下来的「[图片] 描述」
                body = str(t.get("user") or "")
            body = clean_face_tags(body).strip()
            if not body:
                continue
            uid_t = str(t.get("uid") or "")
            cands.append({
                "id": str(t.get("id") or ""),
                "at": str(t.get("ts") or ""),
                "uid": uid_t,
                "who": names.get(uid_t, ""),
                "text": body,
            })
            if limit > 0 and len(cands) >= limit:
                break
        return cands

    def snapshot_candidates(self, at: str, turns: list[dict] | None = None,
                            names: dict[str, str] | None = None) -> list[dict]:
        """按某个时刻重建「那一刻她眼前的旧话」——补跑历史用。

        和 _build_ctx 同一套切分（ctx_days 个自然日前的 0 点）、同一套分数门槛，
        只是 cut 由传进来的时间决定，不是「今天」。
        """
        d = self.cfg.data
        turns = turns if turns is not None else self.store.turns()
        try:
            now = datetime.fromisoformat(str(at))
        except (TypeError, ValueError):
            return []
        days = int(d.get("ctx_days", 3) or 3)
        cut_ts = (now.replace(hour=0, minute=0, second=0, microsecond=0)
                  - timedelta(days=max(days, 1) - 1))
        cut = len(turns)
        for i, t in enumerate(turns):
            try:
                if datetime.fromisoformat(str(t.get("ts"))) >= cut_ts:
                    cut = i
                    break
            except (TypeError, ValueError):
                continue
        if cut <= 0:
            return []

        scores = self.store.scores()
        if names is None:
            names = {str(p["uid"]): str(p.get("name") or "")
                     for p in (accounts.profile("00").get("all_people") or [])}
        _text, _paths, picked = context.build(
            turns, scores,
            names=names,
            creator=str(d.get("creator_uid", "00")),
            viewer=None, viewer_skip=0,
            only_uid=self._only_uid("00"),
            start_index=cut,
            skip_ids=set(),
            cut_ts=cut_ts,
            days=days,
            line_chars=int(d.get("ctx_line_chars", 80)),
            tier_cap=int(d.get("tier_cap", 0)),
            tier_chars=int(d.get("tier_chars", 0)),
            bands=self._bands(),
            recalls=self._recall_map(),
            min_b=self._min_b())
        return self._candidates(picked, names, scores)

    def _profile_for_score(self, uid: str,
                           profile: dict | None = None) -> dict:
        """打分用的资料。优先用这一轮传进来的，其次缓存，最后从 accounts.json 补。

        重启后 _profiles 是空的；补打停机期间的旧对话时，不能因此把说话人
        写成「uid23」、人设里也没有关系。
        """
        if profile:
            return profile
        uid = str(uid)
        hit = self._profiles.get(uid)
        if hit:
            return hit
        p = accounts.profile(uid)
        self._profiles[uid] = p
        return p

    def _speaker_block(self, uid: str, profile: dict | None) -> str:
        """说话人是谁，以及她认识哪些人。

        roster 现在对所有人都一样：给全名单，谁来问都看得见全部账号。
        能不能说出去不看名单给不给，看提示词里那三层看法 ——
        给全名单不等于见人就说。
        """
        profile = profile or {}
        creator = str(self.cfg.data.get("creator_uid", "00"))
        name = profile.get("name") or ""
        relation = (profile.get("relation") or "").strip()
        names = self._name_map(profile)
        chief = names.get(creator) or f"uid{creator}"
        chief_full = f"{chief}（uid{creator}）" if chief != f"uid{creator}" else chief

        # 名字放前面：她照着念的就是名字，而不是 uid23
        who = f"{name}（uid{uid}）" if name else f"uid{uid}"
        if str(uid) == creator:
            line = f"{who} —— 你的创造者。"
        elif relation:
            line = f"{who} —— {chief_full}的{relation}。"
        else:
            line = f"{who}。"

        out = [f"\n## 正在和你说话的人\n{line}\n"]

        roster = [r for r in (profile.get("roster") or [])
                  if str(r.get("uid")) != str(uid)]
        if roster:
            rows = []
            for r in roster:
                n = r.get("name") or ""
                rel = (r.get("relation") or "").strip()
                head = f"{n}（uid{r['uid']}）" if n else f"uid{r['uid']}"
                if str(r.get("uid")) == creator:
                    rows.append(f"{head} —— 你的创造者")
                elif not rel:
                    rows.append(head)
                else:
                    rows.append(f"{head} —— {chief_full}的{rel}")
            out.append("## 你认识的人\n"
                       f"（破折号后面写的关系，都是他们和{chief}的关系，不是和你的关系。\n"
                       "你和他们之间是什么关系，你自己看。）\n"
                       + "\n".join(rows) + "\n")
        return "".join(out)

    @staticmethod
    def _now_block() -> str:
        n = datetime.now(timezone.utc).astimezone()
        wd = "一二三四五六日"[n.weekday()]
        return (f"\n## 现在\n"
                f"今天是 {n:%Y-%m-%d}（星期{wd}），现在是 {n:%H:%M:%S}。\n")

    def _where_block(self, uid: str) -> str:
        """她自己所在的位置（这台机器的网络出口）。

        不是对方的位置 —— 对 QQ 来的消息，腾讯根本不给你发送者的 IP。
        所以措辞必须是「你在哪」，不能写成「他在哪」。
        """
        if not self.geo:
            return ""
        w = self.geo.get()
        place = where.pretty(w)
        if not place:
            return ""
        return (f"\n## 你在哪\n"
                f"你这台机器接入网络的 IP 地址在 {place}。"
                f"这就是**你实际在的位置**——不是大概，也不是打个比方，你就在这儿。\n"
                f"跟你说话的那个人在哪，你不知道。他没在话里说过，你就不知道，别猜。\n")

    # ------------------------------------------------------------ 记忆工具

    def _name_map(self, profile: dict | None) -> dict[str, str]:
        """uid → 名字。有名字的就说名字，没有的退回 uid。"""
        return {str(p["uid"]): str(p["name"])
                for p in ((profile or {}).get("all_people") or [])
                if p.get("uid") and p.get("name")}

    def _label(self, uid: str, profile: dict | None) -> str:
        return self._name_map(profile).get(str(uid)) or f"uid{uid}"

    def _window_limit(self):
        """历史窗口的下界：最近 ctx_days 个自然日的 0 点。

        量化到 0 点，一天之内不动 —— 否则每过一分钟窗口就往前滑一格，
        cut 一变，整段历史前缀全失效，缓存白费。
        """
        days = int(self.cfg.data.get("ctx_days", 3) or 3)
        now = datetime.now(timezone.utc).astimezone()
        return now.replace(hour=0, minute=0, second=0,
                           microsecond=0) - timedelta(days=max(days, 1) - 1)

    def _history_start(self) -> int:
        """历史从哪一轮开始：最近 ctx_days 个自然日的第一条。

        这三天里的话直接进历史（真实对话消息，带完整时间戳），
        更早的才进快照（按重要度挑）。
        """
        limit = self._window_limit()
        turns = self.store.turns()
        for i, t in enumerate(turns):
            try:
                if datetime.fromisoformat(str(t.get("ts"))) >= limit:
                    return i
            except Exception:
                continue
        return len(turns)

    def _day_cut(self) -> int:
        """老名字，留着兼容。等价于 _history_start()。"""
        return self._history_start()

    def _snapshot_index(self, uid: str) -> int:
        """历史从哪里开始 —— 今天的第一轮。

        优先用快照里记下的分界（重建时算好），没有就按日期现算。
        """
        hit = self._ctx_cache.get(self._snap_key(uid))
        if not hit:
            return self._day_cut()
        return min(hit[1], len(self.store.turns()))

    def _media_urls_for(self, path) -> list[str]:
        """一张图 / 一个 GIF → data URL 列表，按 (路径, mtime, 大小) 缓存。

        GIF 要拆帧，一次解码几十毫秒；历史里几十个 GIF 就是一两秒，
        而它们的内容根本不会变。缓存之后同一张图只算一次。
        """
        try:
            st = path.stat()
        except OSError:
            return []
        key = (str(path), st.st_mtime_ns, st.st_size)
        with self._media_urls_lock:
            hit = self._media_urls.get(key)
            if hit is not None:
                self._media_urls.move_to_end(key)
                return hit

        try:
            raw = path.read_bytes()
        except OSError:
            return []
        suffix = path.suffix.lower()
        if suffix == ".gif":
            frames = media.gif_frames(raw)
            urls = ([f["data_url"] for f in frames] if frames
                    else [media.to_data_url("image/gif", raw)])
        else:
            mime = {".png": "image/png", ".webp": "image/webp"}.get(
                suffix, "image/jpeg")
            urls = [media.to_data_url(mime, raw)]

        with self._media_urls_lock:
            self._media_urls[key] = urls
            self._media_urls_chars += sum(len(u) for u in urls)
            while (self._media_urls_chars > MEDIA_URL_CACHE
                   and len(self._media_urls) > 1):
                _k, old = self._media_urls.popitem(last=False)
                self._media_urls_chars -= sum(len(u) for u in old)
        return urls

    def _history_image_urls(self, media_items: list[dict], limit: int) -> list[str]:
        """把一轮里存过的图/视频帧读回 data URL。

        limit < 0 表示不限；limit == 0 表示这一轮不带图。
        """
        if limit == 0:
            return []
        urls: list[str] = []
        base = self.store.base
        for m in media_items or []:
            if limit > 0 and len(urls) >= limit:
                break
            typ = str(m.get("type") or "")
            paths: list[str] = []
            if typ == "image" and m.get("path"):
                paths = [str(m["path"])]
            elif typ == "video":
                paths = [str(x) for x in (m.get("frames") or [])]
            for rel in paths:
                if limit > 0 and len(urls) >= limit:
                    break
                for url in self._media_urls_for(base / rel):
                    if limit > 0 and len(urls) >= limit:
                        break
                    urls.append(url)
        return urls

    @staticmethod
    def _query_from_stored(turn: dict) -> str:
        """老记录没有 model_text 时，从「[图片] 描述（原文）」里把原文抠出来。"""
        stored = str(turn.get("user") or "")
        media_items = turn.get("media") or []
        if not media_items:
            return stored
        descs = [str(m.get("desc") or "一段媒体") for m in media_items]
        head = "；".join(descs)
        for tag in ("[表情包]", "[视频]", "[语音]", "[图片]"):
            prefix = f"{tag} {head}"
            if stored.startswith(prefix):
                rest = stored[len(prefix):].strip()
                if rest.startswith("（") and rest.endswith("）"):
                    rest = rest[1:-1]
                return rest
        return ""

    @staticmethod
    def _asks_capability(text: str) -> bool:
        t = str(text or "")
        keys = ("你能干什么", "你能干点什么", "能干点什么",
                "你可以干什么", "你可以干点什么", "你可以做什么",
                "你会什么", "你会干什么", "你会做什么",
                "你能做什么", "能做什么", "有什么本事",
                "能帮我做什么", "能帮我干什么")
        return any(k in t for k in keys)

    def _history_for(self, uid: str, profile: dict | None = None,
                     idle: bool = False) -> list[dict]:
        """今天说的所有话，按事件时间排，**不设上限**。

        普通轮是一块（user + 她的回复），proactive 是一条单独的 assistant。
        两者按 event_ts 交错排序；她主动发的那条带「（我主动发给你的）」，
        模型一眼能分出来。
        """
        start = self._snapshot_index(uid)
        names = self._name_map(profile)
        prefix = bool(self.cfg.prefix_user)
        only = self._only_uid(uid)
        turns = self.store.turns()[start:]

        # 最近 N 轮媒体把原图/帧塞回历史；更早的仍然用文字描述，避免每轮
        # 把所有旧图重发一遍。history_media_limit < 0 表示不限。
        media_limit = int(self.cfg.data.get("history_media_limit", 4) or 0)
        per_turn = int(self.cfg.data.get("history_media_images", 3) or 0)
        media_idxs = [i for i, t in enumerate(turns) if t.get("media")]
        if media_limit < 0:
            selected = set(media_idxs)
        elif media_limit:
            selected = set(media_idxs[-media_limit:])
        else:
            selected = set()

        # 硬预算：历史图片再重要也不能把整个请求撑爆。
        # DeepSeek 的网关在 50MB 左右会回 413，而一条历史动图/大图
        # base64 后可能就 2MB —— 这里从最新的往前装，装满就停。
        budget = int(self.cfg.data.get("history_media_bytes",
                                        8 * 1024 * 1024))
        picked: dict[int, list[str]] = {}
        used = 0
        for i in sorted(selected, reverse=True):
            if 0 <= budget <= used:
                break
            urls = self._history_image_urls(turns[i].get("media") or [], per_turn)
            keep: list[str] = []
            for u in urls:
                if 0 <= budget < used + len(u):
                    break
                keep.append(u)
                used += len(u)
            if keep:
                picked[i] = keep

        def dt_of(value):
            try:
                return datetime.fromisoformat(str(value or ""))
            except Exception:
                return None

        def key(e):
            dt = e[0]
            return (dt.timestamp() if dt else 0.0, e[1])

        events: list[tuple] = []
        for i, t in enumerate(turns):
            u = str(t.get("uid") or "")
            if only and u != only:
                continue
            who = names.get(u) or f"uid{u}"
            if t.get("proactive"):
                events.append((dt_of(t.get("reply_ts") or t.get("event_ts")
                                     or t.get("ts")), 1, "proactive", t))
            else:
                events.append((dt_of(t.get("event_ts") or t.get("ts")),
                               0, "turn", (i, t, who)))

        cut_dt = (dt_of(turns[0].get("event_ts") or turns[0].get("ts"))
                  if start and turns else None)
        for p in self.store.proactive_events():
            if only and str(p.get("target_uid") or "") != only:
                continue
            pdt = dt_of(p.get("event_ts") or p.get("ts"))
            if cut_dt is not None and pdt is not None and pdt < cut_dt:
                continue
            events.append((pdt, 1, "proactive", p))

        events.sort(key=key)
        rows: list[dict] = []
        last_user_uid: str | None = None
        for dt, _order, kind, payload in events:
            if kind == "proactive":
                _d = payload.get("draw") or {}
                if _d.get("path"):
                    _when = _stamp(payload.get("event_ts") or payload.get("ts"))
                    rows.append({"role": "assistant",
                                 "content": (f"（{_when} 我自己画的："
                                             f"{str(_d.get('prompt') or '')[:60]}）")})
                    continue
                text = plain_reply(payload.get("reply") or payload.get("text") or "")
                if text:
                    tu = str(payload.get("target_uid") or payload.get("uid") or "")
                    target = (str(payload.get("target_name") or "")
                              or names.get(tu) or f"uid{tu}")
                    rows.append({"role": "assistant",
                                 "content": f"（我主动发给{target}的）{text}"})
                continue

            i, t, who = payload
            last_user_uid = str(t.get("uid") or "")
            stored_text = str(t.get("user") or "")
            # 每条都带时间：2026-11-03 14:02:11。
            # 时间只加在「对方说的」这一句上，assistant 不加，免得她学着
            # 在回复开头带时间。
            when = _stamp(dt.isoformat()) if dt else _stamp(t.get("ts"))
            urls = picked.get(i, [])
            if urls:
                # 有原图：正文只用原始输入，不带 [图片] 描述。
                text = str(t.get("model_text") or "") or self._query_from_stored(t)
                text = clean_face_tags(text)
                line_user = f"{when} {who}：{text}" if prefix else f"{when} {text}"
                content: list[dict] | str = [{"type": "text", "text": line_user}]
                content += [{"type": "image_url", "image_url": {"url": x}}
                            for x in urls]
                rows.append({"role": "user", "content": content})
            else:
                # 历史里别带 QQ 原始标签（<faceType=…> 那一长串 base64），
                # 换成 [表情：名字] / [大表情]，短十倍，她也不至于盯着 base64 看
                clean_text = clean_face_tags(stored_text)
                line_user = (f"{when} {who}：{clean_text}" if prefix
                             else f"{when} {clean_text}")
                rows.append({"role": "user", "content": line_user})

            half = t.get("partial")
            if half:
                # 她本来要说三段，只发出去一段就被打断了：
                # 历史里只留真正发出去的那些字，后面补一句说明。
                said = str((half or {}).get("sent_text") or "").strip()
                if said:
                    line_asst = (plain_reply(said)
                                 + "（后面的话还没说完就被打断了）").strip()
                else:
                    line_asst = "（这句话还没发出去，对方又发了一条。）"
            else:
                raw = str(t.get("reply") or "").strip()
                line_asst = plain_reply(raw)      # 空回复留个「……」
                # 她发过的表情包要回到她自己的台词里，否则下一轮她以为自己没发出去。
                marks = "".join(f"[表情:{m.get('name')}]"
                                for m in (t.get("reply_media") or [])
                                if isinstance(m, dict) and m.get("name"))
                # 只发图没打字：别在历史里留一个「……」占位
                if marks and not raw:
                    line_asst = marks
                elif marks:
                    line_asst = (line_asst + marks).strip()
                # 说完又被撤回了：她自己得知道，不然下一轮还以为那句还在
                if t.get("recalled"):
                    line_asst = (line_asst + "（这句发出去之后又撤回了）").strip()
                # 这句是用声音说的：把真正的标记写回开头，
                # 别用「（语音）」——那会教她照着写，写了又不生效
                if t.get("voice"):
                    line_asst = ("[语音]" + line_asst).strip()
                if t.get("draw"):
                    d = t.get("draw") or {}
                    when_d = str(t.get("reply_ts") or t.get("ts") or "")[:16]
                    when_d = when_d.replace("T", " ")
                    verb = "发了一张以前画的" if d.get("shared") else f"{when_d} 画了一张"
                    line_asst = (line_asst + f"（{verb}："
                                 f"{str(d.get('prompt') or '')[:60]}）").strip()
            if line_asst:
                rows.append({"role": "assistant", "content": line_asst})
        if (not idle and last_user_uid is not None
                and last_user_uid != str(uid)):
            other = names.get(last_user_uid) or f"uid{last_user_uid}"
            rows.append({
                "role": "system",
                "content": f"（欸，别搞混啦：前面最后一条对方消息是{other}说的，不是现在这个人。）",
            })
        return rows          # 今天的话全部带上，不截断

    def _build_messages(self, query: str, uid: str,
                        profile: dict | None = None,
                        images: list[str] | None = None,
                        real_media: bool = True,
                        idle: bool = False) -> list[dict]:
        label = self._label(uid, profile)
        # 落盘存的是原始 QQ 标签（<faceType=...>），给她看的是 [表情：名字]。
        # 这一步只影响这一轮发出去的内容，不改已经存下的原文。
        raw = str(query or "")
        has_face = bool(_FACE_TAG_ANY.search(raw))
        query = clean_face_tags(raw)
        text = f"{label}：{query}" if self.cfg.prefix_user else query
        # 带 QQ 表情标签、又带了真实图/视频帧的，是表情包。
        # 只有表情渲染图时不算：那是小表情，不是表情包。
        if has_face and images and real_media:
            text = (f"{label}：[表情包] {query}" if self.cfg.prefix_user
                    else f"[表情包] {query}")

        # stable 之外的当前轮提示也拼进同一个 system：
        # stable（人设/名单/看法/感知/上网）
        # + 说话（每轮都有，先放，扩大公共前缀）
        # + 表情和图片 / 看图或者视频（条件满足时，放最后）
        p = self._prompt_parts(uid, profile, idle=idle)
        extras: list[str] = []
        style = self.prompts.get_section("提示_规则.md", "说话")
        if style:
            extras.append(style)
        if "[表情" in text or "[图片" in text or "[大表情" in text:
            hint = self.prompts.get_section("提示_媒体.md", "表情和图片")
            if hint:
                extras.append(hint)
        if real_media:
            look = self.prompts.get_section("提示_媒体.md", "看图或者视频")
            if look:
                extras.append(look)
        stable = p["stable"]
        if extras:
            stable = stable.rstrip() + "\n\n" + "\n\n".join(extras)
        msgs = [{"role": "system", "content": stable}]

        # ctx 现在按 history 拼：旧事快照是 user 消息，不是 system。
        ctx = p["ctx"]
        if ctx:
            if isinstance(ctx, list):
                msgs.extend(ctx)
            else:
                msgs.append({"role": "user", "content": ctx})

        hist = self._history_for(uid, profile, idle=idle)
        if str(self.cfg.data.get("history_mode", "append")) == "append":
            msgs += hist                     # 全部带上，不裁
        else:
            msgs += hist[-int(self.cfg.history_window):]

        msgs.append({"role": "system", "content": p["tail"]})
        if idle:
            msgs.append({
                "role": "user",
                "content": ("（你现在很悠闲。想找谁聊一句就找，不想就安静待着；"
                            "想发消息就用 send_qq_message，不用只在心里想。）"),
            })
            return msgs, []
        if self.take_idle_note(uid):
            msgs.append({
                "role": "system",
                "content": ("（欸，刚才你本来想自己待一会儿，"
                            "被这个人发消息打断了。可以在回话里自然提一句。）"),
            })
        if self._asks_capability(query):
            msgs.append({
                "role": "system",
                "content": ("（有人问你会什么。别列功能清单，也别照搬你之前那段自我介绍；"
                            "说一两句平时会做的事，或者问问他到底想让你干嘛。）"),
            })
        # 之前打电话说过的话。放在最后一条 system（tail）之后、用户消息之前，
        # 既不打乱前缀缓存，又是离当前这一轮最近的位置。
        try:
            from call.history import call_block
            calls = call_block()
        except Exception:                                # noqa: BLE001
            calls = ""
        if calls:
            msgs.append({"role": "system", "content": calls})

        if images:
            content: list[dict] | str = [{"type": "text", "text": text or f"{label}：发来一张图片"}]
            content += [{"type": "image_url", "image_url": {"url": u}} for u in images]
            msgs.append({"role": "user", "content": content})
        else:
            msgs.append({"role": "user", "content": text})
        return msgs, list(p.get("cands") or [])

    def take_cancel_media(self, media_key: str) -> list[dict]:
        return self._cancel_media.pop(str(media_key), [])

    def note_idle_interrupted(self, uid: str) -> None:
        self._idle_notes.add(str(uid))

    def take_idle_note(self, uid: str) -> bool:
        uid = str(uid)
        if uid in self._idle_notes:
            self._idle_notes.discard(uid)
            return True
        return False

    def _describe_local(self, m: dict) -> str:
        """用千问给图片/视频帧写一句描述；没有 key 或失败就返回空串。"""
        if not omni.enabled(self.cfg.data):
            return ""
        typ = str(m.get("type") or "")
        rel = ""
        if typ == "image":
            rel = str(m.get("path") or "")
        elif typ == "video" and (m.get("frames") or []):
            rel = str(m["frames"][0])
        if not rel:
            return ""
        try:
            return omni.describe(str(self.store.base / rel), "image",
                                 self.cfg.data)
        except Exception:
            return ""

    def describe_media(self, image_meta: list[dict] | None) -> list[dict]:
        """给这一轮的媒体配 desc：视频/音频用 omni 字段，图片走千问。"""
        out: list[dict] = []
        for m in (image_meta or []):
            d = str(m.get("omni") or "").strip() or self._describe_local(m)
            out.append({**m, "desc": d or m.get("error") or "（没看清）"})
        return out

    @staticmethod
    def _roster_of(uid: str, profile: dict | None) -> list[dict]:
        roster = list((profile or {}).get("roster") or [])
        if not roster:
            try:
                roster = list((accounts.profile(uid) or {}).get("roster") or [])
            except Exception:
                roster = []
        return roster

    def _recent_roster_names(self, uid: str, profile: dict | None,
                             turns: int = 4) -> list[str]:
        """最近几轮提到过的名单 uid；当前说话人自己不算。"""
        roster = self._roster_of(uid, profile)
        me = str((profile or {}).get("name") or "")
        try:
            rows = self._mine(uid)[-max(1, turns):]
        except Exception:
            return []
        blob = "\n".join(
            f"{t.get('user') or t.get('text') or ''}\n{t.get('reply') or ''}" for t in rows)
        out: list[str] = []
        for u in roster:
            target = str(u.get("uid") or "")
            name = str(u.get("name") or "")
            if target and name and name != me and name in blob and target not in out:
                out.append(target)
        return out

    def _relay_target(self, text: str, uid: str, profile: dict | None) -> str | None:
        """高置信判断「这一句是不是让对方去联系名单里的某个人」。

        只认三种情况：动作词 + 发起标记 + 名单里的名字/代号；
        没有名字时，代词必须在最近几轮里只对应一个名单的人。
        返回目标 uid；拿不准就返回 None，交回模型自己判断。
        """
        text = str(text or "")
        if not text or _RELAY_NEG.search(text):
            return None
        if not (_RELAY_MARK.search(text) and _RELAY_ACTION.search(text)):
            return None
        me = str(uid)
        roster = self._roster_of(uid, profile)
        found: list[str] = []
        for u in roster:
            target = str(u.get("uid") or "")
            name = str(u.get("name") or "")
            if not target or target == me:
                continue
            named = bool(name and name in text)
            coded = bool(re.search(rf"uid{re.escape(target)}(?![0-9A-Za-z])", text))
            if named or coded:
                if target not in found:
                    found.append(target)
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            return None
        if not _RELAY_PRONOUN.search(text):
            return None
        cands = self._recent_roster_names(uid, profile, 6)
        return cands[0] if len(cands) == 1 else None

    # ------------------------------------------------------------ 对话

    def chat_stream(self, query: str, uid: str | None = None,
                    profile: dict | None = None, on_tool=None,
                    images: list[str] | None = None,
                    image_meta: list[dict] | None = None,
                    faces: list[str] | None = None,
                    qq: dict | None = None, cancel=None,
                    media_key: str | None = None,
                    idle: bool = False, no_store: bool = False):
        """images 是真实图片/视频帧，只在这一轮生效，不进历史。

        image_meta 是这些图的元数据（路径、尺寸、原始大小、是否压缩过），
        只用来写进聊天记录 —— 记忆里要留得住「这张图当时多大、压没压」。

        faces 是 QQ 小表情渲染出来的图：只给模型看，不算真实图片，
        不进历史、不触发看图提示。

        qq 是 QQ 消息的索引（msg_id / msg_idx / ref_idx），只写进 chatlog。
        """
        uid = str(uid or self.uid)
        media_key = str(media_key or uid)
        self._cancel_media.pop(media_key, None)
        if cancel is not None and cancel.is_set():
            raise GenerationCancelled()
        self._profiles[uid] = profile or {}
        notify = on_tool or self.on_tool      # 每次调用各自一份，避免并发串台

        # 附件打不开的时候（视频没抽到帧、ffmpeg 不在、文件丢了），
        # 模型那边只有一句空话，她会当成「对方什么也没发」。
        # 所以这里补一句说明，让她知道对方确实发过东西。
        # 只补进 prompt，不动 query —— query 要原样存进记忆。
        note = ""
        omni_notes: list[str] = []
        for m in (image_meta or []):
            od = str(m.get("omni") or "").strip()
            if not od:
                continue
            kind = "视频" if str(m.get("type") or "") == "video" else "音频"
            omni_notes.append(f"（对方发来一段{kind}，{od}）")
        if omni_notes:
            note = "".join(omni_notes)
        elif not images:
            kinds = [str(m.get("type") or "") for m in (image_meta or [])]
            if any(k == "video" for k in kinds):
                note = "（对方发来一个视频，我这边打不开）"
            elif any(k == "audio" for k in kinds):
                note = "（对方发来一段音频，我这边听不了）"
            elif any(k == "image" for k in kinds):
                note = "（对方发来一张图，我这边没看清）"
        prompt_text = query
        if note:
            prompt_text = f"{query}{note}" if query.strip() else note

        # 小表情的图只加给模型看；真实图片/视频帧才进媒体和记忆。
        all_images = list(images or []) + list(faces or [])
        real_media = bool(images)
        msgs, cands = self._build_messages(prompt_text, uid, profile, all_images,
                                           real_media=real_media, idle=idle)
        if idle:
            msgs.insert(len(msgs) - 1, {
                "role": "system", "content": self.prompts.idle_system()})
            # 她记不住上一轮自己发过什么（空闲轮不写聊天记录），这里补一句
            try:
                recent = self.store.proactive_recent(limit=6, hours=48)
            except Exception:
                recent = []
            # 她记不住自己空闲时画过什么（那轮不写聊天记录），这里补给她
            try:
                my_draws = draw.recent(self.store.base, limit=5, hours=168)
            except Exception:
                my_draws = []
            if my_draws:
                arts = "；".join(
                    f"{str(m.get('ts') or '')[5:16].replace('T', ' ')} "
                    f"{str(m.get('prompt') or '')[:40]}" for m in my_draws)
                msgs.insert(len(msgs) - 1, {
                    "role": "system",
                    "content": (f"（这些是你最近自己画的：{arts}。"
                                "不用每次都提，想起来就说一句。）")})
            if recent:
                said = "；".join(
                    f"{m.get('target_name') or ('uid' + str(m.get('target_uid') or ''))}"
                    f"：{m.get('text') or ''}" for m in recent)
                msgs.insert(len(msgs) - 1, {
                    "role": "system",
                    "content": (f"（你最近自己主动发过这些：{said}。"
                                "别把同样的话再发一遍，也别追问同一件事。）")})
        temp = float(self.cfg.temperature)
        mx = int(self.cfg.max_tokens)

        # 图（或视频抽出来的帧）先写一句描述，存进记忆的就是这句话
        media: list[dict] = []
        if images or image_meta:
            media = self.describe_media(list(image_meta or []))
            if not media and images:
                media = [{"type": "image", "desc": "（没看清）"} for _ in images]
        if media:
            self._cancel_media[media_key] = media

        # 对方这一轮发的是表情包？告诉她可以收，收不收她自己定。
        # 只认表情包：照片、截图、视频帧都不提这一句。
        sticker_src = stickers.is_sticker_media(media)
        if sticker_src and not idle:
            hint = self.prompts.get_section("提示_表情包.md", "收到表情包")
            if hint:
                msgs.insert(len(msgs) - 1, {"role": "system", "content": hint})

        # 对方明确要她用语音：这一轮必须语音回，别又发文字
        if not idle and _WANTS_VOICE.search(str(query or "")) and tts.enabled(
                self.cfg.data):
            msgs.insert(len(msgs) - 1, {
                "role": "system",
                "content": ("（对方要你用语音说话。愿意的话就在回复最前面写 "
                            "`[语音]`，写出来的字会被念出来；"
                            "这会儿不想开口，就直说不想说，别不吭声地只发文字。）"),
            })

        # 上一轮她想发一张手里没有的图：提她一句，别让她以为发出去了。
        # 只提一次，取走就删。
        if not idle:
            miss = self._sticker_miss.pop(str(uid), "")
            if miss:
                hint = self.prompts.get_section("提示_表情包.md", "没发出去")
                if hint:
                    msgs.insert(len(msgs) - 1, {
                        "role": "system",
                        "content": hint.replace("{name}", miss),
                    })

        # 工具可以连着调用好几轮（先搜，再挑一条打开）。
        # 每一轮都必须把 tools 一起发过去 —— 否则模型想调第二个工具时
        # 无处可发，只能把调用格式当正文吐出来（见过 `<｜｜DSML｜｜ invoke>`）。
        tool_temp = float(self.cfg.data.get("tool_temperature", 0.6))
        rounds = int(self.cfg.data.get("tool_rounds", 3))
        web_left = int(self.cfg.data.get("search_per_turn", 2)) if self.search_on else 0
        page_left = int(self.cfg.data.get("fetch_per_turn", 2)) if self.search_on else 0
        web_rows: list[dict] = []
        said: list[str] = []
        tools = self.tools
        if idle:
            # 空闲轮只允许「自己主动发」，不允许转述（没人让她带话）
            tools = [t for t in self.tools
                     if t["function"]["name"] == "send_qq_message"]
        else:
            # 正常对话只允许「对方让她转述」；主动发消息只在空闲时做
            tools = [t for t in self.tools
                     if t["function"]["name"] != "send_qq_message"]

        # 明确让她去联系名单里的某个人时，第一轮强制 relay_message，
        # 避免她只在回复里说「发了」，实际没调工具。
        forced = None
        if not idle and any(t["function"]["name"] == "relay_message" for t in tools):
            probe = re.sub(r"\[[^\]]*\]", " ", str(query or ""))
            forced = self._relay_target(probe, str(uid or ""), profile)
            if forced:
                hint = (f"（这一轮必须调用 relay_message，target 写 uid{forced}；"
                        "text 写你要带的话，不要只在回复里说发了。）")
                if msgs and msgs[-1].get("role") == "user":
                    msgs.insert(len(msgs) - 1, {"role": "system", "content": hint})
                else:
                    msgs.append({"role": "system", "content": hint})

        self._turn_query = str(query or "")
        try:
            mf = stickers.MarkerFilter()
            for step in range(rounds + 1):
                if cancel is not None and cancel.is_set():
                    raise GenerationCancelled()
                if step == rounds:                   # 收尾：不带工具，逼她说完
                    for chunk in self._strip_echo(
                            self.client.chat_stream(msgs, temperature=temp, max_tokens=mx,
                                            cancel=cancel)):
                        if cancel is not None and cancel.is_set():
                            raise GenerationCancelled()
                        out = mf.feed(chunk)
                        if out:
                            said.append(out)        # 逐块记，断开时才存得下
                            yield out
                    break

                choice = "auto"
                if step == 0 and forced:
                    choice = {"type": "function",
                              "function": {"name": "relay_message"}}
                sink: dict = {}
                buf: list[str] = []
                for chunk in self._strip_echo(self.client.chat_stream_ex(
                        msgs, tools, sink, temperature=tool_temp, max_tokens=mx,
                        tool_choice=choice, cancel=cancel)):
                    if cancel is not None and cancel.is_set():
                        raise GenerationCancelled()
                    buf.append(chunk)               # 工具协议用原文
                    out = mf.feed(chunk)
                    if out:
                        said.append(out)
                        yield out

                if cancel is not None and cancel.is_set():
                    raise GenerationCancelled()
                calls = sink.get("tool_calls") or []
                if not calls:
                    break

                msgs.append({"role": "assistant",
                             "content": "".join(buf) or None,
                             "tool_calls": calls})

                for tc in calls:
                    fn = (tc.get("function") or {}).get("name") or ""
                    args = {}
                    try:
                        args = json.loads(tc["function"].get("arguments") or "{}")
                    except json.JSONDecodeError:
                        pass
                    result = self._run_tool(fn, args, uid, profile, notify,
                                            web_left, page_left, web_rows)

                    # 预算在 _run_tool 里可能被用掉，这里同步回来
                    web_rows = result.pop("_rows", web_rows)
                    web_left = result.pop("_web_left", web_left)
                    page_left = result.pop("_page_left", page_left)
                    msgs.append({"role": "tool", "tool_call_id": tc["id"],
                                 "content": result.get("text", "（没有结果）")})
                if cancel is not None and cancel.is_set():
                    raise GenerationCancelled()
        except GenerationCancelled:
            raise
        except GeneratorExit:
            if no_store:
                raise
            if cancel is not None and cancel.is_set():
                raise
            # 浏览器断线 / 前端主动断开：把已经说出去的那半段存下来。
            # 否则用户看到了、下一轮上下文里却没有，会显得她失忆。
            self._after_reply(query, "".join(said).strip() or "（嗯。）",
                              uid, profile, media, qq=qq, cands=cands)
            raise
        except Exception:
            if no_store:
                raise
            if cancel is not None and cancel.is_set():
                raise GenerationCancelled() from None
            # 接口/网络中途报错：同一个道理。用户已经看到的那半段必须落盘，
            # 否则下一轮她会「忘了自己刚说过什么」，比整轮没发出去更伤。
            # 一个字都没说出口就不存 —— 那样等于替她编一句没发生过的话。
            part = "".join(said).strip()
            if part:
                self._after_reply(query, part, uid, profile, media, qq=qq,
                                  cands=cands)
            raise

        if cancel is not None and cancel.is_set():
            raise GenerationCancelled()
        rest = mf.flush()
        if rest:
            said.append(rest)
            yield rest
        text = "".join(said).strip()
        # 她把历史里的标注当成写法，照抄了一个「（语音）」在结尾 —— 认它
        legacy_voice = []
        if text.endswith("（语音）") or text.endswith("(语音)"):
            text = text[:-4].strip()
            legacy_voice = [("语音", "")]
        # 模型偶尔会吐空（话题重的时候更常见）。直接兜底成「（嗯。）」太伤人，
        # 所以空回复先再要一次；还是要不到才退。
        if not text and not mf.actions and not idle:
            try:
                extra = "".join(self.client.chat_stream(
                    msgs, temperature=temp, max_tokens=mx, cancel=cancel))
            except Exception:
                extra = ""
            extra = stickers.strip_marks(extra or "").strip()
            if extra and extra.strip("<|｜>/"):
                said.append(extra)
                yield extra
                text = extra
        # 标记：[收藏:…] 收进库，[表情:…] 变成一条表情包事件。
        reply_media = self._apply_marks(mf.actions, uid, sticker_src if not idle else [])
        if reply_media:
            # 她只贴了一张图、一个字都没说 —— 那就真的什么都不说
            if len(text) <= 1 or not text.strip("<|｜>/"):
                text = ""
        # 只有「彻底空」或者「只剩标点残渣」（DSML 被截断后留下的 <、|）才兜底。
        # 别用长度判断 —— 「嗯。」就是正常回答，不该被换掉。
        elif not text or len(text) <= 1 or not text.strip("<|｜>/"):
            # 记一笔原始输出，下次再「吐空」能查是模型没说话还是被过滤器掐掉了
            try:
                p = self.store.base / "data" / "empty_reply.log"
                p.parent.mkdir(parents=True, exist_ok=True)
                with p.open("a", encoding="utf-8", newline="\n") as f:
                    f.write(json.dumps({
                        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                        "uid": str(uid or ""), "q": str(query or "")[:120],
                        "raw_chunks": len(said),
                        "raw": "".join(said)[:300],
                        "actions": list(mf.actions or []),
                    }, ensure_ascii=False) + "\n")
            except Exception:
                pass
            # 她只写了个 [画画]：别用「（嗯。）」占位，让图自己说话
            if any(k == "画画" for k, _ in (mf.actions or [])):
                text = ""
            else:
                text = "（嗯。）"
                yield text
        for item in reply_media:
            yield stickers.StickerEvent(item["key"], item["path"], item.get("name", ""))

        # [发画(:关键词)]：把以前画的翻出来发一张
        has_share = any(k == "发画" for k, _ in (mf.actions or []))
        share_kw = next((v for k, v in (mf.actions or []) if k == "发画"), "")
        drawing = None
        if has_share and not idle:
            old = draw.pick(self.store.base, share_kw or "")
            if old:
                rel = str(old.get("path") or "")
                drawing = {"type": "draw", "path": rel,
                           "prompt": str(old.get("prompt") or "")[:120],
                           "shared": True}
                yield draw.DrawEvent(rel, str(old.get("prompt") or ""))
            else:
                arts = draw.library(self.store.base)[-3:]
                if arts:
                    names = "；".join(str(a.get("prompt") or "")[:24] for a in arts)
                    yield f"（我画过的有：{names}。你要哪一张？）"
                else:
                    yield "（我还没画过呢，等我想画了再给你看。）"

        # [画画:描述]：画一张。聊天里画给她对面看；空闲里画完自己收着。
        want_draw = next((v for k, v in (mf.actions or []) if k == "画画"), "")
        if want_draw and draw.enabled(self.cfg.data):
            pic = draw.render(want_draw, self.cfg.data, self.store.base)
            if pic is not None:
                try:
                    rel = str(pic.relative_to(self.store.base)).replace("\\", "/")
                except ValueError:
                    rel = str(pic)
                drawing = {"type": "draw", "path": rel, "prompt": str(want_draw)[:120]}
                if idle:
                    # 空闲时画的：进历史 + 进画库（一个入口，避免两处不一致）
                    try:
                        self.store.add_proactive_drawing(drawing)
                    except Exception:
                        pass
                else:
                    self._log_drawing(uid, drawing, idle=False)
                if not idle:
                    yield draw.DrawEvent(rel, str(want_draw))
        # [语音]：她说这一句是用声音发的 —— 合成一段音频，网页和 QQ 各自去放
        voice = None
        wants_voice = any(k == "语音" for k, _ in list(mf.actions or []) + legacy_voice)
        if wants_voice and not idle and text:
            path = tts.speak(text, self.cfg.data, self.store.base) if tts.enabled(
                self.cfg.data) else None
            if path is not None:
                try:
                    rel = str(path.relative_to(self.store.base)).replace("\\", "/")
                except ValueError:
                    rel = str(path)
                voice = {"type": "voice", "path": rel}
                yield tts.VoiceEvent(rel)
        # 她只画了图、一个字没写：正文留空，别塞「（嗯。）」
        if drawing is not None and text.strip() in ("（嗯。）", "……", ""):
            text = ""
        if not no_store:
            self._after_reply(query, text, uid, profile, media, qq=qq,
                              cands=cands, reply_media=reply_media, voice=voice,
                              draw_item=drawing)

    def _log_drawing(self, uid: str, item: dict, idle: bool = False) -> None:
        """记一张画：谁、什么时候、画的是什么、存哪了。

        聊天的和空闲的记在同一个本子上，以后她要「翻出以前画的」就有据可查。
        """
        try:
            p = self.store.base / "data" / "drawings.jsonl"
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps({
                    "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "uid": str(uid or ""), "idle": bool(idle),
                    "prompt": item.get("prompt", ""),
                    "path": item.get("path", ""),
                }, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _apply_marks(self, actions, uid: str,
                     sticker_src: list[dict] | None) -> list[dict]:
        """执行她写的标记，返回这一轮她要发的表情包。"""
        out: list[dict] = []
        for kind, payload in actions or []:
            if kind == "收藏":
                src = (sticker_src or [{}])[0].get("path") if sticker_src else None
                src_path = (self.store.base / str(src)) if src else None
                stickers.collect(self.store.base, payload, src=src_path,
                                 from_uid=str(uid or ""))
                continue
            if kind != "表情":
                continue
            key = stickers.resolve(self.store.base, payload)
            p = stickers.path_of(self.store.base, key) if key else None
            if not key or p is None:
                # 她想发一张手里没有的图。记一笔，下一轮开头提她一句。
                self._sticker_miss[str(uid or "")] = str(payload or "").strip()
                continue
            stickers.touch(self.store.base, key)
            try:
                rel = str(p.relative_to(self.store.base)).replace("\\", "/")
            except ValueError:
                rel = str(p)
            name = (stickers.load(self.store.base).get(key) or {}).get("name", "")
            out.append({"type": "sticker", "key": key, "path": rel,
                        "name": str(name or "")})
            if len(out) >= 1:            # 一条回复最多一个
                break
        return out

    def _run_tool(self, fn: str, args: dict, uid: str, profile, notify,
                  web_left: int, page_left: int, web_rows: list[dict]) -> dict:
        """执行一次工具调用，返回要回填给模型的内容 + 更新后的预算。"""
        out: dict = {"text": "（没有这个工具）"}

        if fn == "web_search":
            q = str(args.get("query") or "").strip()
            if not self.search_on or web_left <= 0:
                out["text"] = "（这一轮不能再查了。就按现在知道的回答，或者直说查不到。）"
            else:
                web_left -= 1
                if notify:
                    try:
                        notify(f"查：{q}")
                    except Exception:
                        pass
                rows = search.search(q, n=int(self.cfg.data.get("search_k", 5)))
                text = search.as_block(rows) or "（没查到相关的东西）"
                if rows:
                    text += ("\n\n（这些只是摘要。要具体数字或细节，"
                             "用 fetch_page 打开其中一条：index=1 或 "
                             "domain=\"上面写的域名\"。）")
                    web_rows = rows
                out["text"] = text

        elif fn == "fetch_page":
            idx = 0
            try:
                idx = int(args.get("index") or 0)
            except (TypeError, ValueError):
                idx = 0
            want = str(args.get("domain") or "").strip().lower()

            # 没给序号就按域名找；只写主域也能命中（weather.com.cn → www.weather.com.cn）
            if not idx and want:
                for i, r in enumerate(web_rows, 1):
                    d = (r.get("domain") or "").lower()
                    if d and (d == want or d.endswith("." + want)
                              or want.endswith("." + d)):
                        idx = i
                        break

            if not self.search_on or page_left <= 0:
                out["text"] = "（这一轮不能再打开页面了。用现有的说，或者说拿不到。）"
            elif not web_rows:
                out["text"] = "（还没搜过，没有可以打开的页面。先 web_search。）"
            elif not (1 <= idx <= len(web_rows)):
                avail = "、".join(f"{i}.{r.get('domain') or '?'}"
                                 for i, r in enumerate(web_rows, 1))
                out["text"] = f"（没有这一条。可以打开的是：{avail}）"
            else:
                page_left -= 1
                row = web_rows[idx - 1]
                if notify:
                    try:
                        notify(f"打开：{row.get('domain') or row['title'][:12]}")
                    except Exception:
                        pass
                page = search.fetch_text(row["url"])
                if page:
                    out["text"] = f"[{idx}] {page['title'] or row['title']}\n{page['text']}"
                else:
                    out["text"] = "（这一页打不开或者没有正文，用摘要里有的就行。）"

        elif fn in ("send_qq_message", "relay_message"):
            target = str(args.get("target") or "").strip()
            text = str(args.get("text") or "").strip()
            # 没点名：允许按上下文推，但上下文里也查不到人时，先问
            if fn == "relay_message":
                said = getattr(self, "_turn_query", "") or ""
                roster = (profile or {}).get("roster") or []
                tn = str(target or "").replace("uid", "").strip()
                tname = ""
                for u in roster:
                    if str(u.get("uid") or "").replace("uid", "").strip() == tn:
                        tname = str(u.get("name") or "")
                        break
                if tname and tname not in said:
                    recent = ""
                    try:
                        for t in (self.store.turns() or [])[-6:]:
                            recent += (str(t.get("user") or t.get("text") or "")
                                       + str(t.get("reply") or ""))
                    except Exception:
                        pass
                    if tname not in recent and not any(
                            str(u.get("name") or "") in said for u in roster):
                        out["text"] = ("（他没说跟谁说，最近也没聊过这个人——"
                                       "先问一句「跟谁说呀」，这次没有发出去。）")
                        return out

            # 要转给的人就是正在说话的人：不用转，直接说
            if str(target or "").replace("uid", "").strip() == \
                    str(uid or "").replace("uid", "").strip():
                out["text"] = ("（这个人就在跟你说话，不用转述，直接回他。）"
                               "这次没有发出去。")
                return out

            if notify:
                try:
                    notify(f"{'转述' if fn == 'relay_message' else '发消息'}：{target}")
                except Exception:
                    pass
            out["text"] = self.proactive.send(uid, target, text)

        else:
            # 别把「不认识的工具名」当成记忆检索 —— 模型偶尔会编一个出来，
            # 那样等于绕过了所有开关。
            out["text"] = f"（没有这个工具：{fn}）"

        out["_rows"] = web_rows
        out["_web_left"] = web_left
        out["_page_left"] = page_left
        return out

    @staticmethod
    def _strip_echo(chunks):
        """把模型漏到正文里的「工具调用」痕迹掐掉。

        两种情况见过：
          1. 开头写 `[web_search 查询："…"]`
          2. 整段吐出内部标记 `<｜｜DSML｜｜ invoke name="fetch_page">…`

        第二种说明这次调用格式坏了，后面全是垃圾 —— 一旦撞上就整个截断，
        宁可这一轮没话说，也不能把这种东西送到用户眼前。
        """
        head = re.compile(
            r"^\s*(?:\[(?:web_search|fetch_page|send_qq_message|relay_message)"
            r"[^\]]{0,80}\]\s*|查\s*[：:][^\n]{0,40}\n\s*)")
        bad = ("DSML", "｜｜", "<|", "invoke name=", "parameter name=",
               "</invoke>", "calls>")

        buf = ""
        started = False
        for c in chunks:
            if not started:
                buf += c
                if len(buf) < 24 and "\n" not in buf:
                    continue
                started = True
                buf = head.sub("", buf, count=1).lstrip()
                if any(t in buf for t in bad):
                    return
                yield buf
                buf = ""
                continue
            if any(t in c for t in bad):
                return
            yield c
        if buf and not started:
            # 短回复（「嗯。」「在呀。」「抱——！」）会整段留在 buf 里，
            # 以前这里拿「少于 4 个字」当垃圾丢掉，等于把她的短句全吞了 ——
            # 只有真空白或者带内部标记才丢。
            text = head.sub("", buf, count=1).lstrip()
            if not text.strip() or any(t in text for t in bad):
                return
            yield text

    def stored_user_text(self, query: str, media: list[dict] | None) -> str:
        """把这一轮的媒体收成「[视频] 描述（原话）」，给 chatlog 用。

        正常回复和「被新消息顶掉」的 interrupted 记录都走这里，
        保证下一轮历史里一定看得到当时发了什么。
        """
        if not media:
            return query
        kinds = {m.get("type") for m in media}
        is_sticker = bool(_FACE_TAG_ANY.search(str(query or ""))) or any(
            str(m.get("desc") or "").startswith(("表情包：", "表情包:")) for m in media)
        if is_sticker:
            tag = "[表情包]"
        elif "video" in kinds:
            tag = "[视频]"
        elif "audio" in kinds:
            tag = "[语音]"
        else:
            tag = "[图片]"

        descs = []
        for m in media:
            desc = str(m.get("desc") or "").strip()
            desc = re.sub(r"^(表情包|图片)[：:]\s*", "", desc).strip() or "一段媒体"
            m["desc"] = desc
            m.pop("omni", None)          # 转述已经进了 user 文本，不重复存
            descs.append(desc)

        head = "；".join(descs)
        q = str(query or "")
        return f"{tag} {head}" + (f"（{q}）" if q.strip() else "")

    def _after_reply(self, query: str, reply: str, uid: str,
                     profile: dict | None = None,
                     media: list[dict] | None = None,
                     qq: dict | None = None,
                     cands: list[dict] | None = None,
                     reply_media: list[dict] | None = None,
                     voice: dict | None = None,
                     draw_item: dict | None = None) -> None:
        # 存进去的是「[图片]/[表情包] 一句描述」，不是图本身
        stored = self.stored_user_text(query, media)

        u, _a = self.store.add_turn(uid, stored, reply, media=media,
                                    model_text=str(query or ""), qq=qq,
                                    reply_media=reply_media, voice=voice,
                                    draw=draw_item)
        self._last_turn[str(uid)] = str(u["id"])
        self._profiles[str(uid)] = profile or {}
        # 想起判断：她这句是不是从快照里的某句旧话想起来的。后台跑，不挡回复。
        if self.recollect and cands:
            self.recollect.submit(reply=reply, message=stored,
                                  candidates=cands, turn_id=str(u["id"]),
                                  ts=str(u["ts"]), uid=str(uid))
        # 先不急着打这一轮；等后面几轮出现，retry_pending 会按延迟把该打的排进去。
        if self.scorer:
            self._score_pending_proactive(str(uid))
            self.retry_pending(limit=20)
            self._submit_review(uid, profile)

    # ------------------------------------------------------------ 打分

    def _score_pending_proactive(self, uid: str | None = None) -> int:
        """目标回复后，给之前那些主动消息补一次单独打分。"""
        if not self.scorer or not self.prompts.score_proactive_ready():
            return 0
        scores = self.store.scores()
        sent = 0
        for event in self.store.proactive_events():
            target = str(event.get("target_uid") or "")
            if uid is not None and target != str(uid):
                continue
            if not target or str(event.get("id")) in scores:
                continue
            if str(event.get("id")) in self.scorer.inflight:
                continue
            reply = self.store.proactive_reply(event)
            if not reply:
                continue
            profile = self._profile_for_score(target)
            job = score_body_proactive(
                self.prompts, event, reply,
                speaker=score_speaker(self.cfg, target, profile),
                persona=score_persona(self.cfg, target, profile))
            self.scorer.submit(job)
            sent += 1
        return sent

    def _mine(self, uid: str) -> list[dict]:
        """这个人全部的对话，按时间。打分只看同一个人的，不跟别人串味。"""
        return [t for t in self.store.turns() if str(t.get("uid")) == str(uid)]

    # ------------------------------------------------------------ 补打分

    def _submit_review(self, uid: str, profile: dict | None = None) -> None:
        """让打分模型看最近 N 轮（含未打分的后文），决定哪几轮已打分的需要重打。"""
        if not self.scorer:
            return
        d = self.cfg.data
        if not d.get("score_review_enabled", True):
            return
        if not self.prompts.score_review_ready():
            return

        mine = self._mine(uid)
        scores = self.store.scores()
        limit = max(2, int(d.get("score_review_turns", 10) or 10))
        delay = max(0, int(d.get("score_delay_turns", 0) or 0))
        window = [(i, t) for i, t in enumerate(mine)][-limit:]
        if len(window) < 2:
            return
        last_id = str(window[-1][1]["id"])
        if self._last_review.get(uid) == last_id:
            return

        profile = self._profile_for_score(uid, profile)
        speaker = score_speaker(self.cfg, uid, profile)
        persona_text = score_persona(self.cfg, uid, profile)
        lines = []
        jobs: dict[int, tuple[ScoreJob, int]] = {}
        image_groups: list[tuple[str, list[str]]] = []
        candidates = 0
        for n, (idx, t) in enumerate(window, 1):
            sid = str(t["id"])
            if sid in scores:
                label = f"[{n}] 上次={scores[sid]:.2f}"
                candidates += 1
            else:
                label = f"[{n}] 未打分"
            lines.append(label + "\n" + score_text(t))
            paths = turn_media_paths(t)
            if paths:
                image_groups.append((f"（第 {n} 轮的图，按顺序）", paths))
            if sid not in scores:
                continue
            # 复评判断看到多少轮后文，重打就带多少；至少带 score_delay_turns 轮。
            job = score_body_of(
                self.prompts, mine, idx,
                lookahead=max(delay, len(window) - n),
                speaker=speaker, persona=persona_text)
            jobs[n] = (job, self.store.rev_of(job.mid) + 1)
        if not candidates:
            return

        review_body = self.prompts.score_review(
            "\n\n".join(lines), speaker=speaker)
        self._last_review[uid] = last_id
        self.scorer.submit_review(review_body, jobs, image_groups)

    def retry_pending(self, limit: int = 50) -> int:
        """把已经到打分时间的对话排进队列。

        第 i 轮默认等后面 score_delay_turns 轮再打，让“后来改口”进入语境；
        后面一直没新话时，等 score_delay_seconds 也打，避免永远欠着。
        """
        if not self.scorer:
            return 0
        self._score_pending_proactive()
        d = self.cfg.data
        delay = max(0, int(d.get("score_delay_turns", 0) or 0))
        grace = float(d.get("score_delay_seconds", 1800) or 0)
        turns = self.store.turns()
        todo = mem.pending_turns(turns, self.store.scores(),
                                 self.scorer.dead)[::-1]

        # 每条要先知道「在这个人自己的第几轮」，才取得到它前面那几轮。
        pos: dict[str, tuple[str, int]] = {}
        by_uid: dict[str, list[dict]] = {}
        for t in turns:
            uid = str(t.get("uid"))
            rows = by_uid.setdefault(uid, [])
            pos[t["id"]] = (uid, len(rows))
            rows.append(t)

        sent = 0
        now = time.time()
        speakers: dict[str, str] = {}
        personas: dict[str, str] = {}
        for t in todo:
            if t.get("proactive"):
                continue
            uid, i = pos[t["id"]]
            later = len(by_uid[uid]) - 1 - i
            if later < delay:
                try:
                    age = now - datetime.fromisoformat(t["ts"]).timestamp()
                except Exception:
                    age = 0.0
                if age < grace:
                    continue

            if uid not in speakers:
                profile = self._profile_for_score(uid)
                speakers[uid] = score_speaker(self.cfg, uid, profile)
                personas[uid] = score_persona(self.cfg, uid, profile)
            job = score_body_of(
                self.prompts, by_uid[uid], i,
                lookahead=min(delay, later),
                speaker=speakers[uid], persona=personas[uid])
            self.scorer.submit(job)
            sent += 1
            if sent >= limit:
                break
        return sent

    def start_retry_loop(self, interval: float = 600.0) -> None:
        """每 interval 秒检查一次有没有 -1 的分数。默认 10 分钟。"""
        def loop() -> None:
            while True:
                time.sleep(interval)
                try:
                    self.retry_pending()
                except Exception:
                    pass

        threading.Thread(target=loop, daemon=True, name="retry-pending").start()

    # ------------------------------------------------------------ 其它

    def take_last_turn(self, uid: str) -> str:
        """取走这个人最近一轮的本地 turn id（/api/bot/chat 返回给 qqbot）。"""
        return self._last_turn.pop(str(uid), "")

    def stats(self) -> dict:
        """前端底部那行小字用的。只要两个数，别在这里算别的。"""
        return {"turns": len(self.store.turns()),
                "scored": len(self.store.scores())}

    def reset_session(self, uid: str | None = None) -> None:
        """清掉快照缓存，让下次请求重新生成。不传就清所有。

        键是 "\\*"（创造者共用一份）或 "u{uid}"（别人各一份），
        不能直接拿裸 uid 去 pop —— 那样永远清不掉。

        顺手把 store 里的对话缓存也丢掉：手动改过 chatlog、或者怀疑
        「她忘了刚才说的话」时，按一下这里就从文件重建。
        """
        with self._hist_lock:
            if uid is None:
                self._ctx_cache.clear()
            else:
                self._ctx_cache.pop(self._snap_key(str(uid)), None)
        self.store.forget_cache()

    def close(self) -> None:
        if self.scorer:
            self.scorer.close()
        if self.recollect:
            self.recollect.close()


