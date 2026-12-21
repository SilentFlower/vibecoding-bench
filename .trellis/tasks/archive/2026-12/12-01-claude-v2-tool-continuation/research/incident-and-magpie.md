# 现场证据与 Magpie

## 现场

2026-12-01 15:16 至 15:18 UTC，V2 账号 13 的同一公开会话出现四组“先 502、后 400”。四次发送失败均位于 `tui_send_http`，诊断尝试数为零。源端日志在 `tui_source.py:541` 首帧读取时进入 `tui_session.py:1410` 的统一中断异常。数据库仍有四条对应作用域的 `!fork` 认领。

失败前的原生 Read 调用及图像回执仍保留在客户端会话。图像通过 base64 和 PNG 结构校验。图片旁的固定尺寸说明同时命中网关及源端的追问分类。对现场已脱敏正文执行同版本 `_receipt_question`，现场形状为 true；保留图片结果并去掉附加说明为 false；真实追问为 true；完整系统提醒为 false。

四份分支的原生档案均出现工具结果、CLI 合成的 `No response requested.` 及附加说明。第一个导致 actor 中断的具体回调仍待复现。

私有现场材料索引：`/tmp/codex-receipt-investigation/root-cause.md`。原始正文位于同目录的私有文件，仓库材料仅保存摘要和合成夹具。

## 已核对代码

- `services/gateway/src/service/tui_tool_history.rs:96`：追问判断。
- `services/gateway/src/service/gateway.rs:2067`：分叉入口选择。
- `services/gateway/src/service/tui_native_drain.rs:620`：分叉认领；约 1024 行的 Drop 保留已提交记录。
- `images/account/tui_session.py:1435`：源端追问判断；约 2271 行的公开历史分支。
- `images/account/tui_cold_history.py:609`：原生历史与本轮输入拆分。
- `ModelResponseError.before_send` 已定义，错误与执行阶段的私有交接应从现有通道扩展。

以上路径基于线上提交 `f7759f9a6899e323004d904c4ed28924f181a3dd`。

## Magpie 对照

固定 `yetone/magpie@ab245088af0577c3c7c36edb7f6d347844fe2933`。

`match()` 按工具 ID 定位 run，核对账号和历史后由 `continueWith()` 在原进程先排队附带用户文字，再交回 MCP 工具结果。`mcpResult()` 保持图像属于相应工具结果。原执行已结束或请求属于独立历史时，`branch()`／`retryBranch()` 从保存的原生档案构造分支，完整请求历史作为兜底。恢复可能产生新的实际推理。

[回填与图片](https://github.com/yetone/magpie/blob/ab245088af0577c3c7c36edb7f6d347844fe2933/internal/gateway/claude_subscription.go#L6633) · [会话分支](https://github.com/yetone/magpie/blob/ab245088af0577c3c7c36edb7f6d347844fe2933/internal/gateway/claude_subscription.go#L3109)

## 本任务决定

采用上述续接和历史恢复顺序，并使用本项目现有 Mod／直发、归属校验、原响应缓存和恢复修订。合法输入范围及缓存语义属于验收。完整 MCP 迁移和额外客户端门槛属于本轮边界之外。

## 隔离复现与首次修复证据

断网真实 CLI 2.1.293 的合成单图与尺寸说明在旧网关和旧源端完成两次模型请求。相同组件导入完整现场历史后，`/begin` 的大模型参数回复导致 Mod 回调失败，模型实收保持零新增，公开返回 502。大回调回复分段后，同一完整现场历史公开返回 200，模型实际新增一次，诊断来源为 external_import。

本轮复用已有签名恢复的 256 Ki 字符分段交付形状，将 `/begin` 模型参数及 `/results` 工具结果分段送给同一个 Mod 回调。完整请求内容继续沿原有上下文进入模型。追加断网探针已捕获首次原始异常：`HooksError: $.http.fetch ... /begin refused: body of 4454127 bytes is over the 4194304-byte limit`。其后源端出现 ConnectionResetError，最终被覆盖为统一中断提示。该路径尚未领取模型许可，`before_send=true`。探针输出位于私有 `probe-run.log`。

私有对照：`.deploy/v2-tool-continuation-20261201/{baseline-run.log,captured-result.json,candidate-run.log,candidate-captured-result.json}`。原始现场正文保持私有挂载，仅用于断网容器。提交回归使用合成数据。

## 2.1.321 双向边界与缓存夹具对照

真实 2.1.321 在 5,306,746 字节的合成多图历史中，首次额外异常为 `/direct/permit` 发送 5,307,621 字符的控制请求超过 Mod 的 4,194,304 字符单次请求上限。因此同一分段机制覆盖许可副本的请求方向；完整模型正文继续由原版 CLI 自己发送，源端只在全部分段收到后领取一次既有许可。原始诊断保存在私有 `trace-321.log`。

原 `ttl-agent` 夹具按设置强制覆盖客户端显式 TTL，与当前 `client_marks=True` 的保留合同不符。旧源码、旧网关及旧发送器在相同断网夹具也于同一缓存比较断言失败，见 `agent-cache-baseline.log`。本轮只刷新验证期望为现有有效 TTL 和客户端断点优先级，产品缓存模块沿原实现。
