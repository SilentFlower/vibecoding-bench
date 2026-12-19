---
applies_to: [services/orchestrator/**, deploy/flower2api/**]
triggers: [请求内核随平台版本交付, sender池测试]
---

# 原生 Sender 池测试与请求内核随平台交付

## Scenario: V3 原生 sender 共享映像池与资源预算（示例与测试）

> 核心合同见 [v3-native-sender-pool.md](./v3-native-sender-pool.md#scenario-v3-原生-sender-共享映像池与资源预算)。

### 5. Scenarios and Examples

- 正常：显式有限部署下，1536m账号选择native293且sender预算为空，`ensure(account, prepare_sender=False)` 使用network256m、sender128m和CLI1152m，停止后唤醒保留容器ID并增加代次；API transport返回native_sender_budget_missing。错误：在CLI入口沿目标预算重建sender，或用捕获任意ValueError后回退来放行API。正确：显式区分准备职责，已生效native继续使用其冻结预算。

- 正常：部署默认无限，新环境无需sender预算即可准备；旧1536m环境在空闲准备时应用，N=4生成memory_mib=0/max_workers=8。错误用法：只改示例默认就认定线上显式1536m已解除，或直接改数据库而保留原cgroup。正确处理：上线修改实际部署配置，沿原维护租约排空、重建并核验HostConfig/cgroup及原身份。

- 正常：旧布局选原生后先显示等待，后台准备成功才显示当前热进程。边界：总 RAM 1536 MiB、默认 N=4 且 sender 预算为空时，显示缺显式预算；合法有限额度准入后，CRIU另行判断恢复条件。错误用法：由目标 native293 推导 CRIU/TLS 已就绪，或将任意503原文透传页面。正确处理：独立核验实际状态，仅传资源原因白名单。

- 正常：无限账号 N=2、max_workers=4，三个角色与派生评审的 cgroup `memory.max/memory.swap.max` 均为 max，CPU/PID 保留。
- 正常：有限账号总4g、N=3、原生sender1536m时，network256m、CLI2304m；3普通/6Haiku实际TLS与加权准入保持。
- 边界：同账号同版的六个进程共享一个封存映像，各worker堆及请求缓冲独立，各账号分别持有池；额外进程默认空闲120秒后剩一个暖进程，下次并发按需重建。既有293隔离合成小请求的V3实测六路峰值约646 MiB、空闲约189 MiB，OOM计数为0；280/293混合、大正文和长流峰值按实际负载另验。
- 错误用法：把分发或执行映像大小当作进程RAM，或将合法低额度配置准入视为实际负载容量保证。正确处理：分别登记分发/展开/实际cgroup数据，按实际负载验证容量。
- 错误用法：布局检查查询已被配置事务停止的HTTP sender。正确处理：核验归属后按停止状态处理；运行中仍查询真实活动。
- 正常：配置试点后服务启动先准备一个 worker；首条占用后才补位，回收超期额外进程时仍保留一个。
- 错误用法：用合成 Messages 请求暖机，或让并发等待者各启动一个备用进程。正确处理：只做零模型握手，复用当前代次已有的补位登记。
- 正常：批量巡检快照显示最近检查时间和暖进程 PID；进程退出后下一轮重新准备。错误用法：将任意错误文本、bearer 或旧内核 ready 转发到环境页面。正确处理：只投影当前归属的白名单摘要。
- 边界：首次检查仅返回 preparing/checking=true，页面显示“正在检查”；同代新鲜 ready 到达后自动恢复。错误用法：把 checking=true 当作旧快照仍可就绪的依据。正确处理：身份与新鲜度继续独立校验。

- 正常：平台更新时显示“平台更新中，结束后自动准备”。错误用法：把维护一律解释为本地准备失败，或把任意原因原文转发页面。正确处理：维护原因沿白名单区分，失败观察继续独立投影。

### 6. Tests Required

- `test_cli_prepares_finite_native_selection_without_sender_budget`、`test_cli_keeps_running_layout_when_sender_exceeds_account_total`、`test_cli_preserves_applied_native_budget_flags_and_workers`：首次/停止、API活动、角色资源与ID、代次、冻结native及开关保持；API缺预算和总量不足拒绝独立。`test_cli_rejects_corrupt_or_missing_applied_sender_configuration` 保留配置对账保护。
- `test_native_sender`覆盖双版128m/1535m及单版1407m准入、N=4/1536m、实际额度冻结、非法有限配置和非正并发拒绝；`test_native_layout_rebuild_after_quiesce_keeps_busy_sender_protected`核对128m低额度真实生命周期传入Docker参数，忙时保护保持。
- `test_review_reaches_cli_handoff_with_native_selection_and_no_sender_budget` 核真实评审入口可到达CLI资源交接；`test_environment_actions_require_proof_and_preserve_applied_layout` 经真实HTTP、SQLite及生命周期核对基础和native布局的rebuild/restore、原证明和代次门禁。实际隔离Docker验证同输入首次与停止后准备、角色cgroup额度、模型调用0及API受控拒绝。 系统更新合成测试同时模拟宿主文件归属和权限调用，以普通UID运行CI原命令验证；真实root归属和只读保护继续由专用Docker验收覆盖。

- `test_account_runtime` 覆盖旧布局目标原生的等待与真实预算失败、秘密过滤、显式重试唯一绑定和当前后端校验；`test_native_sender` 断言缺预算、账号总量不足两项原因及 N=4 低于旧公式的合法额度准入。
- `verify_environment_ui.py` 覆盖旧布局等待、明确预算失败、显式重试到实际 ready，沿既有明暗、移动端及迟到响应场景核验。

- `test_native_readiness_preserves_only_known_maintenance_reasons` 及 `verify_environment_ui.py`：平台与账号维护分别展示，任意原因被固定投影，进程证据保持未观测且零业务写入。

- `test_native_unlimited_layout_and_capture_are_frozen_per_account`、`test_serial_unlimited_handoff_restores_exact_cli_limits` 及部署预检：零哨兵、4 物理进程、实际 Docker/cgroup max、指标 0、全局默认无限与显式有限覆盖、混合历史预算及旧布局恢复；重画像保留资源与采集开关。
- `test_default_memory_is_unlimited_for_missing_and_empty_configuration`、`test_unlimited_policy_migrates_idle_native_and_preserves_applied_identity`、`test_memory_migration_defers_cli_api_and_background_activity`、`test_memory_migration_failure_retains_budget_and_requires_reconciliation`：默认无限、旧native迁移、HOME与CPU策略保持、CLI/API/更新门禁延后及失败恢复。部署 `test_unlimited_deployment_counts_unmigrated_finite_budgets` 覆盖混合预算和只读预检；真实Docker核验三角色Memory=0/MemorySwap=-1、cgroup max、sender1.5核、N=4原生ready及模型调用0。
- `test_native_sender.py`：默认legacy、显式预算、总RAM/CLI下限、未知后端、容量无任意64进程上限；`test_native_layout_rebuild_after_quiesce_keeps_busy_sender_protected`：忙时拒绝、停止后正确重建和代次/预算。
- Rust实际 `native_real_binary`：共享dev/inode及四项封存、6→1空闲回收、取消→0、全部原进程退出后缓存重建、独立凭据及一次提交。
- 预启动回归：`test_account_runtime.py` 验证仅启用绑定、满容量时不腾挪、sender 开关先写后通知；`native_real_binary` 验证首个预热 PID、第二个唯一补位、回收到一个以及零模型计数。
- `test_account_runtime.py` 核验批量读取、绑定/内核代次、新鲜度、非法数字、legacy/休眠及秘密过滤；合成环境页断言读取零写入且准备失败/过期明确显示。
- `test_native_readiness_distinguishes_pending_checks_without_trusting_old_workers` 覆盖首次缺身份、严格布尔进度、真实失败、旧环境/内核及过期快照不投影 PID；`verify_environment_ui.py` 使用实际20秒轮询确认检查中到就绪，失败/冲突原因和零业务写入保持。
- `default_idle_reaper_keeps_spare_until_two_minutes`使用真实子进程及空闲年龄：60秒保留两个，121秒回收到一个；缩短30秒唤醒旧等待，延长300秒继续保留，忙进程、映像缓存及原池身份保持。
- `deploy/flower2api/verify_forwarding.py --native`：真实两账号三角色、HTTP/SOCKS、3普通/6Haiku、同映像/秘密隔离、cgroup峰值与OOM0、默认120秒回收及按账号回退；N4等待上限135秒，验证镜像的额外CA仅限本地夹具。
- 发布验收从实际Release下载附件，核SHA/大小、冻结构建输入并运行真实消费者；合成回环与真实付费推理分开记录。


## Scenario: 请求内核随平台版本交付与历史迁移

### 1. Scope / Trigger

- 平台镜像固定配套280／293内核，账号创建、升级、唤醒、恢复和平台回退按目标账号镜像建立安装表。独立发行、下载及切换入口退役。
- 实现依据：native_sender、native_kernel_upgrade、account_runtime、account_isolation、system_updates及Rust固定制品加载器。

### 2. Signatures

- GET `/api/environments/{environment_id}/native-kernel/releases`及POST `/api/environments/{environment_id}/native-kernel`保持原管理鉴权，统一返回410与“请求内核由平台版本统一管理，请通过系统更新升级或回退平台”。历史query／body退出解析和执行。
- `native_kernel`保留293别名；`native_kernels`按源版本提供`management=platform,source_version,state,revision,current,builtin,platform_release,error`。实际PID／进程数从`native_preparation.versions`独立投影。
- `builtin_config(configuration,versions)`生成目标内置安装表；`validate_records(root,account_id,reconciled=False)`先核对全部旧记录；`migrate_records`原子归一；`archive_binding_records(root,account_id)`在原绑定交接门禁内归档终态。
- `AccountRuntime.ensure(...,prepare_sender=False,native_migration=False)`管理调用沿目标镜像补齐已有原生布局；受控迁移参数只供持久上下文核验后的环境对账使用。
- 网关`native-kernel-probe`和sender`/internal/native/prepare-switch`退出活动路由；普通准备、readiness、status和空闲回收保持。

### 3. Contracts

- 镜像`vibebench.native-runtime-versions`缺省或精确`2.1.293`表示历史单版；精确`2.1.280,2.1.293`表示双版，其余拒绝。根配置代表293，双版另登记280的固定路径。
- 根及每版`release/kernel_generation`兼容解码后清除；Rust仅加载当前源版本的固定内置分发和执行映像，继续核验摘要、大小、精确FD、封存及实际握手。缓存能力继续按`cache_ttl_rewrite_protocol/message_cache_policy_protocol`核验。
- 目标镜像声明`vibebench.native-platform-managed=1`时，重建就绪前核对安装表归一、sender身份和代次，以及`/internal/native/status.versions`中每个目标版本的`available=true`和精确version。此核验沿按需预热及原容量策略执行。
- sender退出`/runtime-releases`挂载及独立发行公钥依赖；旧部署字段兼容保留。平台签名信任根继续生效。
- 两份旧记录分别为`runtime/native-kernel-upgrade.json`和`native-kernel-upgrade-280.json`。拒绝符号链接、非对象及超过65536字节的记录；全部归属和阶段通过后才写入。
- 终态idle/active/restored/failed归一为`management=platform,state=restored`，current、kernel_generation、previous、prepared、preparing_release归空，previous_available=false；保留有界migrated_from审计。旧平台读取为内置选择，重复执行一致。
- draining/switching/restoring/finishing/reconcile及未知状态继续阻挡普通维护。中断对账核对唯一账号、环境／代次、真实活动、旧操作和租约；外来owner／代次继续拒绝。
- `runtime/native-kernel-platform-migration.json`先于重建副作用持久化原记录、账号、环境、代次、停止意图及阶段。恢复核对当前／下一代次；发送器就绪并确认释放本owner租约后删除日志，失败保留reconcile及门禁。停止环境保持停止。
- 绑定切换先检查旧归属与未完成迁移，再在原双端绑定门禁内停止发送器，将终态记录持久归档为`native-kernel-upgrade[-280].account-<旧网关账号ID>.json`后移除活动记录，随后交接DB与凭据。归档写失败保留原记录；提交前中断可重试；新绑定采用内置选择。首次绑定只接纳空历史。
- preparing_release表示已退役下载。它退出维护门禁；启动恢复写空并保留cancelled_preparing_release审计。真实未完成操作、迁移日志及维护租约继续保护。
- API列表及页面保持只读，版本发现、候选、激活、独立回滚／恢复及快速操作轮询退出；TLS、CRIU、资源维护和平台更新操作沿既有合同。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 匿名调用旧管理入口／已鉴权旧调用 | 原鉴权拒绝／410；下载、切换及租约副作用为0 |
| 旧终态选择与当前唯一绑定一致 | 受控边界归一为目标内置选择 |
| 外来账号、未完成迁移或未知阶段 | 副作用前拒绝，明确待环境对账 |
| 外来租约、活动API／CLI或发送连接 | 保留原现场与其他owner门禁 |
| 安装表缺版、固定制品或回执代次不符 | 重建就绪失败，升级沿原恢复流程处理 |
| 退役下载标记／真实未完成操作 | 设置维护可继续／继续阻挡 |
| 原停止环境 | 归一文件并保持停止，下次唤醒按目标镜像补齐 |

### 5. Scenarios and Examples

- 正常：旧sender仅登记293且保存beta选择；平台升级维护阶段登记双版并核验，首笔293／280请求复用同代次、同三角色容器。
- 边界：停止环境迁移保持停止；历史单版目标只登记293；合法换绑归档旧记录，新账号通过同一归属校验。
- 错误用法：延后至首笔API补齐双版布局，遇养号作业后要求重建。正确处理：升级维护阶段先完成目标安装表及就绪核验。
- 错误用法：将HTTP active=0或过期租约当作可接管证明。正确处理：联合核对jobs、执行登记、sender及原owner／generation。

### 6. Tests Required

- test_native_kernel_upgrade：双记录归一及幂等、旧平台重写后的再次归一、旧程序可读、归档与写入中断、候选取消、外来归属／租约、真实维护、持久迁移重启及停止状态。
- test_account_runtime：换绑后真实ensure→transport、解绑／再绑定及交接中断；升级前完整登记，养号占用下首笔两版请求保持代次及容器；停止唤醒和单版目标。
- test_native_kernel_api：旧请求及过时payload已鉴权410、匿名拒绝、零下载／切换／租约副作用。采集／CRIU回归分别核对旧候选与真实维护门禁。
- verify_native_runtime_versions及verify_native_environments：两套页面只读、零退役请求、实际观察未知态、明暗390／1280px及原资源维护。
- verify_system_update.py：Bookworm兼容且启用v3-verification的隔离二进制、同批固定两版制品，核对长流排空、CLI阻断、旧单版登记升级后的真实双版API、停止保留、回退、失败及进程恢复；真实模型调用为0。


