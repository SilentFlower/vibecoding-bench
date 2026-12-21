# Claude V2 启动联网与资源优化技术设计

## 状态与基线

用户在 Brief 和技术概览展示后明确批准开工，并要求保持原功能、避免过窄校验及与另一修复窗口冲突。目标和验收以 [prd.md](prd.md) 为准。实现继续使用 Python；Rust 迁移暂缓。

实施目录为 `.deploy/v2-runtime-performance-20261202/source/`，分支 `perf/v2-runtime-resource`。已承接另一修复窗口最终提交 `87c7a4f030f775ba8c8bab18615e8d266e4c512b`，新增差异单独维护。下列路径相对该源码根；初始源码定位参考 v1.50.11，具体行号以实际检出为准。

原生 Agent／CONNECT 绑定已在固定 2.1.293（Bun 1.4.3）及 2.1.321（Bun 1.4.4）运行时完成隔离验证。worker 预算复用现有 `TUI_PROCESS_MEMORY` 的 256 MiB 固定运行份额，真实高驻留回收与同版重建已验证。

## 1. 启动 HTTPS：请求授权与 TLS 转发分开

### 现有入口

- `images/account/tui-mod/hooks/opening-usage.cjs:7` 包装 `https.request`，把三个固定 GET 改为本机 HTTP。
- `images/account/tui_direct.py:82` 的 `_policy_response` 运行 curl，建立上游 TLS。
- `DirectModel.connect:421` 只为已取得模型许可的步骤开放 CONNECT。
- `images/account/tui-direct-mod/hooks/engine.js` 和预加载中的 `Bun.FetchSession` 已在加密前核对模型步骤与提供方正文。

### 实际数据流

1. 保留受信预加载对三个官方 GET 的识别，将当前“代发真实 HTTP”的职责调整为“取得启动读取许可”。许可校验沿现有 actor、实际 CLI peer、私有 bearer、当前 AT、原预留与期限。
2. 启动读取使用独立的连接授权域，由 CLI 内的 HTTPS 客户端建立 TLS。在 Agent 建连适配点将启动授权绑定到当前 actor 的本机 CONNECT，并与模型通道区分。内部许可只在本机控制和代理通道使用。
3. 启动 Agent 的请求入口逐次核对固定 GET，复用连接上的后续请求接受同样检查。启动与模型的连接资源分别管理。
4. 本机代理使用同账号 `launcher.direct_proxy` 和既有 `open_upstream`，转发 TLS 字节。组织策略、档案、托管设置的响应直接由原 CLI 解析与缓存。
5. 模型继续经过 `turn.step`／`permit` 或 293 的进程传输回执路径取得逐请求许可。已有响应旁读、签名修复及恢复授权按原步骤收口。

只按 API 主机扩大 CONNECT 权限会同时开放模型通道，具体适配必须同时验证请求类型、连接授权和每次模型提交。启动 Agent 的复用规则先于模型连接复用单独验收。

### 实际私有协议与兼容

- `startup-https.cjs` 在 `Agent.addRequest` 中逐请求领取许可；三个既有回环 GET 增加 `X-Flower-Startup-Permit: 1`，保留原 AT 与 actor 私有认证。
- `DirectModel.policy` 核对现有归属和期限，返回 `{tunnel_bearer: string}`。原模式继续读取真实回复。新预加载和 DirectModel 同属已校验的不可变内核包。
- 启动 CONNECT 使用 `Proxy-Authorization: Bearer <tunnel_bearer>`；本机代理仅为原 CLI 与原账号代理开放 API 目标。私有授权止于本机出口。
- HTTPS Agent 的复用键包含原 TLS 选项与代理许可代次。普通 AT 轮换继续逐请求核对；代理配置变化轮换许可并关闭旧空闲连接，在途请求沿原通道收尾。
- 两版官方运行时已验证证书校验、原请求路径及查询参数、真实响应、ETag／304、可选 404、取消、许可拒绝、代理换代及本机入口更换。许可等待与异步 CONNECT 握手两阶段的取消均会结束本机连接；握手交接后清理原请求引用，长期 TLS 只保留连接选项。

已有 curl 控制通道在旧组件兼容期按原协议工作，新预加载和 DirectModel 随同一不可变内核交付。新路径出现错误时交付该次真实失败，实际已提交的请求沿原执行状态处理。

## 2. 凭据刷新：账号层执行，CLI 出口控制

保留 `AccountService` 的账号刷新锁、RT 消费持久状态和同账号凭据更新。`tui_sender_launch.py` 的 `publish_oauth_file` 继续在启动与工具续轮前原子发布当前凭据。

CLI 的直接网络连接继续受 `tui_guard.c`／`tui_connect.c` 约束，仅进入本 actor 的本机出口。默认 OAuth token 目标 `platform.claude.com` 的连接由该出口拒绝；固定版本及目标配置变化时重新核对实际刷新路径。启动 GET 的独立许可限定于原 API 目标。

对 CC 内部刷新分支、出口拒绝和 OAuth 接收端的真实交换分别计数。验收要求 CC 实际对外交换为零。内部刷新尝试的抑制以固定 CLI 的认证错误、文件重读和重试行为为依据，先测量本地拒绝后的等待，选择能够保持原进程续轮的处理方式。

## 3. Python worker：复用现有空闲证明和竞争保护

`tui_kernel_mux.py:299` 的 `_reap` 目前回收旧版本。扩展为同时处理达到驻留预算的活动版本 worker，复用现有监护循环与 `Worker.retirable()`：

1. 在 mux 锁内选择 `users == 0` 的候选，冻结 worker 对象、`serial`、进程身份和当前代次。
2. 在锁外读取其 RSS 并取得 `_retirable` 的完整空闲证明。该证明覆盖 source 连接、driver 会话和有效后台 Agent 授权。
3. 重新持锁核对对象、代次、`serial` 和用户数；期间出现新租约时使本次回收失效。
4. 从可分配集合移除候选，在锁外按现有 `Worker.close()` 关闭通道并等待退出。`watcher` 按实际退出调用 `admission.forget_worker`。
5. 下一请求由 `_lease` 启动同版本新 worker，持久 owners 与工具回执继续由原库管理。

回收预算复用 `TUI_PROCESS_MEMORY`。该份额已用于现有 sender 固定开销及进程准入；空闲基线约 34～38 MiB，高驻留样本约 1.44 GiB。采样仅限父进程仍拥有的 Popen 子进程，并在读取前后核对其退出状态，避免退出与 PID 复用污染采样。进程完全空闲后才按该预算治理驻留。

## 4. CLI：沿现有终态与可恢复回收路径治理

`_Reserved.close()` 已对普通终态且无待续工具的会话执行 `actor.abort()`。本项新增收益重点是高驻留 worker，以及已有等待工具进程的资源预算和恢复边界。

CLI 的 RSS 观察纳入原会话生命周期与 `SessionDriver` 的容量机制。需要回收等待工具进程时，继续复用 `_relieve_pressure`、回执 checkpoint 和 `_retire`，核对已交付工具、子代理依赖和可恢复证明。进程实际退出后归还名额。保留原 PID 的活跃工具续轮与确需新 PID 的原生存档恢复分别验收。

Magpie 的轮次边界回收提供参考。其数值和工具等待策略需要按本项目恢复能力适配。

## 5. 临时数据：在最后一个消费者结束后清理

`_Projection` 持有 handle，handle 持有原始正文与提供方参数；DirectModel 还可能持有签名修复正文和历史。清理接入预留终态、事件生成器结束及 actor 退出路径：

- 投影清理核对 `projection.handle` 与当前结束的 handle，防止旧请求清理新轮状态。
- `events()` 在交付最终批次前仍会读取 `projection.final_usage()`；清理安排在该消费者结束后。
- 原始正文、许可分段与签名修复副本在对应比较、修复和回执交付结束后释放。异常路径按原执行状态完成消费者收口。公开消费者结束与 actor 退场形成两个清理条件，退场先保存工具中断证明；`retired` 与清理判定在同一 actor 锁下排序，兼容两种到达顺序。
- 长期保留的工具账本、原响应重读与恢复档案维持原归属，临时副本按用途单独退出生命周期。

先使用合成代表负载观察对象持有和分配高水位，再对照终态释放及完全空闲回收的各自效果。

## 6. JSON 与历史：消除整份重复中间表示

### 短回复编码

`_Actor.chunk_reply()` 已完成一次 JSON 编码，HTTP 回调随后再次编码。调整这两处内部交接，让短回复直接写出首次编码的 UTF-8 结果；大回复沿既有回复票据和片段信封交付。保留当前切段和 `next` 的字符位置语义。

### 历史摘要

`history_digest()` 改为逐消息构造原规范化视图，使用相同 JSON 编码参数把数组边界、分隔符及各消息编码片段依次送入 SHA256。直接内容块的 `cache_control` 排除规则、字段排序与 UTF-8 编码保持一致。

64 组合成历史的编码对照已确认该方案得到相同 SHA256，覆盖 Unicode、转义、嵌套内容与有限数字。正式验收继续对照现有函数、合法大历史和网关归属结果。

### 历史原子写盘

`ColdHistory.import_session()` 与 `_transcript()` 当前构造整份字符串。历史记录按行生成，并在工作区历史发布接口中接受分块内容；底层复用 `runtime_files.atomic_text` 的目录 FD、临时文件、fsync 和原子发布语义，增加流式写入能力。

变更按 `tui_cold_history.py`、实际历史发布调用方、`services/orchestrator/runtime_files.py` 的完整调用链同步，保留 `replace=False`、权限与原档案复用条件。宿主通过 `ATOMIC_TEXT_PARTS_PROTOCOL=1` 明确支持文本片段；旧宿主继续接收原完整文本，保持热核滚动兼容。正文、签名与缓存前缀对照原字节或原协议要求。

## 7. 账号代理：优先复用 CLI 内的 HTTPS 连接

启动读取的持久连接由 CC 内的 Agent 管理，节点代理维护对应字节隧道。资源按节点、账号、环境代次、代理配置、目标和用途隔离。

普通 AT 轮换在每个请求上核对认证。代理认证、线路、环境代次和节点归属变化触发旧资源排空及替换。先记录冷连接、实际复用命中和失效恢复，再决定是否增加预连接。

`passthrough.py` 已用 asyncio 转发字节，`tui_direct._relay` 当前每次 CONNECT 调用 `asyncio.run`。本机空执行器对照为约 107 微秒／次，账号连接的实测路径已有数百毫秒握手成本。本轮交付原生 HTTPS 复用，保留现有转发执行器和短控制回调并发服务方式；额外线程池与预连接的收益需单独测量。

## 8. 制品、兼容与回退

`build_tui_kernel.py:9` 将 `tui_kernel_worker.py`、`tui_kernel_mux.py`、`tui_kernel_admission.py` 定义为 HOST 模块，热内核包排除这三项。因此活动版本 worker 回收涉及账号镜像内宿主代码，发行计划需要同时包含对应平台模块。

预加载、DirectModel 和历史模块属于内核制品范围；受管直发插件还关联发行策略中的 hook 摘要。实施中按实际变更刷新制品、能力协商与兼容核验。在途工具继续原绑定，新请求按受信选择启用新能力；回退前核对旧版本能力和仍活动的会话。

## 9. 验证与交付证据

先使用合成凭据、本地 HTTPS 服务和隔离 CLI 环境，分别计数启动读取、CC 刷新尝试、实际 OAuth 交换、模型提交、工具执行及恢复。性能对照覆盖冷启动、热续轮、长历史、父子代理并发、持续负载及结束后的固定观察窗口。

按进程和账号分别报告总 CPU 时间、RSS／PSS、连接、线程、文件描述符、首帧延迟、吞吐与恢复成本。双节点覆盖账号迁移、代理变化和节点故障。具体执行顺序见 [implement.md](implement.md)，研究来源见 [research/findings.md](research/findings.md)。
