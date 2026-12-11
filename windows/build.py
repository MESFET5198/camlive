#!/usr/bin/env python3
"""打包 camlive Windows 免安装版(自带 Python、ffmpeg、mediamtx)。

用法: python windows/build.py [输出目录, 默认 dist]
在 GitHub Actions 里运行(见 .github/workflows/windows.yml), 也可以在任意装了 Python 3 的电脑上运行。
生成 dist/camlive-windows-x64.zip, 解压后双击「启动camlive.bat」即可。
"""
import hashlib
import io
import json
import os
import shutil
import sys
import urllib.request
import zipfile

# 依赖版本固定, 升级时改这里
PYTHON_VER = "3.12.8"
FFMPEG_VER = "7.1.1"
MEDIAMTX_VER = "1.15.0"   # 与 compose.yml 里的 mediamtx 镜像版本一致

PYTHON_URL = "https://www.python.org/ftp/python/%s/python-%s-embed-amd64.zip" % (PYTHON_VER, PYTHON_VER)
FFMPEG_URL = ("https://github.com/GyanD/codexffmpeg/releases/download/%s/ffmpeg-%s-essentials_build.zip"
              % (FFMPEG_VER, FFMPEG_VER))
MEDIAMTX_URL = ("https://github.com/bluenviron/mediamtx/releases/download/v%s/mediamtx_v%s_windows_amd64.zip"
                % (MEDIAMTX_VER, MEDIAMTX_VER))

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = os.path.join(REPO, "windows")
CACHE = os.path.join(REPO, ".cache", "windows")

# app/ 里不需要的(Linux/Docker 专用或运行时生成的)
SKIP_APP = {"entrypoint.sh", "cam_ids.py", "cameras.json", "data", "logs", "__pycache__"}


def fetch(url):
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, url.rsplit("/", 1)[1])
    if not os.path.exists(path):
        print("下载", url, flush=True)
        req = urllib.request.Request(url, headers={"User-Agent": "camlive-build"})
        with urllib.request.urlopen(req, timeout=600) as r, open(path + ".part", "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
        os.replace(path + ".part", path)
    with open(path, "rb") as f:
        data = f.read()
    print("  %s  %.1f MB  sha256=%s" % (os.path.basename(path), len(data) / 1e6,
                                         hashlib.sha256(data).hexdigest()[:16]), flush=True)
    return zipfile.ZipFile(io.BytesIO(data))


def write_text(path, text, bom=False):
    """.bat 用 CRLF; 说明文件加 BOM, 老版本记事本也能正确显示中文"""
    data = text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8")
    with open(path, "wb") as f:
        f.write((b"\xef\xbb\xbf" if bom else b"") + data)


def main():
    out_dir = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(REPO, "dist"))
    stage = os.path.join(out_dir, "camlive")
    shutil.rmtree(stage, ignore_errors=True)
    os.makedirs(stage)

    # ---- Python 嵌入版 ----
    py = os.path.join(stage, "python")
    fetch(PYTHON_URL).extractall(py)
    # 嵌入版只按 ._pth 文件找模块: 加上 ..\app, server.py 才能 import 同目录的模块
    pth = [f for f in os.listdir(py) if f.endswith("._pth")][0]
    with open(os.path.join(py, pth), encoding="utf-8") as f:
        lines = [l.rstrip("\r\n") for l in f]
    if "..\\app" not in lines:
        lines.insert(lines.index(".") + 1 if "." in lines else 0, "..\\app")
    write_text(os.path.join(py, pth), "\n".join(lines) + "\n")

    # ---- ffmpeg(只要 ffmpeg.exe / ffprobe.exe) ----
    ff = os.path.join(stage, "ffmpeg")
    os.makedirs(ff)
    z = fetch(FFMPEG_URL)
    for n in z.namelist():
        base = n.rsplit("/", 1)[-1]
        if base in ("ffmpeg.exe", "ffprobe.exe") or base == "LICENSE":
            with z.open(n) as src, open(os.path.join(ff, base if base != "LICENSE" else "LICENSE.txt"), "wb") as dst:
                shutil.copyfileobj(src, dst)
    assert os.path.exists(os.path.join(ff, "ffmpeg.exe")), "ffmpeg.exe not found in archive"

    # ---- mediamtx ----
    mtx = os.path.join(stage, "mediamtx")
    os.makedirs(mtx)
    z = fetch(MEDIAMTX_URL)
    for n in z.namelist():
        if n.rsplit("/", 1)[-1] in ("mediamtx.exe", "LICENSE"):
            z.extract(n, mtx)
    shutil.copyfile(os.path.join(HERE, "mediamtx.yml"), os.path.join(mtx, "mediamtx.yml"))

    # ---- camlive 程序 ----
    app = os.path.join(stage, "app")
    shutil.copytree(os.path.join(REPO, "config"), app,
                    ignore=lambda d, names: [n for n in names if n in SKIP_APP or n.endswith((".m3u8", ".ts", ".pyc"))])
    shutil.copyfile(os.path.join(HERE, "launcher.py"), os.path.join(app, "launcher.py"))
    # 首次启动没有任何摄像头, 在网页「设置」里添加
    with open(os.path.join(app, "cameras.json"), "w", encoding="utf-8") as f:
        json.dump([], f)

    write_text(os.path.join(stage, "启动camlive.bat"),
               '@echo off\n'
               'chcp 65001 >nul\n'
               'title camlive\n'
               'cd /d "%~dp0"\n'
               '"%~dp0python\\python.exe" "%~dp0app\\launcher.py" %*\n'
               'echo.\n'
               'echo camlive 已退出, 按任意键关闭窗口\n'
               'pause >nul\n')
    with open(os.path.join(HERE, "README-Windows.txt"), encoding="utf-8") as f:
        write_text(os.path.join(stage, "使用说明.txt"), f.read(), bom=True)
    version = os.environ.get("CAMLIVE_VERSION", "dev")
    write_text(os.path.join(stage, "VERSION.txt"),
               "camlive %s\nPython %s / ffmpeg %s / mediamtx %s\n" % (version, PYTHON_VER, FFMPEG_VER, MEDIAMTX_VER))

    # ---- 打包 ----
    zpath = os.path.join(out_dir, "camlive-windows-x64.zip")
    if os.path.exists(zpath):
        os.remove(zpath)
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for root, _, files in os.walk(stage):
            for fn in files:
                p = os.path.join(root, fn)
                z.write(p, os.path.relpath(p, out_dir))
    print("完成: %s (%.1f MB)" % (zpath, os.path.getsize(zpath) / 1e6))


if __name__ == "__main__":
    main()
