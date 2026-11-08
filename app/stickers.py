"""stickers.py — 她自己的表情包库。

一张清单管两件事：

    发    她挑一张发出去          `[表情:名字]`
    收    她把收到的表情包留下    `[收藏:名字｜什么时候用]`

收只认**表情包**，不认普通图片：QQ 表情包在消息里带 faceType 标签，
媒体描述以「表情包：」开头；照片、截图、视频帧都不算。

`stickers.json` 是**状态**不是配置 —— 运行时会写它。
    {key: {file, name, when, from, turn, at, used, last_used}}

名字和「什么时候用」都是她自己写的，所以下次她能从名字上认出来。
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import time
from pathlib import Path

from .media import find_ffmpeg

DIR = "stickers"          # 项目根目录下，跟 data/media（聊天媒体）分开
FILE = "stickers.json"

# 进提示词的上限。超出的留在库里能发（她知道名字就行），但不进上下文，省 token。
MAX_PROMPT = 30
# 库的上限。超了淘汰「最久没用」的；文件不删，只从清单里摘掉。
MAX_LIB = 40

SEND = re.compile(r"\[表情[:：]([^\[\]\n]{1,40})\]")
KEEP = re.compile(r"\[收藏[:：]([^\[\]\n]{1,80})\]")
DRAW = re.compile(r"\[画画[:：]([^\[\]\n]{1,120})\]")
# 把他以前画过的翻出来发：可以带关键词
SHOW_DRAW = re.compile(r"\[发画(?::([^\[\]\n]{1,40}))?\]")
# 语音标记没有参数：正文里出现 [语音] 就表示这一句是用声音发的
VOICE = re.compile(r"\[语音\]()")


def root(base) -> Path:
    return Path(base) / DIR


def manifest(base) -> Path:
    return root(base) / FILE


def _now() -> float:
    return time.time()


_cache: dict[str, tuple[float, dict]] = {}


def load(base) -> dict:
    """读清单。按 mtime 缓存 —— 和 prompts / persona 一个做法。

    没有、坏了都当空：表情包丢了不该让整轮对话挂掉。
    """
    p = manifest(base)
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return {}
    key = str(p)
    hit = _cache.get(key)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    data = data if isinstance(data, dict) else {}
    _cache[key] = (mtime, data)
    return data


def save(base, data: dict) -> None:
    """写清单。先写临时文件再替换，写一半断电也不会留个半截 JSON。"""
    p = manifest(base)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)
    try:
        _cache[str(p)] = (p.stat().st_mtime, data)
    except OSError:
        _cache.pop(str(p), None)


def library(base) -> dict:
    """只返回文件还在的条目。"""
    out = {}
    r = root(base)
    for key, item in load(base).items():
        if not isinstance(item, dict):
            continue
        f = r / str(item.get("file") or "")
        if f.is_file():
            out[key] = item
    return out


def prompt_lines(base, limit: int = MAX_PROMPT) -> list[str]:
    """给提示词用的「名字：什么时候用」，按最近用过排序。"""
    lib = library(base)
    items = sorted(lib.items(),
                   key=lambda kv: float(kv[1].get("last_used") or 0), reverse=True)
    out = []
    for _key, item in items[:limit]:
        name = str(item.get("name") or "").strip()
        when = str(item.get("when") or "").strip()
        if name:
            out.append(f"{name}：{when}" if when else name)
    return out


def resolve(base, word: str) -> str | None:
    """名字或 key 都能认。认不出返回 None（她不认识这张，就当没发）。"""
    w = (word or "").strip().strip("「」\"'")
    if not w:
        return None
    lib = library(base)
    if w in lib:
        return w
    for key, item in lib.items():
        if str(item.get("name") or "").strip() == w:
            return key
    # 「猫猫无语」写成「猫猫」也算——前缀能唯一对上就认
    hits = [k for k, v in lib.items() if str(v.get("name") or "").startswith(w)]
    return hits[0] if len(hits) == 1 else None


def touch(base, key: str) -> None:
    """记一次使用，决定下次进不进提示词。"""
    data = load(base)
    item = data.get(key)
    if not isinstance(item, dict):
        return
    item["used"] = int(item.get("used") or 0) + 1
    item["last_used"] = _now()
    save(base, data)


def path_of(base, key: str) -> Path | None:
    item = load(base).get(key) or {}
    f = root(base) / str(item.get("file") or "")
    return f if f.is_file() else None


def is_sticker_media(media: list[dict] | None) -> list[dict]:
    """这一轮里哪些是表情包（不是普通图）。"""
    out = []
    for m in media or []:
        if str(m.get("type") or "") != "image":
            continue
        if str(m.get("desc") or "").startswith(("表情包：", "表情包:")):
            if m.get("path"):
                out.append(m)
    return out


def _clip(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s[:n]


# 入库规格：240px、500KB。跟前面手工处理那批一致。
SIZE = 240
MAX_BYTES = 500 * 1024
_ANIM = (".gif", ".webp")


def normalize(path: Path, *, size: int = SIZE,
              max_bytes: int = MAX_BYTES) -> Path:
    """把一张图压到 240px、500KB 以内；本来就小就原样返回。

    动图保持动（先降帧率再降尺寸），静图直接缩放。
    没有 ffmpeg 就原样返回 —— 大图也能用，只是 QQ 发的时候要再缩一次。

    返回最终的文件路径（静图可能从 gif 之外改成 png/jpg，名字会变）。
    """
    try:
        if path.stat().st_size <= max_bytes:
            return path
    except OSError:
        return path
    ff = find_ffmpeg()
    if not ff:
        return path

    animated = path.suffix.lower() in _ANIM
    plans = ((size, 12), (size, 8), (200, 8), (160, 6)) if animated else ((size, 0),)
    for width, fps in plans:
        if animated:
            ext = ".gif"
            vf = (f"fps={fps},scale='min({width},iw)':-1:flags=lanczos,split[a][b];"
                  f"[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=bayer")
            args = ["-i", str(path), "-filter_complex", vf, "-loop", "0"]
        else:
            ext = ".jpg" if path.suffix.lower() in (".jpg", ".jpeg") else ".png"
            args = ["-i", str(path), "-vf", f"scale='min({width},iw)':-2",
                    "-frames:v", "1"]
            if ext == ".jpg":
                args += ["-q:v", "3"]
        out = path.with_name(path.stem + ".__norm" + ext)
        try:
            subprocess.run([ff, "-y"] + args + [str(out)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=60)
        except Exception:
            out.unlink(missing_ok=True)
            continue
        if out.exists() and 0 < out.stat().st_size <= max_bytes:
            final = path.with_suffix(ext)
            if final != path:
                path.unlink(missing_ok=True)
            out.replace(final)
            return final
        out.unlink(missing_ok=True)
    return path


_DIGEST: dict[str, str] = {}


def digest(path: Path) -> str:
    """文件的 md5，按 mtime+大小缓存 —— 判断「这张是不是同一张图」。"""
    try:
        st = Path(path).stat()
    except OSError:
        return ""
    key = f"{path}|{st.st_mtime_ns}|{st.st_size}"
    hit = _DIGEST.get(key)
    if hit:
        return hit
    h = hashlib.md5()
    try:
        with Path(path).open("rb") as f:
            for block in iter(lambda: f.read(1 << 16), b""):
                h.update(block)
    except OSError:
        return ""
    val = h.hexdigest()
    _DIGEST[key] = val
    return val


def collect(base, raw: str, *, src: Path | None, from_uid: str = "",
            turn_id: str = "") -> str:
    """收下一张表情包。raw 是 `名字｜什么时候用` 那一段。

    返回一句给她看的话（成功/为什么没收）。不收就什么都不写。
    """
    parts = re.split(r"[｜|]", raw, maxsplit=1)
    name = _clip(parts[0], 12)
    when = _clip(parts[1], 40) if len(parts) > 1 else ""
    if not name:
        return "（没收：得先给它起个名字。）"
    if src is None or not Path(src).is_file():
        return "（没收：这一轮没有表情包可收。）"

    data = load(base)
    for key, item in data.items():
        if str(item.get("name") or "").strip() == name:
            return f"（没收：「{name}」你已经有一张了。）"
    # 同一张图换个名字也别收第二遍。
    # 注意：存进来的图可能被 normalize 压过，字节和原图不一样了 ——
    # 所以比的是「原图指纹」，记在 src 里；老条目没有 src 才退回去算文件本身。
    src_digest = digest(Path(src))
    if src_digest:
        for key, item in data.items():
            have = str(item.get("src") or "")
            if have:
                if have == src_digest:
                    return f"（这张你收过了，叫「{item.get('name')}」。）"
                continue
            f = root(base) / str(item.get("file") or "")
            if f.is_file() and digest(f) == src_digest:
                return f"（这张你收过了，叫「{item.get('name')}」。）"

    # 淘汰最久没用的，再收新的
    if len(data) >= MAX_LIB:
        old = sorted(data.items(), key=lambda kv: float(kv[1].get("last_used") or 0))
        for key, _item in old[:len(data) - MAX_LIB + 1]:
            data.pop(key, None)

    key = f"col{time.time_ns()}"
    ext = Path(src).suffix.lower()
    if ext not in (".gif", ".png", ".jpg", ".jpeg", ".webp"):
        ext = ".png"
    dst = root(base) / f"{key}{ext}"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    dst = normalize(dst)          # 收进来的大图就地压成 240px / 500KB

    data[key] = {
        "file": dst.name, "name": name, "when": when,
        "from": str(from_uid or ""), "turn": str(turn_id or ""),
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "src": src_digest,          # 原图指纹，用来判断「是不是同一张」
        "used": 0, "last_used": _now(),
    }
    save(base, data)
    return f"（收下了：「{name}」）"


def strip_marks(text: str) -> str:
    """把标记从正文里摘掉。"""
    out = SEND.sub("", text or "")
    out = KEEP.sub("", out)
    out = SHOW_DRAW.sub("", out)
    out = DRAW.sub("", out)
    return VOICE.sub("", out).strip()


class StickerEvent(str):
    """流里夹带的一条「她发了张表情包」。

    故意做成 str 子类、内容是空串：老的消费方（qqbot 的 "".join(parts)）
    照旧拿到 ""，不会因为多了个事件就崩掉。
    """

    def __new__(cls, key: str, path: str = "", name: str = ""):
        obj = super().__new__(cls, "")
        obj.key = str(key)
        obj.path = str(path)
        obj.name = str(name)
        return obj


_MARKS = (("表情", SEND), ("收藏", KEEP), ("语音", VOICE),
          ("画画", DRAW), ("发画", SHOW_DRAW))


class MarkerFilter:
    """边生成边把 [表情:…] / [收藏:…] 摘掉，别人看不到这几个字。

    只认这两个前缀：看见「[」先压住，等到「]」或者压满 60 个字符再决定。
    摘下来的内容进 actions，正文照常往外吐。
    """

    def __init__(self) -> None:
        self.buf = ""
        self.actions: list[tuple[str, str]] = []
        self._closed = False

    def feed(self, chunk: str) -> str:
        if self._closed:
            return ""
        self.buf += str(chunk or "")
        return self._run(False)

    def flush(self) -> str:
        if self._closed:
            return ""
        self._closed = True
        return self._run(True)

    def _run(self, final: bool) -> str:
        s = self.buf
        i, out = 0, []
        n = len(s)
        while i < n:
            c = s[i]
            if c == "[":
                j = s.find("]", i)
                if j == -1:
                    if final or n - i > 170:   # 画画的描述可以很长
                        out.append(c)
                        i += 1
                        continue
                    break                       # 可能还没写完，等
                body = s[i + 1:j]
                hit = None
                for kind, pat in _MARKS:
                    m = pat.fullmatch(s[i:j + 1])
                    if m:
                        # 有的标记没有参数（比如 [画画]、[语音]）
                        hit = (kind, m.group(1) if m.groups() else "")
                        break
                if hit:
                    self.actions.append(hit)
                    i = j + 1
                    continue
                out.append(c)
                i += 1
                continue
            out.append(c)
            i += 1
        self.buf = s[i:]
        return "".join(out)
