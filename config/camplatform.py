"""camlive 平台相关的部分: 路径、摄像头/麦克风枚举、ffmpeg 输入参数。

Linux(Docker): 摄像头用 v4l2(/dev/videoN), 麦克风用 ALSA(plughw:CARD=..)
Windows:       摄像头和麦克风都用 DirectShow, 配置里写成 "dshow:<设备名>"

路径都可以用环境变量覆盖; 默认值保持 Docker 版原来的布局(/app、/timelapse)。
"""
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse

WINDOWS = os.name == "nt"
APP_DIR = os.path.dirname(os.path.abspath(__file__))
PYTHON = sys.executable or "python3"

WEBROOT = os.environ.get("CAMLIVE_WEBROOT", APP_DIR)
DATA_DIR = os.environ.get("CAMLIVE_DATA", os.path.join(APP_DIR, "data"))
LOGDIR = os.environ.get("CAMLIVE_LOGS", os.path.join(APP_DIR, "logs"))
TIMELAPSE_ROOT = os.environ.get(
    "CAMLIVE_TIMELAPSE",
    os.path.join(os.path.dirname(APP_DIR), "timelapse") if WINDOWS else "/timelapse")
SEED_CAMS = os.path.join(APP_DIR, "cameras.json")

DSHOW = "dshow:"
# Windows 设备名里常见空格、括号、中文; 只排除引号和控制字符
DSHOW_NAME_RE = re.compile(r'^[^"\x00-\x1f]{1,200}$')

# 子进程不弹黑色控制台窗口
POPEN_FLAGS = {"creationflags": 0x08000000} if WINDOWS else {}  # CREATE_NO_WINDOW


def is_dshow(dev):
    return str(dev or "").startswith(DSHOW)


def is_http(dev):
    return str(dev or "").startswith(("http://", "https://"))


def is_rtsp(dev):
    """RTSP/RTSPS 网络摄像头, 例如拓竹 X1/H2D: rtsps://bblp:<访问码>@<IP>:322/streaming/live/1"""
    return str(dev or "").startswith(("rtsp://", "rtsps://"))


def is_bambu(dev):
    """拓竹 P1/A1 原生摄像头(私有协议, 由 bambu.py 桥接成本机 MJPEG HTTP)"""
    return str(dev or "").startswith("bambu://")


def is_local(dev):
    """本机 USB 摄像头(可以枚举分辨率/控制项)"""
    return str(dev or "").startswith("/dev/") or is_dshow(dev)


# bambu.py 桥接服务的本机端口(server.py 启动时设置, 子进程通过环境变量拿到)
BAMBU_PORT = int(os.environ.get("CAMLIVE_BAMBU_PORT") or 18090)


_MDNS_CACHE = {}  # host -> (ip, ts)
_MDNS_LOCK = threading.Lock()
_MDNS_TTL = 30
AVAHI_SOCKET = "/var/run/avahi-daemon/socket"


def _resolve_avahi(host):
    """通过宿主机 Avahi 守护进程 Unix socket 将 .local 域名解析为 IPv4。"""
    if not hasattr(socket, "AF_UNIX"):
        return None
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(2)
    try:
        s.connect(AVAHI_SOCKET)
        s.sendall(("RESOLVE-HOSTNAME-IPV4 %s\n" % host).encode("ascii"))
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(1024)
            if not chunk:
                break
            data += chunk
        line = data.decode("utf-8", "replace").strip()
        if line.startswith("+ "):
            parts = line.split()
            if len(parts) >= 5:
                return parts[4]
    finally:
        s.close()
    return None


def resolve_local_host(host):
    """带短 TTL 缓存解析 .local 域名；优先使用 Avahi socket，回退系统 DNS。"""
    key = (host or "").rstrip(".").lower()
    if not key.endswith(".local"):
        return host
    now = time.time()
    with _MDNS_LOCK:
        hit = _MDNS_CACHE.get(key)
    if hit and now - hit[1] < _MDNS_TTL:
        return hit[0]
    ip = None
    if not WINDOWS and os.path.exists(AVAHI_SOCKET):
        try:
            ip = _resolve_avahi(key)
        except Exception:
            ip = None
    if not ip:
        try:
            ip = socket.gethostbyname(key)
        except Exception:
            return hit[0] if hit else host
    with _MDNS_LOCK:
        _MDNS_CACHE[key] = (ip, now)
    return ip


def invalidate_local_host(host):
    key = (host or "").rstrip(".").lower()
    with _MDNS_LOCK:
        _MDNS_CACHE.pop(key, None)


def resolve_url(url):
    """将 URL 中的 .local 主机名替换为解析后的 IPv4 地址，返回 (resolved_url, host_or_None)。"""
    p = urllib.parse.urlsplit(url)
    host = p.hostname
    if not host or not host.rstrip(".").lower().endswith(".local"):
        return url, None
    ip = resolve_local_host(host)
    if not ip or ip == host:
        return url, host
    netloc = ip if p.port is None else "%s:%d" % (ip, p.port)
    if p.username is not None:
        auth = urllib.parse.quote(p.username, safe="")
        if p.password is not None:
            auth += ":" + urllib.parse.quote(p.password, safe="")
        netloc = auth + "@" + netloc
    return urllib.parse.urlunsplit((p.scheme, netloc, p.path, p.query, p.fragment)), host


def effective_device(cam):
    """ffmpeg 实际读取的地址: 拓竹 P1/A1 换成本机桥接的 MJPEG 地址, 其他原样返回"""
    dev = str((cam or {}).get("device", ""))
    if is_bambu(dev):
        return "http://127.0.0.1:%d/bambu/%s/webcam/?action=stream" % (BAMBU_PORT, cam["id"])
    return dev


def mask_device(dev):
    """页面上显示设备时隐藏访问码/密码"""
    return re.sub(r"(://[^:/@]+:)[^@/]+@", r"\1****@", str(dev or ""))


# 网络 MJPEG 流的时间戳: ffmpeg 读 multipart MJPEG 时按 25fps 计时, 源帧率低时(拓竹 P1/A1 只有几帧)
# 视频会越来越慢、越来越落后; 用到达时间重新打时间戳, 后面的 -r 再补齐成固定帧率
REALTIME_PTS = "setpts=(RTCTIME-RTCSTART)/(TB*1000000)"


def ffpath(p):
    """ffmpeg tee 的输出文件名会按反斜杠转义, Windows 路径统一改成正斜杠"""
    return p.replace("\\", "/") if WINDOWS else p


def run(cmd, timeout=10):
    """运行命令, 返回 (stdout+stderr 文本); 失败返回空串"""
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout, **POPEN_FLAGS)
        return (r.stdout + r.stderr).decode("utf-8", "replace")
    except Exception:
        return ""


# ---------------- DirectShow(Windows) ----------------

def dshow_devices():
    """ffmpeg -list_devices -> {"video": [(名称, 备用名)], "audio": [...]}"""
    out = run(["ffmpeg", "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"])
    res = {"video": [], "audio": []}
    last = None
    for line in out.splitlines():
        m = re.search(r'\]\s+"(.+)"\s+\((video|audio|none)\)\s*$', line)
        if m:
            last = [m.group(1), None]
            if m.group(2) in res:
                res[m.group(2)].append(last)
            continue
        # 老版本 ffmpeg: 先打印 "DirectShow video devices" 标题, 设备行没有 (video) 后缀
        m = re.search(r'Alternative name\s+"(.+)"', line)
        if m and last is not None:
            last[1] = m.group(1)
            continue
        m = re.search(r"DirectShow (video|audio) devices", line)
        if m:
            res["_section"] = m.group(1)
            continue
        m = re.search(r'\]\s+"(.+)"\s*$', line)
        if m and res.get("_section") in ("video", "audio"):
            last = [m.group(1), None]
            res[res["_section"]].append(last)
    res.pop("_section", None)
    return res


def _dshow_choices(items):
    """同名设备(两个一样的 USB 摄像头)用备用名区分"""
    names = [n for n, _ in items]
    out = []
    for i, (name, alt) in enumerate(items):
        dup = names.count(name) > 1
        key = alt if dup and alt else name
        label = name + (" #%d" % (names[:i + 1].count(name)) if dup else "")
        out.append({"path": DSHOW + key, "name": label, "stable": True})
    return out


def dshow_name(dev):
    return str(dev)[len(DSHOW):]


def dshow_formats(dev):
    """-list_options -> [{width,height,fps,codec}]"""
    out = run(["ffmpeg", "-hide_banner", "-f", "dshow", "-list_options", "true",
               "-i", "video=" + dshow_name(dev)], timeout=15)
    fmts = []
    for line in out.splitlines():
        m = re.search(r"(vcodec|pixel_format)=(\w+)\s+min s=(\d+)x(\d+) fps=([\d.]+)\s+max s=(\d+)x(\d+) fps=([\d.]+)", line)
        if not m:
            continue
        codec = m.group(2) if m.group(1) == "vcodec" else "yuyv422" if m.group(2) in ("yuyv422", "yuv422p") else m.group(2)
        w, h = int(m.group(6)), int(m.group(7))
        fps = int(float(m.group(8)) + 0.5)
        fmts.append({"width": w, "height": h, "fps": fps, "codec": codec})
    return fmts


# ---------------- 枚举 ----------------

def list_video_devices():
    """[{path, name, stable}]"""
    if WINDOWS:
        return _dshow_choices(dshow_devices()["video"])
    import glob
    out, seen = [], set()
    txt = run(["v4l2-ctl", "--list-devices"], timeout=5)
    name = None
    for line in txt.splitlines():
        if line and not line.startswith(("\t", " ")):
            name = line.rstrip(":").strip()
        elif line.strip().startswith("/dev/video"):
            p = line.strip()
            out.append({"path": p, "name": name or p, "stable": False})
            seen.add(p)
    for p in sorted(glob.glob("/dev/video*")):
        if p not in seen:
            out.append({"path": p, "name": p, "stable": False})
    names = {d["path"]: d["name"] for d in out}
    for p in sorted(glob.glob("/dev/v4l/by-id/*")):
        target = os.path.realpath(p)
        out.append({"path": p, "name": "%s → %s" % (names.get(target, os.path.basename(p)), target),
                    "stable": True})
    return out


def list_audio_devices():
    """[{device, name}]"""
    if WINDOWS:
        return [{"device": d["path"], "name": d["name"]} for d in _dshow_choices(dshow_devices()["audio"])]
    out = []
    try:
        with open("/proc/asound/pcm") as f:
            lines = f.read().splitlines()
    except OSError:
        return out
    for line in lines:
        # 例: "01-00: USB Audio : USB Audio : capture 1"
        m = re.match(r"^(\d+)-(\d+):\s*([^:]*):\s*([^:]*):(.*)$", line)
        if not m or "capture" not in m.group(5):
            continue
        card, dev = int(m.group(1)), int(m.group(2))
        try:
            with open("/proc/asound/card%d/id" % card) as f:
                cid = f.read().strip()
        except OSError:
            cid = str(card)
        long_name = cid
        try:
            with open("/proc/asound/cards") as f:
                for l in f:
                    mm = re.match(r"^\s*%d\s+\[[^\]]*\]:\s*(.+)$" % card, l)
                    if mm:
                        long_name = mm.group(1).strip()
                        break
        except OSError:
            pass
        out.append({"device": "plughw:CARD=%s,DEV=%d" % (cid, dev),
                    "name": "%s (声卡 %d, 设备 %d)" % (long_name, card, dev)})
    return out


# ---------------- ffmpeg 输入参数 ----------------

def video_input_args(cam):
    """摄像头 -> ffmpeg 输入参数(不含滤镜; 网络 MJPEG 需要另加 REALTIME_PTS)"""
    dev = effective_device(cam) or "/dev/video0"
    w, h, fps = int(cam.get("width", 1280)), int(cam.get("height", 720)), int(cam.get("fps", 25))
    fmt = cam.get("input_format", "mjpeg")
    if is_http(dev):
        return ["-f", "mpjpeg", "-thread_queue_size", "512", "-i", resolve_url(dev)[0]]
    if is_rtsp(dev):
        return ["-rtsp_transport", "tcp", "-thread_queue_size", "512", "-i", resolve_url(dev)[0]]
    if is_dshow(dev):
        a = ["-f", "dshow", "-thread_queue_size", "512", "-rtbufsize", "256M",
             "-video_size", "%dx%d" % (w, h), "-framerate", str(fps)]
        if fmt in ("mjpeg", "h264"):
            a += ["-vcodec", fmt]
        elif fmt:
            a += ["-pixel_format", fmt]
        return a + ["-i", "video=" + dshow_name(dev)]
    return ["-f", "v4l2", "-thread_queue_size", "512", "-input_format", fmt,
            "-video_size", "%dx%d" % (w, h), "-framerate", str(fps), "-i", dev]


def audio_input_args(device):
    if is_dshow(device):
        return ["-f", "dshow", "-thread_queue_size", "1024", "-audio_buffer_size", "50",
                "-i", "audio=" + dshow_name(device)]
    return ["-f", "alsa", "-thread_queue_size", "1024", "-i", device]


def valid_audio_device(v):
    if is_dshow(v):
        return bool(DSHOW_NAME_RE.match(dshow_name(v)))
    return bool(re.fullmatch(r"[A-Za-z0-9:=,_.\-]{1,80}", v or ""))
