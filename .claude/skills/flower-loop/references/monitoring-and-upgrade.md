# Flower Loop 四维观测标准、缓存丢失归因与 US 升级 SOP

## 一、四维全量只读观测清单（`agent-cc-find` / `agent-agy-find` 每轮必查）

两只 `*-find` 窗口严守 **0 写入、0 worker 占用、CC 与 AGY 互不越界**，每轮巡检均覆盖以下 4 个维度，并按固定三段式（预期内含边界 / 实锤 Bug / 待观察与运维暗雷）汇报 `agent-flower`：

### 维度 1：请求错误与升级窗口专项审计
- 数据源：`us` `gateway.sqlite`（`request_diagnostics` / `request_attempts`）+ `new-api` `logs` / `message_audit_requests`。
- 必查项：全部 4xx/5xx、流内报错、`incomplete`、超时（120s/240s）、策略拒答；**每次升级/重启窗口必须专项拉取该时段前后全部 409**（区分原工具轮待收口、账本未结算、防重保护与异常死锁）。

### 维度 2：后台任务与探针日志
- 数据源：`us` `gateway` 与 `orchestrator` 容器日志、SQLite 持久状态表（`account_credential_states`、`cluster_nodes`、`agy_tool_receipts`）。
- 必查项：SSH 隧道存活与重连频率、`/internal/status` 探针、OAuth 刷新、额度轮询、`api-quota-read` 锁竞争、远端节点同步状态（`cluster_nodes.preparation_json` 是否滞留 `preparing/failed`）、Docker 镜像导入/清理告警。

### 维度 3：节点日志与容器日志观测（覆盖 `us` / `main` / `de`）
- 数据源：各宿主机上的 `flower2api-node-*` 控制容器日志、各账号 `-sender` / `-cli` / `network` 容器日志、`docker ps` 重启计数与 `OOMKilled` 状态、宿主机 `dockerd` / `sshd` 日志、以及 `nsenter` 核验各容器 `net.ipv4.tcp_mtu_probing`。
- 必查项：
  - 容器异常重启（`RestartCount > 0`）、OOM、僵尸子进程或监督器 RSS 异常飙升；
  - `flower2api-node-*` 节点执行失败栈（如 `BlockingIOError`、`NotFound`、镜像导入失败）；
  - 账号容器内的协议错误、CLI 崩溃、隧道异常；
  - 升级后新建/重建容器是否全部保持 `net.ipv4.tcp_mtu_probing = 1`（特别是宿主更新器沿用固定模板起的 `gateway`/`orchestrator`）。

### 维度 4：缓存丢失识别与归因判断（Prompt Cache 审计）
- 数据源：`gateway.sqlite` 中 `cache_read_tokens`、`cache_write_tokens`、`cache_write_5m_tokens`、`cache_write_1h_tokens`、`input_tokens`（按同一 `session_hash` / `account_id` 沿时间线排序对比）、网关 `[缓存诊断]` 日志（`services/gateway/src/service/rewriter.rs`）及 `native_capture` 缓存诊断字段。
- **重点异常特征（高危信号）**：
  - 同一活跃会话在 **5 分钟内（未超 TTL）** 连续两轮请求中，`cache_read_tokens` 骤降至 0 或大幅腰斩，同时 `cache_write_tokens` 激增接近整段 `input_tokens`；
  - 工具续轮或正常多轮对话无故触发冷导入（cold import）/ 意外切号 / 强制重建会话；
  - 某版本发布后整体缓存命中率 `sum(cache_read) / sum(cache_read + cache_write + input)` 相对基线显著下滑。
- **必须明确区分「预期内正常重建」与「异常缓存丢失 Bug」**：
  - **预期内正常重建**：首轮新会话；距离上一轮超过 5 分钟（ephemeral 5m）或 1 小时（1h）TTL；客户端主动压缩/截断历史或切换模型；账号真实触发 5h/7d 额度上限或上游 429 冷却后的必要切号；系统更新停服切核后的首次冷启动。
  - **异常缓存丢失 Bug（必须实锤并移交修复）**：同账号 5 分钟内系统提示词/工具列表/MCP 声明排序抖动破坏前缀；`cache_control` 断点漂移或遗漏；并发/侧路请求污染主会话上下文；无故切号或回放/签名修复误改写无需改动的前缀；升级/重启后非必要丢弃可复用的热会话或缓存状态。

---

## 二、`us` 在线更新与升级后收口 SOP（`agent-flower` 统筹执行）

自 `v1.60.0` 起，每次 CI 签发完成（`v3-release.yml` 绿灯发布 `system-ci-<run_id>-<attempt>`）后，由 `agent-flower` 统筹完成线上升级与验收（严禁跳过任一核验步骤）：

1. **升级前快照核对**：只读核对 `us` 当前运行镜像版本、在线节点状态（`cluster_nodes`）及在途请求是否平稳。
2. **经官方更新器链路执行升级**：
   - 遵循 `deploy/flower2api/SYSTEM-UPDATES.md` 与 `services/orchestrator/system_updates.py` 既定接口（`POST /api/system-updates/check` → `GET /api/system-updates/releases` → `POST /api/system-updates/prepare` → 轮询 `GET /api/system-updates/operations/{id}` 确认准备完成 → `POST /api/system-updates/install`）；
   - 全程监听更新操作状态、远端节点同步进度（`cluster_nodes.preparation_json` 中 `main` / `de` 均推进至 `state=prepared, phase=ready` 且版本一致）与 `account_rollout`。
3. **AGY 内核修订切换核对**：若本次发布更新了 AGY 1.5.20 登记包摘要（见 `services/orchestrator/agy_kernel_release.py`），逐一核对全部活跃 AGY 账号（`acc=14 / 26 / 27`）已切至新 `adapter_revision` 摘要并正常完成。
4. **容器网络基线复核**：升级后立即检查 `us` / `main` / `de` 所有新起容器的 `net.ipv4.tcp_mtu_probing`；若宿主更新器固定模板尚未刷新导致 `gateway` / `orchestrator` 回退为 `0`，立刻经 `nsenter` 热恢复为 `1` 并提醒安排宿主更新器同协议模板刷新。
5. **立即触发升级后四维回归**：向 `agent-cc-find` 与 `agent-agy-find` 派发升级后回归巡检（特别核查升级重启窗口 409、节点同步异常与缓存命中率变化），发现新缺陷立刻拉回修复闭环。

---

## 三、24 小时周期监控闭环（`CronCreate`）

- 在 `agent-flower` 会话中通过 `CronCreate` 注册每 30 分钟错峰触发的周期任务（如 `17,47 * * * *`，刻意避开 `:00` / `:30`，且间隔远小于 Docker `gateway` 2.7 小时日志轮转窗口，确保零盲区）。
- **每次定时唤醒动作**：
  1. 检查 `ListAgents` 与 `trellis channel list`，确认 4 个对等窗口健康且无卡滞/纯读打转；
  2. 只读快扫 `us` / `main` / `de` 节点健康、容器重启/状态、最近 30 分钟核心错误计数与缓存命中率；
  3. 若发现异常、新 409 激增、缓存频繁重建、节点同步失败或距离上次全量巡检超 2 小时，立即派发 `agent-cc-find` / `agent-agy-find` 深挖定性，实锤 Bug 随即转 `agent-cc` / `agent-agy` 走完整「修复 → 反过度防御双审 → 独立验证 → 精确提交 → 发版 → 升级 → 回归」闭环；
  4. 若无新增异常，保持简短状态记录，不刷屏打扰用户。
- **运行边界提示**：`CronCreate` 定时任务为会话内内存态（当前会话保持打开即持续运行），且**每 7 天自动过期**；临近 7 天或重开会话后需重新执行一次注册。
