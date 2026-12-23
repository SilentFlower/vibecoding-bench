## 技术方案设计：CC V2 子代理原账号满额/不可用自动切号（写前红队收紧定稿）

### 1. 现有约束与真实锚点

- **线上故障实证（US `flower2api_claude_vip` / 令牌 `id=4` `allowed_accounts=13,12`）**：
  - 会话 `18b5cf59-5ca7-47a1-9048-3e8ef215b7c9` 最初运行在 CC V2 账号 12（`1-5续费`），派生 3 个后台 Explore 子代理（`ab5683dca17ef1410`、`a4f5e061b19b73825`、`a5bb3d7...`），网关在 `tui_native_turns` 写入 3 条 1 小时有效期的 `#...A<sha256(agent_id)>` 路由回执（至 `04:09:14Z`）。
  - `03:14:29Z` 账号 12 触发上游 429（`5 小时限额已满`，冷却至 `04:10:00Z`），而同池账号 13（`1-14续费`）完全健康（5h 用量仅 6%）。
  - `03:17:40Z` 主代理顺利切至账号 13（`tui_session_origin=external_import`）并更新 `gateway_session_bindings`；但 3 个子代理（含后续主代理对其 Resume）持续携带 `x-claude-code-agent-id`：
    1. `active_agent_account()` 命中账号 12 的 `#A` 回执返回 `Some(12)`；
    2. `dispatch.rs:971` 将 `history_can_move` 锁死为 `false`、`L1015` 将 `can_reselect` 锁死为 `false`、`L1019` 将 `candidates` 锁死为 `&[12]`；
    3. `select_v3_account(&[12])` 因账号 12 满额即刻返回 `503 Service temporarily unavailable`，连续 3 分钟 100+ 次重试全部失败。
- **涉及模块与真实符号**：
  - `services/gateway/src/service/gateway/dispatch.rs`：`tui_subagent` / `tui_format` / `replay_route` / `tool_owner` / `agent_account` / `history_can_move` / `forced_owner` / `portable_fork` / `can_reselect` / `select_v3_account` / `prepare_tui` / 429 与容量重试环
  - `services/gateway/src/service/tui_native_drain.rs`：`claim()`（`L1161-L1172`）与 `ReceiptFork::claim()`（`L800-L869`）双向原子互斥；`active_agent_account()`（`L367-L399`，原契约与单测不变）
  - `services/gateway/src/service/tui_backend.rs`：`begin_v2()`（透传 `request_key: Option<&[u8; 32]>` 给 `claim()`）
  - 容器运行时已就绪锚点（**只读复用，零改动**）：
    - `images/account/tui_session.py`：`can_import` / `public_history` / `history_branch`（`L3061-L3066, L3145-L3147`）、`independent_child` 降级至 `(*session_scope, "client-history", uuid4().hex)`（`L3436-L3437, L3522-L3528`）、`_eligible` 仅消耗普通并发位（`L2938-L2940`）
    - `images/account/tui_reconnect.py`：`agent_tool()` 按 `session_scope = (*identity, agent_hint)` 查回分叉子进程（`L144-L166`），确保切号后第 2 轮工具回填直接命中新账号热进程
    - `images/account/tui_source.py`（`L460-L461`）与 `services/gateway/src/service/tui_sender.rs`（`L995-L998, L1137-L1150`）：`managed_oauth` 下自动协商 `receipt_fork_session_protocol=1` 并回传合法 `agent_session`
- **遵循的 `.trellis/spec/` 不变量**：
  - `.trellis/spec/gateway/backend/service-cc-v2-websearch-and-hardening.md`、`.trellis/spec/orchestrator/backend/v3-claude-v2-tool-receipts.md`：保留原账号优先命中、保留未配对工具结果拦截与 `native_summary`/`web_search`/`permission_classifier` 隔离，不放松 `subagent_binding` / `subagent_ambiguous` 防伪造拒绝，不破坏 `credential_ownership` 交接锁定。
- **写前红队审查（`rt-mxzlc15k-816171`，Codex）分诊采纳记录（全部 6 项采纳，0 驳回）**：
  - ✅ **P0-1（跨网关先分叉、后热续双投）**：在 `tui_native_drain::claim()` 的原轮 `UPDATE` CAS 补齐与 `ReceiptFork::claim()` 对称的 `AND NOT EXISTS`（核对同请求摘要 `!fork:<hex(key)>` 活跃行与未过期 `#<until><sep><tool_digest(fork:<hex(key)>)>` 终态标记），冲突时直接返回 `409 Conflict`，建立跨网关双向原子互斥。
  - ✅ **P1-1（切号后断流重连命中 `replay_route` 报 400）**：拆分为 `agent_portable`（不排除 `replay_route`）与 `agent_can_move = agent_portable && replay_route.is_none()`；经过身份/后端/授权核验的 `replay_route`（覆盖 V2 与 `native293`）优先于旧 `#A` 线索且禁止重放期间换号。
  - ✅ **P1-2（`prepare_tui` 通道 503 映射为 `ServiceUnavailable` 漏网）**：在 `dispatch.rs:1676` 统一承接 `prepare_tui` 的 `TuiSenderUnavailable | ServiceUnavailable`（均为明确投递前准备通道故障，`!auxiliary`），补齐首轮与工具续轮重选，保留 `TuiInput`/`TuiSubagentAmbiguous`/`Conflict`/`BadGateway` 原拒绝。
  - ✅ **P1-3（停放后工具续轮遇 `TuiSubagentCapacity` 无法切号）**：`TuiSubagentCapacity` 分支对齐 `AdmissionLimited`，对通过完整历史校验、未投递且仍在期限内的 `owned_tool_group || returning_tool` 允许撤回原准备、置 `history_fallback = true` 并排除原账号切号。
  - ✅ **P1-4（已有 `receipt_fork` 时首轮直接跳过健康原账号）**：`portable_fork` 改为 `history_can_move && replay_route.is_none() && (history_fallback || (fork.is_some() && agent_account.is_none()))`，确保存在有效 `agent_account` 时始终先尝试原账号。
  - ✅ **P2-1 [BLOAT]（消除冗余状态位与不可达单账号扫描）**：取消单独的 `agent_fallback` 布尔值，统一用 `owner_released = portable_fork || (agent_can_move && (owner_excluded || scheduling_conflict_retries > 0))` 推导候选池释放；删除因 `L1136` `scheduling_request.is_some()` 提前返回而不可达的单账号扫描。
- **写后第 1 轮红队审查（`rt-mxzmqkqe-bcf282`，Codex）分诊采纳记录（全部 5 项采纳，0 驳回）**：
  - ✅ **P0-1（PostgreSQL `READ COMMITTED` 并发双投窗口）**：`ReceiptFork::claim()`、`claim_with_request_key()` 与 `confirm_recovery()` 均在事务首句通过标准 SQL（`UPDATE tui_native_turns SET version=version WHERE ...`）共同锁定原工具行（覆盖 `tools`、`!tools` 及 `ORPHANED_WAITING`/`ORPHANED_UNKNOWN`/`UNDELIVERED` 关联父行），再在独立语句的 post-lock 快照上执行双向 `NOT EXISTS` 互斥检查与写操作，兼顾 SQLite WAL 与 PostgreSQL。
  - ✅ **P0-2（`confirm_recovery()` 绕过跨网关分叉互斥）**：`ReceiptRow::pending()` 与 `NativeTurn` 透传 `recovery_request_key: Option<[u8; 32]>`，`confirm_recovery()` 复用同一行锁与 `!fork:<hex>` / 未过期 `#<until><sep><fork_digest>` 双向互斥查询（覆盖冷恢复与已退场旧轮活体热接管），冲突返回 `409 Conflict`。
  - ✅ **P1-1（明确 4xx 拒绝的独立分叉残留 1 小时终态阻塞原账号重试）**：`NativeTurn::retire_rejection()` 对 `self.fork == true` 直接释放本次 `!fork:<key>` 占位而不落 `#<until><sep><fork_digest>` 终态摘要，避免备用账号返回明确 HTTP 429 后误杀原账号恢复后的合法原样重试。
  - ✅ **P1-2（健康原账号命中 `local_fork` 后容量不足/429 无法切向备用账号）**：在 `dispatch.rs` 命中 `local_fork` 后放开 `can_reselect = can_reselect || (local_fork.is_some() && history_can_move && replay_route.is_none())`，并在准备期容量/准入/调度冲突与 429 重选分支中同步置 `history_fallback = true`。
  - ✅ **P2-1 [BLOAT]**：将 `tui_native_drain::claim()` 兼容测试包装严格收窄至 `#[cfg(test)]`。
- **写后第 2 轮红队审查（`rt-mxznze57-776eaa`，Codex）分诊采纳记录（全部 2 项采纳，用户显式授权执行第 3 轮复核）**：
  - ✅ **P0-1（明确拒绝释放 `!fork` 后复用确定性行 ID 被旧 `Delivery` 回调误覆写）**：`Delivery` 新增 `retired: AtomicBool` 与 `revoke_mutation()`；`release_tui_before_model()` 与 `Drop for NativeTurn`（未提交释放路径）在删/还占位前先撤销共享 `Delivery` 的数据库变更权，`Delivery::retire_unreadable_fork()` / `cancel()` / `acknowledge()` 遇 `retired=true` 立即无操作返回，彻底杜绝旧 4xx 响应交付或迟到维护取消误写新认领。
  - ✅ **P2-1（PostgreSQL 并发互斥测试入口）**：抽出双驱动共享断言 `verify_confirm_recovery_and_concurrent_fork_claim_mutex(driver, dsn)`，补齐 `#[ignore]` PostgreSQL 多连接运行入口（`FLOWER_TUI_DRAIN_MUTEX_TEST_PG_DSN`）。

### 2. 方案对比（最简基准 vs 完整方案）

| 维度 | 方案 A：纯网关单层容灾切号 + 双向原子互斥（推荐） | 方案 B：跨层迁移 `#A` 回执 + 容器新增子代理转移协议 |
| --- | --- | --- |
| 核心思路 | 复用容器端已完备的 `independent_child`（首轮）与 `history_branch`（工具历史）承接能力，仅在网关 `dispatch.rs` 引入精确资格 `agent_portable`/`agent_can_move` 并由 `owner_released` 统一控制候选释放，同时在 `tui_native_drain::claim()` 补齐跨网关先分叉后热续的双向互斥 CAS。 | 除网关外，还改写 `tui_native_turns` 的 `#A` 行归属（与 `tui_upstream_pool_turns.retain_agent` 耦合），并在容器侧新增跨账号子代理交接协议位与新镜像能力标签。 |
| 改动范围 | `dispatch.rs` + `tui_backend.rs` + `tui_native_drain.rs`（合计约 85 行生产代码）+ 网关集成/并发测试；**零容器改动、零协议升级、零 DB 迁移**。 | 跨 Rust 网关 + Python 容器运行时 + `tui_session_pool` 外键协同 + 滚动升级双协议兼容。 |
| 优点 / 风险 | **优点**：单层最小手术；原账号健康时优先命中零回归；切号后容器以普通排队位执行（反伪造零降级）；切号后第 2 轮工具续轮与断流重放均直达新账号；跨网关逆序竞争零双投。<br>**风险**：切号后若该子代理后续发一轮**无 `tool_result`** 的纯文本跟进且原账号仍在满额冷却中，会先对原账号做一次 ~1ms 本地内存选号判定再切新账号（零网络开销）。 | **B 硬伤**：改写/删除 `#A` 行会破坏上游会话池保护语义，并引入不必要跨层协议复杂度。 |
| 取舍结论 | ✅ **推荐**（单层最小手术、双向互斥闭环、零协议/库变更） | ❌ 因跨层耦合与过度设计放弃 |

### 3. 精确契约与代码变更

- **对外 API / HTTP 头 / DB Schema / 账号容器协议**：**无任何变更，无数据库迁移**。
- **1. 精确拆分子代理可独立执行资格与迁移资格（`dispatch.rs`）**：
  ```rust
  let has_tool_result = tui_tool_history::has_result(&body_map);
  let agent_portable = tui_subagent
      && scheduling_request.is_some()
      && summary.is_none()
      && !web_search
      && !permission_classifier
      && auxiliary_session_prefix.is_none()
      && if has_tool_result {
          history_verified && fork_input.is_some()
      } else {
          tui_format == Some("claude_code")
      };
  let agent_can_move = agent_portable && replay_route.is_none();
  ```
  - 严格排除：`summary`（进度摘要）、`web_search`、`permission_classifier`、`auxiliary_session_prefix`、未通过 `history_verified` 的工具结果、`claude_code_280` 等非 `claude_code` 无工具子代理。
- **2. `agent_account` 查找、`replay_route`/`tool_owner` 优先权与授权边界（`dispatch.rs`）**：
  - `active_agent_account(...)` 返回 `Err(AppError::ServiceUnavailable(_))`（双活开放轮歧义）时：若 `agent_portable` 则降级为 `Ok(None)`（交由 `tool_owner`/`replay_route` 或健康池选号），否则保留原 503。
  - `agent_account.is_some() && tool_owner.is_some() && agent_account != tool_owner`：
    - 若 `agent_portable`（覆盖切号后第 2 轮工具回填及 V2/`native293` 断流重放 `replay_route`）：以 `tool_owner` 为准（令 `agent_account = tool_owner`），不再误报 `400 V2 子代理和工具结果的原账号不符`；
    - 否则保持原 `400` 拒绝。
  - `forced_owner` 授权范围校验：若 `tool_owner.is_none() && search_account.is_none() && agent_can_move`，且 `agent_account` 已被移出非空 `allowed_ids` 或纳入 `blocked_ids`，则将 `agent_account` 置 `None` 按当前授权池选号；`tool_owner`/`search_account`/`!agent_can_move` 越界仍严格 400。
- **3. 统一候选池释放与原账号优先契约（`dispatch.rs`）**：
  - `history_can_move = history_can_restart && (agent_account.is_none() || agent_can_move) && search_account.is_none();`
  - 循环内：
    - `portable_fork = history_can_move && replay_route.is_none() && (history_fallback || (fork.is_some() && agent_account.is_none()));`（有有效 `agent_account` 时始终先尝试原账号，修复 P1-4）；
    - `owner_excluded = forced_owner.is_some_and(|owner| exclude_ids.contains(&owner));`
    - `owner_released = portable_fork || (agent_can_move && (owner_excluded || scheduling_conflict_retries > 0));`（消除冗余 `agent_fallback` 布尔状态，修复 P2-1）；
    - `can_reselect = (agent_account.is_none() || agent_can_move) && search_account.is_none() && (tool_owner.is_none() || portable_fork);`
    - `candidates`：仅当 `Some(owner)` 且 `!owner_released` 时锁 `std::slice::from_ref(owner)`，否则使用 `allowed_ids.as_slice()`；
    - `bootstrap_deadline`（`L1173`）增加 `|| owner_released`。
- **4. 全路径投递前失败切号收口（`dispatch.rs`）**：
  - **`select_v3_account` 失败（`L1048-L1102`）**：
    - `tool_owner == Some(owner)` 沿用现有 `history_can_move` 重连核验与切号分支；
    - 新增 `tool_owner.is_none() && agent_account == Some(owner) && agent_can_move && !owner_released && !deadline_exhausted`：记 `retry_reason`（`tui_agent_account_usage_limit` / `tui_agent_account_admission_limited` / `tui_agent_account_unavailable`），保存 `TooManyRequests`/`AdmissionLimited` 至 `last_selection_error`，`exclude_ids.push(owner)` 并 `continue`。
  - **其余投递前故障分支**：
    - `tui_backend::request_route`（`L1188`）、`route.binding.is_empty()`（`L1297`）、`route.may_wake_v2`（`L1383`）、`ready_tui_sender`（`L1406`）、`route.begin_v2` `AdmissionLimited`/`TuiSenderUnavailable`（`L1498`/`L1507`）：扩展包含 `agent_can_move`（`!history_can_move` 时不错误设置 `history_fallback`）；
    - `L1235` `selected_v2` 检查：改为 `if ((agent_account.is_some() && !agent_can_move && !replay_native_fork) || native_summary) && !selected_v2`（允许可迁移子代理与 `native293` 重放落到健康 `native293` 备份，同时保留非可迁移路径与进度摘要的原 V2 强制校验）；
    - `prepare_tui` 的 `TuiSubagentCapacity`（`L1660`）：对齐 `AdmissionLimited`，增加 `request.check_deadline().is_ok()` 并放开 `((owned_tool_group || returning_tool) && history_can_move)`（释放准备、置 `history_fallback = true`、保留 `preserved_reconnect`、排除原账号重选，修复 P1-3）；
    - `prepare_tui` 的准备通道故障（`L1676`）：`TuiSenderUnavailable` 保持原分支并扩展 `agent_can_move`，`ServiceUnavailable` 精确限定在 `!auxiliary && replay_route.is_none() && agent_can_move` 立即排除故障原账号切号，完整保留主会话既有 `receipt-prepare-unavailable` 503 契约（修复 P1-2）；
    - `acquire_v3_admission`、`request.admit` `SchedulingConflict` 及非 `original_tool` 上游 HTTP 429：经统一 `can_reselect` 与 `owner_released` 自动切号，无需多处手写同步状态位。
- **5. 跨网关先分叉、后热续双向原子互斥（`tui_native_drain.rs` + `tui_backend.rs`）**：
  - `begin_v2()` 接收 `request_key: Option<&[u8; 32]>` 并透传给 `tui_native_drain::claim()`；
  - `claim()` 在 `UPDATE tui_native_turns SET tools=$1 WHERE id=$2 AND tools=$3` 中增加原子 `AND NOT EXISTS`：当 `request_key = Some(key)` 时，检查同 `principal_id`（有显式会话时匹配同 `session_id`）是否存在 `!fork:<hex(key)>` 活跃行或未过期 `#<until><sep><tool_digest("fork:<hex(key)>")>` 终态标记（覆盖 `TUI_V2_RECEIPT_VERSION`/`NATIVE_FORK_VERSION`/`UNDELIVERED`/`ORPHANED_UNKNOWN`）；
  - 若 `rows_affected() == 0` 且确认存在上述分叉行/标记，直接返回 `AppError::Conflict("原工具轮或本次历史分支仍待收口，请稍后重试".into())`，阻止 G2 再次向原账号 A 热投递，形成与 `ReceiptFork::claim()` 完全对称的双向原子互斥。

### 4. 并发、超时与失败回滚路径

- **并发 / 竞态与防重**：
  - 全链路共享同一 `request.deadline()`；`exclude_ids` 单调递增 + `scheduling_conflict_retries < MAX_SCHEDULING_CONFLICT_RETRIES` 保证有界收敛、零死循环；
  - 跨网关 G1 先分叉至 B、G2 后认领 A 的逆序竞争由 `claim()` ↔ `ReceiptFork::claim()` 双向 SQL 原子互斥拦住（仅投递 1 次）；B 在发送前撤回（`release_rejected_prepare()` 删除 `!fork:<key>`）后 A 仍可恢复认领；
  - 同网关断流重试命中 `replay_route`（V2 或 `native293`）时，直接订阅原响应并禁止重放期间换号；
  - 并发 `SchedulingConflict` 时 `scheduling_conflict_retries > 0` 释放旧 `forced_owner`，紧跟已提交的 `gateway_session_bindings`。
- **凭证交接与反伪造保护**：
  - `select_v3_account` `L1893-L1905` 仍保护处于凭证交接/本地管理（`!gateway_ready()`）的绑定账号，切号不绕过；
  - `400 subagent_binding` / `400 subagent_ambiguous` / `4xx` 均不重试；备用账号容器侧自动走 `independent_child` / `history_branch` 普通排队（不占子代理特权名额、不继承父工作区）。
- **失败回滚与资源清理**：
  - 每次 `continue` 前严格执行 `turn.release_rejected_prepare().await`、释放 `SlotReleaseGuard` 并传递 `preserved_reconnect`；全池不可用时保留 `last_selection_error`/`last_resp` 干净返回。

### 5. 真实行为验证计划

- **Rust 网关真实入口集成与并发测试**（`services/gateway/src/service/gateway/tests/` 与 `tui_native_drain.rs`，全离线回环）：
  1. **首轮子代理满额切号 + 原账号健康优先**：A 有 1h `#A` 回执且 5h 满额、B 健康 → 自动切至 B（200）；A 健康且主会话已绑 B、A 有已完成 `receipt_fork` → 优先命中 A（覆盖 P1-4）。
  2. **工具历史子代理满额切号 + 切号后第 2 轮续接 + 断流重放（V2 & `native293`）**：A 满额后带已校验 `tool_result` 切 B 成功；B 发新工具后第 2 轮直达 B 热续不报 400；切到 B 后断流原样重连命中 `replay_route` 正常订阅不报 400（覆盖 P1-1）。
  3. **跨网关逆序竞争（P0-1）**：两个独立网关状态共享同一数据库，G1 先因 A 不可用分叉至 B 提交，A 恢复后 G2 用同请求重试 → 校验互斥拦截、实际模型仅投递 1 次；并验证不同请求摘要（新追问）不受阻。
  4. **发送器准备期 503 与停放工具冷续 `subagent_capacity` 切号（P1-2 / P1-3）**：A 在 `prepare_tui` 返回通道 503（`ServiceUnavailable`）或停放冷续返回 `subagent_capacity` → 撤回准备并切至 B 成功，B 随后工具回填正常续接。
  5. **双活歧义、白名单摘除与负向安全边界**：双活开放轮无绑定时可迁移子代理正常选号；A 移出 `allowed_accounts` 后无 `tool_owner` 子代理切 B；单账号池满额直返原错；`native_summary`、未配对 `tool_result`、`claude_code_280`、`subagent_binding` 及凭证交接中（`!gateway_ready()`）保持严格拦截不切号。
- **全量回归与写后审查**：运行 `cargo test` 受影响全部模块并执行 `ftl red-team --mode diff` 独立只读复核。
