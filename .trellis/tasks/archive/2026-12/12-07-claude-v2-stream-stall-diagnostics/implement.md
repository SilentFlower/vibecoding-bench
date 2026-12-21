# Claude V2 工具流诊断实施计划

1. 阅读账号运行环境、请求诊断及日志规范。复核真实发送器配置、原生握手与私有控制字段。核对热内核和账号镜像的打包入口。
2. 实现账号内开关、事件源能力协商和同轮诊断归属。让受管 2.1.293 CLI 从原私有控制数据取得本轮设置。
3. 采集原始 SSE 和 CLI 回调进展，并按实际模型 CONNECT 记录方向与字节进度。会话收口时输出摘要。私有流读取端区分等待到期、原始读取错误和正常结束。
4. 用假时钟或离线回环覆盖半截工具、仅余心跳、原始终帧已到、回调挂起和发送器读取到期。回归完整工具与回传、早期错误、取消、连续大流、旧源协商、跨轮归属和禁用路径。使用合成凭据与工具参数。
5. 在仓库根运行账号侧定向回归，在 `services/gateway` 运行 `cargo test --locked tui_sender::tests`。使用现有的 2.1.293 离线夹具核对一次实际工具调用和续轮回填，并验证发送器和 V2 内核打包。

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=images/account:services/orchestrator:deploy/flower2api \
  python3 -m unittest test_tui_opening test_passthrough test_tui_stream_diagnostics \
    test_tui_startup test_tui_session test_tui_source test_tui_kernel_release test_tui_kernel_delivery test_tui_kernel_mux
```

实现期间以现有未提交改动为基线核对差异。交付走项目 Check-All、Spec 和 Git 计划。诊断退出以账号标记关闭为入口，内核与镜像沿原流程回退。
