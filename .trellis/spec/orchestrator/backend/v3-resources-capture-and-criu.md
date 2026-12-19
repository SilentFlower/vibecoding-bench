---
applies_to: [services/orchestrator/account_runtime.py, services/orchestrator/main.py]
triggers: [三角色在线CPU, 请求内容采集开关, CRIU默认选择, 官方CLI遥测]
---

# 三角色在线 CPU、内容采集开关、CRIU 与官方遥测

## Scenario: 三角色在线CPU与重建恢复

### 1. Scope / Trigger
- 修改环境资源接口、三角色创建、评审交接或系统更新CPU恢复时适用。仅隔离布局2，内存、PID和账号并发沿原合同。

### 2. Signatures
- GET/POST `/api/environments/{environment_id}/cpu-resources`，沿既有管理鉴权。
- POST字段：`expected_generation:StrictInt,expected_revision:StrictStr,cpus:{cli,sender,network}`；额度为严格数字，拒绝额外字段及bool。
- `cpu_resources.read_resources(runtime,row)`、`set_resources(runtime,row,expected_generation,expected_revision,cpus)`；`read_policy(runtime,row)`读取重建策略。
- `cpu_resources.default_cpu_limits(values:dict|None=None) -> dict[str,int]`：省略values读取环境，返回三个角色的NanoCpus；部署预检与角色创建共用。
- 返回generation、revision、host_cpus、cpus、persisted_cpus；revision冻结环境代次、持久策略及实际容器身份/额度/生命周期。

### 3. Contracts
- 三角色分别支持0.01到Docker宿主NCPU核，总和不设3核上限。CPU是共享调度额度，按NanoCpus精度校验有限数字，保留正数预算模式。
- POST先登记部署维护活动，在环境锁内重读当前环境及未删除账号；拒绝维护中、内核切换/对账中、评审串行交接中或旧代次/revision。只通过Docker更新NanoCpus，逐项核对实际归属、镜像、Memory/MemorySwap/PidsLimit、启动时间、重启数及运行状态/PID保持。
- 私有0600 `runtime/cpu-resources.json`为schema_version=1、environment_id、account_id、revision UUID、三角色nano_cpus；严格拒绝损坏、链接和错误归属。实际额度全部确认后原子发布。Docker异常可能已经生效，尝试集合先登记再调用；失败按原不可变容器恢复额度和原策略，记录restored或reconcile。
- 新角色CPU默认CLI1.5/sender1.5/network0.5核，通过 `V3_ACCOUNT_CLI_CPUS`、`V3_ACCOUNT_SENDER_CPUS`、`V3_ACCOUNT_NETWORK_CPUS` 独立覆盖。缺省或空字符串使用默认；有限数字至少0.01核且精确表示为整数纳核，bool、非法数值及超长小数拒绝。转换使用Decimal精确整数比，禁止依赖乘法上下文先舍入后验精度。固定宿主更新包SOURCE_FILES包含cpu_resources.py。
- 角色创建先使用独立默认及旧评审布局，最后应用合法保存策略。旧schema1布局只覆盖CPU核验视图，原内存/PID及文件保持；串行评审借用当前CLI额度，保存策略与三个实际角色逐项相等后使用新额度。无保存策略时总上界取三角色默认总量与旧V3_ACCOUNT_CPUS较大者；旧总量2核不将新角色按6:1:1重新分配。
- 宿主HostDeployment.environment_cpu在排空后、重建意图前冻结实际额度到operation.environment_cpu_before。新角色重建及软件失败回滚后按不可变ID/标签恢复，仅CPU变化；兼容旧平台忽略新策略文件。旧无限CPU且缺策略保持原升级路径，显式策略与实际预算不符时拒绝。
- 页面独立CPU表单按需读取，列表轮询保持输入；提交冻结revision，关闭/离页作废迟到回执。失败要求重读实际额度，成功提示即时应用并保存重建配置。

### 4. Validation & Error Matrix
| 条件 | 结果 |
| --- | --- |
| 三项各2核，宿主4核 | 接受合计6核 |
| bool/非有限值/低于0.01/单项超宿主 | 更新前拒绝 |
| 旧revision、错误归属、交接或维护占用 | 409，保留当前操作归属 |
| Docker返回失败但实际生效 | 按已尝试角色恢复并核对 |
| 策略损坏、链接或跨环境 | 明确拒绝，保持故障可见 |
| 旧平台重建恢复默认CPU | 宿主恢复维护前实际额度并验收 |
| 默认配置超长小数或非有限值 | 部署预检及创建前拒绝，保持精确纳核校验 |

### 5. Scenarios and Examples
- 正常：CLI=2、sender=1、network=0.5，保存后即时生效，下一次重建按同策略创建；系统回滚也保留实际额度。
- 基础：新环境无策略使用1.5/1/0.5，历史实际角色由GET观测；已有显式策略优先。
- 精度边界：1.000000001与相同值的尾随零合法，1.0000000000000000000000000001拒绝；禁止先舍入为1再接受。
- 错误用法：限制三项合计3核、只调用不支持nano_cpus的Docker SDK Container.update，或重建后丢掉在线调额。正确处理：逐项校验，沿SDK JSON入口发送NanoCpus，并由策略/宿主维护记录分别承接重建与旧版回滚。

### 6. Tests Required
- test_cpu_resources：合计6核、CAS、真实Docker SDK回环JSON、未知更新恢复、策略归属/链接及评审交接拒绝。
- default_cpu_limits覆盖独立覆盖、旧总量忽略、非法类型、科学计数法与尾随零；低精度Decimal上下文下合法纳核保持、超长小数拒绝。test_manage覆盖部署预检拒绝同一超长输入，test_system_workflow覆盖固定宿主包独立导入。
- test_account_runtime实际三角色创建沿保存额度；test_project_review_runtime旧布局按新CPU交接、原文件及RAM/PID保持、角色漂移拒绝。
- test_system_update_cpu核维护前持久冻结、重建实际新角色恢复、归属冲突更新前拒绝；原更新器回归保持。
- verify_native_diagnostics_cpu：轮询保留表单、冻结提交、冲突、晚回执、390像素及零真实模型调用。



## Scenario: 账号请求内容采集开关

### 1. Scope / Trigger

修改 `content_capture_settings.py`、`/api/environments/{environment_id}/content-capture`、管理桥准入及环境卡片开关时适用。

### 2. Signatures

- GET 返回 `environment_id`、bench `account_id`、`generation:int`、`revision:string`、`enabled:bool`、`applied:bool`、`supported:bool`及`tls_observer`能力摘要。
- POST 精确接收 `enabled:StrictBool`、`expected_generation:StrictInt`、`expected_revision:StrictStr`，拒绝附加字段。
- `read_settings(runtime,row,observation=None)` 只读复用批量巡检；`set_settings(runtime,row,account,enabled,expected_generation,expected_revision)` 在更新准入和账号锁内应用。Rust `NativeReadinessStatus`可选追加`tls_observer`，内部鉴权`/internal/native/status`也提供该摘要。

### 3. Contracts

- GET/POST 都通过实际 SQL 核对未删除账号与唯一网关绑定。row 的 `gateway_account_id` 为 SQL 投影；并发摘要包含该绑定、环境代次、状态、完整画像和 sender 文件摘要。
- sender 配置沿原 root:1001、0640 合同读取，安全文件读取拒绝链接和越界。`applied` 核对实际 native 配置、采集目录、账号、环境及发送器代次；公开响应排除凭据。
- `native_capture_policy.capture_enabled(fingerprint)`统一解释缺字段为开启，精确false为关闭，非法类型拒绝。新环境、重建和系统更新共用此解释；显式关闭持久保留，legacy发送器不创建原生采集目录。全局info/debug选择保持独立。
- 镜像能力标签`vibebench.native-tls-observer=1`对应sender配置`native_tls_observer_protocol=1`。启用采集的原生sender使用镜像内受限broker、固定只读制品和内联seccomp；NoNewPrivs保持true，业务UID1001及P/E/I/A能力为零。加载权限、ABI和回收合同由cc-runtime-bridge的原生TLS采集规范所有。libbpf实际动态库在镜像构建时核对。
- 摘要`state`为`not_installed|disabled|stopped|preparing|ready|unavailable`，附`reason`、`checked_at_ms`、`protocol_version`及`image_admitted`。ready只接受45秒内同账号/环境/代次/内核的巡检，协议为整数1且映像已准入；动态状态不进入配置revision。安装标签、原生worker_ready和单请求采集完整性分别表示。
- `pending_upgrade(root, include_preparing=True)` 同时排除候选下载；该关键字参数默认False，原调用沿用既有判定。
- POST 按 update admission → OAuth owner → profile → environment 锁顺序重读。原生未就绪、配置偏离、旧版本、活动工作、评审交接、内核维护及 API 活动均拒绝切换。
- 开启前独立核对安装协议，关闭态不能遮蔽旧镜像缺能力；失败在领取租约和重建前要求系统更新。操作只核对实际配置并复用既有异步零模型预备，维护锁内不等待网关反向解析绑定。
- 使用唯一 `capture:<uuid>` 领取、claim 和释放网关排他维护租约。API 在维护租约持有期间保持关闭；到期保持关闭，原 owner 可释放。维护重建使用独立租约，CLI 作业登记会阻止画像准备。
- 环境锁阻止其它本地工作进入，更新 admission 覆盖整个操作。重建复用原 ensure，保留 HOME、画像、资源策略及已保存内核。原停止环境在核对后恢复停止状态，过程模型调用为零。
- 指纹 `native_capture_enabled` 与实际 `native_capture_dir` 一致后返回成功。失败恢复原指纹并重新准备；恢复失败或租约释放不确定时置 reconcile，使用原环境维护对账。私有 `runtime/content-capture-operation.json` 保存操作与恢复状态。
- prepare 回执丢失时按唯一 owner 重读并释放本次租约。占用/旧版本返回 409；文件、Docker 或连接故障返回受控 503；明确恢复/对账错误保持可见。
- 开关只影响后续请求，与 request_diagnostics_log_mode 独立。沿用脱敏、7天和2MiB预览；每账号共同容量1GiB，取消份数上限，拒绝入站优先保留。具体容量轮转及最终TLS证据合同由网关settings-database.md所有。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 重复或删除绑定 | 404，零写入 |
| 布尔冒充代次、数字冒充开关、附加字段 | DTO 422 |
| 旧代次/摘要、活动 CLI/API、配置偏离 | 409，保留原策略 |
| 旧镜像关闭态请求开启 | 409，要求系统更新；零租约、零重建 |
| 巡检过期、错代次、缺能力或未知映像 | 显示受控缺口，不能以安装配置标记ready |
| 切换准备失败、恢复成功 | 409，说明原策略已恢复 |
| 恢复或门禁释放失败 | reconcile，明确要求对账 |

### 5. Scenarios and Examples

- 正常：开启→核对实际 sender 目录→关闭，账号独立，身份和内核选择保持。
- 边界：停止环境切换后保持停止；prepare 响应丢失后仅释放本次 owner。
- 正常：首次部署或系统更新后，原生环境自动开启并后台准备；显式关闭经重建继续关闭。错误用法：只检查页面disabled状态决定是否安装探针。正确处理：启用准入独立检查协议，实际ready依赖当前巡检。
- 错误用法：把采集维护登记为 CLI 作业后调用 ensure，导致画像准备被自身作业阻止。正确处理：在原环境锁和更新准入内独立持有排他维护租约。

### 6. Tests Required

- `test_content_capture_settings` 覆盖 DTO/SQL、实际配置偏离、账号独立、忙碌/旧版本、内核下载中零租约/零重建、回执丢失、恢复及门禁失败。
- `test_account_runtime.AccountRuntimeTests.test_content_capture_uses_real_lifecycle_and_preserves_identity` 走实际维护租约及配置重建路径；验证 sender 文件、代次、原身份和内核，作业集合与租约正常收口。
- `test_saved_role_cpu_policy_is_used_when_recreating_containers` 验证三角色重建沿原 CPU 策略；浏览器回归核对冻结版本、独立开关及重复提交。
- `test_native_tls_isolation.py`与真实`verify_roles`区分加载器、Rust sender及其worker，验证精确入口/能力/seccomp、业务零权限、秘密隔离、本地构建和资源压力；root加载器不能套用旧的容器默认UID断言。
- 内容采集测试覆盖缺省true、显式false、非法类型、同代次新鲜ready、旧镜像关闭态零维护写入。浏览器覆盖默认开启、取消、关闭再开启和五类TLS能力状态；真实模型调用为0。


## Scenario: CRIU默认选择、维护应用与实际状态

### 1. Scope / Trigger

- 修改恢复默认值、账号选择、sender入口、预算或前端状态时适用；恢复协议和业务权限沿[runtime合同](../../runtime/backend/runtime-criu-template.md#scenario-原生进程池-criu-热模板恢复协议-1)。

### 2. Signatures

- GET/POST `/api/environments/{environment_id}/criu`；POST为 `{enabled:StrictBool,expected_generation:StrictInt,expected_revision:StrictStr}`，拒绝额外字段。
- `native_criu_policy.account_enabled(fingerprint) -> bool`；`restore_policy(native,fingerprint,installed) -> dict`供角色创建、ensure与读取共用。
- `native_criu_settings.read_settings(runtime,row,observation=None)`与`set_settings(runtime,row,account,enabled,expected_generation,expected_revision)`；`native_settings_operation.apply_settings(...)`复用采集开关维护生命周期。

### 3. Contracts

- 全局 `V3_NATIVE_CRIU` 缺省/空值为1、精确0关闭；账号指纹可选 `native_criu_enabled:bool` 缺省true，非法类型拒绝。native配置、镜像能力、全局/账号选择及独立内存条件共同决定恢复入口；普通exec使用实际资源配置，恢复另需256+300×max_workers MiB，memory_mib=0为配置无限。
- sender.json保存有效 `native_criu_enabled`、固定原因 `native_criu_reason`、可选 `native_criu_protocol:1`。创建选择实际入口；ensure比较有效配置沿原空闲重建门禁。列表查询保持只读。
- 完整摘要包含schema_version=1、environment_id/generation/revision、enabled/platform_enabled/eligible、supported/installed/applied、memory_mib/required_memory_mib、state/reason、checked_at_ms、template_ready和last_start_source。state为disabled/not_installed/requires_rebuild/preparing/ready/unavailable/unknown。revision冻结指纹、策略、sender文件摘要及实际容器/入口身份。
- 镜像标签仅表明installed；applied同时核对唯一绑定、配置选择和实际Entrypoint。旧入口显示requires_rebuild。当前观测需匹配环境、generation、kernel_generation及45秒内整数时间戳；只接受schema1、受控state/reason与精确bool，ready和template_ready必须一致。旧字段缺失显示telemetry_missing，陈旧/跨代显示telemetry_stale；last_start_source仅接受exec/criu_restore。
- reason区分legacy_backend、platform_disabled、account_disabled、image_unsupported、memory_budget、container_rebuild_required、binding_unverified、environment_stopped、telemetry_missing/stale、controller_preflight_failed/unavailable、kernel_unsupported、template_failed/preparing及identity_changed；临时列表读取失败可仅返回schema1/unknown/read_failed。
- POST沿更新准入→owner/profile→environment锁顺序重读唯一账号及CAS。拒绝待处理内核维护、未就绪绑定、CLI/评审作业、API活动或占用租约；开启需核对平台与安装能力。同值且applied直接返回，历史未应用同值沿重建路径执行。
- 唯一criu:UUID owner申请prepare/claim，停止并移除原角色、持久选择、保留代理/HOME/身份及内核选择后ensure重建；原停止环境保持停止。核对后写私有runtime/criu-operation.json。失败恢复原指纹和角色；恢复或释放结果未知进入reconcile。finally只释放本owner租约，prepare回包丢失也重读归属。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 普通预算够、恢复预算不足 | 普通启动，unavailable/memory_budget |
| 全局0或账号false | 显示关闭原因，保留账号选择与普通启动 |
| 镜像具备工具、实际为旧入口 | requires_rebuild，空闲应用后核对 |
| 旧遥测、过期或跨代 | unknown及固定原因，禁止沿用旧ready |
| 未鉴权 / DTO错误 / CAS过期或忙碌 | 401 / 422 / 409 |
| 切换或释放失败 | 恢复原策略或reconcile，错误内容受控 |

### 5. Scenarios and Examples

- 正常：新无限原生账号缺省选择控制器；当前模板登记存活后显示ready，最近扩容来源可为criu_restore。
- 边界：1536MiB、max_workers=6继续普通启动并展示恢复需2056MiB；全局关闭时可保留账号true作为期望值。
- 错误用法：仅凭镜像标签或缺少恢复字段的旧巡检推定ready。正确处理：分别核对目标、实际入口和同代真实模板。
- 上线后：静态准入为受控重建前置条件；发布负责人仍需验收权限、实际恢复、唯一发送及宿主并发资源峰值。

### 6. Tests Required

- test_native_criu_settings：缺省/显式关闭、有限降级、无限额度、实际文件CAS、维护租约、失败恢复、同值旧入口、严格同代遥测；实际ASGI覆盖鉴权、严格DTO、旧CAS及只读发现。
- test_account_runtime：实际Docker调用选择控制器与新CPU，持久策略/采集/内核身份及旧维护回归。
- gateway：可选restore兼容、登记断开、独立预算与饱和计算；verify_environment_ui核对开关及实际状态，所有本地夹具零真实模型调用。


## Scenario: 官方 CLI 遥测部署策略

### 1. Scope / Trigger

修改官方 Claude Code CLI 的任务、项目/Pi、养号、登录或交互执行环境及部署配置时适用。原生发送栈的 `CCRB_TELEMETRY` 沿运行时合同独立管理。

### 2. Signatures

- `cli_telemetry_policy.cli_telemetry_mode(value: str | None = None) -> str`：显式值或环境值校验，返回 off/on。
- `cli_telemetry_policy.cli_telemetry_environment(environment: dict[str, str]) -> dict[str, str]`：返回应用策略后的副本。
- 部署变量 `V3_CLI_TELEMETRY=off|on` 由 compose 传至 orchestrator，服务导入与部署 preflight 共用校验。

### 3. Contracts

- 缺省、空值及去空白后空值使用 off；其它仅接受精确小写 off/on，非法值抛 ValueError。
- off 在受控 settings.env 和最终执行环境写入 `DISABLE_TELEMETRY=1`、`DISABLE_ERROR_REPORTING=1`。on 从两者删除这两个关闭键，恢复官方默认许可；不将0解释为开启，不承诺实际上传。
- `_cli_setup` 覆盖现有 HOME 设置，`execution_environment` 投影到任务、评审、登录及交互执行；Runner worker_env和子命令 `_claude_exec_env` 在最终合并边界应用同一策略。下次CLI启动应用部署选择。
- 自动更新的 `DISABLE_AUTOUPDATER=1` 独立保留，其他模型/env/hooks保持原归属；官方CLI分发体、原生sender及其身份、TLS和模型发送链路各沿自身合同。
- orchestrator镜像的 `COPY *.py` 包含纯策略模块；宿主 `manage.py` 的直接依赖同步登记 `install_system_updater.SOURCE_FILES`，固定源码包须支持仓库外独立导入。

### 4. Validation & Error Matrix

| 配置 | 结果 |
| --- | --- |
| 缺省、空值、off | 两个官方关闭键均为1 |
| on且旧settings/env含关闭键 | 删除两个键，其他设置保留 |
| 0、false、OFF或未知值 | 部署预检及服务策略入口拒绝 |
| 设置on | 恢复官方默认许可，上传仍由官方CLI决定 |

### 5. Scenarios and Examples

- 正常：部署未配置该键，普通任务、项目和养号的官方CLI设置及执行环境均关闭遥测和错误上报。
- 边界：切换on后重新启动CLI，旧的两个关闭键被清理，自动更新继续关闭。
- 错误用法：写入 `DISABLE_TELEMETRY=0` 表示开启，或把CLI策略当作原生sender的遥测开关。正确处理：on删除受控关闭键，两条执行链分别管理。

### 6. Tests Required

- `test_cli_telemetry_policy`：默认/空/off、已有关闭键覆盖、on最终环境清理、非法值拒绝。
- `test_account_runtime`：实际CLI准备入口保留model/hooks/其他env，任务driver及交互exec环境应用策略，on清理旧settings。
- `test_manage`：预检共用值域；`test_system_workflow`：固定宿主包在仓库外独立导入实际依赖。

