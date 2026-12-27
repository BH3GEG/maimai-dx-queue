# 树莓派 4B 硬件接线与系统配置清单

## 1. PN532 模式设置与 GPIO 直连表

3.5 寸 SPI 触摸屏占用 Pin 1–26（含 `SPI0`），因此 PN532 必须接入暴露区域（Pin 27–40）的硬件串口 **UART5**。

- **拨码开关**：设置为 **HSU（UART）模式**（常见红板 V3：`SEL0=0, SEL1=0`）。
- **串口设备名**：在 Raspberry Pi OS Bookworm / Trixie（内核 6.6+/6.12）下，`dtoverlay=uart5` 对应的设备为 **`/dev/ttyAMA5`**，对应 `terminal/.env` 中配置 `NFC_DEVICE=tty:AMA5:pn532`。终端启动及重连前会自动发送 HSU 长前导唤醒帧 + `SAMConfiguration(Normal)`。

| PN532 引脚 | 树莓派 4B 引脚 | 说明 |
| :--- | :--- | :--- |
| `TXD` | **Pin 33** (`GPIO 13 / UART5_RXD`) | 串口交叉连接 |
| `RXD` | **Pin 32** (`GPIO 12 / UART5_TXD`) | 串口交叉连接 |
| `GND` | **Pin 34**（或 Pin 30 / 39） | 共地 |
| `VCC` | **3.3V**（Pin 1 或 Pin 17） | **严禁接 5V，严禁用普通 GPIO 供电**（射频峰值 100–150mA）；请通过长脚堆叠排母或 3.5 寸屏背面 3V3 焊点引出 |

## 2. 物理按键接线（无触摸方案）

当 3.5 寸 SPI 屏的触摸功能不可用或需要更耐用的街机手感时，推荐接入两颗常开微动按键（利用树莓派内部上拉，按下接地触发，无需外接电阻）。两组引脚均为相邻物理排针，可直接插 2P 杜邦线：

| 按键 | 功能 | 树莓派 4B 引脚（信号） | 树莓派 4B 引脚（接地） |
| :--- | :--- | :--- | :--- |
| 按键 1 (`BTN_NEXT_PIN`) | 下一批 / 结束本局（4 秒内连按两次防误触；弹窗时任意键返回） | **Pin 29** (`GPIO 5`) | **Pin 30** (`GND`) |
| 按键 2 (`BTN_QR_PIN`) | 无卡扫码排卡（弹窗时任意键返回） | **Pin 37** (`GPIO 26`) | **Pin 39** (`GND`) |

> 桌面调试（`WINDOWED=1`）时，键盘 `N` 对应按键 1，`Q` 或 `Space` 对应按键 2，`1`–`5` 对应模拟刷卡（需 `MOCK_NFC=1`）。

相关 `terminal/.env` 参数：

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `ENABLE_GPIO_BUTTONS` | `1` | 启用 Linux GPIO v2 物理按键监听（无需 `RPi.GPIO`） |
| `BTN_NEXT_PIN` | `5` | 按键 1 BCM GPIO 编号（Pin 29） |
| `BTN_QR_PIN` | `26` | 按键 2 BCM GPIO 编号（Pin 37） |
| `BTN_DEBOUNCE_MS` | `220` | 按键软件消抖时间（毫秒） |
| `ENABLE_TOUCH` | `0` | 是否启用电阻/电容触摸监听（接按键时默认关闭） |

## 3. 系统配置

### 3.1 `/boot/firmware/config.txt`
追加以下配置（以常见的 3.5 寸 SPI TFT 屏 `ili9486drmfb` 为例；如使用其他型号屏幕请替换对应 overlay）：

```ini
dtparam=spi=on
dtoverlay=piscreen,drm,speed=16000000,rotate=90
dtoverlay=uart5
dtparam=audio=on
disable_splash=1
```

> 3.5 寸 SPI 屏没有 3D GPU/EGL，若 `kmsdrm` 初始化报错，终端会自动回退到 `FramebufferOutput` 直写 `/dev/fb0`（默认 `FB_ROTATE=auto` 自动将横屏 `480×320` 界面旋转 90° 适配竖屏 `320×480` 物理 framebuffer）。

### 3.2 `/boot/firmware/cmdline.txt`
在同一行末尾追加（其中 `fbcon=map:2` 可防止系统控制台文字覆写 3.5 寸 SPI 屏的 `/dev/fb0`）：

```text
quiet loglevel=3 logo.nologo vt.global_cursor_default=0 fbcon=map:2
```

### 3.3 中文字体、音频、TTS 与用户组

```bash
sudo apt update
sudo apt install -y fonts-wqy-zenhei espeak-ng alsa-utils libusb-1.0-0 python3-venv python3-pip
sudo usermod -aG video,render,input,dialout,audio,gpio pi
```

音频输出默认支持树莓派 4B 的 **3.5mm 音频口**或**免驱 USB 小音箱**；可通过 `sudo raspi-config` → `System Options` → `Audio` 选择输出设备。

调整并**持久化保存**系统硬件音量：

```bash
# 交互调节（按 F6 选声卡，↑/↓ 调音量，M 取消静音，Esc 退出）
alsamixer
# 或命令行直接设置（控件名可用 amixer scontrols 查看）
amixer sset Headphone 80%
# 必须保存，重启或启用只读保护后才不会丢失
sudo alsactl store
```

### 3.4 一键安装脚本（推荐）

将项目上传到 `/home/pi/maimai-queue-system` 后直接运行 [install-pi.sh](install-pi.sh)（自动启用 UART5、装字体/音频/TTS、可选配 WiFi、建 `.venv` 并启用自启）：

```bash
cd /home/pi/maimai-queue-system
WIFI_SSID="机厅WiFi" WIFI_PASS="密码" DEVICE_TOKEN="change-me-device-token" CARD_SALT="你的盐值" ARCADE_ID=1 bash deploy/install-pi.sh
```

查看运行日志：

```bash
journalctl -u maimai-terminal.service -f
```

### 3.5 在 Linux 云服务器打包可烧录 TF 卡镜像（`.img.xz`）

```bash
cd /opt/maimai_dx_queue_spec
sudo WIFI_SSID="机厅WiFi" WIFI_PASS="密码" DEVICE_TOKEN="change-me-device-token" CARD_SALT="你的盐值" ARCADE_ID=1 bash deploy/build-pi-image.sh
```

生成 `dist/maimai-dx-pi4b.img.xz` 后，使用 Raspberry Pi Imager 或 balenaEtcher 烧录到 TF 卡即可；首次通电联网后会自动完成依赖安装并拉起终端。

## 4. 音频提示与中文语音播报参数（`terminal/.env`）

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `ENABLE_AUDIO` | `1` | 启用提示音效（`terminal/sounds/*.wav`，缺失时自动合成，可替换为自定义 WAV） |
| `AUDIO_VOLUME` | `0.85` | 音量（`0.0` ~ `1.0`） |
| `ENABLE_TTS` | `1` | 启用中文语音播报（叫号自动播报「请 xxx、xxx 上机」） |
| `TTS_ENGINE` | `auto` | `auto`（优先在线 `edge-tts`，断网自动回退离线 `espeak-ng`）/ `edge` / `espeak` / `sapi` / `off` |
| `TTS_VOICE` | `zh-CN-XiaoxiaoNeural` | `edge-tts` 中文音色 |
| `TTS_ANNOUNCE_SWIPE` | `1` | 刷卡/扫码 Toast 时是否同时播报简短中文提示 |

## 5. 防断电只读保护（联调完成后启用）

在确认终端读写卡、触控、WSS 重连和字体显示全部正常后，运行：

```bash
sudo raspi-config
```

路径：`Performance Options -> Overlay File System -> Enable`。启用后重启，即可在机厅直接断电而不损坏 TF 卡文件系统。

> 如需修改 `.env` 或更新代码，请先临时关闭 Overlay File System 并重启。
