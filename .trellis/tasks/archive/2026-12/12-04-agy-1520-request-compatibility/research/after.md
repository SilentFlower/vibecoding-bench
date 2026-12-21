# 双核请求兼容复验

基线为 `flower2api@fc986626`。以下矩阵分别经过 V1 请求解码和 V2 监督器提交预检。正式入口、原厂模型实收和物理收口的验证另列于后。

| 输入 | V1 修复前 | V1 修复后 | V2 修复前 | V2 修复后 |
|---|---|---|---|---|
| 普通文本 | 接受 | 接受 | 接受 | 接受 |
| 提及同事 | 接受 | 接受 | 拒绝 agy_tui_terminal_text_unsupported /body/contents/0/parts | 接受 |
| 接口路径起头 | 接受 | 接受 | 拒绝 agy_tui_terminal_text_unsupported /body/contents/0/parts | 接受 |
| 感叹号起头 | 接受 | 接受 | 拒绝 agy_tui_terminal_text_unsupported /body/contents/0/parts | 接受 |
| 当前正文中的邮箱 | 接受 | 接受 | 接受 | 接受 |
| 多行正文 | 接受 | 接受 | 接受 | 接受 |
| 同一条文字拆成两个 Part | 接受，文本为 '甲\n乙' | 接受，文本为 '甲乙' | 接受，文本为 '甲乙' | 接受，文本为 '甲乙' |
| 短历史含邮箱，允许工具 | 接受 | 接受 | 接受，需要历史读页工具 | 接受 |
| 短历史含邮箱，禁用工具 | 接受 | 接受 | 拒绝 agy_tui_history_reader_required | 接受 |
| 短历史普通字，禁用工具 | 接受 | 接受 | 接受 | 接受 |
| 已配对的旧工具 | 接受 | 接受 | 接受 | 接受 |
| 旧工具 ID 错配 | 拒绝 ambiguous_or_unknown_function_response | 接受 | 接受 | 接受 |
| 截断后只余旧回填 | 拒绝 ambiguous_or_unknown_function_response | 接受 | 接受 | 接受 |
| 旧结果重复出现 | 拒绝 ambiguous_or_unknown_function_response | 接受 | 接受 | 接受 |
| 两个已结束旧轮复用 ID | 拒绝 invalid_gemini_function_call | 接受 | 接受 | 接受 |
| 旧调用缺结果 | 拒绝 missing_function_response | 接受 | 接受 | 接受 |
| 旧回填带 willContinue=false | 拒绝 unsupported_gemini_field | 接受 | 接受 | 接受 |
| 旧回填带 scheduling=WHEN_IDLE | 拒绝 unsupported_gemini_field | 接受 | 接受 | 接受 |
| 旧回填带空 parts | 拒绝 unsupported_gemini_field | 接受 | 接受 | 接受 |
| 旧回填含 PNG 附件 | 拒绝 unsupported_gemini_field | 接受 | 接受 | 接受 |
| 前轮模型输出是一张 PNG | 拒绝 invalid_gemini_media | 接受 | 接受 | 接受 |
| 仅有旧签名元数据的模型 Part | 拒绝 invalid_gemini_part | 接受 | 接受 | 接受 |
| 空配置 | 接受 | 接受 | 接受 | 接受 |
| candidateCount=1 | 拒绝 unsupported_gemini_field | 接受 | 接受 | 接受 |
| candidateCount=2 | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_generation_parameter | 拒绝 agy_tui_input_unsupported /body/generationConfig/candidateCount | 拒绝 agy_tui_input_unsupported /body/generationConfig/candidateCount |
| stopSequences=[] | 拒绝 unsupported_gemini_field | 接受 | 接受 | 接受 |
| 非空停止词 | 拒绝 unsupported_gemini_field | 接受，公开网关按可见正文匹配 | 拒绝 agy_tui_input_unsupported /body/generationConfig/stopSequences | 接受，公开网关按可见正文匹配 |
| responseMimeType=text/plain | 拒绝 unsupported_gemini_field | 接受 | 接受 | 接受 |
| responseMimeType=application/json | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_generation_parameter | 拒绝 agy_tui_input_unsupported /body/generationConfig/responseMimeType | 拒绝 agy_tui_input_unsupported /body/generationConfig/responseMimeType |
| JSON 输出及 Schema | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field | 拒绝 agy_tui_input_unsupported /body/generationConfig/responseSchema | 拒绝 agy_tui_input_unsupported /body/generationConfig/responseSchema |
| responseModalities=[TEXT] | 接受 | 接受 | 接受 | 接受 |
| 多模态输出含 IMAGE | 拒绝 unsupported_gemini_output_modality | 拒绝 unsupported_gemini_output_modality | 拒绝 agy_tui_input_unsupported /body/generationConfig/responseModalities | 拒绝 agy_tui_input_unsupported /body/generationConfig/responseModalities |
| maxOutputTokens=1024 | 接受，映射为 maxTokens | 接受，映射为 maxTokens | 接受 | 接受 |
| temperature=0.5 | 接受，采样值使用原生默认 | 接受，采样值使用原生默认 | 拒绝 agy_tui_input_unsupported /body/generationConfig/temperature | 接受，回执标明原厂默认 |
| topP=0.9 | 接受，采样值使用原生默认 | 接受，采样值使用原生默认 | 拒绝 agy_tui_input_unsupported /body/generationConfig/topP | 接受，回执标明原厂默认 |
| topK=40 | 拒绝 unsupported_gemini_field | 接受，采样值使用原生默认 | 拒绝 agy_tui_input_unsupported /body/generationConfig/topK | 接受，回执标明原厂默认 |
| seed=1 | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field | 拒绝 agy_tui_input_unsupported /body/generationConfig/seed | 拒绝 agy_tui_input_unsupported /body/generationConfig/seed |
| responseLogprobs=false | 拒绝 unsupported_gemini_field | 接受 | 拒绝 agy_tui_input_unsupported /body/generationConfig/responseLogprobs | 接受 |
| 顶层 cachedContent | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field | 拒绝 agy_tui_input_unsupported /body/cachedContent | 拒绝 agy_tui_input_unsupported /body/cachedContent |
| 仅用省略 role 的用户消息 | 接受 | 接受 | 接受 | 接受 |
| 系统段 parts 为空 | 拒绝 invalid_system_parts | 接受 | 拒绝 invalid_system_parts /body/systemInstruction/parts | 接受 |
| 系统段有空字符串 | 接受 | 接受 | 接受 | 接受 |
| 指定提醒索引时用户省略 role | 拒绝 invalid_system_reminder_target | 接受 | 接受 | 接受 |
| 正常无参声明 | 接受 | 接受 | 接受 | 接受 |
| 点号函数名 | 拒绝 invalid_tool_name | 接受 | 拒绝 invalid_tool_name /body/tools/0/functionDeclarations/0/name | 接受 |
| 冒号函数名 | 拒绝 invalid_tool_name | 接受 | 拒绝 invalid_tool_name /body/tools/0/functionDeclarations/0/name | 接受 |
| 数字开头函数名 | 拒绝 invalid_tool_name | 接受 | 拒绝 invalid_tool_name /body/tools/0/functionDeclarations/0/name | 接受 |
| 有下划线的函数名 | 接受 | 接受 | 接受 | 接受 |
| 缺省阻塞的显式写法 | 拒绝 unsupported_gemini_field | 接受 | 接受 | 接受 |
| 异步声明 | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field /body/tools/0/functionDeclarations/0 | 拒绝 unsupported_gemini_field /body/tools/0/functionDeclarations/0 |
| 函数返回 Schema | 拒绝 unsupported_gemini_field | 接受 | 拒绝 unsupported_gemini_field /body/tools/0/functionDeclarations/0 | 接受 |
| 函数返回 JSON Schema | 拒绝 unsupported_gemini_field | 接受 | 拒绝 unsupported_gemini_field /body/tools/0/functionDeclarations/0 | 接受 |
| 输入参数名 toolSummary | 拒绝 reserved_tool_summary | 接受 | 拒绝 reserved_tool_summary /body/tools/0/functionDeclarations/0/parameters | 接受 |
| 入参显式 JSON Schema | 接受 | 接受 | 接受 | 接受 |
| 禁用工具且声明返回 Schema | 拒绝 unsupported_gemini_field | 接受 | 拒绝 unsupported_gemini_field /body/tools/0/functionDeclarations/0 | 接受 |
| 模式 AUTO | 接受 | 接受 | 接受 | 接受 |
| 模式 NONE | 接受 | 接受 | 接受 | 接受 |
| 模式 ANY | 拒绝 unsupported_gemini_tool_mode | 拒绝 unsupported_gemini_tool_mode | 拒绝 unsupported_gemini_tool_mode /body/toolConfig/functionCallingConfig/mode | 拒绝 unsupported_gemini_tool_mode /body/toolConfig/functionCallingConfig/mode |
| 模式 VALIDATED | 拒绝 unsupported_gemini_tool_mode | 拒绝 unsupported_gemini_tool_mode | 拒绝 unsupported_gemini_tool_mode /body/toolConfig/functionCallingConfig/mode | 拒绝 unsupported_gemini_tool_mode /body/toolConfig/functionCallingConfig/mode |
| 模式 MODE_UNSPECIFIED | 拒绝 unsupported_gemini_tool_mode | 接受 | 拒绝 unsupported_gemini_tool_mode /body/toolConfig/functionCallingConfig/mode | 接受 |
| AUTO 带工具名单 | 拒绝 unsupported_gemini_field | 接受 | 接受 | 接受 |
| PNG | 接受 | 接受 | 接受 | 接受 |
| 仅图 | 接受 | 接受 | 接受 | 接受 |
| WAV | 接受 | 接受 | 拒绝 unsupported_gemini_media_type /body/contents/0/parts/1/inlineData/mimeType | 拒绝 unsupported_gemini_media_type /body/contents/0/parts/1/inlineData/mimeType |
| PNG 带 displayName | 拒绝 invalid_gemini_media | 接受 | 拒绝 invalid_gemini_media /body/contents/0/parts/1/inlineData | 接受 |
| 坏 PNG | 拒绝 invalid_gemini_png | 拒绝 invalid_gemini_png | 拒绝 invalid_gemini_png /body/contents/0/parts/1/inlineData/data | 拒绝 invalid_gemini_png /body/contents/0/parts/1/inlineData/data |
| 按 URI 的 fileData | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field | 拒绝 agy_tui_input_unsupported /body/contents/0/parts/1/fileData | 拒绝 agy_tui_input_unsupported /body/contents/0/parts/1/fileData |
| 同一个纯文本请求，打开 GIF 拆帧 | 接受 | 接受 | 拒绝 agy_tui_operation_unsupported | 接受 |
| 显式空 safetySettings | 接受 | 接受 | 接受 | 接受 |
| JSON Schema 根引用一个对象 | 拒绝 unsupported_tool_schema | 接受 | 拒绝 unsupported_tool_schema /body/tools/0/functionDeclarations/0/parametersJsonSchema | 接受 |
| 65 个字母的函数名称 | 拒绝 invalid_tool_name | 接受 | 拒绝 invalid_tool_name /body/tools/0/functionDeclarations/0/name | 接受 |
| 显式空输入数组 | 拒绝 invalid_gemini_contents | 拒绝 invalid_gemini_contents | 拒绝 agy_tui_input_unsupported /body/contents | 拒绝 agy_tui_input_unsupported /body/contents |
| 系统文本全空格 | 接受 | 接受 | 接受 | 接受 |
| 系统段包含一个合法文字和一个未知类型 | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field /body/systemInstruction/parts/1 | 拒绝 unsupported_gemini_field /body/systemInstruction/parts/1 |
| 媒体输出后继续问新问题 | 拒绝 invalid_gemini_media | 接受 | 接受 | 接受 |
| 两个连续用户消息 | 接受 | 接受 | 接受 | 接受 |
| 末条只有空白 | 接受 | 接受 | 拒绝 agy_tui_input_unsupported /body/contents/0/parts | 拒绝 agy_tui_input_unsupported /body/contents/0/parts |
| 显式空 tools 列表 | 接受 | 接受 | 接受 | 接受 |
| 旧模型返回代码执行资料 | 拒绝 unsupported_gemini_field | 接受 | 拒绝 agy_tui_input_unsupported /body/contents/1/parts/0 | 接受 |

## 实际交付

- 真实 V1 在断网容器中收到错配旧 ID 的两侧只读记录、原始 PNG 与标签，以及当前连续文本。带根引用、返回声明和业务参数 `toolSummary` 的 `docs:lookup` 经真实 MCP 发出并按原 ID 回填。三次本地模型提交。模型目录明确登记该模型支持 PNG。

- 固定 V2 以一次正文投递处理 @、邮箱、行首命令样式的普通问题。禁止工具的短历史中，模型同次收到了旧邮箱和当前问题，调用方工具数为零。新旧命名图片对应了两种实收颜色。四种扩展工具名称均按原名、参数和 ID 完成往返。

- 4,172,118 字节的 V2 历史、48 项工具及冷恢复、暖轮换图和连续纯图使用原生回环验收。被改动的旧图产生零次新模型提交。一个停止词先于工具的 V2 原生轮已关闭信箱，下次同一公开会话提交单条新问题时收到了已确认的可见历史。

- Gemini 和 Messages 的普通与流式 HTTP 经过真实网关及 SQLite，合成发送器按“原文结”“束隐藏”分两帧回送，客户端只见“原文”，Messages 的停止原因和字符串分别为 `stop_sequence` 与“结束”。另测后置调用对应作业取消和真实收口，未对外登记工具回执。V1 和 V2 的采样值回执均标明 `native_default`。网关保留原厂报告的实际用量。

- V1 的 `maxOutputTokens` 维持原生字段映射。V2 的固定交互 CLI 使用原厂上限。返回 Schema 随声明交给模型，业务方仍接收原返回对象。

本机验收记录位于 `/var/tmp/flower-agy-compat-impl.9imw9snL`。公开 HTTP、原厂进程及解析矩阵使用互相独立的夹具。

## 续轮复核

- V1 真实模型的最终请求中，函数声明、历史调用、历史结果使用同一受管名称，且历史调用的参数结构与声明相符。客户端收到的原名为 `docs:lookup`，原调用 ID 为 `fixture-owned-call`。详见本机 `verified-v1-wire.log` 对应的 `source-requests.json`。
- V2 的纯文本停止轮在完整历史和重启后的增量续问中均只恢复可见正文。停止早于工具时收回该轮实际 PTY。重复两轮大历史测试，小检查点为 640 字节，独立历史段为 4,157,708 字节，重启后同一公开会话继续生成。
- 请求内的业务材料保存在会话私有目录。已确认的新增消息按段追加。检查点只引用段摘要和精确长度。只有历史摘要的旧版会话在缺少前缀时，可随同一会话补发完整公开历史。

最终登记 V1 为 `4e653248e520cc7900e03282dcb6c31dbfe72edb48bff6d524a8fa1d012d3db7`，V2 为 `6ede31509aec91b9f54215211dfbde4b6c7a7f63c3fc3ee16c5f68ca314db64a`。双核包 273774 字节，SHA-256 为 `da88c860c81c9babfa6416b70e8e4a8eb98d64401f70c63f13d157968b781b25`。
