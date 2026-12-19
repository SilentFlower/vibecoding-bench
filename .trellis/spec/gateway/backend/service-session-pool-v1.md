---
applies_to: [services/gateway/src/service/request_session.rs, services/gateway/src/service/prime_poller.rs]
triggers: [上游session池, Session header对齐, 峰值模型预热]
---

# V1 上游 Session 池与峰值模型预热

## Scenario: 账号级上游 session 池

下文 CacheStore 合同适用于 V1 与旧 fixture。正式 V2 的持久绑定与排空规则见[原生上游 Session 池](./service-session-pool-v2.md#scenario-claude-v2-原生上游-session-池)。

### 1. Scope / Trigger

- Trigger：修改账号级 upstream session pool、Claude Code `/v1/messages` session 改写、event_logging 遥测 session、stateful message cache、Redis/Memory cache 状态或 Accounts 管理 UI 时适用。
- 目标：允许多个真实下游 Claude Code session 同时进入 gateway，但限制同一账号在一个活跃 TTL 窗口内发往上游的 distinct `metadata.user_id.session_id` 数量。

### 2. Signatures

- 账号字段：`Account.upstream_session_pool_enabled: bool`、`upstream_session_pool_size: i32`、`upstream_session_ttl_minutes: i32`、`upstream_session_refresh_policy: String`。
- 账号默认值：默认关闭；推荐容量 `3`；默认 TTL `60` 分钟；默认策略 `mapped_request`。
- 校验范围：容量允许 `0` 或 `1..=20`，`0` 等价关闭；TTL 允许 `5..=1440`；策略只允许 `mapped_request` / `owner_only`。
- cache 入口：`CacheStore::resolve_upstream_session_pool(account_id, real_session_id, pool_size, ttl, refresh_policy, allow_insert).await -> Result<UpstreamSessionPoolResolve, AppError>`。
- 状态入口：`CacheStore::get_upstream_session_pool_status(account_id, pool_size, ttl).await -> Result<UpstreamSessionPoolStatus, AppError>`。
- Gateway 入口：`GatewayService::build_upstream_session_rewrite(account, path, body_map, client_type).await -> UpstreamSessionRewrite`。
- Rewriter 入口：`Rewriter::rewrite_body_with_stateful_completion(..., upstream_session_rewrite, ...)`。
- 管理端字段：`upstream_session_pool_active_count`、`upstream_session_pool_capacity`、`upstream_session_pool_oldest_last_seen_ms`、`upstream_session_pool_newest_last_seen_ms`。

### 3. Contracts

- 上游 session 池只影响最终发往 Anthropic 的 Claude Code `/v1/messages` body/header；账号选择、sticky、RPM admission、队列和内部日志仍必须使用真实下游 session。
- 池成员必须来自真实进入 gateway 的 Claude Code session id，不能随机预生成，也不能按时间窗口合成。
- Gateway 必须先完成账号选择、并发槽位和 RPM admission，再解析 upstream session pool；解析结果进入 body rewrite，且必须早于 CCH、`cc_version` 和 `X-Claude-Code-Session-Id` 生成。
- Redis 实现必须用 Lua 或等价原子机制覆盖懒清理、LRU 容量收敛、成员判断、显式映射校验、入池和 TTL 刷新；MemoryStore 必须用 mutex 保持同等语义。
- 首次池满映射按活跃成员稳定排序后用 `stable_upstream_session_hash(real_session_id) % active_count` 选择，并保存 `real_session_id -> upstream_session_id` 显式映射；只要目标仍活跃，成员集合变化不能让同一真实 session 重新取模。
- 容量缩小时必须按 `(last_seen, session_id)` 从旧到新淘汰，下一次 resolve/status 后活跃成员数不得超过当前容量；指向过期或被淘汰目标的映射必须立即逻辑失效。
- `mapped_request` 会刷新被借用 upstream session 的 `last_seen`；`owner_only` 只在真实 session 自己是池成员且发起请求时刷新。
- Redis 或 cache 解析异常必须失败开放：记录脱敏 warn，保持真实 session 发上游，不阻断用户请求。
- 本地 stateful message cache key 必须优先使用真实 session；共享 upstream session 不能让多个真实 session 共用本地 cache 状态。
- 池映射专用分支只在 `real_session_id != upstream_session_id`、即 body session 确实改变时覆盖或补入 `X-Claude-Code-Session-Id`。随后普通 CC 消息可按[有限对齐规则](#scenario-普通-cc-messages-session-header-对齐)更新已有非空头；探针和异常目标仍有明确豁免，不能无条件规范化 admitted/owner-hit。
- 自动 message telemetry 必须从改写后的最终 body 构造 context，使 request/result event 与实际覆盖后的 body/header 使用同一 upstream session。
- 客户端原生 event_logging 只能只读复用已保存且目标仍活跃的 session 映射，`allow_insert=false`，不得创建成员、刷新 TTL 或按当前成员集合临时重新取模；找不到映射、池为空或 cache 出错时失败开放。
- 日志只能输出短 session hash、账号 id、容量、动作和原因，不得输出完整 `metadata.user_id`、完整 session id 或完整请求体。
- Accounts UI 必须同步 `apps/web/src/api.ts` 类型和 `Accounts.vue` 表单/列表展示；保存前可做基础校验，但以后端校验为最终真相。

### 4. Validation & Error Matrix

| 条件 | 期望行为 |
|------|----------|
| 老账号或新账号默认配置 | `upstream_session_pool_enabled=false`，上游 session 保持旧行为 |
| `upstream_session_pool_size=0` | 后端规范化为关闭，等价 `enabled=false` |
| 容量小于 0 或大于 20 | 管理 API 返回 `BadRequest` |
| TTL 小于 5 或大于 1440 | 管理 API 返回 `BadRequest` |
| 刷新策略未知 | 管理 API 返回 `BadRequest` |
| 池未满且主请求带真实 session | 真实 session 入池并作为 upstream session |
| 池已满且新真实 session 请求 | 请求继续，body/header 复用池内已有 upstream session |
| 容量从 5 调小到 2 | 下一次 resolve/status 淘汰最久未活跃成员，活跃数收敛到 2 |
| 已保存映射的其他成员加入或过期 | 目标仍活跃时继续复用原 upstream session，不重新取模 |
| 已保存映射目标过期或被淘汰 | 旧映射失效；主请求可重新映射，event_logging 只读 lookup 返回无映射 |
| Redis pool 解析失败 | 失败开放，记录脱敏 warn，使用真实 session 发上游 |
| event_logging 只有根级 session 字段且无 `events` 数组 | 递归尝试只读映射，不能因为结构不标准而直接绕过 |
| event_logging session 无映射或池为空 | 保持现有遥测改写行为，不创建池成员，不阻断请求 |

### 5. Good/Base/Bad Cases

- Good：账号容量为 3，前 3 个真实 session 进入后成为池成员，第 4 个真实 session 稳定映射到其中一个成员；sticky、RPM 和队列仍按第 4 个真实 session 计算。
- Good：第 4 个真实 session 的显式映射目标仍活跃时，即使其他池成员发生增删，它仍复用原 upstream session；容量缩小时优先淘汰 `last_seen` 最旧成员。
- Good：`mapped_request` 下借用请求会延长被借用 upstream session 的 TTL，减少上游会话边界变动；`owner_only` 下借用请求不刷新 TTL，便于池自然轮换。
- Good：stateful cache 日志只输出短 hash，cache key 内部用真实 session 隔离，不把共享 upstream session 暴露到日志。
- Base：功能关闭或容量为 0 时，rewriter 仍只改写 `device_id` / `account_uuid`，保留原始 session 语义。
- Bad：在账号选择或 RPM admission 前用 upstream session 替换真实 session，会把多个下游 session 合并到同一个 sticky/RPM 维度。
- Bad：event_logging 映射时使用 `allow_insert=true`，会让没有主请求的遥测 payload 扩大上游 session 池。
- Bad：event_logging 没有显式映射时按当前成员重新取模，会让延迟遥测和对应主请求使用不同 upstream session。
- Bad：无条件用 body session 覆盖所有 `/v1/messages` header，会抹平抓包中 warmup probe 的合法特殊行为。
- Bad：stateful cache key 直接从最终 body 取 session，会让多个真实 session 因共享 upstream session 而污染本地 cache 状态。

### 6. Tests Required

- `src/store/memory.rs` 单测覆盖：容量上限、LRU 缩容、显式映射在其他成员变化时稳定、目标失效、只读 lookup 不创建/不刷新/不重哈希、两种刷新策略和 TTL 懒清理。
- Redis Lua 变更需人工核对原子脚本，必要时补集成测试；至少确认并发入池不超容量、缩容后不返回被淘汰目标、只读遥测不写状态。
- Gateway/Rewriter 单测覆盖：JSON/legacy `metadata.user_id.session_id` 改写、池实际改变 session 时的专用补入／覆盖优先级、普通已有头有限对齐及探针／异常目标豁免、自动 telemetry 的最终 body 来源、stateful cache key 使用真实 session、event_logging 递归只读映射和无 `events` 数组路径。
- `src/store/account_store.rs` / integration 测试覆盖账号字段 create/update/list round trip。
- 管理端变更必须跑 `cd services/gateway/web && npm run build`，确认 TypeScript 类型和 `Accounts.vue` 同步。
- 完整检查至少跑 `cd services/gateway && cargo fmt --check && cargo test`；协议改写触碰 CCH 顺序时额外跑 `cargo test cch`。

### 7. Wrong vs Correct

#### Wrong

```rust
let upstream = account_svc
    .resolve_upstream_session_pool(&account, &real_session_id, true)
    .await?;
let session_hash = generate_session_hash(..., upstream.upstream_session_id.as_deref());
account_svc.acquire_account_rpm(&account, sticky, &session_hash).await?;
```

这样会用 upstream session 污染 sticky 和 RPM 维度。

```rust
account_svc
    .resolve_upstream_session_pool(&account, telemetry_session_id, true)
    .await?;
```

这样会让遥测请求创建新的上游池成员。

#### Correct

```rust
let session_hash = generate_session_hash(...); // 真实下游 session
let admission = acquire_account_admission(&account, sticky, &session_hash, timeout, slot_units).await?;
let upstream_rewrite = build_upstream_session_rewrite(&account, path, &body_map, client_type).await;
let (rewritten_body, completion) = rewriter.rewrite_body_with_stateful_completion(
    body,
    path,
    &account,
    client_type,
    env_pt,
    cache_ttl,
    message_cache,
    order_enabled,
    &disabled_thinking,
    &upstream_rewrite,
    sanitizer,
);
```

```rust
account_svc
    .resolve_upstream_session_pool(&account, telemetry_session_id, false)
    .await?;
```


## Scenario: 普通 CC Messages Session header 对齐

### 1. Scope / Trigger

- Trigger：修改普通 CC Messages 出站 Session header、探针豁免或与池映射的先后关系时适用。
- 这是普通 CC 不一致输入的有限一致性规则，不重建 body 身份、设备、账号或会话；无新增 setting、存储状态或重试。

### 2. Signatures

- `is_session_header_alignment_probe(body: &serde_json::Value) -> bool` 使用原始请求体。
- `align_claude_code_session_header(headers: &mut HashMap<String, String>, path: &str, client_type: ClientType, original_body: &serde_json::Value, rewritten_body: &serde_json::Value)` 只修改出站头。
- 最终会话沿用 `extract_session_id_from_body` 的 JSON-string／legacy 合同；既有 `align_mapped_upstream_session_header` 先执行。

### 3. Contracts

- 仅精确 `/v1/messages`、`ClientType::ClaudeCode`、原始 body 不属于豁免探针时进入普通对齐。
- 最终 body 可提取非空白 session、已有规范头 `X-Claude-Code-Session-Id` 非空白且不同、目标可安全且保真表示为 HTTP header 时，以最终 body 为准更新已有头；不补头、不 trim 写回、不新增 UUID 门槛。
- HTTP/1 会去掉头值边缘 SP／HTAB，因此目标 session 前后带这些字符时跳过普通对齐；全空白、LF／CR／NUL 或其它 HeaderValue 拒绝的目标也保留已有头。不要通过改 body 或提取器掩盖不一致。
- 探针四项同时满足才豁免：`max_tokens` 为整数 1、既有 stream 布尔解释不为 true、tools 缺失或为空数组、messages 恰好一条且 role=user。tools=null／异常类型、stream=true 不豁免；不依赖模型名、文本或拦截开关。合法同形业务请求也保守豁免。
- 既有 mapped 专用分支保持补入／覆盖能力，先处理真正的 body session 映射；新增探针或异常目标 gate 不撤销此前映射结果。API 既有规则、count_tokens 和其它路径不扩大。
- 原始 body 仍用于调度、sticky、RPM、并发、池与诊断；最终 body 只作为新增头的目标来源。不得额外 resolve、刷新 TTL、改变 Hello 去重、重序列化正文或增加 CCH 刷新；R2 根键清理开／关不影响嵌套会话来源。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 普通 CC 已有非空头与最终 body 会话不同 | 只改已有头，body 字节不因本规则改变 |
| 原本一致／缺头／空白头／无可用 body 会话 | 保持既有头状态，不补会话 |
| 非空目标前后 SP／HTAB 或不安全控制字符 | 跳过新增对齐，原 body 与原已有头保留 |
| 原始单 token 豁免探针，无实际映射 | 保留允许的差异 |
| 池已实际改变 body session，包括缺头探针 | 保留旧 mapped 补入／覆盖优先级 |
| 非精确路径／API | 新 helper 不改写，沿用各自既有规则 |

### 5. Scenarios and Examples

- 正常：原 header 为 A、最终 body 会话为 B，普通请求仅将已有 header 设为 B；不改变设备或 billing/CCH。
- 边界：173 最小 warmup 的差异继续保留；池将该探针实际映射到 C 时，旧 mapped 分支仍让 body/header 使用 C。
- 错误：将带前后空格的 body session 直接写进 HTTP 头，接收端会剥离空白，仍不一致；或先 trim 再改 body，扩大身份与 CCH 改写。
- 正确：对不能保真为头值的目标跳过新增普通分支；正常不带边缘空白的非 UUID 会话继续按原提取合同对齐。

### 6. Tests Required

- `gateway_session_header_alignment_ordinary_messages`：实际 Gateway 覆盖 JSON／legacy、三种 stream、清理开／关、头名大小写和原本一致／不一致；最终 CCH 保持有效，仅头不同时 body 字节相同。
- `gateway_session_header_alignment_input_and_path_boundaries`：缺失／空白／损坏会话、LF／CR／NUL、缺头／空头、API 补头和其它路径；断言实际上游最终头与 body。
- `gateway_session_header_alignment_probe_shape`：173／280 合成探针及 stream、tools、消息数、token 类型等反例；不能只测试 helper 或扩大 detector。
- `gateway_session_header_alignment_pool_precedence`：池关闭、admitted、owner_hit、mapped 与失败开放；resolve 次数、owner_only TTL、真实 sticky／诊断维度、Hello 去重。
- `gateway_session_header_alignment_preserves_sessions_with_edge_ows`：JSON／legacy × 清理开／关 × 前后 SP／HTAB，保留原 body 与已有头；正常及内部空白正例仍进入对齐。
- Rust 格式、全量与 CCH 回归通过；仅使用合成 loopback，不把它称为真实 Anthropic 推理或新抓包验证。


## Scenario: 按账号后端执行峰值模型预热

### 1. Scope / Trigger

修改 `PrimePollerService` 的调度、原生发送、故障处理或预热记录时适用。峰值模型调用与原生进程准备分别核验。

### 2. Signatures

- `peak_prime_enabled/hours/model` 沿原字符串设置；`check_once` 使用服务器本地时钟，`check_at(DateTime<Local>, &mut Option<(NaiveDate,u32)>)` 承担同一调度判断。
- `send_prime_upstream(&Account, &str, &Value) -> Result<reqwest::Response, String>` 用于 V1，`prime_v2` 用于 V2。
- native 复用 `runtime_transport::prepare`、`native_ready_for_version` 和 `submit_native(NativeSubmission, Duration)`。
- `GET /admin/prime-logs` 返回原 `PrimeLogEntry` 数组，沿 `prime_logs` 最近200条倒序与原字段合同。

### 3. Contracts

- 服务器本地 `HH:10` 触发，30秒扫描，进程内同日同小时只领取一次。沿原启用开关、小时、模型、活跃账号范围、冷却跳过及500ms账号间隔。
- 每次预热绑定本次目标账号，使用 hi、max_tokens=512、stream=true。`native293` 账号直接向 native 发送普通API形状输入，由CLI完成装配；V1 预热提交使用 2.1.293。V2 使用所选账号的交互 sender。旧生成器从模型预热入口退役。
- native私有信封的目标必须为无查询参数的 `/v1/messages`；旧固定地址末尾的 `?beta=true` 由原生SDK处理。不得将旧完整URL直接复用到拒绝query的私有原生入口。
- 保持维护、凭据活动和账号占用许可至响应耗尽。native准备与首响应由外层30秒期限约束，sender取得剩余总预算（首响应加读流最多90秒），收到响应后仍按原60秒读流期限处理。
- OAuth首次401恢复凭据后原账号重试一次，最终401、429、403沿原后台状态联动及失败AT条件写入。后台预热沿原重试、槽位和RPM口径，真实提交不经过 `handle_request` 的重新选号或客户端预热拦截。
- 结果沿原HTTP状态口径：HTTP成功后耗尽响应；读流错误或超时继续记录原成功语义并写警告，HTTP状态与流终态分别核验。进程准备保持零模型调用，状态归环境页；模型调用结果进入设置页预热记录。
- 日志错误片段保持原200字符预算；UI完整呈现已有error_message，真实0耗时保留。发送错误使用受控原因，原生能力缺失保持原生失败归属。

### 4. Validation & Error Matrix

| 场景 | 结果 |
| --- | --- |
| 关闭、未选小时、非:10、同日同小时重复tick | 本轮零新增模型调用 |
| 活跃但处于冷却 | 记录skipped及0ms |
| native能力缺失 | 记录本账号失败，模型发送为零 |
| OAuth401、最终401/403、429 | 原账号恢复一次或原后台状态联动 |
| 首响应超时 | 按30秒预算终止等待，记录本次失败 |
| HTTP200后断流 | 按原成功口径记录，流故障保持可观测 |

### 5. Scenarios and Examples

- 正常：V1 通过 2.1.293 运行时发出配置模型的 hi 请求，日志保留该账号与触发小时。
- 边界：先准备进程，模型计数保持0；到点后才出现真实模型调用。冷却账号只增加跳过记录。
- 错误用法：向native信封传旧 `?beta=true` 地址，或只改内存画像便断言测试使用280。正确处理：使用无查询参数的固定私有目标，通过专用画像写入接口准备账号，并从实际TLS请求核对版本。

### 6. Tests Required

- `service::prime_poller::tests`：开关、时点、小时、日期去重、活跃与冷却范围、原401恢复与迟到凭据保护、429/403联动，native能力不足时旧路径发送为0。
- `services/runtime/scripts/testing/cc2api-native.ts` 的 `CCRB_TEST_PRIME_ONLY=1`：280/293各验证零模型准备、200实际SSE、429/403/401及冷却跳过；额外验证30秒首响应超时与HTTP200后断流，共10次模型请求和12条正式日志。独立核对TLS实收CCH、来源版本、身份、模型、512及stream。
- `verify_prime_history_ui.py`、Web构建、`cargo fmt --check` 与 `cargo test --locked`；界面呈现见[系统设置记录合同](../../web/frontend/ui-records-settings-and-blocks.md#系统设置表单与草稿)。

