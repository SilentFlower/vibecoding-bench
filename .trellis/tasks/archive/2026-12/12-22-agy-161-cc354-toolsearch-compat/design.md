## 技术方案设计：AGY 1.6.1 零缓存丢失兼容 Claude Code 2.1.354 ToolSearch 与辅助链路修复

### 1. 现有约束与真实锚点
- **涉及模块与真实符号**：
  - **AGY V2 `1.6.1` 运行时适配包**（`agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/`）：
    - `tool_schema.py`：`mcp_declarations`、`extend_mcp_declarations`（新增）、`caller_arguments`、`_wrap_caller_schema`
    - `tui_caller_stdio.py`：`serve`（冻结 `definitions.json` / `lazy.json` 返回 `tools/list` / `resources/list`；按 `(st_ino, st_mtime_ns, st_size)` 只读热读 `extra_definitions.json` 承接 `tools/call` 与 `resources/read`）
    - `tui_caller_tools.py`：`ALWAYS_LAZY_TOOLS`（新增）、`CORE_EAGER_TOOLS`、`_select_eager`、`has_lazy_tools`、`monotonic_tool_delta`（新增）、`build_tool_reference_lookup` / `expand_response_tool_references` / `expand_tool_references`（新增）、`CallerTools.__init__` / `configure` / `listed` / `can_add_tools` / `add_tools`
    - `interactive.py`：`Conversation.__init__`（支持 `frozen_tools` 与 `extra_tools`）、`Conversation.can_add_tools` / `Conversation.add_tools`、`Conversation._deliver`
    - `tui_supervisor.py`：`_messages_auxiliary`（补齐 `2.1.354` `AWAY_SUMMARY_PROMPT_2_1_354`、`SUGGESTION_SHA_2_1_354`、`SUGGESTION_PROBABILITY_SHA_2_1_354`、`TITLE_SYSTEM_SHA_2_1_354` 与自定义语言标题尾行）、`_split_frozen_tools`（新增，统一服务普通 `ready` 重启、`_resume_checkpoint`、`_select_shadow_fork` 与 `parked_tool`）、`finish_tools`、`_attach`、`_turn`、`parked_tool`、`idle` 复用
  - **登记包身份锚点**：`services/orchestrator/agy_kernel_release.py`（重建单 `1.6.1-v2` 登记包后同步 `REGISTRATION_BYTES`、`REGISTRATION_SHA256`、`REGISTRATION_KERNELS`）
  - **网关 Rust**（`services/gateway/src/`）：
    - `service/gemini/messages.rs`：`model_identity_line`（补齐短格式 `You are powered by the model <id>.`）
    - `handler/router.rs`：新增 `.route("/v1/messages/count_tokens/", post(gateway_count_tokens))`
    - `service/gateway.rs`：`GatewayService::normalize_messages_path` 同步归一化 `/v1/messages/count_tokens/`
    - `service/system_update.rs`：`middleware` 推理准入集合补齐 `"/v1/messages/count_tokens/"`
    - `service/runtime_transport.rs`：`direct_claude_metadata_request` 补齐 `"/v1/messages/count_tokens/"`
- **遵循的 `.trellis/spec/` 不变量**：
  - `.trellis/spec/gateway/backend/service-agy-v2-hardening.md`：反过度防御与会话可继续性优先；严禁跨层重复硬拦截；辅助轮严禁占主会话锁或写绑定。
  - `.trellis/spec/gateway/backend/service-agy-prompt-position.md`：`ignore` 档位必须保持客户端系统文本为零（绝不修改 `omit_system_prompt`，客户端延迟工具清单继续通过第四档「保留客户端扩展上下文」承载）。
  - `BatchKey::new`（`services/gateway/src/service/gemini/receipts.rs`）不将 `tools` 计入工具续轮键，因此网关热续轮天然透传扩充后的 `tools[]`，无需改动网关 `BatchKey` 或 `agy_tool_receipts` 表结构。
  - 真机 `agy-1.6.1` 已实证：不发送 `notifications/tools/list_changed`、永久冻结 Turn 0 `tools/list`，只要 Turn 0 存在 ≥1 个 Lazy 工具使 `agy-1.6.1` 在 Turn 0 注入 `call_mcp_tool` / `read_resource`，配合 `permissions.allow: ["mcp(flowercaller/*)"]`，后续跨轮调用未出现在 `tools/list` 的工具时 `call_mcp_tool` 与 `read_resource` 均直接放行成功，且 `systemInstruction` 与 `tools` 前缀 SHA-256 跨用户轮次 100% 逐字节不变。

### 2. 方案对比（最简基准 vs 完整方案）
| 维度 | 方案 A：发 `notifications/tools/list_changed` 热刷 | 方案 B：零缓存丢失版（冻结 Turn 0 `tools/list` + `extra_definitions.json` + `tool_reference` 展开）（推荐） |
| --- | --- | --- |
| 核心思路 | 工具增量时更新 `definitions.json` 并推送 `notifications/tools/list_changed` 让 `agy-1.6.1` 重拉 | 永久冻结 Turn 0 `definitions.json` / `lazy.json`，不发 `list_changed`；新增工具原子写入 `extra_definitions.json`，`ToolSearch` 回包就地展开 Schema 与 `call_mcp_tool` 指引 |
| 改动范围 | 需改 `tui_caller_stdio.py` 推通知、`CallerTools` 重刷列表、`tui_supervisor.py` 放行增量 | 同等级改动面（无通知推送竞态、无需等 `agy-1.6.1` 异步重拉同步屏障） |
| 优点 / 风险 | 实证硬伤：跨到下一条用户新消息时，`agy-1.6.1` 会刷新 `systemInstruction` 顶部的 `<mcp_servers>`，导致之前全部历史 Prompt Cache 失效重算一次；且需处理通知与下一轮 `tools/call` 的时序竞态 | **0% 缓存丢失**（当轮、跨用户轮、甚至 150s 停放 / `--resume` 恢复后 `<mcp_servers>` 与 `request.tools` 均 100% 冻结于 Turn 0）；零通知竞态；未登记工具仍由 `tui_caller_stdio.py`（`-32601`）与 `CallerTools.names` 双层 fail-closed 拦截 |
| 取舍结论 | ❌ 因跨用户轮次仍会打破前缀缓存并引入异步通知竞态放弃 | ✅ 采用 |

### 3. 精确契约与数据/接口变更
1. **无数据库迁移 / 无新表 / 无新对外 HTTP 字段 / 无新配置开关**。
2. **Eager / Lazy 预算与 `DeferredToolPlaceholder`（`tui_caller_tools.py`）**：
   - 新增 `ALWAYS_LAZY_TOOLS = frozenset(('DeferredToolPlaceholder',))`；`_select_eager()` 跳过 `original in ALWAYS_LAZY_TOOLS`（仍保留其极小 `lazy_cost` 占位），确保 `DeferredToolPlaceholder` 永不挤占 `19,000` Eager 预算，且在 Turn 0 存在 `DeferredToolPlaceholder` 时必然激活 `call_mcp_tool` / `read_resource`。
   - `CORE_EAGER_TOOLS` 末尾补充 `2.1.354` 内置工具（`CronCreate`, `CronDelete`, `CronList`, `ScheduleWakeup`, `PushNotification`, `ReportFindings`, `Workflow`, `StructuredOutput`），优先于外部 MCP 工具进入 Eager 预算。
3. **动态工具增量边界与 Wire 名称稳定性（`tool_schema.py` / `tui_caller_tools.py` / `tui_caller_stdio.py`）**：
   - **单一权威判定函数 `monotonic_tool_delta(previous_tools, incoming_tools) -> list[dict] | None`**：
     - 若两者等价（按名称集合与 `_same_json` 逐项相等）返回 `[]`；
     - 若 `previous_tools` 为空、或 `incoming_tools` 存在重名、或任意旧工具被删除/描述或 Schema 发生变更，返回 `None`（fail-closed，触发既有 `gemini_pending_results_mismatch` / 冷重建）；
     - 否则按入站顺序返回严格新增的 `delta` 列表。
   - **热增前置硬门禁**：仅当**冻结的 Turn 0 工具集至少包含 1 个 Lazy 工具**（`CallerTools.can_add_tools` 即 `bool(self.lazy)`，或检查点 `has_lazy_tools(frozen_tools)`）且新增工具名不与 `page_reader` 冲突时，才允许非空 `delta` 热增；若 Turn 0 全为 Eager（无 `call_mcp_tool`），则拒绝热增并安全回退 `gemini_pending_results_mismatch` / 冷重启，防止出现「白名单已登记但模型无任何调用入口」的死局。
   - **`extend_mcp_declarations(existing_names, new_definitions, max_name_length)`**：在既定 `occupied = set(existing_names)` 基础上仅对新工具分配可逆 wire 名与 `toolSummary` 包装，保证 Turn 0 已冻结的 wire 别名永不漂移、永不碰撞。
   - **`CallerTools` 与 `tui_caller_stdio.py`（修补红队 P1-1）**：
     - `CallerTools.__init__(folder, tools, *, extra_tools=())`：`tools` 作为 Turn 0 冻结表写入 `definitions.json` 与 `lazy.json`，`self.listed_names = frozenset(self.eager | self.lazy)` 仅记录首轮冻结 wire 名；`extra_tools` 经 `extend_mcp_declarations` 追加到 `self.names`（完整可调用白名单）与 `extra_definitions.json`；
     - `CallerTools.configure()` 仅对 `self.listed_names` 写入 `mcp_config.json` 的 `tools` 映射，并将 `permissions.allow` 写为 `['mcp(flowercaller/*)']`，同时保留全部原厂工具 `deny` 规则（安全边界由私有 stdio 脚本 `by_name ∪ extra_by_name` 与监督器 `self.names` 双层白名单严格守住）；
     - `CallerTools.listed(home)` **仅遍历 `self.listed_names`** 检查缓存文件（严禁等待永不进入 `tools/list` 的 `extra_tools`，彻底消除停放/重启恢复超时）；
     - `CallerTools.add_tools(delta)` 仅追加更新 `self.names` 与原子发布 `extra_definitions.json`，绝不改动 `definitions.json` / `lazy.json` / `self.listed_names`；
     - `tui_caller_stdio.py::serve()` 仅在 `by_name` 未命中时按 `extra_definitions.json` 的 `(st_ino, st_mtime_ns, st_size)` 刷新 `extra_by_name`，支持 `tools/call` 与 `resources/read(schema://<wire>)`，未知名称一律返 `-32601`；`tools/list` 与 `resources/list` 永久返回 Turn 0 快照。
4. **`ToolSearch` `tool_reference` 自动展开（`tui_caller_tools.py` / `tui_supervisor.py`，修补红队 P1-3）**：
   - 新增 `build_tool_reference_lookup(frozen_tools, extra_tools)`、`expand_response_tool_references(response, lookup_by_original)` 与 `expand_tool_references(results, caller)`：
     - 仅当 `messages_history=True` 且 `response.get('result')` 为 `list` 并包含至少一个 `{'type': 'tool_reference', 'tool_name': <str>}` 块时触发（其余 99% 普通工具回包原样零改动）；
     - 顺序遍历 `result` 列表：保留 `{'type': 'text', ...}` 原文，对每个命中 `lookup_by_original` 的 `tool_reference` 展开为清晰的纯文本块（含原名、若异名则明示 `wire_name`、若含 `toolSummary` 包装则明示 `Arguments: {"arguments": {...}}`、`call_mcp_tool(ServerName="flowercaller", ToolName="<wire>", Arguments=...)` 与 `read_resource(ServerName="flowercaller", Uri="schema://<wire>")` 指引、完整 `description` 与紧凑 JSON `inputSchema`；若该工具原本就在 Turn 0 Eager 中则一并注明可直调 `mcp_flowercaller_<wire>`）；未命中白名单的 `tool_reference` 保留原 JSON 不编造；
     - 拼装后以 `{'content': expanded_text}`（保留 `is_error` 若为真）替代交付副本的 `response`，从而零二次转义，且当展开后总字节超过 `MCP_OUTPUT_BUDGET`（10,112 B）时自动由 `interactive.Conversation._deliver` 中的既有 `plan_steer` 无损分片投递（复用既有 8 片 × 180,000 B 预留封装空间的切片预算，修补 P2-2）。
   - **停放恢复与冷历史降级统一支持（修补 P1-3）**：抽取 `_expand_history_tool_references(turns, tools, frozen_tools=None)`，在不改写原始 `history`（保护 `_history_key` 与回执身份）的前提下，对 `_resume_checkpoint` 的 `parked` 尾段以及降级到完整 `tui_history.native_history(history, ...)` 两条路径统一展开 `Messages` 入口的 `ToolSearch` `tool_reference` 回包。
5. **5 处工具比较边界、普通重启与影子会话冻结还原（`tui_supervisor.py` / `interactive.py`，修补红队 P1-2）**：
   - `restart` 检查点新增紧凑字段（总量 <1 KB，远低于 `session.json` 2 MiB 上限）：
     - `'tools': _digest(frozen_tools)`（保持原 64 字符格式，兼容老检查点与 `agy_environment.py`）
     - `'frozen_tool_names': [t['name'] for t in frozen_tools]`、`'frozen_has_lazy': has_lazy_tools(frozen_tools)`
     - 当已存在热增工具（`len(active_tools) > len(frozen_tools)`）时额外记 `'active_tools': _digest(active_tools)` 与 `'active_tool_names': [t['name'] for t in active_tools]`
     - **`restart_point()` 从当前实际结束轮 `current`（及 `actor.frozen_tools`）而非首轮 `value` 生成摘要**，避免工具循环内热增后 `restart` 丢失最新工具集。
   - 抽取共用纯函数 `_split_frozen_tools(saved, incoming_tools) -> tuple[list[dict], list[dict]] | None`，在 **普通 `ready` 重启（空闲驱逐/`compact_restart`/影子后重建）、`_resume_checkpoint`（停放/升级恢复）与 `_select_shadow_fork`（离席摘要/建议影子克隆）** 三条重启路径统一按 `restart` 字段加密级核对单调性并还原 `(frozen_tools, extra_tools)` 交给 `Conversation(..., tools=frozen_tools, extra_tools=extra_tools)`；老检查点沿用精确摘要匹配。
   - 5 处边界统一走 `monotonic_tool_delta` + `same_tool_definitions`（忽略工具排列顺序）+ `frozen_has_lazy` + `tool_reference` 发现门禁：
     1. `finish_tools`（2156 行）：纯只读校验单调增量、懒加载门禁与新增工具均在回包 `tool_reference` 中出现（**绝不在 `finish_tools` 阶段提前修改活进程 `actor.caller`**），校验通过将 `incoming_tools` 记入 `job.pending_tools`；重排重复提交按 `same_tool_definitions` 幂等放行；
     2. `_attach`（2079 行）：按同等规则与 `same_tool_definitions(incoming, pending_tools)` 校验，把 `value['tool_definitions']` 更新为新工具集并继承 `value['frozen_tools']`；
     3. `_turn` 交付前：热续轮拿到独占权后，若 `actor.tools` 有单调增量先调 `actor.add_tools(delta)` 再展开 `results` 中的 `tool_reference` 并 `resume_tools`；
     4. `parked_tool`（1272/3148 行）：`parked_payload` 同步记 `frozen_tool_names`；恢复时仅对带 `tool_reference` 发现证据的新增工具允许单调增量（满足 `frozen_has_lazy`）并保留扩充后的 `value['tool_definitions']` 与 `value['frozen_tools']`；
     5. `_resume_checkpoint`（615 行）、普通 `ready` / 影子恢复 与 `idle` 复用（3512 行）：`_split_frozen_tools` 仅放行检查点已解锁集合（及停放恢复中 `allowed_new_names` 显式引用的新工具），`idle` 复用按 `same_tool_definitions` 对齐活进程活跃集合；若新用户轮引入无 `tool_reference` 发现证据的新增工具，则安全退回重建进程重新发现 `tools/list`，杜绝模型不可见。
6. **其余 4 项 `2.1.354` 独立兼容修复（修补红队 P1-4 / P2-1）**：
   - **P1-3（`tui_supervisor.py::_messages_auxiliary`）**：与 `gateway.rs:7807-7868` 精确对齐：`AWAY_SUMMARY_PROMPTS` 纳入 `AWAY_SUMMARY_PROMPT_2_1_354`；`SUGGESTION_SHAS` 纳入 `SUGGESTION_SHA_2_1_354`（`b89856a9...`）与 `SUGGESTION_PROBABILITY_SHA_2_1_354`（`9389d4a0...`）；`TITLE_SYSTEM_SHAS` 纳入 `TITLE_SYSTEM_SHA_2_1_354`（`aabdbcec...`）；标题正文在有已核验 `systemInstruction` 时放行任意 `<session>\n...\n</session>\n\n...`，在 `ignore` 剥离 `systemInstruction` 时同时放行标准 `TITLE_PROMPT_SUFFIX` 与自定义语言单行尾缀 `Write the title in <lang>.`（≤128 字符、无换行）。遵循 `service-agy-v2-hardening.md` 既有影子权限契约：**离席摘要与两类建议命中 `shadow_fork`，标题请求沿独立临时工作区隔离执行且不触碰主会话**。
   - **P1-4（`services/gateway/src/service/gemini/messages.rs::model_identity_line`）**：除长格式 `You are powered by the model named <name>. The exact model ID is <id>[. Assistant knowledge cutoff is ...].` 外，同步匹配短格式 `You are powered by the model <id>[. Assistant knowledge cutoff is ...].`（要求 `<id>` 非空且不含空白字符，不误伤普通自然语言句子）。
   - **P2-6（`/v1/messages/count_tokens/` 尾斜杠）**：`router.rs` 注册 `.route("/v1/messages/count_tokens/", post(gateway_count_tokens))`，`gateway.rs::normalize_messages_path`、`system_update.rs::middleware` 与 `runtime_transport.rs::direct_claude_metadata_request` 同步兼容 `/v1/messages/count_tokens/`（不扩大至 `//` 或 `/extra`）。

### 4. 并发、超时与失败回滚路径
- **并发与单写者安全**：
  - `finish_tools` 阶段仅校验并暂存，**不修改** `actor.caller`；只有 `_follow_tool` 独占认领进入 `_turn` 主线程后才执行 `actor.add_tools(delta)`，杜绝工具轮取消/停放时脏写活进程白名单。
  - `tui_caller_stdio.py` 读 `extra_definitions.json` 与 `CallerTools.add_tools` 写入均通过 `publish()`（同目录 `NamedTemporaryFile` + `os.replace`）原子切换 inode，避免并发读到半写 JSON；且 `add_tools()` 在发布前校验 `page_reader` 冲突，失败前不落盘。
- **失败回滚与安全降级**：
  - 非单调变更（删除旧工具、修改旧工具描述/Schema）、无 Lazy 工具时的扩容、或与 `page_reader` 冲突，一律 fail-closed 返回 `gemini_pending_results_mismatch` / 拒绝 `idle` 与 `_resume_checkpoint` 复用，安全走既有冷重建 / `history_fork`，不损坏会话状态。
  - 展开 `tool_reference` 若超 10KB 且 `plan_steer` 因超既有分片预算（最多 8 片 × 180,000 B 预留封装空间）或不可规范化降级，沿用既有 `plan_steer` 降级机制并可通过 `read_resource("schema://<wire>")` 按需回读单个工具 Schema。
- **行为限制与对用户的影响**：
  - **当首轮工具集全部放入 Eager 且不含 `DeferredToolPlaceholder`（无任何 Lazy 工具）时，中途新增工具仍会回退冷重建**（因 `agy-1.6.1` 首轮未注入 `call_mcp_tool`，活进程无法调用未列出的新工具；Claude Code `2.1.354` 默认始终带 `DeferredToolPlaceholder`，不受影响）。
  - **会话中途删除或修改已有工具 Schema 仍会触发冷重建**（防止原厂模型基于旧 Schema 误调已删除或改签名的工具）。

### 5. 真实行为验证计划
- **离线真机 `agy-1.6.1` 容器全链路实测（使用本机 `flower2api-account` 镜像内真实 `/usr/local/bin/agy-1.6.1`，零真实账号/零付费模型调用）**：
  - 构造带 `DeferredToolPlaceholder` + `ToolSearch` 的 Turn 0，在断网容器中走通：Turn 1 调 `ToolSearch` → 返回 `tool_reference` + 扩充 `tools[]`（含长名 MCP 工具与带 `toolSummary` 工具）→ 同一活进程经 `call_mcp_tool` 执行新工具与 `read_resource("schema://<wire>")` → Turn 2 新用户消息续调另一新工具；
  - 断言全程无 `gemini_pending_results_mismatch` / `history_fork`，且每步发往本地假上游的 `systemInstruction` SHA-256 与 `tools` SHA-256 **100% 逐字节一致（0% 缓存丢失）**；同时断言未登记工具名被 `tui_caller_stdio.py` 拒绝（`-32601`）。
- **Python 单元测试（`deploy/flower2api/test_agy_artifact.py`）**：
  - `DeferredToolPlaceholder` 强制 Lazy 与 `CORE_EAGER_TOOLS` 优先级；
  - `monotonic_tool_delta`（单调增、重排不变、删工具拒、改 Schema 拒、空旧集拒）与 `extend_mcp_declarations`（别名不漂移、长名 + `toolSummary` 包装、冲突保护）；
  - `tui_caller_stdio.py` 冻结 `tools/list` + `extra_definitions.json` 热读 `tools/call` / `resources/read` + 未知工具 `-32601`；
  - `expand_tool_references` 正常展开、长名/包装指引、超 10KB 触发 `plan_steer` 无损送达、未知引用原样保留；
  - `tui_supervisor.py` 5 处边界（`finish_tools` + `_follow_tool` 热续、`parked_tool` 恢复、`_resume_checkpoint` 恢复含删除旧扩展工具拒绝、`idle` 复用、无 Lazy 工具时拒绝扩容），以及 `2.1.354` 4 类辅助模板识别（含自定义语言标题与 `shadow_fork` 命中）。
- **Rust 网关单元测试**：
  - `gemini/messages.rs`：`model_identity_line` 短格式（含/不含 cutoff、普通自然语言不误伤）在 `model_identity=false/true` 下的行为；
  - `gateway.rs` / `router.rs` / `system_update.rs` / `runtime_transport.rs`：`POST /v1/messages/count_tokens/` 经真实 `router::build_router` 返回正常估算/转发结果，而 `/v1/messages/count_tokens//` 与 `/extra` 保持非目标路径。
- **单 `1.6.1-v2` 登记包双重确定性重建**：独立跑两次 `prepare-registration` 验证字节长度与 SHA-256 100% 一致，并重跑 `verify_release_tests.py` + 写后只读红队 `ftl loop red-team --mode diff`。
