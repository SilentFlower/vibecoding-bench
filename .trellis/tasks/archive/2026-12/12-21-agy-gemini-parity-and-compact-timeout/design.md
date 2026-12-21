## 技术方案设计（红队修订定稿）：AGY `/compact` 首帧超时修复、Google 入口 V2 全面对齐与 `new-api` 下线模型清理

> 本稿已吸纳写前只读红队（`rt-mxwyze3b-acc17a`，Codex）全部 9 条核验结论（P0-1、P1-1～P1-6、P2-1～P2-2）。

### 1. 现有约束与真实锚点

- **涉及模块与真实符号**：
  - 网关首帧超时：`services/gateway/src/service/gemini.rs`
    - `AGY_TUI_FIRST_OUTPUT_TIMEOUT`（120s）、`AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT`（240s）
    - `agy_first_output_deadline(attempt_started, send_deadline, streaming, search, is_agy_tui, auxiliary)`（`gemini.rs:5835`，调用点 `gemini.rs:5211`）
  - 网关提示词策略与回执正文身份：`services/gateway/src/service/gemini.rs`
    - `agy_model_body(wire_body, policy, system_context, merge_users)`（`gemini.rs:16302-16333`，3 处调用点：`gemini.rs:957, 5134, 17451`）
    - `extension_body_key` 调用点（`gemini.rs:2835-2844, 4898-4904`）与 `receipt.client_extensions` 登记点（`gemini.rs:18478-18480`）
  - 网关入站规范化、会话绑定、工具续轮与停放接管：`services/gateway/src/service/gemini.rs`、`services/gateway/src/service/gemini/receipts.rs`、`services/gateway/src/service/request_session.rs`
    - `generate_inner()`（`gemini.rs:4072-4125`）
    - `RequestSession::gemini(token_id, headers, model, body)`（`request_session.rs:135-163`）
    - `ToolBatch::matches_signatures`（`gemini.rs:2239-2245`）、`match_tool_turn`（`gemini.rs:2617-2678`）、`runtime_tool_contents`（`gemini.rs:2682-2752`）
    - `GeminiService::continuation`（`gemini.rs:2755-3165`，尤其 `edited_history` line 3086 与无 ID 别名归并点）
    - `gemini_text_history` / `paired_history` / `adopt_parked_source`（`gemini.rs:17414-17432, 17843-17860`）与 `can_park_tui`（`gemini.rs:18389-18395`）
  - V2 运行时（双副本同步 + 双 V2 登记包重建）：
    - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_caller_tools.py`（V2 实际校验入口 `tool_definitions()` line 409-437）
    - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/gemini_contract.py` 与 `services/orchestrator/agy_runtime/gemini_contract.py`（`definitions()`、`decode_request()`）
    - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py`（`_resume_checkpoint` line 555-557、`cold_receipt`/`can_fork_plain_input` line 1028,1039、`parked_tool` 加载 line 1708、`original.parkable` line 2976）
    - 双 V2 登记包重建与发布清单：`deploy/flower2api/agy_artifact.py`、`services/orchestrator/agy_kernel_release.py`
  - 线上 `new-api`（`main.flower-cli.com` MySQL）：`channels`（ID `139`～`144`）与 `abilities` 路由表。

- **遵循的 `.trellis/spec/` 不变量**：
  - `service-agy-v2-hardening.md`：硬安全边界（跨用户零串用、防工具双发、单一权威校验点）不可放宽；可选优化（缓存复用、热续轮）失配时无感降级冷路径，不误伤 409。
  - `service-agy-prompt-position.md`：原生默认系统词（`use_native_defaults=true`）要求发送到原生运行时的顶层 `systemInstruction` 为空；提醒块落点由网关确定性计算在 `system_reminder_target`。
  - `v3-agy-candidate-and-homoglyph.md`：改动 `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/` 后，必须经 `agy_artifact.py` 两次确定性重建双 V2 登记包（`1.5.20-v2` 与 `1.6.1-v2`）核验 SHA-256 一致，并同步更新 `agy_kernel_release.py` 与相关 spec。

---

### 2. 方案对比（最简基准 vs 完整方案）

| 维度 | 方案 A：仅改 Rust 网关（不改 V2 运行时） | 方案 B：网关 + V2 运行时最小闭环（推荐） |
| --- | --- | --- |
| 核心思路 | 仅调 `/compact` 首帧超时、Gemini 第四档系统词保留、网关工具续轮与派生会话。 | 在方案 A 基础上，精准修改 V2 运行时 3 个文件（`tui_caller_tools.py`、`gemini_contract.py`、`tui_supervisor.py`），并重建双 V2 登记包。 |
| 改动范围 | `services/gateway/src/service/{gemini.rs,request_session.rs}` + `new-api` DB | 上述网关文件 + `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/{tui_caller_tools.py,gemini_contract.py,tui_supervisor.py}` + `services/orchestrator/agy_runtime/gemini_contract.py` + `services/orchestrator/agy_kernel_release.py` + 单测/Spec + `new-api` DB |
| 优点 / 风险 | 无需重建 V2 内核。**存在 3 项实证硬伤**：(1) `tui_supervisor.py:2976,1708` 仍锁死 `messages_history`，Gemini 工具轮满 150s 必报 `tool_completion_failed`（线上已实测 15 次）且无法停放恢复；(2) `tui_caller_tools.py:419` 仍拒绝 `mode: ANY`，`gemini_contract.py` 仍拒绝 `parameters: null`、`googleSearch`、`urlContext`；(3) 无法解决 Codex Desktop / GeminiCLI-tui / PowerShell 线上 400。 | 无新表、无新配置开关、无新增错误码；一次性闭环全部实测根因并消除红队指出的 P0/P1 跨层断层。代价仅是按既有规程重建双 V2 登记包并随下一次发版切代。 |
| 取舍结论 | ❌ 因上述 3 项实证硬伤放弃 | ✅ **推荐采用方案 B** |

---

### 3. 精确契约与数据/接口变更

**数据库与迁移**：**无新表、无 SQLite/PostgreSQL schema 迁移**。

#### 3.1 `/compact` 流式首帧超时对齐（`services/gateway/src/service/gemini.rs`）
- `agy_first_output_deadline` 增加 `auxiliary: MessagesAuxiliary` 参数：
  - 保留 `streaming && !search && is_agy_tui` 三项前提；
  - 当 `auxiliary == MessagesAuxiliary::Compaction` 时，首帧超时使用 `AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT`（**240s**，受 `send_deadline` 上限约束），对齐非流式 `AGY_REQUEST_SECONDS=240s`；
  - 非压缩流式请求维持 120s 不变。

#### 3.2 Google 入口账号配置对齐与缓存前缀稳定（吸纳 P1-6）
- **第四档（`native_with_extensions` / `agy_v2_preserve_client_context = 1`）保留 Gemini `systemInstruction`**：
  - 复用 `agy_model_body` 现有签名中的 `merge_users` 条件（自动覆盖 `gemini.rs:957, 5134, 17451` 三处调用点，不改函数签名）：
    - `policy.client_extensions.is_some() && merge_users`（Messages）：走 `messages::preserve_client_extensions`；
    - `policy.client_extensions.is_some() && !merge_users`（Gemini）：走 `preserve_gemini_system_instruction(&mut wire_body)`——提取顶层 `systemInstruction.parts[].text` 按 `\n` 拼接，若非空且 `system_reminder_target(&wire_body)` 找到首条非 `functionResponse` 用户消息，则在末尾追加单个 `{"text": "\n\n<system-reminder>\n{text}\n</system-reminder>"}` 并补齐缺省 `"role": "user"`，置 `policy.client_extensions_present = true`；最后移除顶层 `systemInstruction`（满足 `use_native_defaults=true` 契约，不覆盖 AGY 原生系统段）。
  - **回执正文身份一致（修复 P1-6 冲突）**：
    - `gemini.rs:18478-18480`：仅 `tui && matches!(protocol, ResponseProtocol::Messages)` 写入 `receipt.client_extensions`；
    - `gemini.rs:2835-2844, 4898-4904`：Gemini 入口统一使用包含 `systemInstruction` 的完整 `body_key`（不走排除 `systemInstruction` 的 `extension_body_key`），确保客户端修改 `systemInstruction` 时绝不误命中旧回执（同时兼容已存量旧回执：若读到 `receipt.client_extensions.is_some()` 且为旧 `native_with_extensions` 摘要则按原校验兜底）。
  - **其余账号配置**：`agy_progress_prompt`、`agy_subagent_prompt`、`agy_auto_compact_override`、`agy_disable_safety_filtering`、`agy_gif_frames_enabled` 与 `ignore`/`user_reminder`/`independent` 保持全路径生效。
  - **缓存前缀稳定**：每轮稳定落点在 `contents[0]`，与原生默认系统段、进度提示、减少子代理提示保持确定性顺序，多轮前缀字节级一致。

#### 3.3 Google 入口会话绑定、无 ID 工具续轮与停放恢复（吸纳 P0-1、P1-1、P1-2、P1-3、P2-1）
- **3.3.1 零串用会话绑定（修复 P0-1 & P1-2）**：
  - **显式会话头（`x-session-id` / `x-conversation-id` / `x-astrbot-conversation-id`）**：从第 1 轮起全链路使用 `explicit_session`，与 Claude 入口完全一致。
  - **匿名 / 派生 Gemini 会话（无显式会话头）**：
    - **首轮（`contents.len() == 1`，无任何历史模型回复）**：`effective_session = None`——完全独立执行，不绑定可写 `AgySession::Main`，绝不加载同 Token 他人的 `ready` 检查点，也不再设计“首轮 busy 自动无绑定重发”（彻底消除 P0-1 跨用户串用与重复提交风险）；选号仍沿既有派生键做软亲和；
    - **多轮（`contents.len() >= 2` 且 `contents[1]["role"] == "model"`）**：基于 `(GEMINI_CONTENT_DOMAIN, token_id, model, tools, systemInstruction, contents[0], canonical(contents[1]))` 派生 `derived_history_session`（`canonical(contents[1])` 忽略占位 `thoughtSignature` 与可选 `functionCall.id`，保证第 2～N 轮恒定一致且包含唯一首轮模型回复，跨用户零碰撞）；
    - **单一作用域贯通（消除 P1-2 不对称）**：先在 `continuation()` 内检查工具回执——若命中的是匿名首轮登记的 `scope="tui:"` 回执（`entry.scope == "tui:"`），该条工具链继续沿 `effective_session = None` 收口（直至本轮工具链结束）；其余多轮请求统一以 `effective_session = explicit_session.or(derived_history_session)` 作为**唯一**会话作用域，贯穿 `AgySession::Main`、`tool_scope`、`receipt_scope`、`can_park_tui`、`source_parked`、`begin_history`、`registry.turns` 与 `gemini_text_history`（搜索重放仍仅限显式会话）。
- **3.3.2 无 ID 工具回填与绕过占位签名兼容（修复 P1-1 & 采纳 P2-1 减法）**：
  - **保留现有 `strict_signatures` 语义（采纳 P2-1）**，不扩大签名放宽范围，也不维护独立预计算摘要集合；仅定义辅助判断 `is_gemini_bypass_signature(s: &str)` 识别 `"context_engineering_is_the_way_to_go"` 与 `"skip_thought_signature_validator"`：
    - `ToolBatch::matches_signatures`（`gemini.rs:2239`）与 `match_tool_turn`（`gemini.rs:2648`）：仅当原签名为 `None` 且入站为上述两个已知占位值时视为等价通过；
  - **无 ID 别名提前归并，避免被 `edited_history` 截胡（修复 P1-1）**：
    - 在 `GeminiService::continuation()`（`gemini.rs:2783-2833`，`edited_history` 之前）：当 `matches!(protocol, ResponseProtocol::Gemini)` 且入站工具调用存在无 `id` 项、且 `receipt` 已通过 `prefix_key` 或活跃 `registry.turns` 唯一命中 `waiting`/`ready` 的 V2 TUI 回执，并通过 `(token, eligible, scope, shape)` + 完整前缀（忽略占位签名与缺省 `role:"user"`）+ 参数（`json_matches(..., true)`）+ 签名校验时，将 `key.exact = entry.key.clone()` 归并到原批次主键，沿原回执 CAS 走热认领（`Continuation::Generate`）或停放检查点恢复，绝不误入 `edited_history` 退化冷分叉；
  - **`runtime_tool_contents` 双侧补 ID + 剥离占位签名（`gemini.rs:2682-2752`）**：
    - `missing_id` 修正为 `expected.get("id").is_some() && (batch.calls[call_index].get("id").is_none() || response.get("id").is_none())`，修复 `new-api` 同时剥离两侧 `id` 导致监督器 `tui_supervisor.py:243` 拒收；
    - 当 `turn.call_signatures[i]` 为 `None` 且入站 `functionCall` part 带已知占位 `thoughtSignature` 时，从 `runtime` 副本的 `model` part 中删除 `thoughtSignature`（保留 `client_contents` 原貌供下一轮前缀匹配），确保监督器 `_history_key([model]) == model_key` 精确命中；
    - 同步调整 `gemini.rs:2710` 早退条件，有需剥离占位签名或任一侧缺 `id` 时必构造 `runtime`。
- **3.3.3 V2 停放与检查点恢复闭环（修复 P1-3）**：
  - `tui_supervisor.py:2976`：`original.parkable = bool(scope and 'WebSearch' not in names)`；
  - `tui_supervisor.py:1708`：解除 `parked_tool` 加载对 `value['messages_history']` 的硬限制；
  - `tui_supervisor.py:1028,1039`：解除 `cold_receipt` 与 `can_fork_plain_input` 对 `value['messages_history']` 的硬限制；
  - `tui_supervisor.py:557`（修复 P1-3 硬编码 Bug）：`_resume_checkpoint()` 改为 `messages=value['messages_history']`，禁止把 Gemini 业务 JSON 的 `response.result` 误当 Claude 媒体块解析；
  - `gemini.rs:17421-17424, 18392-18395`（修复 P1-3 停放竞态）：`can_park_tui` 与 `paired_history`（从而解锁 `adopt_parked_source()` 接管 150s 临界停放）扩展到具备 `effective_session.is_some()` 且通过配对证明的 Gemini 工具轮；Claude 专属 `offered_park_tui`（`SubagentHandback` 等）及 `tui_messages_history` 解析仍严格归属 `Messages`。

#### 3.4 Google 协议兼容面增强（吸纳 P1-4 & P1-5）
1. **`role: "function"` 单一权威入口归一化（修复 P1-5）**：
   - 在 `gemini::generate_inner()`（`gemini.rs:4097` 解析 JSON 后、`remember_ingress_body(&raw)` 保留原始诊断之后、`RequestSession::gemini` 与 `ToolBatch::read` 之前）：对 `contents` 中 `role == "function"` 且 `parts` 非空且全部为 `functionResponse` 对象的条目归一化为 `role = "user"`；非法角色（如 `role: "model"` 放 `functionResponse`）或混合非法分片继续 400 拒绝。
2. **`functionDeclarations[].parameters` / `parametersJsonSchema` 为 `null`**：
   - 两份 `gemini_contract.py` 的 `definitions()` 中将 `schema is None or schema == {}` 统一归一化为 `{'type': 'object', 'properties': {}}`（写入 `changes`）。
3. **`tools` 中服务端内置工具项降级忽略**：
   - 两份 `gemini_contract.py` 的 `definitions()` 白名单放行并忽略内置工具键 `{'googleSearch', 'google_search', 'googleSearchRetrieval', 'urlContext', 'url_context', 'codeExecution', 'code_execution'}`（值须为 dict），记录 `compatibility_notes`（`policy: 'ignored_builtin_tool'`），照常解析同数组/同对象中的 `functionDeclarations`；其他未知工具键继续 400 拒绝。
   - **明确影响**：Codex Desktop（`googleSearch + functionDeclarations`）与 GeminiCLI-tui（`urlContext`）不再 400 崩溃，但 AGY V2 通道**不会**执行 Google 服务端搜索或 URL 抓取。
4. **`toolConfig.functionCallingConfig` 放行 `mode: "ANY"`（修复 P1-4，零新增错误码）**：
   - 同步修改 V2 实际校验入口 `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_caller_tools.py:419` 及两份 `gemini_contract.py:decode_request()`，放行 `'ANY'`（与 `'AUTO' | 'MODE_UNSPECIFIED' | 'VALIDATED'` 并列），并复用 `tui_caller_tools.py:421-429` 既有的 `allowedFunctionNames` 过滤与 `unsupported_gemini_tool_mode` 错误映射（不新增未映射错误码）；
   - **明确影响**：`ANY` 在 AGY V2 底层降级为 `AUTO` +（若有）`allowedFunctionNames` 工具子集限制，不保证每轮强行必调工具。
5. **UA 准入策略**：Google 入口继续不套用 Claude Code `2.1.293` / `allowed_user_agents` 强拦截，避免误杀 `GeminiCLI-tui`、`Codex Desktop`、`pi`、`google-genai-sdk`。

#### 3.5 `new-api` 渠道 `139`～`144` 已下线模型清理（吸纳 P2-2）
- 操作前只读核查 `channels`（ID `139`～`144`）当前 `status`、`models` 及 `abilities` 关联行数并记录完整回滚快照（注意顺带确认 `139` 为何目前 `abilities.enabled=0`）；
- 在单一 MySQL 事务中原子执行：
  1. 更新 `channels.models` 移除 `gemini-3.8-flash`、`gemini-3.8-flash-low`、`gemini-4-argon`（保留 `gemini-4-neon,gemini-4-hydrogen,gemini-4-hydrogen-low`）；
  2. 删除 `abilities` 中 `channel_id IN (139..144)` 且 `model IN ('gemini-3.8-flash','gemini-3.8-flash-low','gemini-4-argon')` 的孤立行并校验影响行数；
- 提交后触发/核对 `new-api` 渠道缓存生效并二次只读复查。

---

### 4. 并发、超时与失败回滚路径

1. **匿名首轮零串用**：`contents.len() == 1` 的匿名请求不写不读任何共享检查点；多轮派生键含首轮模型回复，且监督器复用前必核 `_history_key`，零跨用户数据泄露、零匿名并发 409 互杀。
2. **工具回执并发与停放竞态**：
   - 无 ID 别名归并后继续沿原回执主键执行原子 CAS，并发重发仍命中原 `ToolReplay` 或受控互斥，绝不双发；
   - `tools_finished` 暂存后恰逢 150s 自动停放时，Gemini 通过扩展后的 `paired_history` 正常进入 `adopt_parked_source()`，等待认证 `history_closed` 后按 `TUI_PARKED_SCOPE` 热恢复检查点，不再 503。
3. **超时与资源回收**：`/compact` 流式首帧 240s 仍严格受 `send_deadline` 上限约束，超时照常取消上游子进程并回收 worker。
4. **双 V2 内核确定性构建与回滚**：`agy_artifact.py` 两次重建核验 SHA-256 字节一致；无 DB schema 迁移，线上可随时沿 `SYSTEM-UPDATES.md` 零风险回退。
5. **`new-api` 清理回滚**：单事务提交，保留操作前原快照，异常回滚零脏态。

---

### 5. 真实行为验证计划

1. **Rust 网关测试（`cargo test` in `services/gateway`）**：
   - `/compact` 首帧超时 240s 与普通流式 120s 对比测试；
   - Gemini 第四档保留 `systemInstruction` 为首轮 `<system-reminder>`、前缀多轮稳定性、修改 `systemInstruction` 不误命中旧回执（P1-6）以及 `ignore`/`user_reminder`/`independent` 回归测试；
   - Gemini 真实 `continuation()` 测试：无 ID + 注入 `context_engineering_is_the_way_to_go` 占位签名必须直接返回原批次 `Continuation::Generate`（非 `History` 分叉，P1-1）、`runtime_tool_contents` 双侧补 ID + 剥占位签名 + 保留 `client_contents`、连续 2～3 轮命中及并发重读；
   - Gemini 匿名首轮不串用检查点（P0-1）、多轮派生键作用域全链路一致（P1-2）、`tools_finished` 暂存后并发 150s 停放由 `adopt_parked_source` 接管（P1-3）、`role:"function"` 入口归一化与非法混合/错位角色拒绝（P1-5）。
2. **Python 编排器与 V2 运行时测试（`services/orchestrator` & `agy-candidates/tui-1.5.20/services/orchestrator`）**：
   - `tui_caller_tools.tool_definitions()` 与两份 `gemini_contract.py`：`parameters: null`、`googleSearch`/`urlContext`/`codeExecution` 混排与单传、`mode: "ANY"` + `allowedFunctionNames`（合法过滤 + 非法名仍走 `unsupported_gemini_tool_mode`）；
   - `test_tui_checkpoint_resume.py`：非 `messages_history`（Gemini）请求在带 `client_session` 时的 `parkable=True`、150s 自动停放、`parked_tool` 检查点恢复（验证 `_resume_checkpoint` 使用 `messages=False` 不误解析 Gemini 业务 JSON 中的 `result` 字段，P1-3）以及连续多轮工具回填；
   - 双 V2 登记包确定性两次重建核验 SHA-256 一致。
3. **写后门禁**：
   - 代码完成后执行 `ftl red-team --mode diff` 异构只读审查（默认最多 2 轮停损）；
   - 按 `ftl-spec` 同步更新 `service-agy-prompt-position.md`、`v3-agy-candidate-and-homoglyph.md`、`v3-agy-v2-compat-contracts.md`；
   - `new-api` 清理后验证 `channels`、`abilities` 与路由缓存状态一致。
