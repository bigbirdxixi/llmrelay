# LLM Relay · 深入参考

> README 的补充材料：思考控制详解、管理 API 完整清单、用量字段全表、实现要点 / 踩坑记录。
> 日常使用看 [README.md](../README.md) 就够，这份文档写给想改代码或排障的人。

## 思考控制详解

### 控制台交互

控制台「编辑平台」→「模型级思考设置」里，每个模型一行两个下拉：

```
deepseek-reasoner   [关闭思考 ▼]  [自动（按平台，同 Hermes）▼]
deepseek-chat       [跟随客户端 ▼]
```

第二个下拉是**具体传给上游的什么字段**（只在选「关闭思考」时出现）。
控制台对应两个控件：**思考 / 推理策略** + **上游关闭字段**，第二项下面会实时显示
「将写入上游请求：{...}」，所见即所得。

### 也可以用 JSON 配

```json
"extra": {
  "model_reasoning": {
    "deepseek-reasoner": {"policy": "off", "field": "enable_thinking"},
    "beam": "off"
  }
}
```

- `"off"` 这种字符串写法＝字段走自动；key 用**上游真实模型名**，支持 `"*"` 兜底
- 也可以手动指定字段（下拉里那几项），或者用 `extra.thinking_off_payload` 直接写一个 dict 盖掉
- 只关某个模型：`"model_reasoning": {"glm-4.6": "off", "*": "auto"}`
- 平台级 `extra.reasoning` 已废弃并忽略（老配置里写着也不生效），只认 `model_reasoning`

### 「关闭」到底改了什么

策略为 `off` 时，网关对**发给上游的请求体**做两步，让上游收到的请求本身就是关闭状态：

1. 清掉客户端传来的所有思考字段（`reasoning_effort` / `reasoning` / `thinking` / `enable_thinking` /
   `chat_template_kwargs.enable_thinking` / `thinking_budget` …）——客户端硬要思考也不行；
2. 按 `thinking_off` 模式**显式写入关闭字段**。

| `thinking_off` | 实际写进上游请求 | 适合 |
| --- | --- | --- |
| `auto`（默认） | 按平台名/域名自动挑下面某一个 | 懒人模式 |
| `reasoning_effort` | `{"reasoning_effort": "none"}` | OpenAI 新模型、agnes、ollama（实测安全） |
| `enable_thinking` | `{"enable_thinking": false}` | Qwen3 / DashScope / 硅基流动 |
| `thinking_type` | `{"thinking": {"type": "disabled"}}` | 智谱 GLM、Anthropic |
| `chat_template` | `{"chat_template_kwargs": {"enable_thinking": false}}` | vLLM / SGLang 自建 |
| `none` | 什么都不写（只做第 1 步） | 平台确实没有关闭开关时 |

`auto` 的判断依据是 `平台 id + 显示名 + base_url`：

- 命中 `zhipu/glm/bigmodel/z.ai` → `thinking_type`
- 命中 `qwen/dashscope/bailian/siliconflow` → `enable_thinking`
- `type=anthropic` → `thinking_type`
- Ollama（ollama.com、:11434、名字带 ollama）→ `reasoning_effort` + `think:false`
- OpenRouter / Nous Portal → `reasoning:{"enabled":false,"effort":"none"}`
- MiniMax → `thinking:{"type":"disabled"}`
- 其余 → `reasoning_effort`

### 实测数据（agnes-3.0-flash，同一句话各跑 3 次）

| 配置 | completion / reasoning tokens |
| --- | --- |
| auto（什么都不传） | 2/0 · 2/0 · 2/0 |
| off + `reasoning_effort:"none"` | 2/0 · 2/0 · 2/0 |
| off + `enable_thinking:false` | **25/22 · 45/42 · 46/43** |

`enable_thinking:false` 在 agnes 上不但没关掉，反而把思考打开了（3/3 复现）。
所以「关闭字段」不能一刀切，必须按平台选 —— 这就是 `thinking_off` 存在的原因。
ollama（`ollama.com/v1`）实测接受 `reasoning_effort:"none"`，正常返回 `Hi there!`。

### 各平台关闭能力一览

| 平台 | 能关吗 | 怎么做 |
| --- | --- | --- |
| 阿里百炼 / Qwen3 混合模型 | ✅ | `enable_thinking: false`（开思考时必须 `stream=true`） |
| 硅基流动 | ✅ | `enable_thinking: false` |
| 智谱 GLM-4.6 / 4.5 | ✅ | `thinking: {"type":"disabled"}`；GLM-5.3 系列强制思考，传了会报错 |
| OpenAI 推理模型 | ✅ | `reasoning_effort: "none"`（或 `"minimal"`） |
| Anthropic | ✅ | `thinking: {"type":"disabled"}`；旧模型不支持 thinking 时把模式改成 `none` |
| agnes | ✅ | `reasoning_effort: "none"` |
| DeepSeek | ❌ | `deepseek-reasoner` 永远思考，换 `deepseek-chat` |
| Kimi / MiniMax | ❌ | 思考是独立模型名，换模型 |

### 注意

- 「关闭思考」是**在发给上游的请求字段上**关闭，不是把思考内容藏起来——上游不思考了，自然也没有思考内容。
- 一个模型关不掉（比如 DeepSeek 的 `deepseek-reasoner`）时，正确的做法是换模型，而不是靠隐藏。

## 用量统计字段全表

`data/relay.db` 的 `requests` 表，每条请求一行：

| 字段 | 说明 |
| --- | --- |
| `ts` / `request_id` | 时间、请求 ID（响应头 `x-request-id` 同一个） |
| `platform` / `model` | **上游平台** / **上游真实模型名** |
| `model_alias` | 下游请求里写的原始 model |
| `in_format` | 下游协议：`openai` / `anthropic` |
| `stream` / `status` / `http_status` / `error` | 流式标记、成功/失败、上游状态码、错误摘要 |
| `prompt_tokens` / `completion_tokens` / `total_tokens` | 用量（优先取上游真实 usage） |
| `cached_tokens` / `cache_write_tokens` | 命中缓存 / 写入缓存的 token（Anthropic、OpenAI 缓存） |
| `reasoning_tokens` | 思维链 token |
| `estimated` | 1 = 上游没给 usage，本值是估算 |
| `latency_ms` / `ttft_ms` | 总耗时 / 首字延迟 |
| `client_ip` | 来源 IP（挂反代时是 `X-Forwarded-For` 还原出来的真实 IP） |
| `reasoning_policy` | 这次请求实际生效的思考策略：`off` / `auto` / `low` / `medium` / `high` |
| `key_hint` | 这次用的是平台里的哪个 API Key（打码后，如 `sk-3x3…mnD1`） |
| `key_index` | 对应的 key 序号（0 起，按平台配置里的顺序） |
| `user_id` | 属于哪个账号（多租户） |
| `dkey_id` | 发起请求的下游客户端 key（历史未记录为 NULL） |
| `output_info` | 生成类请求产物：图像 / 音频为 base64 截断、视频为结果 URL（文本列仅审计，媒体不落库） |
| `cost` / `cost_req` / `cost_input` / `cost_cache` / `cost_output` / `cost_second` | 计费分项（元）：本次总费用 + 分项（请求费 / 输入非缓存 / 缓存命中 / 输出 / 秒费）；成功且配了价格规则才有值，恒等：5 分项合计 = `cost`；未配规则的调用免费、`cost=0` |
| `usage_detail` | 计量留痕 JSON `{"seconds": N, "src": "request"\|"response"}`：秒费来源（请求体声明 seconds 或响应侧实测） |

## 计费与限额（v2.1.0+）

- **价格规则**（`pricing.py`）：「设置 → 价格规则」维护若干条（请求费 / 输入每千 / 缓存命中每千 / 输出每千 / 秒费，单位元；`/api/pricing-rules`，旧按模型 `/api/pricing` 保留迁移）。模型行在「编辑平台」弹窗「价格规则」下拉选定后写进 `extra.model_pricing_rule`（`{上游模型: 规则名}`，可加 `"*"` 通配 / 别名继承）。
- **计费公式**：`cost = 请求费 + 输入(非缓存)/1k×入 + 缓存命中/1k×缓 + 输出/1k×出 + 秒数×秒费`（`pricing.compute_cost`，5 分项分项落 `cost_*` 列；成功才计，失败 0）。非文本（视频 / TTS 等）按秒计费，秒数取 `usage_detail` 来源。
- **下游 key 余额限额**（`api_keys.balance`，R154）：`NULL` = 不限额只统计、`>0` = 余额模式；成功调用原子扣费，扣成负数即拦截后续请求 403（`main._balance_gate`）。
- **费用图表**（`/api/stats/cost`，R155）：每日费用曲线 + 分项构成堆叠，租户隔离，展示在用量统计页费用 KPI。
- **转发侧防护**：`extra.model_max_output_tokens`（`{模型: 正整数}` / `"*"` 通配 / 别名继承）转发前把客户端 `max_tokens` 钳制到平台输出上限，防上游 400（11-28 agnes 事故根治）；`extra.gbn` / `gbn_window`(1–5，缺省 3) / `stream_idle_timeout`(缺省 90s) 对思考档流做 GBN 窗口重传（整包缓冲、成功才转发）。
- **单请求思考覆盖**：请求体 `relay_reasoning`（`none`/`minimal`/`low`/`medium`/`high`/`max`/`off`）该请求按指定档生效、覆盖模型级默认，发上游前剥掉该键。

## 管理员的账号维度

顶部「数据视角」选 **全部账号（汇总）** 或某个具体账号后，三个页面都会跟着变：

| 位置 | 表现 |
| --- | --- |
| 概览 | 多出「各账号用量」面板（请求 / 输入 / 输出 / 合计），点一行直接切到该账号 |
| 用量统计 | 下拉多一个 **按账号**，表格与曲线都按邮箱聚合 |
| 请求日志 | 多一列 **账号** |

普通账号看不到这些选项；即使手动调 `group_by=account`，也只会返回他自己一行。

## 管理 API 完整清单（前缀 `/api`）

控制台鉴权优先会话 Cookie，其次 Bearer（账号 API Key）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/overview` | 汇总 + 路径信息；v2.2.9 R236 起附 `health`（上游 key 冷却分级 `up_keys`/`up_cooling`/`up_invalid`/`up_limited` + 下游 key 余额告警 `down_keys`/`down_low`/`down_exhausted`（扣成负数 = 已耗尽）） |
| GET | `/api/providers` | 平台列表（key 打码）+ 预设模板 |
| POST | `/api/providers` | 新增/更新平台（提交掩码 key 会沿用它） |
| DELETE | `/api/providers/{platform}` | 删除平台 |
| POST | `/api/providers/{platform}/refresh-models` | 从上游拉模型列表并写回 |
| POST | `/api/providers/{platform}/test` | 真发一条 `ping` 验证 key / base_url |
| GET | `/api/models` | 全部 `平台/模型` |
| GET | `/api/stats/summary?days=30&group_by=platform` | 聚合统计；`group_by` 可选 `platform` / `model` / `model_only` / **`key`** / **`dkey`**（按下游 key 名称） / `day` / `format` / **`account`**（管理员）；R195 起支持 `from`/`to` 日级日历区间（`YYYY-MM-DD` 两端含，优先于 `days`，与日志 `records` 边界体例同）；v2.2.9 R233/R234 起每行带 `cost`（计费合计）与 `aborted`（客户端中断数），`errors` 不含 aborted |
| GET | `/api/stats/period?days=30` | 区间 KPI（请求 / tokens / 平均与 P95 耗时 / TTFT / 缓存命中 / 成功率 / 流式占比 / 费用分项）；`today=1` = 日历日口径（今日 00:00 起），`from`/`to` 自定义日历区间；成功率 = ok/(ok+error)（`aborted` 单列不计失败，R234）；`compare=1` 附 `prev` = 上一等长窗口（today → 昨日同时段 / 滚动 → 前 N 天 / 日历 → 前一同长区间，R235） |
| GET | `/api/stats/series?days=30&group_by=platform` | 每日 token 曲线；`group_by` 可选 `platform` / `model` / `key` / **`dkey`** / `total`，返回 `{days, keys, rows}`，前端靠它做「点选/多选 → 曲线联动」；R195 起支持 `from`/`to`（桶序锚点改锚 `from` 日） |
| GET | `/api/stats/records?limit=200&offset=0` | 原始请求日志；每行含 `dkey_label`（发起请求的下游客户端 key 名称，无名称为 `(无名称)`、key 已删为 `(key 已删除)`、历史未记录为 `(未记录)`）；支持 `platform` / `model` / `stream` / `type` / `users` / `dkey` / `key` / `ip` CSV 多值收窄；`from`/`to` 支持纯日期（`YYYY-MM-DD`）或到秒的日期时间（`YYYY-MM-DDTHH:MM:SS`），`range=15m\|30m\|1h\|6h\|today` 为锚定服务端当前时间的相对快捷区间（日志页默认近 15 分钟） |
| GET | `/api/stats/logs/facets` | 日志页各维度多选选项：选项按「**当前时间范围 + 其他已生效筛选**」罗列（当前结果集里不出现的选项不显示；收窄某维度时排除该维度自身的筛选、可换选其他值）；接受与 `records` 相同的收窄参数；返回 `options`（`platform` / `model` / `stream` / `types` / `users` / `dkeys`（`{id, label}`）/ `keys` / `ip`）与当前结果集的 `total` / `min_ts` / `max_ts` |
| GET | `/api/stats/regions?range=today\|7d\|30d` | 客户端 IP 地域分布（概览页「地域访问地图」）：按 IP 读时解析离线双库——中国段优先 IP2Region `IP2Region.xdb`（纯 Python 二进制查询 `app/ip2xdb.py`，精确到城市+运营商），境外与未命中落 GeoLite2（见下），私有段 local；返回 `db`（ok\|missing，双库都缺才 missing）+ 按 count 降序的 `data` + 城市热点 `cities`（含城市名/经纬度/次数，前端画到中国省地图上的橙色热点圆点，面积 ∝ 次数；中国城市坐标内置城市表、未收录落省会坐标）；库路径 `RELAY_IP2REGION_XDB` 默认 `data/IP2Region.xdb`、`RELAY_GEOIP_DB` 默认 `data/GeoLite2-City.mmdb`，见 `app/geoip.py` + `app/ip2xdb.py` |
| GET | `/api/stats/export.csv?days=30` | 导出 CSV；R195 起支持 `from`/`to`（自定义区间时下载文件名带区间） |
| GET | `/api/stats/cost?days=30` | 每日费用曲线 + 分项构成（请求费/输入/缓存/输出/秒费），租户隔离；用量统计页「费用 KPI」（R155）。`group_by` 支持 `platform`/`model`（平台+模型）/`model_only`（裸模型名，R194）/`key`/`dkey`/`account`（管理员）/`total`；前端自 R194 起由「聚合明细」下拉驱动（按天/按协议不适用费用 → 合计）；R195 起支持 `from`/`to`（桶序锚点改锚 `from` 日） |
| GET | `/api/pricing` | 按模型价格（v2.1.0 旧形态，读保留迁移；写走价格规则） |
| POST | `/api/pricing` | 写按模型价格（旧） |
| GET | `/api/pricing-rules` | 价格规则列表（请求费/输入每千/缓存命中每千/输出每千/秒费，单位元） |
| POST | `/api/pricing-rules` | 新增/更新价格规则 |
| GET | `/api/aggregates` | 聚合模型列表（API key 失效时可按名列出 + 一键解绑） |
| POST | `/api/aggregates` | 新增/更新聚合模型 |
| DELETE | `/api/aggregates/{name}` | 删除聚合模型 |
| GET | `/api/keys` | 我的 API Key 列表（打码）；每行带 `balance`（`None`=不限额）+ `balance_exhausted`（扣成负数=访问已限制） |
| POST | `/api/keys` | 建 Key，body `{label?, expires_at?, models?, balance?}`（`balance`>0=余额限额模式） |
| POST | `/api/keys/{key_id}/reveal` | 取回明文 Key（仅会话持有者，需密码；写 `key_reveal_log` 审计） |
| PATCH | `/api/keys/{key_id}` | 改名/过期/模型绑定/余额限额（`balance` 传 `""`/null/0=不限额，>0=余额模式） |
| DELETE | `/api/keys/{key_id}` | 吊销 Key |
| GET | `/api/settings` | 目录、版本、我的 Key 列表 |

鉴权头写法：`Authorization: Bearer <你的 API Key>` → 以该 API Key 所属账号身份操作。

## 下游 Key 名称、过期与统计

- **数据结构**：`api_keys` 表新增 `expires_at`（ISO 时间字符串，NULL = 永不过期）；`requests` 表新增 `dkey_id`（发起请求的客户端 key 外键，可空）。旧库启动时自动迁移（`ALTER TABLE` 补列）。
- **鉴权**：relay 入口 `authenticate()` 在 key 校验后检查禁用/过期状态：key 被吊销（`revoked=1`）返回 401「已禁用」；`now >= expires_at` 返回 401「已过期（过期时间 YYYY-MM-DD HH:MM）」——报错文案回显**实际过期时间**，控制台 Cookie 会话不受影响（仅客户端 Bearer 路径拦截）。过期/禁用 401 会作为一条 `status=error` 请求记录写进请求日志（带 `dkey_id` 归属，日志页「下游 Key」列可查；`error` 字段写明拦截原因），而 missing/invalid key 不落账（防攻击刷库）。服务端 `log.warning` 同步记录 key 打码值 + 过期时间。
- **Key 管理 API**：
  - `POST /api/keys` body `{label?, expires_at?}` — `expires_at` 接受 `YYYY-MM-DD` / `YYYY-MM-DD HH:MM` / ISO 带时区；留空 = 永不过期；坏格式 400。
  - `PATCH /api/keys/{id}` body `{label?, expires_at?}` — 改名称 / 过期时间（传 `""` 或 `null` 恢复永不过期）。
- **统计归并**：`summary` / `series` / `hourly`（`split=dkey`）的 `group_by="dkey"` 维度一律按**名称**聚合（v1.2.1 起原「备注」列改名「名称」）：有名称用名称；无名称 `(无名称)`；key 已删 `(key 已删除)`；历史 `dkey_id` 为空的行 `(未记录)`。日志页「下游 Key」列、概览「近期活动」按下游 key 堆叠、用量页「按下游 key」下拉都走这一条线。
- 回归测试：`tests/test_relay.py` R68。

## 邮箱确认（magic link）

自助注册（第二个账号起）与邮箱确认的完整链路：

- `users.status`：`active` / `pending` / `disabled`。首个管理员注册时直接
  `active`（零配置引导，豁免确认）；之后的自助注册账号为 `pending`——
  登录返回 403 `email_unverified`，且**不发放 API Key**（数据面权限在
  确认后才生效）。
- 确认令牌：`t=<payload>.<sig>`，其中 `payload = base64url("v1:<email>:<unix_ts>")`，
  `sig` 为 `HMAC-SHA256(密钥, "payload.ts")` 的前 20 字节 hex（防链接被拼接篡改）。
  密钥存 `meta.email_verify_key`（首次使用自动生成，64 位 hex）。
- 服务端校验三件事：**签名有效、时间戳在 30 分钟窗口内、邮箱与账号一致**；
  全部通过 → 置 `active` 并发默认 API Key，返回 HTML 确认页
  （`GET /api/auth/verify-email?t=...`，公开端点，邮件里点进来无会话）；
  过期 / 篡改分别给出「链接已失效 / 链接无效」页。
- `POST /api/auth/resend-verify`（公开，登录页入口）：同一邮箱 60 秒冷却、
  每日 5 次上限（计数存 `meta`）；对不存在的邮箱返回统一话术，不泄露账号存在性。
- 邮件发送：`RELAY_SMTP_HOST` 配了走 SMTP（`smtplib`，默认 587/STARTTLS），
  否则**日志模式**把确认链接打出来（`[mail/log]`），内网 / 无邮箱环境也能引导。
  **发信配置可以在控制台改**（仅管理员）：「设置 → 邮箱发信设置（SMTP）」
  存进 `meta` 表（`mail_mode` / `mail_smtp_host` / `mail_smtp_port` /
  `mail_smtp_user` / `mail_smtp_pass` / `mail_smtp_from` / `mail_smtp_starttls`），
  优先级 **控制台设置 > 环境变量 > 默认**；密码只在页面上打码展示，
  保存时留空 = 沿用旧值（明文不落前端、API 响应也不带明文）。
  相关端点：`GET /api/settings/mail`（打码视图）、`POST /api/settings/mail`（保存）、
  `POST /api/settings/mail/test`（发测试邮件验证配置，失败返回 ok=false 不抛错）。
  确认邮件是 **multipart/alternative**：HTML 版带可点按钮链接（`<a>`，
  内联样式），纯文本版兜底完整 URL（老客户端直接显示链接）——
  见 `mailer.send_verification_email`（R65 回归）。
- 链接域名取自请求 `base_url`（反代下即公网域名），30 分钟窗口到期后
  用「重发确认邮件」取新链接。
- **pending 账号 30 分钟未确认自动清理**：`Store.purge_stale_pending()`
  删掉 `created_at` 超过 30 分钟的 pending 用户（连同其会话与 Key），
  在 `register` / `resend-verify` / `GET /api/users` 入口惰性调用——
  超时账号不存在了，重发走「重新注册」话术，邮箱立即可被重新注册。
- **管理员彻底删除账号**：`DELETE /api/users/{id}` → `Store.delete_user_full()`
  删 sessions / api_keys / users 行，`requests` 历史保留作审计；
  守卫：不能删自己、不能删「最后一个活跃管理员」。

## 实现要点 / 踩坑记录

- **流式透传要"旁路解析"**：一边把上游 SSE 帧转发给客户端，一边用 `SSEParser`
  增量解析出 `usage`。不能先读完再发，否则首字延迟被完全吃掉。
- **主动要 usage**：客户端没开 `stream_options.include_usage` 时，中转站自己开；
  只含 usage 的尾包会被**吞掉**（客户端看到的内容与它请求的完全一致），
  但用量已经记下。这是"精确统计"和"不改变客户端体验"的折中。
- **Anthropic 的 input_tokens 不含缓存**：`总输入 = input_tokens + cache_read + cache_creation`，
  折算成 OpenAI 口径的 `prompt_tokens`，另外单独记缓存命中。
- **Anthropic 要求 `max_tokens` 必填**、消息必须 user/assistant 交替 —— 转换时补默认值并合并同角色消息。
- **慢首字期间 SSE 注释心跳（v2.2.9 R242）**：上游响应头超过 `RELAY_SSE_HEARTBEAT_S`（缺省 60s，0 关）还没回时不再干等——
  先回 200 响应头（`StreamingResponse`），等首字期间每 N 秒 yield 一行 SSE 注释 `: keepalive\n\n`
  （冒号开头 = SSE 规范注释行，各家 SDK 跳过），防 Cloudflare 边缘 ~100s 收不到字节即 524 断连接（及中间代理 idle 超时）；
  间隔内就回 → 走旧路径（状态码 / `error_response` / 聚合 failover / GBN 不变）。代价：进了心跳模式才失败的上游错误
  只能以 SSE 错误帧收尾（HTTP 已 200，不再做聚合 failover），下游首字前断开则取消在飞的上游请求并记 `aborted`。
- **httpx 流式响应必须 `aclose()`**：在生成器的 `finally` 里收尾，客户端断开也不漏连接。
- **只有在上游还没开始回内容前才能重试**：一旦有字节发给客户端，换 key 重试会造成重复输出。
- **生成类端点透传（v2.0.0；embedding 支持 v2.0.2；图生图/参考图 v2.2.10 R244）**：`/v1/images` / `/v1/images/edits`（JSON，参考图字段按上游契约——商汤 SenseNova `images:[{"image_url":…}]`，Agnes 参考图走 `extra_body.image` 在 `/v1/images` 上；路径可给 `extra.images_edits_path` 完整 URL）/ `/v1/videos` / `/v1/audio`（TTS 走 JSON 体、转写走 multipart）/ `/v1/embeddings`
  按端点原样透传（只换 model 别名路由）；「拉模型」签名可识别时自动回填 `extra.model_kind`
  （embedding 模型：chat 端点遇 embedding 特征 4xx 判 embed 保留并回填；报错没提示但模型名含 embed
  的 embedding-only 模型（如 Google gemini-embedding-*，chat 端点 404 "models/… is not found" 无端点提示）
  自动去 `/v1/embeddings` 端点重验，通过才判 embed 保留+回填、重验瞬时 429/5xx 也保留、不通过维持 removed；
  已标 embedding 的模型探测改 ping `/v1/embeddings`，该端点 404 才判 removed），
  对话端点 ↔ 生成/embedding 端点双向 kind-guard（400 带换端点指引）；上游路径可用 `embeddings_path` 等 extra 覆盖
  （如 NVIDIA NIM 单数 `/embedding`）；生成产物写 `output_info`（base64 截断 / 视频 URL），
  本地 4xx（模型不存在 / 类型不符 / 参数缺失）与 GBK 兜底解码同样落日志。
