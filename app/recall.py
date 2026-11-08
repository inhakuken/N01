"""recall.py — 「想起」：她这句话，是从哪句旧事想起来的。

判断交给模型，不做关键词统计。她说完一轮之后，后台把**这一轮真的摆在她眼前的
旧事**（旧事快照里那几句）连同她刚说的话，发给一次独立请求，让模型挑出最像的
一条；挑不出来就是没想起来，不记。

只认快照里那几句：没给她看过的，再像也不算想起。

数据是流水账：一行一次想起，只追加，永不改写，也不存次数。
聚合成「被想起 N 次」会把「哪天、因为什么想起来的」压掉，而后者才是要看的。

一行：
    {"ts":   "2026-11-06T08:45:07+08:00",   想起来的时间（这一轮的 ts）
     "text": "想不想听 uid24 唱歌",           想起来的是哪句话（旧话原文）
     "at":   "2026-11-05T21:44:12+08:00",   那句话原来的时间
     "uid":  "00",                           那句话是谁说的
     "id":   "a1b2c3d4e5f6",                 旧话所在的轮次
     "from": "9f8e7d6c5b4a",                 想起时那一轮的 id
     "kind": "model"}

    python -m app.recall          看最近 30 条
    python -m app.recall 100      看最近 100 条
"""

from __future__ import annotations

import difflib
import json
import queue
import re
import sys
import threading
from datetime import datetime
from pathlib import Path

_WRITE_LOCK = threading.Lock()

MAX_TEXT = 200       # 一行日志里原话最多这么长，超了用 … 收尾


def _one_line(text, limit: int = MAX_TEXT) -> str:
    """压成一行；太长的截断。日志要能一眼读完。"""
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def make(*, ts: str, text: str, at: str, uid: str = "",
         mem_id: str = "", turn_id: str = "", kind: str = "model") -> dict:
    """拼一行想起记录。

    调用方给「被想起的那句话」和它的原始时间；这里统一压成一行，
    免得每个写入方各写一套。
    """
    return {
        "ts": str(ts),
        "text": _one_line(text),
        "at": str(at),
        "uid": str(uid),
        "id": str(mem_id),
        "from": str(turn_id),
        "kind": kind,
    }


def entries(path: Path) -> list[dict]:
    """读出所有想起事件，按时间排序。坏行跳过，不影响其它。"""
    if not path.exists():
        return []
    out: list[dict] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("id"):
                out.append(row)
    out.sort(key=lambda r: str(r.get("ts") or ""))
    return out


def append(path: Path, rows: list[dict]) -> None:
    """一批想起事件，一次写盘。只开 'a'，永远不回头改。"""
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with _WRITE_LOCK:
        with path.open("a", encoding="utf-8", newline="\n") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- 给模型看的候选

def candidates_text(cands: list[dict]) -> str:
    """编号列出这一轮她眼前的旧话。模型只回一个编号。"""
    lines: list[str] = []
    for i, c in enumerate(cands, 1):
        when = _hms(c.get("at"))
        who = str(c.get("who") or "")
        if not who:
            who = f"uid{c.get('uid')}" if c.get("uid") else "有人"
        text = _one_line(c.get("text"), 120) or "（没有文字）"
        lines.append(f"{i}. [{when}] {who}：{text}")
    return "\n".join(lines)


def parse_choice(raw: str, count: int) -> int:
    """模型那句里取一个编号；1..count 之外（含 0、乱码）都算「没想起来」。"""
    s = str(raw or "").strip()
    try:
        num = int(s)
    except ValueError:
        m = re.search(r"\d+", s)
        if not m:
            return 0
        num = int(m.group())
    return num if 1 <= num <= int(count) else 0


def _epoch(value) -> float | None:
    """ISO 时间 → 秒。解析不了就是 None（那一轮不参与窗口比较）。"""
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return None


def is_echo(old: str, current: str) -> bool:
    """这一轮对方说的，和「想起来的那句」几乎是同一句 —— 那是接话，不是想起。

    提示词里已经写了这条规则，模型在两句几乎一模一样时还是会答错，
    所以这里再兜一次底。只对「几乎原文重复」生效，不影响正常的旧事引用。
    """
    a = " ".join(str(old or "").split())
    b = " ".join(str(current or "").split())
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) <= 6 and a in b:
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.6


# ---------------------------------------------------------------- 后台判断

class RecallJudge:
    """一次独立请求：她刚说的这句话，是从上面哪一句旧话想起来的。

    不跟主对话共享上下文，也不挡回复 —— 排进队列，成功了追加一行。
    没配提示词、接口报错、模型答非所问，都只是这一轮不记。

    同一句话在 window 分钟之内只记第一次：一次「想起来」有余温，接下来那几轮
    还在说同一件事，不是又想起一次。窗口从**记下来的那一次**开始算，
    不从被压掉的那次算 —— 否则每 29 分钟提一次，就永远记不上第二次了。
    """

    def __init__(self, client, prompts, path: Path, temperature: float = 0.2,
                 window_minutes: float = 30.0):
        self.client = client
        self.prompts = prompts
        self.path = path
        self.temperature = float(temperature)
        self.window = max(0.0, float(window_minutes)) * 60.0
        # 记忆 id -> 上一次真的记下来的时间。重启后从文件里读回来，窗口不因重启失效。
        self._last: dict[str, float] = {}
        if self.window > 0:
            for row in entries(path):
                mid = str(row.get("id") or "")
                t = _epoch(row.get("ts"))
                if mid and t is not None and (self._last.get(mid) is None
                                              or t > self._last[mid]):
                    self._last[mid] = t
        self.q: queue.Queue = queue.Queue()
        self.thread = threading.Thread(target=self._run, daemon=True,
                                       name="recall")
        self.thread.start()

    def submit(self, *, reply: str, message: str, candidates: list[dict],
               turn_id: str, ts: str, uid: str) -> None:
        """排一次判断。没有旧事、没有回复，就不排。"""
        if not str(reply or "").strip() or not candidates:
            return
        if not self.prompts.recall_ready():
            return
        self.q.put({"reply": str(reply), "message": str(message or ""),
                    "candidates": list(candidates), "turn_id": str(turn_id),
                    "ts": str(ts), "uid": str(uid)})

    def _judge(self, job: dict) -> None:
        body = self.prompts.recall_body(
            reply=job["reply"],
            message=job["message"],
            candidates=candidates_text(job["candidates"]))
        raw = self.client.chat(
            [{"role": "system", "content": self.prompts.recall_system()},
             {"role": "user", "content": body}],
            temperature=self.temperature, max_tokens=8)
        n = parse_choice(raw, len(job["candidates"]))
        if not n:
            return
        c = job["candidates"][n - 1]
        mem_id = str(c.get("id") or "")
        now = _epoch(job["ts"])
        # 对方这一轮几乎原样又说了一遍 —— 那是接话，不是想起
        if is_echo(c.get("text"), job.get("message")):
            return
        # 同一句话的余温：窗口内只记第一次
        if mem_id and now is not None and self.window > 0:
            last = self._last.get(mem_id)
            if last is not None:
                try:
                    if 0 <= now - last < self.window:
                        return
                except TypeError:
                    pass
        append(self.path, [make(
            ts=job["ts"], text=c.get("text"), at=c.get("at"),
            uid=c.get("uid"), mem_id=c.get("id"),
            turn_id=job["turn_id"], kind="model")])
        if mem_id and now is not None:
            self._last[mem_id] = now

    def _run(self) -> None:
        while True:
            job = self.q.get()
            if job is None:
                self.q.task_done()
                return
            try:
                self._judge(job)
            except Exception:
                pass
            finally:
                self.q.task_done()

    def close(self, timeout: float = 5.0) -> None:
        self.q.put(None)
        self.thread.join(timeout)


# ---------------------------------------------------------------- 显示

def _hms(value: str) -> str:
    """2026-11-06T11:20:03+08:00 → 2026-11-06 11:20"""
    return str(value or "").replace("T", " ")[:16]


def line(row: dict, names: dict[str, str] | None = None) -> str:
    """一行日志：2026-11-06 11:20  想起了「……」 （uid24 · 2026-11-03 10:31）"""
    who = (names or {}).get(str(row.get("uid") or ""), "")
    text = row.get("text") or "（这句话没存下原文）"
    at = _hms(row.get("at"))
    tail = " · ".join(x for x in (who, at) if x)
    return (f"{_hms(row.get('ts'))}  想起了「{text}」"
            + (f" （{tail}）" if tail else ""))


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    from .paths import BASE

    count = 30
    for a in sys.argv[1:]:
        if a.isdigit():
            count = int(a)

    rows = entries(BASE / "data" / "recall.jsonl")
    if not rows:
        print("还没有想起记录。要说几轮话、等后台判断跑完，这里才会长出来。")
        return

    try:
        from . import accounts
        names = {str(u["uid"]): str(u.get("name") or "")
                 for u in accounts.public_list()}
    except Exception:
        names = {}

    for row in rows[-count:]:
        print(line(row, names))
    print(f"\n共 {len(rows)} 条，上面是最近 {min(count, len(rows))} 条。")


if __name__ == "__main__":
    main()
