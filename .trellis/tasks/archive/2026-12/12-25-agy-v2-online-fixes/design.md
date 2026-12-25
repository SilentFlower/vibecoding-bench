## 技术方案设计：AGY V2 线上三项缺陷联合修复（写前红队修订版）

### 1. 现有约束与真实锚点
- **涉及模块与真实符号**：
  - **Bug #1（`call_args` 误判导致高频 `history_fork`）**：
    - `services/gateway/src/service/gemini/tool_matching.rs`: `inspect_tool_turn_match`、`match_tool_turn`、`runtime_tool_contents`
    - `services/gateway/src/service/gemini/continuation.rs`: `ToolTurn`（新增原轮冻结参数白名单元数据 `call_arg_schemas: Option<HashMap<String, ToolArgSchema>>`）
    - `services/gateway/src/service/gemini/driver.rs`: 登记 `ToolTurn` 时读取监督器下发的 `native_tui_tool_arg_schemas`（`1634` 行附近；`account-sender` 原样透传 `native_event`，无需改 sender）
    - `services/gateway/src/model/request_diagnostics.rs`: `HistoryForkDiagnostic`（新增可选脱敏字段 `call_args_diff: Option<String>`）
    - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py`: `_native_model_turn`、`_tool_results`、`finish_tools`（`2672` 行）、停放恢复（`1537` 行）、停放路由登记（`3380–3382`、`3670–3675` 行）、`_history_workspace`（`2123–2188` 行）及工具等待事件发布（`3698–3706` 行）
    - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_caller_tools.py`: `_match_arguments`（保持既有默认语义不变）
  - **Bug #2（无工具带历史侧路污染 `inherit_mcp=True` 主会话）**：
    - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py`: `submit`（`1333–1485` 行并发占用、防重与工作区选择）、`_ready_mcp_capability`（合并 `1558–1568` 与 `2201–2215` 的重复探测）、`_guard_cross_workspace_history_turn`（双向跨工作区防重校验）、`_remember_history_workspace`（`2190` 行）
  - **Bug #3（AGY 快照清理未过滤远端环境致每周期 `failed=4`）**：
    - `services/orchestrator/agy_runtime/capture.py`: `cleanup_environment_steps`（`345–359` 行）
    - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/capture.py`: 与上镜像同步
    - 参考基准：`services/orchestrator/account_runtime.py`: `owns_environment`（`484` 行）、`_check_node_fence`（`494` 行）、`_capture_cleanup_steps`（`2162–2176` 行）及 `services/orchestrator/cluster_service.py`: `owns_local`（`720–739` 行）
  - **AGY 1.6.1-v2 内核登记包**：
    - `services/orchestrator/agy_kernel_release.py`、`deploy/flower2api/agy_artifact.py`
- **遵循的 `.trellis/spec/` 不变量**：
  - `service-agy-tool-turns-core.md`：完整调用 ID 的 `BatchKey` 与严格形状已不含参数；客户端改写共有业务参数值（如 `Edit.old_string`）或删改必填/已声明非空业务键必须拒绝热续进入 `history_fork`；V2 声明接受客户端参数时，公开历史保留客户端表示、监督器仅在核对 `model_key` 时还原原参数以保证 Turn N+2 前缀与客户端一致。
  - `v3-agy-candidate-and-homoglyph.md`：仅维护唯一现役 `1.6.1-v2` 登记包，重建必须两次确定性一致并同步更新 `agy_kernel_release.py`。
  - `HistoryForkDiagnostic` 严禁记录正文、参数键名或值，仅允许受控固定枚举。

---

### 2. 方案对比（最简基准 vs 完整方案）

#### 问题 1（`edited_history / call_args`）
| 维度 | 方案 A：最简可行方案（✅ 推荐，已吸收红队 P1-1~P1-4） | 方案 B：出站删键 / 跳过所有 `args` 核对 |
| --- | --- | --- |
| 核心思路 | 保留原样下发模型参数；在原工具轮登记时，由监督器基于已归一化并展开 `$ref` 的原轮冻结 `tool_definitions` 提取本轮实调工具的 `{properties, required}` 键名集合，随 `completed` 事件下发 `native_tui_tool_arg_schemas`（同时充当新内核能力位），网关存入 `ToolTurn.call_arg_schemas`、监督器复用原轮冻结 `tool_definitions`（单一事实源，零依赖回填轮 `body["tools"]`，也避免 Rust 重复展开 `$ref`）；双端在真实携带匹配原始 `id` 时允许新增默认键及剥离「非 `required` 且为 `null` 或未声明于 `properties`」的键；同时为带完整 ID 的隔离停放轮补充基于 `(prefix_key, ordered (id, name))` 的 `history-workspaces` 定位键，避免停放恢复在到达 `_tool_results` 前丢失路由。 | (B1) 下发客户端前直接剥离 `additionalProperties=false` 键；或 (B2) 凭 `id+name` 跳过全部 `args` 核对。 |
| 改动范围 | `continuation.rs`, `driver.rs`, `tool_matching.rs`, `request_diagnostics.rs`, `tui_supervisor.py`（注：`planning.rs` 全部 7 处 `match_tool_turn` 调用签名均无需改动） | 改动 `tool_schema.py` / `tui_caller_tools.py` / `interactive.py` 或破坏既有篡改检测契约 |
| 优点 / 风险 | 零改动客户端可见参数；原轮冻结 schema 单一事实源彻底消除网关/监督器分歧与省略 `tools` 回填误分叉；无 ID 批次维持原严格校验；必填键（含可空必填键）与共有键值篡改 100% 拒绝；旧内核不发 `native_tui_tool_arg_schemas` 自动保持既有行为实现零停机滚动兼容；隔离工作区停放恢复同步打通。 | (B1) 掩盖模型拼错参数报错且不覆盖可选 `null` 键；(B2) 违背 `side_query_and_search.rs:1029` 篡改必须分叉契约。 |
| 取舍结论 | ✅ 推荐 | ❌ 放弃 |

#### 问题 2（无工具带历史侧路污染 `inherit_mcp=True` 主会话）
| 维度 | 方案 A：最简可行方案（✅ 推荐，已吸收红队 P0-1、P2-1） | 方案 B：网关硬编码侧路模板 + 强制只读 `shadow_fork` |
| --- | --- | --- |
| 核心思路 | 在 `tui_supervisor.py` 合并单一三态能力探测 `_ready_mcp_capability(target_scope, previous) -> bool | None`，补齐与 `_ready_without_mcp -> tools_scope` 对称的反向隔离：当带历史且无工具 Messages 请求命中 `ready` 且 `inherit_mcp=True` 工作区（或在途作业均带工具且异文）时，迁至按分叉点确定性派生的 `no_tools_scope = _digest([scope, 'no_tools', value['model'], _history_key(history)])` 并设 `history_origin = scope`；同时对带历史请求实施**双向**公开 `scope` 级同文在途互斥与跨工作区防重核对（既防无工具绕过主工作区，也防带工具重试绕过先到的隔离无工具工作区）。 | 网关硬编码新客户端模板并强走一次性只读 `shadow_fork`。 |
| 改动范围 | `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py` | `intercept.rs` + `tui_supervisor.py` |
| 优点 / 风险 | 与客户端提示词版本解耦；主带工具工作区零污染；无工具子流第 2/3 轮经 `history-workspaces` 命中 `no_tools_scope` 保持 95%+ 缓存；双向防重杜绝先无工具后带工具重试双发。**使用边界**：若调用方在同一会话中**主动永久关闭全部工具**继续纯文本多轮，首笔无工具轮会在隔离工作区冷导入一次历史（第 2 轮起继续热命中，且不破坏原带工具检查点）。 | 模板易随客户端升级失效，且强走只读 `shadow_fork` 会丢失无工具子流第 2/3 轮的 95% 缓存。 |
| 取舍结论 | ✅ 推荐 | ❌ 放弃 |

#### 问题 3（AGY 快照清理每周期 `failed=4`）
| 维度 | 方案 A：最简可行方案（✅ 推荐） |
| --- | --- |
| 核心思路 | 在 `cleanup_environment_steps(runtime)` 对齐 `account_runtime.py:2162-2167` 补齐 `owns_environment(row)` 与 `_check_node_fence(row)` 过滤，并同步保持两处 `capture.py` 镜像一致。 |
| 改动范围 | `services/orchestrator/agy_runtime/capture.py`, `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/capture.py` |
| 取舍结论 | ✅ 推荐 |

---

### 3. 精确契约与数据/接口变更
- **无新数据库表、无 SQL 迁移、无新配置开关、无公开 HTTP 错误码变更**。
- **Bug #1：原轮冻结 schema 能力契约与核对规则**
  1. **监督器下发（`tui_supervisor.py:3698-3706`）**：
     - 从当前作业冻结的 `value['tool_definitions']`（已由 `tool_schema.normalize` 展开 `$ref`），仅提取本轮 `calls` 实际调用到的工具名对应的 `{properties: sorted(list(props.keys())) | None, required: sorted(list(req))}`，写入 `completed` 事件字段 `'native_tui_tool_arg_schemas'`（键为工具名，值为 `{'properties': [...]|None, 'required': [...]}`）。
     - 同一份精简映射同步存入 `original.call_arg_schemas` 与停放检查点 `parked_tool['call_arg_schemas']`（停放恢复时即使 `tool_definitions` 未变更也能原位复核）。
  2. **网关保存与核对（`continuation.rs`、`driver.rs`、`tool_matching.rs`、`request_diagnostics.rs`）**：
     - `ToolTurn` 新增 `pub(super) call_arg_schemas: Option<HashMap<String, ToolArgSchema>>`（`ToolArgSchema { properties: Option<BTreeSet<String>>, required: BTreeSet<String> }`）；仅当 `tui && native.get("native_tui_tool_arg_schemas").and_then(Value::as_object)` 存在且全部条目结构合法时置 `Some(...)`（旧内核缺此字段时为 `None`，自动退回既有 `json_matches(args, original, true)`，零滚动风险）。
     - `inspect_tool_turn_match` 在 `call.get("id")` 存在且 `== expected.get("id")` 且 `turn.tui_revision.is_some()`：
       - 若 `turn.call_arg_schemas` 为 `Some(schemas)`，查找 `expected["name"]` 对应 `schema` 并执行 `tool_call_args_match(args, original, schema)`：
         1. 双方均须为 `Value::Object`（否则失败，子因 `"type_mismatch"`）；
         2. 过滤 `transport_field` 后，所有共有键 `k ∈ A ∩ O` 必须满足 `json_matches(a_val, o_val, true)`（否则失败，子因 `"value_changed"`）；
         3. 所有客户端新增键 `k ∈ A \ O` 允许；
         4. 所有客户端缺失键 `k ∈ O \ A` 按严格顺序核对：
            - **先检必填**：若 `schema` 存在且 `schema.required.contains(k)` → **一律拒绝**（哪怕 `original[k].is_null()`！子因 `"required_key_removed"`）；
            - 再检放行：仅当 `original[k].is_null()`（可选空值）或 `schema.properties` 为 `Some(props)` 且 `!props.contains(k)`（未声明额外键）时允许；否则拒绝（子因 `"declared_key_removed"`）。
       - 若 `turn.call_arg_schemas` 为 `None`（旧内核），严格沿用 `json_matches(args, original, true)`；失配时仍填受控 `call_args_diff`（`"type_mismatch"` / `"value_changed"` / `"key_removed"`）。
       - 缺 `id` 批次保持既有 `json_matches(args, original, turn.tui_revision.is_some())` 不放宽。
     - `HistoryForkDiagnostic` 保留 `mismatch_kind = Some("call_args")`，新增可选脱敏字段 `#[serde(skip_serializing_if = "Option::is_none")] pub call_args_diff: Option<String>`（仅取固定受控枚举，绝不记录键名或值）。
  3. **监督器 `_native_model_turn` 核对（`tui_supervisor.py:262-300`）**：
     - **先于 ID 补齐**检查 `has_inbound_id = isinstance(call.get('id'), str) and bool(call.get('id'))`；
     - 仅当 `has_inbound_id` 为真、`original is not None`、`original.get('id') == call.get('id')`、`original.get('name') == updated_call.get('name')` 且有 `call_arg_schemas` 时，启用同口径 `_client_args_match(args, original['args'], schema)`（先拒 `k in required`，再允许 `original[k] is None` 或 `properties is not None and k not in properties`，所有共有键仍递归要求 `_match_arguments` 严格一致，允许客户端新增默认键）；核对通过后还原 `original['args']` 供 `_history_key([model]) == model_key` 校验。
     - 无入站 `id` 的中转回填（`not has_inbound_id`）**绝不进入放宽分支**，严格保持原 `_match_arguments(args, original['args'])`。
  4. **隔离工作区停放路由（`tui_supervisor.py:2123-2188, 3380-3382, 3670-3675`）**：
     - 新增 `_parked_id_route_key(prefix_key, calls)`：仅当 `calls` 全部携带非空字符串 `id` 与 `name` 时，生成 `_digest(['parked-id-v1', prefix_key, [[c['id'], c['name']] for c in calls]])`（不含 `args`）。
     - 停放落盘（`3380–3382` 行）除既有 `park_key` / `gemini_park_key` 外，额外向 `history-workspaces` 写入 `_parked_id_route_key` 路由；
     - `_history_workspace` 在 `exact_anchors` 未命中、`last_model_index is not None` 且该模型轮全部 `functionCall` 均携带非空字符串 `id` 时，按 `_digest(['model', model, _parked_id_route_key(_history_key(history[:last_model_index]), model_calls)])` 定位隔离停放工作区，定位后继续走 `_tool_results` 完整参数与签名核验。
- **Bug #2：无工具带历史双向防重与隔离工作区（`tui_supervisor.py`）**
  - 合并 `_ready_mcp_capability(self, target_scope, previous) -> bool | None` 替换 `_ready_without_mcp` 与 `1558–1568` 行重复探测。
  - 定义 `history_messages_turn = bool(scope and checkpoint_scope and value['messages_history'] and history and not followup and not cold_receipt and not history_fork and original is None and shadow_fork is None)`。
  - 当 `history_messages_turn` 为真，统一在 `with self.condition:` 锁内计算：
    - `history_full_key = _history_key(body['contents'])`、`history_prefix_key = _history_key(history)`、`no_tools_scope = _digest([scope, 'no_tools', value['model'], history_full_key])`（按完整输入确定性派生：同文无论带/无工具均命中同一路径便于双向防重，且同一主检查点下多笔异文无工具侧路互不碰撞，子流第 2 轮起经 `history-workspaces` 延续热缓存）；
    - `history_guard_keys = (value['prompt_sha256'], history_full_key, *(['recovery-' + value['plain_input_key']] if value['plain_input_key'] is not None else ()))`；
    - **公开 `scope` 级双向在途同文互斥**：若 `self.jobs.values()` 中已有同 `scope`、同 `model`、同 `history_prefix_key` 且 `_same_history_turn_input`（同 `history_full_key` 或同 `prompt_sha256`）的在途作业，直接抛 `agy_tui_session_busy`（覆盖「无工具先到→带工具同文重试」及反向）；
    - **反向跨工作区防重（带工具轮检查同分叉点无工具隔离目录）**：当 `value['tool_definitions']` 非空且 `checkpoint_scope != no_tools_scope` 时，若 `self.sessions / no_tools_scope` 存在，执行 `_guard_cross_workspace_history_turn(no_tools_scope, value, history_full_key, history_guard_keys)`（核对 `_guard_prompt_receipts`、`timed_out_input` 与崩溃遗留 `active`）；
    - **主工作区在途并发分工**：主工作区在途阻塞时，同文重试由上述公开 `scope` 级双向互斥直接返回 `agy_tui_session_busy`（不发 `agy_tui_distinct_text_history`，绝不双发），异文带历史纯文本沿用既有 `agy_tui_distinct_text_history` 交由网关走 `history_fork` 隔离；反向隔离无工具工作区在途阻塞时，异文主带工具轮可无阻塞继续在主工作区并行执行；
    - **正向空闲隔离（主带工具工作区就绪时，无工具带历史侧路切入 `no_tools_scope`）**：在 `_choose` 之后，若 `not value['tool_definitions']`、`checkpoint_scope != no_tools_scope`、`chosen[4] is None`、`previous.get('phase') == 'ready'`、`not uncertain_attempt`、`'timed_out_input' not in previous`、`not parked` 且 `self._ready_mcp_capability(checkpoint_scope, previous) is True`，先对原 `checkpoint_scope` 执行 `_guard_cross_workspace_history_turn`，核对 `no_tools_scope not in self.attached`，再切至 `checkpoint_scope = no_tools_scope`、`value['history_origin'] = scope` 并重新 `_choose`。
- **Bug #3：AGY 快照清理归属与栅栏过滤（两处 `capture.py`）**
  - `cleanup_environment_steps(runtime)` 对每行 `row` 增加：
    - `if hasattr(runtime, 'owns_environment') and not runtime.owns_environment(row): continue`
    - `if hasattr(runtime, '_check_node_fence'): try: runtime._check_node_fence(row) except (ValueError, OSError): continue`

---

### 4. 并发、超时与失败回滚路径
- **并发与防重**：
  - 所有工作区切换与双向防重均在 `with self.condition:` 锁内原子完成；
  - 公开 `scope` 级同文在途互斥 + 双向跨工作区 `session.json` / `cancelled` / `timed_out_input` / 崩溃 `active` 核对，彻底封死「无工具先到→带工具重试」与「带工具先到→无工具重试」两个方向的双发与防重绕过；
  - 原带工具工作区处于 `uncertain_attempt` / `timed_out_input` / `parked_tool` 时拒绝迁入 `no_tools_scope`，不可借删 `tools` 绕过原会话约束。
- **滚动升级与回滚操作边界（已吸收红队 P1-5）**：
  - **滚动兼容**：网关通过 `native_tui_tool_arg_schemas` 自动感知新旧内核，在「先升网关、后切内核」过渡窗内对旧内核保持既有严格匹配，零 `gemini_pending_call_mismatch`。
  - **准确回滚 SOP**：由于 AGY 环境所选 `adapter_revision` 持久化于环境配置（`agy_kernel.py` 的 `request_kernel` 会优先沿用已选的现役 1.6.1 修订，且不同修订各自隔离会话目录），**若需回滚内核修订，仅回退镜像不会自动切回旧内核**；上线前必须记录活跃 AGY 账号（`14`/`27`/`29`）当前原摘要 `cd6bb93f3256259d38c5978d112a2cd9d956f23c2568a6aeaab366c567e37575`，回滚时须复用既有切核接口/脚本显式切回原摘要并核对 `loaded_adapter_revision` 与排空状态。
- **超时与资源回收**：不新增等待循环或后台线程；`no_tools_scope` 沿用既有工作区驱逐与保留清理机制。

---

### 5. 真实行为验证计划
- **Rust 网关测试**（`services/gateway`）：
  1. 新内核（携带 `native_tui_tool_arg_schemas`）：客户端剥离未声明额外键、剥离可选 `null` 键、以及「剥离未声明键 + 补齐默认键」组合均命中热认领（`Continuation::Generate`, `runtime_contents.is_none()`）；
  2. 必填且值为 `null` 的参数被删除（`call_args_diff == "required_key_removed"`）、已声明非空键被删除（`"declared_key_removed"`）、共有业务键值被改写（`"value_changed"`）均拒绝热续并触发 `history_fork`，序列化结果绝不泄露键名或值；
  3. 旧内核（缺 `native_tui_tool_arg_schemas`）遇到剥离未声明键保持走 `history_fork`（零滚动回归）；无 ID 批次剥离键保持拒绝；回填轮省略 `tools` 或变更 `tools` 时仍严格以原轮冻结 `call_arg_schemas` 裁决。
- **AGY V2 内核与编排器测试**（`deploy/flower2api/test_agy_artifact.py`、`services/orchestrator/test_agy_capture.py`）：
  1. **Bug #1 全链路**：Turn N（含 `$ref` 工具 schema + 模型多吐未声明键 `cwd` + `native_tui_tool_arg_schemas`）→ Turn N+1（客户端剥离 `cwd` 且补齐 `replace_all=false` 且可省略 `tools`）→ Turn N+2 热续轮全程命中原进程；以及**隔离工作区停放后网关重启再回填**（走 `_parked_id_route_key` 命中隔离停放检查点并通过 `_tool_results` 恢复）；成对负测：无 ID 剥离参数拒绝、必填空值删除拒绝、共有键值改写拒绝。
  2. **Bug #2 全链路**：主带工具 Turn 1（`inherit_mcp=True`）→ 无工具带历史侧路 Turn A1 迁入 `no_tools_scope` 且主工作区未改动 → 主带工具 Turn 2 零 `agy_tui_history_mismatch` 热命中 → 无工具子流 Turn A2 经 `history-workspaces` 命中 `no_tools_scope` → 主历史推进后新无工具侧路 Turn B1 独立落入 `no_tools_scope_2`；双向防重负测：无工具先到在途/崩溃遗留 `active`/`cancelled` 时带工具同文重试被正确拦截（不双发），原工作区 `uncertain_attempt`/`parked_tool` 时无工具不可绕过。
  3. **Bug #3 真实 SQLite 测试**：`test_agy_capture.py` 构造本机、远端（`owns_environment=False`）与栅栏隔离（`_check_node_fence` 抛 `RuntimeBusy`）三类 AGY 环境，验证仅清理本机过期快照且 `failed == 0`。
- **内核两次确定性重建 & 写后红队**：
  - 连续两次运行 `python3 -B deploy/flower2api/agy_artifact.py prepare-registration --directory <tmp1/tmp2>` 校验两次产出字节长度与 SHA-256 100% 相同，更新 `services/orchestrator/agy_kernel_release.py`；
  - 全部宿主机测试通过后执行 `ftl-check` 与写后 `ftl red-team --mode diff` 交叉审查。
