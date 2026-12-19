---
applies_to: [services/gateway/src/service/usage*.rs, services/gateway/src/service/gateway.rs]
triggers: [5h/7d用量控制线, Fable周用量fallback]
---

# 5h/7d 用量控制线与 Fable 周上限 Fallback

## Scenario: 每账号 5h/7d 用量控制线

### 1. Scope / Trigger

- 修改账号用量限制、消息选号、sticky、账号新建/编辑页或 bench 创建账号兼容性时适用。
- 控制线约束网关消息分配，依据最近观测的真实额度百分比；与本地请求费用统计、RPM、Fable 专属额度分别处理。

### 2. Signatures

- `Account.five_hour_usage_limit_percent: i32`、`seven_day_usage_limit_percent: i32`，serde 缺失默认 0；SQLite/PostgreSQL 对应列为 `NOT NULL DEFAULT 0` 整数。
- `POST /admin/accounts` 对 CC 可提交两个 JSON 整数字段（缺失默认 0），对 AGY 创建仍拒绝非零控制线；`PUT /admin/accounts/{id}` 对 CC 与 AGY 均放行两个控制线字段（0–100 整数，未提交保留既有值），对 AGY 仍拒绝 `auto_poll_usage` 等非 AGY 字段。
- `AccountSelectionContext.usage_limits_enabled: bool` 仅在网关精确 `/v1/messages` 路径为 true，`disabled()` 为 false；普通窗口控制不依赖请求模型名。
- `AccountService::update_account_usage_limits(&self, account: &Account) -> Result<(), AppError>` 校验后调用 `AccountStore::update_usage_limits`，只写两个控制线和 `updated_at`。
- `account_usage_limit_reached(account)` 对 CC 普通 `five_hour`、`seven_day` 窗口进行判断；`Account::agy_group_usage_limit_reached(&self, group: AgyQuotaGroup, now: DateTime<Utc>) -> bool` 对 AGY 按模型组（`Gemini` / `ClaudeGpt`）独立检查 5h/weekly 窗口。`select_account_with_selection_context` 与 `rank_agy_candidates` 在各自普通候选路径执行控制线过滤（仅 AGY 原工具回执续轮经 `select_agy_smart` 且 `receipt_account.is_some()` 时 `check_quota=false` 豁免以保持原生续轮归属；常规生成与 `select_agy_history_account` 独立历史续轮均执行控制线过滤）。

### 3. Contracts

- 两个控制线分别接受 0～100 的整数，0 关闭，1～100 为百分比；新账号、旧库升级及 bench 省略字段的创建请求均默认关闭，不新增全局设置或继承关系。
- 只有窗口用量为有限非负数字、`resets_at` 是未来 RFC3339 时间且 `utilization >= limit` 时命中；不使用调度评分的衰减百分比。未知、非法或过期窗口不据此拦截。
- OAuth 与 SetupToken 的普通窗口同样适用；不要照搬 Fable helper 的 OAuth-only 条件。
- sticky 达线时加入本轮排除并保留原绑定，只有替代账号实际承载后才重绑；无替代账号返回本地 `TooManyRequests`。普通候选先遵守 Token 范围和运行时排除，再过滤额度，最后执行既有 RPM/优先级/评分。
- 通用与 Fable 规则同时适用；混合达线不能回退到任何受限账号。普通账号阈值可以不同，错误信息不能把它们描述为同一全局阈值。
- 达线不改变 active/disabled 或写入 `rate_limit_reset_at`；窗口到期、调高或关闭上限后下次选号恢复，同时继续遵守其他窗口、Fable 与真实上游冷却。
- 判断点是选号读取到的账号快照；已分配、排队或执行中的请求不取消，不预扣/预测，不保证单次或并发请求严格不越线，不新增主动 usage 查询。
- count_tokens、管理接口、后台 poller/PrimePoller 和独立 CLI 不套用新控制线；不能宣称它限制全部账号用量来源。本地拦截保持原消息链路顺序。
- 服务创建、CLI 身份创建、更新均校验值域；动态更新必须在状态或配置写入前拒绝错误类型与越界值。同次提交 active/disabled 与控制线时仍须保存控制线，只写必要字段，不能把旧快照的凭据或状态整行回写。
- 账号表单所有初始化、新建、编辑、授权导入、保存入口必须同步；列表额度区显示已配置上限。控件为 0～100、步长 1，空值不能被转换成关闭限制的 0。
- bench 的现有创建载荷继续省略新字段，保留并发 4、RPM 50、session 池 4/owner_only 和 rewrite 等既有默认；后续关联、OAuth 刷新和进程指标导入不能清掉管理员设置的控制线。
- 双库 schema、幂等补列、INSERT/UPDATE bind 顺序、`ACCOUNT_COLS` 和 row mapping 必须同步；PostgreSQL JSONB 与时间列通过文本投影适配 SQLx Any，具体类型约束见 [Settings & Database](settings-database.md#account-字段同步)。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 账号 A 的 5h=80/7d=60，任一窗口恰好达线 | 跳过 A；可用替代账号仍按既有范围和评分选择 |
| 两个窗口分别为 79.9%/59.9% | 允许 A，不提前预留缓冲 |
| 0 / 100 控制线 | 0 不检查该窗口；100 在 99.9% 允许、100% 命中 |
| 已达线账号无可用替代 | 本地 429，保留原 sticky，不调用上游 |
| 窗口未知、无效或过期 | 不按该窗口拦截；其他有效窗口仍可拦截 |
| 创建/更新字段为负数或大于 100 | BadRequest，旧数据不变 |
| 字段为字符串、布尔、小数或 null | 创建反序列化拒绝，动态更新 BadRequest，不静默忽略 |
| 仅更新一个控制线或不提交两个字段 | 另一个值或两个既有值保留 |
| 状态快捷操作同时提交控制线 | 状态与控制线都生效，保留新凭据和其他策略 |
| 两次迁移或刷新凭据/指标 | 非零控制线保留 |
| AGY 某模型组达 5h/weekly 控制线（普通生成 vs 工具回执续轮） | 普通生成跳过该账号（全达线返回本地 429，不改 `status` / `rate_limit_reset_at`）；工具回执续轮豁免以维持原生续轮归属；另一未达线模型组仍可接单 |
| AGY `POST /admin/accounts` 非零控制线 / `PUT` 提交 `auto_poll_usage` | BadRequest 拒绝；`PUT` 仅放行 0–100 整数控制线 |

### 5. Scenarios and Examples

- 正常：A 的上限为 80/60，B 为 90/70；A 的 5h 观测为 85% 后不能继续承载消息，同样用量的 B 仍可使用。
- 基础/边界：bench 新建账号省略字段，两个值均为 0；管理员在 cc2api 编辑页设置 80/60，后续凭据同步不会恢复为 0。
- 错误：直接设置 `rate_limit_reset_at` 表示管理员控制线，或状态切换后把旧 Account 整行更新，会延迟配置恢复或覆盖新凭据。
- 正确：每次消息选号只读窗口与账号阈值；状态与控制线组合更新走独立控制线 SQL，保持其余字段和真实上游冷却。

### 6. Tests Required

- `tests/account_scheduler_test.rs::usage_limits_*`：两窗口/两类账号、临界值、独立阈值、Token 范围、sticky 保留与重绑、全部达线、关闭/调高/重置恢复、脏窗口、Fable 叠加和服务校验。
- `handler::router::tests::usage_limits_*`：bench 旧载荷默认、局部更新、错误类型/范围无部分写入、状态与控制线组合保存。
- `gateway::tests::usage_limits_gateway_filters_messages_and_preserves_count_tokens`：真实本地上游账号选择、达线无上游发送、count_tokens 兼容与调高热生效。
- `tests/account_store_timestamp_test.rs::usage_limits_*`：SQLite/PostgreSQL 旧库缺列升级、重复迁移、创建/更新/详情/分页/调度字段往返，以及凭据/指标/状态变化后独立控制线写入不覆盖其它字段。
- 管理页构建及真实输入保存/回显/0 关闭/非法输入不提交/新建重置；必需 `cargo fmt --check`、完整 `cargo test --locked`、`npm run build`。


## Scenario: Fable 周用量上限 fallback

### 1. Scope / Trigger

- Trigger：修改 `/v1/messages` 账号选择、sticky session、Fable 周用量识别、上游 429 分类、settings 热刷新或 Settings 页 Fable 控件时适用。
- 目标：当 OAuth 账号最近观测的 Fable 周用量达到管理员设置的全局上限时，不再向该账号分配新的 Fable 请求；低于上限的账号仍使用原 sticky、RPM 和综合评分，不做主动均衡。

### 2. Signatures

- Setting keys：`fable_sticky_quota_fallback_enabled=true`、`fable_weekly_usage_limit_percent=50`；百分比只允许 `1..=100` 的整数字符串。
- 默认常量：`DEFAULT_FABLE_STICKY_QUOTA_FALLBACK_ENABLED`、`DEFAULT_FABLE_WEEKLY_USAGE_LIMIT_PERCENT`。
- Gateway 热缓存：`reload_fable_sticky_quota_fallback_enabled()` 与 `reload_fable_weekly_usage_limit_percent()`；启动时必须各调用一次，管理端更新对应 setting 后必须 reload。
- 请求上下文：`AccountSelectionContext { fable_quota_fallback_enabled: bool, fable_weekly_usage_limit_percent: u32, request_model: Option<String> }`。
- 账号选择：`AccountService::select_account_with_selection_context(session_hash, exclude_ids, allowed_ids, context).await -> Result<SelectedAccount, AppError>`。
- 429 分类：`AccountService::handle_rate_limit_with_context(account, retry_after_secs, body, usage, context).await -> Result<RateLimitDecision, AppError>`。
- 账号可用性判断：`account_fable_weekly_usage_limit_reached(account, limit_percent) -> bool`。
- 新决策分支：`RateLimitDecision::RetryOtherAccount` 表示当前账号仅对本请求模型不可用，调用方可排除该账号后重试其他账号。

### 3. Contracts

- Gateway 只有在 `path == "/v1/messages"` 时才允许启用 Fable fallback；`count_tokens`、bootstrap、usage poller、PrimePoller 和其它入口必须保持 disabled 语义。
- Fable 模型按小写化后的 `claude-fable-5`、`claude-fable-5-1` 及各自的 `[...]` 后缀匹配。不要用包含匹配覆盖其他模型名。
- Fable 周用量达到上限必须同时满足：账号为 `AccountAuthType::Oauth`、`usage_data.seven_day_fable.utilization >= context.fable_weekly_usage_limit_percent`、`resets_at` 是未来 RFC3339 时间。不要复用普通 usage 的 `USAGE_HIT_THRESHOLD = 97.0`。
- `utilization` 缺失或不是数字、`resets_at` 缺失/非法/已过期时视为未达到上限，避免脏缓存误伤账号。
- SetupToken 即使缓存里有脏的 `seven_day_fable`，也必须保持旧 sticky 行为。
- sticky 账号达到上限时，只把该账号加入本轮 `runtime_exclude_ids`，并刷新原 sticky TTL；不要删除旧 sticky。只有替代账号真实承载请求后，才通过已有 `should_bind_session` / `bind_selected_session` 覆盖 sticky。
- 非 sticky Fable 请求应先过滤达到上限的账号；若所有允许候选都达到上限，返回包含配置百分比的 `AppError::TooManyRequests`，不要落到普通 `ServiceUnavailable("no available accounts")` 或回退到已达上限账号。
- 低于上限的候选继续使用现有 API Token allow/block、优先级、通用 7d/5h、并发和 RPM 逻辑；不得按 `seven_day_fable` 排序、加权或主动均衡。
- 请求开始前低于上限即可执行；单次请求使实际用量轻微越线是允许的，只有 usage 被动/主动写回后的后续请求才按新观测值过滤，不预测单次请求成本。
- sticky 账号 RPM 饱和不属于 Fable 周用量 fallback，仍走 `acquire_account_rpm` 的等待或本地 429，不能换号破坏 prompt cache。
- Fable OAuth 429 且开关启用时，先识别通用 `seven_day` / `five_hour` 窗口并写账号级冷却；若通用窗口未命中，则返回 `RateLimitDecision::RetryOtherAccount`，不要写账号全局 `rate_limit_reset_at`。
- Fable 429 如需返回 Fable reset 信息，必须使用同一请求上下文阈值；本地 usage 未达到上限时，Gateway 只能使用本次 429 的 `7d_oi` 响应头做被动采集和模型级换号，不得触发 usage API。
- 新增 `RateLimitDecision` 分支后，所有 `match RateLimitDecision` 的调用方必须显式处理 `RetryOtherAccount`，不能把它误当成 `Quarantined`。
- 新 setting 必须同步默认常量、SQLite/PostgreSQL 共用的缺失键插入、管理 API GET/PUT 校验、Gateway 启动加载/保存后热刷新和 Settings 数字控件；非法存量值在 service reload 时回退默认 `50`，热路径不得 panic。
- 设置为 `100` 可恢复此前明确 100% 才过滤的阈值语义；关闭 `fable_sticky_quota_fallback_enabled` 可完全停用本规则，且二者都应热生效。

### 4. Validation & Error Matrix

| 条件 | 期望行为 |
|------|----------|
| 开关开启、阈值 50，sticky OAuth usage 为 50% 且 reset 在未来 | 本轮排除 sticky 账号，尝试选择替代账号 |
| 开关开启、阈值 50，sticky OAuth usage 为 49% | 保持原 sticky 账号 |
| 开关关闭，同样的 sticky 账号 usage 为 100% | 保持原 sticky 账号 |
| Fable sticky 达到上限且没有替代账号 | 返回 `TooManyRequests`，旧 sticky 绑定保留 |
| 非 sticky 候选分别为 50% 和 49% | 过滤 50% 账号，49% 账号进入既有评分 |
| 所有允许候选都达到上限 | 返回包含阈值的 `TooManyRequests` |
| 阈值 100，usage 为 99% / 100% | 99% 允许，100% 过滤 |
| 非 Fable 模型请求 | 忽略 `seven_day_fable`，保持普通 sticky / 调度行为 |
| SetupToken 账号带 `seven_day_fable` 脏缓存 | 忽略该窗口，保持 sticky |
| Fable 窗口缺失、非法或 reset 已过期 | 视为未达到上限 |
| sticky 账号 RPM 饱和 | 不触发 Fable fallback，保持等待/本地 429 |
| Fable OAuth 429 命中 `seven_day` 或 `five_hour` | 写账号级冷却并返回 `Quarantined` |
| Fable OAuth 429 未命中通用窗口 | 返回 `RetryOtherAccount`，不写全局冷却 |
| setting 为 `0`、`101`、小数或文本 | 管理 API 返回 `BadRequest`，旧配置不变 |

### 5. Good/Base/Bad Cases

- Good：阈值为 50，用户会话 sticky 到账号 A，A 的 `seven_day_fable` 为 50% 且 3 天后 reset；同 token 允许 49% 的账号 B，Gateway 对本次请求选择 B，真实上游成功后把 session 绑定到 B。
- Good：A 的普通周限额 `seven_day` 也为 100%；Fable 429 必须隔离 A 到通用 reset 时间，而不是继续换号重试导致所有模型都反复撞墙。
- Base：没有 `request_model`、模型不是 Fable、开关关闭或 Fable 窗口无效时，`AccountSelectionContext::disabled()` / 窗口校验保持旧行为。
- Bad：继续把固定 `100` 写死在账号 helper 中，会让管理员保存的百分比只在 UI 显示而不影响调度。
- Bad：把通用 `USAGE_HIT_THRESHOLD = 97.0` 当成 Fable 上限，或根据预估消耗提前留缓冲，都会绕过管理员设置的明确控制线。
- Bad：发现 sticky Fable 达到上限后直接 `delete_session`，没有替代账号时用户后续非 Fable 请求也会丢失原 sticky。

### 6. Tests Required

- `tests/account_scheduler_test.rs` 覆盖：49% 保持 sticky、50% 选择替代账号、替代账号可重绑、无替代账号返回 429 且旧 sticky 保留、非 sticky 过滤、所有候选达到上限、开关关闭、阈值 100、非 Fable 和 SetupToken。
- `src/service/account.rs` 单测覆盖：配置阈值比较、未来/过期/缺失/非法窗口、SetupToken 忽略，以及 Fable OAuth 429 的 `RetryOtherAccount`、通用 `seven_day` / `five_hour` `Quarantined` 和 credit 行为。
- `src/store/db.rs` / `src/handler/router.rs` / `src/service/gateway.rs` 覆盖：默认 key 为 `50`、非法值拒绝、合法保存后热刷新、非法存量值 reload 回退默认。
- Settings 改动后必须运行 `services/gateway/web` 的 `npm run build`，确保数字控件、校验和 `SettingsMap` 可构建。
- 后端改动后至少运行 `cargo fmt --check`、`cargo test`；settings / handler / gateway 同时改动时再跑 `git diff --check`。
- 静态搜索确认普通 Gateway 请求没有新增 `refresh_usage` 调用，且未在账号评分中引入 `seven_day_fable`。

### 7. Wrong vs Correct

#### Wrong

```rust
if check_usage_window(&account.usage_data, "seven_day_fable", 100.0).is_some() {
    self.cache.delete_session(session_hash).await?;
    exclude_ids.push(account.id);
}
```

```rust
match rate_limit_decision {
    RateLimitDecision::Quarantined | RateLimitDecision::RetryOtherAccount => return last_resp,
    _ => {}
}
```

#### Correct

```rust
if context.is_fable_quota_fallback_active()
    && account_fable_weekly_usage_limit_reached(
        &account,
        context.fable_weekly_usage_limit_percent,
    )
{
    runtime_exclude_ids.push(account.id);
    let _ = self
        .cache
        .set_session_account_id(session_hash, account.id, STICKY_SESSION_TTL)
        .await;
}
```

```rust
match rate_limit_decision {
    RateLimitDecision::RetryOtherAccount => exclude_ids.push(account.id),
    RateLimitDecision::Quarantined => return last_resp,
    _ => {}
}
```

