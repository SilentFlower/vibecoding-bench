## 技术方案设计：额度周期中途重置自动锚定、观测时刻对齐与手动重新起算

### 1. 现有约束与真实锚点

- 涉及模块与真实符号：
  - `services/gateway/src/model/request_usage.rs`：`WindowUsage`、`RequestUsage`、`AgyGroupRequestUsage`
  - `services/gateway/src/model/account.rs`：`Account::agy_group_windows`、`Account::agy_groups_observed_at_ms`、`AgyQuotaGroup`、`AgyGroupWindowReading`
  - `services/gateway/src/store/usage_store.rs`：`UsageStore::summaries`、`UsageStore::agy_summaries`、`UsageStore::aggregate_windows`、`cc_window_bounds`、`agy_window_bounds`、`window_bounds`
  - `services/gateway/src/store/account_store.rs`：`AccountStore::update_usage`、`AccountStore::get_usage_snapshot`（读取原始 `usage_data` 文本防序列化顺序差）、`AccountStore::compare_and_swap_usage`（数据库级 CAS 条件更新，可选不推进 `usage_fetched_at` 及校验 AGY `ready` 凭据代次）
  - `services/gateway/src/service/agy_account.rs`：`apply_capabilities`（白名单保留字段）、`refresh_agy_usage`（第 1945 行凭据锁 + 凭据 `ready` 代次复核 + 合并 `platform_quota`）
  - `services/gateway/src/service/account.rs`：`AccountService::persist_usage_observation`、`AccountService::update_passive_usage`、`merge_usage_observation`、`should_zero_stale_rollover_window`、`AccountService::reanchor_usage_window`
  - `services/gateway/src/service/gateway/forward.rs`（`record_passive_usage`）与 `services/gateway/src/service/prime_poller.rs`（`PrimeOutcome`）：在收到上游响应头当下即冻结 `observed_at`，避免流式排空 60 秒或异步调度延迟把旧读数标成新时刻
  - `services/gateway/src/handler/router.rs`：`list_accounts`、`get_account`、`account_scheduling`（三处 GET 统一补齐 CC `request_usage` 与 AGY `agy_group_request_usage`），新增 `POST /admin/accounts/:id/usage-anchor`
  - `apps/web/src/api.ts`：`WindowUsageStats`、`SchedulingDetail`、`api.reanchorUsageWindow`
  - `apps/web/src/components/UsageWindowStats.vue`、`apps/web/src/components/AgyQuotaRow.vue`、`apps/web/src/components/AgyAccountUsage.vue`、`apps/web/src/components/Accounts.vue`、`apps/web/src/accounts.css`
- 遵循的 `.trellis/spec/gateway/backend/settings-window-cost.md` 不变量：
  - 严禁在读取或手动重置时删除 `usage_records` 原始记录；
  - 窗口聚合仍在单条数据库 SQL 内完成（SQLite / PostgreSQL 共用语法，Token 以 `CAST(COALESCE(SUM(...), 0) AS TEXT)` 传回防 32 位溢出）；
  - 零 DDL 迁移，不破坏现有 `usage_records` / `usage_stats_meta` 表结构；
  - 未知/无效/到期 `reset_at` 回退 `basis = "rolling"` 且 `estimated_total_cost_usd = null`，各窗口/模型组相互独立；
  - 前端卡片与详情移动端无横向溢出，不新增自动 usage POST。

---

### 2. 方案对比（最简基准 vs 完整方案）

| 维度 | 方案 A：仅自动回落锚点 + 手动重锚（最简基准） | 方案 B：方案 A + `observed_at` 预估分子对齐（已选定） |
| --- | --- | --- |
| 核心思路 | 在 `accounts.usage_data["window_anchors"]` 追踪各窗口水位与锚点，中途重置时切起点并按 `Δu` 增量外推；提供手动重锚接口 | 在方案 A 基础上，在 `aggregate_windows` 同一条 SQL 中增加 `estimate_cost` 列，将预估分子上限对齐官方快照 `observed_at` |
| 改动范围 | `model/request_usage.rs`、轻量模块 `model/window_anchor.rs`、`store/usage_store.rs`、`store/account_store.rs`、`service/account.rs`、`service/agy_account.rs`、`service/gateway/forward.rs`、`service/prime_poller.rs`、`handler/router.rs`、前端 5 文件 | 与方案 A 文件列表完全一致，仅 `usage_store.rs` SQL 多 1 个绑定参数和 1 列条件求和 |
| 优点 / 风险 | 零 DDL、解决中途重置爆炸；但 AGY 活跃刷新间隔 60–75 分钟，刷新前的新请求仍会抬高 `cost_usd / utilization`，导致预估在刷新前持续虚高 | 同为单条 SQL、零额外查询，同时根治「中途重置爆炸」和「AGY 60–75 分钟刷新滞后虚高」两大预估失真源；无 `observed_at` 的历史/合成测试自动回退 `now` |
| 取舍结论 | ❌ 留有 AGY 60 分钟滞后虚高硬伤，且锚定后新刷新前会造成预估抖动 | ✅ **采纳**（用户明确选定，增量代码极小且收益显著） |

---

### 3. 精确契约与数据/接口变更

#### 3.1 持久化状态（无新表、无 DDL 迁移）

复用既有 `accounts.usage_data` JSON 顶层键 `"window_anchors"`，按规范窗口键索引：
- CC 窗口键：`"five_hour"`、`"seven_day"`
- AGY 窗口键：`"gemini-5h"`、`"gemini-weekly"`、`"3p-5h"`、`"3p-weekly"`（由 `(AgyQuotaGroup, period)` 稳定映射，兼容旧无桶 ID 组名观测）

单窗口追踪结构 `WindowCycleTrack`（`last_reset_at` 作为单一周期边界，不重复存储 `anchor.reset_at`）：
```json
{
  "last_observed_at": "2026-12-25T14:34:00.000Z",
  "last_used_pct": 8.4,
  "last_reset_at": "2026-12-29T09:49:00.000Z",
  "anchor": {
    "started_at": "2026-12-25T14:34:00.000Z",
    "base_used_pct": 8.4,
    "reason": "mid_cycle_reset"
  }
}
```

**旧数据兼容（零冷启动升级）**：
- 若现有账号的 `usage_data` 尚无 `"window_anchors"`，在首次更新该窗口时自动从库中**合并前**的 `platform_quota.groups`（AGY）或 `five_hour`/`seven_day` + `usage_fetched_at`（CC）引导构造上一拍 `prev`；部署后第一次遇到中途重置即可立即检出。
- 所有写入 `usage_data` 的路径均必须保留 `"window_anchors"`：
  1. `agy_account.rs:apply_capabilities` 白名单补充 `"window_anchors"`；
  2. `agy_account.rs:refresh_agy_usage` 仅当 `next_quota["groups"].observed_at_ms > current_quota["groups"].observed_at_ms` 时推进 AGY 窗口追踪并写回 `"window_anchors"`；若旧探测落败或未含 `groups`，完整保留 `current.usage_data["window_anchors"]`；
  3. `account.rs:merge_usage_observation` 使用调用方在收到响应头/查询结果当下冻结的 `observed_at` 合并每个窗口：若 `observed_at < prev.last_observed_at`，同时拒绝回退官方窗口读数与追踪状态（保证两者绝不脱节）；否则在 `should_zero_stale_rollover_window` 归一化之后推进该窗口追踪，其他窗口的 `window_anchors` 原样保留。

#### 3.2 状态机转移规则（核心不变量）

输入：上一拍 `prev: Option<WindowCycleTrack>`、本次观测 `(observed_at, used_pct, reset_at)`、窗口时长 `duration`、回落阈值 `(drop_threshold, zero_from_threshold)`、`allow_drop_anchor: bool`。
- **浮点容差**：所有阈值比较统一使用 `PCT_EPSILON = 1e-9`（如 `drop + 1e-9 >= drop_threshold`、`delta_used + 1e-9 >= 1.0`），避免 `(1.0 - 0.93) * 100.0 - (1.0 - 0.94) * 100.0` 在 `f64` 下略小于 `1.0` 导致恰好达到 1% 阈值时被误跳过；实际外推仍使用原始 `delta_used` 作分母。
- **阈值选定与必要性**：
  - AGY：`(1.0%, 0.5%)`。AGY 刷新持有账号级凭据锁且按 `observed_at_ms` 严格单调，正常周期内已用比例不回落；1% 足以吸收小数舍入噪声并立即捕获官方重置或扩容。
  - CC：`(5.0%, 2.0%)`。CC 响应头来自并发在途请求，上游生成响应头本身可能有百毫秒级乱序（如 12% 后收到 11%）；提高到 5%（或从 ≥ 2% 直接归零）可避免误触发锚定，同时可靠捕获真实官方重置。**副作用说明**：若官方对 CC 账号仅回退 1%–4%（非归零），自动检测不会触发，需使用手动「重新起算」兜底。
- **429 拒绝观测分离语义**：
  - 当 CC 收到 429 拒绝响应且某窗口属于 `rejected_windows` 时，`allow_drop_anchor = false`：**仍正常推进**该窗口的 `last_observed_at`、`last_used_pct`（如 80% → 100%）与 `last_reset_at`，防止官方占用率与预估截止时刻脱节；仅禁止该拒绝样本触发“回落锚定”。
- **转移顺序**：
  1. **逆序/陈旧观测保护**：若 `prev.last_observed_at > observed_at`，直接拒绝覆盖官方窗口并保留 `prev`。
  2. **无效/过期 `reset_at`**：若 `reset_at` 缺失或 `reset_at <= observed_at` 或 `reset_at > observed_at + duration`：保留 `prev.last_reset_at` 作为最近有效边界，若 `prev.last_reset_at.is_some_and(|r| r <= observed_at)` 则清空 `anchor`，不新建锚点。
  3. **自然到期切换**：若 `prev.last_reset_at` 存在（`old_reset`）且 `old_reset <= observed_at && new_reset > old_reset`：
     - 若 `new_reset - duration >= old_reset - 60s`（正常衔接新周期，容忍 60 秒时钟/取整抖动）：清空 `anchor = None`。
     - 若 `new_reset - duration < old_reset - 60s`（官方给出非满周期的新 `reset_at`，倒推仍会跨入旧周期）：建立 `anchor = { started_at: observed_at, base_used_pct: used_pct, reason: "mid_cycle_reset" }`。
  4. **未到期中途回落检测**（仅在 `allow_drop_anchor == true` 时启用）：若 `prev` 存在，且 `prev.last_used_pct - used_pct + 1e-9 >= drop_threshold || (used_pct <= 1e-6 && prev.last_used_pct + 1e-9 >= zero_from_threshold)`：
     - 写入/覆盖 `anchor = { started_at: observed_at, base_used_pct: used_pct, reason: "mid_cycle_reset" }`（天然支持同周内多次官方中途重置）。
  5. **常规推进与旧锚点存续**：若存在既有 `anchor`，当且仅当 `anchor.started_at > new_reset - duration && anchor.started_at <= observed_at` 时保留，否则清空。
  6. **水位更新**：更新 `last_observed_at = observed_at`、`last_reset_at = Some(new_reset)`；若未触发回落锚定且同周期内出现低于阈值的微小回抖，`last_used_pct` 取 `prev.last_used_pct.max(used_pct)` 防止缓慢阶梯侵蚀导致漏检；否则置为 `used_pct`。

#### 3.3 `UsageStore` 窗口聚合与增量外推契约

- **有效锚点判定**（查询时刻 `now`，使用当前官方 `reset` 作为周期权威边界）：
  `anchor` 生效当且仅当窗口 `basis == "quota"` 且 `anchor.started_at > (reset - duration) && anchor.started_at <= now`（当官方 `reset` 到期进入 `rolling` 或推进至下一满周期使 `reset - duration >= anchor.started_at` 时，旧锚点自动失效）。
- **统计与预估边界**：
  - `starts_at`：有生效锚点时取 `anchor.started_at`，否则 `reset - duration`。
  - `ends_at`：`reset`（SQL 筛选上限仍为 `reset.min(now)`，请求数/Token/`cost_usd` 实时截至 `now`）。
  - `estimate_ends_at`：
    - AGY：取 `groups.observed_at_ms` 对应时刻，钳制到 `[starts_at, reset.min(now)]`；
    - CC：优先取 `window_anchors[key].last_observed_at`，缺失时回退 `account.usage_fetched_at.filter(|t| *t <= now)`，两者皆无时（如旧数据或合成单测）回退 `reset.min(now)`，并钳制到 `[starts_at, reset.min(now)]`。
- **SQL 增量列**（SQLite / PostgreSQL 共用，单条 SQL，每窗口 5 绑定参数）：
  `COALESCE(SUM(CASE WHEN r.started_at <= w.estimate_ends_at THEN r.cost_usd ELSE NULL END), CAST(0 AS DOUBLE PRECISION)) AS estimate_cost`
  （依然受 `ON` 子句 `r.started_at >= w.starts_at AND r.started_at < w.ends_at` 约束）。
- **预估公式与门槛**：
  - 无锚点（或 `anchor.base_used_pct <= 1e-6`）：`delta_used = utilization`，要求 `delta_used > 0.0 && estimate_cost > 0.0` → `estimate_cost * 100.0 / delta_used`。
  - 有锚点且 `anchor.base_used_pct > 1e-6`：`delta_used = utilization - anchor.base_used_pct`，要求 **`delta_used + 1e-9 >= 1.0`（至少增长 1 个百分点）** 且 `estimate_cost > 0.0` → `estimate_cost * 100.0 / delta_used`；否则返回 `None`。
    - **限制说明**：刚检测到重置且已有非零占用（如 8.4%）时，预计总费用会暂时隐藏，直到后续官方百分比至少推进 1% 才重新显示；目的是保护用户免受零增量/极小分母噪声放大导致的数万美元假预估。
  - `coverage_complete`：当存在 `anchor.base_used_pct > 1e-6` 时固定为 `false`（周期前半段未观测）。

#### 3.4 对外 API 变更

1. **`WindowUsage`（三处 GET 接口全路径一致）**：
   - `GET /admin/accounts`、`GET /admin/accounts/:id` 与 `GET /admin/accounts/:id/scheduling` 均对 CC 账号装配 `request_usage`、对 AGY 账号装配 `agy_group_request_usage`（补齐 `get_account` 与 `account_scheduling` 原先遗漏的 CC `request_usage` 装配及前端 `SchedulingDetail` 类型定义）。
   - `WindowUsage` 新增 3 个可选字段（未重锚时 `skip_serializing_if = "Option::is_none"`，不改变常规载荷）：
     - `anchor_started_at?: string`（RFC3339 毫秒）
     - `anchor_base_used_pct?: number`（0–100）
     - `anchor_reason?: "mid_cycle_reset" | "manual"`
2. **新增手动重锚接口**：
   - `POST /admin/accounts/:id/usage-anchor`（复用 `/admin/*` 既有管理员鉴权中间件）
   - 请求 JSON：`{ "window": "five_hour" | "seven_day" | "gemini-5h" | "gemini-weekly" | "3p-5h" | "3p-weekly" }`
   - 校验与错误码：
     - 账号不存在 → `404`；
     - 平台与 `window` 不匹配（如 AGY 传 `five_hour` 或 CC 传 `gemini-weekly`）→ `400 BadRequest`；
     - 目标窗口无有效未到期官方周期或缺少有效占用率（含 AGY `remaining_fraction == None && remaining_amount != Some(0)`）→ `400 BadRequest("该窗口暂无有效的官方额度周期，无法重新起算")`；
     - AGY 账号当前凭据状态 `phase != "ready"`（正在刷新/重授/核对）→ `503 ServiceUnavailable("账号凭据正在变更，请稍后重试")`；
   - 锚点时刻选择：`started_at` 优先取该窗口当前官方快照 `observed_at`（当 `natural_start < observed_at <= now` 时），否则取 `now`；`base_used_pct` 取当前官方已用百分比，`reason = "manual"`。
   - **严禁推进 `usage_fetched_at`**：使用 `compare_and_swap_usage(..., touch_fetched_at = false, ...)` 仅更新 `usage_data` 与 `updated_at`，保持 `usage_fetched_at` 真实反映上游最后一次采集时刻。
   - 响应 JSON：`{ "status": "ok", "usage": <更新后的 usage_data> }`，前端调用成功后立即 `load()`（及刷新当前 `detailAccount`）回读最新窗口统计。

#### 3.5 前端交互变更

- `UsageWindowStats.vue`：
  - 当 `stats.anchor_started_at` 存在时，统计行前置紧凑标识 `重算自 HH:mm · `（跨天显示 `MM/DD HH:mm`）；
  - `InfoTooltip` 气泡内明确说明原因（“检测到官方中途重置” / “已手动重新起算”）、起算时间、未计入基线百分比，以及当 `estimated_total_cost_usd == null && anchor_base_used_pct > 0` 时说明“等待后续额度增长至少 1% 后重新估算总费用”。
- `AgyQuotaRow.vue` / `AgyAccountUsage.vue` 与 `Accounts.vue`（CC 卡片 + 详情弹窗）：
  - 仅在 `stats?.basis === 'quota'` **且该窗口具备有效占用率读数**（AGY：`reading.remaining_fraction != null || reading.remaining_amount === 0`；CC：`usageWindow?.utilization != null`）时，在重置时间行右侧展示轻量内联按钮「重新起算」（`RotateCcw` 图标 + 文案，使用 `flex-wrap: wrap` 确保移动端无横向溢出），与后端 400 校验完全一致；
  - 点击调用 `api.reanchorUsageWindow(accountId, windowKey)`，进行中禁用防重，成功后 toast 提示并同步刷新列表与打开中的详情工作区。

---

### 4. 并发、超时与失败回滚路径

- **跨进程 CAS 条件更新（替代进程内锁表，兼容蓝绿双网关）**：
  - 新增 `AccountStore::get_usage_snapshot(id)` 读取数据库中原始 `usage_data` 文本、`usage_fetched_at` 与 `platform`，以及 `AccountStore::compare_and_swap_usage(id, expected_raw, next_raw, touch_fetched_at, require_agy_ready_generation)`：
    `UPDATE accounts SET usage_data=$1, [usage_fetched_at=...,] updated_at=... WHERE id=$id AND usage_data=$expected_raw [AND EXISTS(SELECT 1 FROM account_credential_states WHERE account_id=$id AND generation=$gen AND phase='ready')]`
  - **CC 路径**（`persist_usage_observation` 与 CC `reanchor_usage_window`）：通过 CAS 循环（最多 5 次冲突重试，单次冲突立即重读最新 `raw` 重做合并）保证高并发被动响应头、主动刷新及蓝绿双网关并存期间手动重锚与被动写盘均不丢更新；**无需新增进程内锁表或删号清理逻辑**。
  - **AGY 路径**：`reanchor_usage_window` 获取 `acquire_oauth_credential_lock(id)` 并在锁内检查 `state.phase == "ready"`，同时在 SQL UPDATE 纳入 `phase='ready' AND generation=$gen` 与 `usage_data=$expected_raw` 的数据库级双重守卫（复用 `refresh_agy_usage` 既有凭据阶段约束），即便 30 秒凭据锁租期到期，与携带新能力目录的 `complete_agy_observation`（限定 `phase IN ('refresh_pending','reauth','reconcile')`）在数据库层严格互斥，绝不发生旧候选快照覆盖刚写入锚点。`refresh_agy_usage` 写入同样复用 CAS 检查避免极端并发覆盖。
- **观测时间冻结防延迟倒灌**：
  - `prime_poller.rs` 在收到响应头（第 622 行）立即记录 `observed_at = Utc::now()` 存入 `PrimeOutcome`，即便后续 SSE 排空耗时 60 秒，写库时也以冻结时刻参与比较，绝不以旧盖新；
  - `gateway/forward.rs`（`record_passive_usage`）与 `account.rs`（`refresh_usage_inner`）在收到上游响应头/响应体当下冻结 `observed_at` 再异步入库。
- **幂等与失败回滚**：
  - 重复点击「重新起算」对同一快照生成完全相同的 `(started_at, base_used_pct, "manual")`，天然幂等；
  - 单条 SQL 原子写盘，CAS 冲突超限或数据库失败时返回明确错误且不破坏原数据；
  - `usage_records` 原始记录零修改、零删除，任何锚点异常均可无损恢复。

---

### 5. 真实行为验证计划

- **Rust 单元测试 / 集成测试**（全部走真实 SQLite，覆盖 SQLite/PG 通用 SQL）：
  1. `window_anchor` 状态机单测：AGY 原始 `remaining_fraction` `0.93 → 0.94`（浮点容差边界）触发自动重锚、CC `5%` 回落与 `1%` 并发微抖不误触发、CC 429 拒绝（`80% → 100%`）同步推进观测时刻且不触发回落锚定、`observed_at` 逆序保护同时拒绝回退官方窗口与追踪状态、同周期二次官方重置覆盖旧锚点、自然到期清空锚点、自然到期但新 `reset_at` 非满周期保护、无 `window_anchors` 旧数据首拍引导；
  2. `UsageStore` 集成测试（AGY + CC）：
     - 还原截图场景（3 天 `$1500` + 官方中途重置到 `8.4%`）→ 甩掉旧记录、`estimated_total_cost_usd == None`；
     - 增量刚好 `1.0%`（原始 `remaining_fraction` 下降 `0.01`）→ 恢复无偏估算；增量 `0.5%` → 仍为 `None`；
     - 刷新滞后对齐：AGY `observed_at` 落后 `now` 40 分钟、期间新增 `$20` 请求 → 展示 `cost_usd` 实时含 `$20`，预估分子仅计 `observed_at` 前的 `$10`；
     - 抓到 `0%` 重置与自然到期清空锚点；
  3. 并发与跨层 HTTP 测试：
     - 双 `AccountService` 实例共享同一库模拟蓝绿切流并发被动更新与手动重锚，验证 CAS 不丢手动锚点；
     - AGY 凭据处于非 `ready` 阶段（含模拟租期超时后候选凭据提交）时，手动重锚被明确拒绝且不与 `complete_agy_observation` 相互覆盖；
     - `POST /admin/accounts/:id/usage-anchor` 全错误码与幂等性、不推进 `usage_fetched_at`、不删 `usage_records`；
     - `GET /admin/accounts`、`GET /admin/accounts/:id`、`GET /admin/accounts/:id/scheduling` 三个接口均返回 AGY/CC 对应统计与新锚点字段；
  4. 延迟观测测试：模拟 `prime_poller` 冻结较早 `observed_at` 晚于更新观测入库，验证不覆盖新读数也不产生假锚点。
- **前端构建与验证**：`npm run build` + `vue-tsc` 类型校验，覆盖有效/缺失占用率下「重新起算」按钮显隐与锚点文案渲染。
- **写后审查**：实现完成后执行 `ftl-check` 与写后 `ftl red-team --mode diff`；同步更新 `.trellis/spec/gateway/backend/settings-window-cost.md`。
