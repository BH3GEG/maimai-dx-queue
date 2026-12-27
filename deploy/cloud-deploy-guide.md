# 云服务器部署与联调指南（Nginx 443 + `queue.example.com`）

本文档说明如何在公网 Linux 云服务器上通过 **Nginx 443 端口 + SSL 证书** 反向代理部署 `maimaiDX` 智能排卡系统（域名：`queue.example.com`），并与本机模拟终端、手机扫码 H5 及 NAS 端 NapCatQQ 进行全链路联调测试。

---

## 1. 前置检查：DNS 与防火墙

### 1.1 确认域名解析
将 `queue.example.com` 的 `A` 记录指向云服务器公网 IP，验证解析生效：

```bash
dig +short queue.example.com
# 或
ping -c 1 queue.example.com
```

### 1.2 安全组与防火墙放行
- **必须放行**：`80/tcp`（HTTP 跳转 HTTPS + Certbot 验证）、`443/tcp`（HTTPS / WSS 对外入口）。
- **不需要放行**：`8000/tcp`（`docker-compose.yml` 已收口为 `127.0.0.1:8000:8000`，仅本机 Nginx 可访问）与 `6379/tcp`（Redis 仅限 Docker 内网）。

### 1.3 环境检查
```bash
docker --version
docker compose version
nginx -v
```

---

## 2. 准备 SSL 证书（二选一）

### 方案 A：Certbot 自动签发 Let's Encrypt 免费证书（推荐）

```bash
sudo apt update
sudo apt install -y nginx certbot
sudo mkdir -p /var/www/certbot

# 若 80 端口暂无站点占用，使用 standalone 快速签发：
sudo certbot certonly --standalone -d queue.example.com

# 签发完成后证书位于：
#   /etc/letsencrypt/live/queue.example.com/fullchain.pem
#   /etc/letsencrypt/live/queue.example.com/privkey.pem
```

> 后续配置好 Nginx 后，Certbot 会通过 `/.well-known/acme-challenge/`（`webroot: /var/www/certbot`）自动续签，可用 `sudo certbot renew --dry-run` 验证。

### 方案 B：使用已有云厂商证书 / 自备证书

将证书文件和私钥上传到服务器 `/etc/nginx/ssl/queue.example.com/`：

```bash
sudo mkdir -p /etc/nginx/ssl/queue.example.com
# 上传 fullchain.pem（或 .crt/.pem 证书链）与 privkey.pem（私钥）到该目录
sudo chmod 600 /etc/nginx/ssl/queue.example.com/privkey.pem
```

然后编辑 `/etc/nginx/conf.d/maimai-queue.conf`，将 `ssl_certificate` 与 `ssl_certificate_key` 替换为 `/etc/nginx/ssl/queue.example.com/fullchain.pem` 和 `/etc/nginx/ssl/queue.example.com/privkey.pem`（配置文件中已预留注释）。

---

## 3. 配置并启动 Nginx 反向代理

将仓库中的 [nginx-ws.conf](nginx-ws.conf) 复制到 Nginx 配置目录：

```bash
sudo cp /opt/maimai_dx_queue_spec/deploy/nginx-ws.conf /etc/nginx/conf.d/maimai-queue.conf
sudo nginx -t
sudo systemctl enable --now nginx
sudo systemctl reload nginx
```

> 若系统使用的是 Ubuntu/Debian 的 `sites-enabled` 结构且存在默认站点冲突，请检查 `/etc/nginx/sites-enabled/`，必要时移除占用 80/443 的 default 配置后重试 `nginx -t`。

### 宝塔面板 Nginx 反代注意事项

若使用宝塔面板管理站点和 SSL 证书，请留意以下两个常见报错：

1. **`"location" directive is not allowed here`**：所有 `location` 块（如 `/ws/terminal`、`/ws/onebot`、`/`）必须写在 `server { ... }` 花括号内部，切勿粘贴到配置文件顶层。
2. **`duplicate location "/"`**：宝塔反向代理功能可能已自动生成了 `location /`，在手动追加配置前需删掉多余的 `location /`，或直接在宝塔站点配置文件的 `server {}` 内合并保留一份带 WebSocket 升级头（`Upgrade`、`Connection $connection_upgrade`、`proxy_http_version 1.1`、`proxy_buffering off`、`proxy_read_timeout 3600s`）的代理规则。

---

## 4. 配置 `.env` 并启动云端 Docker 服务

```bash
cd /opt/maimai_dx_queue_spec/server
cp .env.example .env
nano .env   # 或 vim .env
```

确认并修改以下关键字段：

```ini
PUBLIC_BASE_URL=https://queue.example.com
COOKIE_SECURE=true

DATABASE_URL=sqlite+aiosqlite:///./data/maimai_queue.db
REDIS_URL=redis://redis:6379/0

# 与 NAS 端 NapCatQQ 反向 WSS token 保持完全一致
ONEBOT_TOKEN=replace-with-strong-onebot-token

# 后台管理界面（https://queue.example.com/admin）登录密码
ADMIN_PASSWORD=replace-with-strong-admin-password

# 首次启动且 arcades 表为空时自动写入的默认机台（id=1）
DEFAULT_ARCADE_NAME=舞萌DX #1
DEFAULT_ARCADE_SHORT_NAME=一机
DEFAULT_ARCADE_QQ_GROUP_ID=123456789
DEFAULT_ARCADE_BOT_SELF_ID=987654321
DEFAULT_DEVICE_TOKEN=replace-with-strong-device-token
```

> 建议用 `openssl rand -hex 24` 分别生成 `ONEBOT_TOKEN` 和 `DEFAULT_DEVICE_TOKEN`。

一键构建并启动：

```bash
cd /opt/maimai_dx_queue_spec/server
docker compose up -d --build
docker compose ps
docker compose logs -f --tail=100 server
```

验证公网 HTTPS 健康检查：

```bash
curl https://queue.example.com/health
```

期望返回：

```json
{"status":"ok","version":"2.0-dual-seat"}
```

---

## 5. 设置 QQ 群管理员（用于 `/清队`、`/踢出`、`/维护`）

将下面命令中的 `ADMIN_QQ` 替换为你的管理员 QQ 号：

```bash
cd /opt/maimai_dx_queue_spec/server
ADMIN_QQ=123456789 docker compose exec -T -e ADMIN_QQ server python -c "
import os, sqlite3
qq = int(os.environ['ADMIN_QQ'])
conn = sqlite3.connect('/app/data/maimai_queue.db')
cur = conn.cursor()
cur.execute(
    'INSERT INTO players (qq_id, nickname, is_admin) VALUES (?, ?, 1) '
    'ON CONFLICT(qq_id) DO UPDATE SET is_admin=1',
    (qq, '管理员'),
)
conn.commit()
print('admin updated:', cur.execute('SELECT id, qq_id, nickname, is_admin FROM players WHERE qq_id=?', (qq,)).fetchone())
conn.close()
"
```

也可以直接登录管理后台 `https://queue.example.com/admin`（使用 `server/.env` 中的 `ADMIN_PASSWORD`）可视化设置管理员、维护机台简称、手动绑卡与查看日志。

---

## 6. 配置 NAS 端 NapCatQQ 反向 WSS

参考 [napcat-onebot-client.example.json](napcat-onebot-client.example.json)，在 NapCat 添加反向 WebSocket 客户端：

- **启用**：`true`
- **URL**：`wss://queue.example.com/ws/onebot`
- **消息上报格式（`messagePostFormat`）**：`array`（**必须**为 `array`）
- **Token**：与云端 `.env` 中的 `ONEBOT_TOKEN` 完全一致
- **心跳间隔（`heartInterval`）**：`30000`（ms）

保存后查看云端日志，出现以下记录即说明握手成功：

```text
OneBot connected: self_id=<BOT_QQ>
```

---

## 7. 端到端联调测试清单

### 7.1 本机启动模拟终端直连 `queue.example.com`

在 Windows 开发机打开 PowerShell（替换 `<DEFAULT_DEVICE_TOKEN>`）：

```powershell
$env:MOCK_NFC="1"
$env:WINDOWED="1"
$env:ARCADE_ID="1"
$env:SERVER_HTTP_URL="https://queue.example.com"
$env:SERVER_WS_URL="wss://queue.example.com/ws/terminal"
$env:DEVICE_TOKEN="<DEFAULT_DEVICE_TOKEN>"
.venv\Scripts\python.exe terminal\main.py
```

### 7.2 逐项验收步骤

1. **WSS 在线状态**：模拟终端右上角圆点变**绿（在线）**，显示 `0卡`、`当前空闲`。
2. **双人 1P/2P 刷卡入队**：按数字键 `1`（1P 直接上机并开启 60 秒拼机窗口，`est_wait_min=0`）；窗口内按数字键 `2`（补位 2P 锁局）；再按数字键 `3`（进入等待队列第 1 位，记下 Toast 中的 4 位绑定码 `XXXX`）。
3. **无卡扫码 H5**：按键盘 `Q` / `Space`（或树莓派按键 2）弹出二维码，手机扫码打开 `https://queue.example.com/h5/scan?...` → 点击【立即排卡 / 更新状态】→ 手机显示游客昵称与 4 位绑定码，同时终端二维码自动关闭并弹出入队 Toast。
4. **QQ 群查询与多机台简称**：
   - 白名单群发 `几卡` → 返回本群全部机台状态、总卡数与预计等待时间（10s 内连发触发冷却）。
   - 多机台同群时发 `<简称>几卡` 或 `/queue <简称>` 查询单台。
   - 发 `/绑定 XXXX`（空格可选）→ 核销绑定码并同步群名片，终端上玩家昵称实时刷新。
5. **混合退席与批量叫号**：再按数字键 `1` 仅退 1P；再按 `2` 退 2P 后触发下一批最多 2 人批量呼叫，QQ 群收到单条 `@` 合并提醒。
6. **物理按键防误触**：按键盘 `N`（或树莓派按键 1），首次底栏变红提示 `再按一次确认切下批!`，4 秒内再次按下才执行 `NEXT_PLAYER`。
7. **远程退卡与管理指令 / 后台**：
   - 排队中的已绑定玩家发 `/退卡 [简称]` → 退出等待槽位。
   - 管理员发 `/维护 [简称] 开|关`、`/踢出 [简称] <序号>`、`/清队 [简称]` → 验证生效。
   - 登录 `https://queue.example.com/admin` → 验证实时 1P/2P 队列管控、手动绑卡与流水日志。

---

## 8. 常见排障速查

| 现象 | 排查方式 |
| :--- | :--- |
| `nginx -t` 报错找不到证书 | 检查 `/etc/letsencrypt/live/queue.example.com/` 或自备证书路径 `/etc/nginx/ssl/queue.example.com/` 是否存在且可读。 |
| 访问 `https://queue.example.com/health` 返回 `502 Bad Gateway` | 后端容器未就绪或未监听 `127.0.0.1:8000`；检查 `docker compose ps` 与 `docker compose logs server`。 |
| 访问 `https://queue.example.com` 超时或证书警告 | 确认云厂商安全组放行 `80/tcp`、`443/tcp`，以及证书绑定的域名确实包含 `queue.example.com` 且未过期。 |
| 终端或 NapCat WSS 连接立刻断开（关闭码 `4001`） | Token 不一致。核对终端 `DEVICE_TOKEN` 与 `.env` 的 `DEFAULT_DEVICE_TOKEN`，或 NapCat `token` 与 `ONEBOT_TOKEN`。 |
| WSS 频繁重连 / 无法升级协议 | 确认 `/etc/nginx/conf.d/maimai-queue.conf` 保留了 `proxy_http_version 1.1`、`Upgrade`、`Connection $connection_upgrade`、`proxy_buffering off` 与 `3600s` 超时，并已 `systemctl reload nginx`。 |
| 扫码后下次扫码变成新游客 | 检查 `.env` 中 `COOKIE_SECURE=true` 时是否确实通过 `https://queue.example.com` 访问，以及 Nginx 是否透传了 `X-Forwarded-Proto $scheme`。 |
| 修改 `DEFAULT_ARCADE_*` 后未生效 | 仅在 `arcades` 表为空时首次 seed。如需重置联调数据见下方命令。 |

### 清理 / 重置联调数据

**方案 A：保留机台配置（简称、Token）与管理员，只清空测试玩家 / 绑卡 / 日志 / 队列（推荐）**

```bash
cd /opt/maimai_dx_queue_spec/server
docker compose exec -T server python -c "
import sqlite3
from app.config import get_settings

db_path = get_settings().database_url.split('///', 1)[1]
conn = sqlite3.connect(db_path)
cur = conn.cursor()
cur.execute('DELETE FROM nfc_cards')
cur.execute('DELETE FROM queue_logs')
cur.execute('DELETE FROM players WHERE is_admin = 0')
cur.execute(\"UPDATE arcades SET status = 'IDLE' WHERE status != 'MAINTENANCE'\")
conn.commit()
print('arcades:', cur.execute('SELECT count(*) FROM arcades').fetchone()[0],
      'players:', cur.execute('SELECT count(*) FROM players').fetchone()[0],
      'nfc_cards:', cur.execute('SELECT count(*) FROM nfc_cards').fetchone()[0],
      'queue_logs:', cur.execute('SELECT count(*) FROM queue_logs').fetchone()[0])
conn.close()
"
docker compose exec -T redis redis-cli FLUSHDB
docker compose restart server
```

**方案 B：彻底重置（清空 SQLite 与 Redis，按 `.env` 全新初始化默认机台）**

```bash
cd /opt/maimai_dx_queue_spec/server
docker compose down -v
rm -f ./data/*.db ./data/*.db-wal ./data/*.db-shm
docker compose up -d
```
