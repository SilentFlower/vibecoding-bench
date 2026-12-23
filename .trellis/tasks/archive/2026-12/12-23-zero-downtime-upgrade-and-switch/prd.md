# 全链路无感升级与热切核（zero-downtime-upgrade-and-switch）

## 目标

将控制面升级、远端节点同步、账号镜像判定与 AGY V2 内核切换四条链路统一改造为“双代并存排空 + 逐号滚动 + 镜像解耦”架构，使日常发版（零数据库迁移）与 AGY V2 / CC V2 内核切换对线上 **CC V1/V2** 与 **AGY V2** 流量做到近乎 0 报错、0 断流。

## 范围边界

- **纳入范围**：
  1. **构建与镜像摘要解耦**：将 `account-sender` 与共享协议拆离为独立 Rust 工作区及独立 Dockerfile 构建阶段，收紧 `account` 镜像 `content_sha256` 输入与 `Dockerfile` 阶段切片，使纯控制面/网关/前端/编排发版不触发 CC 与 AGY 账号容器重建。
  2. **AGY V2 双监督器热切核**：在 `account-sender` 的 `AgyPool` 内支持新旧监督器蓝绿并存排空，编排侧检测到支持热切协议时免排他租约与免 `sender.restart` 原子更新 `sender.json`；保留对旧发送器/旧远端节点的自动回退。
  3. **远端节点预热期兼容接单 + 逐账号滚动排空（CC V1/V2 + AGY V2）**：消除控制面升级后远端节点预热期误拦 503；支持热替换 `node-control` 并刷新 `v3-network-guard` 防火墙白名单；多账号池内逐账号“只出不进”滚动重建，并在网关候选筛选与 `RuntimeGate` 对滚动租约实现无感避让与 0ms 快速改选；CC V2 远端 `tui_kernel` 同步改为延后至旧发送器全部滚动后再激活。
  4. **控制面零停机蓝绿切流 + SQLite WAL 在线热备（方案 A）**：在 `compose` 内引入轻量常驻 `v3-ingress` 接管固定 `18080`；双库启用 WAL + `busy_timeout`；网关补齐 SIGTERM 优雅排空；新增 `standby` 预热与受控激活；零迁移升级采用在线 WAL 快照 + 有界请求暂存（≤5s）平滑切换蓝绿控制面，在途 SSE/WS 在旧蓝组自然跑完后退场；有 DB 迁移时自动走既有离线冻结快照与迁移容器路径。
- **明确不做**：
  - 不改变破坏性数据库迁移版本的离线停写迁移合同；
  - 不做 Docker 容器跨进程内存热迁移（账号镜像确需重建时，死绑单账号的超长对话若切换账号或重建容器，下一轮仍走既有冷导入/分叉恢复，但不断流、不报错）；
  - 不新增第三方反代镜像（`v3-ingress` 编译为内置轻二进制随控制镜像交付）。

## 可证伪验收标准

1. **镜像解耦**：修改 `services/gateway` 业务代码、`apps/web` 前端或 `services/orchestrator` 控制逻辑（不改账号侧文件）后，`account['content_sha256']` 保持完全不变，`account_rebuild_required` 为 `False`，升级期间本机与远端 CC/AGY 账号容器 0 重建、热进程保留。
2. **AGY V2 热切核**：在有活跃流与工具等待的发送器上切核，不申请网关排他租约、不调用 `sender.restart`；新会话/非续轮立即路由至新监督器，旧流与绑定 `previous_tool_attempt` / `previous_tool_revision` 的热续轮在旧监督器无报错跑完，旧监督器空闲且 `retirable=true` 后自动写入 `stopped.json` 退场；A→B→A 往返切核不误触发 `requires_reconciliation`。
3. **远端滚动与池级避让**：控制面升级后，处于 `prepared`/`checking`/`prefetching`/`rolling` 的远端兼容节点持续放行 CC V1/V2 与 AGY V2 请求（0 个预热期 503）；单账号进入滚动租约时，网关候选筛选直接避开该账号（含在有健康同组账号时打破粘性）且竞态命中时 0ms 快速改选，不再阻塞到超时返回 429；远端 `node-control` 热替换后刷新 `v3-network-guard` 白名单并按单号逐个滚动。
4. **控制面蓝绿切流**：零迁移升级期间，绿组在 `standby` 模式下 0 SQLite 写竞争与 0 `recover()` 副作用，完成在线 WAL 快照与 `v3-network-guard` 联合 IP 授权后经 `v3-ingress` 暂存切换（典型 <1s），在途蓝组 SSE/WS 长流 0 断流、新请求 0 报错；绿组激活前失败时零数据恢复直接回退蓝组继续服务；有迁移版本自动回退既有离线迁移路径且 `verify_database_compatibility` 合同不破坏。
5. **向后兼容与全量门禁**：保留旧发送器、旧远端节点与旧宿主底座（通过 `upgrade_system_updater.py` 一次性刷新）的平滑升级回退兼容；新增真实并发/跨进程/HTTP 回归测试全部通过，并通过写后 `ftl red-team --mode diff` 验收。
