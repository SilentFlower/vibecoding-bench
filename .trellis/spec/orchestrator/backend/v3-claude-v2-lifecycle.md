---
applies_to: [services/orchestrator/**, services/gateway/src/service/tui_*.rs]
triggers: [V1/V2切换, V2后台派工, 思考签名400]
---

# Claude V2 切换、后台流式交接与思考签名恢复

## Scenario: Claude 账号 V1/V2 切换及已运行发送器查询

### 1. Scope / Trigger

- 修改 Claude 账号转发选择、私有 sender 发现、节点检查或账号凭据回执时，核对账号、节点分配和工具轮归属。

### 2. Signatures

- `PUT /admin/accounts/{id}` 单独提交 `request_backend` 与非负整数 `request_backend_revision`。管理视图返回生效值、待切目标、修订、`tui_v2_available` 和 `tui_v2_unavailable_reason`。
- `GET /internal/v3/transport/{account_id}?wake=false` 读取当前发送器。`NodeTransportInspection` 在节点 `inspect` 操作中携带正整数 `transport_gateway_account`。
- `GET /internal/v3/transport/{account_id}?wake=false&tui_rollback_generation=<非负整数>` 核验离开 V2 的归属。代次 0 用于历史无代次登记。响应为 `null` 或 `{scope, predecessors, stopped}`，其中 `stopped` 为布尔值。`scope` 及 `predecessors` 的每项均只含 `account_id`、`environment_id`、`generation`、`release_id`、`endpoint`。
- 账号镜像以 `tui-guard --check` 核验当前节点，以同一程序在发送器分配的 PTY 上启动固定 CLI。探测成功返回 0，隔离初始化失败返回 125。

### 3. Contracts

- 受管 Claude 账号有原生 `native293` 与交互 `tui_v2` 的账号级选择。管理读取只查现有绑定。切入 V2 时，编排确认无运行绑定后可以按需准备该账号。
- 内核选择由网关账号持久值决定。升级、重启、开户、资料导入及重新启用沿各入口既有选择和默认。系统发行和每环境已有管理员策略供应 V2 能力，历史节点直发名单退出运行合同。
- V1 和 legacy 按 `POST /v1/messages` 提交的完整历史转发工具结果。持久工具回执由 V2 交互会话登记和认领。请求选号、终态查询和断线恢复只在当前生效为 `tui_v2` 的账号中匹配受支持的 V2 回执。查询内存中的原回复也要核对账号当前后端。
- 从 V1 切出时，路由读锁和账号活动门禁保护当前 HTTP 请求。历史 V1 回执行退出请求和切换判定。V2 活动轮按原 sender、绑定代次和原回执收尾。V2 新请求按同一账号绑定向受管 CLI 交付完整凭据，模型 HTTPS 仅经该账号代理由 CLI 发起。账号 sender 负责单次许可和连接归属。中央和 SSH 按同批签名角色和当前管理策略准备。
- 回切 V1 时，网关在账号路由和活动门禁内确认原 V2 已排空。存在运行绑定时，核验结果须匹配当前实际空闲的发送器。环境已停时，编排复核同账号环境、执行状态及实际角色，SSH 节点使用 `NodeTransportInspection.verify_stopped=true` 在节点锁内核验。核验通过后，网关按原修订提交已有待切目标，已停环境可保持停止。接单开关继续独立控制新请求。
- SSH 回切所需的跨发行前驱来自同一节点配置、账号、环境和分配修订的已完成维护记录。当前维护为 `rolled_back` 且原账号发行与实际范围一致时，以冻结的原代次和发行查询已完成归档。恢复记录仅提供查询起点，时序和目标发行均须接上实际换版链。
- 已完成节点迁移的原发送器可以接到后续换版。迁移目标的账号、环境、节点和分配修订须与当前归属一致。迁移目标发行须有当前发送器或同一位置的可信换版前驱覆盖，对应代次至少达到迁移目标代次。满足这些条件才公开迁移前的发送器坐标。
- 隔离程序读取运行内核的 Landlock ABI。ABI 2 组合目录授权和进程过滤器保护私有文件，允许 CLI 通过本会话获准写入的文件描述符保存配置与历史。已授权的项目工作区可以共享。ABI 3 及以上使用内核的文件截短权限。
- 原 `NodeInspection`、`BoundIdentityRead` 与 `CredentialStatusRead` 保持现有字段。节点 `inspect` 仅在收到 `transport_gateway_account` 时按 `NodeTransportInspection` 解析。其他请求使用各自原模型。
- 节点的 Unix socket HTTP 中继在首个通过归属校验的请求内初始化证书上下文。一个路由实例共享该上下文。每条请求独立核验节点、账号和分配修订，并随响应或断连释放本次连接和活动许可。

### 4. Validation & Error Matrix

SSH 节点完成更新后，日志中的 `target_account_release` 来自实际准备回执的账号镜像发行。旧日志缺此键时，按原节点 ID、密钥标识、配置修订和目标控制发行匹配已准备回执，再比较账号镜像发行。显式空值或冲突值拒绝。控制镜像和账号镜像可以分批发行。

| 条件 | 结果 |
| --- | --- |
| 外部管理写入缺少修订或修订已变更 | 返回缺少修订或并发冲突 |
| 编排确认账号没有运行绑定 | 普通只读查询返回空。切入 V2 可以请求准备。切回 V1 使用单独的实际停止核验 |
| 回切查询要求唤醒或生效内核已经离开 V2 | 私有查询返回 HTTP 409 |
| 回切时停止状态、实际空闲或历史绑定待核验 | 保留待切目标，之后按原路径对账 |
| V1 请求正在交付 | 等当前 HTTP 请求收尾。待切期间新请求返回 HTTP 429 |
| V2 原轮正在交付或等待工具回执 | 待切目标保留，原 sender 继续处理 |
| V1 工具请求匹配历史 V1 回执 | 按本次完整历史转发 |
| 节点账号、环境、发行或代次证明不一致 | 拒绝该绑定 |
| 已选 V2 缺少 OAuth、代理、所需运行能力或同轮直发回执 | 503 并报告实际准备阶段，模型零次 |
| Landlock ABI 低于 2、规则加载失败或进程过滤器加载失败 | 发送器隔离探测失败。账号切换沿现有未就绪路径返回 |

### 5. Scenarios and Examples

- 正常：在休眠账号保存 `{"request_backend":"tui_v2","request_backend_revision":0}`，编排准备同一账号后由 Gateway 登记已核验的绑定。
- V2 工具续轮进行时保存 `native293`，待原轮收尾后对账生效。切换生效后，携带完整历史的请求进入 V1 的普通转发路径。
- 网关登记第 168 代，节点完成第 171、172 代的换版后重建到第 174 代。节点再次升级失败并恢复原发行时，继续核对两次已完成换版。仅凭中央的停止标记便提交回切属于错误用法。应先查询当前账号的实际停止凭据。
- 账号从本机第 99 代迁到 SSH 节点第 100 代，随后节点完成两次换版。节点换版前驱覆盖第 100 代同一发行时，编排同时返回原本机第 99 代，供网关完成交接。
- 在 ABI 2 节点更新账号镜像后，通过实时就绪检查即可保存 V2。仅凭镜像标签或宿主版本号判断可用会漏掉规则加载失败。
- 兼容：旧节点凭据回执按原模型完整字段比较。扩展字段登记在 V2 专用请求模型，保持凭据查询和身份回执可用。

### 6. Tests Required

- `test_cluster_synchronization`、`test_tui_node_transition` 核对分批镜像、恢复原发行后的已完成归档、运行和停止两种范围，以及节点、分配、发行或代次错配时的拒绝。先迁移再换版须覆盖同发行直接交接、经同位置前驱交接和前驱断链。
- 后台子代理首轮若比父 `Agent.prompt` 恰好多一个 LF，只有同一账号、环境代次、主体和会话的原工具启动回执匹配子代理 ID 才能接入。先来的子轮复用有界回执等待。仅比较签名时兼容这一个字符。`test_background_child_receipt_accepts_one_cli_line_feed` 覆盖回执晚到、额外空格、双换行、CRLF 和重复提交。

- `verify_tui_sender_status.py` 核对管理详情只读、休眠双向切换、在途工具续轮和错误绑定。验证关闭接单时已停账号回切后仍保持关闭，以及网关重启后待切状态自动收口，首条合成 Messages 由 V1 处理。
- `native_v1_receipt_gateway_roundtrip` 核对显式及缺省会话下的工具结果重发、两次实际转发与持久回执行数。`old_receipts_do_not_route_to_the_retired_backend` 核对历史回执和 V2 原账号隔离。
- `deploy/flower2api/verify_tui_guard.py` 验证私有配置、共享工作区、终端描述符及初始化失败。兼容性变更须在真实 ABI 2 与 ABI 3 或更高版本分别验证管理端切换、发送和重启后的原历史续写。
- `test_cluster_credential_refresh`、`test_cluster_owner_runner` 核对旧节点凭据与身份回执。`test_cluster_transport` 核对排空时原 V2 路由可用和源隔离后的拒绝。
- `test_status_relay_reuses_ssl_context_and_releases_each_stream` 核对两次状态转发只初始化一次，以及各次收尾。


## V2 后台派工的流式交接

### 1. 适用范围

Claude Code 在父模型响应仍打开时，可能已为完整的 `Agent` 或 `Task` 工具块发起子请求。

### 2. 接口

`WireStep.observe(event)` 在 `content_block_stop` 返回已校验的完整块。`SessionDriver.prepare` 使用原预留截止和取消信号等待归属。回执由 `tool_receipts(messages, previous, expected, *, input_format=None)` 核对。

### 3. 数据合同

派工在公开工具关闭帧前登记。等待首次匹配时冻结所属模型步骤，后续启动回执也须属于这些步骤。同一账号绑定、主体及会话内，已封闭工具组中的唯一精确提示可以认领。多一个 LF、同提示歧义或携带额外协调消息时，以原工具的成功启动回执核对子 ID。协调消息另需匹配原父代理发给该收件人的 `SendMessage` 内容。模型接收完整的原始消息。

当 `Agent` 或 `Task` 显式请求 `run_in_background=false`，且父工具组已封闭、只有一项匹配、子提示仅在末尾多一个 LF、没有额外协调消息时，可独立导入公开历史的原生 CC 请求走 `client-history`。保留原文并使用普通容量。原派工保持未认领。已匹配的后台启动回执优先。未指定前后台、明确后台或同提示歧义仍按原回执核对。

这一独立首轮从入队到预留关闭，在原派工有效期内以主体、会话、子 ID、历史与 `_cc_fork_scope` 的参数识别在途重入。只改 JSON 排版、键序或响应表示时，原请求继续，重复请求沿用 `tui_subagent_ambiguous`。取消后可重试。新系统消息、模型和工具按实际输入处理。后续工具结果由发起调用的子会话及对应的工具组认领。

### 4. 异常

等待中的原步骤取消，后来另一父轮发出相同提示时，旧等待按归属错误退出。新派工保留其启动资格。重复认领和不匹配的准备请求在提交模型前结束。

### 5. 场景

固定版 2.1.293 的父续轮可以把交错的文本归到工具组前。对已识别的该版 Agent/Task 纯文本与工具组合，比较时保持各自的原序，逐块核对文本、工具 ID、名称和参数。含签名或思考块的序列沿原顺序核对。

### 6. 验证

`test_foreground_line_feed_uses_independent_history_and_own_tool_receipt` 核对四并发、普通容量、同一子任务交付一次及下一问。另三项单 LF 回归覆盖组未封闭、普通位满、取消释放、晚到的启动回执、同提示不同 ID 和 JSON 等价重发。

`test_open_group_waits_until_tool_order_is_known`、`test_cancelled_parent_waiter_cannot_move_to_replacement_step` 和 `test_closed_agent_block_and_late_directed_message` 分别覆盖组封闭、同提示替代派工、晚到回执与追加消息。`test_cli_groups_agent_text_without_changing_tools_or_signatures` 覆盖父续轮分组及内容改动。


## V2 思考签名 400 同轮恢复

### 1. 适用范围

Claude V2 的公开 Messages 请求。普通 API 和原生输入使用同一恢复协议，覆盖首轮、工具续轮、SSE 和 JSON。

### 2. 私有接口

- Unix 来源以 `signature_repair_protocol=1` 声明能力。Gateway 的 prepare 使用 `x-v3-tui-signature-repair: 1` 启用本轮，已命中失效历史时使用 `known`。sender 在准备响应确认 `1`。
- 首次完整拒绝可随私有 HTTP 400 返回 `x-v3-tui-signature-repair: pending`。恢复使用空正文 `POST /internal/tui-v2/repair`，沿原 Bearer 和 `x-v3-tui-reservation`，附 `x-v3-tui-repair-attempt`。值为区别于原预留 ID 的规范 UUID。
- 中继仅在 CC 路径放行此 POST，沿原节点、账号、环境代次及排空门禁。成功关联时响应必须回显同一尝试 UUID。明确拒绝使用私有 `409` 和 `x-v3-tui-signature-repair: declined`。私有控制字段由 Gateway 消费。

### 3. 合同

- 只接纳业务响应开始前实际提供方完整返回的 HTTP 400。错误体上限为 1 MiB，须符合 V1 的 `invalid_request_error` 思考签名拒绝判定。sender 核对正文确实可降级，保留原 Unix 连接和活跃预留。
- 账号源按 HTTP 定界核对错误体。声明长度时须读满，分块响应须读到结束块，省略长度的非分块响应以正常 EOF 结束。长度无效、正文截断或读取异常时沿原错误路径收口。`test_model_error_completeness_follows_http_framing` 覆盖上述边界与大小上限。
- Gateway 在原截止内再次获取同账号的发送准入，通过原账号和会话门禁才交付许可。sender 在原绑定内消费一次许可。原进程和同一模型步骤使用冻结的凭据、会话、模型、已组装的请求头和工具账本完成投递。实际 Content-Length 随修复正文计算。文件凭据仍以原快照的到期时间为准。已明确在出站前被拒绝时交付首次签名拒绝。
- 降级只改出站正文。历史 thinking 转成文本，清理 redacted thinking、顶层 thinking 及相关策略。工具字段与工具数值保留。已有 CCH 随最终字节刷新。
- 失败轮释放后，同会话按原生日志恢复时可以合并相邻用户行。认领主轮须匹配最后一个用户文本块的提示摘要与紧随系统消息中唯一独立的当前标记行。
- Gateway 仅在核对第二次实际响应后记录第二条尝试，使用独立 UUID 和 `signature_repair` 原因。收到 2xx 后复用 V1 按真实会话和完整历史前缀保存的摘要。后续命中时首发前降级。诊断采集继续按原授权和脱敏门禁处理。已协商最终 TLS 收集时，原预留将写出观察绑定到该次实际 UUID。两个尝试各自占用原写入名额并独立收口。

### 4. 校验与错误

| 条件 | 结果 |
| --- | --- |
| 本轮取得恢复许可并收到第二次实际响应 | 公开接口交付第二次响应 |
| 普通 400、错误不完整或业务 SSE 已开始 | 沿现有错误或事件流收口 |
| 准入超时、旧组件缺能力或旧中继明确发送前拒绝 | 保留首个 400，待恢复预留按原取消和时限收口 |
| 跨绑定、重复或过期的恢复指令 | 拒绝指令，额外模型投递为零 |
| 发出恢复许可后缺少可核验的提交回执 | 按提交状态未知返回 502 |

### 5. 场景

已有 Read 工具回执的原进程首次收到 `Invalid signature in thinking block` 时，降级后的第二次模型请求保留同一回执。新的 prepare 无法恢复原轮已认领的步骤。恢复指令应沿仍持有该步骤的原预留送达。

### 6. 回归

- `signature_repair_retains_original_source_until_resolution` 验证原连接、错绑定、许可撤销、重复控制和实际发送证据。`v2_repair_preserves_tool_value_bytes_and_refreshes_cch` 核对高精度工具参数和 CCH。
- `test_signature_repair_sends_twice_in_one_claimed_native_step` 核对只认领一次。`test_cluster_transport.py` 核对私有控制头、实际 sender 空正文及远端隔离规则。
- `test_resumed_user_blocks_bind_the_latest_prompt_and_system_guard` 核对失败会话恢复布局、旧提示、旧标记和重复标记。
- 隔离 HTTPS 回环逐次核对固定版 CLI 的真实模型收包、工具回执、原账号与会话、两条诊断及旧组件回退。

