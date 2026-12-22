# cc2api Settings & Database

扩展场景子规范：
- 缓存设置、TTL、旧生成器退役、空闲回收与工具过滤：[settings-cache-and-retirement.md](./settings-cache-and-retirement.md)
- 账号子代理开关、PG 可空参数、提交可见性与套餐分级：[settings-accounts-and-pg.md](./settings-accounts-and-pg.md)
- 网关请求窗口费用：[settings-window-cost.md](./settings-window-cost.md)
- 请求级诊断与发送尝试关联：[settings-request-diagnostics.md](./settings-request-diagnostics.md) · 校验与 V2 协议头：[settings-request-diagnostics-tests.md](./settings-request-diagnostics-tests.md)
- Messages 响应有界事件观察：[settings-response-events.md](./settings-response-events.md)
- CC 组装后私有采集与 V2 入口/最终写出：[settings-cc-capture-and-v2-headers.md](./settings-cc-capture-and-v2-headers.md)
- AGY 多平台请求记录与受控阶段采集：[settings-agy-records-capture.md](./settings-agy-records-capture.md)

## 数据库栈

`cc2api` 同时支持 SQLite 和 PostgreSQL：

- 初始化入口：`src/store/db.rs::init_db`
- schema/migration 入口：`src/store/db.rs::migrate` 保留导出，SQLite 委托 `database_migrations`；纯定义为 `src/store/database_schema.rs`。
- 运行时连接：`sqlx::AnyPool`

所有 SQL 变更都必须考虑 SQLite 与 PostgreSQL 两套 schema。不要只改其中一套。

## 迁移规则

- SQLite 原初始化冻结为 `gateway.baseline.1`，由 `database_migrations` 与固定登记核验后执行。已登记库仍检查最低实际结构。新增版本同时实现执行分支并完成新旧程序兼容验收；已登记摘要保持。PostgreSQL 继续原迁移语义。基线中的历史 ADD COLUMN 幂等容忍保持，登记成功前核验实际完成结构。
- settings 默认值通过 `settings` 表插入 key/value；新增 setting 必须有默认值、老值迁移策略和非法值兜底。
- 已冻结基线之后的智能调度设置由启动阶段 `SettingsStore::ensure_scheduling_defaults()` 在现有表中事务补齐；使用 `ON CONFLICT DO NOTHING` 保留显式新权重，并清理统一废弃键集合。该兼容补齐不改冻结迁移摘要；真实结构变更继续走登记迁移。
- `claude_code_profile_selection_mode` 缺失时幂等插入 `client_version`，SQLite 使用 `INSERT OR IGNORE`、PostgreSQL 使用 `ON CONFLICT (key) DO NOTHING`；不得覆盖显式模式值。仅补齐选择模式不批量修改账号 env。
- 版本画像相关迁移必须更新已有账号的 `canonical_env.version/version_base/build_time/node_version`，不能只改新账号默认值。
- 多个 setting 共同表达一个默认画像时，旧默认组合必须成对迁移。293 升级只在 `claude_code_profile_selection_mode=client_version` 且 profile/允许范围精确匹配 `PREVIOUS_DEFAULT_CLAUDE_CODE_PROFILE_SETTINGS` 中旧出厂组合时升级为默认 293 与 `2.1.89-2.1.293`；账号模式即使使用旧出厂 260/280 组合也保留，管理员自定义任一值同样保留。
- `upgrade_default_profile_setting` 在同一事务内迁移组合配置并按最终存储画像同步账号四项软件字段，SQLite 使用 `json_set`、PostgreSQL 使用 `jsonb_set`；保持幂等，保留设备身份、凭据、容量和未知环境字段。不得新增针对 260 的强制升级。
- 迁移不得改写禁止版本和其它 UA；出厂禁止列表仍为空。「仅允许 280、293」是管理员明确保存的设置页预设，不是启动时自动覆盖的安全策略。
- 删除或废弃 setting key 时，加入 `OBSOLETE_SETTINGS_KEYS`，并确认 UI 不再提交旧 key。

SQLite 固定维护入口为 `claude-code-gateway database-migrations plan|apply|verify --operation-id <UUID> --target-version <N>`。迁移台账、签名证据、两库恢复及错误合同统一见[平台自动迁移规范](../../platform/deploy/update-database-migrations.md#scenario-自动数据库迁移与原操作恢复)。

## Scenario: Gateway SQLite 连接路径与外键

### 1. Scope / Trigger

适用于 Gateway 数据库连接池初始化和依赖 SQLite 级联删除的存储入口。

### 2. Signatures

- `init_db(driver: &str, dsn: &str) -> Result<AnyPool, sqlx::Error>` 为 async。Gateway 启动和 SQLite 离线迁移共用 `sqlite_connection_options` 解析 `DATABASE_DSN`。启动与 apply 共用 `connect_sqlite`。

### 3. Contracts

- SQLite 分支在每条物理连接建好后、交给业务前执行 `PRAGMA foreign_keys=ON`，覆盖首次、扩容和替换连接。已有库和新建库共用回调。
- `DATABASE_DSN` 接受裸文件路径和 SQLx SQLite URI。启动与 apply 的默认模式为 `rwc`，显式模式由 URI 提供。创建父目录以 SQLx 解码后的 SQLite 文件路径为准。
- 离线 plan 和 verify 强制 `mode=ro`。离线维护在打开连接前检查解析出的文件路径并拒绝符号链接。
- WAL 按 SQLite 文件设置。PostgreSQL 走原 DSN 连接路径。

### 4. Validation & Error Matrix

- SQLite 建连及回调成功时交付连接。回调执行失败按 SQLx 建连错误处理，出错连接不交给业务。
- 删除账号或代理时，凭据操作、调度绑定及代理同步记录按外键清理。SQLite 迁移 `gateway.usage-history.12` 和 PostgreSQL 启动迁移解除 `usage_records.account_id` 的账号外键。历史明细按原账号 ID 保留，继续使用八天的时间窗口。
- 无效 SQLite DSN 返回配置或建连错误。离线只读查询遇目标文件缺失即失败。指向符号链接的离线请求返回「数据库维护路径无效」。

### 5. Scenarios and Examples

- 多条连接在并发删除时各自执行外键约束。被替换连接的后继连接也执行约束。例如删除账号后，用原账号 ID 汇总窗口内的请求、Token 和费用，结果与删除前一致。
- 在池上执行一次外键 PRAGMA 只处理该次查询借到的连接。连接级设置放在 `after_connect`。
- `sqlite:/data/nested%20name/gateway.sqlite` 以 `/data/nested name` 为父目录。用原始 URI 建目录会在当前工作目录留下字面量路径。

### 6. Tests Required

- `sqlite_pool_enforces_foreign_keys_during_concurrent_deletes` 检查池中每条连接及替换连接的外键状态，在真实迁移后的库中并发删除账号与代理。断言相应凭据与调度子行清空，两个账号的历史用量均保留。
- `deleted_account_retains_pre_upgrade_usage` 从第 11 版写入已计价明细，升级后重复删除和迁移，核对 5 小时及 7 天统计仍是同一条记录、26 Token 和 1.25 美元。
- `sqlite_pool_creates_the_decoded_dsn_path` 检查带前缀及编码的实际落盘路径。`sqlite_migrations_resolve_dsn_before_opening_the_file` 运行真实离线 CLI，覆盖缺库只读失败、apply 创建及 verify、带前缀的符号链接拒绝。

## Settings Key 契约

新增 setting 必须同步：

1. `src/store/settings_store.rs` 的 `DEFAULT_*` 常量。
2. 按当前版本更新迁移定义、登记及默认值来源，保持已登记基线冻结。
3. `src/handler/router.rs` 的校验、解析、`update_settings` reload。
4. `src/service/gateway.rs` 或对应 service 的内存缓存字段。
5. `apps/web/src/components/Settings.vue` 的控件。
6. README 或部署文档中需要用户配置的说明。

Setting value 应以字符串存储，进入 service 前解析成 enum/bool/number。非法值必须返回 `AppError::BadRequest` 或回退到明确默认值，不要让热路径 panic。

`claude_code_profile_selection_mode` 仅接受精确字符串 `client_version` / `account`，PUT 在任何写入前校验，GET 补齐默认 `client_version`。非法存量 mode/default 分别回退 `client_version` / `2.1.293`。仅切 mode 不写账号 env。

`SettingsStore::upsert_many_with_profile(&HashMap<String, String>, Option<&'static ClaudeCodeProfile>)` 把本次全部 settings 与主动选择画像时的账号四项软件字段放入同一事务，任一写入失败整体回滚。客户端模式保存显式提交的允许范围，profile-only payload 保留存量范围；账号模式使用目标画像范围。未提交的禁止版本、UA 和其它配置保持原值。`apply_claude_code_profile` 是显式携带画像范围的旧便捷接口，不能替代管理 API 的独立准入保存。

保存 mode/profile/允许范围/禁止版本/其它 UA 后调用 `GatewayService::reload_access_profile_config`。准入与选择必须从同一次 `get_all` 构成同一个 `AccessProfileConfig`，在一把 `RwLock` 中原子替换；写锁覆盖读取和替换，解析失败保持旧快照，请求在同一读锁内先准入、后冻结画像。完整契约见 [按客户端 UA 选择请求画像](../protocol/profile-switching-and-ua.md#scenario-按客户端-ua-选择请求画像) 与 [293 画像和准入预设](../protocol/profile-293-preset.md#scenario-claude-code-21293-画像与-280293-准入预设)。

## Account 字段同步

账号字段跨越多层：

```text
src/model/account.rs
src/store/account_store.rs
src/service/account.rs
src/handler/router.rs
apps/web/src/api.ts
apps/web/src/components/Accounts.vue
```

新增账号字段时必须同步读写、分页列表、更新接口、前端类型和 UI。涉及 token、邮箱、OAuth、usage 的字段必须默认脱敏展示。

`AccountStore` 使用 SQLx Any：PostgreSQL 的 JSONB 写入参数必须显式转为 `::JSONB`；查询和 INSERT RETURNING 的原生 JSONB/时间列须投影为 TEXT 后解码。时间解析同时接受 SQLite RFC3339 和 PostgreSQL 带时区文本，不能把无法直接解码的原生类型误当作空 JSON、无到期时间或当前时间。

`accounts.request_backend TEXT NOT NULL DEFAULT 'legacy'` 同步双库建表、幂等补列、投影、绑定、局部更新及 DTO；账号配置及空闲切换语义由 [按账号选择固定 293 原生后端](service-native-backend.md#scenario-按账号选择固定-293-原生后端)所有。

`accounts.tui_system_prompt_policy` 由 SQLite 第 16 版登记迁移及 PostgreSQL 初始化补齐。存储值为 `append`、`replace`、`user_reminder`，缺省追加。管理接口为 `client_system_prompt_policy`。账号切换回 V1 后保留已存的 V2 动作。凭据刷新和省略动作的全量账号更新保持原值。非默认动作写入前核对当前 V2 绑定的发送器能力。

`gateway.account-system-prompt.18` 为 SQLite 账号追加默认关闭的覆盖项，PostgreSQL 初始化补同一列。管理端使用 `client_system_prompt_policy: "ignore"`。启用覆盖时继续保存 V1、V2 和反重力原提示词位置。V1 与 V2 切换沿用账号覆盖项。管理端显式选择原有提示词位置时关闭覆盖，并写入当前内核对应的位置。省略该字段的普通配置保存与凭据更新保留覆盖值。

`gateway.agy-client-extensions.29` 与 PostgreSQL 初始化为 `accounts` 添加 `agy_v2_preserve_client_context`、`agy_keep_model_identity`、`agy_keep_git_attribution`、`agy_keep_token_budget`。四列均为 `INTEGER NOT NULL DEFAULT 0`，限定 0 或 1。第一列只在网关内部使用。选择 [AGY 第四档](service-agy-prompt-position.md#scenario-agy-账号级系统提示词位置) 时置 1，保留第 10、18 版选择供 V1 使用。切回原三档时清除此覆盖位。其他字段局部更新、切换内核与重复迁移均保留已存选项。

为兼容旧版按列序写入的工具回执，另建 `agy_tool_client_extensions(batch_key TEXT PRIMARY KEY NOT NULL REFERENCES agy_tool_receipts(batch_key) ON DELETE CASCADE, options INTEGER NOT NULL DEFAULT 0 CHECK(options BETWEEN 0 AND 7))`。掩码最低三位依次为模型、署名、令牌。存在且值为 0 表示第四档全关，缺行沿用原回执。扩展选项随批次同事务登记，撤回或过期时随主记录清除。第 30 版迁移 `gateway.agy-builtin-skills.30` 与 PostgreSQL 初始化继续为 `accounts` 补列 `agy_keep_builtin_claude_skills`、为 `agy_tool_client_extensions` 补列 `builtin_claude_skills`（均为 `INTEGER NOT NULL DEFAULT 0 CHECK(... IN (0,1))`），不改动第 29 版既有的 `options` 约束以保持旧版回退兼容，读取时合成为四位掩码（`options + builtin_claude_skills * 8`）。用 `agy_client_extensions_migration_sqlite`、`agy_client_extensions_migration_postgres` 和双库回执测试核对升级、重跑、旧式写入、抢占及级联清理。

`gateway.tui-cli-version.19` 在账号行存储 `tui_cli_version`，双库缺省值均为 `2.1.293`（冻结 CHECK 保留历史 `'2.1.321'` 兼容）。`gateway.tui-cli-version-354.32` 在不触动冻结迁移 #19 的前提下，为双库追加可空列 `tui_cli_version_override` 与旧网关写回清理触发器 `accounts_clear_tui_cli_version_override`：`2.1.321` 已退役，当前仅支持 `2.1.293` 与 `2.1.354`；写入 `2.1.354` 时在全写入口（`create` / `update_with_system_prompt` / `update_options`）原子双写 `('2.1.293', '2.1.354')`（回滚旧网关直接落回 `2.1.293`），切回 `2.1.293` 清空覆盖列，历史残留 `'2.1.321'` 行读出时平滑降级至 `2.1.293`；若回滚旧网关期间修改了基础列，触发器自动持久清空残留覆盖列。首轮使用账号配置（旧无偏好预留固定落回 `2.1.293`，`2.1.354` 须经 `supported_cli_versions` 显式协商），待工具回执的恢复使用原回执修订记录的版本。请求诊断中的实际内层版本来自该次发送的 CLI。

`gateway.native-system-reminder.20` 登记 V1 的 `accounts.native_system_prompt_as_user_reminder INTEGER NOT NULL DEFAULT 0`，取值为 0 或 1。PostgreSQL 初始化幂等补列。V1 选择 `user_reminder` 写 1，选择 `replace` 写 0。普通资料编辑、凭据刷新及切往 V2 时保留该列，V2 自有位置独立保存。回退到第 19 步的程序时使用该版本的有效动作，重升后恢复已保存的 V1 提醒选择。验证覆盖第 19 步升级、旧程序持续写入后重升及 PostgreSQL 实库凭据更新。

`five_hour_usage_limit_percent`、`seven_day_usage_limit_percent` 的账号字段、双库升级和局部更新合同见 [每账号 5h/7d 用量控制线](service-usage-and-fallback.md#scenario-每账号-5h7d-用量控制线)。凭据刷新、进程指标更新和状态快捷操作必须保留这两个配置；状态与控制线同时提交时用独立控制线 SQL 避免旧 Account 快照覆盖新凭据或状态。

## 时间字段

- 后端持久化时间优先使用 RFC3339 字符串。
- 前端展示前只做格式化，不反推出业务窗口。
- usage window、RPM window、telemetry session 过期时间不能混用。

## Common Mistakes

| 反模式 | 风险 | 正确做法 |
|--------|------|----------|
| 只更新 SQLite schema | PostgreSQL 部署启动失败 | SQLite/PG 同步改 |
| 老 settings 没有迁移 | 远程实例仍使用旧行为 | 在 `migrate` 中处理旧 key/value |
| 只迁移组合 setting 的一半 | 服务启动后仍按另一个旧 key 刷回旧行为 | 把旧默认组合一起迁移，并用自定义值测试保护显式回滚 |
| setting 写入后不 reload | UI 显示已保存但热路径不生效 | `update_settings` 后调用对应 reload |
| 前端类型漏字段 | 构建或运行时展示异常 | 同步 `apps/web/src/api.ts` |
| 直接暴露 `access_token` / `refresh_token` | 凭据泄露 | 管理 API 和 UI 做脱敏或必要最小展示 |


