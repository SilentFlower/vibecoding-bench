# 修复 AGY 首轮侧路 409、WebSearch 断流 502、流提前 EOF 409 与 edited_history 诊断

## Goal

一次性收敛 US 生产复现的三类 AGY V2 可靠性缺陷，并补齐 `tui_history_fork` 触发原因的结构化脱敏诊断，为排查客户端前缀改写导致缓存失血提供直接证据：

1. **Bug-1（首轮无工具侧路抢占主会话）**：消除新会话首轮无工具小请求先于主对话到达时占锁主会话导致的连环 `409 AGY_TUI_SESSION_BUSY` 与后续 `mcp_upgrade` 污染，同时不破坏纯文本多轮缓存复用与同文防重。
2. **Bug-2（AGY WebSearch 取消/失败残留 `None` 占位）**：消除客户端中途断连或监督器已确认非成功终态（`error`/`failed`/`cancelled`）后在工具轮内永久残留 `None` 回执导致的 2 分钟连环 `502 agy_search_replay_unavailable`。
3. **Bug-3（工具续轮私有流提前 EOF 误锁 `failed` 409）**：私有事件流在 `job_finalized` 前断开时，经发送器受控对账取回已认证的物理收口与可恢复证明，避免可自愈续轮被永久锁死为 `409 AGY_TOOL_CONTINUATION_TERMINAL`，同时修正工具续轮拒绝在诊断中的 `error_stage` 归属。
4. **`edited_history` 差异诊断**：在 `request_diagnostics` 脱敏记录 `tui_history_fork` 的精确触发子因与首个差异位置/块类型/字节长度，严禁记录正文或工具实参值。

## Scope & Non-Goals

- **本轮纳入**：
  - V2 监督器（`agy-candidates/tui-1.5.20/.../tui_supervisor.py`）无工具首轮隔离工作区及对应双 V2 内核登记包确定性重建；
  - 网关（`services/gateway`）WebSearch 占位清理与 Drop 取消守卫、发送器/网关侧 `/internal/agy/cancel` 终态对账协议与 `driver.rs` 提前 EOF 自愈路径、`execute.rs` 错误阶段归属与 `planning.rs` / `request_diagnostics.rs` 的 `history_fork_detail` 脱敏诊断；
  - 同步更新 `.trellis/spec/gateway/backend/service-agy-messages-and-websearch.md` 与 `.trellis/spec/gateway/backend/service-agy-tool-turns-contracts.md`（若行为契约变更）。
- **明确不做**：
  - 不新增数据库表、不执行数据库迁移；
  - 不新增远端隧道路由（复用既有 `POST /internal/agy/cancel` 且严格遵守 `_CONTROL_READ_TIMEOUT = 15s`）；
  - 不对任意客户端历史篡改做无条件模糊放行（须先凭脱敏诊断看清真实差异形态后再评估是否值得做窄兼容）。

## Acceptance Criteria

1. **Bug-1**：新 Messages 会话首轮无工具单轮请求先于带工具首轮主请求 245ms 到达并并发执行时，主请求零 `409 AGY_TUI_SESSION_BUSY`、零 `mcp_upgrade` 历史污染；同会话纯文本第 2 轮（带第 1 轮历史）仍命中第 1 轮热工作区缓存；同文并发重复请求仍被互斥拦截。
2. **Bug-2**：WebSearch 在流式等待期间被客户端断连取消（Future Drop），或收到监督器确认的非成功终态 `job_finalized(status=error|failed|cancelled)` 且无结果时，清除该查询的 `None` 占位，原工具轮后续同查询重试可重新提交并返回 200；异常/未知终态（如断流未收终态、`completed` 缺失合法回执、受理后切流）仍保留占位且任何失败绝不返回 200。
3. **Bug-3**：工具续轮私有事件流在未收到 `job_finalized` 时提前 EOF 或断流，网关经既有 `/internal/agy/cancel`（携带 `x-v3-agy-await-finalized: 1`、单次等待严格 ≤5s）向发送器取回经认证的 `job_finalized(tool_history_ready=true)` 后将回执结算为 `orphaned`，客户端同文重试直接历史分叉成功而非 409；旧发送器返回 `204`、远端超时或监督器异常退出无终态证明时严格保持 fail-closed（`failed`）；工具续轮拒绝在诊断中记录 `error_stage="tool_continuation"`。
4. **`edited_history` 诊断**：触发 `tui_history_fork` 时 `summary_json.context.history_fork_detail` 准确区分 `edited_history` / `different_live_input` / `orphaned` / `source_closed` / `foreign_history`，且对 `edited_history` 给出首差异类别（如 `prefix_text`/`prefix_tool_result`/`prefix_count`/`call_args`/`call_signature`）、下标、角色及新旧字节长度，不含任何原文或参数内容。
