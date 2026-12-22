---
applies_to: [services/orchestrator/agy_runtime/**, services/gateway/src/service/gemini.rs]
triggers: [AGY V2兼容合同续]
---

# AGY 1.5.20 V2 账号提示词与请求兼容（合同续）

> 承接 [v3-agy-v2-compat-core.md](./v3-agy-v2-compat-core.md#scenario-agy-1520-v2-账号提示词和请求兼容)。

### 3. Contracts（续）

- AGY 1.5.20 V2 接受省略或空 `safetySettings`。受信账号 `disable_safety_filtering=true` 时，确认为有效的逐类安全阈值采用原厂默认过滤。原 Gemini 正文保留，交互 CLI 不接收阈值或禁用过滤参数。无覆盖授权的显式设置在发送前拒绝，沿原注册和重试边界。实际模型响应后，Debug 授权的 `/native/agy-tui-sessions/<adapter_revision>/safety-policy.json` 保留最近 16 笔尝试的允许清单请求枚举、`effective=native_default` 和 `custom_thresholds_applied=false`。

- 没有原生检查点的正常客户端历史作为调用方资料进入一笔全新受管 TUI。携带用户可见文本、原序工具记录及可验证的内嵌图片。历史中尚未配对的调用仍按只读资料保存。首次访问不沿调用方的签名、工具 ID 或路径查找其他会话。当前模型和账号系统策略沿正常准入快照。
- 新候选在本次私有工作区等待固定 CLI 创建空白会话，关闭进程后在 `user_version=1` 的 `conversations/<session>.db` 中事务写入已完成的用户与模型步骤。原生 Agent、权限与工作区元数据沿用 CLI 的创建值。长用户段按 UTF-8 边界拆分，用空模型步骤分隔连续的原生用户步骤。启动后先核对 CLI 采用该 UUID，再提交当前问题。上下文窗口及实际用量由原厂生成决定。
- 原厂编辑区确认接收服务端生成的图片附件后提交当前问题。原厂可能转码图片。旧适配器仍依据其声明能力通过当前问题或只读 MCP 页导入历史。已存页摘要只能沿同一私有会话恢复。显式绑定继续核对账号、令牌、环境和代次。工具回填核对原模型批次、MCP 真实执行和原尝试。
- 认领到本轮 `USER_INPUT` 后，流式路径只读当前私有 `conversations/<session>.db`，以 `trajectory_meta.cascade_id` 核对归属。普通轮只读本次输入之后的最新模型步，工具回填后只读原工具模型步之后的最新模型步。`step_type=15`、`status=8` 和 `step_format=0` 的正文取自 `step_payload` 的 `20.1` 字段。同一模型步按已发前缀取新增部分。完成档案确认最终正文、工具与用量，并补发剩余正文。内部读页的模型步按完成档案决定公开内容。
- 只包含 CLI `manage_task`、`list_resources`、`read_resource` 的 `PLANNER_RESPONSE` 是本轮中间步骤。读取后续模型步骤前，在同一 `conversations/<session>.db` 的只读快照通过 `trajectory_meta.cascade_id` 核对会话。原计划 `step_type=15` 的 `status=3`。执行 `step_type=132` 采用原厂实测的 `status=3`（成功）、`4`（参数校验失败）、`7`（工具执行报错）。两类步骤均为 `step_format=0`。计划的 `step_payload` 与执行的 `metadata` 核对调用 ID、名称和参数，调用集合与完成转录一致后，继续读取同一用户轮并累计已核对的模型用量。客户端 MCP 工具沿原开始与回填协议交付。
- 客户端 MCP 批次通过 `CallerTools._bind` 逐项核对原会话、根会话、轨迹、步骤顺序、原调用 ID、本轮声明名称及一对一绑定。参数比较合并有序对象、已知传输修饰和安全整值浮点的等价表示。原厂四处记录逐对核对，每层对象的一侧须包含另一侧的键，且共有值递归一致。单侧补齐默认字段或外层 `toolSummary` 差异记录固定的 `native_tool_arguments_aligned` 诊断。由于 AGY 1.5.20 按序串行派发 MCP 调用，`CallerTools.observe` 在首个调用完成绑定后即交付本批有效外部调用副本（已绑定项使用 MCP 经 `caller_arguments` 还原的业务实参，未派发项沿计划参数），后续串行到达的调用在 `CallerTools.deliver` 回填前一笔结果后逐笔绑定并校验，避免互等触发原厂 3 分钟超时。业务参数中的同名 `toolSummary` 保留。归属冲突、键集合互不包含或共有值冲突按原生运行时故障收口。
- 混合计划按原顺序核对完整转录。只在公开前移除经原生档案确认作废的外部调用。其余外部调用保持原次序，停放使用完整原始计划的 `planner_sha256`。绑定使用同会话、轨迹及计划之后的执行步，从原调用 ID 定位唯一计划项。继续核对名称、参数与一对一回调。内置调用可在 MCP 回包后完成，由下一模型步前的只读快照确认。
- 纯文本检查点续轮使用同一套内置工具执行核验。公开历史匹配原用户输入及按步拼接的可见正文。已核对的中间进度和后续正文使用各自的原生步续发。终态模型步没有新正文和新调用时，已核对的非空进度仍是本轮可见答复。转录先于数据库落盘或数据库暂时锁忙时，在独立的 500 毫秒窗口内重新读取快照。已经读到的调用身份或参数失配直接拒绝。调用方工具绑定使用 100 毫秒。
- 流式 Messages 可从同一步的 `step_payload` 字段 `20.7` 读取首个工具。候选核对原模型 ID、本轮调用方声明和完整 JSON 参数，并确认此前正文已交付。每步最多发送一次 `tool_start`，事件携带原 ID 和公开名称。内部读页、显式停止词或生成态字段尚不完整时等待完成档案。直连 MCP 缺顶层 `toolSummary` 时也暂缓首帧。信箱完成绑定后照常交付业务参数。完整档案与真实 MCP 绑定后复核步骤、首工具及参数，失配结束原轮。

- 当前用户可提交文字与合法内嵌图像，或仅提交图片。PNG、JPEG（含 image/jpg）、GIF、WebP、BMP、TIFF 经已有媒体校验后作为正常终端附件交付。原厂可能转码。纯图输入的适配说明为“本轮用户仅提交图片附件。”。首次导入的旧图排在当前图片之前。后续轮仅附本轮新图，挂起工具结果沿原轮配对。无效字节和不支持的 MIME 在模型提交前按原始 Part 索引记录标准字段。
- 用户轮正文按原厂 1.5.20 编辑区的断网实测规则整理后粘贴，函数为 `interactive.native_text`：`\r\n` 与单独 `\r` 视为换行；CSI、OSC 与字符集转义序列整段去除，其余 ESC 只去掉自身；制表符展开为四个空格；类别 `Cc`（换行除外）、`Cf`、`Co`、`Cs` 及 U+FFFD 丢弃；未分配码位与全部 66 个非字符按原厂的 Unicode 17.0 判定后丢弃，数据为 `unicode17.RANGES`（Unicode 17.0.0 `DerivedGeneralCategory.txt` 的 `gc=Cn`，735 段、814730 个码位）；最后去掉首尾空白。组合符、变体选择符、不换行空格、全角空格、行段分隔符和行内尾随空格保留。固定原厂由 Go 1.28 构建，实测保留 15.1 至 17.0 新增的字符（如 U+1FAE9、U+1FABE），丢弃 18.0 新增、各平面未分配码位、非字符和私用字符。账号镜像 Python 的 Unicode 表为 15.0，会把这些新增字符判为 `Cn`，因此 `Cn` 不按 Python 表整类删除；四个 `C` 子类在两版中完全一致。粘贴内容因此不含可提前结束粘贴或触发按键的字节，本轮认领、原生档案和下一轮历史核对使用同一正文。历史用户轮按同一规则整理后核对，模型轮是原生输出，保持原文。冷导入资料在粘贴前整体整理，容量按整理后的正文计算，含控制字符的旧资料不再因此强制读页。

- 冷导入按原序记录旧调用和结果的原始 ID、名字、调度标记和业务数据。历史调用一律作为已结束的文字资料。最后一次回填后的新问题及图片进入当轮。新版导入不要求声明 `read_client_history` 或扩大调用方的工具许可。旧适配需要分页且禁止额外工具时，使用 `agy_tui_history_reader_required`。
- `before_write` 在首次尝试写入粘贴字节前触发，先将会话置为待核对。粘贴队列清空后等首个新 PTY 输出，收到后等待 `PASTE_SETTLE_SECONDS=0.05` 再独立写入 `\r`。未收到回显时由 `PASTE_ECHO_TIMEOUT_SECONDS=0.25` 触发提交。回显和兜底同次就绪时采用稳定窗口，后续输出不延长计时。冷启动的原厂可能延迟读取粘贴内容，同一次读取接到粘贴结束符和回车时可能吞掉提交键。`prompt_written_ms` 只在回车写完时记录，`pty_output_after_write_ms` 只采纳之后的读取。`cli_input_ms` 继续按原请求截止观察。
- 热续的 `user_followup` 只暂存于原批次最后一项的内部回执。整批结果核对完成后，MCP 回包先交付标明来源的用户文本，再交付原结果的文本表示。含追加文字的回包使用 `content`。原入站工具结果、`isError` 和历史身份独立保留。
- V2 将到期空闲终端从可复用集合摘除，在条件锁外关闭。退出前继续占用物理名额。长流及工具等待期间，作业仅保留续轮所需的策略、原调用和历史摘要。需恢复的公开轮次存入有界暂存，大轮次写入随作业关闭的私有临时文件。附件进入编辑区后释放图片引用。先完成终态和恢复证明，再释放作业正文与缓冲。
- V2 用原规范化 JSON 字节逐段计算 SHA-256，保持 `session.json` 的逐轮链式历史身份及旧可见档案的摘要和长度。读页沿原 UTF-8 边界。宿主声明 `ATOMIC_TEXT_PARTS_PROTOCOL=1` 时逐段原子发布，旧宿主接收完整字符串。编码或发布失败时保留原档案。原生历史按步写入同一 SQLite 事务。
- 已完成工具回填只暂存调用方、历史摘要和原到期时间。V2 在写入及巡检时清理过期条目，最多保留 256 条。回读仍核对原身份和有效期。
- Gemini 的结果附件从 `functionResponse.parts[].inlineData` 读取。Messages 的结果附件从原工具结果的 `content[].source` 读取，只在冷导入时转换。公共结果原文参与活跃工具身份、重放键及旧会话前缀核对。普通工具 JSON 中的同名字段保持原值。
- Gemini 原生入口协议与会话对齐不变量：（1）网关在解析 JSON 后将纯 `functionResponse` 的 `role: "function"` 以及紧跟含 `functionCall` 的 `model` 轮窗口内的 `role: "model"`（AGY CLI / Go SDK 形态）归一化为 `role: "user"`，无前置 `functionCall`/混杂/空分片仍拒绝，保留省略 `role` 原貌供升级前 `legacy_prefix` 兜底；（2）V2 `tool_definitions` 与两份 `gemini_contract.py` 将 `parameters`/`parametersJsonSchema: null` 归一化为空对象，白名单忽略 `googleSearch`/`google_search`/`googleSearchRetrieval`/`urlContext`/`url_context`/`codeExecution`/`code_execution`（不执行服务端搜索），放行 `mode: "ANY"`（降级 `AUTO` + `allowedFunctionNames` 过滤），并经 `request_accepted.parameter_policy` 透传降级记录；（3）无显式会话头时匿名首轮严格不绑定共享检查点，第 2 轮起按含首轮模型回复的派生历史会话贯穿全链路（匿名首轮开出的工具链沿无会话作用域收口），多轮纯文本沿用含完整 `systemInstruction` 的 `text_history` 单飞互斥与分叉许可；（4）带会话的 Gemini 工具轮全面启用 150s 主动停放与检查点恢复（`_resume_checkpoint` 按 `value['messages_history']` 传参防误解析业务 JSON `result`），兼容无 ID 中转与明文/标准 base64 绕过占位签名（共享 `is_gemini_bypass_signature`、双向对称核对前缀、归并跨网关 `waiting` 回执走 DB CAS 互斥、主/分叉工作区停放路由同步记录 Gemini 等价前缀键）；（5）流式 `/compact`（`MessagesAuxiliary::Compaction`）首帧超时放宽至 240s 对齐非流式预算。

