# 更新日志

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/)，版本号用 SemVer。

## [2.2.10] - 2026-12-29

**R243 Image demo 页落地**（`/demo/image` + `config.DEMO_PAGES` image 占位补 `image.html` + 零依赖页面）：动机 = 租户已接入三类 image 模型（Agnes agnes-image-2.5-flash / 智谱 cogview-3-flash / 商汤 sensenova-u1.6-lite，均可走既有 `/v1/images` 透传端点），用户要「选模型、配参数与提示词就出图」的开箱 demo。页面规格与 chat/live 同家族：key 门卡片（贴 key ~500ms 防抖自动拉本租户图像模型——**仅 `model_kind=image`**，与 R220 同源；未标类型的图像模型需在控制台平台页把模型「类型」选成「图像」后热载生效）→ 出图主界面（顶栏模型下拉 + 提示词 textarea + 尺寸/张数参数行（留空 = 上游默认，最少字段防 400）+ 生成键（生成中变「■ 取消」走 AbortController））；结果网格兼容两种产物形态——`data[].url`（直链带有效期，「原图 ↗」新窗打开）与 `data[].b64_json`（base64 内联渲染，`onerror` 换 jpeg mime 重试一次）；租户门禁先查 `/v1/demo-access`（R223 体例）、API 基址恒自动推导、key 不进 URL。同步：`main.py` 404 文案与 `config.py`/`.env.example`/注释的「image/video 预留位」→「video 预留位」（image 已落地，video 为唯一剩余占位）；test_r222 旧锚点随动（默认全关时 /demo/image 从「未发布」变「已关闭」、/demo/video 承接「未发布」断言）；回归 `test_r243_image_demo_page`

**R244 `/v1/images/edits` 图生图/参考图透传端点**（registry url_for 新增 kind + main.py 路由 + 假上游 handler + 回归六件）：动机 = 商汤 SenseNova 的图生图/参考图走独立端点 `token.sensenova.cn/v1/images/edits`（JSON 契约 `images:[{"image_url":…}]`，**非** OpenAI multipart——2026-12-29 直连上游实测确认，DataURI 参考图可用，200 ≈20s 回 `data[].url`），而既有 `/v1/images` 只覆盖 generations。改动：`registry.url_for` 默认路径表加 `images_edits: /images/edits`（`extra.images_edits_path` 可覆盖，http(s) 全 URL 同体例）；`main.py` 路由 `POST /v1/images/edits` → `_generate_endpoint(request, "images_edits")`（`_REQ_KIND_MAP` 映射 image kind：标 image 放行 / 标别的 400 指路 / 未标放行；JSON body 走多 key 轮换与 `/v1/images` 同源；本地 4xx 五件记 error 行；非 JSON 200 原样兜底；output_info 捕获产物）；`tests/fake_upstream.py` 加 `/v1/images/edits`（含 m-editbad 4xx 场景、m-editplain 非 JSON 200 场景）与 `/custom_image_edits`（覆盖路径目标端点）；回归 `test_r244_images_edits_endpoint`（正常透传 images 字段原样 + output_info / 上游 4xx + error 行 / 未知模型 404 / 绑定门禁 403 / anthropic 上游 400 指路 / 非 JSON 200 兜底 / video kind guard 400 / extra.images_edits_path 覆盖，8 件事）。文档同步：README（端点表 + extra 覆盖路径清单 + 架构 c1 标签）、ARCHITECTURE（透传清单）、DEEP_DIVE（生成类端点段）

**R245 图像能力描述符：新平台快捷接入机制（extra.model_image_caps / model_vision_input + 控制台结构化输入框 + /v1/models 透出）**：动机 = 后续接图像平台会越来越多，「平台编辑」不该为每家手写裸 JSON——按用户定案「配置 JSON 一律给页面输入框（同「上下文窗口大小」体例）」。落点：
- **描述符**（模型级 extra，R214 model_context_length 同体例，≤5s 热载）：`extra.model_image_caps{模型: {fns:[t2i,edit?], input_images:{style:none|inline|edits, field?, max}, size:{style:tiers|exact, values, ratios}, quality, n_max, params:[watermark,seed,negative_prompt], output:url|b64}}`（生成侧）+ `extra.model_vision_input{模型: true}`（理解侧，chat 型 VLM）；未配置 = 今天行为（文生图表单兜底）。
- **控制台输入框**（`app/static/index.html` 平台编辑弹窗）：模型行「类型」选「图像模型」时整块显出「图像能力」输入区（功能勾选 / 参考图传法三选一 / 内联字段名 / 参考图张数 / 尺寸体系+选项 / 比例 / 质量 / 出图张数 / 附加参数开关 / 输出形态），聊天行显「支持图片输入」勾选；列即权威——`capsChanged` 委托收进 `S.editCaps/S.editVision`，保存自动组进 extra（未触碰的行不写、删模型不留陈旧条目、空映射不提交）；高级 JSON 标签与「模型级设置」说明同步。
- **/v1/models 合成透出**：`registry.model_index` + `main` 列表投影 + 单查各挂 `image_caps` / `vision_input` 键（R214 context_length 体例；未配置不带键）。
- **PRESET note 三处补推荐值**（llmrelay-upstream-presets 体例）：智谱 cogview-3-flash（仅文生图、精确尺寸 7 值、出图至多 1）、Agnes agnes-image-2.5-flash（内联本端点 image 字段、多图合成、档位 1K–4K + 8 比例）、商汤 sensenova-u1.6-lite（edits 端点 + 档位 1K/2K/4K + 10 比例 + 参考图 256–4096px/≤2:1/≤10MB）。
- README「extra 高级项」补 model_image_caps / model_vision_input schema；回归 `test_r245_image_caps_vision_input_model_index`（列表+单查透出 / 未配置不带键 / 管理端列表 extra 往返 / PRESET note 锚点 / index.html 结构锚点）

**R246 image.html 描述符驱动升级（参考图区 + 参数面板 + /v1/images/edits 走线，图生图/多图合成开箱可用）**：动机 = R243 出图页只有文生图表单，模型其它能力（图生图/参考图/多图合成、各家参数差异）没有展现面。改动全在 `app/static/image.html`（零依赖规格不变）：
- **参考图区**（`#refWrap`，按当前模型 `image_caps.input_images.style` 显隐）：本地文件多选 → FileReader **内存** DataURI / 贴图片 URL；缩略图可删；张数上限（`input_images.max`，缺省 3）与单文件 10MB 客户端预校验（越界先红字、不烧上游）；参考图仅存在于请求体内存透传上游——**服务器不落盘**（页面无上传端点、relay 无图片写盘路径）。
- **走线三态**：`none` = 隐藏参考图区 + 「该模型仅支持文生图」小字（智谱 cogview）；`inline` = 参考图挂 `/v1/images` 请求体顶格字段（`input_images.field`，缺省 `image`；单张字符串、多张数组 = Agnes 多图合成）；`edits` = 有参考图时改走 `/v1/images/edits`（R244 新端点，JSON `images:[{image_url}]` 商汤契约），无参考图自动回落 `/v1/images` 文生图（商汤两栖）。
- **参数面板按描述符渲染**：尺寸可选值（`caps.size.values`——档位 1K/2K/… 或精确 WxH；未配置 = R243 默认 6 项）、比例（`caps.size.ratios`，字段名 `size.ratio_field` 缺省 `aspect_ratio`）、质量（`caps.quality` 逗号分隔）、出图张数（`n_max`；=1 时隐藏控件且不发 `n`——智谱无 n 参数）、附加参数 `params`（watermark/seed/negative_prompt 勾选才显控件、留空不发）；**留空项一律不进请求体**（最少字段防 400 体例保留）。
- 结果区 b64 产物加「下载」按钮（data URI 直下）；切模型即重渲面板（`applyCaps`）。回归 `test_r246_image_page_caps_driven`（20 个页面锚点 + R243 既有锚点不破坏断言）

**R247 chat.html 附图（图→文描述，A 方案定案：chat 页加「📎 附图」，图片不落服务器盘）**：动机 = 租户已接 VLM（如智谱 glm-4.6v-flash，R243 期实测 `/v1/chat/completions` 传 `image_url` DataURI 可描述图片；relay 对 messages 纯透传零干预），demo 缺图→文展现面。改动全在 `app/static/chat.html`（零依赖规格不变）：
- **📎 附图按钮**（composer 左端）：仅当前模型 `/v1/models` 透出 `vision_input === true`（R245 `extra.model_vision_input`，控制台「支持图片输入」勾选驱动）时显按钮；文件多选 → FileReader **内存** DataURI（0–3 张、单张 10MB 客户端预校验）；待附图缩略行可删；切模型/新会话清空；非 vision 模型携带待附图发送 → 红字守卫拦截（不烧上游）。
- **载荷规格**：有附图时 user 消息 content 变多模态块（`[{type:"text"},{type:"image_url",image_url:{url:dataURI}}…]` OpenAI 内容块格式），**请求体顶层字段仍固定 model/messages/stream/stream_options**（image 是 content 块不是新能力字段——demo 载荷规格不破）；无附图保持字符串 content（旧客户端形态不破）；附图随该轮请求一次性发出并保留在 `turns`（多轮可追问「图里那个 X 是什么」）。
- 用户气泡内附图缩略回显（仅回显，不持久化）；**服务器不落盘**（无上传端点、relay 无图片写盘路径）。回归 `test_r247_chat_page_attachments`（10 个页面锚点 + 载荷顶层字段不扩展断言）

**R248 取消 model_vision_input 视觉输入勾选（chat demo 附图对所有 chat 模型默认支持，不再 JSON 配置）**：用户定案——「支持图片输入」不该单独勾选进 JSON，图→文是 chat 模型的默认能力。改动：`registry.model_index` 两处不再挂 `vision_input` 键（`model_image_caps` 保留）；`main` 列表投影 + 单查同步撤钩（`/v1/models` 条目不再带 `vision_input`）；`index.html` 撤「支持图片输入」勾选行与 `S.editVision` 全链路（加载/模板预填/保存组写），**保存平台时自动 `delete extra.model_vision_input`**（旧数据残留键惰性清除，extra 自由键仍合法存储）；`chat.html` 📎 按钮改「有模型即显」（`attBtn.hidden = !modelSel.value`），撤非 vision 模型红字守卫（个别不支持图片输入的模型由上游报错在结果区可见，demo 仅验证用途）。**服务器不落盘不变**（图片仅请求体 DataURI 内存透传，无上传端点/写盘路径）。文档：README「extra 高级项」model_vision_input 标「R248 起取消」；回归 `test_r245`（vision_input 负向断言）+ 新增 `test_r248_vision_input_dropped_layout_regrid`

**R249 图像能力输入区重排（栅格两列：行标签 + 控件区，控件在自身区域内换行不跨列串排）**：用户定案——「图像模型的图像设置参数排版有问题，重新安排排列，视觉验证过后再上 8800 验收」。改动全在 `index.html` 平台编辑弹窗：`mcaps` 区从平铺 flex 换行（控件与标签混排、换行跨串）改为**每行 grid 两列（行标签 64px + `mcctl` 控件区）**，控件在控件区内 flex 换行；三行标签「功能与参考图 / 尺寸与质量 / 出图与输出」纵向对齐；「参考图传法」=内联本端点 时才显「字段名」输入框（`mc_fieldwrap` + `mcStyleToggle`，其它选法隐藏且不收集其值）；内嵌小标签（参考图传法/至多…张）与单位 span 走 `.mclab/.mcunit`。回归 `test_r248`（栅格/控件区/条件显隐锚点）

**R250 image demo 页：curl 调用命令展示 + 切模型新起会话（用户定案两点）**：改动全在 `app/static/image.html`（零依赖规格不变）：
- **curl 命令块**（表单下方 `<details>` 折叠区 + 复制键）：`buildBody` 抽出请求体组装（端点三态 / 最少字段防 400 规格）**与 `generate()` 同源**——页面实发 = 命令所见；命令随提示词/尺寸/比例/质量/张数/seed/水印/负面/参考图/key 变化**实时重渲**；Authorization 用页内当前 key（未填显 `<YOUR_API_KEY>` 占位）；本地参考图 DataURI 超长 → 命令中截断显示 + 黄字提示「命令行调用请换图片 URL」；shell 单引号转义。
- **切模型 = 新起会话**（`newSession`）：切模型即清空提示词/参考图/URL 框/seed/水印/负面 + 隐藏结果区回空态——旧模型的内容不再带入新模型（同 chat demo「切模型即新会话」体例）；进画布（`enterStudio`）即 `applyCaps` 重渲面板 + 生成 curl。
回归 `test_r250_image_page_curl_and_new_session`（curl 块/buildBody/renderCurl/newSession 锚点 + generate 内联组装已抽净断言 + R246 既有锚点不破坏）

**R251 image demo 页：参考图 magic 预校验 + curl 命令无明文 key（用户定案，源于商汤 400 实证）**：动机 = 用户实测 sensenova-u1.6-lite 双参考图 400 `invalid images[1].image_url: data URL media type does not match the image content`——第 2 张图文件扩展名与真实内容不符（实际 JPEG 却命名 .png，浏览器 DataURI 声明跟着扩展名走），上游内容嗅探拒绝。改动全在 `app/static/image.html`（零依赖规格不变）：
- **参考图预校验②**（`sniffImageMagic`，与 R246 10MB 大小预校验同体例）：本地参考图先读前 32 字节嗅真实格式（PNG/JPEG/GIF/WEBP magic），文件声明 mime 与真实不符时**自动纠正 DataURI 的 mime 前缀**并黄字提示（「已自动纠正 data URL 声明类型」）——预校验=先查出并修好，不让错声明烧上游；嗅不出（未知/损坏格式）不拦，交由上游报错可见（demo 验证用途）。
- **curl 命令永不显明文 key**（用户定案）：Authorization 恒 `<YOUR_API_KEY>` 占位符 + 说明文案（「明文 key 不入命令，运行时替换」）；页面实发请求仍用页内 key（fetch 头运行时拼接，脱敏体例不变）。
回归 `test_r251_image_page_magic_preflight_and_keyless_curl`（magic 嗅探/纠正提示/占位符锚点 + 明文 key 负向断言）

**R252 控制台图像能力配置弹窗化（用户定案：界面整洁）**：动机 = 用户看「编辑平台」弹窗截图定案——模型行内联铺开的「图像能力」三行栅格整块太占版面，改为**「模型类型」选项前加一个「⚙ 图像能力」按钮，点击再弹出配置表单**。改动全在 `app/static/index.html`（收集/保存机制不动）：
- **模型行**（`renderModelReasoning` 模板）：类型=图像 的行不再内联 `${capsHtml}` 整块，改为 `.mmain` 内「模型类型」下拉前的「⚙ 图像能力」按钮（`.mcapsbtn`；`S.editCaps` 已有该模型条目时带 ✓ 标）；类型切换重渲时按钮随显隐（`kindChanged` 机制不变）。
- **二级弹窗**（`#capsModal`，z-index 70 压在平台编辑 #modal 之上）：`openCapsModal(model)` 渲染 `capsFormHtml(model)`（原三行栅格表单整段移入该函数，R249 栅格 CSS/锚点全保留）；change 实时 `collectCaps` 收进 `S.editCaps`（保存平台时组进 `extra.model_image_caps`，同 R245 机制）；`closeCapsModal`（×/Esc/点遮罩）收尾收集 + `refreshCapsBtn` 刷新该行 ✓ 标。
回归 `test_r252_console_image_caps_modal`（弹窗/按钮/收集函数锚点 + 行内 `capsHtml` 撤净负向断言；R248/R245 既有锚点不破坏）

**R253 image demo 页：调用示例补 Python 选项卡 + 修复 shell 转义 bug（用户定案：示例区只有 curl 没有 Python 代码示例）**：改动全在 `app/static/image.html`（零依赖规格不变）：
- **curl / Python 双选项卡**（`.cmtabs`，summary 改「调用示例」）：Python 卡 = requests 体例，与 curl 卡**同源 `buildBody` 实时生成**（`jsonToPy` 把请求体转 Python dict 字面量——含中文/单引号 prompt 往返一致），key 同 `<YOUR_API_KEY>` 占位符体例（R251 定案不变），出图 url/b64 双形态自动处理（同本页产物识别逻辑）；DataURI 截断提示双卡共用；复制键跟当前可见卡走。
- **顺带修复 R250 shell 转义 bug**（本次验证时发现）：curl `-d` 的单引号转义旧形 source 里 4 个反斜杠（运行时 `\\''`），prompt 含 `'` 时 shell 解析会把撇号变成字面反斜杠（`it's` → `it\s`）——改 2 反斜杠（`'\''` = 闭引号+转义引号+开引号，正解）；node 生成 + `shlex` 解析往返验证通过。
回归 `test_r253_image_page_cmd_tabs_and_shell_escape`（选项卡/jsonToPy/renderPy/setCmdTab/转义正解锚点 + 旧 4 反斜杠形负向断言 + R251 锚点不破坏；生成物 py_compile/AST/`payload` 字面量 == 源 JSON 全过）

**R254 chat demo 页：调用示例（curl / Python 双选项卡 · 按当前会话生成，R253 跨页通用配方 8e-x 首落点）**：动机 = R253 已在 image 页落 curl / Python 双选项卡调用示例，用户要求推广到 chat / live。改动全在 `app/static/chat.html`（零依赖规格不变）：
- **调用示例折叠区**（⚙ 设置弹窗内 `<details class=cmdbox>`）：curl / Python 双选项卡（`.cmtabs`，复制键跟当前可见卡走，clipboard + execCommand 兜底）；**按当前会话生成**：[系统提示词] + 历史 turns 依次追加（最近一条用户消息 = 当前提问、多轮上下文随之携带）；无会话 → 中性默认样例（「你好」）；载荷与页面实发同源（model/messages/stream/stream_options 固定字段、R219 规格不变；curl `-N` 流式逐行输出，端点 /chat/completions）。
- **key 恒 `<YOUR_API_KEY>` 占位符**（R251 体例，运行时 `"Bea"+"rer"` 拼接、脱敏器不咬）；本地附图 DataURI 示例中截断（前 32 字符 + 字符数提示）+ `cmdNote` 黄字提示换图片 URL；系统提示词变化 / 切模型 / 新会话 / 每轮结束 / 进对话预渲染均触发重渲。
- **Python 卡 requests 体例、流式消费 SSE**（`iter_lines` 解 `data:` 帧累积 `delta.content`），`jsonToPy` 把载荷转 Python dict 字面量（与 image 页同源配方，中文/撇号 prompt 往返一致；生成物 py_compile + `payload` 字面量 == 页面实发 body 验证）。
回归 `test_r254_chat_page_cmd_sample`（页面锚点：双选项卡/复制键/renderCmdSample·sampleSession·jsonToPy·setCmdTab/`curl -N`/占位符 + 运行时拼接体例/R253 正解 2 反斜杠转义锚点 + 旧 4 反斜杠形负向断言 + R247/R248 附图锚点不破坏；生成物 shlex 往返 + py_compile/AST/payload 同源全过）；live 页（R255，WebSocket 非 REST、示例形态待定案）随后

**R255 live demo 页：调用示例（Python websockets 单卡，用户定案：live 示例形态 = Python websockets 单卡）**：动机 = R253 调用示例配方跨页推广（8e-x）——live 为 WS 实时双向语音协议、REST curl 体例不适用，用户拍板走「完整音频通路 Python 单卡」。改动全在 `app/static/live.html`（零依赖规格不变，示例为独立展示卡）：
- **主界面 composer 下方折叠区**（`<details class="sbox">`，与 chat/image 示例区同家族视觉）：Python 单卡（不套 curl 卡）；按当前 live 模型生成——WS 基址 `autoWsBase()` 真值（https→wss 自动推导）+ `?model=`；key 恒 `<YOUR_API_KEY>` 占位符（R251 体例，页内实发仍走握手 `?key=` 用页内 key）；进主界面预渲染 + 切模型随动。
- **示例内容与页面实发同源**：连接 → `setup`（models/ 前缀 + 双向转写，同 openSession）→ 100ms 帧 16kHz PCM 音频帧（本地 `you.wav` 切块 base64 替代实时麦克风流，`read_pcm16_16k` 预校验 16k/单声道/16bit + 黄字 ffmpeg 转换提示）→ `audioStreamEnd` + `turnComplete` 收尾 → 收侧 `serverContent` 双向转写回显 + 模型音频帧（24kHz PCM base64）存 `reply.wav`；**文本轮次变体**（`clientContent.turns`，免音频数据）注释附末尾；复制键复制 Python 卡。
回归 `test_r255_live_page_ws_python_sample`（页面锚点 + 无 curl 卡负向断言 + 握手 ?key= 体例不破坏；生成物 py_compile/AST + 协议帧结构 / 占位符全过，验证中修复音频帧 send 行少一个 `}` 的生成物语法问题）

**R256 chat demo 页：调用示例挪主界面（用户定案：示例区挪到对话列下方，与 image 页观感一致）**：动机 = R254 把示例区放在 ⚙ 弹窗内，用户实测后定案要主界面直接可见（image 页即主界面外露体例）。改动全在 `app/static/chat.html`（零依赖规格不变）：「调用示例」折叠区（双选项卡 / 复制键 / pre 双卡 / 截断提示整块）从 ⚙ 弹窗内整块挪到主界面 `.right`（composerwrap 之后）；⚙ 弹窗只留 key / 系统提示词 / 排错；**生成逻辑零改动**（R254 同源会话生成 / 占位符 / 转义 / sys 随动 / `enterChat` 预渲染时机全部不变，DOM id 不变）。回归 `test_r256_chat_sample_moved_to_main_view`（源码顺序 composer < cmdbox < modal + R254 锚点全不破坏）

**R257 控制台：模型参数设置弹窗化（「⚙ 参数」按钮，用户定案：聊天模型前加参数设置按钮，弹窗表单设置 model_context_length / model_max_output_tokens，原「上下文大小」列并入按钮，同图像能力 R252 体例）**：动机 = 模型列表界面整洁（用户 8800 截图圈注：上下文大小列 + 新增最大输出 tokens 输入，应收进按钮弹窗）。改动全在 `app/static/index.html`（零依赖规格不变）：
- **模型行「⚙ 参数」按钮**（所有模型行，与图像行「⚙ 图像能力」同槽位——「模型类型」选项前；✓ 标 = 该模型上下文/最大输出任一有自定义值）→ 点击弹 **`#paramsModal` 二级弹窗**（z70 压 #modal，同 capsModal 壳；与 #capsModal 互斥——开一个即收尾收集并关另一个；Esc/遮罩/× 关闭）。
- **弹窗表单 = 两行栅格（paramsFormHtml）**：① 上下文大小（全模型行；原列输入 96px → 弹窗 120px；placeholder 仍显「上游 N」抓取值，语义不变——填正整数 = 自定义覆盖上游声明、留空 = 跟随上游声明）；② 最大输出 tokens（**仅 chat 模型行**——R183/R224 语义：转发前钳制客户端 max_tokens/max_completion_tokens，/v1/models 经 max_output_tokens 暴露；自定义 > 上游声明快照）。
- **撤除原「上下文大小」列**（表头 hctx + 列输入 mctx + ctxChanged 全删，行宽自动收紧）；收集机制同 R214 体例：change 实时收进 `S.editCtx` / 新增 `S.editMOut`（裸模型名 → 正整数字符串，空 = 删条目），保存平台随 `extra.model_context_length` / 新增 `extra.model_max_output_tokens` 提交（只留清单内条目、'*' 通配兜底原样保留、删模型清条目，同 model_kind 体例）；高级配置 JSON 文案与模型级设置说明同步更新。
回归 `test_r257_console_model_params_modal`（弹窗/按钮/函数/表单锚点 + 旧列三件套负向断言 + R252/R214 锚点不破坏）；8800 浏览器实测（fake provider 注入 + editProvider + 隐 #login z99 遮罩体例）：行按钮 ✓ 标 / 弹窗两行栅格 / chat 行有最大输出行而 image 行无 / 互斥 / 保存体含 model_max_output_tokens

## [2.2.9] - 2026-12-29

### 概览页 / 用量统计页数据展示优化（R230–R241）

- 动机：用户提出「概览页与统计页的数据展示是否有优化空间（简洁、美观、数据易懂、易操作）+ 有没有新增数据展示」，要求先拿生产目检再出方案；目检（生产 v2.2.8 · 1440/1280 两档 · 近 30 天 17,188 请求 / 1.57B tokens / ¥150.9）后拍板 P0+P1+P2 全做；地图数据展示暂不优化，全站仍零依赖手写 SVG（不引图表库），不改存储 schema
- 方向：信息分层（主行 5 卡 + 一行状态条）、口径纠偏（成功率排除客户端中断 aborted、「错误 HTTP 码」改名）、补齐费用视角（明细费用列 / 模型分布按费用 / 日均·本月至今·估全月）、去重（每日 token 折线 + 平台堆叠合并成一个面板）、可操作性（列排序、错误行跳日志、分区粘性导航）

**R230 金额精度自适应（`fmtMoney` 一改全站生效）**：`|v|≥1` → 两位小数；`0.01≤|v|<1` → 最多四位；`0<|v|<0.0001` → `<¥0.0001`；悬停 `title` 保留 6 位全精度（`fmtMoneyFull`）。新增 `fmtTickTok`（刻度 2~3 位有效数字）/ `fmtTickMoney` / `fmtTokPair`（同行两个 token 数用同一量级单位，修「入 32.89M / 出 43.06万」混用）/ `fmtDur`（秒 → `47分32秒` / `1时05分`）

**R231 概览 KPI 分层**：原 7 张 KPI 卡（生产实测 6 张一行 + 实时语音孤立第二行）改为主行 5 卡（今日请求 / 今日 tokens / 今日费用（含单次均价）/ 成功率 / 平均耗时）+ 第二行紧凑状态条 `.statusbar`（累计请求 · 累计 tokens（缓存命中）· 可用平台 x/y · 模型 N · 实时语音轮次·时长·费用）+ 健康 chips。R218 的实时语音 KPI 锚点（`<div class="k">实时语音</div>`）随之改到状态条，同步更新 test_r218

**R232 延迟曲线坐标轴统一秒制 + 幽灵「合计（虚线）」图例**：`0ms` 与 `26.85s` 混用 → 统一秒（`0s` / `45.00s`）；`lineChart` 的合计图例此前写死显示（`noTotal` 不画虚线却仍列图例）→ 受 `noTotal` 控制

**R233 聚合明细：费用列 + 数字占比 + 列排序 + 空行标识 + 动态表头**：`Store.summary` 两个分支（含 dkey）新增 `COALESCE(SUM(cost),0) AS cost` 与 `aborted`；前端新增「费用 / 费用占比 %」列（金额 2 位 + 占比小字，`title` 全精度）、占比列内联百分比条（`pctcell`）、「请求 / 合计 / 费用 / 平均耗时」四列点头部排序（`uSortBy`，默认合计降序）、空平台名显示「（未路由）」（生产是 `platform=''` 的 `[model_not_bound]` 校验拒绝 81 条）、首列表头随 `group_by` 动态、「合计」列头注明 = 输入 + 输出（缓存命中含在输入里）

**R234 成功率口径拆 `aborted` + 「错误 HTTP 码」更名**：生产近 30 天 707 次「错误」里 158 次是 `status=aborted`（客户端掐断流，http 200，`gateway.py` CancelledError/GeneratorExit）→ `Store.period` / `summary` 的 `errors` 只计真实失败（`status NOT IN ('ok','aborted')`），`aborted` 单列，`success_rate = ok/(ok+error)`（`decided=0` 兜底 1.0，不除零）；KPI 副行显示「错误 N 次 · 中断 M」；结构组成板块改名「失败请求的 HTTP 状态（200 = 流被中断）」

**R235 环比 Δ%**：`GET /api/stats/period?compare=1` 附 `prev`（上一等长窗口同口径结果）——`today=1` → 昨日 00:00~同时刻；滚动 `days=N` → 前一个 N 天；`from`/`to` → 前一同长日历区间（边界与 `_ts_boundary` 同体例带本地时区偏移）；前端 `deltaHtml`：概览 5 卡 + 用量页 区间请求 / tokens / 平均耗时 / 成功率（pp）/ 区间费用 各带环比徽章，箭头跟随数值方向、绿/红表示好/坏，极端比值收口 `>999%` / `≈-100%`

**R236 概览「运行健康」条**：`/api/overview` 新增 `health` = `{up_keys, up_cooling, up_invalid, up_limited, down_keys, down_low, down_exhausted}`（上游 key 冷却分级取 `Registry.key_status()`：401/403 失效 / 429 限流 / 其他冷却；下游 key 余额告警取 `list_api_keys`：扣成负数 = 已耗尽（与 `_balance_gate` 同口径）、`0≤余额<¥1` = 不足）；前端 `healthChipsHtml` 非零才显示 chip，点上游 chip 跳上游平台页、点下游 chip 跳「设置 → 我的 API Key」（`#secMyKeys` 锚点）；全正常显示绿色「运行健康 · key 正常」

**R237 模型分布三维度 + 区间日均 / 本月至今 / 估全月**：环形图可切「按 tokens / 按费用 / 按请求」（费用用 `summary?group_by=model_only` 行里的 `cost`——与「区间费用」同口径；0 值模型不进图例）；图例同时显示数值与占比、中心合计随维度格式化；区间费用副行新增「日均（区间费用 ÷ 区间天数）· 本月至今（`period?from=月初`）· 估全月（本月至今 ÷ 已过天数 × 当月天数）」

**R238 双图去重 + 折线悬浮读数**：原「每日 token 曲线」与「每日 tokens 按上游平台堆叠」画同一份数据 → 合并为一个「每日 tokens」面板（头部切换 折线 / 堆叠，3:2 分栏与模型分布并排）；`lineChart` 每天一条透明热区 `<title>`（日期 · 各曲线值（最多 6 条）· 合计）；`usagePickSync` 在堆叠视图下保持堆叠渲染

**R239 用量页分区粘性导航（生产页高 3141px = 3.5 屏）**：顶部 `.unanchor` 吸顶条（总览 / 聚合明细 / 趋势 / 费用 / 性能与活跃 / 结构），`uScrollTo` 平滑滚动，分区 `scroll-margin-top` 让出 sticky header + 分区条高度；六个面板加锚点 id

**R240 刻度 / 细节**：x 轴尾端标签防重叠（末点与上一个标签过近则不再画，修 `12-27`/`12-28` 挤在一起）；`fmtTickTok` 整条轴统一量级单位（`tickUnit(maxV)`，修同轴 `64.0万` 与 `1.3M` 混排）；`lineChart` 量程计入合计虚线（`r.total`），修合计线冲出绘图区上缘被裁；小占比 `<1%`（`pctStr`）；错误摘要从 JSON 抽 `message`（`cleanErr`）+ 点行跳请求日志（200 行跳 `aborted` 筛选、其余跳 `error`，近 7 天）；费用构成副标题注明 0 值项不显示

**R241 宽屏布局**：`main{max-width:1280px}` 未居中（生产 1440 宽下右侧空 ~170px）→ `max-width:1440px;margin:0 auto`；新增 `.statusbar/.hchip/.delt/th.sortable/.pctcell/.unanchor/.donutchips/.split.tr` 样式

- 改动面：`app/storage.py`（`summary` ×2 SQL 加 cost/aborted；`period` 抽出 `_calc` + `compare` 的 `prev` 分支 + `aborted`/`success_rate` 口径）、`app/admin.py`（`_health_summary` + overview 两分支带 `health`；`stats_period` 收 `compare`）、`app/static/index.html`（格式化函数、图表、概览与用量页渲染、交互函数）、`docs/DEEP_DIVE.md`（API 表同步）、`tests/test_relay.py`（R218 锚点同步 + 新增 R230–R241 用例）
- 回归测试：`test_r230_r241_frontend_anchors`（R230–R241 前端锚点 + 旧 7 卡「累计 tokens」负断言 + 四列可排序锚点）、`test_r233_summary_cost_and_aborted`（summary 行 cost/aborted/errors 口径 + dkey 分支）、`test_r234_period_aborted_and_success_rate`（成功率 = ok/(ok+error)、全 aborted 兜底 1.0）、`test_r235_period_compare_prev`（today→昨日同时段 / 滚动区间 → 前一等长窗口 / 日历区间 → 前一同长区间；无 compare 无 prev 键）、`test_r236_overview_health`（health 字段齐全 + 低余额 / 扣成负数 / 上游 401 冷却各 +1）；hermetic 全量 212 过 + 7 PG skip（N=219）

### 改动：流式「等上游首字节」期间 SSE 注释心跳（防 Cloudflare 524 掐断）（R242）

- 根因（生产现场）：生产走 Cloudflare 代理，Hermes 流式请求聚合模型 `egg-reason` → 路由到 `sensenova/deepseek-flash`（输入 ~13 万 tokens），商汤 188s 才回首字；**Cloudflare 边缘 ~100s（实测 125s）等不到源站字节直接回 524 并断连接**（客户端日志 `Error code: 524 ... Error 524: A timeout occurred`、nginx 记 499 client closed request），relay 等到 188s 首字写回失败才记 `aborted`（ttft=latency=188s、estimated 输入照计 ¥0.0459）。nginx / Hermes 侧调超时都解不了：生产 nginx 已 `proxy_read_timeout 600s` 且无 504，100s 计时器在 CF 边缘（Free/Pro/Business 不可调），nginx 也不能替源站造字节
- 现语义：`app/config.py` 新增 `SSE_HEARTBEAT_S`（env `RELAY_SSE_HEARTBEAT_S`，缺省 60s；空串按没设、非数字告警回落；0 = 关闭）；流式请求等上游响应头超过该间隔 → `_relay_impl` 不再干等：先把 200 响应头交给客户端（`StreamingResponse`），`_streaming_response` 的 `gen()` 在等首字期间每 N 秒 yield 一行 SSE 注释 `: keepalive\n\n`（冒号开头 = SSE 规范注释行，OpenAI / Anthropic SDK 解析自动跳过）；上游响应头在间隔内到达 → 走原路径（HTTP 状态码 / `error_response` / 聚合 failover / GBN 全部不变，零回归）
- 边界：进心跳模式后上游才失败 → 已发出的 200 SSE 里补错误帧（openai 形 `{"error": {message, type: "api_error", code: "upstream_error"}}`；anthropic 形 `event: error` + `{"type": "error", ...}`），请求日志记 `error` + 上游状态码；该慢路径不再做聚合条目 failover（响应头已发出，无法换条目/改状态码）；下游在首字前断开 → 取消还在飞的上游 send 任务并记 `aborted`（http 200、ttft=latency、估算输入照计）
- 配置：`docker-compose.yaml` 新增 `RELAY_SSE_HEARTBEAT_S` 透传行（空串 = 缺省 60）、`.env.example` 说明行；间隔须 < 100s（CF 阈值），缺省 60 留 40s 余量
- 改动面：`app/config.py`（`SSE_HEARTBEAT_S` + `_env_float`）、`app/gateway.py`（`SSE_KEEPALIVE`、`_relay_impl` 限时等响应头 + 取消兜底、`_streaming_response(resp=None, pending=…)` 心跳分支）、`docker-compose.yaml`、`.env.example`、`tests/fake_upstream.py`（`m-hbfail` 睡 0.9s 后 400）、`tests/test_relay.py`、`docs/DEEP_DIVE.md`
- 回归测试 R242（`test_r242_slow_first_byte_sse_heartbeat`：m-slow3 睡 3s + 心跳 0.4s → 首字前 ≥2 行 `: keepalive`、随后正常流到 `[DONE]`、ok 日志 ttft≥2.5s；`test_r242_slow_first_byte_upstream_error_frame`：m-hbfail 睡 0.9s 回 400 → 200 SSE 含心跳 + `upstream_error` 错误帧、日志 error/400；`test_r242_fast_path_no_heartbeat`：快路径无 keepalive），hermetic 全量 212 过 + 7 PG skip（N=219）

## [2.2.8] - 2026-12-25

### 新增：聚合模型条目加权轮询（配置时给条目设权重）（R229）
- 动机：用户定案（2026-12-25）——先确认聚合条目轮询机制（此前为「纯轮询 + 失败 60s 平冷跳过、条目等权」），随后提出「聚合模型能配置的时候设置模型权重」：把高配额/高优先级的上游条目多分流量。沿用上游 key 的加权轮询体例（v2.1.3 的 `key_weights` 虚拟节点法），两级选择算法同构
- 现语义：`next_aggregate` 按条目权重取（虚拟节点法，镜像 `next_key`：每条目复制 `weight` 个 slot，封顶 `MAX_KEY_SLOTS=64`；**全权重 1 = 纯轮换零回归**）；轮询指针 `_agg_rr[name]` 语义改为**虚拟节点下标**（加权时），热重载后旧值用 `% m` 守护；条目失败的 60s 平冷（`report_aggregate`）与「全冷却回退轮询位（宁可试错）」不变（冷却与权重正交）；条目内上游 key 的分级冷却/加权轮询仍自动生效（两级正交）
- 权重收口：与条目下标对齐，**缺位补 1、坏值回 1、封顶 64**，收口点 `_agg_weight_at` 供 `next_aggregate` / `aggregate_info` / `prune_stale_aggregate_entries` 三处共用，口径一致
- 持久化：upstreams 文件 `_kind=aggregates` 标记项新增并列键 `agg_weights`（`{聚合名: [权重…]}`），与 `aggregates` 同标记项存放、热加载/原子保存复用同一套；旧文件无 `agg_weights` → 全部条目按权重 1（纯轮换，无回归）
- 权重随条目清单同步：保存聚合 `upsert_aggregate` 归头轮询指针并按新清单收口权重；`prune_stale_aggregate_entries` 清理/收窄条目（删平台、删模型）时只保留 kept 条目的权重，不留陈旧高位
- 改动面：`app/registry.py`（`_agg_weight_at` + `_agg_weights` + load / `_persist_aggregates` / `upsert_aggregate` / `remove_aggregate` / `prune_stale_aggregate_entries` / `next_aggregate` / `aggregate_info` 七处）+ `app/admin.py`（`save_aggregate` 收 `weights` 并回读收口后的实际值）+ `app/static/index.html`（聚合弹窗每条目行加权重数字输入 + 「加权轮询」文案 + 表格条目 chip 权重角标 `×N`）
- 回归测试 R229（`test_r229_aggregate_weighted_round_robin`：独立 Registry——加权分布 3:1:1 ≈ 60/20/20、全权重缺省纯轮换且相邻不重复、高权重条目冷却中不被选到、全冷却仍回退轮询位、`aggregate_info` 输出 weight；`test_r229_aggregate_weight_persist`：client 路径——越界封顶 64 / 坏值回 1 / 缺位补 1 / 无 `weights` 字段全 1 + 删平台触发 prune 后权重同步裁剪）；hermetic 204 过 + 7 PG skip（N=211）

## [2.2.7] - 2026-12-24

### 新增：模型元数据透传（上游声明）+ demo Chat 页展示所选模型上下文/输出上限（R224）
- 动机：用户定案（2026-12-25）——「chat 页面能获取显示所选择模型的最大上下文大小、最大 token 等 meta 数据」。取值优先级三级：**上游 /models 声明了、且没按模型自定义 → 直接透传显示上游参数；上游没有、且没自定义 → 显示为空（字段缺席）；上游有但按模型自定义了 → 显示自定义参数**
- 现语义：拉模型时（列表工具栏「拉模型」`POST /api/providers/{platform}/refresh-models` 与编辑弹窗「拉模型」`GET /api/providers/{platform}/available-models`）把上游 `/models` 条目声明的元数据落盘为 `extra.model_upstream_meta` 快照（`{上游模型名: {"context_length": N, "max_output_tokens": M}}`）：窗口键 `context_length` / `max_context_tokens`（R215 口径），输出上限键 `max_output_tokens` / `max_completion_tokens` / OpenRouter 形态 `top_provider.max_completion_tokens`（与窗口分开抓——上限≠窗口，R183 教训）；非法/非正/旧式 `max_tokens` 一律不抓。`/v1/models`（列表 + 单查 OpenAI 形状）按「操作员自定义（`extra.model_context_length` / `extra.model_max_output_tokens`）> 上游声明快照 > 空（键缺席，不返回 0）」合成 `context_length` / `max_output_tokens`；快照由 relay 自动维护（平台保存载荷里的 `model_upstream_meta` 被忽略——沿用已存快照并按当前模型清单收窄，删模型不留陈旧条目，租户文件热加载 ≤5s）。聚合模型两个字段都取各可解析条目合成值的 MIN（R216 安全下界口径，任一条目缺值则键缺席）。demo Chat 页（`/demo/chat`）key 门模型下拉下 + 对话顶栏模型下拉旁各加一行小字 meta（如 `上下文 128K · 最大输出 33K`，没有的字段不显示），切模型联动；控制台「上下文大小」列语义改为：**留空 = 跟随上游声明**（输入框 placeholder 显示上游声明值；R215 的自动预填撤销），填了 = 自定义覆盖；`model_upstream_meta` 不放进「高级配置 JSON」文本框（relay 维护键，手改无效）
- 行为变更提醒：R215 时代「拉模型」勾选模型会把上游窗口值自动预填进「上下文大小」列（保存即落成自定义）——本版起不再预填（留空 = 跟随上游，上游声明变化后重拉即刷新）；已保存的自定义列值不受影响、仍优先；未配置也没有上游声明的模型，`/v1/models` 仍不带这两个键（客户端行为不变）
- 改动面：`app/registry.py`（`_OUT_META_KEYS` + `fetch_models_meta` 改三返回值；`upstream_meta` / `_upstream_meta_int` / `_resolved_context_length` / `_resolved_max_output_tokens`；`model_index` 用合成值 + 输出上限；`_aggregate_min` + `aggregate_max_output_tokens`；`set_upstream_meta` + `_prune_stale_upstream_meta` + `set_models` 收窄钩子）+ `app/admin.py`（refresh-models / available-models 同次抓取落快照 + 返回 `model_output`；平台保存忽略载荷快照并按清单收窄）+ `app/main.py`（`/v1/models` 列表与单查输出 `max_output_tokens`、聚合 MIN）+ `app/static/chat.html`（`gateMeta` / `tbMeta` meta 小字 + `fmtTok` / `metaText` / `renderMeta`）+ `app/static/index.html`（上下文列 placeholder 化、去自动预填；`_extraWithoutMeta` 隐藏 relay 维护键；标签说明同步）+ `README.md`（模型详情字段 + `model_upstream_meta` 说明）+ `tests/fake_upstream.py`（`/upmeta/v1/models` 六种上游声明形态）
- 回归测试 R224（`test_r224_model_meta_passthrough`：available-models / refresh-models 快照落盘形状（不写自定义列）；`/v1/models` 列表+单查上游透传、没声明字段键缺席、`max_tokens` 不抓；自定义覆盖（上下文 999 / 输出 111）+ 载荷 `model_upstream_meta` 被忽略、已存快照收窄保留；自定义补上游没有的字段；聚合 MIN（999 / 111）+ 混合缺值缺席 + 全缺缺席；chat.html / index.html 结构锚点 + R215 预填撤除负断言；test_r215 锚点同步 R224 语义）；hermetic 全量 198 过 + 7 PG skip（N=205）

### 新增：demo Chat 页左侧信息栏——所选模型 meta 全字段列出（R225）
- 动机：用户圈注定案（2026-12-25，截图圈出对话页左侧空区）——「把获取到 model 的 meta 值在红框部分列出来」；同日用户纠偏：「原始 Key」不要在 chat 中显示（首版侧栏的 key 回显已撤掉，仅留 meta 列表）
- 现语义：对话主界面改两栏（顶栏下 `.cbody`：左 `<aside class="side" id="side">` 236px 信息栏 + 右 `.right` 对话滚动列/输入条；≤820px 窄屏侧栏隐藏）。左栏「当前模型 meta（/v1/models 原样）」列出 `/v1/models` 条目除 `id` 外全部字段（排序 context_length / max_output_tokens / model_kind / owned_by / object / created / 其余原序；标签带字段名，窗口/上限显示原值 + 格式化小字如 `64000 64K`），没有 meta 字段时显示「该模型未返回 meta 字段」；**不回显 key 明文**（chat 页不展示原始 key）。数据源仍是 `/v1/models` 条目缓存 `modelMeta`（无新接口、无请求载荷变更——demo 仅对话验证、无工具面不变）；联动：切模型（`renderMeta`→`renderSide`）、boot
- 改动面：`app/static/chat.html`（`.cbody`/`.side`/`.right` 两栏布局 + `#sideMeta` + `META_LABELS`/`META_ORDER`/`metaFields`/`renderSide`，`renderMeta`/boot 挂钩）
- 回归测试 R225（`test_r225_chat_sidebar_meta`：结构锚点 + meta 原值/格式化小字锚点 + 原始 key 回显负断言（`sideKey`/`skey`/「原始 Key」零命中）+ renderSide 挂钩 ≥2 + 基本锚点保全）；hermetic 全量 199 过 + 7 PG skip（N=206）

### 新增：meta 来源拆解（上游原生 / 自定义 / 最终输出）+ chat 侧栏按来源展示、顶栏去重（R226）
- 动机：用户定案（2026-12-25）：① chat 顶栏模型下拉右侧的 meta 小字与侧栏重复，撤掉；② 左侧栏要能看出哪些 meta 来自上游平台原生声明、哪些是控制台按模型自定义的、最终输出给下游客户端是什么；③ 聚合模型同样要透传 meta（同 R216/R224 口径：各条目合成值 MIN）
- 现语义：`/v1/models`（列表 + 单查，OpenAI 形状）每个条目新增 `meta_sources`：对 `context_length` / `max_output_tokens` 各给 `{upstream, custom, effective, source}`——`upstream` = 上游 /models 声明快照值（拉模型抓取，无则 null）、`custom` = 操作员自定义值（extra.model_context_length / model_max_output_tokens，无则 null）、`effective` = 「自定义 > 上游声明」合成值（= 条目上的 context_length / max_output_tokens，都没有则 null）、`source` = `custom` / `upstream` / null。聚合模型的 `meta_sources` 两字段各为 `{effective, source, entries}`：`entries` 逐条目（聚合条目串）列出该条目路由上游模型的来源拆解（resolved / upstream / custom / effective / source），`effective` = 各可解析条目合成值 MIN（同 R216/R224 安全下界，缺值则不暴露、source null），`source` = `aggregate_min`。registry 新增 `meta_source()` / `aggregate_meta_sources()`（合成值恒等于 `_resolved_*` 口径）。demo Chat 页：顶栏 `tbMeta` 小字撤掉（key 门卡片 `gateMeta` 保留）；左侧信息栏改为「当前模型 meta 来源（/v1/models 合成）」——每字段三行：`上游原生` / `自定义` / `最终输出`（原值 + 格式化小字，缺省显示 —），字段标题右侧来源徽章（自定义覆盖 / 上游透传 / 聚合 MIN）；聚合模型显示「聚合最终输出」+ 逐条目行（条目串 + 合成值 + 来源徽章）；另列「其他字段（/v1/models 原样）」owned_by / model_kind / object / created 等
- 改动面：`app/registry.py`（`meta_source` + `aggregate_meta_sources` + `model_index` 条目带 `meta_sources`）+ `app/main.py`（`/v1/models` 列表/单查输出 `meta_sources`，聚合走 aggregate_meta_sources）+ `app/static/chat.html`（删 tbMeta/tbmeta CSS；侧栏 `META_FIELD_LABELS`/`META_SRC_LABELS`/`META_OTHER_ORDER`/`tokCell`/`srcTag`/`metaFields` 重写；`.skv`/`.stag` 样式）
- 回归测试 R226（`test_r226_meta_sources`：上游透传 / 只声明一半 / 全无 的 meta_sources 形状；自定义覆盖保留 upstream 原值 + source=custom；自定义补缺字段；聚合逐条目来源 + MIN + 缺值不暴露；单查与列表一致；chat 来源拆解锚点 + 顶栏 tbMeta 撤除负断言 + gateMeta 保留；test_r224 锚点同步去 tbMeta）；hermetic 全量 200 过 + 7 PG skip（N=207）

### 修复：探测把「已标注生成类」的模型误判不可用并清出清单（商汤 sensenova-u1.6-lite 图像模型）（R228）
- 动机：生产反馈——控制台探测 sensenova 报 `✗ 未授权/不可用 / sensenova-u1.6-lite model is not found`，并把该模型判为「移除」
- 实测核实（生产容器内直连 token.sensenova.cn）：GET /v1/models 列有 `sensenova-u1.6-lite`（input_modalities=[text,image]、output_modalities=[image]）；POST /v1/images/generations 实测 **HTTP 200 / 19.8s 出图 1024x1024**（usage total 4530 tokens）；POST /v1/chat/completions 回 **404 `model is not found`** → 模型没坏，是图像创作模型不走 chat 端点
- 根因：探测循环只特判了 `model_kind=embedding`（打 /embeddings）与 live（跳过），显式标了 `model_kind=image/video/audio_tts/audio_trans` 的模型仍走 chat ping；上游 404 报错里没有 `/v1/images` 提示 → `_looks_gen_model` 漏判 → 判 removed 并 `set_models(kept)` 写回删掉
- 修复：`app/admin.py` 探测循环新增分支——已显式标注生成类 model_kind 的模型跳过 chat ping、直接保留并入 gen 列表（reason 带对应端点文案，`_auto_kind_from_reason` 据此保持类型），与 live/embedding 同体例（生成端点探测等于真跑一次生成、计费耗时，不探测）；未标注的同款 404 模型照旧 removed
- 同步：sensenova 模板 note 补 u1.6-lite 说明（输出 modality 只有 image、只能走 /v1/images/generations 或 /v1/images/edits、chat 端点固定 404 model is not found、控制台「类型」列选「图像」后探测不再误判）
- 回归测试 R228（`test_r228_probe_skips_chat_for_declared_gen_kinds`：四种标注 kind 全部保留 + gen.kind 断言 + 未标注同款仍 removed + 清单写回 + chat 误入 400 指路 + /v1/images/generations 透传 200）；hermetic 全量 202 过 + 7 PG skip（N=209）

### 新增：上游平台模板 +2——商汤 SenseNova（日日新）、AMD Radeon Token Factory（R227）
- 动机：用户要求在上游配置模板（新增平台下拉）里加这两个平台
- 现语义：`sensenova`「商汤 SenseNova（日日新）」= OpenAI 兼容，Base URL `https://token.sensenova.cn/v1`，预置 `sensenova-6.9-flash` / `sensenova-6.8-flash-lite` / `deepseek-flash` / `glm-5.3`，thinking_off=`reasoning_effort`（默认思考，关思考 reasoning_effort=none / thinking.type=disabled；low/high/max，medium·xhigh 映射 high）；`radeon`「AMD Radeon Token Factory」= OpenAI 兼容，Base URL `https://developer.amd.com.cn/radeon/api/v1`（仅中国站），预置 9 个公开免费模型（MiMo-V2.6-Flash / DeepSeek-V4.1-Flash-1017 / DeepSeek-V4-Flash-0731 / GLM-5.3-Flash / Qwen3.8-27B / Gemma-4-31B-IT / MiniCPM-V-4.7-35B-A3B / MiniCPM-V-4.7-1B / MiniCPM5-2B），thinking_off=auto；两个 note 写明 key 前缀（sk- / rc-）、积分/限流（429+Retry-After）、思考控制差异（Radeon 思考内容在 message.reasoning、未列参数被静默丢弃、d3/d3-flash/Clef 是决策分类模型不是聊天模型）等踩坑点；README 模板计数 21→23 同步
- 改动面：`app/admin.py`（PRESETS 追加两条）+ `README.md`（§10 预设清单/计数/架构图）
- 回归测试 R227（`test_r227_sensenova_radeon_presets`：两模板存在 + type/base_url/models/thinking_off/note 锚点 + slug 与 base_url 全局防重）；hermetic 全量 201 过 + 7 PG skip（N=208）

## [2.2.6] - 2026-12-21

### 新增：demo 参考客户端页开关 + 控制台 Demo 入口 + Chat/Live 参考客户端（R222）
- 动机：R219 起 `/demo/live` 直接 serve 官方参考客户端，但下游要手动输全域名路径才能打开；且无开关（所有部署默认全开）。用户三条定案：① 控制台加 demo 链接入口（点一下就进，不手输全链接）；② 增加 chat/image/video 的 demo（本版只落 chat，image/video 留注册表占位）；③ 单变量 `RELAY_DEMO` 控制 demo 开关——逗号分隔子集 `live,chat,image,video`，缺省/空 = 全关，设了的开、没设的关；④ live 参考客户端 2026-12-24 同规格改版为现代语音形态（用户定案「live 的 demo 页面也优化一下」，与 chat 客户端体验对齐）
- 现语义：`app/config.py` 解析 `RELAY_DEMO`（`DEMO_ALL_NAMES=(live,chat,image,video)`；空白容忍、未知名忽略 + 启动日志告警；`DEMO_ENABLED` 缺省空集 = 全关）；`app/main.py` `/demo/live` 泛化为 `/demo/{name}` 白名单路由（未知名 404「未知」/ 已发布但未开启 404「已关闭」/ image·video 预留位 404「未发布」，三类文案区分）+ 新增公开只读 `GET /api/demo`（只列 RELAY_DEMO 开启**且**页面已发布的 demo 页：name/label/url）；`app/static/chat.html`（新增，R222）= 官方 Chat 参考客户端（2026-12-24 改版为现代 chat 形态）：key 门卡片（未填 key 居中登录卡：key 输入 + 模型下拉（贴 key 后 500ms 防抖自动拉取，与顶栏下拉同源同步填充；「开始对话」选中模型才可用；存过 key 的老用户启动即自动进对话主界面）+ ⚙）→ 对话主界面（顶栏模型下拉·切换即新会话、空状态问候 + 3 建议气泡、中间 720px 对话列、底部圆角输入条 + 圆形发送/停止键）；多轮 + SSE 流式（fetch + ReadableStream 零依赖），助手消息内置轻量 Markdown 渲染（围栏代码/行内代码/加粗/标题/列表/链接，无外部库），每轮小字回显「耗时 · tokens · finish」，原事件日志面板整块撤掉（排错表收进 ⚙ 弹窗）；模型下拉自动拉本租户 chat 型模型（`model_kind` 未标或 `normal`，与 R220 同源；带模型绑定的 key 由 `/v1/models` 后端白名单过滤，下拉只见该 key 允许的模型），API 基址从本页地址自动推导（含 base_path，**无手填覆盖**——⚙ 弹窗「API 基址」输入框 2026-12-24 用户定案删掉，boot 时清旧版 localStorage `chatapi` 遗留），key 不进 URL（localStorage + Authorization 头）；`app/static/live.html`（R222 同规格改版）= 官方 Live 语音参考客户端现代语音形态：key 门卡片（key 输入 + live 型模型下拉（`model_kind=live` 过滤 + 贴 key 500ms 防抖自动拉取，与顶栏下拉同源；「开始语音对话」选中模型才可用；存过 key 的老用户启动即自动进语音主界面）+ ⚙）→ 语音主界面（顶栏模型下拉 / 连接状态 chip / ＋新会话 / ⚙；中间 720px 转写列：👂 用户 · 🤖 模型流式气泡，轮次结束定格 + 小字「时长 · 帧 · KB」；底部大圆语音键（空闲=🎙开始 / 会话中=■结束）+ 麦克风电平条 + 文字输入条 + 状态小字）；原平铺配置面板与独立事件日志面板整块撤掉（配置收进 ⚙ 弹窗：换 key / 自动关麦 / 播放缓冲 / 整句缓冲 / 排错表 / 帧日志「开发者」折叠项）；WS 基址手填框删（`autoWsBase()` 恒自动推导含 base_path，boot 清旧版 `livewsbase` 遗留，gate 卡 `wsEcho` 回显实际基址真值）；**音频链路逐字节保留**（16kHz 上行重采样 / 24kHz 回播排程 / ScriptProcessor / setup·setupComplete 协议 / binaryType=arraybuffer + Blob 兜底 / WS 握手 `?key=` 鉴权）；`app/static/index.html` 控制台 header 加「Demo」下拉入口（`enterApp` 内 `loadDemoLinks()` 拉 `/api/demo` 驱动，逐条 `target=_blank` 链接，列表空 = 入口隐藏，不挡控制台）；`.env.example` 补 `RELAY_DEMO=` 说明行
- 行为变更提醒：v2.2.5 的 `/demo/live` 是无条件 200，v2.2.6 起**缺省全关**——已有部署想继续用 demo 页需 `.env` 设 `RELAY_DEMO=live`（或 `live,chat`）并重启；**且 compose `environment:` 块须有 `RELAY_DEMO: ${RELAY_DEMO:-}` 透传行**（compose 不整注 `.env`，只透传 `environment:` 声明的变量——v2.2.6 包内模板已含该行；存量部署若保留自己的 compose 需手工补，否则 `.env` 里配了也进不了容器）
- 改动面：`app/config.py`（DEMO 解析）+ `app/main.py`（`/demo/{name}` 白名单 + `/api/demo`）+ `app/static/chat.html`（新增）+ `app/static/live.html`（R222 同规格改版为现代语音形态，音频链路逐字节保留）+ `app/static/index.html`（header Demo 入口 + `loadDemoLinks`/`toggleDemoMs` + 点外关闭）+ `.env.example`（RELAY_DEMO 行）+ `docker-compose.yaml`（`RELAY_DEMO` 透传行，2026-12-24 生产诊断补：缺它容器收不到变量、开关恒关）
- 回归测试 R222（`test_r222_demo_switch` parse_demo_env 纯函数 + 模块缺省空集 + compose `RELAY_DEMO` 透传行 / `.env.example` 说明行锚点（2026-12-24 生产诊断「.env 配了但容器收不到变量」后补）；`test_r222_demo_routes` 默认全关三类 404 文案区分 + `/api/demo` 空列表，开启后 live/chat 200 含页面锚点（live 侧含改版结构锚点：`modelGateSel`/`btnToggle`/`btnGearG`/`autoWsBase()`/`log` 折叠 + `id="wsBase"` 已删负断言）、image 仍「未发布」、`/api/demo` 只列已发布且开启；`test_r222_console_demo_entry` 控制台入口前端结构锚点；`test_r219` 同步改为临时 `config.DEMO_ENABLED={"live"}` 断言 200 + finally 还原；`test_r217` live 锚点同步（WS 手填框 `wsBase` → `wsEcho` 回显 + `autoWsBase()` 推导）；demo 页「仅对话/语音验证、无工具调用面」负断言（`"tools"`/`tools:` 零命中 + chat 载荷 `stream_options` 固定验证形，2026-12-24 用户定案））；hermetic 全量 196 过 + 7 PG skip；PG 重放 203/203 全绿

### 新增：demo 页租户级门禁（R223，租户勾选允许的 demo 页；RELAY_DEMO 仍为全局总开关；默认全关）
- 动机：用户定案（2026-12-24）——「RELAY_DEMO 变量是 demo 页面的总开关，租户管理员在设置页自行勾选该租户允许访问哪些 demo 页」+「限制的是前端 UI 访问；**租户默认全关（生产也建议全关）**；**超级管理员不代管**此设置」
- 现语义：租户注册表新增 `{"_kind":"demo_pages"}` 标记项（体例同 aggregates/pricing_rules，租户文件热重载 ≤5s）；**字段缺席/空列表 = 默认全关**。生效 = 全局开关 RELAY_DEMO ∩ 已发布页 ∩ 租户勾选（勾选只能收窄、不能越出全局）；`app/main.py` 新增 `GET /v1/demo-access`（key 鉴权，回 `{allowed:[...]}`）；`app/live.py` WS 握手加 demo 硬控（租户未勾选或全局未含 live → close 4403 + err_code `demo_disabled` + 写 403 审计行，防绕过页面 JS 直连 WS）；`app/admin.py` 新增 `GET/POST /api/settings/demo`（仅自管：恒读写账号本人租户，`?tenant=` 视角不作用于本设置，超管不代管；未知名 400）；控制台设置页新增「Demo 页」组（复选框选项 = 全局开启 ∩ 已发布的上限，保存即热生效；全局全关时提示「没有可勾选项」）；控制台「Demo」入口改租户感知（`loadDemoLinks` 数据源 `/api/demo` → `/api/settings/demo`：未登录/未勾选/全局关 → 入口隐藏）；chat/live demo 页贴 key 先查 `/v1/demo-access`（未放行 → key 门红字「该 key 所属租户未开启 XX demo 页」+ 下拉「— 该租户未开启 demo —」+ 开始按钮禁用，不拉模型）
- 语义边界：勾选只限「demo 页前端 UI」访问面（chat/live 参考客户端 key 门、live 语音 WS），**不限该 key 的真实 API 调用**（/v1/* 照常）；`/api/demo` 公开全局语义不变（仍表「本 relay 当前全局开了哪些页」，不受租户勾选影响）
- 行为变更提醒：升级本版后**所有租户 demo 默认全关**（无勾选字段 = 关）——存量 `RELAY_DEMO=live,chat` 部署的 demo 页仍可打开，但每个租户须由其管理员在「设置 → Demo 页」勾选后才放行；生产建议 **`RELAY_DEMO` 全关**（用户定案），用租户级勾选替代全局一刀切
- 改动面：`app/config.py`（`DEMO_PAGES` 表挪入 + `demo_available()`，live/main/tests 共用免环引）+ `app/registry.py`（`demo_pages` 标记项：load/save_demo_pages/_persist）+ `app/main.py`（`/v1/demo-access`）+ `app/live.py`（WS demo 硬控 4403 `demo_disabled`）+ `app/admin.py`（`/api/settings/demo` GET/POST）+ `app/static/index.html`（设置「Demo 页」组 `saveDemoPages` + 入口租户感知）+ `app/static/chat.html` / `app/static/live.html`（demo-access 门禁管线 `keyPipeline`/`liveKeyPipeline`）
- 回归测试 R223（`test_r223_demo_tenant_gate`：registry 保存/重载/缺席默认全关/平台 upsert 不丢标记项；`/v1/demo-access` 无 key 401、未勾选空、勾选放行 + `/api/demo` 全局语义不变；`/api/settings/demo` 形状 + 未知名/缺字段 400 + POST 写本人租户；live WS 未勾选 4403 `demo_disabled` + 403 审计行、勾选过门禁（4404 模型门）、全局关仍 4403；chat/live/控制台前端结构锚点；`test_r222_console_demo_entry` 入口锚点同步租户感知数据源；test_r212/r213 系 7 个 live WS 测试加 `_r223_open_live_demo` 前置（勾选租户 live + 临时开全局开关，monkeypatch 自动还原））

### 修复：设置页「Demo 页」组复选框行文字断行（R223 视觉细调）
- 现象：截图/实测显示复选框行变成两行（「Live 语音 demo」/「页 /demo/live」）——根因是全局 CSS `input{...;width:100%;padding:8px 10px}`（index.html 全局表）把设置页复选框撑满 flex 行（getBoundingClientRect 实测 input 宽 1025px / 行高 39px 双行），把标签文字挤到 ~97px 造成断行
- 修复：给复选框加 scoped 规则 `.demoCk{width:13px;height:13px;padding:0;margin:0;border:0;border-radius:0;background:transparent;flex:none;accent-color:var(--accent)}`（同 `#tenantMsPanel input[type=checkbox]` 体例，R223）——隔离实例实测 1600/1000/760 视口下行高 20px（单行）、input 13px、路径小字同行、scrollHeight==clientHeight（无断行）；前端无逻辑/JS 改动（纯 CSS）；hermetic 全量 197 过 + 7 PG skip（N=204）；8800 给用户 Ctrl+F5 强刷签收

## [2.2.5] - 2026-12-18

### 新增：Live 语音参考客户端 + 概览「实时语音」KPI（R217/R218，把 /v1/live 做成可交付、可计量的一等公民）
- 动机：R212/R213 把 `/v1/live`（key 池/代理出口/按轮计费）做成了，但客户端只有仓库外的 throwaway `llm-live-demo`，下游拿它自己拼；且概览页看不到「实时语音」这一维的用量/费用（live 行只混在通用请求/费用里）。用户定案「主线①」：把 live 模型作为可靠、代理解耦、可计量的实时语音能力交付出去
- R217 现语义：`tools/live-voice/index.html`（收编验证过的 llm-live-demo，音频链路逐字节保留）+ `README.md` 30 秒起法 + 排错表。零 app 改动（`/v1/live` 传输与计费由 R212/R213 覆盖）
- R218 现语义：`/api/overview` 带出 `live`（`in_format='live' AND status='ok'` 的全量累计：轮次数 + 总时长(s，=Σ各轮 latency_ms/1000) + 费用），概览 KPI 网格加「实时语音」tile（读 `ov.live`，缺省兜底）；403 审计行/非 live 行都不入 KPI
- 改动面：`tools/live-voice/`（新增）+ `app/storage.py`（`Store.live_summary`：COUNT/SUM/COALESCE，双后端安全）+ `app/admin.py`（`/api/overview` 两分支加 `live`）+ `app/static/index.html`（概览 KPI tile）
- 回归测试 R217/R218（`test_r217_live_client` 客户端+README 结构锚点；`test_r218_live_summary_kpi` 用「差值」断言 overview.live 的轮次/时长/费用增量 + 前端 tile 锚点，规避 session 级共享 store 被前序 R213 live 测试写行的污染）；hermetic 全量 190 过 + 7 PG skip

### 新增：Live 语音客户端生产可直接用（R219，`GET /demo/live` 直接 serve，免单独静态服务）
- 动机：R217 的客户端原在 `tools/live-voice/`（需自己起静态服务 + 手填 `ws://127.0.0.1:8800`），生产上不好直接用；用户要「整合进项目，生产上 `https://域名/llmrelay/…` 直接开」
- 现语义：客户端单一来源迁到 `app/static/live.html`（删 `tools/live-voice/` 防两份漂移）；新增路由 `GET /demo/live`（`include_in_schema=False`，`FileResponse` 同 `/` 体例，`no-store`）→ 生产上开 `https://host/llmrelay/demo/live`（根部署 `https://host/demo/live`）。页面**从自身地址自动推导 WS 基址**：`(https→wss) + host + (pathname 去页尾 /demo/live、留 base_path) + /v1/live`——子路径部署得 `wss://host/llmrelay/v1/live`、根部署得 `wss://host/v1/live`，开箱免手填；模型支持 `?model=` 预填；**key 不进页面 URL**（可分享不泄 key），连接时随 WS 握手 `?key=` 传（浏览器 WS 设不了鉴权头，`/v1/live` 按 Bearer 或 `?key=` 鉴权）
- 改动面：`app/static/live.html`（迁自 tools + 自动推导 + 文案校正）+ `app/main.py`（`GET /demo/live`）+ 删 `tools/live-voice/`
- 回归测试 R219（`test_r217_live_client` 重指 `app/static/live.html` 锚点含自动推导；`test_r219_live_demo_route`：`GET /demo/live` 200 + text/html + 页内锚点）；hermetic 全量 191 过 + 7 PG skip

### 新增：`/v1/models` 带出 `model_kind` + 「模型」下拉选 live 模型（R220，/demo/live 客户端从该租户接入的 live 模型中下拉选）
- 动机：`/demo/live` 客户端的「模型」原是手填文本框，用户要**从自己（租户）接入的 live 模型中下拉选**；但 `/v1/models` 只列名字、不告诉客户端哪些是 live 型（客户端无从判断）
- 现语义：`/v1/models`（列表 + 单查）项带出 `model_kind`（`live`/`image`/`video`/`audio_tts`/`audio_trans`/`embedding`，仅对显式标注的模型，其余不带该键）——任何 OpenAI 兼容客户端据此识别该模型该走哪个端点（live 走 `/v1/live`，与 `_kind_guard` 400 指路同源）。`/demo/live` 的「模型」字段改为**纯下拉 `<select>`**（去掉原手填框）：填 key 后自动拉 `/v1/models` 过滤 `model_kind==='live'`（去重保留 `平台/模型` 全名）填下拉，`openSession` 直接读下拉值（无选中→提示先选）；首选 `?model=` / 上次所选（记 `localStorage livemodel`），API 基址与 WS 同 base_path（去页尾 `/demo/live` 留前缀 + `/v1`）
- 改动面：`app/registry.py`（`model_index` 附 `model_kind`，别名条目取目标模型的 kind）+ `app/main.py`（`list_models`/`get_model` OpenAI 响应付 `model_kind`）+ `app/static/live.html`（`#modelSel` 下拉 + `refreshLiveModels` 拉取/过滤/驱动 `#model`）
- 回归测试 R220（`test_r220_live_models_in_list`：建 live-kind + 普通模型 provider → 断言 `/v1/models` 里 live 带 `model_kind=live`、普通不带 + 前端 `modelSel`/`model_kind` 过滤锚点）；hermetic 全量 192 过 + 7 PG skip；PG 重放 199/199 全绿

### 修复：WebSocket 也走 base_path（前缀 `/llmrelay/v1/live` 不再 403）（R221）
- 根因：`base_path` 中间件是 `@app.middleware("http")`（只覆盖 HTTP），WS 升级不经过它 → `/v1/live` 只注册在 root，直连 `/llmrelay/v1/live`（带前缀）返回 403，而 `/v1/models` 走 HTTP 故前缀有效（200）。即 HTTP 带前缀可用、WS 不可 → 不一致
- 修：新增 `_BasePathWS`（纯 ASGI 中间件，对 websocket scope 复用同一套前缀 strip + root_path），`app.add_middleware(_BasePathWS)`；现 `/v1/live` root 与 `/llmrelay/v1/live` 前缀都 101（实测真 key 两者 101）。`/v1/live` 文档注释同步
- 页面：live.html WS 改为与 `/v1/models` 一致用 page 前缀（`prefix + "/v1/live"`），不再 hardcode root；手填框去掉已并入 R220（纯下拉 `#modelSel` 驱动）
- 回归：`test_r221_ws_prefix_base_path`（前缀/根 WS 都不应在路由层 403/404 拒绝 + 页用前缀锚点）；hermetic 193 过 + 7 PG skip；PG 重放 200/200 全绿

## [2.2.4] - 2026-12-18

### 新增：模型上下文大小列（R214，extra.model_context_length 提入模型列表）
- 动机：此前各模型上下文窗口要手写到「高级配置 JSON」的 `extra.model_context_length`（`{"模型名": 512000}`），不方便且易错；用户要求在模型列表加一列「上下文大小」（别名与价格规则之间）直观配置
- 现语义：「编辑平台」弹窗模型列表新增「上下文大小」列（列序：模型名/模型类型/别名/上下文大小/价格规则/思考模式/关闭写法）；填正整数 = 该模型上游上下文窗口，relay 经 /v1/models 的 `context_length` 暴露给客户端（R148 语义不变），留空 = 不暴露。列即权威：保存时按当前模型清单再生 `extra.model_context_length`（空 = 删该模型条目），已删模型不留陈旧条目（同 model_kind 体例）；`'*'` 通配兜底列无法表达、从高级 JSON 原样保留
- 改动面：`app/static/index.html`（mctx 输入 + hctx 表头 + ctxChanged 处理器 + S.editCtx 初始化/applyPreset 预填 + saveProvider 再生 model_context_length + 「模型级设置/高级 JSON」两处标签措辞 + CSS 列宽 1:1）
- 回归测试 R214（test_r214_context_length_column：index.html 结构锚点 + 列序断言（行与表头均「别名 < 上下文大小 < 价格规则」））；保存期再生逻辑（列值生效 / '*' 保留 / 陈旧丢弃 / 空=不暴露 / 字符串转 int / 零值不写）会话内 node 抽真实提交文本 8 用例全绿；后端 /v1/models 的 context_length 暴露由 R148 覆盖

### 新增：拉模型抓取上游上下文窗口 + 「上下文大小」列预填（R215，R214 的兜底补全）
- 动机：R214 把 `model_context_length` 提成了列，但值仍全靠手填；用户定案——「拉模型」添加时若上游 `/models` 条目自带窗口值就自动预填进列（列仍权威：可改/可清，多数上游不返回则保持空）
- 现语义：`available-models` 端点额外返回 `model_context`（模型名 -> 窗口值）；只认两个无歧义「窗口」键 `context_length` / `max_context_tokens`（正整数或数字字符串），`max_input_tokens` / `max_tokens` 是输入/输出**上限**（R183 教训：上限≠窗口）永不抓取，防止把输出上限误填进列误导客户端 overflow recovery；非数值/非正/无字段 → 不抓
- 改动面：`app/registry.py`（`fetch_models_meta` 返回 (names, model_context)，`fetch_models` 委托之、名字语义不变）+ `app/admin.py`（available-models 带出 `model_context`；refresh-models 写回仍仅名字、绝不把窗口写进 extra）+ `app/static/index.html`（fetchAvailableModels 按平台缓存 `S.availCtx`、addModel 预填不覆盖已填值、delModel 清 editCtx、标签说明）
- 回归测试 R215（test_r215_fetch_models_context_meta：假上游 `/ctxmeta/v1/models` 7 条目混合形态 → model_context 恰抓 3 条合法值、models 清单语义不变、refresh-models 不写 extra + 前端锚点）；hermetic 全量 194 过

### 修复：模型列表「上下文大小」与「价格规则」列间宽视口留白过大（R214 视觉细调，用户 8800 截图反馈）
- 动机：宽视口下表头 `.hprule` 与行内 `.mprs`（价格规则尾部块）都带 `margin-left:auto`，把所有富余空间全塞进「上下文大小」与「价格规则」之间，形成中段大空洞（用户 8800 截图：两列间空太多）
- 现语义：模型名列（`.mrow .mono.mname` / `.mhead .hname`）由固定 `flex:0 0 360px` 改 `flex:1 1 360px`（min-width:0）吸收宽视口富余空间；尾部块（价格规则/思考/关闭写法）去掉 `margin-left:auto`，紧接「上下文大小」列排布（标准 8px 控件间距），中段不再有空洞；表头与行均以名列为唯一弹性列且同宽 → 各列边界保持 1:1 对齐
- 改动面：`app/static/index.html`（4 处 CSS：`.mname`/`.hname` 改 flex:1、`.mprs`/`.mhead .hcell.hprule` 去 `margin-left:auto` + 注释更新）；列序/列宽语义零改动、回归锚点（test_r214/test_r215）零改动；几何以独立浏览器 `getBoundingClientRect` 实测「上下文↔价格」间距=8px、`.mprs`/`.hprule` margin-left=0（中段空洞消除）；表头与行均以名列为唯一弹性列、子项同宽 → 各列边界保持 1:1 对齐（用户 8800 实页确认）

### 新增：聚合模型上下文窗口透传（R216，/v1/models 带出聚合条目的上游配置窗口）
- 动机：用户 Hermes 客户端调用**聚合模型**时拿不到该模型的上下文窗口大小（`/v1/models` 的聚合条目不带 `context_length` 字段）；用户定案——「聚合模型不用单独配置上下文窗口大小，客户端调用聚合时根据调用时聚合模型用到的上游平台模型设置的上下文窗口透传」
- 现语义：聚合本身不配置上下文窗口（同「聚合不设单独价」定案）；`/v1/models`（列表）与 `/v1/models/{聚合名}`（单查）的聚合条目 `context_length` = **其各可解析条目所路由上游「配置的窗口」（`extra.model_context_length`，R214 列语义）的最小值**。取 min 的理由：客户端拿该值 cap 输入，而调用聚合时可能路由到任一可解析条目——cap 值不得超过任何条目的实际窗口；任一可解析条目未配置窗口（=0）→ 无法保证安全下界 → 聚合**不带** `context_length` 键（整个键缺席、**不是** `context_length:0`；客户端回落自身探测/缓存，与 R148 前行为一致、无回归）。「全都没配窗口」与「混合部分配」两种情形均不暴露该键。解析不到的条目（平台/模型已删）由 `next_aggregate` 跳过、永不路由 → 不参与 min；聚合单查端点现命中聚合分支（此前对聚合名直接 404）
- 改动面：`app/registry.py`（新增 `aggregate_context_length(name)`：逐条目 `resolve` → `_context_length(up, up_model)`，取 min，任一未配置即 0）+ `app/main.py`（`list_models` 聚合条目附 `context_length` + `get_model` 补聚合单查分支）
- 回归测试 R216（test_r216_aggregate_context_passthrough：两上游不同窗口 → 聚合暴露 min + 单查同样带出；「混合部分配」与「全都没配」两档 → 列表/单查均不带该键（键缺席非 0）+ 单查聚合分支命中）；hermetic 全量 188 过 + 7 PG skip

## [2.2.3] - 2026-12-13

### 新增：Live 会话计费（R213，/v1/live 按绑定价格规则扣费 + 进统计）
- 动机：R212 定案「计费 v1 = 只记日志」，用户要求把 live 模型计费页做上——Live 会话要真正扣费并进用量/费用统计
- 现语义：Live 会话结束**按用户绑定的价格规则原样计费**（同 chat 端点 5 字段口径，一次性结算），**不写死「只按秒」**：
  - 计量来源（会话结束抓一次）：token 数取上游 `usageMetadata` 会话级累计（`promptTokenCount` → 输入费、`candidatesTokenCount` → 输出费、`cachedContentTokenCount` → 缓存命中费，`_capture_usage` 抓顶层或 `serverContent` 下的 usageMetadata、取最后非空值 = 会话累计总数）；会话墙钟时长（秒）→ 秒费（元/秒 × 秒）；每次会话 → 请求费
  - 规则里填了哪几项就按哪几项算（全 0 项不贡献费用）；未绑定 / 规则全 0 = 免费只统计（与既有请求级计费口径完全一致）
  - 会话结束写 `requests` 表（`in_format=live`，带 prompt/completion/cached/total tokens + 时长/收发帧/字节/关闭原因进 `usage_detail`）+ 原子扣减下游 key 余额（`charge_key`，可扣成负数 → 下次会话入口预检拦截，同请求级）；记账失败不影响会话结束（`try/except` 兜底，同 `gateway.record`）
- 计费页面：设置 → 价格规则（既有 5 字段含 `second_fee`）给 live 模型绑规则；「编辑平台」弹窗 live 类型模型行的价格规则下拉带「按规则原样计费」悬停说明；概览/用量「秒费」KPI 与费用构成堆叠（`cost_second`）自然含 live 会话费用
- 改动面：`app/live.py`（`_capture_usage` + `state_box["usage"]` + `_bridge` 返回会话摘要 + `_bill_live_session` 全 5 字段结算与扣费）+ `app/static/index.html`（价格规则面板 Live 说明 + live 类型模型行价格规则下拉提示 + 概览/用量 KPI 秒费提示补 Live）
- 回归测试 R213（test_r213_live_billing：假 Live 上游回 `usageMetadata` → 绑「token + 秒费」价格规则，会话结束写 `in_format=live` 请求行（cost_second/cost_input/cost_output 分项）+ 余额扣减；未绑定 → 免费 0 费用只统计；`usageMetadata` 解析不影响透传）

### 修复：/v1/live 入口补余额/模型绑定门禁（R213 补，超额 key 不再能连 live）
- 动机：R212/R213 的 `/v1/live` 入口只校验了 key 吊销/过期，**漏了 chat 端点的两道入口门禁**——用户反馈「余额已扣成负数（访问已限制）却仍能连 live」，超额 key 可继续消耗上游（计费失效）
- 现语义（与 chat 端点 `_balance_gate` / `_model_binding_gate` 完全同口径）：`handle()` 在读 `?model=` 后、路由前依次校验：
  - **余额门禁**：`user["_key_balance"] is not None and < 0`（扣成负数）→ 拒连（WS close 4403 + 先发 `{error:{code:"balance_exhausted"}}` 帧）
  - **模型绑定门禁**：`user["_key_models"]` 非空且 `model` 不在白名单 → 拒连（4403 + `model_not_bound` 帧）
  - 两道门禁都写一条 `in_format=live` / `http_status=403` 审计请求行（`error` 前缀 `[机器码]`，能查到「谁被哪道门禁拦了」）；`_deny_ws` 全程兜底，审计写库失败也不放行
- 改动面：`app/live.py`（新增 `_deny_ws` 助手 + `handle()` 加两道门禁）
- 回归测试 R213（test_r213_live_entry_gates：建 key → `charge_key` 扣成负数 → 连 live 断言 4403 + 审计行 `[balance_exhausted]`；绑 `LIVE_FREE` 的 key 连 `LIVE_M` → 4403 + 审计行 `[model_not_bound]`）

### 修复：/v1/live 转发前把 setup.model 改写为真实上游模型名（R213 补(2)，根治 Google「models/平台/模型 not found」1008）
- 动机：`?model=` 用 llmrelay 名（全名 `平台/模型` / 裸名 / 聚合名）过路由 + 绑定门禁没问题，但客户端若把同一个全名喂进 Google Live 的 `setup.model`，Google 不认识 llmrelay 的平台前缀（如 `models/google/gemini-...`），回 1008 `... is not found for API version v1beta`
- 现语义：c2u 转发前，若帧是 Google Live setup（`setup.model` 或顶层 `model`），把模型值统一改写为 `models/<up_model>`（`up_model` = `reg.resolve` 解析出的真实上游模型名，去平台前缀）；其余帧（realtimeInput/音频/配置）与非 JSON 帧原样透传，业务内容仍零解析
- 效果：客户端只需填 llmrelay 名（配好模型绑定即可），setup.model 的「真实上游模型名」由 relay 兜底改写，Google 不再报 not found
- 改动面：`app/live.py`（`_bridge` 内 `_rewrite_setup_model` + c2u 转发调用）；回归 test_r213_live_setup_model_rewrite（全名 setup 帧转发后平台前缀被去掉）+ test_r212_live_ws_bridge 回显断言同步改（setup.model 加 `models/` 前缀）

### 修复：/v1/live 按轮计费 + 修正 token 字段（R213 补(3)，5 维度全按轮次结算）
- 动机：Live 计费原本是**整场会话结束**一次性结算；且实测 token 全记 0（费用只来自秒费）——两处都要修
- token 字段修正：Google Live 的 `usageMetadata` 输出字段是 **`responseTokenCount`**（不是 chat 的 `candidatesTokenCount`）；`_capture_usage` 改为读 `responseTokenCount`（保留 `candidatesTokenCount` 兜底），存规范键 `prompt/response/cached/total`，token 计费从此非 0
- 按轮计费（`_turn_settle`）：u2c 每收到一轮 `generationComplete`/`turnComplete` 帧，记一条 `in_format=live` 请求行 + 原子扣费，计「本轮累计 − 上轮已计」的**增量**（5 维度全算：请求费/输入/缓存/输出/秒费×本轮时长）；所有轮之和 = 整场总用量（不重不漏）；**中途断连也把已完成轮结算掉**
- 收尾段（tail）：会话结束时结「上一轮到结束」的剩余段；收尾段无生成动作 → **不收请求费**（只结剩余 token/时长增量），无费用且无未结 token 则不落行（避免噪声）；免费会话若有未结 token 仍写 0 费统计行
- 价格规则会话开始解析一次（`reg.resolve_pricing`），改价只影响之后会话（同请求级口径）
- 改动面：`app/live.py`（`_capture_usage` 字段修正 + `_bridge` 加 `_turn_settle` + u2c 触发 + 结尾 tail 收尾 + summary 读规范键/加 turns）；回归 test_r213_live_turn_billing（两轮增量 100/50 + 100/50，之和=整场，余额按轮扣）

### 修复：/v1/live 按轮判定 + 二进制帧 + 每轮日志（R213 补(4)(5)(6)，根治生产按轮不触发）
- 补(4) 轮结束判定改 presence：真实 Google Live 帧里 `turnComplete`/`generationComplete` 常序列化为**空对象 `{}`**（protobuf 空消息），Python 里 `{}` 是假值 → 旧 `frame.get("turnComplete") or ...` 判真失败 → 生产按轮从未触发（每场只 1 条 tail、token 全 0）。改按 key 是否存在判定（`"turnComplete" in ...`）；回归 test_r213_live_turn_empty_obj
- 补(5) 每轮结算加 WARNING 日志：`live 轮结算 turn=N 增量 p/r/c 本段Xs cost=…`，dock 日志每轮可见（用户要「每轮出日志」）
- 补(6) 二进制帧同样抓 token + 触发按轮（**生产真因**）：demo 实测 Google Live 帧（含 usageMetadata/turnComplete 控制帧）经 websockets **以二进制(bytes)下发**，旧代码只在文本帧分支做 JSON 解析 → 生产 token 全 0、按轮不触发。抽 `_on_u2c_frame(text)`（JSON 解析+抓 usageMetadata+presence 判轮+前 40 帧结构诊断日志），**bytes 与 str 两个分支都调它**（bytes 先 `decode("utf-8","replace")`）；纯二进制音频（非 JSON）解析失败即原样放行不影响转发；回归 test_r213_live_turn_binary_frames
- 验证：单测（fake 二进制上游 → 按轮行 + token + 扣费 + 轮结算日志）全绿；生产 demo 帧形态确认（🗼[BINARY] + serverContent.usageMetadata.responseTokenCount + turnComplete）

### 新增：/v1/live Google Live API WebSocket 中继（R212，实时语音/音视频对话）
- 动机：Google Live API（BidiGenerateContent）是有状态双向 WebSocket 长会话（语音进 → 语音/文本出，低延迟），既有请求级转发（key 轮换/GBN/计费/failover）承载不了；Hermes 语音聊天等要经中转接 live 模型
- 用法：`ws(s)://host/v1/live?model=<聚合或平台模型>[&platform=<前缀>]`，鉴权 Authorization Bearer（SDK/Node 可设头）或 `?key=`（浏览器 WebSocket 设不了握手头）；客户端直接讲 Google Live JSON 协议（Setup/RealtimeInput/…），llmrelay 只做鉴权 + 模型路由 + key 钉定（会话开局选一次，会话内不轮换）+ 透传（零缓冲——音频帧即时转发不积攒）
- 门禁（v1）：仅 Google（Gemini）上游平台；model_kind=live 或未标类型放行，标了别的类型 → 4406；未登记模型 → 4404；鉴权失败 → 4401；缺 ?model → 4400；上游连不上 → 先发 JSON 错误帧再 1011 关闭（401/403 记 key 冷却，下次会话换 key）
- 会话语义：任一侧断连 = 会话结束（音频不可重传，不做 GBN/续传）；空闲超时主动关（`RELAY_LIVE_IDLE_TIMEOUT_S` 缺省 600s，reason 回显「空闲超时」）；上游 ws 心跳 `RELAY_LIVE_WS_HEARTBEAT` 缺省 60s
- 模型类型面：平台编辑页模型行「类型」列新增「Live 实时对话」；探测循环 live 类型跳过不探测（模型名签名 native-audio / live- 或显式标注，与 embedding 误删事故同款坑——chat ping 必 4xx）并自动回填 model_kind=live；live 模型误入 chat 端点 → 400 报错指路 /v1/live
- 计费 v1 = 只记日志（会话结束打 user/model/平台/key idx/时长/帧 in-out/关闭原因），音频 token 价格表留 R213
- 新依赖：`aiohttp`（ws 客户端）+ `aiohttp-socks`（平台 proxy=socks5h 出口，8800 开发机形态；生产直连 Google 时装着不用零成本，psycopg3 先例）；aiohttp 3.14 兼容处理（WSMsg→WSMsgType、ClientWebSocketResponse.state 移除）
- socks5h 代理修复（8800 形态实测暴露）：python_socks 的 parse_proxy_url（ProxyConnector.from_url 底层）只认 socks5/socks4/http 三个 scheme——平台惯用的 `socks5h://`（httpx 系约定，h=远端 DNS）走 from_url 直接抛 "Invalid scheme component"；新增 `_proxy_connector` 手工拆 URL：socks5h = SOCKS5 + rdns=True（远端 DNS）、socks5 = rdns 不设、http/socks4 等仍走 from_url
- 上游 ws 客户端 aiohttp → websockets（R212 实测双重 bug 的根治）：aiohttp/aiohttp-socks 组合经 socks5h 代理连 Google Live 时 `ws_connect` 成功但 `receive()` 永久挂死（3.13/3.14 均复现，45–60s 无任何帧；websockets 17 同代理 1.4s 收到 setupComplete）——上游侧改用 `websockets.asyncio.client.connect(proxy=...)`（原生 socks5h/http 支持，去掉 aiohttp-socks 依赖），aiohttp 仅保留 HTTP 路由层；requirements 增 `websockets>=17.0`
- 连接阶段限时（静默黑洞修复）：上游开局 `ws_connect` 原无总超时（ClientSession total=None），代理出口对 Google Live 路径静默 drop 时会话永久无帧；`RELAY_LIVE_CONNECT_TIMEOUT_S`（缺省 45s/次）包 `asyncio.wait_for`，3 次全超时仍发 1011 + `relay_connect_failed: 上游 Live 连接超时` JSON 帧（排障指引见 OPS §4 Live 节）
- Live 协议修正（实测）：Google Live 要求客户端**先发** `{"setup": {"model": "models/..."}}` 帧（服务器才回 setupComplete；老客户端不发 setup 会静默挂起）；模型字符串用 `models/<模型名>` 前缀（含 `-latest` 滚动别名）；setupComplete 前禁止发 RealtimeInput；`{"setup": ..., "config": {...}}` 顶层 config 字段会被 Google 以 1007 拒绝（audioConfig 应在 setup 内或随 genai SDK 参数传递）
- base_path：WS 端点不过 http 中间件——子路径部署客户端连 `ws://host/v1/live`（不带前缀）；生产 nginx 已剥前缀两种形态都通；反代需 ws 头 + read_timeout ≥ 空闲超时（OPS §4/§9）
- 桥接异常向客户端发 close（R212 修复(4)，根治 1006）：`pump_u2c`/`pump_c2u` 捕获非 `ConnectionClosed` 异常（代理抖动/SSL/网络瞬断等）原只 `break`、不发 close 帧 → 客户端收 1006 异常关闭；现补 `await ws.close(code=1011, reason=...)`，客户端收清晰 `1011 upstream error / client recv error / upstream send error` 且日志含 `close_reason`，排障零盲区
- 回归测试 R212（test_r212_live_ws_bridge：进程内假 Google Live 上游 aiohttp web ws + 全路径断言）

### 新增：地域访问地图双视图（R211，世界地图为默认 / 中国视图可切换，国家级着色 + 全球城市热点 + 国家下钻）
- 动机：概览页「地域访问地图」只渲染中国省级图，境外流量仅靠右侧「境外 · Top」条状列表呈现；用户要世界地图视图（宏观优先，定案默认世界、中国省界二级切换）
- 现语义：地图卡片加「世界 / 中国」视图切换 chip（**默认世界视图**）；世界视图 = 国家级着色（国内全部桶（含「中国大陆」兜底桶）统一归 CN 国家；境外按 ISO a2 国码着色、中文国名）+ 全球城市热点橙点（面积 ∝ 请求数，总 Top 30）+ 点国家下钻城市排名（复用 cities.region 机制，与既有「点省下钻城市」交互一致；点 CN = 全部国内城市）；中国视图行为零改动
- 改动面：`app/geoip.py`（境外 resolve 带 `iso`=ISO a2 国码）+ `app/admin.py`（/api/stats/regions data 每条附 iso（world=a2 / cn 统一 "CN" / 其余 null），cities 改按 kind 各 Top30 配额——原全局 Top50 会在国内城市多时挤掉境外城市热点）+ `app/static/index.html`（内嵌 WORLD_GEO 世界国家轮廓数据：public domain Natural Earth 系 179 国、a2 键、0.1° 精度、等距圆柱投影 viewBox 1000×500；regionMapWorldHtml 世界视图 + ovRegView/pickCountry；barRow 提升到模块级双视图共用）
- 回归测试 R211（test_r211_regions_world_view：resolve iso 透传 + API iso 字段 / cn 统一 CN / cities 分桶 Top30 截断 + index.html 结构锚点 + WORLD_GEO 内嵌数据可解析）

## [2.2.2] - 2026-12-09

### 新增：数据生命周期（R205，请求日志保留期 log.retention_days + 后台周期清理 + 会话清理接线）
- 动机：`requests` 表无保留期、无清理，随生产流量无限增长（磁盘 + 统计查询成本）；`purge_expired_sessions` 已定义但零调用点（sessions 随登录堆积）
- 现语义：`config/settings.json` 加 `log.retention_days`（缺省 0 = 永久保留 = 历史行为，不配置无感知）；后台 `_lifecycle_loop`（main.py lifespan 挂起，异常不外抛）每小时清一次过期会话、保留期 >0 时 ≤24h 批量清一次超期请求日志（每批 5000 行按 id 顺序删，不误删并发新行，幂等）；设置页「运行信息」加「数据保留」行（仅管理员：输入天数 + 保存，热生效不用重启；`/api/settings/log-retention` 保存，负数/非整数 400、非管理员 403；`/api/settings` 回显 `log_retention_days`）
- 改动面：`app/config.py`（get/set_log_retention_days）+ `app/storage.py`（prune_old_requests 批量删）+ `app/main.py`（_lifecycle_loop + lifespan 接线）+ `app/admin.py`（/api/settings 字段 + 保存端点）+ `app/static/index.html`（数据保留行 + saveRetention）
- 回归测试 R205（test_r205_log_retention_and_session_purge：批量删 3 旧留 2 新 + 幂等、会话过期删/未过期留、保存回显/400/403、非管理员 403、main+index 结构锚点）

### 新增：登录防爆破（R206，源 IP + 邮箱双维度滑动窗口失败计数 + 锁out）
- 动机：`/api/auth/login` 公开入口零防护，密码可无限撞库（admin 全权账号风险）；resend-verify 早有限频，登录没有
- 现语义：登录失败在 meta 表按「源 IP」与「邮箱」两个维度各记一份滑动窗口计数（15min 窗口 10 次 → 锁 30min，常量在 `app/auth.py`）；锁定期内该源一律 429（**正确密码也拒**，剩余分钟数回显）；登录成功清零邮箱维度计数；失败话术统一「邮箱或密码不对」（不泄露账号存在性，与现状一致）；计数 meta 键由 R205 生命周期任务 24h 卫生清理（`purge_meta_prefix`），不无限堆积。源 IP 取 `request.client.host`（反代 + uvicorn proxy headers 场景即 XFF 末位受信值，与日志 client_ip 同口径）
- 改动面：`app/auth.py`（LOGIN_FAIL_* 常量 + lock_remaining/register_failure/clear_failures 三 helper）+ `app/admin.py`（auth_login 守卫 8 行）+ `app/storage.py`（delete_meta + purge_meta_prefix）+ `app/main.py`（生命周期任务挂 meta 清理）
- 回归测试 R206（test_r206_login_bruteforce_guard：双维度计数/达阈值锁/邮箱维度独立于 IP、成功清零、窗口过期重置、API 统一话术（不存在 vs 错密码同文）+ 锁定 429 正确密码也拒、meta 卫生清理只删超龄键、admin/main 结构锚点；finally 清全部测试计数不污染共享会话）

### 撤案：聚合条目动态跟价（原 R207，用户定案不做）
- 原设计：聚合条目可带内联价（entry_prices），命中条目按内联价计费。开发完成后用户定案撤案：
  **聚合模型不设单独价格、也不做「跟价」开关——一律按实际用到的上游平台模型所绑定的价格规则计费**
  （即 v2.1.2 R181 既有语义：平台「价格规则绑定」配在命中的 (平台, 上游模型) 上，failover 切到哪个条目就按哪个条目所属平台模型的绑定规则计费；未绑定 = 免费只统计）。代码/UI/测试已全部回退，R207 编号留空
- 使用口径：给上游平台模型配好价格规则绑定（设置 → 价格规则 → 平台条目绑定）即可，聚合调用自动按命中条目的平台模型价格入账，无需在聚合侧做任何配置

### 性能：租户视角收窄组合索引（R208，idx_req_dkey_ts，sqlite/PG 双侧同建）
- 动机：多租户视角筛选/费用分项走 `WHERE dkey_id IN (…) AND ts 范围`，旧索引只有 (ts) 与 (dkey_id) 单列——收窄查询全 ts 范围扫后逐行过滤，随数据量线性变慢（R205 保留期落地后基数可控，索引该补）
- 现语义：新增 `idx_req_dkey_ts ON requests (dkey_id, ts)`：sqlite 在启动迁移幂等补建（老库/新库都覆盖，同 idx_req_dkey 体例）、PG 在 `pg_base_ddl`（新建库 DDL）+ `PGStore._migrate`（存量库补建）两处同建；全租户路径（不带 dkey 条件）行为不变（仍走 idx_req_ts）
- 改动面：`app/storage.py`（_migrate 一行 DDL）+ `app/db.py`（pg_base_ddl 列表 + _migrate 各一行）
- 回归测试 R208（test_r208_tenant_composite_index：PRAGMA 列序 = (dkey_id, ts)、EXPLAIN QUERY PLAN 收窄查询实测走组合索引、db.py 两处 DDL 结构锚点；PG 活体断言 test_r208_pg_tenant_composite_index 在 opt-in 套件）

### 新增：/api/health 运行容量指标（R209，uptime/在途/连接池/表体量/保留期）
- 动机：OPS §2 容量建议（何时该加机器/加保留期）全靠人工看，缺量化依据
- 现语义：`/api/health` 增 `runtime` 块：`uptime_s`（config.STARTED_AT 基准）/ `in_flight`（Gateway 活计数器：`inflight_guard` 包裹 `relay`/`relay_aggregate` 两入口，单条+聚合同池，完成/异常必归零）/ `pools`（httpx 池容量常量 POOL_MAIN 200·50 与 POOL_PROXY 50·20，从 gateway 常量回显防漂移）/ `requests_rows` + `sessions`（存储层 COUNT）/ `log_retention_days`（与 R205 配置联动，未配保留期时该字段提示容量大头在哪）。健康端点只读，零写副作用
- 改动面：`app/gateway.py`（POOL 常量 + inflight_guard + relay/relay_aggregate 入口包裹，实现体改名 _relay_impl/_relay_aggregate_impl）+ `app/config.py`（STARTED_AT）+ `app/storage.py`（count_requests/count_sessions）+ `app/admin.py`（/api/health runtime 块）
- 回归测试 R209（test_r209_health_runtime_metrics：runtime 六字段齐全、池容量与 gateway 常量一致、requests_rows 与存储层一致、在途数读活计数器（置位回显再还原）、真实中转一次后在途归零 + 假上游收到、gateway 两入口包裹结构锚点）

### 新增：上游平台页 API Key 列直显 key 状态（R210，逐 key 健康徽章）
- 动机：平台页 API Key 列只显脱敏 key，哪个上游 key 正在限流/失效/冷却要进「编辑平台」弹窗才看得到——多 key 平台（如 Agnes 3 key）一眼看不出健康分布
- 现语义：`GET /api/providers` 每行附 `key_status`（registry 分级冷却快照，与 api_keys 下标一一对齐：`cooling / cooldown_left_s / last_status / fail_level / weight`；多租户汇总视图按各租户自己的 reg 取）；前端 API Key 列每个脱敏 key 后渲染小徽章——不冷却 = 绿「正常」（悬停提示最近失败已恢复/无活动冷却）；冷却中 = 401/403 红「失效·剩 N 分钟」、429 橙「限流·剩 N 分钟」、连接失败橙「连接失败·剩 N 分钟」、5xx 橙「上游 5xx·剩 N 分钟」。探测（「测试」probe）与 refreshAll 完成后自动重渲染跟随最新快照；徽章纯只读展示，不参与选 key（选择仍走 next_key 分级冷却逻辑，R190–R192）
- 改动面：`app/admin.py`（GET /providers 行附 key_status，单租户/多租户两路径）+ `app/static/index.html`（keyStatusBadge + API Key 单元格逐 key 渲染）
- 回归测试 R210（test_r210_platform_key_status_badge：p210 双 key 平台 key_status 对齐（2 条 idx 0/1、不冷却）、429 失败 → key 0 cooling=True+last_status=429+剩余时长>0 且 key 1 不受影响、401 → key 1 失效长冷、连击 RELEASE_STREAK 次成功解冷回正常、后端 row["key_status"] 与前端 keyStatusBadge 结构锚点；finally 清测试平台与冷却条目）

## [2.2.1] - 2026-12-07

### 修复：邮件确认链接缺反向代理子路径前缀（R203，base_path 拼接 + mail.base_url 覆盖）
- 动机：生产事故（2026-12-07）：新租户点邮件确认链接 → Cloudflare 502。根因是链接基址取 `request.base_url`（只有 scheme://host/），不带 `base_path`（/llmrelay）——落域名根被 nginx catch-all（`location /`）吞掉；租户手动补前缀后重试成功。全程应用层无异常，属链接生成缺陷
- 现语义：所有邮件链接（确认 / 密码重置 / 控制台地址）基址 = `请求源 + base_path`（子路径前缀自动拼接，反代子目录部署零配置）；可选 `config/settings.json` 的 `mail.base_url` 显式覆盖公网基址（热生效，不用重启；公网域名 vs 内网 Host、https vs http 场景用）；链接 scheme 跟随 `X-Forwarded-Proto`（run.py 已开 uvicorn proxy headers，受信源 IP 由 `RELAY_FORWARDED_ALLOW_IPS` 控制，缺省 127.0.0.1）
- 改动面：`app/auth.py`（新增 email_base_url）+ `app/config.py`（新增 get_mail_base_url）+ `app/admin.py`（4 处调用点：注册 / 确认成功页 / 重发 / 密码重置邮件）+ `.env.example`（RELAY_FORWARDED_ALLOW_IPS 显式成文）+ README 邮件节 / OPS §4 反代 + 回归测试
- 回归测试 R203（test_r203_email_link_base_path_and_override，3 场景：缺省空 base_path 行为不变 / base_path 拼接 / mail.base_url 覆盖含尾斜杠归一）

### 修复：账号表不跟随顶部「账号视角」筛选（R204，筛选后仍显示全部租户账号）
- 根因：顶部账号视角选择器（S.tenant，「看数据」/多选收窄）只被数据类标签（概览/用量/日志/平台）消费；账号管理表恒取 /api/users 全量渲染，收窄视角后仍列全部账号（生产用户 2026-12-07 截图反馈）
- 现语义：账号页在选了具体账号（单选/多选，S.tenant=id 或 "id1,id2"）时只列对应账号，副题变「N / M 个 · 视角 <标签>（顶部选『全部账号（汇总）』看全表）」；缺省「只看我的数据」（S.tenant=""）与「全部账号（汇总）」（S.tenant="all"）保持全量列表（行为不变）；视角筛空 → 说明性空态。视角切换经 refreshAll 重渲染活动标签，即时生效
- 改动面：`app/static/index.html`（renderUsers 过滤 + 副题/空态文案，约 10 行；无后端改动）
- 回归测试 R204（test_r204_users_tab_follows_tenant_filter：index.html 结构断言 5 锚点，同 R202 体例）+ 隔离实例浏览器实测（3 账号收窄 1 个 → 表 1 行 + 副题 1/3；切回「全部账号」→ 3 行）

## [2.2.0] - 2026-12-04

### 新增：PostgreSQL 双后端开关（R196，RELAY_DB_BACKEND=postgres + RELAY_PG_DSN）
- 动机：SQLite 零依赖单文件是部署卖点，但数据量大 / 要并发写 / 为多实例铺路时需要事务数据库；本轮 = 同 schema 双后端可切换，**缺省路径零改动（不配 = 无感知）**，不碰多实例/配置同步/中间件
- 现语义：`RELAY_DB_BACKEND=postgres` + `RELAY_PG_DSN` → PGStore（Store 子类，上层 API 无感）；方言差异收敛 10 处（DDL AUTOINCREMENT→IDENTITY(BY DEFAULT) / PRAGMA table_info→information_schema / INSERT OR REPLACE→ON CONFLICT / round()→numeric 强转回 DOUBLE PRECISION / lastrowid→RETURNING id / 占位符 ?→%s / executemany 在 Cursor / row_factory 双协议 / BYTEA 读回 memoryview→bytes() / 金额保持浮点不迁 NUMERIC）。fail-fast：缺 DSN / 连不上 / SELECT 1 失败 → 启动报错带诊断文案（脱敏 DSN 回显）。psycopg3（纯 Python + 预编译 wheel）惰性 import——sqlite 路径没装它也是零成本
- 改动面：`app/db.py`（新增：PGConn 适配层 / PGStore / pg_base_ddl / open_store 工厂）+ `app/storage.py`（Store.backend 属性 + sqlite 侧 db_info）+ `app/main.py`（Store→open_store）+ `requirements.txt`（psycopg[binary]>=3.1）+ `.env.example`（RELAY_DB_BACKEND/RELAY_PG_DSN/RELAY_DB_MIGRATE）
- 回归测试 R196（hermetic 4 条：缺省后端/未知后端/缺 DSN/缺 psycopg 的 fail-fast 路径恒跑）+ opt-in `RELAY_TEST_PG_DSN` PG 套件（建表最终形态/写读 round-trip/RETURNING id/sessions+meta upsert/totals 冒烟/BYTEA key_mac·key_enc 全链路含验签主路径）——对真实 PostgreSQL 18 全部通过

### 新增：SQLite 归档 → PostgreSQL 一次性迁移（R197，三条件自动 + force 幂等合并）
- 动机：存量部署切 PG 要带历史数据（账号/会话/Key/请求日志/meta）；sessions 一起迁（登录态延续）
- 现语义：backend=postgres 且 PG 侧空（users=0 行）且本地 sqlite 有数据且无 `.migrated` 标记 → 启动时一次性迁移（主键 ON CONFLICT DO NOTHING 幂等 + identity 序列对齐防断号撞号 + requests 大表 executemany 1000/批 + meta 记 `migrated_to_pg_at` + 旁落 `relay.db.migrated` 标记→重启不重迁）；**PG 非空默认跳过**（机器不猜两个数据集怎么合），`RELAY_DB_MIGRATE=force` 才是幂等合并路径。旧 sqlite 文件**永不删**（冷归档）；回滚 = 改回 sqlite 重启（迁移后 PG 新写的数据不在 sqlite 里）
- 回归测试 R197（迁移测试：行数/内容/identity 对齐=新插 id=max+1/meta 标记/幂等重跑；open_store 判定三分支：自动迁+落标记 / 标记在跳过 / PG 非空无 force 跳过）

### 新增：设置页「运行信息」加「数据库」行（R198，R152 运行信息表先例）
- 现语义：`/api/settings` 加 `db` 字段——sqlite 显示「SQLite <版本>」；PG 显示「PostgreSQL <版本> · 脱敏 DSN · SQLite 归档保留 · 迁移于 <时刻>」（密码脱敏只在服务端做，永不出 server）
- 改动面：`admin.py` /api/settings + `index.html` 运行信息表
- 回归测试 R198（hermetic：sqlite db_info 标签断言；PG 侧标签在 opt-in 套件对活实例断言）

### 新增：PG opt-in 回归套件与文档同步（R199，全离线门禁零改动）
- 现语义：`tests/test_db_postgres.py`——未设 `RELAY_TEST_PG_DSN` 时全套 skip（默认门禁保持 hermetic 全离线）；设了则对真实 PG 实例跑。README §9 测试加 opt-in 说明；新增 §11「PostgreSQL（可选）」（开启/迁移口径/compose sidecar 示例/「切 PG ≠ 可多副本」注记）；目录结构加 db.py 行；FAQ「多副本」答案更新（PG 开关已可用、多实例仍待「共享状态表+配置同步」立项）
- 全量 175（hermetic 门禁 169 通过 + 6 条 PG opt-in skip；PG 套件对真实 PostgreSQL 18 十项全过）

### 新增：全量套件 PG 重放（R200，RELAY_TEST_PG_DSN 切换整套测试后端）
- 动机：R196–R197 双后端只有机制层回归（10 条），业务层代码（注册清理、key 加密迁移幂等等）从未在 PG 上跑过；若新增代码写了 sqlite 方言 SQL，默认 sqlite 门禁发现不了
- 现语义：设 `RELAY_TEST_PG_DSN` → conftest 自动建/清 `relay_pgsuite` 库，把整套套件（业务 165 + 机制 10）切到 PGStore 重放；未设 = hermetic sqlite 零变化；设了但 PG 连不上 → 启动显式报错（不静默降级）
- 重放暴露并修复：`PGConn` 游标适配 `_PGCursor`（非 SELECT 的 fetchone/fetchall 对齐 sqlite 语义返回 None/[]、迭代/上下文透传——修复前「同邮箱重注册」清理路径在 PG 下 500）；测试 r102 的 `lastrowid` 改按 label 回查（后端无关）
- 回归：hermetic 门禁 169 过 + 6 skip（零回归）；PG 重放 **175/175 全过**（对真实 PostgreSQL 18）
- README §9 测试节同步；手工切换操作见 `docs/OPS.md` §5.1

### 文档：运维手册合并（R201，docs/OPS.md 单一入口）
- 动机：`DEPLOY.md`（部署/容量/反代/主密钥）与 `docs/pg-cutover-runbook.md`（PG 切换）各自为政且与 README 重叠，内容漂移风险；运维需要一份「服务器配置建议 / 部署 / 迁移 / 使用」单一权威源
- 改动面：新增 `docs/OPS.md`（8 章：环境拓扑 / 服务器配置建议（容量）/ 部署（compose·WSL·systemd）/ 反向代理 / 数据库运维与迁移（含存量切换六步 + 验证清单）/ 主密钥铁律 / 日常维护（自检·备份·升级·GeoIP）/ 故障 runbook 表）；**删除** `DEPLOY.md` 与 `docs/pg-cutover-runbook.md`（内容全量并入）；README/ARCHITECTURE/CONTRIBUTING/app.geoip 引用改指 `docs/OPS.md`
- 打包联动：`make_release.sh` 文档清单 `DEPLOY.md` → `docs/OPS.md`（staging 建 docs/ 子目录）；全仓脱敏审计——docs 中 DSN/鉴权头示例一律占位符（`<PG 密码>` / `<你的 API Key>`），tracked 文件零真实凭证（WSL 侧 `/opt/pgsql/.env`、`start-pg.bat` 均宿主机侧且 gitignore 不入库）
- 纯文档 + 打包清单，无代码行为变化；门禁不变（R200：hermetic 169 过+6 skip；PG 重放 175/175）

### 新增：compose 内置 PG sidecar 编排 + WSL 本地验证 PG 入 OPS（R202）
- `docker-compose.yaml` 增 `postgres` 服务（`with-postgres` profile，postgres:18、不发布端口、`./pgdata` bind、healthcheck；应用侧 `RELAY_DB_BACKEND`/`RELAY_PG_DSN` 透传 + `depends_on`（profile 未启用时自动忽略，缺省 sqlite 路径零影响；生产 compose v2.27 语义））
- `.env.example` 增 `RELAY_PG_PASSWORD`；README §11 compose 示例改内置 sidecar 流程（镜像 16→18、profile + .env 三行）
- `docs/OPS.md` 增 §5.4「WSL 本地验证 PG（relay-pg，仅本地开发/验证）」（搭建/日常/库约定/恢复；与生产 sidecar 明确分界）+ §3.1 sidecar 段 + §8 runbook 增生产 PG 行
- 回归：`test_r202_compose_pg_sidecar`（compose/.env 结构断言，零新依赖）


## [2.1.4] - 2026-11-29

### 变更：「每日费用」维度跟随「聚合明细」下拉（R194，维度去重联动）
- 动机：用量统计页「聚合明细」与「每日费用」各有一个分组下拉——同一页两处设维度、语义重叠；费用曲线跟着明细维度走更直观
- 现语义：「每日费用」曲线分组 = 「聚合明细」当前维度（按平台/平台+模型/模型/API Key/下游 key/账号 一一映射；「按模型」= 裸模型名 `model_only`，`cost_series` 新增该组）；「按天/按下游协议」不适用费用（费用本身按天）→ 回落合计并在面板标题注明；「每日费用」自带下拉移除
- 改动面：`storage.cost_series`（`model_only` 组 expr=`model`，未知组回落平台的行为不变）+ `index.html`（`renderUsage` 由 `S.usageGroup` 派生 costGroup、`uCostGroup` 下拉移除、面板标题显示当前维度；`S.costGroup` 状态删除）
- 回归测试 R194（`cost_series` `model_only` 裸模型名 + 与 `model` 组结构一致）；前端 `node --check` + 隔离实例浏览器实测（切聚合明细下拉 → 每日费用图例/分组跟随、无独立下拉）；全量 164 通过

### 变更：用量统计页日历区间筛选（R195，参考日志页日历控件、精确到日）
- 动机：用量统计页只有「近 N 天」滚动窗口（uDays 下拉），无法查任意历史区间；日志页已有日历 from/to 体例，用量页对齐（日级即可）
- 现语义：「用量统计」面板头部在 uDays 旁加「开始/结束」两个 `type=date` 日历（同日志页布局体例）；选定自定义区间后全页区间数据（KPI/费用分项等式/聚合明细/每日曲线/错误摘要/CSV 导出）都跟随该区间，uDays 置灰、点「近 N 天」或「清除区间」回滚动窗口；区间跨度 ≤365 天（超限自动钳结束日并提示），起止倒挂显示警示且不产生数据
- 改动面：`storage` 新增 `_range_bounds`/`_bucket_days`（from 优先于 days 作下界、to 加闭上界；纯日期边界体例复用日志 `_ts_boundary`：from 当天 00:00:00 起、to 当天 23:59:59 止两端含；series/cost/latency 桶序锚点由 now 改锚 from 日）；`summary/series/cost_series/period/latency_series/mix/top_errors/export_csv` 8 个查询方法 + `/api/stats/{summary,series,cost,period,latency,mix,errors,export.csv}` 8 个端点加 `from`/`to` 参数（缺省行为与 `days` 完全不变）；导出 CSV 自定义区间时文件名带区间（`relay-usage-{from}_to_{to}.csv`）；前端 `renderUsage` 全 fetch 走 `usagePeriodQS()`（自定义 `from=&to=` 优先，否则 `days=N`）
- 回归测试 R195（独立账号 tenant 视角：两端含边界直证 00:00:00/23:59:59 行都计入、只有 from/只有 to/倒挂空集、桶序锚 from、summary/mix/errors 带区间、导出文件名）；前端 `node --check` + 隔离实例浏览器实测（日历切换 → KPI/曲线/桶序跟随、uDays 互斥、倒挂警示、365 钳制）；全量 165 通过

## [2.1.3] - 2026-11-28

### 修复：视频任务状态查询落请求日志（R189，生产反馈）
- 根因：v2.0.0 早期决定「查询是高频轮询：成功/上游错误不写请求日志（避免刷屏）」——`GET /v1/videos` 只有本地校验 4xx 落日志，用户生成视频任务后通过查询接口拿到产物链接，日志页完全无记录（生产反馈 2026-11-28：agnes-video-2.5-flash 生成 → GET 查到 completed + url → 日志无此行）
- 现语义：成功查询落 ok 行——`output_info` 捕获任务状态/进度/产物链接（扁平 Agnes 式顶层 `id/status/progress/url` 与嵌套 `content[].url`/`data[].url` 两种形态都取到，非 JSON 响应回落记 bytes/ct）；上游错误落 error 行（含上游原始报错文本，客户端照透 4xx/502），与生成端点记法对称；「高频轮询不落日志」废止，量大用日志页时间范围/平台筛选控制；状态查询为只读、不产生费用（行 cost=0）
- 顺带修复：非 JSON 200 响应路径引用了未导入的 `Response`（潜伏 500，该分支此前无测试覆盖）
- 回归测试 R189（场景清单：成功查询 ok 行 + output_info 含产物链接/进度、上游 404 error 行含原始报错、非 JSON 200 ok 行回落 bytes/ct、嵌套 content[].url 捕获），R139 断言同步为新语义；全量 160 通过

### 变更：日志详情弹窗渲染视频产物链接
- 生成任务行 `output_info` 带 `url`（如视频状态查询 ok 行）时，详情弹窗渲染可点击「产物链接」（新窗口打开、`target=_blank rel=noopener`）；无链接的任务创建行保持旧文案（产物在上游任务侧轮询/查询）

### 变更：上游 key 冷却按错误分级（R190，资源受限生产；60s 一刀切两头错配）
- 根因：`registry.report` 对**任何**失败一律写 60s 平冷——401/403（key 真失效）60s 太短，死 key 每分钟复活、每轮请求都浪费一个 key 预算 + 一次往返去撞它；429 不解析 `retry-after`、同 key 0.5s/1s 快重试对分钟级配额几乎必再败；5xx/连接失败固定 60s，上游真挂掉时空转
- 现语义（`_cd_duration` 分级 + `report` 签名加 `http_status`/`retry_after`）：401/403 → 长冷 30min（别再每轮偷流量）；429 → 取 `min(retry-after, 10s)`（无则 60s），且 retry-after>2s 时跳过同 key 快重试直接换 key；5xx/连接失败 → 指数退避 60s→120s→…封顶 10min；其他 4xx（参数/资源）不冷却（key 没坏）；成功需**连续成功 2 次**才彻底解冷（防刚解冷就被限流→再冷却的震荡）
- 改动面：`registry.report/next_key/_cd_duration` + `gateway.send/send_get` 主失败分支（传 status + 在 aclose 前抓 retry-after）；顺带 `_send_multipart` 连接错走同套指数退避；聚合条目冷却（`report_aggregate`）保持 60s 不动
- 回归测试 R190（场景：`_cd_duration` 各错误码定档 / 401 长冷区间 / 429+retry-after=3→~3s / 429 无 RA→60s / 5xx 指数 level 递增 / 404 不冷却 / 成功连击 2 次才解冷），全量 163 通过

### 新增：上游 key 加权轮询（R191，配额分流：高配额 key 多吃流量）
- 动机：多 key 配额不均时想按比例分流（高配额 key 多、免费/低配额 key 少），纯轮换做不到；加权只在「未冷却 key」里生效、与 R190 冷却分级正交
- 配置面：**零新增面板**——编辑平台弹窗 key textarea 每行支持可选行尾 `:N`（`sk-…:3` = 3 倍流量），存成与 `api_keys` 下标对齐的 `key_weights`（缺省/短位=1）；**全权重 1 = 今天行为，零回归**；权重非密文、不加密
- 选择算法（`registry.next_key` 虚拟节点法）：每 key 按权重铺 N 个槽位（单 key 上限 64 防拖爆）、RR 走过槽位并在冷却 key 上跳过 → 分布精确按比例、冷却出池自动重归一；实测 3:1:1 → 60/20/20
- 持久化：`Upstream.key_weights` 字段 + `model_post_init` 去重对齐 + admin 保存掩码合并时权重随行带走（改权重要在掩码行加 `:N`、未加保留旧权重）+ 加密落盘路径不丢权重
- 回归测试 R191（场景：3:1:1 分布 60/20/20 / 全权重缺省=纯轮换且相邻不重复 / 401 冷却的高权重 key 出池后剩余 1:1 重归一），全量 163 通过

### 新增：上游 key 健康可见性（R192，排障一眼看出死 key / 被限流 key）
- 动机：`key_status` 原先只暴露 cooling + 剩余秒数，用户看不出某 key 是 401 长期失效、429 被限流还是连接失败
- 现语义：`registry.key_status` 每 key 追加 `last_status`（最近一次失败码，-1=连接失败/超时）/ `fail_level`（指数退避级）/ `weight`，经既有 `/api/health` 暴露；「编辑平台」弹窗 key 框下方逐 key 渲染「Key #N · 权重 · 正常 / 冷却中 Ns / 最近失败 401·429·5xx / 连接失败」（绿/黄/红）
- 回归测试 R192（场景：key_status 暴露 last_status/weight/fail_level / 429 冷却中 / 连接失败 last_status=-1 fail_level=1；平台保存 key_weights=[3,1] 走 admin→upsert→加密落盘→热载整链往返 GET 回显 [3,1]），全量 163 通过

### 变更：编辑平台 key 配置改为「每行 key + 权重输入 + 最近状态」独立行（R193，UI 易用性；替代 `:N` 后缀语法）
- 动机：R191 的权重靠 key textarea 行尾 `:N` 后缀、R192 的状态堆在框下方——要记后缀语法、状态离 key 远，配 key 时不直观。改为**每个 key 一行**：`[key 输入框] [权重数字输入框] [最近状态] [✕删除]` + 「＋添加 key」，权重和状态直接在该 key 旁边
- 现语义：权重改由每行独立数字输入框（缺省 1、越大流量越多）显式填写，**不再解析行尾 `:N`**（后端 `:N` 解析保留为兼容，UI 不再暴露）；已保存 key 仍显示掩码、保持原样不动旧 key、删某行才移除该 key（掩码合并不变）；每行状态 = 该 key 最近健康（正常 / 冷却中 Ns / 最近失败 401·429·5xx·连接失败，绿/黄/红），开弹窗时按保存顺序对齐 `key_status`、新增行显示「未保存」
- 改动面：纯前端 `app/static/index.html`——`editProvider` 建 `S.editKeyRows`（key+weight+status+isNew）、弹窗 key 块换成 `#f_keys_rows` 容器 + 添加按钮、新增 `renderKeyRows/addKeyRow/delKeyRow/_keyStatusHtml`（oninput 只写 state 不重渲染保焦点）、`saveProvider` 从 `S.editKeyRows` 收集 `api_keys`+`key_weights`（替代 `:N` 解析块）；后端零改动
- 验证：`node --check` 过；隔离实例浏览器实测（打开弹窗逐行渲染 key+权重框+状态、添加/删除行、改权重保存 `key_weights` 整链往返）；全量 163 通过（R193 为纯前端，后端门禁不变）

## [2.1.2] - 2026-11-26

### 修复：视频任务状态查询参数镜像兼容（R180，生产反馈）
- GET `/v1/videos` 查询参数转发自动补两类镜像参数：传 `task_id` 缺 `video_id` → 补 `video_id` 镜像（Agnes /agnesapi 要求 video_id，只传 task_id 报「video_id is required」）；传 `model_name` 别名缺 `model` → 补 `model` 镜像（Agnes 只认 `model`，忽略 `model_name` → 「task not found」）。两参数都传则不重复镜像（已有参数优先）；上游一般忽略多余参数，OpenAI 式上游不受影响
- 设置页「客户端接入示例」视频查询 curl 由 `task_id` 改为 `video_id`，并标注镜像规则（task_id / video_id 传哪个都行）
- 活体验证：生产 Agnes `?model=...&video_id=task_...` 返回 200 任务 JSON（status=completed、含 mp4 URL）；回归测试 R180（task_id→video_id / model_name→model / 不重复镜像 三组断言）

### 新增：价格规则（R181，「每个模型配价格太麻烦」反馈；租户隔离）
- 租户可在设置页维护**价格规则**（规则名 × 5 价格字段 CRUD，`GET/POST /api/pricing-rules`，全量覆盖体例同 /api/pricing）；各租户独立一套（规则存租户自己的 upstreams.json `_kind=pricing_rules` 标记行，热加载 5s 生效）
- 「编辑平台」弹窗每个模型行从 5 个价格输入改为**单一「价格规则」下拉**：选择结果存平台 `extra.model_pricing_rule`（{上游模型: 规则名}）随平台表单保存
- 计费口径切换：记账按实际命中 (平台, 上游模型) 的绑定解析规则价；**未绑定模型 = 免费只统计**；聚合模型展开到实际命中条目自动跟价；生成类端点（视频/TTS/转写/embedding）record 的 model kw 是客户端别名，解析时自动归一到真上游模型名再查绑定
- 严格校验：平台保存的绑定指向不存在的规则 → 400（防悬空绑定静默变免费）；绑定模型键不在本平台已登记模型 → 随保存静默剔除（R150 model_kind 体例）；删规则时各平台悬空绑定自动清理（响应 `stripped` 回显「平台/模型」）
- **旧按模型价格表废弃**：首次加载遇「有旧表且无规则」自动一次性迁移（条目键 → 同名规则 + resolve 出 (平台, 上游模型) 写绑定；解析不了的条目跳过告警；旧表标记行删除）；`/api/pricing` 端点保留但不再驱动计费
- 回归测试：R153 迁规则语义（计费/校验/400 形态）+ R181 新测试（绑定计费、未绑定免费、删规则清悬空、旧表自动迁移只触发一次）；R154/R155/R176 经升级后的 `_set_pricing` helper 原样通过；全量 150 通过

### 新增：价格规则前端（R182，R181 的配置面）
- 设置页「模型费用」面板改「**价格规则**」面板：规则行 = 规则名（自由命名）× 5 价格字段，`+ 添加规则/保存规则` 走 `/api/pricing-rules` 整表覆盖；删规则保存时后端自动清理各平台悬空绑定，toast 回显「已自动清理失效绑定 平台/模型…」。汇总视角只读体例同旧价格面板
- 「编辑平台」弹窗模型行：**5 个行内价格输入收敛为单列「价格规则」下拉**（表头 6 列：模型名/模型类型/别名/思考模式/价格规则/关闭写法；下拉选项 = 当前租户规则名 + 「— 无规则（免费） —」，与表头列宽 150px 1:1）；选择随平台保存写入 `extra.model_pricing_rule`（仅当前模型清单内的非空绑定；删模型行即删对应绑定键）
- 悬空规则引用保存平台 → 400「价格规则不存在：X（…重选现有规则或先新建规则）」，保存失败 toast 不撤弹窗可修正
- 门禁：node --check + 全量 150 通过；隔离实例浏览器实测（规则面板 CRUD、弹窗下拉选项随租户规则、选择保存落 `extra.model_pricing_rule`、删规则自动清绑定、400 文案、宽视口几何：表头/下拉同宽 150px、行控件单排）
- 修正（用户 8800 截图反馈）：① 表头「价格规则」列与行内下拉错位——表头尾部块（价格规则+关闭写法）加 `margin-left:auto` 右推，与行内 `.mprs{margin-left:auto}+.mrf` 尾部块镜像，任意视口 Δx=0（实测 1600px：两者 x=1115 同线）；② 从「上游平台」tab 直接开弹窗时规则下拉选项为空（规则清单只在设置页渲染时填充，已存绑定被 select 静默丢成「无规则」）——`editProvider` 开弹窗时自拉 `/api/pricing-rules` 填充选项，绑定预填不再依赖访问过设置页
- 修正（用户 8800 截图反馈续）：**思考模式列挪到关闭写法列正前面**（列序 = 模型名/模型类型/别名/价格规则/思考模式/关闭写法；思考模式与关闭写法紧邻——「关闭」时才出现的实发字段选择器跟着它出现）；弹窗排版优化：`label max-width 1100→940`（< 模型行固有宽 ~948，弹窗 fit-content 收窄到 994px，标签不再顶宽、行尾块与表头零空隙，三列表头/控件 Δx 实测全 0）；「模型级设置」说明段同步新列序与价格规则文案（旧文还写着「4 个价格列」）

### 新增：max_tokens 转发前钳制到平台输出上限（R183，生产事故：上下文缓存被 400 打回 65.5k）
- 平台 `extra.model_max_output_tokens`（模型名 -> 正整数，支持 `'*'` 通配，别名继承目标模型上限；R148 `model_context_length` 体例）：转发上游前把客户端 `max_tokens` / `max_completion_tokens` 钳到上限（`==` 放行、低于不动、未配置零行为变化）
- 事故链：Hermes 把 `max_tokens` 设成上下文窗口 524288，上游 agnes 输出上限 65536 → 400 `max_tokens exceeds the limit of 65536`；Hermes overflow recovery 把报错里的 limit 误当上下文窗口写回本地 `context_length_cache.yaml`（512k 掉到 65.5k，需开新会话才重新解析）。relay 侧钳制后 400 不再发生，根治误解析触发条件
- 配置示例（agnes 平台）：`"extra": {"model_max_output_tokens": {"*": 65536}}` 或按模型名 `"agnes-3.0-flash": 65536`
- 回归测试 R183 四组：精确模型名钳制（524288→65536，假上游超限真 400）、别名继承、低于上限不动 + `max_completion_tokens` 新键同钳、`'*'` 通配 + 数字字符串值、未配置对照（400 透传不变）、anthropic 系上游转换体同钳；全量 154 通过

### 新增：relay_reasoning 单请求思考档位覆盖（R184，「平台默认关思考但这一次想开」）
- 请求体新键 `relay_reasoning`（OpenAI 系词汇 none/minimal/low/medium/high/max + off，非法值 400 带合法值清单）：客户端单请求覆盖模型级思考策略——平台默认 auto/off 但这一次想开思考（或临时加码到 high/max），不必改平台配置
- 该键是 relay 专用载体：发上游前剥掉（官方 OpenAI 收未知键直接 400）；off 写平台「关思考」字段（OpenAI 系 reasoning_effort=none）、max 在第三方 OpenAI 兼容端点降级 high（线边界）；思考档请求顺带触发 GBN 默认启用（见 R188）
- 回归测试 R184：非法值 400、high 覆盖（上游收 reasoning_effort=high 且载体被剥）、max 降级 high、off 写关闭字段；全量 159 通过

### 新增：GBN 窗口重传（R185-R188，上游流截断/空闲不再直接把断流漏给客户端）
- 流式请求 `extra.gbn`（true/false，缺省=仅思考档启用：policy 不在 auto/off，含 relay_reasoning 覆盖后）：上游流中断 / 缺终止事件 / 空闲超时（`extra.stream_idle_timeout`，缺省 90s）→ 整包重发，窗口（`extra.gbn_window` 1-5，缺省 3）内取成功的一次才转发；耗尽发 SSE 错误帧「上游流未正常结束（缺终止事件）（GBN 窗口 N 次重传后仍未成功）」，请求记账仅一次（成功 ok / 失败 error）
- 语义分界：GBN 请求整包缓冲非实时（成功前不转发任何帧）；普通对话保持实时透传零行为变化（R188 对照：普通流截断也 1 命中零重传、无 GBN 帧）
- 回归测试 R185-R188（假上游 m-trunc1/m-trunca/m-idle1 三档：仅首次截断 / 永远截断 / 首次挂 30s）：截断重传恢复（窗口 3，2 命中、完整流含 ' fake'、ok 日志）、窗口耗尽（窗口 2，错误帧 + 2 命中、error 日志）、空闲超时重传（timeout 1.5s，2 命中、elapsed<15s、ok 日志）、默认仅思考档（普通 1 命中无 GBN 帧；relay_reasoning=high 自动 GBN 默认窗口 3 → 3 命中 + 错误帧）；全量 159 通过

## [2.1.1] - 2026-11-24

### 功能：非文本模型按量计费（R176 价格表新增 second_fee 元/秒）
- 价格条目新增第 5 个价格字段 `second_fee`（单价 元/秒，0=关闭）：视频生成按请求体 `seconds` 计量、音频转写按上游响应 `usage` 时长计量（`duration_seconds`/`audio_duration`/`duration`/`seconds` 择优，缺=0 秒走请求费兜底）；计量秒数与来源落日志新列 `usage_detail`（JSON：`{"seconds": N, "src": "request"|"response"}`），旧库自动补列不迁移
- 其余非文本计费全部复用既有字段，零新增：图片按次 = 请求费（元/次）、TTS 按字数 = 输入费（元/1K 输入 token，TTS 输入文本计入 `prompt_tokens`，平台「元/千字符」价可换算后填入）
- 计费公式扩展为 5 分项：cost = 请求费 + 输入 + 缓存命中 + 输出 + 秒费(=seconds×second_fee)；分项先取 6 位小数再求和，恒等式「5 分项合计 == 总费用」保持（费用曲线/区间统计新增 cost_second 分项线）
- 透传生成端点的计费键从上游裸模型名改回**客户端请求的模型名**（与 chat 流价格配置口径一致：价格表按「平台/模型」全名或别名配置即可命中）
- 回归测试 R176（视频 10s×0.5=5 元 / 转写 30s×0.1=3 元 / TTS 输入费 / 图片请求费 / period 与费用曲线 cost_second 分项），全量 147 通过
- 顺修：R172/R175 回归样本「今日 0 点前 1 小时」在一天最后一小时（23 点档）跑测试时落出滚动 24h 窗口必挂——改取「滚动 24h 起点与今日 0 点」判别带中点，时段无关

### 功能：非文本按量计费的前端维护入口（R177）
- 设置页「模型费用」表 +1 列「秒费 元/秒」：价格行 5 个价格输入（请求费/输入费/缓存命中费/输出费/秒费），负数校验与整表覆盖保存同口径；面板脚注补非文本计费说明（视频/转写=秒费×时长，图片=请求费，TTS=输入费）
- 「编辑平台」弹窗每模型行内价格输入 4 → 5（表头 +「秒费 ¥/秒」列，随平台保存合并提交，旧条目自动回填）
- 费用分项等式（概览「当天费用」+ 用量统计「区间费用」）+1 张「秒费」卡：请求费 + 输入 + 输出 + 缓存命中 + 秒费 = 总费用（5 分项，后端 period 已回传 cost_second）
- 「费用构成」堆叠图 +1 条「秒费」分项线（cost_second，图例可点选过滤；零值分项不显图例项）
- 隔离实例实测（8800 同款前端）：价格表保存 0.5 元/秒往返落库、弹窗行内 5 输入单行几何（top 同值、sheet 1236px）、等式 0.3+0+0+0+5=5.3 精确、堆叠图「秒费」图例与条形渲染；node --check + 全量 147 通过

### 修复：geoip v4-mapped 地址误判（R178）
- `geoip.resolve()` 对 v4-mapped IPv6 地址（`::ffff:a.b.c.d`，NAT64/双栈反代透传常见）原先按 v6 原文查 mmdb，会命中错误段（实测 `::ffff:1.2.3.4` 被判成「澳大利亚」）；现先转回纯 v4 再走 v4 通道（IP2Region xdb 优先、mmdb 兜底）；转回后落私有段（如 `::ffff:10.1.2.3`）归「局域网/代理出口」；普通 v6（非 mapped）不受影响
- 回归测试 R178（FakeReader 断言查询文本先转 v4 + mapped 私有段 local + 普通 v6 原样查），全量 148 通过
- 说明（非代码改动）：GeoLite2-City.mmdb 本身支持 IPv6 但**国内 v6 省市数据稀疏**——多数国内运营商 v6 段只到国家级（走「中国大陆（未解析到省）」兜底桶，广州等个别段可到城市）；IP2Region.xdb 为纯 v4 库。要国内 v6 到省市需换更全的数据源（如 iPip.NET 的 v6 库，mmdb 格式可直接替换 `RELAY_GEOIP_DB` 文件、零代码改动；MaxMind 付费 GeoIP2-City 同理）

### 功能：v6 地域定位接入 GeoCN 大陆高精度库（R179）
- 新增可选第二数据源 `data/GeoCN.mmdb`（ljxi/GeoCN 开源大陆高精度库，v4+v6 精确到区县；可用 `RELAY_GEOIP_CN_DB` 覆盖路径）：**v6 命中大陆段时第一查**，`division_code`（6 位行政区划码）前 2 位映射 31 省 → 省级定位；城市/坐标仍由全局 GeoLite2 补充（城市热点不回归）；未命中/缺库/损坏静默回旧管线，**文件不存在时行为与之前完全一致**
- 分工：国内 v6 定位从「中国大陆（未解析到省）」兜底桶升级为省级（如 2408:845a→广东、2409:891e→上海，探针实测）；v4 通道不动（IP2Region xdb 已把国内 v4 到城市，CN 库只服务 v6）；境外定位与城市热点仍由 GeoLite2 负责（**GeoLite2-City.mmdb 不可删除**）
- 合规：GeoCN 仓库无 LICENSE 声明 → **仅自用部署（data/ 本就 gitignore，不进 release 包），不随开源包分发**
- 回归测试 R179（FakeCN/FakeReader：v6 命中出省 + 城市补充、境外 v6 落旧管线、v4 不查 CN 库、CN 缺失等价 R179 前），全量 149 通过
- 部署：`data/GeoCN.mmdb` 放 8800 与生产 `data/` 各一份（9MB，GitHub Release 直接下载），重启进程生效

## [2.1.0] - 2026-11-23

### 功能：模型调用费用配置与计费（价格按模型，成功调用按量计费）
- 新增租户级「模型费用」配置：每模型 4 个价格项（请求费 元/次、输入费 元/1K token、缓存命中费 元/1K token、输出费 元/1K token），单位元；配置走上游配置面 `_kind: "pricing"` 标记行，Registry 热加载即时生效；未配置的模型 0 元只统计不收费
- 计费口径：仅「成功」（status ok / aborted）调用计费，失败 0 元；公式 = 请求费 + max(0, 输入−缓存命中)/1000×输入费 + 缓存命中/1000×缓存命中费 + 输出/1000×输出费，各分项先四舍六入到 6 位小数再求和（分项和恒等于总额，图表堆叠无浮点缝）
- 计费发生在网关 record()：每条请求日志落 5 个费用列（cost / cost_req / cost_input / cost_cache / cost_output），历史日志无费用列自动 NULL 不追溯
- 管理面：`GET/POST /api/pricing`（整表覆盖 + 模型名必须在本账号当前上游配置内校验）；设置页新增「模型费用」面板（单账号视角可编辑，汇总视角只读；价格行带模型 datalist 联想 + 删除）
- 回归测试 R153（价格配置持久化/热加载/计费公式/分项和恒等），全量 142 通过

### 改动：「编辑平台」弹窗内联设置模型价格（加宽弹窗，免切页配 JSON）
- 生产反馈：价格此前只能去「设置 → 模型费用」面板或手改 JSON；现「编辑/新增平台」弹窗每个模型行下直接给 4 个价格输入（请求费 ¥/次、输入费 ¥/1K、缓存命中 ¥/1K、输出费 ¥/1K，留空/0 = 免费只统计），点「保存」时随平台一并提交
- 弹窗加宽（平台弹窗专属 .wide，980px；其他弹窗不变）；开弹窗自动回填该平台已有价格（键 = 平台/模型全名）
- 提交语义 = 合并覆盖：保留其他平台/聚合的条目，本平台命名空间按当前行内输入重写；弹窗里删掉的模型其价格条目自动清掉（模型已不在上游配置，后端严格校验会 400，必须随删随清）；价格保存失败不撤平台、保留弹窗让用户修正（toast 点名坏条目）
- 回归测试 R156（陈旧条目 400 点名 / 合并清删模型条目 / 跨平台条目保留 / 全零条目剥离），全量 142 通过

### 改动：「编辑平台」弹窗排版（加宽 + 首排 4 字段 + 价格行对齐 + 删除钮左移）
- 生产反馈：R156 后弹窗仍偏窄、模型行控件拥挤。现：平台弹窗加宽到 1200px（.wide 专属，其他弹窗不变）；首排「平台 id / 显示名 / 协议类型 / 超时」四字段一行（.split.four，窄屏自动回落单列）；Base URL、出口代理、API Key 保持各自整行（出口代理仍在 Base URL 下方）
- 模型行重排：删除钮 × 移到模型名左边（grid 两列：左 × | 右 mbody）；价格 4 输入（请求费/输入费/缓存命中费/输出费）与模型名左对齐成排（mbody 第二行）；行内事件（类型/别名/思考/价格）选择器不变
- 纯前端排版（单文件 index.html），无接口/数据变化；门禁 = 内联 JS `node --check` + 隔离实例浏览器几何断言（首排 4 标签同顶 / × 在模型名左侧 / 价格行与模型名同 x 且 4 输入同排 / 出口代理在 Base URL 下方 / 保存成功与失败路径），全量 142 通过

### 改动：「编辑平台」弹窗双列布局（API Key 居左、Base URL/出口代理居右 + 价格与模型名同一排）
- 生产反馈：R157 后 Base URL / 出口代理仍各占整行，模型区被挤到下面；且价格输入在模型名第二行，整行偏高。现：弹窗中部改双列（.provcols，平台弹窗专属，窄视口 <1100px 自动回落单列）——左列 = API Key（保持原位置，一行一个多 key 轮换），右列 = Base URL 在上、出口代理在其正下方；模型添加区 + 模型级设置行回到双列块下方整宽
- 模型行改单排：× | 模型名 | 类型 | 别名 | 思考 | 关闭写法（选关闭才出现）| 4 个价格输入（请求费/输入费/缓存命中/输出费，标签在上输入在下的紧凑单元）全部同一排；别名输入限宽 160px（不再被 flex 拉到 230+），价格块 margin-left:auto 贴行右缘（与弹窗右内边距齐平）
- 双列细节对齐：左右列等宽（50/50，此前 7:3 左宽右窄）；两列 label 统一按两行高度（min-height 34px，窄屏回落复位），Base URL 标签折行时输入框顶边仍与左列 API Key 顶边水平对齐；价格标签在输入框上方水平居中（.mpr align-items:center）
- 纯前端排版（单文件 index.html），无接口/数据变化；门禁 = 内联 JS `node --check` + 隔离实例浏览器宽视口（1600）几何断言（双列 568:568 / keys 与 base 输入框顶边差 0 / 价格标签居中偏移 0 / 价格块右缘与 f_extra 右缘齐平 / 别名 160 / 首排 4 字段同顶 / 模型行无横向溢出 / 窄视口 1000 回落单列 + label min-height 复位）+ 价格 round-trip 回填，全量 142 通过

### 改动：「编辑平台」弹窗列宽与模型列表表头（R159：各列适配宽度 + sticky 列头 + × 居中 + 长模型名放宽）
- 生产反馈（截图圈注）：① 首排 4 字段 / API Key / 模型添加下拉「太宽」铺满整行；② 模型行 × 删除钮与模型名不水平居中；③ 长模型名（带 vendor 前缀）被截断；④ 价格 4 个标签要挪到列表第一排做列头，且不随模型列表纵向滚动
- 首排 4 字段改按内容适配（240/260/240/100px，不铺满）；双列左列 API Key 收窄 320px、右列 Base URL/出口代理自适应加宽；模型添加下拉限宽 360px（不再 flex 拉满）
- 模型列表新增第一排 sticky 表头（.mhead：模型名/模型类型/别名/思考模式/关闭写法 + 4 价格列标签，position:sticky 钉在 240px 滚动区顶部，列表滚动不随动，底边 1px 分隔线）；行内价格只留 4 个输入，标签全部收进表头；表头与各行列宽 1:1（同 30px 首列栅格 + 同套列宽），7 列 x 坐标逐列断言对齐
- × 删除钮改与模型名水平居中（行栅格 align-items:center，30px 首列定宽）；「关闭写法」列改 visibility 占位（选「关闭」才显示，未选时保留列宽不断列）
- 模型名列放宽（flex 280–440px，配合类型 96/思考 104/关闭写法 64/别名 96/价格 72 列压缩）：常规 vendor 前缀名（≤45 字符）完整显示，超长名仍省略 + title 提示
- 纯前端排版（单文件 index.html），无接口/数据变化；门禁 = 内联 JS `node --check` + 隔离实例浏览器宽视口（1600）几何断言（首排 4 列 240/260/240/100 / 双列 320:816 / 添加下拉 360 / 表头 7 列与行控件 x 坐标全部一致 / × 中线 = 模型名中线 / 列表 scrollTop=300 时表头 top 不变 / 10 模型列表可滚动且无横向溢出），全量 142 通过

### 改动：「编辑平台」弹窗宽度自适应 + API Key 底部对齐 + 「关闭写法」移到最后一列（R160）
- 生产反馈（截图圈注）：① 弹窗整体宽度应由元素内容决定，不再用固定 1200 反向约束元素；② API Key 上下间距太短，底部要对齐「出口代理」底部；③ 「关闭写法」列保留但移到最后一列；④「高级配置 JSON」框太矮
- 弹窗宽度改 `width:fit-content`（上限 min(1500px, 视口−48)）：宽度随模型行等真实宽元素自适应（常规 ≈1156px，1200 固定宽时代右侧 ~300px 空白消除）；长说明标签限宽 600px，避免单行 max-content 把 fit-content 顶满视口
- 中部双列改 stretch 等高：API Key 字段拉满列高（textarea 弹性伸展，含「已保存 key 掩码」说明行），字段块底部与右列「出口代理」输入框底部逐像素对齐（实测 360=360 / 458=458）；右列 Base URL/出口代理输入框定宽 640px（fit-content 下 input intrinsic 宽不足，窄屏回落 100%）
- 「关闭写法」列保留（思考=关闭时手选实发字段，默认自动解析）并移到最后一列（4 个价格列之后）：表头「关闭写法」与行内 mrf 下拉同 64px 列宽 1:1；syncRowField 改 visibility 占位（隐藏也占列宽，各行该列纵向对齐）；collectModelReasoning 对 mrf 缺失 null-safe 回落 field=auto，保存/回填往返实测通过
- 「高级配置 JSON」框 rows 3→5（上下留白放宽）；模型名列 flex 240–360px（fit-content 弹窗下 440 上限会让弹窗过宽）
- 修复（用户截图反馈）：短名平台（如 agnes）弹窗固有宽会随模型名文字宽度缩到 ~960px，行内 4 价格输入（312px）装不下被 flex-wrap 甩到第二行——模型名列改固定 360px（flex:0 0 360，表头同步），弹窗宽度稳定 ≈1154px，任何名字长度模型行都单行不折行（1600 视口实测 rowH=31 同行、列 x 对齐；1000 视口回落堆叠无溢出）

### 改动：「编辑平台」弹窗宽度微调（R161：Base URL/出口代理/显示名收窄，说明文字放宽）
- 生产反馈：R160 后 Base URL/出口代理输入框（640px）与显示名列（260px）仍偏宽；「模型级设置」说明标签 600px 限宽换行过多
- Base URL/出口代理输入 640→520px；显示名列 260→210px；说明标签限宽 600→1100px（换行 5→3 行；1100 < 模型行 1110，弹窗固有宽仍由模型行决定，保持 1156px 不变）
- 纯前端排版（单文件 index.html），无接口/数据变化；门禁 = 隔离实例浏览器宽视口（1600）几何断言（f_name=210 / f_base=f_proxy=520 / 标签宽 1100 共 3 行 / 模型行 rowH=31 单行 / API Key 块底部=出口代理底部=360），全量 142 通过

### 改动：「编辑平台」弹窗再收窄 + 说明文字分组换行 + 高级 JSON 加高带复制（R162）
- 生产反馈（截图圈注）：① Base URL/出口代理、显示名再调窄；② 「模型级设置」说明按指定分组在**一个 label 内**换行（非三段标签）：a) 类型/embedding 透传+别名写 model_map；b) 点 × 删除+思考/关闭写法；c) 列头说明+计费口径；③「高级配置 JSON」只显示 5 行，要 8 行并加复制按钮
- Base URL/出口代理 520→440px；显示名列 210→180px；说明 label 按三组 `<br>` 折 3 行（实测 3 行、行内不换）；f_extra rows 5→8；「高级配置 JSON」标签行右侧新增「复制」按钮（navigator.clipboard.writeText 复制文本框当前内容，含未保存编辑；失败回落 select+execCommand，toast 反馈字符数）
- 纯前端（单文件 index.html），无接口/数据变化；门禁 = 隔离实例浏览器宽视口（1600）断言（f_name=180 / f_base=f_proxy=440 / 说明 1 label × 2 br × 3 行 / extraRows=8 / sheet=1156 不变 / rowH=31 单行 / 复制按钮 CDP 授权实测剪贴板回填 22 字符）+ 全量 142 通过

### 改动：「编辑平台」弹窗加宽 + 双列与首排垂直对齐（R163）
- 生产反馈：① Base URL/出口代理、显示名再调宽到合适；② API Key 也调宽；③ 最终「Base URL/出口代理」最左端与首排「超时（秒）」最左端在一条垂直线上
- 显示名列 180→220px（首排 4 列 240/220/240/100，「超时」左缘 = 240+14+220+14+240+14 = 742，相对内容左缘）；API Key 列 320→724px（= 742−18 双列间隙）→ Base URL/出口代理 左缘 742，与「超时」左缘逐像素同线（1600 视口实测三者 left 相等）
- Base URL/出口代理输入 440→480px 固定宽（原 min(480px,100%) 里百分比在 fit-content 固有宽计算下解析成 input intrinsic ≈393，会把弹窗固有宽拖窄、输入框缩水，改固定 480 + 窄屏 <1100 回落 100%）；弹窗总宽 ≈1268px
- 纯前端（单文件 index.html），无接口/数据变化；门禁 = 隔离实例浏览器宽视口（1600）断言（f_timeout/f_base/f_proxy 左缘 924=924=924 / baseW=proxyW=480 / colL=724 / f_name=220 / rowH=31 单行 / API Key 块底部=出口代理底部=360）+ 窄视口 1000 堆叠无溢出 + 全量 142 通过

### 改动：「编辑平台」弹窗对齐口径修正——右缘对齐（R164）
- 用户纠正：R163 的「左缘对齐」说错，目标是「Base URL/出口代理」最**右**端与「超时（秒）」最**右**端在一条垂直线上
- API Key 列 724→424px、Base URL/出口代理输入 480→400px：右缘 = 424+18+400 = 842 = 首排右缘（240+14+220+14+240+14+100），与「超时」右缘逐像素同线（1600 视口实测 timeoutR=baseR=proxyR=1080）；显示名 220 保持不变；弹窗总宽回到 ≈1156px（模型行 1110 决定）
- 纯前端（单文件 index.html），无接口/数据变化；门禁 = 隔离实例浏览器宽视口（1600）断言（三右缘 1080=1080=1080 / baseW=400 / colL=424 / sheet=1156 / rowH=31 单行 / API Key 块底部=出口代理底部=360）+ 全量 142 通过
- 纯前端排版（单文件 index.html），无接口/数据变化；门禁 = 内联 JS 语法检查 + 隔离实例浏览器宽视口（1600）几何断言（sheetW fit-content 1156–1171 / 表头 9 列与行控件 x 坐标逐列一致 / API Key 块底部 = 出口代理底部 / sticky 表头滚动置顶 / 价格 + 关闭写法 round-trip 回填 0.01/0.02/0.005/0.04 / enable_thinking），全量 142 通过

### 功能：上游平台「状态」点击切换启用/停用（R165）
- 生产需求：上游平台页状态列做成可点击切换——悬停「启用」显示「切换为停用」、悬停「已停用」显示「切换为启用」，点击即翻转
- 新增 `POST /api/providers/{platform}/toggle`：只翻 `enabled`，其余字段（name/type/base_url/api_keys/models/model_map/extra/proxy/timeout_s）原样回写（走 reg.upsert 热加载）；不存在的平台 404；「缺 key」状态（启用但无 key）同样可点
- 停用效果即时生效：该平台模型从 `/v1/models` 清单摘除（usable 过滤）、网关调用 404；重新启用自动恢复——价格/聚合条目保留不删，启用即重新生效
- 前端：状态 pill 加 `pill-toggle` 样式（cursor:pointer + 悬停虚线描边 + 原生 title 提示下一状态），点击调 `toggleProvider()` → toast 结果 → 重渲平台列表；多租户汇总只读视图不可点
- 回归测试 R165（切换翻转/停用摘除+404/恢复/其余字段原样/不存在 404）；全量 144 通过

### 改动：「编辑平台」弹窗去掉「启用该平台」复选框 + 掩码说明 label 冒号后换行（R166）
- 生产反馈：① 平台启停已可在上游平台页状态列点击切换（R165），弹窗里的「启用该平台」复选框功能冗余，去掉；②「已保存的 key 显示为掩码：…」说明冒号后内容换行
- 弹窗删除 f_enabled 复选框，saveProvider 载荷不再带 `enabled`——后端 upsert 语义接管：已有平台保留当前启停状态（弹窗保存不再意外翻状态），新平台默认启用；启停统一走平台页状态列点击
- API Key 区「已保存的 key 显示为掩码」说明加 `<br>`：冒号后「掩码行保持原样不会动旧 key…」整体移到第二行
- 纯前端（单文件 index.html），无接口变化；门禁 = 内联 JS 语法检查 + 隔离实例浏览器断言（f_enabled 不存在 / 说明高 35px=2×17 两行 / toggle 停用后弹窗原样保存仍 enabled=false / 新建平台默认 enabled=true），全量 144 通过

### 改动：弹窗标签-输入框间距三轮迭代，最终全档统一（R167→R168→R169）
- 生产反馈①（R167）：「API Key」「Base URL」「出口代理」标签离输入框太大，参考「显示名」；「高级配置 JSON」同样 → 二排 3 字段 + 高级 JSON 收紧 6→2px（`.provcols .field>label` / `.lblrow`）
- 生产反馈②（R168）：仍嫌大 → 再压一档：margin 归 0 + label 行高 1.3（12px 字号字下空隙 ≈1.8px），视觉间距 ≈2px 贴边
- 生产反馈③（R169 定稿）：「难道不应该是统一的吗」→ 弹窗内**所有** label 统一 `#modal label{margin-bottom:0;line-height:1.3}`（首排 平台id/显示名/协议/超时、二排 3 字段、模型级设置、高级 JSON 全档一致 ≈2px 贴边），撤掉 R167/R168 的局部规则；原来全局 label 6px margin + 行高 leading 导致各字段视觉间距不一致
- 纯前端（单文件 index.html），无接口变化；门禁 = 内联 JS 语法检查 + 隔离实例浏览器断言（8 组标签-输入框视觉间距全部 =2px 统一 / 高级 JSON 贴边 0 / 模型行 rowH=31 不溢出 / sheet=1156 不变 / 窄视口 1000 堆叠无横向溢出），全量 144 通过

### 修复：裸名聚合条目跟随清理（平台删模型/删平台后死条目不自愈）（R174）
- `prune_stale_aggregate_entries` 此前对裸名条目（无 `平台/` 前缀）**无条件保留**：声明它的平台删掉该模型或整个平台被删后，死条目一直挂在聚合配置里，运行期 `next_aggregate` 才跳过、全死则 404「没有可用条目」——不报错但配置层永不收敛
- 新语义：裸名条目与 `平台/模型` 条目同样做 freshness 校验（「当前是否可解析」）；scoped 清理（某平台变更）下裸名仍被其他平台声明时不误删，全平台不可解析时才清除；聚合丢空随之删除
- 回归 test_r174（4 判别点：裸名可存 / P1 删模型不误删（P2 仍声明）/ P2 也删→条目清除聚合删 / 平台整体删除随清）；stash 掉修复验证测试红（`assert ['r174m'] is None` 失败）后恢复全绿
- 门禁 = 全量 pytest（含 R174/R144 聚合清理回归）

### 改动：概览页「星期 × 时段」热力图「今日」chip 改日历日口径（R175）
- 生产反馈：概览页热力图「今日」取数实际是滚动近 1 日（now−24h），凌晨看会把前一日夜间数据混进「该星期几」行，与自然日错位
- 修法（沿用 R172 period 的 today=1 日历日模式）：`store.heatmap` / `GET /api/stats/heatmap` 新增 `today` 参数——`today=1` → 窗口起点今日 00:00；缺省仍滚动 N×24h（「近7天/近30天」chip 口径不变），响应回显 `today` 标志
- 前端：概览页「今日」chip 请求 `?days=1&today=1`；热力图脚注文案随口径切换（「（当天）」/「（近 N 天合并）」）
- 回归 test_r175（跨日补造行判别：ts=今日零点前 1h 的行滚动口径含、today=1 排除；今日正常调用两边都含），全量 146 通过

### 改动：请求日志筛选面板支持多项复选（勾选不再即关面板）（R173）
- 修 bug（生产反馈）：日志页列头筛选面板里勾选一个选项后面板立即关闭并重绘，无法多项复选——`thfPopChange` 原来是「改状态+关面板+renderLogs」
- 新交互：勾选只更新 `S.logFilters`、面板保持打开（可连续勾多项）；面板脚部加「应用」按钮（「清空此项」保留），点「应用」/ 点面板外 / 滚动收起 / 列头再点 = 收起并应用当前选择；「清空全部筛选」先收起面板再重置
- 纯前端（单文件 index.html），无接口变化；门禁 = 内联 JS 语法检查 + 隔离实例浏览器断言（连勾 2 项面板不消失 → 应用后列表按 2 项过滤、列头角标正确）

### 改动：用量统计「区间费用」等式化——4 个分项卡加在左边（R171）
- 用量统计页 KPI 区新增费用等式行：`请求费用 + 输入token费用 + 输出token费用 + 缓存命中费用 = 区间费用`，4 分项卡在「区间费用」左边，中间用「+」「=」显式展示关系；分项卡标注计价口径（请求费¥/次×成功次数、输入费¥/1K×(输入−缓存命中)、输出费¥/1K×输出、缓存费¥/1K×缓存命中），合计卡 accent 描边、子行改「单次均价·成功调用才计费」
- 数据零改动：`/api/stats/period` 早已返回 cost_req/cost_input/cost_cache/cost_output 分项（R155），多租户聚合口径同用；纯前端（.costeq 行布局 + 等式符号，窄屏自然换行「=」随行）
- 门禁 = 内联 JS 语法检查 + 隔离实例浏览器断言（1600 宽单行 5 卡顶边对齐；窄 754 换 2 行可读；ops=[+,+,+,=] 顺序正确），全量通过

### 改动：概览页「当天费用」等式（日历日口径）（R172）
- 概览页 KPI 区下方同款等式行：4 分项 + = 「当天费用」，口径 = **今日 00:00 起（日历日）**，与「今日请求/今日 tokens」一致——为此 `GET /api/stats/period` 新增 `today=1` 参数（`store.period(today=True)` → since=今日零点；缺省仍滚动 N×24h，用量统计页「区间费用」原口径不动）
- 回归 test_r172：补造 ts=「今日 0 点前 1 小时」的计费行（cost 9.9）——today=1 口径排除（requests/cost 不变）、滚动 days=1 口径包含（+1/+9.9）；今日正常计费调用两口径都计入；分项字段齐全且分项合计=总费用
- 纯前端 + 路由 1 参数；门禁 = 内联 JS 语法检查 + 全量 pytest（含 R172 回归）
- 顺带：概览 KPI 卡片「累计 tokens」与「成功率」位置互换（用户反馈，今日tokens→累计tokens→平均耗时→成功率）
### 改动：标签间距定稿——统一标准档 + 删 min-height 根因修复（R170）

- 根因查明：「二排 3 字段压缩后仍显空」真凶是旧规则 `.provcols .field > label{min-height:34px}`（早年为跨列输入框顶边对齐把标签块撑到两行高）——标签收紧后 1 行标签块仍被撑到 34px，字下凭空多 ~18px 空白；删掉后（R169b）1 行/2 行标签视觉间距一致、输入框顶边天然对齐（现实视口三标签同折行）
- 用户定稿：统一但不贴边——撤销 R169 的 margin 0/行高 1.3，弹窗所有 label 还原全局标准档（`margin:0 0 6px` + 默认行高，视觉 ≈9px，即最初「显示名」间距）；「高级配置 JSON」行内复制按钮收小（padding 2px 8px/11.5px）使行高由标签主导，JSON 标签-文本框间距同档 9px
- 纯前端（单文件 index.html），无接口变化；门禁 = 内联 JS 语法检查 + 隔离实例浏览器断言（name/keys/base/proxy/json 视觉间距全部 =9px 统一 / 复制按钮高 23 不撑行 / sheet=1156 / rowH=31 不变 / 顶边对齐差 0），全量 144 通过

### 功能：下游 key 调用限额（余额预扣，超限额 403 拦截）
- api_keys 新增 balance 列（NULL/0 = 不限额只统计消费；>0 = 预付余额）；key 管理弹窗（新建/修改）可设限额；`GET /api/keys` 返回 balance / spent（累计消费）/ balance_exhausted
- 预扣语义：每笔成功调用原子扣减 `round(balance − cost, 6)`；扣成负数 = 余额耗尽，该 key 之后所有 /v1 入口（chat / embeddings / images / videos 状态 / anthropic messages）直接 403「余额已不足，访问已被限制」（拦截发生在转发前，不产生上游成本），充值（设更大的余额）即可恢复
- 保存是覆盖写非增量充值；负数入参 400 拒绝（防误操作静默取消限额）；key 管理表格加「余额 / 累计消费」列（含消费占比进度条与「⚠ 已超限」标记）
- 回归测试 R154（扣减/负数拦截 403/充值恢复/不限额 NULL 只统计/负数入参 400），全量 142 通过

### 功能：费用统计图表（KPI + 每日费用曲线 + 费用构成堆叠）
- 用量统计页：KPI 卡「区间费用」（总额 + 单次均价 + 请求费小计）；「每日费用」多模型曲线图（按模型分色 + 合计虚线，图例可点选隐藏，元/日，¥ 轴）；「费用构成」每日堆叠柱（请求费/输入/缓存命中/输出 四分项，0 分项自动滤除）
- 后端 `GET /api/stats/cost`（时间序列按天 × 分组，支持 tenant 维度）；`/api/stats/period` KPI 补 5 个费用字段；历史数据兼容（无费用列旧日志费用为 0 不影响既有统计）
- 回归测试 R155（KPI 费用字段 / cost 序列按天分组 / 分项堆叠和恒等），全量 142 通过

## [2.0.3] - 2026-11-21

### 改动：设置页「客户端接入示例」补齐 Images / Videos / Embeddings（生产反馈）
- 接入示例此前只有聊天（OpenAI SDK curl + Anthropic 协议 + Claude Code）；现新增「Images / Videos / Embeddings（OpenAI 兼容透传）」一节：图片生成（POST /v1/images/generations）、视频异步任务（POST /v1/videos 创建 + GET /v1/videos 查状态，task_id 等参数随上游协议原样透传）、embedding 向量（POST /v1/embeddings）的 curl 示例，Base URL 自动插值；「运行信息」表同步加 Images / Videos / Embeddings 端点行
- 纯前端内容（单文件 index.html），无接口变化；门禁 = 内联 JS `node --check` + 隔离实例浏览器实测（续行反斜杠 / 换行 / URL 插值 / 既有三节完好），全量 138 通过

### 修复：命令行 curl 请求体带中文报 400「请求体不是合法 JSON」（生产反馈）
- 根因：中文 Windows 命令行（cmd/PowerShell/git-bash 转发原生 curl）把非 ASCII 参数按 GBK/GB18030 编码发出，而 JSON 只收 UTF-8 → 含中文的请求体本地解析必败；此前只有生成类端点有 GBK 抢救（v2.0.0 R137），`/v1/chat/completions`、`/v1/embeddings`、`/v1/messages` 三个主端点都缺 → 用户 curl 调 `/v1/embeddings` 带中文直接 400
- 现语义：抽出共用 helper `_json_object_lenient`——UTF-8 首解失败按 gb18030 抢救一次（ASCII 结构字符不变，只有中文被修回正确字节），四个入口（chat / embeddings / messages / 生成类）统一；救回即正常转发，上游收到原样中文；救不回仍 400 invalid_json 且文案带 GBK 排查提示；embeddings 本地 4xx 按 R146 体例落请求日志 error 行
- 回归测试 R151（chat / embeddings GBK 中文体端到端转发 + 上游收到原样中文 / 三端点救不回 400 带提示 / embeddings 4xx 落日志 / helper 单元面），全量 138 通过

### 修复：探测自动删除模型后，extra.model_kind 陈旧条目同步清理（生产反馈）
- 根因：探测删模型 / 「重新拉取」替换模型清单只走 `Registry.set_models`（改写清单 + 清聚合陈旧条目，v2.0.1），不会碰 `extra.model_kind`——模型被自动删除后其「类型」回填条目（如 google 平台 `"gemini-embedding-1": "embedding"`）仍留在高级 JSON 里
- 现语义：`set_models` 收窄清单时同步清掉已删模型的 model_kind 条目（剩余模型的条目保留；无陈旧条目不落盘）——探测删模型与 refresh 拉取两条路径同一收口；UI 手动保存本由前端重建 model_kind，行为不变；model_map 别名不受影响（R144 口径）
- 回归测试 R150（清单收窄清陈旧条目 / 加模型不动现有条目 / 探测 e2e 删模型后 model_kind 同步清空），全量 137 通过

### 改动：API key 失效模型绑定——按名列出 + 一键解绑（生产反馈）
- 上游平台删掉某模型后，设置页 key 行此前只显示「⚠ N 个已不存在」（模型名藏在 hover 提示里看不见），且没有直接解绑入口（要点进「模型」弹窗手动保存才顺带清掉）。现：表格「模型绑定」列内联列出失效模型名（红色，如「⚠ 1 个已不存在：r149plat/r149m1」），「模型」弹窗顶部加红色警示块列名并给「移除 N 个不存在模型」一键解绑按钮
- 一键解绑 = 保留其余有效绑定、只摘掉上游已删的模型名（全摘掉则恢复不限制）；直接提交已删模型名的入参校验不放松（仍 400 并点名）；汇总视角仍按 key 归属账号自己的上游配置判失效（R144 口径）
- 回归测试 R149（删模型后按名列出 / 汇总视角同口径 / 一键解绑保留有效绑定 / 全移除恢复不限制 / 提交死名仍 400），全量 136 通过

## [2.0.2] - 2026-11-21

### 功能：embedding 模型支持（探测识别 + /v1/embeddings 端点强化）
- `/v1/embeddings` 端点强化（v1.0.0 起已有透传）：本地校验 4xx / 上游错误从此也记请求日志（x-request-id 可关联，与 chat 等端点一致）；上游路径可用平台 `extra.embeddings_path` 覆盖（如 NVIDIA NIM 的单数 `/embedding`）；成功记 token usage
- 模型类型配置：`extra.model_kind` 新增 `embedding` 值（UI 模型行「类型」下拉框加 embedding 选项，与 image/video/audio 同等可配）；embedding 模型误入 chat 端点 → 400 指路 `/v1/embeddings`，类型与端点不匹配（如 embedding 模型调 `/v1/images`）→ 400 指路正确端点
- 探测：已标 embedding 类型的模型改 ping `/v1/embeddings` 端点（chat ping 必 4xx 会误判 removed）；未标类型模型在 chat 端点遇 embedding 特征报错（4xx 提示 `/v1/embeddings`，或 NVIDIA NIM 单数 `/embedding`）→ 判「embed 保留」不删除，`model_kind` 自动回填 `embedding`（不依赖有没有 removed），探测完即可用透传端点直接调用
- 回归测试 R146（chat 探测识别回填 / embedding 端点探测 404 判 removed / 回填后 `/v1/embeddings` 透传 / 误入 chat 端点 400 指路），全量 133 通过

### 修复：embedding-only 模型探测误删（Google gemini-embedding-* 404，生产反馈）
- 根因：embedding-only 模型（如 Google 的 gemini-embedding-1/2）不被 OpenAI 兼容层 chat 端点服务（404 "models/... is not found"），报错里没有任何 `/embeddings` 提示 → 既有报错签名全部漏判 → 误判「未授权/已移除」清出模型清单；而该模型在 `/v1/embeddings` 端点（含 Google OpenAI 兼容层 `/v1beta/openai/embeddings`）与 curl 直连 native 端点均可用
- 现行为：探测 chat 端点 4xx 后，若模型名含 `embed`（openai 型上游）自动去 `/embeddings` 端点重验——通过 → 判「embed 保留」并自动回填 `model_kind=embedding`；重验也遇瞬时故障（429/5xx）→ 同样保留判 embedding（与 transient 保留政策一致，限流期间不误删）；重验不通过（模型确实不存在/未授权）→ 维持原判定不误留；google 预设说明同步该探测行为
- 回归测试 R147（google 同款 404 签名 → 按模型名重验 → 保留+回填+`/v1/embeddings` 可用，普通模型照旧 ok），全量 134 通过

### 修复：上游平台新增 key 时旧 key 全部丢失（生产反馈）
- 根因：编辑平台时已存 key 在输入框里显示为掩码，保存时前端把「掩码行 + 新增明文行」的混合提交原样发回 `POST /api/providers`；旧后端逻辑把「含明文的提交」当整体替换（只留明文行）→ 用户换行加一个新 key，其余旧 key 全没了
- 现语义：掩码行按指纹（`_mask` 前6+…+末4）还原成已存明文再合并——新增行只影响新增，删某行只移除对应 key，key 框清空则保留现有 key（掩码框里删不掉自己看不到的明文，防误清空）；主动删掉全部掩码行才等于整体替换，重复行去重；匹配不到已存 key 的伪掩码行丢弃、绝不把掩码串存成 key
- UI 文案同步（不再误导「输入新 key 会整体替换」）
- 回归测试 R145（新增 / 删单条 / 不动 / 清空 / 整体替换去重 / 伪掩码丢弃），全量 132 通过

### 功能：`/v1/models` 按模型暴露 `context_length`（R148）
- 操作员把各平台真实上下文窗口写进平台 `extra.model_context_length`（模型名 -> 正整数，支持 `'*'` 通配兜底；别名自动继承其指向真实模型的窗口），relay 在 `/v1/models` 列表与 `/v1/models/{id}` 单模型响应里带出 `context_length` 字段——未配置的模型不带该键（向后兼容）
- 根因：此前 relay 只回 `id/object/created/owned_by`，无任何窗口元数据（Agnes 等上游 `/v1/models` 同样不返回），Hermes 等客户端无从得知真实窗口，只能落本地缓存 / 探测兜底值（如 Agnes `agnes-3.0-flash` 官方 512K 被误显示为 65.5K）；配置后客户端自动识别 `context_length` 字段并缓存，无需再探测或手工改缓存
- 回归测试 R148（精确模型名 / 数字字符串值 / `'*'` 通配兜底 / 别名继承目标窗口 / 单模型端点带出 / 未配置不带键），全量 135 通过

## [2.0.1] - 2026-11-20

### 修复：请求日志筛选框「类型」「账号」选项为空（生产反馈）
- 根因①：`stream` 列是 INTEGER（0/1/NULL），facet 只认字符串 `"0"`/`"1"` → 类型选项恒为空列表，「类型」筛选框一个选项都没有；现按 int 归一
- 根因②：单账号视图（管理员默认「只看我的数据」，`user_id` 为 int）时账号 facet 的邮箱映射没有任何分支命中 → 全部账号 email 为空，前端滤空后「账号」筛选框也没有选项；现全量映射 `users` 表（小表），任意视角都有选项

### 修复：请求日志「平台」筛选出现空白选项（生产反馈）
- 根因：本地审计行（401 key 过期/禁用、403 模型绑定拦截、生成类本地 4xx）落日志时尚未解析到平台，`platform`/`model` 存空串；facet 默认值也是空串 → 渲染出一个没有任何文字的空白 checkbox。现映射为「（未解析）」占位选项，`/api/stats/records` 筛选时把占位转回空串匹配——勾选它就能精确筛出这批审计行
- 同类问题一并修复：key/IP facet 的「-」占位（空 key_hint/client_ip）此前勾选后按字面「-」匹配恒零行，现转回空串匹配；账号被删（历史行保留作审计）后日志行邮箱与账号 facet 选项统一显示「（用户已删除 #id）」（此前行里渲染成空白格、facet 无选项）

### 改动：日志筛选项跟随当前时间范围/筛选（不再全量）
- 原来 `/api/stats/logs/facets` 对全表做 distinct 选项：选项虽有数据却可能落在当前时间范围之外（生产实例：「（未解析）」行只在 11-15，看近 15 分钟时勾它恒 0 条，出现「选项在、结果空」的死选项）。现选项按「当前时间范围 + 其他已生效筛选」罗列（每个维度排除自身筛选——勾了值仍可切换其他值），选项与表内数据一一对应；也顺带避免日志页每次翻页/改筛选都对全表跑一遍 distinct（性能）
- 回归测试 R140–R143（类型/账号选项非空 / 未解析占位与筛选生效 / 「-」占位与已删账号标签 / 选项跟随范围与跨维度筛选）

### 修复：平台设置删掉模型后，聚合模型仍保留其配置（用户反馈）
- 原语义：聚合条目「平台/模型」只要求平台存在且启用（`resolve` 透传），不校验模型是否仍登记在平台当前模型清单 → 平台设置里去掉模型、探测把无效模型移出清单、或整个平台被删后，指向已删模型的聚合条目留着成为死配置，UI 还把「可用」算上它们
- 现语义：平台模型清单/别名变更（保存平台、探测移除）与平台删除时，自动清掉指向不再登记模型的聚合条目，丢掉全部条目的聚合随之删除（清理持久化到 `upstreams.json`；`model_map` 别名仍是合法目标，不受影响）
- 聚合模型保存改为严格校验：条目必须指向当前登记的模型，否则 400；绕过 API 的陈旧条目（手改 JSON 等）在 API/UI 标记「不可用」，并在下一次模型清单变更时清理
- 回归测试 R144（去模型→条目清理 / 删平台→聚合删除 / 保存 400 / 别名不受影响 / 陈旧条目标记不可用并随清单变更清理），全量 131 通过

## [2.0.0] - 2026-11-19

> **大版本号说明（无破坏性变更）**：本版为纯能力扩展——全部存量 chat/messages 端点、配置与计费语义不变；
> 升 major 是因为探测语义变更（生成类模型不再被探测移除，改为判 `gen` 保留并自动回填 `model_kind`）
> 与新增配置面（`model_kind`、`*_path` 覆盖、`videos_status_path`），对既有部署是行为升级。

### 功能：生成类（图像/视频/音频）端点透传
- 新增 `POST /v1/images`、`POST /v1/videos`、`POST /v1/audio`（JSON=TTS，multipart=转写）扁平路径，OpenAI 深路径（`/v1/images/generations`、`/v1/audio/speech`、`/v1/audio/transcriptions`）保留为别名；JSON 类复用多 key 轮换发送（model 字段改写成上游模型名），multipart 转写原始字节透传 + 只替换 form 的 model 字段（绝不重编码）
- 请求日志新增 `output_info` 列记生成产物（图/视频 URL 数、音频字节数、任务 id），生成类记 0 token 且标 `estimated`
- 平台 `extra.model_kind`（上游模型名 → `image|video|audio_tts|audio_trans`）：模型行「类型」下拉维护；生成类端点严格匹配（不匹配 400 指路，未配置放行），聊天端点反向拦截生成类模型（400 指路正确端点）
- 平台 `extra` 可覆盖各端点路径（`images_path`/`videos_path`/`audio_speech_path`/`audio_trans_path`）

### 功能：视频任务状态查询（GET /v1/videos）
- `GET /v1/videos?model_name=...&video_id=...`：query 原样转发上游，`model`/`model_name` 自动替换为上游模型名；查询 URL 取 `extra.videos_status_path`（默认与创建同路径 `/videos`，可给完整 URL——如 Agnes 的 `https://apihub.agnes-ai.com/agnesapi`，与创建端点不同前缀）
- 轮询是高频读：成功/上游错误不写请求日志（防刷屏），本地校验 4xx（缺 model/找不到模型/kind 不匹配）照记 error 行；GET 与 POST 同一套多 key 轮换与健康度语义

### 功能：探测生成类模型判「gen 保留」并自动回填 model_kind
- 探测不再把需要专用端点的生成类模型误判「未授权/已移除」删掉：错误签名明确指向端点（如「需使用 /v1/images…」）判 `gen` 保留进模型清单，且自动写 `extra.model_kind`；模糊签名（仅「不支持 SSE」）不回填，留给手动配置；探测面板 `gen` 状态蓝色标记

### 修复：中文 Windows 命令行 curl 的 GBK 请求体
- 中文 Windows 命令行（cmd/PowerShell/MSYS 转发原生 curl）会把含中文的 body 按 GBK/GB18030 发出（非 ASCII 参数走系统代码页 CP936），而 JSON 只认 UTF-8 → 报 `invalid_json`。现解析失败时按 gb18030 抢救一次（ASCII 结构字符不变，中文修回正确字节）后照常透传；救不回时 400 文案明确指路（「可能是 GBK 编码所致」）
- 生成类端点所有本地 4xx/404（invalid_json、model_not_found、kind 不匹配、unsupported、multipart 缺 model）现在都落请求日志 error 行，不再「调用没记录」

### 修复：请求日志筛选面板内滚动误关
- 筛选面板（多选 checkbox）内部纵向滚动/滚轮/拖拽不再触发全局 `scroll` 监听把面板关掉；外部页面滚动照关

### 回归测试
- R131（探测 gen 保留）～ R139（GBK 抢救 / 本地 4xx 落日志 / GET 视频状态查询 + 完整 URL 覆盖），全量 126 通过

## [1.2.3] - 2026-11-16

### 修复：设置页「全部账号（汇总）」视角列出全部用户的下游 key
- 管理员在设置页选「全部账号（汇总）」（或多选账号）时，「我的 API Key」panel 原来只显示**管理员自己**的 key（`/api/settings` 仅处理单账号 `?tenant=<id>`，汇总/多选直接落回本人）；现按视角跨账号罗列全部用户的下游 key：行新增「用户」列（归属邮箱，自己名下标「（我）」），key 仍打掩码、明文只有本人可复制（reveal 端点本就仅所有者+密码二次验证），别人的行前端只读（无复制/改名称/模型/改过期/删除按钮），`+ 新建 Key` 仍建在自己名下
- `/api/settings` 新增 `keys_scope` 字段（`"self"`/`"all"`）与 key 行 `owner_email`/`self`；汇总视角的「模型绑定 ⚠ 已不存在」按 **key 归属账号自己的上游配置**判（不再拿管理员的配置套别人的 key）；单账号只读视角与「只看我的数据」缺省行为不变
- 回归测试 R130（跨账号罗列/归属/掩码不泄明文/多选子集/单账号与缺省视角不变）

### 功能：请求日志页「下游 Key」列可筛选
- 请求日志表格「下游 Key」列像状态/平台/上游模型/API Key/来源 IP 等列一样带表头筛选箭头（多选 checkbox 面板）：后端 `/api/stats/records` 新增 `dkey` 参数（下游 key id 逗号多选，`0` = 未记录/历史 NULL 数据），`/api/stats/logs/facets` 新增 `dkeys` 选项（`{id, label}`，标签解析与日志行一致：名称 /（无名称）/（key 已删除）/（未记录））；列表与总数走同一筛选条件，可与其他筛选叠加
- 回归测试 R129（facets 选项/单选/多选并集/0=未记录/与平台筛选叠加）

### 改动：概览页「活跃情况」与用量统计页「星期 × 时段」位置互换
- 概览页左侧 panel 由「活跃情况」（年份 × 星期日历）换成「星期 × 时段」热力图（随概览范围 chip 今日/近 7 天/近 30 天取数）；用量统计页「延迟曲线」旁边的「星期 × 时段」换成「活跃情况」（年份下拉框保留，切年重渲用量页）；两个 panel 的数据源与样式不变，只换位置
- 回归：全量 117 通过（前端无独立测试，node --check + 全量 pytest 门禁）

### 优化：概览 / 用量页 UI 微调（用户验收反馈，同日）
- 概览「星期 × 时段」panel 调宽（列宽 9:11 → 11:9）、热力图 24 个时段列改弹性列（`minmax`，格子随 panel 伸缩）——根治横向滚动条；热力图配色由蓝改绿（与「活跃情况」日历同色系 `rgba(52,211,153)`，地域访问地图蓝色不动）
- 概览页「今日 / 近 7 天 / 近 30 天」快捷 chips 从「近期活动」panel 挪到「星期 × 时段」panel 头部（控制语义不变，仍驱动全概览时间范围）
- 用量统计「每日 token 曲线」图例改可点选：点曲线名隐藏/恢复该曲线（被隐藏图例呈半透明+删除线），与「聚合明细」表行点选双向联动（共享 `S.pick.usage` 选择态，表格行 ✓ 高亮同步）；移除冗余的「显示全部」按钮（其重置语义由「把选中项全部点掉」覆盖）
- 纯前端改动，全量 117 通过（node --check + 全量 pytest 门禁）

## [1.2.2] - 2026-11-15

### 修复：模型绑定弹窗选项分组 + 排序（只列上游已配置的模型/聚合）
- 绑定弹窗（新建 Key / 每行「模型」按钮）的选项清单原来复用 `/v1/models` 的 `all_model_ids()`——每个已配置模型**裸名与「平台/模型」全名混排在同一张清单里**（配 50 个模型 + 2 聚合会显示 93 行），裸名行被误读成「没在上游配置过的模型」。现新增 `Registry.binding_options()`：`/api/settings` 拆成三组字段——`model_name_options`=平台全名（platform/model，每模型/别名一行）、`bare_model_names`=裸模型名/别名、`aggregate_names`=聚合模型（上例 3 组 = 50 + 50 + 2 行）
- 弹窗按「平台全名 / 裸模型名·别名 / 聚合模型」三组分别渲染，**组内按首字母排序**（前后端双重排序），方便在长清单里定位模型
- 上游平台页「全部可用模型」panel 同步改分组：单账号视图三组（组内排序）；「全部账号（汇总）」视图再按用户维度分组，每个账号内三组；数据源 = `/api/models` 新增 `groups`/`tenants` 字段（与绑定弹窗同源 `Registry.binding_options()`）
- 绑定语义不变：门禁仍按精确字符串匹配，全名与裸名作为 API 入参都合法（旧裸名绑定不受影响）；勾到裸名组 = 该 key 的裸名调用也被放行；`/v1/models` 全量目录仍两种形式都列（客户端裸名可发现）
- 弹窗底部提示文案同步改：三组各自用途 + 排序说明

## [1.2.1] - 2026-11-15

### 改动：Key「备注」列改名「名称」且可编辑；请求日志默认近 15 分钟
- 控制台设置页「我的 API Key」表：「备注」列改名为「名称」（含新建 Key 弹窗字段标签）；每行操作列新增「改名称」按钮——小弹窗改名（`PATCH /api/keys/{id}` 的 `label` 字段，v1.2.0 前已支持、无后端改动），留空 = 清空名称；管理员只读查看他人账号的 key 清单不受影响（仍只读）
- 统计/日志里按下游 key 归并的显示串同步改名：空名称 `(无备注)` → `(无名称)`（`api_keys.label` 字段本身不动）
- 请求日志页：首次进入默认时间范围由「近 1 小时」改为「近 15 分钟」（快捷区间按钮不变，后端 `range=15m` 一直支持；「清除筛选」按钮的复位值同步改为 15m）
- 一致性修复：请求日志表格的「下游 Key」列对**存活但没起名**的 key 原来误显示「（key 已删除）」（`or` 把空串当假值），现与统计归并串对齐：空名称显示「（无名称）」，仅 key 真删了才显示「（key 已删除）」

## [1.2.0] - 2026-11-15

### 功能：下游 Key 模型绑定（key ↔ 模型/聚合 白名单）
- 新建/编辑下游 key 时可绑定「该 key 能调用的模型/聚合」白名单：设置页「我的 API Key」表新增「模型绑定」列（不限制 / 绑定 N，悬停列全名；绑定名在上游配置里被删后显示 ⚠ 警告），新建 Key 弹窗与每行「模型」按钮提供分组多选（平台全名 / 裸模型名+别名 / 聚合模型）
- 带绑定的 key 只能调白名单内的名称（**原始请求串精确匹配**：绑裸名 ≠ 允许「平台/模型」全名，形式也是绑定的一部分；聚合名与模型名同一命名空间）；越界调用 **403「model_not_bound」** 并写一条请求日志（403 + dkey_id 归属 + 原因，日志页可按下游 key 审计越界尝试）
- `GET /v1/models` 对带绑定的 key 只列白名单内的名称（客户端按列表选模型，不列调不动的）；`/v1/messages`、`/v1/messages/count_tokens`、`/v1/embeddings` 同样走门禁
- 向后兼容：`api_keys.model_bindings` 新列（JSON，NULL = 不限制），老库打开自动迁移；**存量 key 行为完全不变**；悬空绑定不级联清理（调已删模型走自然 404，列表行给警告）
- 管理 API：`POST /api/keys` 加 `models`（每项须在当前上游配置存在，无效名 400 并列出）；`PATCH /api/keys/{id}` 加 `models` 三态（省略=不动 / `[]` 或 `null`=清空 / 数组=覆盖）；`GET /api/keys` 与 `GET /api/settings` 的 key 行带 `models` + `models_missing`，`/api/settings` 另带 `model_name_options`（客户端可请求名全集，绑定多选数据源）+ `aggregate_names`
- 控制台 Cookie 会话与 master 路径不受影响（门禁只作用于带 key 行的下游请求）
- 回归测试 R124–R127（门禁/审计/列表过滤、形式匹配与 PATCH 三态、管理 API 与多端点字段、悬空绑定与老库迁移；累计 114 全绿）

## [1.1.3] - 2026-11-15

### 修复：anthropic 协议在 base_url 已带 /v1 时拼出 /v1/v1 → 404「Invalid URL」
- `anthropic (Messages 原生)` 协议的上游默认路径带 /v1 前缀（`/v1/messages`、`/v1/models`），按官方 `https://api.anthropic.com`（base 不带 /v1）设计；而 Agnes apihub 这类 OpenAI/Messages 双协议的 hub 惯例上 base_url 带 /v1（与 openai 协议一致），切到 anthropic 后 URL 拼成 `…/v1/v1/messages` → 上游 404「Invalid URL」，「测试模型」与「拉模型」全挂，失败的探测还会把模型清单自动清空
- `Upstream.url_for` 增加 **/v1 去重**：base_url 已以 /v1 结尾时，anthropic 路径去掉前导 /v1——base 带 /v1（Agnes）输出 `…/v1/messages`；base 不带 /v1（官方 Anthropic）行为完全不变；openai 协议不受影响。**今后 openai/anthropic 切换协议永远不用动 base_url**
- anthropic 预设 base_url 补上 /v1（`https://api.anthropic.com/v1`），与其余预设一致
- 回归测试 R123（累计 110 全绿）

## [1.1.2] - 2026-11-15

### 功能：管理员「全部账号（汇总）」视图列出所有账号的上游平台与聚合模型
- 汇总视图（右上角账号选择器 → 全部账号（汇总））原先只回显管理员自己的配置；现在 `GET /api/providers` / `GET /api/aggregates` / `GET /api/overview` / `GET /api/models` 在 `?tenant=all` 时跨全部账号返回：
  - 平台行、聚合行均带 `tenant`（账号 id）+ `tenant_label`（邮箱）归属；同名平台/同名聚合跨账号不合并，各自独立列出
  - 老单体 `config/upstreams.json` 仅在「有平台且未被首个管理员认领」时以「遗留配置（未认领）」列出，认领后归认领者名下，不重复计数
  - 没开过控制台的账号不建文件、不出现在汇总里
- 汇总视图**只读**：平台/聚合的新增、编辑、删除、测试、拉模型、探测在 `?tenant=all` 下全部 400（提示切到目标行所属账号操作），前端同步禁用按钮并显示「账号」列
- 顺带修复：指定某账号（`?tenant=<id>`）时聚合模型接口此前不带 tenant 参数，看到的是管理员自己的聚合——`withTenant` 补上 `aggregates`
- 测试 R116–R119（4 个）

### 功能：账号选择器从单选升级为多选（`?tenant=a,b` 合并查看）
- 右上角账号选择器改为复选下拉（默认「只看我的数据」；勾 1 个 = 该账号管理视图；勾 ≥2 个或「全部账号（汇总）」= 汇总视图）
- 汇总/多选视图同样跨账号罗列平台与聚合模型（带「账号」归属列、同名不合并），写/测试端点只读（400）；单选仍是全功能管理视图
- 统计报表、日志、导出（`summary/series/hourly/logs/facets/export`）按勾选账号过滤（`user_id IN`），没勾选的账号数据不出现在这些视图里
- 测试 R120–R122（3 个，累计 109 全绿）

## [1.1.1] - 2026-11-15

### 安全：上游平台 key 不再明文落盘
- **各账号的上游配置 `config/tenants/u<id>/upstreams.json` 里的上游 key（OpenAI/Gemini/…）加密存储**：新增 `enc_keys` 字段（AES-GCM 密文，base64url），磁盘不留明文；加载时按账号解密进内存，网关转发/多 key 轮换/模型探测路径零改动，请求热路径零开销（解密只发生在文件加载/热重载）。
- **每租户独立密钥 K_t**：K_t = HKDF-SHA256(主密钥 S, salt=账号 id, 域 "upstream-keys/tenant/v1")——从 v1.1.0 的主密钥 S 派生、按账号域分离，**不新增任何要保管的密钥材料**（S 的保管规则不变）；A 租户的密文文件泄露，B 租户的 K_t 解不开。
- **老版明文文件自动迁移**：启动期一次性把 `tenants/u<id>/` 与老 `config/upstreams.json` 里的明文 key 就地加密（幂等、原子写 + round-trip 校验，失败保留原文件）；老单体配置认领给首管理员时自动做 K_0→K_uid 域转换。
- **全新部署保证**：没有任何加密材料时服务直接启动（S 自动生成 0600）；只有「已有加密材料 + 找不到 S」才 fail-fast 拒绝启动——升级后的任意新版本都能直接启动，不依赖中间版本。
- **密文被篡改**（GCM 校验失败）：该平台降级为「无 key」并记日志，服务不崩，同文件其他平台不受影响。

### 部署
- 回滚注意：v1.1.0 代码读不了加密后的租户配置（enc_keys 对它只是未知字段，平台 key 会空）——回滚需恢复升级前 config/ 备份。
- 备份口径不变：`config/master.key` 不进备份、不进发布包；数据/config 迁机器必须连 master.key 一起走。

## [1.1.0] - 2026-11-14

### 安全：API Key 加密存储（信封加密）
- **下游 API Key 不再明文落库**：`api_keys` 表新增双列——`key_mac`（HMAC-SHA256 摘要，建唯一索引，验签专用、每请求 O(1)）+ `key_enc`（AES-GCM 可逆密文，复制按钮取回用）；历史明文 key 由服务启动时一次性迁移（幂等、round-trip 校验），未迁移行保留明文兜底验签，平滑升级不中断。
- **主密钥（master key）体系**：S 来源 = 环境变量 `RELAY_KEY_SECRET`（优先）或 `config/master.key`（首启自动生成 0600）。**库里已有加密 key 而 S 缺失 → 服务拒绝启动**（fail-fast，绝不悄悄换钥匙）。S 永不进数据备份/发布包（DEPLOY.md 备份命令已 `--exclude`）。
- **「复制」取回 key 需二次验证**：`POST /api/keys/{id}/reveal` = 「仅所有者 + 输入当前密码 + 写审计日志（key_reveal_log）」三件套——偷了会话也拿不回 key；前端复制按钮为自建密文输入弹窗（密码不回显、取回只进剪贴板）。
- **注册/登录/管理员建号响应不再回传明文 key**（改回掩码或仅 `key_issued` 标记；完整 key 只在「创建时显示一次」与「复制（需密码）」两个受控出口出现）。管理员无法查看/复制/删除他人 key。
- **重置密码自动化**：管理员对租户只有「重置密码」——系统自动生成 12 位新密码、立即失效对方所有会话、邮件发给租户本人；新密码永不进界面与 API 响应（SMTP 发真邮件，日志模式写进服务器日志）。管理员不能直接替租户设密码。
- 性能：验签热路径新增一次 HMAC（实测 1000 把 key 规模命中 +3.2µs/请求，未命中反而更快——MAC 索引 O(1) 拒绝）；相对 LLM 请求总耗时可忽略。

### 新增
- **管理员租户视角 key 清单**：管理员把数据视角切到某租户后，设置页显示**该租户**的 key 清单（掩码、只读——无 新建/复制/改过期/删除），服务端强制隔离（普通账号带 tenant 参数一律看自己）。

### 部署
- schema 为**附加列迁移**：容器启动自动迁移，data/ 保留；回滚需恢复升级前备份（旧代码读不了已加列的库）。
- 首启生成 `config/master.key`（0600）：务必随配置保管、勿进备份与发布包；数据目录迁走必须连 master.key 一起，否则服务 fail-fast 拒绝启动。

## [1.0.2] - 2026-11-14

### 新增
- **模型探测（平台表「测试」按钮 = 全量探测）**：逐个探测该平台全部已登记模型（max_tokens=1），可用保留、未授权/不存在自动移除并写回清单，被移除的随时可「拉取模型」补回。全程实时进度（当前模型/逐项结果/剩余个数/进度条），支持中途取消——服务端显式 stop 端点立即终止，取消/断连不写回半截清单。
- 探测判定细分：
  - **401/403 先验 key**：key 能列 `/models` = 单模型未授权（NIM function 级）→ 只移除该模型继续探测；key 真坏（`/models` 也 401）→ 整轮提前停止，一个不删不写回
  - **连不通容忍**：连接级失败（代理抖动/超时）容忍前 2 个，连续第 3 个才整轮快速放弃；连不通的模型进 `connfails` 列表**保留不删**
  - **读超时 ≠ 连不通**：上游响应慢（NIM 冷启动、代理链路慢）按「瞬时」处理——模型保留、不计入放弃计数，不再被 3 个慢模型掐死整轮

### 修复
- 探测弹窗前端 bug：取消按钮事件绑定因选择器漏 `#` 前缀抛 TypeError，点「测试」后不发请求、取消无效（R91 UI）
- 控制台页加 `Cache-Control: no-store`：服务重启后浏览器不再滞留旧 JS（「探测卡开始…、取消不了」的僵尸页根因）
- 探测结束自动清理 job：stop 端点对已结束的探测返回 `stopped:false`，前端可区分「探测在跑 / 没有」
- NVIDIA NIM 瞬态故障（503 content-safety 等）由网关同 key 快速重试吸收；429/5xx 瞬态重试语义统一

## [1.0.1] - 2026-11-09

### 修复
- **Gemini 3.5+ 关思考 400**：`gemini-3.5-flash-lite` 等 3.5+/4.x 模型不认 `reasoning_effort=none`（400 "Request contains an invalid argument"），最低档是 `minimal`。修复两处：
  - 规则表（reasoning.py）按模型代选值：2.x / 3.0~3.4 用 `none`，3.5/3.6/3.7/4.x 用 `minimal`
  - 网关 400 自愈（gateway.py）：规则表没覆盖到的新代模型，400 时自动降级 `none→minimal→去掉字段` 同 key 原样重发一次（400 是参数问题不换 key）

## [1.0.0] - 2026-11-08

首个开源版本。

### 核心能力
- 双协议 × 双协议转发：下游 OpenAI / Anthropic × 上游 OpenAI 兼容 / Anthropic 原生，4 种组合自动翻译（含 SSE 真流式、工具调用）
- 精确 token 统计：主动向上游索取 usage（流式也精确），拿不到才估算并标 `est`；缓存命中 / 思维链 token 分列
- 多 key 轮换 + 冷却：401/429/5xx 自动换 key 重试，出错 key 冷却 60s
- **聚合模型**：一个聚合名（如 `fast` / `best`）映射多条「平台/模型」条目，RR 轮询 + 出错条目 60s 冷却自动切换；对下游暴露为裸名（owned_by=aggregation），条目 ≤20、去重、可 5s 热加载
- 按模型关思考：关闭字段按平台自动选（Ollama / 智谱 / 百炼 / Gemini / Kimi … 实测规则表）
  - **Google 修复**：Google 的 OpenAI 兼容端点不再接受顶层 `google.thinking_config`（发即 400 "Unknown name google"），改走 OpenAI 系 `reasoning_effort`（gemini-3.1 实测 none/minimal/high 全收）；Gemini 3/4 思考模型工具调用的 `thought_signature` 自动补官方哨兵值避免 400，可 `extra.thought_signature_bypass=false` 关闭
- 多账号隔离：邮箱 + 密码，首个注册 = 管理员；第二个起 magic link 邮件确认（HMAC + 30 分钟时效，pending 30 分钟自动清理）
- Web 控制台（单文件零 CDN）：平台 CRUD + 21 家预设模板、一键拉模型、连通性测试、
  概览（今日 KPI / 活跃日历 / 近期活动堆叠图 / 地域访问地图）、用量统计（P95 / TTFT / 缓存命中率 /
  星期×时段热力图 / CSV 导出）、请求日志（全量筛选 + 服务端时间边界 + 分页）
- 下游 key 管理：备注 + 过期（精确到日，当天仍可用）；过期 / 禁用 401 写审计记录；按备注名聚合统计
- 平台级出口代理（http/https/socks5/socks5h）
- 地域访问地图：双离线 GeoIP 库（IP2Region xdb 中国到城市 + GeoLite2 境外到国家），手绘 SVG 中国省地图 + 城市热点 + 省→城市下钻
- 邮箱发信设置：控制台配 SMTP + 发测试邮件；三级优先级（页面 > 环境变量 > 日志模式兜底）

### 部署
- 裸跑 / Docker / WSL / Nginx / Caddy / Cloudflare Tunnel / 子目录 / 自跑 HTTPS
- 上游配置 5s 热加载；SQLite 启动自动加列迁移（旧库直接升级）
- 实测容量基线与推荐规格（见 DEPLOY.md §四）
