---
applies_to: [services/orchestrator/cluster_*.py]
triggers: [人工节点集群, 所属执行, 停机迁移]
---

# 人工节点集群、所属执行与停机迁移（核心契约）

## Scenario: 人工节点集群、所属执行与停机迁移

### 1. Scope / Trigger

- 人工分配改变Docker、HOME、工作区和出站执行位置，中央继续持有账号策略、唯一Gateway凭据所有权、任务和准入权威。默认`local`节点保留原单机路径。
- 首版使用中央可达的Linux x64服务器、同批control/account镜像、专用SSH密钥及已核对主机公钥。控制、业务和PTY通道各自保持原生命周期；操作规范见`deploy/flower2api/CLUSTER.md`。

- 账号、运行环境与请求诊断公开展示节点归属及原执行位置时沿本合同。

### 2. Signatures

```text
GET/POST /api/nodes
GET /api/accounts -> effective_claude_code_version:string, claude_code_version_source:account|global
POST /api/nodes/host-keys
POST /api/nodes/{node_id}/check
POST /api/nodes/{node_id}/prepare -> 202，返回已登记的公开安装状态
POST /api/nodes/synchronize -> 202，服务端选择当前可信批次并返回 {items}
ArchiveIndex(path): Mapping，临时磁盘清单
ProfileReference={sha256:HEX64,bytes:int>=2}
NodeDeployment.prefetch_images(node) -> tuple[str, Image, Image]，返回账号批次及已核验的节点控制、账号镜像
NodeSynchronization.install(installer,node_id,revision,maintenance=None,stage_only=False,late_restore=False) -> dict
GET /nodes、已登记管理页面及其尾斜杠地址 -> SPA HTML
PUT /api/nodes/{node_id}/enabled
PUT /api/nodes/{node_id}/name -> 更新显示名与配置版本
DELETE /api/nodes/{node_id} -> 202，返回原移除操作状态
GET/PUT /api/accounts/{aid}/node
GET/POST /api/accounts/{account_id}/node-migrations
GET /api/accounts/{account_id}/node-migrations/{operation_id}
POST /api/accounts/{account_id}/node-migrations/{operation_id}/{resume|cancel}
POST /api/environments/{environment_id}/maintenance {operation,expected_generation?}
cluster_node_ops.py check|status|stop|up --data-root PATH --host-data-root PATH
cluster_backup.py backup --data-root PATH --backup-dir PATH --epoch HEX32
node_backup.py verify-cluster --central-backup PATH --node-backup PATH [--node-backup PATH]
```

- bench追加`bench.cluster.2`、`bench.node-executions.3`、`bench.node-login-drafts.4`，定义分别归`cluster_schema.py`、`node_execution_schema.py`、`node_login_draft_schema.py`所有。新增`cluster_nodes/account_node_assignments/node_migrations/node_executions/node_login_drafts`；旧账号默认归属local，保留冻结基线摘要。
- Node持有`node-execution.sqlite`受限投影，默认本机迁移目标使用`node-execution-local.sqlite`。完整中央可写库和管理员凭据保持中央所有。

- `GET /api/accounts` 可选追加 `node:{node_id,node_key,node_name,kind,enabled,revision,phase}|null`、`node_observation:{state,stale,observed_at}|null`。账号身份使用外层 `id`；`ClusterStore.assignment_summaries() -> dict[int,dict]` 批量只读，归属版本取分配记录的 revision。

### 3. Contracts

- 节点迁移选择器从`GET /api/accounts`读取有效CLI版本；列表与`GET /api/accounts/{aid}/cli-settings`共用`_resolve_account_cli_version`，账号版本优先、全局版本兜底，并返回`claude_code_version_source`。读取列表只生成投影。
- `GET /api/nodes`的`account_count`只统计关联到`accounts.deleted_at IS NULL`的归属，包含人工停用账号；软删除的历史归属继续保留，零账号节点返回0。
- 节点安装在返回202前核对原配置并持久化`preparing`、预留更新活动；单节点后台线程持有原操作锁及有限续接证明，结束后保存`prepared/failed`并释放活动。重复同版本提交复用在途安装，版本变化仍拒绝；安装期间移除节点返回409。启动失败释放原锁与活动；服务重启将旧`preparing`标为`needs_check`，保留原目标和私有日志，后台沿原操作重新核对组件。
- 节点页提交受理后关闭确认窗，处理中及等待状态按3秒读取原节点列表，已托管空闲节点每15秒核对自动同步进度；离页清理轮询，返回页面从持久状态恢复。安装中禁用重复安装与移除；提交结果未知先只读核对，错误按受控说明显示。
- Rust为Vue已登记管理页面显式提供SPA入口及尾斜杠别名，包含`/nodes`；页面登录仍由Vue原守卫处理，管理API与未知路径保持原鉴权边界。
- `NodeLocation={node_key,account_id,environment_id,assignment_revision}`核对安装、正式账号和分配标记；具体工作另冻结实际环境`generation`、原source、操作和内容摘要。分配版本、环境代次、草稿身份及租约代次分别使用各自模型。
- Node私有UDS由同批control的长驻`cluster_agent`持有真实runtime/jobs。SSH只调用`cluster_agent_client`固定操作；轻量入口、Actor和SSH共用具体操作白名单，控制查询/续接保留独立槽位。
- 中央持有真实Gateway租约与原QuotaGuard许可。`ExecutionLeaseProof`只传`owner/generation/expires_at/exclusive/shared_cli`，从Gateway回执投影时保留其原`phase`在中央核对，claim后使用更新的截止时间。证明过期关闭新启动和输入；原Scope可恢复停止能力，实际停止确认后才释放原许可。
- 原Pi/Projects、Run、续聊、场景、私有评审和独立程序沿冻结工作调用Node原执行器。中央保留调度、预算、业务接受及最终验收；文件、日志、统计和快照从原执行位置读取。未知输入只查询同操作收据，已提交模型和未知RT交换保持单发。
- `TransportBinding`沿原字段，远程endpoint固定为中央`V3_RUNTIME_URL`的`/cluster-transports/v2/{deployment_digest}/{node_key}/{environment_id}/{assignment_revision}`。中央剥离服务认证后经独立SSH业务socket转发，核对账号/环境/实际代次与认证，保留原请求字节、SSE、取消和用量路径。
- legacy/native293及账号count_tokens、usage、遥测、预热和受管OAuth出站遵守同一节点归属及原代理。后台固定目标继续关闭自动重定向；独立账号使用当前Node HOME，绑定账号保持Gateway唯一刷新权和Node AT-only。
- 原`CredentialOwnership`继续管理关联、解绑、归还、重授权和退休。Node先持久原操作意图并确认真实角色停止，再发布原绑定结果和完整材料；迟到普通prepare不得写回旧绑定。published回执仅能重读原结果。原账号解绑后，配置缓存按实际Node SQL绑定允许新正式所有者接管原Gateway ID。
- generation=0的未准备独立正式账号退休仅建立无凭据停用投影，核对原账号/环境/分配、未知资料和实际角色，不为删除创建CLI或OAuth。投影中断按同一分配标记接续。
- 人工停用bench账号可迁移，保留enabled原值。独立迁移沿原owner/profile锁、持久maintenance归属、实际源fence和完整校验执行，保持lease=null；绑定迁移沿原真实排他租约。提交前取消先确认目标停止再恢复源；CAS后继续原目标激活。
- 暂停节点关闭普通新工作。不启动CLI的设备纯读、原操作停止及凭据交接收尾继续核对原Scope。节点容量或连接未知保持可见，其他节点独立准入。
- CPU、物理采样、私有请求快照、采集/CRIU和环境维护按人工归属落到Node原方法；中央先发现实际代次，前后核对归属及SSH配置，再CAS镜像环境。CPU保留原在线调整语义；采集/CRIU以每调用`lease_gateway/lease_owner`消费真实中央租约，避免替换共享runtime.gateway。
- 维护页面冻结`expected_generation`并原样交给所属执行路径。远程CC携带该字段时须为严格整数并匹配重读后的实际代次，在租约及停止前拒绝旧页面；Node再核对原Scope的generation。历史CC调用允许省略字段，本机CC的null沿原可选调用；AGY维护按其独立合同必填严格整数。
- 配置/维护SSH结果未知时，中央保留关闭的原租约；显式环境对账确认实际停止后释放。原Node配置审计和实际状态用于重读，不以TTL单独认定停止。原授权/凭据待确认继续由原协调器收口。
- 环境管理私有输入沿Actor的2MiB预算；响应预算由共用`response_limit`决定：请求快照8MiB，其余4MiB，服务端、轻量客户端和SSH一致。快照仍由原`read_capture`执行6MiB文件、UUID、账号和保留期校验；模型业务流不经该JSON预算。
- 环境摘要从Node原读取器取得采集/CRIU设置，Gateway观察仍核对环境、代次、内核及采样时效。缺失或失联显示未知。请求诊断的可选`execution_location={node_key,environment_id,generation,assignment_revision?}`来自同次已验证传输并沿原JSON持久化；历史缺字段保持未观测。Run详情使用原执行账本定位。
- AGY尝试同样从已核验TransportBinding冻结execution_location；当前本机执行的node_key为local、assignment_revision为空，与平台/凭据/工具轮的context独立共存。字段缺失保持未知，禁止根据当前账号归属补写历史位置。
- Node从首次安装保存自己的更新目录与实际镜像来源。来源校验沿原`image_reference`命名合同支持自定义批次；正式签名发行仍使用原独立规则。已托管节点后台自动识别当前目标；同批幂等复核，跨批经原工作排空、停止、原地切换组件后恢复，保持原HOME和身份。历史中央首次能力接入及离线应急沿集群停机SOP。
- 节点镜像预取按中央的实际 OCI 平台、根文件系统 `RootFS` 和 `vibebench.product/role/release` 标签核对目标。Docker 返回平台清单时，以所选平台的 `Available=true` 确认可导出性。节点现有引用完整时先复用。跨 daemon 的不同 ID 以原始配置摘要核对；中央不可导出时，核对两端同库同摘要和平台配置。
- 节点缺完整副本时，优先从中央流式导出并沿固定 SSH 通道导入。中央不可导出时，用其实际 OCI descriptor 或镜像 ID 与同库 `RepoDigests` 共同固定摘要，先在中央补齐。中央仍无法导出时，节点可匿名按该摘要拉取，核对仓库摘要、平台、层及角色批次后才绑定目标标签。Docker API 1.48 起在导出和导入时传递选定平台。旧 API 沿单平台归档接口。
- 自动同步与兼容维护先核验两类镜像，再登记新切换日志并开始排空。普通同步的镜像预取可让位于中央切换，兼容维护在预取前后复核原 `operation_id` 和 `epoch`。预取失败保留尚在运行的原角色，公开原目标及固定失败原因。已有切换日志的作业沿原阶段收口。
- 原迁移使用磁盘SQLite索引逐条读取和写出兼容的`{identity,entries,excluded}`清单，取消清单16MiB及100000条业务上限。临时定义由`cluster_archive_schema.py`纯模块所有，索引随当前临时目录删除；业务库版本台账保持原链。单条元数据解析预算128KiB，路径、类型、权限、逐文件/整包摘要、冻结实际字节与真实剩余磁盘继续核验。
- 迁移export/verify-import/prepare-import及大profile prepare-files取消UDS/SSH总时限。迁移包和profile取消600秒总传输时限，HTTP逐次读写15秒、SSH连接与存活检测保持。排空默认沿原操作等待并续约，服务关闭或租约变化终止推进。
- 普通profile准备以1MiB作为通路选择阈值，大文件进入私有摘要文件；迁移同样使用`profile_references`。固定文件名仅`.credentials.json/.claude.json/settings.json`，实际长度、SHA256、0600权限、单链接和归属逐次核验；绑定账号先去除RT。历史端通过固定受限适配复用其原锁、类型和准备器，身份算法沿原版本。
- `record.progress.stage`只表示实际处理步骤，确认阶段仍由原回执推进。reconcile公开固定`failure={code,stage,message,action}`，历史缺字段使用原通用提示；任意底层正文及私有路径排除出公开投影。继续迁移保持原operation_id和所有权，提交前取消继续先撤销目标再恢复源。
- 节点同步私有日志保存原目标、配置摘要、原控制/镜像、账号与隔离收据。并发最多两台，单节点组件切换与两端迁移共用操作锁。运行中的迁移先完成后同步；登记后尚未建立目标副本时可先同步空目标。暂停迁移按下述维护兼容规则核对实际停止和原租约，保留迁移资料及关闭的账号准入，只升级组件。
- 同步核对真实jobs、流、草稿、独立验收、凭据交接和实际角色。暂停接单偏好独立保存。停止原角色和控制后原地切换组件，作业持久data_policy=in_place；不生成数据根全量副本或隔离恢复副本。旧在途复制进程按作业ID及原镜像确认后停止。新控制失败在账号更新前恢复原实例；账号恢复已开始则保留当前现场继续。相同账号镜像以原撤销fence复用原角色和代次，镜像变化交原生命周期重建；回传传输绑定按实际账号镜像批次核验。
- 全局完整备份收齐同部署、同epoch的中央及全部登记Node快照。SQLite复制使用原backup API；离线固定副本读取使用immutable，避免生成WAL辅助文件改变清单。组合恢复核对安装身份、归属/分配和实际环境，保留pending/reconcile事实。

- 账号节点摘要从单次 SQL 读取有效账号与未删除节点，明确选择公开字段；账号停用继续返回归属。观察复用原缓存，state为reachable/unreachable、observed_at为秒、stale沿原60秒判定。列表读取不连接Node、不准备环境。
- 网关账号按外层 `cc2api_account_id` 关联节点摘要，通过同源 `/runtime/api/accounts` 批量读取。账号列表沿原5秒刷新；隐藏和卸载取消读取，代次丢弃迟到回执；读取失败保留原身份并标记归属待刷新。
- 账号与环境显示当前归属，请求列表只读末次 `last_attempt.execution_location`，详情从独立返回的有序 attempts 读取各次及末次位置。历史位置禁止用账号当前归属回填；只有真实node_key=local才显示默认本机。缺字段显示节点未观测，零次尝试显示无执行尝试。

### 4. Validation & Error Matrix

| 条件 | 期望 |
| --- | --- |
| Node参数或私钥格式非法 | 固定校验错误，不回显输入材料 |
| 账号版本继承全局或人工停用 | 列表仍返回有效CLI版本；停用账号仍计入节点归属 |
| 账号软删除 | 账号列表隐藏且节点计数排除，原历史归属保留 |
| 安装前缺必需配置、配置版本不符或平台维护 | 409，保持原组件归属 |
| 后台安装失败或服务重启中断 | 持久状态分别为failed或needs_check；释放活动后允许明确重试 |
| 已登记页面直达、刷新或尾斜杠 | 返回HTML；原管理API与未知网关路径继续鉴权 |
| 主机公钥、Scope、绑定、分配或实际代次变化 | 拒绝原提交，保留原归属及恢复定位 |
| malformed Node结果携带较新代次 | 结果校验失败，中央镜像保持原代次 |
| 远程维护携带过期或非整数expected_generation | 原公共入口返回409，在租约与实际停止前拒绝 |
| 旧证明、未知输入、未收口执行或RT未知 | 新业务保持关闭，查询/原停止继续按原范围 |
| Node暂停或bench人工停用 | 普通准入沿原门禁；允许合同中明确的管理或迁移操作 |
| 原快照缺失/过期/损坏 | 分别返回原404/410/503合同 |
| 配置准备回包丢失且尚未提交Node | 按本次唯一owner回查并收口原租约 |
| Node配置/维护提交后回包未知 | 保留原租约，实际停止对账后释放 |
| 源离线、资料不全或目标校验失败 | 保留原迁移阶段与维护状态 |
| 大清单、大profile或长迁移 | 逐条清单及独立文件通路，按实际空间与摘要核验 |
| 源导出暂停且目标无副本 | 空目标可先同步；原迁移随后按同一操作继续 |
| 工作或凭据维护未完成 | 保存等待原因，按原目标自动重试 |
| 同批组件 | 幂等核验，账号状态沿原生命周期保持 |
| 同 ID 的目标平台内容残缺 | 定向导入后重读确认两类镜像，成功后才切换。导入或复核失败时保留原目标供重试 |
| 中央运行镜像的目标平台 `Available=false` | 先核验并复用节点完整副本。无副本时按已冻结摘要补齐。摘要不匹配或仓库缺内容时在排空前失败 |
| 同名目标内容冲突或残缺引用归属未知 | 拒绝覆盖，保留原组件并提示核对节点制品 |
| 组合备份缺Node、错epoch或错安装归属 | 完整性校验拒绝，保留已生成快照 |
| 节点不可达、观察过期或账号列表读取失败 | 保留已保存归属，分别显示不可达、过期或待刷新 |
| 旧请求缺执行位置或请求无上游尝试 | 分别显示节点未观测或无执行尝试，原记录保持可读 |

> 示例、测试及远程节点管理见 [v3-cluster-nodes-and-ssh.md](./v3-cluster-nodes-and-ssh.md)。
