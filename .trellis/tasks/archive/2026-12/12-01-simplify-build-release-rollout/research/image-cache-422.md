# 图片缓存标记引发 422 的证据与修复边界

## 实际触发

用户在 Claude Code 2.1.293 执行工具期间追加第二张图和新问题。原会话 `0b1fa58e-040f-457a-8ef3-0bc5b40fa26b` 的本机 JSONL 记录了 queued_command、absorbed_mid_turn 及随后 422。图片为 PNG，32,267 字节，1034×452。

US 线上只读查询确认 01:26:19 至 01:26:24 UTC 的四次请求均为 `local_rejected`、HTTP 422、`attempt_count=0`。目标公开错误对应网关 `direct_input_unsupported`。原模型未收到这些失败尝试。

末条用户消息的实际块顺序为 tool_result、text、image，图片外层有 `cache_control:{type:ephemeral}`。客户真实正文和头部保留在私有证据目录，不写入任务或测试。

## 本地复现

源码 b85d882。`images/account/tui_cold_history.py:156` 要求图片块键集合恰为 `{type,source}`。合法缓存字段导致 `_inline_image` 返回 False，随后 `_from_terminal:558` 返回 None，最终映射为兜底 422。

同份线上脱敏正文输入 `ColdHistory.from_cc`，结果如下：

| 图片缓存标记 | 原输入计划 |
| --- | --- |
| `{type:ephemeral}` | 拒绝 |
| `{type:ephemeral,ttl:5m}` | 拒绝 |
| `{type:ephemeral,ttl:1h}` | 拒绝 |
| 只移除图片标记，其余正文保持一致 | 通过 |

私有证据：`/tmp/claude-422-private-review/live-evidence.json`、`local-replay.json`、`diagnosis.json`。本机原会话：`/root/.claude/projects/-root-project-xhgj-ai-workorders/0b1fa58e-040f-457a-8ef3-0bc5b40fa26b.jsonl`。复现实验只调用计划构造，无真实模型请求。

## Magpie 对照

固定源码 `yetone/magpie@0d78451cbd6bce6ca7caf0c7fff7b2c864511aca`，本机 `/tmp/claude-422-magpie-review`。

- `internal/gateway/anthropic.go:47,214,274` 分别声明 CacheControl、解析 Image 和记录缓存断点，图片额外带缓存字段可进入正常解析。
- `internal/gateway/claude_client_cache_test.go:55` 的 image 用例核对客户端缓存模式下的 1h 标记仍落在图片块。
- `internal/gateway/claude_subscription.go:6008` 的 renderCachedParts 分别输出图片与缓存信息。
- `saidWithResults`/`continueWith` 将纯文本追加指令与工具结果分开处理；`match` 对结果旁的图片会附入最后工具结果。此图片归属转换仅作对照，本任务继续保留我们的原消息和工具归属。

参考链接：[图片缓存测试](https://github.com/yetone/magpie/blob/0d78451cbd6bce6ca7caf0c7fff7b2c864511aca/internal/gateway/claude_client_cache_test.go#L55)、[订阅桥](https://github.com/yetone/magpie/blob/0d78451cbd6bce6ca7caf0c7fff7b2c864511aca/internal/gateway/claude_subscription.go#L6004)。本次 Magpie 结论来自源码及既有测试内容核对。

## 实施与验证提示

沿现有 `ephemeral_marker` 协议识别合法标记，核对共享 `_inline_image` 的当前/历史/工具结果/投影消费者。放宽输入后还需核对模型侧保留图片和缓存语义，避免靠删除客户字段通过检查。测试使用仓库已有合成 PNG，覆盖默认/5m/1h、无标记、当前图转历史、工具结果嵌套图和工具中途追加新图文；保留真实非法输入与错误工具归属的必要负例。
