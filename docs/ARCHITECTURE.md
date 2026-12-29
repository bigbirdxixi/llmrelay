# 架构说明

> 模块图、请求流、关键设计决策、容量规划。部署与运维（反代 / WSL / 证书 / 容量 / 数据库迁移）见 [OPS.md](OPS.md)。

## 业务架构一览

一张图看全链路（与 README「架构一览」同步维护，改动请两边一起改）：

```mermaid
flowchart TB
  c1[OpenAI SDK / Dify / LobeChat / Cherry Studio / IDE 插件]
  c2[Claude Code / Anthropic SDK]

  subgraph Relay[LLM Relay · 单进程]
    direction TB
    auth[鉴权 · 账号 / API Key<br/>Cookie 会话或 Bearer · 下游 key 余额限额（负 403）]
    tenant[租户配置 · 一账号一份上游配置<br/>文件 5 秒热加载]
    route[路由 · 平台/模型 前缀、model_map 别名<br/>X-Upstream-Platform 强制平台 · 生成端点 model_kind 把关]
    think[思考控制 · 按模型开关<br/>关闭字段按平台自动选]
    trans[协议翻译 · OpenAI ⇄ Anthropic<br/>SSE 逐块（真流式）]
    keys[多 key 轮换 · 401/429/5xx 换 key 重试<br/>出错 key 分级冷却 · 逐 key 权重输入 · 平台级出口代理]
    auth --> tenant --> route --> think --> trans --> keys
  end

  subgraph Up[上游平台 · 21 家预设模板]
    direction LR
    u1[DeepSeek / 智谱 / Kimi / 百炼 …]
    u2[OpenAI / Anthropic / Gemini …]
    u3[Ollama 本地 / 私有部署]
  end

  store[(SQLite relay.db<br/>每请求一行：用量 / 延迟 / 错误 / 计费分项 cost<br/>生成产物 output_info（截断文本，媒体不落库）<br/>不存对话内容)]
  web[Web 控制台<br/>概览（含地域地图）/ 上游平台 / 用量统计 / 请求日志 / 账号 / 设置]

  c1 -- OpenAI 协议 /v1/chat/completions --> auth
  c2 -- Anthropic 协议 /v1/messages --> auth
  c1 -- "生成类透传 /v1/images · /v1/images/edits · /v1/videos · /v1/audio · /v1/embeddings（绕过翻译/思考管线）" --> auth
  keys -- 转发（流式 / 非流式） --> Up
  Up -- 真实 usage + 费用计费 --> store
  store --> web
```

## 模块划分

```
app/
├── main.py       FastAPI 入口：/v1/* 网关路由 + 控制台托管 + 401 审计钩子
├── gateway.py    转发核心：路由解析 → 选 key → 翻译 → 发送（含重试/代理）→ 记账
├── translate.py  OpenAI ⇄ Anthropic 请求/响应/SSE 事件双向翻译（4 种协议组合）
├── registry.py   上游注册表：平台/模型 路由、model_map 别名、多 key 轮换与冷却、模型探测
├── tenants.py    多租户：一账号一份上游配置（config/tenants/u<id>/upstreams.json），5s 热加载
├── auth.py       账号体系：邮箱+密码（PBKDF2 哈希）、Cookie 会话、每账号多 Key、
│                 第二个账号起 magic link 确认（HMAC + 30 分钟时效 + pending 30 分钟自动清理）
├── crypto.py     API key 加解密：HMAC-SHA256 验签 + AES-GCM 存储（主密钥 S，全局 MAC 一击命中；
│                 租户 enc_keys 用 HKDF(S, uid) 派生 K_t；DB/备份泄露 ≠ key 泄露）
├── pricing.py    计费：价格规则（请求费/输入/缓存命中/输出/秒费）+ 费用计算 + 租户隔离
├── storage.py    SQLite（WAL）：requests 表记账（含 cost/cost_* 计费分项）+ 聚合查询（平台/模型/天/协议/IP 地域/下游key/账号）
│                 启动自动「加列」迁移，旧库直接升级；ts 列 ISO 8601 本地时区
├── admin.py      管理 API（/api/*）：平台 CRUD + 21 预设 + 统计端点（含 /api/stats/logs/facets 日志筛选选项）+ 账号管理 + 邮件设置
├── mailer.py     确认邮件：三级优先级「控制台设置 > RELAY_SMTP_* 环境变量 > 日志模式」
├── geoip.py      双离线 GeoIP 定位：中国段优先 IP2Region xdb，境外/未命中落 GeoLite2 mmdb
├── ip2xdb.py     IP2Region xdb 纯 Python 二进制解析（零第三方依赖，中国精确到城市+运营商）
├── reasoning.py  思考控制：按模型开关，关闭字段按平台自动选（规则抄自各 provider 实测）
└── config.py     路径解析（RELAY_CONFIG_DIR / RELAY_DATA_DIR 等环境变量）+ 超时
```

## 一次请求的完整生命周期

```
下游客户端（OpenAI 或 Anthropic 协议）
   │  POST /v1/chat/completions 或 /v1/messages（可带 stream / tools / 思考字段）
   │  生成类透传：/v1/images、/v1/images/edits（v2.2.10 R244 图生图/参考图，JSON 契约按上游，如商汤 images:[{"image_url":…}]）、/v1/videos（含 GET 状态查询）、/v1/audio/speech、/v1/audio/transcriptions、/v1/embeddings
   │  （OpenAI 深路径 /v1/images/generations 为别名；/v1/audio 扁平端点按 content-type 分流：JSON=TTS / multipart=转写）
   │  （model_kind 把关：模型类型与端点不符 400）
   │  Authorization: Bearer <你的 API Key>
   ▼
main.py ── 鉴权（auth.authenticate）
   │        Bearer → 定位账号 + 记录 dkey_id（日志「下游 Key」列）；
   │        过期/被吊销 key：401 并写一条审计记录（带归属与原因）；
   │        无 key/无效 key：401 不落账（防刷日志）；
   │        下游 key 余额已扣成负数：403 拦截（余额限额，R154）
   ▼
tenants.py ── 读该账号的上游配置（upstreams.json，mtime 5s 热加载）
   ▼
registry.py ── 路由解析
   │        model="平台/模型" → 指定平台 + 模型名（剥前缀，如 Google 的 models/ 前缀）
   │        model="裸名"     → 按配置顺序找第一个登记过它的平台（model_map 别名同样生效）
   │        X-Upstream-Platform 头 → 强制平台
   ▼
reasoning.py ── 按「平台/模型」查思考策略：off/low/high/跟随客户端
   │        off → 清掉客户端所有思考字段，再按平台写入正确的关闭字段
   │        （Ollama: think:false / 智谱: thinking.disabled / 百炼: enable_thinking:false /
   │          Gemini: thinking_budget=0 / 通用 OpenAI 兼容: reasoning_effort=none …）
   ▼
translate.py ── 协议翻译（仅当下游/上游协议不同时；参数线边界归一，
   │        如 reasoning_effort="max" 对非 OpenAI 官方上游降级 high）
   ▼
gateway.py ── 选 key（多 key 轮换 / 逐 key 权重加权，出错 key 按错误分级冷却）
   │        → 平台级出口代理（http/https/socks5/socks5h，独立 client 池）
   │        → 转发前把客户端 max_tokens 钳制到平台输出上限（extra.model_max_output_tokens，防上游 400）
   │        → httpx 流式转发（SSE 逐块，客户端断开自动收尾；思考档请求可选 GBN 窗口重传：
   │          流截断/空闲超时则整包重发、窗口内取成功一次才转发，extra.gbn / gbn_window / stream_idle_timeout）
   │        → 401/429/5xx 自动换 key 重试
   │        → 成功且配了价格规则：按「请求费+输入+缓存命中+输出+秒费」算 cost（pricing.compute_cost）
   ▼
storage.py ── 记账一条 requests 行：
             usage 优先取上游真实值（流式也主动索取，inject_stream_usage），
             拿不到才估算并 estimated=1；
             latency_ms / ttft_ms / cached_tokens / reasoning_tokens /
             上游原始错误文本 / 思考策略 / 所用 key（打码） /
             下游 key dkey_id（日志页「下游 Key」列） / 生成结果摘要 output_info（截断文本，媒体不落库） /
             计费分项 cost / cost_req / cost_input / cost_cache / cost_output / cost_second（成功+配规则才有值）
   ▼
SQLite data/relay.db  →  控制台统计类页面（「概览」KPI+地域地图面板 / 用量统计 / 请求日志）全部读它
```

## 关键设计决策（以及为什么）

| 决策 | 原因 |
| --- | --- |
| **必须单进程**（`workers=1`，compose 已锁死） | 统计库是 SQLite 单写者；key 轮换位置与冷却状态存在进程内存里。多副本各算各的。要横向扩需换 Postgres + Redis，见下方容量表 |
| **usage 精确优先** | 流式也主动向上游要 usage（OpenAI 兼容 `stream_options.include_usage`、Anthropic `stream` 事件）；拿不到才本地估算并落 `estimated=1`——统计口径透明，控制台 KPI 标注口径 |
| **下游 key 不明文落库**（crypto.py：HMAC-SHA256 验签 + AES-GCM 存储，主密钥 S） | 请求路径每 key 一次全局 MAC 一击命中（O(1)，无逐 key 加解密）；DB/备份泄露 ≠ key 泄露。S 首启生成 `config/master.key`（0600，随 config 走、不进 data 备份） |
| **配置 5s 热加载** | upstreams.json 改完不重启；但**新增配置字段**的旧代码会静默忽略（不报错也不生效）——升级代码后重启一次 |
| **零 CDN 单文件前端** | 控制台是内联 CSS/JS 的单个 index.html：内网/离线部署无外网依赖，无浏览器缓存分片问题 |
| **双 GeoIP 离线库 + 优雅降级** | 中国段 IP2Region xdb（纯 Python 解析，零依赖，精确到城市+运营商——免费 GeoLite2 对国内家宽常只到国家级）；境外落 GeoLite2 mmdb；两库任一缺失该面板显示配置提示，其余功能不受影响 |
| **SQLite 自动加列迁移** | 启动时 `PRAGMA table_info` 对比缺列自动 `ALTER TABLE ADD COLUMN`，旧库直接升级无需迁移脚本；schema 有变更的部署只需「容器启动时自动迁移，data/ 保留」 |

### 容量规划（实测基线）

中转站**不跑推理**，资源需求与 token 量几乎无关，只跟**并发连接数**和**请求条数**有关。
实测（Docker `python:3.12-slim`、128MB 限额、单进程）：

- 空载 RSS ≈ 60 MiB；**200 并发流式请求** 200/200 成功，RSS 峰值 76 MiB，无 OOM
- 经验公式：**内存 ≈ 60 MiB + 在途请求体总字节 × 1.8**（请求体 ≈ tokens × 3 字节）
- 磁盘 ≈ 请求条数 × 600 B（100 万请求 ≈ 600 MB）；删数据后要 `VACUUM` 才缩文件
- 128 MB 限额下能扛：典型 agent 请求（45 KB）750+ 并发 / 满 256K 上下文 ~35 并发 / 满 1M ~11 并发

推荐规格（个人 256 MB ~ 大组织 4 GB，详见 [OPS.md §2](OPS.md#2-服务器配置建议容量)）。

## 数据布局

```
config/
  tenants/u<account_id>/upstreams.json   一账号一份上游平台配置（明文 key，gitignore）
  settings.json                      运行时设置（base_path），可选
  master.key                         （首启生成）下游 key 加密主密钥 S，0600，随 config 走、不进 data 备份
data/
  relay.db                           SQLite：users / api_keys / sessions / requests / meta
  IP2Region.xdb                      （可选）中国地域定位，约 11 MB
  GeoLite2-City.mmdb                 （可选）境外定位，MaxMind 免费账号下载
  GeoCN.mmdb                         （可选）中国高精度定位（IPv6 + IPv4，RELAY_GEOIP_CN_DB 指向；自用、不进 release 包）
```

- `users.status`：`active` / `pending` / `disabled`；首个注册账号 = 管理员（豁免确认）
- `requests.user_id` 无外键约束：管理员彻底删除账号后历史行保留作审计
- `meta` 表存邮箱确认密钥（首用自动生成）与 SMTP 配置（页面设置优先于环境变量）
