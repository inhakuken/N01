"""一键启动：PID 单实例锁 → 空闲端口 → 起服务 → 打开浏览器。"""
from __future__ import annotations

import argparse
import ctypes
import os
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_pid_lock(data_dir: Path) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    pid_path = data_dir / "app.pid"
    if pid_path.exists():
        try:
            old = int(pid_path.read_text(encoding="utf-8").strip() or 0)
        except ValueError:
            old = 0
        if old and old != os.getpid() and pid_alive(old):
            print(f"\n[×] 已经有一个实例在运行（PID {old}）。")
            print("    如果确认它已经卡死，删除下面的文件后重试：")
            print(f"    {pid_path}\n")
            raise SystemExit(2)
    pid_path.write_text(str(os.getpid()), encoding="utf-8")
    return pid_path


def free_port(host: str) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return sock.getsockname()[1]


def open_browser_later(url: str, delay: float = 1.8) -> None:
    def worker():
        time.sleep(delay)
        # Windows 上 os.startfile 最可靠；webbrowser 在无默认浏览器关联时会静默失败
        try:
            if os.name == "nt":
                os.startfile(url)  # type: ignore[attr-defined]
                return
            if webbrowser.open(url):
                return
        except Exception:
            pass
        try:
            subprocess.Popen(["cmd", "/c", "start", "", url], shell=False)
        except Exception:
            pass

    threading.Thread(target=worker, daemon=True).start()


def main() -> None:
    parser = argparse.ArgumentParser(description="AI 陪伴")
    parser.add_argument("--data", default=os.environ.get("AI_COMPANION_DATA", str(ROOT / "data")))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--demo", action="store_true", help="离线演示：示例数据；没配 Key 时用 Mock 模型")
    parser.add_argument("--mock", action="store_true", help="强制 Mock 模型（即使配了真实 Key，零花费）")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args()

    data_dir = Path(args.data).resolve()
    acquire_pid_lock(data_dir)

    from app.main import create_app
    from app.config import ConfigStore

    app = create_app(data_dir, demo=args.demo, force_mock=args.mock)
    ctx = app.state.ctx
    host = args.host
    # 端口优先级：命令行 --port > 配置 server.port > 随机空闲端口
    cfg_server_port = 0
    try:
        cfg_server_port = int((ctx.config.load().get("server") or {}).get("port") or 0)
    except Exception:
        cfg_server_port = 0
    port = args.port or cfg_server_port or free_port(host)
    ctx.port = port
    token = ConfigStore(data_dir).console_token()
    url = f"http://{host}:{port}/?token={token}"

    print(f"""
  AI 陪伴  ·  {'演示模式（不连 QQ、不花钱）' if args.demo else '正式模式'}
  数据目录 : {data_dir}
  控制台   : {url}
  Token    : {token}
  停止服务 : Ctrl+C
  提示     : 浏览器没自动打开时，手动复制上面的控制台地址到浏览器
""")
    if not args.no_browser:
        open_browser_later(url)

    import uvicorn

    try:
        uvicorn.run(
            app,
            host=host,
            port=port,
            log_level=args.log_level,
            access_log=False,
            workers=1,
            log_config=None,  # 交给我们自己的 logging（会写 data/logs/app.log）
        )
    except KeyboardInterrupt:
        pass
    finally:
        try:
            (data_dir / "app.pid").unlink(missing_ok=True)
        except OSError:
            pass


if __name__ == "__main__":
    main()
