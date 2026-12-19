---
applies_to: [services/gateway/src/service/**]
triggers: [原生发送前拒绝, disabled thinking, 工具进度响应]
---

# 原生后端验证、拒绝采集、Thinking 兼容与工具进度

## Scenario: 按账号选择固定 293 原生后端（示例与测试）

> 核心契约见 [service-native-backend.md](./service-native-backend.md#scenario-按账号选择固定-293-原生后端)。

### 5. Scenarios and Examples

- 正常：账号 A 使用 V1，受管 OAuth 账号 B 使用 V2。A 的标准并发 3 支持 3 普通或 6 Haiku。A 的普通 API 与原生 CC 输入由对应的运行时构造。
- 边界：由旧版本创建的 Claude 账号迁移到 V1。count_tokens 沿专用 HTTP 入口。两个账号的内核切换相互独立。
- V1 账号编辑发送 `{"client_system_prompt_policy":"user_reminder"}`。随后普通请求的 `system: "项目约定"` 进入原用户正文后的一次提醒，模型同时收到原生默认系统段。修改 V2 位置时先核对当前生效内核及该绑定的能力，在对应管理字段保存。
- 正常：旧thinking签名首次被拒后，同号降级获2xx；下轮追加普通消息仍携带该历史时首发前降级。错误用法是每轮盲目重试任意400，或在提交结果未知时换号重放；正确处理是只接纳完整明确签名拒绝并限制一次，同号修复失败保持错误。
- 正常：首发使用旧 token，上游返回认证 401 时同账号已有新 token，重发后得到 200。错误用法是对任意 401 强制换票；应核对实际首发凭据，未发现不同的有效 token 时保留原拒绝。
- 撤销：账号 A 的实际出站 AT 明确被撤销且仍是当前凭据，原请求返回 401。同会话的后续请求也排除处于认证停用状态的 A。重新授权成功可恢复 A 的调度资格，其他账号仍由新请求的授权范围和调度规则决定。
- 时钟边界：原120秒信封遇到1275毫秒回拨时可接纳，实际预算为120秒；偏差恰好5秒可接纳，超过5秒拒绝。错误用法是按墙钟反复重算期限或直接等待125秒。正确处理是一次转换并沿同一`Instant`传递。
- 错误用法：原生失败后自动回落 legacy，或复用旧凭据代次的 idle worker。当前请求明确失败，后续作业按当前代次重建。
- 正常：账号启动预热一个进程，首次业务复用同一 PID；预热和重复准备的模型计数增量为0。池容量1时，下游主会话和子代理可共享上游 session，子代理的 parentAgentId 仍指向真实主会话。
- 错误用法：因账号已有准备在途而跳过新代次提示，或把 sender 的旧成功回执直接当作当前 ready。正确处理：保留合并提示，并在发布成功前复核当前绑定与身份。

### 6. Tests Required

- `account_backend_defaults_validate_and_obey_busy_gate`、`historical_backend_migration_and_account_updates_are_independent`：默认/非法值/忙门禁/两账号和回退。
- `native293_saves_and_reports_client_system_prompt_policy` 核对创建、详情、列表、独立保存和解除覆盖。`verify_tui_cold_history.py --ignore-system-prompt` 核对普通与完整 CLI 输入的实际出站及工具回执，加 `--v1-runtime` 验证 V1。
- `native_user_reminder_projects_only_ordinary_messages` 核对唯一落点、重复组装及工具消息边界。`native_real_gateway` 用固定原生程序核对本地 TLS 模型收到默认系统段和一次提醒。
- `native_user_reminder_identifies_moved_system_cache` 核对实际移动的标记。`CCRB_TEST_CACHE_POLICY_ONLY=1` 的隔离 TLS 回归在 `off` 和 `sub2api` 下核对提醒内的显式缓存断点、消息级 `system` 与四个断点的预算。
- `deploy/flower2api/verify_tui_cold_history.py --v1-runtime <固定分发体>` 使用真实公开网关、账号发送器和固定 2.1.293。隔离模型逐项比对省略、空串、空数组、字符串和有序文本块的系统正文、身份计费块及显式工具。将实际生成的完整 CC 正文再次经公开入口投递，核对消息、系统段和工具保真。
- 同一 V1 公开验收核对受支持模型实收的消息级 system、`clear_at`、轮次 effort、缓存断点和功能头。受限模型返回 400 且模型零投递。独立用例核对命名的 `tool_choice` 和完整的 `output_config.format`。
- `native_backend_preserves_account_feature_authorization_without_rewriting`：Fast Mode 授权与客户端 1M 申请分别校验；前端 `npm run build` 及创建/编辑/reset 链路核对。
- `runtime_transport_test` 覆盖私有 POST 鉴权早于正文、原绑定拒绝、过滤上游保留头和实际状态字节保真。`native_execution_logs_error_event_eof_and_deadline` 核对首响应等待与输入管道阻塞分别受原期限约束，并验证输入超时按提交状态未知处理。
- `tests/native_signature_fixture.py`经真实Gateway及回环sender覆盖280/293首次400→2xx、续轮单发、同一实际会话跨账号/版本/模型复用、正文与头部会话关联、不同/缺失实际会话独立判断、失败不学习、独立诊断尝试、普通400/业务透传429/提交未知保持单发和预算耗尽；`native_signature_repair`单测覆盖完整思考前缀、不同会话及变更历史隔离、跨模型复用、新建实例重新学习、7天过期及4096项上限。
- 同一回环夹具用首发屏障模拟在途换票，断言 280/293 各以旧、新凭据依次向同账号发送，正文相同，200 及再次 401 均为两次尝试。覆盖凭据未变、裸 401、其他错误类型、缺上游观察及期限耗尽时单次发送并保留首次关联 ID。
- `tests/native_signature_fixture.py` 用双候选覆盖完整撤销、无上游观察、超长响应、普通 401、同账号换票及恢复后的 429 和再次撤销。核对重复请求、受限令牌、既有封禁终态以及重新授权后实际使用的新凭据。`tests/native_rate_limit_fixture.py` 继续覆盖一般 429 的原调度策略。
- `native_real_binary`、`native_real_gateway`：实际附件、独立 TLS/CCH、HTTP/SOCKS、多值白名单、工具/thinking、主子会话、单次发送、取消/代次和诊断来源。跨平台备用实现编译验证明确 503。
- `rejects_wrong_environment_and_arbitrary_target`覆盖回拨1275毫秒、5秒偏差边界/超界、过期及临近截止的剩余预算；`native_real_binary`覆盖暖进程到期后的零业务投递。离线驱动在子阶段断言前保存可选实收摘要，失败报告由合成缺失二进制故障注入核验。
- `native_real_gateway`：首次只读绑定503后的启动补偿、零模型预热、首次同PID、在途提示后绑定故障仍继续准备、准备完成时换代拒绝、凭据轮换旧PID退出、真实主/子会话映射与观察对应。使用隔离网络及合成 TLS，不触发真实账号模型。
- `ownership_return_is_atomic_idempotent_and_old_reply_cannot_reopen`断言交接 finish 与同操作重放产生原生就绪通知；`test_account_runtime.py`覆盖只读休眠/缺失、绑定归属/代次及通知去重/失败补偿。分发体缓存覆盖同大小改写且恢复mtime、chmod及inode替换后拒绝/重验；取消覆盖提前登记、等待初始化与跨代次隔离。


## Scenario: 原生发送前拒绝原因与入站正文采集

### 1. Scope / Trigger

- 修改固定280/293输入拒绝、sender错误投影、请求级诊断及管理员证据读取时适用。输入400/422可在attempt_count=0发生，不能只依赖尝试记录保存原因或正文。

### 2. Signatures

- `BridgeError(code,message,status,diagnosticCode?:NativeRejectionReason)`保留既有业务code/status；`nativeErrorDiagnostics`将固定细分原因投影到既有causes首项code，JSON六字段结构保持兼容。
- `RequestDiagnostic.native_rejection?:{reason:Option<String>,capture_id:String,capture_status:String}`沿summary_json保存，历史缺字段为空；不新增数据库列。
- sender私有头`x-v3-native-rejection`和`x-v3-native-rejection-capture`仅携带固定原因与queued/disabled/dropped。网关消费后移除；真实上游返回的同名头在sender过滤，不能伪造本地拒绝。
- 复用`GET /admin/request-diagnostics/:request_id/captures/:attempt_id`，路径末段可匹配该请求native_rejection.capture_id；读取前仍核对请求、账号及采集UUID归属。

### 3. Contracts

- 固定原因目录包括native_entrypoint_unsupported、native_version_mismatch、native_billing_invalid、native_metadata_invalid、unsupported_body_field、unsupported_message_field、unsupported_system_block、invalid_message_role。TS、Rust与共享fixture同步；未知原因保持缺失，不复制任意异常文本。
- sender在cc_prepared之前收到error事件时，经既有有界后台队列保存`stage=ingress_rejected`快照。复用会话映射前已冻结的脱敏HTTP逻辑正文及原始长度/SHA256，入口上限1MiB，超限标记截断。debug及账号内容采集目录共同门控；info在复制前返回disabled。取消份数限制；拒绝证据使用`.rejected.json`标识，正常快照容量轮转不得删除它，沿共同1GiB预算和七天读取期限，容量政策由settings-database.md所有。
- 拒绝快照的body为空字符串、headers为空数组、original_body_bytes/original_body_sha256为null；实际入口只位于ingress。cc_prepared与wire_final阶段为unavailable，不创建上游attempt，不保存运行时错误全文。Python读取器和runtime_bridge同时识别该阶段并保持账号归属验证。
- 请求级摘要保留当前选择对应的拒绝归属；重新选择账号和最终成功时清除过期拒绝摘要。管理员页面显示固定原因、采集状态和“查看入站请求”；默认展示入口，未发生的组装阶段保持缺口。旧记录缺字段继续可读。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| debug、采集开启、原生输入400/422且尚未组装 | 请求级原因及入口证据可读，attempt_count=0 |
| info或账号采集关闭 | 原因可读，正文disabled/summary |
| 后台队列繁忙、文件缺失或过期 | 独立显示dropped/missing/expired，业务响应保持 |
| 错请求、错账号、任意采集UUID或未鉴权读取 | 拒绝访问 |
| ingress_rejected携带非空出站正文或完整组装/TLS声明 | 读取校验拒绝 |

### 5. Scenarios and Examples

- 正常：消息角色在输入层返回400，详情显示“消息角色不符合当前接入格式”，零尝试记录通过capture_id读取脱敏入站；凭据替换为[REDACTED]。
- 基础：旧内核省略细分原因时保持原错误码和状态；旧记录缺native_rejection仍按原详情渲染。
- 错误用法：为了读取失败正文补造一次上游attempt，或把入站正文标记为cc_prepared。正确处理是请求级关联ingress_rejected，并明确标记组装和TLS未发生。

### 6. Tests Required

- runtime的native-error-diagnostics及共享fixture：固定原因沿事件传递，原code/status保持，任意文本及未知扩展被过滤。
- native_error、native_runtime、diagnostics单测：原因私有头、输入错误状态、零attempt持久化、成功清除及历史兼容。
- native_capture与orchestrator/test_native_capture.py：脱敏入口/原始hash、info门控、账号隔离、伪造出站阶段拒绝和有界读取。
- `verify_rejected_request_ui.py`：400/422×1280/390视口，无attempt时可读取入口、具体原因可见、空组装阶段明确缺口，真实模型请求为0。


## Scenario: Native 顶层 disabled thinking 兼容

### 1. Scope / Trigger

修改 `rewrite_disabled_thinking_enabled/models`、native Messages 正文副本或相关重试时适用。该兼容沿原有显式设置执行。

### 2. Signatures

- `DisabledThinkingRewrite { enabled: bool, models: Vec<String> }`；`should_rewrite(&self, &Value) -> bool` 共用开启条件与精确匹配规则。
- `rewrite_disabled_thinking_to_adaptive(&mut Value, &DisabledThinkingRewrite)` 为 crate 内共用的最小改写入口。
- `forward_native_messages` 与 `forward_native_messages_once` 接收原请求冻结的 `&DisabledThinkingRewrite`。
- `GET/PUT /admin/settings` 沿既有字符串键 `rewrite_disabled_thinking_enabled`、`rewrite_disabled_thinking_models`，保存后调用 `reload_disabled_thinking_rewrite`。

### 3. Contracts

- 出厂开关为false，默认名单为 `claude-fable-5`，管理员已有选择保持。模型按完整字符串相等匹配；后缀、大小写及别名不做隐式扩展。
- 根请求在账号选择循环前冻结开关与模型名单，首次发送、429退避/换号及签名修复共享该配置；后续根请求使用热加载后的配置。
- 仅开启、名单命中且顶层 `thinking.type=disabled` 时改为 `adaptive`，允许模型自适应思考。其他子字段与历史 signed thinking 块沿原合同保持。
- native沿既有会话映射取得业务副本，仅命中时取得可变所有权；原始body/header、真实会话与ingress诊断保持调用方来源。改写后的副本进入原生构造、cc_prepared和最终CCH，原始入站与实际出站分别核对。
- 既有签名修复可以删除顶层thinking及相关依赖，兼容规则只处理仍存在的disabled；不得因启用兼容而恢复被签名修复删除的字段。
- 普通API的原生disabled保留适配继续按运行时合同执行。该兼容在网关修改业务正文，复用既有私有协议与固定280/293执行体。
- 实际上游拒绝原因与兼容效果后续观测；本轮按原生构造和隔离TLS发送验收。模拟拒绝不得标成真实上游复现。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 开关关闭、名单为空或完整模型名未命中 | 保持既有输入语义 |
| 命中且顶层type为disabled | 仅改为adaptive |
| thinking省略、其他类型或形状 | 沿既有构造与校验规则处理 |
| 发送期间管理员切换开关或名单 | 当前根请求各次发送继续使用冻结配置 |
| 签名修复已删除顶层thinking | 保持修复结果 |
| 原生无法表达显式参数组合 | 沿既有明确错误返回合同处理，不静默删字段 |

### 5. Scenarios and Examples

- 正常：管理员开启并配置完整模型名，调用方提交disabled，ingress记录disabled，cc_prepared及TLS实收为adaptive。
- 边界：名单为 `claude-fable-5`、请求为 `claude-fable-5[1m]`，完整字符串未命中，保持原输入；一次请求收到429后关闭开关，该请求重试仍沿原配置，下一请求采用关闭状态。
- 错误用法：修改原始入站对象、模糊匹配模型，或在签名修复后补回thinking。正确处理：仅修改业务副本、精确匹配，并保持签名修复的字段删除结果。

### 6. Tests Required

- `service::rewriter::tests` 的disabled_thinking用例覆盖开关、精确模型含后缀、字段形状、附加子字段、历史签名、缓存与CCH。
- `CCRB_TEST_THINKING_ONLY=1` 的 `native_real_gateway` 使用280/293实际执行体，共33次模型发送：普通API与完整原生输入、开启/关闭/未命中/再次关闭、ingress与cc_prepared、缓存和TTL、签名修复及学习后首发、429期间配置冻结；逐次核对TLS实收CCH及源版本。
- `cargo test --locked`、`cargo fmt --check`、运行时类型及单元/隔离联调验证；制品必须匹配当前固定清单，实际验证副本与交付补丁分别核对。



## Scenario: 工具进度的原生与本地响应

### 1. Scope / Trigger

- 修改 `/v1/messages` 的本地工具进度回包或供外层计费网关使用的回执时适用。

### 2. Signatures

- `agent_summary_response(summary: String, model: &str, streaming: bool) -> Response`
- 成功的本地进度响应为 HTTP 200，响应头 `X-Flower2API-Local-Response: agy_agent_summary`。

### 3. Contracts

- 鉴权、固定摘要模板与工具结果配对、可用候选校验通过后，本地标签分支生成回执。此时上游模型尝试为 0。此分支属于 AGY。V2 进度须匹配当前主体、显式会话、可访问的 V2 账号及原先登记的完整工具组。
- V2 原生模式沿原账号、原模型和原始 Messages 输入独立推理，复用常规发送准入、缓存与用量采集。真实工具回执由原进程单次认领。账号发送器通过 `agent_summary_protocol=1` 宣告支持。未升级的发送器在独立准备前返回 503，正在等待的原工具组可继续。
- JSON 返回文本、`stop_reason=end_turn` 和明确的零输入、零输出、零缓存读取用量。SSE 在 `message_start` 和 `message_delta` 都提供相同的零用量，并以 `message_stop` 收尾。
- 外层计费网关从受信任渠道的实际响应中取得回执，用它区分明确零用量与缺失用量。只有本地进度标签成功响应携带此值。该值按已有线协议固定。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 本地模式下进度标签匹配且账号可用 | HTTP 200、局部生成的标签和回执 |
| 本地进度标签匹配但候选为空 | 503 |
| 普通模型响应 | 模型内容和供应方用量 |

### 5. Scenarios and Examples

- 正常示例。匹配后台摘要的工具历史在本地生成 `Reading sample file`，两种响应形式都携带回执。
- 误用示例。给普通生成的空用量帧添加回执会把缺失用量解释为零消费。应由成功生成标签的本地分支签发回执。

### 6. Tests Required

- `agent_summary_response_provides_local_receipt_and_zero_usage` 核对流式及非流式的回执、内容、零用量与完整终态，并验证普通生成响应头。
- `verify_tui_cold_history.py --agent-progress <sample.json>` 使用固定 2.1.293 从隔离模型录得的真实父子轮和回执，以及现有服务支持的完整进度模板。在父轮的 `Agent` 和子轮的 `Read` 均等待原回执时，经公开入口核对 SSE/JSON、用量和一次 CLI 直发。历史本地进度设置的两个值均用同一模型路径。进度完成期间父子原档与工具登记保持，原回执各成功一次，异主体、异会话及重复回执为 400。测试通过隔离模型收件核对正文，最终 TLS 写出未采集。

