# 官方 CLI 启动查询的客户端核对

## 核对范围

2026-12-02 读取本机已有的官方 2.1.293 和 2.1.321 打包程序中的 JavaScript 模块，定位请求接口、调用客户端与传输参数。该记录属于静态源码核对。实际 TLS ClientHello、ALPN 及连接复用命中需要另行采样。

程序位置：`.deploy/v2-team-diagnosis-20261201/cli/<版本>/node_modules/.bin/claude`。

| 版本 | 程序 SHA256 |
| --- | --- |
| 2.1.293 | `8968405e26db478af44eabc4635ab5ca557057b702a54460a59c13e1b253e978` |
| 2.1.321 | `426c33815ca6645a772f722fbff10dbf2cbdb124a8aeab733c1365dbf8bbf61f` |

两份程序均包含 Bun 文件系统中的打包模块。请求客户端使用 CLI 内置 Axios，具体混淆名称随版本变化。

## 请求落点

| 接口 | 2.1.293 | 2.1.321 |
| --- | --- | --- |
| `/api/claude_code/policy_limits` | 策略客户端 `Ue` 调用 `kt.get(e.endpoint, ...)` | 策略客户端 `eMr` 调用 `Mt.get(e.endpoint, ...)`，显式 HTTP adapter，并包装 HTTPS 建连阶段 |
| `/api/oauth/profile` | `UVe` 使用 `kt.get(...)` | `gE` 使用 `Mt.get(...)`，包含请求期限包装 |
| `/api/claude_code/settings` | 设置读取使用 `kt.get(...)`，按原条件携带 httpsAgent | 设置读取使用 `Mt.get(...)`；所核对路径显式 HTTP adapter |

策略客户端保留认证头、条件请求、响应签名和取消等参数。HTTP 库与 TLS 后端属于不同层，实际握手需以具体二进制和配置为准。

## 可复核定位

以下为 JavaScript 模块在各官方程序中的起始字节偏移：

| 模块 | 2.1.293 | 2.1.321 |
| --- | --- | --- |
| 策略客户端实现 | 218941311 | 292738822 |
| OAuth 档案实现所在模块 | 206779231 | 286340428 |
| 托管设置实现 | 221194404 | 301249812 |

可用只读 mmap 搜索接口字符串及 `awaitColdStartVerdict()`，向前后寻找 NUL 边界定位模块，再搜索请求方法和 adapter 参数。

## 对路线的影响

- 官方启动读取的网络客户端位于 CLI 进程内。
- 本项目当前 `_policy_response` 逐次调用 curl，启动读取的 TLS 建立方是该适配客户端。
- 优先评估让官方 CLI 继续持有启动 HTTPS 的方案，并核对代理权限、组织策略加载及账号归属。
- 保持现有 curl TLS 栈的持久客户端和更换客户端作为独立候选，分别记录握手、HTTP 与连接生命周期差异。
- 性能优化与多节点迁移均核对真实连接的所有权，复用收益通过实际连接计数和同负载测量确认。

## 与 Magpie 订阅桥的区别

固定参考 yetone/magpie@eadb13f2e71e738e878b93021410f832b7f8cb1b。

- `internal/gateway/claude_subscription.go:872` 的 `claudeCLI.proxied` 为官方 CLI 选取代理环境，`startRun:1328` 在启动子进程时使用该环境。
- `internal/netproxy/bridge.go:108` 的 HTTPS CONNECT 分支建立 SOCKS 上游后双向复制字节，TLS 建立方继续是客户端。
- 由此可见，该启动链路保留官方 CLI 的原生启动读取。具体查询与缓存行为沿所用 CLI 版本及账号条件执行。
- 本项目 `tui-mod/hooks/opening-usage.cjs` 拦截官方 CLI 的三个固定 HTTPS GET，转至本机会话回调，再由 `_policy_response` 启动 curl。该适配路径改变了启动 HTTPS 的建立方。

参考：[Magpie CLI 代理环境](https://github.com/yetone/magpie/blob/eadb13f2e71e738e878b93021410f832b7f8cb1b/internal/gateway/claude_subscription.go#L866)、[Magpie CONNECT 转发](https://github.com/yetone/magpie/blob/eadb13f2e71e738e878b93021410f832b7f8cb1b/internal/netproxy/bridge.go#L108)。

代理子任务优先评估官方 CLI 保留启动 HTTPS 所有权的接入方式，并验证其与现有账号网络隔离和模型许可的衔接。

## 出站隔离与账号刷新归属

原始出站隔离的背景见 [完整 OAuth 文件和刷新归属](account-owned-refresh.md)。当时固定官方 2.1.293 的隔离实验确认，完整凭据文件中的 RT 会在临期或提前 401 时触发 CLI 自行刷新。账号层通过统一刷新锁、持久状态和原子文件发布维持同账号多个会话的一致性。

当前直发路径又要求 `DirectModel.connect` 在模型步骤已认领后才开放 CONNECT。启动读取早于模型步骤，这一条件构成了后续 curl 适配的直接背景。两项约束需分别保留各自目的。

本次静态核对的两个官方程序均使用以下默认配置：

| 用途 | 目标 | URL 在程序中的字节偏移（2.1.293 / 2.1.321） |
| --- | --- | --- |
| OAuth token 交换 | `https://platform.claude.com/v1/oauth/token` | 204470102 / 283178671 |
| 策略、档案与托管设置读取 | `https://api.anthropic.com` 下的三个固定 GET | 见上文请求落点 |

实际部署基线的 `services/gateway/src/service/oauth.rs:15` 定义相同 token URL。以上为所核对构建的默认目标，版本升级和目标配置变化需要重新核对。

优先验证的方向是由官方 CLI 持有启动 HTTPS，同时让账号层继续独占刷新，并保留模型逐请求许可。CONNECT 层只观察目标主机和端口；启动 GET 与 Messages POST 共用 API 主机，直接按该主机放行会同时开放模型通道。请求类型与许可需要在加密前建立可靠归属，连接复用后的后续请求也需要沿原模型许可核对。

正式规划需包含固定 CLI 双版本、临期、到期、提前 401、同账号多进程、同源连接复用、取消与代理失败的隔离验收。检查 OAuth 夹具实收、原 PID 凭据轮换和真实模型发送计数。该改动可作为 Rust 迁移前的独立工作项；具体接入方案及兼容结果待正式设计和实验确定。
