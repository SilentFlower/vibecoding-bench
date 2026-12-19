---
applies_to: [deploy/flower2api/**, services/orchestrator/cluster_*.py]
triggers: [containerd镜像摘要, 节点回退退避, 停用账号保留]
---

# 节点更新容错、containerd 兼容与停用账号保留

## Scenario: containerd 镜像摘要标签兼容、节点安装回退退避与静态重授权放行（v1.60.1–v1.60.20）

### 1. Scope / Trigger

- Trigger：开启 `io.containerd.snapshotter.v1` 的 Docker 宿主/远端节点按 `@sha256:` 拉取并打 tag 后回收旧镜像；远端节点 SSH 推包遇单流黑洞/containerd ingest 锁阻塞、`restoring` 幂等重入或存在静态待重授权账号阻塞更新与节点同步。
- 实现依据：`services/orchestrator/{system_update_image_records.py,cluster_image_cleanup.py,cluster_deployment.py,cluster_service.py,cluster_synchronization.py,cluster_restart.py,credential_ownership.py,system_updates.py}`。

### 2. Signatures

- `system_update_image_records.pinned_reference(entry: dict) -> str`、`image_aliases(image: dict, entry: dict) -> list[str] | None`。
- `cluster_image_cleanup._owned_references(actual: dict, image: _Image, proof: dict | None) -> list[str] | None`。
- `cluster_deployment.{_NodeRegistryPullError, _signed_pinned_reference, _pending_image_acquisition, track_node_image_writes}`、`NodeDeployment.{prefetch_images(..., progress=None), _ensure_image(..., progress=None), _pull_on_node(...)}`；`system_update_prefetch._emit_progress(...)`。
- `cluster_service.ClusterService._install_node(...)`；`credential_ownership.{is_static_gateway_reconcile, ownership_blocks_maintenance, remote_matches_static_gateway_reconcile}`。

### 3. Contracts

- **containerd `RepoTags` 兼容与回收**：containerd image store 下按 `repo@sha256:...` 拉取后打 tag 时，Docker `inspect` 会把同一受信摘要引用同时写入 `RepoTags` 与 `RepoDigests`。`image_aliases()` 允许 `RepoTags` 包含 `entry['reference']` 与 `pinned_reference(entry)`；`_owned_references()` 在无 `proof` 路径允许 `RepoTags` 含单一匹配 `repo@sha256:...` 摘要引用。两端均按 **tag 优先、去重后逐项回收**，继续严格拦截外来 tag 或冲突摘要。固定宿主运行独立源码副本，修改 `system_update_image_records.py` 后须执行同协议源码刷新并重启 updater 服务方可生效。
- **节点 GHCR 签名摘要优先拉取（Pull-First）与 fail-closed 降级**：远端节点具备受信 `pinned` 摘要（经典 overlay2 存储下经 `_signed_pinned_reference` 复用宿主已验签 `registry_digest`）时，`_ensure_image` 优先调用 `_pull_on_node` 匿名按摘要增量拉取并全检（`RepoDigests`/`RootFS`/`Labels`/tag 归属）；**仅**在明确传输异常（`_NodeRegistryPullError`）时记录脱敏 warning、按事前 `pid` 失效 docker 隧道并自动降级 SSH `_load_image`；内容/标签/归属校验失配（`NodeImagePreparationError`）fail-closed 绝不降级；无 `pinned` 离线镜像直接走 SSH 推包。单节点内 `control → account` 保持串行避免共享 SSH 隧道重连互杀，节点间保持 `max_workers=2`。`system_update_prefetch.py` 允许 `phase in ('preparing', 'prepared')` 并向 `stderr` 输出脱敏 ≤2 KiB NDJSON 进度（含 `strategy: 'registry'|'ssh_export'`），宿主机读线程实时写回 `cluster_nodes` 并发射事件。`track_node_image_writes` 复用同 scope/目标且未收口的 pending 目录防止堆积。
- **节点安装退避与 `restoring` 幂等**：`_install_node` 按内存键 `(node_id, revision, target_release)` 维护连续失败退避 `60s → 120s → 240s → 300s`（不污染 `preparation_json`，成功/人工显式重试/节点移除/关闭时清零）；失败时于 `recover_original` 前弹出缓存 `docker_clients[node_id]` 并按 `pid` 失效 docker 隧道，输出脱敏结构化 warning。`cluster_synchronization.py` 与 `cluster_restart.py` 保证 `restoring` 阶段重试幂等不死循环，且系统更新排空期间放行取消端点。
- **静态等待重授权账号非阻塞**：当网关账号处于 `phase='reconcile'` 静态等待重授权（`is_static_gateway_reconcile` 且 `remote_matches_static_gateway_reconcile` 核实匹配）时，`system_updates.py` 与 `cluster_synchronization.py` 放行其系统更新与节点同步流程（保持停止/不误启），不再因网关拒绝普通维护租约（503）永久卡死整机升级或节点同步。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| `RepoTags` 仅含受管 tag 与同一受信 `repo@sha256:...` | 去重后按 tag 优先逐项回收，0 残留 |
| `RepoTags` 含外来 tag 或与受管 `RepoDigests` 冲突的摘要 | 拒绝删除，保留对象并记录保留计数 |
| 具备受信 `pinned` 摘要（含经典存储已验签 `registry_digest`） | 优先 `_pull_on_node` 增量拉取并全检，回报 `strategy=registry` |
| `_pull_on_node` 遇 `_NodeRegistryPullError` 传输异常 | 失效隧道并自动降级 SSH `_load_image`，回报 `strategy=ssh_export` |
| `_pull_on_node` 遇内容/标签/归属校验失配 | 抛出 `NodeImagePreparationError` fail-closed 拦截，绝不降级 SSH |
| 无 `pinned` 摘要的离线镜像 | 直接走 SSH `_load_image`，失败记脱敏日志并进入指数退避 |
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
