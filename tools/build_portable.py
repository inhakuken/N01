# -*- coding: utf-8 -*-
"""把 空 · Kong 打成一个 Windows 免安装包（国内镜像版）。

    py -3 tools/build_portable.py            # 构建 + 自检 + 打包
    py -3 tools/build_portable.py --no-zip   # 只构建，方便调试

依赖：
  · Python 3.12.10 embeddable —— npmmirror
  · pip 包 —— 阿里云 PyPI 镜像
  · ffmpeg —— 从 imageio-ffmpeg 的 wheel 里取静态 exe（省掉一次 190MB 下载）

产物：dist/N01-win64-<日期>.zip
"""
from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent          # tools/
ROOT = HERE.parent                              # 仓库根目录
ASSETS = HERE / "portable"
BUILD = ROOT / "build" / "portable"
DL = BUILD / "dl"
APP = BUILD / "N01-win64"
RUNTIME = APP / "runtime"
SITE = RUNTIME / "Lib" / "site-packages"
WHEELS = BUILD / "wheels"
DIST = ROOT / "dist"

PY_URL = "https://registry.npmmirror.com/-/binary/python/3.12.10/python-3.12.10-embed-amd64.zip"
PIP_INDEX = "https://mirrors.aliyun.com/pypi/simple/"
PY_VER, TAG, PLAT = "3.12", "cp312", "win_amd64"
PKGS = ["pillow", "numpy", "websockets"]
FFMPEG_WHEEL = "imageio-ffmpeg"


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    print("+", " ".join(str(c) for c in cmd))
    return subprocess.run([str(c) for c in cmd], check=True, **kw)


def download(url: str, dst: Path) -> None:
    if dst.exists() and dst.stat().st_size > 1_000_000:
        print(f"cached {dst.name}")
        return
    print(f"download {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "N01-build/1.0"})
    with urllib.request.urlopen(req, timeout=120) as r, open(dst, "wb") as f:
        shutil.copyfileobj(r, f)
    print(f"  {dst.name} {dst.stat().st_size / 1048576:.1f} MB")


def unzip(src: Path, dst: Path) -> None:
    with zipfile.ZipFile(src) as z:
        z.extractall(dst)


def build_runtime() -> None:
    print("\n== runtime ==")
    DL.mkdir(parents=True, exist_ok=True)
    py_zip = DL / "python-embed.zip"
    download(PY_URL, py_zip)
    if RUNTIME.exists():
        shutil.rmtree(RUNTIME)
    RUNTIME.mkdir(parents=True)
    unzip(py_zip, RUNTIME)

    pth = next(RUNTIME.glob("python*._pth"))
    pth.write_text(
        "python312.zip\n"
        ".\n"
        "Lib\\site-packages\n"
        "import site\n",
        encoding="utf-8",
    )
    SITE.mkdir(parents=True, exist_ok=True)
    (SITE / "sitecustomize.py").write_text(
        '"""便携版：把 N-01 根目录加进 sys.path，好让 runtime 里的 python 直接 import app。"""\n'
        "import sys\n"
        "from pathlib import Path\n"
        "\n"
        "_root = str(Path(__file__).resolve().parents[3])\n"
        "if _root not in sys.path:\n"
        "    sys.path.insert(0, _root)\n",
        encoding="utf-8",
    )

    # numpy / Pillow 在干净的 Windows 上可能要 vcruntime140_1
    for dll in ("vcruntime140_1.dll", "vcruntime140.dll"):
        src = Path(r"C:\Windows\System32") / dll
        if src.is_file() and not (RUNTIME / dll).exists():
            shutil.copyfile(src, RUNTIME / dll)
            print("  +", dll)


def build_wheels() -> None:
    print("\n== wheels ==")
    if WHEELS.exists() and list(WHEELS.glob("numpy-*.whl")):
        print("cached wheels: 跳过下载")
    else:
        if WHEELS.exists():
            shutil.rmtree(WHEELS)
        WHEELS.mkdir()
        run([sys.executable, "-m", "pip", "download", "-d", str(WHEELS),
             "-i", PIP_INDEX, "--no-cache-dir",
             "--only-binary=:all:", "--platform", PLAT,
             "--python-version", PY_VER, "--implementation", "cp", "--abi", TAG,
             *PKGS, FFMPEG_WHEEL])
    for w in sorted(WHEELS.iterdir()):
        print(f"  {w.name}  {w.stat().st_size / 1048576:.1f} MB")

    run([sys.executable, "-m", "pip", "install", "--no-index",
         "--find-links", str(WHEELS), "--target", str(SITE),
         "--platform", PLAT, "--python-version", PY_VER,
         "--implementation", "cp", "--abi", TAG,
         "--only-binary=:all:", "--upgrade", *PKGS])


def extract_ffmpeg() -> None:
    print("\n== ffmpeg ==")
    wheel = next(WHEELS.glob("imageio_ffmpeg-*.whl"))
    with zipfile.ZipFile(wheel) as z:
        name = next(n for n in z.namelist()
                    if n.endswith(".exe") and "/binaries/" in n)
        with z.open(name) as f, open(RUNTIME / "ffmpeg.exe", "wb") as out:
            shutil.copyfileobj(f, out)
    print(f"  {name} -> runtime/ffmpeg.exe "
          f"({(RUNTIME / 'ffmpeg.exe').stat().st_size / 1048576:.1f} MB)")


def build_app() -> None:
    print("\n== app ==")
    APP.mkdir(parents=True, exist_ok=True)

    # 只导出 git 里跟踪的文件：天然不含 config.json / accounts.json / data / 表情包图
    archive = BUILD / "app.zip"
    run(["git", "-C", str(ROOT), "archive", "--format=zip", "-o", str(archive), "HEAD"])
    unzip(archive, APP)
    archive.unlink()

    # SILK 编解码在 qqbot/vendor，不在仓库里，单独拷
    vendor_src = ROOT / "qqbot" / "vendor"
    if vendor_src.is_dir():
        shutil.copytree(vendor_src, APP / "qqbot" / "vendor")
        print("  vendor: OK")

    shutil.copyfile(ASSETS / "README-PORTABLE.txt", APP / "README-PORTABLE.txt")
    shutil.copyfile(ASSETS / "THIRD-PARTY.md", APP / "THIRD-PARTY.md")

    # 批处理必须是 CRLF：LF 的 .bat 会被 cmd 解析错（实测报 'ython' 不是命令）
    bat = (ASSETS / "launcher.bat").read_bytes()
    bat = bat.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    (APP / "启动.bat").write_bytes(bat)


def smoke_test() -> None:
    print("\n== smoke test ==")
    py = RUNTIME / "python.exe"
    run([py, "-c", "import PIL, numpy, websockets; print('py ok', PIL.__version__, numpy.__version__, websockets.__version__)"],
        cwd=APP)
    run([py, "-c", "import app.server; print('import app ok')"], cwd=APP)
    run([RUNTIME / "ffmpeg.exe", "-version"], cwd=APP, stdout=subprocess.DEVNULL)
    run([py, "-c",
         "import os; os.environ['PATH']=r'%s'+os.environ['PATH']; "
         "from app.media import find_ffmpeg; print('ffmpeg:', find_ffmpeg())" % RUNTIME],
        cwd=APP)


def make_zip() -> Path:
    print("\n== zip ==")
    DIST.mkdir(parents=True, exist_ok=True)
    out = DIST / f"N01-win64-{time.strftime('%Y%m%d')}.zip"
    if out.exists():
        out.unlink()
    files = [p for p in APP.rglob("*") if p.is_file()]
    total = sum(p.stat().st_size for p in files)
    print(f"{len(files)} files, {total / 1048576:.1f} MB raw")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for i, p in enumerate(files, 1):
            z.write(p, Path(APP.name) / p.relative_to(APP))
            if i % 1000 == 0:
                print(f"  {i}/{len(files)}")
    size = out.stat().st_size
    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    print(f"\n{out}\n{size / 1048576:.1f} MB\nsha256 {digest}")
    (DIST / "SHA256SUMS.txt").write_text(f"{digest}  {out.name}\n", encoding="utf-8")
    return out


def main() -> None:
    if APP.exists():
        shutil.rmtree(APP)
    build_runtime()
    build_wheels()
    extract_ffmpeg()
    build_app()
    smoke_test()
    if "--no-zip" not in sys.argv:
        make_zip()


if __name__ == "__main__":
    main()
