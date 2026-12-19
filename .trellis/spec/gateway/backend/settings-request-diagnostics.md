---
applies_to: [services/gateway/src/service/diagnostics.rs, services/gateway/src/service/diagnostics/**]
triggers: [请求级诊断, 发送尝试关联]
---

# 请求级诊断与发送尝试关联契约

## Scenario: 请求级诊断与发送尝试关联

### 1. Scope / Trigger

- 修改 messages 请求观测、响应关联头、sender 请求 ID、诊断数据库、管理查询、留存或响应解析时适用。
- 诊断用于排查实际调用行为，独立于 `usage_records` 计费。不得为了补齐诊断改变准入、画像、调度、重试、session 池或上游协议字节。

### 2. Signatures

- `GatewayService::with_diagnostics(self, Arc<DiagnosticsStore>) -> Self`：生产装配入口，保留原构造函数兼容性。
- `DiagnosticsStore::migrate(&AnyPool)`：由正式 `db::migrate` 调用，幂等创建 `request_diagnostics`、`request_diagnostic_attempts` 和索引；两表分别以请求 UUID、尝试 UUID 为唯一键。
- `DiagnosticsStore::list(DiagnosticQuery) -> Result<DiagnosticPage, AppError>`；`detail(&str) -> Result<DiagnosticDetail, AppError>`，均为 async。
- `GET /admin/request-diagnostics`：沿用管理鉴权；参数为 `page`、`page_size`、`account_id`、`correlation_id`、`outcome`、`since`、`until`；返回 `items/total/page/page_size/health`。
- `GET /admin/request-diagnostics/:request_id`：返回 `request` 和按序排列的 `attempts`。
- `PreparedRequest.request_id`：有合法内部 UUID 时保留，空值继续生成；v3 sender 的既有 observations 复用该尝试 UUID。
- `RequestLogMode::{Info,Debug}` 序列化为 `info|debug`；根请求与尝试的 `log_mode:Option<RequestLogMode>` 兼容历史缺字段。`GatewayService::reload_request_log_mode()` 热加载，`request_log_mode()` 返回实际缓存。
- `/admin/settings` 的 `request_diagnostics_log_mode` 为字符串，默认 `info`；GET 返回实际生效缓存，PUT 在全部写入前校验 `info|debug`。迁移只补缺键，保留显式 debug。

- `RequestDiagnostic`、`AttemptDiagnostic` 管理投影可选字段 `account_name:Option<String>`、`account_email:Option<String>`；None 在响应中省略。
- `RequestDiagnostic.original_session_id: Option<String>` 和 `derived_session_id: Option<String>` 分别保存客户端原值和网关实际内容派生键。`diagnostics::claude_request_session(&RequestSession, &Value)` 及 `diagnostics::record_request_session(Option<&str>, Option<&str>)` 在根请求作用域冻结值。两字段均以 serde default 读取旧记录，响应省略 None。

### 3. Contracts

- 账号展示字段兼容旧 JSON 缺失。列表根请求与详情各次尝试分别按实际 account_id LEFT JOIN 当前账号，仅查询 name/email 安全列；空资料为 None。账号资料只在查询时填充，沿用原持久表结构，账号改名按当前资料展示。

- 在网关 Token 鉴权后的精确 `/v1/messages` 及AGY Gemini生成入口建立根请求 UUID；每次真实提交建立独立尝试 UUID。多平台扩展遵循本文的AGY请求记录合同。`count_tokens`、模型目录、Hello、后台遥测不混入此请求尝试链。
- 下游新增 `X-CC2API-Request-Id` 根 UUID；保留已有 `X-Request-Id`，缺失时补根 UUID。根 UUID、最终响应 ID、上游 `request-id/x-request-id` 可用于列表反查；标准 UUID 和 `req_` 字母数字 ID 保留，其它头值先 SHA256。诊断 ID 不增加到发往上游的业务 headers/body。
- 尝试记录实际冻结画像 key/选择方式、最终模型/max_tokens/thinking 类型与预算/effort/stream/工具数量、匿名 session/thread、响应模型与消息、stop_reason、六类 token、partial、状态、耗时、重试原因和受控错误阶段/类型。未知字段保留 `null`；累计 usage 使用每字段最大值，5m/1h 缓存写明细不重复加入总量。
- V2 尝试的 `context.tui_body_source` 取自收到模型帧后的同次私有发送器回执。 `interactive_cli` 表示采用交互 CLI 的实际请求正文，`account_sender` 表示采用账号发送器组装的正文。两种诊断模式均可记录。历史回复、缺少确认的尝试和本地拒绝保持字段缺省。公开响应过滤私有字段。该字段不包含正文，也不代表最终 TLS 写出采集。
- 同次私有回执可携带 `context.tui_session_origin`。`live_process` 表示原进程承接工具续轮，`new_session` 表示启动时没有载入历史，`disk_resume` 表示载入已登记档案或由持久工具回执核对的恢复前缀，`external_import` 表示本次实际发布并载入外部历史。重复导入命中已有确认分叉时记录 `disk_resume`。该字段不保存文件位置、会话正文或凭据。旧记录和缺少成功模型帧的尝试保持字段缺省。
- `context.tui_instruction_location` 仅记录普通 Messages 显式非空顶层业务指令在实际选中正文的落点。系统文本为 `system`。在用户直接文本中核对完整提醒为 `user_reminder`。CLI 正文从同次认领的已组装请求核对，旧账号代发从本次实际冻结正文核对。省略、空指令、完整 CC 客户端自带身份、仅消息级 system 和缺少确认的尝试保持字段缺省。旧记录兼容缺省。指令原文不上报管理摘要或公开响应。
- 根记录包含起止时间、下游状态、最终选中账号、结果、尝试数和可选的会话字段。根状态与尝试实际上游状态分开；中间认证或签名错误不得覆盖后续尝试结果。首字节字段 `ttft_ms` 测量响应头到达耗时，不解释为首个模型文本 token。
- V2 根记录的 `context.tui_confirmed_model_responses` 仅累计同次私有发送确认的模型帧或可信上游 HTTP 错误。一条已标记的尝试仍可能发生在确认之前。已确认的准备拒绝或发送前拒绝可记录零。只有超时或传输中断的记录保持缺省。存在较早的已确认模型响应时，保留该计数。管理界面的「已确认模型响应数」与「已记录尝试次数」独立呈现。实际投递总数仍取决于后续证据。最终 TLS 写出采集维持未采集。
- `request.context.preprocessing` 记录受控 `policy` 与 `action`，动作可为 `local_policy` 或 `passthrough`。根记录在选号前冻结该值。真实上游响应继续通过实际尝试间接观测。V2 使用同次 `tui_body_source` 与模型状态区分上游和输入守卫。
- 本地拒绝、模拟和缓存命中有根记录，但无虚构的上游尝试。EOF、末帧、读取错误和 Drop 只终结一次；HTTP 200 内的错误事件与成功区分，缺用量或采样失败标记 `incomplete/partial`。发送错误不伪造上游 HTTP 状态或断言未提交。
- 下游在网关形成响应前取消时，根记录保持 `cancelled`、`status_code=null`，缺省错误阶段为 `downstream_headers`，管理详情显示「生成响应头前」。响应正文读取期间取消时沿用 `downstream_body`。已经记录的错误阶段和维护中断继续优先。列表和详情将已结束记录的空 HTTP 状态显示为「未观测」。同一记录缺少已记录尝试时，执行节点显示为「节点未观测」。上游提交状态按实际尝试及确认记录独立核对。
- V2 模型投递前的本地守卫拒绝时，已绑定事件源通过私有 JSON 首帧的 `error_source=tui_cli_input_guard` 标明来源。适用校验包括本轮 SDK 协议版本和 beta、CLI 生成的历史缓存断点和历史管理形状，以及顶层推理强度、自适应显示、固定思考预算和对应的输出上限。sender 只接受对应的 422，并在私有 HTTP 响应转发这一受信标记。管理记录保留按原预留关联的一次 CLI 尝试，根与尝试均为 `local_rejected/tui_cli_input_guard`，已确认模型响应为零，实际提交模型留空。公开响应保留既有 422、错误类型及消息。真正模型 422 仍以实际响应来源记录 `upstream_rejected/upstream_headers`。错误正文、公开请求头及提供方自定义头均不授予守卫归属。
- 兼容发送路径的历史管理守卫，以及原生路径的工具选择、历史工具图文、空结果、原始文本块和已核对的签名守卫，都在消费冷恢复许可前执行。网关收到上述受信 422 后归还已认领的原工具组，原回执仍须通过主体、会话、工具 ID 和冻结输入核对。真正的模型 422 按原消费语义收口。`verify_tui_context_guard.py --gateway <网关> --sender <发送器>` 在隔离账号容器中核对两种公开表示的同文 422，并验证恢复 CLI 能力后原冷回执仅新增一次投递、成功后重复 400。模型确实返回 422 的冷回执对照重复仍为 400、零新增。
- 本地 503 的 `error_stage` 由实际失败边界写入：选号为 `account_selection`，凭据解析为 `credentials`，V3 环境/传输绑定准备为 `runtime_prepare`，原生能力检查及原生准备拒绝为 `native_prepare`。`RequestTraceGuard::error` 保留已记录阶段；通用 `AppError::ServiceUnavailable` 缺少边界信息时回退 `gateway`，不能仅凭错误类型归为选号失败。诊断标记不改变响应、准入超时或重试行为。
- 尝试中的 session/thread/响应消息仅存带账号及标识类型域的 SHA256 前 128 位；线程前驱和响应消息使用同一消息域。只观察既有池解析结果，不能额外 resolve 或刷新 TTL；上游 session 摘要以实际最终 body 为准。
- `original_session_id` 是管理员关联客户端日志的明文例外。Claude 在入站正文解码后、会话封禁与正文策略前冻结，依次尝试既有 JSON-string/legacy 提取器、`X-Claude-Code-Session-Id`，V3 路径再接受 `X-Session-Id`。反重力 Gemini 读取 `X-Session-Id`。只保存非空白、无控制字符、UTF-8 最多 256 字节的完整值，不 trim 或截断。正文提取值异常时沿原路由并保持诊断原值未知。
- 缺少原值且有内容派生键时，在 `derived_session_id` 保存实际调度使用的 64 位小写十六进制摘要。已核验的反重力工具接续和重读在缺少原值时沿用原工具轮派生值。本地无有效键和历史缺字段记录保留空值。info/debug 均记录，重试、换号和上游映射不改写已冻结值。两字段沿用根记录 `summary_json`、管理鉴权与七天保留期。
- 除上述原始会话字段外，默认诊断摘要不持久化正文、工具参数、完整 headers、凭据、Cookie、邮箱、设备 ID、账号 UUID、完整 session 或任意 error.message。按账号显式开启的私有组装快照遵循[CC 组装后私有采集](./settings-cc-capture-and-v2-headers.md#scenario-cc-组装后私有采集)。响应模型、参数枚举及错误类型执行白名单；非标准关联头只保存散列。
- 有界异步队列容量 1024，热路径不等待数据库；每个摘要上限 16 KiB。响应观察按完整 JSON／单行／单事件各限 1 MiB，压缩 SSE 增量解码，不限制整流累计长度；编码层数、窗口及失败边界见[有界响应观察](./settings-response-events.md#scenario-messages-响应的有界事件观察)。`health.dropped_records` 统计丢弃写入事件，`write_failures` 统计写入/清理失败，`observation_failures` 统计采样/解码/解析失败尝试；均为进程内计数，重启清零，日志只输出固定文案、计数及内部 UUID。
- 模式在入口冻结，独立于诊断存储可用性；排队/在途切换沿原模式。info 在完整内容克隆与写入前关闭私有采集，429/非流式专项全文日志也受同次模式门控；上游错误普通日志只保留长度。debug 继续受账号采集资格和原专项开关限制。设置读取失败保留已生效缓存，首次装配沿 info。
- 按请求开始时间保留七天，启动及每小时后台清理；严格早于 UTC `now-7 days` 删除，等于边界保留。列表与详情只读过滤过期记录。当前进程的真实请求许可保护在途记录，终结/取消/Drop 释放；重启遗留 `in_progress` 按时间清理。已提交记录跨重启可查，进程崩溃前未提交缓冲不承诺恢复。追加表支持回滚旧程序后保留，不影响原费用表。
- 请求与尝试分别 upsert，迟到的进行中快照不得覆盖终态。SQLx Any 0.7 将无类型 NULL 参数编码为 i32；同一缓存 SQL 的可空字段先空后有值时须保持绑定类型稳定。内部非空标识/时间用字符串绑定再 `NULLIF($n,'')`，正整数账号 ID 用 i64 绑定再 `NULLIF($n,0)`；不得把这些占位约定用于允许真实空字符串或零值的业务字段。
- 分页默认 1/50，每页 1..=200；账号 ID 为正整数。关联条件最多 128 字节，并执行与写入相同的规范化。时间为 RFC3339，统一 UTC 毫秒，筛选区间左闭右开。保留期只覆盖诊断表和私有快照，服务/容器日志物理轮转沿部署配置。

> 错误矩阵、场景示例、必需测试及零块拒答诊断见 [settings-request-diagnostics-tests.md](./settings-request-diagnostics-tests.md)。
