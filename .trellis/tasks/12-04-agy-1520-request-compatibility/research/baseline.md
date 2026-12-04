# AGY 1.5.20 的 V1 / V2 本地校验对照

核对基线为 2026-12-04 的远端 `flower2api@bc6dced9`。该提交的登记 V1 为 `0cb31c82`，V2 为 `ebe9120a`。本次回读 US 账号 14 的发送器也为 `ebe9120a`，环境代次 69。

## 证据范围

- 下表共有 79 个合成输入，每个分别运行于两个登记版本的代码。V1 使用真正的 Gemini 请求解码器，观察拒绝、生成的原生步骤和参数。V2 使用真正的 submit 入站校验，截取原生工作线程启动前的参数，再对冷历史调用该版本的历史归档与读页判定。表中“接受”表示通过对应适配层。模型支持和上游最终执行仍需按字段验收。
- 对短历史邮箱另跑一次完整 V2 监督器与固定 AGY 1.5.20 CLI 的断网回环。相同问题和相同 NONE 策略下，普通短历史到达模型接收端；加入邮箱后模型请求数为 0，私有诊断指向 /body/toolConfig/functionCallingConfig。
- 对 Messages 另用本分支构建的真实 HTTP 网关与合成账号发送器核对 6 个请求。下方记录对外状态、派发数和发送器实际拿到的字段。
- 此矩阵以调用方可触发的代表输入为单位。并发、身份与私有 IPC 的内部错误条件另按边界核对。表中回填用例均是已过旧轮、后面另有历史答复及独立新问题的冷导入，不能用作放宽活跃工具的依据。

## 对使用影响较大的发现

1. V2 当前正文会拒绝普通提及、以斜线开头的 API 路径、以英文感叹号开头的文字。冷历史只要含任意 @ 就要用读页工具，禁工具时几行含邮箱的旧聊天也会失败。
2. V1 明写单候选、纯文本输出或空停止词列表会拒绝；V2 接受这三个等价默认值。双核还会拒绝附带显示名的有效 PNG。
3. V1 用整段历史维护的 used 集合检查调用 ID，连两次各自已结束的旧工具轮复用同一 ID 都会被拒；旧结果的默认元数据也会被字段白名单拦住。V2 将这类已结束的记录作为只读资料。
4. 两个内核都先检查工具声明，再处理 NONE。即使客户明确禁用工具，带返回结构的声明也会让普通问题失败。带点号、冒号的函数名和解析后确实为对象的根 $ref 都被两版挡住。原生工具是否能按原名和原结构完成调用需要实测。
5. 采样值在 V1 记为使用原生默认；V2 主线拒绝。V1 将 maxOutputTokens 映射为原生 maxTokens，V2 主线拒绝。输出上限兼容另见修复分支的 9d384339。V1 接受普通函数声明时会向原生请求要求禁用并行调用，并登记其原因。
6. 带一个非空停止词或 top_k 的 Messages 请求，在隔离网关收到 HTTP 200，但出站缺少这两个字段。硬停止、强制工具和 JSON 输出等有实际语义，应分别验证能力和对外回报。

## 逐项实测

### 正文与历史

| 输入 | V1 | V2 |
|---|---|---|
| 普通文本 | 接受 | 接受 |
| 提及同事 | 接受 | 拒绝 agy_tui_terminal_text_unsupported /body/contents/0/parts |
| 接口路径起头 | 接受 | 拒绝 agy_tui_terminal_text_unsupported /body/contents/0/parts |
| 感叹号起头 | 接受 | 拒绝 agy_tui_terminal_text_unsupported /body/contents/0/parts |
| 当前正文中的邮箱 | 接受 | 接受 |
| 多行正文 | 接受 | 接受 |
| 同一条文字拆成两个 Part | 接受，文本为 '甲\n乙' | 接受，文本为 '甲乙' |
| 短历史含邮箱，允许工具 | 接受 | 接受，需要历史读页工具 |
| 短历史含邮箱，禁用工具 | 接受 | 拒绝 agy_tui_history_reader_required |
| 短历史普通字，禁用工具 | 接受 | 接受 |
| 显式空输入数组 | 拒绝 invalid_gemini_contents | 拒绝 agy_tui_input_unsupported /body/contents |
| 两个连续用户消息 | 接受 | 接受 |
| 末条只有空白 | 接受 | 拒绝 agy_tui_input_unsupported /body/contents/0/parts |
| 旧模型返回代码执行资料 | 拒绝 unsupported_gemini_field | 拒绝 agy_tui_input_unsupported /body/contents/1/parts/0 |

### 历史导入

| 输入 | V1 | V2 |
|---|---|---|
| 已配对的旧工具 | 接受 | 接受 |
| 旧工具 ID 错配 | 拒绝 ambiguous_or_unknown_function_response | 接受 |
| 截断后只余旧回填 | 拒绝 ambiguous_or_unknown_function_response | 接受 |
| 旧结果重复出现 | 拒绝 ambiguous_or_unknown_function_response | 接受 |
| 两个已结束旧轮复用 ID | 拒绝 invalid_gemini_function_call | 接受 |
| 旧调用缺结果 | 拒绝 missing_function_response | 接受 |
| 旧回填带 willContinue=false | 拒绝 unsupported_gemini_field | 接受 |
| 旧回填带 scheduling=WHEN_IDLE | 拒绝 unsupported_gemini_field | 接受 |
| 旧回填带空 parts | 拒绝 unsupported_gemini_field | 接受 |
| 旧回填含 PNG 附件 | 拒绝 unsupported_gemini_field | 接受 |
| 前轮模型输出是一张 PNG | 拒绝 invalid_gemini_media | 接受 |
| 仅有旧签名元数据的模型 Part | 拒绝 invalid_gemini_part | 接受 |

### 生成参数

| 输入 | V1 | V2 |
|---|---|---|
| 空配置 | 接受 | 接受 |
| candidateCount=1 | 拒绝 unsupported_gemini_field | 接受 |
| candidateCount=2 | 拒绝 unsupported_gemini_field | 拒绝 agy_tui_input_unsupported /body/generationConfig/candidateCount |
| stopSequences=[] | 拒绝 unsupported_gemini_field | 接受 |
| 非空停止词 | 拒绝 unsupported_gemini_field | 拒绝 agy_tui_input_unsupported /body/generationConfig/stopSequences |
| responseMimeType=text/plain | 拒绝 unsupported_gemini_field | 接受 |
| responseMimeType=application/json | 拒绝 unsupported_gemini_field | 拒绝 agy_tui_input_unsupported /body/generationConfig/responseMimeType |
| JSON 输出及 Schema | 拒绝 unsupported_gemini_field | 拒绝 agy_tui_input_unsupported /body/generationConfig/responseSchema |
| responseModalities=[TEXT] | 接受 | 接受 |
| 多模态输出含 IMAGE | 拒绝 unsupported_gemini_output_modality | 拒绝 agy_tui_input_unsupported /body/generationConfig/responseModalities |
| maxOutputTokens=1024 | 接受，映射为 maxTokens | 拒绝 agy_max_output_tokens_unsupported /body/generationConfig/maxOutputTokens |
| temperature=0.5 | 接受，采样值使用原生默认 | 拒绝 agy_tui_input_unsupported /body/generationConfig/temperature |
| topP=0.9 | 接受，采样值使用原生默认 | 拒绝 agy_tui_input_unsupported /body/generationConfig/topP |
| topK=40 | 拒绝 unsupported_gemini_field | 拒绝 agy_tui_input_unsupported /body/generationConfig/topK |
| seed=1 | 拒绝 unsupported_gemini_field | 拒绝 agy_tui_input_unsupported /body/generationConfig/seed |
| responseLogprobs=false | 拒绝 unsupported_gemini_field | 拒绝 agy_tui_input_unsupported /body/generationConfig/responseLogprobs |

### 请求与系统段

| 输入 | V1 | V2 |
|---|---|---|
| 顶层 cachedContent | 拒绝 unsupported_gemini_field | 拒绝 agy_tui_input_unsupported /body/cachedContent |
| 仅用省略 role 的用户消息 | 接受 | 接受 |
| 系统段 parts 为空 | 拒绝 invalid_system_parts | 拒绝 invalid_system_parts /body/systemInstruction/parts |
| 系统段有空字符串 | 接受 | 接受 |
| 指定提醒索引时用户省略 role | 拒绝 invalid_system_reminder_target | 接受 |
| 同一个纯文本请求，打开 GIF 拆帧 | 接受 | 拒绝 agy_tui_operation_unsupported |
| 显式空 safetySettings | 接受 | 接受 |
| 系统文本全空格 | 接受 | 接受 |
| 系统段包含一个合法文字和一个未知类型 | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field /body/systemInstruction/parts/1 |
| 显式空 tools 列表 | 接受 | 接受 |

### 工具声明与模式

| 输入 | V1 | V2 |
|---|---|---|
| 正常无参声明 | 接受 | 接受 |
| 点号函数名 | 拒绝 invalid_tool_name | 拒绝 invalid_tool_name /body/tools/0/functionDeclarations/0/name |
| 冒号函数名 | 拒绝 invalid_tool_name | 拒绝 invalid_tool_name /body/tools/0/functionDeclarations/0/name |
| 数字开头函数名 | 拒绝 invalid_tool_name | 拒绝 invalid_tool_name /body/tools/0/functionDeclarations/0/name |
| 有下划线的函数名 | 接受 | 接受 |
| 缺省阻塞的显式写法 | 拒绝 unsupported_gemini_field | 接受 |
| 异步声明 | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field /body/tools/0/functionDeclarations/0 |
| 函数返回 Schema | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field /body/tools/0/functionDeclarations/0 |
| 函数返回 JSON Schema | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field /body/tools/0/functionDeclarations/0 |
| 输入参数名 toolSummary | 拒绝 reserved_tool_summary | 拒绝 reserved_tool_summary /body/tools/0/functionDeclarations/0/parameters |
| 入参显式 JSON Schema | 接受 | 接受 |
| 禁用工具且声明返回 Schema | 拒绝 unsupported_gemini_field | 拒绝 unsupported_gemini_field /body/tools/0/functionDeclarations/0 |
| 模式 AUTO | 接受 | 接受 |
| 模式 NONE | 接受 | 接受 |
| 模式 ANY | 拒绝 unsupported_gemini_tool_mode | 拒绝 unsupported_gemini_tool_mode /body/toolConfig/functionCallingConfig/mode |
| 模式 VALIDATED | 拒绝 unsupported_gemini_tool_mode | 拒绝 unsupported_gemini_tool_mode /body/toolConfig/functionCallingConfig/mode |
| 模式 MODE_UNSPECIFIED | 拒绝 unsupported_gemini_tool_mode | 拒绝 unsupported_gemini_tool_mode /body/toolConfig/functionCallingConfig/mode |
| AUTO 带工具名单 | 拒绝 unsupported_gemini_field | 接受 |
| JSON Schema 根引用一个对象 | 拒绝 unsupported_tool_schema | 拒绝 unsupported_tool_schema /body/tools/0/functionDeclarations/0/parametersJsonSchema |
| 65 个字母的函数名称 | 拒绝 invalid_tool_name | 拒绝 invalid_tool_name /body/tools/0/functionDeclarations/0/name |

### 附件

| 输入 | V1 | V2 |
|---|---|---|
| PNG | 接受 | 接受 |
| 仅图 | 接受 | 接受 |
| WAV | 接受 | 拒绝 unsupported_gemini_media_type /body/contents/0/parts/1/inlineData/mimeType |
| PNG 带 displayName | 拒绝 invalid_gemini_media | 拒绝 invalid_gemini_media /body/contents/0/parts/1/inlineData |
| 坏 PNG | 拒绝 invalid_gemini_png | 拒绝 invalid_gemini_png /body/contents/0/parts/1/inlineData/data |
| 按 URI 的 fileData | 拒绝 unsupported_gemini_field | 拒绝 agy_tui_input_unsupported /body/contents/0/parts/1/fileData |
| 媒体输出后继续问新问题 | 拒绝 invalid_gemini_media | 接受 |

说明：表中“打开 GIF 拆帧的纯文本请求”是直接测试私有开关的反例。公开网关只有在账号开启拆帧并检测到 GIF 时才传入该标志，正常纯文本请求不会因账号开关而触发它。指定用户提醒索引的样本同样属于已投影的私有输入；本轮线上基线下，Gemini 原生入口的提醒选择另有分支改动。

## Messages 的实际出站

这里的 200 是合成发送器成功响应，用于验证公开网关的行为。真实内核的接受情况见上表。

| 输入 | HTTP | 到达发送器 | 转成的 generationConfig |
|---|---:|---:|---|
| Messages 带停止序列 | 200 | 1 | 无 |
| Messages 带 top_k | 200 | 1 | 无 |
| Messages 带 max_tokens | 200 | 1 | `{"maxOutputTokens": 128}` |
| Messages 带 temperature | 200 | 1 | `{"temperature": 0.3}` |
| Messages 带 top_p | 200 | 1 | `{"topP": 0.9}` |
| Messages 带 tool_choice=any | 400 | 0 | 无 |

## 共用网关、会话和资源边界

- 网关在发向内核之前处理型号目录、账户模态许可及 Gemini 思考档位；符合条件的 thinkingConfig 在选号后会移除。孤立地将该字段直接喂给 Python 内核会高估公开拒绝。
- 当前活跃的工具回填会核对原令牌、账号、会话、原调用与已经确认的结果。V2 还检查原生作业、等待时限与重复消费。已绑定会话检查模型、历史摘要、取消和不确定状态。普通历史导入与活跃回填应分开评估。
- 公共请求正文有 16 MiB 网关上限。V2 冷导入的大历史可以分页，直接放入提示词有固定版实测预算。媒体 MIME、实际字节及身份、权限等边界均需保留。真实逐类安全策略、工具调度方式、缓存引用、文件 URI 和多模态输出是各自独立的能力，本表只评价实际兼容行为。
- V1 在原生步骤间对相邻文本 Part 插入换行；V2 直接连接。本次实测了甲、乙两段。两者均通过入站，模型端文本可能不同。

## 核对位置

- [V1 输入、历史与生成参数](https://github.com/SilentFlower/vibecoding-bench/blob/bc6dced9/agy-candidates/native-1.5.20/services/orchestrator/agy_runtime/gemini_contract.py) · [V1 媒体](https://github.com/SilentFlower/vibecoding-bench/blob/bc6dced9/agy-candidates/native-1.5.20/services/orchestrator/agy_runtime/input_media.py)
- [V2 正文与参数](https://github.com/SilentFlower/vibecoding-bench/blob/bc6dced9/agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/interactive.py) · [V2 历史读页](https://github.com/SilentFlower/vibecoding-bench/blob/bc6dced9/agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_history.py) · [V2 作业归属](https://github.com/SilentFlower/vibecoding-bench/blob/bc6dced9/agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py)
- [Messages 转换](https://github.com/SilentFlower/vibecoding-bench/blob/bc6dced9/services/gateway/src/service/gemini/messages.rs) · [网关选号和工具回执](https://github.com/SilentFlower/vibecoding-bench/blob/bc6dced9/services/gateway/src/service/gemini.rs)
- Google 的生成配置定义说明单候选及普通文本的默认语义，函数声明定义包含返回 Schema。显示名可以作为附件引用，修复应保留命名语义。[生成配置](https://github.com/googleapis/googleapis/blob/master/google/ai/generativelanguage/v1beta/generative_service.proto) · [函数声明](https://github.com/googleapis/googleapis/blob/master/google/ai/generativelanguage/v1beta/content.proto) · [附件字段](https://aistudio.google.com/api-reference/caching)

## 本任务的实际实现基线

已于 flower2api 合并提交 `fc986626` 对 79 组输入再次做两个内核的独立进程对照。V1 各行结果与上表一致。V2 的 maxOutputTokens=1024 由拒绝变为接受。当前登记为 1.5.20 V1 `0cb31c82` 和 V2 `43cb8d43`。Gemini 提醒的公开网关路径已有独立修复，保留既有回归。
