---
applies_to: [apps/web/src/**]
triggers: [请求列表, 诊断详情, 会话封禁, 系统设置表单]
---

# 请求列表、会话封禁与系统设置表单契约

### 请求列表与诊断详情

- V2 的 `tui_provider_request` 按本次提交路径显示账号发送器或本地提供方。旧版共用的 `http_request_to_local_provider` 只显示「模型请求提交」。请求头按两份已保存快照列出字段名和出现位置，缺字段或脱敏值不能推出处理原因。最终 TLS 写出缺独立证据时显示未采集。`verify_request_detail_design.py` 核验旧记录、两种新路径、两侧独有字段和 TLS 缺口。

- 既有请求页同时展示CC及AGY，平台与模型分别表达；AGY上的Claude模型保持Antigravity标记。高级筛选追加平台、协议、内核版本、请求模型和实际模型，沿用服务端计数与分页。账号选择器仅该入口显式platform=all并展示平台标记。
- 四页签复用现有布局，展示源usageMetadata、冻结策略、工具前驱及独立控制收口。历史事实未知、真实0和采集缺口分别展示；已解码Gemini、Cortex提交与最终TLS阶段按来源区分。具体字段及权限沿网关settings-database的AGY请求记录合同。
- 列表核心字段包括时间/请求ID、账号、模型/转发、持久结果/响应码、总耗时/首输出、Token及尝试数。模型、Token与首输出注明末次尝试口径；总耗时只按请求起止观测计算。
- “原始 Session ID”列和详情概览优先显示根记录 `original_session_id`，缺省时显示 `derived_session_id` 并标记“网关派生”。两字段都缺失显示“未提供”。列表长值可省略，详情展示完整值，两处复制均使用当前展示字段的完整字符串。
  - 第二版呈现由 `RequestSessionId.vue` 统一：列表态 `code.fui-table-mono` + `button.request-copy`（12px 图标），缺失为 `span.request-missing`；详情态 `.request-session-full` 整行换行，缺失为普通「未提供」。复制按钮名称为「复制原始 / 派生 Session ID <值>」。
  - 「网关派生」为 `small.request-session-source`（`--ui-color-text-3`、小号字，样式在 `request-records.css`）。列表列较窄，标记按「主值下一行」放在 ID 下方（`.request-session` 有该标记时改为两列网格，ID 与复制按钮在首行）；详情与 ID 同行。原始值存在时不渲染标记。
- “模型 / 转发方式”读取同次发送的 `context.kernel`。内核代码为 `cc`、`tui_v2`、`agy` 和历史 `legacy`。有 `context.kernel_version` 时追加版本。内核缺失或未知显示“转发方式未观测”。画像在详情展示独立证据。
- 请求列表和详情以 `request.context.preprocessing.action` 展示“本地策略”或“透传”，并显示可识别的策略名称。V1 的可信内核响应或 V2 同次模型正文来源可展示“上游”。有透传决定且有真实响应时显示“透传至上游”。V2 输入守卫拒绝继续显示已知透传而无上游标签。
- “Token（末次）”列下方及性能详情展示平均 TPS：`output_tokens * 1000 / duration_ms`，包含该次尝试首输出等待，一位小数并注明 token/s。仅 success、partial=false、有效非负安全整数输出 token 和有限正耗时时展示；真实零输出保留 0.0，缺失、处理中或不完整记录为“未观测”。列表与详情共用计算入口。
- “Token（末次）”列同步展示缓存读与缓存写，分别读取`last_attempt.tokens.cache_read_tokens/cache_write_tokens`；真实0显示0，null或历史缺失显示“—”，性能详情沿同次尝试显示“未观测”。`verify_management_ui.py::verify_request_metadata`覆盖2400、0、null及缺失四种缓存写值，并保留Session ID、版本和TPS回归。
- 时间列按浏览者时区显示日期时间，省略 IANA 时区后缀；详情保留时区与原始时间。窄屏继续保留核心列，其余信息由详情查看。
- 使用“全部/错误/处理中”分段（`Segmented`，`radio` 角色，名称为标签加计数，如「错误 7」）快捷选择，保留账号、时间与关联ID条件；具体结果与快捷结果属于同一维度：选了具体结果时分段值为空（无选中项），避免相互叠加成无意的空集合。
- 账号匹配覆盖请求账号与各次尝试账号；完整关联ID匹配请求、响应及上游ID。实际诊断接口支持 `outcome=errors` 六类错误集合；分页返回独立于当前结果维度的 `counts.all/errors/processing`，保留其余查询条件。每条记录的 `last_attempt` 由存储查询投影；不得在单页数据上伪造全量统计或制造逐行详情请求。
- 详情与列表采用清晰对比度：主值用 `--ui-color-text`，辅助标签用 `--ui-color-text-3`，不对内容容器使用透明度统一弱化正文。
- 头部处理保留动作文字：删除行 `danger-bg` 底、左侧 3px `danger` 竖线与危险色标签，保留为 `success`、运行时处理为 `primary-container`、提取上下文为 `info`。筛选动作时高亮继续生效，不能只靠颜色传达含义。
- 采集按发生时模式和capture_status判断，模式切换只影响后续请求；组装中间值与最终TLS证据分开。空字段展示未观测，0毫秒/0Token保留真实零值。
- **诊断设置与拒绝说明**（主线移植）：`saveDiagnostics(value)` 同时保存日志模式（`info|debug`，概览卡「后续请求日志」点击切换）与拒绝正文范围（`preview|full`）。debug 时 `PageHeader` 的 actions 显示 `ChoiceSelect`「正文采集范围」（限长预览 / 完整正文 · 脱敏，`.request-diagnostics-settings`，宽 190），info 时隐藏。详情概览的 `NoticeStrip.request-error-explanation`：错误阶段 `system_update` / `upstream_model` 显示「系统更新中断 / 上游模型」，末次尝试 `error_type=RESOURCE_EXHAUSTED` 时追加「上游额度不足或触发限流（RESOURCE_EXHAUSTED）」，HTTP 200 且末次 `partial === false` 为「模型响应已结束」；本地拒绝显示 `input_rejection_field`，无 `native_rejection` 但有 `context.input_rejection_reason` 时为「请求在上游发送前被拒绝」并可「查看入站请求」。阶段证据 `saved` 与 `available` 同为已读取。
- V2 的 502 / `tui_send_http` 记录按提交状态未知展示。概览、原始数据及无尝试 ID 的读取入口共用拒绝证据判定，忽略该类旧记录的 `native_rejection`。`verify_rejected_request_ui.py` 在 390px 核对原始数据页的零次采集读取和已确认拒绝的正常读取。
- **AGY 实际出站证据**（`NativeStageDetails.vue`）：`wire_final.source` 为 `native_tls_uprobe` 时显示原生 TLS 接受证据（`tlsWire`），为 `agy_http_transport` / `agy_native_tls` 时显示 `details[data-agy-wire-final]`「实际出站证据」（实体完整性、上游 HTTP 码、来源说明），头部处理表增加「阶段」列（网关入口 / 出站适配）。`agy_ingress` 或只有入口阶段的拒绝快照不显示头部处理与正文变化；原文阶段按 `rawStages` 取值。说明文字用 `.request-wire-note`、原因用 `.request-wire-reason`，不得用 `text-muted-foreground` / `text-amber-*`。

### 会话封禁列表

- `SessionPolicyBlocks.vue` 的每5秒轮询沿用已提交的会话前缀；搜索框草稿仅在显式查询时提交。后台读取使用独立请求状态防止重叠，保持刷新按钮文字、分页可用状态和已有空态；手动查询可取消后台读取，迟到回包沿代次丢弃。
- 空态使用单层 `TableRow > TableCell.session-block-empty` 内放 `Empty`（图标、标题、说明与重置查询）。`TableEmpty` 自带表格行，不能再包进 `TableRow`。页面样式在 `src/session-blocks.css`（`@layer components`），组件不再有 scoped 样式。
- 状态为 `Segmented`（label「封禁状态」）四段：封禁中 / 已到期 / 已解除 / 全部记录，计数取接口 `counts.active/expired/released/all`（同一前缀、不随状态筛选变化），缺失显示「—」。表格单元格时间省略时区后缀，时区与 5 秒刷新只在工具栏末尾说明一次。
- 验证入口 `python3 deploy/flower2api/verify_session_policy_blocks_ui.py`：覆盖390/1440/1920/2560px，慢读取期间按钮与面板尺寸稳定、轮询跳过未完成读取、搜索草稿保持、空态与重置、解除确认、分页及设置字符串保存。

### 系统设置表单与草稿

- `.settings-inline-note` 统一使用块级布局，链接与段落共享顶部分隔线和垂直间距；行内链接的顶部边框会覆盖上一行说明。`verify_session_policy_blocks_ui.py` 在390/1440/1920/2560px断言封禁记录链接的边框顶部不小于时长说明底部，避免仅检查 `text-decoration:none` 漏掉相邻元素覆盖。
- `Settings.vue::saveSettings` 读取受支持的 `fieldBindings`。当前完整后端提供 44 项，包含会话封禁的两项配置。页头与 `verify_remaining_pages.py` 同步计数。页面调整应保持设置的实际键、访问预设和预热记录入口。
- Bootstrap 的模型选项模式和附加模型选项 JSON 已退役。系统设置的字段表、搜索和保存仅使用现行字段。`verify_remaining_pages.py` 在旧后端仍返回这两个键时检查搜索和保存。
- 静态实现使用 `settingsFields` 定义控件与约束，`settingsSaved` / `settingsDraft` 分别维护已保存值和草稿。搜索、分类切换与页面往返保留草稿，保存栏显示全局待保存项数。
- 所有设置提交值规整为字符串；数字清空保留空值并在保存时校验。非法字段定位到实际分类，搜索条件清空后让错误控件可见。
- V1 额外空闲回收和 V2 满载等待工具回执回收分列。缺少 V2 有效键时显示“当前网关未提供此设置。”，禁用控件并从保存载荷省略。工具回执有效期单独说明。
- 智能调度权重为0–10、最多一位小数，有效主权重总和大于0。新增额度重置、排队等待主系数默认0，5小时／周窗口权重默认1；两类窗口都为0时重置偏好关闭。旧模式选择与兼容排序权重退出页面及保存载荷，精度错误定位到对应字段。
- 版本/UA/模型/JSON规则沿原业务校验；画像选择模式与版本变化保留原账号模式准入范围联动。访问预设只修改草稿，统一保存后生效。
- 请求日志模式与请求记录页共享同一设置语义，历史请求的发生时模式保持冻结。
- messages 缓存断点只显示 off/sub2api；默认“关闭（保留原生布局）”，说明额外改写可按需启用、保存后续请求生效及 TTL 独立。历史非法值在页面归为 off，提交保持字符串；一次性重置及请求冻结沿[原生消息缓存设置](../../gateway/backend/settings-cache-and-retirement.md#scenario-原生消息缓存设置与一次性关闭)。
- 本地保存只提交点击时的快照；保存期间新增编辑继续作为草稿。撤销恢复当前已保存值，原生页面和Vue迁移均应验证相同行为。
- 预热记录读取原 `PrimeLogEntry`；模型预热展示在设置页，零模型进程准备状态由环境页承接。`success=false`且`error_message`以`skipped:`开头时显示跳过，成功、跳过、失败分别以文字和语义色表达，沿原HTTP成功口径。
- 预热记录复用Table/Button/Badge/InfoTooltip与`--ui-*`阅读尺寸，完整展示已有error_message与长模型名。桌面保留六列，窄屏将触发时点、模型和耗时并入核心列；0ms保持真实值，刷新保持当前记录，加载与空态分别显示。原生title由可点击及键盘可关闭的信息气泡承接。
- `verify_prime_history_ui.py`使用真实产物与合成接口，覆盖390/1440/1920/2560px、状态、长字段、完整原因、键盘/触屏、刷新加载、单行空态及零保存；浏览器模型调用为0。

