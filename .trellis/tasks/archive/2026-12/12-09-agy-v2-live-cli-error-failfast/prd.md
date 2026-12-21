# AGY V2 一轮进行中实时识别 CLI 执行错误并立即失败

## Goal

AGY V2 新轮提交或工具结果送达后，原厂 CLI 一旦已经放弃本轮（执行器终态错误），监督器在几秒内结束本轮并把受控原因交给网关，不再干等 120 秒（新轮首输出）或 240 秒（工具结果送达后首输出）截止。模型真的慢时照常等待，出站 TLS/HTTP 特征不变。

## Background

- 线上证据（US 网关 `request_diagnostic_attempts`，12-06 起）：德国节点 V2 共 4819 次尝试，48 次超过 120 秒；US 本机 2740 次，10 次超过 120 秒。其中 51 次是工具续轮：结果约 1 秒内送达原进程后零输出，直到 `first_output_timeout` / `generation_timeout`（旧版 1800 秒）。账号 27 有 15 次带 `oauth_token_expired`，均为续轮落在已过期凭据代次的原进程上。
- v1.59.0（`8dff98daf`）引入受管刷新 `token_relay.py`，令牌过期这一主因已有根治；但其他执行器终态错误（代理、DNS、TLS、连接、上游 401/403/5xx、本机刷新端点拒绝）仍只写在 CLI 日志里，照样会卡到截止。
- 现状（`agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/`）：
  - `interactive.py` `_wait()` 只在会话档案出现 `ERROR_MESSAGE` 步骤（`agy_tui_native_error`）或 PTY 出现 400 错误卡且日志一致（`_model_input_error`，`ModelInputError`）时提前失败；后者还要求 `owner` 已出现（`interactive.py` `_wait` 中 `if owner and not answer and terminal.has_error_card`）。
  - `Terminal.advance()` 在 PTY 输出含 `Error ID:` 时置 `has_error_card`，但只用于核对 400。
  - `AttemptDiagnostics.failure(error, cursor)` 能从本轮 `cli-*.log`（`_log_cursor` / `_current_log_lines`）识别 `oauth_token_expired`、`model_dns_error`、`model_tls_error`、`model_proxy_error`、`model_connection_error`、`model_io_timeout` 及 401/403/429/500/503/504，但只在超时或取消之后调用；传输类行未命中已知标记时直接跳过，不产生任何码。
  - `_log_cursor()` 在日志目录或文件尚不存在时返回 `None`，此后本轮既不能识别日志错误，也不能核对 400 错误卡。
  - `tui_supervisor.py` 失败收口先 `actor.close()`，再判定工具续轮恢复资格，并把 `diagnostic.upstream_error()` 投影为 `upstream_error`；网关（`gemini.rs` `Some("error" | "cancelled")` 分支）按 `upstream_error` 返回供应商错误，429 触发额度刷新。
  - `token_relay.py` 在快照缺失或剩余不足 60 秒时对刷新回 `400 invalid_grant`，这一事实不进入任何诊断。一个监督器共用一个 relay，同一监督器只服务一个账号。
- CC V2 对照：受管 Mod `images/account/tui-direct-mod/hooks/engine.js` 在 CLI 进程内的 `http.fetch` 钩子把每次模型请求的 HTTP 状态回报 sender，所以上游错误当场可见。AGY 1.5.20 是 Go 程序，没有等价钩子；在 relay 中解密 `cloudcode-pa` 会改变出站指纹，不采用。

## Requirements

### R1 一轮进行中实时读取本轮 CLI 日志并快速失败

- 新轮提交（`ask` → `_wait`）和工具结果交付（`resume_tools` → `_wait`）期间，监督器按固定节奏读取本轮日志坐标之后新增的完整行；PTY 新出现 `Error ID:` 时立即读取一次。
- 本轮新增的执行器终态行（`errorreport.go ... agent executor error: generating and executing: ...`）出现，且 CLI 已经回到编辑器（新 `Error ID` 的错误卡加空编辑区）或之后在固定宽限内没有新的模型输出时，以 `agy_tui_native_error` 结束本轮，诊断记录受控 `error_code`，可核验的上游状态走现有 `upstream_error` 投影。
- 原厂自动重试行（`run.go ... Run: attempt N failed ..., retrying in ...`）不触发失败，只保留现有诊断事实；CLI 自己的重试继续。
- **边界 B1（400 不误杀）**：400 执行器行（`Error 400 ... Status: INVALID_ARGUMENT|FAILED_PRECONDITION|OUT_OF_RANGE`）通常先于 PTY 错误卡落盘。监督器在宽限内继续等待错误卡并走原 `ModelInputError` 路径，保留 400 状态与公开字段；宽限到期仍无错误卡时才按执行器错误失败，诊断为 `provider_rejected_input`，不新增公开 400。
- **边界 B2（冷启动与无 owner 不漏检）**：提交时还没有日志文件（`error_cursor=None`），或坐标指向旧进程的日志时，后续出现的本进程新日志从文件开头读取；实时检测和 400 错误卡核对都不依赖会话档案里是否已出现本轮 `owner`。
- **边界 B3（未列举终态行兜底）**：未命中已知分类的执行器终态行（例如刷新被拒的 `invalid_grant`）同样快速失败，诊断兜底为 `cli_execution_error`。只排除已有其他收口的两类：`context canceled`（本服务中断原轮的回执）和 `model output error:`（空输出由会话档案路径处理，建议轮允许留空）。
- 只采纳本轮坐标之后、同一文件（设备与 inode 一致）的行；日志轮换、读失败时退回现有超时行为，不误判。本轮之前的旧错误行和旧 `Error ID` 不触发失败。

### R2 本机刷新端点拒绝进入诊断归因（用户决定：只做归因）

- `TokenRelay` 拒绝刷新（快照缺失或剩余不足 60 秒）时记录拒绝时间。本轮因令牌错误（`oauth_token_expired` 或刷新被拒的终态行）结束、且本轮开始后 relay 有拒绝记录时，诊断码为新受控码 `managed_credential_unavailable`（网关尚未送来可用凭据）。
- 快速失败本身由 R1 的日志检测负责；relay 不按进程拆分监听，原生进程启动参数不变。离线实测 relay 拒绝刷新后 CLI 确实写出终态行；若实测 CLI 不写错误行而卡住，再回到规划讨论升级为按进程监听。

### R3 合同与制品

- 新增受控诊断码 `managed_credential_unavailable` 同步网关 `services/gateway/src/service/diagnostics/agy.rs` 白名单与 `apps/web/src/components/RequestDiagnostics.vue` 文案。
- 改动 `agy-candidates/tui-1.5.20/` 后按 `deploy/flower2api/agy_artifact.py prepare-registration` 重建登记包，同步 `services/orchestrator/agy_kernel_release.py` 摘要、长度与 `deploy/flower2api/SYSTEM-UPDATES.md`。
- 同步 `.trellis/spec/gateway/backend/service-architecture.md`「AGY V2 受管刷新与原工具轮缺失」及相关反重力续轮合同。

### R4 并入的两个线上 409/503 修复（增量范围，由会话 vibecoding-bench-49 转达用户要求，代码已逐条核实根因）

- **R4.1 发「继续」走独立历史必现 503**：`gemini.rs` 首次 `send_agy` 在认领同时为独立历史（`independent_history`，例如原热轮缺失时 `begin_history` 的 `missing_hot_turn`）和独立追问时，同时声明 `tui_history_fork` 与 `tui_tool_followup`，发送器 `runtime_transport.rs` 提交校验直接返回 400，网关投影为 503。`ContinuationClaim::tui_tool_followup()` / `tui_tool_history_verified()` 在独立历史时返回假，首次提交与重发共用该规则。
- **R4.2 提交前首输出超时取消导致同文重试连续 409**：`tui_supervisor.py` 提交前（`may_have_submitted=False`）分支在网关首输出超时取消（`timeout_cancelled`）时也写入取消回执，同文重试命中 `AGY_TUI_TURN_CANCELLED`。网关超时取消不写回执，用户取消保持原拦截。
- **R4.3 热对话跨初始令牌有效期后工具等待截止已过去引发 409**：`tui_supervisor.py` `follow()` 用开出工具时冻结的原快照 `expires_at` 计算 `tool_wait_expires_at_ms`，受管刷新已让原进程换上新代次后，超过初始有效期的工具轮发出过去时间戳，网关立即判定回执到期并取消健康热进程。协商受管刷新且工具轮可停放（`original.parkable`）时，等待截止取 `max(原快照到期, 最新受管快照到期)`，停放记录复用同一截止。原快照到期后回填由网关 `park_tui` 停放原作业，并以当前凭据按历史接续（`original_tui_snapshot` 在历史模式不参与校验）。
  - **限制**：不可停放的工具轮（无显式会话、Gemini 协议或含 WebSearch）的回填仍须校验原快照，等待截止保持原快照到期，行为与改动前一致；本次不放宽原快照校验（Check-All CHK-001，修复见 `877f09fde`）。

## Acceptance Criteria

- [ ] 工具结果送达后 CLI 写入执行器终态错误（令牌过期、本机刷新被拒、上游 401/503 等），公开请求在错误写入后约 5 秒内以错误收口，而不是 240 秒 `first_output_timeout`；诊断 `error_stage` 不再是 `first_output_timeout`，`agy_tui_diagnostic.error_code` 为对应受控码。
- [ ] 新轮提交后同类错误同样约 5 秒内收口，而不是 120 秒首输出截止。
- [ ] B1：400 参数错误仍以原 `ModelInputError` 收口，公开状态与字段和改动前一致；仅有 400 日志行而无错误卡时宽限后按执行器错误失败，不新增公开 400。
- [ ] B2：提交时无日志文件或坐标指向旧日志、以及本轮 `owner` 尚未写入档案时，终态错误与 400 错误卡仍被识别。
- [ ] B3：未分类的执行器终态行（含 `invalid_grant`）快速失败并记 `cli_execution_error`（relay 有拒绝时记 `managed_credential_unavailable`）；`context canceled`、`model output error:` 行不触发失败。
- [ ] 仅有 `retrying in` 重试行、或模型慢但最终出字的轮次行为不变；本轮之前的旧错误行和旧错误卡不触发失败。
- [ ] relay 拒绝刷新的离线实测：CLI 写出终态行，本轮数秒内失败，诊断为 `managed_credential_unavailable`。
- [ ] 失败收口后的工具续轮恢复、回执防重与现有 `agy_tui_native_error` 路径一致，不新增 409/400 出口。
- [ ] 出站请求仍由原厂 CLI 经原 TLS 发出，`cloudcode-pa` 流量不经本机解密。
- [ ] 制品测试、网关诊断测试、前端构建与真实 AGY 1.5.20 离线回环通过，登记摘要已更新。
- [ ] R4.1：独立历史的认领不再同时声明原会话追问，首次提交不被发送器以 400 拒绝（`tui_uncertain_tool_receipt_requires_original_results_until_source_closed` 覆盖）。
- [ ] R4.2：提交前被首输出超时取消后同文重试正常完成；用户取消后同文仍返回 `agy_tui_turn_cancelled`（`test_tui_releases_failed_session_and_keeps_submitted_prompt_guard` 覆盖）。
- [ ] R4.3：协商受管刷新、工具轮可停放且最新快照到期更晚时，工具等待截止与停放记录跟随最新快照；不可停放或未协商时仍以原快照为准（同一测试覆盖）。

## Out of Scope

- 改短 120 / 240 秒截止（线上有 7 次首输出在 123–230 秒的正常慢模型）。
- 在 relay 里终止 `cloudcode-pa` TLS 以读取上游 HTTP 状态；relay 按进程拆分监听。
- 对 CLI 内部 429/5xx 自动重试提前打断或换号。
- 改变 `upstream_error` 到公开状态的映射（沿网关现有投影）。
- 账号 26 在 12-07/12-08 无错误码的周期性 `generation_timeout`（原因未确认，单独排查）。
- 任务 `12-08-agy-v2-session-error-hardening` R3 的续轮恢复策略本身（本任务复用其收口路径）。
