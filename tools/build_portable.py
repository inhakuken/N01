# -*- coding: utf-8 -*-
r"""把 AI 伴侣打成一个 Windows 免安装便携包。

    .\.venv\Scripts\python.exe tools\build_portable.py
    .\.venv\Scripts\python.exe tools\build_portable.py --no-zip

产物：dist/N01-win64-<版本>.zip

做的是“打包运行时”，不是编译：
  · 内置 python.org 的 Windows embeddable Python 3.12
  · 把 requirements.txt 里的依赖装进 runtime/Lib/site-packages
  · 复制当前项目源码、静态文件、提示词和工具
  · 用启动.bat 调用 runtime\python.exe run.py

不包含：.venv、data、memory/data、个人角色人设、API Key、聊天记录。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BUILD = ROOT / "build" / "portable"
DL = BUILD / "dl"
WHEELS = BUILD / "wheels"
DIST = ROOT / "dist"
ASSETS = HERE / "portable"

PY_VERSION = "3.12.10"
PY_URL = (
    "https://registry.npmmirror.com/-/binary/python/"
    f"{PY_VERSION}/python-{PY_VERSION}-embed-amd64.zip"
)
PY_TAG = "cp312"
PLATFORM = "win_amd64"
# 国内镜像；可用 PIP_INDEX_URL 覆盖
PIP_INDEX = os.environ.get("PIP_INDEX_URL", "https://mirrors.aliyun.com/pypi/simple/")


def app_version() -> str:
    text = (ROOT / "app" / "__init__.py").read_text("utf-8")
    m = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    if not m:
        raise SystemExit("读不到 app/__init__.py 里的 __version__")
    return m.group(1)


def run(cmd: list[str | Path], **kwargs) -> subprocess.CompletedProcess:
    print("+", " ".join(str(x) for x in cmd))
    return subprocess.run([str(x) for x in cmd], check=True, **kwargs)


def download(url: str, dst: Path) -> None:
    if dst.exists() and dst.stat().st_size > 1_000_000:
        print(f"cached {dst}")
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    print(f"download {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "AI-Companion-build/1.0"})
    with urllib.request.urlopen(req, timeout=180) as resp, dst.open("wb") as fh:
        shutil.copyfileobj(resp, fh)
    print(f"  {dst.name}: {dst.stat().st_size / 1048576:.1f} MB")


def unzip(src: Path, dst: Path) -> None:
    with zipfile.ZipFile(src) as zf:
        zf.extractall(dst)


def build_runtime(version: str, app: Path) -> Path:
    print("\n== runtime ==")
    runtime = app / "runtime"
    if runtime.exists():
        shutil.rmtree(runtime)
    runtime.mkdir(parents=True)
    py_zip = DL / f"python-{PY_VERSION}-embed-amd64.zip"
    download(PY_URL, py_zip)
    unzip(py_zip, runtime)

    pth = next(runtime.glob("python*._pth"))
    pth.write_text(
        "python312.zip\n"
        ".\n"
        "Lib\\site-packages\n"
        "import site\n",
        encoding="utf-8",
    )

    site = runtime / "Lib" / "site-packages"
    site.mkdir(parents=True, exist_ok=True)
    (site / "sitecustomize.py").write_text(
        '"""便携版：让 runtime 里的 Python 能找到项目根目录。"""\n'
        "import sys\n"
        "from pathlib import Path\n"
        "\n"
        "_root = str(Path(__file__).resolve().parents[3])\n"
        "if _root not in sys.path:\n"
        "    sys.path.insert(0, _root)\n",
        encoding="utf-8",
    )

    # Pillow / cryptography 在干净的 Windows 上可能需要 VC++ 运行库
    for dll in ("vcruntime140.dll", "vcruntime140_1.dll"):
        src = Path(r"C:\Windows\System32") / dll
        if src.is_file() and not (runtime / dll).exists():
            shutil.copyfile(src, runtime / dll)
            print("  +", dll)

    print("  runtime:", runtime)
    return runtime


def build_deps(runtime: Path) -> None:
    print("\n== dependencies ==")
    site = runtime / "Lib" / "site-packages"
    if WHEELS.exists():
        shutil.rmtree(WHEELS)
    WHEELS.mkdir(parents=True)

    common = [
        "--only-binary=:all:",
        "--platform", PLATFORM,
        "--python-version", "3.12",
        "--implementation", "cp",
        "--abi", PY_TAG,
        "--no-cache-dir",
    ]
    run([
        sys.executable, "-m", "pip", "download",
        "--dest", WHEELS,
        "-r", ROOT / "requirements.txt",
        "--index-url", PIP_INDEX,
        "--timeout", "60",
        "--retries", "5",
        *common,
    ])
    print(f"  {len(list(WHEELS.glob('*.whl')))} wheels")

    run([
        sys.executable, "-m", "pip", "install",
        "--no-index", "--find-links", WHEELS,
        "--target", site,
        "--upgrade",
        *common,
        "-r", ROOT / "requirements.txt",
    ])


def should_copy(rel: Path) -> bool:
    parts = rel.parts
    if not parts:
        return False
    if parts[0] in {".venv", "data", "build", "dist", ".git", "__pycache__"}:
        return False
    if parts[:2] == ("memory", "data"):
        return False
    if "__pycache__" in parts:
        return False
    if rel.suffix.lower() in {".pyc", ".pyo", ".log", ".zip", ".bak"}:
        return False
    if rel.name.startswith("tmp_"):
        return False
    if parts[0] == "prompts" and rel.name.startswith(("char_", "call_")):
        return rel.name == "call_example.md"
    return True


def build_app(app: Path) -> None:
    print("\n== app files ==")
    count = 0
    for src in ROOT.rglob("*"):
        if not src.is_file():
            continue
        rel = src.relative_to(ROOT)
        if not should_copy(rel):
            continue
        dst = app / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        count += 1
    print(f"  {count} files")

    # 便携版启动器必须是 CRLF
    launcher = (ASSETS / "launcher.bat").read_bytes()
    launcher = launcher.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    (app / "启动.bat").write_bytes(launcher)
    (app / "使用说明.txt").write_text(
        (ASSETS / "README-PORTABLE.txt").read_text("utf-8"),
        encoding="utf-8-sig",
    )


def smoke_test(app: Path, runtime: Path) -> None:
    print("\n== smoke ==")
    py = runtime / "python.exe"
    code = (
        "import sqlite3, ssl, zoneinfo; "
        "import fastapi, uvicorn, httpx, websockets, cryptography, PIL, multipart, tzdata; "
        "import app.main; "
        "print('imports OK', fastapi.__version__, uvicorn.__version__)"
    )
    run([py, "-c", code], cwd=app)
    run([py, "-m", "compileall", "-q", "app", "call", "memory"], cwd=app)
    print("  smoke OK")


def clean_caches(app: Path) -> None:
    """smoke test 会生成 __pycache__；不要把它们打进便携包。"""
    for path in list(app.rglob("__pycache__")):
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
    for path in list(app.rglob("*.pyc")):
        try:
            path.unlink()
        except OSError:
            pass


def make_zip(app: Path, version: str) -> Path:
    print("\n== zip ==")
    clean_caches(app)
    DIST.mkdir(parents=True, exist_ok=True)
    out = DIST / f"N01-win64-{version}.zip"
    if out.exists():
        out.unlink()
    files = [p for p in app.rglob("*") if p.is_file()]
    total = sum(p.stat().st_size for p in files)
    print(f"  {len(files)} files, {total / 1048576:.1f} MB raw")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for i, path in enumerate(files, 1):
            zf.write(path, Path(app.name) / path.relative_to(app))
            if i % 1000 == 0:
                print(f"  {i}/{len(files)}")
    size = out.stat().st_size
    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    print(f"  {out}\n  {size / 1048576:.1f} MB\n  sha256 {digest}")
    (DIST / "SHA256SUMS.txt").write_text(f"{digest}  {out.name}\n", encoding="utf-8")
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-zip", action="store_true")
    ap.add_argument("--keep", action="store_true", help="保留 build/portable 目录")
    args = ap.parse_args()

    version = app_version()
    app = BUILD / f"N01-win64-{version}"
    print(f"AI 伴侣 portable v{version}")
    print(f"build: {app}")
    if app.exists():
        shutil.rmtree(app)
    app.mkdir(parents=True)

    runtime = build_runtime(version, app)
    build_deps(runtime)
    build_app(app)
    smoke_test(app, runtime)

    if args.no_zip:
        clean_caches(app)
        print(f"\n只有目录：{app}")
        return
    out = make_zip(app, version)
    if not args.keep:
        shutil.rmtree(BUILD, ignore_errors=True)
        print("cleaned build/")
    print(f"\ndone: {out}")


if __name__ == "__main__":
    main()
