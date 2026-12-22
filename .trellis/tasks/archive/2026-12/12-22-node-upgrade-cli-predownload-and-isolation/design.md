## 技术方案设计：节点升级前 CLI 预下载、账号恢复故障隔离与安装超时锁清理（红队定稿版）

### 1. 现有约束与真实锚点
- **涉及模块与真实符号**：
  - 容器安装脚本：`images/account/cli-version.sh`（镜像内 `/usr/local/bin/v3-cli-version`，协议标签 `vibebench.cli-install-version="2"`，`images/v3/Dockerfile:194,273`）
  - 新增共享模块：`services/orchestrator/cli_preload.py`（自动随 `COPY orchestrator/*.py ./` 打入控制镜像并纳入 `system_release.py` 身份哈希；直接复用 `storage_assets.cli_recovery_recipe()`，不重复造回执校验器）
  - CLI 预装与运行：`services/orchestrator/account_runtime.py`（`ensure()`、`_ensure_version()`）、`services/orchestrator/tui_direct_version.py`（`DIRECT_CLI_VERSIONS`）、`services/orchestrator/storage_assets.py`（`cli_recovery_recipe()`）、`services/orchestrator/storage_maintenance.py`（`deduplicate_immutable_tree()`）
  - SSH / UDS 执行与远端错误透传：`services/orchestrator/cluster_agent_client.py`（`node_agent_request()` 超时与返回）、`services/orchestrator/cluster_agent.py`（`dispatch()` 白名单序列化）、`services/orchestrator/cluster_ssh.py`（`_execute_environment()`）
  - 节点同步状态机、租约、回滚与准入放行：`services/orchestrator/cluster_synchronization.py`（`install()`、`_finish_restoring_job()`、`_restore_accounts()`、`_restore_agy_accounts()`、`_rollback_control()`、`restore_platform_snapshot()`）、`services/orchestrator/cluster_service.py`（`_install_node()`、`_prepare_remote()`、`node_account_admitted()`）、`services/orchestrator/agy_placement.py`（`transport()`）、`services/orchestrator/main.py`（`_transport_install_blocked()`）、`services/orchestrator/cluster_transport.py`（`acquire()`）、`services/orchestrator/cluster_store.py`（`_public()`）
  - 宿主机系统更新、节点预取与本机滚动：`services/orchestrator/system_update_prefetch.py`（`prefetch()`）、`deploy/flower2api/system_update_host.py`（`prepare()`、`verify_prepared()`、`rollout_environment()`、`_environment_request()`、`resume_nodes()`）、`deploy/flower2api/system_updater.py`（`_run_rollout()`、`_apply()` 停服前检查）、`services/orchestrator/system_updates.py`（`rollout_account()`、`/internal/v3/system-updates/environment`）
  - 前端节点与更新进度：`apps/web/src/components/runtime/nodeApi.ts`、`apps/web/src/components/Nodes.vue`、`apps/web/src/api.ts`、`apps/web/src/components/SystemUpdateDialog.vue`
- **遵循的 `.trellis/spec/` 与平台硬不变量**：
  - `bench/cli-artifacts` 严格保持扁平文件名格式（`storage_assets.py:203-211`），节点级预下载独立存放于 `<data_root>/cli-preload/<version>/`，并配置独立宿主机锁目录 `<data_root>/cli-preload-lock`（mode `0700`）供短命预下载容器挂至 `/run/v3` 互斥。
  - `cluster_agent.py` 与 `cluster_agent_client.py` 严禁向外透传原始异常字符串或 `npm` 日志，只透传受控枚举与版本正则，绝不泄露代理凭据或私有路径。
  - 无新 SQLite 表、无数据库迁移、不新增破坏性镜像能力标签、不修改 `deploy/flower2api/platform-release.json`。

### 2. 方案对比（最简基准 vs 完整方案）

#### 维度 1：升级前预下载 CLI 落盘与复用机制
| 维度 | 方案 A（推荐）：节点级共享锁 `cli-preload` 预下载 + `cli_recovery_recipe` 校验 + 账号锁内原子硬链复用 | 方案 B：向旧 `network` 容器逐个 `exec` 旧版 `v3-cli-version` |
| --- | --- | --- |
| 核心思路 | 停机/隔离之前，基于目标账号镜像启动受限短命容器（`--cap-drop ALL`、`no-new-privileges`、挂 `<data_root>/cli-preload:/cli:rw` 与共享锁目录 `<data_root>/cli-preload-lock:/run/v3:rw`）每个版本每节点仅下载验证 1 次；经 `--network none` 只读容器复用 `cli_recovery_recipe` + `DIRECT_CLI_VERSIONS` 摘要核验；账号恢复时在 `<env>/runtime/network/cli-install.lock` 锁内原子硬链（支持安全移走残缺旧目录再发布）。覆盖快切、全停（`block()` 前）、已下载候选复核与本机滚动（停机前）全部入口。 | 逐账号往旧容器 `exec` 重复下载。 |
| 改动范围 | `cli_preload.py`、`account_runtime.py`、`cluster_synchronization.py`、`system_update_prefetch.py`、`system_updates.py`、`system_update_host.py`、`system_updater.py` | 无法避开旧脚本锁 bug |
| 取舍结论 | ✅ **推荐**（无活跃 Claude 账号的节点 0s 跳过；运行期仍保留 `network.exec_run` 兜底） | ❌ 触发旧脚本 fd 9 泄漏、N 倍重复下载且无法覆盖停机账号 |

#### 维度 2：账号恢复故障隔离、提前放行接单与持久化重试
| 维度 | 方案 A（推荐）：复用 `current.json` + 恢复/租约释放分离 + 单账号准入放行 + 方向隔离回滚集 | 方案 B：新增 SQLite 重试表与独立调度线程 |
| --- | --- | --- |
| 核心思路 | 不增新表/新线程。在 `current.json` 中按恢复方向隔离成功集（正向 `restored_accounts` / `agy_restored` / `agy_cleared`；回滚 `rollback_restored_accounts` / `rollback_agy_restored` / `rollback_agy_cleared`）与 `account_failures`。正向恢复顺序为 **AGY 优先 → 非失败 Claude → 历史失败 Claude**；活跃 AGY 仅在取得有效绑定并注册中继后登记成功（`waiting_capacity` 不记成功继续重试）；单账号恢复成功后立即释放其独立网关租约，并在释放确认后才清除 `leases`/`agy_leases` 中的持久租约证明（崩溃/释放失败后重试仅补归还残留租约，不重启或重申租约）；四处整节点准入入口统一复用 `node_account_admitted()` 对独立同步中已恢复账号放行接单。 | 新表 + 迁移合同 + 状态双写 |
| 取舍结论 | ✅ **推荐** | ❌ `[BLOAT]` 过度设计 |

### 3. 精确契约与数据/接口变更
- **无新表、无迁移**。
- **`images/account/cli-version.sh` 进程组、锁与退出码契约**：
  - `set +m` 禁用 job control，`flock -w "${V3_CLI_LOCK_TIMEOUT:-30}" 9 || exit 5`。
  - 全部子进程（`npm`、`claude --version`、`python3`）一律 `9>&-` 关闭锁 fd；`npm install` 以 `setsid npm install ... 9>&- </dev/null >/var/log/v3-cli-install.log 2>&1 &` 启动独立进程组（`PGID == $!`）。
  - 捕获 `TERM`/`INT`/`HUP`/`EXIT` 向 `-$cli_npm_pid` 发 `SIGTERM` → 最多等 3s → `SIGKILL` 并回收 `$cli_stage_dir` 与 `_cacache`/`_logs`。
  - 固定退出码：`2`=版本格式非法，`3`=版本核验不匹配，`4`=符号链接检查失败，`5`=锁等待超时，`6`=`npm` 安装非零退出，`7`=回执/完整性校验失败，`124`/`137`/`143`=外层 `timeout` 超时。
- **完整调用链有序超时阶梯（严格外层 > 内层）**：
  - `cli-version.sh`：`V3_CLI_LOCK_TIMEOUT=30s`，进程组优雅清理 `3s`。
  - `account_runtime.py::_ensure_version()`：`timeout --kill-after=10 150 /usr/local/bin/v3-cli-version <version>`（单版本硬上限 `160s`）。
  - `cluster_agent_client.py::node_agent_request()`：`prepare` UDS 超时由 `115s` 上调至 **`360s`**（覆盖极端无预下载兜底时双版本 `2×160s + 30s = 350s`）；`prepare-files` 保持 `None`。
  - `cluster_ssh.py::_execute_environment()`：`prepare` SSH 超时由 `120s` 上调至 **`380s`**（严格 `> 360s`，确保 UDS 先返回结构化 JSON 错误而不被 SSH 截断）。
  - `deploy/flower2api/system_update_host.py`：`/internal/v3/system-updates/environment`（`_environment_request` 与 `rollout_environment`）HTTP 超时由 `180s` 上调至 **`380s`**。
- **跨层结构化错误透传**：
  - `cluster_agent.py` 在 `operation in ('prepare', 'prepare-files')` 捕获 `CliVersionPrepareError` 时返回白名单 `'cli_failure': {'code': ..., 'version': ...}`；`cluster_ssh.py` 校验后还原为 `CliVersionPrepareError`。
  - `system_updates.py`（`action='rollout'`）捕获 `CliVersionPrepareError` 时返回 `{'environment_id': ..., 'state': 'needs_check', 'error_code': 'cli_' + error.code, 'cli_version': error.version, 'error': error.public_message()}`；`system_updater.py::_run_rollout()` 优先展示该受控错误（≤160 字符）。
- **单账号准入放行契约（`ClusterService.node_account_admitted`）**：
  - 全节点 `state == 'prepared'` 且 `release == target_release` 直接放行（既有快路径）。
  - 否则，仅当 `UPDATE_GATE.state()['phase'] == 'idle'`、节点 `preparation` 处于 `restoring` / `restoring_partial`（或 `current_release == target_release`）且 `current.json` 核验通过（`node_key`/`target_release` 匹配、`phase == 'restoring'`、非 `platform_operation`、目标账号已记入 `restored_accounts`/`agy_restored`、已不在 `leases`/`agy_leases` 与 `account_failures` 中、且如在 `tui_install_environments` 中则已落盘匹配 `tui_install_targets`）时对该单账号放行。
  - 统一接入 `agy_placement.py:transport`、`cluster_service.py:_prepare_remote`、`main.py:_transport_install_blocked` 与 `cluster_transport.py:acquire` 四处入口。
- **`current.json` 与公开投影字段扩展**：
  - `current.json` 新增：`restored_accounts`、`rollback_restored_accounts`、`rollback_agy_restored`、`rollback_agy_cleared`、`account_failures`。
  - `cluster_store._public()` 公开 `preparation` 新增可选白名单字段：`cli_version`、`failed_accounts`（≤64 条，仅含 `account_id`/`kind`/`name`/`environment_id`/`stage`/`code`/`cli_version`/`reason`）、`restored_accounts_count`、`total_accounts_count`；新增 `phase` 值 `'prefetching_cli'`、`'restoring_partial'`。
  - 前端 `Nodes.vue` 节点卡片展示 `failed_accounts` 与恢复进度；`SystemUpdateDialog.vue` 在 `su-nodes` 列表及快速换版 `background` 阶段（复用 `nodeApi.list()` 拉取实时节点状态）同步展示卡住的账号、目标 CLI 版本与原因。

### 4. 并发、超时与失败回滚路径
- **全停升级 & 已下载候选停服前预下载（`block()` 之前）**：
  - `system_update_host.py::prepare()` 与 `verify_prepared()` 均调用 `ensure_local_cli_preloaded()`：仅当本机存在活跃 Claude 账号时，从已验签候选控制镜像只读读取 `DIRECT_CLI_VERSIONS` 并预下载缺失版本至 `<data>/bench/cli-preload`，失败直接中止（零停服）。
  - `system_update_prefetch.py::prefetch()` 在每个 SSH 节点镜像预取完成后，立即检查该节点活跃 Claude 账号所需 CLI（`2.1.293` + 候选控制镜像内 `DIRECT_CLI_VERSIONS` + 账号配置版本），通过目标账号镜像短命容器预下载至 `<node_data_root>/cli-preload`（共用 `<node_data_root>/cli-preload-lock:/run/v3` 锁）；`system_updater.py` 在兼容全停路径（`not central_only`）中若检测到任一管理节点 CLI/镜像预下载失败，**在 `self.backend.block(operation)` 之前直接中止**（零停服）。
  - `cluster_synchronization.py::install()` 在 `draining` 之前同样调用 `_preload_node_cli()`（若 `prefetch_nodes` 已预下载则 0.2s 校验命中跳过；独立同步或老中央升级时就地预下载，失败零停服）。
  - `system_updates.py::rollout_account()` 在调用 `_stop_environment(row, remove=True)` 前先确认目标账号所需 CLI 已就绪或预下载至 `cli-preload`，失败时零停机返回具体版本与原因。
- **共享预下载与账号侧发布互斥（零锁竞争）**：
  - 共享预下载目录使用 `<data_root>/cli-preload-lock/cli-install.lock` 互斥；账号侧 `seed_cli_from_preload()` 获取 `<env_root>/runtime/network/cli-install.lock`（与 `cli-version.sh` 同一锁文件），锁内复用 `storage_assets.cli_recovery_recipe()` 复核目标目录与预下载源目录，经 `.install-<version>.<rand>` 暂存 + 若已有残缺 `<version>` 目录则按 `.previous-<version>.<rand>` 原子移走与失败回滚，发布后再调 `deduplicate_immutable_tree(..., canonical_root=self.data / 'cli-artifacts')`。
- **租约归还与崩溃恢复（解决 P0-1）**：
  - 账号成功恢复落盘 `restored_accounts`/`agy_restored` 后立即释放该账号独立 `ExitStack` 租约；**仅在网关 `release` 请求成功后才从 `job['leases']`/`job['agy_leases']` 删除该账号证明并保存 `current.json`**。
  - 重试时对已成功账号先检查是否存在残留租约证明：若有则仅调用幂等 `_release_residual_lease()` 向网关补归还并清除证明（不重新申请租约、不碰容器），若无则直接跳过。
- **正向与回滚方向隔离（解决 P1-5）**：
  - 正向使用 `restored_accounts`/`agy_restored`/`agy_cleared`；回滚（`preserve=False`，含 `_rollback_control` 与 `restore_platform_snapshot`）独立使用 `rollback_restored_accounts`/`rollback_agy_restored`/`rollback_agy_cleared`（绝不被正向成功集误跳过，且回滚中途中断重试仍可跳过已在回滚中恢复成功的账号）。
  - 移除 `restore_platform_snapshot()` 末尾会因首个异常中断全局的双份前置 `restore-source` 循环，统一由 `_restore_accounts(..., preserve=False)` 在逐账号异常隔离块内完成撤销与恢复；回滚任一账号失败仍抛出异常，绝不虚报 `rolled_back` / `platform_restored`。

### 5. 真实行为验证计划
1. **真实 `cli-version.sh` 超时进程组清理与锁释放**（`images/account/test_tui_sender_launch.py`）：伪 `npm` 派生捕获 `SIGTERM` 的子/孙进程，实跑 `timeout --kill-after=5 2 bash cli-version.sh <ver>`，断言退出码 `124`、进程树全灭、`flock -n` 立即可得、无 `.install-*` 残留；覆盖锁忙 `5`、`npm` 失败 `6`、版本不匹配 `3`。
2. **`cli_preload` 共享锁、完整性复核、残缺目录原子替换与 `_ensure_version` 单测**（`services/orchestrator/test_cli_preload.py`、`test_account_runtime.py`）：覆盖 `cli_recovery_recipe` 复用、摘要篡改拒绝、符号链接越界拒绝、已有残缺旧目录原子替换与失败恢复、并发抢锁互斥、命中预下载零调 `network.exec_run`、未命中携带 `150s`/`--kill-after=10` 及结构化 `CliVersionPrepareError`。
3. **跨层超时与错误透传测试**（`test_cluster_agent.py`、`test_cluster_ssh.py`）：验证 `cluster_agent_client` `prepare` 360s UDS 超时、`cluster_ssh` `prepare` 380s SSH 超时，以及 `cluster_agent` → `cluster_ssh` 白名单 `cli_failure` 还原且零泄漏。
4. **节点预下载、账号故障隔离、单账号实时接单、残留租约补归还、AGY 容量等待与回滚方向隔离测试**（`services/orchestrator/test_cluster_synchronization.py`、`test_cluster_main.py`）：
   - 预下载在 `draining`/`fencing` 前完成；失败零停机且暴露 `cli_version`/原因；
   - Claude A 失败、Claude B 正常、AGY C 正常：AGY C 优先恢复、B/C 立即释放租约并实际经 `/internal/v3/transport/{id}` 与 `cluster_transport.acquire` 正常接单，A 进 `failed_accounts`；修复后重试仅触碰 A、零打扰 B/C；
   - 模拟成功落盘后租约释放失败/进程重启，验证重试补归还残留租约且零重建容器；
   - 模拟 AGY 返回 `waiting_capacity`：验证不记入 `agy_restored`，容量恢复后仅重试该 AGY；
   - 模拟正向部分成功后触发 `restore_platform_snapshot` 原地回滚及回滚中断续跑：验证已恢复账号不会被误跳过且前置 `restore-source` 逐账号隔离。
5. **全停升级前预下载与本机滚动升级测试**（`deploy/flower2api/test_system_updater.py`、`services/orchestrator/test_system_updates.py`、`test_system_update_prefetch.py`）：覆盖 `prepare` / `verify_prepared` / `prefetch_nodes` 在 `block()` 前预下载 CLI、失败零停服中止，以及本机 `rollout_account()` 停机前预下载与结构化错误展示。
6. **前端类型检查与构建**（`npm run build` / `vue-tsc`）：核验 `nodeApi.ts`、`Nodes.vue`、`api.ts`、`SystemUpdateDialog.vue`（含快速换版 `background` 阶段节点失败账号实时展示）。
7. **写后只读红队与活规范同步**：全部测试全绿后跑 `ftl loop red-team start --mode diff`，按 `ftl-spec` 原地更新对应活规范并执行 `ftl spec lint`。
