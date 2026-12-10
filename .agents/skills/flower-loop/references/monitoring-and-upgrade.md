# Flower Loop 四维观测标准、缓存丢失归因与 US 升级 SOP

## 一、四维全量只读观测清单（`agent-cc-find` / `agent-agy-find` 每轮必查）

具名巡检子 Agent（`Agent(subagent_type="agent-cc-find")` 与 `Agent(subagent_type="agent-agy-find")`，问题量大时可按维度或子域横向拉起多个分片实例并行）在工具层与纪律层均严守 **0 写入、0 worker 占用、CC 与 AGY 互不越界**，每轮覆盖以下 4 个维度，并按固定三段式（预期内含边界 / 实锤 Bug / 待观察与运维暗雷）直接回报主控 `agent-flower`：

### 维度 1：请求错误与升级窗口专项审计
- 数据源：`us` `/srv/vibebench-v3-us/gateway/gateway.sqlite`（`request_diagnostics`、`request_diagnostic_attempts`、`rejected-request-ingress`）+ `new-api` 渠道日志。
  - **SQL 时间窗口注意**：`started_at` 存储为 ISO-8601 UTC 字符串（含 `T` 与 `Z`），过滤最近 N 分钟必须用 `strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-35 minutes')`（不可用带空格的 `datetime('now', ...)`，否则字符串比较会漏判或错判）。
- 必查项：全部 4xx/5xx、流内报错、`incomplete`、超时（120s/240s）、策略拒答；**每次升级/重启窗口必须专项拉取该时段前后全部 409 与 503**（重点核查 `account_selection` 409、`tool_continuation` 503、`agy_runtime` 503、`first_output_timeout` 与 `agy_tool_receipts` 中 `orphaned`/`source_closed=0` 滞留）。

### 维度 2：后台任务与探针日志
- 数据源：`us` `flower2api-us-gateway-1` 与 `flower2api-us-orchestrator-1` 容器日志、`/srv/vibebench-v3-us/bench/db.sqlite`（`cluster_nodes`、`account_environments`、`account_node_assignments`、`agy_node_assignments`）、`gateway.sqlite`（`account_credential_states`、`agy_tool_receipts`）。
- 必查项：SSH 隧道存活与重连频率、`/internal/status` 探针、OAuth 刷新、额度轮询、`api-quota-read` 锁竞争、远端节点同步状态（`cluster_nodes.preparation_json` 是否滞留 `preparing/failed/needs_check`）、Docker 镜像导入/清理告警。

### 维度 3：节点日志与容器日志观测（覆盖 `us` / `main` / `de`）
- 数据源：各宿主机上的 `flower2api-node-*` 控制容器日志、各账号 `-sender` / `-cli` / `network` 容器日志、`docker ps` 重启计数与 `OOMKilled` 状态、宿主机 `dockerd` / `sshd` 日志、以及 `nsenter` 核验宿主机与全部运行中容器的 `net.ipv4.tcp_mtu_probing`。
- 必查项：
  - 容器异常重启（`RestartCount > 0`）、OOM、僵尸子进程或监督器 RSS 异常飙升；
  - `flower2api-node-*` 节点执行失败栈（如 `BlockingIOError`、`NotFound`、`restart-preserved` 幂等错误、镜像导入失败）；
  - 账号容器内的协议错误、CLI 崩溃、隧道异常；
  - 升级后新建/重建容器是否全部保持 `net.ipv4.tcp_mtu_probing = 1`（特别是宿主更新器沿用固定模板起的 `gateway`/`orchestrator`）。

### 维度 4：缓存丢失识别与归因判断（Prompt Cache 审计）
- 数据源：`gateway.sqlite` 中 `usage_records`（`record_id`、`account_id`、`started_at`、`model`、`input_tokens`、`cache_read_tokens`、`cache_write_tokens`、`cache_write_5m_tokens`、`cache_write_1h_tokens`）关联 `request_diagnostic_attempts`（`conversation_id`、`worker_id`、`progress_prompt_applied`、`tools_count`、`environment_generation`）及网关 `[缓存诊断]` 日志。
- **重点异常特征（高危信号）**：
  - **CC**：同一活跃会话 5 分钟内 `cache_read_tokens` 骤降至 0 或大幅腰斩，同时 `cache_write_tokens >= 10000` 接近整段上下文；
  - **AGY**：大输入（`input_tokens >= 10000`）出现 `cache_read_tokens = 0`，需按全天与近 2 小时双窗口全量归因；
  - 某版本发布后整体缓存命中率显著低于基线。
- **必须明确区分「预期内正常重建」与「异常缓存丢失 / 高损耗缺陷」**：
  - **预期内正常重建**：首轮新会话；距离上一轮超过 5 分钟（ephemeral 5m）或 1 小时（1h）TTL；客户端主动 `/compact`、microcompact、截断历史或切换模型/档位；AGY 辅助轮主动隔离（`away_summary` / `suggestion` / 无工具侧路）；原厂 `880K` 自动压缩；并行子代理首轮；账号真实触发 5h/7d 额度上限或上游 429 冷却后的必要切号；系统更新切代后的首次冷启动。
  - **异常缓存丢失 / 高损耗缺陷（必须实锤并评估修复）**：同账号 5 分钟内系统提示词/工具列表排序抖动破坏前缀；`cache_control` 断点漂移或遗漏；并发/侧路请求污染主会话；无故切号或回放误改前缀；`parked_tool` 清工位导致热会话冷导入与原厂压缩态丢失；无前置报错的异常 `history_fork` 重建。

---

## 二、`us` 在线更新与升级后收口 SOP（`agent-flower` 统筹执行）

每次 CI 签发完成（`v3-release.yml` 绿灯发布 `system-ci-<run_id>-<attempt>`）后，由主控 `agent-flower` 统筹完成线上升级与验收（严禁跳过任一核验步骤）：

1. **升级前快照核对**：只读核对 `us` 当前运行版本、`cluster_nodes`（确认无远端节点长任务占住 `UPDATE_GATE` 导致 `draining` 超 `FAST_CUTOVER_SETTLE_SECONDS = 30`；若存在旧版节点重试循环，应避开其活跃期并切入其空闲冷却窗提交 `/install`）及在途请求状态。
2. **经官方更新器链路执行升级**：
   - 遵循 `deploy/flower2api/SYSTEM-UPDATES.md` 与宿主独立更新器 Unix Socket `/opt/vibebench-v3-us/updates/socket/updater.sock`（携带 `/opt/vibebench-v3-us/updates/socket/token`）：`POST /check` → `GET /releases` → `POST /prepare` → 轮询 `GET /operations/{id}` 确认准备完成 → `POST /install`（携带最新 `expected_revision` 与 `prepared_operation_id`）；
   - 全程监听阶段推进（`preparing → draining → switching → snapshotting → migrating → verifying → committing → cleaning → succeeded`），随后核验 `cluster_nodes` 中 `main` / `de` 均自动推进至 `state=prepared, phase=ready` 且 `current_release == target_release`。
3. **AGY 内核修订切换核对**：若本次发布更新了 AGY 1.5.20 登记包摘要（`services/orchestrator/agy_kernel_release.py`），逐一核对活跃 AGY 账号（`14 / 26 / 27`）已切至新 `adapter_revision` 摘要并正常响应。
4. **容器网络基线复核（必做）**：升级完成后立即检查 `us` / `main` / `de` 全部运行中容器的 `net.ipv4.tcp_mtu_probing`；若宿主更新器固定 compose 模板尚未刷新导致 `flower2api-us-gateway-1` / `flower2api-us-orchestrator-1` 回退为 `0`，立刻经 `nsenter -t <PID> -n sysctl -w net.ipv4.tcp_mtu_probing=1` 热恢复为 `1`。
5. **立即触发升级后四维回归**：并行拉起 `Agent(subagent_type="agent-cc-find")` 与 `Agent(subagent_type="agent-agy-find")` 执行升级后回归巡检（重点核查升级重启窗口 409/503 是否自愈、节点同步是否全部 `ready`、缓存命中率是否平稳），发现新缺陷立刻闭环派修。

---

## 三、24 小时周期监控闭环（`CronCreate`）

- 在 `agent-flower` 会话中通过 `CronCreate` 注册每 30 分钟错峰触发的周期任务（如 `17,47 * * * *`，刻意避开 `:00` / `:30`，且间隔远小于 Docker `gateway` 2.7 小时日志轮转窗口，确保零盲区）。
- 推荐周期任务指令：
  > 执行 Flower Loop v2 周期监控巡检（遵循 `.claude/skills/flower-loop/references/monitoring-and-upgrade.md`）：
  > 1. 调用 `ListAgents`、`trellis channel list` 与 `git diff --stat`，核查运行中具名子 Agent（`agent-cc` / `agent-agy` / `agent-cc-find` / `agent-agy-find`）与 Codex worker 配额，若运行超 15 分钟无落盘则发 `SendMessage` 催促收口；
  > 2. 只读快扫 `us` / `main` / `de` 节点同步状态（`cluster_nodes`）、容器运行状态/重启次数/OOM 与 `tcp_mtu_probing`，以及最近 35 分钟（ISO UTC 时间窗）`gateway.sqlite` 错误（含 409/503）、高 `cache_write_tokens` / 大上下文 `cache_read_tokens=0` 与核心错误日志；
  > 3. 若发现新异常、节点失步、容器异常或缓存频繁丢失：按问题量弹性拉起 1～N 个 `agent-cc-find` / `agent-agy-find` 深挖定性，实锤代码 Bug 随即按零交集文件锁横向派发 1～N 个 `agent-cc` / `agent-agy` 修复（小～中修 2 层直出，大重构按需调 Codex），主控完成二审、精确提交、发版与 `us` 升级闭环；若整体平稳且无新发现，简明汇报平稳摘要即可。
- **运行边界提示**：`CronCreate` 定时任务为会话内内存态（当前会话保持打开即持续运行），且**每 7 天自动过期**；服务重启或重开会话后需用 `CronList` 核查并在缺失时重新注册。
