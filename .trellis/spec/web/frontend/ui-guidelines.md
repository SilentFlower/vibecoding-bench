# 控制台 UI 与复用控件

## 1. Scope / Trigger

- 修改账号、代理、令牌、任务、环境、授权登录的布局、表单、菜单、气泡或滚动行为时读取本规范。
- 设计基准：组件库、外壳与全部页面以 `doc/design/console-v2/mock.html`（第二版定稿，`#<画面>` 切换；`?mode=dark#<画面>` 为深色「夜幕紫灰」，另有 `#terminal` 授权登录终端与 `#palette` 色板画面，深色派生取值在同目录 `palette.js`）为准；登录页以 `doc/design/console-v2/v1/mock.html#login`（第一版，仅该画面有效）为准。旧原型 `flower2api-concept.html` 已删除，不再作为对照。用户已基本认可账号页，后续增量以任务记录的最新决定为准。
- 组件库：`apps/web/src/components/ui/`（样式集中在 `components/ui/kit.css`）；主题运行时：`apps/web/src/theme/`。实际运行示例：`apps/web/ui-preview.html`、`apps/web/src/previews/UiPreview.vue`、`KitShowcase.vue` 与 `CompositeShowcase.vue`（组合组件）。外壳样式：`apps/web/src/console-shell.css`。
- 静态稿中的代理检测、到期配置和授权步骤是本地模拟。其业务页面与后端的正式迁移仍属当前任务后续实施，不能把视觉预览作为生产能力证据。
- 本规范规定新设计及逐页迁移的视觉/交互合同。现有 API、权限、错误恢复、原生页面生命周期规则继续遵守 [frontend-guidelines.md](./frontend-guidelines.md) 和 [原生组件规范](../../legacy-web/frontend/component-guidelines.md)。

## 2. Signatures

统一导入路径：

```ts
import { NumberInput, ChoiceSelect, InfoTooltip, SearchInput, DateTimeControl } from '@/components/ui/controls';
import type { ChoiceOption } from '@/components/ui/controls';
```

| 组件 | 输入与事件 | 使用范围 |
| --- | --- | --- |
| `NumberInput` | `modelValue?: number \| string`，`label: string`，`id?`，`min?`，`max?`，`step?: number = 1`，`disabled?`，`readonly?`，`invalid?`；`update:modelValue(number \| string)`；`label-extra` 插槽 | 并发、RPM、百分比、端口、TTL等数值 |
| `ChoiceSelect` | `modelValue?: string`，`options: readonly ChoiceOption[]`，`label`，`name?`，`placeholder?`，`disabled?`，`required?`，`invalid?`，`portalTarget?: HTMLElement \| string`；`update:modelValue(string)`；`label-extra` 插槽 | 有限枚举单选，如认证、Billing、订阅类型 |
| `InfoTooltip` | `label: string`，`title?`，`delay?: number = 150`，`portalTarget?`；`trigger`插槽与默认内容插槽 | 只读完整统计、字段口径说明 |
| `SearchInput` | `modelValue: string`，`label`，`placeholder?`，`disabled?`；`update:modelValue(string)`、`search(string)` | 列表或会话搜索，业务方决定请求时机 |

新增组件（`@/components/ui/<目录>` 导入）：

| 组件 | 输入与事件 | 说明 |
| --- | --- | --- |
| `Segmented` | `modelValue: string`，`options: readonly SegmentedOption[]`（`value/label/count?/icon?/disabled?`；`count` 为数字或「—」等占位文字），`label`（无障碍名），`disabled?`；`update:modelValue(string)` | reka RadioGroup；托盘加白色滑块，可带计数 |
| `Switch` | `modelValue: boolean`，`label?`，`disabled?`，`id?`；`update:modelValue(boolean)` | 无关联可见文字时必须传 `label` |
| `Checkbox` | `modelValue: boolean \| 'indeterminate'`，`disabled?`，`id?`；默认插槽为文字；`update:modelValue(boolean)` | |
| `RadioCardGroup` | `modelValue?: string`，`options: readonly RadioCardOption[]`（`value/label/description?/disabled?`），`label`，`name?`，`disabled?` | 单选卡 |
| `InputGroup` | `prefix` / 默认 / `suffix` 插槽，内部放 `Input` | 整组 `:focus-within` 一个焦点框 |
| `Empty` | `title`，`description?`；`icon`、`actions` 插槽 | 空态 |
| `Skeleton` | 尺寸由 class 决定 | 减少动效时静止 |

组合组件（`@/components/ui/<目录>` 导入，样式在 `kit.css`）：

| 组件 | 输入与插槽 | 说明 |
| --- | --- | --- |
| `PageHeader`（`page-header`） | `title`，`description?`；`actions`、`description` 插槽 | 页面唯一 h1；底边距 18px；≤760px 标题与说明仅读屏可见（应用栏显示标题），无操作时不占高度 |
| `OverviewGrid` / `OverviewCard`（`overview`） | 卡片：`label`，`value?`，`unit?`，`caption?`，`tone?`（primary/success/warning/danger/info），`interactive?`；`icon`、`value`、`caption` 插槽 | 网格 4 列，≤1000px 2 列，≤600px 1 列。`interactive` 时根元素为 `button type=button`（正文与标签改为 `span` 并显式成块，外观不变），带悬停底色、`primary` 聚焦环与禁用态，`disabled`、`aria-label` 与点击由调用方传入（请求页「后续请求日志」卡） |
| `IconTile`（`icon-tile`） | `tone?`（另含 cc/agy/neutral），`size?: 'sm' \| 'md' \| 'lg'`（32 / 36 / 40px；sm 圆角 `block − 3px`、图标 14px，用于表格行内）；默认插槽为图标 | 装饰性，`aria-hidden` |
| `Toolbar`（`toolbar`） | 默认插槽（左）、`end` 插槽（右） | 窄屏换行；直接子级的 `Segmented` 横向可滚动 |
| `EntityCard` / `EntityBlock` / `EntityAction`（`entity-card`） | 卡片：`title`，`subtitle?`；`media`、`title-extra`、`subtitle`、`status`、默认、`actions` 插槽。操作：`tone?: 'default' \| 'primary' \| 'danger'`，`disabled?`，点击经属性透传 | 操作底栏按动作数等分，≤600px 按 96px 最小宽换行 |
| `TableCard`（`table-card`） | `title?`，`count?`；`toolbar`、默认（`Table`）、`footer`（分页）插槽 | 表格区横向滚动；最右列的 `TableHead` / `TableCell` 加 `fui-table-actions` 即固定在右侧，底色跟随行状态。省略 `title` 时头部加 `.is-bare`、工具栏占满整行，放一个 `Toolbar`（分段在左、`end` 插槽靠右，设计稿 `#requests`、`#blocks`）。单元格工具类（`kit.css`）：`.fui-table-fixed`（`table-layout:fixed`，单元格超长省略；列宽写在 `TableHead` 的宽度类上，窄屏隐藏列连同表头一起隐藏）、`.fui-table-num`（等宽数字）、`.fui-table-mono`、`.fui-table-strong`（700）、`.fui-table-end`（右对齐）、`.fui-table-ops`（行操作 flex 靠右、间距 4px）、`.fui-table-sub`（辅助值） |
| `FloatingSaveBar`（`save-bar`） | `count: number`，`hint?`，`cleanLabel?`（默认「已同步」）；`actions` 插槽 | 吸底；`count > 0` 显示「N 项待保存」并 `data-dirty=true` |
| `ModalDialog`（`modal`） | `title`，`description?`，`width?`（默认 820），`placement?: 'center' \| 'side'`；`v-model:open`；`media`、`title-extra`、`description`、`nav`、默认、`footer` 插槽；其余属性透传到弹窗面板 | 头部、`nav` 页签带（`.fui-modal-nav`，内边距 0 / 24 / 18，放 `Segmented`）与通栏浅灰底栏固定，只有内容区（`.fui-modal-body`）滚动；`title-extra` 在 `DialogTitle` 内，窄屏整组换行（多个徽标请包一层）；最大高 `min(840px, 100dvh − 32px)`。`placement=side` 为贴右抽屉：上下右各留 14px、高 `100dvh − 28px`、宽 `min(width, 100vw − 28px)`，定位用工具类覆盖 `DialogContent` 的居中定位（utilities 层压过组件层），高度由 `kit.css` 末尾未分层的 `[data-slot=dialog-content].fui-modal[data-placement=side]` 设置；`description` 插槽用于带按钮的说明（如完整请求 ID 与复制）。`style.css` 的全局 `[data-slot=dialog-content] { max-height; overflow-y: auto }` 未分层，`kit.css` 末尾用未分层的 `[data-slot=dialog-content].fui-modal` 覆盖，层内规则做不到 |
| `NoticeStrip`（`notice-strip`） | `tone?: 'success' \| 'warning' \| 'danger' \| 'info' \| 'neutral'`（默认 neutral）；默认插槽（图标 + 文字）、`end` 插槽（靠右徽标） | 设计稿 `.strip`：单行高 36px（9px 上下内边距 + 18px 行高），长文本换行增高。类名 `.fui-strip`——`.fui-notice` 已被通知浮层占用；原生模板可直接用该类 |

既有组件只做增量扩展：`Button` 新增 variant `soft`、`destructive-ghost`（`outline`/`secondary` 为次要填充、`ghost` 为文字、`destructive` 为危险浅底）；`Badge` 新增 variant `success/warning/info/cc/agy` 与 `dot` prop。表格单元格内「主值下一行」的辅助值用 `fui-table-sub`，字段说明用 `fui-field-help`。

主题运行时（`@/theme`）：`createTheme(seed, scheme: ThemeScheme = 'light'): ThemeVars`（两种深浅输出键集合相同）、`parseThemeSeed(value): ThemeSeed | null`、`isValidSeedNumber(value, key)`、`readStoredTheme()`、`writeStoredTheme(seed | null): boolean`、`applyTheme(element, vars)`、`initTheme()`，以及 `DEFAULT_THEME_SEED`、`THEME_PRESETS`、`THEME_SEED_LIMITS`。主题设置页的编辑器纯函数（`theme/editor.ts`）：`THEME_SEED_KEYS`（12 个可编辑字段，界面与计数顺序）、`changedSeedKeys(draft, saved): ThemeSeedKey[]`、`normalizeHexInput(text): string | null`（大小写 `#rgb` / `#rrggbb` → 6 位小写）、`parseSeedNumber(key, input): number | null`（空串、非数、越界、步长不齐为 null，不钳制）、`presetIdOf(primary): ThemePresetId | null`。主题模式（`theme/runtime.ts`）：`ThemeMode = 'system' | 'light' | 'dark'`、`ThemeScheme = 'light' | 'dark'`、`THEME_MODE_STORAGE_KEY`（`'flower2api.theme-mode'`）、`readThemeMode(storage?): ThemeMode`（缺失、非法、抛错均为 `system`）、`writeThemeMode(mode, storage?): boolean`（`system` 删除键）、`resolveScheme(mode, prefersDark): ThemeScheme`、`setThemeMode(mode): boolean`（保存并应用，失败仍按本次选择显示）、`applyThemeMode(mode)`（只应用不保存）、`currentThemeMode()`、`currentScheme()`（读文档根 `data-ui-scheme`）、`onThemeModeChange(listener)`。组合式 `useThemeMode()`（`composables/useThemeMode.ts`）返回只读 `mode`、`scheme` 与 `setMode(mode): boolean`（写入失败时提示 warning）；`scheme` 以文档根 `data-ui-scheme` 为准（MutationObserver），主题画板由父页面改写 iframe 根时同样同步。

`ChoiceOption = { value: string; label: string; disabled?: boolean }`。同一菜单的 `value` 必须唯一。空字符串是合法的业务选项值；`undefined` 表示尚未选择。

`NumberInput` / `ChoiceSelect` 的 `label-extra` 插槽（如「已修改」徽标）渲染在 `<label>` 元素之后的 `.fui-label-row` 内（flex，间距 3px，最小高 22px，徽标出现不跳动），不进入控件的无障碍名称；未传插槽时结构不变。`NumberInput` 的 `name`、`required`、`aria-describedby` 等原生属性透传到内部输入框。`SearchInput` 同样向内部输入框透传原生属性。调用方负责业务字段规整与提交，不在控件内部请求 API。

原生/静态稿当前复用入口：`renderNumberControl()`、`renderChoiceSelect(name, label, options, value, compact=false, searchable=false)`、`showUsageBubble()`、`renderDateTimeControl(name, label, value)`、`refreshDateControl(input)`。原生页面保持自身渲染和事件清理模式，不通过复制 Vue 的生命周期实现复用。

## 3. Contracts（分主题子规范）

- 视觉 Token、控件行为、日期筛选与宽屏指针：[ui-tokens-and-controls.md](./ui-tokens-and-controls.md)
- 请求列表诊断、会话封禁与系统设置表单：[ui-records-settings-and-blocks.md](./ui-records-settings-and-blocks.md)
- 外壳、登录页、系统更新弹窗与主题设置页：[ui-shell-updates-and-theme.md](./ui-shell-updates-and-theme.md)
- 第二版原生页、预览状态与业务边界：[ui-native-pages.md](./ui-native-pages.md)
- 正式控制台与账号首批迁移：[ui-console-accounts-migration.md](./ui-console-accounts-migration.md)
- 正式组件细节、完整视口弹窗与公共分页工作区：[ui-components-and-modals.md](./ui-components-and-modals.md)
- 共享操作反馈、任务选线与工作区分区加载：[ui-workspace-and-feedback.md](./ui-workspace-and-feedback.md)
- 控制台 UI 必需测试验收矩阵：[ui-tests-required.md](./ui-tests-required.md)

## 4. Validation & Error Matrix

| 条件 | 必须呈现/保留的行为 |
| --- | --- |
| 数字清空、越界或步长非法 | 保留用户输入和原生校验；不自动变为0 |
| 数字达到min/max，或disabled/readonly | 对应步进按钮禁用 |
| 单选值为 `''` | 正确显示对应选项，FormData仍为 `''` |
| 未提供选项/缺失历史值/禁用选项 | 空态、不可用提示、禁止选中；不猜测值 |
| 下拉或气泡位于原生dialog | portal指向父dialog；Esc只关闭当前层 |
| 390px窄屏、菜单贴近下边缘 | 菜单碰撞避让并限高；主页面无横向溢出 |
| 搜索聚焦 | 外框轻量高亮，内部无重复紫色矩形 |
| 输入法Enter确认 | 仅确认输入，不触发搜索 |
| 单行统计超宽 | 省略显示，预计费用仍在数据中且完整内容可访问 |
| 账号排队数在 0、1、8 间切换 | 卡片宽高及相邻位置稳定；排队入口可打开调度详情 |
| 识别失败/取消编辑 | 业务草稿或原配置保持，不提交请求 |
| 模式键缺失、非 `light`/`dark`、读取抛错 | 按跟随系统；首帧脚本与 `readThemeMode` 同一规则 |
| 模式键写入失败（侧栏切换） | 界面仍切到所选深浅，warning 提示「当前浏览器无法保存主题模式」，刷新后不保持 |
| 主题设置页保存：种子写入成功、模式写入失败 | 种子恢复为原值，提示失败，控制台与草稿不变 |
| 跟随系统时系统切换深浅 | 控制台、内嵌任务页、独立 `/runtime/` 无需刷新即切换；明确选择浅色 / 深色后不再跟随 |
| 主题画板 iframe 内系统切换深浅 | iframe 不自行跟随，只按父页面草稿解析出的深浅写入 |

## 5. Scenarios and Examples

常规使用：

```vue
<script setup lang="ts">
import { ref } from 'vue';
import { NumberInput, ChoiceSelect, InfoTooltip, SearchInput, DateTimeControl } from '@/components/ui/controls';

const concurrency = ref<number | string>(3);
const mode = ref('oauth');
const query = ref('');
</script>

<template>
  <NumberInput v-model="concurrency" label="并发上限" name="concurrency" :min="1" required />
  <ChoiceSelect v-model="mode" label="认证方式" name="auth_type"
    :options="[{ value: 'oauth', label: 'OAuth' }, { value: 'setup_token', label: 'Setup Token' }]" />
  <SearchInput v-model="query" label="搜索代理" placeholder="名称、出口 IP 或地区" />
  <InfoTooltip label="查看完整费用" title="费用口径">
    <template #trigger>折算 $4.85 · 预计 $15.16</template>
    预计费用按网关费用与官方已用比例估算。
  </InfoTooltip>
</template>
```

- 边界：订阅类型含 `{ value: '', label: '未设置' }` 时，使用原始空字符串完成编辑，不构造业务侧特殊哨兵值。
- 错误：`Number(modelValue)` 将清空变成0。正确：提交前明确校验空值，再按接口合同规整。
- 错误：搜索栏外框和内部input各画一层强焦点框。正确：统一由外框`:focus-within`承担焦点。
- 错误：直接复制静态稿的全局事件委托到Vue组件。正确：复用reka-ui处理菜单/气泡生命周期，并由Vue组件管理状态。
- 错误：在原生dialog中将浮层一律portal到body，再用超大z-index补救。正确：传入父dialog作为`portalTarget`，并验证Esc层级与焦点。
- 深色适配：
  - 错误：墨底区块（终端、代码预览）文字取 `--ui-color-text-4`。深色下 text-4 变暗，对深色墨底只有约 4.1，低于正文 4.5。正确：取 `--ui-color-ink-text` / `--ui-color-on-ink`，两种深浅不变。
  - 错误：开关滑块取 `--ui-color-surface`，深色下变成深色滑块。正确：取 `--ui-color-knob`。
  - 错误：为深色单独写 `[data-ui-scheme=dark] .xxx { … }` 覆盖，或在原生样式里加 `[data-theme]` 限定。正确：只引用语义 token，深色值只在 `ui-foundation.css` 的深色块与 `createTheme(seed, 'dark')` 里定义。
  - 错误：在主题设置页保存后 `applyTheme(root, createTheme(seed))`（丢了深浅，深色下写回浅色值）。正确：先写存储，再 `applyThemeMode(draftMode)` 按当前深浅整组重写。
  - 错误：在反重力概览保留旧 `.agy-gateway-windows` 纯滚动「网关用量」块、在「按模型查看」里渲染 `UsageWindowStats`，或在 `SchedulingDetails` 切换模型组时重拉会话列表并遮蔽反重力绑定会话表。正确：仅在双模型组 4 个窗口行内贴行复用带 `titlePrefix` 的 `UsageWindowStats`，并在 `SchedulingDetails` 中让模型组 `Segmented` 只切换分组 KPI/因子/原因、保持下方共享时间轴与绑定会话表稳定展示。

