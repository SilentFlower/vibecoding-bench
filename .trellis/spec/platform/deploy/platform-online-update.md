# v3 平台在线更新合同

## 1. 范围与触发

适用于 v3 的签名发行、管理入口 `/updates`（控制台系统更新弹窗）、Python/Rust 共同维护门禁、独立宿主执行器和首次接入恢复。修改这些边界时，应同步核对本文与实际测试。日常操作见 [系统更新 SOP](../../../../deploy/flower2api/SYSTEM-UPDATES.md)；原账号归属和内核生命周期继续由 [账号运行时规范](../../orchestrator/backend/account-runtime-v3.md) 定义。

默认每六小时检查受信目录，安装由管理员触发。宿主执行器独立于两个控制服务运行，使用固定策略和 Compose 模板。发行材料只提供受限声明。

## 2. 签名与入口

### 管理 API

浏览器沿网关会话鉴权访问 `/runtime/api/system-updates`，管理桥转到调度器 `/api/system-updates`，再以私有令牌访问 Unix socket。

| 方法与相对路径 | 请求 | 返回 |
| --- | --- | --- |
| `GET /status` | 无 | 安装能力、revision、实际组件来源、环境来源、当前操作、历史 |
| `GET /releases` | 无 | 已验签发行、目录新鲜度、检查状态及兼容结论 |
| `POST /check` | 空对象 | `202`，异步检查身份 |
| `POST /prepare`、`/install`、`/rollback` | 冻结操作 | `202`，原操作状态 |
| `GET /operations/{operation_id}` | 原 UUID | 脱敏进度 |
| `POST /operations/{operation_id}/cancel`、`recover` | `expected_revision` | `202`，原操作状态 |

核心校验签名位于 `services/orchestrator/system_update_contract.py`：

```python
validate_release(value: dict) -> dict
validate_index(value: dict, highest: list[int] | None = None, now: float | None = None) -> dict
validate_operation(value: dict) -> dict
compatible_data(original: dict, target: dict) -> bool
fetch_repository_file(name: str, commit: str, limit: int) -> bytes
```

首次接入使用 `python3 deploy/flower2api/install_system_updater.py prepare --env <配置> --release-dir <发行目录> --state-root <目录> --public-key <公钥>`；提交使用 `finalize --policy <策略>`。两者默认预览，实际执行显式追加 `--apply`。

## 3. 数据与环境合同

CI 在安装依赖及执行验证前，使用 `actions/setup-python` 显式设置 `python-version: '3.12'`，与 `images/v3/Dockerfile` 的两个正式 Python 阶段一致。验证虚拟环境和后续发行命令继承该解释器。变更次版本时应联合验证锁定依赖与正式镜像。

宿主快照测试及真实兼容恢复演练通过 `sudo` 调用同一虚拟环境解释器，匹配正式更新器的 root 权限，以读取跨进程数据库文件描述符。演练仅显式保留 `V3_SYSTEM_RELEASE_PRIVATE_KEY`，完成后把 `releases/database-compatibility.json` 归属交回 runner，供后续上传与签名发布读取。

### 受信发行

- 独立 Ed25519 密钥由 CI secret `V3_SYSTEM_RELEASE_PRIVATE_KEY` 提供。宿主保存 64 位十六进制公钥，签名原始长度为 64 字节，按原始 JSON 字节验签。
- v1 平台发行 `system-ci-*` 的必需字段为 `schema_version=1`、`release`、`sequence`、`published_at`、`platform`、`build_manifests`、`control`、`account`、`compatibility`、`data_compatibility`、`changes`、`bundle`。平台固定为 `linux/amd64`。
- 组件字段固定为 `release`、`reference`、`registry_digest`、`config_digest`、`revision`、`unpacked_bytes`、`content_sha256`。正式发布镜像仓为 `ghcr.io/silentflower/flower2api-{control|account}`；读取端精确兼容同角色、同批次的历史 `vibebench-v3-{control|account}`，精确来源为 `v3-ci-*`。仓库摘要、配置摘要和内容摘要分别校验。
- v1 兼容能力固定为 `updater=1`、`gate=1`、`bridge=1`、`layout=2`、`cli_install=2`、`credential_ownership=1`、`account_protocols=[1]`。
- 双库 `bench`、`gateway` 各有 `contract` 和 `rollback_compatible`。目标声明必须包含原版合同，才允许在线切换。默认策略仅认可自身合同。新增旧合同需要实际兼容验证。
- 签名目录字段固定为 `schema_version=1`、`sequence`、`issued_at`、`expires_at`、`releases`。目录和签名从同一 Git commit 获取；序号不得低于最高已接受序号。发布有效期为 30 天，校验上限为 31 天。准备和安装需要新鲜目录；回退使用独立验签的已安装历史。
- `fetch_repository_file` 只接受 `index.json|index.sig`、完整 40 位 commit 和 `1..INDEX_LIMIT` 字节上限。Contents API 仅定位固定提交下的文件路径、大小及 blob SHA；原始载荷从 Git Blob API 的 Base64 字段取得，严格核对编码、解码大小及 Git blob SHA，再执行原有 Ed25519 验签。Contents 的 raw 响应及 `content` 字段可能转换二进制签名字节。
- 清单上限 128 KiB，目录上限 256 KiB，版本说明上限 8000 字符，持久状态与操作读取上限 8 MiB。重复 JSON 字段、非有限数字和未知字段拒绝。下载采用固定 HTTPS 来源、有限重定向及有界字节数。

### 冻结操作与响应

冻结写请求精确包含以下字段，Pydantic 拒绝附加字段及布尔值冒充整数：

| 字段 | 约束 |
| --- | --- |
| `operation_id` | 规范形式 UUID，本次操作唯一身份 |
| `expected_revision` | 状态接口取得的规范形式 UUID |
| `target_release` | 精确 `system-ci-*` 发行 |
| `target_manifest_sha256` | 原始清单 SHA256，64 位小写十六进制 |
| `drain_timeout_seconds` | 整数 60～7200，API 默认 60；新确认默认一分钟 |

页面初开及取消重开使用一分钟；显式选择30分钟提交1800秒。已登记操作继续原冻结期限。错误用法：网络重试时重新应用新默认值。正确处理：沿原 UUID 重放原参数，恢复仅核对原操作与现场版本。

同一 UUID 与同一动作、参数重试返回原操作。复用 UUID 改动参数属于冲突。取消与恢复请求精确包含 `expected_revision`。

已接受的 `cancel_requested=true` 是单向持久意图，执行线程写阶段时必须合并该标记。排空后最后一次现场采集完成，再在与取消接口共用的锁内核对取消并持久进入 `switching`。此前接受的取消收口为 `cancelled`；进入切换后的取消返回 `409`。

已接入状态包含 `installed`、`revision`、`deployment`、`current_release`、`components`、`operation`、`busy`、`history`、`checked_at`、`check_error`；管理桥补充 `environments`。未接入返回 `installed=false` 与接入说明。公开操作包含 `operation_id`、`action`、`phase`、`created_at`、`updated_at`、`target_release`、`error`、`blockers`、`cancel_requested`、`cleanup`、`environment_results`、`steps`，迁移版本额外返回 `database_snapshot`、`database_migrations`。`steps` 为 `[{phase, at}]`（`at` 为 `utc_now()` ISO 时间），由 `SystemUpdater._record` 在落盘时比较阶段：与最后一条不同才追加，保留最近 `STEP_LIMIT=64` 条。所有阶段写入（`_phase`、`_finish`、宿主恢复回调直接写 `restoring_data` / `restoring` 后的 `save()`）都经过该落盘口；排空等待反复写同一阶段不重复记录。旧操作没有该字段时公开为 `null`，前端按当前阶段推导。状态额外提供 `migration_capability:bool`。

### 来源、准入与恢复

- `V3_RELEASE` 表示平台来源；`V3_ACCOUNT_RELEASE` 表示选定账号镜像来源。共享只读门禁通过 `V3_UPDATE_GATE_DIR` 接入；调度器通过 `V3_UPDATE_SOCKET_DIR` 连接更新服务。
- 账号私有 `runtime/account-image.json` 固定 `schema_version`、`environment_id`、`release`、`reference`、`image_id`、`protocol`，与真实 Docker image ID、标签及原角色归属共同核验。首次旧角色通过受控生命周期重建建立来源。
- 仅平台变化且账号内容摘要与仓库族均相同时，保留原账号镜像、三角色容器 ID、环境代次及原生布局。账号内容或仓库族变化时逐项重建原本运行的环境；原本停止或退休的环境保留状态。
- 原生环境的升级重建使用目标镜像完整安装表；prepare_sender=False同时归一旧独立选择。带native-platform-managed标签的目标在升级完成前核对双版或历史单版登记、固定制品、发送器身份及代次。首笔请求沿已迁移布局发送，养号作业继续沿原活动保护。
- 历史平台回退由新解析器先retire并将原生配置收口为兼容293根配置，目标旧生命周期随后按实际镜像能力重建；停止环境也收口文件且保持停止。历史选择读取为内置，迁移归属与租约合同见[平台内核迁移](../../orchestrator/backend/account-runtime-v3.md#scenario-请求内核随平台版本交付与历史迁移)。
- 宿主准备先核对已有镜像，只拉缺失角色；Docker负责拉取/加载的实际存储容量错误。离线包缺失时先清理旧partial，再按签名包字节数核对缓存目录所在文件系统的可用空间，错误包含所需/可用字节；已有包继续原摘要与加载校验。准备在关闭门禁及停服前完成，下载失败清理partial。双库快照使用下方独立恢复空间合同。
- 门禁 `admission.json` 固定 `schema_version`、`deployment`、`operation_id`、`epoch`、`phase`、`target_release`、`revision`、`created_at`；phase 为 `idle|blocked`。目录 0700、私有文件 0600，拒绝符号链接等不安全读取。接入后缺失或损坏门禁进入拒绝准入和对账路径。
- 两端活动计数覆盖响应正文 EOF、错误及断连。批次排队等待属于待认领工作；有限分派事务和实际执行计入活动。维护期间保留待认领项，释放门禁或控制重启后继续调度。
- 原工程或登录只能凭实际仍登记的有限作业续接。续接继续检查身份、时间窗口与配额；作业撤销后证明失效。
- 排空核对实际 API、jobs、executions、租约、sender、CLI 孤儿、三角色镜像及未决意图。未知活动阻断切换。排空超时和切换前取消按原操作释放门禁。
- 暂停的提交前节点迁移可随平台维护保留：核对原操作/分配/环境代次/指纹及源隔离，实际API、等待、导入和角色均已停止，原排他租约身份保持。原源和目标资料纳入节点完整备份，维护不重建或激活暂停账号。恢复后仍由原迁移继续；具体字段和测试归[集群迁移兼容与暂停维护](../../orchestrator/backend/account-runtime-v3.md#scenario-集群迁移兼容与暂停维护)。
- v1 安装正常阶段为 `preparing → draining → switching → verifying → committing → cleaning → succeeded`。v2 在排空并锁定切换意图后增加 `snapshotting`；目标为 v2 时执行 `migrating`，随后进入 `switching`。失败恢复增加 `restoring_data`。单独 prepare 在 `prepared` 完成。恢复按持久意图、真实容器、配置 CAS、软件字段 CAS 与双库/身份摘要确定动作；不确定现场进入 `reconcile`。
- 账号部分恢复最多允许冻结的原版和候选两个实际镜像 ID。恢复仍要求环境、代次、epoch 以及原作业证明一致。恢复已释放的门禁前重新检查后来工作。
- `finalize --apply` 与独立执行器共用 `service.lock` 及存储维护锁。原首次接入在状态提交后、门禁释放前后中断，均可用同一发行重试收口。已完成重试保留原 `installed_at`；外来门禁和后来 revision 拒绝覆盖。
- 清理保护当前组合、最近两个完整历史组合、全部容器引用和恢复引用。只精确删除经证明的历史镜像；Docker 删除最后一个 tag 时可同步移除其 RepoDigest。清理失败记录 `succeeded_cleanup_pending`，通过原操作恢复重试。
- 宿主执行器沿既有专项运维边界修复：固定安装源码根及原、新文件 SHA256，核对无活动更新和 `idle` 门禁，停止独立服务后更换精确源码，再启动并复核原安装状态、门禁和签名目录检查。失败恢复原源码及服务。控制镜像发行与宿主执行器源码分别验收。

## 4. 校验与错误矩阵

| 条件 | 行为 |
| --- | --- |
| DTO 类型或附加字段错误 | 管理 API `422` |
| UUID、摘要、发行、等待范围或材料校验失败 | `400` |
| UUID 参数复用、旧 revision、已有活动操作、现场 CAS 冲突 | `409`，刷新状态再确认 |
| Unix peer UID 或私有令牌错误 | 执行器 `403` |
| 独立服务连接失败 | 管理桥 `503`，状态允许重试 |
| 维护期间新业务请求 | `503` 与 `Retry-After`；迟到原登录证明返回 `409` |
| 签名错误、目录回放/过期、数据合同不兼容 | 准备/安装受阻，记录具体原因 |
| 目录文件解码大小、Git blob 身份或签名不符 | 检查失败，保留上次已验证目录 |
| 新离线包缓存空间不足，或Docker拉取/加载容量错误 | 准备失败并显示具体错误，原版继续运行；下载临时文件清理 |
| 准备或排空期间已接受取消；已经进入切换 | 前者保持取消意图并收口；后者取消返回 `409` |
| 未知进程、租约或角色归属 | 阻止切换，按实际阶段等待或进入 `reconcile` |
| 首次接入遇到活动服务锁 | 拒绝提交；按 SOP 停止独立更新服务后重试原 finalize |

## 5. 场景与示例

错误用法：依赖 runner 默认 Python 创建验证环境，随宿主升级到 3.14 后，锁定的 `pydantic-core==2.23.4` 安装失败。正确处理：先显式设置与正式镜像一致的 Python 3.12，再创建干净虚拟环境验证原依赖和测试命令。

正常：管理员读取 status 与 releases，用页面生成的 UUID、当前 revision 和清单摘要提交 install。下载时继续服务；排空完成后切换控制服务，验收成功持久提交并恢复准入。

边界：长响应仍在发送时，活动计数一直保留到正文结束。批次下一项在维护期间等待，当前有限执行结束后计数归零。控制重启保留原待认领项。目录过期时检查新目录；已安装历史仍按数据兼容条件提供回退。

错误用法：收到 `409` 后仅替换 UUID 自动重放原确认。正确处理：重新读取 revision、候选摘要和重建范围，再由管理员确认新请求。

错误用法：在 `_phase` 中追加 `steps`。宿主恢复回调直接写 `operation['phase'] = 'restoring_data'` 后调用 `save()`，会漏记该阶段；排空循环每 0.5 秒重写 `draining` 还会重复记录。正确处理：在唯一落盘口 `_record` 比较当前阶段与最后一条步骤，不同才追加并截断到 `STEP_LIMIT`。

错误用法：把 Contents API 返回的二进制签名作为文本重新编码，或直接信任其中的 Base64 `content`。正确处理：按固定提交取得 blob 身份，从 Git Blob API 读取原始字节，校验大小、blob SHA 及 Ed25519 签名。

错误用法：取消接口已经返回成功，执行线程随后用旧操作快照覆盖取消标记。正确处理：持久写入保留单向取消意图，并将最后一次取消核对与进入切换合为同一加锁边界。

错误用法：首次 finalize 中断后直接写 idle 门禁。正确处理：重试原 `finalize --policy <原策略> --apply`，由原发行、epoch、配置及共享服务锁证明收口。

错误用法：将整个批次等待循环计入维护活动，或以原作业证明绕过配额。正确处理：只登记有限分派和执行，续接保留其他准入校验。

## 6. 必需验证与断言

- CI 权限验证：宿主文件描述符检查采用 root，普通 runner 的 PermissionError 保持失败；同一虚拟环境解释器、明确保留的密钥变量及证据归属回交必须匹配工作流。
- CI 解释器变更：用干净 Python 3.12 虚拟环境安装 `services/orchestrator/requirements.txt`，执行 workflow 中两条 `unittest discover` 命令；检查设置步骤先于验证，且与两个正式镜像的 Python 次版本一致。工作流 YAML、shell 语法和 `git diff --check` 通过。
- `deploy/flower2api/test_system_*.py`：签名、目录顺序/时间、严格字段与大小、数据兼容、同参幂等、revision 冲突、恢复与清理保护；步骤记录的追加与时间、排空去重、宿主恢复路径、上限截断、旧操作 `steps=null`，迁移安装两次 `switching` 均记录。首次接入覆盖 dry-run、状态提交中断、释放响应中断、原 installed_at、外来门禁、后来 revision、配置 CAS、真实文件锁互斥。
- 目录读取覆盖 Contents 载荷转换、真实签名字节保留、错误编码/大小/blob SHA 及非固定来源拒绝；取消覆盖执行线程旧快照、最后一次现场采集中的取消，以及切换后的 `409`。真实 Docker 取消验收断言原控制容器保留且操作最终为 `cancelled`。
- `services/orchestrator/test_system_update*.py`：实际线程/文件准入、ASGI 正文结束、原登录撤销、部分恢复边界；真实 Scheduler + SQLite 验证批次等待不阻塞排空、维护抢先分派、重启续调度、原工程续接与时间窗口/被动配额拒绝。
- Rust `cargo test` 与 `cargo fmt --check`：门禁启动验证、完整 HttpBody 释放、租约与管理桥回归。Vue `npm --prefix apps/web run build` 在仓库根验证类型和构建。
- `verify_system_update_browser.py`：真实构建的系统更新弹窗配合合成 API，覆盖桌面/移动端、直接安装与二次确认、步骤与时间、断线重连、快照与迁移、数据恢复、409、回退/恢复、未接入；断言零脚本异常与零真实模型调用。
- `UpdateRequestTests` 与更新浏览器场景：缺省60秒、严格整数、初开及取消重开一分钟、显式30分钟提交1800秒；已有操作的原 UUID 和期限保持。
- `verify_system_update.py`：随机部署、独立数据根、本地 TLS 和合成密钥下验证真实 Docker 长流排空、控制复用、账号重建、停止状态保留、显式回退、健康失败恢复、部分角色恢复、独立进程中断恢复、容器引用保护与精确回收。Bookworm 二进制沿项目 Docker 构建路径验证兼容性。
- 生产首次接入、CI 私钥配置和真实发行获取由上线单另行核验。进程中断证据命名为进程恢复，宿主重启采用独立现场核验。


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
- 兼容维护流程将托管节点加入原维护范围。最终排空快照冻结节点集合，`prepare_nodes`在中央切换和双库快照前收齐同 epoch 停止回执，`resume_nodes`在新控制就绪后恢复同一作业，最终健康核验后开放接单。节点原地作业以 `data_policy=in_place` 保留当前资料。内部 `POST /internal/v3/system-updates/nodes` 沿原更新凭据、operation_id 和 epoch，只接受 prepare/status/resume/restore/rollback/cancel-preparation。内部活动由 `reserve_maintenance` 按原维护身份登记。快速维护流程见[中央快速换版合同](#scenario-中央快速换版与节点独立更新)。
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


## Scenario: 构建与手动发布解耦及 v3 升级连续性

### 1. Scope / Trigger

准备正式发行，或修改 v3-build.yml、v3-release.yml、两个 Python 发布入口、发行序号或固定宿主源码包时适用。v3/Flower2API 按小版本沿原部署演进。

### 2. Signatures

- `release_ci.validate_publish_source(build: dict | None = None) -> str`：校验来源，返回当前 `ci-<run_id>-<attempt>`。
- `publish_system_release.check_signing_key() -> None`、`python3 deploy/flower2api/publish_system_release.py --check-signing`：核对实际手动入口和 Ed25519 签名配置。
- `gh workflow run v3-build.yml --ref flower2api`：只构建验证。
- `gh workflow run v3-release.yml --ref flower2api -f publish=true`：明确发布。
### 3. Contracts

- 发版先预览、再执行。读取签名更新目录中的最新发行及其源码 SHA，并读取目标远端分支当前 SHA。按两者的实际提交和文件差异拟定版本及更新说明，区分用户可见改动、维护改动和候选之外的本地提交。预览应注明目标分支、候选 SHA、更新说明、数据库迁移或安装注意事项、验证状态及待确认范围。先展示完整说明，等待发起人确认本次版本和范围。
- 经确认后，将预览的版本与说明写入并校验 `deploy/flower2api/platform-release.json`。若另建发版准备提交，推送前核实候选到最终发行 SHA 的新增差异仅为已确认的发行元数据和文档。触发发布前重新读取目标远端引用，确认它指向最终发行 SHA。候选内容、版本或说明变化时重新展示并确认。触发后核对 Action 的 `headSha`，偏离时立即尝试取消并核对实际远端发行状态。
- 正式发行使用原签名流程。成功后核对 GitHub Release、受信目录、签名清单、版本说明和来源 SHA 对应一致。生产实例安装沿独立授权流程。
- v3-build 的 push/目标 PR 分支为 v3、flower2api，另有手动构建。权限 contents:read，checkout 关闭持久凭据。push/PR 执行数据库定义与发行合同代码检查。只有 workflow_dispatch 继续准备缓存、原生/AGY制品、构建双镜像、验收AGY并上传原本地清单；发布副作用为零。
- v3-release 仅 workflow_dispatch；布尔 input `publish` 默认 false，必须明确选中。本仓 v3/flower2api 分支可发布，同一runner冻结实际SHA。每次平台发布直接完成一次代码检查、缓存与制品准备、双镜像构建、镜像验收、最近四或八来源（按数据合同分级）真实旧库升级/回退演练，再推送与签名；仍是单个 4 核 job，job 内并发见下方构建缓存与有限并发验收场景。只有发布job取得contents/packages写权限。独立V2内核job沿原入口和条件运行。
- 跨运行候选的导出、上传、解析、等待、换批和兼容证据复用已撤去，`full_build` 与演练CLI的 `--reuse` 同步退役。手动构建用于提前诊断，随后发版仍完整执行本次发布路径，Docker/Cargo缓存继续帮助复用编译结果。
- 两路推送与离线gzip归档在全部标签预检并创建原started标记后并行执行；上下文等待全部作业退出，全部成功才原子交付最终包及完整清单。失败保留原attempt标记，最终交付路径不暴露临时包。大包只上传正式Release，Actions发行artifact保存诊断清单及兼容证据；签名发行与原子目录完成即具备安装条件，构建缓存post独立收尾。
- 两个 Python 发布入口共用来源校验：`GITHUB_ACTIONS=true`、`GITHUB_EVENT_NAME=workflow_dispatch`、`V3_PUBLISH_CONFIRMED=true`、精确 repo/ref，以及 `GITHUB_WORKFLOW_REF=<repo>/.github/workflows/v3-release.yml@<ref>`。run/attempt 为正整数串、SHA 为40位小写hex；清单批次、revision和clean标记必须匹配。
- 发布预检要求有效 `V3_SYSTEM_RELEASE_PRIVATE_KEY`，用实际 DER 格式确认 Ed25519。缺配置/错误类型在构建及推送前失败。签名私钥仅供手动发布侧使用。
- CI历史目录读取显式使用发布任务的`GH_TOKEN`，sudo仅追加保留该现有临时令牌。`fetch_bytes(...,github_token=None)`及`fetch_repository_file(...,github_token=None)`默认公开读取；显式认证只发往`https://api.github.com/repos/SilentFlower/vibecoding-bench/`，拒绝编码/相对路径绕过及全部认证重定向。分支引用、Contents元数据及Git blob均传递同一令牌；发行附件沿原公开下载，原大小、blob身份、摘要、签名和历史兼容校验保持。
- 工作流拆分后的 run_number 不用作发行序号；从同信任根已验签目录主序号最大值加1，第二项使用实际 attempt。历史目录按签发时刻校验原合同，主序号达到2^53-1时拒绝新发行。完整附件后才普通 fast-forward 推进目录，保留原版本递增与批次不可覆盖规则。
- 原仓库、v3镜像名、system-ci/v3-ci身份、updates/v3-migrations及updates/v3语义、信任根与双库兼容合同保持。管理员从原系统更新页准备/安装；旧底座按既有SOP原地补齐能力。
- `install_system_updater.SOURCE_FILES` 含 manage 的直接依赖 platform_version.py、release_ci.py；固定源码复制后必须能在仓库外独立导入。
- 旧三镜像docker-publish在main与flower2api保留只读退役提示。包清理遵循[旧三镜像包精确退役](../../archive/legacy-images-retirement.md#scenario-旧三镜像包精确退役)。手动入口需在默认main注册；分支同步、正式发布和线上安装分别验收。

### 4. Validation & Error Matrix

| 场景 | 结果 |
| --- | --- |
| 更新说明尚未确认，或预览后的候选内容、版本、说明发生变化 | 停在预览阶段，重新核对范围后再确认 |
| 本地存在未纳入候选的改动，或发布前远端引用偏离确认的 SHA | 本地改动单列说明；远端引用偏离时停止触发 |
| push/PR/构建入口调用发布脚本 | ValueError，Docker/GitHub发布副作用为零 |
| 错误分支、仓库、SHA、工作流或缺确认标记 | 发布前拒绝 |
| 缺私钥、密钥非Ed25519 | 预检失败 |
| CI读取固定历史目录 | 显式传递当前job临时令牌，避免匿名API配额 |
| 带认证访问附件/外仓/编码路径或发生跳转 | 读取前拒绝，认证材料保持在原固定仓库API |
| 历史目录主序号700，新工作流run_number=1 | 发行主序号701，原发行继续可读 |
| 历史签名损坏或序号达到上限 | 正式发行写入前失败 |
| 附件上传或目录并发推送失败 | 原目录受保护，已完成事实保留，无force覆盖 |
| 更新器源码包缺直接依赖 | 独立导入回归失败 |
| push/PR | 只执行代码检查，镜像及制品步骤跳过 |
| 手动构建后正式发版 | 各自完整验证，沿原缓存复用编译结果 |
| 正式构建、镜像验收或兼容演练失败 | 以非零状态停止，阻断镜像发布和签名 |
| 任一路推送或打包失败 | 等待其余作业收口，保留started标记，换新attempt重跑 |

### 5. Scenarios and Examples

正常：读取签名基线和目标远端候选→展示补丁版本与说明→确认→校验并推送发行元数据→核对远端 SHA 后手动发布→核验发行与签名目录→原 v3 管理员按独立授权检查并安装。

边界：迁移通道首发承接原v1签名历史，并在原序号之后生成新序号。

正常：日常push/PR完成代码检查→按需手动构建诊断镜像→正式手动发布完整构建与验收→原升级入口复用本地镜像准备安装。

错误用法：仅修改flower2api中的工作流就宣称v3/main远端自动发布已关闭。正确处理：将精确修复同步至各目标分支并分别验证实际触发规则。

错误用法：把本地 HEAD 当作远端发行范围，或在说明审核后接受新的业务提交。正确处理：以实际远端候选为准，并对变化后的内容重新确认。

### 6. Tests Required

- 发版预检：核对上一份已签名发行及其源码、实际远端候选、版本递增与完整说明；使用 `platform_version.read_version` 和 `signed_changes` 检查预览与元数据投影一致。发布后核对同批发行、运行源码及受信目录。
- test_publication：两分支手动来源通过，自动/未确认/错误入口零Docker副作用，原批次与digest保护成立。
- `test_publication`三方屏障证明两路推送与归档并行，原失败/半批次保护继续通过；`test_system_workflow`覆盖日常检查、手动构建、正式发布的触发边界、权限和顺序，并对实际run步骤执行`bash -n`。
- test_system_publish：真实临时签名、高历史序号、迁移通道首发继承、签名损坏、目录竞争和安全整数上限。
- test_system_workflow：实际YAML事件、权限、零发布步骤、签名预检/兼容演练顺序，以及固定源码包仓库外独立导入。CI测试依赖固定PyYAML 6.0.3。
- actionlint覆盖三个工作流；原系统更新、双库合同及宿主恢复回归继续通过。

## Scenario: 单仓源码布局与冻结资源兼容

### 1. Scope / Trigger

移动 deploy、services、apps、resources 下的源码，或修改构建快照、固定宿主源码复制和 Git 属性规则时适用。源码物理位置由本节定义，部署数据身份继续遵循原 v3 合同。

### 2. Signatures

```python
source_layout.source_path(root: Path, logical: str | Path) -> Path
system_release.component_content(root: Path, role: str) -> str
manage.restore_upstream_checkout_bytes(root: Path) -> list[str]
```

`install_system_updater.SOURCE_FILES` 使用原相对逻辑路径，并包含 `deploy/v3/source_layout.py`。安装器与升级器从映射后的源码读取，写入固定宿主包的原目标路径。

### 3. Contracts

| v3 逻辑路径 | 单仓源码路径 |
| --- | --- |
| deploy/v3 | deploy/flower2api |
| cc2api/web | apps/web |
| cc2api | services/gateway |
| orchestrator | services/orchestrator |
| webui | apps/legacy-web |
| project_library | resources/project-library |
| topics.md | resources/topics.md |
| research/github-projects | resources/project-research |

- 部署逻辑路径 `deploy/v3` 独立以 `deploy/flower2api/` 目录识别迁移；兼容旧独立源码、已有 `services/` 的上一版单仓及固定宿主包。新目录存在时，缺失文件保持缺失，拒绝回落到残留旧副本。
- 其余模块映射先匹配 `cc2api/web`，再匹配 `cc2api`。根目录存在 `services/` 时采用新映射；旧构建快照及固定宿主包采用原逻辑路径。未匹配路径相对原根解析。
- 仓库源码命令使用 `deploy/flower2api/` 和 `scripts/flower2api-stack`。旧 `scripts/v3-stack` 原样转发参数和退出状态。固定清单、systemd ExecStart、Compose 策略及底座归属仍使用 `source/deploy/v3/`，安装模板摘要从映射来源计算；构建快照保留原逻辑版本文件路径。
- 根工作流统一维护构建与明确手动发布，网关导入的两份嵌套 workflow 归历史来源。根 `v3-build.yml`、`v3-release.yml` 文件身份及发行校验沿原合同；默认 main 注册同步实际源码命令及缓存指纹，并保留目标分支准入。
- `manage.build` 在暂存快照中沿用逻辑目录名。Rust 构建位置为 `/source/services/gateway`，Vue 产物复制到 `/source/apps/web/dist`，匹配 `RustEmbed` 的 `../../apps/web/dist`。
- `component_content` 从物理来源读字节，以原逻辑路径参与摘要。纯搬迁保持组件内容身份，真实内容变化仍触发重建判断。数据库定义及登记使用同一来源映射并核对原冻结合同。
- 根 `.gitattributes` 必须包含 `resources/project-library/** -text eol=lf` 和 `resources/project-library/projects/**/verification/*.patch whitespace=-blank-at-eol`，保留冻结输入的换行及补丁上下文。迁移验证同时比较工作区字节、Git blob 与 Git 模式。
- 上游嵌套属性造成的两处 python-dateutil 检出转换，由既有 `restore_upstream_checkout_bytes` 在旧逻辑布局的交付快照内按已登记 SHA 恢复。该函数只接受登记原件或已知转换字节，保持冻结资源与生产数据的边界。
- 来源追溯分别记录统一父仓提交和导入组件原提交。v3 镜像、签名通道、固定宿主路径、账号环境及用户数据身份继续沿用现有合同。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| logical 为绝对路径或含 `..` | `source_path` 抛出 `ValueError` |
| 新布局对应文件缺失，旧位置存在残留 | 返回新位置；实际读取或组件依赖检查失败 |
| 组件依赖缺失或文件是符号链接 | `component_content` 抛出 `ValueError` |
| 工程库入库转换导致 seed 摘要改变 | 工程库验证失败，修正属性后重新核对 Git 对象 |
| 已登记上游原件出现未知内容或链接 | 快照恢复拒绝，构建失败 |
| 固定宿主包遗漏直接依赖 | 仓库外独立导入回归失败 |

### 5. Scenarios and Examples

正常：`source_path(repo, 'orchestrator/main.py')` 在单仓返回 `services/orchestrator/main.py`；构建快照继续提供 `orchestrator/main.py`，原 v3 更新器读取原目录。

边界：旧固定宿主包根目录中存在 `orchestrator/`，由相同适配器按旧布局解析。搬迁前后内容相同的两套来源具有相同组件摘要。

部署示例：`source_path(repo, 'deploy/v3/manage.py')` 在新源码树返回 `deploy/flower2api/manage.py`；上一版单仓和冻结宿主包仍返回各自根下的 `deploy/v3/manage.py`。

错误用法：仅凭 `services/` 存在就认定部署源码已迁移，导致上一版单仓读取缺失目录。正确处理：部署映射独立检查 `deploy/flower2api/`，新目录中缺文件时保留缺失状态。

错误用法：仅比较搬迁前后的工作区文件，遗漏 Git 入库时的 CRLF 转换。正确处理：同步根属性路径，核对候选 Git blob 与模式，再从新检出副本构建快照并验证工程库摘要。

### 6. Tests Required

- `test_source_layout`：新旧布局的两种组件身份相同；真实账号源码修改产生不同摘要；独立源码、上一版单仓、新部署目录和固定宿主包分别读取正确；新来源缺失时保持新路径；越界路径拒绝；新旧脚本在外部及含空格目录原样转发参数与退出状态。
- `test_system_workflow`：真实 Git 在 `core.autocrlf=input` 下保留工程库 CRLF 字节，补丁空白上下文通过检查；固定源码包在仓库外独立导入。
- 工程库迁移：逐项核对 Git blob、执行位及内容清单；新检出副本经正式快照的已登记上游补偿后，完整工程库验证通过。
- `verify_system_update.py --migration-manifest <同批候选清单>`：离线真实 Docker 验证旧底座升级、同仓库同内容三角色复用、跨仓库或内容变化重建、环境身份及停止状态保留、新正式基线内回退和首次迁移失败恢复。

## Scenario: flower2api 构建缓存与有限并发验收

### 1. Scope / Trigger

修改共享缓存 action、manage 构建驱动、历史双库演练、工作流名称或组件展示名时适用。操作入口见 [系统更新 SOP](../../../../deploy/flower2api/SYSTEM-UPDATES.md#构建缓存与兼容演练提速)。

### 2. Signatures

- `manage.build(release: str, manifest_path: Path) -> None` 保留原调用方式；`_build_arguments(role: str) -> list[str]` 为两个角色生成受限命令前缀。
- `manage._run_role_builds(commands: dict[str, list[str]]) -> None`：Buildx 下同时封装 control 与 account，逐行加 `[role] ` 前缀转发输出，每个角色成功时输出 `flower2api-build-role` 事件；任一失败抛 `subprocess.CalledProcessError(失败角色退出码, 失败角色命令)`。
- `verify_database_compatibility.verify(manifest: Path, public_key: str, output: Path, *, history_root: Path | None = None, workers: int = 1) -> dict`。
- `verify_database_compatibility._select_sources(sources: list[tuple[dict, bytes]], contracts: dict) -> tuple[list[tuple[dict, bytes]], str]`：返回实际演练来源与 `contracts_unchanged|full`；`UNCHANGED_SOURCES = 4`。
- `python3 deploy/flower2api/verify_database_compatibility.py --manifest <候选清单> --output <新证据> --workers {1,2,4}`。
- `python3 deploy/flower2api/build_cache_key.py images/v3/Dockerfile` 输出 backend 阶段及全局前言的 SHA256。
- `python3 deploy/flower2api/verify_release_tests.py --python <已安装依赖的解释器>` 并行运行三组原发行校验，失败以非零状态退出。
- `verification_resources.VerificationResources(workers: int, *, proc_root: Path = Path('/proc'), interval: float = 1.0)` 为历史演练提供独立的主机资源观测上下文。

### 3. Contracts

- 新缓存选项只读取进程环境：`FLOWER2API_BUILDX_BUILDER`、`FLOWER2API_BUILD_CACHE_SCOPE`、`FLOWER2API_BUILD_CACHE_WRITE`。部署配置文件仍按原 `V3_*` 格式解析。
- builder 与 scope 非空时匹配 `[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}`，write 只接受 `true|false`，默认 false。配置在快照及 Docker 操作前校验。
- 无 builder 使用原 `docker build`；有 builder 使用 `docker buildx build --builder ... --load --progress plain`。scope 为空或缺少 runtime token／results URL 时使用本地缓存。缓存凭据通过 job runtime 提供。
- GHA 层缓存为 API v2，control／account 分 scope，导入与导出分别限两分钟。导出使用 `mode=max,ignore-error=true`。写入同时要求显式 write=true、GitHub Actions、本仓、v3／flower2api ref 及 push／workflow_dispatch 事件。
- 共享 action 位于 `.github/actions/flower2api-build-cache/action.yml`。Cargo registry／git／target 沿 Dockerfile 的三个具名 mount id 和 target 恢复；key 为 `flower2api-cargo-v2-<平台>-<Rust配方>-<依赖>`，不含网关或前端源码哈希：Release 构建中网关源码一变就整体重编，按源码区分的条目从不复用。依赖不变时精确命中，`skip-extraction` 与 Actions cache 均跳过 job 结束时的提取和重存；restore 前缀限定兼容依赖配方，首次切换可回读旧的含源码键。可信手动构建与发布注册保存动作；日常push/PR在代码检查后结束。
- Cargo v2 配方只包含完整 backend 构建阶段和全局前言，依赖摘要继续覆盖 Cargo.toml/lock、vendor、craftls。control/account 阶段的软件包变化不清空 Rust 编译缓存；Rust 基础镜像、编译命令或全局参数变化继续失效。过渡只允许按同一完整旧 Dockerfile 配方回读 v1 前缀。
- 四组校验分别在独立进程执行宿主 test_system*、独立内核交付、编排 test_system_update* 和原额外模块；宿主测试保留 sudo。模块 test_system_workflow 由宿主发现覆盖一次。任一非零退出或进程启动失败均等待其余组收口后整体失败，记录每组耗时及退出码。
- 联合镜像包继续采用流式 gzip，mtime=0、compresslevel=1，完整摘要和离线加载校验沿原合同。压缩收益与包大小变化使用实际样本测量，整体收益由下一次 CI 记录。
- composite 内先注册 Actions cache 保存，再注册 cache-dance 挂载提取，post 按相反顺序提取、保存及回收 builder。只在所有准备成功后向 GITHUB_ENV 激活三个缓存选项；调用方仅容忍缓存准备错误，实际构建与验收错误继续阻断。
- 两镜像继续来自同一受控源码快照，读取实际加载的镜像生成原联合清单，保留来源标签、run／attempt／SHA 与摘要检查。两个角色的标签存在性在任何构建前统一检查；Buildx（命令前缀为 `docker buildx`）下 `compiled-artifacts` 导出后并发封装 control 与 account，两者只共享只读快照和编译产物。任一失败、启动异常或中断都先 terminate 其余构建（30 秒后 kill），等待输出转发结束再报错，不留后台进程；都成功后才按 control、account 顺序 inspect 并写清单，字段与串行一致。普通 `docker build` 保持串行。
- Rust 1.96 官方镜像在 x86_64-unknown-linux-gnu 上默认经 `-fuse-ld=lld` 使用自带 rust-lld 链接，Dockerfile 不再额外安装或指定链接器。
- 发布工作流在准备验证工具后，用后台子 shell 运行 `verify_database_definitions.py` 与 `verify_release_tests.py`，与缓存准备、制品准备和构建同时进行；构建完成后同样后台运行 `verify_agy_images.py`（不带签名与令牌环境），与随后的旧库演练同时进行。后台检查把输出写入 `$RUNNER_TEMP/<名称>.log`，结束时先在日志输出 `flower2api-background-check` 事件（`check`、自身 `seconds`、`exit_code`），退出码再写 `<名称>.status.tmp` 并改名为 `<名称>.status`，stdin 取 `/dev/null`。合同单测在登录 GHCR 前收口，AGY 验收在旧库演练后、推送前收口；收口步骤最长等 1800 秒，原样输出日志和 `flower2api-background-wait` 事件（`check`、`seconds`），状态不为 0 或超时即失败。
- workers 严格为整数1、2或4，bool 拒绝；默认串行，发行工作流显式4。协调器先核验候选、迁移合同及全部签名来源，再分发最多四路单来源演练；每容器保留768MiB、128PIDs及原隔离参数。
- 各来源使用独立临时根、双库、UUID及容器，保留原安全参数和期限，完整执行两次迁移、新旧程序读写和快照恢复。首次失败通知共享停止状态，排队项停止，已启动项先执行原 finally 收口，再传播附来源 note 的原异常。
- 全部来源成功后才原子写入证据，来源顺序沿受信目录，schema与checks字段维持原合同。每角色、每来源及总体耗时分别用 flower2api 性能事件记录。
- 演练分级：候选 `data_contracts(REPO)` 的 bench 与 gateway 合同都等于受信目录最新已签名发行的 `data_compatibility.<库>.contract` 时，只演练最近 `UNCHANGED_SOURCES=4` 个来源（`source_policy=contracts_unchanged`，历史不足 4 个时取实际数量）；任一库不同、任一合同缺失时演练全部（最多 8 个，`source_policy=full`）。策略只写入 `flower2api-database-complete` 事件（`workers,sources,source_policy,seconds`）：证据文件字段由已部署实例的 `validate_migration_evidence` 严格比对，新增字段会让旧实例拒绝本发行。
- 分级影响：签名清单的 `rollback_compatible` 只取实际来源合同，`_migration_path` 要求合同不同的原实例出现在来源中。合同不变的发行不再覆盖 5～8 个版本前且合同不同的实例直接升级，此类实例在系统更新页显示不可直接安装，需先升级到合同变化的那一版（该版与最新发行合同不同，必然全量演练 8 个），再继续升级；合同相同的实例不受影响。
- `VerificationResources(workers, *, proc_root=Path('/proc'), interval=1.0)` 在工作线程执行期间采样，并在上下文退出时停止及回收采样线程，输出 `flower2api-database-resources`。事件固定 `scope=host`，包含 `github_actions,workers,available,samples,cpu_count,cpu_peak_percent,memory_total_bytes,memory_used_start_bytes,memory_used_peak_bytes,memory_used_peak_delta_bytes,memory_available_min_bytes,oom_kill_delta`；不可用附受控 `error=host_resources_unavailable`，未知值为null。CPU只计前八项并排除guest重复累计，内存以MemTotal-MemAvailable计量。主机指标包含Docker及其它进程，日志不进入原签名证据；采样缺失保持原演练错误和验证门禁。
- 对外展示名为小写 `flower2api`；既有部署路径、CLI／API、浏览器存储键及签名身份按原升级合同保留；镜像及容器名称遵循下方名称切换合同。默认 main 注册手动构建入口；其 build job 只允许本仓 v3／flower2api，main自身跳过。实际工作使用所选目标分支源码。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 无缓存选项、首次未命中 | 沿完整本地构建入口生成两镜像 |
| 名称含参数分隔符或非法 write | Docker与快照前 ValueError |
| 缺 runtime 环境 | 记录原因，使用本地 builder 缓存 |
| 缓存导入服务不可达 | BuildKit报告缓存错误，完整构建继续；实际编译失败仍阻断 |
| PR、外仓、其它 ref／事件 | 无 GHA 缓存导出 |
| workers为bool、0、3或字符串 | 文件和Docker读取前 ValueError |
| 主机资源文件缺失、计数损坏或累计CPU/OOM回退 | 资源日志available=false，原演练成功/失败门禁及原异常保持 |
| sudo运行正式兼容演练 | 显式保留GITHUB_ACTIONS供性能日志标注CI来源，签名私钥沿原限定环境传递 |
| 首项晚完成、不同来源乱序完成 | 最终证据仍按原目录顺序排列 |
| 任一来源失败 | 等待已启动项收口后抛原异常，零成功证据写入 |
| main手动选择构建 | job跳过，目标分支由分支选择器明确指定 |
| backend阶段缺失或重复 | 配方摘要拒绝计算，缓存准备沿原完整构建回退 |
| 任一校验组失败或解释器无法启动 | 其余组收口后入口非零退出，后续构建受阻 |
| 并发封装中一个角色失败或无法启动 | 终止仍在运行的另一角色，收口后抛失败角色的退出码，不写清单 |
| 后台合同单测或AGY验收非零退出、状态文件缺失或等待超过1800秒 | 收口步骤输出日志后失败，推送镜像和签名发布不执行 |
| 两库合同均与最新已签名发行一致 | 只演练最近4个来源，完成事件 `source_policy=contracts_unchanged` |
| 任一库合同变化或任一合同缺失 | 演练最近全部来源（最多8个），`source_policy=full` |
| Cargo依赖与Rust配方不变、仅源码变化 | 精确命中缓存键，跳过挂载提取和缓存重存 |

### 5. Scenarios and Examples

- 正常：push flower2api完成只构建CI及缓存保存，再对同SHA手动构建；核对跨runner命中和含恢复／保存开销的完整耗时。
- 基础：本地普通build保留原行为；显式builder使用load生成实际可检查的镜像；workers=1保留串行。
- 错误用法：把构建步骤设为continue-on-error以隐藏缓存故障。正确方式：仅缓存准备可回退，编译、迁移、签名与发布失败继续阻断。
- 错误用法：将多个真实历史镜像组成的八条合成历史测量写成正式八版本CI结果。正确方式：记录夹具构成、CPU数量和主机指标范围；正式最近八个发行的四路演练由下一次明确发行独立验收。
- 正常：只给 control 增加 sshpass，backend 配方和 Cargo 依赖恢复前缀保持一致；修改 Rust 基础镜像或编译参数则更换配方摘要。
- 正常：只改网关源码的发布，Cargo 缓存精确命中且不重存；两库合同未变，演练最近4个来源，结束事件写 `"sources": 4, "source_policy": "contracts_unchanged"`。
- 错误用法：把 `source_policy` 写进 `database-compatibility.json`。已部署实例的更新器会以“迁移兼容证据字段不完整或存在未知字段”拒绝该发行。正确方式：只写完成事件，证据来源数随 `sources` 列表体现。
- 错误用法：后台检查只用 `cmd &` 且不落状态文件，收口步骤无法得知退出码。正确方式：子 shell 内 `|| status=$?` 捕获退出码，经临时文件改名发布，收口步骤比对为 0。

### 6. Tests Required

- `test_system_build_cache`：本地默认、角色scope、可信写入、非法配置零副作用、精确mount映射、恢复与提取顺序、仅缓存准备可容错。
- `test_system_release_speed`：控制层与 Rust 配方隔离、全局参数失效、唯一阶段约束、三进程真实屏障、失败及启动异常收口、完整校验组与宿主权限；`test_publication` 继续验证 gzip 包原字节恢复及摘要。
- `test_database_compatibility`：真实线程上限2及4、四路屏障、默认串行、乱序结果归位、待运行取消、运行项收口、原错误和来源note、失败保留原证据、CLI四路及非法workers；分级覆盖合同一致只演练前4个且证据字段不变、任一库变化或最新发行缺合同时演练8个、历史不足4个时取实际来源，并断言完成事件的 `source_policy` 与来源数。
- `test_system_build_cache`：真实子进程屏障证明两个角色同时运行、日志前缀及各自耗时事件；一方失败时另一方在完成前被终止并保留失败退出码；后一角色无法启动时先停已启动构建；缓存键不含源码哈希且命中时跳过提取。
- `test_system_workflow`：后台合同单测早于缓存准备、晚于验证工具，收口位于构建之后、登录 GHCR 之前；AGY 验收后台启动早于旧库演练、收口晚于演练并早于推送且不带 env；后台步骤在写状态前输出 `flower2api-background-check` 事件、经临时文件改名写状态，收口输出日志并比对状态为 0，均无 `if` 与 `continue-on-error`。
- `test_system_verification_resources`：guest CPU去重、内存计量、峰值保留、OOM增量、不可用指标null及受控错误、实际线程异常收口、无效计数拒绝；`test_system_workflow`核对sudo保留CI标记。
- 原 `test_system_workflow`、`test_publication` 及系统更新回归覆盖手动发布门禁、固定包仓库外独立导入和摘要身份；actionlint核验实际两个分支工作流。
- 真实隔离Docker对同一八来源做双路／四路对照及迁移启动故障注入，核对完整检查、CPU与内存观测、成功证据边界和全部自有容器收口。使用合成密钥及测试数据，记录真实镜像与合成历史构成。
- 实际Buildx缓存导入故障与真实构建失败分别验证；实际两轮同源构建后用 `manage.inspect_images` 核对两镜像的标签、平台和摘要。
- Vue与运行时页面构建、原浏览器验收覆盖展示名称所在页面及原交互；README的本地链接与历史来源正文保留核对。
- GitHub缓存命中、恢复／保存和完整冷热耗时依赖批准推送后的外部CI验收。正式八发行的四路证据及runner资源由下一次明确发行承接。两类结果分别记录。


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

## Scenario: AGY处理产物随镜像交付与发行前验收

### 1. Scope / Trigger

修改AGY固定执行映像的CI输入、Docker上下文、候选复用及正式发布完整性检查时适用。固定映像复用已处理产物，适配源码与观察资源沿当前仓库构建。

### 2. Signatures

```bash
python3 deploy/flower2api/agy_artifact.py export --source <现有agy.xz> --output <全新附件目录>
python3 deploy/flower2api/agy_artifact.py prepare --directory <构建私有目录> [--source <现有agy.xz>]
sudo "$RUNNER_TEMP/v3-update-venv/bin/python" deploy/flower2api/verify_agy_images.py --manifest releases/v3-local.json
```

- `export` 独占交付 `agy-execution-linux-x64.xz` 与 `agy-artifact.json`。清单含 `schema_version=1`、`source_version=1.5.9`、`archive{name,bytes,sha256}` 和 `image{bytes,sha256}`。
- `prepare` 返回已核验的 `agy-1.5.9`，CI通过现有 `GITHUB_ENV` 写入 `V3_AGY_AUTH_ASSET`；显式输入优先，缓存身份每次核验。
- `verify_agy_runtime.native_probe(image, *, crash=False, image_package=False)` 默认使用历史研究适配。正式验收以 `image_package=True` 验证镜像登记的 1.5.20 V1，只挂合成状态。
- 探针失败在stderr输出 `event=agy-probe-failure`，含 `phase`、`credential_generation`、`capture_failed` 及可用的 `state/event_counts/error_codes/runtime`；清理异常另输出 `event=agy-probe-cleanup-failure,steps=[connection|container|state|client]`。

### 3. Contracts

- 压缩附件固定为80922084字节、SHA256 `22ade718c0914d0a7ea14cac1e1575a78e0c8a7b337f49f3ff5c729291f7cfea`。解码执行体固定为265700040字节、SHA256 `39816d49d5ab92229952987225c23ea3fed7580699dcb4a444e0388e0ac1ce43`。
- 冷缓存仅从本仓 `SilentFlower/vibecoding-bench` 的 `agy-runtime-1.5.9-v1` Release读取固定附件。缓存键绑定完整压缩摘要。辅助制品为预发布且 `latest=false`，与系统签名目录分开；附件交付与远端身份复验先于依赖它的源码推送。
- XZ流式解码使用1MiB输出块及512MiB解码内存上限，拒绝截断、拼接、尾随、超预算及两层摘要失配。全部核验成功后原子发布构建输入，二进制保持在Git源码之外。
- Dockerfile专属白名单显式允许 `agy-auth/agy-1.5.9`、缺省标记与 `orchestrator/agy_runtime/**`。control内包位于 `/app`，account内包位于 `/opt/v3/python`；公共 `runtime_files` 位于 `/usr/local/bin`。
- 自动构建及完整手动构建共用只读附件准备 action，交付前均执行镜像验收。可信候选的必需成功步骤包含“验收镜像内AGY能力”。发布换批复核文件层、平台和运行配置，全部核验后复用该验收结果。
- 正式候选、镜像发布及系统签发使用 `require_auth_asset` 核对固定授权身份。启用 AGY 的产品构建默认配套 1.5.20 请求执行体及 V1、V2 登记。镜像验收核对两份执行体的用途、账号镜像声明及登记包。历史读取及通用本地可选构建沿原边界处理缺省能力。
- CI宿主通过sudo调用同一虚拟环境解释器，以改属私有合成状态目录和配置。实际容器继续UID1001、断网、只读根、cap-drop及有限内存；只使用镜像自带包，验收两代凭据、单次共享解码和正常/异常物理退出。外部模型调用预算为0。
- 每代准备请求使用既有120秒截止，prepared等待125秒，其他控制事件保持50秒；PID1观察窗口600秒覆盖两代准备与退出验证。成功结果增加两项 `prepare_seconds` 和 `prepare_deadline_seconds=120`，退役耗时计入该代准备。
- 正常及异常退出使用90秒物理观察窗口，覆盖监督器原85秒停止窗口；逐项核对监督器、kernel、observer和native的实际PID终止。成功结果含 `shutdown_seconds` 及 `shutdown_deadline_seconds=90`；退出失败标记 `phase=shutdown`，继续原首错和清理合同。运行时退役与停止预算保持。
- 失败诊断只投影固定协议分类、Running/OOMKilled/ExitCode、进程角色、阶段及资源计数。日志最多取末32行并在解析前截为末32768字节；固定容器诊断输出上限8192字节，宿主再次按字段白名单和非负整数投影。私有启动错误仅提取固定异常类型及已登记原因；worker提前回收后的文件阶段计数按实际为0，字段缺省表示未知。
- 连接、容器、临时状态及Docker客户端独立尝试清理；诊断或清理异常保留原验证错误。原验证成功而清理失败时返回非零状态。诊断中间提交保留后续根因验收和实际CI运行记录。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 已核验缓存再次准备 | 核对完整身份并幂等复用 |
| 缓存链接、长度/摘要不符、XZ边界或预算失配 | 非零退出；新输入保持未发布 |
| 下载中断或解码失败 | 临时目录清理，原已核验输入保持 |
| 正式清单缺失能力或实际镜像标签失配 | 在镜像推送和签发前拒绝 |
| 镜像模块、资源或零模型退出验收失败 | 阻止候选交付及正式发布 |
| 普通runner直接调用需改属状态的探针 | PermissionError；工作流必须通过sudo调用同一解释器 |
| 探针启动/准备超时，或诊断采集失败 | 输出有界分类及采集失败步骤，原异常继续抛出 |
| 旧代退役后原请求截止已过 | `request_deadline_exceeded`，停止新代创建及原生启动 |
| 退出观察窗口内仍有目标PID存活 | 原物理收口错误，诊断标记shutdown，候选交付拒绝 |
| 单项清理失败 | 后续清理继续；保留首错，原成功路径转为清理失败 |

### 5. Scenarios and Examples

- 正常：核验并交付本仓处理产物附件 → CI恢复或下载XZ并验证两层身份 → 构建当前适配资源与镜像 → 验收镜像自身 → 手动构建保存清单，正式发布继续原兼容、签名流程。
- 边界：手动构建与正式发版分别验收各自实际镜像。正式发版的镜像验收与旧库兼容演练成功后进入交付。历史已签发行读取使用原合同。
- 错误用法：仅挂当前源码做探针就认定镜像完整，或在root本地验证后直接让普通runner执行改属。正确处理：正式探针使用 `image_package=True`，工作流以sudo调用原虚拟环境，容器身份及权限约束继续核对。
- 故障定位：正式CI准备失败时先保留受控阶段与资源摘要，再删除临时根。错误用法是把完整HOME或原生日志直接打印；正确处理是先做白名单投影，再依据正式CI证据定位根因。
- 预算边界：旧代退役45秒、新代启动约8秒仍可处于原有生命周期预算内。错误用法是给整代准备45秒截止；正确处理是使用现有120秒请求上限，并在退役后及Popen前复核原截止。
- 退出边界：45秒退役处于现有60秒预算内。错误用法是15秒仍存活即判定收口失败；正确处理是90秒有界观察全部实际PID，超过窗口继续拒绝交付。

### 6. Tests Required

- `test_agy_artifact`：现有处理产物导出、冷热缓存、双层身份、截断/尾随/拼接、解码预算、链接及中断原子交付。
- `test_agy_images`、`test_publication`、`test_system_publish`：能力缺失在副作用前拒绝、实际标签匹配及历史兼容。
- `test_system_workflow`：核对真实 YAML 的准备、构建、镜像验收和交付顺序，手动构建与正式发版各自实测，两个探针均用 sudo 调用同一解释器。全部 run 步骤执行 `bash -n`。
- `test_system_agy_probe`：敏感/未知字段排除、字节及数值预算、诊断失败、首错保留、各项清理独立执行及客户端建立失败时的状态回收；测试由CI现有 `test_system*.py` 宿主发现覆盖。
- `test_system_agy_probe`核对实际提交信封覆盖90秒启动窗口且不超过120秒，并断言两项准备耗时。`verify_release_tests.py`的publication组包含 `test_agy_supervisor`、`test_agy_artifact`、`test_agy_images`，`test_system_release_speed`同步核对模块集合。
- 宿主测试经sudo运行会清除外部PYTHONPATH。探针测试在导入编排模块前沿 `source_layout.source_path`初始化搜索路径；独立执行 `env -u PYTHONPATH <项目Python> -m unittest discover -s deploy/flower2api -p test_system_agy_probe.py`，再以相同环境执行 `verify_release_tests.py --python <项目Python>`。错误用法是仅凭预设PYTHONPATH的测试结果认定正式入口通过。
- 慢退役受控对照显式标记源码挂载夹具，核对45秒旧截止失败、120秒准备通过和零模型调用；正式完整镜像由独立CI验收，两类证据分别记录。
- 探针测试执行真实物理观察脚本，以虚拟时钟覆盖25秒退出；受控慢退出对照覆盖旧15秒失败摘要、新90秒窗口内全部PID终止及零模型。正常和异常退出另外验收镜像自带源码，并分别记录实际耗时。
- 真实Docker复现旧白名单COPY缺失；修正版镜像只读导入、资源身份及断网正常/异常退出均通过。隔离夹具与正式完整镜像CI结果分别记录。

## Scenario: 中央快速换版与节点独立更新

### 1. Scope / Trigger

修改宿主切换、推理取消、原生预热、远程节点后台换版或更新进度时适用。原签名、数据快照、迁移和回退合同同时适用。

### 2. Signatures

- `GET /admin/runtime/system-update/status` 在门禁启用时返回 `inference_cutover`、`tui_receipt_cutover` 和 `tui_inference_cutover` 能力。
- `POST /admin/runtime/system-update/cutover` 使用原管理凭据及 `X-V3-Service-Token`，正文为 `{operation_id, epoch, preserve_tui?, cancel_tui_inference?}`。两个可选字段均为布尔值且缺省false；成功回显同代身份、`accepted:true`及两个实际范围字段。
- `POST /internal/agy/cancel` 使用原发送器鉴权，正文为 `{account_id, environment_id, generation, request_id, api_token_id}`，合格的定向取消返回 HTTP 204。
- `POST /internal/v3/system-updates/snapshot` 及 `/internal/v3/system-updates/environment` 接受布尔字段 `central_only`，缺省为 false。快照返回 `scope=central|full`，环境动作沿原操作和环境代次核对。

### 3. Contracts

- 预检校验原组合和候选的实际 control、account 镜像标签 `vibebench.fast-system-update=1`，并核对当前网关能力。旧版和能力混合的组合沿兼容流程。下载和验签在关闭准入前完成。
- 同一门禁发布后才触发快切。原普通推理在入口和响应体持有关闭订阅。Claude Code 流实际被切换中断时，原请求及发送尝试保存 `outcome=cancelled`、`error_stage=system_update`。已发出的 HTTP 状态保留。
- `preserve_tui=true`保留原工具事实；协商`cancel_tui_inference=true`后同时取消已接回结果或交付工具帧的持续生成。同一epoch的范围首次调用后冻结，改范围返回409。旧调用方省略新字段继续原保护语义。首次从7554升级时，旧网关已保护的工具生成仍须原轮收尾，其余推理可按原scoped能力取消。
- 响应体维护监护独立于HTTP客户端继续读取，在同一响应锁内复核工具保护并释放上游；待交付的取消错误保持未知长度。V2后台继续持有自己的活动证明，直至回执和用量收口。维护取消在同一事务封存原结果和原请求`fork:<key>`意图，重复原请求零新增投递；同历史追加不同新问题仍沿原归属执行。
- 后台预热沿原身份向发送器取消本次 prepare，状态回到 `maintenance/system_maintenance`。已开始的凭据刷新沿原事务结清。AGY 工具等待按原请求、调用方和环境代次取消，发送端实际活动以 `job_finalized` 为终结依据。
- 宿主为快切资源收尾使用 30 秒窗口。中央快照保留本机环境、未收口持久作业和未知归属阻塞。已从中央分配记录核对的远程环境不触发同步 SSH 验收。节点镜像预取可从中央活动中剔除，节点实际写入继续持有准入且在预取后重新核对门禁。
- 中央恢复接单后，节点同步器沿持久作业、配置 revision 和实际目标发行继续。未就绪节点使用原版本准入保护。快速操作公开 `fast_transition`、`admission_blocked_at`、`admission_reopened_at` 和可选 `cluster_nodes.phase=background`。节点管理页读取实际节点进度，镜像回收可以在中央开放后重试。
- 声明`vibebench.node-image-prefetch=1`的可信候选提供`python3 -m system_update_prefetch`维护入口。宿主在原prepare中复用`NodeDeployment.prefetch_images`预取已安装SSH节点材料，原节点角色继续运行。结果绑定operation/epoch/target及节点revision，只表示材料状态；失联等待和单节点认证、主机身份或材料错误独立记录，批次可为partial。全局目标来源、入口和操作归属错误继续原准备拒绝。
- 预取维护容器按本操作的精确名称、镜像及owner收口。撤销先持久保存，入口通过只读操作目录按路径重读原子替换后的记录，沿原8MiB操作预算。取消和执行器恢复收齐迟到create、传输及已自动退出的原容器。

### 4. Validation & Error Matrix

| 场景 | 结果 |
| --- | --- |
| 快切请求缺少内部服务证明 | 拒绝并保持原活动 |
| 门禁 operation_id 或 epoch 不匹配 | 拒绝切换请求 |
| 同一epoch重新指定取消范围 | 409，保留原冻结范围 |
| 节点独立预取失败或暂时失联 | 保存该节点原因，中央按原独立换版继续 |
| AGY 原请求、调用方或绑定不匹配 | 拒绝该定向取消 |
| 快切前取消或资源收尾超时 | 核对原中央后释放本次门禁，独立节点作业继续 |
| 切换后验收失败且准入尚未恢复 | 沿原操作恢复两库快照与原程序 |
| 已恢复接单后显式回退 | 沿原快照边界保留后来写入 |

### 5. Scenarios and Examples

- 正常。中央中断挂起推理，核对本机并恢复接单。离线节点保持待更新，恢复连接后由同步器继续同一归属。
- 边界。首次接入遇到旧镜像，先走兼容换版。后续原组合与候选均支持时启用快切。
- 错误用法。将独立节点预取算作本次中央快切的节点备份。正确处理。快速取消只收尾中央门禁，兼容维护沿原节点备份账本恢复。
- 错误用法。将维护取消当作自然断流并重新生成已消费结果。正确处理。保存同一次请求意图的终态，允许原工具历史承接真正的新问题。

### 6. Tests Required

- 网关测试断言同代关闭挂起响应体、原预热定向取消和活动归还，并区分客户端断连与维护中断。
- `http_backpressure_cutover_releases_upstream_and_activity`覆盖实际慢读HTTP及V2缓存溢出。`--system-update-cancel before-tool|after-tool-start`核对真实CLI退出、活动归零、双进程重启后拒重及新问题单次投递。`maintenance_cancel_blocks_only_the_cancelled_request_intent`核对事务幂等及不同新问题。
- `test_system_update_prefetch`与宿主预取测试核对大操作原子撤销、节点独立错误及来源，实际Docker覆盖create前、传输中和执行器恢复后的迟到入口。
- 宿主测试断言旧回退路径与快速取消分支，快切期间远程待更新不阻塞中央提交。
- `verify_system_update.py --fast-transition` 验证实际 SSH 离线节点、真实挂起请求关断、中央先恢复和节点续跑。结合 `--migration-manifest` 验证双库迁移、只完成第一库后掉电恢复、显式回退及后来写入保留。

## Scenario: 系统更新的准备和切换耗时

### 1. Scope / Trigger

修改系统更新下载、验签、安装、中央换版、健康验收或账号与节点换版时适用。普通兼容升级以同宿主、同等负载下 `codex-proxy-rs` 的实测速度为对照，当前提速目标是从开始下载到恢复接单约 10 秒。

常规升级优先缩短实际暂停接单时间，以同库、同负载下关门到恢复接单 10 秒内为目标。下载到可用和暂停接单分别记录。

### 2. Signatures

- 沿用 `POST /runtime/api/system-updates/prepare`、`POST /runtime/api/system-updates/install` 与原操作查询。安装复用目标发行和 `manifest_sha256` 对应的 `prepared_operation_id`。
- 使用准备操作的 `created_at` 和进入 `prepared` 的时间计算下载与校验耗时。使用安装操作的 `created_at` 到 `admission_reopened_at` 计算安装到恢复接单的耗时。全程使用同候选的准备开始到恢复接单，记录人工等待。暂停接单用时为 `admission_reopened_at - admission_blocked_at`，阶段耗时取同次 `steps`。以实际运行的目标版本及中央健康响应核对恢复时间。
- `gate/startup-databases.json` 可由宿主在停写期间发布。其 `binding` 含实际 `operation_id`、`epoch`、`target_release` 和候选 `control_release`。其 `databases.bench|gateway` 记录已核验主库的 `device`、`inode`、`size`、`modified_ns` 和 `changed_ns`。
- 私有准备操作的 `candidate_configuration` 含 `original_sha256` 和 `candidate_sha256`。快照意图继续使用 `schema_version=1`。双库快照清单支持版本 1 和 2，版本 2 以 `logical_sha256=null` 标记已验证的冻结字节快照。
- 对受信控制镜像标签 `vibebench.orchestrator-gateway-wait=1`，固定更新器生成 `V3_ORCHESTRATOR_GATEWAY_DEPENDENCY=service_started`。其余镜像采用 `service_healthy`，旧模板仍使用原启动顺序。

### 3. Contracts

- 原版接单期间完成镜像下载、签名与摘要校验、制品及兼容证据复核。安装优先复用同一准备回执，局部核对版本修订、目标摘要、镜像 ID 和所需本机资源。材料变化时回到准备阶段，原版继续接单。
- 缺失的控制及账号镜像按签名仓库摘要并行拉取，进度以组件为单位。仓库传输失败时两路收口后再使用一次签名交付包，镜像来源错误沿原拒绝路径。纯控制端改变时按原账号内容摘要及仓库族判断复用。
- 暂停接单只包含必须独占的中央在途写入收尾、数据快照与迁移、服务切换，以及确认新中央能实际接单的健康验收。可在原版接单时完成的检查前移。可由同一次结果证明的检查复用该结果。增加同步检查时须指出它保护的写入或切换条件，以及为何现有证据和后台阶段不足。
- 在持有同一维护存储锁时新建双库快照。核对两库 SQLite 完整性，计算文件摘要并原子发布清单后沿用本次结果。重启续办读取既有快照、恢复和轮换时重新核对文件摘要和 SQLite 完整性。历史清单及使用 SQLite 备份的条目另核对逻辑摘要。
- 两个独立子进程在同一停写边界复制并核验各自的 SQLite 文件。主进程等待两路都停止写入，只有两路成功才原子发布同一组双库清单。任一失败时保留原意图供重试。
- 普通安装复用迁移结果的条件包括新旧签名计划附件和每库当前的 `data_compatibility.<库>.contract` 一致、本次双库快照已验证、冻结台账逐项匹配、实际结构等于原已安装组合的 `data_versions.database_schema`。签名目录中的 `rollback_compatible` 沿实际回退准入合同使用。任一安装证据缺失或变化时仍执行既有离线迁移。真实控制版本与接单验收在开放准入前照常核对。
- 准备阶段生成候选配置。安装接续同一准备回执时核对原配置及候选摘要，遇到缺失、失效或原配置变化时在关门前重建。停止服务前将原配置和本次候选保存在安装操作目录内。控制镜像构建时为编排模块生成源码摘要校验的 Python 字节码。
- 控制写入者停止后可用 SQLite 合入已提交 WAL。主库可独立读取时，复制时累计源摘要，落盘后重新计算快照摘要并核对 SQLite 完整性。源身份及字节一致的条目可复用该证明。仍有日志数据时沿用 SQLite 备份和原逻辑核验。
- 启动校验复用限于同计划安装中的字节相同快照。候选开库前匹配只读门禁目录、当前维护记录、自己的 `V3_RELEASE` 和即将打开的实际主库身份。匹配且台账恰好达到目标时复用物理完整性检查，继续核对台账与结构。门禁、主库或日志变化、实际迁移和原版恢复沿完整检查。
- 滚动安装用 `control_only=true` 探测编排服务就绪，宿主只检查两个控制容器的详细信息。开门前核对实际控制镜像、部署门禁和接管证据。
- `plan_tui_kernel`及`stage_local_rollout`在账号选择完整对象相等时，各自在本次方法内复用一次已验证的账号镜像观察；不同选择分别核对。旧内核作业继承与最终健康验收保持实际来源核对。
- 固定更新器使用的受信 `compose-updates.yml` 在网关启动期采用 `start_period: 5s` 和 `start_interval: 500ms`。签名控制镜像支持启动等待时，Compose 在网关容器启动后并行加载编排代码。编排等内部网关健康响应后才初始化。网关等待沿已有 180 秒健康预算，候选失败沿原恢复操作。正式 `manage.py build` 仅为控制镜像设置该能力标签。
- 已有宿主按同协议源码刷新，并随固定包同步新增的 `deploy/v3/system_update_download.py`。同时同步 `install_system_updater.py`、`manage.py`、`system_updater.py`、`system_update_host.py`、`system_update_database.py`、`orchestrator/system_update_gate.py`、叠加模板和策略摘要。旧模板自动采用原有串行启动顺序。
- 中央恢复接单后再执行逐账号、SSH 节点、V2 绑定承接及可延期的旧制品清理。原账号有待工具结果时保留其归属，并由该账号的后台流程继续。用同一账号及新发送器的实际能力确认本次承接。
- 速度验收对照 `codex-proxy-rs` 的下载到可用和「立即重启」到可用，记录两边版本、宿主、负载、制品缓存和实际测量边界。冷下载、新增数据迁移、恢复失败均应记录实际耗时。保留完整的暂停接单和端到端读数，使用阶段数据归因。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 准备回执与目标一致且本机镜像 ID 保持一致 | 安装复用准备结果，切换窗口内的下载次数和重验整包次数均为零 |
| 候选镜像或已验签准备材料变化 | 安装前提示重新准备，原版继续接单 |
| 上次准备生成的候选配置或原环境变化 | 在旧版接单时重建本次配置并保存独立恢复副本 |
| 并行拉取一路无法从仓库完成 | 等另外一路收口后使用一次签名交付包 |
| 双库任一复制或完整性检查失败 | 等待该组写入收口，按原操作恢复或在同一意图下重试 |
| 快照清单版本 1，或版本 2 中保留逻辑摘要的条目 | 恢复前校验完整性、字节和逻辑摘要 |
| 受信新镜像在编排初始化前遇到启动中的网关 | 等内部健康响应，期限内未就绪时沿原操作恢复 |
| 两库同一已验收迁移计划且当前结构与台账一致 | 一次保存两库完成结果，安装期间无离线迁移容器 |
| 签名目录轮换导致回退兼容历史变化，当前计划、合同和实库证据均相符 | 复用本次迁移与冻结校验结果 |
| 台账、结构、数据合同或签名计划变化 | 使用原离线迁移入口并核对实际结果 |
| WAL 检查点被占用或主库仍依赖日志 | 使用原 SQLite 备份，候选启动完整校验该库 |
| 候选打开的库与本次身份不匹配或门禁已变化 | 启动完整校验，继续按实际台账处理迁移 |
| SSH 节点离线或原 V2 工具轮仍在等待 | 中央完成验收后先接单，轮到该节点或账号时独立续办 |
| 中央健康验收失败 | 沿原操作恢复原服务，记录失败阶段和恢复准入用时 |

### 5. Scenarios and Examples

- 候选准备好后点击安装。阶段记录应能区分准备、暂停接单和后台收尾，中央健康验收通过后即可用新版接单。
- 边界。已准备后原环境配置被修改。安装在旧版接单时从实际配置重建，停写恢复使用同次安装自己的候选和原版配置。
- 错误用法。在暂停接单后再次向镜像仓库请求已准备的镜像，并等待各节点确认。正确处理。使用原准备回执切换中央，节点在中央恢复接单后继续。
- 错误用法。仅按 SQLite 迁移版本号判断无需迁移。正确处理。核对每条迁移 ID、版本及摘要、已验收结构和同一签名计划。
- 错误用法。用旧操作或其它文件的快照校验替代当前开库检查。正确处理。候选匹配本次操作的实际文件和日志状态，匹配失败时执行自己的完整性检查。

### 6. Tests Required

- `test_system_updater` 与 `test_prepared_images_reuse_verification_and_reject_mismatch` 覆盖缓存命中、材料变化和失败恢复，并断言同一准备回执的切换窗口内无下载或整包复核调用。
- `test_system_database` 验证新快照字节证明、历史逻辑摘要、混合 WAL 路径、单库损坏及部分恢复续办。再次读取已有快照按该条目原证明重新校验。
- `test_system_host` 与 `test_system_updater` 验证并行拉取收口、单次交付包回退、重启后复用候选配置及配置失效时前移重建。
- `test_system_platform_version` 核对正式构建仅在控制角色设置启动能力。`test_system_update_admission` 验证网关未就绪与超时。隔离 Docker 演练核对实际候选启动、健康失败恢复、切换后执行器中断和旧版回退。
- `test_system_database` 验证单库失败后无完成清单，重试同一次操作才发布完整双库结果。`test_system_host` 核对同计划且回退历史轮换时无迁移容器，当前合同、旧记录、台账或物理结构变化触发正常迁移。
- `test_system_database` 验证旧进程退出后的已提交 WAL 进入快照，恢复后保留停写时的已提交数据。检查点被占用时原备份保留已提交数据。`test_system_host` 核对配置提前生成与控制范围就绪。
- Python 启动证明测试和网关 `startup_receipt_is_bound_to_gate_and_unchanged_gateway_file` 核对原文件、代次、发行及 WAL 变化。`test_database_migrations` 验证只有已达目标的同一冻结库省略重复扫描。
- 以活动旧工具轮和离线节点检验中央接单时间，核对账号承接只在全局准入开放后执行。跨版本实测同时采集准备和切换读数。US 从 `v1.49.0` 升级到 `v1.50.2` 的现有记录为准备 42 秒、安装到可接单 33 秒、暂停接单 31 秒。它是回归基线，速度目标使用上述同条件对照测量。
- US 从 `v1.50.2` 升级到 `v1.50.3` 的记录为准备 35 秒、安装到可接单 36 秒、暂停 34 秒。快照阶段 14 秒，两个数据库合计约 415 MiB。

## Scenario: 分步下载与本机账号后台更新

### 1. Scope / Trigger

调整下载回执、立即重启、旧账号来源授权或单账号重试时适用。继续使用本文件的签名发行、数据库快照和失败恢复合同。

V2 工具结果由原账号在有效期内按原工具组接收。修改滚动更新、待回执核对或更新页恢复按钮时，一并验证跨网关重启的原轮续接。

### 2. Signatures

- `POST /runtime/api/system-updates/prepare` 沿原冻结更新请求。状态响应提供 `staged_updates`、`prepared_candidate`，回执含 `operation_id`、`target_release`、`manifest_sha256`、`fast_transition`。
- 下载操作的私有 `prepared_images` 保存通过发行验证的 `control`、`account` 镜像 ID，安装沿同一准备操作读取。
- `POST /runtime/api/system-updates/install` 接受可选规范 UUID `prepared_operation_id`。`POST /runtime/api/system-updates/operations/{id}/retry-account` 接受 `expected_revision` 与 `environment_id`。
- 内部 `snapshot` 接受 `control_only=true`，返回 `scope=control`。内部 `environment` 接受 `action=rollout`，按原操作 UUID、epoch、环境身份与冻结代次执行。状态响应的 `account_rollout` 含生效目标发行、原操作 UUID 和各环境进度。
- 原始 `v3.json` 可附带 `images.account.tui_kernel`，字段为 `abi`、`manifest_sha256`、`sha256`、`size`。账号镜像标签 `vibebench.tui-release-kernel` 保存同一记录。后台状态 `account_rollout.tui_kernel` 可含 `waiting|active|needs_check`。
- 准备操作可附带 `download_progress`。字段为 `source`、`component`、`state`、`downloaded_bytes`、`total_bytes`。兼容宿主允许缺少该对象。
- 管理员分页读取 `GET /admin/runtime/system-update/tui-receipts?after=<id>`，响应为 `{items,next}`。按账号和行提交 `POST /admin/runtime/system-update/tui-receipts/:account/:id`，正文为 `{"revision":"<列表中的修订摘要>"}`。

### 3. Contracts

- 下载阶段校验签名、原始构建清单、镜像内制品和项目库。安装核对当前修订、目标摘要、原镜像 ID 与项目库。镜像 ID 一致时复用原始清单和镜像内制品的验证结果。旧准备回执沿完整复核。
- 原版和候选控制镜像均声明 `vibebench.local-account-rollout=1`，且候选能处理本次内核变化时，安装使用后台滚动。中央按控制范围排空、切换并核对健康，SSH 节点后台续办。推理按实际scoped能力协商取消，fast=false的旧源也可取消未保护推理；写入与旧网关已保护工具轮沿原生命周期收尾。
- 宿主在只读挂载的门禁目录生成 `account-rollout-<control-release>.json`。文件锚定当前部署、控制和账号目标批次、原操作和 epoch。过渡来源按账号、环境 ID、代次、原镜像及三角色登记逐项固定。网关只允许对应本机地址、账号和代次的原发送器绑定。
- 控制和数据验收通过后，宿主提交生效发行并开放全局准入。本机账号随后使用各自的环境锁、排他租约和预留容量重建。原发送器首次恢复请求时沿现有接口同步额度身份。租约快照中同一排他租约可同时出现在 `lease` 和 `holders`。匹配维护所有者及租约代次后视为同一许可。
- 后台进度使用 `queued/updating/updated/stopped/waiting/needs_check`。更新器重启继续本次生效发行的待处理事项。单环境重试固定原操作、当前修订和环境身份。重建尝试在环境私有目录保留原代次、下一代次、CPU 额度及完成标记。用户个人的整体启停及 API 准入依旧由账号开关控制。
- blocked后的冻结快照若明确显示本机环境正在维护且缺角色，沿原5秒完整证明预算重取；持续未知在停服前结束切换。后台`waiting`共用原15秒串行重试，已完成及真正`needs_check`保持原状态。
- 固定宿主交付包包含 `orchestrator/system_update_rollout.py`。现有 v2 安装沿同协议源码刷新。较旧宿主和组件组合使用其支持的安装入口。
- 镜像传输按当前组件的压缩层累计，离线包按已读取的包字节计量。界面在总量可靠时显示当前组件的百分比。准备回执与当前操作、目标和目录清单匹配时，进度页直接显示「立即重启」。
- 后台和「核对并恢复」使用同一归属、活动及修订校验。新 sender 可核对原主体和会话，旧 sender 使用原绑定的整体空闲证明。确认原进程退出后以条件写入保留防重放记录，区分等待结果与投递结果未知。
- 管理员安装且控制和账号镜像均声明 `vibebench.tui-install-handoff=1` 时，固定宿主将安装操作、节点及原账号代次写入滚动记录。旧环境停接并取消推理，待回执的本机及 SSH 账号可以立即进入实际停止和换版。后台通过 `system_install` 核对操作、epoch、节点、环境和代次。原结果沿已完成的相邻切换连续承接，保持原修订和有效期。
- 首次从 v1.51.0 安装前按同协议流程刷新固定 updater 的 `source/deploy/v3/system_update_host.py`。较早的目标镜像沿原能力处理，等待原工具的账号显示 `wait_reason=tui_receipt`。
- Ed25519 平台发行锁定原始清单字节。准备及安装验证实际选定账号镜像的内核 ZIP 字节、清单和内置直发插件。控制单独换版时，复用账号镜像的配置摘要约束其制品标签。历史无制品标签的镜像沿原组合兼容。
- 固定更新器和 SSH 同用已核验镜像内的维护入口。每个节点的目录、锁和操作记录分别保存。滚动更新先登记包，原 sender 实际退场后激活。SSH 节点排空后在候选账号角色启动前激活。切回旧控制端时，先由具备 `vibebench.tui-kernel-rollout=1` 的控制端收口节点选择。首次升级失败时，候选控制端使用同代 `restore` 的 `tui_kernel_only=true` 收到回执后再恢复旧控制端。
- 中央固定更新器使用宿主 Docker 核对同部署 `account-sender` 的实际挂载、镜像和进程状态。挂载中央内核目录的旧镜像 sender 必须确认停止或换版。后台账号列表为空时也执行该核验。状态读取结果不完整时保留原选择，后台账号进入待核对，切换阶段沿原操作恢复。
- 已有固定宿主按首次接入 SOP 刷新源码。安装器交付 `tui_kernel_catalog.py`、`tui_kernel_delivery.py`、`tui_kernel_update.py`，从原更新入口继续后续换版。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 回执修订、目标或清单摘要变化 | 返回冲突并刷新候选 |
| 已下载镜像缺失、镜像 ID 变化或项目库失效 | 安装前返回重下载提示 |
| 配套包声明、摘要或直发插件不符 | 准备失败，现有活动内核继续服务 |
| 活动选择或修订已由管理员改变 | 原作业移至待核对，保留管理员选择 |
| 复用账号镜像的全量换版仍有上一作业原 sender | 原版恢复准入，上一作业继续收尾 |
| 原镜像、账号、角色或环境代次不匹配 | 隔离该账号并展示待核对 |
| 账号仍有独立工作或租约 | 该账号等待空闲，其余事项继续 |
| 已恢复接单后执行器中断 | 续接已生效发行的后台事项并保护后来业务写入 |
| 总量未知、命中本地缓存或进入校验 | 分别显示可用字节、缓存或校验状态。安装资格由准备回执决定 |
| 未通过管理员鉴权 | HTTP 401 |
| 账号与记录不对应，或修订已变化 | HTTP 409，刷新后核对当前记录 |
| 安装许可与操作、账号或代次不符 | 网关拒绝该排他许可，HTTP 409 |
| 原节点暂时失联 | 返回 `deferred`，页面显示「该账号延期、平台可继续」 |

### 5. Scenarios and Examples

- 同一工具等待期间连续安装两次，本机及 SSH 各自完成两次健康检查并恢复接单。客户端回传 A 版的原结果时沿两次已完成的交接认领一次。只更换控制组件时按实际账号镜像复用其代次。
- 正常。下载完成后刷新页面，继续使用原准备回执。点击「立即重启」后，控制服务先恢复接单，兼容账号继续使用原环境。
- 快切关闭时，V2 待工具回执由原发送器持有。中央服务验收和恢复接单后，等待的账号及 SSH 节点分别续办。
- 边界。本地候选材料失效时重新下载。账号独立活动无法立即收尾时通过账号后台进度重试。
- 错误用法。用最近一次下载回执替换其他目标的回执。正确处理。安装请求携带该目标与清单摘要对应的准备操作 UUID。
- 例如，两个镜像层下载到约三分之一时，进度页显示字节及 33%。下载结束后仍须完成本地校验才能重启。把解包大小当网络传输分母会使百分比失真。
- 同账号 A 的原进程已退出，B 仍在等待工具。支持逐会话核对时，只关闭 A。B 可在原网关被替换后继续交还结果。失联的探测只说明当前联系中断，恢复联系后重新核对。
- 两个节点可从不同的原摘要升级到同一配套摘要，再在回退时读回各自选择。选择配套制品时以实际账号组件为准。只按目标控制组件发行查找内核会误选控制单独换版下载的包。

### 6. Tests Required

- `verify_system_update.py --tui-install <旧二进制目录> <CLI目录> --tui-install-chain` 验证两个节点的实际容器代次、新请求、迟到和重复结果。追加 `--tui-install-reuse-account` 验证第二次安装复用账号镜像。
- `test_system_upgrade` 验证旧执行器接入时，对固定清单内的 Python 源码在备份、比较和恢复中使用同一 256 KiB 单文件上限，清单 JSON 沿用原大小限制。
- `test_system_updater` 覆盖持久准备回执、缓存失效时原版继续服务、开放准入与账号更新顺序、单账号故障和重试。
- `test_control_capture_retries_local_lock_unknown_before_freezing`核对全局ready下的临时占锁及原预算耗尽；普通waiting重启后续办测试同时核对已完成和needs_check不重排。`test_account_image_observation_is_reused_only_for_identical_selection`与旧内核续接测试核对同/异选择及继承作业。
- `test_prepared_images_reuse_verification_and_reject_mismatch` 覆盖相同镜像、变化镜像和旧回执。快切关闭的账号回执重试用例核对中央先完成、节点进入后台和原工具轮收口后续办。
- `test_system_update_recovery`、`test_account_update_identity` 及网关绑定测试覆盖原排他许可、外来占用、跨账号、角色、环境和代次拒绝。
- `verify_system_update.py --fast-transition` 覆盖旧账号请求、后台延迟、失败重试、运行环境代次、SSH 节点独立换版和中断恢复。`verify_system_update_browser.py` 覆盖下载后刷新、重启确认、恢复接单和单账号重试。
- `FLOWER_TEST_LOCAL_DOCKER=1` 启用 `test_system_host` 的回环仓库用例。核对实际下载字节、离线包切换和缓存；浏览器验证同页重启、回执不匹配、重开以及双击幂等。
- `recovered_receipt_preserves_original_identity_and_blocks_replay` 核对终态及迟到回执。`source_status_returns_exact_receipt_idle_independently` 核对逐会话证明。浏览器用例验证单条恢复、失联提示及对应账号续办。
- `test_tui_kernel_delivery`、`test_cluster_synchronization` 和 `test_system_updater` 核对坏包、激活时序、原作业重试和回退。签名隔离演练须分别读回中央和 SSH 的安装前、激活后及回退摘要，再用已激活内核检查官方 CLI 的公开首轮与工具续轮各一次投递。
- `test_kernel_rollout_uses_physical_sender_state_and_central_mount` 核对真实角色的证据形状、中央挂载范围、重启中状态和不完整观察。`test_rolling_kernel_checks_sender_even_with_empty_account_plan` 核对后台计划为空时的激活阻断与安全重试。

## Scenario: 候选项目库准备与控制端验收

### 1. Scope / Trigger

调整签名候选的项目库准备、控制服务健康检查或旧版兼容安装重试时适用。

### 2. Signatures

- 声明 `vibebench.project-library-prepare=1` 的控制镜像支持 `python3 -m project_library_preparation <source> /data`。默认内容源为 `/repo/project_library`。
- 控制镜像用 `COPY --link` 固定项目库复制层。构建参数 `SOURCE_DATE_EPOCH=0` 和 `type=docker,rewrite-timestamp=true,unpack=false` 让重新创建的父目录也有确定时间戳，Docker 继续加载候选供联合发布。项目库目录、权限、文件内容及校验实现摘要随 `vibebench.project-library-fingerprint` 写入由签名清单约束的镜像配置。
- 私有回执位于更新状态根的 `socket/project-library-<control-release>.json`。`binding` 固定部署、控制镜像批次、配置摘要、引用和内容源。`entry` 保存冻结摘要、目录身份和各清单摘要。可选的 `fingerprint` 记录生成回执时核对的镜像指纹。Compose 通过 `V3_PREPARED_PROJECT_LIBRARY_IMAGE` 将预期配置摘要传给调度器。
- 操作投影的 `control_health` 可含 `candidate`、`restore`。每组分别返回 `gateway` 和 `orchestrator` 的 `state`、`attempts`、可选 `http_status` 和 `duration_ms`。历史记录允许无该字段。

### 3. Contracts

- 宿主验签并核对候选镜像。原回执证据无法复用时，在暂停接单前用精确镜像启动准备容器。容器无网络、根文件系统只读，仅挂载项目库目录和内容对象。只有完整校验及注册通过才发布私有回执。准备过程不登记业务库行。
- 候选指纹与原已安装组合的回执指纹相同时，宿主核对原绑定、冻结目录身份和清单后，通过原 `entry` 为目标配置摘要原子写入独立回执。旧版回执、其它控制配置、指纹变化或本机内容失效时走完整准备。
- 候选启动核对回执归属、冻结目录身份和各清单字节。项目管理器复用已注册对象，种子和离线制品使用时继续按原摘要合同读取。无准备标记的历史镜像和普通启动沿原注册路径。
- 健康探测分别记录两端最后结果，HTTP 头已收到时保留状态码，探测时限共享原操作窗口。失败回退前先保存候选结果，恢复结果另存。公开字段只包含探测摘要。
- 兼容重试时，宿主仅归档已核对为 `platform_restored` 的 SSH 终态日志。须匹配当前已准备的节点及原已恢复操作的 ID、epoch 和节点回执。归档保留原字节。同一任务的在途日志留给原恢复流程。新编排器也把 `platform_restored` 识别为终态。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 项目库准备失败 | 原版继续接单 |
| 内容与校验指纹一致且原已安装回执有效 | 从已验证冻结目录生成独立目标回执 |
| 候选启动遇到回执不匹配或冻结清单变化 | 维护期间启动失败，沿原操作回退 |
| 任一端返回 HTTP 错误或未响应 | 保存该端状态和尝试次数，另一端继续探测 |
| 已恢复节点记录无法核对归属 | 中止新兼容安装，保留原记录 |

### 5. Scenarios and Examples

- 正常。已有冻结版本可在准备阶段核对后复用。新调度器启动直接加载已注册的索引。
- 错误用法。把上一版回执改名作为候选。正确处理。只复用已核验的 `entry`，重新用目标镜像身份写入 `binding`。
- 边界。候选网关返回 503，调度器返回 200。回退两端返回 200，候选 503 仍显示在原操作中。
- 错误用法。重用上一次已恢复作业的 epoch。正确处理。核对并归档终态记录，由原作业入口登记本次维护身份。

### 6. Tests Required

- `test_project_scenario_content` 覆盖候选摘要不匹配、冻结目录替换、清单变化及启动期间无种子树和制品重读。
- `test_system_host`、`test_system_updater` 和 `test_cluster_synchronization` 覆盖探测失败、回退证据保留、以原记录归档及拒绝未恢复的作业。
- `test_system_build_cache` 覆盖源码或校验实现变化时的指纹，以及控制镜像确定性导出参数。独立 Docker 构建对照只改控制代码时的项目库层摘要。`test_system_host` 覆盖回执复用与来源、内容指纹或本机元数据变化时回到完整准备。
- `verify_system_update_browser.py` 验证两组探测在同一更新详情独立显示。隔离发行验收覆盖真实旧版镜像、合成 SSH 节点、连续故障回退与最终成功安装。

## 平台更新候选镜像回收

### 1. 范围与触发

- 固定宿主在准备前、原操作终态、成功 `_clean()` 和空闲巡检中回收已失效镜像。中央节点巡检补清独立同步和宿主预取中未生效的候选。沿现有 updater v2 公开协议交付。

### 2. 签名与入口

- 固定宿主私有 socket 接收同 UID 和令牌认证的 `POST /maintenance/node-image-retention`。安装器把 `orchestrator/system_update_image_records.py` 纳入 `SOURCE_FILES`。已有 v2 部署执行 [同协议源码刷新](../../../../deploy/flower2api/SYSTEM-UPDATES.md#迁移包与废弃候选回收接入)。

### 3. 合同

- 查询体包含 `deployment`、正整数 `node_id` 和 `node_revision`、32 位十六进制 `node_key`、64 位 `config_sha256`、可空 UUID `after` 和布尔 `protection_only`。返回 `protocol=1`、`deployment`、`node_key`、状态 `revision`、`protected`、`candidates` 及可空 `next`。最终删除前持共享锁读取 `protection_only=true`。
- `operation.json` 的可选 `image_acquisitions` 按 `registry:<role>` 或 `bundle:<role>` 保存 `source`、`existed`、`image`。`image` 固化角色、引用、批次、提交、配置与仓库摘要，实际 `image_id` 在观察到写入后补记。SSH 宿主预取写入 `prefetch-records/<node_key>/<role>.json`。独立同步写入节点私有 `maintenance/image-acquisitions/<uuid>/<role>.json`。写入前保存意图，未确认写入且镜像暂缺时继续巡检。
- 保护 `current`、`history[:2]`、在途和滚更恢复组合、最新有效 `prepared`、所有容器、受管控制端选择和同 daemon 的其它节点冻结来源。仅确切的其它 v3 部署证据触发共享部署延期。已签名且无新增字段的旧终态操作按原选择回补。
- 宿主与 SSH 先读取 `GET /containers/json?all=1`，按摘要的 `Image`、`ImageID`、`ImageManifestDescriptor.digest` 和 `Labels` 核对所有状态容器的引用及归属。仅对 v3 的 `gateway`、`orchestrator`、`node-control` 按 ID 补查 `Config.Env`，保护 `V3_ACCOUNT_IMAGE` 与 `V3_CONTROL_IMAGE`。补查返回 404 时，以一次新摘要确认该 ID 已消失。仍在摘要内或读取失败时延期。网络归属直接读取列表标签。
- 保留锁位于中央 `bench/cluster-image-cache/retention.lock`，目录 0700，空锁文件 0600。固定宿主按存储锁、保留锁、状态锁顺序进入，独立状态事务可从保留锁开始。安装等候同进程回收释放存储锁，外部维护沿原互斥。中央备份排除可重建的保留锁目录。
- 宿主空闲回收先选到期候选，再按需获取存储锁。空闲每 5 分钟检查，历史分页未完成时以 15 秒继续。被保留的候选冷却 15 分钟，生命周期触发可优先重检。SSH 先读本地回执和保护集合。节点或保留视图发生变化时清除原候选冷却。两端均先核对容器使用和同 daemon 保护，再读取流式镜像归档。
- 缺失写入结果的候选在原回执可选 `absent_since` 字段登记首次缺席。宽限内采用 2 分钟候选冷却，30 分钟后再次缺席才收口。宿主 `image-cleanup.json` 按引用记录，节点 `image-candidate-cleanup.json` 按 `operation_id:role` 记录，兼容原回执缺少该字段。
- SSH 在共享锁外核对门禁、组件、同 daemon 的部署及容器。锁内的最新保留视图、SQLite 和门禁复核、别名、实际容器引用与最终删除共用 4 秒总预算。锁内读取节点行使用 `ClusterStore.get(node_id, wait_for_writer=False)`。超时释放共享锁，后续按 Docker 实际状态重检。

### 4. 校验与错误

| 条件 | 结果 |
| --- | --- |
| 保护命中、镜像归属或额外别名冲突 | 保留实际对象 |
| 按签名内容、批次、标签和引用确认的废弃候选 | 宿主 `docker image rm <reference>`，SSH Docker API 使用 `force=false&noprune=true` |
| 旧固定宿主、远端离线、门禁或授权视图待核对 | 本轮延期，后续周期重新核对 |

### 5. 场景

- 两次下载目标不同，新操作在排他保留锁内持久登记后，旧准备退出可安装范围。当前下载、已有容器引用和历史组合仍受保护。手工扫描 `docker image ls` 只能提供观察信息，回收范围由本部署的签名操作或原节点证据建立。

### 6. 验证

- `test_system_updater`、`test_system_host`、`test_cluster_image_cleanup` 覆盖旧记录、停止容器、替代准备、迟到写入和存储锁竞争。`test_system_upgrade` 与 `test_storage_backup` 覆盖固定包隔离导入及恢复后重建锁。`verify_system_update.py --retention-only` 验证实际 Docker 对象和保留集合。
- 回归需断言已收口候选零远程调用、停止容器零流式导出、宿主无候选零存储锁、迟到写入及持续缺席的不同结果，以及 SSH 网络超时后排他保留锁可获准。
- 宿主与 SSH 分别覆盖第三方 `dead` 容器的引用保留、无关容器不阻塞删除、受管控制端 404 后消失或仍在列表中的分支。

## Scenario: containerd 镜像摘要标签兼容、节点安装回退退避与静态重授权放行（v1.60.1–v1.60.20）

### 1. Scope / Trigger

- Trigger：开启 `io.containerd.snapshotter.v1` 的 Docker 宿主/远端节点按 `@sha256:` 拉取并打 tag 后回收旧镜像；远端节点 SSH 推包遇单流黑洞/containerd ingest 锁阻塞、`restoring` 幂等重入或存在静态待重授权账号阻塞更新与节点同步。
- 实现依据：`services/orchestrator/{system_update_image_records.py,cluster_image_cleanup.py,cluster_deployment.py,cluster_service.py,cluster_synchronization.py,cluster_restart.py,credential_ownership.py,system_updates.py}`。

### 2. Signatures

- `system_update_image_records.pinned_reference(entry: dict) -> str`、`image_aliases(image: dict, entry: dict) -> list[str] | None`。
- `cluster_image_cleanup._owned_references(actual: dict, image: _Image, proof: dict | None) -> list[str] | None`。
- `cluster_deployment._pending_image_acquisition(base: Path, scope: dict, image: dict) -> tuple[str, bool] | None`、`track_node_image_writes(node, row: dict)`、`NodeDeployment._pull_on_node(remote, reference, pinned, original, ...)`。
- `cluster_service.ClusterService._install_node(...)`；`credential_ownership.{is_static_gateway_reconcile, ownership_blocks_maintenance, remote_matches_static_gateway_reconcile}`。

### 3. Contracts

- **containerd `RepoTags` 兼容与回收**：containerd image store 下按 `repo@sha256:...` 拉取后打 tag 时，Docker `inspect` 会把同一受信摘要引用同时写入 `RepoTags` 与 `RepoDigests`。`image_aliases()` 允许 `RepoTags` 包含 `entry['reference']` 与 `pinned_reference(entry)`；`_owned_references()` 在无 `proof` 路径允许 `RepoTags` 含单一匹配 `repo@sha256:...` 摘要引用。两端均按 **tag 优先、去重后逐项回收**，继续严格拦截外来 tag 或冲突摘要。固定宿主运行 `/opt/vibebench-v3-us/updates/source/` 独立副本，修改 `system_update_image_records.py` 后须执行同协议源码刷新并重启 updater 服务方可生效。
- **节点推包回退与待定凭证复用**：SSH `_load_image` 保持主路径；遇传输异常或导入错误且存在受信 `pinned` 摘要时，记录脱敏 warning、关闭导出流、按事前 `pid` 失效 docker 隧道并重建 `DockerClient`，安全回退 `_pull_on_node`（`anonymous=True` + OCI 摘要 + `RepoDigests`/`RootFS`/`Labels`/tag 归属全检）；无 `pinned` 离线镜像保持原报错。`track_node_image_writes` 经 `_pending_image_acquisition` 复用同 scope/目标且 `image_id is None`、未被 `image-candidate-cleanup.json` 标记 `removed`/`absent` 的 pending 目录（保留首次 `existed=False`），防止重试堆积 `image-acquisitions` 目录。
- **节点安装退避与 `restoring` 幂等**：`_install_node` 按内存键 `(node_id, revision, target_release)` 维护连续失败退避 `60s → 120s → 240s → 300s`（不污染 `preparation_json`，成功/人工显式重试/节点移除/关闭时清零）；失败时于 `recover_original` 前弹出缓存 `docker_clients[node_id]` 并按 `pid` 失效 docker 隧道，输出脱敏结构化 warning。`cluster_synchronization.py` 与 `cluster_restart.py` 保证 `restoring` 阶段重试幂等不死循环，且系统更新排空期间放行取消端点。
- **静态等待重授权账号非阻塞**：当网关账号处于 `phase='reconcile'` 静态等待重授权（`is_static_gateway_reconcile` 且 `remote_matches_static_gateway_reconcile` 核实匹配）时，`system_updates.py` 与 `cluster_synchronization.py` 放行其系统更新与节点同步流程（保持停止/不误启），不再因网关拒绝普通维护租约（503）永久卡死整机升级或节点同步。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| `RepoTags` 仅含受管 tag 与同一受信 `repo@sha256:...` | 去重后按 tag 优先逐项回收，0 残留 |
| `RepoTags` 含外来 tag 或与受管 `RepoDigests` 冲突的摘要 | 拒绝删除，保留对象并记录保留计数 |
| SSH `_load_image` 失败且具备受信 `pinned` 摘要 | 按事前 PID 失效隧道并重建客户端，回退 `_pull_on_node` 全检安装 |
| SSH `_load_image` 失败且无 `pinned` 摘要 | 不回退，按原错误记录脱敏日志并进入指数退避 |
| 账号处于静态 `reconcile` 待重授权（核对匹配） | 放行系统更新与节点同步并保持停止态；非静态或远端不匹配仍 fail-closed 拦截 |

### 5. Scenarios and Examples

- 正常：在开启 containerd snapshotter 的 Docker 29.x 宿主机与远端节点上，旧版 `v3-ci-*` 镜像 `RepoTags` 为 `["repo:tag", "repo@sha256:<digest>"]`，两端均识别为合法受管别名并自动清除（`retained_count=0`）。
- 边界：US→main 推包遇单流黑洞阻塞 30s 后触发 `_pull_on_node` 按摘要直拉完成准备，且重试期间复用同一 pending 目录不产生孤儿目录堆积。
- 错误用法：只升级控制容器镜像却未同步刷新宿主机 `/opt/vibebench-v3-us/updates/source/orchestrator/system_update_image_records.py`，导致宿主机 updater 仍沿用旧版 `image_aliases()` 持续保留所有旧镜像。正确处理：按同协议源码刷新步骤更新宿主源码并重启 `vibebench-updater` 服务。

### 6. Tests Required

- `deploy/flower2api/test_system_host.py::test_containerd_pinned_repotag_is_cleaned_and_foreign_digest_retained`：验证宿主 containerd 同摘要 `RepoTags` 成功回收且外来摘要/tag 严格保留。
- `services/orchestrator/test_cluster_image_cleanup.py::{test_containerd_pinned_repotag_removed_and_conflicting_digest_retained, test_containerd_pinned_repotag_candidate_is_reclaimed_without_duplicate_delete}`：验证远端节点历史清理与候选清理无重复删且冲突摘要保留。
- `services/orchestrator/test_cluster_deployment.py`、`test_cluster_node_installation.py`、`test_cluster_restart.py`、`test_cluster_synchronization.py`、`test_system_updates.py`：覆盖 `_pull_on_node` 降级、pending 目录复用、退避递增清零、`restoring` 幂等、排空取消放行及静态 `reconcile` 账号更新放行。

## Scenario: 节点升级与回退保留已停用的 Claude 账号

### 1. Scope / Trigger

SSH 节点同步、续接中断作业、回退原组件和完整平台验收都要区分升级前环境状态与当前网关状态。凭据归属为 `ready` 的账号也可能已被网关停用。

### 2. Signatures

- `NodeSynchronization._restore_accounts(node, name, job, *, preserve=True, checks=())` 在启动原角色或交付准备请求前读取 `NodePreparation.gateway_config`。再次停机前沿原账号顺序复核维护许可。
- `ClusterService.remote_cc_state(account, row, runtime, assignment, *, allow_partial=False)` 使用 `NodeTransportInspection(verify_stopped=True)` 返回已核实的 `(running|stopped, release)` 或 `None`。仅恢复重试允许补查 `NodeInspection` 后返回 `partial`。`remote_stopped_release` 仅接受停机结果。
- `PreservedRestart.previous_fence` 可携带上一份已撤销的隔离范围。节点在同一环境锁下比较原记录并撤销尚未送达的停机。
- `NodeSynchronization.environment_snapshot(row, account, *, quiescent=True)` 为远程 Claude 环境提供 `gateway_account_id`、`assignment_revision`、`inactive_stopped`。固定宿主的 `HostDeployment.health` 使用该快照验收，已有安装按同协议刷新宿主源码后生效。

### 3. Contracts

- 绑定账号的配置取自 `GET /admin/runtime/accounts/{id}/config`。核对整数账号 ID、`platform=claude_code` 和 `auth_type=oauth`。健康状态为 `active` 时还要核对当前工程账号启用值与 `GET /admin/accounts/{id}/work-control` 的 `work_enabled`。正在等待本节点就绪的同绑定启用操作允许先准备环境，由原协调器完成接单。AGY 读取运行配置中的 `work_enabled`。独立 CLI 沿用原路径。
- `draining` 遇到同一整体停用遗留的独占许可，安装方仅在原节点、配置、分配及环境代次一致时复核原操作。完成后重读网关许可。其它维护继续等待。
- 对 `disabled` 或 `error`，沿原流程排空、取得维护许可、撤销原隔离并核对 CLI 身份。确认对应操作的 `cancelled` 记录、原分配和实际停机后，将中央状态从 `ready`、`cli_reconcile` 或 `stopped` 同步为 `stopped`。条件写入匹配绑定、节点、分配版本、环境代次及三角色 ID。仅清除匹配该代次的发送器登记。
- `restoring` 重入时，`source_restored` 只表示原隔离已撤销。若账号恢复运行后才停用，核实原代次原角色或重建后的相邻一代、网关绑定及目标账号镜像。在 `cc_stop_fences[工程账号ID]` 先登记原作业、上次隔离范围、新隔离范围、网关账号、批次、镜像及角色 ID。原 `accounts` 和 `fences` 保持原值。重试按节点实际记录续接同一停机，只有取得新鲜停机回执后才能继续后续 CC 和 AGY。
- `rolling_back_control` 保留 `rollback_from`。`draining` 中断时列表可能只完成部分隔离。只接续本作业实际执行的隔离。旧回退日志缺少来源阶段时兼容这一情况。停机镜像核对在 `current.json` 缺失时继续扫描完整归档，沿用节点、配置摘要、账号绑定、分配、代次、三角色和镜像身份检查。
- 停用账号保留旧镜像时，核对已完成的原节点安装记录、原控制容器、账号镜像 ID 和引用及同代三角色。宿主只对已核实停机、维护前后归属、代次、来源与角色 ID 一致的原绑定接受原镜像。运行角色仍执行同批验收。

### 4. Validation & Error Matrix

| 条件 | 处理 |
| --- | --- |
| 账号已停用，原隔离与停机证明一致 | 跳过角色启动、准备交付和新绑定登记，继续恢复其余 CC 和 AGY |
| 排空中途回退，中央缺少某账号的隔离回执 | 尚未轮到的账号保持原状。同作业节点已隔离时补记原范围并撤销。冲突记录阻断回退 |
| 再次停机时断流 | 仍停用则复用原操作号。若已启用且停机尚未开始，在原节点撤销迟到停机。`fencing` 或 `fenced` 接续原撤销。`cancelled` 重读实际状态 |
| CLI 或发送器已先退出 | 补查原节点空闲、同代绑定及实际角色。继续停止其余组件，最终逐个核对停止状态、重启标记和 PID。空绑定本身不代表停机成功 |
| 当前文件损坏、维护目录缺失或归档无匹配证明 | 拒绝旧镜像验收 |
| 网关失联、状态未知、在途凭据交接或原回执错配 | 保留原作业，等待核对 |
| 旧镜像缺少原安装凭据，或角色仍在运行、重启或 PID 非零 | 拒绝旧镜像验收 |

### 5. Scenarios and Examples

同节点先有停用 CC，再有可用 AGY。升级完成后 CC 保持停机，AGY 正常恢复。原作业重试仍须核对当下的停机证明。错误做法是先启动旧角色再判断网关状态。正确顺序是在 `restart-preserved` 和平台回退的 `start()` 之前复用本次准备投影核对状态。

账号 A 已从第 9 代更新到第 10 代，账号 B 交付中断，A 随后被停用。重试按第 10 代核实节点绑定和目标三角色，安全停止 A 后继续 B。直接用原第 9 代的停机证明会反复失败。

若 A 在停机命令送达前又恢复启用，节点先核对上次撤销记录，将本次停机编号标为已撤销。后到的相同编号隔离请求被拒绝，原运行角色继续使用。

### 6. Tests Required

- `test_cluster_synchronization` 覆盖混合节点完整安装、部分恢复后停用及重新启用、隔离中断续接、许可失效、静态待重授权、排空回退、旧镜像归档空窗和身份冲突。断流重试核对实际停机次数、代次、发送器登记与后续账号恢复。
- `test_cluster_restart` 验证撤销未发出的停机和旧命令迟到。`test_cluster_environment_management` 验证丢失停机回执后立即排空时只释放匹配许可。
- `test_system_host.HostNetworkNamesTests.test_health_accepts_only_original_inactive_stopped_remote_cc_roles` 覆盖同组停机角色通过验收，以及归属漂移、角色替换或旧镜像运行时拒绝。
