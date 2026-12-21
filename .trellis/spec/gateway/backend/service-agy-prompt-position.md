---
applies_to: [services/gateway/src/service/gemini.rs, services/gateway/src/service/gemini/**]
triggers: [AGY系统提示词位置, AGY图文续问, 系统提醒变化]
---

# AGY 系统提示词位置与 Messages 图文续问

## Scenario: AGY 账号级系统提示词位置

### 1. Scope / Trigger

- 修改 AGY 账号的 Messages 或 Gemini 系统提示词位置、进度提示、子代理提示、同形体组合、私有策略或相应采集来源时适用。独立系统段沿[同形体合同](../../orchestrator/backend/v3-agy-candidate-and-homoglyph.md#scenario-agy账号系统文本同形体策略)。

### 2. Signatures

- `POST /admin/accounts`、`PUT /admin/accounts/{id}`、账号详情和列表使用 `client_system_prompt_policy`。AGY 的值为 `independent`、`user_reminder`、`ignore` 或 `native_with_extensions`。兼容旧管理字段 `agy_system_prompt_as_user_reminder: boolean`。同次保存同时传两个字段时，显式动作优先。第 10 版列的 0 对应独立系统段，1 对应用户提醒。忽略覆盖由第 18 版列独立保存。
- 第四档「保留客户端扩展上下文」使用四个可选布尔字段。按顺序分别为 `agy_keep_model_identity`（模型、型号和知识截止时间）、`agy_keep_git_attribution`（提交及 PR 署名）、`agy_keep_token_budget`（剩余令牌）、`agy_keep_builtin_claude_skills`（技能清单中的 `update-config`、`keybindings-help`、`claude-api` 三项内置辅助技能）。账号页在第四档下提供统一折叠入口。四项默认关闭，开启表示保留，省略时保留已存值。见[账号字段同步](settings-database.md#account-字段同步)。
- AGY 账号创建、局部更新及回读使用独立字段 `agy_progress_prompt`，取值为 `off`、`system` 或 `user_reminder`。创建缺省为 `off`，局部更新省略时保留已存选择。
- AGY 1.5.20 在省略客户端指令或选择 `ignore` 时使用原生 CLI 的默认提示段，按本次运行填充环境信息。工具声明沿用调用方工具；同形体设置只处理调用方提交的系统文本。
- `AgySubmission.system_prompt_policy` 的 `schema_version=1` 增加可选 `user_reminder_index`，为 `contents` 的非负下标。启用同形体仍由 `enabled` 表示。原生回执沿现有字段，用户提醒落点使用 `source="cortex_user_reminder"`。
- 私有绑定中的 `agy_progress_prompt_protocol=1` 表示发送镜像及已选内核支持可选字段 `system_prompt_policy.progress_prompt`。回执以 `progress_prompt` 记录请求选择，以 `progress_prompt_applied` 记录实际位置。两个字段使用相同枚举。
- 账号的 `agy_subagent_prompt` 复用 `off`、`system`、`user_reminder`。私有绑定声明 `agy_subagent_prompt_protocol=1` 时，发送信封携带 `system_prompt_policy.subagent_prompt`，回执携带 `subagent_prompt` 和 `subagent_prompt_applied`。旧绑定省略该扩展。

### 3. Contracts

- 账号管理页提供一个客户端系统提示词选择，默认独立系统段。同形体、GIF 和安全选项独立保存。网关按实际选中的 AGY 账号冻结设置。`POST /v1/messages` 和 Gemini 的 `generateContent`、`streamGenerateContent` 共用 `system_reminder_target`。非空系统文本选择首条有内容且无 `functionResponse` 的用户消息。Gemini 的默认用户角色只在私有发送副本的目标消息上补齐。策略索引由网关产生。
- 原生入口以换行合并系统文本，先执行现有 `transform_system`，再按可选索引追加一个 `<system-reminder>` 文本块。客户端系统词移入提醒后，基础系统段使用 `REMINDER_CONTEXT`。私有策略省略进度字段时，该动作沿用带进度指令的 `REMINDER_SYSTEM_INSTRUCTION`。字符映射只处理原系统文本。标签、固定英文指令和已有消息逐字保留。
- `system` 将固定进度指令追加到自定义系统段。`user_reminder` 复用已有提醒位置，或选择首条含正文或媒体且无工具结果的用户消息。已有提醒合并成一个文本块。采用原生默认系统段时可以选择用户提醒。
- 子代理指令与 Claude 账号使用同一文案。子代理和进度提示落点可以分别选择。两者落在同一位置时按进度、子代理的顺序以两个换行连接。客户端系统词选择用户提醒时作为同一提醒块的首段。原生默认系统词模式下，提示选在用户提醒才会应用。
- 子代理提示只作用于主对话。标题、建议、预热、压缩、额度探测和有有效 `x-claude-code-agent-id` 的子代理请求发送 `off`。已识别的额度探测按会话和模型派生独立键并标记为 `QuotaProbe`。V2 续问和工具回填沿用会话冻结的实际位置。
- SQLite 迁移 `gateway.agy-progress-prompt.23` 和 PostgreSQL 初始化增加同一枚举列。原 AGY 账号启用旧提醒且未开启忽略覆盖时迁移为 `system`，其余默认 `off`。重跑按已存在的列保留保存值。
- V1、V2 的忽略策略适用于 Messages 和 Gemini。网关保留用于识别工具回执的原历史，实际发送副本移除 `systemInstruction` 及转换时合入对话的系统角色文本。V2 发送器从受信私有头 `x-v3-agy-native-defaults: 1` 恢复忽略标记。同形体关闭时仍保留版本 `1` 的策略信封，供监督器回报 `cortex_native_default`。忽略动作要求客户端系统文本及替换计数都为零，网关兼容旧适配器的空 `cortex_custom_system` 回执。
- `native_with_extensions` 仅在实际绑定为 `agy_tui` 的 AGY V2 生效。V1 沿用原选择。新会话采用原厂默认系统段：Messages 省略顶层 `system`（含自定义和追加指令），在合并前用 `TurnSystemContext` 标记消息级系统文本的来源和轮次，`preserve_client_extensions` 按原顺序用用户侧 `<system-reminder>` 替换该轮补充；Gemini 原生入口通过 `preserve_gemini_system_instruction` 将顶层 `systemInstruction` 文本以单个 `<system-reminder>` 追加至首条非工具结果用户消息末尾并移除顶层 `systemInstruction`，且新工具回执不写 `client_extensions`、继续沿用含 `systemInstruction` 的完整 `body_key`（防止修改系统指令误命中旧回执）。Skill 名单、SessionStart 和当轮 UserPromptSubmit 保持原文，同形体转换只作用于客户端系统段。
- 筛选仅针对已识别的客户端模板。消息级系统文本只识别独立成段的模型说明和数字型 `<total_tokens>`。代码围栏内和 UserPromptSubmit 标记之后按原文处理。用户分片只检查完整独立的署名或令牌提醒，且在加入扩展前执行。保留项目规则、手动技能正文、工具声明、调用 ID、参数和回执。客户端主动压缩时按摘要后实际提供的扩展重新定位。AGY 压缩恢复见[监督器契约](../../orchestrator/backend/v3-agy-v2-compat-core.md#scenario-agy-1520-v2-账号提示词和请求兼容)。
- `REMINDER_SYSTEM_INSTRUCTION` 为 `Use the provided context to answer the user's request. When working on multi-step tasks or calling tools, briefly share your progress and explain what you are doing and why. For strict-format requests such as JSON-only output, or auxiliary tasks such as compaction, summaries, titles, and classification, return only the requested output.`
- 领取和历史续轮依据投影前正文及原有工具签名、调用 ID 和结果定位。已建立的 V2 会话及待回填批次复用已冻结的进度模式。新会话读取当前账号选择。网关识别的压缩和 V2 识别的标题、建议等辅助请求使用关闭模式。同一 HTTP 的认证恢复复用冻结策略和发送投影。网关先核对策略回执再交付源帧。
- V2 监督器在原厂自动压缩越过上次提醒位置后，随下一条新用户消息补注同一提醒一次。冷导入时，未带 `user_reminder_index` 的账号短提醒随当前问题或工具续答提示提交。显式索引对应导入历史时沿用该位置。见[就绪检查点合同](../../orchestrator/backend/v3-agy-v2-compat-core.md#scenario-agy-1520-v2-账号提示词和请求兼容)。
- 已绑定的 Gemini 会话请求提醒时，旧 V2 可能在注册前拒绝改变原 Agent 系统段。网关只采纳同账号、环境代次及尝试的 `agy_tui_system_prompt_session_changed`，并核对 V2 来源和适配摘要。该情况下可在原截止内向同绑定试用一次独立系统段，由原生端核对原摘要后接续。请求记录按成功尝试的实收回执标记 `cortex_custom_system`。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 独立系统段、同形体关闭且绑定缺少进度提示能力 | 私有信封省略策略扩展 |
| 系统文本为空或缺少普通用户内容 | 沿独立系统段，保留同形体开关语义 |
| 进度提示选择系统段且采用原生默认系统词，或选择提醒且缺少合适用户消息 | 回执记录 `progress_prompt_applied=off` |
| 当前账号不支持提交的动作，或更新字段类型无效 | 管理请求受控拒绝 |
| CC 账号提交第四档或三个 AGY 条目，或管理端直接写入内部覆盖位 | HTTP 400 |
| 第四档 Messages 末轮只有被关闭的自动提醒，筛选后末尾已无用户行 | 本地返回空内容、零用量的 `end_turn`，普通与 SSE 均为零次上游派发 |
| 私有索引畸形、越界或指向工具结果 | 原生组装前拒绝 |
| V2 发送器收到 `x-v3-agy-native-defaults: 1` | 沿原有私有信封提交原厂默认系统段，保留空系统词回执 |
| 运行组件缺少位置策略支持或回执不符 | 受控失败，公开响应不交付未经验证的源帧 |

### 5. Scenarios and Examples

- 两项开启时，`system = "ABC system"` 在用户消息追加 `<system-reminder>\nΑΒС ѕуѕtеm\n</system-reminder>`，独立系统段留下中性指令。仅启用位置时，同一标签承载 `ABC system` 原文。
- V2 工具等待期间关闭位置开关。原工具回填沿首轮实际策略，同一回填重读复用原终态。下一次新会话生成读取已关闭的账号值。
- 使用原生默认系统词时，选择 `user_reminder` 可在首条合适的用户内容加入进度提示。误选 `system` 时实际落点为 `off`，切换到用户提醒后在新会话生效。
- 已绑定的 Gemini V2 会话继续使用相同系统词时，可在核对原检查点后保留原 SID 和此前的独立系统段。系统词变化沿原生检查点内容校验返回错误，使用新会话标识提交明确的新请求。
- 直接对整个用户消息执行同形体替换会改变原输入。配套实现先转换独立系统文本，再将结果作为新文本块追加。
- 更新 `{"client_system_prompt_policy":"native_with_extensions","agy_keep_token_budget":true}` 后，令牌提醒随原轮投递。把 Skill 列表放到顶层 `system` 会使其被整体省略。客户端应把该列表放在消息级扩展里。

### 6. Tests Required

- 真实管理 HTTP、SQLite 和浏览器覆盖两个账号独立保存、旧账号默认关闭、非 AGY 约束、重新编辑与 390px 布局。迁移核对旧版本台账、重跑幂等与原数据。
- `verify_agy_native_loopback.py --system-reminder` 在断网容器核对四种组合的实际原生 TLS 体和回执来源。覆盖领取、历史续轮、历史兜底、待回填切换、签名及单次回填。
- 候选镜像同一用例使用 `--image <账号镜像> --installed-adapter --control-image <控制镜像> --system-reminder`。账号容器使用内置适配器、发送器和运行文件。网关取自同批控制镜像，验收报告记录两个镜像 ID。默认挂载源码的结果单独记录。
- `verify_agy_gemini.py` 覆盖两个账号的私有快照、首次冻结及认证恢复。Python 单测覆盖已存在提醒、工具历史、非法索引及快照读回。
- `gemini_reminder_targets_content_and_normalizes_only_the_wire_copy` 验证默认角色、内容选择、工具混排及发送副本。隔离回环经固定 V1 和 V2 核对 Gemini 普通及流式出站，验收提醒恰好一次、同形体只处理系统词、V2 旧 SID 冷热续接每次只投递一次，以及原工具策略和回填重读。
- 固定 V2 的隔离回环覆盖两个入口的普通及流式请求和同形体两种状态。`ignore` 时核对模型实收的原厂默认系统段、未进入实收正文的客户端系统词和零长度回执。工具等待期间修改账号设置后，原回填沿已冻结的策略交付一次。
- `agy_progress_prompt_migration_keeps_legacy_reminders` 核对旧模式迁移与重跑。账号页和固定候选回环核对开关独立保存、两个实际落点、原生默认系统词、辅助请求及修改配置后的原 ID 回填。
- `agy_subagent_prompt_only_reaches_supported_main_turns` 核对能力降级及主轮过滤。`test_agy_artifact` 覆盖双内核的提示组合、单一提醒块和 V2 续轮冻结。
- `verify_agy_accounts_api.py` 与 `verify_agy_accounts_ui.py` 核对三项默认关闭、局部更新与跨内核回读。`verify_agy_native_loopback.py --client-extensions` 核对四档系统来源、八种开关、Hook 示例、压缩及双入口，`--auto-compact` 核对旧工具回填只交付一次。


## Scenario: AGY V2 Messages 图文续问与系统提醒变化

### 1. Scope / Trigger

- `POST /v1/messages` 的普通主轮带显式会话和完整前文。系统提醒变化时，热会话可能在发送前返回 `agy_tui_system_reminder_history_mismatch`。图片本身可以构成新问题。

### 2. Signatures

- `services/gateway/src/service/gemini.rs` 的 `fn messages_history_followup(body: &Value) -> bool` 读取 `messages::convert_request` 转换后的 `contents`。入口另核对原始 `user_followup` 和 `ToolBatch::read(&body)?.is_none()`。

### 3. Contracts

- 最后一轮为 `user`，前文非空。整轮由普通文字或图片组成，至少有一段非空白文字或一张图片。沿用媒体入口校验。独立搜索、旁路查询和正在接续的工具轮沿用原流程。
- `ReplayKey::new` 的完整正文摘要包含图片。沿用 `BatchKey::text_history` 的 `tui_text_history` 键，按令牌、模型、会话和正文摘要隔离。在途或可读期内相同请求共享结果，换图单独认领。

### 4. Validation & Error Matrix

| 条件 | 处理 |
| --- | --- |
| 已认领普通历史，受信 V2 明确在发送前拒绝热续，系统提醒或前文失配 | 沿原时限用当前提醒和完整历史分叉一次，保留图片顺序和已闭环工具结果 |
| 已有提交进度、送达未知或已分叉后再次冲突 | 保留原冲突与回执核对，禁止按普通续问再次分叉 |
| 末轮有工具回填、思考分片或任意文字含 `CUT_OFF_REWRITE` | 保留原归属，图片不赋予额外发送权 |

### 5. Scenarios and Examples

- AstrBot 用 `x-astrbot-conversation-id` 继续提问。末轮可为单张图，或按图片、文字、图片的顺序排列。提醒一致时正常热续。
- 前文缩短可触发 `agy_tui_history_mismatch`。对照“AGY原生拒绝事件”的 `trusted_tui`、`unsent_rejection`、`tail_image`、`user_followup`、`text_history`、`paired_tools` 和后继尝试判断是否恢复。单次 `history_fork=false` 只描述当前尝试。
- 只接受全为文字的末轮会漏掉纯图和图文。应扫描所有分片。遇到第一张图立即返回成功会漏掉后面的断流提示。

### 6. Tests Required

- `messages_history_followup_accepts_images_and_preserves_tool_ownership` 核对纯图、图文、空白加图、断流提示和尾轮工具结果的归属。
- 断网运行 `verify_agy_native_loopback.py --terminal-text`，核对旧问题、新提醒、两张图片的字节及顺序。普通响应与 SSE 重读正文一致，主生成一次，末帧仅一个 `message_stop`，原会话下一问成功。
- 另用相同顶层指令缩短中间一条用户消息，核对出站采用更新后的历史、新图和本轮问题，实际主生成一次。
