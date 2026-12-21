# Claude V2 压缩后回执 422 修复方案

## 目标

让 Claude Code 在原窗口压缩上下文后，带着已经完成的工具结果，在同一次 HTTP 请求里接着生成。

## 范围

Claude V2 官方 Claude Code 的工具回执准备、完整历史续轮和对应旧 CLI 进程收口。

## 另行处理

生产发布和原窗口线上回验沿项目发布流程。

## 根因与方案

压缩改写了历史前缀。发送器因此错查了同会话的另一份回执记录，两条请求都在准备阶段返回 422，模型调用为零。修复将已核验的前缀改写转为现有的历史分流信号，由网关用当前请求携带的历史开启独立轮次。 [发送器准备](/root/project/flower2api-agy-v2-live-text/images/account/tui_session.py:2928) · [网关续跑](/root/project/flower2api-agy-v2-live-text/services/gateway/src/service/gateway.rs:2761)

## 依据与决定

- 我按“接手修复”理解本次请求，并建立了 Trellis 任务。`v1.53.0` 和 `v1.54.0` 的先前只读回放均复现该错误。本轮用合成请求验证了原轮准备失败，以及同一份压缩历史可以通过现有的独立准备。
- **【关键决定】沿用原工具 ID、图文和系统消息。** 已执行的工具结果作为历史输入，并发重发共享一次投递。
- **【关键决定】新轮接手后，按账号、会话和回执修订确认旧进程仍在等待原工具组，再回收该进程。** Magpie 的模拟双图用例复跑返回 200，两张图片按 ID 进入新轮，旧进程收口。 [Magpie 对照用例](/tmp/magpie-compaction-422.RQBtQC0v/internal/gateway/flower_compaction_shape_test.go:14)

## 验收

- 在隔离环境复现现场的双图片、压缩摘要和末尾系统消息。核对首次返回 200、模型实收及只投递一次，并接回新一轮发出的工具。
- 验证普通续轮、重发、旧进程收口、名额有限时的恢复，以及错误归属或调用参数变化时的响应。

## 下一步

在独立工作区补齐公开入口的 422 回归并实施发送器分流修复。 [需求](/root/project/vibecoding-bench/.trellis/tasks/12-06-claude-v2-compacted-receipts/prd.md) · [技术设计](/root/project/vibecoding-bench/.trellis/tasks/12-06-claude-v2-compacted-receipts/design.md) · [实施计划](/root/project/vibecoding-bench/.trellis/tasks/12-06-claude-v2-compacted-receipts/implement.md)
