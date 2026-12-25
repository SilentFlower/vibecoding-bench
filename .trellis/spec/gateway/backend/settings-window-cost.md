---
applies_to: [services/gateway/src/service/usage_pricing.rs, services/gateway/src/store/**, services/gateway/src/model/window_anchor.rs]
triggers: [请求窗口费用, usage_pricing, 窗口重锚, usage-anchor]
---

# 网关请求窗口费用契约

## Scenario: 网关请求窗口费用

### 1. Scope / Trigger

- 修改网关业务用量记录、离线静态价格目录、CC 5h／7d 与 AGY 模型组窗口汇总（`request_usage` / `agy_group_request_usage`）、周期中途重置重锚与观测时刻对齐或卡片统计展示时适用。官方额度百分比与本地请求费用属于不同数据源，不能把订阅额度解释成固定美元余额。

### 2. Signatures

- `UsageStore::migrate` / `UsageStore::record`：幂等建表（SQLite／PG 共用 SQL，零额外 DDL）；按 `record_id` 唯一键落库。
- `UsageStore::summaries` / `UsageStore::agy_summaries`：共用单条数据库内 CTE 聚合 SQL（每窗口 5 绑定参数含 `estimate_ends_at`），分别批量汇总 CC（`five_hour`/`seven_day`）与 AGY（`gemini`/`claude_gpt`）窗口。
- `model/window_anchor.rs`：`UsageAnchorWindow`（6 规范键：`five_hour`/`seven_day`/`gemini-5h`/`gemini-weekly`/`3p-5h`/`3p-weekly`）、`WindowCycleTrack`、`WindowCycleAnchor`、`observe_window_cycle`、`sync_agy_window_anchors`、`apply_manual_anchor`。
- `AccountStore::get_by_id_with_raw_usage` / `get_usage_snapshot` / `compare_and_swap_usage`：基于原始 `usage_data` 文本的跨进程数据库级 CAS 更新，支持不推进 `usage_fetched_at` 与 AGY `ready` 凭据代次校验。
- `AccountService::reanchor_usage_window(id, window)` 与 `POST /admin/accounts/:id/usage-anchor`：手动重锚指定有效官方周期。
- `GET /admin/accounts`、`GET /admin/accounts/:id` 与 `GET /admin/accounts/:id/scheduling`：三处统一对 CC 返回 `request_usage`、对 AGY 返回 `agy_group_request_usage`（列表与详情保留兼容字段 `agy_request_usage`）。
- `WindowUsage`：`requests`、`tokens`、`cost_usd`、`unpriced_requests`、`partial_requests`、`starts_at`、`ends_at`、`basis: "quota" | "rolling"`、`coverage_complete`、`estimated_total_cost_usd` 及可选重锚元数据 `anchor_started_at`、`anchor_base_used_pct`、`anchor_reason: "mid_cycle_reset" | "manual"`。

### 3. Contracts

- **采集与防双计**：CC 只采集实际转发的 `/v1/messages`（JSON/SSE/gzip/提前断开均经一次性上下文按 `merge_message_usage` 最大值收口；缓存命中/mock/count_tokens/手动查询不计入）。AGY 统一覆盖 `/v1beta/models/*` 与 `/v1/messages`，经 `AgyUsageRecorder` 按 `attempt_id` 幂等落库：跨帧取最大值，`input = prompt - cached`、`cache_read = cached`、`output = (candidates + thoughts).max(archive_output)` 防止缓存与思考量双计；中断/`Drop` 保留 `partial = 1`，无用量且非完整响应不写空行。
- **离线定价**：内置 `src/service/model-pricing.json`（快照 `model-price-repo-7d9f0ab97-sub2api-main`），规范化顺序为去空白转小写、`.`→`-`、去 `models/` 与 `[1m]`、`gpt-oss-{120b,20b}` 别名映射、最多各剥离一次思考档位与 8 位日期后缀；未知型号与裸 `gpt-oss` 严格返回 `None` 计入 `unpriced_requests`。上下文 `> 200_000` 优先匹配显式 `*_above_200k_tokens*` 阶梯单价；已记录费用不回算；热路径零外网请求。
- **存储与 64 位精度**：`usage_records` 仅存数值摘要与 UTC RFC3339 毫秒时间，按时间保留 8 天禁止按条数截断；Token 在库内以 `CAST(COALESCE(SUM(...), 0) AS TEXT)` 传回防 SQLite 32 位溢出。读取或手动重锚严禁 `DELETE usage_records`。
- **窗口起算与中途重置重锚**：
  - 常规周期起点为有效未来 `reset_at - duration`（`reset_at <= now + duration`）；AGY 桶 ID 优先于旧组名并校验 `observed_at_ms`；缺失/非法/过期 `reset_at` 回退 `basis = "rolling"` 且 `estimated_total_cost_usd = null`。
  - 各窗口在 `accounts.usage_data["window_anchors"]` 持久化 `{ last_observed_at, last_used_pct, last_reset_at, anchor? }`（零 DDL；`apply_capabilities` 与所有 `usage_data` 写入路径必须保留）。无 `window_anchors` 的存量账号首拍从历史快照与旧 `usage_fetched_at` 自动引导（首次仅更新单个 CC 窗口时同步为另一已有窗口固化原 `usage_fetched_at`）。
  - CC 响应头与预热在收到响应头当下冻结 `observed_at`，逆序旧观测同时拒绝覆写官方窗口与追踪状态；429 拒绝样本照常推进 `last_observed_at` 与水位但禁止触发回落锚定；未到期周期内缺失 `reset_at` 的样本保留历史高水位。
  - 同未到期周期内（或自然到期后官方给出非满周期重叠 `reset_at`）已用百分比显著回落时自动重锚（AGY 降幅 ≥ 1% 或自 ≥ 0.5% 归零；CC 降幅 ≥ 5% 或自 ≥ 2% 归零，阈值比较统一加 `1e-9` 浮点容差），以 `(observed_at, used_pct, "mid_cycle_reset")` 写入锚点；自然到期进入新满周期自动清空锚点。
  - 手动重锚 `POST /admin/accounts/:id/usage-anchor` 仅接受有效未到期官方周期且有占用率的窗口（否则 400）；AGY 须在凭据锁与数据库 `phase='ready' AND generation=$gen` 条件下 CAS 写入（变更中返回 503）；严禁推进 `usage_fetched_at`。
- **观测时刻对齐与增量外推**：
  - 展示的 `requests`/`tokens`/`cost_usd` 按 `[starts_at, reset.min(now))` 实时统计；`estimated_total_cost_usd` 分子 `estimate_cost` 额外限定 `r.started_at <= estimate_ends_at`（对齐官方快照 `observed_at`，无历史观测时刻时回退 `now`），消除 AGY 60–75 分钟刷新滞后虚高。
  - 无锚点或 `base_used_pct == 0` 时按 `estimate_cost * 100 / utilization` 估算（不以完整周期/无部分响应为隐藏门槛）；有非零基线锚点（`base_used_pct > 0`）时 `coverage_complete = false`，要求 `delta = utilization - base_used_pct + 1e-9 >= 1.0` 且 `estimate_cost > 0` 才按 `estimate_cost * 100 / delta` 外推，否则为 `null`。
  - 读取数据库失败时保留账号列表并返回空统计；前端不伪造零值，仅在有效官方周期且具占用率时展示「重新起算」按钮且同账号处理中互斥禁用，移动端无横向溢出。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 同一 `record_id` 重复 finalize / 同 SSE 多次 usage | 一条记录一次费用；保留字段最大值 |
| AGY `promptTokenCount` 含 `cachedContentTokenCount` | `input = prompt - cached`，`cache_read = cached`，不双计 |
| 未知模型／裸 `gpt-oss`／部分响应 | 未定价计 `unpriced_requests`；混合窗口仍按已知正费用与 `estimate_cost` 预估 |
| 缺少／非法／过期 `reset_at` | `basis=rolling`、`estimated_total_cost_usd=null`；手动重锚返回 400 |
| 未到期周期官方已用回落（AGY ≥1% / CC ≥5%） | 自动重锚排除重置前费用；非零基线需 `Δu ≥ 1%` 才恢复估算，自然到期自动清锚 |
| AGY 刷新滞后期间新进请求 | 展示 `cost_usd` 实时更新，预估分子仅计 `observed_at` 前费用 |
| 乱序延迟 CC 观测（如预热排空 60s 后落库） | `observed_at < last_observed_at` 时拒绝覆写官方窗口与追踪状态 |
| 双网关并发写 `usage_data` / AGY 非 `ready` 期重锚 | 原始文本 CAS 防丢更新；AGY 凭据变更中返回 503 |
| 窗口 Token 总数超 `i32::MAX` / DB 失败 | 文本传回完整 64 位整数；DB 失败脱敏记日志返回空统计，不阻断转发 |

### 5. Tests Required

- `model::window_anchor::tests::*`：AGY `0.93→0.94` 浮点边界、CC 5%/归零阈值与 1% 微抖防误判、429 推进水位不误锚、缺失 `reset_at` 保留未过期高水位、同周期二次重置与自然/短周期切换。
- `store::usage_store::tests::*`：`refresh_keeps_records_and_each_reset_selects_its_own_cycle`、`weekly_tokens_keep_precision_above_i32_max`、`committed_records_survive_independent_connection_and_reopening`、`unpriced_data_without_positive_cost_never_produces_total_estimate`、`partial_window_estimates_use_known_cost_like_sub2api`、`agy_summaries_keep_independent_model_group_windows_after_restart`、`agy_windows_prefer_bucket_ids_and_validate_legacy_group_observations`、`agy_mid_cycle_reset_excludes_prior_cost_and_estimates_from_delta`、`agy_and_cc_estimates_align_numerator_to_observed_at_while_display_stays_live`、`zero_base_mid_cycle_reset_estimates_immediately_on_first_spend`。
- `service::account::tests::{cc_cas_preserves_manual_anchor_across_dual_services_and_rejects_stale_prime_observation, agy_reanchor_enforces_ready_credential_phase_and_preserves_fetched_at}` 与 `handler::router::tests::usage_anchor_endpoint_and_three_get_routes_expose_cc_and_agy_anchors`。
- `service::gemini::usage::tests::records_maxima_once_on_finish_and_preserves_partial_usage_on_drop`、`gateway_usage_records_real_responses_once_without_telemetry`、`service::usage_pricing::tests::*`、`npm run build`。
