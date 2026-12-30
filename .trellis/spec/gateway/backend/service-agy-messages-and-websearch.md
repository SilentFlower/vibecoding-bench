---
applies_to: [services/gateway/src/service/gemini.rs, services/gateway/src/service/gemini/**]
triggers: [反重力Messages, AGY WebSearch, 自动压缩阈值]
---

# 反重力 Messages、WebSearch 与自动压缩阈值

## Scenario: 反重力 Messages 与 WebSearch

### 1. Scope / Trigger

- 修改 Flower2API 的 Anthropic Messages 到反重力 Gemini 转换、会话或工具续轮、独立搜索执行及来源过滤时适用。账号、凭据和环境许可沿[账号环境共同合同](../../orchestrator/backend/v3-agy-runtime-core.md#scenario-agy账号运行环境与gemini业务接入)。

### 2. Signatures

- 已鉴权的 `POST /v1/messages` 按正文中的 `gemini-*` 模型进入反重力。`stream: true` 返回 Anthropic SSE，缺省返回 Anthropic JSON。目录模型与账号权限沿现有 Gemini 准入校验。
- 普通 Messages 请求可带 `thinking: {"type":"enabled","budget_tokens":<正整数>}` 或顶层 `output_config.effort`。思考选项作为网关内部的档位偏好，生成正文沿原有 Gemini 形状。
- 唯一工具声明 `{"type":"web_search_20250305","name":"web_search"}` 对应单条用户查询、显式选择 WebSearch 或带 Claude Code 搜索前缀的查询时，解析最后一条用户消息的文本及可选的 `allowed_domains` 或 `blocked_domains`。兼容 Claude Code 的 `Perform a web search for the query: ` 前缀。
- 发送器私有 `POST /internal/agy/search` 使用已有 `AgySubmission`、Bearer 和环境归属。远端隧道仅对 AGY 绑定开放此 POST，按原代次核对并转发状态及流。操作正文为 `{"query":<非空字符串>,"previous_request_id":<原作业 UUID 或 null>}`。监督器命令为 `search`，成功时先发 `search_result`，再发同请求的 `job_finalized(status=completed)`。

### 3. Contracts

- 顶层 `system` 和归属全局的历史系统文本按顺序构成 Gemini 的 `systemInstruction`。同一用户轮中，遇到已通过 `tool_use_id` 找到原调用的工具结果后，后续的 `messages[].role = "system"` 文本归入该轮，适用于 Read 截断提示、后台任务通知和其他补充文本。已有用户内容时，以 `UserPromptSubmit hook additional context: ` 开头的钩子文本同样归入该轮。
- 下一条 `assistant` 消息或历史末尾结束当前用户轮。将该轮已收集的补充按原顺序作为 `text` Part 追加到最后一条用户内容，分批工具结果排在补充文本之前。字符串和文本块数组采用同一投影。重发历史时按同一规则复用旧轮位置。其余历史系统文本归入 `systemInstruction`。
- 媒体附件（图片、4 种原厂视频 `video/mp4` / `video/webm` / `video/quicktime` / `video/x-msvideo`、PDF）与 Messages `image`/`video`/`document` 块（`base64` 统一按 `media_type` 裁决、不按块名强卡 MIME 大类；`document` 另支持 `text/plain`，非 `base64` 来源 400）及 `tool_result` 媒体统一由 `requested_media` 采集。Gemini 入口 `BODY_LIMIT` 为 `64 MiB`；目录解码 `decode_media_support` 规范化键名并按 `精确键 > type/* > */*` 匹配；视频仅验非空字节且不增旧内核能力门禁。入口不硬编码 10/50 MiB 单文件上限，改为在 V2 `attach_images()` 实时扫描底部编辑框 `couldn't attach <file>: media too large:` 秒级返 400 `AGY_MEDIA_TOO_LARGE`（`public_input_field` 投影 `functionResponse.parts/result` 嵌套路径，Messages `AgyInput` 附结构化 `error.code`/`error.field`）；热工具轮在结果交付前遇 `AttachmentTooLarge` 时关闭脏进程、落盘本批前 `empty` 检查点（不写 `unresolved`）并发 `before_send` 拒绝，网关 `retire_missing_source` + `restore_unsent` 归还回执（匿名收口热源在 `begin_history` 直接置 `independent_history=true`），支持缩小附件重提。PDF 按 `image/png` 能力准入，受 `agy_pdf_render_protocol=1` fail-closed 门禁保护，由隔离 `python3 -I -B` 子进程按单轮 10 份/100 页/32 MiB/45s 预算渲成 PNG（用户/冷历史/停放走 `attach_images()`，热 `tool_result` 锁外渲染后经忙态 `steer` 挂图零重启送达，禁降级裸 base64）。普通函数调用和工具回填按 `tool_use_id` 对应，续轮补回真实模型签名。
- 正整数手动预算优先，沿 Gemini 的预算区间选择低、中、高档。否则 `effort` 的 `low`、`medium`、`high`、`xhigh` 对应同名档，`none` 和 `minimal` 对应低档，`max` 对应 `xhigh`。基础模型优先尝试目标档位，再用原来可接单的同系目录候选。显式型号按精确名称匹配。工具续轮复用原账号和实际档位。思考 token 数由所选原生型号决定。
- AGY 返回的栅格图片 `inlineData` 按源 MIME 与 Base64 数据生成 Markdown 图片文本。Messages JSON 使用 `text` 内容块，SSE 使用 `text_delta`，都保留原 Part 顺序。原生 Gemini JSON 和 SSE 保留 `inlineData` 结构，原生 `thinkingConfig` 沿账号环境共同合同。
- 会话依次使用正文中合法的显式值、`X-Claude-Code-Session-Id`、`X-Session-Id`。网关在反重力域内结合 API 令牌派生选号键，管理诊断显示原始 Session ID。待回填轮须同令牌、公开模型和查询，并仍持有未到期的物理工位。搜索子请求的执行键可匹配原轮的执行键或基础公开键，以承接未携带压缩摘要或 `agent-id` 的搜索回调。带独立 `agent-id` 的请求使用自己的派生键，找不到匹配轮时独立搜索。同一查询匹配多个原轮时返回 409。
- 发送器以当前 1.5.20 内核的 `-p` 和 `stream-json` 输入、输出执行 `search_web`。只读取本次成功工具步骤的 SQLite 轨迹结构，使用原生标题和 URL。`search_result.result` 包含 `sources` 数组和 `usage` 对象。网关核对私有流的请求和账号归属，并在 `completed` 终态后交付同 ID 的 `server_tool_use` 和 `web_search_tool_result`。每次公开成功响应的 `usage.server_tool_use.web_search_requests` 为 `1`。
- 原工具轮的相同查询串行取得回执。成功回执可重读，每次在回包时筛选来源。搜索处理分支在收到私有成功响应前遇到切流时清除本次占位。提交错误、私有 HTTP 拒绝、已核对的监督器拒绝，以及已核验的 `job_finalized(status=error|failed|cancelled)` 且未产出任何 `search_result` 的非成功终态也释放占位允许同轮重试（仍对外返回 HTTP 502，绝不返回 200）。收到私有成功响应后切流、断流、未知终态、`completed` 缺失合法回执或已产出结果却未正常收口时，保留原轮的防重占位，同查询重读返回 502。客户端断开导致处理任务被直接释放时，一旦进入实际发送阶段（含响应头到达前）均不直接同步清空占位：未观察到 `search_result` 时异步复用 `/internal/agy/cancel` 终态对账，仅当发送器确认非成功终态且 `search_result_emitted=false` 时释放占位；已观察到 `search_result`、对账回报已完成/已出结果、旧发送器返回 204 或对账超时时严格保留占位。
- V2 独立搜索占用本账号的一个物理名额。原工具轮等待回填时，搜索核对原调用方、模型及查询，并借用原名额。原进程继续回填或因取消退出前，搜索须交还该名额。原轮取消搜索后最多等到自身截止再加 `SEARCH_STOP_SECONDS=5` 秒的收尾时间，超时即释放原进程名额，不无限等待。
- 普通 Messages 生成忽略可选 WebSearch 声明，保留普通工具与原历史。调用方通过 `tool_choice` 指定 WebSearch 时，以独立搜索形态接受。常规生成中指向已筛除声明的显式选择返回 400。
- 来源规则按域名和子域匹配。固定原版对 `vertexaisearch.cloud.google.com` 的 Google 跳转只保存跳转地址和标题。存在非空允许域或禁止域列表时省略这类链接。无域名规则时保留原链接。来源标题仅用于显示。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| Messages 思考选项缺省或无法映射 | 使用该模型原有的目录选号规则 |
| Messages 图片 MIME 不受支持或 Base64 无效 | 省略该图片 Part，记录脱敏告警，保留其余内容 |
| 空查询、无效域名或同时声明允许域与禁止域 | HTTP 400 |
| 同一活跃会话存在待回填搜索工具，查询与原工具参数失配 | HTTP 400 |
| 普通追问同时带可选 WebSearch 和 Read | 正常生成，Read 留在实际工具目录 |
| 混合目录强制选择已筛除的 WebSearch | HTTP 400，使用独立查询时进入受管 WebSearch |
| 成功回执的来源在公开响应中为空 | HTTP 200，`web_search_tool_result.content` 为 `[]`，`web_search_requests` 为 `1` |
| 切流取消或发送等待超时 | HTTP 503 |
| 隧道或发送器 HTTP 409、429、503、504 | 保留原 HTTP 状态 |
| 其他私有非 2xx 响应（含 400、401、403、404、500、502）或发送连接失败 | HTTP 502，诊断保留失败阶段，私有 HTTP 失败记录原状态 |
| 监督器拒绝原工具关联、作业重复登记或会话忙 | HTTP 409 |
| 监督器拒绝过期凭据或不支持的操作 | HTTP 503，私有提交格式被拒绝时使用 HTTP 502 |
| 私有流中断、超时、回执归属失配、缺少终态 | HTTP 502 |
| 原作业失败、取消，或 `completed` 后仍无可核验成功回执 | HTTP 502 的 Messages 错误对象 |

### 5. Scenarios and Examples

- 两轮工具回填后分别追加运行状态和 `<task-notification>`。提前合入全局系统指令会改写缓存前缀。每段补充应随对应工具轮发送，后续回放中旧轮的位置固定。
- 手动预算 1024 优先匹配同一基础型号的 `-low`。目录缺少目标档位时，按原候选选择实际可用型号，实际命中以请求诊断为准。直接指定 `-low` 时按该精确型号选号。
- 原生发送器的生成请求接受默认或 `TEXT` 模式。要求 `responseModalities: ["IMAGE"]` 会收到字段级 400。Messages 只投影模型实际回传的图片。真实出图需在有授权的环境按固定 AGY 和目录型号验证。
- 正常查询 `IANA Example Domains`。声明 `allowed_domains: ["iana.org"]` 时保留 `www.iana.org` 直链。声明 `blocked_domains: ["iana.org"]` 时过滤该直链。
- 压缩后的主轮等待搜索时，未附摘要的回调按基础公开键借用原工位。带不同 `agent-id` 的独立子代理查询由自己的准入处理。
- `search_result` 含可核验的 `sources: []` 时，Claude Code 收到一次搜索的空结果。只有 `job_finalized(status=completed)` 或收到 `job_finalized(status=error)` 时均返回 502。两个场景都缺少可交付的搜索回执，HTTP 200 会触发外层渠道按成功请求计费。
- 把 Google 跳转域填入允许列表无法确认来源站点。需要域名约束时应声明来源站点域名，回包仅包含同规则匹配且来源域可核对的结果。

### 6. Tests Required

- `messages_prompt_hook_*` 核对两种钩子文本形状的 `systemInstruction` 和历史前缀，以及普通系统提示和分批工具结果的顺序。
- `messages_tool_result_system_supplements_keep_the_cached_prefix` 核对四轮累积历史中的两批任意补充、工具回填 ID、`systemInstruction` 和已发送的消息前缀。`messages_read_truncation_notice_keeps_its_position_across_tool_turns` 核对 Read 截断提示及普通用户轮的系统归属。`verify_agy_native_loopback.py --messages-search` 核对截断提示和后台任务通知在实际出站中唯一出现、排在原工具结果之后且维持原顺序。
- `verify_agy_native_loopback.py --image <离线测试镜像> --messages-search` 核对来源直链与跳转、允许域与禁止域、无域规则、重复查询、账号和工具回填 ID、有效空结果、原作业失败及取消清理。`--tui-search` 核对 V2 的同查询重读、原工具回填、空结果和失败状态。
- `optional_websearch_keeps_messages_and_caller_tools` 核对普通追问的 Read 目录、独立搜索和显式选择的受控错误。
- `test_search_relay_requires_an_agy_binding_and_post` 核对远端 AGY POST 转发、CC 绑定拒绝和 GET 拒绝。网关 `websearch` 单测核对派生键隔离、已关闭或过期原轮、私有状态、监督器拒绝、私有成功响应前后的切流、错误回执防重、成功来源和用量。
- 同一回环核对思考选号、目录缺档、显式档位和改 effort 后的同账号工具续轮。用同一图片源核对 Messages JSON 和 SSE 的 Markdown 数据及顺序，以及原生 Gemini 两种响应的原始 `inlineData` 和终态。
- 加 `--claude-code <可执行文件>` 核对真实客户端 `searchCount=1`、来源链接和后续生成。真实 Google 联网由有授权的测试账号单独验收。


## Scenario: AGY 账号自动压缩阈值

### 1. Scope / Trigger

- 修改 AGY 账号的 `agy_auto_compact_override`、V2 私有信封阈值字段、绑定能力位 `agy_auto_compact_protocol`、1.5.20 V2 起进程环境或热进程复用判定时适用。V1 与已退役的 1.5.9 不支持该设置。

### 2. Signatures

- `POST /admin/accounts`、`PUT /admin/accounts/{id}`、账号详情和列表使用 `agy_auto_compact_override: string`。新建 AGY 账号省略该字段时默认 `100%`（`DEFAULT_AGY_AUTO_COMPACT_OVERRIDE`），显式提交或清空为空串表示沿用 AGY 原厂阈值（新模型约 512K）。Claude 账号的管理响应不含该字段。
- `model::account::normalize_agy_auto_compact(value: &str) -> Option<String>`：去除首尾空白，`k`/`m` 统一大写；空串返回 `Some("")`，非法写法返回 `None`。错误文案常量为 `AGY_AUTO_COMPACT_INVALID`。
- SQLite 迁移 `gateway.agy-auto-compact.25` 与 PostgreSQL 初始化增加 `agy_auto_compact_override TEXT NOT NULL DEFAULT ''`；兼容数据迁移 `gateway.agy-auto-compact-default.31` 一次性将既有留空 AGY 账号升为 `100%`（SQLite 事务内 `NOT EXISTS`、PostgreSQL 幂等台账标记，保留显式清空后的重启动幂等性），见 [迁移登记](settings-database.md)。
- 私有绑定中的 `agy_auto_compact_protocol=1` 表示账号发送器可透传、已选 V2 内核可注入阈值。`AgySubmission.auto_compact_override: Option<String>` 使用 `skip_serializing_if = "Option::is_none"`；发送器把它写为监督器提交的 `auto_compact_override`。
- 1.5.20 V2 内核：`auto_compact.normalize(value) -> str`、`interactive.AUTO_COMPACT = True`、`Terminal(..., resume, compact='')`、`Conversation(..., compact='')` 与 `run_turn(..., compact='')`。诊断字段 `tui_diagnostic.auto_compact_override`（实际应答进程的阈值，空串为原厂默认）与 `tui_diagnostic.compact_restart`（因阈值变化换进程时为 `true`）。

### 3. Contracts

- 取值只接受三种写法：正整数 token 数 `^[1-9][0-9]{0,7}$`、简写 `^(0|[1-9][0-9]{0,4})(\.[0-9]{1,3})?[KM]$` 且数值大于 0、百分比 `^([1-9][0-9]?|100)%$`。网关、管理页与监督器使用同一规则；网关保存规范值，监督器只接受规范值。
- 网关在 `prepare` 与 `prepare_existing_binding` 读取账号时冻结阈值：能力位为 1、请求后端为 `agy_tui` 且账号值非空，`PreparedTransport` 才持有该值。只有 `AgyOperation::Generate` 写入私有信封；搜索与预热不携带。字段省略时信封与旧版逐字节一致，旧发送器的 `deny_unknown_fields` 不受影响。
- 编排器只在镜像标签 `vibebench.agy-auto-compact-protocol="1"`、V2 后端且已选内核清单含 `auto_compact.py` 时写入能力位。
- 监督器在 `validate_submission` 之前取出并校验 `auto_compact_override`，缺省视为空串。起新进程时，有值写入 `AGY_CLI_AUTO_COMPACT_OVERRIDE`，空值不设置。会话沿用的旧登记内核没有 `AUTO_COMPACT` 时按原厂默认启动。
- 复用空闲热进程前比较该进程启动时的阈值与本次请求值。不一致时关闭旧进程，由新进程以原生 `--resume` 接续同一会话，会话 ID、历史与工具归属不变，并在诊断记录 `compact_restart=true`。保存配置不主动重启空闲进程。
- 待回填工具批次只能由原进程接收：热续回填沿原进程交付，诊断记录原进程阈值；中断恢复的 `required_actor` 不因阈值差异判为不可复用，避免返回 `agy_tui_session_uncertain`。批次结束后的下一轮再换进程。
- AGY 没有完全关闭自动压缩的开关。超过模型上下文窗口的值由原厂处理，断网回环以 `5M` 验证进程正常启动并应答，网关不另设上限。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 管理端提交 `0`、`0K`、`120%`、`abc`、九位以上数字或非字符串 | 400，提示三种写法 |
| Claude 账号创建或更新提交该字段 | 400「自动压缩阈值仅适用于 AGY 账号」 |
| 局部更新未提交该字段 | 保留已存阈值 |
| 绑定缺少能力位、非 V2 后端或账号值为空 | 私有信封省略字段，监督器按原厂默认启动 |
| 私有信封携带空串或非规范值 | 发送器拒绝「AGY自动压缩阈值无效」 |
| 监督器收到非规范值 | 起进程前拒绝 `invalid_auto_compact_override` |
| 空闲热进程阈值与本次不同 | 关闭旧进程，新进程 `--resume` 接续，`compact_restart=true` |
| 待回填工具批次期间改值 | 原进程交付本批结果，下一轮换进程，不返回 409 |

### 5. Scenarios and Examples

- 账号保存 `800k` 后回读 `800K`。同一会话下一轮由带 `AGY_CLI_AUTO_COMPACT_OVERRIDE=800K` 的新进程 `--resume` 原会话应答，诊断显示 `800K · 阈值变化后已换进程接续`；再下一轮复用该进程。
- 清空阈值后，下一轮换回不带该变量的进程，诊断阈值为空串，管理页显示「AGY 默认」。
- 工具等待期间改为 `90%`：回填仍由 `800K` 的原进程完成，之后的新问题才由 `90%` 的新进程接续。
- 错误用法：在网关之外把阈值放入 `system_prompt_policy` 或在信封中总是写 `auto_compact_override: ""`。前者混入系统词回执核对，后者让旧发送器以未知字段拒绝。正确做法是独立的可选字段，空值省略。

### 6. Tests Required

- `agy_auto_compact_override_is_an_independent_account_setting` 核对两个 AGY 账号独立保存、规范化、非法值、局部更新保留、清空、详情列表读回与 Claude 账号拒绝。`agy_auto_compact_migration_preserves_saved_threshold` 核对迁移默认值与重跑保留。
- `agy_auto_compact_override_is_optional_and_normalized` 核对规范化矩阵、省略字段时信封不含该键、非规范值被拒。`tui_diagnostic_survives_a_finished_http_attempt` 核对诊断字段解析与非规范值丢弃。
- `test_tui_auto_compact_override_starts_process_and_restarts_idle_session` 核对监督器校验、PTY 环境注入、改值换进程、热续回填沿原进程、清空与单轮路径。`test_auto_compact_binding_requires_image_label_and_registered_kernel` 核对标签、V2 内核与 V1 内核三种绑定。
- `verify_agy_native_loopback.py --auto-compact` 在断网容器使用真实 AGY 1.5.20 核对进程环境、换进程后原生会话不变、`5M` 可启动、工具等待期间改值和能力缺失回退。`verify_agy_accounts_ui.py` 核对保存、回读、非法提示与 390px 布局。

