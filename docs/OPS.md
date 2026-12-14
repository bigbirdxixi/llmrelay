# LLM Relay · 运维手册（OPS）

> 运维唯一入口：**服务器配置建议 / 部署 / 数据库迁移 / 日常使用 / 故障处置**。
> 2026-12-04（R201）由顶层 `DEPLOY.md` 与 `docs/pg-cutover-runbook.md` 合并而来（两份已删，此处为唯一权威源）。
> 面向开发者：架构看 `docs/ARCHITECTURE.md`，协议/计费/管理 API 看 `docs/DEEP_DIVE.md`，PostgreSQL 开关说明看 `README §11`。

 > **脱敏约定**：本手册示例中的 DSN 口令段与 API Key 一律为占位符（`<relay 密码>` / `<PG 超管口令>` / `<你的 API Key>`）；
 > 真实值只存在于宿主机侧（WSL `/opt/pgsql/.env`、启动脚本、密码管理器），**从不进仓库与发布包**。

## 目录
1. [环境拓扑](#1-环境拓扑)
2. [服务器配置建议（容量）](#2-服务器配置建议容量)
3. [部署](#3-部署)
4. [反向代理](#4-反向代理)
5. [数据库运维（SQLite / PostgreSQL）与迁移](#5-数据库运维sqlite--postgresql与迁移)
6. [主密钥管理（master.key）](#6-主密钥管理masterkey)
7. [日常使用与例行维护](#7-日常使用与例行维护)
8. [故障处置速查（runbook）](#8-故障处置速查runbook)

---

## 1. 环境拓扑

### 1.1 本地（开发 / 验证）
| 组件 | 位置 | 说明 |
| --- | --- | --- |
| 8800 实例 | 代码 checkout（`start.bat` → sqlite，端口 8800） | 日常开发/活体验证 |
| 8811 实例 | `start-pg.bat` → PG，端口 8811 | 与 8800 **可并发**跑（不同口 + 不同存储；共享 `config/`，别同时在两边改配置） |
| PG 容器 | WSL Ubuntu `/opt/pgsql`（docker-compose，容器 `relay-pg`，postgres:18） | 宿主侧 `127.0.0.1:5432` |
| 库 | `relay_main`（应用）/ `relay_pgtest`（测试）/ `relay_e2e` / `relay_pgsuite`（R200 全量重放自动建/清） | |
| 测试门禁 | hermetic `python -m pytest -q`（全离线 sqlite，169 过 + 6 skip）；设 `RELAY_TEST_PG_DSN` = **PG 全量重放**（175/175，对真 PG18） | PG 连不上时重放模式**显式报错**（不静默降级） |

并发测试两实例：`start.bat`（8800/sqlite）与 `start-pg.bat`（8811/PG）各开一个窗口即可；
前提是 `relay-pg` 在线（`wsl -d Ubuntu -- docker start relay-pg`）。

### 1.2 生产
Linux 服务器 + Docker（`docker compose` v2），代码与数据在 `/opt/llm-relay`
（`config/`、`data/` 为 bind mount，删容器不丢数据）。数据库缺省 SQLite，v2.2.0 起可选 PostgreSQL（§5）。

---

## 2. 服务器配置建议（容量）

中转站**不跑推理**，只做 HTTP 转发 + 协议转换 + SSE 转码。资源需求与「多少 token」几乎无关，
只跟**并发连接数**和**请求条数（统计库大小）**有关。瓶颈永远在上游，不在网关。

实测基线（Docker，`python:3.12-slim`，`-m 128m` 限额，单进程）：

| 场景 | 结果 |
| --- | --- |
| 启动 | healthy，cgroup 峰值 56.7 MiB |
| 空载 | cgroup 43~45 MiB / RSS 约 60 MiB |
| 200 并发流式请求 | 200/200 成功，RSS 峰值 76.3 MiB，无 OOM |
| 10 并发 × 6 MB 请求体 | OOM 被杀（≈ 20 个满 1M 上下文同时进，人为构造的极端值） |

内存经验公式：**内存 ≈ 60 MiB + 在途请求体总字节 × 1.8**（请求体 ≈ `tokens × 3 字节`，
满 256K 上下文 ≈ 1 MB，满 1M ≈ 3 MB）。

推荐规格：

| 场景 | 账号数 | 日请求量 | 峰值并发流 | CPU | 内存 | 磁盘 | 带宽 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 个人 / 试用 | 1~3 | < 1 千 | < 5 | 1 核 | 256 MB | 2 GB | 5 Mbps |
| 小团队 | 5~20 | 1~5 万 | ~20 | 1~2 核 | 512 MB | 10 GB | 20 Mbps |
| 部门 | 50~200 | 10~50 万 | ~100 | 2 核 | 2 GB | 50 GB | 50 Mbps |
| 大组织 | 500+ | 100 万+ | 300+ | 4 核 | 4 GB | 200 GB | 100 Mbps+ |

其它资源算法：
- **磁盘** ≈ `请求条数 × 600 B`。100 万请求约 600 MB。SQLite 删数据后要 `VACUUM` 才缩文件（PG 无此问题）。
- **带宽**：出入口接近 1:1，看**峰值并发流的瞬时速率**：单条流 5~20 KB/s，
  按「峰值并发流 × 15 KB/s × 2（双向）」估。

部署注意（重要）：
1. **必须单进程**（`workers=1`）。统计库是 SQLite 单写者；上游 key 轮换位置/冷却态在进程内存里。
   要横向扩，需 PG + 配置同步（v2.2.0 的 PG 开关是第一步，多副本本身仍是未立项能力）——**不要起多副本**。
2. **反代必须关 buffering**（Nginx `proxy_buffering off` / Caddy `flush_interval -1`），否则流式攒包、首字延迟暴涨。
3. **uvicorn 访问日志建议关**（`--no-access-log`）：量大纯占磁盘，网关自有更完整的请求日志。
4. **WAL 会长**（仅 SQLite）：有长连接读者时 `relay.db-wal` 不 checkpoint，定期 `PRAGMA wal_checkpoint(TRUNCATE)` 或重启一次。
5. **超时**：上游默认 300 s，长回答流式连接一直占着；反代 `proxy_read_timeout` 要大于它。
6. **监控什么**：并发连接数、`/healthz` 延迟、库体积（`relay.db` 或 PG 库大小）、上游 429 比例。

---

## 3. 部署

### 3.1 docker-compose 服务器部署
目标机器：Linux + Docker（`docker compose` v2），不需要装 Python。

```bash
# 1) 传包（本机执行，IP/路径换你的）
scp llm-relay-*-src-*.tar.gz root@<服务器IP>:/opt/

# 2) 解包
ssh root@<服务器IP>
mkdir -p /opt/llm-relay && cd /opt
tar -xzf llm-relay-*-src-*.tar.gz && mv llm-relay-*/ /opt/llm-relay/
cd /opt/llm-relay && ls    # 应看到 app/ deploy/ Dockerfile docker-compose.yaml ...

# 3) 配置
cp config/upstreams.example.json config/upstreams.json   # 必填：把占位 key 换成真 key
cp .env.example .env                                     # 可选：端口 / 子路径前缀 / SMTP
mkdir -p data

# 4) 起服务
docker compose build
docker compose up -d
docker compose ps                # 等 STATUS 变 healthy
docker compose logs --tail=50
```

`config/` 与 `data/` 是 bind mount：**删容器不丢配置、不丢用量库**；备份只需 `tar -czf ... config data`（见 §6/§7）。
想多挂 Nginx 容器（不用宿主机 Nginx 时）：`docker compose --profile with-nginx up -d`，
证书放 `deploy/certs/`（`fullchain.pem` / `privkey.pem`）。

**可选：内置 PG sidecar（v2.2.0，存储切 PostgreSQL）**：`docker compose --profile with-postgres up -d`，
并在 `.env` 加 `RELAY_DB_BACKEND=postgres` + `RELAY_PG_DSN`（host 为服务名 `postgres`）+ `RELAY_PG_PASSWORD`（强口令）；
首启自动一次性迁移 SQLite 归档（旧 `data/relay.db` 留冷归档）；PG 数据在 `./pgdata/`——备份 tar 时与 `config`/`data` 一起带上。详见 README §11。

### 3.2 首次进入
浏览器开 `http://<服务器IP>:8800/`（配好反代后是域名）：
1. 库里没账号 → 页面自动切成**注册**；**第一个注册的账号自动成为管理员**（免邮箱确认）并自动发一把默认 API Key
2. 第二个及以后的账号进**待确认**状态：发 magic link 邮件（30 分钟有效），点了才激活；登录页可「重发确认邮件」
3. 不配 SMTP 时邮件走**日志模式**：确认链接打在容器日志（`docker compose logs -f` 搜 `[mail/log]`）——内网/无邮箱也能完成第二个账号引导

SMTP 两种配置方式，**页面优先**：
1. 控制台「设置 → 邮箱发信设置（SMTP）」：服务器/端口/账号/密码(授权码)/发件人/模式（smtp|log），可发测试邮件验证。配置存 `data/relay.db`，随卷备份。
2. 环境变量兜底：`RELAY_SMTP_HOST/PORT/USER/PASS/FROM/RELAY_MAIL_MODE`（见 `.env.example` 注释）。

### 3.3 WSL 本地部署（Windows 自用/测试）
在 WSL 里跑 docker compose，Windows 侧直接 `localhost` 访问（WSL2 自动端口转发）。
建议用**专门发行版**（已跑别的 docker 栈的发行版 `down/up` 会互相影响）：

```bash
wsl -d <发行版名> bash
cd /mnt/e/<项目目录>/llm-relay
cp config/upstreams.example.json config/upstreams.json
cp .env.example .env            # 本地 RELAY_BASE_PATH 留空
mkdir -p data
docker compose build && docker compose up -d
```

注意：`/mnt/e` 上跑没问题（磁盘 IO 很轻），更顺可挪 WSL 内 ext4 路径；`config/`、`data/` 是 bind mount，
关 WSL 数据都在；重新进发行版若 docker 没起，先 `sudo service docker start`（或 `/etc/wsl.conf` 配 init 自启）。
端口默认只绑 `127.0.0.1`（只有本机 Windows 能用）；给局域网用改 compose `ports` 为 `0.0.0.0:8800`（并留意防火墙）。

### 3.4 非 Docker（systemd 开机自启）
```ini
# /etc/systemd/system/llm-relay.service
[Unit]
Description=LLM Relay
After=network.target

[Service]
WorkingDirectory=/opt/llm-relay
Environment=RELAY_HOST=127.0.0.1 RELAY_PORT=8800
ExecStart=/opt/llm-relay/.venv/bin/python run.py
Restart=always

[Install]
WantedBy=multi-user.target
```

---

## 4. 反向代理

推荐形态：**网关只监听 `127.0.0.1`，Nginx/Caddy 终结 TLS**（compose 默认端口只绑 127.0.0.1；
防火墙只放 80/443，8800 不对外）。

**Nginx**（完整样例 [`deploy/nginx.conf.example`](deploy/nginx.conf.example)，含 certbot 命令）关键四项：

```nginx
location / {
    proxy_pass http://127.0.0.1:8800;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_buffering off;             # 流式必须关
    proxy_cache off;
    chunked_transfer_encoding on;
    proxy_read_timeout 600s;         # 要 > 上游 timeout_s(默认300s)
    proxy_set_header Host             $host;
    proxy_set_header X-Real-IP       $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

证书：`certbot --nginx -d relay.example.com`；部署 `nginx -t && systemctl reload nginx`。
`X-Forwarded-For` 会还原成请求日志「来源 IP」列，可直接验证反代生效。

**Caddy**（[`deploy/caddy.Caddyfile`](deploy/caddy.Caddyfile)，Let's Encrypt 自动续签）：
`reverse_proxy 127.0.0.1:8800` + `flush_interval -1`（流式关键）+ `read/write_timeout 600s`。

**/v1/live WebSocket（v2.2.3 R212）**：上面的 location 需为 `/v1/live` 加 ws 升级头，且
`proxy_read_timeout` ≥ 会话空闲超时（`RELAY_LIVE_IDLE_TIMEOUT_S` 缺省 600s），否则 nginx
会先于中转断空闲会话：

```nginx
location /v1/live {                 # 子路径部署写 /llmrelay/v1/live（nginx 已剥前缀）
    proxy_pass http://127.0.0.1:8800;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_read_timeout 700s;        # > 600s 空闲超时（调大 RELAY_LIVE_IDLE_TIMEOUT_S 时同步调）
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
}
```

WS 端点不走 base_path http 中间件（见 §9）：`location` 路径 = 实际到达网关的 `/v1/live`。

**子目录部署（/llmrelay）**：对外 `https://域名/llmrelay/v1` 时三选一——`.env` 里
`RELAY_BASE_PATH=/llmrelay`（设了环境变量控制台该项被锁定）/ 控制台「设置 → 访问路径」/ 改 `config/settings.json`。
保存立即生效不用重启；前端自动推前缀。

**邮件确认链接（v2.2.1 R203）**：确认链接基址 = `请求源 + base_path`（子路径前缀自动
拼接，反代场景零配置）；公网地址与请求 `Host` 不一致（公网域名 vs 内网 Host、https vs http）
时，`config/settings.json` 设 `mail.base_url` 显式覆盖（热生效）。链接 scheme 跟随
`X-Forwarded-Proto`：`RELAY_FORWARDED_ALLOW_IPS` 设成反代源 IP（docker 网络=反代容器 IP；
缺省只信 127.0.0.1）后，https 公网下链接即 https。

**其他方式**：
- Cloudflare Tunnel / 内网穿透：`cloudflared tunnel --url http://127.0.0.1:8800`，本地零改动
- 网关自跑 HTTPS（不挂反代）：`RELAY_SSL_CERTFILE/KEYFILE + RELAY_HOST=0.0.0.0 RELAY_PORT=443`

> 公网暴露务必：① `RELAY_CORS_ORIGINS=https://你的域名` 收紧跨域；② 各账号 API Key 别提交进客户端代码仓库。

---

## 5. 数据库运维（SQLite / PostgreSQL）与迁移

缺省 SQLite（`data/relay.db`，零配置零依赖）。v2.2.0 起可选 PostgreSQL：
`RELAY_DB_BACKEND=postgres` + `RELAY_PG_DSN`（开关、compose sidecar 示例、迁移口径全文见 `README §11`）。

### 5.1 手工切换 8800 → PG（本手册标准流程）

**0. 前置**
```powershell
wsl -d Ubuntu -- docker start relay-pg
wsl -d Ubuntu -- bash -c 'cd /opt/pgsql && docker compose ps'   # healthy
# 先停当前 8800 进程（端口/数据串用）
```

（relay-pg 还没搭？见 §5.4；生产 compose 部署用内置 sidecar，见 §3.1——两者完全独立）

**1. 创建用户（role，一次性）**——应用 DSN 用**专用 role `relay`**（自己库的 owner 权限：建表/序列够用，不需 superuser）；`postgres` 超管只做管理操作（口令在 `/opt/pgsql/.env`）：
```powershell
# 查 relay 是否已存在（应回 relay）：
wsl -d Ubuntu -- docker exec relay-pg psql -U postgres -At -c "SELECT rolname FROM pg_roles WHERE rolname LIKE 'rel%'"
# 不存在则创建（口令自选强密码；只存 /opt/pgsql/.env 或密码管理器，不进仓库/包）：
wsl -d Ubuntu -- docker exec relay-pg psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE ROLE relay LOGIN PASSWORD '<relay 密码>'"
# 忘了口令就重置（别硬猜）：ALTER ROLE relay PASSWORD '<relay 密码>'
```

**2. 创建数据库**——两种模式：
- **模式 A（跑在已有数据上，最快）**：直接指已迁移的 `relay_main`（非空 → 跳过迁移、直接跑）
- **模式 B（演示迁移全过程）**：新**空库** + 删 `.migrated` 标记（空库是自动迁移触发的前提）
```powershell
wsl -d Ubuntu -- docker exec relay-pg psql -U postgres -c "CREATE DATABASE relay8800 OWNER relay"    # 新库 owner=专用 role；存量 relay_main 已有授权可直接用
del <项目目录>\data\relay.db.migrated    # 关键：不删会命中「已迁移过」被跳过
# 连通自测（应回 1）：
wsl -d Ubuntu -- docker exec relay-pg psql "postgresql://relay:<relay 密码>@127.0.0.1:5432/relay_main" -At -c "SELECT 1"
```

**3. 初始化（设开关）**——应用**不读 .env 文件**（无 dotenv），必须设进启动进程环境：
```bat
set "RELAY_DB_BACKEND=postgres"
set "RELAY_PG_DSN=postgresql://relay:<relay 密码>@127.0.0.1:5432/relay_main"   :: 模式 B 换 relay8800；密码=你设的 relay 密码
:: RELAY_DB_MIGRATE 不用设（非空 PG 合并旧数据才 =force）
```

**4. 迁移（启动时自动，无需手工）**——重启 8800，`open_store` 判定并执行：
- 模式 A：`PG 非空：跳过 SQLite 归档合并…`（直接跑）
- 模式 B：`已把 SQLite 归档一次性迁入 PostgreSQL：{…}`——6 表全带
  （sessions 登录态延续、主键 identity 序列对齐、`key_mac/key_enc` 逐条 round-trip 校验，**校验不过拒启动**）
- 旧 `data/relay.db` **永不删**（冷归档），旁落 `relay.db.migrated` 标记（重启不重迁）
- DSN 错/连不上：**fail-fast 拒启动**（`请检查 RELAY_PG_DSN / 网络 / PG 服务，或把 RELAY_DB_BACKEND 改回 sqlite 重启`）

**5. 验证清单**
| # | 检查点 | 方法 |
| --- | --- | --- |
| 1 | 「数据库」行 | 控制台→设置→运行信息：`PostgreSQL 18.x · postgresql://… · SQLite 归档保留 · 迁移于 <时刻>` |
| 2 | 行数对齐 | PG `SELECT count(*) FROM users/api_keys/requests` 与切前 sqlite 一致 |
| 3 | 写路径 | 控制台新建一个 API Key → PG `SELECT id,label FROM api_keys ORDER BY id DESC LIMIT 1` 能看到 |
| 4 | 老 Key | 切前就存在的 key 打一次 `/v1/...` 仍通 |
| 5 | 重注册路径 | 同邮箱重注册应 400「已经注册过」（v2.2.0 R200 前该路径在 PG 下会 500） |
| 6 | `/healthz` | accounts/requests 计数正常 |

**6. 回滚 / 再切**
- 回 sqlite：删两个 env、重启（PG 期间新写的数据**不回灌** sqlite 归档）
- 非空 PG 合并旧数据：`RELAY_DB_MIGRATE=force` 重启（幂等，可重跑）
- 重演迁移：删 `data/relay.db.migrated` 再启动

### 5.2 PG 例行维护
```bash
# 备份（应用库）
docker exec relay-pg pg_dump -U postgres relay_main > /opt/backup/relay_main-$(date +%F).sql
# 全量（含 schema）+ 恢复
psql "postgresql://postgres:<PG 超管口令>@127.0.0.1:5432" < relay_main.sql    # 先 DROP DATABASE 再 CREATE 空库再灌（超管口令在 /opt/pgsql/.env）
# WSL 重启后恢复容器
wsl -d Ubuntu -- docker start relay-pg
```

### 5.3 SQLite 例行维护
- WAL 膨胀：`sqlite3 data/relay.db "PRAGMA wal_checkpoint(TRUNCATE);"` 或重启一次
- 缩文件：大删除后 `VACUUM`

### 5.4 WSL 本地验证 PG（relay-pg，仅本地开发/验证）
> **边界**：`relay-pg`（WSL Ubuntu 的 `/opt/pgsql`）只服务 Windows 本机 8800/8811 开发验证实例（§5.1 用它）；
> 生产用 §3.1 的 compose 内置 sidecar，两者完全独立——不要把生产指向本机 5432，也不要把本地库搬去生产。

**搭建（一次性，WSL Ubuntu 内）**
```bash
sudo mkdir -p /opt/pgsql && cd /opt/pgsql
# docker-compose.yaml：单服务 relay-pg（image postgres:18，只发布 127.0.0.1:5432，数据在 ./data/）
# .env：POSTGRES_PASSWORD=<强口令>（只存 WSL 侧，不进仓库/包）
docker compose up -d && docker compose ps    # 等 healthy
```
**日常**
- PG 管理一律 `docker exec relay-pg psql`（未装 apt psql）：`docker exec relay-pg psql -U postgres -At -c "SELECT 1"`
- 库约定：`relay_main`（本机实例数据）/ `relay_pgtest`（PG 回归套件）/ `relay_e2e`（e2e 冒烟）
- 备份：`docker exec relay-pg pg_dump -U postgres relay_main > /opt/backup/relay_main-$(date +%F).sql`（§5.2）
**恢复**
- WSL 休眠/重启后容器停：`wsl -d Ubuntu -- docker start relay-pg`
- 5432 被占（其它发行版/实例的 PG）：`ss -ltnp | grep 5432` 定位 → 停占用方，或给 relay-pg 换发布端口（改后同步更新本地启动脚本的 DSN 端口）
- 本地启动脚本（`start.bat`/`start-pg.bat`）**含真实 DSN，已 gitignore，严禁进仓库/包**；仓库与包内示例一律占位符

---

## 6. 主密钥管理（master.key）

API Key 自 v1.1.0 起 AES-GCM 加密存储；各账号上游平台 key 自 v1.1.1 起加密存
`config/tenants/u<id>/upstreams.json`（`enc_keys`，每账号由 S 派生 K_t）。解密密钥 = 主密钥 S，来源优先级：

1. 环境变量 `RELAY_KEY_SECRET`（hex/base64，推荐 64 位 hex——自建后写进 compose `.env`，不进数据目录）
2. `config/master.key`（首次启动自动生成，0600，日志会大声提醒一次）

铁律：
- **S 丢失 = 所有已加密的 API Key 与上游 key 永久不可恢复**（服务拒绝启动，fail-fast 而不是悄悄换钥匙）
- S **不进数据备份、不进发布包**；单独放密码管理器/纸质
- 全新部署（无任何加密材料）可直接启动：S 自动生成 0600；只有「已有加密材料 + 找不到 S」才拒启动
- 恢复备份后**先放好原 S 再起服务**
- 权限：`chmod 600 config/master.key`（同目录 `upstreams.json`、`relay.db`、`.env` 建议 600）
- 升级回滚：v1.1.1 起租户配置是加密的（v1.1.0 代码读不了 `enc_keys`）——回滚要一并恢复升级前的 `config/` 备份
- 换 S 重封（S 彻底丢失时）：只能把未加密的存量明文材料（上游 key 等）用新 S 重封一次（v2.1.4 生产 8800+生产两环境先例）

---

## 7. 日常使用与例行维护

```bash
# 看日志 / 重启 / 重建
docker compose logs -f --tail=100
docker compose restart
docker compose down && docker compose up -d      # 重建容器（volume 保留）

# 自检（网关只监听 127.0.0.1 时都在服务器上跑）
curl -s http://127.0.0.1:8800/healthz        # {"ok":true,...}
curl -s http://127.0.0.1:8800/v1/models -H "Authorization: Bearer <你的 API Key>"
curl -N http://127.0.0.1:8800/v1/chat/completions \
  -H "Authorization: Bearer <你的 API Key>" -H "Content-Type: application/json" \
  -d '{"model":"平台/模型","stream":true,"messages":[{"role":"user","content":"你好"}]}'

# 备份（配置 + 用量库；master.key 刻意排除——必须与数据分开保管）
tar -czf /opt/backup-$(date +%F).tar.gz -C /opt/llm-relay --exclude='config/master.key' config data
# PG 模式再补：pg_dump 应用库（§5.2）

# 升级：覆盖代码后重建
docker compose build && docker compose up -d
```

**地域访问地图（可选，双 GeoIP 库）**：中国到省/境外到国家/私有地址归「局域网」。
- IP2Region `IP2Region.xdb`（国内优先，开源免费，周更；强烈建议配）+ MaxMind `GeoLite2-City.mmdb`（境外兜底，建议月更）
- 默认读 `data/IP2Region.xdb` 与 `data/GeoLite2-City.mmdb`；单独指路用 `RELAY_IP2REGION_XDB` / `RELAY_GEOIP_DB`（compose 挂 `/app/geoip/` 时）
- 不配置时功能自动关闭（`GET /api/stats/regions` 返回 `db="missing"`，其余页面不受影响）
- 公司出口/代理/CDN 后的请求会合并到同一地区，属 IP 定位固有特性

**客户端接入**：各客户端 base_url 填网关地址（OpenAI 协议 `/v1`、Anthropic 协议见 `README §2`）；
本地 WSL 部署时 Windows 侧永远是 `http://127.0.0.1:8800`。

---

## 8. 故障处置速查（runbook）

| 症状 | 第一步 | 备注 |
| --- | --- | --- |
| 启动报错 `无法连接 PostgreSQL…` / fail-fast | `docker start relay-pg`；核对 DSN/端口；`ss -ltn \| grep 5432` 查端口冲突 | 5432 被别的 PG（如其它 docker 实例）占了，relay-pg 起不来 |
| 生产 sidecar 起不来 / 应用连不上 PG | `docker compose ps`（with-postgres 是否启用）；核对 .env 三行（backend/DSN/PASSWORD）且 DSN host=`postgres` | DSN 写 127.0.0.1 而 sidecar 只走 compose 内网；`RELAY_PG_PASSWORD` 与 DSN 口令不一致则 PG 起不来 |
| 启动报错 `缺少主密钥`/拒启动 | 放回原 `config/master.key`（或设 `RELAY_KEY_SECRET`）再起 | S 彻底丢 → 走 §6 重封流程 |
| PG 下「同邮箱重注册」500 | 升级到含 R200 的版本（v2.2.0 收口版） | R200 前 `PGConn` 游标对非 SELECT `fetchone` 抛错 |
| 流式「攒成一坨」、首字慢 | 反代 `proxy_buffering off`（Nginx）/ `flush_interval -1`（Caddy） | 见 §4 |
| `relay.db-wal` 巨大 | `PRAGMA wal_checkpoint(TRUNCATE)` 或重启 | 仅 SQLite 模式 |
| 上游 429 比例升高 | 看控制台「平台管理」key 轮换/冷却；加 key 或调 `extra` 超时 | 见 `docs/DEEP_DIVE.md` 计费与限额章 |
| 客户端报 context 超限 400 | 上游/聚合模型配 `extra.model_max_output_tokens` 钳制（v2.1.2 R183 先例） | 长上下文场景 |
| WSL 重启后 PG 不在线 | `wsl -d Ubuntu -- docker start relay-pg` | compose `restart: unless-stopped`，docker 服务起来即自启 |
| `psql` 命令找不到（apt 已卸载） | `docker exec relay-pg psql -U postgres …` | 一切 PG 管理走容器内 psql |
| 客户端 404 `/v1/...` | 核对 base_path 前缀（`RELAY_BASE_PATH`/`settings.json`）与反代 `location` | URL 类投诉先核前缀 |

## 9. Live 实时对话中继（/v1/live，v2.2.3 R212）

Google Live API（BidiGenerateContent）是有状态双向 WebSocket 长会话：语音进 → 语音/文本出。
/v1/live 只做 **鉴权 + 模型路由 + key 钉定 + 透传**（零缓冲），客户端直接讲 Google Live JSON 协议。

**接入三步**：
1. 平台：Google（AI Studio / Gemini API）平台已建好。国内服务器直连 Google 不通时，平台编辑页
   「代理」栏填出口代理（`http://127.0.0.1:10808` / `socks5h://…`，只对这一平台生效；
   8800 开发机形态 = 本机 socks5h，生产新加坡直连无代理）。
2. 模型：平台模型清单里登记 Live 模型名（= AI Studio 模型页名字），例：
   Gemini 2.5 Flash Native Audio Dialog = `gemini-2.5-flash-native-audio-preview-12-2025`
   （滚动别名 `gemini-2.5-flash-native-audio-latest`；`gemini-live-*` 是文本音轨版，能力边界不同）。
   模型行「类型」列选「Live 实时对话」（不选也能跑：探测按名字签名 native-audio / live- 自动
   回填 live 类型且不误删；chat 端点误用 live 模型会 400 指路 /v1/live）。
3. 客户端连接：`wss://host/v1/live?model=<聚合或平台模型>` + 鉴权（二选一）：
   - SDK/Node：`Authorization: Bearer <你的下游 key>` 头
   - 浏览器（WebSocket 设不了握手头）：查询参数 `&key=YOUR_KEY`

**最小示例（Node）**：
```js
const ws = new WebSocket("wss://relay.example.com/v1/live?model="
  + "gemini-2.5-flash-native-audio-preview-12-2025&key=" + "YOUR_KEY");
ws.onopen = () => ws.send(JSON.stringify({ setup: { model: "gemini-2.5-flash-native-audio-preview-12-2025" } }));
ws.onmessage = e => { /* setupComplete / serverContent …（Google Live 协议帧） */ };
```

**会话关闭码**：

| code | 含义 |
|------|------|
| 4401 | 缺 key / 无效 / 已吊销或过期 |
| 4404 | 模型未登记（或全在冷却） |
| 4406 | 模型类型不是 live / 平台不是 Google |
| 4400 | 缺 ?model / 无可用上游 key |
| 1011 | 上游 Live 连接失败（先收一帧 JSON 错误：`relay_connect_failed` / `relay_proxy`） |
| 1000 | 正常结束 / 空闲超时（reason 含「空闲超时」） |

**行为要点**：
- key 钉定：会话开局选一次上游 key（走 next_key 分级冷却），会话内不轮换；上游 401/403 记冷却，
  下次会话换 key。
- 断连 = 会话结束（音频不可重传，无 GBN/续传）；任一侧关闭 → 转告另一侧。
- 计费（v2.2.3 R213）= **按你绑定的价格规则原样计费**（同 chat 5 字段口径，会话结束一次性结算）：
  token 数取上游 `usageMetadata` 会话级累计（`promptTokenCount`→输入费、`candidatesTokenCount`→输出费、
  `cachedContentTokenCount`→缓存命中费）；会话墙钟时长→秒费（`second_fee` 元/秒）；每次会话→请求费。
  规则里填了哪几项就按哪几项算；未绑定 / 全 0 = 免费只统计。会话结束写一条 `in_format=live` 请求行
  （进用量/费用统计 + `usage_detail` 留痕：时长/收发帧/字节/token/关闭原因）并原子扣减下游 key 余额。
  **给 Live 模型计费 = 到「设置 → 价格规则」建一条规则（填 token 单价或秒费）→「编辑平台」弹窗该
  live 模型行选这条规则**。relay 日志仍打「live 会话结束 [平台] user=… model=… key#N dur=…s
  帧 in/out 字节 in/out tok in/out cache=… close=…」供核对。
- 环境变量（可省）：`RELAY_LIVE_IDLE_TIMEOUT_S`（缺省 600，会话空闲主动关；nginx 侧 read_timeout 要 ≥ 它）；
  `RELAY_LIVE_WS_HEARTBEAT`（缺省 60，上游 ws 心跳）；`RELAY_LIVE_WS_URL`（缺省 Google BidiGenerateContent，
  测试注假上游用）；`RELAY_LIVE_CONNECT_TIMEOUT_S`（缺省 45，上游开局握手限时——3 次全超时仍发
  1011 JSON 错误帧 relay_connect_failed，不留无帧静默黑洞）。
- 平台 proxy=socks5h 出口（开发机形态）：`_proxy_connector` 按 socks5h=SOCKS5+rdns（远端 DNS）
  手工构造 aiohttp_socks connector（python_socks 的 from_url 只认 socks5/socks4/http，socks5h://
  直接 from_url 会报 Invalid scheme component——已内置处理，平台照填 socks5h:// 即可）。
- 排障「连上 /v1/live 后长时间无任何帧」：连接阶段已限时（上条），3×`RELAY_LIVE_CONNECT_TIMEOUT_S`
  后会收到 1011 + `relay_connect_failed: 上游 Live 连接超时`。该错误多为**平台代理出口节点到
  Google Live 路径的静默 drop**（同代理到 Google 其他路径正常、唯独 Live wss 路径挂起）——
  换 Clash 节点 / 清平台 proxy 直连对照一次即可定位；上游 key 无效时也会在此处表现为 401/403
  快速失败（会带冷却记录，请求日志可见）。
- base_path：WS 端点不走 http 中间件——子路径部署客户端连 `ws://host/v1/live`（不带 /llmrelay 前缀）；
  生产 nginx location 剥前缀后两种形态都通（§4 ws 节）。

---

*变更：R213（2026-12-13）——§9 Live 计费从「v1 只记日志」升级为「按绑定价格规则原样计费（token + 秒费 + 请求费，同 chat 5 字段口径）」。
R212（2026-12-13）——本手册增 §9 Live 实时对话中继（/v1/live）+ §4 WebSocket 反代节。
R202（2026-12-04）——compose 内置 PG sidecar 编排（with-postgres）；本手册增 §3.1 sidecar 段、§5.4 WSL 本地验证 PG、§8 生产 PG 行。
R201（2026-12-04）——合并 `DEPLOY.md` + `docs/pg-cutover-runbook.md` 为本手册，两文件删除。*
