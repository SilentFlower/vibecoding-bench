---
applies_to: [images/worker/**, images/sidecar/**, services/orchestrator/main.py]
kind: spec
triggers: [worker, sidecar, proxychains, 完成判定, managed oauth, Auto默认模式]
---

# Worker 与 Sidecar 运行契约

> 本文件承接 `images/sidecar/start.sh`、`images/worker/entrypoint.sh` 与编排侧的现行跨层契约。正式 control/account 两镜像构建与发行见 [平台在线更新合同](./platform-online-update.md)；旧三镜像 GHCR 退役归档见 [legacy-images-retirement.md](../../archive/legacy-images-retirement.md)。

## 1. 账号上游代理协议（sidecar）

- **范围**：修改账号代理字段、`services/orchestrator/main.py` 的 sidecar 注入、`images/sidecar/start.sh` 或前端代理表单时适用。
- **字段与变量**：DB 列 `upstream_proxy_scheme`（默认 `'socks5'`）与环境变量 `UPSTREAM_PROXY_SCHEME` 仅允许 `http`、`socks5`、`socks5h`；历史字段/变量名 `upstream_socks5_{host,port,user,pass}` 保持兼容（密码日志必须脱敏）。
- **契约**：
  - 后端将空值归一化为 `socks5`，`init_db()` 对 `accounts.upstream_proxy_scheme` 保持幂等补列；提交 `https` 或其它值返回 400，sidecar 收到 `https` 直接 FATAL 退出。
  - 前端 paste-helper 仅解析 `http://`（缺省端口 8080）、`socks5://` / `socks5h://`（缺省端口 1080），遇到 `https://` 拒绝且不覆盖已填字段。
  - `proxychains4.conf` 类型映射为 `http -> http`、`socks5|socks5h -> socks5`（`socks5h` 域名解析由 `proxy_dns` 链路承担）。
- **验证**：`python3 -m py_compile services/orchestrator/main.py`、`bash -n images/sidecar/start.sh`、`node --check apps/legacy-web/app.js`，覆盖旧表补列默认 `socks5` 与三种 URL 解析/拒绝。

## 2. Worker 完成判定、凭据同步与卡死恢复

- **范围**：修改 `images/worker/entrypoint.sh` 任务模式时适用。退出码语义：`0 -> success`、`124 -> timeout`、`42 -> auth_failed`、其余非 0 `-> failed`；`/workspace/.bench-status.json` 仅允许将非成功/非停止状态细分为 `auth_failed`。
- **核心环境变量**：`TASK_PROMPT`、`RUN_ID`、`TIMEOUT_SEC`（默认 1800）、`TIMEOUT_WRAPUP_SEC`（默认 600，0 关）、`OAUTH_CREDENTIAL_SYNC_INTERVAL_SEC`（默认 15，0 关）、`OAUTH_401_PROFILE_WAIT_SEC`（默认 90，0 不等）、`CLAUDE_API_STALL_WATCHDOG_SEC`（默认 400，0 关）、`CLAUDE_API_STALL_MAX_RECOVERIES`（默认 1，0 不恢复）、`CLAUDE_BUSY_INTERRUPT_GRACE_SEC`（默认 8）、`CLAUDE_API_STALL_RECOVERY_PROMPT`、`COMPLETION_IDLE_SEC`（默认 10）、`CLAUDE_CODE_VERSION`（默认 `2.1.293`，版本不符时容器内安装）。
- **完成判定契约**：
  - `TASK_PROMPT` 必须原样注入，禁止拼接完成 sentinel 或额外总结要求。
  - Stop hook 仅记录“停过一轮”的观测信号，禁止写 `/tmp/claude-done` 或直接 `exit 0`；最终成功变量仅在 worker 进程内维护。
  - 必须经共用的 `/usr/local/bin/task_followups.py`（`v3-task-followups` 软链同一文件，worker 与 v3 account 镜像同步分发）调用 `latest_dialogue` 在本次字节基线后解析 `.claude/projects/**/*.jsonl`，同时满足：逻辑最新主对话消息为 `assistant`、含非空正文且不含 `tool_use`/`tool_result`、`stop_reason != tool_use`、最新 JSONL mtime 稳定 ≥ `COMPLETION_IDLE_SEC`、且不含认证错误文本（`Please run /login`、`API Error: 401`、`Invalid authentication credentials`、`OAuth token has expired`）或 synthetic `Request timed out`。
  - 若配置有限业务补充，须由 `v3-task-followups` 核验全部选定阶段均已真实输入并获正常回复（详见 [topic-prompt-contract.md](../../orchestrator/backend/topic-prompt-contract.md)）。
  - 账号 profile `settings.json` 禁止持久化 `hooks` / `statusLine`（合并时必须剥离，`hooks` 仅写单次 `/workspace/.claude/settings.local.json`）。
- **非绑定账号凭据与网络契约**：
  - worker 启动前**禁止**强制 refresh OAuth token，只校验 `.credentials.json` 合法且存在 `accessToken`；常规临期刷新由 `OAuthRefreshScheduler` 执行。
  - 运行期双向同步须按新鲜度 + profile 目录文件锁串行 + 临时文件 `rename` 原子写：不得用旧 profile 覆盖 run 内刚轮换的新 token/RT，也不得无条件用 run home 覆盖 profile；退出仅白名单回写 `settings.json` / `.claude.json`。
  - 检测到 401 先同步 profile，再经 `worker -> sidecar -> 账号上游代理`（用 Node runtime，禁止 Python `urllib`；`platform.claude.com` 在 sidecar TLS passthrough 防 Cloudflare 1010）强制 refresh 一次并最多注入一次重试；`invalid_grant` / 失败且等待 `OAUTH_401_PROFILE_WAIT_SEC` 无新凭据时写 `.bench-status.json` 并退出 `42`。
  - refresh 仅沿用 `claudeAiOauth.scopes` 已有非空去重 scope，缺失时省略 `scope` 字段，禁止硬编码追加新权限（如 `user:design:*`）；后台刷新摘要仅记录脱敏状态码/短错误码。
  - usage / refresh 前须验证 sidecar 通用 DNS resolver（unbound `forward-zone "."`）就绪，禁止回退宿主机网络或宿主机 DNS（仅代理服务器自身域名允许 sidecar 启动时 bootstrap 解析）。
- **验证**：`bash -n images/worker/entrypoint.sh` + JSONL 样本（`tool_result`/`tool_use`/401/mtime 未稳/API 卡死恢复/synthetic timeout）+ profile `hooks`/`statusLine` 剥离 + 凭据新鲜度与并发锁单测。

## 3. Claude 首次 Auto 默认模式推荐

- **入口**：编排 `_DEFAULT_CLAUDE_TOP_CONFIG` / `_persist_default_claude_top_config`；worker `patch_top_config_gates()`、`handle_claude_startup_gates()`、`inject_tmux_prompt()`；启动参数 `claude --permission-mode "$CLAUDE_PERMISSION_MODE"`（默认 `bypassPermissions`）。
- **契约**：
  - 编排与 worker 均在已有顶层 `.claude.json` 补写 `"hasSeenAutoDefaultNudge": true`（不写入 `.claude/settings.json`，且保留 `oauthAccount` 与已有项目状态；文件缺失时不凭空新建）。
  - 若首屏仍出现 `Make auto mode your default permission mode?`，仅发一次 `Escape` 保留当前模式（禁止被题目回车误接受），等待菜单消失且连续 3 次轮询未命中才提交题目；75 次轮询未清除则非零失败、不注入题目。显式 `auto` / `plan` 任务须保持原模式。
- **验证**：`services/orchestrator/test_main.py` 与 `test_worker_startup.py` 覆盖顶层合并及 `bypass`/`auto`/`plan` 首屏引导。

## 4. cc2api Managed OAuth Worker

- **触发**：只要账号绑定了 `cc2api_account_id` 即注入 `CC2API_MANAGED_OAUTH=1`（覆盖 task / capture / continue 三路径，与 `warmup_enabled` 无关）。
- **入口与标记**：`/workspace/.cc2api-oauth-refresh-{request,result}.json`、`Runner.watch_managed_oauth_refresh`、`Runner.sync_managed_credentials_to_worker`、`_sync_bound_account_credentials`。
- **契约**：
  - 持久 profile 保留完整 AT/RT；复制进 worker 运行副本时 `strip_managed_refresh_token` 必须删除 `refreshToken`。
  - managed 模式下严禁 worker 直接调 OAuth token endpoint 或把运行副本 `.credentials.json` 反向覆盖 profile（`settings.json` / `.claude.json` 仍按白名单回写）。
  - 首次 401 仅写一次 refresh request，由 orchestrator watcher 调网关 `force_refresh=true` 原子更新 profile 后写 result，worker 同步新 AT 并仅重试一次；`invalid_grant` 或第二次 401 直接写 `auth_failed` 退出 `42`。request/result/status 严禁落 AT/RT/密码或完整 prompt。
- **验证**：脱敏夹具覆盖运行副本去 RT、单次 watcher 刷新、二次 401 判 `auth_failed`、三路径环境注入及敏感值零泄露扫描。
