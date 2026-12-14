# 只读巡检与归因

针对单条报错先报告用户受到的影响。全量巡检按下面四个方面核实。把范围固定到实际运行版本和时间，避免把上一版本的错误归到新版本。

## 主控取数

由 `agent-flower` 使用 `.trellis/spec/platform/deploy/remote-deploy.md` 规定的入口。US 主服务和 Flower2API 用 `/root/.config/flower-ops/ssh us`，new-api 渠道和转发用 `/root/.config/flower-ops/ssh new-api`。只读查看版本、启动时刻、日志和数据库摘要。远端节点缺少直连条件时使用编排端已有记录，标明证据来源。

- 在 US 以 `sqlite3 -readonly` 读取 `/srv/vibebench-v3-us/gateway/gateway.sqlite`。先查表结构。时间用带 `T`、毫秒和 `Z` 的 UTC 字符串，左闭右开。报告标注时区。单次近 35 分钟示例：

```sql
SELECT platform, admin_outcome, summary_json->>'error_stage' AS stage,
       summary_json->>'status_code' AS http, count(*) AS requests
FROM request_diagnostics
WHERE started_at >= strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-35 minutes')
  AND started_at < strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
GROUP BY 1, 2, 3, 4
ORDER BY requests DESC;
```

- 统计更新后全量时，将上下界替换为核实的启动时刻和本次固定截止。按 `request_id` 取 `request_diagnostic_attempts` 的有序尝试，先按根请求计数再分析尝试。new-api 使用只读事务，按 `logs.upstream_request_id` 对齐网关，按 `logs.request_id` 追踪同一外部请求的全部渠道及最终结果。缺上游号时保留转发层归因。
- 主控仅向子角色传必要的时间、样本短号、错误子码、计数和源码位置。原文、头值、工具实参、账号私有数据及凭据留在受控环境。禁止发真实模型请求或变更线上状态。

## 四个方面

1. **请求。** 结合 `admin_outcome`、流内终态与实际交付，分别统计模拟、搜索、重读、取消、拒绝、未完整结束、超时和 4xx/5xx。升级时检查切换窗口前后的 409、503 和后续恢复。CC 用末次尝试 `context.kernel` 区分 `cc` 和 `tui_v2`，未确定内核的单列。AGY 按原生结果、公开输出、工具回填与物理关闭分层核对。追到 `agy_tool_receipts` 的来源、阶段、`source_closed`、重读及重试。区分一次失败引起的多次冲突和多个独立故障。
2. **后台。** 对照网关及编排容器的同时间段日志和 `/srv/vibebench-v3-us/bench/db.sqlite`。查看凭据刷新、额度轮询与锁竞争、探针、节点传输和镜像任务。按 `cluster_nodes`、`account_environments`、`account_node_assignments`、`agy_node_assignments` 核对归属。历史位置以实际尝试为准。
3. **节点。** 对比当前和目标批次、节点可达性、环境代次、容器重启和 OOM 状态。按问题检查共享隧道、磁盘、内存与网络配置。核实当前部署依据再判断偏差。节点探针恢复与原会话恢复分别记录。用户自行升级后，可按新旧批次执行同样的只读对照。
4. **缓存。** 比较同模型、同会话、同账号相邻尝试，分别统计全窗口和近两小时。CC 可用尝试的 `tokens`，AGY 可按 `usage_records.record_id = request_diagnostic_attempts.attempt_id` 对齐。CC 五分钟内缓存读数归零且写入至少一万、AGY 大输入至少一万且读取为零可作为排查线索。检查首次请求、TTL、压缩、辅助请求、模型或账号变化、进程切换、停放与历史分叉。缓存读数和本地快照复用是两个指标。

## 会话历史冲突

对 `AGY_TUI_HISTORY_MISMATCH`，用网关请求号查询对应的“AGY原生拒绝事件”短码。按显式会话和账号核对前轮，单凭时间相邻容易串到其他会话。核对 `unsent_rejection`、尝试数和后续分叉结果。日志中的 `history_fork` 表示当次尝试状态。

遇到 `agy_tui_system_reminder_history_mismatch` 时，核对旧检查点的提醒摘要是否存在、当前系统词投影方式和末轮消息块类型。工具列表含搜索只说明该工具可用。确定工具执行需要派发或原生执行证据。将独立搜索、调用方 MCP 工具和历史校验分别归因。

## 交接

每项标注样本、频次、去重口径、用户是否拿到结果、后续追问和证据空缺。已确认缺陷给出触发条件与代码位置。已恢复异常保留故障阶段。预期拒绝说明可能误伤的正常用法。证据不足的因果关系归到待核实。
