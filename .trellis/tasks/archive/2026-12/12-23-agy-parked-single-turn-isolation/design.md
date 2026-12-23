## 技术方案设计：AGY V2 停放检查点后单轮新对话隔离自愈（写前红队收紧定稿）

### 1. 现有约束与真实锚点

- **故障实证（US 线上 `v1.69.0` 升级后唯一持续报错）**：
  - 会话 `1fe1b028-caa1-424b-a78f-a50d9c5fcf5b` 在工具续轮 `a2639f61` 流式阶段断连，网关主动停放并在 `sessions/<scope>/session.json` 落盘 `parked_tool`（`phase="empty"`）。
  - 客户端重开首轮对话（每次重发前均触发 `json_title`），携带 `contents.len() == 1`、`tools_count=342` 与同一 `session_id` 发来请求 `0502e3fd` 及 67 次重试。
  - 在网关侧：`ToolBatch::read(&body)` 返回 `Ok(None)`（`paired_tools=false`），`unbind_messages_side_query` 因 `tools` 非空不解绑，`messages_history_followup(&body)` 因 `contents.len() < 2` 返回 `false`（`text_history=false`、`claim=None`）。
  - 在监督器侧：`history = contents[:-1] = []`，`side_candidate` 因 `value['tool_definitions']` 非空为 `False`，`_choose()` 读出 `parked_tool` 后进入 `elif parked and not parked_side_query:`，拿空 `history` 切片 `prefix = history[:parked['prefix_count']]`（必为空）与 `parked['prefix_key']` 对比必败，抛出 `gemini_pending_history_mismatch`（待 `expires_at_ms` 到期后进一步变为 `gemini_pending_results_mismatch`，若换模型则由 `_choose()` 抛 `agy_tui_session_model_changed`），导致该会话永久 409 死锁。
- **涉及模块与真实符号**：
  - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py`：
    - `TuiSupervisor.submit`（停放检查点判定、公开会话单轮防重指针核对/落盘与隔离工作区派生）
    - `TuiSupervisor._choose`（模型变更判定、`kernel` 选择与 `_guard_prompt_receipts` 防重校验）
    - `_guard_prompt_receipts` / `_history_key` / `read_private` / `private_dir` / `atomic_json`
    - `_history_workspace` / `_remember_history_workspace`（公开会话 `history-workspaces` 路由写入与查回）
    - `_attach`（热工具续轮按公开 `original.scope == scope` 核对）
    - `_turn` / `ParkToolTurn` / `_execute`（`session.json`、`cancelled/`、`unresolved/` 落盘均严格早于 `self.attached.discard`）
  - `services/orchestrator/agy_kernel_release.py`：`REGISTRATION_BYTES`、`REGISTRATION_SHA256`、`REGISTRATION_KERNELS`
  - `deploy/flower2api/SYSTEM-UPDATES.md`：现役 `1.6.1-v2` 归档字节、SHA-256 与内核摘要登记
  - `deploy/flower2api/agy_artifact.py`：`prepare_registration`（确定性重建并校验 `agy-1.5.20-registered-candidates.tar.gz`）
  - 回归测试：`agy-candidates/tui-1.5.20/services/orchestrator/test_tui_checkpoint_resume.py`、`deploy/flower2api/test_agy_artifact.py`
- **遵循的 `.trellis/spec/` 不变量**：
  - `.trellis/spec/gateway/backend/service-agy-v2-hardening.md`：单一权威校验边界，禁止跨层重复叠加硬拒绝；禁止以 409 把可继续会话锁死；继续严格拦截尾轮未配对工具结果。
  - `.trellis/spec/orchestrator/backend/v3-agy-v2-compat-core.md`：无工具 `side_candidate` 保持无状态临时工作区且不破坏主工作区 `parked_tool`；`timed_out_input` / `uncertain_attempt` / `cancelled/` / `unresolved/` 防重回执不可绕过；`tui_history_fork=true` 仍要求非空历史；隔离工作区通过 `history_origin` 与 `history-workspaces` 维持后续热缓存命中。
- **写前红队审查（`rt-mxzi747q-02a26b`，Codex）分诊采纳记录**：
  - ✅ 采纳 **P0-1**（原停放批次恢复为 `ready` 后，依赖可变停放锚点寻址会丢失隔离工作区防重）→ 改为在公开会话 `sessions/<scope>/parked-new-dialogue/<full_key>.json` 落盘独立单轮防重指针，与 `parked_tool` 彻底解耦，所有 `checkpoint_scope and not history` 请求均优先核对。
  - ✅ 采纳 **P1-1**（确定性散列复用已进入 `ready` 的隔离工作区会导致同文重开串入旧对话或撞 `agy_tui_system_prompt_session_changed`）→ 每次受放行开启新对话均分配全新工作区 `next_scope = _digest([scope, request_id])`（同 `history_fork`）；隔离目标已 `ready` 或写前无回执退回 `empty` 时视作已结算并轮换新工作区，同时旧多轮历史继续保留在 `history-workspaces`；顺带消除 8 跳链式循环，降为严格 O(1)。
  - ✅ 采纳 **P2-1 [BLOAT]**（重复调用 `_history_key(body['contents'])`）→ 在进入单轮路径时计算一次 `full_key` 与 `guard_keys`，全程复用。
- **写后红队第 1 轮（`rt-mxzj85du-fcee37`，Codex）分诊采纳记录**：
  - ✅ 采纳 **P0-1**（停放前换模型在 `model_scope = _digest([scope, 'model', value['model']])` 留下的在途/`cancelled`/`unresolved`/崩溃 `active` 态，在停放后跨模型单轮隔离路径未核对）→ 抽离 `_guard_workspace_replay()` 并在跨模型停放隔离前同步核对 `model_scope`。
  - ✅ 采纳 **P1-1**（隔离工作区热续轮遇空白正文走 `recoverable_tool` 签发 `tool_history_ready=True` 时未补写 `history-workspaces` 路由）→ 扩展 `_turn()` 收口 `if parked_timeout or recoverable_tool:` 同步调用 `_remember_history_workspace(value, folder.name, prefix)`。
  - ✅ 采纳 **P1-2**（主会话停放期间两个不同模型对同文返回相同正文时，`history-workspaces/<key>.json` 互相覆盖导致后续续轮报 `agy_tui_session_model_changed`）→ `_remember_history_workspace()` 与 `_history_workspace()` 按 `_digest(['model', model, key])` 优先区分模型路由，同时保留旧无模型 `<key>.json` 兼容回退。
  - ✅ 采纳 **P2-1**（`_execute()` 在进入 `_turn()` 前的 PDF/媒体/换代写前拒绝路径未统一清理 `dialogue_guard_path`）→ 增加 `entered_turn` 标志并在 `_execute()` `finally` 持锁段于 `not entered_turn` 时统一调用 `_clear_dialogue_guard(initial_value)`。
  - ✅ 采纳 **P2-2 [BLOAT]**（删除已无任何调用点的死代码 `_guard_side_query_receipts()`）。
- **写后红队第 2 轮（最终封顶轮，`rt-mxzjws6q-69c7d8`，Codex）分诊采纳记录**：
  - ✅ 采纳 **P0-1**（隔离工作区热续失败落 `recoverable_tool` + `unresolved` 后，冷续恢复成功未解除原首轮公开指针 `parked-new-dialogue/<full_key>.json` 导致后续同文重开持续 409）→ 在 `recoverable_tool` 检查点持久化 `dialogue_guard_key`，于精准冷续恢复收口（`ready`/`stop_history_key`/`ParkToolTurn`）持锁核对目标工作区一致后经 `_clear_recovered_dialogue_guard()` 解除公开指针（恢复前仍拦截，且保留其他 `unresolved` 回执）。
  - ✅ 采纳 **P1-1**（Gemini 主工作区停放回填在双模型/同模型相同工具参数场景可能被隔离工作区的无模型或无 ID 归一化路由抢占）→ `_remember_history_workspace()` 仅写入模型专属路由键，`_history_workspace()` 按「精确键（模型→旧无模型带模型归属校验）→ 主工作区精确停放调用 ID 优先（`_main_parked_matches()`）→ 无 ID 归一化键（模型→旧无模型带模型归属校验）」分层路由。

### 2. 方案对比（最简基准 vs 完整方案）

| 维度 | 方案 A：监督器单层 O(1) 新鲜隔离工作区 + 公开会话单轮防重指针（推荐） | 方案 B：网关强放行 `tui_history_fork` 或直接覆写 `parked_tool` |
| --- | --- | --- |
| 核心思路 | 仅在 `TuiSupervisor` 维护单一权威边界：所有绑定会话的无历史单轮请求（`checkpoint_scope and not history`）先在公开会话 `parked-new-dialogue/<full_key>.json` 核对前一次隔离单轮的在途/未决/取消防重状态（O(1)）；命中 `parked_tool` 且 `not side_candidate` 时，核对原工作区防重回执后分配全新隔离工作区 `next_scope = _digest([scope, request_id])`、设 `history_origin = scope`，并在全部预检通过后、启动线程前原子写入防重指针；原 `parked_tool` 零破坏。 | B1：直接清空/覆盖 `session.json` 中的 `parked_tool`；或 B2：改 Rust 网关让 `contents.len()==1` 走 `tui_history_fork=true` 二次重试并放宽监督器空历史分叉禁止条件。 |
| 改动范围 | `tui_supervisor.py`（约 45 行）+ 内核归档元数据 2 处（`agy_kernel_release.py`、`SYSTEM-UPDATES.md`）+ Python 回归单测；**零 Rust 网关改动、零协议变更、零 DB 迁移**。 | 跨 Rust 网关与 Python 监督器双端改造 + 破坏 `tui_history_fork` 非空历史合同，或 B1 破坏并行主轮停放缓存。 |
| 优点 / 风险 | **优点**：首轮一次成功（零额外往返）；原 `parked_tool` 完好，真实回填仍享热缓存；防重指针锚定公开 `scope` 且与 `parked_tool` 解耦（原批次恢复后仍防双发）；每次重开均为全新工作区（不串旧对话、不撞系统词 409）；同时覆盖同模型/换模型、有效/过期停放、Messages/Gemini 双协议与全部工具。<br>**风险**：需重建 `1.6.1-v2` 登记包并在升级时刷新账号内核。 | **B1 硬伤**：并行主轮停放检查点会被单轮请求误摧毁。<br>**B2 硬伤**：每次必先撞一次 409 再二次派发；违背 `tui_history_fork` 非空历史契约与单一权威边界原则。 |
| 取舍结论 | ✅ **推荐**（O(1)、单层权威边界、防重与可继续性双全） | ❌ 因破坏原停放检查点或跨层冗余放弃 |

### 3. 精确契约与数据/接口变更

- **对外 API / HTTP 头 / DB Schema**：**无任何变更，无数据库迁移**。
- **私有磁盘布局复用**：
  - 复用 `sessions/<scope>/` 私有目录权限（0700）与 `atomic_json`（0600），新增单轮防重指针子目录 `sessions/<scope>/parked-new-dialogue/<full_key>.json`（内容仅 `{'scope': '<64位小写hex>'}`），与既有 `sessions/<scope>/history-workspaces/<key>.json` 同结构、同安全校验（`read_private` + `SESSION_KEY` 校验，拒收符号链接与篡改文件）；并在 `services/orchestrator/agy_environment.py::clear_work_copies()` 的防重凭据保留集合中同步加入 `'parked-new-dialogue'`，确保跨容器重启/清理后未决或已取消隔离单轮防重不失效。
- **`TuiSupervisor._guard_parked_new_dialogue(scope, full_key, guard_keys)`（新增私有辅助方法，持 `self.condition` 调用）**：
  1. 读取 `guard_path = self.sessions / scope / 'parked-new-dialogue' / (full_key + '.json')`；若不存在（`FileNotFoundError`）直接返回。
  2. 通过 `read_private(guard_path)` 读取并校验 `target_scope` 为合法 `SESSION_KEY`；若损坏、为符号链接或结构非法，fail-closed 抛出 `InputError('agy_tui_session_uncertain')`。
  3. 若 `target_scope in self.attached`：立即抛出 `InputError('agy_tui_session_busy')`（并发同文零双发，无论原主会话 `scope` 是否仍处于停放态）。
  4. 对 `target_folder = self.sessions / target_scope` 执行 `_guard_prompt_receipts(target_folder, guard_keys)`：若 `target_scope` 存在 `cancelled/` 或 `unresolved/` 防重回执，立即抛出 `agy_tui_turn_cancelled` / `agy_tui_session_uncertain`。
  5. 读取 `target_folder / 'session.json'`（`FileNotFoundError` 视作无持久化状态；`OSError`/`ValueError`/非 `dict` 均 fail-closed 抛 `agy_tui_session_uncertain`）：
     - 若 `target_state.get('phase') == 'active'` 或 `'timed_out_input' in target_state` 或 `'uncertain_attempt' in target_state`：立即抛出 `InputError('agy_tui_session_uncertain')`（覆盖进程强杀/崩溃遗留 `active` 与超时未核对态）。
     - 否则（`phase == 'ready'` 已正常完成，或 `phase == 'empty'` 且无 `timed_out_input`/`uncertain_attempt` 且无 `cancelled/`/`unresolved/`，含前次写前失败、空超时或再次停放）：判定前次隔离单轮已安全结算，清理该陈旧指针文件（`guard_path.unlink(missing_ok=True)`）后返回放行。
- **`TuiSupervisor._choose(scope, value, history, *, verified_history=False, side_candidate=False)` 精确行为变更**：
  1. 定义条件 `parked_new_dialogue = (not history and required_actor is None and bool(previous) and 'parked_tool' in previous and not previous.keys() & {'uncertain_attempt', 'timed_out_input'})`。
  2. 在 `if previous.get('model') != model:` 分支中，将 `elif not side_candidate or 'parked_tool' not in previous:` 放宽为 `elif not parked_new_dialogue:`；后续仍完整执行 `_guard_prompt_receipts(folder, keys)` 与 `history_prompt_key` 检查。
  3. 在 `kernel` 选择处：满足 `parked_new_dialogue`（覆盖 `parked_side_query` 与非侧路单轮新对话）时不加载 `previous.get('kernel')`，沿用当前活跃 `kernel`，避免旧停放引用已卸载内核时误报 `agy_tui_adapter_unavailable`。
- **`TuiSupervisor.submit(raw)` 精确行为变更**：
  1. 当 `checkpoint_scope and not history` 时，**仅计算一次** `full_key = _history_key(body['contents'])` 与 `guard_keys = (value['prompt_sha256'], full_key, *(['recovery-' + value['plain_input_key']] if value['plain_input_key'] is not None else ()))`（修复 P2-1）。
  2. 在 `if checkpoint_scope in self.attached:` 之后、`_choose()` 之前，对所有 `checkpoint_scope and not history` 调用 `self._guard_parked_new_dialogue(scope, full_key, guard_keys)`（注意：既保护 `scope` 自身也覆盖 `scope` 停放恢复为 `ready` 后的同文重试，甚至跨有无工具标志的同文重试，彻底根治 P0-1）。
  3. 在 `_choose()` 之后（含 `agy_tui_new_dialogue_model` 切换后的目标目录），当 `checkpoint_scope and not history and not side_candidate and parked and not uncertain_attempt and 'timed_out_input' not in previous` 时：
     - 对当前停放目录执行 `_guard_prompt_receipts(self.sessions / checkpoint_scope, guard_keys)`；
     - 派生全新隔离工作区 `checkpoint_scope = _digest([scope, request_id])`（同 `history_fork`，彻底根治 P1-1），并检查 `if checkpoint_scope in self.attached: raise InputError('agy_tui_session_busy')`；
     - 设置 `value['history_origin'] = scope`（始终锚定公开会话散列，保证 `_remember_history_workspace` 与 `restart.origin` 对齐），重置 `value['history_prompt_key'] = verified_history or history_fork`；
     - 调用 `chosen = self._choose(checkpoint_scope, value, history, side_candidate=side_candidate)` 并刷新 `previous`、`uncertain_attempt`、`parked`；
     - 记录 `dialogue_guard_path = private_dir(self.sessions / scope / 'parked-new-dialogue') / (full_key + '.json')`（待全部预检通过后落盘）。
  4. 仅在所有写前预检（图片/系统策略/调用方工具支持）全部通过后、登记 `self.jobs` / `self.attached` 与启动线程前的同一 `with self.condition:` 临界区内，执行 `atomic_json(dialogue_guard_path, {'scope': checkpoint_scope})`；若 `threading.Thread(...).start()` 抛 `RuntimeError`，在回滚 `self.jobs` / `self.attached` 的同时删除该 `dialogue_guard_path`。
- **内核归档登记**：
  - 重新打包确定性 `1.6.1-v2` 归档，同步更新 `services/orchestrator/agy_kernel_release.py`（`REGISTRATION_BYTES`、`REGISTRATION_SHA256`、`REGISTRATION_KERNELS`）与 `deploy/flower2api/SYSTEM-UPDATES.md` 对应登记摘要。

### 4. 并发、超时与失败回滚路径

- **并发 / 重入与防双发**：
  - 指针读取/校验、指针写入、`self.attached.add(checkpoint_scope)` 全程在 `with self.condition:` 同一锁内完成，零 TOCTOU 窗口；
  - 相同单轮输入并发到达时，第二笔经 `parked-new-dialogue/<full_key>.json` 查到 `target_scope in self.attached` 立即返回 `agy_tui_session_busy`（即使原 `scope` 在途恢复了 `parked_tool` 也不绕过）；
  - 不同单轮输入（不同 `full_key`）互不阻塞，各自拥有独立防重指针与隔离工作区。
- **取消、超时与崩溃恢复**：
  - `_execute()` 的 `finally` 保证 `session.json`（`ready`/`parked_tool`/`restore`）、`cancelled/`、`unresolved/` 全部落盘早于 `self.attached.discard`；
  - 隔离工作区写前取消写 `cancelled/`、写后中断写 `unresolved/` 或崩溃留 `phase='active'` → 后续同文重试无论主会话是否已恢复为 `ready`，均经 `parked-new-dialogue/<full_key>.json` 严格拦截，原厂写入次数恒为 1；
  - 隔离工作区写前首输出超时或 `empty_timeout` 恢复为干净 `empty` 且无回执 → 下次重试判定已结算并自动轮换新工作区，不锁死 409；
  - 隔离工作区正常 `ready` 后再次以同文重开（含更换系统词）→ 判定已结算并轮换全新工作区，不串上下文、不报系统词 409，且旧多轮历史仍在 `history-workspaces` 可热续。
- **失败回滚**：
  - 预检阶段抛错时指针尚未写入，零脏文件；
  - `atomic_json` 写指针异常在 `self.jobs`/`self.attached` 变更前抛错，零残留状态；
  - `Thread.start()` 抛 `RuntimeError` 时原子清理 `self.jobs`、`self.attached` 与 `dialogue_guard_path`；
  - 原 `sessions/<scope>/session.json` 全程只读、零修改。

### 5. 真实行为验证计划

- **Python 监督器真实入口单测（`test_tui_checkpoint_resume.py` 及 `test_agy_artifact.py`）**：
  1. **核心正向（Messages + 任意工具）**：停放 `parked_tool` 后同会话发带工具声明（如 `Bash`/`Read`/`ToolSearch`）的单轮无历史请求（含同模型与切换模型），首轮一次成功；随后第 2 轮普通续问与热/冷工具续轮通过 `history-workspaces` 命中隔离工作区并复用热缓存。
  2. **原停放检查点完好性**：新对话执行前后原 `sessions/<scope>/session.json` 字节完全不变；随后发来原工具批次的合法回填仍命中 `checkpoint_resume == "parked_tool"` 热恢复。
  3. **P0-1 专项双侧回归（原停放恢复后防重不失守）**：原会话 A 停放 → 单轮 X 隔离至 B 并分别模拟三种未决形态（(a) B 在途运行中；(b) B 写入后异常留 `unresolved/`；(c) B 写后取消留 `cancelled/`；(d) B 崩溃留 `phase='active'`）→ A 收到原工具合法回填恢复为 `ready` → 再次重试同文 X，断言全部被拦截（`agy_tui_session_busy` / `agy_tui_session_uncertain` / `agy_tui_turn_cancelled`），原厂写入次数恒为 1。
  4. **P1-1 专项回归（隔离工作区 `ready` 后同文重开不串上下文且支持换系统词）**：原会话 A 保持停放 → 单轮 X 在 B1 正常完成 `ready`（系统词 S1）→ 再次提交相同首轮正文 X 且更换系统词 S2 → 断言在全新隔离工作区 B2 一次成功，不继承 B1 上下文也不报 `agy_tui_system_prompt_session_changed`，且 B1 的完整第 2 轮历史仍可经 `history-workspaces` 命中 B1。
  5. **过期停放 + Gemini 协议 + 隔离后再次停放重开 + 负向安全边界**：
     - `parked['expires_at_ms'] = 0`（已过期）下发单轮带工具请求正常成功；
     - `messages_history=False`（Gemini）单轮带工具请求可隔离执行且第 2 轮命中 `history-workspaces`；
     - B1 自身再次停放后同文重开可在 B2 成功且 B1 的停放回填仍有效；
     - 带非空历史但前缀不符的工具回填仍严格报 `gemini_pending_history_mismatch`；防重指针损坏/符号链接 fail-closed 报 `agy_tui_session_uncertain`；无工具 `side_candidate` 行为零回归。
- **确定性内核打包与全量门禁**：
  - 两次独立构建验证 `1.6.1-v2` 归档字节与内核 SHA-256 完全一致，并通过 `agy_artifact.prepare_registration`；
  - 运行 `test_tui_checkpoint_resume.py`、`test_agy_artifact.py`、`services/orchestrator/test_agy_kernel_selection.py`、`deploy/flower2api/test_system_release.py`、`deploy/flower2api/test_agy_images.py`；
  - 写后执行 `ftl red-team --mode diff` 独立只读审查。
