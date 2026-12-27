# maimaiDX 智能排卡系统架构与逻辑设计

本文档基于当前仓库实际实现编写，完整梳理系统拓扑、双人（1P/2P）队列状态机、服务端架构、树莓派终端架构、数据模型、Redis 键空间、API 与 QQ 指令契约以及安全运维设计。

---

## 1. 系统定位与总体拓扑

系统采用**公网云端主服务器作为唯一数据源（SSOT）**，机厅树莓派终端与 NAS/本地 NapCatQQ 均**主动向外发起 TLS/WSS 长连接**，无需机厅或家庭宽带具备公网 IP 或端口映射。

```mermaid
flowchart LR
    subgraph Arcade["机厅现场 (无公网 IP)"]
        PN532["PN532 NFC 读卡器\n(UART5 /dev/ttyAMA5)"] --> PI["树莓派 4B 终端\n(Python + Pygame)"]
        BTN["物理按键 ×2\n(GPIO 5 / GPIO 26)"] --> PI
        PI --> TFT["3.5 寸 SPI TFT 屏\n(480×320 /dev/fb0)"]
        PI --> SPK["3.5mm / USB 音箱\n(WAV + 中文 TTS)"]
        PHONE["玩家手机\n(微信/浏览器)"]
    end

    subgraph Cloud["公网云服务器"]
        NGX["Nginx 443\n(TLS 终结 + WS 反代)"]
        API["FastAPI 主服务\n(127.0.0.1:8000)"]
        REDIS[("Redis 7\n实时队列 / 锁 / TTL")]
        SQLITE[("SQLite\n持久化主数据 / 日志")]
        ADMIN["管理员浏览器\n(/admin)"]
    end

    subgraph Home["NAS / 本地主机 (无公网 IP)"]
        NAPCAT["NapCatQQ\n(OneBot v11 客户端)"]
        QQ["QQ 群"]
    end

    PI -- "HTTPS REST + WSS\n(/ws/terminal)" --> NGX
    PHONE -- "HTTPS\n(/h5/scan)" --> NGX
    ADMIN -- "HTTPS\n(/admin)" --> NGX
    NAPCAT -- "反向 WSS\n(/ws/onebot)" --> NGX

    NGX --> API
    API <--> REDIS
    API <--> SQLITE
    NAPCAT <--> QQ
```

### 核心设计原则
- **单一数据源（SSOT）**：所有队列状态变更、叫号、超时跳过与统计均由云端 `QueueService` 在 Redis 分布式锁内完成；终端与 QQ 群仅作为展示与指令入口。
- **断线可恢复**：树莓派终端断网重连后，服务端立即推送最新 `QUEUE_SNAPSHOT` 全量快照，界面无脏状态残留。
- **零侵入适配**：通过 Nginx 统一在 `443` 端口终结 TLS，容器仅监听 `127.0.0.1:8000`，Redis 不对外暴露端口。

---

## 2. 核心业务状态机与双人（1P/2P）排卡逻辑

一台舞萌 DX 机台同时拥有 **1P / 2P 两个席位**（`max_players_per_round = 2`），既支持单人上机，也支持两人同时游玩。

### 2.1 机台状态流转

```mermaid
stateDiagram-v2
    [*] --> OFFLINE
    OFFLINE --> IDLE: 终端 WSS 上线 / 心跳恢复
    IDLE --> PLAYING: 刷卡或扫码直接上机 (1P，开启 60s 拼机窗口)
    PLAYING --> PLAYING: 窗口期内第 2 人加入 (2P 锁局) 或混合退席
    PLAYING --> CALLING: 本局全部在玩席位结束，且队列非空 (批量叫最多 2 人)
    PLAYING --> IDLE: 本局全部在玩席位结束，且队列为空
    CALLING --> PLAYING: 叫号玩家刷卡确认 (1P/2P)
    CALLING --> CALLING: 超时跳过部分/全部席位并顺延叫下一批
    CALLING --> IDLE: 叫号超时/跳过且队列为空
    IDLE --> MAINTENANCE: 管理员开启维护
    PLAYING --> MAINTENANCE: 管理员开启维护
    CALLING --> MAINTENANCE: 管理员开启维护
    MAINTENANCE --> IDLE: 管理员关闭维护 (若无活跃席位)
    IDLE --> OFFLINE: 心跳超时 (>120s)
    PLAYING --> OFFLINE: 心跳超时 (>120s)
    CALLING --> OFFLINE: 心跳超时 (>120s)
```

### 2.2 关键业务规则

| 规则 | 实现说明 |
| :--- | :--- |
| **双席位与 60s 拼机窗口** | 空机单人刷卡（或单人叫号确认时等待队列为空）进入 `PLAYING`（1P），并开启 `join_window_sec = 60` 秒拼机窗口；窗口期内第 2 人可直接补位进入 2P。窗口到期或 2P 入座后本局锁定，新来者进入 `WAITING`。 |
| **一人多卡去重** | 同一 `player_id` 无论绑定多张实体卡还是使用 H5 `web_token`，在同一台机台同时只能占用 1 个活跃席位（在玩 / 叫号 / 等待），防止重复占位。 |
| **混合退席（单人退出）** | 在玩玩家再次刷自己的卡仅退出自己的席位；若另一位玩家仍在玩则继续本局；只有当前局所有活跃席位都结束时，才一次性呼叫下一批最多 2 位等待玩家。 |
| **批量叫号** | 同一批被呼叫的 1–2 位玩家在**单条 `PLAYER_CALLED` 事件**中合并发出，QQ 群仅发送一条包含全部绑定玩家 `@` 提示的消息，终端语音播报合并为「请 xxx、xxx 上机」。 |
| **强制下一批 (`NEXT_PLAYER`)** | 结束全部在玩席位并跳过当前未确认的叫号席位，立即呼叫下一批最多 2 人。树莓派终端对物理按键 1 做 **4 秒内连按两次** 防误触保护。 |
| **等待时间估算** | `total_cards` 统计总人头数（在玩 + 叫号 + 等待）；`est_wait_min` 在空机或处于 1P 开放拼机窗口时为 `0`，否则按双人局折算：`(active_round + len(waiting) // 2) * avg_round_minutes`。 |
| **后台调度器 (`QueueScheduler`)** | 每 `scheduler_interval_sec = 5` 秒轮询全部机台：叫号超过 `call_timeout_sec`（默认 120s）自动跳过并顺延呼叫下一批；终端心跳超过 `offline_timeout_sec`（默认 120s）标记为 `OFFLINE` 并触发 `TERMINAL_OFFLINE` 告警。 |
| **H5 游客无缝合并** | 手机扫动态二维码入队生成游客 `Player`（分配 `HttpOnly` Cookie 中的 `web_token` 与 4 位绑定码）；后续玩家在 QQ 群发送 `/绑定 XXXX` 时，自动合并至对应 QQ 账号并同步群名片，终端看板昵称实时刷新。 |

---

## 3. 服务端架构（`server/app/`）

```text
server/app/
├── main.py                # FastAPI 应用装配、生命周期、订阅总线、/health
├── config.py              # Pydantic Settings 环境变量配置
├── db/
│   ├── models.py          # SQLAlchemy ORM: Arcade, Player, NfcCard, QueueLog
│   └── session.py         # 异步引擎、建表、short_name 幂等迁移、默认机台 seed
├── core/
│   ├── redis_client.py    # Redis 连接与分布式锁 (SET NX PX 3000 + Lua 原子释放)
│   ├── events.py          # 进程内 EventBus (QUEUE_UPDATED / PLAYER_CALLED / ARCADE_IDLE / TERMINAL_OFFLINE)
│   ├── queue_service.py   # 双人队列核心状态机、锁控制、快照生成、流水写入
│   └── scheduler.py       # 5s 定时任务：叫号超时跳过与终端离线检测
├── terminal/
│   ├── schemas.py         # 终端请求/响应与 QueueSnapshot 模型
│   ├── ws_manager.py      # 终端 WSS 连接池与快照广播
│   └── router.py          # REST (swipe/action/qr) + /ws/terminal
├── h5/
│   ├── router.py          # /h5/scan 页面与 /api/v1/h5/action
│   └── templates/scan.html
├── onebot/
│   ├── manager.py         # OneBot v11 反向 WSS 连接池、echo RPC 超时管理
│   ├── notifier.py        # 群播报限流队列 (1.8s 间隔 / 180s 空闲冷却 / 60s 熔断)
│   ├── dispatcher.py      # 多机台 short_name 路由、指令解析、冷却与权限校验
│   └── router.py          # /ws/onebot (asyncio.create_task 非阻塞分发)
└── admin/
    ├── schemas.py         # 后台接口请求模型
    ├── router.py          # HMAC-SHA256 会话认证、机台/队列/玩家/卡片/日志 API
    └── templates/admin.html
```

### 关键并发与稳定性设计
- **Redis 分布式锁**：`QueueService` 对每台机台的变更都获取 `mq:lock:arcade:{arcade_id}`（`SET NX PX 3000`），释放时使用 Lua 脚本核对随机 token，避免锁误删。
- **OneBot RPC 零死锁**：`onebot/router.py` 收到入站事件后使用 `asyncio.create_task` 异步交给 `OneBotDispatcher`，确保主循环 `websocket.receive_json()` 随时能接收 `get_group_member_info` / `send_group_msg` 的 `echo` 回包。
- **QQ 群风控保护**：`OneBotNotifier` 串行消费通知队列，每条发送间隔至少 `1.8s`；空闲广播冷却 `180s`；连续发送异常时触发 `60s` 熔断避免刷屏封号。
- **多机台同群支持**：通过 `arcades.short_name`（支持中英文逗号或 `/` 分隔多个简称）实现单群多机台精准路由。

---

## 4. 树莓派终端架构（`terminal/`）

```text
terminal/
├── main.py          # Pygame 15 FPS 主循环、统一事件分发 dispatch_ui_action()
├── config.py        # TerminalConfig (.env 读取)
├── state.py         # 线程安全 AppState 与 StateView.estimated_server_ts() 时钟偏差免疫
├── ui_renderer.py   # 480×320 无触摸双按键街机看板、动态二维码弹窗、四色全屏 Toast
├── fb_backend.py    # FramebufferOutput (/dev/fb0 直写 + FB_ROTATE=auto) 与可选 EvdevTouchReader
├── gpio_buttons.py  # 纯标准库 Linux GPIO v2 cdev ioctl 物理按键监听
├── nfc_worker.py    # PN532 UART5 HSU 唤醒 + clf.sense 轮询 + 模拟刷卡 (MOCK_NFC=1)
├── ws_client.py     # WSS 长连接、30s PING 心跳、指数退避重连
└── audio_player.py  # 5 种自动合成 WAV 提示音 + 异步中文 TTS (edge-tts / espeak-ng / sapi)
```

### 线程模型
- **主线程（Pygame UI）**：按 `FPS`（默认 15）响应队列脏标记与倒计时刷新；维护 1P/2P 并排座位卡、2×2 等待队列、底部双按键状态栏、二维码弹窗与四色 Toast；通过 `StateView.estimated_server_ts()` 以 `server_ts + monotonic_elapsed` 计算倒计时，彻底免疫树莓派/服务器系统时钟偏差。
- **`WSClient` 线程**：主动连接 `wss://.../ws/terminal?arcade_id=...`，携带 Bearer Token；每 30s 发 `PING` 保活；断开后指数退避重连并自动刷新快照。
- **`NFCWorker` 线程**：
  - 打开串口前自动发送 HSU 长前导唤醒 + `SAMConfiguration(Normal)` 帧，降低休眠超时概率。
  - 使用底层 `clf.sense(RemoteTarget("106A"), RemoteTarget("212F"), RemoteTarget("424F"))` 读取 UID/IDm，通吃 FeliCa / Amusement IC、MIFARE Classic / 老款 Aime、Type2/NTAG、Type4/HCE 与 106B 卡片。
  - 连续 2 轮轮询未检测到卡片即解除驻留防抖，并叠加 `card_cooldown_sec`（默认 2.5s）冷却上报。
- **`GPIOButtonReader` 线程**：基于 Linux `/dev/gpiochip*` v2 ioctl（无外部依赖、免 `RPi.GPIO`），启用内部上拉 + 下降沿检测 + 15ms 电平复检防毛刺 + 220ms 软件消抖。默认 **Pin 29 (`GPIO 5`) + Pin 30 (`GND`)** 为下一批键，**Pin 37 (`GPIO 26`) + Pin 39 (`GND`)** 为扫码键。
- **`AudioPlayer` 线程**：启动时如缺少 `terminal/sounds/*.wav` 则自动合成 `success/info/warn/error/call` 五段提示音；异步消费 TTS 队列，支持叫号批次去重，在线优先 `edge-tts`，离线回退 `espeak-ng`（Linux）或 `sapi`（Windows）。
- **显示自适应回退**：优先尝试 SDL/kmsdrm；在无 GPU/EGL 的 SPI TFT 屏上自动回退 `FramebufferOutput`，通过 `FBIOGET_VSCREENINFO` / `FBIOGET_FSCREENINFO` 探测真实分辨率/像素格式/stride，使用行主序 `get_buffer().raw` 写入 `/dev/fb0`，并在 `FB_ROTATE=auto` 时自动旋转 90° 适配竖屏 `320×480` 物理 framebuffer。

---

## 5. 数据模型、Redis 键空间与接口契约

### 5.1 SQLite 持久化表（`server/app/db/models.py`）

| 表名 | 关键字段 | 用途 |
| :--- | :--- | :--- |
| `arcades` | `id`, `name`, `short_name`, `qq_group_id`, `bot_self_id`, `device_token_hash`, `avg_round_minutes`, `call_timeout_sec`, `status` | 机台配置、多机台简称、设备鉴权哈希、默认参数 |
| `players` | `id`, `qq_id` (unique), `web_token` (unique), `nickname`, `is_admin` | 玩家身份、H5 游客凭证、群管理员标识 |
| `nfc_cards` | `card_hash` (PK), `card_type`, `player_id` (FK), `label` | 加盐 SHA256 卡号与玩家多卡绑定关系 |
| `queue_logs` | `id`, `arcade_id`, `player_id`, `card_hash`, `action`, `wait_seconds`, `created_at` | 排卡、上机、退席、跳过等流水记录 |

### 5.2 Redis 键空间

| Key 模板 | 说明 |
| :--- | :--- |
| `mq:arcade:{arcade_id}:state` | 机台实时状态 Hash（状态、活跃席位列表、拼机窗口截止时间、心跳时间） |
| `mq:arcade:{arcade_id}:queue` | 等待队列（FIFO 有序槽位列表） |
| `mq:slot:{slot_id}` | 单个排队槽位详情（玩家、卡片类型、状态、时间戳、过期时间） |
| `mq:arcade:{arcade_id}:player_slot` | 玩家到活跃槽位 ID 的去重映射 |
| `mq:bind:{code4}` | 4 位 QQ 绑定码缓存（默认 TTL 300s） |
| `mq:qr:{qr_code}` | 动态二维码凭证（默认 TTL 60s） |
| `mq:qr_rl:{arcade_id}:{client_ip}` | H5 游客扫码入队 IP 限流（默认 30s） |
| `mq:lock:arcade:{arcade_id}` | 机台分布式互斥锁（TTL 3000ms） |
| `mq:bot:cd:{group_id}:queue:{scope}` | QQ 群查询指令冷却（默认 10s，按机台范围隔离） |
| `mq:bot:cd:{group_id}:help` | QQ 群帮助指令冷却 |
| `mq:bot:broadcast_cd:{arcade_id}` | 机台空闲广播冷却（默认 180s） |

### 5.3 HTTP / WebSocket 接口清单

| 分类 | 方法 / 协议 | 路径 | 说明 |
| :--- | :--- | :--- | :--- |
| 健康检查 | `GET` | `/health` | 返回 `{"status": "ok", "version": "2.0-dual-seat"}` |
| 终端 | `POST` | `/api/v1/terminal/swipe` | 实体卡刷卡上报（Bearer Token） |
| 终端 | `POST` | `/api/v1/terminal/action` | 终端动作（如 `NEXT_PLAYER`，Bearer Token） |
| 终端 | `POST` | `/api/v1/terminal/qr` | 生成 60s 动态扫码 URL（Bearer Token） |
| 终端 | `WS` | `/ws/terminal` | 全双工快照推送与心跳保活 |
| H5 扫码 | `GET` | `/h5/scan` | 手机无卡扫码排卡页 |
| H5 扫码 | `POST` | `/api/v1/h5/action` | 提交排卡/刷新/退队动作，写 `web_token` Cookie |
| OneBot | `WS` | `/ws/onebot` | NapCatQQ OneBot v11 反向 WebSocket（array 格式） |
| 管理后台 | `GET` | `/admin` | 单页 Web 管理界面 |
| 管理后台 | `POST/GET` | `/api/v1/admin/{login,logout,me}` | HMAC-SHA256 `HttpOnly` 会话认证 |
| 管理后台 | `GET/POST/PUT` | `/api/v1/admin/arcades[/{id}]` | 机台列表、新增、修改名称/简称/群号/重置 Token |
| 管理后台 | `POST` | `/api/v1/admin/arcades/{id}/{next,clear,maintenance,kick/{pos}}` | 实时队列管控 |
| 管理后台 | `GET/POST/PUT` | `/api/v1/admin/players[/{id}]` | 玩家列表、创建、改昵称/管理员权限 |
| 管理后台 | `GET/POST/PUT/DELETE` | `/api/v1/admin/cards[/bind|/{card_hash}]` | 手动绑卡（支持 `card_hash` 或原始 `UID + CARD_SALT`）、改标签、解绑 |
| 管理后台 | `GET` | `/api/v1/admin/logs` | 排卡流水日志查询 |

### 5.4 QQ 群指令清单

| 指令 | 权限 | 说明 |
| :--- | :--- | :--- |
| `几卡` / `舞萌几卡` / `/queue` | 全体群成员 | 查询本群所有机台当前状态、总卡数与预计等待时间（10s 冷却） |
| `<简称>几卡` / `/queue <简称>` | 全体群成员 | 查询指定简称机台（按机台独立 10s 冷却） |
| `/绑定 XXXX`（空格可选） | 全体群成员 | 核销 4 位绑定码，关联实体卡/游客记录并同步群名片 |
| `/退卡 [简称]` | 全体群成员 | 退出自己排队中的槽位（同群多机台时可自动定位或指定简称） |
| `/帮助` / `/help` | 全体群成员 | 查看指令说明 |
| `/清队 [简称]` | 管理员 | 清空指定机台队列并回到空闲 |
| `/踢出 [简称] <序号>` | 管理员 | 踢出等待队列指定序号玩家 |
| `/维护 [简称] 开\|关` | 管理员 | 开启或关闭机台维护模式 |

---

## 6. 安全、隐私与运维可靠性

- **卡片隐私保护**：终端侧本地计算 `SHA256(UID.upper() + CARD_SALT)` 后上报，服务端与数据库不存储卡片原始明文 UID。
- **鉴权隔离**：机台设备 Token 以 SHA256 哈希存入 `arcades.device_token_hash`；OneBot 使用独立 `ONEBOT_TOKEN`；管理后台使用 `ADMIN_PASSWORD` + HMAC-SHA256 签名的 `HttpOnly` Cookie（HTTPS 下开启 `COOKIE_SECURE=true`）。
- **防刷与防误操作**：动态二维码 60s 失效 + IP 30s 限流；QQ 群查询 10s 冷却 + 播报 1.8s 限流与 60s 熔断；终端按键 1 连按 4s 确认防误触。
- **断电保护**：树莓派联调完成后启用 Overlay File System（只读根文件系统），允许机厅直接断电不损坏 TF 卡。
