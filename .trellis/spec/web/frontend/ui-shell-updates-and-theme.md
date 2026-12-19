---
applies_to: [apps/web/src/**]
triggers: [控制台外壳, 登录页, 系统更新弹窗, 主题设置页]
---

# 控制台外壳、系统更新弹窗与主题设置契约

### 外壳与登录页（第二版）

- **类名契约**：行为脚本与业务代码依赖以下类名与无障碍名称，改外壳时保留，只改样式：`.console-shell`（`.sidebar-collapsed`、`.console-native-tasks`）、`.console-sidebar`、`.console-brand-row`、`.brand-update`（有新版本时类名恰为 `brand-update has-update`）、`.navigation-item.is-active`、`.navigation-count`、`.navigation-running`、`.sidebar-exit`、`.desktop-sidebar-toggle`、`.sidebar-theme-toggle`（桌面侧栏与移动端抽屉工具区首位）、`.mobile-navigation-panel`、`.toolbar-page`、`#console-content`、`#admin-password`、`.settings-save-bar`；「flower2api 首页」「系统更新」「打开主导航」「收起侧边栏 / 展开侧边栏」「退出」「切换到深色 / 切换到浅色」（浅色显示 Moon、深色显示 Sun）「显示密码 / 隐藏密码」。
- **尺寸与断点**：侧栏宽 248px（761–1000px 为 224px，≥1920px 为 264px，≥2560px 为 280px），折叠 76px；≤760px 隐藏侧栏，显示应用栏（标志、页面标题、菜单按钮）与抽屉。内容区内边距 24 / 28 / 48px（按 `--ui-space-unit`），任务页（`.console-native-tasks`）为 0。
- **侧栏**：`position: fixed` 占满视口高；品牌行与底部管理员区不收缩，只有导航区 `overflow-y: auto`。品牌行只有标志方块是首页链接（名称与版本号同一行，不能嵌套链接）。标志沿用品牌合同（[console-pages-contract.md](./console-pages-contract.md)）的 `public/favicon.svg?v=flower2api-pink-04`，放在 `ink` 方块上，透明的花心与通道透出墨色；只有侧栏与登录品牌区的图片带 `alt="flower2api 标志"`，应用栏、抽屉等装饰位置为空 alt。版本号常态 `fill` 底、`text-2`；有新版本 `success-bg` / `success-text` 并带 `arrow-up-circle`；折叠后只显示图标。运行中徽标为 0 时用中性色（`data-idle=true`）。底部单独一组为「主题设置」（`Palette`）与「系统设置」。底部管理员区工具按钮依次为主题切换、折叠、退出（抽屉为主题切换、退出）；三个按钮时「本地管理控制台」宽 80.5px、可用 80px，`.sidebar-identity` 右外边距 -1px 伸进间距，工具按钮位置不变、半像素不触发省略号。
- **移动端抽屉**：继续用 `Dialog`（焦点圈定、Esc、路由切换关闭）。定位通过传入工具类覆盖 `DialogContent` 的居中定位，`console-shell.css` 末尾用未分层、更具体的 `[data-slot=dialog-content].mobile-navigation-panel` 铺满视口高——全局弹窗高度规则未分层，层内规则压不过它。不用 `!important`。
- **应用栏标题**：取 `Dashboard.vue` 的标题表，与各页页头一致（账号为「账号管理」）；新增路由时同步补表。
- **应用栏页面操作位**：`#console-toolbar-page-actions`（`display: contents`，位于 `.console-toolbar-actions` 内、菜单按钮之前，间距 6px）。页面用 `<Teleport defer to="#console-toolbar-page-actions">` 放 36px 图标按钮，类名 `.console-toolbar-action`（外观同菜单按钮，`aria-expanded=true` 时主色浅底）；外壳不感知业务。桌面应用栏隐藏，按钮随之不可见；嵌入模式（如 `workspace-account-id`）不放。目前只有账号页的「搜索账号」。
- **登录页**：两列（深墨品牌区 + 表单），品牌区纹理为内联 SVG（第一版 canvas 几何），表单控件为组件库大号控件 44px。登录行为、错误文案、凭据存储（`localStorage['claude-code-gateway_auth']`，退出清除）不变。品牌区不显示版本号：版本接口需登录后访问。≤760px 隐藏品牌区，表单上方显示标志与名称。

### 系统更新弹窗

- 下载区复用控制台 6px 圆角轨道、主题主色、等宽计数与实时速率（`bytes_per_second`）。可靠总量显示已下载容量、总容量、百分比与速率；总量未知显示已下载容量与「总大小待获取」。「已完成 n / m 步」按安装步骤计算。概览发布说明经无 `v-html` 的 `src/lib/releaseNotesMarkdown.ts` 安全渲染，初始加载使用局部骨架屏避免布局跳动；进度区提供自动滚底实时终端日志卡 `[data-update-terminal]` 与节点策略徽标 `.su-node-strategy`（`GHCR 增量` / `SSH 导出`）。

- **共享状态、入口与路由**：`src/composables/useSystemUpdate.ts`（`createSharedComposable`）统一持有更新状态、SSE 实时流与重启换代监控。`SystemUpdateDialog.vue`（基于 `ModalDialog`，宽 768，面板类名 `.system-update-dialog`，切换与自动重载锁定期置 `locked=true` 禁用 Esc/遮罩关闭）由 `Dashboard.vue` 在 `updatesOpen` 为真时挂载。关闭弹窗后若仍有后台下载、节点预取或账号滚动则继续跟踪并在侧栏 `.brand-update`（保留 `brand-update has-update` 与 `data-update-state`）展示紧凑进度；后台活动自然收口后主动 `disconnectEvents()` 释放连接。`router.ts` 的 `updates` 子路由渲染 `Accounts.vue` 作背景，关闭时回到 `accounts`。
- **实时流、降级与重启安全重载**：前端优先连接 `/runtime/api/system-updates/events`；收到新的 `X-V3-Event-Stream-Id` 时清空旧游标与缓存，若本次请求携带旧非零游标则立刻取消当前流并以 0 游标重连补齐重启后前序事件；旧宿主返回 404/非 SSE 时静默降级轮询并由状态变化合成终端日志。等待切换恢复接单期间每秒轮询 `systemUpdateStatus` 与 `/version`（读取 `X-V3-Instance-Id`）；自动刷新页面（`[data-update-autoreload]`）**严格**要求同时满足冻结 `operation_id` 匹配 + `phase === 'succeeded'` + `!busy` + `current_release === targetRelease` + `X-V3-Instance-Id !== previousInstanceId`，遇到 `restored`/`failed`/`cancelled`/`reconcile` 立即解除锁定停留在结果页绝不误刷新。版本目录独立读取不阻塞状态渲染。
- **视图**：`[data-update-view=overview|progress|history|maintenance|details]`；未接入或更新服务不可用时为 `uninstalled`，始终显示「当前版本：x」。主视图规则：没有操作记录→概览；`busy`、`reconcile`、`succeeded_cleanup_pending`，或本次弹窗内观察到该操作在维护中（`followed`）→进度；其余已结束操作在概览显示一行「上次操作 · 阶段 · 版本 · 时间」，「查看记录」进入进度。版本记录、维护详情、操作详情是带「返回」的二级视图（返回栈）。
- **写请求**：冻结合同同 [平台在线更新](../../platform/deploy/platform-online-update.md)。
  - **动作选择**（与主线 `SystemUpdates.vue` 同名同义）：`preparedFor(release)` 只认 `status.prepared_candidate` 的 `target_release` 与 `manifest_sha256` 都匹配的下载回执；`updateAction(release)` 在 `status.staged_updates` 为真且无匹配回执时为 `prepare`，否则为 `install`；`updateButton(release, legacy)` 依次为「先检查更新 / 待验证兼容 / 下载更新 / 立即重启（回执 `fast_transition`）/ 安装更新（非快速回执）/ legacy」。概览底栏与版本记录的按钮文字都取它（legacy 均为「安装更新」）。
  - **冻结**：`freeze()` 为匹配回执的 `install` 加 `prepared_operation_id`，并置 `Frozen.restart = fast_transition === true`。`prepare` 与 `restart` 不询问、不写入等待上限，请求体保持冻结时的 `drain_timeout_seconds = 60`；兼容安装取等待上限（1～120，默认 1），首次发送后锁定。成功提示：`prepare` 为「已开始下载更新」，其余「操作已登记」。网络不确定时重发同一冻结对象；409 显示「现场版本已经变化…」并禁用安装，不自动重放。
  - **概览**：底栏主按钮直接冻结并提交最新版本，「安装方式」区（`.su-plan[data-update-plan=prepare|restart|install]`）即确认：`prepare` 为「先在后台下载并校验」（平台继续接单，无等待上限）；`restart` 为「重启并切换版本」与 `RESTART_NOTICE`「重启会断开正在执行的推理。控制服务就绪后可重新请求。」（无等待上限）；`install` 保留「安装时暂停新接单」与 `NumberInput`「在途等待上限（分钟）」。状态标签在有匹配回执时为「待重启 / 已下载更新」。
  - **版本记录**：`installRelease(release)` 遇 `prepare` 直接提交（不开确认框），否则与回退、恢复一样先开 `ConfirmationDialog`。标题依次为「恢复本次操作 / 确认版本回退 / 重启并切换版本（restart）/ 确认安装更新」，正文 restart 为 `RESTART_NOTICE`、其余为「镜像准备期间继续接单。支持快速切换时，正在执行的推理会断开。」；restart 与恢复不显示等待上限，restart 的确认按钮为「立即重启」。
- **进度文案**：`phaseLabel` 在快速切换的 `draining` 显示「正在关闭推理连接」、非快速的 `prepared` 显示「已下载更新」，`UPDATE_PHASE_LABELS.prepared` 为「待重启」；状态标签、步骤行、结局提示与「上次操作」共用。维护中的状态标签：`preparing` 为「正在后台准备」（info），`cleaning` 且已有 `admission_reopened_at` 为「平台已恢复接单」（success），其余「更新中」。维护提示 `[data-update-maintenance]` 在维护中或已有 `admission_reopened_at` 时显示主线 `maintenanceMessage` 的五种文案（后台准备 / 下载完成 / 平台已恢复接单 / 等待在途或关闭旧推理连接 / 切换或验收）。
- **远程节点**：`cluster_nodes.phase === 'background'` 时节点列表换成一行 `[data-update-nodes=background]`：「远程节点将在中央切换后独立更新」（恢复接单后为「远程节点独立更新」）加 `router-link` 到 `nodes` 的「查看节点进度」。
- **账号后台更新**：`status.account_rollout.accounts` 非空时，概览与进度两个主视图末尾显示 `.su-rollout`（分区头「账号后台更新」与「<版本> 已生效」）。每行 `[data-rollout-state]`：名称、错误说明、`.su-pill` 状态（queued「待更新」/ updating「更新中」为 info，updated「已更新」success，stopped「保留启停状态」neutral，waiting「等待空闲」/ needs_check「待核对」warning）；`retryable !== false` 且为 waiting / needs_check 时显示「重试」，调用 `api.systemUpdateRetryAccount(operation_id, environment_id, revision)`，维护中或写入中禁用。有 queued / updating 时 2 秒轮询。
- **操作详情**：字段前按 `control_health.candidate|restore` 显示「新版本健康检查 / 恢复原版本健康检查」（`[data-update-health]`，`h5`），每个服务一行「网关|调度器 · 状态 · HTTP 码 · 秒数（两位小数）· 第 N 次」，缺项省略；字段表追加「暂停接单 / 恢复接单」时间。
- **步骤表**：`src/lib/updateSteps.ts` 的 `updateSteps(operation, { snapshot, migrate, busy })` 返回 `{ rows, done, total, outcome }`。规范顺序 `preparing → draining → [snapshotting → migrating] → switching → verifying → committing → cleaning`（`snapshot` 取 `status.migration_capability`，`migrate` 取目录中目标版本的 `migrations` 或记录中出现过 `migrating`）。结局阶段（succeeded、succeeded_cleanup_pending、failed、cancelled、restored、reconcile、prepared）不成行；带快照部署越过取消边界的第一次 `switching` 不成行，进行中仍显示「等待在途完成」；重复阶段只留最后一次；维护中补「待执行」；无 `steps` 的旧操作按当前阶段推出（时间显示「—」）。行内说明只取真实数据（阻塞数、快照、各库迁移状态）。行为 `[data-update-step][data-state=done|active|pending]`。
- **钩子**：摘要格 `[data-update-tile=current|latest|published|checked|target|operation|updated]`，版本卡 `[data-release-card]`、展开详情 `[data-release-details]`，以及上文的 `[data-update-plan]`、`[data-update-maintenance]`、`[data-update-nodes]`、`[data-rollout-state]`、`[data-update-health]`；关闭按钮名「关闭」。样式在 `src/system-update.css`（`@layer components`，类名前缀 `su-`，只取 token）。
- **示例**：带快照部署的记录 `preparing, draining, switching, snapshotting, migrating, switching, verifying` 已记录部分显示为 `preparing, draining, snapshotting, migrating, switching, verifying` 6 行（维护中再补 `committing, cleaning` 待执行），第一次 `switching` 并入真正的切换。错误用法：「立即重启」沿用兼容安装的等待上限或确认框里的期限输入（重启不等在途，期限无意义）；正确处理：`restart` 与 `prepare` 不询问期限，请求体保持冻结默认 60 秒，`verify_system_update_browser.py` 断言三条路径的请求体（`prepare` 无 `prepared_operation_id`、重启带下载操作 ID 且 60 秒、已下载的兼容安装带 ID 与所选期限）。错误用法：把 `steps` 原样逐条成行，越过取消边界的切换会显示成「切换平台服务」已完成、快照仍待执行；正确处理：一律经 `updateSteps` 推导。错误用法：自动化脚本 `goto('/updates')` 后直接点背景页导航（被模态挡住）；正确处理：先关闭弹窗，等地址回到 `/`。

### 主题设置页

- **入口**：`/theme`（`name: 'theme'`，`ThemeSettings.vue`）。网关 `router.rs` 的 SPA 列表与 `frontend_routes_support_direct_navigation_and_reload` 同步登记 `/theme`、`/theme/`；应用栏标题表 `theme: '主题设置'`。
- **草稿语义**：
  - `saved = readStoredTheme() ?? DEFAULT_THEME_SEED`；`draft` 是可编辑种子。只有通过 `normalizeHexInput` / `parseSeedNumber` 的值写进 `draft`；无效输入只记错误（`#theme-<键>-error`），画板不变，保存禁用。
  - 主题模式属于草稿：编辑面板顶部「主题模式」分段（`Segmented.theme-mode`，跟随系统 `Monitor` / 浅色 `Sun` / 深色 `Moon`，脚本用 `.theme-mode [role=radio][value=<模式>]` 定位）。`draftMode` 初值为 `useThemeMode().mode`；与已保存不同时带「已修改」与单项恢复，计入待应用数与离开保护。
  - 页头 `[data-theme-sync]` 显示「N 处修改待应用」（N = `changedSeedKeys(draft, saved).length` + 模式是否不同）；有无效输入时追加「M 项输入无效」（`data-invalid=true`，错误色）；都没有时为「已同步」。分类分段的 `count` 为该分类已修改或无效的字段数（同系统设置分类计数），无效输入藏在其它分类时也能定位。≤760px 时页头说明仅读屏可见，由 `.theme-mobile-state` 补一行可见状态。
  - 「已修改」与单项恢复（「恢复已保存的<字段>」）都相对已保存值；撤销草稿回到已保存的种子与模式；恢复默认把种子与模式（跟随系统）都只改草稿，仍需保存。
  - 保存：种子有改动时先 `writeStoredTheme(种子等于默认 ? null : draft)`，再在模式有改动时 `writeThemeMode(draftMode)`；任一失败提示失败、控制台不变，模式失败时把已写入的种子恢复为原值。都成功后 `applyThemeMode(draftMode)` 按新深浅整组重写文档根。
  - 在本页用侧栏切换：已保存模式更新；草稿模式原本与已保存一致时同步跟随，原本不同则保留为待应用修改。
  - 预设色块 `--theme-preset` 在深色下取 `createTheme({ ...默认, primary }, 'dark')` 的主色（同设计稿深色 `#theme`），浅色沿用种子色。
  - 预设只写主色，选中态由 `presetIdOf(draft.primary)` 反查（`[data-preset=<id>][aria-pressed]`）。
- **预览画板**（`theme/ThemePreview.vue`）：
  - 同源 `<iframe src="/?theme-preview=1">` 固定 1440×900。`ThemePreview` 的 `scheme` 属性由 `resolveScheme(draftMode, 系统偏好)` 得出（页面订阅系统偏好，草稿为跟随系统时画板随系统切换）。`load`、草稿或 `scheme` 变化时写 iframe 根的 `data-ui-scheme` 与 `createTheme(draft, scheme)`，覆盖它自己 `initTheme` 应用的保存值。
  - iframe 设 `inert`、`tabindex=-1`、`pointer-events: none`。画布负责缩放（10%–150%：按钮以中心为锚 ±10 个百分点，滚轮以指针为锚、每 100px ±10）、拖动平移与「适应画布」（`[data-theme-zoom]` 显示百分比）。
  - `Dashboard.vue` 读到 `route.query['theme-preview'] === '1'` 时以 `checkUpdates=false` 挂载，画板内不发 `POST /runtime/api/system-updates/check`，只读摘要照常读取。画板里的账号页同样不做进入列表的反重力额度自动刷新（`Accounts.vue` 读同一查询参数，不发 `POST /admin/accounts/:id/usage`）；`verify_theme_settings.py` 在首页第一页放可用反重力账号，断言子框架只有会话签发一个写请求。
- **离开保护**：`onBeforeRouteLeave` 在有改动或有无效输入时打开 `ConfirmationDialog`（「放弃未保存的主题修改？」/「放弃并离开」）；去往 `login` 直接放行，因为 `logout()` 已先撤销会话。有改动时登记 `beforeunload`。
- **主题范围**：任务与工程、运行环境随保存的主题与深浅变化（见「第二版原生页」）；独立 `/runtime/` 文档跟随所选模式但只用默认配色；终端配色只取 `term-*` token，不受用户种子影响。
- **示例**：
  - 错误用法：在当前文档里直接渲染 `Accounts.vue` 做预览，Teleport、固定定位和媒体查询都会逃出画板，外壳也按真实视口排版。正确处理：用 iframe 隔离。
  - 错误用法：`Number('')` 得 0 后写进草稿（圆角 0 合法，会悄悄改值）。正确处理：经 `parseSeedNumber`，空串为 null。
  - 错误用法：用 `fixture.checks` 判断画板是否检查更新（刷新后顶层外壳会合法地再检查一次）。正确处理：按 `request.frame.parent_frame` 归属记录子框架请求。

