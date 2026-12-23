# agy-parked-single-turn-isolation

## Goal

消除 AGY V2 显式会话在工具轮主动停放（`parked_tool` 落盘，无论尚未过期还是已过期）后，客户端在同一会话 ID 下发起**带工具声明或非侧路的单轮全新对话（`contents.len() == 1`、`history == []`）**时陷入永久 HTTP 409（`gemini_pending_history_mismatch` / `gemini_pending_results_mismatch` / `agy_tui_session_model_changed`）死锁的线上缺陷；同时完整保留原 `parked_tool` 的真实工具回填热恢复能力、并发防重与取消/未决防重回执保护，适用于全部工具（不限特定工具名）及 Messages / Gemini 双协议。

## Scope & Non-Goals

- **纳入范围**：
  - `TuiSupervisor` 对命中 `parked_tool` 检查点的非侧路单轮无历史请求（`not history and not side_candidate`），按确定性隔离工作区键安全开启独立新对话并绑定 `history_origin = scope` 维护后续多轮与停放路由；
  - 兼容同模型与切换模型两种形态、兼容 `parked_tool` 有效期内与已过期两种状态、兼容 Messages 与 Gemini 双协议、兼容连续多轮停放后再重开；
  - 重建唯一现役 `1.6.1-v2` 确定性登记归档并更新 `agy_kernel_release.py` 与 `SYSTEM-UPDATES.md` 哈希登记，补充定向双侧回归单测（真冲突被拦截 + 正常新对话与原停放回填互不误伤）。
- **明确不做**：
  - 不放宽多轮尾批**未配对/未知 ID `functionResponse`** 的 409/400 拦截合同（遵循 `service-agy-v2-hardening.md` 与 `tool_continuation_extended.rs` 既有防越权红线）；
  - 不改变 `phase="ready"`、`timed_out_input`、`uncertain_attempt`、`phase="active"` 既有防重/增量续聊契约，也不改动无工具 `side_candidate` 现有无状态侧路路径；
  - 不新增数据库表/字段/迁移、不新增对外 HTTP 头或配置开关、不修改网关既有 `agy_tool_receipts` 状态机。

## Acceptance Criteria

1. 显式会话落盘 `parked_tool` 后，同会话发来带任意工具声明（`Read`/`Bash`/`Edit`/`ToolSearch`/MCP 等）的单轮无历史请求（同模型或切换模型，停放有效或已过期，Messages 或 Gemini），均无需重试一次执行成功（200），不再抛出 `gemini_pending_history_mismatch`、`gemini_pending_results_mismatch` 或 `agy_tui_session_model_changed`。
2. 原主目录 `session.json` 中的 `parked_tool` 保持原封不动；随后发来合法原工具回填仍可命中 `checkpoint_resume == "parked_tool"` 热恢复。
3. 新对话的后续第 2 轮（纯文本续问、热工具续轮、或新对话自身停放后的冷恢复）通过 `history-workspaces` 与公开 `scope` 准确命中隔离工作区并保持热缓存复用。
4. 隔离工作区保留完整防重边界：同一单轮输入的并发重试被拦截返回 `agy_tui_session_busy`（零双发）；隔离工作区处于 `active` / `timed_out_input` 或已记录 `cancelled/` / `unresolved/` 防重回执时，**即使原主会话停放批次已恢复为 `ready`**，同文重试仍继续被拦截；隔离工作区正常完成 `ready` 后再次以相同首轮正文（含更换系统词）重开对话时分配全新隔离工作区，既不串入旧上下文也不报 `agy_tui_system_prompt_session_changed`；带历史但前缀不符的非法工具回填继续返回 `gemini_pending_history_mismatch`。
5. `1.6.1-v2` 登记包经两次独立确定性构建字节一致，`agy_artifact.prepare_registration` 与全量受影响 Python 单测通过。
