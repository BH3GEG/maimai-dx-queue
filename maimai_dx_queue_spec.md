# maimaiDX 智能排卡系统 — 完整开发规范与实施方案

> **致 AI 编程助手（Antigravity IDE）的执行说明**：本文档为本项目的唯一权威设计规范。请严格遵循文档中锁定的技术栈、硬件约束、目录结构、数据库 Schema 与通信协议进行分阶段实现，**不要擅自替换已锁定的方案**（如：禁止将树莓派端改为 Chromium 浏览器 Kiosk、禁止要求在 NAS 端额外部署 NoneBot/Koishi 中转、禁止更换为仅支持 14443-A 的 RC522 驱动）。

## 1. 项目概述与架构约束

本系统用于线下舞萌 DX（maimaiDX）机厅的实体刷卡/无卡扫码排队与 QQ 群实时联动，由三个解耦组件构成，以**公网云端主服务器作为唯一数据源（Single Source of Truth）**，所有内网设备（树莓派与本地 NAS）均主动向云端发起长连接，免去公网 IP 与内网穿透。

### 1.1 已锁定的三端技术栈

| 组件 | 运行载体 | 锁定技术栈 | 与云端通信方式 |
| :--- | :--- | :--- | :--- |
| **云端主服务器 (`server/`)** | 公网 Linux 服务器（Docker Compose） | Python 3.11+、FastAPI、Redis 7、SQLAlchemy 2.0（默认 SQLite，兼容 PostgreSQL）、轻量原生 H5 页面（FastAPI 直接返回 HTML） | 提供 HTTPS REST、无卡扫码 H5、树莓派 WSS、OneBot v11 反向 WS 服务端 |
| **线下排卡终端 (`terminal/`)** | 树莓派 4B + 3.5 寸 SPI 触摸屏（480×320）+ GPIO UART5 直连 PN532 | Raspberry Pi OS Lite（无桌面）、Python 3、Pygame 2.x、`nfcpy`、`qrcode`、`websocket-client`、`systemd` | HTTPS 上报刷卡/触控/拉取动态码；WSS 订阅队列全量快照 |
| **QQ 群机器人接入** | 本地 NAS 已部署的 NapCatQQ | OneBot v11 原生反向 WebSocket 客户端（无需在 NAS 新增任何业务容器） | NapCat 主动发起 WSS 连接至云端 `/ws/onebot` |

### 1.2 全局工程要求

- **开发期可本地调试**：树莓派端必须支持 `MOCK_NFC=1` 和 `WINDOWED=1` 环境变量，使开发者在无 PN532 与无 3.5 寸屏的桌面环境下也能以 `480×320` 窗口运行，并通过键盘数字键 `1`–`5` 模拟不同实体卡刷卡。
- **全量类型注解与配置外置**：所有 Python 代码使用标准类型注解与 Pydantic v2 模型；敏感密钥、Token、群号、串口路径全部通过 `.env` 注入，仓库仅提交 `.env.example`。
- **断网自愈与断电安全**：树莓派端开机不强依赖网络就绪即可亮屏，断网后自动指数退避重连；终端联调完成后配合树莓派 Overlay File System 实现防断电保护。

## 2. Monorepo 仓库目录结构

请按以下目录结构初始化项目：

```text
maimai-queue-system/
├── README.md
├── server/                                 # 公网云端主服务器
│   ├── Dockerfile
│   ├── docker-compose.yml                  # FastAPI + Redis 7
│   ├── requirements.txt
│   ├── .env.example
│   ├── app/
│   │   ├── main.py                         # FastAPI 入口、生命周期（启动巡检协程与事件总线）
│   │   ├── config.py                       # Pydantic Settings 配置加载
│   │   ├── db/
│   │   │   ├── session.py                  # 异步 SQLAlchemy 会话与建表
│   │   │   └── models.py                   # ORM 模型（arcades / players / nfc_cards / queue_logs）
│   │   ├── core/
│   │   │   ├── redis_client.py             # Redis 异步客户端与分布式锁工具
│   │   │   ├── events.py                   # 内部异步事件总线
│   │   │   ├── queue_service.py            # 核心排卡状态机（唯一写队列入口，统一服务刷卡与扫码）
│   │   │   └── scheduler.py                # 5s 定时巡检（过号顺延 + 树莓派掉线告警）
│   │   ├── terminal/
│   │   │   ├── router.py                   # /api/v1/terminal/* (swipe/action/qr) 与 /ws/terminal
│   │   │   ├── schemas.py                  # 刷卡请求/响应、动态码与快照 Pydantic 模型
│   │   │   └── ws_manager.py               # 按 arcade_id 管理树莓派 WSS 连接池
│   │   ├── h5/
│   │   │   ├── router.py                   # /h5/scan 与 /api/v1/h5/action（无卡随机游客扫码排卡）
│   │   │   └── templates/
│   │   │       └── scan.html               # 零构建极简移动端 H5 页面（显示状态与 4 位绑定码）
│   │   └── onebot/
│   │       ├── router.py                   # /ws/onebot 握手鉴权与消息接收循环
│   │       ├── manager.py                  # active_bots[self_id] 连接池 + echo RPC 等待器
│   │       ├── dispatcher.py               # 群白名单、冷却检查与群指令路由
│   │       └── notifier.py                 # 领域事件订阅 + 1.8s 限速发送队列 + 防抖节流
│   └── tests/
│       ├── test_queue_state_machine.py     # 状态机全分支单元测试（含无卡随机游客与频率限制）
│       └── test_onebot_dispatcher.py       # OneBot 指令、游客/实体卡绑定合并与冷却测试
├── terminal/                               # 树莓派 4B 排卡终端
│   ├── requirements.txt
│   ├── .env.example
│   ├── main.py                             # 主线程 Pygame 循环 + 双后台守护线程
│   ├── config.py                           # 读取 .env
│   ├── state.py                            # 线程安全 AppState（队列快照 / 在线状态 / Toast / 二维码弹窗）
│   ├── nfc_worker.py                       # PN532 UART5 读卡线程（含 MOCK_NFC 键盘模拟）
│   ├── ws_client.py                        # 云端 WSS 订阅与 30s 心跳重连线程
│   └── ui_renderer.py                      # 480x320 高对比度 UI、二维码弹窗渲染与触控命中检测
└── deploy/                                 # 部署模板与硬件说明
    ├── maimai-terminal.service             # 树莓派 systemd 自启配置
    ├── napcat-onebot-client.example.json   # NapCat 反向 WS 客户端配置模板
    ├── nginx-ws.conf                       # 云端 HTTPS/WSS 反向代理配置模板
    └── raspberry-pi-hardware.md            # 硬件接线、UART5 启用与只读保护清单
```

## 3. 硬件接线与树莓派系统约束

### 3.1 GPIO 引脚直连表（避开 3.5 寸屏前 26 针）

3.5 寸 SPI 触摸屏占用树莓派 4B 的 Pin 1–26（含 `SPI0`）。PN532 拨码开关必须拨至 **HSU（UART）模式**（常见红板 V3 为 `SEL0=0, SEL1=0`），接入暴露区域（Pin 27–40）的硬件串口 **UART5**：

| PN532 引脚 | 树莓派 4B 引脚 | 说明 |
| :--- | :--- | :--- |
| `TXD` | **Pin 33** (`GPIO 13 / UART5_RXD`) | 串口交叉连接 |
| `RXD` | **Pin 32** (`GPIO 12 / UART5_TXD`) | 串口交叉连接 |
| `GND` | **Pin 34**（或 Pin 30 / 39） | 共地 |
| `VCC` | **3.3V**（Pin 1 或 Pin 17） | **严禁接 5V，严禁用普通 GPIO 供电**（射频峰值 100–150mA）；通过长脚堆叠排母或 3.5 寸屏背面 3V3 焊点引出 |

### 3.2 树莓派系统级配置要点

- `/boot/firmware/config.txt`：追加 `dtoverlay=uart5`、`disable_splash=1` 及对应 3.5 寸屏驱动 overlay。
- `/boot/firmware/cmdline.txt`：行尾追加 `quiet loglevel=3 logo.nologo vt.global_cursor_default=0` 隐藏启动日志。
- 中文字体依赖：`sudo apt install -y fonts-wqy-zenhei`（UI 渲染器优先加载文泉驿正黑，开发机可回退到系统常见中文字体）。
- 无桌面显示驱动：`systemd` 服务中通过环境变量指定 `SDL_VIDEODRIVER=kmsdrm`（若使用传统 `fbtft` 生成 `/dev/fb1`，则改用 `SDL_VIDEODRIVER=fbcon` 与 `SDL_FBDEV=/dev/fb1`）。
- 权限与开机策略：`User=pi` 需加入 `video, input, dialout` 用户组；`systemd` 依赖 `After=local-fs.target`（不阻塞等待网络），配置 `Restart=always` 与 `RestartSec=3`。

## 4. 数据库表结构（SQLAlchemy 2.0）

```sql
CREATE TABLE arcades (
    id                INTEGER PRIMARY KEY,
    name              VARCHAR(64) NOT NULL,
    qq_group_id       BIGINT NOT NULL,
    bot_self_id       BIGINT NOT NULL,
    device_token_hash VARCHAR(64) NOT NULL,
    avg_round_minutes INTEGER NOT NULL DEFAULT 12,
    call_timeout_sec  INTEGER NOT NULL DEFAULT 120,
    status            VARCHAR(16) NOT NULL DEFAULT 'OFFLINE',
    created_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE players (
    id         INTEGER PRIMARY KEY,
    qq_id      BIGINT UNIQUE,                        -- 未绑定 QQ 时为 NULL
    web_token  VARCHAR(64) UNIQUE,                   -- 无卡扫码随机游客的持久化浏览器身份凭证
    nickname   VARCHAR(64) NOT NULL,                 -- 优先同步 QQ 群名片；未绑定则如 "玩家#A3F1" / "游客#7C4B"
    is_admin   BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE nfc_cards (
    card_hash  VARCHAR(64) PRIMARY KEY,
    card_type  VARCHAR(16) NOT NULL,
    player_id  INTEGER NOT NULL REFERENCES players(id),
    label      VARCHAR(32) NOT NULL DEFAULT '默认卡',
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE queue_logs (
    id           INTEGER PRIMARY KEY,
    arcade_id    INTEGER NOT NULL,
    player_id    INTEGER NOT NULL,
    card_hash    VARCHAR(64),                        -- 无卡扫码排卡时为 NULL
    action       VARCHAR(16) NOT NULL,               -- ENQUEUE / PLAY / FINISH / LEAVE / SKIP / KICK
    wait_seconds INTEGER NOT NULL DEFAULT 0,
    created_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
```

## 5. Redis 实时状态机规范

### 5.1 Key 设计

| Key | 类型 | TTL | 说明 |
| :--- | :--- | :--- | :--- |
| `mq:arcade:{aid}:state` | Hash | 永久 | `status` (`IDLE`/`PLAYING`/`CALLING`/`MAINTENANCE`)、`current_slot_id`、`calling_slot_id`、`calling_expire_at`、`pi_last_seen` |
| `mq:arcade:{aid}:queue` | List | 永久 | 等待中的 `slot_id` 列表（队头为下一位） |
| `mq:slot:{slot_id}` | Hash | 24h | `player_id`、`nickname`、`qq_id`、`card_hash`、`status` (`WAITING`/`CALLING`/`PLAYING`)、`joined_at` |
| `mq:arcade:{aid}:player_slot` | Hash | 永久 | `player_id -> slot_id`，保证同一玩家同一机台最多占 1 个坑位 |
| `mq:bind:{code4}` | String | 300s | 4 位数字绑定码 → JSON(`player_id`, `card_hash`, `web_token`, `arcade_id`)，统一支持实体卡与无卡游客在群内绑定 QQ |
| `mq:qr:{qr_code}` | String | 60s | 树莓派动态二维码一次性/短期令牌 → JSON(`arcade_id`, `created_at`)，防截图云排卡 |
| `mq:qr_rl:{aid}:{client_ip}` | String | 30s | 无卡扫码入队频率限制（同 IP 同机台 30 秒内仅允许 1 次入队） |
| `mq:lock:arcade:{aid}` | String | 3s | 分布式互斥锁（使用 `SET NX PX 3000` + Lua 脚本安全释放） |
| `mq:bot:cd:{group_id}:{cmd}` | String | 10s | QQ 群查询冷却标记 |
| `mq:bot:broadcast_cd:{aid}` | String | 180s | 队列变动主动播报节流窗口 |

### 5.2 核心状态机流转规则（`queue_service.py`）

实体刷卡与无卡网页扫码最终都解析出 `player_id`，然后进入**完全一致**的排卡状态机（加锁 `mq:lock:arcade:{aid}`，变更后统一触发 `QUEUE_UPDATED` 领域事件并写 `queue_logs`）：

1. **身份解析（双入口归一）**：
   - **NFC 刷卡入口**：用 `card_hash` 查 `nfc_cards`。若未登记，自动创建临时 `players` 记录（如 `玩家#A3F1`）与 `nfc_cards` 映射，生成 4 位 `bind_code` 写入 `mq:bind:{code4}`（TTL 300s），不阻断入队。
   - **无卡扫码入口**：校验动态码 `mq:qr:{qr_code}` 有效。检查浏览器 Cookie / `localStorage` 中的 `web_token`；若无有效 `web_token`，先检查 `mq:qr_rl:{aid}:{client_ip}` 频率限制（未超限则写入 30s 限频键），自动创建随机游客 `players` 记录（如 `游客#7C4B` + 随机 32 字节 `web_token`），并生成 4 位 `bind_code` 写入 `mq:bind:{code4}`（TTL 300s）。
2. **分支 A — 玩家处于 `CALLING`**：清除 `calling_slot_id` 与 `calling_expire_at`，将该坑位切为 `PLAYING` 并写入 `current_slot_id`，机台状态置为 `PLAYING`，返回 `toast.level="info"`, `title="确认上机成功"`。
3. **分支 B — 玩家处于 `PLAYING`**：当前玩家出队（清理 `current_slot_id` 与 `player_slot`）；若 `queue` 非空，弹出队头切为 `CALLING`、设置 `calling_expire_at = now + call_timeout_sec`，派发 `PLAYER_CALLED` 事件；若 `queue` 为空，机台切为 `IDLE` 并派发 `ARCADE_IDLE` 事件。
4. **分支 C — 玩家处于 `WAITING`**：从 `queue` 和 `player_slot` 中移除该玩家（主动退队），返回 `toast.level="warn"`, `title="已退出排队"`。
5. **分支 D — 玩家不在队中**：若机台为 `IDLE` 且队列为空，直接进入 `PLAYING`（`title="当前空闲 · 直接上机"`）；否则 `RPUSH` 至队尾进入 `WAITING`（`title="已入队 · 第 N 位"`；若为未绑定 QQ 的新卡或随机游客，`subtitle="群发 /绑定 XXXX 关联QQ"`）。
6. **维护拦截**：若机台为 `MAINTENANCE`，拒绝入队并返回 `toast.level="error"`, `title="机台维护中"`。

### 5.3 后台 5 秒定时巡检（`scheduler.py`）

- **过号检查**：若 `calling_slot_id` 非空且 `now > calling_expire_at`，将该坑位标记 `SKIP`，写流水并自动弹出下一位进入 `CALLING`（或切回 `IDLE`）。
- **离线检查**：若 `arcade.status == "ONLINE"` 且 `now - pi_last_seen > 120`，置为 `OFFLINE` 并派发 `TERMINAL_OFFLINE` 事件通知 QQ 群。

## 6. 通信接口协议规范

### 6.1 树莓派 HTTP 接口（鉴权：`Authorization: Bearer <DEVICE_TOKEN>`）

- **`POST /api/v1/terminal/swipe`**（PN532 刷卡上报）
  - Request:
    ```json
    {
      "arcade_id": 1,
      "card_hash": "64位小写SHA256十六进制",
      "card_type": "FELICA",
      "ts": 1735228800
    }
    ```
  - Response:
    ```json
    {
      "ok": true,
      "event": "ENQUEUED",
      "toast": {
        "level": "success",
        "title": "已入队 · 第 3 位",
        "subtitle": "群发 /绑定 4829 关联QQ"
      }
    }
    ```
- **`POST /api/v1/terminal/action`**
  - Request：`{"arcade_id": 1, "action": "NEXT_PLAYER"}`（强制结束当前局并叫下一位，用于上局玩家忘刷退卡时现场触控兜底）。
- **`POST /api/v1/terminal/qr`**（点击屏幕【无卡扫码】按钮时请求）
  - Request：`{"arcade_id": 1}`
  - Response：`{"ok": true, "url": "https://<domain>/h5/scan?aid=1&qr=a8f9c2e1", "expire_sec": 60}`

### 6.2 无卡扫码 H5 接口（`server/app/h5/router.py`）

- **`GET /h5/scan?aid=1&qr=<qr_code>`**：校验 `mq:qr:{qr_code}` 有效后直接返回极简移动端页面 `scan.html`。页面自动读取 Cookie/`localStorage` 中的 `web_token`（若无则标记为新游客），点击页面主按钮或自动提交至 `/api/v1/h5/action`。
- **`POST /api/v1/h5/action`**：
  - 校验 `qr_code` 有效性 + 对新游客入队执行 `mq:qr_rl:{aid}:{client_ip}`（30 秒限频，超限返回 HTTP 429“操作过于频繁，请 30 秒后再试”）。
  - 执行状态机并写回持久 `HttpOnly` Cookie (`web_token`)，返回当前排队顺位、随机游客昵称及 4 位绑定码（若尚未绑定 QQ）。
  - 若操作成功，云端同时通过 WSS 通知对应树莓派关闭二维码弹窗并弹出全屏 Toast（如 `游客#7C4B 已入队 · 第 3 位`）。

### 6.3 树莓派 WebSocket（`wss://<domain>/ws/terminal?arcade_id=1`）

- 鉴权：Header `Authorization: Bearer <DEVICE_TOKEN>`。
- 建连即推送一次 `QUEUE_SNAPSHOT`，后续每次队列变更全量广播：
  ```json
  {
    "type": "QUEUE_SNAPSHOT",
    "arcade_id": 1,
    "arcade_name": "舞萌DX #1",
    "status": "PLAYING",
    "total_cards": 4,
    "est_wait_min": 36,
    "playing": { "nickname": "阿明", "since_ts": 1735228500 },
    "calling": { "nickname": "小黑", "expire_at": 1735228920 },
    "queue_top": [
      { "pos": 1, "nickname": "游客#7C4B" },
      { "pos": 2, "nickname": "Miku" },
      { "pos": 3, "nickname": "老王" }
    ],
    "toast": null,
    "server_ts": 1735228801
  }
  ```
  当无卡扫码在云端完成入队/退队时，可在本次广播的 `toast` 字段携带提示对象，树莓派收到后自动关闭二维码并展示全屏反馈。
- 心跳：树莓派每 30 秒发送 `{"type": "PING"}`，云端更新 `pi_last_seen` 并回复 `{"type": "PONG"}`。

### 6.4 NapCat OneBot v11 反向 WebSocket（`wss://<domain>/ws/onebot`）

- 握手校验 Header：`Authorization: Bearer <ONEBOT_TOKEN>` 与 `X-Self-ID: <bot_qq>`。
- 消息格式约定：`messagePostFormat: "array"`（全链路使用 OneBot v11 消息段数组，不使用 CQ 码字符串）。
- 异步 RPC 封装：`manager.py` 为每个下行动作生成 UUID `echo` 并挂接 `asyncio.Future`（默认 5 秒超时），用于同步获取 `get_group_member_info` 返回的群名片。

## 7. QQ 群指令与防风控策略

### 7.1 群指令表

| 指令触发词 | 权限 | 行为说明 |
| :--- | :--- | :--- |
| `几卡` / `舞萌几卡` / `/queue` | 群白名单内全员 | 返回当前机台状态、游玩中/叫号中玩家、总卡数与预计等待分钟（受 10s 群级冷却限制） |
| `/绑定 <4位数字>` | 群白名单内全员 | 校验 `mq:bind:{code4}`（同时兼容实体卡新用户与无卡随机游客）；若该 QQ 已有 `players` 记录则将卡或 `web_token` 合并到名下，否则写入 `qq_id` 并调用 `get_group_member_info` 同步群名片，同时实时更新 Redis 队列中该玩家的显示昵称并广播刷新树莓派屏幕 |
| `/退卡` | 群白名单内全员 | 退出自己在队列中的 `WAITING` 坑位（不允许远程排卡） |
| `/清队` | 管理员 (`is_admin=true`) | 清空指定机台所有排队与当前局状态 |
| `/踢出 <序号>` | 管理员 | 移除队列中指定顺位玩家 |
| `/维护 开` / `/维护 关` | 管理员 | 切换机台 `MAINTENANCE` 状态 |

### 7.2 防风控机制（`notifier.py`）

- **事件分级**：仅对 `PLAYER_CALLED`（带 `{"type": "at", "data": {"qq": "..."}}` 精准 `@提醒`）、`ARCADE_IDLE`（从有人变为空闲 0 卡）、`TERMINAL_OFFLINE` 立即入队发送；普通刷卡/扫码入队与退队不主动刷群。
- **异步限速队列**：所有下行 `send_group_msg` 进入统一 `asyncio.Queue`，消费者逐条发送并强制间隔 `1.8` 秒。
- **失败熔断**：若 OneBot 回执 `retcode != 0`，记录错误日志并触发 60 秒主动播报静默，避免连续报错加重风控。

## 8. 树莓派 480×320 Pygame 终端实现规范

### 8.1 界面分区与配色

- **分辨率**：固定 `480 × 320`，深色高对比主题（机厅暗光环境护眼），限帧 `15 FPS` 或仅在状态脏标记变化时重绘。
- **顶部状态栏（`y: 0..44`）**：左侧机台名；右侧在线指示圆点（绿=在线 / 红=重连中）+ 大号总卡数徽章（如 `4卡`）。
- **左侧队列区（`x: 0..290, y: 44..320`）**：
  - 卡片 1：当前游玩中（`PLAYING`）或叫号倒计时（`CALLING`，实时显示剩余秒数）。
  - 卡片 2：接下来前 3 位排队者列表，超出 3 位底部显示 `... 另有 N 人排队`。
- **右侧触控区（`x: 290..480, y: 44..320`）**：
  - 按钮 1（大圆角）：`下一位 / 结束本局`（点击后调用 `/api/v1/terminal/action`，附带二次确认防误触）。
  - 按钮 2（大圆角）：`无卡扫码排卡`（点击后调用 `/api/v1/terminal/qr`，弹出全屏白底高对比二维码，20 秒无操作、任意触摸或收到扫码成功广播时自动关闭）。
  - 底部提示：`请贴近刷卡或点上方扫码`。
- **全屏刷卡/扫码弹层（覆盖全屏 2.5 秒）**：按 `toast.level` 显示高对比纯色背景（绿/蓝/黄/红）+ 居中特大号 `title` 与次级 `subtitle`，任意触摸可提前关闭。

### 8.2 PN532 读卡线程（`nfc_worker.py`）

- 串口路径通过 `.env` 的 `NFC_DEVICE` 配置（如 `tty:AMA1:pn532`）。
- 使用 `nfcpy` 监听 `Type2Tag` / `Type4Tag`（ISO 14443-A）与 `Type3Tag`（FeliCa），统一提取 `tag.identifier.hex().upper()` 并与 `.env` 中的 `CARD_SALT` 拼接后做 `SHA256`。
- **离卡防抖**：卡片贴近触发一次后，阻塞等待卡片离开感应区（`on-release`）并叠加 `2.5` 秒同卡冷却，防止长贴误触发退队。
- **硬件异常自愈**：捕获串口/设备异常，按 `1s -> 2s -> 5s` 指数退避重新打开读卡器；HTTP 上报设置 `timeout=3.0` 秒，超时则直接向 `AppState` 推送红底错误 Toast（`网络超时，请重试`）。

## 9. 分阶段实施路线（供 AI 编码助手按序执行）

请按以下 5 个阶段依次实现并自检，每完成一个阶段确保对应测试或检查通过后再进入下一阶段：

1. **阶段 1 — 云端核心底座**：搭好 `server/` 目录、`models.py`（含 `web_token`）、`redis_client.py`、`queue_service.py` 与 `scheduler.py`，编写并跑通 `test_queue_state_machine.py`（覆盖实体新卡入队、无卡随机游客入队与 30s 频率限制、叫号确认、过号顺延、一人多卡防重复、主动退队、维护拦截）。
2. **阶段 2 — 树莓派接口、无卡扫码 H5 与 WSS**：实现 `terminal/router.py`（含 `/qr`）、`h5/router.py` + `scan.html` 与 `ws_manager.py`，打通刷卡、无卡扫码随机游客入队、触控切人与 `QUEUE_SNAPSHOT` 实时广播。
3. **阶段 3 — OneBot v11 反向 WS 接入**：实现 `onebot/router.py`、`manager.py`、`dispatcher.py` 与 `notifier.py`，编写并跑通 `test_onebot_dispatcher.py`（覆盖 `几卡` 冷却、实体卡与无卡游客的 `/绑定` 核销及群名片同步、管理员指令鉴权与限速队列）。
4. **阶段 4 — 树莓派 480×320 Pygame 终端**：实现 `terminal/` 全部模块（含 `MOCK_NFC=1` 键盘模拟、`WINDOWED=1` 窗口调试与 `qrcode` 全屏动态码弹窗），验证与云端联调时的刷卡/扫码全屏 Toast、倒计时刷新与触控切人流程。
5. **阶段 5 — 部署交付件**：补齐 `server/Dockerfile`、`docker-compose.yml`、`.env.example` 及 `deploy/` 下的 `maimai-terminal.service`、`napcat-onebot-client.example.json`、`nginx-ws.conf` 与 `raspberry-pi-hardware.md`。