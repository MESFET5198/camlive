# camlive — 3D 打印机多摄像头监控

多路摄像头直播（HLS / WebRTC / MJPEG）+ 打印机状态（进度、预计完成时刻、温度、暂停/继续/取消）+ 延时摄影 + 录音。
网页界面中文，所有设置都在网页里完成。支持 **Docker（Linux）** 和 **Windows 免安装版** 两种运行方式。

能接的摄像头：

- 本机 USB 摄像头（Linux `/dev/videoX`，Windows 下拉选择）
- 打印机自带的网络摄像头（Crowsnest / mjpg-streamer 的 `http://…/webcam/?action=stream`）
- RTSP / RTSPS 网络摄像头
- **拓竹 Bambu 打印机原生摄像头**：X1 / X1C / X1E / H2D / P2S 以及 P1P / P1S / A1 / A1 mini

打印机状态和控制走 Klipper / Moonraker。

## 快速开始

### Windows 免安装版

1. 到 [Releases](https://github.com/MESFET5198/camlive/releases) 下载 `camlive-windows-x64.zip`（Python 3.12、ffmpeg 7.1、mediamtx 1.15 都已包含）
2. 解压到固定位置（例如 `D:\camlive`），双击 **启动camlive.bat**，浏览器会自动打开 http://localhost:8081
3. 第一次运行时 Windows 防火墙会询问，允许「专用网络」后手机和其他电脑才能访问（窗口里会显示访问地址）
4. 右上角 **⚙ 设置 → 添加摄像头**：下拉选择 USB 摄像头，再从它支持的分辨率里挑一个；打印机填 IP 即可

- 设置保存在 `data\`，延时摄影和录音在 `timelapse\`，日志在 `logs\`；升级时解压新版本，把这两个文件夹复制过去
- Windows 版不支持云台 / 对焦等摄像头参数调节和 USB 重置
- 更多说明见压缩包里的「使用说明.txt」（源文件 `windows/README-Windows.txt`）

### Docker（Linux）

1. 加载镜像 `docker load -i camlive-generic.tar`，或自行构建：
   `docker build -t camlive:generic .`（海外加 `--build-arg BASE_IMAGE=debian:bookworm-slim`）
2. 创建配置目录：`mkdir -p config`（可空，首次启动自动填充默认配置）
3. 按你的机器修改 `compose.yml`：`devices` 段的摄像头节点、延时摄影存储目录（`/timelapse` 挂载）
4. `docker compose up -d`，打开 http://<机器IP>:8081
5. 右上角 **⚙ 设置**，在网页里完成全部配置：
   - 摄像头与打印机：摄像头、分辨率、旋转、打印机地址（带「测试连接」）、舱灯、延时摄影、补光灯联动、麦克风等
   - 系统：本机局域网 IP（WebRTC 用）、WebRTC 地址、补光灯服务地址、访问密码

网页保存的配置在 `config/data/`（`cameras.json`、`settings.json`），不纳入 git，
所以 `git pull` 更新程序不会和你的设置冲突。首次启动时会从 `config/cameras.json` 复制一份作为初始配置，
之后 `config/cameras.json` 只是模板，改它不再生效。`.env` 里的值只作为网页未设置时的默认值。

**从旧版本升级**：`git pull` 后执行 `docker compose up -d --force-recreate`。推流脚本已从
`run_stream.sh` 改为 `run_stream.py`，旧的 `run_stream.sh`、`cam_conf.py` 已删除；录音需要新版
`compose.yml` 里的 `/dev/snd` 挂载。

## 功能

- **直播**：H.264 推 HLS（2 秒分片）+ 可选 WebRTC 低延迟（经 mediamtx）；MJPEG 模式约 0.5 秒延迟
- **硬件编码**：Linux 用 Intel 核显 VAAPI；Windows 依次尝试 NVIDIA NVENC / Intel QSV / AMD AMF；都不可用自动回退 x264 软编码
- **打印机状态**：状态 / 百分比 / 层数 / **预计完成时刻** / 剩余时间 / 喷头热床温度；结束后显示完成时间和用时
  - 预计时间 = 切片软件预估（Moonraker 元数据）与实际进度外推按进度加权，越打越准
  - 打印机由后端每 3 秒轮询一次并缓存，多个浏览器同时打开也不会增加打印机负担
- **打印控制**：暂停 / 继续 / 取消；ARCO 原生舱内灯（`printer_light: phrozen_arco`）
- **延时摄影**：打印时自动拍摄，结束后合成 mp4，结尾定格成品画面（见下文）
- **录音 / 直播声音**：USB 麦克风录 MP3，可打印时自动录；直播画面可带声音（见下文）
- **自愈**：推流进程崩溃自动重启；画面卡住先重启进程，60 秒后 USB 重置（可选）
- **云台 / 变焦 / 对焦 / 曝光**等摄像头参数调节（Linux，摄像头支持时）
- 可选 STM32 USB HID 补光灯联动，打印时自动开灯
- 每个画面的 ⚙ 展开 / 收起设置面板（防误触）；单画面模式可用 `#cam=<id>` 直接打开
- 可选访问密码（HTTP Basic，PBKDF2 存储）；只对外提供页面和流文件，配置和源码不可下载

## 延时摄影

摄像头设置里打开「打印时自动延时摄影」并填好打印机地址：

- 打印开始自动拍摄，每 4 秒一帧，结束后合成 30fps 的 mp4（2 小时的打印约 1 分钟视频）
- 打印结束后再补抓一张成品照片，视频结尾定格在成品画面，默认 10 秒，可在「延时视频结尾停留(秒)」里修改，0 = 不停留
- 容器或程序重启时如果打印机正在打印，会接着已有的帧继续拍
- 视频保存在 `/timelapse/<摄像头ID>/`（Windows：`timelapse\<摄像头ID>\`），文件名带开始时间和打印文件名

## 拓竹 Bambu 打印机摄像头

设置 → 摄像头 → 下拉框选「拓竹 Bambu 打印机摄像头」，选型号、填打印机 IP 和访问码（打印机屏幕「设置 → 网络/WLAN」里查看）：

- **X1 / X1C / X1E / H2D / P2S**：标准 RTSPS 视频流，需在打印机网络设置里打开「LAN Only Liveview（局域网直播）」；这是单独的开关，**不需要**开启局域网模式（LAN Only Mode），拓竹云和 Bambu Handy 照常可用
- **P1P / P1S / A1 / A1 mini**：拓竹私有协议（6000 端口），camlive 内置转换（`config/bambu.py`），帧率约 1~5 fps，打印机上不需要改任何设置；只在有人观看或录制时才连接打印机
- 同一时间只有一个程序能连接打印机摄像头，看画面时请关掉 Bambu Studio / Bambu Handy 里的摄像头
- 推流、WebRTC、延时摄影都可用；访问码在页面上显示为 `****`
- 打印进度目前只支持 Klipper / Moonraker（拓竹的进度走 MQTT，暂未接入）

## 录音

从 USB 摄像头自带的麦克风或其他 USB 麦克风录 MP3：

1. 设置 → 摄像头 → 「麦克风」里选择设备，点「试听 3 秒」确认能录到声音
2. 画面右上角出现 🎙 按钮：点一下开始，再点一下停止；也可以打开「打印时自动录音」，打印开始自动录、结束自动停
3. 每个画面的 ⚙ →「录音」标签页里可以试听、下载、删除录音

- 文件保存在 `/timelapse/<摄像头ID>/audio/`（和延时摄影同一个存储位置），单声道 96kbps，约 43MB/小时，单个文件最长 24 小时
- Docker 版需要容器能访问声卡：`compose.yml` 已挂载 `/dev/snd`（宿主机没有声卡也能正常启动）
- Linux 的 ALSA 麦克风是独占的：同一个麦克风同一时间只能录一路，录音时不能再试听；多个摄像头配了同一个麦克风时，后开始的会提示被占用。Windows 的麦克风一般可以共享
- 同一秒内重新开始录音不会覆盖旧文件（文件名自动加序号）

## 直播带声音

设置 → 摄像头 → 选好麦克风后打开「直播带声音」，直播画面就带声音了（WebRTC 和 HLS 都支持）：

- 浏览器只允许静音自动播放，所以画面默认静音，点右上角 🔇 打开声音
- 麦克风由推流使用，这时录音会自动改为从直播流里取声音，录音功能照常可用；推流重启（改设置等）时录音会接着录到一个新文件
- 推流启动时麦克风打不开（没插好、被占用）会自动只推画面，不影响视频；插好后在设置里保存一次或重启即可
- 仅 H.264 推流模式；MJPEG 模式没有声音

## 摄像头配置字段

网页设置页里都能改，存在 `config/data/cameras.json`（Windows：`data\cameras.json`）。

| 字段 | 说明 |
|------|------|
| id | 唯一标识，也是流文件名（`<id>.m3u8`）和延时摄影目录名 |
| device | 摄像头：`/dev/videoX`（Linux）、`dshow:<名称>`（Windows）、`http(s)://` MJPEG 地址、`rtsp(s)://` 地址、`bambu://bblp:<访问码>@<IP>`（拓竹 P1/A1） |
| mode | `h264` = HLS / WebRTC 流畅；`mjpeg` = 超低延迟直出 |
| input_format | 摄像头输出格式，默认 mjpeg；Insta360 等用 h264 |
| width / height / fps / bitrate | 推流规格 |
| webrtc | true = 额外推流到 mediamtx，页面可选 WebRTC 低延迟播放 |
| rotate | 画面旋转 0/90/180/270，直播和延时摄影都生效 |
| colorbalance / sharpen | ffmpeg 软件颜色平衡 / 锐化 |
| printer | Moonraker 地址（填 IP 自动补 `:7125`），显示打印进度 / ETA / 温度，提供暂停 / 取消 |
| printer_light | 可选打印机原生舱灯控制；ARCO 使用 `phrozen_arco` |
| timelapse | true = 打印时自动延时拍摄 |
| timelapse_hold | 延时视频结尾定格在成品画面的秒数，默认 10，0 = 不停留 |
| light_auto | true = 打印 / 暂停时自动开补光灯，多台打印机任一在打印即保持开灯 |
| sleep / sleep_no_viewer | 打印完成且无人观看 / 无人观看时停止推流 |
| audio_device | 麦克风：Linux `plughw:CARD=<名称>,DEV=<n>`，Windows `dshow:<名称>` |
| audio_print | true = 打印时自动录音 |
| audio_live | true = 直播带声音（仅 H.264 模式） |
| auto_name | true = 名称跟随实际设备 |
| usb_vendor / usb_reset | 掉线自动 USB 重置自愈（可选，仅 Linux） |
| max_width / max_height | 限制设置页可选的分辨率上限 |

## STM32 补光灯联动

`camlive` 不直接打开 HID 设备，而是代理到同一主机上的 STM32 `light_api.py`（默认
`http://127.0.0.1:8788`）。页面只读取状态；摄像头配置中的 `light_auto: true` 会让关联打印机
处于 `printing` 或 `paused` 时开灯，进入完成、错误、取消或待机状态时关灯。状态轮询只在开关边沿
写一次 USB，桥接服务失败时保留重试，不把失败伪装成成功。

部署主机侧桥接服务时，参考 STM32 固件仓库的 `MONITOR_INTEGRATION.md`，并设置专用 udev 规则
允许服务用户访问 `1209:0001`。运行 `camlive` 时可用 `LIGHT_API_URL` 指定桥接地址；不要把未鉴权
的 `light_api.py` 绑定到公网或直接让浏览器跨域访问。

代理接口：`GET /api/light/health`、`GET /api/light/status`、`POST /api/light/power`、
`POST /api/light/brightness`、`POST /api/light/color`。

`camlive` 对全局亮度实施固定上限 75%（协议值 `191/255`）。请求更高值时会被压到 191，
响应会同时返回 `requested_brightness`、`applied_brightness` 和 `max_brightness`。该限制是软件策略，
不能替代实际电流、线材、接插件和温升验证。

若摄像头没有暴露硬件白平衡控制，可在摄像头配置中使用 `colorbalance` 让 ffmpeg 做软件颜色平衡；
它只影响视频流，不改变摄像头固件设置。

## 环境变量（可选：网页里没设置时的默认值）

| 变量 | 说明 |
|------|------|
| PORT | Web 端口，默认 8081 |
| HOST_IP | 本机局域网 IP，mediamtx 用它告诉浏览器 WebRTC 连接地址（网页设置后通过 mediamtx 控制 API 实时下发） |
| CAMLIVE_USER / CAMLIVE_PASSWORD | 设置密码后全站需要登录；留空不启用 |
| WEBRTC_URL | WebRTC 播放页模板，默认 `http://{host}:8889/{id}/` |
| LIGHT_API_URL | 主机侧补光灯 light_api.py 地址 |
| MEDIAMTX_RTSP / MEDIAMTX_API | mediamtx 的推流地址和控制 API（compose.yml 和 Windows 启动器已设好） |
| CAMLIVE_DATA / CAMLIVE_TIMELAPSE / CAMLIVE_LOGS | 设置、延时摄影、日志的目录（默认：程序目录下的 `data`、`/timelapse`、`logs`） |

注意：WebRTC 播放页由 mediamtx（8889 端口）直接提供，不受 camlive 密码保护；
需要的话在 mediamtx.yml 里配置 `authInternalUsers`，或不要把 8889 暴露到不可信网络。

## 常见问题

- **画质差 / 卡**：调低分辨率或码率；用 MJPEG 模式看延迟
- **摄像头不在下拉列表里**：点「↻ 刷新」；Docker 版检查 compose.yml 的 `devices` 映射；Windows 版检查摄像头是否被其他软件（相机、微信、OBS 等）占用
- **WebRTC 黑屏**：「系统」里填对本机局域网 IP，或切换到 HLS 播放；Windows 版检查防火墙是否放行 mediamtx（8889 TCP、8189 UDP）
- **暂停 / 取消打印无效**：用设置页的「测试连接」确认打印机地址；Moonraker 若开启了鉴权，需要把 camlive 所在主机加入 `trusted_clients`
- **拓竹摄像头连不上**：核对 IP 和访问码；X1/H2D 系列确认已打开「LAN Only Liveview」；关掉 Bambu Studio / Handy 里正在看的摄像头；日志里会有「摄像头连接失败」的原因
- **画面出不来**：看 `logs/cam-<摄像头ID>.log`
- **重启后摄像头异常**：会自动重启推流 / USB 重置自愈，等待约 1 分钟
- **无核显 / AMD 机器（Docker）**：删除 compose.yml 中 `/dev/dri` 行，自动用软编码

## 项目结构

| 路径 | 说明 |
|------|------|
| `config/server.py` | 后端：网页、接口、打印机轮询、推流管理、延时摄影 |
| `config/index.html` | 网页界面（单文件） |
| `config/run_stream.py` | 生成并运行 H.264 推流的 ffmpeg 命令 |
| `config/mjpeg_server.py` | MJPEG 模式的采集和分发 |
| `config/camplatform.py` | 平台相关：路径、Linux v4l2/ALSA 与 Windows DirectShow 的设备枚举和 ffmpeg 输入参数 |
| `config/camsettings.py` | 系统设置、摄像头配置校验 |
| `config/camaudio.py` | 录音 |
| `config/bambu.py` | 拓竹 P1/A1 摄像头桥接 |
| `windows/` | Windows 启动器、打包脚本（`python windows/build.py`）、冒烟测试、mediamtx 配置、使用说明 |
| `.github/workflows/windows.yml` | 在 Windows 上打包并测试，发布 Release 时自动附上安装包；每次推送的测试版在 Actions 的 Artifacts 里 |
| `compose.yml` / `Dockerfile` / `mediamtx.yml` | Docker 部署 |

## 分享给他人前注意

- 实际配置在 `config/data/`（含密码哈希、拓竹访问码），不要发给别人
- 别人只需 `mkdir config` 启动，会自动拿到**通用模板**（config.example），再在网页里设置
- 容器每次启动会补齐 /app 里缺失的程序文件（不覆盖已有文件）
- `usb_vendor/usb_reset` 默认关闭：不配置就不会对未知设备做 USB 重置
- 镜像源：海外构建失败时 `docker build --build-arg BASE_IMAGE=debian:bookworm-slim .`

## 其他

- `tools/print-preview.html`：独立的 FDM 打印效果模糊预览小工具，与直播无关，直接用浏览器打开即可
- `config/vendor/hls.min.js`：内置 hls.js 1.5.20（Apache-2.0），离线可用
