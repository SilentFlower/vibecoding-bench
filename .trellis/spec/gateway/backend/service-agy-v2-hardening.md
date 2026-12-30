---
applies_to: [services/gateway/src/service/gemini.rs, services/gateway/src/service/agy_account.rs]
triggers: [AGY V2续轮防死锁, 显式会话头, Gemini历史工具分叉, AGY封禁]
---

# AGY V2 续轮防死锁、会话头、历史分叉与账号封禁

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
- **诊断白名单扩展与 `count_tokens`**：`diagnostics/agy.rs` 贯通 9 项受控诊断子码（`native_tool_wait_expired`、`native_tool_rejected_locally`、`unverified_user_media`、`unverified_duplicate_planner`、`unverified_planner_source`、`unverified_planner_model`、`unverified_internal_tool`、`unverified_empty_output`、`unverified_planner_shape`）及 `pre_write_stage`、`checkpoint_resume`（`upgrade`/`upgrade_tool`/`parked_tool`/`rollback`）、`shadow_fork`（`exact`/`tail`）、`shadow_clone_ms`、`shadow_fork_fallback` 投影，未知值一律过滤丢弃。`gateway.rs` 对 Gemini 协议兼容本地 `count_tokens` 估算；`agent_summary.rs` 统一 workload/cron 作用域与多行摘要规范化。
- **AGY V2 断连写前取消与单槽主会话检查点回滚（跨层契约）**：
  - **写前断连取消与同锁订阅**：仅对 `text_history && transport.is_agy_tui() && !submission_progress && previous_tui_tool.is_none()` 且主连接与全部重读者均断开时触发（`wait_pre_write_detached()` 在 `biased;` 的 `reader.next()` 之后，保证已缓冲 `prompt_write` 优先消费；严禁覆盖停放冷回填与热工具续轮）。`ToolReplay::try_subscribe_text_history` 与 `try_mark_closing_if_no_readers` 共用 `frames` 锁杜绝订阅/收口 503 竞态；复用 `AGY_FIRST_OUTPUT_TIMEOUT` 可重试取消头（零 `services/sender/` 协议变更），`reconcile_normal` 收到可信 `rejected(before_send=true)` 立即置位 `unsent_rejection` 跳过冗余终态对账并 `restore_unsent()`；监督器在进入 `_turn()` 前遇带可重试标记取消统一签发 `BeforeSendRejected` 避免落盘 `cancelled/` 墓碑。
  - **单槽主会话回滚与防破坏边界**：主会话 `ready` 写前按「先失效旧 `restore.json` → `mode=ro, timeout=0` 校验 `(step, 15, 3)` 备份 → 原子发布」维护单槽 `rollback/`。仅覆盖已收口 `ready` 历史失配或带工具入站且无 `functionResponse` 的 `parked_tool` 失配（保留 `timed_out_input`/`cancelled`/`unresolved`/`recovery-` 优先级，严禁无工具请求借回滚覆写带工具主工作区或有效停放）。首次回滚 `rollback_from` 推迟至 PDF 预检、历史校验、工位获取、旧热进程退役与 `ImagePool.acquire()` 全部通过后再复验备份库完整性并原子换库、截断三份转录及清除 `1.6.1` `logs/chunks/`；换库前失败撤回哨兵 fail-open 退回 `agy_tui_history_mismatch`，换库后故障保留 `applying.json` 阻断 `_select_shadow_fork` 借用并在下轮由 `rollback_pending` 幂等补完，成功时记 `checkpoint_resume="rollback"`。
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
| 可信 V2 写前拒绝 `agy_tui_execution_failed` 同时带 `pre_write_stage=attach_images` 和非负整数 `attachment_expected` | Gemini 与 Messages 均返回 `AgyAttachmentStalled`（502），提示重试当前消息。网关不重发。计数缺省时沿用原错误投影，详见[写入前恢复合同](../../orchestrator/backend/v3-agy-v2-governance-and-recovery.md#scenario-agy-请求写入前的凭据与附件恢复) |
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

