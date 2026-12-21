# Claude V2 工具续轮与普通 Messages 兼容方案

## 目标

让 Claude Code 和普通 Messages 调用方在发送器换代、子代理容量紧张和部分客户端输入发生变化后继续会话。

## 范围

沿用 `fix/claude-v2-compacted-receipts` 分支，处理受信安装交接的压缩回执、同步子代理物理容量、普通 Messages 文档及可选服务端工具声明。

## 另行处理

签名来源恢复暂缓。

## 方案与依据

隔离回放中，换代后同一组双图回执带压缩历史返回 422，带原历史则返回 200。 [回放证据](/var/tmp/flower-claude-422.mzlDCryR/audit-install-compaction.log:99)

- **【关键决定】沿用网关已认领的原回执。** 新发送器核对账号、会话、原修订和完整工具组，再加载本次压缩历史。
- **【关键决定】原回执只有一次投递许可。** 并发重发读取同一次结果。投递前失败时，同一修订仍可接回。
- **【关键决定】同步子代理按 Magpie 等待名额。** 优先回收空闲，再停放已达到回收阈值的等待父轮。原工具结果到齐后从历史继续，满载超时返回 503。
- **【关键决定】普通 Messages 文档沿 Magpie TUI 表达。** 纯文本文档送正文，内嵌二进制和 URL 送附件提示。
- **【关键决定】可选供应商工具不阻塞普通回填。** 可执行客户端工具继续沿原工具组返回，独立 WebSearch 沿现有入口执行。

## 验收

- 在公开 SSE 和 JSON 入口回放换代中的双图。核对 200、单次模型投递、原工具 ID、两张图片和末尾系统消息。随后继续一轮工具回填。
- 核对错归属、改参数和准备取消。复查未压缩的安装交接和同代次压缩续轮。
- 在单进程额度下按顺序验证两个同步子代理和父轮续接。用普通 Messages 验证文档顺序及工具回填的服务端声明筛选。

## 下一步

在既有修复分支实现三项 Magpie 兼容行为。 [需求与验收](/root/project/vibecoding-bench/.trellis/tasks/12-06-claude-v2-compacted-install-handoff/prd.md) · [设计](/root/project/vibecoding-bench/.trellis/tasks/12-06-claude-v2-compacted-install-handoff/design.md) · [测试计划](/root/project/vibecoding-bench/.trellis/tasks/12-06-claude-v2-compacted-install-handoff/implement.md)
