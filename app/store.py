"""store.py — 存储层。只有这一个文件知道数据住在哪、长什么样。

三个记忆文件全部 append-only，永不改写，也永不删除：
    data/chatlog/YYYY-MM.jsonl   对话原话
    data/scores.jsonl            模型打的强度分

另外一个是辅助文件：
    data/state.json              运行状态（位置缓存等）

数据缺口：所有路径都从 base_dir 推导，换前端时不用改这里。

注意：对话清单常驻内存（启动读一次，之后只追加）。所以运行期间手动改过
chatlog 的话，要调 forget_cache() 让它重读，否则内存里还是旧的。
"""

from __future__ import annotations

import base64
import json
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

_WRITE_LOCK = threading.Lock()      # 多个用户同时说话时，写文件要排队

# QQ 官方表情包在消息里长这样：
#   <faceType=1,faceId="112",ext="eyJ0ZXh0Ijoi6I+c5YiAIn0=">
# ext 是 base64 的 JSON，里面通常有 {"text":"菜刀"} —— 就是表情的中文名。
# 大表情（faceType=6）没有名字，text 是空的。
FACE_TAG = re.compile(r'<faceType=(\d+),faceId="([^"]*)"(?:,ext="([^"]*)")?\s*/?>')


def _face_name(ext: str) -> str:
    if not ext:
        return ""
    try:
        raw = base64.b64decode(ext + "=" * (-len(ext) % 4))
        return str(json.loads(raw.decode("utf-8", "replace")).get("text") or "").strip()
    except Exception:
        return ""


def plain_reply(text: str) -> str:
    """把她回复里的多余空白压掉，原话（包括「（动作）」）保留。

    历史占整个提示词的八成以上，原样保留能让她记得自己当时的语气；
    这里只做换行和空格清理，不改字。

    **存档一个字不改**：原话还在 chatlog 里。
    """
    s = str(text or "")
    lines = [re.sub(r"[ \t]{2,}", " ", ln).strip() for ln in s.splitlines()]
    s = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return s or "……"        # 空回复留一个停顿


def face_ids(text: str) -> list[int]:
    """消息里所有**系统小表情**的 id（只认 faceType=1，去重，保持顺序）。

    6 是大表情（收藏/商店那种），没有 id 也没有名字；3 是另一套，id 不对应
    官方表情的编号。这两种都不在这里处理。
    """
    out: list[int] = []
    seen: set[int] = set()
    for m in FACE_TAG.finditer(str(text or "")):
        if m.group(1) != "1":
            continue
        try:
            fid = int(m.group(2) or 0)
        except (TypeError, ValueError):
            continue
        if fid not in seen:
            seen.add(fid)
            out.append(fid)
    return out


def clean_face_tags(text: str) -> str:
    """把 QQ 表情标签换成人话：<faceType=...> → [表情：流泪]

    模型看不懂那些标签，只会说「发的是什么」。名字就在 ext 里，
    解出来比丢掉有用得多 —— 而且比原标签短十倍，还省 token。
    """
    if not text or "<faceType" not in text:
        return text

    def repl(m: re.Match) -> str:
        face_type, _face_id, ext = m.group(1), m.group(2), m.group(3)
        name = _face_name(ext or "")
        if name:
            return f"[表情：{name}]"
        # 大表情（6）通常是动图，没有名字
        return "[大表情]" if face_type == "6" else "[表情]"

    return FACE_TAG.sub(repl, text)


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def event_iso(value, fallback: str) -> str:
    """QQ 事件时间 / 数值时间 → 本地 ISO；解析不了就用 fallback。"""
    raw = str(value or "").strip()
    if raw:
        try:
            num = float(raw)
            if num > 1e12:
                num /= 1000.0
            return datetime.fromtimestamp(num).astimezone().isoformat(timespec="seconds")
        except (TypeError, ValueError, OSError):
            pass
        try:
            return datetime.fromisoformat(raw).astimezone().isoformat(timespec="seconds")
        except (TypeError, ValueError):
            pass
    return fallback


def _query_of(u: dict) -> str:
    """原始输入（不带 [图片] 描述）。新记录看 model_text，老记录从 text 里剥。"""
    mt = str(u.get("model_text") or "")
    if mt:
        return clean_face_tags(mt)
    text = clean_face_tags(u.get("text", ""))
    media = u.get("media") or []
    if not media:
        return text
    descs = [str(m.get("desc") or "一段媒体") for m in media]
    head = "；".join(descs)
    for tag in ("[表情包]", "[视频]", "[图片]"):
        prefix = f"{tag} {head}"
        if text.startswith(prefix):
            rest = text[len(prefix):].strip()
            if rest.startswith("（") and rest.endswith("）"):
                rest = rest[1:-1]
            return rest
    return ""


def _one_turn(u: dict, a: dict, recalled: bool = False,
              partial: dict | None = None) -> dict:
    """一条用户消息 + 她的一条回复 → 一轮对话。"""
    return {
        "id": u.get("id"),
        "uid": str(u.get("uid")),
        "ts": u.get("ts", ""),
        "reply_ts": a.get("ts", ""),
        "event_ts": u.get("event_ts") or u.get("ts", ""),
        "user": clean_face_tags(u.get("text", "")),
        # 不带 [图片] 描述的原始输入，给历史消息拼图片时用。
        "model_text": u.get("model_text", ""),
        "query": _query_of(u),
        "reply": a.get("text", ""),
        # 她这一轮发出去的表情包（她自己库里的）
        "reply_media": a.get("media") or [],
        # 她这一轮是用语音说的
        "voice": a.get("voice"),
        # 她这一轮画了张图
        "draw": a.get("draw"),
        "interrupted": bool(a.get("interrupted")),
        # 她说完了，但说出的话又撤回了（被新消息顶掉）
        "recalled": bool(recalled),
        # 她本来要说三句，只来得及发出去一句就被打断了
        "partial": partial or None,
        "proactive": bool(u.get("proactive") or a.get("proactive")),
        "s": u.get("s"),
        # QQ 那边的 msg_id / msg_idx / ref_idx；老记录没有这个字段
        "qq": u.get("qq"),
        # 图/视频的路径，网页用它显示缩略图
        "media": u.get("media"),
    }


def _pair_turns(msgs: list[dict]) -> list[dict]:
    """把消息流还原成一问一答。没有回复的那条先搁着，等它等到为止。"""
    gone = {str(m.get("turn_id") or "") for m in msgs if m.get("role") == "recalled"}
    half = {str(m.get("turn_id") or ""): m
            for m in msgs if m.get("role") == "partial"}
    turns, pending = [], None
    for m in msgs:
        if m.get("role") == "user":
            pending = m
        elif m.get("role") == "assistant" and pending is not None:
            tid = str(pending.get("id") or "")
            turns.append(_one_turn(pending, m, recalled=tid in gone,
                                   partial=half.get(tid)))
            pending = None
    return turns


class Store:
    def __init__(self, base_dir: Path):
        self.base = base_dir
        self.data = base_dir / "data"
        self.chat_dir = self.data / "chatlog"
        self.scores_file = self.data / "scores.jsonl"
        self.state_file = self.data / "state.json"
        for d in (self.data, self.chat_dir):
            d.mkdir(parents=True, exist_ok=True)
        # 对话清单常驻内存：启动读一次，之后每说一句只往后挂两条。
        # 以前是每次回复都把全部聊天记录从磁盘重读两遍（拼提示词一遍、打分一遍），
        # 一万轮就是每次多 90 毫秒，而且这开销跟这句话多短无关。
        self._cache_lock = threading.RLock()
        self._msgs: list[dict] | None = None      # 全部消息，按时间
        self._turns: list[dict] | None = None     # 配对成的一问一答

        # 打分：只读一遍，之后从上次停下的地方往后读（增量索引）。
        # 以前每读一次分数就全量解析一遍 scores.jsonl，一轮要读三四次。
        self._score_lock = threading.Lock()
        self._score_raw: list[dict] = []           # 全部原始行（解析过的）
        self._score_by_id: dict[str, list[dict]] = {}
        self._score_derived: dict[str, float] | None = None
        self._score_off = 0                        # 已经读到文件的第几个字节

    # ------------------------------------------------------------ 底层

    @staticmethod
    def _append(path: Path, rows: list[dict]) -> None:
        if not rows:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with _WRITE_LOCK:
            with path.open("a", encoding="utf-8", newline="\n") as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")

    @staticmethod
    def _load(path: Path) -> list[dict]:
        if not path.exists():
            return []
        out = []
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue          # 半行（进程被杀）跳过，不影响其它
        return out

    # ------------------------------------------------------------ 对话

    def add_turn(self, uid: str, user_text: str, reply_text: str,
                 strength: float | None = None,
                 media: list[dict] | None = None,
                 model_text: str | None = None,
                 qq: dict | None = None,
                 interrupted: bool = False,
                 reply_media: list[dict] | None = None,
                 voice: dict | None = None,
                 draw: dict | None = None) -> tuple[dict, dict]:
        """一次问答写两条。返回 (用户消息, 她的消息)。

        media 只记路径和一句描述，不存图本身 —— 图在 data/media/ 里。
        reply_media 是她这一轮发出去的表情包（她自己库里的那种），
        记在她的那条上，网页和下一轮历史都靠它。
        model_text 是去掉 [图片] 描述后的原始输入，只给历史消息拼图片时用；
        聊天记录里给网页看的仍然是 user_text。
        qq 是 QQ 那边的消息索引（msg_id / msg_idx / ref_idx），一起落盘，
        以后按 ID 找引用时用。
        """
        u = {"id": uuid.uuid4().hex[:12], "ts": now_iso(), "uid": str(uid),
             "role": "user", "text": user_text.strip()}
        u["event_ts"] = event_iso((qq or {}).get("ts"), u["ts"])
        if model_text is not None:
            u["model_text"] = str(model_text)
        if strength is not None:
            u["s"] = round(float(strength), 2)
        if media:
            u["media"] = media
        if isinstance(qq, dict):
            clean = {k: str(v)[:400] for k, v in qq.items()
                     if k in ("msg_id", "msg_idx", "ref_idx", "ts") and v}
            if clean:
                u["qq"] = clean
        a = {"id": uuid.uuid4().hex[:12], "ts": now_iso(), "uid": "char",
             "role": "assistant", "text": reply_text.strip()}
        a["event_ts"] = a["ts"]
        if reply_media:
            a["media"] = reply_media
        if voice:
            a["voice"] = voice
        if draw:
            a["draw"] = draw
        if interrupted:
            a["interrupted"] = True

        month = datetime.fromisoformat(u["ts"]).strftime("%Y-%m")
        # 落盘和挂缓存放在同一把锁里：两个线程同时说话时，
        # 内存顺序必须和磁盘顺序一致，否则「谁先谁后」会打架。
        with self._cache_lock:
            self._append(self.chat_dir / f"{month}.jsonl", [u, a])
            # 缓存已经建过就顺手挂上去，省得下次从头读一遍文件。
            # 没建过就别动 —— 下次 turns() 会一次性全量建好。
            if self._msgs is not None:
                self._msgs.extend([u, a])
            if self._turns is not None:
                self._turns.append(_one_turn(u, a))
        return u, a

    def add_interrupted(self, uid: str, user_text: str,
                        qq: dict | None = None,
                        media: list[dict] | None = None,
                        model_text: str | None = None) -> tuple[dict, dict]:
        """上一句还没回，对方又发了一条：留下 user + 一条标记回复。

        model_text 传进来时，历史里即使重发帧也带着「[视频] 描述」，
        免得下一轮只看到画面、不知道当时的声音/台词。
        """
        return self.add_turn(
            uid, user_text,
            "（这句话没来得及回，对方又发了一条。）",
            media=media, qq=qq, model_text=model_text, interrupted=True)

    def add_proactive(self, uid: str, text: str,
                      target_name: str = "") -> dict:
        """空主动发给别人的一条消息：只写她说的，不伪造对方开口。

        只写一条 assistant 事件，不进入一问一答配对；历史层按 event_ts
        把它和普通对话一起排序。
        """
        a = {"id": uuid.uuid4().hex[:12], "ts": now_iso(), "uid": "char",
             "role": "assistant", "text": str(text).strip()[:2000],
             "proactive": True, "target_uid": str(uid)}
        if target_name:
            a["target_name"] = str(target_name)
        a["event_ts"] = a["ts"]
        month = datetime.fromisoformat(a["ts"]).strftime("%Y-%m")
        with self._cache_lock:
            self._append(self.chat_dir / f"{month}.jsonl", [a])
            if self._msgs is not None:
                self._msgs.append(a)
        return a

    def add_proactive_drawing(self, draw_item: dict,
                              uid: str = "") -> dict:
        """空闲时她自己画了一张：跟主动消息一样写成一条 assistant 事件。

        target 为空表示「没发给谁，就是自己画的」；画的内容挂在 draw 上。
        """
        a = {"id": uuid.uuid4().hex[:12], "ts": now_iso(), "uid": "char",
             "role": "assistant", "text": "", "proactive": True,
             "target_uid": str(uid or ""),
             "draw": dict(draw_item or {}), "event_ts": now_iso()}
        month = datetime.fromisoformat(a["ts"]).strftime("%Y-%m")
        with self._cache_lock:
            self._append(self.chat_dir / f"{month}.jsonl", [a])
            if self._msgs is not None:
                self._msgs.append(a)
        # 画库里也记一份，[发画] 才找得到
        try:
            lib = self.base / "data" / "drawings.jsonl"
            lib.parent.mkdir(parents=True, exist_ok=True)
            with lib.open("a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps({
                    "ts": a["ts"], "uid": str(uid or "char"), "idle": True,
                    "prompt": str(draw_item.get("prompt") or ""),
                    "path": str(draw_item.get("path") or ""),
                }, ensure_ascii=False) + "\n")
        except Exception:
            pass
        # 空闲时自己做的事不参与打分，给个中性分，免得在记忆里被当成空白
        try:
            base = float(draw_item.get("score", 0.5))
            self.add_scores([{"id": a["id"], "s": base, "temp": 0.0,
                              "kind": "default", "sample": 0}],
                            model="default")
        except Exception:
            pass
        return a

    def proactive_recent(self, limit: int = 6,
                         hours: float = 48.0) -> list[dict]:
        """最近她自己主动发出去的消息 —— 空闲轮拿它来避免车轱辘话。"""
        cutoff = datetime.now(timezone.utc).astimezone() - timedelta(hours=hours)
        with self._cache_lock:
            if self._msgs is None:
                self._msgs = self._load_all()
            out = []
            for m in self._msgs:
                if (m.get("role") != "assistant" or not m.get("proactive")
                        or not str(m.get("text") or "").strip()):
                    continue
                try:
                    ts = datetime.fromisoformat(str(m.get("ts") or ""))
                except (TypeError, ValueError):
                    continue
                if ts.tzinfo is None:
                    ts = ts.astimezone()
                if ts >= cutoff:
                    out.append(m)
        return out[-limit:]

    def proactive_events(self) -> list[dict]:
        """所有「她主动发给别人」的 assistant 事件。

        新的 proactive 只写一条 assistant；老的成对记录（空 user + assistant）
        跳过，避免历史里出现两次。
        """
        with self._cache_lock:
            if self._msgs is None:
                self._msgs = self._load_all()
            out = []
            for i, m in enumerate(self._msgs):
                if m.get("role") != "assistant" or not m.get("proactive"):
                    continue
                # 空文字的只有「自己画的画」，也放进来；其余空行跳过
                if (not str(m.get("text") or "").strip()
                        and not (m.get("draw") or {}).get("path")):
                    continue
                prev = self._msgs[i - 1] if i > 0 else None
                if (prev and prev.get("role") == "user"
                        and prev.get("proactive")):
                    continue
                out.append(m)
            return out

    def proactive_reply(self, event: dict) -> dict | None:
        """找这条主动消息之后，目标回的第一轮正常对话。"""
        target = str(event.get("target_uid") or "")
        try:
            after = str(event.get("event_ts") or event.get("ts") or "")
            after_dt = datetime.fromisoformat(after)
        except Exception:
            return None
        if not target:
            return None
        for t in self.turns():
            if t.get("proactive") or t.get("interrupted"):
                continue
            if str(t.get("uid") or "") != target:
                continue
            try:
                tdt = datetime.fromisoformat(str(t.get("event_ts") or t.get("ts") or ""))
            except Exception:
                continue
            if tdt > after_dt:
                return t
        return None

    def add_qq_sent(self, turn_id: str, items: list[dict]) -> None:
        """记一条「这一轮她发出去的 QQ 消息 id/ref_idx」。

        她回复时还不知道 QQ 返回的 id，所以不能直接写进 assistant 行；
        发完之后由 qqbot 调 /api/bot/sent 补一条 qq_sent 元数据。
        """
        turn_id = str(turn_id or "")
        if not turn_id or not isinstance(items, list):
            return
        clean = []
        for item in items:
            if not isinstance(item, dict):
                continue
            mid = str(item.get("id") or "")
            if not mid:
                continue
            try:
                seq = int(item.get("seq") or 0)
            except (TypeError, ValueError):
                seq = 0
            clean.append({
                "id": mid[:400],
                "ref_idx": str(item.get("ref_idx") or "")[:400],
                "seq": seq,
                "text": str(item.get("text") or "")[:400],
            })
        if not clean:
            return
        rec = {
            "id": uuid.uuid4().hex[:12],
            "ts": now_iso(),
            "uid": "char",
            "role": "qq_sent",
            "turn_id": turn_id,
            "items": clean,
        }
        month = datetime.fromisoformat(rec["ts"]).strftime("%Y-%m")
        with self._cache_lock:
            self._append(self.chat_dir / f"{month}.jsonl", [rec])
            if self._msgs is not None:
                self._msgs.append(rec)

    def mark_recalled(self, turn_id: str) -> None:
        """记一笔「这一轮她说过的话被撤回了」。

        聊天记录是只追加的，所以不回头改那一行，而是补一条 recalled 元数据；
        配对成「轮」的时候再把它挂上去（见 _pair_turns）。
        """
        turn_id = str(turn_id or "")
        if not turn_id:
            return
        rec = {"id": uuid.uuid4().hex[:12], "ts": now_iso(), "uid": "char",
               "role": "recalled", "turn_id": turn_id}
        month = datetime.fromisoformat(rec["ts"]).strftime("%Y-%m")
        with self._cache_lock:
            self._append(self.chat_dir / f"{month}.jsonl", [rec])
            if self._msgs is not None:
                self._msgs.append(rec)
            if self._turns is not None:
                for t in self._turns:
                    if str(t.get("id") or "") == turn_id:
                        t["recalled"] = True
                        break

    def mark_partial(self, turn_id: str, sent_text: str,
                     sent: int = 0, total: int = 0) -> None:
        """她本来要说好几段，只来得及发出去前面几段就被打断了。

        记下「真正发出去的是哪些字」，历史里就照这个显示 ——
        否则她以为自己三句都说完了。
        """
        turn_id = str(turn_id or "")
        if not turn_id:
            return
        rec = {"id": uuid.uuid4().hex[:12], "ts": now_iso(), "uid": "char",
               "role": "partial", "turn_id": turn_id,
               "sent_text": str(sent_text or "").strip()[:2000],
               "sent": int(sent or 0), "total": int(total or 0)}
        month = datetime.fromisoformat(rec["ts"]).strftime("%Y-%m")
        with self._cache_lock:
            self._append(self.chat_dir / f"{month}.jsonl", [rec])
            if self._msgs is not None:
                self._msgs.append(rec)
            if self._turns is not None:
                for t in self._turns:
                    if str(t.get("id") or "") == turn_id:
                        t["partial"] = {"sent_text": rec["sent_text"],
                                        "sent": rec["sent"],
                                        "total": rec["total"]}
                        break

    def find_quote(self, ref: str, uid: str | None = None) -> dict | None:
        """按 QQ 的 msg_idx / ref_idx 在本地聊天记录里找被引用那条。

        先找用户消息的 qq.msg_idx / msg_id，再找 qq_sent 元数据里的
        ref_idx / id；找到后返回 {text, uid, role}。传 uid 时只在这个人的
        对话里找，避免不同会话的索引撞车。
        """
        ref = str(ref or "")
        if not ref:
            return None
        uid = str(uid) if uid else None
        turns = self.turns()
        for t in reversed(turns):
            if uid and str(t.get("uid")) != uid:
                continue
            q = t.get("qq") or {}
            if ref in (str(q.get("msg_idx") or ""),
                       str(q.get("msg_id") or "")):
                return {"text": str(t.get("user") or ""),
                        "uid": str(t.get("uid") or ""),
                        "role": "user",
                        "ts": str(t.get("ts") or "")}
        by_id = {str(t["id"]): t for t in turns}
        for rec in reversed(self._msgs or []):
            if rec.get("role") != "qq_sent":
                continue
            for item in rec.get("items") or []:
                if ref in (str(item.get("ref_idx") or ""),
                           str(item.get("id") or "")):
                    t = by_id.get(str(rec.get("turn_id") or ""))
                    if t and (not uid or str(t.get("uid")) == uid):
                        return {"text": str(item.get("text")
                                             or t.get("reply") or ""),
                                "uid": "char", "role": "assistant",
                                "ts": str(t.get("reply_ts")
                                          or t.get("ts") or "")}
        return None

    def forget_cache(self) -> None:
        """丢掉内存里的对话，下次读的时候从文件重建。

        什么时候用：手动改过 chatlog、或者怀疑缓存落后了。
        重建只需要几十毫秒，代价很小。
        """
        with self._cache_lock:
            self._msgs = None
            self._turns = None

    def _load_all(self) -> list[dict]:
        """从磁盘把全部消息读进来。只在缓存没建过时跑一次。"""
        msgs = []
        for path in sorted(self.chat_dir.glob("*.jsonl")):
            msgs.extend(self._load(path))
        msgs.sort(key=lambda m: m.get("ts", ""))
        return msgs

    def turns(self) -> list[dict]:
        """把消息流还原成一问一答。结果缓存在内存里，之后只追加不重读。"""
        with self._cache_lock:
            if self._turns is None:
                if self._msgs is None:
                    self._msgs = self._load_all()
                self._turns = _pair_turns(self._msgs)
            # 返回列表的副本：调用方可以随便切、排序、追加，动不到缓存本身。
            # 但里面每一轮那个 dict 是共享的 —— 约定是只读，谁都不许改字段。
            # 复制一份指针，两万轮只要 0.04 毫秒；深拷贝要 20 毫秒，不值。
            return list(self._turns)

    # ------------------------------------------------------------ 打分

    def add_scores(self, rows: list[dict], model: str) -> None:
        """一批分，一次落盘。

        每行必须带 id/s/temp；缺了直接报错，不再补默认 —— 补出来的 0.0
        会和"真的在温度 0 打的"混在一起，事后分不清。
        追加写，不覆盖；同一个 id 的多个样本在读取时合并。
        """
        ts = now_iso()
        out = []
        for row in rows:
            d = dict(row)
            for k in ("id", "s", "temp"):
                if k not in d:
                    raise ValueError(f"打分行缺 {k}：{d!r}")
            d.setdefault("sample", 0)
            d.setdefault("rev", 0)
            d.setdefault("kind", "initial")
            d.setdefault("ts", ts)
            d["model"] = model
            d["s"] = round(float(d["s"]), 2)
            out.append(d)
        self._append(self.scores_file, out)

    @staticmethod
    def _parse_score_row(r: dict) -> dict | None:
        """一行原始 JSON → 规整过的打分记录；老格式或坏行返回 None。"""
        if not r.get("id") or r.get("s") is None or "temp" not in r:
            return None
        try:
            return {
                "id": str(r["id"]),
                "s": float(r["s"]),
                "ts": r.get("ts", ""),
                "model": r.get("model", ""),
                "temp": float(r["temp"]),
                "sample": int(r.get("sample", 0)),
                "rev": int(r.get("rev", 0)),
                "kind": r.get("kind", "initial"),
            }
        except (TypeError, ValueError):
            return None

    def _refresh_scores(self) -> set[str] | None:
        """把 scores.jsonl 里新追加的行读进来。

        返回新出现的 id 集合；文件变短（手动删过）时整体重建，返回 None。
        调用方要自己持有 _score_lock。
        """
        path = self.scores_file
        try:
            size = path.stat().st_size
        except OSError:
            return set()

        rebuilt = False
        if size < self._score_off:          # 文件被删短了，offset 作废
            self._score_raw = []
            self._score_by_id = {}
            self._score_derived = None
            self._score_off = 0
            rebuilt = True
        if size == self._score_off:
            return None if rebuilt else set()

        with path.open("rb") as f:
            f.seek(self._score_off)
            data = f.read(size - self._score_off)
        cut = data.rfind(b"\n") + 1         # 只吃完整的行，半行留到下次
        if cut <= 0:
            return None if rebuilt else set()
        self._score_off += cut

        new_ids: set[str] = set()
        for line in data[:cut].splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = self._parse_score_row(json.loads(line.decode("utf-8")))
            except Exception:
                continue
            if row is None:
                continue
            self._score_raw.append(row)
            self._score_by_id.setdefault(row["id"], []).append(row)
            new_ids.add(row["id"])
        return None if rebuilt else new_ids

    def score_entries(self) -> list[dict]:
        """每一行原始打分，带 temp/rev/kind。

        只读：第一次全读，之后只读新追加的那几行。返回的是内部列表，
        调用方不要改它。
        """
        with self._score_lock:
            self._refresh_scores()
            return self._score_raw

    def score_rows(self) -> dict[str, list[float]]:
        """每一轮的全部样本。同一轮会被滑动窗口反复打到，所以是列表。"""
        out: dict[str, list[float]] = {}
        for e in self.score_entries():
            out.setdefault(e["id"], []).append(e["s"])
        return out

    def rev_of(self, mid: str) -> int:
        """这条对话目前最高的打分版本。"""
        return max((e["rev"] for e in self.score_entries()
                    if e["id"] == str(mid)), default=0)

    def set_score_weights(self, temps: list[float],
                          weights: list[float], *,
                          revise_old: float = 0.7,
                          revise_new: float = 0.3,
                          revise_step: float = 0.2) -> None:
        """温度 → 权重；复评时旧分/新分的权重，以及单次最多移动多少。"""
        pairs = [(float(t), float(w)) for t, w in zip(temps, weights)]
        with self._score_lock:
            self._score_weights = dict(pairs)
            self._revise_old = float(revise_old)
            self._revise_new = float(revise_new)
            self._revise_step = float(revise_step)
            self._score_derived = None      # 换了权重，派生值全部作废

    def scores(self) -> dict[str, float]:
        """同一轮取有效样本的加权平均值，保留小数，不吸档。

        复评不是直接覆盖：
          · 每一版先按温度加权算出这一版的分；
          · 再按「旧分 × revise_old + 新分 × revise_new」混合；
          · 单次最多移动 revise_step（默认一档 0.2）。
        -1 是失败标记，不参与平均。
        """
        with self._score_lock:
            new_ids = self._refresh_scores()
            if self._score_derived is None or new_ids is None:
                out: dict[str, float] = {}
                for mid, rows in self._score_by_id.items():
                    v = self._derive_one(rows)
                    if v is not None:
                        out[mid] = v
                self._score_derived = out
            else:
                out = self._score_derived
                for mid in new_ids:          # 只重算新行碰到的那几轮
                    v = self._derive_one(self._score_by_id.get(mid, []))
                    if v is None:
                        out.pop(mid, None)
                    else:
                        out[mid] = v
            return out

    def _derive_one(self, rows: list[dict]) -> float | None:
        """一轮的全部原始行 → 一个加权平均分。不吸档，保留三位小数。"""
        weights = getattr(self, "_score_weights", {})
        old_w = getattr(self, "_revise_old", 0.7)
        new_w = getattr(self, "_revise_new", 0.3)
        step = getattr(self, "_revise_step", 0.2)
        total = old_w + new_w
        if total <= 0:
            old_w, new_w = 1.0, 0.0
        else:
            old_w, new_w = old_w / total, new_w / total

        revs = sorted({e["rev"] for e in rows})
        current: float | None = None
        for rev in revs:
            good = [e for e in rows if e["rev"] == rev and e["s"] >= 0]
            if not good:
                continue
            by_temp: dict[float, list[float]] = {}
            for e in good:
                by_temp.setdefault(round(e["temp"], 2), []).append(e["s"])
            num = den = 0.0
            for temp, vals in by_temp.items():
                w = weights.get(temp, 1.0)
                num += w * (sum(vals) / len(vals))
                den += w
            if not den:
                continue
            target = num / den

            if current is None:
                current = target
                continue

            blended = current * old_w + target * new_w
            if step > 0:
                blended = max(current - step, min(current + step, blended))
            current = max(0.0, min(1.0, blended))
        return round(current, 3) if current is not None else None

    # ------------------------------------------------------------ 状态

    def state(self) -> dict:
        if not self.state_file.exists():
            return {}
        try:
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def save_state(self, state: dict) -> None:
        """原子写 + 加锁。

        直接 write_text 有两个问题：
          · 两个线程（位置刷新 / 别的任务）读-改-写会互相覆盖；
          · 写到一半崩溃会留下半截 JSON，下次读直接当空处理，缓存全丢。
        """
        tmp = self.state_file.with_suffix(".json.tmp")
        with _WRITE_LOCK:
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            tmp.replace(self.state_file)
