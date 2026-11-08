"""where.py — 这台机器现在从哪儿上网。

只做一件事：拿公网 IP → 换成中文地名，缓存起来。
不给模型看 IP —— 对她没意义，还会被念出来、被存进记忆。

为什么不用 ip-api.com：
    它把国内运营商 IP 全标成北京，实测同一个 IP（江西南昌）
    它说「北京市 金融街」，ipinfo 说「Shanghai」，全错。
    zxinc 和百度都说「江西 南昌」，所以改用这两个中文库，互相验证。

设计：
  · 结果缓存在 data/state.json 的 "where" 字段里，进程重启也算数
  · 过期（默认 30 分钟）时**后台刷新**，当前这轮先用旧值 —— 不能为了查位置让对话等半秒
  · 一次都没有过（第一次启动）才同步查一次
  · 两个源都拿不到就返回 None，提示词里那段直接不出现
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.request

# 中文库 A：给「中国–江西–南昌」+ 运营商
ZXINC = "https://ip.zxinc.org/api.php?type=json"
# 中文库 B：给「江西省南昌市 移动」
BAIDU = ("https://sp0.baidu.com/8aQDcjqpAAV3otqbppnN2DJv/api.php"
         "?query={ip}&resource_id=6006&oe=utf8")

SPLIT = re.compile(r"[–\-—/]")
SUFFIX = re.compile(r"(特别行政区|自治区|自治州|地区|省|市|县|区)$")


def _get(url: str, timeout: float = 6.0) -> dict | None:
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Accept": "application/json, text/plain, */*",
        })
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None


def _clean(name: str) -> str:
    """去掉「省 / 市 / 自治区」这类后缀，好做比较。"""
    return SUFFIX.sub("", str(name or "").strip())


def _zxinc() -> dict | None:
    """源 A：中国–江西–南昌 移动"""
    d = _get(ZXINC)
    if not d:
        return None
    data = d.get("data") or {}
    loc = str(data.get("country") or "").strip()
    if not loc:
        return None
    parts = [p.strip() for p in SPLIT.split(loc) if p.strip()]
    parts = [p for p in parts if p not in ("中国", "中华人民共和国")]
    return {
        "region": parts[0] if parts else "",
        "city": parts[1] if len(parts) > 1 else "",
        "isp": str(data.get("local") or "").strip(),
        "ip": ((data.get("ip") or {}).get("query") or data.get("myip") or ""),
        "src": "zxinc",
    }


def _baidu(ip: str) -> dict | None:
    """源 B：江西省南昌市 移动"""
    if not ip:
        return None
    d = _get(BAIDU.format(ip=ip))
    if not d:
        return None
    rows = d.get("data") or []
    if not rows:
        return None
    loc = str(rows[0].get("location") or "").strip()
    if not loc:
        return None
    head, _, isp = loc.partition(" ")
    m = re.match(r"^(.+?(?:省|自治区|特别行政区))?(.+?(?:市|自治州|地区))?$", head)
    region = _clean(m.group(1)) if m and m.group(1) else ""
    city = _clean(m.group(2)) if m and m.group(2) else ""
    if not region and not city:
        region = _clean(head)
    return {"region": region, "city": city, "isp": isp.strip(), "src": "baidu"}


def _fetch(timeout: float = 8.0) -> dict | None:
    a = _zxinc()
    b = _baidu(a["ip"]) if a and a.get("ip") else None

    if a and b and a.get("city") and b.get("city"):
        agree = _clean(a["city"]) == _clean(b["city"])
        city = a["city"] if agree else ""      # 打架就只报省，别把错的市说出去
        region = a.get("region") or b.get("region")
        src = "zxinc+baidu"
    elif a:
        city, region, src = a.get("city", ""), a.get("region", ""), "zxinc"
    elif b:
        city, region, src = b.get("city", ""), b.get("region", ""), "baidu"
    else:
        return None

    return {
        "country": "中国",
        "region": region,
        "city": city,
        "isp": (a or {}).get("isp") or (b or {}).get("isp") or "",
        "ip": (a or {}).get("ip") or "",
        "src": src,
        "ts": time.time(),
    }


def pretty(w: dict | None) -> str:
    """给模型看的一句：省 + 市，去重。"""
    if not w:
        return ""
    parts = []
    for k in ("region", "city"):
        v = (w.get(k) or "").strip()
        if v and v not in parts:
            parts.append(v)
    return " ".join(parts)


class Geo:
    def __init__(self, store, ttl: float = 1800.0):
        self.store = store
        self.ttl = float(ttl)
        self._lock = threading.Lock()
        self._busy = False
        self._value: dict | None = None
        self._load()

    # ------------------------------------------------------------ 存取

    def _load(self) -> None:
        try:
            w = self.store.state().get("where")
            if isinstance(w, dict) and (w.get("city") or w.get("region")):
                self._value = w
        except Exception:
            self._value = None

    def _save(self, w: dict) -> None:
        try:
            st = self.store.state()
            st["where"] = w
            self.store.save_state(st)
        except Exception:
            pass

    def _stale(self, w: dict | None) -> bool:
        if not w:
            return True
        if not w.get("src"):
            return True          # 老格式（ip-api 那套）一律当过期，重查
        try:
            return (time.time() - float(w.get("ts") or 0)) > self.ttl
        except (TypeError, ValueError):
            return True

    # ------------------------------------------------------------ 对外

    def get(self) -> dict | None:
        """当前最好的一份。过期就在后台刷新，这一轮不等。"""
        w = self._value
        if self._stale(w):
            self._kick()
        return w

    def _kick(self) -> None:
        with self._lock:
            if self._busy:
                return
            self._busy = True

        def run() -> None:
            try:
                got = _fetch()
                if got:
                    self._value = got
                    self._save(got)
            finally:
                with self._lock:
                    self._busy = False

        threading.Thread(target=run, daemon=True, name="geo").start()

    def block_until_ready(self, timeout: float = 5.0) -> dict | None:
        """第一次启动时用：等一会，拿不到就算了。"""
        if self._value and not self._stale(self._value):
            return self._value
        got = _fetch(timeout)
        if got:
            self._value = got
            self._save(got)
        return self._value
