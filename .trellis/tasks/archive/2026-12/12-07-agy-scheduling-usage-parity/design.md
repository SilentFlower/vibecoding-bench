# 技术设计：补齐反重力智能调度与额度预估能力

## 1. 架构概览与边界

本次改造横跨网关后端（`services/gateway`）与管理端前端（`apps/web`），不改动数据库表结构、不改动 `services/orchestrator` 的上游容器抓取协议，严格复用现有 v3 调度内核（`V3Scheduler` / `SchedulingStore`）与用量计费存储（`UsageStore` / `usage_records`）。

```
请求入口（/v1beta/models/* & /v1/messages -> gemini.rs）
  ├─ 1. 选号：select_agy_smart -> rank_agy_candidates
  │     ├─ 模型组归属 AgyQuotaGroup::for_model(model) (Gemini / ClaudeGpt)
  │     ├─ 硬过滤：模型组耗尽 (remaining == 0) + 5h/weekly 用量上限控制线
  │     └─ V3Scheduler::choose_for_group(..., Some(group)) -> 负载 + 额度 + 健康 + 延迟 + 重置 + 排队
  ├─ 2. 平滑发送准入：scheduling.admit(&account) -> SendPermit -> permit.submitted()
  ├─ 3. 上游执行（drive）：
  │     ├─ 观察 usageMetadata -> AgyUsageRecorder (Drop/finalize 幂等单次落库 usage_records)
  │     └─ 观察 429 RESOURCE_EXHAUSTED -> AccountService::schedule_agy_quota_refresh(account_id)
  └─ 4. 后台到期刷新：UsagePollerService::for_resets 扫描 AGY ResetPending 账号 -> 带并发/冷却守卫异步刷新

管理端（router.rs -> apps/web）
  ├─ GET /admin/accounts & GET /admin/accounts/:id
  │     ├─ v3_scheduling（真实 bound_sessions / next_send_at_ms + groups.{gemini, claude_gpt}）
  │     └─ agy_group_request_usage（按模型组对齐官方 5h / weekly 周期的 WindowUsageStats）
  ├─ GET /admin/accounts/:id/scheduling（含 groups 摘要 + 共享 snapshot）
  ├─ GET /admin/accounts/:id/scheduling/sessions（直接复用现有接口，前端解除 AGY 屏蔽）
  └─ PUT /admin/accounts/:id（AGY 放行 five_hour_usage_limit_percent & seven_day_usage_limit_percent）
```

---

## 2. 后端核心设计

### 2.1 模型组抽象与额度投影（`model/account.rs`）

新增共享枚举 `AgyQuotaGroup`（`Gemini` / `ClaudeGpt`）及辅助结构 `AgyGroupWindowReading`：

- **模型归属** `AgyQuotaGroup::for_model(model: &str) -> Option<Self>`：
  - 小写后 `starts_with("gemini-")` -> `Some(Self::Gemini)`（组 ID `"gemini"`）
  - 小写后 `starts_with("claude-")` 或 `starts_with("gpt-")` -> `Some(Self::ClaudeGpt)`（组 ID `"claude_gpt"`）
  - 其他未知前缀 -> `None`
- **共享窗口解析** `Account::agy_group_windows(&self, group: AgyQuotaGroup, now_ms: i64) -> AgyGroupWindows`：
  - 校验 `usage_data["platform_quota"]["groups"]["observed_at_ms"]` 为有效正毫秒且 `<= now_ms`（沿用现有 `agy_quota_exhaustion` 逻辑）。
  - 匹配规则沿用现有优先级：先按窗口 `id`（`gemini-5h` / `gemini-weekly` / `3p-5h` / `3p-weekly`），再兜底匹配组名（`"Gemini Models"` / `"Claude and GPT models"`）。
  - 提取 `five_hour`（`period == "5h"`）与 `weekly`（`period == "weekly"`）的 `remaining_fraction: Option<f64>`（限定有限且 `0.0..=1.0`）、`remaining_amount: Option<u64>` 与 `reset_at: Option<DateTime<Utc>>`。
- **额度投影** `Account::usage_quota_for_group(&self, group: Option<AgyQuotaGroup>, now_ms: i64) -> UsageQuota`：
  - CC 账号继续走现有 `usage_quota(now_ms)`（保持 100% 兼容）。
  - AGY 账号：
    - 若 `group == None`：返回中性 `UsageQuota { remaining: 0.5, state: UsageQuotaState::Unknown }`。
    - 若 `group == Some(g)`：检查该组 `5h` 与 `weekly` 两个窗口：
      - 存在有效 `remaining_fraction`（或 `remaining_amount == Some(0)` 视为 `0.0`）：
        - 若 `reset_at` 存在且 `reset_at <= now_ms`：标记 `reset_pending = true` 并忽略过期旧值；
        - 若 `reset_at` 缺失且 `remaining_fraction == 1.0`（明确零用量）：允许参与计算（与 CC 明确零用量一致）；
        - 若 `reset_at > now_ms`：纳入 `remaining = min(remaining, remaining_fraction)`。
      - 汇总状态与 CC 完全一致：`ResetPending` 优先于 `Observed`，无有效观测则为 `Unknown`（`remaining = 0.5`）。
- **过期检测** `Account::agy_has_reset_pending(&self, now_ms: i64) -> bool`：任一模型组存在 `ResetPending` 即为真，供后台低频刷新判断。
- **用量控制线判定** `Account::agy_group_usage_limit_reached(&self, group: AgyQuotaGroup, now: DateTime<Utc>) -> bool`：
  - 检查 `five_hour_usage_limit_percent`（对 `5h` 窗口）与 `seven_day_usage_limit_percent`（对 `weekly` 窗口）。
  - 仅在 `limit ∈ 1..=100`、窗口存在有效未过期 `reset_at > now`、且已用比例 `(1.0 - remaining_fraction) * 100.0 + 1e-9 >= limit as f64` 时触发。未知或已过期窗口不触发拦截（与 CC `account_usage_limit_reached` 一致）。

### 2.2 `V3Scheduler` 模型组评分与重置偏好（`service/v3_scheduling.rs`）

- **移除 AGY 权重清零**：`SchedulingConfig::for_account` 不再对反重力清零 `weights[1]` 与 `reset_weight`（直接保留全局生效配置）。
- **按模型组计算重置因子** `SchedulingConfig::reset_factor_for_group(&self, account: &Account, group: Option<AgyQuotaGroup>, now_ms: i64) -> f64`：
  - CC 账号沿用原 `five_hour`（`period = 18000.0`）与 `seven_day`（`period = 604800.0`）公式。
  - AGY 账号按指定 `group` 的有效 `5h`（`18000.0`）与 `weekly`（`604800.0`）窗口，复用完全相同的半衰公式 `weight * half / (half + remaining_s)`（`half = period / 7.0`），仅对存在有限有效 `remaining_fraction` 且未来 `reset_at > now_ms` 的窗口累加。
- **选号与汇总共用同一公式**：
  - `SchedulingRequest` 携带 `quota_group: Option<AgyQuotaGroup>`（由 `begin_agy_scheduling` 根据解析模型填充，CC 为 `None`）。
  - `V3Scheduler::factors_for_units` 读取 `quota_group`，调用 `account.usage_quota_for_group(quota_group, now_ms)` 与 `config.reset_factor_for_group(&candidate.account, quota_group, now_ms)`。
  - 新增 `V3Scheduler::factors_for_group(&self, candidate, config, now_ms, group)` 供管理摘要 `v3_summary` 按组复用，保证管理页展示分数与真实选号分数 100% 同源。

### 2.3 AGY 发送准入切换为 FIFO 平滑发送（`service/agy_account.rs` & `service/gemini.rs`）

- **候选列表与 `next_send_ms`**（`agy_account.rs::rank_agy_candidates`）：
  - 新会话候选不再使用 `get_account_rpm_status().saturated` 一刀切剔除；改为读取 `self.selection_scheduler.store.next_send(account.id, send_interval_ms(account.rpm_limit)).await?` 填入 `SchedulingCandidate.next_send_ms`，交由 `V3Scheduler::choose` 依据 `wait_seconds` 预算与 `load` / `queue` 因子公平排序与排队。
  - 硬过滤层增加模型组控制线检查：`if check_quota` 时同时检查 `agy_quota_exhaustion.blocks_model(model)` 与 `account.agy_group_usage_limit_reached(group, now)`。
    - 既有绑定会话的边界与 CC 一致：若绑定账号仅因本地用量上限控制线触发（且存在其他可用候选或处于控制线限制），按 CC `eligible_accounts` 语义不将新消息强制锁死在超限账号（工具续轮 `receipt_account.is_some()` 仍强制原账号以保续轮正确性）。
    - 区分错误提示：全部候选因耗尽被拒返回「AGY 对应模型组额度已用尽」，因配置用量上限被拒返回「所有可用 AGY 账号对应模型组均已达到配置的用量上限」。
- **主流程与重试准入**（`gemini.rs`）：
  - 替换 `gemini.rs:2469-2512` 的 `claim_binding` + `acquire_account_rpm` 为统一的 `timeout_at(admission_deadline, scheduling.admit(&current)).await`：
    - `Ok(Err(AppError::SchedulingConflict))`：沿用原冲突重试分支（释放 `claim`，如有 `history` 则重查 `continuation` 后 `continue`）。
    - `Ok(Ok(permit))`：持有 `SendPermit` 至发起真实上游提交（`transport.send_agy` 前或 `drive` 内部发起时调用 `permit.submitted()`，遵循 CC 契约：绑定失败/取消不消费发送节拍）。
    - WebSearch 分支（`gemini.rs:2531`）在发起 `transport.send_agy(..., AgyOperation::Search)` 时同样调用 `permit.submitted()`。
  - 替换 `drive()` 内两处重试点的 `acquire_account_rpm`（`gemini.rs:4493` 凭据代次修正重试、`gemini.rs:4845` 401 恢复重试）：改为通过 `scheduling.admit(&account)` 取得 `SendPermit` 并在 `resend_generation` 发送时记点 `permit.submitted()`（注意重试时 `timeout_at(until, scheduling.admit(&account))` 不突破原 `first_output_limit` / `deadline`）。
- **管理摘要 `v3_summary`**（`account.rs:1944-2029`）：
  - 移除 AGY 专用的 `get_account_rpm_status` 覆盖分支，与 CC 统一读取 `scheduler.store.next_send(account.id, send_interval_ms(account.rpm_limit))`。
  - `router.rs`（`list_accounts`、`get_account`、`account_scheduling`）为 AGY 账号传入真实 `bound_sessions`（来自 `scheduler.store.counts`），不再传 `0`。

### 2.4 低频事件/到期驱动的 AGY 后台额度刷新

因每次 `refresh_agy_usage` 需启动编排侧临时容器，设计必须严格防止容器风暴：

1. **协调器 `AgyQuotaRefreshCoordinator`**（挂在 `AccountService` 内）：
   - 全局并发信号量：`Arc<Semaphore>`，容量固定 `2`（最多同时刷新 2 个 AGY 账号）。
   - 去重与冷却表：`Mutex<HashMap<i64, AgyRefreshTrack>>`（记录 `in_flight: bool`、`last_started_at: Instant`、`last_reason`）。
   - 冷却阈值：
     - 到期触发（`ResetExpired`）：单账号间隔 ≥ **300 秒（5 分钟）**。
     - 限流触发（`ResourceExhausted`）：单账号间隔 ≥ **180 秒（3 分钟）**。
   - 入口方法：`AccountService::trigger_agy_quota_refresh(self: &Arc<Self>, account_id: i64, reason: AgyRefreshReason) -> bool`：
     - 快速同步检查冷却与 `in_flight`，不满足直接返回 `false`（热路径零阻塞、不 spawn）。
     - 满足则标记 `in_flight = true`，`tokio::spawn` 后台任务：
       1. 检查 `system_update::admission()`（升级窗口静默退出）；
       2. `try_acquire_owned` 全局并发信号量（满载时等待或放弃，不堆积任务；推荐 `try_acquire_owned` 失败即回滚 `in_flight` 交由下轮扫描重试，彻底杜绝队列堆积）；
       3. 重新读取账号、`work_controls.snapshot(account_id)` 与 `agy_credential_state(account_id)`：仅在 `status == Active`、`work_enabled == true`、`credential_state.phase == "ready"`（且若为 `ResetExpired`，复核 `agy_has_reset_pending(now_ms)` 仍为真）时执行 `self.refresh_usage(account_id).await`；
       4. `finally`（RAII guard）释放 `in_flight` 并记录 `last_started_at`。
2. **两个触发源**：
   - **到期驱动**：`UsagePollerService::for_resets` 改为调用 `account_svc.list_platform_accounts()`：
     - CC 账号保持原 `PollMode::ResetWindows` 串行刷新行为不变；
     - AGY 账号发现 `a.agy_has_reset_pending(now)` 时调用 `account_svc.trigger_agy_quota_refresh(a.id, AgyRefreshReason::ResetExpired)`（异步受并发与 5 分钟冷却控制，不阻塞 CC 轮询循环）。
     - `PollMode::ConfiguredAccounts`（旧实例 `auto_poll_usage`）仍**明确跳过 AGY**（`a.is_claude_code()`）。
   - **事件驱动**：`gemini.rs:4779` 观测到上游 `429 RESOURCE_EXHAUSTED` 时，调用 `account_service.trigger_agy_quota_refresh(account.id, AgyRefreshReason::ResourceExhausted)`，尽快将上游耗尽状态同步回 `platform_quota.groups`，避免后续请求继续打到已耗尽的模型组。

### 2.5 离线静态价格目录升级与多厂商计价（`service/usage_pricing.rs`）

- **离线快照更新**：
  - 将 `services/gateway/src/service/claude-pricing.json`（保留原文件名避免破坏嵌入路径，或重命名为 `model-pricing.json` 并同步更新 `settings-database.md` — **选保留/升级为 `model-pricing.json` 并在 `usage_pricing.rs` 与 spec 同步**，命名更准确反映多厂商目录）更新为基于上游 `Wei-Shaw/model-price-repo`（commit `7d9f0ab97`, 2026-12-06, `sha256=9c7f6fa1`）生成的精简全量目录（覆盖 Claude、Gemini 2.5/3/4 含 `gemini-4-neon`/`argon`/`carbon`/`hydrogen`、GPT-5/5.6/6/6.2）+ `Wei-Shaw/sub2api` `main` 显式白名单条目（`gpt-oss:120b` $0.15/$0.60、`gpt-oss:20b` $0.07/$0.30）。
  - `version` 字段采用明确可追溯标识（如 `"model-price-repo-7d9f0ab97-sub2api-main"`），写入新产生的 `usage_records.price_version`；**绝不回算历史已落库记录**。
- **型号归一化与不猜价原则**：
  - 小写、去除首尾空白、去除 `[1m]` 后缀、去除常见平台前缀（如 `models/`）；
  - 点号与短横线兼容归一化（如 `gemini-3.6-flash` <-> `gemini-3-6-flash`，`gpt-oss-120b` <-> `gpt-oss:120b`）；
  - 思考档位后缀剥离：仅在剥离末尾 `-high` / `-low` / `-medium` / `-tiered` 后命中已知公开基础型号时继承基础价；
  - 8 位日期后缀剥离沿用现有规则；
  - **严格禁猜价**：裸 `gpt-oss`、未知代际型号（如未来未收录的 `gemini-5-*`）必须返回 `None`，不得按系列兜底。
- **长上下文阶梯支持**：
  - `Price` 结构兼容 `long_context_input_token_threshold` / 倍率，并新增支持 `model-price-repo` 的 `input_cost_per_token_above_200k_tokens`、`output_cost_per_token_above_200k_tokens`、`cache_read_input_token_cost_above_200k_tokens`（当 `context > 200_000` 且存在 `above_200k` 单价时直接采用对应单价，覆盖 Gemini 2.5/3/4 Pro 长上下文计费）。

### 2.6 AGY 双入口统一落库 `usage_records` 与按模型组聚合

- **写入链路**（`service/gemini.rs` + `router.rs`）：
  - `GeminiService` 持有 `usage_store: Arc<UsageStore>`（通过 `GeminiService::with_usage_store` 或 `GeminiService::new(pool, usage_store)` 装配，测试默认可用同连接池构造）。
  - 无论是 `/v1beta/models/*`（`generate`）还是 `/v1/messages`（`generate_messages`），均进入统一的 `drive(...)`。
  - 在 `drive(...)` 内引入轻量 `AgyUsageRecorder`（独立于诊断 `AgyAttemptTrace`，即使诊断关闭也能准确统计费用）：
    - `record_id`：使用本次真实上游尝试的唯一 `attempt_id`（重试产生新 `attempt_id` 独立计费；若同一 `attempt_id` 重复更新，`UsageStore` 的 `ON CONFLICT(record_id)` 保证幂等）。
    - `model`：记录 `model.resolved`（已校验的目录模型名，如 `gemini-4-neon`、`claude-sonnet-5-5`、`gpt-oss-120b`），保证既能正确定价又能稳定归属 `AgyQuotaGroup`。
    - Token 换算（严格对齐 `gemini/messages.rs:411-416`，杜绝双计缓存）：
      - 维护每个字段的观测单调最大值：`prompt_max`、`cached_max`、`candidates_max`、`thoughts_max`、`archive_output_max`；
      - 映射为 `MessageUsage`：
        - `cache_read_input_tokens = cached_max`
        - `input_tokens = prompt_max.saturating_sub(cached_max)`
        - `output_tokens = candidates_max.max(archive_output_max).saturating_add(thoughts_max)`
        - `cache_write_* = 0`
    - 何时落库：仅在已收到有效上游响应（至少观测到 `usageMetadata` / `archive_output` 或正常终结的生成帧；纯 429/401/本地拒绝/连接失败且零用量不计入）；在 `drive` 正常完成、错误退出或 `Drop` 时仅通过 `once` 守卫触发一次异步 `usage_store.record(...)`（中断/缺少完整 `usageMetadata` 时 `partial = true`）。
    - 费用计算：调用 `usage_pricing::calculate_cost(&model.resolved, "", usage)`，未收录返回 `None`（落库 `cost_usd = NULL`，聚合计入 `unpriced_requests`）。
- **查询聚合**（`store/usage_store.rs`）：
  - **零 DDL 变更**：完全复用现有 `usage_records` 表与 `usage_records_account_time` 索引。
  - 新增 `UsageStore::agy_summaries(&self, accounts: &[Account], now: DateTime<Utc>) -> Result<HashMap<i64, AgyGroupRequestUsage>, AppError>`：
    - 为每个 AGY 账号生成 4 条窗口定义：`(account_id, "gemini", "five_hour", bound)`、`(account_id, "gemini", "seven_day", bound)`、`(account_id, "claude_gpt", "five_hour", bound)`、`(account_id, "claude_gpt", "seven_day", bound)`。
    - 窗口起止 `bound` 算法与 CC `window_bounds` 完全一致：
      - 读取该账号对应模型组的 `5h`（`Duration::hours(5)`）与 `weekly`（`Duration::days(7)`）窗口；
      - 有效未来 `reset_at > now` 且 `reset_at - now <= window_len` 时：`basis = "quota"`，`starts_at = reset_at - window_len`，`ends_at = reset_at`，`utilization = remaining_fraction.map(|f| (1.0 - f.clamp(0.0, 1.0)) * 100.0)`；
      - 否则：`basis = "rolling"`，`starts_at = now - window_len`，`ends_at = now`，`utilization = None`（不做外推）。
    - 单条 SQL 批量聚合（SQLite + PostgreSQL 通用）：
      ```sql
      WITH windows(account_id, model_group, kind, starts_at, ends_at) AS (VALUES ...)
      SELECT w.account_id, w.model_group, w.kind,
          COUNT(r.record_id) AS requests,
          CAST(COALESCE(SUM(r.input_tokens+r.output_tokens+r.cache_read_tokens+r.cache_write_tokens), 0) AS TEXT) AS tokens,
          COALESCE(SUM(r.cost_usd), CAST(0 AS DOUBLE PRECISION)) AS cost,
          CAST(SUM(CASE WHEN r.record_id IS NOT NULL AND r.cost_usd IS NULL THEN 1 ELSE 0 END) AS BIGINT) AS unpriced,
          CAST(COALESCE(SUM(r.partial), 0) AS BIGINT) AS partial
      FROM windows w
      LEFT JOIN usage_records r
        ON r.account_id = w.account_id
       AND r.started_at >= w.starts_at
       AND r.started_at < w.ends_at
       AND w.model_group = CASE
             WHEN LOWER(r.model) LIKE 'gemini-%' THEN 'gemini'
             WHEN LOWER(r.model) LIKE 'claude-%' OR LOWER(r.model) LIKE 'gpt-%' THEN 'claude_gpt'
             ELSE ''
           END
      GROUP BY w.account_id, w.model_group, w.kind
      ```
    - 外推公式与 CC 完全一致：`estimated_total_cost_usd = utilization.filter(|pct| *pct > 0.0 && cost_usd > 0.0).map(|pct| cost_usd * 100.0 / pct).filter(|c| c.is_finite())`。

---

## 3. 管理端 API 契约

### 3.1 `GET /admin/accounts` & `GET /admin/accounts/:id`

对 `platform == "antigravity"` 账号新增/补全字段（保持已有字段向后兼容）：

```jsonc
{
  // 新增：与 CC 一致的 5h/7d 用量上限（原字段已存在，现在对 AGY 可读写）
  "five_hour_usage_limit_percent": 80,
  "seven_day_usage_limit_percent": 90,

  // 升级：v3_scheduling 增加真实 bound_sessions / next_send_at_ms 及双模型组明细
  "v3_scheduling": {
    "config": { "mode": "smart", "wait_seconds": 30, "weights": [0.25, 0.25, 0.25, 0.25], "reset_weight": 0.2, "queue_weight": 0.2, "reset_window_weights": [0.6, 0.4] },
    "factors": { /* 向后兼容：取已观测组中较紧/较低分，无组时中性 */ },
    "capacity": { /* 向后兼容：整体可接单状态 */ },
    "bound_sessions": 4,
    "active_sessions": 2,
    "unbound_requests": 0,
    "next_send_at_ms": 1765123456789,
    "groups": {
      "gemini": {
        "label": "Gemini Models",
        "factors": { "load": 0.85, "quota": 0.68, "quota_state": "observed", "health": 1.0, "latency": 0.91, "score": 0.842, "reset": 0.32, "queue": 0.95, "wait_score": 0.86, "estimated_wait_ms": 0, "wait_basis": "pacing" },
        "capacity": { "immediate": true, "can_queue": true, "reason": "ready", "earliest_submit_at_ms": 1765123456000 },
        "quota_exhausted": false,
        "usage_limit_reached": false
      },
      "claude_gpt": {
        "label": "Claude and GPT models",
        "factors": { "load": 0.85, "quota": 0.24, "quota_state": "observed", "health": 1.0, "latency": 0.91, "score": 0.615, "reset": 0.48, "queue": 0.95, "wait_score": 0.67, "estimated_wait_ms": 0, "wait_basis": "pacing" },
        "capacity": { "immediate": false, "can_queue": false, "reason": "usage_limit_reached", "earliest_submit_at_ms": 1765123456000 },
        "quota_exhausted": false,
        "usage_limit_reached": true
      }
    }
  },

  // 新增：按模型组对齐官方周期的网关费用统计（结构完全复用 WindowUsageStats）
  "agy_group_request_usage": {
    "recorded_since": "2026-12-01T00:00:00.000Z",
    "gemini": {
      "five_hour": { /* WindowUsageStats */ },
      "seven_day": { /* WindowUsageStats */ }
    },
    "claude_gpt": {
      "five_hour": { /* WindowUsageStats */ },
      "seven_day": { /* WindowUsageStats */ }
    }
  }
}
```

- `GET /admin/accounts/:id/scheduling` 返回相同的 `summary`（包含 `groups`）与 `snapshot`。
- `GET /admin/accounts/:id/scheduling/sessions` 原后端已不区分平台，前端解除 `props.antigravity` 跳过逻辑即可复用。
- `PUT /admin/accounts/:id`（AGY）：`update_agy_fields_locked` 白名单追加 `"five_hour_usage_limit_percent"` 与 `"seven_day_usage_limit_percent"`，继续由已有的 `validate_account_usage_limits(&candidate)?` 校验 0–100 范围；`auto_poll_usage` 仍不在白名单内。
- 兼容性：`agy_request_usage` 字段可暂时在后端保留（或仅由旧消费方兼容），前端全面切换为 `agy_group_request_usage`。

---

## 4. 前端 UI 设计与审美约束（Implementer 实施红线）

> 本节为 Codex 实施窗口的**强制视觉规范**。所有样式必须写在 `apps/web/src/accounts.css` 的 `@layer components` 内，100% 使用 `console-v2` 既有 `--ui-*` token 与组件库原语，并通过 `node apps/web/tests/theme.test.mjs` 静态校验。

### 4.1 视觉红线（禁止项）
- **禁止**写死任何十六进制/RGB/HSL 颜色、硬编码 `border-radius`、渐变背景或 Tailwind 残余类（如 `text-muted-foreground`、`text-amber-*`、`bg-slate-*`）。
- **禁止**在卡片 `.account-routing` 右侧并排放置两个独立深色/高饱和 `Badge`，或输出超宽文本导致左侧「请求内核」被挤压换行/截断。
- **禁止**手写原生 `<button>` 充当模型组 Tab 切换器——必须复用 `@/components/ui/segmented`。
- **禁止**给「按模型查看」（`.agy-model-quotas`）中的逐模型行渲染 `UsageWindowStats` 或「统计待更新」。
- **禁止**在 4 个窗口都无数据时重复输出 4 行「统计待更新」。

### 4.2 账号卡片 & 详情页头部：双模型组评分徽章

1. **账号卡片 `.account-routing > button`（宽度预算 ≤ 116px）**：
   - 当 `account.platform === 'antigravity'` 且存在 `v3_scheduling?.groups` 时，渲染单个统一的 `Badge`（`variant="default"`，附加类 `.account-score.account-score-groups`）：
     ```html
     <!-- 卡片内：单个柔和容器内两行精密对齐，宽度约 106–112px，与 CC「智能评分 82.5」视觉体量相当 -->
     <Badge :variant="a.v3_scheduling ? 'default' : 'secondary'" class="account-score" :class="{ 'account-score-groups': agyGroupScores(a).length > 0 }">
       <template v-if="agyGroupScores(a).length">
         <span v-for="item in agyGroupScores(a)" :key="item.key" class="account-score-group-row">
           <span class="account-score-group-name">{{ item.shortLabel }}</span>
           <strong>{{ item.scoreText }}</strong>
         </span>
       </template>
       <template v-else>{{ activeSchedulingScore(a) }}</template>
     </Badge>
     ```
   - 文案标签固定为清晰无歧义的 **`Gemini`** 与 **`Claude/GPT`**（不造 `3P` / `C/G` 等生僻缩写）；数值保留 1 位小数（如 `84.2`、`61.5`）。
   - CSS 规格：
     - `.account-score-groups`：`display: flex; flex-direction: column; gap: 2px; height: auto; padding: 4px 8px; min-width: 104px; border-radius: var(--ui-radius-control);`
     - `.account-score-group-row`：`display: flex; align-items: baseline; justify-content: space-between; gap: 8px; line-height: 1.3; white-space: nowrap;`
     - `.account-score-group-name`：`font-size: var(--ui-font-size-xs); font-weight: 600; opacity: 0.78;`
     - `.account-score-group-row strong`：`font-size: var(--ui-font-size-xs); font-weight: 800; font-variant-numeric: tabular-nums;`
   - 效果：左侧 `1.5.20 V2（交互终端）` 在 1440px（3 列）与 1680px（4 列）下完整舒展；右侧双行数字小数点垂直对齐，与 CC 卡片高度差仅 ~14px，克制干净。
2. **账号详情概览头部 `.account-overview-status`（宽 820px，充足水平空间）**：
   - 解除 `v-if="detailAccount.platform !== 'antigravity'"` 屏蔽，改为渲染单行双组徽章（`.account-score.account-score-inline-groups`）：
     `Gemini 84.2` `|` `Claude/GPT 61.5`（中间用 `1px × 10px` 低对比度竖线 `color-mix(in srgb, currentColor 24%, transparent)` 分隔，`tabular-nums`）。
   - 仅一组有数据时不渲染多余分隔线；`v3_scheduling` 缺失时保持 `secondary`「评分待更新」。

### 4.3 `AgyAccountUsage.vue` + `AgyQuotaRow.vue` + `UsageWindowStats.vue`（四窗贴行与呼吸感）

1. **头部与记录起始行（对齐 CC `.account-usage-windows`）**：
   - `<header>`：左侧 `<h3>平台额度</h3>`，右侧依次为 `<small>{{ quotaObservedTimeLabel }}</small>`（格式 `HH:mm 更新`，缺失时不占位）+ `<router-link>请求记录 →</router-link>`。
   - 若存在 `agy_group_request_usage?.recorded_since`，紧随头部渲染一行克制的 `<p class="usage-record-start">网关记录始于 MM/DD</p>`；若统计整体缺失（接口异常），只在此处渲染一次 `<p class="usage-record-start">统计待更新</p>`，不在 4 个窗口重复刷屏。
2. **双模型组视觉分层（`.agy-quota-groups` / `.agy-quota-group`）**：
   - 保持在卡片主白底（深色下 `#171824`）上，不做多余嵌套灰框，避免与上方 `.account-routing` 的 `EntityBlock` 形成“框套框”。
   - 两组之间使用轻盈分隔线：
     - `.agy-quota-groups { gap: calc(var(--ui-space-unit) * 3); }`
     - `.agy-quota-group + .agy-quota-group { padding-top: calc(var(--ui-space-unit) * 2.5); border-top: 1px solid var(--ui-color-line); }`
   - 组标题 `<h4>`：`font-size: var(--ui-font-size-sm); font-weight: 700; color: var(--ui-color-text-2); letter-spacing: 0.01em;`
3. **单窗口行排版顺序（`AgyQuotaRow.vue`）**：
   - 接受可选 props：`stats?: WindowUsageStats | null`、`statsLabel?: string`、`limitPercent?: number`（仅共享组窗口传入；「按模型查看」列表不传 `stats`）。
   - 内部严格采用清晰的主次 4 层垂直节奏（组内 `.agy-quota-windows` 行距 `10px`，单行内元素间距 `4px`）：
     1. **第一行（强信息锚点）**：左 `.agy-quota-label`（`5 小时` / `每周`，若 `limitPercent > 0` 追加柔和 `<span class="agy-quota-limit"> · 上限 {{ limitPercent }}%</span>`）| 右 `.agy-quota-value`（`已用 X% · <strong>剩余 Y%</strong>`，保留原类名确保回归兼容）。
     2. **第二行（视觉进度锚点）**：`.usage-window-bar`（6px 圆角进度条，紧贴百分比下方）。
     3. **第三行（交互费用摘要，仅传入 `stats` 时渲染）**：`<UsageWindowStats :stats="stats" :label="statsLabel" :hide-empty-placeholder="true" />`，单行 `text-overflow: ellipsis; white-space: nowrap;`，`.usage-stats .fui-info-trigger:hover` 轻微提亮为 `--ui-color-primary-text`（配柔和 `text-decoration: underline dotted` 提示可悬停），悬停弹出与 CC 完全一致的 `.usage-cost-bubble`（白底 + `--ui-shadow-pop` + 2×2 `.usage-bubble-grid` + 细分隔线 + 口径说明）。
     4. **第四行（最轻辅助信息）**：`<small v-if="reset" class="agy-quota-reset">{{ reset }}</small>`（`--ui-color-text-4`，`tabular-nums`）。
   - 气泡标题支持模型组上下文：向 `UsageWindowStats` 增加可选 prop `titlePrefix?: string`（例如 `'Gemini'` / `'Claude/GPT'`），气泡 `<header>` 渲染为 `Gemini · 5 小时用量统计` / `Claude/GPT · 每周用量统计`（CC 未传 `titlePrefix` 时保持原 `5 小时用量统计` / `7 天用量统计` 零变化）。
4. **详情页清理**：
   - 移除 `AgyAccountUsage.vue` 中 `v-if="expanded"` 的旧 `<h3>网关用量</h3>`（`.agy-gateway-windows`）纯滚动重复块；保留 `按模型查看` 折叠明细（且不对其渲染 `UsageWindowStats`）。

### 4.4 `SchedulingDetails.vue`：模型组 `Segmented` 切换与会话表补齐

- **模型组切换条**：
  - 仅当 `props.antigravity && summary?.groups` 存在时，在 `.scheduling-meta` 上方或同行左侧呈现 `@/components/ui/segmented`：
    - 选项由后端返回的 `summary.groups` 组装：`{ value: 'gemini', label: 'Gemini', count: scoreText }` 与 `{ value: 'claude_gpt', label: 'Claude / GPT', count: scoreText }`（缺组则禁用或省略）。
    - 默认选中第一个有效组（若某组处于 `quota_exhausted` / `usage_limit_reached` 不必强制跳转，优先固定 `gemini` 并在账号切换时重置，保证稳定预期）。
- **分组联动区 vs 账号共享区**：
  - **随模型组切换**：4 格 KPI（`.scheduling-metrics` 的综合评分、准入状态/原因等）、因子进度条（`.scheduling-factors`：解除 `!props.antigravity` 屏蔽，完整展示 `负载`、`额度`、`健康`、`首输出延迟（汇总）`、`重置偏好`、`排队偏好`）、额度周期/控制线说明（`reset_pending` / `unknown` / `usage_limit_reached`）。
  - **账号共享（切换组不闪动、不重拉接口）**：已绑定会话数 / 活跃会话数（解除 `v-if="!antigravity"` 屏蔽）、阶段计数条（`.scheduling-phases`）、真实提交时间轴 SVG（`.scheduling-timeline`）、网关绑定会话表（`.scheduling-sessions`，解除 `v-if="!antigravity"` 屏蔽并正常调用 `api.accountSchedulingSessions`）。
- **准入原因文案**（`apps/web/src/lib/scheduling.ts`）：
  - 补全 `quota_exhausted`（`模型组额度已用尽`）与 `usage_limit_reached`（`已达用量上限`）等中文标签。

### 4.5 账号编辑表单（`Accounts.vue`）

- 在 `容量与优先级` section 中，对 AGY 同样展示 `5 小时用量上限（%）` 与 `7 天用量上限（%）`（复用现有 `NumberInput` + `.account-edit-grid`）。
- 保存差异构造逻辑（`saveAccount`）在 AGY 模式下把有变化的 `five_hour_usage_limit_percent` / `seven_day_usage_limit_percent` 加入 PATCH payload；继续隐藏 `auto_poll_usage`、`allow_fast_mode`、`upstream_session_pool_*`。

---

## 5. 兼容性、发布与回滚

- **向后兼容**：
  - `usage_records` 表结构零变更，旧历史记录完全可读且不被回算。
  - `v3_scheduling` 保留顶层 `factors` / `capacity`，新增可选 `groups` 字段；老前端或外部脚本仅读取顶层字段时零破坏。
  - 新价格目录离线打包在二进制中，不依赖外网或本机其他仓库路径。
- **回滚策略**：
  - 按波次提交/验证；若某一波次出现回归，可按波次粒度回退对应模块代码，因无数据库 DDL 变更，回滚零数据迁移成本。
  - 若需临时关闭 AGY 事件驱动刷新或控制线，只需将 `five_hour_usage_limit_percent`/`seven_day_usage_limit_percent` 置 `0` 或回退协调器调用即可恢复原状。
