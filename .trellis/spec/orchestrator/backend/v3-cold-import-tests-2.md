---
applies_to: [services/orchestrator/**, services/gateway/src/service/tui_*.rs]
triggers: [V2冷导入回归测试]
---

# V2 冷导入测试（二）

> 承接 [v3-cold-import-tests-1.md](./v3-cold-import-tests-1.md)。

### 6. Tests Required（续一）

- `verify_tui_system_session_input.py <固定 CLI>` 在仅回环容器内以真实交互 2.1.293 和 Opus 5.5 核对 `hookSpecificOutput.additionalContext`。`UserPromptSubmit` 的正文由 CLI 加上来源前缀，放在该轮 user 之后、该轮 assistant 之前的 `system` 行。档案保存 `hook_additional_context` 附件，热续轮和从原档案 `--resume` 都保留该位置和一次内容。恢复时新执行的 `SessionStart` 钩子生成带来源前缀的当前轮 `system`，排在重开后新 user 之后。重开进程退出后回读同一 JSONL，核对原前缀字节和新增后缀中的同会话主链问答、`SessionStart` 附件各一次。`last-prompt` 辅助记录单独计数。外部 Messages 原始文本块及指定历史位置仍需独立满足公开输入合同。当前公开追加策略对中途 `system` 的成功形状依赖旧账号代发，保留退役阻塞。
- 当前 V2 的普通 API 在替换和用户提醒下对已测消息级 `system` 返回 422。相同普通正文声明 CLI UA 时，入口按 UA 选用 Claude Code 路由，发送器仍按普通正文处理，模型单次实收保留消息级角色和内容，调用方的身份 metadata 缺失。带合法 billing 和结构化 metadata 的合成对照可保留其原生正文。无 billing 时，规范 `claude-cli` UA 与官方身份块、合法 metadata 的组合可保留客户端 metadata。无 billing 的 `claude-code` 别名对照可完成公开请求，发送器出站省略该 metadata。此对照记录入口策略和账号正文归因的实际边界，消息级 `system` 的新 V2 原生合同保持开放。最终 TLS 写出未采集。
- `verify_tui_cold_history.py --system-policy` 从管理 API 保存并读回动作，按公开 Messages 的模型实收核对三种落点。`--tool-policy` 对照替换和用户提醒的工具往返。`--toggle-pending-policy` 在原工具等待时更改动作，核对回执隔离及原轮指令。
- `verify_tui_cold_history.py --recover-pending-tool` 结束唯一等待中的真实 CLI 并重启其账号发送器。修改账号动作和客户端指令后，原回执仅继续其冻结策略，恢复模型步骤的正文来自真实 CLI。
- 公开首轮和原工具回执的意外状态或断连先写出 HTTP 状态、请求 ID、夹具阶段与隔离模型收件，再在网关退出前读取对应请求的诊断阶段及所属尝试。无响应头时固定原失败时刻，以请求开始所在毫秒为含端点的 `since`，以失败所在毫秒的下一毫秒为排他的 `until`。同一合成会话的窗内记录均为候选，包括失败所在毫秒。上界及其后的记录排除，原 HTTP 状态与原请求 ID 仍为空，候选可为空。失败证据输出到 stderr，原失败仍使验收退出。`test_verify_tui_failure_diagnostics.py` 核对同会话后发请求、同窗多候选、排他边界及空候选。
- `--trace-initial-startup` 复用 `tui_startup` 的单调时钟事件。Linux `v3-verification` 网关和账号发送器均由 `FLOWER_V2_STARTUP_TRACE=1` 打开。通过 `gateway_reservation` 的请求 ID 和预留 ID 关联 `sender_private_send`、`sender_send_claim`、`sender_submission_ledger_lock`、`sender_submission_ledger`、`sender_workspace_bind` 和 `sender_unix_send`。账号侧只写预留、阶段、固定结果及单调时间。提交截止时，外层账本结果可能先于阻塞线程的加锁结果写出。两处均按同一预留区分。搭配 `--recover-pending-tool --recovery-ledger-deadline` 的账本未提交对照或 `--recovery-workspace-rejection` 的提交后绑定拒绝，核对失败阶段、零新增模型投递和原回执可继续使用。
- 公开冷导入夹具在模型连接的工作线程办理 TLS 握手。用 `--initial-idle-model-connection` 在首请求前打开一条未握手的 TCP 连接并保持到公开回包，核对首请求返回 200、模型收件一次及后续工具正常续轮。
- `--trace-initial-startup` 开启当前 V2 源码夹具的启动观测，`--initial-idle-model-connection` 自动开启同一观测。网关用 Linux `v3-verification` 构建。日志记录同一单调时钟下的网关预留、事件源准备完成或拒绝、发送、CLI 起进程和回调、代理接入及模型 TCP、HTTP、完整正文边界。空闲连接和模型连接以回环端口区分。与 `--recover-pending-tool` 同用时，首轮和重启后的合法回执分别记录实际 sender 就绪、公开响应头与请求 ID、模型收件次数及正文摘要。原始失败首先输出，然后保留线程栈及请求诊断，最后独立读取一次 sender 状态。响应头缺失时的诊断记录标为会话候选，客户端取消只说明终结结果。
- `--cancel-before-response-headers [sse|json]` 暂停首轮的真实 CLI 启动调用。公开客户端等首响应头超时后，解除暂停，按原预留核对实际子进程退出、进程名额归还及 sender 恢复为 `active=0`、`idle=true`。记录超时后的启动事件和模型实际收件。同账号、同会话的新问题以另一预留返回 200，隔离模型只收到一次新问题。原公开记录保持 `cancelled/downstream_headers`、HTTP 状态空及零已登记尝试。此用例与已开始交付响应后的消费者取消分开。
- 预留前的 V2 准入拒绝在同一时间线中以公开请求 ID 记录固定分支，预留字段缺省。预留后的准备事件以同一预留分别记录账本读取、本机绑定和准备交换的开始、确认或拒绝，并沿用提交认领、账本写入和工作区绑定事件。夹具故障行记录公开会话、请求正文摘要、响应状态和截至失败时的模型收件摘要。将 `--recovery-readiness-rejection` 与 `--recover-pending-tool` 同用，核对账本权限造成的预留前 503、`tui_readiness_ledger`、零次尝试和恢复权限后一次续轮。此对照与自然 503、首响应头超时分别记录。
- 发送器在向本机事件源发出 `send` 之前同步写入提交账本。账本终态写入沿原预留的单调截止等待文件锁。发送前账本拒绝的私有回包标为 `tui_submission_ledger`，网关记录同名诊断阶段并归还原工具回执。将 `--recovery-ledger-contention` 与 `--recover-pending-tool` 同用，核对持锁两秒后合法回执完成、模型总收件两次、原归档保留。
- 原工具回执的私有发送首包等待与准入共用截止时，网关在原截止后最多再观察 250 毫秒，只接纳同一已鉴权请求中带单值 `tui_submission_ledger` 标记的 429。提交截止和原预留保持不变。缺少明确拒绝时仍按提交状态未知处理。将 `--recovery-ledger-deadline` 与 `--recover-pending-tool` 同用，核对 3 秒预算持锁到回包的 429、账本阶段、零次模型尝试以及释锁后原回执单次续轮。
- 网关在根诊断的 `context.tui_reservation_id` 关联 sender 预留。已鉴权私有响应的固定阶段区分准备阶段的账本读取、源绑定及准备交换，以及提交阶段的预留认领、账本终态和工作区绑定。阶段标记限于单值白名单。工作区绑定在 Unix `send` 之前明确拒绝时归还原回执。将 `--recovery-workspace-rejection` 与 `--recover-pending-tool` 同用，核对 `tui_workspace_bind`、零 attempt、原回执可重新认领以及恢复绑定后仅向模型投递一次续轮。
- V2 私有 HTTP 提交结果未知时，公开 502 的完整响应记为 `transport_error / tui_send_http`，沿原请求保留预留 UUID 和实际观测的尝试数。该边界不生成发送前拒绝采集。将 `--recovery-slow-model` 与 `--recover-pending-tool` 同用，核对模型早于公开 502 收件、请求和预留关联、零已记录尝试、合计两轮模型和一次新工具。已有证据的发送前拒绝仍为 `local_rejected`。
- 私有 JSON 委托证明账号侧交付了有效回包。合成 502 缺少受信模型来源时，根仍保留公开 502，根与已观察的 JSON 尝试均记为 `transport_error / tui_send_http`。尝试的上游 HTTP 状态和模型确认数保持缺省。真实模型 HTTP 502 沿已绑定私有源标记归属上游，保留上游状态和一次确认。用 `verify_tui_http_error_contract.py --path cli --error-type api_error` 与 `--path account --error-type api_error --upstream-status 502` 核对同一公开状态和正文下的两种归属。受管隔离试接的代理、模型及钩子记录是独立验收证据。
- 首次创建工作区绑定仍在锁内原子发布。续轮只读已发布的绑定及工作目录，读取时核对原主体、会话键、UUID 和私有权限。测试在持有提交账本锁时读回既有绑定，同时核对跨主体拒绝及原文件字节。
- 已完成原工具组准备校验的续接预留遇到绑定目录或原绑定文件暂缺时，sender 只读查找并在 Unix `send` 前返回 `503 / tui_workspace_bind`。网关同步归还该认领，保留原账号、主体、会话及源回执修订。还原原绑定后，原回执取得新预留并投递一次。用 `--recovery-workspace-rejection missing-directory|missing-binding --recover-pending-tool --trace-recovery-resend` 核对原字节与修订、首次拒绝零尝试和零投递，以及还原后仍拒绝异主体、异会话和改参。
- 就绪和准备的无锁账本读取若碰到原子替换后已脱离目录的旧文件描述符，沿原调用截止重新打开当前路径。属主、0600、唯一链接及账号环境仍须匹配。写入终态继续在锁内重读。就绪探测按 `tui_readiness_config`、`tui_readiness_ledger`、`tui_readiness_source` 区分配置、账本和本机源失败，准备账本失败仍标记 `tui_prepare_ledger`。
- `verify_tui_cold_history.py --output-effort` 核对四档强度、显式禁用思考及不同 `max_tokens` 的公开入口实收。`--recover-pending-tool` 核对原轮强度与拒绝改写。
- `verify_tui_cold_history.py --history-png` 核对追加、用户提醒两种动作下的原角色、历史图像字节和单次当前问题。
- `verify_tui_cold_history.py --history-images` 在同一旧用户消息中核对 PNG、JPEG、GIF、WebP 的顺序和原始数据。
- `test_tui_independent_history` 覆盖普通/CC新问题的send和新工具offer保留旧修订、旧/新回执分别认领、磁盘重启与一次消费、完成/取消/失败连续12次名额稳定、真实满额保留专用位、同聊天两个waiter分别准入及单独取消、原活动claim与lookup保护。
- `test_tui_cold_history` 覆盖当前/历史/工具结果图片的无标记、缺省TTL、5m、1h，非法标记及后续回执边界。`test_tui_session` 核对普通直发与完整CC的原位模型消息及已归属工具旁追加图文。
- 图片实际编号回归覆盖历史图后新图、仅文字编号历史、9后连续10/11双图、无历史双图及各自后续工具结果。固定293和受支持321的真实回环分别核对图文source、顺序、原工具与单次模型投递。
- `verify_tui_cold_history.py --image-cache-contract` 通过真实网关、账号事件源、固定2.1.293与本地模型回环，对普通Messages和完整CC逐项核对当前图片、工具结果内图及后续历史，完整CC额外核对结果旁的新图文。每笔独立合法步骤模型投递及尝试均为一次，错误工具ID沿原合同拒绝且零投递；新问题发出新工具后，原工具结果仍可交回，原样重复结果复用同一响应且零新增投递。
- `verify_tui_cold_history.py --current-images` 核对本轮九块交错图文、四种内嵌格式、重复 PNG、重复多行文字与边界内纯图片请求的实际模型正文。增加 `--current-image-ending image` 对照图片末块。两种末块均覆盖同进程和 `--recover-pending-tool`，独立比较原始业务块、额外上下文和每条来源文本，并报告原始数组等价性及摘要。九块样本含五张图，首轮及热续轮实收九个业务块、五个 CLI 上下文块和五个附件来源块。末块为文字时多一个 LF。丢进程恢复的该历史行与客户端原始九块逐块相等。交换图片顺序的回执返回 422。夹具还覆盖隔离程序当前 HOME 的目录描述符读取及外部 HOME 拒绝。
- 独立图像补测使用可完整解码的透明 PNG、带 EXIF 的渐进 JPEG、双帧 GIF、双帧 WebP 及重复图块。核对原 MIME、Base64、顺序和上述原始数组差异。像素和字节边界的 18 例包含三种动作的 2000 像素、512000 字节正例，以及 2001 像素、512001 字节在有无顶层 `system` 时的路由和投递。正例各投递一次。超界 `append` 四例各投递一次，保留原 `messages`。另外八例均为 `422/unsupported_parameter`、零投递。
- `verify_tui_cold_history.py --history-tool-blocks` 核对已闭合的两个文本结果块、顺序及原 ID，并完成一次新工具回执。`--history-cache-markers` 还核对重复的工具结果文本上单个嵌套断点的准确位置，以及在线续轮、丢进程恢复和篡改拒绝。
- `verify_tui_cold_history.py --history-empty-tool-result` 用 `omitted`、`array`、`string` 及对应的 `-error` 形状核对模型实收。三种账号动作及丢进程恢复保留已闭合记录。改写历史空值形状后合法回执仍可完成。
- `verify_tui_cold_history.py --empty-tool-receipt` 核对本轮新交回的空结果，包含缺省、显式成功和失败标志。首轮及续轮的标准继续提示计数为 0／1，当前结果逐块与公开输入相等，最终为 `end_turn`。三种账号动作覆盖原进程活跃时的恢复，`--recover-pending-tool --trace-recovery-resend` 覆盖原进程丢失。与 `--parallel-new-tools` 同用时核对空结果与另一条非空错误结果仍各属原调用。异主体、异会话、改参数和重复回执维持 400／400／422／400。
- `verify_tui_cold_history.py --tool-receipt-text-blocks` 分别核对 `implicit-success`、`explicit-success`、`error` 的实际回执，原始数组含重复块及换行。断言模型实收逐块相等、标准继续提示 0／1、合法回执投递一次、重复回执 400。可与 `--history-tool-blocks`、`--parallel-new-tools` 或 `--recover-pending-tool --trace-recovery-resend` 组合，分别核对已闭合历史、同组另一结果和原进程丢失。
- 在该用例同用 `--tool-receipt-nested-cache 5m|1h|default` 核对当前结果第一个文本块的断点，覆盖单工具、另一工具含无标记数组以及丢进程。合法续轮只发一次，内层标记、TTL 及原结果逐块相等。只有当前结果带标记时，核对模型请求的其他位置无自动断点。
