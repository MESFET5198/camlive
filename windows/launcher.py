"""camlive Windows 启动器(由「启动camlive.bat」调用, 使用安装包自带的 Python)。

目录结构:
  camlive\\
    启动camlive.bat
    python\\      自带的 Python(嵌入版)
    ffmpeg\\      ffmpeg.exe / ffprobe.exe
    mediamtx\\    mediamtx.exe + mediamtx.yml(WebRTC 低延迟播放)
    app\\         camlive 程序和网页
    data\\        网页里保存的设置(升级时保留这个目录即可)
    timelapse\\   延时摄影视频和录音
    logs\\        日志

启动 mediamtx 和 camlive, 打开浏览器; 关闭窗口或按 Ctrl+C 退出时一起结束。
"""
import os
import socket
import subprocess
import sys
import threading
import time
import webbrowser

JOB = None
APP = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(APP)


def lan_ips():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    try:  # 默认路由对应的网卡
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(ip for ip in ips if not ip.startswith(("127.", "169.254.")))


def kill_children_with_me():
    """把自己放进 Windows 作业对象(KILL_ON_JOB_CLOSE): 启动器退出(包括被强制结束)时,
    camlive 启动的所有 ffmpeg / mediamtx 子进程一起结束, 不会残留占着摄像头"""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class IOC(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

        class EXTENDED(ctypes.Structure):
            _fields_ = [("Basic", BASIC), ("Io", IOC), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # 必须声明参数类型: 句柄是 64 位的, 默认会按 32 位 int 传参而出错
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        job = k32.CreateJobObjectW(None, None)
        if not job:
            raise OSError("CreateJobObject 失败 (%d)" % ctypes.get_last_error())
        info = EXTENDED()
        info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise OSError("SetInformationJobObject 失败 (%d)" % ctypes.get_last_error())
        if not k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
            raise OSError("AssignProcessToJobObject 失败 (%d)" % ctypes.get_last_error())
        print("[启动器] 子进程会随启动器一起退出", flush=True)
        return job
    except Exception as e:
        print("[提示] 无法设置子进程自动清理: %s" % e)
        return None


def port_busy(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def main():
    # 输出被重定向到文件时(非控制台), 默认编码可能不支持中文
    for stream in (sys.stdout, sys.stderr):
        if stream and not stream.isatty():
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    args = sys.argv[1:]
    port = int(os.environ.get("PORT") or 8081)
    for a in args:
        if a.isdigit():
            port = int(a)
    open_browser = "--no-browser" not in args

    env = os.environ.copy()
    env["PATH"] = os.path.join(ROOT, "ffmpeg") + os.pathsep + env.get("PATH", "")
    env.setdefault("CAMLIVE_DATA", os.path.join(ROOT, "data"))
    env.setdefault("CAMLIVE_LOGS", os.path.join(ROOT, "logs"))
    env.setdefault("CAMLIVE_TIMELAPSE", os.path.join(ROOT, "timelapse"))
    env.setdefault("MEDIAMTX_API", "http://127.0.0.1:9997")
    env.setdefault("MEDIAMTX_RTSP", "rtsp://127.0.0.1:8554")
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    for d in ("CAMLIVE_DATA", "CAMLIVE_LOGS", "CAMLIVE_TIMELAPSE"):
        os.makedirs(env[d], exist_ok=True)

    if port_busy(port):
        print("端口 %d 已被占用: camlive 可能已经在运行了。浏览器打开 http://localhost:%d" % (port, port))
        if open_browser:
            webbrowser.open("http://localhost:%d" % port)
        return 1

    global JOB
    JOB = kill_children_with_me()  # 句柄要一直持有到进程结束
    procs = []
    mtx = os.path.join(ROOT, "mediamtx", "mediamtx.exe")
    if os.path.exists(mtx):
        log = open(os.path.join(env["CAMLIVE_LOGS"], "mediamtx.log"), "ab")
        procs.append(subprocess.Popen([mtx, "mediamtx.yml"], cwd=os.path.dirname(mtx),
                                      stdout=log, stderr=subprocess.STDOUT, env=env))
    else:
        print("[提示] 没有找到 mediamtx.exe, WebRTC 低延迟播放不可用(HLS 仍可用)")

    srv = subprocess.Popen([sys.executable, os.path.join(APP, "server.py"), str(port)], env=env)
    procs.append(srv)

    print("=" * 60)
    print(" camlive 已启动")
    print("   本机访问:   http://localhost:%d" % port)
    for ip in lan_ips():
        print("   手机/其他电脑: http://%s:%d" % (ip, port))
    print(" 首次使用: 右上角「设置」-> 添加摄像头, 选择 USB 摄像头、填写打印机 IP")
    print(" 关闭这个窗口即可退出 camlive")
    print("=" * 60)

    def _watch_mtx():
        # mediamtx 起不来(端口被占用、被杀毒软件拦截等)时在窗口里提示, WebRTC 不可用但 HLS 照常
        time.sleep(4)
        for p in procs[:-1]:
            if p.poll() is not None:
                print("[提示] mediamtx 启动失败(退出码 %s), WebRTC 低延迟播放不可用, 画面会自动改用 HLS。"
                      "原因见 logs\\mediamtx.log; 常见原因: 8889/8554/9997 端口被占用(例如同时开着 Docker 版 camlive)"
                      % p.returncode, flush=True)
    threading.Thread(target=_watch_mtx, daemon=True).start()

    if open_browser:
        def _open():
            for _ in range(30):
                if port_busy(port):
                    webbrowser.open("http://localhost:%d" % port)
                    return
                time.sleep(0.5)
        threading.Thread(target=_open, daemon=True).start()

    try:
        rc = srv.wait()
    except KeyboardInterrupt:
        rc = 0
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
    return rc


if __name__ == "__main__":
    sys.exit(main())
