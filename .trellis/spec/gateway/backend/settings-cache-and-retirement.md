---
applies_to: [services/gateway/src/store/**, services/gateway/src/service/**]
triggers: [消息缓存设置, 缓存TTL, 旧生成器退役, 空闲回收热配置, 禁用客户端工具]
---

# 网关缓存设置、旧生成器退役与回收/工具过滤

## Scenario: 原生消息缓存设置与一次性关闭

### 1. Scope / Trigger

修改 `message_cache_control_rewrite` 的管理入口、存量兼容或 native 逐请求传递时适用。该设置控制额外消息断点重排，默认保留原生布局。

### 2. Signatures

- `SettingsStore::ensure_native_message_cache_defaults(&self) -> Result<(), AppError>` 为 async，启动时在 GatewayService 装配前调用。
- `MessageCacheControlRewrite::parse_setting(&str) -> Result<Self, AppError>` 精确接纳 `off|sub2api`。
- `GET/PUT /admin/settings` 使用字符串 `message_cache_control_rewrite`；默认 `off`。
- `NativeSubmission.message_cache_policy: Option<String>`：省略表示 preserve，显式开启传 sub2api。运行时私有字段及选点算法见[缓存策略合同](../../runtime/backend/runtime-cache-and-subagent.md#scenario-可选-sub2api-消息缓存策略)。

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
- 设置批量写入后从同一存储快照热刷新两个时长。原版 CLI 子代理头参与 V2 请求选值，实际投递仍受父轮归属校验。普通 Messages 继续采用主会话值，原工具续轮继续使用已冻结的时长。另见[原版 Claude Code 默认工具和消息级控制](../../orchestrator/backend/v3-claude-v2-reconnect-and-controls.md#原版-claude-code-默认工具和消息级控制)。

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

