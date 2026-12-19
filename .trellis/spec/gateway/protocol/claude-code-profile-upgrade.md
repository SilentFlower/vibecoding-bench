# Claude Code Profile Upgrade

> 记录 `cc2api` 升级 Claude Code 版本画像时必须执行的协议契约。目标是让未来升级默认画像时，不再只改版本号而漏掉 CCH、`cc_version`、模型子画像、beta 顺序、bootstrap、超时诊断和账号迁移。

---

本目录按主题拆分协议与画像子规范：
- Body 契约、2.1.280 端点与超时：[profile-body-and-endpoints.md](./profile-body-and-endpoints.md)
- 升级错误矩阵、案例、测试与反模式：[profile-upgrade-verification.md](./profile-upgrade-verification.md)
- Auto Mode safeguards/classifier 与 Fast Mode：[profile-auto-and-fast-mode.md](./profile-auto-and-fast-mode.md)
- 版本画像切换与按 UA 选择画像：[profile-switching-and-ua.md](./profile-switching-and-ua.md)
- 2.1.293 画像、280/293 准入与代理关联头：[profile-293-preset.md](./profile-293-preset.md)
- currentDate、流式选择、Beta 规范化与 Git 提醒：[profile-messages-normalization.md](./profile-messages-normalization.md)
- 出站 TLS 对齐与画像版本绑定：[profile-tls-binding.md](./profile-tls-binding.md)

## Scenario: Claude Code 版本画像升级

### 1. Scope / Trigger

- Trigger: 升级 `services/gateway/` 的 Claude Code 默认版本、User-Agent、请求头、CCH、`cc_version`、bootstrap response、telemetry metadata 或账号默认画像。
- 必须使用真实抓包对比，不允许只根据代码常量推断协议。
- 本场景属于跨层契约：请求重写、header profile、body profile、telemetry、DB migration、Web settings 和远程部署都可能一起受影响。

### 2. Signatures

关键代码入口：

```text
src/service/version_profile.rs
src/service/rewriter.rs
src/service/telemetry.rs
src/service/gateway.rs
src/service/session_hello_probe.rs
src/handler/router.rs
src/store/db.rs
src/store/settings_store.rs
apps/web/src/components/Settings.vue
```

CCH 内部定位函数 `find_cch_value(body: &[u8]) -> Option<usize>` 返回原始 JSON 中五位值的起点。
公开刷新入口为 `Rewriter::refresh_cch_attestation(body: Vec<u8>, account: &Account, client_type: ClientType) -> Vec<u8>`，
由 Gateway 在签名修复改变正文后调用。

关键 wire 字段：

```text
User-Agent: claude-cli/<version> (external, cli)
User-Agent: claude-code/<version>
X-Stainless-Package-Version
X-Stainless-Runtime
X-Stainless-Runtime-Version
X-Stainless-Timeout
anthropic-version
anthropic-beta
x-app
x-anthropic-billing-header: cc_version=<version>.<suffix>; cc_entrypoint=cli; cch=<5hex>;
```

关键 DB 字段：

```sql
accounts.canonical_env.version
accounts.canonical_env.version_base
accounts.canonical_env.build_time
accounts.canonical_env.node_version
settings.claude_code_version_profile
settings.allowed_claude_code_versions
settings.allow_system_role_models
```

`/api/hello` response signature：

```http
GET /api/hello  -> 200 application/json, body={"message": "hello"}, Content-Length=20
HEAD /api/hello -> 200 application/json, empty body, Content-Length=20
```

抓包目录约定：`data/flows/<account>/<topic_id>/<run_id>/` 下包含 `capture_index.json`、`http_capture.jsonl`、`stats.jsonl`、`*.flow`。

HTTP/1 大小写补丁的请求级接口（固定于 reqwest 0.12.4 / hyper 1.9.0）：

```rust
RequestBuilder::http1_header_casing<I, S>(self, names: I) -> RequestBuilder
HeaderCaseMap::from_names<I, S>(names: I) -> Result<Self, InvalidHeaderName>
// 两者约束：I: IntoIterator<Item = S>, S: AsRef<str>。
```

接口只保存头名拼写；头值仍由 `.header(name, value)` 提供，自动长度仍由最终 body 决定。

### 3. Contracts

版本画像必须集中维护：

- `DEFAULT_CLAUDE_CODE_VERSION`
- `DEFAULT_CLAUDE_CODE_VERSION_BASE`
- `DEFAULT_CLAUDE_CODE_BUILD_TIME`
- `DEFAULT_CLAUDE_CODE_VERSION_PROFILE`
- `STAINLESS_RUNTIME_VERSION`
- `claude_cli_user_agent(version)`
- `claude_code_user_agent(version)`
- `DEFAULT_ALLOWED_CLAUDE_CODE_VERSIONS_SETTING`
- `RequestProfile::fable_model(model_id)`
- `RequestProfile::haiku_title_optional_beta_tokens`
- `EndpointProfile::header_profile` / `EndpointHeaderProfile`
- `CchProfile`
- `FableFallbackProfile`

`cc_version` 后缀契约：

- 算法：`sha256("59cf53e54c78" + text[4] + text[7] + text[20] + version).hex()[0:3]`。
- 字符索引必须按 JavaScript UTF-16 code unit 语义。
- 抽样码元先按顺序拼接，再统一转换为 UTF-8；拼接后组成的有效代理对必须还原为完整字符，仅仍孤立的代理项替换为 U+FFFD。缺失索引补字符 `0`，真实 NUL 码元必须保留。
- `cc_version_suffix_matches_node_utf16_boundaries` 使用独立 Node.js 参考值覆盖有效/孤立/倒置代理项、最大 Unicode 码点、中文、ASCII、短/空文本及 NUL；合成文本 `abcd😀😀efghijklmnopqrstuvwxyz` 配版本参数 `2.1.283` 的后缀必须为 `0e9`。该参数仅用于纯函数复现，不表示新增版本画像。
- `messages[0].content` 是数组时，Claude Code 主请求可能先放环境上下文 text block，再放真实用户 prompt text block；后缀文本源应取首条 user message 的最后一个 text block，而不是第一个 text block。
- Haiku/title 这类只有一个 text block 的请求仍取唯一 text block。
- `2.1.280` / `2.1.293` 带 `thread.previous_message_id` 的续轮请求复用入站 billing block 中已有的会话级
  三位小写十六进制后缀；同一会话链的续轮保持一致，同一 run 可以存在交错的独立会话链。即使当前 user message 在
  `tool_result` 后重新出现 text block，也不能按该文本生成确定性后缀。初始线程请求只有
  `thread.type`，仍按最后一个 user text 确定性计算。

`2.1.257` identity 契约：

| 字段 | 值 |
|------|----|
| `version` / `version_base` | `2.1.257` |
| `build_time` | `2026-09-01T05:28:54Z` |
| `User-Agent` | `claude-code/2.1.257` |
| `X-Stainless-Package-Version` | `0.112.1` |
| `X-Stainless-Runtime` | `node` |
| `X-Stainless-Runtime-Version` | `v26.3.0` |
| GrowthBook / session hello UA | `Bun/1.4.1` |
| 默认允许范围 | `2.1.89-2.1.257` |

`2.1.280` identity 契约：

| 字段 | 值 |
|------|----|
| `version` / `version_base` | `2.1.280` |
| `build_time` | `2026-09-21T20:40:17Z` |
| CLI `User-Agent` | `claude-cli/2.1.280 (external, cli)` |
| telemetry `User-Agent` | `claude-code/2.1.280` |
| `X-Stainless-Package-Version` | `0.112.1` |
| `X-Stainless-Runtime` | `node` |
| `X-Stainless-Runtime-Version` | `v26.3.0` |
| GrowthBook / session hello UA | `Bun/1.4.3` |
| `X-Stainless-Timeout` | `600` |
| 默认允许范围 | `2.1.89-2.1.280` |

`2.1.260` identity 契约：

| 字段 | 值 |
|------|----|
| `version` / `version_base` | `2.1.260` |
| `build_time` | `2026-09-03T19:41:35Z` |
| CLI `User-Agent` | `claude-cli/2.1.260 (external, cli)` |
| telemetry `User-Agent` | `claude-code/2.1.260` |
| `X-Stainless-Package-Version` | `0.112.1` |
| `X-Stainless-Runtime` | `node` |
| `X-Stainless-Runtime-Version` | `v26.3.0` |
| GrowthBook / session hello UA | `Bun/1.4.1` |
| `X-Stainless-Timeout` | `600` |
| 默认允许范围 | `2.1.89-2.1.260` |

`2.1.260` 的 endpoint 集合、header 顺序和主请求顶层字段顺序与 `2.1.257` 保持一致；
不得因 patch 版本变化重排已确认的 wire 字段。

`2.1.220` 必须作为独立回滚画像保留，不能复用 2.1.257 的 Stainless、Bun、CCH 或
Fable 5.1 子画像。

`2.1.220` identity 契约：

| 字段 | 值 |
|------|----|
| `version` / `version_base` | `2.1.220` |
| `build_time` | `2026-07-24T22:17:45Z` |
| `User-Agent` | `claude-code/2.1.220` |
| `X-Stainless-Package-Version` | `0.94.0` |
| `X-Stainless-Runtime` | `node` |
| `X-Stainless-Runtime-Version` | `v26.3.0` |
| GrowthBook / hello UA | `Bun/1.4.0` |
| 默认允许范围 | `2.1.89-2.1.220` |

CCH 契约：

- 占位化、初始封口与重试刷新只定位唯一受管理的根级 `system` billing：支持字符串和直接
  `type=text` 块，首个非空白位置须是 billing attribution 行，可跟多行普通上下文。普通文档后续引用、
  messages、tools、metadata 或嵌套 system 中的 CCH 字面量不得被这三步改写。
- attribution 行按独立分号字段识别唯一合法五位 hex CCH；保留既有入口值、附加归因键和原始顺序，
  不要求恰好三个字段或固定字段顺序。`note=cch=12345` 和 `xcch=fedcb` 不构成 CCH 字段。
- 在最终原始字节上只回填该五位值；解码字符串偏移不能直接当作 JSON 字节偏移。目标缺失、非法、
  重复或无法可靠回填时保持 CCH 处理函数的输入，不回退全文搜索、不新增合并或拒绝策略。
  前置占位化继续沿用 cache_control 键存在即跳过的既有规则，包括 null。
- seed 不是默认可变项；升级时先用旧 seed 复算，不命中再尝试找 seed。
- `2.1.156`、`2.1.169`、`2.1.172`、`2.1.173`、`2.1.185`、`2.1.187`、
  `2.1.195`、`2.1.197`、`2.1.220`、`2.1.257`、`2.1.260`、`2.1.280`、`2.1.293` 使用 seed
  `0x4D659218E32A3268`；不能因版本号变化直接更换 seed。
- `2.1.169`：在最终 body 字节上把真实 `cch=<5hex>` 替回 `cch=00000` 后计算，保留完整 body。
- `2.1.172`：在最终 body 字节上替回 `cch=00000` 后，再做 top-level 规范化：
  - `model` 字段保留 key 和空字符串值，排除原模型值。
  - 删除 top-level `max_tokens` 字段。
  - 删除 top-level `fallbacks` 字段。
- `2.1.257`：同样清空 top-level `model` 并删除 top-level `max_tokens`，但
  `fallbacks` 必须按最终精确模型决定：
  - `model=claude-fable-5` 或 `model=claude-fable-5-1` 时保留
    `fallbacks="default"` 参与 CCH。
  - 其他模型仍删除 top-level `fallbacks`。
- `2.1.260`：继续清空 top-level `model`、删除 top-level `max_tokens`；已观察的
  `claude-fable-5-1` 保留 `fallbacks="default"`，Opus、Sonnet 和 Haiku 删除不存在的
  top-level `fallbacks`。没有 `2.1.260 claude-fable-5` 抓包时，不得外推其 fallback
  或 CCH 裁剪规则。
- `2.1.280` / `2.1.293`：保留相同 seed，删除 top-level `max_tokens`，保留最终请求中的 top-level
  `fallbacks`；对序列化 JSON 中每个 key 字节精确等于 `"model"` 且 value 为字符串的字段
  清空值，包括 advisor 工具和 fallback 对象里的嵌套模型。不得改写字符串正文中的
  `\"model\"`、转义 key（例如 `"\u006dodel"`）或非字符串 model 值。
- `2.1.260` 及更早画像的 CCH 输入裁剪必须只作用 top-level JSON 字段；2.1.280/293 的全层级
  model 清空是独立版本契约，不能反向套用到旧画像。
- 不要先 `serde_json` 反序列化再重新序列化后计算 CCH；字段顺序、转义和空格变化会改变结果。

Beta 顺序契约：

- `context-1m-2025-08-07` 不放进通用必需 beta；它由客户端申请。
- 当允许 1M 并保留 `context-1m-2025-08-07` 时，顺序必须整理为 `oauth-2025-04-20` 后、`interleaved-thinking-2025-05-14` 前。
- `2.1.257 claude-fable-5` 无 1M 主请求顺序：

```text
claude-code-20250219,oauth-2025-04-20,interleaved-thinking-2025-05-14,redact-thinking-2026-02-12,thinking-token-count-2026-05-13,context-management-2025-06-27,prompt-caching-scope-2026-01-05,mid-conversation-system-2026-04-07,advisor-tool-2026-03-01,advanced-tool-use-2025-11-20,effort-2025-11-24,server-side-fallback-2026-07-01,fallback-credit-2026-06-01,extended-cache-ttl-2025-04-11,cache-diagnosis-2026-04-07
```

`2.1.260` 主请求必须按精确模型使用下列 beta，不能把 Fable 5.1 的 token 合并到通用
画像：

Opus 5 `[1m]`：

```text
claude-code-20250219,oauth-2025-04-20,context-1m-2025-08-07,interleaved-thinking-2025-05-14,thinking-token-count-2026-05-13,context-management-2025-06-27,prompt-caching-scope-2026-01-05,mid-conversation-system-2026-04-07,advisor-tool-2026-03-01,advanced-tool-use-2025-11-20,effort-2025-11-24,fallback-credit-2026-06-01,thinking-display-updates-2026-08-18,extended-cache-ttl-2025-04-11,cache-diagnosis-2026-04-07
```

Sonnet 5：

```text
claude-code-20250219,oauth-2025-04-20,interleaved-thinking-2025-05-14,thinking-token-count-2026-05-13,context-management-2025-06-27,prompt-caching-scope-2026-01-05,mid-conversation-system-2026-04-07,advisor-tool-2026-03-01,advanced-tool-use-2025-11-20,effort-2025-11-24,thinking-display-updates-2026-08-18,extended-cache-ttl-2025-04-11,cache-diagnosis-2026-04-07
```

Fable 5.1：

```text
claude-code-20250219,oauth-2025-04-20,interleaved-thinking-2025-05-14,thinking-token-count-2026-05-13,context-management-2025-06-27,prompt-caching-scope-2026-01-05,mid-conversation-system-2026-04-07,per-turn-control-2026-07-01,advisor-tool-2026-03-01,advanced-tool-use-2025-11-20,effort-2025-11-24,server-side-fallback-2026-07-01,fallback-credit-2026-06-01,thinking-display-updates-2026-08-18,extended-cache-ttl-2025-04-11,cache-diagnosis-2026-04-07
```

Haiku main（有 diagnostics）：

```text
oauth-2025-04-20,interleaved-thinking-2025-05-14,thinking-token-count-2026-05-13,context-management-2025-06-27,prompt-caching-scope-2026-01-05,claude-code-20250219,advisor-tool-2026-03-01,advanced-tool-use-2025-11-20,thinking-display-updates-2026-08-18,extended-cache-ttl-2025-04-11,cache-diagnosis-2026-04-07
```

Haiku main 无 diagnostics 时只移除 `claude-code-20250219`；probe、title 和 non-stream
aux 继续使用 `2.1.257` 已确认的独立窄画像。

`2.1.280` 必须按精确模型使用 `version_profile.rs` 中的 280 常量；共同新增的顺序约束为：

- Opus 5.5 与 Fable 5.1 包含 `per-turn-control-2026-07-01`、
  `mid-conversation-tool-changes-2026-07-01`、`mid-conversation-system-clear-at-2026-08-21`、
  `thinking-binding-controls-2026-08-01`，不在基础画像中主动加入 fallback token。
- Sonnet 5 不含 per-turn/tool-changes，包含 system-clear、thinking-binding，并在末尾追加
  `message-threads-2026-08-12`。
- Opus 4.8 普通请求包含 tool-changes、system-clear、effort、thinking-binding 和末尾
  message-threads，不含 per-turn；带 `dangerous_tool_use` safeguard 的 Auto/Plan 请求改用专属
  精确画像，移除 message-threads，并在 effort 后加入 `dangerous-tool-use-2026-09-03`、在
  display 后加入 `afk-mode-2026-01-31`。
- Opus 5.5 带 `dangerous_tool_use` safeguard 的 Auto/Plan 请求同样使用专属精确画像，在
  effort 后加入 `dangerous-tool-use-2026-09-03`、在 display 后加入
  `afk-mode-2026-01-31`；普通请求继续使用基础 Opus 5.5 画像。
- Sonnet 4.5 不含 mid-conversation-system、effort、per-turn 与 tool-changes，保留
  thinking-binding/display。API 生成模式在末尾追加 `message-threads-2026-08-12`；原生
  Claude Code 模式由客户端决定是否携带该 token，不从 `thread` 正文或模式推测开关。
  `MainRequestProfile.client_optional_beta_tokens` 声明此差异：先从 required 集合移除，
  再合并经过账号能力过滤的客户端 beta；不影响 1M/Fast、safeguard 或 count_tokens。
- Haiku main 在 2.1.260 基础上于 display 前新增 `thinking-binding-controls-2026-08-01`；
  无 diagnostics 时仍只移除 `claude-code-20250219`。
- 1M token 仍只在客户端传入时插入 oauth 后；仅当 endpoint 精确为
  `/v1/messages` 且最终请求包含非 null `fallbacks` 时，fallback beta 才由动态规则插入，
  不能写进基础模型常量。`/v1/messages/count_tokens` 即使带 `fallbacks` 也只能使用
  count_tokens 专用 beta，不得继承消息生成的 fallback token。

- 当目标版本已经声明非空的精确 `main_models` 时，Haiku main 必须先通过
  `RequestProfile::main_model(model_id)` 精确命中，才能使用该版本的 Haiku main beta；
  未观察的 Haiku 模型回退版本级 `message_beta_tokens`，不能只因 ID 包含 `haiku` 就套用
  新画像。probe、title 和 non-stream aux 属于已有独立证据的请求类型，仍可沿用现有
  Haiku 分类；没有精确 `main_models` 的旧画像继续保持已验证的历史族分类行为。

- Fable `[1m]` 的主请求画像必须按目标版本抓包判断，不能只从 CLI model 后缀推断：
  - `2.1.172` 抓包中，Fable `[1m]` 主请求包含 `context-1m-2025-08-07`，顺序如下。
  - `2.1.173` 抓包中，Fable `[1m]` 主请求不包含 `context-1m-2025-08-07`，只在 telemetry 启动配置里体现 `cli_flag=claude-fable-5[1m]`。
  - `2.1.257` 的 `claude-fable-5-1[1m]` 入口解析后的 message 请求使用精确模型
    `claude-fable-5-1`，不自动携带 `context-1m-2025-08-07`。
  - 当前没有 `2.1.260 claude-fable-5-1[1m]` message 样本；继续保持“不主动注入 1M”
    的兼容行为，但不得宣称该入口已在 `2.1.260` 重新验证。
  - Fable 主请求沿用客户端的 1M beta 申请。

`2.1.172` Fable `[1m]` 主请求顺序：

```text
claude-code-20250219,oauth-2025-04-20,context-1m-2025-08-07,interleaved-thinking-2025-05-14,redact-thinking-2026-02-12,thinking-token-count-2026-05-13,context-management-2025-06-27,prompt-caching-scope-2026-01-05,mid-conversation-system-2026-04-07,advisor-tool-2026-03-01,advanced-tool-use-2025-11-20,effort-2025-11-24,server-side-fallback-2026-06-01,fallback-credit-2026-06-01,extended-cache-ttl-2025-04-11,cache-diagnosis-2026-04-07
```

> 后续 Fable/Opus/Haiku Body 契约与 2.1.280 端点见 [profile-body-and-endpoints.md](./profile-body-and-endpoints.md)；错误矩阵与必需测试见 [profile-upgrade-verification.md](./profile-upgrade-verification.md)。
