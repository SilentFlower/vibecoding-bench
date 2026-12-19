---
applies_to: [services/orchestrator/**, services/gateway/src/service/tui_*.rs]
triggers: [V2冷导入合同续]
---

# V2 受管账号冷导入已闭合工具历史（合同续）

> 承接 [v3-cold-import-contracts-1.md](./v3-cold-import-contracts-1.md#scenario-v2-受管账号从普通-messages-冷导入已闭合工具历史)。

### 3. Contracts（续）

- V2 管理端可选择 `append`、`replace`、`user_reminder`。已核验发送器通过私有预留传递非默认动作。替换以启动文件承载系统正文，省略保留默认正文，显式空串或空数组仅保留身份和计费块。提醒保留默认系统正文，附到首条不含工具回执的用户消息。纯新轮的提醒随原问题提交。完整 CC 原生请求沿原输入合同。已登记等待工具的进程沿用其启动动作。
- 普通原生输入的 `output_config.effort` 支持 `low`、`medium`、`high`、`max`，由 2.1.293 的 `--effort` 组装。模型出站前核对实际字段。等待和冷恢复沿用根轮冻结的强度。
- 普通 Messages 的 `output_config.format.type=json_schema` 仍是退役兼容缺口。固定 2.1.293 的 `--json-schema` 交互 PTY 探针在禁用和启用默认工具时均未生成 `output_config.format`。`--print` 正对照经 `StructuredOutput` 工具发送 schema，模型正文仍无该字段。CLI 文档把该参数限定在 print 模式。Agent SDK 以工作流结束时的 `structured_output` 交付验证结果，允许因验证失败多次推理。[Claude Code CLI 参数](https://code.claude.com/docs/en/cli-reference) · [Agent SDK 结构化结果](https://code.claude.com/docs/en/agent-sdk/structured-outputs) · [Messages JSON 输出](https://platform.claude.com/docs/en/build-with-claude/structured-outputs)
- 带 schema 的普通工具首轮在追加策略由 `account_sender` 承接。合法工具结果含 `is_error:true`、文本和内嵌 PNG 时，热续轮和丢进程后的恢复都沿原已登记路径保留 `output_config.format`、`effort`、原调用 ID 及图文顺序。原生等待轮收到新加 schema 的回执返回 `422/unsupported_parameter`、零尝试和零新增投递；原样回执仍经交互 CLI 完成。用 `verify_tui_cold_history.py --structured-output-tool-round live|restart` 核对模型实收、公开 JSON 工具调用、SSE 的结构化答复和重复回执。同用 `--installed-runtime` 时运行镜像内置发送器和事件源，以管理诊断的尝试及预留核对正文来源和恢复方式。CLI 回调原始摘要、回调是否携带 format、已认领正文字节是否匹配 CLI 回调由源码观察器提供。两项输入原生保真仍是退役条件。
- 固定 2.1.293 对 `claude-sonnet-4-6` 和 `claude-opus-5-5` 原生支持显式 `adaptive/updates` 和 `adaptive/summarized`。后者在原生计划确定后以 CLI `--settings` 启用 `showThinkingSummaries`，恢复沿同一根轮配置。投递前核对 CLI 真实生成的 `thinking` 对象。回执改动 `display`、省略显式值、或改成平台会自动重写的 `disabled` 时返回 `422/unsupported_parameter`。新请求的缺省 `display`、显式 `omitted` 和平台自动重写沿既有合同。用 `--adaptive-thinking-model` 指定模型，搭配 `--adaptive-thinking-display summarized` 验证摘要，省略显示选项验证 `updates` 及其功能头。两种模式均可搭配 `--recover-pending-tool`。
- 工具声明由会话私有 HTTP MCP 返回。有工具的轮次等待 `tools/list` 应答写出后才提交 PTY 提示。公开调用块恢复原名，ID 与参数增量仍对应原模型事件。工具结果通过原进程的回执账本交付，接收方、历史、原调用和本轮生效设置均需匹配。
- 普通自定义工具的顶层 `type` 省略与显式 `custom` 双向等价。两种声明通过同一受管 MCP 入口提供名称、说明和输入 schema。热续根轮比较、冷恢复摘要及断线重读索引归一该字段。实际出站沿用发送路径选择，固定 CLI 的实收声明省略可选的 `type`。类型、名称、说明、工具组或 schema 的实际变化仍按原合同拒绝，主体、会话和回执消费归属继续分别核验。[Anthropic SDK ToolParam](https://github.com/anthropics/anthropic-sdk-python/blob/main/src/anthropic/types/tool_param.py)
- 旧记录保持原摘要与条件认领。恢复可核对入站原样、整表全省略、整表全显式及逐项反转后的旧摘要。其它旧混写摘要仍可用原声明形状匹配。新摘要归一各普通工具的等价表示。
- 声明客户端工具时接受显式 `tool_choice.type=auto`，`disable_parallel_tool_use` 可省略或显式为 false。固定 CLI 2.1.293 的这两种输入保留工具声明，实际模型正文均省略 `tool_choice`。自动选择允许模型直接返回文本，公开 SSE 的 `stop_reason` 为 `end_turn`。在线、磁盘恢复及断线重连均接受同一工具回执在两种形状间切换。已冻结的根轮计划和旧账本摘要继续沿用。整项省略 `tool_choice`、改为 `none`、禁止并行或指定工具仍返回 422 且模型零新增收件。已消费且原回复不可接回的回执沿现有规则处理。
- 普通首轮的 `tool_choice={"type":"auto","disable_parallel_tool_use":true}` 允许模型直接回答，工具响应最多含一个调用。固定 2.1.293 的 `--append-system-prompt` 可把串行指令交给模型，实际正文仍省略 `tool_choice`，并保留两项 MCP 工具。追加策略沿下表保留原请求的禁并行字段，合法工具续轮按原归属继续。V2 管理 API 在绑定就绪时回报 `tui_v2_available` 和 `tui_system_prompt_policy_available`，账号列表、详情及策略更新均显示所选动作。两个字段分别描述 V2 可用性和系统提示词动作能力。禁并行的实际支持范围由公开 Messages 合同确认。[Messages 禁并行](https://platform.claude.com/docs/en/agents-and-tools/tool-use/parallel-tool-use#disable-parallel-tool-use) · [CLI 参数](https://code.claude.com/docs/en/cli-reference)
- 普通 Messages 的 `tool_choice={"type":"none"}` 在 `tools` 省略或为空数组时使用交互 CLI。派发前要求 CLI 正文的 `tools` 为空或省略，`tool_choice` 保持显式 `none` 或省略并应用无工具默认值。存在工具声明时仍按既有策略处理并保留完整列表。[Messages 工具选择](https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools)
- `tool_choice.type=any` 要求模型调用已声明的任一工具，`type=tool` 要求指定名称。固定 2.1.293 交互对照用 `--tools ""` 关闭内置工具并声明两个 MCP 工具，`--allowedTools` 只预许可指定工具时仍保留两个声明，`--disallowedTools` 排除另一工具后仅发送一个声明。三种对照的 CLI 正文均省略 `tool_choice`，均可直接以文本收口。现有受支持的权限及声明入口缺少 Messages 的强制字段，原生支持仍为退役缺口。[CLI 工具选项](https://code.claude.com/docs/en/cli-reference) · [Messages 工具选择](https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools)
- 普通追加策略的在途强制工具轮由已登记的账号发送器收口，合法回执显式切为 `auto` 时仍沿原归属。完成该轮并交付完整答复后，同一公开会话可带完整已确认历史提交独立的 `auto` 新问题。新轮按原生输入合同判断。原进程存活及原轮中途重启时，`any` 与命名共四个独立新轮均由交互 CLI 各投递一次，并保留两组已完成工具的调用、原 ID 与结果归属。
- 普通工具名中的连字符与下划线分别保留。固定 CLI 2.1.293 仅增加会话 MCP 前缀，嵌套 Schema 与参数沿原描述交付。重启后工具回执仍核对原名、ID 和完整参数。
- 热续轮与磁盘恢复均以嵌套 JSON 布尔类型核对原工具参数及冻结的工具声明。同值对象的键顺序可变。将原 `false` 替换为 `0` 或将 `true` 替换为 `1` 按实质参数变化处理，公开返回 422、零尝试及零新增。原回执仍可认领一次。该检查沿用已支持的默认 `auto` 等价写法。
- 原生等待进程丢失时，私有回执按同一修订核对根轮策略及正文摘要。新原生会话导入客户端已核对的工具结果，保留原 JSONL。由受管 PTY 使用 CLI 的继续提示启动模型步骤，原问题和已完成工具保持在历史中。旧工具回执仍以原表布局读取。
- 旧账号发送路径可能先登记工具回执，原 CLI 在写入原生主轮之前退出。已核对的旧回执使用自动恢复时，若原绑定档案可解析、归属有效且只有非主轮记录，启动器以新的 CLI 会话 UUID 继续同一已核验工作区，原绑定与档案字节保留。发送器继续使用账本核对过的请求历史。原生导入、显式恢复及普通新轮仍要求原有主链校验。历史内容损坏、文件权限异常及主链归属不符仍拒绝。
- 活跃工具组的签名属于发送器实收的助手块。回传时核对原签名和工具参数。受支持的原生根轮按工具 ID 登记实际 `message_start.message.model`，与当前回执修订一起保存，覆盖缺省 `thinking`、显式 `adaptive/updates` 和 `adaptive/summarized`。冷恢复仅将该事实写入对应的已验签助手行，普通外部历史仍使用 `role/content`。固定 CLI 2.1.293 依此保留原签名，模型提交前核对签名块和工具 ID 的原序。带签名回执的来源数据缺失或旧存量未登记助手模型时，冷恢复在准备阶段返回 `422/unsupported_parameter`，原会话文件保留，回执零尝试和零新增投递。无签名旧回执沿原布局恢复。
- 上游已发签名块且 `message_start.message.model` 缺省时，当前空工具回执沿同一缺来源边界处理。原 CLI 仍活跃时，合法归属的空回执也在准备阶段返回 `422/unsupported_parameter`，零尝试和零新增投递。原进程、绑定和档案均保留。签名来源只取实际响应的模型名。隔离对照的同形非空字符串热续返回 200，续轮模型实收缺原签名块。该组合的线上发生率未知。
- 带已闭合签名工具组发起新轮时，准备阶段可从当前账号、环境、主体和公开会话已绑定的原生主档及分叉读取来源。文件和主链沿工作区归属校验。分叉按当前绑定的原生 UUID、首条导入边界和已有发布顺序核对，使用同一工作目录的相邻会话各持独立来源。签名与原工具名称、ID、输入必须匹配同一档案内同一实际响应 ID 的助手块，跨档案汇总后的响应模型必须唯一。历史行的模型仅取自这份证据。原档保持，新工具等待期间把这份来源纳入冻结的回执边界，热续轮及磁盘恢复均可继续核对。跨主体、跨会话、缺档、缺实际响应 ID 或模型来源不唯一时沿既有输入能力边界。`verify_tui_cold_history.py --bound-signed-history live|restart|fork` 分别验证主档热续轮、主档冷恢复和真实分叉产生签名工具后的新轮与冷恢复。分叉用例从公开入口建立一个共享工作目录的相邻会话，核对隔离拒绝、主档和分叉实收签名及三份档案保持。
- 归档内的工具名类型错误使整份档案退出签名来源核对，包括读到错误前取得的候选模型。其它满足归属与格式校验的档案各自提供来源。
- 已绑定签名工具组的公开工具名按客户端声明逐字核对。原生档案与出站模型正文只移除 CLI 添加的一层 `mcp__flower__` 进行比较。导入对应签名助手行时添加一层内部前缀，保留客户端工具名中已有的同名命名空间。改写公开工具名仍按签名来源拒绝，签名、调用 ID、参数和绑定归属参与原有核对。
- 一般外部签名历史的标准助手输入只有 `role/content`。响应模型属于原模型响应，当前请求的 `model` 属于新轮。调用方将原响应的 `model` 或 `id/model/usage` 附在历史助手行时，三种账号策略均返回 `422/unsupported_parameter`、零尝试。对无当前绑定来源的 `thinking/signature` 或 `redacted_thinking`，追加策略沿 `account_sender` 保留签名块和已闭合工具历史；替换及用户提醒均返回 `422/unsupported_parameter`、零尝试。`verify_tui_cold_history.py --external-signed-history-source` 将独立回环来源模型的真实 HTTP 响应投影为普通助手历史，并用不同的新轮模型核对两种块及三种策略。本用例使用合成签名，覆盖字段转发与归属，供应商验签仍由供应商完成。一般外部签名历史的原生兼容仍是退役缺口。[Messages 请求与响应](https://platform.claude.com/docs/en/api/messages) · [思考块签名](https://platform.claude.com/docs/en/build-with-claude/thinking)
- CLI 回环模型请求沿原账号 sender 授权路径送到固定供应商。该次请求交付 CLI 实际生成的 JSON 实体。调试快照的正文摘要取自这一实体，`wire_final.status` 为 `unavailable`。
- 原工具组等待期间，受信管理入口 `POST /admin/accounts/{id}/oauth-credentials/resolve` 可用 `force_refresh: true` 验证原账号刷新通道。合法回执保留原工具归属和原轮输入，实际模型续轮按同一账号已落库的新 AT 重新解析。原进程内续轮和原进程丢失后的磁盘恢复均适用完整 OAuth 文件协议。模型请求调试快照保留正文摘要与会话归属，凭据值须脱敏。
- 受管模型的 HTTP 429 在公开 Messages 保留状态、错误正文和有效 `Retry-After`。诊断以同一预留记录一次确认的模型响应及 `upstream_rejected / upstream_headers`。受管模型的 200 和真实 429 都可从完整响应额度头被动更新原账号对应窗口，比例换算为百分比，缺省窗口保留已记录值。账本和工作区的本地拒绝各沿原阶段记录。
- 现行账号发送路径的首帧前 HTTP 模型错误保留既有状态、类型和消息。完整的上游 Messages 错误信封可保留顶层 `request_id` 和 `error.details.error_code`。请求 ID 沿现有关联格式 `req_` 加 ASCII 字母数字，总长至多 128。结构化错误码接受非空 ASCII 字母、数字或下划线；其它详情字段继续过滤。返回的 JSON 请求 ID 属于上游，`X-CC2API-Request-Id` 仍属于公开网关。格式错误、截断及本地拒绝继续使用已有错误信封。用 `verify_tui_http_error_contract.py --path account --error-metadata valid|invalid` 在公开 JSON 和 SSE 首帧前验证模型一次投递、绑定预留及错误字段。[Claude API 错误合同](https://platform.claude.com/docs/en/api/errors#request-id)
- Claude V2 受管直发收到 4xx 或 5xx 时，按当前预留、模型步骤和进程核对响应。首帧前交付实际 HTTP 状态，已经打开的流交付终止错误事件。合法的模型 `request-id` 在开流前的错误 JSON、HTTP 头和尝试诊断中一致。标准 JSON 错误仅旁读 16 KiB、最多 300 毫秒，公开说明使用固定类别及可识别的参数位置。停滞、越界、错配或缺失正文时保留已确定的状态与受信响应头编号。
- 账号内核 worker 使用无缓冲 Unix 套接字。每个控制帧、长度字段和载荷均须完整写出，才可读取对端的下一项决定。`test_unbuffered_worker_writes_complete_large_frame_before_reading_decision` 用受限套接字缓冲验证短写。`verify_tui_terminal_error.py` 用真实发送器和网关验证首轮、原工具续轮、大入参和停滞正文。
- 账户、会话、模型、替代的调用方参数或连接归属变更均沿原预留和回执门槛处理。冷导入只协商当前支持的普通输入形状。其他形状继续沿该发行既有入口合同。

