---
applies_to: [services/gateway/src/service/v3_scheduling.rs]
triggers: [v3 API稳定会话, 智能准入, 平滑发送]
---

# v3 API 稳定会话、智能准入与平滑发送

## Scenario: v3 API 稳定会话、智能准入与平滑发送

### 1. Scope / Trigger

- 修改 `v3_scheduling`、`SchedulingStore`、Gateway 最终发送准入、反重力双模型组智能调度与低频额度刷新协调器或管理端调度可视化时适用。`main` 在 `V3_RUNTIME_URL` 或 `V3_DEPLOYMENT_ID` 非空时装配；部分配置缺失仍由传输层失败关闭。
- 平滑发送预算统一接管 API Gateway 的精确 `/v1/messages`（含 CC 与反重力入口）以及反重力的 `generateContent`、`streamGenerateContent`、WebSearch 与重试路径到账号 sender（首轮经 `SchedulingRequest::admit(&account)`，执行期同账号重试经 `SchedulingRequest::admit_retry(&account, deadline)` 并统一由 `permit.submitted()` 记点）。原生 CLI、项目、养号、Hello、count_tokens 和后台独立请求不共享发送预算；非 v3 Claude 保留原调度行为。

### 2. Signatures

```rust
V3Scheduler::begin(self: &Arc<Self>, token_id: i64, session_id: Option<&str>) -> SchedulingRequest
V3Scheduler::begin_with_parameters(self: &Arc<Self>, token_id: i64, session_id: Option<&str>, parameters: &DiagnosticParameters) -> SchedulingRequest
V3Scheduler::begin_with_key(self: &Arc<Self>, key: Option<&str>, parameters: &DiagnosticParameters) -> SchedulingRequest
V3Scheduler::begin_with_quota_group(self: &Arc<Self>, key: Option<&str>, parameters: &DiagnosticParameters, quota_group: Option<AgyQuotaGroup>) -> SchedulingRequest
V3Scheduler::factors_for_group(&self, candidate: &SchedulingCandidate, config: &SchedulingConfig, now_ms: i64, group: AgyQuotaGroup) -> SmartFactors
V3Scheduler::submissions_in_minute(&self, account_id: i64, minute: i64) -> i64
AccountService::select_v3_account(&self, request: &SchedulingRequest, exclude_ids: &[i64], allowed_ids: &[i64], context: &AccountSelectionContext, slot_units: u32) -> Result<SelectedAccount, AppError> // 异步
SchedulingRequest::admit(&self, account: &Account) -> Result<SendPermit, AppError> // 异步
SchedulingRequest::admit_retry(&self, account: &Account, deadline: Instant) -> Result<SendPermit, AppError> // 异步
SendPermit::submitted(self)
SchedulingStore::claim_current(&self, account_id: i64, key: Option<&str>, expected: Option<&SessionBinding>, last_released_at: Option<Instant>) -> Result<SendClaim, AppError> // 异步
```

- `SchedulingStore::claim_binding` 仅保留 `#[cfg(test)]` 供测试预置绑定；反重力生产路径统一走 `SchedulingRequest::admit(&account)`。
- 反重力模型组与刷新协调器签名：`AgyQuotaGroup::{Gemini, ClaudeGpt}`（`for_model` / `as_str` / `label`）、`AgyGroupWindowReading`、`AgyGroupWindows`、`Account::{agy_group_windows, usage_quota_for_group, agy_has_reset_pending, agy_group_exhausted_until, agy_group_usage_limit_reached}`、`SchedulingGroupSummary { label, factors, capacity, quota_exhausted, usage_limit_reached }`、`SchedulingGroupSummaries { gemini, claude_gpt }`、`SchedulingAccountSummary.groups: Option<SchedulingGroupSummaries>`、`AgyRefreshReason::{ResetExpired, ResourceExhausted}`、`AgyQuotaRefreshCoordinator`、`AccountService::trigger_agy_quota_refresh`。
- `SchedulingStore::claim(account_id, interval_ms, now_ms, key, expected)` 是受控时钟验证入口；生产使用 `claim_current`，不能从选号快照传入旧 RPM／旧时间。
- 持久表：`gateway_session_bindings(session_key PK, account_id FK, revision, created_at_ms, last_seen_at_ms, expires_at_ms)`；`gateway_account_send_state(account_id PK/FK, last_admitted_at_ms)`。时间为非空 BIGINT UTC 毫秒，账号删除同事务清理两表并调用 `agy_quota_refresh.forget(id)` 与 `selection_scheduler.forget_account(id)`。
- 管理接口：`GET /admin/accounts`、`GET /admin/accounts/:id` 与 `GET /admin/accounts/:id/scheduling`（返回 `{summary,snapshot}`，AGY 附加 `agy_group_request_usage`）对 CC 与 AGY 统一返回真实 `bound_sessions`、`active_sessions`、`next_send_at_ms` 及 AGY 的 `summary.groups.{gemini,claude_gpt}`；`GET /admin/accounts/:id/scheduling/sessions?page=1&page_size=20&state=all&prefix=` 对两平台同样返回 `{items,total,page,page_size,observed_at_ms}`。复用管理员认证。
- `AccountService::get_account_capacity_info(&Account) -> AccountCapacityInfo`（异步）只读取并发、队列与退避；`apply_scheduling_config(SchedulingConfig)` 替换统一选择器配置，`reload_scheduling_config()` 在启动时加载。独立部署只复用选择器的内存评分，v3 装配后与完整准入共享同一实例。

### 3. Contracts

- 网关在入站正文改写前解析会话。Claude V3 依次读取 `metadata.user_id` 的既有 session ID、`X-Claude-Code-Session-Id`、`X-Session-Id`，保留既有显式键域。反重力 Gemini 读取 `X-Session-Id`，使用独立显式键域。头只接受单值、非空白、无控制字符且最多 256 字节；通用头由网关消费。
- 无显式会话时，使用按平台和版本分域的 SHA256，输入包含 Token ID、入站模型、工具、系统指令和首个有效用户内容。对象键按序编码，数组维持输入顺序，Claude 已知协议块的 `cache_control` 不参与计算。后续轮次、客户端 UA、流式开关和上游身份不参与计算。没有可用的模型或首轮输入时沿无绑定路径。绑定表保存摘要，原协议 `session_hash`、上游池会话及策略封禁键各沿自身合同。
- 硬资格保留 Token 范围、账号状态、真实 5h／7d 控制线、Fable 门禁及既有故障排除。有效老绑定遇到本地并发繁忙、队满、发送等待或超时不迁移；新 v3 路径不再读写旧缓存绑定。
- 新会话先剔除完全无有界容量的账号，再保留人工优先级，组内优先即时容量。没有即时候选时仅进入可容纳且预计等待不超预算的队列；最终真实许可裁决竞争，排队不扣发送名额。
- 普通请求 2 单位、Haiku 1 单位及 `2 × concurrency` 个等待请求的 FIFO 保持。请求租约随并发许可和响应流存活，取消／结束 Drop 回收；不把长流与准入超时混为一类。
- 配置和绝对准入期限在请求开始时冻结。默认 120 秒，可配置 1–120；并发、退避、凭据、池／Hello、环境准备、发送及既有重试共用期限，不重置。实际提交后使用原 TTFB／流生命周期。
- 环境与身份验证完成后才进发送 FIFO；绑定 CAS 与当前发送许可同事务。CAS 冲突回滚预算、释放当前资源并跟随最新绑定；响应结束不把旧账号写回。
- 反重力普通生成先按 Token、模型档位和附件资格筛选，并按 `AgyQuotaGroup::for_model(model)`（`gemini-*` → `Gemini`，`claude-*`/`gpt-*` → `ClaudeGpt`，其余 → `None`）冻结本轮额度组。原生共享额度观测（需合法 `observed_at_ms` 满足 `0 < observed_at_ms <= now_ms`，桶 ID `gemini-5h`/`gemini-weekly`/`3p-5h`/`3p-weekly` 优先于组名 `Gemini Models`/`Claude and GPT models`）显示该组任一有效未来窗口耗尽（`remaining_fraction == 0.0` 或 `remaining_amount == Some(0)`）或达到 5h/weekly 用量控制线（`agy_group_usage_limit_reached`）时，普通生成跳过该账号（包含原黏性绑定；工具回执续轮 `receipt_account.is_some()` 豁免）；可接单候选全被额度耗尽或用量上限阻断时返回本地 429，过期或未知额度沿原资格判断。
- 反重力已解除 `SchedulingConfig::for_account` 对额度与重置权重的屏蔽：选号与 `factors_for_group` 共用全局 `weights[1]`、`reset_weight` 与 `reset_window_weights`，经 `Account::usage_quota_for_group` 与 `reset_factor_for_group` 按模型组独立投影（无有效模型组时回退 `remaining=0.5`、`Unknown` 与 `reset=0.0`，忽略 CC 顶层窗口）。
- 可接单档位内优先使用仍具备资格的原绑定。原账号临时繁忙时等待其并发与平滑发送许可，暂停接单时返回 503 并保留绑定。新候选由 `rank_agy_candidates` 读取真实 `store.next_send(account.id, send_interval_ms(account.rpm_limit))` 传入 `SchedulingCandidate.next_send_ms`；准备凭据及传输后在请求截止时间内统一调用 `timeout_at(admission_deadline, scheduling.admit(&current))` 完成绑定 CAS 与发送 FIFO，并在真实提交边界调用 `permit.submitted()`（覆盖首次生成、WebSearch 与重试路径）。CAS 冲突释放候选资源，在同一请求截止前重新选号；`update_agy_fields_locked` 变更 `rpm_limit` 时调用 `selection_scheduler.account_updated(id)` 唤醒等待者；已核验的工具接续或重读沿原工具轮账号和许可处理。
- 反重力低频事件/到期驱动刷新：禁止对反重力开启高频定时拉容器轮询（`auto_poll_usage` 仅用于 CC）。当 `UsagePollerService`（`PollMode::ResetWindows`）扫描到活跃 AGY 账号存在 `agy_has_reset_pending(now)`，或 `gemini.rs` 收到上游 429 `RESOURCE_EXHAUSTED` 时，调用 `AccountService::trigger_agy_quota_refresh(account_id, reason)` 异步刷新；由 `AgyQuotaRefreshCoordinator` 保护：全局并发上限 2（`Semaphore::new(2)`）、单账号 `in_flight` 防重入、独立冷却（`ResetExpired` 300 秒 / `ResourceExhausted` 180 秒，且仅在取得全局名额后记录启动时间，满载被拒不污染冷却）、`AgyQuotaRefreshLease` RAII 释放名额与状态；后台任务执行前复核 `system_update::admission()`、账号 `Active`、`work_enabled`、`credential_state.phase == "ready"` 及（到期触发时）`agy_has_reset_pending`。
- 取得发送行写锁后读取账号表当前 RPM 并采样时间。间隔 `ceil(60000/RPM)` 毫秒，非正值不限；绑定 CAS 后、提交事务前记录认领时间。等待不持数据库锁，不积攒空闲名额或分钟补发。
- `SendPermit` 持有公平队首至真实提交记点，释放时保存单调时钟；下一裁决同时检查持久时间和真实已过间隔。不能把数据库／提交准备耗时抵扣后一个请求的间隔。已认领但取消／发送失败保守消耗名额，不生成假提交点；空闲队列至少保留最大间隔 60 秒后才可回收。
- `AccountService::update_account`／`update_account_options` 成功保存后通知对应发送队首；等待者重新读取 RPM，支持调低和调高，但原截止时间、协议身份快照不变。仅重新传入旧 `Account` 不能覆盖当前 RPM。
- SQLx Any 读取这些整数时使用 `CAST(... AS TEXT)` 再严格解析 i64，表中仍保存 BIGINT；SQLite 的运行时 INTEGER 可能经 Any 按 i32 映射，不能仅用 Rust `get::<i64>` 假定完整毫秒。分页排序使用底层数值列，不能按文本投影排序。
- 绑定闲置 TTL 为 60 分钟。独立维护循环每分钟按当前 revision 批量续租活动绑定，不推进最近活动；读取不续租。过期清理批次上限 200、每轮最多 50 批；旧版本不能续租或覆盖新版本，重建 revision 不复用。
- 智能因素为可用负载、有效剩余额度、真实健康、首输出延迟，均高分优先。`Account::usage_quota(now: i64) -> UsageQuota` 为评分和后台重置扫描共用投影；`remaining` 取有效普通 5h／7d 剩余额度的最小值，缺少有效观测时为 0.5。合法未来 reset 或明确 `utilization=0` 且 reset 缺失／null 的窗口参与评分；非法资料保持未知，过期窗口等待新观测，不直接推算满额。
- `factors.quota_state` 为 `unknown/reset_pending/observed`：存在合法已到期窗口即为 `reset_pending`，其余有效窗口仍可参与评分；没有到期窗口且存在有效观测为 `observed`，否则为 `unknown`。管理页区分待自动刷新与尚无有效观测，前端以可选字段兼容旧响应。未知健康与首输出延迟均从 1.0 满分起步，让冷启动账号获得真实反馈机会；未知额度仍为 0.5。初始失败率为 0，首次成功健康为 1.0，首次普通失败健康为 0.8，首次容量拒绝健康为 0.6；后续沿既有 EWMA 与时间衰减更新。真实终态反馈复用现有观察器，HTTP 200 SSE 错误不算成功，用户输入错误、取消、本地拒绝和采样缺失不污染健康，不主动探测模型。
- 首输出从准入后真正提交的 `AttemptTrace::commit` 开始计时，取已有有界解码观察器第一次看到的非空文字／思考 delta、工具参数 delta、有效文本／思考块或带有效 id/name 的 tool_use／server_tool_use；忽略头部、心跳、元数据、空白和签名。非流式 message JSON 在完整解析后记点。仅成功且完整并观察到有效输出时更新延迟；失败、取消、不完整、无输出或无诊断不能用响应头补值。
- 请求开始时冻结 `model/thinking_type/thinking_budget/effort/stream` 白名单事实，缺失保持未知；每账号最多 64 组成功延迟 EWMA，淘汰最近采样最旧组恢复未知满分基线。实际选号只读取同组，管理页 `factors.latency` 为全部成功首输出的账号汇总，文案必须说明区别。账号级普通健康继续按账号共享；反重力上游 429 `RESOURCE_EXHAUSTED` 容量拒绝按 `AgyQuotaGroup` 独立计入该模型组健康分（并与账号级健康分相乘），避免跨组污染，仅由同组后续成功或十五分钟半衰期恢复；5 分近优轮换不变。
- `AttemptDiagnostic.first_output_ms: Option<u64>` 为新增可选 JSON 摘要；历史缺失为 None，不迁移、不回填。原 `ttft_ms` 保留响应头耗时语义，不改变历史与上游遥测载荷。
- 默认四项权重 `1/0.8/1/0.5`；健康普通 EWMA 0.2、容量拒绝 0.4、失败半衰期 15 分钟、延迟尺度 10 秒。智能近优差值 0.05 内按稳定账号 ID 轮转；所有选号统一智能评分，响应 `config.mode` 固定为 `smart`。旧排序、阶梯评分、旧权重缓存及 `scheduling_score/scheduling_detail` 已退役，容量统计独立保留。
- 重置偏好仅采用合法未来普通窗口，单窗口 `h/(h+remaining_seconds)`，`h=周期秒数/7`；按 5h／7d 窗口权重平均，缺失周期贡献 0。重置主权重或窗口权重全零时关闭，基础分按原四因素加有效重置权重归一化。
- 排队主权重仅在候选都需要等待时参与选择，即时候选只用基础分。启用时运行负载使用 `1/(1+active_units/max_units)`，排队与发送等待独立计分；关闭时复用原负载公式。并发等待按 `max(active_units+queued_units+request_units-max_units,0)/max_units*service_ms` 估算，和容量快照中的发送等待取最大值，等待偏好为 `1/(1+wait_ms/10000)`。
- `service_ms` 来自同组完整成功终态的总耗时 EWMA，与首输出独立；总耗时小于首输出或样本不完整时不更新。无同组服务耗时且确有并发等待时，按运行／排队压力与已知发送等待回退，估计毫秒为 null。服务耗时复用每账号最多 64 组的现有表；查分读取内存，缺样本不等待。
- 新摘要包含 `reset/queue/wait_score/estimated_wait_ms/wait_basis`；`score` 为基础分，`wait_score` 为等待排序分，`wait_basis` 为 `pacing/sampled/pressure`。管理端等待估算为账号汇总，实际选号限定请求参数分组；未知时长与压力回退明确展示。

| 字符串 setting | 默认 | 校验 |
| --- | --- | --- |
| `v3_admission_wait_seconds` | `120` | 整数 1–120 |
| `v3_smart_weight_load` | `1` | 有限数 0–10，至多一位小数 |
| `v3_smart_weight_quota` | `0.8` | 同上 |
| `v3_smart_weight_health` | `1` | 同上 |
| `v3_smart_weight_latency` | `0.5` | 同上 |
| `v3_smart_weight_reset` | `0` | 同上；重置偏好主权重 |
| `v3_smart_weight_queue` | `0` | 同上；仅等待选择生效 |
| `v3_smart_reset_weight_5h` | `1` | 同上；5h 重置窗口贡献 |
| `v3_smart_reset_weight_7d` | `1` | 同上；周重置窗口贡献 |

- 默认值由 `V3_SCHEDULING_DEFAULTS` 共用；更新在设置锁内合并、整体校验、事务保存，再原子替换已校验快照，不能二次读库使并发更新回退。有效主权重总和必须大于 0；仅排队权重启用时即时候选等偏好轮转。
- `SettingsStore::ensure_scheduling_defaults()` 在启动时事务补齐缺失键，保留管理员新配置，并清理 `OBSOLETE_SCHEDULING_KEYS` 中的旧模式与三个旧权重。管理 GET 隐藏、PUT 忽略废弃键；冻结迁移基线保持原定义。
- 账号列表新增可选 `v3_scheduling`／`v3_scheduling_error`，详情 `summary` 包含 config、factors、capacity、绑定／活跃会话、无当前绑定请求、各阶段、下一许可及（反重力可选）`groups.{gemini,claude_gpt}`。`capacity.reason` 为 `ready/concurrency/pacing/queue_full/wait_budget/pending_submissions/account_unavailable/quota_exhausted/usage_limit_reached`；无准入容量或前方有准备请求时不得显示 ready。反重力账号的顶层 `factors` 取已有有效观测组中较低分一组（均未知时回退中性摘要），顶层 `capacity` 沿两模型组更严格准入原因（`quota_exhausted` 优先于 `usage_limit_reached`）兼容旧读取方。
- `snapshot` 含 observed/history_available_from、截断／丢失标记、独立 60 秒提交统计、当前请求与真实提交事件。事件最多 5 分钟、每账号 500、全局 10000；重启有历史缺口，不补造过去或未来点。实心点是 Gateway 发起 sender 提交，空心点是预计最早许可，不能宣称供应商已接收或未来已预订。
- 会话分页 page≥1、page_size 默认 20／最大 100，state 为 all／active／idle，prefix 为最多 64 位十六进制。只返回匿名摘要及时间、阶段，不返回正文／原 SID／revision／凭据。绑定会话、不同活跃会话、请求及上游 Session 池槽位分别统计；同一会话可同时有多个阶段请求。
- 管理读取无调度副作用，不续租、消费许可或唤醒环境。详情沿用 5 秒刷新，仅打开且页面可见时读取；关闭／隐藏取消，防重叠和旧响应覆盖。失败保留原快照并标记陈旧，倒计时在浏览器递减且标为预计。会话总数缩小致页码越界时，同轮最多回读一次第一页，成功后一起更新页码与数据；归零保持第一页。
- 不改官方缓存参数、正文前缀、上游池、TLS／身份冻结或原始压缩／流字节；既有实际重试均过发送闸门，不新增重试次数／迁移条件。两个新增主权重归零可回到基础智能排序；完整回退使用旧构建并保留增量表。此合同不等于官方账号安全阈值或缓存命中保证，也不包含多实例全局并发调度。

> 错误矩阵、场景示例与必需测试见 [service-v3-scheduling-tests.md](./service-v3-scheduling-tests.md)。
