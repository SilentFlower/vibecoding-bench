# 连续断流恢复的依据与已确认决定

## 需求决定

用户明确要求将本项加入现有任务统一处理。当前任务仍为一个任务，目录保持 `12-02-claude-v2-policy-readiness`。

- 采用可复用检查点、原响应优先重读、同一回执的恢复尝试串行化。
- 已执行工具沿真实 ID 和结果复用。并发请求复用同一尝试或响应。
- 原轮和替代轮均明确失败后，调用方的后续请求可再次申请恢复。
- 每次重新生成可能产生新的模型用量，按真实尝试记录。
- 原账号、主体、会话、子代理、节点和代次归属，以及未知提交和工具交付防重继续核对。

## 线上时间线

对象为德国 24 号账号。以下时间均为 UTC。

| Flower 请求 | 开始 | 结束 | 实际结果 |
| --- | --- | --- | --- |
| 2c8a0136-9209-44e8-a4ba-489243b55fe8 | 08:42:11.293 | 08:44:14.451 | live_process；收到 200，部分输出后 upstream_body 错误 |
| 5895f09a-ee21-4561-9277-42dc84610b32 | 08:44:14.478 | 08:46:19.971 | external_import；收到 200，部分输出后 upstream_body 错误 |
| 后续重复请求 | 08:46:21.965 | 08:54:24.088 | 84 次本地 409；均为账号 24，模型尝试登记为 0 |

用户提供外层请求号 `202612020850034511054858268d9d6md36b3Rr`。时间邻近的内层两次 409 已定位，精确外层映射仍待补证。

原始断流的具体触发层仍待核对。HTTP 200 和部分用量应保留为真实已提交事实。

私有证据：`.deploy/v2-runtime-performance-20261202/observe-live/recovery-used-0850-summary.json`、`requests-recovery-used-0850.json`。

## 当前实现

- 基线 a2fcb0ada59c6be6dbc17048ab47cf26c0af6bdf，已包含 11 月 30 日及 12 月 2 日的工具断流恢复改动。
- `images/account/tui_reconnect.py:206` 在替代生成提交时设置 recovered 并保存 `consumed_receipt_recoveries`。
- `images/account/tui_session.py:2438` 在同一修订再次请求时返回 `recovery_used`。
- `services/gateway/src/service/runtime_transport.rs:2189` 将其映射为公开 409 文案。
- 当前保护是原回执全局一次额度。本任务改为每次尝试单次提交，并根据前次实际终态协调后续串行恢复。

## Magpie 参考与证据边界

固定参考版本为 `yetone/magpie@9547dade6e81c2d05e5bf5d719109768efc4072f`。

- [claude_ended.go](https://github.com/yetone/magpie/blob/9547dade6e81c2d05e5bf5d719109768efc4072f/internal/gateway/claude_ended.go) 保留结束进程的原生存档和回合匹配元数据。每次分支读取自己的副本。
- [claude_subscription.go](https://github.com/yetone/magpie/blob/9547dade6e81c2d05e5bf5d719109768efc4072f/internal/gateway/claude_subscription.go#L3254) 的 branch/retryBranch 按工具 ID、前缀和原请求匹配选择恢复点。
- [故障记录 #6528](https://github.com/yetone/magpie/issues/6528) 记录了断流、进程结束、后续请求恢复以及迟到 AgentSummary 对旧历史的再次使用。
- 固定代码的结束进程存档有数量及期限限制，并存在不支持恢复的明确条件；本项目参数依据自己的现有生命周期确定。
- 连续两次断流组合尚缺 Magpie 专门实测证据。本任务以真实 CLI 和本地合成提供方单独验证该组合。

## 验收计数

原生成失败、第一次替代失败、后续恢复成功。每次真实生成独立计数；并发重复请求新增模型尝试为 0。已完成 Bash 的执行计数为 1；截断工具执行计数为 0。旧账本、重启、迟到终态及已交付可执行工具分项验证。
