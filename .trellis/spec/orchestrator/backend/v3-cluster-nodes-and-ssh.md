---
applies_to: [services/orchestrator/cluster_*.py]
triggers: [远程节点改名移除, SSH节点密码认证]
---

# 远程节点管理与 SSH 密码/密钥认证兼容

## Scenario: 人工节点集群、所属执行与停机迁移（示例与测试）

> 核心契约见 [v3-cluster-migration-core.md](./v3-cluster-migration-core.md#scenario-人工节点集群所属执行与停机迁移)。

### 5. Scenarios and Examples

- 正常：准备SSH节点2后，为尚无执行资料的账号1发送`PUT /api/accounts/1/node`，body为`{"node_id":2,"revision":1}`；原统一网关继续使用该账号原令牌。
- 正常：全局CLI为`2.1.293`且账号继承时，账号列表返回该有效版本供迁移确认冻结；本机14条归属中10个账号已软删除，页面`account_count`为4。
- 正常：提交安装收到202后可切页，返回后继续显示后台安装状态；后台作业真实完成后发布prepared。错误用法是用HTTP响应结束判定安装完成，或给所有未知路径返回SPA绕开网关鉴权；正确处理是保留真实后台活动并仅登记已知页面入口。
- 错误用法：直接把数据库内可空的`claude_code_version`作为迁移按钮准入版本。正确处理是返回解析后的`effective_claude_code_version`。
- 边界：人工停用的独立账号迁移仍保留enabled=0，当前HOME/RT及未知字段随完整包保存；后续普通执行沿原准入。
- 错误用法：对已有环境直接PUT换节点。正确处理是`POST /api/accounts/1/node-migrations`，冻结`{"operation_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","node_id":2,"revision":1,"version":"2.1.293"}`并按原操作查询/恢复。
- 错误用法：SSH断连后重新发送模型、OAuth或另起输入。正确处理是先查询原Scope/回执，未知状态保持隔离，明确实际停止后再按原业务恢复。
- 错误用法：合并诊断时用AGY context替换执行位置字段。正确处理是保留两个可选字段，并在同一真实尝试上分别记录平台上下文和冻结的执行位置。
- 镜像检查示例：节点 `Id` 和中央相同，`Architecture` 为空且 `RootFS` 缺少 `Type`。直接复用该引用会让容器创建失败。由 `prefetch_images` 补齐选定平台后，再读取完整的配置和层信息。
- 中央镜像正在运行且 `Available=false` 时，运行状态只说明已有快照可以启动。按实际 descriptor 与同库摘要核对后获取完整制品。用可变的仓库标签补齐可能取得另一份镜像。

- 正常：账号已迁移到Node B，历史请求仍显示原尝试的Node A；跨节点重试逐次显示各自环境和代次。错误用法：用账号当前归属填补旧请求。正确处理：旧记录缺字段时保持未观测。

### 6. Tests Required

- `test_cluster*`覆盖真实双SQLite、私有UDS/SSH、错误Scope/认证、有限证明、未知输入、各执行消费者、迁移CAS和恢复；Node关闭后仅恢复实际停止能力。
- `test_account_cli_settings`通过真实HTTP账号列表核对全局继承、账号覆盖与设置接口一致，软删除隐藏且读取保持账号数据和执行记录；`test_cluster_nodes`核对删除过滤、停用计数、空节点为0、历史归属保留及恢复后的计数。
- `test_cluster_node_installation`覆盖202、同节点去重、版本竞争、安装中移除、作业跨请求门禁、失败重试、线程启动失败及重启中断；`verify_cluster_ui.py`覆盖提交关闭、刷新恢复、自动收口与提交响应中断只读核对。Rust真实组合路由测试覆盖全部管理页面、尾斜杠、公开hello及未知路径鉴权。
- `test_cluster_environment_management`覆盖原HTTP路由、暂停节点管理、大快照、claim延期字段、未知提交保留门禁、实际对账释放及坏回执不推进中央代次；原本机CPU/采集/CRIU测试继续执行。
- 远程维护过期代次用例经原公共入口验证409、零实际停止和零维护租约；AGY诊断单测与`verify_cluster_request_ui.py`验证context与本机execution_location共存、历史未知以及1440/390布局。
- `test_cluster_node_docker`按开关运行随机隔离部署：同一真实Rust网关的双账号双Node JSON/SSE及并发、冻结诊断、原管理HTTP/WS、完整所有权、零代删除、独立迁移故障隔离、Node停机换批及HOME身份保留。上游及凭据均使用合成夹具。
- `test_cluster_recovery_limits`核对大于16MiB且超过100000条的原JSON清单、大profile、摘要/权限/路径限制及固定错误投影。规模演练须实际导出、恢复并核对原树，不以元数据样本代替完整恢复。
- `test_cluster_synchronization`核对旧控制自动停止原地换批、同批幂等、原容器回退、未知角色、未完成迁移、空目标先升级、互斥及平台重启续接。`test_cluster_system_update`核对宿主排空/取消/恢复及真实更新状态机先停止再原地切换的顺序。
- `test_cluster_deployment` 覆盖同 ID 缺配置、导入后内容仍残缺、同名冲突、归属未知和导入错误。`test_cluster_synchronization` 覆盖普通同步及兼容维护在预取失败时保留原角色，以及恢复后按原目标切换。隔离 Docker 同 ID 缺配置的换版验证需要核对两种镜像的补齐、节点健康和原账号资料。
- 中央不可导出回归覆盖节点完整副本复用、中央按摘要补齐、节点匿名按摘要补齐及不匹配拒绝。隔离 containerd 删除测试镜像的压缩层后，应同时观察中央容器仍可运行、镜像 `Available=false`、节点完成补齐。仓库缺层时确认拒绝绑定和原组件仍可用。
- `verify_cluster_node_upgrade.py`的隔离Docker开关覆盖自动控制更新保持原代次、账号镜像变化重建、组件恢复与最新资料保留、历史端大profile。`verify_cluster_ui.py`覆盖统一同步、明确失败动作及390px布局。
- `test_cluster_backup`及原备份测试核对真实SQLite隔离复制、清单/逻辑摘要、同批组合对应和pending恢复事实。`verify_database_definitions.py`核对当前bench5/gateway7及原步骤1—4冻结来源。
- 前端生产构建及`verify_cluster_ui.py`、`verify_cluster_draft_ui.py`、`verify_cluster_request_ui.py`覆盖冻结确认、迟到响应、独立/停用账号、原草稿/WS、历史未观测及390/1440布局；Rust执行fmt与全量测试。
- `test_cluster_nodes`、`test_cluster_main`覆盖批量摘要的只读性、字段白名单、删除过滤、停用账号及失联归属；`verify_execution_node_visibility.py`覆盖账号/环境/请求/任务账号的列表与详情、读取失败、跨节点历史、无尝试和1440/720/390px。节点样式复用ExecutionNodeBadge及兼容入口的renderAccountNode，长标识可换行，手机请求记录保留结果和详情入口。



## Scenario: 远程节点改名与移除

### 1. Scope / Trigger

- 涉及管理员改名、卸载远程节点、读取原节点历史或平台排空时，核对节点操作锁、远端归属证明与持久移除状态。

### 2. Signatures

- `PUT /api/nodes/{node_id}/name` 接受 `{revision, name}`，返回更新后的节点。`name` 限 1 至 80 字符，裁剪两端空白并拒绝控制字符。
- `DELETE /api/nodes/{node_id}` 接受 `{revision}`，以 `202` 返回 `{operation_id, state, phase, reason}`。`GET /api/nodes` 对活动节点返回同形状的 `removal` 或 `null`。
- `POST /internal/v3/system-updates/snapshot` 返回 `{nodes, node_removals, blockers, ...}`。`node_removals` 每项含 `name`、`state`，供原宿主排空读取。

### 3. Contracts

- 改名只写 `cluster_nodes.name` 并更新版本。SSH 登记 JSON 始终保留原字节，供在途迁移、执行、草稿及组件维护验证摘要。历史投影读取归档节点的名称和标识。
- 按节点配置版本和操作锁受理移除，登记 `preparation_json.removal` 并关闭接单。保留已完成或取消的迁移、已关闭的执行和草稿。当前有效归属包含人工停用账号。软删除账号保留历史关联，在移除开始后沿用新账号登记入口。
- 移除按 `checking → retiring_components → clearing_data → completed` 推进。`needs_check` 保留原操作 ID 与检查点，重试不产生新操作。核对原 SSH 主机、安装标记、控制角色、网络与数据根身份后推进。以宿主解析的真实路径和挂载身份识别其他 Docker 绑定源。原数据根可位于独占挂载，子挂载及其他容器共享源阻止清理。先停止控制角色，再移除本节点组件和网络，最后清空原数据根。保留空目录、中央历史及共享镜像。
- 远端清理核对通过后归档节点并释放 SSH 地址。关联到原节点的中央迁移、执行和关闭草稿保持历史视图。原节点独有的日志和产物返回 `410`。已归档且已确认清理的无账号关闭草稿按历史投影平台快照。
- 持久移除纳入平台升级和回退的排空条件。正在执行的移除可以完成，需重试或等待续接的操作使同版本平台更新在切换前结束。宿主在实际请求节点备份前保存 `node_backup_requested`，排空退出时仅收口原操作已经请求的备份。

### 4. Validation & Error Matrix

- 名称非法返回 `422`。本机节点、旧版本、有效账号归属、活动迁移或执行、未关闭草稿和组件维护返回 `409`。
- SSH 断线、原数据根身份变化和共享挂载返回可重试的 `needs_check`。已安装节点首次缺少归属证明时保持未归档。被新数据占用的原数据根仍须保留。
- 合法版本重试同一删除动作时返回原回执。移除已完成的节点由历史定位读取，远程文件接口返回受控 `410`。

### 5. Scenarios and Examples

- 已取消的迁移仍指向旧节点。执行 `DELETE` 后跟踪 `removal`，远端确认空目录后原 SSH 地址可再次登记，迁移记录沿原节点 ID 查询。
- 其他容器通过软链接挂载本节点的目录。比较容器报告的路径字符串会漏判，应该使用 SSH 宿主解析实际路径和文件系统挂载位置。
- 平台等待排空时收到移除待重试。宿主释放原平台门禁并提示从节点管理续接。原节点清理完成后重新发起更新或回退。

### 6. Tests Required

- `test_cluster_nodes`、`test_cluster_draft_schema` 覆盖改名换版、有效账号门禁、终态历史、断线重试、同地址登记和远程文件状态。
- `test_cluster_removal` 覆盖源路径别名、独占挂载根、嵌套挂载和清理幂等。隔离双节点验收使用真实 SSH 与 Docker，验证共享挂载阻断和回执丢失后的续接。
- `test_system_update_snapshot_lock`、`test_cluster_system_update` 覆盖移除期间的升级与回退门禁、待重试快速退出、归档后的历史投影和其他节点状态保护。`verify_cluster_ui.py` 覆盖改名、账号门禁、进度及重试。



## Scenario: SSH 节点密码认证与旧密钥配置兼容

### 1. Scope / Trigger

修改节点登记 DTO、私有认证存储、OpenSSH 命令与隧道、管理表单或节点安装配置诊断时适用。节点用户名沿原配置，认证方式支持私钥和 SSH password。

### 2. Signatures

- `POST /api/nodes`：在原配置上增加 `auth_method: private_key|password`，缺省为 private_key；只写 `private_key?:string|null`、`password?:string|null`。
- `GET /api/nodes` 的 SSH 投影增加 `auth_method`；本机为 null。NodeConfiguration 继续作为公开配置的严格模型。
- `SshNode.save_password(password)` 保存私有密码；命令由 `_command` 统一认证，Docker、sender、PTY 继续建立独立连接。
- `NodeInstallationConfigurationError` 仅公开缺失的 `V3_DEPLOYMENT_ID/V3_RELEASE/V3_CONTROL_IMAGE/V3_ACCOUNT_IMAGE` 名称，准备接口返回 409。

### 3. Contracts

- 所选认证方式必须对应唯一非空材料。私钥长度 64～32768 字符；密码长度 1～4096 字符，拒绝 NUL、CR、LF。密码保留前后空格、中文及 Shell 特殊字符。
- 私钥与密码排除 model_dump 和 repr，秘密仅进入中央节点专属私有文件；目录 0700、文件 0600。公开 config_json 仅保存配置。密钥节点省略默认 auth_method，保持已发布严格读取器的字段集合；密码节点显式保存 auth_method=password。
- 密码文件通过无链接目录访问及 O_NOFOLLOW 打开，fstat 核对当前 UID、常规文件和私有权限。sshpass 通过单独继承的文件描述符读取密码，业务 stdin、argv 和环境继续排除密码。
- 密码认证限制为 password 和一次密码提交，关闭公钥及键盘交互回退。两种方式继续固定主机公钥、known_hosts/HostKeyAlias、StrictHostKeyChecking，禁用用户 SSH 配置、代理及 agent。
- 命令、独立 Docker/业务/PTY 隧道共享认证构造。超时、失败和关闭按原归属回收进程及 socket；sshpass/OpenSSH 错误仅映射固定公开原因。
- 表单只提交所选材料；切换、成功、关闭和卸载清理秘密。既有节点在线换密和二次认证属于独立范围。
- 固定宿主模板与应用镜像分别维护。旧模板需按 SYSTEM-UPDATES.md 校验原字节、策略摘要及资源设置，通过原服务锁/存储锁同步，再沿维护门禁重建控制端。V3_RUNTIME_URL 沿模板采用中央回连地址。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 空密码、冲突材料、非法方式或控制字符 | 422 固定参数说明，排除原输入 |
| 错误密码 | 检查记录 unreachable，reason_code=authentication_failed |
| 主机公钥不符 | 拒绝连接，固定 host_key_mismatch 原因 |
| 密码文件为链接、公开权限或错误 UID | 拒绝使用该凭据 |
| 缺少中央安装配置 | 409 列出配置名，保留原准备状态 |
| 旧节点缺 auth_method | 默认私钥；新密钥节点继续可由旧版配置模型读取 |

### 5. Scenarios and Examples

- 正常：原主机配置加 `{"auth_method":"password","password":" 合成密码! "}`，保存原值并完成检查；连接复用及服务重启后重连均读取本节点私有文件。
- 边界：原请求只含 private_key，继续以密钥登记；公开列表显示 private_key，数据库保持原字段集合。
- 错误用法：同时提交 password 和 private_key，或把密码拼进 sshpass 参数、Shell、环境或业务 stdin。正确处理是唯一材料校验与独立文件描述符传递。
- 回退：密码节点要求包含 sshpass 的新控制程序；回退旧程序前先完成密码节点账号迁移和引用收口。私钥节点保留旧格式。

### 6. Tests Required

- `test_cluster_password` 核对严格 DTO、原值保存、只写/repr、目录权限、符号链接拒绝、重复登记清理、默认密钥持久字段和安装配置诊断。
- `CLUSTER_SSH_PASSWORD_TEST=1 ... -m unittest test_cluster_ssh_password` 使用合成密码与隔离回环 Docker sshd，核对正确/错误密码、主机指纹拒绝、特殊字符和大 stdin、实际 Docker SDK、三类隧道、重连及进程清理。夹具构建见 `deploy/flower2api/fixtures/ssh-password/Dockerfile`。
- 原 `test_cluster_nodes/test_cluster_ssh/test_cluster_backup` 回归，实际已发布 NodeConfiguration 重读新密钥配置；前端构建及 `verify_node_password_ui.py` 核对认证切换、掩码、唯一凭据、清理和 1440/390 布局。


