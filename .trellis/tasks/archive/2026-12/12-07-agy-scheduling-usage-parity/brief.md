# Brief — 补齐反重力智能调度与额度预估能力

## Goal

- 将反重力（Antigravity）平台的智能调度与额度预估/费用统计能力补齐至接近 Claude Code（CC）v3 的体验，使多账号选号按模型组感知剩余额度与重置节奏，并在管理端提供按模型组对齐官方周期的用量与费用预估展示。

## Scope

- 网关后端智能调度：反重力按模型组（`Gemini Models` / `Claude and GPT models`）接入 `V3Scheduler` 额度与重置偏好评分、事务内 FIFO 平滑发送（Pacing）、账号级 `5h` / `weekly` 用量上限控制线，以及事件/到期驱动的低频后台额度刷新。
- 网关后端用量与定价：升级网关内置离线多厂商静态价格目录；将反重力原生 Gemini 入口与 `/v1/messages` 入口请求统一持久化到 `usage_records`；按模型组对齐官方 `5h` / `weekly` 周期聚合请求数、64 位精度 Token、折算费用与预计总费用。
- 管理端 API 与前端展示：管理端账号列表/详情及调度接口补齐反重力真实绑定/活跃会话数、排队时间、双模型组评分摘要与 `agy_group_request_usage`；前端改造账号卡片、详情概览、编辑表单（开放 5h/7d 上限）与 `SchedulingDetails`（模型组切换与绑定会话表）；同步更新项目规范与 UI 回归脚本。
- 协作实施与验收门禁：主窗口（`supervisor`）通过 `trellis channel` 协同已开启的 Codex 终端窗口（`implementer`）按波次推进实施，并在交付前执行主窗口独立 Playwright 截图审美验收与全量 Check-All。

## Non-Goals

- 不对反重力开放账号级 `auto_poll_usage` 高频定时轮询；后果：除模型组 `reset_at` 到期或触发 `RESOURCE_EXHAUSTED` 后的低频自动刷新外，常规周期内查看官方最新余量仍依赖手动刷新或请求事件推进。
- 不在请求热路径访问外部网络拉取价格表，也不对已落库的历史 `usage_records` 回算费用；后果：内置快照未收录的新预览模型不会自动补价，新价格版本仅对升级后新产生的请求生效，历史费用保持原记录不变。
- 不将网关 API 折算费用或预计总费用作为官方配额余额或用户计费结算依据；后果：气泡展示金额仅反映网关按公开 API 单价折算的流量消耗与当前周期估算参考。
- 不更改 `usage_records` 数据库表结构（零 DDL 变更），也不改动 `services/orchestrator` 的容器抓取协议。

## Technical Overview

- **选号与 FIFO 平滑发送**：请求经 `/v1beta/models/*` 或 `/v1/messages` 进入 `gemini.rs`；`select_agy_smart` / `rank_agy_candidates` 通过 `AgyQuotaGroup::for_model`（`gemini-*` 归 `gemini`，`claude-*`/`gpt-*` 归 `claude_gpt`）读取对应组的有效 `5h`/`weekly` 窗口，在硬过滤层拦截组耗尽与 `5h`/`weekly` 用量上限，向 `V3Scheduler` 传入真实 `next_send_ms`、`usage_quota_for_group` 与 `reset_factor_for_group`（移除对反重力清零额度与重置权重的特例）；主流程、工具续轮、WebSearch 及 401/凭据修正重试统一改走 `SchedulingRequest::admit()` 取得 `SendPermit`，仅在真实上游提交时调用 `permit.submitted()`，竞争冲突沿 `SchedulingConflict` 重试。
- **低频事件/到期驱动刷新**：`AccountService` 内置 `AgyQuotaRefreshCoordinator`（全局并发信号量 ≤ 2、`in_flight` 去重、到期冷却 ≥ 5 分钟、限流冷却 ≥ 3 分钟，并复核启用态、`credential_state.phase == "ready"` 与 `system_update::admission()`），分别由 `UsagePollerService::for_resets` 扫描 `ResetPending` 账号与 `gemini.rs` 捕获 `429 RESOURCE_EXHAUSTED` 异步触发 `refresh_agy_usage`。
- **双入口统一落库与按组聚合**：`gemini.rs` 的 `drive()` 内通过幂等一次性 `AgyUsageRecorder`（以 `attempt_id` 为 `record_id`，按 `input = prompt - cached`、`cache_read = cached`、`output = max(candidates, archive_output) + thoughts` 换算）经升级后的内置 `model-pricing.json` 计价并写入 `usage_records`；`UsageStore::agy_summaries` 在零 DDL 下用 SQLite/PostgreSQL 共用单条 SQL 按账号与模型组对齐官方未来 `reset_at` 聚合请求数、64 位 Token、折算费用与 `cost_usd * 100 / used_percent` 外推值（缺失/过期回退 `rolling` 且不做外推），经 `agy_group_request_usage` 与含 `groups.{gemini, claude_gpt}` 的 `v3_scheduling` 返回给管理端。
- **前端展示**：`AgyAccountUsage.vue` / `AgyQuotaRow.vue` 复用 `UsageWindowStats.vue`（新增可选 `titlePrefix` 与 `hideEmptyPlaceholder`）渲染双组 4 窗费用摘要与悬停气泡，并移除详情页旧纯滚动「网关用量」块；`Accounts.vue` 渲染卡片两行紧凑双组评分胶囊、详情单行双组徽章与编辑表单 5h/7d 上限；`SchedulingDetails.vue` 复用 `@/components/ui/segmented` 切换模型组因子并解除反重力会话数与绑定会话表隐藏。

## Context & Decisions

- **【关键决定】发送准入与后台刷新采用“完整对齐 CC 语义 + 低频事件/到期驱动刷新”：反重力发送准入由固定分钟 RPM 切换为 `SchedulingRequest::admit()` 事务内 FIFO 平滑发送并开放按模型组生效的 5h/7d 用量上限控制线，同时将后台自动刷新限定为模型组 `reset_at` 到期或上游返回 `RESOURCE_EXHAUSTED` 时低频异步触发（并发 ≤ 2、冷却 5/3 分钟），避免因每次刷新需拉起临时 Docker 容器而造成容器风暴，并同步更新 `service-architecture.md` 契约。**
- **【重要限制】维持离线静态价格快照与“未知型号不猜价”口径：内置价格目录升级为 `Wei-Shaw/model-price-repo`（`7d9f0ab97`）与 `Wei-Shaw/sub2api` `main` 显式规则（覆盖 Gemini 2.5/3/4 含 `gemini-4-neon`、Claude 3/4/5/5.5/Fable、GPT-5/5.6/6/6.2、`gpt-oss:120b`/`20b`、`-high/-low/-medium/-tiered` 别名与 200k 长上下文阶梯）；仍未收录的新模型及裸 `gpt-oss` 严格返回 `None` 计入 `unpriced_requests`，不展示猜测费用或预计总费用。**
- **【关键决定】双模型组费用气泡与评分展示严格复用 `console-v2` 原语：账号卡片与详情页在双模型组 4 个窗口直接内嵌 CC 同款 `UsageWindowStats`（气泡标题标明模型组与窗口）并移除详情页旧「网关用量」重复块；卡片右侧采用单个柔和容器内宽度 ≤ 116px 的两行对齐双组评分胶囊，详情概览采用单行双组徽章，`SchedulingDetails` 使用 `Segmented` 按模型组切换且切换不重拉共享时间轴与会话表；「按模型查看」列表不渲染 `UsageWindowStats`。**
- **【关键决定】由主窗口（`supervisor`）通过 `trellis channel` 协同已开启的 Codex 终端窗口（`implementer`，`flower2api` 分支）按波次实施，并设立强制 UI 审美验收门禁：所有样式写入 `apps/web/src/accounts.css` 的 `@layer components` 并 100% 使用 `--ui-*` token，交付前须由主窗口独立执行 Playwright 真实截图并人工复核 390px / 1440px / 1680px 下浅色与深色模式画面，未达 `console-v2` 水准不得放行。**
- **【重要限制】保持数据库与外部契约向后兼容：`usage_records` 零 DDL 变更；`v3_scheduling` 保留顶层兼容字段并新增可选 `groups` 明细；AGY 账号更新白名单仅放行 `five_hour_usage_limit_percent` 与 `seven_day_usage_limit_percent`，仍拒绝 `auto_poll_usage` 等非 AGY 字段；Codex 实施窗口不得自行执行 `git commit` / `git push`。**
- 任务三件套与协作依据：完整后端契约、API 结构与像素级前端红线见 `design.md`，6 个实施波次、验证命令与回滚点见 `implement.md`。

## Risks

- **【交付风险】发送准入与重试路径切换的时序与冲突风险：替换 `gemini.rs` 三处 `acquire_account_rpm` 为 `SchedulingRequest::admit()` 时，若重试准入突破原 `first_output_limit`/`deadline`、在未发起上游请求前误调 `permit.submitted()` 或 `SchedulingConflict` 未正确释放 `claim`，将导致请求超时异常、节拍误耗或会话绑定错乱。**
- **【交付风险】编排侧临时容器刷新并发失控风险：若 `AgyQuotaRefreshCoordinator` 未严格通过 `try_acquire_owned`、单账号冷却、RAII `in_flight` 释放及启用态/`credential_state.phase == "ready"`/`system_update::admission()` 守卫控制触发，连续 429 或批量到期可能引发容器堆积并拖慢网关或宿主资源。**
- **【交付风险】前端高密度信息的跨视口与深浅色审美退化：卡片新增双组评分胶囊与 4 行 `UsageWindowStats` 后，若宽度预算或间距控制失当，易导致 1440px/1680px 下左侧「请求内核」截断、悬停气泡被卡片裁切或 390px 横向溢出，需通过 `theme.test.mjs`、回归脚本与 Wave 5 主窗口独立截图门禁兜底。**
- 双入口 Token 换算与幂等落库风险：原生 Gemini 与 `/v1/messages` 入口需确保不双计缓存 Token、流中断/取消/`Drop` 下同一 `attempt_id` 至多写入一次且零用量失败/拒绝不入账。

## Acceptance

- 智能调度：反重力按模型组启用 `quota` 与 `reset_weight` 评分；主请求、工具续轮与重试路径全部切换至 `SchedulingRequest::admit()` FIFO 平滑发送并传入真实 `next_send_ms`；账号级 `5h` / `weekly` 用量上限按模型组拦截新会话并可于管理表单配置（仍拒绝 `auto_poll_usage`）；`ResetPending` 与 `RESOURCE_EXHAUSTED` 异步触发受并发/冷却/状态守卫保护的低频刷新；管理接口返回真实 `bound_sessions`、`active_sessions`、`next_send_at_ms`、`v3_scheduling.groups.{gemini,claude_gpt}` 及反重力绑定会话分页。
- 额度预估与费用统计：内置离线价格目录同步至 `model-price-repo`（`7d9f0ab97`）及 `sub2api` `main` 显式规则，未知型号及裸 `gpt-oss` 严格计入 `unpriced_requests`、热路径零外网且不回算历史费用；原生 Gemini 与 `/v1/messages` 双入口统一幂等落库 `usage_records` 且不双计缓存 Token；`UsageStore::agy_summaries` 在零 DDL 下按模型组对齐官方 `5h`/`weekly` 周期聚合请求数、64 位 Token、折算费用与预计总费用（缺失/过期回退 `rolling` 且不外推）。
- 前端展示与全链路验证：反重力账号卡片与详情页在双组 4 窗渲染 `UsageWindowStats` 与带模型组标题的悬停气泡、移除详情页旧「网关用量」块、「按模型查看」不渲染 `UsageWindowStats`；卡片双组评分胶囊、详情双组徽章、`SchedulingDetails` `Segmented` 切换与绑定会话表均正常可用；通过 `cargo fmt --check`、`cargo test --locked`、`npm --prefix apps/web run build`、`node apps/web/tests/theme.test.mjs`、`verify_agy_accounts_ui.py`、`verify_accounts_design.py`、`verify_dark_mode.py` 及 Wave 5 主窗口多视口浅/深色截图审美验收，并完成规范同步与 `trellis-check-all`（full）。

## Next Step

- 确认本 Brief 后执行 `task.py start .trellis/tasks/12-07-agy-scheduling-usage-parity` 激活任务，并进入实施路由通过 `trellis channel` 协同 Codex 实施窗口启动 Wave 1。
