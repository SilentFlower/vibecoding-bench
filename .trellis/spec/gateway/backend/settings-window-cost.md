---
applies_to: [services/gateway/src/service/usage_pricing.rs, services/gateway/src/store/**]
triggers: [请求窗口费用, usage_pricing]
---

# 网关请求窗口费用契约

## Scenario: 网关请求窗口费用

### 1. Scope / Trigger

- 修改网关业务用量记录、多厂商离线静态价格目录、CC 5h／7d 费用汇总、反重力双入口落库与模型组窗口汇总（`agy_group_request_usage`）、账号分页 `request_usage` 或卡片统计展示时适用。官方额度百分比与本地请求费用属于不同数据源，不能把订阅额度解释成固定美元余额。

### 2. Signatures

- `UsageStore::migrate(pool: &AnyPool) -> Result<(), sqlx::Error>`：通过 `db::migrate` 幂等建表，SQLite／PostgreSQL 共用 SQL；反重力接入零 DDL 变更。
- `UsageStore::record(&self, record: &UsageRecord) -> Result<(), AppError>`：按 `record_id` 唯一键插入一次调用。
- `UsageStore::summaries(&self, accounts: &[Account], now: DateTime<Utc>) -> Result<HashMap<i64, RequestUsage>, AppError>`：在数据库内批量聚合当前页 CC 账号。
- `UsageStore::agy_summaries(&self, accounts: &[Account], now: DateTime<Utc>) -> Result<HashMap<i64, AgyGroupRequestUsage>, AppError>`：与 `summaries` 共用数据库内窗口聚合 SQL，按 `gemini` / `claude_gpt` 模型组批量汇总当前页反重力账号。
- `AgyGroupRequestUsage { recorded_since: Option<String>, gemini: AgyGroupWindowSet, claude_gpt: AgyGroupWindowSet }`、`AgyGroupWindowSet { five_hour: WindowUsage, seven_day: WindowUsage }`（`model/request_usage.rs`）。
- `GatewayService::new(account_svc, rewriter, telemetry_svc, settings_store, cache, usage_store)` 与 `GeminiService::with_usage_store(pool: AnyPool, usage_store: Arc<UsageStore>) -> Self`：共享全进程同一 `Arc<UsageStore>`。
- `AgyUsageRecorder::{new, observe, finish}`（`service/gemini/usage.rs`，`Drop` 调用 `finish(false)`）：反重力每次真实提交尝试的一次性账本观察器，按 `attempt_id` 作为 `record_id` 幂等写入。
- `GET /admin/accounts`、`GET /admin/accounts/:id` 与 `GET /admin/accounts/:id/scheduling`：保留既有分页与字段，CC 账号返回可选／可空 `request_usage`，AGY 账号返回可选／可空 `agy_group_request_usage`（列表与详情接口同时保留兼容字段 `agy_request_usage`）。
- 表 `usage_records` 保存账号、UTC 毫秒时间、模型、Token 数、可空费用、partial 和价格版本；`usage_stats_meta` 的 `recorded_since` 保存首次启用时间，不是可编辑 setting。

### 3. Contracts

- CC 侧只采集实际成功转发的 `/v1/messages`；普通 JSON、SSE、压缩与提前断开都通过同一一次性上下文收口。EOF、末帧、body error 与 Drop 不得重复写入。首次实际非流探针调用计入，本地缓存命中、mock、count_tokens 和手动 usage 查询不计入。
- 反重力侧统一覆盖 `/v1beta/models/*`（`generateContent` / `streamGenerateContent`）与 `/v1/messages`（`anthropic_messages`）两条入口，均经 `AgyUsageRecorder` 以本次尝试 `attempt_id` 为 `record_id` 收口并异步写入 `usage_records`：
  - 跨帧对 `usageMetadata` 的 `promptTokenCount`、`cachedContentTokenCount`、`candidatesTokenCount`、`thoughtsTokenCount`、`totalTokenCount` 及受信发送器归档输出 `archive_output` 各自取最大值；错误帧不计入。
  - 换算规则防缓存 Token 双计：`input_tokens = prompt.saturating_sub(cached)`、`cache_read_input_tokens = cached`、`output_tokens = candidates.saturating_add(thoughts).max(archive_output)`（`archive_output` 已含思考量，避免重复计入）。
  - `finish(true)` 与 `Drop`（`finish(false)`）通过 `self.record.take()` 保证最多落库一次；无任何用量计数且非完整生成响应时跳过写入。完整判定为 `complete && prompt.is_some() && (archive_output.is_some() || ((candidates.is_some() || thoughts.is_some()) && total.is_some()))`（兼容 `agy_tui` V2 归档输出与 V1 纯思考截断），不满足则 `partial = true`；重试重新创建观察器绑定新 `attempt_id`。
- CC 侧共用 `merge_message_usage` 的累计最大值语义；输入、输出、缓存读与缓存写总量分别累加，5m／1h 写入只是总写量明细，不能再次加入总 Token。采样和解码遵循[有界响应观察](./settings-response-events.md#scenario-messages-响应的有界事件观察)；未知模型、无用量、损坏响应和中断使用未定价／部分记录状态，不能假装免费且完整。
- 离线多厂商静态价格由 `src/service/model-pricing.json` 内置（替代已移除的 `claude-pricing.json`），当前快照版本为 `model-price-repo-7d9f0ab97-sub2api-main`（165 条目，源自 `Wei-Shaw/model-price-repo` 最新快照并吸收 `sub2api` `main` 显式规则，覆盖 Gemini / Claude / GPT / `gpt-oss:120b` / `gpt-oss:20b`）。`model_price(model)` 规范化顺序为：去除首尾空白转小写并将 `.` 替换为 `-`、剥离可选 `models/` 前缀与 `[1m]` 后缀、显式别名映射 `gpt-oss-120b`→`gpt-oss:120b` 与 `gpt-oss-20b`→`gpt-oss:20b`、再最多各剥离一次思考档位后缀（`high|low|medium|tiered|xhigh`）与 8 位数字日期后缀以命中显式目录条目；未知型号及裸 `gpt-oss` 严格返回 `None` 计入 `unpriced_requests`。上下文总量 `input + cache_read + cache_write > 200_000` 时优先应用目录中显式 `*_above_200k_tokens` / `*_above_200k_tokens_priority` / `cache_creation_input_token_cost_above_1hr_above_200k_tokens` 阶梯单价，缺省时沿原长上下文倍率规则。已记录费用不随目录更新回算；热路径零外网请求；资源随现有 Docker `COPY src` 进入构建。
- `usage_records` 只保存数值摘要，不保存正文、凭据和会话明文。时间统一为 UTC RFC3339 毫秒字符串；按时间至少保留完整周窗口，当前为八天，禁止按固定条数裁剪。已成功落库的记录重启后可读，异步尚未落盘的调用不承诺崩溃恢复。
- CC 两个窗口分别采用有效未来 reset 减去 5h／7d 作为开始时间，且 reset 不得超过该窗口长度；AGY 经 `agy_summaries` 在同一 SQL 内按 `LOWER(r.model)` 归属（`gemini-%` → `gemini`、`claude-%` / `gpt-%` → `claude_gpt`，CC `model_group=''` 不过滤）分别对齐各模型组 `5h` 与 `weekly` 官方 `reset_at`（优先匹配桶 ID `gemini-5h`/`gemini-weekly`/`3p-5h`/`3p-weekly`，再回退组名并校验 `observed_at_ms`）；均按请求开始时间的左闭右开区间汇总，查询上限不超过本次 now。reset 缺失、非法或到期时返回明确标为 `rolling` 的最近窗口且 `estimated_total_cost_usd` 为 null。
- `request_usage` 包含 `recorded_since`、`five_hour`、`seven_day`；`agy_group_request_usage` 包含 `recorded_since`、`gemini.{five_hour,seven_day}`、`claude_gpt.{five_hour,seven_day}`。各窗口字段统一为 `requests`、`tokens`、`cost_usd`、`unpriced_requests`、`partial_requests`、`starts_at`、`ends_at`、`basis: "quota" | "rolling"`、`coverage_complete`、`estimated_total_cost_usd`。
- Token 在数据库内聚合，通过 `CAST(COALESCE(SUM(...), 0) AS TEXT)` 经 SQLx Any 传回，再解析为 `i64`。SQLite 的聚合整数即使显式转为 `BIGINT`，SQLx Any 仍可能按 32 位解码。API 继续用数字返回 `tokens`。
- `cost_usd` 是已知部分的标准 API 折算费用，不是 A／U 用户结算。费用未确定的请求计入 `unpriced_requests`；不完整响应计入 `partial_requests`。读取数据库失败时 API 保留账号列表并返回空统计，前端不得填成零请求／零费用。
- 总额预估与本机 sub2api 一致：有效官方周期内，只要官方占用百分比（CC 取 `utilization`，AGY 取 `(1.0 - remaining_fraction) * 100.0`）和已记录费用为有限正数，就使用 `cost_usd * 100 / utilization`；启用、重启、采集间断、未定价或部分响应均不作为隐藏已有正费用预估的门槛。完整性字段保留为元数据，卡片不显示“部分记录”标签，金额标为“预计总费用”，不称为官方配额或余额。
- 列表刷新只读，不删除记录；5h 重置只切换自身周期，7d/weekly 按自己的 reset 切换，AGY 两个模型组相互独立。手动额度刷新成功后立即重读列表，正常页面维持既有 5 秒轮询，不新增自动 usage POST。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 同一 `record_id` 重复 finalize | 一条记录、一次请求费用 |
| 同一 SSE usage 多次出现 | 保留字段最大值，不累计重复事件 |
| AGY `promptTokenCount` 包含 `cachedContentTokenCount` | `input_tokens = prompt - cached`，`cache_read_tokens = cached`，不双计缓存 Token |
| AGY 中断、取消或 `Drop` | 仅落库一次并标记 `partial=1`；无用量且非完整生成时不写空行 |
| 未知模型／裸 `gpt-oss`／缺少 usage | 严格返回 `cost_usd=None` 并计入 `unpriced_requests`；没有已知正费用时不预估，混合窗口按已知正费用预估 |
| 上下文超过 200k（标准 vs `priority`/`fast`） | 按服务档位选用目录显式 `*_above_200k_tokens*` 阶梯单价，不回退低价档 |
| 中断、损坏或解码超限 | 保留部分数据事实，按已知正费用和有效正比例预估 |
| 缺少／非法／过期 reset（含 AGY 任一模型组） | 该窗口本地统计 `basis=rolling`、`estimated_total_cost_usd=null`，官方百分比未知／待更新；另一有效模型组不受影响 |
| 真实已知 0%（或 AGY `remaining_fraction=1.0`） | 允许显示 0%，不做除零外推 |
| 普通刷新／重启 | 已落库金额保留；不因重启重新等待完整周期才显示预估 |
| 5h reset 推进，7d 未推进 | 5h 只计新周期，7d 保留仍属于其周期的请求 |
| 窗口 Token 总数超过 `i32::MAX` | 返回完整的 64 位总数；超出 `i64` 范围时按读取失败处理 |
| 数据库读写失败 | 记录脱敏诊断，统计不可用或覆盖不完整；不阻断业务转发，不伪造零值 |

### 5. Scenarios and Examples

- 正常：同一请求按所属周期同时进入 5h／7d；完整周期的费用为 $12.50、官方占用为 10% 时，按网关记录估算 $125.00。
- 正常（AGY 双入口与双模型组）：经 `/v1beta/models/gemini-4-neon:streamGenerateContent` 观察到 `prompt=100, cached=40, candidates=20, thoughts=12` 时落库 `input=60, cache_read=40, output=32` 并仅归入 `gemini` 模型组；经 `/v1/messages` 调用 AGY Claude/GPT 模型的记录归入 `claude_gpt` 组，两组各自对齐官方 `reset_at`。
- 基础／边界：上线首周和重启后均按已有正费用与有效官方占用预估；页面刷新保留金额，新 reset 使窗口查询自然排除旧周期；AGY `gemini` 组缺失 `reset_at` 时回退 `rolling` 且不外推，`claude_gpt` 组仍正常按官方周期外推。
- 错误：刷新页面时执行 DELETE 清空统计；把 AGY `promptTokenCount` 直接作为 `input_tokens` 同时又记 `cache_read_tokens` 导致双计；给裸 `gpt-oss` 猜价按 `20b` 计算；或仅从 `diagnostics_store` 过滤 `entry_protocol='gemini'` 漏计 `/v1/messages` 入口。
- 正确：仅后台按保留时长裁剪历史记录；AGY 统一由 `AgyUsageRecorder` 扣除缓存 Token 幂等写入 `usage_records`，未知型号与裸 `gpt-oss` 计入 `unpriced_requests`，由 `UsageStore::agy_summaries` 跨双入口按模型组聚合。

### 6. Tests Required

- `refresh_keeps_records_and_each_reset_selects_its_own_cycle`：重复读取与重复 finalize、两个周期独立推进、请求边界和 Token／费用汇总。
- `weekly_tokens_keep_precision_above_i32_max`：SQLite 统计 5 小时 1,200,000,140 Token、7 天 2,400,000,280 Token，校验两个窗口的精确值。
- `committed_records_survive_independent_connection_and_reopening`：幂等迁移、独立连接可见、重启保留金额与总额预估。
- `unpriced_data_without_positive_cost_never_produces_total_estimate`：缺失／非法／到期 reset、零比例及无已知正费用。
- `partial_window_estimates_use_known_cost_like_sub2api`：重启及混合未定价／部分响应时，两个窗口仍按已有正费用预估。
- `store::usage_store::tests::{agy_summaries_keep_independent_model_group_windows_after_restart, agy_windows_prefer_bucket_ids_and_validate_legacy_group_observations}`：AGY 双模型组重启后独立窗口汇总、桶 ID 优先、旧组名观测校验与过期/缺失回退 `rolling`。
- `service::gemini::usage::tests::records_maxima_once_on_finish_and_preserves_partial_usage_on_drop`：AGY 跨帧最大值、缓存扣除防双计、`finish` 幂等与 `Drop` 保留 `partial=1`。
- `gateway_usage_records_real_responses_once_without_telemetry`：本地真实 HTTP 上游验证 JSON、分块 SSE、gzip、取消、首次探针与缓存命中、count_tokens 的调用／记录次数。
- `service::usage`／`service::usage_pricing::tests::{catalog_prices_supported_models_and_spelling_aliases, context_over_200k_uses_explicit_token_rates_per_service_tier, thinking_tiers_and_dates_only_inherit_catalogued_prices, gpt_oss_requires_an_explicit_model_size}`：多厂商目录与拼写别名、>200k 阶梯与 priority 档单价、思考档位/日期单次剥离、裸 `gpt-oss` 与未知模型返回 `None`。
- `deploy/flower2api/verify_agy_gemini.py --usage-ledger-only`：容器跨层验证 AGY `/v1beta/models/*` 与 `/v1/messages` 双入口写入 `usage_records`、`agy_group_request_usage` 分组聚合及缓存防双计。
- 管理 API／浏览器：字段与 TypeScript 契约一致，自动刷新独立切换周期、未知与待更新明确、手机无横向溢出、零自动 usage POST；通过 `cargo fmt --check`、`cargo test --locked`、`npm run build`。

