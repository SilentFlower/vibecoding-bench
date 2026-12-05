# 技术设计

## 现状与证据

- `images/account/tui_session.py` 的 `SessionDriver.prepare` 先按本次历史前缀和工具组找原 actor。压缩后找不到对应前缀时，会退到同会话的其他检查点。`tool_receipts` 在前缀比较报错。现场命中的旧检查点有历史请求记录，准备阶段将这次不匹配作为通用输入错误交给网关。原轮仍登记待回填，所以 `gateway.rs` 的 `source_exited && TuiInputUnsupported` 条件未命中。线上只读回放记录见 Codex 会话 `01a23f54-5f63-7121-a3f3-a147292b0194` 的第 449–452 轮。
- 以发行基线 `066aa82b` 和本地 `d12d6810` 核对相关代码。本次以 `d12d6810` 的发送器测试夹具构建合成双检查点。原轮准备复现“工具结果不属于原历史”。同份正文经独立准备得到新 actor，`direct_options` 完整保留消息。公开 HTTP 与实际模型输入在实现验收中核对。 [原轮准备](/root/project/flower2api-agy-v2-live-text/images/account/tui_session.py:2928) · [网关续跑](/root/project/flower2api-agy-v2-live-text/services/gateway/src/service/gateway.rs:2761)
- Magpie `e4efebf7` 遇到旧进程的对话前缀已经被替换时，用本次历史建立新运行。新运行启动成功后，按同所有者及相关工具回收已被接替的等待进程。以 `go test -tags nogui` 复跑三个相关用例均通过。模拟双图片请求返回 200，两张图片按原 ID 交给新轮，旧进程收口。此次借鉴该顺序，按本项目的原会话和回执修订确认进程归属。 [启动与收口](/tmp/magpie-compaction-422.RQBtQC0v/internal/gateway/claude_subscription.go:8291) · [双图片对照](/tmp/magpie-compaction-422.RQBtQC0v/internal/gateway/flower_compaction_shape_test.go:14)

## 准备与分流

1. 先走原历史和工具组查找。精确前缀缺失时，在同一可信账号、环境和代次、入口主体、公开会话及实际子代理范围内，复用 `ReceiptCheckpoints.agent_tool` 的分支查找取得唯一原工具组。使用原工具声明快照确认 ID、名称和参数，核对该组的前缀及当前修订。会话、工具组或修订不符时沿原校验返回。
2. 有效原组的前缀确已变化，且兼容原生完整历史导入时，发送器在交付回执前返回既有的 `tool_history_changed`。同一修订仍可热续轮、已提交的原回执或有效恢复凭据优先走各自的原路径。历史分流信号来自受信准备响应。通用 422 按现有退出证明规则处理。
3. 网关复用 `history_for`、`release_rejected_prepare`、`ReceiptFork` 和回复重读。同一 HTTP 请求在确认准备尚未提交后释放这次原轮认领，再按已认证正文和同一回复重读键建立独立执行。发送器沿 `ColdHistory.from_cc` 导入本次历史，使用既有实际出站消息生成下一步。按工具 ID 保留已执行结果，保留系统补充和正常缓存策略。
4. 以识别到的原 actor 和回执修订关联旧进程与独立续轮。新轮接手后在发送器协调锁下复核旧 actor 仍等待同一组且无活动认领，再走既有退出和对账。容量压力使用现有可借余位或可恢复停放机制。若需先腾出物理位，保留可恢复检查点直至新轮完成交接。活跃父子依赖、旧修订已换轮、同开头的普通分支和不可确认的对象沿原生命周期处理。

## 兼容与验证边界

- 复用既有私有准备原因与持久认领结构。分流能力取实际发送器协商。版本更替期间旧回执仍按原核验合同读取。
- 独立生成持有自己的物理名额、执行身份及模型用量。后续工具回执沿新的实际准备身份查找。并发重发通过现有持久分支认领和回复重读归并。
- 在途有独立子任务、来源状态未知或新进程启动失败时，优先保留原进程或可恢复检查点。现有可用历史的恢复路径和提交证据分别参加验收。
