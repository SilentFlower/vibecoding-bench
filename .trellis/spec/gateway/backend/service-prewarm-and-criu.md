---
applies_to: [services/gateway/src/service/native_prewarm.rs, services/gateway/src/service/native_criu.rs, services/gateway/src/service/agy_runtime.rs]
triggers: [原生持续预热, 实时就绪, AGY跨模型复用, CRIU启动]
---

# 原生持续预热与 AGY 跨模型 CRIU 启动

## Scenario: 原生持续预热、实时就绪与请求进程诊断

### 1. Scope / Trigger

- `native_prewarm.rs`、`native_runtime.rs`、`runtime_transport.rs` 和请求诊断共用当前原生池，增加零模型存活检查和实际业务进程观测。准备成功回执与实时可接单状态分别保存。

### 2. Signatures

- 私有鉴权 `POST /internal/native/readiness` 接收既有 `NativePreparation`，返回 `NativeReadinessStatus`。`GET /internal/native/status` 继续只表示能力。
- `GET /admin/accounts/:id/native-preparation` 主动检查当前身份；`GET /admin/native-preparations` 返回最近巡检快照数组；`POST /admin/accounts/:id/native-preparation` 接受布尔查询参数 `wake=false,cancel=false`，合并准备提示；两者同时为 true 返回400。
- `NativeRequestObservation.runtime`、持久化 `AttemptDiagnostic.runtime` 为可选 `NativeRuntimeObservation`，历史记录缺字段按 None 解析；沿用诊断 JSON，数据库结构保持原合同。

- `system_update::background_admission() -> Result<Option<UpdateActivity>, AppError>` 与普通准入共用安全门禁读取及活动锁；合法维护返回 None，开放返回活动证明，损坏门禁返回错误。

### 3. Contracts

- 成功更新中明确提交 `request_backend=native293` 且最终账号 active 时，普通和 status 快捷出口均先释放配置门禁，再发出显式唤醒事件；同值保存也适用。事件为 `(account_id,invalidate,wake)`，原通知默认 wake=false。显式事件调用 `runtime_transport::prepare`，普通扫描、启动补偿、周期巡检及 GET 检查保持 `prepare_existing` / wake=false。
- 显式唤醒沿同一有界队列、去重及截止执行。账号与平台维护等待、失败退避保留该意图；`cancel=true`、停用、切回 legacy 或身份失效撤销旧工作及其失败唤醒重试。人工停止在领取维护作业前先撤销意图。
- 批量快照附加当前权威 `request_backend`；缺缓存时使用 unprepared。该目标字段不授予 ready、PID 或实际环境归属。

- `NativeReadinessStatus` 字段为 `state:String,account_id:i64,environment_id:String,generation:u64,kernel_generation:Option<String>,release:Option<NativeReleaseRef>,checked_at_ms:u64,idle_workers:usize,live_workers:usize,pid:Option<u32>,reason:Option<String>`。池状态为 `ready|busy|preparing|unprepared|failed`，协调器另投影休眠、停用、维护、失败和未知。
- 就绪必须属于与业务相同的配置、bearer、账号身份及并发池键。检查真实子进程与空闲管道，坏进程退役；固定分发体、执行映像及封存校验完成后才记录 worker 的 ready 时刻。旧身份物理进程仍忙时不得充当新身份 busy。
- 池身份统一规范化SenderConfig.quota_identity为空、native_adaptive_prewarm=false；额度观察字段首次补写与备用开关变化保持暖池。bearer、代理、设备、账号、组织、环境/内核代次及并发继续隔离。准备、readiness、切换与业务共用这一入口。
- `NativeTlsSlot::prepare(deadline: Instant)`复用后台warm并等待同采集代次结束；新Worker初始化和复用checkout交接最多等待2秒，服从更早的请求/准备截止。Worker在等待前登记采集槽，取消时Drop关闭本代启动；超时撤销代次并记录OBSERVER_START_TIMEOUT。`take`保持即时，失败保持明确缺口，业务最多一次发送。
- 取消后的补热沿原prepare及20秒巡检协调路径；进程就绪、TLS就绪与单请求完整性分别判断。连续快速请求沿同一交接收口，旧PID和迟到代次隔离。
- readiness 只检查本地状态，不启动进程或执行模型。业务 checkout 再原子校验和占用。准备仍由原 prepare 接口完成真实握手并回到同一池；冷池首轮初始化共享代次锁，后续扩容维持原物理上限。
- 启动补偿外，每20秒巡检已启用原生账号，仅解析 `wake=false` 运行绑定。待处理最多128、并行2、按账号去重，轮转扫描避免高 ID 饥饿；失败退避40/80/160/300秒，显式变更提示清除退避。`busy|preparing` 等待后续巡检，`unprepared|failed` 才重新准备。
- 合法平台维护投影 `maintenance/system_maintenance`，准备前返回且不登记活动、不增加失败次数；待恢复账号仍占原有界队列，仅在存在等待项时每秒核对门禁。开放后解除等待，执行前再次核验准入；晚到维护回执继续登记下一轮检查。未知或损坏门禁沿错误路径收口。
- 首次控制面迟到保留5/20/60秒启动补偿。真实故障遇维护后记录中断标记，后续出队和启动补偿均遵守其原 next 截止。维护开放时恢复原失败观察、准备 UUID 和时间，归还冷却账号的队列位置，沿原巡检等待。单纯维护等待继续按一秒周期恢复；显式账号变更清除原退避。
- 发布前重读权威账号与绑定；排他维护、更新门禁、凭据活动关闭和取消继续优先。批量缓存的 ready 超过45秒转 `unknown/check_expired`。`last_preparation` 仅保存历史准备回执；GET 主动检查不承担恢复启动。
- `NativeRuntimeObservation` 字段为 `worker_id:UUID,worker_pid:u32,kernel_generation:Option<UUID>,warm_hit:bool,preparation_wait_ms:u64,checkout_ms:u64,worker_start_ms:Option<u64>,prepared_ms:u64`。毫秒值来自单调时钟。`warm_hit` 表示该 worker 在本次池接收前已经 ready；`worker_start_ms` 仅记录本次 checkout 启动的 worker。
- `prepared_ms` 从已验证信封进入 `submit_validated` 计至实际收到 `cc_prepared`，包含准备锁等待、checkout 与正文组装；`worker_start_ms` 包含于 checkout。该段不包含此前网关上传及解码，也不等于最终 TLS 发出或上游首字。原完整提交耗时继续保留，页面不得将重叠字段相加。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 成功显式选择 active/native293 / 保存失败或最终停用 | 释放配置门禁后允许唤醒 / 不发显式唤醒 |
| wake=true 且 cancel=true | 400，拒绝互斥意图 |
| 身份改变、进程退出、EOF 或迟到帧 | 原 ready 失效，后台按当前身份恢复；业务保留原截止与单次提交 |
| 正在初始化或全忙 | preparing 或 busy，保持原并发与物理上限 |
| 平台门禁合法 blocked / 开放 | maintenance/system_maintenance 且零新准备 / 一秒周期解除等待，仍核对原故障冷却 |
| 维护前已有真实故障 / 门禁损坏 | 保留原次数、截止及失败观察 / 明确错误且拒绝新工作 |
| TLS探针启动失败、未配置或原截止先到 | 保留受控缺口；超时撤销该代采集，业务沿原截止至多一次发送，过期零发送 |
| 错误绑定、过期信封、证据禁用或平台不支持 | 沿私有通道拒绝，模型零发送 |
| 诊断 PID 为0、UUID非法或计时关系越界 | 丢弃损坏观察，保持观察缺口可见；计时关系允许2毫秒取整偏差 |
| `preparation_wait_ms + checkout_ms > prepared_ms + 2` 或 `worker_start_ms > checkout_ms + 2` | 原生观察校验失败 |

### 5. Scenarios and Examples

- 正常：停止的旧布局账号成功保存原生选择，门禁释放后后台唤醒并做零模型握手。边界：同值重存及显式重试进入同一去重队列。错误用法：让列表 GET 自动唤醒休眠环境。正确处理：普通检查仍为 wake=false，仅保存和 `wake=true` 重试赋予唤醒意图。

- 正常：准备得到 PID 123，业务到达前该 worker 已 ready，首次业务记录 `worker_pid=123,warm_hit=true,worker_start_ms=null`。准备与巡检的模型 POST 增量为0。
- 边界：慢流取消后先退休原PID，再以原零模型prepare补热，新PID完成探针准备后交接；连续下一请求同样等待有界准备。准备与业务竞争时，业务记录实际等待；凭据轮换后旧忙进程自然收口，新身份单独建立可接单进程。进程故障恢复包含巡检及启动时间。
- 错误用法：用上次准备成功回执显示持续就绪，或把 `prepared_ms` 当作端到端首字延迟。正确处理：核对实时身份、活性及检查时间，并分别显示原始阶段口径。

- 正常：维护结束后无故障历史的账号及时准备，已有故障的账号继续原冷却。错误用法：把 blocked 计为准备失败，或开放时清空真实故障退避。正确处理：维护等待和真实故障分别保存，恢复原故障归属与截止。

### 6. Tests Required

- 账号更新路由测试核对两个成功出口的 active/native293 条件、门禁已释放、保存失败零唤醒。隔离协调器测试核对维护期间零唤醒、开放后准备、受控预算失败、显式重试和取消后普通检查保持只读。
- `native_real_gateway` 在 `CCRB_TEST_EXPLICIT_WAKE=1` 下，从 sleeping 开始显式唤醒真实二进制；断言准备模型计数增量0、首个业务请求复用准备 PID。

- `maintenance_waits_without_failure_and_reopens_promptly`：隔离进程核对维护期间零活动、无故障一秒恢复、坏门禁拒绝、首次启动补偿、真实故障遇维护后调用次数与原准备 ID 保持、显式变更恢复。

- `native_tls_observer`：慢探针交接、原截止超时、关闭唤醒、迟到代次、未配置及替换PID。`CCRB_TEST_TLS_ONLY=1`覆盖六worker并发、慢流取消、同身份补热和连续两次请求；实际模拟请求9次、完整TLS实体与独立接收器一致、准备模型增量0。
- `native_real_binary`：当前/错误身份、真实61秒等待与可控1800/14400秒空闲年龄、同 PID 首次复用、冷暖相同正文与资源对照、并发上限及取消退役；长空闲年龄与实际等待分别标注。
- `native_real_gateway`：终止预热进程后周期恢复为新 PID，恢复模型计数增量0；业务诊断持久化真实 PID、暖命中与启动字段，凭据轮换隔离。
- `native_real_gateway`另核候选激活/回滚后首次补写quota_identity保持预热PID；设置强制1h经真实SettingsStore和能力声明到达回环出站。`stream_error`及流日志测试覆盖截断、超时、EOF、Drop、秘密过滤与关联字段。
- 诊断与历史记录单测覆盖缺字段、非法 PID/UUID 和计时越界；前端构建及合成浏览器覆盖历史未观测、实际暖命中与阶段口径。


## Scenario: AGY 跨模型进程复用与 CRIU 启动

### 1. Scope / Trigger

- 修改 AGY 的已授权模型提交、工作进程选择、CRIU 模板补位、请求详情或运行环境账号名称时适用。账号和内部传输的现有归属校验见 [AGY账号运行环境与Gemini业务接入](../../orchestrator/backend/v3-agy-runtime-core.md#scenario-agy账号运行环境与gemini业务接入)。

### 2. Signatures

- 网关以 `AgySubmission.model: String` 和 `native_model: AgyModelId` 传递同一次已核验的目录映射。受管监督器在私有 `gemini_request` 信封中传入这对字段。公有 Gemini 正文继续按原字段集合验证。
- `GET /admin/request-diagnostics/:request_id` 的每次尝试可带 `runtime.start_source: "exec" | "criu_restore"`。字段缺省代表未观测。沿用现有运行观察和持久化结构。
- 编排的 `GET /api/environments` 可返回 `gateway_account_name: string | null`。反重力环境从 `GET /admin/accounts?platform=antigravity` 分页查询后按 `gateway_account_id` 投影名称。

### 3. Contracts

- 每个账号和环境的监督器按凭据代次、AT 摘要、代理与实际启动采集配置选择工作进程。池内优先选择热进程。作业自身冻结原生执行 ID，并用于 `StartCascade.requestedModel`、`plannerConfig.planModel` 和历史步骤的模型字段。原工具结果沿原作业身份回填。
- 每个账号通常保留一个最近使用且仍有效的空闲热进程。额外热进程空闲 120 秒后回收。V1 对直接持有的非模板 Python 子进程采 RSS，超过 256 MiB 且仍完全空闲时可回收最后一个基础热进程。凭据过期、换代或进程退出时回收对应空闲资源。停放的模板保留到凭据过期、换代、环境变更或退役。模板与业务共用物理池上限。恢复交接释放模板名额，原控制连接继续负责恢复进程的退出清理。监督器清除已消费标记，并在原请求截止与池容量内补位。
- `AgyPool` 每 15 秒巡检已启动的监督器。只采样其直接持有的 Python 子进程 RSS，并用子进程句柄在读取 `/proc/<pid>/statm` 前后核对存活。RSS 超过独立的 256 MiB 份额、宿主无活动和订阅、私有 `status` 明确报告 `retirable=true` 且 `active`、`jobs`、`controls`、`idle_workers`、`tool_waiting` 均为零时进入最终复核。
- 池锁内复核同一控制器、准入代次及宿主活动与订阅。采样期间新准入即使已经收口也使旧证明失效。摘除后在池锁外发送 `shutdown` 并等待实际退出。状态查询可继续运行，下一业务在原截止内等到停止回执，再按原配置及对账门按需重建。回收日志记录 `pid`、`rss` 和 `budget`。RSS 未知、状态证明缺失或超时均保留原监督器。
- `warm_hit` 表示此次请求入池前进程已就绪。恢复及失败回退计入 `checkout_ms`，首次启动或恢复到就绪的阶段计入 `worker_start_ms`。环境 `last_start_source` 记录当前凭据代次最近的实际扩容来源。热命中保持该记录。
- `restore.state` 依据监督器的实际状态表示等待模板、准备中、模板就绪或不可用。保存与恢复失败沿可见的白名单阶段和原因，普通回退继续使用原截止。
- 运行环境卡片和详情优先展示 `gateway_account_name`。网关名称缺失、平台或绑定不匹配、查询失败时使用环境原名。账号编号和环境归属沿原字段读取。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 模型字段缺失或超出可信目录映射形状 | 受管私有请求在调用原生 RPC 前拒绝 |
| 旧独立内核的启动配置提供固定模型 | 旧信封可省略 `native_model`，采用固定执行 ID |
| 模板换代、过期或进程已退出 | 模板失去可用状态，业务凭当前已准入凭据获取进程 |
| 保存或恢复失败 | 记录受控失败，普通回退沿原截止，模型至多发送一次 |
| 诊断缺来源或来源非法 | 缺省保留其余已核验字段，非法值拒绝该进程观察 |

### 5. Scenarios and Examples

- 同一账号收到 A、B、A 三次请求。热进程的 PID 可保持一致，每次 RPC 使用对应的原生型号。
- 连续两批并发的间隔少于 120 秒时可复用额外热进程。空闲超时后保留最近使用的有效热进程，最后一个热进程可在 300 秒后继续接单。
- 容量为 1 时，恢复进程占住唯一名额，后续准备在空位可用时继续。容量允许时，原恢复进程在线期间可补下一份模板。
- 若将 `warm_hit=true` 计为普通启动，统计会把已有进程重复算作扩容。按 `warm_hit` 判断复用，按 `start_source` 展示该进程的启动来源。

### 6. Tests Required

- `test_agy_supervisor` 核对跨模型复用、额外进程的 120 秒边界、基础热进程与快照寿命、凭据换代、满槽和单次回退。固定配置与历史引用由 `test_agy_runtime` 覆盖。
- `service::agy_runtime` 核对驻留页采样、低或未知 RSS、活动和工具等待、准入竞态、锁外关闭及等待停止回执后的重建。旧候选缺少空闲证明时保留原进程。
- `verify_agy_native_loopback.py --shared-models` 检查真实网关的目录映射、TLS 回环出站模型、同 PID 和热命中。Linux 6.1 隔离 OCI 验证同 PID 恢复、第二份模板保存和保存或恢复失败时的单次模型发送。
- `keeps_verified_runtime_start_source` 验证实际 PID 与来源持久化、历史缺省及非法值拒绝。浏览器核对性能页的 CRIU 恢复、普通启动和热命中。
- `test_environment_summary` 核对分页平台、账号 ID、环境原名和网关失败。 `verify_agy_environment_ui.py` 验证浏览器中的反重力账号名称、详情和原账号编号。

