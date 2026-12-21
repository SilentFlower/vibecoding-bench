# 实施与验证

1. 用公开 Messages 的脱敏结构建立复现。覆盖带追加输入的实际 Bash 回填、两项 Read 超时后原样重试及带新文字的追问，以及一组 418 → 419 的合成凭据。核对 `gemini.rs`、V2 `tui_supervisor.py`、工具回执及发送器的实际定义。基线请求记录和事件顺序用于后续对照。
2. 在网关工具续轮准备阶段核对原作业与凭据，收紧收到回执、开始模型派发和确认物理退出的状态转换。为可停放的带追加输入批次建立可信历史交接，扩展 V2 历史入口的批次验证和尾部提示处理。使用现有批次校验和响应重读能力。
3. 根据送达事实与物理终态调整超时续接和已结束批次后的新追问。核对旧账本、并发重试、送达未知和不同调用方。确认原 MCP 消费、用户附加文字和新模型提交三者关联到实际尝试。
4. 补齐 V2 同步拒绝与首输出诊断，检查 Messages、Gemini 错误的公开字段和后台请求详情。按 Debug、账号授权与正文范围验证摘要及脱敏快照。
5. 执行聚焦验证与同批网关和账号发送器的隔离回环。测试使用合成内容和凭据。现行入口完成后验证 SSE、非流式、并行回填、跨代、超时、恢复、老版本响应及新一轮工具回填。

## 验证入口

从 `services/gateway` 执行 `cargo test --locked --lib service::gemini`、`cargo test --locked --lib service::diagnostics::agy` 与 `cargo fmt --check`。隔离环境复用 `deploy/flower2api/verify_agy_native_loopback.py` 的 `--tool-receipts`、`--continuation-modes`、`--tool-deadlines` 和 `--reliability` 场景，增加 R1 至 R4 的 V2 实际分支。使用 `deploy/flower2api/verify_agy_request_records.py` 核对诊断字段及读取授权。先核对夹具支持的镜像、候选适配器和场景组合，再执行实际命令。

## 交付核对

将真实工具执行次数、模型端实收次数、响应重读和终态作为验收证据。确认受影响的适配器、发送器和网关来自同批源码。生产安装与状态确认沿独立发布流程。
