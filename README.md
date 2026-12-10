# camlive — UVC 摄像头直播容器

双路 USB 摄像头 HLS/MJPEG 直播 + Klipper 打印机状态叠加 + 云台控制(支持时)。

## Windows 免安装版

不想装 Docker 的话, 到 [Releases](https://github.com/MESFET5198/camlive/releases) 下载 `camlive-windows-x64.zip`:
Python、ffmpeg、mediamtx 都已包含, 解压后双击 **启动camlive.bat**, 浏览器会自动打开。
USB 摄像头、麦克风在 设置 → 摄像头 里直接下拉选择(会列出支持的分辨率), 打印机填 IP 即可。
详见压缩包里的「使用说明.txt」。Windows 版不支持云台/对焦等摄像头参数调节和 USB 重置。

安装包由 GitHub Actions 在 Windows 上自动打包并测试(`windows/build.py`、`.github/workflows/windows.yml`),
发布 Release 时自动附上; 每次推送代码的测试版在 Actions 页面的 Artifacts 里下载。

## 快速开始(Docker)

1. 加载镜像: `docker load -i camlive-generic.tar`，或自行构建:
   `docker build -t camlive:generic .`（海外加 `--build-arg BASE_IMAGE=debian:bookworm-slim`）
2. 创建配置目录: `mkdir -p config` (可空, 首次启动自动填充默认配置)
3. 按你的机器修改 `compose.yml` 的 `devices` 段(摄像头节点数量不同)
4. `docker compose up -d` → 打开 http://<机器IP>:8081
5. 点右上角 **⚙ 设置**，在网页里完成全部配置:
   - 摄像头与打印机: 设备、分辨率、旋转、打印机地址(带「测试连接」)、舱灯、延时摄影、补光灯联动等
   - 系统: 本机局域网 IP(WebRTC 用)、WebRTC 地址、补光灯服务地址、访问密码

网页保存的配置在 `config/data/`（`cameras.json`、`settings.json`），不纳入 git，
所以 `git pull` 更新程序不会和你的设置冲突。首次启动时会从 `config/cameras.json` 复制一份作为初始配置，
之后 `config/cameras.json` 只是模板，改它不再生效。`.env` 里的值只作为网页未设置时的默认值。

## 摄像头配置字段(网页设置页中均可修改; 存于 config/data/cameras.json)

| 字段 | 说明 |
|------|------|
| id | 唯一标识, 也是流文件名(dji.m3u8) |
| device | 摄像头设备节点 /dev/videoX |
| mode | h264=HLS 流畅 / mjpeg=超低延迟直出 |
| input_format | 摄像头输出格式, 默认 mjpeg; Insta360 等用 h264 |
| webrtc | true=额外推流到 mediamtx, 页面可选 WebRTC 低延迟播放 |
| rotate | 画面旋转 0/90/180/270, H.264 和 MJPEG 模式都生效 |
| colorbalance / sharpen | ffmpeg 软件颜色平衡 / 锐化 |
| timelapse | true=打印时自动延时拍摄, 结束后合成 mp4 到 /timelapse |
| timelapse_hold | 延时视频结尾定格在成品画面的秒数, 默认 10, 0 = 不停留(打印结束时会再补抓一张成品帧) |
| light_auto | true=打印/暂停时自动开补光灯, 多台打印机任一在打印即保持开灯 |
| sleep / sleep_no_viewer | 打印完成且无人观看 / 无人观看时停止推流 |
| width/height/fps/bitrate | 默认规格 |
| printer | Moonraker 地址, 叠加显示打印进度/ETA/温度 |
| printer_light | 可选打印机原生舱灯控制；ARCO 使用 `phrozen_arco` |
| auto_name | true=名称跟随实际设备 |
| usb_vendor/usb_reset | 掉线自动 USB 重置自愈(可选) |
| audio_device / audio_print | 录音用的麦克风(ALSA, 如 plughw:CARD=Camera,DEV=0) / 打印时自动录音 |
| audio_live | true=直播带声音(麦克风交给推流, 录音改从直播流取声音), 仅 H264 推流模式 |

## 特性

- HLS 1s 分片低延迟; MJPEG 模式 ~0.5s
- Intel 核显 VAAPI 硬编码(自动回退软编码, 兼容 AMD/ARM)
- 打印进度: 状态/百分比/层数/**预计完成时刻**/剩余时间/喷头热床温度; 结束后显示完成时间和用时
  - 预计时间 = 切片软件预估(Moonraker 元数据) 与 实际进度外推 按进度加权, 越打越准
  - 打印机统一由后端每 3s 轮询一次并缓存, 多个浏览器同时打开也不会增加打印机负担
- 摄像头掉线自愈: 重启进程 → 60s 后 USB 重置
- PTZ/变焦控制(支持云台的相机)
- 可选 STM32 USB HID 补光灯联动: 通过主机侧 `light_api.py` 读取状态并控制开关/亮度/RGB
- ARCO 原生舱内灯: 配置 `printer_light: phrozen_arco` 后由后端通过 Moonraker 安全代理开关
- 每个画面的 ⚙ 展开/收起设置面板(防误触); 单画面模式可用 `#cam=<id>` 直接打开
- 可选访问密码(HTTP Basic), 只对外提供页面/流文件, cameras.json 和源码不可下载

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

## 录音

录音从 USB 摄像头自带的麦克风或其他 USB 麦克风录 MP3：

1. 设置 → 摄像头 → 「录音」里选择麦克风，点「试听 3 秒」确认能录到声音
2. 画面右上角出现 🎙 按钮：点一下开始，再点一下停止；也可以打开「打印时自动录音」，打印开始自动录、结束自动停
3. 每个画面的 ⚙ →「录音」标签页里可以试听、下载、删除录音

- 文件保存在 `/timelapse/<摄像头ID>/audio/`（和延时摄影同一个存储卷），单声道 96kbps，约 43MB/小时，单个文件最长 24 小时
- 需要容器能访问声卡：`compose.yml` 已挂载 `/dev/snd`（宿主机没有声卡也能正常启动），更新后要 `docker compose up -d` 重建容器
- 同一个麦克风同一时间只能被一个程序使用，录音时不能再试听

## 拓竹 Bambu 打印机摄像头

设置 → 摄像头 → 摄像头下拉框选「拓竹 Bambu 打印机摄像头」，选型号、填打印机 IP 和访问码（打印机屏幕「设置 → 网络/WLAN」里查看）：

- **X1 / X1C / X1E / H2D / P2S**：标准 RTSPS 视频流，需在打印机网络设置里打开「LAN Only Liveview（局域网直播）」；这是单独的开关，**不需要**开启局域网模式（LAN Only Mode），拓竹云和 Bambu Handy 照常可用
- **P1P / P1S / A1 / A1 mini**：拓竹私有协议（6000 端口），camlive 内置转换，帧率约 1~5 fps，打印机上不需要改任何设置
- 同一时间只有一个程序能连接打印机摄像头，看画面时请关掉 Bambu Studio / Bambu Handy 里的摄像头
- 推流、WebRTC、延时摄影都可用；打印进度目前只支持 Klipper/Moonraker（拓竹的进度走 MQTT，暂未接入）

## 直播带声音

设置 → 摄像头 → 选好麦克风后打开「直播带声音」，直播画面就带声音了（WebRTC 和 HLS 都支持）：

- 浏览器只允许静音自动播放，所以画面默认静音，点右上角 🔇 打开声音
- 麦克风由推流使用，这时录音会自动改为从直播流里取声音，录音功能照常可用；推流重启（改设置等）时录音会接着录到一个新文件
- 推流启动时麦克风打不开（没插好、被占用）会自动只推画面，不影响视频；插好后在设置里保存一次或重启容器即可
- 仅 H264 推流模式；MJPEG 模式没有声音

## 环境变量(.env, 可选: 网页里没设置时的默认值)

| 变量 | 说明 |
|------|------|
| PORT | Web 端口, 默认 8081 |
| HOST_IP | 本机局域网 IP, mediamtx 用它告诉浏览器 WebRTC 连接地址(网页设置后通过 mediamtx 控制 API 实时下发) |
| CAMLIVE_USER / CAMLIVE_PASSWORD | 设置密码后全站需要登录; 留空不启用 |
| WEBRTC_URL | WebRTC 播放页模板, 默认 `http://{host}:8889/{id}/` |
| LIGHT_API_URL | 主机侧补光灯 light_api.py 地址 |

注意: WebRTC 播放页由 mediamtx (8889 端口) 直接提供, 不受 camlive 密码保护;
需要的话在 mediamtx.yml 里配置 `authInternalUsers`，或不要把 8889 暴露到不可信网络。

## 常见问题

- 画质差/卡: 调低分辨率或码率; 用 MJPEG 模式看延迟
- 摄像头不在列表: 设置页「设备」输入框会列出容器内能看到的 /dev/video*; 没有的话检查 compose.yml 的 devices 映射
- 暂停/取消打印无效: 用设置页的「测试连接」确认打印机地址; Moonraker 若开启了鉴权, 需要把 camlive 所在主机加入 trusted_clients
- 重启容器后摄像头异常: 容器会自动 USB 重置自愈, 等待 ~1 分钟
- 无核显/AMD 机器: 删除 compose.yml 中 /dev/dri 行, 自动用软编码

## 分享给他人前注意

- 实际配置在 `config/data/`(含密码哈希), 不要发给别人
- 别人只需 `mkdir config` 启动, 会自动拿到**通用模板**(config.example), 再按需编辑
- 容器每次启动会补齐 /app 里缺失的程序文件(不覆盖已有文件)
- `usb_vendor/usb_reset` 默认关闭: 不配置就不会对未知设备做 USB 重置
- 镜像源: 海外构建失败时 `docker build --build-arg BASE_IMAGE=debian:bookworm-slim .`

## 其他

- `tools/print-preview.html`: 独立的 FDM 打印效果模糊预览小工具, 与直播无关, 直接用浏览器打开即可
- `config/vendor/hls.min.js`: 内置 hls.js 1.5.20 (Apache-2.0), 离线可用
