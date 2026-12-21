# Brief — AGY 账号「减少子代理调用」开关

## Goal

- 为 AGY 账号补齐与 CC 账号同款的账号级「减少子代理调用」按钮（`off` / `system` / `user_reminder`），完整打通双库存储、管理后台、网关协商和 AGY 1.5.20 内核注入。

## Scope

- 数据库双库迁移与 `Account.agy_subagent_prompt` 模型；
- `router.rs` 管理接口与 `apps/web/src/components/Accounts.vue` AGY 账号表单开关；
- `gemini.rs` / `runtime_transport.rs` 能力协商与主轮过滤；
- AGY 1.5.20 运行时（`progress_prompt.py` / `system_prompt.py` / `tui_supervisor.py` / `capture.py`）与登记包同步。

## Non-Goals

- 不修改 CC 侧现有 `claude_subagent_prompt` 行为；不修改固定提示词文案；不包含生产发布。

## Technical Overview

- 复用 `AccountPromptPlacement` 枚举与 `CLAUDE_SUBAGENT_INSTRUCTION` 固定文案，沿用 `agy_progress_prompt` 的 `system_prompt_policy` 透传、能力协商与 `session.json` 会话级冻结设计，支持与「进度提示」任意组合并存。

## Context & Decisions

- **【关键决定】严格限定主对话轮生效**：辅助请求（标题/建议/压缩/额度探测）与子代理请求（带 `x-claude-code-agent-id`）一律强制 `off`。
- **【关键决定】与进度提示正交组合**：同落点按确定顺序 `\n\n` 合并进同一系统段或 `<system-reminder>`，互不覆盖。
- **【重要限制】向下兼容旧运行时**：未声明 `agy_subagent_prompt_protocol=1` 的旧发送器/旧内核静默跳过，不报错。

## Risks

- **【交付风险】会话历史摘要兼容**：V2 必须在 `session.json` 冻结 `effective_subagent_prompt`，否则中途改开关会引发既有会话续轮历史失配；修改 `agy-candidates/tui-1.5.20/` 后须同步重建登记包。

## Acceptance

- A1–A3 验证双库迁移、平台隔离 API 与 `Accounts.vue` 交互；
- A4–A5 验证与 `progress_prompt` 多组合、主子/辅助过滤、V2 冻结、旧运行时兼容及 1.5.20 登记包重建全绿。

## Next Step

- 当前处于 `planning` 阶段，待前置改动提交后通过 `task.py start 12-09-agy-subagent-prompt-setting` 启动实施。
