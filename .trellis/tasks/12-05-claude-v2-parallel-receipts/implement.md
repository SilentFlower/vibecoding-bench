# 实施计划

## 复现

1. 复用 `services/gateway/tests/native_rate_limit_fixture.py` 和 `gateway_rate_limit_tests.rs` 的回环发送器。用事件屏障保持 A 实际在途，分别在 B 查归属前和其原认领窗口制造竞争。记录 B 的首次状态码、A 与 B 的发送及父回执条件写入。
2. 复用 `images/account/test_tui_continuation.py` 核对原发送器对确实不同请求及等价重试的已知分类。用合成历史固定旧发送器不可达、原会话文件缺失、只带工具结果、分支收到后续工具回执和错令牌。

## 实现

3. 在 `tui_native_drain.rs` 与 `gateway.rs` 接入对原认领竞争的精确复查。共享现有原轮恢复与分支处理，显示可关联的实际诊断。
4. 在 `runtime_transport.rs` 和 `images/account/tui_session.py` 按复现证据补齐准备分类。独立历史出口覆盖原发送器就绪失败以及原准备返回的不同输入信号。网关在新的客户端重发路径核对旧响应和恢复凭据，并以现有重读与持久认领合流后开启一轮。
5. 回归新轮的独立工作区、后续工具归属和正常首个认领。按现有协议兼容旧记录、旧发送器和原生 CLI 的 SSE 至等价 JSON 回退。

## 验证

6. 执行 `python3 -B services/gateway/tests/native_rate_limit_fixture.py --v2-receipt-race` 及扩展场景。核对在途竞争、原发送器不可达、原会话文件缺失、纯工具结果及不同合法输入的首次响应。对旧提交结果未知和客户端显式重发设置独立屏障，分别核对新增投递次数。复核原基线上 `--v2` 的 `fork-closed` 用例和父轮后续结果。
7. 在 `images/account` 执行 `python3 -B -m unittest test_tui_continuation` 及受影响的会话测试。在隔离真实 CLI 中复用 `deploy/flower2api/verify_tui_tool_continuation.py` 现有恢复夹具验证签名、图文、多工具及交付认领。以实际模型提交计数和实际回复为证据。
8. 执行 `cargo test --locked --manifest-path services/gateway/Cargo.toml`、格式检查与修改行对照、`git diff --check`。对照需求验收后再同步规范。
