"""提示词加载器：每个角色一个 prompts/char_<id>.md。

文件内包含三部分：人设 / 情绪与行为 / 输出格式与示例。
"""
from __future__ import annotations

import os
import re
import uuid
from pathlib import Path
from string import Template

DIR = Path(__file__).resolve().parent.parent / "prompts"

DEFAULT_PROMPT = """你是${name}。

【人设】
（在这里写外形、性格、关系、日常、说话方式）

【情绪与行为】
（在这里写被骂、被夸、低落时的反应，以及什么时候不回消息）

【输出格式与示例】
- 正常聊天：直接写要说的话。用真正的换行符分行，每行一条消息，最多三行；不要输出字面量 \\n。
- 想发语音：用 `<voice>要说的话</voice>`。
- 不想回：`<ignore/>`。
- 不要输出 ` thinking` 标签。
"""


def path(name: str) -> Path:
    return DIR / f"{name}.md"


def text(prompt_name: str, **values) -> str:
    file = path(prompt_name)
    if not file.is_file():
        raise FileNotFoundError(f"提示词文件不存在: {file}")
    raw = file.read_text("utf-8")
    return Template(raw).safe_substitute(**values) if values else raw


def write(prompt_name: str, content: str) -> Path:
    file = path(prompt_name)
    file.parent.mkdir(parents=True, exist_ok=True)
    payload = (content or "").replace("\r\n", "\n").replace("\r", "\n")
    tmp = file.with_name(f".{file.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(payload, encoding="utf-8", newline="\n")
    os.replace(tmp, file)
    return file


# ---------------- 每角色一个文件 ----------------
def _char_name(cid: str) -> str:
    safe = re.sub(r"[^0-9A-Za-z_-]", "", str(cid or "")) or "0"
    return f"char_{safe}"


def char_prompt_path(cid: str) -> Path:
    return path(_char_name(cid))


def ensure_char_prompt(cid: str, name: str = "") -> Path:
    file = char_prompt_path(cid)
    if not file.is_file():
        content = Template(DEFAULT_PROMPT).safe_substitute(name=name or "角色")
        write(_char_name(cid), content)
    return file


def char_prompt(cid: str, name: str = "") -> str:
    return ensure_char_prompt(cid, name).read_text("utf-8")


_NOTES = re.compile(r"<!--\s*(?:LLM_USAGE|EXAMPLES)_BEGIN.*?(?:LLM_USAGE|EXAMPLES)_END\s*-->", re.S)


def char_system(cid: str, name: str = "") -> str:
    return _NOTES.sub("", char_prompt(cid, name)).strip()


def write_char_prompt(cid: str, content: str) -> Path:
    return write(_char_name(cid), content)


def delete_char_prompt(cid: str) -> None:
    char_prompt_path(cid).unlink(missing_ok=True)