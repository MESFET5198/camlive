#!/usr/bin/env python3
"""Windows 安装包冒烟测试(GitHub Actions 的 Windows 机器上运行, 没有真摄像头)。

用法: python smoke_test.py <解压后的 camlive 目录>
  1. 用自带 Python 启动启动器, 等网页起来
  2. 读设置页(DirectShow 摄像头/麦克风枚举不能报错)
  3. 起一个模拟的网络 MJPEG 摄像头 + 模拟 Moonraker 打印机
  4. 通过网页接口添加摄像头: H264(HLS + WebRTC) 和 MJPEG 两种模式, 检查都出画面
  5. 测试打印机连接
  6. 结束启动器, 检查 ffmpeg / mediamtx 子进程都跟着退出
"""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.abspath(sys.argv[1])
PORT = 8081
B = "http://127.0.0.1:%d" % PORT
FAKE = 18097
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def api(path, body=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(B + path, data=data, method="POST" if data else "GET")
    if data:
        req.add_header("Content-Type", "application/json")
    with opener.open(req, timeout=timeout) as r:
        raw = r.read()
        return json.loads(raw) if "json" in r.headers.get("Content-Type", "") else raw


def wait(cond, secs, what):
    t = time.time()
    while time.time() - t < secs:
        try:
            v = cond()
            if v:
                return v
        except Exception:
            pass
        time.sleep(1)
    raise AssertionError("超时: " + what)


def fake_servers():
    jpg = os.path.join(ROOT, "smoke.jpg")
    subprocess.run([os.path.join(ROOT, "ffmpeg", "ffmpeg.exe"), "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc=s=640x480", "-frames:v", "1", jpg], check=True)
    frame = open(jpg, "rb").read()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def j(self, o):
            b = json.dumps(o).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            if self.path.startswith("/printer/info"):
                return self.j({"result": {"state": "ready", "hostname": "fake", "software_version": "v0"}})
            if self.path.startswith("/printer/objects/query"):
                return self.j({"result": {"status": {"print_stats": {"state": "standby", "filename": "",
                                                                     "print_duration": 0, "info": {}},
                                                     "display_status": {"progress": 0}, "virtual_sdcard": {},
                                                     "heater_bed": {}, "extruder": {}}}})
            if self.path.startswith(("/server/history", "/server/files")):
                return self.j({"result": {"jobs": []}})
            if "snapshot" in self.path:
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(frame)))
                self.end_headers()
                self.wfile.write(frame)
                return
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace;boundary=b")
            self.end_headers()
            try:
                while True:
                    self.wfile.write(b"--b\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(frame)
                                     + frame + b"\r\n")
                    time.sleep(0.1)
            except OSError:
                pass

    srv = ThreadingHTTPServer(("127.0.0.1", FAKE), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()


def procs(name):
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq %s" % name, "/FO", "CSV", "/NH"],
                         capture_output=True, text=True).stdout
    return out.count('"%s"' % name)


def dump_logs():
    d = os.path.join(ROOT, "logs")
    for fn in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        print("----- logs/%s -----" % fn)
        with open(os.path.join(d, fn), "rb") as f:
            print(f.read()[-4000:].decode("utf-8", "replace"))


def main():
    fake_servers()
    py = os.path.join(ROOT, "python", "python.exe")
    log = open(os.path.join(ROOT, "launcher.log"), "wb")
    lp = subprocess.Popen([py, os.path.join(ROOT, "app", "launcher.py"), str(PORT), "--no-browser"],
                          cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
    ok = False
    try:
        info = wait(lambda: api("/api/info"), 60, "网页启动")
        print("[ok] 网页已启动:", info)

        s = api("/api/settings")
        print("[ok] 摄像头列表:", s["devices"], " 麦克风列表:", s["audio_devices"])
        assert isinstance(s["devices"], list) and isinstance(s["audio_devices"], list)
        assert s["cameras"] == [], "首次启动应当没有摄像头"

        r = api("/api/settings/test-printer", {"url": "127.0.0.1:%d" % FAKE})
        print("[ok] 测试打印机:", r)
        assert r.get("ok") and r.get("hostname") == "fake"

        dev = "http://127.0.0.1:%d/webcam/?action=stream" % FAKE
        api("/api/settings/cameras", {"id": "h264", "name": "测试 H264", "device": dev, "mode": "h264",
                                      "width": 640, "height": 480, "fps": 10, "bitrate": "1M", "webrtc": True,
                                      "printer": "http://127.0.0.1:%d" % FAKE})
        api("/api/settings/cameras", {"id": "mj", "name": "测试 MJPEG", "device": dev, "mode": "mjpeg",
                                      "width": 640, "height": 480, "fps": 10})
        m3u8 = os.path.join(ROOT, "app", "h264.m3u8")
        wait(lambda: os.path.exists(m3u8) and "#EXTINF" in open(m3u8).read(), 90, "HLS 出画面")
        print("[ok] HLS 已生成:", open(m3u8).read().split("\n")[-3:])
        p = wait(lambda: json.load(opener.open("http://127.0.0.1:9997/v3/paths/get/h264", timeout=5)), 60,
                 "mediamtx 收到 WebRTC 推流")
        assert p.get("ready"), p
        print("[ok] mediamtx 收到推流:", p.get("tracks"))
        snap = wait(lambda: api("/preview/mj/snapshot"), 60, "MJPEG 快照")
        assert snap[:2] == b"\xff\xd8"
        print("[ok] MJPEG 快照 %d 字节" % len(snap))
        cams = api("/api/cams")
        print("[ok] 摄像头状态:", [(c["id"], c["online"]) for c in cams])
        assert any(c["id"] == "h264" and c["online"] for c in cams)
        ok = True
    finally:
        if not ok:
            log.flush()
            print("----- launcher.log -----")
            print(open(os.path.join(ROOT, "launcher.log"), "rb").read()[-6000:].decode("utf-8", "replace"))
            dump_logs()
        lp.kill()   # 模拟强制结束启动器
        lp.wait()
    time.sleep(3)
    left = procs("ffmpeg.exe"), procs("mediamtx.exe")
    print("启动器结束后残留进程 ffmpeg=%d mediamtx=%d" % left)
    assert left == (0, 0), "子进程没有跟着退出"
    print("全部通过")


if __name__ == "__main__":
    main()
