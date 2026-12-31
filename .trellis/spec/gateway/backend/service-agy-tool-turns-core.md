---
applies_to: [services/gateway/src/service/gemini.rs, services/gateway/src/service/gemini/**]
triggers: [反重力工具续轮, 开流失败边界]
---

# 反重力工具续轮与开流失败边界（核心契约）

## Scenario: 反重力工具续轮与开流失败边界

### 1. Scope / Trigger

- 修改反重力运行环境续轮设置、工具批次接续、Claude Code 后台摘要、Messages 侧路查询或 AGY 的公开响应首帧时适用。账号准入、工具等待和原生模型约束沿[账号环境共同合同](../../orchestrator/backend/v3-agy-runtime-core.md#scenario-agy账号运行环境与gemini业务接入)。

### 2. Signatures

- 管理 GET 和 POST `/runtime/api/environments/{environment_id}/agy-tool-continuation`。POST 接受 `{"expected_generation":0,"expected_revision":0,"mode":"claim_with_history"}`。返回 `mode`、`revision`、`generation` 和 `supported`。环境代次由实际管理目录提供。版本 `0` 表示缺省记录。
- 内部传输绑定可携带 `agy_tool_continuation_mode` 与 `agy_tool_continuation_protocol`。包含历史的策略要求协议 `1`。`job_finalized.history_closed` 可包含 `{request_id,generation,request_seq}`，其中 `generation` 是原工作进程代次。
- 回填重读诊断的 `replay_of_request_id` 关联原 HTTP 根。`replay_of_attempt_id` 关联已进入发送边界的尝试。`replay_submission_state` 取 `preparing`、`sending` 或 `model_observed`。历史记录可省略新增字段。
- `ToolReplay::is_closing(now: Instant) -> bool` 读取仍待终态的响应是否进入收口。`text_history_replay` 接收当前请求的 `deadline: Instant`，与 `continuation` 共用有界收口预算。
- AGY TUI V2 的 `native_event.event` 可发送 `{"type":"tool_start","native_cascade_id":"<UUID>","worker_id":"<UUID>","call":{"id":"<原 ID>","name":"<公开工具名>"}}`。外层保留原环境、凭据代次、适配修订、账号与尝试标识。
- AGY TUI V2 原 RPC 交付回填后，续答的 `native_event.event` 使用 `{"type":"tool_results_delivered","previous_request_id":"<原工具尝试 UUID>"}`，沿用同一受信私有信封。已保存可恢复历史的退出回执以 `job_finalized.tool_history_ready=true` 声明能力。
- AGY TUI V2 以 `native_tui_tool_can_park: true` 声明普通工具可停放。具备能力的批次可用 `finish_tools` 发送 `{"tuiPark":true}`，并等待 `job_finalized.history_closed` 中匹配的 `request_id`、`native_cascade_id` 和 `worker_id`。`AgySubmission.tui_tool_followup: true` 标识 V2 独立追问，默认以本地已关闭会话的历史为依据。
- `POST /v1/messages` 接受单值 `x-claude-code-request-class` 的 `auxiliary` 或 `side_reply`。未命中预热分类且缺少 `x-claude-code-agent-id` 和工具结果时，`agy_messages_session` 赋予 `MessagesAuxiliary::SideQuery`。
- AGY TUI V2 可在已核验的工具等待终态中发送 `native_event.event.native_tui_tool_text_followup: true`。网关继续用 `finish_tools` 发送完整 `contents`，消费结果和追加文字的身份共用本次续轮回执。
- 网关与已鉴权发送器之间的 `x-v3-agy-tui-tool-history-verified: 1` 表示原工具结果与持久回执正文匹配，并有真实新增的 Messages 用户输入。此头要求 `tui_tool_followup=true`、Messages 历史和显式会话。V2 监督器以 `supervisor_ready.tui_tool_history_recovery=true` 声明能力，发送器再传入 `tui_tool_history_verified=true`。
- 网关迁移 `gateway.agy-tool-input.28` 在 SQLite 和 PostgreSQL 建立 `agy_tool_input_proofs(batch_key, attempt_id, part_count, input_digest)`。主键为批次和本次尝试，父回执过期删除时级联清理。保留 `agy_tool_receipts` 原十五列。部分唯一索引 `idx_agy_tool_followup_request` 仅覆盖 `call_key` 以 `tui:` 开头的追问别名，跨网关竞争同一请求时只允许一个发送者。
- 网关只在独立历史生成时发送 `AgySubmission.tui_history_fork: true`。认领带 `independent_history`（含原热轮缺失改走历史）时，`ContinuationClaim::tui_tool_followup()` 与 `tui_tool_history_verified()` 返回假，首次提交与重发都不再同时声明原会话追问，避免发送器以 400 拒绝、网关投影为 503。发送器在鉴权后核对 V2 Generate、显式 Messages 会话，以及原工具交接和旧追问标记均为空，再按 `supervisor_ready.tui_history_fork=true` 转交同名私有布尔值。新信封通过网关、账号发送器和内核配套发布。
- 已跟踪写入边界的 V2 候选可在私有 `rejected` 上附 `before_send=true` 和 `credential_generation`。此事实针对同一次尝试。网关可在早期工作进程与采集进度之后凭它归还原回执。

### 3. Contracts

- 中央管理面按逻辑环境原子保存策略。本机与远端共用同一配置源。缺省为 `claim`，另外支持 `history` 与 `claim_with_history`。能力取当前发送镜像和选中内核的声明。派发时冻结选择，已交付工具批次按自己的选择接续。
- 历史续轮在完整工具批次交付后触发原生取消。用同账号、环境与工作进程归属核验原作业的实际退出证明，再导入原前缀、真实调用 ID、签名与完整结果。已有显式会话标识时按原值校验。领取优先仅在旧轮退出已确认且真实结果尚未向旧轮派发时允许历史兜底。两条路径共用一次提交权与正文重读记录。有原生 WebSearch 回调绑定的批次使用领取。
- 已鉴权的 AGY Messages 请求匹配 Claude Code 固定后台摘要模板、可选 `Previous:` 行和完整工具配对时，本地生成 3–5 词状态。匹配在合入当轮系统补充文本之前进行。原工具归属与发送许可由真实回填持有。普通追加文字继续走生成路径。
- 无显式用途的 Messages 在转换后恰有一条 `contents`，`tools` 缺省或为空，且无 `functionResponse`、工具认领或历史续轮时，网关按令牌查询等待回填的 `ToolTurn`。请求的执行键可命中原轮的执行键，也可命中原轮压缩及子代理派生前的基础公开键。新子代理以自身派生键入场，保持独立会话粘性。工具回填继续按原执行作用域认领。
- 未认领且仍在截止时间内的工具轮在活跃时授予侧路分类资格。V2 `History` 原轮物理关闭后，按可信原生停放证明关联批次回执，仅在回执处于待领用阶段时继续授予资格。普通 `Claim` 物理关闭即退出判定。本地历史认领占用原轮，已知未发送可归还认领。原轮消费后释放内存条目，共享账本上的跨网关发送权也会结束等待。到期后原轮退出判定。
- 命中等待工具轮的请求归为 `SideQuery`。诊断保留公开会话 ID。选号键为空，按普通准入选择空闲账号。发送时省略 `client_session`，账号进度和子代理提示取 `off`。
- 首块有效内容、完整工具批次、明确成功终态或经过核验的 Messages 送达事件可以开流。用量和元数据先累计。原生接收先结束且源终态缺失时，在原预算内等待同一次控制结果。诊断分别记录 `native_receive_ended`、`native_source_terminal`、`observed_control_http_status` 与可选 `control_error_detail`。`tool_continuation_mode`、`tool_continuation_path` 和 `tool_continuation_reason` 分别记录配置、实际路径及原因。
- 流式 Messages 在系统文本策略确认后核对首个 `tool_start` 的全部归属及非空调用身份。有效事件可以开流，并记录 `first_output_ms`。先发同一索引的 `content_block_start`，其中 `input={}`。完整批次到达后先核对首调用 ID、名称及原执行归属，再登记回填并补参数和结束帧。重读为 Gemini 或非流式 Messages 时只投递完整内容。
- 1.5.9 的历史观察器按调用 goroutine 的 `g.goid` 关联 Receive，按 Scanner 的 `g.parentGoid` 和同一活动作业关联原始帧。历史映像中的槽为 `0x98` 和 `0x118`。主调用 STOP 并收到 EOF 后，与主根独立的原生调用沿各自 `call_id` 隔离。现役 1.5.20 V1 只使用它本批的观察器及配套。
- SQLite 的 gateway.agy-tool-receipts.11 和 PostgreSQL 初始化持久登记工具批次。记录正文、调用、签名和会话摘要，以及账号、尝试归属、阶段和恢复额度。正文和成功响应帧只走有界内存。重读权限仍按令牌、账号及会话核对。严格身份优先，省略 ID 时仅用唯一的前缀与参数别名。调用 ID 完整时，严格身份和形状只取前缀、工具名称及 ID，不含参数：Claude Code 回写历史会补全工具声明的默认参数（如 Edit 的 `replace_all=false`）。`BatchKey` 同时保留升级前含参数的旧身份，`find` 把旧主键视为严格命中，`continuation` 以 `adopt_legacy` 改用旧身份核对、分支和派生后继键；旧回执落在其他作用域时按历史资料独立生成。认领原工具轮时按 ID 和名称匹配。V2 内核在工具等待事件上声明 `native_tui_tool_client_args=true` 时，网关交付客户端表示，监督器 `_native_model_turn` 只在核对时按原 ID 与名称还原参数（热续与停放冷回填相同），公开历史保持客户端表示；当 V2 同步冻结下发 `native_tui_tool_arg_schemas`（基于原工具轮归一化 schema，含根 `$ref` 目标对象 `additionalProperties`/组合子核查，旧内核缺省自动保持原严格 `json_matches(..., true)` 保障零停机滚动升级）且入站真实携带匹配的非空原始 ID 时，双端同口径放行客户端剥离非必填 `null` 键及闭对象未声明额外键（含补齐默认键、裁剪后省略 `args` 视为空 `{}` 及回填省略 `tools`），但严格拒绝共有键值篡改、必填键删除（含必填可空键）、已声明非空键/开放对象动态键删除与无 ID 批次剥离，并在 `HistoryForkDiagnostic.call_args_diff` 仅记录脱敏受控子因枚举；同步声明 `native_tui_tool_bash_cd_strip=true` 且存在冻结 `Bash` schema 时，双端在精确非空原始 ID 下放行 `Bash.command` 仅剥离单段规范 `cd <dir> && ` 前缀（`<dir>` 仅限 `.`/`./` 或无 `..` 穿越与控制/元字符的绝对路径，剩余命令逐字相等，旧内核缺省保持严格比较）；未声明 `client_args` 的内核由 `runtime_tool_contents` 还原原生参数后再交付。缺 ID 的批次仍比较参数。
- 准备中的续轮使用进程内位置，同正文重读附着到该位置。选号冲突和准备取消同步释放该位置，并归还仍可用的旧快照。数据库在原生外发前比较原阶段及尝试所有者。首次历史在这一步才绑定选中的账号。选定 sender 的实际预算约束会话认领、RPM 等待和发送边界。
- 显式 Messages 的 V2 原工具批次在热续和历史认领时都保留 `SubmittedToolInput`。发送权、分片数和 SHA-256 摘要同事务落盘。发送前撤回时恢复原尝试及其证明。批次键绑定前文，摘要覆盖模型调用轮、完整结果和按原顺序扁平化的用户分片。转换器标明的 `TurnSystemContext`、独立 `<system-reminder>`、空白和固定断流提示均不计作工具轮后的新问题。
- `tui_followup_key` 在选号前计算应用、忽略、八种扩展开关组合的身份，并兼容旧原文键。先按原令牌、会话和允许账号定位在途或已成功的响应。准备期的并发读者等到实际发送，准备撤销后重新定位。父回执晚到的终态、切号及策略变化均须保留既有追问归属。
- 第四档将工具归属证明和独立追问的去重分开。追问身份包含掩码、实际保留的消息级扩展和用户提醒及其位置。跨策略并发的 `tui:` 调用别名同时取应用系统词和三项全开时的摘要，防止旧键丢失有效提醒。选定账号后按本次生效的组合取得发送权，同事务保存扩展选项。重启和换号后按首次派发的身份重读。
- 第四档首次导入保留原工具键核对归属，按已选 V2 账号的有效输入登记正文摘要。跨会话或编辑历史形成的独立分支另用 `BatchKey::extension_fork` 查找和登记，沿用权限与收口检查。仅更改被省略的顶层系统词复用同一次派发。独立扩展历史的成功回执先于对外响应结束，避免紧接着改变 Hook 的追问误判在途。
- 追问身份绑定原工具批次、本次前文、用户输入及生效选项。按调用 ID 找回原批次时仍区分客户端改写过的前文。1.5.20 对数值型 `temperature`、`topP`、`topK` 和 `maxOutputTokens` 使用原厂默认值。重读键保留工具目录、工具选择、停止序列及生效系统词。派发副本按选定账号处理 `systemInstruction` 和 `TurnSystemContext`。
- 原三档只在重读身份中移除系统文本尾部独立成行的 `<system-reminder>` 和数字型 `<total_tokens>`。系统指令正文、正文中的标签引用及顺序仍保留。新系统指令、工具目录和停止序列会改变有效输入。相同用户输入已有失联的尝试时先核对原归属。
- 重启后按批次和尝试查输入证明。原工具来源关闭只说明原进程退出。对 `sending` 和 `failed`，同会话按调用 ID 别名找回也要核对原结果及既有输入。升级前只有全文摘要时，从最后一项工具结果起逐块核对旧正文。送达未知且无法还原旧输入时保留 409。
- V2 的 `retry` 已确认本次物理收口和历史可恢复。已有证明时，仅更新元数据沿原批次比较并认领，改写结果不予重投。老版本缺少证明时，严格批次和完整工具配对核对通过后，可用同一发送权独立导入当前历史。恢复后的旧版请求与更新元数据的请求共享成功响应。`orphaned` 按原有已收口规则恢复。
- 重读已恢复的在途请求时，更新前后的元数据均等待同一收口结果。已确认收口的独立追问可切到令牌允许的备用账号。本次派发按原尝试原子转交归属，提交前撤回还原原账号和正文。原尝试或接手账号选择忽略系统词时，派发和重读均沿忽略后的有效输入。
- 已受理续轮保留实际 sender 生成截止，客户端断开后仍可读取原生成。响应帧在该截止回收，轻量回执有独立的工具等待窗口。只有实际 `model_start` 才标记 `model_observed`。在途的同文请求订阅同一次输出。原尝试失败后，新请求不重放部分正文及用量，确认收口后按新尝试独立生成并记录实际用量。
- V2 流式 Messages 核对工具结果送达事件的原工具尝试、当前续答尝试、账号、环境、凭据代次和适配修订。核验送达后用 SSE `ping` 开流，非长流等待首个有效帧时每 45 秒发送 `ping`。`message_start`、用量和 `first_output_ms` 由实际模型输出产生。送达缺少确认时沿派发后首输出截止（主对话与 `/compact` 为 240 秒，轻量辅助为 120 秒）；核验送达后将首个真实输出（有效正文/思考或 `tool_start`）截止收紧为不超过总生成截止的 240 秒窗口，超时后主动取消原作业并等待物理收口结算为 `retry`、终结 `ToolReplay`；收到首个真实输出后清除该截止并按已协商的生成截止运行（长流为 1800 秒，否则为 240 秒）。同令牌、会话和回填身份的重试订阅原作业及其有界响应缓存。
- V2 长流：编排只在账号镜像标签 `vibebench.agy-tui-stream-seconds="1800"` 且已选内核含 `agy_runtime/tui_stream.py` 时下发私有绑定 `agy_tui_stream_seconds=1800`（`AGY_TUI_STREAM_SECONDS`）。`PreparedTransport::agy_tui_long_stream(streaming)` 要求已选 V2、公开 SSE 及该字段，此时 `agy_generation_budget(true)` 为 1800 秒；非流式、旧镜像或旧内核沿 240 秒。发送器对投影文本请求在模块根含 `tui_stream.py` 时使用 1800 秒。长流的公开 SSE 由 `gemini/keepalive.rs` 包装：开流 60 秒后静默每 15 秒写 `: flower2api keepalive`，`message_start` 之后每 60 秒其中一次改写为 `event: ping`，替代送达后每 45 秒的进度 `ping`。保活只写入公开响应体，不进入重读帧与用量。
- V2 热续轮使用开出工具时同一作业冻结且有效的 `AgyAccessSnapshot`。凭据高水位约束新作业。登记前的可信代次拒绝可以按同账号有效凭据修正一次，提交状态未知时继续保留原回执。

> 后续合同条款与错误矩阵见 [service-agy-tool-turns-contracts.md](./service-agy-tool-turns-contracts.md)；示例与必需测试见 [service-agy-tool-turns-tests.md](./service-agy-tool-turns-tests.md)。
