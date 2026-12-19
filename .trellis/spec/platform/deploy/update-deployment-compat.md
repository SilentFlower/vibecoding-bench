---
applies_to: [deploy/flower2api/**, services/orchestrator/**]
triggers: [单部署名称切换, CLI临时文件持久化, 历史账号集群升级]
---

# 部署命名切换与两阶段升级兼容

## Scenario: Flower2API 单部署名称切换与完整快照

### 1. Scope / Trigger

正式包、Compose 项目/网络、账号容器名称或固定宿主更新器交接发生变化时适用。v1.4.0 建立新的正式维护基线；当前旧来源和已签材料承担首次交接及失败恢复，后续正式升级与回退从该基线起算。持久目录、部署 ID、V3 配置、内部归属标签、签名发行身份及资源策略保持原合同。

### 2. Signatures

```python
runtime_names.image_reference(role: str, release: str, *, namespace: str = '', legacy: bool = False) -> str
runtime_names.matches_image_reference(reference: str, role: str, release: str, *, namespace: str = 'ghcr.io/silentflower') -> bool
runtime_names.account_rebuild_required(before: dict, after: dict) -> bool
runtime_names.deployment_network_names(deployment: str) -> tuple[str, str]
runtime_names.account_container_prefix(deployment: str, *, legacy: bool = False) -> str
```

`POST /internal/v3/system-updates/environment` 输入保持 `operation_id,epoch,environment_id,generation,action,allowed_image_ids`，新增 `action=retire`。沿原内部鉴权和 `X-V3-Update-Token`；返回 `environment_id,generation,state,origin`，retire 成功为 stopped、原 generation、origin=null。

### 3. Contracts

- 新构建及正式发布单写 `flower2api-control/account:v3-<批次>`；正式前缀为 `ghcr.io/silentflower/`。旧读取仅接受精确仓库、角色和批次。原签名字节、仓库/配置/内容摘要及标签校验继续执行。数据库兼容演练从已验签 reference 取得仓库并按 registry_digest 拉取。
- 新控制项目及网络为 `flower2api-<deployment>`。账号基名为 `flower2api-<deployment SHA256 前12位>-<完整环境ID>`，CLI/sender 继续原后缀，完整 sender 名最多63字节。网关只接纳本部署和环境的新/旧精确发送绑定，其余 URL、账号、版本、秘密校验继续执行。
- `account_rebuild_required` 比较 content_sha256 和 reference 去除标签后的仓库。跨仓库即使内容相同也重建；同仓库同内容仅换标签继续复用。更新预览、选择、实际重建及恢复使用同一判断。
- 固定宿主包 SOURCE_FILES 包含 `orchestrator/runtime_names.py`。已有 v2 沿同协议源码维护 SOP 刷新，精确冻结源码 SHA、ExecStart、策略与受信模板摘要，在 service/storage 锁下替换并核验原状态；失败恢复原文件、策略和服务。
- 控制寻址必须只命中本部署新/旧受信网络之一。切换按实际 ID 停止控制角色；只删除冻结的原项目、原 ID/镜像且已停止的角色，继续核对同一操作/epoch 的 blocked 门禁。
- 新控制网络上线后，只临时接入当前数据库登记且属于冻结环境集合的网络角色。核对原版/候选镜像、精确名称及全部归属标签，采用 `docker network connect --gw-priority=-1 --alias <原精确名>` 保留 tun0 默认出口。沿原 network-guard 更新管理白名单，地址只取本部署新网关及实际双控制 IP。已接网角色仍重新应用管理白名单；停止环境保持停止。
- 维护快照对环境生命周期锁最多等待1秒。持续占锁仍阻断。宿主对切换/重建后的新鲜排空证明使用5秒重试窗口，单次请求沿原 HTTP 超时；最终 capture 在 blocked 阶段必须取得 ready=true 的完整快照才冻结角色来源。
- 环境动作仅对两类副作用前409使用5秒重试窗口，单次请求沿原 HTTP 超时：`平台在途工作尚未排空`、`其他环境仍有在途工作或未知证据`。重放同一操作、epoch、代次及请求；身份冲突和提交结果未知沿原失败恢复处理。
- 首次失败恢复旧解析器前，由候选程序沿持久 environment_intents 收口已登记新来源角色。retire 逐项核验原/候选最多两个精确镜像 ID、角色登记、CLI 孤儿、sender、作业及租约；允许兄弟环境的来源证据待恢复，全局 active 仍须为零。移除角色后保留账号、环境及 HOME，恢复继续服从 release_started 边界。restore 仍要求兄弟环境证据完整。
- 新包可见性及匿名拉取在生产切换前验收。历史正式包保留；宿主回收继续保护当前、最近两个完整组合及全部容器/恢复引用。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 未知仓库、错角色/批次或摘要/签名冲突 | 拒绝读取、准备或切换 |
| 控制网络缺失或同时命中新旧网络 | 拒绝寻址 |
| 原角色 ID、镜像、项目、标签或停止状态不符 | 拒绝删除/接网 |
| 快照持续未知或动作期限内未排空 | 保留阻塞，进入原失败恢复路径 |
| retire 的 token、epoch、代次、允许镜像或实际活动不符 | 403/409，保留维护门禁 |
| 原身份及源码证明一致，完整验收通过 | 持久提交并沿原状态机释放准入 |

### 5. Scenarios and Examples

- 正常：旧名部署排空并冻结完整来源，切换新控制项目和网络，临时交接账号管理连接，再逐项重建新名角色。原账号身份、HOME、策略和停止状态保留。
- 边界：两个运行环境加一个停止环境迁移；短暂页面查询占锁结束后重新核验，持续锁和真实孤儿进程继续阻断。正式后继版本回退新基线时保留后来业务写入。
- 错误用法：仅比较账号内容摘要就跳过跨仓库重建，或将一次缺失角色的快照持久为完整来源。正确处理：统一比较内容和仓库，并在 blocked capture 取得完整 ready 证明后冻结。
- 错误用法：普通接网修改账号默认网关，或接网后绕开默认拒绝。正确处理：低网关优先级接入，并沿原 network-guard 只授权实际管理 IP。

### 6. Tests Required

- `test_runtime_names`、`test_publication`、`test_system_release`、`test_system_updater`：精确新写旧读、旧签名字节、跨仓库同内容重建、同仓库同内容复用及错误引用拒绝。
- `test_system_host`：受信网络唯一性、冻结角色删除、已接网/停止角色、精确管理白名单、完整 capture、限定409重试、意图先持久及重复收口。
- `test_system_update_snapshot_lock`：真实线程短锁释放后 ready；持续锁仍 blocked。`test_system_update_retirement` 与既有恢复测试：token/epoch/代次、未知角色/镜像/活动和部分恢复边界。
- `verify_system_update.py --migration-manifest <候选清单>`：真实旧名部署进入新基线、两个运行环境和一个停止环境、真实 CLI 孤儿及取消、基线内升级/回退、控制验收失败、部分角色/进程中断恢复、镜像引用保护与精确回收。固定源码刷新另验成功、部分替换、导入失败及重启失败恢复，使用合成身份且真实模型调用为零。



## Scenario: CLI 临时文件持久化的两阶段发行兼容

### 1. Scope / Trigger

首次将账号 CLI scratchpad 从内存盘切到磁盘时，先安装具备恢复能力的管理端，再发布启用布局的账号镜像。该顺序使失败恢复保全迁盘后的最新文件。

### 2. Signatures

```python
validate_release(value: dict) -> dict
compatible_scratchpad(original: dict, target: dict) -> bool
```

隔离验收：`python deploy/flower2api/run_local_verification.py --manifest <本地测试清单> --warmup-pi-only --evidence-dir <全新证据目录>`。项目模式使用既有 `--pi-projects-only`。

签名清单沿原 `compatibility` 对象增加可选字段。发行器从已检查的镜像元数据生成字段。

### 3. Contracts

- `scratchpad_storage`、`scratchpad_activation` 出现时必须为整数 `1`。激活声明同时要求恢复声明。历史清单缺少字段时保持原格式。
- 控制镜像标签 `vibebench.cli-scratchpad-storage=1` 对应构建元数据 `cli_scratchpad_storage=1`。账号标签 `vibebench.cli-scratchpad-protocol=1` 对应 `cli_scratchpad_protocol=1`。元数据缺省为 `0`，发行器仅接受严格整数 `0/1`。
- 兼容阶段仅声明 storage，账号组件内容摘要与原正式发行完全一致。启用阶段增加 activation。目标 activation 为1时，当前发行必须已有 storage 为1。当前 storage 为1时，目标也必须具备 storage 为1。
- 版本列表、回退可用性、prepare/install/rollback 共用兼容判断。宿主失败恢复在已有环境重建意图且原版不兼容时保留维护门禁并拒绝切换。
- 已有宿主更新器 v2 先沿同协议源码维护 SOP 刷新固定源码。冻结来源和原文件摘要，备份并校验服务与状态，失败按原文件恢复。

- `--warmup-pi-only` 通过验证进程内的 `VERIFY_PI_PROJECTS_NAMESPACE=warmup` 选择养号空间；项目模式为 `projects`。验收函数仅接受这两个空间。该参数只作用于合成账号和私有测试数据。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 能力字段为 bool、字符串、0或2 | 清单校验拒绝 |
| activation 存在且 storage 缺少 | 清单校验拒绝 |
| 旧版直接安装激活版 | 宿主操作前拒绝 |
| 兼容版或激活版回退到无恢复能力旧版 | 列表及回退投影标记不兼容，提交入口拒绝 |
| 激活版恢复兼容版 | 保留新布局和最新文件，沿原恢复链执行 |
| 验收函数收到其他 namespace | 准备账号和启动工作前 ValueError |
| 已有环境重建意图且恢复版本不兼容 | 控制切换前拒绝，维护门禁保留 |

### 5. Scenarios and Examples

- 正常：原版 → 兼容版（账号内容摘要一致）→ 激活版。激活失败恢复兼容版，并在原 `/tmp/claude-1000` 读取原会话文件。
- 基础：无新增能力字段的历史签名清单继续校验。兼容阶段账号容器沿原组件复用规则处理。
- 错误用法：仅凭数据库可回退就恢复到旧管理端。正确处理：同时检查 scratchpad 恢复能力，并保留磁盘布局和新增数据。

- 验收正常路径：新环境合成登录、两个依赖目标分别正常启动交付，中间执行原停止/唤醒；核对同一工作区、历史成果复验、UID1000和原路径磁盘文件保留。错误用法是沿旧夹具期待单次指挥交付两个目标；应分别启动两次正常指挥。

### 6. Tests Required

- `test_scratchpad_update_compatibility`：严格类型、全兼容矩阵、真实签名清单、跳过兼容阶段在宿主副作用前拒绝、旧回退隐藏及提交防绕过、健康检查失败恢复兼容版、部分恢复保留门禁、发行能力源自真实镜像元数据。
- `verify_scratchpad_storage.py`：实际原账号镜像与兼容管理代码挂载磁盘并恢复同一真实 CLI 会话，校验账号和兄弟 session 归属。
- 发布前校验兼容阶段账号 `content_sha256` 与线上签名清单相等；正式发行后核对签名、能力声明、来源 SHA 及实际安装耗时。

- 启用验收同时运行养号与项目模式，断言实际挂载的noexec/nosuid/nodev、宿主持久目录文件、双目标交付、21次工具调用、6次TTY输入与零真实模型调用。验证专用镜像按已有只读入口提供测试CA，收尾按随机部署标签删除临时容器、卷和网络。


## Scenario: 历史账号环境的集群升级兼容

### 1. Scope / Trigger

已有单机安装升级到集群版本，或维护快照、环境归属与账号重建阻塞发生变化时适用。历史账号与环境资料继续保留。

### 2. Signatures

- `ClusterService.owns_local(row: dict) -> bool`：判定维护和文件访问的本机归属。
- `ClusterStore.assignment(account_id: int) -> dict`：业务准入只接受有效账号的完整分配。
- `HostDeployment.update_environments(operation: dict, selected: dict, save) -> None`：账号重建前保存新鲜阻塞证明。

### 3. Contracts

- 维护归属读取持久分配和实际节点状态，软删除账号仍沿原本机或远程归属核验。新工作准入继续使用过滤已删除账号的 `assignment`；维护归属成功不能代替业务准入。
- 集群前账号已物理删除且缺少分配的环境，仅在数据库内原环境 ID 与账号引用匹配、状态为 `stopped|retired`、三个角色 ID 均为空、默认本机节点有效时允许旧本机兼容。环境还须没有节点执行、迁移、登录历史以及 `runtime/node-assignment.json|node-fence.json|node-migration-target.json` 标记，环境根和 runtime 目录不得为符号链接。
- 有效账号缺分配、节点缺失或已删除、真实远程归属、孤立环境仍有角色或未知生命周期、任何节点历史和断开标记链接继续阻断本机兼容。
- 本机归属确认后仍核验实际角色、执行登记、租约和维护活动；历史停止状态保持，未知证据沿原排空保护处理。
- 账号重建前 `ready=false` 时，宿主先将最多256条脱敏 `blockers` 持久保存，再抛出包含前三项的错误摘要；外层沿原300字符错误上限处理。该宿主诊断改进随固定源码维护刷新生效。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 软删除账号仍归属本机 | 沿原生命周期逐项核验，已删除账号的新工作准入继续拒绝 |
| 孤立旧环境满足全部空环境及归属条件 | 只读维护核验通过，保留原停止状态与历史资料 |
| 远程、节点异常、分配缺失、角色或节点历史未核清 | 阻断兼容路径，保留原归属与资料 |
| 本机环境存在未收口执行 | 维护快照继续返回具体阻塞 |
| 重建前出现持续阻塞 | 先保存阻塞列表，角色重建和CPU调整保持关闭 |

### 5. Scenarios and Examples

- 正常：旧部署保留软删除账号环境，升级时依据真实本机分配完成核验，运行账号按原流程重建。
- 边界：账号已物理删除的旧空环境保留原环境行，通过全部旧本机条件后继续维护。
- 错误用法：把业务账号查询失败直接解释为远程节点，或把所有缺分配环境当作本机。正确处理是分别核验持久分配、历史停止证据与节点历史，保留业务准入边界。

### 6. Tests Required

- `test_cluster_historical_locality` 使用真实迁移、存储和维护快照，覆盖软删除空环境及停止三角色、孤立旧空环境、业务准入拒绝、有效账号缺分配、远程及已删除节点、未知角色和生命周期、节点执行/迁移/登录历史、断开标记链接及持久活动。
- `test_system_host.HostNetworkNamesTests.test_environment_update_preserves_blockers_before_any_rebuild` 核对阻塞先持久化、错误摘要可定位、角色和CPU操作保持关闭。账号运行及集群草稿、迁移、管理和转发回归继续通过。

