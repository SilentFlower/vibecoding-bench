---
applies_to: [services/orchestrator/agy_runtime/**, services/gateway/src/service/gemini.rs]
triggers: [AGY 1.5.20 V2提示词, 请求兼容, 就绪检查点]
---

# AGY 1.5.20 V2 账号提示词与请求兼容（核心合同）

## Scenario: AGY 1.5.20 V2 账号提示词和请求兼容

### 1. Scope / Trigger

- 修改 AGY 1.5.20 V2 终端投递、SSE 正文和首工具、账号系统文本、工具回填、普通文本超时恢复或出站采集状态时适用。

### 2. Signatures

- 候选 `TuiSupervisor.submit` 使用原账号监督信封。系统文本入口保留 `body.systemInstruction` 和 `system_prompt_policy`。常规生成的 `disable_safety_filtering`、`capture_enabled` 和 `full_egress` 仍由网关及发送器生成。
- `request_accepted.system_prompt_policy` 复用 `cortex_custom_system`、`cortex_user_reminder`、`cortex_native_default`，对应独立系统段、用户提醒或无客户端系统文本。
- 管理员在 `POST /api/environments/{environment_id}/agy-kernel` 传 `expected_generation`、`expected_kernel` 和 `kernel`。由所属发送器排空、加载预检及绑定校验完成切换。

- Messages 网关向已鉴权的账号发送器发私有头 `x-v3-agy-messages-history: 1`。支持 `tui_messages_history.py` 的 V2 候选接收私有布尔值 `messages_history`。Gemini 的普通工具 JSON 沿原字段传递。
- [保留客户端扩展上下文](../../gateway/backend/service-agy-prompt-position.md#scenario-agy-账号级系统提示词位置) 在原生默认系统段下可附带单个私有头 `x-v3-agy-client-extension-offset`。仅向声明 `supervisor_ready.tui_client_extensions=true` 的 V2 监督器传递 `submit.client_extension_offset:int`。登记成功的策略回执含 `client_extension_checkpoint=true`，要求本次已传位置且 `source="cortex_native_default"`。旧组件沿用已组装的用户消息，登记状态留空。
- 流式正文由候选的 `project(session, worker_id, text)` 作为既有 `gemini_response` 交给网关。`session` 为本轮已核对的原生 UUID，`text` 为当次新增正文。
- 支持 `TOOL_PROJECTION` 的候选可在 `ask` 和 `resume_tools` 接收可选 `project_tool(session, worker_id, call)`。监督器从 `call` 提取原 ID 和公开名称。
- V2 原生完成答复记录原用户步骤 `user_step:int` 和可选的最新压缩步骤 `checkpoint_step:int`。私有 `session.json` 的就绪检查点可保存 `reminder_step:int`、`lazy_hint_step:int` 和 `checkpoint_step:int`。
- `TOOL_TEXT_FOLLOWUP=True` 的候选可在最终回填的 MCP `content` 中附带一个标明来源的用户文本块。`NATIVE_HISTORY=True` 的候选接受 `Conversation(..., native_history=(steps, images))`。`steps` 是待导入的 `(role, text)` 序列。
- 支持 `ATTEMPT_DIAGNOSTICS` 的候选接收本轮 `diagnostic`。监督器可在私有失败事件的 `event.tui_diagnostic` 及 `job_finalized.tui_diagnostic` 附带已观测的子集，并随信封提供凭据代次。字段按[AGY 请求诊断合同](../../gateway/backend/settings-agy-records-capture.md#scenario-agy多平台请求记录与受控阶段采集)解释。
- `Terminal.send(prompt, *, before_write=None, diagnostic=None)` 安排编辑区粘贴和独立提交，`Terminal.advance(until, cancelled)` 按原请求截止和取消通知推进 PTY。
- 普通 Messages 轮由网关首输出截止触发取消时，受信 `POST /internal/agy/cancel` 可带 `x-v3-agy-first-output-timeout: 1`，原取消 JSON 继续按账号、环境、代次、尝试和调用方校验。发送器核对 V2 的 `supervisor_ready.tui_text_timeout_recovery=true` 后才向原作业发送可选布尔值 `cancel.first_output_timeout=true`。本轮尚未写入原厂（`before_write` 未触发）时，首输出超时取消只恢复检查点并以发送前拒绝收口，不写 `cancelled/<prompt_sha256>.json` 取消回执，同文重试正常执行；用户取消仍写回执，同文重发返回 `agy_tui_turn_cancelled`。旧发送器沿原取消读入请求，旧监督器接收原 NDJSON。
- 原样重发可恢复的超时文本轮时，候选以 `rejected.code=agy_tui_session_uncertain` 返回，另带可选 `tui_text_timeout_replay=true`。网关核对原生信封后可用该字段给出同会话提示。公开状态和错误码为 `409 AGY_TUI_SESSION_UNCERTAIN`。
- 候选以 `supervisor_ready.tui_history_fork=true` 声明独立历史能力。受信 `submit.tui_history_fork=true` 要求 `messages_history=true`、原公开会话散列及非空历史。热交接和验证后的旧追问使用各自标记。同公开范围内已确认的新文本遭遇占用时，`agy_tui_session_busy` 或 `agy_tui_session_uncertain` 可携带 `tui_history_fork_allowed=true`。原停放已过期或本地冷回填无历史检查点时，`gemini_pending_results_mismatch` 可带 `tui_history_fork_allowed=true`。
- 已确认关闭、无待核对输入及停放工具的已绑定 Messages 会话，可以在不同档位处理合法的无历史新对话。新档位使用独立工作区。同档位后续历史仍通过现有公开前缀索引定位。

### 3. Contracts

- 独立系统文本进入官方自定义 Agent 的正文。网关指定用户提醒时，处理后的系统文本按指定的用户消息位置组装。规则从账号镜像只读路径加载并验证原固定摘要。发送前确认 Agent 已就绪及实际输入，旧工具续轮核对已应用指令。
- 受管会话保存已应用 Agent 正文和提醒的身份。冷恢复沿原厂会话保存的 Agent。会话中途改变系统指令时，使用新会话。工具回填保留原作业、主体、会话和适配修订。
- `_client_extension` 将位置解释为筛选后首个稳定块之前的全部用户分片数。依次扣除前面各用户行的分片数，跳过模型行。目标行内须有前置分片，整行均为非工具结果。由位置起的每个分片须为完整的 `\n\n<system-reminder>\n…\n</system-reminder>` 文本。网关合并相邻同类块，监督器依次取相对下标 0、2、4 等稳定块。单轮提交 Hook 留在对应轮。
- 首次提交及冷导入已携带稳定扩展。原厂压缩越过提醒坐标后，`_checkpoint_reminder` 按稳定扩展、账号提醒的次序合并，沿原有用户轮或工具回包的补注规则交付一次。客户端主动压缩后以本次提交的扩展为准。
- 从 `transcript_full.jsonl` 的 `type=CHECKPOINT`、`status=DONE` 记录取最大非负 `step_index`，包括扫描游标之前的记录和工具回填期间写入的压缩。就绪检查点以提交提醒时的用户步骤记录 `reminder_step`，热续轮沿用前一次的已知坐标。相同提醒摘要下，若最新压缩晚于提醒位置且当前仍在工具循环内（候选声明 `TOOL_SYSTEM_REMINDER`），则借紧随其后的 MCP 工具回包前插补注一次，并在 `on_delivered` 确认刷出后推进坐标；否则由下一条新用户消息补注一次。旧档案只有压缩坐标时也补注一次。
- 冷导入时，未带 `user_reminder_index` 的进度和子代理短提醒随当前问题或工具续答提示提交。显式索引指向导入历史时，合并后的提醒仍随指定历史消息写入，并用本次提交的用户步骤更新会话中的提醒坐标。
- 声明调用方工具时启用 Agent 的 `inheritMcp`。独立系统文本存在时，将工具加载指引追加到 Agent 正文末尾。使用原厂默认系统词时，Agent 正文留空，有惰性工具才随当前用户消息附上 `<system-reminder>`。首轮、冷导入及压缩越过上次指引位置后（仍在工具循环内时随下一笔 MCP 回包、否则随下一条新用户消息）各投递一次。就绪检查点独立保存 `lazy_hint_step`，取答复中的 `user_step`（或工具回包补注确认后的步骤），缺省取 `step`。后续历史按公开前缀核对。
- 普通文本可用默认用户角色和多个相邻片段。仅 `thought:false` 等同于缺省，纯文本按顺序连接，合并后的 CRLF 用 LF。历史摘要采用同一规则。工具调用和结果身份及签名继续按原字段核对。
- V1、V2 均在处理 `functionCallingConfig.mode=NONE` 后跳过声明登记。已启用的函数在 MCP 声明、模型历史调用及结果中共享同一名称和参数映射。公开回填沿用原始名称、业务参数与调用 ID。返回 Schema 以声明说明交付给模型。命名图片的 `displayName` 作为数据随对应附件进入模型输入。
- `POST /v1/messages` 的 `top_k` 和 `stop_sequences` 分别映射为 `generationConfig.topK` 和 `generationConfig.stopSequences`。网关跨分片匹配可见正文，保留实际模型用量。命中后 Messages 返回 `stop_reason=stop_sequence` 及命中的原字符串。原作业完成或停止后工具作业确认取消，才向调用方交付成功终态。
- V2 将已确认的公开输入和可见回答保存于原账号、令牌和会话所属的私有目录。小检查点引用增量历史段的摘要及精确长度。命中停止词后，同一公开会话从可见前缀恢复。只有摘要的旧版会话可通过补发原前缀继续。
- 显式绑定的普通 Messages 文本轮收到受信首输出超时取消或原生截止时，完整写入 PTY、无本轮原生进展、旧作业已退出以及可核对的上一轮确认点共同授予恢复资格。退出后，同会话转录和含 WAL 的 SQLite 只读视图须都停在原已完成模型步骤。先保存原轮防重回执和原输入引用，再发布 `stop_history_key` 与 `timed_out_input`。手动取消、在途工具和普通历史失配沿既有保护处理。诊断采样结果独立于恢复判定。
- 真实的新输入在原公开会话内使用新原生工作区。调用方可提供与确认点对应的历史，随后可附可核对的原超时输入。缺省历史时读回同一会话的私有资料。原超时输入只进入恢复上下文。原样重发仍受保护。无前文的同字重发保留防重，新一轮同字输入凭已经推进的确认前缀区分。原会话目录沿账号、环境代次、令牌与候选修订隔离。
- 已核验停放批次的冷回填出现受信首输出取消或原生截止时，真实工作进程退出后封存本次未决输入，并发布包含原工具结果的 `visible_history` 及 `stop_history_key`。主动取消使用原边界。
- 监督器在受信准备阶段按工作区、实际在途输入及原文字回执核对普通新问题。活动档案的 `plain_input_key` 保存当轮纯文本的规范化摘要。旧活动档案凭普通提示摘要核对。真实新问题可以取得独立许可提示。原样请求继续遵守原轮占用和防重保护。
- `TuiSupervisor.submit` 对显式会话的 `messages_history=true` 请求提供双向工具隔离与防重：1）无工具单轮侧路候选遇到会话占用时，对占用作业核对异文且满足工具/前文/不同模型/Messages 条件后走无状态临时工作区；2）当公开主作用域仅被无工具无历史单轮占用，或已就绪为 `inherit_mcp=false` 时，异文、无历史的带工具 Messages 主首轮在核对主目录、`model_scope` 与 `tools_scope` 防重后迁往 `_digest([scope, 'tools', model])`；3）反向地，当带历史且无工具的 Messages 请求命中 `ready(inherit_mcp=true)`、无 `uncertain_attempt`/`timed_out_input`/`parked_tool` 的主带工具工作区时，先按有效防重键核对原主目录（已启用 `history_prompt_key` 且前缀命中已确认检查点时仅核对完整摘要防旧恢复回执误拦），再迁至按完整输入确定性派生的 `no_tools_scope = _digest([scope, 'no_tools', model, full_key])` 并登记 `history_origin=scope`，保留主带工具检查点热缓存与无工具子流续轮缓存（主工作区在途阻塞时异文带历史纯文本沿用 `agy_tui_distinct_text_history` 交由网关分叉）；4）公开会话下主工作区、工具工作区与无工具工作区对同前缀同文保持双向在途互斥，带工具完整重试及任意无历史增量重试命中已确认主检查点时按 `_history_key(contents, known_history)` 还原完整摘要反查 `no_tools_scope` 的取消/未决/超时/崩溃 `active` 状态，防增删工具绕过防重。
- 侧路候选遇到 `parked_tool` 或与冻结 Agent 正文不同的 `ready` 检查点时也可独立执行。已占用和检查点兜底均先按提示摘要、完整输入摘要及可用的 `recovery-` 纯文本恢复键核对原会话的取消和未决回执。通过核对后使用无状态的临时工作区和本轮系统正文。账号进度和子代理提示取 `off`，主工作区和停放回执继续服务主轮。首笔网页摘要写入 `ready` 后，仍绑定原会话且 Agent 正文相同的请求沿原检查点处理。同系统词网页摘要的顺序隔离由网关侧路解绑承担。网关按待领用的原工具轮识别侧路，显式辅助用途沿各自入口分流。
- 独立历史按公开会话散列和尝试 ID 取得私有工作区。新工作区继续核对当前历史形状和本轮工具声明。HTTP 主体、账号、环境代次与公开会话留在原作用域用于后续工具交接。完成的可见历史摘要、热续空回复可恢复检查点或新停放工具的助手历史摘要在公开会话的私有 `history-workspaces` 中按模型身份原子关联本次目录，发送器重启后用完整前缀继续定位；停放轮携带完整非空调用 ID 时另按 `(前文前缀摘要, 有序 [id, name])` 登记 `parked-id-v1` 路由（Messages 取严格前缀，Gemini 取归一化 `_parked_prefix_key(..., messages=False)`），确保隔离工作区停放后客户端按白名单裁剪参数仍能准确查回原停放目录；查找时优先匹配精确模型键，进入 ID 路由或 Gemini 无 ID 归一化回退前统一核对一次主工作区自身停放精确匹配（`_main_parked_matches`）以优先保留主工作区。旧档和迟到事件仍属于原工作区。
- 显式会话存在停放检查点（有效或已过期）时，非侧路、无历史的单轮新对话（同模型或切换模型、Messages 或 Gemini、任意工具）先在公开会话私有目录 `parked-new-dialogue/<full_key>.json` 与跨模型专属工作区核对在途、取消、未决及异常留活防重，通过后分配全新隔离工作区并绑定公开会话 `history_origin`，原停放检查点零破坏；`clear_work_copies` 跨重启保留 `parked-new-dialogue`，防止原停放恢复或重启后绕过防重。正常收口、停放收口、未进入 `_turn()` 的写前拒绝及经 `recoverable_tool` 精准冷续恢复成功后解除该首轮公开指针（保留既有 `unresolved` 回执），使后续同文重开轮换全新隔离工作区而不锁死 409。
- 已确认会话的 `session.json.inherit_mcp` 表示原厂创会能力。旧字段未写入时，从同会话 `conversations/<session>.db` 只读确认冻结 Agent 继承选项。只有执行记录的旧档案可用确认点以内、同一会话的已完成 `flowercaller` 调用证明能力。能力未知时继续使用原会话。有工具的新问题遇到冻结为关闭的会话时，带已知公开历史冷导入新的原生会话。
- 冷导入核对可见历史来源，在当前问题提交前准备和验证新会话。准备失败保留原检查点。只有原生坐标的旧检查点需要调用方补发公开前缀。新会话已提交后失败时，后继检查点的 Agent 摘要与进度模式同时沿本次启动值。原生恢复失败时两项同取原确认值。
- `--resume` 冷导入在空白进程退出后移除旧 `listed`。新进程显示 `READY` 后再等本次工具发现完成，并验证原厂采用了目标会话。明确在 `before_write()` 之前失败时归还检查点，以 `rejected.before_send=true` 及同一凭据代次报告。带工具轮在写入后普通取消并确认实际退出时，封存原提示防重，再将公开检查点置为 `empty`。
- Messages 的 `max_tokens` 由网关转换为 `generationConfig.maxOutputTokens`。AGY 1.5.20 V2 将它和 Gemini 直接传入的同一字段作为兼容参数接收。交互 CLI 使用原厂输出上限。
- 交互 CLI 使用原厂安全过滤。V1 安全选项只在回执标记 `native_default`。获授权的调试请求在确认私有目录后报告 `capture_status=queued`，由网关按尝试和环境代次后台保存脱敏入口。采集关闭或目录异常时分别报告 `disabled` 或 `failed`。交互内核不支持最终 TLS 写出采集。
- V2 的 `prompt_write` 继续表示首次写入前的边界。原生诊断按实际写入字节直到提交键，另记原厂确认本轮输入、已归属模型步骤和首个非空白正文或可交付工具。热工具续轮从本次尝试重新计量，原工具结果送达沿既有事件记录。
- 用户取消或作业失败时，在清理临时目录前提取同轮日志中的受控错误。已完整写入且仍缺原厂输入确认的取消或到期轮，在提交 Escape 和关停前采样进程状态与非规范模式的终端待取字节。可选 `tui_diagnostic` 随失败或 `job_finalized` 回执发送。只返回阶段、耗时、受控采样、允许的错误码与上游状态。正文、工具参数及原厂日志原文留在私有运行目录。
- V2 在原私有 `rejected` 事件之后记录具备 Debug 授权且匹配账号环境绑定的拒绝。`/native/agy-tui-sessions/<adapter_revision>/input-rejections.json` 原子保留最近 16 条，文件权限 0600。条目只含网关尝试 UUID、允许的错误码和标准 Gemini 路径。工具 schema 的归因止于 `parameters` 或 `parametersJsonSchema`，省略其子树的动态字段。诊断写入失败时原拒绝照常交付。

> 合同续见 [v3-agy-v2-compat-contracts.md](./v3-agy-v2-compat-contracts.md)；错误矩阵与测试见 [v3-agy-v2-compat-tests.md](./v3-agy-v2-compat-tests.md)。
