# 启动失败调查

## 生产事实

请求 `4d4f0e6a-8949-4df0-b840-509e81b4d887` 为模型提交前的原生启动失败。UTC 00:51:20.767 写出 direct session.start hook skipped，00:53:15.623 才由网关结束。120.149 秒耗时的直接原因是发送器仍等待缺失的 direct ready。

失败原生档案 `2f4e11a6-be3d-49b3-bd8b-9c6c18a7e0a6` 的 `policy-limits.json` 于 00:51:21.076422 写入；stamp 于 00:51:21.100422 写入。策略 SHA256 与前一成功档案 `bb614292-9703-4cd4-9f4b-01a01b1e1baf` 相同。策略未声明 allow_web_fetch 禁用。该事实排除了这份缓存中的永久联网禁用，提示启动时存在尚未完成的策略加载。

后续请求在前次结束后 41 毫秒开始，16.297 秒成功。该先后关系来自两笔不同的公开请求，不代表桥内自动重试。

## 隔离复现

原版 CLI 2.1.293 / 2.1.321、正式 Mod、合成凭据、本机组织策略与 Docker `--network none`。证据目录 `.deploy/v2-startup-wait-20261202/`。

| 场景 | 实测事实 | 证据 |
| --- | --- | --- |
| 正常启动 | 双版本均取得 direct ready 与 session ready | healthy-2.1.293.json、healthy-2.1.321.json |
| 回调连接断开 | 原始 ECONNRESET 被统一 catch 改写为“当前模型请求的受管直发校验失败”；CLI 保持存活 | connection-closed-2.1.293.json |
| 组织明确禁用联网 | 两个启动钩子被拒绝；原始原因是组织禁用 | policy-denied-2.1.293.json |
| 策略返回延迟 6.5 秒 | 原始原因是组织策略尚无法验证，两个启动钩子先被跳过，策略稍后成功保存 | policy-delayed-2.1.293.json |
| 独立文件失败通知 | 双版本保留 ECONNRESET 原因并写入私有文件，约 1.4 秒观测到通知 | connection-closed-file-2.1.293.json、connection-closed-file-2.1.321.json |
| 策略未就绪时的独立通知 | 双版本保留官方“组织策略尚无法验证”原因，分别在启动后 6.853 / 6.960 秒观测到文件 | policy-delayed-file-2.1.293.json、policy-delayed-file-2.1.321.json |

原版 293 内置 `awaitColdStartVerdict` 等待上限为 5000 ms；超过后启动继续，插件网络仍依据官方组织策略。此行为解释了延迟策略场景的钩子失败。

官方事件 matcher 支持字段上的 RegExp。把原本的 api.anthropic.com 域名判断作为 HTTP hook 的注册匹配后，模型 hook 的 catch 不再改写本机回调错误。双版本已在上述私有文件通知中取得 ECONNRESET 和组织策略未验证的原始原因。

## 根因结论与不确定性

- 已确定：本地统一 catch 覆盖了非模型 HTTP 错误；启动就绪等待遗漏显式失败通知；内层 120 秒等待与外层首字节截止竞争，造成长等待与提交状态未知。
- 高度吻合现场的触发路径：组织策略响应越过原版 CLI 的冷启动等待窗口，启动回调先被官方策略门控拒绝，随后策略落盘。
- 生产首错在旧 catch 中已经被替换。当前历史材料缺少具体底层错误码，连接重置仍属于可能原因。实际修复需要保留原始失败分类，覆盖两种已经复现的触发路径。

## Magpie 对照

## 代理路径核对

当前账号的代理 scheme 为 HTTP。网络容器使用本次 v1.50.11 账号镜像。普通网络上下文通过 `network-context.py` 的 passthrough 模式启动字节转发服务；`passthrough.py` 的 HTTP CONNECT 与 SOCKS5 建连函数每次调用 asyncio.open_connection。常驻的是转发进程，连接由调用方持有。

本次 V2 启动策略读取位于 `tui_direct._policy_response`：每次启动一个 curl 进程，显式 HTTP/1.1 和 Connection: close，经当前账号代理读取固定路径。该查询按次建立连接，池化连接重用不属于当前实现。V2 模型 HTTPS 连接继续由原生 CLI 持有。

线上两次受控探测的 TCP 建连约 0.138 秒，CONNECT 与 TLS 完成累计分别 0.424 / 0.437 秒，每次 new_connections=1。探测使用了账号容器的磁盘凭据副本，返回 HTTP 401，因此只将本次数据用于建连阶段观察。该结果不代表正式 V2 的当前凭据或策略成功读取时延。证据为 `.deploy/v2-startup-wait-20261202/proxy-timing.json`。

代理、目标 TLS 及上游策略接口的偶发延迟仍属于候选触发因素，需结合具体失败请求的阶段记录定位。HTTP 连接池调整属于独立产品范围。

## Magpie 对照

核对提交 `156725f8a20d3e22ba1d36a4f2cb5e932c26d965`。

- `internal/claudetui/tui.go:47` 定义 ReadyWait=45 秒；`ready()` 同时观察提示行、工具就绪、退出和等待截止。
- `internal/gateway/claude_subscription.go:1457` 先初始化，错误保存原因并终止；`tuiInitWait=ReadyWait+2*controlWait` 为 65 秒。
- `internal/gateway/claude_subscription.go:946` 分开处理等待就绪失败与存档加载失败，后者可完整历史重建。
- `internal/gateway/claude_tui_start_test.go:44` 覆盖慢启动、挂起和存档加载失败的启动次数。

Magpie 的 PTY 初始化机制与本项目 Mod 回调不同。采用其阶段和失败处理；本项目通过官方 Mod 文件接口补充独立通知，保留现有业务传输与账号授权。
