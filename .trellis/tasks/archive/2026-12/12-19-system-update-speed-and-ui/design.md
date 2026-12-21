# 技术方案设计：系统更新提速与类 codex-proxy-rs 极简实时 UI 重构

> 已完成写前只读红队审查（`rt-mxud072v-914efb`）并逐条采纳全部 7 项 P1 与 1 项 P2 修订（砍除单节点内双角色并发及自定义快速快照校验器两处冗余，补齐后台预取持久交接、异步回收重试合并、网关 `Last-Event-ID` 透传、自动重载成功判定与兼容安装分支）。

## 1. 现有约束与真实锚点

### 1.1 生产实测基线（`us` 集群 `v1.62.0 → v1.63.0`，2026-12-19）
- `prepare` 总耗时 **184s**（`10:28:59 → 10:32:03`）：本机 GHCR 增量拉取 `control + account` 仅 **33s**；后续 **150s** 同步阻塞在向 `德国`（137s）和 `main`（150s）两台远程节点通过 SSH 隧道未压缩流式传输完整 `control`（1.58 GB，含 1.15 GB `project_library`）+ `account`（1.18 GB）= **2.76 GB/节点**，且期间前端停在 `正在校验` 150s 零反馈。
- `install` 停服窗口（`admission_blocked_at → admission_reopened_at`）：无迁移 **17s**（`draining 3s + snapshotting 6s + switching 1s + verifying 7s`；12-17 无迁移 35s、带 1 条迁移 61s）。
- `install` 尾拖（`admission_reopened_at → succeeded`）：**17s**（12-17 为 **45s**），原因是在恢复接单后仍同步持有 `active_operation` 执行 `_clean()`（`rotate_snapshots()` 对多组 872 MB 历史快照做完整 `verify_snapshot()`）。

### 1.2 涉及模块与真实符号
- **远程节点镜像预取与进度**：
  - `services/orchestrator/cluster_deployment.py`：`NodeDeployment.prefetch_images`、`_ensure_image`、`_pull_on_node`、`_pull_pinned_image`、`_pinned_image_reference`、`_export_image`、`_load_image`、`track_node_image_writes`
  - `services/orchestrator/system_update_prefetch.py`：`prefetch`、`main`、`PrefetchCancelled`
  - `deploy/flower2api/system_update_host.py`：`HostDeployment.prefetch_nodes`、`cancel_node_prefetch`、`_stop_controls`、`wait_controls`、`plan_tui_kernel`、`update_tui_kernel`、`cleanup_database_snapshots`
- **宿主更新状态机、异步清理与下载速率**：
  - `deploy/flower2api/system_updater.py`：`SystemUpdater._execute`、`_record`、`_clean`、`cleanup_idle_images`、`_image_protections`、`_public_operation`、`resume`、`UpdateHTTPHandler._dispatch`
  - `deploy/flower2api/system_update_download.py`：`pull_image`
  - `deploy/flower2api/install_system_updater.py`：`SOURCE_FILES`（变更文件均已在既有清单内）
- **编排桥接与网关流式代理**：
  - `services/orchestrator/system_update_connection.py`：`UnixUpdateConnection`
  - `services/orchestrator/system_updates.py`：`system_updates_router`（`/api/system-updates/version`、`/api/system-updates/status`、新增 `/api/system-updates/events`）
  - `services/gateway/src/service/runtime_bridge.rs`：`browser_path_allowed`、`status_timeout`、转发请求头逻辑（`1047-1064`）、`response`（已使用 `Body::from_stream`）
- **控制台前端与浏览器验收**：
  - `apps/web/src/api.ts`、`apps/web/src/composables/usePlatformVersion.ts`（保持独立实例契约不变）
  - `apps/web/src/composables/useSystemUpdate.ts`（新增全局共享 composable，基于 `@vueuse/core` `createSharedComposable`）
  - `apps/web/src/lib/releaseNotesMarkdown.ts`（新增轻量无 `v-html` Markdown 结构化解析器）
  - `apps/web/src/components/Dashboard.vue`、`apps/web/src/components/SystemUpdateDialog.vue`、`apps/web/src/system-update.css`、`apps/web/src/lib/updateSteps.ts`
  - `deploy/flower2api/verify_system_update_browser.py`、`deploy/flower2api/verify_system_update.py`

### 1.3 必须遵守的 `.trellis/spec/` 不变量
- **安全与验签零妥协**（`platform-online-update.md`、`update-node-resilience.md`）：Ed25519 验签、固定提交目录、冻结请求参数、`409` 绝不自动重放、节点拉取全检 `RepoDigests`/`RootFS`/`Labels`/tag 归属、`containerd` `RepoTags` 兼容回收。
- **数据完整性与锁顺序**（`update-timing-and-rollout.md`、`update-staged-download-and-gc.md`）：`create_snapshot`、`restore_snapshot` 与 `rotate_snapshots` **全部保持完整 `verify_snapshot()`（字节 SHA-256 + `PRAGMA integrity_check`）**，仅把轮换与回收移出同步主路径；跨进程锁顺序严格维持 `storage_lock → image_retention_lock → state.lock`；无回收需求时零存储锁。
- **既有外部契约兼容**：
  - `GET /api/system-updates/version` JSON 响应体严格保持 `{"version": ...}`（`test_system_update_version.py` 精确相等断言），进程重启身份通过响应头 `X-V3-Instance-Id` 传递。
  - `Dashboard.vue` 保留 `.brand-update` / `.brand-update.has-update` / `aria-label="系统更新"`，且 `route.query['theme-preview'] === '1'` 时零 `POST /check` 写请求。
  - 混版兼容：旧宿主更新器返回 `/events` 404 时，前端自动降级至轮询 + 合成步骤日志。

---

## 2. 方案对比（最简基准 vs 完整方案）

### 2.1 远程节点预取：同步等待 vs Pull-First + 后台解耦

| 维度 | 方案 A：同步 Pull-First（仍在 `prepare` 内阻塞） | 方案 B：Pull-First（节点间并发/节点内串行）+ 后台预取解耦中央 `prepare`（推荐） |
| --- | --- | --- |
| 核心思路 | 节点改为 GHCR digest 增量拉取优先（传输失败降级 SSH），但 `prepare` 仍阻塞等待所有远程节点完成 | 本机 `control + account` 与 `project_library` 校验完成即刻进入 `prepared` 开放「重启切换」；远程节点预取以节点间 2 路并发、节点内串行 Pull-First 在受管后台线程续跑，并在 `state.json` 持久登记 `active_prefetch_operation` 保障取消与重启恢复 |
| 改动范围 | `cluster_deployment.py`、`system_update_prefetch.py`、`system_update_host.py` | 方案 A 文件 + `system_updater.py`（`active_prefetch_operation` 持久交接、`prefetch_worker`、`resume()` 收口、保护集扩展） |
| 优点 / 风险 | 实现略简；**实证硬伤**：任一远程节点慢、离线或降级 2.76 GB SSH 传输时，中央 `prepare` 仍被卡死 150s~600s 无法切换 | 正常网络下本机 ~20-35s 就绪、远程节点 ~8-15s 后台完成；慢/离线节点 **0 秒阻塞中央**；节点内保持串行避免共享 SSH 隧道重连互杀（采纳红队 P1-2 删简） |
| 取舍结论 | ❌ 会被单个慢/离线远程节点反向挟持中央更新体验 | ✅ 推荐 |

### 2.2 停服与回收：保留完整快照校验异步回收 vs 改快照算法/拆镜像

| 维度 | 方案 A：完整 `verify_snapshot()` 保留并移入后台异步回收 + 停服并行优化（推荐） | 方案 B：新增快速元数据快照校验器 / 拆分 `project_library` 镜像 |
| --- | --- | --- |
| 核心思路 | 1. 节点改 GHCR Pull-First 后自动复用 1.15 GB `project_library` 缓存层；<br>2. **完整保留 `rotate_snapshots()` 内的 `verify_snapshot()`**，仅将回收移至 `release()` 恢复接单并 `succeeded` 后的后台异步任务（持久登记 `pending_cleanup_operation` 供失败/重启续办）；<br>3. 并行 `_stop_controls`、`verifying` 内 `tui_kernel stage` 与 `wait_controls` 重叠、`wait_controls`/`draining` 初期 150ms 探活 | 自建元数据校验削弱快照轮换保护，或改 Dockerfile / 离线包结构剥离 `project_library` |
| 优点 / 风险 | **零数据安全降级**、零发行 schema 变更、同步尾拖 17~45s → <0.5s、停服 17s → ~10-12s（采纳红队 P1-3 删简） | 损坏的近期快照可能误删有效旧快照，或大面积破坏发布与离线包链路 |
| 取舍结论 | ✅ 推荐（KISS + 零安全回退） | ❌ 违背完整快照保留合同且过度设计 |

### 2.3 UI 与实时流：纯轮询微调 vs 全局状态 + SSE + 单画布重构

| 维度 | 方案 A：维持 5 视图 + 2s 轮询 | 方案 B：全局共享状态 + SSE 实时终端日志 + 单画布渐进披露 + 重启安全自动重载（推荐） |
| --- | --- | --- |
| 核心思路 | 仅在旧进度页追加节点文本 | 1. 宿主 UDS `/events` → 编排 `/api/system-updates/events` → 网关流式透传（精确 `/events` 转发 `Last-Event-ID` + 支持 `?after=`）；<br>2. `useSystemUpdate` 全局常驻（关窗不丢追踪、侧栏胶囊实时态）；<br>3. 单画布渐进披露（4 格摘要 + 安全 Markdown + 按需展开终端日志卡 + 固定底栏保留 `prepare / restart / install` 三态）；<br>4. 响应头 `X-V3-Instance-Id` 叠加冻结 `operation_id` + `current_release === target_release` + `phase === 'succeeded'` 安全自动重载 |
| 取舍结论 | ❌ 无法解决关窗丢追踪、黑箱卡顿与视觉运维感 | ✅ 推荐 |

---

## 3. 精确契约与数据/接口变更

### 3.1 数据库契约
- **无任何 SQLite 表结构变更或数据库迁移**（与 `v1.63.0` 数据合同完全一致，支持双向回退）。

### 3.2 Wave 1：速度优化与远程节点预取解耦
1. **GHCR Pull-First 与经典存储摘要命中（`services/orchestrator/cluster_deployment.py`）**：
   - 新增可降级传输异常 `_NodeRegistryPullError`（仅包裹 `_pull_pinned_image` 的网络/仓库 `DockerException`/`RequestException`）；内容/摘要/`RootFS`/`Labels`/同名归属校验失败仍抛出不可降级的 `NodeImagePreparationError`（fail-closed）。
   - `_ensure_image(..., progress=None)` 顺序：
     1. 远端已存在且 `_has_image_content` + 匹配配置 → 直接返回（`strategy='cached'`）。
     2. 解析受信 `pinned`：优先 `_pinned_image_reference(original, reference)`；若经典存储（overlay2）下为 `None` 且宿主预取传入已验签 `signed`（校验 `signed['reference'] == reference` 且 `signed['registry_digest']` 为合法 `sha256:<64hex>`），则构造受信 `f"{repo}@{signed['registry_digest']}"`（采纳红队 P2-1，且拉取后仍全检 `RepoDigests`/`RootFS`/`Labels` 对齐 `original`）。
     3. 若具备 `pinned`：**优先 `_pull_on_node`**（`anonymous=True`）；仅捕获 `_NodeRegistryPullError` 且 `can_export` 为真时记录脱敏 warning 并降级原 SSH `_export_image → _load_image`（`strategy='ssh_fallback'`）。
     4. 无 `pinned` 且 `can_export` 为真时走原 SSH 流式导出（`strategy='ssh'`）。
   - `prefetch_images` 保持**节点内串行**（`control` 然后 `account`，消除共享 SSH 隧道重连互杀），仅增加可选 `progress` 回调；多节点继续复用 `system_update_prefetch.py` 现有 2 路节点间并发。
2. **预取进度输出与生命周期（`services/orchestrator/system_update_prefetch.py`、`deploy/flower2api/system_update_host.py`）**：
   - `require_current()` 允许 `operation.get('phase') in ('preparing', 'prepared')`（严格拒绝 `cancel_requested is True`、`node_prefetch_cancelled is True` 或 `operation_id`/`epoch`/`target_release` 漂移）。
   - `stdout` 保持最终回执 JSON 不变；`stderr` 输出单行 ≤ 2 KiB 的脱敏 NDJSON（白名单字段：`type='node_progress'`, `node_id`, `name`, `role`, `phase`, `strategy`, `duration_ms?`, `reason?`），严禁含主机地址、代理或凭据。
   - `HostDeployment.prefetch_nodes` 使用非阻塞读取（`selectors` / 读取线程）消费 `stderr` 进度行，增量更新 `operation['cluster_nodes']` 并通过回调发射宿主 SSE 事件。
3. **后台预取持久所有权与异步回收（`deploy/flower2api/system_updater.py`）**：
   - `state.json` 新增两个可空字符串字段（兼容旧状态缺失默认 `None`）：
     - `active_prefetch_operation: str | None`：登记当前允许运行后台节点预取的 `prepared` 操作 ID。
     - `pending_cleanup_operation: str | None`：登记已完成 `succeeded` 尚待完成完整旧镜像与快照轮换的操作 ID。
   - `_record(operation)`：在 `self.lock` 下合并持久单向标记，**同时单向保留 `cancel_requested` 与 `node_prefetch_cancelled`**（持久文件一旦为 `True` 绝不被内存中旧副本覆盖回 `False`）。
   - `prepare` 流程：本机 `backend.prepare(...)` 与 `prepare_switch(...)` 校验通过后，先在 `self.lock` 下设置 `active_prefetch_operation = operation['operation_id']` 并 `_finish(operation, 'prepared')`（立即释放 `active_operation` 开放「重启切换」），随即启动受管后台线程 `self.prefetch_worker` 执行 `prefetch_nodes`；线程退出并在确认容器消失后清空 `active_prefetch_operation`（仅当仍指向自身操作 ID）。
   - **`install` 消费已准备候选与同步预取清理**：在 `_execute()` 中移除消费 `prepared_operation_id` 时的重复同步 `prefetch_nodes` 入口（仅在不走 `prepare` 的兼容路径或显式需要时执行，快切 `central_only` 不再同步阻塞）。
   - **恢复接单后立即 `succeeded` + 异步清理**：
     - `backend.release(operation)` 后记录 `reopened = utc_now()`，在 `self._retention_change()` 锁内设置 `self.state['pending_cleanup_operation'] = operation['operation_id']`，立即 `_finish(operation, 'succeeded', admission_reopened_at=reopened, error=None)`，随后在 `finally` 中释放主操作 `storage_lock`、启动 `self._start_rollout()` 与后台异步清理线程 `_start_post_install_cleanup()`。
     - 后台清理线程持有 `idle_image_cleanup` + `storage_lock`，执行 `_cleanup_images(..., prune_history=True)` 与**完整 `cleanup_database_snapshots(protected)`**（保持 `verify_snapshot()` 完整不变）；写回清理结果时，**在 `self.lock` 内重读磁盘最新 `operation.json` 并仅合并 `cleanup` 字段**（不覆盖并发进行的 `account_rollout`/`tui_kernel` 更新），然后清空 `pending_cleanup_operation`。
     - 周期空闲巡检 `cleanup_idle_images()` 同时检查 `pending_cleanup_operation`：当存在 `pending_cleanup_operation` 或到期废弃候选镜像时才获取 `storage_lock`；两者均无时继续保持 **零存储锁** 合同。保留 `_recover()` 对历史 `succeeded_cleanup_pending` 的兼容恢复。
4. **停服窗口并行化与探活提速（`deploy/flower2api/system_update_host.py`、`system_updater.py`）**：
   - `_stop_controls()`：最多 2 线程并行执行 `docker stop -t 30`，等待两路均收口，任一失败统一抛错。
   - `draining` 排空循环：前 2 秒轮询间隔 `0.15s`，之后 `0.5s`。
   - `verifying` 阶段：若存在 `kernel` 且 `operation['rolling_accounts']` 且非 `inherited`，先落盘 `operation['tui_kernel'] = kernel`，在辅助线程执行 `update_tui_kernel(kernel, 'stage')`，主线程并发执行 `wait_controls(...)`；两者汇合（异常时等待辅助线程结束再统一进入既有 `restoring` 回滚；`inherited` 内核继续跳过回滚）。
   - `wait_controls()`：跳过已达 `ready` 的角色重复探测，前 3 秒间隔 `0.15s`，之后 `0.5s`（全部就绪即返回）。

### 3.3 Wave 2：SSE 实时流与进程重启身份探活
1. **下载速率采样（`deploy/flower2api/system_update_download.py`）**：
   - `download_progress` 保留原全部字段，新增可选整数 `bytes_per_second: int | None`（≥0.5s 采样窗口，仅 `downloading` 状态提供）。
2. **宿主事件环与 UDS `/events`（`deploy/flower2api/system_updater.py`）**：
   - 内存有界环形缓冲 `deque(maxlen=200)` + `threading.Condition`，事件字段：`{id, ts, operation_id, step, level, message, progress_percent?}`。
   - `UpdateHTTPHandler` 新增 `GET /events`（支持 `Last-Event-ID` 头及 `?after=<int>`，并发上限 `8`，超限 `429`，每 15s 输出 `: ping\n\n` 保活，不套用 10s 读死限）。
3. **编排桥接与进程身份头（`services/orchestrator/system_update_connection.py`、`services/orchestrator/system_updates.py`）**：
   - `UnixUpdateConnection(path, timeout=10)` 支持可选 `timeout` 参数，供流式 UDS 读取复用。
   - `GET /api/system-updates/version`：JSON 体维持精确 `{"version": ...}` 不变；响应头附加 `X-V3-Instance-Id: <uuid4>`（进程启动生成一次）。
   - `GET /api/system-updates/events`：读取 `Last-Event-ID` 或 `?after=`，流式转发宿主 UDS `/events`（`StreamingResponse`, `text/event-stream`, `Cache-Control: no-cache`, `X-Accel-Buffering: no`），客户端断开时立即关闭 UDS socket；旧宿主返回 `404` 时原样返回 `404`。
4. **Rust 网关白名单、超时与游标头透传（`services/gateway/src/service/runtime_bridge.rs`）**：
   - `browser_path_allowed`：`system-updates/` GET 白名单扩展为 `matches!(rest, "status" | "releases" | "version" | "events")`。
   - `status_timeout`：排除 `path == "/api/system-updates/events"`，避免截断 SSE 长流。
   - 请求头透传（`1047-1064`）：**仅对精确路径 `/api/system-updates/events` 透传 `Last-Event-ID` 请求头**（同时保留既有查询串 `?after=` 透传能力）。

### 3.4 Wave 3：极简单画布实时 UI（前端）
1. **全局共享状态 `apps/web/src/composables/useSystemUpdate.ts`**：
   - 使用 `@vueuse/core` `createSharedComposable` 管理版本目录、状态、SSE 连接与 200 条日志行、断线重连和自动重载；`Dashboard.vue` 在非 `theme-preview=1` 模式下复用其元数据驱动侧栏 `.brand-update` 胶囊（保留 `.brand-update` / `.has-update` / `aria-label="系统更新"`，下载中/待重启时展示紧凑状态）。
   - `usePlatformVersion.ts` 保持原独立实例行为不变。
   - **安全自动重载判定（采纳红队 P1-6）**：
     - 发起 `install` / `rollback` 前记录 `previousInstanceId`、冻结 `operation_id` 与 `expectedTargetRelease`。
     - 切换期间锁定弹窗关闭并以 500ms 探活 `/runtime/api/system-updates/version`（读 `X-V3-Instance-Id`）与 `/status`。
     - **仅当同时满足**：① 操作匹配冻结 `operation_id`；② `status.operation?.phase === 'succeeded'` 且 `!status.busy` 且 `status.current_release === expectedTargetRelease`；③ 新 `X-V3-Instance-Id !== previousInstanceId`（旧后端无该头时按 ①② 降级）——才提示「已切换到 vX.Y.Z，正在刷新页面…」并执行 `window.location.reload()`。
     - 遇到 `restored`、`failed`、`cancelled`、`reconcile` 立即解除交互锁并展示真实失败/恢复详情，绝不误刷新。
   - **SSE 混版降级**：写操作前预连 `/runtime/api/system-updates/events`（最长 1.5s），若收到 `404` 或连接不可用则标记 `sseUnsupported`，静默切换至轮询并基于 `steps` / `download_progress` / `cluster_nodes` 合成等宽日志行。
2. **安全 Markdown 渲染器 `apps/web/src/lib/releaseNotesMarkdown.ts`**：
   - 纯 TypeScript 将发布说明解析为结构化节点（段落、无序列表项、行内 `code` / **加粗**），Vue 模板以纯文本绑定渲染，**零 `v-html`、零 XSS 风险**。
3. **单画布渐进披露弹窗 `SystemUpdateDialog.vue` + `system-update.css`**：
   - 主视图采用统一单画布：顶部汇总卡（标题 + 单一状态胶囊 + 4 格摘要，刷新仅局部 `Skeleton` 占位）+ Markdown 发布说明卡（`max-height: 180px` 锁高防跳）+ 按需展开的 **`更新进度` 终端卡片**（`Terminal` 图标、`实时/轮询/重新连接中` 徽标、6px 下载轨道/百分比/速率、自动滚底日志、紧凑远程节点状态条）。
   - **完整保留 `prepare / restart / install` 三动作及兼容安装契约（采纳红队 P1-7）**：
     - 底栏右侧双操作槽按动作适配：`prepare` →「下载更新」；`restart`（`prepared` 且 `fast_transition === true`）→「重启切换」（主按钮，直提零二次确认）；兼容 `install`（`fast_transition === false` 或 `staged_updates === false`）→ 主画布内联精简「在途等待上限（分钟）」输入（1~120，默认 1）+「安装更新」，冻结 `drain_timeout_seconds` 与 `prepared_operation_id` 合同完全不变。
     - 历史版本与回退、运行组件与维护详情、操作详情/健康探针/数据库快照收口至底栏左侧二级入口（支持返回栈），能力零删减；账号后台更新与 V2 工具回执仅非空时按需渲染；历史失败收口为紧凑状态条/查看入口。

---

## 4. 并发、超时与失败回滚路径

1. **后台预取取消、并发交接与崩溃恢复（采纳红队 P1-1）**：
   - 触发任何新写操作（`prepare`/`install`/`rollback`/`recover`）时，若存在 `active_prefetch_operation` 或 `prefetch_worker.is_alive()`：
     1. 在 `self.lock` 内先将原预取操作的 `node_prefetch_cancelled = True` 原子落盘（受 `_record` 单向语义保护），再在**锁外**执行 `backend.cancel_node_prefetch(prev_op, ...)` 与 `prefetch_worker.join(timeout=25)`（大于单次 `docker rm -f` 20s 预算）；
     2. 二次核验容器确已消失后清空 `active_prefetch_operation`；若超时仍未收口则拒绝进入新操作并报错（fail-closed），绝不让预取容器与切换并发。
   - `SystemUpdater.resume()` 启动恢复时除检查 `active_operation` 外，额外检查 `active_prefetch_operation`：若非空，立即执行 `cancel_node_prefetch` 清理宿主机重启前遗留的 `flower-node-prefetch-*` 容器并清空字段。
   - `_image_protections()` 将 `active_prefetch_operation` 纳入保护集与 `ignored`，避免 GC 与后台预取竞态。
2. **异步回收与存储锁/写回竞态（采纳红队 P1-4）**：
   - 后台清理严格在主操作释放 `storage_lock` 之后启动，按既有顺序 `idle_image_cleanup → storage_lock → image_retention_lock → state.lock` 执行。
   - 清理结果写回在 `self.lock` 内重读最新 `operation.json` 仅合并 `cleanup` 字段，绝不覆盖并发进行的 `account_rollout` 或 `tui_kernel` 状态。
   - 失败或进程重启保留 `pending_cleanup_operation`，由 5 分钟周期空闲巡检自动重跑完整清理并清空标记。
3. **`verifying` 重叠执行与回滚**：
   - `operation['tui_kernel']` 先落盘再启动 `stage` 线程；若 `stage` 或 `wait_controls` 任一方失败，先等待 `stage` 线程结束（有界 `KERNEL_TIMEOUT`），再统一走既有 `restoring` 分支（非 `inherited` 内核按 `tui_kernel_update.py` 原有恢复日志安全回滚）。
4. **SSE 资源上限与断连清理**：
   - 宿主 UDS `/events` 并发上限 `8`（超限 `429`）；编排 `StreamingResponse` 在生成器 `finally` 立即关闭 UDS socket，零线程/FD 泄漏。

---

## 5. 真实行为验证计划

### Wave 1 验证
- `services/orchestrator/test_cluster_deployment.py`：有 `pinned` 时优先 `_pull_on_node` 零 SSH 导出；经典存储复用已验签 `signed['registry_digest']` 命中 Pull-First；`_NodeRegistryPullError` 降级 SSH 导入；摘要/标签不匹配时 fail-closed 不降级。
- `services/orchestrator/test_system_update_prefetch.py`：`phase='prepared'` 允许预取、`node_prefetch_cancelled=True` 立即退出、`stderr` 输出脱敏 NDJSON 且 `stdout` 保持严格回执。
- `deploy/flower2api/test_system_database.py`：保留完整 `verify_snapshot()` 轮换测试，补充等长损坏快照与正常历史快照共存时不误删有效快照用例。
- `deploy/flower2api/test_system_updater.py` & `deploy/flower2api/test_system_host.py`：
  - `prepare` 本机完成即 `prepared` + 后台预取、`install` 抢占取消未完预取并验证容器消失、`resume()` 清理重启前遗留 `active_prefetch_operation`、消费 `prepared_operation_id` 时零重复同步预取；
  - 恢复接单后立即 `succeeded` + `pending_cleanup_operation` 异步回收、空闲巡检无待清理时零存储锁、清理失败重试、与 `account_rollout`/`tui_kernel` 并发写回按字段合并无覆盖；
  - `verifying` 重叠执行 `tui_kernel stage` 与 `wait_controls` 及其失败回滚；并行 `_stop_controls` 与 `wait_controls` 跳过已就绪角色。
- `deploy/flower2api/verify_system_update.py`：同步更新真实 Docker 验收对异步清理回执的等待断言。

### Wave 2 验证
- `deploy/flower2api/test_system_updater.py`：真实 Unix socket `/events` 验证事件推送、`Last-Event-ID` / `?after=` 重放、200 条截断、并发上限 `429` 与下载速率字段。
- `services/orchestrator/test_system_update_version.py` & `test_system_updates.py`：`/api/system-updates/version` JSON 体精确不变且带规范 UUID `X-V3-Instance-Id` 头；`/api/system-updates/events` 流式转发与旧宿主 404 透传。
- `services/gateway` `cargo test` & `cargo fmt --check`：真实网关桥接测试验证 `/api/system-updates/events` 白名单放行、`status_timeout` 豁免及 `Last-Event-ID` 精准透传（其他路径不误透传）。

### Wave 3 验证
- `npm --prefix apps/web run build`（类型检查 + 生产构建）。
- `deploy/flower2api/verify_system_update_browser.py`（真实 Playwright 浏览器）：
  - 单画布空闲/更新态渐进披露、安全 Markdown 零 XSS、SSE 实时日志与 404 自动降级轮询、关闭弹窗后台持续跟踪与侧栏胶囊态；
  - 正常切换后比对 `operation_id` + `current_release` + `phase=succeeded` + 新 `X-V3-Instance-Id` 自动刷新；**候选失败回滚重建旧版（实例 UUID 变化但 `phase=restored`）时绝不误报成功与误刷新**；
  - 保留 `fast_transition=false` 兼容安装输入 5 分钟（300 秒）+ `prepared_operation_id`、409 不重放、历史回退/恢复、账号滚动与 V2 回执、亮/暗色与移动端视口。
- `deploy/flower2api/verify_runtime_platform_version.py` & `verify_theme_settings.py`（回归确认 `usePlatformVersion` 隔离与 `theme-preview=1` 零写请求）。

### 写后闸口与上线后验证
- 实现完成后触发 `ftl red-team --mode diff` 核验跨层改动与锁边界，按 `ftl-spec` 同步更新活规范。
- `[上线后验证]`：发版后在 `us` 执行同协议宿主源码刷新（一并同步之前待刷新的 `manage.py`/`agy_auth.py` 离线包降级兼容修复），实测一次真实在线升级并记录 `prepare`、停服窗口、尾拖与自动刷新体感。
