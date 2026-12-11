#!/usr/bin/env python3
"""生成并运行一个摄像头的 H264 推流 ffmpeg 命令。

输出 HLS (<webroot>/<id>.m3u8); webrtc=true 时同时推 RTSP 到 mediamtx 供 WebRTC 播放;
audio_live=true 时把麦克风一起推(HLS 用 AAC, WebRTC 用 Opus)。

Linux(Docker): server.py 以 `python3 run_stream.py <id>` 启动, 先用 v4l2-ctl 拨好分辨率再 exec ffmpeg。
Windows:       server.py 直接调用 build() 拿到 ffmpeg 命令启动(没有 exec, 也不需要 v4l2-ctl)。
"""
import json
import os
import subprocess
import sys
import time

import camplatform as P

ROTATE = {90: "transpose=1", 180: "hflip,vflip", 270: "transpose=2"}
_ENC_CACHE = {}


def log(cid, msg):
    print("[%s] %s" % (cid, msg), file=sys.stderr, flush=True)


def _ok(cmd, timeout=15):
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, timeout=timeout, **P.POPEN_FLAGS)
    except Exception as e:
        return subprocess.CompletedProcess(cmd, 1, stderr=str(e).encode())


def v4l2_set_format(cid, dev, w, h):
    """摄像头切换分辨率时常有怪癖: 用 v4l2-ctl 强制设置并校验, 失败重试"""
    import re
    for i in range(1, 7):
        _ok(["v4l2-ctl", "-d", dev, "--set-fmt-video=width=%d,height=%d,pixelformat=MJPG" % (w, h)])
        try:
            out = subprocess.run(["v4l2-ctl", "-d", dev, "--get-fmt-video"], capture_output=True,
                                 text=True, timeout=10).stdout
        except Exception:
            out = ""
        m = re.search(r"Width/Height\s*:\s*(\d+)/(\d+)", out or "")
        cur = "%s/%s" % m.groups() if m else ""
        if cur == "%d/%d" % (w, h):
            log(cid, "format ok: %dx%d" % (w, h))
            return
        log(cid, "format retry %d: got %s, want %d/%d" % (i, cur, w, h))
        time.sleep(1)


def pick_encoder(vf):
    """硬件编码优先, 不可用时回退 x264 软编。vf 为滤镜链(结尾不带逗号, 可为空)"""
    sw = ["-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency"] + (["-vf", vf] if vf else [])
    if P.WINDOWS:
        # NVIDIA / Intel / AMD 依次探测, 结果缓存(server 进程内)
        if "win" not in _ENC_CACHE:
            _ENC_CACHE["win"] = None
            for enc, fmt, extra in (("h264_nvenc", "yuv420p", ["-preset", "p3", "-tune", "ll"]),
                                    ("h264_qsv", "nv12", ["-preset", "veryfast"]),
                                    ("h264_amf", "yuv420p", ["-usage", "lowlatency"])):
                r = _ok(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                         "-i", "nullsrc=s=320x240:d=0.1", "-vf", "format=" + fmt, "-c:v", enc] + extra +
                        ["-f", "null", "-"])
                if r.returncode == 0:
                    _ENC_CACHE["win"] = (enc, fmt, extra)
                    break
        hw = _ENC_CACHE["win"]
        if hw:
            enc, fmt, extra = hw
            return ["-vf", (vf + "," if vf else "") + "format=" + fmt, "-c:v", enc] + extra
        return sw
    if os.path.exists("/dev/dri/renderD128"):
        r = _ok(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "nullsrc=s=320x240:d=0.1",
                 "-vaapi_device", "/dev/dri/renderD128", "-vf", "hwupload,scale_vaapi=format=nv12",
                 "-c:v", "h264_vaapi", "-f", "null", "-"])
        if r.returncode == 0:
            return ["-vaapi_device", "/dev/dri/renderD128",
                    "-vf", (vf + "," if vf else "") + "hwupload,scale_vaapi=format=nv12", "-c:v", "h264_vaapi"]
    return sw


def build(cam, webroot=None, rtsp=None):
    cid = cam["id"]
    webroot = webroot or P.WEBROOT
    rtsp = rtsp or os.environ.get("MEDIAMTX_RTSP", "rtsp://mediamtx:8554")
    dev = P.effective_device(cam) or "/dev/video0"
    w, h, fps = int(cam.get("width", 1280)), int(cam.get("height", 720)), int(cam.get("fps", 25))
    bitrate = cam.get("bitrate") or "4M"
    bufsize = cam.get("bufsize") or "8M"

    # ---------- 输入 ----------
    vf = []
    inp = P.video_input_args(cam)
    if P.is_http(dev):
        # 网络 MJPEG 摄像头(打印机自带 Crowsnest 摄像头、拓竹 P1/A1 桥接): 按到达时间打时间戳
        vf += [P.REALTIME_PTS, "scale=%d:%d" % (w, h)]
    elif P.is_rtsp(dev):
        vf.append("scale=%d:%d" % (w, h))   # 拓竹 X1/H2D 等 RTSP 摄像头

    # ---------- 声音 ----------
    # 先试开一下麦克风: 打不开(没插/被占用)就只推画面, 不能因为声音把视频也弄挂
    aud = []
    adev = cam.get("audio_device")
    if cam.get("audio_live") and adev:
        r = _ok(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin"] + P.audio_input_args(adev) +
                ["-t", "0.3", "-f", "null", "-"])
        if r.returncode == 0:
            log(cid, "live audio enabled: %s" % adev)
            # 两路输入时间戳都用系统时钟, 声画才能对齐(v4l2/ALSA 本身就是; DirectShow 需要强制,
            # 网络 MJPEG 已经用 REALTIME_PTS 按到达时间计时)
            if P.is_dshow(dev) or P.is_rtsp(dev):
                inp = ["-use_wallclock_as_timestamps", "1"] + inp
            aud = P.audio_input_args(adev)
            if P.is_dshow(adev):
                aud = ["-use_wallclock_as_timestamps", "1"] + aud
        else:
            err = (r.stderr or b"").decode("utf-8", "replace").strip().splitlines()
            log(cid, "live audio disabled, cannot open %s: %s" % (adev, err[-1] if err else ""))

    # ---------- 滤镜: 旋转 -> 颜色平衡 -> 锐化 ----------
    rot = int(cam.get("rotate", 0) or 0) % 360
    if rot in ROTATE:
        vf.append(ROTATE[rot])
    if cam.get("colorbalance"):
        vf.append("colorbalance=" + cam["colorbalance"])
    if cam.get("sharpen"):
        vf.append("unsharp=5:5:0.8:5:5:0.0")
    enc = pick_encoder(",".join(vf))

    # ---------- 输出 ----------
    # HLS 用 AAC; WebRTC 只支持 Opus, 有声音时各编一路, 用 tee 的 select 分给不同输出
    mp = ["-map", "0:v:0"]
    hls_sel = rtsp_sel = ""
    if aud:
        mp += ["-map", "1:a:0", "-c:a:0", "aac", "-b:a:0", "96k"]
        hls_sel = ":select=\\'v:0,a:0\\'"
        if cam.get("webrtc"):
            mp += ["-map", "1:a:0", "-c:a:1", "libopus", "-b:a:1", "64k"]
            rtsp_sel = ":select=\\'v:0,a:1\\'"
        # 单声道 48kHz(Opus 要求); async: 麦克风时钟和系统时钟有偏差时自动补齐/丢弃采样
        mp += ["-ac", "1", "-ar", "48000", "-af", "aresample=async=1000"]
    out = "[f=hls:hls_time=2:hls_list_size=4:hls_flags=delete_segments%s]%s" % (
        hls_sel, P.ffpath(os.path.join(webroot, cid + ".m3u8")))
    if cam.get("webrtc"):
        # onfail=ignore: mediamtx 没运行/断开时只丢掉 WebRTC 这一路, HLS 照常(默认会整个 ffmpeg 退出)
        out += "|[f=rtsp:rtsp_transport=tcp:onfail=ignore%s]%s/%s" % (rtsp_sel, rtsp.rstrip("/"), cid)

    return (["ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin"] + inp + aud + enc +
            ["-bf", "0", "-r", str(fps), "-fps_mode", "cfr",
             "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bufsize,
             "-g", str(fps * 2)] + mp + ["-f", "tee", out])


def main():
    cid = sys.argv[1]
    with open(os.environ.get("CAMLIVE_CAMS", os.path.join(P.DATA_DIR, "cameras.json")), encoding="utf-8") as f:
        cam = next((c for c in json.load(f) if c.get("id") == cid), None)
    if not cam:
        sys.exit(1)
    dev = cam.get("device", "")
    if not P.WINDOWS and dev.startswith("/dev/"):
        v4l2_set_format(cid, dev, int(cam.get("width", 1280)), int(cam.get("height", 720)))
    cmd = build(cam)
    if cam.get("webrtc"):
        log(cid, "dual output enabled: HLS + RTSP/WebRTC")
    sys.stdout.flush()
    if P.WINDOWS:
        sys.exit(subprocess.call(cmd))
    os.execvp(cmd[0], cmd)


if __name__ == "__main__":
    main()
