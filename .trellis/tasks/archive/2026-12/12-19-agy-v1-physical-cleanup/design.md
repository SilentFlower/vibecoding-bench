## 技术方案设计：方案 A 第二步 — 物理清理 AGY 1.5.9 制品链、编译层、V1 CRIU 与底层死代码

> 写前只读红队（`rt-mxu2c9ku-95e085`）6 项 P1 与 3 项 P2 已逐条源码复核并全部采纳合入本定稿。

### 1. 现有约束与真实锚点

#### 1.1 涉及模块与真实符号
- **制品与镜像构建链（CI / Docker / 发布门禁）**
  - `.github/actions/flower2api-agy-artifact/action.yml`：移除 `agy159` 缓存与 `prepare` 步骤，仅保留 `prepare-candidate`（官方 `1.5.20` 执行体）。
  - `deploy/flower2api/agy_artifact.py`：移除 `1.5.9` 专属 `TAG`、`ASSET`、`ARCHIVE_BYTES`、`ARCHIVE_SHA256`、`URL`、`_decode()`、`artifact_manifest()`、`export_artifact()`、`prepare()` 及 CLI 子命令 `export` / `prepare`；保留 `prepare_candidate()` 与 `prepare_registration()`。
  - `images/v3/Dockerfile` & `images/v3/Dockerfile.dockerignore`：
    - 移除 `agy-auth/` 白名单、`V3_AGY_AUTH_SHA256`、`COPY agy-auth/ /usr/local/bin/` 与 `/usr/local/bin/agy-1.5.9`（~265 MB）；
    - 移除 `FROM python:3.12-slim-bookworm AS agy-runtime-build` 整个 C 编译阶段（`gcc libc6-dev libssl-dev` 与 `python3 -m agy_runtime.build`）；
    - 在 `account` 镜像阶段以 `--only-binary=:all: --no-deps`（红队 P2-2，杜绝静默退回源码编译）独立安装 `orchestrator/requirements.txt` 中的固定版本 `Pillow==13.0.0` 到 `/opt/v3/python`（V2 `input_media.py:126` 依赖 `PIL.Image`），保留 `agy-tui-requirements.txt`（`pyte` 等），并**原位只读保留** `/opt/v3/python/agy_runtime/resources/system-prompt-homoglyph-v1.json`（`0444`，V2 `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/system_prompt.py:11` 硬编码读取该路径并核验 SHA-256 `5f54c46b6971a51d6199d208afecaa262e792a8a28524c4db48a9bb859106a5f`）；
    - 收紧 `V3_AGY_NATIVE_CANDIDATE_SHA256:V3_AGY_NATIVE_CANDIDATE_BACKENDS` 校验分支为仅接受空（无 AGY 可选构建）或 `f4fd2a6b...:agy_tui`；
    - 账号镜像标签 `vibebench.agy-auth-source-sha256` 与 `vibebench.agy-runtime-source-sha256` 统一绑定 `$V3_AGY_NATIVE_CANDIDATE_SHA256`（`1.5.20`），`vibebench.agy-runtime-1520-candidates` 收缩为 `agy_tui`，移除 `vibebench.agy-criu="1"`。
  - `services/orchestrator/agy_auth.py`（红队 P2-3 合并单暂存）：
    - `CANDIDATE_BACKENDS` 收缩为 `TUI_BACKEND`（`'agy_tui'`）；
    - 合并单执行体暂存：仅保留一次 `stage_native_candidate()` 对 `V3_AGY_NATIVE_CANDIDATE_ASSET`（`agy-1.5.20`）的复制与摘要核验，由该唯一结果衍生 `agy_auth` 与 `agy_native_candidate` 两份兼容清单字段，移除重复的 `stage_auth_asset()` 复制链；
    - 保留只读校验函数 `auth_asset_identity()` 与 `native_candidate_asset_identity()`，同时兼容验收新 `1.5.20` 清单与历史 `1.5.9` 清单读取；
    - `_launch()` 与 `quota()` 移除 `1.5.9` 执行体回退分支，固定执行 `/usr/local/bin/agy-1.5.20`。
  - `deploy/flower2api/manage.py` & `system_release.py`：
    - `manage.py build()` 移除 `agy-auth/` 暂存与 `V3_AGY_AUTH_SHA256` build-arg，单次暂存 `agy-native-candidate/` 并生成统一 `agy_auth` + `agy_native_candidate` 清单字段；
    - `manage.py inspect_images()` 兼容校验新 `1.5.20` 与历史 `1.5.9` 发行清单；
    - 移除 `manage.py:313-315` 与 `system_release.py:157-158` 中对 `observer-c`/`relocation_reclaim.so`/`admission.json` 的忽略特判。
  - `deploy/flower2api/verify_agy_images.py`：
    - `account` 镜像断网探针核对：
      1. `pyte` 可用；
      2. `PIL.Image` 可导入且完成一次真实多帧 GIF 编码/解码（红队 P2-2）；
      3. `/opt/v3/python/agy_runtime/resources/system-prompt-homoglyph-v1.json` 存在且 SHA-256 精确匹配 `5f54c46b...`；
      4. `/usr/local/bin/agy-1.5.20` 与 `/opt/v3/agy-registration/agy-1.5.20-registered-candidates.tar.gz` 长度与 SHA-256 精确匹配；
      5. `/usr/local/bin/agy-1.5.9` 与 `/opt/v3/python/agy_runtime/resources/observer-c` 不存在；
      6. `native_probe`（正常停机 + `--crash`）真实通过。
- **V1 专属 AGY CRIU 清理（红队 P1-4 同步真源端导出，完整保留 CC 2.1.293 CRIU）**
  - 删除 `services/runtime/native/criu/agy.py`、`services/runtime/native/criu/test_agy.py`、`images/v3/criu/agy.py`、`deploy/flower2api/verify_agy_criu_observer.py`。
  - 同步在真源端修改 `services/runtime/native/criu/entry.py`、`services/runtime/scripts/criu/export_bundle.py`、`services/runtime/scripts/criu/package.py` 与 `services/runtime/scripts/criu/test_build.py`（移除 `agy.py`、`AGY_CRIU` 与 `agy is not None` 分支），再通过 `python3 services/runtime/scripts/criu/export_bundle.py` 标准导出入口重建 `images/v3/criu/` 及 `source-manifest.json`，确保双份零漂移且 `controller.py` / `vibebench.native-criu="1"` 原封不动。
  - `services/orchestrator/account_isolation.py`、`native_criu_settings.py`、`agy_capacity.py`：AGY 容器不再检查 `vibebench.agy-criu`，不再套用 root CRIU entrypoint，统一以非特权 `1001:1001` 启动 `/usr/local/bin/account-sender`。
- **`services/orchestrator/agy_runtime/` 物理瘦身（严禁改动 `agy-candidates/tui-1.5.20/`）**
  - **保留**（`control` 生产活跃及共享资源）：`__init__.py`、`capture.py`、`models.py`、`contract.py`、`gemini_contract.py`、`input_media.py`、`progress_prompt.py`、`system_prompt.py`、`tool_schema.py`、`process_memory.py`、`resources/system-prompt-homoglyph-v1.json`。
  - **删除**（100% 仅服务于已退役 `1.5.9` V1 内核）：`source/`（`observer.c`, `relocation_reclaim.c`, `native_schema.h`）、`resources/{cascade-config.json, telemetry-itabs.json}`、`.gitignore`、`build.py`、`kernel.py`、`supervisor.py`、`native_bridge.py`、`capture_bridge.py`、`headless_search.py`、`layer_reader.py`、`queue_reader.py`、`stream_controller.py`、`tool_broker.py`、`image_pool.py`、`gemini_frames.py`、`credentials.py`、`validation.py`、`criu.py`、`safety_egress.py`、`wire_capture.py`、`storage.py`（`agy_kernel.py` 内联轻量 `_digest()` 并使用 `agy_auth.LEGACY_SOURCE_SHA256`）。
  - **测试与发布门禁精确收敛（红队 P1-5 & P2-1）**：
    - `services/orchestrator/test_agy_runtime.py`：**不整文件删除**，仅移除 V1 `Kernel`/`Supervisor`/`NativeBridge`/`SafetyEgress`/`ToolBroker`/`Frames`/`Credentials`/`Criu` 执行用例，保留对共享保留模块（`models.py` 目录/媒体/PNG 能力、`input_media.py` GIF 帧转换、`tool_schema.py` 与 `gemini_contract.py` 规范化）的边界单测；
    - 删除 `services/orchestrator/test_agy_supervisor.py` 与 `deploy/flower2api/verify_agy_prewarm.py`；
    - `deploy/flower2api/verify_release_tests.py` & `test_system_release_speed.py`：从普通用户 `publication` 组移除已删除的 `test_agy_supervisor`，改为纳入不依赖 root `chown` 的 `test_agy_runtime`（精简后共享契约回归），同步更新 `test_system_release_speed.py` 精确列表断言；需要 root `chown` 的 `test_agy_auth`、`test_agy_kernel_selection`、`test_agy_environment` 继续在独立/特权验证路径执行而不破坏普通用户 `publication` 权限边界；
    - `deploy/flower2api/test_agy_artifact.py`：移除旧 `1.5.9` 压缩制品测试及平台旧 `supervisor` 参数项，保留 V2 登记包、V2 监督器与大正文等现役测试；
    - `deploy/flower2api/test_system_agy_probe.py`：改为导入 `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime` 真实 V2 的 `validate_submission`；
    - `services/orchestrator/test_agy_capture.py`：去掉对 `safety_egress`/`wire_capture` 的外部导入，保留 `capture.save_egress` 行为与脱敏验证。
- **编排与跨节点迁移收口（红队 P1-1 & P1-3）**
  - `services/orchestrator/agy_kernel.py`（红队 P1-1）：
    - **保留** `_inventory()` 与 `_receipt(..., verify=True)` 对历史 V1 落盘目录的只读摘要核验（避免存量 V1 账号在 `verify_rebuild_kernel()` 滚动重建或跨节点指纹/导入核验时，因无法验证旧目录在自动收敛到 V2 前提前失败）；
    - 仅清理 100% 不可达的写侧/运行侧死代码：`stage()` 中 `if 'backend' not in metadata:` 分支、`_probe_running()` 中 V1 探针分支（`stage()`、`configured_paths()`、`activate()` 仅允许现役 V2）。
  - `services/orchestrator/cluster_migration_runner.py`、`agy_migration.py` & `apps/web/src/components/runtime/AccountNodeSelector.vue`（红队 P1-3）：
    - `cluster_migration_runner.py:42` 共享 Schema `MigrationStart.version` 正则扩展为 `r'^(2\.1\.[0-9]{1,6}|1\.5\.20|1\.5\.9)$'`（保持 CC 版本限制不变）；
    - `AccountNodeSelector.vue:87` 将 AGY 迁移版本由 `'1.5.9'` 改为 `'1.5.20'`；
    - `agy_migration.py:44` 放行 `request.version in ('1.5.20', '1.5.9')`（首选 `'1.5.20'`，兼容热升级窗口未刷新旧前端页面提交 `'1.5.9'`）；
    - 同步更新 `deploy/flower2api/verify_cluster_ui.py:122` 及 `services/orchestrator/test_agy_node_migration.py` 并在实际 HTTP 路由测试中验证 `'1.5.20'` 与兼容 `'1.5.9'`。
- **网关与发送器死代码清理（红队 P1-6）**
  - `services/gateway/src/service/agy_runtime.rs` & `agy_runtime_unsupported.rs`：
    - 删除 `start_controller()` 中 `!native.is_tui()` 不可达分支（`agy_runtime.supervisor`、`root.join("sessions")`、V1 `identity_matches`、顶层 `AGY_SOURCE_SHA256` 导入、冗余 `backend == "agy_tui" &&` 检查、`AGY_CRIU` 环境变量、`restore_allowed()` 函数与 `restore` 参数）；
    - 删除 `AgyPool::warm()`（双平台同步删除）；
    - 精简 `apply_capacity()`：保留锁、配置读取与 `authorize(&config)?`，V2 返回 `Conflict("AGY V2 环境停止后可调整容量")`，非 V2 直接返回 V1 退役错误（删除不可达的 `controller.query({"type":"capacity", "restore_allowed": ...})`）；
    - 将历史测试使用的 `AGY_SOURCE_SHA256` 移入 `#[cfg(test)]` 模块显式导入，更新 4 处测试调用 `start_controller()` 的签名。
  - `services/gateway/src/service/native_prewarm.rs`：保留 `check_agy()` 前半段（V2 环境首启与 `/internal/status` 观测），删除 661–736 行 V1 `warm_agy()` 死路径（非 `agy_tui` 老容器回报 `state="failed", reason="agy_retired_kernel"`），清理无用字段 `agy_capture_enabled`。
  - `services/gateway/src/service/runtime_transport.rs` & `agy_contract.rs` & `tests/agy_sender_test.rs`：
    - 删除 `PreparedTransport::warm_agy()`、`read_agy_warm_receipt()`、`AgyWarmPreparation` 与 `AgyOperation::Prepare` 死执行分支；
    - 保留 `/internal/agy/warm`（鉴权后直接返回 409 `"AGY V2 随对话按需启动"`）与 `/internal/agy/prepare`（鉴权后直接返回 400 `"AGY V2 按需启动并执行对话请求"`）最小兼容端点，完整保留 `AgyOperation::Generate` 与 `AgyOperation::Search`；
    - 将 `services/gateway/tests/agy_sender_test.rs:96-123,264-283` 的参数拒绝断言迁至真实 `/internal/agy/generate` 入口（红队 P1-6）；
    - **明确保留**：`AgySenderConfig::validate()` 对历史 `protocol_version == 1` 的只读解析（存量老容器停机/状态/取消对账）、`diagnostics/agy.rs` 历史只读投影、`agy_account.rs` 的 `AGY_RETIRED_CAPABILITY_SOURCE = "agy:1.5.9:native"` 老快照自动升级。

#### 1.2 遵循的 `.trellis/spec/` 与线上升级不变量（红队 P1-2 修正）
- `.trellis/spec/orchestrator/backend/v3-agy-candidate-and-homoglyph.md`：
  - V2 单登记包摘要 `d2fa8e41b052e9bf8ef655538f96c7c9d6879d56cd2a7879de533dfee979745b`（232409 字节，唯一内核 `670a3d2a30f19ab044a4907a53d312189a1874907ab61c8d112676458e3e0912`）保持逐字节不变；
  - `/opt/v3/python/agy_runtime/resources/system-prompt-homoglyph-v1.json` 摘要 `5f54c46b6971a51d6199d208afecaa262e792a8a28524c4db48a9bb859106a5f` 保持原位只读。
- `.trellis/spec/platform/deploy/update-agy-delivery-and-quick.md` 与 `deploy/flower2api/SYSTEM-UPDATES.md`（红队 P1-2）：
  - 正常 GHCR 在线拉取路径（`system_update_host.py:verify_images()` + `_verify_build_manifests()`）不校验 `agy_auth` 与 `CANDIDATE_LABEL`，仅校验 `vibebench.agy-runtime-protocol="1"` 与签名 digest；
  - **但离线包路径（`system_update_host.py:642 -> manage.load_bundle -> manage.inspect_images`）、GHCR 拉取失败时的自动 bundle 降级路径，以及宿主机本地运行旧 `manage.py`**，均会执行宿主机固化的旧版 `manage.py` + `agy_auth.py`（硬性要求 `agy_auth.source_version == '1.5.9'`）；
  - **关键运维约束**：`upgrade_system_updater.py` 仅用于 `v1 -> v2` 协议升级，对已有 `v2` 宿主会直接返回 `already-current`（`upgrade_system_updater.py:142-143`）。因此：
    - 已有 `v2` 宿主若需使用离线包或保留 GHCR 失败自动降级 bundle 能力，须按 `deploy/flower2api/SYSTEM-UPDATES.md` 既有的**同协议源码刷新维护流程**，在服务锁与存储锁保护下同步 `SOURCE_FILES`（含 `manage.py`、`agy_auth.py`）；
    - `v1` 宿主继续沿原 `upgrade_system_updater.py` 升级；
    - 独立本地运行 `manage.py` CLI 须使用对应版本源码。

---

### 2. 方案对比（最简基准 vs 完整方案）

| 维度 | 方案 A：一步到位物理清理（推荐基准） | 方案 B：再拆过渡版（先仅改读侧，后删 1.5.9） |
| --- | --- | --- |
| 核心思路 | 本轮直接移除 `/usr/local/bin/agy-1.5.9`、CI 1.5.9 制品链、`agy-runtime-build` C 编译层、AGY CRIU 与底层 V1 死代码，收缩候选标签为 `agy_tui`，合并单执行体暂存，并保持历史 `1.5.9` 清单与存量 V1 环境重建只读兼容。 | 保留 1.5.9 与旧标签再发过渡版，待全部宿主刷新后再开第三轮 PR 物理清理。 |
| 优点 / 风险 | **优点**：立即瘦身 ~265 MB 镜像与 CI 下载/缓存、省去 C 编译层、一次收口全部 V1 债务；零数据库迁移，GHCR 在线更新直接可用，且新版 updater 可加载并整批回退历史发行版。<br>**风险**：已有 v2 宿主在走离线包或 GHCR 自动降级 bundle 前，需先按同协议源码刷新流程同步宿主更新器副本；不支持“旧 `control` + 新 `account`”单侧混跑。 | 本轮拿不到 265 MB 瘦身与去编译层收益，拆分产生额外中间态维护成本。 |
| 取舍结论 | ✅ **推荐**：直接达成第二步物理清理目标，且不引入额外过渡版本或新状态机。 | ❌ **放弃**：过度分期，违背 KISS/YAGNI。 |

---

### 3. 精确契约与数据/接口变更

1. **构建清单 `v3.json` 与资产校验（`agy_auth.py` / `manage.py` / `system_release.py`）**
   - `CANDIDATE_BACKENDS = 'agy_tui'`。
   - `manage.py build` 单次调用 `stage_native_candidate()` 暂存 `agy-native-candidate/`：
     - 有 `V3_AGY_NATIVE_CANDIDATE_ASSET`（或显式 `--agy-candidate-version 1.5.20`）时，写入统一 `1.5.20` 的 `agy_auth` 与 `agy_native_candidate` 两份清单字段（均为 `available=True, source_version='1.5.20', bytes=281662176, sha256=CANDIDATE_SHA256`）并打包单 V2 登记归档；
     - 无资产且未传 `--agy-candidate-version` 时，仅生成 `agy-native-candidate-unavailable` 标记并写入 `agy_auth: {'available': False, 'source_version': '1.5.20', 'sha256': ''}`，省略 `agy_native_candidate`。
   - `auth_asset_identity()` 同时接受新 `1.5.20` 与历史 `1.5.9` 资产记录；`native_candidate_asset_identity()` 要求 `require_auth_asset(builtin)` 通过（兼容新 `1.5.20` 与历史 `1.5.9`）且候选严格匹配 `1.5.20`。
   - `images/v3/Dockerfile` 标签：
     - `vibebench.agy-runtime-1520-candidates`: `agy_tui`（或无 AGY 构建为空串）；
     - `vibebench.agy-auth-source-sha256` & `vibebench.agy-runtime-source-sha256`: `$V3_AGY_NATIVE_CANDIDATE_SHA256`；
     - 移除 `vibebench.agy-criu="1"`；保留 `vibebench.agy-runtime-protocol="1"` 与 `vibebench.native-criu="1"`。
2. **授权运行时（`agy_auth.py`）**
   - `_launch()` 核验账号镜像满足 `TUI_BACKEND in (labels.get(CANDIDATE_LABEL) or '').split(',')` 且 `labels.get('vibebench.agy-auth-source-sha256') in (CANDIDATE_SHA256, LEGACY_SOURCE_SHA256)`，始终执行 `/usr/local/bin/agy-1.5.20`；
   - `quota()` 直接执行 `agy-1.5.20 -p /usage`，移除老 `1.5.9` 镜像回退 `verify()` 分支。
3. **跨节点迁移版本契约（`cluster_migration_runner.py` / `agy_migration.py` / `AccountNodeSelector.vue`）**
   - `MigrationStart.version` 正则扩展为 `r'^(2\.1\.[0-9]{1,6}|1\.5\.20|1\.5\.9)$'`；
   - 前端传 `'1.5.20'`，后端 `AgyMigrationCoordinator.begin()` 放行 `('1.5.20', '1.5.9')`。
4. **发送器内部接口（`services/gateway`）**
   - `/internal/agy/warm`：鉴权后固定返回 `409 Conflict`（`"AGY V2 随对话按需启动"`）；
   - `/internal/agy/prepare`：鉴权后固定返回 `400 Bad Request`（`"AGY V2 按需启动并执行对话请求"`）；
   - `/internal/agy/capacity`：鉴权后 V2 返回 `409 Conflict`（`"AGY V2 环境停止后可调整容量"`），非 V2 返回退役拒绝；
   - `/internal/agy/generate`、`/internal/agy/search`、`/internal/agy/tools`、`/internal/agy/cancel`、`/internal/status` 行为与线协议不变。
5. **持久化存储与数据库迁移**
   - **无新表、无数据库迁移、无列删除**。

---

### 4. 并发、超时与失败回滚路径

1. **存量 V1 环境自动升级不断链（红队 P1-1）**：
   - `agy_kernel._receipt(..., verify=True)` 保留历史 V1 目录的只读文件清点能力，确保滚动更新 `verify_rebuild_kernel()`、跨节点迁移指纹读取与导出/导入在识别旧 V1 身份后可平滑收敛到目标 V2。
2. **容器安全与 CC CRIU 隔离（红队 P1-4）**：
   - AGY 发送器容器统一以非特权 `1001:1001` 启动 `/usr/local/bin/account-sender`，彻底脱离 root CRIU 入口；
   - CC 2.1.293 CRIU 真源与导出产物经 `export_bundle.py` 一致生成，`controller.py` 摘要不变。
3. **升级、降级与回退（红队 P1-2）**：
   - GHCR 正常在线拉取直接升级；已有 v2 宿主如需离线包或 GHCR 自动降级 bundle 通道，先按同协议源码刷新流程同步宿主更新器源码副本；
   - 异常回退需在既有 `system_updater.py:543-550` 历史组合与数据合同约束下整批（`control` + `account`）回退至上一发行版，新版 `auth_asset_identity()` 与 `manage.inspect_images()` 向后兼容历史 `1.5.9` 离线包。

---

### 5. 真实行为验证计划

1. **确定性单 V2 登记包复核**：验证 `agy_artifact.py prepare-registration` 产出仍为 `232409` 字节、SHA-256 `d2fa8e41...`。
2. **CRIU 真源导出与单测**：运行 `services/runtime/scripts/criu/export_bundle.py` 核对 `images/v3/criu/` 一致性，并跑通 `services/runtime/scripts/criu/test_build.py` 与 `services/runtime/native/criu/test_*.py`。
3. **Python 发行门禁与编排回归**：
   - `deploy/flower2api/verify_release_tests.py`（全组并行实跑，含同步更新后的 `test_system_release_speed`、`test_agy_runtime`、`test_agy_artifact`、`test_agy_images`、`test_publication`、`test_system_publish`、`test_system_release`、`test_system_agy_probe` 等）；
   - 定向单测：`test_agy_auth`、`test_agy_kernel_selection`（含存量 V1 滚动重建收敛 V2 与历史组合回退测试）、`test_agy_environment`、`test_agy_capture`、`test_agy_system_prompt`、`test_agy_node_migration`（含 HTTP 路由提交 `'1.5.20'` 与兼容 `'1.5.9'`）、`test_agy_capacity`；
   - 核对 `manage.inspect_images` 同时兼容新 `1.5.20` 镜像/清单与历史 `1.5.9` 离线包回退。
4. **Rust 网关与发送器单测**：
   - `cargo test --locked`（定向 `agy_runtime`、`agy_contract`、`native_prewarm`、`runtime_transport`、`diagnostics::agy`、`agy_account` 及集成测试 `agy_sender_test` 迁至 `generate` 后的参数拒绝回归）+ `cargo check --locked --tests`。
5. **前端构建**：`npm --prefix apps/web run build` 通过；核对 `AccountNodeSelector.vue` 与 `verify_cluster_ui.py`。
6. **写后只读红队与活规范同步**：实现与全部测试通过后执行 `ftl red-team --mode diff` 独立审查，按 `ftl-spec` 原地更新受影响 `.trellis/spec/` 并跑 `ftl spec lint` 确认 0 error。
7. **`[上线后验证]` 项**：
   - CI `v3-build` / `v3-release` 实跑无 `agy-1.5.9` 完整 Docker 构建（验证 `--only-binary=:all:` 安装 `Pillow`、无 `agy.py` 的 `criu-build`、`verify_agy_images.py` 实容器 GIF 解码与离线探针、以及 `verify_database_compatibility.py` 真实旧库演练）；
   - 线上节点 GHCR 升级验证及离线宿主同协议刷新更新器源码后的离线包升级与历史组合整批回退验证。
