# 补齐反重力智能调度与额度预估能力

## Goal

将反重力（Antigravity）平台在「智能调度」与「额度预估 / 费用统计」两方面的能力补齐到接近 Claude Code（CC）v3 的体验，使多账号选号能够感知各模型组剩余额度与重置节奏，同时在管理端提供按模型组对齐官方周期的请求数、Token、折算费用与预计总费用统计。

任务完成后由主窗口作为监督/验收方，通过 `trellis channel` 协同用户当前已开启的 Codex 终端窗口（`implementer`）推进实施与独立验证。

## Confirmed Facts

### 1. 智能调度现状与差异
- 选号入口：`AccountService::select_agy_smart` 与 `rank_agy_candidates`（`services/gateway/src/service/agy_account.rs:500-636`）已复用 `V3Scheduler::choose`，并支持会话粘性绑定与实时健康/首输出延迟反馈（`services/gateway/src/service/diagnostics/agy.rs:948-970`）。
- 额度与重置权重被屏蔽：`SchedulingConfig::for_account`（`services/gateway/src/service/v3_scheduling.rs:43-49`）对反重力将 `weights[1]`（`quota`）和 `reset_weight` 强制置零；`Account::usage_quota`（`services/gateway/src/model/account.rs:408-448`）只读取 CC 顶层 `five_hour` / `seven_day`。
- 模型组额度结构：`services/orchestrator/agy_runtime/models.py:97-140` 解析的 `usage_data.platform_quota.groups.items[]` 按两个独立模型组分别提供 `5h` 与 `weekly` 窗口（`Gemini Models` / `gemini-*`，`Claude and GPT models` / `3p-*`，含 `remaining_fraction`、`remaining_amount`、`reset_at`）；目前反重力仅在 `remaining_fraction == 0.0` 时于硬过滤层跳过该组（`services/gateway/src/service/agy_account.rs:332-381,579-587`）。
- 发送准入与平滑：`agy_account.rs:612` 将候选 `next_send_ms` 写死为 `0`；`services/gateway/src/service/gemini.rs:2466-2512` 先单独调 `claim_binding`，再用老的固定分钟计数器 `acquire_account_rpm`，未接入 CC 统一的 `SchedulingRequest::admit()` FIFO 平滑发送（现有规范 `.trellis/spec/gateway/backend/service-architecture.md:1653` 亦记为反重力沿用原 RPM）。
- 账号级控制线与后台刷新：`update_agy_fields_locked`（`services/gateway/src/service/agy_account.rs:1274-1293`）不接受 `five_hour_usage_limit_percent`、`seven_day_usage_limit_percent`、`auto_poll_usage`，前端 `apps/web/src/components/Accounts.vue:1925-1927` 亦隐藏这些项；`UsagePollerService`（`services/gateway/src/service/usage_poller.rs:82-109`）仅拉取 `platform='claude_code'` 账号。
- 关键运行成本约束：`refresh_agy_usage`（`services/gateway/src/service/agy_account.rs:1160-1201`）调用编排侧 `verify`（`services/orchestrator/agy_auth.py:480-578`），每次刷新会启动临时 Docker 容器并等待 Language Server 就绪后调用 `GetUserStatus` / `GetAvailableModels` / `RetrieveUserQuotaSummary`（再执行一次模型目录查询），开销显著高于 CC 的单次 HTTP GET。
- 观测与前端展示：`services/gateway/src/handler/router.rs:1191` 对反重力传 `bound_sessions = 0`；`apps/web/src/components/Accounts.vue:1822` 隐藏反重力详情页评分徽章；`apps/web/src/components/SchedulingDetails.vue:47-53,86,182,217` 对反重力隐藏额度因子、已绑定/活跃会话数与绑定会话表。

### 2. 额度预估与费用统计现状与差异
- CC 侧通过 `UsageStore` 写入专用 `usage_records` 表（`services/gateway/src/store/usage_store.rs:95-109`），使用内置 `claude-pricing.json`（源自本机 `/root/project/sub2api` 快照，`services/gateway/src/service/usage_pricing.rs:42-148`）折算美元费用，按 `resets_at` 对齐 `[reset - 5h, reset]` / `[reset - 7d, reset]` 窗口并按 `cost_usd * 100.0 / utilization` 外推 `estimated_total_cost_usd`（`usage_store.rs:236-241`），前端通过 `apps/web/src/components/UsageWindowStats.vue` 渲染单行摘要与悬停统计气泡。
- 反重力侧当前不写 `usage_records`，改为在 `diagnostics_store.rs:248-333` 从诊断表聚合纯滚动 5h / 保留期窗口，只输出 `requests / tokens / partial_requests`，无模型单价、无折算费用、无预计总费用，且 `WHERE r.platform='antigravity' AND r.entry_protocol='gemini'`（`diagnostics_store.rs:293`）会漏统计经 `/v1/messages`（`entry_protocol='anthropic_messages'`，`services/gateway/src/service/gateway.rs:1828-1832`）进入反重力的请求。
- 上游 Token 采集基础已存在：`services/gateway/src/service/diagnostics/agy.rs:672-708` 已解析并记录 `promptTokenCount`、`candidatesTokenCount`、`cachedContentTokenCount`、`thoughtsTokenCount`、`totalTokenCount` 及完整性标记。
- 价格快照核对结果：本机 `/root/project/sub2api` 停留在 `2026-07-31`（`7ceabb3fd`），而网关当前内置 `claude-pricing.json`（`sub2api-9e070a1ff-e1566496`，36 条）更旧；上游最新 `Wei-Shaw/model-price-repo`（`7d9f0ab97`，2026-12-06，`sha256=9c7f6fa1`，385 条）与 `Wei-Shaw/sub2api` `main` 已包含 `gemini-4-neon` / `gemini-4-argon` / `gemini-4-carbon` / `gemini-4-hydrogen`、`gemini-3.5~3.8-flash`、`claude-opus/sonnet/haiku-5-5`、`claude-fable-5-2`、`gpt-5.6~6.2` 及 `sub2api` 明确兜底的 `gpt-oss:120b` / `gpt-oss:20b` 与思考档位别名归一化规则（`-high/-low/-medium/-tiered`）。
- 现有项目规范（`.trellis/spec/gateway/backend/settings-database.md:319-326`、`services/gateway/src/service/usage_pricing.rs:52-66`）约定：内置静态价格表离线运行、未知型号不猜价并计入 `unpriced_requests`，有效官方周期内只要存在已知正费用与有效正比例即按 `cost_usd * 100 / utilization` 外推 `estimated_total_cost_usd`。

## Confirmed Decisions

1. **范围与后台刷新边界（已确认：方案 A — 完整对齐 CC 语义 + 低频事件驱动刷新）**：
   - 反重力发送准入从固定分钟 RPM 统一切换为 `SchedulingRequest::admit()` 事务内 FIFO 平滑发送（Pacing），同时同步更新 `.trellis/spec/gateway/backend/service-architecture.md` 相关契约。
   - 开放账号级 `5h` / `weekly` 用量上限百分比控制线（`five_hour_usage_limit_percent`、`seven_day_usage_limit_percent`），在反重力账号按当前请求所属模型组生效，并在管理表单开放配置。
   - 后台自动刷新采用**事件/到期驱动**（仅在某模型组 `reset_at` 已过期、或上游返回 `RESOURCE_EXHAUSTED` 时触发，带全局并发上限与单账号冷却时间），**不**默认开启账号级高频定时拉容器轮询（`auto_poll_usage` 仍不对反重力开放）。
2. **模型定价与未收录型号口径（已确认：方案 1 + 同步最新上游价格快照）**：
   - 将网关内置离线静态价格表更新到最新上游 `Wei-Shaw/model-price-repo`（`7d9f0ab97` / `9c7f6fa1`）并吸收 `Wei-Shaw/sub2api` `main` 的明确基础价与思考档位别名归一化规则（覆盖 Gemini 2.5/3/4 含 `gemini-4-neon`、Claude 3/4/5/5.5/Fable、GPT-5/5.6/6/6.2 以及 `gpt-oss:120b` / `gpt-oss:20b` 等显式规格）。
   - 严格沿用「离线静态快照 + 未知型号不猜价」规范：业务热路径不拉远程价格、不回算已落库历史费用；最新快照和显式规则中仍未收录的型号，费用记空并计入 `unpriced_requests`。
3. **实施与协作窗口（已确认）**：
   - 规划与 Brief 确认完成后，由当前主对话作为 `supervisor`，通过 `trellis channel` 协同用户截图中的 Codex 终端窗口（`OpenAI Codex v0.174.0`、`GPT-6.2-Sol max`、`~/project/vibecoding-bench`、`flower2api` 分支）作为 `implementer` 实施，并由主对话持续推进、Code Review 与独立验证。
4. **双模型组统计气泡与账号级评分展示口径（已确认：方案 1）**：
   - **费用统计与气泡**：在 `AgyAccountUsage` 的每个模型组、每个窗口（`Gemini Models` 与 `Claude and GPT models` 的 `5 小时` / `每周`，共 4 行）上直接复用 CC 同款 `UsageWindowStats` 单行摘要与悬停统计气泡（卡片和详情页一致）；详情页移除旧的纯滚动「网关用量」重复块。
   - **评分与调度详情**：卡片与详情页概览头部展示双组智能评分（卡片内为紧凑双行对齐胶囊，详情页头部为单行双组徽章；缺组时仅显示有数据的一组，无摘要时保持「评分待更新」）；`SchedulingDetails` 复用 `Segmented` 控件提供 `Gemini` / `Claude / GPT` 模型组切换，按所选组展示综合评分、额度因子、重置偏好、控制线与准入状态，同时展示共享的实时阶段计数、提交时间轴与网关绑定会话表。
5. **实施窗口 UI 审美约束与主窗口视觉把关（用户重点强调）**：
   - 鉴于由 Codex 实施窗口负责编码，前端所有改动必须在 `design.md` 中固化为**明确的 `console-v2` 视觉与布局约束**（严格复用现有 `--ui-*` token、组件库原语与排版层级，禁止临时拼凑边框/硬编码色值/杂乱徽章/破坏卡片宽度预算）。
   - 前端改动交付前必须经过**主窗口（`supervisor`）独立 Playwright 真实截图审美验收**（覆盖浅色 + 深色「夜幕紫灰」、390px / 1440px / 1680px 视口、CC 与 AGY 卡片并排对比、悬停气泡、概览/编辑/调度详情弹窗）；若视觉细节未达 `console-v2` 水准，由主窗口给出像素级修订指令或直接精修收口后再放行。

## Requirements

### A. 智能调度补齐（方案 A 已锁定）
- 按请求目标模型所属模型组（`Gemini Models` / `Claude and GPT models`）读取 `platform_quota.groups` 有效 `5h` / `weekly` 窗口，使 `quota` 与 `reset_weight` 参与 `V3Scheduler` 评分（移除 `SchedulingConfig::for_account` 对反重力屏蔽额度与重置权重的特例）。
- 将反重力发送准入从固定分钟计数器 `acquire_account_rpm` 切换为 `SchedulingRequest::admit()` 事务内 FIFO 平滑发送，并在候选评分中填入真实 `next_send_ms`。
- 对反重力账号开放 `five_hour_usage_limit_percent` 与 `seven_day_usage_limit_percent` 用量上限控制线，按当前请求所属模型组的有效窗口生效（超出控制线时新请求硬过滤跳过，老绑定按 CC 一致规则处理），并在管理表单暴露这两个字段。
- 增加低频**事件/到期驱动**的反重力后台额度刷新机制：在模型组 `reset_at` 到期或上游返回 `RESOURCE_EXHAUSTED` 时异步触发 `refresh_agy_usage`，受全局并发上限、单账号冷却时间及凭据状态守卫约束，避免容器风暴。
- 补齐反重力账号列表/详情的真实 `bound_sessions`、双模型组评分摘要以及调度详情页（`SchedulingDetails.vue`）的模型组切换、额度/重置因子、已绑定/活跃会话数与绑定会话表。

### B. 额度预估与费用统计补齐（方案 1 已锁定）
- 将反重力原生 `gemini` 入口（`generateContent` / `streamGenerateContent`）与 `/v1/messages`（`anthropic_messages`）入口的请求用量统一持久化到 `usage_records`，消除 `diagnostics_store.rs` 按 `entry_protocol='gemini'` 过滤导致的入口漏统计。
- 将网关内置静态价格表同步更新至最新上游 `Wei-Shaw/model-price-repo` 快照并纳入 `Wei-Shaw/sub2api` `main` 明确规则（覆盖 Gemini 2.5/3/4 含 `gemini-4-neon`、Claude 3/4/5/5.5/Fable、GPT-5/5.6/6/6.2、显式规格 `gpt-oss:120b`/`20b` 及 `-high/-low/-medium/-tiered` 思考档位别名）；未收录型号不猜价，费用记空并计入 `unpriced_requests`。
- 按模型组（`Gemini Models` / `Claude and GPT models`）分别对齐各自 `5h` 与 `weekly` 官方周期聚合请求数、Token、折算费用，并结合对应窗口的已用比例 `1 - remaining_fraction` 估算 `estimated_total_cost_usd`；缺少/过期 `reset_at` 时回退 `rolling` 滚动窗口且不做外推。
- 在账号卡片与详情页按模型组窗口直接内嵌 CC 同款 `UsageWindowStats` 摘要与悬停统计气泡（气泡标题带所属模型组与窗口周期），并在详情页移除旧的纯滚动「网关用量」重复块。

### C. UI 视觉审美与设计一致性要求（`console-v2` 标尺）
- **严格零自造样式体系**：颜色、圆角、阴影、字号、间距全部取自 `--ui-*` token（`apps/web/src/accounts.css` `@layer components`），禁止硬编码色值/圆角/Tailwind 残余语义类，必须通过 `apps/web/tests/theme.test.mjs`。
- **卡片头部与路由块宽度守恒**：反重力账号卡片 `.account-routing` 右侧双组评分使用单个柔和 `--ui-color-primary-container` 胶囊内的紧凑两行对齐（`Gemini` / `Claude/GPT` + `tabular-nums` 右对齐数值，宽度预算 ≤ 116px），确保左侧「请求内核」版本（如 `1.5.20 V2（交互终端）`）在 1440px（3 列）与 1680px（4 列）下不提前截断，且不出现两个刺眼主色胶囊并排抢焦点。
- **四行窗口的视觉呼吸感与克制层级**：双模型组之间使用清晰的轻量分隔线（`border-top: 1px solid var(--ui-color-line)`）与统一间距；每行窗口遵循「标签+上限+比例 -> 6px 进度条 -> 单行可悬停 `UsageWindowStats` -> 浅色重置时刻」的清晰主次节奏；不在卡片上重复渲染 4 次「统计待更新」，不让 `UsageWindowStats` 渗入详情页「按模型查看」的逐模型列表。
- **悬停气泡与调度详情原生复用**：悬停气泡完整保留 CC 同款 2×2 `.usage-bubble-grid`、衬线留白、细分隔线与 `--ui-shadow-pop`；`SchedulingDetails` 必须复用 `@/components/ui/segmented`（利用原生 `count` 位展示各组评分），切换模型组时下方共享的阶段条、时间轴与绑定会话表不抖动、不重复发起网络请求。
- **浅色 / 深色与响应式一致性**：浅色与深色（`?mode=dark` 夜幕紫灰）均具备清晰对比度；390px 移动端、1440px 与 1680px 桌面端零横向溢出、零文字遮挡或重叠。

## Acceptance Criteria

### 智能调度
- [ ] 反重力候选评分移除 `SchedulingConfig::for_account` 对 `weights[1]` 与 `reset_weight` 的清零；对 `gemini-*` 请求按 `Gemini Models` 有效窗口计算 `quota` 与 `reset` 因子，对 `claude-*`/`gpt-*` 请求按 `Claude and GPT models` 有效窗口计算；缺少观测按中性 `0.5`、`quota_state = unknown`，窗口过期标为 `reset_pending`。
- [ ] 反重力生成路径（含主请求、工具续轮与 401/凭据修正重试）全部改用 `SchedulingRequest::admit()` FIFO 平滑发送并在发送时调用 `permit.submitted()`；候选评分传入真实 `next_send_ms`；竞争 `SchedulingConflict` 时安全重试并保持绑定语义。
- [ ] 反重力账号支持配置并持久化 `five_hour_usage_limit_percent` 与 `seven_day_usage_limit_percent`（0–100，0 表示不限）；某模型组任一有效未过期窗口已用比例达到或超过对应上限时，新会话硬过滤跳过该账号，已有绑定会话沿 CC 一致语义处理；仍拒绝 `auto_poll_usage` 等非 AGY 字段。
- [ ] 模型组 `reset_at` 到期（`ResetPending`）或上游返回 `RESOURCE_EXHAUSTED` 时异步触发低频 `refresh_agy_usage`，受全局并发上限（≤ 2）、单账号冷却（到期 ≥ 5 分钟 / 限流 ≥ 3 分钟）、账号启用态与 `credential_state.phase == "ready"` 及 `system_update::admission()` 守卫保护，重复事件与并发刷新自动去重。
- [ ] `GET /admin/accounts`、`GET /admin/accounts/:id` 与 `GET /admin/accounts/:id/scheduling` 返回反重力真实 `bound_sessions`、`active_sessions`、`next_send_at_ms` 以及按模型组拆分的 `v3_scheduling.groups.{gemini,claude_gpt}` 摘要；`GET /admin/accounts/:id/scheduling/sessions` 正常返回反重力绑定会话分页。

### 额度预估与费用统计
- [ ] 网关内置离线静态价格目录更新至 `Wei-Shaw/model-price-repo` 最新快照（`7d9f0ab97`）并吸收 `sub2api` `main` 显式规则（含 Gemini 2.5/3/4 含 `gemini-4-neon`、Claude 3/4/5/5.5/Fable、GPT-5/5.6/6/6.2、`gpt-oss:120b`/`20b`、`-high/-low/-medium/-tiered` 别名与 200k 长上下文阶梯）；未知型号及裸 `gpt-oss` 严格返回 `None` 计入 `unpriced_requests`；热路径零外网请求、不回算历史已落库费用。
- [ ] 反重力原生 Gemini 入口（`generateContent` / `streamGenerateContent`）与 `/v1/messages`（`anthropic_messages`）入口统一经一次性记录器写入 `usage_records`（`input_tokens = promptTokenCount - cachedContentTokenCount`、`cache_read_tokens = cachedContentTokenCount`、`output_tokens = candidatesTokenCount + thoughtsTokenCount`），EOF/中断/取消/Drop 不重复写入、不双计缓存 Token。
- [ ] `UsageStore` 在不改表结构前提下按账号与模型组（`gemini` / `claude_gpt`）对齐各自 `5h` 与 `weekly` 官方 `reset_at` 聚合请求数、64 位精度 Token、折算费用与 `estimated_total_cost_usd = cost_usd * 100 / used_percent`；缺少/过期 `reset_at` 时回退 `rolling` 且 `estimated_total_cost_usd = null`；经 `agy_group_request_usage` 返回给管理端。

### 前端展示与 UI 审美验收
- [ ] 反重力账号卡片与详情页在两个模型组共 4 个窗口（5h / 每周）分别展示 `UsageWindowStats` 摘要行与悬停统计气泡（气泡标题标明模型组与窗口），卡片内双组窗口有清晰分组分隔与节奏；详情页移除旧的纯滚动「网关用量」块；「按模型查看」列表不渲染 `UsageWindowStats`。
- [ ] 卡片 `.account-routing` 展示紧凑两行对齐的双组评分胶囊，详情页概览头部展示单行双组评分徽章；`SchedulingDetails` 顶部通过 `Segmented` 在 `Gemini` / `Claude / GPT` 间切换各组评分、额度/重置因子与准入原因，并完整展示反重力已绑定/活跃会话数与绑定会话表。
- [ ] 反重力账号编辑表单开放 `5 小时用量上限（%）` 与 `7 天用量上限（%）`，且仍隐藏 `auto_poll_usage` / `allow_fast_mode` / `upstream_session_pool_*`。
- [ ] 通过 `cargo fmt --check`、`cargo test --locked`、`npm --prefix apps/web run build`、`node apps/web/tests/theme.test.mjs` 及更新后的 `verify_agy_accounts_ui.py`、`verify_accounts_design.py`、`verify_dark_mode.py`。
- [ ] **主窗口视觉审美验收通过**：由主窗口（`supervisor`）独立截取并肉眼审查 390px / 1440px / 1680px 下浅色与深色模式的账号卡并排视图、悬停费用气泡、概览/编辑/调度详情弹窗，确认视觉品质与 `console-v2` 保持一致、无拥挤截断与排版瑕疵。

## Out of Scope

- 不对反重力开放账号级 `auto_poll_usage` 高频定时拉容器轮询。
- 不在请求热路径访问外部网络拉取价格表，不对已落库的历史 `usage_records` 费用回算。
- 不将网关 API 折算费用/预计总费用伪装为官方配额余额或用户计费结算。
- 不更改 `usage_records` 数据库表结构或破坏已有 SQLite / PostgreSQL 迁移兼容测试。

## Open Questions

- [x] **未收录新型号定价口径**：已锁定方案 1（不猜价、计入 `unpriced_requests`），并从最新上游 `Wei-Shaw/model-price-repo` + `Wei-Shaw/sub2api` `main` 同步内置离线静态价格表（已涵盖 `gemini-4-neon` 等最新型号）。
- [x] **双模型组统计气泡与账号级评分展示口径**：已锁定方案 1（双模型组 4 窗贴行复用 `UsageWindowStats` 气泡 + 卡片/详情双组评分 + `SchedulingDetails` `Segmented` 按模型组切换，详情页移除旧「网关用量」块）。
- [x] **实施窗口 UI 审美约束**：已纳入像素级 `console-v2` 视觉设计规范与主窗口 Playwright 截图审美门禁。
