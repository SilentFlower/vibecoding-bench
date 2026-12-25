---
kind: sop
applies_to:
  - services/gateway/src/service/gateway/intercept.rs
  - services/gateway/src/service/gemini/messages.rs
  - services/gateway/src/service/model-pricing.json
  - agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py
  - services/orchestrator/agy_kernel_release.py
  - images/account/**
triggers:
  - Claude Code 升级
  - CC V2 升级
  - AGY V2 升级
  - 版本升级
  - 升级清单
  - 2.1.354
---

# Claude Code 版本升级跨层检查清单（CC V2 / AGY V2 / 网关 / 中转站）

> 本 SOP 补齐单层协议画像（见 [Claude Code Profile Upgrade](../../gateway/protocol/claude-code-profile-upgrade.md) 与 [升级校验与反模式](../../gateway/protocol/profile-upgrade-verification.md)）之外的**跨层协同与线上回归高发坑位**，每次接入新版本 Claude Code（客户端或内层受管 CLI）前按序逐项核对。

## 1. 准入、定价与中转站对账（最容易上线秒炸）

1. **官方二进制先离线实测**：核验官方发布包 SHA-256、动态链接依赖与 `LD_PRELOAD` / Landlock 新增只读路径（如 `2.1.354` 需额外放行 `/proc/self/cgroup`、`/proc/self/statm`、`/proc/sys/vm/overcommit_memory`），禁止只改版本字符串替代回环实测。
2. **`new-api` 渠道与定价精确对账**：
   - 新模型名与定价键必须**逐字符一致**，严防 `-` 与 `.` 写岔（例如 `claude-opus-5-6` / `claude-sonnet-5-6` 误配成 `5.6` 会被 `new-api` 精确匹配直接 400 拦死）；
   - 核对 `new-api` 的 `ClaudeRequest` DTO 往返不丢新增顶层字段（`safeguards`、`output_config`、`diagnostics`、`fallbacks`、`thread`），且删除 `x-anthropic-billing-header` 后仍能命中网关 `forwarded=true` 辅助识别。
3. **网关离线定价与路径准入**：
   - 同步补齐 `services/gateway/src/service/model-pricing.json`（含新 Claude 型号及 AGY 账号 `model_mappings` 新探测型号如 `gemini-helium`），防止落入 `unpriced_requests` 破坏窗口费用估算；
   - 核对 `allowed_claude_code_versions` / `blocked_claude_code_versions`、路径尾斜杠归一化（`/v1/messages/`、`/v1/messages/count_tokens/`）及 `intercept_cli_bg_status_classifier_models`。

## 2. CC V2（受管 CLI 账号容器）必查项

1. **启动注入与无 preload 链路**：检查新版是否禁止 `BUN_OPTIONS --preload` 或通过内置安全插件拦截 `user` 层修改 `CLAUDE_CODE_EXTRA_BODY`；托管钩子走 `appendPlugins` 的 `engine.js` + 本地回环 OTLP `/v1/logs`，保持零 MITM 与原厂 TLS 指纹。
2. **高水位自动压缩与 `blocking_limit`（2.1.354 实锤大坑）**：
   - **禁止只测首轮大上下文**：首轮直接给 380k 会触发 `lower_auto_first_request` 自抬升窗口而掩盖缺陷；必须用真实二进制做**两类复现探针**：① 低水位起手（30k 锁住默认 400k 窗口）→ 涨破 367k 续轮是否触发计划外本地 `autoCompact` 撞 `permit()` 返回 503；② 冷 `--resume` 导入大体积无 `usage` JSONL（~1.2MB+）是否未发主请求即触发自动压缩死锁；
   - **同步测极限水位 `blocking_limit`**：实测 980k（及带 `context-1m` beta 的 200k 模型）是否被内层 CLI 本地拦截并合成 `<synthetic>` 错误，核验禁用自动压缩与 `CLAUDE_CODE_BLOCKING_LIMIT_OVERRIDE` 等开关；
   - **零指纹污染对照**：任何新增启动参数或环境变量必须与默认启动做**逐字节出站 HTTP 头与 `system`/`messages` 差分**，确认零上游特征差异且兼容旧版本回退。
3. **计量、空思考分片与异常路径**：核对 `TurnUsage` 5m/1h 缓存分档、零块 `refusal` 策略封禁落盘、不吞空 `omitted` 思考分片、`cut_tool` 断流禁二次重试，以及无 preload 下的 `WebSearch` 真实 `srvtoolu_*` ID 回执。
4. **Auto Mode `safeguard_results` 全覆盖**：入站声明 `dangerous_tool_use` 且开启兜底模式时，**所有 200 响应**（主响应、本地预处理 mock、`agy_agent_summary`、`ToolReplay`、`SearchReceipt`）均须补齐 `safeguard_results`，否则客户端在 `message_stop` 收到任意一条缺失响应即永久锁存该进程回退本地分类器。
5. **灰度与可回退**：数据库仅追加可空覆盖列（不重建 `accounts` 表），镜像保留旧版共存并经 `supported_cli_versions` 协商，支持单账号秒级回退。

## 3. AGY V2（`agy-1.6.1` 内核 + 网关翻译层）必查项

1. **`ToolSearch` 动态工具与零缓存丢失**：
   - 将新版新增内置工具同步补入 `CORE_EAGER_TOOLS`；确认 `DeferredToolPlaceholder` 强制 Lazy、Turn 0 `tools/list` 永久冻结、增量工具经 `extra_definitions.json` 热增并由 `tool_reference` 就地展开，保证跨轮及停放恢复 0% 缓存失效。
2. **内置技能清单多行过滤（2.1.354 实锤坑）**：
   - 检查新版 `<system-reminder>` 中技能清单标题变体（常规 / 增量 / Code Mode）及条目是否出现**无 `- ` 前缀的多行描述续行**（如 `2.1.354` `claude-api` 的 `TRIGGER` / `SKIP` 行）；确认关闭 `agy_keep_builtin_claude_skills` 时连同续行完整剔除、不粘到上一条技能、且全内置清单不残留孤立标题。
3. **辅助/侧边请求双端同口径识别（2.1.354 实锤坑）**：
   - 逐项抓包核对 `JsonTitle`、`Suggestion`（含概率变体）、`AwaySummary`、观察者进度摘要（`zd`）、`AutoModeClassifier`（Stage1/Stage2）与 `Compaction` 的系统提示词 SHA-256 及用户正文包装前后缀（如 `2.1.354` 标题在 `<session>` 前新增单行 `<tools-used-before-summary>...</tools-used-before-summary>` 与自定义语言尾行）；
   - 网关 `intercept.rs` 与 AGY `tui_supervisor.py` 必须**双端同步更新**（不开本地 mock 时，AGY 靠内核侧识别隔离到临时工作区；第四档省略顶层 `system` 时还需留意无 JSON 提示词导致标题重试的边界）；
   - **快速漏识别判据**：网关诊断中若某辅助请求的 `system_prompt_policy` 仍显示 `progress_prompt=user_reminder` / `subagent_prompt=user_reminder` 而非 `off`，即说明网关未识别出该辅助类型。
4. **模型身份行与屏蔽工具**：
   - 核对模型身份提醒行是否出现新短格式（如 `You are powered by the model <id>.`）；
   - 核对客户端新增高风险或非预期工具并加入 `blocked_client_tools`（仅剥离 `tools[]` 声明；延迟工具提醒里的纯文本名在加载进入 `tools[]` 后由网关拦截）。
5. **工具参数裁剪与侧路隔离**：核对新版工具回填是否裁剪可选 `null` 键、未声明额外键或拆合用户行，以及无工具带历史侧路是否干净分流至 `no_tools_scope` 不污染主工作区。
6. **内核登记包确定性双重建**：凡修改 `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/`，必须独立执行两次 `agy_artifact.py prepare-registration` 验证归档逐字节一致，同步更新 `services/orchestrator/agy_kernel_release.py` 与 `deploy/flower2api/SYSTEM-UPDATES.md`，并用 `env -u PYTHONPATH` 跑通 `deploy/flower2api/verify_release_tests.py`。

## 4. 首次真机实战验收清单（上线后 15 分钟核对）

| 维度 | 实测验收标准 |
| --- | --- |
| 中转站与定价 | 无新模型 `400 has not been priced`；US 网关 `usage_records` 无意外 `cost_usd IS NULL` |
| 缓存稳定性 | 多轮工具调用 + 跨用户提问 + 图片/PDF 输入，`cache_read` 单调递增无归零断层 |
| 侧边请求与 Mock | 查 `new-api` 审计与 US 诊断：建议/摘要/标题均命中预期 `mock` 或 `progress_prompt=off` + 独立临时对话，无 20–50s 反复重试 |
| Auto Mode 锁存 | 本机会话 `.jsonl` 中 `atis-latch` 保持 `""`，未触发回退本地分类器 |
| 工具与技能 | 诊断 `tools_count` 已剔除 `blocked_client_tools`；技能清单无残留续行；实测 `ToolSearch` + `Skill` 零缓存丢失 |
| CC V2 高水位 | 370k+ 热续轮与 400k+ 冷 `--resume` 正常发主请求，无计划外 `autoCompact` 触发 503 |
