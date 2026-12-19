---
applies_to: [apps/web/src/**, apps/legacy-web/**]
triggers: [第二版原生页, 任务与工程, 运行环境UI]
---

# 第二版原生页与预览状态契约

### 第二版原生页（任务与工程、运行环境）

- **样式架构**：
  - 任务与工程模板（`apps/legacy-web/index.html`）与 JS 字符串保留原类名，原生 CSS 只引用 `--ui-*`，不在原生模板里使用 `.fui-*`。原因：独立 `/runtime/` 文档读不到组件库 `kit.css`；模板与 JS 里约 125 处 `.btn` 和大量验证脚本依赖原类名。
  - 原生部件与组件库同名部件取同一组 token 与尺寸。权威定义在 `style.css` 末尾「第二版通用部件」，页面区域在 `work-design.css` 末尾「第二版任务工作区」：

    | 原生 | 组件库 |
    | --- | --- |
    | `.btn` / `.btn-sm` / `.btn-primary` / `.btn-danger` | `.fui-button` / `-sm` / `-default` / `-destructive` |
    | 文本输入、`select`、`textarea` | `.fui-input` / `.fui-textarea`（静止填充、聚焦主色环） |
    | `.native-choice-trigger` / `.native-number` / `.native-time-trigger` / `.work-search` | `.fui-choice` / `.fui-number` / `.fui-date-trigger` / `.fui-search` |
    | `.work-navigation` / `a.active` | `.fui-segmented` / `.fui-segmented-item[data-state=checked]` |
    | `.pill` / `.pill-<状态>` / `.work-badge`（`good` / `warning`） | `.fui-badge`（带圆点；运行中 info，成功 success，失败 danger，等待类 warning） |
    | `.work-strip[data-tone]` | `.fui-strip[data-tone]` |
    | `table.data` / `.work-table` | `.fui-table`（圆角表头条、斑马行） |
    | `.work-panel` / `.work-account` / 底部 `.btn` | `.fui-card` / `.fui-entity-card` / `.fui-entity-action` |
    | `.modal-card` / `.modal-titlebar-name` / `.modal-close` | `.fui-dialog` / `.fui-dialog-title` / `.fui-dialog-close` |

  - 原生规则不分层，会压过 `@layer components`。元素级规则用 `:not([class*='fui-'], [class*='fui-'] *, …)` 排除组件库控件；不得为挂进原生宿主的 Vue 控件写原生覆盖（`.proxy-picker-*` 覆盖已删除，只保留弹层 `z-index: 1000`）。
  - 旧变量（`--ink`、`--line`、`--muted`、`--border`、`--amber` 等）定义块全部删除，与 shadcn 同名变量的冲突随之消失。`[hidden]` 对整份文档生效，因为独立文档的环境页签会去掉 body 上的 `.work-console`。
  - 任务宿主不写 `data-theme`，原生样式没有 `[data-theme]` 限定，深浅随文档根 `data-ui-scheme` 与继承的变量（`runtimeModule.ts` 把原生选择器限定在 `.task-runtime` 内，去掉限定不会漏到其它页面）。
  - 终端容器取墨色 token（`--ui-color-ink` / `--ui-color-ink-text`），两种深浅都是墨底。xterm 配色由 `app.js` 的 `terminalTheme(host)` 从容器计算样式读取 `--ui-color-term-*`：`foreground`/`white` 取 `term-fg`、`cursor` 取 `term-cursor`、`cursorAccent`/`black` 取 `ink`、`brightBlack` 取 `term-dim`、其余 ANSI 色对应取值；`background` 透明并开启 `allowTransparency`，底色由容器给出，切换深浅时已打开的终端不需要重建。
  - `!important` 只保留以下例外，其余靠选择器特异性：
    - `.xterm-host .xterm-viewport` 的透明底，用来覆盖 xterm 写在行内的底色；
    - `.hidden` 工具类与全局 `[hidden]`；
    - `prefers-reduced-motion` 全局重置（一份）；
    - 原始 `select.native-choice-source` / `input.native-time-source` 的视觉隐藏；
    - Vue 运行环境侧抽屉分区的 `[hidden]`。
- **任务与工程**：
  - 页头 `.runtime-heading` 无分组名，规格同 `PageHeader`。内边距同 `.console-content`（24 / 28 / 48；≤1000 横向 20）。≤760 时标题由应用栏显示，页头视觉隐藏。
  - 模块页签 `nav.work-navigation` 是分段托盘：按内容排列，≤760 横向滚动。
    - 图标依次为 users / box / zap / todo / activity / list。
    - `#work-account-count` 在任务账号读取成功后显示数量，读取前和失败时为 `hidden`。
    - 激活页签只在托盘内横向滚动，不得用 `scrollIntoView`：它会纵向滚动整页，把移动端应用栏滚出视口。
  - 区块头 `.work-list-head` 由 `.work-list-title`（标题、说明）和 `.work-list-toolbar`（搜索 300、筛选、主按钮）组成一行；id 与事件不变。≤760 时工具栏占满一行，搜索与主按钮同排、放不下换行。
  - 任务账号加载状态 `#accounts-load-status` 是 `work-strip`：读取中 `data-tone=neutral`，读取失败 `data-tone=danger`、`role=alert`，重试按钮靠右。
  - 任务账号卡 `.work-panel.work-account` 同 `EntityCard`：
    - 组成：`.initial`（40px 主色图标块）、`.work-badge`（`good` 为成功色）、代理行、节点块 `.work-account-node`、键值行 `.work-condition`、链接、网关块 `.work-gateway-actions`。
    - 网关状态为 `p.work-strip[data-tone][role=status]`：`passive_quota.account_error` 为 danger（文案为原因），`source=manual` 为 info，其余为 neutral。
    - 底部 7 个按钮组成操作栏：按内容自适应宽度，放不下换行，删除为危险色。
  - 原生弹窗 `.modal-card` 同 `.fui-dialog`：圆角 card、`--ui-shadow-modal`、无描边；标题为 `--ui-font-size-heading` / 780，宽度不变。终端风角框和扫描线已删除，续聊弹窗标题为「继续运行」。
  - 弹窗底部按钮行（`.work-form-footer`、表单末尾的 `.row-end`）同 `.fui-modal-foot`：满宽 `--ui-color-fill-subtle` 底栏、无上边线、贴住弹窗左右与底边。贴底的底栏直接改底色；内缩在表单末尾的，按该表单的内边距用负外边距铺满。
- **运行环境**（`RuntimeEnvironments.vue` 加 `src/native-environment.css`，`@layer components`）：
  - 侧抽屉外壳的 `[data-slot=dialog-content]` 尺寸规则放在层外，用来压过全局不分层的高度限制。
  - 工具栏 `Toolbar.environment-toolbar`：`Segmented`（全部环境 / 就绪 / 需要关注 / 已停止，`role=radio`，名称形如「需要关注 1」）、`.runtime-result-count`、`SearchInput`（280）。
  - 卡片 `EntityCard.environment-rich`，保留 `data-environment`、`aria-label`：
    - 头部：`IconTile` 取平台色；标题 `.fui-entity-card-name` 后接 `PlatformBadge`；副标题含 `ExecutionNodeBadge`；状态为 `Badge dot.environment-status`，`tone(row)` 映射为 healthy→success、muted→secondary、warning→warning。
    - 三组件托盘 `.environment-role-strip`：运行中为成功色，其余置灰。
    - 预热块 `.environment-readiness[data-tone]` 由 `preparationTone(row)` 决定：ready→success，failed→warning，其余 neutral。它与 `preparationLabel` 同源，不跟环境状态。反重力按文案的判定顺序：等待工具结果、正在预热为 neutral；failed 为 warning；ready 只有空闲热进程大于 0（「热进程就绪」）才是 success，空闲 0（「等待准备」）或未知（「状态待核对」）为 neutral。
    - 操作栏是四个 `EntityAction`，「环境详情」为 primary。
    - 反重力环境（主线移植）：名称取 `environmentName(row)`（网关账号名 → 环境名 → 未命名环境），搜索同时匹配网关账号名；版本行为「AGY 版本」，内核取 `kernelLabel(row)`（已加载候选前 8 位或「AGY 原生」）；预热块显示「AGY 热进程 空闲 / 总数 · 预热中 N」，状态含「正在预热 / 等待准备 / 待对账」；没有 CRIU 时特性行只剩内容采集，`.environment-feature-row:has(> button:only-child)` 单列；不显示运行时段。详情概览以「空闲热进程」替代 CRIU 统计。请求内核分区用 `ChoiceSelect`「请求内核」（`.environment-kernel-select`）选择平台内置或宿主机已准备的候选，按 `expected_generation` / `expected_kernel` 提交。
    - 工具续轮模式（主线 v1.30 移植）：位于请求内核行与其提示之下，同样是 `ChoiceSelect`「工具续轮模式」（`.environment-kernel-select`，与请求内核同宽）+ outline「保存模式」，读取失败时追加「刷新模式」。选项取 `agyToolContinuationLabels`（领取续轮 / 历史续轮 / 领取优先，历史兜底），`supported=false` 时只有「领取续轮」可选并提示「当前发送器或请求内核暂不支持历史续轮。」；保存按读取到的 `expected_generation` / `expected_revision` 提交，环境代次变化或切换内核后重新读取。第二版环境详情是 reka `Dialog`，不传主线为原生 `<dialog>` 写的 `portal-target`。
    - 卡片准备状态沿 `preparationLabel(row)`：AGY 在状态后附 `agyPreparationReasons` 的原因（如「等待准备 · 等待节点容量」「准备失败 · 热进程启动失败」），空闲数只取 `idle_workers` 或 `workers=0`，不再由 `workers - active` 推算。
  - 定位契约（脚本依赖）：`.environment-rich`、`.fui-entity-card-head`、`.fui-entity-card-name`、`.fui-entity-card-actions button`、`.environment-readiness strong`、`.environment-resources-grid`、`.runtime-environment-dialog`、`.environment-sections button`。
- **独立 `/runtime/` 文档**：
  - 读同一组 legacy CSS 和 `ui-foundation.css` 的默认值，不应用用户主题种子；深浅跟随所选模式：`index.html` 首帧脚本读模式键写 `data-ui-scheme`，并在跟随系统时订阅系统偏好（独立文档不运行 Vue 的 `initTheme`）。
  - 环境页签专用的 `environments.css`、`environment-design.css` 只做 token 化，不按新稿重排。
  - 改动原生资源时更新 `index.html` 的 `?v=`（本次为 `20261121-dark-mode`）。
- **示例**：
  - 错误用法：原生 `button {…}`、`input {…}` 这类元素级规则不加排除，或者给 `ProxyPicker` 写原生覆盖。不分层的原生规则会压过组件库，选线控件变回旧外观。
    - 正确处理：元素级规则排除 `[class*='fui-']` 及其后代，Vue 控件外观只由组件库定义。`verify_native_pages_design.py` 会比对宿主内外的计算样式。
  - 错误用法：按「`.work-console` 总在祖先链上」删除不带它的同名声明。
    - 正确处理：独立文档的环境页签会移除这个类，要按实际 DOM 判断。

### 布局与信息组织

- 左侧为可折叠导航，右侧直接从页面标题开始。当前基准取消“我的工作空间”卡片和重复顶部工具栏；折叠/展开放到侧栏底部管理员区域。
- 品牌旁保留版本与系统更新入口；折叠后可见，图标入口有可访问名称。移动端保留紧凑导航按钮，所有模块仍可达。
- 侧栏按视口高度布局；预览条滚出后释放对应高度。长菜单在侧栏内部滚动，不在页面底部露出侧栏背景缺口。
- 详情/编辑工作区固定标题和页签，仅正文滚动；复杂表单在桌面扩宽并分组。保留草稿、取消和保存语义；不以删除字段或隐藏功能入口换取简洁。
- 同一账号的概览、配置、调度、环境与诊断使用同一工作区：820px 居中 `ModalDialog`（面板类 `.account-workspace`），页签为 `nav` 插槽中的 `Segmented.account-workspace-tabs`（role=radio，「调度」有排队时带排队数）。有页签时面板固定高 `min(840px, 100dvh − 32px)`，切页签只换内容区、外框不动；新建账号无页签、按内容高。页内导航保持上下文，二级弹窗主要用于独立确认。
- 转发方式与代理选择属于主要配置；认证字段放在高级配置。排队数量直接可见。
- 账号状态栏使用单行弹性布局，长状态文字省略显示，排队按钮保持可见且不收缩。徽标显隐和数字变化保持状态栏行高、卡片尺寸及相邻卡片位置稳定，避免轮询刷新引发布局跳动。
- 滚动条在滚动时显示，停止800ms后250ms淡出，轨道宽度稳定。采用减少动画偏好时缩短动画，高对比模式采用系统颜色。这一行为目前在静态稿中实现，正式迁移时沿用同样验收。


### 预览状态与连续操作合同

- `renderNumberControl(name,label,value,min,max,step=1,required=true)` 默认必填；可选字段显式传 `required=false`。养号 `interval_max_minutes` 留空保存 `null`，填写时校验不小于下限；不能使用 `Number('')` 将空值变成0。
- `createWorkSpace(mode,id,sample=false)` 为每个新账号生成独立对象。新建账号先准备完整账号与工程/养号空间，再统一写入。账号ID单调分配，删除后不复用历史身份；禁止复制某个可删除账号的配置作为默认值。
- `accountsUsingProxy(id)` 返回带 `kind: gateway|task|draft` 的引用集合，供使用列表、摘要和删除前检查共用。已绑定任务账号按网关有效代理归属去重；独立任务账号及登录草稿均阻止删除。跳转入口保留所属域，禁止只用数字ID推断账号类型。
- `importProxyPreview(form)` 复用 `parseProxyInput(text)` 校验整批输入，全部成功后写入；失败保留输入和原列表，只展示行号及安全原因。公开 `url` 不含认证信息，`username/password` 独立保存并可在编辑中回填。
- `workTimezone(account)` 优先读取 `workEnvironmentRefs` 指向的环境时区；无映射时读取任务配置。卡片、搜索和重授权回填使用同一读取入口。环境保存同步任务镜像；已绑定账号的授权提交沿用当前环境时区，避免旧草稿覆盖新的设置。
- `navigate(page,syncLocation=true)` 同步主路由；任务子页共享 `workLocationHash()`。相同地址的重绘不新增历史。`restorePreviewLocation()` 恢复页面并关闭旧浮层，恢复过程不再次入栈。

### 复用与业务边界

- 先复用已有 Button/Input/Dialog/Card，新增通用控件放在 `components/ui/`；当前四个控件通过 `controls/index.ts` 导出。
- 调度评分、配额状态、代理到期策略、账号关联、认证请求属于业务层，不能塞进通用输入控件或工具提示组件。
- 不把整个账号卡片抽成包含账号、代理、任务开关的万能组件。先抽稳定的原子控件，再根据真实多处使用提取布局组合。
- 组件演示页用于开发与验证，正常生产构建入口仍是 `index.html`。正式账号页已使用 NumberInput、ChoiceSelect 和 InfoTooltip，调度详情使用 ChoiceSelect 和 SearchInput。其他页面按迁移进度接入。

