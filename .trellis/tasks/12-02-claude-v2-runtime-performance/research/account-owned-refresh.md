# 完整 OAuth 文件和刷新归属

## 现状证据

- 固定版官方 2.1.293 在 V2 的模型回环位于 127.0.0.1 且凭据文件含真实形状的合成 RT 时，仍会单独访问 OAuth token endpoint。剩余 120 秒与上游提前 401 均用文件里的旧 RT 发 refresh_token grant。夹具返回新 AT/RT 后，两者写入原文件，CLI 发出新 AT。
- AccountService 现在持有账号级 OAuth 刷新锁及持久 CAS。成功返回时按同一个旧账号版本条件更新 AT、RT、过期时间。现有长期归属流程在必要时记录刷新结果未知，防止原 RT 被自动重新消耗。[账号刷新](../../../../services/gateway/src/service/account.rs#L2663)
- 官方代理合同支持 HTTP_PROXY、HTTPS_PROXY 与 NO_PROXY。固定构建的 OAuth 地址有批准名单。受管 V2 可以在既有回环保护范围形成独立账号端刷新路径。[Claude Code 网络配置](https://code.claude.com/docs/en/network-config)

## 隔离实验

使用签发版账号镜像、固定官方二进制和合成值。容器没有外部网卡，OAuth 主机解析到容器内带实验 CA 的 HTTPS 夹具，模型端是独立的本机 HTTP。对照组确实用同一份合成 RT 在夹具上成功刷新。配置 CLI 外部请求经过只拒绝连接的本地代理后，核对 OAuth 服务器实收、CLI 文件状态及模型回环。

| 场景 | OAuth 服务收到 CLI 刷新 | 凭据文件和模型回环 |
| --- | --- | --- |
| 完整文件且剩 120 秒，对照 | 1 次 | CLI 写入新 AT 和 RT，回环使用新 AT |
| 完整文件且剩 120 秒，限制外部转发 | 0 次 | 原 RT 保留，模型回环仍用账号发放的 AT |
| 完整文件的 AT 已过期，限制外部转发 | 0 次 | 原 RT 保留，CLI 仍尝试带旧 AT 发往模型回环 |
| 完整文件的有效期未到，模型端拒绝 AT，限制外部转发 | 0 次 | 原 RT 保留，CLI 重试回环。产品仍须以预留保障实际模型只投递一次 |

叠加本地代理时也验证了完整文件轮换。Read 已进入等待后，夹具按账号侧原子发布新 AT、RT、到期时间。旧 AT 尚有效和已经过期的两种情形都在原 PID 上用原工具 ID 和新 AT 完成了回环，文件保留账号发布的新 RT。结果在 /tmp/flower-official-cli-rt.pGTS4vRp/account-tool-results.jsonl。

以上验证的是固定 CLI 的 OAuth 与回环网络路径。产品验收仍需覆盖真实 Sender 上游、账号锁、运行权限、失败路径和全链路回执。原始结果在 /tmp/flower-official-cli-rt.pGTS4vRp/account-owner-results.jsonl。
