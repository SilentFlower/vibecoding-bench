## 技术方案设计：AGY 1.5.20 内核逻辑退役（阶段 1）与 OAuth 统一至 1.6.1

### 1. 现有约束与真实锚点
- **涉及模块与真实符号**：
  - 编排与内核：`services/orchestrator/agy_kernel_release.py`（`REGISTRATION_KERNELS`、`PRESET_KERNELS`、`DEFAULT_KERNEL`、`RETIRED_PRESETS`）、`services/orchestrator/agy_kernel.py`（`_inventory`、`_receipt`、`_is_active_kernel`、`filter_active_catalog`、`stage`、`configured_paths`、`request_kernel`）、`services/orchestrator/agy_kernel_selection.py`（`_read`、`state`、`reconcile`、`record_observed_source_version`、`observed_source_version`）、`services/orchestrator/agy_environment.py`（`sender_config`、`_apply_initial_preset`、`transport`、`_preserve_conversation`）、`services/orchestrator/agy_migration.py`（`AgyMigrationCoordinator.begin`、`_preflight`）、`services/orchestrator/cluster_migration_runner.py`（`MigrationStart.version`）、`services/orchestrator/main.py`（删除 `_agy_account_source_version`、精简 `_get_agy_auth_manager`）。
  - 授权与凭据：`services/orchestrator/agy_auth.py`（`ACTIVE_TUI_SOURCES`、`KNOWN_TUI_SOURCES`、`_KNOWN_AUTH_ASSETS`、`auth_asset_identity`、`AgyAuthManager._resolve_source_version`、`_launch`、`start`、`cancel`、`exchange`、`quota`、`verify`、`refresh`、`_refresh_document`、`prepare_import`、`recover`、`handle`）。
  - 网关与发送器：`services/gateway/src/service/agy_contract.rs`（`AGY_REQUEST_VERSION`、`is_active_tui_source`、`is_recognized_tui_source`、`source_version`、`AgySenderConfig::validate`）、`services/gateway/src/service/agy_runtime.rs`（`controller_identity`、`apply_capacity`）、`services/gateway/src/service/diagnostics/agy.rs`（`source`、`owns_tui_attempt`）、`services/gateway/src/service/gemini.rs`（`tui_adapter_revision`、line 20215）、`services/gateway/src/service/oauth_flow.rs`、`services/gateway/src/handler/router.rs`、`services/gateway/src/service/agy_account.rs`。
  - 构建、部署与验收：`deploy/flower2api/agy_artifact.py`（`prepare_registration`）、`deploy/flower2api/manage.py`（`inspect_images`）、`deploy/flower2api/system_release.py`（`account.content_sha256` 纳入 `REGISTRATION_SHA256`）、`deploy/flower2api/system_update_host.py`（`_require_agy_161_target_support`）、`deploy/flower2api/verify_agy_images.py`、`deploy/flower2api/verify_agy_runtime.py`、`deploy/flower2api/verify_agy_native_loopback.py`、`deploy/flower2api/verify_agy_accounts_ui.py`、`deploy/flower2api/verify_cluster_ui.py`、`deploy/flower2api/SYSTEM-UPDATES.md`。
  - 前端：`apps/web/src/api.ts`（`AgyKernelPreset`）、`apps/web/src/components/Accounts.vue`（`agyKernelOptions`、`agyKernelLabel`、`openOAuthFlow`、`generateOAuthUrl`、OAuth 弹窗模板）、`apps/web/src/components/runtime/AccountNodeSelector.vue`、`apps/web/src/components/runtime/environmentLabels.ts`。
- **遵循的 `.trellis/spec/` 不变量**：
  - `.trellis/spec/platform/deploy/update-agy-delivery-and-quick.md`：现网老版宿主 `system_update_host.py` 在切换前用老版 `manage.py::inspect_images()` + 老版 `agy_auth.py::auth_asset_identity()` 验收新发行清单与镜像标签；老版仅接受 `agy_auth.source_version in ('1.5.20', '1.5.9')`，强校验 `vibebench.agy-auth-source-sha256`/`vibebench.agy-runtime-source-sha256` 等于 `agy_auth.sha256`，且在清单带 `agy_native_candidate` 时强校验 `vibebench.agy-runtime-1520-candidates=agy_tui`。
  - `.trellis/spec/orchestrator/backend/v3-agy-candidate-and-homoglyph.md` & `v3-agy-v2-governance-and-recovery.md`：跨二进制升级禁止误用旧二进制检查点；中央与远端节点支持滚动/快切升级窗口；授权与刷新严格遵循单写者与可对账恢复原则。
  - **工作区既有未提交改动隔离**：`agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/{interactive.py,tui_supervisor.py}`、`services/gateway/src/service/gemini.rs`、`services/gateway/src/service/agy_account.rs` 等存在并行 AGY 稳定性修复，本方案零触碰 `agy_runtime/*.py`，并对共享 Rust 文件保持最小无冲突增量。

### 2. 方案对比（最简基准 vs 完整方案）
| 维度 | 方案 A：单版直接物理删除 `agy-1.5.20` | 方案 B：两步退役，本轮执行阶段 1（逻辑退役 + OAuth 全面切 `1.6.1` + 解锁阶段 2）（推荐） |
| --- | --- | --- |
| 核心思路 | 直接删 `Dockerfile` 中 `agy-1.5.20`、CI 下载、过渡标签与全部 `1.5.20` 常量 | 业务/登记包/OAuth/前端全面收口为唯一 `1.6.1`，读侧提前放宽接受纯 `1.6.1` 清单；本版镜像/发射清单暂留 `1.5.20` 兼容底座供现网老 `system_updater` 验收 |
| 改动范围 | 额外改 `Dockerfile`、`.github/actions/flower2api-agy-artifact/action.yml`、`v3-build.yml`、`v3-release.yml` | 仅改编排器、网关、部署校验、前端及测试（不改 `Dockerfile` 与 CI 制品输入） |
| 优点 / 风险 | 一次性减 281 MB，但**实证硬伤**：现网老 `system_updater` 调用老 `manage.py` / `agy_auth.py` 会在升级前直接 `ValueError('AGY 构建制品字段或版本无效')` 拒收新版本，导致无法在线升级 | 严格复刻历史 `713d72fe7` → `9f57db3c1` 退役 `1.5.9` 成功路径；线上零中断平滑升级，业务零调用 `1.5.20`；下一版发布后再执行阶段 2 物理删除即可瘦身 281 MB |
| 取舍结论 | ❌ 因破坏现网在线热升级放弃 | ✅ 采用 |

### 3. 精确契约与数据/接口变更
1. **无数据库迁移 / 无新表 / 无新配置开关**。存量账号的 `usage_data`（含 `oauth_unified`、`initial_kernel_preset`、`capabilities.source = "agy:1.5.20:native"`）与盘面目录（`agy-kernels/<1520-hash>`、`agy-kernel-selections/*.json`、`agy-auth/*/state.json`）均原地兼容。
2. **单 `1.6.1-v2` 登记包与预设契约**：
   - `agy_artifact.py::prepare_registration()` 仅写入 `{'backend': 'agy_tui', 'source_version': '1.6.1'}` 一份候选到 `REGISTRATION_ARCHIVE`（文件名暂保持 `agy-1.5.20-registered-candidates.tar.gz`，避免老运维文档/镜像校验路径突变）。
   - `agy_kernel_release.py`：`REGISTRATION_KERNELS = ('<1.6.1-v2-hash>',)`、`KernelPreset = Literal['1.6.1-v2']`、`PRESET_KERNELS = {'1.6.1-v2': REGISTRATION_KERNELS[0]}`、`DEFAULT_KERNEL = PRESET_KERNELS['1.6.1-v2']`、`RETIRED_PRESETS = frozenset({'1.5.9', '1.5.20-v1', '1.5.20-v2'})`、`RETIRED_KERNEL_ERROR = 'AGY 1.5.20 / V1 / 1.5.9 请求内核已退役，请使用 1.6.1 V2 交互内核'`。
3. **现役源 vs 历史可读源分离（避免存量 `1.5.20` 账号唤醒/对账崩溃）**：
   - `agy_auth.py`：`ACTIVE_TUI_SOURCES` 仅保留 `CANDIDATE_161_VERSION`（`'1.6.1'`）；新增 `KNOWN_TUI_SOURCES`（含 `1.5.20` 与 `1.6.1`）供 `agy_kernel.py` 只读解析历史 `1.5.20-v2` 盘面。
   - `agy_kernel.py`：`_inventory()` 与 `_receipt()` 用 `KNOWN_TUI_SOURCES` 解析历史 `1.5.20-v2` 清单/字节，确保 `catalog()`、`effective_kernel()`、`request_kernel()`、`verify_rebuild_kernel()` 读到存量 `1.5.20-v2` 目录时不抛 `AGY V2 登记版本失配`；随后由 `_is_active_kernel()`（仅认 `ACTIVE_TUI_SOURCES`）判定为非现役，从而在 `stage()` / `configured_paths()` / `_probe_running()` 拦截，并在 `request_kernel()` 自动收敛至 `DEFAULT_KERNEL`（`1.6.1-v2`），校验目标镜像 `CANDIDATE_161_LABEL`。
   - `agy_environment.py`：
     - `sender_config()` 对新镜像强制校验 `CANDIDATE_161_LABEL`；
     - **滚动升级旧运行容器过渡放行（修补 P1-2）**：在 `transport()` 中，**仅当 `previous = compatible_account_origin(runtime, row, gateway_id)` 命中且三角色全在并处于运行态（`all(present)` 且容器运行中）且 `saved_kernel` 为合法历史 `1.5.20-v2` TUI 内核时**，允许该受滚动更新授权的旧镜像容器在后台排队重建期间继续返回原运行绑定（既不从旧镜像硬提新版 `1.6.1-v2` 登记包，也不因配置不等报 503）；一旦停机唤醒、无 `previous` 授权或进入后台滚动重建，立即强制要求 `CANDIDATE_161_LABEL` 并收敛至 `1.6.1-v2`。
     - **跨二进制对话库物理清理（修补 P2-2）**：在共用交接入口 `_preserve_conversation()` 增加 `point.get('source_sha256') == CANDIDATE_161_SHA256` 校验（同时 `transport()` 的 `keep_v2_upgrade` 同步检查 `previous_agy.get('source_sha256') == desired.get('source_sha256')`），从而无论停机唤醒还是后台受管滚动重建（`upgrade=True`），`1.5.20-v2 → 1.6.1-v2` 跨二进制升级均既不复用也不在盘面遗留无用旧 `upgrade.db`，而 `1.6.1-v2 → 1.6.1-v2` 同二进制升级继续完整保留 `upgrade.db` 零丢缓存。
   - `agy_contract.rs` & `agy_runtime.rs`：`AGY_REQUEST_VERSION = "1.6.1"`；**显式保持 `source_version(AGY_CANDIDATE_SHA256) => Some("1.5.20")`（修补 P2-1，防止旧回执在诊断中被误标为 `1.6.1`）**；`is_active_tui_source(digest)` 收紧为仅匹配 `AGY_161_SHA256`，供 `agy_runtime.rs` 的 `controller_identity()` 与 `apply_capacity()` 统一拒绝 `1.5.20`（报错 `AGY 1.5.20 / V1 / 1.5.9 请求内核已退役，请切换或重建为 1.6.1 V2`）；新增 `is_recognized_tui_source(digest)` 匹配 `AGY_CANDIDATE_SHA256 | AGY_161_SHA256`，供中央网关 `diagnostics/agy.rs` 与 `gemini.rs` 在滚动升级窗口内继续识别本机过渡旧容器（及历史只读诊断）上报的 `1.5.20` V2 回执；`AgySenderConfig::validate()` 保持历史 `1.5.9` / `1.5.20` 只读合法性以便对账与重建。
4. **OAuth 与管理链路全面统一至 `1.6.1`**：
   - `agy_auth.py::_resolve_source_version()` 统一返回 `CANDIDATE_161_VERSION`（`'1.6.1'`），删除失效的 `source_version_lookup` 分支与 `main.py::_agy_account_source_version()` 冗余回调链（修补 P2-3 `[BLOAT]`，保留 `AgyAuthManager.__init__` 兼容可选参数或直接精简调用方）；`_launch()` 始终追加 `--no-server`，要求目标账号镜像具备 `CANDIDATE_161_LABEL` 且 `vibebench.agy-auth-source-sha256` 属于 `(CANDIDATE_161_SHA256, CANDIDATE_SHA256, LEGACY_SOURCE_SHA256)`。
   - `agy_auth.py::_KNOWN_AUTH_ASSETS` 新增 `CANDIDATE_161_VERSION`；**同步修复 `deploy/flower2api/system_release.py:238-244`（修补 P1-4）：只要 `candidate is not None or candidate_161 is not None` 即将 `REGISTRATION_SHA256` 纳入 `account.content_sha256`**，确保阶段 2 省略 `agy_native_candidate` 后，仅改 `1.6.1` 登记包仍能正确触发账号镜像换版。
   - **双槽位凭据兼容不变**：`start` / `exchange` 全部走 `agy-1.6.1 --no-server login --no-browser`，落盘 `UNIFIED_TOKEN_PATH` 并显式写 `document['unified'] = True`（单套餐自动选 `1`，无套餐/多套餐/无效授权码精确拦截）；存量老 `consumer` RT（`unified` 缺省或 `False`）在 `refresh` / `prepare_import` 中继续写入普通 `TOKEN_PATH` 由 `agy-1.6.1 --no-server models` 无感刷新，不强制存量账号重授。
   - `verify()` 与 `quota()` 缺省来源版本回落改为 `CANDIDATE_161_VERSION`（`'1.6.1'`）；网关常规刷新遇到存量 `agy:1.5.20:native` 快照时沿用既有 `source_version` 变化检测自动补跑完整核验升至 `agy:1.6.1:native`。
   - 网关 HTTP 契约：
     - `POST /admin/oauth/generate-auth-url`：AGY 新建账号省略 `kernel_preset` 或传 `"1.6.1-v2"` 均统一透传 `"source_version": "1.6.1"`；传 `"1.5.20-v2"` 返回 400（`"初始请求内核预设仅支持新建 AGY 账号的 1.6.1-v2"`）；已有账号重授继续禁止传 `kernel_preset` 并由编排器直接走 `1.6.1` Unified OAuth。
     - `POST /admin/accounts`：`agy_kernel_preset` 仅允许省略或 `"1.6.1-v2"`（拒收 `"1.5.20-v2"`）；新建 AGY 账号首验（`account.id == 0`）统一透传 `"source_version": "1.6.1"`。
     - `GET /admin/runtime/accounts/:id/config`：`initial_kernel_preset` 仅透传 `"1.6.1-v2"`（过滤库中历史 `"1.5.20-v2"`）。
5. **跨节点迁移与前端契约（修补 P1-1）**：
   - `services/orchestrator/cluster_migration_runner.py`：`MigrationStart.version` 正则同步扩展为 `^(2\.1\.[0-9]{1,6}|1\.6\.1|1\.5\.20|1\.5\.9)$`；
   - `services/orchestrator/agy_migration.py`：`AgyMigrationCoordinator.begin()` 接受 `('1.6.1', '1.5.20', '1.5.9')`（兼容升级窗口未刷新旧页）；`_preflight()` 始终携带 `kernel_source_version: '1.6.1'` 核验目标节点支持 `1.6.1`（即使源账号正从 `1.5.20` 迁入收敛）。
   - 前端 `Accounts.vue` / `api.ts` / `AccountNodeSelector.vue` / `environmentLabels.ts`：`AgyKernelPreset = '1.6.1-v2'`；账号页内核选项仅留 `1.6.1 V2（交互终端）`，历史 `1.5.20` 统一展示为 `1.5.20 V2（已退役）` / `1.5.20 V1（已退役）`；OAuth 弹窗移除 AGY「初始请求内核」下拉框并统一提示 `1.6.1` 单套餐自动确认/多套餐或无套餐拦截规则；节点迁移传版本 `'1.6.1'`（同步更新 `deploy/flower2api/verify_cluster_ui.py`）。

### 4. 并发、超时与失败回滚路径
- **升级前在途/遗留 `reconcile` 凭据操作恢复**：
  - `agy_auth.py` 的 `cancel()`、`exchange()`、`recover()` 仍依据 `state.json` 中持久化的 `state.get('source_version') == CANDIDATE_161_VERSION` 决定读取 `UNIFIED_TOKEN_PATH` 还是旧 `TOKEN_PATH`（避免升级前残留的 `1.5.20` 授权对账找不到原落盘文件），读出后再统一交由 `agy-1.6.1` 执行 `verify()`；`refresh()` / `prepare_import()` 的 `recover()` 继续按 `state.get('unified') is True` 选择原槽位。
- **升级前遗留的 `1.5.20-v2` 待切记录**：
  - `agy_kernel_selection.py` 将 `'1.5.20-v2'` 纳入 `RETIRED_PRESETS`，`_read()` 不报错锁死管理页，`state()` 与后台 `reconcile()` 显式标记 `error = RETIRED_KERNEL_ERROR` 并释放既有切换租约，用户可直接点选 `1.6.1-v2` 收口。
- **热升级与整批回滚路径**：
  - 向上升级（老版 → Phase 1）：因镜像与清单暂留 `1.5.20` 过渡执行体及标签，现网老版 `system_updater` 完整通过验收；`REGISTRATION_SHA256` 变更触发账号镜像内容变更，确保本机与远端节点账号容器自动重建并收敛至 `1.6.1-v2`；中央已切至 Phase 1 而本机滚动队列内老 `1.5.20-v2` 容器尚未轮到重建（`compatible_account_origin` 授权）的短窗口内，通过 `transport()` 旧运行容器过渡放行与中央网关 `is_recognized_tui_source` 保持业务不断流；未同步完成的远端 SSH 节点沿既有 `agy_placement.py` 原版本准入保护拦截新请求直至同步收口，只读巡检/历史诊断继续识别其 `1.5.20` 回执。
  - **进入阶段 2（物理移除 `agy-1.5.20`）的前置运维要求（修补 P1-3）**：独立宿主 `system_updater` 运行的是安装时拷贝到本地的源码副本，不会随中央容器升级自动刷新；因此在未来发布阶段 2 纯 `1.6.1` 版本前，生产节点须先完成阶段 1 升级并执行既有同协议宿主更新器源码刷新（`upgrade_system_updater.py`）且通过离线包实测，避免 GHCR 失败降级离线包时旧宿主拒收 `1.6.1` 清单（同步写入 `deploy/flower2api/SYSTEM-UPDATES.md`）。
  - 向下回滚（Phase 1 → 历史版本）：
    - 回滚至上一版含 `1.6.1` + Unified OAuth 的双内核版本：可正常回滚；
    - 回滚至更早不含 `1.6.1` 或不含 `vibebench.agy-unified-oauth=1` 的旧版：`system_update_host.py::_require_agy_161_target_support()` 在停服与快照前拦截报错（同步更新报错文案，不再误导用户“切回 1.5.20 V2”）。
- **并发与资源边界**：
  - `agy_auth.py` 沿用账号锁 + 操作锁双锁与既有超时（生成链接 25s、换码 45s、刷新 45s、额度 35s、核验 20s）及 `finally` 强制回收容器与临时目录，无新增锁顺序变更。
- **行为限制与对用户的影响**：
  - 新建与重授 AGY OAuth 统一走 `1.6.1` Unified 流程后，**无套餐账号或多套餐账号会在换码阶段直接被明确拦截拒绝**（单套餐自动选择 `1` 确认），目的是防止无界面交互下误绑错误套餐导致额度或归属错乱。
  - 账号管理页不再允许新选或切回 `1.5.20-v2`，所有存量 `1.5.20-v2` 账号在升级/唤醒/重建后不可再回退至 `1.5.20` 运行。

### 5. 真实行为验证计划
- **确定性登记包双重重建核验**：执行两次独立 `python3 deploy/flower2api/agy_artifact.py prepare-registration`（清理缓存/不同临时目录），比对归档字节长度、SHA-256 与唯一内核 ID `17937da9bd5221c4634eb1fa882d88ba9cea0c7d3c143e70ce8dc8535417a0ca` 100% 一致。
- **编排器 Python 单测（真实行为与边界）**：
  - `services/orchestrator/test_agy_auth.py` & `test_agy_auth_api.py`：验证全管理操作固定走 `agy-1.6.1 --no-server`、新建/重授 Unified OAuth（含单套餐/多套餐/无套餐/invalid_grant）、存量标准 consumer RT 在 `1.6.1` 下沿普通槽位刷新与导入、升级前遗留 `1.5.20` `reconcile` 恢复读旧槽位并由 `1.6.1` 核验、`auth_asset_identity` 同时接受 `1.6.1` / `1.5.20` / `1.5.9`。
  - `services/orchestrator/test_agy_kernel_selection.py`、`test_agy_environment.py`、`test_agy_node_migration.py`、`test_system_update_retirement.py`：验证 `stage`/`prepare_preset`/`configured_paths` 拒绝 `1.5.20`、历史 `1.5.20-v2` 盘面只读解析与唤醒/重建/迁移自动收敛 `1.6.1-v2`、中央升至 Phase 1 但旧 `1.5.20-v2` 运行容器仍在 `compatible_account_origin` 滚动队列时请求不断流、受管重建与唤醒 `1.5.20 → 1.6.1` 跨二进制均物理不留旧 `upgrade.db`、`1.6.1 → 1.6.1` 保留 `upgrade.db`、遗留 `1.5.20-v2` 待切记录标记退役不锁页、中央过滤远端 `1.5.20` 候选、以及真实 HTTP 路由接受 `version="1.6.1"` 发起 AGY 迁移。
- **部署与验收脚本单测**：
  - `deploy/flower2api/test_agy_artifact.py`、`test_agy_images.py`、`test_publication.py`、`test_system_publish.py`、`test_system_release.py`、`test_system_agy_probe.py`、`test_system_workflow.py`（以 `env -u PYTHONPATH` 复验真实入口）：验证 Phase 1 过渡清单与未来 Phase 2 纯 `1.6.1` 清单均通过 `manage.py::inspect_images()` 与 `system_release`、纯 `1.6.1` 清单修改 `REGISTRATION_SHA256` 必然改变账号 `content_sha256`、`verify_agy_images` 仅跑 `1.6.1-v2` 探针。
- **网关 Rust 单测**：
  - `cargo test` 覆盖 `agy_contract`（`is_active_tui_source` 仅认 `1.6.1`、`is_recognized_tui_source` 兼容 `1.5.20`、`source_version(AGY_CANDIDATE_SHA256) == Some("1.5.20")`）、`agy_runtime`（`controller_identity` 与 `apply_capacity` 拦截 `1.5.20`、`validate` 保留历史读取）、`router` / `oauth_flow` / `agy_account`（拒收 `1.5.20-v2`、默认 `1.6.1-v2`、存量 `agy:1.5.20:native` 常规刷新自动升级 `agy:1.6.1:native`）、`diagnostics::agy`（远端过渡期 `1.5.20` V2 回执正常建档且版本仍显示 `"1.5.20"`）。
- **前端检查**：`apps/web` TypeScript 类型检查与生产构建（`npm run build` / `vue-tsc`），同步更新 `deploy/flower2api/verify_agy_accounts_ui.py`。
- **写后审查**：改动触及跨层协议与升级兼容，实现后须执行 `ftl red-team --mode diff` 物理只读跨端红队审查；真实 Docker 完整镜像构建与 `verify_agy_images.py` 全镜像探针如本地无完整镜像构建输入则明确标注 `[上线后验证 / CI 验收]`。
