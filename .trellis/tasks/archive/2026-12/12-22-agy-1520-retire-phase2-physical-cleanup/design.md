## 技术方案设计：AGY 1.5.20 物理清理与账号镜像瘦身（阶段 2）

### 1. 现有约束与真实锚点
- **前置运维条件已实证达成**：
  - 阶段 1（`12-22-agy-1520-retire-phase1-oauth-161`）已随 `v1.69.0`（`system-ci-51120397646-2`，commit `f93502e29`）正式签名发布；
  - US 线上全集群（本机、`main`、`德国` 节点）已升级至 `v1.69.0` 且全部活跃 AGY 账号已收敛至 `1.6.1-v2`（`11e31eb3...`）；
  - US 宿主机独立平台更新服务 `vibebench-updater-us.service` 已按同协议源码刷新流程原子同步全部 52 个 `SOURCE_FILES` 至 `v1.69.0` 并经 `python3 -I` 隔离加载与私有 Unix socket `/status`、`/releases` 验收通过（包含放宽后的 `agy_auth.py`、`manage.py`、`system_update_host.py`）。
- **涉及模块与真实符号**：
  - 镜像与构建上下文：`images/v3/Dockerfile`（`account` 阶段 `ARG V3_AGY_NATIVE_CANDIDATE_*` / `V3_AGY_NATIVE_161_*`、执行体校验 `RUN case`、`agy-tui-requirements.txt` 安装条件与 `LABEL`）、`images/v3/Dockerfile.dockerignore`（`!agy-native-candidate/agy-1.5.20`）。
  - CI 与制品链：`.github/actions/flower2api-agy-artifact/action.yml`、`.github/workflows/v3-build.yml`、`.github/workflows/v3-release.yml`、`deploy/flower2api/agy_artifact.py`（`_candidate_spec`、`prepare_candidate`、`main`）、`deploy/flower2api/manage.py`（`build`、`inspect_images`、`main`）、`deploy/flower2api/release_ci.py`（`validate_publish_source`）、`deploy/flower2api/system_release.py`（`create_release`）、`deploy/flower2api/system_update_host.py`（`supports_local_rollout`、`_supports_agy_account_rollout`）、`deploy/flower2api/verify_agy_images.py`（`verify_images`）、`deploy/flower2api/verify_agy_runtime.py`（`native_probe`）。
  - 编排与运行过渡清理：`services/orchestrator/agy_auth.py`（`stage_native_candidate`、删除 `stage_native_161_candidate`，保留 `auth_asset_identity` 与 `native_candidate_asset_identity` 历史读侧兼容）、`services/orchestrator/agy_environment.py`（`sender_config`、`transport` 移除 `allow_transitional_1520`）、`services/orchestrator/agy_kernel.py`（`configured_paths` 移除 `allow_transitional_1520`）、`services/orchestrator/agy_runtime/models.py`（更新过期注释）。
  - 测试与文档：`deploy/flower2api/test_agy_artifact.py`、`test_agy_images.py`、`test_publication.py`、`test_system_publish.py`、`test_system_release.py`、`test_system_workflow.py`、`services/orchestrator/test_agy_auth.py`、`test_agy_capacity.py`（顺手修复阶段 1 遗留旧标签夹具导致 7/7 报错）、`test_agy_environment.py`、`deploy/flower2api/SYSTEM-UPDATES.md`、`deploy/flower2api/README.md`、`.trellis/spec/platform/deploy/update-agy-delivery-and-quick.md`、`.trellis/spec/orchestrator/backend/v3-agy-candidate-and-homoglyph.md`。
- **遵循的 `.trellis/spec/` 不变量**：
  - `.trellis/spec/platform/deploy/update-agy-delivery-and-quick.md`：刷新过宿主源码的阶段 1 宿主更新器（`v1.69.0`）通过 `manage.py::inspect_images()` 与 `agy_auth.py::auth_asset_identity()` 同时支持在线 GHCR 与离线 `v3-images.tar.gz` 加载纯 `1.6.1` 清单；`system_release.py` 只要 `candidate_161` 存在仍将 `REGISTRATION_SHA256` 计入账号 `content_sha256`。
  - `.trellis/spec/orchestrator/backend/v3-agy-candidate-and-homoglyph.md`：历史 `1.5.20`/`1.5.9` 盘面、回执与账本继续保持只读兼容；新发行零打包 `agy-1.5.20`，`verify_agy_images.py` 在断网只读容器强制断言 `/usr/local/bin/agy-1.5.20` 缺失。
  - **工作区基线与数据库契约保护**：不触碰任何 `deploy/flower2api/system_release.py` 登记哈希的数据库迁移文件；不触碰工作区既有未提交文件。

### 2. 方案对比（最简可行方案 vs 完整方案）
| 维度 | 方案 A：最简可行方案（默认基准，物理瘦身 + 清理阶段 1 过渡代码，保持登记包与目录路径稳定） | 方案 B：额外重命名 `agy-candidates/tui-1.5.20/`、重命名登记归档并重构 `agy_runtime` 内部 4 处版本分支 |
| --- | --- | --- |
| 核心思路 | 物理移除镜像/CI/清单中的 `agy-1.5.20` 与 `V3_AGY_NATIVE_CANDIDATE_*` / `vibebench.agy-runtime-1520-candidates`；收口 `agy_artifact`/`agy_auth`/`manage`/`release_ci`/`verify_agy_images` 为纯 `1.6.1`；清理 `agy_environment`/`agy_kernel` 中的 `allow_transitional_1520` 过渡放行；保持 `agy-candidates/tui-1.5.20/` 与 `REGISTRATION_ARCHIVE` 不动 | 在方案 A 基础上重命名目录与登记归档名、删除 `interactive.py`/`tui_caller_tools.py`/`tui_supervisor.py` 中 `SOURCE_VERSION == '1.5.20'` 判断并重建新哈希登记包、批量改写 60+ 处测试/规范路径 |
| 改动范围 | `Dockerfile`、`Dockerfile.dockerignore`、CI 3 文件、部署 5 文件、编排 4 文件及对应单测与文档（约 18~20 个文件） | 额外改动 `agy-candidates/tui-1.5.20/**` 全目录迁移、`agy_kernel_release.py`、50+ 处 `test_agy_artifact.py` 与多份 V2 单测及运维文档 |
| 优点 / 风险 | 达成完整 **281 MB** 镜像瘦身与纯 `1.6.1` 交付；`1.6.1-v2` 登记包哈希 `11e31eb3...` 保持零波动零回归风险，且 `account.content_sha256` 因 `Dockerfile`、`agy_auth` 切 `1.6.1` 与移除 `agy_native_candidate` 必然变化触发全集群换版 | 无额外体积收益（被改 4 处判断仅 ~200B 且因 `adapter.json` 固定 `source_version=1.6.1` 在生产恒不触发）；强行变更登记包哈希和目录名引入大量测试/文档 churn 与无收益回归面 |
| 取舍结论 | ✅ 推荐采用（严格遵循 KISS / YAGNI 与最小 diff） | ❌ 放弃（零额外瘦身收益却显著放大回归与 churn 风险） |

### 3. 精确契约与数据/接口变更
1. **无数据库迁移 / 无新表 / 无新配置开关**。
2. **Dockerfile 与镜像标签契约（`images/v3/Dockerfile` & `Dockerfile.dockerignore`）**：
   - `Dockerfile.dockerignore` 移除 `!agy-native-candidate/agy-1.5.20`。
   - `Dockerfile` `account` 阶段：
     - 移除 `ARG V3_AGY_NATIVE_CANDIDATE_SHA256`、`ARG V3_AGY_NATIVE_CANDIDATE_BACKENDS`；仅保留 `ARG V3_AGY_NATIVE_161_SHA256=""`、`ARG V3_AGY_NATIVE_161_BACKENDS=""`。
     - `RUN case "$V3_AGY_NATIVE_161_SHA256:$V3_AGY_NATIVE_161_BACKENDS"`：
       - `:`（禁用 AGY）：校验 `test -f /usr/local/bin/agy-native-candidate-unavailable && test ! -e /usr/local/bin/agy-1.5.20 && test ! -e /usr/local/bin/agy-1.6.1`；
       - `93a2c733b736b700109b4efe9455e553fd97727d69f3dd3974cda0229b899a57:agy_tui`（启用 AGY）：校验 `test ! -e /usr/local/bin/agy-1.5.20`、`stat -c %s /usr/local/bin/agy-1.6.1 = 369959912`、`sha256sum -c` 与 `chmod 755`。
     - `/tmp/agy-tui-requirements.txt` 安装门控从 `if [ -n "$V3_AGY_NATIVE_CANDIDATE_BACKENDS" ]` 改为 `if [ -n "$V3_AGY_NATIVE_161_BACKENDS" ]`。
     - `LABEL`：移除 `vibebench.agy-runtime-1520-candidates`；`vibebench.agy-runtime-source-sha256` 与 `vibebench.agy-auth-source-sha256` 均绑定 `$V3_AGY_NATIVE_161_SHA256`；保留 `vibebench.agy-runtime-161-candidates=$V3_AGY_NATIVE_161_BACKENDS`。
3. **CI、构建与发布清单契约**：
   - `.github/actions/flower2api-agy-artifact/action.yml`：调用 `python3 deploy/flower2api/agy_artifact.py prepare-candidate --version 1.6.1 --directory "$RUNNER_TEMP/agy-candidates"`，仅写入 `V3_AGY_NATIVE_161_ASSET`。
   - `.github/workflows/v3-build.yml` 与 `v3-release.yml`：`manage.py build --agy-candidate-version 1.6.1 ...`。
   - `deploy/flower2api/agy_artifact.py`：移除 `1.5.20` 归档常量与分支；`prepare_candidate(..., version=CANDIDATE_161_VERSION)` 与 CLI `--version` 仅接受 `'1.6.1'`（传入 `'1.5.20'` 或 `'all'` 报错退出）。
   - `services/orchestrator/agy_auth.py`：
     - `stage_native_candidate(destination: Path, version: str | None = None, *, source: str | None = None) -> tuple[dict, dict | None]` 收口为单 `1.6.1` 暂存函数（读取 `V3_AGY_NATIVE_161_ASSET`，仅接受 `version in (None, '1.6.1')`，未提供输入且 `version is None` 时写入 `agy-native-candidate-unavailable` 并返回 `({'available': False, 'source_version': '1.6.1', 'sha256': ''}, None)`，提供输入时核验 `agy-1.6.1` 并返回 `(asset_161, asset_161)`），删除冗余的 `stage_native_161_candidate`。
     - **读侧历史兼容完整保留**：`auth_asset_identity()` 仍支持 `('1.6.1', '1.5.20', '1.5.9')`，`native_candidate_asset_identity()` 仍支持历史 `1.5.20` 清单只读解析，`AgyAuthManager._launch()` 仍兼容旧过渡镜像标签，`cancel()`/`exchange()`/`recover()` 仍按持久 `state['source_version']` 读历史槽位。
   - `deploy/flower2api/manage.py`：
     - `build()` 单次调用 `agy_auth, candidate_161 = stage_native_candidate(...)`，`if candidate_161:` 调用 `prepare_registration`；Docker 构建仅传 `V3_AGY_NATIVE_161_SHA256` / `V3_AGY_NATIVE_161_BACKENDS`；生成清单含 `agy_auth`（`1.6.1`）与 `agy_native_161_candidate`，**不再写入 `agy_native_candidate`**；CLI `--agy-candidate-version` choices 收口为 `('1.6.1',)`。
     - `inspect_images()` 完整保留对纯 `1.6.1` 新清单与历史 `1.5.20`/`1.5.9` 清单的兼容校验。
   - `deploy/flower2api/release_ci.py`：`validate_publish_source(build)` 除 `require_auth_asset(build.get('agy_auth'))` 外，强制要求 `auth['source_version'] == CANDIDATE_161_VERSION` 且 `build.get('agy_native_candidate') is None`，在 GHCR 推送或签名发布前 fail-closed 拦住带 `1.5.20` 过渡字段的新清单。
   - `deploy/flower2api/verify_agy_images.py`：强制要求 `auth['source_version'] == CANDIDATE_161_VERSION` 且 `value.get('agy_native_candidate') is None`；删除 `transitional_check`；在账号镜像断网只读容器探针中显式强制断言 `assert not Path(CANDIDATE_BINARY).exists()`（`/usr/local/bin/agy-1.5.20` 不存在）及 `assert not Path(LEGACY_BINARY).exists()`。
   - `deploy/flower2api/verify_agy_runtime.py`：移除未使用的 `CANDIDATE_BINARY`/`CANDIDATE_BYTES`/`CANDIDATE_SHA256`/`CANDIDATE_VERSION` 导入与 `if version == CANDIDATE_VERSION:` 死分支。
  - `deploy/flower2api/system_update_host.py`（修补写前红队 P1-1）：在 `HostDeployment.supports_local_rollout()` 新增 `_supports_agy_account_rollout(before, after)`——当 `before['account']` 不含 `vibebench.agy-runtime-1520-candidates=agy_tui`（纯 `1.6.1` 镜像）且 `after['account']` 含该标签（历史双执行体目标如 `v1.68.0`）时返回 `False`，强制经同步 `update_environments()` 完成本机账号重建后再开放准入；正向 `v1.69.0 → v1.70.0` 及后续纯 `1.6.1 → 纯 1.6.1` 升级仍返回 `True` 保持零停机快切。
4. **编排层过渡放行清理**：
   - `services/orchestrator/agy_environment.py`：移除 `sender_config()` 的 `allow_transitional_1520` 参数（固定校验 `CANDIDATE_161_LABEL`）及 `transport()` 中 L331–357 的 `transitional_1520` 运行中老容器放行分支；保留 `_preserve_conversation()` 跨二进制清理旧 `upgrade.db` 与 `request_kernel()` 停机/重建自动收敛至 `1.6.1-v2`。
   - `services/orchestrator/agy_kernel.py`：移除 `configured_paths()` 的 `allow_transitional_1520` 参数及 `is_transitional` 分支（只允许 `_is_active_kernel(metadata)`）；保留 `NATIVE_SOURCES` 与 `_inventory()`/`_receipt()` 经 `KNOWN_TUI_SOURCES` 只读解析历史 `1.5.20` 盘面。
   - Rust 网关 `agy_contract.rs`、`agy_runtime.rs`、`diagnostics/agy.rs` 零改动（最小历史回执与诊断只读兼容已于阶段 1 精简完毕）。

### 4. 并发、超时与失败回滚路径
- **阶段 1 宿主更新器升至阶段 2（在线 GHCR 与离线包 `v3-images.tar.gz`）**：
  - 已刷新至 `v1.69.0` 的 `vibebench-updater-us.service` 运行新版 `manage.py::inspect_images()` 与 `agy_auth.py::auth_asset_identity()`，已实证放行 `agy_auth.source_version == '1.6.1'` 且省略 `agy_native_candidate`、仅带 `vibebench.agy-runtime-161-candidates=agy_tui` 的纯 `1.6.1` 镜像；
  - 离线包路径（`manage.py load_bundle` → `inspect_images`）与在线拉取路径（`system_update_host.py::verify_images` + `_require_agy_161_target_support`）均校验通过；
  - `system_release.py` 在 `candidate_161 is not None` 时继续将 `REGISTRATION_SHA256` 计入 `account.content_sha256`，且因 `agy_auth` 切换与移除 `agy_native_candidate`，`account.content_sha256` 与 `v1.69.0` 不同，保证全集群账号容器重建至瘦身后的纯 `1.6.1` 镜像。
- **向下回滚与历史版本重装路径（含写前红队 P1-1 收紧）**：
  - 回滚（`action='rollback'`）至阶段 1（`v1.69.0`）或更早支持 `1.6.1` + Unified OAuth 的历史发行（如 `v1.68.0`）：`rollback` 始终走同步 `update_environments()`，且新版 `manage.py::inspect_images()`、`auth_asset_identity()`、`native_candidate_asset_identity()` 与 `system_release.py` 均保留对历史 `1.5.20` / `1.5.9` 清单的只读校验，回滚链畅通；
  - 经历史版本列表点击「安装」（`action='install'`）重装历史双执行体发行（如 `v1.68.0`）：因 `v1.68.0` 控制端 `agy_environment.py::sender_config()` 仍强校验 `CANDIDATE_LABEL`，若允许后台滚动会导致开放准入后本机纯 `1.6.1` 账号持续返回 503；由 `system_update_host.py::_supports_agy_account_rollout()` 识别“纯 `1.6.1` → 双执行体目标”组合并降级为同步重建，消除 503 窗口（升级阶段 2 后同步刷新独立宿主源码即可生效，且「回退」按钮本身始终同步重建）；
  - 回滚至不含 `1.6.1` / `vibebench.agy-unified-oauth=1` 的更早历史发行：继续由 `system_update_host.py::_require_agy_161_target_support()` 在停服与快照前 fail-closed 拦截。
- **运维前置条件与移除 `allow_transitional_1520` 的精确边界（含写前红队 P2-1 修正）**：
  - 未刷新源码的 `v1.68.0` 旧宿主在**离线包降级路径**（`load_bundle` → `inspect_images` → `auth_asset_identity`）会直接拒收纯 `1.6.1` 清单，但在**在线 GHCR 拉取成功路径**不会触发旧 `auth_asset_identity` 拦截；因此“先升级阶段 1 并将存量账号收敛至 `1.6.1-v2` + 刷新宿主源码”属于硬运维前置条件（US 线上已全部满足）。
  - 若有未经阶段 1 收敛、仍运行 `1.5.20-v2` 容器的旧实例直接在线跨版升级阶段 2，运行中旧 `1.5.20-v2` 容器在后台滚动重建完成前将由 `transport()` 拒绝路由（停机账号与后台滚动重建仍会自动收敛至 `1.6.1-v2`）。本限制保护主路径不再残留双标过渡逻辑。
- **构建与制品原子性**：
  - `agy_artifact.py::prepare_candidate` 与 `agy_auth.py::_stage_executable` 维持既有临时目录 + 双层 SHA-256 校验 + 原子 `os.replace` / 失败立即 `unlink`，下载中断或摘要失配零残留；
  - `manage.py::build` 在未提供 `V3_AGY_NATIVE_161_ASSET`（显式 `--agy-candidate-version 1.6.1`）或传入已退役 `--agy-candidate-version 1.5.20` 时，在打包登记包与执行任何 Docker 命令前立即报错退出。

### 5. 真实行为验证计划
- **部署与制品单测（含 `env -u PYTHONPATH` 复验）**：
  - `deploy/flower2api/test_agy_artifact.py`：验证 `prepare_candidate` 默认与显式 `1.6.1` 双层校验、拒绝 `1.5.20` 与未知版本、CLI 仅写 `V3_AGY_NATIVE_161_ASSET`、单 `1.6.1-v2` 确定性登记包重建一致；
  - `deploy/flower2api/test_agy_images.py`：验证 `verify_agy_images` 强制断言账号容器缺失 `/usr/local/bin/agy-1.5.20`、拒绝带 `agy_native_candidate` 或 `1.5.20` `agy_auth` 的新清单（零容器启动）、`manage.build` 输出纯 `1.6.1` 清单（无 `agy_native_candidate` 与 `V3_AGY_NATIVE_CANDIDATE_*` 构建参数）且缺 `V3_AGY_NATIVE_161_ASSET` 在 Docker 前拒收、`manage.inspect_images` 仍兼容纯 `1.6.1` 与历史 `1.5.20`/`1.5.9` 清单，以及 `HostDeployment.supports_local_rollout` 与 `SystemUpdater` 历史 `install` / `rollback` 路径回归（纯 `1.6.1` 回装双执行体目标同步重建、正向 `v1.69.0 → 纯 1.6.1` 与 `纯 1.6.1 → 纯 1.6.1` 保持滚动快切）；
  - `deploy/flower2api/test_publication.py` & `test_system_publish.py`：以纯 `1.6.1` 清单跑通发布/离线交付测试，并新增负例验证 `validate_publish_source` 在 Docker push 与发布副作用前拒绝 `1.5.20` `agy_auth` 与 `agy_native_candidate`；
  - `deploy/flower2api/test_system_release.py`：验证纯 `1.6.1` 清单生成正式签名发行时 `REGISTRATION_SHA256` 计入 `account.content_sha256`，且历史 `1.5.20`/`1.5.9` 清单仍可只读加载；
  - `deploy/flower2api/test_system_workflow.py`：验证真实 `v3-build.yml`、`v3-release.yml` 与 `action.yml` 仅准备与传入 `1.6.1`、无 `--version all` 与 `--agy-candidate-version 1.5.20`，并对全部 `run` 步骤执行 `bash -n`；
  - `deploy/flower2api/verify_release_tests.py --python .venv/bin/python` 全量发版门禁测试通过。
- **编排器 Python 单测**：
  - `services/orchestrator/test_agy_auth.py`、`test_agy_auth_api.py`、`test_agy_capacity.py`（修复旧标签夹具后 7/7 全绿）、`test_agy_environment.py`（原 `allow_transitional_1520` 用例更新为断言无过渡放行、旧仅 `1.5.20` 镜像直接拒绝）、`test_agy_kernel_selection.py`、`test_agy_node_migration.py`、`test_cluster_environment.py`。
- **Dockerfile 静态与回归守卫**：
  - 在单测中核对 `images/v3/Dockerfile` 与 `Dockerfile.dockerignore` 不再含 `V3_AGY_NATIVE_CANDIDATE_`、`vibebench.agy-runtime-1520-candidates` 或 `!agy-native-candidate/agy-1.5.20`，且 `agy-tui-requirements.txt` 绑定 `V3_AGY_NATIVE_161_BACKENDS`、明确包含 `test ! -e /usr/local/bin/agy-1.5.20`；
  - 真实完整 Docker 镜像构建、镜像体积缩减 ~281 MB 与 `verify_agy_images.py` 实容器断网探针标注 `[CI / 发版实测验收]`。
- **红队审查**：本任务涉及跨层构建、发布门禁与升级兼容，写前执行 1 轮 `ftl red-team --mode design`，实现后执行 `ftl red-team --mode diff` 物理只读跨端审查。
