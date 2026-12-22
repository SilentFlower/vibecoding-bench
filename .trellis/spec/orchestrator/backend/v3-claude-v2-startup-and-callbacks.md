---
applies_to: [services/orchestrator/**, services/gateway/src/service/tui_*.rs]
triggers: [V2启动首错, 工具流停滞诊断, V2私有回调双向分段]
---

# Claude V2 启动首错、停滞诊断与私有回调分段

## V2 启动首错与分层等待

### 1. 适用范围

修改交互 CLI 的启动钩子、本机 ready 回调和初始化事件等待时适用。启动阶段的失败必须保留真实模型提交事实。

### 2. 接口与文件

- `_Actor.start()` 建立最长 65 秒的初始化消费期限，受原预留剩余期限约束。
- `_Actor._monitor()` 在原进程启动后等待原生就绪最长 45 秒；提示行、session ready、direct ready 和所需 MCP ready 一起确定初始化完成。
- 两个 `session.start` 钩子通过官方 `$.fs.write(path, text)` 报告 `{at,error}`。`at` 为毫秒时刻，`error` 为本机原始异常。
- 普通钩子使用绑定中的 `startupFailurePath`，文件为 `flower-session-start-error.json`。受管钩子由 `FLOWER_TUI_DIRECT_BINDING` 派生同目录的 `flower-direct-start-error.json`。

### 3. 合同

运行期同样观察独立通知。每个真实发送句柄生成新 `control_id`，原子发布 `$HOME/.claude/flower-control.json`：`{id,reservation_id,deadline_unix_ms,cancelled}`。两个 Mod 从私有绑定读取 `controlPath/failurePath/startupTracePath`；错误文件分别为 `flower-session-error.json` 和 `flower-direct-error.json`，正文为 `{id,at,action,error}`。监护只采纳当前 ID，日志关联当前 claim 的预留。旧通知和迟到通知保持原归属。

普通控制消息先通过原官方 HTTP API。只有明确的发送前 `Couldn't verify your organization's policy` 才等待重验，使用原预留和启动期限。每次等待结束重新核对 ID、取消和剩余期限；下一次调用仍由官方判定。明确组织禁用、真实传输错误和已结束的策略请求及时写入独立错误文件。成功路径没有定时等待。等待不包围整个 hook、模型步骤、工具执行或 `next(e)`。受管 engine Mod 独立分发；其新增绑定字段省略时沿旧协议执行。

失败通知独立于本机 HTTP 回调。两份文件属于本次会话私有目录，启动前和退场时清理；读取沿既有目录、文件权限与归属规则。两份同时存在时按 `at` 保留先发生的原因，后续清理错误沿首错规则处理。

直发 `http.fetch` 钩子与其 fail-closed catch 只注册原 `api.anthropic.com` 目标。本机 ready 回调保留原版 HTTP 的异常，HTTP 状态失败带对应 action 和状态。原始异常留在私有通知；持久诊断只写 `startup_session/startup_direct` 和固定 `reason` 分类，例如 `policy_unverified`、`connection_reset`、`http_status`。

明确错误立即结束等待。已确认未提交时返回 503、私有 `error_source=tui_session_before_model` 和 `before_send=true`，由网关按原绑定消费。初始化完成后解除启动期限。已确认直发 SSE 的等待遵循下文的静默期限，其余事件消费仍等待 120 秒，到期先 `abort(..., stage="stream_wait")` 再回收进程。65 秒保护源内初始化消费，整个事件源进程失联继续沿既有传输期限。

受管 engine 内容变更须随配套账号发行策略供应。热核与受管 Mod 摘要不匹配时，既有 mux 可能选回配套镜像核；发布验收核对实际 `v2_kernel_execution` 的内核和模块摘要。

### 4. 校验与错误矩阵

| 条件 | 结果 |
| --- | --- |
| 明确 HTTP 失败，或暂不可用策略已用尽适用期限，Mod 已写通知 | 监护观察后立即唤醒消费者，模型提交前返回受信 503 |
| 运行期关键回调和 HTTP 失败回报均失联 | 当前 ID 的独立文件唤醒原请求；已领用模型时按原 502 收口 |
| 原生进程存活且缺少必要 ready，旧 Mod 没有通知 | 最长 45 秒原生就绪等待收口 |
| 启动器尚未返回或初始化消费仍挂起 | 最长 65 秒消费等待收口，并尊重原预留期限 |
| 初始化成功后的长推理与工具等待 | 已确认直发 SSE 使用静默期限，工具执行沿客户端和原回执期限 |
| 同会话残留旧通知 | 本轮启动前清理后再读取本次通知 |

### 5. 场景与纠正

原版 CLI 跳过失败启动钩子后仍可继续存活。仅等待进程退出会遗漏这个失败；正确处理为读独立通知并及时结束该预留，客户端下一次请求沿原恢复规则继续。

初始化成功后把 45 秒继续计入模型推理，会中断合法长回复。正确处理为就绪条件满足时设置 `startup_complete`，后续使用原事件预算。

### 6. 必需验证

- `test_tui_startup.py`：真实 PTY 监护循环、双钩子首错、旧文件清理、原生就绪与消费层期限，以及完成初始化后的事件预算。
- 两版真实 CLI：启动回调断开和组织策略延迟；核对私有文件异常及公开 503 的零模型收件，再核对下一次同窗口请求成功。
- `test_tui_direct.py` 与网关既有 `session_failure_stage_requires_bound_before_send_fact`：只有已绑定的提交前事实可触发相应网关收口。


## V2 工具流停滞诊断

### 1. 适用范围

修改 Claude Code 2.1.293 受管流式直发的原始 SSE、原生回调、模型隧道或发送器分块读取时，核对这四处的独立进展。

### 2. 接口与日志

- 账号私有 `V3_SENDER_CONFIG` 相邻的普通文件 `tui-stream-diagnostics` 控制启用，缺省关闭。事件源确认新预留时声明 `stream_diagnostics_protocol: 1`。发送器在原 `send` 命令中传 `stream_diagnostics: true`，会话原控制文件沿用该开关，受管 `/transport/offer` 另返回本次原始读流许可 `streamDiagnostics`。
- 账号容器日志 `tui_v2_stream_diagnostics` 以 `reservation_id`、`attempt_id`、`upstream_request_id` 关联。`tui_sender_stream` 在私有分块读错或到期时补记 `read_error` 或 `read_timeout` 和已经读取的分块数。

### 3. 合同

- 原始快照核对实际模型许可、CLI PID 与受信上游请求 ID。回调快照核对 `control_id`、原生轮和步骤以及此次是否发生签名修复。修复再次取得模型许可后使用独立观测。原始流与回调采用合并采样，日志每次预留收尾至多一条摘要，独立读取失败至多补一条。字段采用固定枚举、受信 ID、计数与毫秒时间。
- `raw.message_stop_at_ms` 表示原流收到终帧。`end_accepted_at_ms` 表示事件源完成 `/end` 验证。CLI 收到回执的时间由 `callback.end_ack_at_ms` 记录。`tunnel.to_cli.bytes_written` 统计本地 `drain` 完成的字节量。
- 直发投影确认同次上游 HTTP 200/SSE 后，以公开开流为起点，满 60 秒才允许保活，有业务帧时重新等 15 秒。静默时每 15 秒发送一帧。实际 `message_start` 交付后，每两次 Anthropic `ping` 至少间隔 60 秒，其余时机发送 SSE 注释。
- 自开流或最后一个业务帧起最长静默 30 分钟。注释与 `ping` 只维持传输。到期沿 `stream_wait` 返回流内错误；明确断线或模型失败立即沿原协议结束。工具回执、工具执行及单次模型提交使用各自原有边界。
- Claude Code 2.1.293 会静态检查 Mod 对 `$` 的使用。接收 `$` 实参的辅助函数必须声明在模块顶层，文件写入在钩子的词法作用域中直接调用 `$.fs.write`。修改这条路径时以实际 CLI 成功加载 Mod 为准。

### 4. 校验与错误矩阵

| 条件 | 结果 |
| --- | --- |
| 缺少标记、源能力或实际适用的 CLI 流式直发 | 原请求沿既有路径交付 |
| 上游已开流，工具参数或首个业务帧等待超过 120 秒 | 公开 SSE 保活，业务到达时继续交付原帧 |
| 上游持续发心跳，投影已满 30 分钟没有业务帧 | `stream_wait` 流内错误，原工具边界供续轮核对 |
| 停流或终结 | 源端记录收尾时实际可读的同轮事实，缺失或归属不符的快照对应 `null` |
| 私有流终止符、提前 EOF、读取到期 | 终止符正常收口。提前 EOF 为 `read_error`。读取到期为 `read_timeout` |

### 5. 场景与纠正

工具正常闭合时同时核对原始 `message_stop`、`/end` 的接受时间和后续工具回填。只剩心跳时对照 `raw.last_event_at_ms`、`raw.last_ping_at_ms` 与 `callback.phase`。如果把隧道的写入计数当作 CLI 已交付模型终态，需要改用实际原始终帧和 `/end` 证据。

### 6. 必需验证

- `test_tui_startup` 用单调时钟核对打开 SSE 后的保活、超过 120 秒的大工具参数交付、业务推进后重计静默期限，以及30分钟纯心跳到期。`test_tui_opening`、`test_tui_stream_diagnostics`、`test_passthrough` 与 `tui_sender::tests` 核对半截工具、心跳、原始终帧、回调挂起、快照归属、代理读写停点与本机超时。
- 在断网容器用实际 2.1.293 核对开关两态、工具调用及原回执，并确认停流的两种日志可按预留关联。内核构建须将 `passthrough.py` 与诊断观察器一并收录并校验清单摘要。


## Scenario: V2 私有回调双向分段与首错提交事实

### 1. Scope / Trigger

- CLI Mod 的单次 HTTP 回复边界为 4,194,304 字节，许可请求边界为 4,194,304 字符。大历史与图像回执需要沿原已鉴权回调完整交付，分段大小复用已有的 256 Ki 字符边界。

### 2. Signatures

- `_Actor.chunk_reply(reply)`、认证 `POST /reply {reply, offset}`；调用方为 `tui-mod/hooks/session.js`。
- `DirectModel.permit(payload, *, scoped=False)`、`DirectModel.extra_body(data)` 与 `DirectModel.reply(data)`、认证 `POST /direct/{permit,extra-body,reply}`；调用方为 `tui-direct-mod/hooks/engine.js`。
- `_Actor.abort(failure=None, *, stage="process")` 与 `AccountSource._json_end(writer, handle, status, payload, *, sent=False, error=None)` 沿原私有响应头传递 `error_source`、`before_send`。

### 3. Contracts

- `/begin` 与 `/results` 的 JSON 小回复保持原形；超过 256 Ki 字符时返回 `{reply:<临时编号>, part:<首段>, next:<下一字符偏移>}`。后续 `/reply` 使用同一 actor 回调令牌，返回 `{part, next}`，末段 `next=null`。客户端拼接后只解析和应用一次。末段删除缓存，下一模型步骤清空余段。
- `2.1.354+` 的 `sec-default@builtin` 禁止 `user` 层插件修改 `CLAUDE_CODE_EXTRA_BODY`（仅放行 `appendPlugins` 托管插件）。因此无 preload 版本通过 `flower-direct.json` 置 `manage_env=true`，由 `engine.js` 在 `turn.step`（含 400 签名修复重入，此时 `/repair-history` 仅返回 `{managed:true}`）及 `tool.call`（仅限 `origin=flower-tui-session` 且 `query` 匹配的独立 `WebSearch`）经 `/direct/extra-body` 与 `/direct/reply`（同 256 Ki 字符分片，完结/换轮/中止时清空）读取 `extraBody`/`override`/`betas` 并于 `finally` 还原；`2.1.293` 拒绝 `/direct/{extra-body,reply}` 保持原路径（`2.1.321` 已退役）。
- 小正文沿原 `/direct/permit {url, body}`。大正文沿同一模型步骤依次交付 `{url, body_part:<字符串>, part:<从0递增的整数>, last:<布尔>}`。中间段返回 `{}`。最后一段拼接后执行原完整正文、归属、选项与单次许可核对，返回唯一 `{ticket}`。JS 分段保持 UTF-16 代理对完整，实际 CLI 的 HTTPS 正文保持原值。
- 分段只适配私有传输，公开请求体与版本准入沿原规则。完整拼接前不发放模型许可。源端与两个 Mod 属于同一薄内核产物。
- `abort` 保存首个错误。普通异常记录受控 `stage`、`reservation_id`、`exception_type`、`before_send`。业务正文与异常原文不写日志。`WireStep.claimed` 为假时回报 503、`error_source=tui_session_before_model`、`before_send=true`；已领用时回报 502、`tui_session_error`。已有 `ModelResponseError` 保持原值。
- 发送器只接受同一受信私有控制帧中 `503 + tui_session_before_model + before_send=true` 的未提交事实。网关据此沿 `release_tui_before_model` 归还对应认领。未知状态沿既有防重账本。网关和发送器须配套支持该错误来源。

### 4. Validation & Error Matrix

| 条件 | 处理 |
| --- | --- |
| 大回复跨多段 | 完整重组后应用一次，原数据及消息顺序保持 |
| `/reply` 编号或偏移不属于当前临时回复 | 私有回调失败并保留首错 |
| 许可副本的分段序号或原步骤不符 | 沿私有步骤归属拒绝，零模型许可 |
| 完整正文未通过原许可核对 | 沿原合同拒绝，零模型许可 |
| 受信未提交三元组匹配 | 归还对应认领，原合法回执可重试 |
| 标记缺省、状态错误或 `before_send` 为假 | 保持原账本语义 |

### 5. Scenarios and Examples

- 正常：4.4 MB 图像回执经 `/results` 分段交付；5.3 MB 历史的 `/begin` 回包和 `/direct/permit` 副本各自重组，真实模型仅收到一次完整请求。
- 基础：普通小回复及小许可正文使用原格式；多份大回复使用各自临时编号。
- 错误用法：直接提高 Mod 单包限制，或收到任意 502 就释放回执。正确处理：使用私有分段，并仅根据受信未提交事实归还认领。

### 6. Tests Required

- `test_large_callback_reassembles_independent_replies` 核对 Unicode、转义、并行临时编号、末段回收及小回复兼容。`test_tui_direct.py` 核对大许可副本重组、部分段零许可和原步骤归属。
- `session_failure_stage_requires_bound_before_send_fact`、`test_tui_source.py` 核对私有头的状态与事实组合。`test_first_failure_keeps_submission_stage` 核对首错保留和安全日志。
- 双版真实 CLI 大历史夹具核对双向分段完整性、实际模型次数；`--fail-first-large` 注入模型许可前失败，核对 503、零新增模型收件及原回执重试成功。

