---
applies_to: [services/orchestrator/**, services/gateway/src/service/tui_*.rs]
triggers: [V2工具回执回归, CC V2正文上限, native_cc缓存断点]
---

# V2 工具回执回归与 CC V2 运行时加固

## V2 工具回执的原轮续接与独立历史（场景与回归）

> 核心接口与矩阵见 [v3-claude-v2-tool-receipts.md](./v3-claude-v2-tool-receipts.md#v2-工具回执的原轮续接与独立历史)。

### 5. 场景

- 父轮发出 Read 后，客户端执行一次。回传图片及 `[Image: original …]` 后沿原进程继续，模型实收原图及完整说明。
- A 处理 Read 回执期间，B 交回同组结果及不同的合法历史。B 可在 A 在途时通过独立工作区完成。A 和 B 的后续工具各自回到发出它的执行。
- 原窗口带完整合法历史时，先接回已保存会话。原进程退出且恢复不可用时，以公开历史继续，先前工具结果作为历史输入。
- 仅在回执旁添加文字也会先尝试原轮。准备许可和实际提交事实分别从账本与发送器核对。
- 入口收到压缩摘要、两个原 Read 的图片回执及尾部系统行时，按原 ID 和参数定位当前组。只拿同会话的另一份旧检查点比较前缀会误拒，先用完整工具组定位真实修订。新进程使用这次压缩正文。开头一致的普通分支沿各自等待期限接收回执。
- 普通续问中同时有文本文档、内嵌 PDF 和 URL 时，模型依次接收原文字和两个附件提示。原回执追加 `web_fetch` 或远程 MCP 声明时，仍按原 ID 交回客户端结果。需要强制调用工具时，`tool_choice` 应指向仍可执行的工具。

### 6. 回归

- `receipt_fork_keeps_the_parent_claim_and_deduplicates_its_own_intent` 验证分支的领用、准备失败归还、完成重复及主体、会话、账号和绑定校验。
- `test_question_after_interrupted_tool_uses_closed_history` 核对同条或分行的新增文字、旧结果复用、系统提醒与改写工具的拒绝，以及有两条旧修订时的新代独立准备。`test_interrupted_receipt_can_move_after_its_worker_exits` 核对两条有效旧修订的同代换核。仍在等待工具的组继续保留原归属。
- `python3 -B services/gateway/tests/native_rate_limit_fixture.py --v2-receipt-race` 覆盖原轮真实在途、条件认领竞争和原轮刚完成。核对纯工具结果、普通 Messages 无头会话、错误归属、原组消费次数、回复 ID 及实际投递次数。
- 同一夹具的 `--v2-install-interrupted` 覆盖真实安装前驱的网关绑定、匹配私有明细后的两路同 session 读取、旧结果保留、一次模型投递，以及非安装明细的拒绝。
- 同一夹具的 `--v2` 覆盖已退出原轮的通用准备拒绝、旧发送器失联、账号停接和范围越界。先模拟旧请求返回 502，再并发原样重发，核对旧提交仍登记及新增一次投递。
- `test_cc_fork_scope_is_bound_to_the_current_receipt_revision` 验证同账号同修订的摘要、续轮选项变化及旧记录的回执领用。
- 隔离公开回放须核对父前与父后分支、父子并发、相同输入重读、错归属、改回执以及分支新工具的实际收件和客户端执行次数。原工具仅执行一次，先前历史工具执行次数为零。
- 固定 2.1.293 的完整父轮和回执与普通 Messages 各自复跑。完整 CC 对照逐字段比较实际父、子模型正文，覆盖未登记子代理 ID 的单独拒绝和正常父回执。
- `test_receipt_fork_borrows_only_the_waiting_parents_existing_spare` 与 `borrowed_receipt_fork_preserves_the_last_sender_slot` 核对物理上限、发送器余位及原回执认领。隔离回放在单普通槽上延迟父原回执，核对分支先交付、原父进程复用、物理满额和第二条分支争用。
- `test_tui_continuation.py` 核对图文、追加工具声明、在途独立历史后的子轮工具归属、热续和磁盘根摘要及降额 JSON 等价重试。`test_tui_recovery_attempts.py` 核对未知、有效恢复及新工具已交付的持久状态。
- `test_compacted_receipts_route_around_unrelated_checkpoint` 核对原样接续、压缩分流、工具参数变更和新组归属。`test_compacted_receipts_park_the_original_when_the_only_slot_is_full` 核对单物理位下的持久停放及准备取消后的冷恢复。`verify_tui_cold_history.py --compacted-receipts sse|json` 核对公开 200、模型实收双图、并发重发单次投递、旧 PID 退出和下一组回执成功。
- `verify_tui_cold_history.py --compacted-install-handoff sse|json` 核对真实安装前驱、原修订只消费一次、双图及下一组回执。`test_install_handoff_keeps_compacted_receipts_available_after_cancel` 核对不同代次进程使用实际共享库及准备中断恢复。
- `verify_tui_cold_history.py --magpie-tui-compatibility live|restart` 核对文档投影及带可选服务端声明的热回填与冷回填。`test_ordinary_documents_and_server_declarations_keep_tool_receipt` 核对断点、数据变更、有效目录和原修订。`verify_tui_websearch_pty.py --case sse` 回归独立搜索及同会话后续 Read。
- `verify_tui_tool_continuation.py --cli-version 2.1.293|2.1.321 --cache-ttl off|5m|1h` 使用真实 CLI 和本地模型，核对 Read 执行一次、热续原进程、存量旧窗口继续、超过 4 MiB 的多图历史及稳定前缀。`--api-parallel-restart` 核对普通 API 并行图文回执、发送器重启和原响应重读；`--fail-first-large` 核对明确未提交的重试。


## Scenario: CC V2 账号运行时正文上限、断流防重边界与 `native_cc` 缓存断点保护（v1.60.0–v1.60.18）

### 1. Scope / Trigger

- Trigger：CC 2.1.293 大上下文/带图请求超过旧 10 MiB 限制或 `/transport/offer` 二次编码膨胀导致 502/503；拒答流内 502 与 120s 断流 409 死锁；`native_cc` 剥离内层 CLI 自动 `system` 缓存断点导致持续冷写；`tui_v2` 子代理提醒漂移。
- 实现依据：`images/account/{tui_messages.py,tui_direct.py,tui_session.py,tui_source.py,tui_cold_history.py,tui-mod/hooks/opening-usage.cjs}`。

### 2. Signatures

- `tui_messages.py` 常量：`INGRESS_BODY_LIMIT = 100 * 1024 * 1024`、`OUTBOUND_BODY_LIMIT = 128 * 1024 * 1024`（网关 `request_body_codec.rs::INGRESS_BODY_LIMIT` 与 `tui_sender.rs::OUTBOUND_BODY_LIMIT` 保持同口径）。
- `tui_direct.py`：`tool_progress(step)`、私有策略证据键 `_tui_policy_evidence`。
- CC V2 受管直发的 `/transport/empty-context` 仅关联当前响应的 `ticket`。正常终态携带 `opening`、`usage`，源流失败只回传固定 `error` 类型。
- `tui_cold_history.py`：`append_subagent_reminder(messages, reminder)`、缓存断点预算投影。

### 3. Contracts

- **正文上限与 `/transport/offer` 防膨胀**：CC V2 入站 Messages 正文上限统一为 `100 MiB`（`INGRESS_BODY_LIMIT`），CLI 组装后含原生系统词与工具元数据的出站/控制信封上限统一为 `128 MiB`（`OUTBOUND_BODY_LIMIT`）。`opening-usage.cjs` 与 `tui_session.py` 对 `/transport/offer` 避免大上下文二次编码膨胀超限。
- **拒答流、断流边界与 `actor_dead_or_claimed` 拆码**：`tui_direct.py` 放行完整 `refusal` 结束原因并为残缺/空 `refusal` 保留 `_tui_policy_evidence`，`tui_source.py` 在 200 SSE 后续错误经网关投影清洗。`opening-usage.cjs` 落盘 `blocked` 并记录半帧/超时断流边界；`tui_session.py` 复用 `tool_progress()` 识别确认超时/5xx/半帧断流为可重试，同时保留已交付工具防重放边界。拆分原混码 `actor_dead_or_claimed`：无已发送认领的死进程经检查点防重核验后报 `ACTOR_MISSING`，存活无认领且 `expected` 为空报 `RECEIPT_MISMATCH`，真并发在途保留 409。
- 直发无工具的 `model_context_window_exceeded` 依正常文本协议结束。2.1.293 零内容块丢失结束用量时，旁读同一原流的 `message_start`、`message_delta` 和 `message_stop`，用同一票据补回 CLI 省略字段。输入或缓存的末帧值为 `null` 时沿用开场已知计数。未知缓存字段省略，输出量须由末帧明确提供。真实错误沿已有脱敏通道交付。
- **`native_cc` 系统断点保留与 `tui_v2` 提醒锚定**：`tui_cold_history.py` 在 4 断点预算内优先保留内层 CLI 的 `system` 自动缓存断点，避免长会话反复冷写；`append_subagent_reminder` 将 `tui_v2` 子代理提醒锚定到首条真实用户消息（而非末条），防止多轮续接时前缀漂移。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 入站正文 `<= 100 MiB` 且 CLI 出站信封 `<= 128 MiB` | 正常直发与 `/transport/offer` 交付 |
| 超过 `INGRESS_BODY_LIMIT` / `OUTBOUND_BODY_LIMIT` | 在入口/发送器边界按明确体积错误拒绝 |
| 死进程且检查点确认未交付工具 | 返回 `ACTOR_MISSING` 交由网关冷恢复，不再锁死 409 |
| 进程存活且无认领、`expected` 为空 | 返回 `RECEIPT_MISMATCH`，打破 409 自锁 |
| 完整 `refusal` 或残缺策略拒答 | 保留 `_tui_policy_evidence` 供网关落盘会话封禁后返回清洗错误帧 |
| 达到上下文上限且原生终态完整 | SSE 或 JSON 交付原停止原因和实际用量，迟到的 `/complete` 不会再次发布尾帧 |
| 零内容块缺失末帧、跨票据、用量冲突或已有未闭合工具 | 保留原错误，避免用残缺响应伪造成功 |

### 5. Scenarios and Examples

- 正常：包含多张截图与长工具历史的 18 MiB CC V2 请求穿过网关、sender HTTP 入口与 `opening-usage.cjs` `/transport/offer` 顺利直发。
- 边界：`native_cc` 请求在调用方已有 3 个缓存断点时仍保留内层 CLI `system` 断点（合计 ≤ 4），次轮 `cache_read_tokens` 稳定命中。
- 即使上游返回 HTTP 200 和零块停止原因，随后到达的 `error` 仍须交付一次错误。只在同一响应完整闭合后补齐终态。
- 错误用法：仅放宽网关入口上限至 100 MiB 而忘记同步放宽 `tui_source.py`/`tui_direct.py`/`tui_sender.rs` 出站上限（128 MiB），导致 CLI 拼装原生提示词后在 sender 返回 502。正确处理：网关入站、CLI `/transport/offer`、sender 出站三处上限成对维护。

### 6. Tests Required

- `images/account/test_tui_opening.py`、`test_tui_direct.py`、`test_tui_source.py`、`test_tui_session.py`、`test_tui_recovery_attempts.py`：验证 100/128 MiB 上限、大上下文 `/transport/offer`、拒答流证据、断流防重边界及 `ACTOR_MISSING`/`RECEIPT_MISMATCH`/真 409 三态拆分。
- `verify_tui_installed_direct_stop.py --reason model_context_window_exceeded --representation sse|json` 覆盖有正文、`--empty-text`、`--empty-content` 和零块叠加 `--omit-message-stop`。核对一次用量、唯一末帧、原流错误和同会话下一问。
- `images/account/test_tui_cold_history.py`：验证 `native_cc` 预算内保留 `system` 缓存断点与 `tui_v2` 首条用户消息锚定子代理提醒。
