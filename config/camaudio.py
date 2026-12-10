"""camlive 独立录音: 从 ALSA 麦克风(例如 USB 摄像头自带的麦克风)录制 MP3。

与视频推流完全独立: 推流、延时摄影都不受影响; 录音进程只在录音时打开麦克风。
注意 ALSA 采集设备通常是独占的, 同一个麦克风同一时间只能被一个进程使用。
所以开启「直播带声音」(audio_live)后, 麦克风交给推流进程, 录音改为从本机 HLS 直播流里取声音。

录音文件: <root>/<摄像头id>/audio/YYYYmmdd_HHMMSS[_标签].mp3
"""
import glob
import os
import re
import subprocess
import tempfile
import threading
import time

AUDIO_BITRATE = "96k"           # 单声道 96kbps MP3 ≈ 43MB/小时
MAX_SECONDS = 24 * 3600         # 单个文件最长 24 小时, 防止忘记停止占满磁盘
DEVICE_RE = re.compile(r"^[A-Za-z0-9:=,_.\-]{1,80}$")
FILE_RE = re.compile(r"^[\w.\-]{1,120}\.mp3$")


def list_devices():
    """枚举 ALSA 录音设备 -> [{device, name}]

    用 plughw:CARD=<名称>,DEV=<n> 而不是 hw:1,0: 按声卡名称定位, 重启或插拔后编号变化也不受影响;
    plughw 会自动做采样率/格式转换, 兼容只支持 48kHz 等固定格式的 USB 麦克风。"""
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


def input_args(device):
    return ["-f", "alsa", "-thread_queue_size", "1024", "-i", device]


def ffmpeg_cmd(device, out_path, seconds=MAX_SECONDS):
    return (["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y"] + input_args(device) +
            ["-t", str(int(seconds)), "-ac", "1", "-c:a", "libmp3lame", "-b:a", AUDIO_BITRATE,
             "-flush_packets", "1", "-f", "mp3", out_path])


def stream_cmd(m3u8, out_path, seconds=MAX_SECONDS):
    """从本机 HLS 直播流取声音录成 MP3(开启直播带声音时用)"""
    return (["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
             "-live_start_index", "-1", "-i", m3u8, "-map", "0:a:0", "-vn",
             "-t", str(int(seconds)), "-ac", "1", "-c:a", "libmp3lame", "-b:a", AUDIO_BITRATE,
             "-flush_packets", "1", "-f", "mp3", out_path])


def test_clip(device, seconds=3):
    """录一小段用于在设置页试听; 返回 (mp3 bytes, 错误信息)"""
    fd, path = tempfile.mkstemp(suffix=".mp3")
    os.close(fd)
    try:
        r = subprocess.run(ffmpeg_cmd(device, path, seconds), capture_output=True, text=True,
                           timeout=seconds + 15)
        data = open(path, "rb").read() if os.path.exists(path) else b""
        if r.returncode != 0 or len(data) < 512:
            return None, friendly_error(r.stderr) or "录音失败(rc=%d)" % r.returncode
        return data, None
    except subprocess.TimeoutExpired:
        return None, "麦克风无响应(超时)"
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def friendly_error(stderr):
    s = (stderr or "").strip()
    low = s.lower()
    if "device or resource busy" in low:
        return "麦克风正被占用(可能正在录音或直播声音)"
    if "matches no streams" in low:
        return "直播流里没有声音(推流时麦克风打不开? 查看摄像头日志)"
    if "no such file" in low or "no such device" in low or "cannot open audio device" in low:
        return "找不到这个麦克风, 检查设备是否插好、容器是否映射了 /dev/snd"
    return s.splitlines()[-1][:200] if s else ""


class Recorder:
    """每个摄像头最多一个录音进程"""

    def __init__(self, root, stream_source=None):
        """stream_source(cam) -> 直播带声音时返回本机 m3u8 路径, 否则 None(直接录麦克风)"""
        self.root = root
        self.stream_source = stream_source or (lambda cam: None)
        self.resume = {}      # cid -> {auto, label}: 因切换声音来源而中断、需要接着录的
        self.growth = {}      # cid -> (文件大小, 时间): 检测从直播流录音卡住
        self.lock = threading.Lock()
        self.active = {}      # cid -> {proc, path, started, auto, device}
        self.errors = {}      # cid -> 最近一次错误
        self.error_ts = {}    # cid -> 出错时间(自动录音出错后 60s 再重试)

    def audio_dir(self, cid):
        return os.path.join(self.root, cid, "audio")

    def status(self, cid):
        with self.lock:
            a = self.active.get(cid)
        if not a:
            return None
        try:
            size = os.path.getsize(a["path"])
        except OSError:
            size = 0
        return {"file": os.path.basename(a["path"]), "started": int(a["started"]),
                "elapsed": int(time.time() - a["started"]), "size": size, "auto": a["auto"]}

    def start(self, cam, auto=False, label=""):
        cid, device = cam["id"], cam.get("audio_device")
        if not device:
            return None, "这个摄像头没有设置麦克风"
        src = self.stream_source(cam)
        if src:
            try:
                fresh = time.time() - os.path.getmtime(src) < 15
            except OSError:
                fresh = False
            if not fresh:
                return None, "直播带声音已开启, 录音取自直播流, 但直播当前没有在运行(休眠中?)"
        with self.lock:
            if cid in self.active:
                return self.active[cid], None
            d = self.audio_dir(cid)
            try:
                os.makedirs(d, exist_ok=True)
            except OSError as e:
                return None, "无法创建录音目录 %s: %s" % (d, e)
            name = time.strftime("%Y%m%d_%H%M%S")
            label = re.sub(r"[^\w\-]+", "_", label or "").strip("_")[:60]
            if label:
                name += "_" + label
            path = os.path.join(d, name + ".mp3")
            cmd = stream_cmd(src, path) if src else ffmpeg_cmd(device, path)
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            a = {"proc": proc, "path": path, "started": time.time(), "auto": auto, "device": device,
                 "source": src or device, "label": label}
            self.active[cid] = a
            self.errors.pop(cid, None)
            self.growth[cid] = (0, time.time())
        # ffmpeg 打不开设备会立刻退出: 等一下, 直接把错误返回给页面
        time.sleep(0.8)
        if proc.poll() is not None:
            self._reap(cid, a)
            try:
                os.unlink(path)   # 没录起来的文件不保留(从直播流录时里面可能是推流重启前的旧声音)
            except OSError:
                pass
            return None, self.errors.get(cid) or "录音进程退出"
        self.resume.pop(cid, None)
        print("[audio] %s 开始录音%s%s -> %s" % (cid, "(打印自动)" if auto else "",
                                              "(取自直播流)" if src else "", path), flush=True)
        return a, None

    def stop(self, cid, resume=False):
        """resume=True: 只是暂时让出麦克风/切换来源, watch 会接着录(新文件)"""
        with self.lock:
            a = self.active.pop(cid, None)
            if not resume:
                self.resume.pop(cid, None)
        if not a:
            return None
        if resume:
            self.resume[cid] = {"auto": a["auto"], "label": a.get("label", "")}
            self.error_ts[cid] = time.time()   # 给推流几秒重启, 避免读到旧的播放列表
        p = a["proc"]
        if p.poll() is None:
            p.terminate()  # ffmpeg 收到 SIGTERM 会正常写完文件
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
        print("[audio] %s 停止录音 %s" % (cid, a["path"]), flush=True)
        self._drop_if_empty(a["path"])
        return a

    def release_mic(self, cid):
        """推流要打开麦克风(直播带声音): 正在直接录麦克风的先停下, 之后改从直播流接着录"""
        a = self.active.get(cid)
        if a and a["source"] == a["device"]:
            self.stop(cid, resume=True)

    def _reap(self, cid, a):
        """进程意外退出: 记录错误, 移出 active"""
        err = ""
        try:
            err = a["proc"].stderr.read() if a["proc"].stderr else ""
        except Exception:
            pass
        with self.lock:
            if self.active.get(cid) is a:
                self.active.pop(cid, None)
        rc = a["proc"].returncode
        if rc not in (0, 255):
            self.errors[cid] = friendly_error(err) or "录音进程退出(rc=%s)" % rc
            self.error_ts[cid] = time.time()
            print("[audio] %s 录音异常退出: %s" % (cid, self.errors[cid]), flush=True)
        self._drop_if_empty(a["path"])

    @staticmethod
    def _drop_if_empty(path):
        try:
            if os.path.getsize(path) < 1024:
                os.unlink(path)
        except OSError:
            pass

    def watch(self, cams_by_id, printer_state):
        """watchdog 每轮调用:
        - 进程意外退出 -> 记录错误; 打印自动录音则重新开一个文件继续
        - audio_print: 打印中/暂停 -> 自动开始, 打印结束 -> 停止自动录音(手动录音不受影响)
        - 摄像头被删除或去掉了麦克风 -> 停止"""
        for cid, a in list(self.active.items()):
            cam = cams_by_id.get(cid)
            if not cam or cam.get("audio_device") != a["device"]:
                self.stop(cid)
                continue
            from_stream = a["source"] != a["device"]
            if a["source"] != (self.stream_source(cam) or a["device"]):
                self.stop(cid, resume=True)     # 开/关了直播带声音: 换来源接着录
                continue
            if a["proc"].poll() is not None:
                self._reap(cid, a)   # 打印自动录音会在下面重新开始
                if from_stream:      # 直播流中断(推流重启等): 手动录音也接着录
                    self.resume[cid] = {"auto": a["auto"], "label": a.get("label", "")}
                    self.error_ts[cid] = time.time()
                continue
            if from_stream:
                # 推流重启后 ffmpeg 可能停在旧的播放列表上不退出: 文件 20s 不增长就重开
                try:
                    size = os.path.getsize(a["path"])
                except OSError:
                    size = 0
                last, ts = self.growth.get(cid, (0, time.time()))
                if size != last:
                    self.growth[cid] = (size, time.time())
                elif time.time() - ts > 20:
                    print("[audio] %s 直播流录音卡住, 重新开始" % cid, flush=True)
                    self.stop(cid, resume=True)
        for cid, r in list(self.resume.items()):
            cam = cams_by_id.get(cid)
            if not cam or not cam.get("audio_device"):
                self.resume.pop(cid, None)
                continue
            if cid in self.active or time.time() - self.error_ts.get(cid, 0) < 6:
                continue
            a, err = self.start(cam, auto=r["auto"], label=r["label"])
            if err:
                self.error_ts[cid] = time.time()
                self.errors[cid] = err
        for cid, cam in cams_by_id.items():
            if not cam.get("audio_print") or not cam.get("audio_device") or not cam.get("printer"):
                continue
            st = printer_state(cam["printer"])
            if st is None:
                continue
            a = self.active.get(cid)
            if st in ("printing", "paused"):
                if not a and time.time() - self.error_ts.get(cid, 0) > 60:
                    self.start(cam, auto=True, label="print")
            elif a and a["auto"]:
                self.stop(cid)

    def files(self, cid):
        d = self.audio_dir(cid)
        cur = self.active.get(cid)
        out = []
        for p in sorted(glob.glob(os.path.join(d, "*.mp3")), reverse=True):
            try:
                st = os.stat(p)
            except OSError:
                continue
            out.append({"name": os.path.basename(p), "size": st.st_size, "mtime": int(st.st_mtime),
                        # 96kbps CBR: 字节数 / 12000 ≈ 秒数
                        "duration": int(st.st_size / 12000),
                        "recording": bool(cur and cur["path"] == p)})
        return out

    def file_path(self, cid, name):
        if not FILE_RE.match(name or ""):
            return None
        p = os.path.join(self.audio_dir(cid), name)
        return p if os.path.isfile(p) else None

    def stop_all(self):
        for cid in list(self.active):
            self.stop(cid)
