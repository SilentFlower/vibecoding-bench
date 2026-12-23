# 技术方案设计：全链路无感升级与热切核（CC V1/V2 + AGY V2）

> 对应任务：`.trellis/tasks/12-23-zero-downtime-upgrade-and-switch/prd.md`
> 写前只读红队 `rt-my08wm2h-276ea2`（`codex`）发现 1 项 P0、10 项 P1、2 项 P2 `[BLOAT]`，已全部核验源码并采纳修订于本定稿。
> 实施顺序（按文件与协议依赖，零重复搬运）：**Wave 1（子系统 C：sender 解耦）→ Wave 2（子系统 D：AGY 双监督器热切核）→ Wave 3（子系统 B：远端预热放行 + 逐号滚动 + 网关租约避让）→ Wave 4（子系统 A：控制面蓝绿切流 + WAL 热备 + 底座刷新）**。

---

## 1. 现有约束与真实锚点

### 1.1 子系统 C（`account-sender` 构建与 `account` 镜像摘要解耦）
- **摘要真源**：`deploy/flower2api/system_release.py:132-168,234-245`（`component_content` + `create_release`）按源码路径哈希生成 `account['content_sha256']`，不哈希 OCI 层/标签；`services/orchestrator/runtime_names.py:10-18`（`account_rebuild_required`）在同仓库族且 `content_sha256` 不变时由 `system_updater.py:718-719` 与 `system_update_host.py:2408` 自动跳过账号容器重建。
- **构建快照与验证链路锚点**：`deploy/flower2api/manage.py:616-623,655-661`（按白名单复制源码快照）、`images/v3/Dockerfile:18-34,62-66,204,279-292`（含 `verification-backend`/`verification-account`）、`deploy/flower2api/build_cache_key.py:8-23`、`.github/actions/flower2api-build-cache/action.yml`、`deploy/flower2api/test_system_build_cache.py:92-158`、`deploy/flower2api/install_system_updater.py:30-57`（固定 `SOURCE_FILES` 独立交付清单）。
- **当前耦合实证**：`services/gateway/src/handler/router.rs:20,2879` 通过 `rust-embed` 将前端嵌入 lib 并被 `account-sender.rs` 链接；`system_release.py:140-151` 过宽哈希 `cc2api/src`/`Cargo.*`/整份 `Dockerfile`/`orchestrator/requirements.txt`/整目录 `orchestrator/agy_runtime`/含 `test_*.py` 的 `images/account` 及未打入镜像的 3 个脚本，同时漏计已打入镜像的 `tui_process.py`/`tui_capacity.py`/`tui_direct_version.py`/`agy-tui-requirements.txt`；`account-sender` 对网关侧的 11 处依赖均为极小常量或纯函数。

### 1.2 子系统 D（AGY V2 双监督器热切核）
- **现有锚点**：`services/gateway/src/service/agy_runtime.rs`（`AgyPool`/`PoolState`/`Controller`/`JobLedger`/`ensure_controller`/`start_controller`/`start_reaper`/`shutdown_idle`/`requires_reconciliation`）、`runtime_transport.rs`（`serve_sender`/`agy_operation`/`agy_tools`/`agy_cancel`/`status`）、`services/orchestrator/agy_kernel.py`（`force_switch_lease`/`activate`/`kernel_control`）、`agy_kernel_selection.py`、`agy_node.py`、`agy_node_contract.py:52`、`agy_environment.py:105-166,270-436`、`services/gateway/src/service/gemini/{continuation,driver,execute}.rs`。
- **关键不变量**：`account_isolation.py:408` 已将父目录 `runtime/sender -> /run/v3:ro`、`runtime/native -> /native:rw` 挂入发送器且每次请求重读 `sender.json`；新旧 `adapter_revision` 的 `module_root`、`/native/agy/kernels/<rev>`、`session_root=/native/agy-tui-sessions/<rev>` 完全隔离；写前失败必签 `before-send`，提前 EOF 终态对账依赖 `JobLedger.finalized`（512/300s），已就绪异常退出缺 `stopped.json` 必须触发 `requires_reconciliation`；对齐 CC V2 既有 `images/account/tui_kernel_mux.py` 子进程并存排空范式。

### 1.3 子系统 B（远端节点预热放行 + 逐号滚动 + 网关租约避让）
- **全部 8 处跨版本预热 503 拦截点**：`main_routes_environments.py:545-575,643-644`、`cluster_service.py:1319-1400,1416-1425,1435-1452,920-978`、`cluster_transport.py:195-233,339-342`、`agy_placement.py:70-106,133-157`、`runtime_transport.rs:4513-4675`（`validate_binding` 仅豁免 `local_endpoint`）。
- **远端 `node-control` 热换实证与准备窗口**：SSH `sender_socket` 直连 `account-network:8091` 不经过 `node-control`，`AccountRuntime.stop()` 保留运行中 API 容器，唯一防火墙依赖是 `v3-network-guard` 放行的 `V3_MANAGEMENT_ADDRESSES`；但**新到达的冷环境请求**仍需经 `node-control` 执行 `prepare`/`agy-prepare`（`agy_placement.py:35-41,107-121`、`cluster_service.py:1426-1433`），热换期间须复用已核验运行绑定并对确需 `prepare` 的请求做有界短等或改选。
- **门禁目录写入权限与统一来源核验**：`compose-updates.yml:11,23` 将 `${V3_UPDATE_ROOT}/gate` 以**只读**方式挂载进编排与网关，宿主更新器是 `account-rollout-{control_release}.json` 唯一写入者；节点侧现有 `system_update_rollout.py:50-65` 与 `account_update_identity.py:79-96` 已有完整标准 rollout 消费链与三角色/代次/`origin` 核验。
- **网关单账号租约与单并发满槽竞态**：`account.rs:1795-1947`、`agy_account.rs:761-1044`、`v3_scheduling.rs:892-1013` 选号不查 `RuntimeGate`；且 `account.rs:580-610` 先执行 `acquire_many_owned` 等槽位再进 `RuntimeGate`，单并发满槽时若原长流占槽且账号刚入滚动租约，会先在等槽阶段耗尽预算返 429。

### 1.4 子系统 A（控制面零停机蓝绿切流 + SQLite WAL 在线热备）
- **现有锚点**：`deploy/flower2api/{compose.yml,compose-updates.yml,system_updater.py,system_update_host.py,system_update_database.py,system_update_gate.py,upgrade_system_updater.py,install_system_updater.py,manage.py}`、`images/v3/control-entrypoint.sh`、`services/gateway/src/{main.rs,store/db.rs,service/system_update.rs,service/runtime_transport.rs,service/gemini/planning.rs,service/gemini/receipts.rs}`、`services/orchestrator/{main_cc2api.py,main_routes_projects.py,system_updates.py}`。
- **经红队实证的关键约束**：
  1. `bench/db.sqlite` 当前为 `DELETE` 日志模式（非 WAL），`gateway` 无 `SIGTERM` 优雅停机；
  2. **跨网关 AGY 同文重试双发风险**（`planning.rs:1056-1115`、`receipts.rs:276-280,636-643`）：蓝组仍在生成 `phase="sending"` 回执时，绿组内存 `registry().replays` 为空，按现有代码会误当网关崩溃调用 `history_after` 生成新 `batch_key` 双发；
  3. **远端 CC V2 持久绑定摘要含 `binding.endpoint`**（`runtime_transport.rs:2225-2264`、`tui_backend.rs:93-113`）：`V3_RUNTIME_URL` 变为 `orchestrator-{blue,green}` 会改变精确摘要与位置摘要导致存量回执失配；
  4. **既有 `health()` 与离线快照恢复契约**（`system_update_host.py:971-994,2175-2206,2548-2604,2731-2738`、`system_update_database.py:152-165,228-248`）：既有 `health()` 经 `_settled()` 要求 `blocked` + `active==0`；`_matches_completed_migrations()` 依赖已验快照；`database-snapshot` 供 `restore_snapshot()` 恢复，不可与在线备份混用目录或破坏严格清单字段；
  5. **后台调度所有权与容器重启恢复**：绿组必须在蓝组停新调度后才激活后台循环；活跃槽不能永久硬编码 `V3_STANDBY=1` 以防容器重启停在待机态；`upgrade_system_updater.py:142` 需支持 `schema_version == 2` 同协议受控刷新。

---

## 2. 方案对比（最简基准 vs 完整方案）

| 子系统 | 方案 A：最简可行基准 | 方案 B：重型/扩展方案 | 取舍结论 |
| --- | --- | --- | --- |
| **C：sender 解耦** | 独立工作区 `services/sender/`（`sender-protocol` + `account-sender` 自持 `Cargo.lock`，相对路径复用 `craftls`/`vendor`）+ 独立 Dockerfile `account-sender-build` & `verification-sender-build` 阶段 + `system_release.py` 精确阶段/文件哈希 | 单 crate feature flag；或拆出第三张独立 Docker 镜像并重写 GHCR 签名协议 | **✅ 采纳方案 A**：硬编译期与锁文件隔离，同时保持现有双镜像签名与离线包合同零破坏。 |
| **D：AGY 热切核** | `AgyPool` 维护 `active + draining(≤2)` 双监督器，沿用 `sender.json` 父目录只读挂载，新增 `POST /internal/agy/reload` 强制完成目标 `supervisor_ready` 握手后再确认切换（失败 CAS 恢复原配置） | Python 监督器内动态 `exec()` 热重载；或跨进程会话热迁库 | **✅ 采纳方案 A**：对齐 CC V2 `KernelMux` 子进程隔离，失败域独立，避免“仅写配置成功、实际启动失败”假阳性。 |
| **B：远端滚动** | 宿主更新器作为 `account-rollout-{release}.json` 唯一写入者（增补 `remote_nodes` 范围），节点侧直接生成**既有标准 rollout 格式**复用 `account_update_identity` 核验；热换 `node-control` 期间复用运行绑定 + 刷 `v3-network-guard`；网关选号避让 + 等槽期同步监听滚动租约 0ms 改选 | 新增集群版本协商表与节点专用 `node-rollout.json` 新格式 | **✅ 采纳方案 A**：消除三套重复格式（采纳 `B-04` 减法），零新表、零新挂载、守住只读门禁边界。 |
| **A：控制面蓝绿** | `control` 镜像内编译轻二进制 `/app/v3-ingress`（接管固定 `18080`，原生流式透传 + WS + 有界暂存队列）；双库 WAL + 复用 `system_update_database.py` 既有非冻结备份写入独立 `online-backup` 目录；三阶段激活（`standby → serving → active`）+ 持久 `active_slot` 恢复 + 跨网关 `sending` 回执归属守卫；有 DB 迁移自动走既有离线路径 | 引入第三方 Nginx/Caddy 镜像；或蓝绿双活并发调度 | **✅ 采纳方案 A**：零新增第三方签名镜像，复用既有备份逻辑（采纳 `A-07` 减法），彻底堵死跨网关双发、绑定漂移与误恢复。 |

---

## 3. 精确契约与数据/接口变更

> **数据库表结构与迁移声明**：**无新表、无列变更、无数据库迁移**（`bench` 维持 #6，`gateway` 维持 #32）。仅将 `bench/db.sqlite` 运行时日志模式升级为 `PRAGMA journal_mode=WAL`（不改变 `sqlite_master` 摘要），双库统一显式配置 `PRAGMA busy_timeout=15000`（保留 `ClusterStore.get(wait_for_writer=False)` 显式 0ms 覆盖）。

### 3.1 子系统 C 契约变更
- **独立工作区与构建快照**：
  - 新增 `services/sender/Cargo.toml` + `services/sender/Cargo.lock`（members：`crates/sender-protocol`、`crates/account-sender`，`[patch.crates-io]` 指向 `../gateway/craftls/rustls`、`../gateway/vendor/hyper-1.9.0`、`../gateway/vendor/reqwest-0.12.4`）。
  - `services/gateway/Cargo.toml`：`dependencies` 引入 `sender-protocol`，`dev-dependencies` 引入 `account-sender`；`deploy/flower2api/source_layout.py` 与 `deploy/flower2api/manage.py:616-623` 快照白名单同步纳入 `services/sender`（保持 gateway 路径依赖在冻结快照内可编译）。
  - `images/v3/Dockerfile`：
    - 新增 `FROM rust:1.96.0-slim-bookworm AS account-sender-build`（仅依赖 `services/sender`、`cc2api/craftls`、`cc2api/vendor`、`native-runtime/runtime-release.json`，不依赖 `frontend`/`cc2api/src`）；
    - 新增 `FROM account-sender-build AS verification-sender-build`（编译 `--features v3-verification` 供 `verification-account` 复制，保留特性隔离）；
    - `backend` 与 `verification-backend` 仅编译 `claude-code-gateway`（及 `v3-ingress`）；`compiled-artifacts` 分别从 `backend`（gateway/ingress）与 `account-sender-build`（account-sender）汇总产物。
  - `.github/actions/flower2api-build-cache/action.yml`、`deploy/flower2api/build_cache_key.py`、`deploy/flower2api/test_system_build_cache.py` 同步支持新增的 `account-sender-build` target 缓存挂载。
- **最小 Python 依赖剥离与 `SOURCE_FILES` 闭环**：
  - 新增 `images/v3/account-python-requirements.txt` 固定 `Pillow==...`；
  - 新增最小纯 JSON 校验模块 `services/orchestrator/tui_kernel_json.py`（仅含 `strict_json` 与 `MANIFEST_LIMIT`）供 `tui_kernel_update.py`/`tui_kernel_delivery.py` 使用，并**同步登记至 `deploy/flower2api/install_system_updater.py` `SOURCE_FILES`**（确保独立宿主更新器 `python -I` 可完整导入）；
  - `system_release.py:component_content('account')` 改为仅哈希 `Dockerfile` 账号相关阶段 + `services/sender` + `cc2api/craftls` + `cc2api/vendor` + 实际 `COPY` 进 `account` 阶段的精确文件（补齐 `tui_process.py`/`tui_capacity.py`/`tui_direct_version.py`/`agy-tui-requirements.txt`/`account-python-requirements.txt`/`tui_kernel_json.py` 与单一 `system-prompt-homoglyph-v1.json`，剔除 `cc2api/src`/`Cargo.*`/`orchestrator/requirements.txt`/非资源 `agy_runtime/*.py`/`images/account/**/test_*.py`/`.pytest_cache` 与未打入镜像的 3 个脚本）。

### 3.2 子系统 D 契约变更
- **`account-sender` 内部接口（纯增补、向后兼容）**：
  - `GET /internal/status` 增补只读字段：`agy_hot_switch_protocol: 1`、`selected_adapter_revision: Option<String>`、`loaded_adapter_revision: Option<String>`、`draining_controllers: usize`、`draining_active: usize`、`max_draining_controllers: 2`；`active`/`workers`/`allocated_workers`/`tool_waiting` 严格汇总 `active + draining` 全部存活监督器。
  - 新增 **`POST /internal/agy/reload`**（需同 `authenticate_sender_post` 鉴权，请求体 `{expected_adapter_revision, timeout_ms}`）：
    - 校验当前 `sender.json` 的目标修订等于 `expected_adapter_revision`，检查目标 `work_root` 无 `requires_reconciliation` 且 `draining` 容量未满（或目标已在 `draining` 中可直接提升）；
    - 将旧 `active` 迁入 `draining`（不断其活跃任务），显式完成目标监督器 `supervisor_ready` 握手（或直接提升已存活 `draining` 实例）后返回 `200 {loaded_adapter_revision, active_generation_root, draining_controllers}`；
    - 任一前置检查或 `supervisor_ready` 失败则返回明确 4xx/503 错误且保持旧 `active` 控制器不被破坏。
  - `AgyPool` 路由与状态：
    - `Controller` 新增 `adapter_revision`、`source_sha256`、`work_root`、`generation_root`；
    - `/internal/agy/generate`：带 `previous_tool_attempt=(prev_id, Some(prev_rev))` 路由至匹配 `prev_rev` 且持有 `prev_id` 的存活控制器（回退同 `prev_rev` 存活控制器），能力与预算按**目标控制器自身**的 `module_root` 与能力位校验；找不到返 `before-send`（`write_started=false`）；不带 `previous_tool_attempt` 一律走匹配当前 `sender.json` 的 `active` 控制器；
    - `/internal/agy/search`：关联搜索路由至持有 `previous_request_id` 的控制器，独立搜索走 `active`；
    - `/internal/agy/tools`：按 `previous_request_id` 遍历 `active + draining` 的 `ledger.active` 与 `ledger.finalized`，均无返 `AgyToolTurnMissing`；
    - `/internal/agy/cancel`：遍历 `active + draining` 与池级 `retired_finalized`（512 条 / 300s）。
- **编排与远端节点热切协议（含失败 CAS 恢复）**：
  - `agy_node_contract.py:52` 动作白名单不变；`kernel-read` 增补可选 `hot_switch_supported: bool`；`kernel-apply` 接受可选 `hot: bool = False`；
  - 热切执行流（在 `environment_lock` 内持 `expected_generation` + `expected_kernel` CAS）：① 查 `GET /internal/status` 确认 `agy_hot_switch_protocol == 1` 且具备切换容量；② `_probe_running` 校验已暂存内核；③ 原子写入新 `sender.json`；④ 调 `POST /internal/agy/reload` 等待真实 `supervisor_ready` 握手成功；⑤ **若第 ④ 步失败**，立即按原 `sender.json` CAS 写回并调 `reload` 确认原控制器保持 `active`，绝不清理待切记录；仅在真实就绪后返回成功并清理待切记录。旧发送器/旧远端节点自动走既有 `force_switch_lease` + `kernel-interrupt`。

### 3.3 子系统 B 契约变更
- **统一兼容记录与唯一写入权（消除 `B-02` + `B-04`）**：
  - **宿主更新器为中央门禁目录唯一写入者**：`stage_local_rollout()` 写入 `account-rollout-{control_release}.json` 时一并登记 `remote_nodes[node_key]`（含 `previous_control_release`、`previous_account_release` 及完整 `environments[env_id]` 来源：`account_id`/`kind`/`generation`/`release_id`/`image_id`/`roles`）；远端节点滚动收口后，中央编排经 `updater.sock` 报送完成回执（`POST /internal/v3/system-updates/remote-node-completed`），由宿主更新器原子移除对应 `node_key`。
  - **节点侧直接复用标准 rollout 格式**：远端节点热换 `node-control` 前，由同步器写入节点 `/data/system-update-gate/account-rollout-{target_control_release}.json`（与本机完全相同的标准 Schema，含 `origin`/`account_id`/`generation`/三角色 ID），让新 `node-control` 直接复用既有 `system_update_rollout.py` 与 `account_update_identity.py:79-96` 完整核验，不新增第三套格式。
- **8 处跨版本预热放行 + 热换期绑定复用（解决 `B-01`）**：
  - 编排 `ClusterService.node_account_admitted` 及 `_transport_install_blocked`/`existing_remote_transport`/`_adopt_remote`/`NodeTransports.acquire`/`AgyPlacement.{transport,prepared}` 统一放行 `prepared`/`checking`/`prefetching`/`prefetching_cli`/`rolling` 下匹配 `remote_nodes[node_key]` 的健康账号；
  - 网关 `validate_binding` 对远端绑定在 `remote_nodes[node_key].environments[env_id]` 精确匹配 `(environment_id, generation, release_id)` 时放行旧 `release_id`；
  - `node-control` 热换窗口内（约 2~4s）：对已运行且拥有存活 `sender_socket` 的 CC/AGY 账号直接复用已核验运行绑定，避免不必要地调用 `prepare`/`agy-prepare`；对确需新启动环境的冷请求，在节点处于 `switching_control` 阶段时执行有界短等（≤5s）等待新 `node-control` 就绪或改选其他健康账号；
  - 控制镜像新增标签 `vibebench.remote-node-rolling="1"`；新增 `ClusterService.wake_synchronization()` 立即唤醒同步。
- **网关租约避让 + 等槽期同步监听（解决 `B-03`）**：
  - `RuntimeGate` 新增 `has_exclusive_lease() -> bool`、`is_rolling_drain_owner(owner) -> bool`（覆盖 `node-migration:`/`node-sync:`/`maintenance:node-sync:`/`maintenance:system-update:`）以及 `rolling_drain_notify()`（`tokio::sync::watch` / `Notify`）；
  - CC（`account.rs`）与 AGY（`agy_account.rs`）候选筛选在存在健康替代号时剔除持有排他租约的账号（含打破粘性；不阻断已绑定 `ToolTurn`/`forced_owner` 的热续轮）；
  - `AccountQueue::acquire`（`account.rs:580-610`）在 `acquire_many_owned` 等槽期间通过 `tokio::select!` 同步监听滚动租约变更（对 `tui == Some(true)` 续轮不中断），拿到槽位后再复核 `RuntimeGate`，命中滚动租约统一返回独立错误 **`QueueWaitError::Draining`**（与普通 `Timeout` 区分），驱动 `dispatch.rs`（CC V1/V2）与 `gemini/execute.rs`（AGY V2）0ms 将 `account.id` 加入 `exclude_ids` 改选健康同组账号；`router.rs:1141-1152` `claim` 路径同步补齐 AGY 活跃回执保护。

### 3.4 子系统 A 契约变更
- **内置轻二进制 `/app/v3-ingress`**（`services/gateway/src/bin/v3-ingress.rs`，`images/v3/control-entrypoint.sh` 新增 `V3_ROLE=ingress` 分支）：
  - `:5674`（映射宿主机 `18080`）：原生 `hyper 1.9` + `tokio` 零缓冲流式代理，原样透传 `Host`/`Origin`/`Cookie`/`Last-Event-ID`/`X-V3-Event-Stream-Id`，无小体截断，完整支持长 SSE 与 HTTP/1.1 WebSocket Upgrade，沿用相同 TCP sysctls；
  - `:5675`（仅网桥内可达，Bearer `V3_INTERNAL_TOKEN` + `X-V3-Update-Token`）：`GET /_ingress/status`（按上游分桶汇报 HTTP/SSE/WS 活跃连接数）、`POST /_ingress/hold {hold_timeout_ms: 5000}`、`POST /_ingress/switch {upstream}`、`POST /_ingress/abort-hold`。
- **持久活跃槽位与三阶段启动（解决 `A-05` + `A-06`）**：
  - 宿主更新器维护只读挂载文件 `/run/v3-updates/gate/ingress-upstream.json`：
    ```json
    {
      "schema_version": 1,
      "active_slot": "blue",
      "active_gateway_url": "http://gateway-blue:5674",
      "draining_slot": null,
      "draining_gateway_url": null,
      "activation_epoch": 12
    }
    ```
  - 槽位容器（`gateway-{blue,green}` / `orchestrator-{blue,green}`，标签 `vibebench.slot=blue|green`）启动时读取 `ingress-upstream.json`：
    - 若 `active_slot == MY_SLOT`：直接按全功能 `active` 模式启动（容器崩溃或宿主机重启后自动恢复，不会卡在待机态）；
    - 若 `active_slot != MY_SLOT`：进入 **`standby`** 模式（仅只读预热校验，0 SQLite 写、0 后台任务、0 `reconcile`/`recover`）；
    - 经 `POST /internal/standby/activate-serving` 进入 **`serving`** 阶段（允许承接代理请求、执行幂等默认初始化，**仍不启动后台循环与 `recover()`**）；
    - 切流完成后经 `POST /internal/standby/activate-background` 进入 **`active`** 阶段（仅在蓝组确认停新调度后接管后台调度所有权）。
  - `gateway` 补齐 `SIGTERM` 优雅停机（停 accept、等 `TrackedBody` 与 WS 隧道排空后刷盘 `DiagnosticsStore` 退出）；`GET /admin/runtime/system-update/status` 增补分桶字段：`sse_active`、`ws_active`、`active_accounts: [account_id, ...]`；`slot-drain` 携带与 `hold` 配套的自愈租期 `drain_hold_ms`（4000ms < `hold_timeout_ms` 5000ms），切流确认后转为持久排空态。
- **跨网关 AGY `sending` 回执防双发守卫（解决 P0 `A-01`）**：
  - 绿组在处理 `planning.rs:1056-1115` 的 `text_history_replay`（以及工具续轮 `sending` 认领路径）时：若 DB 读到 `receipt.phase == "sending"` 且本进程 `registry().replays` 为空，先检查 `ingress-upstream.json` 中 `draining_gateway_url` 是否非空；
  - 若存在存活排空中的蓝组网关：绿组调用蓝组只读端点 `GET {draining_gateway_url}/admin/runtime/system-update/live-replay?key=<receipt.key>`（携带内部 token）：
    - 若蓝组证实该 `key` 仍在活跃执行（`state == "active"` 或 `"closing"`）：绿组**禁止**调用 `key.history_after(&previous.attempt)` 创建后继键，而是沿蓝组 `GET .../live-replay/stream?key=...` 或等待蓝组终态落库（在请求 `deadline` 内），确保同一请求物理发送次数严格为 1；
    - 仅当蓝组明确已退出（`draining_gateway_url == null`）或蓝组返回 `state == "absent"` 且重读 DB 已不再是原活态时，才允许走既有重启恢复路径！
- **远端 CC V2 持久绑定槽位无关归一化（解决 `A-02`）**：
  - `services/gateway/src/service/runtime_transport.rs:2225-2265`（`tui_binding_key` / `tui_sender_key`）：对 `/cluster-transports/v2/...` 远端中继 URL，在参与摘要计算前将槽位主机名 `orchestrator-{blue,green}` 归一化为规范稳定主机名 `orchestrator`（与历史 `http://orchestrator:8000/cluster-transports/v2/...` 摘要 **100% 字节一致**），保留部署、节点、环境、分配修订、代次与发行全部核验，实际网络拨号继续使用当前槽位 `V3_RUNTIME_URL`。
- **独立槽位健康验收、在线备份隔离与底座同协议刷新（解决 `A-03` + `A-04` + `A-06` + `A-07`）**：
  - 新增 `HostDeployment.verify_slot_health(slot, operation, selected)`：直接通过容器网桥 IP 核验镜像、静态身份/schema SHA256、迁移台账与绿组 `serving` 就绪，不调用离线 `_settled()` / `drained()`；
  - 复用 `system_update_database.py:228-248,294-304` 既有非冻结 `Connection.backup()` 实现，但在线备份落盘至独立目录 **`operations/<op_id>/online-backup`**（不碰 `database-snapshot`、不改 `manifest.json` 合同）；`restore_snapshot()` 严格仅接受 `database-snapshot` 冻结快照；
  - `upgrade_system_updater.py` 支持 `schema_version == 2` 同协议源码/模板（含 `compose.yml`/`compose-updates.yml` 与 `policy.json` 摘要）原子刷新与 `--recover` 回滚；`manage.py:203-210` 端口校验同步豁免 `vibebench.role == 'ingress'`；`system_update_image_records.py:_managed_control()` 纳入 `ingress` 保护镜像。

---

## 4. 并发、超时与失败回滚路径

### 4.1 子系统 D 并发与回滚
- `PoolState` 采用 `retiring_work_roots: HashSet<PathBuf>` 替代全局 `retiring: bool`，停旧不阻启新；
- 往返切核 `A → B → A`：若 A 仍在 `draining` 且 `!closed`，`reload` 直接将 A 提升回 `active`；若 A 正在 `retiring`，仅等待 A 的 `work_root` 写完 `stopped.json` 再扫描；`requires_reconciliation(root, live_gen_roots)` 跳过存活控制器目录，对崩溃遗留目录严格拦截；
- `draining.len() <= 2` 限容防 OOM；`start_reaper` 对 `draining` 控制器忽略 RSS 阈值，满足 `idle() && status.retirable == true` 立即优雅退场写 `stopped.json` 并将未过期 `ledger.finalized` 并入池级 `retired_finalized`（512/300s）；`shutdown_idle` 遍历停止 `active` + 全部 `draining` 空闲控制器；
- `reload` 失败时由 `agy_kernel.py:activate()` 立即 CAS 写回原 `sender.json` 并确认原控制器保持 `active`，不清除待切记录。

### 4.2 子系统 B 并发与回滚
- 网关单并发满槽 + 滚动租约竞态：`AccountQueue::acquire` 通过 `tokio::select!` 监听滚动租约并返 `QueueWaitError::Draining`，0ms 改选健康同组账号；全池无健康替代时按既有语义 fail-closed；
- 远端 `node-control` 热换：先排空 CLI/PTY/verifier/migration（不断 API 容器），热换期间复用已核验运行绑定、冷请求短等或改选；新 `node-control` 失败立即恢复旧容器并还原 `v3-network-guard` 白名单；
- 单账号滚动：跳过忙碌号标 `waiting` 轮询重试（超 180s 宽限走单号排空），单号失败记录 `account_failures` 并释放单号租约，绝不波及同节点其他账号；所有旧 sender 滚动完成后再 `_apply_tui_kernel` 并经 `updater.sock` 报送完成回执。

### 4.3 子系统 A 蓝绿切流时序、超时与回滚
- **严格分流前置检查（切前只读，零副作用）**：
  - 仅当 ① 新旧控制镜像均带 `vibebench.control-bluegreen="1"`；② 签名迁移计划与当前实时库台账比对证实零 DDL 迁移；③ `ingress` 在线；④ 蓝组 `orchestrator` 无活跃 CLI/project/migration/login 长任务 → 进入**路径 1（零迁移蓝绿）**；否则自动走**路径 2（既有离线冻结快照 + 迁移容器路径）**，完整保留 `verify_database_compatibility` 契约。
- **路径 1 精确时序与各阶段失败处置**：
  1. **在线 WAL 备份（蓝组 100% 在线）**：复用 `system_update_database.py` 非冻结分支备份双库至 `operations/<op_id>/online-backup` 并复核迁移台账一致（若台账漂移则无缝转入路径 2）。失败 → 中止 `failed`，蓝组零影响。
  2. **绿组 `standby` 预热 + 防火墙并集授权 + 静态核验（蓝组 100% 在线）**：启动绿组双容器，轮询 `/internal/standby/ready`，静态核验镜像与只读 `metadata()` 身份，对运行中本机 `account-network` 以 `{bridge_gw} ∪ blue_ips ∪ green_ips` 原子执行 `v3-network-guard`。任一步失败 → 销毁绿组、收敛回蓝组 IP，蓝组零中断、零恢复。
  3. **有界暂存热切（典型 200~800ms，上限 5s）**：
     - 调 `v3-ingress` `POST /_ingress/hold {hold_timeout_ms: 5000}`（既有蓝组 SSE/WS 持续流动）；
     - 调蓝组 `slot-drain {drain_hold_ms: 4000}`（短租期，防更新器崩溃时暂存超时放回不可用蓝组）；
     - 调绿组 `POST /internal/standby/activate-serving`（仅开放接单，不启动后台循环）+ `verify_slot_health`；
     - **切前任一步失败**：立即销毁绿组（零后台副作用）→ 调蓝组 `slot-resume` 确认恢复 → 调 `v3-ingress` `POST /_ingress/abort-hold` 无缝放回蓝组；
     - **校验通过**：先持久化 `release_started=True` + 原子写 `gate/ingress-upstream.json`（`active_slot="green"`, `draining_slot="blue"`, `draining_gateway_url="http://<blue_ip>:5674"`）+ 通知蓝组 `slot-drain` 转持久排空，再调 `v3-ingress` `POST /_ingress/switch` 唤醒全部暂存请求切流绿组！
  4. **后台所有权交接与蓝组自然排空**：
     - 确认蓝组 `orchestrator` 新调度完全静止后，调绿组 `POST /internal/standby/activate-background` 正式接管后台循环，立即宣告 `succeeded` 并唤醒远端同步；
     - 后台观测蓝组 `sse_active`、`ws_active` 与 `active_accounts`：本机/远端滚动期间自动延后蓝组仍活跃的 `active_accounts`，避免绿组对蓝组在途账号认领排他租约；
     - 当蓝组连接归零后立即 `SIGTERM` 优雅退出蓝组双容器、清除 `ingress-upstream.json` 的 `draining_slot`/`draining_gateway_url`（开放后续重启恢复）、并将 `v3-network-guard` 收敛为 `{bridge_gw} ∪ green_ips`。若超长连接超过宽限上限 `BLUE_DRAIN_GRACE_SECONDS = 300s`，作为受控降级优雅 `SIGTERM` 退场防长期双占资源。
     - `release_started=True` 后发生任何异常严格遵守既有不变量：绝不回滚或恢复快照，标 `reconcile` 对账。

---

## 5. 真实行为验证计划

1. **Wave 1（子系统 C）**：
   - `cargo test --manifest-path services/sender/Cargo.toml` 与 `cargo test --manifest-path services/gateway/Cargo.toml` 全量编译测试；
   - 新增 `deploy/flower2api/test_account_decoupling.py` + 更新 `test_source_layout.py` / `test_system_build_cache.py` / `test_system_updater.py`：实测纯网关/前端/控制编排/非 Pillow 依赖/控制 Dockerfile 修改保持 `account['content_sha256']` 严格不变；账号侧真实文件修改必变；守卫测试 1:1 校验 `Dockerfile` `account` 阶段 `COPY` 与 `component_content('account')`；测试独立 `SOURCE_FILES` 目录 `python -I` 可完整导入新模块（含 `tui_kernel_json.py`）且 `manage.py` 快照与 `verification-account` 链路完整。
2. **Wave 2（子系统 D）**：
   - Rust 多子进程真实测试：两代 stub 监督器并行，实测 `POST /internal/agy/reload` 真正等待 `supervisor_ready` 握手，目标目录缺 `stopped.json` 或满容时拒绝且保留旧控制器；热切后新会话走新监督器、旧流/热续轮/关联 search/`tools`/`cancel`（含退休后 `retired_finalized`）全精确路由至旧监督器；旧监督器 `idle && retirable` 自动退场写 `stopped.json`；A→B→A 切回直接提升存活 `draining`；旧监督器崩溃不影响新监督器；
   - Python 回归测试（`test_agy_kernel_selection.py`）：`agy_hot_switch_protocol=1` 忙碌账号 0 租约、0 `sender.restart` 热切；`reload` 失败时 CAS 还原 `sender.json` 且保留待切记录；旧发送器/旧远端节点退回 `force_switch_lease`。
3. **Wave 3（子系统 B）**：
   - Rust 网关并发实测：单并发满槽账号在等槽期间进入滚动租约时，`AccountQueue::acquire` 0ms 返回 `QueueWaitError::Draining` 并改选健康同组账号（CC V1/V2 与 AGY V2 均 0 个 429）；在途 CC V2 与 AGY V2 工具续轮在 `draining` 期顺利排空；`validate_binding` 对 `remote_nodes` 白名单精确放行/拒绝；
   - Python 回归测试（`test_cluster_synchronization.py`、`test_cluster_service.py`）：预热期跨版本 CC/AGY 0 503；`node-control` 热换不中断运行中账号、刷新 `v3-network-guard`、热换窗内复用已核验运行绑定并对冷请求短等/改选；节点侧标准 rollout 格式通过 `account_update_identity` 核验，完成后经 `updater.sock` 交由宿主更新器清理；`account_rebuild_required=False` 0 账号重建；需重建时逐号滚动并延后 `_apply_tui_kernel`。
4. **Wave 4（子系统 A）**：
   - Rust `v3-ingress` 真实 loopback 测试：长 SSE & WS 跨 `hold → switch` 不断流、暂存新请求 0 个 503、`hold_timeout` 先恢复蓝组再释放防死锁、原样透传 `Host`/`Origin`/`Last-Event-ID` 与 16 MiB+ 载荷；
   - **Rust 双网关共享 SQLite 真实并发测试（针对 P0 `A-01`）**：蓝组正在生成显式会话纯文追问（`phase="sending"`），客户端向绿组重发相同历史，实测绿组识别 `draining_gateway_url` 校验蓝组活跃态，**断言物理派发次数严格为 1**；蓝组退出清空 `draining_gateway_url` 后正常走崩溃恢复；
   - **Rust 跨槽远端 CC V2 绑定测试（针对 `A-02`）**：`V3_RUNTIME_URL` 从 `orchestrator-blue` 切 `orchestrator-green` 后，`tui_binding_key` / `tui_sender_key` 与历史 `orchestrator` 字节一致，热续与停放恢复全部通过；
   - Rust `gateway` `standby → serving → active` 三阶段与 `SIGTERM` 优雅停机测试，及活跃槽容器重启后凭 `ingress-upstream.json` 自动恢复 `active` 测试；
   - Python `orchestrator` + `system_updater` + `system_update_host` + `upgrade_system_updater` 回归测试：WAL 双库在线备份落独立 `online-backup` 目录、绿组 `serving` 校验失败零后台副作用直接回退蓝组、有 DB 迁移转离线路径、`release_started=True` 后绝不回滚、蓝组活跃账号延后滚动、`upgrade_system_updater.py` schema 2 同协议刷新与 `--recover` 回滚。
5. **写后门禁与上线核验**：
   - 全量改造完成后必须执行写后 **`ftl red-team --mode diff`**（最多 2 轮收敛至 `PASS`）并按 `ftl-spec` 原地更新相关活规范；
   - `[上线后验证]`：老宿主通过 `upgrade_system_updater.py` 完成一次性底座刷新（仅此一次 ~1~2s 端口交接），随后以新版本做真实压测验证零迁移升级 0 报错/0 断流及 AGY V2 忙碌态 0 中断切核。
