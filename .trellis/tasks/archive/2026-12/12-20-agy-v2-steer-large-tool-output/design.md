## 技术方案设计：AGY V2 超 10KB 工具回包 TUI `send-immediately` 无损插队与远程压缩补注兜底

### 1. 现有约束与真实锚点

- **涉及模块与真实符号**：
  - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/interactive.py`：
    - `_paths()`（写入 `settings.json`，当前含 `trustedWorkspaces`、`altScreenMode: 'always'`、`permissions`）
    - `client_cwd_hint(cwd)`、`LAZY_TOOL_HINT`、`native_text(text)`、`editor_prompt(prompt)`
    - `TextProjection`（`_visible_rows()`、`busy()`、`interrupted_editor()`）
    - `Terminal`（`send()`、`advance()`、`redraw()`、`PASTE_ECHO_TIMEOUT_SECONDS = .5`、`PASTE_SETTLE_SECONDS = .15`、`PASTE_MAX_WAIT_SECONDS = 1.`）
    - `_answer(home, resume, cursor, prompt, model, visible_prefix='', *, after_planner=None, cancel_receipt=False, image_count=None, allow_empty_suggestion=False, diagnostic=None, caller=None, published_tool_step=None)`（当前在 `user_step is not None` 时遇第二个 `USER_INPUT` 直接抛 `agy_tui_turn_ownership_changed`）
    - `Conversation`（`ask()`、`_wait()`、`resume_tools()`、`_deliver()`、`_interrupt()`）
  - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_caller_tools.py`：
    - `CallerTools.accept(results)`、`CallerTools._bind()`（第 625 行校验 `step_type IN (14,15)` 不得出现在同批前后工具步之间）、`CallerTools.deliver()`、`CallerTools.native_turn_expired()`
  - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py`：
    - `_try_append_cwd_hint()`、`_checkpoint_reminder()`、`<USER_REQUEST>` 轮 `LAZY_TOOL_HINT` 追加（1244–1252、1840–1845、3030–3042 行）
    - 工具循环中途远程压缩补注与 `delivered_with_reminders()`（2406–2459 行）
  - 确定性双内核登记包与规范同步：
    - `services/orchestrator/agy_kernel_release.py`（`REGISTRATION_BYTES`、`REGISTRATION_SHA256`、`REGISTRATION_KERNELS`）
    - `deploy/flower2api/SYSTEM-UPDATES.md`
    - `.trellis/spec/orchestrator/backend/v3-agy-candidate-and-homoglyph.md`
    - `.trellis/spec/orchestrator/backend/v3-agy-v2-governance-and-recovery.md`

- **真机 `agy-1.5.20` 容器实测结论（已实证，非猜测）**：
  1. 原厂二进制内置 Mendel 默认 `tool-output-max-bytes = 10240`（无本地覆写参数），且先在 MCP 文本前拼上 `Created At: ...\nCompleted At: ...\n`（实测 68 字节）后再判定是否超 10,240 字节：实测 `{'content': 'a' * 10150}`（总 10,218B）不截断，`{'content': 'a' * 10200}`（总 10,268B）触发中段截断；带 `result` 键的 JSON 回包按 JSON 转义后的字节计（`{'result': 'a\n' * 3500}` 原文 7,000B、JSON 转义后 10,513B 触发截断）。
  2. `agy-1.5.20`（及 `1.6.1`）原生支持 `settings.json` 中 `"queuedMessages": "send-immediately"`。工具挂起等待 MCP 回包期间，经 PTY 粘贴并回车提交文本后：
     - 屏幕在输入框上边框 `────` 正上方渲染 `▸ <首行预览>`（每条排队消息一行）与 `  ⎿  Sending to agent...`，同时页脚从 `esc to cancel` 切为 `  Press up to edit queued messages`；
     - MCP 回包完成后，原厂先将每条排队消息按顺序落盘为独立 `USER_INPUT`（`source: 'USER_EXPLICIT'`、`status: 'DONE'`、`<USER_REQUEST>\n...\n</USER_REQUEST>\n`），再送往模型并写出后续 `PLANNER_RESPONSE`；
     - 实测单条 15,213 字节、双分片连续 steer、以及 5 分片含 `\t` / ANSI 色码 / 开头 `/` 文本经 `native_text(editor_prompt(chunk))` 规范化后，均 100% 逐字节匹配 `transcript_full.jsonl`，上游收到完整 `HEAD/MID/TAIL` 且零截断、零重启、同会话保前缀缓存。

- **遵循的 `.trellis/spec/` 不变量**：
  - 严禁破坏单份共享 Python V2 源码（`1.5.20-v2` 与 `1.6.1-v2`）的确定性双内核登记包构建；
  - 严禁放宽未授权 `USER_INPUT` 的 `agy_tui_turn_ownership_changed` 归属保护；
  - 反过度防御与会话可继续性红线：可选优化路径在写前失败时必须干净降级，绝不污染主检查点或锁死会话；但一旦进入写后不可逆阶段（已向 MCP 写出占位符或已向 PTY 写入部分 steer 字节），必须 fail-closed 停止当前进程并交现有恢复链路重跑，绝不静默丢弃工具输出；
  - 零数据库迁移、零新增配置开关/外部 API 破坏性变更。

---

### 2. 方案对比（最简基准 vs 完整方案）

| 维度 | 方案 A（采纳）：`send-immediately` TUI steer 根治 + 失败降级防线 | 方案 B（仅止血，已由用户否决）：仅改 MCP 补注顺序与 `reminder_step` 延后 | 方案 C（过度设计，否决）：自研服务端 `output.txt` 代读拦截（仿 `agy-cli/spilled.mjs`） |
| --- | --- | --- | --- |
| 核心思路 | 在 `settings.json` 启用 `queuedMessages: "send-immediately"`；凡 MCP 工具回包文本超安全阈值（`10,112`B），等本批所有调用全部绑定后，将超长工具输出与/或压缩补注/用户插话切片经 TUI 192KB 通道无损插队送入同轮，MCP 回包仅返 54B 占位符；写前不可 steer 时干净降级至抗截断 MCP 路径（紧凑提示 → `user_followup` → 长规则 → 工具输出，长规则被截不误推 `reminder_step`）。 | 不动 PTY 与 MCP 通道，只修复压缩规则被截后下轮补回、`user_followup` 前置及容器 `output.txt` 提示。 | 放任 10KB 截断，拦截客户端 `Read`/`Bash`/`Python` 对容器 `output.txt` 的读操作在代理侧代答。 |
| 改动范围 | `interactive.py`、`tui_caller_tools.py`、`tui_supervisor.py`（3 个 V2 运行时文件）+ 登记包常量与单测/规范 | 同 3 个文件（局部逻辑） | 跨网关/监督器/工具参数语法解析器（Bash/Read/Python 解析，极易漏边与安全越权） |
| 优点 / 风险 | 彻底根治全部 >10KB 工具输出（`Read`/`Bash`/`Grep`）与 28KB 远程压缩规则中段截断，同会话保缓存；引入约 ~150 行 PTY 排队确认与转录校验逻辑，须真机容器实测把关。 | 风险极低，但日常所有 >10KB 工具输出仍被原厂腰斩。 | 多浪费 1 轮模型往返，无法避免中途规则截断，且解析 shell 命令存在高安全维护负担。 |
| 取舍结论 | ✅ **推荐并采纳**（兼顾根治效果、KISS 与失败安全降级） | ❌ 无法解决日常 >10KB 工具结果截断痛点 | ❌ 复杂度高且不根治 |

---

### 3. 精确契约与数据/接口变更

- **对外 HTTP/SSE API、数据库表结构与配置项**：**无变更（零迁移、零新增配置项）**。
- **原厂进程 `settings.json`（`interactive._paths`）**：
  - 新增固定字段 `'queuedMessages': 'send-immediately'`。仅在忙态主动向 PTY 发送 steer 时生效，对普通轮次和取消轮次零影响。
- **字节预算与常量定义**：
  - `tui_caller_tools.py`：
    - `MCP_OUTPUT_MAX_BYTES = 10_240`（原厂 `tool-output-max-bytes` 硬阈值）
    - `MCP_OUTPUT_OVERHEAD_BYTES = 128`（覆盖原厂 `Created At / Completed At` 68B 前缀并留余量）
    - `MCP_OUTPUT_BUDGET = MCP_OUTPUT_MAX_BYTES - MCP_OUTPUT_OVERHEAD_BYTES`（`10_112` UTF-8 字节）
    - `MCP_HEAD_SAFE_BYTES = 3_584`（降级走普通 MCP 发生 10KB 截断时，保证落入原厂 ~4.8KB 头部保留窗的安全字节预算）
    - `OUTPUT_FOLLOWS = '[The output this tool returned is in the next message.]'`
  - `interactive.py`：
    - `STEER_CHUNK_BUDGET = 180_000`（单条 steer 安全上限，远低于原厂 `NATIVE_USER_BYTES = 192_000`）
    - `STEER_MAX_CHUNKS = 8`（单批最多切 8 条 ≈ 1.4MB；超出则视为极端巨型输出，写前降级走普通 MCP 防止单次工具回填耗时过长）
    - `STEER_CONTINUES_FROM = '[continued from the previous message]\n'`
    - `STEER_GOES_ON = '\n[continued in the next message]'`
    - `STEER_READY_SECONDS = 2.0`（发送第 1 片前等待上一轮残余 `Sending to agent...` 清零的上限）
    - `STEER_ACK_SECONDS = 5.0`（每片回车写出后等待屏幕确认 `queued_count >= i + 1` 的上限；超过 `1.5s` 未见增量时主动调用一次 `terminal.redraw()` 触发全量重绘）
    - `STEER_PASTE_SECONDS = 15.0`（单个大块 180KB 粘贴写空并触发回车的有界上限，受 `until` 钳制）
    - `SENDING_CAPTION = 'Sending to agent...'`
    - `QUEUED_EDIT_CAPTION = 'Press up to edit queued messages'`
- **内部工具结果字典扩展（`tui_supervisor.py` → `interactive.Conversation.resume_tools` → `CallerTools`）**：
  - 保留既有 `system_reminder` 与 `user_followup` 键兼容（保证外部单测/旧调用方不破），新增可选键 `tool_reminder`（专门承载可能长达 28KB 的 `_checkpoint_reminder(value)`，与紧凑的 `system_reminder` 区分开）：
    - 当 `tui_supervisor.py` 触发中途补注时：
      - `compact_blocks`（`client_cwd_hint`、`LAZY_TOOL_HINT`）仍写入 `system_reminder`；
      - `reinject_reminder` 写入 `tool_reminder`（若无紧凑块且 `tool_reminder` 本身未超 `MCP_HEAD_SAFE_BYTES` 时亦可按统一规则由 `CallerTools` 组装）。
    - **普通/降级 MCP 交付顺序（`CallerTools.deliver`）**：
      `[system_reminder（紧凑提示）] → [user_followup（用户中途插话）] → [tool_reminder（长规则）] → [工具输出 text]`
      确保即便退回普通 MCP 通道，紧凑提示与 `user_followup` 也永远排在长规则之前、稳居头部保留窗。
    - **Steer 拆分计划（`CallerTools.plan_steer(results)`）**：
      - 遍历本批 `results`，按 `CallerTools` 真实序列化格式计算每笔回包的完整 UTF-8 字节数（多 block 以 `\n` 拼接）；
      - 若全部回包均 `<= MCP_OUTPUT_BUDGET` → 返回 `None`（零 steer，保持原 0ms 直通路径）；
      - 若存在任一笔 `> MCP_OUTPUT_BUDGET` → 生成 `(mcp_results, steer_sections)`：
        - 未超预算的单笔保持原样直走 MCP；
        - 超预算的单笔：
          - 若其自身 `response` 序列化文本 `> MCP_OUTPUT_BUDGET`，其 MCP 回包文本替换为 `OUTPUT_FOLLOWS`（保留原 `isError`、删 `structuredContent`），并在 `steer_sections` 加入 `[From the result of {name} (tool call {id}):]\n{response_text}`；
          - 若其自身 `response` 文本 `<= MCP_OUTPUT_BUDGET`（仅因附带长 `tool_reminder` / `user_followup` 才超预算），保留其真实 `response` 在 MCP 回包内不动！
          - 将该笔携带的 `system_reminder`、`tool_reminder`、`user_followup` 全部移入 `steer_sections`（顺序：`system_reminder` → `tool_reminder` → 本笔超长工具输出 → `user_followup`），使 `functionResponse` 保持精简，而紧随其后的 steer 用户消息完整承载规则、超长输出与用户插话。
      - `interactive.prepare_steer_chunks(text)`：
        1. 先整体运行 `native_text(text)`（一次性统一 `\r\n`/`\t`/控制字符/ANSI 转义，杜绝 Raw `\x1b[201~` 逃逸括号粘贴）；
        2. 校验：若任一被替换为 `OUTPUT_FOLLOWS` 的原始工具正文非空白但经 `native_text()` 后变空（纯控制字符/二进制垃圾），或整体 `native_text(text)` 为空，则拒绝 steer（写前返回 `None` 降级普通 MCP）；
        3. 按 UTF-8 字节切分（优先在 `\n` 边界切分，单行超预算再按字符安全切分），每片加 `STEER_CONTINUES_FROM` / `STEER_GOES_ON` 并经 `native_text(editor_prompt(piece))` 确认：非空且带 `<USER_REQUEST>\n...\n</USER_REQUEST>\n` 后 `<= tui_history.NATIVE_USER_BYTES`；
        4. 若片数 `> STEER_MAX_CHUNKS`（8 片），写前返回 `None` 降级普通 MCP。
- **转录校验扩展（`interactive._answer` 与 `_wait` 流式投影门禁）**：
  - 新增参数 `steered_prompts=()`，由 `Conversation.steered_prompts`（列表，每次 `ask()` 开始与整轮结束 `self.prompt = None` 时清空）传入；
  - 在 `user_step is not None` 后遇到 `kind == 'USER_INPUT'`：
    - 仅当 `after_planner is not None` 且 `steer_index < len(steered_prompts)` 且 `row.get('source') == 'USER_EXPLICIT'` 且 `row.get('status') == 'DONE'`（`cancel_receipt=True` 时放宽 `status` 允许识别取消中断中的己方 steer）且 `isinstance(content, str)` 且 `content.startswith(f'<USER_REQUEST>\n{steered_prompts[steer_index]}\n</USER_REQUEST>\n')` 时，视为本轮合法已授权 steer 输入，推进 `steer_index += 1`、`projectable = False` 并继续扫描；
    - 其余任何额外 `USER_INPUT` 一律继续抛出 `InputError('agy_tui_turn_ownership_changed')`；
  - 当扫描到 `step > after_planner` 的终态成功 `PLANNER_RESPONSE`（非 `cancel_receipt` 且准备产出 `answer`）时，若 `steer_index < len(steered_prompts)`，说明原厂未消费完已发送的 steer 就直接生成了回复，fail-closed 抛出 `InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_steer_unconsumed')`；
  - **流式投影前移门禁（采纳红队 P1-2）**：`_answer()` 同步回传本批 `steers_confirmed = (steer_index == len(steered_prompts))`（无 steer 时恒为 `True`）。在 `_wait()` 中，只有 `steers_confirmed` 为 `True` 才允许读取 `_live_planner()` 进行流式正文投影与 `project_tool`（`tool_start`）提前公开，避免原厂排队异常时提前向客户端泄漏错上下文正文或触发网关 `early_tool` 阻断恢复。
- **补注记账与 3 处附加防线（`tui_supervisor.py` & `interactive.py`）**：
  1. `delivered_with_reminders()`：
     - 当 `reinject_reminder` 触发时，若 **走 steer 成功**（`getattr(actor, 'last_delivery_steered', False)`）或 **普通 MCP 回包内 `tool_reminder` 安全未截断**（整包 `<= MCP_OUTPUT_BUDGET`，或含 `system_reminder + user_followup + tool_reminder` 的前缀总字节 `<= MCP_HEAD_SAFE_BYTES`），推进持久化 `reminder_step = max(call_step, latest_checkpoint_step)`；
     - 否则（仅在写前降级走普通 MCP 且 `tool_reminder` 可能被截断时），**不推进持久化 `reminder_step`**，只记录轮内局部变量 `loop_reminder_checkpoint = latest_checkpoint_step` 防止同一工具循环后续步骤重复刷屏；待回到下一轮 192KB `<USER_REQUEST>`（或 `parked_tool`/`upgrade` 恢复）时自动完整无损补回一次；
     - `on_delivered` 回调保持无参签名，通过 `actor.last_delivery_steered`（默认 `False`）零侵入读取，不破坏既有单测与适配器签名。
  2. `client_cwd_hint(cwd)`（`interactive.py`）：补充 1 句简短规则，告知模型若工具输出因超长出现代理容器截断路径（`/native/agy-tui-sessions/.../output.txt`），切勿用工具去读该容器路径，改用缩小行号范围或过滤命令重新读取。
  3. **通用可选提示 192KB 预算守卫（采纳红队 P2-2 去重建议）**：将 `_try_append_cwd_hint()` 收敛为通用的 `_try_append_optional_hint(prompt, hint_body, contents_offset, tail_note='')`，供 `client_cwd_hint` 与 `LAZY_TOOL_HINT` 共同复用（覆盖常规轮、影子/冷导入回退与 `parked_tool`/`upgrade` 恢复 3 处注入点），超 `NATIVE_USER_BYTES` 时静默省略不误拒用户请求。

---

### 4. 并发、超时与失败回滚路径

- **并行 vs 串行多工具批次时序与绑定/发布分离（采纳红队 P1-1 & P1-3）**：
  - `CallerTools._bind()` 禁止在同批工具步之间出现 `step_type = 14`（`USER_INPUT`）。
  - 为彻底消除“判断未全绑定后末笔 `call-*` 抢先到达，被 `deliver()` 内二次 `_bind()` 提前写出 `reply-*`”的竞态，将绑定与发布解耦：`CallerTools` 提供 `deliver(*, hold_last=False)`（单次 `_bind()` 后基于同一份 `bound` 快照决定可发布集合；当 `hold_last=True` 且尚未全部已处理时，最多发布 `len(batch['calls']) - 1` 笔，明确保留至少 1 笔待回复调用阻塞原厂）；
  - `CallerTools.plan_steer(results)` 同时返回 `steered_indices: frozenset[int]`（凡是结果被替换为 `OUTPUT_FOLLOWS` 或移除了 `system_reminder`/`tool_reminder`/`user_followup` 的索引均纳入不可逆集合，彻底覆盖读页工具与外部工具混批场景）；
  - `Conversation._deliver()` 两阶段交付状态机：
    1. 先对合并 `page_reader` 后的最终 `results` 调用 `plan_steer(results)` + `prepare_steer_chunks(...)` 做**全量写前可行性检查**（不写任何 `reply-*`，不写任何 PTY 字节）。若无需 steer 或写前不可 steer（超 8 片、纯控制字符体等），直接走现有 MCP 交付循环。
    2. 若需要 steer：
       - `self.caller.accept(mcp_results)`；
       - 循环推进 `terminal.advance()` 与 `self.caller.deliver(hold_last=True)`：在 `len(batch['bound']) < len(batch['calls'])` 期间，仅交付已绑定且非末笔的调用，同时记录 `irreversible = any(idx in steered_indices and batch['bound'][idx] in self.caller.handled for idx in batch['bound'])`；
       - 一旦 `len(batch['bound']) == len(batch['calls'])`（本批所有调用全部绑定，且因 `hold_last=True` 至少末笔仍阻塞在 MCP 未发 `reply-*`）：
         - 执行 `_steer_messages(chunks, until, cancelled, allow_fallback=not irreversible)`：
           - 等待 `queued_count(screen) == 0`（上限 `min(until, now + STEER_READY_SECONDS)`，同时检查 `native_turn_expired` 与进程存活；若超时且 `allow_fallback` 为真且尚未写 PTY，干净降级！）；
           - 逐片 `i = 0 .. len(chunks)-1`：
             - `terminal.send(piece)`（首片开始写 PTY 即标记 `wrote_pty = True`，此后严禁静默降级）；
             - 推进 `terminal.advance()` 直至粘贴排空且 `\r` 写出（限时 `min(until, start + STEER_PASTE_SECONDS)`）；
             - 等待 `queued_count(screen) >= i + 1`（限时 `min(until, enter_at + STEER_ACK_SECONDS)`，超过 `1.5s` 仍未见增量时调用一次 `terminal.redraw()` 强制全量重绘）；
         - 全部切片屏幕确认排队到位后：将 `chunks` 追加至 `self.steered_prompts`，标记 `self.last_delivery_steered = True`，再调用正常 `self.caller.deliver(hold_last=False)` 写出保留的末笔 `reply-*` 并等待全部 `sent-*` 落盘，最后调用 `on_delivered()`！
       - 若在 `allow_fallback=True` 且 `wrote_pty=False` 阶段降级：将 `batch['results']` 恢复为原始 `results`（此时所有 `steered_indices` 均尚未进入 `handled`），`self.last_delivery_steered = False`，调用 `self.caller.deliver(hold_last=False)` 完成本批交付！
- **写后失败错误码与网关恢复对齐（采纳红队 P0-1）**：
  - 区分**真实用户取消 / 外层请求总截止 `until`** 与 **steer 自身局部超时/确认失败**：
    - `cancelled.is_set()` → 保持 `InputError('request_cancelled')`；
    - 外层总截止 `time.monotonic() >= until` → 保持 `InputError('request_deadline_exceeded')`；
    - steer 自身的排队就绪超时、单块粘贴超时、排队确认超时或写后 PTY 不可继续（`wrote_pty=True` 或 `irreversible=True` 下的 steer 失败，此时尚未触发 `on_delivered()`）→ **统一抛出 `InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_steer_timeout' | 'native_tool_steer_failed')`**！
  - 这样在热续轮尚未交付工具结果且零可见输出时，网关既有 `pre_delivery_tool_mismatch`（`services/gateway/src/service/gemini.rs`）会将其干净结算为 `orphaned` 而非 `failed`，后续同体重试自动经历史分叉（`tui_history_fork`）自愈，绝不卡死在 `409 AGY_TOOL_CONTINUATION_TERMINAL`！
- **取消、停放与升级兼容性**：
  - 取消：steer 期间每次 `terminal.advance()` 均响应 `cancelled.is_set()` 立即中断；工具轮 `self.caller is not None`，取消后直接关闭进程、不走 `interrupted_editor`。
  - 停放（`ParkToolTurn`）与升级交接（`upgrade.db`）：已消费的 steer 作为标准 `USER_INPUT` 存在原厂 SQLite `steps` 表中，`tui_native_history.resume_copy()` 按 `step <= point['step']` 原样保留；须在真实容器内实测多分片 steer 后触发停放恢复与跨代 `upgrade.db` 恢复时原厂对连续 `USER_INPUT` 步骤的实际处理（采纳红队 P2-1），如有异常立即据此补充处理。
  - 诊断脱敏：仅在 `diagnostic.facts` 记录非敏感布尔/计数（`tool_output_steered: True`、`tool_steer_chunks: int`，或降级原因 `tool_steer_fallback: str`），绝不写入任何正文或工具输出片段。

---

### 5. 真实行为验证计划

1. **单元测试与真实 `CallerTools` stdio 协议测试**：
   - `agy-candidates/tui-1.5.20/services/orchestrator/test_tui_checkpoint_resume.py`：
     - 覆盖 `plan_steer` 临界值（`10,112`B 不触发 vs `10,113`B 触发、含 `\n` 的 JSON `response` 真实转义字节触发、多工具 1 大 1 小拆分、仅长 `tool_reminder` 触发时保留短工具 `response` 在 MCP 内、`steered_indices` 不可逆边界）；
     - 覆盖 `prepare_steer_chunks` 切片（>180KB 拆多片、`native_text + editor_prompt` 防 `\x1b[201~` 与开头 `/`、超 `STEER_MAX_CHUNKS` 写前降级、纯控制字符体写前降级）；
     - 覆盖降级路径：`user_followup` 严格排在长 `tool_reminder` 之前且位于头 4KB；长 `tool_reminder` 在降级 MCP 截断场景下不推进持久化 `reminder_step`、同工具循环后续步骤不重复刷屏、下一轮 `<USER_REQUEST>` 自动完整补回并推进 `reminder_step`；
     - 覆盖通用 `_try_append_optional_hint` 对 `LAZY_TOOL_HINT` / `client_cwd_hint` 超 192KB 静默省略与 `client_cwd_hint` 容器 `output.txt` 规则；
     - 覆盖 `_answer()` 对合法多片/连续轮 `steered_prompts`（核对 `status == 'DONE'`）放行、对未消费 steer (`native_tool_steer_unconsumed`) 与伪造/不匹配额外 `USER_INPUT` (`agy_tui_turn_ownership_changed`) 严格 fail-closed，以及 `_wait()` 在 `steers_confirmed=False` 期间禁止 `_live_planner()` 提前投影正文与 `tool_start`（P1-2）；
     - 覆盖 `CallerTools.deliver(hold_last=True)` 绑定与发布分离（P1-1）：单工具/并行工具写前 steer 失败干净降级；串行/读页混批已发布移除待 steer 内容的回包后 steer 失败严格 fail-closed 抛 `agy_tui_native_tool_mismatch`（P0-1 & P1-3）。
   - `deploy/flower2api/test_agy_artifact.py`：
     - 同步更新真实 `CallerTools.deliver()` stdio 进程测试（验证 `system_reminder → user_followup → tool_reminder → text` 顺序及 `OUTPUT_FOLLOWS` 格式）；
     - 保留并扩展 `test_tui_mid_tool_loop_compaction_reinjects_once_via_tool_reply` 及确定性登记包测试。
2. **真机 `agy-1.5.20` 容器 PTY 回环实测**（断网 Docker 容器驱动真实 `/usr/local/bin/agy-1.5.20` + 本地回环 Fake Gemini）：
   - 验证连续两次 >15KB 工具输出（含 `\t`/中文/换行）在单会话内无损直达上游、零截断、零重启、`actor.resume_tools()` 完整返回终态、后续普通追问 `actor.ask()` 照常热续；
   - 验证超 180KB（如 220KB）双分片自动切片 steer 完整送达且 `HEAD/MID/TAIL` 全部保留；
   - 验证双工具同批（1 大 1 小）与带 28KB 远程压缩 `tool_reminder` + `user_followup` 组合完整送达；
   - **验证多片（>180KB）steer 后的停放恢复（`parked_tool`）与跨代 `upgrade.db` 恢复**（采纳 P2-1），核对恢复后上游实际收到的连续 `USER_INPUT` 正文完整性与后续工具调用正常推进。
3. **双内核确定性登记包两次重建校验**：
   - 运行 `deploy/flower2api/agy_artifact.py prepare-registration` 连续两次，核验 `REGISTRATION_BYTES`、`REGISTRATION_SHA256`、`REGISTRATION_KERNELS` 两次输出完全一致，并同步更新 `services/orchestrator/agy_kernel_release.py`、`deploy/flower2api/SYSTEM-UPDATES.md` 与受影响 `.trellis/spec/` 文档。
4. **写后只读红队与质量核验**：
   - 执行 `ftl red-team --mode diff`（最多 2 轮停损），再执行 `ftl-check` + `ftl spec lint` + `ftl-push` 提交计划确认。
