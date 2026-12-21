# AGY V2 TUI 工具预算自动按需加载（Plan A）

## 背景与根因

- AGY 1.5.20 的 V2 TUI（`agy --agent flower-agy-tui`）默认 `CustomizationTokenBudget = 20,000` token（按 `ceil(utf8_bytes / 3)` 计算 `name + "\n" + description + "\n" + schema_json`，且每个 eager MCP 工具还会额外注入 `toolSummary` 参数），V2 CLI 无法通过参数、配置或环境变量调高该预算。
- 当前 `CallerTools.configure` 把全部工具写成 `eager: True`。当客户端携带较多工具（如 Claude Code 50 工具 ≈ 32k token，即使前置已拦截 `Artifact*`/`DesignSync` 仍超 20k）时，AGY 会静默把超出预算的尾部工具裁掉（`STATUS_TRUNCATED`）。
- 设为 `eager: False`（lazy）的 MCP 工具仅占极小名称占位，不会被裁剪；模型可通过内置 `read_resource` 读取 schema，再通过 `call_mcp_tool` 调用。且 `ReadResourceTool` 单条 `contents[i].text` 超过 `McpToolConfig.MaxOutputBytes = 10240` 字节时才会落盘 offload，但会遍历 `contents` 数组逐条检查，而 `ReadResourceStringConverter` 会原样拼接全部 `contents`。

## 目标

1. 在 `20,000` token 预算内优先保持高频核心工具 `eager: True`，超出安全预算的其余工具自动降级为 `eager: False`（按需加载），避免任何工具被 AGY 裁剪。
2. 在 `tui_caller_stdio.py` 内直接通过 MCP `resources/list` 与 `resources/read` 从内存返回工具定义，不放开宿主磁盘 `read_file(*)`，并对超长 schema 分片返回避免触发 AGY `10240` 字节 offload。
3. 在 `flower-agy-tui` Agent 提示中补一句简洁指引，让模型对 `Lazy` 工具改用 `read_resource` + `call_mcp_tool`。
4. 修复 `call_mcp_tool` 无参调用与流式期间内置工具（`read_resource` / `list_resources` / `manage_task`）的 `live_call` 边界问题。
5. 补齐针对性单测，重建 AGY 1.5.20 登记包并同步摘要与发布文档。

## 硬约束（必须严格遵守）

- **极简干净，禁止过度防御**：不要增加多余的参数校验、防御性兜底、重复兼容层或抽象封装；严格沿用仓库现有简洁风格（直接表达、少分支、无废话）。
- **全部工作在当前 worktree 内完成**，禁止执行 `git commit` 或 `git push`。
- 保持向后兼容：所有工具都在安全预算内时，全部保持 `eager: True`，不写 `lazy.json`，行为与改造前一致。

## 具体改动清单

### 1. `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_caller_tools.py`

1. **按预算划分 eager / lazy**：
   - 定义清晰常量：
     - `EAGER_TOKEN_BUDGET = 17500`（在 AGY `20000` 上限下预留安全余量）
     - `EAGER_OVERHEAD_BYTES = 300`（含 AGY 注入的 `toolSummary` 和前缀开销）
     - `LAZY_OVERHEAD_BYTES = 60`（lazy 名称占位开销）
     - `CORE_EAGER_TOOLS`（按优先级排序的高频常用工具名元组）：
       ```python
       CORE_EAGER_TOOLS = (
           'Read', 'Edit', 'Write', 'MultiEdit', 'Glob', 'Grep', 'LS',
           'Bash', 'PowerShell',
           'Agent', 'Task', 'AskUserQuestion', 'SendMessage', 'Skill',
           'WebFetch', 'WebSearch', 'ToolSearch', 'ListAgents', 'TaskStop', 'TaskOutput',
           'TodoWrite', 'TodoRead', 'TaskCreate', 'TaskUpdate', 'TaskList', 'TaskGet',
           'NotebookEdit', 'LSP',
           'EnterPlanMode', 'ExitPlanMode', 'EnterWorktree', 'ExitWorktree',
           'Monitor',
       )
       ```
   - 写一个紧凑的 `_select_eager(registered, names)` 函数：
     - 每个工具按 AGY 估算公式计算：
       - `raw_bytes = len(f"{item['name']}\n{item.get('description', '')}\n{json.dumps(item['inputSchema'], ensure_ascii=False, separators=(',', ':'))}".encode())`
       - `eager_cost = (raw_bytes + EAGER_OVERHEAD_BYTES + 2) // 3`
       - `lazy_cost = (len(item['name'].encode()) + LAZY_OVERHEAD_BYTES + 2) // 3`
     - 初始 `used = sum(lazy_cost)`。
     - 排序规则：
       1. 原名（`names[wire]['name']`）在 `CORE_EAGER_TOOLS` 中的工具，按其在 `CORE_EAGER_TOOLS` 中的顺序优先分配；
       2. 其余工具按 `eager_cost` 从小到大（相同则按原声明顺序）填充剩余预算。
     - 贪心循环：若 `used + (eager_cost - lazy_cost) <= EAGER_TOKEN_BUDGET`，将 `wire` 加入 `eager` 并累加 `used`；否则留作 lazy。
     - 返回 `frozenset`（eager 的 wire 名集合）。
2. **`CallerTools.__init__` 与 `configure`**：
   - 计算 `self.eager = _select_eager(registered, self.names)`，`self.lazy = frozenset(self.names) - self.eager`。
   - 仅当 `self.lazy` 非空时写 `publish(self.folder / 'lazy.json', sorted(self.lazy))`。
   - `configure` 中改为 `'tools': {name: {'eager': name in self.eager} for name in self.names}`；`settings['permissions']['allow']` 保持放行全部工具（`call_mcp_tool` 复用同一 `mcp(flowercaller/<name>)` 规则）。
3. **修复 `call_mcp_tool` 省略/空 `Arguments` 与流式 `live_call`**：
   - `_public_call`：当 `name == 'call_mcp_tool' and args.get('ServerName') == SERVER` 时，`tool = args.get('ToolName')`，`args = {} if args.get('Arguments') is None else args.get('Arguments')`（仍拒绝非 dict）。
   - `session_mcp_capability`：同步允许 `call_mcp_tool` 的 `Arguments` 为 `None`（省略）或 `dict`。
   - `_bind`：读取 `wire_args = {} if params.get('arguments') is None else params.get('arguments')`（仍要求 `isinstance(wire_args, dict)`）。
   - `CallerTools.live_call`：`if not call['id'] or call['id'] in self.used_ids or is_internal_call(call): return None`（避免流式阶段模型调用 `read_resource`/`list_resources`/`manage_task` 时误抛 `agy_tui_native_tool_mismatch`）。

### 2. `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_caller_stdio.py`

- 常量 `RESOURCE_PREFIX = 'schema://'`、`RESOURCE_CHUNK_BYTES = 8192`（低于 AGY `ReadResourceTool` `10240` 字节 offload 阈值）。
- 启动读取 `definitions.json`，构建 `by_name = {item['name']: item for item in tools}`，若 `lazy.json` 存在则加载 `lazy = set(...)`，否则空集。
- 增加简洁的 `_chunk_utf8(text, limit)`（按 UTF-8 字节长度切分，不截断多字节字符；`<= limit` 直接返回 `[text]`）。
- `initialize` 声明 `'capabilities': {'tools': {}, 'resources': {}}`。
- `resources/list`：返回 `{'resources': [{'uri': RESOURCE_PREFIX + item['name'], 'name': item['name'], 'mimeType': 'application/json'} for item in tools if item['name'] in lazy]}`。
- `resources/read`：取 `uri = params.get('uri')`，匹配 `RESOURCE_PREFIX + wire_name` 且 `wire_name in by_name` 时，将 `by_name[wire_name]` 序列化为紧凑 JSON 并经 `_chunk_utf8(..., RESOURCE_CHUNK_BYTES)` 封装为 `{'contents': [{'uri': uri, 'mimeType': 'application/json', 'text': chunk} for chunk in chunks]}`；其余走原有未知请求错误分支。
- `tools/call`：允许 `params.get('arguments') is None` 等价于 `{}`（仍要求 `dict`）。

### 3. `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/interactive.py`

- 定义 `LAZY_TOOL_HINT`：
  ```python
  LAZY_TOOL_HINT = (
      f'\nFor any Lazy tool under {SERVER}, do not read local schema files on disk; '
      f'call read_resource with ServerName="{SERVER}" and Uri="schema://<toolName>" '
      'to inspect its schema, then invoke it via call_mcp_tool.\n'
  )
  ```
- `_paths` 中：当 `caller` 存在时，写 `spec = AGENT.replace('inheritMcp: false', 'inheritMcp: true') + LAZY_TOOL_HINT`，无 `caller` 时保持 `AGENT` 不变（因为 AGY 会冻结首轮 Agent 正文，带工具会话始终带这一句即可兼容中途新增工具，无需在 `tui_supervisor.py` 额外加状态）。

### 4. 单测与 1.5.20 登记包同步

- 在 `deploy/flower2api/test_agy_artifact.py` 补充紧凑单测，覆盖：
  1. 预算内全部 `eager: True` 且无 `lazy.json`；超预算时核心工具优先 `eager: True`、非核心小工具补位、超预算大工具 `eager: False` 且写 `lazy.json`，`permissions.allow` 仍覆盖全部工具。
  2. `tui_caller_stdio.py`：`initialize` 声明 `resources`、`resources/list` 仅返回 lazy 工具、`resources/read` 返回正确 JSON 且超过 `8192` 字节（含中文多字节字符）时拆为多片 `<= 8192` UTF-8 字节且拼接等价、未知 URI 返回错误、`tools/call` 兼容 `arguments: null` / 省略。
  3. `CallerTools.live_call` 跳过 `read_resource` / `list_resources` / `manage_task` 不报错；`call_mcp_tool` 正常参数、省略 `Arguments`、`Arguments: null` 在 `live_call` / `observe` / `session_mcp_capability` 全链路通过。
  4. `_paths` 在有/无 `caller` 时正确包含/省略 `LAZY_TOOL_HINT`。
- 使用 `python3 -B deploy/flower2api/agy_artifact.py prepare-registration --directory <tmp>` 重建确定性 1.5.20 登记包，并同步更新：
  - `services/orchestrator/agy_kernel_release.py`（`REGISTRATION_BYTES`、`REGISTRATION_SHA256`、V2 内核哈希）
  - `deploy/flower2api/SYSTEM-UPDATES.md`（同步归档 SHA-256 及相关说明）

## 验收命令

1. `python3 -B -m unittest deploy/flower2api/test_agy_artifact.py`
2. `python3 -B -m unittest services/orchestrator/test_agy_kernel_selection.py`
3. `python3 -B -m unittest agy-candidates/tui-1.5.20/services/orchestrator/test_agy_resource_efficiency.py`
