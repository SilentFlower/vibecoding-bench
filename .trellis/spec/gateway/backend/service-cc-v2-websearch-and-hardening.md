---
applies_to: [services/gateway/src/service/tui_*.rs, services/gateway/src/service/gateway.rs]
triggers: [Claude V2 WebSearch, 拒答落盘, 502热接管, away_summary]
---

# CC V2 交互式 WebSearch 与可靠性加固

## Scenario: Claude V2 交互式 WebSearch

### 1. Scope / Trigger

- 适用于 Claude V2 的公开 Messages 独立搜索。账号选择、模型和网络许可沿现有 V2 入口。

### 2. Signatures

- `POST /v1/messages` 接收唯一工具 `{"type":"web_search_20250305","name":"web_search"}` 和一条文本用户消息。查询支持 Claude Code 原版的 `Perform a web search for the query: ` 前缀。
- `max_uses` 为可选正整数。`allowed_domains` 与 `blocked_domains` 是互斥的可选域规则数组。规则可以是域名或带路径前缀的域名。`*` 可放在路径中。`stream` 决定公开 JSON 或 SSE。[Claude 域过滤契约](https://platform.claude.com/docs/en/agents-and-tools/tool-use/server-tools#domain-filtering)

### 3. Contracts

- 主体、公开会话和已登记的 V2 账号用于搜索选号，网关仍核验当前入口授权。已登记原轮的搜索使用独立的原生执行身份，原轮工具组继续等待外层回执。
- 受管内层 PTY 消费本次标记后经原版 `$.tool.call` 执行 WebSearch。发送器只许可一次相同模型、查询和冻结工具声明的原生模型 HTTPS。普通进程仍按原权限向客户端交付工具。
- 搜索结果使用原版回执的真实标题和 URL。`2.1.293`/`2.1.321` 的原始响应观察由受信原进程在放行终帧前交付；`2.1.354` 脱离 `BUN_OPTIONS --preload`，正常/零搜索直接核对原版结构化回执的真实 `srvtoolu_*` ID 与次数，优先经本会话回环 OTLP `/v1/logs`（按同 `request_id` 绑定）取得精确 6 项 token，OTLP 缺席时置 `opening_usage_placeholder` 仅回报 `server_tool_use`（网关在流式与 JSON 均记为未知而非虚构 0 token）；缺失真实 `srvtoolu_*` ID 的工具错误 fail-closed 返回 502，上游 HTTP 400/403 在 `/web-search-result` 短等 OTLP 以保留策略封禁证据。账号发送器核对本轮已经开流的单次 HTTPS 票据，对照回执的搜索次数与上限。
- 域规则原样送入原版工具。公开来源按规范化主机名及路径复核。域名按完整标签匹配子域。路径按分段边界匹配，并核对路径中的通配符和 URL 点段归一化。
- `server_tool_use.id` 和对应 `web_search_tool_result.tool_use_id` 相同。成功空结果的 `content` 为数组。原始工具错误以 `web_search_tool_result_error` 交付。
- 原版 CLI 在 `toolUseResult.results` 中同时使用字符串记录模型摘要和工具错误。错误码取自本轮已配对的原始 `web_search_tool_result_error`。成功空结果保留原工具 ID 及空数组。`searchCount` 记录 CLI 观察到的工具调用数，公开 `usage.server_tool_use.web_search_requests` 优先保留本轮上游的计量。
- 公开 JSON 和 SSE 按同轮原始响应的块顺序交付真实文本及工具结果。`auto` 零次搜索带有真实模型文本时，输出文本块及零搜索用量。显式要求工具调用的请求依照声明核对调用次数。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 空查询、非独立工具、无效域规则、域列表冲突、无效次数或禁用调用 | 400，`invalid_web_search`，零新增模型提交 |
| 原账号超出当前入口授权或归属有歧义 | 沿 V2 账号或会话门禁拒绝 |
| 模型 HTTP 失败 | 经原 V2 上游错误路径交付状态 |
| `auto` 零次搜索且本轮含有效文本 | 200，保留真实文本及零搜索用量 |
| 原版回执缺失、工具未完成、错绑、违反强制调用或报告的尝试超过允许次数 | 502 |
| 实际工具错误 | 按发送票据保留已核验的工具调用 ID 和错误码，支持上游省略 `request-id` |
| 客户端取消 | 收回搜索进程许可。原会话按原工具处理路径继续 |

### 5. Scenarios and Examples

- 原版 Claude Code 的外层 `WebSearch` 调用发出独立搜索请求。搜索结果返回后，外层以原 `tool_use_id` 把工具结果交回主会话。
- 本轮 `auto` 由原版 CLI 返回零次搜索时，外层收到模型写出的正文和 `web_search_requests: 0`，沿用原工具续轮。
- 请求允许 `example.org` 时，保留 `docs.example.org` 的来源。对后缀相似的 `example.org.evil.test` 应声明它自己的完整来源域。
- 请求允许 `example.org/blog` 时，保留 `example.org/blog/pty-proof`。请求禁止 `example.org/blog/*` 时，排除该目录下的来源。
- 同时提交两种域列表会被拒绝。保留本次需要的那一种约束后重试。

### 6. Tests Required

- `images/account/test_tui_websearch.py` 核对独立声明、调用归属、次数、域路径和非流式聚合。`images/account/test_tui_direct.py` 核对原生回包票据的开流、错绑和重复回执。
- `deploy/flower2api/verify_tui_websearch_pty.py` 用固定版的外层和内层真实 PTY、公开网关及仅回环的 TLS 夹具，核对账号、模型、原生请求次数、零次和有搜索时的文本、两种响应、路径过滤、`request-id` 缺省时的工具错误、取消和普通 Read 续轮。


## Scenario: CC V2 拒答落盘、活轮孤儿回收、502 热接管与 `away_summary` 隔离（v1.60.0–v1.60.18）

### 1. Scope / Trigger

- Trigger：CC V2 拒答 SSE 漏记封禁与诊断阶段失真；繁忙账号孤儿回执无法收口或 send 502 后陷入 `204 → 503 → cancel` 自锁；切号后子代理归属歧义与辅助轮并发冲突；`away_summary` 污染主会话或破坏前缀缓存。
- 实现依据：`services/gateway/src/service/{session_policy_block.rs,tui_sender_response.rs,diagnostics.rs,tui_native_drain.rs,tui_receipt_recovery.rs,tui_sender.rs,runtime_transport.rs,gateway.rs,gemini.rs}`、`services/gateway/src/store/settings_store.rs`、`services/gateway/src/handler/router.rs`。

### 2. Signatures

- `session_policy_block::PolicyRecorder`；`tui_native_drain::{LIVE_TURNS, LiveTurn, is_turn_live(id: &str) -> bool, confirm_recovery(...)}`。
- `gateway.rs` / `gemini.rs`：`is_tui_away_summary(...)`、`MessagesAuxiliary::AwaySummary`、`WarmupInterceptType::AwaySummary`。
- 设置键（热生效）：`intercept_warmup_away_summary_enabled: bool`（默认 `false`）。
- 正文上限常量：`request_body_codec::INGRESS_BODY_LIMIT = 100 * 1024 * 1024`、`tui_sender::OUTBOUND_BODY_LIMIT = 128 * 1024 * 1024`。

### 3. Contracts

- **拒答流先封禁后回帧与诊断阶段**：`tui_sender_response.rs` 在 200 SSE `ErrorEvent` 路径先经 `PolicyRecorder` 持久化会话策略封禁，再返回网关投影清洗后的错误帧；`diagnostics.rs` 将 HTTP 200 SSE 会话策略拒绝的诊断阶段统一归类为 `upstream_body`。
- **进程内活轮追踪与按会话孤儿回收**：`tui_native_drain.rs` 维护进程内引用计数 `LIVE_TURNS` / `LiveTurn`（在 DB 提交/CAS 前登记、drop 时递减）；`tui_receipt_recovery.rs` 逐会话探测改用 `is_turn_live(&row.id)` 与 `tui_config` 锁，避免繁忙账号上已无活轮的孤儿回执长期阻塞。`tui_sender.rs` 按 `(principal_id, session_id)` 判定 `receipt_idle`，`runtime_transport.rs` 解除非 V2 `active` 计数对 `receipt_idle` 的阻断。
- **send 502 热接管、409 解锁与故障分类**：send 阶段遇节点隧道 502 导致旧网关轮已退场（`!is_turn_live(&row.id)` 且 `row.version != UNDELIVERED`），而同绑定远端活体进程仍等待原工具组（`kind=continuation`）时，`confirm_recovery` 允许经既有 SQLite 原子 CAS 接管热续轮，保留热会话缓存并消除 503 自锁；`receipt_mismatch` 场景解除 409 自锁；绑定读取超时/传输故障归类为 `ReadinessUnverified` 而非 `BindingUnverified`。
- **切号子代理消歧与辅助轮重试**：多账号存在开放轮时，`tui_native_drain.rs` 以未过期的 `gateway_session_bindings` 联表当前开放 V2 轮次消歧，避免被 `LIMIT 2` 截断。可重选且非固定归属的辅助轮遇 `SchedulingConflict` 允许在原期限内最多重试 4 次并跟随已提交会话绑定。
- **`away_summary` 对称隔离与开关**：CC 与 AGY 网关对称识别 `is_tui_away_summary`（精确全文模板），归类为 `MessagesAuxiliary::AwaySummary`：解绑主会话、跳过工具续轮及进度/子代理提示；当 `intercept_warmup_away_summary_enabled=true` 时经 `WarmupInterceptType::AwaySummary` 在准入前本地拦截返回，默认 `false` 透传（CC V2 透传复用 `SUGGESTION_SESSION_PREFIX` 保持滚动升级兼容且开关独立）。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 200 SSE 流内出现策略拒答错误帧 | 先落盘会话封禁再发清洗错误帧，诊断阶段记 `upstream_body` |
| send 502 后 `!is_turn_live`、`version != UNDELIVERED` 且远端活进程等原工具组 | 首个重试经 `confirm_recovery` 原子 CAS 接管热续轮；并发败者拒绝 |
| 绑定读取超时或传输故障 | 归类 `ReadinessUnverified`（503），不误判 `BindingUnverified` |
| `intercept_warmup_away_summary_enabled=true` 且命中 `is_tui_away_summary` | 本地拦截返回，不占上游配额、不触碰主会话 |
| `intercept_warmup_away_summary_enabled=false` 且命中 `is_tui_away_summary` | 解绑主会话独立透传（AGY V2 可进只读 Shadow Fork） |

### 5. Scenarios and Examples

- 正常：远端隧道瞬断 502 导致旧网关请求句柄退出但远端 CLI 仍在等待原工具回执，客户端重试同一回执后 `confirm_recovery` 原子接管并直接命中热会话缓存。
- 边界：同账号同时存在主对话与另一会话的已失踪孤儿回执，`is_turn_live` 仅保护真实在途轮次，孤儿回执按会话粒度迅速回收。
- 错误用法：仅靠账号全局 `active_count == 0` 判断是否允许回收回执，或把 `away_summary` 留在主会话工具续轮路径中。正确处理：按 `(principal_id, session_id)` 与进程内 `LIVE_TURNS` 判定可回收性，且将 `away_summary` 彻底解绑出主会话工具链。

### 6. Tests Required

- `services/gateway/src/service/tui_native_drain.rs`（含 `confirm_recovery_reclaims_dropped_turn_on_live_continuation_and_blocks_concurrent_loser`）、`tui_receipt_recovery.rs`、`gateway_rate_limit_tests.rs`、`session_policy_block.rs`、`runtime_transport.rs`、`diagnostics.rs`：覆盖 `LIVE_TURNS` 生命周期、CAS 热接管与并发互斥、拒答落盘与 `upstream_body`、`ReadinessUnverified`、子代理消歧、辅助轮 4 次重试及 `away_summary` 开关正反路径。

