"""scoring.py — 独立打分的公共部分。

engine.py 的后台打分/复评和 tools/backfill.py 的批量补打共用这里，
免得两边各拼一套正文：以前 backfill 漏了 speaker/persona，打出来的分
和线上不是一把尺子。

    score_body_of()   拼一次打分正文（语境 + 目标 + 后文）
    ScoreJob          一次打分任务（正文 + 三组图片路径）
    parse_scores()    从打分输出里取分
    parse_rescore()   从复评输出里取要重打的编号
    score_speaker()   说话人是谁、什么关系
    score_persona()   空的人设（人格本体，所有人共用）

正文里的每一轮都带 [YYYY-MM-DD HH:MM]，模型才判断得出两轮之间是
连着说的，还是隔了很久。
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from . import media, persona
from .prompts import Prompts

CONTEXT_TURNS = 9        # 打分时往前带几轮当语境


# ---------------------------------------------------------------- 正文

def turn_time(ts) -> str:
    """chatlog 的 ISO 时间 → 2026-11-03 14:02。"""
    try:
        return datetime.fromisoformat(str(ts)).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "????-??-?? ??:??"


def score_text(turn: dict) -> str:
    """一轮在打分正文里的样子：时间 + 对方说的 + 她回的。

    interrupted 的那一轮没有真正的回复，只把 user 那句交给打分；
    不要把「（这句话没来得及回……）」当成她的话去评。
    """
    if turn.get("interrupted"):
        return f"[{turn_time(turn.get('ts'))}] 对方：{turn.get('user') or ''}"
    return (f"[{turn_time(turn.get('ts'))}] 对方：{turn.get('user') or ''}\n"
            f"空：{turn.get('reply') or '（没说话）'}")


def turns_text(turns: list[dict]) -> str:
    """几轮对话连成一段，当语境或后文用。"""
    return "\n\n".join(score_text(t) for t in turns)


def turn_media_paths(turn: dict) -> list[str]:
    """一轮里的图片/视频帧路径，按顺序。"""
    out: list[str] = []
    for m in turn.get("media") or []:
        typ = str(m.get("type") or "")
        if typ == "image" and m.get("path"):
            out.append(str(m["path"]))
        elif typ == "video":
            out.extend(str(x) for x in (m.get("frames") or []))
    return out


def split_last_paragraph(text: str) -> tuple[str, str]:
    """把正文最后一段（打分请求里的“给这一轮打分…”）拆出来。

    带图时要把图插在它前面、再把它放回最后，保证那句指令只出现一次，
    而且始终是模型看到的最后一块。
    """
    s = str(text or "").rstrip()
    head, sep, tail = s.rpartition("\n\n")
    if sep and tail.strip():
        return head.rstrip(), tail.strip()
    return s, ""


class ScoreJob(NamedTuple):
    """一次打分请求要用的东西。

    body 已经拼好；content() 再按需把三组图换成 data URL。
    一次只打一轮。
    """
    mid: str
    body: str
    context_paths: list[str]
    target_paths: list[str]
    future_paths: list[str]

    def content(self, base: Path) -> str | list[dict]:
        return build_content(base, self.body, [
            ("（前面语境的图，按时间顺序）", self.context_paths),
            ("（这一轮带的目标图，按顺序）", self.target_paths),
            ("（这一轮之后的图，按时间顺序）", self.future_paths),
        ], split_tail=True)


def build_content(base: Path, body: str,
                  groups: list[tuple[str, list[str]]],
                  *, split_tail: bool = False) -> str | list[dict]:
    """正文 + 图组。没有图就返回纯文本，有图返回多段 content。

    groups 是 [(标签, 路径列表)]。读不出来的图直接跳过，不影响正文。
    split_tail=True 时，把正文最后一段移到图组之后：打分指令只出现一次，
    且始终是最后一块。
    """
    prepared: list[tuple[str, list[str]]] = []
    for label, paths in groups:
        urls = media.urls_from_paths(base, [str(p) for p in (paths or [])])
        if urls:
            prepared.append((label, urls))
    if not prepared:
        return body

    head, tail = split_last_paragraph(body) if split_tail else (body, "")
    content: list[dict] = [{"type": "text", "text": head}]
    for label, urls in prepared:
        content.append({"type": "text", "text": label})
        content.extend({"type": "image_url", "image_url": {"url": u}}
                       for u in urls)
    if tail:
        content.append({"type": "text", "text": tail})
    return content


def score_body_of(prompts: Prompts, mine: list[dict], i: int, *,
                  lookahead: int = 0, speaker: str = "",
                  persona: str = "") -> ScoreJob:
    """第 i 轮的 ScoreJob：前 9 轮当语境，第 i 轮当目标，后面 lookahead 轮当后文。

    光看这一轮，判不出「今天有点累」是连着第三天说的，还是隔了一周的一次，
    所以语境和后文都带，而且都带时间。
    """
    t = mine[i]
    ctx = mine[max(0, i - CONTEXT_TURNS):i]
    future = mine[i + 1:i + 1 + max(0, lookahead)] if lookahead > 0 else []
    return ScoreJob(
        mid=str(t["id"]),
        body=prompts.score_one(
            turns_text(ctx), score_text(t),
            future=turns_text(future), speaker=speaker, persona=persona),
        context_paths=[p for x in ctx for p in turn_media_paths(x)],
        target_paths=turn_media_paths(t),
        future_paths=[p for x in future for p in turn_media_paths(x)],
    )


def score_body_proactive(prompts: Prompts, event: dict, reply: dict | None, *,
                         speaker: str = "", persona: str = "") -> ScoreJob:
    """主动消息的单独打分：她发的话 + 目标后来的回复。"""
    target = (str(event.get("target_name") or "")
              or f"uid{event.get('target_uid') or ''}")
    ptime = turn_time(event.get("event_ts") or event.get("ts"))
    proactive = f"[{ptime}] 空：{event.get('text') or ''}"
    if reply:
        rtime = turn_time(reply.get("event_ts") or reply.get("ts"))
        reply_text = f"[{rtime}] {target}：{reply.get('user') or ''}"
    else:
        reply_text = "（对方还没有回复）"
    return ScoreJob(
        mid=str(event["id"]),
        body=prompts.score_proactive(
            speaker=speaker, target=target, proactive=proactive,
            reply=reply_text, persona=persona),
        context_paths=[], target_paths=[], future_paths=[])


# ---------------------------------------------------------------- 说话人和人设

def score_speaker(cfg, uid: str, profile: dict | None = None) -> str:
    """打分用的说话人一行：名字（uid）+ 和创造者的关系。"""
    profile = profile or {}
    uid = str(uid)
    creator = str(cfg.data.get("creator_uid", "00"))
    name = str(profile.get("name") or "")
    relation = str(profile.get("relation") or "").strip()
    who = f"{name}（uid{uid}）" if name else f"uid{uid}"

    if uid == creator:
        return f"{who} —— 你的创造者。"
    if not relation:
        return f"{who}。"

    people = profile.get("all_people") or profile.get("roster") or []
    chief = next((str(p.get("name") or "") for p in people
                  if str(p.get("uid")) == creator and p.get("name")), "")
    chief = chief or f"uid{creator}"
    return f"{who} —— {chief}的{relation}。"


def score_persona(cfg, uid: str, profile: dict | None = None) -> str:
    """打分用的人设：人格本体（所有人共用一份，uid 已经换成名字）。"""
    return persona.compose(cfg, uid, profile=profile or {})


# ---------------------------------------------------------------- 解析

_SCORE_TOK = re.compile(r"0\.[13579]|(?<![\d.])(?:0(?:\.\d+)?|1(?:\.0*)?)(?![\d.])")

_DECIMAL = re.compile(r"\d+\.\d+")          # 0.7 这种是分数，不是轮次
_LIST_MARK = re.compile(r"(?m)^\s*\d+\s*[.)]\s+")   # "1. " / "2) "
_TURN_REF = re.compile(r"第\s*(\d+(?:\s*[,，、]\s*\d+)*)\s*轮")


def parse_scores(raw, n: int) -> list[float]:
    """从模型输出里抠出 n 个分，抠不出或数目不对就抛。

    宁可整批失败重打，也不能错位：少一个数就会让后面十个分数全体挪一位，
    那是写进长期记忆里的错，事后没法从文件里看出来。
    """
    s = unicodedata.normalize("NFKC", str(raw or ""))
    vals = [float(x) for x in _SCORE_TOK.findall(s)]
    if len(vals) != n:
        raise ValueError(f"要 {n} 个分，拿到 {len(vals)} 个：{raw!r}")
    return vals


def _uniq(nums) -> list[int]:
    out: list[int] = []
    for n in nums:
        n = int(n)
        if n > 0 and n not in out:
            out.append(n)
    return out


def parse_rescore(raw) -> list[int]:
    """复评输出 → 要重打的轮次编号（从 1 开始，去重）。

    兼容 "3,7" / "3、7" / "第3、7轮" / "1. 第3轮..."；"0" 表示没有。
    先把 0.7 这种小数删掉，否则分数里的 7 会被当成第 7 轮。
    """
    s = unicodedata.normalize("NFKC", str(raw or ""))
    s = _DECIMAL.sub(" ", s)

    # 整串就是编号：最常见，也最不容易误判
    if re.fullmatch(r"[\s\d,，、;；]*", s) and re.search(r"\d", s):
        return _uniq(re.findall(r"\d+", s))

    # "第3、7轮" / "第3轮和第7轮"
    refs = [x for one in _TURN_REF.findall(s) for x in re.findall(r"\d+", one)]
    if refs:
        return _uniq(refs)

    # 兜底：去掉「1. 」「2) 」这种列表序号，剩下的数字全算
    s = _LIST_MARK.sub("", s)
    return _uniq(re.findall(r"\d+", s))
