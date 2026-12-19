---
applies_to: [services/gateway/src/service/gemini.rs, services/gateway/src/service/diagnostics.rs]
triggers: [AGY请求记录, 受控阶段采集]
---

# AGY 多平台请求记录与受控阶段采集合同

## Scenario: AGY多平台请求记录与受控阶段采集

### 1. Scope / Trigger

修改Gemini诊断观察、请求记录查询、工具晚收口、AGY阶段快照及筛选迁移时适用。复用现有DiagnosticsStore、管理接口和四页签详情；CC UsageCapture及费用表继续沿原合同。

本节同时约定 AGY V2 通过 TUI 返回正文或工具调用时，请求记录如何呈现本轮完成状态。

### 2. Signatures

- `RequestDiagnostic.context`与`AttemptDiagnostic.context`为可缺省的`DiagnosticContext`。根冻结`platform/entry_protocol/requested_model`；尝试记录`kernel/kernel_version/source_sha256/submitted_model/response_model_version`、凭据/环境/worker代次及原生会话。
- `GET /admin/request-diagnostics`追加`platform/entry_protocol/kernel_version/requested_model/actual_model`；与原account_id、时间、结果及关联ID组合。`platform=claude_code|antigravity|history_unknown`，协议为`anthropic_messages|gemini|history_unknown`；模型及版本为最多128字节的安全标识。
- V2 尝试的 `context.kernel_version` 来自该预留实际发送模型请求的 CLI 工作进程。旧回执跟随原工作进程的版本；历史尝试缺少证据时版本留空。
- `gateway.request-records.6`由`request_records_schema.rs`定义：根表追加可空TEXT列`platform/entry_protocol/requested_model`，尝试表追加`platform/kernel_version/actual_model`及对应查询索引。步骤1—5保持原摘要，发布精确源码映射同步。
- `RequestDiagnostic.context.replay_of_request_id`为可缺省字符串，关联已受理工具续轮的 HTTP 根 UUID。
- `AgyAttemptTrace::tool_finalized(status)`只更新工具结果；`finalized(status)`仅由已核对的`job_finalized`调用，限定更新`control_state/control_observed_at`。
- AGY V2 `AttemptDiagnostic.context.agy_tui_timing` 按本次尝试记录可选的 `worker_acquired_ms`、`prompt_write_ms`、`tool_results_delivered_ms`、`public_output_ms`、`late_output_ms` 和 `recovery_attempts`。请求详情在处理链路展示这些时间点和私有响应头、首次有效输出。
- `GET /admin/request-diagnostics/:request_id` 中的尝试可带 `context.agy_tui_diagnostic`。原生侧计时字段为 `prompt_written_ms`、`pty_output_after_write_ms`、`cli_input_ms`、`native_model_step_ms`、`native_output_ms`，均为可选非负整毫秒。另有可选的非负整数字节数 `pty_pending_input_bytes`、固定 Linux 进程状态 `cli_process_state`、`error_code` 和 `provider_http_status`。
- AGY 根 `context.agy_session_source` 可为解析器选中的固定头名、`metadata.user_id` 或 `derived`。请求详情概览展示来源。发送前已核验拒绝并转分叉时，`context.input_rejection_reason` 只跟随原尝试，原尝试的 `native_model_calls=0`。
- AGY 尝试的 `context.system_prompt_policy` 增加三个可选布尔值。`client_extensions_configured` 表示准入账号的选择。`client_extensions_present` 仅在第四档生效时记录网关是否组装了消息级提醒。`client_extension_checkpoint` 仅在受信回执确认登记时记为 `true`。实际系统段按该回执的 `source` 展示。摘要只保存受控元数据。
- 列表支持 `outcome=completed`。列表与详情中的根请求及末次尝试可返回 `outcome: "completed"`。
- 管理采集沿`GET /admin/request-diagnostics/:request_id/captures/:attempt_id`。受信内部读取为`GET /internal/v3/native-captures/:account_id/:attempt_id?platform=antigravity`；独立入站发布为`POST /internal/v3/agy-ingress/:account_id/:attempt_id`，正文精确包含`environment_generation:StrictInt`与`ingress:dict`。

### 3. Contracts

- 每个已鉴权生成HTTP建立一根；HTTP根UUID与实际提交attempt UUID独立。在真实私有发送边界计尝试；准备拒绝为零，传输未知保持未知。认证恢复沿一根创建独立尝试，标记oauth_recovery并保留每代凭据和同HTTP策略。
- 平台按实际入口冻结。AGY 调用 Claude 模型仍为 antigravity，内核版本取原尝试的受信身份。已退役的 1.5.9 历史记录继续按原版本展示。历史 context 缺失保持未知。五类筛选在 SQL 中执行，`history_unknown` 覆盖缺失事实。`counts` 只移除结果维度，保留其余条件及服务端分页。
- 工具下一HTTP从已验证ToolTurn取得前驱根与attempt。工具状态与物理控制终态分别观察；工具已完成后控制仍可未知或失败。提前原生error/cancelled只终结所观测的模型尝试。仅实际job_finalized登记控制收口；重复回执保持首次状态和时刻。限定补写保持原HTTP结果、起止时间和尝试数。
- 对 V2 TUI 的流式响应，管理查询按同一请求末次尝试的可见正文或工具调用、原生完成事件和作业完成回执判断本轮完成。缺少模型停止原因时，管理端显示「已完成」，详情显示「模型停止原因 · 未上报」。筛选、分页与异常计数使用同一分类。原模型帧、用量及持久化的原始结果保留各自来源。
- 工具回填重读保留自身 HTTP 根和状态，记录原账号及 `replay_of_request_id`。成功重读标记 `cache_hit`，已发 SSE 响应头后读到错误终态标记 `incomplete`。重读根的尝试数为 0，源用量归原发送。响应帧在网关内存随原截止回收，诊断不保存额外的响应副本。
- 源用量来自Gemini usageMetadata，输入/输出/缓存读取/思考/总量分别保留，累计字段取最大值。缺省为未知，真实零保持零。原始用量最多32字段、每数组32项及4096字节，字符串扩展被移除；缺失必要计数、畸形或截断标记不完整。源模型版本使用安全标识。私有响应头耗时标记agy_account_sender来源；首次有效输出另计。
- AGY 请求用量短窗和长窗的空 token 聚合经文本类型传递，读取时还原为未知。`0` 保留为真实计数。请求数、已知累计用量和缺用量请求数各自统计。
- 摘要仅存显式元数据、受控状态及账号域工具散列；正文和工具参数留在权限控制的内容视图。模式在HTTP入口冻结，debug与账号目录共同决定采集；同HTTP恢复复用原策略。诊断队列及采集故障只形成缺口，保持原业务提交、重试、字节及许可语义。
- AGY V2 的阶段时间由已核对尝试、环境、修订及凭据代次的私有回执填充。登记前拒绝可在同一受信回执携带 `capture_status`。`queued` 配合 Debug 脱敏完整正文策略时，管理端使用根请求关联查询拒绝入口。可信凭据修正前的拒绝归原尝试，实际重发使用独立尝试。
- AGY V2 的 `agy_tui_diagnostic` 可选保存原生侧写完提示、核对输入、观察模型步骤和首次有效输出的单调耗时，以及受控错误码和有证据的上游 HTTP 状态。失败或收尾回执按原尝试、账号、环境、凭据代次和适配修订核验。晚到摘要沿尝试限定字段补写，保留公开状态及原生控制终态。
- `agy_tui_diagnostic.checkpoint_resume` 只接受 `upgrade`、`parked_tool`、`upgrade_tool`。来自原生对话副本通过加载核验后的写前回调，表示本机采纳的恢复路径。历史缺省时隐藏。实际缓存量单独读取模型账本。
- 请求链路按尝试显示 `agy_tui_diagnostic`。仅 `history_seed_ms` 为非负整数时接纳 `history_seed_reason` 的 `mcp_upgrade|parked_tool|history_fork|auxiliary|stop_history|external_history`。只有已完成且 `history_closed.request_id` 匹配的作业才记录 `tool_park_reason=requested|hot_wait`。新增完成的原生 `CHECKPOINT` 报告 `checkpoint_step`。历史缺省隐藏，真实零值保留。
- 原生工具失配的诊断子原因使用固定 `native_tool_*` 码，记录结构、声明、计划、会话、进度、轨迹、绑定或调用方信箱缺失。已核验的上游状态随受信失败事件投影，取本次日志游标之后的错误。诊断保留规范状态和受控分类。
- `pty_output_after_write_ms` 是从本次原生尝试开始，到完整写入后首次读到终端字节的单调耗时。终端字节可能包含重绘。`pty_pending_input_bytes` 和 `cli_process_state` 是写完后仍无本轮输入确认的取消或到期轮在清理前的可选采样。状态只接受 `R`、`S`、`D`、`T`、`t`、`Z`、`X`、`I`。请求链路按字段存在展示，零字节保留。采样在普通日志模式同样可用。
- `agy_tui_timing.public_output_ms` 从网关本次发送尝试计量，取首个有效帧进入本次公开响应通道的时刻。重读缓存、控制帧、用量帧和未进入公开通道的结果各自保持原有语义。原厂出站证据和上游首包耗时分别显示。可信的上游 HTTP 回执可确认模型出站，上游首包耗时仍缺省。
- 已收到本轮受信失败摘要时，网关可先向调用方交付业务错误，再在原私有响应流内限时等候物理收口。统计依据为各自的公开响应和同作业认证回执。
- 快照来源分别为gateway_http_ingress/http_logical_bytes、decoded_gemini_input和cortex_submission/native_cascade_prompt_sections。原始HTTP长度/摘要在脱敏前计算；显示副本脱敏重复秘密。入口保留既有captured_at_ms；入站旁路缺失显示unavailable。最终TLS线字节沿未采集状态，不以Cortex提交替代。
- 私有快照位于固定账号环境的flows/api/agy-prepared/snapshots及ingress/snapshots；读取先核对持久请求/尝试/平台，再核对唯一AGY环境和文件归属。服务Bearer、代次、标准UUID、目录FD、NOFOLLOW、单硬链接、0600文件、白名单和七天期限共同保护。读取保持环境休眠，管理响应no-store。
- 正文预览共享2MiB，头128KiB，单快照6MiB；每账号原生/入口快照及历史调试材料共同计入1GiB。共享非阻塞文件锁串行容量淘汰，空间不足丢弃采集。后台按实际AGY映射清理过期快照；历史原始目录仅在账号匹配、worker已退役且过期后清理。新原始执行材料沿临时worker目录与原关闭清理。
- SQLite凭据CAS提交及限定诊断补写在读取前取得写入权限，避免并行诊断写入引起BUSY_SNAPSHOT；CAS条件和RT所有权保持。双库投影沿稳定Any绑定；旧程序compatible_newer读写在隔离库验证。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| AGY调用Claude / 401恢复 | 平台保持AGY / 同根独立尝试与凭据代次 |
| 工具完成后退役失败 / 原生取消先于idle | 工具结果独立 / 实际作业回执前控制未知 |
| 已发首输出后发生流错误、取消、工具仍在等待或回执归属错配 | 保留原始异常或等待结果 |
| 重复物理回执 / 工具晚补写 | 保留首次控制状态及时刻 / 原HTTP时间和结果保持 |
| 重读原工具续轮 / SSE 尾帧失败 | 关联原根、零次额外尝试 / HTTP 状态保留并记录 `incomplete` |
| 缺失context / 缺失用量 / 真实0 | 历史未记录 / 未观测及partial / 显示0 |
| 旧内核缺少扩展登记回执或历史记录缺字段 | 保持未知。网关组装状态和内核登记状态分别展示 |
| 非法筛选 / 非法代次或附加字段 | 管理查询400 / 内部DTO422或旧代次409 |
| 匿名 / 错请求或账号 / 链接或越界 | 鉴权拒绝 / 归属拒绝 / 受控采集失败 |
| info / 账号关闭 / 文件缺失或过期 | 摘要 / 已关闭 / missing或expired；读取不触发模型 |
| 入站发布超时或旧组件不支持 | 缺口可见，业务继续原单次提交 |
| 送达确认后处于首输出等待 / 首输出已超期 | `ping` 和送达耗时可观测 / 超期后观察到的有效帧单独记录 |
| 诊断归属错配 / 已知上游错误码与 HTTP 状态不匹配 | 忽略错配摘要 / 仅保留可信的阶段耗时 |
| 原厂准备后静默或仅报告本地 OAuth 过期 | 保留实际阶段和本地错误。模型出站、上游状态和首包耗时显示未观测 |
| 终端为规范模式、采样失败或旧尝试缺少记录 | 省略未取得的采样字段。其余阶段和结果照常保存 |
| 同时存在快照匹配与回退记录 | 详情优先显示回退。实际读数取源用量 |

### 5. Scenarios and Examples

- 正常：管理员以platform=antigravity和requested_model查询一次401恢复，查看同根两次凭据代次、源用量及冻结策略，再按原attempt读取独立阶段。
- 边界：工具HTTP已成功，tool_turn_finalized表示工具完成；排空期间control_state保持未知，实际job_finalized=error后仅控制显示失败，原HTTP结果和耗时保持。
- 示例：固定 1.5.20 旧记录带首输出、原生完成事件写回的 `submitted_model`、档案 `gemini_usage_metadata` 和同一作业的完成回执，可识别为「已完成」。只有 HTTP 200、部分文字或 token 数时，保留原分类。
- 例：回填请求 A 产出下一轮工具调用，重复 HTTP B 在原截止内得到同一响应。查询 B 的 `context.replay_of_request_id` 可定位 A 的实际尝试。
- 第四档的原生 Gemini 请求可同时记录 `source="cortex_native_default"` 和 `client_extensions_present=false`。用账号勾选状态推断内核已登记会误报。应单独核对 `client_extension_checkpoint`。
- `{"history_seed_ms":0,"history_seed_reason":"auxiliary"}` 表示辅助轮导入耗时为零。用输入骤减反推压缩容易误判，应核对新增压缩步骤。
- 错误用法：工具完成时写入物理completed，或把每帧累计token求和。正确处理：分离工具和job回执，源计数取最大值并保留未知。
- 首输出等待到期时，根请求可为 503，尝试保留账号发送器的 200，实际作业终态为已取消。上游限流时，详情另列经原厂回执确认的 429。将私有 200 用作上游状态会抹掉这一区别。
- 清理前队列为零表示采样瞬间队列为空。原厂是否确认本轮输入继续看 `cli_input_ms`。已读到的终端字节与原生模型步骤分别观测。

### 6. Tests Required

- `verify_request_detail_design.py` 核对旧记录、零值与快照回退优先级。`tui_diagnostic_projects_shadow_fork_fields_and_filters_unknown` 核对字段白名单与作业归属。
- `verify_agy_native_loopback.py --client-extensions` 与 `verify_request_detail_design.py` 分别核对三个状态的来源、缺省展示和系统段来源。
- `tui_completion_requires_visible_output_and_matched_receipts` 核对正常输出与串线回执；双库存储合同核对旧记录、新记录、异常筛选和原始摘要。浏览器 `verify_request_detail_design.py` 核对列表颜色、结果筛选及详情停止原因。
- `tui_diagnostic_survives_a_finished_http_attempt` 核对迟到补写仍保留原 503、拒绝错归属与剔除原始文本和非法采样。双库存储合同核对重复及错账号补写。浏览器核对迟到输出、零毫秒、零待取字节、清理前进程状态与独立上游状态。
- Rust诊断/存储覆盖双库组合筛选、全量计数、历史未知、真实0、重复源用量、限定晚补写及并行凭据CAS。顺序测试覆盖工具完成后控制失败、取消先于回执、重复回执及HTTP起止保持。
- test_agy_capture及test_agy_capture_api覆盖三种来源、重复秘密、入站时间、共享预算、过期清理、活跃保护、链接/硬链接、嵌套白名单、服务鉴权和环境代次。
- `verify_agy_native_loopback.py --parallel-tools` 核对并发重读、响应后重读的 SQLite 原根关联及零尝试，并确认原根记录一次接续模型尝试。
- verify_agy_gemini.py核对真实HTTP/SQLite与合成发送器；verify_agy_native_loopback.py --homoglyph独立核对固定原版、本地TLS/MCP、真实尝试及入站旁路；--capture-off验证关闭路径。真实外部模型预算为0。
- verify_agy_request_records.py --image <固定测试镜像> --baseline <旧网关副本>验证5→6、重复迁移、旧程序读写及真实UI/API/SQLite；verify_management_ui.py保持CC旧视图、迟到回包与移动端回归。窄屏截图先等待弹窗实际宽度并断言左右边界。
