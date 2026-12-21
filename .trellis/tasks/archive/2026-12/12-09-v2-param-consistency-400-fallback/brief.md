# Brief — 统一优化 CC V2 与 AGY V2 参数一致性校验并收口 400 出口

## Goal

- 彻底解耦 CC V2 与 AGY V2 的「热进程复用校验（快车道）」和「请求合法性（慢车道兜底）」，热路径任何未命中一律自动降级为独立工作区冷历史续跑，消除日常会话被 `400` 卡死的问题。

## Scope

- **CC V2 网关与内核**：`services/gateway/src/service/gateway.rs`、`tui_tool_history.rs`、`images/account/tui_messages.py`、`tui_session.py`。
- **AGY V2 网关与 1.5.20 监督器**：`services/gateway/src/service/gemini.rs`、`agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py`、`tui_caller_tools.py`（含登记包同步）。
- **测试与规格**：双端参数归一化单测、400 出口收口与冷分叉回归、网关与编排规格更新。

## Non-Goals

- 生产集群发版与停机换批；不重复修改另一窗口（`vibecoding-bench-39`）正在收尾的三项 AGY Messages 改动；不引入 `input_schema` 语义校验。

## Technical Overview

- **快慢车道解耦**：快车道保留严格前缀/参数核对以保热复用和缓存命中；未命中（改参数、压缩、切档、热进程退出/找不到、原账号 `draining`）默认走独立工作区按客户端完整历史重跑。
- **JSON 无损归一化**：Rust 与 Python 两侧统一键排序、剔除已知传输修饰键、整值浮点与整数归一（`10.0 == 10`），严格区分 `bool` 与数字。
- **AGY 执行期降噪**：`CallerTools._bind()` 强校验防串号/防越权字段，参数对账容忍原厂附加内部键/默认值补齐并记诊断；无法归属的原厂异常对外投影为可重试 `502`/`503` 而非 `400`。

## Context & Decisions

- **【关键决定】热路径未命中 ≠ 客户端请求非法**：只有请求自身协议非法、权限越界、硬容量上限三类情况才允许返回 `400`；在途防重返回合并重读或可重试 `503`/`409`。
- **【关键决定】前置基线依赖**：需等另一窗口完成当前三项 AGY Messages 改动并提交后再启动实施，避免 `gateway.rs` 与 `gemini.rs` 合并冲突。
- **【重要限制】不改写上游业务原文**：JSON 归一化仅用于快照/摘要比对，保留原始字符串与业务载荷；修改 `agy-candidates/tui-1.5.20/` 时必须同步重建并校验 1.5.20 登记包。

## Risks

- **【交付风险】在途防重与慢车道分叉边界**：放宽慢车道准入时必须严格守护“原热进程仍在执行同一笔提交”的防重边界，避免并发重试触发二次工具派发。

## Acceptance

- A1–A2 验证 CC V2 与 AGY V2 各类历史/参数失配与热进程缺失场景均零 `400` 自动降级续跑，且在途防重有效。
- A3 验证 Rust/Python 两侧无损 JSON 归一化一致且真改参数走慢车道。
- A4 验证 AGY 执行期对账降噪、`502`/`503` 投影与 1.5.20 登记包校验。
- A5 输出剩余 `400` 出口审计表并全量通过 `cargo test --locked` 及 Python 回归。

## Next Step

- 任务处于 `planning` 阶段，待另一窗口提交当前三项改动后，由接手窗口（`vibecoding-bench-39` 或本会话）执行 `task.py start 12-09-v2-param-consistency-400-fallback` 进入实施。
