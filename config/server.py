#!/usr/bin/env python3
import base64
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import bambu
import camaudio
import camplatform as P
import camsettings
import run_stream

# 运行时配置放在 <程序目录>/data(Docker 里是 /app/data, 不纳入 git), WebUI 修改的就是这里;
# 首次启动时从 <程序目录>/cameras.json 复制一份作为初始配置。
DATA_DIR = P.DATA_DIR
SEED_CAMS = P.SEED_CAMS
CAMS_FILE = os.path.join(DATA_DIR, "cameras.json")


def init_data_dir():
    os.makedirs(DATA_DIR, exist_ok=True)
    if not os.path.exists(CAMS_FILE) and os.path.exists(SEED_CAMS):
        shutil.copyfile(SEED_CAMS, CAMS_FILE)
        print("[init] 从 %s 初始化运行配置 %s" % (SEED_CAMS, CAMS_FILE), flush=True)
    # 子进程(run_stream.py/mjpeg_server.py)通过环境变量找到同一份配置
    os.environ["CAMLIVE_CAMS"] = CAMS_FILE
    os.environ.setdefault("CAMLIVE_SETTINGS", os.path.join(DATA_DIR, "settings.json"))
    camsettings.SETTINGS_FILE = os.environ["CAMLIVE_SETTINGS"]
WEBROOT = P.WEBROOT
LOGDIR = P.LOGDIR

FMT_FIELDS = ("width", "height", "fps", "bitrate")
STREAMS = None  # StreamManager 实例, 启动时创建
PRINTERS = None  # PrinterMonitor 实例, 启动时创建
TIMELAPSE = None  # TimelapseManager 实例, 启动时创建
LIGHT_AUTOMATION = None  # LightAutomation 实例, 启动时创建
AUDIO = None  # camaudio.Recorder 实例, 启动时创建
BAMBU = None  # bambu.BridgeServer 实例, 启动时创建

# 延时拍摄: 每4秒抓1帧, 合成30fps视频 => 2小时(7200s)压缩为1分钟(1800帧), 即120倍速
TIMELAPSE_ROOT = P.TIMELAPSE_ROOT
TIMELAPSE_FPS = 30
TIMELAPSE_INTERVAL = 4
TIMELAPSE_HOLD = 10   # 视频结尾停在成品画面的秒数(可在设置页按摄像头修改 timelapse_hold)
ROTATE_FILTERS = {90: "transpose=1", 180: "hflip,vflip", 270: "transpose=2"}
LIGHT_MAX_BRIGHTNESS = 191  # 75% of 255; enforced by camlive before forwarding

# 访问密码、WebRTC 地址、补光灯地址、局域网 IP 等系统设置见 camsettings.py:
# WebUI 设置页保存到 settings.json, 未设置时回退到环境变量(.env)。
# mediamtx 控制 API(仅 docker 内网可达), 用于把 WebUI 中设置的局域网 IP 下发给 mediamtx
MEDIAMTX_API = os.environ.get("MEDIAMTX_API", "http://mediamtx:9997").rstrip("/")
# 只允许下载这些静态文件; cameras.json、源码、日志等一律 404
STATIC_ALLOW = re.compile(r"^/(?:index\.html|hls\.js|favicon\.ico|vendor/[\w.\-]+\.js|[\w\-]+\.m3u8|[\w\-]+\.ts)?$")


def light_request(path, method="GET", body=None, timeout=3):
    """访问可选的主机侧 STM32 HID REST 桥接，不直接操作 HID。"""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(camsettings.get("light_api_url").rstrip("/") + path,
                                 data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


class LightAutomation:
    """按打印机状态边沿切换补光灯，避免轮询时重复写 USB。

    补光灯只有一盏, 但可能有多台打印机/摄像头开启 light_auto:
    任意一台在打印(或暂停)就开灯, 全部结束才关灯, 避免互相抢开关。"""

    ACTIVE_STATES = ("printing", "paused")

    def __init__(self):
        self.active = False
        self.wants = {}  # cid -> bool

    def update(self, cid, state):
        self.wants[cid] = state in self.ACTIVE_STATES
        want_on = any(self.wants.values())
        if want_on == self.active:
            return
        who = ",".join(k for k, v in self.wants.items() if v) or cid
        try:
            result = light_request("/api/light/power", "POST", {"on": want_on})
            self.active = want_on
            print("[light] %s 打印状态=%s, 自动%s灯 -> %s" % (
                who, state, "开" if want_on else "关", result.get("power")),
                flush=True)
        except Exception as e:
            # 不更新 self.active, 下一轮轮询会重试
            print("[light] %s 自动%s灯失败: %s" % (
                who, "开" if want_on else "关", e), flush=True)


PRINTER_QUERY = ("/printer/objects/query?print_stats&display_status&virtual_sdcard"
                 "&heater_bed&extruder&extruder1&extruder2&extruder3")
PRINTER_POLL = 3        # 秒
FINISHED_STATES = ("complete", "cancelled", "error")
PRINTER_FRESH = 15      # 缓存超过该时间视为离线


def http_json(url, method="GET", timeout=4):
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


_ARCO_LIGHT_CACHE = {}  # printer URL -> {ts, on}; gcode_store 查询短缓存
_ARCO_LIGHT_LOCK = threading.Lock()


def phrozen_arco_light_status(url, max_age=2):
    """从 Moonraker 命令历史推断 ARCO 舱灯状态。

    原厂固件不把舱灯暴露为 Klipper 对象；触摸屏使用 P0 LED_State，
    外部控制使用 P0 LED_SetState。历史中没有记录时明确返回未知。
    """
    now = time.time()
    with _ARCO_LIGHT_LOCK:
        hit = _ARCO_LIGHT_CACHE.get(url)
    if hit and now - hit["ts"] <= max_age:
        return hit["on"]
    data = http_json(url + "/server/gcode_store?count=100", timeout=4)
    items = data.get("result", {}).get("gcode_store", [])
    on = None
    for item in reversed(items):
        if item.get("type") != "command":
            continue
        m = re.fullmatch(r"\s*P0\s+LED_(?:Set)?State\s*=\s*([01])\s*",
                         str(item.get("message", "")), re.IGNORECASE)
        if m:
            on = m.group(1) == "1"
            break
    with _ARCO_LIGHT_LOCK:
        _ARCO_LIGHT_CACHE[url] = {"ts": now, "on": on}
    return on


def set_phrozen_arco_light(url, on):
    """使用 ARCO 原厂显示程序支持的 P0 指令切换舱内灯。"""
    script = "P0 LED_SetState=%d" % (1 if on else 0)
    body = json.dumps({"script": script}).encode()
    req = urllib.request.Request(url + "/printer/gcode/script", data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=5) as r:
        result = json.loads(r.read() or b"{}")
    with _ARCO_LIGHT_LOCK:
        _ARCO_LIGHT_CACHE[url] = {"ts": time.time(), "on": bool(on)}
    return result


class PrinterMonitor:
    """每台打印机(Moonraker 地址)一个轮询线程, 结果缓存供 API/延时摄影/休眠/补光灯共用。
    以前每个功能、每个浏览器标签各自去查 Moonraker, 现在统一 3s 一次。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.cache = {}      # url -> {"ts", "data" | "error"}
        self.threads = {}
        self.meta = {}       # (url, filename) -> slicer metadata
        self.last_job = {}   # url -> {"filename", "end_time", "duration", "state"}
        self.prev_state = {}

    def ensure(self, url):
        if not url or url in self.threads:
            return
        t = threading.Thread(target=self._loop, args=(url,), daemon=True)
        self.threads[url] = t
        t.start()

    def poll_now(self, url):
        """同步查询一次(启动时用), 返回解析结果或 None"""
        self._poll(url)
        return self.get(url)

    def get(self, url):
        """返回最近一次成功的解析结果; 过期/失败返回 None"""
        self.ensure(url)
        with self.lock:
            c = self.cache.get(url)
        if not c or "data" not in c or time.time() - c["ts"] > PRINTER_FRESH:
            return None
        return c["data"]

    def error(self, url):
        with self.lock:
            c = self.cache.get(url) or {}
        return c.get("error") or "printer not polled yet"

    def state(self, url):
        d = self.get(url)
        return d["state"] if d else None

    def _loop(self, url):
        while True:
            # 打印机地址在 WebUI 中被修改/删除后, 旧地址的轮询线程自行退出
            if not any(c.get("printer") == url for c in load_cams()):
                with self.lock:
                    self.threads.pop(url, None)
                    self.cache.pop(url, None)
                return
            started = time.monotonic()
            self._poll(url)
            time.sleep(max(0.5, PRINTER_POLL - (time.monotonic() - started)))

    def _poll(self, url):
        try:
            st = http_json(url + PRINTER_QUERY)["result"]["status"]
            data = self._parse(url, st)
            with self.lock:
                self.cache[url] = {"ts": time.time(), "data": data}
        except Exception as e:
            with self.lock:
                old = self.cache.get(url) or {}
                old = dict(old)
                old["error"] = str(e)
                self.cache[url] = old if "data" in old else {"ts": time.time(), "error": str(e)}

    def _slicer_meta(self, url, filename):
        """切片软件元数据(预估总时长), 每个文件只查一次"""
        if not filename:
            return {}
        key = (url, filename)
        if key not in self.meta:
            try:
                r = http_json(url + "/server/files/metadata?filename=" +
                              urllib.parse.quote(filename), timeout=4)
                self.meta[key] = r.get("result") or {}
            except Exception:
                self.meta[key] = {}
            if len(self.meta) > 64:
                self.meta.pop(next(iter(self.meta)))
        return self.meta[key]

    def _last_job(self, url):
        """打印结束后从 Moonraker 历史记录取实际完成时间"""
        try:
            r = http_json(url + "/server/history/list?limit=1&order=desc", timeout=4)
            job = (r.get("result") or {}).get("jobs", [None])[0] or {}
            if job.get("end_time"):
                return {"filename": job.get("filename") or "",
                        "end_time": int(job["end_time"]),
                        "duration": int(job.get("print_duration") or 0),
                        "state": job.get("status")}
        except Exception:
            pass
        return None

    def _parse(self, url, st):
        ps = st.get("print_stats") or {}
        ds = st.get("display_status") or {}
        vs = st.get("virtual_sdcard") or {}
        info = ps.get("info") or {}
        state = ps.get("state") or "unknown"
        filename = ps.get("filename") or ""
        now = time.time()

        # 进度: 优先 Klipper display_status; virtual_sdcard 的文件位置在部分配置下不是当前进度
        progress = ds.get("progress")
        if progress is None and vs.get("file_size"):
            progress = vs.get("file_position", 0) / float(vs["file_size"])
        if progress is None:
            tl, cl = info.get("total_layer"), info.get("current_layer")
            if tl and cl:
                progress = cl / float(tl)

        # 剩余时间: 文件进度线性外推(越打越准) 与 切片预估 按进度加权混合
        pd = ps.get("print_duration") or 0
        td = ps.get("total_duration")
        remaining, source = None, None
        meta = self._slicer_meta(url, filename) if state in ("printing", "paused") else {}
        slicer_total = meta.get("estimated_time")
        rem_file = pd / progress * (1 - progress) if progress and progress > 0.02 and pd > 0 else None
        rem_slicer = max(0.0, slicer_total - pd) if slicer_total else None
        if rem_file is not None and rem_slicer is not None:
            w = min(1.0, progress * 2)  # 前半程逐渐从切片预估过渡到实测外推
            remaining, source = w * rem_file + (1 - w) * rem_slicer, "mixed"
        elif rem_file is not None:
            remaining, source = rem_file, "file"
        elif rem_slicer is not None:
            remaining, source = rem_slicer, "slicer"
        elif td and td > pd:
            remaining, source = td - pd, "klipper"
        if state not in ("printing", "paused"):
            remaining, source = None, None

        # 打印结束: 记录完成时间(状态边沿时取历史记录, 取不到就用当前时间)
        prev = self.prev_state.get(url)
        self.prev_state[url] = state
        if state in ("complete", "cancelled", "error"):
            lj = self.last_job.get(url)
            # 刚结束, 或者 camlive 启动时打印机已处于结束状态: 查一次历史记录
            if not lj or prev in ("printing", "paused"):
                lj = self._last_job(url) or {"filename": filename, "end_time": int(now),
                                            "duration": int(pd), "state": state}
                self.last_job[url] = lj
        elif state in ("printing", "paused"):
            self.last_job.pop(url, None)

        bed = st.get("heater_bed") or {}
        # U1 有多个喷头：优先显示当前 active_pin 的喷头，
        # 不能固定读取基础 extruder（停泊时通常只有约 50°C）。
        ext = st.get("extruder") or {}
        for ext_name, ext_data in st.items():
            if ext_name.startswith("extruder") and isinstance(ext_data, dict) and ext_data.get("active_pin"):
                ext = ext_data
                break
        lj = self.last_job.get(url) or {}
        return {
            "state": state,
            "filename": filename,
            "progress": round(progress, 4) if progress is not None else None,
            "layer": info.get("current_layer"),
            "total_layer": info.get("total_layer"),
            "print_duration": int(pd) if pd else None,
            "remaining": int(remaining) if remaining is not None else None,
            "eta": int(now + remaining) if remaining is not None else None,
            "eta_source": source,
            "slicer_total": int(slicer_total) if slicer_total else None,
            "finished_at": lj.get("end_time"),
            "finished_duration": lj.get("duration"),
            "ext_temp": ext.get("temperature"),
            "ext_target": ext.get("target"),
            "bed_temp": bed.get("temperature"),
            "bed_target": bed.get("target"),
            "updated": int(now),
        }


def load_cams():
    try:
        with open(CAMS_FILE, encoding="utf-8") as f:
            cams = json.load(f)
        if not isinstance(cams, list):
            return []
        return cams
    except (OSError, ValueError):
        return []


CAMS_LOCK = threading.Lock()


def save_cams(cams):
    """原子写入: 先写临时文件再 rename, 避免并发请求/断电写出半个 JSON"""
    with CAMS_LOCK:
        tmp = CAMS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cams, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CAMS_FILE)


def update_cam(cid, **fields):
    with CAMS_LOCK:
        cams = load_cams()
    for c in cams:
        if c.get("id") == cid:
            c.update(fields)
    save_cams(cams)


_NAME_CACHE = {}  # device -> (expire_ts, name)


def cam_display_name(cam):
    """auto_name 开启时, 名称跟随实际设备(Card type); 失败回退配置名。
    结果缓存 60s, 避免每次状态轮询都 fork v4l2-ctl。"""
    if not cam.get("auto_name"):
        return cam.get("name", cam["id"])
    hit = _NAME_CACHE.get(cam.get("device"))
    if hit and hit[0] > time.time():
        return hit[1]
    name = _probe_display_name(cam)
    _NAME_CACHE[cam.get("device")] = (time.time() + 60, name)
    return name


def _probe_display_name(cam):
    if P.is_dshow(cam.get("device")):
        return P.dshow_name(cam["device"]) if not P.dshow_name(cam["device"]).startswith("@") else cam.get("name", cam["id"])
    if P.WINDOWS or P.is_http(cam.get("device")):
        return cam.get("name", cam["id"])
    try:
        out = subprocess.run(["v4l2-ctl", "-d", cam["device"], "--info"],
                             capture_output=True, text=True, timeout=10).stdout or ""
        m = re.search(r"Card type\s*:\s*(.+)", out)
        if m:
            return m.group(1).strip()
    except Exception:
        pass
    return cam.get("name", cam["id"])


def get_cam(cid):
    for c in load_cams():
        if c.get("id") == cid:
            return c
    return None


def is_online(cid):
    p = os.path.join(WEBROOT, cid + ".m3u8")
    try:
        return (time.time() - os.path.getmtime(p)) < 10
    except OSError:
        return False


def v4l2(dev, *args, check=False, timeout=15):
    return subprocess.run(["v4l2-ctl", "-d", dev] + list(args),
                          capture_output=True, text=True, check=check, timeout=timeout)


def list_formats(dev, cam=None):
    """枚举 MJPG 支持的分辨率/帧率 -> [{width,height,fps}]; cam.max_width/max_height 限制可选"""
    fmts, cur, res = [], None, None
    if P.is_dshow(dev):
        want = (cam or {}).get("input_format", "mjpeg")
        fmts = [{"width": f["width"], "height": f["height"], "fps": f["fps"]}
                for f in P.dshow_formats(dev) if f["codec"] == want]
        out = ""
    else:
        out = v4l2(dev, "--list-formats-ext").stdout or ""
    for line in out.splitlines():
        m = re.match(r"\s*\[\d+\]:\s*'(\w+)'", line)
        if m:
            cur = m.group(1)
            res = None
            continue
        m = re.match(r"\s*Size:\s*Discrete\s+(\d+)x(\d+)", line)
        if m:
            res = (int(m.group(1)), int(m.group(2)))
            continue
        m = re.match(r"\s*Interval:\s*Discrete\s+[\d.]+s\s+\(([\d.]+) fps\)", line)
        if m and res and cur == "MJPG":
            fmts.append({"width": res[0], "height": res[1],
                         "fps": int(float(m.group(1)) + 0.5)})
    if cam:
        mw = int(cam.get("max_width") or 0)
        mh = int(cam.get("max_height") or 0)
        if mw or mh:
            fmts = [f for f in fmts
                    if (not mw or f["width"] <= mw) and (not mh or f["height"] <= mh)]
    out2, seen = [], set()
    for f in fmts:
        k = (f["width"], f["height"], f["fps"])
        if k not in seen:
            seen.add(k)
            out2.append(f)
    return out2


def list_controls(dev):
    """枚举全部 v4l2 控制项 -> {name: {type,value,min,max,step,inactive}}
    Windows(DirectShow) 不支持这些控制项, 返回空: 页面上不显示云台/画面调节"""
    if P.WINDOWS or P.is_dshow(dev):
        return {}
    out = v4l2(dev, "-L").stdout or ""
    res = {}
    for line in out.splitlines():
        m = re.match(r"\s*([a-z_]+)\s+0x[0-9a-f]+\s+\((\w+)\)\s*:\s*(.*)", line)
        if not m:
            continue
        name, ctype, rest = m.group(1), m.group(2), m.group(3)
        info = {}
        for k, v in re.findall(r"(\w+)=(\S+)", rest):
            info[k] = v
        try:
            value = int(info.get("value", info.get("default", "0")))
        except ValueError:
            value = info.get("value", info.get("default", 0))
        res[name] = {"type": ctype, "value": value,
                     "min": int(info.get("min", 0)),
                     "max": int(info.get("max", 1)),
                     "step": int(info.get("step", 1)),
                     "inactive": "inactive" in rest}
    return res


def get_ptz(dev, controls):
    names = [n for n in ("pan_absolute", "tilt_absolute", "zoom_absolute")
             if n in controls]
    if not names:
        return None
    out = v4l2(dev, "-C", ",".join(names)).stdout or ""
    d = {}
    for line in out.splitlines():
        k, _, v = line.partition(":")
        d[k.strip()] = int(v.strip())
    return d


def set_control(dev, name, value, controls=None):
    """设置控制项; 对依赖自动模式的项先解除自动, 如对焦/白平衡/曝光"""
    controls = controls if controls is not None else list_controls(dev)
    if name == "focus_absolute" and controls.get("focus_automatic_continuous", {}).get("value") == 1:
        v4l2(dev, "-c", "focus_automatic_continuous=0", check=True)
    if name == "white_balance_temperature" and controls.get("white_balance_automatic", {}).get("value") == 1:
        v4l2(dev, "-c", "white_balance_automatic=0", check=True)
    if name == "exposure_time_absolute" and controls.get("auto_exposure", {}).get("value") != 1:
        v4l2(dev, "-c", "auto_exposure=1", check=True)
    v4l2(dev, "-c", "%s=%d" % (name, int(value)), check=True)


def kill_stream(cid):
    STREAMS.stop_cam(cid)


def usb_reset_by_vendor(vendor, device):
    """通过 authorized 开关强制重新枚举 USB 摄像头(部分固件切换模式需要)"""
    if P.WINDOWS:
        return False
    for d in glob.glob("/sys/bus/usb/devices/[0-9]*"):
        try:
            if open(os.path.join(d, "idVendor")).read().strip() == vendor:
                for v in ("0", "1"):
                    with open(os.path.join(d, "authorized"), "w") as f:
                        f.write(v)
                    time.sleep(1)
                for _ in range(30):
                    if os.path.exists(device):
                        break
                    time.sleep(0.5)
                time.sleep(2)
                return os.path.exists(device)
        except OSError:
            continue
    return False


def switch_config(cam, w, h, fps):
    STREAMS.stop_cam(cam["id"])
    time.sleep(1)
    if P.WINDOWS or P.is_dshow(cam.get("device")):
        return True   # DirectShow: 分辨率直接由 ffmpeg 参数指定
    if cam.get("usb_reset") and cam.get("usb_vendor"):
        usb_reset_by_vendor(cam["usb_vendor"], cam["device"])
    ok = False
    for i in range(5):
        v4l2(cam["device"],
             "--set-fmt-video=width=%d,height=%d,pixelformat=MJPG" % (w, h))
        out = v4l2(cam["device"], "--get-fmt-video").stdout or ""
        m = re.search(r"Width/Height\s*:\s*(\d+)/(\d+)", out)
        if m and int(m.group(1)) == w and int(m.group(2)) == h:
            ok = True
            break
        time.sleep(1)
    return ok


# 摄像头日志里常见的 ffmpeg 错误 -> 页面上显示的原因
_ERR_HINTS = (
    (("connection refused",), "连不上摄像头(连接被拒绝): 检查地址和端口; 拓竹 X1/H2D 系列确认打印机上已打开「LAN Only Liveview」"),
    (("timed out", "timeout"), "连接摄像头超时: 检查 IP 是否正确、和这台电脑是否在同一局域网"),
    (("no route to host", "network is unreachable", "host is unreachable"), "网络不通: 检查 IP 是否正确、和这台电脑是否在同一局域网"),
    (("401", "unauthorized"), "认证失败: 检查访问码或用户名/密码"),
    (("404 not found", "server returned 404"), "摄像头地址不存在(404): 检查地址路径"),
    (("could not find video device", "could not run graph", "i/o error", "device or resource busy",
      "cannot open video device", "no such file or directory"),
     "打不开摄像头: 可能被其他软件占用, 或者摄像头不支持当前的分辨率/帧率/格式"),
    (("invalid data found",), "收到的数据不是视频流: 检查摄像头地址"),
)
_LOG_NOISE = ("deprecated pixel format", "last message repeated", "dual output enabled", "live audio enabled",
              "format ok", "format retry", "queue input is backward", "non-monotonic dts")


LAST_PROBLEM = {}  # cid -> 最近一次分析出的原因


def stream_problem(cam):
    """画面没出来时, 给页面一个看得懂的原因(没有明确错误时返回 None)"""
    cid = cam["id"]
    if P.is_bambu(cam.get("device")) and BAMBU is not None:
        err = BAMBU.status(cid).get("error")
        if err:
            return "拓竹摄像头: " + err
    try:
        with open(os.path.join(LOGDIR, "cam-%s.log" % cid), "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 8192))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        low = line.strip().lower()
        if not low or any(n in low for n in _LOG_NOISE):
            continue
        for keys, hint in _ERR_HINTS:
            if any(k in low for k in keys):
                return hint
        return P.mask_device(re.sub(r"^\[[^\]]*@ 0x[0-9a-f]+\]\s*", "", line.strip()))[:160]
    return None


def live_audio(cam):
    """直播带声音: 麦克风由推流进程使用(仅 h264 推流模式)"""
    return bool(cam and cam.get("audio_live") and cam.get("audio_device") and cam.get("mode") != "mjpeg")


def live_audio_source(cam):
    """直播带声音时录音从本机 HLS 取声音(麦克风被推流占用)"""
    return os.path.join(WEBROOT, cam["id"] + ".m3u8") if live_audio(cam) else None


class StreamManager:
    """统一管理每个摄像头的流进程: h264 -> run_stream.py(HLS), mjpeg -> mjpeg_server.py"""

    def __init__(self):
        self.procs = {}
        self.started = {}   # cid -> 启动时间: 刚启动还没出第一个片段时不算卡死
        self.sleeping = {}
        self.sleep_reason = {}

    def mjpeg_port(self, cid):
        cam = get_cam(cid)
        cams = load_cams()
        idx = next((i for i, c in enumerate(cams) if c["id"] == cid), 0)
        return int(cam.get("mjpeg_port") or (9100 + idx)) if cam else 0

    def start_cam(self, cam):
        cid = cam["id"]
        self.stop_cam(cid)
        try:
            os.makedirs(LOGDIR, exist_ok=True)
            logf = open(os.path.join(LOGDIR, "cam-%s.log" % cid), "ab")
        except OSError:
            logf = None
        if live_audio(cam) and AUDIO is not None:
            AUDIO.release_mic(cid)   # 麦克风交给推流, 录音之后改从直播流接着录
        if cam.get("mode") == "mjpeg":
            cmd = [P.PYTHON, os.path.join(P.APP_DIR, "mjpeg_server.py"), cid,
                   P.effective_device(cam), str(self.mjpeg_port(cid))]
        elif P.WINDOWS:
            # Windows 没有 exec: 直接启动 ffmpeg, 这样停止推流时能直接结束它
            cmd = run_stream.build(cam, WEBROOT)
        else:
            cmd = [P.PYTHON, os.path.join(P.APP_DIR, "run_stream.py"), cid]
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=logf or subprocess.DEVNULL, **P.POPEN_FLAGS)
        self.procs[cid] = p
        self.started[cid] = time.time()
        return p

    def stop_cam(self, cid):
        p = self.procs.pop(cid, None)
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()

    def check(self):
        """崩溃自动重启; m3u8 超时自动升级: 重启进程 -> 60秒后 USB 重置。永不抛异常。"""
        try:
            self._check_impl()
        except Exception as e:
            print("watchdog error:", repr(e), flush=True)

    def _check_impl(self):
        if not hasattr(self, "stale_cnt"):
            self.stale_cnt = {}
        self.cycle = getattr(self, "cycle", 0) + 1
        for cid, p in list(self.procs.items()):
            cam = get_cam(cid)
            if not cam:
                continue
            if self.sleeping.get(cid):
                continue
            stale = False
            if cam.get("mode") != "mjpeg":
                p3 = os.path.join(WEBROOT, cid + ".m3u8")
                try:
                    stale = (time.time() - os.path.getmtime(p3)) > 15
                except OSError:
                    stale = True
            n = self.stale_cnt.get(cid, 0)
            if stale and p.poll() is None and time.time() - self.started.get(cid, 0) < 30:
                continue    # 启动宽限期: 探测输入 + 第一个 2 秒片段, 网络/低帧率摄像头可能要十几秒
            if p.poll() is None and not stale:
                self.stale_cnt[cid] = 0
                continue
            n += 1
            self.stale_cnt[cid] = n
            print("[wd] %s unhealthy n=%d poll=%s stale=%s" % (cid, n, p.poll(), stale), flush=True)
            if n == 1 or (p.poll() is not None and n % 3 == 1 and n < 20):
                # 进程已退出(例如网络源暂时断开): 每 ~9s 重试一次, 源恢复后很快出画面
                self.start_cam(cam)
            if n >= 20:
                self.stale_cnt[cid] = 0
                if cam.get("usb_vendor"):
                    print("[wd] %s USB reset" % cid, flush=True)
                    usb_reset_by_vendor(cam.get("usb_vendor"), cam.get("device"))
                self.start_cam(cam)

        # 休眠模式: 每 10 轮(~30s)检查打印机状态
        if self.cycle % 5 == 0:
            self._sleep_check()
        if AUDIO is not None:
            AUDIO.watch({c["id"]: c for c in load_cams()}, PRINTERS.state)
        for cam in load_cams():
            if not cam.get("printer"):
                continue
            # 延时拍摄: 每轮(3s)按打印机状态自动开始/停止
            if TIMELAPSE is not None and cam.get("timelapse"):
                TIMELAPSE.check(cam)
            # 补光灯联动: 与是否开启延时拍摄无关
            if LIGHT_AUTOMATION is not None and cam.get("light_auto"):
                st = PRINTERS.state(cam["printer"])
                if st is not None:
                    LIGHT_AUTOMATION.update(cam["id"], st)

    def _sleep_check(self):
        """打印机完成/出错 -> 停止推流(休眠); 重新打印 -> 自动唤醒"""
        for cam in load_cams():
            if not cam.get("sleep") or not cam.get("printer"):
                continue
            cid = cam["id"]
            st = PRINTERS.state(cam["printer"])
            if st is None:
                continue
            if self.sleeping.get(cid):
                if st in ("printing", "paused", "standby"):
                    self.sleeping[cid] = False
                    self.start_cam(cam)
                    print("[sleep] %s 打印机重新开始(%s), 唤醒推流" % (cid, st), flush=True)
                continue
            if st in FINISHED_STATES:
                # 打印完成: 仅在没有观众(页面关闭45s)时休眠, 避免正在观看时流被停掉
                if live_audio(cam) and AUDIO is not None and AUDIO.status(cid) and not AUDIO.status(cid)["auto"]:
                    continue    # 正在从直播流手动录音, 先不休眠
                if time.time() - LAST_SEEN[0] > 45:
                    self.stop_cam(cid)
                    self.sleeping[cid] = True
                    self.sleep_reason[cid] = "打印完成"
                    print("[sleep] %s 打印机%s且无观众, 停止推流(休眠)" % (cid, st), flush=True)
        # 临时锐化: 仅当打印机从"完成/空闲"转入打印(真正的新打印)时自动关闭
        if not hasattr(self, "printer_state"):
            self.printer_state = {}
        for cam in load_cams():
            if not cam.get("sharpen_until_next_print") or not cam.get("sharpen"):
                continue
            if not cam.get("printer"):
                continue
            cid = cam["id"]
            st = PRINTERS.state(cam["printer"])
            if st is None:
                continue
            prev = self.printer_state.get(cid)
            self.printer_state[cid] = st
            if (st == "printing" and prev in FINISHED_STATES + ("standby",)
                    and cam.get("sharpen")):
                update_cam(cid, sharpen=False)
                self.start_cam(get_cam(cid))
                print("[sharpen] %s 检测到新打印(由%s), 自动关闭锐化并重启流" % (cid, prev), flush=True)
        # 无观众休眠: 页面关闭 60s 后停止推流
        for cam in load_cams():
            if not cam.get("sleep_no_viewer"):
                continue
            cid = cam["id"]
            if self.sleeping.get(cid):
                continue
            if live_audio(cam) and AUDIO is not None and AUDIO.status(cid):
                continue    # 正在从直播流录音, 不能休眠
            if time.time() - LAST_SEEN[0] > 45:
                self.stop_cam(cid)
                self.sleeping[cid] = True
                self.sleep_reason[cid] = "无观众"
                print("[sleep] %s 无观众超过60s, 停止推流(休眠)" % cid, flush=True)

    def stop_all(self):
        for cid in list(self.procs):
            self.stop_cam(cid)


class TimelapseManager:
    """延时拍摄: 打印机开始打印时抓帧, 结束时合成视频存入 /timelapse"""

    def __init__(self):
        self.active = {}       # cid -> {proc, dir, started, filename}
        self.last_state = {}   # cid -> 上次打印机状态

    def _cmd(self, cid, d, start_number=None):
        cam = get_cam(cid) or {}
        dev = P.effective_device(cam)
        args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-rw_timeout", "15000000",
                "-fflags", "+discardcorrupt"]
        if P.is_http(dev):
            # 网络 MJPEG 直接抓; 按到达时间计时, 否则低帧率源的抓帧间隔会被拉长
            args += ["-f", "mpjpeg", "-i", dev, "-vf", "%s,fps=1/%d" % (P.REALTIME_PTS, TIMELAPSE_INTERVAL)]
        else:
            args += ["-live_start_index", "-1", "-i", os.path.join(WEBROOT, cid + ".m3u8"),
                     "-vf", "fps=1/%d" % TIMELAPSE_INTERVAL]
        if start_number is not None:
            args += ["-start_number", str(start_number)]
        args += ["-f", "image2", "-q:v", "2",
                 os.path.join(d, "frame_%06d.jpg")]
        return args

    def _spawn(self, cid, d, start_number):
        os.makedirs(d, exist_ok=True)
        cam = get_cam(cid) or {}
        device = P.effective_device(cam)
        snapshot_url = None
        if P.is_http(device) and "action=stream" in device:
            snapshot_url = device.replace("action=stream", "action=snapshot")
        elif cam.get("mode") == "mjpeg":
            # MJPEG 模式没有 HLS 清单, 直接向本机 mjpeg_server 要单帧
            snapshot_url = "tcp://127.0.0.1:%d" % STREAMS.mjpeg_port(cid)
        if snapshot_url:
            return subprocess.Popen(
                [P.PYTHON, os.path.join(P.APP_DIR, "timelapse_snapshot.py"), snapshot_url, d,
                 str(start_number), str(TIMELAPSE_INTERVAL)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return subprocess.Popen(self._cmd(cid, d, start_number),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _count_frames(self, d):
        try:
            return len(glob.glob(os.path.join(d, "frame_*.jpg")))
        except Exception:
            return 0

    def start(self, cam):
        cid = cam["id"]
        if cid in self.active:
            return
        started = time.localtime()
        d = os.path.join(TIMELAPSE_ROOT, cid, time.strftime("%Y%m%d_%H%M%S", started))
        try:
            p = self._spawn(cid, d, 1)
        except OSError as e:
            print("[timelapse] %s 无法创建目录 %s: %s" % (cid, d, e), flush=True)
            return
        except Exception as e:
            print("[timelapse] %s 启动抓帧失败: %s" % (cid, e), flush=True)
            return
        self.active[cid] = {"proc": p, "dir": d, "started": started,
                            "filename": cam.get("_tl_filename", ""),
                            "spawned": time.time(),
                            # 网络摄像头的原始快照没有经过 rotate, 合成时再旋转
                            "raw_rotate": self._raw_rotate(cam)}
        print("[timelapse] %s 打印机开始打印, 开始延时拍摄 -> %s" % (cid, d), flush=True)

    def resume(self, cam):
        """容器重启后若打印机仍在打印: 续用最新已有帧目录继续拍摄, 避免丢帧"""
        cid = cam["id"]
        if cid in self.active:
            return True
        base = os.path.join(TIMELAPSE_ROOT, cid)
        try:
            subs = sorted(glob.glob(os.path.join(base, "[0-9]" * 8 + "_" + "[0-9]" * 6)), reverse=True)
        except Exception:
            subs = []
        for d in subs:
            n = self._count_frames(d)
            if n <= 0:
                continue
            try:
                started = time.strptime(os.path.basename(d), "%Y%m%d_%H%M%S")
            except ValueError:
                started = time.localtime()
            try:
                p = self._spawn(cid, d, n + 1)
            except Exception as e:
                print("[timelapse] %s 续拍失败: %s" % (cid, e), flush=True)
                return False
            self.active[cid] = {"proc": p, "dir": d, "started": started,
                                "filename": cam.get("_tl_filename", ""),
                            "spawned": time.time(),
                            # 网络摄像头的原始快照没有经过 rotate, 合成时再旋转
                            "raw_rotate": self._raw_rotate(cam)}
            print("[timelapse] %s 恢复续拍 %s (已有%d帧, 从%d继续)" % (cid, d, n, n + 1), flush=True)
            return True
        return False

    @staticmethod
    def _raw_rotate(cam):
        if P.is_http(P.effective_device(cam)):
            return int(cam.get("rotate", 0) or 0) % 360
        return 0

    def _grab_final_frame(self, cid, d):
        """打印结束后补抓一帧: Klipper 报告完成时结束 G-code 已执行, 喷头已归位, 能看清成品。
        失败不影响合成(仍会停在最后一张抓到的帧上)。"""
        cam = get_cam(cid)
        if not cam:
            return False
        nums = [int(m.group(1)) for f in glob.glob(os.path.join(d, "frame_*.jpg"))
                for m in [re.search(r"frame_(\d+)\.jpg$", f)] if m]
        out = os.path.join(d, "frame_%06d.jpg" % (max(nums, default=0) + 1))
        device = P.effective_device(cam)
        data = b""
        try:
            if device.startswith(("http://", "https://")) and "action=stream" in device:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(device.replace("action=stream", "action=snapshot"), timeout=20) as r:
                    data = r.read()
            elif device.startswith(("http://", "https://")):
                data = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                                       "-f", "mpjpeg", "-i", device, "-frames:v", "1",
                                       "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "2", "pipe:1"],
                                      capture_output=True, timeout=20).stdout
            elif cam.get("mode") == "mjpeg":
                with socket.create_connection(("127.0.0.1", STREAMS.mjpeg_port(cid)), timeout=10) as s:
                    s.sendall(b"SNAP\n")
                    while True:
                        chunk = s.recv(65536)
                        if not chunk:
                            break
                        data += chunk
            else:
                data = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                                       "-live_start_index", "-1", "-i", os.path.join(WEBROOT, cid + ".m3u8"),
                                       "-frames:v", "1", "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "2",
                                       "pipe:1"], capture_output=True, timeout=30).stdout
        except Exception as e:
            print("[timelapse] %s 补抓成品帧失败: %s" % (cid, e), flush=True)
            return False
        if data[:2] != b"\xff\xd8":
            print("[timelapse] %s 补抓成品帧失败: 没有拿到图像" % cid, flush=True)
            return False
        with open(out, "wb") as f:
            f.write(data)
        return True

    def stop(self, cam):
        cid = cam["id"]
        a = self.active.pop(cid, None)
        if not a:
            return
        p = a["proc"]
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
        print("[timelapse] %s 打印结束, 停止抓帧(%s)并合成视频" % (cid, a["dir"]), flush=True)
        threading.Thread(target=self._assemble, args=(cam, a), daemon=True).start()

    def _assemble(self, cam, a):
        cid = cam["id"]
        d = a["dir"]
        if self._grab_final_frame(cid, d):
            print("[timelapse] %s 已补抓成品帧" % cid, flush=True)
        try:
            frames = sorted(glob.glob(os.path.join(d, "frame_*.jpg")))
        except Exception as e:
            print("[timelapse] %s 读取帧目录失败: %s" % (cid, e), flush=True)
            return
        if not frames:
            print("[timelapse] %s 无帧, 跳过合成" % cid, flush=True)
            return
        ts = time.strftime("%Y%m%d_%H%M%S", a["started"])
        name = "%s_%s" % (ts, cid)
        fname = re.sub(r"[^\w.\-]+", "_", a.get("filename") or "")
        if fname:
            name += "_" + fname.strip("_")
        out = os.path.join(TIMELAPSE_ROOT, cid, name + ".mp4")
        cur = get_cam(cid) or cam
        hold = cur.get("timelapse_hold")
        hold = TIMELAPSE_HOLD if hold is None else max(0, min(60, int(hold)))
        vf = []
        if a.get("raw_rotate") in ROTATE_FILTERS:
            vf.append(ROTATE_FILTERS[a["raw_rotate"]])
        if hold:
            # 结尾定格: 复制最后一帧(成品)停留 hold 秒, 方便看清打印结果
            vf.append("tpad=stop_mode=clone:stop_duration=%d" % hold)
        try:
            r = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                 "-framerate", str(TIMELAPSE_FPS),
                 "-pattern_type", "sequence", "-start_number", "1",
                 "-i", os.path.join(d, "frame_%06d.jpg")] +
                (["-vf", ",".join(vf)] if vf else []) +
                ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                 "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                 out], timeout=1800)
            if r.returncode == 0:
                print("[timelapse] %s 完成: %s (%d帧, %.1fs视频, 结尾定格%ds)" %
                      (cid, out, len(frames), len(frames) / TIMELAPSE_FPS + hold, hold), flush=True)
            else:
                print("[timelapse] %s 合成失败 rc=%d" % (cid, r.returncode), flush=True)
        except Exception as e:
            print("[timelapse] %s 合成异常: %s" % (cid, e), flush=True)
        try:
            shutil.rmtree(d, ignore_errors=True)
        except Exception:
            pass

    def watch(self):
        """抓帧进程异常退出后自动重启; 目录若被误删则自动重建, 从现有帧数继续编号"""
        for cid, a in list(self.active.items()):
            d = a["dir"]
            proc_alive = a["proc"].poll() is None
            if proc_alive:
                # HLS 清单切换时 ffmpeg 可能不退出但停止产出图片，
                # 仅检查进程状态无法发现这种卡死。
                frames = glob.glob(os.path.join(d, "frame_*.jpg"))
                newest = max((os.path.getmtime(x) for x in frames), default=0)
                if newest and time.time() - newest < 20:
                    continue
                # 刚启动/重启的进程还没来得及出第一帧(HLS 打开需要几秒), 不要立刻杀掉
                if time.time() - a.get("spawned", 0) < 30:
                    continue
                try:
                    a["proc"].terminate()
                    a["proc"].wait(3)
                except Exception:
                    try:
                        a["proc"].kill()
                    except Exception:
                        pass
            n = self._count_frames(d) + 1
            try:
                p = self._spawn(cid, d, n)
            except Exception as e:
                print("[timelapse] %s 重启抓帧失败: %s" % (cid, e), flush=True)
                continue
            a["proc"] = p
            a["spawned"] = time.time()
            print("[timelapse] %s 抓帧进程异常退出, 从帧 %d 重新开始" % (cid, n), flush=True)

    def check(self, cam):
        """依据打印机状态驱动开始/停止; 打印中/暂停 -> 拍摄, 完成/出错/取消 -> 收尾"""
        cid = cam["id"]
        d = PRINTERS.get(cam["printer"])
        if not d:
            return
        st, fname = d["state"], d["filename"]
        prev = self.last_state.get(cid)
        self.last_state[cid] = st
        cam["_tl_filename"] = fname
        if st in ("printing", "paused"):
            if prev not in ("printing", "paused"):
                self.start(cam)
        elif prev in ("printing", "paused"):
            self.stop(cam)
        self.watch()


AUTH_OK = {}  # 已验证的 Authorization 头 -> 过期时间
MEDIAMTX_STATE = {"ok": None, "hosts": None, "error": None, "up": None}


def check_mediamtx():
    """mediamtx 是否在运行(WebRTC 播放靠它); 不在时页面自动改用 HLS"""
    try:
        http_json(MEDIAMTX_API + "/v3/paths/list", timeout=3)
        up = True
    except Exception:
        up = False
    was = MEDIAMTX_STATE.get("up")
    MEDIAMTX_STATE["up"] = up
    if up != was:
        print("[mediamtx] %s" % ("已连接" if up else "连不上 %s, WebRTC 不可用, 页面将使用 HLS" % MEDIAMTX_API),
              flush=True)
    if up and was is False and STREAMS is not None:
        # mediamtx 恢复: 推流里 WebRTC 那一路之前已经断开(onfail=ignore), 重启推流重新连上
        for cam in load_cams():
            if cam.get("webrtc") and cam.get("mode") != "mjpeg" and cam["id"] in STREAMS.procs \
                    and not STREAMS.sleeping.get(cam["id"]):
                STREAMS.start_cam(cam)


def sync_mediamtx():
    """把 WebUI 设置的局域网 IP 下发到 mediamtx(webrtcAdditionalHosts)。
    mediamtx 重启后会丢失, 所以 watchdog 也会定期调用。未在 WebUI 设置时不改动 mediamtx。"""
    if camsettings.source("host_ip") != "webui":
        MEDIAMTX_STATE.update(ok=None, hosts=None, error=None)
        return
    want = [h.strip() for h in str(camsettings.get("host_ip")).split(",") if h.strip()]
    try:
        cur = http_json(MEDIAMTX_API + "/v3/config/global/get", timeout=3).get("webrtcAdditionalHosts") or []
        if sorted(cur) != sorted(want):
            body = json.dumps({"webrtcAdditionalHosts": want}).encode()
            req = urllib.request.Request(MEDIAMTX_API + "/v3/config/global/patch", data=body, method="PATCH")
            req.add_header("Content-Type", "application/json")
            with urllib.request.urlopen(req, timeout=3) as r:
                r.read()
            print("[mediamtx] webrtcAdditionalHosts -> %s" % want, flush=True)
        MEDIAMTX_STATE.update(ok=True, hosts=want, error=None)
    except Exception as e:
        MEDIAMTX_STATE.update(ok=False, hosts=want, error=str(e))


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=WEBROOT, **kw)

    def log_message(self, fmt, *args):
        # 每个 HLS 分片都打一行访问日志太吵, 只记录非 2xx/3xx
        if len(args) >= 2 and str(args[1])[:1] in ("2", "3"):
            return
        super().log_message(fmt, *args)

    def end_headers(self):
        path = urllib.parse.urlsplit(self.path).path
        if path.endswith(".m3u8") or path.startswith("/api/"):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _authorized(self):
        if not camsettings.auth_mode()[0]:
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            # 密码用 PBKDF2 存储, 校验较慢; 对已验证过的请求头做短时缓存(HLS 每秒都有请求)
            key = (h, camsettings.load().get("auth_password_hash"), camsettings.get("auth_user"))
            now = time.time()
            if AUTH_OK.get(key, 0) > now:
                return True
            try:
                user, _, pw = base64.b64decode(h[6:]).decode("utf-8").partition(":")
                if camsettings.check_password(user, pw):
                    if len(AUTH_OK) > 256:
                        AUTH_OK.clear()
                    AUTH_OK[key] = now + 600
                    return True
            except Exception:
                pass
        body = b"authentication required"
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="camlive", charset="UTF-8"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return False

    def _static(self, path, head=False):
        if not STATIC_ALLOW.match(path):
            self.send_error(404)
            return
        if head:
            super().do_HEAD()
        else:
            super().do_GET()

    def do_HEAD(self):
        if not self._authorized():
            return
        self._static(urllib.parse.urlsplit(self.path).path, head=True)

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def _problem(cam, online):
        """画面没出来的原因: 连续 3 次(约 9 秒)不健康才报, 避免刚启动时误报;
        看门狗重启推流期间沿用上一次的原因, 恢复后清除"""
        cid = cam["id"]
        if online or STREAMS.sleeping.get(cid):
            LAST_PROBLEM.pop(cid, None)
            return None
        if getattr(STREAMS, "stale_cnt", {}).get(cid, 0) >= 3:
            p = stream_problem(cam)
            if p:
                LAST_PROBLEM[cid] = p
        return LAST_PROBLEM.get(cid)

    def _cam_summary(self, cam):
        online = (STREAMS.procs.get(cam["id"]) is not None and
                  STREAMS.procs[cam["id"]].poll() is None) if cam.get("mode") == "mjpeg" else is_online(cam["id"])
        return {"id": cam["id"], "name": cam_display_name(cam),
                "device": P.mask_device(cam["device"]),
                "sleeping": STREAMS.sleeping.get(cam["id"], False),
                "sleep_reason": STREAMS.sleep_reason.get(cam["id"]),
                "mode": cam.get("mode", "h264"),
                "width": int(cam.get("width", 0)),
                "height": int(cam.get("height", 0)),
                "fps": int(cam.get("fps", 0)),
                "bitrate": cam.get("bitrate", ""),
                "stream": cam["id"] + ".m3u8",
                "webrtc": bool(cam.get("webrtc", False)),
                "webrtc_ok": MEDIAMTX_STATE.get("up") is not False,
                "printer": bool(cam.get("printer")),
                "printer_light": cam.get("printer_light"),
                "online": online,
                "error": self._problem(cam, online),
                "timelapse": bool(TIMELAPSE.active.get(cam["id"])) if TIMELAPSE else False,
                "audio": bool(cam.get("audio_device")),
                "audio_live": live_audio(cam),
                "recording": AUDIO.status(cam["id"]) if AUDIO else None}

    def _send_file(self, p, ctype, download=False):
        """发送文件, 支持 Range(音频播放器拖动进度需要)"""
        size = os.path.getsize(p)
        start, end = 0, size - 1
        rng = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
        if rng and (rng.group(1) or rng.group(2)):
            if rng.group(1):
                start = int(rng.group(1))
                end = int(rng.group(2)) if rng.group(2) else size - 1
            else:
                start = max(0, size - int(rng.group(2)))
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if download:
            self.send_header("Content-Disposition", "attachment; filename=\"%s\"" % os.path.basename(p))
        self.end_headers()
        with open(p, "rb") as f:
            f.seek(start)
            left = end - start + 1
            try:
                while left > 0:
                    chunk = f.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_GET(self):
        if not self._authorized():
            return
        path = urllib.parse.urlsplit(self.path).path
        if path == "/api/info":
            self._json({"webrtc_url": camsettings.get("webrtc_url"),
                        "auth": camsettings.auth_mode()[0],
                        "light_max_brightness": LIGHT_MAX_BRIGHTNESS})
            return
        m = re.match(r"^/api/cam/([^/]+)/audio$", path)
        if m:
            cam = get_cam(m.group(1))
            if not cam:
                self._json({"error": "no such camera"}, 404)
                return
            cid = cam["id"]
            self._json({"device": cam.get("audio_device") or "", "auto": bool(cam.get("audio_print")),
                        "recording": AUDIO.status(cid), "error": AUDIO.errors.get(cid),
                        "files": AUDIO.files(cid)})
            return
        m = re.match(r"^/api/cam/([^/]+)/audio/file/([^/]+)$", path)
        if m:
            p = AUDIO.file_path(m.group(1), urllib.parse.unquote(m.group(2)))
            if not p:
                self._json({"error": "no such file"}, 404)
                return
            self._send_file(p, "audio/mpeg",
                            download=urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("dl"))
            return
        if path == "/api/settings":
            self._json({"system": camsettings.public_system(), "cameras": load_cams(),
                        "devices": camsettings.list_devices(),
                        "audio_devices": camaudio.list_devices(),
                        "platform": "windows" if P.WINDOWS else "linux",
                        "mediamtx": MEDIAMTX_STATE})
            return
        if path == "/api/settings/formats":
            # 设置页选好摄像头后, 列出它支持的分辨率/帧率供选择
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            dev = (q.get("device") or [""])[0]
            fmt = (q.get("input_format") or ["mjpeg"])[0]
            if not camsettings.DEVICE_RE.match(dev) or not P.is_local(dev) or fmt not in ("mjpeg", "h264", "yuyv422"):
                self._json({"formats": []})
                return
            try:
                fmts = list_formats(dev, {"input_format": fmt})
            except Exception:
                fmts = []
            fmts.sort(key=lambda f: (-f["width"] * f["height"], -f["fps"]))
            self._json({"formats": fmts})
            return
        if path == "/api/light/health":
            try:
                self._json(light_request("/health"))
            except Exception as e:
                self._json({"ok": False, "available": False, "last_error": str(e)}, 503)
            return
        if path == "/api/light/status":
            try:
                self._json(light_request("/api/light/status"))
            except Exception as e:
                self._json({"ok": False, "available": False, "last_error": str(e)}, 503)
            return
        if path == "/api/cams" or re.match(r"^/api/(cam|printer)/", path):
            LAST_SEEN[0] = time.time()
        m = re.match(r"^/preview/([^/]+)/(stream|snapshot)$", path)
        if m:
            cid, kind = m.group(1), m.group(2)
            cam = get_cam(cid)
            if not cam:
                self._json({"error": "no such camera"}, 404)
                return
            if cam.get("mode") != "mjpeg":
                self._json({"error": "camera is not in mjpeg mode"}, 400)
                return
            try:
                s = socket.create_connection(("127.0.0.1", STREAMS.mjpeg_port(cid)), timeout=5)
                s.sendall(b"SNAP\n" if kind == "snapshot" else b"STREAM\n")
            except OSError:
                self._json({"error": "mjpeg stream down"}, 503)
                return
            if kind == "snapshot":
                try:
                    data = b""
                    while True:
                        chunk = s.recv(65536)
                        if not chunk:
                            break
                        data += chunk
                finally:
                    s.close()
                if data[:2] != b"\xff\xd8":
                    self._json({"error": "no frame yet"}, 503)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            s.settimeout(30)
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=ffmpeg")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            try:
                while True:
                    data = s.recv(65536)
                    if not data:
                        break
                    self.wfile.write(data)
                    self.wfile.flush()
            except Exception:
                pass
            finally:
                s.close()
            return
        m = re.match(r"^/api/printer/([^/]+)$", path)
        if m:
            cam = get_cam(m.group(1))
            if not cam or not cam.get("printer"):
                self._json({"error": "no printer configured"}, 404)
                return
            d = PRINTERS.get(cam["printer"]) or PRINTERS.poll_now(cam["printer"])
            if d:
                self._json(d)
            else:
                self._json({"error": "printer unreachable: %s" % PRINTERS.error(cam["printer"])}, 502)
            return
        m = re.match(r"^/api/printer/([^/]+)/light$", path)
        if m:
            cam = get_cam(m.group(1))
            if not cam or not cam.get("printer"):
                self._json({"error": "no printer configured"}, 404)
                return
            if cam.get("printer_light") != "phrozen_arco":
                self._json({"error": "printer light not configured"}, 404)
                return
            try:
                on = phrozen_arco_light_status(cam["printer"])
                self._json({"ok": True, "available": True, "on": on,
                            "known": on is not None, "kind": "phrozen_arco"})
            except Exception as e:
                self._json({"error": "printer light status failed: %s" % e}, 502)
            return
        if path == "/api/cams":
            self._json([self._cam_summary(c) for c in load_cams()])
            return
        m = re.match(r"^/api/cam/([^/]+)$", path)
        if m:
            cam = get_cam(m.group(1))
            if not cam:
                self._json({"error": "no such camera"}, 404)
                return
            if not P.is_local(cam.get("device")):
                controls, formats = {}, []
            else:
                try:
                    controls = list_controls(cam["device"])
                    formats = list_formats(cam["device"], cam)
                except Exception as e:
                    self._json({"error": "device read failed: %s" % e}, 500)
                    return
            d = self._cam_summary(cam)
            d["controls"] = controls
            d["formats"] = formats
            d["ptz"] = get_ptz(cam["device"], controls) if controls else None
            self._json(d)
            return
        self._static(path)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n > 65536:
                raise ValueError("body too large")
            d = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(d, dict):
                raise ValueError("json object required")
            return d
        except Exception:
            self._json({"error": "bad json"}, 400)
            return None

    def do_DELETE(self):
        if not self._authorized():
            return
        path = urllib.parse.urlsplit(self.path).path
        m = re.match(r"^/api/cam/([^/]+)/audio/file/([^/]+)$", path)
        if m:
            cid, name = m.group(1), urllib.parse.unquote(m.group(2))
            p = AUDIO.file_path(cid, name)
            if not p:
                self._json({"error": "no such file"}, 404)
                return
            st = AUDIO.status(cid)
            if st and st["file"] == name:
                self._json({"error": "正在录音的文件不能删除, 先停止录音"}, 400)
                return
            os.unlink(p)
            print("[audio] %s 删除录音 %s" % (cid, name), flush=True)
            self._json({"ok": True})
            return
        m = re.match(r"^/api/settings/cameras/([^/]+)$", path)
        if not m:
            self._json({"error": "not found"}, 404)
            return
        cid = m.group(1)
        with CAMS_LOCK:
            cams = load_cams()
            if not any(c.get("id") == cid for c in cams):
                self._json({"error": "no such camera"}, 404)
                return
            new = [c for c in cams if c.get("id") != cid]
        save_cams(new)
        STREAMS.stop_cam(cid)
        STREAMS.sleeping.pop(cid, None)
        if TIMELAPSE is not None and cid in TIMELAPSE.active:
            TIMELAPSE.stop({"id": cid})
        AUDIO.stop(cid)
        print("[settings] 删除摄像头 %s" % cid, flush=True)
        self._json({"ok": True})

    def _settings_post(self, path):
        """WebUI 设置页: 系统设置 / 摄像头增删改 / 测试打印机"""
        req = self._body()
        if req is None:
            return
        if path == "/api/settings/system":
            s, err = camsettings.update_system(req)
            if err:
                self._json({"error": err}, 400)
                return
            threading.Thread(target=sync_mediamtx, daemon=True).start()
            print("[settings] 系统设置已更新", flush=True)
            self._json({"ok": True, "system": camsettings.public_system()})
            return
        if path == "/api/settings/test-audio":
            dev = str(req.get("device") or "").strip()
            if not camaudio.DEVICE_RE.match(dev):
                self._json({"error": "请选择麦克风"}, 400)
                return
            if any(a["device"] == dev for a in AUDIO.active.values()):
                self._json({"error": "这个麦克风正在录音, 先停止录音再试听"}, 409)
                return
            if any(live_audio(c) and c.get("audio_device") == dev and STREAMS.procs.get(c["id"])
                   and STREAMS.procs[c["id"]].poll() is None for c in load_cams()):
                self._json({"error": "这个麦克风正用于直播声音, 直接打开画面听即可(或先关闭「直播带声音」再试听)"}, 409)
                return
            data, err = camaudio.test_clip(dev, 3)
            if err:
                self._json({"error": err}, 502)
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/api/settings/test-printer":
            url = str(req.get("url") or "").strip().rstrip("/")
            cam, err = camsettings.clean_camera({"printer": url, "device": "/dev/null"})
            if err:
                self._json({"error": err}, 400)
                return
            url = cam.get("printer", "")
            try:
                info = http_json(url + "/printer/info", timeout=5).get("result") or {}
                st = (PrinterMonitor()._parse(url, http_json(url + PRINTER_QUERY)["result"]["status"])
                      if info else {})
                self._json({"ok": True, "url": url, "state": info.get("state"),
                            "hostname": info.get("hostname"),
                            "version": info.get("software_version"),
                            "print_state": st.get("state")})
            except Exception as e:
                self._json({"error": "连接 %s 失败: %s" % (url, e)}, 502)
            return
        if path == "/api/settings/cameras":
            cid = str(req.get("id") or "").strip().lower()
            if not camsettings.ID_RE.match(cid):
                self._json({"error": "ID 只能用小写字母、数字、_ 和 -, 最长 32 位"}, 400)
                return
            if get_cam(cid):
                self._json({"error": "ID %s 已存在" % cid}, 400)
                return
            cam, err = camsettings.clean_camera(req, {"id": cid})
            if err:
                self._json({"error": err}, 400)
                return
            with CAMS_LOCK:
                cams = load_cams()
            cams.append(cam)
            save_cams(cams)
            STREAMS.start_cam(cam)
            print("[settings] 新增摄像头 %s" % cid, flush=True)
            self._json({"ok": True, "camera": cam})
            return
        m = re.match(r"^/api/settings/cameras/([^/]+)$", path)
        if m:
            cid = m.group(1)
            old = get_cam(cid)
            if not old:
                self._json({"error": "no such camera"}, 404)
                return
            cam, err = camsettings.clean_camera(req, old)
            if err:
                self._json({"error": err}, 400)
                return
            with CAMS_LOCK:
                cams = load_cams()
            cams = [cam if c.get("id") == cid else c for c in cams]
            save_cams(cams)
            restart = (any(old.get(k) != cam.get(k) for k in camsettings.STREAM_FIELDS)
                       or live_audio(old) != live_audio(cam)
                       or (live_audio(cam) and old.get("audio_device") != cam.get("audio_device")))
            if restart and not STREAMS.sleeping.get(cid):
                STREAMS.start_cam(cam)
            if old.get("light_auto") and not cam.get("light_auto") and LIGHT_AUTOMATION:
                LIGHT_AUTOMATION.wants.pop(cid, None)
            _NAME_CACHE.pop(old.get("device"), None)
            print("[settings] 更新摄像头 %s%s" % (cid, ", 重启推流" if restart else ""), flush=True)
            self._json({"ok": True, "camera": cam, "restarted": restart})
            return
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        if not self._authorized():
            return
        path = urllib.parse.urlsplit(self.path).path
        if path.startswith("/api/settings/"):
            self._settings_post(path)
            return
        m = re.match(r"^/api/light/(power|brightness|color)$", self.path)
        if m:
            try:
                n = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(n) or b"{}")
                if m.group(1) == "brightness":
                    value = req.get("value")
                    if not isinstance(value, int) or isinstance(value, bool):
                        self._json({"ok": False, "error": "value must be an integer"}, 400)
                        return
                    req["value"] = max(0, min(LIGHT_MAX_BRIGHTNESS, value))
                result = light_request("/api/light/" + m.group(1), "POST", req)
                if m.group(1) == "brightness":
                    result["requested_brightness"] = value
                    result["applied_brightness"] = req["value"]
                    result["max_brightness"] = LIGHT_MAX_BRIGHTNESS
                self._json(result)
            except Exception as e:
                self._json({"ok": False, "available": False, "error": str(e)}, 502)
            return
        m = re.match(r"^/api/printer/([^/]+)/cmd$", self.path)
        if m:
            cam = get_cam(m.group(1))
            if not cam or not cam.get("printer"):
                self._json({"error": "no printer configured"}, 404)
                return
            try:
                n = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                self._json({"error": "bad json"}, 400)
                return
            cmd = req.get("cmd")
            if cmd not in ("pause", "resume", "cancel"):
                self._json({"error": "cmd must be pause/resume/cancel"}, 400)
                return
            try:
                # Moonraker 接口是 /printer/print/{pause,resume,cancel}
                # (以前写成 /printer/pause, 一直 404, 导致暂停/取消无效)
                with urllib.request.urlopen(urllib.request.Request(
                        cam["printer"] + "/printer/print/" + cmd, data=b"", method="POST"),
                        timeout=10) as r:
                    r.read()
                self._json({"ok": True})
            except Exception as e:
                self._json({"error": "printer cmd failed: %s" % e}, 502)
            return
        m = re.match(r"^/api/printer/([^/]+)/light$", self.path)
        if m:
            cam = get_cam(m.group(1))
            if not cam or not cam.get("printer"):
                self._json({"error": "no printer configured"}, 404)
                return
            if cam.get("printer_light") != "phrozen_arco":
                self._json({"error": "printer light not configured"}, 404)
                return
            try:
                n = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                self._json({"error": "bad json"}, 400)
                return
            on = req.get("on")
            if type(on) is not bool:
                self._json({"error": "on must be a boolean"}, 400)
                return
            try:
                set_phrozen_arco_light(cam["printer"], on)
                self._json({"ok": True, "on": on, "kind": "phrozen_arco"})
            except Exception as e:
                self._json({"error": "printer light command failed: %s" % e}, 502)
            return
        m = re.match(r"^/api/cam/([^/]+)/audio/(start|stop)$", path)
        if m:
            cam = get_cam(m.group(1))
            if not cam:
                self._json({"error": "no such camera"}, 404)
                return
            if m.group(2) == "stop":
                a = AUDIO.stop(cam["id"])
                self._json({"ok": True, "file": os.path.basename(a["path"]) if a else None})
                return
            req = self._body()
            if req is None:
                return
            a, err = AUDIO.start(cam, auto=False, label=str(req.get("label") or ""))
            if err:
                self._json({"error": err}, 400)
                return
            self._json({"ok": True, "recording": AUDIO.status(cam["id"])})
            return
        m = re.match(r"^/api/cam/([^/]+)/wake$", self.path)
        if m:
            cam = get_cam(m.group(1))
            if not cam:
                self._json({"error": "no such camera"}, 404)
                return
            was_sleeping = STREAMS.sleeping.get(cam["id"], False)
            STREAMS.sleeping[cam["id"]] = False
            STREAMS.sleep_reason.pop(cam["id"], None)
            LAST_SEEN[0] = time.time()
            p = STREAMS.procs.get(cam["id"])
            # 仅在休眠或进程不在时才(重)启动; 否则每打开一次页面就会把所有流重启一遍
            restarted = was_sleeping or p is None or p.poll() is not None
            if restarted:
                STREAMS.start_cam(cam)
            self._json({"ok": True, "restarted": restarted})
            return
        m = re.match(r"^/api/cam/([^/]+)/(config|ptz|control|mode)$", self.path)
        if not m:
            self._json({"error": "not found"}, 404)
            return
        cid, action = m.group(1), m.group(2)
        cam = get_cam(cid)
        if not cam:
            self._json({"error": "no such camera"}, 404)
            return
        try:
            n = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            self._json({"error": "bad json"}, 400)
            return
        if not P.is_local(cam.get("device")):
            controls = {}
        else:
            try:
                controls = list_controls(cam["device"])
            except Exception as e:
                self._json({"error": "device read failed: %s" % e}, 500)
                return
        if action == "mode":
            mode = req.get("mode")
            if mode not in ("h264", "mjpeg"):
                self._json({"error": "mode must be h264 or mjpeg"}, 400)
                return
            update_cam(cid, mode=mode)
            STREAMS.start_cam(get_cam(cid))
            self._json({"ok": True, "mode": mode})
            return
        if action == "control":
            ctrl, value = req.get("ctrl"), req.get("value")
            c = controls.get(ctrl)
            if not c:
                self._json({"error": "unsupported control"}, 400)
                return
            try:
                value = int(value)
                if not (c["min"] <= value <= c["max"]):
                    raise ValueError
            except Exception:
                self._json({"error": "%s must be %d~%d" % (ctrl, c["min"], c["max"])}, 400)
                return
            try:
                set_control(cam["device"], ctrl, value, controls)
            except Exception as e:
                self._json({"error": "set failed: %s" % e}, 500)
                return
            self._json({"ok": True, "ctrl": ctrl, "value": value})
            return
        if action == "ptz":
            args = []
            for key, name in (("pan", "pan_absolute"),
                              ("tilt", "tilt_absolute"),
                              ("zoom", "zoom_absolute")):
                v = req.get(key)
                if v is None:
                    continue
                c = controls.get(name)
                if not c:
                    self._json({"error": "%s not supported" % name}, 400)
                    return
                try:
                    v = int(v)
                    if not (c["min"] <= v <= c["max"]):
                        raise ValueError
                except Exception:
                    self._json({"error": "%s must be %d~%d" % (name, c["min"], c["max"])}, 400)
                    return
                args.append((name, v))
            if not args:
                self._json({"error": "need pan/tilt/zoom"}, 400)
                return
            try:
                for name, v in args:
                    set_control(cam["device"], name, v, controls)
            except Exception as e:
                self._json({"error": "ptz failed: %s" % e}, 500)
                return
            self._json({"ok": True, "ptz": get_ptz(cam["device"], controls)})
            return
        # config: 切换分辨率/帧率/码率
        w = req.get("width")
        h = req.get("height")
        fps = req.get("fps")
        bitrate = req.get("bitrate")
        try:
            w, h, fps = int(w), int(h), int(fps)
        except (TypeError, ValueError):
            self._json({"error": "width/height/fps required"}, 400)
            return
        formats = list_formats(cam["device"], cam)
        if not any(f["width"] == w and f["height"] == h and f["fps"] == fps
                   for f in formats):
            self._json({"error": "unsupported resolution/fps", "choices": formats}, 400)
            return
        try:
            m2 = re.fullmatch(r"(\d+)([KM])", str(bitrate).strip().upper())
            br, br_unit = int(m2.group(1)), m2.group(2)
            if not ((br_unit == "M" and 1 <= br <= 16) or
                    (br_unit == "K" and 100 <= br <= 16000)):
                raise ValueError
            bitrate = "%d%s" % (br, br_unit)
        except Exception:
            self._json({"error": "bitrate must be e.g. 2M or 1500K"}, 400)
            return
        update_cam(cid, width=w, height=h, fps=fps, bitrate=bitrate)
        try:
            confirmed = switch_config(cam, w, h, fps)
            # switch_config 会停流并从 procs 移除, watchdog 不会再管它, 必须显式重启
            STREAMS.start_cam(get_cam(cid))
        except Exception as e:
            self._json({"error": "restart failed: %s" % e}, 500)
            return
        self._json({"ok": True, "width": w, "height": h, "fps": fps,
                    "bitrate": bitrate, "camera_confirmed": confirmed})


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8081
    init_data_dir()
    # 拓竹 P1/A1 摄像头桥接(只监听本机); 子进程(run_stream.py/mjpeg_server.py)通过环境变量拿到端口
    os.environ["CAMLIVE_BAMBU_PORT"] = str(P.BAMBU_PORT)
    BAMBU = bambu.BridgeServer(P.BAMBU_PORT, lambda cid: (get_cam(cid) or {}).get("device"))
    STREAMS = StreamManager()
    PRINTERS = PrinterMonitor()
    TIMELAPSE = TimelapseManager()
    AUDIO = camaudio.Recorder(TIMELAPSE_ROOT, live_audio_source)
    LIGHT_AUTOMATION = LightAutomation()
    LAST_SEEN = [time.time()]  # 页面心跳(任意观众)
    for cam in load_cams():
        STREAMS.start_cam(cam)
        # 容器重启时若打印机已在打印, 立即恢复延时拍摄(优先续拍已有帧, 否则新开)
        if cam.get("printer"):
            d = PRINTERS.poll_now(cam["printer"])  # 同时启动该打印机的轮询线程
            st = d["state"] if d else None
            if cam.get("timelapse") and st in ("printing", "paused"):
                cam["_tl_filename"] = d["filename"]
                if not TIMELAPSE.resume(cam):
                    TIMELAPSE.start(cam)
                TIMELAPSE.last_state[cam["id"]] = st

    def watchdog():
        n = 0
        while True:
            time.sleep(3)
            STREAMS.check()
            n += 1
            if n % 10 == 1:  # ~30 秒检查一次 mediamtx 是否在运行
                check_mediamtx()
            if n % 20 == 1:  # ~1 分钟同步一次 mediamtx 设置
                sync_mediamtx()

    threading.Thread(target=watchdog, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
