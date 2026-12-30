# agy-v2-disconnect-cancel-and-rollback

## Goal

- 根治 AGY V2（1.6.1 交互内核 + 网关）在下游客户端中途断连时的两类高损耗缺陷：
  1. 客户端在 `prompt_write` 写入原厂 CLI 之前已断连且无重读订阅者时，网关仍放任任务继续写入原厂并空跑整轮（如线上 `b143502c` 断连 3.84 秒后仍写入并跑完 33 秒）；
  2. 客户端在 `prompt_write` 之后断连、后端继续跑完并推进原生会话或停放工具轮后，用户下轮改发新消息（历史仍停留在上一确认轮）触发 `agy_tui_history_mismatch` → `tui_history_fork` 冷重建，导致数十万 Token Prompt Cache 归零（如线上 `e8ef4c63 → db28f338` 62 万输入冷读损失 $1.88）。

## Scope

- **包含**：
  - 网关 `services/gateway/src/service/gemini/`：`prompt_write` 之前检测全读者断连主动取消并完整收口 `before_send` 拒绝，退回未发送回执且不破坏已有 `ToolReplay` 同文重试语义。
  - AGY V2 内核 `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/`：主会话写前保留 1 份轻量滚动回滚快照（SQLite 在线备份 + 三份转录字节偏移），下轮历史若不匹配当前已推进/停放/收口状态但精确匹配上一已确认 `ready` 检查点，则在安全前提下无损回滚原生会话库与转录并原地 `--resume` 复用原 `conversation_id` 与前缀缓存。
  - 同步确定性重算 `services/orchestrator/agy_kernel_release.py` 与 `deploy/flower2api/SYSTEM-UPDATES.md` 登记包常量，并补齐双侧自动化单测。
- **不包含**：
  - 不修改 `services/sender/` 协议或新增 HTTP 控制头（沿用既有 `tui_text_timeout_recovery` 取消通道，保障零停机滚动升级）；
  - 不修改 `new-api` / CloudFront / Nginx 入口网络配置（属独立运维项）；
  - 不放宽既有防重回执（`cancelled/`、`unresolved/`）与跨租户/符号链接安全边界。

## Acceptance Criteria

- 客户端在 `prompt_write` 之前断连且无重读订阅者时，网关立即标记 `ToolReplay` 收口并向监督器发取消，监督器在写前中止并回传 `rejected(before_send=true)`，不向原厂 CLI 写入、不落 `cancelled/` 误拦同文重试，网关退回未发送回执；紧接着同文或异文重试均可在原会话热续接。
- 若写前断连瞬间仍有并发同文重读订阅者，或已越过 `prompt_write` / 属于热工具续轮，原有 `ToolReplay` 存活与同文重读行为 100% 保持不变。
- 客户端在 `prompt_write` 之后断连、后端完成文本轮或停放工具轮（`park_reason="client_disconnected"`）后，用户下轮发送异文消息（历史匹配上一确认轮）时，监督器在单次请求内完成无损回滚并复用原原生 `conversation_id` 与检查点（不触发 `agy_tui_history_mismatch` / `tui_history_fork` 冷灌），且不破坏 `shadow_fork`（`away_summary`/`suggestion`/`/compact`）和崩溃恢复。
- 回滚快照缺失、损坏、路径越界或策略不匹配时安全降级回既有 `agy_tui_history_mismatch` → `tui_history_fork` 路径，绝不锁死会话或破坏 `session.json`。
- 既有网关与 AGY 运行时单测全绿，且新增覆盖上述正向、竞态与负向安全边界的真实行为测试全部通过。
