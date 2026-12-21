# 技术方案设计：AGY 1.6.1 V2 双内核升级（暂留 1.5.20 V2）与演进路线

> 写前只读红队（`rt-mxumf39i-ac1fcc`，Codex）8 条意见（5 P1 + 3 P2）已全部核实源码并采纳修订。

## 1. 现有约束与真实锚点

### 1.1 Step 0 真机实测事实（2026-12-19）
- **官方 1.6.1 执行体身份**：
  - 归档 `agy_cli_linux_x64.tar.gz`：`130,971,707` 字节，SHA-256 `773d7e6bdcd48d5d522e09ffa100b56d3247a95d570f41ad72fe4ce4dd2f963b`（与 GitHub Release digest 一致）。
  - 执行体 `antigravity`：`369,959,912` 字节（比 `1.5.20` 的 `281,662,176` 大 ~88 MB），SHA-256 `93a2c733b736b700109b4efe9455e553fd97727d69f3dd3974cda0229b899a57`。
- **现役 V2 内核零改动兼容实测**（离线合成上游 + US `bot专用` 账号 AT-only 真实 Google 上游）：
  - SQLite 会话库 `PRAGMA user_version = 1`、7 张表 DDL、`trajectory_meta`、`steps` 列及 `step_type` 枚举（`14`/`15`/`132`、`status=3`）与 `1.5.20` 完全一致。
  - PTY 启动/续问/`--resume`（含 `AGY_CLI_AUTO_COMPACT_OVERRIDE` 换进程）、`tui_native_history` 冷导入与 `resume_copy`、Eager/Lazy MCP（>20K 预算 + `read_resource` + `call_mcp_tool` + `resume_tools`）、PNG 附带、Esc 中断、429 错误监听、进程退出零残留全部跑通；真实 Google 上游多轮与 `--resume` 缓存命中率达 72%～81%。
  - 性能基线：冷启动 `0.62s`（`1.5.20` `0.67s`），单进程 RSS `~294–302 MB`（比 `1.5.20` 多 ~31–37 MB），线程数 17（`1.5.20` 21，受 `GOMAXPROCS=4` 封顶）。
- **真机捕获的两个必须解决的缺陷**：
  1. **冷启动 `:listExperiments` 竞态**：`interactive.py:1664-1692`、`1745-1752`、`_resume_seed:1810-1835` 仅等 `READY` 和 `caller.listed(home)`，未等新进程 `cli.log` 写入 `Experiments refreshed after login`。全新 `HOME` 经代理拉取实验标志需 1~3s，首轮抢跑导致 `enable-customization-kind-mcp` 未生效，首轮缺失 `mcp_flowercaller_*`/`call_mcp_tool` 且第二轮突然出现击穿 Prompt Cache。
  2. **`1.6.1` 跨工作区 `upgrade.db` 外存媒体失效**：`1.5.32+` 将上传图片外存至 `brain/<session>/.user_uploaded/uploaded_media_<ts>.png` 并在 SQLite `step_payload` 中写入绝对路径。`agy_environment.py:447-484` 的 `clear_work_copies(upgrade=True)` 仅保留 `upgrade.db` 并删除 `home/`，导致 `1.6.1` 升级交接后历史图片静默降级为 `[image ... at /旧路径/...]` 文本占位，既丢图又泄露容器路径且破坏缓存前缀。

### 1.2 涉及模块与真实符号
- **制品、构建、发行与回退预检**：`deploy/flower2api/agy_artifact.py`、`deploy/flower2api/manage.py`、`deploy/flower2api/system_release.py`（account `content_sha256` 绑定）、`deploy/flower2api/system_update_host.py:1399`（回退预检）、`images/v3/Dockerfile`、`.github/actions/flower2api-agy-artifact/action.yml`、`.github/workflows/v3-{build,release}.yml`、`deploy/flower2api/verify_agy_images.py`、`deploy/flower2api/verify_agy_runtime.py`。
- **编排器**：`services/orchestrator/agy_auth.py`、`services/orchestrator/agy_kernel_release.py`、`services/orchestrator/agy_kernel.py`、`services/orchestrator/agy_environment.py`、`services/orchestrator/agy_migration.py`（保持 `1.5.20` 占位契约，`_preflight` 核对目标节点支持已选内核）、`services/orchestrator/main.py`。
- **V2 Python 内核**：`agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/` 下 `adapter.json`、`adapter.py:installed_revision`、`interactive.py`、`tui_supervisor.py:1619`、`tui_native_history.py:resume_copy`。
- **网关与发送器**：`services/gateway/src/service/agy_contract.rs`、`services/gateway/src/service/gemini.rs:7509,17732`、`services/gateway/src/model/request_diagnostics.rs:470-515`、`services/gateway/src/service/diagnostics/agy.rs:207-255,378`。
- **前端**：`apps/web/src/api.ts:880`、`apps/web/src/components/Accounts.vue:98-100,2189`（`AccountNodeSelector.vue:87` 保持传 `'1.5.20'` 占位版本以遵循迁移契约）。

### 1.3 遵循的 `.trellis/spec/` 不变量与用户已拍板策略
- 见 `.trellis/spec/orchestrator/backend/v3-agy-candidate-and-homoglyph.md` 与 `.trellis/spec/platform/deploy/update-agy-delivery-and-quick.md`：
  - V2 清单须为 `backend=agy_tui`、`protocol_version=2`，模块根与工作根成对绑定 `adapter_revision`；
  - 已选现役 V2 摘要在平台滚动升级时**继续保留原摘要**（`agy_kernel.py:476-488`）；存量 `1.5.20-v2` 账号通过管理页重新选择 `1.5.20-v2` 获取冷启动修复或改选 `1.6.1-v2` 灰度（不做隐式旧摘要自动改写，保留自定义登记能力）；
  - 新建账号/环境默认保持 `1.5.20-v2`；过渡期 `agy_auth.py` 的 OAuth 授权与 `/usage` 额度查询保持固定 `1.5.20`；已退役 `1.5.9` / `1.5.20-v1` 继续硬拦截。

---

## 2. 方案对比（最简基准 vs 完整方案）

### 2.1 Python V2 内核代码组织
| 维度 | 方案 A：共享单份 Python V2 源码 + 双 `adapter.json` 清单（基准） | 方案 B：复制独立 `agy-candidates/tui-1.6.1/` 目录 |
| --- | --- | --- |
| 核心思路 | 保留唯一一份 `agy_runtime` 源码，打包登记归档时分别注入 `1.5.20` 与 `1.6.1` 的 `adapter.json`，生成两个独立 SHA-256 内核目录打入同一归档 | 整目录复制 5000+ 行 Python V2 代码并维护两份 |
| 改动范围 | `adapter.py`、`interactive.py`、`tui_supervisor.py`、`tui_native_history.py`、`agy_artifact.py`、`agy_kernel*.py` | 额外新增整套重复模块与重复单测 |
| 优点 / 风险 | 零代码重复，后续 V2 修复同时惠及两版本；通过双版本单测与断网探针把关 | 物理隔离 `1.5.20`；但过渡期每次修复都要双写同步，极易漂移 |
| 取舍结论 | ✅ **推荐** | ❌ 放弃（过度重复） |

### 2.2 `1.6.1` 跨工作区 `upgrade.db` 外存媒体处理
| 维度 | 方案 A：特征检测 + 干净回落历史重导入（红队简化版，基准） | 方案 B：`_preserve_conversation` 选择性保留 `.user_uploaded/` 子树 |
| --- | --- | --- |
| 核心思路 | `clear_work_copies` 不变（继续彻底删除 `home/`，零凭据残留）；仅在 `upgrade.db` 交接复制时对保留步骤检测 `b'/.user_uploaded/'` 字节特征（不解析路径、不逐个 stat），命中即抛错让 `_resume_checkpoint` 回落标准历史重导入 | 在 `agy_environment.py:_preserve_conversation` 保留 `home/.gemini/antigravity-cli/brain/<session>/.user_uploaded/` 并在 4 代窗外同步清理 |
| 改动范围 | `tui_native_history.py`（~6 行）+ `tui_supervisor.py`（传参） | `agy_environment.py` 目录裁剪与 4 代窗清理逻辑 |
| 优点 / 风险 | 不动 `clear_work_copies` 清零安全边界，无路径解析误判，不丢图不泄露容器路径；唯一代价是**带图会话在 `1.6.1 → 1.6.1` 升级后的首轮会做一次历史重导入（单次缓存未命中）**，纯文本会话与同版本停放/热续仍 100% 保缓存 | 升级后带图会话可保缓存，但扩展了 `home/` 清理安全边界复杂度 |
| 取舍结论 | ✅ **推荐方案 A** | ⏸ 延后至 Roadmap 按需演进 |

---

## 3. 精确契约与数据/接口变更

### 3.1 数据库与持久化状态
- **网关数据库迁移**：**无**。
- **已有 `1.5.20` 环境兼容**：现有 `adapter.json` 为 `{"backend":"agy_tui"}` 缺省映射 `1.5.20`，完全兼容 `_receipt(verify=True)`；存量账号平台滚动升级时维持既有摘要，按需手动重新选择 `1.5.20-v2`（获取冷启动修复）或切换 `1.6.1-v2`。

### 3.2 制品、构建清单、内容身份与镜像标签契约
- **`services/orchestrator/agy_auth.py`**：
  - 保留 `1.5.20` 常量与 `CANDIDATE_LABEL = 'vibebench.agy-runtime-1520-candidates'` 不变；
  - 新增 `CANDIDATE_161_VERSION = '1.6.1'`、`CANDIDATE_161_BYTES = 369959912`、`CANDIDATE_161_SHA256 = '93a2c733b736b700109b4efe9455e553fd97727d69f3dd3974cda0229b899a57'`、`CANDIDATE_161_BINARY = '/usr/local/bin/agy-1.6.1'`、`CANDIDATE_161_LABEL = 'vibebench.agy-runtime-161-candidates'`；
  - 新增 `ACTIVE_TUI_SOURCES` 查表与 `native_161_candidate_asset_identity()`；
  - `stage_native_candidate` 必检 `1.5.20`（`V3_AGY_NATIVE_CANDIDATE_ASSET`），并在提供 `V3_AGY_NATIVE_161_ASSET` 时同批校验暂存 `agy-1.6.1`；清单保留 `agy_auth` 与 `agy_native_candidate`（`1.5.20` 兼容），新增 `agy_native_161_candidate`。
- **`deploy/flower2api/system_release.py`**（采纳 P2-3）：
  - 将已核验的 `agy_native_161_candidate` 摘要纳入 `account` 角色 `content_sha256` 计算，防止缺少 `1.6.1` 与包含双执行体的同源码账号镜像碰撞复用；正式发行（`verify_agy_images.py` / `v3-release.yml`）强制要求双执行体齐备。
- **`deploy/flower2api/agy_artifact.py`**：
  - `prepare-candidate` 支持 `--version {1.5.20,1.6.1,all}`（缺省 `1.5.20` 兼容既有调用；CI Action 传 `--version all` 写入 `V3_AGY_NATIVE_CANDIDATE_ASSET` 与 `V3_AGY_NATIVE_161_ASSET`）；
  - `prepare-registration` 从单份源码连续 `stage` 出 `1.5.20-v2`（`{"backend":"agy_tui"}`）与 `1.6.1-v2`（`{"backend":"agy_tui","source_version":"1.6.1"}`）两个目录，打包入同一确定性归档 `/opt/v3/agy-registration/agy-1.5.20-registered-candidates.tar.gz`。
- **`images/v3/Dockerfile`**：
  - 新增 `ARG V3_AGY_NATIVE_161_SHA256=""`、`V3_AGY_NATIVE_161_BACKENDS=""` 与标签 `vibebench.agy-runtime-161-candidates`；启用时校验 `/usr/local/bin/agy-1.6.1` 精确字节数与 SHA-256，未启用时断言其不存在。

### 3.3 编排、内核登记与跨节点迁移契约
- **`services/orchestrator/agy_kernel_release.py`**：
  - `REGISTRATION_KERNELS = (<1.5.20-v2 摘要>, <1.6.1-v2 摘要>)`
  - `KernelPreset = Literal['1.5.20-v2', '1.6.1-v2']`
  - `PRESET_KERNELS = {'1.5.20-v2': REGISTRATION_KERNELS[0], '1.6.1-v2': REGISTRATION_KERNELS[1]}`
  - `DEFAULT_KERNEL = PRESET_KERNELS['1.5.20-v2']`
- **`services/orchestrator/agy_kernel.py`**：
  - `NATIVE_SOURCES` 扩展纳入 `1.6.1`；`_inventory`、`_receipt`、`_is_active_kernel`、`_is_active_implementation`、`configured_paths`、`prepare_preset`、`_probe_running` 均改为查 `ACTIVE_TUI_SOURCES`：按内核版本检查对应镜像标签（`1.5.20` 查 `1520` 标签，`1.6.1` 查 `161` 标签）与对应 `/usr/local/bin/agy-<ver>`。
- **跨节点迁移契约（采纳 P1-2）**：
  - 前端 `AccountNodeSelector.vue:87` 继续传递 AGY 迁移占位版本 `'1.5.20'`（不破坏 `cluster_migration_runner.py:42` 与 `agy_migration.py:45` 的既有 Schema 校验；实际生效内核摘要已由 `agy_migration.py:69` 的 `observed['kernel']` 冻结）；
  - 在 `agy_migration.py:_preflight` 中核对目标节点账号镜像具备源环境已选内核对应的版本能力标签，避免将 `1.6.1-v2` 账号迁往不含 `1.6.1` 的旧节点。

### 3.4 V2 Python 内核契约
- **`interactive.py`**：
  - `KNOWN_SOURCES = {'1.5.20': (281662176, 'f4fd2a6b...'), '1.6.1': (369959912, '93a2c733...')}`，模块导入时读取同级 `adapter.json` 决定 `SOURCE_VERSION` / `SOURCE_BYTES` / `SOURCE_SHA`；
  - `Terminal.__init__` 注入 `'AGY_CLI_OSC94': 'off', 'AGY_CLI_GRAPHICS': 'off'`；仅当 `SOURCE_VERSION == '1.6.1'` 时给启动命令追加 `'--no-server'`；
  - **统一终端启动等待助手 `_wait_terminal_ready()`（采纳 P1-3）**：抽取按单次 `Terminal` 启动实例执行的等待函数，同时覆盖**普通首启**、**`_resume_seed()` 冷历史导入二次启动**与**附件停滞重启**三条路径；三处启动 `Terminal` 前均记录 `known_logs = _log_names(self.home)` 隔离旧进程日志。在 `self.caller` 存在且 `caller.listed(self.home)` 完成后，仅扫描 `_log_names(self.home) - known_logs` 中新产生的 CLI 日志，以独立子截止 `exp_until = min(until, time.monotonic() + EXPERIMENT_REFRESH_WAIT_SECONDS)`（`EXPERIMENT_REFRESH_WAIT_SECONDS = 8.0`）等待 `b'Experiments refreshed after login'`：
    - 命中立即放行并记录 `diagnostic.observe('experiments_ready_ms')`；
    - 仅 `exp_until` 到期（原请求 `until` 未到期且未 `cancelled`）时记录 `diagnostic.facts['experiments_wait_timeout'] = True` 并优雅放行，不触发 `request_deadline_exceeded`；
    - 原请求 `until` 到期或 `cancelled.is_set()` 照常抛 `request_deadline_exceeded` / `request_cancelled`。
- **`adapter.py:installed_revision`**：同步校验同级 `adapter.json` 的内容摘要与 `kernel.json['files']['adapter.json']` 一致。
- **`tui_supervisor.py:_upgrade_checkpoint:1619`（采纳 P1-5）**：
  - 缺失 `source_sha256`（`saved_source is None`）仅视为历史 `1.5.20` 检查点，仅在 `interactive.SOURCE_VERSION == '1.5.20'` 时接受；`1.6.1` 必须满足 `saved_source == interactive.SOURCE_SHA`，彻底阻断旧 `1.5.20` 历史库跨二进制误入 `1.6.1` 恢复链路。
- **`tui_native_history.py:resume_copy`（采纳 P2-1）**：
  - 新增 `reject_external_media: bool = False`（仅在 `_resume_checkpoint` 处理 `source.name == 'upgrade.db'` 时传入 `True`）；扫描保留步骤 `step_payload` 若包含 `b'/.user_uploaded/'` 字节标记即抛 `ValueError('原生会话含已清理外存媒体')`，使 `_resume_checkpoint` 干净回落到标准客户端历史重导入。

### 3.5 网关、诊断与前端契约
- **`services/gateway/src/service/agy_contract.rs`**：新增 `AGY_161_SHA256`、`AGY_161_VERSION`、`is_active_tui_source(digest)`；`source_version` 支持 `1.6.1`；`AgySenderConfig::validate` 对 `1.6.1` 强制 `binary_path == "/usr/local/bin/agy-1.6.1"`、`protocol_version == 2`、`backend == Some("agy_tui")`、`adapter_revision == Some(id)`。
- **`services/gateway/src/service/gemini.rs`**：`tui_adapter_revision`（`:7514`）与 `:17732` 改用 `is_active_tui_source`。
- **`services/gateway/src/model/request_diagnostics.rs` & `services/gateway/src/service/diagnostics/agy.rs`（采纳 P2-2）**：
  - `source()` 支持 `is_active_tui_source` 并写入真实 `kernel_version` / `source_sha256` / `profile_version`；`owns_tui_attempt()` 精确比对 `envelope["source_sha256"] == context.source_sha256`；
  - `AgyTuiDiagnostic` 新增可选字段 `experiments_ready_ms: Option<u64>` 与 `experiments_wait_timeout: Option<bool>` 并完成事件投影。
- **前端**：`apps/web/src/api.ts` 扩展 `AgyKernelPreset = '1.5.20-v2' | '1.6.1-v2'`；`apps/web/src/components/Accounts.vue` 增加 `1.6.1 V2（交互终端）` 选项并同步自动压缩提示文案。

---

## 4. 并发、超时与失败回滚路径

1. **热切换并发与幂等**：复用 `agy_kernel_selection.py` + `agy_kernel.py` 的环境锁与网关排他租约；`1.5.20 ↔ 1.6.1` 跨二进制切换由 `saved_source` 精确匹配规则自动隔离 `upgrade.db`，走标准历史重导入。
2. **新旧镜像混跑与整批回滚预检（采纳 P1-4，关键限制）**：
   - **保护的利益**：防止把 `1.6.1-v2` 账号调度或回滚到不含 `/usr/local/bin/agy-1.6.1` 的旧批次镜像，避免运行期 503 或旧编排器拒读 `agy-kernel-selections/*.json` 锁死管理页。
   - **实现机制**：在 `deploy/flower2api/system_update_host.py` 切换控制服务前的回退预检中（`prepare_switch`），若目标账号镜像未声明 `vibebench.agy-runtime-161-candidates=agy_tui`，统一扫描**全部 AGY 环境（含运行中与已停止账号）**的 `sender.json`、`agy-kernel-startup.json` 以及 `data/agy-kernel-selections/*.json`；只要任一账号当前选择、首启选择或待切/错误记录指向 `1.6.1-v2`（或 `1.6.1` 摘要），即在停控制面之前提前阻断并返回精确账号清单，让管理员在新控制面下先切回 `1.5.20-v2` 并收口记录后再执行整批回滚。
   - **对用户的具体影响**：
     - 账号容器仍跑在无 `1.6.1` 标签的旧镜像时，切 `1.6.1-v2` 返回 `409`；
     - 存在任意已选/待切 `1.6.1-v2`（含停机）账号时，直接整批回滚至旧版镜像会被预检拒绝，须先将所列账号切回 `1.5.20-v2` 再回滚。
3. **冷启动等待与资源控制**：`_wait_terminal_ready()` 实验等待独立上限 8s，受 `until`/`cancelled` 制约，不死锁离线探针；单 `1.6.1` 进程 RSS ~300 MB，灰度优先在低并发账号观察容器内存水位。
4. **制品下载与登记原子性**：任一执行体校验失败即清理临时目录并退出非零；双内核登记归档通过双次确定性重建核验 SHA-256。

---

## 5. 真实行为验证计划

1. **确定性双内核登记包与 Python 单测**：
   - 双次运行 `agy_artifact.py prepare-registration` 验证双内核归档确定性字节数与 SHA-256；
   - `deploy/flower2api/test_agy_artifact.py`：双 `adapter.json` 加载/篡改拒绝；`_wait_terminal_ready` 覆盖“旧日志已有成功标记（必须隔离不被误判）+ 新进程延迟刷新 + `_resume_seed` 二次启动 + 附件重启 + 实验等待超时降级不误报 deadline”；
   - `agy-candidates/tui-1.5.20/services/orchestrator/test_tui_checkpoint_resume.py`：覆盖旧 `1.5.20` 缺失 `source_sha256` 检查点被 `1.6.1` 拒绝、`1.6.1 → 1.6.1` 经 `clear_work_copies(upgrade=True)` 后纯文本走 `upgrade.db` 而含 `/.user_uploaded/` 带图会话干净回落标准历史重导入（不丢图、无旧容器路径）；
   - `services/orchestrator/test_agy_kernel_selection.py`、`deploy/flower2api/test_agy_images.py`、`test_agy_node_migration.py` 与宿主回退预检单测：覆盖 `1.5.20-v2` / `1.6.1-v2` 预设双选、旧镜像缺 `1.6.1` 标签拒绝、停机 `1.6.1` 账号与错误待切记录阻断旧版整批回滚、跨节点迁移 `1.5.20` 占位+目标节点 `1.6.1` 标签预检、`system_release.py` 账号 `content_sha256` 区分单/双执行体。
2. **Rust 网关单测**：`cargo test` 覆盖 `AgySenderConfig::validate`（`1.6.1` V2 合法、路径错配/V1 拒绝）、`tui_adapter_revision` 双源识别、`diagnostics/agy.rs` 动态版本与 `experiments_ready_ms` / `experiments_wait_timeout` 投影。
3. **前端构建**：`npm run build` 验证零类型错误。
4. **双版本断网镜像探针**：改造 `verify_agy_images.py` 与 `verify_agy_runtime.py` 对 `1.5.20-v2` 与 `1.6.1-v2` 分别完成零模型启动、写前拒绝、正常停机与 `SIGKILL` 物理回收验收。
5. **写后红队门禁**：实施与验证通过后执行 `ftl red-team --mode diff` 异构交叉复审。

---

## 6. AGY 1.6.x 演进 Roadmap（后续分期跟踪）

### P1 — 过渡期后退役 `1.5.20` 时同步落地
1. **`agy_auth.py` 1.6.1 Unified OAuth 授权迁移（查用量/查模型/续期已在本期完成双内核跟随）**：
   - 本期已实现 `quota`（`-p /usage`）、`verify`（LS RPC + `models`）、`refresh`、`prepare_import` 按账号当前生效内核（`1.5.20` ↔ `1.6.1`）自动切换执行体，且网关切换内核后自动补跑一次完整 `verify` 同步能力目录；仅 OAuth 登录授权（`start`/`exchange`）在双内核过渡期保留 `1.5.20` 以保证 consumer 令牌可双向无损回滚。
   - 待淘汰 `1.5.20`、不再需要回切 `1.5.20` 后，再迁移 `1.6.1` Unified OAuth（`1. Continue with Google` / `agy login --no-browser`、`flexible-api` scope、`Select plan` 交互选择、`antigravity-oauth-token-unified` + `-unified-session` 槽位与网关/V2 `unified: true` 凭据持久化）。
2. **物理清理 `1.5.20` 执行体与目录收口**：
   - 灰度稳态后将 `DEFAULT_KERNEL` 切至 `1.6.1-v2`，移除 `/usr/local/bin/agy-1.5.20`（收回 ~281 MB 未压缩 / ~103 MB 压缩镜像体积），并收口 `agy-candidates/tui-1.5.20` 目录命名与迁移占位版本。

### P2 — 值得进一步利用的 `1.5.21～1.6.1` 特性红利与持续注意点
3. **带图会话跨版升级保缓存（按需）**：若线上观测到 `1.6.1 → 1.6.1` 升级时带图会话重导入比例偏高，再落地 2.2 节方案 B（在 `_preserve_conversation` 4 代窗内选择性保留 `.user_uploaded/`）。
4. **Prompt Cache 收益与工具预算调优**：灰度期对比 `1.5.20` 与 `1.6.1` 缓存命中率（`1.5.21` thinking signature 修复、`1.5.27` 64+ 步驱逐修复、`1.6.0` MCP 确定性排序及去除 `Created At:` 时间戳 + 本次冷启动 `:listExperiments` 修复）；结合 `1.5.30` 内置技能移出 20K `CustomizationTokenBudget`，评估是否适度上调 `EAGER_TOKEN_BUDGET`。
5. **上游默认行为注意点**：`1.5.26` 起模型流空闲超时调回 5 分钟；`1.5.31` 起默认 reasoning effort 跟随服务端模型族默认值；`1.6.1` 起 `read_file` 默认去行号前缀并开启全平台多模态读取（V2 `flowercaller` 已 `deny` 原生文件工具，无直接副作用）。
6. **纯媒体无文本输入简化（`1.6.1`）**：原厂支持无文本纯图片提示后，可评估简化纯图请求补占位文本逻辑。
7. **`agy server` + `agy acp` 下一代共享架构预研**：`1.6.1` 的 `agy acp` 已齐备 `session/fork`、每会话隔离 HTTP MCP、原生 Lazy/Eager 元数据、多模态输入及会话级 `AGY_CLI_AUTO_COMPACT_OVERRIDE`，结合 `agy server` 单进程共享，可作为后续压降多并发内存并摆脱 PTY 状态机的中长期架构预研方向。
