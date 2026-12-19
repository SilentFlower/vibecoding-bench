---
applies_to: [services/runtime/**]
triggers: [结构化API, 单次原生发送]
---

> 本文源码路径及命令以 `services/runtime/` 为工作目录。

# 结构化 API 到单次原生发送契约

## Scenario: 结构化 API 到单次原生发送

### 1. Scope / Trigger

- 新增 HTTP API、私有 JSONL 和原生 SDK 适配，属于跨层执行合同。
- 实现依据：src/shared/input.ts、src/control/header-policy.ts、src/control/engine.ts、src/runtime/293/{preload,worker,job,cli}.ts。
- 来源版本及内部模块只由 src/runtime/293/source-profile.ts 定义，profile.ts 重导出；精简产物身份由 compact-profile.ts 单独登记，避免载荷包含自身最终哈希。内部绑定依据固定二进制实测，不得猜测混淆符号。

### 2. Signatures

- parseInput(raw: unknown, incomingHeaders: HeaderPair[] = []): BridgeInput。
- prepareInput(input: BridgeInput): PreparedInput。
- `normalizeApiMetadata(body: JsonObject, context: ContextInput): void` 提取普通 API 会话并清理调用方身份；`validateContextManagement(value: unknown): void` 校验显式历史管理；`applyContextManagement(requested: JsonObject, generated: JsonObject, headers: Headers): JsonObject` 在同次原生构造后保留参数。
- `prepareApiSystemMessages(requested: MessageBody, generated: JsonObject, sourceVersion='2.1.293'): JsonObject`为含消息级system的普通API保留原位消息，复用同次SDK身份、billing和默认max_tokens。
- NativeEngine.run(prepared: PreparedInput, signal: AbortSignal, emit: (event: RuntimeEvent) => Promise<void>): Promise<void>。
- Engine.close(): Promise<void>；workerPid: number | null 是只读状态，读取不启动进程。
- verifyRuntime(path: string): Promise<VerifiedRuntime> 保留核验 FD；runtimeFileStamp(path: string): Promise<string> 用于暖复用；verifyExecutionImage(pid: number, identity: RuntimeIdentity): Promise<void> 独立核对内存执行体。
- bun scripts/build-runtime.ts --source <固定原版> --out <新产物> [--sevenzip <固定7zz>] [--sdk <固定源归档>]。
- POST /v1/messages 接收正文；POST /api/requests 还接收 schema_version、request_id、body、headers、context。
- decodeRuntimeEvent(line: string, requestId: string): RuntimeEvent 校验请求事件；decodeWorkerCommand(value: unknown, workerId: string): WorkerCommand 和 decodeWorkerFrame(line: string, workerId: string): WorkerFrame 是常驻管道的统一边界。
- initializeCli(bindings: NativeBindings): Promise<void> 完成本地 CLI 初始化；prepareCli(prepared: PreparedInput, bindings: NativeBindings, system: string[] | undefined, thinking: JsonObject | undefined, abort: AbortController): Promise<CliPreparation> 生成本轮独立装配参数。

### 3. Contracts

- 固定官方 2.1.293 来源，SHA256 为 8968405e26db478af44eabc4635ab5ca557057b702a54460a59c13e1b253e978。创建引擎与每次加载新进程校验完整分发文件；暖复用检查真实路径、dev/inode、大小及纳秒 mtime/ctime。通过已核验 FD 启动，避免路径替换后执行另一文件。官方程序与提取源码不提交。
- 轻量入口仅接纳固定登记的外层及执行体身份，外部 manifest 不授信。当前基底为原版 Bun 1.4.3；原生代码保留，ICU 仅按固定 C.UTF-8 环境保留 root/en、完整字符/规范化数据和全部分词规则/字典。它是桥接专用程序，不能宣称具备通用 CLI 的全部 Intl locale 定制。
- BCJ2/LZMA2 与静态 C SDK 加载器单文件分发；载荷 SHA256 自校验后写入封存 memfd 并 fexecve，同 PID 执行，控制层再核对 /proc/<pid>/exe。运行不依赖原版、提取目录或构建工具；磁盘、内存文件与 RSS 分列，不把内存展开当作内存节省。
- 原生模式显式提供 CCRB_CLAUDE_BINARY、CCRB_CLAUDE_HOME、CCRB_CLAUDE_CONFIG_DIR；可提供 CCRB_NATIVE_API_KEY、CCRB_NATIVE_OAUTH_TOKEN、CCRB_PROXY_URL、CCRB_CA_FILE、CCRB_NATIVE_BASE_URL。子进程使用环境白名单；显式代理同时写入 HTTP_PROXY/HTTPS_PROXY，不继承宿主代理或账号。
- 启动工作进程与配对性能脚本统一设置 CLAUDE_CODE_ENTRYPOINT=cli，由原生代码生成 User-Agent 的 cli 入口段及 billing 的 cc_entrypoint=cli；requestClass、agentKind 和父子身份仍独立按真实上下文生成。切换入口须重建进程，历史 sdk-cli 日志保留原采样值，不能仅替换日志或正文中的标签。
- 普通 API 以固定 293 交互 CLI 主请求为参考，主来源为 repl_main_thread、业务用户消息采用 human；-p 的 SDK 行为仅作差异证据。原生 pie、VA/Kz/LT/Uz 及 OM 生成工具、system、提醒和默认模型参数，不手写身份句或用录制请求模板替代；工具结果及六类上下文保持实际来源。完整原生正文走后文的保真分支。
- 两条路径的 tools 省略与 [] 均无工具，非空列表完整采用调用方定义，不加入 CC 内置、延迟、搜索或占位工具。普通 API 的原生 system 和提醒按实际列表生成，CLI 参考须使用对应工具选择；system 省略时使用 CLI 默认正文，显式值按 --system-prompt 替换，空文本/数组同样属于显式替换。普通 API 的显式消息、工具/thinking 和模型参数在发送前核对；工具数组即使省略也核对空列表，不能无损表达时拒绝，不静默删字段。原生业务正文不借用种子的字段政策。
- 每个引擎绑定一个账号环境，首个模型作业惰性启动，正常串行作业复用一个物理进程，不另设 16 项准入门槛。HOME、配置、凭据来源、代理及 cwd 不按请求切换；更换配置须关闭并重建引擎。服务关闭后不再接收作业，并等待队列和常驻进程退出。
- 请求预算、大小与排队政策交前置服务。CCRB_TIMEOUT_MS、EngineConfig.timeoutMs 和 ServiceOptions.timeoutMs 默认 0，不创建请求总计时器；.env.example 同步为 0。显式正整数仅在计时器可表示范围内启用预算。HTTP 不施加 2 MiB 门槛或空闲截止，私有模型正文不施加 8/24 MiB 字节门槛；JSON、归属、状态与完整性校验保留，日志预览上限不限制转发。取消、关闭和取消后的清理宽限独立处理。
- 控制配置中的显式 API key 使用官方本地规则只记录使用确认标识，不保存完整密钥；已有 rejected 决定返回 native_configuration/503，不改写拒绝状态。初始化、预热及测试不能因此触发真实账号登录或付费推理。
- worker_ready 晚于原生绑定、Nst 与本地构造依赖初始化；本地初始化使用独立根，发送前中止，不发模型请求或业务事件，成本计入总启动时间。每轮经 nEr 创建全新原生根，AsyncLocalStorage/yLs 绑定作用域，再调用 t_；同 sessionId 也不能复用上一轮账本、请求日志及取消状态。
- 普通 API 只支持 docs/api.md 登记的正文键。内部 Re/Kc 负责消息实体；原生规范化后的显式消息、工具、thinking 等必须保留，不可表达时拒绝。原生入站的扩展正文及必要改写另见后文合同。
- 普通API的messages角色允许user/assistant/system；system可携带output_config对象或null、clear_at=next_user_message|never|null。含system时仅用SDK种子取得发送上下文，真实messages及根system缓存块保持原位，不经Re降级为user，不上提中途指令；inputFormat仍为api。只采用同次metadata、billing和缺省max_tokens，其他种子参数、fallback、工具和消息不进入业务正文。复用prepareNativeBody的CCH占位与真实传输封口，1h/5m覆盖仍在最终正文生效；入站beta原样保留，不自动添加。allow_system_role_models仍由前置网关控制模型准入。
- 普通 API 的 metadata 必须为对象，user_id 若提供必须为字符串。先从 JSON session_id 或旧 user_…_session_… 提取明确会话，写入独立 context，再删除调用方 metadata，由同次 CLI 构造当前账号身份；会话与显式 context/头冲突返回400。完整原生分支仍仅替换 device_id/account_uuid并保留会话及扩展 metadata。
- 普通 API 的 context_management 支持 edits 中 clear_thinking_20251015（仅首项一次，keep省略/all/thinking_turns正安全整数）和 clear_tool_uses_20250919（trigger=input_tokens/tool_uses、keep=tool_uses、clear_at_least=input_tokens，非负安全整数；exclude_tools为非空工具名数组，clear_tool_inputs为布尔值）。同次 SDK 生成 context-management-2025-06-27 beta 后才覆盖生成正文；thinking清理还要求同次 enabled/adaptive。显式省略沿用原生默认；构造快照、发送正文和最终 CCH使用同一覆盖结果。能力不足或未知策略/字段422，畸形结构400。
- 普通 API 的 business 构造仅对完整对象恰为 thinking={type:'disabled'} 且原生结果缺失 thinking 的情况补齐原值，同步 result 与 init.body 后再做完整保留校验。省略保持原生默认；额外字段和原生已有不同值不适用补齐，不能静默删改。transport_context 种子与完整原生业务不应用此适配。cc_prepared、同次 Ree 实际发送及 TLS 哈希必须反映相同正文；上游仍返回 thinking 时原样保留，不过滤或重发。
- OM 的 deps.callModel 仅进入一次 K_t；其 fetchOverride 取得同一官方 SDK 的正文、头及发送上下文，在显式字段核验后由 Ree 唯一发送。stream 仅按调用方明确值映射；SDK 不取得 Response，桥接独占原始逻辑响应，读取收口后立即取消原生解析。调用次数守卫禁止模型重试，不创建第二个 SDK，不替换全局 fetch；本地工具、代理循环及自动辅助压缩禁用，显式 compaction 保留。
- 只在精简构建复用固定摘要的六个纯正文格式化函数 KLo、XLo、QLo、nNo、sNo、pNo。每次仍求值原生条件与外层钩子，每个工厂仅保留最近一次原始条件及字符串；UTF-8 键和值每项 ≤64 KiB、六项 ≤384 KiB，不代表堆或 RSS 上限。失败和超限不入缓存；整份提示词、权限/工具选择、会话段落表、memory 读取及请求正文不跨作业缓存。
- HTTP 与 RuntimeEvent 保持 schema_version=1、request_id；事件包含 ready、cc_prepared、response_headers、response_chunk、completed、error；final_capture_ready(attempt=1) 仅由控制侧独立采集器产生，工作进程不得伪造。ready 表示本轮已绑定就绪进程，不代表每轮新建 PID。attempt=1，片段使用可逆 base64。
- error 可选 diagnostics 为 schema_version=1、stage、causes、chain_truncated、cycle_detected、inspection_failed。阶段在 worker/job 实际边界记录，causes 最多八层，只投影 src/shared/native-error-diagnostics.ts 的固定 name/code 白名单；未知值为 unknown，任意 message/stack/URL 不进入摘要。getter 和 cause 环安全降级；共享协议验证结构及字段，旧事件省略保持兼容。完整摘要需重新构建并按原发行合同接纳内核，固定 SHA 与探针准入保持原规则。
- 诊断校验独立于基础 error/归属校验。TypeScript 移除非法摘要及任意扩展字段，标记 diagnostics_state=invalid，保留 code/status；decodeWorkerFrame 交付该规范化结果。缺省旧事件保持原形状，错误归属或非法基础状态仍按 runtime_protocol 拒绝。
- 私有 stdin/stdout 使用 schema_version=2、worker_id；request_start 携带 request_id/prepared，可协商的 request_input 原始信封见下文；request_cancel 携带匹配 request_id，worker_shutdown 关闭进程。输出为 worker_ready(version,pid)、request_event(request_id,payload)、worker_idle(request_id)。payload 禁止覆盖 schema_version、worker_id、request_id。
- 握手前还可返回 worker_error(code=native_configuration,status=503,error)，不带 request_id 或额外字段。error 只公开受控 BridgeError 配置说明，先脱敏且 ≤2048 UTF-8 B，未知异常用通用中文消息；入口等待帧写入完成后退出。错进程归属、握手后错误帧或畸形字段按 runtime_protocol/502 隔离，失败作业不重放。
- 每个物理进程只有一个持续读取器。唯一终态与匹配 worker_idle 缺一不可；释放响应并等待 SDK 收口后才发 idle。重复握手、错代次/错请求、双终态、终态后事件、缺 idle 或畸形帧均隔离进程；读取回调和输出闭包绑定旧代次，不得归入下一作业。取消、异常或状态不明时退役，下一轮重建，不重放当前请求；取消采用 1500 ms 强制终止宽限，空闲关闭优先 shutdown，1500 ms 后仍未退出则强制终止。
- cc_prepared 的正文、body_bytes、body_sha256 在 Ree 前固定，快照输出与唯一发送可并行，但两者成功后才交付响应事件；任一失败取消原生调用并释放未交付响应。原文和 headers 只在私有管道传递，控制层先注册秘密再脱敏持久化；stdout 不兼任普通日志。默认 off 的 wire_final 不可用；启动侧可按下文开启独立验证，来源必须对应实际采集位置，不以 cc_prepared 冒充最终值。
- Connection 声明字段和连接级字段删除；调用方凭据不作为上游凭据；版本、传输、X-Stainless-*、X-Client-Request-Id 等由运行时生成。调用方字段按下文精确协议白名单准入，名单外附加头逐项记录删除原因。
- 透传头与 SDK 默认头重名时，先聚合调用方完整的同名有序值，再覆盖该默认值；不能在默认值后再次 append。Accept 和 anthropic-dangerous-direct-browser-access 不因 SDK 已有相同默认值而重复，调用方显式不同值和合法多值仍保持；beta/version 及运行时所属字段沿各自专用规则处理。
- 上下文为类别、agentKind、agentId、parentAgentId、agentType、sessionId、promptId、workflowRunId 的同一来源。promptId 必须为 UUID。
- 普通 API 的有效 promptId 归到最近一条不含任何 tool_result 的 user 实体，由官方轮次选择器生成 billing 与请求头；工具结果及混合结果不冒充新的 human。显式 ID 可由调用方跨工具往返复用，省略仍按请求生成，不用 sessionId 代替，也不共享上一原生根。没有可归属用户轮次时在构造前返回 unsupported_parameter/422，零发送。
- 类别支持 main、subagent、workflow、compaction、auxiliary、side_reply。子代理必须有 agentId；workflow 还需要 workflowRunId；主代理独立 agentId 须显式 agentKind=main。
- 响应逻辑字节原样返回，删除不匹配逻辑正文的长度、编码及连接字段。工具交给调用方，不注册本地执行器。取消解除待消费片段并收口原生进程，不重放模型请求。
- 新增公共类、接口和公开方法写中文 JSDoc；导入或调用现有内部接口前读取定义与实测证据。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 普通 API 不支持的正文键，或不含消息级system时原构造无法保留的system缓存、beta、显式值 | 422，发送前拒绝 |
| 普通API含消息级system及合法结构的effort/clear_at | 原位转发；模型和beta能力由上游判断，同次SDK身份缺失503 |
| 上下文冲突、非法头、无效 promptId | 400 |
| 普通 API metadata结构或历史管理结构错误 | 400；未知历史管理策略/字段、同次能力不足422，零业务发送 |
| 普通 API 历史无可归属用户轮次 | unsupported_parameter/422，零业务发送 |
| 明确且仅含 type=disabled 的 thinking 被原生省略 | 补齐明确值并同步实际发送正文，再校验；带额外字段或原生已有不同值且无法保留时 unsupported_parameter/422、零发送 |
| 合法透传头与 SDK 默认值重名 | 保持调用方完整头值，合法多值按序保留；不拼入 SDK 默认值 |
| 重复 request_id | 409，不覆盖已有记录 |
| 超过 16 个执行或等待作业 | 按原顺序继续串行执行，不产生本地 queue_full |
| 缺省请求预算或显式 0 | 等待完成、上游失败、调用方取消或服务关闭，不套用旧默认截止 |
| 原生初始化时配置或二进制 hash 不匹配 | 失败类型 status=503，不能暗中回退 demo |
| 作业期间二进制 hash 改变 | 当前请求失败，不执行变更后的程序 |
| HTTP 上游错误 | 保留原始状态和正文，不重试 |
| 本地异常发生在响应头之后 | 结束逻辑流，日志记录错误；不拼接伪造 SSE |
| 原生接口不匹配或协议格式错误 | 明确失败，不猜字段或符号 |
| 未登记精简文件、源/载荷 hash 不匹配 | 拒绝，不信任外部清单或回退演示 |
| 终态后缺 idle、错归属或迟到帧 | 本轮失败或隔离空闲进程；下一轮新建，不重放 |
| 构建来源/布局/资源异常、构建期间源码改变或最终文件超预算 | 不输出可接纳产物，清理临时提取内容，已有文件不覆盖 |

> 本场景的示例与必需测试见 [runtime-native-submission-tests.md](./runtime-native-submission-tests.md)。
