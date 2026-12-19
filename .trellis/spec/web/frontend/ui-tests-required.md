---
applies_to: [apps/web/**, deploy/flower2api/verify_*.py]
triggers: [UI测试, 浏览器验收, theme.test.mjs]
---

# 控制台 UI 必需测试验收矩阵

## 6. Tests Required

```bash
node --experimental-strip-types --test apps/web/tests/theme.test.mjs
npm --prefix apps/web run build
npm --prefix apps/web run dev -- --host 127.0.0.1 --port 4187 --strictPort
python3 deploy/flower2api/verify_ui_controls.py --url http://127.0.0.1:4187/ui-preview.html
python3 deploy/flower2api/verify_ui_kit.py --url http://127.0.0.1:4187/ui-preview.html
python3 deploy/flower2api/verify_ui_shell.py
python3 deploy/flower2api/verify_account_page_design.py
python3 deploy/flower2api/verify_records_pages_design.py
python3 deploy/flower2api/verify_nodes_settings_design.py
python3 deploy/flower2api/verify_theme_settings.py
python3 deploy/flower2api/verify_native_pages_design.py
python3 deploy/flower2api/verify_dark_mode.py
node --experimental-strip-types --test apps/web/tests/update-steps.test.mjs
python3 deploy/flower2api/verify_update_design.py
python3 deploy/flower2api/verify_system_update_browser.py --output <证据目录>
```

- `theme.test.mjs`：默认主题与 ui-foundation.css 浅色块、深色块（只写与浅色不同的值）分别双向一致；深色派生与 `doc/design/console-v2/palette.js` 逐值一致；预设与边界色（含 `#ffee00`、`#111111`、`#000000`）浅色对比度 ≥ 4.5，深色按钮文字 ≥ 4.5、实色对卡片底 ≥ 3、派生文字 ≥ 5.5、中性正文 ≥ 4.5；`knob` 与 `term-*` 取值、深浅输出键集合相同；模式存储矩阵（缺失、非法、抛错、写 `system` 删除键）与 `resolveScheme`；两份 `index.html` 的首帧脚本键名一致、位于样式与脚本之前、不再写 `data-theme`；尺寸派生、种子校验与存储失败矩阵、编辑器纯函数；组件、已迁移页面、`style.css` 与 `approved-design.css` 样式不写死颜色与圆角；旧层变量名、shadcn 色名工具类与 `lucide-vue-next`（含 `package.json` 依赖）不再出现。
- `verify_dark_mode.py`（需先构建）：
  - 深色设计稿（`mock.html?mode=dark`）对深色产品比对：外壳（`ShellFixture` 有新版本与运行中任务）、账号、账号编辑、390 应用栏与账号页、请求、系统更新与进度、任务与工程（含部件一致性）、运行环境、主题设置（深海蓝草稿 + 深色模式 = 2 处修改，预设色块取深色派生值）、授权登录终端（容器墨色、七种 ANSI 色取 `term-*`、视口透明、切换深浅不重建）。只导入各设计脚本的对照表，设计稿以 `?mode=dark&s=<画面>` 打开。
  - 颜色：六个页签 `tokens_only`；`DarkBrowser` 代理让 `verify_native_pages_design.dialogs()` 的 21 个深层弹窗在系统深色下复跑外壳、颜色、底栏与控件一致性；正文类文字色对逐层合成的实际底色抽样 ≥ 4.5；气泡、通知取深色 token。
  - 模式行为：跟随系统切换控制台与内嵌任务页（文档身份不变、不写模式键）；侧栏切换写明确模式并刷新保持、明确模式不再跟随系统；首帧拦截入口模块后 body 插入前根标记与页面底色已是所选深浅、篡改模式键按跟随系统；写入失败提示且界面仍切换；独立 `/runtime/` 跟随系统与保存模式、深色主色为默认派生值；主题设置页模式草稿的待应用数、画板隔离、撤销、跟随系统、保存、侧栏同步、恢复默认与离开保护。
  - 结果与截图在 `.deploy/console-ui-revamp/dark-mode/verify/`。
- 在系统深色下运行的脚本会看到深色：断言任务宿主深浅的脚本改为断言文档根 `data-ui-scheme` 跟随模式（`verify_workspace_experience.py` 在系统深色下期望 `dark`）；按 `('dark','light')` 循环、点击已不存在的 `#theme-toggle` 的旧脚本路径与基线相同，不迁移。
- `verify_ui_kit.py`：与 `doc/design/console-v2/mock.html` 逐项比对计算样式（结构等价项在脚本白名单中注明原因），组件各状态取值、预设与自定义主色、柔光材质、局部主题隔离、刷新保持、存储缺失/损坏/越界/抛错回退、减少动效，以及真实构建入口首屏即为保存的主题（需先 `npm --prefix apps/web run build`）。
- `verify_ui_shell.py`（需先构建）：真实构建加合成夹具，1440 下侧栏、品牌行、版本号两态、导航、计数徽标、底部区、内容区与页头对 `mock.html#accounts` 逐项比对；9 个页面页头无分组名且样式一致；系统设置保存栏比对与「1 项待保存 / 配置已同步」；折叠保持、1440×560 导航内部滚动；390 应用栏比对、抽屉贴左铺满并在导航后关闭；登录页对 `v1/mock.html#login` 比对及空密码、错误密码、成功、显示密码四条路径；零控制台错误。
- `verify_account_page_design.py`（需先构建）：`InteractionFixture` 的 13 个账号（第 4–6 号设为限流、认证错误、停用）。1440×900 对 `#accounts`、`#account-edit` 比对 79 项计算样式（白名单：设计稿 `.acc-name span` 误命中徽标的文字色与字号、99px 全圆）；三列、间距 16、首行三张卡片操作栏底边 ≤ 900；健康条四种色调与 36px；工作区 820 视口居中、滚动内容区时页签带不动、切换页签外框不变、新建无页签带；授权登录 440；390 对 `#mobile` 比对，搜索行展开、聚焦、有搜索词时不收起，其它页面无搜索按钮；零控制台错误；设计稿未画的画面截图存 `--output`。
- `verify_records_pages_design.py`（需先构建）：`RemainingPagesFixture`（第 2 条代理已过期、第 3 条未设到期）与 `BlockFixture`。1440×900 对 `#requests`、`#proxies`、`#tokens`、`#blocks` 比对 63 项计算样式（白名单：99px 全圆开关）；日志卡点击写 PUT、保存中禁用与新值；快捷分段 `outcome=errors`；详情抽屉宽 1020、上右下 14px、面板 `overflow:hidden` 而 `.fui-modal-body` 滚动、四个页签切换外框不变；代理第 4 卡 19 /「另有 1 条已过期」与旧网关缺字段时「—」；代理编辑 680 居中、令牌编辑 760；令牌名称搜索无结果；封禁四段计数与切换；四页 390 无横向滚动及保留列数（请求 4、代理 3、令牌 4、封禁 3），代理 390 点击使用摘要后展开行与账号入口可见；零控制台错误；截图存 `--output`（默认 `.deploy/console-ui-revamp/records/verify`）。
- `verify_nodes_settings_design.py`（需先构建）：1440×900 对 `#nodes`、`#settings` 逐项比对 55 组计算样式（白名单为空）；`StatesFixture` 八种节点状态断言待处理为 5、说明「3 台需检查连接 · 1 台组件异常 · 1 台移除待重试」、远程服务器「5 台待处理」与各状态徽标色，单节点时为「全部正常 / 尚未添加」；节点添加 640、改名 420 居中，改名按 Escape 后淡出期间说明始终为原地址（轮询用不等待的 `all_inner_texts()` 读取：弹窗可能在 `count()` 与读取之间被移除，等待式 `inner_text()` 会一直等到 30 秒超时，并发回归下偶发失败）；设置页修改数字与开关后「已修改」、分类计数与保存栏计数递增，撤销清零且零写入，搜索结果行与分类标签、草稿保留、搜索空态、预热记录；两页 390 无横向滚动、节点卡单列、设置搜索满宽与导航横向滚动；零控制台错误。截图在 `.deploy/console-ui-revamp/nodes-settings/verify/`。
- `verify_theme_settings.py`（需先构建）：`ThemeFixture`（`ShellFixture` 加 `/theme` 页面地址与子框架写请求记录）。覆盖以下内容：
  - 侧栏底部组顺序与选中；
  - 6 个预设逐个切换后，iframe 根 `--ui-color-primary` 变化、页面根不变，画板主按钮背景（等过渡结束）；
  - 1440×900 对 `#theme` 比对 21 组计算样式（白名单为空），面板宽 340、两列同行、不超出视口；
  - 字号改值、单项恢复、越界 / 清空 / 小数拒绝（页头「1 处修改待应用 · 1 项输入无效」，切到颜色分类后尺寸分段计数 1、恢复后消失），阴影步长 0.3 拒绝、1.25 生效；hex `#12` 拒绝、`#ABC` 规整，取色器写入；
  - 撤销草稿；保存后存储种子正确，刷新到 `domcontentloaded` 时根上已有内联主色；恢复默认后保存清除存储；
  - 缩放按钮、滚轮、拖动 60/40、适应，iframe 不可命中、`inert`；子框架写请求只有 `POST /admin/runtime/session`；
  - 离开确认的取消 / 放弃 / 无草稿直达，`beforeunload` 有草稿触发、无草稿不触发；有草稿时退出登录不拦截；
  - 存储损坏、越界回退默认，`setItem` 抛错时提示失败且根不变；
  - 390 应用栏标题、可见同步状态、单列、画布 320 高、无横向溢出；零控制台错误。
  - 截图在 `.deploy/console-ui-revamp/theme-settings/verify/`。
- `verify_native_pages_design.py`（需先构建）：`WorkspaceFixture`、`TaskFeedbackFixture`、`SettingsFixture`、`CaptureFixture`、`DiagnosticsCpuFixture`，以及脚本内的 `ContinueFixture`（续聊回执与 WebSocket 空桩）和 `BindingFixture`（可关联网关账号列表）。覆盖以下内容：
  - 1440×900 对 `#tasks`、`#environments` 逐项比对计算样式（白名单 1 项：设计稿给网关提示条写了更紧凑的内联字号与内边距）；
  - 部件一致性：原生部件与组件库探针逐项一致，包括主按钮、小按钮、危险按钮、搜索、页签托盘与选中项、徽标、提示条、实体卡、操作栏，以及弹窗里的文本输入、下拉、数字输入；挂进原生弹窗的选线控件与组件库探针一致；
  - 颜色与外壳：六个页签、运行环境列表与侧抽屉五个分区、R4 全部 21 个深层弹窗（独立文档的运行时段、环境工作区、内容采集、登录在 `/runtime/` 下打开）内，页面自有元素的文字色与背景色只取 `--ui-color-*`；弹窗外壳圆角、阴影取 token、无描边、标题 780；
  - 弹窗底栏为满宽 `fill-subtle` 底栏、无上边线；任务账号读取失败时加载状态为危险提示条（`role=alert`）并保留重试；
  - 预热块按准备状态着色、任务账号计数、无分组名与终端装饰、抽屉 940 贴右；
  - 保存非默认主题后原生页主色、圆角、字号随之变化，独立 `/runtime/#accounts` 保持默认；
  - 390 单列无横向溢出、打开时不纵向滚动整页；前端与原生资源无 4xx、零页面错误。等待动画时跳过无限循环动画（在线圆点、加载转圈）。
  - 截图在 `.deploy/console-ui-revamp/native-pages/verify/`。
- `update-steps.test.mjs`：正向含迁移、维护中进行中与待执行、越过取消边界的切换合并、无快照部署、恢复路径、旧操作无 `steps`、未知阶段、截断记录。
- `verify_update_design.py`、`verify_system_update_browser.py`（需先构建）：前者对设计稿 `#update`、`#update-progress` 比对 45 项计算样式并检查说明展开、转义与零写入；后者覆盖版本记录与嵌套确认 Esc、居中与矮视口、直接安装默认 60 秒 / 30 分钟 1800 秒 / 双击幂等、步骤与时间、断线重连、快照与迁移、数据恢复、完成与刷新、409、未接入、回退与取消等待、等待对账与恢复。
- 旧原型对比脚本已全部改写或退役，新脚本对第二版设计稿比对计算样式：
  - 最后一个 `audit_full_design.py` 在父任务最终复核时退役；
  - `verify_design_parity.py` 的分组与页签改为常量（第二版设计稿只画出部分分组，不能当来源）。
- 写死的组件颜色改为在被测节点内插入探针元素读取 token 实际渲染值（`verify_shared_pagination.py::token`），不得把旧色值改成新色值再写死。业务断言不放宽。外壳尺寸（侧栏宽、内容区边距）推算出的页面宽度断言改为读取实际值（如卡片区铺满 `#console-content` 内容宽度、右边距等于其实际 `padding-right`），外壳本身由 `verify_ui_shell.py` 对照设计稿核对。
- 脚本读取气泡与弹窗的约定：
  - `InfoTooltip`、`ExecutionNodeBadge` 的气泡内容先悬停触发器，再读 `.fui-info-content`（例如请求列表 `tbody .request-account-identity button` 后的账号邮箱、执行节点徽标后的 `code` 节点键），读完用 `Escape` 加 `page.mouse.move(0, 0)` 收起。不要用 `get_by_role('tooltip')`：reka 的 `role=tooltip` 只是视觉隐藏的纯文本副本，不含 `code` 等子元素。
  - `ModalDialog` 的内容层带 `duration-200`（`DialogContent.vue`，0.2s 且不限定属性），`set_viewport_size` 后立即截图会拍到弹窗宽度与位置变化的中途，须传 `animations='disabled'`。
  - 夹具数量会被继承链改写（如 `TokenDesignFixture` 把账号补到 101 个），分页期望从 `len(fixture.accounts)` 等实际数据算出，不写死条数。
- 运行环境：`verify_shared_pagination.py`、`verify_page_sizes.py`、`verify_task_account_config.py` 会导入 `services/orchestrator` 的测试夹具，需先安装 `services/orchestrator/requirements.txt`（含 `docker`、`sse-starlette`）；`verify_task_account_config.py` 另需 `PYTHONPATH=services/orchestrator`。`verify_management_polish.py` 必须传 `--output`，`verify_system_update_browser.py` 同样需要 `--output`。合成夹具（`verify_environment_ui.Fixture` 一系）只响应已登记的页面地址：`/session-blocks`、`/nodes` 等页面须从 `/` 经侧栏链接进入，直接 `goto` 会因 `dist/<路径>` 不存在而超时；夹具缺的接口在脚本内的子类夹具补齐（如 `verify_ui_shell.py::ShellFixture` 补 `/admin/session-policy-blocks`、`/runtime/api/nodes`）。

- `verify_ui_controls.py`验证真实Vue组件：数字上下界、空值、小数步长、禁用；空选项原值、菜单键盘与禁用选项；搜索焦点、输入法、清空；气泡和原生dialog浮层；720/390px与触屏。测试不得发业务API请求。
- `verify_account_queue_layout.py`使用真实构建与合成接口，在 2248/1440/390px 下切换排队数 0→1→8→0，比较全部卡片的宽高和坐标，验证页面横向边界及排队按钮打开调度详情。
- `deploy/flower2api/verify_agy_accounts_ui.py`（`verify_cost_windows`、`verify_group_scheduling`、`verify_routing_geometry`）联合 `verify_accounts_design.py`、`verify_dark_mode.py`、`theme.test.mjs` 与 `npm --prefix apps/web run build`：验证反重力卡片与概览双组评分胶囊、4 窗 `UsageWindowStats` 悬停气泡（含模型组标题与滚动回退）、旧 `.agy-gateway-windows` 移除、编辑页 5h/7d 上限回填保存（隐藏 `auto_poll_usage`）、`SchedulingDetails` `Segmented` 切换与反重力绑定会话表、浅/深色对比度及 1680/1440/390px 几何无截断。
- 静态稿对应检查位于当前任务的 `research/verify_concept.py`、`verify_account_controls.py`、`verify_account_workspace.py`、`verify_proxy_revision.py`、`verify_request_preview.py`、`verify_settings_preview.py`；只在改动该概念稿时运行对应范围。
- 当前组件证据在 `.deploy/frontend-sidebar-refresh/ui-controls/verification.json`；静态稿证据在 `.deploy/frontend-sidebar-refresh/concept/`。旧截图或过期检查不能替代本次变更验证。
- `research/verify_check_repairs.py`（当前前端任务）覆盖删除全部任务账号后创建、可选上限、跨模块历史、双入口时区与迟到授权、认证代理导入、独立任务/草稿占用及删除前复核；同时要求零浏览器异常和零外部网络请求。
- 新页面采用组件后，补充该页面的保存/取消、权限、错误、异步和接口合同检查。组件测试通过不等价于业务页面迁移完成。

