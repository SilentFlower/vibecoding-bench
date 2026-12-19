---
applies_to: [services/orchestrator/**, services/gateway/src/service/tui_*.rs]
triggers: [V2工具续轮断线恢复, V2直接工具调用, 原版Claude Code默认工具]
---

# Claude V2 工具续轮断线恢复与默认工具控制

## V2 工具续轮断线恢复

### 1. 适用范围

客户端通过 `POST /v1/messages` 提交原工具组的结果后，网络断开可能发生在响应首包前、流式输出中或客户端慢读期间。网关在每次重试时核对入口令牌、可用账号、原环境绑定及会话策略。

### 2. 接口与存储

原发送器在 `continuation_only` 预留上通过私有响应头 `x-v3-tui-handoff-kind: recovered` 确认冷恢复。源端在账号卷的 `tui-reconnect/receipts.db` 保存历史与工具声明摘要、请求选项摘要、修订和到期时间。恢复沿用已有工作区与子代理身份。网关以原回执修订作条件更新。

新工具首帧仍把原修订置为 `tool_started`。附表 `interrupted_tool_receipts(actor, revision, native_limit)` 记录本修订可信的半截工具中断。账号源仅对已确认退出的原续轮写入，写入时核对原请求摘要和有效期。新的工具组替换旧修订并移除附表记录。旧源仅读原状态，仍执行原防重。

`consumed_receipt_recoveries(actor, revision, request, native_limit, expires)` 以 `(actor,revision)` 为主键。`submit(..., recovered=True)` 与原许可消费在同一事务写入，后续工具组替换当前回执时保留该记录。`consumed_recovery(key, revision)` 只返回有效记录；旧原样请求及已允许的 JSON 降额表示按原摘要识别，再核对当前恢复尝试的终态。修改了真实历史的新请求继续沿既有独立执行规则处理。记录沿原回执到期，并在下一次 `offer()` 清理。

`receipt_recovery_attempts(actor,revision,attempt,request,state,prior_state,expires)` 保存每次恢复；`attempt` 使用本次预留 ID。`receipt_recovery_active` 唯一索引仅覆盖 `prepared/submitted/unknown`，同一 `(actor,revision)` 至多一笔活动尝试。`submit(..., recovery_preflight=True, attempt_id=...)` 条件取得准备权；`submit(..., recovered=True, attempt_id=...)` 在实际模型认领处消费单次提交权。相同准备可重复查询，实际提交只能成功一次。

`finish_recovery(key,revision,attempt,request,unsubmitted=False,retryable=False,completed=False,tool_delivered=False)` 只对匹配请求和仍处准备或已提交状态的记录条件写入。成功为 `complete`。发布可执行工具后中断为 `tool_delivered` 并保留原消费记录。确定未提交的准备变为 `released` 并归还原状态。确认可恢复的失败变为 `failed`，原修订置 `recovery_ready`。其它收口为 `unknown`。迟到旧结果不能改写终态或下一修订。到期清理沿原 `offer()`。旧库未消费组保持原入口。仅有旧消费标记且缺少尝试终态的记录保持提交未知保护。

`recovery_can_fork(key, revision)` 只读检查仍有效的中断尝试。原修订上存在 `prepared`、`submitted` 或 `complete` 时，按原恢复状态处理。`unknown` 只有在没有有效后续修订时才允许导入历史。`tool_delivered` 允许独立导入历史，后续工具回执仍由其自身修订承接。

两版 CLI 的旁读器在会话配置目录写入 `flower-tool-progress.json`，字段为 `{pid,request,recoverable,interrupted}`。快照在业务字节交回 CLI 前更新，只在边界状态改变时落盘；新许可先清理旧快照。原始流已经闭合的客户端工具与已执行服务端工具分别归因。大参数沿完整 SSE 帧解析。293 还可由 `POST /transport/interrupted-tool` 提交 `{"request":"<上游响应 ID>"}` 主动唤醒；两版监护线程均可读取同进程、同响应的中断快照。旧 `flower-interrupted-tool.json` 仍按半截工具规则核对。最终恢复依据在原进程退场后写入原修订。

### 3. 交付与计量

相同请求共享一次模型生成，可以从头接回原消息和原工具 ID。重连窗口自最后一个有效读者离开起算 10 秒，覆盖等待首包和慢读已完成回复。缓存已超限或工具组已推进时，拒绝的订阅保持原截止时间。进程级前缀缓存共用 64 MiB 预算，已有连接在预算耗尽后沿有界通道继续读取。

原进程退出且原回复已释放时，源端核对原主体、会话、子代理、环境代次、完整工具声明、历史及已绑定的结果与参数，为本次尝试按原修订取得一次模型提交权。前次替代也明确失败后，调用方后续请求可串行申请下一次恢复；原检查点和已执行工具结果继续复用。已完成的工具结果作为历史交给模型。每次实际生成按自己的调用 ID 保存上报的累计用量，接回响应复用原调用的记录。

公开 SSE 的工具关闭帧是客户端执行边界；原生内部关闭与该边界分别记录。JSON 在整条回复完成之前保持未交付。原进程退场后，原生快照确认没有服务端工具且公开投影尚未交付工具时，可恢复原修订；原生已关闭工具或首帧带完整参数沿同一事实判断。已公开闭合的 SSE 工具、服务端工具及边界不明保留防重。客户端掉线先沿既有响应接回窗口处理，原进程退场后的恢复仍依据真实交付事实。原始流 EOF、内部等待超时和进程退出均先收口首错。

匹配半截工具修订的完整 Claude Code 请求可以原样重试，也可以显式发送 `stream:false` 并降低正整数 `max_tokens`。恢复比较先按原表示和上限还原摘要，再核对完整原请求。模型使用回退请求的实际较低上限。两种返回表示分别索引响应，实际模型提交共用同一原修订的原子认领。

### 4. 错误处理

新工具指令已开始交付且当前修订没有可信的半截中断依据时，返回 `409 outstanding_tool`。原修订仍在恢复或已成功时，重复使用原恢复许可返回 `409 recovery_used`。已确认失败且回执为 `recovery_ready` 时，可认领下一笔恢复。原回复失去可读性后，符合 `recovery_can_fork` 的原样重发可另取一次完整历史执行。原轮准备返回 `409 tool_history_changed`，供网关核对本次完整历史并认领独立工作区。原修订的消费与交付记录保留。

已定位待恢复的原步骤且发送器仅返回通用输入拒绝时，网关返回 `409 tool_recovery_unconfirmed`。原账本已确认发送器进程退出时，网关可用本次完整历史重新准备独立执行。发送器的具体输入错误沿用原状态与分类。

### 5. 场景

同一子代理交回 Bash 结果后，客户端在大回复生成结束时继续读取 12 秒，断开 6 秒后并发重试。两条连接应收到相同的完整消息，模型投递一次。原进程和回复均已丢失时，可在同一子代理增加一次模型投递。若客户端已经交回下一组工具的结果，应从最新回复继续。

例如，恢复轮发布了新工具的 `content_block_stop`，随后在公开 `message_stop` 前中断。原样重发以完整历史启动另一轮生成。直接归还原回执提交权会丢失工具已交付的事实。原修订保持 `tool_delivered`，独立轮使用自己的工作区和回执。

例如，原请求为 `{"stream":true,"max_tokens":128000}`。同一回执遇到已证实的半截工具中断后，可用 `{"stream":false,"max_tokens":64000}` 接续。输出上限上调、替换工具结果或更换模型均按原摘要拒绝。需要修改模型参数时，由客户端发起下一次合法请求。

### 6. 回归

`test_tui_recovery_attempts.py` 覆盖连续失败、并发准备、准备取消、未知提交、重启、旧账本、错误归属和迟到旧修订。`verify_tui_installed_direct_stock.py --case interrupted-agent-tool --interruptions 2` 核对原流断、替代也断、后续成功，7 笔模型与用量、原 Bash 一次和截断工具零次；可叠加原 `--restart-sender-on-recovery`。错误用法是清掉旧消费标记后盲目重投；正确做法是保留事实并核对独立尝试终态。

`test_delivered_tool_allows_independent_history_without_reusing_recovery` 核对运行中防重、旧修订的单次提交、跨重启的 `tool_delivered` 和新修订归属。隔离真 CLI 验收在公开工具关闭帧与终帧之间截断，核对原样重发完成独立生成且保留原尝试状态。

`reconnect_preserves_completed_reply_for_slow_reader` 和 `rejected_reconnect_preserves_idle_deadline` 分别核对慢读与无效订阅。用隔离公开路由验证首包前 JSON、SSE、网关重启、并发恢复、旧发送器提示和撤权。对照原消息 ID、旧工具的实际执行次数、下一轮工具结果和两次生成各自的用量记录。

`verify_tui_cold_history.py --reconnect-tool-stream` 在公开工具续轮交付半段参数后断开。等 6 秒后接回，逐字节核对前六个 SSE `data` 行，再放行余下参数。第二个读者收到第七个 `data` 行并断开后才放行终帧。第三个读者从缓存收到共十帧并逐字节保留已有七帧。以公开请求 ID 核对三个读者的尝试数为 1、0、0，模型累计收件保持为 2。下一合法工具回执再投递一次，过期回执返回 400。

`verify_tui_cold_history.py --interrupted-tool-stream` 验证原回复已丢失时的替代生成。公开读者收到三个正文数据事件后，隔离模型截断原 HTTPS 响应，公开 SSE 返回错误并提前结束。确认原 CLI 退出并重启发送器，约 6 秒后原样重交工具回执。首个读者触发一次原生磁盘恢复，第二个读者在替代流结束前接回，两者得到逐字节相同的十帧、新消息 ID 和同一个下一工具 ID。原工具和下一工具的合成回调各执行一次。四次模型收件分别为首轮、中断的续轮、一次替代生成和下一合法回执。中断续轮记 17 输入／2 输出的部分用量，替代生成另记 19／11 的完整用量，并发读者零尝试。按公开请求、预留、CLI 与模型实收摘要关联，原档与绑定保持，过期回执为 400。此用例的中断点位于下一工具的首帧之前。

`verify_tui_installed_direct_stock.py --case interrupted-agent-tool` 用真实客户端复现原 Bash 结果已提交、下一工具流中断。`--inner-cli-version 2.1.293|2.1.321` 选择账号 CLI；`--tool-stream-boundary partial|native-closed|timeout` 选择半段参数、原生闭合和保持连接后的超时。夹具兼容原样 SSE 与 64000 的 JSON 回退：同表示逐帧核对共享响应，异表示核对原修订单次许可；两者均要求零新增竞争尝试、原 Bash 一次、替代工具一次及截断工具零执行。独立读者接回下一合法续轮并慢读 11 秒。`--restart-sender-on-recovery` 在原中断凭据落盘后重启发送器。

`test_direct_tool_timeout_recovers_only_before_public_execution_boundary` 覆盖公开与原生关闭、JSON 聚合、取消、服务端工具及错 PID。`test_raw_tool_progress_preserves_bytes_and_distinguishes_client_and_server_tools` 使用真实 Node 流核对字节保真、大帧和快照。`test_consumed_recovery_survives_next_tool_offer_and_source_restart` 核对新组推进后的消费事实及子代理隔离。

`test_interrupted_tool_recovery_uses_one_persisted_original_receipt` 核对首帧、半段参数、完整工具、并行组已有闭合项、服务端工具、取消、无效增量和错归属。替代轮再次中断后，原提交事实保持已消费；是否再次恢复由对应尝试的失败终态决定。`test_interrupted_tool_recovery_claim_is_shared_by_source_connections` 核对两条数据库连接只成功认领一次。`test_interrupted_tool_transport_requires_same_open_continuation` 核对私有回执的原响应 ID、进程和工具关闭边界。

`verify_tui_cold_history.py --slow-tool-stream` 复用同一公开工具续轮路径和十帧合成回复。在第六帧读到半段工具参数后，保持原 HTTP 响应打开，放行模型尾帧并在模型写完后暂停读取 11 秒。继续读取同一响应，按顺序核对十个模型数据事件、首帧分配的公开消息 ID、原工具 ID、完整参数和终帧。以公开请求 ID、预留及实收摘要核对一次原生模型尝试。慢读续轮只产生一条 17 输入、11 输出的完整用量记录，前后两条请求分别记 10 输入、8 输出。下一合法回执成功并新增一次投递，过期回执返回 400、零新增。


## V2 直接工具调用的客户端回执

- `tool_receipts(messages, previous, expected)` 在原会话的历史和完整工具组匹配后，按工具 ID 交付结果。
- 上轮登记的 `tool_use.caller` 恰为 `{"type":"direct"}` 时，允许客户端在回传该块时省略顶层 `caller`。兼容只作用于比较快照。发给提供方的请求保留客户端的字段写法及既有缓存策略。
- 原版 Claude Code 会将交错的文本和工具归为先文本后工具。`input_format=claude_code` 的 `tool_receipts` 在登记块全为 `text` 或 `tool_use` 时允许这一归并，文本次序、工具次序及各块内容逐项相同。活跃与持久回执都使用此比较，签名块及普通 Messages 沿各自原顺序比较。模型正文仍由实际发送进程构造。
- 显式 `null`、非直接调用来源、工具 ID、名称、执行参数或签名发生变化时，沿原错误路径拒绝。省略工具输入中的同名业务字段仍属于参数变化。
- `test_tool_receipts_allow_missing_direct_caller_only` 核对正反例。公开接口验收分别使用显式和缺省会话 ID，回填并行工具组并继续下一轮，核对每次成功回填的单次模型提交、工具 ID 及缓存断点。`test_cli_groups_interleaved_read_and_glob_text_before_its_receipts` 核对文本与工具归并的活跃及持久快照，`verify_tui_installed_direct_stock.py --case mixed-interleaved` 验收真实客户端回传。


## 原版 Claude Code 默认工具和消息级控制

### 1. 适用范围

拥有受管 OAuth 账号和 V2 直发许可的原版 Claude Code Messages 首轮与工具续轮。

### 2. 接口

公开 `POST /v1/messages` 沿用原有格式。交互 Mod 的认证私有 `POST /begin` 回执提供本步骤的 `modelOptions` 和 `modelBetas`，与原发送许可关联。

### 3. 协议

- 终端导入从已核验的 `messages` 提取可交互对话。官方引擎出站使用冻结的完整消息、工具原名与 schema，以及本轮请求提供的 `thinking`、`output_config`、`context_management`、`safeguards`、`cache_control` 和 `max_tokens`。官方引擎生成认证、会话归属和计费封口。
- 主会话复用 `cache_control_ttl_rewrite`，V2 原生子代理独立使用 `subagent_cache_control_ttl_rewrite`。网关按原版 CLI 的 `x-claude-code-agent-id` 选用子代理值，子代理仍须通过既有父会话与派发许可校验。`off` 采用 CLI 默认缓存并保留调用方的 TTL。`5m` 和 `1h` 作为 `CLAUDE_CODE_PROMPT_CACHE_TTL` 传入实际发送的独立 CLI，同时应用于协议已有的直接断点。官方 CLI 可用缺省 `ttl` 表示五分钟。
- 普通 Messages 单文本和原生请求均允许无历史断点的首轮，由 CLI 生成断点并沿原账号代理出站。`ColdHistory.from_request` 无需额外提供方参数即可接受该形状。历史或工具已有显式断点时，使用 `DISABLE_PROMPT_CACHING` 保留原位置，保留嵌套工具结果的独立缓存字段。工具续轮沿用原会话冻结的 TTL。独立新子代理读取它自己的预留设置。
- sender 只有在同一轮的准备回执含 `capture_cli_submission_protocol=1` 时，才协商 CLI 私有正文采集。官方直发的准备回执省略此项。Debug 诊断与账号内容采集同时启用时，直发继续经过原代理，账户 TLS 观察沿用原绑定。
- 收到 `dangerous_tool_use` 分类器声明时，受管 Mod 通过官方引擎支持的 `ANTHROPIC_BETAS` 补齐本轮能力。Mod 结束本轮时恢复环境覆盖。每个直发许可确认一次冻结字段和响应。

### 4. 校验与错误

未知消息级控制在准入阶段拒绝。变更原工具 ID 或重复认领沿原回执错误返回。模型生成的文本始终按文本交付。

### 5. 场景

默认 Opus 的最后一行可携带 `system` 和 `effort: xhigh`。外层子代理可用 `thinking.display=omitted` 和保留全部思考的 `context_management`。模型发出结构化 `tool_use` 后，外部官方客户端执行工具，并在下一次请求携带原 ID 的 `tool_result`。带有 `<invoke>` 外观的普通文本保持原样。

### 6. 验收

`test_native_default_opus_keeps_tools_and_system_controls_with_forced_ttl` 核对首轮与 TTL。`verify_tui_installed_direct_stock.py` 的 `--case ttl-bash` 逐档核对两套官方 CLI、一次 Bash 执行、同 ID 回执、设置变更期间的原轮 TTL、无断点首轮与已有显式断点。`--case ttl-agent` 分别一次保存主 1h／子 5m、主 5m／子 1h、双默认，在设置保持不变的情况下核对主轮、子轮、原 ID 父续轮和 TLS 实收断点。两个场景分别传入 `--cache-ttl off`、`--cache-ttl 5m` 与 `--cache-ttl 1h`。

`--case ttl-bash --debug-capture` 在 Debug 与账号内容采集同时开启时，核对官方直发首轮、原 ID 续轮和普通 Messages 首轮的实际投递。

