---
applies_to: [services/gateway/src/service/rewriter.rs]
triggers: [currentDate, 流式选择, beta多值, Git用户名提醒]
---

# Messages 规范化、currentDate 治理与提醒边界

## Scenario: Claude Code currentDate 风险治理

### 1. Scope / Trigger

- Trigger: Claude Code 在非官方 `ANTHROPIC_BASE_URL`、代理、网关或中国时区画像下改变自动上下文中的 currentDate 标记。
- 该场景属于跨层契约：`/v1/messages` body 改写、settings、管理 API、前端设置页、telemetry 清洗和日志策略必须一致。
- 默认行为必须低风险：只观测和 telemetry 清洗；只有管理员显式选择 `normalize` 时才改写请求体。

### 2. Signatures

关键代码入口：

```text
src/service/rewriter.rs
src/service/gateway.rs
src/service/telemetry.rs
src/handler/router.rs
src/store/settings_store.rs
src/store/db.rs
apps/web/src/components/Settings.vue
```

关键 setting：

```text
settings.claude_code_context_sanitizer_mode = off | report_only | normalize
```

### 3. Contracts

请求体治理契约：

- 仅对 `ClientType::ClaudeCode` 的 `/v1/messages` 改写链路生效；普通 API 客户端不触发。
- 只扫描 Claude Code 自动上下文位置：`system` text、`system[] .text`、带上下文 marker 的 `messages[].content` text、多 text block 中首个上下文 block。
- `report_only` 只记录脱敏摘要，不修改 body；`normalize` 才把命中句式统一为 `Today's date is YYYY-MM-DD.`。
- 规范化必须发生在最终 CCH / `cc_version` 刷新前，避免 hash 和 billing header 基于旧文本计算。
- 支持日期分隔符 `-` 和 `/`，但同一句中年月、月日分隔符必须一致。

currentDate 撇号契约：

```text
Today['\u{2019}\u{02BC}\u{02B9}\u{2032}]s date is YYYY[-/]MM[-/]DD.
```

已知变体：

| 字符 | 码点 | 日志类别 |
|------|------|----------|
| `'` | U+0027 | `ascii` |
| `’` | U+2019 | `right_single_quote` |
| `ʼ` | U+02BC | `modifier_letter_apostrophe` |
| `ʹ` | U+02B9 | `modifier_letter_prime` |
| `′` | U+2032 | `prime` |

日志和 telemetry 契约：

- currentDate finding 日志只能包含 `mode`、`action`、`path`、`date_separator`、`apostrophe_variant`、`text_len`、短 hash、`client_type`，禁止输出完整 prompt、system 或 request body。
- telemetry sanitizer 必须清洗非官方 `base_url` / `gateway` / `proxy` key/value 痕迹。
- 官方 Anthropic host 值允许保留：`anthropic.com`、`api.anthropic.com`、`claude.ai`、`console.anthropic.com` 及其子域。

### 4. Validation & Error Matrix

| 条件 | 期望 |
|------|------|
| `claude_code_context_sanitizer_mode` 是未知值 | `/admin/settings` PUT 返回 BadRequest，不刷新热路径 |
| mode=`off` | 不扫描、不打 finding 日志、不改写 body |
| mode=`report_only` 且命中 currentDate | 输出脱敏 warning，body 字节语义不变 |
| mode=`normalize` 且命中 `Todayʹs date is 2026/06/30.` | 改为 `Today's date is 2026-06-30.` |
| 非 Claude Code 客户端发送同样文本 | 不触发扫描或规范化 |
| 普通用户正文单 text block 包含 `Today's date is ...` | 不改写，避免误伤真实用户内容 |
| telemetry 中出现 `gatewayHost=https://internal.example` | 删除该字段 |
| telemetry 中出现 `baseUrl=https://api.anthropic.com` | 保留该字段 |

### 5. Good/Base/Bad Cases

**Good**：默认 `report_only` 上线，先通过脱敏日志确认 `date_separator` 和 `apostrophe_variant` 分布，再由管理员显式打开 `normalize`。

**Base**：中国时区下出现 `2026/06/30` 时，只在 `normalize` 模式改为 `2026-06-30`。

**Bad**：把所有用户消息中的 `Today's date is` 都替换，导致真实用户内容被静默修改。

**Bad**：只覆盖 `′` U+2032，漏掉 Claude Code 实际可能使用的 `ʹ` U+02B9。

**Bad**：在日志里输出完整 system prompt 或 request body，泄露工作目录、环境、token 或用户正文。

### 6. Tests Required

- `cargo fmt --check`
- `cargo test context_sanitizer`
- `cargo test telemetry_sanitizer`
- `cargo test`
- 涉及设置页时运行 `cd services/gateway/web && npm run build`
- 断言点：
  - 默认 settings 返回 `report_only`。
  - `report_only` 不修改 body。
  - `normalize` 覆盖 `'`、`’`、`ʼ`、`ʹ`、`′` 与 `YYYY/MM/DD`。
  - 规范化后 CCH 占位符被最终刷新。
  - API 客户端和普通用户正文不被误改。
  - telemetry 清洗非官方 base URL / gateway / proxy，同时保留官方 Anthropic host。

### 7. Wrong vs Correct

#### Wrong: 只匹配 ASCII 撇号

```text
Today's date is 2026/06/30.
```

这样会漏掉 `Todayʹs date is ...`，其中 `ʹ` 是 U+02B9，不是 U+2032。

#### Correct: 明确列出已知 Unicode 变体

```text
Today['\u{2019}\u{02BC}\u{02B9}\u{2032}]s date is YYYY[-/]MM[-/]DD.
```

#### Wrong: report_only 中改写请求体

```text
mode=report_only, action=normalize
```

#### Correct: report_only 只输出脱敏摘要

```text
mode=report_only, action=report_only, apostrophe_variant=modifier_letter_prime, date_separator=/
```

---


## Scenario: Messages 保留调用方流式选择

### 1. Scope / Trigger

- Trigger：修改 `/v1/messages` 的 API mimicry、原生 CC 正文改写或最终响应转发时适用。
- 同一请求的流式选择必须贯穿最终上游正文，不能因软件画像而把非流请求强制变成 SSE。

### 2. Signatures

- 入口：`POST /v1/messages`，JSON 顶层 `stream` 为可选布尔值。
- `detect_client_type` 按原始 UA 的 `claude-cli/`／`claude-code/` 前缀识别 CC，其余为 API；使用 cc2api APIKey 不决定客户端类型。
- 正文改写位于 `Rewriter`；响应由 `GatewayService` 转发实际上游协议，不新增聚合器、设置项或数据库字段。

### 3. Contracts

- API 与 CC 均保留 `stream=false`、`stream=true` 和字段缺省三种状态；缺省不补 true。
- API 画像的系统提示词、tools、默认模型参数与顶层字段排序继续执行，但排序不能额外生成 stream。
- false／缺省交给上游按非流默认处理，true 请求流式；Gateway 转发上游实际返回的 Content-Type 和正文，不自行把 JSON 转为 SSE。
- `Body::from_stream` 只描述 HTTP 字节传输，不能据此判断应用协议为 SSE。
- 最终 CCH 仍基于实际序列化正文计算。本项不增加 stream 类型纠正或非法值处理，沿用上游校验。

### 4. Validation & Error Matrix

| 调用方 stream | 最终上游字段 | 本地协议感知上游的响应 | 下游结果 |
| --- | --- | --- | --- |
| false | false | application/json | 完整 JSON Message |
| true | true | text/event-stream | 保留 SSE，包含 message_stop |
| 缺省 | 缺省 | application/json | 完整 JSON Message |

上述矩阵同时覆盖 API 与 CC。协议感知上游是 loopback 合成服务，不等于已对真实账号完成推理验证。

### 5. Scenarios and Examples

- 正常：普通 SDK 发送 `{"stream":false}`，改写后仍为 false，Gateway 返回上游完整 Message。
- 边界：请求省略 stream，最终正文仍无此字段；Haiku probe 的顶层顺序断言也不得要求额外 stream。
- 错误用法：因为 API 请求需要 CLI 画像就无条件补 `stream=true`，使非流调用方收到 SSE。
- 正确处理：软件画像适配与流式选择独立，直接保留调用方字段，让上游选择对应响应形式。

### 6. Tests Required

- `messages_rewrite_preserves_explicit_stream_preference`：260／280／293 × API／CC × false／true，通过公共改写入口断言最终序列化值。
- `messages_rewrite_preserves_missing_stream_preference`：相同版本与客户端矩阵断言缺省 stream 未被新增。
- `gateway_preserves_stream_preference_through_upstream_and_response`：真实 Gateway + loopback 上游，按上游实际接收参数选择 JSON／SSE；覆盖 API／CC × 三种状态，断言最终参数、Content-Type、完整 JSON 的内容和结束原因或 SSE 结束帧。
- Rust 格式检查与完整 `cargo test --locked` 必须通过；不以仅检查内部 Map 的测试替代出站／返回契约。


## 历史行为：Messages 固定顶层字段清理开关

`message_top_field_filter_enabled` 随旧 Claude 生成器退役。迁移 17 清除该键，管理 API 继续过滤旧客户端的提交。V1 和 V2 按各自的原生输入合同处理正文。count_tokens 使用自己的字段清理策略。


## Scenario: Messages beta 多值与查询参数规范化

### 1. Scope / Trigger

- Trigger：修改 Gateway 的重复 anthropic-beta 收集、Messages URL 的 beta query 或 count_tokens 共用入口时适用。
- 修复调用方等价 beta 集合因多行头而丢值，以及 beta=false 与追加的 true 并存；不改变账号能力或版本画像。

### 2. Signatures

- `extract_headers(headers: &HeaderMap) -> HashMap<String, String>` 为普通 Gateway 与 count_tokens 共用入口。
- `merge_anthropic_beta(required: &str, incoming: &str) -> String` 继续按逗号拆分、trim、精确去重并保留首次顺序。
- `upstream_url_with_base(upstream_base: &str, path: &str, query: &str) -> String` 构造通用出站 URL。
- `is_beta_query_key(key: &str) -> bool` 只执行一次解码后的精确键比较。
- `requires_upstream_beta_query(path: &str) -> bool` 只匹配精确 `/v1/messages` 与 `/v1/messages/count_tokens`；后者的专用发送入口仍由 `count_tokens_upstream_url_with_base` 固定唯一 `?beta=true`。

### 3. Contracts

- 仅 anthropic-beta 使用 `HeaderMap::get_all(...).iter()` 按同名值插入顺序合并全部可转字符串的值；头名大小写由 HeaderMap 处理，token 仍大小写敏感且完整匹配。
- 有效空 beta 保留“头存在”的语义；全部无法转字符串时跳过。其它头保留既有覆盖与非法字符串跳过策略，不新增 UA、request-id 或 Authorization 的逗号拼接规则。
- 收集后继续经过账号 1M／Fast 过滤和版本画像合并。1M 仍要求客户端携带且账号允许，并按画像放在 oauth 后；Fast 不主动开启。API、293 safeguard／title／后台窄表不因本修复扩大。
- 目标路径对解码后精确小写键 beta 归一成唯一 `beta=true`，替换首个同名项并删除后续重复；不存在则追加。只对键一次百分号解码，覆盖 false、空、无等号、编码同名与混合重复，不递归解码。
- 其它 query 片段及值的原始编码、大小写、顺序、空片段和重复保留；畸形或双重编码键若不精确匹配 beta，仍按其它原始片段保留。非目标路径不扩大改写，count_tokens 专用 URL 保持既有合同。
- 不建立全局 query 白名单，不以样本未出现为由删除未知扩展，也不把研究夹具的 synthetic_client_id 当作原生 CLI 必须删除的参数。
- 本修复只改头收集与 URL，不改 body、CCH、stream、R2 根键清理开关或 Session／探针／池优先级；没有新 setting、依赖或迁移。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| beta 拆成两行、重叠或有空白 | 有效 token 合并去重，首次顺序保留 |
| 交换两行，账号允许／禁止 1M 或 Fast | token 集合不再因覆盖丢失，能力过滤仍独立生效 |
| 两行 beta 在 API／title／safeguard／后台入口 | 沿用各自画像，不混入未允许的 token |
| 目标 query 缺 beta、false、空或重复冲突 | 最终只含一个 beta=true |
| 一次编码的 beta 键 | 与字面同名项共同归一 |
| 非 beta 原始片段／非目标路径 | 保留其原始形式及既有路径行为 |

### 5. Scenarios and Examples

- 正常：两行分别包含 1M 与普通 beta，合并后再按账号权限过滤；未知 token 相对顺序仍按首次出现，不承诺任意换行后最终字节完全相同。
- 边界：`x=%2f&%62eta=false&beta=true&x=%2F` 变为 `x=%2f&beta=true&x=%2F`，其它编码和重复值保留。
- 错误：只在缺少原始字面 beta=true 时追加，留下 false/true 冲突；或整条 URL 解析再序列化，改变其它原始参数。
- 正确：仅识别同名键并替换 beta 片段，不用 VM 重建全部 query 的行为替代本地兼容合同。

### 6. Tests Required

- `gateway_beta_headers_merge_before_account_filters`：实际 Gateway＋loopback 覆盖 280／293 普通重复头交换、重叠空段、头名大小写、相似 token、1M／Fast 允许和禁止；观察最终 beta 集合及既有已知 token 顺序。
- `gateway_beta_headers_preserve_special_and_api_profiles`、`gateway_beta_count_tokens_merges_before_account_filters`：实际 API、293 safeguard／title／后台和 count_tokens 验证窄画像／计数专用 beta 保留；其它单值头仍按原策略。
- `gateway_beta_query_normalizes_keys_and_preserves_raw_fragments`、`gateway_beta_query_preserves_non_target_paths`：实际上游 URI 覆盖缺省／true／false／空／无等号／重复／百分号同名键、畸形与双重编码、其它 raw 参数重复和空片段、非目标路径及 count_tokens 专用入口；不以中间 Map 断言替代。
- `gateway_beta_headers_preserve_empty_invalid_and_single_value_semantics`：实际区分空 beta 与缺头／非法值，验证其它单值头和入站认证过滤策略。
- R2 清理／Session（含边缘 SP／HTAB）、stream 三态与 CCH 回归、Rust 格式及全量测试通过；仅使用本地合成上游。
- 抓包事实仅保证已读取的 592 条原生 Messages，均为唯一 beta=true；280 已用七份原件复核，293 原件未读，不外推。


## Scenario: Git 用户名提醒替换的边界与字面量

### 1. Scope / Trigger

- Trigger：修改 Claude Code 原生消息的 Git 用户名提醒脱敏、匹配正则或账号显示名称替换时适用。
- 目标是只替换已有提醒内的用户名文本，保留提醒结束标签、相邻结构及账号名称原文；不扩大消息位置或日期 normalize 的处理范围。

### 2. Signatures

```rust
fn scrub_git_user_in_reminders(body: &mut serde_json::Value, replacement_name: &str)
```

- `rewrite_messages` 的 `ClientType::ClaudeCode` 分支传入 `Account.name: String`，API 注入分支不调用该处理。
- `SYSTEM_REMINDER_REGEX` 匹配完整 `<system-reminder>...</system-reminder>`；内部 `GIT_USER_REGEX` 为 `r"Git user:[ \t]*[^\r\n<]+"`。
- 使用现有 regex 依赖的 `NoExpand` 写入替换字符串，没有新依赖、配置或数据库字段。

### 3. Contracts

- 仅处理顶层 `system` 字符串及数组文本块；数组块存在 `cache_control` 键即跳过，包括值为 null 的情况。messages、tools 和提醒外文本保持原有边界。
- `Git user:` 后的可选空白限定为 SP／HTAB，用户名匹配遇到 CR、LF 或 `<` 即结束；不能吞掉同行结束标签、内嵌其它标签或下一行环境字段。
- 账号名称按字面量替换，`$1`、`$0`、`${name}`、`$$` 及 Unicode 不得按正则捕获组语义解释；不新增账号名称转义或字段校验策略。
- 替换仍发生在现有最终序列化与 CCH 封口之前；版本化 CCH 算法、请求编码、缓存、Session 和响应处理不变。
- 匹配仍按既有顶层位置与提醒标签进行，不额外推断文本来源；日期规范化模式及候选识别保持原有逻辑，R14-04 另行评估。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 用户名与 `</system-reminder>` 同行 | 替换名称，结束标签保留 |
| 相邻两段提醒或用户名后存在其它标签 | 每段仅替换用户名，邻接结构不丢失 |
| LF／CRLF／CR 换行、用户名为空并紧跟换行 | 保留原换行，不把下一行当作用户名 |
| 账号名包含 `$1`、`$0`、`${name}` 或 `$$` | 保留全部原字符 |
| 缓存块、提醒外文本、messages 或工具描述 | 不扩大替换 |
| 280／293 原生正文改写 | 提醒标签及名称正确，最终已有 CCH 有效 |

### 5. Scenarios and Examples

- 正常：`<system-reminder>Git user: caller</system-reminder>` 使用账号名 `合成$1账号` 后，得到 `<system-reminder>Git user: 合成$1账号</system-reminder>`。
- 边界：`Git user:` 后立即换行时，不消费下一行；缓存块继续保留其原文。
- 错误：`[^\n]+` 吞掉同行闭合标签；直接把账号名作为正则替换模板会展开美元表达式。
- 正确：将用户名匹配限制到行或标签边界，并按字面量传给替换函数：

```rust
GIT_USER_REGEX.replace_all(&caps[0], NoExpand(replacement.as_str()))
```

### 6. Tests Required

- `cargo test git_user`：同行闭合标签、相邻提醒、其它标签、美元表达式及 Unicode 名称、三种换行、空用户名、非目标位置及缓存块。
- `git_user_scrub_keeps_profile_cch_valid`：实际 Rewriter 正文链路验证 280／293 的完整提醒和最终 CCH，不以字符串局部断言代替封口校验。
- `cargo fmt --check`、`cargo test cch`、完整 `cargo test` 和 `git diff --check`；仅使用合成身份与资料，不新增正式抓包或模型效果结论。

