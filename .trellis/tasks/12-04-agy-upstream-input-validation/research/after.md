# AGY 1.5.20 输入兼容验证

两列内核结果分别取自 V1 正常请求解码和 V2 监督器提交预检。每版使用相同的 93 个输入。V1 拒绝由 23 组降到 14 组，V2 由 26 组降到 17 组。两组采样参数的既有原生默认处理单独列出。

| 分组 | 输入 | V1 原结果 | V1 当前 | V2 原结果 | V2 当前 |
| --- | --- | --- | --- | --- | --- |
| 正文与历史 | 普通文本 | 接受 | 接受 | 接受 | 接受 |
| 正文与历史 | 提及同事 | 接受 | 接受 | 接受 | 接受 |
| 正文与历史 | 接口路径起头 | 接受 | 接受 | 接受 | 接受 |
| 正文与历史 | 感叹号起头 | 接受 | 接受 | 接受 | 接受 |
| 正文与历史 | 当前正文中的邮箱 | 接受 | 接受 | 接受 | 接受 |
| 正文与历史 | 多行正文 | 接受 | 接受 | 接受 | 接受 |
| 正文与历史 | 同一条文字拆成两个 Part | 接受，文本为 '甲乙' | 接受，文本为 '甲乙' | 接受，文本为 '甲乙' | 接受，文本为 '甲乙' |
| 正文与历史 | 短历史含邮箱，允许工具 | 接受 | 接受 | 接受 | 接受 |
| 正文与历史 | 短历史含邮箱，禁用工具 | 接受 | 接受 | 接受 | 接受 |
| 正文与历史 | 短历史普通字，禁用工具 | 接受 | 接受 | 接受 | 接受 |
| 历史导入 | 已配对的旧工具 | 接受 | 接受 | 接受 | 接受 |
| 历史导入 | 旧工具 ID 错配 | 接受 | 接受 | 接受 | 接受 |
| 历史导入 | 截断后只余旧回填 | 接受 | 接受 | 接受 | 接受 |
| 历史导入 | 旧结果重复出现 | 接受 | 接受 | 接受 | 接受 |
| 历史导入 | 两个已结束旧轮复用 ID | 接受 | 接受 | 接受 | 接受 |
| 历史导入 | 旧调用缺结果 | 接受 | 接受 | 接受 | 接受 |
| 历史导入 | 旧回填带 willContinue=false | 接受 | 接受 | 接受 | 接受 |
| 历史导入 | 旧回填带 scheduling=WHEN_IDLE | 接受 | 接受 | 接受 | 接受 |
| 历史导入 | 旧回填带空 parts | 接受 | 接受 | 接受 | 接受 |
| 历史导入 | 旧回填含 PNG 附件 | 接受 | 接受 | 接受 | 接受 |
| 历史导入 | 前轮模型输出是一张 PNG | 接受 | 接受 | 接受 | 接受 |
| 历史导入 | 仅有旧签名元数据的模型 Part | 接受 | 接受 | 接受 | 接受 |
| 生成参数 | 空配置 | 接受 | 接受 | 接受 | 接受 |
| 生成参数 | candidateCount=1 | 接受 | 接受 | 接受 | 接受 |
| 生成参数 | candidateCount=2 | 拒绝 unsupported_gemini_generation_parameter | 拒绝 unsupported_gemini_generation_parameter | 拒绝 agy_tui_input_unsupported /body/generationConfig/candidateCount | 拒绝 agy_tui_input_unsupported /body/generationConfig/candidateCount |
| 生成参数 | stopSequences=[] | 接受 | 接受 | 接受 | 接受 |
| 生成参数 | 非空停止词 | 接受 | 接受 | 接受 | 接受 |
| 生成参数 | responseMimeType=text/plain | 接受 | 接受 | 接受 | 接受 |
| 生成参数 | responseMimeType=application/json | 拒绝 unsupported_gemini_generation_parameter | 拒绝 unsupported_gemini_generation_parameter | 拒绝 agy_tui_input_unsupported /body/generationConfig/responseMimeType | 拒绝 agy_tui_input_unsupported /body/generationConfig/responseMimeType |
| 生成参数 | JSON 输出及 Schema | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field | 拒绝 agy_tui_input_unsupported /body/generationConfig/responseSchema | 拒绝 agy_tui_input_unsupported /body/generationConfig/responseSchema |
| 生成参数 | responseModalities=[TEXT] | 接受 | 接受 | 接受 | 接受 |
| 生成参数 | 多模态输出含 IMAGE | 拒绝 unsupported_gemini_output_modality | 拒绝 unsupported_gemini_output_modality | 拒绝 agy_tui_input_unsupported /body/generationConfig/responseModalities | 拒绝 agy_tui_input_unsupported /body/generationConfig/responseModalities |
| 生成参数 | maxOutputTokens=1024 | 接受，映射为 maxTokens | 接受，映射为 maxTokens | 接受 | 接受 |
| 生成参数 | temperature=0.5 | 接受，采样值使用原生默认 | 接受，采样值使用原生默认 | 接受 | 接受 |
| 生成参数 | topP=0.9 | 接受，采样值使用原生默认 | 接受，采样值使用原生默认 | 接受 | 接受 |
| 生成参数 | topK=40 | 接受，采样值使用原生默认 | 接受，采样值使用原生默认 | 接受 | 接受 |
| 生成参数 | seed=1 | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field | 拒绝 agy_tui_input_unsupported /body/generationConfig/seed | 拒绝 agy_tui_input_unsupported /body/generationConfig/seed |
| 生成参数 | responseLogprobs=false | 接受 | 接受 | 接受 | 接受 |
| 请求与系统段 | 顶层 cachedContent | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field | 拒绝 agy_tui_input_unsupported /body/cachedContent | 拒绝 agy_tui_input_unsupported /body/cachedContent |
| 请求与系统段 | 仅用省略 role 的用户消息 | 接受 | 接受 | 接受 | 接受 |
| 请求与系统段 | 系统段 parts 为空 | 接受 | 接受 | 接受 | 接受 |
| 请求与系统段 | 系统段有空字符串 | 接受 | 接受 | 接受 | 接受 |
| 请求与系统段 | 指定提醒索引时用户省略 role | 接受 | 接受 | 接受 | 接受 |
| 工具声明与模式 | 正常无参声明 | 接受 | 接受 | 接受 | 接受 |
| 工具声明与模式 | 点号函数名 | 接受 | 接受 | 接受 | 接受 |
| 工具声明与模式 | 冒号函数名 | 接受 | 接受 | 接受 | 接受 |
| 工具声明与模式 | 数字开头函数名 | 接受 | 接受 | 接受 | 接受 |
| 工具声明与模式 | 有下划线的函数名 | 接受 | 接受 | 接受 | 接受 |
| 工具声明与模式 | 缺省阻塞的显式写法 | 接受 | 接受 | 接受 | 接受 |
| 工具声明与模式 | 异步声明 | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field /body/tools/0/functionDeclarations/0 | 拒绝 unsupported_gemini_field /body/tools/0/functionDeclarations/0/behavior |
| 工具声明与模式 | 函数返回 Schema | 接受 | 接受 | 接受 | 接受 |
| 工具声明与模式 | 函数返回 JSON Schema | 接受 | 接受 | 接受 | 接受 |
| 工具声明与模式 | 输入参数名 toolSummary | 接受 | 接受 | 接受 | 接受 |
| 工具声明与模式 | 入参显式 JSON Schema | 接受 | 接受 | 接受 | 接受 |
| 工具声明与模式 | 禁用工具且声明返回 Schema | 接受 | 接受 | 接受 | 接受 |
| 工具声明与模式 | 模式 AUTO | 接受 | 接受 | 接受 | 接受 |
| 工具声明与模式 | 模式 NONE | 接受 | 接受 | 接受 | 接受 |
| 工具声明与模式 | 模式 ANY | 拒绝 unsupported_gemini_tool_mode | 拒绝 unsupported_gemini_tool_mode | 拒绝 unsupported_gemini_tool_mode /body/toolConfig/functionCallingConfig/mode | 拒绝 unsupported_gemini_tool_mode /body/toolConfig/functionCallingConfig/mode |
| 工具声明与模式 | 模式 VALIDATED | 拒绝 unsupported_gemini_tool_mode | 拒绝 unsupported_gemini_tool_mode | 拒绝 unsupported_gemini_tool_mode /body/toolConfig/functionCallingConfig/mode | 拒绝 unsupported_gemini_tool_mode /body/toolConfig/functionCallingConfig/mode |
| 工具声明与模式 | 模式 MODE_UNSPECIFIED | 接受 | 接受 | 接受 | 接受 |
| 工具声明与模式 | AUTO 带工具名单 | 接受 | 接受 | 接受 | 接受 |
| 附件 | PNG | 接受 | 接受 | 接受 | 接受 |
| 附件 | 仅图 | 接受 | 接受 | 接受 | 接受 |
| 附件 | WAV | 接受 | 接受 | 拒绝 unsupported_gemini_media_type /body/contents/0/parts/1/inlineData/mimeType | 拒绝 unsupported_gemini_media_type /body/contents/0/parts/1/inlineData/mimeType |
| 附件 | PNG 带 displayName | 接受 | 接受 | 接受 | 接受 |
| 附件 | 坏 PNG | 拒绝 invalid_gemini_png | 拒绝 invalid_gemini_png | 拒绝 invalid_gemini_png /body/contents/0/parts/1/inlineData/data | 拒绝 invalid_gemini_png /body/contents/0/parts/1/inlineData/data |
| 附件 | 按 URI 的 fileData | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field | 拒绝 agy_tui_input_unsupported /body/contents/0/parts/1/fileData | 拒绝 agy_tui_input_unsupported /body/contents/0/parts/1/fileData |
| 请求与系统段 | 同一个纯文本请求，打开 GIF 拆帧 | 接受 | 接受 | 接受 | 接受 |
| 请求与系统段 | 显式空 safetySettings | 接受 | 接受 | 接受 | 接受 |
| 工具声明与模式 | JSON Schema 根引用一个对象 | 接受 | 接受 | 接受 | 接受 |
| 工具声明与模式 | 65 个字母的函数名称 | 接受 | 接受 | 接受 | 接受 |
| 正文与历史 | 显式空输入数组 | 拒绝 invalid_gemini_contents | 拒绝 invalid_gemini_contents | 拒绝 agy_tui_input_unsupported /body/contents | 拒绝 agy_tui_input_unsupported /body/contents |
| 请求与系统段 | 系统文本全空格 | 接受 | 接受 | 接受 | 接受 |
| 请求与系统段 | 系统段包含一个合法文字和一个未知类型 | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field /body/systemInstruction/parts/1 | 拒绝 unsupported_gemini_field /body/systemInstruction/parts/1 |
| 附件 | 媒体输出后继续问新问题 | 接受 | 接受 | 接受 | 接受 |
| 正文与历史 | 两个连续用户消息 | 接受 | 接受 | 接受 | 接受 |
| 正文与历史 | 末条只有空白 | 接受 | 接受 | 拒绝 agy_tui_input_unsupported /body/contents/0/parts | 拒绝 agy_tui_input_unsupported /body/contents/0/parts |
| 请求与系统段 | 显式空 tools 列表 | 接受 | 接受 | 接受 | 接受 |
| 正文与历史 | 旧模型返回代码执行资料 | 接受 | 接受 | 接受 | 接受 |
| 补充组 | presencePenalty=0 | 拒绝 unsupported_gemini_field:/body/generationConfig/presencePenalty  | 接受 | 拒绝 agy_tui_input_unsupported /body/generationConfig/presencePenalty | 接受 |
| 补充组 | frequencyPenalty=0 | 拒绝 unsupported_gemini_field:/body/generationConfig/frequencyPenalty  | 接受 | 拒绝 agy_tui_input_unsupported /body/generationConfig/frequencyPenalty | 接受 |
| 补充组 | temperature=0.5 | 接受，采样值使用原生默认 | 接受，采样值使用原生默认 | 接受 | 接受 |
| 补充组 | 两个采样字段 | 拒绝 unsupported_gemini_field:/body/generationConfig/frequencyPenalty  | 接受，采样值使用原生默认 | 拒绝 agy_tui_input_unsupported /body/generationConfig/temperature | 接受 |
| 补充组 | responseLogprobs=true | 拒绝 unsupported_gemini_generation_parameter:/body/generationConfig/responseLogprobs  | 拒绝 unsupported_gemini_generation_parameter:/body/generationConfig/responseLogprobs  | 拒绝 agy_tui_input_unsupported /body/generationConfig/responseLogprobs | 拒绝 agy_tui_input_unsupported /body/generationConfig/responseLogprobs |
| 补充组 | 空标签 | 拒绝 unsupported_gemini_field:/body/labels  | 接受 | 拒绝 agy_tui_input_unsupported /body | 接受 |
| 补充组 | 空缓存引用 | 拒绝 unsupported_gemini_field:/body/cachedContent  | 接受 | 拒绝 agy_tui_input_unsupported /body/cachedContent | 接受 |
| 补充组 | PNG带thought=false | 拒绝 invalid_gemini_media:/body/contents/0/parts/1/inlineData  | 接受 | 拒绝 agy_tui_input_unsupported /body/contents/0/parts/1/inlineData | 接受 |
| 补充组 | 原PNG | 接受 | 接受 | 接受 | 接受 |
| 补充组 | 空工具参数 | 接受 | 接受 | 接受 | 接受 |
| 补充组 | 布尔属性 | 拒绝 invalid_tool_schema:/body/tools/0/functionDeclarations/0/parameters/properties/value  | 接受 | 拒绝 invalid_tool_schema:/body/tools/0/functionDeclarations/0/parameters/properties/value /body/tools/0/functionDeclarations/0/parametersJsonSchema | 接受 |
| 补充组 | 默认工具行为 | 拒绝 unsupported_gemini_field:/body/tools/0/functionDeclarations/0/behavior  | 接受 | 拒绝 unsupported_gemini_field:/body/tools/0/functionDeclarations/0/behavior /body/tools/0/functionDeclarations/0 | 接受 |
| 补充组 | 显式安全阈值 | 接受 | 接受 | 拒绝 agy_tui_input_unsupported /body/safetySettings | 拒绝 agy_tui_input_unsupported /body/safetySettings |
| 补充组 | 系统角色元数据 | 拒绝 unsupported_system_role  | 接受 | 拒绝 unsupported_system_role /body/systemInstruction/role | 接受 |

## 原厂和公开入口验证

- 固定 1.5.20 交互终端使用本机合成 Gemini 服务。红色 PNG 及原问题进入同一次模型请求。MCP 函数声明中的两个布尔属性分别为 true 和 false。新输入、原工具及 48 项声明、约 4 MB 冷暖历史、连续两轮纯图、停止词和原工具 ID 回填另行回归。
- 同一版本在交互模式使用文档列出的 `--json-schema` 时，原厂明确要求 json 或 stream-json 输出模式，进程在投递模型前退出。当前已绑定交互的响应 Schema 保留字段级传输错误。
- V1 在一笔普通请求中保留原 PNG 和用户问题。原生 MCP 服务经真实本机 HTTP tools/list 返回了 true 和 false 两个属性。前一版本已有原生模型收到相同种类的图片、工具和历史的证据。本批 V1 的新增组合仍缺模型侧实收回执。
- 原厂对同一测试参数分别返回 HTTP 400 INVALID_ARGUMENT、FAILED_PRECONDITION 和 OUT_OF_RANGE。V2 三次独立验收均仅投递一笔模型请求。监督器分别终止并返回原厂分类与 generationConfig.responseSchema。旧错误卡、旧日志和单独的界面文本均有负对照。
- 真实网关、HTTP 和 SQLite 配合合成发送器，累计 69 笔派发。新增 6 个 Gemini / Messages 普通、流式首帧前及首帧后拒绝场景，核对真实状态、单次派发、错误字段、流终止、诊断来源以及调试信息脱敏。
- V1、V2 的固定载体仍需可提交的消息、可解码的内嵌附件及可对应的实际工具结果。多候选、输出模态、受 Schema 约束的非文本输出、seed、输出概率、强制选函数、异步函数、缓存资源和文件 URI 在本批适配中没有相应的已验证传输途径。V2 目前采用图片附件，显式安全阈值需有可传递该阈值的模型入口。
