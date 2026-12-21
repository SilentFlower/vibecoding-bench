# 技术设计：AGY 账号「减少子代理调用」账号级开关

## 整体数据流

复用既有 `agy_progress_prompt` 与 `claude_subagent_prompt` 架构，形成对称闭环：

```
Accounts.vue (Checkbox + ChoiceSelect)
  → /api/accounts (router.rs 校验 antigravity 平台 & AccountPromptPlacement)
  → SQLite / PostgreSQL (accounts.agy_subagent_prompt)
  → gemini.rs (仅非辅助且非子代理的主轮 + 能力协商 supports_agy_subagent_prompt)
  → system_prompt_policy.subagent_prompt
  → AGY 1.5.20 runtime (system_prompt.py + progress_prompt.py + tui_supervisor.py)
```

---

## 1. 网关数据模型、迁移与管理 API（R1、R2）

- **模型**（`services/gateway/src/model/account.rs`）：
  - 复用 `AccountPromptPlacement` 与固定文案 `CLAUDE_SUBAGENT_INSTRUCTION`；
  - 在 `Account` 增加 `#[serde(default)] pub agy_subagent_prompt: AccountPromptPlacement`；
  - 补全 `model/identity.rs`、`prime_poller.rs`、`rewriter.rs` 及所有单测结构体默认初始化。
- **双库迁移**（`services/gateway/src/store/`）：
  - 新增 `agy_subagent_prompt_schema.rs`（结构与 `agy_progress_prompt_schema.rs`、`claude_subagent_prompt_schema.rs` 一致），提供 `checksum()`、`verify()`、`apply()`；
  - 在 `database-migration-registry.json`、`database_migrations.rs`、`store/mod.rs` 注册迁移步骤；
  - 在 `account_store.rs` 的 `SELECT` / `INSERT` / `UPDATE` 列中读写 `agy_subagent_prompt`。
- **管理路由**（`services/gateway/src/handler/router.rs`）：
  - 创建请求体 `CreateAccountRequest` 新增 `agy_subagent_prompt: Option<AccountPromptPlacement>`，当 `platform != "antigravity"` 且字段非空时返回 400；
  - 更新接口校验 `!existing.is_antigravity()` 拒绝写入，否则解析 `AccountPromptPlacement::parse` 并落库；
  - 响应序列化中对非 AGY 账号 `row.remove("agy_subagent_prompt")`（对齐 `agy_progress_prompt`）。

---

## 2. 前端账号编辑与详情（R3）

- `apps/web/src/api.ts`：在 `Account` 接口与请求载荷类型中增加 `agy_subagent_prompt?: AccountPromptPlacement`。
- `apps/web/src/components/Accounts.vue`：
  - `form` 初始值、`selectAccountPlatform`、`openCreate`、`openEdit`、OAuth 预填与 `agyFormKeys` 加入 `agy_subagent_prompt`（默认 `'off'`）；
  - 在 AGY 表单区紧跟 `agy_progress_prompt` 控件下方放置同款 Checkbox（`减少子代理调用`）与展开的 `ChoiceSelect`（`子代理提示位置`，复用 `accountPromptPositions`），新增 `selectAgySubagentPromptPosition`；
  - 在账号详情页配置展示区补充 AGY 子代理提示状态回显。

---

## 3. 网关能力协商与主轮过滤（R4）

- **能力声明**：
  - AGY 1.5.20 监督器（V1 `supervisor.py` / V2 `tui_supervisor.py`）在就绪握手事件中附带 `agy_subagent_prompt_protocol: 1`；
  - `services/gateway/src/service/runtime_transport.rs` 解析并暴露 `supports_agy_subagent_prompt(&self) -> bool`（对齐 `supports_agy_progress_prompt`）。
- **主轮判定**（`services/gateway/src/service/gemini.rs`）：
  - 在构造 `policy`（约 L3151 附近）时，仅当 `transport.supports_agy_subagent_prompt()` 为真时写入 `policy.subagent_prompt`；
  - 若请求是辅助轮（`auxiliary != MessagesAuxiliary::None`）或携带有效 `x-claude-code-agent-id`（子代理请求），一律下发 `AccountPromptPlacement::Off`；其余主对话轮下发 `current.agy_subagent_prompt`。

---

## 4. AGY 1.5.20 内核注入与会话冻结（R5）

- **统一指令拼装**（`agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/progress_prompt.py` 与 `system_prompt.py`）：
  - 新增常量 `SUBAGENT_INSTRUCTION`（与 `CLAUDE_SUBAGENT_INSTRUCTION` 逐字一致）；
  - 扩展 `system_prompt.py` 的 `allowed` 键集包含 `'subagent_prompt'`，校验其取值在 `PROGRESS_MODES`（`'off'`, `'system'`, `'user_reminder'`）内；
  - 抽离通用附加指令投影逻辑，依次合入 `progress_prompt` 与 `subagent_prompt`：
    - 落点为 `'system'` 的附加文案：在非空 `submitted` 系统词后以 `\n\n` 顺序追加（若客户端系统词本身走 `user_reminder`，则追加到 `REMINDER_CONTEXT` 之后）；当 `use_native_defaults` / 空系统词时保持 `applied = 'off'`，不覆盖原生默认指令；
    - 落点为 `'user_reminder'` 的附加文案：定位已有提醒目标下标或首条有效非 `functionResponse` 用户消息，依次按 `\n\n` 合并进同一个 `<system-reminder>...</system-reminder>` 块；
  - 返回并上报 `subagent_prompt_applied`，同步更新 `capture.py` 的 policy 校验白名单。
- **V2 会话冻结**（`tui_supervisor.py`）：
  - 与 `effective_progress_prompt` 并行在 `session.json` 持久化 `effective_subagent_prompt`；
  - 续轮与热工具回填沿用首次创会冻结的 `effective_subagent_prompt`，防止账号中途改开关导致同会话历史摘要失配。
- **登记包重建**：
  - 同步 `services/orchestrator/agy_kernel_release.py`、`deploy/flower2api/SYSTEM-UPDATES.md` 与 `test_agy_artifact.py`。
