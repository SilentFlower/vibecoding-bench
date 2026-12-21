# Claude V2 WebSearch 技术设计

## 边界和依据

- 公开入口使用 `services/gateway/src/service/gateway.rs` 已有的 V2 账号筛选、主会话和辅助轮归属。该文件目前以 `auxiliary_session_prefix` 给辅助轮建立独立执行键，并保留公开会话的账号和用量归属。参考约束见 `.trellis/spec/orchestrator/backend/account-runtime-v3.md` 的 V2 工具回执章节和 `.trellis/spec/gateway/backend/service-architecture.md` 的 V2 OAuth 文件章节。
- 现有 Gemini WebSearch 在 `services/gateway/src/service/gemini/websearch.rs` 定义查询解析、域名匹配、原工具轮账号归属与返回格式。复用语义相同的协议能力。执行保留在 Claude V2 的账号进程。
- Magpie 的 `internal/claudetui/tui.go:1850` 按请求为交互 CLI 启用 WebSearch，`internal/claudetui/transcript.go:76` 提取 `toolUseResult`，`internal/gateway/claude_subscription.go:5335` 读取其查询和结果，`internal/gateway/anthropic.go:2006` 编码 Claude 搜索块。固定 PTY 的用户档案行同时具备 `message.content[].tool_use_id`、`sourceToolAssistantUUID` 和 `toolUseResult`。其结果项带内层服务器调用 ID 以及标题和 URL，回执记录实际 `searchCount`。
- Flower2API 的 `images/account/tui_session.py` 创建 PTY、启动工具默认关闭的账号进程。 `tui-mod/hooks/session.js` 把工具及回执交给客户端。 `tui-direct-mod/hooks/engine.js` 和 `tui_direct.py` 绑定核心引擎的原生请求、预留、进程、账号凭据和出站许可。公开响应经 `tui_source.py` 交付，非流式经 `tui_message_json.py` 收口。

## 处理路径

1. 在正常鉴权和 V2 选择链上识别准确的独立服务器工具声明。普通客户端工具 `WebSearch` 仍按原声明处理。将文本查询、合法域名条件及次数限制绑定到本次已授权的搜索运行。
2. 复用原会话/子轮归属及账号准入。搜索使用可单独回收的内部交互轮，保留父会话的工具等待和公开 Session ID。对独立会话使用正常的账号与模型选择。当前账号不可用、错绑、策略拒绝或许可失效时沿既有拒绝路径。
3. 原版 PTY 消费本轮标记后，受管会话 Mod 通过原版 `$.tool.call` 调用内置 WebSearch。CLI 的常规权限检查继续生效。账号源批准且只接收该进程的一笔模型 HTTPS，核对当前主体及预留、账号凭据、URL、模型、查询、域名声明和次数上限。直接由 CLI 的 SDK 组装正文及签名。
4. 收集同次 `$.tool.call` 返回的结构化记录。已核验的 2.1.293 回执含查询、实际尝试次数及来源。它把工具失败记录为文本。原进程在转交 SSE 终帧前通过受管传输通道提交同轮结构化调用、真实文本、错误码和实际用量。账号端沿本次 HTTPS 票据核对并单次收录。有效回执的来源由内置工具记录提供。
5. 通过现有消息事件路径按原始顺序交付文本、`server_tool_use` 和 `web_search_tool_result`。原始上游报告的用量与工具尝试次数分别核验。`auto` 合法零次时保留真实文本及零次计量。域规则原样发送，来源按主机名、路径前缀和路径通配符复查。缺失、错绑或超额回执沿既有模型事件错误收口。主会话的客户端工具和回填使用原账本。

## 实现验证关注点

- 模型用量与搜索次数各按真实回执核对。结果只来自该次工具执行。已成功的空回执保留空来源集合。
- 原版 CLI 的工具权限、子请求 origin、工具参数与原生档案形状均以 2.1.293 实测为准。检查父轮等回执时的账号进程准入及搜索完成后的归还，覆盖搜索和外层工具互相等待的场景。
- 验收复用 `verify_tui_concurrency.Terminal` 的 PTY 和 `verify_tui_cold_history` 的隔离网关、账号发送器和 TLS 夹具。与 Magpie 的证据对照时保留原文件供监督窗口查验。
