---
applies_to: [services/gateway/src/store/account_store.rs, services/gateway/src/service/account.rs]
triggers: [减少子代理调用, PostgreSQL可空参数, 提交可见性, 官方套餐分级]
---

# 账号设置扩展、PostgreSQL 兼容与套餐分级

## Scenario: Claude 账号减少子代理调用

### 1. Scope / Trigger

- 适用于 Claude 账号的子代理提醒、配置回读和两种运行时的发送投影。

### 2. Signatures

- 账号创建、更新、列表及详情使用 claude_subagent_prompt，取值为 off、system 或 user_reminder。账号详情以 tui_subagent_prompt_available 报告当前 V2 绑定能力。
- SQLite 迁移 gateway.claude-subagent-prompt.24 和 PostgreSQL 初始化增加同名 TEXT 列，缺省为 off，并约束三种取值。
- V1 账号发送器用 subagent_prompt_protocol=1 声明能传递私有字段，发送 claude_subagent_prompt 对象，包含 position 和 text。V2 以 x-v3-tui-subagent-prompt 传递位置，经同账号事件源确认后返回同名准备回执。

### 3. Contracts

- 「配置 → 请求与模型」沿 AGY 的勾选框和位置下拉。启用默认选择「追加到用户提醒」，关闭写 off。普通资料更新和 V1/V2 切换保留同一个账号值。
- 主会话生成使用网关固定的英文提示。用户明确要求使用子代理时，提示要求照办。system 模式在 V1 最终系统段追加独立块，在 V2 复用 CLI 的系统提示词文件参数。user_reminder 模式把带标签的提示放在用户输入，工具结果原文与位置继续用于原回执匹配。
- V1 在组装完默认系统词、计费和缓存布局后投影，在原生发送前封口。V2 从新会话的输入计划读取位置，活动工具轮沿用原计划。用户提醒与客户端 system 的位置各自生效。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 更新值非法或非 Claude 账号提交该字段 | 管理接口返回 400 |
| 旧 V2 绑定缺少能力 | 保存选择并提示等待运行时就绪，旧运行时继续处理原请求 |
| V2 已确认能力，预留没有对应回执 | 在模型提交前拒绝本次预留 |
| 辅助请求或子代理请求 | 复用原请求处理 |

### 5. Scenarios and Examples

- 保存 {"claude_subagent_prompt":"user_reminder"} 后，支持该设置的主会话发送带新提醒的用户消息。保存 {"claude_subagent_prompt":"system"} 后，则投影到实际系统段。
- 管理端使用字符串枚举保存位置。布尔值 true 属于非法更新。重新勾选时使用 user_reminder。

### 6. Tests Required

- claude_subagent_prompt_is_an_independent_account_setting 核对创建、更新、非法值拒绝和详情列表读回。claude_subagent_prompt_migration_preserves_saved_placement 核对迁移前账号的默认值和重跑后的保存值。
- 原生回环按系统段与用户消息的实收位置核对一次追加和报文封口。V2 的 ColdHistory 测试核对提示词参数、原提醒顺序与公开工具回执摘要。

`gateway.agy-auto-compact.25` 登记 `accounts.agy_auto_compact_override TEXT NOT NULL DEFAULT ''`（空串表示沿用 AGY 原厂阈值）；`gateway.agy-auto-compact-default.31` 一次性将存量留空 AGY 账号升级为默认 `100%`（SQLite 事务内 `NOT EXISTS` 并发防重、PostgreSQL 台账幂等标记），重跑保留显式清空与自定义阈值；只经 AGY 账号更新的 `update_options` 写入，凭据刷新和普通资料编辑不覆盖。取值规则、私有信封与换进程合同见 [AGY 账号自动压缩阈值](service-agy-messages-and-websearch.md#scenario-agy-账号自动压缩阈值)。

`gateway.agy-subagent-prompt.26` 为 SQLite 账号表登记 `agy_subagent_prompt`，PostgreSQL 启动时幂等补列。列类型为 `TEXT NOT NULL DEFAULT 'off'`，`CHECK` 约束 `off`、`system`、`user_reminder`。旧账号默认关闭。管理 API 仅对 `antigravity` 账号公开并允许设置该字段。局部更新各自保存子代理提示、进度提示和客户端系统词动作。SQLite 与 PostgreSQL 迁移测试覆盖旧账号默认值、非法值约束和重跑后读回。

## Scenario: PostgreSQL 账号可空参数的类型缓存

### 1. Scope / Trigger

- 修改 SQLx Any 0.7.4 下账号创建、全量更新及停用的可空绑定时适用。Any 将无类型 NULL 编码为 i32，PostgreSQL 预编译缓存以 SQL 文本为键。

### 2. Signatures

- `AccountStore::ts(n:u32) -> String`：PostgreSQL 使用 `$n::TEXT::TIMESTAMPTZ`，SQLite 保持原占位符。
- `nullable_query(query:String,present:&[bool]) -> String`；`account_query(query:String,account:&Account) -> String`，均为 store 私有辅助。

### 3. Contracts

- PostgreSQL 的账号创建/全量更新按 expires_at、oauth_refreshed_at、account_uuid、organization_uuid、subscription_type、rate_limit_tier 六项 Option 的存在状态追加固定布尔注释 `/* any-null:bits */`，同一 SQL 缓存项保持相同参数类型。停用按 rate_limit_reset_at 的存在状态分组。
- 值继续参数绑定，NULL 与合法空字符串保持不同语义；缓存键只含固定布尔位。SQLite SQL 保持原样，不能为消除类型错误改写业务值。
- 只加时间 cast 解决初次 NULL 转换仍不足以保证缓存中的 NULL/文本交替；实际 PostgreSQL 单连接验证是该合同验收依据。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 首次 NULL、实际值、再清空 | 各自绑定类型稳定，按值保存或清空 |
| 合法 Some(空字符串) | 保留空字符串，与 NULL 区分 |
| SQLite 同一更新序列 | 既有 SQL/时间/提交可见性保持 |

### 5. Scenarios and Examples

- 正常：单连接创建 NULL 时间账号，随后更新实际时间并清空，重复操作均成功；后端字段及另一个账号独立保持。
- 边界：四个可空文本字段交替 NULL/实际文本，真实空字符串仍保存为空字符串。
- 错误用法：仅添加 `::TEXT::TIMESTAMPTZ`，或用空字符串哨兵吞掉合法空字符串。正确处理：原始绑定值保持，按有限存在状态区分 PostgreSQL 缓存项。

### 6. Tests Required

- `postgres_native_backend_migration_create_update_and_rollback`：独立 PostgreSQL、max_connections=1，覆盖历史升级、创建/全量/局部更新、六项 NULL 交替、空字符串、停用 reset 时间及按账号回退。
- `account_store_timestamp_test` 和 store 单元：SQLite 原时间、配置与字段默认保持；PG 用例显式启用并绑定本地合成测试库。

## Scenario: 创建账号的提交可见性

### 1. Scope / Trigger

- 修改账号创建、SQLite 连接模式或首次同步后的凭据解析时适用。创建成功必须表示其它连接已可读取，不能依赖下一次创建或同池查询才完成提交。

### 2. Signatures

```rust
pub async fn create(&self, a: &mut Account) -> Result<(), AppError>
```

- `INSERT INTO accounts (...) VALUES (...) RETURNING id, created_at, updated_at`，同时支持 SQLite／PostgreSQL。

### 3. Contracts

- `AccountStore::create` 通过 `fetch_all` 完整消费单行 RETURNING 及执行结束，再回填账号 ID 和时间并返回成功；空结果保持 NotFound 错误。不能使用只取首行的 `fetch_one` 提前确认写入。
- SQLite WAL 的独立读连接不等待未完成的写语句；只通过原连接重读会掩盖提交可见性缺陷。不得用固定延时或重试 404 替代写入完成保证。
- 创建返回后，正式同步流程可立即调用凭据解析并切换绑定；SQL、字段、重复邮箱处理及 schema 保持既有契约。

### 4. Validation & Error Matrix

| 条件 | 结果 |
|---|---|
| 创建成功 | 独立连接立即读到返回 ID，后续凭据解析正常 |
| 重复邮箱或 SQL 执行失败 | 返回错误，不报告新账号创建成功 |
| RETURNING 无记录 | NotFound，不回填伪造 ID |

### 5. Scenarios and Examples

- 正常：首次同步创建账号后，紧接的凭据解析读取同一账号，无需用户再次点击同步。
- 基础：SQLite WAL 下用另一个连接池读取刚创建 ID，计数为 1；时间与 OAuth 字段继续通过现有回归。
- 错误用法：`fetch_one` 取得 ID 后立即返回 201，独立连接尚读不到记录。正确处理：完整消费执行结果，并用独立连接证明提交已完成。

### 6. Tests Required

- `test_create_is_committed_before_independent_read`：使用生产 `init_db` 的 WAL 模式、独立 reader 连接池；创建返回后立即按 ID 查询，必须为 1。不得改成同池读取或添加等待。
- `account_store_timestamp_test`：原时间／空值／OAuth／策略字段回归保持；v3 联合堆栈通过正式同步 API 创建后立即解析凭据并绑定。

## Scenario: 官方套餐分级与 Ultra 展示

### 1. Scope / Trigger

- 修改套餐存储、管理接口、GrowthBook、bench profile 同步或账号页面时适用。

### 2. Signatures

- `accounts.rate_limit_tier TEXT NULL`；Account、DeviceProfile 与管理创建/更新 DTO 同步。
- `PUT /admin/accounts/{id}` 可局部提交 `subscription_type/rate_limit_tier`。
- `POST /admin/accounts/{id}/oauth-credentials/import` 可选同名字段，来自 CLI `claudeAiOauth.subscriptionType/rateLimitTier`。

### 3. Contracts

- 原始套餐与真实分级分别保存；显式 ultra 或 max + 真实 `default_claude_max_20x` 显示 Ultra；Max 5x、无分级 max 仍显示 Max。不可把协议兼容回退当作展示事实。
- 协议优先真实分级；旧 max/pro 等回退保持兼容，ultra 无真实分级时省略 rateLimitTier，不拼造 `default_claude_ultra`。
- 字段长度最多 256 字节，拒绝控制字符，修剪首尾空白。管理更新缺字段保持、null/空文本清除；类型改变且未提交分级时清除旧分级。
- 只更新套餐的载荷使用 OAuth 刷新锁与局部 SQL，不回写 AT/RT。SQLx Any 空参数须显式 `CAST(... AS TEXT)`，避免 PostgreSQL 将空字符串解析成整数。
- 重授权元数据与凭据同事务；新字段未提供时序列化省略且追加于旧 DTO 字段之后，旧幂等摘要保持。实际提供则参与摘要；相同操作不同元数据拒绝。
- bench 创建、已有身份同步和重授权仅传官方实际提供的元数据，不覆盖并发/RPM/控制线。
- 5h 显式 null 显示“当前未返回5小时窗口”；缺失/异常显示未知；真实窗口继续展示。套餐名称和 null 不代表无限制，不绕过 7d/Fable/429。

### 4. Validation & Error Matrix

| 输入或状态 | 结果 |
| --- | --- |
| 旧库/旧创建缺真实分级 | NULL，不批量猜测 |
| 非文本、超过 256 字节或控制字符 | 400；状态快捷操作前拒绝 |
| 同步期间凭据已轮换 | 保留最新 AT/RT，仅修改套餐列 |
| 重授权重复提交/修改同操作分级 | 返回当前快照/冲突拒绝 |

### 5. Scenarios and Examples

- 正常：`max/default_claude_max_20x` 原样保存，页面显示 Ultra。
- 边界：原始 `max` 缺真实分级只显示 Max；原始 `ultra` 缺分级不发送虚构协议字段。
- 错误：读取旧 Account 后整行覆盖凭据来同步套餐。正确：只提交套餐字段，使用局部 SQL 与刷新锁。

### 6. Tests Required

- `account_store_timestamp_test`：双库旧列升级、重复迁移、读写、局部更新保留轮换凭据及类型改变清分级；PostgreSQL 使用独立临时测试库。
- router/service/identity：创建与局部更新、先校验后写状态、旧导入序列化、幂等冲突和真实分级/Ultra 未知协议值。
- Python `test_main/test_login_reauth`：真实 profile 创建、已有同步和重新授权载荷。
- `apps/web/tests/subscription.test.mjs`：套餐与 5h 语义矩阵；`node --experimental-strip-types --test tests/subscription.test.mjs`，并运行前端 build。

