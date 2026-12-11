"""拓竹(Bambu Lab) P1P / P1S / A1 / A1 mini 原生摄像头桥接。

这几款打印机的摄像头不是标准视频流: 局域网 6000 端口 TLS 连接, 发送 80 字节认证包
(用户名 bblp + 访问码), 之后打印机持续推送 [16 字节帧头 + JPEG]。帧率很低(约 1~5 fps)。

本模块在 camlive 进程里把它转成和 Crowsnest 一样的 MJPEG HTTP 接口(只监听本机):
  http://127.0.0.1:<端口>/bambu/<摄像头ID>/webcam/?action=stream    multipart MJPEG
  http://127.0.0.1:<端口>/bambu/<摄像头ID>/webcam/?action=snapshot  单张 JPEG
推流、延时摄影、MJPEG 预览都按「网络摄像头」处理, 不需要单独适配。
有人在看时才连接打印机, 没人用 30 秒后断开。

X1 / X1C / X1E / H2D 等机型的摄像头是标准 RTSPS, 不经过这里, ffmpeg 直接读
rtsps://bblp:<访问码>@<IP>:322/streaming/live/1 (打印机网络设置里打开「LAN Only Liveview」即可, 不需要开启局域网模式)。
"""
import re
import socket
import ssl
import struct
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_PORT = 6000
URL_RE = re.compile(r"^bambu://bblp:([A-Za-z0-9]{4,32})@([A-Za-z0-9.\-]{1,253})(?::(\d{1,5}))?/?$")
IDLE_SECONDS = 30


def parse(url):
    """bambu://bblp:<访问码>@<IP>[:端口] -> (host, port, code); 格式不对返回 None"""
    m = URL_RE.match(str(url or ""))
    if not m:
        return None
    return m.group(2), int(m.group(3) or DEFAULT_PORT), m.group(1)


def auth_packet(code, user="bblp"):
    return (struct.pack("<IIII", 0x40, 0x3000, 0, 0) +
            user.encode("ascii").ljust(32, b"\0") + code.encode("ascii").ljust(32, b"\0"))


def _read_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("打印机断开了连接(访问码不对, 或者其他程序占用了摄像头)")
        buf += chunk
    return bytes(buf)


class Bridge:
    """一台打印机的摄像头连接: 后台线程收帧, 保存最新一帧"""

    def __init__(self, cid, host, port, code):
        self.cid, self.host, self.port, self.code = cid, host, port, code
        self.cond = threading.Condition()
        self.frame, self.seq = b"", 0
        self.clients = 0
        self.last_used = time.time()
        self.error = None
        self.running = True
        threading.Thread(target=self._run, daemon=True).start()

    def key(self):
        return self.host, self.port, self.code

    def idle(self):
        return self.clients == 0 and time.time() - self.last_used > IDLE_SECONDS

    def _run(self):
        backoff = 2
        while self.running and not self.idle():
            try:
                self._session()
                backoff = 2
            except Exception as e:
                msg = str(e) or e.__class__.__name__
                if msg != self.error:
                    print("[bambu] %s 摄像头连接失败(%s:%d): %s" % (self.cid, self.host, self.port, msg), flush=True)
                self.error = msg
                time.sleep(backoff)
                backoff = min(backoff * 2, 30)
        self.running = False

    def _session(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE   # 打印机用的是自签名证书
        with socket.create_connection((self.host, self.port), timeout=10) as raw:
            with ctx.wrap_socket(raw, server_hostname=self.host) as s:
                s.settimeout(15)
                s.sendall(auth_packet(self.code))
                first = True
                while self.running and not self.idle():
                    hdr = _read_exact(s, 16)
                    size = int.from_bytes(hdr[0:4], "little")
                    if not 0 < size < 16 * 1024 * 1024:
                        raise ValueError("帧头不正确(size=%d)" % size)
                    jpg = _read_exact(s, size)
                    if jpg[:2] != b"\xff\xd8":
                        continue
                    if first:
                        print("[bambu] %s 已连接打印机摄像头 %s" % (self.cid, self.host), flush=True)
                        first, self.error = False, None
                    with self.cond:
                        self.frame, self.seq = jpg, self.seq + 1
                        self.cond.notify_all()

    def wait_frame(self, last_seq, timeout):
        with self.cond:
            if self.seq == last_seq:
                self.cond.wait(timeout)
            return self.frame, self.seq


class BridgeServer:
    """本机 HTTP 服务, 按摄像头 ID 提供桥接后的 MJPEG"""

    def __init__(self, port, lookup):
        """lookup(cid) -> 摄像头配置的 device(bambu://...) 或 None"""
        self.port, self.lookup = port, lookup
        self.bridges = {}
        self.lock = threading.Lock()
        srv = ThreadingHTTPServer(("127.0.0.1", port), self._handler())
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()

    def url(self, cid, action="stream"):
        return "http://127.0.0.1:%d/bambu/%s/webcam/?action=%s" % (self.port, urllib.parse.quote(cid), action)

    def get(self, cid):
        conf = parse(self.lookup(cid))
        if not conf:
            return None
        with self.lock:
            b = self.bridges.get(cid)
            if b and (not b.running or b.key() != conf):
                b.running = False
                b = None
            if not b:
                b = self.bridges[cid] = Bridge(cid, *conf)
            b.last_used = time.time()
            return b

    def status(self, cid):
        b = self.bridges.get(cid)
        return {"connected": bool(b and b.running and b.frame and not b.error), "error": b.error if b else None}

    def _handler(self):
        server = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                u = urllib.parse.urlsplit(self.path)
                m = re.match(r"^/bambu/([^/]+)/", u.path)
                b = server.get(urllib.parse.unquote(m.group(1))) if m else None
                if not b:
                    self.send_error(404)
                    return
                if "action=snapshot" in u.query:
                    jpg, _ = b.wait_frame(0 if not b.frame else b.seq, 0 if b.frame else 15)
                    if not jpg:
                        self.send_error(504, "no frame from printer")
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(jpg)))
                    self.end_headers()
                    self.wfile.write(jpg)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace;boundary=bambuframe")
                self.end_headers()
                b.clients += 1
                try:
                    last, waited = -1, 0.0
                    while True:
                        t = time.time()
                        jpg, seq = b.wait_frame(last, 5)
                        if seq == last or not jpg:
                            waited += time.time() - t
                            if waited > 60 or not b.running:
                                return   # 一分钟没有新帧: 断开, 让 ffmpeg 退出重连
                            continue
                        waited, last = 0.0, seq
                        b.last_used = time.time()
                        self.wfile.write(b"--bambuframe\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"
                                         % len(jpg) + jpg + b"\r\n")
                        self.wfile.flush()
                except OSError:
                    pass
                finally:
                    b.clients -= 1
                    b.last_used = time.time()

        return H
