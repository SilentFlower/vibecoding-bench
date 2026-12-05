# 实现与 Magpie 对照

## Magpie

- 固定 `e4efebf70e1b8d32ac6df41b1bef9564a4e62a46`。同一批工具的首个认领使用原轮。被并发请求占用时可以直接开新轮。可以按原工具所在位置复制可用的会话并恢复，复制条件不满足时使用完整会话正文。 [认领源码](https://github.com/yetone/magpie/blob/e4efebf70e1b8d32ac6df41b1bef9564a4e62a46/internal/gateway/claude_subscription.go#L8212-L8219) · [分支和历史恢复说明](https://github.com/yetone/magpie/blob/e4efebf70e1b8d32ac6df41b1bef9564a4e62a46/docs/subsystems/claude-subscription-bridge.md#tool-results-another-request-answers-first)

## flower2api 基线

- `services/gateway/src/service/gateway.rs:2091` 用 `receipt_fork(..., false)` 定位已完成的原工具组。活跃原组进入后续原轮认领与恢复路径。约 2520 行重查恢复证明。约 2641 行在受信发送器返回 `tool_history_changed` 时释放本次准备并进入完整历史。
- `services/gateway/src/service/tui_native_drain.rs:1022` 在工具组条件更新竞争失败时，仅对已完成终态发出可分流标志。同一组仍被认领时返回原错误。此差距需要回环夹具固定时序复现。
- `images/account/tui_session.py:2784` 开始的准备分支核对原请求摘要和等价 SSE 回退。不同请求遇到原执行占用时已有 `tool_history_changed` 路径。对应已有测试 `test_busy_original_routes_a_different_question_to_existing_history_fallback`。
- 当前 `--v2-receipt-race` 确认 A 在 B 归属查询或认领前完成，两次独立时序中 B 均首次 `200`。两条相同 B 共享响应且只投递一次。这份证据的 A 会先完成。
- 原始 `ec5e1d11` 和 `9000577b` 上，另行运行的旧额度夹具均在原账号停接且工具轮仍等待的 `fork-closed` 场景返回 503。覆盖在途认领时应以真实原轮和独立分支的发送行为作为验收依据。

## 覆盖复核

- `gateway.rs:2506` 先要求原发送器就绪，再进入 `recovery_row` 和私有准备。在这一处返回时，后续的 `tool_history_changed` 分流尚未运行。Magpie 在原轮或快照不可恢复时可使用调用者提交的完整历史。要达到这个接收范围，合法独立历史也要经过就绪失败后的分流。
- `gateway.rs:2088` 中 `9000577b` 的专用回退需要回执后的新文字。复用这段时需同时覆盖只有工具结果的合法独立输入。
- `tui_reconnect.rs:135` 的响应重读表位于网关内存。持久 `tui_native_turns` 和 `ReceiptRow::revision` 主要证明归属、工具组和认领阶段。原响应及原生恢复证据都不可用时，账本的旧组记录不能证明前次模型调用是否已经产生回复。
- Magpie 的 `retryBranch` 可以为原样重发建立新的执行。其会话分支无法建立时，使用完整历史继续。这对接收范围和模型调用次数是两个不同的决定。 [重发与分支说明](https://github.com/yetone/magpie/blob/e4efebf70e1b8d32ac6df41b1bef9564a4e62a46/docs/subsystems/claude-subscription-bridge.md#tool-results-another-request-answers-first)
- `ReceiptFork::claim` 对相同摘要的未知分支保留防重记录。新客户端重发的可用性取舍已经确认，实施须保留既有的在途回放和历史归属，并为符合条件的本次重发登记独立执行。
