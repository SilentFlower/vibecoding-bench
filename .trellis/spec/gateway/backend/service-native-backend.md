---
applies_to: [services/gateway/src/service/native_*.rs, services/gateway/src/service/runtime_transport.rs]
triggers: [原生后端选择, native293, tui_v2]
---

# 按账号选择原生后端契约

## Scenario: 按账号选择固定 293 原生后端

历史后端键native293现为280/293自动匹配。新增私有版本字段、选择冻结、版本池与部分可用合同见[双版本自动选择](../../runtime/backend/runtime-contract.md#scenario-双版本自动选择与平台内置准入)；下文既有生命周期继续适用。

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
- `NativeSubmission` 字段为 `request: PreparedRequest,input: Value,bearer,device_id,account_uuid?,organization_uuid?,email,concurrency:i32,log_mode:RequestLogMode,ingress_capture?:Value,cache_ttl_rewrite?:String`，禁止 Debug 输出。input 为同 request_id 的 schema 1 原始信封；日志模式缺省 info，详见[CC 组装后私有采集](settings-cc-capture-and-v2-headers.md#scenario-cc-组装后私有采集)。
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
- V1 按账号配置校验 Fast Mode。客户端请求头、正文 beta 和模型后缀中的 1M 申请直接交给原生运行时。当前 bearer 和受控身份进入工作进程，RT 留在既有凭据所有者。原生池的 Linux x64、身份、封存、预算及回收规则由 [V3 原生 sender](../../orchestrator/backend/v3-native-sender-pool.md#scenario-v3-原生-sender-共享映像池与资源预算)所有。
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
- 诊断通过 `x-v3-native-observation` 取得实际 cc_prepared 的受限摘要，画像按实际source_version记录280/293，来源对应`native280_cc_prepared|native293_cc_prepared`，私有作业UUID与sender证据关联。观察版本与冻结目标不符时拒绝采纳。上游同名控制头先剔除；网关消费后移除内部头。观察缺失标记对应版本的native*_unobserved，准备拒绝保持零模型尝试；组装快照不能当作最终TLS。按账号开启的完整头与正文遵循[CC 组装后私有采集](settings-cc-capture-and-v2-headers.md#scenario-cc-组装后私有采集)，完整内容经独立管理员入口读取。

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

> 场景示例与必需测试见 [service-native-backend-tests.md](./service-native-backend-tests.md)。
