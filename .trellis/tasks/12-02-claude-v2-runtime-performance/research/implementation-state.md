# 实施现场

## 授权与执行状态

用户在完整 Brief 和技术概览展示后明确批准开始修改，并要求原功能与逻辑兼容、避免过窄校验以及与另一修复窗口冲突。任务已经激活，route helper 命中 inline。

## 独立源码

实现目录：`/root/project/vibecoding-bench/.deploy/v2-runtime-performance-20261202/source`，分支 `perf/v2-runtime-resource`。

最初基于另一修复窗口的 HEAD `2ebb19e5e` 及其改动快照。另一窗口完成后已承接最终提交 `87c7a4f030f775ba8c8bab18615e8d266e4c512b`，本任务分支以该提交为 HEAD，仅保留本任务新增差异。对照最终提交，产品代码与原快照一致。快照保存在同级 `startup-baseline.patch`、`baseline-files.json`、`baseline-info.json`。

主检出较旧且有大量其它变更，产品代码在上述独立源码中实现。任务记录与工作流继续由主检出的 `.trellis/tasks/12-02-claude-v2-runtime-performance/` 管理。

## 已实施内容

- `runtime_files.atomic_text` 支持有序文本片段，沿原临时文件、fsync、原子发布及 replace=False 保护。
- 历史 replay 和 transcript 按行生成，历史发布 render 类型允许有序片段。
- `history_digest` 逐消息规范化编码和累计 SHA256，保留原字节语义。
- `chunk_reply` 新增内部 encoded 参数，HTTP 短回复复用首次编码，旧对象调用保持兼容。
- 完整终帧消费后的原 handle 清理原始正文和匹配投影，保留未完成工具及恢复状态。
- 新增资源效率测试覆盖摘要、Unicode 片段、原子生成失败、终态清理与旧内部接口。
- `startup-https.cjs` 在固定官方 CLI 的原生 HTTPS Agent 中逐请求取得本机许可，经独立 CONNECT 持有 TLS 并复用启动连接。代理配置变化轮换许可，清理旧空闲连接；AT 更新保持同账号连接身份。
- `DirectModel` 保留原模型逐轮许可；启动 GET 新模式只返回本机连接许可，旧 GET 转发协议继续兼容。CLI 刷新目标仍由原出口拒绝。
- 活动版本 worker 在 RSS 超过已有固定运行预算 `TUI_PROCESS_MEMORY`（256 MiB）且完整空闲后回收；复用 users／serial／epoch／retirable 竞争保护。等待工具 CLI 沿原 checkpoint 与压力回收机制治理。
- 原生策略失败沿另一窗口已有私有首错通知，补齐受控策略原因提示。

## 最终验证

详细命令、场景、边界和原始记录见 [验证证据](verification.md)。账号 TUI 245 项、编排 TUI 57 项、内核交付 11 项、集群换票 15 项及代理 6 项测试通过。两个固定 CLI 的原生 HTTPS、八种套餐／策略场景、六组大历史与图片缓存续轮、断流恢复及旧宿主组合均有隔离结果。

换票矩阵补齐主动刷新、临期、过期、两个 CLI 并发、提前 401 和 Gateway 重启。每个场景只发生一次账号交换，CC 实际对外交换为零。提前 401 另在 CLI 的 Node HTTP／HTTPS 与 fetch 入口观测调用次数和等待。

慢 CONNECT 的取消已完成修改前复现与修改后两版固定 CLI 验证。终态清理在公开消费者先结束及 actor 先退场两个顺序中保留工具中断证明。

## 当前阶段

实施及定向验证完成，完整 Check-All 通过，CHK／FBK 为零；两份权威规范已同步。Git 交付选择独立检出，当前工作区保留同一任务的状态记录，精确计划确认后按两份记录各自的实际完成状态收口。实际宿主和内核制品的节点交付及生产长期指标沿原发行流程验证。
