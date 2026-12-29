---
applies_to: [services/gateway/src/service/gemini.rs, services/sender/crates/account-sender/src/agy_runtime.rs]
triggers: [AGY V2受管刷新, 原工具轮缺失, CLI执行器错误]
---

# AGY V2 受管刷新与 CLI 执行器错误识别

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
- 工具等待截止 `tool_wait_expires_at_ms = min(valid_until, now + TOOL_WAIT_SECONDS)`。有会话作用域（`scope` 非空，含不可停放的 `WebSearch` 与带会话 Gemini）且启用受管刷新时，`original.relay_enabled=True`、事件声明 `native_tui_credential_relay: true`，`valid_until = max(原快照 expires_at, refresh_snapshot.expires_at)`；否则取原快照 `expires_at`。可停放轮停放记录 `parked_tool.expires_at_ms` 复用同一值；不可停放轮仍受 `MCP_HOT_WAIT_SECONDS`（150s）热等上界约束且不落盘停放，但热续轮可携有效 `credential_relay` 跨原快照到期继续复用活进程。
- 监督器按 `(credential_generation, expires_at)` 保留最新快照：新作业取 `credential_snapshot`，热续轮取已校验的 `credential_relay`。热续轮仍以开出工具时的原快照核对归属，`credential_relay` 不改变 `credential_generation` 高水位。
- 编排器只在镜像标签 `vibebench.agy-credential-relay-protocol="1"`、V2 后端且已选内核清单含 `token_relay.py` 时写入能力位。网关只为热续轮（存在原 V2 快照）在同一准入内解析当前代次，失败只记警告、不阻断续轮；只有 `AgyOperation::Generate` 写入信封。发送器在监督器未声明 `tui_credential_relay` 时移除该字段。
- 网关收到 `AgyToolTurnMissing` 时，同一请求只处理一次：移除内存工具轮、将持久回执登记为 `source_closed`（`waiting` 转 `ready`），丢弃本次认领后重新解析续轮。显式 Messages 会话按 `closed_history` 走 `Continuation::History`，以完整历史接续；工具结果只作历史导入。其余 `tool_completion_failed`/`tool_completion_pending` 仍按 503 暂时不可用。旧网关只看到 503，行为不变。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 原生进程刷新、最新快照剩余至少 60 秒 | 本机 200，热进程换上新代次 |
| 刷新令牌不是占位值，或快照缺失、剩余不足 60 秒 | 本机 400 `invalid_grant`，不放行到真实端点 |
| `credential_relay` 属于其他账号或已过期 | 发送器信封校验失败；监督器 `credential_binding_mismatch`/`invalid_access_snapshot` |
| 受管刷新快照到期晚于原快照，且有会话作用域（含 `WebSearch`） | `tool_wait_expires_at_ms`（及可停放轮的 `parked_tool.expires_at_ms`）取较晚到期，并声明 `native_tui_credential_relay` |
| 匿名无会话轮（`scope=None`）或未启用受管刷新 | 仍取原快照到期，省略 `native_tui_credential_relay` |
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
- `test_tui_missing_turn_and_managed_refresh_relay` 另核对 `refused_at` 写入与时刻边界。`test_tui_releases_failed_session_and_keeps_submitted_prompt_guard`、`test_tui_hot_continuation_survives_expired_snapshot_with_managed_refresh_relay` 与 `test_tui_scoped_websearch_after_original_expiry_continues_hot_via_relay` 核对有会话作用域工具轮（含不可停放 `WebSearch` 与带会话 Gemini）跨原快照到期后跟随新快照并完成热续轮、匿名无会话轮与未启用受管刷新保持原快照到期。
- `test_credential_relay_binding_requires_image_label_and_registered_kernel` 核对标签、V2 与 V1 三种组合。离线用真实 AGY 1.5.20 核对：启动时剩余不足 5 分钟经本机端点刷新、热进程换上新快照、无刷新请求到达合成 Google 端点。


## Scenario: AGY V2 一轮进行中识别 CLI 执行器错误

### 1. Scope / Trigger

- 修改 1.5.20 V2 内核候选 `interactive.py` 的等待循环、CLI 日志读取、执行器错误分类，或 `TokenRelay` 拒绝归因时适用。原厂 1.5.20 没有可挂钩的 HTTP 层，模型调用错误只写在本进程 `cli-*.log` 与终端错误卡里；不实时读取时，令牌、代理、连接与上游 4xx/5xx 会卡到 240 秒（主对话/`/compact`/工具送达后）或 120 秒（轻量辅助请求）的首输出截止。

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
- AGY 账号验证/资格拦截自动暂停：网关 `gemini.rs` 收到经环境、尝试、适配修订与当前凭据代次核验的 `account_verification_required`、`account_ineligible` 或带 `https://accounts.google.com/` 验证链接的 403 `provider_permission` 时，按当前活跃状态与 `account_credential_states.generation` 条件停用账号（`status=disabled` 并写入中文 `disable_reason`），防止继续派发流量且避免旧事件覆盖重授权或人工停用；人工完成验证后在账号页启用（`enable_account`）或通过编辑接口将 `status` 切回 `active`（`update_agy_fields_locked`）均清空 `disable_reason`、限流时间与 `platform_quota` 资格/条款提示恢复。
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

