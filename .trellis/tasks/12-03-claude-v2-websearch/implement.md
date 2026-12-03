# Claude V2 WebSearch 实施计划

## 开工顺序

1. 以当前 Brief 的有效确认启动本任务。核对独立工作区 HEAD、发行描述和缺省会话归属；读取网关、账号运行和 PTY 验证相关规范。
2. 复现基线。用外层原版 2.1.293 PTY 连接本地 Flower2API 公共入口。模型夹具真实返回外层 `WebSearch` 工具调用，让客户端自行发出独立搜索子请求。记录该请求的会话与账号归属、实际请求形状和拒绝位置。
3. 实现准确的 V2 请求识别、搜索交互轮和账号归属。保留原来的普通工具输入规划、授权和回执管理。
4. 接好原版内层 WebSearch 的受管执行。从本轮真实记录取得搜索回执，校验来源、调用 ID 和次数，再交付 JSON 和 SSE。检查取消和失败分支的资源释放及诊断。
5. 增加固定版 PTY 回归，执行验收场景和现有 V2 回归。整理差异、版本和可复跑证据。

## 场景和观察点

| 场景 | 入口和检查 |
| --- | --- |
| 完成一次搜索并继续 | 外层 2.1.293 PTY 向本地公开网关提交提示。核对内层 PTY、所选账号与模型、受管代理、搜索回执与公开调用结果配对。后续在同一个外层 PTY 调用普通工具并提问。 |
| 协议和约束 | 从真实 PTY 发起的请求核对公开 JSON 和 SSE 的消息收口。检查允许、禁止、大小写、子域、路径前缀和路径通配符。检查次数、禁用调用、错误声明与有效空结果。分别核对 `auto` 零次和实际搜索后的原始文本。固定版本的协议组合另加回归覆盖。 |
| 授权和失败 | 用独立本地合成主体、账号授权变化、上游失败、原生工具错误和回执不匹配检验。对照省略上游 `request-id` 的工具错误和只出现同样错误文案的未完成调用。核对拒绝项的实收提交次数、取消和主会话后续行为。 |
| 现有行为 | 复跑普通工具、冷历史和直发门禁相关回归。检查同会话从普通轮进入搜索，再接回普通轮时的准入与资源回收。 |

## 验证命令

从独立工作区根目录运行。真实 PTY 验收入口为 `deploy/flower2api/verify_tui_websearch_pty.py`。实际构建、fixture 命令及退出状态见 `validation.md`。

```bash
git diff --check HEAD
PYTHONPATH=images/account:services/orchestrator:deploy/flower2api \
  python3 -m unittest discover -s images/account -p 'test_tui_*.py'
cargo fmt --manifest-path services/gateway/Cargo.toml --check
cargo test --locked --manifest-path services/gateway/Cargo.toml --lib tui_native_drain
```

PTY 验收复用本仓 `images/v3/Dockerfile` 的验证组件或相同的本地已构建组件。外层和内层固定为 Claude Code 2.1.293。模型回环夹具以合成账号运行，并分别记录 PTY 终端、受管代理和实际回执。验收入口由 PTY 驱动，Python 回归和 Magpie 回放作为补充证据。

## 复核

- 检查 Rust 网关、账号事件源及 Mod 的共同契约，对照公开请求与内层实际发送证据。
- 复跑主会话普通工具续轮，核对搜索专用状态关闭后的原会话归属。
- 对照 `7f7c5966` 说明行为差异，提供可独立复核的证据位置和运行命令。
