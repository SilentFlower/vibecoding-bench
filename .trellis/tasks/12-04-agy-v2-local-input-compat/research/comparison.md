# 发行基线对照

对照版本为 flower2api 的 v1.52.1（d1b045d5，AGY V2 9fab3eae）。现场是同一笔 Gemini 流式入参的三次渠道重试，均落在第 227 条历史记录。历史标记本身区分不了形状错误和配对失败。研究只使用合成数据。

| 已检查的边界 | 现行行为与对照依据 | 需要验证的用户结果 |
|---|---|---|
| 历史调用、结果的归属 | AGY 的 client_history 遇到孤立结果、迟到结果或不匹配的 ID 时拒绝整轮；同名并行、显式 ID 倒序已通过。Claude V2 的 test_direct_repair_keeps_late_results_and_partial_current_group、test_split_assistant_and_user_rows_preserve_the_closed_tool_group 分别覆盖迟到回执及分开的相邻行。AGY 的 gemini_contract.native_history 已有旧工具资料降级表示。 | 保留旧记录的顺序、ID、结果和图片；存在歧义时保留原文并明确归属未知。相同名字的两次调用各自可辨。 |
| Gemini 的工具结果元数据 | AGY 的历史只允许 id/name/response/parts。加入 scheduling 或 willContinue=false 的合成回执在与事故相同处误拒。Magpie 的网关先解读 Gemini Part，TUI 插件在恢复上下文时保留工具记录文本。其 turnOf 与 seedSteps 实测保留了错配编号的旧结果与新问题。 | 旧记录的调度/分块信息作为资料，分块终态与真实 MCP 回填单独处理。 |
| 结构化结果与媒体 | AGY _record_value 递归扫描普通 JSON 的 inlineData。合成工具参数及结果里的普通业务键均复现 invalid_gemini_media。Claude V2 有 test_metadata_is_private_but_nested_tool_data_is_business，并按协议块识别结果图片。 | 仅标准消息/工具结果 Part 承担附件语义；普通对象保留 JSON 类型与值。已有历史真实附件兼容形式按已有测试核对。 |
| 工具声明、生成参数 | 已实测省略工具模式通过，MODE_UNSPECIFIED 触发 400；它的原厂语义须独立核实。AGY 另有 schema、允许列表、生成字段及长历史分页所需工具的约束。Claude V2 区分 API 形状、原生可传选项及终端输入策略。 | 分清等价默认、原厂能交付的值和要求实际执行的约束；以实际提交、输出或准确的能力错误验收。 |
| 其他本地拒绝 | 需沿公开 Gemini/Messages 转换、网关、账号收件与 AGY 监督器、历史/当前轮、原会话恢复和开流几处逐类核查。以 Claude V2 的 input_message、split_reply、ColdHistory、恢复账本与实测结果为参照。 | 每个进入用户路径的拒绝类均列出入口、触发条件、处置、证据；已支持项锁定正例，真实能力差异给出可定位理由。 |
| 当前真实工具回填 | AGY _attach / finish_tools 绑定原作业和调用身份；Claude V2 按会话、原工具及一次消费规则恢复。Magpie 的实时结果按 tool_call_id 查等待中的调用。 | 合法回填完成原轮一次；错误身份、迟到、重复或交错的结果无法唤醒别的工具。 |

对照源码：本仓 images/account/tui_cold_history.py、tui_messages.py、tui_input_policy.py、tui_session.py、tui_reconnect.py；services/gateway/src/service/gemini.rs 与反重力 Messages 入口；agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime 中的 tui_supervisor.py、interactive.py、tui_history.py、gemini_contract.py、contract.py、tui_caller_tools.py、tui_rejections.py。Magpie 网关 b614dfff 的 internal/gateway/gemini.go:329，TUI 插件 0.1.18 的 packages/agy-tui/index.mjs:463、550、1702。以两种协议各自的形状为准。

复验当前基线：从代码根将 PYTHONPATH 指向 agy-candidates/tui-1.5.20/services/orchestrator 与 services/orchestrator，然后执行 research/baseline.py。其余回环用仓库的固定 1.5.20 官方 CLI，断网条件下让合成模型记录看到的上下文、工具声明、附件和提交次数。

## 核验结果

初次单账号热更是 `c1b9edca`。US 账号 14 的正式 Gemini 流式请求 `298944c4-0639-45e6-aeda-4fb686b9387c` 带 229 条内容，第 227 条是有错配 ID、调度元数据和业务 JSON 的旧回填。响应 HTTP 200，模型复述只存在于旧回填中的随机编号，工具调用 0 次，临时令牌已回收。原事故载荷中具体是哪一项触发旧版拒绝仍不确定。

| 用户输入或结果 | AGY V2 的处理及范围 | 可重复核对的依据 |
|---|---|---|
| 外部历史缺调用、缺结果、倒序、重复、迟到或 ID 不同 | 冷导入逐条存原角色、原名、原 ID、结果和顺序。关联不明的记录留作资料。新的 MCP 声明来自当轮。 | `test_client_history_is_read_only_scoped_and_complete`、`research/baseline.py`、固定 CLI 的 `compat` 实收旧值 |
| 备注与旧回填交错、同一用户消息最后有新问题 | 将最后一项旧回填及以前的资料按原序归档。保留断点后的完整新问题和图片。网关发现匹配的活跃工具或持久回执时继续核对归属。 | `old_incomplete_batch_requires_real_followup_and_cannot_match_a_live_call`、`verify_agy_gemini.py`、固定 CLI 的 `interleaved` |
| Messages 截短前缀后的孤立结果、重用 ID、旧的隐藏思考 | 结果保留原工具 ID 和结果对象。缺少名称时留空，无法匹配活跃调用。已结束的调用可以重用 ID。隐藏思考留在身份资料中。 | Messages 转换用例 `old_messages_tool_results_remain_read_only_and_keep_images`、`closed_messages_call_id_can_be_reused_without_changing_prefix`、真实 HTTP |
| 签名、工具调用里的普通 JSON 与原生历史 | 当前工具身份和签名仍参与核验。冷导入跳过私有思考正文与签名。用户工具参数和结果里的 `inlineData`、`inline_data` 键保留值和类型。 | 对照 CC 的 `test_metadata_is_private_but_nested_tool_data_is_business`、原生 CLI `compat`、登记回归 |
| 历史图片、当轮图片、纯图、损坏图片 | 真实 Gemini Part 和 `functionResponse.parts` 中的附件走 MIME、字节校验及原厂粘贴。Messages 孤立结果中的 base64 图按类型投影。CHK-001 修复前，已配对结果得到 0 张附件。修复后，网关只向受信发送器标记 Messages 的来源，内核只在冷导入时按类型提取工具图片。已配对与孤立结果都把同一张红色 PNG 交给了模型。原始结果仍用于回执和历史身份。 | `test_tui_current_inline_images_keep_text_and_validation_paths`、`formats` 七种 MIME、`negative` 六组拒绝，`incident` 的红、蓝、绿同笔实收 |
| 图片以外的媒体及终端控制输入 | 网关识别的 MIME 范围宽于固定 TUI 的附件能力。PDF、视频、SVG 等在 V2 有明确字段和拒绝码。终端控制字符禁止直接粘贴。 | `requested_media`、`inline_image`、`interactive.text_turn`、`negative` 验证零模型调用 |
| 大输入、禁工具、历史文件引用 | 工具允许时可以走绑定到当前会话的只读分页。禁工具时，只要能安全、完整地放进实测 192000 字节的原厂输入预算，直接投递。大于预算或包含终端会解释的引用时返回 `agy_tui_history_reader_required`。 | 固定 CLI 的 `compat`（工具数为零）、`long-bound`（4172118 字节、48 项声明）、包内上限及引用反例 |
| 声明、JSON Schema 和工具策略 | 普通 MCP 支持 AUTO/NONE、允许名单和显式阻塞声明。重名、非法类型、同时给两个 schema，以及和原生 `toolSummary` 冲突的参数继续定位到声明。ANY、VALIDATED、NON_BLOCKING 需要对应的执行能力；固定 TUI 的普通 MCP 是阻塞调用。 | `gemini_contract.definitions`、`contract.tools`、`tui_caller_tools.tool_definitions/_public_call`、实收 48 项声明和调用回填。Google 的 FunctionCallingConfig 把省略的模式定义为 AUTO，并标记 MODE_UNSPECIFIED 不应使用。 [官方协议](https://raw.githubusercontent.com/googleapis/googleapis/master/google/ai/generativelanguage/v1beta/content.proto) |
| 实时工具并行、回填、取消、重复请求 | 只领取原账号、令牌、会话、模型、前缀与原调用。显式一次结束、默认调度及空附件等价于普通最终回执。真实分块和新的附件要求对应的实时 MCP 交付能力。重复提交只消费一次。 | `finish_tools`、`match_tool_turn`、`test_tui_live_tool_defaults_require_original_receipt`、固定 CLI 负例后仍成功完成原 ID；HTTP/SQLite 验证伪 ID 加新问题、跨令牌、并发许可与重复回放。 |
| 生成参数、系统文本和账号设置 | 明确硬输出预算、非默认停止序列、结构化输出等保留能力错误，默认纯文本、单候选、空停止序列正常进入。系统文本由受信账号配置选择并冻结；续轮有不同生效文本时检查会话归属。 | `interactive.text_turn`、`tui_supervisor._attach/_choose`、`test_agy_system_prompt`、`test_tui_candidate_keeps_equivalent_text_and_tool_identity` |
| 会话、重启、取消后重试 | 相同会话使用已确认的检查点；旧历史变化、上次提交不确定、账号/代次变化分别进入已有错误处理。真实工具的签名、前缀与身份不能用附加文字跳过。 | `bound`、`long-bound` 冷/暖接续，改旧图后模型投递次数 0；CC 的 `_closed_history`、`_interrupted_calls`、`split_reply` 用作对照。 |
| 入站、账号选择、WebSearch 和私有控制 | 缺资格、型号或可用档位、无效 WebSearch 域名过滤、无唯一搜索轮、私有协议与环境身份失配分别由拥有该能力的层处理。受管搜索与普通函数声明采用各自的入口。 | `generate_inner/generate_messages`、`gemini/websearch.rs`、`validate_submission`；HTTP/SQLite 的目录、令牌、两账号、准入和恢复用例。搜索域名分支为代码对照。 |
| 已开流与未开流的错误 | 还没交付数据时返回真实 HTTP 错误。已开流的失败写入 SSE 错误终态。上游 429、控制面 400/502、主动取消、未确认物理结束走不同路径。 | `verify_agy_gemini.py` 的 HTTP、首帧后错误、SQLite 诊断和真实作业收口。 |

Claude 交叉对照用 `test_tui_cold_history` 与 `test_tui_input_policy` 合计 61 项通过。Magpie 作为历史导入与活跃回调分开的行为参照。以上注明“代码对照”的分支没有对应的生产复现。
