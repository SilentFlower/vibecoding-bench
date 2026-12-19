---
applies_to: [apps/web/src/**, apps/legacy-web/**]
triggers: [完整视口弹窗, Pagination, 原生工作区生命周期]
---

# 正式组件交互细节、视口弹窗与公共分页工作区

## 正式组件交互细节补充

- Button的默认variant显式为default。外观取 token：主要为 `primary` 填充、悬停 `primary-hover`；次要为 `fill` 填充无描边、悬停 `fill-hover`；6px 圆角、38/32px 两档，默认及悬停都不加阴影和位移。禁用和键盘焦点独立，减少动效偏好关闭过渡。页面迁移前，带页面级覆盖的按钮仍是旧外观。
- `DateTimeControl`使用reka-ui日历及现有NumberInput，`modelValue:string|null`为ISO瞬时，界面为浏览器本地时间。打开建立草稿，确定才提交，Esc只关闭日期浮层；清除返回null。日历通过`@internationalized/date`真实日期类型处理。
- `ProxyPicker`接收`ProxyRoute|null|undefined`；undefined保留原配置，null直连，具体记录表示草稿选择。20条分批搜索、取消与迟到响应隔离，提交由账号边界写proxy_id/proxy_revision。
- 授权登录第一步440px，普通表单标签、代理输入和右对齐主按钮。真实交换成功后填入配置；关闭中止客户端读取并拒绝旧代次回填。授权结果默认隐藏凭据，仅原复制操作可主动获取。
- `runtime/RunDetails.vue`是顶层复用弹窗，900×740上限、固定标题/身份/页签/页脚、正文独立滚动。Teleport根容器尺寸放全局class，禁止仅依赖后代scoped样式。测试必须断言计算后的width/height，行为测试通过不能替代尺寸对照。
- 运行日志仅在日志页签读取最近128KiB、最多渲染1500行，文件列表不超过每10秒刷新，关闭或路由切换取消请求与轮询。终态补读保留落盘延迟兼容。
- `verify_interaction_parity.py`逐项比对定稿按钮默认与hover六项属性，并验证授权尺寸/关闭竞态/移动端；`verify_run_detail_design.py`验证顶层尺寸、页签与退出清理。

## 一比一迁移的取值与验收

`apps/web/src/approved-design.css`只保留全局排版与交互指针合同；账号、请求、代理、令牌、会话封禁的页面样式已迁到各自的第二版样式文件。`ui/icon`使用第二版设计稿图标路径（`doc/design/console-v2/icons.js`，描边1.8），`apps/web/src/assets/approved-icons.svg` 与 `apps/legacy-web/approved-icons.svg` 保持同一内容；符号表通过Vite `?url&no-inline`发布到已有assets路由；不要把SVG符号表内联为data URL后用于use引用。快照导出必须把外部use改写为快照内符号。

`AccountScopePicker`接收modelValue CSV、accounts、label与help，只更新表单草稿。历史已选ID不在当前资料时显示账号编号并保留移除能力。父页负责完整分页、取消和保存。

账号页已按第二版设计稿迁移，旧原型逐项对照脚本 `verify_exact_design.py` 已删除（账号采样由 `verify_account_page_design.py` 接管，根字号与三档无溢出由 `verify_console_ui.py`、`verify_accounts_design.py` 覆盖）。逐项比对通过只证明对应元素；完成声明还需覆盖全部页面、弹窗、操作状态以及布局边界。

### 定稿响应式及字体根合同

应用与内容区铺满视口，账号卡片最小320px、间隔16px（第二版设计稿 `.grid`）；760px及以下强制单列，1680px及以上四列。侧栏在1920px/2560px断点为264px/280px，折叠宽度仍76px。验证需包含列数切换附近1340/1680px与1920/2560/3440px，不能只验1440/390px。

html根字号为 `ui-foundation.css` 的 `calc(14px + var(--ui-tier) * 1px)`，即14/15/16px三档（断点同 `--ui-tier`：1920 / 2560）。它固定不随主题种子的基础字号变化，因为 Tailwind 间距按 rem 计，接到主题字号会让布局跟着缩放。font-family为同一字体栈、font-synthesis:none。仅body字体相同不能保证rem控件一致。字体验收需核对浏览器实际平台字体，不能只看CSS声明。费用气泡专用class使用足够的选择器优先级，避免异步加载的通用控件样式覆盖。

授权登录选择代理与账号编辑共用ProxyPicker；代理选择在生成链接时冻结，成功后账号草稿沿用同一目录ID与revision。服务端处理目录凭据，浏览器只接触公开投影。

### 令牌与任务原型对齐（2026-11-15）

- 令牌页已换成第二版数据表（见「正式控制台与账号首批迁移」中的四页合同），不再与旧原型对齐。次要文字取 `--ui-color-text-3`。
- 任务工作区已换成第二版（见「第二版原生页」）。主路由断点按实际浏览器视口响应，主区域宽度由侧栏占位确定。桌面1440px下任务账号三列。
- 新布局保留原表单ID、字段name与API处理，工程和养号空间继续分别维护配置、草稿及SSE清理。新增搜索仅过滤列表；题库的创建任务只预选题目并打开批次表单，提交前保持零写入。
- 旧`.view`的flex间距、旧页签底色以及高优先级按钮规则不能叠加进新工作区；校验卡片底栏按钮自身样式与宽度，不能只校验父容器。
- 运行配置与新建抓包使用两个独立入口。账号名称提供完整技术详情，登录草稿单独呈现；额度窗口区分真实0与未提供，不展示7天Sonnet。
- 增量验证：`audit_token_task_design.py`断言任务六入口和工程五分区的结构节点存在、颜色只取 token 并保存截图（令牌页由 `verify_records_pages_design.py`、任务页由 `verify_native_pages_design.py` 对第二版设计稿核对）；`verify_runtime_workspace_design.py`覆盖原操作、详情、搜索、草稿、题目预选、独立抓包创建、响应式与键盘层级；`verify_tokens_design.py`覆盖令牌真实载荷与取消语义。

## 完整视口弹窗与跨文档组件复用

- 视觉基准为 `doc/design/console-v2/mock.html`（登录页为 `v1/mock.html#login`）的实际渲染结果。逐页核对内部结构、字重、字号、字体、行高、控件默认/悬停/焦点/选中状态与关键弹窗。仅采样外层容器不能作为一比一还原的验收证据。
- 原生文档的按钮、输入、选择和文本域必须显式取 `--ui-font-family`，防止用户代理样式回退到 Arial。字体资源与主后台同源、自托管。
- 原生Vue环境与任务模块在主文档展示弹窗，遮罩覆盖完整视口。任务局部观察器只同步Vue控件宿主；弹窗打开保持背景位置，关闭返回原入口，卸载清理观察器。原独立文档保留自身弹窗。
- 跨文档复用使用 Vue `Teleport` 挂入明确的专属宿主。原生代码仅管理宿主之外的状态文案，不得用 `textContent/innerHTML/replaceChildren` 删除由 Vue 管理的子树。
- `ProxyPicker` 增加 `portalTarget?: HTMLElement`，支持任务授权与账号编辑复用。跨文档浮层同时处理内容节点的 Esc，保留父授权窗口。目录只同步公开 ID/revision，手动连接保持独立折叠入口。
- `runtime/CaptureWorkspace.vue` 同时承载普通运行及工程/养号抓包。CSS 统一来自 `apps/legacy-web/capture-workspace.css`，通过 Vite 与原生文档共同加载。三个分区为请求索引、采集文件、TLS 握手；索引每页20条；文件读取独立取消，快速切换与卸载丢弃旧响应。
- TLS 展示统一经过 `runtime/captureEvidence.ts::tlsFields` 白名单。文件预览限脱敏索引、收尾状态及 TLS 元数据；保留原始文件信息，禁用原始正文预览。错误、重试、未知、空值及真实零分别展示。
- 新原生 CSS、JS、字体与 SVG 必须同步 `runtime_bridge.rs::browser_path_allowed` 的精确只读白名单及静态版本参数，并验证真实桥接路径。

### 运行配置整合保存

运行配置集中显示版本、默认模型与思考预算；原独立保存、回退及生效来源保留在各项展开区。整合保存只提交发生变化的设置，沿用三个原接口；部分失败保持窗口及失败草稿，重试只提交未成功项。提交期间同层关闭入口受控，离页后的回执不修改新页面。取消再打开以实际保存值初始化。

### 深层弹窗排版约束

运行详情弹窗标题为 `calc(var(--ui-font-size-heading) - 2px)`（默认18/20/22px），沿用原来的650字重、行高及字距（设计稿未画该弹窗）；其余原生弹窗标题同 `.fui-dialog-title`（见「第二版原生页」）。代理编辑宽度680px，表单提示位于控件之后，同排输入保持共同基线。关闭图标使用同一SVG；原生委托事件通过closest定位按钮，沿原清理入口退出。共享输入框焦点由组件库提供（主色细环加 `primary-ring` 外圈），避免残留默认黑色焦点框。

系统更新弹窗的排版以第二版设计稿 `mock.html#update`、`#update-progress` 为基准（见「系统更新弹窗」节），由 `verify_update_design.py` 逐项比对计算样式，并覆盖说明展开 / 收起、文本转义与浏览零安装写入。

### 代理局部账号工作区与刷新稳定性

- `Accounts.vue` 的 `workspaceAccountId?: number` 允许在代理页复用完整账号窗口。该模式只读取目标账号，隐藏账号列表，保留原配置/调度/诊断提交和取消语义；`close`返回原触发按钮，`refresh`刷新代理引用。网关使用者的查看与配置保持代理URL、分页、筛选和展开，任务配置的明确跳转入口仍可导航。关闭/离页用代次丢弃目标账号迟到回执。
- 账号诊断先展示实际关联环境、CLI、请求内核和时段四条摘要，按 `gateway_account_id`匹配。三个操作在摘要下方，技术与调度详情折叠保留。请求诊断带账号筛选，环境时段直达携带 `section=schedule`，原生白名单校验后只读打开。
- 嵌入首屏先显示静态结构；同源、当前文档的 `runtime:ready` 表示路由结构就绪，字体与各区数据独立加载。读取失败在对应区域反馈并提供重试。弹窗观察器只处理窗口/登录步骤/组件宿主变动，忽略普通计时文字。当前任务与环境已采用原生路由，迁移合同见下节。

### 统一每页条数

- 共用 `PageSizeSelect`，以现有 `ChoiceSelect`提供组件菜单；支持所在文档的浮层宿主。样式从 `apps/legacy-web/pagination.css` 同时供Vite和原生文档使用，静态资源同步Rust精确白名单。
- 账号默认12条，可选12/24/48/96；代理、请求、绑定会话与抓包默认20条，可选10/20/50/100；工程历史默认10条、交互默认20条。接口调用保持原上限及默认值兼容。已有分页即使只有一页也允许调整条数。
- 切大小回第一页、保留筛选并取消/隔离旧请求。工程游标页变更清理旧游标；失败恢复原页大小和快照，并保留期间收到的真实增量。抓包按绝对索引预览，改变条数后仍可访问全部记录。
- 回归证据：`verify_workspace_stability.py`（代理路由、草稿、焦点、滚动、节点身份和迟到响应）、`verify_diagnostic_alignment.py`（原型六控件与按钮状态）、`verify_page_sizes.py`（七个分页区及失败恢复）。


## 公共分页与原生运行工作区（2026-11-15）

### Pagination

- 导出位置：`components/ui/controls/Pagination.vue`。受控属性`page/pageSize/total/pageSizes/disabled/label/unit`；默认条数选项10/20/50/100，账号显式传12/24/48/96。事件`update:page`和`update:pageSize`分别表达一次意图。
- 当前页使用 `--ui-color-primary` 背景、`--ui-color-on-primary` 文字及`aria-current=page`；普通页 `fill-subtle` 底、正文色，禁用项 `fill-muted` 底、`text-4` 文字；上一页 / 下一页为 32px 纯图标方块，文字只保留在无障碍名称。长页码保留首尾与当前邻页、省略号；禁止横向溢出。各宿主（含任务工作区）不得再写死分页颜色。
- 条数改变由列表所有者回到第一页、保留筛选、取消旧请求及丢弃迟到响应；组件不请求接口。首尾、零记录、加载中及当前页点击保持有效边界。
- `mode=cursor`用于工程历史和交互记录：传`hasPrevious/hasNext/canLatest`，监听`latest`；只显示真实当前页，不伪造总数或通过数字计算游标。原项目控制器保留快照、上一页栈、新记录提示与条数失败恢复。
- 账号、代理、请求、绑定会话、抓包索引、工程历史、交互记录共用组件。禁止再次复制页码/上一页/下一页HTML。菜单沿最近dialog投射，关闭菜单保持父窗口。

### 原生工作区生命周期

- 原生后端沿历史native293键，账号文案为“280 / 293 自动匹配”。内核按native_kernels选择280/293，操作冻结source_version和CAS；换版取消旧发行读取。两版共用忙碌/维护门禁，准备及进程数按实际版本展示；旧响应沿293别名。诊断内容入口同时接纳native280_cc_prepared与native293_cc_prepared。`verify_native_runtime_versions.py`覆盖版本、旧回执、部分就绪、诊断与明暗390/1280px。

- `/environments`使用`RuntimeEnvironments.vue`，资源/内核/时段为独立Vue编辑组件。访问过的分区保持挂载，CPU输入和时段草稿不随轮询或切区重建。CAS失败禁止重放原版本，提供重新读取；页签/关闭在提交中受控。
- 环境列表每轮成功读取后，隔离布局2的卡片自动通过既有`GET /runtime/api/environments/{id}/cpu-resources`补齐三角色实际CPU配额，每轮最多并行3个环境。缓存按环境ID和generation核对；换代或移除时清理，旧页面/旧请求/代次不符回执拒绝覆盖，编辑器读取或保存的新回执优先于并发摘要。列表轮询只刷新卡片，不覆盖表单草稿。配额显示真实核数，首读为“读取中”，单环境错误为“读取失败”并保留错误提示，历史布局为“未提供”；工具栏刷新和后续轮询可重试，离页取消请求。合同与CAS规则沿用[三角色在线CPU](../../orchestrator/backend/v3-resources-capture-and-criu.md#scenario-三角色在线cpu与重建恢复)。
- `/tasks`使用`TasksWorkspace.vue`。构建插件`runtimeModule.ts`从单份原任务模板/控制器编译ES模块；主路由直接挂载DOM，运行时不创建iframe、不执行脚本字符串。CSS选择器通过AST限定在任务根，禁止正则替换误伤属性和类名；逗号组前导空格不能改变根类组合。
- `createRuntimeScope`拥有局部查询根、路由、事件、计时器、请求、DOM观察、SSE、WebSocket、终端。同路由子页共享实例；离开路由统一释放。全局应用DOM和主题不归任务控制器修改。原生路由仍使用网关交换的同源会话。
- 控制器的 `history.replaceState`只更新作用域地址快照，真实浏览历史由Vue Router统一写入。顶层工程/养号入口保留当前账号；重复、空白、非法及不可用account继续拒绝，不能静默选择首个账号。主状态与初始快照读取期间禁用账号选择，避免迟到预选覆盖用户输入。模型及项目池独立读取，未就绪的配置表单保持 inert。
- Docker前端构建同时复制原生源至 `/source/cc2api/legacy-web/`，与 `/source/cc2api/web/` 保持本地构建使用的相邻目录关系。Rust显式注册 `/tasks`、`/requests`等管理SPA入口，直达和刷新使用同一管理应用。
- 授权/续聊时才动态加载xterm及fit插件。保持原短票据、心跳、重连、输入许可及取消/恢复语义。读取页面不启动模型。脚本加载失败可在原窗口反馈。
- 标记`data-vue-managed`的目录选择、抓包与分页宿主由Vue拥有；旧控件增强器跳过宿主和`.fui-field`，避免双重包装。业务模块刷新不得删除这些组件内部节点。
- 运行详情及抓包复用已有Vue组件，代理选择继续提交ID/revision。旧`/runtime/`地址保留独立运行兼容。
- `TimeControl`保存当地`HH:mm`，确认才写入。时段关闭保留原已保存星期和区间，不把未提交草稿写回。

验证入口：`verify_shared_pagination.py`、`verify_page_sizes.py`、`verify_native_environments.py`、`verify_runtime_workspace_design.py`、`verify_task_login_design.py`、`verify_project_workspace_design.py`；使用合成接口、真实构建和隔离SQLite交付。

CPU首屏摘要回归：`verify_environment_cpu_summary.py`覆盖自动读取、并发上限、单环境失败恢复、编辑器回填优先、保存同步、换代与迟到响应、代次不符、历史布局及离页；`verify_native_environments.py`继续覆盖CPU草稿和CAS失败重读。

### 任务深层弹窗与工程现场一致性

- 任务账号配置按原型采用920px宽、17px圆角，名称、版本、网关/环境/额度三个入口和默认折叠的高级维护。名称使用独立display_name，原身份字段沿[账号CLI设置契约](../../orchestrator/backend/v3-cli-version-and-clienthello.md#scenario-账号-cli-版本与迭代抓包)。取消零写入；额度子窗关闭保留父草稿，网关及环境使用局部工作区并保持任务路由。工程执行配置只写版本及本空间抓包字段。
- `verify_task_account_config.py`核对第二版弹窗外壳与标题取 token、颜色只取 token，并覆盖1440/720/390px。任务宿主跟随主题模式（系统浅色、未保存模式时为浅色），正文、标签和操作文字对比度至少4.5；成功状态与错误状态分别着色。
- 额度详情复用原型`work-quota-*`结构：600px宽、身份栏、5小时/7天双卡38px主值、横跨的Fable25px主值、剩余值与北京时间重置、底部查询时间和显式刷新。真实0、窗口缺失和重置未提供分别表达；关闭、重开、导航使旧刷新回执失效。
- 任务账号的运行时段使用`RuntimeEnvironments`局部环境工作区，自动选择时段分区并保持任务路由；按任务账号ID定位真实环境。养号额度及独立旧入口的时段表单使用920px表单、固定标题/操作栏与可滚动正文。switch-field显式横向排版，避免旧form label的列布局覆盖。星期、最多8区间、环境时区及关闭时保留原配置沿用原合同。工程养号仅提交阈值；worker分支保留开关与小时区间。
- 任务账号切换代理使用专用`TaskProxyDialog`，复用`ProxyPicker`；关联与独立任务均可选目录或直连。主URL、任务根、卡片节点及焦点保持；保存后发送`runtime:accounts-refresh`局部回读，禁止触发整个navigate。目录选择提交ID/revision及任务快照版本，沿原服务端维护门禁。完整账号编辑继续使用局部Accounts工作区。
- 工程/养号的交互记录共用work-events/upgrade-events结构，分页位于记录后；独立验收的阶段取agent.verification，空态呈现三步待开始。计时仅替换文本并保留节点。
- 运行条件按真实admission展示状态；缺少CLI占用投影时显示未采集。目标列表读取当前work、passed、available_objectives和waiting_objectives，按项目与目标去重；禁止从目录排序推断完成/可执行状态。空交付记录采用带图标、标题与说明的居中空态。
- 验证：verify_task_feedback.py覆盖保存与取消、0/未知值、刷新迟到、局部代理、两空间及390/720px；verify_task_feedback_styles.py核对额度、养号额度设置、交互记录、运行条件与验收的第二版外观只取 token。

