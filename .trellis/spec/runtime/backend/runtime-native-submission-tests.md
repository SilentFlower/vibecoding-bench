---
applies_to: [services/runtime/**]
triggers: [原始输入消费者, 首响应预算, 逐请求缓存TTL]
---

> 本文源码路径及命令以 `services/runtime/` 为工作目录。

# 原生发送验证、原始消费者与首响应预算

## Scenario: 结构化 API 到单次原生发送（示例与测试）

> 范围、签名、核心契约与错误矩阵见 [runtime-native-submission.md](./runtime-native-submission.md#scenario-结构化-api-到单次原生发送)。

### 5. Scenarios and Examples

- 正常：普通正文无来源上下文，生成 main，source=bridge-default；原生 metadata.user_id 内的 session_id、请求头和 billing 的 cc_prompt_id 关联一致。
- 正常：普通API携带旧设备身份及有效session，先保留session再由当前账号生成身份；显式 clear_thinking 的 keep={type:"thinking_turns",value:2}覆盖SDK默认all。错误用法是直接把调用方metadata当作当前账号身份，或丢弃context_management后宣称支持；正确处理是按上述边界提取关联并原值保留已支持参数。
- 正常：普通API的`{role:"system",content:[],output_config:{effort:"high"}}`保留原位并透传`mid-conversation-output-config-2026-07-01`；clear_at使用对应`mid-conversation-system-clear-at-2026-08-21`。错误用法是按CLI身份决定普通API能否使用system，或把中途system提前；正确处理是独立支持消息合同并保留生效位置。协议依据：[官方中途system](https://platform.claude.com/docs/en/build-with-claude/mid-conversation-system-messages)、[消息级effort](https://platform.claude.com/docs/en/build-with-claude/effort-per-message)。
- 边界：子代理发生压缩，requestClass=compaction，仍保持子代理 agentContext 和父子关系。
- 边界：26 MiB 请求和超过 50 秒的首响应等待保持可转发，日志可截断预览但保留原始字节数及哈希。不能把有限验收的预算或日志容量当作业务准入政策。
- 错误用法：子代理只强行声明 requestClass=main；这样会使身份与 billing 矛盾。正确做法是保留 subagent 和真实关联，冲突明确拒绝。
- 错误用法：将整个 API JSON 转成 prompt，或收到 tool_use 后本地执行。正确做法是结构化映射，单轮返回原始工具事件。
- 错误用法：只给数组末尾的 tool_result 写 promptId，官方轮次选择会跳过该记录。正确做法是把有效 ID 绑定到最近的实际用户轮次，验证日志、billing 与最终头一致；没有该轮次则明确拒绝。
- 错误用法：把原生省略 disabled 当作保留成功，或为关闭效果删除响应 thinking 块。正确做法是在明确的普通 API 适配边界补齐发送值，并分别验证实际写出和上游响应语义；省略参数及完整原生正文不套用补齐。
- 错误用法：将入站 Accept 或浏览器访问开关追加到 SDK 已有默认值，产生 application/json, application/json 或 true, true。正确做法是先保留调用方同名完整表示，再覆盖该透传字段的默认值。
- 演示必须显式选择 demo；它只产生合成内容，不能作为原生发送证明。
- 正常复用：连续两个主/子代理作业保持同 PID，但每轮使用独立 session 根和 prompt；只有下面的匹配空闲帧到达后，才能接收下一作业：

```json
{"type":"worker_idle","schema_version":2,"worker_id":"11111111-1111-4111-8111-111111111111","request_id":"request-001"}
```

- 错误用法：只收到 completed 就重用进程，或把分发文件 SHA 写作内存执行体 SHA。正确做法是等待 idle，并分别登记外层与执行体、核对实际执行体身份。
- 正常入口：主会话与子代理均使用 cc_entrypoint=cli，但保持各自 requestClass 和 agentContext；入口标识一致不代表把子代理改为主会话。

### 6. Tests Required

- tests/unit/header-policy.test.ts：未知头保留、动态 Connection 删除、凭据/原生请求 ID 归属、冲突与默认来源。
- tests/unit/api-compat.test.ts：普通身份清理、JSON/旧格式会话、冲突、两类历史管理字段及畸形类型/能力拒绝；tests/native/native.test.ts在280/293原版回环核对显式历史管理、当前身份、原会话和最终CCH。桥接源码摘要包含api-compat.ts；发布新能力仍按既有构建、签署及精确制品准入流程。
- 同两套测试覆盖普通API的system/空content/effort/clear_at与缓存原位保留、两版同次身份、种子字段不外发、已有CCH重置及TLS实收独立复算；未知角色、非system携带消息级配置及畸形结构继续拒绝。
- tests/unit/profile.test.ts：错误二进制不执行、不回退。
- tests/unit/engine.test.ts、worker-protocol.test.ts：同 PID 与哈希次数、文件替换、错归属/载荷覆盖、双终态/缺 idle、迟到帧、取消、背压和关闭；错误作业不得重放。
- tests/native/native.test.ts：无外网 TLS 上游独立核对 CCH、metadata/session/prompt、六类请求、thinking/工具历史、非流式、HTTP/SSE 错误及取消后下一请求；实际模型发送次数必须符合 attempt=1。
- 同一套件另核对完整工具续轮、混合文本/结果、最近用户轮次、显式/自动 promptId、同会话独立根，以及无用户轮次 422/零发送；tests/native/tls-verifier.test.ts 在 off/verify 下逐项核对六类续轮的独立实收头、实体与整体 HTTP 哈希及原生 CCH。
- tests/native/tls-verifier.test.ts 在 off/verify 和默认/自定义 Base URL 下核对显式 disabled 的 JSON、SSE、工具历史，准备值与独立 TLS 实收只允许原生 CCH 差异；另核对省略时的原生 adaptive、原生业务省略/扩展保真，以及普通额外字段、未知类型和 enabled 改 adaptive 的 422 零发送。
- 同一原生套件对普通 API 和原生入站核对 Accept、浏览器访问开关的精确值、显式不同值及大小写混合的 Accept-Language 有序多值；tests/local-pool/gateway.test.ts 另核对实际 293 --print 客户端的 Node TLS 实收头值不重复。
- 同一原生套件分别核对原版与精简版的 User-Agent 为 claude-cli/2.1.293 (external, cli)，billing 包含 cc_entrypoint=cli；不再主动设置 SDK client-app。最终 CCH 由实际 TLS 接收正文独立验证，不用标签替换或日志投影代替原生生成；兼容与 CCH 不能解释为账号免封保证。
- 原版与登记轻量文件运行同一原生套件，核对同 session 多轮、Unicode、空闲及流中崩溃后的重建。独立部署须隐藏原版/源码/构建目录后仍能运行；重复生成核对分发及执行体 SHA256。
- 完整必需部署文件总量 ≤27933052 B。保留总启动到首轮、就绪后首轮及暖复用实测，初始化与解包计入启动；控制面、额外空间、RSS、页缓存和本地合成上游边界分别记录。2026-11-05 用户已接受当前延迟，vm2api 相对速度不再是当前准入；scripts/benchmark-runtime.ts 仍保留固定标杆、五轮六作业和旧 1.10 诊断规则，原 passed/退出状态不修改。
- tests/unit/{redaction,startup-failure,header-policy,profile,engine,worker-protocol}.test.ts：秘密及截断边界不泄露，调用方凭据不转发，拒绝未知身份；初始化错误保留受控原因且等待写完，取消、错帧和迟到输出隔离，不重放或遗留进程。tests/unit/{static-prompts,static-text}.test.ts 核对缓存条件变化、失败不入缓存及 UTF-8 预算；原生套件另核对模型/工具交替恢复后无串值。
- 原生验证仅使用专用 HOME、合成凭据和 unshare 网络命名空间；不能因测试失败切换真实账号。


## Scenario: 独立二进制的原始输入消费者

### 1. Scope / Trigger

- cc2api 等外部消费者通过私有 JSONL 调用固定 293，请求构造及头部策略继续由本二进制所有。
- 实现依据：`src/shared/{contracts,protocol}.ts`、`src/runtime/293/worker.ts`；实际消费者入口为 `scripts/testing/cc2api-native.ts`。

### 2. Signatures

- `worker_ready` 可包含 `raw_input_protocol: 1`；旧握手省略该字段表示缺少原始输入能力。
- `request_input = {type:'request_input',schema_version:2,worker_id,request_id,input}`；`input` 为既有 schema 1 信封，包含 `schema_version,request_id,body,headers?,context?`。
- 准备成功后输出 `request_event(payload={type:'header_policy',attempt:1,decisions})`；decision 仅包含 `name,action,reason`，action 为 `keep|drop|runtime|context`。

### 3. Contracts

- 外层与信封的 request_id 必须一致；消费者先验证 PID、固定版本及能力，再提交一次原始作业。调用方不能指定可执行文件、HOME、授权来源或代理。
- worker 在本次作业内部执行 `parseInput`、`prepareInput` 和同一原生 job；保留普通 API/原生输入、白名单和每轮独立根的既有规则。header_policy 不携带头值，且属于准备阶段观察。
- 业务输入错误返回受控 error 和匹配 idle，模型零发送，后续合法作业可复用该进程。私有帧损坏、错归属、执行异常及取消沿退役规则处理；终态和 idle 收齐后才复用。
- 登记的 Linux x64 分发为 27387960 B，SHA256 `a6998db0128cb3d0a9862f3b72e9e359e434840c9be4d57b69d56092847fd800`；实际执行体为 112839864 B，SHA256 `ea2cc610928260ca76054fc1818c7c83bb95efe183b06ce98e3d6be7dc31b9b1`。来源仍为本文件固定官方摘要，新增身份须双次构建和实际兼容验证。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 缺少 raw_input_protocol 或能力值不符 | 消费者准备失败，不提交作业 |
| 外层与信封版本、request_id 或 worker_id 错误 | 私有协议拒绝，隔离对应进程 |
| 业务正文、头部或上下文校验失败 | 受控错误和 idle，模型零发送 |
| 合法原始输入 | header_policy 后进入原生准备、唯一发送与响应状态机 |

### 5. Scenarios and Examples

- 正常：schema 2 指令携带同 ID 的 schema 1 信封，二进制内部生成 SDK 请求；消费者只转交原始 JSON 与有序头。
- 边界：非法头输入失败后，在同一 worker 发送合法输入，后续 TLS 实收与 CCH 仍独立正确。
- 错误用法：把 worker_ready 缺省能力当作支持，或在 Rust 先做正文/CCH 改写。正确处理：校验能力并交给二进制唯一构造。

### 6. Tests Required

- `tests/unit/worker-protocol.test.ts`：原始信封归属、能力枚举与 header_policy 字段限制。
- `tests/native/native.test.ts`：固定原版和新精简二进制的错误后复用、实际头部策略、独立 TLS/CCH 与单次发送。
- `scripts/testing/{standalone-native.py,cc2api-native.ts}`：脱离源码和构建工具执行，实际 Rust 消费者覆盖 HTTP/SOCKS、3 普通/6 Haiku、凭据代次、取消及独立账号。


## Scenario: 首响应预算归属与逐请求缓存TTL

### 1. Scope / Trigger
- 修改固定293的fetchOverride、Ree发送信号、缓存TTL及常驻私有指令时适用。官方来源版本与摘要保持固定。

### 2. Signatures
- `runNativeJob(..., cachePolicy:CachePolicy='preserve', cacheTtlRewrite:CacheTtlRewrite='off')`。
- `CacheTtlRewrite='off'|'5m'|'1h'`；`readCacheTtlRewrite(value:unknown)`校验私有值；`rewriteCacheTtl(body:JsonObject,mode:CacheTtlRewrite):JsonObject`。
- `request_input.cache_ttl_rewrite?`为受信指令同级字段；`worker_ready.cache_ttl_rewrite_protocol?:1`声明能力。业务信封与body/context不能设置该私有字段。

### 3. Contracts
- 官方SDK的首响应计时器等待fetchOverride返回。桥接send回调独占响应并等待整条流释放，SDK内部signal不能直接作为实际Ree的取消信号，否则持续有数据的流也会在180秒加上传余量后误断。
- 实际发送使用`AbortSignal.any([signal,dispatch.signal])`，分别承接调用方取消和本地发送/快照失败清理。前置服务继续拥有首响应及流静默预算；不以扩大固定总时限掩盖阶段归属错误。
- TTL在原生构造与既有缓存选点之后、cc_prepared/Ree之前应用。只覆盖根、system数组项、tools数组项和messages顶层content数组块内已有`type=ephemeral`的cache_control。工具schema、tool_use.input及嵌套tool_result业务内容保持。
- off返回原对象；5m/1h复制正文并覆盖已有标记的ttl，断点位置保持。非法私有值按runtime_protocol/502拒绝；旧握手省略能力仍可解码。消费者对强制模式要求能力1，省略能力时不能静默忽略。
- cc_prepared仍是中间值。最终CCH由原生传输根据TTL改写后的正文封口；模型只发送一次。新候选须固定真实SHA并完成重建与行为验证。

### 4. Validation & Error Matrix
| 条件 | 结果 |
| --- | --- |
| 持续有数据跨181秒 | 正常读取到真实终态 |
| 调用方取消、快照写出或实际发送失败 | 取消本次实际网络活动并收口 |
| off/5m/1h同PID切换 | 仅按本次受信模式处理 |
| null、布尔、未知TTL或能力值 | 私有协议拒绝 |

### 5. Scenarios and Examples
- 正常：cc2api强制1h，worker收到同级策略，组装快照与回环实收已有断点均为1h。
- 基础：off保留调用方TTL及官方默认，旧消费者继续使用既有指令。
- 错误用法：把SDK的首响应signal绑定到独占读取的整流，或递归改写工具业务JSON。正确处理：按阶段管理取消，按协议精确路径覆盖TTL。

### 6. Tests Required
- `scripts/testing/native-stream-budget.ts`：校验实际二进制SHA，在隔离回环对照旧版181秒误断与新候选185秒完整流；主动取消和每条唯一提交。
- `tests/unit/{cache-policy,worker-protocol}.test.ts`：off对象保持、5m/1h切换、嵌套业务保持及非法私有值拒绝。
- `tests/native/native.test.ts`：同PID三个模式，cc_prepared与TLS实收仅规范已知CCH占位后相等；另独立核验最终CCH。

