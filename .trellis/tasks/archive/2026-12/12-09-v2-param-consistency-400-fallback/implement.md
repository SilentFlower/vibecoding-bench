# 实施与验证计划：CC V2 与 AGY V2 参数一致性解耦与 400 出口收口

## 实施前检查

- 确认另一窗口（`vibecoding-bench-39`）当前三项 AGY Messages 改动（`gateway.rs`、`gemini.rs`、`gemini/receipts.rs`、`request_session.rs`）已提交，工作区干净后再执行 `python3 ./.trellis/scripts/task.py start 12-09-v2-param-consistency-400-fallback`。
- 读取 `implement.jsonl` 中登记的网关与编排规格文档。

## 分步实施顺序

### 阶段 1：CC V2 与 AGY V2 400 出口盘点与慢车道兜底（R1、R2、R5）

1. **先做全量 400 盘点**：扫描 `services/gateway/src/service/gateway.rs`（CC V2 分支）与 `services/gateway/src/service/gemini.rs`（AGY V2 分支）全部返回 `400` 的路径，按 R5 红线逐条标记「保留 / 改慢车道分叉 / 改 502-503」。
2. **改造 CC V2 网关路径**（`services/gateway/src/service/gateway.rs`、`services/gateway/src/service/tui_tool_history.rs`）：
   - 放宽 `fork_input` / `history_verified` / `history_for` 准入，不再依赖 `native_receipt` 或计费标记；
   - 在 `未找到可接续的工具轮`（约 L2498）、`TuiReceiptCompleted` / `TuiReceiptChanged` 与 `prepare_tui` 返回 `tool_history_changed` / `unrecoverable_tool`（约 L2797–L2851）路径上，确认无在途防重冲突后统一走独立历史分支（支持 `draining` / 不可用账号换号）。
3. **改造 AGY V2 网关路径**（`services/gateway/src/service/gemini.rs`、`agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py`）：
   - 将监督器返回的所有热续轮历史/回执不匹配内部码统一纳入可分叉冲突集合，合法完整历史自动走独立工作区冷历史导入；
   - 保留客户端自身协议错误（如工具配对非法、缺消息）为 `400`。
4. **补充单元回归**：覆盖 CC V2 与 AGY V2 上述所有慢车道分叉及在途防重边界。

### 阶段 2：JSON 参数无损归一化（R3）

1. **Python 侧**：在 `images/account/tui_messages.py`（`same_json_value`、`receipt_snapshot`）与 `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_caller_tools.py`（`_same_json`）实现统一 `_canonicalize_json`（键排序、去修饰键、整值浮点归整、`bool` 与数字严格分离、保留字符串空白）。
2. **Rust 侧**：在 `services/gateway/src/service/tui_tool_history.rs`（及公共 JSON 摘要 helper）对齐相同数值归一规则。
3. **补充交叉单测**：验证 Rust 与 Python 两侧对 `10` vs `10.0`、`-0.0` vs `0`、`true` vs `1`、嵌套对象键序、字符串空白及真实参数变更的处理完全一致。

### 阶段 3：AGY V2 执行期对账降噪、状态码收敛与制品同步（R4）

1. **改造 `tui_caller_tools.py`**：
   - 保留 `conversation_id` / `trajectory_id` / `call_id` / `tool_name` / 一对一绑定强校验；
   - 参数比对使用规范化规则，对已知原厂内部键和默认值补齐记录受控诊断并按单一事实源放行。
2. **收敛状态码投影**：核对 `services/gateway/src/service/gemini.rs` 与诊断模块，确保 `agy_tui_native_tool_mismatch` 及无法归属的原厂适配异常对外投影为 `502` / `503`，而非 `400`。
3. **重建并核对 AGY 1.5.20 登记包**：若本阶段修改了 `agy-candidates/tui-1.5.20/`，重新生成登记摘要并同步 `services/orchestrator/agy_kernel_release.py`、`deploy/flower2api/SYSTEM-UPDATES.md` 与对应测试。

### 阶段 4：规格同步与全量验证（A1–A5）

1. 同步 `.trellis/spec/gateway/backend/service-architecture.md` 与 `.trellis/spec/orchestrator/backend/account-runtime-v3.md` 中的热续轮降级与参数核对合同。
2. 输出最终 400 出口审计结论并执行下列全量验证命令。

## 验证命令

### 网关（`services/gateway`）

```bash
cargo fmt --check
cargo test --locked --lib service::gateway
cargo test --locked --lib service::gemini
cargo test --locked --lib service::tui_tool_history
cargo test --locked --lib service::request_session
cargo test --locked --test agy_sender_test
cargo test --locked
```

### CC V2 内核（仓库根目录）

```bash
PYTHONPATH=images/account:services/orchestrator .venv/bin/python -B -m unittest \
  images/account/test_tui_message_json.py \
  images/account/test_tui_continuation.py \
  images/account/test_tui_cold_history.py \
  images/account/test_tui_independent_history.py \
  images/account/test_tui_input_policy.py
```

### AGY V2 内核与登记包（仓库根目录，动了 `agy-candidates/tui-1.5.20/` 时必跑）

```bash
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B -m unittest discover -s deploy/flower2api -p 'test_agy_artifact.py'
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B -m unittest discover -s services/orchestrator -p 'test_agy_kernel_selection.py'
.venv/bin/python -B deploy/flower2api/agy_artifact.py prepare-registration --directory "$AGY_REGISTRATION_TEST_DIR"
```
