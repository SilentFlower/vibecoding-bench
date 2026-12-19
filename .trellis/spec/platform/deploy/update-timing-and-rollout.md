---
applies_to: [deploy/flower2api/**, services/orchestrator/system_update*.py]
triggers: [准备切换耗时, 候选项目库准备]
---

# 系统更新耗时口径与候选项目库准备

## Scenario: 系统更新的准备和切换耗时

### 1. Scope / Trigger

修改系统更新下载、验签、安装、中央换版、健康验收或账号与节点换版时适用。普通兼容升级以同宿主、同等负载下 `codex-proxy-rs` 的实测速度为对照，当前提速目标是从开始下载到恢复接单约 10 秒。

常规升级优先缩短实际暂停接单时间，以同库、同负载下关门到恢复接单 10 秒内为目标。下载到可用和暂停接单分别记录。

### 2. Signatures

- 沿用 `POST /runtime/api/system-updates/{prepare,install}` 与操作查询；新增宿主 UDS `GET /events`（200 条环缓冲、`MAX_SSE_SUBSCRIBERS=8` 超限 429、`X-V3-Event-Stream-Id` 流标识、宿主重启游标归零与 1s 断连感知）→ 编排器纯异步 `GET /api/system-updates/events`（`asyncio.open_unix_connection`）→ 网关流式透传（豁免 `status_timeout` 且仅对该精确路径转发 `Last-Event-ID`）；`GET /api/system-updates/version` 维持单键 JSON 体并附加 `X-V3-Instance-Id` 进程实例头。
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
- 停服窗口内 `_stop_controls()` 并行停止双控制容器（等两路收口再抛错），`draining` 前 12 轮与 `wait_controls()` 前 15 轮采用 `0.15s` 短间隔并跳过已就绪角色；滚动安装用 `control_only=true` 探测编排就绪且在 `verifying` 并发重叠 `tui_kernel stage` 与 `wait_controls`。开门前核对实际控制镜像、部署门禁和接管证据。
- `plan_tui_kernel`及`stage_local_rollout`在账号选择完整对象相等时，各自在本次方法内复用一次已验证的账号镜像观察；不同选择分别核对。旧内核作业继承与最终健康验收保持实际来源核对。
- 固定更新器使用的受信 `compose-updates.yml` 在网关启动期采用 `start_period: 5s` 和 `start_interval: 500ms`。签名控制镜像支持启动等待时，Compose 在网关容器启动后并行加载编排代码。编排等内部网关健康响应后才初始化。网关等待沿已有 180 秒健康预算，候选失败沿原恢复操作。正式 `manage.py build` 仅为控制镜像设置该能力标签。
- 已有宿主按同协议源码刷新，并随固定包同步新增的 `deploy/v3/system_update_download.py`。同时同步 `install_system_updater.py`、`manage.py`、`system_updater.py`、`system_update_host.py`、`system_update_database.py`、`orchestrator/system_update_gate.py`、叠加模板和策略摘要。旧模板自动采用原有串行启动顺序。
- 中央恢复接单后立即宣告 `succeeded`，再异步执行完整旧镜像与快照校验轮换（`pending_cleanup_operation`）、逐账号滚动、SSH 节点与 V2 绑定承接。原账号有待工具结果时保留其归属，并由该账号的后台流程继续。用同一账号及新发送器的实际能力确认本次承接。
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

