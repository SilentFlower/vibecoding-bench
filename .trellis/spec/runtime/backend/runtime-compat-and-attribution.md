---
applies_to: [services/runtime/**]
triggers: [Base URL兼容, CLI用途归因, 请求头白名单]
---

> 本文源码路径及命令以 `services/runtime/` 为工作目录。

# 入站兼容、CLI 用途归因与请求头白名单

## Scenario: 服务端 Base URL 的固定 280/293 原生入站兼容

### 1. Scope / Trigger

- 固定280/293的CLI、SDK和VS Code客户端使用自定义Base URL时可省略CCH；已观察293请求完全省略billing，仍含对话内system及消息级output_config。服务端兼容入口接纳这些形状，默认严格入口保持原合同。
- `local_base_url`只由服务端启动配置启用，平台sender沿现有配置使用；UA属于格式归因，不授予鉴权、账号接管或本机工具执行。验证使用合成身份与隔离回环。

### 2. Signatures

- `NativeIngressPolicy='strict'|'local_base_url'`；`parseInput(raw,incomingHeaders=[],nativeIngressPolicy='strict',sourceVersion='2.1.293'):BridgeInput`。
- `readNativeInput(body,policy,sourceVersion,incomingHeaders=[])`；`prepareNativeBody(body,generatedMetadata,policy,generatedSystem,sourceVersion,incomingHeaders=[])`。版本来自已核验运行时；缺billing的`NativeInput.billingIndex=-1`。
- BridgeInput.nativeIngressPolicy 可选，只有控制层对已识别原生输入写入；decodeRuntimeJob/decodeWorkerCommand 验证已知枚举且 inputFormat 必须为 claude_code。
- prepareNativeBody 的 policy/generatedSystem 参数来自内部作业与同次 SDK 生成值，不从外部 JSON 授权。

### 3. Contracts

- local_base_url接纳与本次冻结版本一致的2.1.280/2.1.293.<三位十六进制>、cc_entrypoint=cli|sdk-cli|claude-vscode；CCH可以缺失，存在时必须恰好一个独立五位十六进制字段。扩展值内伪装cch=同样按歧义拒绝。
- 完全缺少billing时联合核对：唯一原始UA为同版`claude-cli/<version> (external, cli|sdk-cli|claude-vscode)`，允许附带agent-sdk版本；system数组首段为精确CLI身份`You are Claude Code, Anthropic's official CLI for Claude.`或SDK身份`You are a Claude agent, built on Anthropic's Claude Agent SDK.`；metadata.user_id继续满足完整设备、账号及会话结构。仅UA不能改变接入归因；版本冲突422。两版共享识别逻辑，各自使用同版SDK。缺billing本身不代表子代理。
- 联合识别通过后，对话内system、空content数组和消息级output_config保持原位。空system可以承载轮次控制，不应删除或统一上提为根system；模型是否允许system角色仍由网关原白名单决定。
- 缺billing时以首条用户文本的文本块构造同次SDK归因上下文，基础cc_version后缀由实际SDK生成；不复制种子的cc_turn_index/cc_prompt_index等轮次计数。没有可用首条用户文本时明确422。新增billing位于根system首段，原system相对顺序保持；账号身份、会话和真实传输沿原路径。
- 其他 billing、metadata、tools、thinking、上下文与本机控制字段规则不变。原始 HTTP 入站仍按原表示保存，不在日志前改写后声称是原文。
- 兼容分支读取同次 SDK 实际生成、经验证的 CLI billing，形成发送入口；仅在同次上下文实际生成 CCH 时准备原生占位，自定义目标省略时不补回。账号归属仍取同次 metadata。业务正文、缓存位置、会话、轮次及父子扩展保留，最终 CCH 由原生传输生成。
- preserve/sub2api消息断点策略和独立cache_ttl_rewrite继续在原生正文准备之后统一执行；强制1h覆盖已有协议标记，最终CCH基于TTL覆盖后的正文。入站原文与该发送副本分开保存。
- 本地模式只接纳已登记原版与当前 dist/preload.mjs。已发布轻量文件内嵌旧代码，源码更新不能使其取得新合同；重新构建并独立验证前不得混用。旧轻量严格路径继续使用原产物。
- 常驻入口及 TLS 映射的启动与预算规则由 logging-local-pool.md 的本地常驻池场景所有，不增加可由请求控制的运行时目标配置。

### 4. Validation & Error Matrix

| 条件 | 必须行为 |
| --- | --- |
| 默认严格入口收到无 CCH 或 sdk-cli | invalid_native_request/422，不回落普通 API |
| 显式兼容模式收到合法固定280/293、VS Code或缺少CCH | 保留业务进入同版原生发送，最终在TLS实收独立核验 |
| 缺billing、同版UA＋官方身份＋合法metadata | 原生保真，补齐基础归因，保留空system及消息级output_config |
| 缺billing但只有UA、普通system、损坏metadata或版本冲突 | 普通API继续窄合同；疑似原生证据损坏明确拒绝 |
| 重复、损坏或位于扩展值的歧义 CCH | 入站 422，不发送模型 |
| HTTP 信封企图指定内部兼容策略 | 不支持字段；不能自行启用策略 |
| 私有作业未知策略或普通 API 携带原生策略 | runtime_protocol/502 |
| 同次 SDK CLI 上下文缺失或不合法 | native_identity/503，不伪造入口 |
| 本地模式选择现有轻量产物 | local_pool_runtime/503，不静默回退 |

### 5. Scenarios and Examples

- 正常：服务端调用parseInput(body,headers,'local_base_url',sourceVersion)，280/293分别接纳其真实CLI形状，VS Code和SDK出站均取同次CLI发送入口。
- 正常：`{role:"system",content:[],output_config:{effort:"high"}}`表示原位轮次控制；缺billing的完整CLI联合证据经原生保真后保留该对象，强制1h继续生效。
- 边界：原生 tools 省略保持无工具；有效已有 CCH 同样准备占位，子代理上下文仍须提供 agentId，冲突继续拒绝。
- 错误用法：给 HTTP body 添加 nativeIngressPolicy 以绕过严格校验，或从预览重算 CCH 冒充最终值。正确做法：由独立启动入口启用兼容，保存实际原文，从 TLS 接收端验证最终值。

### 6. Tests Required

- tests/unit/native-input.test.ts：280/293×cli/sdk-cli/claude-vscode；缺billing联合证据、默认严格拒绝、版本冲突、metadata损坏、空system/output_config保留及1h覆盖；CCH缺失/有效/重复/损坏/扩展值歧义。
- tests/native/native.test.ts的“原始输入由同一进程”分别以两版官方执行体及重建精简制品运行：VS Code有/无CCH及CLI缺billing，组装与TLS实收一致、system轮次原位、TTL=1h、首用户文本归因后缀独立复算、最终非零CCH正确且每请求只发送一次。
- tests/unit/worker-protocol.test.ts：内部枚举、原生格式限定，不能靠包装改变策略。
- tests/local-pool/gateway.test.ts：实际 --print、真实伪终端交互 CLI、Read 工具续轮、有效/缺失 CCH、子代理与 TLS 非零 CCH；测试在无外网空间运行。


## Scenario: 实际 CLI 原生用途归因

### 1. Scope / Trigger

- 对已经通过固定 293 billing/metadata 校验的原生正文识别用途；普通 API 不根据业务关键词推断类别。
- 实际 CLI 的自动权限分类、会话标题、手动和自动压缩可能没有显式 request-class；由完整已验证构造补充用途，不能全部回落为主会话。
- 识别只声明客户端提供的原生构造证据，不授予身份认证、配置修改或本地工具执行权限。

### 2. Signatures

- readNativeClassification(body: MessageBody): NativeClassification | undefined；prepareInput(input: BridgeInput): PreparedInput。
- RequestContext.classification 可选，NativeClassification 是 purpose/profile 配对的联合，source 固定 native_profile；HTTP ContextInput 不接收 classification。
- classificationContext(classification: NativeClassification): Pick<RequestContext, 'requestClass' | 'querySource'>；isNativeClassification(value: unknown): value is NativeClassification；isNativeClassificationContext(value: unknown): boolean。入口、私有作业和日志 API 复用统一映射与校验。

| purpose | profile | requestClass | querySource |
| --- | --- | --- | --- |
| auto_permission_classifier | cc293-auto-mode-xml-s1 / cc293-auto-mode-xml-s2 | auxiliary | auto_mode |
| session_title | cc293-session-title-v1 | auxiliary | generate_session_title |
| compaction | cc293-compact-full-v1 | compaction | compact |

### 3. Contracts

- 固定版本已验证 XML 两阶段共同使用完整 system 静态摘要，按官方结构只规范化 deny rules 列表插槽，其余静态内容及对应阶段收尾摘要必须一致。system 最多 160000 字符，规则行最多 16384 字符；未知或超限保持未识别，不成为新的业务准入限制。
- 校验原生文本块、一个 transcript 或前置上下文加 transcript 两种消息布局、temperature=1、非流式且不声明工具。第一阶段包含唯一 </block> stop，第二阶段没有 stop；不能只凭 max_tokens、模型、billing 三位后缀或关键词识别。输出和思考预算不改变用途，参数原值保持。
- 标题核对完整 CLI 身份及标题 system 摘要、唯一用户文本块中的 session 包装和完整收尾；不声明工具。身份最多 512、system 最多 160000 个 string.length 单位。默认语言收尾完整核验；显式 language 只规范化官方语言插槽，插槽 1–512 单位，其余收尾保持完整摘要匹配。
- 压缩只核对末条 user 的字符串或末尾 text 块，指令最多 160000 个 string.length 单位；固定收尾和完整提示词摘要同时匹配。仅在官方 Additional Instructions 插槽有非空附加要求时规范化该段，手动和自动压缩共用同一 profile；此前历史及整个大正文不套用此指令长度上限，不扫描旧指令给后续请求贴标签。
- 已识别用途依上表生成类别及官方来源，证据随当前上下文持久化。显式类别冲突返回 context_conflict/400，不静默覆盖。普通 auxiliary 继续使用原有 side_query；压缩保留主/子身份、session、agent、parent、类型和 workflow 关联。
- 原始正文、缓存、工具、输出和思考预算保持原值；profile 不以预算、模型名或短关键词认定。私有作业要求 input 与 context 接入类型一致为 claude_code；日志中的用途、profile、requestClass 和 querySource 组合必须一致。
- 未验证变体保持原分类并明确未识别特殊用途；不为取得识别标记改正文、增加调用或切换模型。旧日志不回填。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 固定 XML 第一/第二阶段完整证据符合 | auxiliary / auto_mode，保存对应 profile |
| deny rules 合法变化 | 规范化列表后核对完整静态摘要 |
| 默认或显式语言的完整标题构造 | auxiliary / generate_session_title，保存标题 profile |
| 字符串或末尾文本块承载完整压缩指令 | compaction / compact，保留代理身份及关联 |
| 合法附加压缩要求 | 只在核验时规范化对应插槽，出站原文保持 |
| 历史中有压缩指令，当前末条为普通业务 | 不继承压缩用途 |
| 普通关键词、局部特征、损坏静态正文或未验证布局 | 未识别，仍按既有入口规则转发 |
| 已识别用途与显式类别冲突 | context_conflict/400，模型零发送 |
| HTTP 注入内部 classification | 不支持字段/422 |
| 私有分类标签与接入类型、类别或 querySource 不符 | runtime_protocol/502 |

### 5. Scenarios and Examples

- 正常：实际 CLI 发起 Agent 和 SubagentHandback，各自的分类请求被标为辅助；进入复核的第二阶段仍保持辅助用途。
- 正常：交互 CLI 自动生成标题时归入辅助；同一会话 /compact 和长上下文自动压缩均归入压缩，恢复后的普通请求不继续标压缩。
- 边界：没有用户附件时仅一个 transcript 消息；附带用户上下文时为两条消息。思考预算可以改变输出上限，不因此认作主对话。
- 边界：无工具模式把压缩指令直接放在 content 字符串，带工具模式放在末尾文本块；子代理发生压缩仍保持子代理身份和父代理声明。
- 错误用法：看见 max_tokens=64 或 </block> 就标分类，或固定一次完整提示词哈希忽略动态规则。正确做法：校验固定构造的完整证据，未知变体保留未识别。
- 错误用法：业务仅提到标题、总结或复制一段局部指令就被归类。正确做法：标题校验完整 system 和包装；压缩校验当前末尾完整静态指令与固定收尾。

### 6. Tests Required

- tests/local-pool/attribution.test.ts：实际 CLI 默认、deny rules、两阶段复核三组回环，auxiliary/auto_mode/profile、原文内存与 TLS SHA/CCH、工具报告真实送达及每入站单次发送。
- tests/local-pool/session-purpose.test.ts：实际默认/显式中文交互标题、会话恢复、手动和长上下文自动压缩；字符串布局、完整前后缀、预算独立性、显式类别冲突、压缩子身份保留、原始内存与 TLS SHA/CCH、日志解码及每入站单次发送。
- tests/unit/request-attribution.test.ts、tests/unit/log-api.test.ts：关键词/单字段反例、普通 auxiliary、HTTP 禁注入、日志和私有协议一致性；实际 CLI 验收只在合成凭据、独立 HOME 和无外网空间执行。
- tests/browser/logs.spec.ts：三个用途及固定来源标签正确，历史缺字段仍可读。双实际交互客户端各 3 个子代理的隔离验收另核对文本块布局、两个 session 的父子证据、恢复和两种压缩以及最终 SHA/CCH，不能用单次 HTTP 200 代替完整流程。


## Scenario: 调用方请求头精确白名单

### 1. Scope / Trigger

- 普通 API 与原生 Claude Code 共用 `prepareInput` 边界，清理代理、CDN、new-api 及客户端附加头。依据为 vm2api 的字段归属、固定 293 定义与本项目历史分阶段采样。
- 白名单约束调用方带入原生构造的字段。运行时自行生成的请求头、上游响应和测试池第二段转发分别遵守原合同。

### 2. Signatures

- `parseInput(raw: unknown, incomingHeaders: HeaderPair[] = [], nativeIngressPolicy: NativeIngressPolicy = 'strict'): BridgeInput`。
- `prepareInput(input: BridgeInput): PreparedInput`；`HeaderPair = [string, string]`，有序数组保留同名输入。
- `HeaderDecision` 为 `{ name: string; action: 'keep' | 'drop' | 'runtime' | 'context'; reason: string }`。
- `POST /v1/messages` 与 `POST /api/requests` 均经上述边界；显式信封 `headers` 替代 HTTP 头作为策略输入，原始 HTTP 入站独立采集。

### 3. Contracts

- 九个精确协议字段为 `accept`、`accept-language`、`cache-control`、`anthropic-version`、`anthropic-beta`、`anthropic-dangerous-direct-browser-access`、`x-claude-code-prev-tool-durations`、`x-claude-code-compaction`、`x-claude-code-context-compacted`。
- 六个上下文字段为 `x-claude-code-request-class`、`x-claude-code-session-id`、`x-claude-code-prompt-id`、`x-claude-code-agent-id`、`x-claude-code-parent-agent-id`、`x-claude-code-agent-type`，继续提取为同一来源上下文。查表只接受对象自身登记键，`constructor`、`__proto__` 等名字按未登记字段处理。
- 名称匹配忽略大小写。先验证全部格式并解析 Connection，再处理连接、凭据及运行时归属；其余未登记字段在重复检查前逐项 `drop`，固定原因为“调用方请求头未登记到协议白名单”。原始输入保持原表示。
- 仅 `accept`、`accept-language`、`cache-control`、`anthropic-beta` 沿已有规则接受有序多值。其他已登记单值重复明确失败。协议字段聚合完整调用方值后覆盖 SDK 同名默认值；版本及 beta 沿专用分支。
- `anthropic-version` 必须等于同次原生版本；普通 API beta 只能请求同次已生成能力，完整原生入站保留其原分支的 beta。三个可选工具耗时/压缩字段按完整单值透传。
- `anthropic-*`、`x-claude-code-*` 前缀不整体放行。新增调用方扩展须显式登记并提供版本依据与验证；请求不能指定白名单或旁路开关。
- 入站、`header_policy`、`cc_prepared`、`wire_final` 继续分阶段记录并脱敏，日志模式及历史 schema 保持原合同。
- TLS 测试夹具模式经私有 stdin/JSONL 的 `{type:'response_mode',port,mode}` 设置到唯一已启动上游并确认同字段，默认 `json`。每个请求开始时固定模式。测试头 `x-fixture-mode` 按未登记字段删除。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 合法未知头、代理/CDN 头及大小写重复项 | 全部逐项删除，记录固定原因 |
| 未登记头包含非法格式 | `invalid_header/400`，先校验再过滤 |
| 已登记单值字段重复 | `duplicate_header/400` |
| 已登记上下文与显式 context 冲突 | `context_conflict/400` |
| 已登记上下文为空或超长 | `invalid_context/400` |
| 普通 API 额外 beta 或版本不符 | `unsupported_parameter/422`，发送前拒绝 |
| Connection 声明某个已登记字段 | 按连接级原因删除 |

### 5. Scenarios and Examples

- 正常：`headers: [['Accept-Language','zh-CN'],['accept-language','en-US;q=0.8']]`，实收为 `zh-CN, en-US;q=0.8`，完整覆盖同名默认值。
- 边界：`X-Forwarded-For` 与 `x-forwarded-for` 同时输入，各有删除决定，业务继续发送一次。`constructor` 保持普通未知头语义。
- 错误用法：把历史响应中的 `x-new-api-version` 或任意 `x-claude-code-*` 当作调用方协议准入依据。正确做法：按来源阶段和固定版本定义登记精确字段。
- 错误用法：为测试响应模式在生产白名单登记 `x-fixture-mode`。正确做法：发送前通过夹具私有控制通道设置并确认模式。

### 6. Tests Required

- `tests/unit/header-policy.test.ts`：全部协议字段、大小写、多值顺序、未知及原型属性名、名单外重复、格式错误与名单内冲突。
- `tests/integration/control.test.ts`：HTTP/信封共享过滤，原始入站与删除原因可见，`cc_prepared` 排除未知字段，日志秘密继续脱敏。
- `tests/native/native.test.ts`：普通/原生输入的独立 TLS 实收排除代理/CDN/new-api/客户端字段，三个可选协议字段及多值保持，CCH、正文和单次发送正确。
- `tests/native/tls-verifier.test.ts`：夹具私有模式实际驱动错误、长流、取消、部分读取及重建；最终采集排除测试头，双实际 CLI 各三个子代理保持隔离。
- `bun run typecheck`、单元及控制集成须通过。`test:native`、`test:tls` 使用固定原版 293、合成凭据和无外网环境。

