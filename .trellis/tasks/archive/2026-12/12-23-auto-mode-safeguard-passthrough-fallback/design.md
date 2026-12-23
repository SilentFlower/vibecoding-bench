# 技术方案设计：Auto Mode `safeguard_results` 真实透传与缺失兜底模拟

## 1. 现有约束与真实锚点

### 1.1 涉及模块与真实符号
- **CC V2 `2.1.293` 旁路采集与直发投影（`images/account/`）**：
  - `images/account/tui-mod/hooks/opening-usage.cjs`: `opening(body, request, signal, searchTicket, observation, ticket)`、`observe(frame)`、`transport(action, data)`
  - `images/account/tui_direct.py`: `DirectModel.{__init__, transport, permit, response, release_completed}`、`_Projection.{finish, final_usage}`
  - 现有复用点（零改动即兼容）：`images/account/tui_session.py:339-341`（`/transport/*` 自动校验 `transport_bearer` + `_cli_peer` 并分发到 `DirectModel.transport`）、`images/account/tui_messages.py:756`（`WireStep.observe` 透放 `message_delta` 扩展键）、`images/account/tui_message_json.py:89-99`（`MessageJSON.add` 自动将 `message_delta.delta` 所有合法键复制到非流式 JSON 顶层）、`services/gateway/src/service/tui_sender_response.rs:128-140`（非流式只局部替换 `id`，保留其余顶层字段）。
- **网关设置与配置（`services/gateway/`）**：
  - `services/gateway/src/service/gateway/config.rs`: `WarmupInterceptConfig`、`default_warmup_intercept_config`、`AutoModeClassifierMode`、`GatewayService::reload_warmup_intercept_config`
  - `services/gateway/src/service/gateway.rs`: 导出 `AutoModeSafeguardMode` 与子模块 `safeguard_fallback`
  - `services/gateway/src/handler/router.rs`: `get_settings`（L3095-3159）、`update_settings`（L3340-3406）
- **网关共享生产侧补齐出口（`services/gateway/`）**：
  - `services/gateway/src/service/rewriter.rs:288`: `has_dangerous_tool_use_safeguard(body: &serde_json::Value) -> bool`（开放为 `pub(crate)` 复用）
  - `services/gateway/src/service/response_body_codec.rs:22-135`: `ResponseBodyDecoder`（增量有界解压，防解压炸弹 OOM）
  - `services/gateway/src/service/gateway/stream_and_codec.rs:224,336-342`: `response_content_codings`、`should_skip_buffered_response_header`
  - 新增 `services/gateway/src/service/gateway/safeguard_fallback.rs`：统一的 SSE / JSON 缺失兜底补齐算法
  - 挂载点（全部在共享生成**生产发布侧**，绝不在 `Reply::subscribe()` 订阅侧预读）：
    - **CC V2 / native293**：`services/gateway/src/service/gateway/dispatch.rs` 在 `writer.publish(response, ...)` 之前（L2441、L2653）以及非共享返回前（L2454、L2654）调用 `apply_safeguard_fallback(response, safeguard_mode)`；`Reservation::Existing(reply)` 订阅回放直接重放已发布结果。
    - **CC V1**：`services/gateway/src/service/gateway/dispatch.rs` 非 429 正常返回前（L2841）调用 `apply_safeguard_fallback(response, safeguard_mode)`。
    - **AGY**：`services/gateway/src/service/gemini/{execute.rs,replay.rs,planning.rs}` 将冻结的 `safeguard_mode` 传入 `MessagesIngress` / `GenerationInput`，共享 `ToolReplay` 通过 `safeguard_mode: OnceLock<AutoModeSafeguardMode>` 在首次生成时冻结（不进入 `BatchKey` / `body_key`），在 `gemini_response` 及非 replay 的 `Messages` 响应出口统一调用 `apply_safeguard_fallback`。
- **管理后台设置页（`apps/web/`）**：
  - `apps/web/src/lib/settingsSchema.ts`: `Auto Mode · Stage 1 / Stage 2` 同分组下追加 `intercept_auto_mode_safeguard_mode`
  - `apps/web/src/components/Settings.vue`: 状态、解析与表单绑定

### 1.2 遵循的 `.trellis/spec/` 不变量
- **原厂直连 TLS 不可破坏（`12-22-cc-v2-upgrade-354/design.md`）**：不引入自签 CA / TLS MITM；`2.1.354` 无 preload 链路继续保持零 `BUN_OPTIONS`、零 `engine.js` 改动（`direct_hook_sha256` 零变化，不触发容器 `RuntimeBusy`）。
- **冻结迁移不可改写（`settings-database.md`）**：`services/gateway/src/store/database_schema.rs` 属于冻结基线迁移 #1（`gateway.baseline.1`），绝不修改；新设置键遵循 `intercept_warmup_away_summary_enabled` 先例，由 `settings_store.get_value(..., DEFAULT)` + `router.rs` GET/PUT 热加载，**零数据库迁移**。
- **零 Prompt Cache 影响**：绝不修改发往任何上游（Anthropic / AGY）的请求头、请求体、`system`、`tools`、`messages`、`cache_control` 或 `safeguards`；所有改动仅作用于响应侧。
- **重连防重与交付确认不变量**：禁止在 `Reply::subscribe()` 订阅读者侧预读 JSON 正文（防止提前置 `clean=true` 破坏断连重连防重）；禁止将 `safeguard_mode` 写入重连键或防重键（防止热更新拆散同一生成身份）。
- **有真用真与 fail-closed 安全边界**：默认 `passthrough` 完全保持原契约；仅管理员显式开启 `mock_allow` / `mock_block` 且上游 200 响应缺少 `safeguard_results` 时补齐；上游已返回真结果时绝不覆盖；`2.1.293` 已观察到真结果但旁路回传失败时 fail-closed 中止流，绝不降级为 `mock_allow` 反向覆盖真 `flagged`。

---

## 2. 方案对比（最简基准 vs 完整方案）

| 维度 | 方案 A：CC V2 `293` 旁路真透传 + 单一补齐算法挂载于生产发布侧（推荐基准） | 方案 B：在 `handle_request_inner` 最外层统一包装（含订阅侧）或三处各写注入实现 |
| --- | --- | --- |
| 核心思路 | ① `opening-usage.cjs` 在原流完整终态前收敛真 `safeguard_results` 并一次性经 `/transport/safeguard-results` 交付 `tui_direct.py`（失败 fail-closed）；② 在 `safeguard_fallback.rs` 实现唯一一套 SSE/JSON 缺失兜底算法，挂载于共享生成的**生产发布侧**（CC V2/native293 `writer.publish()` 之前、CC V1 返回前、AGY `gemini_response`/`ToolReplay` 首次生成冻结）。 | 外层包装会在 `Reply::subscribe()` 后预读 JSON，提前置 `clean=true` 导致断线重试二次投递（P0），且热更新后重连结论漂移（P1）；而三套独立实现重复造轮子易漏口。 |
| 改动范围 | `images/account/{tui-mod/hooks/opening-usage.cjs,tui_direct.py}`、`services/gateway/src/service/{rewriter.rs,gateway.rs,gateway/{config.rs,dispatch.rs,safeguard_fallback.rs},gemini/{execute.rs,replay.rs,planning.rs}}`、`services/gateway/src/handler/router.rs`、`apps/web/src/{lib/settingsSchema.ts,components/Settings.vue}` | 若走三套独立实现则需侵入 `gemini/messages.rs`、`gemini/websearch.rs`、`tui_sender_response.rs`、`forward.rs` 多处重复逻辑。 |
| 优点 / 风险 | **优点**：单一补齐算法零重复；完美保留 `tui_reconnect` 交付确认与热更新重连一致性；不改 `engine.js`；零 DB 迁移；零缓存影响。<br>**风险**：需确保所有 `Messages` 生成出口均经过生产侧包装（已枚举验证：AGY `gemini_response` + `websearch` + `local_response`、CC V2 `writer.publish` 前与非共享出口、native_fork `writer.publish` 前与非共享出口、CC V1 正常出口）。 | ❌ 存在 P0 重复投递与 P1 重连不一致硬伤。 |
| 取舍结论 | ✅ **推荐采用** | ❌ **放弃** |

---

## 3. 精确契约与数据/接口变更

### 3.1 CC V2 `2.1.293` 真实 `safeguard_results` 透传契约（修订采纳 P1-1）
1. **旁路采集（`images/account/tui-mod/hooks/opening-usage.cjs`）**：
   - 常量上限：`const SAFEGUARD_RESULTS_LIMIT = 256 * 1024`；`transport()` 挂接有界请求超时（`5000ms`），避免本机回调异常长期挂死。
   - 在 `opening(...)` 内维护 `let safeguardResults = null, safeguardInvalid = false`。
   - 在 `observe(frame)` 解析 `event` 后（仅非 `searchTicket` 的常规模型请求且 `ticket` 存在）：
     - 若 `event.type === 'message_delta'` 且 `event.delta` 显式携带非 null/undefined 的 `safeguard_results`：
       - 校验其为数组、长度 `0..=32`、元素全为非数组普通对象且 UTF-8 序列化长度 `<= SAFEGUARD_RESULTS_LIMIT`；
       - 合法则更新 `safeguardResults = event.delta.safeguard_results`（允许同流多条 `message_delta` 覆盖收敛到最终值）；
       - 畸形或超限则置 `safeguardInvalid = true`（绝不静默丢弃真实结果）。
   - 在 `pull(controller)` 调用 `inspect(part.value)` 之后、**`controller.enqueue(part.value)` 之前**，当 `complete`（已收到 `message_stop`）时：
     - 若 `safeguardInvalid`：立即 fail-closed 调用 `controller.error(new Error('上游安全审查结果无效或超限'))` 并 `return`（不向 CLI 交付 `message_stop`）；
     - 若 `safeguardResults !== null && ticket && !signal?.aborted`：
       - 取出 `const results = safeguardResults; safeguardResults = null;`
       - 同步 `await transport('safeguard-results', { ticket, results })`；**若回调失败，catch 后调用 `controller.error(error)` 并 `return`（严禁 `.catch(() => {})` 吞错）**，保证真实 `flagged` 绝不会因回调异常落入网关 `mock_allow`。
2. **直发接收与输出（`images/account/tui_direct.py`）**：
   - `DirectModel.__init__` 增加 `self.safeguard_ticket = self.safeguard_results = None`。
   - `DirectModel.permit`（正常认领与签名修复重试两处）与 `DirectModel.release_completed` 均清零 `self.safeguard_ticket = self.safeguard_results = None`。
   - `DirectModel.response` 在 `status == 200 and payload.get('streaming') is True` 分支，紧邻 `self.context_ticket` 设置：
     `self.safeguard_ticket = payload['ticket'] if scoped and self.web_search_ticket is None else None`。
   - `DirectModel.transport` 新增 `action == '/transport/safeguard-results'`：
     - 校验 `self.safeguard_ticket is not None and data.get('ticket') == self.safeguard_ticket and step is self.step and not step.stopped`；
     - 校验 `results = data.get('results')` 为 `list`、元素全为 `dict`、`len(results) <= 32` 且 `len(encode(results)) <= 256 * 1024`；
     - 校验通过则保存 `self.safeguard_results = results` 并置 `self.safeguard_ticket = None`（单次消费），返回 `{}`；否则抛 `DirectRejected`。
   - `_Projection.finish(result)`：
     - 构造 `delta = {'stop_reason': reason, 'stop_sequence': matched}`；
     - 若 `self.direct.safeguard_results is not None`，写入 `delta['safeguard_results'] = self.direct.safeguard_results`；
     - 复用既有流式 SSE、延迟用量 `final_usage()`、子代理 `defer_closes` 与非流式 `tui_message_json.py:97` 顶层聚合。

### 3.2 网关设置项与配置模型（零数据库迁移）
- **设置键**：`intercept_auto_mode_safeguard_mode`
- **默认值**：`"passthrough"`（`DEFAULT_INTERCEPT_AUTO_MODE_SAFEGUARD_MODE`）
- **枚举类型**：`pub enum AutoModeSafeguardMode { Passthrough, MockAllow, MockBlock }`（`config.rs`，`gateway.rs` 重导出）
- **加载与接口**：
  - `WarmupInterceptConfig` 增加 `pub(super) auto_mode_safeguard_mode: AutoModeSafeguardMode`；
  - `default_warmup_intercept_config()` 同步初始化为 `AutoModeSafeguardMode::Passthrough`；
  - `GatewayService::reload_warmup_intercept_config` 读取该键（缺失回退 `"passthrough"`）；
  - `router.rs`: `get_settings` 补默认值，`update_settings` 校验合法性并在包含该键时调用 `reload_warmup_intercept_config()`。
- **前端（`apps/web/`）**：
  - `settingsSchema.ts` 在 `Auto Mode · Stage 2` 下新增 `intercept_auto_mode_safeguard_mode` 下拉项（`passthrough` 透传上游 / `mock_allow` 本地允许（仅兜底） / `mock_block` 本地模拟拒绝（仅兜底）），明确提示“有真结果时优先透传；`mock_allow` 会跳过服务端危险工具审核”。
  - `Settings.vue` 新增响应式状态、`parseAutoModeSafeguardMode` 与 `fieldBindings`。

### 3.3 网关缺失兜底注入契约（`services/gateway/src/service/gateway/safeguard_fallback.rs`，修订采纳 P0-1 / P1-2 / P1-3 / P1-4）
- **触发条件**（全满足才激活）：
  1. `POST /v1/messages`（经 `normalize_messages_path`）；
  2. `rewriter::has_dangerous_tool_use_safeguard(&body_map)` 为真；
  3. 生产侧冻结的 `mode != AutoModeSafeguardMode::Passthrough`；
  4. 响应 `status == StatusCode::OK` 且无 `x-flower2api-local-response` 头。
- **生成的 `safeguard_results` JSON 契约**：
  - 按出现顺序去重收集本轮全部 `tool_use` 的非空 `id`（无工具调用时 `tool_uses: {}`）：
    - `MockAllow`：`[{"type":"dangerous_tool_use","status":{"type":"available","tool_uses":{"<id>":{"type":"evaluated","outcome":"not_flagged"}}}}]`
    - `MockBlock`：`[{"type":"dangerous_tool_use","status":{"type":"available","tool_uses":{"<id>":{"type":"evaluated","outcome":"flagged","explanation":"blocked by local policy"}}}}]`
- **SSE 流式处理契约（修订采纳 P1-2）**：
  - 仅在 `content-type` 媒体类型为 `text/event-stream` 且 `response_content_codings(headers).is_empty()` 时启用；压缩 SSE fail-open 原样透传；
  - 移除响应头中可能存在的 `content-length`（如 AGY `tool_stream`）；
  - 单事件解析缓冲上限 `SAFEGUARD_SSE_EVENT_LIMIT = 2 * 1024 * 1024`：超限事件即时透传原始字节并跳过 JSON 解析直至下一个事件分隔符（O(1) 内存、零截断）；
  - `content_block_start` 收集 `content_block.type == "tool_use"` 的非空 `id` 并即时透传；
  - `message_delta`：
    - 若 `delta.safeguard_results` 存在且非 null → 置 `saw_safeguard_results = true`，先按原序冲刷 `held_delta`（如有），再原样输出当前帧（100% 保留上游单/双帧真结果）；
    - 否则若 `!saw_safeguard_results && !saw_error && held_stop.is_none()` → 若已有旧 `held_delta`，**先原样冲刷旧 `held_delta`**（保留其 `usage` / `stop_reason`），再暂存当前新帧；
    - 否则原样输出；
  - `message_stop`：
    - 若 `!saw_safeguard_results && !saw_error && held_stop.is_none()` → **暂存 `held_stop` 等待上游正常 EOF**（不提前发出假安检结论）；
    - 否则冲刷暂存帧并原样输出；
  - `error` 事件：置 `saw_error = true`，按原序冲刷 `held_delta`、`held_stop` 与该错误帧（**零补齐**）；
  - 流 `Err(e)`（即使发生在 `message_stop` 之后）：按原序冲刷 `held_delta`、`held_stop`（如有）与未完残余字节，然后传播 `Err(e)`（**零补齐**）；
  - **正常 EOF（`None`）**：
    - 仅当 `held_stop.is_some() && !saw_safeguard_results && !saw_error && pending_bytes_empty` 时，把 `safeguard_results` 注入 `held_delta.delta`（无 `held_delta` 则先补独立 `event: message_delta`），再输出 `held_stop`；
    - 否则（提前 EOF、有未闭合残余字节、`saw_error` 或已有真结果）原样冲刷所有暂存字节（**零补齐**）。
- **非流式 JSON 处理契约（修订采纳 P1-4）**：
  - 原始字节上限与解码字节上限均为 `SAFEGUARD_JSON_BODY_LIMIT = 10 * 1024 * 1024`；
  - 若 `content-length` 头显式 `> 10 MiB`，直接返回原响应不消费 body；
  - 增量按块读取原始 body 累计至 `raw_chunks`：
    - 若 `raw_total > 10 MiB`（未知长度分块响应超限）：立即将 `raw_chunks` 与剩余原流拼回新 `Body::from_stream`，**原样透传零截断**；
    - 若读取中遇到流错误：拼回已读前缀与该错误（不吞错）；
  - 读取完成后若 `!codings.is_empty()`：复用 `response_body_codec::ResponseBodyDecoder` 写入有界 `BoundedVecWriter(10 MiB)`，超过 10 MiB 或解码失败则 fail-open 返回原压缩 `raw` 字节及原响应头；
  - 解析顶层 JSON 对象，仅当 `type == "message"` 且不存在非 null 的顶层 `safeguard_results` 时，收集 `content[]` 中所有 `tool_use.id` 写入顶层 `safeguard_results`；重序列化并按 `should_skip_buffered_response_header(..., true)` 清理旧 `content-encoding` / `content-length` / `transfer-encoding`，写入精确新 `content-length`。
- **生产侧挂载与共享重连一致性（修订采纳 P0-1 / P1-3）**：
  - **CC V2 / native293（`dispatch.rs`）**：在 `writer.publish(response, ...)` **之前**（以及非共享返回前）对 `response` 执行 `apply_safeguard_fallback(response, safeguard_mode).await`。`writer.publish` 写入共享回放缓存的已是最终补齐后的字节；`Reply::subscribe()` 订阅读者直接消费该缓存，保留原有的 `Reader.clean` 交付确认时机，且热更新设置不影响已生成响应的重连/并发读取结果。
  - **CC V1（`dispatch.rs:2841`）**：在 `SlotGuardBody` 外层、返回响应前执行 `apply_safeguard_fallback(response, safeguard_mode).await`。
  - **AGY（`gemini/{execute.rs,replay.rs,planning.rs}`）**：`MessagesIngress` / `GenerationInput` 携带冻结的 `safeguard_mode`；`ToolReplay` 通过 `OnceLock<AutoModeSafeguardMode>` 在首次生成创建 replay 时冻结该模式（**不加入 `BatchKey` 或 `body_key`**）；`replay_response` 与首次 `gemini_response` / `websearch` / `local_response` 均按各自冻结模式执行 `apply_safeguard_fallback`（`agent_summary_response` 携带 `x-flower2api-local-response` 自动跳过）。

---

## 4. 并发、超时与失败回滚路径

1. **配置并发一致性**：`safeguard_mode` 在请求解析完 `body_map` 后读一次 `RwLock` 冻结；共享生成（CC V2 / native293 `writer.publish` 与 AGY `ToolReplay`）把模式固化在首次生成产物中，热更新仅影响后续新生成，不改变同一 `msg_id` / `tool_use.id` 的重连结论，也不破坏重连键匹配。
2. **交付确认与并发槽位**：CC V2 / native293 在 `writer.publish` 前完成 JSON 补齐，订阅读者 `Reader.clean` 仅在客户端实际消费响应体后置位，断连重试继续命中原回放而非重复模型投递；外层 SSE 包装器随流结束或客户端断开释放内层 `SlotGuardBody`（`UsageCapture` 与并发槽位计数零偏差）。
3. **CC V2 `2.1.293` 旁路回调安全收口**：`transport()` 有界超时（5s），`safeguard_ticket` 与单次 `permit()` 一一绑定并在重试/`release_completed` 清零；已观察到真实 `safeguard_results` 时回调失败直接 fail-closed 终止流，绝不落入 `mock_allow` 颠倒真实 `flagged`。
4. **升级与回滚兼容**：零数据库迁移、零 `engine.js` 改动、无容器策略重建；旧网关回滚自动忽略 `settings` 中新增键值。

---

## 5. 真实行为验证计划

1. **Python 单元与端到端测试（`images/account/`）**：
   - `test_tui_opening.py`：真 Node 执行 `opening-usage.cjs`，覆盖单帧与双帧 `message_delta.delta.safeguard_results` 在 `message_stop` 前收敛一次性送达、超限/畸形结果 fail-closed、`/transport/safeguard-results` 失败时流中止不放行 `message_stop`。
   - `test_tui_direct.py`：`DirectModel.transport('/transport/safeguard-results')` 校验一次性 ticket/步骤归属、重试清零、常规流式与 `defer` 延迟用量下 `_Projection.finish()` 原样交付 `delta.safeguard_results`。
   - `test_tui_message_json.py`：非流式 `MessageJSON` 将 `message_delta.delta.safeguard_results` 聚合到顶层 `safeguard_results`。
2. **Rust 网关单测与集成测试（`services/gateway/`）**：
   - `safeguard_fallback` 完整行为矩阵：
     - `passthrough` 零修改；`mock_allow` / `mock_block` 对 SSE（无工具轮、多工具轮、连续多帧 `message_delta` 保留旧帧、带 `content-length`、CRLF、跨 chunk 分片、>2MiB 超大事件不 OOM）；
     - 上游真 `safeguard_results`（单帧 & 双帧 `message_delta`）100% 保留不覆盖；
     - `message_stop` 之后出现 `event: error` 或流 `Err`（尾部断流）绝不补齐 `safeguard_results`；
     - 非流式 JSON（未压缩、gzip 有界解压、超 10 MiB 解压炸弹 fail-open、未知长度超 10 MiB 拼回前缀与剩余流、重建清理旧传输头、已有真结果不覆盖）；
     - `x-flower2api-local-response`、非 200 与无 `dangerous_tool_use` 跳过。
   - `router.rs`：`GET/PUT /admin/settings` 对 `intercept_auto_mode_safeguard_mode` 默认值、合法热加载、非法 400 拒绝。
   - **重连与热更新真实入口测试**（扩展 `tui_and_native_recovery.rs` 与 `gemini/tests/history_and_replay.rs`）：
     - CC V2 非流式 JSON 带 `safeguards` 取得 200 后直接丢弃响应体并原样重连，投递次数仍为 1（防 P0-1）；
     - 首次按 `mock_block` 生成后热更新为 `mock_allow`，重连读取同生成仍返回原 `mock_block` 结论（防 P1-3，覆盖 CC V2 与 AGY）。
3. **前端验证（`apps/web/`）**：`npm run build` / `vue-tsc`。
4. **本机真实 Claude Code CLI 离线回环实测**：验证 Auto Mode 下纯文本轮与带 `tool_use` 轮无不兼容弹窗且 `/status` 为 `Auto mode server: Enabled`。
5. **写后对抗审查**：实现后执行 `ftl red-team --mode diff`（最多 2 轮）与 `ftl-check`。

---

## 附：写前红队评审（`rt-mxzti2v5-7befaa`）分诊与修订记录

- ✅ **采纳 P0-1 & P1-3**：将补齐时机前移至共享生成的生产发布侧（CC V2 / native293 在 `writer.publish()` 之前；AGY 在 `ToolReplay` 以 `OnceLock<AutoModeSafeguardMode>` 首次冻结），彻底避免订阅侧预读 JSON 提前置 `clean=true` 触发重复投递，也避免热更新后重连结论漂移；且不把模式写入重连键/防重键。
- ✅ **采纳 P1-1**：`opening-usage.cjs` 收敛至 `message_stop` 前一次性交付 `safeguard_results`；已观察到真实结果时回调失败或载荷超限一律 fail-closed 中止流，杜绝真 `flagged` 被 `mock_allow` 反向覆盖。
- ✅ **采纳 P1-2**：SSE 兜底同时暂存末尾 `message_delta` 与 `message_stop` 直到确认正常 EOF 才补齐；连续无结果 `message_delta` 先释放旧帧再暂存新帧；`message_stop` 后出现 `error` 或断流时按原序冲刷不补齐。
- ✅ **采纳 P1-4**：非流式 JSON 分别限制原始字节（10 MiB，未知长度超限时拼回已读前缀与剩余原流）和解码输出（复用 `response_body_codec::ResponseBodyDecoder` + 10 MiB 有界输出），重建时清理旧 `content-encoding`/`content-length`/`transfer-encoding`。
