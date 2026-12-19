# Component Guidelines

> 本项目"组件"的写法 —— 无框架版。

---

## Overview

**本目录保留无框架控制器源码**，通过ES模块供Vue任务路由和独立兼容入口复用。这里的"组件"是指**逻辑上独立的 UI 块**,有以下几种表现:

1. **视图组件**(整页) → `<template id="tpl-<tab>">` + `render<Tab>()` 函数对
2. **弹窗组件**(modal) → `<div class="modal hidden" id="<feature>-modal">` + 一组 open/close 函数
3. **行 / 卡片组件**(列表元素) → render 函数里的模板字符串
4. **状态徽章 / 按钮**(原子) → 直接写 class,无函数封装

整体哲学:**HTML 写结构、CSS 写样式、JS 写数据 → DOM 注入**。首屏和一次性片段使用模板注入。环境卡片、详情、工程计时和记录等实时区域通过 `patchRuntimeContent` 增量更新，保留节点身份、滚动与焦点。`data-runtime-preserve` 标识独立编辑或组件宿主，轮询不得拆卸宿主及内部表单。

---

## Component Structure

### 视图组件(整页 tab)

**模板部分**(`index.html`):

```html
<template id="tpl-tasks">
  <section class="view">
    <header class="view-head">
      <div>
        <h2 class="view-title"><span class="bracket">▌</span>tasks <span class="muted">// dispatched</span></h2>
        <p class="hint">点 <code>▶ run</code> 按 <code>repeat_n</code> 提交多次运行,每账号同时最多 2 个。</p>
      </div>
    </header>
    <div class="table-frame">
      <table class="data">
        <thead><tr>
          <th>id</th><th>no</th><th>title</th><th>account</th>
          <th class="right">repeat</th><th class="right">timeout</th><th>op</th>
        </tr></thead>
        <tbody id="tasks-body"></tbody>
      </table>
    </div>
  </section>
</template>
```

**逻辑部分**(`app.js`):

```js
async function renderTasks() {
  try {
    state.tasks = await API('/tasks');
    state.accounts = await API('/accounts');
  } catch (e) { return alert('加载任务失败: ' + e.message); }

  const accMap = Object.fromEntries(state.accounts.map(a => [a.id, a.name]));
  const body = $('#tasks-body');
  body.innerHTML = state.tasks.map(t => `
    <tr>
      <td>${t.id}</td>
      <td>#${t.topic_no}</td>
      <td>${escapeHTML(t.title)}</td>
      <td>${escapeHTML(accMap[t.account_id] || `acc#${t.account_id}`)}</td>
      ...
    </tr>
  `).join('') || '<tr><td colspan="7" class="muted" ...>暂无任务...</td></tr>';

  body.onclick = async (e) => { ... };
}
```

**视图组件的标准结构**(每个 `render<Tab>()` 都必须有):
1. 拉数据(放进 `state.<feature>`)→ 失败 `alert + return`
2. 计算派生数据(查表、过滤)
3. 拼 HTML(`array.map(...).join('') || '空状态 HTML'`)
4. `innerHTML = ...` 覆写
5. 绑事件(`element.onclick = ...`,**单 handler 覆盖式**,避免重复 render 时叠加)

> `navigate()` 已经把 `<template>` clone 进 `#view`,**所以 render 函数永远能拿到 `#tasks-body` 这种元素**,不要自己再 clone template。

### 弹窗组件(modal)

模板写在 `index.html` 末尾,默认带 `.hidden`:

```html
<div class="modal hidden" id="task-modal">
  <div class="modal-card modal-card-sm">
    <div class="modal-frame" aria-hidden="true">
      <span class="frame-tl">┌</span><span class="frame-tr">┐</span>
      <span class="frame-bl">└</span><span class="frame-br">┘</span>
    </div>
    <div class="modal-titlebar">
      <span class="modal-titlebar-name">task / new <span class="muted" id="task-modal-title"></span></span>
      <button class="modal-close" data-close="#task-modal" aria-label="close">×</button>
    </div>
    <form id="task-form" class="form">...</form>
  </div>
</div>
```

打开 / 关闭通过 helper:`openModal('#task-modal')` / `closeModal('#task-modal')`,内部只是 toggle `.hidden`。

**关闭路径必须收口**(看 `endAccLogin`):
- 关 modal 之前要释放它持有的资源(WebSocket、xterm、resize listener、后端 session)
- 多入口关(close 按钮 / 点遮罩 / Esc / commit 成功后)都走同一个收口函数

模板里 `data-close="#xxx"` 让全局点击委托 handler(`document.addEventListener('click', ...)`)统一关弹窗,**不要自己再绑独立 close handler**。

### 行 / 卡片组件

列表项**不抽函数**,直接在 render 里写模板字符串。当模板字符串超过 ~15 行或被多处复用时再抽:

```js
// 抽函数时的命名:render<Item>(it) 返回 HTML 字符串
function renderTopicCard(t) {
  return `
    <div class="topic-card" data-no="${t.no}">
      <div class="topic-no">#${t.no}</div>
      ...
    </div>
  `;
}
```

---

## Props Conventions

无组件框架 → 无 props 概念。**等价物**:

| 场景 | 怎么传 |
|------|--------|
| render 函数依赖外部数据 | 全部从 `state.*` 读,**不要新增函数参数**(每个 render 入口应当能被 `navigate()` 零参调用) |
| modal 需要知道"展开哪一项" | 通过 open 函数参数传:`openTaskModal(topicNo)` / `openRunDetail(rid)` |
| 列表项 → 行内按钮回调 | 用 `data-<action>="<id>"`,在 `body.onclick` 事件委托里 `e.target.dataset.<action>` 取出 |

**禁止**:
- 用 `window.<something> = ...` 在组件间传数据,统一走 `state`
- 把"配置"硬编码进 HTML(如颜色、阈值),应在 CSS variable / JS 常量里

---

## Styling Patterns

**不写 inline `style="..."` 属性**（极少例外：`tlab` 系列空状态行，日后抽成 class `.empty-row`）。样式按职责分布在 `runtimeModule.ts` 列出的 legacy CSS 中：

- `style.css`：reset、基础排版，以及末尾的「第二版通用部件」——按钮、输入、选择、数字、时间、搜索、弹窗外壳、徽标、表格、行内代码、提示条的权威定义。
- `work-design.css`：任务工作区各页签与深层弹窗；末尾的「第二版任务工作区」是页头、页签托盘、区块头、任务账号卡、面板与空态的权威定义。
- `environments.css`、`environment-design.css`：只服务独立 `/runtime/` 文档的环境页签（Vue 内该页签跳转到 `/environments`）。

### 主题 / 状态全部通过 token

不要在 JS 里改颜色。状态变化通过**改 class 或 `data-*`**：

```js
// ✓ 正确
elem.classList.add('pill-running');     // CSS 里 .pill-running 取 --ui-color-info-bg / -text
strip.dataset.tone = 'danger';          // .work-strip[data-tone=danger] 取 --ui-color-danger-*

// ✗ 错误
elem.style.color = '#5fd7d7';
```

- 原生 CSS 只引用第二版 token：`--ui-color-*`、`--ui-font-size-*`、`--ui-control-sm/md/lg`、`--ui-radius-*`、`--ui-shadow-*`、`--ui-space-unit`、`--ui-font-family(-mono)`。默认值在 `ui-foundation.css`。
  - Vue 内嵌任务页会继承用户在当前浏览器保存的主题；独立 `/runtime/` 文档只取默认值。
  - 不再定义旧变量（`--ink`、`--line`、`--muted`、`--border`、`--amber`、`--running` 等）。它们挂在原生作用域根上会被内嵌的 Vue 组件继承，`--border` / `--muted` 还与 shadcn 同名而语义不同。`theme.test.mjs` 断言原生 CSS 中不出现旧变量定义。
  - 颜色字面量与圆角字面量由 `theme.test.mjs` 静态校验；设计稿未给的悬停色用 `color-mix()` 由 token 混合。
- 任务工作区及独立兼容入口跟随主题模式：深浅由文档根 `data-ui-scheme` 与 `ui-foundation.css` 的深色块决定，原生样式不写 `[data-theme]` 限定、宿主不写 `data-theme`；独立 `/runtime/` 文档由 `index.html` 首帧脚本读 `flower2api.theme-mode` 写深浅并在跟随系统时订阅系统偏好，只用默认配色。终端与源码两种深浅都保留墨色阅读表面，容器取 `--ui-color-ink`，文字取 `--ui-color-ink-text`（不要用 `text-4`，深色下会变暗）；xterm 配色由 `terminalTheme(host)` 从 `--ui-color-term-*` 读取、背景透明。开关滑块取 `--ui-color-knob`。
- `!important` 只用于以下例外，新规则靠选择器特异性取胜：`.xterm-host .xterm-viewport` 透明底（覆盖 xterm 行内底色）、`.hidden` 与全局 `[hidden]`、`prefers-reduced-motion` 全局重置（一份）、原始 `select.native-choice-source` / `input.native-time-source` 的视觉隐藏。布局和加载合同见[控制台工作区规范](../../web/frontend/ui-workspace-and-feedback.md#scenario-工作区分区加载与阅读布局)。
- 原生规则不分层，会压过组件库的 `@layer components`：
  - 元素级规则（`input`、`select`、`textarea`、`button`）必须排除组件库控件：`:not([class*='fui-'], [class*='fui-'] *)`。
  - 不为挂进原生宿主的 Vue 控件（`ProxyPicker`、`Pagination`、`InfoTooltip`、`CaptureWorkspace`）写原生覆盖，它们的外观只由组件库定义。
- `apps/legacy-web/approved-icons.svg` 与 `apps/web/src/assets/approved-icons.svg` 逐字节一致（`theme.test.mjs` 断言），图标路径取 `doc/design/console-v2/icons.js`；新增或改名符号两份同时改。改动原生 CSS / JS 或共享文件时，同步 `index.html` 中的 `?v=` 静态版本参数。

### class 命名与组件库对应

原生类名保留不变（JS 字符串与验证脚本依赖它们），外观与组件库同名部件取同一组 token 和尺寸，由 `verify_native_pages_design.py` 在同一页上比对计算样式：

| 类型 | 原生类名 | 对应组件库部件 |
|------|------|------|
| 按钮 | `.btn / .btn-primary / .btn-danger / .btn-sm`；表格行内、选择列表里为文字按钮 | `.fui-button / -default / -destructive / -sm / -link` |
| 表单 | `.form / label.field > .lbl / .row / .row-end / .hint.inline`；文本输入、`select`、`textarea` | `.fui-field / .fui-label / .fui-input / .fui-textarea` |
| 增强控件 | `.native-choice-trigger / .native-number / .native-time-trigger / .work-search` | `.fui-choice / .fui-number / .fui-date-trigger / .fui-search` |
| 模块页签 | `nav.work-navigation > a(.active)`，计数 `.work-tab-count` | `.fui-segmented / .fui-segmented-item / .fui-segmented-count` |
| 状态徽章 | `.pill / .pill-<status>`、`.work-badge(.good / .warning)` | `.fui-badge`（带圆点） |
| 提示条 | `p.work-strip[data-tone]` | `.fui-strip[data-tone]` |
| 表格 | `table.data / .work-table / .right` | `.fui-table` |
| 卡片 | `.work-panel / .work-account`，底部 `footer .btn` | `.fui-card / .fui-entity-card / .fui-entity-action` |
| modal | `.modal / .modal-card / .modal-card-sm / .modal-card-md / .modal-titlebar(-name) / .modal-close` | `.fui-dialog / .fui-dialog-title / .fui-dialog-close` |
| 详情面板 | `.detail-section / .stats-grid / .stat-box / .stat-label / .stat-value / .file-tree` | — |
| 辅助 | `.muted / .hidden / [hidden]` | 弱化文字 / 隐藏元素（`[hidden]` 对整份文档生效） |

终端实验室皮肤（直角 reset、扫描线、角框 `┌┐└┘`、`*-glow` 阴影、`.bracket` 等饰物）已随第二版移除，新组件按上表取组件库规格，不再使用。

---

## Accessibility

P1 阶段做到的:

- 所有 `<button>` 用真 `<button type="button">` 或 `type="submit">`,**不用 `<div onclick>` 模拟**
- 关键交互按钮带 `aria-label`(`#modal-close / #acc-modal-close`)
- 装饰元素带 `aria-hidden="true"`(`.hintbar`、`svg.runtime-icon`)
- 表单 `<input>` 都有外层 `<label>`(`<label><span class="lbl">$ name</span><input .../></label>`)
- Esc 关 modal(`bindShortcuts` 里实现)
- 焦点不被偷:输入框聚焦时,数字快捷键 `1-4` 不切 tab(`if (inField) return;`)

**未做 / 待补**:
- 没有 focus trap(modal 打开后 Tab 仍可跳出 modal)
- 没有 `aria-live` 区域宣告 SSE 状态变化
- 没有跳过导航的 skip link
- 色对比度仅按视觉调,未跑 WCAG 工具

新增组件时优先用语义元素(`<section>` / `<header>` / `<table>` / `<nav>`),不要全用 `<div>`。

---

## Common Mistakes

| 反模式 | 为什么不要 | 怎么改 |
|--------|------------|--------|
| `body.innerHTML += '<tr>...'` | 每次拼接重建整个 tbody,丢失事件;且和 `.map().join('')` 思路冲突 | 一次性 `innerHTML = state.<list>.map(...).join('')` |
| 把用户输入直接拼进模板字符串 | XSS(account name / prompt / title 全可被攻击) | **永远** `escapeHTML(value)` 包一层 |
| 模板里嵌入复杂逻辑(三元嵌套 + JSON.stringify 嵌套) | 不可读 | 把分支抽成函数 / 局部常量,再拼字符串 |
| 用 `addEventListener('click', ...)` 在每次 render 重复绑 | 会叠加 handler,触发 N 倍 | 用 `element.onclick = ...` 覆盖式赋值;或事件委托到一次绑定的父元素 |
| 用 `data-toggle="modal"` 之类 Bootstrap 风格属性 | 没引 Bootstrap,只会让人困惑 | 显式 `openModal('#xxx')` / `closeModal('#xxx')` |
| 在 render 函数里 `await fetch` 但忘了 `try/catch` | 失败时 UI 半截白屏,没有提示 | render 函数顶部 `try { ... } catch (e) { return alert('xxx: ' + e.message); }` |
| 用全局 `setTimeout` 轮询替代 SSE | 浪费请求 + 状态可能错过 | runs 必须用 `/api/runs/stream`(SSE),前端 `EventSource` |
| modal 关闭时不清异步资源(WebSocket、setInterval、EventSource) | 资源泄漏,关一次累积一份 | 关闭路径走收口函数,显式 `ws.close()` / `clearInterval(...)` |
| 给一个 modal 写多个独立 close handler | 出新入口忘了一处就泄漏 | 全局点击委托 + 收口函数 |
| 触发删除 / 危险动作不二次确认 | 误删账号 | 用 `confirm('删除账号 #' + id + '?')`,看 `renderAccounts` 的范式 |

> 环境页视觉一致性、内核准备/激活/回滚与 CRIU 弹窗契约已拆至 [原生环境页与内核弹窗契约](./environment-view.md)。

## 定稿工作区复用补充

- `environment-workspace` 内资源与时段使用原CPU/运行时段表单，保留唯一DOM节点、冻结版本、取消及提交中的关闭限制。摘要轮询先临时移出表单，刷新摘要后归还；切换分区保留输入和焦点。CPU冲突保留取消入口，重新编辑必须重读实际CAS。
- 工程研究保留报告、路线和工程目标三个阅读区，实际文本先转义。交付详情使用实际候选下拉、候选文件、验收报告及冻结代码预览；候选和文件切换分别检查当前账号、空间、窗口代次与选择代次。读取失败在当前窗口展示。
- 抓包宿主分为原生状态节点 `#work-capture-status` 和 Vue 专属节点 `#work-capture-view`。原生刷新通过宿主公开payload更新共享组件，保持组件DOM、页签和文件草稿。关闭/切页使旧读取与浮层失效。
- 原生模态窗口采用异步组件确认与站内通知；危险操作保留原状态许可、CAS和服务器请求。Tab在当前最上层循环；Esc、遮罩、关闭按钮统一走原收口函数。

## Vue原生宿主复用

任务入口已由`TasksWorkspace.vue`直接挂载；原控制器通过Vite构建插件编译为ES模块，单份源码继续服务独立`/runtime/`地址。禁止在模块直接注册未经作用域登记的全局定时器/监听/长连接；公共控件宿主`data-vue-managed`不归增强器或增量绘制修改。新增宿主事件定义于`runtimeScope.ts`，主路由和共享Vue窗口只通过受控事件桥通信。详情见web/frontend/ui-guidelines.md的原生工作区合同。
