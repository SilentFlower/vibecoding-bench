## 技术方案设计：AGY 首轮侧路 409、WebSearch 断流 502、流提前 EOF 409 修复与 `edited_history` 诊断

> 状态：已通过 1 轮写前物理只读红队审查（`rt-mxzz5z0g-f4ace1`，Codex）并按源码核验全部收紧 4 项 P0、3 项 P1、1 项 P2。

### 1. 现有约束与真实锚点

#### 涉及模块与真实符号
- **Bug-1（首轮无工具侧路抢占主会话）**：
  - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py`：`TuiSupervisor.submit`（`side_candidate` 判定、`checkpoint_scope` 与 `self.attached` 锁定、`mcp_upgrade`、`TurnJob` 登记）、`TuiSupervisor._history_workspace`、`TuiSupervisor._remember_history_workspace`、`TuiSupervisor._choose`、`TuiSupervisor._turn`（`session.json` 写 `phase='active'`）。
  - 关联打包登记：`services/orchestrator/agy_environment.py`、`services/orchestrator/agy_kernel_release.py`（重建双 V2 登记包）。
- **Bug-2（AGY WebSearch 取消/失败残留 `None` 回执）**：
  - `services/gateway/src/service/gemini/websearch.rs`：`SearchRequest::submit`、`read_receipt`、`SearchFailure::{ClearReceipt, KeepReceipt}`、`SearchTurn`、`Receipts`。
  - `services/gateway/src/service/gemini/execute.rs`：WebSearch 重读占位分支（`agy_search_replay_unavailable`）与 `search.submit(...)` 调用点。
- **Bug-3（工具续轮私有流提前 EOF 误锁 `failed` 409 + 诊断阶段误标）**：
  - `services/gateway/src/service/agy_runtime.rs`：`Controller`（`requests`、`active`、`closed`、`dispatch`、stdout reader 退出清理）、`AgyPool::cancel`、`CancelOnDrop`。
  - `services/gateway/src/service/runtime_transport.rs`：`PreparedTransport::cancel_agy`、`agy_cancel`、`AGY_FIRST_OUTPUT_TIMEOUT`。
  - `services/orchestrator/cluster_transport.py`：`_CANCEL_PATHS`、`_CONTROL_PATHS`、`_CONTROL_READ_TIMEOUT = 15`、`_INVALIDATE_ERRORS = (ConnectError, ReadTimeout)`（硬约束：单次控制请求全流程必须严格远小于 15s，否则触发按 PID 强杀 SSH 隧道连坐同环境并发活流）。
  - `services/gateway/src/service/gemini/driver.rs`：`EventReader::next`、`drive`（流提前 EOF 返回 `AGY原生作业提前结束`、取消与终态收口等待循环、`orphaned`/`retry`/`failed` 结算、`job_close_matches`、`tui_tool_delivery_matches`、`tui_recovery_exit`）。
  - `services/gateway/src/service/gemini/replay.rs`：`ToolReplay::mark_closing`、`is_closing`、`wait_terminal`。
  - `services/gateway/src/service/gemini/execute.rs`：`diagnostics::error_stage("account_selection")`、`service.continuation_with_scope(...)` 以及 `SchedulingConflict` 重读 `service.continuation(...)`。
- **`edited_history` 差异诊断**：
  - `services/gateway/src/service/gemini/planning.rs`：`continuation_with_scope`（`foreign_history`、`edited_history`、`different_live_input`、`orphaned`、`source_closed` 分支）与 `Continuation::History`。
  - `services/gateway/src/service/gemini/tool_matching.rs`：`match_tool_turn`、`messages_prefix_parts`、`gemini_prefix_turn_matches`、`json_matches`。
  - `services/gateway/src/model/request_diagnostics.rs`：`DiagnosticContext`（持久化在既有 `summary_json` 中，零迁移）。
  - `services/gateway/src/service/diagnostics/agy.rs`：`AgyAttemptTrace::continuation_path`。

#### 遵循的 `.trellis/spec/` 不变量
- `.trellis/spec/gateway/backend/service-agy-tool-turns-contracts.md`：
  - `orphaned` 结算**必须**以同账号、同环境代次、同尝试且已验证来源的真实 `job_finalized`（及热续轮所需的 `tool_results_delivered` + `tool_history_ready=true`）为前置证明，严禁在远端执行态未知时猜测收口，守住防双投红线。
  - 旧发送器滚动升级兼容：新增控制头须可被旧发送器静默忽略并返回既有 `204`，网关按旧语义 fail-closed 处理。
- `.trellis/spec/gateway/backend/service-agy-messages-and-websearch.md`：
  - HTTP 200 仅交付经核验的 `SearchReceipt`，绝不对失败/取消/空回执作业返回 200；本次在确保防重复执行前提下收窄第 30 条防重占位范围并原地更新活规范。
- 诊断隐私红线：`DiagnosticContext` 严禁写入用户正文、工具输入/输出原文、凭据或任意原生事件体，仅允许受控枚举、索引与字节数元数据。

---

### 2. 方案对比（最简基准 vs 完整方案）

#### 2.1 Bug-1：首轮无工具侧路抢占主会话

| 维度 | 方案 A：网关 `intercept.rs` 将所有单轮无工具请求直接无绑定剥离 | 方案 B（推荐）：监督器 `tui_supervisor.py` 为 `side_candidate` 分配独立隔离工作区 `_digest([scope, 'no_tools', model])` + 跨工作区同文防重 |
| --- | --- | --- |
| 核心思路 | 在 `agy_messages_session` 对 `messages.len()==1 && tools.is_empty()` 直接 `without_binding()` | 保留网关会话传递；在 `TuiSupervisor.submit` 中将 `side_candidate` 路由到按模型隔离的 `no_tools_scope = _digest([scope, 'no_tools', model])` 并设 `history_origin = scope`；**分流前在公开 `scope` 上双向核对所有在途作业（主工作区 + 侧路）的同文互斥，并核对主目录与 `no_tools_scope` 的 `cancelled`/`unresolved` 回执及 `session.json` 遗留 `phase='active'` 未决态** |
| 改动范围 | `intercept.rs`（~10 行） | `tui_supervisor.py`（~40 行）+ 单测 + 重建双 V2 内核登记包 |
| 优点 / 风险 | ❌ **实证硬伤**：1）合法纯文本多轮第 1 轮不落检查点，第 2 轮必然 `cr=0` 冷灌；2）丢失同文并发重试防重 | ✅ 1）新会话首轮无工具侧路与带工具主对话完全并行，零 `409`、零 `mcp_upgrade` 污染；2）合法纯文本第 2 轮通过既有 `_history_workspace` 精确命中第 1 轮热工作区缓存；3）主作业/侧路双向同文互斥 + `session.json` `active` 核对彻底堵住工具声明变化或崩溃重启绕过防重 |
| 取舍结论 | ❌ 放弃（破坏合法纯文本缓存与防重） | ✅ 采纳（复用既有 `history-workspaces` 基础设施，零新协议/新表） |

#### 2.2 Bug-2：WebSearch 取消/失败残留 `None` 占位

| 维度 | 方案 A：Drop 时无条件直接移除 `None` | 方案 B（推荐）：确认非成功终态 `ClearReceipt` + 已受理 Drop 复用本批终态对账确认非成功且无结果后再清理 |
| --- | --- | --- |
| 核心思路 | Future Drop 直接删 `None` 仅靠监督器单飞锁 | 1）`read_receipt` 收到 `job_finalized(status=error\|failed\|cancelled)` 且 `result.is_none()` 时直接 `ClearReceipt`（仍返 502）；2）`SearchRequest::submit` Drop 守卫按三态精确处置：① `!accepted` 同步移除 `None`；② 已观察到 `search_result`（`result_observed=true`）保留 `None`；③ `accepted && !result_observed` 先保留 `None`，同时 `tokio::spawn` 非持锁后台任务复用本批 `reconcile_agy_closure` 对账——**仅当发送器确认 `job_finalized(status=error\|failed\|cancelled)` 且 `search_result_emitted == false`** 时再短锁校验仍为 `None` 后移除占位，其余（已完成/已出结果/未知/旧发送器 `204`/超时）保持 `None` |
| 改动范围 | `websearch.rs`（~25 行） | `websearch.rs`、`execute.rs`、`agy_runtime.rs`（复用 Bug-3 对账接口，增量 ~45 行）+ 规范同步 |
| 优点 / 风险 | ❌ **实证硬伤（红队 P0-2）**：监督器发出 `search_result` 后在发 `job_finalized` 前已释放 `parent.search_cancelled`，Drop 瞬间清空 `None` 会导致已成功搜索被重试再次执行 | ✅ 1）零新状态机枚举、零后台长周期持锁；2）几十毫秒内确认被 `CancelOnDrop`/取消的搜索未出结果并清占位，根治 2 分钟连环 502；3）若远端其实已产出结果或已完成，严格保留 `None` 杜绝重复执行 |
| 取舍结论 | ❌ 放弃（存在已出结果后重投缺口） | ✅ 采纳（复用 Bug-3 终态对账，零重复抽象） |

#### 2.3 Bug-3：工具续轮私有流提前 EOF 误锁 `failed` 409

| 维度 | 方案 A：网关遇私有流提前 EOF 直接放行 `orphaned` | 方案 B（推荐）：复用 `POST /internal/agy/cancel` 扩展可选头 `x-v3-agy-await-finalized: 1` 全流程有界短步长对账取回真实终态与送达证明 |
| --- | --- | --- |
| 核心思路 | 跳过 `finalized` 检查直接 `orphaned` | 1）发送器 `Controller` 改 `active: HashMap<String, ActiveJobMeta>` 保存 `api_token_id`、`tool_delivery_event: Option<Value>`、`search_result_emitted: bool`，增设有界 `finalized` 缓存（512 条 / 5 分钟 TTL）与 `Notify`；2）监督器 stdout 异常退出时等待/强杀子进程确认物理退出后再释放 `active` 并唤醒等待者（修基线永久 503 锁死）；3）`POST /internal/agy/cancel` 带 `x-v3-agy-await-finalized: 1` 时自入口建立**统一绝对截止 5s**（覆盖取锁、stdin 写入取消及 `Notify` 等待，严守隧道 15s 读超时），返回 `200 finalized`（含已核验 `job_finalized`、`tool_delivery_event`、`search_result_emitted`）或 `202 closing` 或 `200 closed/unknown`；4）网关 `driver.rs` 进入 EOF 对账前立即 `replay.mark_closing()` 避免并发重试订阅失败流，在 `AGY_JOB_CLOSE_LIMIT (25s)` 内短步长对账（单次含读响应体严格 ≤10s），补核 `tool_delivery_event` 与 `job_close_matches` 后进入既有 `orphaned` 结算；5）`execute.rs` 统一覆盖初始与 `SchedulingConflict` 重试的 `error_stage("tool_continuation")` |
| 改动范围 | `driver.rs`（~5 行） | `agy_runtime.rs`、`runtime_transport.rs`、`driver.rs`、`execute.rs`（~200 行）；**零新隧道路由、零 Python 改动** |
| 优点 / 风险 | ❌ **致命硬伤**：网络闪断时远端作业可能仍在运行，直接 `orphaned` 会引发并发双投 | ✅ 1）严格守住“无已认证收口与送达证明绝不 `orphaned`”的防双投底线；2）单请求全链路 ≤5s 绝不触发 `cluster_transport` 15s 隧道强杀；3）覆盖 `request_accepted` 后、`tool_results_delivered` 前断流场景；4）旧发送器返回 `204` 时 100% 向后兼容 fail-closed |
| 取舍结论 | ❌ 放弃（破坏防双投） | ✅ 采纳 |

#### 2.4 `edited_history` 差异诊断

| 维度 | 方案 A（推荐）：在 `DiagnosticContext` 增加脱敏可选字段 `history_fork_detail`，全分叉入口覆盖并复用既有匹配规则 | 方案 B：记录部分差异文本片段或新增独立诊断表 |
| --- | --- | --- |
| 核心思路 | 保持 `tool_continuation_reason = "tui_history_fork"` 不变；在所有实际进入 `tui_history_fork` 的入口（`foreign_history`、`edited_history`、`different_live_input`、`orphaned`、`source_closed` 及运行期发送前拒绝转分叉 `runtime_before_send_fork`）记录受控 `HistoryForkDiagnostic`；仅当 `edited_history` 且原内存 `ToolTurn` 仍存在时复用 `tool_matching.rs` 同一匹配逻辑定位首差异，热轮已释放时记 `receipt_key_only` 且其余未知字段留空 | 存原文 diff 或建新表 |
| 改动范围 | `request_diagnostics.rs`、`diagnostics/agy.rs`、`planning.rs`、`tool_matching.rs`、`driver.rs`、`execute.rs`（~130 行） | 破坏隐私红线或引入 DB 迁移 |
| 取舍结论 | ✅ 采纳（零迁移、零正文泄露、零双套比较器） | ❌ 放弃 |

---

### 3. 精确契约与数据/接口变更

#### 3.1 数据库与迁移
- **无新表、无数据库迁移**（`gateway` 与 `bench` schema 版本零变化）。`history_fork_detail` 位于现有 `request_diagnostics.summary_json` 的 `context` JSON 对象内，`#[serde(default, skip_serializing_if = "Option::is_none")]`。

#### 3.2 私有控制协议扩展（向后兼容，零新隧道路由）
- **端点**：复用既有 `POST /internal/agy/cancel`（`cluster_transport.py` 已在 `_AGY_METHODS` 与 `_CONTROL_PATHS` 中允许，`_CONTROL_READ_TIMEOUT = 15s`）。
- **新增可选请求头**：`x-v3-agy-await-finalized: 1`（常量 `AGY_AWAIT_FINALIZED`）。
  - 未携带该头时：行为保持返回 `204 No Content`，归属校验改由 `active.get(request_id)` 核对 `api_token_id`（修复流断后误返 `401`）；若原作业已收口不在 `active` 则返回 `204`。
  - 携带该头且发往**旧发送器**：旧发送器忽略该头返回 `204 No Content`，网关立即停止对账并按原 fail-closed 处理。
  - 携带该头且发往**新发送器**（入口统一绝对截止 `op_deadline = Instant::now() + Duration::from_secs(5)`，涵盖 `AgyPool::state` 锁、`active`/`finalized` 锁、`controller.send_until(op_deadline)` 写入取消及 `Notify` 等待）：
    - `200 OK` `{"state":"finalized","event":<裁剪后的已核验 job_finalized JSON>,"tool_delivery_event":<可选的已核验 tool_results_delivered 原始事件>,"search_result_emitted":<bool>}`：在 `finalized` 缓存中命中同 `api_token_id` 终态；
    - `202 Accepted` `{"state":"closing"}`：已触发或正在尝试取消，作业仍在 `active` 收口中（或锁/stdin 写入在 5s 内未就绪），调用方在总预算内可继续轮询；
    - `200 OK` `{"state":"closed"}`：监督器 stdout 已断开（`controller.closed == true`）且未产出 `job_finalized`，网关保持 fail-closed；
    - `200 OK` `{"state":"unknown"}`：既不在 `active` 也不在 `finalized`（发送器重启或超 5 分钟缓存），网关保持 fail-closed；
    - `401 Unauthorized`：`active` 或 `finalized` 中存在该 `request_id` 但 `api_token_id` 不匹配。

#### 3.3 WebSearch 回执占位契约更新（同步更新 `service-agy-messages-and-websearch.md`）
- **清除占位（允许同查询在原工具轮内重新提交）**：
  1. 发送前/提交传输错误、私有非 2xx HTTP 拒绝、监督器 `rejected` 事件、收到私有成功响应前的切流（既有行为不变）；
  2. **新增**：`read_receipt` 收到已校验归属的 `job_finalized`，其 `status` 属于 `"error" | "failed" | "cancelled"` 且本次未收到任何 `search_result`（仍对外返回 HTTP 502）；
  3. **新增**：客户端中途断开导致 `SearchRequest::submit` Future 被 Drop：
     - 若 `!accepted`（发送器未返回 2xx）：Drop 同步移除 `None` 占位；
     - 若 `accepted && !result_observed`：Drop 保留 `None` 并异步启动无锁对账任务调用 `reconcile_agy_closure`，**仅在**发送器返回已核验 `job_finalized(status=error|failed|cancelled)` 且 `search_result_emitted == false` 后，再短锁校验槽位仍为 `None` 并清除之。
- **保留占位（同查询重读返回 `502 agy_search_replay_unavailable`）**：
  - 客户端 Drop 时已观察到 `search_result`（`result_observed == true`），或对账确认 `status == "completed"` / `search_result_emitted == true` / `unknown` / `closed` / 旧发送器 `204` / 超时；
  - `job_finalized(status="completed")` 但缺少/无法反序列化 `SearchReceipt`，或 `result.is_some()` 却 `status != "completed"` / 未知 `status`；
  - 收到私有 2xx 后在未收到 `job_finalized` 情况下遇到流异常断开、超时、归属不符、重复结果或维护切流（客户端仍在线、远端作业状态未知）。

#### 3.4 V2 监督器首轮无工具工作区隔离与双向防重（`tui_supervisor.py`）
- 在 `TuiSupervisor.submit` 中：
  - **公开 `scope` 级双向同文防重（所有无历史单轮，含主首轮与 `side_candidate`）**：
    1. 检查同一公开 `scope` 下**所有在途作业**（含主工作区、`no_tools_scope` 与 `side_query`）：若新请求与在途作业同文（`_same_side_query_input(value, job.value)` 或 `prompt_sha256` 一致），无论工具声明是否相同均抛 `agy_tui_session_busy`（不同正文仍允许并行）；
    2. 核对主目录 `self.sessions / scope` 与（存在时）`no_tools_scope` 的 `cancelled`/`unresolved` 回执，**并核对 `session.json` 遗留 `phase == 'active'`**：若 `session.json` 损坏或其 `phase == 'active'` 且 `prompt_sha256` / `plain_input_key` 命中 `single_turn_guard_keys`（或非可区分正文），一律抛 `agy_tui_session_uncertain`，杜绝崩溃后切工具声明绕过防重。
  - **无工具隔离工作区路由**：
    1. 当 `side_candidate` 为真且 `checkpoint_scope == scope` 且通过上述防重核对后，将 `checkpoint_scope` 切换为 `no_tools_scope = _digest([scope, 'no_tools', value['model']])`，并置 `value['history_origin'] = scope`；
    2. 后续 `no_tools_scope in self.attached` 若遇到另一笔不同正文的无工具并发请求，仍沿既有 L1362 降级为临时工作区 `checkpoint_scope = None, auxiliary = 'side_query'`；
    3. 完成后由既有 `self._remember_history_workspace(value, folder.name, public['key'])` 自动在 `self.sessions / scope / history-workspaces/` 写入路由，供纯文本第 2 轮（或第 2 轮开启工具）经 `_history_workspace` 精确命中复用。

#### 3.5 `DiagnosticContext` 与 `error_stage` 变更
- `services/gateway/src/model/request_diagnostics.rs` 新增结构体 `HistoryForkDiagnostic` 并在 `DiagnosticContext` 增加可选字段 `pub history_fork_detail: Option<HistoryForkDiagnostic>`：
  - `trigger: String`（`"edited_history" | "different_live_input" | "orphaned" | "source_closed" | "foreign_history" | "runtime_before_send_fork"`）
  - `mismatch_kind: Option<String>`（`"prefix_count" | "prefix_text" | "prefix_tool_result" | "prefix_tool_call" | "prefix_media" | "prefix_other" | "call_shape" | "call_args" | "call_signature" | "receipt_key_only"`）
  - `old_prefix_len: Option<usize>`、`new_prefix_len: Option<usize>`
  - `first_diff_index: Option<usize>`、`first_diff_role: Option<String>`、`first_diff_is_reminder: Option<bool>`
  - `old_len_bytes: Option<usize>`、`new_len_bytes: Option<usize>`
- `services/gateway/src/service/gemini/execute.rs`：在初始调用 `service.continuation_with_scope(...)` 与 `SchedulingConflict` 重试调用 `service.continuation(...)` 前均设置 `diagnostics::error_stage("tool_continuation")`，待续轮规划通过后再设置 `diagnostics::error_stage("account_selection")`。

---

### 4. 并发、超时与失败回滚路径

1. **Bug-1 并发与回滚**：
   - 公开 `scope` 双向同文互斥与 `session.json` `phase='active'` 检查均在 `self.condition` 锁内原子完成，消除工具首轮与无工具首轮任意到达顺序下的同文双投窗口与崩溃重启漏口。
   - 若无工具首轮在 `no_tools_scope` 失败或超时，其 `unresolved/` 与 `timed_out_input` 落盘在 `no_tools_scope`，主 `scope` 不受污染；若工具首轮在主 `scope` 崩溃遗留 `phase='active'`，后续同文无工具请求亦被主目录 `active` 检查拦住。
   - 预检失败未写入 `history-workspaces` 路由，不留脏指针。
2. **Bug-2 并发、资源与回滚**：
   - `SearchRequest::submit` 持有 `binding.receipts.lock()` 期间同步完成 `!accepted` 的占位清理；`accepted && !result_observed` 的 Drop 绝不长时间持有 `Receipts` 锁，仅通过 `Arc::downgrade(&binding.receipts)` 启动受 `deadline.min(Instant::now() + AGY_JOB_CLOSE_LIMIT)` 约束的一次性对账任务：
     - 原工具轮已到期释放时 `Weak::upgrade()` 返回 `None`，任务自然退出零泄漏；
     - 对账确认 `job_finalized(status=error|failed|cancelled)` 且 `search_result_emitted == false` 后，仅当当前槽位仍为 `Some(None)` 时移除，绝不误删已被后续成功写入的 `Some(receipt)`。
3. **Bug-3 并发、超时、隧道安全与回滚**：
   - **全链路统一截止预算**：发送器 `agy_cancel` 入口即锁定 `op_deadline = Instant::now() + Duration::from_secs(5)`，覆盖 `state.lock()`、`active`/`finalized` 锁、`controller.send_until(op_deadline)` 及 `Notify` 等待（严格 `< cluster_transport._CONTROL_READ_TIMEOUT = 15s`）；网关单次 HTTP 截止 `step_deadline = deadline.min(Instant::now() + Duration::from_secs(10))` 同时包裹 `request.send()` 与完整读取 `response.bytes()`；总对账预算严格受 `reader.deadline = now + AGY_JOB_CLOSE_LIMIT (25s)` 约束，202 轮询间间隔 200ms。
   - **EOF 对账期防订阅失败流**：`driver.rs` 在进入 EOF/断流对账循环**之前**立即对 `output.replay` 调用 `replay.mark_closing()`，使对账窗口（首次 `202` 至最终 `200`）内抵达的同文重试自动走 `planning.rs` 的 `wait_terminal` + 重读回执路径，不订阅即将失败的原流。
   - **防竞态丢唤醒**：发送器在 `await_finalized` 中先 `pin!(notified); notified.as_mut().enable();` 再读 `finalized`/`active`，消除丢唤醒竞态。
   - **监督器异常退出回收**：stdout reader 退出后先置 `closed=true`、清 `requests`、唤醒等待者，再等待/强杀子进程确认物理退出后清空 `active` 并二次唤醒等待者；异常退出未落 `stopped.json` 时仍由既有 `requires_reconciliation` 进入环境对账，优雅退出后不再因残留 `active` 永久返回 503；缺少 `job_finalized` 证明的原回执严格维持 `failed`。
   - **缓存内存有界**：`finalized` 缓存仅存协议核验与恢复证明所需标量字段（加可选的小体量 `tool_results_delivered` 事件与 `search_result_emitted` 布尔位），上限 512 条 + 5 分钟 TTL，不计入 `active`/`requests`，不影响 `reap_idle_supervisor`。
   - **热续轮送达证明核验**：对账返回的 `tool_delivery_event` 须重新通过 `tui_tool_delivery_matches(&delivery_event, previous, location.as_ref(), snapshot.credential_generation)` 严格核对后才置 `tui_results_delivered = true` 并调用 `replay.mark_tool_results_delivered(&attempt_id)`。
4. **`edited_history` 诊断回滚**：
   - 诊断构建复用 `tool_matching.rs` 既有比较逻辑，零双套比较器，不改变任何匹配结论与状态机流转；原 `ToolTurn` 不在内存时仅记录 `receipt_key_only`，不伪造前缀索引或字节长。

---

### 5. 真实行为验证计划

1. **Bug-1（Python 监督器单测 + 双 V2 内核确定性重建）**：
   - 在 `agy-candidates/tui-1.5.20/services/orchestrator/test_tui_checkpoint_resume.py` 新增真实行为测试：
     - 首轮无工具单轮 `A` 与带工具主首轮 `B` 不同正文并发到达（分别测 `A` 先到与 `B` 先到）：断言零 `agy_tui_session_busy`、`scope` 不被 `A` 写入 `inherit_mcp=False`、`B` 不触发 `mcp_upgrade`；
     - `A` 完成后 `B`（无历史带工具）到达：断言 `B` 走全新 `scope`、不恢复 `A` 的历史；
     - 合法纯文本多轮（`A` → 带 `[U1, M1]` 历史的 Turn 2）：断言 Turn 2 经 `_history_workspace` 命中 `no_tools_scope` 复用空闲热进程；
     - 跨工作区同文互斥：带工具主首轮执行中收到同文无工具请求（及反向顺序）、两笔同文无工具并发，均断言返回 `agy_tui_session_busy`；
     - 崩溃遗留未决态：主工作区 `session.json` 遗留 `phase='active'` 且同 `prompt_sha256` 时，无工具重试断言被 `agy_tui_session_uncertain` 拦截，不同正文不误伤。
   - 按 SOP 重建 `agy_environment.py` / `agy_kernel_release.py` 双 V2 登记包并执行两次确定性重建核验摘要一致。
2. **Bug-2（Rust 网关单测）**：
   - 更新并新增 `services/gateway/src/service/gemini/websearch.rs` 单测：
     - `job_finalized(status=failed|error|cancelled)`（无 `search_result`）返回 502 且清空占位，同查询下一次提交返回 200；
     - `completed` 缺回执、`search_result` 非法、归属不符、中途断流/超时无终态、受理后切流仍返回 502/503 且保留 `None` 占位；
     - 客户端取消（`drop(submitted)`）三路径实测：① `!accepted` 立即清占位；② `accepted && !result_observed` 对账确认 `job_finalized(status=error, search_result_emitted=false)` 后清占位并允许后续重试 200；③ 已收到 `search_result` 后（或对账确认 `search_result_emitted=true` / `status=completed`）的 Drop 严格保留 `None` 占位防重复执行。
3. **Bug-3（Rust 发送器 + 网关单测）**：
   - `services/gateway/src/service/agy_runtime.rs` 单测：
     - 流被背压摘除或断开后，`active` 仍持归属，`/internal/agy/cancel` 不误返 401，跨 `api_token_id` 严格 401；
     - 终态缓存命中返回 `200 finalized`（含 `tool_delivery_event` 与 `search_result_emitted`）；收口中/锁竞争/stdin 写入背压触达 5s 统一截止返回 `202 closing`（不突破预算）；
     - 监督器 stdout 异常退出后等待/杀死旧子进程释放 `active`，返回 `200 closed` 且后续正常恢复/新控制器启动不再永久卡死 503。
   - `services/gateway/src/service/gemini/tests/tool_continuation.rs` 端到端测试：
     - 工具续轮在 `tool_results_delivered` 后、首帧前私有流提前 EOF：发送器先返 `202 closing`，**在首次 `202` 与最终 `200` 之间发起并发同文重试**（验证 `mark_closing()` 令重试等待结算而非订阅失败流），最终 `200 finalized(tool_history_ready=true)` 使回执落 `orphaned`，重试自动分叉成功返回 200；
     - 热续轮在 `request_accepted` 后、`tool_results_delivered` 前断流：对账同时返回经认证的 `tool_delivery_event` 与 `job_finalized(tool_history_ready=true)`，验证补核送达后正常结算为 `orphaned` 而非 `failed`；
     - 旧发送器返 `204`、`unknown`/`closed`、伪造归属事件，以及 `SchedulingConflict` 重解析续轮拒绝：验证 fail-closed 维持 `failed` / `409` 且诊断 `error_stage == "tool_continuation"`。
4. **`edited_history` 诊断（Rust 网关单测）**：
   - 在 `services/gateway/src/service/gemini/tests/` 新增测试覆盖 `edited_history`（改前序工具结果、改系统提醒、增删前缀轮次、改工具参数、热轮已释放 `receipt_key_only`）、`foreign_history`、`different_live_input`、`orphaned`、`source_closed` 与运行期发送前拒绝分叉，断言 `summary_json.context.history_fork_detail` 精确匹配且序列化结果不含任何测试正文敏感词。
5. **写后闸口**：
   - 完成后运行全量受影响 Rust/Python 测试、1 轮 `ftl red-team --mode diff`、`ftl-check`、原地同步 `.trellis/spec/` 活规范与 `ftl spec lint`。

---

### 6. 写前红队分诊记录（`rt-mxzz5z0g-f4ace1`，Codex）

- ✅ **采纳 P0-1**：`no_tools_scope` 分流前增补公开 `scope` 双向同文互斥及 `session.json` 遗留 `phase='active'` 核对。
- ✅ **采纳 P0-2**：WebSearch 已受理 Drop 不直接清空 `None`，改复用 Bug-3 终态对账并校验 `search_result_emitted == false` 后再清除；已观察到 `search_result` 的 Drop 保留 `None`。
- ✅ **采纳 P0-3**：发送器终态缓存同步携带已核验 `tool_delivery_event`，网关复用 `tui_tool_delivery_matches` 补核送达证明，覆盖 `request_accepted` 后、`tool_results_delivered` 前断流场景。
- ✅ **采纳 P0-4**：明确监督器 stdout 异常退出后等待/强杀子进程并释放 `active`、唤醒等待者，消除基线永久 503 阻塞。
- ✅ **采纳 P1-1**：发送器从控制入口建立 5s 统一绝对截止覆盖取锁/写 stdin/等通知；网关单步截止同步覆盖响应体读取。
- ✅ **采纳 P1-2**：进入 EOF 对账前立即调用 `replay.mark_closing()`，并在 `202`→`200` 窗口内补并发同文重试测试。
- ✅ **采纳 P1-3**：`history_fork_detail` 覆盖全部真实分叉入口，复用 `tool_matching.rs` 现有匹配逻辑，热轮已释放时落 `receipt_key_only`。
- ✅ **采纳 P2-1**：同步为 `execute.rs` `SchedulingConflict` 重读 `continuation()` 补上 `error_stage("tool_continuation")`。
