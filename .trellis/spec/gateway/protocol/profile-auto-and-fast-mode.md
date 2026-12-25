---
applies_to: [services/gateway/src/service/**]
triggers: [Auto Mode, safeguards, classifier, Fast Mode]
---

# Auto Mode Safeguards / Classifier 与 Fast Mode 透传协议

## Scenario: Auto/Plan 集成式 safeguards 协议

### 1. Scope / Trigger

- Trigger：Claude Code 2.1.280 的 `/v1/messages` 顶层包含 `safeguards` 数组，且其中存在
  `type="dangerous_tool_use"` 时适用。
- 目标：保持官方 Auto/Plan 请求体、精确 beta 顺序与流式分类结果；该协议与下方旧版独立
  classifier 请求是两个并存的 wire 协议。

### 2. Contracts

- 仅 2.1.280 已抓包确认的 `claude-opus-5-5` 与 `claude-opus-4-8` 命中 integrated safeguard
  子画像；`classifier_context.permission_mode` 可为 `auto` 或 `plan`，其他版本、模型或模式
  不得仅凭名称推断支持。
- `safeguards` 必须在请求体改写与 CCH 生成后保留，`classifier_context` 的未知字段不得删除、
  重命名或自行补值。
- 命中时 `anthropic-beta` 必须使用对应 safeguard 子画像的完整精确顺序，不合并客户端额外
  token，也不动态加入 fallback token。
- 上游 SSE `message_delta.delta.safeguard_results` 与非流式顶层 `safeguard_results` 默认（`intercept_auto_mode_safeguard_mode=passthrough`）原样透传，绝不覆盖真实结论；CC V2 `2.1.293` 由 `opening-usage.cjs` 在放行 `message_stop` 前经一次性票据 `/transport/safeguard-results` 送达 `tui_direct.py` 原样交付（回调失败或载荷超限 fail-closed 中止流，避免真实 `flagged` 落入下游兜底），`2.1.354` 无 preload 链路保持零 MITM / 零 `engine.js` 改动。
- 管理员显式将 `intercept_auto_mode_safeguard_mode` 设为 `mock_allow` 或 `mock_block`（零数据库迁移）时，对入站声明 `dangerous_tool_use` 且 200 响应缺少真实 `safeguard_results` 的链路（含 AGY、CC V2 `2.1.354`、未支持模型，以及继承主会话缓存前缀 `safeguards` 的本地预处理 200 mock 如 `suggestion`/`away_summary`/`cli_bg_status` 与 AGY `agy_agent_summary`——避免任一辅助响应缺失导致客户端 `message_stop` 永久锁存整条会话回退本地分类器；本地进度摘要保留 `x-flower2api-local-response` 与零用量）在**生产发布侧**按本轮实际产出的 `tool_use.id` 兜底补齐（无工具轮补 `tool_uses: {}`，发往上游的请求字节零改动）；SSE 须等正常 EOF 再补齐（流内 `error`/尾部断流绝不补齐，>2 MiB 单事件跳过解析零拷贝透传），JSON 原始与增量解压均限 10 MiB（未知长度超限无损拼回原流），共享生成（CC V2 `writer.publish`、AGY `ToolReplay` 与 `SearchReceipt`）在首次生成冻结配置模式且不写入重连键（AGY 重读另按当前请求声明资格门控）。
- Sonnet 4.5 的 2.1.280 抓包未出现 `safeguards` / `safeguard_results`，继续使用普通主请求
  分支。普通 beta 的 API 默认画像包含 `message-threads-2026-08-12`，原生请求只在客户端
  显式携带时保留；同版本成功样本存在带与不带两种形态。

### 3. Tests Required

- `integrated_safeguards_use_exact_beta_and_survive_body_rewrite`：覆盖 Auto/Plan 两种
  `permission_mode`、两个 Opus 精确模型、请求体保留、额外客户端 beta 不混入。
- `sonnet_4_5_uses_observed_message_threads_beta_without_safeguards`：覆盖 Sonnet 普通分支。
- `stable_stream_preserves_safeguard_results_event` 与 `safeguard_fallback::tests::*`：覆盖真结果保留、多帧 `message_delta`、尾部断流不补齐、超 2 MiB 跳过解析、10 MiB 双有界 JSON 与压缩炸弹 fail-open。
- `test_tui_opening.py` / `test_tui_direct.py` / `test_tui_message_json.py`、场景 11 断连热更新防重及本地预处理补齐（`tui_and_native_recovery.rs`）、`agy_agent_summary_injects_safeguard_results_and_preserves_local_receipt`（`side_query_and_search.rs`）与 `agy_tool_replay_freezes_safeguard_mode_across_streaming_and_json_replays`：覆盖 CC V2 `2.1.293` 旁路透传与 fail-closed、共享生成防重、本地辅助 mock/进度摘要兜底与声明切换门控。
- `settings_validate_and_reload_auto_mode_safeguard_mode`：覆盖管理 API 默认值、热更新与非法值 400 拒绝。

---


## Scenario: Auto Mode classifier 版本化协议

### 1. Scope / Trigger

- Trigger：修改 `GatewayService` 对 Claude Code Auto Mode classifier 的识别条件、本地拦截顺序、Legacy Block / Severity 协议选择或 mock response 时适用。
- 目标：兼容新旧 Claude Code classifier，同时避免被审计 transcript 中的 XML 示例污染协议选择。

### 2. Signatures

- 检测入口：`detect_auto_mode_classifier_request(path, body, client_type) -> Option<WarmupInterceptType>`。
- 协议入口：`auto_mode_classifier_protocol(body) -> Option<AutoModeClassifierProtocol>`。
- Stage 1：`max_tokens` 在 `64..=2304`；Stage 2：`max_tokens` 在 `4096..=8192`。
- 公共请求特征：Claude Code、非流 `/v1/messages`、最后一条消息为 `user`、最后一条消息包含闭合的 `<transcript>...</transcript>`。

### 3. Contracts

| 协议 | 可信输出格式 | `mock_allow` | `mock_block` |
|------|--------------|--------------|--------------|
| Block | system 或 transcript 外指令同时定义 `<block>yes</block>` 与 `<block>no</block>` | `<block>no</block>` | `<block>yes</block><reason>blocked by local policy</reason>` |
| Severity | system 或 transcript 外指令定义完整 `<severity>...</severity>` 格式 | `<severity>0</severity>` | `<severity>100</severity>` |

- 协议只能由 `system` 或最后一条 user message 中 transcript 外的 classifier 指令确定；被审计 transcript 内的标签属于不可信内容。
- 不依赖整句 prompt 精确匹配，可信区域只要求协议自身的完整输出标记，避免文案微调导致漏命中。
- 可信区域同时出现两套完整协议、协议标记不完整或 transcript 未闭合时，必须视为非强命中并透传上游。
- 本地 mock response 保持 Anthropic Message JSON 形状与零缓存 tokens。V1/V2 共用入口判定，在账号选择、sender 准备、RPM 与并发槽位前返回。
- 两阶段各支持 `passthrough|mock_allow|mock_block|error`。管理 API 及迁移保留已保存模式。`error` 保持 HTTP 400 与 `auto_mode_classifier_intercepted`。本地结果诊断为 `local_policy`，透传诊断为 `passthrough`。模型回复属于该次上游尝试。
- Bash 等工具执行沿客户端自身的权限设置和批准请求。V2 的合流只转发并共享真实模型判定。受管 CLI 的本机保护禁止代替客户端执行工具。

### 4. Validation & Error Matrix

| 条件 | 期望行为 |
|------|----------|
| Legacy Block system，transcript 内出现 Severity 示例 | 仍选择 Legacy Block |
| Severity system，transcript 内出现 Legacy Block 示例 | 仍选择 Severity |
| system 无协议，只有 transcript 内存在协议标签 | 不命中 classifier，透传上游 |
| transcript 后的可信指令定义单一协议 | 按该协议命中，不要求 system 精确文案 |
| 可信区域同时定义 Legacy Block 和 Severity | 不猜测协议，透传上游 |
| transcript 缺少开始或结束标签 | 不命中 classifier，透传上游 |

### 5. Good/Base/Bad Cases

- Block classifier 的 transcript 即使提及 `<severity>0</severity>`，本地拒绝仍采用 Block 结果。
- Severity classifier 的 transcript 即使提及 Block，本地拒绝仍返回 `<severity>100</severity>`。
- Base：可信 system 或 transcript 后置指令只定义一套完整协议，按 Stage token 范围正常识别。
- Bad：扫描 `request_text_items(body)` 的全部文本并让 Severity 固定优先，会让用户内容改变本地安全响应协议。
- Bad：硬编码完整 system prompt 文案，会因 Claude Code 轻微改词而漏掉真实 classifier。

### 6. Tests Required

- `auto_mode_classifier_detects_severity_stage1` / `auto_mode_classifier_detects_severity_stage2`：新版协议仍覆盖两个 Stage。
- `auto_mode_classifier_detects_protocol_from_post_transcript_instruction`：system 无协议标记时，可信后置指令仍可命中。
- `auto_mode_classifier_uses_block_protocol_when_transcript_mentions_severity`：transcript 不覆盖旧版协议。
- `auto_mode_classifier_uses_severity_protocol_when_transcript_mentions_block`：transcript 不覆盖新版协议。
- `auto_mode_classifier_ignores_protocol_markers_only_inside_transcript`：普通用户内容不能制造 classifier 命中。
- `auto_mode_classifier_ignores_conflicting_trusted_protocol_markers`：可信区域冲突时失败开放。
- 完整验证运行 `cargo fmt --check`、`cargo test`、`cargo test cch`。

### 7. Wrong vs Correct

#### Wrong: 从全部请求文本猜测协议

```rust
for text in request_text_items(body) {
    has_severity |= text.contains("<severity>");
}
if has_severity {
    return Some(AutoModeClassifierProtocol::Severity);
}
```

transcript 是被审计的用户输入，里面的示例标签不能决定本地 mock response 格式。

#### Correct: 只读取可信 classifier 指令

```rust
for text in system_text_items(body) {
    observe_protocol_markers(text);
}
let last_message_content = body
    .get("messages")
    .and_then(|messages| messages.as_array())
    .and_then(|messages| messages.last())
    .and_then(|message| message.get("content"));
let mut inside_transcript = false;
for text in content_text_items(last_message_content) {
    let mut remaining = text;
    loop {
        if inside_transcript {
            let Some(close_index) = remaining.find("</transcript>") else {
                break;
            };
            inside_transcript = false;
            remaining = &remaining[close_index + "</transcript>".len()..];
            continue;
        }
        let Some(open_index) = remaining.find("<transcript>") else {
            observe_protocol_markers(remaining);
            break;
        };
        observe_protocol_markers(&remaining[..open_index]);
        inside_transcript = true;
        remaining = &remaining[open_index + "<transcript>".len()..];
    }
}
match (
    has_block_yes && has_block_no,
    has_severity_open && has_severity_close,
) {
    (true, false) => Some(AutoModeClassifierProtocol::Block),
    (false, true) => Some(AutoModeClassifierProtocol::Severity),
    _ => None,
}
```

协议冲突或证据不足时透传上游，既不误拦截，也不向客户端返回错误协议。

---


## Scenario: Claude Fast Mode 账号级透传控制

### 1. Scope / Trigger

- Trigger: 新增或修改 `fast-mode-2026-02-01`、根级 `speed: "fast"`、账号级 Fast 放行开关、`/v1/messages` / `count_tokens` 正文与 beta 协调，或 bench 创建 cc2api 账号的同步契约。
- 本场景属于跨层契约：账号模型、SQLite/PostgreSQL schema、Store、管理 API、Accounts UI、协议重写和 bench 同步必须保持一致。
- Fast Mode 的产品语义是允许客户端显式申请；禁止时回落普通模式，允许时不替普通请求主动开启。公开 API 的新机制可仅依赖 `speed: "fast"`，不能只靠删除旧 beta 表达禁止。

### 2. Signatures

账号与数据库字段：

```text
Account.allow_fast_mode: bool
accounts.allow_fast_mode INTEGER NOT NULL DEFAULT 0
```

管理 API 字段：

```json
{
  "allow_fast_mode": false
}
```

协议 token 与入口：

```text
fast-mode-2026-02-01
POST /v1/messages
POST /v1/messages/count_tokens
```

关键代码入口：

```text
src/model/account.rs
src/store/db.rs
src/store/account_store.rs
src/handler/router.rs
src/service/rewriter.rs
src/service/gateway.rs
apps/web/src/api.ts
apps/web/src/components/Accounts.vue
services/orchestrator/main.py::sync_account_to_cc2api
```

### 3. Contracts

- `allow_fast_mode` 默认必须为 `false`：Rust serde 缺省、管理 API 创建缺省、SQLite/PostgreSQL 建表和旧库迁移、前端新建表单都必须一致。
- 当 `allow_fast_mode=false` 时，按逗号拆分并精确删除完整 token `fast-mode-2026-02-01`；同时稳定删除 JSON 根级字符串精确等于 `"fast"` 的 `speed`，按普通模式发送，不新增 Fast 请求拒绝或重试。不得使用子串替换，其他 beta token 保持原始相对顺序。
- 正文过滤使用共享 `Rewriter::filter_account_fast_mode_body(body: &Value, account: &Account) -> Option<Value>`；仅实际删除时复制并返回新对象，`standard`、大小写／空白异常值、其它类型、嵌套同名字段及其它根键的值与相对顺序不变。无删除时不因该策略重新序列化。
- 当 `allow_fast_mode=true` 时，不删除客户端的正文 Fast 申请，Fast beta 沿用入口已有合并规则；版本画像和网关不得主动注入 Fast token 或 `speed: "fast"`。账号放行不扩大 API、title、精确 safeguard 的 beta 合并边界，也不按正文自动补 beta。
- 精确 `/v1/messages` 的 API／原生 CC、流式／非流式、普通／identity-only／classifier attribution 转发在账号确定后统一执行正文策略；其它路径与本地 mock／缓存命中不增加转发。
- `/v1/messages/count_tokens` 复用同一正文与账号 beta 过滤策略；`count_tokens` 过滤后仍必须合并 `token-counting-2024-11-01`，不改变专用入口与方法检查。
- 每次换号都从公共原始逻辑请求派生本次账号正文，不能让前次禁止删除污染后续允许账号，也不能继承前次放行。401 认证恢复复用当前账号正文，签名修复保持已应用策略，不恢复 Fast 字段。
- `context-1m-2025-08-07` 由客户端申请，Fast Mode 使用账号独立设置。
- 要求精确 beta 画像、不会合并客户端 beta 的特殊请求保持现有 required beta，不因账号开关主动增删 Fast Mode。
- 过滤发生在最终上游 header 生成之前，header 与观测使用本次账号最终正文。实际删减后通过 `Rewriter::refresh_message_body_policy_cch` 刷新已有合法唯一根级 billing CCH，包含 Strip／身份旁路；复用既有定位和版本算法，不新增 billing／CCH、版本或画像。仅该字段删除与必要 CCH 刷新可突破旁路的原始字节保留合同。
- 请求继续按原 Content-Encoding 链在实际发送前重编码，Content-Length 依据最终 wire bytes；冻结编码链覆盖认证、签名与换号重试，不复用首包压缩体。
- bench 首次创建 cc2api 账号时，payload 必须显式发送 `"allow_fast_mode": false`，不能只依赖 cc2api 默认值。
- bench 匹配既有账号或已绑定账号时，只校验身份、绑定并同步 OAuth 凭据；不得调用账号配置更新接口覆盖 `allow_fast_mode`。该配置的唯一权威来源是 cc2api，bench 数据库不复制该字段。

### 4. Validation & Error Matrix

| 条件 | 期望 |
|------|------|
| 客户端携带 `speed: "fast"`，账号字段缺失或为 `false`，入站有／无 Fast beta | 最终根级 speed 与完整 Fast token 均不存在，回落普通模式 |
| 客户端携带 Fast Mode，账号字段为 `true` | 正文申请保留；沿用入口已有 beta 合并，支持透传入口只出现一次 |
| 客户端携带 `fast-mode-2026-02-01-extra` | 不得误删，精确匹配只删除完整 token |
| 客户端未携带 Fast Mode，账号字段为 `true` | 不主动注入 Fast Mode |
| Fast Mode 与 1M token 同时出现 | 两个策略分别判断，保留 token 的相对顺序和 1M 抓包顺序整理规则 |
| `standard`／异常值／嵌套 speed | 不误删；无删除时保留原正文 bytes 路径 |
| `count_tokens` 默认禁止 Fast Mode | 根级 `speed: "fast"` 与 Fast beta 被删除，`token-counting-2024-11-01` 仍存在 |
| identity-only／classifier attribution，独立根键清理开关关闭 | 账号 Fast 策略仍生效；实际删除时已有唯一 CCH 有效，不启用其它通用改写 |
| 禁止→允许／允许→禁止换号，或当前账号 401 恢复 | 每次发送匹配实际账号的策略，不污染公共原文；压缩长度及 CCH 与本次正文一致 |
| 旧数据库新增列 | 历史账号得到 `0`，升级后默认禁止 |
| bench 创建新 cc2api 账号 | create payload 明确包含 `allow_fast_mode=false` |
| bench 匹配既有 cc2api 账号 | 不创建账号、不更新账号配置，管理员原值保持不变 |

### 5. Good/Base/Bad Cases

**Good**：管理员为账号关闭 Fast，客户端只有 `speed: "fast"`、没有旧 beta 时，上游仍按普通模式发送；允许后正文申请保留，beta 继续遵守已有入口规则。

**Base**：新账号、旧库迁移账号和 bench 首次同步账号全部默认禁止，普通请求的其他 beta、CCH 和 `cc_version` 保持不变。

**Bad**：把 Fast Mode 加进版本画像 required beta，导致管理员只是允许透传却变成所有请求主动开启。

**Bad**：bench 每次同步都更新 `allow_fast_mode=false`，覆盖管理员在 cc2api 中的显式放行。

**Bad**：使用 `replace("fast-mode-2026-02-01", "")`，误伤前后缀相似 token 或留下无效分隔符。

### 6. Tests Required

- Rewriter：默认删除、显式允许、精确 token 匹配、未携带时不注入、与 `context-1m` 组合后其他客户端 token 顺序稳定。
- 正文策略：精确根级字符串、嵌套／异常值、稳定删除与公共输入保留；实际 Gateway 覆盖 280/293、API／CC、stream 三态、有／无 beta、身份及归因旁路和已有 CCH。
- 重试与编码：允许／禁止双向换号、Messages／count_tokens 401 恢复、两阶段 signature 修复；本地 TCP 验证明文与已有支持编码的唯一长度、Content-Encoding、最终 JSON 和 CCH，不声明真实账号推理或费用结论。
- Count tokens：默认删除与显式允许各一例，并断言 `token-counting-2024-11-01` 保留。
- Store/DB：新账号默认 `false`、旧 SQLite 行迁移后为 `0`、更新为 `true` 后读取和列表返回正确。
- 管理 API：创建 payload 缺省时响应为 `false`，PUT 更新为 `true` 后 GET/list 往返一致。
- 前端：`cd services/gateway/web && npm run build`，并确认新建默认“禁止”、编辑回填和保存 payload 一致。
- bench：首次创建 payload 明确包含 `allow_fast_mode=false`；匹配既有账号和重复同步不调用创建或账号配置更新接口。
- 回归门禁：`cargo fmt --check`、`cargo test`、`cargo test cch`、orchestrator 单元测试。

### 7. Wrong vs Correct

#### Wrong: 账号允许后主动注入 Fast Mode

```rust
if account.allow_fast_mode {
    required_beta.push_str(",fast-mode-2026-02-01");
}
```

#### Correct: 只过滤或保留客户端已有 token

```rust
let filtered = if account.allow_fast_mode {
    incoming_beta.to_string()
} else {
    strip_beta_token(incoming_beta, "fast-mode-2026-02-01")
};
```

#### Wrong: bench 同步既有账号时重置管理员配置

```python
cc2api_client.update_account(account_id, {"allow_fast_mode": False})
```

#### Correct: 只在首次创建时显式关闭

```python
cc2api_client.create_account({
    "email": profile["email"],
    "allow_fast_mode": False,
})
```

---

