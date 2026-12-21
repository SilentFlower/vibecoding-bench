# 为 AGY 账号增加「减少子代理调用」账号级开关与提示位置

## 目标

对齐 Claude 账号已有的账号级「减少子代理调用」开关（`claude_subagent_prompt`，提交 `7d0dc71d5`）及 AGY 账号已有的「进度提示」（`agy_progress_prompt`，复用公共枚举 `AccountPromptPlacement`），为反重力（AGY）账号新增账号级开关 `agy_subagent_prompt`（`off` / `system` / `user_reminder`），在管理后台提供独立的开关按钮与提示位置选择，并完整打通双库迁移、管理 API、网关能力协商与 AGY 1.5.20 内核（V1 / V2）提示注入。

## 背景与参考

- Claude 账号在 `7d0dc71d5` 中已落地 `claude_subagent_prompt: AccountPromptPlacement` 及固定文案 `CLAUDE_SUBAGENT_INSTRUCTION`（`services/gateway/src/model/account.rs`）。
- AGY 账号在 `24a1a5c59` 中已落地同结构的 `agy_progress_prompt: AccountPromptPlacement`，通过 `system_prompt_policy`、`progress_prompt.py`、`system_prompt.py` 及 `tui_supervisor.py` 的 `effective_progress_prompt` 贯通 V1/V2，且可安全向下兼容旧发送器/旧内核。
- 反重力账号目前缺少同款的「减少子代理调用」按钮，用户希望与 CC 账号体验保持一致，能在账号维度按需引导模型优先在当前会话直接完成任务、减少不必要的子代理派生。

## 需求

### R1 数据模型与双库迁移

- 在 `Account` 模型（`services/gateway/src/model/account.rs`）中新增字段 `pub agy_subagent_prompt: AccountPromptPlacement`（默认 `AccountPromptPlacement::Off`），复用现有 `AccountPromptPlacement`（`off` / `system` / `user_reminder`）与 `CLAUDE_SUBAGENT_INSTRUCTION` 固定提示文案（或抽象为平台共享常量）。
- 参照 `agy_progress_prompt_schema.rs` 与 `claude_subagent_prompt_schema.rs`，新增独立迁移模块 `services/gateway/src/store/agy_subagent_prompt_schema.rs`，为 `accounts` 表添加列：
  - `agy_subagent_prompt TEXT NOT NULL DEFAULT 'off' CHECK(agy_subagent_prompt IN ('off','system','user_reminder'))`
- 同步登记至 `database-migration-registry.json`、`database_migrations.rs` 与 `account_store.rs`，确保 SQLite 与 PostgreSQL 双库新建、增量迁移与校验均通过，旧库升级默认回填 `'off'`。

### R2 管理 API 与平台隔离

- 在 `services/gateway/src/handler/router.rs` 中支持创建、更新、详情与列表返回 `agy_subagent_prompt`：
  - 仅 `platform == "antigravity"` 账号暴露并允许设置 `agy_subagent_prompt`；
  - 非 AGY 平台提交 `agy_subagent_prompt` 返回明确 `400` 校验错误，列表/详情响应中移除该字段（与 `agy_progress_prompt` 和 `claude_subagent_prompt` 隔离策略一致）；
  - 非法枚举值（含布尔/未知字符串）拒绝保存。
- `agy_subagent_prompt` 与 `agy_progress_prompt`、`client_system_prompt_policy` 各自独立保存，互不覆盖。

### R3 前端管理界面（账号级按钮）

- 在 `apps/web/src/api.ts` 和 `apps/web/src/components/Accounts.vue` 中，为 AGY 账号表单（紧邻「进度提示」下方）增加与 CC 账号同款的 UI 控件：
  - Checkbox：**减少子代理调用**，副文案：`提醒模型优先在当前会话直接完成任务。`（勾选时默认切到 `user_reminder`，取消切回 `off`）；
  - 勾选后展示 `ChoiceSelect`：**子代理提示位置**，复用 `accountPromptPositions`（`放入用户提醒` / `追加到系统提示`）；
  - 附带说明文案：新会话使用保存后的位置；使用原生默认系统词（`ignore`）时提示选择「追加到用户提醒」以生效；支持能力未就绪的旧运行时提示兼容说明。
- 同步更新 `agyFormKeys`、创建/编辑/OAuth 预填表单状态以及账号详情展示。

### R4 网关能力协商与请求作用域过滤

- 在 `services/gateway/src/service/runtime_transport.rs` / `agy_runtime.rs` 中增加独立能力协商标记（如 `agy_subagent_prompt_protocol = 1` / `supports_agy_subagent_prompt()`）：
  - 新内核/新发送器声明支持后，网关才在 `system_prompt_policy` 中携带 `subagent_prompt`；
  - 旧发送器/旧内核未声明支持时静默跳过，不影响正常对话，保证滚动升级兼容。
- 在 `services/gateway/src/service/gemini.rs` 中严格限定生效范围（与 CC 侧 `main_prompt` 保持一致）：
  - 仅对 **主对话轮** 生效（`auxiliary == MessagesAuxiliary::None` 且非子代理请求，即未携带有效 `x-claude-code-agent-id`）；
  - 标题、建议、预热、压缩、额度探测、子代理自身请求一律强制 `off`，避免在辅助轮或子代理内部叠加该提醒。

### R5 AGY 1.5.20 内核注入、多提示组合与制品同步

- 在 `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/`（`progress_prompt.py`、`system_prompt.py`、`tui_supervisor.py`、`capture.py`）中实现 `subagent_prompt` 投影：
  - 支持与 `progress_prompt` **任意组合同时开启**：
    - 两者落点不同（如一个 `system`、一个 `user_reminder`）时分别注入各自位置；
    - 两者同落点（同为 `system` 或同为 `user_reminder`）时按确定顺序用 `\n\n` 拼接，互不覆盖；
    - 与 `client_system_prompt_policy = ignore`（原生默认系统词）配合时，若 `subagent_prompt == 'system'` 不破坏原生默认系统词，仅在 `user_reminder` 时注入首条合适且无 `functionResponse` 的用户消息 `<system-reminder>`；
    - 与 `agy_system_prompt_as_user_reminder`（客户端系统词放入用户提醒）同时开启时正确合并至同一 `<system-reminder>`，不重复包裹、不污染原用户历史对象。
  - V2 监督器在会话检查点（`session.json`）中冻结 `effective_subagent_prompt`（对齐 `effective_progress_prompt`），保证续轮历史摘要与热续轮一致，已开会话不受中途修改开关干扰，新会话立即生效。
  - 诊断/策略报告中按固定受控字段记录 `subagent_prompt` 与 `subagent_prompt_applied`。
- 修改 `agy-candidates/tui-1.5.20/` 后按既有流程重建 1.5.20 登记包，同步 `services/orchestrator/agy_kernel_release.py`、`deploy/flower2api/SYSTEM-UPDATES.md` 与相关测试夹具。

## 范围外

- 生产环境发版与集群重启；更改 `CLAUDE_SUBAGENT_INSTRUCTION` 文案；修改 CC 账号已有实现。

## 验收标准

- [ ] **A1（双库迁移与存储）**：SQLite 与 PostgreSQL 迁移及回填测试通过，旧账号默认为 `off`，非法值受 `CHECK` 约束拒绝。
- [ ] **A2（API 与平台隔离）**：AGY 账号创建/编辑/读取 `agy_subagent_prompt`（`off`/`system`/`user_reminder`）正确；CC 账号提交该字段被拒且响应中不泄露；与 `agy_progress_prompt` 独立保存互不干扰。
- [ ] **A3（前端按钮与交互）**：`Accounts.vue` 在 AGY 表单展示「减少子代理调用」Checkbox 及位置选择器，勾选/取消/切换位置与详情回显均正确，前端构建与测试通过。
- [ ] **A4（网关与内核注入）**：单测覆盖 `subagent_prompt` 单独启用、与 `progress_prompt` 组合（4 种非 `off` 组合）、与 `user_reminder` / `ignore` 策略共存、辅助请求与子代理请求强制 `off`、V2 会话冻结 `effective_subagent_prompt` 不触发历史失配、旧发送器无能力标记时静默降级。
- [ ] **A5（制品与全量回归）**：重建并校验 AGY 1.5.20 登记包（`test_agy_artifact.py`、`test_agy_kernel_selection.py`、`prepare-registration`），网关 `cargo test --locked` 与前端检查全绿，同步 `.trellis/spec/` 规格文档。
