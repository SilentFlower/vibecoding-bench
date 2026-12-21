# 技术设计

## 现状

- 网关先用可信安装前驱、账号、主体、会话和工具 ID 集合认领旧代回执，再将旧代次交给新发送器。该轮次已经持有旧回执的消费权。 [安装交接路由](/root/project/flower2api-claude-v2-compacted-receipts/services/gateway/src/service/tui_backend.rs:116)
- `SessionDriver._take_install_receipt` 先按旧前缀定位，随后以原前缀强制校验。压缩使这一步拒绝。普通的独立历史分流只适用于没有安装代次的回执。 [发送器准备](/root/project/flower2api-claude-v2-compacted-receipts/images/account/tui_session.py:2241) · [网关分流条件](/root/project/flower2api-claude-v2-compacted-receipts/services/gateway/src/service/gateway.rs:2770)

## 处理方式

1. 维持网关已经拿到的安装交接认领。新发送器先尝试原历史的精确查找。受管原生请求前缀改写时，仅在旧代次或已条件转交的新代次中，对唯一原工具组按实际快照和仍可领的修订核对完整回执。使用原工具 ID、名称和参数证明本次回执属于同一批次。
2. 使用原条件更新在账号卷转交该修订。压缩后的完整历史沿原生恢复入口导入。可以复用 `ColdHistory.from_cc` 的原生输入、已执行结果与系统消息处理，使用原工作区由安装交接确认的绑定和已冻结的 CLI 版本。准备后重试须能在新代找到已经迁移的同一修订，即使旧代另有历史检查点。
3. 复用 `recovered` 预留及既有账号提交许可。网关保留同一个 `NativeTurn`，后续工具绑定由既有交接终态推进。仅实际发给模型时消费原修订，投递前错误沿原释放与恢复路径处理。此方式避免先释放旧认领再竞争新分支。 [回执移动](/root/project/flower2api-claude-v2-compacted-receipts/images/account/tui_reconnect.py:216) · [消费时点](/root/project/flower2api-claude-v2-compacted-receipts/images/account/tui_session.py:1280) · [后续绑定](/root/project/flower2api-claude-v2-compacted-receipts/services/gateway/src/service/tui_native_drain.rs:1456)

## Magpie 兼容行为

- **容量。** 复用节点和账号物理准入、先空闲后久等工具的回收顺序及管理员回收阈值，默认 60 秒。固定官方 CLI 提交的工具组已有冷恢复能力时，先持久停放原修订，再保留原父轮核对过的派工组，用原账号、环境、代次、主体、会话及修订核验候选。额度在 CLI 实际退场时释放。已确认归属的子轮最多等待名额 120 秒，原请求较短时为公开 503 留一秒回传时间。网关只在既有准入允许时尝试其他候选。 [Magpie 容量](/tmp/magpie-compaction-422.RQBtQC0v/internal/gateway/claude_room.go:219) · [Magpie 回收](/tmp/magpie-compaction-422.RQBtQC0v/internal/gateway/claude_room.go:325)
- **文档。** 普通 Messages 受管终端把 `source.type=text` 当作文字。内嵌二进制用媒体类型占位，URL 文档用媒体类型及原地址占位。共用同一投影供终端历史和出站模型使用。原入站消息用于工具归属摘要。URL 在这条入口只作为文字。 [Magpie Messages 文档转换](/tmp/magpie-compaction-422.RQBtQC0v/internal/gateway/anthropic.go:228) · [Magpie 附件占位](/tmp/magpie-compaction-422.RQBtQC0v/internal/gateway/ir.go:134)
- **服务端声明。** 普通 Messages 经过受管终端时，目录仅收录可登记的客户端工具。供应商专用可选声明及多轮普通 Messages 的远程 MCP 配置在进入账号终端前去掉。显式指定不可执行的工具仍在准备期返回参数错误。独立的单查询 WebSearch 继续走现有受管搜索入口，多轮请求沿原工具归属续接。 [Magpie 工具分类](/tmp/magpie-compaction-422.RQBtQC0v/internal/gateway/anthropic.go:291)

## 边界

- 以实际安装前驱为授权范围。不同环境、会话或入口来源的旧记录及已消费来源沿原校验。老客户端的原回执和同代压缩分流各沿原入口。
- 跨进程恢复需要分别核对网关认领、账号卷修订迁移、模型投递和后续工具归属。通用 422 仍保留原有语义。优先使用既有私有协议和持久结构。
