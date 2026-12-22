---
applies_to:
  - services/orchestrator/cli_preload.py
  - services/orchestrator/cluster_synchronization.py
  - services/orchestrator/cluster_service.py
  - images/account/cli-version.sh
  - deploy/flower2api/system_update_host.py
triggers: [节点升级CLI预下载, 账号恢复故障隔离, cli-version锁清理, 节点恢复超时阶梯]
---

# 节点升级前 CLI 预下载、账号恢复故障隔离与安装锁清理

## 1. 范围与不变量边界

修改节点组件换批、CLI 安装脚本与超时配置、本机/远程账号滚动恢复或前端节点进度展示时适用。

- `bench/cli-artifacts` 严格维持扁平 `<sha256>.<mode>.0.<gid>` 命名空间，节点预下载独立落盘至 `<data_root>/cli-preload/<version>/` 并通过独立宿主机锁目录 `<data_root>/cli-preload-lock`（挂为短命容器 `/run/v3`）互斥，不改变 `.v3-cli-install.json` 回执与 `deduplicate_immutable_tree` 契约。
- `cluster_agent.py` 仅允许白名单透传 `cli_failure: {code, version}`，严禁输出原始 `npm` 日志、路径或代理凭据。

## 2. 停机前 CLI 预下载与有序超时阶梯

- **先就绪再停机**：
  - SSH 独立同步在进入 `draining`/`fencing` 之前（`cluster_synchronization.py::_preload_node_cli`）、兼容全停升级在 `block()` 之前（`system_update_prefetch.py` 传入 `include_disabled=True` 且宿主 `system_update_host.py::prefetch_nodes` 对照只读中央库核对完整受管节点集合，任一缺失或非 `prepared` 节点由 `system_updater.py` 直接中止）、本机 `prepare()`/`verify_prepared()` 以及本机滚动 `rollout_account()` 在调用 `_stop_environment()` 之前，均基于已验签目标账号镜像完成缺失受管 CLI（`2.1.293`、`DIRECT_CLI_VERSIONS` 及活跃账号生效版本）的预下载与只读无网完整性校验；无活跃 Claude 账号的节点直接跳过。候选控制镜像的直发清单探测在 `python3 -I` 下统一按固定绝对路径 `/app/tui_direct_version.py` 通过 `spec_from_file_location` 加载，兼容历史 `v1.67.4` 单版本常量对（`DIRECT_CLI_VERSION`/`DIRECT_CLI_SHA256`）及缺失该文件的更早镜像，其余异常一律 fail-closed。
  - 预下载或摘要校验失败必须中止进入停机阶段，在尚未进入 `draining` 且无未收口维护日志前保留原已验证运行发行身份供前端展示与原服务持续接单（重入 `restoring` 重试绝不回写旧 `release` 覆盖新运行发行），并暴露 `phase='prefetching_cli'`、`cli_version` 与受控原因。
- **同把安装锁硬链复用与权限/打包约束**：
  - `account_runtime._ensure_version()` 优先在 `<env>/runtime/network/cli-install.lock` 锁内调用 `cli_preload.seed_cli_from_preload()`（30s 有界非阻塞抢锁，超时报 `lock_busy`）复用 `storage_assets.cli_recovery_recipe()` 校验并原子硬链（支持残缺旧目录 `.previous-*` 原子交换回滚）；因 `cluster_agent` 运行在 `umask 077` 下，发布阶段必须对 `target_cli_root`、暂存根与每一级子目录显式 `chmod 0755` 确保 UID 1000/1001 可穿越；未命中时回退容器内 `v3-cli-version`。
  - 独立宿主更新器安装清单 `deploy/flower2api/install_system_updater.py::SOURCE_FILES` 必须包含 `orchestrator/cli_preload.py` 与 `orchestrator/tui_direct_version.py`。
- **进程组锁清理与超时阶梯**：
  - `images/account/cli-version.sh` 关闭 job control（`set +m`），使用 `flock -w 30 9 || exit 5`，全部子进程关闭 fd 9（`9>&-`），`npm install` 通过 `setsid` 运行于独立进程组并在 `TERM`/`INT`/`HUP`/`EXIT` 时向 `-$cli_npm_pid` 发 `SIGTERM` → 3s → `SIGKILL` 并回收暂存目录；固定退出码 `2` 非法版本、`3` 版本不匹配、`4` 路径不安全、`5` 锁忙、`6` `npm` 失败、`7` 回执失败。
  - 严格有序阶梯：容器单版本 `timeout --kill-after=10 150`（160s） < 节点 UDS 客户端 `prepare` `360s` < 外层 SSH `prepare` 与宿主 `/internal/v3/system-updates/environment` `380s`。

## 3. 账号恢复故障隔离、提前放行与回滚方向隔离

- **AGY 优先与逐账号隔离**：正向节点恢复先恢复不依赖外网 `npm` 的 AGY 账号，再按「未失败优先」恢复 Claude 账号；除进程关闭、`ConnectionError`、非超时 `NodeSshError` 或全停门禁失效外，单账号异常记录至 `current.json.account_failures` 后继续恢复同节点其余账号。全为 `NodeSynchronizationWait` 时继续返回等待语义，存在硬失败时保留 `phase='restoring'` 并抛出 `NodeAccountRestorePartialError`（投影 `phase='restoring_partial'` 与白名单 `failed_accounts`）。
- **恢复与租约归还分离（防永久 503）**：独立同步中单账号成功恢复落盘后即刻释放该账号独立网关租约，且仅在网关 `release` 确认后才删除 `leases`/`agy_leases` 中的证明；心跳失联退出时显式抛错绝不静默成功，且 `install()`、`_finish_restoring_job()` 与 `_rollback_control()` 写入 `completed`/`rolled_back` 终态前均通过 `_verify_leases_released_before_complete()` 强制核对两类租约无残留；崩溃或释放失败后重试仅通过 `_release_residual_lease()` 幂等补归还残留租约，不重申租约也不重建容器。
- **单账号实时准入与 V2 跨发行前驱放行**：`ClusterService.node_account_admitted()` 在全局 `UPDATE_GATE` 空闲且 `current.json` 证实该账号已完成恢复、无残留租约与失败记录时（或停机前原运行发行匹配目标且无未收口维护日志时），经 `agy_placement`、`cluster_service._prepare_remote`、`cluster_service._tui_node_predecessors`、`main._transport_install_blocked` 与 `cluster_transport.acquire` 入口即刻放行已恢复账号接单及跨发行前驱证明；兼容全停升级期间继续服从全局门禁。
- **容量等待与回滚方向隔离**：活跃 AGY 返回 `waiting_capacity`（空绑定）严禁记入 `agy_restored`，保留待重试；正向与回滚分别使用独立成功集（`restored_accounts`/`agy_restored`/`agy_cleared` vs `rollback_*`），`restore_platform_snapshot()` 每次全停容器前无条件重置 `rollback_*` 并将 `restore-source` 纳入逐账号隔离，绝不沿用旧成功集跳过已停机账号或虚报 `platform_restored`。

## 4. 必跑回归测试

- `images/account/test_tui_sender_launch.py`：真 `timeout + cli-version.sh` 终止屏蔽 `SIGTERM` 孙进程、立即 `flock -n` 释放锁、无 `.install-*` 残留及 5/6/3 退出码。
- `services/orchestrator/test_cli_preload.py`、`test_cluster_synchronization.py`、`deploy/flower2api/test_system_updater.py`：共享锁硬链复用与残缺目录替换、跨层 360s/380s 超时与白名单 `cli_failure`、预下载失败零停服、单 Claude 失败时 AGY/兄弟 Claude 即刻放行接单与单账号重试、残留租约补归还、AGY 容量等待、回滚方向隔离、全停 `block()` 前中止与本机滚动预下载；前端执行 `npm --prefix apps/web run build`。
