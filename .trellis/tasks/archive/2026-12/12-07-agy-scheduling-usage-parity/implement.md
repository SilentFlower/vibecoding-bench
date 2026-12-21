# 实施计划：补齐反重力智能调度与额度预估能力

## 协作角色与门禁约定

- **主窗口（`supervisor`）**：负责通过 `trellis channel` 按波次向实施窗口派发精确任务包、审查代码与测试证据、执行**独立 Playwright 真实截图 UI 审美验收**，并在最终阶段执行 Check-All 与规范更新。
- **Codex 终端窗口（`implementer`）**：负责在 `~/project/vibecoding-bench`（`flower2api` 分支）按以下波次实现代码、补齐单测/集成测试/前端回归脚本，并汇报实际验证输出（不得自行 `git commit` / `git push`）。

---

## Wave 1：离线多厂商价格目录升级与计价规则（后端独立模块）

1. **同步静态价格快照**：
   - 基于上游 `Wei-Shaw/model-price-repo`（`7d9f0ab97`）与 `Wei-Shaw/sub2api` `main` 生成离线静态价格文件 `services/gateway/src/service/model-pricing.json`（替代原仅 36 条的 `claude-pricing.json`，`version` 标注来源与提交哈希）。
   - 覆盖 Claude 3/4/5/5.5/Fable、Gemini 2.5/3/4（含 `gemini-4-neon`/`argon`/`carbon`/`hydrogen`）、GPT-5/5.6/6/6.2 以及显式白名单 `gpt-oss:120b` / `gpt-oss:20b`。
2. **升级 `services/gateway/src/service/usage_pricing.rs`**：
   - 型号归一化支持 `models/` 前缀、点横线兼容、`[1m]` 后缀、8 位日期后缀、思考档位别名（`-high`/`-low`/`-medium`/`-tiered`）以及 `gpt-oss:120b`/`gpt-oss-120b` 显式映射；严格禁止对未知型号与裸 `gpt-oss` 猜价。
   - 支持 `above_200k_tokens` 长上下文单价（`input`/`output`/`cache_read`）与现有 `long_context_*` 倍率共存。
3. **验证命令**：
   ```bash
   cd services/gateway && cargo test --locked usage_pricing
   ```
4. **回滚点**：单模块独立改动，可完整回退 `model-pricing.json` 与 `usage_pricing.rs`。

---

## Wave 2：AGY 双入口 `usage_records` 持久化与按模型组周期聚合

1. **AGY 模型组与用量记录器**：
   - 在 `services/gateway/src/model/account.rs` 新增 `AgyQuotaGroup`（`Gemini` / `ClaudeGpt`）及 `AgyQuotaGroup::for_model`。
   - 在 `services/gateway/src/model/request_usage.rs` 新增 `AgyGroupRequestUsage { recorded_since, gemini, claude_gpt }`。
   - 为 `GeminiService` 装配共享 `Arc<UsageStore>`（同步 `router.rs`、测试夹具）。
   - 在 `services/gateway/src/service/gemini.rs` 的 `drive()` 中加入 `AgyUsageRecorder`：
     - 统一覆盖原生 `generateContent`/`streamGenerateContent` 与 `/v1/messages`（`generate_messages`）；
     - 严格按 `input = prompt - cached`、`cache_read = cached`、`output = candidates.max(archive_output) + thoughts` 计算，杜绝缓存双计；
     - 借助 `record_id = attempt_id` 与一次性终结守卫，保证正常完成、中断、取消与 `Drop` 最多写一次，零用量失败/拒绝不入账。
2. **按模型组对齐官方周期聚合**：
   - 在 `services/gateway/src/store/usage_store.rs` 新增 `UsageStore::agy_summaries(&self, accounts, now)`（零 DDL 变更，SQLite/PostgreSQL 共用 SQL，64 位 Token 用 `CAST(... AS TEXT)` 解析）。
   - 按各组 `5h`/`weekly` 的有效未来 `reset_at` 切分 `quota` 周期并按 `cost_usd * 100 / used_percent` 外推 `estimated_total_cost_usd`；缺失/过期 `reset_at` 回退 `rolling` 且外推为 `None`。
3. **测试与验证**：
   - 单测覆盖：AGY 原生与 `/v1/messages` 双入口落库、缓存不双计、思考 Token 计入输出、双组周期独立切换、64 位 Token 精度、未知型号计入 `unpriced_requests` 且不外推、重启保留记录。
   - 验证命令：
     ```bash
     cd services/gateway && cargo test --locked usage_store
     cd services/gateway && cargo test --locked service::gemini
     ```
4. **回滚点**：未改表结构，可独立回退记录器与 `agy_summaries`。

---

## Wave 3：AGY 模型组智能调度、FIFO 平滑发送、控制线与低频刷新

1. **模型组额度/重置因子与控制线**：
   - `services/gateway/src/model/account.rs`：实现 `agy_group_windows`、`usage_quota_for_group`、`agy_has_reset_pending`、`agy_group_usage_limit_reached`。
   - `services/gateway/src/service/v3_scheduling.rs`：移除 `SchedulingConfig::for_account` 对 AGY 清零 `weights[1]` / `reset_weight`；扩展 `SchedulingRequest` 携带 `quota_group`，实现 `reset_factor_for_group` 与 `factors_for_group`。
2. **FIFO 平滑发送与选号接线**：
   - `services/gateway/src/service/agy_account.rs`：
     - `rank_agy_candidates` 填充真实 `next_send_ms`，移除固定分钟 RPM 饱和过滤，接入模型组 5h/weekly 用量上限硬过滤；
     - `update_agy_fields_locked` 白名单放行 `five_hour_usage_limit_percent` 与 `seven_day_usage_limit_percent`（仍拒绝 `auto_poll_usage`）。
   - `services/gateway/src/service/gemini.rs`：将 `2469-2512`、`4493`、`4845` 三处替换为 `scheduling.admit(&account)` + `permit.submitted()`，保持 `SchedulingConflict` 重试与 WebSearch 记点语义。
3. **事件/到期驱动低频刷新**：
   - 在 `AccountService` 增加 `AgyQuotaRefreshCoordinator`（全局并发上限 2、到期冷却 5 分钟、限流冷却 3 分钟、去重 `in_flight`、复核 `work_enabled` + `credential_state.phase == "ready"` + `system_update::admission()`）。
   - `UsagePollerService::for_resets` 改为遍历 `list_platform_accounts()` 对 AGY `ResetPending` 账号异步触发刷新（`ConfiguredAccounts` 模式继续跳过 AGY）。
   - `gemini.rs` 观测到 `429 RESOURCE_EXHAUSTED` 时异步触发限流刷新。
4. **管理端 API**：
   - `account.rs::v3_summary` 统一读取 `scheduler.store.next_send`，为 AGY 输出 `groups.{gemini, claude_gpt}` 明细与向后兼容的顶层保守摘要。
   - `router.rs`（`list_accounts`、`get_account`、`account_scheduling`）为 AGY 传入真实 `bound_sessions` 并附加 `agy_group_request_usage`。
5. **测试与验证**：
   - 单测/路由测试覆盖：双模型组独立选号评分、重置权重生效、FIFO Pacing 间隔与冲突重试、5h/weekly 上限拦截与绑定处理、低频刷新并发上限/冷却/去重/状态守卫、管理 API 返回结构（含 `bound_sessions`、`groups`、`agy_group_request_usage`、AGY PUT 白名单）。
   - 验证命令：
     ```bash
     cd services/gateway && cargo fmt --check && cargo test --locked
     ```

---

## Wave 4：前端展示实现与自动化 UI 回归（严格遵循 `design.md §4`）

1. **类型与辅助模块**：
   - `apps/web/src/api.ts`：补充 `SchedulingGroupSummary`、`SchedulingSummary.groups`、`AgyGroupRequestUsage` 及 `Account.agy_group_request_usage`。
   - `apps/web/src/lib/scheduling.ts`：补全 `quota_exhausted`、`usage_limit_reached` 中文标签。
2. **组件与样式改造**：
   - `apps/web/src/components/UsageWindowStats.vue`：新增可选 `titlePrefix` 与 `hideEmptyPlaceholder` props，完整保留原 `.usage-cost-bubble` 视觉规范与 CC 零改动行为。
   - `apps/web/src/components/AgyQuotaRow.vue`：调整为「标签+上限+比例 -> 进度条 -> 可选 `UsageWindowStats` -> 重置时间」的 4 层节奏，保留 `.agy-quota-value` 类名；逐模型列表不传 `stats`。
   - `apps/web/src/components/AgyAccountUsage.vue`：头部展示观测时间与请求记录链接、顶部单行 `网关记录始于` / `统计待更新`，按模型组挂载对应窗口的 `UsageWindowStats` 与账号控制线，移除旧的 `expanded`「网关用量」重复块。
   - `apps/web/src/components/Accounts.vue`：
     - 卡片 `.account-routing` 渲染紧凑两行对齐双组评分胶囊（宽度 ≤ 116px，`Gemini` / `Claude/GPT` + `tabular-nums`）；
     - 详情概览头部展示单行双组评分徽章；
     - AGY 编辑表单开放 `5 小时用量上限（%）` 与 `7 天用量上限（%）`，保存时提交差异。
   - `apps/web/src/components/SchedulingDetails.vue`：
     - 引入 `@/components/ui/segmented` 实现 `Gemini` / `Claude / GPT` 模型组切换（`count` 展示评分）；
     - 解除 AGY 对额度因子、已绑定/活跃会话数与网关绑定会话表的隐藏限制，切换组不重新拉取接口。
   - `apps/web/src/accounts.css`：在 `@layer components` 补充双组评分胶囊、组间分隔线、悬停统计触发提示、调度组切换条样式；100% 使用 `--ui-*` token。
3. **回归脚本更新与构建验证**：
   - 更新 `deploy/flower2api/verify_agy_accounts_ui.py`（移除对旧 `.agy-gateway-windows` 的断言，新增双模型组 `UsageWindowStats` 摘要/悬停气泡、双组评分、5h/周上限编辑、调度详情 `Segmented` 切换与绑定会话表断言）。
   - 验证命令：
     ```bash
     node apps/web/tests/theme.test.mjs
     npm --prefix apps/web run build
     python3 deploy/flower2api/verify_agy_accounts_ui.py
     python3 deploy/flower2api/verify_accounts_design.py
     python3 deploy/flower2api/verify_dark_mode.py
     ```

---

## Wave 5：主窗口 UI 审美独立截图验收门禁（Mandatory Review Gate）

在 Codex 实施窗口汇报 Wave 4 全部测试通过后，**不得直接放行**：
1. **主窗口（`supervisor`）独立渲染并截图核查**以下 5 组画面（同时覆盖浅色与深色「夜幕紫灰」）：
   - 1440px（3 列）与 1680px（4 列）账号卡片页：CC 卡片与 AGY 卡片同屏并排，核对 `.account-routing` 左侧「请求内核」零异常截断、右侧双组评分对齐与呼吸感、四行窗口视觉密度与层级；
   - 悬停 AGY 某模型组窗口的 `UsageWindowStats` 气泡：核对与 CC 气泡（2×2 网格、留白、阴影、字体层级）视觉完全统一，无视口/卡片裁切；
   - AGY 账号详情「概览」弹窗与「配置」弹窗（含 5h/周上限输入）；
   - AGY `SchedulingDetails` 页签：切换 `Gemini` / `Claude / GPT` `Segmented` 时 KPI、因子条与下方共享时间轴/会话表对齐无抖动；
   - 390px 移动端视口：零横向滚动条、零文字重叠或挤爆。
2. **审美整改闭环**：若任一画面出现拥挤、对齐失衡、对比度不佳、多余边框/色彩噪音，由主窗口给出精确 CSS/DOM 修订清单交实施窗口修正（或由主窗口直接精修样式后复拍确认），直至视觉完全对齐 `console-v2` 标尺。

---

## Wave 6：规范同步与 Check-All

1. 同步更新项目规范：
   - `.trellis/spec/gateway/backend/service-architecture.md`（更新反重力 v3 智能调度额度/重置权重、FIFO Pacing、控制线与事件/到期低频刷新契约）；
   - `.trellis/spec/gateway/backend/settings-database.md`（更新多厂商离线静态价格目录、`usage_records` 覆盖反重力双入口与 `agy_group_request_usage` 契约）；
   - `.trellis/spec/web/frontend/ui-guidelines.md`（记录反重力双模型组评分、四窗 `UsageWindowStats` 布局与 `SchedulingDetails` `Segmented` 模型组切换契约）。
2. 执行 `trellis-check-all`（full）全量复核与终态收口。
