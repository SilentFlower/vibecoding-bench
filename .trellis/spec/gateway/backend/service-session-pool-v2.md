---
applies_to: [services/gateway/src/service/tui_*.rs, services/gateway/src/service/request_session.rs]
triggers: [Claude V2原生上游Session池]
---

# Claude V2 原生上游 Session 池契约

## Scenario: Claude V2 原生上游 Session 池

### 1. Scope / Trigger

修改正式 V2 账号池、原生运行身份、工具续轮、私有历史、事件身份或组件协商时适用。账号开关、容量、TTL、刷新策略沿既有字段。V1 与 fixture 继续采用前述 CacheStore 合同。

### 2. Signatures

- `AccountService::resolve_native_upstream_pool(account, PoolSession).await -> Result<Option<UpstreamSessionPoolResolve>, AppError>`。
- `PoolSession<'a> { principal: i64, scope: &'a str, real_session: &'a str, turn: Option<&'a str>, bound: Option<&'a str> }`。作用域为环境与真实入站 UUID 的 JSON 元组，账号与主体单独隔离。
- `store/tui_session_pool.rs::{resolve, lookup, inspect, protect, retain_agent}` 分别负责分配、遥测只读、管理状态、原轮保护及后台代理引用。
- `lookup(pool, account, principal, real, ttl) -> Result<Option<String>, AppError>` 读取已鉴权主体的事件映射。空值保留客户端会话字段。
- `retire_before_unpooled_turn(pool, account, principal, real, started_ms)` 在普通无池轮成功交付时收回旧事件映射。以账号、入口主体、真实会话和本轮准备时刻定位旧记录。
- 追加迁移 `gateway.tui-session-pool.21`，结构与摘要源为 `store/tui_session_pool_schema.rs`。账号表保存 `account_id/revision`；成员表保存 `(account_id,session_id)/last_seen_ms`；绑定表保存唯一 `id`、账号/主体/scope/真实 ID/上游 ID/活跃与停车期限；引用表保存 `turn_id/binding_id/protected_until_ms`。四表名称前缀为 `tui_upstream_pool_`，后缀分别为 `accounts/members/bindings/turns`。账号、成员及原轮删除沿外键级联。
- 迁移 `gateway.tui-pool-telemetry.22` 追加 `tui_upstream_pool_bindings.telemetry_retired_before_ms BIGINT NOT NULL DEFAULT 0`。定义归 `store/tui_pool_telemetry_schema.rs`。已有绑定按缺省值继续参与事件映射。
- 发布端在 `deploy/flower2api/system_release.py::GATEWAY_SCHEMA_SOURCES` 登记迁移 21 和 22 的源码。定义扫描与签发共用该登记。
- 私有准备能力为 `upstream_session_protocol=2` 与 `title_session_mapping_protocol=2`。Rust 准备响应的 `x-v3-tui-upstream-session: 2` 声明能力，发送阶段同名头承载选定 UUID。可选 `x-v3-tui-upstream-bound` 为已固定 UUID 或 `legacy`。状态与 prepare 来自同一已认证源，共同支持版本 2 时启用原生池。
- 状态初报 2 而 prepare 漏报或返回其它版本时，普通新聊天和携带已核验 `receipt_fork_session` 的独立历史工作区可按原兼容模式单次提交。该路径要求 `kind=new`、`workspace_resume!=true` 且 `upstream_session_binding` 缺省或为 null。工作区继续沿原字段校验。协议 0/1 继续沿既有路径。
- 固定绑定、热续轮或工具恢复的协议矛盾在送模型前返回私有 `503`，带单值 `x-v3-tui-error-source: tui_prepare_pool_protocol`。网关将该阶段识别为准备不可用，在授权范围内沿完整历史回退。可回退的续轮在同一个公开 HTTP 请求中归还原准备并认领独立历史。普通准备 503 保持原错误路径。
- `runtime_transport::tui_session_uuid(value: &str) -> bool` 为池入口、准备回执与发送器共用的 UUID 校验。接受 36 位连字符格式中的十六进制大小写。

### 3. Contracts

- 准入、调度、缓存、回执和子代理继续使用真实身份。池满时稳定映射到现有成员，池本身即时分配。账号行先写入并更新 revision，使 SQLite 与 PostgreSQL 对同账号分配串行化。两种 CacheStore 配置均以同一 SQL 来源保存正式 V2 状态。
- 首次映射使用现有稳定哈希和按 ID 排序的成员；持久映射有效时沿用原目标。成员策略时间按 `owner_only/mapped_request` 刷新。SQLite Any 毫秒时间以 `CAST(... AS TEXT)` 读取并解析 i64，避免结果解码截断。
- 三种身份分别是入口真实 ID、唯一私有目录号 `Binding.native_session_id`、池运行 ID。原三字段 Binding 保持严格旧格式。新增 `<session_key>.pool.json` 保存 `version=1/native_session_id/upstream_session_id/history_session_ids`。Rust 与 Python 接受并在写回时保留无关扩展字段；版本、私有归属、核心字段和绑定关系继续核对。无关的损坏历史条目不影响其它有效历史或当前启动，归档恢复仍按可信 UUID 选择。原子发布与发送器锁沿原工作区合同执行。
- `history_session_ids` 保存原始 JSON 数组，旧条目按项筛选合法 UUID。读取缺失、`null` 或非数组的旧索引时使用空列表。当前启动独立核对版本、私有目录号与当前运行 ID。恢复来源同时纳入已核验的当前目录号和运行 ID，实际文件继续核对权限、工作目录与 `sessionId`。解绑或切换前补记已核验旧 ID，以保留其私有历史来源。
- 合法运行 UUID 接受大写、小写与混合大小写。与已持久绑定比较时按 UUID 等值处理，实际 CLI 启动、恢复与控制帧保留已绑定 ID 的原写法，避免改变旧历史档名。真实入站身份仍按原值参与调度和回执归属。
- 共享 `native_session_candidate` 沿开发前的头与正文原字符串一致性规则。池伴随文件与协议 2 新增分支的兼容处理限定在本功能路径。
- CLI 在独立 HOME 内以池 ID 启动或恢复，由原生 SDK 生成会话元数据、请求头及请求/结果事件。热进程和有效续轮核对固定 ID。原生 TLS 封口继续由原发送链所有。
- 冷分支在目录锁内同步新主档，通过同目录的 `RENAME_EXCHANGE` 交换两个文件名。旧主档沿用原 inode，最终归档为 `pool-<池 ID>-<归档 UUID>.jsonl`。两份档案保留原池 ID 的写法。可信历史读取仅访问目录号对应的私有 HOME，并核对伴随文件的历次运行 ID。临时权限判定也独立分配目录号，运行 ID 可复用池成员。
- 交换暂存名在归档名后加 `.swap-<原主档 SHA-256>`。交换前原主档匹配摘要，重试可释放草稿。交换后暂存文件匹配旧摘要，可信读取及重试可处理原归档。读取继续核对权限、目录和 JSONL 会话身份。文件级备份恢复沿用同一内容摘要。
- 交换落盘后，改名失败时继续核对暂存旧档的原摘要。可读的旧档留在暂存名供独立读取，新主档可用原 ID 启动。再次导入已匹配的主档可直接恢复，归档维护错误以 errno 记录并留待后续重试。
- 执行中的原轮通过 `tools=''` 或已认领阶段保持引用。工具及后台代理引用沿原 60 分钟回执期限保护。普通 actor 停车保护复用 5 分钟。`protect` 同时核对原轮、版本和观察器已认领阶段，迟到阶段不能覆盖新阶段。后台代理路由在父轮结束前复制绑定引用。
- TTL 清理和缩容只释放无有效引用的绑定与成员。缩容期间受保护成员可以暂时高于新容量；新聊天继续复用现有成员，排空后收敛。关闭后，来源未固定的新 actor 采用普通身份，已固定进程与有效回执保持原 ID。`size<=0 && PoolSession.bound=None` 在开始池事务和取得账号锁之前返回 `Ok(None)`；来源提供已核验固定 ID 时继续保护及排空事务。
- V2 事件按已选账号、已鉴权入口主体和客户端会话只读查询。在同一读快照内，符合成员有效期的本主体绑定均指向同一未退场上游会话时才递归改写客户端会话与父会话字段。无可信主体、无匹配记录、存在歧义或池查询失败时保留客户端会话字段并转发。`lookup` 沿成员原有效期，`inspect` 懒清理并返回受保护排空成员。
- 经既有入口核验的普通新轮走无池路径时，判定包含池关闭、老 sender、prepare 协商回退和 `legacy` 热会话。普通新轮成功后收回准备前的本主体事件映射。原工具续轮、独立历史续轮及辅助请求沿各自归属。
- 常规回执先提交。清理前只读确认存在旧映射。空结果直接交付响应。存在旧映射时，在同一清理事务中回收旧闲置绑定，并登记仍受回执保护的绑定的事件退场时刻。绑定的 `last_seen_ms` 早于该时刻时，其事件保留客户端身份。池分配和回退期间的旧网关更新 `last_seen_ms` 后，较新活动的绑定仍可用于事件。
- 清理查询失败沿既有日志路径收口，客户端继续取得已完成的响应。
- 旧源和旧宿主沿原协议。升级前热会话标记 `legacy`，完成原生命周期后纳池。兼容诊断使用 `sender_upgrade_required/legacy_hot_session`。SQL 失败时记录脱敏 warn 并沿原可用性合同发送，来源已经固定的 ID 优先保持。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 容量 4，超过 4 个新聊天 | 复用至多 4 个池 ID，真实聊天继续独立 |
| 工具或子代理等待跨池 TTL | 原绑定受保护，续轮沿首次 ID |
| 原检查点年龄 3599 秒 / 满 3600 秒 | 沿原规则可恢复 / 到期拒绝，池不延长工具授权 |
| 容量缩小或关闭 | 原绑定排空，新 actor 按当前配置运行 |
| 新旧组件混用 | 仅共同确认协议 2 时分配新池身份；旧热会话沿兼容模式 |
| 热进程提交目标、私有绑定或历史导入 ID 不符 | 提交或启动边界拒绝 |
| 合法 UUID 仅大小写变化 | 核对等值并保留已有运行 ID 的原写法 |
| `.pool.json` 含无关扩展字段 | 读取和写回保留，版本、私有归属与绑定仍须有效 |
| 历史列表缺失、非数组或含坏旧条目，核心绑定有效 | 当前启动和可信私有主档恢复继续，真实档案仍核对归属 |
| 无池普通新轮正常交付，旧绑定仍受回执保护 | 事件保留客户端会话字段，旧工具可以按原池会话继续 |
| 同账号复用客户端 UUID，事件主体找不到自己的唯一有效目标 | 保留客户端会话字段并照常转发 |
| 从未开池且零绑定，常规回执提交后其他连接持 SQLite 写锁 | 只读确认空结果，终帧继续交付 |
| 从 21 升到 22 后回退旧网关 | 已登记的迁移、绑定和工具回执可继续读取 |
| 初报协议 2、prepare 漏报或版本不同，无固定绑定的普通新轮或已核验的独立新历史 | 沿原兼容路径提交一次 |
| 矛盾准备状态涉及固定绑定、热续轮或工具恢复 | 在发送前标记 `tui_prepare_pool_protocol`，保留原绑定。已核验的完整历史可在本次 HTTP 请求内另开工作区 |
| 固定 ID 的新档写入或原子交换失败 | 原主档保留在原 ID 路径，可直接恢复 |
| 主档交换后进程中断 | 新主档可按原 ID 恢复。旧档按内容摘要可读，重试完成原归档 |
| 主档交换落盘后归档改名失败，暂存旧档通过摘要校验 | 两份历史均可读，同一输入可按原 ID 恢复 |
| 池关闭且无固定绑定，池连接被占用或已关闭 | 在池数据库操作之前返回 `Ok(None)` |
| 存储暂不可用 | 显式记录失败开放，已核验固定身份保持 |

### 5. Scenarios and Examples

两个聊天 A/B 映射到相同 P 时，分别使用 N1/N2 的 HOME。伴随记录示例：

```json
{"version":1,"native_session_id":"11111111-1111-4111-8111-111111111111","upstream_session_id":"22222222-2222-4222-8222-222222222222","history_session_ids":["11111111-1111-4111-8111-111111111111","22222222-2222-4222-8222-222222222222"]}
```

错误用法是将共享 P 直接写入原 Binding 的目录号，或在原绑定的冷恢复中切换运行 UUID。正确处理是独立目录、固定 P 与旧主档归档。回退整个宿主或账号镜像前沿原门禁排空有效工具和后台代理。单独回退旧内核时保留新宿主的固定 ID 导入兼容。

旧记录若已绑定 `AB12CD34-EF56-4789-8ABC-0123DEF45678`，新提交的同值小写 UUID 继续使用该大写 ID 启动或恢复。把无关扩展字段视为格式错误会阻断合法旧绑定；正确处理是保留扩展并核对原核心关系。

核心绑定有效时，`history_session_ids: null` 或 `[null,17,"坏旧条目"]` 均可启动。恢复选择包含已核验当前 ID 的私有主档。将旧索引完整性用作普通启动门槛会误拦该记录。读取时按项筛选可信历史来源，实际恢复时核对文件归属。

固定池会话写新 JSONL 遇到 `ENOSPC` 时，直接恢复继续使用 `--resume <池 ID>.jsonl`。提前移走旧主档会破坏这个入口。原文件保留到原子交换。成功后相同确认历史复用当前主档。

单账号热续轮中，状态探测确认协议 2，prepare 漏报。去掉绑定后继续发送到原热进程会改变原生身份。持有完整工具历史的请求可使用同账号的独立工作区，保留原进程的实际运行 ID。

同账号两个入口主体复用 UUID 时，按账号和 UUID 选最近记录会把事件归到另一个主体。按请求的鉴权主体查询后，两边分别使用自己的有效池号。只有其它主体存在绑定时，当前事件保留客户端 UUID。

客户端已有池号 P 的待回执工具，同 UUID 的普通轮因 prepare 漏报走客户端 UUID 并成功。旧工具绑定仍在，普通轮的事件使用客户端 UUID。网关重启后仍可读到退场时刻。后来原工具按 P 续轮，较新池活动允许后续事件重新使用 P。

### 6. Tests Required

- SQLite 双连接并发分配、持久重启与 PostgreSQL 隔离实例分别核对容量、原子性和账号级联。
- `v2_pool_*` 覆盖稳定映射、只读 revision、两种刷新策略、工具跨 TTL、消费后清理、关闭/缩容及后台代理与迟到阶段。
- `v2_pool_migration_preserves_v20_accounts_and_tool_receipts` 覆盖 20→21→22、旧账号、旧绑定缺省值、工具引用及旧计划兼容。
- `upstream_session_mapping_requires_same_reserved_source` 覆盖协议 0/1/2、初报 2 后漏报或返回 1/3、null/缺省绑定及单次发送；`missing_pool_protocol_cannot_rebind_an_existing_turn` 覆盖固定 new/continuation/recovered 的原绑定保护。工作区及 Python 测试核对旧严格 Binding、独立目录、固定历史、旧控制帧、旧导入签名与临时权限判定。
- `missing_pool_protocol_allows_new_receipt_fork_workspace` 核对独立目录、独立 UUID 与原绑定内容。回环 `tui_quota_and_account_failover` 覆盖单账号完整历史回退一次及普通 503 零次提交。
- `pool_binding_accepts_bad_old_history_and_keeps_current_recovery_source` 核对缺失或损坏的旧索引、当前绑定及解绑后的可信旧 ID。Python `test_missing_or_malformed_pool_history_preserves_current_binding`、`test_current_history_still_requires_its_bound_session_and_work_directory` 覆盖启动兼容和真实恢复文件的错会话、错目录与异常权限。
- `test_pool_fixed_history_preserves_old_branch_and_exposes_each_owned_archive` 核对写入及交换的 `ENOSPC`、原 ID 恢复、旧档 inode、两份档案独立读取、相同历史重试和跨主体隔离。`test_pool_fixed_history_recovers_at_each_process_interruption` 核对写入中、交换前后、归档后的进程中断，覆盖文件级备份恢复及重试。
- `test_pool_fixed_history_reuses_same_id_while_archive_rename_fails` 核对持续改名失败、已匹配主档遇归档同步错误、同 ID 恢复以及故障解除后的归档收口。
- `native_pool_session_accepts_uuid_case_without_changing_real_identity` 与 `pooled_binding_accepts_uuid_case_and_preserves_extensions` 覆盖入口大小写、旧绑定原写法、嵌套扩展保留及错误版本/归属拒绝；发送器测试覆盖持久与提交 UUID 的大小写互换。Python 对应 `test_uppercase_pool_binding_accepts_extensions_and_preserves_runtime_spelling` 和 `test_pool_extensions_keep_version_owner_and_binding_validation`。
- `v2_pool_disabled_new_session_avoids_storage_and_lock` 在连接占用和数据库池关闭时核对快速返回；`v2_pool_uppercase_persistent_binding_drains_when_disabled` 核对关闭后大写旧工具及子代理绑定跨 TTL 排空。
- `v2_pool_telemetry_reuses_persistent_mapping_without_admission_or_refresh` 通过实际 Router 核对根、嵌套和父会话字段的只读映射与普通轮接替。`v2_pool_unpooled_completion_retires_only_idle_older_bindings` 核对入口主体、有效工具引用和较新绑定。
- `v2_pool_event_lookup_isolates_principals_and_requires_one_target` 核对同 UUID 跨主体、同主体多目标和多个一致绑定。
- `v2_unpooled_terminal_survives_empty_pool_write_lock_and_lookup_error` 在常规回执提交后取得独立 SQLite 写锁或模拟池查询失败，逐字节比对末帧。
- 回环网关验收在同一会话的旧工具仍有效时交付普通无池轮。重启网关后核对事件继续用客户端 UUID，随后旧工具沿原池号续轮并恢复该池号的事件映射。
- `deploy/flower2api/verify_tui_session_pool.py --inner-cli-version 2.1.293|2.1.321 --restart-sender` 逐版经过真实网关、发送器与 CLI，核对 8 聊天、容量 4、实际头/元数据同值、共享 ID 的历史隔离、工具及子代理跨 TTL、反序交回、重启和单次工具执行。追加 `--uppercase-sessions` 核对完整大写 UUID 链路。TTL 夹具将策略时间放到窗口末端后等待真实跨界；回执 60 分钟边界另用精确时钟核对。

