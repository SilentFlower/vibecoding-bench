---
applies_to: [apps/web/src/**]
triggers: [视觉Token, 控件行为, 日期时间筛选, 宽屏指针]
---

# 控制台视觉 Token 与基础控件契约

### 第二版设计决定

用户确认第二版时，有 6 条决定与此前规范不同，以下列实现为准：

1. **白色侧栏**：`.console-sidebar` 底色取 `--ui-color-surface`，配 `--ui-shadow-side`。选中项 `.navigation-item.is-active` 用 `--ui-color-fill-active` 浅底，图标取 `--ui-color-primary`。
2. **紫色填充主按钮**：`.fui-button-default` 底色取 `--ui-color-primary`，文字取 `--ui-color-on-primary`。原生 `.btn-primary` 取同一规格。
3. **卡片去边框改阴影**：`.fui-card`、实体卡与原生 `.work-panel` 不画描边，用 `--ui-shadow-card` 区分层次，圆角取 `--ui-radius-card`。
4. **页头去分组名**：`PageHeader` 与原生 `.runtime-heading` 只有标题、一行说明和右侧操作，不显示所属分组。
5. **更紧凑的字号与控件高**：正文基准 13px（`--ui-font-size-md`），控件高 32 / 38 / 44px（`--ui-control-sm/md/lg`）。两者都按阅读档位递增，取值见下方 token 表。
6. **系统更新改弹窗**：品牌旁的版本号是系统更新入口，打开 `SystemUpdateDialog`，地址不变；直接访问 `/updates` 时打开控制台并自动弹出该弹窗。

### 视觉 Token 与层次

新 token 的默认值在 `apps/legacy-web/ui-foundation.css`（Vue 由 `main.ts` 全局引入，独立 `/runtime/` 文档以 `<link>` 引用，已在运行时桥接白名单），与 `apps/web/src/theme/tokens.ts` 的 `createTheme(DEFAULT_THEME_SEED)` 逐项一致，由 `apps/web/tests/theme.test.mjs` 校验。命名带分类前缀：

| 分类 | 前缀 / 名称 | 默认取值（第二版浅色） |
| --- | --- | --- |
| 颜色 | `--ui-color-*`：`layout/surface/fill/fill-hover/fill-muted/fill-subtle/fill-strong/track/line/mask/scrollbar`、`text/text-2/text-3/text-4`、`table-head/table-stripe/table-hover`、`primary/primary-hover/primary-container/primary-text/primary-ring/on-primary`、`success\|warning\|danger\|info` 及其 `-text`、`-bg`、`neutral-text/neutral-bg`、`cc-*/agy-*`、`brand/ink`、`on-ink/ink-text/ink-muted`（墨底文字，不随主题与深浅；墨底区块的文字取 `ink-text`，不要用 `text-4`）、`fill-active`（侧栏选中底，柔光材质下随主色偏移）、`feedback-surface/feedback-text`、`knob`（开关滑块，深色下不能用卡片底）、`term-fg/term-dim/term-cursor/term-red/term-green/term-yellow/term-blue/term-magenta/term-cyan`（终端配色，两种深浅相同，底色取当前 `ink`） | 主色 #6c54b4，正文 #0f1527，页面底 #f5f6fa；深色见 `:root[data-ui-scheme=dark]` 块（页面底 #0f1018、卡片 #171824、正文 #eceef6） |
| 字号 | `--ui-font-size-xs/sm/meta/md/title/card/heading/page` | 11.5 / 12 / 12.5 / 13 / 14 / 16 / 20 / 28px |
| 控件高 | `--ui-control-sm/md/lg` | 32 / 38 / 44px |
| 圆角 | `--ui-radius-btn/control/block/card` | 6 / 8 / 12 / 18px |
| 阴影 | `--ui-shadow-card/pop/modal/raised/knob/side/bar`（side 侧栏、bar 移动端应用栏） | 见 ui-foundation.css |
| 其它 | `--ui-space-unit`（4px）、`--ui-font-family`、`--ui-font-family-mono` | |

- 字号与控件高 = 种子 + 阅读档位（`--ui-tier` 由三档媒体查询设为 0/1/2）。派生块挂在 `:root, [data-ui-theme]` 上，局部主题容器能独立重算。
- 页面与组件只引用新 token，不写死颜色和圆角；悬停、按下等设计稿未给的状态色用 `color-mix()` 由 token 混合。`theme.test.mjs` 静态校验 `components/ui`、`kit.css`、`console-shell.css`、`ui-foundation.css`、`pagination.css`、已迁移页面的样式文件与组件，以及原生页（`apps/legacy-web` 的 7 份 CSS、`native-environment.css`、`TasksWorkspace.vue`、`RuntimeEnvironments.vue` 与 `runtime/` 下的弹窗和分区组件）中颜色字面量只出现在 `--ui-color-*`/`--ui-shadow-*` 定义里，`border-radius` 只取 token；原生 CSS 不再定义旧变量；两份图标 sprite 逐字节一致。
- **旧层已删除**：以下名称已全部删除，不得再引用：
  - shadcn 变量（`--background/--primary/--border/--muted-foreground…`、`--radius`）及 `@theme` 里对应的 `--color-*`、`--radius-*`、`--text-xs/sm` 映射；
  - 旧控件 token（`--ui-accent/--ui-border/--ui-text…`）；
  - 阅读尺寸（`--ui-font-body/--ui-control-height…`）；
  - `--font-body/--font-mono`；
  - `@custom-variant dark`（深浅由 `data-ui-scheme` 决定）。
  - `style.css` 的 `@theme inline` 只把 Tailwind 自身的 `--font-sans/--font-mono` 指向 `--ui-font-family(-mono)`，让预检与 `font-sans/font-mono` 工具类取同一字体栈。全局默认描边色取 `--ui-color-line`，轮廓色取 `color-mix(in oklab, var(--ui-color-text) 50%, transparent)`。
  - `theme.test.mjs` 静态断言 `apps/web/src`、两份入口 HTML 与 `apps/legacy-web` 的样式和脚本中不出现以下内容：
    - 这些旧名；
    - shadcn 色名工具类（`bg-background`、`text-muted-foreground`、`border-border` 等）。删除映射后这类工具类不会报错，只是静默不生成样式；
    - `lucide-vue-next`。图标只用 `@/components/ui/icon` 的 sprite，依赖已移除。
  - 错误：`<p class="text-muted-foreground">`。正确：在页面样式文件里定义取 `--ui-color-text-3` 的类（如 `request-records.css` 的 `.request-wire-note`）。
- **层叠**：组件样式在 `kit.css` 的 `@layer components`；业务传入的 Tailwind 工具类可覆盖组件默认值，未分层的页面规则在页面迁移前仍压过组件。不得新增未限定页面作用域的 `[data-slot=…]`、`.fui-*` 全局覆盖。全局兜底焦点框在 `@layer base`。
- 卡片、弹窗、表格的根元素不设颜色、行高、字体等可继承属性，内部内容由页面基准决定；组件自带的文字部件（标题、说明、表头、辅助值）显式设置。第二版页面基准为 13px / 1.55 / `--ui-color-text`。
- **主题模式与深浅**：
  - 三种模式（跟随系统 / 浅色 / 深色）存在 `localStorage['flower2api.theme-mode']`，与种子分开：种子保持 `version: 1`，种子损坏不影响模式；没有保存值（含升级后的现有用户）为跟随系统。
  - 文档根 `data-ui-scheme="light|dark"` 决定深浅：`ui-foundation.css` 的 `:root` 为浅色默认值并设 `color-scheme: light`，`:root[data-ui-scheme=dark]` 只写与浅色不同的深色默认值并设 `color-scheme: dark`（原生控件、滚动条、日期面板一起变深）。`theme.test.mjs` 断言两块与 `createTheme(默认种子, 'light' | 'dark')` 双向一致。
  - 首帧：`apps/web/index.html` 与 `apps/legacy-web/index.html` 的 `<head>` 在任何样式与脚本之前各有一段同步内联脚本，读模式键并结合 `matchMedia('(prefers-color-scheme: dark)')` 写 `data-ui-scheme`；键名由单测校验与 `THEME_MODE_STORAGE_KEY` 一致。开发服务器靠脚本注入样式会闪一下，防闪烁以构建产物为准。
  - `initTheme()` 按同一规则再解析一次：有保存种子或文档根已有内联变量（本次会话保存过默认主题）时整组写 `createTheme(seed ?? 默认, scheme)`，否则由 CSS 默认值生效；模式为跟随系统时订阅系统偏好、整组重写，无需刷新。嵌在主题画板 iframe 内（`window.parent !== window`）时不订阅，深浅与变量由父页面按草稿写入。
  - 侧栏快捷切换按当前实际深浅切到另一种，并保存为明确的浅色 / 深色；回到跟随系统在主题设置页选择。
- **深色派生**（`createTheme(seed, 'dark')`，规则与确认稿 `palette.js` 同源，单测逐值比对六个预设与四个功能色）：中性色为手调常量 `NEUTRALS_DARK`；主色实色用 `lightenUntil` 提亮到对卡片底 ≥ 3.2，按钮文字先白，白字不足 4.5 改 `#0f1527`，仍不足继续提亮实色；`hover` 明度 +0.05、`container` = 实色 20% 混入卡片底、`text` 明度 +0.1 后提亮到对 `container` 与卡片底 ≥ 5.5、`ring` 35% 透明；功能色实色同样 ≥ 3.2，`bg` = 实色 14% 混入卡片底，`text` ≥ 5.5；柔光同样把底色组向主色偏移 4%；阴影底色取纯黑并加深，`pop`/`modal` 加 `rgba(255,255,255,.07)` 细描边，`side`/`bar` 为 1px 亮线。`lightenUntil` 遇到纯黑等被 8 位舍入吞掉的增量时累加增量，其余情况逐步 +0.02，循环有界。
- **主题种子**：浏览器只保存种子（`localStorage['flower2api.theme']`，`version: 1`），任一字段非法、存储读取抛错时整体回退默认；`main.ts` 在 `createApp` 前调用 `initTheme()`，首次渲染即为用户主题与所选深浅。`applyTheme(el, vars)` 写内联变量并标记 `data-ui-theme`，用在容器上只影响子树；弹层默认 Teleport 到 body，局部主题内需传 `portalTarget`。派生文字色与按钮文字对比度不低于 4.5（白字不足时改深色字，两者都不足时压暗主色）。

- 按CSS视口采用三档阅读尺寸：小于1920px、1920～2559px、2560px及以上。新组件：正文/按钮/输入 13/14/15px，辅助文字 12/13/14px，弹窗标题 20/22/24px，页标题 28/30/32px；控件高 38/40/42px（小号 32/34/36px）。旧层阅读尺寸（正文 14/15/16px、控件 40/42/44px）在页面迁移前保持不变，html 根字号仍取旧层 `--ui-font-body`。禁止整页zoom或按物理像素缩放。
- 常用间距采用4/8/12/16/24px，页面容器24–40px；窄屏16–20px。页面主内容使用柔和浅底，内容卡片使用白色和轻边框。
- 字体采用 Inter Variable 与明确的中文系统回退；关键数字使用等宽数字或 JetBrains Mono Variable。字体资源本地托管，许可证参考 `doc/design/font-licenses.txt`。页面与控件通过 `--ui-font-family` / `--ui-font-family-mono` 使用字体栈，字体资产在 `apps/web/src/assets/fonts/`。
- 成功/执行状态用绿色，等待/临近到期用琥珀色，失败/已过期用红色，紫色用于选中与偏好。颜色同时配文字含义。
- 焦点只画在完整交互容器上：数字输入、带图标的搜索栏用 `:focus-within`；内部输入框去掉重复 outline/shadow。键盘焦点必须可见，强制颜色模式保留系统高亮。
- 组件状态约定：键盘焦点为 2px 主色外框（输入类为主色细环加 `primary-ring` 外圈）；禁用不透明度 .45、`not-allowed`；加载沿用 `aria-busy`；过渡 .15s，`prefers-reduced-motion` 下无过渡与动画；`forced-colors` 下保留系统高亮。

### 控件行为

**数字输入**

- 保留 `type=number` 与原生 `min/max/step/required` 校验，使用清晰的减/加按钮替代系统微型箭头。
- `''` 代表用户清空。不得转换为0、自动提交或偷偷钳制手输越界值；表单提交时展示真实校验结果。
- 步进调用原生 `stepUp(direction)`，保留小数步长。达到上下限禁用对应按钮；`disabled/readonly` 同时禁止步进。
- 组件的 v-model 可返回数字。SettingsMap 一类字符串 API 必须在业务边界转成字符串，沿用现有设置合同。

**单选菜单**

- Vue 使用现有 reka-ui 的 Select 能力，避免每页维护一套焦点、键盘和浮层代码。
- 内部编码不得泄露到业务 v-model 或 `FormData`。例如“未设置”的业务值 `''` 必须原样提交。
- 支持键盘方向键、文字定位、Enter选择、Esc关闭及焦点返回；禁用项禁止选中。选择暂时移到其他候选但取消时保持原值。
- `modelValue` 不在当前选项中时显示“当前选项不可用”，不自动改成第一项。最终提交的选项白名单仍由业务层校验。
- 少量枚举用 `ChoiceSelect`；大量代理线路用可搜索、限高、分批加载的专用选择器。不要把几百条代理直接铺进表单。

**信息气泡**

- 需要设计样式的完整数据提示使用 `InfoTooltip`，不使用浏览器原生 `title` 承载大段核心信息。
- 支持悬停、键盘焦点及触屏点击；指针可进入气泡阅读。内容仅用于只读文本，含表单或操作按钮的内容应采用Popover/Dialog。
- 原生 `<dialog>` 中必须通过 `portalTarget` 指向该dialog，确保浮层处于正确的模态范围；普通页面默认portal到body。
- Esc先关闭当前浮层并阻止同次按键关闭父dialog。滚动、切换或卸载后不得留下脱离触发器的浮层。
- 账号请求数、Token、折算及预计费用均保留；紧凑卡片固定单行，超长省略，气泡与详情展示完整信息。真实0、未知、过期和未设置分别呈现。

**搜索输入**

- 图标、输入和清空按钮使用一个完整焦点边框；内部不再画第二层边框。
- 输入事件只更新文本。`search` 只在普通Enter时触发；中文输入法确认阶段不触发业务搜索。
- 清空后输入框继续获得焦点。组件不推测搜索字段、不自行调用API；业务方负责过滤、分页重置、异步代次与错误提示。
- 搜索代理时只使用名称、公开地址、出口IP和地区等公开信息，凭据不进入列表、搜索文本或提示日志。

### 日期时间与账号筛选

- 请求开始/结束时间与代理到期时间共用 `renderDateTimeControl`，提供月份切换、日期网格、时分、今天、清空与确定。
- 隐藏表单字段存储浏览器本地 `YYYY-MM-DDTHH:mm` 或空字符串；提交时由业务所有者转换ISO。不得直接截取UTC字符串作为本地值。
- 选择过程中只修改草稿；Escape、外部关闭保持原值。确定时校验小时0–23、分钟0–59，拒绝本地夏令时缺失时段的静默归一化。日历支持方向键，弹窗中的Escape先关闭日期面板。
- 请求时间范围为起点包含、终点不包含，开始必须早于结束。代理延长按原到期时间或当前时间的较晚者计算，保存后生效；这些规则属于业务层。
- 账号条件用名称/邮箱搜索选择，“全部账号”对应空内部值。ID只用于接口关联，不让用户通过记忆ID完成常规筛选。缺失历史资料保留追溯标签。
- `renderChoiceSelect(..., searchable=true)`在选择菜单中提供搜索；候选高亮序号与实际选项值分别维护，过滤后选择仍提交原ID。无匹配、取消、键盘操作保持完整语义。
- Vue 的 `DateTimeControl` 使用 reka-ui Calendar 与 `@internationalized/date`，接受 `modelValue: string | null`、`label`、`disabled?`、`portalTarget?`，确认时输出ISO或清空null。请求查询与代理到期共用此组件。原生运行时段使用 `ui-controls.js` 的时间面板，确认后仍提交原 `HH:mm` 字段；取消及Escape保持原字段。


### 宽屏与操作指针（2026-11-15用户补充）

- 控制台与主内容随视口铺满，侧栏固定在视口左侧。用户最新决定覆盖原型1920px应用上限及1510px内容上限；常规视口继续复用定稿间距。
- 1680px及以上账号采用四列，卡片按可用宽度均分。390px单列；1280px两列；1340–1600px三列。同排卡片等高，运行指标和操作栏对齐。单列卡片按自身内容撑开。禁止以提高列数压缩卡片信息。
- 所有可点击按钮、链接、页签与菜单项使用手型指针。实际disabled按钮显示禁用指针并由浏览器禁止点击；组件型禁用链接维持原有事件屏蔽。
- 原生任务与环境复用 `apps/legacy-web/ui-controls.js`，保留原生字段的name/value、约束及input/change事件。菜单、时间面板的Escape先关闭最上层；选择和时间取消不修改原字段。
- 原生页和Vue页滚动条在滚动时显示，800ms无滚动后隐藏滑块；轨道宽度保持稳定。
- 回归入口：`verify_viewport_interactions.py`、`verify_runtime_workspace_design.py`、`verify_remaining_pages.py`；使用合成接口。

