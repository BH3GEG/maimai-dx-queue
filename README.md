# maimaiDX 智能排卡系统

线下舞萌 DX（maimaiDX）机厅实体刷卡 / 无卡扫码排队、物理按键交互、语音播报与 QQ 群实时联动系统。采用**公网云端主服务器作为唯一数据源（SSOT）**，树莓派终端与本地 NAS（NapCatQQ）均主动向云端发起 TLS/WSS 长连接。

---

## 核心特性

- **双人（1P/2P）真实拼机逻辑**：空机单人刷卡开启 60 秒拼机窗口；窗口到期或 2P 入座后锁局；支持混合退席与双人批量叫号；预计等待时间按 2 人/局智能计算。
- **全卡种兼容 NFC 读取**：树莓派通过 PN532（UART5 HSU 模式）使用底层 `clf.sense()` 读取，支持 FeliCa / Amusement IC、MIFARE Classic / 老款 Aime、Type2 / NTAG、Type4 / HCE 与 106B 卡片，卡号本地加盐 SHA256 后上报。
- **无卡动态二维码排卡**：按物理按键弹出 60 秒动态二维码，手机扫码即可排卡/查看/退队，后续可在 QQ 群 `/绑定 XXXX` 无缝合并账号并同步昵称。
- **物理按键 + 无触摸街机看板**：480×320 高对比度暗色 UI，展示 1P/2P 并排席位、2×2 等待队列和双按键状态栏；Linux GPIO v2 驱动两颗常开按键（防误触连按确认切下一批 + 一键弹码），并支持 SDL/kmsdrm 不可用时自动直写 `/dev/fb0`。
- **音效 + 中文语音播报**：内置 5 种提示音效 WAV（缺失时自动合成），支持在线 `edge-tts` 与离线 `espeak-ng` 中文语音叫号。
- **QQ 群多机台深度联动**：支持同群多机台按 `short_name` 简称查询、`@` 批量叫号提醒、远程退卡与管理员指令；非阻塞事件分发 + 限流熔断防风控。
- **Web 管理后台（`/admin`）**：支持实时看 1P/2P 队列、切人/清队/踢人/维护开关、手动绑卡（支持 `card_hash` 或 `UID + CARD_SALT`）、机台简称维护、重置 `DEVICE_TOKEN` 与日志查看。

---

## 硬件清单（单机台终端）

| 组件 | 推荐型号 / 接线 |
| :--- | :--- |
| 主控 | Raspberry Pi 4B（Raspberry Pi OS Lite 64-bit） |
| 读卡器 | PN532 NFC 模块（拨码 HSU 模式，接 UART5 `/dev/ttyAMA5`：Pin 32/33/34 + 3.3V） |
| 显示屏 | 3.5 寸 SPI TFT 屏（480×320，`ili9486drmfb` 直写 `/dev/fb0`） |
| 物理按键 | 2 颗常开微动/机械轴按键（Pin 29+30 下一批，Pin 37+39 无卡扫码） |
| 音频输出 | 3.5mm 音频口或免驱 USB 小音箱 |

---

## 目录结构

```text
maimai-dx-queue/
├── docs/
│   └── ARCHITECTURE.md             # 完整项目架构、状态机、接口与 Redis 设计文档
├── server/                         # 公网云端主服务器 (FastAPI + Redis 7 + SQLAlchemy)
│   ├── app/                        # core / db / terminal / h5 / onebot / admin
│   ├── tests/                      # 服务端单元测试与集成测试
│   ├── Dockerfile
│   ├── docker-compose.yml          # 监听 127.0.0.1:8000 + Redis 7
│   ├── .env.example
│   └── requirements*.txt
├── terminal/                       # 树莓派 4B Pygame 终端
│   ├── main.py                     # UI 主循环与统一事件分发
│   ├── config.py                   # 环境变量配置
│   ├── state.py                    # 线程安全状态机与时钟偏差补偿
│   ├── ui_renderer.py              # 480×320 无触摸双按键看板
│   ├── fb_backend.py               # /dev/fb0 直写后端 (自动旋转) + 可选触摸
│   ├── gpio_buttons.py             # Linux GPIO v2 物理按键驱动
│   ├── nfc_worker.py               # PN532 HSU 唤醒 + clf.sense + 模拟刷卡
│   ├── ws_client.py                # WSS 长连接与心跳重连
│   ├── audio_player.py             # WAV 提示音与中文 TTS
│   ├── tests/                      # 终端单元测试
│   ├── .env.example
│   └── requirements.txt
├── deploy/                         # 部署模板与操作指南
│   ├── cloud-deploy-guide.md       # 云服务器 Docker + Nginx 443 + 联调指南
│   ├── raspberry-pi-hardware.md    # 树莓派接线、按键、UART5、音频与只读保护指南
│   ├── nginx-ws.conf               # Nginx TLS + WebSocket 反向代理模板
│   ├── napcat-onebot-client.example.json
│   ├── maimai-terminal.service     # systemd 自启服务模板
│   ├── install-pi.sh               # 树莓派一键安装脚本
│   └── build-pi-image.sh           # Linux 宿主机打包 .img.xz 镜像脚本
├── LICENSE                         # GNU GPL-3.0 开源协议
└── maimai_dx_queue_spec.md         # 原始需求与设计规范
```

---

## 文档导航

- **完整架构与业务逻辑**：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- **云服务器部署与联调（含宝塔面板、数据重置）**：[deploy/cloud-deploy-guide.md](deploy/cloud-deploy-guide.md)
- **树莓派硬件接线与系统配置**：[deploy/raspberry-pi-hardware.md](deploy/raspberry-pi-hardware.md)
- **原始项目规范**：[maimai_dx_queue_spec.md](maimai_dx_queue_spec.md)

---

## 快速开始

### 1. 本地开发与运行测试

```powershell
py -3.13 -m venv .venv
.venv\Scripts\python.exe -m pip install -r server\requirements-dev.txt pygame "qrcode[pil]" websocket-client requests python-dotenv
.venv\Scripts\pytest.exe server/tests terminal/tests -v
```

### 2. 本地模拟终端调试（无硬件）

`MOCK_NFC=1` 与 `WINDOWED=1` 模式下以 `480×320` 窗口运行，按键 `1`–`5` 模拟刷卡，`N` 对应按键 1（下一批），`Q` / `Space` 对应按键 2（无卡扫码），`ESC` 退出：

```powershell
$env:MOCK_NFC="1"
$env:WINDOWED="1"
$env:ENABLE_GPIO_BUTTONS="0"
$env:SERVER_HTTP_URL="http://127.0.0.1:8000"
$env:SERVER_WS_URL="ws://127.0.0.1:8000/ws/terminal"
$env:DEVICE_TOKEN="your-device-token"
.venv\Scripts\python.exe terminal\main.py
```

### 3. 云端服务器启动

```bash
cd server
cp .env.example .env
# 编辑 .env 填入 ONEBOT_TOKEN、ADMIN_PASSWORD、DEFAULT_DEVICE_TOKEN 等配置
docker compose up -d --build
```

后端仅监听 `127.0.0.1:8000`，由 Nginx 在 `443` 端口统一终结 TLS 并反向代理 `/ws/terminal`、`/ws/onebot` 与 `/`（详见 [deploy/cloud-deploy-guide.md](deploy/cloud-deploy-guide.md)）。

### 4. QQ 群常用指令

| 指令 | 权限 | 说明 |
| :--- | :--- | :--- |
| `几卡` / `舞萌几卡` / `/queue` | 全员 | 查询本群全部机台 |
| `<简称>几卡` / `/queue <简称>` | 全员 | 查询指定简称机台 |
| `/绑定 XXXX` | 全员 | 关联 4 位绑定码并同步群名片 |
| `/退卡 [简称]` | 全员 | 退出自己排队中的槽位 |
| `/帮助` | 全员 | 查看指令列表 |
| `/清队 [简称]`、`/踢出 [简称] <序号>`、`/维护 [简称] 开\|关` | 管理员 | 群内运维管理 |

> Web 管理后台访问地址：`https://<你的域名>/admin`（密码由 `server/.env` 中的 `ADMIN_PASSWORD` 配置）。

---

## 开源协议

本项目基于 **GNU General Public License v3.0 (GPL-3.0)** 协议开源，完整条款见 [LICENSE](LICENSE)。

您可以自由使用、学习和修改本项目代码；若对外分发修改后的版本或衍生作品，必须同样以 GPL-3.0 协议开源并保留原作者版权声明。
