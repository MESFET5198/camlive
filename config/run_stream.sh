#!/bin/bash
# 用法: run_stream.sh <camera_id>   配置来自 /app/cameras.json
# 输出 HLS (/app/<id>.m3u8); webrtc=true 时同时推 RTSP 到 mediamtx 供 WebRTC 播放
ID=$1
[ -z "$ID" ] && exit 1
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
eval "$(python3 /app/cam_conf.py "$ID")" || exit 1
MEDIAMTX_RTSP=${MEDIAMTX_RTSP:-rtsp://mediamtx:8554}

# ---------- 输入 ----------
VF=""
if [[ "$DEV" == http://* || "$DEV" == https://* ]]; then
  # 网络 MJPEG 摄像头（例如打印机自带 Crowsnest 摄像头）, 不需要本机 /dev/video 设备
  INPUT=(-f mpjpeg -thread_queue_size 512 -i "$DEV")
  VF="scale=${W}:${H},"
else
  # 先用 v4l2-ctl 强制设置分辨率，校验失败重试(摄像头切换分辨率时常有怪癖)
  # 像素格式最终由 ffmpeg 按 input_format 设置, 这里只负责把分辨率"拨"过去
  for i in 1 2 3 4 5 6; do
    v4l2-ctl -d "$DEV" --set-fmt-video=width=${W},height=${H},pixelformat=MJPG >/dev/null 2>&1
    CUR=$(v4l2-ctl -d "$DEV" --get-fmt-video 2>/dev/null | grep "Width/Height" | head -1 | grep -oE "[0-9]+/[0-9]+")
    if [ "$CUR" = "${W}/${H}" ]; then
      echo "[$ID] format ok: ${W}x${H}"
      break
    fi
    echo "[$ID] format retry $i: got $CUR, want ${W}/${H}"
    sleep 1
  done
  INPUT=(-f v4l2 -thread_queue_size 512 -input_format "${INPUT_FORMAT}" -video_size "${W}x${H}" -framerate "${FPS}" -i "$DEV")
fi

# ---------- 声音: audio_live=true 时把麦克风一起推流 ----------
# 先试开一下麦克风: 打不开(没插/被占用)就只推画面, 不能因为声音把视频也弄挂
AUD=()
if [ "${AUDIO_LIVE:-0}" = "1" ] && [ -n "${AUDIO_DEVICE:-}" ]; then
  if AERR=$(ffmpeg -hide_banner -loglevel error -nostdin -f alsa -i "$AUDIO_DEVICE" -t 0.3 -f null - 2>&1); then
    echo "[$ID] live audio enabled: ${AUDIO_DEVICE}"
    # 两路输入时间戳都用系统时钟, 声画才能对齐(v4l2/ALSA 本身就是; 网络 MJPEG 需要强制)
    [[ "$DEV" == http://* || "$DEV" == https://* ]] && INPUT=(-use_wallclock_as_timestamps 1 "${INPUT[@]}")
    AUD=(-f alsa -thread_queue_size 1024 -i "$AUDIO_DEVICE")
  else
    echo "[$ID] live audio disabled, cannot open ${AUDIO_DEVICE}: ${AERR##*$'\n'}"
  fi
fi

# ---------- 滤镜: 旋转 -> 颜色平衡 -> 锐化 ----------
case "${ROTATE:-0}" in
  90)  VF="${VF}transpose=1," ;;
  180) VF="${VF}hflip,vflip," ;;
  270) VF="${VF}transpose=2," ;;
esac
if [ -n "${COLORBALANCE:-}" ]; then
  echo "[$ID] colorbalance enabled: ${COLORBALANCE}"
  VF="${VF}colorbalance=${COLORBALANCE},"
fi
# 临时锐化(失焦视觉补救): cameras.json 里 sharpen=true 时启用
if [ "${SHARPEN:-0}" = "1" ]; then
  echo "[$ID] sharpen enabled"
  VF="${VF}unsharp=5:5:0.8:5:5:0.0,"
fi

# ---------- 编码: 优先 Intel VAAPI 硬编, 失败自动回退 x264 软编 ----------
ENC=()
if [ -e /dev/dri/renderD128 ]; then
  ffmpeg -hide_banner -loglevel error -f lavfi -i nullsrc=s=320x240:d=0.1 \
    -vaapi_device /dev/dri/renderD128 -vf "hwupload,scale_vaapi=format=nv12" -c:v h264_vaapi \
    -f null - >/dev/null 2>&1 && \
    ENC=(-vaapi_device /dev/dri/renderD128 -vf "${VF}hwupload,scale_vaapi=format=nv12" -c:v h264_vaapi)
fi
if [ ${#ENC[@]} -eq 0 ]; then
  echo "[$ID] VAAPI unavailable, fallback to x264"
  ENC=(-c:v libx264 -preset veryfast -tune zerolatency)
  [ -n "${VF}" ] && ENC+=(-vf "${VF%,}")
fi

# ---------- 输出 ----------
# HLS 用 AAC; WebRTC 只支持 Opus, 有声音时各编一路, 用 tee 的 select 分给不同输出
MAP=(-map 0:v:0)
HLS_SEL="" RTSP_SEL=""
if [ ${#AUD[@]} -gt 0 ]; then
  MAP+=(-map 1:a:0 -c:a:0 aac -b:a:0 96k)
  HLS_SEL=":select=\'v:0,a:0\'"
  if [ "${WEBRTC:-0}" = "1" ]; then
    MAP+=(-map 1:a:0 -c:a:1 libopus -b:a:1 64k)
    RTSP_SEL=":select=\'v:0,a:1\'"
  fi
  # 单声道 48kHz(Opus 要求); async: 麦克风时钟和系统时钟有偏差时自动补齐/丢弃采样, 防止声画越走越偏
  MAP+=(-ac 1 -ar 48000 -af aresample=async=1000)
fi
OUT="[f=hls:hls_time=2:hls_list_size=4:hls_flags=delete_segments${HLS_SEL}]/app/${ID}.m3u8"
if [ "${WEBRTC:-0}" = "1" ]; then
  OUT="${OUT}|[f=rtsp:rtsp_transport=tcp${RTSP_SEL}]${MEDIAMTX_RTSP}/${ID}"
  echo "[$ID] dual output enabled: HLS + RTSP/WebRTC"
fi

exec ffmpeg -hide_banner -loglevel warning -nostdin \
  "${INPUT[@]}" \
  "${AUD[@]}" \
  "${ENC[@]}" \
  -bf 0 \
  -r "${FPS}" -fps_mode cfr \
  -b:v "${BITRATE}" -maxrate "${BITRATE}" -bufsize "${BUFSIZE}" \
  -g "$((FPS*2))" \
  "${MAP[@]}" -f tee "${OUT}"
