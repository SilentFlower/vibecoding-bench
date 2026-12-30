---
applies_to:
  - services/sender/**
  - services/gateway/src/ingress.rs
  - services/gateway/src/service/slot_lifecycle.rs
  - deploy/flower2api/system_update_bluegreen.py
  - deploy/flower2api/upgrade_system_updater.py
  - services/orchestrator/cluster_synchronization.py
  - services/orchestrator/agy_kernel.py
kind: spec
triggers: [蓝绿升级, 无感升级, 热切核, 远端滚动, v3-ingress, sender解耦]
---

# 全链路无感升级与 AGY V2 热切核契约

本规范记录四项跨模块无感演进不变量：独立发送器工作区解耦、AGY V2 双监督器热切核、远端节点预热放行与逐号滚动、以及控制面零停机蓝绿切流。机械约束已下沉至对应单测（`test_account_decoupling.py`、`agy_sender_test.rs`、`test_remote_rolling_upgrade.py`、`test_slot_lifecycle.py`、`test_bluegreen_upgrade.py`）。

## 1. `account-sender` 独立工作区与镜像摘要解耦

- `services/sender/` 为独立 Rust 工作区（含 `sender-protocol`、`account-sender` 与独立 `Cargo.lock`），`images/v3/Dockerfile` 由独立 `account-sender-build` / `verification-sender-build` 阶段编译，与网关前端 `rust-embed` 及 `services/gateway/src` 物理隔离。
- `deploy/flower2api/system_release.py` 计算 `account['content_sha256']` 仅哈希 `account` 阶段真实消费的源码、依赖清单（`images/v3/account-python-requirements.txt`、`services/orchestrator/tui_kernel_json.py`）与阶段片段；纯网关/前端/控制编排改动不得触发账号容器重建。
- 所有独立宿主执行器加载的新模块均须登记至 `deploy/flower2api/install_system_updater.py` `SOURCE_FILES` 并通过 `python -I` 隔离冷加载测试。

## 2. AGY V2 双监督器热切核

- `AgyPool` 允许当前监督器与最多 2 个排空监督器并存。`GET /internal/status` 声明 `agy_hot_switch_protocol: 1` 并汇总存活监督器指标。单个监督器失联的请求登记只能凭该监督器有序返回的完整空闲证明回收，要求接收端全部关闭、准入代次及槽位稳定。聚合状态和等待时长都不能替代证明。释放占用后，缺失的请求终态仍为未知。
- `POST /internal/agy/reload` 必须完成目标监督器 `supervisor_ready` 握手后才确认切换，禁止仅靠写入 `sender.json` 宣告成功。
- 握手失败回滚必须 CAS 还原 `sender.json` 并确认原控制器保持加载；回滚失败严禁静默吞错。`agy_kernel.catalog()` 区分明确停机（`sender_running=False`）与状态探测失败（`sender_running=None`）；`agy_kernel_selection.py` 所有收口分支共用 `_kernel_confirmed()` 校验实际 `loaded_kernel`，避免残留 `sender.json` 在下轮重入时误删待切记录。

## 3. 远端节点预热放行、热换 `node-control` 与网关租约避让

- **中央门禁唯一写入权**：`gate/` 对编排与网关只读挂载；宿主更新器在 `stage_local_rollout` 登记 `remote_nodes[node_key]`，远端节点全部收口后由编排经 `updater.sock` 的 `POST /internal/v3/system-updates/remote-node-completed` 交由宿主原子移除。
- **节点侧标准 rollout**：热换 `node-control` 前由同步器按反转后的 `ROLE_LABELS` 枚举真实三角色并写入标准 `account-rollout-{release}.json`，直接复用 `account_update_identity` 核验。
- **热换顺序与隔离**：`allow_api_streams=True` 仅豁免 API 在途流，仍严格拦截活跃 CLI/项目作业（`NodeExecutions`）、凭据交接与迁移；新 `node-control` 就绪并刷新运行中 `account-network` 的 `v3-network-guard` 后，**先持久化 `phase='rolling'` 再移除旧容器**，重入时先核对存活新容器避免误删唯一健康控制实例；热换失败仅在旧控制健康与防火墙恢复全部确认后才登记 `rolled_back`。
- **单账号滚动与日志完整性**。逐号恢复始终传递完整 `job` 并通过 `only_account_keys` 限定单号范围，禁止用裁剪副本覆盖 `current.json`。单号 `waiting` 或 `restoring_partial` 不得阻断同节点健康账号准入。
- **跨版本接管**。节点已换控制组件且处于 `rolling` 时，原任务继续处理已持租或隔离的账号。新任务只接管未隔离且归属、代次及实际角色核对一致的账号。跨批授权按环境继承真实镜像来源，代次变化后重新核对。旧日志保留到新任务写入切换意图，控制回退成功后恢复旧任务。待激活内核保留上次生效的镜像来源，全部旧发送器退出后才激活。工具回填只沿已恢复且租约已归还的账号记录核对前驱。
- **网关租约避让**：CC/AGY 选号在有健康备选时主动避让持有排他滚动租约的账号；`AccountQueue::acquire_api` 等槽期同步监听滚动租约 0ms 返回 `QueueWaitError::Draining`（不中断续轮），驱动上层 0ms 改选。

## 4. 控制面零停机蓝绿切流与底座刷新

- **内置入口代理 `/app/v3-ingress`**：作为 `control` 镜像内 `V3_ROLE=ingress` 角色运行（`compose-updates.yml` `bluegreen` profile），`:5674` 流式透传 HTTP/SSE/WS，`:5675` 暴露受双令牌保护的 `/_ingress/{status,hold,switch,abort-hold}`；`manage.py` 端口预检与 `system_update_image_records._managed_control` 同步纳入 `ingress`。
- **持久槽位路由与三阶段启动**：`gate/ingress-upstream.json`（`active_slot`/`draining_slot`/`draining_gateway_url`/`activation_epoch`）为跨重启权威路由；活跃槽重启直接进入 `Active`，非活跃槽进入零 DB 写入 `Standby`（网关经 `verify_standby_schema_plan` 核验 `state == "ready"` 且全部步骤 `completed`）。三阶段按 `Standby -> Serving -> Active` 推进；蓝组进入 `slot-drain` 后仅暂停后台轮询（`background_admission()`），不得误伤已通过前门准入的在途请求（`admission()`）。
- **跨网关防双发与槽位无关绑定**：
  - 绿组处理 AGY `sending` 回执时探测 `draining_gateway_url` 并在进程级 `ToolRegistry` 跨请求记忆该 `attempt`；蓝组 `sending -> success` 后连续多次同文重试均返回 `AgyToolReplayUnavailable`，严禁调用 `history_after` 二次物理发送。
  - 远端 CC V2 持久绑定在计算摘要前将 `orchestrator-{blue,green}` 归一化为 `orchestrator`，保证跨槽摘要与历史字节一致。
- **零迁移蓝绿切流、在线热备与前向恢复**：
  - 仅在双端镜像带 `vibebench.control-bluegreen="1"`、零 DDL 迁移、`ingress` 在线且蓝组编排无长任务时走蓝绿路径，否则自动降级既有离线迁移路径。
  - 在线 WAL 备份（`bench/db.sqlite` 已切 WAL + `busy_timeout=15000`，保留 `ClusterStore.get(wait_for_writer=False)` 0ms 覆写）写至独立 `operations/<op_id>/online-backup` 目录，`restore_snapshot` 严格拒收该目录。
  - 提交点在同一原子锁内落盘 `state['current']` 与 `release_started=True`，**先完成 `/_ingress/switch` 再将蓝组升为持久 `slot-drain`**（防止切流前崩溃落入永久 503），实证确认蓝组编排静止后才激活绿组后台循环；`release_started=True` 后严禁回滚，由 `reconcile_bluegreen_commit` 独占幂等前向恢复（`resume()` 有活跃恢复时不并发启动旧槽排空）；蓝组排空期间自动延后其 `active_accounts` 的本机账号滚动。
- **底座同协议刷新与首次接管**：`upgrade_system_updater.py` 支持 `schema_version == 2` 同协议源码/模板/`policy.json` 摘要原子刷新与 `--recover` 回滚，并提供 `--adopt-bluegreen` 一次性单槽接管（验收后清理停机旧单槽，失败回滚原路由并拉起原单槽）；离线 `switch`/`restore` 按实际拓扑拉起对应槽位，避免端口冲突。
