## 技术方案设计：方案 A 第一步 — 退役 AGY 1.5.20-v1 请求内核

### 1. 现有约束与真实锚点

#### 1.1 涉及模块与真实符号
- **内核发布清单与选型（`orchestrator`）**
  - `services/orchestrator/agy_kernel_release.py`: `REGISTRATION_ARCHIVE`, `REGISTRATION_IMAGE_PATH`, `REGISTRATION_BYTES`, `REGISTRATION_SHA256`, `REGISTRATION_KERNELS`, `KernelPreset`, `PRESET_KERNELS`, `DEFAULT_KERNEL`, `RETIRED_PRESET`, `RETIRED_KERNEL_ERROR`
  - `services/orchestrator/agy_kernel.py`: `stage()`, `configured_paths()`, `catalog()`, `kernel_identity()`, `effective_kernel()`, `prepare_preset()`, `request_kernel()`, `verify_rebuild_kernel()`, `activate()`, `select_kernel()`, `kernel_control()`, `_probe_running()`
  - `services/orchestrator/agy_kernel_selection.py`: `_read()`, `state()`, `_advance()`, `request()`, `reconcile()`
  - `services/orchestrator/agy_environment.py`: `sender_config()`, `transport()`, `stop_environment()`
  - `services/orchestrator/agy_node.py`: `AgyNodeExecutor._import()`（跨节点迁移调用 `verify_candidate` 与 `transport(..., selected_kernel=identity.kernel)`）
  - `services/orchestrator/main.py`: `AgyKernelPresetSelection`, `v3_agy_kernel_catalog()`, `v3_select_agy_kernel()`
  - `services/orchestrator/agy_auth.py`: `CANDIDATE_LABEL`, `TUI_BACKEND`, `CANDIDATE_BACKENDS`
- **V1 候选内核源码（拟删除）**
  - `agy-candidates/native-1.5.20/`（整目录移除）
- **发送器与网关（`gateway` Rust）**
  - `services/gateway/src/service/agy_runtime.rs`: `controller_identity()`, `AgyPool::ensure()`, `supervisor_fixture()`（单测）
  - `services/gateway/src/service/agy_contract.rs`: `AgySenderConfig::validate()`, `AgySenderConfig::is_tui()`（保留对历史 `protocol_version == 1` 配置的只读校验，供状态/取消/对账）
  - `services/gateway/src/service/diagnostics/agy.rs`: 保持对历史 `agy_protocol_version = Some(1)` 记录的只读投影不变
- **制品构建、发布门禁与验证（`deploy/flower2api` & `images`）**
  - `deploy/flower2api/agy_artifact.py`: `prepare_registration()`
  - `deploy/flower2api/manage.py`: `inspect_images()`（第 131 行 `CANDIDATE_LABEL` 校验）、`build()`（第 636、685 行）
  - `deploy/flower2api/verify_agy_images.py`: `verify_images()`
  - `deploy/flower2api/verify_agy_runtime.py`: `_image_wrapper()`, `native_probe()`, `_failure_evidence()`
  - `deploy/flower2api/verify_agy_native_loopback.py`: `REGISTRATION_KERNELS` 索引
  - `deploy/flower2api/SYSTEM-UPDATES.md`, `deploy/flower2api/README.md`: 同步单 V2 登记包说明与摘要
- **管理前端（`apps/web`）**
  - `apps/web/src/api.ts`: `AgyKernelPreset`
  - `apps/web/src/components/Accounts.vue`: `agyKernelOptions`, `agyKernelLabel()`, `selectAgyPreset()`, 提示文案
  - `apps/web/src/components/runtime/EnvironmentKernel.vue`: 保持历史 V1 只读显示与仅 V2 候选切换

#### 1.2 遵循的 `.trellis/spec/` 与线上升级不变量
- `.trellis/spec/orchestrator/backend/v3-agy-candidate-and-homoglyph.md`:
  - 现役请求内核执行体固定为 `/usr/local/bin/agy-1.5.20`（281662176 字节，SHA-256 `f4fd2a6b...`）；模块根 `/run/v3/agy-kernels/<id>` 与工作根 `/native/agy/kernels/<id>` 必须成对。
  - 发送器在建立新作业控制器前拒绝已退役内核；旧配置仍须能参加 `/internal/status` 状态核对、取消及原工具收口；已保存的退役待切记录须沿原网关排他许可释放后报告退役。
  - 首次创建及退役内核角色下一次重建/平台滚动更新时，自动从目标镜像核验并登记 `DEFAULT_KERNEL`（`1.5.20-v2`）。
- **关键线上升级不变量（已核查实证）**：
  - 存量生产宿主机已安装的 `system-updater` 带有旧版 `deploy/flower2api/manage.py:131`（由 `install_system_updater.py:54` 随 `agy_auth.py` 冻结），其在离线包路径（`system_update_host.py:642 -> manage.load_bundle -> manage.inspect_images`）和 `manage.py pull/deploy` 中**严格等值比对** `labels.get('vibebench.agy-runtime-1520-candidates') == 'agy,agy_tui'`。
  - 因此本轮（方案 A 第一步）**必须采用扩展-收缩（expand-contract）两步迁移**：新版 `manage.py:131` 先放宽为校验 `TUI_BACKEND in (labels.get(CANDIDATE_LABEL) or '').split(',')`（兼容 `'agy,agy_tui'` 与未来 `'agy_tui'`），但本轮 `Dockerfile` / `manage.py build` 仍继续发射 `vibebench.agy-runtime-1520-candidates=agy,agy_tui`，确保未先升级 updater 的现网主机能通过在线/离线包无缝升入本版本及回退；待第二步物理瘦身时再收缩标签值。
- **本轮明确不碰的边界（留待方案 A 第二步）**：
  - 保留 `/usr/local/bin/agy-1.5.9`、`agy-runtime-1.5.9-v1` 制品链、`images/v3/Dockerfile` 的 `agy-runtime-build`、`services/orchestrator/agy_runtime/`（含 `models.py`/`capture.py`/`criu.py`/`storage.py` 共享模块）与 `agy-candidates/tui-1.5.20/` 内部共享结构。
  - 保留数据库所有既有表列（`accounts.agy_disable_safety_filtering`、`accounts.agy_gif_frames_enabled`、`request_diagnostics.agy_protocol_version` 等）及 `gateway` 中 V1/V2 历史诊断只读逻辑，零数据库迁移，保证 `verify_database_compatibility.py` 旧库升级与回退 100% 兼容。
  - 保留 `Accounts.vue` 中 `agy_disable_safety_filtering`（V2 仍实际消费它以剥离调用方 `safetySettings`）和 `agy_gif_frames_enabled`（避免破坏既有 API/DB 字段与回退）。

---

### 2. 方案对比（最简基准 vs 完整方案）

| 维度 | 方案 1：最简基准（复用 1.5.9 退役范式，仅停用并移除 `1.5.20-v1` 请求内核） | 方案 2：同步收缩镜像标签 + 删除 `gateway`/`orchestrator` 全部 V1 分支与 UI 字段 |
| --- | --- | --- |
| 核心思路 | 复刻 `ce05235ea` 退役 `1.5.9` 的已验证机制：从登记包移除 `native-1.5.20`、将 `1.5.20-v1` 纳入退役集合并在编排与 `account-sender` 双侧拦截新派发/登记/选型，升级/重建自动收敛至 `1.5.20-v2`；镜像验收探针切到 V2；`manage.py` 先放宽标签读取但暂保旧发射值。 | 同轮把 `CANDIDATE_BACKENDS` 改为 `agy_tui`、删 `agy_tool_continuation` 路由与前端页签、删 `gemini.rs` 所有 `!is_agy_tui()` 分支与 `agy_runtime.rs` V1 分支。 |
| 改动范围 | `agy-candidates/native-1.5.20/`（删）、`agy_kernel_release.py`、`agy_kernel.py`、`agy_kernel_selection.py`、`agy_environment.py`、`agy_runtime.rs`、`agy_artifact.py`、`manage.py`、`verify_agy_images.py`、`verify_agy_runtime.py`、`verify_agy_native_loopback.py`、`api.ts`、`Accounts.vue`、关联单测与文档。 | 除上述外还须改 `Dockerfile`、`agy_auth.py`、`system_updates` 升级门禁、`gemini.rs`、`EnvironmentKernel.vue`、大量 V1 历史兼容测试与 DB 兼容脚本。 |
| 优点 / 风险 | 改动克制、零 DB 迁移、零线上旧 updater 离线包拒载风险、可安全回退到 v1.62.0；历史 V1 账号可查看状态并热切或重建升至 V2。 | **实证硬伤**：改发射标签会导致现网旧 `system-updater` 的 `load_bundle -> inspect_images` 直接报错拒装新包；大面积删 `gemini.rs`/`agy_runtime.rs` 历史路径会显著扩大单次回归面并抬高回退风险。 |
| 取舍结论 | ✅ **采纳**（完全符合方案 A 第一步目标与最小安全扩散原则） | ❌ 放弃（高风险留待第二步统一收口） |

---

### 3. 精确契约与数据/接口变更

#### 3.1 内核发布身份与单 V2 登记包
- `services/orchestrator/agy_kernel_release.py`:
  - `REGISTRATION_KERNELS = ('670a3d2a30f19ab044a4907a53d312189a1874907ab61c8d112676458e3e0912',)`（仅含 V2，不改 `tui-1.5.20` 内容，V2 摘要不变）。
  - `REGISTRATION_BYTES` / `REGISTRATION_SHA256`: 通过两次独立运行 `python3 -B -E -S deploy/flower2api/agy_artifact.py prepare-registration` 验证字节确定性后冻结更新。
  - `KernelPreset = Literal['1.5.20-v2']`
  - `PRESET_KERNELS = {'1.5.20-v2': REGISTRATION_KERNELS[0]}`
  - `DEFAULT_KERNEL = PRESET_KERNELS['1.5.20-v2']`
  - `RETIRED_PRESET = '1.5.9'`（保持向后导入兼容）
  - `RETIRED_PRESETS = frozenset({'1.5.9', '1.5.20-v1'})`
  - `RETIRED_KERNEL_ERROR = 'AGY V1 / 1.5.9 请求内核已退役，请使用 1.5.20 V2'`
- `deploy/flower2api/agy_artifact.py`:
  - `prepare_registration(repo, directory)` 不再复制/编译 `agy-candidates/native-1.5.20`，仅调用 `stage(sources / 'tui-1.5.20' / package, sender)` 并打包单元素 `identifiers = (identifier,)`。

#### 3.2 编排层 V1 拦截与自动收敛契约
- `services/orchestrator/agy_kernel.py`:
  - 新增内部判定 `_is_active_kernel(metadata: dict) -> bool`：仅当 `metadata.get('source_sha256') == CANDIDATE_SHA256 and metadata.get('backend') == TUI_BACKEND and metadata.get('protocol_version') == 2` 时为真。
  - **写/切/登记硬拒绝**：`stage()`、`configured_paths()`、`activate()` 遇 `not _is_active_kernel(metadata)` 一律抛出 `ValueError(RETIRED_KERNEL_ERROR)`（HTTP 层映射为 `409`）。
    - **限制必要性与用户影响**：防止新登记或新切换到已无源码维护的 V1 内核；调用 `manage.py stage-agy-kernel` 传入 V1 包或 `POST /api/environments/{id}/agy-kernel` 传入历史 V1 摘要/预设时会被明确拒绝并提示改用 `1.5.20 V2`。
  - **只读与目录投影**：`_receipt()`、`effective_kernel()`、`catalog()` 仍保留读取磁盘上已有历史 V1 `kernel.json` 的能力以准确展示 `current = {'kernel': <v1_id>, 'preset': None, 'source_version': '1.5.20', 'backend': 'agy'}`；但 `catalog()` 的 `candidates` 与 `candidate_implementations` 仅暴露满足 `_is_active_kernel(metadata)` 的 V2 候选。
  - **重建/升级/迁移自动收敛**：`request_kernel()` 仅当 `identifier is not None` 且 `_is_active_kernel(metadata)` 时保留原摘要；若原环境为 `1.5.20-v1`（或 `1.5.9`），自动从目标镜像核验并准备 `DEFAULT_KERNEL`（`1.5.20-v2`）。
  - **混合版本热切 V2 兼容（红队 P1-1 收紧）**：`prepare_preset()` 在运行中旧发送器仍使用旧版 `account` 镜像（归档为旧版双内核包）时，先校验运行中发送器镜像声明了 `TUI_BACKEND` 能力，再从当前配置批次目标镜像（`runtime.client.images.get(runtime.image)`，校验 `release == configured_release(runtime)` 与 `TUI_BACKEND`）提取并登记单 V2 归档；随后的 `activate()` 仍通过 `_probe_running(running_sender, options)` 在旧发送器容器内验证 V2 模块、摘要、`pyte` 及 `/usr/local/bin/agy-1.5.20` 可正常载入。
- `services/orchestrator/agy_environment.py`:
  - `sender_config()` 与 `transport()` 核对目标镜像标签包含 `TUI_BACKEND`（兼容旧 `'agy,agy_tui'` 与新 `'agy_tui'`）。
  - `transport()` 唤醒已停止环境发生内核收敛重建时，`keep_upgrade` 仅在 `previous_agy.get('backend') == TUI_BACKEND and desired.get('backend') == TUI_BACKEND` 时为真（避免从 V1 切 V2 时无意义扫描 V2 升级目录）。
- `services/orchestrator/agy_kernel_selection.py`:
  - `_read()` 接受 `record['preset'] in RETIRED_PRESETS or record['preset'] in PRESET_KERNELS`，确保升级前磁盘上残留的 `preset: '1.5.20-v1'` 或 `'1.5.9'` 待切文件可被安全读取而非报文件损坏。
  - `state()` 对 `record['preset'] in RETIRED_PRESETS` 返回 `pending: None, error: RETIRED_KERNEL_ERROR`。
  - `reconcile()` 对 `record['preset'] in RETIRED_PRESETS` 先调用 `recover_switch_lease()` 释放残留网关租约，再原子落盘 `error: RETIRED_KERNEL_ERROR` 终止重试循环。
- `services/orchestrator/main.py`:
  - `POST /api/environments/{environment_id}/agy-kernel` 的 `AgyKernelPresetSelection.preset` 类型自动收窄为 `Literal['1.5.20-v2']`，提交 `preset: '1.5.20-v1'` 返回标准 422 请求校验错误；提交摘要形态的 V1 摘要返回 409 `RETIRED_KERNEL_ERROR`。

#### 3.3 发送器（Rust `account-sender`）契约
- `services/gateway/src/service/agy_runtime.rs`:
  - `controller_identity(config: &SenderConfig)`: 因 `native.validate()?`（`agy_contract.rs:252-270`）已强制 `1.5.9` 仅允许 `protocol_version == 1`，在 `native.validate()?` 之后直接精简为单条件 `if !native.is_tui()`（红队 P2-3 去重），统一拦截 `1.5.9` 与 `1.5.20-v1` 并返回 `AppError::TuiSenderUnavailable("AGY V1 / 1.5.9 请求内核已退役，请切换或重建为 1.5.20 V2".into())`；同步移除未使用的 `AGY_SOURCE_SHA256` 导入。
  - **保护边界与用户影响**：确保任何存量 V1 `sender.json` 在完成切换/重建前绝不会再拉起 V1 监督器，但 `AgySenderConfig::validate()` 仍保留对 `protocol_version == 1` 的解析，确保 `/internal/status`、取消、排空与租约对账不中断。

#### 3.4 镜像构建与离线验收契约
- `deploy/flower2api/manage.py`:
  - `inspect_images()`（第 131 行）改为校验 `TUI_BACKEND not in (labels.get(CANDIDATE_LABEL) or '').split(',')`；构建参数 `V3_AGY_NATIVE_CANDIDATE_BACKENDS` 暂保持 `CANDIDATE_BACKENDS`（`'agy,agy_tui'`）以兼容现网旧 updater。
- `deploy/flower2api/verify_agy_runtime.py` + `deploy/flower2api/verify_agy_images.py`:
  - `verify_agy_runtime.py` 的 `_image_wrapper()` 与 `native_probe(image, crash=..., image_package=True)` 迁移为验收单 V2 登记包（`REGISTRATION_KERNELS[0]`）：
    - 在 `--network none --read-only --cap-drop ALL --mem-limit 768m`、`UID 1001` 断网容器中核对 `REGISTRATION_IMAGE_PATH`（校验 `REGISTRATION_BYTES`、`REGISTRATION_SHA256`）并**完整提取 `<kernel_id>/`（含 `kernel.json` 与 `agy_runtime/`，红队 P2-1）**，确保 `installed_revision()` 校验真实登记清单；
    - 容器内监听仅绑本机的静默 TCP 占位代理 `127.0.0.1:<ephemeral>`（接受连接但不回包、零外网访问、零模型提交），启动 `python3 -B -P -m agy_runtime.tui_supervisor --config /state/supervisor.json`（含 `memory_mib: 768`、`source_sha256: CANDIDATE_SHA256`、`binary_path: CANDIDATE_BINARY`、`adapter_revision: REGISTRATION_KERNELS[0]`、`session_root: /state/sessions`、`work_root: /state/root`、`proxy_url: http://127.0.0.1:<port>`）；
    - 校验 `supervisor_ready` 事件的 `backend == 'agy_tui'`、`protocol_version == 2`、`source_sha256 == CANDIDATE_SHA256`、`adapter_revision == REGISTRATION_KERNELS[0]` 与全部 V2 能力位；
    - 校验初始 `status` 回执（`state == 'ready'`、`active == 0`、`workers == 0`、`retirable == True`、`source_sha256`、`adapter_revision`）；
    - 发送一笔非法输入 `submit` 校验写前拒绝（`rejected`、`before_send == True`、`code == 'agy_tui_input_unsupported'`）；
    - **真实原生子进程启动与回收验收（红队 P1-2）**：发送一笔带合成离线 AT 的最小合法 `submit`（触发 `ImagePool.acquire()` 解码封存 `/memfd:agy-native-runtime` 并拉起真实 `agy-1.5.20` PTY 子进程，连向本机静默占位代理保持存活），通过容器内 `/proc` 观测确认真实原生子进程 PID（`exe` 为 `/memfd:agy-native-runtime*`）及监督器 PID 均在运行且 `model_submissions == 0`；
    - 正常模式（`crash=False`）发 `shutdown` 核对监督器 PID 与原生子进程 PID 均在 `SHUTDOWN_SECONDS` 内退出且 `/state/root/stopped.json` 落盘；故障模式（`crash=True`）对监督器 PID 注入 `SIGKILL`，核对监督器与真实原生子进程均在 `SHUTDOWN_SECONDS` 内物理终止、无残留孤儿进程。
    - 保持 `_failure_evidence()` 白名单脱敏投影与首错清理契约（同步更新进程角色分类为 `tui_supervisor` / `native` / `other` 与 V2 错误码白名单）。
- `deploy/flower2api/verify_agy_native_loopback.py`（红队 P1-4）：
  - 统一提取 `REGISTRATION_KERNELS[0]`（单 V2 登记包），从 `kernel.json` 读取 `backend`/`protocol_version`/`source_sha256` 并默认补齐 `backend='agy_tui'`、`adapter_revision=candidate.name`、`Binding.agy_request_backend='agy_tui'`、`Binding.long_generation=True`，确保默认调用与 `--installed-adapter` 均通过 Rust `AgySenderConfig::validate()`；对仍强依赖已退役 V1 `observer`/续轮/热容量的专用参数在入口显式报错拒绝。

#### 3.5 前端界面契约（`apps/web`）
- `apps/web/src/api.ts`: `export type AgyKernelPreset = '1.5.20-v2'`。
- `apps/web/src/components/Accounts.vue`:
  - `agyKernelOptions` 仅保留 `[{ value: '1.5.20-v2', label: '1.5.20 V2（交互终端）' }] as const`。
  - `agyKernelLabel(current)` 对 `current.source_version === '1.5.9'` 继续显示 `'1.5.9（已退役）'`；对 `current.backend !== 'agy_tui'`（历史 `1.5.20-v1`）显示 `` `${current.source_version} V1（已退役） · ${current.kernel.slice(0, 12)}` ``，账号处于历史 V1 时单选组未选中 V2，管理员勾选 `1.5.20 V2（交互终端）` 并保存即可显式热切到 V2。
  - 移除或更新 `Accounts.vue:2157` 中的“V1 沿用原设置。”冗余提示。
- 数据库与迁移：**无新表、无新索引、无数据库迁移**。

---

### 4. 并发、超时与失败回滚路径

1. **存量 V1 账号的端到端迁移闭环（避免升级后卡死）**：
   - **已停止的 V1 环境**：下次 `transport(..., wake=True)` 唤醒时，`request_kernel()` 自动将其收敛至 `DEFAULT_KERNEL`（V2），`saved_kernel != current_kernel` 触发干净清理旧容器并按 V2 重建。
   - **运行中的 V1 环境**：
     - 平台滚动更新（`system_updates.py` -> `rollout_account`）在停旧容器前先调 `verify_rebuild_kernel()`，由 `request_kernel()` 预检并准备目标镜像中的 V2 内核，排空旧容器后以 V2 重建；
     - 若控制面更新后尚有个别运行中容器停留在旧 V1 配置，其新请求会被 `account-sender`（`controller_identity`）及 `agy_environment.transport()` 拒绝，避免误走 V1；管理员在账号编辑页勾选 `1.5.20 V2（交互终端）` 保存，或触发环境重建，即可经 `switch_lease`/`force_switch_lease` 排空并热切/重建至 V2。
   - **升级前存在未完成 `preset: '1.5.20-v1'` 待切记录**：后台 `_agy_kernel_reconcile_loop()` 调用 `agy_kernel_selection.reconcile()`，先 `recover_switch_lease()` 释放旧排他租约（防止租约泄漏把账号永久锁死），再原子落盘 `error: RETIRED_KERNEL_ERROR`。
   - **跨节点迁移（`agy_node.py:359,379`）**：目标节点导入原 V1 环境归档时，`verify_candidate()` 仍可核对归档中旧 V1 文件完整性，随后 `transport(..., selected_kernel=v1_id)` 经 `request_kernel()` 自动在目标节点收敛至 `DEFAULT_KERNEL`（V2），幂等重试时 `saved_kernel == current_kernel == DEFAULT_KERNEL` 不冲突。
2. **并发与原子写入**：
   - 所有内核切换与待切收口继续复用既有 `UPDATE_GATE.admission('agy-kernel')` + `environment_lock(environment_id)` + 网关排他租约（`switch_lease` / `force_switch_lease`）与 `atomic_json` 落盘，不引入新锁或新状态机。
3. **版本回退路径**：
   - 因本轮保留 `agy-1.5.9`、镜像标签发射值 `agy,agy_tui` 与全部数据库列，若新版本上线异常，宿主机 `system-updater` 可直接回退至上一发行版（v1.62.0）镜像，零破坏性数据结构不可逆变更。

---

### 5. 真实行为验证计划

1. **确定性登记包重建双跑核验**：
   - 运行两次 `python3 -B -E -S deploy/flower2api/agy_artifact.py prepare-registration --directory <tmp1/tmp2>`，验证两次产出的归档字节数、SHA-256 完全一致且与 `agy_kernel_release.py` 冻结常量一致，包内仅含唯一 V2 内核。
2. **Python 编排与发布门禁单测（真实 SQLite + 真实 tar 归档 + FastAPI TestClient）**：
   - `services/orchestrator/test_agy_kernel_selection.py`：
     - 断言 `POST /api/environments/{id}/agy-kernel` 提交 `preset: '1.5.20-v1'` 被拒绝（422），提交历史 V1 摘要返回 409 `RETIRED_KERNEL_ERROR`；
     - 断言 `stage()` 拒绝 V1 源码目录；
     - 断言存量 `1.5.20-v1` 环境（已停止唤醒、系统升级 `rollout_account`/`verify_rebuild_kernel`、以及**旧版运行镜像上仅登记过 V1 时的管理员首次显式热切 `1.5.20-v2`**（红队 P1-1））均正确收敛至 V2，且目录读取仍能正确展示历史 V1 状态；
     - 断言磁盘遗留 `preset: '1.5.20-v1'` 待切记录在 `reconcile()` 后释放网关租约并落盘 `RETIRED_KERNEL_ERROR`；
     - **旧版→新版→旧版往返测试（红队 P2-2）**：验证 v1.62.0 V1 环境升至本版（收敛为 V2、旧待切落盘退役错误）后，持久化 `sender.json` 与待切文件在回退 v1.62.0 校验逻辑下仍可完整读取并恢复 V2 运行。
   - `services/orchestrator/test_agy_environment.py`、`test_agy_auth.py`、`test_agy_node_migration.py`、`test_agy_capacity.py`：核对仅含 `agy_tui` 与旧 `agy,agy_tui` 两种标签均工作，及跨节点导入 V1 归档自动收敛 V2。
   - `deploy/flower2api/test_agy_artifact.py`（红队 P1-3：同步清理第 136、277、4755 行的 `native` 候选循环与第 7077-7086 行的单 V2 文件数/索引断言）、`test_agy_images.py`、`test_system_agy_probe.py`、`test_system_release.py`：核对单 V2 登记包内容、`manage.inspect_images` 兼容 `agy,agy_tui` 与 `agy_tui`、以及 V2 离线探针（含失败脱敏、首错清理、真实子进程观测、`shutdown` 与 `SIGKILL` 路径）。
3. **Rust 网关与发送器单测**：
   - `services/gateway` 运行 `cargo test --locked`（定向 `agy_runtime`、`agy_contract`、`gemini`、`diagnostics::agy` 等）：
     - 新增测试验证 `controller_identity()` 拒绝 `1.5.20-v1`（`protocol_version == 1`, `source_sha256 == AGY_CANDIDATE_SHA256`）与 `1.5.9`，同时 `AgySenderConfig::validate()` 仍允许解析旧 V1 配置供状态/对账；
     - 更新 `supervisor_fixture()` 为 V2 夹具验证 `reap_idle_supervisor` 与能力位协商。
4. **前端构建与 UI 验证**：
   - `apps/web` 运行 `npm run build` / TypeScript 类型检查；
   - 更新并运行 `deploy/flower2api/verify_agy_accounts_ui.py`（如环境具备 Playwright 则实跑，否则明确标注），核对账号卡历史 `1.5.20 V1（已退役）` / `1.5.9（已退役）` 展示及勾选 `1.5.20 V2（交互终端）` 迁移交互。
5. **写后红队闸口**：
   - 本任务涉及跨层协议、升级收敛与 CI 发布契约，实现完成后必须执行一轮 `ftl red-team --mode diff` 异构只读审查，并同步更新 `.trellis/spec/orchestrator/backend/v3-agy-candidate-and-homoglyph.md`。
