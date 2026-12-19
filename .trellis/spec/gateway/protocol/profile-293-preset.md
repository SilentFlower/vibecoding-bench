---
applies_to: [services/gateway/src/service/version_profile.rs, services/gateway/src/service/gateway.rs]
triggers: [2.1.293画像, 280/293准入预设, 代理关联头]
---

# Claude Code 2.1.293 画像、准入预设与代理关联头

## Scenario: Claude Code 2.1.293 画像与 280/293 准入预设

### 1. Scope / Trigger

- 修改 293 软件身份、精确模型、标题、beta、线程/CCH、后台端点、默认配置或管理页时适用；旧画像必须保持独立，不能因切换默认画像而改变 280 wire。
- 证据来自正式抓包任务的 25 轮、四模型六权限模式，112 条 billing 的 CCH/后缀全部独立复查命中。矩阵固定 xhigh；其它 effort 以及同时带 safeguard 与 fallback 的组合不计入真实采集覆盖。合成测试不能替代抓包。
- 原始正文只留受限远端；仓库 fixture 使用合成文本和身份，保留协议形状、顺序及独立期望值。遥测扩展与自动部署不属于本次升级。

### 2. Signatures

```text
GET /admin/settings -> JSON 字符串映射
PUT /admin/settings <- JSON 字符串映射
SettingsStore::upsert_many_with_profile(
    &self,
    items: &HashMap<String, String>,
    profile: Option<&'static ClaudeCodeProfile>,
) -> Result<(), AppError>  // async
GatewayService::reload_access_profile_config(&self) -> Result<(), AppError>  // async
is_structured_haiku_title_request_for_profile(
    body: &serde_json::Value,
    request_profile: &RequestProfile,
) -> bool
upgrade_default_profile_setting(pool: &AnyPool, driver: &str) -> Result<(), sqlx::Error>  // async
use280293AccessPreset(): void
```

请求相关结构分别由 `ClaudeCodeProfile.request/billing/endpoints` 声明；293 使用 `HaikuTitleProfile::ClaudeCode21293`、`MessageBodyOrderProfile::ClaudeCode21293`、`EndpointHeaderProfile::ClaudeCode21293` 与 `CchProfile::ClaudeCodeAllModelValues`，不新增自由输入版本或环境变量。

### 3. Contracts

**身份与模型**

| 字段 | 293 值 |
| --- | --- |
| version / version_base / 默认 profile key | `2.1.293` |
| build_time | `2026-10-07T06:36:42Z` |
| Stainless SDK / Node / timeout | `0.128.0` / `v26.3.0` / `600` |
| Hello UA | `Bun/1.4.3` |
| 出厂允许范围 / 禁止版本 | `2.1.89-2.1.293` / 空字符串 |

257/260/280 的 SDK 固定为 `0.112.1`，不能引用已经切换为 293 的全局默认 SDK。260/280 的 registry、精确 UA 映射、页面选项与旧模型处理继续保留。

| 精确主模型 ID | 默认 max_tokens / 293 API 上限 | thinking | 默认 effort | 上游观测的 bootstrap cwk |
| --- | --- | --- | --- | --- |
| `claude-opus-5-5` | 128000 | adaptive，display=updates | xhigh | saffron |
| `claude-sonnet-5-5` | 128000 | adaptive，display=updates | xhigh | cardamom |
| `claude-haiku-5-5` | 128000 | adaptive，display=updates | xhigh | lovage |
| `claude-fable-5-1` | 64000 | adaptive，display=updates | xhigh | sorrel |

只对这些精确 ID 使用新表；其它模型和旧画像沿用已有行为，旧画像 API 的 64000 上限保持原契约。已有显式 effort 选择规则保留，不能宣称所有档位都已抓包。Fable 的 CLI `[1m]` 后缀不证明 wire 存在 context-1m 或 fallback，本矩阵没有观察到这两项；不自动补入。观测的 bootstrap 包含 `client_data.cedar_basin=2027-08-31`。网关保留实际收到的上游字段。

**Beta 与标题**

Opus/Sonnet/Fable 普通主请求的基线按如下顺序维护，不包含自动启用的 context-1m：

```text
claude-code-20250219,oauth-2025-04-20,interleaved-thinking-2025-05-14,thinking-token-count-2026-05-13,context-management-2025-06-27,prompt-caching-scope-2026-01-05,mid-conversation-system-2026-04-07,per-turn-control-2026-07-01,mid-conversation-tool-changes-2026-07-01,inline-tools-2026-09-15,advisor-tool-2026-03-01,advanced-tool-use-2025-11-20,mid-conversation-system-clear-at-2026-08-21,effort-2025-11-24,thinking-binding-controls-2026-08-01,thinking-display-updates-2026-08-18,extended-cache-ttl-2025-04-11,cache-diagnosis-2026-04-07,message-threads-2026-08-12
```

- Haiku 5.5 普通主请求从 oauth 开始，`claude-code-20250219` 位于 mid-conversation-system 后、per-turn-control 前，其余顺序与基线一致。原生客户端的 claude-code 与 extended-cache-ttl 两个 token 按入站是否携带决定，不依据权限模式、diagnostics 或 thread 猜测；293 API 缺少该客户端选择信息时使用完整基线。
- 四模型 Auto/Plan 已观察 safeguards：dangerous-tool-use 插在 effort 后，afk-mode 插在 thinking-display-updates 后、extended-cache-ttl 前。使用精确 safeguard 表，不能合并任意未知 beta；已验证的客户端可选 token 按原位置保留。
- Opus 原生 context-1m 需要客户端已携带 token 且账号允许 1M；位置在 oauth 后。不得从账户权限单独推断启用。
- 已观察 Opus 普通 `fallbacks="default"`：server-side-fallback、fallback-credit 依次位于 effort 后、thinking-binding-controls 前；保留 fallback 参与 CCH。不得据此自动生成其它模型的默认 fallback 或声称 safeguard+fallback 组合已采集。
- 293 标题必须为精确 `claude-haiku-5-5`、stream=true、tools 为空或缺省、max_tokens=128000、thinking 字段缺省，且 `output_config.format` 的 schema 仅要求 title。不得用旧 32000 token 标题判定把它归到主请求。
- 标题的精确 beta 顺序如下；旧 Haiku 4.5 自动单 token 探测仍使用原有窄表，不属于新主模型升级。

```text
oauth-2025-04-20,interleaved-thinking-2025-05-14,redact-thinking-2026-02-12,thinking-token-count-2026-05-13,context-management-2025-06-27,prompt-caching-scope-2026-01-05,mid-conversation-system-2026-04-07,per-turn-control-2026-07-01,mid-conversation-tool-changes-2026-07-01,inline-tools-2026-09-15,advisor-tool-2026-03-01,mid-conversation-system-clear-at-2026-08-21,effort-2025-11-24,structured-outputs-2025-12-15,cache-diagnosis-2026-04-07
```

**字节与会话**

293 顶层已知字段顺序为 `model,messages,system,tools,metadata,max_tokens,thinking,context_management,fallbacks,safeguards,output_config,thread,diagnostics,stream`；缺省字段不因排序而插入，未知字段保持相对顺序，SSE 与 safeguard_results 保持字节透传。

CCH 使用 `0x4D659218E32A3268`：在最终序列化字节上将唯一受管理根级 system billing 的 CCH 替为占位值、删除顶层 max_tokens、清空全层级精确字符串 model 值，保留 fallback，再取 xxhash64 低 20 bits。禁止 JSON 往返重排。初始后缀仍以 salt `59cf53e54c78`、首条 user 的最后一个 text block、UTF-16 code units `[4,7,20]` 与版本计算 SHA256 前三位；缺失索引按既有 `0` 规则，孤立代理项按既有替换字符语义处理。续轮使用当前入站 billing 后缀；审计通过 previous_message_id 对应前一 SSE message_start.id 逐链检查，同 run/model 不构成唯一会话键，也不新增全局后缀缓存。 CCH 原始 JSON 字符串中的目标偏移必须单次扫描映射，不能为每个同名示例重复解析完整前缀；转义边界无法安全映射时失败开放并保留原字节。

280／293 的全层级 `model` 字符串值清空采用一次扫描与顺序复制。其扫描和搬移开销随原始字节数线性增长。`cch_280_and_293_keep_exact_bytes_across_many_model_values` 核对大输入的归一化字节，包括嵌套的精确键、转义键、文本内部示例、非字符串字段及空白。

**后台端点**

以下为本轮已观察的精确分支；其它路径不得按 293 版本号套用旧版后台端点分类。

| 端点 | 方法 | UA | beta | Content-Type | anthropic-version |
| --- | --- | --- | --- | --- | --- |
| `/api/hello` | HEAD | Bun/1.4.3 | 无 | 无 | 无 |
| `/api/eval/*` | POST | claude-code/2.1.293 | oauth-2025-04-20 | application/json | 无 |
| `/api/claude_code_grove` | GET | claude-cli/2.1.293 (external, cli) | oauth-2025-04-20 | 无 | 无 |
| `/api/claude_code_penguin_mode` | GET | claude-code/2.1.293 | oauth-2025-04-20 | 无 | 无 |
| `/api/claude_cli/bootstrap` | GET | claude-code/2.1.293 | oauth-2025-04-20 | application/json | 无 |
| `/v1/mcp_servers` | GET | claude-code/2.1.293 | mcp-servers-2025-12-04 | application/json | 2023-06-01 |

Hello/eval 的 Accept 为 `*/*`、Accept-Encoding 为 `gzip, deflate, br, zstd`；其余四项为 `application/json, text/plain, */*` 与 `gzip, compress, deflate, br`。MCP capability 沿用280常量，协议版本为 `2025-11-25`。280 的 eval Bun 与 penguin/MCP Axios 身份保持原样。

**配置与管理页面**

预设 `use280293AccessPreset` 只填入以下四个表单字段，保存后才生效；不得顺带改 UA、遥测开关或删除260选项：

```json
{
  "claude_code_profile_selection_mode": "client_version",
  "claude_code_version_profile": "2.1.293",
  "allowed_claude_code_versions": "2.1.89-2.1.293",
  "blocked_claude_code_versions": "2.1.89-2.1.279,2.1.281-2.1.292"
}
```

禁止规则优先于允许范围，准入通过后才选择画像。默认回退无法放行被禁版本。客户端模式允许范围独立保存；账号模式使用目标画像范围并只读回显。主动保存画像仍在同一事务中更新全部账号四项软件字段；启动迁移仅处理客户端模式的精确旧出厂组合，账号模式和自定义策略保留，详见 [Settings & Database](../backend/settings-database.md)。账号页基础版本来自持久环境，模式/默认回退来自实际配置，显示「准入通过后」，不得当成最近请求画像。

### 4. Validation & Error Matrix

| 条件 | 期望 |
| --- | --- |
| 目标预设保存后 UA 为 280 / 293 | 分别放行并选择对应画像 |
| 目标预设下 UA 为 260、279、281、292、294 | 准入拒绝；260底层画像仍存在 |
| 缺失或未匹配 UA | 先遵守原有准入，通过后回退配置默认293 |
| 客户端模式 profile-only 从293切280 | 保存默认280，存量允许/禁止/其它UA不变 |
| 账号模式的旧出厂260/280组合启动 | 不自动迁移为293 |
| 客户端模式画像或范围之一已自定义 | 保留显式组合，不新增260专用迁移 |
| PUT非法mode/profile/准入语法 | 写入前失败，账号与配置不变 |
| 事务内任意setting写入失败 | 已写settings与账号软件字段整体回滚 |
| Haiku标题出现thinking字段或主请求结构 | 不命中新标题分类；不得丢失thinking |
| 同一run两条Haiku Plan会话交错 | 按各自previous_message_id与入站billing继承后缀 |

### 5. Scenarios and Examples

**正常**：点击「仅允许 280、293（默认 293）」只改变表单，保存并刷新后四项值一致、其它UA不变；同一账号并发280/293请求使用各自SDK/beta/CCH，持久设备身份与总容量共享。

**边界**：客户端模式管理员只修改默认画像为280，准入范围仍可包含293；原始293 UA仍选293，准入通过的无版本请求才使用280。账号模式则继续使用最终选中账号画像。

**错误**：为达到两版本准入删除260注册，或在启动时无条件填入禁止区间。**修正**：保留画像能力，由管理员显式保存目标允许/禁止配置，保护原有自定义策略与账号模式。

**错误**：按run/model缓存一个后缀，或把Haiku可选beta是否存在归因于权限模式。**修正**：线程按响应身份逐链核对，网关复用每条入站billing后缀；可选beta依据原始客户端头并保持表内位置。

### 6. Tests Required

- `version_profile.rs`：精确260/280/293 UA、未知版本/缺失UA默认293、显式回退与账号模式、注册表与身份完整性、旧SDK固定。
- `rewriter.rs`：`native_293_headers_match_every_observed_variant`、`cch_293_fixture_matches_independent_bytes_and_interleaved_suffixes`、`auxiliary_293_header_sets_match_captured_endpoints_and_keep_280_identity`、`safeguard_293_context_beta_requires_incoming_token_and_account_permission`、`api_293_model_limits_title_and_order_follow_capture`。
- `tests/fixtures/claude-code-2.1.293-profile.json`：11组独立字节/UTF-16/交错后缀、22种原生beta形状、6个后台端点；只含合成正文和身份。
- `tests/version_profile_settings_test.rs`：SQLite和显式本地PostgreSQL的事务回滚、四软件字段与未知字段保留、profile-only准入保留、目标预设、客户端出厂迁移、自定义与账号模式260/280保护、迁移幂等。
- `gateway.rs`：三版本交错/并发、401/签名重试保持冻结画像、同快照先准入后选择、目标规则放行280/293并拒绝边界版本、count_tokens/bootstrap、共享身份/容量与现有版本缓存隔离。
- 管理页本地实际验证：预设不自动保存、保存/刷新回显、其它UA保留、260选项保留、账号模式范围只读、账号页基础版本及默认回退来自真实配置。
- 执行 `cargo fmt --check`、`cargo test`、`cargo test cch`、`npm run build`；PostgreSQL场景以临时本地库显式运行 `postgres_profile_settings_and_rollback`，默认忽略不等于已验证。


## Scenario: 原生 Messages 代理关联头透传

### 1. Scope / Trigger

- 修改 `Rewriter::rewrite_headers` 的原生头白名单、大小写或发送边界时适用。
- 根因是仅放行 request-class 会保留 subagent 分类，却丢失调用方提供的代理身份和 prompt 关联。本合同为现有透传的定向补全，不切换全局黑名单策略。

### 2. Signatures

- `Rewriter::rewrite_headers(&self, headers: &HashMap<String, String>, path: &str, account: &Account, client_type: ClientType, model_id: &str, body_map: &Value) -> HashMap<String, String>`。
- `ordered_anthropic_headers(path: &str, headers: &HashMap<String, String>) -> Vec<(String, String)>` 继续组织发送头；`PreparedRequest.headers` 承载同一列表。
- `path` 为已剥离 query 的路径；不新增设置、环境变量、数据库或 sender 协议字段。

### 3. Contracts

- 仅 `ClientType::ClaudeCode` 且 `path == "/v1/messages"` 时，保留调用方实际提供的 `x-claude-code-agent-id`、`x-claude-code-parent-agent-id`、`x-claude-code-agent-type`、`x-claude-code-prompt-id`。
- 头名匹配大小写无关，输出使用以上小写拼写，值原样保留；与既有 request-class、prev-tool-durations 适用相同端点边界。
- 这四项各自可选，缺失保持缺失。主请求可以只带 prompt-id；不能从正文的 subagent/Explore 字样、模型或父请求推断并补造身份。
- `/v1/messages/count_tokens`、账号设置、hello 等其它端点不继承这些头；API 模拟入口沿用既有生成规则，不从这次修复补造代理关联。
- 不改入站 request-class，也不把子代理强制转成 main；不重铸 agent、parent 或 prompt ID。现有 Session、正文 billing、metadata 与 CCH 改写规则继续各自生效，本次不新增身份映射。
- 正常网关与账号 sender 共用改写后的 `PreparedRequest.headers`；不在 sender 再过滤这些合法字段。保持既有头序、HTTP/1 大小写机制及 HTTP/2 小写规则，不宣称新增了未采样的完整子代理头序画像。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 原生 messages 提供代理关联头，含大小写变体 | 对应字段和值保留，名称使用规范小写 |
| 主请求只提供 prompt-id，或全部可选字段缺失 | 保留已提供项，缺失项不生成 |
| 相同入站头用于 count_tokens、设置或 hello | 不透传这四项 |
| API 模式收到这些头，或正文只提到 subagent | 沿用原 API 分类和生成行为，不据此注入代理身份 |

### 5. Scenarios and Examples

- 正常：原生请求带 `request-class=subagent`、合成 child/parent、`agent-type=Explore` 与 prompt UUID，出站仍保留这些字段和值。
- 边界：`request-class=main` 只带 prompt-id，出站保持 main 和该 prompt-id，不增加 agent-id、parent-agent-id 或 agent-type。
- 错误用法：只允许 request-class 后以“subagent 已透传”判断关联完整；正确处理是逐项核对四个关联头，并确认真实发送字节而非只看内部 HashMap。

### 6. Tests Required

- `messages_agent_context_headers_are_preserved_only_for_native_messages`：280/293、原生/API、messages/count_tokens/设置/hello 矩阵，大小写、值和端点隔离。
- `native_main_prompt_id_is_preserved_without_inventing_agent_identity`：缺省和仅 prompt-id 的 main；正文标记不触发分类或身份猜测。
- `business_forwarding_preserves_actual_http1_casing_and_telemetry_default`：保留原 280 主请求与其它端点回归，追加 293 子代理真实 TCP 验证，四个头各出现一次，count_tokens 不泄漏，原生大小写机制生效。
- `cargo fmt --check`、完整 `cargo test`、`cargo test cch`、`git diff --check`；测试使用合成身份和本地模拟上游，不自动调用真实账号。
