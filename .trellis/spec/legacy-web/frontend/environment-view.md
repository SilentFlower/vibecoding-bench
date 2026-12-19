---
applies_to: [apps/legacy-web/environments.js, apps/legacy-web/environments.css]
triggers: [环境页, 内核弹窗, CRIU, native_preparation]
---

# 原生环境页与内核弹窗契约

## Scenario: 环境页与主后台视觉一致性及内核弹窗

### 1. Scope / Trigger

- 修改 `#environments`、`apps/legacy-web/environments.js`、`apps/legacy-web/environments.css` 或内核弹窗时适用。
- 本页保持零构建与原生 JS，通过 gateway 的统一会话嵌入；与任务与工程页一样只取第二版 token（见 Styling Patterns）。

### 2. Signatures

- `renderEnvironments(): Promise<void>` 读取 `/api/environments`；`paintEnvironments(): void` 仅重绘列表。
- `openNativeKernelDialog(button): Promise<void>`、`submitNativeKernel(event): Promise<void>`、`closeNativeKernelDialog(force=false): boolean` 管理内核表单；`leaveEnvironments(): void` 收口页面资源。
- `checkKernelUpdates(button): Promise<void>`只读发现发行版本；`applyEnvironmentCriu(button): Promise<void>`读取CAS后显式应用账号选择。
- 内核仍使用 `POST /api/environments/{environment_id}/native-kernel`，字段为 `operation`、`operation_id`、`release`、`expected_sha256`、`expected_revision`。服务端状态与准入以 [运行环境合同](../../orchestrator/backend/account-runtime-v3.md) 的单账号内核场景为准。
- `openRunWindowConfig(aid)` 在打开窗口时绑定共享表单，直接进入环境页也能操作原时段配置。

### 3. Contracts

- `:root.environment-page`（仅独立 `/runtime/` 文档的环境页签）与其余原生页一样只取第二版 token，按钮、输入、弹窗沿用「第二版通用部件」；页签专用样式不按新稿重排。环境页签只切换根上的 `environment-page` 类，深浅仍由 `data-ui-scheme` 决定，离开环境路由移除该类即回到原页面样式。
- `index.html` 按 `projects.js`、`environments.js`、`app.js` 装载。环境模块仅定义函数及常量，实际调用继续使用 `app.js` 的 API/state；资源修改同步静态版本参数。
- `state.environmentUI` 保存服务器 rows、搜索、筛选、展开集合、操作中集合、只读请求序号及定时器。搜索筛选只派生当前 rows，不发送写请求；详情按环境 ID 和区块恢复。
- 列表读取同时检查 `viewGeneration` 与请求序号，旧页面或旧请求结果不得覆盖新视图。工具栏与弹窗位于列表重绘区外，输入、光标和焦点不被进度刷新重置。
- 内核状态只读 `native_kernel`。null 显示当前未提供管理，未知状态保留可见提示并禁用普通动作；候选缺失或与当前摘要一致时禁用激活，CLI 忙碌与本地操作中时阻止重复提交，待对账仅提供对应恢复入口。
- 原生准备区只读 `native_preparation`，与历史内核预热回执分开展示；字段投影见[原生 sender 合同](../../orchestrator/backend/v3-native-sender-pool.md#scenario-v3-原生-sender-共享映像池与资源预算)。显示当前状态、空闲/物理进程数、PID、检查时间和白名单原因，缺证据显示未知。存在原生准备摘要时每20秒串行刷新，操作中的2秒轮询优先；复用原请求序号、页面归属及离页清理。
- 检查更新只读调用版本发现接口，kernelReleases/checkingReleases按环境保存；显示新版、缓存陈旧及不可用。选择版本打开prepare窗口并异步填充select，标签为 `v0.1.0-beta.[1-9][0-9]{0,8}`；只允许提交本次发现选项，加载或空列表时禁用提交。激活和回滚确认显示账号、当前版本与目标版本。打开窗口时冻结revision、release和摘要；列表刷新不得替换上下文。写入只由用户提交触发，每次独立操作ID，失败或冲突不自动重放。
- CRIU区独立显示账号期望、实际应用、模板与最近扩容来源，原因只读服务器安全枚举；旧遥测显示待核对，额度不足展示普通启动及所需MiB。按钮开启/关闭或应用历史选择，先GET冻结generation/revision，再经明确确认POST严格布尔值。pending覆盖读取与提交，响应按视图代次归属；维护、CLI忙碌、平台关闭开启目标时禁用相应动作，GET列表保持零业务写入。
- 进度轮询为操作期间每两秒的串行 GET。离页清理定时器并使窗口归属失效；已经发出的服务端操作仍由原所有者收口，迟到回包不重开窗口。普通提交中关窗保持等待，导航强制关闭只使本地回调失效。
- 关闭按钮、遮罩与 Esc 统一走 `closeModal` 及内核窗口收口。窗口提供可见焦点与 Tab 边界；取消尚未提交的表单保持零写入。原运行窗口、实测、交接与维护入口继续沿用现有接口和服务器许可。

### 4. Validation & Error Matrix

| 条件 | 页面行为 |
| --- | --- |
| 列表读取失败 | 展示错误；已有快照时明确为上次读取结果 |
| 服务器返回未知环境状态 | 显示原状态并可筛选，不静默解释为就绪 |
| 内核字段缺失、候选缺失或 CLI 忙碌 | 显示缺口或忙碌，禁用相应动作 |
| 409 或内核操作失败 | 原窗口显示错误，要求关闭并刷新后重新操作 |
| 重复点击、轮询或取消 | 不增加非预期写入；取消不提交操作 |
| 切页及乱序 HTTP 回包 | 清理旧定时器/窗口，丢弃过期页面或列表结果 |
| 原生准备失败、过期或准备中 | 展示相应状态与最近检查，刷新保持只读 |
| 发行发现失败或旧恢复遥测 | 显示陈旧/不可用或待核对，保留当前服务端状态 |

### 5. Scenarios and Examples

- 正常：环境页准备候选 → 激活确认 → 读取实际当前版本 → 回滚确认；完整摘要与预热回执在详情展示。
- 边界：390px 展开长 ID、完整摘要与物理实测，页面保持可读；保留未采集和未限制的不同口径。
- 错误用法：每两秒重建整个 view 并重填确认窗口的新 revision。正确方式：只更新列表，确认请求保持用户打开窗口时看到的版本。
- 错误用法：用全局圆角和色板覆盖其它页面。正确方式：环境路由设置作用域，离页恢复原主题偏好。
- 正常：原生环境显示暖进程 PID 与检查时间；错误用法：把内核历史准备成功显示为实时就绪。正确方式：读取独立 `native_preparation` 摘要。
- 正常：检查更新、选择版本、准备后显式激活；CRIU按模板实际状态显示。错误用法：将镜像能力标签视为加速已生效。正确方式：读取criu.applied及同代模板摘要。

### 6. Tests Required

- `node --check apps/legacy-web/app.js`、`node --check apps/legacy-web/environments.js`、`node --check apps/legacy-web/projects.js`。
- 在已有 Playwright 和 `apps/web/dist` 的本地环境运行 `python3 deploy/flower2api/verify_environment_ui.py --output .deploy/environment-ui-verification`。缺少 gateway 静态产物时先执行 `npm --prefix apps/web run build`。
- 合成浏览器须覆盖实际gateway导航、原生路由及独立兼容入口、1280/720/390px 及原明暗偏好、真实按钮操作、版本冲突、提交去重、取消、轮询编辑、乱序回包、切页清理、长字段、空列表、错误文本转义及原运行窗口/物理实测入口。
- 断言进入页面没有业务写入，主动操作 payload 保持既有合同，所有请求使用合成接口；实际账号、OAuth 与模型调用不作为本地 UI 验收前提。
- 合成浏览器追加检查更新只读、新版与陈旧缓存、select选项白名单及取消、CRIU开关CAS/旧遥测/内存降级；加载和离页回执保持现有页面与弹窗归属。
- 准备状态回归覆盖 ready/preparing/failed/过期、390px、定时刷新归属及零写入；请求诊断合成场景同时核验实际暖命中、PID、重叠计时与历史未观测。

