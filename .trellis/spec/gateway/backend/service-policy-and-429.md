---
applies_to: [services/gateway/src/service/session_policy_block.rs, services/gateway/src/service/gateway.rs]
triggers: [会话策略封禁, 明确429共用决策]
---

# Claude 会话策略封禁与明确 429 共用决策

## Scenario: Claude 会话策略封禁

### 1. Scope / Trigger

- 修改消息或计数入口、上游策略拒答识别、提交边界、会话封禁存储、管理接口及设置时适用。Rust 与 native293 使用同一封禁合同。

### 2. Signatures

- `SessionPolicyBlockService::begin(self: &Arc<Self>, token_id: i64, body: &Value) -> Result<Option<Response>, AppError>`：异步，绑定原始会话身份并执行首次检查。
- `session_policy_block::check_current() -> Result<Option<Response>, AppError>`：异步，复查有效封禁并累计实际拦截。
- `session_policy_block::remember_current(account_id: i64, reason: &str) -> Result<(), AppError>`：异步，持久登记实际拒答。
- `SessionPolicyBlockStore::hit(&self,key:&str,now:i64) -> Result<Option<SessionPolicyBlock>,AppError>`：异步，原子增加有效轮次计数并等待写入完成。
- `GET /admin/session-policy-blocks?state=active&session_prefix=&page=1&page_size=20`；`POST /admin/session-policy-blocks/:id/release`，均使用管理员鉴权。
- SQLite 版本 4：`gateway.session-policy-blocks.4`；新增 `session_policy_block_keys(session_key,revision)` 与历史表 `session_policy_blocks`，定义位于 `store/session_policy_block_schema.rs`。迁移登记、校验摘要及发行来源同步；PostgreSQL 初始化应用同等增量结构。

### 3. Contracts

- 匿名键采用独立域 `flower2api:session-policy-block:v1`、Token ID 大端字节与改写前显式 SID 的 SHA256。上游池映射、诊断开关及换账号不能改变封禁身份；无可靠 SID 沿用原入口行为。新封禁表只保存摘要、模型字段、原因分类和可选诊断关联。
- 开关 `session_policy_block_enabled` 默认字符串 `true`；时长 `session_policy_block_duration_minutes` 默认字符串 `1440`，必须是可安全换算并加到当前时间的正整数分钟。设置保存后热刷新，时长在实际拒答识别时读取；修改不延长已有轮次。
- 关闭功能停止新封禁与本地拦截，历史保留；重新开启后未到期记录继续有效。到期或解除后再次拒答新增一轮。有效期内并发拒答通过数据库事务锁合并，重复拦截仅增加计数和最近命中时间。
- 命中计数的 `UPDATE ... RETURNING id` 使用 `fetch_all` 完整消费唯一ID结果及语句完成，再读取和返回记录，独立连接随即可见计数。SQLite首行可能早于隐式提交，写入完成边界沿[账号创建可见性](settings-accounts-and-pg.md#scenario-创建账号的提交可见性)的同类规则；保持原SQL原子更新和失败停止放行语义。
- 入口检查在账号选择、Hello、排队及遥测激活之前；排队后与真正提交前复查。最终复查必须先于 `AttemptTrace::commit` 和 `SendPermit::submitted`，本地拦截保持零上游调用、零真实 attempt。许可在复查期间保持持有；已有在途调用沿原生命周期结束。
- 仅识别结构化错误、SSE error、refusal 内容块及 `stop_reason=refusal`；`reasoning_extraction`、safeguards flagged、Usage Policy 等匹配限定错误字段，普通回答引用保持正常处理。HTTP 401/429 保留原分类，明确策略拒答不进入账号停用或签名修复重试。
- 响应观察独立于诊断，复用有界解码与增量解析。SSE 拒答在当前帧交付前等待持久写入，原协议字节及 trailers 保留；完整 JSON 在结束观察时登记。观察上下文由响应流持有，不能依赖请求 task-local 在流读取时仍存在。
- V2 兼容发送器已从同一步的原模型 SSE 收到完整空内容拒答时，允许原生 `/end` 回调省略结束原因。仍须核对原步骤标识、模型 `stop_reason=refusal` 和完整 `message_stop`。公开 JSON 与 SSE 保留模型原用量。用量和终态字段均以这一模型响应为依据。
- 有效封禁返回 HTTP 400 Anthropic error，`error.type=invalid_request_error`、`error.code=session_policy_blocked`，`error.details` 含 `retryable=false`、RFC3339 `expires_at` 与向上取整的 `remaining_seconds`；封禁查询失败返回本地 503。`count_tokens` 只查已有封禁。
- 列表返回 `items,total,page,page_size,observed_at_ms,counts`；`counts {active,expired,released,all}` 与列表同一 `now`、同一会话前缀，不随 `state` 参数变化，三种状态判定与列表 `FILTER` 一致（聚合 SQL 的 `SUM(CASE …)` 与 `FILTER` 分支须同步修改；`all` 是保留字，列别名用 `all_count`；`SUM` 套 `COALESCE(…,0)`）。`total` 由同一聚合结果按 `state` 取值，与 `counts` 来自同一快照。条目包含匿名会话、令牌/账号摘要、模型、原因、诊断关联、起止及解除时间、本地拦截次数/最近命中与 `active|expired|released`。时间字段为 UTC 毫秒。`state` 接受 `all|active|expired|released`，默认 active；前缀最多 64 位十六进制，page≥1，page_size 为 1–100，默认20。列表仅读取，解除幂等并保留首次解除时间。
- 页面 `/session-blocks` 位于“网关 → 请求记录”下方，设置位于“系统设置 → 会话与调度 → 会话策略封禁”。状态为带计数的分段（封禁中 / 已到期 / 已解除 / 全部记录），计数取接口 `counts`，旧网关缺失时显示「—」。复用共享控件、确认与反馈；错误保留上次记录，离页取消并丢弃旧回包。可见且未读取、未打开解除确认时每5秒刷新；倒计时以 `observed_at_ms` 加本地单调耗时计算，避免浏览器时钟偏差。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 同会话同 Token 有效封禁 | 本地400，计数增加一次，上游调用零增量 |
| 不同 SID/Token，共用上游池槽位 | 各自隔离判断 |
| 发送等待期间新增封禁 | 释放等待资源，零真实 attempt 与提交事件 |
| 普通正文引用政策词、认证或限流错误 | 原分类保持 |
| 查询故障 / 拒答写入故障 | 本地503 / 明确错误或响应体错误，不能宣称封禁成功 |
| 管理未鉴权 / 非法筛选、页码、时长 | 401 / 400，非法设置整次拒绝 |
| 关闭后重开 / 重复解除 / 到期后再次拒答 | 恢复未过期封禁 / 首次解除时间保持 / 新一轮历史 |

### 5. Scenarios and Examples

- 正常：首次拒答创建默认24小时封禁，再次“继续”本地400；管理员从列表解除后可再次请求。
- 边界：请求等待发送期间管理员将时长改为30分钟，随后上游拒答按30分钟新建；已有24小时轮次保持原截止。
- 错误做法：使用映射后的上游 SID 建键，或先调用 `trace.commit()` 再检查封禁。正确处理：入口冻结真实会话身份，所有本地复查通过后才记录真实发送。

### 6. Tests Required

- `session_policy_block_lifecycle_and_history`、`session_policy_block_concurrency_and_restart`：固定到期、计数、解除幂等、自然到期、新轮次、跨连接合并及重开持久。
- `session_policy_block_hit_is_visible_to_independent_reader`：连续命中后由独立连接池立即读取相同计数；排队复查用例同时断言 `session_policy_blocked` 与计数，避免其它400响应混入成功证据。
- `session_policy_block_duration_reload_preserves_existing_expiry` 与配置/识别测试：默认值、非法值、进行中请求取最新时长、隔离、关闭、正文与认证排除。
- `session_policy_block_gateway_stops_upstream_requests`、`session_policy_block_queued_request_rechecks_before_send`、`session_policy_block_v3_send_wait_has_no_attempt`、`session_policy_block_query_failure_is_local_503`：真实本地HTTP/SSE拒答、两后端前置拦截、计数入口、队列/发送复查、零上游调用和零attempt、许可回收及查询故障。
- 响应观察测试覆盖压缩/分块SSE及完整JSON拒答，断言原字节保留、诊断关闭仍登记。`session_policy_block_admin_contract` 验证鉴权、参数、设置热刷新、历史、解除前后的 `counts` 及SPA入口；版本3迁移用例保留自定义值。
- `session_policy_block_counts_match_list_filters`：多前缀（`""`、`a`、`ab`、`b`）、`expires_at_ms == now` 计入已到期、已解除优先于到期；每个前缀四种 state 的 `total == counts.<state>`、`items` 条数一致，且 `counts` 不随 state 变化。
- `verify_session_policy_blocks_ui.py` 使用真实前端构建的离线fixture，覆盖1440px/390px、服务器时钟、筛选分页、搜索空态、解除取消/失败重试、读取失败保留、设置直达及字符串保存；完整Rust回归、前端build及数据库定义/发行测试通过。



## Scenario: Gateway 明确429的共用决策

### 1. Scope / Trigger

- 修改 Messages 的转发内核、429 分类、关闭接收后的选号、并发许可或准入截止时适用。V1 和普通转发使用完整的 429 分类。V2 已确认的受管账号 5 小时和 7 天额度拒绝进入同一冷却和换号路径。

### 2. Signatures

- AccountService::handle_rate_limit_with_context返回RateLimitDecision::{Quarantined,RetryOtherAccount,RequestBackoff(Duration),PassThrough}。
- `AccountService::handle_confirmed_quota_rejection(account_id, usage, retry_after_secs)` 接收本次明确拒绝的窗口，返回 `Result<Option<RateLimitDecision>, AppError>`。`AccountStore::record_rate_limit_cooldown` 更新原有 `rate_limit_reset_at`、`rate_limited_at` 和原因字段。
- Gateway私有响应扩展RateLimitResponseDecision(Arc<RateLimitDecision>)保留完整决定；该扩展只在进程内使用。
- GatewayService::prepare_rate_limit_retry(response,account,scheduling,slot_guard,exclude_ids,backoff_retry_ids,last_response) -> Result<Option<Response>,AppError>：Some为立即交付的业务拒绝，None为继续原选号循环，原准入到期返回AdmissionLimited。

### 3. Contracts

- finish_forward_response完成被动额度观察、响应缓冲和分类后，保存完整决定。原有转发与native分支共同执行，不能只传递退避时长而丢失PassThrough。
- V2 在鉴权 sender 的最终 HTTP 429 上核对单值 `x-v3-tui-error-source: managed_oauth_http`，使用同次响应内明确拒绝且具备有效重置时间的普通额度窗口。5 小时与 7 天按共用阈值和优先级分类。过往用量和发送前限流各自保持原处理。
- 冷却写入先于可重试响应进入选号。只对活跃账号写持久冷却，并保留已有的更晚恢复时间。该写入与人工状态、接收开关及工作开关独立。
- PassThrough返回当前429正文及必要响应头，本次请求结束。该分支不新增容量拒绝反馈，账号全局冷却保持原分类合同。
- Quarantined与RetryOtherAccount排除本次账号，释放槽位/凭据活动，保留末次429后重新选号。前者已写入账号冷却，后者保持模型级范围；实际绑定、Token allow/block、Fable门禁及容量规则继续由原选择器与claim/admit裁决。
- RequestBackoff复用原账号软退避，默认10秒，同账号每请求最多一次该类退避重试；再次命中按原规则进入排除分支。等待前释放槽位和凭据活动，V3等待受原SchedulingRequest绝对截止限制，重试不延长预算。
- 选号失败时，已有末次429按原有优先级返回；准入超时和已存在认证排除等分支保持原优先级。分类调用失败仍使用原有排除/末次响应兜底，不伪造业务分类。
- 每次实际提交建立独立job/attempt，身份按当次目标账号重建。签名修复返回的429同样进入共用执行；绑定CAS竞争按原循环重新选号。未知提交、断线、普通400及已交付输出各自保持原错误边界。
- 停接或冷却下，当前请求可以从其完整历史独立生成时，先检查原工具组归属及令牌允许和禁止范围，再让合格的 V1、V2 候选参与选号。原工具回执、活动子代理、摘要和已登记重连继续使用其绑定。原账号的在途回执由原流程收尾。
- 两种内核接力同一独立工具续问时，`ReceiptFork::claim` 按入口主体、会话和请求摘要共用持久认领。`tui_native_turns` 中的已认领或未知提交阻止相同分支再次发送。V1 只记录本次独立生成及交付，后续工具按 V1 的原生完整历史路径转发。重连校验缓存账号和当前生效内核。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 明确429且分类为PassThrough | 返回该次429及正文，本次拒绝之后追加提交为0 |
| 账号容量拒绝 | 原分类写入冷却，排除后尝试合格候选 |
| V2 已确认普通窗口耗额且独立生成 | 保存账号冷却并释放原槽位，按原截止尝试合格候选 |
| V2 429 缺少同次明确额度证据 | 保留原响应及其来源语义 |
| 原账号停接且完整历史已验证 | 独立生成可交给获准且接收请求的 V1 或 V2 备用账号 |
| 令牌范围内所有候选均停接 | 新请求返回 503，模型尝试为 0 |
| Fable模型级拒绝 | 换本次账号，保持模型级状态边界 |
| 临时拒绝 | 同号有限退避重试，等待期间槽位为0 |
| 原1秒准入预算遇10秒退避 | 原期限到达后返回本地429，模型仅提交首次 |
| 退避期间下游取消 | 等待计数及槽位归还，停止后续提交 |
| 候选耗尽或Token仅允许原账号 | 保留并返回末次429，范围外账号发送为0 |
| 提交状态未知 | 原502路径，保持本次提交边界 |

### 5. Scenarios and Examples

- 正常：native A明确容量429后选择B成功，两次attempt的账号身份、源版本和请求UUID分别对应。后续相同会话继续由B承载。
- V2 原账号的工具组已收口时，完整历史可以交给 V1 备用账号生成下一轮。并发重试复用同次执行。原账号和备用账号各自保存真实归属。
- 边界：Fable周用量已达到设置阈值，首次选号直接使用合格备选；原账号未被本轮发送。
- 错误用法：只把RequestBackoff写入扩展，其余429一律换号。正确处理是传递完整分类，并让PassThrough立即返回。
- 错误用法：先持有并发槽位等待10秒，或为重试创建新准入期限。正确处理是先归还许可，再用原SchedulingRequest等待。

### 6. Tests Required

- business_rate_limit_passthrough_preserves_response_without_switching：原有直连和V3调度入口均只发送一次，保留429正文/request-id，账号冷却和槽位符合原规则。
- `tests/native_rate_limit_fixture.py` 驱动 `native_rate_limit_gateway_roundtrip`，覆盖 280/293 两种入口画像和固定 293 发送器，核对 21 组容量、业务 429、额度预过滤、令牌范围、签名修复及原期限场景的发送顺序与归属。
- 在网关目录运行 `python3 -B tests/native_rate_limit_fixture.py --v2`，核对官方 5 小时及 7 天冷却、候选耗尽、停接、跨内核独立续问、并发重连、真实回执与未知提交。断言发送次数、目标账号、冷却字段、槽位和 503 的零模型尝试。
- CCRB_TEST_RATE_LIMIT_ONLY=1运行scripts/testing/cc2api-native.ts：使用登记的280/293实际执行体，普通API与完整原生输入各一次业务429，共四次TLS实收；独立核验CCH，保留request-id及正文，单次attempt且无账号冷却。

