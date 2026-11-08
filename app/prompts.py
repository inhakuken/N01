"""prompts.py — 提示词住在「系统提示词」文件夹，不住在代码里。

代码只负责「什么时候用哪一段」，措辞全部在那几个 md 里。改字不用碰 Python，
存盘下一轮就生效（按修改时间缓存，和 persona 的做法一致）。

文件丢了不会炸：对应那段就当没写，聊天照常。唯一的例外是打分——
`系统` 或 `标准` 缺任何一段，就干脆不打分，因为拿空标准打出来的分是垃圾，
而且它会被当成真的写进长期记忆，事后看不出来。复评是可选的：
`复评` 缺了只是不做复评。
"""

from __future__ import annotations

import re
from pathlib import Path

_cache: dict[str, tuple[float, str]] = {}

# 「## 名字」——只认两级标题，不要把 ### 也当成段
_SECTION = re.compile(r"^##(?!#)\s*(.+?)\s*$", re.M)

# 打分标准/复评里的占位符
_PLACEHOLDER = re.compile(r"\{(context|target|future|speaker|persona|turns|proactive|reply|roster|message|history|candidates)\}")


def _read(path: Path) -> str:
    """读文件，按修改时间缓存。文件改了下一次就生效。"""
    key = str(path)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return ""
    hit = _cache.get(key)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    _cache[key] = (mtime, text)
    return text


def sections(text: str) -> dict[str, str]:
    """把「## 名字」切成 {名字: 正文}，正文字典里不带标题行。"""
    marks = list(_SECTION.finditer(text))
    out: dict[str, str] = {}
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        out[m.group(1).strip()] = text[m.end():end].strip()
    return out


class Prompts:
    """按文件名取提示词。根目录由 config 的 prompt_dir 决定。

    底下分五个子目录，别放错：
        对话本体/   人设、规则、媒体提示、工具说明 —— 主对话共享上下文
        独立打分/   打分.md —— 单独一次请求
        独立想起/   想起.md —— 单独一次请求：她这句话是从哪句旧事想起来的
        独立媒体/   图片转述.md、视频转述.md、音频转述.md —— Omni 的单独一次请求
        空闲/      空闲.md —— 空闲时间
    """

    BODY = "对话本体"
    SCORE = "独立打分"
    RECALL = "独立想起"
    IDLE = "空闲"
    SCORE_FILE = "打分.md"
    RECALL_FILE = "想起.md"
    IDLE_FILE = "空闲.md"

    def __init__(self, cfg):
        path = cfg._resolve(cfg.data.get("prompt_dir", "系统提示词"))
        self.dir = Path(path) if path else None

    def get(self, name: str, sub: str = BODY) -> str:
        """读一个 md，去掉首尾空白。文件不在就是空串。"""
        if self.dir is None:
            return ""
        return _read(self.dir / sub / name).strip()

    def get_sections(self, name: str, sub: str = BODY) -> dict[str, str]:
        """把「## 标题」切成 {标题: 正文}。文件不在就是空字典。"""
        return sections(self.get(name, sub))

    def get_section(self, name: str, section: str, sub: str = BODY) -> str:
        """只取一个「## 标题」的正文。没有就是空串。"""
        return self.get_sections(name, sub).get(section, "")

    # ------------------------------------------------------------ 空闲

    def idle_system(self) -> str:
        return (self.get_section(self.IDLE_FILE, "系统", self.IDLE)
                or "（现在没人跟你说话，你可以做点自己的事，也可以什么都不做。）")

    # ------------------------------------------------------------ 打分

    def score_system(self) -> str:
        return self.get_section(self.SCORE_FILE, "系统", self.SCORE)

    def score_ready(self) -> bool:
        """打分提示词的两段齐了没有。缺一段就不打分 —— 空标准出来的分是垃圾。"""
        return all(self.get_section(self.SCORE_FILE, n, self.SCORE)
                   for n in ("系统", "标准"))

    def score_review_ready(self) -> bool:
        return bool(self.get_section(self.SCORE_FILE, "复评", self.SCORE))

    def score_review_system(self) -> str:
        return (self.get_section(self.SCORE_FILE, "复评系统", self.SCORE)
                or "你只负责判断哪几轮旧对话需要重新打分，不扮演任何角色。")

    def score_one(self, context: str, target: str, *,
                  future: str = "", speaker: str = "",
                  persona: str = "") -> str:
        """把「语境 + 要打分的那一轮」填进标准，得到一次请求里的那段话。

        一次只打一个分。前面几轮只是语境，让模型知道「今天有点累」是连着
        第三天说的，还是隔了一周才说的一次。future 是这一轮之后发生的事，
        用来判断前面的话后来有没有被改口。
        """
        body = self.get_section(self.SCORE_FILE, "标准", self.SCORE)
        values = {
            "context": context or "（这是第一句，前面没有别的）",
            "target": target,
            "future": future or "（后面没有更多对话）",
            "speaker": speaker or "（不知道是谁）",
            "persona": persona or "（没有额外人设）",
        }
        return _PLACEHOLDER.sub(lambda m: values.get(m.group(1), ""), body)

    def score_proactive(self, *, speaker: str, target: str,
                        proactive: str, reply: str,
                        persona: str) -> str:
        """主动消息的单独打分正文。"""
        body = self.get_section(self.SCORE_FILE, "主动", self.SCORE)
        values = {
            "speaker": speaker or "（不知道是谁）",
            "target": target or "（不知道是谁）",
            "proactive": proactive or "（没有内容）",
            "reply": reply or "（对方还没有回复）",
            "persona": persona or "（没有额外人设）",
        }
        return _PLACEHOLDER.sub(lambda m: values.get(m.group(1), ""), body)

    def score_proactive_ready(self) -> bool:
        return bool(self.get_section(self.SCORE_FILE, "主动", self.SCORE))

    def score_review(self, turns: str, *, speaker: str = "") -> str:
        """复评判断：最近这些已打分的对话，哪几轮需要重打。"""
        body = self.get_section(self.SCORE_FILE, "复评", self.SCORE)
        values = {"turns": turns, "speaker": speaker or "（不知道是谁）"}
        return _PLACEHOLDER.sub(lambda m: values.get(m.group(1), ""), body)

    # ------------------------------------------------------------ 想起

    def recall_system(self) -> str:
        return self.get_section(self.RECALL_FILE, "系统", self.RECALL)

    def recall_ready(self) -> bool:
        """想起判断要求「系统」和「标准」都在；缺一段就当这个功能没开。"""
        return all(self.get_section(self.RECALL_FILE, n, self.RECALL)
                   for n in ("系统", "标准"))

    def recall_body(self, *, reply: str, message: str,
                    candidates: str) -> str:
        """填「想起」的正文：她刚说的 + 对方刚说的 + 她记得的旧事。"""
        body = self.get_section(self.RECALL_FILE, "标准", self.RECALL)
        values = {
            "reply": reply or "（她什么也没说）",
            "message": message or "（对方这一轮只发了媒体）",
            "candidates": candidates or "（没有旧事）",
        }
        return _PLACEHOLDER.sub(lambda m: values.get(m.group(1), ""), body)

    # ------------------------------------------------------------ 工具

    def tool_texts(self) -> dict[str, str]:
        """工具描述。标题是工具名，`工具名.参数名` 是参数说明。"""
        return sections(self.get("工具说明.md"))
