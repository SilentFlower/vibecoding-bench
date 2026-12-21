# 统一优化 CC V2 与 AGY V2 参数一致性校验并收口 400 出口

## 目标

将 CC V2 与 AGY V2 的「热进程复用校验（快车道）」和「请求合法性判定（慢车道兜底）」彻底解耦：热续轮继续严格核对历史和工具参数以保证正确性与缓存命中；凡是快车道因历史变化、参数格式差异、模型档位切换、原热进程退出或回执缺失而未命中时，默认静默降级到独立工作区按客户端完整历史重跑，将 `400` 出口严格收紧至最小红线，杜绝正常对话因热状态失配被 `400` 卡死。

## 前置基线与边界

- **前置基线**：本任务在另一窗口当前正在收尾的三项 AGY Messages 改动（作用域不依赖计费标记、工具回填按调用 ID 认领、压缩后残留工具对按历史处理）提交并落盘后的最新 `flower2api` 提交之上实施，不重复改写这三项。
- **范围外**：线上生产发版、集群停机换批、历史账本数据批量回填；不改变上游 Anthropic / Gemini 协议字段语义；不在内核里引入基于 `input_schema` 的 JSON Schema 校验。

## 需求

### R1 CC V2 400 出口收口与默认慢车道兜底

- 放宽 `services/gateway/src/service/gateway.rs` 中 CC V2 独立历史分支（`fork_input` / `history_verified` / `history_for`）的准入条件：只要客户端提交的 `/v1/messages` 请求本身结构合法，且末尾 `assistant` 的 `tool_use` 与 `user` 的 `tool_result` 自洽配对，不再因为缺少 `x-anthropic-billing-header` 或不满足 `native_receipt` 形态就丧失冷历史兜底资格。
- 当 CC V2 在选号后遇到以下热续轮失败场景时，只要确认原轮不是仍在途执行的同一笔提交且请求未越权，一律释放原预留并自动切到独立工作区按客户端完整 `messages` 重跑（当前账号处于 `draining` 或不可用时允许换号），不再直接向客户端返回 `400`：
  - 找不到可接续的原热进程（现 `gateway.rs` 中 `未找到可接续的工具轮` 出口）；
  - 热进程返回 `tool_history_changed`（含 `RECEIPT_MISMATCH`、`NATIVE_MODE_MISMATCH`、`RECEIPT_PLAN_MISMATCH`、`RECEIPT_BOUNDARY_MISMATCH`、`ACTOR_DEAD_OR_CLAIMED`、`MISSING_COLD_HISTORY`）或 `unrecoverable_tool`；
  - `TuiReceiptCompleted` / `TuiReceiptChanged` 且客户端携带完整合法历史。
- 在途防重保护不变：原热进程仍在执行同一笔提交时，继续按并发重读合并或返回可重试状态（`503` / `409`），不引发重复工具提交。

### R2 AGY V2 400 出口收口与热失配统一降级

- 扩展 `services/gateway/src/service/gemini.rs` 的可分叉冲突判定（`tui_history_conflict` 及工具续轮降级路径），将监督器返回的全部「旧热会话/旧工具回执不匹配」类内部错误（包括 `gemini_pending_history_mismatch`、`gemini_pending_turn_mismatch`、`gemini_pending_call_mismatch`、`gemini_pending_results_mismatch`、`agy_tui_history_cancelled`、`agy_tui_system_reminder_history_mismatch` 以及既有 `agy_tui_history_mismatch`、`agy_tui_history_unverified`、`agy_tui_session_model_changed`、`agy_tui_system_prompt_session_changed`）统一归为「热路径未命中」。
- 只要客户端本次请求体自身协议合法（`contents` / `messages` 内工具配对自洽）、在授权范围内、且原轮无在途提交冲突，网关自动释放原热绑定并切入独立工作区冷历史导入，不再直接向客户端映射为 `400 AGY_TOOL_RESULT_MISMATCH` 或 `400 AGY_TUI_HISTORY_MISMATCH`。

### R3 快车道 JSON 参数无损归一化（CC V2 + AGY V2 + 网关）

- 在 CC V2 内核（`images/account/tui_messages.py`）、网关工具声明摘要（`services/gateway/src/service/tui_tool_history.rs`）与 AGY V2 工具参数比对（`agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_caller_tools.py`）三处统一参数规范化比对规则，消除跨语言/中转层序列化导致的假失配：
  - JSON 对象键排序；
  - 忽略已知传输层修饰键（`cache_control`、`caller: {"type": "direct"}` 等）；
  - **无小数部分的有限浮点数与整数等价归一**（如 `10.0` 与 `10` 视为等价），同时**严格区分布尔值（`true`/`false`）与数字（`1`/`0`）**；
  - 不改动字符串内的空白与换行，避免破坏代码或补丁类参数。
- 规范化后若仍不一致（说明客户端确实修改了工具参数），视为热路径 miss，直接按 R1 / R2 降级到慢车道独立历史执行，不得直接返回 `400`。

### R4 AGY V2 执行期对账降噪与内部异常状态码收敛

- 在 `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_caller_tools.py` 的 `CallerTools._bind()` 中区分「安全归属强校验」与「参数容错对齐」：
  - **强校验（不可放松）**：`conversation_id`、`root_conversation_id`、`trajectory_id`、`call_id`、公开 `tool_name`（必须属于本轮声明）及一对一绑定，防止串会话、串工具与越权执行内部工具；
  - **参数对齐降噪**：`step_type=15`（计划）、`transcript`、`step_type=132`（执行回执）与 MCP `call-*`（`wire_args`）之间使用 R3 的规范化规则比对；当差异仅来自原厂附加内部键（如 `toolSummary` 等已知元数据）或原厂默认值补齐时，记录受控诊断事件并以单一事实源（经 `caller_arguments` 还原后的有效参数）继续放行，不直接中止整轮。
- 当仍出现无法归属的原厂适配内部异常（如 `agy_tui_native_tool_mismatch`）时，网关对外投影为可重试的 **`502` / `503`**（服务端/运行时异常），禁止映射为导致客户端停止重试的 `400`。
- 若修改了 `agy-candidates/tui-1.5.20/` 下文件，须按既有制品流程确定性重建 1.5.20 登记包并同步 `services/orchestrator/agy_kernel_release.py`、`deploy/flower2api/SYSTEM-UPDATES.md` 与对应规格。

### R5 400 出口全量清单与红线收紧

- 逐条盘点并固化 CC V2 与 AGY V2 网关所有仍会返回 `400` 的出口，只允许保留以下三类红线，其余出口必须给出降级或重试处置：
  1. **请求自身协议非法**：JSON 解析失败、缺少必填字段、`messages`/`contents` 内部 `tool_use` 与 `tool_result` 自身不配对或顺序非法；
  2. **权限与安全越界**：跨入口令牌访问、超出令牌允许的账号/模型/工具范围、客户端伪造服务端保留会话前缀；
  3. **硬容量与格式限制**：正文或参数超过上限、不支持的媒体类型或非法二进制载荷。

## 验收标准

- [ ] **A1（CC V2 400 收口）**：单测/回环覆盖——无计费标记 Claude Code 请求带完整工具历史且热进程缺失、热进程返回 `tool_history_changed`（含 `RECEIPT_MISMATCH`、`RECEIPT_PLAN_MISMATCH`、`draining` 账号换号）、历史被客户端修改或压缩后续轮——均零 `400` 且通过独立工作区成功返回，同时原在途防重不被破坏。
- [ ] **A2（AGY V2 400 收口）**：单测/回环覆盖——监督器返回 `gemini_pending_history_mismatch`、`gemini_pending_results_mismatch`、`agy_tui_history_cancelled`、`agy_tui_system_reminder_history_mismatch`、`agy_tui_session_model_changed` 时，携带合法完整历史自动走独立工作区成功，零 `400`。
- [ ] **A3（JSON 无损归一化）**：Rust 与 Python 两侧单测覆盖 `10` vs `10.0`、嵌套对象键序、忽略 `cache_control`/`caller`、严格区分 `true`/`1` 与 `false`/`0`、保留字符串空白；真实参数值被修改时触发慢车道分叉而非 `400`。
- [ ] **A4（AGY V2 执行期对账与 502/503 投影）**：单测覆盖原厂 CLI 附加内部字段/默认值补齐时放行并记诊断、跨会话/未知工具名仍被拦截，且无法归属的原厂对账异常对外返回 `502`/`503` 而非 `400`。若修改了 `agy-candidates/tui-1.5.20/`，完成登记包重建与 `test_agy_artifact.py` 校验。
- [ ] **A5（400 出口审计与全量回归）**：产出 CC V2 + AGY V2 剩余 `400` 出口审计表（逐条对应 R5 红线）；网关 `cargo test --locked`、CC V2 相关 Python 单测及 AGY 制品/内核测试全绿，相关 `.trellis/spec/` 规格同步更新。
