# 研究依据与问题清单

## 用户范围决定

2026-12-02 用户原话：

> 是的我觉得应该这样。这个就新建一个任务吧。然后联代着之前参考magpie的优化内存和CPU的处理办法，还有我们观察到的一些性能问题。新建一个任务一起来处理，不新建子任务。迁移rust暂缓。

本任务为独立的单一规划记录。当前 Python 内核的生命周期、JSON 和历史优化并入本任务；Rust 迁移保留暂缓决定。账号代理的资源复用为同一任务范围，上游 Session 池保持独立归属。

## 证据来源与基线

- 现场与原始分析：[原路线证据](evidence-and-decisions.md)。采样来自中央控制端通过既有节点身份只读访问德国节点。
- 官方客户端、固定程序摘要和模块定位：[启动客户端核对](official-startup-client.md)。
- RT 归属与完整文件：[账号独占刷新实验](account-owned-refresh.md)、[文件凭据轮换实验](claude-v2-file-probe.md)。
- 同期在途修复：[启动长等待与 409 恢复需求](../../12-02-claude-v2-startup-wait/prd.md)。

已采样部署为 v1.50.11，已加载内核为 `e9b60ab4ba0ee3b40f1ead0aeb0dc73405669951c8ac05e4a0118b03bae56de8`。`tui_session.py`、`tui_direct.py`、`tui_cold_history.py` 与 `.deploy/v2-tool-continuation-20261201/source/images/account/` 中的冻结副本摘要一致。主检出曾落后于该部署源码，正式设计和实现先取得当时的权威版本并衔接在途修复。

以下源码路径均相对上述冻结副本。工作进程与 mux 的实际路径为 `images/account/tui_kernel_worker.py`、`images/account/tui_kernel_mux.py`。

## 已观察到的问题

| 编号 | 事实与证据边界 | 需求归属 |
| --- | --- | --- |
| P1 | UTC 2026-12-02 01:45:39，Python worker PID 2111313 RSS 为 1,531,112 KiB，独占匿名驻留约 1,518,084 KiB；另一账号同类空闲进程 RSS 为 38,232 KiB。01:50:32，匹配的 CLI 子进程结束后，worker 仍为 1,508,968 KiB RSS，六秒采样保持该值。活对象残留与分配器保留的占比待堆分析。 | R4、R6、R10 |
| P2 | 两个 CLI 子进程样本分别约 458 MiB 和 391 MiB RSS。CPU 短时样本约为单核 7.86% 和 3.6%，worker 同期约 0.98%。进程共享页与不同采样窗口需要单独解释；持续负载的 CPU 成本尚待统一测量。 | R4、R5、R10 |
| P3 | `tui_kernel_mux.py:299` 的 `_reap` 只选择旧版本且无用户的 worker，活动版本持续保留。`tui_kernel_worker.py:44` 的 `_retirable` 已核对连接、driver 空闲与有效后台授权。 | R4、R5 |
| P4 | `tui_session.py:455` 的 `chunk_reply` 先编码判断大小，短回复随后由 HTTP 回调再次编码。`tui_messages.py:368` 的 `history_digest` 先构建整份规范化历史再序列化。 | R7 |
| P5 | `tui_direct.py:603` 的 `_Projection` 持有 handle；DirectModel 保留 projection。`tui_session.py:1609` 的预留持有原始正文，`:1763` 的 close 解除 actor.claim。仍需按实际消费者分析投影、正文与历史的终态持有链。 | R6 |
| P6 | `tui_direct.py:82` 的 `_policy_response` 每次启动 `/usr/bin/curl`，设置 HTTP/1.1 与 `Connection: close`，读取三个固定启动 GET。重复创建子进程与 TCP／CONNECT／TLS 的成本均需测量。 | R1、R8 |
| P7 | 同期任务记录过启动 hook 报错后约 120 秒才结束，而下一请求约 16 秒完成。另一个窗口的代理探测中，TCP 到 TLS 完成累计约 0.424／0.437 秒，HTTP 为 401；这些数值只支持建连阶段观察。 | R1、R8、R11 |
| P8 | 完整凭据文件触发过官方 2.1.293 自主刷新。出口拒绝控制实际 RT 交换；内部刷新分支、拒绝后的重试和等待需要分别测量。 | R2 |

## 现有机制与优化边界

- `tui_session.py:963` 的 `_publish` 已按单批 SSE 形成背压，输出积压分析沿该机制继续。
- `SessionDriver` 已有共享容量、压力回收及工具归属。实际驻留还包含等待工具等状态，应与请求并发分别统计。
- `tui_kernel_worker.py` 的空闲判断还考虑父会话结束后仍有效的后台 Agent 授权。只观察 Claude 子进程数量不足以决定回收。
- 公开响应重读、原工具续轮、冷历史及恢复需要各自的数据。终态清理以最后一个业务消费者结束为边界。
- 历史摘要参与归属校验，分块编码保持原规范化 JSON 字节流和散列语义。缓存和签名敏感的业务正文沿现有合同对照。

## Magpie 的固定参考与适配方向

固定参考 `yetone/magpie@eadb13f2e71e738e878b93021410f832b7f8cb1b`。借鉴归属如下：

| 来源 | 已核对的机制 | 在本项目中的规划 |
| --- | --- | --- |
| [claude_rss.go](https://github.com/yetone/magpie/blob/eadb13f2e71e738e878b93021410f832b7f8cb1b/internal/gateway/claude_rss.go) | 回复边界检查进程 RSS，超预算时保存会话并释放 CLI，下轮原生恢复。 | 评估可恢复 CLI 的回收，并将安全回收思想扩展到完全空闲的高内存 Python worker。worker 扩展属于本项目方案。 |
| [claude_room.go](https://github.com/yetone/magpie/blob/eadb13f2e71e738e878b93021410f832b7f8cb1b/internal/gateway/claude_room.go) | 根据内存约束计算进程名额，优先释放空闲进程，退出过程继续占用名额。 | 衔接现有节点／账号容量机制，研究真实驻留与资源预算，按本项目恢复能力决定回收边界。 |
| [term.go](https://github.com/yetone/magpie/blob/eadb13f2e71e738e878b93021410f832b7f8cb1b/internal/tuidrive/term.go#L201) | 终端屏幕历史超过 256 KiB 后保留末尾 128 KiB。 | 核对本项目实际保留的终端、诊断及响应缓存对象，按用途确定生命周期与预算。业务正文和工具历史维持完整语义。 |
| [tui.go](https://github.com/yetone/magpie/blob/eadb13f2e71e738e878b93021410f832b7f8cb1b/internal/claudetui/tui.go#L1291) | 将长输入中段作为大块粘贴，减少终端重绘成本。 | 本项目正文主要经 Mod 交付，先核对真实输入和重绘成本。该策略的适用性由测量决定。 |
| [claude_subscription.go](https://github.com/yetone/magpie/blob/eadb13f2e71e738e878b93021410f832b7f8cb1b/internal/gateway/claude_subscription.go#L866)、[bridge.go](https://github.com/yetone/magpie/blob/eadb13f2e71e738e878b93021410f832b7f8cb1b/internal/netproxy/bridge.go#L108) | 给官方 CLI 传代理配置，CONNECT 双向复制字节，HTTPS 由原客户端持有。 | 启动读取恢复 CC 原生 HTTPS，继续保持账号代理与多节点归属。 |

及时释放 projection／handle／正文、减少重复 JSON 和历史分块来自本项目代码分析。

## 启动 HTTPS、刷新和模型许可

官方 2.1.293、2.1.321 的默认刷新地址均为 `https://platform.claude.com/v1/oauth/token`；三个启动 GET 使用 `api.anthropic.com`。固定程序摘要及定位保存在前述客户端核对中。Gateway 的 `services/gateway/src/service/oauth.rs:15` 定义相同刷新地址。

当前 `opening-usage.cjs:7` 捕获三个官方 HTTPS GET 并改成本机 HTTP，再由 curl 建立上游 TLS。`tui_direct.py:421` 的 CONNECT 要求模型步骤已认领。新方案需恢复 CC 的启动 TLS，同时保留刷新出口限制与模型逐请求许可。

CONNECT 只提供目标主机和端口；启动 GET 与模型 POST 共用 API 主机。设计需核对加密前的请求归属、真实连接绑定及复用后的后续请求，保持进程、账号、预留与期限一致。单纯扩大主机 CONNECT 许可会开放额外模型通道。

分别记录三项行为：CC 内部进入刷新分支、受管出口拒绝刷新连接、OAuth 接收端实际收到 RT 交换。通过出口隔离实现第三项为零。对前两项的抑制方式、等待成本及原进程凭据更新行为需要固定 CLI 实验。

## 后续技术研究与验证

- [ ] 固定新的权威源码和组件版本，衔接已有启动长等待及 409 恢复任务的修改。
- [ ] 在隔离网络和合成凭据下验证 CC 原生启动 HTTPS、刷新出口限制与逐请求模型许可，覆盖两个 CLI 版本、同源连接复用、提前 401 及取消。
- [ ] 对高内存 Python worker 取得代表性的对象生命周期和分配证据，区分活对象持有与分配器高水位，评估释放与空闲回收的各自效果。
- [ ] 建立空闲、冷启动、热续轮、长历史、并发父子代理及持续负载的对照，分别测量总 CPU、峰值／空闲后 PSS、连接与文件描述符。
- [ ] 核对当前 CLI 的原生连接复用能力和代理类型；选择能保持 TLS 所有权、错误传播和归属的复用方案，以实际建连次数验收。
- [ ] 依据节点及 cgroup 预算形成回收策略，验证等待工具、有效后台授权、新请求到达和回收之间的竞争。
- [ ] 形成 `design.md` 和 `implement.md`，明确模块修改、资源阈值依据、验证命令、兼容及回退，再进入正式实施交接。

当前记录提供已确认需求、已有证据与研究入口。技术草案和实施顺序已分别写入 [design.md](../design.md)、[implement.md](../implement.md)。原生 HTTPS 的授权接入细节、刷新尝试抑制方式、资源阈值和具体复用选型待上述实验后收敛。

## 技术概览补充核对

- `_Reserved.close:1763` 已在普通终态且没有待续工具时结束 CLI。新增回收重点为完全空闲仍高 RSS 的 Python worker，等待工具 CLI 的治理继续衔接现有 checkpoint 和压力回收。
- `tui_session.py:1449` 在最终批次交付前读取 `projection.final_usage()`，投影清理需要覆盖这一消费者。
- `build_tui_kernel.py:9` 的 HOST 集合包含 worker、mux、admission，活动版本 worker 回收涉及账号宿主制品。
- 2026-12-02 对 64 组合成历史执行独立规范化编码对照，逐消息、相同 JSON 参数并依次更新 SHA256 的结果与原整份 JSON 编码一致。样例覆盖中文、非 BMP 字符、转义、嵌套缓存标记、大整数与有限浮点；该结果属于算法方案研究，真实模块和跨层历史归属继续按任务验收。
