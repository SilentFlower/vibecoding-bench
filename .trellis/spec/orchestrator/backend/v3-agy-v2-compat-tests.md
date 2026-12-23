---
applies_to: [services/orchestrator/agy_runtime/**, services/gateway/src/service/gemini.rs]
triggers: [AGY V2兼容测试]
---

# AGY 1.5.20 V2 账号提示词与请求兼容（校验与测试）

> 承接 [v3-agy-v2-compat-core.md](./v3-agy-v2-compat-core.md#scenario-agy-1520-v2-账号提示词和请求兼容)。

### 4. Validation & Error Matrix

| 条件 | 处理 |
| --- | --- |
| `candidateCount=1`、`responseMimeType=text/plain`、空 `stopSequences` 或空 `safetySettings` | 按原厂默认的单条纯文本请求执行 |
| 已鉴权的 Messages 历史请求中扩展位置头重复、非正整数、未选原生默认或含 `systemInstruction` | 发送器返回 HTTP 400 |
| 监督器收到非 Messages 的扩展位置、越界、行内位置为零、含工具结果或提醒分片格式错误 | `invalid_system_prompt_policy` |
| 同会话的 Agent 正文失配、历史提醒失配 | 符合侧路形状的 Agent 正文失配使用临时工作区。其余分别用 `agy_tui_system_prompt_session_changed`、`agy_tui_system_reminder_history_mismatch` 拒绝 |
| 同会话占用时向占用作业（含跨主/工具/侧路工作区）重发同文，或同会话占用时收到 Gemini 原生、带历史请求，或主作业已带工具/前文时再收到带工具请求 | HTTP 409 `agy_tui_session_busy`。符合条件的异文纯文本续问另带 `agy_tui_distinct_text_history` 诊断并获得分支许可；主作用域仅被无工具无历史单轮占用（或写为 `inherit_mcp=false`）时，异文无历史带工具 Messages 首轮经防重核对后迁至 `tools_scope` 并行 |
| 同会话由无工具、无历史的同模型 Gemini 原生单轮占用 | HTTP 409 `agy_tui_session_busy` |
| 侧路候选命中原会话的 `unresolved`（含 `recovery-` 键）或 `cancelled` 回执 | HTTP 409，分别返回 `agy_tui_session_uncertain` 或 `agy_tui_turn_cancelled` |
| 不同原工具 ID、结果、归属或应用提示词 | 沿原回执校验拒绝，不再次提交工具结果 |
| 客户端停止词跨两个可见文本分片 | 返回第一个完整命中之前的正文。思考与工具参数各自保持原义 |
| 原生会话库忙、缺失或当前模型步骤暂不可读 | 可用的原终端投影和完成档案继续交付。已经发出的正文以完成档案核对并扣除 |
| 内置工具的原生调用失配，或读库窗口结束后仍缺少执行证明 | 本轮返回 `agy_tui_unverified_answer`，沿原会话待核对保护收口。纯文本历史核验返回 `agy_tui_history_mismatch` |
| 非默认输出类型或 V2 请求对实际 GIF 拆帧 | 返回对应能力错误。纯文本轮可携带空操作的拆帧配置 |
| 普通 @ 提及、邮箱、行首 / 或 !、禁工具的短邮箱历史 | 作为用户文字投递 |
| 用户正文含终端转义序列、控制或格式字符、制表符、单独回车或首尾空白 | 按 `native_text` 整理后投递，不再返回 `agy_tui_terminal_text_unsupported`。整理后为空时与空白问题相同，返回 `agy_tui_input_unsupported`，零模型调用。网关保留 `AGY_INVALID_TERMINAL_TEXT` 映射，只承接旧内核 |
| MCP 声明显式 BLOCKING，回填显式 `willContinue: false`、`scheduling: WHEN_IDLE` 或空附件 | 原 ID 收到一次最终结果 |
| 新建原生历史遇到非空库、轨迹身份错误或 CLI 未确认采用会话 | 返回 `agy_tui_history_unverified`，当前问题尚未提交 |
| 结果后附恢复提示、旧思考或不属于原调用的 ID | 真实等待中的调用仍按原批次核验 |
| 终端部分写入或暂不可写 | 队列清空后开始等待回显，回车写完后记录 `prompt_written_ms` |
| 粘贴已写入且回车待发时取消 | 清空回显等待和提交状态，发 `\x1b` 并沿原取消路径收口 |
| 已核验的普通轮首输出超时、原正文重发到原工作区 | 监督器返回 409 和超时重放标记。网关核对完整历史后可转独立工作区 |
| 取消来源或上一轮确认点缺失 | 沿原会话保护处理。持久记录具备原机制可核验证据时继续适用 |
| 原厂日志游标前的历史错误、端点预览或日志读取失败 | 保留当前已确认阶段，故障或上游状态保持未知 |

### 5. Scenarios and Examples

- 普通 Gemini 提交 `systemInstruction`，模型在独立系统段收到文本。Messages 同一账号选择用户提醒时，工具续轮继续承接第一次交付的提醒。
- 客户端压缩后，摘要用户行占一个分片，模型答复之后的用户行仅剩稳定扩展。直接传 1 会落在行首。网关保留空文本作为前置分片并传 2，终端实际增加的正文长度为零。
- 若 V1 旧调用和返回的 ID 错配，其原始值均以只读资料进入新问题。正在等待的工具只接纳原调用的回填。V2 收到“正文结”“束后缀”且客户端指定“结束”时，后续增量请求的模型历史仅含可见回答“正文”。
- Claude Code 执行 `/compact` 后插入 `<local-command-stdout>\x1b[2mCompacted …\x1b[22m</local-command-stdout>`，与新问题合并为同一用户轮。错误做法是因 ESC 拒绝整轮：失败轮没有模型回复，后续消息继续并入同一轮，会话再也发不出去；原样粘贴则被原厂删字，逐字认领一直等到超时。正确做法是先整理为 `<local-command-stdout>Compacted …</local-command-stdout>` 再粘贴，下一轮携带原始历史仍沿原热进程核对通过。
- 客户端把 `甲乙` 由一个文本段改成相邻的两个段，已核对历史摘要仍匹配。签名和工具字段参与摘要，不使用纯文本的等价规则。
- 新工作区导入一条超过原生单条输入预算的旧消息时，第一轮由 CLI 读出多条有序原生步骤。发现原生库不满足空白会话契约时，保留原检查点并返回受控错误。
- `A` 完整写入后原生档案仍停在上一轮时，网关返回 503。原作业按取消回执收口。显式 Messages 带完整历史重发 `A` 时，网关等待收口后认领后继执行。向原工作区发送「继续」仍可从上一个确认点接续。
- 调试请求可分别核对生成结果和脱敏入口快照。完整出站选项不影响独立入口保存。

- 同一张 PNG 置于 Messages 旧工具结果。原调用已知或丢失时，模型各收到一张真实附件。Gemini 业务对象的 `result` 数组即使长得像相同的图片块，也保持业务 JSON。
- 原生当前模型步的正文从“甲”增长为“甲乙”时，公开流依次交付“甲”和“乙”。该步结束于调用方工具时，工具块接在未发正文之后。重复输入同字面的问题按本轮原生步骤读取。
- 本轮档案先记录 `manage_task` 等内置调用的计划，再记录执行结果和最终正文。内置工具返回业务错误时，模型仍可继续作答。须从原生会话库核对实际调用的执行身份，转录的 `GENERIC` 步骤缺少调用 ID。
- 模型先写出第一项调用，第二项出现后第一项进入生成态记录时，可以提前发布首工具开始。即使生成态参数已经齐全，参数交付仍等待完成批次通过核验。
- 原厂为本轮报告 OAuth 令牌过期时，摘要记录本地错误。固定 1.5.20 重试日志报告 ResourceExhausted HTTP 429 时，摘要记录 `provider_rate_limit` 和 429。仅把端点预览当作实际发包，会把这些阶段混在一起。

### 6. Tests Required

- `test_tui_answer_reads_completed_compaction_steps` 核对原用户步骤与最新的已完成压缩。`test_tui_reminders_follow_compaction_and_cold_import` 核对首次注入后的热续、首轮及回填压缩、旧档案补注和两种冷导入的提醒落点。
- `test_client_extension_requires_verified_user_position` 覆盖摘要后的跨行计数与非法位置。`test_client_extension_recovery_once_after_checkpoint` 和 `test_client_extension_after_tool_checkpoint` 分别核对用户轮与工具轮压缩后只恢复稳定扩展一次。
- `test_tui_diagnostic_uses_written_bytes_and_current_cli_log` 核对部分写入、旧日志隔离和可归属错误。监督器测试核对热续轮各自保留阶段，原作业的诊断随实际收口送达。
- `test_tui_paste_waits_before_enter_and_cancel_clears_enter` 通过真实 PTY 核对 120 毫秒延迟回显后稳定 50 毫秒、无回显时 250 毫秒兜底、回显与兜底同时就绪及取消后的 Escape。部分写入用例核对队列清空后开始计时和回车写完后的诊断。
- `test_tui_resume_seed_waits_for_current_process_tools` 核对二次启动的工具发现。`test_tui_mcp_names_reserve_space_for_the_cli_prefix` 核对内置工具和 MCP 混合、步号断开与执行顺序变化，并拒绝不同轨迹。
- `test_registered_tool_schema_and_history_compatibility` 核对名称碰撞、根引用、原生回放及跨 2 MiB 的历史恢复。`verify_agy_gemini.py` 通过实际 HTTP 核对两个协议的停止词、原用量和工具作业收口。
- `test_tui_streams_current_wal_text_before_archive_and_preserves_tool_tail` 核对同字面旧输入、WAL 正文、工具前后偏移及 SQLite 写锁回退。真实 PTY 回环让合成源等 Gemini 和 Messages 的公开正文再发尾帧，检查带工具声明、工具回填、同会话冷恢复和完整正文。
- `test_tui_reads_final_reply_after_verified_manage_task` 核对最终正文、累计用量及旧纯文本检查点的后续轮次。分别模拟执行晚落盘、真实 SQLite 写锁、缺失执行和执行 ID 错配。`test_tui_streams_after_verified_read_only_tool_errors` 核对业务错误、进度与最终步的流式顺序及后续历史核验。
- `test_tui_legacy_capability_uses_frozen_agent_or_completed_native_tool` 核对旧工件冻结位、已执行的调用、外来轨迹及确认点边界。`test_tui_releases_failed_session_and_keeps_submitted_prompt_guard` 核对冷导入失败时的原检查点、新系统模式下的超时接续与重复提交防护。
- `verify_agy_native_loopback.py --text-timeout-recovery --capture-off` 暂停固定原厂进程并等待真实首输出截止。核对普通日志下的终端队列和进程状态、原样重发零派发、同会话继续只派发一次以及后续追问。
- `test_tui_releases_failed_session_and_keeps_submitted_prompt_guard` 同时核对停放冷回填超时封存、已过期的停放回执、仍占用的旧作业和独立工作区，以及重启后同一公开会话的新工具与后续追问。合成工具的公开回环使用 `verify_agy_native_loopback.py --tool-history-timeout-recovery --capture-off`。
- `test_tui_releases_failed_session_and_keeps_submitted_prompt_guard` 核对 `WebFetch` 和 `Bash` 等待中的侧路、原进程回填、单 worker 主动停放和后续冷回填。首笔网页摘要占用工作区时，同模型、同系统词的三笔异文摘要各用临时工作区并发完成，覆盖显式和原厂默认系统词。核对首笔检查点完整性和 `ready` 后系统词失配的隔离。另核对首笔和在途侧路的同文重发、Gemini 原生作为本轮或占用轮、带历史或带工具的本轮，以及未决、取消和纯文本恢复回执对应的 409 拒绝码。
- `test_tui_import_preserves_native_history_for_streaming_and_json` 核对两种输出格式的完整历史和旧候选读页。固定 CLI 的历史超时回环核对超长旧用户段及模型正文进入首包、工具只送达一次。`test_tui_mcp_names_reserve_space_for_the_cli_prefix` 核对实际 stdio 回包中的用户文字和原始工具结果。
- 上述用例同时核对截断调用、空参数对象、重复采样和参数失配。双工具 PTY 回环在扣留尾帧时验证 Messages 已开首块，完整批次使用原 ID 回填一次。另核对开流后批次失配与客户端断开时的原作业收口。
- `test_agy_artifact` 核对独立解释器的纯文本形态、原工具身份和规则摘要，并重建两份固定候选及登记包。
- `test_agy_resource_efficiency` 核对锁外关闭及物理名额、字节码、长流和工具等待期间的正文释放、续轮恢复、回执驱逐、旧摘要逐字节一致及原子写盘回滚。
- `test_agy_artifact` 断言 `native_text` 的实测规则、幂等性、用户轮整理与模型轮保持原文，以及整理后为空时的拒绝记录。`test_agy_artifact` 另断言 15.1 至 17.0 新增字符保留，18.0 新增、未分配、非字符和私用字符丢弃，以及 `unicode17` 的区间数、码位数与非字符覆盖；登记包新增 `unicode17.py`。`verify_agy_native_loopback.py --terminal-text --capture-off` 经真实原厂进程核对压缩输出、U+1FAE9 与 U+1FABE、非字符和未分配码位、制表符、单独回车、粘贴结束序列后的 `/quit`、零宽连接符和首尾空白：原生记录与原版实收逐字等于整理结果，原始历史续轮沿同一热进程和原生会话，整理后为空零模型调用。
- `test_agy_artifact` 验证 `maxOutputTokens=1` 和 `65536` 都可提交文本。原厂回环核对 `gemini-4-hydrogen-high` 的主模型请求仍使用原厂上限 `16384`，每轮主模型只提交一次。
- `verify_agy_gemini.py` 核对两个入站协议的私有来源、错 ID 与一次消费。历史图片的回环同时核对真实像素、原检查点恢复及新工具回填。
- 官方固定 ELF 的隔离回环覆盖模型实际系统段及用户文本、开关对照、冷热会话、原 MCP ID 及去重、采集状态和非默认拒绝。生产只按目标账号的实际摘要、绑定和健康回执验收。

