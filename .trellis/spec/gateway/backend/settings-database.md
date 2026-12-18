# cc2api Settings & Database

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

SQLite 固定维护入口为 `claude-code-gateway database-migrations plan|apply|verify --operation-id <UUID> --target-version <N>`。迁移台账、签名证据、两库恢复及错误合同统一见[平台自动迁移规范](../../platform/deploy/platform-online-update.md#scenario-自动数据库迁移与原操作恢复)。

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

保存 mode/profile/允许范围/禁止版本/其它 UA 后调用 `GatewayService::reload_access_profile_config`。准入与选择必须从同一次 `get_all` 构成同一个 `AccessProfileConfig`，在一把 `RwLock` 中原子替换；写锁覆盖读取和替换，解析失败保持旧快照，请求在同一读锁内先准入、后冻结画像。完整契约见 [按客户端 UA 选择请求画像](../protocol/claude-code-profile-upgrade.md#scenario-按客户端-ua-选择请求画像) 与 [293 画像和准入预设](../protocol/claude-code-profile-upgrade.md#scenario-claude-code-21293-画像与-280293-准入预设)。

## Scenario: 原生消息缓存设置与一次性关闭

### 1. Scope / Trigger

修改 `message_cache_control_rewrite` 的管理入口、存量兼容或 native 逐请求传递时适用。该设置控制额外消息断点重排，默认保留原生布局。

### 2. Signatures

- `SettingsStore::ensure_native_message_cache_defaults(&self) -> Result<(), AppError>` 为 async，启动时在 GatewayService 装配前调用。
- `MessageCacheControlRewrite::parse_setting(&str) -> Result<Self, AppError>` 精确接纳 `off|sub2api`。
- `GET/PUT /admin/settings` 使用字符串 `message_cache_control_rewrite`；默认 `off`。
- `NativeSubmission.message_cache_policy: Option<String>`：省略表示 preserve，显式开启传 sub2api。运行时私有字段及选点算法见[缓存策略合同](../../runtime/backend/runtime-contract.md#scenario-可选-sub2api-消息缓存策略)。

### 3. Contracts

- 首次接入在现有 settings 表内同事务插入 `_internal_native_message_cache_v1=1` 并将模式设为 off；唯一键 `ON CONFLICT DO NOTHING` 仅允许首次取得标记的事务执行重置。SQLite/PostgreSQL共用该原子合同，冻结数据库基线和登记摘要保持。
- 存量 sub2api、auto/rolling/stateful、stable/anchored、非法值及缺失值首次均落为 off，显式 off 保持。后续管理员保存 sub2api，重复初始化及重启持续保留；重置失败连同标记整体回滚，下一次可重试。
- 内部标记从 `get_all` 过滤；公开批量保存只要包含该键即在写入前拒绝。无关设置保持原值。
- PUT 在任何写入前校验公开枚举，废弃及非法值返回 BadRequest；GET与运行期加载将非法或缺失值解释为 off。
- 保存后热加载，根请求在外层选号与重试循环前冻结模式，换号、429退避及签名修复重试沿同一快照。后续根请求采用新模式；同一暖进程按私有指令逐次取值。
- off省略外层新增字段以兼容既有sender；新版sender将其解释为preserve，并向有能力的worker显式传preserve，保证开启后关闭仍即时作用于后续作业。显式sub2api缺少worker能力时发送前受控503。
- 独立 `cache_control_ttl_rewrite` 继续按自身设置执行；off表示关闭额外断点改写。缓存命中及费用以上游实际usage为准。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 首次启动、缺键或任一历史模式 | 同事务补标记并设off |
| 兼容完成后手动开启并重启 | 保持sub2api |
| 并发初始化或重置写失败 | 唯一成功重置；失败整体回滚并可重试 |
| PUT废弃值、非法值或内部标记 | HTTP400，整批零写入 |
| 运行期非法存量值 | GET与实际模式均为off |
| 显式开启且旧worker缺能力 | 业务发送前503 |

### 5. Scenarios and Examples

- 正常：升级前sub2api首次转off；管理员保存sub2api后重启，设置与实际模式仍为sub2api。
- 边界：请求首次返回429后管理员保存sub2api，该请求重试仍用冻结的off，下一根请求采用sub2api。
- 错误用法：每次启动无条件重置，或通过公开设置重写内部标记。正确处理：同事务的一次性标记与存储层写保护共同维护管理员后续选择。

### 6. Tests Required

- `tests/native_message_cache_settings_test.rs`：SQLite多连接及独立PostgreSQL库覆盖全部旧值、缺键、并发、迁移后选择、标记隐藏/保护、无关键和触发器注入失败回滚。
- `native_message_cache_settings_validate_and_hot_reload`：GET/PUT枚举一致、非法批次原子拒绝、运行期热加载与非法存量off兜底。
- `native_real_gateway` 的缓存场景：双版实际TLS选点、暖PID、TTL及429重试冻结；浏览器390/1440px验证两项选择、默认说明、草稿/撤销、字符串保存、刷新持久化和切回off。

## Scenario: 主会话和子代理独立的缓存 TTL

### 1. 适用范围

系统设置中的缓存时长保存、存量库升级及 V2 会话出站。

### 2. 接口

`GET/PUT /admin/settings` 继续用 `cache_control_ttl_rewrite` 表示主会话，使用 `subagent_cache_control_ttl_rewrite` 表示 V2 原生子代理。两键均接纳 `off`、`5m`、`1h`，其中 `off` 表示默认。

### 3. 合同

- 启动时 `SettingsStore::ensure_subagent_cache_ttl` 幂等补齐子代理键，取主会话的现存值，主键也缺失时取 `off`。SQLite 和 PostgreSQL 共用插入语句，保留已保存的子代理值及冻结 schema。
- 设置批量写入后从同一存储快照热刷新两个时长。原版 CLI 子代理头参与 V2 请求选值，实际投递仍受父轮归属校验。普通 Messages 继续采用主会话值，原工具续轮继续使用已冻结的时长。另见[原版 Claude Code 默认工具和消息级控制](../../orchestrator/backend/account-runtime-v3.md#原版-claude-code-默认工具和消息级控制)。

### 4. 校验与错误

两字段在写入前完成校验，任一非法值返回 HTTP 400，整批保持原值。

### 5. 场景

- 已有主值 `1h` 的库首次升级时子代理承接 `1h`。管理员随后将子代理设为默认，重启及后续主会话设置更新继续保留该默认值。
- 子代理填 `30m` 时整批保存报错。选用合法时长后重提两项，两个字段在同一次保存后生效。

### 6. 验收

`cache_ttl_settings_save_main_and_subagent_independently` 覆盖存量承接、双向保存、非法批次、重启及单字段更新。`verify_remaining_pages.py` 核对两个控件的三档选项、同批写入及刷新回显。

## Scenario: Claude 旧生成器退役与 V2 回收展示

### 1. Scope / Trigger

适用于旧 Claude 后端迁移、管理 API 兼容和 V1/V2 回收控件。

### 2. Signatures

- `gateway.claude-legacy-retirement.17` 是签发登记的兼容数据迁移。由 `claude_legacy_retirement::apply(&mut AnyConnection)` 执行。
- `GET/PUT /admin/settings` 使用字符串设置。V1 键为 `native_idle_timeout_secs`，30–3600，缺省 120。V2 压力回收键为 `tui_v2_pressure_reclaim_secs`，30–3600，缺省 60。

### 3. Contracts

- 迁移只转换 Claude 的旧生效值与待切目标。正在退出 V2 的账号保留原绑定和排空约束。AGY 占位和已生效 V1/V2 归属维持现有值。启动事务再次处理由旧版本写回的遗留值。
- `RETIRED_SETTINGS` 是迁移、设置 GET 与 PUT 的同一来源。包含旧 TUI 发送/本地摘要键、旧环境和正文指纹、日志及探针、Hello 和 bootstrap 模型菜单配置。两阶段 Auto Mode 设置由 V1、V2 共用，其已保存值在迁移和正常读写中保留。
- 迁移 17 清理 `bootstrap_model_options_mode` 和 `bootstrap_additional_model_options`。旧 `configured` 和 `hide_fable` 的部署在升级后使用原样透传的上游模型菜单。外层 Claude Code 的启动请求继续使用 `GET /api/claude_cli/bootstrap`。
- V2 配置由有效设置接口回报。前端收到缺键时禁用 V2 控件并从保存载荷省略。获得新值后的后续 V2 预留使用新阈值。迟到回执沿原工具轮独立有效期处理。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 活动 V2、旧的返回目标 | 目标归入 V1，保留原 V2 绑定 |
| 旧客户端提交退役键 | 接受现有设置流程，过滤该键 |
| 旧网关未回报 V2 回收键 | 管理界面禁用 V2 控件，V1 继续保存 |

### 5. Scenarios and Examples

- V1 设置 120 秒时可以单独调整 V2 压力阈值至 75 秒。管理面应验证 GET 的有效值和下一次 V2 预留使用的数值。

### 6. Tests Required

- `claude_legacy_retirement_converts_only_claude_and_recovers_after_rollback` 覆盖 16→17、回写恢复、归属与设置。
- `retired_settings_remain_hidden_after_legacy_put` 和 `verify_remaining_pages.py` 覆盖旧设置过滤、两个回收字段及后端缺键。
- `test_system_release.py` 核验发布侧源码摘要与迁移登记一致。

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

`accounts.request_backend TEXT NOT NULL DEFAULT 'legacy'` 同步双库建表、幂等补列、投影、绑定、局部更新及 DTO；账号配置及空闲切换语义由 [按账号选择固定 293 原生后端](service-architecture.md#scenario-按账号选择固定-293-原生后端)所有。

`accounts.tui_system_prompt_policy` 由 SQLite 第 16 版登记迁移及 PostgreSQL 初始化补齐。存储值为 `append`、`replace`、`user_reminder`，缺省追加。管理接口为 `client_system_prompt_policy`。账号切换回 V1 后保留已存的 V2 动作。凭据刷新和省略动作的全量账号更新保持原值。非默认动作写入前核对当前 V2 绑定的发送器能力。

`gateway.account-system-prompt.18` 为 SQLite 账号追加默认关闭的覆盖项，PostgreSQL 初始化补同一列。管理端使用 `client_system_prompt_policy: "ignore"`。启用覆盖时继续保存 V1、V2 和反重力原提示词位置。V1 与 V2 切换沿用账号覆盖项。管理端显式选择原有提示词位置时关闭覆盖，并写入当前内核对应的位置。省略该字段的普通配置保存与凭据更新保留覆盖值。

`gateway.agy-client-extensions.29` 与 PostgreSQL 初始化为 `accounts` 添加 `agy_v2_preserve_client_context`、`agy_keep_model_identity`、`agy_keep_git_attribution`、`agy_keep_token_budget`。四列均为 `INTEGER NOT NULL DEFAULT 0`，限定 0 或 1。第一列只在网关内部使用。选择 [AGY 第四档](service-architecture.md#scenario-agy-账号级系统提示词位置) 时置 1，保留第 10、18 版选择供 V1 使用。切回原三档时清除此覆盖位。其他字段局部更新、切换内核与重复迁移均保留已存选项。

为兼容旧版按列序写入的工具回执，另建 `agy_tool_client_extensions(batch_key TEXT PRIMARY KEY NOT NULL REFERENCES agy_tool_receipts(batch_key) ON DELETE CASCADE, options INTEGER NOT NULL DEFAULT 0 CHECK(options BETWEEN 0 AND 7))`。掩码最低三位依次为模型、署名、令牌。存在且值为 0 表示第四档全关，缺行沿用原回执。扩展选项随批次同事务登记，撤回或过期时随主记录清除。第 30 版迁移 `gateway.agy-builtin-skills.30` 与 PostgreSQL 初始化继续为 `accounts` 补列 `agy_keep_builtin_claude_skills`、为 `agy_tool_client_extensions` 补列 `builtin_claude_skills`（均为 `INTEGER NOT NULL DEFAULT 0 CHECK(... IN (0,1))`），不改动第 29 版既有的 `options` 约束以保持旧版回退兼容，读取时合成为四位掩码（`options + builtin_claude_skills * 8`）。用 `agy_client_extensions_migration_sqlite`、`agy_client_extensions_migration_postgres` 和双库回执测试核对升级、重跑、旧式写入、抢占及级联清理。

`gateway.tui-cli-version.19` 在账号行存储 `tui_cli_version`，双库缺省值均为 `2.1.293`，另可选 `2.1.321`。首轮使用账号配置，待工具回执的恢复使用原回执修订记录的版本。请求诊断中的实际内层版本来自该次发送的 CLI。

`gateway.native-system-reminder.20` 登记 V1 的 `accounts.native_system_prompt_as_user_reminder INTEGER NOT NULL DEFAULT 0`，取值为 0 或 1。PostgreSQL 初始化幂等补列。V1 选择 `user_reminder` 写 1，选择 `replace` 写 0。普通资料编辑、凭据刷新及切往 V2 时保留该列，V2 自有位置独立保存。回退到第 19 步的程序时使用该版本的有效动作，重升后恢复已保存的 V1 提醒选择。验证覆盖第 19 步升级、旧程序持续写入后重升及 PostgreSQL 实库凭据更新。

`five_hour_usage_limit_percent`、`seven_day_usage_limit_percent` 的账号字段、双库升级和局部更新合同见 [每账号 5h/7d 用量控制线](service-architecture.md#scenario-每账号-5h7d-用量控制线)。凭据刷新、进程指标更新和状态快捷操作必须保留这两个配置；状态与控制线同时提交时用独立控制线 SQL 避免旧 Account 快照覆盖新凭据或状态。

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

`gateway.agy-auto-compact.25` 登记 `accounts.agy_auto_compact_override TEXT NOT NULL DEFAULT ''`，空串表示沿用 AGY 原厂阈值。PostgreSQL 初始化幂等补列，重跑保留已保存的阈值；只经 AGY 账号更新的 `update_options` 写入，凭据刷新和普通资料编辑不覆盖。取值规则、私有信封与换进程合同见 [AGY 账号自动压缩阈值](service-architecture.md#scenario-agy-账号自动压缩阈值)。

`gateway.agy-subagent-prompt.26` 为 SQLite 账号表登记 `agy_subagent_prompt`，PostgreSQL 启动时幂等补列。列类型为 `TEXT NOT NULL DEFAULT 'off'`，`CHECK` 约束 `off`、`system`、`user_reminder`。旧账号默认关闭。管理 API 仅对 `antigravity` 账号公开并允许设置该字段。局部更新各自保存子代理提示、进度提示和客户端系统词动作。SQLite 与 PostgreSQL 迁移测试覆盖旧账号默认值、非法值约束和重跑后读回。

## 时间字段

- 后端持久化时间优先使用 RFC3339 字符串。
- 前端展示前只做格式化，不反推出业务窗口。
- usage window、RPM window、telemetry session 过期时间不能混用。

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
- CC 侧共用 `merge_message_usage` 的累计最大值语义；输入、输出、缓存读与缓存写总量分别累加，5m／1h 写入只是总写量明细，不能再次加入总 Token。采样和解码遵循[有界响应观察](#scenario-messages-响应的有界事件观察)；未知模型、无用量、损坏响应和中断使用未定价／部分记录状态，不能假装免费且完整。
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

## Scenario: 请求级诊断与发送尝试关联

### 1. Scope / Trigger

- 修改 messages 请求观测、响应关联头、sender 请求 ID、诊断数据库、管理查询、留存或响应解析时适用。
- 诊断用于排查实际调用行为，独立于 `usage_records` 计费。不得为了补齐诊断改变准入、画像、调度、重试、session 池或上游协议字节。

### 2. Signatures

- `GatewayService::with_diagnostics(self, Arc<DiagnosticsStore>) -> Self`：生产装配入口，保留原构造函数兼容性。
- `DiagnosticsStore::migrate(&AnyPool)`：由正式 `db::migrate` 调用，幂等创建 `request_diagnostics`、`request_diagnostic_attempts` 和索引；两表分别以请求 UUID、尝试 UUID 为唯一键。
- `DiagnosticsStore::list(DiagnosticQuery) -> Result<DiagnosticPage, AppError>`；`detail(&str) -> Result<DiagnosticDetail, AppError>`，均为 async。
- `GET /admin/request-diagnostics`：沿用管理鉴权；参数为 `page`、`page_size`、`account_id`、`correlation_id`、`outcome`、`since`、`until`；返回 `items/total/page/page_size/health`。
- `GET /admin/request-diagnostics/:request_id`：返回 `request` 和按序排列的 `attempts`。
- `PreparedRequest.request_id`：有合法内部 UUID 时保留，空值继续生成；v3 sender 的既有 observations 复用该尝试 UUID。
- `RequestLogMode::{Info,Debug}` 序列化为 `info|debug`；根请求与尝试的 `log_mode:Option<RequestLogMode>` 兼容历史缺字段。`GatewayService::reload_request_log_mode()` 热加载，`request_log_mode()` 返回实际缓存。
- `/admin/settings` 的 `request_diagnostics_log_mode` 为字符串，默认 `info`；GET 返回实际生效缓存，PUT 在全部写入前校验 `info|debug`。迁移只补缺键，保留显式 debug。

- `RequestDiagnostic`、`AttemptDiagnostic` 管理投影可选字段 `account_name:Option<String>`、`account_email:Option<String>`；None 在响应中省略。
- `RequestDiagnostic.original_session_id: Option<String>` 和 `derived_session_id: Option<String>` 分别保存客户端原值和网关实际内容派生键。`diagnostics::claude_request_session(&RequestSession, &Value)` 及 `diagnostics::record_request_session(Option<&str>, Option<&str>)` 在根请求作用域冻结值。两字段均以 serde default 读取旧记录，响应省略 None。

### 3. Contracts

- 账号展示字段兼容旧 JSON 缺失。列表根请求与详情各次尝试分别按实际 account_id LEFT JOIN 当前账号，仅查询 name/email 安全列；空资料为 None。账号资料只在查询时填充，沿用原持久表结构，账号改名按当前资料展示。

- 在网关 Token 鉴权后的精确 `/v1/messages` 及AGY Gemini生成入口建立根请求 UUID；每次真实提交建立独立尝试 UUID。多平台扩展遵循本文的AGY请求记录合同。`count_tokens`、模型目录、Hello、后台遥测不混入此请求尝试链。
- 下游新增 `X-CC2API-Request-Id` 根 UUID；保留已有 `X-Request-Id`，缺失时补根 UUID。根 UUID、最终响应 ID、上游 `request-id/x-request-id` 可用于列表反查；标准 UUID 和 `req_` 字母数字 ID 保留，其它头值先 SHA256。诊断 ID 不增加到发往上游的业务 headers/body。
- 尝试记录实际冻结画像 key/选择方式、最终模型/max_tokens/thinking 类型与预算/effort/stream/工具数量、匿名 session/thread、响应模型与消息、stop_reason、六类 token、partial、状态、耗时、重试原因和受控错误阶段/类型。未知字段保留 `null`；累计 usage 使用每字段最大值，5m/1h 缓存写明细不重复加入总量。
- V2 尝试的 `context.tui_body_source` 取自收到模型帧后的同次私有发送器回执。 `interactive_cli` 表示采用交互 CLI 的实际请求正文，`account_sender` 表示采用账号发送器组装的正文。两种诊断模式均可记录。历史回复、缺少确认的尝试和本地拒绝保持字段缺省。公开响应过滤私有字段。该字段不包含正文，也不代表最终 TLS 写出采集。
- 同次私有回执可携带 `context.tui_session_origin`。`live_process` 表示原进程承接工具续轮，`new_session` 表示启动时没有载入历史，`disk_resume` 表示载入已登记档案或由持久工具回执核对的恢复前缀，`external_import` 表示本次实际发布并载入外部历史。重复导入命中已有确认分叉时记录 `disk_resume`。该字段不保存文件位置、会话正文或凭据。旧记录和缺少成功模型帧的尝试保持字段缺省。
- `context.tui_instruction_location` 仅记录普通 Messages 显式非空顶层业务指令在实际选中正文的落点。系统文本为 `system`。在用户直接文本中核对完整提醒为 `user_reminder`。CLI 正文从同次认领的已组装请求核对，旧账号代发从本次实际冻结正文核对。省略、空指令、完整 CC 客户端自带身份、仅消息级 system 和缺少确认的尝试保持字段缺省。旧记录兼容缺省。指令原文不上报管理摘要或公开响应。
- 根记录包含起止时间、下游状态、最终选中账号、结果、尝试数和可选的会话字段。根状态与尝试实际上游状态分开；中间认证或签名错误不得覆盖后续尝试结果。首字节字段 `ttft_ms` 测量响应头到达耗时，不解释为首个模型文本 token。
- V2 根记录的 `context.tui_confirmed_model_responses` 仅累计同次私有发送确认的模型帧或可信上游 HTTP 错误。一条已标记的尝试仍可能发生在确认之前。已确认的准备拒绝或发送前拒绝可记录零。只有超时或传输中断的记录保持缺省。存在较早的已确认模型响应时，保留该计数。管理界面的「已确认模型响应数」与「已记录尝试次数」独立呈现。实际投递总数仍取决于后续证据。最终 TLS 写出采集维持未采集。
- `request.context.preprocessing` 记录受控 `policy` 与 `action`，动作可为 `local_policy` 或 `passthrough`。根记录在选号前冻结该值。真实上游响应继续通过实际尝试间接观测。V2 使用同次 `tui_body_source` 与模型状态区分上游和输入守卫。
- 本地拒绝、模拟和缓存命中有根记录，但无虚构的上游尝试。EOF、末帧、读取错误和 Drop 只终结一次；HTTP 200 内的错误事件与成功区分，缺用量或采样失败标记 `incomplete/partial`。发送错误不伪造上游 HTTP 状态或断言未提交。
- 下游在网关形成响应前取消时，根记录保持 `cancelled`、`status_code=null`，缺省错误阶段为 `downstream_headers`，管理详情显示「生成响应头前」。响应正文读取期间取消时沿用 `downstream_body`。已经记录的错误阶段和维护中断继续优先。列表和详情将已结束记录的空 HTTP 状态显示为「未观测」。同一记录缺少已记录尝试时，执行节点显示为「节点未观测」。上游提交状态按实际尝试及确认记录独立核对。
- V2 模型投递前的本地守卫拒绝时，已绑定事件源通过私有 JSON 首帧的 `error_source=tui_cli_input_guard` 标明来源。适用校验包括本轮 SDK 协议版本和 beta、CLI 生成的历史缓存断点和历史管理形状，以及顶层推理强度、自适应显示、固定思考预算和对应的输出上限。sender 只接受对应的 422，并在私有 HTTP 响应转发这一受信标记。管理记录保留按原预留关联的一次 CLI 尝试，根与尝试均为 `local_rejected/tui_cli_input_guard`，已确认模型响应为零，实际提交模型留空。公开响应保留既有 422、错误类型及消息。真正模型 422 仍以实际响应来源记录 `upstream_rejected/upstream_headers`。错误正文、公开请求头及提供方自定义头均不授予守卫归属。
- 兼容发送路径的历史管理守卫，以及原生路径的工具选择、历史工具图文、空结果、原始文本块和已核对的签名守卫，都在消费冷恢复许可前执行。网关收到上述受信 422 后归还已认领的原工具组，原回执仍须通过主体、会话、工具 ID 和冻结输入核对。真正的模型 422 按原消费语义收口。`verify_tui_context_guard.py --gateway <网关> --sender <发送器>` 在隔离账号容器中核对两种公开表示的同文 422，并验证恢复 CLI 能力后原冷回执仅新增一次投递、成功后重复 400。模型确实返回 422 的冷回执对照重复仍为 400、零新增。
- 本地 503 的 `error_stage` 由实际失败边界写入：选号为 `account_selection`，凭据解析为 `credentials`，V3 环境/传输绑定准备为 `runtime_prepare`，原生能力检查及原生准备拒绝为 `native_prepare`。`RequestTraceGuard::error` 保留已记录阶段；通用 `AppError::ServiceUnavailable` 缺少边界信息时回退 `gateway`，不能仅凭错误类型归为选号失败。诊断标记不改变响应、准入超时或重试行为。
- 尝试中的 session/thread/响应消息仅存带账号及标识类型域的 SHA256 前 128 位；线程前驱和响应消息使用同一消息域。只观察既有池解析结果，不能额外 resolve 或刷新 TTL；上游 session 摘要以实际最终 body 为准。
- `original_session_id` 是管理员关联客户端日志的明文例外。Claude 在入站正文解码后、会话封禁与正文策略前冻结，依次尝试既有 JSON-string/legacy 提取器、`X-Claude-Code-Session-Id`，V3 路径再接受 `X-Session-Id`。反重力 Gemini 读取 `X-Session-Id`。只保存非空白、无控制字符、UTF-8 最多 256 字节的完整值，不 trim 或截断。正文提取值异常时沿原路由并保持诊断原值未知。
- 缺少原值且有内容派生键时，在 `derived_session_id` 保存实际调度使用的 64 位小写十六进制摘要。已核验的反重力工具接续和重读在缺少原值时沿用原工具轮派生值。本地无有效键和历史缺字段记录保留空值。info/debug 均记录，重试、换号和上游映射不改写已冻结值。两字段沿用根记录 `summary_json`、管理鉴权与七天保留期。
- 除上述原始会话字段外，默认诊断摘要不持久化正文、工具参数、完整 headers、凭据、Cookie、邮箱、设备 ID、账号 UUID、完整 session 或任意 error.message。按账号显式开启的私有组装快照遵循[CC 组装后私有采集](#scenario-cc-组装后私有采集)。响应模型、参数枚举及错误类型执行白名单；非标准关联头只保存散列。
- 有界异步队列容量 1024，热路径不等待数据库；每个摘要上限 16 KiB。响应观察按完整 JSON／单行／单事件各限 1 MiB，压缩 SSE 增量解码，不限制整流累计长度；编码层数、窗口及失败边界见[有界响应观察](#scenario-messages-响应的有界事件观察)。`health.dropped_records` 统计丢弃写入事件，`write_failures` 统计写入/清理失败，`observation_failures` 统计采样/解码/解析失败尝试；均为进程内计数，重启清零，日志只输出固定文案、计数及内部 UUID。
- 模式在入口冻结，独立于诊断存储可用性；排队/在途切换沿原模式。info 在完整内容克隆与写入前关闭私有采集，429/非流式专项全文日志也受同次模式门控；上游错误普通日志只保留长度。debug 继续受账号采集资格和原专项开关限制。设置读取失败保留已生效缓存，首次装配沿 info。
- 按请求开始时间保留七天，启动及每小时后台清理；严格早于 UTC `now-7 days` 删除，等于边界保留。列表与详情只读过滤过期记录。当前进程的真实请求许可保护在途记录，终结/取消/Drop 释放；重启遗留 `in_progress` 按时间清理。已提交记录跨重启可查，进程崩溃前未提交缓冲不承诺恢复。追加表支持回滚旧程序后保留，不影响原费用表。
- 请求与尝试分别 upsert，迟到的进行中快照不得覆盖终态。SQLx Any 0.7 将无类型 NULL 参数编码为 i32；同一缓存 SQL 的可空字段先空后有值时须保持绑定类型稳定。内部非空标识/时间用字符串绑定再 `NULLIF($n,'')`，正整数账号 ID 用 i64 绑定再 `NULLIF($n,0)`；不得把这些占位约定用于允许真实空字符串或零值的业务字段。
- 分页默认 1/50，每页 1..=200；账号 ID 为正整数。关联条件最多 128 字节，并执行与写入相同的规范化。时间为 RFC3339，统一 UTC 毫秒，筛选区间左闭右开。保留期只覆盖诊断表和私有快照，服务/容器日志物理轮转沿部署配置。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 401 恢复、签名修复或换号 | 同一根请求，独立尝试与实际账号/状态/重试原因 |
| 模拟、缓存、本地拒绝 | 根结果明确，未发送时尝试数为零 |
| 选号 / 凭据 / 环境绑定 / 原生准备失败，均返回本地 503 | 分别记录 `account_selection` / `credentials` / `runtime_prepare` / `native_prepare`，保留原 HTTP 响应；无边界的通用 503 为 `gateway` |
| 原始会话映射、重试、换号 / info 或 debug | 根 original_session_id 保持入站完整值 / 两种模式均记录 |
| 显式会话缺失或会话头无效，且有稳定输入／无有效派生键／旧 JSON 缺字段 | 保存实际派生键／会话字段可空／兼容读取 None |
| 已核验的反重力工具接续或重读，缺少客户端值 | 记录原工具轮派生键，保留原工具账号归属 |
| 账号改名 / 删除 / 旧记录缺展示字段 | 查询当前名称邮箱 / LEFT JOIN 保留诊断及 ID，资料为空 / 兼容读取 |
| 流内错误、读取异常、取消 | 保留部分 token，受控终态，响应原始字节继续透传 |
| 生成公开响应前取消且缺少已知错误阶段 | `cancelled/downstream_headers`，HTTP 状态为空，保留实际尝试与预留 |
| V2 历史缓存守卫 422 / 模型返回同形 422 | 均保留一次实际尝试；已确认模型响应分别为 0 / 1，阶段由受信来源决定 |
| 损坏压缩、采样超限、非法 JSON | `partial=true`，受控错误类型与观察失败计数，不阻断业务 |
| 队列满、写入或清理失败 | 记录脱敏失败信号，不改变转发/费用，不返回假完整覆盖 |
| 非法分页、账号、时间或结果筛选 | 400 |
| 未鉴权管理查询 / 不存在详情 / 存储不可用 | 401 / 404 / 503，不伪装为空列表 |
| SQLite/PG 首次/重复迁移，可空字段从开始到终态 | 幂等、正确保留 NULL，无参数类型漂移 |
| 非法模式 / 设置读取失败 / 历史缺 log_mode | 400且同批零写入 / 保留缓存 / 显示历史未知 |
| 七天边界 / 超期仍有真实许可 / 超期无许可 | 保留 / 保护 / 查询隐藏并由后台回收 |

### 5. Scenarios and Examples

- 正常：new-api 留下响应 ID，管理员以 `correlation_id` 查到根 UUID，再读取两次 401→200 尝试；sender evidence 的 request_id 对应尝试 UUID。
- 边界：账号已选中，内部 `/internal/v3/transport/:id` 返回 503，根结果为 `local_rejected/runtime_prepare` 且尝试数为零。错误用法是将所有 `ServiceUnavailable` 归为 `account_selection`；正确处理是在失败出口记录阶段，并由终结保护保留该阶段。
- 边界：两个真实 session 借用同一上游成员时，真实散列不同、上游散列相同；目标过期后可观察新目标，诊断不能延长旧目标 TTL。
- 正常：客户端发送原始 session A，上游池映射成 B；根 original_session_id 保存 A，尝试保留 A/B 的账号域散列。错误用法：以 sender 生成的 B 填充原始字段。正确处理：入站解码后冻结 A，所有后续映射只补充原有尝试摘要。
- 正常：普通 API 缺少客户端值，网关以派生键 K 绑定账号。列表和详情均下发 `derived_session_id=K`，页面可复制同一完整值。原始字段跟随客户端提供的值，摘要分别保存。
- 错误用法：HTTP 200 且没有完整 usage 就填零并标成功，或把缓存/中间重试写入原费用表。正确处理：未知值为 `null`，结果与完整性分开判定，费用保持原语义。
- PostgreSQL 可空正整数示例：`.bind(request.account_id.unwrap_or(0))` 配合 `NULLIF($7,0)`；不能直接复用先绑定 `None::<i64>`、再绑定实值的 Any 缓存语句，也不能把未知账号持久化为真实 0。
- 正常：info 请求排队后切换 debug，该次仍保存 info 摘要且完整内容零落盘；后续请求采用 debug。错误用法是发送时重读模式或用当前设置填补历史模式。正确处理是入口冻结并读取各记录的可选字段。

- 正常：根请求最终使用账号8，各次重试分别关联账号7和8；管理员修改名称后下一次查询显示新名称。错误用法：查询完整账号凭据再交前端逐行映射，或把邮箱写入持久诊断。正确处理：管理查询只关联当前安全字段，根请求与每次尝试独立匹配实际 ID。

### 6. Tests Required

- `sqlite_diagnostics_storage_contract` 与显式执行 `postgres_diagnostics_storage_contract`：开始→终态、重复写入、迟到快照、NULL、分页/账号/关联过滤、重开连接、七天精确边界；追加跨账号名称邮箱、改名、空资料、删除后保留记录及 ID、持久摘要无邮箱与凭据的断言。PG 使用 `CC2API_DIAGNOSTICS_TEST_POSTGRES_DSN` 指向独立临时库，ignored 不等于通过。
- `retention_protects_live_requests_and_expires_stale_unfinished_records`、`migrate_request_log_mode_preserves_explicit_debug`、`log_mode_setting_validates_atomically_and_defaults_to_info`、`request_log_mode_reload_preserves_effective_cache_on_failure`：真实在途保护、结束回收、默认迁移/幂等、校验原子性与实际缓存。
- `diagnostics_preserve_bytes_and_correlate_anonymous_sessions`：最终参数、stop_reason、null token、匿名标识、头值保留/散列反查及合成秘密不泄露。
- `diagnostics_local_503_preserves_failure_stage_and_uses_generic_fallback`：四类明确阶段及无阶段的通用 503，经响应消费和实际持久化后保留正确阶段、503 状态和 `local_rejected`；响应正文保持原样，摘要不包含任意错误文本且尝试数为零。
- `original_session_diagnostics_freeze_ingress_and_validate_boundaries`、`original_session_diagnostics_survive_local_policy_rejection`：正文/单头来源、重复头、两种日志模式、本地响应和正文拒绝、冻结一次、UTF-8 256 字节边界、控制字符、列表与详情一致；存储合同追加重开连接保留原始值、换号保持原值及旧 JSON 缺字段断言。
- `v3_messages_routes_and_records_derived_sessions`、`verify_agy_gemini.py` 覆盖派生调度键与根摘要同值、工具回填继承和显式值优先。`verify_management_ui.py::verify_request_metadata` 核对列表与详情的原始值、派生标记、旧记录空态和完整复制。
- `diagnostics_record_stream_errors_and_cancellation_once`、`diagnostics_report_observation_failures_without_changing_bytes`、`diagnostics_cover_early_cancellation_and_unavailable_storage`：流内错误、读取失败、取消、超限/解码/解析、数据库故障与响应保真。
- `diagnostics_overload_and_write_failures_are_observable` 与 `diagnostics_routes_require_admin_and_expose_committed_requests`：队列立即返回、健康计数、管理员鉴权、分页错误和详情查询。
- Gateway 现有真实 HTTP 回归：`gateway_usage_records_real_responses_once_without_telemetry` 验证 JSON/SSE/gzip/取消、缓存/count_tokens 与费用次数；签名重试、OAuth 恢复、setup 换号及 `gateway_hello_probe_reuses_resolved_upstream_session` 核对独立尝试、实际画像和会话归属。
- `raw_body_header_order_and_upstream_error_survive_bridge`：sender 证据保留尝试 UUID，上游业务 headers 不泄漏该 UUID，原字节/头顺序不变。执行 `cargo fmt --check` 与完整 `cargo test --locked`；协议改写变化复用完整测试中的 CCH 回归或补定向验证。

## V2 受管直发零块拒答的诊断

### 1. 适用范围

- 同一已认领模型步骤明确报告 `refusal`，缺少可交付内容及同轮用量，账号事件源以 `502/api_error` 结束公开 JSON 或 SSE 请求。

### 2. 接口

- 受管 Mod 向会话绑定的 `POST /direct-http-reply` 回报 `{"ticket":"…","status":200}`。事件源以当前步骤、预留及一次性票据核对回包。管理详情通过 `GET /admin/request-diagnostics/:request_id` 读取同次记录。

### 3. 契约

- 已绑定事件源的私有 502 使用 `local_provider_event`，并在 `_tui_policy_evidence.stop_reason` 提供 `refusal`。经同次回包票据确认的 HTTP 200 可以写入整数 `_tui_upstream_http_status`。公开 JSON 错误信封过滤这两个私有字段。
- 根 `status_code=502`。根与尝试阶段为 `transport_error/tui_response_projection`。同一预留的一次尝试记录 `stop_reason=refusal`，模型响应确认计数增加一次。

### 4. 验证和错误矩阵

- 同次票据的实际 HTTP 200 → 尝试 `status_code=200`。
- 票据无效、旧运行件省略状态、状态值类型不符 → 尝试 `status_code=null`。可独立确认拒答时仍保留 `refusal`。
- 真实上游 HTTP 502 → 尝试 `status_code=502`，阶段 `upstream_headers`。提供方正文中同名字段无私有归属。

### 5. 观察示例

- 模型 HTTP 200 后发出零块拒答，网关公开 502，管理端分别读取根的 502、尝试的 200 和 `refusal`。缺少同轮用量时各 token 字段为空。缺少可核验的模型响应头耗时和请求 ID 时两项为空。
- 启用会话封禁后，原主体同会话重试使用既有 `400/session_policy_blocked` 和零新增模型投递。普通空 `end_turn` 通过公开失败的原分支记账，后续同会话问题仍可提交。

### 6. 回归入口

- `verify_tui_installed_direct_stop.py --reason refusal --representation json --empty-refusal-retry`，并将表示切换到 `sse`。逐一核对公开状态、同预留尝试状态、停止原因、空用量、实际投递和后续封禁。
- 响应投影与诊断 Rust 测试覆盖缺失及畸形状态、上游真 502 和没有模型证据的私有 502。

## Scenario: Messages 响应的有界事件观察

### 1. Scope / Trigger

- 修改 `UsageCapture`、响应统计解码、`AttemptTrace`／`SlotGuardBody` 接线或缓冲响应观察时适用；正式用量与独立诊断共用解析和解码实现，各自持有终结责任。
- 只观察响应副本，不改下游原始 frame、状态、编码头、重试或调度；不扩展为响应保活、补 message_stop、TTFT、请求 codec／CCH、stateful 锚点或自动遥测改造。
- V2 受管直发 SSE 可在同轮实际用量到达前交付文本。开场占位的来源由已认领响应提供，诊断、账本和接续流共用这一标识。

### 2. Signatures

- `UsageCapture::configure_codings(&mut self, codings: &[String])`：首块响应前配置既有头解析所得编码；无编码可直接调用 `observe`。
- `UsageCapture::observe(&mut self, bytes: &[u8])`：逐块输入原始响应；`observe_encoded(&mut self, bytes: &[u8], codings: &[String])` 供已有整包缓冲入口一次性配置并 feed。
- `UsageCapture::observation(self, complete: bool) -> MessageObservation` 同步返回诊断摘要；`finish(self, complete: bool)` 生成正式用量并异步记录，不等待数据库。
- `UsageCapture::observe_partial_usage(&mut self, usage: &Value)` 与 `AttemptTrace::tui_partial_usage(&mut self, usage: &Value)` 合并同一已确认模型响应在 JSON 投影失败前旁读的计数，并保留不完整终态。
- `UsageCapture::ignore_opening_usage(&mut self)` 在首块前配置账本观察器。 `AttemptTrace::ignore_opening_usage(&mut self)` 配置诊断持有的观察器。
- 内部 `ResponseBodyDecoder<W: Write>`：`configure(&mut self, &[String])`、`feed(&mut self, &[u8])`、`finish(&mut self)` 均返回 `Result<(), ResponseDecodeError>`；`take_sink(&mut self) -> Option<W>` 一次性移交末端解析状态。
- `ResponseDecodeError::{InvalidData, SamplingLimit}` 映射为既有 `decode_error`／`sampling_limit`；事件／JSON 语法或 usage 字段非法沿用 `invalid_payload`，不新增 HTTP 错误或设置。

### 3. Contracts

- 流首一个 UTF-8 BOM 可跨 chunk；明文首个非空白字符决定 JSON／SSE，前导空白受采样预算限制。JSON 与 SSE 缓冲互斥。
- SSE 识别 LF、CRLF、CR，跨 chunk 的 CRLF 只结束一行；字段名大小写敏感，按首个冒号划分并去掉值首至多一个 ASCII 空格。注释及无 data 的块忽略，同一事件的多 data 用 LF 连接，空行才派发并做一次 JSON 解析。
- EOF 不派发残缺 data，缺 message_stop 仍 partial，不主动补帧。完整未知事件忽略非摘要字段，保留 [DONE] 兼容、既有累计最大值、缓存分项和部分费用语义；未知 token 与真实零值分别为 None 与 Some(0)。
- 直发投影生成开场时在本轮预留标记 `opening_usage_placeholder`。账号事件源可在私有 `200 text/event-stream` 首部 JSON 发布 `{"opening_usage_placeholder": true}`。已绑定的受管发送器核对 `body_source=interactive_cli` 后转为单值私有头 `x-v3-tui-opening-usage-placeholder: 1`。
- 网关核对同次模型响应来源、单值标识和投影成功后，诊断和账本仅跳过 `message_start` 的 `message.usage`。完整事件中随后出现的真实用量继续参与累计，包含真实零值。公开响应维持原帧格式，私有标识只在内部传递。
- JSON 投影前失败时，源在回收前核对同一 direct 步骤的 HTTP 200，并按现有 PID/请求 ID 读取开场用量，私有 502 控制帧可附 `partial_usage`。受管 sender 仅对 `application/json + body_source=interactive_cli` 转递单值 Base64 JSON 头 `x-v3-tui-partial-usage`；Gateway 同样核对状态、JSON 委托和来源后才消费。固定字段为输入/输出/cache 读取/cache 写入及 5m/1h 数值分项，无关扩展被移除。公开错误正文保持原格式。
- 部分用量通过私有扩展分别交给诊断和正式账本，仅为该真实尝试登记一次；缺失计数在诊断保持未知，最终记录为 partial。错误用法是把本地 502 当成未发送或补造完整零费用；正确处理是保留已观察到的模型响应和累计计数。
- `USAGE_BUFFER_LIMIT=1 MiB` 分别约束完整 JSON、单个原始 SSE 行和合并后 data；大行／事件丢弃整个事件至下个空行再同步。字节缓冲容量也封顶，SSE 行与事件合计最多 2 MiB；此值不包含解析树、摘要字符串和 allocator 开销。
- gzip／x-gzip、zlib／raw-deflate、标准 br、zstd 按 Content-Encoding 逆序解码，最多 4 个有效层，identity 不计。支持完整多 gzip member 和多 zstd frame／skippable frame；deflate／br 第二条流作为尾随输入失败。
- 持久递归 Write 下游直接消费每层输出，末端拥有解析状态，不使用整流 Vec sink／自引用回调／后台无界队列。普通 codec 输出块 8 KiB，gzip 库内暂存 32 KiB；HTTP chunk、gzip member、zstd frame 和 flush 均不等于 SSE 事件或请求终点。
- 标准 br 拒绝 large-window 扩展；zstd 在首次输入前设置 WindowLogMax(24)，后续 frame 同样限制 16 MiB 窗口。窗口不是总内存或 CPU 时限；两套观察器各四层最大标准 br 时，codec 工作区按源码约 160 MiB，另有解析等开销。
- deflate 以有限 zlib 头分流兼容普通 zlib／raw 长流；合法 raw 可与 zlib 头冲突，晚期失败不重放整流为 raw，只标 partial／decode_error。此兼容边界不能描述成无条件保留旧整包 fallback。
- 正常结束从外到内校验所有 codec 的真实完成、输入耗尽及 checksum；后续 footer 错误不能因已见 message_stop 而忽略。失败后停止该链观察，保留此前完整事件中的摘要；取走末端后，隐式 Drop 不得再观察、落库或运行失败内层 codec。
- 用量 EOF／确定末帧为 complete，body error／Drop 为不完整；仍由 Option::take 保证一次写入。诊断先同步终结 attempt 再传播根结果，observation_failures 每个失败尝试计一次；TTFT 仍计到响应头。
- 统计不再依赖 stateful 的 16 MiB 压缩副本，但该副本仍用于锚点。首次真实探针、缓存命中及 count_tokens 的费用边界遵守前述窗口费用合同。

### 4. Validation & Error Matrix

| 条件 | 观察结果与转发 |
| --- | --- |
| 多 data／三种换行／跨块 BOM，预算内合法编码链 | 与紧凑明文得到相同 token／模型／完整性，客户端原字节和编码头不变 |
| 常规长度事件组成的长 SSE，decoded 或原始压缩字节 >1 MiB | 不按整流长度丢弃头尾 usage，内存不随事件总数累计 |
| JSON／行／事件超限，或有效编码 >4 层 | sampling_limit／partial；大事件重新同步，不接受残余 data 为新事件 |
| 未知编码、截断、CRC／Adler／已声明 checksum 错误、非法尾随、超窗口 | decode_error／partial，保留已观察摘要，业务响应继续原样转发 |
| deflate zlib 头碰撞／晚期失败 | 保守 partial，不新发上游请求或伪造完整 raw 结果 |
| 缺结束帧／尾空行、body error、下游取消 | 不补事件，不派发残缺 data；已有部分用量仍可折算费用，未知不伪装完整零值 |
| 私有占位标识缺省、值无效或重复，或响应来源为兼容发送器 | 沿既有用量观察规则；真实开场零值与非零值照常记录 |
| 已标识开场后截断，且只有开场占位 | 诊断 token 未观测，账本一条 `partial=true`、`cost_usd=null`，两个窗口各计一次部分请求和未定价请求 |
| EOF／末帧后 Drop／重复终结 | 每次正式调用只记一条用量，根与 attempt 终态不被迟到快照覆盖 |

### 5. Scenarios and Examples

- 正常：流式 gzip 回复总长超过 1 MiB，但每个事件约 2 KiB，头部 input 与尾部 output 均保留；客户端仍收到同一 gzip 字节。
- 边界：完整 JSON 或合并后 data 恰好 1 MiB 可观察，SSE 各行仍须在行上限内；多一字节标 partial。gzip 多 member 和 zstd 多 frame 的每个结尾都要验证。
- 直发样本的模型开场为 37/2，公开读到文本 A 后截断时，以 `api_error` 结束并记录用量未知。相同开场完整交付时，从真实终态记录 37/19 与 `partial=false`。同样完整交付的真实 0/0 保留为已观测零值。单凭公开开场 0/0 判断是否占位会混淆这几组，观察器以已绑定私有标识为准。
- 错误用法：每条 data 行独立解析 JSON、把整个压缩响应塞入 Vec，或看到 message_stop 就跳过 footer。正确处理：一次配置、逐块 feed、空行派发完整事件、传输收口时验证整个 codec 链。

```rust
let mut capture = UsageCapture::observer(&request);
capture.configure_codings(&codings);
for bytes in response_chunks {
    capture.observe(&bytes);
}
let observed = capture.observation(complete);
```

### 6. Tests Required

- `sse_events_follow_all_line_endings_and_merge_multiple_data_fields`、`eof_does_not_dispatch_unterminated_data_or_hide_it_after_message_stop`、`parser_bounds_json_lines_and_combined_events_then_resynchronizes`：真实零、累计 max、BOM／CRLF 跨字节、非法字段、准确边界与事件重新同步。
- `service::response_body_codec::tests`：各种分块的长输出 hash、固定小出口、四层逆序链、多 member／frame、checksum／截断／尾随、首帧及后续超窗、层数／未知编码、deflate 真实头碰撞；错误也可取回摘要。
- `gateway_usage_observes_all_sse_layouts_and_response_codings`、`gateway_usage_long_compressed_responses_keep_head_and_tail`：实际 Gateway＋本地上游＋SQLite／DiagnosticsStore，API／CC、JSON／SSE、两类 >1 MiB 长流，响应逐字节和头匹配，六类 token 与一次计数一致。
- `gateway_usage_response_failures_preserve_bytes_and_partial_semantics`、`gateway_usage_compressed_cancellation_and_body_error_finalize_once`：CRC／截断／未知／大 JSON／缺 message_stop、已收到前缀后的取消与上游读错、partial／费用／诊断终态及原错误传播。
- `diagnostics_buffered_compression_uses_the_same_event_observer`：缓冲入口的多 data／CR-only gzip 与 complete=false，原字节不变、一次 attempt、根终态正确。
- `marked_opening_usage_keeps_unknown_and_real_zero_distinct` 覆盖带标识截断、真实终态零值、真实终态非零和未标识的部分零值。隔离回放核对公开文本及终态、每组单次投递和记账、5h／7d 聚合、私有标识过滤，以及兼容发送器断流 10/1。
- 完整 Rust 回归继续覆盖请求压缩、CCH、keepalive、定价与历史汇总；改动本规则不需要前端构建或新增数据库迁移。

- 投影前部分用量回归：`partial_usage_before_projection_preserves_known_and_unknown_counts`、`numeric_projection_drops_secrets_and_keeps_missing_counts_unknown`、`test_json_failure_keeps_partial_usage_in_private_control_only` 核对未知值、脱敏、私有归属及公开信封；真实双断流用例逐次核对部分用量。

## Common Mistakes

| 反模式 | 风险 | 正确做法 |
|--------|------|----------|
| 只更新 SQLite schema | PostgreSQL 部署启动失败 | SQLite/PG 同步改 |
| 老 settings 没有迁移 | 远程实例仍使用旧行为 | 在 `migrate` 中处理旧 key/value |
| 只迁移组合 setting 的一半 | 服务启动后仍按另一个旧 key 刷回旧行为 | 把旧默认组合一起迁移，并用自定义值测试保护显式回滚 |
| setting 写入后不 reload | UI 显示已保存但热路径不生效 | `update_settings` 后调用对应 reload |
| 前端类型漏字段 | 构建或运行时展示异常 | 同步 `apps/web/src/api.ts` |
| 直接暴露 `access_token` / `refresh_token` | 凭据泄露 | 管理 API 和 UI 做脱敏或必要最小展示 |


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

## Scenario: CC 组装后私有采集

### 1. Scope / Trigger

- 修改原生 `cc_prepared` 完整头/正文采集、私有文件读取和「请求记录 → 详情」时适用。复用固定二进制事件，阶段显示「CC 组装后」。最终 TLS 写出及上游实收属于独立证据。

### 2. Signatures

- 账号固化 `fingerprint_json.native_capture_enabled:bool`，缺字段默认开启，精确false保持关闭，非法类型拒绝；策略由平台`native_capture_policy`统一解释。sender 的 `native_capture_dir:Option<String>`独立缺省None，V3仅对启用采集的原生账号生成`/flows/api/cc-prepared`。布局变更空闲重建，重画像保留选择；页面生命周期与实际TLS能力归平台账号运行时规范所有。
- `native_capture::record(Option<&str>, &NativeSubmission, &Value, Option<&Value>) -> String`（async），末参为同次实际header_policy；输出 disabled/saved/dropped/failed/timeout。受信任私有观察和 `AttemptDiagnostic.capture_status:Option<String>` 保存状态，历史缺字段为 None。诊断沿已有 summary_json 保存，无追加数据库列。
- `native_capture::record_queued(Option<&str>, &NativeSubmission, &Value, Option<&Value>) -> String`同步准入初始快照，返回queued/disabled/dropped；实际文件在后台保存。`record`的250ms等待只用于后台最终收口。
- 私有 `NativeSubmission.log_mode:RequestLogMode` 缺省 info，未知枚举拒绝；只由网关冻结，调用方 headers/body/context 无法覆盖。该字段不进入进程复用 key。Python `read_capture(root,account_id,attempt_id,*,now_ms=None)` 只读验期；`cleanup_captures(...)` 以逐项计数迭代器供独立后台批次消费。
- `GET /admin/request-diagnostics/:request_id/captures/:attempt_id`：管理员鉴权，先从该请求详情验证尝试归属。经 `runtime_bridge::native_capture(i64,&str)` 服务鉴权读取调度器 `GET /internal/v3/native-captures/{account_id}/{attempt_id}`。
- 返回 `{state:"saved",snapshot:{schema_version:1,stage:"cc_prepared",account_id,attempt_id,captured_at_ms,headers:[string,string][],body:string,body_truncated,headers_truncated,original_body_bytes,original_body_sha256}}`；缺失为 `{state:"missing",message}`，过期为 `{state:"expired",message}`，其它后端为 `{state:"unsupported",message}`。响应设置 `Cache-Control: no-store`。

### 3. Contracts

- 从该账号现有二进制事件复制有序头及正文。先收集输入对象字段、`[头名,值]` 数组及出站头中的已知凭据，包含大小写不敏感的敏感头、完整 Authorization 与 Bearer 内容。统一脱敏正文和任意头值中的重复引用，覆盖 JSON 转义表示，采集对象与转发对象独立。
- 仅同次 debug 且账号配置采集目录时保存；info 在克隆前返回 disabled。模式切换保留暖进程，已保存的有效 debug 历史继续按原归属读取。
- 组装正文仅替换秘密并按完整 UTF-8 字符截断，保持其键顺序和空白。普通头名称、值及重复值顺序保留。原始正文长度和 SHA256 单独保存，展示内容脱敏后的摘要不得冒充原始摘要。
- schema1可选追加ingress、header_policy、body_changes及stages。ingress来源gateway_http_ingress，在会话映射前冻结原始逻辑字节的长度/SHA、脱敏有序头与正文；header_policy来源native_header_policy，逐项保存内核实际name/action/reason及观察/保存数量。旧记录缺字段明确显示未采集，不能按当前白名单重建历史。
- body_changes来源observed_diff，对可解析的脱敏入口与组装正文生成JSON Pointer的added/removed/changed项。最多128项、4096节点、深度16、路径2048字节；截断或解析缺失可见。所有正文预览共享2MiB，依次分配给最终TLS、组装和入口；入口最多1MiB。头部策略最多1024项/128KiB，脱敏后再次限长。最终序列化不超过6MiB，Python读取器校验可选字段的类型、动作、计数、时间和共同预算。
- stages分别标记ingress、header_policy、cc_prepared、wire_final的来源、表示和完整性；cc_prepared明确为中间值。旧记录缺独立TLS证据时wire_final保持unavailable。实际PID限定旁路证据使用可选wire_final，source=native_tls_uprobe、representation=http_entity_from_tls_accepted_write；complete/status/reason、可空实体字节及SHA、flushed=null单独核对。采集UUID与业务request_id分别记录，并由同次实际客户端请求头绑定；worker/PID、连接及binding_generation保留实际归属。
- 可选final_header_changes/final_body_changes分别保存组装到TLS的头及JSON Pointer差异，source=observed_diff，items只保存字段名/路径、动作及固定原因，status区分complete/truncated。页面显示两类分析状态；一致提示只用于complete空列表。头名差异最多128项及128KiB，正文差异沿既有预算。
- 连续性或范围未知时实体字节和全量SHA为null；非HTTP_PARTIAL的不完整证据在持久化前清空头和正文预览并标截断。连续部分前缀裁剪末尾未闭合字符串后脱敏。采集器的固定映像、ABI、事件计数及复用边界由cc-runtime-bridge的backend/logging-guidelines.md“Linux x64原生TLS接受边界旁路采集”所有。
- 正常快照保存`<attempt_id>.json`，发送前拒绝入站保存`<attempt_id>.rejected.json`；目录0700、文件0600，原子重命名发布。取消份数限制，每账号共同容量1GiB（1073741824字节），正文2MiB、请求头128KiB。容量不足优先按时间回收正常快照；正常写入不能删除拒绝证据，拒绝证据占满容量时放弃正常副本。新拒绝写入可在回收正常快照后轮转最旧拒绝证据，不能突破总量。后台仍按七天期限清理，两类文件都沿原账号/UUID归属核验，兼容历史拒绝的普通文件名。
- 有界阻塞线程写入最多2个许可，同进程串行轮转。初始快照即时返回queued，CAPTURE_PENDING表示最终证据后台待收口；CAPTURE_PREPARING表示本次到达时的探针准备缺口。后台record最多等待250ms，timeout后继续持有许可。固定原因及作业标识进入安全日志。按同请求原子合并，已有完整TLS证据优先于迟到初始或缺证写入。失败或丢弃只改变采集状态，保持模型单次提交语义。
- 调度器按网关账号找到唯一未删除账号环境，逐级无链接目录 FD 固定路径，校验标准 UUID、普通文件、6 MiB 读取上限及文件内账号/尝试/阶段归属。`captured_at_ms` 为正整数 UTC 毫秒，超过当前时间五分钟视为异常；严格早于七天边界返回410，管理桥映射为 expired。查询保持环境休眠状态。管理桥也限制 6 MiB 并核对归属。
- AccountRuntime 在启动及每小时使用独立清理线程，按持久环境32条分页、每批最多512步及2秒预算继续游标，覆盖停止/休眠环境。只处理 `flows/api/cc-prepared` 下标准 UUID 普通 JSON；复核账号/阶段/时间及删除前文件身份，保留临时文件、链接、损坏、未来异常及错归属记录。停止前核对取消标记，故障只记受控 scanned/deleted/failed 计数；租约续期资源独立。Rust 容量轮转容忍后台已删除旧文件的 NotFound。
- 界面通过既有管理 API client 读取，在 Dialog 中展示根时间/账号/最终结果/尝试数、实际尝试及按需快照。阶段、截断、缺失和失败状态分别显示；所有头及正文以转义文本展示。列表/详情分别持有取消与代次，关闭/换请求/离开组件作废旧详情，保留列表筛选、分页及焦点返回。
- queued或后台待收口快照每500ms只读重试，最多6轮；关闭或换尝试后停止调度，迟到结果先核对代次。页面提供入口、组装及最终TLS原文切换，TLS接受与网络刷出分开显示。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 显式关闭或info / 历史缺状态 | disabled / 状态缺失，保持历史摘要；不以disabled区分日志级别与账号选择 |
| 未鉴权 / 尝试属于其他请求 | 401 / 404 |
| 文件轮转、未产生或缺失 | missing，显示缺失原因 |
| 保存许可已满 / I/O 失败 / 250 ms 超时 | dropped / failed / timeout，独立于模型状态 |
| 正文或头超限 | 保留前缀并分别标记截断，原始长度及摘要保持 |
| 非唯一绑定、链接、超限文件、错归属或坏 JSON | 读取明确失败，保持环境状态 |
| 入站凭据被白名单删除后在正文或扩展头重复出现 | 仍脱敏已注册的凭据 |
| TLS事件缺口/同连接额外请求字节 | EVENT_SEQUENCE或EVENT_LOSS/HTTP_EXTRA_BYTES；清空不安全原文，空范围及SHA |
| 最终差异status=truncated且items=[] | 展示已截断，保持分析缺口可见 |
| 超期快照 / 未来超过五分钟 / 关闭或切换详情 | expired / 受控读取失败 / 取消并忽略迟到响应 |

### 5. Scenarios and Examples

- 正常：原生账号默认开启，debug请求的管理员详情显示 CC 组装后的多值头与正文，Authorization 为 `[REDACTED]`。
- 边界：正文超过 2 MiB 时显示截断；saved 记录轮转后显示文件缺失；timeout 的落盘结果通过详情读取核对。
- 错误用法：只从过滤后的出站 Authorization 注册秘密，遗漏入站客户端密钥在消息正文中的重复引用。正确处理：先注册原始头数组的凭据值，再对头和正文统一脱敏。
- 错误用法：把组装快照重标为最终 TLS。正确处理：固定 stage=cc_prepared，保留独立来源。
- 基础：旧schema1只有原组装字段仍可读，三块新增明细显示历史缺失。错误用法：把缺失header_policy的空数组当完整删除清单。正确处理：保持unavailable及发生时来源。
- 边界：debug旧作业后台收口期间同连接开始info请求，只保存旧实体边界内证据。错误用法：把合法JSON但丢过中间事件的预览当作安全文本。正确处理：保留固定缺口原因并清空原文，避免整串替换遗漏凭据片段。
- 边界：切换 info 后仍可读取七天内旧 debug 快照；本地拒绝且尝试数0时，弹窗仍显示根结果。错误用法是按当前模式隐藏所有历史内容，或清理时调用 ensure 唤醒环境。正确处理是按历史尝试归属读取，并只遍历持久日志目录。

### 6. Tests Required

- `incoming_header_credentials_are_redacted_across_persisted_content`：落盘全文没有客户端 Authorization/Cookie/API Key 和上游 bearer，普通多值头与正文顺序保持，原始转发对象保持。
- `snapshot_preserves_duplicate_headers_and_masks_credentials_before_clipping`、`retention_is_bounded_and_storage_failure_is_visible`及`normal_snapshots_cannot_evict_rejected_ingress`：UTF-8边界、原始摘要、超过50份保留、1GiB共同预算、拒绝证据优先、权限、关闭及失败状态；Python覆盖新文件名读取、错账号、链接、七天边界和实际清理。
- Python `test_native_capture.py`：只读、错账号、UUID、链接、缺失和超限；账号运行时冻结开关；管理路由鉴权和跨请求尝试拒绝。
- `native_real_gateway`：独立模拟 TLS 核对实际账号凭据、输入客户端密钥重复出现、快照及管理读取链脱敏、请求一次提交；完整 `cargo test --locked`、包级格式检查与前端构建。
- `services/runtime/scripts/testing/cc2api-native.ts`通过实际Python read_capture读取Rust落盘；`verify_native_diagnostics_cpu.py`覆盖三块诊断、动作筛选、历史兼容、HTML安全文本及390像素。
- `info_short_circuits_before_creating_capture_files` 与 `native_real_gateway`：默认 info、未知私有模式拒绝、排队后模式切换仍零完整落盘、debug 脱敏及暖 PID 复用。Python覆盖七天边界、过期只读、未来/错账号/链接/替换/停止保护、启动无流量与512步游标/故障恢复。浏览器覆盖弹窗即开、关闭/卸载/快速切换、焦点、长正文、筛选分页、模式失败恢复和无尝试根摘要。
- `tls_discontinuous_previews_are_withheld_before_persistence`、`tls_final_is_redacted_bounded_and_monotonic`、`tls_partial_and_shared_budget_preserve_unknown_ranges`：真实私有文件排除凭据片段、单调合并、null范围与共享预算。原生槽位测试覆盖慢启动、取消及运行时关闭。Python核验wire_final可选字段、空范围及历史兼容；浏览器覆盖最终变化的完整空/截断空/截断非空列表、390像素及后台重读归属。


## V2 网关入口和头部处理

### 1. 适用范围

V2 直发请求的管理员诊断沿用调试日志和账号内容采集设置。该路径从网关取得入站预览及头部处理决策。

### 2. 接口

鉴权 prepare 携带 `x-v3-tui-ingress-capture: 1`。发送器冻结本轮支持的采集模式。有既有提交证据时沿用其协议；仅有入口证据时消费原 send 信封，在工作区绑定结束时立即为本次尝试排入后台写入。写入许可随写任务释放，等待模型首帧期间不占用该许可。入口入队的私有应答标记为 `x-v3-tui-capture: ingress_queued`。

### 3. 数据合同

管理员按原有账号和尝试 ID 读取 `stage=tui_ingress`。正文及头部预览在 `ingress`；头部决策来源为 `gateway_header_policy`。阶段依次为 `ingress`、`header_policy`、`wire_final`，末阶段状态为 `unsupported`。该记录不携带出站字节。入口正文在裁剪前按 JSON 字段边界遮蔽整个敏感值，敏感容器内的字符串叶值按既有凭据规则用于遮蔽其他位置的副本。原字节摘要基于未脱敏实体。

### 4. 校验与错误

普通日志模式返回摘要，账号关闭时显示已关闭。读取器拒绝归属不符、阶段次序或来源错误、伪造出站证据及超预算的记录。旧端未协商新标记时沿其原有能力运行。

### 5. 示例

入站协议字段按实际选择结果显示保留、运行时处理、提取上下文或删除，并提供原因。某个调用方字段被删除仅描述网关行为。管理员可在「原始数据」筛选动作；最终 TLS 写出显示「不支持」。历史 TLS 阶段使用持久化的状态；缺少写出样本时显示「未采集」，完整写出仍显示「完整」。

### 6. 验证

`verify_tui_installed_direct_stock.py --case default-opus --debug-capture` 在断网夹具核对两笔实际尝试；`test_native_capture.py` 验证归属和伪造阶段；`verify_request_detail_design.py` 验证动作筛选、默认页签、TLS 状态及历史详情。

## V2 发送器最终写出

### 1. 适用范围

管理员开启调试且账号允许内容采集时，受管 V2 的详情页能读取这一次模型 POST 已被上游 TLS 接受的 HTTP/1.1 明文。有序请求头、正文预览、完整摘要和发送尝试归属可以分别核对。

### 2. 接口

Gateway 与发送器在已鉴权的 prepare 和 send 上协商 `x-v3-tui-final-capture: 1`。发送器按已提交预留的账号绑定和尝试 UUID 一次性取走观察作业。文件凭据的私有控制帧在观察范围之外。

`TuiReservation::observe_ingress` 向 `TuiCaptureInput::encode` 提供网关实际采用的归属头名称。`header_policy` 复用已有的动作、原因和数量结构。受管组装声明只走已认证的账号内控制请求。

### 3. 数据合同

- 受管提交阶段为 `request_to_account_sender`。最终写出的 `source=tui_sender_tls`、`representation=http_entity_from_tls_accepted_write` 和 `request_id` 必须同时匹配。HTTP 和正文的计数与 SHA-256 针对完整原始字节。预览沿账号快照共享的 2 MiB 预算脱敏裁剪。
- 普通写和向量写只复制本次成功接受的前缀。发送线程尝试向有界队列入队，后台解析、计算摘要、脱敏并保存。受管模型沿用原 TLS 配置和连接池，`flushed` 保持空值。
- 显式本地提供方使用 `http_request_written_to_loopback_provider`。向旧控制端写入时保留其接受的 `http_request_to_local_provider`，在同一阶段用可选 `submission_format` 保留真实提交去向。历史记录缺少该字段时显示通用「提交快照」。两个提交阶段均可读取，最终 TLS 按实际证据呈现。

- 请求详情使用 V1 的动作筛选、统计和徽标，逐字段列出入口、提交及最终 TLS。动作以实际选项、提取的上下文、受管组装及发送器决策为依据。旧记录只有阶段预览时显示「逐字段处理原因未记录」。

### 4. 异常

| 情况 | 管理员看到的结果 |
| --- | --- |
| 阶段缺失或头预览截断，指定字段未被记录 | 该阶段显示「未知」；完整列表中缺少的字段显示「未出现」 |
| 写入前 TLS 失败 | `REQUEST_NOT_OBSERVED`，无完整摘要 |
| 短写后提前终止，或后台队列丢失副本 | `HTTP_PARTIAL` 或 `EVENT_LOSS`，不完整证据清空正文与完整摘要 |
| 完整写出后上游返回 429，或者调用方先断开 | 按原尝试保留完整写出，独立记录业务结果 |
| 受信账号端报告 503 `oauth_file_before_model` | 已排队尝试变为 `not_submitted`，详情显示模型提交前结束 |

### 5. 场景

同一个账号以文件凭据或旧令牌发起请求，均使用各自预留的实际模型写出。下一次复用连接时重新绑定观察。关闭采集后该次模型请求按原通道发送。

子请求实际采用 `x-claude-code-agent-id` 时显示「提取上下文」。会话头按本轮会话选择优先级记录。普通代理头若被网关丢弃，显示「删除」。同名出站身份头由组装器生成时，记录其运行时来源。

### 6. 验证

`deploy/flower2api/verify_tui_final_tls.py` 使用真实网关、发送器、合成账号、回环 HTTPS、私有读取器与浏览器，核对两种凭据、开关、ClientHello、HTTP 摘要、连接复用、并发、取消、证书失败、上游 429 和大正文。Rust 的 `tui_wire` 用例覆盖分段、队列拥塞和不完整实体。编排的 `test_native_capture` 覆盖新旧格式及归属。

`tui_capture_records_only_consumed_context_headers` 覆盖相同入站字段被采用与被跳过的两条路径。`verify_request_detail_design.py` 验证新旧快照、动作筛选、三阶段状态和三个屏宽。

## Scenario: V2 Messages 协议头

### 1. 适用范围

V2 的 `POST /v1/messages` 调用方协议头与 V1 `services/runtime/src/control/header-policy.ts` 保持同一组九个名称。账号身份与 SDK 运行时头由已绑定的发送链组装。

### 2. 接口

- 网关在私有 prepare 提出 `x-v3-tui-model-header-policy: 1`。发送器同时收到已鉴权 Unix 源的 `model_headers_protocol: 1` 和 `model_header_policy_protocol: 1` 时才确认，并写入整数 `model_header_policy: 1`。
- 入口筛选后缺少 `Accept` 时，网关在私有 prepare 设置 `x-v3-tui-model-accept-omitted: 1`。发送器据此从模型选项移除内部 HTTP 客户端补入的 `Accept`，让 SDK 选择出站值。客户端显式传入的 `Accept: */*` 仍按流式请求的覆盖规则处理。
- `model_headers_len` 沿用独立 JSON 对象段，长度上限为 `BODY_LIMIT`。字段值为 HTTP 字节的 Latin-1 表示。未协商时，支持 `model_headers_protocol` 的旧组合沿用 ASCII 版本与 beta 两字段转送。

### 3. 数据合同

- 允许 `anthropic-version`、`anthropic-beta`、`accept`、`accept-language`、`cache-control`、`anthropic-dangerous-direct-browser-access`、`x-claude-code-prev-tool-durations`、`x-claude-code-compaction`、`x-claude-code-context-compacted`。跳过 `Connection` 点名的字段。多行 beta 按顺序以逗号合并，三个 HTTP 列表字段以逗号加空格合并。
- 账号源从本轮已认证的 CLI 模型回调取得 SDK 默认头和 `x-stainless-*`。已准入的调用方值覆盖同名非版本、非 beta 默认头。`Accept` 仅在公开 `stream: true` 时允许覆盖。公开非流式转上游 SSE 时使用 SDK 的 `Accept`，SDK 省略该头时由发送器补 `text/event-stream`，受管请求详情将该出站头标为运行时生成。
- 普通 API 选项通过本轮 SDK beta 子集校验后使用 SDK 的能力声明。原生输入或含 `system` 角色消息的输入保留非空调用方 beta。受管发送器在缺少 OAuth beta 时追加该声明。

### 4. 异常

| 条件 | 行为 |
| --- | --- |
| 单值协议头重复 | 网关返回 400 `duplicate_header` |
| 声明的 `anthropic-version` 与支持版本不符 | 返回 422 `unsupported_parameter` |
| 普通 API 请求的 beta 超出该轮原生 SDK 能力 | 在认领模型回调之前返回 422 `unsupported_parameter` |
| 私有选项出现额外名称、不可发送的字节或未知策略编号 | 账号源拒绝该次预留 |

### 5. 场景

调用方设置 `anthropic-dangerous-direct-browser-access: false` 时，协商成功后的出站使用该值。调用方提供的 `x-stainless-os` 由网关丢弃，最终 SDK 字段取自本轮回调。网关已升级且账号组件尚未升级时，新网关仍先校验入口协议头，账号侧按旧握手处理。

调用方传入 `Accept: application/json;q=0.9`，本轮 SDK 使用 `Accept: application/json`。公开流式请求出站保留 `q=0.9`。公开非流式请求出站使用 SDK 的 `application/json`，正文仍向模型请求 SSE。

### 6. 验证

`tui_model_header_policy_matches_v1_field_and_value_rules` 覆盖多值、`Connection`、合法扩展字节和错误码。`negotiated_model_headers_follow_intact_body_only` 核对长选项段与正文的独立性。账号侧 `test_tui_session.py` 核对 SDK 头来源、显式或隐式非流式的 `Accept` 选择与无效 beta 零模型投递。`verify_tui_final_tls.py` 核对流式透传、非流式转 SSE 的头和正文、对应的请求详情标记、旧协议兼容和无效版本零模型投递。

## Scenario: 原生额外空闲进程回收时间热配置

### 1. Scope / Trigger

- 系统设置、原生后台巡检及280/293共享账号池的额外空闲进程回收共同遵守本合同。

### 2. Signatures

- `native_idle_timeout_secs`：管理API及settings表使用字符串，默认`"120"`，范围30–3600秒整数。
- `GatewayService::reload_native_idle_timeout()`补缺省并热加载；`SettingsStore::ensure_native_idle_timeout()`使用双库通用`INSERT ... ON CONFLICT (key) DO NOTHING`，保留已保存值及冻结迁移合同。
- `POST /internal/native/idle-policy`私有DTO为`NativeIdlePolicy { account_id:i64, environment_id:String, generation:u64, idle_timeout_secs:u64 }`，拒绝额外字段。成功返回`{ok:true,idle_timeout_secs:<值>}`。
- `PreparedTransport::sync_native_idle_timeout(seconds)`按运行绑定同步；`NativePool::set_idle_timeout(seconds)`更新本账号各版本回收计时器。

### 3. Contracts

- 启动在后台预热之前补齐缺失值；非法存量值回退120。GET返回Gateway当前有效值。PUT在任何写入前校验，本次所有设置沿原事务保存，然后热加载。
- 设置位于“预热与拦截 → V1 原生进程回收”，数字编辑及提交统一规整为字符串。分类切换保留草稿，撤销恢复已保存值。
- 后台巡检沿原20秒扫描、128项队列、并行2及维护/重试边界同步已运行账号。策略只影响额外空闲进程；账号整体保留最近使用的一个基础暖进程，执行映像缓存继续保留，业务、准备身份及池代次保持。
- 策略使用独立管理POST；主动`inspect`及readiness保持只读。同步失败仅记录受控告警并在后续巡检重试；旧sender返回404时保留原能力，并继续状态检查。
- sender必须先校验服务凭据、当前native布局和账号/环境/代次精确绑定，再应用范围内策略。HTTP请求正文及上游协议不携带该管理配置。
- 各版本的`watch::Sender<Duration>`更新会唤醒旧计时器；从原`idle_since`重新计算截止。新建版本池继承当前值。等待仅持有弱引用，池的存活仍由原所有者决定。回收仅遍历idle集合，活动进程继续原归属。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 缺失 / 非法存量值 | 补齐120 / 有效值回退120 |
| PUT空值、负数、小数、范围外值 | 400，本次其它设置一起保持原值 |
| 私有凭据错误 / 账号、环境或代次不符 | 401 / 503，策略保持原值 |
| 旧sender缺同步接口 / 当前同步故障 | 兼容404 / 后续后台巡检重试 |
| 缩短 / 延长期限 | 唤醒旧等待并按原空闲起点重算 |

### 5. Scenarios and Examples

- 正常：默认120秒，60秒龄的两个空闲进程继续保留；121秒龄回收到一个。改为30秒后，原计时器被唤醒并回收已超期的额外进程。
- 边界：改为300秒时121秒龄进程继续保留；同账号280/293同步同一值，新版本池继承该值，活动进程和映像缓存继续存活。
- 错误用法：把空闲秒数加入完整启动身份导致暖进程换代，或让页面readiness读取附带策略写入。正确处理：独立受鉴权管理接口同步运行策略，保持身份与只读入口原语义。

### 6. Tests Required

- `native_idle_settings_default_reload_and_atomic_validation`：默认补齐、合法值热加载及保存保留、非法值原子拒绝、存量损坏回退。
- `native_idle_policy_requires_authentication_and_exact_binding`：真实HTTP同步、错误凭据/账号/代次/范围拒绝及旧接口404兼容。
- `default_idle_reaper_keeps_spare_until_two_minutes`：真实子进程、默认阈值、缩短唤醒、延长保留、忙进程存活、一个基础暖进程、映像引用及原池身份保持。
- `idle_policy_updates_all_versions_without_replacing_pool_identity`：已有及后建版本继承更新，保持零进程启动。
- 浏览器基于真实构建产物核对1440/390px的120默认、跨分类草稿、范围拒绝、字符串保存、回读、撤销及页面宽度；沿既有全量Rust与前端构建验证。

## Scenario: 入口过滤禁用的客户端工具

### 1. Scope / Trigger

- 新版 Claude Code 会在约八成请求里带上 claude.ai 专用的 `Artifact`、`ArtifactComments`、`ArtifactData`、`DesignSync`，四个定义合计约 53 KB（`Artifact` 单个约 24 KB），说明里含面向 Claude 的自动发布指令；同系列还有 `ArtifactCheck`。CC V1/V2 与 AGY V1/V2 都没有按工具名过滤，转给 Gemini 时还会成为可调用的函数声明。
- CC V2 sender 里的官方 CLI 2.1.293 自己也带这一组工具：Artifact 系列默认开启（`enableArtifact`，环境变量 `CLAUDE_CODE_DISABLE_ARTIFACT`），DesignSync 由 claude.ai 登录和组织策略 `allow_design_sync` 决定、没有独立开关。sender 持有账号 OAuth，这份必须在 CLI 侧关闭。

### 2. Signatures

- 设置键 `blocked_client_tools`（`BLOCKED_CLIENT_TOOLS_KEY`），字符串，逗号或换行分隔；`DEFAULT_BLOCKED_CLIENT_TOOLS = "Artifact,ArtifactComments,ArtifactData,ArtifactCheck,DesignSync"`。不新增迁移：缺行按默认值读取，GET 用 `or_insert` 展示默认值，保存空串即关闭过滤。
- `GatewayService::reload_blocked_client_tools()`（启动与 PUT 后热加载）；`filter_messages_ingress(&mut Value, Bytes) -> Result<Result<Bytes, Response>, AppError>`；`remove_blocked_client_tools(&mut Value, &[String]) -> Result<bool, String>`；`parse_client_tool_names(&str) -> Vec<String>`；路由校验 `validate_client_tool_names(&str)`。
- CC V2：`images/account/tui_session.py` 的 `SENDER_BLOCKED_TOOLS = ("Artifact", "ArtifactComments", "ArtifactData", "ArtifactCheck", "DesignSync")`，写入启动参数 `--settings` 的 `{"enableArtifact": false, "permissions": {"deny": [...]}, "hooks": ...}`。

### 3. Contracts

- `POST /v1/messages` 在解码、解析之后、分流到 AGY（`gemini-*`）或 CC V1/V2 之前统一过滤；命中时按 `preserve_order` 重新序列化，后续 `body_map` 与 `body_bytes` 都是过滤后的版本，未命中时保留原字节。客户端工具只在这里过滤一次，sender 与监督器不按网关设置重复过滤。入站诊断仍记录客户端原始正文。
- CC V2 CLI 自带的同名工具与网关设置无关，固定关闭：flagSettings 层的 `enableArtifact:false` 优先于其它设置来源，整名 `permissions.deny` 把工具移出 CLI 的模型清单。原有 `--tools ""` 与全量 PreToolUse 拒绝保持不变。客户端工具经 `mcp__` 前缀或直发正文 `tools` 提供，不受拒绝规则影响；直发许可仍逐项比对 CLI 实际 `tools` 与网关下发清单。AGY CLI 没有这组工具，CC V1 不启动 CLI。
- `count_tokens` 在规整正文后同样过滤，计数与实际生成看到同一组工具。
- 只按 `tools[].name` 完整、区分大小写匹配；MCP 前缀名（如 `mcp__x__Artifact`）和供应商工具不受影响。过滤后数组可以为空，保留 `tools: []`。
- `tool_choice={type:"tool",name:<禁用工具>}` 本地返回 400 `invalid_request_error`（“工具 X 已被管理员禁用”），不选账号、不发上游。
- 设置页位于“模型与缓存 → 模型兼容 → 过滤的客户端工具”，前端与网关使用同一字符集校验：`[A-Za-z0-9._:-]`，单项不超过 128 字符。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 缺省或从未保存 | 过滤默认五项 |
| 保存空串 | 关闭过滤，原样转发 |
| 含空格、`/` 等非法字符或单项超过 128 字符 | PUT 400，本次全部设置不写入 |
| `tool_choice` 点名禁用工具 | 本地 400，上游请求数为 0 |
| 设置清空或放行某个工具 | 只影响客户端工具；CC V2 CLI 自带的五项仍关闭 |
| 会话中途开启或修改设置 | 工具清单变化一次：AGY V2 热进程按工具定义不同换进程或分叉，CC V2 的原工具回执按正文摘要失配走既有恢复 |

### 5. Scenarios and Examples

- 正常：客户端带 `Read`、`Artifact`、`DesignSync`、`mcp__x__Artifact`，上游只收到 `Read` 与 `mcp__x__Artifact`。
- 边界：没有命中时正文字节与客户端一致，不额外重新序列化。
- 错误用法：在 AGY 的函数声明转换或 CC V2 发送器里各自按网关设置过滤客户端工具，四条路径规则不一致。正确处理：客户端工具只在网关入口过滤一次；CC V2 只用启动设置关闭 CLI 自带的那一份。
- 错误用法：只靠 `--tools ""` 或 PreToolUse 拒绝。正确处理：同时用官方 `enableArtifact` 与 `permissions.deny` 两个配置项；本机 2.1.293 实测整名拒绝会去掉对应工具，未知工具名不会让设置失效。

### 6. Tests Required

- `blocked_client_tool_names_match_exactly`：解析去重、精确匹配、`tool_choice` 拒绝和空列表不处理。
- `blocked_client_tools_are_removed_before_forwarding`：生成入口重新序列化与原字节保留、count_tokens 上游正文、生成与计数两条入口的本地 400、清空设置后原样转发。
- `blocked_client_tools_setting_validates_and_hot_reloads`：GET 默认值、非法值原子拒绝、保存与清空后的热加载和回读。
- `images/account/test_tui_startup.py::test_cli_settings_disable_builtin_claude_ai_tools`：启动参数 `--settings` 含 `enableArtifact:false` 与五项拒绝规则，原 PreToolUse 拒绝钩子和 `--tools ""` 不变。

## Scenario: AGY多平台请求记录与受控阶段采集

### 1. Scope / Trigger

修改Gemini诊断观察、请求记录查询、工具晚收口、AGY阶段快照及筛选迁移时适用。复用现有DiagnosticsStore、管理接口和四页签详情；CC UsageCapture及费用表继续沿原合同。

本节同时约定 AGY V2 通过 TUI 返回正文或工具调用时，请求记录如何呈现本轮完成状态。

### 2. Signatures

- `RequestDiagnostic.context`与`AttemptDiagnostic.context`为可缺省的`DiagnosticContext`。根冻结`platform/entry_protocol/requested_model`；尝试记录`kernel/kernel_version/source_sha256/submitted_model/response_model_version`、凭据/环境/worker代次及原生会话。
- `GET /admin/request-diagnostics`追加`platform/entry_protocol/kernel_version/requested_model/actual_model`；与原account_id、时间、结果及关联ID组合。`platform=claude_code|antigravity|history_unknown`，协议为`anthropic_messages|gemini|history_unknown`；模型及版本为最多128字节的安全标识。
- V2 尝试的 `context.kernel_version` 来自该预留实际发送模型请求的 CLI 工作进程。旧回执跟随原工作进程的版本；历史尝试缺少证据时版本留空。
- `gateway.request-records.6`由`request_records_schema.rs`定义：根表追加可空TEXT列`platform/entry_protocol/requested_model`，尝试表追加`platform/kernel_version/actual_model`及对应查询索引。步骤1—5保持原摘要，发布精确源码映射同步。
- `RequestDiagnostic.context.replay_of_request_id`为可缺省字符串，关联已受理工具续轮的 HTTP 根 UUID。
- `AgyAttemptTrace::tool_finalized(status)`只更新工具结果；`finalized(status)`仅由已核对的`job_finalized`调用，限定更新`control_state/control_observed_at`。
- AGY V2 `AttemptDiagnostic.context.agy_tui_timing` 按本次尝试记录可选的 `worker_acquired_ms`、`prompt_write_ms`、`tool_results_delivered_ms`、`public_output_ms`、`late_output_ms` 和 `recovery_attempts`。请求详情在处理链路展示这些时间点和私有响应头、首次有效输出。
- `GET /admin/request-diagnostics/:request_id` 中的尝试可带 `context.agy_tui_diagnostic`。原生侧计时字段为 `prompt_written_ms`、`pty_output_after_write_ms`、`cli_input_ms`、`native_model_step_ms`、`native_output_ms`，均为可选非负整毫秒。另有可选的非负整数字节数 `pty_pending_input_bytes`、固定 Linux 进程状态 `cli_process_state`、`error_code` 和 `provider_http_status`。
- AGY 根 `context.agy_session_source` 可为解析器选中的固定头名、`metadata.user_id` 或 `derived`。请求详情概览展示来源。发送前已核验拒绝并转分叉时，`context.input_rejection_reason` 只跟随原尝试，原尝试的 `native_model_calls=0`。
- AGY 尝试的 `context.system_prompt_policy` 增加三个可选布尔值。`client_extensions_configured` 表示准入账号的选择。`client_extensions_present` 仅在第四档生效时记录网关是否组装了消息级提醒。`client_extension_checkpoint` 仅在受信回执确认登记时记为 `true`。实际系统段按该回执的 `source` 展示。摘要只保存受控元数据。
- 列表支持 `outcome=completed`。列表与详情中的根请求及末次尝试可返回 `outcome: "completed"`。
- 管理采集沿`GET /admin/request-diagnostics/:request_id/captures/:attempt_id`。受信内部读取为`GET /internal/v3/native-captures/:account_id/:attempt_id?platform=antigravity`；独立入站发布为`POST /internal/v3/agy-ingress/:account_id/:attempt_id`，正文精确包含`environment_generation:StrictInt`与`ingress:dict`。

### 3. Contracts

- 每个已鉴权生成HTTP建立一根；HTTP根UUID与实际提交attempt UUID独立。在真实私有发送边界计尝试；准备拒绝为零，传输未知保持未知。认证恢复沿一根创建独立尝试，标记oauth_recovery并保留每代凭据和同HTTP策略。
- 平台按实际入口冻结。AGY 调用 Claude 模型仍为 antigravity，内核版本取原尝试的受信身份。已退役的 1.5.9 历史记录继续按原版本展示。历史 context 缺失保持未知。五类筛选在 SQL 中执行，`history_unknown` 覆盖缺失事实。`counts` 只移除结果维度，保留其余条件及服务端分页。
- 工具下一HTTP从已验证ToolTurn取得前驱根与attempt。工具状态与物理控制终态分别观察；工具已完成后控制仍可未知或失败。提前原生error/cancelled只终结所观测的模型尝试。仅实际job_finalized登记控制收口；重复回执保持首次状态和时刻。限定补写保持原HTTP结果、起止时间和尝试数。
- 对 V2 TUI 的流式响应，管理查询按同一请求末次尝试的可见正文或工具调用、原生完成事件和作业完成回执判断本轮完成。缺少模型停止原因时，管理端显示「已完成」，详情显示「模型停止原因 · 未上报」。筛选、分页与异常计数使用同一分类。原模型帧、用量及持久化的原始结果保留各自来源。
- 工具回填重读保留自身 HTTP 根和状态，记录原账号及 `replay_of_request_id`。成功重读标记 `cache_hit`，已发 SSE 响应头后读到错误终态标记 `incomplete`。重读根的尝试数为 0，源用量归原发送。响应帧在网关内存随原截止回收，诊断不保存额外的响应副本。
- 源用量来自Gemini usageMetadata，输入/输出/缓存读取/思考/总量分别保留，累计字段取最大值。缺省为未知，真实零保持零。原始用量最多32字段、每数组32项及4096字节，字符串扩展被移除；缺失必要计数、畸形或截断标记不完整。源模型版本使用安全标识。私有响应头耗时标记agy_account_sender来源；首次有效输出另计。
- AGY 请求用量短窗和长窗的空 token 聚合经文本类型传递，读取时还原为未知。`0` 保留为真实计数。请求数、已知累计用量和缺用量请求数各自统计。
- 摘要仅存显式元数据、受控状态及账号域工具散列；正文和工具参数留在权限控制的内容视图。模式在HTTP入口冻结，debug与账号目录共同决定采集；同HTTP恢复复用原策略。诊断队列及采集故障只形成缺口，保持原业务提交、重试、字节及许可语义。
- AGY V2 的阶段时间由已核对尝试、环境、修订及凭据代次的私有回执填充。登记前拒绝可在同一受信回执携带 `capture_status`。`queued` 配合 Debug 脱敏完整正文策略时，管理端使用根请求关联查询拒绝入口。可信凭据修正前的拒绝归原尝试，实际重发使用独立尝试。
- AGY V2 的 `agy_tui_diagnostic` 可选保存原生侧写完提示、核对输入、观察模型步骤和首次有效输出的单调耗时，以及受控错误码和有证据的上游 HTTP 状态。失败或收尾回执按原尝试、账号、环境、凭据代次和适配修订核验。晚到摘要沿尝试限定字段补写，保留公开状态及原生控制终态。
- `agy_tui_diagnostic.checkpoint_resume` 只接受 `upgrade`、`parked_tool`、`upgrade_tool`。来自原生对话副本通过加载核验后的写前回调，表示本机采纳的恢复路径。历史缺省时隐藏。实际缓存量单独读取模型账本。
- 请求链路按尝试显示 `agy_tui_diagnostic`。仅 `history_seed_ms` 为非负整数时接纳 `history_seed_reason` 的 `mcp_upgrade|parked_tool|history_fork|auxiliary|stop_history|external_history`。只有已完成且 `history_closed.request_id` 匹配的作业才记录 `tool_park_reason=requested|hot_wait`。新增完成的原生 `CHECKPOINT` 报告 `checkpoint_step`。历史缺省隐藏，真实零值保留。
- 原生工具失配的诊断子原因使用固定 `native_tool_*` 码，记录结构、声明、计划、会话、进度、轨迹、绑定或调用方信箱缺失。已核验的上游状态随受信失败事件投影，取本次日志游标之后的错误。诊断保留规范状态和受控分类。
- `pty_output_after_write_ms` 是从本次原生尝试开始，到完整写入后首次读到终端字节的单调耗时。终端字节可能包含重绘。`pty_pending_input_bytes` 和 `cli_process_state` 是写完后仍无本轮输入确认的取消或到期轮在清理前的可选采样。状态只接受 `R`、`S`、`D`、`T`、`t`、`Z`、`X`、`I`。请求链路按字段存在展示，零字节保留。采样在普通日志模式同样可用。
- `agy_tui_timing.public_output_ms` 从网关本次发送尝试计量，取首个有效帧进入本次公开响应通道的时刻。重读缓存、控制帧、用量帧和未进入公开通道的结果各自保持原有语义。原厂出站证据和上游首包耗时分别显示。可信的上游 HTTP 回执可确认模型出站，上游首包耗时仍缺省。
- 已收到本轮受信失败摘要时，网关可先向调用方交付业务错误，再在原私有响应流内限时等候物理收口。统计依据为各自的公开响应和同作业认证回执。
- 快照来源分别为gateway_http_ingress/http_logical_bytes、decoded_gemini_input和cortex_submission/native_cascade_prompt_sections。原始HTTP长度/摘要在脱敏前计算；显示副本脱敏重复秘密。入口保留既有captured_at_ms；入站旁路缺失显示unavailable。最终TLS线字节沿未采集状态，不以Cortex提交替代。
- 私有快照位于固定账号环境的flows/api/agy-prepared/snapshots及ingress/snapshots；读取先核对持久请求/尝试/平台，再核对唯一AGY环境和文件归属。服务Bearer、代次、标准UUID、目录FD、NOFOLLOW、单硬链接、0600文件、白名单和七天期限共同保护。读取保持环境休眠，管理响应no-store。
- 正文预览共享2MiB，头128KiB，单快照6MiB；每账号原生/入口快照及历史调试材料共同计入1GiB。共享非阻塞文件锁串行容量淘汰，空间不足丢弃采集。后台按实际AGY映射清理过期快照；历史原始目录仅在账号匹配、worker已退役且过期后清理。新原始执行材料沿临时worker目录与原关闭清理。
- SQLite凭据CAS提交及限定诊断补写在读取前取得写入权限，避免并行诊断写入引起BUSY_SNAPSHOT；CAS条件和RT所有权保持。双库投影沿稳定Any绑定；旧程序compatible_newer读写在隔离库验证。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| AGY调用Claude / 401恢复 | 平台保持AGY / 同根独立尝试与凭据代次 |
| 工具完成后退役失败 / 原生取消先于idle | 工具结果独立 / 实际作业回执前控制未知 |
| 已发首输出后发生流错误、取消、工具仍在等待或回执归属错配 | 保留原始异常或等待结果 |
| 重复物理回执 / 工具晚补写 | 保留首次控制状态及时刻 / 原HTTP时间和结果保持 |
| 重读原工具续轮 / SSE 尾帧失败 | 关联原根、零次额外尝试 / HTTP 状态保留并记录 `incomplete` |
| 缺失context / 缺失用量 / 真实0 | 历史未记录 / 未观测及partial / 显示0 |
| 旧内核缺少扩展登记回执或历史记录缺字段 | 保持未知。网关组装状态和内核登记状态分别展示 |
| 非法筛选 / 非法代次或附加字段 | 管理查询400 / 内部DTO422或旧代次409 |
| 匿名 / 错请求或账号 / 链接或越界 | 鉴权拒绝 / 归属拒绝 / 受控采集失败 |
| info / 账号关闭 / 文件缺失或过期 | 摘要 / 已关闭 / missing或expired；读取不触发模型 |
| 入站发布超时或旧组件不支持 | 缺口可见，业务继续原单次提交 |
| 送达确认后处于首输出等待 / 首输出已超期 | `ping` 和送达耗时可观测 / 超期后观察到的有效帧单独记录 |
| 诊断归属错配 / 已知上游错误码与 HTTP 状态不匹配 | 忽略错配摘要 / 仅保留可信的阶段耗时 |
| 原厂准备后静默或仅报告本地 OAuth 过期 | 保留实际阶段和本地错误。模型出站、上游状态和首包耗时显示未观测 |
| 终端为规范模式、采样失败或旧尝试缺少记录 | 省略未取得的采样字段。其余阶段和结果照常保存 |
| 同时存在快照匹配与回退记录 | 详情优先显示回退。实际读数取源用量 |

### 5. Scenarios and Examples

- 正常：管理员以platform=antigravity和requested_model查询一次401恢复，查看同根两次凭据代次、源用量及冻结策略，再按原attempt读取独立阶段。
- 边界：工具HTTP已成功，tool_turn_finalized表示工具完成；排空期间control_state保持未知，实际job_finalized=error后仅控制显示失败，原HTTP结果和耗时保持。
- 示例：固定 1.5.20 旧记录带首输出、原生完成事件写回的 `submitted_model`、档案 `gemini_usage_metadata` 和同一作业的完成回执，可识别为「已完成」。只有 HTTP 200、部分文字或 token 数时，保留原分类。
- 例：回填请求 A 产出下一轮工具调用，重复 HTTP B 在原截止内得到同一响应。查询 B 的 `context.replay_of_request_id` 可定位 A 的实际尝试。
- 第四档的原生 Gemini 请求可同时记录 `source="cortex_native_default"` 和 `client_extensions_present=false`。用账号勾选状态推断内核已登记会误报。应单独核对 `client_extension_checkpoint`。
- `{"history_seed_ms":0,"history_seed_reason":"auxiliary"}` 表示辅助轮导入耗时为零。用输入骤减反推压缩容易误判，应核对新增压缩步骤。
- 错误用法：工具完成时写入物理completed，或把每帧累计token求和。正确处理：分离工具和job回执，源计数取最大值并保留未知。
- 首输出等待到期时，根请求可为 503，尝试保留账号发送器的 200，实际作业终态为已取消。上游限流时，详情另列经原厂回执确认的 429。将私有 200 用作上游状态会抹掉这一区别。
- 清理前队列为零表示采样瞬间队列为空。原厂是否确认本轮输入继续看 `cli_input_ms`。已读到的终端字节与原生模型步骤分别观测。

### 6. Tests Required

- `verify_request_detail_design.py` 核对旧记录、零值与快照回退优先级。`tui_diagnostic_projects_shadow_fork_fields_and_filters_unknown` 核对字段白名单与作业归属。
- `verify_agy_native_loopback.py --client-extensions` 与 `verify_request_detail_design.py` 分别核对三个状态的来源、缺省展示和系统段来源。
- `tui_completion_requires_visible_output_and_matched_receipts` 核对正常输出与串线回执；双库存储合同核对旧记录、新记录、异常筛选和原始摘要。浏览器 `verify_request_detail_design.py` 核对列表颜色、结果筛选及详情停止原因。
- `tui_diagnostic_survives_a_finished_http_attempt` 核对迟到补写仍保留原 503、拒绝错归属与剔除原始文本和非法采样。双库存储合同核对重复及错账号补写。浏览器核对迟到输出、零毫秒、零待取字节、清理前进程状态与独立上游状态。
- Rust诊断/存储覆盖双库组合筛选、全量计数、历史未知、真实0、重复源用量、限定晚补写及并行凭据CAS。顺序测试覆盖工具完成后控制失败、取消先于回执、重复回执及HTTP起止保持。
- test_agy_capture及test_agy_capture_api覆盖三种来源、重复秘密、入站时间、共享预算、过期清理、活跃保护、链接/硬链接、嵌套白名单、服务鉴权和环境代次。
- `verify_agy_native_loopback.py --parallel-tools` 核对并发重读、响应后重读的 SQLite 原根关联及零尝试，并确认原根记录一次接续模型尝试。
- verify_agy_gemini.py核对真实HTTP/SQLite与合成发送器；verify_agy_native_loopback.py --homoglyph独立核对固定原版、本地TLS/MCP、真实尝试及入站旁路；--capture-off验证关闭路径。真实外部模型预算为0。
- verify_agy_request_records.py --image <固定测试镜像> --baseline <旧网关副本>验证5→6、重复迁移、旧程序读写及真实UI/API/SQLite；verify_management_ui.py保持CC旧视图、迟到回包与移动端回归。窄屏截图先等待弹窗实际宽度并断言左右边界。
