## 技术方案设计：AGY V2 断连写前取消与主会话检查点无损回滚（红队复核定稿）

### 1. 现有约束与真实锚点

- **涉及模块与真实符号**：
  - 网关（Rust）：
    - `services/gateway/src/service/gemini/driver.rs`：`GeminiOutput::{detached_without_readers, closed}`、`drive()` 主事件循环（`submission_progress`、`previous_tui_tool`、`text_history`、`reconcile_normal`、`unsent_rejection`、`reconcile_agy_closure` 条件）
    - `services/gateway/src/service/gemini/replay.rs`：`ToolReplay::{has_readers, mark_closing, is_closing, read}`、`changes: watch::Sender<()>`
    - `services/gateway/src/service/gemini/continuation.rs`：`ContinuationClaim::restore_unsent()`
    - `services/gateway/src/service/gemini/planning.rs`：`text_history_replay()`、`Continuation::Replay`
    - `services/gateway/src/service/gemini/runtime_transport.rs`：`PreparedTransport::cancel_agy(..., first_output_timeout: bool)`
  - AGY V2 内核（Python）：
    - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py`：`_clone_shadow_checkpoint`、`_recover_shadow_backup`、`_replace_database`、`_valid_restart`、`_select_shadow_fork`、`_choose`、`submit`、`_execute`、`_turn`、`cancel`
    - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/interactive.py`：`Terminal.advance()`（写前 `cancelled.is_set()` 检查）
  - 内核登记发布：
    - `services/orchestrator/agy_kernel_release.py`、`deploy/flower2api/SYSTEM-UPDATES.md`
- **遵循的 `.trellis/spec/` 不变量**：
  - `service-agy-tool-turns-core.md`：已受理续轮保留 `ToolReplay` 供同文重连；`rejected(before_send=true)` 归还原回执；`text_history` 重试遇 `is_closing` 在规划循环内等待终态结算。
  - `service-agy-v2-hardening.md` / `v3-agy-v2-governance-and-recovery.md`：反过度防御红线——可选缓存优化失败必须无感降级到安全冷路径，严禁以 409/503 锁死可继续会话；0700 私有目录内严守防符号链接逃逸校验；`1.6.1` 回滚转录时必须同时清理 `.system_generated/logs/chunks/` 防 `appendMissingFromChunks` 复活旧步骤。

---

### 2. 方案对比（最简基准 vs 完整方案）

| 维度 | 方案 A：仅做网关写前断连取消 | 方案 B：网关 `text_history` 写前取消 + 运行时 1 槽滚动写前快照回滚（免改 sender） | 方案 C：新增 sender 控制协议 + 客户端显式回滚指令 |
| --- | --- | --- | --- |
| 核心思路 | 仅在 `driver.rs` 于 `prompt_write` 前断连时调 `cancel_agy` | ① 网关对 `text_history` 在 `prompt_write` 前无读者断连时复用既有 `cancel_agy(..., true)` 立即写前中止；② 运行时在主轮从 `ready` 起步写前用 SQLite 在线备份保存 1 槽 `rollback/` 快照，下轮历史若与当前已完成 `ready` 或明确失配的 `parked_tool` 失配但精确匹配上一 `ready` 快照，则在关闭热进程后原子回滚并原地 `--resume` | 新增 `x-v3-agy-cancel-reason` 头、更新 `account-sender` 二进制与全部远端容器 |
| 改动范围 | `driver.rs`、`replay.rs` | `driver.rs`、`replay.rs`、`planning.rs`、`execute.rs`、`tui_supervisor.py` + 内核登记包重算 | 额外改动 `sender-protocol`、`account-sender` 及所有运行中容器镜像重建 |
| 优点 / 风险 | 改动极小，能消灭 `b143502c` 写前浪费；但**完全无法解决 `e8ef4c63 → db28f338` 这类已 `prompt_write` 后断连引发的 64 万 token 失缓存** | **零 sender 协议变更、支持零停机热升内核**；同时根治写前空跑（`b143502c`）与写后断连失缓存（`e8ef4c63` / `park_reason=client_disconnected`）；每活跃作用域上限 1 份对话库副本，回滚异常自动降级既有 `history_fork` | 需要全节点重建账号容器，运维与版本矩阵复杂度显著升高，无实质额外收益 |
| 取舍结论 | ❌ 因无法解决已 `prompt_write` 后断连的 640K 失缓存硬伤放弃 | ✅ **推荐**：覆盖核心真实场景、零 sender 变更、复用经线上验证保住前缀缓存的在线备份/回滚原语 | ❌ 过度设计，砍掉 |

---

### 3. 精确契约与数据/接口变更

- **对外 HTTP / 协议 / 数据库 Schema**：**无**任何对外 API、数据库表或 `services/sender/` 协议变更。
- **网关内部改动（`services/gateway/src/service/gemini/`）**：
  1. `replay.rs` & `planning.rs` & `execute.rs`（消除订阅与收口竞态，采纳红队 P1-1）：
     - 新增 `ToolReplay::wait_no_readers(&self)`：等待 `self.changes.closed().await`（`watch::Sender::closed()` 在 `receiver_count() == 0` 时就绪）。
     - 新增 `ToolReplay::try_mark_closing_if_no_readers(&self) -> bool`：持 `self.frames` 锁检查 `self.changes.receiver_count() == 0`，为真时置 `state.closing = true` 返回 `true`，否则返回 `false`。
     - 新增 `ToolReplay::try_subscribe_text_history(&self, now: Instant) -> Option<ReplaySubscription>`（持有 `Arc<ToolReplay>` + 已订阅的 `watch::Receiver<()>` 守卫）：**在 `self.frames` 同一把锁内**校验 `!is_closing && text_history_readable` 后调用 `self.changes.subscribe()`，把活跃订阅句柄随 `Continuation::Replay` 一并传给 `replay_response`；若锁内已被抢先置为 `closing`，直接返回 `None` 让 `text_history_replay()` 留在规划循环内 `wait_terminal().await; continue;`，彻底杜绝 503 竞态。
  2. `driver.rs`（采纳红队 P0-1、P2-1）：
     - 保留 `GeminiOutput::closed()` 原语义不变（保证 `stream_and_parking.rs` 既有测试与写后 `ToolReplay` 100% 兼容）。
     - 新增 `GeminiOutput::wait_pre_write_detached(&self)`：先 `primary.closed().await`，再等待 `replay.wait_no_readers().await`。
     - 在 `drive()` 的 `tokio::select!` 循环中，**严格限定**为 `text_history && transport.is_agy_tui() && !submission_progress && previous_tui_tool.is_none() && !cutting_over && output.replay.is_some()` 时启用 `_ = output.wait_pre_write_detached()`（明确排除停放工具冷回填 `!text_history` 与热工具续轮 `previous_tui_tool.is_some()`，防止锁死工具批次）：
       - 触发后先调 `replay.try_mark_closing_if_no_readers()`；若返回 `false`（并发同文重读者已持锁订阅），`continue` 继续正常执行，不误杀；
       - 若返回 `true`，置 `pre_write_downstream_closed = true` 并退出主循环。
     - 退出循环后：`downstream_closed` 包含 `pre_write_downstream_closed`；诊断仍准确记为 `observer.finish("cancelled", Some("downstream_body"))`；向 `cancel_agy` / `reconcile_agy_closure` 传入 `allow_retry = text_timeout || pre_write_downstream_closed`（复用既有 `AGY_FIRST_OUTPUT_TIMEOUT` 私有头，确保监督器在写前退出时不落 `cancelled/` 墓碑，客户端立即同文重试不撞 409）。
     - **修复 `reconcile_normal` 漏口并删冗余对账（`driver.rs:1889, 1994`）**：
       - 在 `reconcile_normal` 收口循环中，复用主循环对 `attempt_id`、`account.id`、环境、适配器修订与 `credential_generation` 的核验，收到可信 `event["type"] == "rejected" && event["before_send"] == true` 时立刻置 `unsent_rejection = true; break;`；
       - 将 `driver.rs:1994` 的 `reconcile_agy_closure` 条件收紧为 `if !finalized && !unsent_rejection && Instant::now() < reader.deadline`，避免 `rejected` 已终结还无谓请求终态对账，直接进入第 2146 行 `claim.restore_unsent().await?`。
- **AGY V2 内核改动（`agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py`）**：
  1. **进入 `_turn()` 前统一签发 `BeforeSendRejected`（采纳红队 P0-1）**：
     - 在 `_execute()` 异常处理中，若 `not entered_turn` 且 `cancelled.is_set()` 且 `isinstance(error, InputError) and str(error) == 'request_cancelled'`（覆盖 `_wait_for_worker_slot` 排队、影子等待、PDF/历史准备阶段），统一包装为 `BeforeSendRejected(error)` 签发 `rejected(before_send=True)`（此时 100% 未进入原厂写入边界，避免误落 `job_finalized(cancelled)` 触发网关 `failed`）。
  2. **目录与安全发布协议（采纳红队 P1-2）**：
     - 每个主作用域 `folder = self.sessions / scope` 下维护单一滚动目录 `folder / 'rollback'`：
       - **安全发布顺序**：拍摄新快照前**先 `unlink(missing_ok=True)` 删除旧 `rollback/restore.json`**（立即失效旧清单，杜绝“新 DB 配旧清单”错配）→ 用 `sqlite3.connect(source_db.as_uri() + '?mode=ro', uri=True, timeout=0)` + `BEGIN` + 校验 `latest == (ready['step'], 15, 3)` + `src.backup(dst)` 写入 `backup.db.tmp`（`0o600`）并 `os.replace` 至 `backup.db` → 最后 `atomic_json(rollback/restore.json, ...)` 发布新清单（含 `schema_version: 1`、`scope`、`workspace`、`source_db`、`backup_db`、`transcript`、`transcript_size`、`compact_size`、`full_size`、`checkpoint`）。
       - **拍摄时机**：仅当 `scoped and ready and ready.get('phase') == 'ready' and ready.get('structured_history') and ready.get('history_key') and _valid_restart(ready.get('restart'), ...) and not imported and not value.get('mcp_upgrade') and not required_actor` 时，在 `_turn()` 写 `active_state` 之前（`actor` 空闲未写入）拍摄。
       - **不覆盖原则与 Fail-open**：从非 `ready` 态（如 `parked_tool`）起步时不覆盖既有 `rollback/`；当发生 `mcp_upgrade` / 换工作区并成功落盘新 `ready` 后清理过期 `rollback/`；拍摄遇 SQLite 锁忙/步骤不符/IO 异常时清理残余并记警告，绝不阻断正常主轮。
  3. **首批回滚适用范围与严格校验（采纳红队 P1-3、P1-4）**：
     - **保留既有机制优先级**：`timed_out_input` 继续走 `_text_timeout_history()`，`phase == 'active'` 与 `InterruptedConversation` 继续走既有未决/中断保护，不越界覆写。
     - **首批回滚仅覆盖两类真实高发且已收口的失配态**（须同时满足 `shadow_fork is None`、`checkpoint_scope` 非空、`bool(history)`、`not followup`、`not cold_receipt`、`not history_fork`、`original is None`、`chosen[4] is None`）：
       1. `previous.get('phase') == 'ready'` 且 `previous.get('structured_history')` 且 `previous.get('history_key')` 与当前 `history` 失配（即 `e8ef4c63 → db28f338`）；
       2. `previous.get('parked_tool')` 且入站 `body['contents']` 尾轮不含匹配 `functionResponse`（即客户端断连后 `park_reason="client_disconnected"` 留下的停放态，如 `b143502c`）。
     - **只读候选校验 `_select_rollback_checkpoint(folder, value, history, chosen_revision)`**：
       - 严格路径校验（覆盖 `folder`、数据库、三份转录、`chunks/` 及其父目录均在 `folder` 内且无 symlink 逃逸）；
       - 校验 `saved['checkpoint']` 为合法 `phase == 'ready'`、`structured_history=True`、同 `model`、同 `kernel`、通过 `_valid_restart(saved['checkpoint'].get('restart'), scope, chosen_revision, value['environment_generation'])`（含 `restart['source_sha256'] == interactive.SOURCE_SHA`）、`_matches_history(saved['checkpoint'], value, _history_key(history), history=history)` 精确命中、且 `backup.db` 存在可读、三份转录记录长度合法；
       - **防重键完全沿用 `_choose()` 规范化规则**：基于 `saved['checkpoint']` 的 `history_key` 计算 `canonical_key` / `full_key` 与适用的 `recovery-` 键，执行 `_guard_prompt_receipts(folder, keys)` 保留 `cancelled/` 与 `unresolved/` 拦截。
     - **同步切换执行元组（采纳红队 P1-3）**：命中后在 `submit()` 内同步更新 `previous = saved['checkpoint']`、**`chosen = (previous, *chosen[1:])`**、`parked = None`、`value['rollback_from'] = saved`，再复用 `submit()` 原有 `mcp_upgrade` / `_split_frozen_tools` / `pinned_prompt` / `reminder` / `lazy_hint` / `cwd_hint` 全部校验。
  4. **回滚应用与崩溃互斥补偿（采纳红队 P1-2、P1-5）**：
     - **影子入口互斥**：`_select_shadow_fork()` 检查到 `candidate_folder / 'rollback' / 'applying.json'` 存在时，直接跳过该候选并走冷降级，绝不借用待恢复工作区。
     - **崩溃补偿入口**：若上次进程在换库后崩溃遗留 `rollback/applying.json`，`_choose()` 仅做只读识别（不锁内改磁盘），将该待补完清单挂给主轮 `value['rollback_pending']` 并同步切换 `previous`/`chosen`；真正磁盘补完统一推迟到 `_execute()` 取得 `self.attached` 独占权且等待 `shadow_attached` 与 `_reaping_scopes()` 全部退出后执行。
     - **分阶段原子应用 `_apply_rollback_backup(folder, plan)`**：
       1. 在 `_execute()` 工作线程中先等 `shadow_attached` 退出并恢复 `shadow/`，再弹出并关闭 `self.idle.pop(scope, None)`（`_begin_reap_locked` + `_close_reaping_entry`）并等 `scope not in self._reaping_scopes()`；
       2. 换库前复验全部路径/symlink 边界、UUID、步骤、`backup.db` 存在性与转录长度；此阶段失败不写 `applying.json`，返回 `BeforeSendRejected(InputError('agy_tui_history_mismatch'))` 无感降级冷路径；
       3. 原子写 `applying.json` 后执行 `_replace_database(backup, source_db)` → 仅截断变长的三份转录 → 删除 `logs/chunks/` → 清理 `TOKEN_PATH` → `atomic_json(folder / 'session.json', checkpoint)` → 成功后才 `unlink(applying.json)` 并清理 `rollback/`；
       4. **换库后若遇磁盘故障，严禁删除 `applying.json`**，保留恢复哨兵供后续补偿，本次返回 `BeforeSendRejected(InputError('agy_tui_history_mismatch'))` 让网关改走独立冷路径隔离原工作区。

---

### 4. 并发、超时与失败回滚路径

- **并发 / 重入 / 幂等**：
  - 网关侧：`ToolReplay::try_subscribe_text_history()` 与 `try_mark_closing_if_no_readers()` 共用 `self.frames` 互斥锁，彻底消除订阅/收口交错 503；若并发同文重试已持订阅守卫，取消中止、共享输出；若收口先完成，并发重试留在 `text_history_replay` 等待 `restore_unsent` 结算后重新认领。
  - 监督器侧：`self.attached` 串行化主轮写操作；`shadow_attached` 互斥保护 `shadow/`；`applying.json` 阻断 `_select_shadow_fork()` 误借待恢复工作区；`rollback/` 与 `shadow/` 目录隔离互不干扰。
- **竞态窗口（网关取消与 `prompt_write` 并发）**：
  - 取消先于 `prompt_write` 到达（含排队/准备阶段与 `interactive.py:1559`）：统一返回 `rejected(before_send=True)`，不写 `cancelled/` 墓碑，网关直接跳过 `reconcile_agy_closure` 并 `claim.restore_unsent()`，零污染；
  - `prompt_write` 抢先 2ms 写入后取消：继续沿既有未决/取消路径安全收口；若是已收口 `ready` 或失配 `parked_tool`，下轮改问由 `rollback/` 无损恢复原会话。
- **超时与资源回收**：
  - `reconcile_normal` 沿用既有 `AGY_JOB_CLOSE_LIMIT`，收到可信 `rejected(before_send=True)` 立即结束；
  - `_save_rollback_checkpoint` 使用 `timeout=0` 只读连接不阻塞主轮，磁盘占用严格封顶每活跃作用域 1 份对话库。

---

### 5. 真实行为验证计划

- **网关 Rust 单测（`services/gateway/src/service/gemini/tests/`）**：
  1. `pre_write_text_history_disconnect_cancels_before_prompt_write_and_restores_receipt`：验证 `text_history` 在 `worker_acquired` 后、`prompt_write` 前断连无读者时发 `cancel_agy(..., true)`、捕获 `rejected(before_send=true)`、**不触发 `reconcile_agy_closure`**、执行 `restore_unsent()`，紧接着同文重试成功无 409；
  2. `pre_write_disconnect_keeps_alive_when_replay_reader_attached` + **订阅与收口精确交错并发测试**：验证先订阅后断连保活、先收口后重试留在规划循环等结算无 503；
  3. `parked_tool_cold_backfill_and_hot_tool_continuation_skip_pre_write_cancel`：验证停放冷回填（`!text_history`）与热工具续轮均不走写前断连取消，满槽/排队期间断连不锁死 409；
  4. `post_prompt_write_disconnect_still_keeps_replay_alive`：验证越过 `prompt_write` 后断连仍保留 `ToolReplay` 供同文重连。
- **AGY V2 内核 Python 单测（`agy-candidates/tui-1.5.20/services/orchestrator/test_tui_checkpoint_resume.py`）**：
  1. `test_pre_turn_queue_cancel_emits_before_send_rejected`：验证在 `_wait_for_worker_slot` 排队阶段取消签发 `rejected(before_send=True)`；
  2. `test_rollback_recovers_after_post_write_disconnect_completed_turn`（真实复刻 `e8ef4c63 → db28f338`）：验证真实 SQLite + 三份转录 + `chunks/` 无损回滚，同步切换 `chosen` 元组并原地 `--resume` 原 `conversation_id` 无冷导入；
  3. `test_rollback_recovers_after_client_disconnected_parked_tool`（真实复刻 `b143502c`）：验证停放后无 `functionResponse` 改问走回滚恢复；携带合法 `functionResponse` 仍走正常 `parked_tool` 不误回滚；
  4. `test_rollback_preserves_timed_out_input_and_guards`：验证 `timed_out_input` 保留 `_text_timeout_history()` 优先级，`cancelled/`、`unresolved/`、`recovery-` 与系统词变更仍严格拦截；
  5. `test_rollback_survives_shadow_fork_and_staged_crash_recovery`：验证 `away_summary` 影子克隆不破坏 `rollback/`；模拟换库前失败与换库后故障（保留 `applying.json`），验证重启后 `_select_shadow_fork()` 跳过待恢复候选且下一主轮在独占下幂等补完恢复；
  6. `test_rollback_publish_invalidates_old_manifest_and_fails_open_on_corrupt_or_symlink`：验证快照滚动先失效旧清单，以及缺库/损坏/symlink 越界时安全降级 `agy_tui_history_mismatch` 不破坏原 `session.json`。
- **内核登记包与写后门禁**：同步运行两次确定性内核登记包重建并更新 `agy_kernel_release.py` 与 `SYSTEM-UPDATES.md`，全量跑定向 `cargo test` + `pytest`，并执行 `ftl red-team --mode diff` 写后异构复审。
