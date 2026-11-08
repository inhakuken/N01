"""draw.py — 让空把脑子里想到的画出来（文生图）。

她自己决定要不要画：正文里带 `[画画:描述]` 就说明这一条要配一张画。
engine 把标记摘掉，把描述丢进这里，拿回一张图，网页和 QQ 各自去用。

走火山方舟的 Seedream（doubao-seedream-5-0-260128，同步接口，5～15 秒出图）。
同一句描述只画一次（按 hash 缓存），也省点钱。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

ARK = "https://ark.cn-beijing.volces.com/api/v3"


def enabled(cfg: dict) -> bool:
    return bool(cfg.get("draw_enabled")) and bool(_key(cfg))


def _key(cfg: dict) -> str:
    return str(cfg.get("draw_api_key") or "").strip()


def _model(cfg: dict) -> str:
    return str(cfg.get("draw_model") or "doubao-seedream-5-0-260128").strip()


def _size(cfg: dict) -> str:
    return str(cfg.get("draw_size") or "2048x2048").strip()


def _negative(cfg: dict) -> str:
    """反向提示词：压掉「太专业」的味道。"""
    return str(cfg.get("draw_negative") or "").strip()


def _prefix(cfg: dict) -> str:
    """画风前缀：代码加的，不靠她描述。"""
    return str(cfg.get("draw_prefix") or "").strip()


def _clean(prompt: str) -> str:
    s = re.sub(r"\s+", " ", str(prompt or "")).strip(" ，,。.")
    return s[:600]


def _post(url: str, payload: dict, key: str, timeout: int = 180) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + key,
                 "Content-Type": "application/json"},
        method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _render_ark(full: str, cfg: dict, key: str) -> str:
    """火山方舟：同步接口，一次请求直接拿图片 URL。"""
    payload = {
        "model": _model(cfg),
        "prompt": full,
        "size": _size(cfg),
        "n": 1,
        "response_format": "url",
        "watermark": False,      # 默认 True，会盖一层水印，必须关
    }
    neg = _negative(cfg)
    if neg:
        payload["negative_prompt"] = neg
    # 注意：seedream-flash 不支持 guidance_scale，带上就是 400
    last = ""
    d = None
    for attempt in range(3):
        try:
            d = _post(f"{ARK}/images/generations", payload, key)
            break
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            last = f"{e.code} {body}"
            # 方舟偶尔会拿「未开通」当限流的回话，隔两秒重试
            if attempt < 2:
                time.sleep(2 + attempt * 2)
                continue
        except Exception as e:      # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
            if attempt < 2:
                time.sleep(2 + attempt * 2)
                continue
    if d is None:
        print(f"[draw] ark 失败：{last}", flush=True)
        return ""
    data = d.get("data") or []
    if not data:
        print(f"[draw] ark 没有图：{str(d)[:200]}", flush=True)
        return ""
    return str(data[0].get("url") or "")


def render(prompt: str, cfg: dict, base: Path) -> Path | None:
    """画一张，返回图片路径；失败返回 None（这一轮就只发文字）。"""
    key = _key(cfg)
    if not key:
        return None
    desc = _clean(prompt)
    if not desc:
        return None

    # 画风由代码加在前面，她的描述跟在后面
    head = _prefix(cfg)
    full = f"{head}，{desc}" if head else desc
    tag = hashlib.md5(
        f"{_model(cfg)}|{_size(cfg)}|{full}".encode("utf-8")).hexdigest()[:16]
    out_dir = base / "drawings" / time.strftime("%Y-%m")
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{tag}.jpg"
    if out.exists() and out.stat().st_size > 0:
        return out

    url = _render_ark(full, cfg, key)
    if not url:
        return None

    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=120) as r:
            data = r.read()
        if not data:
            raise RuntimeError("空文件")
        out.write_bytes(data)
        return out
    except Exception as e:      # noqa: BLE001
        print(f"[draw] 下载失败：{type(e).__name__}: {e}", flush=True)
        out.unlink(missing_ok=True)
        return None


def library(base: Path) -> list[dict]:
    """她画过的所有画（data/drawings.jsonl），新的在后。"""
    p = Path(base) / "data" / "drawings.jsonl"
    out: list[dict] = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                out.append(json.loads(line))
    except (OSError, ValueError):
        return []
    return out


def recent(base: Path, limit: int = 5, hours: float = 168.0,
           idle_only: bool = True) -> list[dict]:
    """最近画过的（默认只要空闲时画的），带时间和路径。"""
    cutoff = time.time() - hours * 3600
    rows = []
    for r in library(base):
        if idle_only and not r.get("idle"):
            continue
        try:
            ts = datetime.fromisoformat(str(r.get("ts") or "")).timestamp()
        except (TypeError, ValueError):
            continue
        if ts >= cutoff and (Path(base) / str(r.get("path") or "")).is_file():
            rows.append(r)
    return rows[-limit:]


def pick(base: Path, keyword: str = "") -> dict | None:
    """按她说的选一张旧画。

    认三种写法：
      「」         → 最近那张
      「2」/「第2张」→ 倒数第 2 张
      「猫」       → 描述里带「猫」的；对不上就按字重合度挑最像的
    """
    rows = [r for r in library(base)
            if (Path(base) / str(r.get("path") or "")).is_file()]
    if not rows:
        return None
    kw = str(keyword or "").strip()
    if not kw:
        return rows[-1]

    m = re.fullmatch(r"第?\s*(\d{1,2})\s*张?", kw)
    if m:
        i = int(m.group(1))
        return rows[-i] if 1 <= i <= len(rows) else None

    hit = [r for r in rows if kw in str(r.get("prompt") or "")]
    if hit:
        return hit[-1]

    def score(r: dict) -> int:
        text = str(r.get("prompt") or "")
        return sum(1 for ch in set(kw) if ch in text)

    best = max(rows, key=score)
    return best if score(best) >= 2 else None


def status(cfg: dict) -> dict:
    """给网页看的状态：有没有 key、开没开、用哪个模型/尺寸。不回 key 本身。"""
    return {
        "has_key": bool(_key(cfg)),
        "enabled": enabled(cfg),
        "model": _model(cfg),
        "size": _size(cfg),
    }


class DrawEvent(str):
    """她画了一张图。内容是个空串（不污染正文），身上挂着图片路径。"""

    def __new__(cls, path: str, prompt: str = ""):
        obj = super().__new__(cls, "")
        obj.path = str(path or "")
        obj.prompt = str(prompt or "")
        return obj
