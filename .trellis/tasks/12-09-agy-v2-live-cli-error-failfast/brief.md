# Brief — AGY V2 一轮进行中实时识别 CLI 执行错误并立即失败

## Goal

- AGY V2 新轮提交或工具结果送达后，原厂 CLI 一旦已放弃本轮，监督器约 5 秒内结束本轮并交出受控原因，不再干等 120 / 240 秒首输出截止。

## Scope

- 1.5.20 V2 内核候选 `interactive.py`：在 `_wait()` 循环中每 0.5 秒（PTY 出现 `Error ID:` 时立即）读取本轮新增的 `cli-*.log` 行，识别执行器终态错误后以 `agy_tui_native_error` 失败；日志行分类从 `AttemptDiagnostics.failure()` 拆出共用。
- 400 错误卡核对去掉 `owner` 门槛并改用实时检测提供的日志坐标；提交时无日志文件或坐标指向旧日志时改为跟踪本进程新日志。
- `token_relay.py` 记录刷新拒绝；令牌类终态错误且本轮开始后有拒绝时，诊断码为新码 `managed_credential_unavailable`。
- 网关 `diagnostics/agy.rs` 白名单与前端 `RequestDiagnostics.vue` 文案增加该码。
- 单测、真实 AGY 1.5.20 离线回环新场景 `--executor-errors`、登记包重建与 `agy_kernel_release.py` / `SYSTEM-UPDATES.md` / 规格同步。
- 增量并入（PRD R4）：网关独立历史认领不再同时声明原会话追问（503）；提交前首输出超时取消不写取消回执（409）；协商受管刷新时可停放工具轮的等待与停放截止跟随最新受管快照（409）。

## Non-Goals

- 不改短 120 / 240 秒截止（线上有 7 次首输出在 123–230 秒的正常慢模型）。
- 不在 relay 中解密 `cloudcode-pa`，relay 不按进程拆分监听，原生进程启动参数不变。
- 不对 CLI 自动重试中的 429 / 5xx 提前打断或换号。
- 不改 `upstream_error` 到公开状态的映射，不改续轮恢复策略本身。
- 账号 26 的无错误码周期性 `generation_timeout` 单独排查，不在本任务内。

## Technical Overview

- `ask()` / `resume_tools()` 提交时创建 `_ExecutorWatch`（记录旧 `Error ID`、已有日志文件、起始时刻）；`_wait()` 每轮先看完成档案，正常出字优先返回，否则由 watch 增量读取完整日志行并分类：`retrying`（原厂重试，只记诊断）、`ignored`（`context canceled`、`model output error:`）、`model_input`（400）、`terminal`（其余执行器终态行，含未列举的 `invalid_grant`）。
- `terminal`：PTY 已出现新 `Error ID` 且回到空编辑区时立即失败，否则 3 秒宽限内无新输出再失败；宽限内有新正文或工具起始则撤销。`model_input`：宽限内等待错误卡走原 `ModelInputError`，到期无卡才按执行器错误失败。
- 失败后沿现有监督器收口：关闭原进程、判定续轮恢复资格、发 `error` 终态，可核验的上游状态经现有 `upstream_error` 投影给网关。

## Context & Decisions

- 线上 12-06 起德国节点 48 次、US 本机 10 次 V2 请求超过 120 秒，51 次是工具续轮送达后零输出卡到截止；令牌过期主因已由 v1.59.0 受管刷新根治，其余只写在 CLI 日志的错误仍会卡住。
- CC V2 靠 CLI 内 `http.fetch` 钩子拿到上游状态；AGY 1.5.20 是 Go 程序没有等价钩子，CLI 日志是不改出站特征下最接近的信号。
- **【关键决定】relay 只做诊断归因，快速失败交给日志检测（用户决定）；离线实测 relay 拒绝刷新后 CLI 是否写出终态行，若不写而卡住则回到规划升级为按进程监听。**
- **【关键决定】400 不误杀：400 日志行先于 PTY 错误卡落盘时，宽限内仍走原 `ModelInputError`，公开状态与字段不变；只有日志无卡片时才按执行器错误失败，不新增公开 400。**
- **【关键决定】未列举的执行器终态行（如 `invalid_grant`）同样快速失败，诊断兜底 `cli_execution_error`；冷启动无日志坐标、本轮 `owner` 未写入档案时也能识别。**
- **【重要限制】快速失败后，日志核验的 401/403/429/5xx 会经现有映射作为供应商错误返回客户端（429 触发额度刷新），不再是 240 秒后的超时；与会话档案已能识别错误时的现行行为一致。**
- 开工前 `git rebase origin/flower2api`（规划时落后 1 个提交），并核对进行中任务 `12-08-agy-v2-session-error-hardening` 是否有同文件未提交改动。

## Risks

- **【交付风险】真实 CLI 的终态行是否总在放弃本轮后写出、写出后是否还会继续：以宽限和“新输出即撤销”兜底，离线回环逐项实测（401、503 终态、429 一次后成功、relay 拒绝、慢模型）；实测与假设不符时回到规划。**
- **【交付风险】与 `12-08-agy-v2-session-error-hardening` 同改 `interactive.py` 并同样重建登记包，需在提交前统一重算摘要，避免互相覆盖。**

## Acceptance

- 工具续轮或新轮中 CLI 写入执行器终态错误（令牌过期、本机刷新被拒、上游 401/503 等），公开请求约 5 秒内以错误收口，诊断不再是 `first_output_timeout`，`error_code` 为对应受控码。
- 400 参数错误仍以原 `ModelInputError` 收口；无日志坐标、无 `owner`、未分类终态行（含 `invalid_grant`）均能快速失败；`context canceled`、`model output error:`、`retrying in` 重试行、慢模型最终出字、本轮之前的旧错误不触发失败。
- relay 拒绝刷新离线实测：CLI 写出终态行，本轮数秒内失败，诊断为 `managed_credential_unavailable`。
- 续轮恢复与回执防重沿现有 `agy_tui_native_error` 路径，不新增 409/400 出口；出站仍由原厂 CLI 经原 TLS 发出。
- 制品测试、网关诊断测试、前端构建、离线回环通过，登记摘要已更新。
- R4：独立历史首次提交不被发送器拒绝；提交前超时取消后同文重试完成、用户取消仍拦截；受管刷新快照到期更晚时可停放工具轮的等待截止跟随新快照，不可停放轮次保持原快照到期。

## Next Step

- `git rebase origin/flower2api` 后核对锚点，再实现 `_executor_line` 分类与 `_ExecutorWatch`。
