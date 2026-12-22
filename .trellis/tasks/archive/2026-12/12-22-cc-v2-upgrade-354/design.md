# 技术方案设计：CC V2 (`tui_v2`) 升级 Claude Code `2.1.354` 并脱离 `BUN_OPTIONS --preload`

## 1. 现有约束与真实锚点

### 1.1 上游与对照研判（Magpie 对比 + `2.1.354` 实证）
- **Magpie Claude 订阅桥对照**（`yetone/magpie` `docs/subsystems/claude-subscription-bridge.md`、`internal/claudecode/preload.go`、`fe2032dc`）：
  - Magpie 采用「纯 PTY + MCP stdio + transcript tail + `BUN_OPTIONS=--preload tap.js`」，未使用 Claude Code 官方 Function Hooks。
  - Claude Code `2.1.339+`（Bun 1.5.0 `BUNAOT01`）内嵌 `--no-env-options` 禁用 `BUN_OPTIONS` 后，Magpie 失去流式增量与 `safeguard_results`，被迫通过 `no-preload` 探针将内置下载版本回退锁死在 `lastLoading = "2.1.337"`（仅用 `statusLine` 为用户自行升级的 `2.1.339+` 做无流式降级）。
- **本仓 CC V2 架构优势与真实 `2.1.354` 离线实测证据**（已对 `/tmp/cc-study-293-354/354/package/claude` 完成离线回环实测，SHA-256 `90de4f327e39b750d9592f5c5254b398f43b5dbc6faa91dc688b7006966ed7e5`）：
  1. **动态链接兼容**：`2.1.354` 为标准动态链接 x86_64 ELF（`ld-linux-x86-64.so.2` + `glibc`），`LD_PRELOAD=tui-connect.so` 实测 100% 接管 `connect()` 系统调用，不受 `--no-env-options` 影响。
  2. **资源占用反降**：交互态峰值 RSS 从 `2.1.321` 的 `220.0 MiB` 降至 `134.2 MiB`（低于 `tui_capacity.py` `TUI_PROCESS_MEMORY = 256 MiB`），线程数从 14 降至 12；虚拟地址空间 `VmSize ≈ 38.7 GiB`（JSC Gigacage 预留，不占 cgroup RSS）。
  3. **Function Hooks 完整可用**：`tui-mod/hooks/session.js` 与受管插件 `tui-direct-mod/hooks/engine.js` 在无 `BUN_OPTIONS` 下全量工作；`$.env.set('CLAUDE_CODE_EXTRA_BODY' / 'ANTHROPIC_BETAS')` 全量生效。
  4. **原生 `TurnUsage` 升级**：`2.1.354` 的 `turn.step` `stop` chunk 与 `TurnStepResult.usage` 原生携带平铺字段 `ephemeral_5m_input_tokens`、`ephemeral_1h_input_tokens`、`model`。
  5. **启动期 3 个 GET 真实流向**：无 `startup-https.cjs` 时，`oauth/profile`、`policy_limits`、`remote managed-settings` 在 `session.start` 之前直接经 `HTTPS_PROXY` 发起不带 `Proxy-Authorization` 的 `CONNECT api.anthropic.com:443`（不经过 `on('http.fetch')`）；若被 403 拒绝会退避重试 5 次（约 18s）并阻塞 Team/Enterprise 启动。
  6. **400/401/429/refusal/断流实测行为**：
     - HTTP `400`（签名错、内容策略拒答、prompt too long）不重试，经 `session.append (door: 'response')` 交付渲染文本（注意该合成消息 `e.message.type === 'assistant'` 但 `e.message.role` 缺省；签名错/策略错在 `turn.step.done` 前触发，`Prompt is too long` 在 `turn.step.done` 后触发）。
     - HTTP `401`/`429` 在 `http.fetch` 即返回状态码、`request-id` 与 `anthropic-ratelimit-unified-*` 头，随后尝试第 2 次 `http.fetch`（被 `engine.js` 单轮许可拦下）。
     - 200 SSE 零块 `refusal`：`stop` chunk 含 `stopReason: 'refusal'`，但 `turn.step.done` 返回 `stopReason: null`。
     - 工具中途断流（`cut_tool`）：`2.1.354` 捕获 `StreamTruncatedError` 后立即触发第 2 次 `http.fetch` 重试（命中 `/direct/permit` 重复认领）。
  7. **2027-01-05 尾斜杠路径变更**：`2.1.354` 内置变更日志声明，经代理或自定义 CA 的付费订阅会话将把部分模型请求发往 `/v1/messages/` 路径前缀。
  8. **Landlock 额外只读路径**：`strace` 显示 `2.1.354`（Bun 1.5.0）启动时读取 `/proc/self/cgroup`、`/proc/self/statm`、`/proc/sys/vm/overcommit_memory`。
  9. **npm 包结构一致**：`@anthropic-ai/claude-code@2.1.354` 的 `bin` 仍为 `{"claude": "bin/claude.exe"}`，经 `cli-version.sh` 安装后 `node_modules/.bin/claude` 解析到真实 ELF。

### 1.2 涉及模块与真实符号
- **账号 V2 运行时（`images/account/`）**：
  - `images/account/tui_guard.c:main`（Landlock `system[]` 只读白名单）
  - `images/account/tui_sender_launch.py`: `_PREVIOUS_MANAGED_DIRECT_HOOK`, `_program_install`, `configured_cli_version`, `_check_direct_policy`, `launch_session`, `supported_cli_versions`
  - `images/account/tui-direct-mod/hooks/engine.js`: `modelURLs`, `register` (`http.fetch`)
  - `images/account/tui-mod/hooks/session.js`: `register` (`session.append` response 捕获错误文本、`turn.step` 在 `/end` 携带 `errorText` 并于重试时清零)
  - `images/account/tui_direct.py`: `MODEL_PATHS`, `DirectModel.{__init__, connect, _connect_startup, _connect_model, close_startup_tunnels, permit, response, resolve_pending_400, pending_error, close_response, interrupted_tool, recoverable_tool}`, `_Projection.{_open, add, finish}`, `_normalize_turn_usage`, `_classify_error_text`
  - `images/account/tui_session.py`: `_Actor.{_monitor, _observe_control_failure, callback, _finish_web_search, abort}`
  - `images/account/tui_websearch.py`: `search_events`
  - `images/account/tui_source.py`: `_model_head`, `handle` (`supported_cli_versions`, `preferred_cli_version`)
- **编排与发行（`services/orchestrator/`、`deploy/flower2api/`）**：
  - `services/orchestrator/tui_direct_version.py`: `DIRECT_CLI_VERSION`, `DIRECT_CLI_SHA256`, `DIRECT_CLI_VERSIONS`（保留 `2.1.321` 摘要）
  - `services/orchestrator/account_runtime.py`: 直发环境固定预装 `2.1.293` / `2.1.321` / `2.1.354` 三版本（复用 `deduplicate_immutable_tree` 去重）
  - `deploy/flower2api/system_release.py`: `GATEWAY_SCHEMA_SOURCES` 登记迁移 #32 源码路径
- **网关、数据库与前端（`services/gateway/`、`apps/web/`）**：
  - `services/gateway/src/model/account.rs`: `TuiCliVersion::{V293, V321, V354}`
  - `services/gateway/src/store/tui_cli_version_354_schema.rs`（迁移 #32）+ `database-migration-registry.json` + `database_migrations.rs` + `store/mod.rs` + `account_store.rs`
  - `services/gateway/src/handler/router.rs`: 创建/编辑账号 `tui_cli_version` 校验
  - `services/gateway/src/service/tui_sender.rs`: `prepare`（核对 `supported_cli_versions` 并回写 `TUI_CLI_PREFERENCE`）、响应头转发 `TUI_OPENING_USAGE_PLACEHOLDER`（覆盖流式与无 token 非流式搜索）
  - `services/gateway/src/service/runtime_transport.rs`: `prepare` 核对 `TUI_CLI_PREFERENCE`
  - `services/gateway/src/service/usage.rs`: `ignore_opening_usage` 支持跳过无真实 token 的 JSON 搜索占位用量（保留 `server_tool_use`）
  - `apps/web/src/api.ts` + `apps/web/src/components/Accounts.vue`: 下拉新增 `2.1.354`

### 1.3 遵循的 `.trellis/spec/` 不变量
- **原厂直连 TLS 不可破坏**：模型与启动 HTTPS 均由原版 CLI 经本机受管 `CONNECT` 直连账号上游代理，不引入中间人解密或自定义 CA。
- **单轮单许可与 fail-closed**：`engine.js`（受管 `appendPlugins` + `sec-default@builtin`）在每笔模型 POST 前必须取得一次性 `/direct/permit` 票据；`tui-guard` + `tui-connect.so` 强制全部 TCP 仅经本会话回环端口出站。
- **WebSearch 真实归属与计量诚实（`service-cc-v2-websearch-and-hardening.md`）**：不得伪造 `srvtoolu_*` ID 或虚报 0 token 真实计量；缺失真实 ID 的工具错误必须 fail-closed 返回 502，无原生 token 计数时标明占位使网关记为未知而非 0。
- **拒答先封禁后回帧**：200 SSE `refusal` 必须携带 `_tui_policy_evidence` 触发 `PolicyRecorder` 持久化封禁。
- **脱敏错误与签名证据边界（`v3-claude-v2-lifecycle.md`）**：上游自由错误文本不得原样回传公网客户端；签名修复须具备明确未截断的 thinking 签名拒绝证据并原子维护全部重试字段。
- **冻结迁移不可改写**：`tui_cli_version_schema.rs`（#19）及历史迁移摘要只读不可改，新结构以 `rollback_mode: "compatible"` 增量追加并在 `system_release.py` 登记。

---

## 2. 方案对比（最简基准 vs 完整方案）

| 维度 | 方案 A：原生 Function Hooks + 有界启动 CONNECT 窗口 + 400 延迟交接 + 兼容覆盖列（默认基准） | 方案 B：本地 TLS MITM 代理截包 + 重建 `accounts` 表改 `CHECK` 约束 |
| --- | --- | --- |
| 核心思路 | `2.1.354` 停止注入 `BUN_OPTIONS`，依托官方 `http.fetch` / `turn.step` / `session.append` + 启动期有界 `CONNECT` 窗口（含回收完成屏障与代理代次复核）+ 本地回环 OTLP `/v1/logs` 精准补齐 400/WebSearch/零块上下文/断流用量 + 不吞空 `omitted` 思考分片 + 迁移 #32 追加兼容列 `tui_cli_version_override` | 在 `tui_direct.py` 内置本地自签 CA 与 `NODE_EXTRA_CA_CERTS` TLS MITM 解密流嗅探 SSE/错误体；在 SQLite 中重建 `accounts` 表修改 #19 `CHECK` 约束 |
| 改动范围 | `images/account/{tui_guard.c,tui_sender_launch.py,tui_direct.py,tui_session.py,tui_websearch.py,tui_source.py,tui-mod/hooks/session.js,tui-direct-mod/hooks/engine.js}`、`services/orchestrator/{tui_direct_version.py,account_runtime.py}`、`deploy/flower2api/system_release.py`、`services/gateway/src/{model/account.rs,store/{mod.rs,tui_cli_version_354_schema.rs,database_migrations.rs,database-migration-registry.json,account_store.rs},handler/router.rs,service/{tui_sender.rs,runtime_transport.rs,usage.rs}}`、`apps/web/src/{api.ts,components/Accounts.vue}` | 除上述外还需引入自签 CA 管理、完整 HTTP/1.1+HTTP/2+SSE MITM 代理引擎，并在外键约束下重建 `accounts` 表及其索引 |
| 优点 / 风险 | **优点**：100% 保持原厂端到端 TLS 指纹（实测开启本地回环 `/v1/logs` 后发往 `/v1/messages` 的请求头与正文字段与关闭时 100% 一致、零额外外网请求）；零新外部依赖；不触碰 `accounts` 外键与冻结迁移；`2.1.293`/`2.1.321` 零回退风险；`2.1.354` RSS 反降 40%。<br>**保留的唯二硬限制（透明说明）**：① `omitted` 思考期间无 `estimated_tokens` 跳动数字（但不再吞空思考分片，客户端首秒即进入 Thinking 转圈计时不断连；签名思考块与 `summarized` 摘要完整交付）；② `WebSearch` 上游工具组件自身返回 `web_search_tool_result_error` 时因官方工具丢失原 `srvtoolu_*` ID 而 fail-closed 返回 502（正常搜索、空结果、零搜索均交付真实 `srvtoolu_*` ID 与本地 OTLP 精确 6 项 token，仅 OTLP 意外缺席时回退未知 token 占位）。流式 `message_start` 仍用占位零用量并前置 `opening_usage_placeholder=True`（权威用量含 5m/1h 由 `message_delta` 交付，异常断流由 OTLP `partial_usage` 或未知占位兜底）。 | **风险**：破坏原厂 TLS 端到端特征并触发自定义 CA 探测与 `--tls-extra-distrusted-keys` 风险；增加高危 MITM 攻击面；SQLite `DROP TABLE accounts` 在 `PRAGMA foreign_keys=ON` 下会级联误删 `gateway_session_bindings` 与 `gateway_account_send_state`，破坏 `rollback_mode: "compatible"`。 |
| 取舍结论 | ✅ **推荐采用** | ❌ **放弃**（破坏 TLS 原生性、引入高危 MITM 与数据库级联风险） |

---

## 3. 精确契约与数据/接口变更

### 3.1 `2.1.354` 脱离 `BUN_OPTIONS --preload` 的 6 项精确替代契约

1. **启动器、多版本与宿主热核兼容（`tui_sender_launch.py` + `tui_guard.c` + `tui_direct_version.py`）**
   - `services/orchestrator/tui_direct_version.py` 导出：
     - `DIRECT_CLI_VERSION = '2.1.354'`
     - `DIRECT_CLI_SHA256 = '90de4f327e39b750d9592f5c5254b398f43b5dbc6faa91dc688b7006966ed7e5'`
     - `DIRECT_CLI_VERSIONS = {'2.1.321': '426c33815ca6645a772f722fbff10dbf2cbdb124a8aeab733c1365dbf8bbf61f', '2.1.354': DIRECT_CLI_SHA256}`
   - `images/account/tui_sender_launch.py`：
     - **旧宿主镜像兼容**：`tui_direct_version.py` 随宿主镜像交付，不随热核 zip 分发。`tui_sender_launch.py` 使用 `getattr(tui_direct_version, 'DIRECT_CLI_VERSIONS', None)` 兼容旧宿主；仅当宿主确实支持目标版本、`/cli/<ver>/.ready` 与摘要核验通过、且当前加载的托管 `engine.js` 摘要为支持 `/v1/messages/` 的新钩子（非旧管理员钩子）时，才由 `supported_cli_versions()` 宣告 `'2.1.354'`！
     - `_program_install(version=None)`：支持 `2.1.293`、`2.1.321`、`2.1.354`；保留旧回执冷恢复（`tui_session.py:3509` 回退 `'2.1.321'`）与单账号秒级回退。
     - `launch_session()`：仅 `cli_version in ('2.1.293', '2.1.321')` 注入 `BUN_OPTIONS="--preload=.../opening-usage.cjs"`；**`2.1.354` 不设置 `BUN_OPTIONS`**。
     - `_PREVIOUS_MANAGED_DIRECT_HOOKS`：追加当前既有 `engine.js` 摘要，保证管理员手工托管策略（使用 `2.1.293`/`2.1.321`）不停服；但未升级到新 `engine.js` 摘要的容器不宣告支持 `2.1.354`。
   - `images/account/tui_guard.c`：在 `system[]` 可选只读列表补充 `"/proc/self/cgroup"`, `"/proc/self/statm"`, `"/proc/sys/vm/overcommit_memory"`（`optional = 1`）。

2. **启动期有界 `CONNECT` 窗口与完成屏障（`tui_direct.py` + `tui_session.py`）**
   - `DirectModel.__init__` 增加：
     - `self.uses_preload = getattr(actor, 'cli_version', None) in ('2.1.293', '2.1.321')`
     - `self.startup_tasks: set[asyncio.Task] = set()`
     - `self.startup_closing = False`（仅用于区分「窗口正在回收/已关」与 `startup_complete` 事件，避免多套冗余布尔状态）
   - **真实生命周期条件**：因 `_Actor.events()`（`tui_session.py:1822`）在拉起 CLI 前已创建 `self.step = WireStep(handle.tools)`，窗口开启条件精确定义为：
     `not self.uses_preload and not self.startup_closing and not actor.startup_complete.is_set() and (actor.step is None or (actor.step.native is None and not actor.step.claimed))`
   - `_connect_startup(http)`：
     - 严格复用既有启动隧道核验逻辑（`tui_direct.py:610-628`）：校验 `http.path == 'api.anthropic.com:443'`、`_startup_claim()`、`_cli_peer(process, http)`，并按 `while True:` 循环读取 `startup_proxy(handle.reservation)`，在锁内二次校验 `_check_startup_claim()` + `current_config()` + 窗口未关闭后才登记当前 `asyncio.Task` 至 `self.startup_tasks` 并进入 `_relay(http, proxy)`。
     - `finally` 中在 `actor.changed` 锁内移除自身并调用 `actor.changed.notify_all()`。
   - **完成屏障 `close_startup_tunnels(timeout)`**：
     - 在 `tui_session.py` 置位 `self.startup_complete.set()` 之前（以及 `DirectModel.permit()` / `actor.abort()` 兜底处）调用：
       1. 锁内将 `self.startup_closing = True`，快照 `tasks = tuple(self.startup_tasks)` 并逐一 `task.get_loop().call_soon_threadsafe(task.cancel)`；
       2. 在同一条件锁上 `wait_for(lambda: not self.startup_tasks, timeout=remaining_startup_budget)`，确保所有启动期保活连接彻底退出 `_relay` 清理完 socket 后，才置位 `startup_complete` 并向 PTY 键入首条 prompt 标记；
       3. 若在启动剩余预算内仍未清空（超时），中止启动（`TimeoutError`），fail-closed 杜绝任何启动期长连接泄漏至模型阶段。

3. **模型 URL 尾斜杠兼容（`engine.js` + `tui_direct.py`）**
   - `engine.js` `modelURLs` 与 `tui_direct.py` `MODEL_PATHS` 统一支持 4 项精确白名单：
     - `https://api.anthropic.com/v1/messages`
     - `https://api.anthropic.com/v1/messages?beta=true`
     - `https://api.anthropic.com/v1/messages/`
     - `https://api.anthropic.com/v1/messages/?beta=true`
   - 非模型子路径（`/v1/messages/count_tokens`、`/v1/messages/batches`、`/v1/messages/evaluate_safeguards`、`/v1/messages/threads/*`）仍严格拒绝。

4. **400 错误分类与 thinking 签名修复同步交接（`session.js` + `tui_direct.py` + `tui_session.py`）**
   - **触发范围**：仅 `not self.uses_preload and status == 400 and getattr(actor, 'web_search', None) is None` 时延迟收口（独立 WebSearch 的 HTTP 400 及所有 `401..599 != 400` 均在 `DirectModel.response()` 立即 `actor.abort(self._model_error(...))`，防止搜索 400 退化成 502 并阻断 401/429 重试）。
   - `DirectModel.response()` 在延迟分支记录 `self.pending_400 = {'step': step, 'request_id': request_id, 'quota_headers': handle.quota_headers, 'original': original}` 并返回 `{}`（`self.http_ok` 仍为 `False`、`step.claimed` 仍为 `True`，阻断任何非修复二次 `http.fetch`）。
   - `session.js`（零新增 HTTP 端点，避免串行等待死锁）：
     - 在 `turn.step` 内维护局部 `stepErrorText = null`（进入 `retryHistory()` 重试时清零）。
     - 在 `on('session.append', { door: 'response' })` 中匹配 `(e.message?.role === 'assistant' || e.message?.type === 'assistant')`；若 `direct && directStep && !e.agentId` 且文本块以 `"API Error: "` 开头，取首个非空文本（限长 4096 字符，并记录 `truncated: text.length > 4096`）存入 `stepErrorText`。
     - 在 `turn.step` 发送 `/end` 时若存在 `stepErrorText`，附带 `errorText` 与 `errorTextTruncated`。
   - `DirectModel.resolve_pending_400(data)`（在 `tui_session.py` `callback('/end', data)` 入口优先处理）：
     - **双路取证（`session.append` 优先 + 本地 OTLP `api_error` 兜底）**：若 `data.get('errorText')` 已带完整文本则零等待使用；若缺失（如 `Prompt is too long` 晚于 `turn.step.done` 追加）且存在 `request_id` 与本地 OTLP 渠道，则在 `actor.changed` 锁内短等最多 `0.35s`（`OTEL_LOGS_EXPORT_INTERVAL=50` 下实测 ~14ms 即到，不阻塞 OTLP 线程）获取绑定同 `request_id` 的 `claude_code.api_error` 记录。
     - **严格签名修复证据判定**：仅当同时满足 ① `original` 非空且存在 `handle.signature_exchange`；② 取证文本未截断（`not errorTextTruncated`）且来自 `session.append`（以 `"API Error: 400 "` 开头）或绑定同 `request_id` 且 `status_code == 400` 的 OTLP `api_error`；③ 提取后的 `message` 严格匹配 `native_signature_repair.rs:148-150`（含 `signature` 且含 `thinking`/`thought_signature` 且含 `invalid`/`corrupt`，且不含 `refusal`）时，构造标准 `ModelResponseError(400, encode({'type':'error','error':{'type':'invalid_request_error','message':message},'request_id':request_id}), source='managed_oauth_http', complete=True, upstream_request_id=request_id, quota_headers=quota_headers)`（保证 `rejected.signature_evidence is not None`）。
     - **锁外交换与原子重试状态**：释放 `actor.changed` 调用 `handle.signature_exchange(original, rejected)`；重获锁后复核 `actor.step is step and actor.claim is handle and not actor.dead.is_set()` 与 `self._current(sending=True)`，成功后**原子维护全部 5 项既有字段**（`retry_attempt`、`original_rejection`、`retry_history`、`history_text`、`request_id = None`）并清空 `pending_400`，返回 `{'repair': True}` 交由 `session.js:retryHistory()` 原地重试。
     - **普通 400 与证据不足回退**：用 `_classify_error_text(errorText, otlp_error=...)` 仅映射固定脱敏分类（`_ERROR_TYPES` / `_ERROR_REASONS` / 白名单 `field` / 白名单 `policy`，绝不回传自由文本），`actor.abort(ModelResponseError(400, sanitized, ...))` 并抛 `DirectRejected`。
   - **首错收敛优先级**：在 `tui_session.py` 的 `/failed`、`_observe_control_failure()` 以及 `abort()` 中，若 `self.direct.pending_400` 尚未消费，优先经 `self.direct.consume_pending_400()` 产出真实 `ModelResponseError(400, ...)`，杜绝控制失败通知或 `/failed` 抢先固化为 502。

5. **本地回环 OTLP `/v1/logs` 观测通道（`tui_sender_launch.py` + `tui_direct.py` + `tui_session.py`）**
   - **安全隔离与洁净边界**：仅 `not self.uses_preload`（`2.1.354`）启用；`DirectModel.__init__` 生成独立随机 `self.otlp_bearer = token_urlsafe(32)`，`launch_session(..., otlp_bearer=...)` 注入：
     - `CLAUDE_CODE_ENABLE_TELEMETRY=1`、`OTEL_LOGS_EXPORTER=otlp`、`OTEL_METRICS_EXPORTER=none`、`OTEL_EXPORTER_OTLP_PROTOCOL=http/json`、`OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:<port>`、`OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer <otlp_bearer>`、`OTEL_LOGS_EXPORT_INTERVAL=50`（保留 `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` 与 `NO_PROXY=127.0.0.1,localhost`）。
   - `_Callback.do_POST` 对 `/v1/logs` 严格校验 `hmac.compare_digest(authorization, "Bearer " + direct.otlp_bearer)` 与 `_cli_peer(actor.process, self)`，只解析 `resourceLogs[].scopeLogs[].logRecords[]` 中带合法 `request_id` 的 `api_request`（提取 `input_tokens`/`output_tokens`/`cache_read_tokens`/`cache_creation_tokens`/`cache_creation_5m_tokens`/`cache_creation_1h_tokens` 并按上限裁剪缓存防内存泄漏）与 `api_error`（提取 `status_code`/`error`/`attempt`），落入 `DirectModel` 后唤醒 `actor.changed.notify_all()`。
   - **实证四项收益**：① `WebSearch` 精确 6 项 token（含 5m/1h）；② 零块 `model_context_window_exceeded` 完整 200 SSE + 精确 6 项 token；③ `Prompt is too long` 等全部 400 精准分类与签名错兜底；④ 中途断流 `abort()` 保留真实 `partial_usage`（`opening_usage() or otlp_usage(request_id)`）。

6. **开场占位用量、`TurnUsage` 5m/1h 分档、`omitted` 空思考分片保活、零块 `refusal`、断流恢复与 `WebSearch` 回退契约**
   - **开场占位用量前置（修复 P1-05）**：
     - `DirectModel.permit()` 仅在 `self.uses_preload` 时清理旁读文件并置 `self.read_opening = True`；`2.1.354`（`not self.uses_preload`）始终保持 `self.read_opening = False`。
     - 由此 `DirectModel.response()` 在 200 SSE 首次 `actor._publish([b': upstream ready\n\n'])` 之前，`handle.opening_usage_placeholder = not (self.read_opening and self.request_id)` 必然为 `True`（`stream=False` 非搜索常规轮不置位），`tui_source.py` 在首包头即发出 `opening_usage_placeholder: true`，断流时网关记为未知用量而非 0。
   - **`omitted` 空思考分片不吞帧**：
     - `_Projection.add()` 在 `kind == 'thinking'` 且 `not self.direct.uses_preload` 时，不再因 `not fragment and count is None` 丢弃 `2.1.354` 发出的真实空思考分片，而是正常 `_start({'type': 'thinking', 'thinking': '', 'signature': ''})` 并发出空 `thinking_delta`，确保客户端第一时间显示 Thinking 状态、启动计时并刷新 `_StreamKeepalive`（`2.1.293`/`2.1.321` 保持原逻辑不变）。
   - **原生 `TurnUsage` 5m/1h 分档**：
     - `_normalize_turn_usage(usage)` 在 `_Projection.add` (`kind == 'stop'`) 与 `_Projection.finish` 将平铺 `ephemeral_5m_input_tokens` / `ephemeral_1h_input_tokens`（合法非负整数且之和等于 `cache_creation_input_tokens`）映射为 `usage['cache_creation']`，并剔除非 Messages 平铺键（`ephemeral_5m_input_tokens`, `ephemeral_1h_input_tokens`, `model`），免去 500ms transcript 轮询。
   - **零块 `model_context_window_exceeded` 与 `refusal`**：
     - `DirectModel.close_response()` 在 `not self.uses_preload` 且 `not self.step.started` 且 `projection.stop == ('model_context_window_exceeded', None)` 且 `payload.get('usage') is None` 时，短等最多 `0.35s` 获取绑定同 `request_id` 的 OTLP `api_request` 用量，成功则直接完整交付 200 SSE（与 `2.1.293`/`2.1.321` 等价）。
     - `_Projection.finish()` 同时检查 `result.get('reason') == 'refusal'` 与 `(result.get('reason') is None and self.stop is not None and self.stop[0] == 'refusal')`，确保空拒答仍带 `_tui_policy_evidence` 触发 `PolicyRecorder`。
   - **断流工具恢复**：
     - `DirectModel.permit()` 在 `not self.uses_preload` 且 `step.claimed` 且 `self.retry_history is None` 且 `self.pending_client_tool()` 时，置 `self.stream_interrupted_tool = step` 并立即 `actor.abort(RuntimeError('上游工具流在交付前中断'), stage='tool_stream')` 后抛 `DirectRejected`；`interrupted_tool(step)` 与 `recoverable_tool(step, interrupted=...)` 基于 `self.stream_interrupted_tool is step` / `self.pending_client_tool()` 返回真实可恢复状态。
   - **原生 `WebSearch` 真实 ID 与精确/占位双层计量契约（修复 P1-06 + OTLP 增强）**：
     - `tui_session.py:_finish_web_search()` 在 `not self.direct.uses_preload` 时允许 `observed is None`，复用 `self.web_search.blocks(data.get("receipt"), observed=None)` 严格核对 `query`、`searchCount`、`max_uses`、域路径过滤与 `len(hits) == count`（缺真实 `srvtoolu_*` ID 的工具错误仍 fail-closed 回 502）。
     - 在 `not self.direct.uses_preload` 且 `usage is None` 时，先在锁内短等最多 `0.35s` 获取绑定同 `request_id` 的 OTLP `api_request` 精确 6 项 token（实测 ~41ms 即达，直接交付精确计量）；仅当 OTLP 意外未到或上游缺 `request-id` 时，回退至未知 token 占位契约（置 `self.claim.opening_usage_placeholder = True`，`search_events` 的 `message_delta` 仅输出 `server_tool_use`，`tui_source.py` + `tui_sender.rs` + `usage.rs` 跳过 JSON 占位零值，绝不虚构 0 token）。

### 3.2 数据库迁移 #32、发行登记、网关协商与编排预装

- **数据库迁移 #32（`gateway.tui-cli-version-354.32`，`rollback_mode: "compatible"`）**：
  - 冻结的迁移 #19（`tui_cli_version_schema.rs`）**零修改**。
  - 新增 `services/gateway/src/store/tui_cli_version_354_schema.rs`，幂等向 `accounts` 追加可空列：
    `tui_cli_version_override TEXT DEFAULT NULL CHECK(tui_cli_version_override IS NULL OR (LENGTH(tui_cli_version_override) BETWEEN 5 AND 64))`
  - **四处全量登记（修复 P1-08）**：
    1. `services/gateway/src/store/mod.rs` 导出 `tui_cli_version_354_schema`；
    2. `services/gateway/src/store/database-migration-registry.json` 追加第 32 步及精确源码 SHA-256；
    3. `services/gateway/src/store/database_migrations.rs` 同步补齐 checksum 校验、允许列表、新库 apply、增量 apply 与 verify；
    4. `deploy/flower2api/system_release.py:GATEWAY_SCHEMA_SOURCES` 登记 `'gateway.tui-cli-version-354.32': 'cc2api/src/store/tui_cli_version_354_schema.rs'`。
  - **全路径原子双写与旧网关写回兼容（修复 P1-08）**：
    - `account_store.rs` 的 **全部写入口**（`create`、`update`、动态 `update_options` / patch）同步原子写两列：
      - `V293` → `tui_cli_version='2.1.293'`, `tui_cli_version_override=NULL`
      - `V321` → `tui_cli_version='2.1.321'`, `tui_cli_version_override=NULL`
      - `V354` → `tui_cli_version='2.1.321'`, `tui_cli_version_override='2.1.354'`
    - `account_store.rs` 读语义：**仅当基础列 `tui_cli_version == '2.1.321'` 时**才采纳 `tui_cli_version_override == '2.1.354'`；若回滚旧网关后管理员在旧页面将账号显式改为 `'2.1.293'`（旧网关只改基础列），再次升级新网关后基础列 `'2.1.293'` 生效、残留覆盖值自动失效。（说明：若在旧网关上保存了显示为 `2.1.321` 的回退账号，旧网关无法区分「显式切 321」与「未改动的 354 回退值」，需在旧页改 `2.1.293` 或升回新网关后再切 `2.1.321`。）
- **网关 ↔ 节点能力协商（`tui_source.py` + `tui_sender.rs` + `runtime_transport.rs`）**：
  - `tui_source.py` 在 `status` / `bind` 回执按实际就绪状态动态输出 `supported_cli_versions`（`'2.1.354'` 仅在宿主支持 + `/cli/2.1.354` 就绪 + 当前托管 `engine.js` 为支持尾斜杠的新版时才列入），`preferred_cli_version` 仅接受当前 `supported_cli_versions` 中的版本。
  - `tui_sender.rs` 放行 `"2.1.293" | "2.1.321" | "2.1.354"`；请求 `"2.1.354"` 时要求回执 `supported_cli_versions` 包含 `"2.1.354"`（否则 fail-closed 返回 `unavailable()`），并在响应头回写 `TUI_CLI_PREFERENCE: 2.1.354`。
  - `runtime_transport.rs` 在 `input.cli_version == TuiCliVersion::V354` 时强制校验响应头 `TUI_CLI_PREFERENCE == "2.1.354"`。
- **编排预装与容器换代契约（`services/orchestrator/account_runtime.py` + `tui_managed_policy.py`）**：
  - 直发 V2 环境固定确保预装 `2.1.293`、`2.1.321`、`2.1.354` 三个支持版本（复用 `data/cli-artifacts` 硬链接去重，保障旧工具回执冷恢复与一键回退 `2.1.321`/`2.1.293` 均不缺二进制）。
  - 升级顺序契约：由于 `engine.js` 更新会改变 `direct_hook_sha256` 并触发运行中容器的 `policy_changed`（`RuntimeBusy`），需经既有排空重启流程换代账号容器；排空重建前，`tui_kernel_mux._compatible_kernel()` 自动将旧容器绑定回匹配原 `direct_hook_sha256` 的镜像内核，旧热核继续服务 `2.1.293`/`2.1.321` 零中断，新容器重建后自动启用新 `engine.js` 并开放 `2.1.354`。
- **前端（`apps/web/src/api.ts` + `Accounts.vue`）**：
  - 类型扩展为 `'2.1.293' | '2.1.321' | '2.1.354'`，下拉框新增 `{ value: '2.1.354', label: '2.1.354' }`，默认保持 `'2.1.293'`。

---

## 4. 并发、超时与失败回滚路径

1. **启动期 `CONNECT` 并发、代理换代与关闭屏障**：
   - 多条并行启动 GET 经 `_connect_startup` 读取 `startup_proxy()`，在 `actor.changed` 锁内二次核对 `_check_startup_claim()`、`current_config()` 与 `not startup_closing` 后登记至 `self.startup_tasks`。
   - `close_startup_tunnels(timeout)` 在置位 `startup_complete` 之前执行：锁内关窗 → 通知取消全部 `startup_tasks` → 等待任务集合归零（上限不超过原启动剩余期限）→ 再开放模型发送；超时直接中止启动，零保活隧道残留。
2. **400 交接、锁外签名修复与首错竞争**：
   - `resolve_pending_400` 零等待同步消费 `errorText`；锁外调用 `handle.signature_exchange(...)`，回锁后严格复核 `step`/`claim`/`dead`/`_current(sending=True)` 并原子写入全部 5 项重试状态。
   - `/failed`、`_observe_control_failure()`、`abort()` 统一检查并消费未决 `pending_400`，保证 400 永不被竞态改写为 502。
3. **跨层滚动升级与回滚**：
   - 数据库 #32 为只追加兼容列，旧网关可直接运行；账号改回 `2.1.293` 时旧覆盖值自动失效。
   - 节点镜像/热核混跑时由 `tui_kernel_mux._compatible_kernel` 与 `supported_cli_versions` 动态门控 fail-closed 兜底，新容器重建后即开放 `2.1.354`；任意账号可随时切回 `2.1.293` 或 `2.1.321`。

---

## 5. 真实行为验证计划

1. **Python 单元与生命周期测试（`images/account/` + `services/orchestrator/` + `deploy/flower2api/`）**：
   - `test_tui_sender_launch.py`：`2.1.354` 无 `BUN_OPTIONS`、`2.1.293`/`2.1.321` 保留 `BUN_OPTIONS`、三版本解析、旧宿主无 `DIRECT_CLI_VERSIONS` 回退、旧管理员 `engine.js` 摘要不宣告 `2.1.354`。
   - `test_tui_direct.py` & `test_tui_session.py`：
     - 从真实 `_Actor.events()` 生命周期顺序（`WireStep` 先创建）验证启动期 `CONNECT` 窗口、真实保活连接取消完成屏障、代理换代 `current_config()` 复核以及关窗后 403 拒绝；
     - `/v1/messages/` 与 `/v1/messages/?beta=true` 尾斜杠放行与非模型子路径拒绝；
     - 400 延迟交接：完整签名错触发锁外 `signature_exchange` 并原子维护全部 5 项重试状态 + 成功二次 `permit`；截断/普通 400 不触发签名修复且脱敏分类；`/failed` 与控制失败通知不覆盖 `pending_400`；独立 WebSearch HTTP 400 直接回 400；
     - `opening_usage_placeholder` 在首次 `_publish` 前置位，带 `request-id` 断流记未知用量而非 0；
     - `TurnUsage` 5m/1h 平铺字段规范化并跳过 transcript 轮询；零块 `refusal` 交付 `_tui_policy_evidence`；
     - **完整工具续轮断流闭环**（续轮中途断流 → 二次 `permit` → 进程退场 → 检查点登记 → 同回执冷恢复一次，以及工具关闭帧已交付后的重放拒绝）。
   - `test_tui_websearch.py`：无 preload 成功/零搜索交付真实 `srvtoolu_*` ID + 未知 token 占位契约（流式 & 非流式），缺 ID 工具错误 fail-closed 回 502。
   - `test_tui_source.py`、`test_account_runtime.py`、`test_system_release.py`：`supported_cli_versions` 动态门控、三版本预装、旧宿主/旧策略混跑、`GATEWAY_SCHEMA_SOURCES` 校验。
2. **离线回环真实 `2.1.354` 二进制端到端实测**：
   - 使用缓存的 `/tmp/cc-study-293-354/354/package/claude` + 离线回环 `127.0.0.1` + 真实 `LD_PRELOAD=tui-connect.so`（无 `BUN_OPTIONS`），覆盖启动 `CONNECT` 窗口、流式/thinking 签名/工具续轮/5m&1h 分档、400 签名修复重试、400 脱敏、429 快失败、零块 refusal、WebSearch 及 `/v1/messages/` 尾斜杠。
3. **Rust 网关与迁移测试（`services/gateway/`）**：
   - `cargo test` 覆盖迁移 #32（全新库 + 31→32 升级 + 全部写入口原子双写 + 旧网关回滚改 293 后覆写失效验证）、`TuiCliVersion::V354` API、`tui_sender.rs` / `runtime_transport.rs` `supported_cli_versions` fail-closed 协商、`usage.rs` 占位用量未知计量测试。
4. **前端类型与构建检查（`apps/web/`）**：`npm run build` / `vue-tsc`。
5. **写后对抗审查**：实现后执行 `ftl red-team --mode diff`（最多 2 轮）与 `ftl-check`。

---

## 附：写前红队评审（`rt-mxy3ip11-f22e54`）分诊与修订记录

- ✅ **采纳 P1-01**：启动 `CONNECT` 窗口条件修正为兼容 `_Actor.events()` 预先创建的 `WireStep`（`step.native is None and not step.claimed`）。
- ✅ **采纳 P1-02 & P2-01**：启动隧道取消增加条件锁完成屏障（等全部 `startup_tasks` 退出后再开放模型发送）并复用 `startup_proxy()` `current_config()` 复核，同时收敛多余开关只留 `startup_closing`。
- ✅ **采纳 P1-03**：严格限定签名修复证据完整性（未截断 `"API Error: 400 "` + 严格匹配 Rust thinking 签名拒绝规则），锁外交换后原子维护全部 5 项重试状态。
- ✅ **采纳 P1-04**：移除 `/end` 内 250ms 串行等待与多余 `/direct-error` 端点；独立 WebSearch HTTP 400 立即快失败；统一收敛 `/failed`、`_observe_control_failure` 与 `abort` 的首错优先级。
- ✅ **采纳 P1-05**：无 preload 模式下保持 `read_opening = False`，确保 `opening_usage_placeholder = True` 在首次 `_publish` 前置位。
- ✅ **采纳 P1-06**：无 preload `WebSearch` 在流式与非流式路径均走占位未知 token 契约（`message_delta` 仅含 `server_tool_use`，`usage.rs` 跳过 JSON 占位零值），杜绝虚构 0 token 计量。
- ✅ **采纳 P1-07**：明确宿主/热核/托管策略换代契约（兼容旧宿主 `tui_direct_version`、按实际安装与新 `engine.js` 摘要动态宣告 `2.1.354`、直发环境固定预装三版本保旧回执冷恢复）。
- ✅ **采纳 P1-08**：补齐 `deploy/flower2api/system_release.py` `GATEWAY_SCHEMA_SOURCES` 登记、全写路径原子双写，以及旧网关回滚改回 `2.1.293` 时自动使残留 `2.1.354` 覆盖值失效的读语义。
- ✅ **采纳 P2-02**：在验证计划补入完整续轮断流 → 退场 → 检查点登记 → 单次冷恢复闭环测试。
