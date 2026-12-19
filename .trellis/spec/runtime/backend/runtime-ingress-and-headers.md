---
applies_to: [services/runtime/**]
triggers: [前置上游选择, 原生正文接入, 构造失败收口]
---

> 本文源码路径及命令以 `services/runtime/` 为工作目录。

# 前置上游选择与 293 原生正文接入

## Scenario: 前置上游选择与按需 TLS 验证

### 1. Scope / Trigger

- 启动配置、原生发送和控制侧观测跨层联动；权威实现为 src/shared/upstream.ts、src/control/tls-verifier.ts 与 native/tls-verifier。
- 官方来源身份继续由 source-profile.ts 所有，辅助程序独立登记于 tls-verifier-profile.ts；不能用辅助程序哈希冒充官方 CC，也不以旧精简产物自动取得新能力。

### 2. Signatures

- EngineConfig.baseUrl?: string；ServerConfig.modelOverride?: string、nativeIngressPolicy?: NativeIngressPolicy、tlsCapture?: 'off' | 'verify'。
- readNativeBaseUrl(value: string | undefined): string | undefined；selectUpstreamModel(prepared: PreparedInput, override?: string): PreparedInput。
- TlsVerifierEngine.create(config: EngineConfig, previewLimit: number): Promise<TlsVerifierEngine>；Engine.takeFinalCapture?(requestId: string): FinalCaptureSample | null。
- expectedTlsWrite(event: Extract<RuntimeEvent, { type: 'cc_prepared' }>): TlsExpected，字段为 request_id、body_bytes、body_sha256、cch_offset: number | null、headers。
- bun run build:tls-verifier 独立构建 dist/tls-verifier 及来源清单；bun run test:tls 在仅回环网络验证实际原版和独立上游。

### 3. Contracts

- CCRB_NATIVE_BASE_URL 可选，不设置时不传 ANTHROPIC_BASE_URL；只接受无凭据、query、fragment 或空白的 HTTP(S) 绝对地址，保留 SDK 路径前缀语义。旧精简运行时尚未验证该配置时明确拒绝。
- CCRB_MODEL_OVERRIDE 只在前置覆盖根 model，原始入站保留；历史消息、工具内部同名字段及分类证据保持。CCRB_NATIVE_INGRESS_POLICY 默认 strict，local_base_url 仅由启动侧开启，与上游和验证开关独立。
- CCRB_TLS_CAPTURE 默认 off：官方 CC 直接对外，不创建辅助进程、监听或私有 CA。verify 仅覆盖 Linux x64、固定官方原版 293、HTTPS Messages/HTTP1.1、遥测 off、直连或 HTTP CONNECT 上游代理；不支持组合明确拒绝，不改用 Node 或隐式直连。
- verify 的 TLS 实现为独立固定画像，CC 仍唯一生成业务、账号上下文及最终 CCH。内部自定义目标是否产生 CCH，取决于同次内部 CC；prepareNativeBody 只按实际生成上下文准备或省略占位，不强行补回。
- 本地认证 CONNECT 同时核对冻结目标及实际 worker PID 的 TCP/socket FD 所有权；一条原生连接对应一条上游连接。上游 CONNECT 沿用原生字节、头顺序和连接特征，只删除本地代理凭据或替换为冻结的上游代理凭据。Messages 请求行、头和正文不经二次 HTTP/JSON 组装。
- 作业在实际 ready 后绑定代次，取得 cc_prepared 校验依据后才写上游；不新增 HTTP 池、请求重试、模型回退或默认总时限。取消/退休先收口本代连接，保留原生复用、重连与半关闭语义；3xx 原状态返回并记 http_error，不自动跟随。
- CCH 槽位定位接受现有 billing 合同的前导空白、尾部空格/制表符、首/末字段；只在观测副本中改变一个已知 ASCII 字符，比较序列化首个差异后换算 UTF-8 偏移。业务可包含任意同名标记或 CCH 示例文本，不能以固定哨兵冲突拒绝；无 CCH 时 offset=null。该过程不改发送正文，也不生成最终 CCH。
- 辅助程序按固定依赖锁、第三方快照及许可独立构建，生产不引用外部 cc2api 工作目录或缓存 rlib。构建记录不自动授信；核验独立 SHA256 后经打开的 FD 执行。产物采用原子更换路径，不能原地截断已运行进程映像。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 非法端点、模型或枚举 | 启动 native_configuration/503，无业务发送 |
| verify + HTTP、旧精简、遥测 on 或未支持代理 | tls_verifier_configuration/503，不兜底发送 |
| 辅助程序缺失、哈希不符或失效 | 明确 unavailable/identity/failed；不切换发送器或重放 |
| 实例、代次、请求、序号或帧结构不符 | 私有协议失败并隔离，不归到下一作业 |
| 正文含内部旧标记、billing 带合法空白 | 正常发送及核验，不能误报 502 或 integrity_mismatch |
| CCH 缺省 | 校验实际实体哈希，不猜槽位或补 CCH |

### 5. Scenarios and Examples

- 正常：仅配置根模型，CC 使用原生端点生成对应请求；端点、模型都未设置时保持原生选择。verify 开启后由最后 TLS 写入处取得证据。
- 边界：正文讨论 `__ccrb_cch_observation_slot__`，或合法 billing 写为 `cch=12345 \t;`，业务及采集均应完成；日志预览可截断而整体哈希继续完整。
- 错误用法：把第一跳 TLS 实收、JS 组装值或模拟 TLS 实现称作官方最终网络实收。正确处理：分别登记来源、实现身份及最后本地写出范围。

### 6. Tests Required

- tests/unit/{upstream,tls-verifier,native-input}.test.ts：默认与非法配置、根模型选择、任意业务标记、合法 billing 空白、UTF-8/转义前缀及唯一槽位；原对象不变。
- tests/native/tls-verifier.test.ts：普通/原生输入覆盖组合、最后 HTTP/实体哈希、完整公开 ClientHello、TLS1.2/1.3/HRR、证书、认证代理 CONNECT、复用/重连、2/8 MiB、长流/取消/错误、PID 及双实际客户端各三个子代理。CHK-001/CHK-002 场景逐项核对 off/verify、单次发送与 captureError=null。
- Cargo fmt、clippy、locked build/test：真实 ML-KEM+X25519 交换和无效输入、CCH 跨写入边界、写入中断仅计成功前缀及 CONNECT 凭据选择。


## Scenario: 固定 293 原生正文接入与构造失败收口

### 1. Scope / Trigger

- 同一 HTTP 入口区分普通 API 和完整原生 CC 正文；输入证据、必要改写、原生发送、日志路径须保持一致。
- 依据 src/shared/{input,native-input,parameters}.ts 和 src/runtime/293/job.ts；模型规则仅依据固定官方源，不从其他版本或模型名称猜测。

### 2. Signatures

- readNativeInput(body: JsonObject, policy: NativeIngressPolicy = 'strict'): NativeInput | null；没有 billing 前缀返回 null，疑似原生但损坏时明确失败。
- mergeNativeContext(context: ContextInput, native: NativeInput): ContextInput；显式归因冲突返回 400。
- prepareNativeBody(body: MessageBody, generatedMetadata: unknown, policy: NativeIngressPolicy = 'strict', generatedSystem?: unknown): JsonObject；严格分支更新账号归属及 CCH 占位，兼容分支另采用同次 SDK 实际 CLI 入口。
- generateNativeRequest(prepared, bindings, signal, send?, purpose: 'business' | 'transport_context' = 'business'): Promise<NativeRequest>；用途只由内部调用方指定，不属于 HTTP 或私有作业字段。
- ensureMessages(expected: ApiMessage[], nativeMetadata: NativeMessage[], actual: unknown): void；普通 API 的规范化历史保留守卫。
- BridgeInput.inputFormat 与 RequestContext.inputFormat 为可选 'api' | 'claude_code'；HTTP 由 parseInput 计算，不能由信封直接指定。私有作业校验 input.inputFormat，日志解码校验 context.inputFormat 的已知枚举，历史缺失保持可读。

### 3. Contracts

- 默认严格策略下，原生根 system 必须为数组，首段是唯一独立 text billing 且不带 cache_control。cc_version 匹配 2.1.293.<三位十六进制>，cc_entrypoint=cli，CCH 为五位十六进制；重复字段、歧义 CCH、非法 cc_is_subagent、prompt UUID 或轮次均拒绝。这里只核对入站形状，不凭 billing 授权账号或执行。本地 Base URL 兼容例外见下文独立场景。
- metadata.user_id 必须是 JSON 字符串，device_id 为 64 位十六进制，account_uuid 为空或 UUID，session_id 为 UUID。session、可选 billing prompt 和主/子身份合并显式信封及原生头，冲突拒绝；子代理及 workflow 仍须提供既有合同所需关联，不能猜父子身份。
- 默认 preserve 策略下，原生保留业务 system、messages、tools、thinking、输出配置、缓存位置及 thread/diagnostics/fallbacks/safeguards 等扩展 JSON；省略字段保持省略，原生 system 角色和消息扩展允许。不加入默认 CLI system、提醒、工具、strict 或种子默认参数。显式启用的消息缓存策略按下文独立合同处理。
- `parseInput` 在普通 API/原生识别前，以正文的浅副本删除三个精确根字段 settings、claude_settings、env；无论字段值的 JSON 类型均删除后继续既有校验，不读取、合并或执行调用方设置。两种 HTTP 入口及显式信封 body 共用该行为，strict/local_base_url 相同；信封根字段仍按既有白名单校验。原始对象及入站日志表示保持，日志继续先脱敏再保存。
- 根 extra_headers、extra_body、headers、proxy_url、api_key、oauth_token、claude_binary、claude_home、claude_config_dir、workdir 继续作为本机控制字段拒绝；内部 readNativeInput 仍拒绝带任一本机控制字段的未清理正文。工具 schema、tool_use.input 和其他嵌套业务数据中的 settings/claude_settings/env 保留。其他扩展只作为上游数据，不改变账号、目标地址、代理或工作目录。
- 同一 SDK 的安全种子仅取得当前账号发送上下文，内部用途为 transport_context；不对即将丢弃的种子执行业务消息、提醒或参数保留断言，不能因 Sonnet 5 的种子布局误拦原生分类请求。普通 API/bootstrap 仍为 business 用途，真实业务保留检查不删除。两种用途都只进入一次真实构造和发送回调，验证发送结构及上下文；唯一 fetchOverride 中才替换为原生正文。metadata.user_id 只用原生 SDK 生成的 device_id/account_uuid 覆盖归属，保留原 session 及其余字段；billing 只定位独立 CCH 字段写 00000，保留其余文本与合法间隔，最终值仍由 Ree 的原生传输生成。入站 beta 沿用其列表，普通 API 继续按生成列表校验；凭据与传输头遵循共同策略。
- 入口仅检查实际组装所需结构，max_tokens/temperature 须为有限 JSON 数值，不判定数值范围、thinking 枚举/最小预算或工具名称与选择组合的模型政策。原生参数原值交上游；普通 API 仍须满足原生装配的结构和显式字段保留要求，原生工厂不能表达时明确失败，不能静默改值或推断实际上游能力。
- 构造边界异常先保存原因并取消；model_fallback_triggered 和助手 isApiErrorMessage 事件在未采集正文时明确 422，只公开受控分类，不启动模型回退，不等待整体超时。
- 普通 API 的 tool_result 仅允许原业务完整前缀及同次已知完整提醒合并；Environment 提升为 system 只允许对应已知完整正文。业务丢失、改写、未知注入及未消费附件均拒绝，不能靠忽略所有提醒通过。终态、idle、取消退役、响应所有权和单次发送合同不变。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 无 billing 前缀 | 普通 API 白名单及角色校验 |
| 正文根 settings、claude_settings、env | 删除后继续普通/原生识别及原有校验，不应用调用方设置 |
| 版本、billing、metadata 不合法，或其余根本机控制字段 | 422，0 发送，不回落 API 重组 |
| metadata/billing 与显式上下文或头部冲突 | 400，0 发送 |
| 原生 thinking 未来类型、低预算或强制工具组合 | 保留原值，不根据种子或固定模型政策提前拒绝，由上游判断 |
| max_tokens/temperature 非有限数值，或关键字段结构无法组装 | 400，0 发送 |
| 原生身份无法取得 | native_identity/503，不沿用调用方账号归属 |
| 原生构造失败事件或业务投影不能保留 | 确定失败并收口，不以模型重试、隐式 fallback 或超时掩盖 |

### 5. Scenarios and Examples

- 正常：默认 preserve 下，原生主请求自带业务 system、缓存、线程和工具历史，仅改设备/账号归属及最终 CCH，保留版本后缀、轮次、签名和会话。
- 边界：原生省略 stream/max_tokens/tools 时不从种子补入；缺可选 billing prompt 时可生成头部 prompt，metadata 会话仍保留。子代理压缩保留子身份及 compaction 类别。
- 正常：Sonnet 5 分类请求只借用同次 SDK 的发送上下文，system/messages/stop_sequences 仍来自原生输入，种子提醒不会成为发送或拦截依据。
- 边界：正文根 env=null、settings=false 或 claude_settings 为数组时均移除后继续；工具参数中的 env、settings、claude_settings 保留。清理后仍带 proxy_url 或损坏 billing 的请求继续明确拒绝。
- 错误用法：递归删除业务参数内的同名字段，或修改原对象后将日志称为原始入站。正确做法是在 parseInput 的正文浅副本上只删三个根字段，原始哈希与日志脱敏独立处理。
- 错误用法：把已有原生正文再次交给 OM 添加默认提醒，或仅替换版本字符串接纳 303。正确做法是固定 293 原生分支保真，版本不匹配明确拒绝。
- 错误用法：工具续轮守卫失败后忽略全部 system-reminder。正确做法是逐项关联同次已知提醒，同时保留完整业务前缀并拒绝未知注入。

### 6. Tests Required

- tests/unit/native-input.test.ts：普通白名单、原生保真/缓存/省略、版本/身份/重复/冲突、本机控制、模型参数与工具组合原值保持、错误结构拒绝及 billing 间隔占位；两类输入、两种信封表示和两种入站策略删除三个根字段的各类 JSON 值，原输入与嵌套 schema/tool_use.input 保持。
- tests/unit/message-projection.test.ts：字符串/数组工具结果的已知提醒合并、Environment 提升、业务丢失/改写和未知注入反例。
- tests/native/native.test.ts：当前原版 + preload 验证保真正文、六类归因、原工具历史、参数透传、26 MiB 完整正文、错误/取消及后续隔离，独立核验已发送 TLS 实体的 CCH；两类输入清理根设置后恰好一次 TLS 实收，业务工具字段保留。旧轻量文件内嵌代码不随源码变化；只有重新构建并验证的最终哈希才能声明具备本次合同。
- tests/integration/control.test.ts：0 预算、20 个提交保持串行、取消及慢消费者；两种 HTTP 入口接受三个根设置字段，组装后移除，原始入站 SHA256 和设置字段保留且秘密脱敏。tests/integration/local-pool.test.ts：合成 Sonnet 5、26 MiB 完整哈希及超过旧 50 秒等待预算。
- 原 23 组 API 与新增原生矩阵保留稳定 ID、预期状态、发送次数和最终采集缺失原因；支持输入成功，不支持输入明确拒绝，不能删用例换取全通过。只用合成凭据与无外网回环。

