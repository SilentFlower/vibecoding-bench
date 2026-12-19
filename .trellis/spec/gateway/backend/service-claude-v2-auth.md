---
applies_to: [services/gateway/src/service/tui_*.rs, services/gateway/src/service/oauth*.rs]
triggers: [Claude V2 OAuth文件, 组织策略启动读取, 公开会话标题, 提示建议归属]
---

# Claude V2 会话 OAuth、组织策略与辅助能力归属

## Scenario: Claude V2 的会话 OAuth 文件与账号刷新

### 1. Scope / Trigger

- 适用于受管 Claude V2 的文件凭据、私有发送协议、账号级 OAuth 刷新、会话网络隔离和运行副本归档。

### 2. Signatures

- `GET /internal/v3/transport/:account_id?tui_oauth_profile=true` 使用原内部鉴权。编排可为同一唯一绑定的 OAuth 账号返回 `tui_oauth_profile`。
- Gateway 向已鉴权 Sender 的 prepare 提供 `x-v3-tui-oauth-file: 1`。Sender 同其事件源协商后回显该能力。提交私有头使用相同名称和 Base64 JSON，事件源通过 `oauth_file_len` 与独立的最多 8192 字节 JSON 帧读取。
- SQLite 迁移 `gateway.tui-oauth-refresh.15` 与 PostgreSQL 初始化创建 `tui_oauth_refresh(account_id, refresh_sha256, rejected_access_sha256, pending)`。账号主键外键级联删除，`pending` 为 0 或 1。
- 文件模式启动 `tui-guard --oauth-loopback <port> <fd> <home> <mod> <program> ...`。`fd` 是当前事件源传入的一端 Unix `SOCK_SEQPACKET`。

### 3. Contracts

- 快照包含 `access_token`、`refresh_token`、`expires_at`，可选 `subscription_type`、`rate_limit_tier`、`profile`。令牌和毫秒到期时间来自同一持久账号版本。`profile` 保留原账号的 scope 与扩展元数据，排除该原档案的 `accessToken`、`refreshToken`、`expiresAt`。未保存原画像的账号使用 `user:inference`。
- 账号、环境、代次、主体、会话和预留共同约束发放。事件源在原生 HOME 原子发布 0600 的 `$HOME/.claude/.credentials.json`。有效快照完全相同时复用；工具回执只有文件可用后才交给原 PID。受管事件源在发放直发许可和开放 CONNECT 前重验快照到期时间。
- 文件模式的 CLI 禁止直接 TCP `connect` 与绕过 `connect` 的网络发送路径。可信事件源线程只连接该 actor 自己的 `127.0.0.1` 端口。同轮官方进程仅能为已认领的 Messages HTTPS 通过回环 `CONNECT` 连接本账号代理。其它目标或连接归属错误返回 403。账号的 Rust Sender 和 Gateway 刷新路径保持正常出站。
- 账号层独占 RT，沿账号刷新锁和五分钟临期窗口。发送前原子持久化 RT 摘要。已确认成功时，在同事务写入新凭据并清除原标记。结果未知时保留标记并停止使用同一 RT，包括旧账号和 Gateway 重启后的请求。
- 结束或重建会话时清理运行副本。两个归档形态均排除原生会话的完整凭据文件及原子写盘残留。敏感私有字段仅把凭据交给已认领的事件源。日志、诊断和采集屏蔽凭据原文。
- v1.45.0 受管 V2 只允许真实交互 CLI 持有模型 HTTPS。账号私有 HTTP 发送拒绝旧代发标记。直发许可、模型状态和当前步骤按同票据核对。历史 `request_to_account_sender` 和旧 TLS 快照沿原来源读取。
- 已通过直发发给模型的签名拒绝按同次响应交付。账号恢复仅确认同一绑定下曾观察到的有效签名历史。受管直发步骤至多一笔模型 HTTPS。
- 输入计划在账号认领工具或模型许可前确认。当前文本缓存、无法原样粘贴的图像、错误工具结果图像、消息级 system 和未经核验的签名历史用独立 422 错误码。合法历史、工具声明缓存和上下文管理走原生请求。顶层思考按平台规则归一后，由当前模型的同一原生计划核对和提交。
- 混合发行时，V2 新轮只对当前账号发行的发送器准入。宿主滚动记录授权的旧本机绑定仍可读回。原工具回执继续按主体、会话、工具组和绑定认领。原轮排空后，Gateway 根据编排提供的前驱证明采用新代次。
- 已生效 V2 且有原登记、无待切后端的账号，沿既有 `POST /admin/accounts/:id/native-preparation` 默认就绪通知安排后台交接。网关启动即补查，之后每 15 秒补偿。当前发行的实际发送器空闲时才交接。编排给出的已完成前驱可覆盖多个发行，同一账号、环境、发行及位置的早期代次可推进到该前驱。
- 后台与新轮复用原工具回执检查和绑定修订比较写入。后台持有账号配置许可和路由写锁，实际探测与中央维护活动分开，写入前取得开放准入。交接成功后账号详情按新登记返回 `tui_system_prompt_policy_available` 和原来保存的 `client_system_prompt_policy`。
- V2 回执后台每 5 秒分批扫描。仅同一批内同账号、后端修订及原回执绑定完全一致的在途查询共享只读绑定查找。每条回执以自己的主体、会话、工具组和前驱代次独立请求发送器状态，实际收口按当前修订及名额比较写入。
- 连续证实同一修订的未领用工具组已停放时，后台复核间隔依次为 5、10、15 秒。发送器就绪或响应退场通知唤醒该账号已降频的记录，后台探测仍按 5 秒最小间隔执行。通知丢失恢复正常分批扫描。工具回填、手工对账和节点切换各自核验实时归属。已领用、送达未知和普通等待沿正常巡检。

### 4. Validation & Error Matrix

| 情况 | 行为 |
| --- | --- |
| 已协商的文件帧无效、错绑或与原工具进程模式冲突 | 提交前拒绝。原模式或原回执按现有生命周期收口 |
| 本轮写盘失败，原工具尚未交给 CLI | Sender 返回 `oauth_file_before_model`，Gateway 可归还原工具回执 |
| 本轮快照已经到期 | 真实模型发送前拒绝 |
| 真实 Sender 确认受管模型 401 | 对同一 AT 持久记下拒绝后交付原 401，账号换票在后台完成 |
| RT 交换结果未知 | 持久阻止重用该 RT。新授权可恢复同账号后续发送 |
| CLI 连接到其它目标或回环代理通道已关闭 | 连接操作报错，现有会话期限继续有效 |
| 前驱缺失、账号原轮仍在途或中央暂停接单 | 账号保留原登记。可证明且空闲时后台重试，前驱缺失在账号详情显示 `binding_unverified` |

### 5. Scenarios and Examples

- 正常：两条会话同账号临期只交换一次 RT，各自以新凭据和原 PID 接续工具。独立账号分别持有自己的文件和发送代理。
- 基础边界：旧组件协商不提供完整文件模式。原 AT 模式的活跃轮继续原协议，完整文件模式的活跃轮要求原协商条件。
- 账号环境重建并就绪后，Gateway 在零模型请求时交接，刷新账号详情即可编辑原提示词策略。即使当前发送器报告就绪，跨发行或位置的交接也须使用编排核验的前驱。
- 错误用法：收到 401 后重发已提交的模型轮，或者在结果未知时重用 RT。正确处理是交付原 401 并由账号层恢复后续轮次。

### 6. Tests Required

- 账号快照、Sender 私有帧和工具回执用例核对多账号绑定、AT/RT 一致性、时钟边界、文件复用与单次发送。
- `deploy/flower2api/verify_tui_guard.py` 用原生和 ABI 2 兼容路径验证串联回环、直接连接失败、地址/端口错配和文件隔离。
- 隔离的固定官方 CLI、真实 Gateway 和两个 Sender 用例覆盖临期、过期、后台慢换票、重启、混跑、旧 Gateway 回切和原进程两次续轮。分段记录首回包、真实刷新、文件写入和模型发送计数。
- `deploy/flower2api/verify_tui_cold_history.py --mixed-release` 用两个版本的真实网关、发送器和事件源验收。隔离编排夹具持续暴露受信旧本机绑定；公开入口核对新轮拒绝、旧轮回执的归属和单次收口，并在新代次核对原生正文及定向采集。
- `deploy/flower2api/verify_tui_mixed_images.py` 使用两批配对的 `verification-control`、`verification-account` 镜像及固定 CLI 安装卷。四个角色容器共享仅回环网络。实际网关、发送器及事件源来自各自镜像。验收证据记录四个实际镜像 ID 和源码修订。
- `services/gateway/tests/native_rate_limit_fixture.py --v2-binding` 验证零模型请求的启动补偿与就绪通知、中央恢复接单后交接、原工具轮保留、重复通知、前驱不足和提示词原值读回。
- `deploy/flower2api/verify_tui_cold_history.py --failure-boundaries` 在真实 V2 新轮的账号代理握手和隔离模型收件后分别断开连接。核对模型投递次数分别为零和一。后续独立新轮成功一次，采集正文对应真实 CLI。
- `deploy/flower2api/verify_tui_cold_history.py --reconnect-tool-stream` 在隔离模型发送工具续轮首段后断开公开 SSE。六秒后接回仍在生成的响应，再次断开后读取已保存的原响应。核对相同消息和工具 ID、两次重读零模型投递、新工具回执收口及旧回执拒绝。
- SQLite 与 PostgreSQL 迁移测试覆盖历史记录、同一 RT 重复发送保护和同 RT 刷新成功后的状态清理。


## Scenario: Claude V2 官方组织策略启动读取

### 1. Scope / Trigger

- 受管 Team、Enterprise 账号在原版 CLI 启动时读取组织策略、账号资料及托管设置。策略加载完成后，CLI 才允许插件的本机 HTTP 回调。
- 修改 V2 预加载、回环 GET 或代理准入时，核对该启动读取与模型单次许可的独立归属。

### 2. Signatures

- `GET /policy-limits`、`GET /oauth-profile`、`GET /managed-settings` 是原生 actor 的私有回环入口，由 `DirectModel.policy(http)` 接收。
- `tui_sender_launch.startup_proxy(reservation)` 返回本轮代理 URL 与配置身份复核函数，供锁外读取与使用点复核配合。
- 原请求保留 `Authorization: Bearer <当前 AT>`，另携带 `X-Flower-Policy-Bearer: <本 actor 的 direct.bearer>`。
- 新预加载逐请求增加 `X-Flower-Startup-Permit: 1`，本机回复 `{tunnel_bearer: string}`。启动 CONNECT 使用 `Proxy-Authorization: Bearer <tunnel_bearer>`；这些字段仅用于本机控制与隧道握手。
- 受信预加载只转交 `api.anthropic.com` 的 HTTPS GET，端口为缺省或 443；三条官方路径依次为 `/api/claude_code/policy_limits`、`/api/oauth/profile`、`/api/claude_code/settings`。请求路径匹配 `STARTUP_READS` 的固定映射。
- `python3 deploy/flower2api/verify_tui_startup_policy.py --gateway <隔离网关> --version 2.1.293|2.1.321` 在断网账号容器运行完整回归。

### 3. Contracts

- 策略读取可先于 `/ready`、`/direct/ready` 和原生模型步骤。它核对原 CLI 进程的源 socket、会话密钥、当前 AT、原预留及凭据期限。
- 出站代理来自同一预留的 `launcher.startup_proxy`。每个启动 GET 在锁外只核验本连接一次 peer，独立 CONNECT 各自核验；进程表扫描、配置正文与受管 hook 摘要在锁外读取。使用点重验真实 Popen、claim、AT、期限及配置 dev/inode/ctime_ns/mtime_ns，代理代次交错时重新读取当前配置。连接复用后的下一 GET 重新取得当次许可。`startup-https.cjs` 经本机 CONNECT 转发 TLS 字节，CLI 自身建立和持有 HTTPS；原路径、查询、响应和条件缓存沿原客户端处理。
- 同配置的启动读取可复用 TLS，每个 GET 仍核对当前 AT、原 CLI 与预留。连接缓存键包含原 TLS 选项及代理许可代次；代理配置变化轮换许可并关闭旧空闲连接，在途请求沿原通道收尾。绑定入口或 actor 密钥变化替换私有 Agent。资源属于该 CLI 所在账号与节点。
- 许可等待及异步 CONNECT 阶段取消时结束本机请求和连接；交回 TLS 后沿原客户端取消。TLS 长期连接选项排除握手期的原请求引用。
- 原预加载的旧 GET 模式继续使用已有 curl 转发，端到端响应头和正文按原传输规则交付，空 304 保持空正文。新预加载和 DirectModel 随同一不可变内核交付。
- 该入口不接受可选目标、模型正文或 RT。Messages HTTPS 继续使用原进程、原账号与单次模型许可。
- 官方 API 明确因策略暂不可用而拒绝发送的同一控制消息，可在原期限内等待官方重验；等待结束核对当前预留和取消。控制消息等待与独立失败通知见 [V2 启动首错与分层等待](../../orchestrator/backend/v3-claude-v2-startup-and-callbacks.md#v2-启动首错与分层等待)。成功路径直接继续，组织明确禁用沿官方判断收口。
- `startup-https.cjs` 只为三个 GET 记录固定阶段 `request/permit/permit_ok/permit_denied/connect/connect_ok/connect_denied/response/error`、数值状态及耗时。私有 `flower-startup-https.json` 按当前控制 ID 关联预留。并行同路径请求全部结束且未收到 200/304 时才标记失败。日志排除头、凭据、代理密码和正文。
- 新路径的策略错误和组织禁用沿原 CLI 启动首错通知分类，已确认提交前使用 `503 / tui_session_before_model` 收口，并保留受控策略原因。旧 GET 模式仍使用 `503 / tui_startup_policy`。旧查询的迟到失败只作用于原 claim。
- 启动隧道仅接受 API 443、原进程、原预留和当前代理配置。启动许可保持模型步骤未认领；模型继续使用原逐次许可。默认 OAuth 目标 `platform.claude.com` 继续被 CLI 出口拒绝，实际 RT 交换归账号层。
- 策略快速失败仅针对组织策略。账号资料和托管设置的回复原样交给 CLI，允许它自行处理可选的 403、404 和设置加载结果。它们不能变成代理 CONNECT 拒绝，否则官方启动会产生额外连接重试。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 原进程、密钥、AT 与期限匹配 | 读取真实组织策略，模型许可保持未认领 |
| 外来进程、错误密钥、错误 AT 或过期 | 本机 403，组织策略和模型零次出站 |
| 官方 200 | 原始回复交 CLI，按其真实组织策略继续启动 |
| 官方 304 | 保留 ETag 与空正文，由 CLI 处理原账号缓存 |
| 启动许可用于模型 POST 或其它 CONNECT 目标 | 拒绝借用，模型保持原单次许可 |
| 代理配置、绑定入口变化或空闲连接失效 | 取得当前许可并建立对应连接，保留真实请求结果 |
| 账号资料 403 或托管设置 404 | 转交真实状态与正文，由 CLI 自行处理 |
| 官方 403、坏 JSON、代理失败 | 返回具体启动错误，模型零次 |
| `allow_web_fetch.allowed=false` | 返回组织禁用插件联网的具体原因，模型零次 |
| 失败后提交新会话 | 新预留可以重新读取策略并实际发送模型 |

### 5. Scenarios and Examples

- 正常：Team 账号先读取组织策略，再完成两个就绪回调，随后按原许可发送 Messages。
- 边界：Pro、Max 沿官方 CLI 的原启动条件运行；条件读取得到 304 时沿原缓存处理。
- 错误用法：通过允许任意 `api.anthropic.com:443` CONNECT 来解决启动。正确处理是使用固定 GET 控制通道，同时保留 Messages 许可。

### 6. Tests Required

- `test_tui_control.py` 对两个实际 Mod 核对正常一次调用和零等待、策略等待后成功、取消/换轮/到期、明确禁用、普通传输错误与首错文件。
- `verify_tui_startup_policy.py --policy-delay 6` 用固定 CLI 验证策略晚到后的单次模型提交；`test_tui_startup.py` 覆盖运行期唤醒与旧通知，原生 TLS 用例同时核对阶段脱敏。

- `images/account/test_tui_direct.py`：启动前读取、进程与凭据鉴权、原代理、空 304、ETag、stdin 敏感参数、上游失败、真实组织禁用以及资料、设置的可选拒绝。
- `test_tui_startup_https.py`：真实 TLS、查询参数、逐请求许可、304、可选拒绝、AT 轮换、模型借用拒绝、许可与 CONNECT 取消、代理换代和绑定替换；固定官方 293／321 内置运行时同时验证。
- `verify_tui_startup_policy.py`：两版实际 CLI 各验证 Team、Enterprise、Pro、Max、上游 403／401、组织禁用和失败恢复，核对隔离模型实际投递次数。
- 受管 OAuth 夹具覆盖主动换票、临期、过期、同账号并发、提前 401 和 Gateway 重启；账号实际交换一次、CC 对外交换零次，原工具续轮沿 `live_process`。


## V2 公开会话标题的归属

- 固定 2.1.293 客户端的标题请求具备已知标题系统提示词摘要、单条会话包装和只声明 `title` 的结构化响应。入口核对原生版本、会话、消息形状和空工具集合。模型与预算沿用客户端实际请求。
- 真实转发的标题沿公开会话选择账号，在该账号和主体下使用服务端保留的独立执行键。它有自己的预留、响应和用量，原工具登记、主会话档案和回执仍归原轮。标题继续使用普通发送准入和排空规则。
- 标题开关启用且入口核对成功时，网关在账号准入前本地返回。关闭拦截时，正式 V2 标题沿独立交互 CLI 的原生会话和账号代理发送。
- 调试模式只协商标题入口和组装快照。标题最终 TLS 写出未采集。
- `verify_tui_cold_history.py --interleaved-title` 以从隔离模型导出的真实 CLI 标题请求验证转发、本地拦截、会话池和旧发送器拒绝四种模式。各模式核对模型实收、用量、原档字节及原回执的单次提交。


## V2 公开提示建议的归属

- 固定 2.1.293 的交互入口和 `--prompt-suggestions` 可生成实际建议请求。网关核对同一公开会话、固定客户端来源和完整末条建议指令摘要。前一条消息为 assistant。历史、工具声明和缓存断点保留给模型。
- 真实转发的建议在原账号及主体下通过独立执行键投递，沿用公开会话的账号池映射。账号发送器与会话源须确认独立建议能力。旧组件在投递前返回 503。现有本地拦截返回空建议且不产生模型用量。
- 建议开关启用且入口核对成功时本地返回空建议。真实转发的回复和用量归建议请求。工具块终止建议 SSE，外部工具回执仍归原轮。调试快照保留入口及组装，最终 TLS 写出未采集。
- `verify_tui_cold_history.py --interleaved-suggestion` 通过实际 CLI 请求核对待回执时的建议投递、本地拦截、池映射、旧发送器及模型误出工具。主会话档案和工具登记须逐字节保持。

