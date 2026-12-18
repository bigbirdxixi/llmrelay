# llmrelay Live 语音参考客户端（`/v1/live`）

官方交付的 `/v1/live` 参考客户端。把「实时语音对话」走你的 llmrelay 中继——**key 池轮换、
代理出口、按轮计费全部经 relay**，客户端只管「麦克风进 / 扬声器出」。

- **零依赖**：纯浏览器（`getUserMedia` + WebAudio + WebSocket），无 npm、无框架、无构建。
- 音频链路沿用早期验证过的 `llm-live-demo`，逐字节保留（麦克风 16kHz PCM 上行、24kHz PCM 下行、双向转写、首响预缓冲/整句缓冲两种播放模式）。

## 30 秒跑起来

1. **起你的 relay**：本地 `python run.py`（默认 8800）或生产实例。
2. **起个静态服务**（麦克风只在 localhost/https 可用，必须用系统浏览器打开，不能用应用内预览窗）：
   ```bash
   cd tools/live-voice
   python -m http.server 8890 --bind 127.0.0.1
   ```
3. **浏览器打开** `http://127.0.0.1:8890`，填两项：
   - **中转 WebSocket 地址**：`ws://127.0.0.1:8800/v1/live`
     （子路径部署写 `ws://<host>/llmrelay/v1/live`——WS 端点**不带** base_path 前缀，见 docs/OPS §9）
   - **下游 API Key**：控制台 → 设置 → 我的 API Key（`sk-relay-...`）
   - **模型**：你在 Google 平台登记为 `live` 类型的模型（如 `gemini-2.5-flash-native-audio-latest`；填裸名或 `平台/模型` 全名均可，relay 会自动改写 setup.model）。
4. 点「开始对话」→ 允许麦克风 → 说话即实时回音。

## 排错

| 现象 | 原因 |
|------|------|
| 连不上 8800 | 先确认 8800 在跑；WS 地址别写错（`ws://` 前缀 + `/v1/live`，不带 `/llmrelay` 前缀） |
| 关闭码 `4401` | key 无效，或该账号没有可用的 Google（Live）平台注册表 |
| 关闭码 `4403` | 该 key 绑定了模型白名单，且 `?model=` 不在其中 |
| `relay_connect_failed`（1011） | 上游 Live 连接超时——检查平台**代理出口**（如 `socks5h://localhost:10808`）是否通 |
| 麦克风不可用 | 应用内预览窗/iframe 拿不到麦克风；换系统浏览器（localhost/https）再开 |

## 计费

按轮结算（R213）：每轮 `generationComplete` 记一条 `in_format=live` 请求行 + 原子扣下游 key 余额，
会话结束补一条收尾。计费口径 = 你给该 live 模型绑的**价格规则**（5 字段：请求费/输入/缓存/输出/秒费，
填哪几项按哪几项，全 0 = 免费只统计）。用量与费用在「概览/用量」页的秒费 KPI 与「按 in_format」分布中可见。
