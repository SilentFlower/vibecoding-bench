# 技术设计：CC V2 与 AGY V2 参数一致性解耦与 400 出口收口

## 核心架构原则

将 V2 网关与内核的请求处理明确拆分为两层：

1. **快车道（Hot Claim / 热续轮）**：面向仍在等待工具结果或可安全复用原工作区的热进程。保留严格的历史前缀、工具声明、参数与模型一致性核对，命中则直接复用原进程以获得零冷启动与缓存收益。
2. **慢车道（Cold History Fork / 独立工作区兜底）**：只要请求自身协议合法、在授权边界内、且不破坏原轮在途防重，快车道**任何**未命中（参数变化、历史改写/压缩、档位切换、热进程已退出/缺失、原账号 `draining`）都默认降级到独立工作区按本次完整历史重新生成，**绝不将服务端热状态失配投影为客户端 `400`**。

---

## 模块一：CC V2 慢车道准入与 400 收口（R1）

### 现状痛点

- `services/gateway/src/service/gateway.rs`：
  - `fork_input`（约 L2092–L2111）依赖 `ordinary_fork || native_receipt && original_session.is_some()`，当入站为 Claude Code 形态但缺少 `billing_marker` 或未命中 `native_receipt` 时，`fork_input` 为 `None`，导致 `history_for` 不可用；
  - `returning_tool && tool_owner != Some(account.id)`（约 L2498–L2502）在 `fresh` 为空时直接返回 `AppError::BadRequest("未找到可接续的工具轮...")`；
  - 热进程 `prepare_tui` 返回 `tool_history_changed` / `unrecoverable_tool` 时（约 L2797–L2851），回退分支额外要求 `receipt_generation.is_none() || install_history`、`!draining` 与 `history_for(account.id).is_some()`，不满足即透出 `400`。

### 设计方案

1. **统一自洽历史判定**：
   - 将 `history_verified` 与「是否具备独立冷历史资格」从 `native_receipt` 解耦：只要 `api_token` 合法、`original_session` 未伪造服务端保留前缀，且 `body_map` 的 `messages` 本身通过 `tui_tool_history::result_ids` + `continuation_proof`（工具调用与结果自身配对合法），即可构造 `history_for(account_id)`。
   - 若显式会话头与正文会话 ID 冲突（跨会话伪造），仍保留原安全拒绝。
2. **缺失热进程与热拒收统一降级**：
   - 在选号后：若 `tool_owner` 不存在、或已收口（`TuiReceiptCompleted` / `TuiReceiptChanged`）、或 `prepare_tui` 返回 `tool_history_changed` / `unrecoverable_tool`，只要通过回执账本确认原轮**非在途运行中**（或原轮已确认退出/不存在于本账号），则释放旧预留并进入独立历史分支。
   - 若当前账号处于 `draining` 或不可用，允许将当前账号加入 `exclude_ids` 后重试其他授权健康账号走独立历史分支，而非直接返回 `400`。
3. **在途防重边界**：
   - 若旧热进程仍在运行同一笔工具提交或等待状态未决，继续走 `tui_reconnects` 合并重读或返回可重试的 `503`/`409`，不降级为并发二次派发。

---

## 模块二：AGY V2 热失配统一降级（R2）

### 现状痛点

- `services/gateway/src/service/gemini.rs`：
  - `tui_history_conflict`（约 L5306–L5314）仅覆盖 4 个错误码；
  - 监督器（`agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py`）在热续轮核对失败时可能抛出 `gemini_pending_history_mismatch`、`gemini_pending_turn_mismatch`、`gemini_pending_call_mismatch`、`gemini_pending_results_mismatch`、`agy_tui_history_cancelled`、`agy_tui_system_reminder_history_mismatch`，经网关 L8320–L8389 映射为 `400 AGY_TOOL_RESULT_MISMATCH` 或 `400 AGY_TUI_HISTORY_MISMATCH`。

### 设计方案

1. **扩展可分叉拒绝集合**：
   - 将上述「旧热会话/回执与当前请求不匹配」的监督器拒绝码统一识别为可分叉的热路径 miss；
   - 保留对「客户端请求体自身结构非法」（如 `invalid_gemini_contents`、`ambiguous_or_unknown_function_response`、`missing_function_response`、`invalid_gemini_function_response_order`、`invalid_gemini_function_call` 等）的 `400` 判定，不把真正的协议错放进慢车道。
2. **与另一窗口改动协同**：
   - 复用另一窗口刚完成的「工具回填按调用 ID 认领」与「压缩后残留工具对按历史处理」机制：当热进程按调用 ID 认领失败或历史不匹配且确认无在途重复提交时，统一归还发送前预留并进入独立工作区冷历史导入。

---

## 模块三：快车道 JSON 参数无损归一化（R3）

### 现状痛点

- `images/account/tui_messages.py` 的 `same_json_value`（L60–L71）虽然严格区分 `bool` 与数字，但在 Python 中 `10 == 10.0` 为真，而 `receipt_snapshot`（L515–L525）直接 `json.dumps(fields, sort_keys=True)` 会把 `10` 和 `10.0` 序列化为不同字符串，导致热续轮与检查点摘要不一致；
- `services/gateway/src/service/tui_tool_history.rs`（`hash_json` / `canonical_tools`）与 `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_caller_tools.py`（`_same_json`）同样按字面 `json.dumps` 比较，中转层把整值浮点 `10.0` 与整数 `10` 互转就会触发摘要失配。

### 设计方案

1. **定义跨语言一致的规范化函数**：
   - **Python 侧**（`tui_messages.py`、`tui_caller_tools.py`）：新增递归规范化 helper `_canonicalize_json(value)`：
     - `bool` 原样返回（先于 `int` 判断）；
     - `float` 若 `math.isfinite(value)` 且 `value.is_integer()` 且在安全整数范围内，转为 `int(value)`（`-0.0` 归为 `0`）；非有限值仍按原规则拒绝；
     - `dict` 递归规范化值并按键序输出；`list` 逐项递归；
     - `str` 原样保留不做空白裁剪。
   - **Rust 侧**（`tui_tool_history.rs` / `request_session.rs` 的 `hash_json` 路径）：在计算工具声明/历史摘要时，对 `serde_json::Number` 若 `as_f64()` 有限且 `fract() == 0.0` 且落在 `i64`/`u64` 精确表示区间内，按整数形式编码（`-0.0` 归为 `0`），保证与 Python 侧字节级语义对齐。
2. **明确兼容性边界**：
   - 仅在“计算比对快照/摘要”时规范化，**发往上游模型或客户端的原始报文不改写**；
   - 已落盘旧检查点若摘要版本不匹配，触发一次慢车道冷历史兜底即可平滑过渡，不会导致 `400`。

---

## 模块四：AGY V2 执行期对账降噪与状态码收敛（R4）

### 现状痛点

- `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_caller_tools.py`（L275–L326）在 `_bind()` 里同时要求 `listed == public_plan`、`actual == planned_call`、`args == calls[index]['args']` 逐字一致，且只要失败一律抛出 `InputError('agy_tui_native_tool_mismatch')`。

### 设计方案

1. **安全归属仍强校验**：
   - 继续严格校验 `conversation_id`、`root_conversation_id`、`trajectory_id`、`call_id`、`step > batch['step']`、`wire_name in self.names`、`name == calls[index]['name']` 以及 `used_ids` / `bound` 一对一约束。
2. **参数对账分级处理**：
   - 使用模块三的 `_canonicalize_json` 比对参数；
   - 对已知原厂附加元数据键（如 `toolSummary`）统一剥离；当 `step_type=15`、`step_type=132` 与 MCP `call-*` 仅存在原厂默认值补齐或额外内部键差异（而核心归属与调用方参数键无冲突）时，记录结构化诊断事件（受控字段，不含敏感原文），以 MCP 经 `caller_arguments` 还原后的实际参数作为单一事实源放行。
3. **对外状态码收敛**：
   - 在 `services/gateway/src/service/gemini.rs` 与诊断投影中，确认 `agy_tui_native_tool_mismatch`（及无法归属的原厂 CLI 适配异常）对外映射为 **`502` / `503`**，绝不落入 `400` 兜底分支。
4. **制品同步**：
   - 修改 `agy-candidates/tui-1.5.20/` 后，按既有流程重算登记摘要与归档长度，更新 `services/orchestrator/agy_kernel_release.py`、`deploy/flower2api/SYSTEM-UPDATES.md` 及相关单测夹具。

---

## 模块五：400 出口审计表（R5）

实施收尾时对 `services/gateway/src/service/gateway.rs`（CC V2 分支）与 `services/gateway/src/service/gemini.rs`（AGY V2 分支）的所有 `StatusCode::BAD_REQUEST` / `AppError::BadRequest` / `AppError::AgyInput` / `AppError::TuiInput` 逐条归档，确认每一条保留的 `400` 均严格落在：
1. 请求自身协议非法；
2. 权限与安全越界；
3. 硬容量与格式上限。
