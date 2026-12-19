---
applies_to: [services/runtime/**]
triggers: [本地池启动诊断, 测试专用TLS最终采集]
---

> 本文源码路径及命令以 `services/runtime/` 为工作目录。

# 本地池启动诊断与测试采集合同

## Scenario: 测试专用 TLS 最终采集与池 Messages 验证

### 1. Scope / Trigger

- scripts/test-pool.ts 在测试链路中采集 CC 原生最终出站，再向明确的 Messages 池转发；报告字段 ccFinal 不扩展生产 CaptureStage，也不自动开启内置验证器的 nativeFinalCapture 能力。
- 复用已接纳的官方/精简二进制、Engine、RequestTrace 和 Redactor，不修改原生运行时、CC 目标、生产 EngineConfig 或数据库；池响应不能作为 Anthropic 鉴权或缓存命中证明。

### 2. Signatures

- bun run test:pool --binary <已登记文件> --output <新目录> [--serve <回环端口>]：缺省离线假池；控制端和假池处于独立无外网空间。
- bun run test:pool --live --pool-env <受保护文件> [--live-run <ID>] --binary <已登记文件> --output <新目录>：显式有界真实验收。
- bun run test:pool --report-only <报告目录> --serve <端口>：宿主只读查看；bun run test:pool:page <报告目录>：无外网浏览器验证，不运行模型场景。
- scripts/testing/pool-common.ts 统一定义 PoolConfig、BodySample、ForwarderFrame、DriverFrame 及解码器；pool-report.ts 定义 schemaVersion=1 的 PoolReport/PoolCaseReport。
- loadPoolConfig(path): Promise<PoolConfig>；validatePoolConfig(config): void；poolLedgerName(runId='first-run'): string；poolProxyEnvironment(env, live): Record<string,string>。

### 3. Contracts

- 配置文件为不超过 64 KiB 的普通文件，group/other 无权限，只解析赋值、不执行 shell。只读 CCRB_TEST_POOL_BASE_URL/API_KEY，兼容 PROJECT_REQUESTER_BASE_URL/API_KEY；来源冲突拒绝，模型/fallback 字段不读取，模型固定 deepseek-flash。
- Key 仅支持 4–4096 位 ASCII 字母数字及 ._~-。含引号、反斜杠、Unicode 等不支持格式在宿主与 Node 初始化时拒绝，避免 JSON 转义绕过字面脱敏；错误说明不回显 Key。此限制属于测试工具，不改变生产凭据合同。
- 真实目标必须 HTTPS；离线只允许回环 HTTP(S)。拒绝 URL 凭据/query/fragment 及 Anthropic/Claude 域名（含末尾点）；/v1 只拼接一次，保留原生 /v1/messages 查询串，不转换 OpenAI 协议。
- CC 驱动另处于仅 lo 的网络空间，独立 HOME/config、合成 Key、遥测 off，环境只有 HOME/LANG/PATH。CONNECT 仅接受 api.anthropic.com:443，固定接入权限 0600 的 Unix socket，不解析或直连该公网目标；启动自检实际拒绝普通 HTTP 和错误 CONNECT。
- 宿主独立 Node TLS 接收端保留实收 rawHeaders、实体正文和 HTTP 版本，启动校验有序重复头。2 MiB 请求预算只用于有限 acceptance；手工模式不套用。只收完整 UTF-8 的 Messages 正文，先由宿主独立核验非零原生 CCH 后才允许第二段；核验不能补写或生成出站 CCH。
- 第二段只改目标、根 model、鉴权及传输字段，保留其余业务、合法扩展头与父子归因。删除原 CC/代理凭据、Cookie、连接级字段及 Connection 声明字段，重建 Host、长度和 x-api-key，逐项说明原因。
- 真实池 Node 可通过 --use-env-proxy 复用经校验的 HTTP_PROXY/HTTPS_PROXY/NO_PROXY；大小写来源冲突、URL 凭据及非 HTTP(S) 代理拒绝。离线不继承宿主代理，CC 驱动也不继承；Node 缺少该选项时启动失败，不回退绕过代理。
- 每轮最多三次、串行、max_tokens=128，池预算 30 秒、CC 45 秒，首错停止，不重试、重定向、换模型或删字段。默认账本 artifacts/pool-tls-forwarder-live-first-run.json 排他创建，发送前预留场景；新预算须显式选择 --live-run，ID 限 1–64 位 ASCII 字母数字/下划线/连字符且首位为字母数字，使用独立同前缀账本。已有账本不覆盖，不自动开启下一轮；缺失回执时预留数是次数上界。
- 报告分别记录 ingress、ccPrepared、ccFinal、poolPrepared、poolResponse、bridgeResponse。ccPrepared 是中间值；ccFinal 来自 Node TLS 实收；poolPrepared 是客户端组装参数，不能称为池端原始网络头。各段保留来源、表示、原始 SHA256、观测/保存长度及完整性，预览最多 1 MiB，完整响应继续流动并参与哈希。
- forwarding 分开记录 attempted、outcome、upstreamStatus、localStatus、failureCode/error。只有观测到池响应头才设置 upstreamStatus；否则它及 poolResponse 为 null，本地 400/502 只出现在本地转发状态与调用方响应。异常只保存白名单码及受控说明，响应表示始终为逻辑字节。
- 驱动日志 off，必要数据走私有管道交宿主二次脱敏后持久化，结束并关闭驱动后扫描专用目录。Node 和驱动的脱敏上下文按请求隔离，避免上一响应的敏感名称标志值污染下一请求预览。预览含脱敏标记时以原始哈希比对，不反向填充值、不为补证据重放。
- 响应 JSON/SSE 逻辑字节直接返回，删除不匹配解压后正文的长度、编码及连接字段；取消向池请求传播，原生进程退役。场景终态复用 RequestTrace，HTTP 200/EOF 不能替代完整 Messages 终态。
- 报告写入独立新目录；只读服务器仅在回环开放 index.html/report.json，动态文本统一转义，无推理入口，查看或刷新不初始化 CC、不新增模型调用。旧回执和原版/精简身份保持。

### 4. Validation & Error Matrix

| 条件 | 必须行为 |
| --- | --- |
| 配置/Key 格式不支持、rawHeaders 自检失败 | 受控启动失败，零池模型发送，不回显秘密 |
| 非 Messages 路径、损坏 UTF-8、超限、CCH 不符 | 拒绝/关闭连接或标记采集失败，不转发池，不用中间值填补最终采集 |
| 连接失败、池超时且尚无响应头 | upstreamStatus=null、poolResponse=null；本地 502 单列，无重试 |
| 池 401/429/500 或 3xx | 保留已观测状态/逻辑字节，3xx 不跟随，真实验收首错停止 |
| SSE error、缺少 message_stop | stream_error/incomplete；不得因 HTTP 200 判成功 |
| 主动取消或慢流超时 | 取消中止池转发并报告 canceled；超时报告 timeout/未完成采样，清理有界 |
| 秘密回显、跨片段、超过预览限额 | 脱敏预览，保留实际观测字节哈希；截断不阻塞完整响应 |
| 已有轮次账本、仅查看报告 | 不覆盖或重新推理；查看不暴露配置/证书/任意文件 |

### 5. Scenarios and Examples

- 正常：Claude 模型原生请求经 TLS 完成 CCH 后，仅第二段改为 deepseek-flash；真实 JSON/SSE 响应的逻辑字节 SHA256 与调用方一致，池模型名和输出不改写。
- 边界：调用方在 SSE 首片后取消，转发器 canceled、工作进程退役；这只证明本地转发已中止，不证明池内计费或后台执行已结束。
- 错误用法：把未收到池响应时生成的本地 502 写成 real_pool_response。正确做法：poolResponse=null，并显示 forwarding.localStatus 与受控诊断。
- 错误用法：复用整个运行批次的脱敏上下文，上一响应 allow-credentials=true 导致后续 stream=true 被遮住。正确做法：按请求建立上下文；历史预览保留原样，以原始 SHA256 验证请求差异。
- 错误用法：失败后删除账本自动再试或改用 Gemini。正确做法：保留原轮次及失败；明确新预算后才显式选择独立轮次，仍执行相同三场景与首错停止。

### 6. Tests Required

- tests/unit/pool-forwarder.test.ts：受保护配置、来源冲突、ASCII Key 格式、JSON/SSE 跨片段回显、哈希/截断、路径/模型映射、预算、轮次安全、私有帧解码、报告转义与文件白名单。
- tests/integration/pool-forwarder.test.ts → tests/pool/transport.test.ts：独立无外网空间内真实 Node rawHeaders、非法 Key 零请求、拒绝/超限、单次发送、HTTP 错误、重定向、背压、取消、超时、无池响应的本地 502、代理路由和跨请求脱敏隔离。
- 原版/精简分别跑 test:pool 离线矩阵，核对 CCH、头部/metadata/父子归因、仅根 model 改动、准备预览、凭据边界、取消退役及结束后的目录扫描。
- 显式真实验收独立记录三次上限、原始 CCH/哈希及 JSON/SSE/取消结果；失败保留实际结果，普通 test/typecheck/build 不访问真实池。页面验收覆盖桌面、390 像素、文本安全、三次刷新零推理及历史文件摘要不变。


## Scenario: 本地池启动诊断与双客户端故障隔离

### 1. Scope / Trigger

- 本地池尚未就绪时，证书、TLS 自检、私有通道、隔离代理及运行时校验的失败需要保留安全证据。启动诊断与模型转发诊断分开，不能用复跑成功回填历史根因。

### 2. Signatures

- scripts/testing/local-pool-startup.ts 定义 LocalPoolStartupDiagnostics、LOCAL_POOL_STARTUP_STAGES、LOCAL_POOL_STARTUP_CODES；decodeLocalPoolStartup(value: unknown): LocalPoolStartupDiagnostics 集中重建字段。
- LocalPoolStartupError(stage: LocalPoolStartupStage, error: unknown) 继承 BridgeError，保留 code=local_pool_startup、status=503，startup 为安全诊断；本地 CLI 沿已有受控 message 显示阶段和原因。
- ForwarderFrame.fatal 与 LocalDriverFrame.fatal 可选 startup: LocalPoolStartupDiagnostics；decodeForwarderFrame / decodeLocalDriverFrame 负责重建，旧帧仍兼容。
- PrivateProcessError.code 为 CHANNEL_TIMEOUT / CHANNEL_CLOSED / CHANNEL_TRUNCATED / CHANNEL_INVALID，不携带解码器原始异常。

### 3. Contracts

- 启动诊断只含 stage、failureCode。stage 固定为 unknown、workspace、certificate、forwarder_build、node、proxy_environment、forwarder_start、tls_listen、tls_probe、forwarder_verify、driver_start、driver_isolation、proxy_start、proxy_probe、driver_setup、runtime_verify。
- failureCode 只接受 LOCAL_POOL_STARTUP_CODES：明确检查失败、固定通道代码及有限系统/TLS 代码。系统/TLS 白名单为 ENOENT、EACCES、EPERM、EADDRINUSE、ECONNREFUSED、ECONNRESET、EPIPE、CERT_NOT_YET_VALID、CERT_HAS_EXPIRED、DEPTH_ZERO_SELF_SIGNED_CERT、UNABLE_TO_VERIFY_LEAF_SIGNATURE、ERR_TLS_CERT_ALTNAME_INVALID；未知原因统一 UNKNOWN。
- 解码后只返回两个固定字段，丢弃扩展字段。未知子阶段使用宿主已观测阶段；不得复制任意 cause、message、stderr、URL、头、正文或证书材料。fatal 的说明也重建为组件固定文案。
- TLS 接收端与隔离驱动在 ready 后清除启动标记；运行期 fatal 不附 startup，不能把已发送模型失败说明成“未发起池推理”。启动及自检仍为零模型调用，不增加重试或降低 TLS、环境、固定目标及原始头校验。
- 资源创建也纳入失败捕获；各项清理分别尝试，保存最初阶段和原因。宿主清理出现异常时附固定说明，不覆盖首错，也不推断资源已成功释放；驱动运行时构造失败仍须关闭已创建代理。
- TLS 原始头启动探针预算 5000 ms、宿主两类就绪等待各 10000 ms，均与模型 PoolConfig.timeoutMs 无关。构建既可能失败返回，也可能同步抛出，须用 try/await/catch 覆盖；不能只在返回 Promise 上接 catch。
- 双客户端验证共享合成 HOME/config/cwd，但使用不同 session；取消及关闭只操作对应终端进程组。排队请求断开与日志终态分开观测：日志会在串行队列轮到该请求时收口，模型发送和账本预留仍应为零。

### 4. Validation & Error Matrix

| 条件 | 诊断及行为 |
| --- | --- |
| 证书生成失败 / 构建失败 / Node 缺失 | certificate / forwarder_build 等实际阶段及固定检查代码，503，零模型 |
| TLS 验证、原始头不匹配 | tls_probe 及白名单 TLS 代码或 RAW_HEADERS_MISMATCH，不放行转发 |
| 等待超时、提前 EOF、截断或损坏帧 | 宿主已知阶段及对应 CHANNEL_*，不输出帧原文 |
| 隔离、目标拒绝、运行时校验失败 | driver_isolation / proxy_probe / runtime_verify 及固定代码，清理已创建资源 |
| 子进程没有诊断或未知代码 | 保留宿主阶段、UNKNOWN；不通过通用 message 猜测原因 |
| 清理自身也失败 | 其他清理仍尝试，原始阶段与原因保持，附固定清理异常说明 |
| 已发送请求取消 / 排队取消或退出 | 已发送最多一次且不重放；排队零发送；另一会话可继续 |

### 5. Scenarios and Examples

- 正常：独立初始化完成 TLS、隔离与目标拒绝自检；账本 reserved=0，首次业务前不启动模型 worker。
- 边界：子进程报告 `{stage:"tls_probe",failureCode:"CERT_NOT_YET_VALID"}`，宿主保留具体子阶段并返回安全 503；只有未知子阶段时才使用宿主等待阶段。
- 错误用法：为定位 503 落盘整个异常、私有帧或 stderr，或把 500 ms 模型预算当成启动探针截止。正确做法：只展示白名单证据，按实际启动预算和故障注入验证。
- 错误用法：过早阻塞第一个子代理，再等待其余 Agent 的权限辅助请求；单账号串行池可能因此无法完成场景准备。正确做法：先观测六个独立实际子代理均已发起，再以闸门触发故障；录制层必须传播断开，工装不能额外施加默认空闲截止。

### 6. Tests Required

- tests/unit/local-pool-startup.test.ts：未知降级、直接代码与嵌套 cause 区别、旧 fatal 兼容、敏感扩展字段丢弃，真实管道 EOF/截断/格式/超时。
- tests/local-pool/startup.test.ts 与 tests/fixtures/local-pool-startup.ts：十一种故障、各自下一独立启动、四实例并发逐次回执、零模型、进程与临时目录清理；清理回执失败不能覆盖首错或阻止其他清理。
- tests/local-pool/session-isolation.test.ts 与 isolation-client.py：两个真实 PTY、各三个实际 Explore，活动取消、排队取消、子代理期间异常退出、排队异常退出；核对存活会话续轮、原始 SHA/CCH、会话头、父子证据及账本，无重复发送和跨会话污染。
- 所有上述模型验证使用仅 lo 的独立网络、合成账号和回环假池；故障注入仅属于测试工装，不增加产品环境开关或真实账号调用。

