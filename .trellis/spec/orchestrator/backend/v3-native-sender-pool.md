---
applies_to: [services/orchestrator/account_runtime.py, services/orchestrator/account_isolation.py]
triggers: [原生sender共享映像池, 资源预算]
---

# V3 原生 Sender 共享映像池与资源预算（核心契约）

## Scenario: V3 原生 sender 共享映像池与资源预算

### 1. Scope / Trigger

- `request_backend=native293` 在现有账号 sender 内执行固定 293 独立二进制。三角色及凭据所有权继续遵循本文件；账号/Gateway 合同见 [按账号选择固定 293 原生后端](../../gateway/backend/service-native-backend.md#scenario-按账号选择固定-293-原生后端)。
- 实现依据：`services/orchestrator/{native_sender,account_runtime,resource_budget,account_isolation}.py`、`images/v3/Dockerfile` 与 `services/gateway/src/service/native_runtime.rs`。

### 2. Signatures

- `AccountRuntime.ensure(..., prepare_sender: bool = True) -> tuple[dict, object]` 在原参数尾部增加准备职责；默认仍准备目标发送器。`_applied_native_sender(row: dict) -> dict | None` 读取并核验已生效布局。

- `sender_config(configuration:dict,memory:str,swap:str='0',budget:str|None=None) -> dict|None`；configuration 的后端及 concurrency 来自网关权威快照。
- `NativeSenderConfig = {binary_path,work_root,memory_mib:u64,max_workers:usize}`；legacy 的 native 配置为 None。
- `V3_NATIVE_PREWARM_ACCOUNT_ID` 缺省为空，可配置一个正整数网关账号 ID；`SenderConfig.native_adaptive_prewarm` 为私有布尔字段，旧配置缺省 false。
- 有限账号显式环境键 `V3_NATIVE_SENDER_MEMORY`；构建可选 `V3_NATIVE_RUNTIME_ASSET` 指定本地候选，否则下载固定 beta.6 附件。`stage_asset(destination:Path,source:str|None=None) -> dict` 冻结版本/大小/SHA。
- `account_limits(memory,swap)`、`isolated_account_limits`、`scenario_account_limits`、`serial_review_limits` 接受账号 `mem="unlimited"`，无限模式 Docker 额度为 `(0,-1)`；`memory_bytes` 继续只解析有限配置。 `default_account_memory(values:dict|None=None)->str`统一解析部署策略，`V3_ACCOUNT_MEMORY`缺省/空值为unlimited，显式有限值继续校验；`AccountRuntime._apply_unlimited_memory(row,image,*,startup_prewarm:bool)->None`在原环境锁内应用策略。
- fingerprint 可选 `native_sender_memory`，无限原生账号保存 `"unlimited"`，布局变更时保存，回退 legacy 时移除；镜像原生能力标签为 `vibebench.native-runtime=293-raw-1`。
- `AccountRuntime.native_preparation_snapshots() -> tuple[dict[int,dict],str|None]` 通过一次 `GET /admin/native-preparations` 读取批量快照，超时3秒；`native_preparation_summary(row,account,snapshots,read_error=None) -> dict|None` 为 `/api/environments` 生成安全的 `native_preparation`。

- `POST /api/environments/{environment_id}/native-preparation` 校验唯一账号绑定、环境 ready/stopped 及当前目标 native293，代理管理员 `wake=true` 入队；维护或非原生为409，准备通道失败固定503。
- `NativePreparationBlocked(ValueError)` 携带 `reason`；私有 transport 503 通过 `x-v3-runtime-reason` 仅传递 `native_sender_budget_missing|native_sender_budget_insufficient|account_memory_insufficient`，未知错误保持通用准备失败。

### 3. Contracts

- API transport、显式原生准备、启动预热及原生设置切换继续使用严格默认，按权威后端、并发和部署sender预算生成目标布局。CLI、额度查询、本地OAuth刷新、身份/指标读取、独立评审及系统更新rebuild/restore显式传 `prepare_sender=False`，沿已生效布局准备基础环境。
- CLI准备核验私有sender配置、固定binary/work路径、整数memory_mib/max_workers与指纹的native_sender_memory；已登记角色缺配置、链接、损坏或预算矛盾均拒绝。历史release/kernel_generation退出执行选择。运行中的CLI准备沿用已冻结资源与能力；停止唤醒按目标镜像补齐完整内置安装表并核对CRIU／采集策略，沿原空闲重建门禁执行。CLI保持原资源预算及按需预热边界。
- 首次环境没有已生效native时使用原基础三角色布局。目标native293保持，API原生准备仍在取得投递绑定前拒绝有限预算缺失、格式错误或账号总量不足；基础布局不授权目标原生请求转用legacy业务发送。已有native沿冻结实际预算重建和恢复，CLI不会将其改回基础布局。

- `/api/environments` 的 `request_backend` 表示权威目标，实际 sender 布局独立判断。目标原生而本地 native 为空时，只投影白名单等待、维护或失败摘要，PID 与进程数保持未观测；预算失败也可显示在 stopped 环境。真实 ready 继续核验当前身份、环境/内核代次和新鲜度。
- 页面准备中以2秒串行读取，普通状态20秒读取。显式重试沿唯一绑定及同一准备队列，离页/旧 generation 响应丢弃；读取零唤醒，准备基础、CRIU 模板及 TLS 采集分别展示。

- 原生进程上限为 `2*concurrency`，覆盖普通请求2单位和Haiku1单位。双版本合计共享物理上限；普通exec的双版本及历史293单版均不按固定MiB公式限制并发。有限sender显式正数额度继续冻结并落实到实际cgroup，账号总RAM须覆盖sender、network256 MiB及CLI最低512 MiB。legacy sender仍为128 MiB。安装表、版本化私有合同与独立准备/升级记录见[双版本自动选择](../../runtime/backend/runtime-contract.md#scenario-双版本自动选择与平台内置准入)。
- 账号 `fingerprint_json.mem="unlimited"` 取消network/CLI/sender与静态/串行评审的RAM/swap限额；额外swap保存原值并校验格式。全局 `V3_ACCOUNT_MEMORY`缺省或空值为unlimited，显式有限部署配置继续沿首次冻结预算。预检保留宿主余量及显式最低可用RAM；尚未迁移的有限环境按最大RAM/swap乘活跃账号数计入，有限全局继续拒绝超出其冻结预算的历史环境。无限模式直接共享宿主资源，不能把零上限当作零占用。
- 部署无限策略在空闲ensure阶段迁移旧有限指纹，独立于CLI/API的prepare_sender职责。平台更新门禁关闭、startup_prewarm、活动CLI/API、串行评审或内核维护时保留原环境，迁移顺延；扫描及只读解析不唤醒停止环境。迁移先核验实际sender和原预算，再经共用 `_rebuild_idle_environment` 验证持久执行记录、CLI孤儿及排他maintenance租约；保留env ID、身份、HOME、会话和CPU策略，按原生命周期重建。实际native的memory_mib及指纹native_sender_memory一并变为0/unlimited；发布中断进入reconcile，禁止混合预算继续创建。已有部署显式1536m需在上线窗口改为unlimited。
- 无限账号生成 `NativeSenderConfig.memory_mib=0`，缺省 sender 预算也可准备；正数表示实际有限额度，max_workers 始终为正数，版本/摘要/身份/目标/代次及并发许可保持。指标与配置内存均以 0 表示无限，界面显示“未限制”；评审交接接受精确 `(Memory=0,MemorySwap=-1)`，CPU/PID 仍必须有限有效。
- N=3、max_workers=6与N=4、max_workers=8的合法有限配置均按实际额度准入。配置限额、共享映像字节数和实际cgroup占用分别报告，过小额度可能触发真实准备或运行资源不足；CRIU恢复额度继续独立判断。
- 原生sender为UID1001，私有可写 `/native` 与CLI UID1000/HOME分离。PID限额 `128+32*max_workers`；CPU份额保持三角色规则，有限模式额外swap只归CLI。CLI指标、physical_features及静态/串行评审从同一冻结sender预算计算剩余份额。
- 每次新进程先核验固定分发体，通过FD启动，握手验证PID/版本/raw_input_protocol，再核实际执行体SHA。首个实际映像要求 WRITE/GROW/SHRINK/SEAL 四项封存，池缓存只读FD；后续重新exec共享同一dev/inode。分发/执行体固定摘要由消费者代码及桥接运行时合同登记，外部manifest不授信。
- CRIU恢复同样要求实际exe与池缓存共享dev/inode，并继续核验SHA、大小和四项封存；控制器持有root归属0555的封存映像，各实例独立打开FD，exe及目标VMA复用同一背板。独立进程、会话、私有页、绑定代次及唯一投递保持原合同，详细准入与生命周期见[原生CRIU热模板恢复协议](../../runtime/backend/runtime-criu-template.md#scenario-原生进程池-criu-热模板恢复协议-1)。共享上线初期保持保守恢复预算 `256+max_workers*(192+108)` MiB；旧画像缺 `shared_memfd_restore=1` 或恢复准入失败沿受限普通exec回退。
- 每个进程独立HOME/config/cwd、当前bearer及worker_id，每轮独立原生根。账号/身份/代理/凭据/并发摘要改变产生新代次，旧活动自然收口，空闲旧进程退役。单进程一次作业，唯一终态及匹配idle后复用；取消、迟到/损坏帧和状态不明均退役。
- 单个弱引用回收任务在额外进程默认空闲120秒后保留1个基础暖进程；忙进程保持当前归属。映像缓存可在所有原进程退出后支持重建，池销毁释放FD。全局`native_idle_timeout_secs`支持30–3600秒，后台巡检同步并唤醒旧计时器；完整接口和兼容合同见[空闲回收时间热配置](../../gateway/backend/settings-cache-and-retirement.md#scenario-原生额外空闲进程回收时间热配置)。
- 运行中原生账号由网关每20秒零模型巡检并按需恢复，具体身份、退避和计时合同见[原生持续预热](../../gateway/backend/service-prewarm-and-criu.md#scenario-原生持续预热实时就绪与请求进程诊断)。普通巡检只查询已有绑定，不唤醒休眠环境。显式保存原生选择与重试由网关在门禁释放后允许唤醒。
- 批量客户端仅精确GET /admin/native-preparations接受最多4096项对象数组，其余路由继续要求对象。快照返回本次映射及read_failed；缺账号快照为snapshot_missing。页面按实际配置展示adaptive_prewarm，读取保持零模型操作。
- `native_preparation.state=maintenance` 仅保留已知 `system_maintenance|maintenance` 原因，分别表示平台更新与账号维护；其它原因回到账号维护固定说明，PID 和进程数保持未观测。平台维护与真实失败恢复调度遵循网关原生持续预热合同，页面读取继续零写入。
- 环境摘要先核验账号绑定、环境 ID/代次及本地 sender 的 `native.kernel_generation`；检查时间必须在当前时间前0～45000毫秒。只投影受控 state/reason、检查时间、环境归属和非负进程数/正 PID。ready 必须同时有空闲进程和 PID。历史 `native_kernel` 预热回执继续作为历史信息。
- `native_preparation.checking?:bool` 只在网关值严格为 true 时为真，仅表示后台检查进行中；不能授予 ready 或进程归属。首轮缺少环境 ID、整数代次或已配置的内核代次时返回 unknown/snapshot_pending；已有受控检查失败原因继续保留。身份冲突仍为 binding_unverified，过期仍为 check_expired，这些分支均不提供 PID 或进程数。
- 环境页将 snapshot_pending/snapshot_missing 区分为“正在检查”或“等待快照”；身份冲突、过期及读取失败分别展示真实原因。同代新鲜结果通过既有20秒串行 GET 自动恢复就绪。旧响应缺少 checking 时继续按原状态与原因展示，页面读取不主动准备或刷新凭据。
- 启动预热只解析唯一绑定且启用的原生账号；复用环境启动和既有首 worker 准备。有空余环境容量才启动新角色，保持原账号回收与维护策略。启动补偿有界，服务运行期间不循环唤醒。
- 首条业务拿走唯一进程且账号允许两条普通并发时，sender 可为当前代次登记一次后台补位。首条直接投递；后续请求优先取空闲进程，缺空闲时可在自己的截止前等这一轮就绪。补位失败沿现有 checkout 路径处理。补位使用原物理计数与已核验映像，只提交初始化指令；结果通过真实握手后进入同一空闲池。
- 布局/预算变化只在job和API活动为空时重建。配置事务已停sender时复用 `_running_sender_active` 记零活动；运行中读取真实活动，归属或查询失败仍拒绝重建。
- SOCKS5/5h使用逐进程随机Basic鉴权的回环CONNECT，固定目标 `api.anthropic.com:443`，保持原生TLS；socks5本地DNS、socks5h代理DNS。隧道不构造业务请求，生命周期绑定进程。
- 镜像构建冻结正式beta.6附件，校验27388048 B及分发SHA `fce50a30d739dbc614e450d4d1913208fa35c6373c4f07a3986657393a99261e`后复制；Rust默认消费者核验执行体SHA `564019c9560e960e96875c9663975491534b27c789ea3d23e5c13309ff293c79`及112843960 B，固定官方来源仍为2.1.293。默认发行、Python下载、Docker校验和Rust准入同步更新；TLS准入同时保留前版beta.5执行体身份。Cargo使用项目独立BuildKit锁定缓存和 `--locked`，输出复制至普通 `/out` 层；联合清单继续登记实际源摘要和最终镜像身份。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| API准备的有限账号缺显式预算、格式错误、账号总量不足、未知后端 | 准备拒绝，保持原环境 |
| CLI首次或已生效基础布局，目标原生且有限预算缺失/账号总量不足 | 沿基础布局准备CLI；API独立拒绝 |
| 有限额度低于旧单版/双版公式且配置及总量合法 | 普通exec配置准入，保留实际额度和跨版物理进程上限 |
| 已生效native，部署sender预算或目标并发后来改变 | CLI及更新恢复保留冻结布局；API准备继续核验目标 |
| CLI读取到缺失/链接/损坏sender配置或冻结预算矛盾 | 明确要求对账，保留原现场 |
| 无限账号缺 sender 预算 | 生成 memory_mib=0，仍检查并发及原生身份 |
| 全局缺省/空值/unlimited | 使用无限模式，保留宿主余量与待迁移有限预算预检 |
| 未知mem或非法swap | 明确拒绝 |
| 无限策略遇到CLI/API活动、评审、更新门禁或后台预启动 | 保留旧限额，沿下一次空闲准备迁移 |
| 内存迁移的角色移除或配置发布中断 | 保留原有限画像或reconcile现场，沿原维护恢复 |
| 镜像缺能力、分发/执行体不符或映像未封存 | 准备失败，模型零发送 |
| 活动中变更布局 | 忙门禁拒绝 |
| 请求取消、协议故障或旧代次迟到帧 | 退役并等待物理退出后归还进程计数 |
| 原生方式显式回退legacy | 空闲重建128 MiB sender，另一个账号保持其选择 |
| 后台预启动遇到环境容量已满或需要维护 | 跳过预启动，保留在运行的账号 |
| 补位期间切换内核或绑定代次变化 | 撤销旧补位，迟到进程退役 |
| 批量通道失败、未知能力、绑定或内核代次不符、检查过期 | 环境状态 unknown，显示受控原因 |
| 首轮 checking=true 但身份尚未返回 | unknown/snapshot_pending，显示检查进度，PID 与进程数未观测 |
| 平台 / 账号维护 | maintenance/system_maintenance 或 maintenance/maintenance，仅提供固定说明 |
| 旧代次或过期快照携带 checking=true | 保持 unknown 与原原因，检查进度不授予就绪 |
| 目标 legacy、草稿或普通停止环境 | 按原条件返回 null 或 sleeping；读取保持零模型调用 |
| 目标 native293 但实际仍为旧布局 | 显示等待/维护/受控失败；无 PID 或进程数 |
| 有限预算缺失或账号总量不足 | 分别投影native_sender_budget_missing/account_memory_insufficient；旧sender的native_sender_budget_insufficient继续兼容，已保存选择保持 |

> 场景示例、必需测试与内核随平台交付见 [v3-native-sender-pool-tests.md](./v3-native-sender-pool-tests.md)。
