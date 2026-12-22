# 节点升级前 CLI 预下载、账号恢复故障隔离与安装超时锁清理

## 背景与实证根因
2026-12-22 线上从 `v1.67.4` 升级至 `v1.68.0`（新增受管直发版本 Claude Code `2.1.354`）期间，德国 SSH 节点发生连锁停服事故（共导致 AGY 27 / AGY 29 合计 336 次环境准备 503，直至 19:24:57 自动重试才恢复）。核实代码后的真实根因链如下：

1. **停机后才在线下载新 CLI**：`services/orchestrator/account_runtime.py` 的直发版本预装（`DIRECT_CLI_VERSIONS`）仅在 `restoring` 阶段调用 `deliver_preparation` → `_ensure_version` 时触发，即在全节点所有 Claude 与 AGY 账号已被 `fence` 停机并切换控制容器之后才开始联网下载 `2.1.354`。
2. **串行恢复无故障隔离**：`services/orchestrator/cluster_synchronization.py` 的 `_restore_accounts()` 先串行遍历 `job['accounts']`（Claude 账号），全部成功后才在末尾调用 `_restore_agy_accounts()`。单个 Claude 账号（如 Claude 12）准备抛错即直接中止整轮恢复，连带同节点其余 Claude 账号与全部 AGY 账号（AGY 27、AGY 29）持续停服等待整节点重试。
3. **超时不匹配与 `npm` 残留占锁**：
   - `services/orchestrator/cluster_ssh.py` 中 `_execute_environment(..., 'prepare')` 的 SSH 超时为 `120s`，而远端 `account_runtime.py` 中 `_ensure_version()` 对 `v3-cli-version` 的 `timeout` 为 `180s`（`--kill-after=5`）；
   - `images/account/cli-version.sh` 通过 `exec 9>/run/v3/cli-install.lock; flock 9` 加锁，未对子进程关闭 fd 9（`9>&-`），也未对 `npm` 子进程组做完整进程组清理；当外层 SSH 120s 先断或 `timeout` 仅杀父进程时，残留 `npm`/`node` 子进程继续持有 `/run/v3/cli-install.lock`，阻塞后续重试；
   - `_ensure_version()` 仅抛出笼统的 `固定环境 CLI 版本准备失败`，且节点/更新前端页面（`Nodes.vue`、`SystemUpdateDialog.vue`）未展示具体卡住的账号与失败原因。

## 目标
彻底消除“单个账号新增 CLI 下载慢或失败 → 残留进程占锁 → 拖垮整台节点所有 Claude 与 AGY 账号停服”的升级放大效应，缩短升级停机窗口并提升故障可观测性。

## 范围边界
- **本轮做**：
  1. **升级前预下载并校验 CLI（先就绪再停机）**：
     - 在节点进入停机/隔离阶段（`draining`/`fencing`/`stopping`）之前（例如 `prefetching` 镜像预取完成后、且原环境仍正常接单期间），提前识别目标版本涉及的受管直发 CLI 版本（如 `DIRECT_CLI_VERSIONS`）及账号生效版本；
     - 在不停机前置阶段完成新版本 CLI 下载、版本核验与共享不可变产物落盘（复用既有 `cli-artifacts` 规范校验与权限约束）；预下载与校验失败时中止进入停机切换阶段，保持原组件与原账号继续接单（并在前端明确提示失败原因与重试入口），避免“先停机再发现下不动”。
     - 同步核对本机节点滚动升级路径（`deploy/flower2api/system_update_host.py` / `system_updater.py`）与 SSH 远程节点（`cluster_synchronization.py`），确保两条路径均遵循“先下载校验、再停机切换”。
  2. **账号恢复故障隔离（单账号失败不连坐整台节点）**：
     - 调整 `services/orchestrator/cluster_synchronization.py` 的 `_restore_accounts()` 与 `_restore_agy_accounts()` 恢复编排：单个 Claude 或 AGY 账号恢复失败时，记录该账号的精确失败状态与原因并**继续恢复同节点其余具备条件的 Claude 与 AGY 账号**（优先确保不依赖外网 `npm` 下载的 AGY 账号与已缓存 CLI 的 Claude 账号第一时间恢复接单）；
     - 已成功恢复的账号立即登记回执并开放网关接单，**不得**因个别失败账号而被阻断或反复重复重建；
     - 仅对失败账号保留独立的待恢复集合与后台独立重试/人工重试路径，同时守住既有租约（`_lease`/`_agy_lease`）、`fence` 代次核验、回滚保护与维护日志 `current.json` 的幂等与防重不变量。
  3. **安装超时清理与阻塞可观测性**：
     - 修复 `images/account/cli-version.sh`：`npm` 等子进程禁止继承安装锁 fd 9（如 `9>&-` 或受控子进程组包装），并在独立进程组（`setsid`/新 pgrp）内执行 `npm install`；`EXIT`/`TERM`/`INT` 钩子与外层超时退出时必须向整个安装进程组发送 `SIGTERM` → 宽限后 `SIGKILL`，确保 `npm`/`node` 及其孙进程全部退出并立刻释放 `/run/v3/cli-install.lock` 与暂存目录；
     - 对齐外层超时阶梯：`cluster_ssh.py` 的 `prepare` 超时与 `account_runtime.py` 的 `_ensure_version()` 超时建立严格有序边界（外层大于内层超时 + 清理宽限，或支持显式取消/清理信号），防止外层先断开留下孤儿安装进程；
     - 细化 `_ensure_version()` 及恢复阶段的结构化错误信息（区分安装超时、锁占用、版本校验失败、`npm` 非零退出等，附带脱敏后的具体账号标识/名称与目标 CLI 版本，严禁泄露任何凭据或代理认证信息）；
     - 同步扩展节点状态投影与前端页面（`apps/web/src/components/Nodes.vue`、`apps/web/src/components/runtime/nodeApi.ts`、`apps/web/src/components/SystemUpdateDialog.vue`），在节点卡片与系统更新进度中清晰显示当前卡住或失败的具体账号列表、所处阶段及原因。
- **本轮明确不做**：
  - 不改变现有 `v3-cli-version` 安装回执（`.v3-cli-install.json`）与 `cli-artifacts` 不可变去重安全边界；
  - 不修改截图末尾顺带提及的 `native_control` 诊断记录问题（另行独立排查）；
  - 不顺手修改 `deploy/flower2api/platform-release.json` 或触发正式发版。

## 关键代码锚点
- 节点同步与恢复编排：`services/orchestrator/cluster_synchronization.py`（`install()`、`_restore_accounts()`、`_restore_agy_accounts()`、`_finish_restoring_job()`）
- CLI 预装与超时调用：`services/orchestrator/account_runtime.py`（`DIRECT_CLI_VERSIONS` 预装段、`_ensure_version()`）、`services/orchestrator/tui_direct_version.py`
- SSH 执行超时：`services/orchestrator/cluster_ssh.py`（`_execute_environment()`）
- 容器内 CLI 安装与锁脚本：`images/account/cli-version.sh`
- 节点后台安装状态与失败持久化：`services/orchestrator/cluster_service.py`（`prepare_node()`、`_install_node()`）
- 宿主机系统更新编排：`deploy/flower2api/system_update_host.py`、`deploy/flower2api/system_updater.py`
- 前端展示：`apps/web/src/components/Nodes.vue`、`apps/web/src/components/runtime/nodeApi.ts`、`apps/web/src/components/SystemUpdateDialog.vue`

## 验收标准
1. **写前设计闸口**：因涉及节点升级状态机、故障隔离后的部分成功持久化与跨层协议，实施前须走 `ftl-design` + `ftl red-team --mode design`，明确“部分账号恢复成功、部分失败独立重试”与平台升级门禁（`UPDATE_GATE` / `system_update_host.py` / `current.json`）的终态/续跑契约。
2. **升级前预下载 CLI**：自动化测试证明新增受管 CLI 版本在 `draining`/`fencing` 之前完成下载与校验；预下载失败时零账号停机，原组件继续健康接单，且返回具体版本与失败原因。
3. **账号恢复故障隔离**：自动化测试模拟节点同时挂载 Claude 账号 A（恢复时 CLI 安装失败/超时）、Claude 账号 B（正常）与 AGY 账号 C（正常）：
   - 账号 B 与 AGY 账号 C 均在同一轮恢复成功并立即恢复网关绑定与接单，不被账号 A 阻塞；
   - 账号 A 落入独立待重试队列/状态，后续重试仅修复账号 A 且不重复干扰 B、C。
4. **安装超时进程组清理与锁释放**：真实脚本/容器回归测试模拟 `npm` 及其派生子进程挂起触发超时：
   - 超时后 `npm` 进程树全部退出（无孤儿进程残留），`/run/v3/cli-install.lock` 立即可被下一次调用立即获取，无残留临时目录；
   - `_ensure_version()` 与节点状态结构化回报具体卡住账号、目标版本及超时/失败原因，前端单测/类型检查覆盖节点页与更新弹窗展示，且不泄露任何敏感字段。
5. **收口闸口**：受影响 Python 编排单测、脚本测试、前端构建与写后只读红队（`ftl red-team --mode diff`）全部通过，并按 `ftl-spec` 同步更新对应活规范。
