"""tts_launcher.py — 让 N-01 自己把本地语音服务管起来。

项目里带了 Faster Qwen3-TTS（`N01/tts/qwen3/`），这里负责：

  1. 探一下 9881 端口通不通（通了就什么都不做）
  2. 没通就用它自带的 python 起 `N01/tts/qwen3_server.py`，日志写 data/tts.log
  3. 等模型加载完（第一次 30～60 秒）
  4. N-01 退出时把它关掉（只关我们自己拉起来的）
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

_LOCK = threading.Lock()
_proc: subprocess.Popen | None = None
_state = {"busy": False, "ready": False, "error": ""}
_warmed = False


def _port(cfg: dict) -> int:
    try:
        return int(cfg.get("tts_qwen_port") or 9881)
    except (TypeError, ValueError):
        return 9881


def _port_open(port: int, host: str = "127.0.0.1") -> bool:
    s = socket.socket()
    s.settimeout(0.5)
    try:
        s.connect((host, port))
        return True
    except Exception:
        return False
    finally:
        s.close()


def _home(cfg: dict, base: Path) -> Path:
    raw = str(cfg.get("tts_qwen_home") or "tts/qwen3").strip()
    p = Path(raw)
    return p if p.is_absolute() else (base / p)


def _python(home: Path) -> Path:
    for rel in ("python/python.exe", "python/bin/python3", "python/bin/python"):
        p = home / rel
        if p.exists():
            return p
    return Path(sys.executable)


def status(cfg: dict | None = None) -> dict:
    port = _port(cfg or {})
    return {"running": _port_open(port), "port": port,
            "started_by_us": _proc is not None, **_state}


def start(cfg: dict, base: Path, wait: float = 120.0) -> bool:
    """确保语音服务在跑。返回 True 表示可用。"""
    global _proc
    port = _port(cfg)
    if _port_open(port):
        _state["ready"] = True
        return True
    if not cfg.get("tts_autostart", True):
        _state["error"] = "服务没起来，而且没开自动启动"
        return False

    with _LOCK:
        if _port_open(port):
            _state["ready"] = True
            return True
        if not (_proc is not None and _proc.poll() is None):
            home = _home(cfg, base)
            entry = base / "tts" / "qwen3_server.py"
            model = str(cfg.get("tts_qwen_model")
                        or "checkpoints/qwen3tts-1.7b-base")
            mp = Path(model)
            mp = mp if mp.is_absolute() else (home / mp)
            if not entry.exists():
                _state["error"] = f"找不到 {entry}"
                return False
            if not mp.exists():
                _state["error"] = f"找不到模型 {mp}"
                return False
            log_path = base / "data" / "tts.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log = open(log_path, "ab", buffering=0)
            cmd = [str(_python(home)), str(entry),
                   "--model", str(mp), "--port", str(port),
                   "--host", str(cfg.get("tts_qwen_host") or "127.0.0.1")]
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUNBUFFERED"] = "1"
            try:
                _proc = subprocess.Popen(
                    cmd, cwd=str(home), env=env, stdout=log,
                    stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except Exception as e:      # noqa: BLE001
                _state["error"] = f"启动失败：{e}"
                return False

    t0 = time.time()
    while time.time() - t0 < wait:
        if _port_open(port):
            _state["ready"] = True
            _state["error"] = ""
            return True
        if _proc is not None and _proc.poll() is not None:
            _state["error"] = f"进程退出了（码 {_proc.returncode}），看 data/tts.log"
            return False
        time.sleep(1.5)
    _state["error"] = f"{wait:.0f} 秒还没起来，看 data/tts.log"
    return False


def start_async(cfg: dict, base: Path) -> None:
    if not cfg.get("tts_enabled"):
        return
    # 用云端 TTS 时不要拉起本地进程
    if str(cfg.get("tts_provider") or "qwen3").strip() != "qwen3":
        return

    def _run():
        _state["busy"] = True
        try:
            if start(cfg, base):
                warmup(cfg, base)
        finally:
            _state["busy"] = False

    threading.Thread(target=_run, daemon=True, name="tts-launch").start()


def warmup(cfg: dict, base: Path) -> None:
    """预热：让首句别吃冷启动的亏。

    为什么要几种长度：TTS 用的是 CUDA graph，按输入形状捕获。只热一种长度，
    换个长度又要重新捕获——第一次真打电话就会卡在 6～7 秒。

    实测（4070，1.7B）：冷启动 6.6s → 热了 1.2s。
    """
    global _warmed
    with _LOCK:
        if _warmed:
            return
        _warmed = True

    port = _port(cfg)

    def _ref() -> tuple[str, str]:
        raw = str(cfg.get("tts_ref_audio") or "").strip()
        if not raw:
            return "", ""
        p = Path(raw)
        return (str(p if p.is_absolute() else (base / p)),
                str(cfg.get("tts_ref_text") or ""))

    ref_audio, ref_text = _ref()
    # 4 / 9 / 18 字：覆盖短句、常用句、长一点的句子
    for text in ("嗯。", "我在听你说呢。", "今天过得怎么样呀，你慢慢说。"):
        body = json.dumps({
            "text": text,
            "ref_audio": ref_audio,
            "ref_text": ref_text,
            "language": str(cfg.get("tts_language") or "Chinese"),
        }, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/tts", data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                r.read()
        except Exception:                                # noqa: BLE001
            pass


def stop() -> None:
    global _proc
    if _proc is None:
        return
    try:
        _proc.terminate()
        _proc.wait(timeout=8)
    except Exception:
        try:
            _proc.kill()
        except Exception:
            pass
    finally:
        _proc = None
