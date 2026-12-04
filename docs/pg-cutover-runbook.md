# 手工切换 8800 → PostgreSQL 操作手册（v2.2.0）

> 适用：把 8800（本机 `E:\PYprojects\llm-relay`，v2.2.0 分支）从缺省 SQLite 切到
> WSL Ubuntu 的 PG（`/opt/pgsql` 的 `relay-pg` 容器，宿主侧 `127.0.0.1:5432`）。
> 原则：**应用账号/库手工建**，**迁移不用手工跑**——8800 启动时 `open_store` 自动做，
> 你只负责设 env + 重启 + 核对。密码一律 `<强密码>` 占位，切勿写进提交。

## 0. 前置
```powershell
wsl -d Ubuntu -- docker start relay-pg                                   # 已在线会秒回
wsl -d Ubuntu -- bash -c 'cd /opt/pgsql && docker compose ps'            # 看到 healthy
```
- 8800 代码在 `E:\PYprojects\llm-relay`，切前**先停掉当前 8800 进程**（避免端口/数据串用）。

## 1. 创建用户（role，一次性）
```powershell
wsl -d Ubuntu -- docker exec relay-pg psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE ROLE relay LOGIN PASSWORD '<强密码>'"
```
- `relay` = 应用账号：owner 自己的库，建 6 张表 + `ALTER SEQUENCE` 都够，**不需要** superuser。
- 已存在会报 `already exists`，忽略即可。也可以直接用 `postgres` 超级用户（省事、权限最大）。

## 2. 创建数据库（**必须空库**，一次性）
```powershell
wsl -d Ubuntu -- docker exec relay-pg psql -U postgres -c "CREATE DATABASE relay8800 OWNER relay"
```
- **空库是自动迁移生效的前提**：`open_store` 判定「PG 侧 users 行数=0 且本地 sqlite 有数据且无 `.migrated` 标记」才做一次性迁移；**PG 非空会跳过**（机器不猜两个数据集怎么合）。
- 连通自测（Windows 侧，应回 `1`）：
```powershell
wsl -d Ubuntu -- docker exec relay-pg psql "postgresql://relay:<强密码>@127.0.0.1:5432/relay8800" -At -c "SELECT 1"
```

## 3. 初始化（给 8800 设开关）
在启动 8800 的 shell / `start.bat`（或 `start-pg.bat`）里设：
```bat
set "RELAY_DB_BACKEND=postgres"
set "RELAY_PG_DSN=postgresql://relay:<强密码>@127.0.0.1:5432/relay8800"
:: 空库场景不用设 RELAY_DB_MIGRATE；它只在「非空 PG 想合并旧数据」时才 =force
```
- 应用**不读 .env 文件**（无 dotenv）→ 必须设在**启动进程的环境**里。

## 4. 迁移（启动时自动发生，无需手工）
重启 8800，启动瞬间 `import app.main → open_store`：
- 满足三条件 → **一次性迁移**：`users / sessions / api_keys / key_reveal_log / requests / meta`
  （sessions 一起迁 → 登录态延续；主键 identity 序列对齐；`key_mac/key_enc` 逐条 round-trip 自校验，失败直接拒启动）。
- 旧 `data\relay.db` **永不删**（冷归档），旁落 `data\relay.db.migrated` 标记（重启不重迁）。
- **再迁一次（换新空库）前必须先删标记**：`del data\relay.db.migrated`，否则命中「已迁移过」分支被跳过。

启动日志对照：
- 成功：迁移完成 info（各表行数 + 迁移时刻）
- 再次启动：`SQLite 归档 relay.db 已迁移过（.migrated 标记），跳过`
- 非空 PG 跳过：`PG 非空：跳过 SQLite 归档合并（确需合并旧数据时设 RELAY_DB_MIGRATE=force）`
- DSN 没配/连不上：**fail-fast 拒启动**——`…请检查 RELAY_PG_DSN / 网络 / PG 服务，或把 RELAY_DB_BACKEND 改回 sqlite 重启`

## 5. 验证清单
| # | 检查点 | 方法 |
|---|---|---|
| 1 | 「数据库」行 | 设置页 → 运行信息 → `PostgreSQL 18.x · postgresql://relay@127.0.0.1:5432/relay8800 · SQLite 归档保留 · 迁移于 <时刻>` |
| 2 | 行数对齐 | PG 侧 `SELECT (SELECT count(*) FROM users),... FROM` 与切前 sqlite 一致 |
| 3 | 写路径走 PG | 控制台**新建一个 API Key** → `SELECT id,label FROM api_keys ORDER BY id DESC LIMIT 1` 能看到它 |
| 4 | 老 Key 仍可用 | 拿切前就存在的 key 打一次 `/llmrelay/v1/...`（key_enc 已 round-trip 校验） |
| 5 | `/healthz` | accounts/requests 计数正常 |

## 6. 回滚 / 再切
- **回 sqlite**：删掉第 3 步的两个 env、重启 → 回 SQLite（注意：切 PG 期间新写的数据**不会**回灌 sqlite 归档）。
- **非空 PG 合并旧数据**：`set "RELAY_DB_MIGRATE=force"` 重启（幂等合并，`ON CONFLICT DO NOTHING` + 序列对齐，可重跑）。
- **重演迁移**：删 `data\relay.db.migrated` 再启动。

## 7. 常见坑
- `5432` 被你的 `ldf-postgres` 占 → `relay-pg` 起不来：先 `wsl -d Ubuntu -- ss -ltn | grep 5432`。
- WSL 休眠/重启后：`wsl -d Ubuntu -- docker start relay-pg`（`unless-stopped` 随 docker 服务自启）。
- 连不上 5432：确认 `relay-pg` healthy + Windows 侧 `wslrelay` 在转发（netstat 里 `127.0.0.1:5432` 属主是 wslrelay 属正常）。
- `psql` 已随 apt 卸载 → 一切 psql 都走 `docker exec relay-pg psql`。
- **PG 非空 = 自动迁移被跳过（设计如此）**：想验证迁移就用**新空库**；指到已迁移的库只会「跑起来、不迁移」。

## 附：现有资源（当前环境实况）
- 角色：`postgres`（超管）、`relay`（应用账号）
- 库：`relay_pgtest`（测试）、`relay_e2e`（e2e 冒烟）、`relay_main`（8800 已迁数据）、`relay_pgsuite`（R200 全量重放自动建/清）
- 手工切 8800 建议用**新空库**（如 `relay8800`）演示迁移；或直接把 `relay_main` 指给 8800（非空 → 只跑不迁）。
