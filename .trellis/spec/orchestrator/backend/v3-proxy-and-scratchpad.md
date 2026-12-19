---
applies_to: [services/orchestrator/**]
triggers: [交互式任务代理保存, 环境列表有界并发, CLI scratchpad]
---

# 代理引用保存、环境列表有界汇总与 CLI Scratchpad

## 代理引用与有界日志读取补充

`GET /internal/v3/proxy-references`沿用内部服务鉴权，返回任务账号及登录草稿的规范连接摘要、公开身份与complete。绑定任务由网关权威配置去重；未初始化运行时、损坏草稿、未知连接、未决选线或读取跨越选线活动代次使complete=false。摘要不转发浏览器；目录公开及删除保护见[代理目录合同](../../gateway/backend/proxy-directory.md)。

`GET /api/runs/{rid}/transcript?tail_bytes=131072`沿用可见运行与原artifact路径校验，可选范围1024～1048576。仅seek读取尾部，丢弃首个不完整行，以`X-Log-Truncated`标记截断；省略参数继续完整FileResponse，支持原独立页面。`test_run_log_tail.py`使用合成文件验证边界与兼容入口。

### 运行产物与公开抓包预览

- `GET /api/runs/{rid}/file?path=...` 先执行 `_require_visible_run`。普通运行通过 `AccountRuntime.run_workspace_path` 按 runs.environment_id 和既有摘要别名解析物理项目目录，避开 workspaces 兼容链接。每级目录使用 `O_NOFOLLOW`；拒绝私有目录、链接、设备和FIFO，文本最多64KiB，并区分空文件、二进制和截断。
- 工程运行复用现有冻结 `artifact_file` 读取器；场景运行选择与文件列表一致的最新冻结评测。历史预览不能回落到当前活动工作目录。
- `GET /api/runs/{rid}/capture?path=...` 继续经过可见性、run_kind和抓包目录归属检查，复用 `capture_file_preview` 的公开元数据白名单。路径最长512字符，拒绝原始请求/响应正文；错误返回受控400/404。
- 浏览器文件读取拥有独立取消信号及代次。切文件、关闭详情和换运行后，旧读取不能覆盖当前内容，也不能重新打开窗口。



## Scenario: 交互式任务代理保存

### 1. Scope / Trigger

适用于`task_proxy.py`、任务proxy-selection接口与引用完整性；后台`proxy_sync.py`继续保持原幂等同步语义。

### 2. Signatures

- 内部`GET/PUT /api/accounts/{aid}/proxy-selection`由Rust公开桥调用。PUT模型`TaskProxySelectionIn`只允许StrictStr的selection_revision、connection和operation_id。
- `save_selection(..., ownership_guard=None, authorize=None)`：既有身份/环境上下文中比较并保存；生产入口传入凭据guard与票据领取回调。
- `TaskProxyActivity.track(operation_id)`为完整请求上下文；`references(read)`核对读取前后活动与代次。

### 3. Contracts

- 版本以服务密钥HMAC绑定`['task-proxy-v1',task_id,binding_id,connection]`。绑定账号从网关config读取实际连接；独立账号恢复原五个分列字段，支持HTTP80、SOCKS1080、IPv6及转义认证。直连为空连接。
- PUT在UPDATE_GATE内先登记活动，再取owner→profile非阻塞锁，重新读取可见账号、核对凭据归属和版本。忙碌登录或停用账号拒绝；同配置只回读。副作用前领取网关一次性票据，绑定回调携带相同operation_id。
- 独立任务再取得environment锁，确认无jobs及sender活动，停止并移除旧实例，保留持久资料。DB锁仅包围SQL；WHERE比较任务ID、绑定及五个旧代理字段，只更新代理字段。
- 绑定任务持owner/profile调用网关许可，禁止先持environment锁再反向等待quiesce；网关代理始终是权威。内部私有响应必须经Rust白名单投影。
- 活动集合与原编排锁共同归单进程。异常退出清理活动，重复operation拒绝且保留原登记。读取引用前后的活动及generation必须一起核对，避免提交刚完成后把旧引用当作完整快照。跨服务超时所有权见[任务选线合同](../../gateway/backend/proxy-directory.md#scenario-任务账号选择与超时事务保护)。

### 4. Validation & Error Matrix

身份缺失404；ProxySelectionConflict按changed/busy/disabled返回409；其它维护错误为固定409说明，读取不可用503。取消在前端保持零PUT。提交前失败保留原数据库代理；提交后回读失败或回执不确定时重新读取权威配置，不宣称已经撤销。

### 5. Scenarios and Examples

正常：独立任务选目录后五个代理字段更新，凭据与限额保持。边界：直连清空主机/认证并将端口置null。错误：把后台同步的“源已变化则完成”用于交互保存；正确处理为明确版本冲突。错误：只在引用读取结束检查active；正确处理还要拒绝跨活动代次的旧快照。

### 6. Tests Required

`test_task_proxy.py`覆盖SQLite版本/绑定/删除、直连、停止失败、锁释放、实际main入口、票据领取前登记及跨代次引用。`verify_task_proxy_api.py`覆盖真实HTTP公开投影、私有字段隔离及45秒超时。全量`PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -m unittest discover -s services/orchestrator`；真实Docker恢复由发布阶段验证。




## Scenario: 环境列表有界并发只读汇总

### 1. Scope / Trigger

修改`main.v3_environments`及环境状态汇总性能时适用。

### 2. Signatures

- `GET /api/environments`、浏览器桥`GET /runtime/api/environments`继续返回按名称排序的公开环境列表。
- `v3_environments() -> list[dict]`；`_v3_environment_summary(row, ownerships, native_preparations, native_preparation_error) -> dict`负责单环境投影。

### 3. Contracts

- 协调器先读取有资格的环境行，并各一次读取凭据归属摘要及原生准备快照；每轮最多三个ThreadPoolExecutor工作者，按输入顺序收集结果。空列表直接返回空数组。
- 每个工作者使用独立`copy_context()`保留请求上下文，数据库连接在工作者内创建并finally关闭；共享的本轮摘要只读使用。
- 保留owner→profile→environment的非阻塞核对、只读Docker状态、代次归属和原异常合同。列表不能唤醒容器、刷新凭据或等待维护锁；无跨请求状态缓存。

### 4. Validation & Error Matrix

| 条件 | 期望 |
| --- | --- |
| 四环境完成顺序不同 | 最大并发3，返回顺序沿SQL名称排序 |
| 空列表 | 空数组，单环境汇总调用零次 |
| 维护锁占用/快照缺失 | 沿原维护提示与未知状态合同 |
| 单环境原异常 | 沿原异常传播，不伪造成功投影 |

### 5. Scenarios and Examples

正常：四环境分成最多三路读取，先完成的环境也按输入位置返回。边界：请求上下文中的身份在每个工作者内保持。错误用法：把SQLite连接或同一个Context对象并发交给全部工作者；正确处理是工作者独立连接，每次提交复制上下文。

### 6. Tests Required

`test_environment_summary`断言并发上限、排序、ContextVar、空列表与异常；`test_account_runtime`继续覆盖只读身份、维护锁、删除/草稿过滤与公开字段。`verify_native_environments.py`及`verify_environment_cpu_summary.py`保持列表、CPU换代和编辑草稿回归。



## Scenario: CLI scratchpad 私有磁盘与启动恢复

### 1. Scope / Trigger

- 修改账号CLI的`/tmp/claude-1000`挂载、停止转存、重建、评审交接、备份或节点迁移时适用。实现归`cli_scratchpad.py`，调用入口沿用账号运行环境的原锁、空闲门禁和维护租约。

### 2. Signatures

- `preserve_cli_scratchpad(runtime, row: dict, container) -> None`：在停止原CLI前保全可读取的内存盘。
- `prepare_scratchpad_mount(runtime, row: dict) -> Mount | None`：准备账号独立磁盘卷，返回原容器路径的挂载。
- `restore_cli_scratchpad(runtime, row: dict, container, *, fresh: bool = False) -> None`：恢复原临时路径，或核验磁盘挂载。`fresh=True`只由已创建新空CLI的角色入口传入。
- `scratchpad_runtime_registered(root: Path, environment_id: str) -> bool`：核验允许在目标节点重建的工作目录协议。
- `remove_scratchpad_volume(runtime, row: dict) -> None`：全部角色移除后核验并清理卷元数据，持久文件继续独立保存。

### 3. Contracts

- 镜像标签`vibebench.cli-scratchpad-protocol=1`启用候选布局；已有`cli-scratchpad`资料继续进入保护逻辑。目录按不可变environment_id持有，HOME、原session路径、执行source和账号身份沿原映射。
- 持久根为`cli-scratchpad/data`，UID1000。Docker local overlay使用私有空lower、磁盘upper及work，目标固定`/tmp/claude-1000`，参数含`noexec,nosuid,nodev`。CLI继续UID1000、能力清零、只读根和no-new-privileges。普通`/tmp`沿原tmpfs。
- 管理记录属于root私有目录，协议身份为`{protocol:1,environment_id}`。`legacy.json`另绑定`container_id/generation/node_key/started_at/archive/sha256`；`restore.json`和`restored.json`绑定目标`container_id/started_at/archive_sha256`。转存流最多512MiB、清单最多100000条，拒绝路径逃逸、设备及链接父目录，核对文件内容与元数据并持久化后发布。
- Docker归档接口对隔离tmpfs的视图不作为转存依据。可信标准库程序通过原CLI的exec流导出，并在CLI实际挂载命名空间中恢复。导出结束复核源StartedAt，启动身份变化阻挡发布并保留上次快照。
- 同容器、同StartedAt且没有待恢复记录时，当前文件是权威状态，恢复入口直接沿用。启动身份改变或旧回执缺少started_at时，须先取得匹配本次启动与快照摘要的恢复完成证明，再允许新转存，避免空tmpfs覆盖唯一旧快照。恢复失败保留待恢复门禁及原包。
- 卷名称、真实宿主路径、driver、选项和标签绑定部署、节点及环境。管理容器路径使用data，Docker挂载源使用host_data。实际能力探针核验UID和挂载标志；新布局尚未发布时，能力不足可沿用tmpfs，已有磁盘资料要求兼容节点继续恢复。
- `runtime/scratchpad-mount/mount.json`与持久`layout.json`共同证明目录归属；已登记目录只含mount.json、lower、work，lower必须为空，目录保持管理端私有。创建归属标记先于lower/work，部分创建按同一身份续接。未知同名内容保留并阻挡挂载接管。
- 本机完整及精简备份保全真实数据。节点集群接线由集群任务持有：节点导出须在`scratchpad_runtime_registered`通过后动态排除工作目录，未知同名目录随迁移包保全。回退候选须识别并保护磁盘资料与最新HOME。
- 内存收益按退出tmpfs的shmem独立报告，普通页缓存、cgroup、进程内存及磁盘成本分别解释。接纳性能以固定sender、同宿主交错配对和明确负载的证据为准，实际发行镜像另做节点灰度。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 转存失败、磁盘满、内容变化或源启动身份改变 | 保留原实例及上次快照，阻挡后续停止移除 |
| 本次启动尚未恢复旧快照 | 拒绝新转存，保留原包及恢复定位 |
| 恢复失败或目标有未知内容 | 保留待恢复门禁及原文件，按同一恢复身份重试 |
| 外来环境、卷标签或挂载选项不符 | 拒绝复用与清理 |
| 已登记工作目录出现未知内容或外来标记 | 拒绝挂载及迁移排除，保留现场 |
| 未登记的同名历史目录 | 迁移保全；挂载接管要求先对账 |

### 5. Scenarios and Examples

- 正常：空闲旧CLI完成转存后重建，新CLI在原路径读取同一session文件，真实历史会话继续执行。
- 边界：转存后停止失败，源仍在同次启动中继续写入；对账沿用最新文件，下次转存保存新内容。
- 错误用法：CLI重启后先对空tmpfs转存。正确处理是先按旧快照恢复并保存本次启动证明，再允许新的转存。
- 错误用法：仅根据目录名称排除历史文件。正确处理是核验双份协议和私有目录，未知目录随迁移包保留。

### 6. Tests Required

- `test_cli_scratchpad`覆盖原路径、权限、硬链接/符号链接、三会话、源启动变化、同次启动继续写入、未恢复快照保护、旧回执、磁盘满、发布/恢复中断、跨账号及节点归属、完整/精简备份；集群迁移文件工具由集群交付追加验收。
- 登录草稿夹具提供实际镜像Config/Labels结构，`test_login_drafts`继续验证旧布局删除、重试和对账；账号及评审运行环境回归核对原门禁与停止顺序。
- `deploy/flower2api/verify_scratchpad_storage.py`在无外网隔离Docker中使用真实官方CLI和模拟上游，验证原会话续跑、两账号内容归属、安全挂载、重启前后快照保护、能力不足回退及3×8MiB退出tmpfs。性能配对模式覆盖真实sender、并发、吞吐、TTFT、分位延迟、冷启动和CPU。


