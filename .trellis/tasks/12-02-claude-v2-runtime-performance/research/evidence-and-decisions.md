# 证据与决定

## 用户决定与范围

- 2026-12-02 最新决定：当前性能优化合并为 [单一任务](../../12-02-claude-v2-runtime-performance/prd.md)，覆盖原生启动 HTTPS、刷新归属、内存、CPU 和账号代理。Rust 迁移暂缓。以下决定保留原讨论顺序，实施以最新决定为准。
- 2026-12-02：用户选择 Rust 作为 V2 会话内核迁移方向。
- 用户要求把三项优化并入迁移：及时释放终态临时数据、减少重复 JSON 编码、分块处理历史。高内存 worker 的空闲轮换按 Rust 长时实测决定。
- 用户要求先记录路线，账号代理资源复用作为独立子项纳入。
- 用户进一步明确：“我说的是代理，不是上游session池”。
- 用户要求考虑 HTTPS 可观察特征及多节点部署。启动接口的 TLS 客户端选型列为正式规划事项。

## 部署基线

核对版本为 v1.50.11，内核摘要为 e9b60ab4ba0ee3b40f1ead0aeb0dc73405669951c8ac05e4a0118b03bae56de8。

已加载内核的 tui_session.py、tui_direct.py、tui_cold_history.py 与本地冻结副本的 SHA256 一致。本地副本位于 .deploy/v2-tool-continuation-20261201/source/。当前主检出较部署源码更旧，后续研究应先固定实际实施基线。

核心内核 10 个 Python 模块共 7,720 行；配套工作进程、版本、容量及工作区模块约 2,240 行。相关 TUI 测试方法共 280 个，统计范围为该副本 images/account 与 services/orchestrator 下的 test_tui*.py。测试方法数量用于评估范围。

## 资源现场

读取链路为中央控制端经已有 SSH 节点身份访问德国节点。每个账号的 sender、CLI、网络、HOME 和工程目录归所属节点。

UTC 2026-12-02 01:45:39，PID 2111313 为 tui_kernel_worker.py，RSS 1,531,112 KiB、独占匿名内存 1,518,084 KiB，短时 CPU 约单核 0.98%。同节点另一账号同类空闲进程约 38,232 KiB RSS。

UTC 01:50:32，该账号匹配的 Claude 子进程已经结束，工作进程 RSS 仍为 1,508,968 KiB。六秒数值采样中 RSS 保持该值。大量匿名映射约 53～64 MiB。活对象残留和分配器保留的占比仍待堆分析。

采样属于短时现场，性能结论需要统一负载对照。

## 本项目源码落点

- images/account/tui_session.py：chunk_reply 先编码，HTTP 回调再编码；_Actor、_Reserved 与历史对象参与数据生命周期。
- images/account/tui_direct.py：_Projection 持有 handle；DirectModel 持有 projection、修复正文和相关状态。
- images/account/tui_kernel_mux.py：_reap 当前选择旧版本且无用户的 worker，活动版本长期驻留。
- images/account/tui_messages.py：history_digest 构造规范化历史后整体编码。
- images/account/tui_cold_history.py：历史档案与重放路径存在整份字符串构造。
- images/account/tui_kernel_worker.py、tui_kernel_catalog.py：现有运行件以 Python 模块和摘要装入，Rust 制品需要明确兼容接入。
- services/gateway/src/service/tui_sender.rs：既有 Rust sender 通过私有 Unix socket 接入 V2 来源。

以上路径均以冻结副本为基准。明确所有权、减少编码和历史分块是本项目的优化建议。

## Magpie 借鉴范围

固定参考 yetone/magpie@eadb13f2e71e738e878b93021410f832b7f8cb1b。

- [claude_rss.go](https://github.com/yetone/magpie/blob/eadb13f2e71e738e878b93021410f832b7f8cb1b/internal/gateway/claude_rss.go)：在回复边界检查进程 RSS，超预算时保存会话并回收 Claude Code。
- [claude_room.go](https://github.com/yetone/magpie/blob/eadb13f2e71e738e878b93021410f832b7f8cb1b/internal/gateway/claude_room.go)：全局进程名额、空闲优先回收和旧工具等待进程回收。
- 将安全回收思想扩展到 Python 或 Rust worker，属于本项目的架构延伸。
- Magpie 桥接层使用 Go。Rust 是本项目确认的技术方向。

## 账号代理与 TLS 的讨论来源

截图窗口对应 Codex 会话 01a2322f-a4f5-7091-a9a1-54d8c283ab3c。该窗口已区分代理预连接与启动查询持久 HTTPS 客户端。

对照 .deploy/v2-startup-wait-20261202/source/images/account/tui_direct.py：

- _policy_response：逐次运行 /usr/bin/curl，显式 HTTP/1.1、Connection: close，经原账号代理读取固定启动接口。
- STARTUP_READS：组织策略、账号资料和托管设置的路径集合。
- DirectModel.connect 与 _relay：模型 HTTPS 的原生 CLI 经获准的账号代理通道发送，转发层传递字节。

当前启动读取的 TLS 建立方已经是 curl。TLS 握手、ALPN 与 HTTP 请求头分别评估；实际指纹需要以具体发行、CLI 和 TLS 后端采样。把 curl 改为其它客户端可能改变已有握手。保持 TLS 建立端的连接复用主要改变建连次数与连接存活行为。

同一对照中的两次代理探测仅支持建连阶段观察：TCP 到 TLS 完成累计约 0.424 / 0.437 秒，HTTP 结果为 401。正式成功请求的完整收益仍待测量。详细背景见 ../../12-02-claude-v2-startup-wait/research/findings.md。

## 官方启动客户端补证

固定版 2.1.293 与 2.1.321 的组织策略、OAuth 档案和托管设置读取使用 CLI 内置 Axios 客户端。2.1.321 所核对的策略与设置路径显式使用 HTTP adapter。当前 curl 转发属于本项目适配层。具体摘要、模块定位及路线影响见 [官方客户端核对](official-startup-client.md)。
