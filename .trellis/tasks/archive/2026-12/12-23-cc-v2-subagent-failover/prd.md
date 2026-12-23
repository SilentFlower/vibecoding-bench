# cc-v2-subagent-failover

## Goal

消除 CC V2（`tui_v2`）中官方 Claude Code 子代理（携带 `x-claude-code-agent-id`）在原归属账号因 5h/7d 限额耗尽、429 限流、容量满载或发送器不可用而无法承接时，仍被网关 `agent_account`（1 小时 `#A` 后台子代理回执或原会话活动轮）强行锁死在不可用账号上持续返回 `503 Service temporarily unavailable` 的线上缺陷；使其在原账号健康时继续优先复用原账号热缓存，原账号不可用时自动切到同令牌授权池内健康备用账号执行（含首轮无工具结果、多轮工具回填及切号后后续多轮续接），同时不削弱现有反伪造、凭证交接保护及进度摘要/WebSearch 绑定边界。

## Scope & Non-Goals

- **纳入范围**：
  - 仅在网关调度层（`services/gateway/src/service/gateway/dispatch.rs`）为可安全独立运行的官方 Claude Code 子代理放开跨号容灾切号（首轮 `claude_code` 格式或带完整已校验工具历史的续轮），覆盖选号失败（503/429/准入受限）、发送器不可用、`TuiSubagentCapacity`、准入/调度冲突及非原工具续轮上游 429；
  - 解决切号后第 2 轮工具回填因旧账号残留 1 小时 `#A` 回执触发 `400 V2 子代理和工具结果的原账号不符`，以及主会话切号窗口内双活歧义误报 `503 V2 子代理的原会话账号归属有歧义`、原账号被移出白名单误报 400 的问题；
  - 补充网关真实入口回归测试，验证切号正向、切号后第 2 轮工具续接、单账号池不误转 429 及负向安全边界。
- **明确不做**：
  - 不修改 `images/account/tui_session.py` / `tui_source.py` / `tui_sender.rs` 协议，不新增数据库表、字段或迁移；
  - 不放开 `native_summary`（进度摘要）、`web_search`、`permission_classifier`、`replay_route`、`claude_code_280` 或未通过 `history_verified` 的工具结果的跨号切号；
  - 不对 `400 subagent_binding` / `400 subagent_ambiguous` / 凭证交接中（`!gateway_ready()`）做容灾绕过。

## Acceptance Criteria

1. 令牌授权池含健康备用账号（如账号 13）且原归属账号（如账号 12）已触发 5h/7d 限额冷却或不可用时，携带 `x-claude-code-agent-id` 的官方 Claude Code 子代理首轮请求（命中 1 小时 `#A` 回执或原会话活动轮）优先探测原账号失败后自动切至备用账号成功（200），不再持续 503。
2. 子代理在原账号发出工具调用后原账号满额，客户端携带完整已校验 `tool_result` 重试时，同样自动切至备用账号以独立历史分支成功执行（200）。
3. 子代理切到备用账号 13 并产生新工具调用后，第 2 轮携带新 `tool_result` 与同一 `x-claude-code-agent-id` 到达时，即使账号 12 仍留存未过期 `#A` 回执，也能直接命中账号 13 续接，不再报 `400 V2 子代理和工具结果的原账号不符`。
4. 主会话切换导致双账号同时留有开放轮且绑定未落稳时，可迁移子代理不再因 `active_agent_account` 双活歧义直接 503，而是正常选号执行；原账号被管理员从令牌白名单移除或拉黑时，无 `tool_owner` 的可迁移子代理自动在当前授权范围内选号。
5. 原账号健康时行为零回归（优先命中原账号）；单账号池满额时直接返回原 503/429 而非误判 `all accounts are busy`；`native_summary`、`web_search`、未配对工具结果、凭证交接保护及 `subagent_binding`/`subagent_ambiguous` 安全拒绝均保持原严格拦截。
