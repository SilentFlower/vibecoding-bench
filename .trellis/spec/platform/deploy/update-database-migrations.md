---
applies_to: [deploy/flower2api/**, services/orchestrator/database_migrations.py, services/gateway/src/store/**]
triggers: [自动数据库迁移, 语义版本展示, 原操作恢复]
---

# 平台自动数据库迁移与版本展示兼容

## Scenario: 自动数据库迁移与原操作恢复

### 1. Scope / Trigger

v3 的双 SQLite、签名发行及固定宿主执行器共同改变持久合同。适用数据库为 `bench/db.sqlite` 和 `gateway/gateway.sqlite`。gateway 的 PostgreSQL 继续使用原初始化语义。常规在线范围仅接纳已登记并完成旧程序兼容演练的迁移。

### 2. Signatures

```text
python3 -m database_migrations plan|apply|verify --operation-id <UUID> --target-version <N>
claude-code-gateway database-migrations plan|apply|verify --operation-id <UUID> --target-version <N>
python3 deploy/flower2api/upgrade_system_updater.py --policy <绝对路径> --source-root <核验源码根> --service <原服务> [--apply]
python3 deploy/flower2api/upgrade_system_updater.py --policy <原策略> --service <原服务> --recover <原UUID> [--apply]
system_schema_migrations(migration_id TEXT PRIMARY KEY, version INTEGER NOT NULL UNIQUE,
  checksum TEXT NOT NULL, applied_at TEXT NOT NULL, operation_id TEXT NOT NULL)
system_release.migration_registries(root: Path) -> dict
system_release.BENCH_SCHEMA_SOURCES: dict[str, str]
system_release.GATEWAY_SCHEMA_SOURCES: dict[str, str]
```

bench 默认使用 `/data/db.sqlite`，本地维护可显式传 `--database`。gateway 从原配置读取连接。宿主固定入口、参数、精确候选镜像和单库挂载，关闭维护容器网络并采用只读程序层；发行附件只提供版本声明。

### 3. Contracts

- 两库登记为 `{schema_version:1,database,steps}`；每步固定 `id,version,predecessor,checksum,engine,kind,rollback_mode`，要求连续前驱、`engine=sqlite`、`kind=schema|data`、`rollback_mode=compatible`。冻结各自`baseline.1`，当前登记以源码版本链为准。增加版本需同时实现对应执行分支及演练。
- 合同为按 key 排序、紧凑 UTF-8 JSON 登记的 SHA256。Python 冻结定义使用忽略文档/注释的 AST 摘要，Rust 使用测试段之前的纯定义原字节摘要。冻结 SQL、默认值、历史画像及命名空间依赖归纯迁移模块所有，普通业务查询和页面改动保持合同。
- 发布校验与DDL扫描共用步骤ID到精确源路径的映射：gateway.baseline.1→database_schema.rs、gateway.proxies.2→proxy_schema.rs、gateway.proxy-sync.3→proxy_sync_schema.rs、gateway.session-policy-blocks.4→session_policy_block_schema.rs、gateway.account-platforms.5→account_platform_schema.rs、gateway.request-records.6→request_records_schema.rs，均位于网关src/store。仅当前登记中的对应路径拥有DDL定义；同名业务文件不豁免。每个网关步骤都核对源码摘要，未知步骤、缺失来源和摘要漂移在签发前拒绝。
- bench映射为`bench.baseline.1→database_schema.py`、`bench.cluster.2→cluster_schema.py`、`bench.node-executions.3→node_execution_schema.py`、`bench.node-login-drafts.4→node_login_draft_schema.py`、`bench.agy-environments.5→agy_environment_schema.py`，均位于编排服务根。`system_release.BENCH_SCHEMA_SOURCES`与定义扫描共用该唯一来源表，每个已登记步骤均核对摘要；集群离线备份/换批沿[账号环境共同合同](../../orchestrator/backend/account-runtime-v3.md)及`deploy/flower2api/CLUSTER.md`。
- AGY与集群共存时保留已发布bench1—5的身份与摘要。AGY节点分配增量 `bench.agy-nodes.6` 映射到 `orchestrator/agy_node_schema.py`，同一路径进入 `install_system_updater.SOURCE_FILES`。旧开发分支`bench.agy-environments.2`与正式版本2存在身份分叉，继续在写入前受控拒绝。
- 安装或回退在冻结和排空快照检查 `agy_update_blockers`。当前远程 AGY 归属和未收口迁移会在切换中央或节点组件前给出处理原因。已验证停止且归档的远程环境保留历史。详见[反重力账号节点迁移](../../orchestrator/backend/agy-node-migration.md)。
- 固定宿主源码包须在仓库外以`python -I`导入`manage/system_updater/system_release`。`install_system_updater.SOURCE_FILES`包含迁移执行器的全部纯定义依赖，AGY环境步骤对应`orchestrator/agy_environment_schema.py`；开发树的PYTHONPATH不能补足交付包漏项。
- 临时迁移磁盘清单定义限`services/orchestrator/cluster_archive_schema.py`纯模块，由定义扫描核验；它在每次迁移私有临时目录建立和删除，不进入bench业务版本链。同名业务文件及业务模块中的DDL继续拒绝。
- 自哈希Rust模块使用 `concat!("#[cfg(", "test)]")` 构造测试分隔标记，保证迁移执行和结构校验也进入摘要。源码内直接写完整分隔字符串会使字节切分提前停止。首次发布前修正新增定义需同步登记摘要；已发布步骤继续冻结。
- CLI 返回 `database,contract,current_version,target_version,steps,state,reason`；执行完成保留原台账 operation_id。已知台账摘要冲突或版本断链拒绝；旧程序读取兼容新增版本返回 `compatible_newer`。
- 旧库迁移前核验稳定账号核心字段。迁移完成且写入成功台账之前、以及已登记库 plan/apply 时，复核冻结基线的最低表/列、SQLite 亲和、主键及完整性。允许兼容新增表/列；非主键数字亲和支持历史兼容。空库沿相同初始化建立基线。
- v2 清单保留原字段，设置 `schema_version=2,compatibility.updater=2`，新增 `migrations:{protocol:1,plan,evidence}`。两个资产精确名为 `database-migrations.json`、`database-compatibility.json`，按大小和原字节 SHA256 绑定签名。计划包含两库版本、合同和完整步骤链；证据绑定候选源码、两类镜像配置摘要、旧版清单/镜像/合同及 upgrade/candidate_read_write/previous_read_write/idempotent 四项成功断言。
- v2 使用独立 `updates/v3-migrations` 通道，首发继承旧受信发行。`updates/v3` 保留 v1 及原最高序号，仅刷新时间和签名。受信新通道 ref 404 才允许读取旧通道；已有通道资产缺失直接失败。正式证据要求干净同批镜像。
- 从空闲现场关闭门禁并排空，停止双端并确认数据库 FD 退出后，保存同操作私有双库快照。回执绑定 deployment、operation_id、epoch、原发行、权限/归属及每库文件/逻辑摘要；空间预算先于迁移。默认保留最近两组完成快照，另外保护活动恢复引用，异常目录保留并报告。
- `database_snapshot` 仅公开 `state,completed_at,bytes`；`database_migrations` 按库公开 state 和 target_version。页面显示快照、迁移、数据恢复及具体阻断原因，未知值保留可见。
- 兼容维护流程将托管节点加入原维护范围。最终排空快照冻结节点集合，`prepare_nodes`在中央切换和双库快照前收齐同 epoch 停止回执，`resume_nodes`在新控制就绪后恢复同一作业，最终健康核验后开放接单。节点原地作业以 `data_policy=in_place` 保留当前资料。内部 `POST /internal/v3/system-updates/nodes` 沿原更新凭据、operation_id 和 epoch，只接受 prepare/status/resume/restore/rollback/cancel-preparation。内部活动由 `reserve_maintenance` 按原维护身份登记。快速维护流程见[中央快速换版合同](./update-agy-delivery-and-quick.md#scenario-中央快速换版与节点独立更新)。
- `cluster_nodes={phase,nodes}` 公开节点进度。兼容维护流程返回受控 preparation 及运行标记。原控制配置和恢复日志保留在节点私有目录。取消先等原辅助进程收口，再恢复原组件。兼容流程中，新中央重启须由原宿主明确 resume 授予本次 boot 身份。后台断线沿同一操作重试。
- `release_started`前的失败恢复原中央数据；新Node原地作业只切回旧控制与账号组件，保留当前HOME、工程和节点执行库，不生成全量副本或隔离目录。历史Node快照作业继续沿原成组快照恢复，持久完成边界先于程序恢复。已重新接单后的恢复沿当前资料反向切换组件。历史中央缺少内部节点维护接口时首次接入按集群离线SOP执行；后续同能力版本可统一维护。
- `release_started` 先于实际释放准入持久化。此前失败按原 UUID 恢复同组两库和原程序；恢复意图先于暂存复制和替换，支持部分两库完成。账号重建后的六项生命周期登记以原身份和 CAS 续接，再恢复原环境。`database_restored` 先于原程序启动落盘，重启收口保护原程序后来写入。重新接单后的显式回退保留当前数据。
- 底座首次能力接入默认预览，持有独立接入锁；完整备份后发布 `updater-upgrades/<UUID>/upgrade.json`。未完成日志阻止新接入。`--recover` 默认预览，允许服务 inactive，按精确原/新源码 SHA、原策略/状态副本摘要、空闲门禁及服务归属验收，持有服务锁和存储锁后恢复原版并验证 socket。恢复再次中断继续原 UUID；后来状态、外来源码及后续接入日志触发现场保护。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 缺稳定核心字段、已登记库缺必要字段、类型/主键异常 | CLI 非零，拒绝登记成功 |
| 重复 ID、前驱断链、校验和改变、未登记结构定义 | 构建或维护验证失败 |
| 旧开发AGY版本2与正式集群版本2身份分叉 | 迁移CLI非零，保留原数据及原台账 |
| 迁移步骤无对应源码、来源缺失、同名文件冒充所有者、增量定义依赖业务模块 | 来源或所有权校验失败，禁止签发 |
| 同合同仅历史许可列表变化 | 允许常规兼容安装 |
| v2 附件、来源清单或实际镜像证据不符 | 阻止准备/安装及兼容发布 |
| 快照空间不足、写入者未退出、损坏或外来快照 | 停止迁移并保持原操作恢复权 |
| 维护窗口中迁移/候选健康失败 | 同组双库及原程序恢复 |
| 已持久开放准入或存在后来操作 | 保护当前数据，按兼容回退或对账收口 |
| 底座接入中断 | 显示原 UUID，先预览 `--recover`，再显式 apply |
| 恢复副本摘要、服务、源码或后续接入记录发生外来变化 | 保留现场并拒绝覆盖 |

### 5. Scenarios and Examples

正常：旧预热版本通过 v1 底座一次接入能力后，在 `/updates` 准备并安装签名 v2；双库自动快照、迁移和验收，完成后轮换快照。

边界：bench 台账已为1而 gateway 仍为0时进程中断，使用原操作恢复同组双库。原程序已经启动后再次中断，按持久恢复标记继续收口。

错误用法：以台账存在代替结构验证，缺少 `accounts.token` 仍标记成功。正确处理：旧库核心准入、完成后最低结构复核及已登记复核均执行，缺列保持非零退出和原台账。

错误用法：底座源码替换中断后重新发起接入。正确处理：按日志原 UUID 执行 `--recover` 预览，复核后追加 `--apply`；服务停机沿同一恢复路径执行。

错误用法：CI 测试依赖终端额外设置 PYTHONPATH。正确处理：脚本自举所属项目路径，并以 `env -u PYTHONPATH` 验证 workflow 默认入口及独立 discover。

错误用法：只复制基线源码的夹具通过后，直接把新迁移加入发行；或仅按文件名跳过DDL扫描。正确处理：真实仓库执行所有权检查，夹具覆盖全部已登记定义，并同时验证来源路径、纯定义及每步摘要。

错误用法：合并AGY时覆盖已发布的`bench.cluster.2`，或重复赋值迁移来源表。正确处理：保持集群1—4并追加`bench.agy-environments.5`，所有步骤进入同一来源映射；旧开发分支台账保持受控拒绝。

### 6. Tests Required

- `verify_database_definitions.py`：DDL 所有权和冻结摘要；业务模块 DDL、触发器/视图及纯定义外部依赖必须被拒绝。
- `test_database_definitions.py`：真实仓库入口通过；修改任一增量文件的后续DDL使扫描验收及data_contracts都失败；同名文件、业务依赖、未知步骤和缺失来源分别拒绝。历史发行已经登记的步骤须与发布附件逐字段一致。
- 两库迁移测试：空库、旧库、重复执行、台账冲突、兼容新增；缺列/类型/主键异常拒绝登记。Python 增量事务失败保持数据与台账。
- AGY集成回归覆盖bench4→5和gateway4→6、原账号/节点归属与历史台账保持、旧程序读写、重跑幂等及AGY开发版本2整库不变的受控拒绝。`test_system_workflow.test_frozen_updater_can_import_build_helpers`复制实际SOURCE_FILES并在仓库外导入全部三个助手，防止纯迁移模块漏包。
- `test_system_host.DownloadProgressTests`：全镜像缓存不按全量体积预留，部分缓存只拉缺失角色；离线包命中直接验证加载，新增包按缓存文件系统检查所需字节，旧partial先清理，ENOSPC传播并清理下载文件。`test_system_updater.test_prepare_failure_keeps_current_and_gate_open`核对准备失败时原发行、开放门禁及切换前边界。
- `test_system_database.py`、`test_system_migrations.py`：WAL、空间、损坏/外来快照、部分复制/替换恢复、保留轮换、同合同准入及开放后的数据保护。
- `test_system_upgrade.py`：来源/服务归属、失败恢复、源码/策略/状态替换真实进程终止、按 UUID 预览、恢复再次中断、重复恢复及后来状态保护。
- `verify_database_compatibility.py`：真实旧库→候选→原程序读写、重复迁移及快照恢复；结果绑定精确镜像及合同。默认环境独立入口必须工作。
- `verify_system_update.py --migration-manifest <候选清单>`：真实旧底座接入、固定源码独立导入、双库半完成中断、恢复后启动中断、健康失败、账号部分角色恢复、显式回退及最近两组快照断言。
- 页面真实浏览器覆盖迁移计划/阶段、未知状态、断线重连、390px 以及冻结 UUID/revision；合成环境真实模型请求计数为0。



## Scenario: 平台语义版本展示与旧发行兼容

### 1. Scope / Trigger

修改正式发行元数据、前端版本展示和构建/发布输入时适用。

### 2. Signatures

- `deploy/flower2api/platform-release.json` 精确字段为 `schema_version:1`、`version:string`、`changes:string`。
- `read_version(path)` 校验规范 `v<major>.<minor>.<patch>` 及说明；`signed_changes(metadata)` 生成受控首行 `平台版本：v1.0.0` 与正文。
- `ensure_forward_version(current,previous)` 检查受信前后发行；`GET /api/system-updates/version` 精确返回 `{version:string|null}`，响应设置 `Cache-Control:no-store`。

### 3. Contracts

- 新发行首版 v1.0.0；修复递增补丁，功能递增次版本。元数据为唯一维护源，build 派生只含version的 `runtime-build/platform-version.json`，两者均纳入源快照摘要。control最终阶段将派生文件复制到 `/app/platform-version.json`；frontend/backend编译输入及Cargo源码缓存键排除版本元数据。account沿原组件复用合同，更新器始终选择目标control。
- 发布端从同一元数据生成现有签名 changes，GitHub 标题使用可读版本。原 release/sequence/镜像/清单摘要及 v1/v2 字段集合保持原合同。
- 发布前从原已签目录取得最新完整清单并核对大小、摘要及格式；旧目录按签发时刻验证，允许正式发布刷新过期通道。不同源码使用相同或更低语义版本拒绝；同源重跑允许相同版本。
- 当前平台版本从控制镜像固定文件读取，独立于宿主更新器。按1024字节上限、普通文件、禁止跟随链接及严格JSON校验，只接受唯一version字段及规范ASCII语义版本；缺失或损坏返回null。浏览器通过原管理鉴权桥的精确GET白名单 `/runtime/api/system-updates/version` 读取；其它方法及子路径沿原拒绝规则。
- Dashboard与SystemUpdates优先显示运行时版本。读取失败、旧端404或null时，只按已验签目录中的current_release精确匹配回退；缺当前项时使用既有未知/历史文案。最新可用版本始终属于可用发行展示。视图独立取消旧读，卸载及迟到回执失效。
- 旧发行字节保持可追溯，缺元数据展示历史构建日期及技术详情；CLI 和内核按账号分别展示实际来源。
- 更新列表默认突出当前与最新可用项，历史折叠，同一列表只保留一个详情展开。安装确认冻结真实 release、摘要、revision 及显示标题，轮询保持原参数。
- 时间按浏览者时区显示，技术详情保留原始标识；UTC 存储及安装参数沿用。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 非规范版本、空说明、未知元数据字段 | 构建/发布拒绝 |
| 不同源码复用版本、版本倒退 | 发布拒绝 |
| 原清单大小或摘要不符 | 发布拒绝 |
| 版本文件缺失、超限、特殊文件、链接、JSON或版本非法 | 返回version:null；前端按当前发行回退 |
| 更新器未接入、不可达、目录缺当前发行 | 运行时版本独立可读并展示 |
| 管理会话缺失或错误 / 写方法或子路径 | 沿原鉴权拒绝 / 沿原白名单拒绝 |
| 历史发行缺可读版本 | 日期及技术详情 |
| 目录不新鲜或安装现场变化 | 原更新合同要求重新检查/确认 |

### 5. Scenarios and Examples

- 正常：v1.0.0 → 修复 v1.0.1 → 功能 v1.1.0；同一源码 Action 重跑保留原版本。
- 边界：原系统仍使用严格 v1/v2 清单，版本信息沿受信 changes 兼容展示。
- 正常：同一代码从v1.17.2递增到v1.17.3，frontend/backend复用缓存，control内版本文件与API变为v1.17.3。边界：宿主更新器离线时版本仍显示当前控制版本。错误用法：当前项退出目录后显示目录最新版本。正确处理：使用运行时版本，缺失时保留未知语义。
- 错误用法：把 ci 编号直接改名后作为安装参数。正确处理：语义版本用于展示，安装使用原受信身份。

### 6. Tests Required

- `test_system_platform_version` 覆盖实际元数据、历史说明、递增和不同源码拒绝；`test_system_release` 验证原签名与字段合同。
- `test_system_update_version` 覆盖真实ASGI只读响应、鉴权、no-store、大小及文件/JSON边界；网关测试覆盖精确GET白名单。实际manage快照测试核对版本派生、源码摘要及编译输入边界；真实Docker两版本对照核对frontend/backend命中缓存与最终文件变化。
- `verify_runtime_platform_version.py` 覆盖两个实际入口的运行时优先、旧端404、null、非法值、目录缺当前项及更新器未接入/不可达，并用实际组合函数验证乱序、取消及卸载。
- Vue/TypeScript 生产构建和 `verify_management_ui.py` 覆盖当前/最新/历史、单展开、取消零写入及两个浏览器时区。


