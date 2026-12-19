---
applies_to: [deploy/flower2api/**, services/orchestrator/system_update*.py]
triggers: [分步下载, 账号后台更新, 候选镜像回收]
---

# 分步下载、账号后台更新与候选镜像回收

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
- 准备操作可附带 `download_progress`（`source`、`component`、`state`、`downloaded_bytes`、`total_bytes` 及可选滑动采样 `bytes_per_second`）；`state.json` 可含可空 `active_prefetch_operation` 与 `pending_cleanup_operation`，兼容宿主允许缺省。
- 管理员分页读取 `GET /admin/runtime/system-update/tui-receipts?after=<id>`，响应为 `{items,next}`。按账号和行提交 `POST /admin/runtime/system-update/tui-receipts/:account/:id`，正文为 `{"revision":"<列表中的修订摘要>"}`。

### 3. Contracts

- 下载阶段完成本机镜像验签、制品与项目库准备后立即进入 `prepared` 并开放「立即重启」，远程节点预取解耦至受管后台线程并持久登记 `active_prefetch_operation`（纳入保护集）；新操作抢占先持久置单向 `node_prefetch_cancelled` 并等待预取线程单口收口后再复查，确认容器清理成功才将残留 `prefetching` 合并为 `cancelled` 并清空归属（`resume()` 清理失败时保留归属待复查）。非快速切换（`not central_only`）在关门停服前仍同步完成节点预取。安装复用准备回执核对修订、目标摘要、镜像 ID 与项目库。
- 原版和候选控制镜像均声明 `vibebench.local-account-rollout=1`，且候选能处理本次内核变化时，安装使用后台滚动。中央按控制范围排空、切换并核对健康，SSH 节点后台续办。推理按实际scoped能力协商取消，fast=false的旧源也可取消未保护推理；写入与旧网关已保护工具轮沿原生命周期收尾。
- 宿主在只读挂载的门禁目录生成 `account-rollout-<control-release>.json`。文件锚定当前部署、控制和账号目标批次、原操作和 epoch。过渡来源按账号、环境 ID、代次、原镜像及三角色登记逐项固定。网关只允许对应本机地址、账号和代次的原发送器绑定。
- 控制和数据验收通过后，宿主提交生效发行、开放全局准入并立即宣告 `succeeded`，同时持久登记 `pending_cleanup_operation` 交由后台异步执行完整旧镜像与快照校验轮换（不降低校验标准）。恢复接单后若落盘失败，受 `admission_released` 保护保留 `active_operation` 进入 `reconcile` 绝不回滚；即使连续写盘失败导致磁盘滞留 `committing + release_started`，`status()` 亦投影 `reconcile` 且 `control(..., 'recover')` 放行进入 `committed()` 核对。后台预取、异步清理与 `_activate_rolled_out_kernel` 均锁内重读按字段合并写回避免互抹回执。本机账号随后按各自环境锁、排他租约与预留容量重建。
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

