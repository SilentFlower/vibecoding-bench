# 技术方案设计：AGY 1.6.1 Unified OAuth（新建 + 重授）与远程压缩提示防截断修复

> 写前只读红队（`rt-mxvbvf3v-6ab516`，Codex）10 条意见（1 P0 + 7 P1 + 2 P2）已全部核实源码并采纳修订。

## 1. 现有约束与真实锚点

### 1.1 真实二进制与现网实证
- **官方 `agy-1.6.1 --no-server login --no-browser` 实测（离线合成 TLS）**：
  - 纯文本 stdout 输出 Google Unified OAuth PKCE URL（`scope=https://www.googleapis.com/auth/flexible-api`，`redirect_uri=https://antigravity.google/oauth-callback`，与 `agy_auth.authorization_url()` 100% 兼容）并提示 `Paste the authorization code (or full callback URL) and press Enter:`。
  - 发送 `<code>\n` 后进入 `Select a plan for <email>:` 与 `Enter plan number (1-<N>, or q to cancel):`：
    - `N == 1` 发送 `1\n` 自然退出 `rc=0`，写入 `.gemini/antigravity-cli/antigravity-oauth-token-unified`（含 `"auth_method": "consumer"`、`"unified": true`）及空标记 `.gemini/antigravity-cli/antigravity-oauth-token-unified-session`。
    - 无套餐 `rc=1` 输出 `Error: no plan found for this account; launch 'antigravity' for other billing options`。
    - 授权码无效 `rc=1` 输出 `Error: token exchange failed: oauth2: "invalid_grant" ...`。
  - 刷新 Unified RT 时，`agy-1.6.1` 读取 `-unified` + `-unified-session` 槽位并显式携带 `scope=cloud-platform+...` 换发标准 consumer AT。
  - AT-only 凭据写入常规 `antigravity-oauth-token` 后，`1.5.20` 与 `1.6.1` 均可直接用于推理及 `verify`/`quota`，**V2 推理凭据链路零改动**。
- **远程压缩提示被 10KB 截断吞掉的实测现场**：
  - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py:2422-2445` 按 `[tool_reminder (~28KB), LAZY_TOOL_HINT (~250B), client_cwd_hint (~700B)]` 拼装 `system_reminder`，总长超过原厂 MCP `MaxOutputBytes = 10240` 时，原厂头尾保留截断会砍掉中段，直接吞掉 `LAZY_TOOL_HINT` 和 `client_cwd_hint`，同时 `delivered_with_reminders()` 误记已投递。

### 1.2 涉及模块与真实符号
- **编排器授权与环境初始化**：
  - `services/orchestrator/agy_auth.py`：`TOKEN_PATH`、`UNIFIED_TOKEN_PATH`、`UNIFIED_SESSION_MARKER`、`native_document`、`SAFE_ERROR_MESSAGES`、`AgyAuthManager.{_read, _resolve_source_version, _launch, start, _start_authorization, exchange, cancel, _refresh_document, refresh, prepare_import, recover, handle}`
  - `services/orchestrator/main.py`：`v3_agy_auth`（安全错误分类 400 透传）
  - `services/orchestrator/agy_environment.py`：`register`、`register_ready`、`transport`（锁内前置应用 `initial_kernel_preset`）
- **网关 OAuth、凭据落库、桥接与运行时配置**：
  - `services/gateway/src/service/runtime_bridge.rs`：`agy_request`（仅对 `exchange` 400 做有界白名单业务错误映射）
  - `services/gateway/src/service/oauth_flow.rs`：`GenerateAuthUrlRequest`、`ExchangeCodeResponse`、`generate_platform_auth_url`、`do_exchange`
  - `services/gateway/src/handler/router.rs`：`CreateAccountRequest`、`create_account`、`runtime_account_config`、`oauth_generate_auth_url`、`oauth_exchange_code`
  - `services/gateway/src/service/agy_account.rs`：`native_document`、`apply_document`、`apply_capabilities`、`probe_agy_account`、`update_agy_fields_locked`
  - `services/gateway/src/store/agy_credentials.rs`：`complete_agy_commit`（拆分 `usage_data` 与 `usage_fetched_at` 写回条件）
- **镜像协议标签与宿主机回滚防护**：
  - `images/v3/Dockerfile`：控制镜像新增 `vibebench.agy-unified-oauth="1"`
  - `deploy/flower2api/system_update_host.py`：`AGY_UNIFIED_OAUTH_LABEL`、`_agy_161_blocked_accounts`、`_require_agy_161_target_support`
- **前端**：
  - `apps/web/src/api.ts`：`OAuthExchangeResult`、`generateAuthUrl`
  - `apps/web/src/components/Accounts.vue`：新建 AGY OAuth 弹窗初始内核选择与创建载荷（不扩散至 `agyUpdateKeys`）
- **V2 Python 内核与确定性登记包**：
  - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py`（紧凑指令前置排序，不额外修改多工具其余回包）
  - `services/orchestrator/agy_kernel_release.py`、`deploy/flower2api/SYSTEM-UPDATES.md`、`deploy/flower2api/test_agy_artifact.py`

### 1.3 遵循的 `.trellis/spec/` 不变量
- `v3-agy-v2-governance-and-recovery.md`：唯一 RT 写者文件锁与可对账 `state.json`；安全错误白名单禁泄授权码/凭据/代理；已登记账号内核版本解析 fail-closed。
- `v3-agy-candidate-and-homoglyph.md` & `update-agy-delivery-and-quick.md`：双 V2 确定性登记包双次核验；回滚不兼容旧版前 fail-closed 拦截。

---

## 2. 方案对比（最简基准 vs 完整方案）

| 维度 | 方案 A：最简可行方案（✅ 推荐） | 方案 B：加库列 + 前端多步选套餐 + 多工具分摊 |
| --- | --- | --- |
| 核心思路 | 复用 `accounts.usage_data` 持久化 `oauth_unified` 与 `initial_kernel_preset`（零 DB 迁移）；`1.6.1` 授权走纯文本 `login --no-browser`，单套餐自动选 `1`、零/多套餐 fail-closed 明确报错；`unified: true` 令牌刷新固定走 `agy-1.6.1` + `-unified` 槽位；压缩补注仅将紧凑指令前置到 `tool_reminder` 之前 | SQLite/PG 双库迁移加列；OAuth 拆四步前端选套餐状态机；多工具分摊修改另一条回包删除 `structuredContent` |
| 改动范围 | 上述 1.2 精准文件集，零新表、零多余抽象 | 额外增加迁移脚本、新 API、前端弹窗状态机及多余 MCP 回包变形 |
| 取舍结论 | ✅ **采纳**（并采纳红队 P2-1 砍掉多工具分摊） | ❌ 过度设计（YAGNI） |

---

## 3. 精确契约与数据 / 接口变更

### 3.1 `agy_auth.py` 槽位、授权与恢复契约
- **槽位与权限**：
  - `UNIFIED_TOKEN_PATH = Path('.gemini/antigravity-cli/antigravity-oauth-token-unified')`、`UNIFIED_SESSION_MARKER = Path('.gemini/antigravity-cli/antigravity-oauth-token-unified-session')`。
  - `_read(path)` 对 `path.name in (TOKEN_PATH.name, UNIFIED_TOKEN_PATH.name)` 校验 `uid == 1001`。
  - `native_document(value)` 允许可选布尔 `'unified'`（非 bool 拒收）。
- **`_resolve_source_version(state, *, document=None)`**：
  1. `kind in ('refresh', 'import')` 且 `(document or {}).get('unified') is True`（或 `state.get('unified') is True`）→ 固定返回 `'1.6.1'`（账号运行时切回 `1.5.20-v2` 仍可正常刷新 Unified RT）。
  2. `state.get('source_version') in ACTIVE_TUI_SOURCES` → 返回冻结版本。
  3. `account_id >= 1`（含已有账号重授 `kind == 'authorization'` 及所有管理探测）→ 经 `source_version_lookup(account_id)` 解析，异常 fail-closed 抛 `ValueError('AGY 账号内核版本待核对')`。
  4. 新建账号（`account_id is None`）且未指定 `source_version` → 返回 `'1.5.20'`。
- **`_launch(...)`**：
  - `document.get('unified') is True` 且 `source_version == '1.6.1'` 且 `kind in ('refresh', 'import')` → 写 `home / UNIFIED_TOKEN_PATH` + 空文件 `home / UNIFIED_SESSION_MARKER`（均 `chown 1001:1001`, `0600`）。
  - 其余路径（含全部 AT-only `verify`/`quota`/`_model_names` 及标准 consumer `refresh`/`import`）→ 剥离副本 `'unified'` 写 `home / TOKEN_PATH`。
- **`start` / `exchange` / `cancel` / `recover`（闭环 P0-1、P1-1、P1-4）**：
  - `handle('start', value)`：`account_id is None` 时允许可选 `'source_version'`（`'1.5.20'` | `'1.6.1'`）；`account_id is not None` 时禁传，按账号当前内核解析（在 `folder.mkdir` 前完成解析，fail-closed 不留脏目录）。
  - `1.6.1` 授权启动：`interactive=False, native_args=['login', '--no-browser']`（实际命令 `['--no-server', 'login', '--no-browser']`，`stdin_open=True, tty=False`）；等待 `authorization_url(screen)` 且出现 `Paste the authorization code`；`exchange` 发送 `code.strip().encode() + b'\n'`。
  - 套餐匹配使用精确转义正则 `r'Enter plan number \(1-(\d+), or q to cancel\):'`（P1-1）；轮询中调用 `container.reload()` 核验退出状态：
    - `N == 1` → 发送 `b'1\n'`；
    - `N > 1` → 发送 `b'q\n'`、停容器、确认未落盘凭据后写 `phase='failed'`，抛 `ValueError('AGY 账号关联多个套餐，暂不支持自动选择')`；
    - 容器在落盘 `UNIFIED_TOKEN_PATH` 前已退出：命中 `no plan found for this account` 写 `phase='failed'` 抛 `ValueError('AGY 账号暂无可用 Antigravity 套餐')`；命中 `invalid_grant` 写 `phase='failed'` 抛 `ValueError('AGY 原生授权码已被拒绝，请重新获取')`；其余未知退出按原 `code_pending` 收口交 `recover` 处理。
  - **显式 `unified` 布尔值（P1-4）**：`exchange()` 与 `recover()`（`kind == 'authorization'`）在构造 `document` 时**始终显式写入 `document['unified'] = (source_version == CANDIDATE_161_VERSION)`**（`1.6.1` 为 `True`，`1.5.20` 为 `False`），保证正常提交、重放与重启后后台对账对降级重授的清标行为 100% 一致。
  - **缺凭据授权解封（P0-1）**：
    - `cancel()`：当 `state['kind'] == 'authorization'` 且 `state['phase'] == 'failed'` 且目标凭据文件不存在时，停容器并置 `phase='cancelled'` 返回 `{'cancelled': True, 'phase': 'cancelled'}`；
    - `recover()`：当 `state['kind'] == 'authorization'` 且非 `completed`、非未交码 `authorizing` 时，先 `self._stop(state)` 确认写者已退出；若目标凭据文件存在则核验落盘并完成提交；若确认不存在（无论确定性 `failed` 还是代理断流/超时未落盘），因授权流程从未消费账号原有 RT，直接调用 `self._retire_locked(folder, identity, account_id, generation)` 返回 `retired: True` 终止证明，让网关立刻恢复 `phase='ready'` 允许重新发起授权，彻底消除永久 `reconcile` 锁死。
  - `_refresh_document(folder, state=None)`：当 `state.get('unified') is True` 或 `state.get('source_version') == '1.6.1'` 时优先读 `UNIFIED_TOKEN_PATH` 并保留 `'unified': True` 及原 `refresh_token`。
  - `handle('verify', value)`：`'account_id' not in value` 且 `quota_only` 不为 `True` 时允许可选 `'source_version'`（新建 `1.6.1-v2` 账号首验）。

### 3.2 网关、环境初始化、宿主机回滚与前端契约
- **错误透传（P1-2）**：
  - `main.py` `v3_agy_auth` 对 `action == 'exchange'` 将白名单内 3 条确定性业务错误返回 HTTP `400` 固定中文 `detail`。
  - `services/gateway/src/service/runtime_bridge.rs` `agy_request` 仅在 `action == "exchange"` 且响应为 `400` 时有界读取 JSON `detail`（≤ 64KB），仅命中 3 条固定白名单文案才映射为 `AppError::BadRequest(detail)`，其余一律维持通用 `ServiceUnavailable`。
- **OAuth 与创建契约（P1-3）**：
  - `GenerateAuthUrlRequest` 新增可选 `kernel_preset: Option<String>`（仅 `platform == Some("antigravity")` 且 `account_id.is_none()` 合法，取值 `"1.5.20-v2"` | `"1.6.1-v2"`）；仅 `"1.6.1-v2"` 透传 `"source_version": "1.6.1"` 给 `agy-auth/start`。
  - `ExchangeCodeResponse` 新增可选 `oauth_unified: Option<bool>`；`router.rs` `oauth_exchange_code` 重授分支显式传入 `"unified": resp.oauth_unified == Some(true)`。
  - `CreateAccountRequest` 新增可选 `agy_oauth_unified: Option<bool>` 与 `agy_kernel_preset: Option<String>`（仅 `antigravity` 合法，创建专属字段不进入 `agyUpdateKeys`）。
  - `agy_account.rs`：
    - `native_document(account)` 在 `account.usage_data["oauth_unified"] == true` 时输出 `"unified": true`；
    - `apply_document(account, value)` 根据 `value.get("unified").and_then(Value::as_bool)` 写入或移除 `usage_data["oauth_unified"]`；
    - `update_agy_fields_locked` 手工替换 `refresh_token` 时清除旧 `oauth_unified`（单纯修改代理保留原 `oauth_unified`）；
    - `apply_capabilities` 保留 `platform_quota`、`oauth_unified`、`initial_kernel_preset`；
    - `probe_agy_account` 对 `account.id == 0 && !quota_only` 且 `initial_kernel_preset == "1.6.1-v2"` 透传 `"source_version": "1.6.1"`。
  - `agy_credentials.rs` `complete_agy_commit`：拆分 `$13`（是否写 `usage_data`：`usage_data != expected.usage_data && (has_capabilities || oauth_unified_changed)`）与 `$15`（是否更新 `usage_fetched_at`：仅当 `capabilities` 实际变化或新落盘时更新），保持单事务 CAS 语义。
- **初始内核落盘（P1-5）**：
  - `runtime_account_config` 为 AGY 账号附加可选 `initial_kernel_preset`。
  - `agy_environment.py` 新增 `_apply_initial_preset(runtime, row, config)`：在 `runtime.environment_lock(row['environment_id'])` 内、**首次 `selection(runtime, row)` 之前**（覆盖 `register_ready`、直接 `register` + `transport` 与上次 `prepare_preset` 失败后的重试），若 `row['generation'] == 0`、无 `sender_container_id`、`selection(runtime, row) is None` 且 `config.get('initial_kernel_preset') == '1.6.1-v2'`，调用 `prepare_preset(runtime, row, '1.6.1-v2')` 并原子写 `runtime/agy-kernel-startup.json`。
- **宿主机回滚防护（P1-6）**：
  - `images/v3/Dockerfile` 控制镜像新增标签 `vibebench.agy-unified-oauth="1"`。
  - `deploy/flower2api/system_update_host.py` 拆分校验：
    - 存在 `1.6.1` 内核/待切/未落实初始预设（仅对尚未写入有效 `sender.json` 或有效 `agy-kernel-startup.json` 且无远端观测的 `initial_kernel_preset='1.6.1-v2'` 账号生效）→ 要求目标 `account` 镜像含 `CANDIDATE_161_LABEL=agy_tui`；
    - 存在 `oauth_unified=true` 账号 → 同时要求目标 `account` 镜像含 `CANDIDATE_161_LABEL=agy_tui` **且** 目标 `control` 镜像含 `vibebench.agy-unified-oauth="1"`，否则 fail-closed 报错并明确提示先切回 `1.5.20 V2` 且在 `1.5.20` 下重授清标。
- **前端（`Accounts.vue` + `api.ts`）**：
  - 新建 AGY 账号的 OAuth 弹窗支持选择「初始请求内核」（默认 `1.5.20-v2`，可选 `1.6.1-v2`），回填 `agy_oauth_unified` 与 `agy_kernel_preset` 至创建表单并在提交/重置时清理。

### 3.3 远程压缩提示防截断（P1-7、P2-1）
- `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py:2422-2432`：
  - 将 `blocks` 组装顺序调整为 **`[client_cwd_hint, LAZY_TOOL_HINT, tool_reminder]`**（紧凑指令前置到 28KB `tool_reminder` 之前，保留单条回包注入，不修改其他工具结果的 `structuredContent`）。
- 重建双内核确定性登记包，更新 `agy_kernel_release.py` 与 `SYSTEM-UPDATES.md`；存量账号按既有策略保留原摘要，管理员在账号编辑页重新点选 `1.5.20-v2` / `1.6.1-v2` 即可切至含本修复的新摘要。

---

## 4. 并发、超时与失败回滚路径

- `start` 解析失败不建目录，网关立即释放 `reauth` 预占；`exchange` 确定性拒收与未知缺凭据退出均可由 `cancel`/`recover-status` 经 `retired: True` 解封，不产生永久 `reconcile`。
- `1.6.1` Unified 账号可随时无损切回 `1.5.20-v2` 推理（续期固定由 `agy-1.6.1` 完成）；在 `1.5.20-v2` 下重新授权后（含重启对账路径）统一清标 `oauth_unified`。
- 宿主机回滚同时校验目标 `account` 镜像 `1.6.1` 执行体标签与目标 `control` 镜像 `vibebench.agy-unified-oauth="1"`，杜绝回滚到旧控制面导致 Unified 账号续期失效。

---

## 5. 真实行为验证计划（已补齐 P2-2）

1. **Python 单元与真实二进制测试**：
   - `services/orchestrator/test_agy_auth.py`：更新旧 `1.6.1` 走 `1.5.20` 授权的反向断言；覆盖 `1.6.1` `login --no-browser` 单套餐自动选 `1`、0 套餐报错、多套餐发 `q\n` 报错、`invalid_grant` 报错、`phase='failed'` 与未知缺凭据退出后 `cancel`/`recover-status` 均正常 `retire` 解封、`unified: true` 凭据在 `1.5.20` 账号上仍路由 `agy-1.6.1` + `-unified`/`-unified-session` 槽位、降级重授在正常与重启恢复路径均输出 `unified=False`；补充真实非 TTY 子进程双输入 (`<code>\n` + `1\n`) 验证。
   - `services/orchestrator/test_agy_environment.py` / `test_agy_kernel_selection.py`：覆盖 `register_ready`、直接 `register` + `transport`、上次 `prepare_preset` 失败重试应用 `initial_kernel_preset='1.6.1-v2'`，且后续改选不被反向覆盖。
   - `deploy/flower2api/test_system_host.py`：覆盖 `oauth_unified=true` 回滚至“有 1.6.1 账号镜像但无 `vibebench.agy-unified-oauth` 控制镜像”被拦、重授清标后放行、以及未落盘 `initial_kernel_preset='1.6.1-v2'` 的判定。
   - `deploy/flower2api/test_agy_artifact.py` & `agy-candidates/tui-1.5.20/services/orchestrator/test_tui_checkpoint_resume.py`：双次确定性双内核登记包重建；验证远程压缩后最终经 `CallerTools.deliver()` 序列化出的 MCP 回包中 `client_cwd_hint`、`LAZY_TOOL_HINT` 严格位于 `tool_reminder` 之前。
2. **Rust 网关测试**：
   - `cargo test --lib -- agy_account:: oauth_flow:: agy_credentials:: handler::router::`：覆盖 `kernel_preset` 校验与透传、`exchange` 400 白名单业务错误透传、创建/重授/重启对账的 `oauth_unified` 持久化与清标、手工替换 RT 清标而换代理保留、`complete_agy_commit` 仅改 `oauth_unified` 不误刷 `usage_fetched_at`。
3. **前端构建**：`npm --prefix apps/web run build`。
4. **写后 Diff 红队**：实施验证完成后执行 `ftl red-team start --mode diff`（最多 2 轮）。
