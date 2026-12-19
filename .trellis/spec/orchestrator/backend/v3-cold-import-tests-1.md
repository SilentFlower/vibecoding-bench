---
applies_to: [services/orchestrator/**, services/gateway/src/service/tui_*.rs]
triggers: [V2冷导入测试, V2冷导入错误矩阵]
---

# V2 冷导入校验矩阵与测试（一）

> 承接 [v3-cold-import-contracts-1.md](./v3-cold-import-contracts-1.md#scenario-v2-受管账号从普通-messages-冷导入已闭合工具历史)。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 主体或公开会话与等待工具组不匹配 | 400，零新增模型提交 |
| 原工具参数被改写 | 422。准备阶段先归还回执，合法新请求可立即认领 |
| 同组合法回执已交付后再次提交 | 原回执规则拒绝重放 |
| 同绑定并发导入相同历史 | 使用同一原生 UUID，已有文件保持原字节 |
| 导入回调选中已有历史的 UUID 用于纯新轮 | 启动器拒绝使用该 UUID 创建会话 |
| 同一分叉边界 A→B→B，B 尚未推进 | 两次 B 使用同一分支 UUID。A 和首次 B 的文件保持原字节 |
| 分叉公开回复已成功交付，重启后再次提交相同历史及问题 | 新尝试使用同一分叉 UUID。模型只收到客户端确认的历史和一次当前问题，档案数量和已有字节保持 |
| 文件归属错误或包含其他工作区的主链 | 拒绝恢复，保留原文件 |
| 当前轮合法内嵌图像达到长边 2000 像素或解码后 512000 字节，且其余输入满足原生合同 | 三种账号动作均经交互 CLI 投递一次 |
| 当前轮内嵌图像长边超过 2000 像素或解码后超过 512000 字节，顶层 `system` 可省略或为已支持的文本 | `append` 沿旧账号发送路径保留原 `messages`，投递一次。`replace` 和 `user_reminder` 返回 `422/unsupported_parameter`，模型零收件 |
| 已闭合的历史 `tool_result` 含图文且 `is_error:true` | `append` 经旧账号发送器保留原图文及错误标志，投递一次。`replace` 和 `user_reminder` 返回 `422/unsupported_parameter`，零尝试、零投递 |
| 原生当前成功回执含内嵌图文 | 使用原修订从磁盘恢复，后续模型投递一次，尝试归属 `interactive_cli / disk_resume` |
| 原生当前错误回执含图文 | `422/unsupported_parameter`，零尝试、零新增模型投递。原许可未消费 |
| 普通 API 携带 `output_config.format.type=json_schema`，单独使用或同带 `effort=medium` | `append` 经旧账号发送器透传，实收一次。`replace` 和 `user_reminder` 返回 `422/unsupported_parameter`，零尝试、零投递 |
| 普通首轮声明客户端工具，显式 `tool_choice.type=auto` 及 `disable_parallel_tool_use:true` | `append` 经 `account_sender` 保留 `true` 和工具声明，投递一次。`replace` 和 `user_reminder` 返回 `422/unsupported_parameter`，模型零收件 |
| Sonnet 4.6 普通 API 声明两个客户端工具、关闭思考并要求 `tool_choice.type=any` 或指定 `type=tool` | `append` 经旧账号发送器保留工具表与精确选择。`replace` 和 `user_reminder` 返回 `422/unsupported_parameter`，零尝试、零投递 |
| 普通 API 声明工具且指定 `tool_choice.type=none` | `append` 经旧账号发送器保留选择和声明。`replace` 和 `user_reminder` 返回 `422/unsupported_parameter`，零尝试、零投递 |
| 仅开启该路径的调试采集 | 保存 CLI 实际实体证据，最终 TLS 写出未采集 |

### 5. Scenarios and Examples

- 首次带两组旧问答和已完成的工具对发起请求。HTTPS 模型收到原历史及一次当前问题，随后收到新工具的单次合法结果。
- 将 CLI 回环摘要标作最终 TLS 写出会混淆采集点。使用 `request_from_interactive_cli` 记录 CLI 实际交付，并单独对照 HTTPS 接收端正文摘要。

### 6. Tests Required

- `test_tui_cold_history.py` 核对闭合边界、私有 JSONL 父链、最小历史消息、旧格式字节保留、同绑定并发与 MCP 声明范围。`test_tui_workspace_launch.py` 核对首次导入、重复导入和后续预留的正式恢复入口使用同一文件。回调返回的分支须通过目录、会话和权限校验。
- `verify_tui_cold_history.py` 使用公开入口、生产事件源、真实 2.1.293 CLI 和账号代理，对照 HTTPS 实收、公开流式调用、JSON 续轮及拒绝路径。
- `verify_tui_cold_history.py --restart-history` 在原工具续轮收口后核对已导入消息的 `role` 和 `content`。以账号权限预先落盘改写后的历史，再重启发送器并从公开入口提交分叉确认历史，未推进时须复用同一 UUID。完整答复写入后再次重启并重发相同输入，检查独立响应、一次额外模型投递、确认历史、旧档案字节及工具归属。已推进的内容可由后续分支承接，报告记录实际 UUID 和持久档案数量。
- `verify_tui_cold_history.py --text-input` 从公开入口核对纯新轮、同公开会话另起新轮、纯文本历史以及缺省、空串、空数组和多段系统指令实收。
- `9aed7a1f` 的 `--cache-markers` 记录退役前基线。当前同名用例覆盖三种账号动作、嵌套历史断点和强制 `5m`、`1h` 的原生出站，以及本轮文本和工具声明的旧路径对照。请求根、顶层系统块上的标记，以及使用替换或用户提醒时的已测本轮文本标记返回 `422 / unsupported_parameter`，模型零收件。夹具按预留比对已认领正文及隔离 HTTPS 实收摘要，最终 TLS 写出保持未采集。`--history-cache-markers` 核对一次工具往返的两次模型请求，兼容 `--recover-pending-tool` 验证冷恢复和改写历史断点拒绝。同用 `--history-cache-ttl 5m`，等待中切换到 `off`，核对原回执继续使用 `5m`，同一公开会话的新轮应用 `off`。
- `--cache-marker-capabilities baseline` 核对当前轮双文本块与双工具声明。追加动作下，首位及末位的显式标记都沿旧账号代发保留原位置及缺省 TTL、`5m`、`1h` 三种表示。同一请求在末工具声明显式 `1h`、首用户文本显式 `5m` 时，模型实收两处原值。替换和用户提醒在分别标记和联合标记时均返回 `422 / unsupported_parameter`、零尝试、模型零收件。无标记对照沿 CLI 原生路径。管理更新、详情及列表核对三种策略的现有可用标志。该标志描述账号能选择策略，各输入形状的支持范围由公开请求单独验收。
- `--history-cache-markers --history-cache-ttl 5m|1h --history-cache-scope nested|mixed` 对照强制 TTL 下仅有嵌套标记及混合标记。普通续轮和 `--recover-pending-tool` 核对原工具 ID、第二个重复文本块的标记、直接断点的有效值及回执冻结。改写原值返回 422。同会话下一新轮核对平台关闭覆盖后的客户端原值。
- `--cache-marker-capabilities native-default` 和 `native-no-auto` 仅用于隔离能力实验。当前块通过 `prompt.submit` 与 `session.append` 交给固定 2.1.293。MCP `tools/list` 在声明及 `_meta` 中提供相同标记。单独及联合标记按同预留和模型实收摘要核对。默认配置只在当前用户末块生成自动 `1h`，工具声明无标记。关闭自动缓存后，两类位置均无标记。实收保留用户角色、两块的相邻顺序及工具名称映射、描述和 schema。此能力缺口影响调用方显式断点的前缀和时长，保留旧账号路径直至原生合同通过。最终 TLS 写出保持未采集。
- `--message-system-roles` 对照 V2、`bdaca089` 旧 V2 与固定 V1 制品。白名单模型的普通 API 可保留原位 `system` 文本及缓存块、`clear_at`、携带 effort 的空系统消息和根系统块。两版 V2 都经账号代发，V1 经 `native293`。只有根 `system` 的 V2 对照使用交互 CLI。白名单外模型返回 `400/system_role_model_not_allowed`，给 user 或 assistant 加专属字段返回 `422/unsupported_parameter`，无效 `clear_at` 返回 `400/invalid_parameter`。显式测试的三个功能头均到达模型。历史基线 `30516cb4` 中客户端省略它们时，固定 V1 实收带 `mid-conversation-system-clear-at-2026-08-21`，该版和旧版 V2 实收缺少该项。
- `--ordinary-message-system-contract` 固定普通 API 上述状态、错误码、模型投递和尝试次数。省略缓存、`clear_at` 与 effort 的纯文本对照覆盖原位置和文档支持的 `user → system → assistant` 位置。模型实收核对成功请求的原系统角色、位置及内容。原样提供的合成根指令在 V2 追加、替换和 V1 的模型顶层 `system` 中恰好出现一次，在 V2 用户提醒的 `user` 消息中恰好出现一次，其余消息位置出现零次。省略顶层 `system` 时合成根指令在各位置出现零次。仅有顶层 `system` 的 V2 正对照须使用交互 CLI，允许 CLI 自行生成 effort 和环境上下文的 `system` 行。含消息级 `system` 的成功用例以实收合同为准，并记录实际处理路径。传入 `--v1-runtime` 时核对同一公开入口的固定 V1 制品。
- `--turn-scoped-system-contract` 对照 V2 追加动作的普通 Messages。明确给出消息级 `clear_at: next_user_message` 或 `clear_at: never` 时，兼容账号发送器补齐 `mid-conversation-system-clear-at-2026-08-21`，保留已提供的协议标记及顺序。原角色、位置、过期历史行、根指令和真实工具回执原样投递。缺省该字段时不因消息级 system 额外添加此 beta。固定原生客户端按原协议，替换和用户提醒保持现有 422 边界。回环模型拒绝缺少必需 beta 的 `clear_at` 请求，公开父版对照为一次确认的上游 400。该夹具核对 header、模型实收和回执归属。
- `--message-system-effort-contract` 以 Opus 5.5 核对普通 Messages 中的空内容 `system` 行及显式 `output_config.effort`。追加兼容发送器补齐 `mid-conversation-output-config-2026-07-01`，根 effort 和消息级原值各留在原位置，客户端已有 beta 及其顺序保持。同一请求可用不同系统行同时携带 `clear_at` 和 effort，两个必需标记各出现一次。仅有根 effort 时沿用原声明。夹具使用要求对应 beta 的回环接收端，核对已有历史、已声明 beta、合法热续回执及拒绝。固定 CLI 2.1.293 的实测会话内 `/effort low` 同时改变根 effort，并生成含运行上下文的系统行。原生会话能力和普通 Messages 消息级输入分别验收。
- `--structured-output-contract` 从普通公开入口对照三种账号动作的无 schema、仅 schema、schema 与 `effort=medium`，覆盖 SSE 和非流式 JSON。无 schema 的六例走交互 CLI。成功用例核对模型实收的 `output_config`、问题一次、工作指令落点和公开响应终态。比较 schema 时保留 JSON 值类型和数组顺序，允许对象键重排。公开 SSE 按索引核对文本块开始、增量、结束和消息终态，允许同一文本块的多个增量。隔离模型仅在收到完整 schema 时返回约定的 JSON 文本。用预留、尝试和实收摘要确认发送路径，拒绝用例核对零尝试和零投递。最终 TLS 写出未采集。
- `--forced-tool-choice-contract live|restart` 从公开 Messages 对照 `any` 和指定第二个工具。隔离模型按实收字段决定调用，`any` 两次分别选择两个工具，指定工具两次使用同一名称及各自 ID。续轮提交原调用结果并保留强制选择，最后一个合法回执可在旧账号发送路径显式选用 `auto`，接收合成文本。其后在同一公开会话带已确认历史提交独立 `auto` 请求，核对 CLI 认领摘要等于模型实收、只投递一次、原两组工具调用和结果完整。`restart` 在第一个回执前结束原 CLI 并重启账号发送器。报告按预留对照 CLI 正文及实际模型请求的摘要、字段、工具名、参数与回执。`verify_tui_tool_choice_input.py <固定 CLI>` 在仅回环网络独立验证工具权限选项与模型请求。最终 TLS 写出未采集。
- 强制选择公开夹具与固定 CLI 权限探针比较工具声明时保留嵌套 JSON 类型及数组顺序，允许对象键重排。公开夹具用同一语义核对工具选择、公开调用参数及模型实收的历史工具块，保留角色、调用 ID 和块顺序。投递次数按原预留核对。
- `--forced-tool-choice-contract restart-metadata-only` 在首轮工具回执登记后结束原 CLI，原档只保留实际 CLI 写出的非主轮记录。通过相同公开请求验证父版 `cli_launch` 失败与本版独立 CLI UUID 成功，核对原档和绑定字节、回执归属及实收投递。观测记录原进程退出、旧发送器退出和新发送器就绪、入站正文摘要、预留以及 CLI 实际启动模式。
- `--forced-tool-choice-contract restart-closed-metadata-only` 在指定工具轮已收到 `end_turn` 后保留原档的实际 CLI 元数据。随后在同一公开会话提交完整确认历史及独立 `auto` 问题。核对公开 200、`external_import` 原生分支、新问题一次投递、完整答复与两组工具调用及结果、原档与绑定的字节。
- `--no-tool-choice-contract` 从公开入口对照三种策略的缺省、显式 `none` 且 `tools` 省略、显式 `none` 且为空数组，以及 `none` 同带工具声明。按预留核对原生分支、模型实收工具及选择、工作指令角色和公开文本终态。最终 TLS 写出未采集。
- `--thinking-display-contract <claude-sonnet-4-6|claude-opus-5-5>` 通过普通 Messages 对照省略整个 `thinking`、仅省略 `display`、显式 `omitted` 和 `summarized`。完全省略时三种账号动作均使用交互 CLI 生成 `adaptive/updates`，显式 `summarized` 也走交互 CLI。仅省略 `display` 或显式 `omitted` 时，追加策略经账号代发保留原对象，替换及用户提醒均返回 `422/unsupported_parameter`、零投递。隔离模型按文档模拟 Sonnet 4.6 缺省摘要及 Opus 5.5 缺省省略，SSE 检查摘要增量和签名顺序，JSON 检查等价内容块。显式 `omitted` 的合成回复保留空思考块和签名。核对原生分支、正文 SHA-256 及预留和尝试的关联。最终 TLS 写出未采集。
- 将 `--thinking-cli-summaries on|off` 与 `--thinking-display-contract` 同用，探针只在启动固定 CLI 的 `--settings` 设置 `showThinkingSummaries`。公开请求省略整个 `thinking`。两个模型在 `on` 下原生生成 `adaptive/summarized`，在 `off` 下原生生成 `adaptive/updates`。SSE 按实际公开顺序核对思考签名和文本增量均在各自块启闭之间，两个块关闭后才到消息终态。JSON 继续核对等价内容块。`off` 产生的 `updates` 和显式 `omitted` 是不同的模型请求模式。
- 普通 Messages 的 Sonnet 4.6 和 Opus 4.6 支持固定预算的 `thinking.type=enabled` 与显式 `display=updates` 或 `display=summarized`。已知保真范围是整数 `1024 ≤ budget_tokens < max_tokens ≤ 128000`。账号启动器在该原生计划中传入受支持的固定预算和关闭自适应选项，使用 `--settings` 根级 `showThinkingSummaries` 表达摘要模式，模型出站前核对整个 `thinking` 及 `max_tokens`。固定预算下省略 `display`、显式 `omitted` 或超界输入沿现有兼容合同处理。已认领的旧轮保留原来源。
- 普通 Messages 的 Sonnet 4.6 和 Opus 5.5，在显式 `thinking:{type:"adaptive",display:"updates"}` 下接纳单条 `clear_thinking_20251015` 且 `keep:"all"` 的原生历史管理。账号在同次 CLI 回调核对完整 `context_management` 和 `context-management-2025-06-27`，以实际生成的请求投递。热续及冷恢复沿原根轮摘要冻结字段，回执改值或删除返回 422。省略 `keep`、保留指定轮数及其他形状沿现有兼容合同处理。用 `verify_tui_context_management.py --case live|restart` 核对三种账号动作、模型实收、原工具 ID、回执和实际正文来源。
- 模型在最终 `message_delta` 顶层返回 `context_management` 时，公开 SSE 在原事件位置交付，公开非流式 JSON 聚合到消息顶层。模型显式返回空报告或 `null` 时保留该值。省略字段时沿用原开场状态。报告计入同一响应字节预算。用 `verify_tui_context_management.py --case response` 核对兼容路径的工具清理、原生路径的 `keep:"all"`、显式空值和字段省略，两种公开表示逐笔核对尝试和模型实收。[Claude 上下文编辑响应](https://platform.claude.com/docs/en/build-with-claude/context-editing#context-editing-response)
- 混合发行中，旧版已开始的显式 `keep:"all"` 工具轮沿原账号、主体、会话和发送器绑定收口。新控制端接管后，旧轮等待工具时以及排空后新绑定就绪前，同会话新轮均返回 503。新代次就绪后原样重交新轮，由固定 CLI 生成上下文管理字段。用 `verify_tui_cold_history.py --mixed-release … --mixed-context-keep-all <模型>` 或四镜像夹具的同名参数核对旧轮两次、新轮一次模型收件、原工具一次及三笔公开请求各自的预留。
- `verify_tui_cold_history.py --fixed-thinking-model <claude-sonnet-4-6|claude-opus-4-6>` 核对模型实收的预算、显示模式、输出上限及工具归属。显式 `updates` 核对对应 beta。加入 `--fixed-thinking-display summarized` 核对公开摘要和签名，按隔离模型实收的显式 display 生成合成响应。与 `--tool-policy` 合用覆盖其它账号动作，与 `--recover-pending-tool --trace-recovery-resend` 合用覆盖原 CLI 丢失。改预算、显示或输出上限的回执返回 422，尝试和收件均不增加。
- 同一手段与 `--mixed-release` 合用，以仍由兼容发送器承接固定 `summarized` 的前代核对已认领工具轮。原回执沿旧代发出，新代在原轮排空后由交互 CLI 投递。三次实收的思考字段及输出上限均与公开输入相同。
