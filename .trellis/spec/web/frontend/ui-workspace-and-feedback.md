---
applies_to: [apps/web/src/**, apps/legacy-web/**]
triggers: [共享操作反馈, 任务选线, 工作区分区加载]
---

# 共享操作反馈、任务选线与工作区分区加载

## Scenario: 共享操作反馈与任务选线

### 1. Scope / Trigger

修改通知、确认、账号测试结果、任务卡片目录摘要或代理窗口时适用。

### 2. Signatures

- `useToast().show(message, type='error', duration?) -> number`；type为success/error/info/warning，返回独立消息ID；dismiss/pause/resume按ID操作。
- `ConfirmationDialog`接受open/title/message/confirmLabel/danger/busy/error/confirmDisabled（默认 false；请求已失效时禁用确认、取消仍可用，如系统更新 409）；发confirm/cancel，业务组件拥有请求。`useConfirmation().ask(options, signal?) -> Promise<boolean>`仅明确执行返回true。
- `OperationFeedback`接受status/message/label/identity及可选`buttonVariant`（共享Button变体），status为idle/loading/success/error；action仅由初次点击或明确重试发出。
- `TaskProxyDialog(accountId, accountName?)`发close/saved；API合同见[任务代理选择](../../gateway/backend/proxy-directory.md#scenario-任务账号选择与超时事务保护)。
- `createRuntimeScope(..., feedback?)`注入nativeNotify/nativeConfirm，离页取消未决确认；refreshAccounts发局部事件。

### 3. Contracts

- 全局单个FeedbackHost，底部居中最多显示3条、最多保留12条；相同类型和文本去重。success/info默认4000ms，error/warning默认手动关闭；悬停、键盘阅读及隐藏排队暂停计时。
- 通知DOM进入当前模态焦点范围，通过手动Popover顶层保持视口定位。父窗关闭、隐藏、移除和路由切换都要重新选宿主；观察器不能只匹配open状态。F8进入消息，通知内Esc只关闭消息并返回原控件。
- 账号测试以账号ID和请求身份隔离，同账号在途去重，离页撤销并丢弃迟到回执。结果显示在固定操作区，完整文本进入气泡；测试结束不改变卡片高度。
- 账号概览使用共享Button呈现操作层级：测试连接为主按钮，刷新用量为描边按钮，调度详情为轻量入口，停用为危险操作。测试结果气泡挂载在触发按钮所在的弹窗内，重试可通过键盘操作，Esc只关闭气泡并将焦点还给触发按钮。
- 账号卡片和概览以紧凑标签展示智能评分 `factors.score × 100`（一位小数）；摘要缺失时显示「评分待更新」。调度详情按新系数显示重置、排队因素，基础分与等待排序分分开标明；预计等待为null时展示压力回退和时长未知，旧响应缺新增字段时保持已有因素。
- 代理卡片名称及费用摘要单行省略，InfoTooltip展示完整信息。旧DOM增量刷新保留data-vue-managed属性及子树，Vue负责组件内部节点。
- 通知与错误以文本渲染；确认busy阻止关闭和重复执行，错误保留窗口。关闭和取消零业务写入。

### 4. Validation & Error Matrix

- 选线读取失败/版本冲突：保留候选并提供重新读取；重新读取成功后以服务端快照重置草稿。
- 测试业务失败/HTTP失败：独立错误状态及完整文本；一个账号结果不清除另一个账号结果。
- 父窗关闭/离页：持久通知保持可见；原生未决确认按取消收口。

### 5. Scenarios and Examples

正确：`show('已保存','success')`；失败使用error并保留阅读时间。错误：共享三秒计时器清除所有账号结果；正确处理是每个账号独立请求和状态。错误：把通知留在已移除的dialog中；正确处理是迁到当前有效宿主。智能分0.675显示「智能评分 67.5」；摘要缺失时显示「评分待更新」。

### 6. Tests Required

`verify_console_ui.py`覆盖七页七档、四列、过期代理、选线取消/冲突、独立账号测试、父窗取消/Esc/离页通知与焦点；`verify_ui_controls.py`验证组件预览。`verify_dialog_typography.py`及`verify_task_feedback_styles.py`与同步原型对比关键计算样式；`npm --prefix apps/web run build`验证类型与产物。
账号概览定向浏览器验证覆盖桌面与390px：四个操作尺寸一致且体现层级，测试中禁用，结果可查看及重试，Esc关闭气泡并恢复焦点；卡片和概览按当前模式展示评分，并区分零分与未观测。


## Scenario: 工作区分区加载与阅读布局

### 1. Scope / Trigger

调整任务首屏、会话交换、工程分区加载、主导航、交付阅读或更新面板时适用。

### 2. Signatures

- `api.openRuntime(): Promise<{ok: boolean}>` 交换 `POST /admin/runtime/session`。
- 正式账号与草稿分别读取 `GET /runtime/api/accounts`、`GET /runtime/api/accounts/login-drafts`。
- 工程主状态、项目池、模型与历史继续使用原 `/projects`、`/projects/catalog`、`/settings/project-requester`、`/projects/agents/{id}/work/page`；养号沿原 namespace 映射。

### 3. Contracts

- `TasksWorkspace.connect`先装入静态模板，以根节点inert控制会话交换期间的动作；成功后挂载控制器。失败显示重新连接，离页丢弃回执。字体就绪不门控页面可见性。
- `openRuntime`仅合并当前在途Promise，成功/失败后释放；鉴权凭据改变清除旧引用。后续入口重新交换，禁止将成功结果作为长期会话缓存。
- 正式账号与登录草稿独立完成和重试；草稿不能进入正式账号选择。工程主状态、目录、模型、历史分别加载；目录/模型未初始化时相应表单inert，模型读取完成前禁止启动。历史失败重试保留配置输入。
- 初始重试、页面、账号、空间、候选及文件读取均核对本轮归属。每次空间挂载清空上个空间的摘要；主状态和历史更新继续保留原表单草稿、节点与焦点。
- 任务及独立入口跟随主题模式（`data-ui-scheme`），旧主题偏好 `vibebench-theme` 与原切换逻辑已移除。六入口采用内容宽度页签、aria-current和focus-visible；窄屏局部横向滚动，选中项可达。
- 终端底栏的重复交付历史按钮移除。当前/最近目标提供交付入口，历史分区继续可达；两者共用冻结读取。完成、停止、待复验标签放入目标卡片，未知状态保留实际值。
- 交付弹窗位于各分区共同父层，禁止放在可隐藏的历史分区内。桌面宽度min(1440px,视口-32px)，高度视口-32px；窄屏边距8px。标题与候选固定，文件导航与源码/报告分区滚动，保留关闭、Esc、焦点恢复及旧回执失效。
- 系统更新弹窗优先呈现当前 / 可用状态与检查动作；有新版时显示安装方式并可直接安装。完整说明、组件维护和版本历史在弹窗内独立展开或进入二级视图。活动维护与需恢复的操作先于发布说明（直接显示进度），已结束操作在概览紧凑呈现；原 UUID / revision / SHA、取消、恢复和回退合同保持。

### 4. Validation & Error Matrix

| 条件 | 期望 |
| --- | --- |
| 会话慢或失败 | 框架可见，动作受控；重新连接重新交换 |
| 字体、草稿、模型、目录或历史慢 | 已完成区域可用，等待/错误归属本区域 |
| 草稿或历史失败后重试 | 正式账号可用，配置草稿保留 |
| 账号/空间切换或窗口关闭 | 原读取回执失效，后台工作保持原许可 |
| 旧dark偏好、窄屏与长内容 | 旧键不读取、跟随主题模式，局部滚动，页面不横向溢出 |
| 更新已最新/陈旧/检查中/失败 | 主状态正确，原安装准入与恢复动作保持 |

### 5. Scenarios and Examples

正常：`Promise.all([api.openRuntime(), api.openRuntime()])`只产生同批一次交换；结束后的下一次调用重新交换。边界：历史等待期间编辑指南，历史失败重试后输入保持。错误用法：等待`document.fonts.ready`才显示整个页面；正确处理是结构先显示、字体独立完成。错误用法：从总览打开位于隐藏历史分区里的弹窗；正确处理是弹窗放在共同父层。

### 6. Tests Required

`verify_workspace_experience.py`覆盖1500ms慢请求、去重与失败重连、独立入口、区域重试、两空间目标状态、三视口及长内容。`verify_workspace_stability.py`覆盖草稿/节点/焦点与迟到响应。原型审计`audit_token_task_design.py`及更新/交付/配置浏览器回归继续执行；只读自动检查与安装等业务写入分别断言。完整后端测试中的抓包渲染提取使用函数边界，禁止依赖可变的分节注释。
