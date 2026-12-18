# cc2api Backend Service Architecture

## 适用范围

本文件约束 `services/gateway/src/` 的 Rust 后端结构：

```text
src/main.rs
src/handler/
src/middleware/
src/model/
src/service/
src/store/
src/tlsfp/
```

## 分层契约

- `main.rs` 只负责装配：加载 `Config`、初始化 tracing、注册 SQLx Any driver、初始化 DB/cache/store/service、启动后台 poller、构建 router。
- `handler/router.rs` 负责 HTTP 路由、DTO 解析、管理 API 返回形状和静态资源 fallback，不把复杂业务逻辑塞进 handler。
- `middleware/auth.rs` 只处理管理端 Bearer 密码认证；网关 API token 鉴权留在 `gateway_fallback` 进入 `TokenStore` 查询。
- `model/` 是 DB/API 共享结构。新增字段要同步 store 映射、前端类型和迁移。
- `service/` 放业务逻辑：账号调度、Gateway 转发、OAuth、usage poller、telemetry、rewriter、version profile。
- `store/` 放持久化与缓存抽象。不要让 handler 直接写 SQL。
- `tlsfp/` 和 `craftls/` 是 TLS 指纹链路，改动要按协议/抓包任务处理。

## Claude 账号旧转发配置退役

### 适用范围

账号创建、热更新以及 V1 消息、Token 计数和客户端遥测均使用此合同。

### 接口

管理入口为 `POST /admin/accounts` 和 `PUT /admin/accounts/:id`。列表和详情共用新的账号数据结构。

### 行为

`billing_mode`、`allow_1m_models`、`auto_telemetry` 及模拟发送次数和过期时间退出回显。历史库保留兼容列。旧表单中的三个配置键在更新类型判断前被忽略。客户端发来的真实遥测走原有非生成请求转发。

### 输入与结果

| 输入 | 结果 |
| --- | --- |
| 旧账号申请 1M | `anthropic-beta`、正文 `betas` 或模型后缀 `[1m]` 均由 V1 接收，运行时与上游决定最终结果 |
| 同时申请未授权的 Fast Mode | V1 在发送前返回 400 |
| 客户端遥测遇到上游错误 | 返回上游错误，历史开关值对结果无影响 |

### 示例

旧客户端发送 `{"name":"研发","auto_telemetry":true}` 时仅更新备注。若需要查看模型用量，应读取现有用量统计。模拟遥测的历史计数不能作为模型调用次数。

### 回归

`native_v1_requested_1m_roundtrip` 验证两种历史白名单的正常响应和上游拒绝。`retired_account_options_preserve_real_telemetry` 通过公开路由验证真实遥测成功和错误。账号浏览器回归覆盖手工新建、授权后创建及编辑保存。

## Scenario: 按账号选择固定 293 原生后端

历史后端键native293现为280/293自动匹配。新增私有版本字段、选择冻结、版本池与部分可用合同见[双版本自动选择](../../runtime/backend/runtime-contract.md#scenario-双版本自动选择与独立来源准入)；下文既有生命周期继续适用。

### 1. Scope / Trigger

- 账号管理、Gateway Messages 分流与 V3 sender 原生池属于跨层合同。实现依据为 `model/account.rs`、`handler/router.rs`、`service/{gateway,native_contract,native_runtime,runtime_transport}.rs` 及账号前端。

### 2. Signatures

- 账号 DTO/模型使用 `request_backend: String`。Claude 新建和编辑提供 `native293|tui_v2`。省略值与旧客户端创建时的 `legacy` 归入 V1。AGY 继续以 `legacy` 作为持久占位。
- `POST /admin/accounts` 和 `PUT /admin/accounts/{id}` 使用 `client_system_prompt_policy`。V1 的读写动作包括 `replace|ignore|user_reminder`。列表和详情投影当前生效内核对应的动作。
- `PreparedTransport::native_ready(&self) -> Result<(), AppError>`；`submit_native(self, submission: NativeSubmission, ttfb_timeout: Duration) -> Result<reqwest::Response, AppError>`。
- 服务鉴权的 `GET /internal/native/status` 返回 `raw_input_protocol:1,version,environment_id,generation`；`POST /internal/native/messages` 接收 `NativeSubmission`。
- 零模型接口：`POST /internal/native/prepare` 接收 `NativePreparation`，`POST /internal/native/prepare/cancel` 接收 `NativePreparationControl`；均沿用当前 sender 私有鉴权和绑定校验。
- 管理接口 `GET|POST /admin/accounts/:id/native-preparation` 分别查询状态、合并准备提示；POST 返回 `queued:true,preparation`，不等待加载。`GET /internal/v3/transport/:id?wake=false` 只解析已运行绑定，缺失/休眠返回 null。
- `NativePreparation` 字段：`account_id:i64,environment_id:String,generation:u64,preparation_id:UUID,deadline_unix_ms:u64,bearer,device_id,account_uuid?,organization_uuid?,email,concurrency:i32`；取消合同仅含前四个归属字段。准备响应包含 `state,account_id,environment_id,generation,preparation_id,version,raw_input_protocol,pid?,idle_workers,reused`。
- `NativeSubmission` 字段为 `request: PreparedRequest,input: Value,bearer,device_id,account_uuid?,organization_uuid?,email,concurrency:i32,log_mode:RequestLogMode,ingress_capture?:Value,cache_ttl_rewrite?:String`，禁止 Debug 输出。input 为同 request_id 的 schema 1 原始信封；日志模式缺省 info，详见[CC 组装后私有采集](settings-database.md#scenario-cc-组装后私有采集)。
- `validate_request(prepared: &PreparedRequest, config: &SenderConfig) -> Result<tokio::time::Instant, AppError>`冻结接收边界的单调截止。`NativePool::submit_validated(config, submission, deadline)`只接收已校验信封；直接`submit`先校验一次。

### 3. Contracts

- 发版、重启和普通请求保留账号已保存的内核。新导入默认使用 V1。迁移 17 将旧 Claude 生效值与待切目标归入 V1。原生环境缺失时生成在准备阶段返回不可用。已选 V2 的新请求与续轮核对当前账号 OAuth、代理、绑定与同轮直发能力。管理 DTO 的 `tui_v2_unavailable_reason` 表示实际缺少的条件。
- 创建、编辑、列表、OAuth 默认与表单重置同步后端值。切换进入现有排空门禁；非 V3 同样检查本地活动。状态快捷操作单独保存该字段，避免用旧 Account 快照覆盖凭据。
- 当前生效内核为 `native293` 时，缺省为替换。普通 Messages 在替换模式省略 `system` 时保留 CLI 工作正文，非空业务文本按顺序替换，显式空串或空数组清空工作正文。CLI 身份和计费块仍由运行时组装。
- V1 的 `user_reminder` 将普通 Messages 顶层非空文本投影到首条内容合适且无 `tool_result` 的用户消息，按原顺序追加一个逻辑上的 `<system-reminder>`。空值沿原生默认工作正文。消息级 `system` 及其轮次参数仍走原合同，该路径原已支持的显式缓存断点留在提醒内部。完整原生 CLI 正文保持原生保真。账号级忽略覆盖优先于 V1 或 V2 各自已保存的位置。
- V1 提醒实际移入原顶层 `system` 的显式缓存断点时，`NativeSubmission.message_cache_policy` 缺省，sender 在该轮按 `preserve` 保留布局。系统段断点移入用户消息后，固定运行时会按普通消息断点重排，因此这类请求优先保留已迁移的断点位置。独立 TTL 覆盖仍按原设置执行。普通提醒及原生 CLI 沿已冻结的消息缓存策略。
- V1 和 V2 的忽略动作使用当前 CLI 的默认指令和身份。受信的 V1 私有输入信封携带 `ignore_client_system_prompt: true`，活动工作进程须声明 `ignore_system_prompt_protocol=1`。V2 在网关构造兼容发送副本，沿用省略系统指令的既有私有合同。完整 CLI 请求保留必要的原生格式载体。工具消息、回执和实参原始值沿原合同传递。显式消息级轮次参数保留空内容载体。
- V2 忽略系统指令时，权限判定使用网关已核验的预留标记。收到独立工作区的实际准备回执后才允许提交该轮模型请求。
- 普通准入、账号选择、凭据解析及加权许可仍由 Gateway 所有。原生分支在 Rust 正文/头部/CCH 重写前接管精确 Messages；保留逻辑 JSON 与 HeaderMap 多值，头值在私有信封中按 Latin-1 字节串传递。
- V1 按账号配置校验 Fast Mode。客户端请求头、正文 beta 和模型后缀中的 1M 申请直接交给原生运行时。当前 bearer 和受控身份进入工作进程，RT 留在既有凭据所有者。原生池的 Linux x64、身份、封存、预算及回收规则由 [V3 原生 sender](../../orchestrator/backend/account-runtime-v3.md#scenario-v3-原生-sender-共享映像池与资源预算)所有。
- 每个原生作业最多一次模型提交；签名修复仅在完整收到明确的 `invalid_request_error` 签名 400 后，同账号、冻结版本追加一次 thinking 降级作业。保留 thinking 转 text、移除 redacted_thinking 及根 thinking 和依赖清理策略；工具历史保持。两次准备与发送共享首次冻结的剩余预算，已耗尽则返回首次 400。普通 400、传输失败及状态不明保持原响应路径；明确 429 由 Gateway 共用分类决定透传、有限退避或换号。调度 submitted 记录每次实际内部 POST，各作业有独立 UUID，收到可信上游观察后各自记录诊断尝试。
- 原生 OAuth 恢复只接纳受信 sender 已确认版本和实际尝试、完整且不超过 4 KiB 的逻辑 JSON HTTP 401，且 `error.type == "authentication_error"`。在账号活动门禁内只读重查同账号，当前账号必须为 active OAuth，持久化 access token 必须与本次实际发送的 token 不同且有效。比较摘要仅存在本次调用内。恢复只使用已发布的新凭据，沿首发版本、会话映射和缓存策略，在原期限和原准入上下文内重发。每个根请求最多提交一次认证重试，同轮不叠加签名修复。诊断记录重试原因为 `oauth_recovery`。
- 在同一认证拒绝证据门槛内，只有 `error.message` 精确为 `OAuth access token has been revoked.` 的回包进入原生撤销隔离。使用该次实际发送 bearer 的请求内摘要重新核对当前账号，复用凭据活动门禁与 active OAuth、AT、RT 条件写入。命中时记录认证停用原因 `401 OAuth 访问令牌已撤销`，后续选号沿原资格排除该账号。相同账号重新授权导入可清除该认证停用。普通或缺少证据的 401 保留原处理。
- 明确撤销的原请求保持原身份。当前仍是已撤销凭据时交付原 401。已有不同的有效 AT 时可同账号恢复一次，恢复后 429 保留配额观察及退避状态，并直接交付给客户端。每次实际提交的明确撤销都按该次 bearer 条件核对。既有封禁终态沿原入口直接交付。
- Gateway仅在上述修复获2xx后学习失效历史；仅按改写前真实会话ID和完整thinking文本/签名前缀做SHA256隔离，新增普通消息或新thinking块仍匹配旧前缀，首发前应用同样降级。同一实际会话更换账号、源版本或模型仍复用该记录，当前请求的修复重试继续限定同账号。会话取正文metadata或合法session头；缺少明确实际会话时只处理本次修复，保持跨请求独立判断。进程内至多4096项、有效期7天，满时淘汰最早到期项；不保存正文或签名原文，失败修复不学习。重启、过期、淘汰、新失效历史或并发首次学习可能重新触发首次400。
- Gateway逐请求冻结当前cache_control_ttl_rewrite（off/5m/1h），私有TTL策略在checkout前校验。worker_ready能力cache_ttl_rewrite_protocol=1才发送该字段；强制模式遇旧内核返回503且零模型提交，off兼容旧版。策略不参与池身份，修改设置继续复用暖PID；配套内核先激活，再更新平台。旧内核回滚前先关闭强制TTL。
- 响应流日志按网关根request_id、原生job/attempt UUID、worker/PID关联。本层EOF、body_error、静默超时、下游Drop及IPC/运行时错误分别记录，含持续时间、片段/字节及最后收包间隔。错误链最多八层，仅投影reqwest/hyper/io类型标志及OS代码；运行时原错误只保存SHA与受控code。代理隧道仅记录worker/tunnel UUID及密文流量数字，不能据双向复制收口断言首个关闭方。普通日志禁止异常原文、URL、代理凭据及正文。
- account-sender 启动时初始化 JSON tracing 日志，默认 info，支持 RUST_LOG，关闭 ANSI。原生 error 事件的可选 diagnostics 经 native_error::project 独立有界校验后，记录实际阶段、最多八层白名单 name/code 及截断/循环/读取失败标记；保留原错误 SHA。日志包含 job、worker/PID、account_id、generation。缺省摘要记 unavailable，畸形记 invalid，均保持原业务响应。TS/Rust 目录及实际事件结构由 tests/fixtures/native-error-diagnostics.json 交叉验证；进程退役前记录，保留期沿 Docker 日志轮转。
- sender 校验现有绑定、代次、deadline、目标及秘密，原生目标仅 POST `/v1/messages` 且无 query。response 继续经过共用用量观察及流许可，取消、EOF、Drop 各按既有一次收口。
- sender 的私有 POST 在 `Bytes` 或 `Json` 读取正文前校验账号 Bearer。已授权的 handler 在业务提交边界再次读取当前配置并核对环境与代次。前置拒绝使用本地 `x-v3-transport-error: before-send`。
- `x-v3-transport-error` 是 sender 保留的提交状态头。Legacy 及原生响应均过滤上游同名头，保持实际上游状态、正文和其它公开协议头。
- 私有`deadline_unix_ms`采用一次墙钟采样：过期拒绝，未来上限允许120秒预算加5秒跨进程时钟偏差，实际剩余预算钳制120秒。legacy发送和原生启动、首响应共用接收时冻结的单调截止；池内不重复按墙钟验期。暖进程在业务投递前复核单调截止，启动耗时不能换取新预算。
- 原生 worker 的 `request_input` 写 stdin 沿用同一单调截止，消息序列化完成后再次核对。写入超时可能留下部分帧，以 502 提交状态未知收口并退役该进程。
- 准备仅 checkout/真实 worker_ready/回池，禁止调用 execute、模型或计费。后台协调并行2、待处理账号最多128；启动及5/20/60秒补偿只解析运行绑定。bench 环境就绪在生命周期锁外按环境/代次通知一次；在途新提示合并为一次后续执行。账号更新、凭据提交及交接重新开放门禁后触发准备。
- 准备执行时重读权威账号，解析 bearer 后核对同一身份；成功前再次核对账号及只读运行绑定。失效、维护、凭据门禁关闭及取消优先收口，已处理取消的迟到完成不能发布 ready。取消按账号/环境/代次/准备 UUID 隔离，保留130秒撤销记录覆盖提前到达与迟到重放；最多16个在途和256条登记，满时明确拒绝。
- 原生能力检查和热路径复用保持打开的已验证分发体 FD；每轮检查规范路径、dev/inode、大小、mode/uid/gid、纳秒 mtime/ctime，变化后重新完整校验 SHA。新进程启动仍执行固定分发体、精确执行 FD、执行体 SHA 和四项封存核验。
- Claude Code 原生 messages 在封口前复用现有账号级上游会话池开关、容量、TTL、刷新策略与缓存原子映射；缓存故障沿现有失败开放。窄映射只替换一致的 UUID session 头及 metadata，真实下游 session 继续拥有 sticky/RPM/排队/取消/本地历史。Prompt ID、轮次、thread、显式代理/父代理保留；隐式主代理 ID 冻结为真实 session，避免池映射改变子代理父归属。冲突/重复/畸形会话继续由原生边界拒绝。诊断将预期上游 session 与实际 cc_prepared 核对，异常显示观察缺口。
- 诊断通过 `x-v3-native-observation` 取得实际 cc_prepared 的受限摘要，画像按实际source_version记录280/293，来源对应`native280_cc_prepared|native293_cc_prepared`，私有作业UUID与sender证据关联。观察版本与冻结目标不符时拒绝采纳。上游同名控制头先剔除；网关消费后移除内部头。观察缺失标记对应版本的native*_unobserved，准备拒绝保持零模型尝试；组装快照不能当作最终TLS。按账号开启的完整头与正文遵循[CC 组装后私有采集](settings-database.md#scenario-cc-组装后私有采集)，完整内容经独立管理员入口读取。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 未知 request_backend、Fast Mode 超出账号权限 | 400，原账号或模型零发送 |
| V1 保存 `append`、`independent` 或直接更新私有提醒位 | HTTP 400 |
| 忙时切换后端 | 现有忙门禁拒绝，归属保持 |
| 缺 V3/二进制/预算、能力或代次不符、平台不支持 | 503 准备失败 |
| 私有 POST 凭据缺失或错误 | 401，读取正文前拒绝 |
| 私有期限已过期或剩余超过125秒 | sender在提交前拒绝；原生网关映射为503准备失败，模型零发送 |
| 固定 293 无法接纳正文版本或参数 | 二进制受控错误，模型零发送 |
| 原生输入写入超时、提交后断线或状态不明 | 502，保持单次提交语义 |
| 原生上游状态错误（下列可恢复情形除外） | 返回本次状态及响应 |
| 原生明确429 | 依共用分类透传、有限退避或排除当前账号后重新选号 |
| 明确签名400且正文可修复、预算尚余 | 同账号追加最多一次修复；获2xx后记录历史摘要，续轮命中则首发前修复 |
| 原生 OAuth 认证 401，同账号已更新有效 token 且仍能提交 | 同账号重发一次，返回第二次结果。第二次提交状态未知时走既有 502 语义 |
| 原生明确撤销且当前 AT/RT 核对匹配 | 原子停用坏凭据，保留这次 401 正文及关联 ID，原请求结束 |
| 原生明确撤销后用同账号新 AT 恢复，回包为 429 | 保留实际 429 和账号限额事实，本根无额外尝试 |
| 裸 401、其他错误类型、缺上游证据、token 未变或失效、重试前预算耗尽 | 保留首次 401 正文及关联 ID |
| 后台环境缺失/休眠或首次控制面未就绪 | sleeping 或 failed 状态，保持零模型；由后续通知或有界启动补偿恢复 |
| 准备后账号/凭据/运行代次变化 | 回执失效并取消本次准备，下一轮重新读取当前身份 |
| 撤销早于准备到达、准备重复或登记满 | 准备受控503；取消登记满返回明确503 |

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

## Scenario: Claude V2 的会话 OAuth 文件与账号刷新

### 1. Scope / Trigger

- 适用于受管 Claude V2 的文件凭据、私有发送协议、账号级 OAuth 刷新、会话网络隔离和运行副本归档。

### 2. Signatures

- `GET /internal/v3/transport/:account_id?tui_oauth_profile=true` 使用原内部鉴权。编排可为同一唯一绑定的 OAuth 账号返回 `tui_oauth_profile`。
- Gateway 向已鉴权 Sender 的 prepare 提供 `x-v3-tui-oauth-file: 1`。Sender 同其事件源协商后回显该能力。提交私有头使用相同名称和 Base64 JSON，事件源通过 `oauth_file_len` 与独立的最多 8192 字节 JSON 帧读取。
- SQLite 迁移 `gateway.tui-oauth-refresh.15` 与 PostgreSQL 初始化创建 `tui_oauth_refresh(account_id, refresh_sha256, rejected_access_sha256, pending)`。账号主键外键级联删除，`pending` 为 0 或 1。
- 文件模式启动 `tui-guard --oauth-loopback <port> <fd> <home> <mod> <program> ...`。`fd` 是当前事件源传入的一端 Unix `SOCK_SEQPACKET`。

### 3. Contracts

- 快照包含 `access_token`、`refresh_token`、`expires_at`，可选 `subscription_type`、`rate_limit_tier`、`profile`。令牌和毫秒到期时间来自同一持久账号版本。`profile` 保留原账号的 scope 与扩展元数据，排除该原档案的 `accessToken`、`refreshToken`、`expiresAt`。未保存原画像的账号使用 `user:inference`。
- 账号、环境、代次、主体、会话和预留共同约束发放。事件源在原生 HOME 原子发布 0600 的 `$HOME/.claude/.credentials.json`。有效快照完全相同时复用；工具回执只有文件可用后才交给原 PID。受管事件源在发放直发许可和开放 CONNECT 前重验快照到期时间。
- 文件模式的 CLI 禁止直接 TCP `connect` 与绕过 `connect` 的网络发送路径。可信事件源线程只连接该 actor 自己的 `127.0.0.1` 端口。同轮官方进程仅能为已认领的 Messages HTTPS 通过回环 `CONNECT` 连接本账号代理。其它目标或连接归属错误返回 403。账号的 Rust Sender 和 Gateway 刷新路径保持正常出站。
- 账号层独占 RT，沿账号刷新锁和五分钟临期窗口。发送前原子持久化 RT 摘要。已确认成功时，在同事务写入新凭据并清除原标记。结果未知时保留标记并停止使用同一 RT，包括旧账号和 Gateway 重启后的请求。
- 结束或重建会话时清理运行副本。两个归档形态均排除原生会话的完整凭据文件及原子写盘残留。敏感私有字段仅把凭据交给已认领的事件源。日志、诊断和采集屏蔽凭据原文。
- v1.45.0 受管 V2 只允许真实交互 CLI 持有模型 HTTPS。账号私有 HTTP 发送拒绝旧代发标记。直发许可、模型状态和当前步骤按同票据核对。历史 `request_to_account_sender` 和旧 TLS 快照沿原来源读取。
- 已通过直发发给模型的签名拒绝按同次响应交付。账号恢复仅确认同一绑定下曾观察到的有效签名历史。受管直发步骤至多一笔模型 HTTPS。
- 输入计划在账号认领工具或模型许可前确认。当前文本缓存、无法原样粘贴的图像、错误工具结果图像、消息级 system 和未经核验的签名历史用独立 422 错误码。合法历史、工具声明缓存和上下文管理走原生请求。顶层思考按平台规则归一后，由当前模型的同一原生计划核对和提交。
- 混合发行时，V2 新轮只对当前账号发行的发送器准入。宿主滚动记录授权的旧本机绑定仍可读回。原工具回执继续按主体、会话、工具组和绑定认领。原轮排空后，Gateway 根据编排提供的前驱证明采用新代次。
- 已生效 V2 且有原登记、无待切后端的账号，沿既有 `POST /admin/accounts/:id/native-preparation` 默认就绪通知安排后台交接。网关启动即补查，之后每 15 秒补偿。当前发行的实际发送器空闲时才交接。编排给出的已完成前驱可覆盖多个发行，同一账号、环境、发行及位置的早期代次可推进到该前驱。
- 后台与新轮复用原工具回执检查和绑定修订比较写入。后台持有账号配置许可和路由写锁，实际探测与中央维护活动分开，写入前取得开放准入。交接成功后账号详情按新登记返回 `tui_system_prompt_policy_available` 和原来保存的 `client_system_prompt_policy`。
- V2 回执后台每 5 秒分批扫描。仅同一批内同账号、后端修订及原回执绑定完全一致的在途查询共享只读绑定查找。每条回执以自己的主体、会话、工具组和前驱代次独立请求发送器状态，实际收口按当前修订及名额比较写入。
- 连续证实同一修订的未领用工具组已停放时，后台复核间隔依次为 5、10、15 秒。发送器就绪或响应退场通知唤醒该账号已降频的记录，后台探测仍按 5 秒最小间隔执行。通知丢失恢复正常分批扫描。工具回填、手工对账和节点切换各自核验实时归属。已领用、送达未知和普通等待沿正常巡检。

### 4. Validation & Error Matrix

| 情况 | 行为 |
| --- | --- |
| 已协商的文件帧无效、错绑或与原工具进程模式冲突 | 提交前拒绝。原模式或原回执按现有生命周期收口 |
| 本轮写盘失败，原工具尚未交给 CLI | Sender 返回 `oauth_file_before_model`，Gateway 可归还原工具回执 |
| 本轮快照已经到期 | 真实模型发送前拒绝 |
| 真实 Sender 确认受管模型 401 | 对同一 AT 持久记下拒绝后交付原 401，账号换票在后台完成 |
| RT 交换结果未知 | 持久阻止重用该 RT。新授权可恢复同账号后续发送 |
| CLI 连接到其它目标或回环代理通道已关闭 | 连接操作报错，现有会话期限继续有效 |
| 前驱缺失、账号原轮仍在途或中央暂停接单 | 账号保留原登记。可证明且空闲时后台重试，前驱缺失在账号详情显示 `binding_unverified` |

### 5. Scenarios and Examples

- 正常：两条会话同账号临期只交换一次 RT，各自以新凭据和原 PID 接续工具。独立账号分别持有自己的文件和发送代理。
- 基础边界：旧组件协商不提供完整文件模式。原 AT 模式的活跃轮继续原协议，完整文件模式的活跃轮要求原协商条件。
- 账号环境重建并就绪后，Gateway 在零模型请求时交接，刷新账号详情即可编辑原提示词策略。即使当前发送器报告就绪，跨发行或位置的交接也须使用编排核验的前驱。
- 错误用法：收到 401 后重发已提交的模型轮，或者在结果未知时重用 RT。正确处理是交付原 401 并由账号层恢复后续轮次。

### 6. Tests Required

- 账号快照、Sender 私有帧和工具回执用例核对多账号绑定、AT/RT 一致性、时钟边界、文件复用与单次发送。
- `deploy/flower2api/verify_tui_guard.py` 用原生和 ABI 2 兼容路径验证串联回环、直接连接失败、地址/端口错配和文件隔离。
- 隔离的固定官方 CLI、真实 Gateway 和两个 Sender 用例覆盖临期、过期、后台慢换票、重启、混跑、旧 Gateway 回切和原进程两次续轮。分段记录首回包、真实刷新、文件写入和模型发送计数。
- `deploy/flower2api/verify_tui_cold_history.py --mixed-release` 用两个版本的真实网关、发送器和事件源验收。隔离编排夹具持续暴露受信旧本机绑定；公开入口核对新轮拒绝、旧轮回执的归属和单次收口，并在新代次核对原生正文及定向采集。
- `deploy/flower2api/verify_tui_mixed_images.py` 使用两批配对的 `verification-control`、`verification-account` 镜像及固定 CLI 安装卷。四个角色容器共享仅回环网络。实际网关、发送器及事件源来自各自镜像。验收证据记录四个实际镜像 ID 和源码修订。
- `services/gateway/tests/native_rate_limit_fixture.py --v2-binding` 验证零模型请求的启动补偿与就绪通知、中央恢复接单后交接、原工具轮保留、重复通知、前驱不足和提示词原值读回。
- `deploy/flower2api/verify_tui_cold_history.py --failure-boundaries` 在真实 V2 新轮的账号代理握手和隔离模型收件后分别断开连接。核对模型投递次数分别为零和一。后续独立新轮成功一次，采集正文对应真实 CLI。
- `deploy/flower2api/verify_tui_cold_history.py --reconnect-tool-stream` 在隔离模型发送工具续轮首段后断开公开 SSE。六秒后接回仍在生成的响应，再次断开后读取已保存的原响应。核对相同消息和工具 ID、两次重读零模型投递、新工具回执收口及旧回执拒绝。
- SQLite 与 PostgreSQL 迁移测试覆盖历史记录、同一 RT 重复发送保护和同 RT 刷新成功后的状态清理。

## Scenario: Claude V2 官方组织策略启动读取

### 1. Scope / Trigger

- 受管 Team、Enterprise 账号在原版 CLI 启动时读取组织策略、账号资料及托管设置。策略加载完成后，CLI 才允许插件的本机 HTTP 回调。
- 修改 V2 预加载、回环 GET 或代理准入时，核对该启动读取与模型单次许可的独立归属。

### 2. Signatures

- `GET /policy-limits`、`GET /oauth-profile`、`GET /managed-settings` 是原生 actor 的私有回环入口，由 `DirectModel.policy(http)` 接收。
- `tui_sender_launch.startup_proxy(reservation)` 返回本轮代理 URL 与配置身份复核函数，供锁外读取与使用点复核配合。
- 原请求保留 `Authorization: Bearer <当前 AT>`，另携带 `X-Flower-Policy-Bearer: <本 actor 的 direct.bearer>`。
- 新预加载逐请求增加 `X-Flower-Startup-Permit: 1`，本机回复 `{tunnel_bearer: string}`。启动 CONNECT 使用 `Proxy-Authorization: Bearer <tunnel_bearer>`；这些字段仅用于本机控制与隧道握手。
- 受信预加载只转交 `api.anthropic.com` 的 HTTPS GET，端口为缺省或 443；三条官方路径依次为 `/api/claude_code/policy_limits`、`/api/oauth/profile`、`/api/claude_code/settings`。请求路径匹配 `STARTUP_READS` 的固定映射。
- `python3 deploy/flower2api/verify_tui_startup_policy.py --gateway <隔离网关> --version 2.1.293|2.1.321` 在断网账号容器运行完整回归。

### 3. Contracts

- 策略读取可先于 `/ready`、`/direct/ready` 和原生模型步骤。它核对原 CLI 进程的源 socket、会话密钥、当前 AT、原预留及凭据期限。
- 出站代理来自同一预留的 `launcher.startup_proxy`。每个启动 GET 在锁外只核验本连接一次 peer，独立 CONNECT 各自核验；进程表扫描、配置正文与受管 hook 摘要在锁外读取。使用点重验真实 Popen、claim、AT、期限及配置 dev/inode/ctime_ns/mtime_ns，代理代次交错时重新读取当前配置。连接复用后的下一 GET 重新取得当次许可。`startup-https.cjs` 经本机 CONNECT 转发 TLS 字节，CLI 自身建立和持有 HTTPS；原路径、查询、响应和条件缓存沿原客户端处理。
- 同配置的启动读取可复用 TLS，每个 GET 仍核对当前 AT、原 CLI 与预留。连接缓存键包含原 TLS 选项及代理许可代次；代理配置变化轮换许可并关闭旧空闲连接，在途请求沿原通道收尾。绑定入口或 actor 密钥变化替换私有 Agent。资源属于该 CLI 所在账号与节点。
- 许可等待及异步 CONNECT 阶段取消时结束本机请求和连接；交回 TLS 后沿原客户端取消。TLS 长期连接选项排除握手期的原请求引用。
- 原预加载的旧 GET 模式继续使用已有 curl 转发，端到端响应头和正文按原传输规则交付，空 304 保持空正文。新预加载和 DirectModel 随同一不可变内核交付。
- 该入口不接受可选目标、模型正文或 RT。Messages HTTPS 继续使用原进程、原账号与单次模型许可。
- 官方 API 明确因策略暂不可用而拒绝发送的同一控制消息，可在原期限内等待官方重验；等待结束核对当前预留和取消。控制消息等待与独立失败通知见 [V2 启动首错与分层等待](../../orchestrator/backend/account-runtime-v3.md#v2-启动首错与分层等待)。成功路径直接继续，组织明确禁用沿官方判断收口。
- `startup-https.cjs` 只为三个 GET 记录固定阶段 `request/permit/permit_ok/permit_denied/connect/connect_ok/connect_denied/response/error`、数值状态及耗时。私有 `flower-startup-https.json` 按当前控制 ID 关联预留。并行同路径请求全部结束且未收到 200/304 时才标记失败。日志排除头、凭据、代理密码和正文。
- 新路径的策略错误和组织禁用沿原 CLI 启动首错通知分类，已确认提交前使用 `503 / tui_session_before_model` 收口，并保留受控策略原因。旧 GET 模式仍使用 `503 / tui_startup_policy`。旧查询的迟到失败只作用于原 claim。
- 启动隧道仅接受 API 443、原进程、原预留和当前代理配置。启动许可保持模型步骤未认领；模型继续使用原逐次许可。默认 OAuth 目标 `platform.claude.com` 继续被 CLI 出口拒绝，实际 RT 交换归账号层。
- 策略快速失败仅针对组织策略。账号资料和托管设置的回复原样交给 CLI，允许它自行处理可选的 403、404 和设置加载结果。它们不能变成代理 CONNECT 拒绝，否则官方启动会产生额外连接重试。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 原进程、密钥、AT 与期限匹配 | 读取真实组织策略，模型许可保持未认领 |
| 外来进程、错误密钥、错误 AT 或过期 | 本机 403，组织策略和模型零次出站 |
| 官方 200 | 原始回复交 CLI，按其真实组织策略继续启动 |
| 官方 304 | 保留 ETag 与空正文，由 CLI 处理原账号缓存 |
| 启动许可用于模型 POST 或其它 CONNECT 目标 | 拒绝借用，模型保持原单次许可 |
| 代理配置、绑定入口变化或空闲连接失效 | 取得当前许可并建立对应连接，保留真实请求结果 |
| 账号资料 403 或托管设置 404 | 转交真实状态与正文，由 CLI 自行处理 |
| 官方 403、坏 JSON、代理失败 | 返回具体启动错误，模型零次 |
| `allow_web_fetch.allowed=false` | 返回组织禁用插件联网的具体原因，模型零次 |
| 失败后提交新会话 | 新预留可以重新读取策略并实际发送模型 |

### 5. Scenarios and Examples

- 正常：Team 账号先读取组织策略，再完成两个就绪回调，随后按原许可发送 Messages。
- 边界：Pro、Max 沿官方 CLI 的原启动条件运行；条件读取得到 304 时沿原缓存处理。
- 错误用法：通过允许任意 `api.anthropic.com:443` CONNECT 来解决启动。正确处理是使用固定 GET 控制通道，同时保留 Messages 许可。

### 6. Tests Required

- `test_tui_control.py` 对两个实际 Mod 核对正常一次调用和零等待、策略等待后成功、取消/换轮/到期、明确禁用、普通传输错误与首错文件。
- `verify_tui_startup_policy.py --policy-delay 6` 用固定 CLI 验证策略晚到后的单次模型提交；`test_tui_startup.py` 覆盖运行期唤醒与旧通知，原生 TLS 用例同时核对阶段脱敏。

- `images/account/test_tui_direct.py`：启动前读取、进程与凭据鉴权、原代理、空 304、ETag、stdin 敏感参数、上游失败、真实组织禁用以及资料、设置的可选拒绝。
- `test_tui_startup_https.py`：真实 TLS、查询参数、逐请求许可、304、可选拒绝、AT 轮换、模型借用拒绝、许可与 CONNECT 取消、代理换代和绑定替换；固定官方 293／321 内置运行时同时验证。
- `verify_tui_startup_policy.py`：两版实际 CLI 各验证 Team、Enterprise、Pro、Max、上游 403／401、组织禁用和失败恢复，核对隔离模型实际投递次数。
- 受管 OAuth 夹具覆盖主动换票、临期、过期、同账号并发、提前 401 和 Gateway 重启；账号实际交换一次、CC 对外交换零次，原工具续轮沿 `live_process`。

## Scenario: 原生持续预热、实时就绪与请求进程诊断

### 1. Scope / Trigger

- `native_prewarm.rs`、`native_runtime.rs`、`runtime_transport.rs` 和请求诊断共用当前原生池，增加零模型存活检查和实际业务进程观测。准备成功回执与实时可接单状态分别保存。

### 2. Signatures

- 私有鉴权 `POST /internal/native/readiness` 接收既有 `NativePreparation`，返回 `NativeReadinessStatus`。`GET /internal/native/status` 继续只表示能力。
- `GET /admin/accounts/:id/native-preparation` 主动检查当前身份；`GET /admin/native-preparations` 返回最近巡检快照数组；`POST /admin/accounts/:id/native-preparation` 接受布尔查询参数 `wake=false,cancel=false`，合并准备提示；两者同时为 true 返回400。
- `NativeRequestObservation.runtime`、持久化 `AttemptDiagnostic.runtime` 为可选 `NativeRuntimeObservation`，历史记录缺字段按 None 解析；沿用诊断 JSON，数据库结构保持原合同。

- `system_update::background_admission() -> Result<Option<UpdateActivity>, AppError>` 与普通准入共用安全门禁读取及活动锁；合法维护返回 None，开放返回活动证明，损坏门禁返回错误。

### 3. Contracts

- 成功更新中明确提交 `request_backend=native293` 且最终账号 active 时，普通和 status 快捷出口均先释放配置门禁，再发出显式唤醒事件；同值保存也适用。事件为 `(account_id,invalidate,wake)`，原通知默认 wake=false。显式事件调用 `runtime_transport::prepare`，普通扫描、启动补偿、周期巡检及 GET 检查保持 `prepare_existing` / wake=false。
- 显式唤醒沿同一有界队列、去重及截止执行。账号与平台维护等待、失败退避保留该意图；`cancel=true`、停用、切回 legacy 或身份失效撤销旧工作及其失败唤醒重试。人工停止在领取维护作业前先撤销意图。
- 批量快照附加当前权威 `request_backend`；缺缓存时使用 unprepared。该目标字段不授予 ready、PID 或实际环境归属。

- `NativeReadinessStatus` 字段为 `state:String,account_id:i64,environment_id:String,generation:u64,kernel_generation:Option<String>,release:Option<NativeReleaseRef>,checked_at_ms:u64,idle_workers:usize,live_workers:usize,pid:Option<u32>,reason:Option<String>`。池状态为 `ready|busy|preparing|unprepared|failed`，协调器另投影休眠、停用、维护、失败和未知。
- 就绪必须属于与业务相同的配置、bearer、账号身份及并发池键。检查真实子进程与空闲管道，坏进程退役；固定分发体、执行映像及封存校验完成后才记录 worker 的 ready 时刻。旧身份物理进程仍忙时不得充当新身份 busy。
- 池身份统一规范化SenderConfig.quota_identity为空、native_adaptive_prewarm=false；额度观察字段首次补写与备用开关变化保持暖池。bearer、代理、设备、账号、组织、环境/内核代次及并发继续隔离。准备、readiness、切换与业务共用这一入口。
- `NativeTlsSlot::prepare(deadline: Instant)`复用后台warm并等待同采集代次结束；新Worker初始化和复用checkout交接最多等待2秒，服从更早的请求/准备截止。Worker在等待前登记采集槽，取消时Drop关闭本代启动；超时撤销代次并记录OBSERVER_START_TIMEOUT。`take`保持即时，失败保持明确缺口，业务最多一次发送。
- 取消后的补热沿原prepare及20秒巡检协调路径；进程就绪、TLS就绪与单请求完整性分别判断。连续快速请求沿同一交接收口，旧PID和迟到代次隔离。
- readiness 只检查本地状态，不启动进程或执行模型。业务 checkout 再原子校验和占用。准备仍由原 prepare 接口完成真实握手并回到同一池；冷池首轮初始化共享代次锁，后续扩容维持原物理上限。
- 启动补偿外，每20秒巡检已启用原生账号，仅解析 `wake=false` 运行绑定。待处理最多128、并行2、按账号去重，轮转扫描避免高 ID 饥饿；失败退避40/80/160/300秒，显式变更提示清除退避。`busy|preparing` 等待后续巡检，`unprepared|failed` 才重新准备。
- 合法平台维护投影 `maintenance/system_maintenance`，准备前返回且不登记活动、不增加失败次数；待恢复账号仍占原有界队列，仅在存在等待项时每秒核对门禁。开放后解除等待，执行前再次核验准入；晚到维护回执继续登记下一轮检查。未知或损坏门禁沿错误路径收口。
- 首次控制面迟到保留5/20/60秒启动补偿。真实故障遇维护后记录中断标记，后续出队和启动补偿均遵守其原 next 截止。维护开放时恢复原失败观察、准备 UUID 和时间，归还冷却账号的队列位置，沿原巡检等待。单纯维护等待继续按一秒周期恢复；显式账号变更清除原退避。
- 发布前重读权威账号与绑定；排他维护、更新门禁、凭据活动关闭和取消继续优先。批量缓存的 ready 超过45秒转 `unknown/check_expired`。`last_preparation` 仅保存历史准备回执；GET 主动检查不承担恢复启动。
- `NativeRuntimeObservation` 字段为 `worker_id:UUID,worker_pid:u32,kernel_generation:Option<UUID>,warm_hit:bool,preparation_wait_ms:u64,checkout_ms:u64,worker_start_ms:Option<u64>,prepared_ms:u64`。毫秒值来自单调时钟。`warm_hit` 表示该 worker 在本次池接收前已经 ready；`worker_start_ms` 仅记录本次 checkout 启动的 worker。
- `prepared_ms` 从已验证信封进入 `submit_validated` 计至实际收到 `cc_prepared`，包含准备锁等待、checkout 与正文组装；`worker_start_ms` 包含于 checkout。该段不包含此前网关上传及解码，也不等于最终 TLS 发出或上游首字。原完整提交耗时继续保留，页面不得将重叠字段相加。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 成功显式选择 active/native293 / 保存失败或最终停用 | 释放配置门禁后允许唤醒 / 不发显式唤醒 |
| wake=true 且 cancel=true | 400，拒绝互斥意图 |
| 身份改变、进程退出、EOF 或迟到帧 | 原 ready 失效，后台按当前身份恢复；业务保留原截止与单次提交 |
| 正在初始化或全忙 | preparing 或 busy，保持原并发与物理上限 |
| 平台门禁合法 blocked / 开放 | maintenance/system_maintenance 且零新准备 / 一秒周期解除等待，仍核对原故障冷却 |
| 维护前已有真实故障 / 门禁损坏 | 保留原次数、截止及失败观察 / 明确错误且拒绝新工作 |
| TLS探针启动失败、未配置或原截止先到 | 保留受控缺口；超时撤销该代采集，业务沿原截止至多一次发送，过期零发送 |
| 错误绑定、过期信封、证据禁用或平台不支持 | 沿私有通道拒绝，模型零发送 |
| 诊断 PID 为0、UUID非法或计时关系越界 | 丢弃损坏观察，保持观察缺口可见；计时关系允许2毫秒取整偏差 |
| `preparation_wait_ms + checkout_ms > prepared_ms + 2` 或 `worker_start_ms > checkout_ms + 2` | 原生观察校验失败 |

### 5. Scenarios and Examples

- 正常：停止的旧布局账号成功保存原生选择，门禁释放后后台唤醒并做零模型握手。边界：同值重存及显式重试进入同一去重队列。错误用法：让列表 GET 自动唤醒休眠环境。正确处理：普通检查仍为 wake=false，仅保存和 `wake=true` 重试赋予唤醒意图。

- 正常：准备得到 PID 123，业务到达前该 worker 已 ready，首次业务记录 `worker_pid=123,warm_hit=true,worker_start_ms=null`。准备与巡检的模型 POST 增量为0。
- 边界：慢流取消后先退休原PID，再以原零模型prepare补热，新PID完成探针准备后交接；连续下一请求同样等待有界准备。准备与业务竞争时，业务记录实际等待；凭据轮换后旧忙进程自然收口，新身份单独建立可接单进程。进程故障恢复包含巡检及启动时间。
- 错误用法：用上次准备成功回执显示持续就绪，或把 `prepared_ms` 当作端到端首字延迟。正确处理：核对实时身份、活性及检查时间，并分别显示原始阶段口径。

- 正常：维护结束后无故障历史的账号及时准备，已有故障的账号继续原冷却。错误用法：把 blocked 计为准备失败，或开放时清空真实故障退避。正确处理：维护等待和真实故障分别保存，恢复原故障归属与截止。

### 6. Tests Required

- 账号更新路由测试核对两个成功出口的 active/native293 条件、门禁已释放、保存失败零唤醒。隔离协调器测试核对维护期间零唤醒、开放后准备、受控预算失败、显式重试和取消后普通检查保持只读。
- `native_real_gateway` 在 `CCRB_TEST_EXPLICIT_WAKE=1` 下，从 sleeping 开始显式唤醒真实二进制；断言准备模型计数增量0、首个业务请求复用准备 PID。

- `maintenance_waits_without_failure_and_reopens_promptly`：隔离进程核对维护期间零活动、无故障一秒恢复、坏门禁拒绝、首次启动补偿、真实故障遇维护后调用次数与原准备 ID 保持、显式变更恢复。

- `native_tls_observer`：慢探针交接、原截止超时、关闭唤醒、迟到代次、未配置及替换PID。`CCRB_TEST_TLS_ONLY=1`覆盖六worker并发、慢流取消、同身份补热和连续两次请求；实际模拟请求9次、完整TLS实体与独立接收器一致、准备模型增量0。
- `native_real_binary`：当前/错误身份、真实61秒等待与可控1800/14400秒空闲年龄、同 PID 首次复用、冷暖相同正文与资源对照、并发上限及取消退役；长空闲年龄与实际等待分别标注。
- `native_real_gateway`：终止预热进程后周期恢复为新 PID，恢复模型计数增量0；业务诊断持久化真实 PID、暖命中与启动字段，凭据轮换隔离。
- `native_real_gateway`另核候选激活/回滚后首次补写quota_identity保持预热PID；设置强制1h经真实SettingsStore和能力声明到达回环出站。`stream_error`及流日志测试覆盖截断、超时、EOF、Drop、秘密过滤与关联字段。
- 诊断与历史记录单测覆盖缺字段、非法 PID/UUID 和计时越界；前端构建及合成浏览器覆盖历史未观测、实际暖命中与阶段口径。

## Scenario: AGY 跨模型进程复用与 CRIU 启动

### 1. Scope / Trigger

- 修改 AGY 的已授权模型提交、工作进程选择、CRIU 模板补位、请求详情或运行环境账号名称时适用。账号和内部传输的现有归属校验见 [AGY账号运行环境与Gemini业务接入](../../orchestrator/backend/account-runtime-v3.md#scenario-agy账号运行环境与gemini业务接入)。

### 2. Signatures

- 网关以 `AgySubmission.model: String` 和 `native_model: AgyModelId` 传递同一次已核验的目录映射。受管监督器在私有 `gemini_request` 信封中传入这对字段。公有 Gemini 正文继续按原字段集合验证。
- `GET /admin/request-diagnostics/:request_id` 的每次尝试可带 `runtime.start_source: "exec" | "criu_restore"`。字段缺省代表未观测。沿用现有运行观察和持久化结构。
- 编排的 `GET /api/environments` 可返回 `gateway_account_name: string | null`。反重力环境从 `GET /admin/accounts?platform=antigravity` 分页查询后按 `gateway_account_id` 投影名称。

### 3. Contracts

- 每个账号和环境的监督器按凭据代次、AT 摘要、代理与实际启动采集配置选择工作进程。池内优先选择热进程。作业自身冻结原生执行 ID，并用于 `StartCascade.requestedModel`、`plannerConfig.planModel` 和历史步骤的模型字段。原工具结果沿原作业身份回填。
- 每个账号通常保留一个最近使用且仍有效的空闲热进程。额外热进程空闲 120 秒后回收。V1 对直接持有的非模板 Python 子进程采 RSS，超过 256 MiB 且仍完全空闲时可回收最后一个基础热进程。凭据过期、换代或进程退出时回收对应空闲资源。停放的模板保留到凭据过期、换代、环境变更或退役。模板与业务共用物理池上限。恢复交接释放模板名额，原控制连接继续负责恢复进程的退出清理。监督器清除已消费标记，并在原请求截止与池容量内补位。
- `AgyPool` 每 15 秒巡检已启动的监督器。只采样其直接持有的 Python 子进程 RSS，并用子进程句柄在读取 `/proc/<pid>/statm` 前后核对存活。RSS 超过独立的 256 MiB 份额、宿主无活动和订阅、私有 `status` 明确报告 `retirable=true` 且 `active`、`jobs`、`controls`、`idle_workers`、`tool_waiting` 均为零时进入最终复核。
- 池锁内复核同一控制器、准入代次及宿主活动与订阅。采样期间新准入即使已经收口也使旧证明失效。摘除后在池锁外发送 `shutdown` 并等待实际退出。状态查询可继续运行，下一业务在原截止内等到停止回执，再按原配置及对账门按需重建。回收日志记录 `pid`、`rss` 和 `budget`。RSS 未知、状态证明缺失或超时均保留原监督器。
- `warm_hit` 表示此次请求入池前进程已就绪。恢复及失败回退计入 `checkout_ms`，首次启动或恢复到就绪的阶段计入 `worker_start_ms`。环境 `last_start_source` 记录当前凭据代次最近的实际扩容来源。热命中保持该记录。
- `restore.state` 依据监督器的实际状态表示等待模板、准备中、模板就绪或不可用。保存与恢复失败沿可见的白名单阶段和原因，普通回退继续使用原截止。
- 运行环境卡片和详情优先展示 `gateway_account_name`。网关名称缺失、平台或绑定不匹配、查询失败时使用环境原名。账号编号和环境归属沿原字段读取。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 模型字段缺失或超出可信目录映射形状 | 受管私有请求在调用原生 RPC 前拒绝 |
| 旧独立内核的启动配置提供固定模型 | 旧信封可省略 `native_model`，采用固定执行 ID |
| 模板换代、过期或进程已退出 | 模板失去可用状态，业务凭当前已准入凭据获取进程 |
| 保存或恢复失败 | 记录受控失败，普通回退沿原截止，模型至多发送一次 |
| 诊断缺来源或来源非法 | 缺省保留其余已核验字段，非法值拒绝该进程观察 |

### 5. Scenarios and Examples

- 同一账号收到 A、B、A 三次请求。热进程的 PID 可保持一致，每次 RPC 使用对应的原生型号。
- 连续两批并发的间隔少于 120 秒时可复用额外热进程。空闲超时后保留最近使用的有效热进程，最后一个热进程可在 300 秒后继续接单。
- 容量为 1 时，恢复进程占住唯一名额，后续准备在空位可用时继续。容量允许时，原恢复进程在线期间可补下一份模板。
- 若将 `warm_hit=true` 计为普通启动，统计会把已有进程重复算作扩容。按 `warm_hit` 判断复用，按 `start_source` 展示该进程的启动来源。

### 6. Tests Required

- `test_agy_supervisor` 核对跨模型复用、额外进程的 120 秒边界、基础热进程与快照寿命、凭据换代、满槽和单次回退。固定配置与历史引用由 `test_agy_runtime` 覆盖。
- `service::agy_runtime` 核对驻留页采样、低或未知 RSS、活动和工具等待、准入竞态、锁外关闭及等待停止回执后的重建。旧候选缺少空闲证明时保留原进程。
- `verify_agy_native_loopback.py --shared-models` 检查真实网关的目录映射、TLS 回环出站模型、同 PID 和热命中。Linux 6.1 隔离 OCI 验证同 PID 恢复、第二份模板保存和保存或恢复失败时的单次模型发送。
- `keeps_verified_runtime_start_source` 验证实际 PID 与来源持久化、历史缺省及非法值拒绝。浏览器核对性能页的 CRIU 恢复、普通启动和热命中。
- `test_environment_summary` 核对分页平台、账号 ID、环境原名和网关失败。 `verify_agy_environment_ui.py` 验证浏览器中的反重力账号名称、详情和原账号编号。

## Gateway 热路径规则

`GatewayService::handle_request` / `handle_request_inner` 是最高风险路径。修改前必须明确：

- 请求是否应在账号选择前拦截，例如 assistant prefill、warmup、Auto Mode classifier、非流探针缓存。
- 请求是否会消耗账号并发/RPM；粘性会话下不能因为 RPM 超限随意切号破坏缓存。
- 请求体是否被读取、解压、改写或缓存；读取后转发必须使用最终 body。
- Claude Code 请求改写必须在 CCH 和 `cc_version` 重新计算前完成。
- 上游非成功响应如果要重试，必须保留原有错误体兼容性和敏感信息边界。
- SSE 流式响应只能插入明确允许的 keepalive/comment，不要重排上游 chunk。

## Scenario: Gateway 压缩请求编解码

### 1. Scope / Trigger

- Trigger：修改通用 Gateway／count_tokens 入站读体、Content-Encoding、请求正文改写与发送、signature／认证／换号重试时适用。
- 通用转发包含 Messages、event_logging 及既有其它 JSON／非 JSON 路径；不据编码新增端点、放宽 v3 路径许可或改变各端点正文校验。响应编解码与保活沿用独立链路。

### 2. Signatures

- 请求专用模块：`service/request_body_codec.rs`；`INGRESS_BODY_LIMIT: usize = 100 * 1024 * 1024`。
- AGY 接收内部请求信封的 HTTP 接口和监督器标准输入均允许 128 MiB，包含路由元数据与换行。CC V2 的 `/internal/tui-v2/prepare` 与 `tui_source.py` 入站 Messages 正文同步对齐到 100 MiB（`INGRESS_BODY_LIMIT`），CLI 组装后的出站请求正文（分段交付、签名修复、采集尾帧与回环 `/v1/messages`）允许 128 MiB（`OUTBOUND_BODY_LIMIT`）。公共 Messages 正文独立按 100 MiB 计量。TUI 响应、工具声明与诊断沿各自预算（10 MiB）读取。
- `RequestBodyEncoding` 实现 Clone／Default；`from_headers(&HeaderMap) -> Result<Self, RequestBodyCodecError>`、`is_encoded(&self) -> bool`、`content_encoding(&self) -> Option<String>`。
- async `decode(&self, body: Bytes) -> Result<Bytes, RequestBodyCodecError>`；async `encode<'a>(&self, body: &'a [u8]) -> Result<Cow<'a, [u8]>, RequestBodyCodecError>`。
- `RequestBodyCodecError` 为无字段分类：`InvalidEncoding`／`UnsupportedEncoding`／`TooLarge`／`InvalidBody`／`Internal`；Gateway 的 `request_body_codec_error_response` 映射为 Anthropic error object。
- 普通 `forward_request`、`forward_count_tokens_request` 与 `maybe_retry_signature_error` 接收同一冻结的 `&RequestBodyEncoding`；`request_headers_for_encoding(&HashMap<String, String>, &RequestBodyEncoding) -> HashMap<String, String>` 清理出站传输头。没有新 setting、环境变量、依赖、数据库或 bridge 字段。

### 3. Contracts

- Router API token 鉴权、count_tokens POST 检查和 Gateway 原始 UA 准入／画像快照保持既有优先级；编码解析和解码必须先于正文策略、账号选择、slot／RPM、Session 池和 Hello。
- 编码源是原始 `HeaderMap::get_all(Content-Encoding)`，不使用有损的 `extract_headers` 结果。按字段顺序及逗号列表收集，仅去 SP／HTAB，完整 ASCII token 大小写无关；容忍空项／identity，累计最多 32 个列表片段、4 个实际编码层。先验证完整声明，再逆序解码；出站省略空项／identity、小写化并保留有效顺序和 x-gzip 别名。
- 支持 gzip／x-gzip、zlib／raw-deflate 兼容、标准 br、zstd。原始字节及每层解码结果各不超过 100 MiB；标准 br 不接 large-window 扩展，zstd 首次读取前设 `window_log_max(24)`，后续 frame 同样受 16 MiB 窗口限制。窗口和输出上限不是总内存或可取消 CPU 时限。
- gzip 必须完整校验所有 member 的 CRC／ISIZE；deflate 必须 StreamEnd 且耗尽输入，zlib 格式失败才尝试严格 raw，超限不回退；br 必须严格结束且耗尽输入；zstd 支持完整多 frame／skippable frame。恰好上限仍读取并验证结尾，不能只取第一 member、宽松 EOF 或前 100 MiB。请求不复用宽松响应 helper。
- 解码后的原始逻辑字节用于客户端识别、策略、真实 Session、调度和缓存。现有身份、根键清理、池映射、有限 Session 头对齐及最终 CCH 的顺序保持；count_tokens 仍严格验证 JSON object／model，通用非 JSON 继续按原规则处理，不新增全局 schema 校验。
- 实际 codec 工作进入 blocking worker；无有效编码的 decode 保留原 Bytes，encode 借用原字节，不嗅探 magic、不根据 Accept-Encoding、UA 或画像版本主动压缩。无编码读体／非法 JSON 的原状态及错误形状保留。
- CCH 完成后，每次真正发送前按有效链正序重编码。gzip 容器可以重建，deflate 统一标准 zlib；不承诺原压缩字节、member 数量或容器参数相同。编码结果容许容器膨胀超过入站 100 MiB 读取上限，所有 encoder 完整成功后才提交。
- 出站头副本移除 Content-Length／Transfer-Encoding／Content-Encoding 的全部大小写变体，再写入唯一规范 Content-Encoding；无编码不写该头。长度由现有 transport 依据最终 bytes 自动生成，保留既有 HTTP/1 头名机制和画像顺序，不用未经抓包的新版头序替换。
- 诊断、日志、usage、缓存与 signature repair 持续使用逻辑正文；冻结编码链贯穿首次、401、signature 各阶段及换号发送，每次编码当前正文，不能复用首包压缩体。缓存不按压缩容器分裂，不新增上游 400／415 后改明文的回退重试。
- 入站拒绝没有账号相关副作用或上游请求。发送阶段本地编码失败只保证本次业务请求不提交，不回滚此前已有 admission／Hello。PreparedRequest 与 v3 sender 继续传最终原始 bytes，既有 origin／路径许可及内部接收上限不变。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 无编码／合理空列表／identity；仅 Accept-Encoding | 保留原业务及读体路径，不推断或新增压缩 |
| 已支持编码、重复头、有序叠加 | 解码后执行业务，按同一有效链发送 |
| 非法 token／不可转字符串／超过 32 片段 | 400 `invalid_request_error` |
| 未知合法编码／超过 4 个实际层 | 415 `invalid_request_error` |
| 损坏、截断、尾随内容、超支持窗口或扩展 | 400 `invalid_request_error`，不使用部分解码结果 |
| 压缩原字节或任一层结果超过 100 MiB | 413 `invalid_request_error`，先于账号副作用 |
| worker／本地编码异常 | 500 `api_error`，本次业务请求不提交 |
| 合法编码的非 JSON | 通用转发沿用原字节语义，count_tokens 保留原严格拒绝 |
| 上游返回 415 | 沿用原上游错误，不增加明文回退发送 |

错误体不回显原始编码值、正文、凭据或库内部错误；不靠不稳定库错误字符串细分窗口失败。

### 5. Scenarios and Examples

- 正常：入站 `Content-Encoding: gzip, br`，先 br 再 gzip 解码，完成身份与 CCH 后先 gzip 再 br 编码；最终长度对应双层压缩字节。
- 边界：raw-deflate 入站在 100 MiB 内，改写后按标准 zlib 包装略超 100 MiB，仍发送并使用实际长度；空项／identity 不增加压缩层。
- 错误：在 signature 修复前压缩 `final_body`，随后 JSON 修复失效；或重建头丢掉 Content-Encoding 后继续发旧压缩体。
- 正确：业务始终处理逻辑正文，在每次网络提交边界单独生成匹配的 wire body 和头；真实上游编码支持由响应决定，不用本地合成成功冒充真实推理。

### 6. Tests Required

- `request_body_codec::tests`：完整 token／多值／32 片段与 4 层边界、无编码存储保留、各 codec 与链顺序、raw 转标准 zlib、截断／尾随、每段校验、多 member／frame、窗口、原字节及各层精确大小、实际编码膨胀。
- `gateway_compressed_request_messages_match_plaintext`、`gateway_compressed_request_other_endpoints_match_plaintext`：实际 Gateway 比较 CC／API、stream 三态、过滤开关、各入口和编码的最终逻辑字节、身份／Session／CCH；通用二进制路径为合成样例。
- `gateway_compressed_request_rejections_have_no_account_side_effects`、`gateway_compressed_request_read_errors_and_count_json_boundaries`、`gateway_compressed_request_router_authentication_precedes_decoding`：实际入口错误状态／形状、零账号副作用及上游请求、鉴权／方法优先级和原无编码行为。
- `gateway_compressed_request_tcp_headers_and_near_limit`：真实 TCP 验证唯一 CE／CL、无旧 TE、实际 wire 长度与近上限膨胀；不以内部 Map 断言代替线上字节。
- `gateway_compressed_request_auth_and_account_retries`、`gateway_compressed_request_signature_stages_reencode_current_body`、`gateway_compressed_request_does_not_retry_unsupported_upstream_encoding`：401 双入口、429 换号、两阶段修复的本次正文及 CCH、不新增编码回退。
- `gateway_compressed_request_cache_and_local_intercepts_are_equivalent`：不同编码共用逻辑缓存、cache hit 无 attempt、本地 prefill／warmup／classifier 等价且不多发包。
- Rust 格式／全量／CCH 与差异检查通过；复用既有 transport 原始字节／证书／主机名回归。新增测试只证明本地合成 Gateway／TCP 与既有 transport 合同，不宣称新原生抓包、生产 v3 或真实账号推理验证。

## Scenario: 响应观察的 SSE 与有界解码

### 1. Scope / Trigger

- Trigger：修改 `UsageCapture`、`ResponseBodyDecoder`、SSE 用量解析、压缩响应观察或诊断摘要时适用。
- 观察器不改变客户端收到的响应字节、响应头和重试；已完成诊断可按下方 v3 合同回灌健康与首输出延迟。

### 2. Signatures

```rust
UsageCapture::observe(&mut self, bytes: &[u8])
UsageCapture::configure_codings(&mut self, codings: &[String])
UsageCapture::observation(self, complete: bool) -> MessageObservation
ResponseBodyDecoder<W>::configure(&mut self, codings: &[String])
ResponseBodyDecoder<W>::finish(&mut self) -> Result<(), ResponseDecodeError>
```

### 3. Contracts

- SSE 识别前的空格、制表、CR、LF 逐行消费，不把任意长度的初始空白存入单行缓冲；JSON 观察仍按原始字节总长执行 `USAGE_BUFFER_LIMIT`。
- 初始空白后的首个非空白字节决定 SSE／JSON；JSON 前出现非 JSON 空白或控制字节时标记 `invalid_payload`，不把正文强行当作合法 JSON。
- SSE 的单行和组合事件仍各受 `USAGE_BUFFER_LIMIT` 限制；事件只有在空行派发，多 `data:` 行按 LF 拼接。压缩链先增量解码，再使用同一解析器，不因压缩率改变完整性结论。
- 编码层、CRC、尾随字节、窗口和结束帧必须完整验证；观察失败只标记 `partial`／`observation_error`，不得把缺失数据记成精确零用量，也不得阻断响应转发。

### 4. Validation & Error Matrix

| 条件 | 结果 |
|---|---|
| 初始大量空行后为合法 SSE | 明文、gzip、br、zstd 与不同分块得到相同 usage，`partial=false` |
| 初始空白后 JSON 总字节超过上限 | `sampling_limit`，不解析部分 JSON |
| JSON 前出现非法控制字节 | `invalid_payload`，不宣称完整用量 |
| SSE 单行／事件超过上限 | 丢弃当前行／事件，后续事件仍可观察，最终标记 `partial` |
| 压缩流截断、校验失败或缺结束帧 | 保留已观察摘要并标记部分，响应原字节继续透传 |

### 5. Scenarios and Examples

- 正常：首帧前有较长合法空行，明文与压缩响应都能观察到 `input_tokens`、`output_tokens` 和 `message_stop`。
- 边界：超大事件之后仍有合法事件，超大事件不污染后续事件，但整次观察保留部分标记。
- 错误用法：把初始空白全部放进 JSON 缓冲，导致明文触发上限而 gzip 因压缩率较小正常。
- 正确处理：初始空白按 SSE 行消费，JSON 另计原始字节预算，所有编码共享同一完整性状态机。

### 6. Tests Required

- `long_initial_blank_lines_preserve_usage_across_codings_and_chunks`：LF／CRLF／CR、是否有 `event:`、明文及所有支持编码、1 字节／中等／整包分块，断言 tokens、`partial` 和错误均一致。
- `initial_whitespace_preserves_json_limit_and_validation`：恰好上限、超过上限、非法控制前缀及全空白响应，断言不使用部分 JSON。
- 响应解码器继续覆盖多 member／frame、截断、尾随和窗口边界；完整 `cargo test -- --test-threads=4`、`cargo fmt --check` 与 `git diff --check` 必须通过。


## Scenario: 账号级上游 session 池

下文 CacheStore 合同适用于 V1 与旧 fixture。正式 V2 的持久绑定与排空规则见[原生上游 Session 池](#scenario-claude-v2-原生上游-session-池)。

### 1. Scope / Trigger

- Trigger：修改账号级 upstream session pool、Claude Code `/v1/messages` session 改写、event_logging 遥测 session、stateful message cache、Redis/Memory cache 状态或 Accounts 管理 UI 时适用。
- 目标：允许多个真实下游 Claude Code session 同时进入 gateway，但限制同一账号在一个活跃 TTL 窗口内发往上游的 distinct `metadata.user_id.session_id` 数量。

### 2. Signatures

- 账号字段：`Account.upstream_session_pool_enabled: bool`、`upstream_session_pool_size: i32`、`upstream_session_ttl_minutes: i32`、`upstream_session_refresh_policy: String`。
- 账号默认值：默认关闭；推荐容量 `3`；默认 TTL `60` 分钟；默认策略 `mapped_request`。
- 校验范围：容量允许 `0` 或 `1..=20`，`0` 等价关闭；TTL 允许 `5..=1440`；策略只允许 `mapped_request` / `owner_only`。
- cache 入口：`CacheStore::resolve_upstream_session_pool(account_id, real_session_id, pool_size, ttl, refresh_policy, allow_insert).await -> Result<UpstreamSessionPoolResolve, AppError>`。
- 状态入口：`CacheStore::get_upstream_session_pool_status(account_id, pool_size, ttl).await -> Result<UpstreamSessionPoolStatus, AppError>`。
- Gateway 入口：`GatewayService::build_upstream_session_rewrite(account, path, body_map, client_type).await -> UpstreamSessionRewrite`。
- Rewriter 入口：`Rewriter::rewrite_body_with_stateful_completion(..., upstream_session_rewrite, ...)`。
- 管理端字段：`upstream_session_pool_active_count`、`upstream_session_pool_capacity`、`upstream_session_pool_oldest_last_seen_ms`、`upstream_session_pool_newest_last_seen_ms`。

### 3. Contracts

- 上游 session 池只影响最终发往 Anthropic 的 Claude Code `/v1/messages` body/header；账号选择、sticky、RPM admission、队列和内部日志仍必须使用真实下游 session。
- 池成员必须来自真实进入 gateway 的 Claude Code session id，不能随机预生成，也不能按时间窗口合成。
- Gateway 必须先完成账号选择、并发槽位和 RPM admission，再解析 upstream session pool；解析结果进入 body rewrite，且必须早于 CCH、`cc_version` 和 `X-Claude-Code-Session-Id` 生成。
- Redis 实现必须用 Lua 或等价原子机制覆盖懒清理、LRU 容量收敛、成员判断、显式映射校验、入池和 TTL 刷新；MemoryStore 必须用 mutex 保持同等语义。
- 首次池满映射按活跃成员稳定排序后用 `stable_upstream_session_hash(real_session_id) % active_count` 选择，并保存 `real_session_id -> upstream_session_id` 显式映射；只要目标仍活跃，成员集合变化不能让同一真实 session 重新取模。
- 容量缩小时必须按 `(last_seen, session_id)` 从旧到新淘汰，下一次 resolve/status 后活跃成员数不得超过当前容量；指向过期或被淘汰目标的映射必须立即逻辑失效。
- `mapped_request` 会刷新被借用 upstream session 的 `last_seen`；`owner_only` 只在真实 session 自己是池成员且发起请求时刷新。
- Redis 或 cache 解析异常必须失败开放：记录脱敏 warn，保持真实 session 发上游，不阻断用户请求。
- 本地 stateful message cache key 必须优先使用真实 session；共享 upstream session 不能让多个真实 session 共用本地 cache 状态。
- 池映射专用分支只在 `real_session_id != upstream_session_id`、即 body session 确实改变时覆盖或补入 `X-Claude-Code-Session-Id`。随后普通 CC 消息可按[有限对齐规则](#scenario-普通-cc-messages-session-header-对齐)更新已有非空头；探针和异常目标仍有明确豁免，不能无条件规范化 admitted/owner-hit。
- 自动 message telemetry 必须从改写后的最终 body 构造 context，使 request/result event 与实际覆盖后的 body/header 使用同一 upstream session。
- 客户端原生 event_logging 只能只读复用已保存且目标仍活跃的 session 映射，`allow_insert=false`，不得创建成员、刷新 TTL 或按当前成员集合临时重新取模；找不到映射、池为空或 cache 出错时失败开放。
- 日志只能输出短 session hash、账号 id、容量、动作和原因，不得输出完整 `metadata.user_id`、完整 session id 或完整请求体。
- Accounts UI 必须同步 `apps/web/src/api.ts` 类型和 `Accounts.vue` 表单/列表展示；保存前可做基础校验，但以后端校验为最终真相。

### 4. Validation & Error Matrix

| 条件 | 期望行为 |
|------|----------|
| 老账号或新账号默认配置 | `upstream_session_pool_enabled=false`，上游 session 保持旧行为 |
| `upstream_session_pool_size=0` | 后端规范化为关闭，等价 `enabled=false` |
| 容量小于 0 或大于 20 | 管理 API 返回 `BadRequest` |
| TTL 小于 5 或大于 1440 | 管理 API 返回 `BadRequest` |
| 刷新策略未知 | 管理 API 返回 `BadRequest` |
| 池未满且主请求带真实 session | 真实 session 入池并作为 upstream session |
| 池已满且新真实 session 请求 | 请求继续，body/header 复用池内已有 upstream session |
| 容量从 5 调小到 2 | 下一次 resolve/status 淘汰最久未活跃成员，活跃数收敛到 2 |
| 已保存映射的其他成员加入或过期 | 目标仍活跃时继续复用原 upstream session，不重新取模 |
| 已保存映射目标过期或被淘汰 | 旧映射失效；主请求可重新映射，event_logging 只读 lookup 返回无映射 |
| Redis pool 解析失败 | 失败开放，记录脱敏 warn，使用真实 session 发上游 |
| event_logging 只有根级 session 字段且无 `events` 数组 | 递归尝试只读映射，不能因为结构不标准而直接绕过 |
| event_logging session 无映射或池为空 | 保持现有遥测改写行为，不创建池成员，不阻断请求 |

### 5. Good/Base/Bad Cases

- Good：账号容量为 3，前 3 个真实 session 进入后成为池成员，第 4 个真实 session 稳定映射到其中一个成员；sticky、RPM 和队列仍按第 4 个真实 session 计算。
- Good：第 4 个真实 session 的显式映射目标仍活跃时，即使其他池成员发生增删，它仍复用原 upstream session；容量缩小时优先淘汰 `last_seen` 最旧成员。
- Good：`mapped_request` 下借用请求会延长被借用 upstream session 的 TTL，减少上游会话边界变动；`owner_only` 下借用请求不刷新 TTL，便于池自然轮换。
- Good：stateful cache 日志只输出短 hash，cache key 内部用真实 session 隔离，不把共享 upstream session 暴露到日志。
- Base：功能关闭或容量为 0 时，rewriter 仍只改写 `device_id` / `account_uuid`，保留原始 session 语义。
- Bad：在账号选择或 RPM admission 前用 upstream session 替换真实 session，会把多个下游 session 合并到同一个 sticky/RPM 维度。
- Bad：event_logging 映射时使用 `allow_insert=true`，会让没有主请求的遥测 payload 扩大上游 session 池。
- Bad：event_logging 没有显式映射时按当前成员重新取模，会让延迟遥测和对应主请求使用不同 upstream session。
- Bad：无条件用 body session 覆盖所有 `/v1/messages` header，会抹平抓包中 warmup probe 的合法特殊行为。
- Bad：stateful cache key 直接从最终 body 取 session，会让多个真实 session 因共享 upstream session 而污染本地 cache 状态。

### 6. Tests Required

- `src/store/memory.rs` 单测覆盖：容量上限、LRU 缩容、显式映射在其他成员变化时稳定、目标失效、只读 lookup 不创建/不刷新/不重哈希、两种刷新策略和 TTL 懒清理。
- Redis Lua 变更需人工核对原子脚本，必要时补集成测试；至少确认并发入池不超容量、缩容后不返回被淘汰目标、只读遥测不写状态。
- Gateway/Rewriter 单测覆盖：JSON/legacy `metadata.user_id.session_id` 改写、池实际改变 session 时的专用补入／覆盖优先级、普通已有头有限对齐及探针／异常目标豁免、自动 telemetry 的最终 body 来源、stateful cache key 使用真实 session、event_logging 递归只读映射和无 `events` 数组路径。
- `src/store/account_store.rs` / integration 测试覆盖账号字段 create/update/list round trip。
- 管理端变更必须跑 `cd services/gateway/web && npm run build`，确认 TypeScript 类型和 `Accounts.vue` 同步。
- 完整检查至少跑 `cd services/gateway && cargo fmt --check && cargo test`；协议改写触碰 CCH 顺序时额外跑 `cargo test cch`。

### 7. Wrong vs Correct

#### Wrong

```rust
let upstream = account_svc
    .resolve_upstream_session_pool(&account, &real_session_id, true)
    .await?;
let session_hash = generate_session_hash(..., upstream.upstream_session_id.as_deref());
account_svc.acquire_account_rpm(&account, sticky, &session_hash).await?;
```

这样会用 upstream session 污染 sticky 和 RPM 维度。

```rust
account_svc
    .resolve_upstream_session_pool(&account, telemetry_session_id, true)
    .await?;
```

这样会让遥测请求创建新的上游池成员。

#### Correct

```rust
let session_hash = generate_session_hash(...); // 真实下游 session
let admission = acquire_account_admission(&account, sticky, &session_hash, timeout, slot_units).await?;
let upstream_rewrite = build_upstream_session_rewrite(&account, path, &body_map, client_type).await;
let (rewritten_body, completion) = rewriter.rewrite_body_with_stateful_completion(
    body,
    path,
    &account,
    client_type,
    env_pt,
    cache_ttl,
    message_cache,
    order_enabled,
    &disabled_thinking,
    &upstream_rewrite,
    sanitizer,
);
```

```rust
account_svc
    .resolve_upstream_session_pool(&account, telemetry_session_id, false)
    .await?;
```

## Scenario: Claude V2 原生上游 Session 池

### 1. Scope / Trigger

修改正式 V2 账号池、原生运行身份、工具续轮、私有历史、事件身份或组件协商时适用。账号开关、容量、TTL、刷新策略沿既有字段。V1 与 fixture 继续采用前述 CacheStore 合同。

### 2. Signatures

- `AccountService::resolve_native_upstream_pool(account, PoolSession).await -> Result<Option<UpstreamSessionPoolResolve>, AppError>`。
- `PoolSession<'a> { principal: i64, scope: &'a str, real_session: &'a str, turn: Option<&'a str>, bound: Option<&'a str> }`。作用域为环境与真实入站 UUID 的 JSON 元组，账号与主体单独隔离。
- `store/tui_session_pool.rs::{resolve, lookup, inspect, protect, retain_agent}` 分别负责分配、遥测只读、管理状态、原轮保护及后台代理引用。
- `lookup(pool, account, principal, real, ttl) -> Result<Option<String>, AppError>` 读取已鉴权主体的事件映射。空值保留客户端会话字段。
- `retire_before_unpooled_turn(pool, account, principal, real, started_ms)` 在普通无池轮成功交付时收回旧事件映射。以账号、入口主体、真实会话和本轮准备时刻定位旧记录。
- 追加迁移 `gateway.tui-session-pool.21`，结构与摘要源为 `store/tui_session_pool_schema.rs`。账号表保存 `account_id/revision`；成员表保存 `(account_id,session_id)/last_seen_ms`；绑定表保存唯一 `id`、账号/主体/scope/真实 ID/上游 ID/活跃与停车期限；引用表保存 `turn_id/binding_id/protected_until_ms`。四表名称前缀为 `tui_upstream_pool_`，后缀分别为 `accounts/members/bindings/turns`。账号、成员及原轮删除沿外键级联。
- 迁移 `gateway.tui-pool-telemetry.22` 追加 `tui_upstream_pool_bindings.telemetry_retired_before_ms BIGINT NOT NULL DEFAULT 0`。定义归 `store/tui_pool_telemetry_schema.rs`。已有绑定按缺省值继续参与事件映射。
- 发布端在 `deploy/flower2api/system_release.py::GATEWAY_SCHEMA_SOURCES` 登记迁移 21 和 22 的源码。定义扫描与签发共用该登记。
- 私有准备能力为 `upstream_session_protocol=2` 与 `title_session_mapping_protocol=2`。Rust 准备响应的 `x-v3-tui-upstream-session: 2` 声明能力，发送阶段同名头承载选定 UUID。可选 `x-v3-tui-upstream-bound` 为已固定 UUID 或 `legacy`。状态与 prepare 来自同一已认证源，共同支持版本 2 时启用原生池。
- 状态初报 2 而 prepare 漏报或返回其它版本时，普通新聊天和携带已核验 `receipt_fork_session` 的独立历史工作区可按原兼容模式单次提交。该路径要求 `kind=new`、`workspace_resume!=true` 且 `upstream_session_binding` 缺省或为 null。工作区继续沿原字段校验。协议 0/1 继续沿既有路径。
- 固定绑定、热续轮或工具恢复的协议矛盾在送模型前返回私有 `503`，带单值 `x-v3-tui-error-source: tui_prepare_pool_protocol`。网关将该阶段识别为准备不可用，在授权范围内沿完整历史回退。可回退的续轮在同一个公开 HTTP 请求中归还原准备并认领独立历史。普通准备 503 保持原错误路径。
- `runtime_transport::tui_session_uuid(value: &str) -> bool` 为池入口、准备回执与发送器共用的 UUID 校验。接受 36 位连字符格式中的十六进制大小写。

### 3. Contracts

- 准入、调度、缓存、回执和子代理继续使用真实身份。池满时稳定映射到现有成员，池本身即时分配。账号行先写入并更新 revision，使 SQLite 与 PostgreSQL 对同账号分配串行化。两种 CacheStore 配置均以同一 SQL 来源保存正式 V2 状态。
- 首次映射使用现有稳定哈希和按 ID 排序的成员；持久映射有效时沿用原目标。成员策略时间按 `owner_only/mapped_request` 刷新。SQLite Any 毫秒时间以 `CAST(... AS TEXT)` 读取并解析 i64，避免结果解码截断。
- 三种身份分别是入口真实 ID、唯一私有目录号 `Binding.native_session_id`、池运行 ID。原三字段 Binding 保持严格旧格式。新增 `<session_key>.pool.json` 保存 `version=1/native_session_id/upstream_session_id/history_session_ids`。Rust 与 Python 接受并在写回时保留无关扩展字段；版本、私有归属、核心字段和绑定关系继续核对。无关的损坏历史条目不影响其它有效历史或当前启动，归档恢复仍按可信 UUID 选择。原子发布与发送器锁沿原工作区合同执行。
- `history_session_ids` 保存原始 JSON 数组，旧条目按项筛选合法 UUID。读取缺失、`null` 或非数组的旧索引时使用空列表。当前启动独立核对版本、私有目录号与当前运行 ID。恢复来源同时纳入已核验的当前目录号和运行 ID，实际文件继续核对权限、工作目录与 `sessionId`。解绑或切换前补记已核验旧 ID，以保留其私有历史来源。
- 合法运行 UUID 接受大写、小写与混合大小写。与已持久绑定比较时按 UUID 等值处理，实际 CLI 启动、恢复与控制帧保留已绑定 ID 的原写法，避免改变旧历史档名。真实入站身份仍按原值参与调度和回执归属。
- 共享 `native_session_candidate` 沿开发前的头与正文原字符串一致性规则。池伴随文件与协议 2 新增分支的兼容处理限定在本功能路径。
- CLI 在独立 HOME 内以池 ID 启动或恢复，由原生 SDK 生成会话元数据、请求头及请求/结果事件。热进程和有效续轮核对固定 ID。原生 TLS 封口继续由原发送链所有。
- 冷分支在目录锁内同步新主档，通过同目录的 `RENAME_EXCHANGE` 交换两个文件名。旧主档沿用原 inode，最终归档为 `pool-<池 ID>-<归档 UUID>.jsonl`。两份档案保留原池 ID 的写法。可信历史读取仅访问目录号对应的私有 HOME，并核对伴随文件的历次运行 ID。临时权限判定也独立分配目录号，运行 ID 可复用池成员。
- 交换暂存名在归档名后加 `.swap-<原主档 SHA-256>`。交换前原主档匹配摘要，重试可释放草稿。交换后暂存文件匹配旧摘要，可信读取及重试可处理原归档。读取继续核对权限、目录和 JSONL 会话身份。文件级备份恢复沿用同一内容摘要。
- 交换落盘后，改名失败时继续核对暂存旧档的原摘要。可读的旧档留在暂存名供独立读取，新主档可用原 ID 启动。再次导入已匹配的主档可直接恢复，归档维护错误以 errno 记录并留待后续重试。
- 执行中的原轮通过 `tools=''` 或已认领阶段保持引用。工具及后台代理引用沿原 60 分钟回执期限保护。普通 actor 停车保护复用 5 分钟。`protect` 同时核对原轮、版本和观察器已认领阶段，迟到阶段不能覆盖新阶段。后台代理路由在父轮结束前复制绑定引用。
- TTL 清理和缩容只释放无有效引用的绑定与成员。缩容期间受保护成员可以暂时高于新容量；新聊天继续复用现有成员，排空后收敛。关闭后，来源未固定的新 actor 采用普通身份，已固定进程与有效回执保持原 ID。`size<=0 && PoolSession.bound=None` 在开始池事务和取得账号锁之前返回 `Ok(None)`；来源提供已核验固定 ID 时继续保护及排空事务。
- V2 事件按已选账号、已鉴权入口主体和客户端会话只读查询。在同一读快照内，符合成员有效期的本主体绑定均指向同一未退场上游会话时才递归改写客户端会话与父会话字段。无可信主体、无匹配记录、存在歧义或池查询失败时保留客户端会话字段并转发。`lookup` 沿成员原有效期，`inspect` 懒清理并返回受保护排空成员。
- 经既有入口核验的普通新轮走无池路径时，判定包含池关闭、老 sender、prepare 协商回退和 `legacy` 热会话。普通新轮成功后收回准备前的本主体事件映射。原工具续轮、独立历史续轮及辅助请求沿各自归属。
- 常规回执先提交。清理前只读确认存在旧映射。空结果直接交付响应。存在旧映射时，在同一清理事务中回收旧闲置绑定，并登记仍受回执保护的绑定的事件退场时刻。绑定的 `last_seen_ms` 早于该时刻时，其事件保留客户端身份。池分配和回退期间的旧网关更新 `last_seen_ms` 后，较新活动的绑定仍可用于事件。
- 清理查询失败沿既有日志路径收口，客户端继续取得已完成的响应。
- 旧源和旧宿主沿原协议。升级前热会话标记 `legacy`，完成原生命周期后纳池。兼容诊断使用 `sender_upgrade_required/legacy_hot_session`。SQL 失败时记录脱敏 warn 并沿原可用性合同发送，来源已经固定的 ID 优先保持。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 容量 4，超过 4 个新聊天 | 复用至多 4 个池 ID，真实聊天继续独立 |
| 工具或子代理等待跨池 TTL | 原绑定受保护，续轮沿首次 ID |
| 原检查点年龄 3599 秒 / 满 3600 秒 | 沿原规则可恢复 / 到期拒绝，池不延长工具授权 |
| 容量缩小或关闭 | 原绑定排空，新 actor 按当前配置运行 |
| 新旧组件混用 | 仅共同确认协议 2 时分配新池身份；旧热会话沿兼容模式 |
| 热进程提交目标、私有绑定或历史导入 ID 不符 | 提交或启动边界拒绝 |
| 合法 UUID 仅大小写变化 | 核对等值并保留已有运行 ID 的原写法 |
| `.pool.json` 含无关扩展字段 | 读取和写回保留，版本、私有归属与绑定仍须有效 |
| 历史列表缺失、非数组或含坏旧条目，核心绑定有效 | 当前启动和可信私有主档恢复继续，真实档案仍核对归属 |
| 无池普通新轮正常交付，旧绑定仍受回执保护 | 事件保留客户端会话字段，旧工具可以按原池会话继续 |
| 同账号复用客户端 UUID，事件主体找不到自己的唯一有效目标 | 保留客户端会话字段并照常转发 |
| 从未开池且零绑定，常规回执提交后其他连接持 SQLite 写锁 | 只读确认空结果，终帧继续交付 |
| 从 21 升到 22 后回退旧网关 | 已登记的迁移、绑定和工具回执可继续读取 |
| 初报协议 2、prepare 漏报或版本不同，无固定绑定的普通新轮或已核验的独立新历史 | 沿原兼容路径提交一次 |
| 矛盾准备状态涉及固定绑定、热续轮或工具恢复 | 在发送前标记 `tui_prepare_pool_protocol`，保留原绑定。已核验的完整历史可在本次 HTTP 请求内另开工作区 |
| 固定 ID 的新档写入或原子交换失败 | 原主档保留在原 ID 路径，可直接恢复 |
| 主档交换后进程中断 | 新主档可按原 ID 恢复。旧档按内容摘要可读，重试完成原归档 |
| 主档交换落盘后归档改名失败，暂存旧档通过摘要校验 | 两份历史均可读，同一输入可按原 ID 恢复 |
| 池关闭且无固定绑定，池连接被占用或已关闭 | 在池数据库操作之前返回 `Ok(None)` |
| 存储暂不可用 | 显式记录失败开放，已核验固定身份保持 |

### 5. Scenarios and Examples

两个聊天 A/B 映射到相同 P 时，分别使用 N1/N2 的 HOME。伴随记录示例：

```json
{"version":1,"native_session_id":"11111111-1111-4111-8111-111111111111","upstream_session_id":"22222222-2222-4222-8222-222222222222","history_session_ids":["11111111-1111-4111-8111-111111111111","22222222-2222-4222-8222-222222222222"]}
```

错误用法是将共享 P 直接写入原 Binding 的目录号，或在原绑定的冷恢复中切换运行 UUID。正确处理是独立目录、固定 P 与旧主档归档。回退整个宿主或账号镜像前沿原门禁排空有效工具和后台代理。单独回退旧内核时保留新宿主的固定 ID 导入兼容。

旧记录若已绑定 `AB12CD34-EF56-4789-8ABC-0123DEF45678`，新提交的同值小写 UUID 继续使用该大写 ID 启动或恢复。把无关扩展字段视为格式错误会阻断合法旧绑定；正确处理是保留扩展并核对原核心关系。

核心绑定有效时，`history_session_ids: null` 或 `[null,17,"坏旧条目"]` 均可启动。恢复选择包含已核验当前 ID 的私有主档。将旧索引完整性用作普通启动门槛会误拦该记录。读取时按项筛选可信历史来源，实际恢复时核对文件归属。

固定池会话写新 JSONL 遇到 `ENOSPC` 时，直接恢复继续使用 `--resume <池 ID>.jsonl`。提前移走旧主档会破坏这个入口。原文件保留到原子交换。成功后相同确认历史复用当前主档。

单账号热续轮中，状态探测确认协议 2，prepare 漏报。去掉绑定后继续发送到原热进程会改变原生身份。持有完整工具历史的请求可使用同账号的独立工作区，保留原进程的实际运行 ID。

同账号两个入口主体复用 UUID 时，按账号和 UUID 选最近记录会把事件归到另一个主体。按请求的鉴权主体查询后，两边分别使用自己的有效池号。只有其它主体存在绑定时，当前事件保留客户端 UUID。

客户端已有池号 P 的待回执工具，同 UUID 的普通轮因 prepare 漏报走客户端 UUID 并成功。旧工具绑定仍在，普通轮的事件使用客户端 UUID。网关重启后仍可读到退场时刻。后来原工具按 P 续轮，较新池活动允许后续事件重新使用 P。

### 6. Tests Required

- SQLite 双连接并发分配、持久重启与 PostgreSQL 隔离实例分别核对容量、原子性和账号级联。
- `v2_pool_*` 覆盖稳定映射、只读 revision、两种刷新策略、工具跨 TTL、消费后清理、关闭/缩容及后台代理与迟到阶段。
- `v2_pool_migration_preserves_v20_accounts_and_tool_receipts` 覆盖 20→21→22、旧账号、旧绑定缺省值、工具引用及旧计划兼容。
- `upstream_session_mapping_requires_same_reserved_source` 覆盖协议 0/1/2、初报 2 后漏报或返回 1/3、null/缺省绑定及单次发送；`missing_pool_protocol_cannot_rebind_an_existing_turn` 覆盖固定 new/continuation/recovered 的原绑定保护。工作区及 Python 测试核对旧严格 Binding、独立目录、固定历史、旧控制帧、旧导入签名与临时权限判定。
- `missing_pool_protocol_allows_new_receipt_fork_workspace` 核对独立目录、独立 UUID 与原绑定内容。回环 `tui_quota_and_account_failover` 覆盖单账号完整历史回退一次及普通 503 零次提交。
- `pool_binding_accepts_bad_old_history_and_keeps_current_recovery_source` 核对缺失或损坏的旧索引、当前绑定及解绑后的可信旧 ID。Python `test_missing_or_malformed_pool_history_preserves_current_binding`、`test_current_history_still_requires_its_bound_session_and_work_directory` 覆盖启动兼容和真实恢复文件的错会话、错目录与异常权限。
- `test_pool_fixed_history_preserves_old_branch_and_exposes_each_owned_archive` 核对写入及交换的 `ENOSPC`、原 ID 恢复、旧档 inode、两份档案独立读取、相同历史重试和跨主体隔离。`test_pool_fixed_history_recovers_at_each_process_interruption` 核对写入中、交换前后、归档后的进程中断，覆盖文件级备份恢复及重试。
- `test_pool_fixed_history_reuses_same_id_while_archive_rename_fails` 核对持续改名失败、已匹配主档遇归档同步错误、同 ID 恢复以及故障解除后的归档收口。
- `native_pool_session_accepts_uuid_case_without_changing_real_identity` 与 `pooled_binding_accepts_uuid_case_and_preserves_extensions` 覆盖入口大小写、旧绑定原写法、嵌套扩展保留及错误版本/归属拒绝；发送器测试覆盖持久与提交 UUID 的大小写互换。Python 对应 `test_uppercase_pool_binding_accepts_extensions_and_preserves_runtime_spelling` 和 `test_pool_extensions_keep_version_owner_and_binding_validation`。
- `v2_pool_disabled_new_session_avoids_storage_and_lock` 在连接占用和数据库池关闭时核对快速返回；`v2_pool_uppercase_persistent_binding_drains_when_disabled` 核对关闭后大写旧工具及子代理绑定跨 TTL 排空。
- `v2_pool_telemetry_reuses_persistent_mapping_without_admission_or_refresh` 通过实际 Router 核对根、嵌套和父会话字段的只读映射与普通轮接替。`v2_pool_unpooled_completion_retires_only_idle_older_bindings` 核对入口主体、有效工具引用和较新绑定。
- `v2_pool_event_lookup_isolates_principals_and_requires_one_target` 核对同 UUID 跨主体、同主体多目标和多个一致绑定。
- `v2_unpooled_terminal_survives_empty_pool_write_lock_and_lookup_error` 在常规回执提交后取得独立 SQLite 写锁或模拟池查询失败，逐字节比对末帧。
- 回环网关验收在同一会话的旧工具仍有效时交付普通无池轮。重启网关后核对事件继续用客户端 UUID，随后旧工具沿原池号续轮并恢复该池号的事件映射。
- `deploy/flower2api/verify_tui_session_pool.py --inner-cli-version 2.1.293|2.1.321 --restart-sender` 逐版经过真实网关、发送器与 CLI，核对 8 聊天、容量 4、实际头/元数据同值、共享 ID 的历史隔离、工具及子代理跨 TTL、反序交回、重启和单次工具执行。追加 `--uppercase-sessions` 核对完整大写 UUID 链路。TTL 夹具将策略时间放到窗口末端后等待真实跨界；回执 60 分钟边界另用精确时钟核对。

## Scenario: 普通 CC Messages Session header 对齐

### 1. Scope / Trigger

- Trigger：修改普通 CC Messages 出站 Session header、探针豁免或与池映射的先后关系时适用。
- 这是普通 CC 不一致输入的有限一致性规则，不重建 body 身份、设备、账号或会话；无新增 setting、存储状态或重试。

### 2. Signatures

- `is_session_header_alignment_probe(body: &serde_json::Value) -> bool` 使用原始请求体。
- `align_claude_code_session_header(headers: &mut HashMap<String, String>, path: &str, client_type: ClientType, original_body: &serde_json::Value, rewritten_body: &serde_json::Value)` 只修改出站头。
- 最终会话沿用 `extract_session_id_from_body` 的 JSON-string／legacy 合同；既有 `align_mapped_upstream_session_header` 先执行。

### 3. Contracts

- 仅精确 `/v1/messages`、`ClientType::ClaudeCode`、原始 body 不属于豁免探针时进入普通对齐。
- 最终 body 可提取非空白 session、已有规范头 `X-Claude-Code-Session-Id` 非空白且不同、目标可安全且保真表示为 HTTP header 时，以最终 body 为准更新已有头；不补头、不 trim 写回、不新增 UUID 门槛。
- HTTP/1 会去掉头值边缘 SP／HTAB，因此目标 session 前后带这些字符时跳过普通对齐；全空白、LF／CR／NUL 或其它 HeaderValue 拒绝的目标也保留已有头。不要通过改 body 或提取器掩盖不一致。
- 探针四项同时满足才豁免：`max_tokens` 为整数 1、既有 stream 布尔解释不为 true、tools 缺失或为空数组、messages 恰好一条且 role=user。tools=null／异常类型、stream=true 不豁免；不依赖模型名、文本或拦截开关。合法同形业务请求也保守豁免。
- 既有 mapped 专用分支保持补入／覆盖能力，先处理真正的 body session 映射；新增探针或异常目标 gate 不撤销此前映射结果。API 既有规则、count_tokens 和其它路径不扩大。
- 原始 body 仍用于调度、sticky、RPM、并发、池与诊断；最终 body 只作为新增头的目标来源。不得额外 resolve、刷新 TTL、改变 Hello 去重、重序列化正文或增加 CCH 刷新；R2 根键清理开／关不影响嵌套会话来源。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 普通 CC 已有非空头与最终 body 会话不同 | 只改已有头，body 字节不因本规则改变 |
| 原本一致／缺头／空白头／无可用 body 会话 | 保持既有头状态，不补会话 |
| 非空目标前后 SP／HTAB 或不安全控制字符 | 跳过新增对齐，原 body 与原已有头保留 |
| 原始单 token 豁免探针，无实际映射 | 保留允许的差异 |
| 池已实际改变 body session，包括缺头探针 | 保留旧 mapped 补入／覆盖优先级 |
| 非精确路径／API | 新 helper 不改写，沿用各自既有规则 |

### 5. Scenarios and Examples

- 正常：原 header 为 A、最终 body 会话为 B，普通请求仅将已有 header 设为 B；不改变设备或 billing/CCH。
- 边界：173 最小 warmup 的差异继续保留；池将该探针实际映射到 C 时，旧 mapped 分支仍让 body/header 使用 C。
- 错误：将带前后空格的 body session 直接写进 HTTP 头，接收端会剥离空白，仍不一致；或先 trim 再改 body，扩大身份与 CCH 改写。
- 正确：对不能保真为头值的目标跳过新增普通分支；正常不带边缘空白的非 UUID 会话继续按原提取合同对齐。

### 6. Tests Required

- `gateway_session_header_alignment_ordinary_messages`：实际 Gateway 覆盖 JSON／legacy、三种 stream、清理开／关、头名大小写和原本一致／不一致；最终 CCH 保持有效，仅头不同时 body 字节相同。
- `gateway_session_header_alignment_input_and_path_boundaries`：缺失／空白／损坏会话、LF／CR／NUL、缺头／空头、API 补头和其它路径；断言实际上游最终头与 body。
- `gateway_session_header_alignment_probe_shape`：173／280 合成探针及 stream、tools、消息数、token 类型等反例；不能只测试 helper 或扩大 detector。
- `gateway_session_header_alignment_pool_precedence`：池关闭、admitted、owner_hit、mapped 与失败开放；resolve 次数、owner_only TTL、真实 sticky／诊断维度、Hello 去重。
- `gateway_session_header_alignment_preserves_sessions_with_edge_ows`：JSON／legacy × 清理开／关 × 前后 SP／HTAB，保留原 body 与已有头；正常及内部空白正例仍进入对齐。
- Rust 格式、全量与 CCH 回归通过；仅使用合成 loopback，不把它称为真实 Anthropic 推理或新抓包验证。

## Scenario: Gateway 账号槽位与 RPM Admission 顺序

本节固定分钟 RPM 的规则适用于非 v3 路径；v3 的精确 `/v1/messages` 使用下方「v3 API 稳定会话、智能准入与平滑发送」合同，继续保留加权槽位和 FIFO。

### 1. Scope / Trigger

- Trigger：修改 `GatewayService::handle_request_inner` 中账号选择、账号级 FIFO 队列、请求槽位权重、RPM admission、429 重试或本地拦截顺序时适用。
- 目标：RPM 计数表示“已经获得账号执行槽位、即将进入上游转发链路”的请求数，而不是“进入本地等待队列”的请求数；账号并发槽位使用标准槽位语义展示，内部用整数单位支持 Haiku 半槽。

### 2. Signatures

- 槽位入口：`AccountService::get_or_create_queue(account.id, account.concurrency).await`
- 请求权重：`request_slot_units(path, body) -> u32`；`/v1/messages` 且 `body.model` 小写包含 `haiku` 时返回 `HAIKU_REQUEST_SLOT_UNITS = 1`，其他真实上游请求返回 `DEFAULT_REQUEST_SLOT_UNITS = 2`
- 等待入口：`AccountQueue::acquire(timeout, slot_units).await -> Result<AccountSlotPermit, QueueWaitError>`
- RPM 入口：`AccountService::acquire_account_rpm(account, sticky, session_hash).await -> Result<(), AppError>`
- RPM 状态：`AccountService::get_account_rpm_status(account).await -> AccountRpmStatus`
- 管理端实时并发字段：`current_concurrency`（标准槽位，可小数）、`current_concurrency_units`、`max_concurrency_units`、`active_requests`、`queued_requests`、`queued_request_units`

### 3. Contracts

- `Account.concurrency` 的外部语义是标准并发槽位数；管理员填 `5` 表示最多 5 个普通请求，而不是内部单位数。
- 内部单位固定为 `1 标准槽 = 2 内部单位`；普通/Opus 请求占 2 单位，Haiku 请求占 1 单位。不要把 `concurrency` 存成或显示成翻倍值。
- Gateway 正常上游路径必须先计算 `slot_units` 并获得 `AccountSlotPermit`，再调用 `acquire_account_rpm`。
- 本地拦截路径（assistant prefill、warmup、Auto Mode classifier、telemetry 假响应等）必须在账号槽位获取前返回，不得新增并发槽位消耗。
- 处于 `AccountQueue::acquire(...)` 等待阶段的请求不得递增 RPM。
- 等待队列容量仍按请求数计，保持 `2 × concurrency` 个等待请求；不要按半槽权重扩大为 `4 × concurrency`。
- `AccountQueue` 必须使用 `Semaphore::acquire_many_owned(slot_units)` 保持 Tokio semaphore FIFO 公平性。若队首普通请求需要 2 单位而当前只剩 1 单位，后续 Haiku 请求不得绕过队首。
- 调度的满载判断和 `concurrency_pct` 必须按内部单位计算：`(active_units + waiting_units) / max_units × 100`。
- `QueueWaitError::QueueFull` / `QueueWaitError::Timeout` / `QueueWaitError::Closed` 发生时，该账号 RPM 不得变化。
- 非粘性请求拿到槽位后若 RPM 饱和并返回 `AppError::ServiceUnavailable`，必须释放当前账号槽位并排除该账号后重新选号。
- 粘性请求拿到槽位后若 RPM 饱和，仍按 `acquire_account_rpm` 的等待/本地 429 语义处理，不得随意切号。

### 4. Validation & Error Matrix

| 条件 | 期望行为 |
|------|----------|
| 普通请求进入真实上游路径 | 占 2 内部单位，管理端标准槽位 +1 |
| Haiku `/v1/messages` 进入真实上游路径 | 占 1 内部单位，管理端标准槽位 +0.5 |
| 排队等待槽位 | `queued_requests` 和 `queued_request_units` 可增加，RPM `current` 不增加 |
| 队首普通请求等待 2 单位且只剩 1 单位 | 后续 Haiku 不插队，直到队首请求获得 2 单位或退出 |
| 成功获得槽位且 RPM 未满 | RPM `current += 1`，permit 交给 `SlotReleaseGuard` / `SlotGuardBody` |
| 队列满 | 返回/换号前不消耗 RPM |
| 槽位等待超时 | 返回/换号前不消耗 RPM |
| 管理员缩小并发 | 已有请求不被中断；后台 shrinker 在 permit 释放后吞掉多余内部单位 |
| 非粘性 RPM 饱和 | 释放已获槽位，排除账号并重新选号 |
| 粘性 RPM 饱和 | 保持粘性账号等待；超时后返回本地 429 |

### 5. Good/Base/Bad Cases

- Good：请求 A 占满账号槽位，请求 B 在 FIFO 队列等待；B 等待期间 RPM 不变，A 释放后 B 获得槽位并通过 RPM admission 才递增。
- Good：账号并发为 5 时内部容量为 10；9 个 Haiku 占 9 单位后，新 Opus/普通请求需要 2 单位，必须等待。
- Base：`rpm_limit = 0` 时保持不限 RPM，槽位顺序仍由 `AccountQueue` 控制。
- Bad：把 `slots` 容量直接改成 `2 × concurrency` 却仍让每个请求只 acquire 1 个 permit，会让所有请求都变成半槽。
- Bad：在 `queue.acquire(...)` 前调用 `acquire_account_rpm(...)`，会让排队中或最终超时/队列满的请求提前消耗 RPM。

### 6. Tests Required

- 覆盖等待中请求不增加 `get_account_rpm_status(...).current`。
- 覆盖等待请求获得槽位并通过 RPM admission 后才递增。
- 覆盖 `QueueFull` 和 `Timeout` 不消耗 RPM。
- 覆盖普通请求占 2 单位、两个 Haiku 共享 1 个标准槽位、混合请求按内部单位满载。
- 覆盖队首普通请求需要 2 单位时，后续 Haiku 不绕过队首请求。
- 覆盖等待队列容量仍按请求数限制，不因 Haiku 半槽放大。
- 覆盖缩容不强杀已有请求，并在释放后收敛到新的内部单位容量。
- 覆盖管理 API 返回标准槽位和内部单位字段，前端类型与展示同步。
- 保留非粘性 RPM 饱和换号、粘性 RPM 饱和等待/拒绝、429 后释放槽位的回归测试。

### 7. Wrong vs Correct

#### Wrong

```rust
account_svc.acquire_account_rpm(&account, sticky, &session_hash).await?;
let permit = queue
    .acquire(SLOT_WAIT_TIMEOUT, DEFAULT_REQUEST_SLOT_UNITS)
    .await?;
```

```rust
let slots = Semaphore::new((account.concurrency * SLOT_UNIT_SCALE) as usize);
let permit = slots.acquire_owned().await?;
```

#### Correct

```rust
let slot_units = request_slot_units(&path, &body_map);
let permit = queue.acquire(SLOT_WAIT_TIMEOUT, slot_units).await?;
account_svc.acquire_account_rpm(&account, sticky, &session_hash).await?;
```

```rust
let slots = Semaphore::new((account.concurrency * SLOT_UNIT_SCALE) as usize);
let permit = slots.acquire_many_owned(slot_units).await?;
```

## Scenario: OAuth Usage Scoped 模型窗口

### 1. Scope / Trigger

- Trigger：修改 `service::oauth::fetch_usage`、`GatewayService` 被动用量采集、`AccountService::refresh_usage`、`UsagePollerService`、`apps/web/src/api.ts`、`Accounts.vue` 中 usage 解析或展示时适用。
- 修改受管 `tui_v2` 的真实模型响应、账号发送器回包和网关额度写入时按本场景核对。
- 背景：Claude Code 新版 usage API 可能把模型专属周用量放在 `limits[]` 的 scoped 结构里，而不是顶层 `seven_day_<model>` 字段。

### 2. Signatures

- 上游接口：`GET https://api.anthropic.com/api/oauth/usage`
- 后端入口：`service::oauth::fetch_usage(token, proxy_url).await -> Result<serde_json::Value, AppError>`
- 账号刷新：`AccountService::refresh_usage(id).await -> Result<serde_json::Value, AppError>`
- 后台服务：`UsagePollerService::new(account_svc, interval: Duration, enabled: bool)`；`run()` 在 disabled 时直接返回。v3 使用 `UsagePollerService::for_resets(account_svc)`，仅补充已结束周期的观测。
- 被动解析：`gateway::extract_passive_usage(headers) -> Option<serde_json::Value>`
- 被动写入：`AccountService::update_passive_usage(id, partial, UsageObservationKind).await -> Result<(), AppError>`
- V2 的 Unix `send` 响应控制帧支持可选 `quota_headers` 字段。对象的键为小写官方响应头，值为单值 ASCII 字符串。账号发送器从该字段生成私有 HTTP 响应头。
- 管理端接口：`POST /admin/accounts/:id/usage -> { status: "ok", usage }`
- 前端类型：`UsageData` 包含 `five_hour`、`seven_day`、`seven_day_sonnet`、`seven_day_fable`、`limits`

### 3. Contracts

- `five_hour` / `seven_day` / `seven_day_sonnet` 仍按顶层窗口读取，窗口最少包含 `utilization`，`resets_at` 可为空。
- Fable 周用量必须稳定暴露为 `seven_day_fable`；若上游没有顶层 `seven_day_fable`，从 `limits[]` 中匹配：
  - `kind == "weekly_scoped"` 或 `group == "weekly"`
  - `scope.model.display_name == "Fable"`，或 `scope.model.id` 包含 `fable`
  - `percent` 写入 `utilization`
  - `resets_at` 为字符串时保留，否则写 `null`
- 后端归一化只能补稳定字段，不得删除 `limits`、`spend`、`extra_usage` 等原始字段，方便排查上游变化。
- 前端展示应优先读取稳定字段；为了兼容旧缓存，也可从 `usage_data.limits` 回退提取 Fable。
- Gateway 必须从 Anthropic unified 响应头被动解析 `5h`、`7d` 与 Fable 专属 `7d_oi`；`7d_oi` 归一化为稳定字段 `seven_day_fable`。窗口必须同时具备合法 `utilization` 与未来合理范围内的 `reset`，缺失或异常时不得覆盖已有数据。
- 受管 V2 的原预留已通过凭据校验时，事件源在模型 HTTP 200 或真实上游 429 中采集额度。仅传递 `anthropic-ratelimit-unified-{window}-{field}` 的已知组合。窗口为 `5h`、`7d`、`7d_oi`，字段为 `utilization`、`reset`、`status`、`surpassed-threshold`。控制帧含换行至多 4096 字节。重复头和无法装入控制帧的字段跳过。
- Gateway 在公开 Messages 投影前读取私有额度头，按原账号 ID 异步更新 `usage_data` 和 `usage_fetched_at`。真实 429 的来源标记为 `managed_oauth_http`，按各自窗口状态合并。账号列表沿用现有只读接口。公开响应沿原投影白名单交付。
- 普通业务请求无论成功或 429 都不得调用 usage API。v3（`V3_RUNTIME_URL.trim()` 非空）后台每 15 秒扫描 active OAuth 账号，仅对普通 5h／7d 旧窗口已到期的账号调用既有 `refresh_usage`，独立于历史 `auto_poll_usage` 开关；从未获取或只有非法额度资料的账号不自动补查。非 v3 保留 active OAuth＋`auto_poll_usage=true` 的定时刷新；管理员手动接口继续可用。
- 重置刷新串行发送，账号间隔 500ms，同账号尝试至少间隔 5 分钟，成功但仍返回旧窗口时也遵守此间隔。发送前重新读取账号状态与窗口，沿用更新维护和凭据归属门禁；被动或手动观测已推进周期后跳过刷新。重试记录仅在进程内保存，删除账号后清理。
- 成功响应、PrimePoller 成功和显式 usage 查询使用 `UsageObservationKind::Allowed`；429 使用按窗口构造的 `RejectedWindows`。窗口 `status=rejected` 时视为拒绝，`status=allowed` 时明确视为允许；缺少明确状态时才用 `surpassed-threshold=true/正数` 或 `utilization >= 1.0` 兜底。旧 reset 已到期、新 reset 已推进，且窗口本身未被拒绝时，若旧值和新值仍处于 97% 以上高位，必须保存新 reset 并把首次新周期 utilization 归零；只有真实拒绝窗口保留高位值。
- 被动与主动写入都必须保留本次观察未包含的窗口和扩展字段，包括 `seven_day_sonnet`、`limits`、`spend`、`extra_usage`。

### 4. Validation & Error Matrix

| 条件 | 期望行为 |
|------|----------|
| `limits` 缺失或不是数组 | 不补 `seven_day_fable`，保留原始 usage |
| `limits` 前置项 `scope: null` | 跳过该项，继续查找后续 scoped 项 |
| Fable scoped 项 `percent` 非数字 | 不补窗口，避免 UI 展示脏值 |
| Fable scoped 项 `resets_at: null` | 窗口保留 `resets_at: null`，前端显示 `—` |
| 顶层已有 `seven_day_fable` 对象 | 保留顶层对象，不用 `limits` 覆盖 |
| 成功响应携带完整 `7d_oi` | 被动写入 `seven_day_fable`，不调用 usage API |
| 受管 V2 成功响应携带完整窗口 | 流式、JSON 和原工具续轮均按实际执行账号写入窗口 |
| V2 私有额度字段缺失、旧版发送器、本地开发提供方或本地合成拒绝 | 保留账号额度，沿对应来源的原响应传输 |
| 429 携带完整 `7d_oi` 且该窗口 `status=rejected` | 按拒绝样本持久化；Fable 耗尽只影响 Fable 模型族 |
| 5h 触发 429，7d/Fable 窗口为 `status=allowed` 且携带跨周期高位值 | 仅 5h 参与限流；7d/Fable 保存新 reset 并将首次 utilization 归零 |
| 旧 99%/100% reset 已到期，成功样本给出新 reset 但仍是高位 | 新 reset 保留，首次 utilization 写 0 |
| 同一新 reset 的后续完整样本 | 按响应头真实值正常更新 |
| 非 v3 且 `auto_poll_usage=false` | 后台 poller 不查询该账号 usage |
| v3 普通窗口有效／从未获取／非法数据，历史开关任意 | 重置扫描不查询 usage |
| v3 active OAuth 普通旧窗口已到期，历史开关任意 | 后台刷新；同账号 5 分钟内跳过重复尝试 |
| 账号已停用／非 OAuth／凭据由本地管理或正在交接 | 跳过目标或由既有归属门禁拒绝上游访问 |
| 管理员手动刷新 / 非 v3 且 `auto_poll_usage=true` | 允许主动查询 usage，结果仍经过 rollover 合并 |
| 上游返回 401/403/429 | 维持现有 `AppError` 分类，不吞错误体 |

### 5. Good/Base/Bad Cases

- Good：usage 先返回 session/weekly all 两个 `scope: null` limit，后返回 Fable scoped limit；解析器跳过前两项并补出 `seven_day_fable`。
- Good：Fable 成功响应带 `7d_oi utilization/reset`，Gateway 收到响应头后异步写入 `seven_day_fable`，整个请求生命周期不访问 usage API。
- 受管 V2 首轮可以通过 `"quota_headers":{"anthropic-ratelimit-unified-5h-utilization":"0.25","anthropic-ratelimit-unified-5h-reset":"<未来窗口时间>"}` 交付 25% 的 5h 样本。后续只有 5h 样本时，周窗口保留上次有效观察。
- 错误用法是用响应正文里的 Token 数推算订阅百分比。正确做法是读取同一模型响应的官方窗口，待账号列表读回真实快照。
- Good：旧 7d 为 99% 且 reset 已过期，下一次成功响应把 reset 推到下周但仍回 99%；合并层保存新 reset 并返回 0%，后续同 reset 的真实样本可继续更新。
- Base：非 v3 沿用账号开关轮询；v3 只在普通旧窗口结束后补查，手动查询可用。
- Good：5h 旧窗口到期，后台刷新取得 `utilization: 0, resets_at: null` 后停止补查；调度按真实零用量计算。错误做法是让未知资料触发每轮查询；正确处理是仅刷新 `reset_pending`，失败后等待重试间隔。
- Base：只返回传统 `five_hour` / `seven_day`；保留已有 Fable 数据，不主动补查。
- Bad：直接假设 `limits[0]` 就是 Fable，或遇到第一个 `scope: null` 用 `?` 提前返回，导致真实 Fable 项被漏掉。
- Bad：在 Fable body EOF 或 429 后自动调用 usage API，绕过 `auto_poll_usage` 显式开关。
- Bad：只看新 reset 在未来就相信仍为 99%/100% 的成功样本，会把上一周期用量重新带入新周期。

### 6. Tests Required

- `service::oauth` 单测覆盖：前置 `scope: null` 项、Fable scoped 项、已有顶层 `seven_day_fable` 不覆盖、非 Fable scoped 项忽略。
- `service::gateway` 单测覆盖：5h/7d/7d_oi 完整解析、秒/毫秒 reset、缺失字段、非法数值和异常时间。
- `service::account` 单测覆盖：Allowed rollover 高位清零、已下降值采用、同周期后续更新、RejectedWindows 仅保留明确拒绝窗口高位及未观察字段不丢失。
- `service::gateway` 单测覆盖：429 按窗口 `status` 判定拒绝，显式 `allowed` 优先于高位 utilization，缺少 status 时兼容数值型 `surpassed-threshold`。
- V2 源端测试核对实际模型头、200 的两种投影、429 来源和控制帧大小。Rust 发送器测试核对同账号预留、头名白名单以及本地错误无法写入额度。隔离回环从公开 Messages 到 `GET /admin/accounts` 验证流式、工具续轮、缺项保留、按窗口判定 429 和单次模型提交。
- `UsagePollerService` 使用真实 SQLite 账号与本地 TCP 代理，验证 disabled 零连接、enabled 保留轮询；账号 auto_poll_usage 不被改写。
- `reset_refresh_targets_expired_windows_and_throttles_retries`：仅到期的活动 OAuth 账号产生连接，覆盖开关关闭、未知资料、有效窗口、零用量无 reset、停用与非 OAuth、失败冷却和新观测后停止。
- 静态搜索必须确认 `refresh_usage` 只由 usage poller 和管理端手动接口等显式入口调用，不存在 Gateway 请求后刷新链路。
- `services/gateway/web` 构建必须通过 `npm run build`，确保 `UsageData` 类型与 `Accounts.vue` 展示同步。
- 改动 `fetch_usage` 后至少跑 `cargo test`，确认账号调度和 usage 相关共享测试不回归。

### 7. Wrong vs Correct

#### Wrong

```rust
let model = item.get("scope")?.get("model")?;
```

#### Correct

```rust
let Some(model) = item.get("scope").and_then(|scope| scope.get("model")) else {
    continue;
};
```

## Scenario: 每账号 5h/7d 用量控制线

### 1. Scope / Trigger

- 修改账号用量限制、消息选号、sticky、账号新建/编辑页或 bench 创建账号兼容性时适用。
- 控制线约束网关消息分配，依据最近观测的真实额度百分比；与本地请求费用统计、RPM、Fable 专属额度分别处理。

### 2. Signatures

- `Account.five_hour_usage_limit_percent: i32`、`seven_day_usage_limit_percent: i32`，serde 缺失默认 0；SQLite/PostgreSQL 对应列为 `NOT NULL DEFAULT 0` 整数。
- `POST /admin/accounts` 对 CC 可提交两个 JSON 整数字段（缺失默认 0），对 AGY 创建仍拒绝非零控制线；`PUT /admin/accounts/{id}` 对 CC 与 AGY 均放行两个控制线字段（0–100 整数，未提交保留既有值），对 AGY 仍拒绝 `auto_poll_usage` 等非 AGY 字段。
- `AccountSelectionContext.usage_limits_enabled: bool` 仅在网关精确 `/v1/messages` 路径为 true，`disabled()` 为 false；普通窗口控制不依赖请求模型名。
- `AccountService::update_account_usage_limits(&self, account: &Account) -> Result<(), AppError>` 校验后调用 `AccountStore::update_usage_limits`，只写两个控制线和 `updated_at`。
- `account_usage_limit_reached(account)` 对 CC 普通 `five_hour`、`seven_day` 窗口进行判断；`Account::agy_group_usage_limit_reached(&self, group: AgyQuotaGroup, now: DateTime<Utc>) -> bool` 对 AGY 按模型组（`Gemini` / `ClaudeGpt`）独立检查 5h/weekly 窗口。`select_account_with_selection_context` 与 `rank_agy_candidates` 在各自普通候选路径执行控制线过滤（仅 AGY 原工具回执续轮经 `select_agy_smart` 且 `receipt_account.is_some()` 时 `check_quota=false` 豁免以保持原生续轮归属；常规生成与 `select_agy_history_account` 独立历史续轮均执行控制线过滤）。

### 3. Contracts

- 两个控制线分别接受 0～100 的整数，0 关闭，1～100 为百分比；新账号、旧库升级及 bench 省略字段的创建请求均默认关闭，不新增全局设置或继承关系。
- 只有窗口用量为有限非负数字、`resets_at` 是未来 RFC3339 时间且 `utilization >= limit` 时命中；不使用调度评分的衰减百分比。未知、非法或过期窗口不据此拦截。
- OAuth 与 SetupToken 的普通窗口同样适用；不要照搬 Fable helper 的 OAuth-only 条件。
- sticky 达线时加入本轮排除并保留原绑定，只有替代账号实际承载后才重绑；无替代账号返回本地 `TooManyRequests`。普通候选先遵守 Token 范围和运行时排除，再过滤额度，最后执行既有 RPM/优先级/评分。
- 通用与 Fable 规则同时适用；混合达线不能回退到任何受限账号。普通账号阈值可以不同，错误信息不能把它们描述为同一全局阈值。
- 达线不改变 active/disabled 或写入 `rate_limit_reset_at`；窗口到期、调高或关闭上限后下次选号恢复，同时继续遵守其他窗口、Fable 与真实上游冷却。
- 判断点是选号读取到的账号快照；已分配、排队或执行中的请求不取消，不预扣/预测，不保证单次或并发请求严格不越线，不新增主动 usage 查询。
- count_tokens、管理接口、后台 poller/PrimePoller 和独立 CLI 不套用新控制线；不能宣称它限制全部账号用量来源。本地拦截保持原消息链路顺序。
- 服务创建、CLI 身份创建、更新均校验值域；动态更新必须在状态或配置写入前拒绝错误类型与越界值。同次提交 active/disabled 与控制线时仍须保存控制线，只写必要字段，不能把旧快照的凭据或状态整行回写。
- 账号表单所有初始化、新建、编辑、授权导入、保存入口必须同步；列表额度区显示已配置上限。控件为 0～100、步长 1，空值不能被转换成关闭限制的 0。
- bench 的现有创建载荷继续省略新字段，保留并发 4、RPM 50、session 池 4/owner_only 和 rewrite 等既有默认；后续关联、OAuth 刷新和进程指标导入不能清掉管理员设置的控制线。
- 双库 schema、幂等补列、INSERT/UPDATE bind 顺序、`ACCOUNT_COLS` 和 row mapping 必须同步；PostgreSQL JSONB 与时间列通过文本投影适配 SQLx Any，具体类型约束见 [Settings & Database](settings-database.md#account-字段同步)。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 账号 A 的 5h=80/7d=60，任一窗口恰好达线 | 跳过 A；可用替代账号仍按既有范围和评分选择 |
| 两个窗口分别为 79.9%/59.9% | 允许 A，不提前预留缓冲 |
| 0 / 100 控制线 | 0 不检查该窗口；100 在 99.9% 允许、100% 命中 |
| 已达线账号无可用替代 | 本地 429，保留原 sticky，不调用上游 |
| 窗口未知、无效或过期 | 不按该窗口拦截；其他有效窗口仍可拦截 |
| 创建/更新字段为负数或大于 100 | BadRequest，旧数据不变 |
| 字段为字符串、布尔、小数或 null | 创建反序列化拒绝，动态更新 BadRequest，不静默忽略 |
| 仅更新一个控制线或不提交两个字段 | 另一个值或两个既有值保留 |
| 状态快捷操作同时提交控制线 | 状态与控制线都生效，保留新凭据和其他策略 |
| 两次迁移或刷新凭据/指标 | 非零控制线保留 |
| AGY 某模型组达 5h/weekly 控制线（普通生成 vs 工具回执续轮） | 普通生成跳过该账号（全达线返回本地 429，不改 `status` / `rate_limit_reset_at`）；工具回执续轮豁免以维持原生续轮归属；另一未达线模型组仍可接单 |
| AGY `POST /admin/accounts` 非零控制线 / `PUT` 提交 `auto_poll_usage` | BadRequest 拒绝；`PUT` 仅放行 0–100 整数控制线 |

### 5. Scenarios and Examples

- 正常：A 的上限为 80/60，B 为 90/70；A 的 5h 观测为 85% 后不能继续承载消息，同样用量的 B 仍可使用。
- 基础/边界：bench 新建账号省略字段，两个值均为 0；管理员在 cc2api 编辑页设置 80/60，后续凭据同步不会恢复为 0。
- 错误：直接设置 `rate_limit_reset_at` 表示管理员控制线，或状态切换后把旧 Account 整行更新，会延迟配置恢复或覆盖新凭据。
- 正确：每次消息选号只读窗口与账号阈值；状态与控制线组合更新走独立控制线 SQL，保持其余字段和真实上游冷却。

### 6. Tests Required

- `tests/account_scheduler_test.rs::usage_limits_*`：两窗口/两类账号、临界值、独立阈值、Token 范围、sticky 保留与重绑、全部达线、关闭/调高/重置恢复、脏窗口、Fable 叠加和服务校验。
- `handler::router::tests::usage_limits_*`：bench 旧载荷默认、局部更新、错误类型/范围无部分写入、状态与控制线组合保存。
- `gateway::tests::usage_limits_gateway_filters_messages_and_preserves_count_tokens`：真实本地上游账号选择、达线无上游发送、count_tokens 兼容与调高热生效。
- `tests/account_store_timestamp_test.rs::usage_limits_*`：SQLite/PostgreSQL 旧库缺列升级、重复迁移、创建/更新/详情/分页/调度字段往返，以及凭据/指标/状态变化后独立控制线写入不覆盖其它字段。
- 管理页构建及真实输入保存/回显/0 关闭/非法输入不提交/新建重置；必需 `cargo fmt --check`、完整 `cargo test --locked`、`npm run build`。

## Scenario: Fable 周用量上限 fallback

### 1. Scope / Trigger

- Trigger：修改 `/v1/messages` 账号选择、sticky session、Fable 周用量识别、上游 429 分类、settings 热刷新或 Settings 页 Fable 控件时适用。
- 目标：当 OAuth 账号最近观测的 Fable 周用量达到管理员设置的全局上限时，不再向该账号分配新的 Fable 请求；低于上限的账号仍使用原 sticky、RPM 和综合评分，不做主动均衡。

### 2. Signatures

- Setting keys：`fable_sticky_quota_fallback_enabled=true`、`fable_weekly_usage_limit_percent=50`；百分比只允许 `1..=100` 的整数字符串。
- 默认常量：`DEFAULT_FABLE_STICKY_QUOTA_FALLBACK_ENABLED`、`DEFAULT_FABLE_WEEKLY_USAGE_LIMIT_PERCENT`。
- Gateway 热缓存：`reload_fable_sticky_quota_fallback_enabled()` 与 `reload_fable_weekly_usage_limit_percent()`；启动时必须各调用一次，管理端更新对应 setting 后必须 reload。
- 请求上下文：`AccountSelectionContext { fable_quota_fallback_enabled: bool, fable_weekly_usage_limit_percent: u32, request_model: Option<String> }`。
- 账号选择：`AccountService::select_account_with_selection_context(session_hash, exclude_ids, allowed_ids, context).await -> Result<SelectedAccount, AppError>`。
- 429 分类：`AccountService::handle_rate_limit_with_context(account, retry_after_secs, body, usage, context).await -> Result<RateLimitDecision, AppError>`。
- 账号可用性判断：`account_fable_weekly_usage_limit_reached(account, limit_percent) -> bool`。
- 新决策分支：`RateLimitDecision::RetryOtherAccount` 表示当前账号仅对本请求模型不可用，调用方可排除该账号后重试其他账号。

### 3. Contracts

- Gateway 只有在 `path == "/v1/messages"` 时才允许启用 Fable fallback；`count_tokens`、bootstrap、usage poller、PrimePoller 和其它入口必须保持 disabled 语义。
- Fable 模型按小写化后的 `claude-fable-5`、`claude-fable-5-1` 及各自的 `[...]` 后缀匹配。不要用包含匹配覆盖其他模型名。
- Fable 周用量达到上限必须同时满足：账号为 `AccountAuthType::Oauth`、`usage_data.seven_day_fable.utilization >= context.fable_weekly_usage_limit_percent`、`resets_at` 是未来 RFC3339 时间。不要复用普通 usage 的 `USAGE_HIT_THRESHOLD = 97.0`。
- `utilization` 缺失或不是数字、`resets_at` 缺失/非法/已过期时视为未达到上限，避免脏缓存误伤账号。
- SetupToken 即使缓存里有脏的 `seven_day_fable`，也必须保持旧 sticky 行为。
- sticky 账号达到上限时，只把该账号加入本轮 `runtime_exclude_ids`，并刷新原 sticky TTL；不要删除旧 sticky。只有替代账号真实承载请求后，才通过已有 `should_bind_session` / `bind_selected_session` 覆盖 sticky。
- 非 sticky Fable 请求应先过滤达到上限的账号；若所有允许候选都达到上限，返回包含配置百分比的 `AppError::TooManyRequests`，不要落到普通 `ServiceUnavailable("no available accounts")` 或回退到已达上限账号。
- 低于上限的候选继续使用现有 API Token allow/block、优先级、通用 7d/5h、并发和 RPM 逻辑；不得按 `seven_day_fable` 排序、加权或主动均衡。
- 请求开始前低于上限即可执行；单次请求使实际用量轻微越线是允许的，只有 usage 被动/主动写回后的后续请求才按新观测值过滤，不预测单次请求成本。
- sticky 账号 RPM 饱和不属于 Fable 周用量 fallback，仍走 `acquire_account_rpm` 的等待或本地 429，不能换号破坏 prompt cache。
- Fable OAuth 429 且开关启用时，先识别通用 `seven_day` / `five_hour` 窗口并写账号级冷却；若通用窗口未命中，则返回 `RateLimitDecision::RetryOtherAccount`，不要写账号全局 `rate_limit_reset_at`。
- Fable 429 如需返回 Fable reset 信息，必须使用同一请求上下文阈值；本地 usage 未达到上限时，Gateway 只能使用本次 429 的 `7d_oi` 响应头做被动采集和模型级换号，不得触发 usage API。
- 新增 `RateLimitDecision` 分支后，所有 `match RateLimitDecision` 的调用方必须显式处理 `RetryOtherAccount`，不能把它误当成 `Quarantined`。
- 新 setting 必须同步默认常量、SQLite/PostgreSQL 共用的缺失键插入、管理 API GET/PUT 校验、Gateway 启动加载/保存后热刷新和 Settings 数字控件；非法存量值在 service reload 时回退默认 `50`，热路径不得 panic。
- 设置为 `100` 可恢复此前明确 100% 才过滤的阈值语义；关闭 `fable_sticky_quota_fallback_enabled` 可完全停用本规则，且二者都应热生效。

### 4. Validation & Error Matrix

| 条件 | 期望行为 |
|------|----------|
| 开关开启、阈值 50，sticky OAuth usage 为 50% 且 reset 在未来 | 本轮排除 sticky 账号，尝试选择替代账号 |
| 开关开启、阈值 50，sticky OAuth usage 为 49% | 保持原 sticky 账号 |
| 开关关闭，同样的 sticky 账号 usage 为 100% | 保持原 sticky 账号 |
| Fable sticky 达到上限且没有替代账号 | 返回 `TooManyRequests`，旧 sticky 绑定保留 |
| 非 sticky 候选分别为 50% 和 49% | 过滤 50% 账号，49% 账号进入既有评分 |
| 所有允许候选都达到上限 | 返回包含阈值的 `TooManyRequests` |
| 阈值 100，usage 为 99% / 100% | 99% 允许，100% 过滤 |
| 非 Fable 模型请求 | 忽略 `seven_day_fable`，保持普通 sticky / 调度行为 |
| SetupToken 账号带 `seven_day_fable` 脏缓存 | 忽略该窗口，保持 sticky |
| Fable 窗口缺失、非法或 reset 已过期 | 视为未达到上限 |
| sticky 账号 RPM 饱和 | 不触发 Fable fallback，保持等待/本地 429 |
| Fable OAuth 429 命中 `seven_day` 或 `five_hour` | 写账号级冷却并返回 `Quarantined` |
| Fable OAuth 429 未命中通用窗口 | 返回 `RetryOtherAccount`，不写全局冷却 |
| setting 为 `0`、`101`、小数或文本 | 管理 API 返回 `BadRequest`，旧配置不变 |

### 5. Good/Base/Bad Cases

- Good：阈值为 50，用户会话 sticky 到账号 A，A 的 `seven_day_fable` 为 50% 且 3 天后 reset；同 token 允许 49% 的账号 B，Gateway 对本次请求选择 B，真实上游成功后把 session 绑定到 B。
- Good：A 的普通周限额 `seven_day` 也为 100%；Fable 429 必须隔离 A 到通用 reset 时间，而不是继续换号重试导致所有模型都反复撞墙。
- Base：没有 `request_model`、模型不是 Fable、开关关闭或 Fable 窗口无效时，`AccountSelectionContext::disabled()` / 窗口校验保持旧行为。
- Bad：继续把固定 `100` 写死在账号 helper 中，会让管理员保存的百分比只在 UI 显示而不影响调度。
- Bad：把通用 `USAGE_HIT_THRESHOLD = 97.0` 当成 Fable 上限，或根据预估消耗提前留缓冲，都会绕过管理员设置的明确控制线。
- Bad：发现 sticky Fable 达到上限后直接 `delete_session`，没有替代账号时用户后续非 Fable 请求也会丢失原 sticky。

### 6. Tests Required

- `tests/account_scheduler_test.rs` 覆盖：49% 保持 sticky、50% 选择替代账号、替代账号可重绑、无替代账号返回 429 且旧 sticky 保留、非 sticky 过滤、所有候选达到上限、开关关闭、阈值 100、非 Fable 和 SetupToken。
- `src/service/account.rs` 单测覆盖：配置阈值比较、未来/过期/缺失/非法窗口、SetupToken 忽略，以及 Fable OAuth 429 的 `RetryOtherAccount`、通用 `seven_day` / `five_hour` `Quarantined` 和 credit 行为。
- `src/store/db.rs` / `src/handler/router.rs` / `src/service/gateway.rs` 覆盖：默认 key 为 `50`、非法值拒绝、合法保存后热刷新、非法存量值 reload 回退默认。
- Settings 改动后必须运行 `services/gateway/web` 的 `npm run build`，确保数字控件、校验和 `SettingsMap` 可构建。
- 后端改动后至少运行 `cargo fmt --check`、`cargo test`；settings / handler / gateway 同时改动时再跑 `git diff --check`。
- 静态搜索确认普通 Gateway 请求没有新增 `refresh_usage` 调用，且未在账号评分中引入 `seven_day_fable`。

### 7. Wrong vs Correct

#### Wrong

```rust
if check_usage_window(&account.usage_data, "seven_day_fable", 100.0).is_some() {
    self.cache.delete_session(session_hash).await?;
    exclude_ids.push(account.id);
}
```

```rust
match rate_limit_decision {
    RateLimitDecision::Quarantined | RateLimitDecision::RetryOtherAccount => return last_resp,
    _ => {}
}
```

#### Correct

```rust
if context.is_fable_quota_fallback_active()
    && account_fable_weekly_usage_limit_reached(
        &account,
        context.fable_weekly_usage_limit_percent,
    )
{
    runtime_exclude_ids.push(account.id);
    let _ = self
        .cache
        .set_session_account_id(session_hash, account.id, STICKY_SESSION_TTL)
        .await;
}
```

```rust
match rate_limit_decision {
    RateLimitDecision::RetryOtherAccount => exclude_ids.push(account.id),
    RateLimitDecision::Quarantined => return last_resp,
    _ => {}
}
```

## Scenario: 受信任管理端解析 OAuth 凭据

### 1. Scope / Trigger

- 修改 `POST /admin/accounts/:id/oauth-credentials/resolve`、`AccountService` OAuth refresh 锁、usage 获取 token，或新增需要消费最终 AT/RT 的受信任服务时适用。
- 该接口用于让外部 orchestrator 复用 cc2api 的单一 RT 刷新所有权，不是浏览器或普通网关 token 的公开接口。

### 2. Signatures

管理 API：

```http
POST /admin/accounts/:id/oauth-credentials/resolve
Authorization: Bearer <admin password>
Content-Type: application/json

{
  "min_validity_seconds": 2400,
  "force_refresh": false
}
```

响应：

```json
{
  "account_id": 1,
  "access_token": "<secret>",
  "refresh_token": "<secret>",
  "expires_at": 0
}
```

service 入口：

```rust
AccountService::resolve_oauth_credentials(
    id: i64,
    min_validity_seconds: i64,
    force_refresh: bool,
) -> Result<OAuthCredentialSnapshot, AppError>
```

### 3. Contracts

- handler 默认 `min_validity_seconds=2400`，只允许 `60..=7200`；`force_refresh` 默认 false。
- 只接受 `status=active` 且 `auth_type=oauth` 的账号，AT、RT、`expires_at` 任一缺失都拒绝返回。
- 每次 resolve 都必须获取 `oauth:refresh:account:<id>` cache lock，即使当前 AT 仍有效也不能走无锁快路径；这样返回快照不会与 Gateway、usage poller 或另一个 resolve 的 RT 轮换并发。
- 获锁后重新读取账号；需要刷新时复用同一 refresh 实现并落库；返回前再次读取账号，确保 AT/RT/过期时间来自同一次最终存储状态。
- `force_refresh=true` 只用于消费者已经观察到 401 的单次恢复。调用方不得用它做周期轮询，也不得自行拿响应 RT 调 OAuth endpoint。
- `resolve_upstream_token` 只允许临时刷新失败时使用仍有效 AT 的兼容 fallback；永久凭据错误不得回退。管理端 resolve 不允许返回不满足最小有效期的旧快照。
- `refresh_usage` 通过同一 token resolve 链路获取 AT，避免 usage poller 与管理端消费者形成第二条无锁刷新路径。
- tracing、错误和测试输出不得记录 AT、RT、Authorization、邮箱/UUID 的真实映射。

### 4. Validation & Error Matrix

| 条件 | 结果 |
|------|------|
| `min_validity_seconds < 60` 或 `> 7200` | `BadRequest` |
| 账号不存在 | 现有 store 的 not found 错误 |
| 账号 disabled | `BadRequest`，提示不是 active |
| SetupToken 账号 | `BadRequest`，提示不是 OAuth |
| AT 剩余时间满足要求 | 仍获取账号锁，最终重读后原样返回 |
| AT 临期或 `force_refresh=true` | 锁内刷新、落库、最终重读后返回 |
| refresh token 缺失 | 更新 auth error，返回 `PermanentCredential` |
| refresh 返回 `invalid_grant` | 返回 `PermanentCredential`，不使用旧 RT/AT 伪装成功 |
| 等待锁超时 | `ServiceUnavailable`，不返回锁前快照 |

### 5. Good/Base/Bad Cases

- Good：Gateway 正在轮换 RT，bench resolve 等待同一 lock；锁释放后重新读库并拿到新 AT/RT，而不是返回进入函数时的旧副本。
- Base：AT 仍有 1 小时有效期，resolve 获取锁后不发 refresh 请求，只最终重读并返回当前快照。
- Bad：先检查 `has_valid_oauth_access_token`，有效就直接返回；检查后到返回前另一个刷新者可能已经轮换 RT。
- Bad：管理端 resolve 刷新失败后返回仍有效旧 AT；bench 会把不满足本次运行窗口的凭据当作已准备完成。

### 6. Tests Required

- handler 单测覆盖默认值、60/7200 边界和越界拒绝。
- service 单测覆盖有效 AT 不刷新但仍返回完整快照、非 OAuth/disabled 拒绝。
- 人工占用账号 refresh lock，启动 resolve 后断言其等待；更新 store 的 AT/RT 并释放锁，断言返回更新后的最终快照。
- refresh 成功/失败路径断言 lock 总会释放，响应和日志不包含额外账号字段。
- 完整改动至少运行 `cargo fmt --check` 和 `cargo test`。

### 7. Wrong vs Correct

#### Wrong

```rust
let account = self.store.get_by_id(id).await?;
if account.has_valid_oauth_access_token(min_validity_seconds) {
    return Ok(snapshot_from(account));
}
```

#### Correct

```rust
let lock_key = format!("oauth:refresh:account:{}", id);
let lock_owner = Uuid::new_v4().to_string();
let acquired = self
    .cache
    .acquire_lock(&lock_key, &lock_owner, OAUTH_LOCK_TTL)
    .await?;
if acquired {
    let result = self.resolve_oauth_credentials_locked(id, policy).await;
    self.cache.release_lock(&lock_key, &lock_owner).await;
    return result;
}
```

有效 AT 也必须在同一账号锁内最终重读后返回。

## Scenario: OAuth Token 预解析永久凭据错误停用与切号

### 1. Scope / Trigger

- 修改 OAuth token endpoint 错误分类、`AccountService::resolve_upstream_token`、Gateway 请求转发前 Token 预解析，或账号认证失败停用逻辑时适用。
- 目标是在账号级凭据已确定永久失效时停用当前账号并在同一请求内切号，同时避免 OAuth endpoint 临时故障触发批量误停或逐账号放大。

### 2. Signatures

```rust
AppError::PermanentCredential(String)

oauth::refresh_oauth_token_at(
    refresh_token: &str,
    proxy_url: &str,
    token_url: &str,
) -> Result<RefreshedOAuthTokens, AppError>

AccountService::resolve_upstream_token(id: i64) -> Result<String, AppError>
AccountStore::disable_for_auth_failure(id: i64, reason: &str) -> Result<(), AppError>
AccountService::disable_for_auth_failure_if_current(expected: &Account, reason: &str) -> Result<(), AppError>
```

- Gateway 适用入口为 `/v1/messages` 与 `/v1/messages/count_tokens`。
- `PermanentCredential` 的外部 HTTP 映射保持 503；所有候选耗尽时返回 Anthropic `api_error` 形状的通用 503。

### 3. Contracts

- OAuth 非 2xx 响应只读取最多 4 KiB 错误体，并只接受最长 64 字符、由 ASCII 字母数字、`_`、`-` 组成的短 `error` 码。不得记录 `error_description`、完整响应正文、AT、RT、Authorization、Cookie 或代理密码。
- 仅客户端错误且状态不是 429、短错误码为 `invalid_grant` 时返回 `PermanentCredential`。429、5xx、网络/超时、响应解析失败和其他错误码保持临时错误；临时 HTTP 状态优先于响应体中的 `invalid_grant` 文本。
- OAuth 账号缺少 refresh token 时必须在有效 AT 快路径之前返回 `PermanentCredential`；有效 AT 不能掩盖已无法续期的账号状态。
- 永久凭据错误必须保留到 Gateway，不得包装回普通 `ServiceUnavailable`，也不得使用仍有效旧 AT fallback。临时错误可继续复用尚未过期的 AT，并且不得切换到其他账号放大 token endpoint 故障。
- 只有 Gateway 请求调度路径负责停用账号；管理端 resolve、usage、telemetry 和后台任务可观察该错误，但不得仅因一次解析调用自行修改账号状态。
- Gateway 收到 OAuth `PermanentCredential` 后调用 `disable_for_auth_failure_if_current`，按原 AT/RT 且仍为 active OAuth 的条件写入。实际命中时原子写入 `status=disabled`、相同的 `auth_error` / `disable_reason` 并清空两项限流时间；已换凭据或人工停用时忽略旧回包，SQL 失败仍向上返回。无条件 `disable_for_auth_failure` 保留给既有 SetupToken 路径。
- 停用成功后把账号加入本轮 `exclude_ids`；`/v1/messages` 还必须显式释放当前 slot，再继续账号选择。sticky 选择必须服从同一排除集合，同一请求内每个永久失效账号最多探测一次。
- 永久凭据排除必须使用独立状态判断，并在候选耗尽时优先于历史 429 返回通用 503；不得改变普通 401 恢复失败与历史 429 的既有优先级。

### 4. Validation & Error Matrix

| 条件 | 分类 | Gateway 行为 |
|------|------|--------------|
| HTTP 400，`error=invalid_grant` | `PermanentCredential` | 原子停用、排除并切号 |
| refresh token 缺失，即使 AT 仍有效 | `PermanentCredential` | 不调用 token endpoint，原子停用并切号 |
| HTTP 429，即使正文含 `invalid_grant` | 临时错误 | 不停用、不跨账号重试；有效 AT 可 fallback |
| HTTP 5xx，即使正文含 `invalid_grant` | 临时错误 | 不停用；有效 AT 可 fallback |
| 网络、超时或响应解析失败 | 临时错误 | 不停用；无有效 AT 时保持当前失败语义 |
| 首账号永久失效、后续账号可用 | 永久错误已隔离 | 当前请求由后续账号完成，不向客户端泄漏前一账号错误 |
| 所有候选永久失效 | 永久错误已隔离 | 返回通用 Anthropic 503，每个账号最多探测一次 |
| 先收到 429、后遇永久凭据错误 | 永久错误已隔离 | 返回通用 503，不返回旧 429 |
| 账号停用 SQL 失败 | 存储失败 | 立即返回错误，不继续切号 |

### 5. Good/Base/Bad Cases

- Good：高优先级 OAuth 账号刷新返回 `invalid_grant`，Gateway 原子停用并排除该账号，释放 slot 后由第二账号完成原请求；后续请求不再调度失效账号。
- Base：token endpoint 返回 503，旧 AT 仍有效；请求继续使用旧 AT，账号保持 active，备用账号不参与本次请求。
- Bad：根据完整错误字符串包含 `invalid_grant` 决定停号；429/5xx 代理错误可能夹带该文本，造成批量误停。
- Bad：先检查 AT 有效期再检查 RT 是否存在；缺失 RT 的历史账号会继续被调度，直到 AT 过期后才暴露故障。
- Bad：永久错误切号后仍优先返回之前缓存的 429，客户端会看到错误的失败原因，且无法确认永久失效账号已被隔离。

### 6. Tests Required

- OAuth 分类单测覆盖：标准 400 `invalid_grant`、错误描述脱敏、429/5xx 携带 `invalid_grant` 仍为临时错误、未知错误码保持临时错误。
- AccountService 单测覆盖：有效 AT 不能绕过缺失 RT、永久错误不 fallback、临时错误仍可 fallback、管理端凭据快照保留永久错误类别。
- Gateway 回归覆盖：普通 `/v1/messages`、sticky、`count_tokens` 的停用切号；缺失 RT；所有账号永久失效；先 429 后永久失效；5xx 和网络失败不误停、不切号。
- Store 测试断言 `disable_for_auth_failure` 同时写入 disabled、两类原因并清空两个限流时间。
- 完整验证至少运行 `cargo fmt --check`、OAuth/账号/Gateway 定向测试、`cargo test` 和双仓 `git diff --check`。

### 7. Wrong vs Correct

#### Wrong

```rust
let token = account_svc.resolve_upstream_token(account.id).await?;
```

该写法把永久凭据错误直接返回给客户端，账号仍保持 active 并在后续请求中反复入选。

#### Correct

```rust
match account_svc.resolve_upstream_token(account.id).await {
    Ok(token) => token,
    Err(AppError::PermanentCredential(reason)) => {
        account_svc
            .disable_for_auth_failure_if_current(&account, &reason)
            .await?;
        exclude_ids.push(account.id);
        drop(slot_guard);
        continue;
    }
    Err(error) => return Err(error),
}
```

实际永久错误停用后切号；旧凭据快照已过期时只排除本请求中的旧候选，不能停用新登录凭据。临时错误沿用原失败或有效 AT fallback 语义。

## Scenario: Claude 生成和通用 HTTP 的边界

### 1. Scope / Trigger

覆盖 Messages 后端选择、客户端探针、启动接口、额度和通用 SSE。首次匿名 Hello 探测随旧 Claude 生成器退役。

### 2. Signatures

- 生成入口为 `POST /v1/messages`。Claude 账号使用 V1/V2。Gemini 模型沿 AGY 路由。
- `POST /v1/messages/count_tokens` 使用专用计数处理。公开 `GET/HEAD /api/hello` 是本地健康检查。启动协议 `GET /api/claude_cli/bootstrap` 使用现有客户端画像发送。
- 通用 HTTP 使用 `proxy_client_pool_enabled`。通用 SSE 使用 `stream_keepalive_enabled`、`stream_keepalive_interval_secs`、`stream_upstream_idle_timeout_secs`。

### 3. Contracts

- 完成入口鉴权和通用会话政策检查后，`GatewayService::preprocess_claude_messages` 按入口输入和全局设置处理 Claude Messages。标题、Suggestion、Haiku、后台状态分类、Auto Mode 两阶段与 assistant prefill 的本地决定独立于账号内核。入口返回本地响应时尚未创建调度请求、选号或准备运行时。真实工具结果、进度查询和压缩轮沿既有会话归属。
- 前置命中写入请求的策略名与动作。同输入、同设置由同一逻辑处理。本地结果为 `local_policy`，透传为 `passthrough`。实际上游证据仍从发送尝试读取。
- OAuth、模型列表、遥测和其它现有 HTTP 业务使用原授权和连接池规则。Bootstrap 的上游菜单、查询与正文编码沿原路径透传。独立的非流探针缓存和 429 正文捕获键退役。实际 429、准入等待、重试、额度和用量继续由转发及诊断记录。
- 通用 HTTP 的可配置流控制作用于响应类型 `text/event-stream`。首个上游分块到达后才可插入心跳。压缩和固定长度响应保留原表示。原生 Messages 分别沿 V1/V2 发送路径。

### 4. Validation & Error Matrix

| 调用 | 结果 |
| --- | --- |
| 已识别且配置本地处理的 V1/V2 辅助请求 | 相同本地响应，零选号、零 sender 准备、零模型发送 |
| 设置透传的真实判定 | 按所选账号内核处理。返回原生真实回复或实际准入错误 |
| 旧生成路径或非规范 Messages 路径 | 网关拒绝，零旧生成发送 |
| Bootstrap gzip 响应 | 原上游字节及编码、长度头 |
| 公开 Hello GET/HEAD | 本地 200，HEAD 正文为空 |

### 5. Scenarios and Examples

- 正常。客户端启动查询的模型菜单来自其账号上游。该账号能够用 V1 或 V2 处理后续模型请求。
- 向旧路径提交 Messages 批处理会被拒绝。使用精确 Messages 与受支持的原生后端发起生成。

### 6. Tests Required

- `claude_kernels_share_preprocessing_before_admission` 对同一套 V1/V2 请求核对零准备、无已选号、本地动作及透传。发行联测用相同入站轮次对照老标题、普通建议相似词、带工具的 Haiku 和实际权限判定。
- `bootstrap_passes_upstream_catalogue_and_wire_bytes` 核对启动菜单与 gzip 字节。
- `common_http_stream_delivers_each_delta_before_source_continues` 和 `native_v1_stream_delivers_deltas_before_next_frame` 按两次放行核对文字和工具增量，确保每请求一次实际提交。

## Scenario: Claude Code 后台状态分类模拟

### 1. Scope / Trigger

覆盖 Claude Code 后台 Agent 状态分类识别、模拟响应和脱敏诊断。

### 2. Signatures

- `intercept_cli_bg_status_classifier_mode=passthrough|mock`，默认 `passthrough`。用 `intercept_cli_bg_status_classifier_models` 配置精确模型集合。
- `is_cli_bg_status_classifier_request(path, headers, body, client_type, models)` 识别窄模式。`detect_claude_code_status_classifier_request` 提供已观测的形状摘要。
- 模拟返回 Anthropic Message。`content[0].text` 包含 `state/detail/tempo/needs/output` JSON。

### 3. Contracts

- 窄模式匹配精确 Messages、Claude Code、`x-app=cli-bg`、配置模型、非流、3072 tokens 及单条状态提示。V1 和 V2 共享此模式。本地结果记录为 mock，模型额度和 CLI 位占用均为零。
- 透传沿真实原生请求。专用于旧生成器的身份补齐键由迁移 17 清除。运行时身份依据其已支持的 Claude Code 入口构造。
- 明确的认证与基础设施错误优先为 blocked。明确的自动复查优先为 working。等待用户、已失败或已完成沿状态模板处理。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 窄模式及 mock | V1/V2 均返回 HTTP 200 模拟状态 |
| 透传或不符合窄模式 | 原生请求语义 |
| 旧身份注入设置 | 过滤旧键 |

### 5. Scenarios and Examples

- 只有配置允许的后台状态分类可以模拟。通用检测输出用于诊断，状态模拟使用窄模式。

### 6. Tests Required

- `cli_bg_status_classifier` 用例验证合法模型、四态、详情、原生旁路和默认设置。

## Scenario: v3 重授权凭据导入与迟到回包保护

长期刷新权、上游活动排空、交接回执与双栈存储统一遵循 [凭据单一所有者与交接协议 1](../../orchestrator/backend/account-runtime-v3.md#scenario-v3-凭据单一所有者与交接协议-1)。这里的短期登录租约、导入幂等与认证状态恢复不能绕过该门禁；已提交导入操作通过所有权回执的 `import_operation_id` 关联。

### 1. Scope / Trigger

- 修改 CLI 重授权导入、OAuth 回执/锁、登录维护租约，或刷新/401 的认证状态写入时适用。bench 的暂存与恢复流程见 [固定账号环境](../../orchestrator/backend/account-runtime-v3.md#scenario-v3-关联重授权提交与恢复)。

### 2. Signatures

```text
POST /admin/accounts/:id/oauth-credentials/import
GET  /admin/accounts/:id/oauth-credentials/import/:operation_id
OAuthCredentialImport {
  operation_id: String, owner: String, generation: String, email: String,
  account_uuid: Option<String>, organization_uuid: Option<String>,
  access_token: String, refresh_token: String, expires_at: i64
}
oauth_credential_imports(
  operation_id TEXT PRIMARY KEY,
  account_id BIGINT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  request_hash TEXT NOT NULL, created_at TEXT NOT NULL)
AccountService::import_oauth_credentials(id: i64, input: &OAuthCredentialImport)
  -> Result<OAuthCredentialSnapshot, AppError>
AccountService::oauth_import_status(id: i64, operation_id: &str)
  -> Result<Option<OAuthCredentialSnapshot>, AppError>
AccountService::disable_oauth_for_failed_token(id: i64, failed_access_token: &str, reason: &str)
  -> Result<bool, AppError>
RuntimeGate::begin_oauth_import(owner: &str, generation: &str)
  -> Result<OAuthImportPermit, AppError>
```

### 3. Contracts

- 两路导入/对账要求管理 Bearer 和 `x-v3-service-token`；`V3_RUNTIME_URL` 非空，`V3_INTERNAL_TOKEN` 至少 32 字节且恒时比较。浏览器不持内部秘密，不公开凭据快照。
- DTO 拒绝未知字段。操作 ID 为 32 位十六进制；bench 生成小写 UUID hex。邮箱非空且最多 320 字节；AT/RT 非空、各不超过 16384 字节且只含非空白可见 ASCII。新提交有效期为 UTC 毫秒，至少剩余 60 秒。
- 原账号须为 OAuth；邮箱、已有非空 UUID/组织按 trim/ASCII 忽略大小写匹配。原 UUID/组织已存在时，新值不可缺失。接口不修改设备、画像、代理或身份字段。
- 复用 `oauth:refresh:account:{id}` 的 Memory/Redis 锁：TTL 30 秒、500ms 间隔最多 20 次等待。锁内重读回执/账号，首次导入要求未过期、claimed、exclusive 的同代 `login:` 租约，active/importing 均为 0。
- 凭据、回执与认证恢复同事务写入；按原 AT/RT、状态、停用原因、邮箱及 UUID/组织做条件更新。冲突回滚回执。SQLite/PostgreSQL 共同幂等建表，回执只存请求 SHA256 与元数据，不额外保存令牌。
- 同操作、同账号、同载荷返回当前权威快照，不重写首次 RT；载荷/账号冲突拒绝。提交响应包含 `imported:true`、账号/操作 ID、AT/RT/毫秒有效期。对账无回执返回 `imported:false` 与账号/操作 ID；导入仍在途时返回不可确认错误，不能伪报未提交。
- 导入清旧 auth_error。仅 disabled 且 auth_error 等于 disable_reason、原因属于已有 OAuth 401、缺 RT 或已分类的非 429 客户端 `invalid_grant` 时恢复 active。支持已有 `permanent credential failure: ` 前缀；人工/其他停用、限流及未知配置保持，不调用会清限流的通用 enable。
- import permit 固定在途占用，release 在 importing 非 0 时拒绝。`fence` 仅同代排他 `login:` 租约使用，将 phase 写为 reconcile、expires_at=0，撤销后续导入；已在途事务仍须对账收口。
- 所有 OAuth 刷新成功/失败/缺 RT 写入按调用时 AT/RT 条件更新；失配丢弃旧结果并重读。gateway/count_tokens/prime 的 401 按实际失败 AT 重读，再以当前 AT/RT 和 active OAuth 条件停用，不能用刷新前的账号副本停用刷新后的结果。prime 的失败 AT 仅内存传递，不进日志/回执；转发与重试协议保持。

### 4. Validation & Error Matrix

| 条件 | 结果 |
|---|---|
| 缺管理或内部服务证明、非 v3 | 401 |
| DTO/令牌/操作 ID/身份/有效期不合法 | 拒绝；service 的 BadRequest 为 400，JSON 结构错误由 Axum 拒绝 |
| 登录租约不存在 | 400，不导入 |
| 非 claimed 同代登录租约、未排空、锁等待超时、条件写入失配 | 503，不释放维护门禁 |
| 同 ID 不同载荷、对账账号冲突 | 400，原凭据/回执保持 |
| 回执已提交且租约已失效 | 只读返回当前快照，不再次导入 |
| 导入未知或仍在途 | 503，不能返回 imported:false |
| 迟到刷新/401，或已人工停用 | 条件写入不命中，保持新凭据/状态 |

### 5. Scenarios and Examples

- 正常：原登录租约导入一次，再查询同操作回执；只更新原账号，设备与限流不变。
- 基础：人工停用账号仍可修复凭据，但保持 disabled；认证恢复与养号开关、额度门禁分开。
- 错误用法：响应丢失后生成新操作或再次覆盖第一次 RT。正确处理：保留原操作/载荷，查询回执后使用当前权威快照。
- 错误用法：锁 TTL 足以防旧回包，或按旧账号 ID 无条件停用。正确处理：OAuth 锁加 AT/RT 条件写入；401 使用实际失败令牌。
- 错误用法：取消时先 release 再查询。正确处理：先 fence，等待在途提交确定，清理暂存后才 release。

### 6. Tests Required

- `login_import_*`：只恢复认证停用、保留限流/身份；UUID/组织缺失冲突；条件更新回滚回执；同操作返回进一步轮换后的 RT。
- gateway/prime 的迟到 OAuth 401 回归：新凭据保持 active；人工停用不被旧请求覆盖；普通刷新后再次 401 仍按既有规则停用。
- `login_import_fences_late_calls_and_prevents_early_release`：在途 pin、fence 后拒新导入、释放前 API 关闭、确认后放行。
- `cargo fmt --check && cargo test --locked`；SQLite 实测及 PostgreSQL SQL 兼容检查。隔离临时 DSN 未配置时明确记录已有 PostgreSQL 测试 skipped/ignored。

## 设置热刷新模式

新增全局 setting 通常要经过这些位置：

```text
src/store/settings_store.rs     默认值常量
src/store/db.rs                 首次插入默认值 / 旧值迁移
src/handler/router.rs           GET/PUT 校验与 reload 调用
src/service/gateway.rs          RwLock 缓存、reload_* 方法、热路径读取
apps/web/src/api.ts                  前端类型或字段
apps/web/src/components/Settings.vue 控件和文案
```

不要只在 `settings_store.rs` 加常量。漏掉 reload 会导致 UI 写入后服务仍用旧值；漏掉 migration 会导致老实例没有默认值。

画像选择配置通过 `reload_profile_selection_config` 将 mode/default 一次性读入同一把 `RwLock`。请求通过原始 UA 准入后、读取 body 前冻结选择；客户端模式的重试和异步回调复用该画像，不能随 reload 串版。完整配置、账号副本及遥测/缓存契约见 [按客户端 UA 选择请求画像](../protocol/claude-code-profile-upgrade.md#scenario-按客户端-ua-选择请求画像)。

## 后台任务边界

- `UsagePollerService` 负责 OAuth usage 主动刷新，不应写网关热路径状态；`PollMode::ConfiguredAccounts` 仅覆盖 `claude_code`（`auto_poll_usage` 不对反重力开放），`PollMode::ResetWindows` 额外扫描 `list_platform_accounts()` 中存在 `agy_has_reset_pending` 的活跃反重力账号并经 `AgyQuotaRefreshCoordinator` 异步触发低频刷新。
- `PrimePollerService` 负责峰值预热调度，发出的请求也可能命中网关治理规则；新增拦截规则时必须说明是否影响预热。
- Telemetry 自动代发必须遵守隐私边界，不发送 prompt、tool input、响应正文、token 或 cookie。

## Scenario: 按账号后端执行峰值模型预热

### 1. Scope / Trigger

修改 `PrimePollerService` 的调度、原生发送、故障处理或预热记录时适用。峰值模型调用与原生进程准备分别核验。

### 2. Signatures

- `peak_prime_enabled/hours/model` 沿原字符串设置；`check_once` 使用服务器本地时钟，`check_at(DateTime<Local>, &mut Option<(NaiveDate,u32)>)` 承担同一调度判断。
- `send_prime_upstream(&Account, &str, &Value) -> Result<reqwest::Response, String>` 用于 V1，`prime_v2` 用于 V2。
- native 复用 `runtime_transport::prepare`、`native_ready_for_version` 和 `submit_native(NativeSubmission, Duration)`。
- `GET /admin/prime-logs` 返回原 `PrimeLogEntry` 数组，沿 `prime_logs` 最近200条倒序与原字段合同。

### 3. Contracts

- 服务器本地 `HH:10` 触发，30秒扫描，进程内同日同小时只领取一次。沿原启用开关、小时、模型、活跃账号范围、冷却跳过及500ms账号间隔。
- 每次预热绑定本次目标账号，使用 hi、max_tokens=512、stream=true。`native293` 账号直接向 native 发送普通API形状输入，由CLI完成装配；V1 预热提交使用 2.1.293。V2 使用所选账号的交互 sender。旧生成器从模型预热入口退役。
- native私有信封的目标必须为无查询参数的 `/v1/messages`；旧固定地址末尾的 `?beta=true` 由原生SDK处理。不得将旧完整URL直接复用到拒绝query的私有原生入口。
- 保持维护、凭据活动和账号占用许可至响应耗尽。native准备与首响应由外层30秒期限约束，sender取得剩余总预算（首响应加读流最多90秒），收到响应后仍按原60秒读流期限处理。
- OAuth首次401恢复凭据后原账号重试一次，最终401、429、403沿原后台状态联动及失败AT条件写入。后台预热沿原重试、槽位和RPM口径，真实提交不经过 `handle_request` 的重新选号或客户端预热拦截。
- 结果沿原HTTP状态口径：HTTP成功后耗尽响应；读流错误或超时继续记录原成功语义并写警告，HTTP状态与流终态分别核验。进程准备保持零模型调用，状态归环境页；模型调用结果进入设置页预热记录。
- 日志错误片段保持原200字符预算；UI完整呈现已有error_message，真实0耗时保留。发送错误使用受控原因，原生能力缺失保持原生失败归属。

### 4. Validation & Error Matrix

| 场景 | 结果 |
| --- | --- |
| 关闭、未选小时、非:10、同日同小时重复tick | 本轮零新增模型调用 |
| 活跃但处于冷却 | 记录skipped及0ms |
| native能力缺失 | 记录本账号失败，模型发送为零 |
| OAuth401、最终401/403、429 | 原账号恢复一次或原后台状态联动 |
| 首响应超时 | 按30秒预算终止等待，记录本次失败 |
| HTTP200后断流 | 按原成功口径记录，流故障保持可观测 |

### 5. Scenarios and Examples

- 正常：V1 通过 2.1.293 运行时发出配置模型的 hi 请求，日志保留该账号与触发小时。
- 边界：先准备进程，模型计数保持0；到点后才出现真实模型调用。冷却账号只增加跳过记录。
- 错误用法：向native信封传旧 `?beta=true` 地址，或只改内存画像便断言测试使用280。正确处理：使用无查询参数的固定私有目标，通过专用画像写入接口准备账号，并从实际TLS请求核对版本。

### 6. Tests Required

- `service::prime_poller::tests`：开关、时点、小时、日期去重、活跃与冷却范围、原401恢复与迟到凭据保护、429/403联动，native能力不足时旧路径发送为0。
- `services/runtime/scripts/testing/cc2api-native.ts` 的 `CCRB_TEST_PRIME_ONLY=1`：280/293各验证零模型准备、200实际SSE、429/403/401及冷却跳过；额外验证30秒首响应超时与HTTP200后断流，共10次模型请求和12条正式日志。独立核对TLS实收CCH、来源版本、身份、模型、512及stream。
- `verify_prime_history_ui.py`、Web构建、`cargo fmt --check` 与 `cargo test --locked`；界面呈现见[系统设置记录合同](../../web/frontend/ui-guidelines.md#系统设置表单与草稿)。

## Common Mistakes

| 反模式 | 风险 | 正确做法 |
|--------|------|----------|
| 在 handler 里直接拼 SQL 或写调度逻辑 | 路由层膨胀，测试困难 | 放进 service/store |
| 新 setting 只改默认常量 | 老 DB、UI、热缓存不同步 | 按 settings 热刷新模式全链路更新 |
| 网关读 body 后继续转发原 request | 上游收到空 body 或旧 body | 明确重建 request body |
| 粘性会话遇到限流直接换号 | Claude Code prompt cache 被破坏 | 粘性请求等待或本地返回 |
| CCH 之前/之后插入 body 改写顺序不清 | 请求签名不匹配真实客户端 | 所有 body 改写先完成，再统一算 CCH |

## Scenario: v3 CLI 本地身份来源导入

### 1. Scope / Trigger

- 修改 `POST /admin/accounts` 的 `cli_identity`、来源白名单或首次 CLI 账号同步时适用。固定 HOME 读取及两端同步见 [v3 身份契约](../../orchestrator/backend/account-runtime-v3.md#scenario-v3-原生-tls-账号身份与同步)。

### 2. Signatures

```text
CliIdentityImport {device_id, environment_id, source, canonical_env, canonical_prompt}
CliIdentityImport::has_confirmed_source() -> bool
AccountService::create_cli_account(&mut Account) -> Result<(), AppError>
```

### 3. Contracts

- 仅在既有管理 Bearer 与有效 `x-v3-service-token` 校验后导入；普通管理密码不能代替内部服务证明。
- 原 `cli:/v1/messages:metadata.user_id.device_id` 来源继续支持。新增 `cli:2.1.293:config.userID` 仅接受 canonical_env.version / version_base 同为 `2.1.293`，依据独立官方 CLI 禁网请求实证，不开放任意版本或配置字段。
- 服务层继续校验设备 ID、Linux 运行环境和 prompt 环境并直接保存已确认身份，不随机生成替代设备；已有账号通过绑定流程检查，不能借首次导入覆盖旧设备。

### 4. Validation & Error Matrix

| 条件 | 结果 |
|---|---|
| 合法内部证明、环境与已验证来源 | 按原设备创建账号 |
| 缺内部证明／未知 source／配置来源版本不匹配 | 401，不创建账号 |
| 设备或运行环境不完整 | 400，不创建账号 |

### 5. Scenarios and Examples

- 正常：bench 读取 2.1.293 固定 HOME 的有效 userID，并以准确来源创建账号；保持同一设备。
- 基础：旧正式请求观察仍走原来源，未验证版本不得假称已验证本地映射。
- 错误用法：只放开 source 字符串而不绑定版本。正确处理：白名单来源与 version / version_base 同时匹配，并保留内部鉴权及服务层校验。

### 6. Tests Required

- `cli_identity_sources_require_verified_version`：精确版本通过，版本／version_base 不匹配、未来版本和 machineID 来源拒绝；旧观察兼容。
- `cli_identity_import_requires_internal_service_proof`：只有管理 Bearer 的 HTTP 请求返回 401。
- v3 隔离同步／重授权堆栈：正式同步请求创建后核对实际 SQLite 的 device_id 与持久 userID 相等，再验证重授权凭据和原账号保持；不访问真实 OAuth／模型。

## Scenario: v3 API 稳定会话、智能准入与平滑发送

### 1. Scope / Trigger

- 修改 `v3_scheduling`、`SchedulingStore`、Gateway 最终发送准入、反重力双模型组智能调度与低频额度刷新协调器或管理端调度可视化时适用。`main` 在 `V3_RUNTIME_URL` 或 `V3_DEPLOYMENT_ID` 非空时装配；部分配置缺失仍由传输层失败关闭。
- 平滑发送预算统一接管 API Gateway 的精确 `/v1/messages`（含 CC 与反重力入口）以及反重力的 `generateContent`、`streamGenerateContent`、WebSearch 与重试路径到账号 sender（首轮经 `SchedulingRequest::admit(&account)`，执行期同账号重试经 `SchedulingRequest::admit_retry(&account, deadline)` 并统一由 `permit.submitted()` 记点）。原生 CLI、项目、养号、Hello、count_tokens 和后台独立请求不共享发送预算；非 v3 Claude 保留原调度行为。

### 2. Signatures

```rust
V3Scheduler::begin(self: &Arc<Self>, token_id: i64, session_id: Option<&str>) -> SchedulingRequest
V3Scheduler::begin_with_parameters(self: &Arc<Self>, token_id: i64, session_id: Option<&str>, parameters: &DiagnosticParameters) -> SchedulingRequest
V3Scheduler::begin_with_key(self: &Arc<Self>, key: Option<&str>, parameters: &DiagnosticParameters) -> SchedulingRequest
V3Scheduler::begin_with_quota_group(self: &Arc<Self>, key: Option<&str>, parameters: &DiagnosticParameters, quota_group: Option<AgyQuotaGroup>) -> SchedulingRequest
V3Scheduler::factors_for_group(&self, candidate: &SchedulingCandidate, config: &SchedulingConfig, now_ms: i64, group: AgyQuotaGroup) -> SmartFactors
V3Scheduler::submissions_in_minute(&self, account_id: i64, minute: i64) -> i64
AccountService::select_v3_account(&self, request: &SchedulingRequest, exclude_ids: &[i64], allowed_ids: &[i64], context: &AccountSelectionContext, slot_units: u32) -> Result<SelectedAccount, AppError> // 异步
SchedulingRequest::admit(&self, account: &Account) -> Result<SendPermit, AppError> // 异步
SchedulingRequest::admit_retry(&self, account: &Account, deadline: Instant) -> Result<SendPermit, AppError> // 异步
SendPermit::submitted(self)
SchedulingStore::claim_current(&self, account_id: i64, key: Option<&str>, expected: Option<&SessionBinding>, last_released_at: Option<Instant>) -> Result<SendClaim, AppError> // 异步
```

- `SchedulingStore::claim_binding` 仅保留 `#[cfg(test)]` 供测试预置绑定；反重力生产路径统一走 `SchedulingRequest::admit(&account)`。
- 反重力模型组与刷新协调器签名：`AgyQuotaGroup::{Gemini, ClaudeGpt}`（`for_model` / `as_str` / `label`）、`AgyGroupWindowReading`、`AgyGroupWindows`、`Account::{agy_group_windows, usage_quota_for_group, agy_has_reset_pending, agy_group_exhausted_until, agy_group_usage_limit_reached}`、`SchedulingGroupSummary { label, factors, capacity, quota_exhausted, usage_limit_reached }`、`SchedulingGroupSummaries { gemini, claude_gpt }`、`SchedulingAccountSummary.groups: Option<SchedulingGroupSummaries>`、`AgyRefreshReason::{ResetExpired, ResourceExhausted}`、`AgyQuotaRefreshCoordinator`、`AccountService::trigger_agy_quota_refresh`。
- `SchedulingStore::claim(account_id, interval_ms, now_ms, key, expected)` 是受控时钟验证入口；生产使用 `claim_current`，不能从选号快照传入旧 RPM／旧时间。
- 持久表：`gateway_session_bindings(session_key PK, account_id FK, revision, created_at_ms, last_seen_at_ms, expires_at_ms)`；`gateway_account_send_state(account_id PK/FK, last_admitted_at_ms)`。时间为非空 BIGINT UTC 毫秒，账号删除同事务清理两表并调用 `agy_quota_refresh.forget(id)` 与 `selection_scheduler.forget_account(id)`。
- 管理接口：`GET /admin/accounts`、`GET /admin/accounts/:id` 与 `GET /admin/accounts/:id/scheduling`（返回 `{summary,snapshot}`，AGY 附加 `agy_group_request_usage`）对 CC 与 AGY 统一返回真实 `bound_sessions`、`active_sessions`、`next_send_at_ms` 及 AGY 的 `summary.groups.{gemini,claude_gpt}`；`GET /admin/accounts/:id/scheduling/sessions?page=1&page_size=20&state=all&prefix=` 对两平台同样返回 `{items,total,page,page_size,observed_at_ms}`。复用管理员认证。
- `AccountService::get_account_capacity_info(&Account) -> AccountCapacityInfo`（异步）只读取并发、队列与退避；`apply_scheduling_config(SchedulingConfig)` 替换统一选择器配置，`reload_scheduling_config()` 在启动时加载。独立部署只复用选择器的内存评分，v3 装配后与完整准入共享同一实例。

### 3. Contracts

- 网关在入站正文改写前解析会话。Claude V3 依次读取 `metadata.user_id` 的既有 session ID、`X-Claude-Code-Session-Id`、`X-Session-Id`，保留既有显式键域。反重力 Gemini 读取 `X-Session-Id`，使用独立显式键域。头只接受单值、非空白、无控制字符且最多 256 字节；通用头由网关消费。
- 无显式会话时，使用按平台和版本分域的 SHA256，输入包含 Token ID、入站模型、工具、系统指令和首个有效用户内容。对象键按序编码，数组维持输入顺序，Claude 已知协议块的 `cache_control` 不参与计算。后续轮次、客户端 UA、流式开关和上游身份不参与计算。没有可用的模型或首轮输入时沿无绑定路径。绑定表保存摘要，原协议 `session_hash`、上游池会话及策略封禁键各沿自身合同。
- 硬资格保留 Token 范围、账号状态、真实 5h／7d 控制线、Fable 门禁及既有故障排除。有效老绑定遇到本地并发繁忙、队满、发送等待或超时不迁移；新 v3 路径不再读写旧缓存绑定。
- 新会话先剔除完全无有界容量的账号，再保留人工优先级，组内优先即时容量。没有即时候选时仅进入可容纳且预计等待不超预算的队列；最终真实许可裁决竞争，排队不扣发送名额。
- 普通请求 2 单位、Haiku 1 单位及 `2 × concurrency` 个等待请求的 FIFO 保持。请求租约随并发许可和响应流存活，取消／结束 Drop 回收；不把长流与准入超时混为一类。
- 配置和绝对准入期限在请求开始时冻结。默认 120 秒，可配置 1–120；并发、退避、凭据、池／Hello、环境准备、发送及既有重试共用期限，不重置。实际提交后使用原 TTFB／流生命周期。
- 环境与身份验证完成后才进发送 FIFO；绑定 CAS 与当前发送许可同事务。CAS 冲突回滚预算、释放当前资源并跟随最新绑定；响应结束不把旧账号写回。
- 反重力普通生成先按 Token、模型档位和附件资格筛选，并按 `AgyQuotaGroup::for_model(model)`（`gemini-*` → `Gemini`，`claude-*`/`gpt-*` → `ClaudeGpt`，其余 → `None`）冻结本轮额度组。原生共享额度观测（需合法 `observed_at_ms` 满足 `0 < observed_at_ms <= now_ms`，桶 ID `gemini-5h`/`gemini-weekly`/`3p-5h`/`3p-weekly` 优先于组名 `Gemini Models`/`Claude and GPT models`）显示该组任一有效未来窗口耗尽（`remaining_fraction == 0.0` 或 `remaining_amount == Some(0)`）或达到 5h/weekly 用量控制线（`agy_group_usage_limit_reached`）时，普通生成跳过该账号（包含原黏性绑定；工具回执续轮 `receipt_account.is_some()` 豁免）；可接单候选全被额度耗尽或用量上限阻断时返回本地 429，过期或未知额度沿原资格判断。
- 反重力已解除 `SchedulingConfig::for_account` 对额度与重置权重的屏蔽：选号与 `factors_for_group` 共用全局 `weights[1]`、`reset_weight` 与 `reset_window_weights`，经 `Account::usage_quota_for_group` 与 `reset_factor_for_group` 按模型组独立投影（无有效模型组时回退 `remaining=0.5`、`Unknown` 与 `reset=0.0`，忽略 CC 顶层窗口）。
- 可接单档位内优先使用仍具备资格的原绑定。原账号临时繁忙时等待其并发与平滑发送许可，暂停接单时返回 503 并保留绑定。新候选由 `rank_agy_candidates` 读取真实 `store.next_send(account.id, send_interval_ms(account.rpm_limit))` 传入 `SchedulingCandidate.next_send_ms`；准备凭据及传输后在请求截止时间内统一调用 `timeout_at(admission_deadline, scheduling.admit(&current))` 完成绑定 CAS 与发送 FIFO，并在真实提交边界调用 `permit.submitted()`（覆盖首次生成、WebSearch 与重试路径）。CAS 冲突释放候选资源，在同一请求截止前重新选号；`update_agy_fields_locked` 变更 `rpm_limit` 时调用 `selection_scheduler.account_updated(id)` 唤醒等待者；已核验的工具接续或重读沿原工具轮账号和许可处理。
- 反重力低频事件/到期驱动刷新：禁止对反重力开启高频定时拉容器轮询（`auto_poll_usage` 仅用于 CC）。当 `UsagePollerService`（`PollMode::ResetWindows`）扫描到活跃 AGY 账号存在 `agy_has_reset_pending(now)`，或 `gemini.rs` 收到上游 429 `RESOURCE_EXHAUSTED` 时，调用 `AccountService::trigger_agy_quota_refresh(account_id, reason)` 异步刷新；由 `AgyQuotaRefreshCoordinator` 保护：全局并发上限 2（`Semaphore::new(2)`）、单账号 `in_flight` 防重入、独立冷却（`ResetExpired` 300 秒 / `ResourceExhausted` 180 秒，且仅在取得全局名额后记录启动时间，满载被拒不污染冷却）、`AgyQuotaRefreshLease` RAII 释放名额与状态；后台任务执行前复核 `system_update::admission()`、账号 `Active`、`work_enabled`、`credential_state.phase == "ready"` 及（到期触发时）`agy_has_reset_pending`。
- 取得发送行写锁后读取账号表当前 RPM 并采样时间。间隔 `ceil(60000/RPM)` 毫秒，非正值不限；绑定 CAS 后、提交事务前记录认领时间。等待不持数据库锁，不积攒空闲名额或分钟补发。
- `SendPermit` 持有公平队首至真实提交记点，释放时保存单调时钟；下一裁决同时检查持久时间和真实已过间隔。不能把数据库／提交准备耗时抵扣后一个请求的间隔。已认领但取消／发送失败保守消耗名额，不生成假提交点；空闲队列至少保留最大间隔 60 秒后才可回收。
- `AccountService::update_account`／`update_account_options` 成功保存后通知对应发送队首；等待者重新读取 RPM，支持调低和调高，但原截止时间、协议身份快照不变。仅重新传入旧 `Account` 不能覆盖当前 RPM。
- SQLx Any 读取这些整数时使用 `CAST(... AS TEXT)` 再严格解析 i64，表中仍保存 BIGINT；SQLite 的运行时 INTEGER 可能经 Any 按 i32 映射，不能仅用 Rust `get::<i64>` 假定完整毫秒。分页排序使用底层数值列，不能按文本投影排序。
- 绑定闲置 TTL 为 60 分钟。独立维护循环每分钟按当前 revision 批量续租活动绑定，不推进最近活动；读取不续租。过期清理批次上限 200、每轮最多 50 批；旧版本不能续租或覆盖新版本，重建 revision 不复用。
- 智能因素为可用负载、有效剩余额度、真实健康、首输出延迟，均高分优先。`Account::usage_quota(now: i64) -> UsageQuota` 为评分和后台重置扫描共用投影；`remaining` 取有效普通 5h／7d 剩余额度的最小值，缺少有效观测时为 0.5。合法未来 reset 或明确 `utilization=0` 且 reset 缺失／null 的窗口参与评分；非法资料保持未知，过期窗口等待新观测，不直接推算满额。
- `factors.quota_state` 为 `unknown/reset_pending/observed`：存在合法已到期窗口即为 `reset_pending`，其余有效窗口仍可参与评分；没有到期窗口且存在有效观测为 `observed`，否则为 `unknown`。管理页区分待自动刷新与尚无有效观测，前端以可选字段兼容旧响应。未知健康与首输出延迟均从 1.0 满分起步，让冷启动账号获得真实反馈机会；未知额度仍为 0.5。初始失败率为 0，首次成功健康为 1.0，首次普通失败健康为 0.8，首次容量拒绝健康为 0.6；后续沿既有 EWMA 与时间衰减更新。真实终态反馈复用现有观察器，HTTP 200 SSE 错误不算成功，用户输入错误、取消、本地拒绝和采样缺失不污染健康，不主动探测模型。
- 首输出从准入后真正提交的 `AttemptTrace::commit` 开始计时，取已有有界解码观察器第一次看到的非空文字／思考 delta、工具参数 delta、有效文本／思考块或带有效 id/name 的 tool_use／server_tool_use；忽略头部、心跳、元数据、空白和签名。非流式 message JSON 在完整解析后记点。仅成功且完整并观察到有效输出时更新延迟；失败、取消、不完整、无输出或无诊断不能用响应头补值。
- 请求开始时冻结 `model/thinking_type/thinking_budget/effort/stream` 白名单事实，缺失保持未知；每账号最多 64 组成功延迟 EWMA，淘汰最近采样最旧组恢复未知满分基线。实际选号只读取同组，管理页 `factors.latency` 为全部成功首输出的账号汇总，文案必须说明区别。账号级普通健康继续按账号共享；反重力上游 429 `RESOURCE_EXHAUSTED` 容量拒绝按 `AgyQuotaGroup` 独立计入该模型组健康分（并与账号级健康分相乘），避免跨组污染，仅由同组后续成功或十五分钟半衰期恢复；5 分近优轮换不变。
- `AttemptDiagnostic.first_output_ms: Option<u64>` 为新增可选 JSON 摘要；历史缺失为 None，不迁移、不回填。原 `ttft_ms` 保留响应头耗时语义，不改变历史与上游遥测载荷。
- 默认四项权重 `1/0.8/1/0.5`；健康普通 EWMA 0.2、容量拒绝 0.4、失败半衰期 15 分钟、延迟尺度 10 秒。智能近优差值 0.05 内按稳定账号 ID 轮转；所有选号统一智能评分，响应 `config.mode` 固定为 `smart`。旧排序、阶梯评分、旧权重缓存及 `scheduling_score/scheduling_detail` 已退役，容量统计独立保留。
- 重置偏好仅采用合法未来普通窗口，单窗口 `h/(h+remaining_seconds)`，`h=周期秒数/7`；按 5h／7d 窗口权重平均，缺失周期贡献 0。重置主权重或窗口权重全零时关闭，基础分按原四因素加有效重置权重归一化。
- 排队主权重仅在候选都需要等待时参与选择，即时候选只用基础分。启用时运行负载使用 `1/(1+active_units/max_units)`，排队与发送等待独立计分；关闭时复用原负载公式。并发等待按 `max(active_units+queued_units+request_units-max_units,0)/max_units*service_ms` 估算，和容量快照中的发送等待取最大值，等待偏好为 `1/(1+wait_ms/10000)`。
- `service_ms` 来自同组完整成功终态的总耗时 EWMA，与首输出独立；总耗时小于首输出或样本不完整时不更新。无同组服务耗时且确有并发等待时，按运行／排队压力与已知发送等待回退，估计毫秒为 null。服务耗时复用每账号最多 64 组的现有表；查分读取内存，缺样本不等待。
- 新摘要包含 `reset/queue/wait_score/estimated_wait_ms/wait_basis`；`score` 为基础分，`wait_score` 为等待排序分，`wait_basis` 为 `pacing/sampled/pressure`。管理端等待估算为账号汇总，实际选号限定请求参数分组；未知时长与压力回退明确展示。

| 字符串 setting | 默认 | 校验 |
| --- | --- | --- |
| `v3_admission_wait_seconds` | `120` | 整数 1–120 |
| `v3_smart_weight_load` | `1` | 有限数 0–10，至多一位小数 |
| `v3_smart_weight_quota` | `0.8` | 同上 |
| `v3_smart_weight_health` | `1` | 同上 |
| `v3_smart_weight_latency` | `0.5` | 同上 |
| `v3_smart_weight_reset` | `0` | 同上；重置偏好主权重 |
| `v3_smart_weight_queue` | `0` | 同上；仅等待选择生效 |
| `v3_smart_reset_weight_5h` | `1` | 同上；5h 重置窗口贡献 |
| `v3_smart_reset_weight_7d` | `1` | 同上；周重置窗口贡献 |

- 默认值由 `V3_SCHEDULING_DEFAULTS` 共用；更新在设置锁内合并、整体校验、事务保存，再原子替换已校验快照，不能二次读库使并发更新回退。有效主权重总和必须大于 0；仅排队权重启用时即时候选等偏好轮转。
- `SettingsStore::ensure_scheduling_defaults()` 在启动时事务补齐缺失键，保留管理员新配置，并清理 `OBSOLETE_SCHEDULING_KEYS` 中的旧模式与三个旧权重。管理 GET 隐藏、PUT 忽略废弃键；冻结迁移基线保持原定义。
- 账号列表新增可选 `v3_scheduling`／`v3_scheduling_error`，详情 `summary` 包含 config、factors、capacity、绑定／活跃会话、无当前绑定请求、各阶段、下一许可及（反重力可选）`groups.{gemini,claude_gpt}`。`capacity.reason` 为 `ready/concurrency/pacing/queue_full/wait_budget/pending_submissions/account_unavailable/quota_exhausted/usage_limit_reached`；无准入容量或前方有准备请求时不得显示 ready。反重力账号的顶层 `factors` 取已有有效观测组中较低分一组（均未知时回退中性摘要），顶层 `capacity` 沿两模型组更严格准入原因（`quota_exhausted` 优先于 `usage_limit_reached`）兼容旧读取方。
- `snapshot` 含 observed/history_available_from、截断／丢失标记、独立 60 秒提交统计、当前请求与真实提交事件。事件最多 5 分钟、每账号 500、全局 10000；重启有历史缺口，不补造过去或未来点。实心点是 Gateway 发起 sender 提交，空心点是预计最早许可，不能宣称供应商已接收或未来已预订。
- 会话分页 page≥1、page_size 默认 20／最大 100，state 为 all／active／idle，prefix 为最多 64 位十六进制。只返回匿名摘要及时间、阶段，不返回正文／原 SID／revision／凭据。绑定会话、不同活跃会话、请求及上游 Session 池槽位分别统计；同一会话可同时有多个阶段请求。
- 管理读取无调度副作用，不续租、消费许可或唤醒环境。详情沿用 5 秒刷新，仅打开且页面可见时读取；关闭／隐藏取消，防重叠和旧响应覆盖。失败保留原快照并标记陈旧，倒计时在浏览器递减且标为预计。会话总数缩小致页码越界时，同轮最多回读一次第一页，成功后一起更新页码与数据；归零保持第一页。
- 不改官方缓存参数、正文前缀、上游池、TLS／身份冻结或原始压缩／流字节；既有实际重试均过发送闸门，不新增重试次数／迁移条件。两个新增主权重归零可回到基础智能排序；完整回退使用旧构建并保留增量表。此合同不等于官方账号安全阈值或缓存命中保证，也不包含多实例全局并发调度。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 有效老绑定但并发繁忙／队满／等待到期 | 原账号等待或本地 429，保留绑定，`Retry-After: 1` |
| 新会话没有有界容量 | 本地 429，不提前绑定或消费发送名额 |
| 同 key 并发认领不同账号 | CAS 唯一赢家，失败事务预算回滚 |
| 反重力首次绑定竞争／原绑定暂停接单 | 冲突候选释放资源并在同截止内重选／返回 503 并保留绑定；取消等待者不占用发送许可 |
| 反重力目标模型组耗尽或达 5h/weekly 用量上限 | 普通生成跳过该账号（全不可用返回本地 429）；工具回执续轮豁免；另一未受限模型组不受影响 |
| 反重力到期或 429 `RESOURCE_EXHAUSTED` 触发后台刷新 | 全局并发 ≤ 2、同账号去重并守冷却（300s/180s）；满载不写入冷却；停用/非 ready/更新阻塞或已刷新时跳过容器拉起 |
| 写锁／环境同批就绪／分钟切换／重启 | 不积攒许可；持久与单调时钟共同控制提交间隔 |
| 等待中调整 RPM | 当前值参与下一裁决，唤醒等待但不重置期限 |
| 调度状态不可读写／数值非法 | 固定 503，停止新增提交，不泄露底层错误 |
| 本地 mock／缓存命中或提交前取消 | 不造实际提交事件／attempt，不污染上游健康 |
| HTTP 200 内 SSE 错误 | 原字节透传，现有完整终态进入失败反馈 |
| 只有头部／心跳、无有效输出或仅有其它分组样本 | 首输出保持未知，延迟分沿用 1.0 基线；不得伪造首输出样本 |
| 普通旧窗口已到期／没有有效观测／零用量且 reset 为 null | `reset_pending`／`unknown`／`observed`；零用量剩余额度为 1 |
| 即时容量／全部需等待／无同组耗时 | 基础分／等待排序分／压力回退并标记时长未知 |
| 到期或缺失重置时间／历史旧模式 | 重置奖励 0／统一智能评分，废弃设置隐藏 |
| 管理未认证／参数越界 | 401／400，读取不改变绑定或发送状态 |
| 页面隐藏／关闭、读取失败、会话骤减 | 停止刷新／保留陈旧快照／有界回读第一页 |

### 5. Scenarios and Examples

- 正常：A 已绑定且繁忙、B 空闲时，老会话留 A，新会话可进 B；50 RPM 的发送间隔至少 1200ms。
- 基础：无显式 SID 且无有效首轮输入时按无绑定请求准入；网关重启恢复有效绑定与许可时间，时间轴从新进程采集起点开始。
- 正常：同一 Token 的两个 API 请求保留相同模型、工具、系统指令和首轮用户内容，第二次追加历史并切换流式，仍查到同一绑定。单轮客户端可用 `X-Session-Id: chat-42` 关联后续不同输入。直接以全文或 UA 派生会使追加历史或更换客户端时的关联丢失，应使用冻结的入站会话键。
- 正常：同等条件下 1 小时后重置的窗口获得高于 3 小时窗口的偏好；等待模式中，较快账号即使排队单位更多，也可因较短的成功总耗时估计获选。错误用法是用首输出替代并发槽释放耗时；正确处理是分别保存成功总耗时与首输出。
- 边界：旧 5h 到期且 7d 已用 4% 时，状态为 `reset_pending`，额度分沿用有效 7d 的 0.96。刷新取得 5h 零用量且无 reset 后，状态为 `observed`，额度分仍为 0.96；错误做法是把明确零用量也当未知，正确处理是接受该官方观测。
- 边界：头部 100ms、首个有效思考 3000ms 时，调度使用 3000ms；错误做法是沿用 `ttft_ms=100`，正确处理是读取成功终态的 `first_output_ms` 并写入请求冻结分组。
- 边界：同优先级、容量和额度相同的冷启动账号与成功首输出 1 秒的账号均可进入近优轮换。错误做法是为未知健康预置 50% 失败率；正确处理是从零失败率开始，用真实反馈更新。
- 错误用法：在数据库等待前采样时间、用选号快照 RPM，或取得许可后立即丢弃再准备提交，会在写锁释放／限额调整时误放行。正确处理：生产调用 `claim_current`，并将许可持有到提交边界：

```rust
let permit = request.admit(account).await?;
// 此处只做已准备请求的轻量提交收口，不再等待环境或解析大正文。
permit.submitted();
transport.submit(prepared, body, ttfb_timeout).await
```

- 错误用法：把同会话的两个请求算成两个会话、把池槽位当官方会话，或在绑定减少后只更新 total 而保留越界页码。正确处理：按 key 去重、阶段单独计数，页面越界回读第一页。
- 正常（反重力双模型组）：账号 A 的 `Gemini` 余量 80% / `Claude/GPT` 余量 20%，账号 B 相反；同时来到的 `gemini-*` 与 `claude-*` 请求分别选到 A 与 B，且均经 `SchedulingRequest::admit()` 按各自 RPM 平滑提交。
- 错误用法（反重力）：继续将反重力屏蔽在额度/重置权重之外、用 `auto_poll_usage` 定时拉起临时容器、在拿到全局并发信号量前写入刷新冷却，或让反重力重试绕过 `admit()`。正确处理：按 `AgyQuotaGroup` 共享 `V3Scheduler` 权重与 FIFO 准入，仅通过带并发上限（2）和后置冷却的 `AgyQuotaRefreshCoordinator` 响应 `ResetExpired` 与 429 `RESOURCE_EXHAUSTED`。

### 6. Tests Required

- `unknown_feedback_baseline_allows_near_best_rotation`、`health_feedback_starts_from_healthy_baseline_and_decays`：未知健康／延迟为 1.0、额度为 0.5；实际近优轮换、首次成功／失败／容量拒绝、十五分钟半衰期及成功恢复。分组隔离与 SSE 错误反馈回归沿用满分未知基线。
- `v3_scheduling::tests::{antigravity_priority_and_neutral_summary_ignore_cc_windows, antigravity_group_quota_and_reset_change_selection_independently}`：反重力中性摘要忽略 CC 窗口、同组额度与重置权重独立影响双模型组选号。
- `agy_account::quota_refresh_tests::refresh_deduplicates_and_limits_concurrency_and_retries`、`account::tests::{agy_background_quota_refresh_rechecks_account_guards, agy_fifo_does_not_admit_conflicts_or_cancelled_waiters}`、`usage_poller::tests`（`PollMode::ConfiguredAccounts` 排除 AGY）与 `router::tests::agy_account_views_report_live_capacity`：并发上限 2、去重、300s/180s 冷却、满载不留冷却、后台守卫复核、FIFO 冲突/取消不放行、AGY 控制线 PUT 校验与列表/详情/`/scheduling` 双组摘要。
- `deploy/flower2api/verify_agy_gemini.py --scheduling-only`：容器跨层验证反重力双模型组选号、FIFO 平滑提交、真实 `bound_sessions`/`next_send_at_ms` 与控制线拦截。
- `tests/v3_scheduling_test.rs`：SQLite／隔离 PG 共用 CAS、回滚、完整 UTC 毫秒、续租、清理、账号删除及跨分钟／重启合同；不得只用小于 i32 上限的模拟时间证明持久精度。
- `service::request_session` 和 `v3_messages_routes_and_records_derived_sessions` 覆盖首轮内容稳定性、非法头、Token／平台隔离、显式旧绑定及双账号优先级变化。`verify_agy_gemini.py::verify_session_affinity` 以真实 HTTP 验证两次首轮先选不同账号、实际提交同账号，以及暂停和过期后的行为。
- `sqlite_write_lock_and_held_permit_cannot_bank_send_time`：写锁延迟后才采样；持有许可时后续不抢跑，提交后仍符合间隔。
- `waiting_requests_reload_current_rpm_without_resetting_deadline` 及 PG `current_rpm_contract`：300→60、1→300，旧快照不能绕过新 RPM，唤醒及时，期限不变。
- `capacity_reason_matches_pending_work_and_wait_budget`：无容量时非 ready，前方请求和超期各有原因；原有绑定、Token 隔离、近优轮转、取消、状态故障与只读查询回归保持。
- Gateway 的 `v3_real_http_disconnect_releases_waiting_request`／`v3_real_http_stream_disconnect_releases_execution`、`v3_pacing_timeout_preserves_binding_and_has_no_attempt`、`v3_sse_error_feedback_uses_existing_body_observation`；真实本地 HTTP 验证资源与原始字节。
- `first_output_*` 覆盖有效内容／空白、完整 JSON、先头部后内容、旧诊断、成功 EWMA、失败和取消不更新、跨模型／思考／stream 隔离、实际选号和 64 组上限；`long_initial_blank_lines_preserve_usage_across_codings_and_chunks` 同时断言全部受支持编码与分块的首输出。
- `quota_observation_distinguishes_reset_unknown_and_zero_usage`／`refreshed_quota_changes_actual_selection`：覆盖到期、未知、非法值、零用量无 reset、多窗口约束与刷新后的实际选号；前端以合成接口验证两种状态文案及旧响应兼容。
- `scheduling_preferences_*`：新权重校验、有效窗口奖励、等待实际选号与即时优先、失败样本排除、历史默认补齐与旧键退役、原子热更新；`scheduling_group_lookup_benchmark` 显式执行 1／8／32／64 组与 1／10／100 候选微基准，观测环境单独记录。
- `deploy/flower2api/verify_scheduling_preferences.py`：真实构建与合成 API 验证字符串保存／撤销、精度错误定位、失败草稿、旧评分移除、估算／回退、旧响应和 1440／390px。
- `cold_environment_ready_cohort_still_submits_smoothly` 保留正式归属校验，以本地 sender 验证同批就绪后的真实提交间隔与压缩字节。
- 管理路由覆盖鉴权、有界分页、读取不续租、设置合并校验与热刷新；前端构建之外验证单会话多请求、原因文案、三页缩为一页／归零、失败陈旧和隐藏／关闭暂停。完整 Rust 回归通过；本地合成数据不得描述为真实账号或生产验收。

## Scenario: 运行中账号普通配置热更新

### 1. Scope / Trigger

- 修改账号表单、`PUT /admin/accounts/:id`、普通配置 SQL 或队列缩扩容时适用。

### 2. Signatures

- `accountUpdateDelta(current: Record<string, unknown>, baseline: Record<string, unknown>): Record<string, unknown>`：相对打开编辑弹窗时的标量快照生成更新。
- `AccountService::update_account_options(&self, account: &Account, fields: &[&str]) -> Result<(), AppError>`（异步）。
- `AccountStore::update_options(&self, account: &Account, fields: &[&str]) -> Result<(), AppError>`（异步）。

### 3. Contracts

- 普通配置允许在 API／CLI 活动时更新：name、subscription_type、rate_limit_tier、concurrency、priority、rpm_limit、auto_poll_usage、allow_fast_mode、上游池 enabled/size/ttl/refresh_policy 与 5h/7d 控制线。SQL 只写提交白名单列和 updated_at，不能回写快照里的凭据、状态、身份、用量或进程指标。
- 前端只发送实际变化；空凭据表示不改，可空身份／套餐字段以 null 清除，expires_at 比较数值等价，明确清空以 null 提交。认证、代理、凭据、邮箱／账号／组织身份、有效期和状态修改继续走维护门禁；不能因为普通配置可热更新而放开环境维护。
- 管理更新 concurrency/priority 为正 i32 整数，rpm_limit 为非负 i32，0 不限；错类型／越界 400 且不部分保存。套餐改变且未提交真实 tier 时清旧 tier，不推断商业分级。
- 配置成功写库与队列调整共用队列写锁；原地调整并发，旧 Account 快照与目标不一致时只按持久当前值调整，读失败保留当前容量。缩容不取消已有流；先扣空闲单位，余下差额在许可归还前销毁，防止已排队请求先于后台回收抢跑。门禁等待时取消／超时也归还同一容量许可；再次扩容按最新目标，不遗留槽位吞噬任务。
- RPM 保存通知发送等待者重新读取当前限额；准入期限不重置，优先级影响后续新会话。套餐可空字段固定绑定文本并用 NULLIF 表达清除，避免 SQLx Any 的 NULL/文本在 PostgreSQL 预编译缓存中改变参数类型。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 活动 API／CLI，只改 RPM／并发／优先级 | 200，流与租约保持 |
| 真正修改代理／凭据且运行繁忙 | 保留维护拒绝，不中断现有活动 |
| 旧快照保存普通配置、期间 OAuth／状态已变化 | 只写提交列，保留新凭据与当前状态 |
| 两个普通请求运行，并发从 2 降至 1，旧等待者已排队 | 第一条结束不放新请求，第二条结束才可进入 |
| 数值非整数、负 RPM、非正并发／优先级或超 i32 | 400，原配置保持 |
| 套餐文本／清除反复切换 | SQLite／PG 同一连接正常保存，不出现缓存参数类型错误 |

### 5. Scenarios and Examples

- 正常：只改 RPM 40→20，表单发送 `{"rpm_limit":20}`，不附带未改的 auth_type／proxy_url。
- 边界：并发缩容期间已有请求自然结束；旧请求仍带旧 concurrency 时不能恢复旧上限。
- 错误做法：移除维护锁后整行 UPDATE，旧 RT 可能覆盖新 RT。正确处理：普通配置按白名单提交列更新，身份变更继续维护保护。

### 6. Tests Required

- `account_options_hot_update_preserves_active_api_cli_and_credentials`：活动 API 和共享 CLI 下保存成功、缩容目标生效、旧快照不回退、代理／凭据仍拒绝、状态与令牌保持、非法数值不写入。
- `account_queue_hot_shrink_*`：缩容前已排队请求不能抢跑、再次扩容无残留、门禁等待取消也正确归还；原加权 FIFO 与活动计数回归保持。
- `account_store_timestamp_test` 的 SQLite／独立 PostgreSQL 共享合同：选列保存保留并行状态、凭据和指标，未知字段整次拒绝，可空套餐文本／清除反复切换。
- `node --experimental-strip-types --test web/tests/accountUpdate.test.mjs` 验证增量载荷、凭据空值和清除；前端 build 与完整 Rust 回归通过。

## Scenario: 反重力账号并发上限在线调整

### 1. Scope / Trigger

- 适用于反重力账号编辑、网关队列容量、原生工作池及 Docker 角色额度变更。三角色初始分配见[账号运行环境合同](../../orchestrator/backend/account-runtime-v3.md#scenario-agy账号运行环境与gemini业务接入)。

### 2. Signatures

- 原管理入口 `PUT /admin/accounts/{id}` 接收整数 `concurrency`，反重力范围为 1 至 64。
- 受信 `POST /internal/v3/agy-capacity/{account_id}` 接收 `{operation_id,before,target,phase}`。操作 ID 为 32 位小写十六进制，`phase` 为 `prepare|settle|reconcile`。成功回执为 `{ok:true,operation_id}`。
- `GET /admin/runtime/accounts/{id}/config?capacity_operation=<id>` 可返回 `capacity_edit_active` 布尔值。省略查询参数保持既有配置响应。
- 发送器 `POST /internal/agy/capacity` 接收 `{account_id,environment_id,generation,max_workers}`，通过账号私有 Bearer 鉴权后核对当前配置并回传相同四字段。监督器命令 `capacity` 携带 `max_workers`、`restore_allowed`，对应 `capacity_applied` 回执。状态提供 `capacity_protocol=1`、`allocated_workers` 和生效的 `max_workers`。

### 3. Contracts

- 网关在原账号更新路径登记操作。扩容核对并实际应用角色及工作池额度后按列保存，在原 `AccountQueue` 增加容量。缩容先保存网关上限，原队列通过归还许可收紧准入。真实代理或组合凭据变更沿原维护边界。
- 监督器身份继续绑定账号、环境、代次、内核和代理。容量字段由原监督器在池锁内应用。已接单和待回填的实例继续运行，超出的空闲实例先回收，基础热进程保留到可用名额耗尽或原失效条件成立。CRIU 继续按当前额度准入。
- 编排器按同一资源计算更新角色 `Memory`、`MemorySwap` 和发送器 `PidsLimit`，核对实际容量和角色主进程。有限 RAM 在账号总额内分配，发送器额度为 `512 + 256 × max_workers` MiB，进程数额度为 `128 + 64 × max_workers`。缩容时在途数量或实际占用高于新额度则暂留原角色额度。
- 私有 `runtime/agy-capacity.json` 记录 schema 版本、账号、环境、代次、操作 ID 和原目标容量。准备中的合法差异继续使用原传输绑定。原操作结束后按持久 `concurrency` 收口；未知回包先查询实际资源及原回执，确认后清记录。新准备读取权威上限，停止环境保存容量时保持停止。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 容量非法、环境代次不符、原操作未持有 | 拒绝写入或应用该容量 |
| 旧运行发送器缺少容量协议 | 显示升级提示，保留原运行容量 |
| 内存不足或资源暂不可安全划拨 | 返回对应的资源原因，保留原网关上限 |
| 4 路在途时缩到 3 | 保留原许可和在途实例。继续按新目标归还许可和回收资源 |
| Docker 或发送器的应用结果未知 | 读取同代实例和已保存的网关上限后继续原操作 |

### 5. Scenarios and Examples

- 执行 3 路时提交 `{"concurrency":4}`。先确认发送器容纳第 4 个进程，再由原队列放行等待者。
- 缩容后仍有工具结果待回填时，回填沿原账号和进程执行。对应角色额度在实际占用允许时调低。
- 仅修改 `sender.json` 会漏过监督器回执与网关队列更新。通过原管理入口执行，按同一个操作 ID 比较角色和工作池实际状态。

### 6. Tests Required

- `test_agy_capacity` 覆盖有限额度、停止环境、连续缩扩、旧发送器以及 Docker 回包丢失恢复。`test_agy_supervisor` 核对动态进程数和原工具续接。
- `agy_sender_test` 核对鉴权、过时代次与配置不符的容量拒绝。`verify_agy_native_loopback.py --live-capacity` 验证同一监督器下 3→4→3、五笔请求各提交一次。

## Scenario: Claude 会话策略封禁

### 1. Scope / Trigger

- 修改消息或计数入口、上游策略拒答识别、提交边界、会话封禁存储、管理接口及设置时适用。Rust 与 native293 使用同一封禁合同。

### 2. Signatures

- `SessionPolicyBlockService::begin(self: &Arc<Self>, token_id: i64, body: &Value) -> Result<Option<Response>, AppError>`：异步，绑定原始会话身份并执行首次检查。
- `session_policy_block::check_current() -> Result<Option<Response>, AppError>`：异步，复查有效封禁并累计实际拦截。
- `session_policy_block::remember_current(account_id: i64, reason: &str) -> Result<(), AppError>`：异步，持久登记实际拒答。
- `SessionPolicyBlockStore::hit(&self,key:&str,now:i64) -> Result<Option<SessionPolicyBlock>,AppError>`：异步，原子增加有效轮次计数并等待写入完成。
- `GET /admin/session-policy-blocks?state=active&session_prefix=&page=1&page_size=20`；`POST /admin/session-policy-blocks/:id/release`，均使用管理员鉴权。
- SQLite 版本 4：`gateway.session-policy-blocks.4`；新增 `session_policy_block_keys(session_key,revision)` 与历史表 `session_policy_blocks`，定义位于 `store/session_policy_block_schema.rs`。迁移登记、校验摘要及发行来源同步；PostgreSQL 初始化应用同等增量结构。

### 3. Contracts

- 匿名键采用独立域 `flower2api:session-policy-block:v1`、Token ID 大端字节与改写前显式 SID 的 SHA256。上游池映射、诊断开关及换账号不能改变封禁身份；无可靠 SID 沿用原入口行为。新封禁表只保存摘要、模型字段、原因分类和可选诊断关联。
- 开关 `session_policy_block_enabled` 默认字符串 `true`；时长 `session_policy_block_duration_minutes` 默认字符串 `1440`，必须是可安全换算并加到当前时间的正整数分钟。设置保存后热刷新，时长在实际拒答识别时读取；修改不延长已有轮次。
- 关闭功能停止新封禁与本地拦截，历史保留；重新开启后未到期记录继续有效。到期或解除后再次拒答新增一轮。有效期内并发拒答通过数据库事务锁合并，重复拦截仅增加计数和最近命中时间。
- 命中计数的 `UPDATE ... RETURNING id` 使用 `fetch_all` 完整消费唯一ID结果及语句完成，再读取和返回记录，独立连接随即可见计数。SQLite首行可能早于隐式提交，写入完成边界沿[账号创建可见性](settings-database.md#scenario-创建账号的提交可见性)的同类规则；保持原SQL原子更新和失败停止放行语义。
- 入口检查在账号选择、Hello、排队及遥测激活之前；排队后与真正提交前复查。最终复查必须先于 `AttemptTrace::commit` 和 `SendPermit::submitted`，本地拦截保持零上游调用、零真实 attempt。许可在复查期间保持持有；已有在途调用沿原生命周期结束。
- 仅识别结构化错误、SSE error、refusal 内容块及 `stop_reason=refusal`；`reasoning_extraction`、safeguards flagged、Usage Policy 等匹配限定错误字段，普通回答引用保持正常处理。HTTP 401/429 保留原分类，明确策略拒答不进入账号停用或签名修复重试。
- 响应观察独立于诊断，复用有界解码与增量解析。SSE 拒答在当前帧交付前等待持久写入，原协议字节及 trailers 保留；完整 JSON 在结束观察时登记。观察上下文由响应流持有，不能依赖请求 task-local 在流读取时仍存在。
- V2 兼容发送器已从同一步的原模型 SSE 收到完整空内容拒答时，允许原生 `/end` 回调省略结束原因。仍须核对原步骤标识、模型 `stop_reason=refusal` 和完整 `message_stop`。公开 JSON 与 SSE 保留模型原用量。用量和终态字段均以这一模型响应为依据。
- 有效封禁返回 HTTP 400 Anthropic error，`error.type=invalid_request_error`、`error.code=session_policy_blocked`，`error.details` 含 `retryable=false`、RFC3339 `expires_at` 与向上取整的 `remaining_seconds`；封禁查询失败返回本地 503。`count_tokens` 只查已有封禁。
- 列表返回 `items,total,page,page_size,observed_at_ms,counts`；`counts {active,expired,released,all}` 与列表同一 `now`、同一会话前缀，不随 `state` 参数变化，三种状态判定与列表 `FILTER` 一致（聚合 SQL 的 `SUM(CASE …)` 与 `FILTER` 分支须同步修改；`all` 是保留字，列别名用 `all_count`；`SUM` 套 `COALESCE(…,0)`）。`total` 由同一聚合结果按 `state` 取值，与 `counts` 来自同一快照。条目包含匿名会话、令牌/账号摘要、模型、原因、诊断关联、起止及解除时间、本地拦截次数/最近命中与 `active|expired|released`。时间字段为 UTC 毫秒。`state` 接受 `all|active|expired|released`，默认 active；前缀最多 64 位十六进制，page≥1，page_size 为 1–100，默认20。列表仅读取，解除幂等并保留首次解除时间。
- 页面 `/session-blocks` 位于“网关 → 请求记录”下方，设置位于“系统设置 → 会话与调度 → 会话策略封禁”。状态为带计数的分段（封禁中 / 已到期 / 已解除 / 全部记录），计数取接口 `counts`，旧网关缺失时显示「—」。复用共享控件、确认与反馈；错误保留上次记录，离页取消并丢弃旧回包。可见且未读取、未打开解除确认时每5秒刷新；倒计时以 `observed_at_ms` 加本地单调耗时计算，避免浏览器时钟偏差。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 同会话同 Token 有效封禁 | 本地400，计数增加一次，上游调用零增量 |
| 不同 SID/Token，共用上游池槽位 | 各自隔离判断 |
| 发送等待期间新增封禁 | 释放等待资源，零真实 attempt 与提交事件 |
| 普通正文引用政策词、认证或限流错误 | 原分类保持 |
| 查询故障 / 拒答写入故障 | 本地503 / 明确错误或响应体错误，不能宣称封禁成功 |
| 管理未鉴权 / 非法筛选、页码、时长 | 401 / 400，非法设置整次拒绝 |
| 关闭后重开 / 重复解除 / 到期后再次拒答 | 恢复未过期封禁 / 首次解除时间保持 / 新一轮历史 |

### 5. Scenarios and Examples

- 正常：首次拒答创建默认24小时封禁，再次“继续”本地400；管理员从列表解除后可再次请求。
- 边界：请求等待发送期间管理员将时长改为30分钟，随后上游拒答按30分钟新建；已有24小时轮次保持原截止。
- 错误做法：使用映射后的上游 SID 建键，或先调用 `trace.commit()` 再检查封禁。正确处理：入口冻结真实会话身份，所有本地复查通过后才记录真实发送。

### 6. Tests Required

- `session_policy_block_lifecycle_and_history`、`session_policy_block_concurrency_and_restart`：固定到期、计数、解除幂等、自然到期、新轮次、跨连接合并及重开持久。
- `session_policy_block_hit_is_visible_to_independent_reader`：连续命中后由独立连接池立即读取相同计数；排队复查用例同时断言 `session_policy_blocked` 与计数，避免其它400响应混入成功证据。
- `session_policy_block_duration_reload_preserves_existing_expiry` 与配置/识别测试：默认值、非法值、进行中请求取最新时长、隔离、关闭、正文与认证排除。
- `session_policy_block_gateway_stops_upstream_requests`、`session_policy_block_queued_request_rechecks_before_send`、`session_policy_block_v3_send_wait_has_no_attempt`、`session_policy_block_query_failure_is_local_503`：真实本地HTTP/SSE拒答、两后端前置拦截、计数入口、队列/发送复查、零上游调用和零attempt、许可回收及查询故障。
- 响应观察测试覆盖压缩/分块SSE及完整JSON拒答，断言原字节保留、诊断关闭仍登记。`session_policy_block_admin_contract` 验证鉴权、参数、设置热刷新、历史、解除前后的 `counts` 及SPA入口；版本3迁移用例保留自定义值。
- `session_policy_block_counts_match_list_filters`：多前缀（`""`、`a`、`ab`、`b`）、`expires_at_ms == now` 计入已到期、已解除优先于到期；每个前缀四种 state 的 `total == counts.<state>`、`items` 条数一致，且 `counts` 不随 state 变化。
- `verify_session_policy_blocks_ui.py` 使用真实前端构建的离线fixture，覆盖1440px/390px、服务器时钟、筛选分页、搜索空态、解除取消/失败重试、读取失败保留、设置直达及字符串保存；完整Rust回归、前端build及数据库定义/发行测试通过。


## Scenario: Gateway 明确429的共用决策

### 1. Scope / Trigger

- 修改 Messages 的转发内核、429 分类、关闭接收后的选号、并发许可或准入截止时适用。V1 和普通转发使用完整的 429 分类。V2 已确认的受管账号 5 小时和 7 天额度拒绝进入同一冷却和换号路径。

### 2. Signatures

- AccountService::handle_rate_limit_with_context返回RateLimitDecision::{Quarantined,RetryOtherAccount,RequestBackoff(Duration),PassThrough}。
- `AccountService::handle_confirmed_quota_rejection(account_id, usage, retry_after_secs)` 接收本次明确拒绝的窗口，返回 `Result<Option<RateLimitDecision>, AppError>`。`AccountStore::record_rate_limit_cooldown` 更新原有 `rate_limit_reset_at`、`rate_limited_at` 和原因字段。
- Gateway私有响应扩展RateLimitResponseDecision(Arc<RateLimitDecision>)保留完整决定；该扩展只在进程内使用。
- GatewayService::prepare_rate_limit_retry(response,account,scheduling,slot_guard,exclude_ids,backoff_retry_ids,last_response) -> Result<Option<Response>,AppError>：Some为立即交付的业务拒绝，None为继续原选号循环，原准入到期返回AdmissionLimited。

### 3. Contracts

- finish_forward_response完成被动额度观察、响应缓冲和分类后，保存完整决定。原有转发与native分支共同执行，不能只传递退避时长而丢失PassThrough。
- V2 在鉴权 sender 的最终 HTTP 429 上核对单值 `x-v3-tui-error-source: managed_oauth_http`，使用同次响应内明确拒绝且具备有效重置时间的普通额度窗口。5 小时与 7 天按共用阈值和优先级分类。过往用量和发送前限流各自保持原处理。
- 冷却写入先于可重试响应进入选号。只对活跃账号写持久冷却，并保留已有的更晚恢复时间。该写入与人工状态、接收开关及工作开关独立。
- PassThrough返回当前429正文及必要响应头，本次请求结束。该分支不新增容量拒绝反馈，账号全局冷却保持原分类合同。
- Quarantined与RetryOtherAccount排除本次账号，释放槽位/凭据活动，保留末次429后重新选号。前者已写入账号冷却，后者保持模型级范围；实际绑定、Token allow/block、Fable门禁及容量规则继续由原选择器与claim/admit裁决。
- RequestBackoff复用原账号软退避，默认10秒，同账号每请求最多一次该类退避重试；再次命中按原规则进入排除分支。等待前释放槽位和凭据活动，V3等待受原SchedulingRequest绝对截止限制，重试不延长预算。
- 选号失败时，已有末次429按原有优先级返回；准入超时和已存在认证排除等分支保持原优先级。分类调用失败仍使用原有排除/末次响应兜底，不伪造业务分类。
- 每次实际提交建立独立job/attempt，身份按当次目标账号重建。签名修复返回的429同样进入共用执行；绑定CAS竞争按原循环重新选号。未知提交、断线、普通400及已交付输出各自保持原错误边界。
- 停接或冷却下，当前请求可以从其完整历史独立生成时，先检查原工具组归属及令牌允许和禁止范围，再让合格的 V1、V2 候选参与选号。原工具回执、活动子代理、摘要和已登记重连继续使用其绑定。原账号的在途回执由原流程收尾。
- 两种内核接力同一独立工具续问时，`ReceiptFork::claim` 按入口主体、会话和请求摘要共用持久认领。`tui_native_turns` 中的已认领或未知提交阻止相同分支再次发送。V1 只记录本次独立生成及交付，后续工具按 V1 的原生完整历史路径转发。重连校验缓存账号和当前生效内核。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 明确429且分类为PassThrough | 返回该次429及正文，本次拒绝之后追加提交为0 |
| 账号容量拒绝 | 原分类写入冷却，排除后尝试合格候选 |
| V2 已确认普通窗口耗额且独立生成 | 保存账号冷却并释放原槽位，按原截止尝试合格候选 |
| V2 429 缺少同次明确额度证据 | 保留原响应及其来源语义 |
| 原账号停接且完整历史已验证 | 独立生成可交给获准且接收请求的 V1 或 V2 备用账号 |
| 令牌范围内所有候选均停接 | 新请求返回 503，模型尝试为 0 |
| Fable模型级拒绝 | 换本次账号，保持模型级状态边界 |
| 临时拒绝 | 同号有限退避重试，等待期间槽位为0 |
| 原1秒准入预算遇10秒退避 | 原期限到达后返回本地429，模型仅提交首次 |
| 退避期间下游取消 | 等待计数及槽位归还，停止后续提交 |
| 候选耗尽或Token仅允许原账号 | 保留并返回末次429，范围外账号发送为0 |
| 提交状态未知 | 原502路径，保持本次提交边界 |

### 5. Scenarios and Examples

- 正常：native A明确容量429后选择B成功，两次attempt的账号身份、源版本和请求UUID分别对应。后续相同会话继续由B承载。
- V2 原账号的工具组已收口时，完整历史可以交给 V1 备用账号生成下一轮。并发重试复用同次执行。原账号和备用账号各自保存真实归属。
- 边界：Fable周用量已达到设置阈值，首次选号直接使用合格备选；原账号未被本轮发送。
- 错误用法：只把RequestBackoff写入扩展，其余429一律换号。正确处理是传递完整分类，并让PassThrough立即返回。
- 错误用法：先持有并发槽位等待10秒，或为重试创建新准入期限。正确处理是先归还许可，再用原SchedulingRequest等待。

### 6. Tests Required

- business_rate_limit_passthrough_preserves_response_without_switching：原有直连和V3调度入口均只发送一次，保留429正文/request-id，账号冷却和槽位符合原规则。
- `tests/native_rate_limit_fixture.py` 驱动 `native_rate_limit_gateway_roundtrip`，覆盖 280/293 两种入口画像和固定 293 发送器，核对 21 组容量、业务 429、额度预过滤、令牌范围、签名修复及原期限场景的发送顺序与归属。
- 在网关目录运行 `python3 -B tests/native_rate_limit_fixture.py --v2`，核对官方 5 小时及 7 天冷却、候选耗尽、停接、跨内核独立续问、并发重连、真实回执与未知提交。断言发送次数、目标账号、冷却字段、槽位和 503 的零模型尝试。
- CCRB_TEST_RATE_LIMIT_ONLY=1运行scripts/testing/cc2api-native.ts：使用登记的280/293实际执行体，普通API与完整原生输入各一次业务429，共四次TLS实收；独立核验CCH，保留request-id及正文，单次attempt且无账号冷却。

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


## Scenario: 多平台账号与AGY原生凭据管理

### 1. Scope / Trigger

- 修改账号平台、AGY授权/刷新、能力保存或授权制品交付时适用。权威实现为AccountService、OAuthFlowService、AccountStore及services/orchestrator/agy_auth.py。
- 本节的选号等待适用于 Messages 和 Gemini 的 AGY 模型请求。
- CC既有管理接口和凭据返回保持兼容。AGY业务worker、Gemini路由及同形体转换由后续任务承接。AGY与工程/养号的交互属于范围外。

### 2. Signatures

- Account.platform：claude_code / antigravity，省略为claude_code。agy_system_prompt_homoglyph_enabled：bool，默认false，按账号独立保存。
- GET /admin/accounts：platform缺省claude_code；all显式查询全部平台，指定平台参与SQL过滤、计数及分页；返回当前平台范围account_counts。
- POST /admin/oauth/generate-auth-url：扩展platform、account_id，沿用proxy_url或proxy_id/proxy_revision。已有 AGY 账号换线须显式传 replace_proxy=true，并提交新目录 ID 与修订号或以 proxy_url="" 选择直连。exchange-code 沿 session_id/code 分派。
- POST /admin/oauth/:session_id/cancel?platform=antigravity；GET /admin/accounts/:id/agy-credentials；POST /admin/accounts/:id/agy-credentials/recover。
- 内部POST /internal/v3/agy-auth/{action}：start/exchange/cancel/verify/refresh/prepare/recover/retire/proxy-references。start 在重授权换线时携带 replace_proxy=true。refresh、prepare 输入 operation_id/account_id/generation/document/proxy_url，recover、retire 输入前三项。proxy-references 接收原操作 ID 列表 operations，回传 `{references: [[operation_id, proxy_url]]}` 供网关内部引用。
- gateway.account-platforms.5追加accounts.platform、INTEGER开关、UNIQUE(platform,email)及account_credential_states(account_id,generation,phase,operation_id,updated_at_ms)。阶段为ready/refresh_pending/reauth/reconcile；元数据表不存令牌。
- 网关迁移 `gateway.agy-recovery.14` 为 `account_credential_states` 增加 `first_failure` 与 `recovery_status`。私有接口 `POST /internal/v3/agy-auth/recover-status` 按账号、操作 ID 和代次返回恢复结果。
- `AccountService::select_agy_smart(AgySelectionRequest)` 接收已鉴权的令牌、目标模型与媒体、会话键、可选的回执账号、流式标志和原 HTTP 截止时间。
- AGY 账号列表和详情的 `agy_quota_exhaustion` 复用选号判断。可选字段 `gemini_until`、`claude_gpt_until` 为对应组所有已耗尽窗口中最晚的有效重置时间。

### 3. Contracts

- 迁移追加独立定义和登记摘要，冻结旧步骤。历史行按CC读取，同邮箱跨平台可并存，同平台重复迁移失败；保留账号ID、绑定、凭据及配置。未知输入拒绝，未知存量仅可见并隔离平台操作。
- AGY使用完整OAuth凭据及带时区expiry，通过AT-only原生已认证状态核对邮箱，不能信任文件id_token_email作为认证证明。CC专用调度、绑定、额度、遥测和预热均按平台守卫。
- 复用账号刷新锁，锁内重读权威账号，先以原AT/RT/邮箱条件持久关闭门禁再调用唯一RT所有者。驱动按账号文件锁串行，原操作请求摘要冻结账号、代次、凭据及代理；结果未知保留同操作材料进入reconcile，不重放RT。对于原生刷新中确认 OAuth 隧道始终未交付的操作，后台通过 `recover-status` 获取 `retired=true, phase=retired`。按原账号、操作 ID 和代次校验后，`retire_agy_credentials` 清除占用并恢复 `ready`，保留原凭据及代次。
- complete_agy_observation按原身份、原AT/RT、操作和代次CAS，在同一事务保存新AT、RT、expiry、代理、能力和新代次。失败整体回滚。同操作已提交仅确认当前同结果，禁止回写覆盖后续编辑。
- 重授权默认继承账号当前线路。显式候选随同一原生会话冻结，经过 AT-only 账号核验后，与凭据同事务提交。提交重试校验已保存线路。原生私有回执携带实际核验路线，网关重启后可按持久操作恢复。迁移持有者仍优先。
- 待提交的候选连接通过持久操作关联到原生授权材料，在代理目录投影为授权引用。连接修改和删除遵循引用保护，目录名称等元数据独立更新。目录引用失败时返回待核对。公开交换响应不包含代理连接。
- 交换授权码及恢复同次授权以原生 `GetUserStatus` 核验的已认证身份为准。创建账号、手工导入和用量刷新沿管理流程探测模型目录。管理探测先查原生状态服务和目录枚举，回收该容器后在独立同线路 AT-only 容器执行固定 CLI 的 `models`。可发送映射须同时得到两个来源的确认。
- 创建能力同事务保存。目录暂不可用时，新账号以 `model_mapping_status=unavailable` 保存，映射留空，已有账号保留其已核验映射。额度沿原生独立观测更新。能力保存在 `usage_data.capabilities`，保留 `source` 和 `observed_at_ms`，`usage_fetched_at` 为 UTC 观测时间。SQLite 和历史 PG 的这两列均为 TEXT，OAuth 专用 PG 时间列沿 TIMESTAMPTZ 转换。
- prepare先持久保存手工候选。有效AT采用AT-only核验；到期AT在同操作内用候选代理执行一次原生models刷新，再核验身份。恢复停止原RT进程，优先采用当前私有文件的新RT，原生省略RT时沿用同操作input，代理和能力取同操作回执。
- 缺失操作的recover在账号锁→操作锁内先保存not_started终止记录。显式retire核对同账号、代次和操作，停止原进程并持久retired记录，网关取得完整终止证明后才以CAS解除旧门禁。终止记录跨重启保留，迟到refresh/prepare/exchange拒绝。重新授权替代reconcile之前先走retire。
- AGY固定1.5.9、私有HOME、OOB与PKCE白名单；制品身份沿[AGY凭据研究合同](../../archive/agy-credential-contract.md)。内部操作沿Bearer及UPDATE_GATE认证准入，公开错误脱敏，完整材料不进入日志或浏览器持久缓存。
- 可选构建输入V3_AGY_AUTH_ASSET通过固定大小及完整SHA校验后冻结，省略时声明未就绪。经auth_asset_identity校验的可用制品身份进入account.content_sha256；旧清单缺省及显式未提供等价，制品双向启停均触发account_rebuild_required。control的vibebench.account-platforms=1与宿主旧版兼容门禁共同阻止旧程序误读新平台记录。
- UI在既有账号页显式选择平台，保持草稿及焦点；平台/账号切换、关闭和旧回执按generation隔离。平台筛选保留读屏标签，桌面与状态组同高，390px平台/搜索首行、状态组次行。能力目录、套餐及额度按真实来源展示，未知、过期和零分别表达。
- 启动与周期巡检用原操作已落盘的访问凭据核验账号身份。身份核对成功后按原代次提交一次。首次故障用受控阶段记录。
- 绑定账号的授权链接在登记操作 ID 与代次后建立。刷新先发时，等待原操作收尾。缓存锁到期后仍以原生写者状态为准。
- 按现有模型档位优先级选号。同档位的会话绑定可以等原账号刷新，历史回执限定候选为原账号。无绑定的独立请求优先使用就绪账号。缺少合资格的就绪候选时，可等待一个已登记的刷新。
- 选号等待先于模型准入，只读核对 `refresh_pending` 对应的原操作 ID 和代次。原操作提交新代后，重新核对同一账号及模型能力，再进行准入和读取权威凭据。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 未知平台、修改平台、AGY Setup Token、错账号身份 | 400且保持权威账号归属 |
| 重复同平台邮箱或历史迁移冲突 | 拒绝创建/迁移，保留原行 |
| 非ready发起刷新、未知回执、驱动未就绪 | 阻止新RT消费，保持可恢复阶段 |
| 选号等待中，原刷新进入待对账或操作身份被替代 | HTTP 503，公开凭据刷新失败或待核对，诊断阶段为 `credentials` |
| 选号等待达到本次请求的截止时间 | HTTP 503，公开凭据刷新等待超时，原刷新按其自身生命周期继续 |
| 驱动尚未落盘即失败 | 保存同归属终止记录后允许恢复或新重授权 |
| 代理刷新已轮换RT后核验/回执失败 | 保留同操作新RT，恢复核验后原子提交 |
| 重授权候选目录修订过期或原生结果线路不符 | 拒绝生成或提交，保留原账号状态 |
| 正在重授权的候选连接被修改或删除 | 线路受原操作引用保护，重启后仍可核对 |
| 旧操作、错误代次、跨账号终止证明 | 拒绝解除门禁或提交 |
| 制品字段、版本、大小或摘要不匹配 | 签发前拒绝；缺省未提供兼容读取 |
| 同一操作的原生写者仍在运行 | 返回 `in_flight`，授权调用继续等待 |
| 刷新材料已过期且缺少终止证明，或原厂明确拒绝 | 分别显示需要核对或重新授权，保留原操作首个失败阶段 |

### 5. Scenarios and Examples

- 正常：CC旧客户端不传platform沿旧路径；新账号页显式请求all。AGY完成OOB后按已认证身份保存，再按账号保存同形体开关。
- 边界：旧AT到期且旧代理不可用，候选新代理在唯一操作内刷新。回执丢失后recover读取已轮换材料，代理、凭据和能力同代保存。
- 正常：重授权显示实际线路，管理员可以另选目录或直连。仅成功核验原账号的授权应用该线路。
- 错误使用：只清数据库pending后重发旧RT，或把新代理单独先保存再提交凭据。正确处理：先取得持久终止证明，或按同操作恢复，并以原子CAS发布一致结果。
- 自动标题先启动 OAuth 刷新，原账号的续问随后到达。按原操作等到新代就绪，再通过普通选号和准入继续。候选暂时没有就绪账号时，直接按缺失模型账号返回 503 会耗尽客户端的重试。
- 错误使用：源码相同就复用未携带AGY的旧账号镜像。正确处理：签发时纳入已校验制品身份，由既有内容身份比较选择镜像。

### 6. Tests Required

- cargo fmt --check与cargo test --locked；SQLite/PG历史迁移、跨平台同邮箱、重复冲突、原代次CAS、能力创建与事务回滚、终止归属和迟到回执。
- test_agy_auth*.py：真实私有文件/跨进程锁，原码单次投递、RT轮换及省略、终止记录跨重启、到期新代理刷新与已落盘RT恢复；ASGI鉴权与错误脱敏。
- test_system_release.py：固定源码下制品启停双向账号重建、历史缺省、错误声明拒绝、实际签名校验；数据库定义与宿主兼容门禁回归。
- verify_agy_accounts_api.py：真实HTTP/SQLite配合合成原生服务，断连、重启、错账号、未落盘恢复及重授权、能力回读、新代理到期刷新和丢回执。
- 重授权选线由 verify_agy_accounts_ui.py 核对当前线路、目录选择载荷及成功回读。verify_agy_accounts_api.py 核对过期修订、重启引用保护、原账号提交及显式直连。
- 前端构建与verify_accounts_design.py、verify_agy_accounts_ui.py、verify_account_filters_ui.py：旧CC载荷、两账号开关、草稿/焦点、取消与迟到结果、组合筛选及390/720/1440/1920px。
- 原生OOB启动/取消与合成身份回执分别记证据。真实Google登录、身份及刷新由具备授权测试账号的外部验收独立记录，不能用合成通过冒充真实验收，模型提交预算为0。
- `verify_agy_accounts_api.py --slow-refresh` 验证先发刷新跨越普通等待时间与缓存锁租期、维护关闸和等待中断连。成功链接绑定新代次，原刷新只执行一次。
- `agy_selection_*` 验证绑定、历史回执、唯一候选、备选账号及权限模型门禁。并发请求在新代提交后复用同一凭据，等候时占用并发单位为零。测试也验证截止后原刷新状态仍在。
- `verify_agy_accounts_api.py` 验证未交付 OAuth 隧道后自动释放占用，后续续期使用新操作，原代次仅在凭据提交时递增。
- `refresh_failure_is_reported_by_gemini_and_messages` 用 SQLite 和真实入口验证待对账错误的 HTTP 状态及公开消息。

## Scenario: Claude V2 交互式 WebSearch

### 1. Scope / Trigger

- 适用于 Claude V2 的公开 Messages 独立搜索。账号选择、模型和网络许可沿现有 V2 入口。

### 2. Signatures

- `POST /v1/messages` 接收唯一工具 `{"type":"web_search_20250305","name":"web_search"}` 和一条文本用户消息。查询支持 Claude Code 原版的 `Perform a web search for the query: ` 前缀。
- `max_uses` 为可选正整数。`allowed_domains` 与 `blocked_domains` 是互斥的可选域规则数组。规则可以是域名或带路径前缀的域名。`*` 可放在路径中。`stream` 决定公开 JSON 或 SSE。[Claude 域过滤契约](https://platform.claude.com/docs/en/agents-and-tools/tool-use/server-tools#domain-filtering)

### 3. Contracts

- 主体、公开会话和已登记的 V2 账号用于搜索选号，网关仍核验当前入口授权。已登记原轮的搜索使用独立的原生执行身份，原轮工具组继续等待外层回执。
- 受管内层 PTY 消费本次标记后经原版 `$.tool.call` 执行 WebSearch。发送器只许可一次相同模型、查询和冻结工具声明的原生模型 HTTPS。普通进程仍按原权限向客户端交付工具。
- 搜索结果使用原版回执的真实标题和 URL。固定 2.1.293 的原始响应观察由受信原进程在放行终帧前交付。账号发送器核对本轮已经开流的单次 HTTPS 票据，保留调用顺序、工具错误码及实收用量。对照回执的搜索次数与上限。
- 域规则原样送入原版工具。公开来源按规范化主机名及路径复核。域名按完整标签匹配子域。路径按分段边界匹配，并核对路径中的通配符和 URL 点段归一化。
- `server_tool_use.id` 和对应 `web_search_tool_result.tool_use_id` 相同。成功空结果的 `content` 为数组。原始工具错误以 `web_search_tool_result_error` 交付。
- 原版 CLI 在 `toolUseResult.results` 中同时使用字符串记录模型摘要和工具错误。错误码取自本轮已配对的原始 `web_search_tool_result_error`。成功空结果保留原工具 ID 及空数组。`searchCount` 记录 CLI 观察到的工具调用数，公开 `usage.server_tool_use.web_search_requests` 优先保留本轮上游的计量。
- 公开 JSON 和 SSE 按同轮原始响应的块顺序交付真实文本及工具结果。`auto` 零次搜索带有真实模型文本时，输出文本块及零搜索用量。显式要求工具调用的请求依照声明核对调用次数。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 空查询、非独立工具、无效域规则、域列表冲突、无效次数或禁用调用 | 400，`invalid_web_search`，零新增模型提交 |
| 原账号超出当前入口授权或归属有歧义 | 沿 V2 账号或会话门禁拒绝 |
| 模型 HTTP 失败 | 经原 V2 上游错误路径交付状态 |
| `auto` 零次搜索且本轮含有效文本 | 200，保留真实文本及零搜索用量 |
| 原版回执缺失、工具未完成、错绑、违反强制调用或报告的尝试超过允许次数 | 502 |
| 实际工具错误 | 按发送票据保留已核验的工具调用 ID 和错误码，支持上游省略 `request-id` |
| 客户端取消 | 收回搜索进程许可。原会话按原工具处理路径继续 |

### 5. Scenarios and Examples

- 原版 Claude Code 的外层 `WebSearch` 调用发出独立搜索请求。搜索结果返回后，外层以原 `tool_use_id` 把工具结果交回主会话。
- 本轮 `auto` 由原版 CLI 返回零次搜索时，外层收到模型写出的正文和 `web_search_requests: 0`，沿用原工具续轮。
- 请求允许 `example.org` 时，保留 `docs.example.org` 的来源。对后缀相似的 `example.org.evil.test` 应声明它自己的完整来源域。
- 请求允许 `example.org/blog` 时，保留 `example.org/blog/pty-proof`。请求禁止 `example.org/blog/*` 时，排除该目录下的来源。
- 同时提交两种域列表会被拒绝。保留本次需要的那一种约束后重试。

### 6. Tests Required

- `images/account/test_tui_websearch.py` 核对独立声明、调用归属、次数、域路径和非流式聚合。`images/account/test_tui_direct.py` 核对原生回包票据的开流、错绑和重复回执。
- `deploy/flower2api/verify_tui_websearch_pty.py` 用固定版的外层和内层真实 PTY、公开网关及仅回环的 TLS 夹具，核对账号、模型、原生请求次数、零次和有搜索时的文本、两种响应、路径过滤、`request-id` 缺省时的工具错误、取消和普通 Read 续轮。

## Scenario: 反重力 Messages 与 WebSearch

### 1. Scope / Trigger

- 修改 Flower2API 的 Anthropic Messages 到反重力 Gemini 转换、会话或工具续轮、独立搜索执行及来源过滤时适用。账号、凭据和环境许可沿[账号环境共同合同](../../orchestrator/backend/account-runtime-v3.md#scenario-agy账号运行环境与gemini业务接入)。

### 2. Signatures

- 已鉴权的 `POST /v1/messages` 按正文中的 `gemini-*` 模型进入反重力。`stream: true` 返回 Anthropic SSE，缺省返回 Anthropic JSON。目录模型与账号权限沿现有 Gemini 准入校验。
- 普通 Messages 请求可带 `thinking: {"type":"enabled","budget_tokens":<正整数>}` 或顶层 `output_config.effort`。思考选项作为网关内部的档位偏好，生成正文沿原有 Gemini 形状。
- 唯一工具声明 `{"type":"web_search_20250305","name":"web_search"}` 对应单条用户查询、显式选择 WebSearch 或带 Claude Code 搜索前缀的查询时，解析最后一条用户消息的文本及可选的 `allowed_domains` 或 `blocked_domains`。兼容 Claude Code 的 `Perform a web search for the query: ` 前缀。
- 发送器私有 `POST /internal/agy/search` 使用已有 `AgySubmission`、Bearer 和环境归属。远端隧道仅对 AGY 绑定开放此 POST，按原代次核对并转发状态及流。操作正文为 `{"query":<非空字符串>,"previous_request_id":<原作业 UUID 或 null>}`。监督器命令为 `search`，成功时先发 `search_result`，再发同请求的 `job_finalized(status=completed)`。

### 3. Contracts

- 顶层 `system` 和归属全局的历史系统文本按顺序构成 Gemini 的 `systemInstruction`。同一用户轮中，遇到已通过 `tool_use_id` 找到原调用的工具结果后，后续的 `messages[].role = "system"` 文本归入该轮，适用于 Read 截断提示、后台任务通知和其他补充文本。已有用户内容时，以 `UserPromptSubmit hook additional context: ` 开头的钩子文本同样归入该轮。
- 下一条 `assistant` 消息或历史末尾结束当前用户轮。将该轮已收集的补充按原顺序作为 `text` Part 追加到最后一条用户内容，分批工具结果排在补充文本之前。字符串和文本块数组采用同一投影。重发历史时按同一规则复用旧轮位置。其余历史系统文本归入 `systemInstruction`。
- 图片沿原生媒体校验。普通函数调用和工具回填按 `tool_use_id` 对应，续轮补回已匹配原调用的真实模型签名。
- 正整数手动预算优先，沿 Gemini 的预算区间选择低、中、高档。否则 `effort` 的 `low`、`medium`、`high`、`xhigh` 对应同名档，`none` 和 `minimal` 对应低档，`max` 对应 `xhigh`。基础模型优先尝试目标档位，再用原来可接单的同系目录候选。显式型号按精确名称匹配。工具续轮复用原账号和实际档位。思考 token 数由所选原生型号决定。
- AGY 返回的栅格图片 `inlineData` 按源 MIME 与 Base64 数据生成 Markdown 图片文本。Messages JSON 使用 `text` 内容块，SSE 使用 `text_delta`，都保留原 Part 顺序。原生 Gemini JSON 和 SSE 保留 `inlineData` 结构，原生 `thinkingConfig` 沿账号环境共同合同。
- 会话依次使用正文中合法的显式值、`X-Claude-Code-Session-Id`、`X-Session-Id`。网关在反重力域内结合 API 令牌派生选号键，管理诊断显示原始 Session ID。待回填轮须同令牌、公开模型和查询，并仍持有未到期的物理工位。搜索子请求的执行键可匹配原轮的执行键或基础公开键，以承接未携带压缩摘要或 `agent-id` 的搜索回调。带独立 `agent-id` 的请求使用自己的派生键，找不到匹配轮时独立搜索。同一查询匹配多个原轮时返回 409。
- 发送器以当前 1.5.20 内核的 `-p` 和 `stream-json` 输入、输出执行 `search_web`。只读取本次成功工具步骤的 SQLite 轨迹结构，使用原生标题和 URL。`search_result.result` 包含 `sources` 数组和 `usage` 对象。网关核对私有流的请求和账号归属，并在 `completed` 终态后交付同 ID 的 `server_tool_use` 和 `web_search_tool_result`。每次公开成功响应的 `usage.server_tool_use.web_search_requests` 为 `1`。
- 原工具轮的相同查询串行取得回执。成功回执可重读，每次在回包时筛选来源。搜索处理分支在收到私有成功响应前遇到切流时清除本次占位。提交错误、私有 HTTP 拒绝和已核对的监督器拒绝也允许同查询再提交。收到私有成功响应后切流、断流、未知终态或作业结束后仍缺少成功回执时，保留原轮的防重占位，同查询重读返回 502。处理任务被直接释放时，已登记的占位保留提交状态未知的归属。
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

## Scenario: AGY 账号级系统提示词位置

### 1. Scope / Trigger

- 修改 AGY 账号的 Messages 或 Gemini 系统提示词位置、进度提示、子代理提示、同形体组合、私有策略或相应采集来源时适用。独立系统段沿[同形体合同](../../orchestrator/backend/account-runtime-v3.md#scenario-agy账号系统文本同形体策略)。

### 2. Signatures

- `POST /admin/accounts`、`PUT /admin/accounts/{id}`、账号详情和列表使用 `client_system_prompt_policy`。AGY 的值为 `independent`、`user_reminder`、`ignore` 或 `native_with_extensions`。兼容旧管理字段 `agy_system_prompt_as_user_reminder: boolean`。同次保存同时传两个字段时，显式动作优先。第 10 版列的 0 对应独立系统段，1 对应用户提醒。忽略覆盖由第 18 版列独立保存。
- 第四档「保留客户端扩展上下文」使用四个可选布尔字段。按顺序分别为 `agy_keep_model_identity`（模型、型号和知识截止时间）、`agy_keep_git_attribution`（提交及 PR 署名）、`agy_keep_token_budget`（剩余令牌）、`agy_keep_builtin_claude_skills`（技能清单中的 `update-config`、`keybindings-help`、`claude-api` 三项内置辅助技能）。账号页在第四档下提供统一折叠入口。四项默认关闭，开启表示保留，省略时保留已存值。见[账号字段同步](settings-database.md#account-字段同步)。
- AGY 账号创建、局部更新及回读使用独立字段 `agy_progress_prompt`，取值为 `off`、`system` 或 `user_reminder`。创建缺省为 `off`，局部更新省略时保留已存选择。
- AGY 1.5.20 在省略客户端指令或选择 `ignore` 时使用原生 CLI 的默认提示段，按本次运行填充环境信息。工具声明沿用调用方工具；同形体设置只处理调用方提交的系统文本。
- `AgySubmission.system_prompt_policy` 的 `schema_version=1` 增加可选 `user_reminder_index`，为 `contents` 的非负下标。启用同形体仍由 `enabled` 表示。原生回执沿现有字段，用户提醒落点使用 `source="cortex_user_reminder"`。
- 私有绑定中的 `agy_progress_prompt_protocol=1` 表示发送镜像及已选内核支持可选字段 `system_prompt_policy.progress_prompt`。回执以 `progress_prompt` 记录请求选择，以 `progress_prompt_applied` 记录实际位置。两个字段使用相同枚举。
- 账号的 `agy_subagent_prompt` 复用 `off`、`system`、`user_reminder`。私有绑定声明 `agy_subagent_prompt_protocol=1` 时，发送信封携带 `system_prompt_policy.subagent_prompt`，回执携带 `subagent_prompt` 和 `subagent_prompt_applied`。旧绑定省略该扩展。

### 3. Contracts

- 账号管理页提供一个客户端系统提示词选择，默认独立系统段。同形体、GIF 和安全选项独立保存。网关按实际选中的 AGY 账号冻结设置。`POST /v1/messages` 和 Gemini 的 `generateContent`、`streamGenerateContent` 共用 `system_reminder_target`。非空系统文本选择首条有内容且无 `functionResponse` 的用户消息。Gemini 的默认用户角色只在私有发送副本的目标消息上补齐。策略索引由网关产生。
- 原生入口以换行合并系统文本，先执行现有 `transform_system`，再按可选索引追加一个 `<system-reminder>` 文本块。客户端系统词移入提醒后，基础系统段使用 `REMINDER_CONTEXT`。私有策略省略进度字段时，该动作沿用带进度指令的 `REMINDER_SYSTEM_INSTRUCTION`。字符映射只处理原系统文本。标签、固定英文指令和已有消息逐字保留。
- `system` 将固定进度指令追加到自定义系统段。`user_reminder` 复用已有提醒位置，或选择首条含正文或媒体且无工具结果的用户消息。已有提醒合并成一个文本块。采用原生默认系统段时可以选择用户提醒。
- 子代理指令与 Claude 账号使用同一文案。子代理和进度提示落点可以分别选择。两者落在同一位置时按进度、子代理的顺序以两个换行连接。客户端系统词选择用户提醒时作为同一提醒块的首段。原生默认系统词模式下，提示选在用户提醒才会应用。
- 子代理提示只作用于主对话。标题、建议、预热、压缩、额度探测和有有效 `x-claude-code-agent-id` 的子代理请求发送 `off`。已识别的额度探测按会话和模型派生独立键并标记为 `QuotaProbe`。V2 续问和工具回填沿用会话冻结的实际位置。
- SQLite 迁移 `gateway.agy-progress-prompt.23` 和 PostgreSQL 初始化增加同一枚举列。原 AGY 账号启用旧提醒且未开启忽略覆盖时迁移为 `system`，其余默认 `off`。重跑按已存在的列保留保存值。
- V1、V2 的忽略策略适用于 Messages 和 Gemini。网关保留用于识别工具回执的原历史，实际发送副本移除 `systemInstruction` 及转换时合入对话的系统角色文本。V2 发送器从受信私有头 `x-v3-agy-native-defaults: 1` 恢复忽略标记。同形体关闭时仍保留版本 `1` 的策略信封，供监督器回报 `cortex_native_default`。忽略动作要求客户端系统文本及替换计数都为零，网关兼容旧适配器的空 `cortex_custom_system` 回执。
- `native_with_extensions` 仅在实际绑定为 `agy_tui` 的 AGY V2 生效。V1 沿用原选择。新会话采用原厂默认系统段，省略整个 Messages 顶层 `system`（含自定义和追加指令）或 Gemini 顶层 `systemInstruction`。Gemini 的原用户内容保留。Messages 在合并前用 `TurnSystemContext` 标记消息级系统文本的来源和轮次，`preserve_client_extensions` 按原顺序用用户侧 `<system-reminder>` 替换该轮补充。Skill 名单、SessionStart 和当轮 UserPromptSubmit 保持原文，同形体转换只作用于客户端系统段。
- 筛选仅针对已识别的客户端模板。消息级系统文本只识别独立成段的模型说明和数字型 `<total_tokens>`。代码围栏内和 UserPromptSubmit 标记之后按原文处理。用户分片只检查完整独立的署名或令牌提醒，且在加入扩展前执行。保留项目规则、手动技能正文、工具声明、调用 ID、参数和回执。客户端主动压缩时按摘要后实际提供的扩展重新定位。AGY 压缩恢复见[监督器契约](../../orchestrator/backend/account-runtime-v3.md#scenario-agy-1520-v2-账号提示词和请求兼容)。
- `REMINDER_SYSTEM_INSTRUCTION` 为 `Use the provided context to answer the user's request. When working on multi-step tasks or calling tools, briefly share your progress and explain what you are doing and why. For strict-format requests such as JSON-only output, or auxiliary tasks such as compaction, summaries, titles, and classification, return only the requested output.`
- 领取和历史续轮依据投影前正文及原有工具签名、调用 ID 和结果定位。已建立的 V2 会话及待回填批次复用已冻结的进度模式。新会话读取当前账号选择。网关识别的压缩和 V2 识别的标题、建议等辅助请求使用关闭模式。同一 HTTP 的认证恢复复用冻结策略和发送投影。网关先核对策略回执再交付源帧。
- V2 监督器在原厂自动压缩越过上次提醒位置后，随下一条新用户消息补注同一提醒一次。冷导入时，未带 `user_reminder_index` 的账号短提醒随当前问题或工具续答提示提交。显式索引对应导入历史时沿用该位置。见[就绪检查点合同](../../orchestrator/backend/account-runtime-v3.md#scenario-agy-1520-v2-账号提示词和请求兼容)。
- 已绑定的 Gemini 会话请求提醒时，旧 V2 可能在注册前拒绝改变原 Agent 系统段。网关只采纳同账号、环境代次及尝试的 `agy_tui_system_prompt_session_changed`，并核对 V2 来源和适配摘要。该情况下可在原截止内向同绑定试用一次独立系统段，由原生端核对原摘要后接续。请求记录按成功尝试的实收回执标记 `cortex_custom_system`。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 独立系统段、同形体关闭且绑定缺少进度提示能力 | 私有信封省略策略扩展 |
| 系统文本为空或缺少普通用户内容 | 沿独立系统段，保留同形体开关语义 |
| 进度提示选择系统段且采用原生默认系统词，或选择提醒且缺少合适用户消息 | 回执记录 `progress_prompt_applied=off` |
| 当前账号不支持提交的动作，或更新字段类型无效 | 管理请求受控拒绝 |
| CC 账号提交第四档或三个 AGY 条目，或管理端直接写入内部覆盖位 | HTTP 400 |
| 第四档 Messages 末轮只有被关闭的自动提醒，筛选后末尾已无用户行 | 本地返回空内容、零用量的 `end_turn`，普通与 SSE 均为零次上游派发 |
| 私有索引畸形、越界或指向工具结果 | 原生组装前拒绝 |
| V2 发送器收到 `x-v3-agy-native-defaults: 1` | 沿原有私有信封提交原厂默认系统段，保留空系统词回执 |
| 运行组件缺少位置策略支持或回执不符 | 受控失败，公开响应不交付未经验证的源帧 |

### 5. Scenarios and Examples

- 两项开启时，`system = "ABC system"` 在用户消息追加 `<system-reminder>\nΑΒС ѕуѕtеm\n</system-reminder>`，独立系统段留下中性指令。仅启用位置时，同一标签承载 `ABC system` 原文。
- V2 工具等待期间关闭位置开关。原工具回填沿首轮实际策略，同一回填重读复用原终态。下一次新会话生成读取已关闭的账号值。
- 使用原生默认系统词时，选择 `user_reminder` 可在首条合适的用户内容加入进度提示。误选 `system` 时实际落点为 `off`，切换到用户提醒后在新会话生效。
- 已绑定的 Gemini V2 会话继续使用相同系统词时，可在核对原检查点后保留原 SID 和此前的独立系统段。系统词变化沿原生检查点内容校验返回错误，使用新会话标识提交明确的新请求。
- 直接对整个用户消息执行同形体替换会改变原输入。配套实现先转换独立系统文本，再将结果作为新文本块追加。
- 更新 `{"client_system_prompt_policy":"native_with_extensions","agy_keep_token_budget":true}` 后，令牌提醒随原轮投递。把 Skill 列表放到顶层 `system` 会使其被整体省略。客户端应把该列表放在消息级扩展里。

### 6. Tests Required

- 真实管理 HTTP、SQLite 和浏览器覆盖两个账号独立保存、旧账号默认关闭、非 AGY 约束、重新编辑与 390px 布局。迁移核对旧版本台账、重跑幂等与原数据。
- `verify_agy_native_loopback.py --system-reminder` 在断网容器核对四种组合的实际原生 TLS 体和回执来源。覆盖领取、历史续轮、历史兜底、待回填切换、签名及单次回填。
- 候选镜像同一用例使用 `--image <账号镜像> --installed-adapter --control-image <控制镜像> --system-reminder`。账号容器使用内置适配器、发送器和运行文件。网关取自同批控制镜像，验收报告记录两个镜像 ID。默认挂载源码的结果单独记录。
- `verify_agy_gemini.py` 覆盖两个账号的私有快照、首次冻结及认证恢复。Python 单测覆盖已存在提醒、工具历史、非法索引及快照读回。
- `gemini_reminder_targets_content_and_normalizes_only_the_wire_copy` 验证默认角色、内容选择、工具混排及发送副本。隔离回环经固定 V1 和 V2 核对 Gemini 普通及流式出站，验收提醒恰好一次、同形体只处理系统词、V2 旧 SID 冷热续接每次只投递一次，以及原工具策略和回填重读。
- 固定 V2 的隔离回环覆盖两个入口的普通及流式请求和同形体两种状态。`ignore` 时核对模型实收的原厂默认系统段、未进入实收正文的客户端系统词和零长度回执。工具等待期间修改账号设置后，原回填沿已冻结的策略交付一次。
- `agy_progress_prompt_migration_keeps_legacy_reminders` 核对旧模式迁移与重跑。账号页和固定候选回环核对开关独立保存、两个实际落点、原生默认系统词、辅助请求及修改配置后的原 ID 回填。
- `agy_subagent_prompt_only_reaches_supported_main_turns` 核对能力降级及主轮过滤。`test_agy_artifact` 覆盖双内核的提示组合、单一提醒块和 V2 续轮冻结。
- `verify_agy_accounts_api.py` 与 `verify_agy_accounts_ui.py` 核对三项默认关闭、局部更新与跨内核回读。`verify_agy_native_loopback.py --client-extensions` 核对四档系统来源、八种开关、Hook 示例、压缩及双入口，`--auto-compact` 核对旧工具回填只交付一次。

## Scenario: AGY 账号自动压缩阈值

### 1. Scope / Trigger

- 修改 AGY 账号的 `agy_auto_compact_override`、V2 私有信封阈值字段、绑定能力位 `agy_auto_compact_protocol`、1.5.20 V2 起进程环境或热进程复用判定时适用。V1 与已退役的 1.5.9 不支持该设置。

### 2. Signatures

- `POST /admin/accounts`、`PUT /admin/accounts/{id}`、账号详情和列表使用 `agy_auto_compact_override: string`。空串表示沿用 AGY 原厂阈值（新模型约 512K）。Claude 账号的管理响应不含该字段。
- `model::account::normalize_agy_auto_compact(value: &str) -> Option<String>`：去除首尾空白，`k`/`m` 统一大写；空串返回 `Some("")`，非法写法返回 `None`。错误文案常量为 `AGY_AUTO_COMPACT_INVALID`。
- SQLite 迁移 `gateway.agy-auto-compact.25` 与 PostgreSQL 初始化增加 `agy_auto_compact_override TEXT NOT NULL DEFAULT ''`，见 [迁移登记](settings-database.md)。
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

## Scenario: AGY V2 受管刷新与原工具轮缺失

### 1. Scope / Trigger

- 原生 CLI 运行中不重读凭据文件；令牌剩余不足约 5 分钟时自行向 `oauth2.googleapis.com/token` 刷新并写回文件。V2 业务副本只有访问令牌时，热续轮在旧代次临近到期后静默卡住。
- 监督器重启（发送器重启或强制切换内核）后，网关内存中的热工具轮仍指向已退出的原作业，回填一直收到 503，直到回执过期。

### 2. Signatures

- 内核：`credentials.MANAGED_REFRESH_TOKEN = 'flower-managed-refresh'`；`publish_access_document(home, snapshot, *, managed_refresh=False)`；`token_relay.TokenRelay(upstream: str|None, supply: Callable[[], dict|None])`，属性 `url`、`ca_file`、`served`，方法 `close()`；`interactive.MANAGED_REFRESH = True`，`Terminal(..., compact='', trust=None)`、`Conversation(..., relay=None)`、`run_turn(..., relay=None)`；`supervisor.validate_snapshot(snapshot, config)`。
- 监督器：`supervisor_ready` 声明 `tui_credential_relay`；工具等待事件声明 `native_tui_credential_relay: true`；提交信封可选 `credential_relay`（与 `credential_snapshot` 同结构）；`finish_tools` 对未登记的前一作业返回 `control_error` `code=previous_tool_turn_missing`。
- 网关：私有绑定 `agy_credential_relay_protocol: u32`；`PreparedTransport::agy_credential_relay() -> bool`；`AgySubmission.credential_relay: Option<AgyAccessSnapshot>`（`skip_serializing_if = "Option::is_none"`）；`send_agy(..., credential_relay: Option<AgyAccessSnapshot>)`；`AppError::AgyToolTurnMissing`；发送器私有头 `x-flower2api-agy-tool-turn-missing: 1`（随 503）；`ContinuationClaim::retire_missing_source()`。

### 3. Contracts

- 监督器启动时用 `openssl` 生成只含 `DNS:oauth2.googleapis.com`、`CA:FALSE` 的自签叶证书，私钥载入后立即删除；`ca_file` 为系统根证书加该叶证书。生成失败时 `relay=None`，原生进程沿用只读访问令牌，事件不声明能力。
- 支持时原生进程的 `HTTP(S)_PROXY`/`ALL_PROXY` 指向 `TokenRelay.url`，`SSL_CERT_FILE` 指向 `ca_file`，凭据文件 `refresh_token` 写占位值。`CONNECT oauth2.googleapis.com:443` 在本机终止 TLS：只接受 `POST /token`、`grant_type=refresh_token` 且刷新令牌等于占位值，以监督器持有的最新快照答复 `{access_token, expires_in, token_type}`；快照缺失或剩余不足 60 秒返回 400 `invalid_grant`。其余目标按账号代理类型转发：`http` 时去掉原生进程自带的代理认证、按账号代理的用户名密码补 `Proxy-Authorization: Basic` 后原样转发请求头；`socks5`/`socks5h` 时按域名经 SOCKS5（可带用户名密码）建立 `CONNECT` 隧道，非 `CONNECT` 返回 502；无账号代理时只直连 `CONNECT`。刷新请求永远不离开容器，真实刷新令牌不进入业务进程。
- `TokenRelay.refused_at`（单调时刻，初值 `None`）记录最近一次因快照缺失或剩余不足 60 秒拒绝刷新；`refused_since(moment) -> bool`。一个监督器只服务一个账号，拒绝原因对其全部原生进程成立，不按进程归属。
- 工具等待截止 `tool_wait_expires_at_ms = min(valid_until, now + TOOL_WAIT_SECONDS)`。协商受管刷新且 `original.parkable`（显式会话、Messages 历史且不含 WebSearch）时 `valid_until = max(原快照 expires_at, refresh_snapshot.expires_at)`，否则为原快照 `expires_at`；停放记录 `parked_tool.expires_at_ms` 复用同一值。原快照到期后，可停放轮由网关 `park_tui` 停放并按历史接续；不可停放轮的回填仍按原快照校验（`snapshot.validate` 返回 503），所以不得延长其截止，以免过期后继续占用物理工位。
- 监督器按 `(credential_generation, expires_at)` 保留最新快照：新作业取 `credential_snapshot`，热续轮取已校验的 `credential_relay`。热续轮仍以开出工具时的原快照核对归属，`credential_relay` 不改变 `credential_generation` 高水位。
- 编排器只在镜像标签 `vibebench.agy-credential-relay-protocol="1"`、V2 后端且已选内核清单含 `token_relay.py` 时写入能力位。网关只为热续轮（存在原 V2 快照）在同一准入内解析当前代次，失败只记警告、不阻断续轮；只有 `AgyOperation::Generate` 写入信封。发送器在监督器未声明 `tui_credential_relay` 时移除该字段。
- 网关收到 `AgyToolTurnMissing` 时，同一请求只处理一次：移除内存工具轮、将持久回执登记为 `source_closed`（`waiting` 转 `ready`），丢弃本次认领后重新解析续轮。显式 Messages 会话按 `closed_history` 走 `Continuation::History`，以完整历史接续；工具结果只作历史导入。其余 `tool_completion_failed`/`tool_completion_pending` 仍按 503 暂时不可用。旧网关只看到 503，行为不变。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 原生进程刷新、最新快照剩余至少 60 秒 | 本机 200，热进程换上新代次 |
| 刷新令牌不是占位值，或快照缺失、剩余不足 60 秒 | 本机 400 `invalid_grant`，不放行到真实端点 |
| `credential_relay` 属于其他账号或已过期 | 发送器信封校验失败；监督器 `credential_binding_mismatch`/`invalid_access_snapshot` |
| 受管刷新快照到期晚于原快照，工具轮可停放 | `tool_wait_expires_at_ms` 与停放 `expires_at_ms` 取较晚的到期 |
| 同上，但工具轮不可停放（无显式会话、Gemini 或含 WebSearch），或未协商受管刷新 | 仍取原快照到期 |
| 绑定未声明或监督器未声明能力 | 信封省略字段，行为与旧版一致 |
| 监督器未登记前一作业 | `previous_tool_turn_missing` → 发送器 503 加私有头 → 网关按持久回执历史接续 |
| 前一作业已在本监督器结束、正文或令牌不符 | `tool_completion_failed`，503 暂时不可用 |

### 5. Scenarios and Examples

- 正常：工具结果回填时原令牌剩余 4 分钟，网关解析到第 32 代并随热续轮下发；CLI 发起刷新得到第 32 代令牌，同进程继续出字。
- 边界：快照仍是原代次且剩余 4 分 50 秒，本机按原快照答复，原生进程每次请求前再刷新一次；到期前任何新作业或热续轮都会推进快照。
- 错误用法：把真实刷新令牌写进业务 HOME，或只改写凭据文件指望热进程重读。正确处理：只写占位值，并经本机端点代答。
- 错误用法：监督器重启后把 `tool_completion_failed` 当作原作业仍在、持续回 503。正确处理：用 `previous_tool_turn_missing` 区分“从未登记”，网关登记收口并按历史接续。

### 6. Tests Required

- `test_tui_missing_turn_and_managed_refresh_relay` 核对缺失作业的错误码、快照保留顺序、占位刷新令牌的写入与校验、刷新端点 200/400 分支、其余 `CONNECT` 的请求头原样转发、http 账号代理的认证改写、SOCKS5 用户名密码与域名连接及私钥与目录回收。`test_tui_auto_compact_override_starts_process_and_restarts_idle_session` 核对 `SSL_CERT_FILE` 与代理注入；`test_tui_resume_seed_waits_for_current_process_tools` 核对冷导入二次进程沿用信任根。
- Rust `agy_credential_relay_is_optional_and_bound_to_the_account`、`agy_submission_carries_the_relay_snapshot_only_when_negotiated`、`finish_tools_reports_a_missing_original_turn`、`missing_supervisor_turn_recovers_through_the_persisted_receipt`。
- `test_tui_missing_turn_and_managed_refresh_relay` 另核对 `refused_at` 只在缺少可用快照时写入、错误刷新令牌不计入，以及 `refused_since` 的时刻边界。`test_tui_releases_failed_session_and_keeps_submitted_prompt_guard` 核对可停放轮跟随新快照到期、不带 Messages 历史的不可停放轮与未协商受管刷新时保持原快照到期，停放记录与等待事件一致。
- `test_credential_relay_binding_requires_image_label_and_registered_kernel` 核对标签、V2 与 V1 三种组合。离线用真实 AGY 1.5.20 核对：启动时剩余不足 5 分钟经本机端点刷新、热进程换上新快照、无刷新请求到达合成 Google 端点。

## Scenario: AGY V2 一轮进行中识别 CLI 执行器错误

### 1. Scope / Trigger

- 修改 1.5.20 V2 内核候选 `interactive.py` 的等待循环、CLI 日志读取、执行器错误分类，或 `TokenRelay` 拒绝归因时适用。原厂 1.5.20 没有可挂钩的 HTTP 层，模型调用错误只写在本进程 `cli-*.log` 与终端错误卡里；不实时读取时，令牌、代理、连接与上游 4xx/5xx 会卡到 120 秒（新轮）或 240 秒（工具结果送达后）的首输出截止。

### 2. Signatures

- `interactive._executor_line(line: bytes, relay_refused=False) -> tuple[str, dict] | None`，类别为 `retrying`、`ignored`、`model_input`、`terminal`；第二项为受控诊断事实（`error_code`、可选 `provider_http_status`）。
- `interactive._ExecutorWatch(home, terminal, cursor, relay=None)`：`check(diagnostic)`、`progress()`、`cursor() -> tuple | None`（与 `_log_cursor` 同形）、`relay_refused() -> bool`。`Conversation.ask` 与 `resume_tools` 每轮新建并以 `_wait(..., watch=)` 传入；直接调用 `_wait` 不传时不做实时检测。
- `AttemptDiagnostics.failure(error, cursor=None, *, relay_refused=False)` 与实时检测共用 `_executor_line`。
- 常量：`LIVE_ERROR_POLL_SECONDS=0.5`、`EXECUTOR_SETTLE_SECONDS=3`、`EXECUTOR_BUSY_SECONDS=30`、`LOG_READ_BYTES=1 MiB`、`LOG_LINE_BYTES=64 KiB`、`CLI_ERROR_LOG_MAX_BYTES=8192`、`VALIDATION_URL_MAX_BYTES=2048`。
- 受控诊断码新增 `managed_credential_unavailable`、`account_verification_required`、`account_ineligible`（均不附 HTTP 状态），并在 `AgyTuiDiagnostic` 中新增 `cli_error_log`（原厂失败多行日志原文，按 8192 字节 UTF-8 边界截断）与 `validation_url`（`https://accounts.google.com/` 完整验证链接，上限 2048 字节）；网关 `diagnostics/agy.rs` 白名单与 `RequestDiagnostics.vue` 展示同步。

### 3. Contracts

- 日志行分类：`run.go ... Run: attempt N failed (...), retrying in ...` 为 `retrying`（429 记 `provider_rate_limit`/429），原厂仍在重试；`input_loop.go ... SendUserMessage failed: <源>` 中，含 `context canceled` 为 `ignored`，含 `Verify your account to continue` / `VALIDATION_REQUIRED` / `verify your account in your browser` 归为 `account_verification_required`，`Eligibility check failed` 带连接、代理、超时、DNS、TLS 或服务端暂时故障证据时优先归入对应传输错误，剩余 `Eligibility check failed` / `Account ineligible` 归为 `account_ineligible`，其余归为 `cli_execution_error`；`errorreport.go ... agent executor error: generating and executing: <源>` 中，源含 `context canceled` 或 `model output error:` 为 `ignored`（分别由取消回执与原生档案收口）；`Error 400, ...` 或 `transport error (InvalidArgument, HTTP 400)` 为 `model_input`；其余为 `terminal`。终态码按 `Post "https://(daily-)cloudcode-pa..."` 的传输标记（令牌过期、DNS、TLS、代理、连接、IO 超时）、`Error NNN, Message: ..., Status: X` 或 1.5.20 实际写出的 `transport error (<驼峰状态名>, HTTP NNN): ...`（驼峰转大写下划线后核对 `PROVIDER_FAILURES`）归类；未列举的终态行（如 `invalid_grant`）诊断兜底为 `cli_execution_error`。本轮开始后 `TokenRelay` 拒绝过刷新且源含 `oauth2:` 时归为 `managed_credential_unavailable`。`conversation title generation ...` 等非执行器行不参与。
- 原厂错误日志与验证链接归集：`_ExecutorWatch` 与 `AttemptDiagnostics.failure` 按 glog 记录头和 `Caught panic:` 聚合多行记录，将触发失败的主记录及同轮去重后的额外错误（如 `http_helpers.go` 403 JSON、`server_oauth.go`、`Caught panic:`，过滤冷启动无害噪音）拼入 `cli_error_log`，并独立提取最新一条 `https://accounts.google.com/...` 至 `validation_url`（验证/权限类报错若本轮片段不含链接，兜底从同进程日志尾部提取）。未列入白名单的任意字段（如 `log`）仍在网关侧丢弃。
- `TokenRelay` 在 HTTP 代理上对纯 `CONNECT www.googleapis.com:443` 的 502、503、504、空响应或建连异常补一次握手。模型端点和已带隧道数据的请求保持单次转发。
- 旧 V2 上报 `account_ineligible` 时，网关 `tui_error_code(report)` 只检查 `cli_error_log` 第一行的 `SendUserMessage failed` 主因。仅在匹配 `Eligibility check failed: Get "https://www.googleapis.com/oauth2/v2/userinfo": ...` 时归为代理或连接错误。请求诊断、首个失败事件与作业收尾共用此判断。
- AGY 账号验证/资格拦截自动暂停：网关 `gemini.rs` 收到经环境、尝试、适配修订与当前凭据代次核验的 `account_verification_required`、`account_ineligible` 或带 `https://accounts.google.com/` 验证链接的 403 `provider_permission` 时，按当前活跃状态与 `account_credential_states.generation` 条件停用账号（`status=disabled` 并写入中文 `disable_reason`），防止继续派发流量且避免旧事件覆盖重授权或人工停用；人工完成验证后在账号页启用即可清除 `disable_reason` 恢复。
- 只读本轮：提交时记录可见的旧 `Error ID` 行与已有日志文件名。有坐标时从坐标偏移读同一文件（设备与 inode 一致）；提交时无日志或之后出现更新的新文件名（同 HOME 新进程）时，从新文件开头读。每次至多读 1 MiB，只处理以换行结束的完整行；超长残行跳到下一行。文件被替换、截短或读失败时本轮停用实时检测，沿原截止收口。
- 判定：`terminal` 在终端已出现新 `Error ID` 的 `⚠ agent executor error:` 错误卡且回到空编辑区时立即结束；否则等 3 秒宽限，宽限到期时终端仍显示 `esc to cancel` 则最多等到 30 秒。`model_input` 宽限内由原 `_model_input_error` 以错误卡核对并抛 `ModelInputError`（保留公开 400 与字段），到期无卡才按执行器错误结束。宽限内投影了新正文或 `tool_start`、或读到 `retrying` 行时撤销待定错误。结束时以 `agy_tui_native_error` 走原失败收口，可核验的上游状态经原 `upstream_error` 投影。
- 400 错误卡与执行器日志的检测都不依赖本轮用户步是否已写入原生档案（`owner`）。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 上游 401/403/5xx 终态行，原厂回到编辑区 | 数秒内 `agy_tui_native_error`，诊断为对应 `provider_*` 码与状态，网关返回供应商错误 |
| 用户信息 CONNECT 持续返回 503 | `model_proxy_error`，`provider_http_status` 缺省，本轮模型提交为零，账号保持启用 |
| 本机刷新端点拒绝后原厂写下 `oauth2:` 终态行 | 数秒内结束，诊断 `managed_credential_unavailable` |
| 未列举的执行器终态行 | 宽限后结束，诊断 `cli_execution_error` |
| 400 日志先于错误卡 | 等错误卡，按原 `ModelInputError` 收口；无卡时宽限后按执行器错误结束，不投影公开 400 |
| 只有 `retrying` 行、宽限内出现新输出、模型慢但最终出字 | 不提前结束 |
| 提交前已存在的错误行或错误卡、其他进程旧日志的后续追加 | 不触发 |
| 日志被替换、截短或读失败 | 本轮停用实时检测，沿原截止 |

### 5. Scenarios and Examples

- 正常：工具结果送达后上游返回 401，原厂写下 `agent executor error: generating and executing: transport error (Unauthenticated, HTTP 401): ...` 并显示错误卡，公开请求约 4 秒返回 401，不再等 240 秒。
- 边界：首次 503/429 只写 `retrying` 行时实时检测不介入，原有逻辑照旧收口；原厂重试成功则正常出字。
- 错误用法：只按 `Error NNN, Message:` 格式识别上游状态，1.5.20 实际的 `transport error (..., HTTP NNN)` 全部落成兜底码。正确处理：两种格式都按 `PROVIDER_FAILURES` 核对状态名。
- 用户信息握手首次返回 503，第二次成功后同一用户轮只提交一次。若仅附加行出现该故障，资格拒绝仍按第一条主因处理。
- 错误用法：读到 400 执行器行就立即失败，丢掉错误卡携带的公开字段。正确处理：宽限内等错误卡走 `ModelInputError`。

### 6. Tests Required

- `test_tui_live_cli_log_ends_abandoned_turns`：分类（重试、各传输标记、两种上游格式、400、`invalid_grant`、未知终态、取消与无输出、非执行器行）；错误卡立即结束、无卡宽限、新输出撤销、生成中延长；400 先日志后卡与仅日志；无日志坐标与换进程新日志；relay 拒绝归因与超时路径归因；残行、超长行、文件替换；`_wait` 无 `owner` 时仍识别。
- `verify_agy_native_loopback.py --executor-errors` 用真实 AGY 1.5.20 核对 401 非流式与流式快速失败、relay 拒绝刷新、20 秒慢模型正常完成、首次 503/429 只写重试行时不介入。
- `verify_agy_native_loopback.py --executor-errors` 同时验证首次握手失败后只提交一次用户轮、持续失败时账号保持启用、线路恢复后原账号接单。
- Rust `tui_diagnostic_keeps_managed_credential_code_without_status`、`userinfo_transport_failure_is_not_an_account_rejection` 和 `agy_verification_and_ineligible_diagnostics_auto_disable_current_generation_only` 覆盖受控诊断、旧版首报与终态、明确限制和旧代次。

## Scenario: 反重力工具续轮与开流失败边界

### 1. Scope / Trigger

- 修改反重力运行环境续轮设置、工具批次接续、Claude Code 后台摘要、Messages 侧路查询或 AGY 的公开响应首帧时适用。账号准入、工具等待和原生模型约束沿[账号环境共同合同](../../orchestrator/backend/account-runtime-v3.md#scenario-agy账号运行环境与gemini业务接入)。

### 2. Signatures

- 管理 GET 和 POST `/runtime/api/environments/{environment_id}/agy-tool-continuation`。POST 接受 `{"expected_generation":0,"expected_revision":0,"mode":"claim_with_history"}`。返回 `mode`、`revision`、`generation` 和 `supported`。环境代次由实际管理目录提供。版本 `0` 表示缺省记录。
- 内部传输绑定可携带 `agy_tool_continuation_mode` 与 `agy_tool_continuation_protocol`。包含历史的策略要求协议 `1`。`job_finalized.history_closed` 可包含 `{request_id,generation,request_seq}`，其中 `generation` 是原工作进程代次。
- 回填重读诊断的 `replay_of_request_id` 关联原 HTTP 根。`replay_of_attempt_id` 关联已进入发送边界的尝试。`replay_submission_state` 取 `preparing`、`sending` 或 `model_observed`。历史记录可省略新增字段。
- `ToolReplay::is_closing(now: Instant) -> bool` 读取仍待终态的响应是否进入收口。`text_history_replay` 接收当前请求的 `deadline: Instant`，与 `continuation` 共用有界收口预算。
- AGY TUI V2 的 `native_event.event` 可发送 `{"type":"tool_start","native_cascade_id":"<UUID>","worker_id":"<UUID>","call":{"id":"<原 ID>","name":"<公开工具名>"}}`。外层保留原环境、凭据代次、适配修订、账号与尝试标识。
- AGY TUI V2 原 RPC 交付回填后，续答的 `native_event.event` 使用 `{"type":"tool_results_delivered","previous_request_id":"<原工具尝试 UUID>"}`，沿用同一受信私有信封。已保存可恢复历史的退出回执以 `job_finalized.tool_history_ready=true` 声明能力。
- AGY TUI V2 以 `native_tui_tool_can_park: true` 声明普通工具可停放。具备能力的批次可用 `finish_tools` 发送 `{"tuiPark":true}`，并等待 `job_finalized.history_closed` 中匹配的 `request_id`、`native_cascade_id` 和 `worker_id`。`AgySubmission.tui_tool_followup: true` 标识 V2 独立追问，默认以本地已关闭会话的历史为依据。
- `POST /v1/messages` 接受单值 `x-claude-code-request-class` 的 `auxiliary` 或 `side_reply`。未命中预热分类且缺少 `x-claude-code-agent-id` 和工具结果时，`agy_messages_session` 赋予 `MessagesAuxiliary::SideQuery`。
- AGY TUI V2 可在已核验的工具等待终态中发送 `native_event.event.native_tui_tool_text_followup: true`。网关继续用 `finish_tools` 发送完整 `contents`，消费结果和追加文字的身份共用本次续轮回执。
- 网关与已鉴权发送器之间的 `x-v3-agy-tui-tool-history-verified: 1` 表示原工具结果与持久回执正文匹配，并有真实新增的 Messages 用户输入。此头要求 `tui_tool_followup=true`、Messages 历史和显式会话。V2 监督器以 `supervisor_ready.tui_tool_history_recovery=true` 声明能力，发送器再传入 `tui_tool_history_verified=true`。
- 网关迁移 `gateway.agy-tool-input.28` 在 SQLite 和 PostgreSQL 建立 `agy_tool_input_proofs(batch_key, attempt_id, part_count, input_digest)`。主键为批次和本次尝试，父回执过期删除时级联清理。保留 `agy_tool_receipts` 原十五列。部分唯一索引 `idx_agy_tool_followup_request` 仅覆盖 `call_key` 以 `tui:` 开头的追问别名，跨网关竞争同一请求时只允许一个发送者。
- 网关只在独立历史生成时发送 `AgySubmission.tui_history_fork: true`。认领带 `independent_history`（含原热轮缺失改走历史）时，`ContinuationClaim::tui_tool_followup()` 与 `tui_tool_history_verified()` 返回假，首次提交与重发都不再同时声明原会话追问，避免发送器以 400 拒绝、网关投影为 503。发送器在鉴权后核对 V2 Generate、显式 Messages 会话，以及原工具交接和旧追问标记均为空，再按 `supervisor_ready.tui_history_fork=true` 转交同名私有布尔值。新信封通过网关、账号发送器和内核配套发布。
- 已跟踪写入边界的 V2 候选可在私有 `rejected` 上附 `before_send=true` 和 `credential_generation`。此事实针对同一次尝试。网关可在早期工作进程与采集进度之后凭它归还原回执。

### 3. Contracts

- 中央管理面按逻辑环境原子保存策略。本机与远端共用同一配置源。缺省为 `claim`，另外支持 `history` 与 `claim_with_history`。能力取当前发送镜像和选中内核的声明。派发时冻结选择，已交付工具批次按自己的选择接续。
- 历史续轮在完整工具批次交付后触发原生取消。用同账号、环境与工作进程归属核验原作业的实际退出证明，再导入原前缀、真实调用 ID、签名与完整结果。已有显式会话标识时按原值校验。领取优先仅在旧轮退出已确认且真实结果尚未向旧轮派发时允许历史兜底。两条路径共用一次提交权与正文重读记录。有原生 WebSearch 回调绑定的批次使用领取。
- 已鉴权的 AGY Messages 请求匹配 Claude Code 固定后台摘要模板、可选 `Previous:` 行和完整工具配对时，本地生成 3–5 词状态。匹配在合入当轮系统补充文本之前进行。原工具归属与发送许可由真实回填持有。普通追加文字继续走生成路径。
- 无显式用途的 Messages 在转换后恰有一条 `contents`，`tools` 缺省或为空，且无 `functionResponse`、工具认领或历史续轮时，网关按令牌查询等待回填的 `ToolTurn`。请求的执行键可命中原轮的执行键，也可命中原轮压缩及子代理派生前的基础公开键。新子代理以自身派生键入场，保持独立会话粘性。工具回填继续按原执行作用域认领。
- 未认领且仍在截止时间内的工具轮在活跃时授予侧路分类资格。V2 `History` 原轮物理关闭后，按可信原生停放证明关联批次回执，仅在回执处于待领用阶段时继续授予资格。普通 `Claim` 物理关闭即退出判定。本地历史认领占用原轮，已知未发送可归还认领。原轮消费后释放内存条目，共享账本上的跨网关发送权也会结束等待。到期后原轮退出判定。
- 命中等待工具轮的请求归为 `SideQuery`。诊断保留公开会话 ID。选号键为空，按普通准入选择空闲账号。发送时省略 `client_session`，账号进度和子代理提示取 `off`。
- 首块有效内容、完整工具批次、明确成功终态或经过核验的 Messages 送达事件可以开流。用量和元数据先累计。原生接收先结束且源终态缺失时，在原预算内等待同一次控制结果。诊断分别记录 `native_receive_ended`、`native_source_terminal`、`observed_control_http_status` 与可选 `control_error_detail`。`tool_continuation_mode`、`tool_continuation_path` 和 `tool_continuation_reason` 分别记录配置、实际路径及原因。
- 流式 Messages 在系统文本策略确认后核对首个 `tool_start` 的全部归属及非空调用身份。有效事件可以开流，并记录 `first_output_ms`。先发同一索引的 `content_block_start`，其中 `input={}`。完整批次到达后先核对首调用 ID、名称及原执行归属，再登记回填并补参数和结束帧。重读为 Gemini 或非流式 Messages 时只投递完整内容。
- 1.5.9 的历史观察器按调用 goroutine 的 `g.goid` 关联 Receive，按 Scanner 的 `g.parentGoid` 和同一活动作业关联原始帧。历史映像中的槽为 `0x98` 和 `0x118`。主调用 STOP 并收到 EOF 后，与主根独立的原生调用沿各自 `call_id` 隔离。现役 1.5.20 V1 只使用它本批的观察器及配套。
- SQLite 的 gateway.agy-tool-receipts.11 和 PostgreSQL 初始化持久登记工具批次。记录正文、调用、签名和会话摘要，以及账号、尝试归属、阶段和恢复额度。正文和成功响应帧只走有界内存。重读权限仍按令牌、账号及会话核对。严格身份优先，省略 ID 时仅用唯一的前缀与参数别名。调用 ID 完整时，严格身份和形状只取前缀、工具名称及 ID，不含参数：Claude Code 回写历史会补全工具声明的默认参数（如 Edit 的 `replace_all=false`）。`BatchKey` 同时保留升级前含参数的旧身份，`find` 把旧主键视为严格命中，`continuation` 以 `adopt_legacy` 改用旧身份核对、分支和派生后继键；旧回执落在其他作用域时按历史资料独立生成。认领原工具轮时按 ID 和名称匹配。V2 内核在工具等待事件上声明 `native_tui_tool_client_args=true` 时，网关交付客户端表示，监督器 `_native_model_turn` 只在核对时按原 ID 与名称还原参数（热续与停放冷回填相同），公开历史保持客户端表示；未声明的内核由 `runtime_tool_contents` 把被改动的参数还原为原生参数后再交付。缺 ID 的批次仍比较参数。
- 准备中的续轮使用进程内位置，同正文重读附着到该位置。选号冲突和准备取消同步释放该位置，并归还仍可用的旧快照。数据库在原生外发前比较原阶段及尝试所有者。首次历史在这一步才绑定选中的账号。选定 sender 的实际预算约束会话认领、RPM 等待和发送边界。
- 显式 Messages 的 V2 原工具批次在热续和历史认领时都保留 `SubmittedToolInput`。发送权、分片数和 SHA-256 摘要同事务落盘。发送前撤回时恢复原尝试及其证明。批次键绑定前文，摘要覆盖模型调用轮、完整结果和按原顺序扁平化的用户分片。转换器标明的 `TurnSystemContext`、独立 `<system-reminder>`、空白和固定断流提示均不计作工具轮后的新问题。
- `tui_followup_key` 在选号前计算应用、忽略、八种扩展开关组合的身份，并兼容旧原文键。先按原令牌、会话和允许账号定位在途或已成功的响应。准备期的并发读者等到实际发送，准备撤销后重新定位。父回执晚到的终态、切号及策略变化均须保留既有追问归属。
- 第四档将工具归属证明和独立追问的去重分开。追问身份包含掩码、实际保留的消息级扩展和用户提醒及其位置。跨策略并发的 `tui:` 调用别名同时取应用系统词和三项全开时的摘要，防止旧键丢失有效提醒。选定账号后按本次生效的组合取得发送权，同事务保存扩展选项。重启和换号后按首次派发的身份重读。
- 第四档首次导入保留原工具键核对归属，按已选 V2 账号的有效输入登记正文摘要。跨会话或编辑历史形成的独立分支另用 `BatchKey::extension_fork` 查找和登记，沿用权限与收口检查。仅更改被省略的顶层系统词复用同一次派发。独立扩展历史的成功回执先于对外响应结束，避免紧接着改变 Hook 的追问误判在途。
- 追问身份绑定原工具批次、本次前文、用户输入及生效选项。按调用 ID 找回原批次时仍区分客户端改写过的前文。1.5.20 对数值型 `temperature`、`topP`、`topK` 和 `maxOutputTokens` 使用原厂默认值。重读键保留工具目录、工具选择、停止序列及生效系统词。派发副本按选定账号处理 `systemInstruction` 和 `TurnSystemContext`。
- 原三档只在重读身份中移除系统文本尾部独立成行的 `<system-reminder>` 和数字型 `<total_tokens>`。系统指令正文、正文中的标签引用及顺序仍保留。新系统指令、工具目录和停止序列会改变有效输入。相同用户输入已有失联的尝试时先核对原归属。
- 重启后按批次和尝试查输入证明。原工具来源关闭只说明原进程退出。对 `sending` 和 `failed`，同会话按调用 ID 别名找回也要核对原结果及既有输入。升级前只有全文摘要时，从最后一项工具结果起逐块核对旧正文。送达未知且无法还原旧输入时保留 409。
- V2 的 `retry` 已确认本次物理收口和历史可恢复。已有证明时，仅更新元数据沿原批次比较并认领，改写结果不予重投。老版本缺少证明时，严格批次和完整工具配对核对通过后，可用同一发送权独立导入当前历史。恢复后的旧版请求与更新元数据的请求共享成功响应。`orphaned` 按原有已收口规则恢复。
- 重读已恢复的在途请求时，更新前后的元数据均等待同一收口结果。已确认收口的独立追问可切到令牌允许的备用账号。本次派发按原尝试原子转交归属，提交前撤回还原原账号和正文。原尝试或接手账号选择忽略系统词时，派发和重读均沿忽略后的有效输入。
- 已受理续轮保留实际 sender 生成截止，客户端断开后仍可读取原生成。响应帧在该截止回收，轻量回执有独立的工具等待窗口。只有实际 `model_start` 才标记 `model_observed`。在途的同文请求订阅同一次输出。原尝试失败后，新请求不重放部分正文及用量，确认收口后按新尝试独立生成并记录实际用量。
- V2 流式 Messages 核对工具结果送达事件的原工具尝试、当前续答尝试、账号、环境、凭据代次和适配修订。核验送达后用 SSE `ping` 开流，非长流等待首个有效帧时每 45 秒发送 `ping`。`message_start`、用量和 `first_output_ms` 由实际模型输出产生。送达缺少确认时保留从请求开始计的 120 秒首输出截止；核验送达后将首个真实输出（有效正文/思考或 `tool_start`）截止收紧为不超过总生成截止的 240 秒窗口，超时后主动取消原作业并等待物理收口结算为 `retry`、终结 `ToolReplay`；收到首个真实输出后清除该截止并按已协商的生成截止运行（长流为 1800 秒，否则为 240 秒）。同令牌、会话和回填身份的重试订阅原作业及其有界响应缓存。
- V2 长流：编排只在账号镜像标签 `vibebench.agy-tui-stream-seconds="1800"` 且已选内核含 `agy_runtime/tui_stream.py` 时下发私有绑定 `agy_tui_stream_seconds=1800`（`AGY_TUI_STREAM_SECONDS`）。`PreparedTransport::agy_tui_long_stream(streaming)` 要求已选 V2、公开 SSE 及该字段，此时 `agy_generation_budget(true)` 为 1800 秒；非流式、旧镜像或旧内核沿 240 秒。发送器对投影文本请求在模块根含 `tui_stream.py` 时使用 1800 秒。长流的公开 SSE 由 `gemini/keepalive.rs` 包装：开流 60 秒后静默每 15 秒写 `: flower2api keepalive`，`message_start` 之后每 60 秒其中一次改写为 `event: ping`，替代送达后每 45 秒的进度 `ping`。保活只写入公开响应体，不进入重读帧与用量。
- V2 热续轮使用开出工具时同一作业冻结且有效的 `AgyAccessSnapshot`。凭据高水位约束新作业。登记前的可信代次拒绝可以按同账号有效凭据修正一次，提交状态未知时继续保留原回执。
- 原批次声明追加文字能力，原凭据仍有效且本轮只有完整回填后的普通用户文字时，V2 领取原工具轮继续在同一进程内生成。网关核对本轮沿用原系统段且没有新增的已启用系统补充文本。纯回填和重复领取沿原回执合同。
- 追加图片、已启用的系统补充、系统段变化、固定重写或旧内核缺少追加文字能力时，具备停放许可的 V2 工具批次先停放。网关确认原作业实际关闭并持久化停放作用域后，V2 从历史接续。凭据失效时同一停放入口使用当前同账号有效快照。
- V2 为含 `Agent` 或 `WebFetch` 的 Messages 批次在 worker 满载且批次没有 `WebSearch` 时提供 `native_tui_tool_parkable: true`。网关在有显式会话且无关联搜索时发起主动停放。仍有空闲 worker 的账号可保持原热工具轮，原生子代理的单项 `SubagentHandback` 沿既有停放规则。
- V2 到期后，未交付有效响应且未登记新工具批次时，凭原作业的匹配退出回执和 `tool_history_ready=true` 登记一次历史恢复。旧首输出截止后的取消和总生成到期各自核对终态。候选按完整工具历史摘要校验，已送达的结果从历史导入。
- 同一账号、环境代次及实际尝试的可信 job_finalized 确认关闭后，暂时性失败、超时或取消可以原样历史恢复。V2（`tui:` 作用域）对齐 CC V2 分支，不设次数上限，同一时间只有一个分支；V1 和 Gemini 恢复一次。维护取消适用同一证明。原工具结果只导入历史。明确未发送时恢复原阶段和额度。已登记的重复请求、送达未知以及不匹配的环境回执保留实际发送保护。原样重试及追加固定 Claude Code 断流提示的请求共用额度。实际派发时保留新请求中的提示。恢复会产生实际模型用量。
- V2 工具失败先结算回执。可接回原作业或重读同正文的有效响应时优先复用。`continuation` 按 Messages 转换记录的区间跳过拼入用户轮的系统文本，再识别回填后的新增输入。实际续轮仍可根据这些系统文本决定停放原作业。固定断流提示仍按去除该提示后的正文身份认领。
- 原轮无法接回时，显式 Messages 会话可用当前合法历史打开独立工作区。已知原工具组时核对原令牌、会话、账号、调用 ID、名称和签名。合法压缩历史仍可随新执行导入。压缩等派生作用域原样保留被中断的旧工具对时，回执只按调用 ID 别名命中同令牌、其他作用域的原批次（严格身份因前缀改写而不同），这组调用和结果按已执行的历史资料处理：无论是否追加新输入，都以 `BatchKey::history_fork` 在本次作用域按完整历史独立生成；原回执、原作业及其响应缓存保持原作用域和阶段。前缀未改写的原样历史发到其他会话、或其他令牌携带同一调用 ID 时，仍按原归属返回 `AGY_TOOL_RESULT_MISMATCH`。原工具源已关闭且回执失败后，完整合法工具历史和明确新增指令可携带本次合法工具目录独立生成。已占用的原作业保留自己的回执，新执行按账号正常准入。
- V2 Messages 的完整纯回填与原批次精确匹配时，可等待同一原作业停放的持久证明。原发送器已确认普通工具作业收口时，内存与账本间的 `waiting` 可按同一来源结算为 `ready`。原回填尚未提交时，历史续轮沿原 `tui:` 作用域及发送权认领。原工具源已可信关闭、同次 V2 预检因原工作区占用或缺少冷回填依据拒绝时，可沿同一认领权改用独立工作区。
- V2 的 Messages 与 Gemini 工具回执使用同一降级合同。已授权且配对自洽的完整历史可以独立导入。监督器在发送前报告旧历史、调用组、工具结果、取消记录、系统文本、提醒位置或模型档位失配时，沿已取得的单次发送权使用本次客户端历史启动独立工作区。旧热回填控制拒绝也适用。带显式会话且无工具回填的 Gemini 多轮历史收到受信的发送前热失配时，也可整段导入独立工作区。已有模型写入或提交事实待核对时沿在途重读或返回 409／503。
- V2 热续保留调用 ID、名称及参数原值的核对。整值浮点、对象键序及已知传输修饰等价时保持热续。同 ID、同名的默认字段补齐沿原回填兼容合同处理。已发参数键的值真实变化时使用本次完整历史独立执行。
- V2 原厂执行期对账、控制请求及响应帧解析失败对外使用可重试的 502／503。请求字段或工具配对自身非法、越权及媒体格式与硬容量限制继续对应现有公开输入错误。媒体能力缺少观测返回 503。
- 原组独立历史在首次发送权认领前优先核对原账号。在原账号停接、目标模型组额度耗尽、达到用量上限、局部准入排队受阻（且整体请求未到期）、环境准备失败或同代发送器不可达时，沿当前令牌权限、模型能力和正常容量选用其他 V2 账号；无备选账号时保留原失败原因（如 429）。发送器状态核对环境、代次和实际 V2 后端。原组回执继续从原尝试收尾。首次独立回执及之后的新工具登记于实际发送账号。
- AGY Messages 子代理在令牌及公开会话内按有效单值 `x-claude-code-agent-id` 派生执行键。选号、工具回填、响应重读与监督器使用此键。请求诊断继续记录原始会话。具备官方客户端形态及同一会话归属的压缩辅助请求可以独立执行。同一归属下的 Claude Code 额度探测（非流式、`max_tokens=1`、未声明工具，与 Claude 路径的探测形态一致）不使用主会话键，改用 `RequestSession::agy_quota_probe` 按会话和公开模型派生的执行键，同类探测之间仍可接续。主窗口归属只看公开会话，不以 `x-anthropic-billing-header` 标记判断；渠道删除该标记不改变执行键、工具回执作用域和原生会话。
- 显式 Messages 会话携带完整历史和新的纯文字追问时，V2 在提交前按令牌、模型、执行会话和规范化正文登记。同文重发读取在途输出或仍有缓存的成功回复。历史、系统段或模型档位失配的受信发送前拒绝可以沿同一领取权分叉。前一次执行失败、响应已回收或网关重启后不可接回时，同文重发以 `BatchKey::text_history_after(previous_attempt)` 在同一前缀上认领后继执行，后继回执的 `source_id` 指向前一次尝试，并发同文得到同一后继键并共享派发。后继执行遇到原工作区的同文未决、超时或已取消轮时，凭本次完整历史转到独立工作区。后续新问题凭完整历史区分。
- 独立执行使用令牌、公开会话和完整正文摘要认领，数据库在派发前按精确键登记。同一正文的并发重发共享在途或可重读回复。对应原响应不可重读且可用的原生恢复已结束时，后续 HTTP 可使用已成功但字节过期的回执或已收口的 `orphaned` 回执取得新尝试。旧版已关闭且缺少工具源的普通作用域失败回执也适用。后继记录以原尝试身份指向上一回执，原状态及晚到终态仍按各自所有者更新。
- `orphaned` 用于显式 V2 Messages 的完整工具历史。已送达结果的热续轮和冷历史续轮均可在可信物理退出及可恢复历史成立时登记，适用临时故障、超时和维护取消。真实输入拒绝及已交付新工具继续保护原回执。原作业收口后同正文重试不重放中断片段，立即沿回执认领独立分支生成完整回答。从 `orphaned` 认领的分支标记 `recovered`，再次中断收口后仍可继续认领下一分支。旧版冷历史沿可核对的原收口证据处理。
- 维护切换释放原生工具归属和活动许可。中断的帧随原截止回收，不供新请求重读。已恢复成功的同文回执在响应到期或网关重启时返回 410，发送权保持已耗用。
- 公开模型目录报告现役请求版本 `1.5.20`。发送器在新作业分派前拒绝 1.5.9 配置，并保留原尝试、状态、取消和旧批次收口的身份核对。
- 发送前拒绝按同尝试、账号及环境核对。已发布早期进度的 V2 作业还要求受信候选的 `before_send` 和同一凭据代次。收到模型输入进展后的发送状态沿原回执保护。旧发送器对新信封的 422 和旧内核的已知能力拒绝释放本次未派发的许可。V1 和 Gemini 沿原有恢复额度与错误投影。
- 恢复后的普通 Messages 续轮仅在前文匹配当前检查点时，按完整请求身份识别字面相同的新问题。缺少当前前文的请求仍核对原文字回执，并核对已登记的完整请求身份。受信的发送前追问拒绝归还新轮预留，原轮继续由原回执控制。
- 活跃 Gemini Claim 接受合法回填的旧式占位签名，并用原生签名组装已核对的历史。Messages 和历史路径核对签名。恢复使用仍可用的受信快照或经过校验的客户端记录。可选恢复快照使用独立的 64 MiB 预算，最长保留到生成截止加 25 秒收口和 240 秒恢复窗口。待回填工具轮保持自己的预算。
- `GeminiOutput` 将初始首输出截止、工具送达后的重置以及有效首帧后的清空同步给 `ToolReplay`。未终结的重放在首输出截止、生成截止或 `drive` 显式标记取消时进入收口。公开请求可先收到 `first_output_timeout`，同文重试在截止当刻即能看到该状态。
- 文本历史、原工具回执及独立历史分支命中正在收口的重放时，等待至本次请求截止与 `now + AGY_JOB_CLOSE_LIMIT`（25 秒）中较早的时刻。原响应终态到达后重读持久回执，按确认结果共享新派发或认领后继执行。等待到期且仍未终结时返回 `AgyToolReplayUnavailable`，保留原作业的独占发送权。
- 成功响应先发布完整终态，再写持久成功记录。写入异常进入诊断，进程内完整响应继续可重读。
- 缺少可信关闭或当前历史不足以独立执行时，工具回执继续按原合同返回可识别的错误和原请求。V1 和 Gemini 的成功响应字节到期继续返回 410。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 设置代次或版本过期，或内核缺少所选模式的能力 | 管理 POST 返回 409 |
| 工具回填越出原令牌、会话或获准账号范围 | 400，零新增模型提交 |
| 完整合法工具历史遇到受信发送前热状态失配 | 独立工作区执行，同一在途提交共享原回复或返回可重试冲突 |
| 原厂工具计划与执行回执在强归属或实参上无法对账 | 502／503，按实际提交状态保留回执 |
| 带 ID 的回填只因客户端补全默认参数与原调用不同 | 按 ID 和名称认领原工具轮；声明 `native_tui_tool_client_args` 的 V2 内核核对时还原参数，其余内核收到网关还原的原参数 |
| 升级前登记、尚未过期的回执 | 按旧身份严格命中并沿原回执合同处理；作用域随规则变化时按历史独立生成 |
| 压缩后的请求保留被中断的旧工具对，原回执属于同令牌其他作用域 | 按完整历史独立生成，原回执及原作业不变 |
| 渠道删除计费标记的主窗口请求 | 按公开会话识别归属。自动压缩后跳过首条用户消息的前导提醒，按摘要派生稳定执行键。额度探测按会话和模型派生执行键 |
| 活跃 V2 批次允许追加文字，回填后用户补充普通文字 | 原工具 RPC 收到整批结果及补充文本。该请求的原样重发共享已认领的续答 |
| 工具续轮在途或送达待核对，原输入匹配且另加真实文字或图片 | 用 `BatchKey::followup` 独立续问，旧回执与旧工具交付次数保持原值 |
| 原续答失联，工具进程已停放，仅变化系统提醒或参数 | 保留原回执。有本次输入证明时，新增生成次数为 0 |
| 已恢复的工具续答成功后，普通重发或仅更新提醒 | 重读已成功的原响应，字节过期时按原约定返回 410 |
| 已恢复的工具续答成功且原轮关闭，客户端裁剪旧前文或修订工具结果 | 保留原成功回执，独立导入新历史。同一编辑的并发重读共享响应，原工具新增回填为零 |
| 原工具轮送达未知，仅增加系统补充、完整提醒块、空白或固定断流提示，或改写旧结果 | 保留 `AGY_TOOL_CONTINUATION_TERMINAL` 和原请求号，禁止据此再次投递 |
| V2 Messages 完整纯回填与可信收口的原工具批次精确匹配，回填尚未提交 | 用原回执历史续轮，并发重发共享一次派发 |
| 同文 V2 文字续问仍有可读的成功回复 | 重读原响应，零新增模型提交 |
| 同一回填的响应字节已回收且提交回执仍有效 | V2 Messages 先核对原恢复及完整历史。合格时独立认领。其余入口按原合同返回 410 或核对原恢复额度 |
| 历史续轮等待真实退出证明时到期 | 返回失败，零新增模型提交 |
| V2 原轮待核对，旧工具结果与持久正文匹配，原会话追加真实用户输入 | 独立登记新轮，已核验的历史随新轮派发 |
| V2 原生档案为 `active`，显式会话带已核验的完整压缩历史和新输入 | 合并同正文并发，仅在获准时派发一次至独立工作区 |
| V2 原生档案为 `active` 且无法接回，追问缺少必要历史 | 409 `AGY_TUI_SESSION_UNCERTAIN`，零新增模型提交 |
| V2 显式会话已占用，监督器收到同文重发或 Gemini 原生并发单轮 | 409 `AGY_TUI_SESSION_BUSY`，保留原作业 |
| 同文 V2 文字续问的前一次执行失败、响应已回收或网关重启后不可接回 | 认领同前缀后继执行，并发同文共享一次派发；原工作区同文轮未决、超时或已取消时转独立工作区 |
| V2 工具分支确认收口且回复不可读，同正文再次提交 | 认领下一分支，不设次数上限，并发同正文共享一次派发 |
| 已选择旧 sender 且发送前到期 | 429，释放未发送权和恢复额度 |
| 已知在作业登记前拒绝 | 原失败原因，恢复此前回执阶段 |
| 首块前缺少源终态，控制结果为 200 或缺失 | 对外返回 502，诊断按 `native_control` 标记 |
| 首块前确认控制 HTTP 500 或源配额 429 | 保留实际错误状态 |
| V2 首个有效帧前核验工具送达 | Messages SSE 发出 `ping`，首输出截止设为原生生成截止与送达后 240 秒中较早的时刻 |
| 镜像或内核未声明 V2 长流，或请求非流式 | 沿 240 秒生成预算，送达后按 45 秒进度 `ping` |
| 已声明长流的 V2 SSE 在首帧后静默超过 240 秒 | 保活注释与 `ping` 维持连接，按 1800 秒预算完整结束 |
| V2 首个有效帧及送达回执都缺失，公开等待达到 120 秒 | 返回 503，按原作业状态核对单次提交及收口 |
| V2 首输出超时后原作业尚在收口，同一正文重试 | 等旧回执结算。收到终态后，具备许可的请求在本次 HTTP 内重新认领。收口等待耗尽时零新增派发 |
| V2 内部生成到期，已送达回填进入收口 | 已开流的请求在回执结算后收到 SSE `error`，同批按可信退出回执核对一次恢复 |
| Messages 已交付正文后失败 | 保留原 HTTP 响应头，发送 SSE `error` |
| 首工具开始后收到失配批次、原轮失败或异常终止 | 已开流时发送 SSE `error`，原尝试按失败收口。回填登记只接受核验后的批次 |

### 5. Scenarios and Examples

- 正常领取优先收到匹配结果后直接收口。原轮先确认退出且未领取结果时，同一回填从历史生成一次。客户端在实际生成预算内可重读该成功响应。回执持久保留原状态及恢复额度。
- 完整 `Read` 回填之后追加「查看最新代码后继续。」沿原进程续答。把文字插入尚未齐全的回填结果之间时，按原批次的回填顺序校验拒绝热续。
- 原工具轮的 HTTP 已结束且账本仍等待发送器收口时，回填读取同一作业的关闭证据。完成后用原回执派发纯回填。只观察到连接结束时，继续按原作业的送达保护核对。
- 文本续问的首次 HTTP 返回 `first_output_timeout` 时，旧流仍可处于 `pending`。重试依据已到期的首输出截止等待结算，随后用同一历史前缀认领后继执行。
- 连接断开只表示传输状态未知。收到匹配的 `history_closed` 后才具备历史接续的退出依据。网关重启会丢失进程内的待续轮归属。
- 已停放冷回填经历 120 秒首输出超时后，当前会话带完整工具组和「继续」可以走独立历史。以前的工具由原回执持有，历史只导入已经提供的结果。将回填发到其它公开会话，或提交不完整的当前工具组，沿原归属和输入校验拒绝。
- 末尾连续用户行整体核对。发送副本按原顺序合并相邻普通用户行，保留工具结果分组，按合并后的实际位置定位系统提醒。验证文字或图片后另起一条空白或提醒、原样回贴历史的下一问，以及开头空白后的系统提醒位置。普通非工具会话可以由独立提醒唤醒。
- V2 Messages 的首次生成、热回填、冷续、重试与后继问答共用 `merge_messages_user_rows`。原回执保持客户端历史。用户在回填时拆合旧行，可按同一调用 ID 和原有普通分片顺序接回原进程。模型行、工具结果组及分片顺序必须保持。用 `tui_messages_regrouped_user_rows_keep_the_active_tool` 和真实发送器回环核对热控制返回 200、原调用只回填一次以及下一问。
- 主轮并行调用 `WebFetch` 和 `Bash` 时，同一公开会话发送单轮网页处理请求。压缩主轮与子代理轮可用同一基础公开键识别无代理标识的侧路。侧路完成后，主轮以原调用 ID 提交完整结果。多 worker 账号可在原进程接续，单 worker 账号停放后可从历史接续。标成 `side_reply` 的真实工具回填仍按原批次校验。
- 并行两工具的首块已开始时，完成批次用原索引补 `input_json_delta` 和 `content_block_stop`，再依原序交付第二块。收到开始帧的客户端等待工具块结束后再提交结果。
- 并行 Read 的结果已经送达时，客户端先接收 `ping`，随后接收实际续答。若原续答的提交状态未知，在原会话携带已核验的原结果并追加「继续」，以独立回执发起新一轮。接回原轮时核对原 ID 和原结果正文。替换结果值会使精确接续证明失效。

### 6. Tests Required

- `verify_agy_native_loopback.py --continuation-modes` 核对 1.5.20 V1 四条接续路径、配置冻结、错误会话与签名拒绝、正文重读、缓存前缀及首帧前后错误。`--messages-search` 核对 V1 历史偏好下的 WebSearch 回调与 Read 截断前缀。`--tui-search` 核对 V2 独立及关联搜索、原生来源、域名过滤、同文重读和取消收口。
- `usage_prefix_retains_http_error_until_the_first_deliverable_frame` 核对首帧之前的错误、开流后 SSE 终态和缓存用量保留。`history_closure_requires_the_original_worker_and_request` 核对回执归属和缺失证明。
- `replay_is_closing_at_deadline_or_after_explicit_mark` 与 `delivered_first_output_deadline_caps_long_stream_and_allows_live_output` 核对两类截止、交付后重置、首帧清空及取消收口。`first_output_timeout_retries_wait_for_receipt_settlement` 核对三个同文入口先等终态，再领取发送权，覆盖已撤回分支和等待到期零派发。
- `agy_messages_side_query_class_removes_session_binding` 核对显式侧路、重复头、子代理和真实工具回填。`messages_side_query_preserves_the_active_tool_turn` 核对压缩及子代理作用域、新子代理首轮、协议和请求形状边界、普通 `Claim` 关闭及原回执认领。`messages_side_query_waits_only_for_unconsumed_parked_tools` 核对可信停放、到期、本地历史认领及退回、共享账本领用和续轮完成后退场。`tui_webfetch_parks_with_the_supervisors_offer` 核对停放许可及并行工具批次。
- `messages_tool_start_precedes_the_confirmed_batch` 核对首帧、合并前缀、原索引和其他响应格式。`messages_open_tool_requires_a_confirmed_batch` 核对已开始工具收到错误或提前结束时的 SSE 终态。
- `verify_agy_native_loopback.py --tool-receipts` 以两笔重叠的 1.5.20 V1 调用验证帧归属，并重放一笔侧调用的空会话。核对真实 EOF 失败的 16 次重试、一次历史恢复、V1 恢复用尽的 400、跨重启回执、维护收口恢复与成功记录存储异常。
- `verify_agy_native_loopback.py --tool-history-timeout-recovery` 同时核对完整文本失配分叉、主子会话隔离、热续轮进程异常与维护取消。原作业收口后两个同文请求立即共享一次历史派发，回复不含中断片段，原 MCP 结果只送达一次；维护场景先重启网关再重试。恢复成功后再次重启，原样重发返回 410。同场景按线上顺序回放子代理、无计费标记的额度探测、主窗口工具轮（回填的 `tool_use` 带客户端补全的默认参数 `replace_all=false`）及断流后的「继续」，全程零 409，原工具只送达一次。
- `agy_tui_stream_budget_requires_v2_streaming_and_declared_capability` 核对长流预算的三个条件，`test_tui_stream_binding_requires_image_label_and_registered_kernel` 核对编排绑定，`agy_v2_keepalive_preserves_message_boundaries_and_ping_interval` 核对保活节奏。账号镜像声明长流时 `--tool-history-timeout-recovery` 追加首帧后静默 250 秒的场景，断言完整结束、保活注释不少于 6 条且 `ping` 不少于 3 个。
- `--text-timeout-recovery` 核对超时后原样重试在独立工作区生成一次，再次重试重读该回复；原会话发「继续」仍可恢复。`tui_uncertain_tool_receipt_requires_original_results_until_source_closed` 核对原提交待收口时保护原回填，以及已确认收口后用改写的完整历史分叉。文本历史单测核对回收、失败后的后继认领与并发共享。
- `--continuation-modes` 同时核对 Gemini Claim 占位签名。`--tool-deadlines` 核对长工具等待和已回收响应的 410。`agy_sender_test` 核对旧配置仍可读状态，且新请求在派发前返回退役错误。
- `client_filled_default_args_keep_the_id_batch_identity` 核对带 ID 批次的身份不含参数、改名仍失配、缺 ID 时仍按参数区分；`tui_hot_claim_restores_the_native_args_for_client_filled_defaults` 核对补全 `replace_all=false` 的回填认领原工具轮：未声明能力的内核收到原参数，声明 `native_tui_tool_client_args` 的内核收到客户端表示。`legacy_receipt_identity_survives_the_upgrade` 核对旧身份回执严格命中、同作用域沿旧身份分支、作用域变化时独立生成。`test_agy_artifact` 的停放用例核对补全参数的冷回填按原 ID 与名称接受、改名调用返回 `gemini_pending_call_mismatch`。`compacted_history_keeps_an_interrupted_foreign_tool_pair_as_history` 核对压缩后带旧工具对的追问和纯回填都独立生成、原回执不变，原样历史跨会话及跨令牌仍返回 `AGY_TOOL_RESULT_MISMATCH`。`agy_compaction_changes_only_the_verified_history_binding` 核对删除计费标记的主窗口沿用公开会话键，只有额度探测形态派生执行键。
- `tui_tool_history_conflicts_resend_only_before_submission` 通过回环发送器核对两个公开协议的旧热状态失配、客户端历史原值、已提交时的防重及原厂工具对账错误的公开状态。
- `tui_tool_delivery_requires_the_original_environment_and_revision` 核对送达归属。`messages_progress_opens_sse_without_a_model_output` 校验 `ping` 和真实 SSE 终态。`delivered_tool_replay_remains_retryable_during_expired_generation_settlement` 区分在收口的 503 与成功缓存过期的 410。固定 V2 回环跨过 120 秒验证送达后的响应继续，再以总期限对照验证退出证明、一次历史恢复、新工具及重复回填。
- `verify_agy_native_loopback.py --tool-history-timeout-recovery` 验证新工具声明、双名额文本独立执行、满额等待、旧账号停接和准备失败。核对同文的一次主派发、可选搜索的零派发、备用账号的新工具单次送达和未获准时的零派发。
- `verify_agy_native_loopback.py --tool-history-timeout-recovery --capture-off` 使用固定 CLI 真实 PTY 和合成工具边界，经真实网关、发送器与 SQLite 验证 503、旧 `active` 和失败回执、同窗口并发防重、网关重启后读回依据和新工具回填。
- `tui_uncertain_tool_followup_distinguishes_turn_context_from_user_input` 核对热续和冷恢复在途重读、送达未知、当轮补充变化、同条或跨条追加、改写旧结果与清空内存回执。用 `verify_agy_gemini.py` 验证两项 Read 回填后的 409、流式与非流式并发续答和原回执防重。`test_tui_releases_failed_session_and_keeps_submitted_prompt_guard` 核对原进程冻结代次、换代后停放历史、结果只读导入，以及恢复后重启、相同文字的新问题和下一次工具回填。
- `tui_verified_followup_deduplicates_only_ignored_options` 和 `tui_followup_replays_before_scheduling_and_retains_the_selected_owner` 覆盖原账号及备用账号、准备撤销、晚到的父回执、重启和账号权限。`messages_history_followup_keeps_the_question_before_trailing_metadata` 覆盖尾随提醒和回贴历史。`agy_tool_input_upgrade_preserves_old_owners_and_expires_with_parent` 覆盖旧程序写入及过期。SQLite 与 PostgreSQL 的 `receipt_claim_and_recovery_are_atomic` 核对跨策略并发唯一赢家及撤回后的原尝试。
- `tui_closed_tool_and_successful_text_retries_share_the_original_submission` 核对五项纯回填按原作用域接续、九笔重发共享一次派发、异会话拒绝、成功文字回复重读，以及缓存到期后的 409。
- `client_extension_followup_survives_restart_and_reassignment` 核对换号、重启及响应收口顺序。用 `verify_agy_gemini.py` 验证同一工具历史的并发导入、409 后的独立追问与项目规则变化。保留令牌提示时，依次提交 100、200、100 应有两次派发和一次重读，原工具只交付一次。
- `verify_agy_native_loopback.py --tool-history-timeout-recovery --capture-off` 同时校验长历史的模型首包、Read 回填带文字时的原进程交付，以及同正文重发的一次送达。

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

## V2 公开会话标题的归属

- 固定 2.1.293 客户端的标题请求具备已知标题系统提示词摘要、单条会话包装和只声明 `title` 的结构化响应。入口核对原生版本、会话、消息形状和空工具集合。模型与预算沿用客户端实际请求。
- 真实转发的标题沿公开会话选择账号，在该账号和主体下使用服务端保留的独立执行键。它有自己的预留、响应和用量，原工具登记、主会话档案和回执仍归原轮。标题继续使用普通发送准入和排空规则。
- 标题开关启用且入口核对成功时，网关在账号准入前本地返回。关闭拦截时，正式 V2 标题沿独立交互 CLI 的原生会话和账号代理发送。
- 调试模式只协商标题入口和组装快照。标题最终 TLS 写出未采集。
- `verify_tui_cold_history.py --interleaved-title` 以从隔离模型导出的真实 CLI 标题请求验证转发、本地拦截、会话池和旧发送器拒绝四种模式。各模式核对模型实收、用量、原档字节及原回执的单次提交。

## V2 公开提示建议的归属

- 固定 2.1.293 的交互入口和 `--prompt-suggestions` 可生成实际建议请求。网关核对同一公开会话、固定客户端来源和完整末条建议指令摘要。前一条消息为 assistant。历史、工具声明和缓存断点保留给模型。
- 真实转发的建议在原账号及主体下通过独立执行键投递，沿用公开会话的账号池映射。账号发送器与会话源须确认独立建议能力。旧组件在投递前返回 503。现有本地拦截返回空建议且不产生模型用量。
- 建议开关启用且入口核对成功时本地返回空建议。真实转发的回复和用量归建议请求。工具块终止建议 SSE，外部工具回执仍归原轮。调试快照保留入口及组装，最终 TLS 写出未采集。
- `verify_tui_cold_history.py --interleaved-suggestion` 通过实际 CLI 请求核对待回执时的建议投递、本地拦截、池映射、旧发送器及模型误出工具。主会话档案和工具登记须逐字节保持。

## Scenario: CC V2 拒答落盘、活轮孤儿回收、502 热接管与 `away_summary` 隔离（v1.60.0–v1.60.18）

### 1. Scope / Trigger

- Trigger：CC V2 拒答 SSE 漏记封禁与诊断阶段失真；繁忙账号孤儿回执无法收口或 send 502 后陷入 `204 → 503 → cancel` 自锁；切号后子代理归属歧义与辅助轮并发冲突；`away_summary` 污染主会话或破坏前缀缓存。
- 实现依据：`services/gateway/src/service/{session_policy_block.rs,tui_sender_response.rs,diagnostics.rs,tui_native_drain.rs,tui_receipt_recovery.rs,tui_sender.rs,runtime_transport.rs,gateway.rs,gemini.rs}`、`services/gateway/src/store/settings_store.rs`、`services/gateway/src/handler/router.rs`。

### 2. Signatures

- `session_policy_block::PolicyRecorder`；`tui_native_drain::{LIVE_TURNS, LiveTurn, is_turn_live(id: &str) -> bool, confirm_recovery(...)}`。
- `gateway.rs` / `gemini.rs`：`is_tui_away_summary(...)`、`MessagesAuxiliary::AwaySummary`、`WarmupInterceptType::AwaySummary`。
- 设置键（热生效）：`intercept_warmup_away_summary_enabled: bool`（默认 `false`）。
- 正文上限常量：`request_body_codec::INGRESS_BODY_LIMIT = 100 * 1024 * 1024`、`tui_sender::OUTBOUND_BODY_LIMIT = 128 * 1024 * 1024`。

### 3. Contracts

- **拒答流先封禁后回帧与诊断阶段**：`tui_sender_response.rs` 在 200 SSE `ErrorEvent` 路径先经 `PolicyRecorder` 持久化会话策略封禁，再返回网关投影清洗后的错误帧；`diagnostics.rs` 将 HTTP 200 SSE 会话策略拒绝的诊断阶段统一归类为 `upstream_body`。
- **进程内活轮追踪与按会话孤儿回收**：`tui_native_drain.rs` 维护进程内引用计数 `LIVE_TURNS` / `LiveTurn`（在 DB 提交/CAS 前登记、drop 时递减）；`tui_receipt_recovery.rs` 逐会话探测改用 `is_turn_live(&row.id)` 与 `tui_config` 锁，避免繁忙账号上已无活轮的孤儿回执长期阻塞。`tui_sender.rs` 按 `(principal_id, session_id)` 判定 `receipt_idle`，`runtime_transport.rs` 解除非 V2 `active` 计数对 `receipt_idle` 的阻断。
- **send 502 热接管、409 解锁与故障分类**：send 阶段遇节点隧道 502 导致旧网关轮已退场（`!is_turn_live(&row.id)` 且 `row.version != UNDELIVERED`），而同绑定远端活体进程仍等待原工具组（`kind=continuation`）时，`confirm_recovery` 允许经既有 SQLite 原子 CAS 接管热续轮，保留热会话缓存并消除 503 自锁；`receipt_mismatch` 场景解除 409 自锁；绑定读取超时/传输故障归类为 `ReadinessUnverified` 而非 `BindingUnverified`。
- **切号子代理消歧与辅助轮重试**：多账号存在开放轮时，`tui_native_drain.rs` 以未过期的 `gateway_session_bindings` 联表当前开放 V2 轮次消歧，避免被 `LIMIT 2` 截断。可重选且非固定归属的辅助轮遇 `SchedulingConflict` 允许在原期限内最多重试 4 次并跟随已提交会话绑定。
- **`away_summary` 对称隔离与开关**：CC 与 AGY 网关对称识别 `is_tui_away_summary`（精确全文模板），归类为 `MessagesAuxiliary::AwaySummary`：解绑主会话、跳过工具续轮及进度/子代理提示；当 `intercept_warmup_away_summary_enabled=true` 时经 `WarmupInterceptType::AwaySummary` 在准入前本地拦截返回，默认 `false` 透传（CC V2 透传复用 `SUGGESTION_SESSION_PREFIX` 保持滚动升级兼容且开关独立）。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 200 SSE 流内出现策略拒答错误帧 | 先落盘会话封禁再发清洗错误帧，诊断阶段记 `upstream_body` |
| send 502 后 `!is_turn_live`、`version != UNDELIVERED` 且远端活进程等原工具组 | 首个重试经 `confirm_recovery` 原子 CAS 接管热续轮；并发败者拒绝 |
| 绑定读取超时或传输故障 | 归类 `ReadinessUnverified`（503），不误判 `BindingUnverified` |
| `intercept_warmup_away_summary_enabled=true` 且命中 `is_tui_away_summary` | 本地拦截返回，不占上游配额、不触碰主会话 |
| `intercept_warmup_away_summary_enabled=false` 且命中 `is_tui_away_summary` | 解绑主会话独立透传（AGY V2 可进只读 Shadow Fork） |

### 5. Scenarios and Examples

- 正常：远端隧道瞬断 502 导致旧网关请求句柄退出但远端 CLI 仍在等待原工具回执，客户端重试同一回执后 `confirm_recovery` 原子接管并直接命中热会话缓存。
- 边界：同账号同时存在主对话与另一会话的已失踪孤儿回执，`is_turn_live` 仅保护真实在途轮次，孤儿回执按会话粒度迅速回收。
- 错误用法：仅靠账号全局 `active_count == 0` 判断是否允许回收回执，或把 `away_summary` 留在主会话工具续轮路径中。正确处理：按 `(principal_id, session_id)` 与进程内 `LIVE_TURNS` 判定可回收性，且将 `away_summary` 彻底解绑出主会话工具链。

### 6. Tests Required

- `services/gateway/src/service/tui_native_drain.rs`（含 `confirm_recovery_reclaims_dropped_turn_on_live_continuation_and_blocks_concurrent_loser`）、`tui_receipt_recovery.rs`、`gateway_rate_limit_tests.rs`、`session_policy_block.rs`、`runtime_transport.rs`、`diagnostics.rs`：覆盖 `LIVE_TURNS` 生命周期、CAS 热接管与并发互斥、拒答落盘与 `upstream_body`、`ReadinessUnverified`、子代理消歧、辅助轮 4 次重试及 `away_summary` 开关正反路径。

## Scenario: AGY V2 续轮防死锁、显式会话头、Gemini 历史工具分叉与账号封禁/按需刷新（v1.60.2–v1.60.21）

### 1. Scope / Trigger

- Trigger：AGY 重启/排空取消/零输出 401/403/过期受管刷新快照导致的 409/503 死锁；显式会话头未识别引发跨轮冷重建；曾调用过工具的 Gemini 会话普通续问热失配永久 409；AGY 额度轮询过频、Google 资格提示/403 服务条款封禁展示及暂停接单时粘性会话卡死。
- 实现依据：`services/gateway/src/service/{gemini.rs,gemini/receipts.rs,gemini/messages.rs,agent_summary.rs,request_session.rs,diagnostics/agy.rs,gateway.rs,usage_poller.rs,agy_account.rs,account.rs}`、`services/gateway/src/model/account.rs`、`services/gateway/src/store/{account_store.rs,usage_store.rs}`。

### 2. Signatures

- `ContinuationClaim::adopt_parked_source(&mut self, deadline: Instant) -> bool` 等待原流关闭证明并复核 `parked_batch`。
- `request_session.rs` 中 `CONVERSATION_HEADERS = [SESSION_HEADER, "x-conversation-id", "x-astrbot-conversation-id"]`，其中 `SESSION_HEADER = "x-session-id"`。
- `RequestSession::without_binding_with_shadow()` 将显式键转到 `shadow_key()`。选号使用 `AgySelectionRequest.preferred_session_key`。私有生成请求使用 `Option<AgySession<'_>>`。
- `gemini.rs`：`fn has_trailing_tool_result(body: &Value) -> bool`、`TUI_PARKED_SCOPE`；`gateway.rs`：`/v1/messages/count_tokens` 兼容 Gemini 本地估算。
- `agy_account.rs` 常量与入口：`AGY_ELIGIBILITY_ERROR_CODE = "eligibility_check_failed"`、`AGY_VALIDATION_URL_PREFIX = "https://accounts.google.com/"`、`AGY_ELIGIBILITY_ERROR_MESSAGE`、`AGY_INELIGIBLE_ERROR_MESSAGE`、`AGY_TOS_DISABLED_ERROR_MESSAGE`、`record_agy_eligibility_if_current_generation(...)`、`clear_agy_eligibility_if_present(id: i64)`、`AgyRefreshReason::ActiveUsageStale`。

### 3. Contracts

- **显式会话头优先级**　`agy_messages` 按 `metadata.user_id > x-claude-code-session-id > x-session-id > x-conversation-id > x-astrbot-conversation-id` 提取原始会话键。`gemini` 按 `x-session-id > x-conversation-id > x-astrbot-conversation-id` 提取。同名重复或非法头顺延到下一优先级。
- **辅助请求的只读身份**　透传的离席摘要、建议与 `/compact` 压缩摘要均可借用显式主会话的查找键。压缩与子代理派生同主轮。选号用 `store.binding(key, now_ms())` 只读有效绑定，原账号暂停或刷新时可选其他就绪账号。辅助轮不持主会话锁、不写绑定、不续租。标题、侧路及匿名请求保持隔离。
- 首次发送和重试都使用唯一私有头。`Main` 对应 `x-v3-agy-tui-session`，`Shadow` 对应 `x-v3-agy-tui-shadow-session`。发送器鉴权后仅对 V2 生成解析，键为 64 位小写十六进制。仅在 Messages 历史受支持且监督器声明 `tui_shadow_session=true` 时转交 `shadow_session`。
- **暂存与停放并发**　`tools_finished` 只确认结果暂存。原轮先完成 `source_parked` 时，原请求凭同批次证明用停放作用域重新领取一次。发送权先落盘时，`source_parked` 仅为匹配原来源、活动作用域且尚未闭源的在途回执更新 `source_closed` 和 `session_scope`，保留 `sending`、`attempt_id` 和 `body_key`。发送前撤回须保留已落盘的停放作用域。热续轮在 `drive()` 中途经 `adopt_parked_source` 转为停放历史恢复后，必须同步刷新 `complete_history` 状态，且未登记/未交付工具结果、零可见输出即物理收口的热续轮须结算为 `orphaned` 而非永久 `failed` 409。
- **反过度防御与会话可继续性优先红线**：
  - 严格区分「硬安全/防重边界」（跨租户隔离、防工具双发、防符号链接逃逸、主会话写隔离）与「可选优化校验」（跨代缓存复用、只读影子克隆、热恢复预检）。可选优化校验未命中时必须无感降级到安全冷路径，**禁止**以 409/503 硬拦截把可继续会话锁死。
  - 禁止在同一调用链路的网关、sender、监督器、磁盘四层各自叠加重复且互不协同的硬拒绝条件；每一项不变量应有单一权威校验边界。
  - 禁止因静态局部变量未随状态机切换刷新（如 `complete_history`）、过窄的错误码白名单或未覆盖的前置收口分支，将「未真正投递/零输出」的请求落成永久 `phase="failed"` 409。任何新增硬拦截都必须同时提供「真冲突被拦截」与「正常演进/自愈路径不被误杀」的双侧测试。
- **安装停放**　`drive` 只有在已完成交付、已发布批次且持有 `HistoryCloseIdentity::Tui` 时才在切换期间申请 `{"tuiPark":true}`。即使 `release_tools_for_cutover()` 已释放内存归属，也要用 `HistoryClosure::confirmed` 核对原请求、环境、版本、凭据、会话和工作进程，再由 `source_parked` 按原批次更新持久回执。其余在途作业按原取消协议收口。
- **AGY V2 续轮防死锁与 150s 主动停放对接**：重启后未确认送达的 `orphaned` 回执与升级排空取消送达前热续轮不得写死 `failed` 锁死 409；零输出 401/403 与未消费热失配支持自愈；`drive()` 识别监督器 150s 主动停放（带认证 `history_closed`）后原子将工具轮切换为 `History` 并持久化 `source_parked`（`TUI_PARKED_SCOPE` + `ready` + `source_closed=1`），并在 `ContinuationClaim::finish()` 兜底 150s 临界竞态；原快照过期触发 `invalid_access_snapshot` 发送前拒绝时，独立历史分叉路径切取新鲜 `credential_relay` 自愈。
- **Gemini 历史工具调用会话 `history_fork` 解锁**：`gemini_text_history` 与 `Messages` 缺失会话冷恢复条件统一由全历史 `!has_tool_result(&body)` 修正为 `!has_trailing_tool_result(&body)`（仅检查最后一个 `role=="model"` 之后是否仍存在尾轮 `functionResponse`，无模型轮时检查全数组）。凡此前历史含已闭环工具调用、当前轮为普通文本续问的 Gemini 会话，遇发送前 `agy_tui_history_mismatch` 等热失配可安全走 `tui_history_fork` 自愈，同时继续严格拦截尾轮未配对工具结果与进度后冲突。
- **诊断白名单扩展与 `count_tokens`**：`diagnostics/agy.rs` 贯通 9 项受控诊断子码（`native_tool_wait_expired`、`native_tool_rejected_locally`、`unverified_user_media`、`unverified_duplicate_planner`、`unverified_planner_source`、`unverified_planner_model`、`unverified_internal_tool`、`unverified_empty_output`、`unverified_planner_shape`）及 `pre_write_stage`、`shadow_fork`（`exact`/`tail`）、`shadow_clone_ms`、`shadow_fork_fallback` 投影，未知值一律过滤丢弃。`gateway.rs` 对 Gemini 协议兼容本地 `count_tokens` 估算；`agent_summary.rs` 统一 workload/cron 作用域与多行摘要规范化。
- **AGY 账号按需低频刷新、资格链接持久化、403 服务条款封禁与粘性切号**：
  - `usage_poller.rs` 取消空闲账号 20m 无条件轮询，改为仅在存在真实推理用量（`usage_records.started_at > last_observed`）且达 `60–75` 分钟确定性抖动窗口后触发 `ActiveUsageStale`；跳过非就绪凭据归属账号；额度刷新触发 OAuth 续期前置窗口放宽至 `300s`；将 `<= 1970-01-01T00:00:00Z` 哨兵重置时间归一化为 `None`。
  - 仅在账号当前凭据代次未变时，将资格/条款停用提示（`eligibility_error`、`eligibility_checked_at_ms` 及仅放行 `https://accounts.google.com/` 的可选 `validation_url`）持久化到 `usage_data.platform_quota`（保留既有历史额度读数）；人工重新启用账号时经 `clear_agy_eligibility_if_present` 清理。
  - 上游返回 HTTP 403 Google 服务条款封禁时自动停用账号并持久化 `AGY_TOS_DISABLED_ERROR_MESSAGE`；当粘性会话绑定账号暂停接单（`!api_accepting` / `!work_enabled`）或已停用时，新轮自动释放绑定并切往其他健康可用账号，不再卡死在已暂停账号上。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 配对的 Messages 热续轮收到同环境、同修订、同凭据代次的发送前拒绝 `agy_tui_tool_parking` 或 `agy_tui_history_unverified` | 登记与交付前、零进度且有同批次停放证明时，在原发送权内按 `tui_parked` 恢复。省略原热进程绑定 |
| `agy_tui_tool_parking` 缺少停放证明 | 返回暂不可用。可信发送前拒绝归还发送权 |
| 原刷新发起方调用 `agy_request("refresh", ...)` 失败 | 与等待方统一投影为 `AgyCredentialRefreshFailed`（503），原操作继续对账 |
| 可信 V2 写前拒绝 `agy_tui_execution_failed` 同时带 `pre_write_stage=attach_images` 和非负整数 `attachment_expected` | Gemini 与 Messages 均返回 `AgyAttachmentStalled`（502），提示重试当前消息。网关不重发。计数缺省时沿用原错误投影，详见[写入前恢复合同](../../orchestrator/backend/account-runtime-v3.md#scenario-agy-请求写入前的凭据与附件恢复) |
| 两种私有身份共存、同名重复、键非法或快照键认领工具交接与分叉 | 发送器在派发前拒绝 |
| 旧监督器缺少只读能力 | 省略快照键，按原有匿名路径运行 |
| Gemini 会话历史含已闭环工具调用、尾轮为纯文本续问且遇发送前 `agy_tui_history_mismatch` | 允许触发 `tui_history_fork=true` 独立历史分叉自愈返回 200 |
| Gemini 会话最后一个 `model` 轮后存在尾轮 `functionResponse` 或已出现提交进度 | `has_trailing_tool_result=true`，继续严格按工具回执规则拦截 409 |
| AGY 上游返回 403 服务条款 violation | 按当前凭据代次自动停用账号并持久化 `eligibility_error` 到 `platform_quota` |
| 粘性绑定 AGY 账号关闭 `api_accepting` 或被停用 | 下一轮自动切往同平台其他可用账号 |
| AGY 账号处于空闲（无新 `usage_records`）或凭据归属非就绪 | `usage_poller` 跳过刷新，零多余容器探测 |

### 5. Scenarios and Examples

- 例如 148 秒暂存，150 秒停放，150.28 秒申请续轮。将 `sending` 重置成 `ready` 会允许第二次提交。保留原所有者，原样重试共用响应。已有 `tool_results_delivered` 和首输出后发生断流则提示核对原请求，保留防重。
- 误把只读键填入 `client_session` 会授予主轮写权限。应只传 `AgySession::Shadow(key)`，使用 `session_key=None` 选号。
- 正常：AstrBot 携带 `x-astrbot-conversation-id` 进行多轮带工具调用的 Gemini 对话，经客户端上下文裁剪后发起普通追问，网关因 `has_trailing_tool_result(&body)==false` 自动以 `tui_history_fork=true` 自愈，并在监督器侧通过 `_history_workspace` 复用分叉工作区热缓存。
- 边界：已绑定的 AGY 账号 `#28` 因 403 服务条款被自动停用或人工关闭「接收请求」开关，长会话下一轮自动切至健康账号 `#27` 继续服务。
- 错误用法：用扫描全数组的 `has_tool_result(&body)` 决定 Gemini 纯文本分叉资格，导致只要历史中出现过一次 `functionResponse`，该会话后续一旦触发热失配便永久 409 死锁。正确处理：使用仅检查最后一个 `model` 轮之后的 `has_trailing_tool_result(&body)`。

### 6. Tests Required

- `services/gateway/src/service/gemini.rs`：`has_trailing_tool_result_only_inspects_turns_after_last_model`、`tui_gemini_historical_tool_followup_recovers_via_history_fork`、`agy_sticky_session_fails_over_when_bound_account_pauses_work` 及 `1b0b28b24`/`4c8305468`/`959aea1ef`/`3de3ff547`/`6e15386df` 全部续轮防死锁单测。
- `services/gateway/src/service/{request_session.rs,diagnostics/agy.rs,agy_account.rs,usage_poller.rs,gateway.rs}`：覆盖显式会话头优先级与重复头降级、9 项子码与 `shadow_fork` 白名单投影、验证链接白名单与 403 TOS 封禁持久化/重启用清理、`ActiveUsageStale` 抖动窗口及非就绪账号跳过、Gemini `count_tokens` 估算。
- `tui_auto_park_after_tools_finished_before_sending` 核对三个重复请求共用原响应。`tui_expired_hot_relay_rejection_and_conflict_fork_with_fresh_snapshot` 覆盖发送权先落盘、凭据换代和缺证明。`sqlite_receipt_claim_and_recovery_are_atomic` 与 PostgreSQL 对应测试校验并发停放保留所有者。
- `tui_drive_install_parks_published_tool_and_recovers_after_restart` 覆盖先清内存再收口，断言重启仅能从已关闭的历史回执领取。
- `agy_shadow_soft_affinity_prefers_bound_account_without_writing_or_blocking_binding` 核对过期、暂停、刷新与零写入。`agy_shadow_key_requires_verified_supervisor_capability` 核对新旧子进程，`agy_away_summary_shadow_session_forwards_header_and_records_shadow_fork` 核对私有头与落库。

## Scenario: AGY V2 Messages 图文续问与系统提醒变化

### 1. Scope / Trigger

- `POST /v1/messages` 的普通主轮带显式会话和完整前文。系统提醒变化时，热会话可能在发送前返回 `agy_tui_system_reminder_history_mismatch`。图片本身可以构成新问题。

### 2. Signatures

- `services/gateway/src/service/gemini.rs` 的 `fn messages_history_followup(body: &Value) -> bool` 读取 `messages::convert_request` 转换后的 `contents`。入口另核对原始 `user_followup` 和 `ToolBatch::read(&body)?.is_none()`。

### 3. Contracts

- 最后一轮为 `user`，前文非空。整轮由普通文字或图片组成，至少有一段非空白文字或一张图片。沿用媒体入口校验。独立搜索、旁路查询和正在接续的工具轮沿用原流程。
- `ReplayKey::new` 的完整正文摘要包含图片。沿用 `BatchKey::text_history` 的 `tui_text_history` 键，按令牌、模型、会话和正文摘要隔离。在途或可读期内相同请求共享结果，换图单独认领。

### 4. Validation & Error Matrix

| 条件 | 处理 |
| --- | --- |
| 已认领普通历史，受信 V2 明确在发送前拒绝热续，系统提醒或前文失配 | 沿原时限用当前提醒和完整历史分叉一次，保留图片顺序和已闭环工具结果 |
| 已有提交进度、送达未知或已分叉后再次冲突 | 保留原冲突与回执核对，禁止按普通续问再次分叉 |
| 末轮有工具回填、思考分片或任意文字含 `CUT_OFF_REWRITE` | 保留原归属，图片不赋予额外发送权 |

### 5. Scenarios and Examples

- AstrBot 用 `x-astrbot-conversation-id` 继续提问。末轮可为单张图，或按图片、文字、图片的顺序排列。提醒一致时正常热续。
- 前文缩短可触发 `agy_tui_history_mismatch`。对照“AGY原生拒绝事件”的 `trusted_tui`、`unsent_rejection`、`tail_image`、`user_followup`、`text_history`、`paired_tools` 和后继尝试判断是否恢复。单次 `history_fork=false` 只描述当前尝试。
- 只接受全为文字的末轮会漏掉纯图和图文。应扫描所有分片。遇到第一张图立即返回成功会漏掉后面的断流提示。

### 6. Tests Required

- `messages_history_followup_accepts_images_and_preserves_tool_ownership` 核对纯图、图文、空白加图、断流提示和尾轮工具结果的归属。
- 断网运行 `verify_agy_native_loopback.py --terminal-text`，核对旧问题、新提醒、两张图片的字节及顺序。普通响应与 SSE 重读正文一致，主生成一次，末帧仅一个 `message_stop`，原会话下一问成功。
- 另用相同顶层指令缩短中间一条用户消息，核对出站采用更新后的历史、新图和本轮问题，实际主生成一次。
