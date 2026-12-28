---
applies_to: [services/gateway/src/service/v3_scheduling.rs, services/gateway/src/service/account.rs]
triggers: [v3调度测试, CLI本地身份导入, 配置热更新]
---

# v3 调度校验、CLI 身份导入与普通配置热更新

## Scenario: v3 API 稳定会话、智能准入与平滑发送（校验与测试）

> 核心契约见 [service-v3-scheduling.md](./service-v3-scheduling.md#scenario-v3-api-稳定会话智能准入与平滑发送)。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 有效老绑定但并发繁忙／队满／等待到期 | 原账号等待或本地 429，保留绑定，`Retry-After: 1` |
| 新会话没有有界容量 | 本地 429，不提前绑定或消费发送名额 |
| 同 key 并发认领不同账号 | CAS 唯一赢家，失败事务预算回滚 |
| 反重力首次绑定竞争／原绑定暂停接单 | 冲突候选释放资源并在同截止内重选／返回 503 并保留绑定；取消等待者不占用发送许可 |
| 反重力目标模型组耗尽或达 5h/weekly 用量上限 | 普通生成跳过该账号（全不可用返回本地 429）；工具回执续轮豁免；另一未受限模型组不受影响 |
| 反重力到期或 429 `RESOURCE_EXHAUSTED` 触发后台刷新 | 全局并发 ≤ 2、同账号去重并守冷却（300s/180s）；满载不写入冷却；停用/非 ready/更新阻塞或已刷新时跳过容器拉起 |
| 写锁／环境同批就绪／分钟切换／重启 | 不积攒许可；持久与单调时钟共同控制提交间隔 |
| 等待中调整 RPM | 当前值参与下一裁决，唤醒等待但不重置期限 |
| 调度状态不可读写／数值非法 | 固定 503，停止新增提交，不泄露底层错误 |
| 本地 mock／缓存命中或提交前取消 | 不造实际提交事件／attempt，不污染上游健康 |
| HTTP 200 内 SSE 错误 | 原字节透传，现有完整终态进入失败反馈 |
| 只有头部／心跳、无有效输出或仅有其它分组样本 | 首输出保持未知，延迟分沿用 1.0 基线；不得伪造首输出样本 |
| 普通旧窗口已到期／没有有效观测／零用量且 reset 为 null | `reset_pending`／`unknown`／`observed`；零用量剩余额度为 1 |
| 即时容量／全部需等待／无同组耗时 | 基础分／等待排序分／压力回退并标记时长未知 |
| 到期或缺失重置时间／历史旧模式 | 重置奖励 0／统一智能评分，废弃设置隐藏 |
| 管理未认证／参数越界 | 401／400，读取不改变绑定或发送状态 |
| 页面隐藏／关闭、读取失败、会话骤减 | 停止刷新／保留陈旧快照／有界回读第一页 |

### 5. Scenarios and Examples

- 正常：A 已绑定且繁忙、B 空闲时，老会话留 A，新会话可进 B；50 RPM 的发送间隔至少 1200ms。
- 基础：无显式 SID 且无有效首轮输入时按无绑定请求准入；网关重启恢复有效绑定与许可时间，时间轴从新进程采集起点开始。
- 正常：同一 Token 的两个 API 请求保留相同模型、工具、系统指令和首轮用户内容，第二次追加历史并切换流式，仍查到同一绑定。单轮客户端可用 `X-Session-Id: chat-42` 关联后续不同输入。直接以全文或 UA 派生会使追加历史或更换客户端时的关联丢失，应使用冻结的入站会话键。
- 正常：同等条件下 1 小时后重置的窗口获得高于 3 小时窗口的偏好；等待模式中，较快账号即使排队单位更多，也可因较短的成功总耗时估计获选。错误用法是用首输出替代并发槽释放耗时；正确处理是分别保存成功总耗时与首输出。
- 边界：旧 5h 到期且 7d 已用 4% 时，状态为 `reset_pending`，额度分沿用有效 7d 的 0.96。刷新取得 5h 零用量且无 reset 后，状态为 `observed`，额度分仍为 0.96；错误做法是把明确零用量也当未知，正确处理是接受该官方观测。
- 边界：头部 100ms、首个有效思考 3000ms 时，调度使用 3000ms；错误做法是沿用 `ttft_ms=100`，正确处理是读取成功终态的 `first_output_ms` 并写入请求冻结分组。
- 边界：同优先级、容量和额度相同的冷启动账号与成功首输出 1 秒的账号均可进入近优轮换。错误做法是为未知健康预置 50% 失败率；正确处理是从零失败率开始，用真实反馈更新。
- 错误用法：在数据库等待前采样时间、用选号快照 RPM，或取得许可后立即丢弃再准备提交，会在写锁释放／限额调整时误放行。正确处理：生产调用 `claim_current`，并将许可持有到提交边界：

```rust
let permit = request.admit(account).await?;
// 此处只做已准备请求的轻量提交收口，不再等待环境或解析大正文。
permit.submitted();
transport.submit(prepared, body, ttfb_timeout).await
```

- 错误用法：把同会话的两个请求算成两个会话、把池槽位当官方会话，或在绑定减少后只更新 total 而保留越界页码。正确处理：按 key 去重、阶段单独计数，页面越界回读第一页。
- 正常（反重力双模型组）：账号 A 的 `Gemini` 余量 80% / `Claude/GPT` 余量 20%，账号 B 相反；同时来到的 `gemini-*` 与 `claude-*` 请求分别选到 A 与 B，且均经 `SchedulingRequest::admit()` 按各自 RPM 平滑提交。
- 错误用法（反重力）：继续将反重力屏蔽在额度/重置权重之外、用 `auto_poll_usage` 定时拉起临时容器、在拿到全局并发信号量前写入刷新冷却，或让反重力重试绕过 `admit()`。正确处理：按 `AgyQuotaGroup` 共享 `V3Scheduler` 权重与 FIFO 准入，仅通过带并发上限（2）和后置冷却的 `AgyQuotaRefreshCoordinator` 响应 `ResetExpired` 与 429 `RESOURCE_EXHAUSTED`。

### 6. Tests Required

- `unknown_feedback_baseline_allows_near_best_rotation`、`health_feedback_starts_from_healthy_baseline_and_decays`：未知健康／延迟为 1.0、额度为 0.5；实际近优轮换、首次成功／失败／容量拒绝、十五分钟半衰期及成功恢复。分组隔离与 SSE 错误反馈回归沿用满分未知基线。
- `v3_scheduling::tests::{antigravity_priority_and_neutral_summary_ignore_cc_windows, antigravity_group_quota_and_reset_change_selection_independently}`：反重力中性摘要忽略 CC 窗口、同组额度与重置权重独立影响双模型组选号。
- `agy_account::quota_refresh_tests::refresh_deduplicates_and_limits_concurrency_and_retries`、`account::tests::{agy_background_quota_refresh_rechecks_account_guards, agy_fifo_does_not_admit_conflicts_or_cancelled_waiters}`、`usage_poller::tests`（`PollMode::ConfiguredAccounts` 排除 AGY）与 `router::tests::agy_account_views_report_live_capacity`：并发上限 2、去重、300s/180s 冷却、满载不留冷却、后台守卫复核、FIFO 冲突/取消不放行、AGY 控制线 PUT 校验与列表/详情/`/scheduling` 双组摘要。
- `deploy/flower2api/verify_agy_gemini.py --scheduling-only`：容器跨层验证反重力双模型组选号、FIFO 平滑提交、真实 `bound_sessions`/`next_send_at_ms` 与控制线拦截。
- `tests/v3_scheduling_test.rs`：SQLite／隔离 PG 共用 CAS、回滚、完整 UTC 毫秒、续租、清理、账号删除及跨分钟／重启合同；不得只用小于 i32 上限的模拟时间证明持久精度。
- `service::request_session` 和 `v3_messages_routes_and_records_derived_sessions` 覆盖首轮内容稳定性、非法头、Token／平台隔离、显式旧绑定及双账号优先级变化。`verify_agy_gemini.py::verify_session_affinity` 以真实 HTTP 验证两次首轮先选不同账号、实际提交同账号，以及暂停和过期后的行为。
- `sqlite_write_lock_and_held_permit_cannot_bank_send_time`：写锁延迟后才采样；持有许可时后续不抢跑，提交后仍符合间隔。
- `waiting_requests_reload_current_rpm_without_resetting_deadline` 及 PG `current_rpm_contract`：300→60、1→300，旧快照不能绕过新 RPM，唤醒及时，期限不变。
- `capacity_reason_matches_pending_work_and_wait_budget`：无容量时非 ready，前方请求和超期各有原因；原有绑定、Token 隔离、近优轮转、取消、状态故障与只读查询回归保持。
- Gateway 的 `v3_real_http_disconnect_releases_waiting_request`／`v3_real_http_stream_disconnect_releases_execution`、`v3_pacing_timeout_preserves_binding_and_has_no_attempt`、`v3_sse_error_feedback_uses_existing_body_observation`；真实本地 HTTP 验证资源与原始字节。
- `first_output_*` 覆盖有效内容／空白、完整 JSON、先头部后内容、旧诊断、成功 EWMA、失败和取消不更新、跨模型／思考／stream 隔离、实际选号和 64 组上限；`long_initial_blank_lines_preserve_usage_across_codings_and_chunks` 同时断言全部受支持编码与分块的首输出。
- `quota_observation_distinguishes_reset_unknown_and_zero_usage`／`refreshed_quota_changes_actual_selection`：覆盖到期、未知、非法值、零用量无 reset、多窗口约束与刷新后的实际选号；前端以合成接口验证两种状态文案及旧响应兼容。
- `scheduling_preferences_*`：新权重校验、有效窗口奖励、等待实际选号与即时优先、失败样本排除、历史默认补齐与旧键退役、原子热更新；`scheduling_group_lookup_benchmark` 显式执行 1／8／32／64 组与 1／10／100 候选微基准，观测环境单独记录。
- `deploy/flower2api/verify_scheduling_preferences.py`：真实构建与合成 API 验证字符串保存／撤销、精度错误定位、失败草稿、旧评分移除、估算／回退、旧响应和 1440／390px。
- `cold_environment_ready_cohort_still_submits_smoothly` 保留正式归属校验，以本地 sender 验证同批就绪后的真实提交间隔与压缩字节。
- 管理路由覆盖鉴权、有界分页、读取不续租、设置合并校验与热刷新；前端构建之外验证单会话多请求、原因文案、三页缩为一页／归零、失败陈旧和隐藏／关闭暂停。完整 Rust 回归通过；本地合成数据不得描述为真实账号或生产验收。


## Scenario: v3 CLI 本地身份来源导入

### 1. Scope / Trigger

- 修改 `POST /admin/accounts` 的 `cli_identity`、来源白名单或首次 CLI 账号同步时适用。固定 HOME 读取及两端同步见 [v3 身份契约](../../orchestrator/backend/v3-identity-and-actions.md#scenario-v3-原生-tls-账号身份与同步)。

### 2. Signatures

```text
CliIdentityImport {device_id, environment_id, source, canonical_env, canonical_prompt}
CliIdentityImport::has_confirmed_source() -> bool
AccountService::create_cli_account(&mut Account) -> Result<(), AppError>
```

### 3. Contracts

- 仅在既有管理 Bearer 与有效 `x-v3-service-token` 校验后导入；普通管理密码不能代替内部服务证明。
- 原 `cli:/v1/messages:metadata.user_id.device_id` 来源继续支持。`cli:2.1.293:config.userID` 与 `cli:2.1.354:config.userID` 仅分别接受 `canonical_env.version` / `version_base` 同为 `2.1.293` 或 `2.1.354` 的精确匹配，依据已验证官方 CLI 映射，不开放任意版本或配置字段。
- 服务层继续校验设备 ID、Linux 运行环境和 prompt 环境并直接保存已确认身份，不随机生成替代设备；已有账号通过绑定流程检查，不能借首次导入覆盖旧设备。

### 4. Validation & Error Matrix

| 条件 | 结果 |
|---|---|
| 合法内部证明、环境与已验证来源 | 按原设备创建账号 |
| 缺内部证明／未知 source／配置来源版本不匹配 | 401，不创建账号 |
| 设备或运行环境不完整 | 400，不创建账号 |

### 5. Scenarios and Examples

- 正常：bench 读取 2.1.293 / 2.1.354 固定 HOME 的有效 userID，并以准确来源创建账号；保持同一设备。
- 基础：旧正式请求观察仍走原来源，未验证版本不得假称已验证本地映射。
- 错误用法：只放开 source 字符串而不绑定版本。正确处理：白名单来源与 version / version_base 同时匹配，并保留内部鉴权及服务层校验。

### 6. Tests Required

- `cli_identity_sources_require_verified_version`：精确版本通过，版本／version_base 不匹配、未来版本和 machineID 来源拒绝；旧观察兼容。
- `cli_identity_import_requires_internal_service_proof`：只有管理 Bearer 的 HTTP 请求返回 401。
- v3 隔离同步／重授权堆栈：正式同步请求创建后核对实际 SQLite 的 device_id 与持久 userID 相等，再验证重授权凭据和原账号保持；不访问真实 OAuth／模型。


## Scenario: 运行中账号普通配置热更新

### 1. Scope / Trigger

- 修改账号表单、`PUT /admin/accounts/:id`、普通配置 SQL 或队列缩扩容时适用。

### 2. Signatures

- `accountUpdateDelta(current: Record<string, unknown>, baseline: Record<string, unknown>): Record<string, unknown>`：相对打开编辑弹窗时的标量快照生成更新。
- `AccountService::update_account_options(&self, account: &Account, fields: &[&str]) -> Result<(), AppError>`（异步）。
- `AccountStore::update_options(&self, account: &Account, fields: &[&str]) -> Result<(), AppError>`（异步）。

### 3. Contracts

- 普通配置允许在 API／CLI 活动时更新：name、subscription_type、rate_limit_tier、concurrency、priority、rpm_limit、auto_poll_usage、allow_fast_mode、上游池 enabled/size/ttl/refresh_policy 与 5h/7d 控制线。SQL 只写提交白名单列和 updated_at，不能回写快照里的凭据、状态、身份、用量或进程指标。
- 前端只发送实际变化；空凭据表示不改，可空身份／套餐字段以 null 清除，expires_at 比较数值等价，明确清空以 null 提交。认证、代理、凭据、邮箱／账号／组织身份、有效期和状态修改继续走维护门禁；不能因为普通配置可热更新而放开环境维护。
- 管理更新 concurrency/priority 为正 i32 整数，rpm_limit 为非负 i32，0 不限；错类型／越界 400 且不部分保存。套餐改变且未提交真实 tier 时清旧 tier，不推断商业分级。
- 配置成功写库与队列调整共用队列写锁；原地调整并发，旧 Account 快照与目标不一致时只按持久当前值调整，读失败保留当前容量。缩容不取消已有流；先扣空闲单位，余下差额在许可归还前销毁，防止已排队请求先于后台回收抢跑。门禁等待时取消／超时也归还同一容量许可；再次扩容按最新目标，不遗留槽位吞噬任务。
- RPM 保存通知发送等待者重新读取当前限额；准入期限不重置，优先级影响后续新会话。套餐可空字段固定绑定文本并用 NULLIF 表达清除，避免 SQLx Any 的 NULL/文本在 PostgreSQL 预编译缓存中改变参数类型。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 活动 API／CLI，只改 RPM／并发／优先级 | 200，流与租约保持 |
| 真正修改代理／凭据且运行繁忙 | 保留维护拒绝，不中断现有活动 |
| 旧快照保存普通配置、期间 OAuth／状态已变化 | 只写提交列，保留新凭据与当前状态 |
| 两个普通请求运行，并发从 2 降至 1，旧等待者已排队 | 第一条结束不放新请求，第二条结束才可进入 |
| 数值非整数、负 RPM、非正并发／优先级或超 i32 | 400，原配置保持 |
| 套餐文本／清除反复切换 | SQLite／PG 同一连接正常保存，不出现缓存参数类型错误 |

### 5. Scenarios and Examples

- 正常：只改 RPM 40→20，表单发送 `{"rpm_limit":20}`，不附带未改的 auth_type／proxy_url。
- 边界：并发缩容期间已有请求自然结束；旧请求仍带旧 concurrency 时不能恢复旧上限。
- 错误做法：移除维护锁后整行 UPDATE，旧 RT 可能覆盖新 RT。正确处理：普通配置按白名单提交列更新，身份变更继续维护保护。

### 6. Tests Required

- `account_options_hot_update_preserves_active_api_cli_and_credentials`：活动 API 和共享 CLI 下保存成功、缩容目标生效、旧快照不回退、代理／凭据仍拒绝、状态与令牌保持、非法数值不写入。
- `account_queue_hot_shrink_*`：缩容前已排队请求不能抢跑、再次扩容无残留、门禁等待取消也正确归还；原加权 FIFO 与活动计数回归保持。
- `account_store_timestamp_test` 的 SQLite／独立 PostgreSQL 共享合同：选列保存保留并行状态、凭据和指标，未知字段整次拒绝，可空套餐文本／清除反复切换。
- `node --experimental-strip-types --test web/tests/accountUpdate.test.mjs` 验证增量载荷、凭据空值和清除；前端 build 与完整 Rust 回归通过。

