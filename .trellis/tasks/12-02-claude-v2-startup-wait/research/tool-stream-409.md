# 工具断流 409 与 Magpie 恢复对照

## 现场

账号 24、公开会话 `00481908-0f39-46ae-809d-edbc1ff90ae0`、子代理 `a102b89b540876f04`。

`2733fcb7-9d4d-478d-9575-9202550e7a4a` 于 UTC 01:45:54.829 开始，01:48:02.106 结束，HTTP 200 后发生 `upstream_body` 错误，stop_reason 缺失。其发送预留为 `cdf6ade5-2890-4a8e-968d-52ce89e22f6c`。

恢复修订 `edf54b0623814784ac595d02ed47016e` 为 `tool_started`，缺少 `interrupted_tool_receipts` 记录。原 Bash 工具为 `toolu_013fTKEXtT7Vnk7bbQpuLdWq`。后续 01:48:04～01:56:15 查到 84 次本地 409，均为零次模型尝试。

原生档案 `f9b9a32a-8f4e-4299-a6a5-dc7b83b8a6e9` 最后保存旧工具结果于 01:45:50.163。该轮 opening 标记存在，对应 `req_011Chc47TTSA96PCYJZcBAz5`，中断标记文件缺失。

证据目录：`.deploy/v2-outstanding-tool-20261202/`，包括 finding.json、requests.json、timeline.json、checkpoints.json、native.json、native-boundary.json。已知恢复阻塞的条件与原流中断的具体触发原因分别记录，后者及交付层次继续通过隔离复现核对。

## 当前入口

- 隔离基线 `images/account/tui_session.py:900`：观察到新工具首帧后置 `tool_started`。
- `images/account/tui_reconnect.py:116`：缺少中断证明时抛出 `outstanding_tool`。
- `services/gateway/src/service/runtime_transport.rs:2188`：该错误映射为公开 409。
- `_retire()` 以原步骤、部分工具状态和可信中断依据记录可恢复事实；需要核对流内错误、超时与进程退出的所有收口入口。

## Magpie

核对提交 `2156d8f1c364f259095b6b38e97a39df0b518076`。

- [continueWith](https://github.com/yetone/magpie/blob/2156d8f1c364f259095b6b38e97a39df0b518076/internal/gateway/claude_subscription.go#L6782)：将结果按工具 ID 交回原进程，无法续接时返回错误。
- [续接失败后的选择](https://github.com/yetone/magpie/blob/2156d8f1c364f259095b6b38e97a39df0b518076/internal/gateway/claude_subscription.go#L8025)：退场后尝试分支或重新启动。
- [retryBranch](https://github.com/yetone/magpie/blob/2156d8f1c364f259095b6b38e97a39df0b518076/internal/gateway/claude_subscription.go#L3403)：匹配同一所有者和同一轮历史，复制并截断原生存档。部分自管缓存条件跳过该来源。
- [letGo](https://github.com/yetone/magpie/blob/2156d8f1c364f259095b6b38e97a39df0b518076/internal/gateway/claude_subscription.go#L3935)：交互 TUI 退出后从其他来源恢复；SDK print 模式在符合条件时可以 rewind。
- [已结束原进程的重试测试](https://github.com/yetone/magpie/blob/2156d8f1c364f259095b6b38e97a39df0b518076/internal/gateway/claude_ended_test.go#L207)：检查重试使用原会话副本。

## 本项目采用方式

采用原进程／原响应、存档分支、完整历史的恢复思路，并将可用来源接入本项目回执修订和单次恢复许可。工具已交付的边界、原账号和父子归属继续依据本项目真实事实处理。恢复对显式缓存断点、原工具结果和当前客户端历史执行本项目验收。

本任务同时保留启动等待修复。用户要求暂停开工继续生效。连接池优化保持为讨论项。


## 实施复现（2026-12-02）

- 同时段只读检查新增子代理 `a1cbaeb70d4f8e103`，独立修订 `4098c05de36b41b4980ddda36b5f8e8e` 也停在 `tool_started` 且无中断凭据。当前证据表明两个子代理各自卡住。
- 真实 293：半段参数与原生关闭工具后截断 HTTPS，两条路径均完成发送器重启、低上限 JSON 替代生成、并发重读和下一工具回执。旧 Bash 与替代工具各执行一次，中断工具执行零次。
- 真实 321：原生工具闭合后截断、`5m`、重启。首轮验证发现新工具组推进后迟到的旧 SSE 被当作独立历史，再生成一次。按原修订保留已消费请求后复测通过：六次预期模型收件，迟到请求 409、零新增尝试，工具执行各一次。
- 上游保持连接的用例在约 30 秒由现有原生 Mod 超时先结束，随后从原修订恢复成功。该证据验证实际长等待的恢复收口。120 秒消费者分支另用确定性 Condition 用例验证预算值和首错顺序。
- 新旁读快照只保存同 PID、同上游 request 的边界事实。公开 SSE 工具关闭之后继续保护执行；原生内部闭合与 JSON 聚合阶段分别处理。大参数帧不再因原旁读 64 KiB 上限丢失边界。
- 两版真实 CLI × off/5m/1h 共六组验证图片回执、旧窗口与 5.3 MB 历史。两组额外注入模型许可前故障，下一请求成功。模型实收消息、显式缓存断点和有效 TTL 按既有规则保留。合成用量只用于核对计量协议。

原始输出：`.deploy/v2-startup-wait-20261202/` 的 `agent-*.log/json`、`large-*.log`、`account-tests.log`。

## 第一轮 Check-All

- 当前账号单测 231 项、编排相关单测 57 项通过。薄内核 `d4fe5b718d64f626c8e597d8d73d8f37ca8666d14dc5a313acf5c776984e0a64` 的 18 个文件逐个核对源码摘要。
- 真实公开入口主动断开 direct ready：293 在 1.064 秒返回 503、321 在 1.490 秒返回 503，两者均模型零收件。下一次同窗口请求分别在 1.931 / 1.521 秒成功。
- 最终 293 原生闭合断流、321 原生闭合断流都完成重启和并发对账，六次预期模型收件、两条工具各一次、迟到原表示 409。
- CHK-001（P2 / verification）：新增 321 半段参数场景中，真实客户端会选择原样 SSE 重试。夹具 observe_agent 只在 stream=false 时启动竞争读者，模型写入器因此等待 competing_sent 失败；后续也固定断言 JSON/64000。需要兼容原样 SSE 与既有低上限 JSON 两种实际表示，再核对同表示共享响应与异表示单次许可。证据 agent-final-321-partial.log。
- 附加 image-history-cache 夹具在当前源码与 2ebb19e5 基线均出现同样的 200/422 旧断言差异。本任务图片、缓存与旧窗口采用 verify_tui_tool_continuation 的六组通过证据。

## CHK-001 修复与定向复测

用户明确选择修复。夹具按首次原工具结果请求冻结 original，后续恢复请求统一启动并发读者，原样 SSE 与 JSON 回退均经过相同控制点。表示相同时逐帧比较原 SSE 并核对零新增尝试；表示不同时核对原许可已经消费。

五组真实 CLI 复测通过：321 partial/off、321 partial/5m、321 partial/1h、293 partial/off、293 native-closed/1h，全部包含发送器重启。此次客户端均选择 JSON/64000；每组模型收件六次，原 Bash 与替代工具各执行一次，中断工具零执行。并发原表示为 400/409、零新增尝试，下一合法工具续轮的 SSE 重读逐帧一致且零新增尝试。

输出：`.deploy/v2-startup-wait-20261202/chk001-*.log/json`。修复仅涉及 verify_tui_installed_direct_stock.py；原账号源、Mod 与回执模块摘要保持第一轮检查值。


## 重检结论

CHK-001 已修复，Check-All 重检通过。账号源与 Mod 保持第一轮已验证摘要；本次修复仅更新验证夹具。规范已记录启动首错、45/65 秒阶段及工具真实交付边界，进入精确 Git 计划。发布后应核对实际内核和配套 engine 摘要，重新观测生产旧窗口续接、提交次数及实际缓存用量。
