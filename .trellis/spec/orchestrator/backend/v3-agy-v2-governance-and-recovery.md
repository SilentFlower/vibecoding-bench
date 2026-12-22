---
applies_to: [services/orchestrator/agy_runtime/**, services/orchestrator/agy_environment.py]
triggers: [AGY 1.5.20统一认证, /usage额度, 持久设备骨架, 监督器治理, 写入前凭据附件恢复]
---

# AGY 1.5.20 统一认证、设备骨架、监督器治理与写前恢复

## Scenario: AGY 1.5.20 统一认证与 `/usage` 额度、持久设备骨架及 V2 监督器治理（v1.60.6–v1.60.21）

### 1. Scope / Trigger

- Trigger：AGY 认证/刷新/导入/额度查询统一迁至 `agy-1.5.20`；V2 监督器治理跨小时受管刷新、150s MCP 热等丢结果、本地拒调、`away_summary`/`suggestion` 缓存复用、`_reap` 同作用域竞态、裸 `empty` 占位系统词锁死及 Gemini 分叉工作区热复用。
- 实现依据：`services/orchestrator/{agy_auth.py,agy_kernel_release.py,agy_runtime/models.py}`、`agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/{tui_supervisor.py,interactive.py,tui_caller_tools.py,supervisor.py}`。

### 2. Signatures

- `agy_auth.AgyAuthManager.{_launch, quota, verify, ...}`；白名单常量 `VALIDATION_URL_PREFIX = 'https://accounts.google.com/'`。
- `tui_supervisor.py`：`MCP_HOT_WAIT_SECONDS = 150`、`_select_shadow_fork`、`_history_workspace`、`_try_append_optional_hint`；`interactive.py`：`TOOL_OUTPUT_STEER = True`、`EMPTY_OUTPUT_RETRY_GRACE_SECONDS = 2.0`、`INTERNAL_TOOL_DB_TIMEOUT = 1.5`、`prepare_steer_chunks`、`TextProjection.queued_count`、`Conversation._steer_messages`；`tui_caller_tools.py`：`MCP_OUTPUT_BUDGET = 10_112`、`plan_steer`、`CallerTools.{observe,deliver(hold_last=...),native_turn_expired}`。
- 确定性 AGY 1.5.20 登记包常量：`services/orchestrator/agy_kernel_release.py`（`REGISTRATION_ARCHIVE`、`REGISTRATION_BYTES`、`REGISTRATION_SHA256`、`REGISTRATION_KERNELS`），与 `deploy/flower2api/SYSTEM-UPDATES.md` 同步。

### 3. Contracts

- **双内核跟随的管理探测与 `1.6.1` Unified OAuth 授权**：`quota`（单容器 `-p /usage`）、`verification`（LS HTTP RPC + 同版本 `models`）、`refresh`、`import` 与已有账号 OAuth 重授均按账号当前生效内核自动切换 `/usr/local/bin/agy-1.5.20` 或 `/usr/local/bin/agy-1.6.1`（`1.6.1` 显式加 `--no-server` 并关闭 `AGY_CLI_OSC94`/`AGY_CLI_GRAPHICS`，按对应 `vibebench.agy-runtime-{1520,161}-candidates` 的 `agy_tui` 标签 fail-closed 核验；新建账号可在 OAuth 弹窗选初始预设 `1.5.20-v2` 默认或 `1.6.1-v2`，编排器于 `register_ready` 与 `transport` 首次 `selection()` 前在 `environment_lock` 内按 `initial_kernel_preset` 落盘 `agy-kernel-startup.json`）。`1.6.1` OAuth 走非 TTY `login --no-browser`，单套餐自动发 `1\n` 落盘 `antigravity-oauth-token-unified` + `-unified-session`，0 套餐/多套餐/无效码以固定中文白名单 400 拦截并写 `phase='failed'`；授权异常未落盘凭据时由 `cancel`/`recover` 确认写者退出后直接退役解封，不卡死 `reconcile`。零数据库迁移，复用 `usage_data` 持久化 `oauth_unified` 与 `initial_kernel_preset`：`complete_agy_commit` 拆分 `usage_data` 写入与 `usage_fetched_at` 推进；Unified RT 刷新/导入固定由 `agy-1.6.1` + `-unified` 槽位执行（账号切回 `1.5.20-v2` 推理照样可续期），`1.5.20` 重授与手工换 RT 均显式传 `unified=false` 贯穿正常提交与重启对账清标。整批回滚至旧镜像时，若存在 `oauth_unified=true` 账号或未收口 AGY 凭据操作，须同时校验目标账号镜像 `1.6.1` 标签与目标控制镜像 `vibebench.agy-unified-oauth="1"`，且网关库读错/坏 JSON fail-closed 拦截（兼容 v1–v4 缺 `platform` 列历史库升级），并在 `validate_settled_switch` → `switch` 间持久化复用已补拉的远端核验快照。`verify()` 内嵌 RPC 辅助脚本对 `GetUserStatus` 在共享 20s 预算内最多重试 5 次消除 `1.6.1` silent auth 竞态；网关 `refresh_agy_usage` 遇 `capabilities.source` 与 `source_version` 不一致时自动补跑完整 `verify` 并按最新 `source_observed_at_ms` 拦旧覆盖，同时保留最新权威 `oauth_unified`/`initial_kernel_preset`。
- **持久非敏感设备骨架与字段归一化**：为每个 AGY 账号维护 `profiles/account-{id}/state` 非敏感设备骨架（仅白名单文件 `installation_id`、`jetski_state.pbtxt`、`onboarding` 等，严禁落盘凭据/日志并防符号链接逃逸）并复用账号环境冻结的 `fingerprint.hostname`，全链路透传 `account_id`。`agy_runtime/models.py` 将 `GetAvailableModels` 缺失 `remaining_fraction` 但具合法 `resetTime` 的 proto3 零值还原为 `0.0`（共享桶 oneof 缺失仍保持 `None`），并将 `<= 1970-01-01T00:00:00Z` 零值哨兵重置时间归一化为 `None`。`AgyAuthManager.quota()` 仅放行 `https://accounts.google.com/` 精确白名单验证链接（禁 fragment/控制字符/超长/假后缀），通过 `_check_quota_error` 统一分类正常退出和异常退出的额度错误。资格检查遇连接或服务端暂时故障时返回普通额度读取失败。明确验证要求、有效验证链接及其余资格拦截沿用 `eligibility_check_failed`。
- **V2 监督器握手、150s 主动停放与本地拒调恢复**：`supervisor_ready` 握手声明 `tui_credential_relay = owner.relay is not None`，且 `native_tui_credential_relay` 与 `original.relay_enabled` 同口径。工具热等待达 `MCP_HOT_WAIT_SECONDS = 150`（为原厂 180s MCP 超时预留 30s 裕量）且未超 1h 停放上限时主动触发 `ParkToolTurn`；`tui_caller_tools.py`/`interactive.py` 投递前执行 `native_turn_expired()` 二次校验防盲写 `reply-*`。`CallerTools.observe()` 与 `_ToolProgress.consume()` 按下表核对本地拒调。普通非建议轮次遇空 `PLANNER_RESPONSE` 暂存 `pending_empty_step` 并在 `EMPTY_OUTPUT_RETRY_GRACE_SECONDS = 2.0` 内宽限重试；内置工具参数对齐按 `INTERNAL_TOOL_DB_TIMEOUT = 1.5` 并剥离 `toolSummary` 后宽松比对。
- **AstrBot 追问**　对已完成的 Gemini 原生轮，`_astrbot_history_key(contents, last)` 只允许用户轮末尾独立的 4.30.4 固定追问分片匹配 `ASTRBOT_STEER_SHA`。原始 `history_key` 与归档内容保持完整。仅将省略该分片的等价整段摘要写入 `astrbot_history_key` 和分叉索引。普通系统提醒、图片及调用历史仍须一致。
- **受管安装**　`clear_work_copies(..., upgrade=True)` 只在角色停机后按 `session.json.restart` 交接对话库与 WAL，并在空闲期间经历连续升级时保留前次已安全交接的 `upgrade.db`；只要目标仍保持同二进制（`source_sha256` 一致）的 V2 TUI 后端，换 V2 Python 内核修订同样保留。远端在安装门禁内通过 `fence_for_install` 执行，二次摘除仅保留已交接副本；普通停机、账号迁移、退役与回退沿原清理路径。新代无已有状态时通过 `_find_upgrade_checkpoint` 在最近数代与同二进制相邻修订目录中定位并核对模型、`source_sha256`、工具、提示、历史和防重回执。
- **停放与退出互斥**　`follow` 在 `self.condition` 锁内裁决。已登记的 `original.following` 取得热接续权。自动停放先置 `original.park_requested = True`，其余非续轮异常退出（如进程提前退出或取消）出锁前先置 `original.closing = True`，再移出锁关闭进程。仅在检查点写入成功后签发 `history_closed`；`finally` 若仍存在未消费的 `abandoned` 跟随轮，必须发 `rejected(before_send=True)` 而非裸 `job_finalized`。
- **工具恢复、超 10KB TUI Steer 与免重复提醒**　原工具结果经期限/代次/调用身份与前文核对；`tui_native_history.resume_copy` 验 `planner_sha256`、放行同批已完成内置工具、透传截图；`_resume_checkpoint` 仅当 `checkpoint_step` 更新时补注提醒/懒加载指引；`_try_append_optional_hint` 在 192KB 内静默省略超限提示，`client_cwd_hint` 附禁读容器 `output.txt`。V2 启用 `queuedMessages: "send-immediately"`（`TOOL_OUTPUT_STEER = True`）：超 `MCP_OUTPUT_BUDGET = 10,112B` 或含 `_steer_images` 时，`plan_steer` 按单笔隔离与分级预算（附件强制 → 提醒/插话优先 → 大正文小体积优先按原序输出）经 `prepare_steer_chunks`（≤180KB×8 片）校验后两阶段交付——仅隔离超限/不可规范化单笔留普通 MCP（网关记录 `budget_exceeded`/`unnormalizable`，兼容 `chunks_rejected`），不连坐同批大回包与 PDF；`deliver(hold_last=True)` 绑齐暂扣末笔，逐片等待屏幕 `queued_count >= i+1`（后端确认可提前结束屏幕等待），且真实子进程必须逐片以基线增量 `messages/undelivered/` 落盘或对应转录确认取得后端确认、并监控 `Mid-turn/SendUserMessage failed:` 日志快断后才继续（入选返 54B 占位，按 `last_delivery_reminder_steered` 推进 `reminder_step`）；`_answer()` 按序放行 `USER_EXPLICIT`+`DONE` steer，遇到前缀与来源匹配的进行中态（`STEER_INFLIGHT_STATUSES`：`PENDING`/`RUNNING`/`WAITING`/`QUEUED`/`IN_PROGRESS`）保持未确认等待下一拍落盘 `DONE`（持续禁止提前投影，未消费完出模型步仍抛 `native_tool_steer_unconsumed`），其余归属冲突带 5 项细分 `ownership_*` 诊断子码抛 `agy_tui_turn_ownership_changed`，`_wait()` 在 `steers_confirmed=False` 期间禁止 `_live_planner` 投影与 `tool_start`。写前（`!wrote_pty && !irreversible`）失败降级普通 MCP（`[system_reminder, user_followup, tool_reminder, text]`，长规则截断不推 `reminder_step`，下轮 192KB 补回）；写后或不可逆失败抛 `agy_tui_native_tool_mismatch` 交网关自愈。`verify_restored` 给启动日志 1.5s 宽限；`_answer()` 用量汇总不得让无用量 `ERROR` 重试步清零缓存读数；`tool_definitions` 与 `gemini_contract` 放行 `functionCallingConfig.mode` 取 `AUTO`/`MODE_UNSPECIFIED`/`VALIDATED`（继续拦截 `ANY` 与非法值）。
- **只读快照**　`supervisor_ready.tui_shadow_session=true` 声明支持 `submit.shadow_session`（与 `client_session` 互斥，写范围为空）。`away_summary`/`suggestion`/`compaction` 可只读借用空闲主检查点（`away_summary`/`compaction` 允许 `tail`；剥离工具的 `compaction` 可复用 `inherit_mcp=True` 主库不挂 MCP）。借用前 WAL 备份主库并记旧版/紧凑/完整三处转录长度，收口与崩溃恢复原子还库、截断转录并移除 `1.6.1` `.system_generated/logs/chunks/`（严拦符号链接越界），防 `appendMissingFromChunks` 复活旧影子步骤，全程受 `shadow_attached` 互斥保护。
- **反过度防御与会话可继续性红线**：禁止在自管 `0700` 私有目录内堆叠冗余的跨层文件系统硬拒（仅保留防符号链接逃逸等真实边界）；禁止因可选优化校验过死（如仅因 Python 修订号变动、同批含已完成内置工具、工具结果带图或瞬时日志未刷盘）一刀切回退冷导入或硬拦报错导致长会话中断；优化路径失败必须干净降级，绝不污染主检查点或把会话锁死成不可继续。
- **竞态治理、系统词锚定与 Gemini 分叉工作区复用**：`_reap` 与同作用域换代拆解持锁关闭消除 502 竞态；`stop_history_key` 故障/取消落盘分支仅在 `previous` 为已冻结检查点（`ready` / `stop_history_key` / `parked_tool`）时沿用 prior 系统词摘要，裸 `phase='empty'` 占位后次轮取消落盘须保留本轮 `agent_system_sha256`、`effective_progress_prompt` 与 `effective_subagent_prompt`，杜绝永久 409 `agy_tui_system_prompt_session_changed`。`_history_workspace` 路由与 `history_prompt_key` 延续同时向 Gemini 协议（`messages_history=False`）开放，使 Gemini 分叉后的续轮直接热复用分叉工作区与前缀缓存。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| `remaining_fraction` 省略且 `resetTime` 合法（> 1970） | 还原为 `0.0`（已耗尽），避免误显未知 |
| `resetTime <= 1970-01-01T00:00:00Z` | 归一化为 `None`，禁止触发过期刷新循环 |
| 验证链接非 `https://accounts.google.com/` 或含控制字符/子域仿冒 | 丢弃链接，仅保留受控中文错误文案 |
| 关闭期间收到 `finish_tools` 或 `_attach` | 前者以 `tool_completion_pending` 通知网关等候，后者在登记前拒绝并返回 `agy_tui_tool_parking` |
| MCP 热等待达 150s 且未超停放上限 | 主动 `ParkToolTurn` + 认证 `history_closed`，交由网关原子转停放 |
| 原计划、转录及执行记录相符，同一会话内下一用户或模型步前的 `132/4` 确认外部调用作废 | 仅在公开前排除该项。工具已有绑定、使用记录、回填或对应信箱时禁止据此重投 |
| 全部外部项均作废，原厂继续当前用户轮 | 累计同轮中间正文和实际用量。内置项仍核对执行回执。实时读取与历史复核共用同一判定 |
| 本地错误前缀 `mcp_flowercaller_call_mcp_tool` 的校验尚在写入，或新信箱先于纠正计划到达 | 在原期限内读取后续状态。无绑定时释放暂存批次。同名真实业务工具仍按声明绑定 |
| 外部 `132/7`、已公开的工具被作废或归属不符 | 保留原错误，避免重复公开、投递或虚报成功 |
| 旧库末步推进、同一模型步骤内容漂移、受管快照缺失 | 放弃副本，沿用原有完整历史恢复 |
| CLI 未确认采用恢复的 UUID | 在写入前以 `agy_tui_history_unverified` 拒绝 |
| 快照身份与可写会话、原工具尝试、跟随轮、已核验历史或分叉混用，或缺 Messages 历史标志 | `agy_tui_session_invalid` |
| 检查点占用或条件失配 | 独立生成。仅实际备份失败时记录 `shadow_fork_fallback=db_changed` 或 `clone_error` |
| 裸 `phase='empty'` 后工具取消落盘 `stop_history_key` | 写入本轮系统词哈希与提示策略；后续真变更系统词仍拒 409 |

### 5. Scenarios and Examples

- 仅有 `job.receipt` 时结果仍在暂存。若关闭期间再写入 `following`，清理逻辑会给未执行的续轮发出孤立终态。应由网关在核验停放证明后恢复。
- 禁止泛化删除任意 `<system_reminder>`。例如模型输出或工具结果变化时须按原规则隔离。固定引导省略只在完整等价摘要匹配时接续。
- 携带工具声明的离席摘要也可匹配已启用同类工具能力的检查点。克隆成功后只在副本续接，主会话检查点保持原样。上游缓存读取以实际用量为准。
- 边界：Gemini 协议会话历史中曾调用过工具，因客户端裁剪触发 `tui_history_fork=True` 在新工作区冷灌成功后，下一轮普通续问经 `_history_workspace` 与 `history_prompt_key` 直接命中该分叉工作区热进程。
- 错误用法：仅修改 `agy-candidates/tui-1.5.20/...` 源码却未重算 `agy_kernel_release.py` 登记包长度/SHA 与 `SYSTEM-UPDATES.md`，或在 `stop_history_key` 落盘时用 `previous is None` 判断是否继承系统词（导致裸 `empty` 覆盖掉当前轮系统词哈希）。正确处理：每次修改候选代码同步确定性重算登记包常量，且仅对已冻结检查点继承 prior 系统词状态。

### 6. Tests Required

- `services/orchestrator/test_agy_auth.py`：统一认证、`/usage`、设备骨架与防符号链接逃逸、proto3 零值/1970 哨兵、Google 链接白名单。
- `deploy/flower2api/test_agy_artifact.py`：`tui_credential_relay`、150s 停放、`native_turn_expired`、本地拒调、空输出宽限、只读快照隔离、单工位回收、`test_gemini_history_fork_reuses_forked_workspace_on_followup` 及 stdio 补注顺序。
- `verify_agy_native_loopback.py --terminal-text`、`test_tui_invalid_tool_steps_keep_receipt_order_and_history` 与 `test_tool_handoff_during_auto_park`：真实 CLI 错前缀本地作废、两步用量与临界点唯一交付。
- `agy-candidates/tui-1.5.20/services/orchestrator/test_tui_checkpoint_resume.py`：覆盖分叉、跨代/停放恢复、计划漂移与清理，及 `plan_steer` 单笔隔离/分级装填/保序、180KB 切片/`queued_count`/投影门禁/`hold_last` 降级与 `reminder_step` 延后补回。
- `agy-candidates/tui-1.5.20/services/orchestrator/test_tui_supervisor_reap_race.py` 与 `test_tui_supervisor_prompt_pin.py`：覆盖 `_reap` 换代竞态无锁关闭，以及裸 `empty` → 次轮取消 → 第三轮续接成功 → 真变更仍 409 全链路。


## Scenario: AGY 请求写入前的凭据与附件恢复

### 1. Scope / Trigger

AGY 原生刷新在建立 OAuth 隧道时失败、落盘后首次身份读取失败，或 V2 的 Gemini、Messages 作业在正文写入前等待附件确认。恢复由原操作持有者负责，避免重复消费刷新令牌和重复提交模型输入。

### 2. Signatures

- `AgyAuthManager.refresh(identity, account_id, generation, document, proxy_url)` 在原账号锁内调用 `_recover_refresh(folder, state)`。
- 仅 `kind=refresh` 且代理协议为 HTTP 时，执行体摘要校验通过后由 `agy_refresh_proxy.py` 运行一次原厂 `models`。容器私有退出码 `os.EX_TEMPFAIL` 表示代理握手失败且本轮从未交付 OAuth 隧道。原厂非零退出码统一映射为 1。
- `interactive.ATTACHMENT_RECOVERY = True` 时，监督器向 `Conversation.ask(..., restart_image=image)` 传本轮持有的执行体描述符。上一轮的描述符随作业结束释放。

### 3. Contracts

- 仅对 `CONNECT oauth2.googleapis.com:443` 在收到 502、503、504、空响应或建连异常时沿原代理补一次握手。交付其他响应之前先记录隧道可能已被使用。后续 TLS 字节只透传一次。
- 唯一刷新写者退出且落盘凭据有效后，首次 `identity_check` 异常记录 `first_failure`，按原线路用访问令牌再核验一次。回执沿用原操作号、账号和代次，网关核对身份后按原事务提交。
- `_wait_attachment_count` 按编辑框定位附件栏，输入队列排空且数量符合预期才推进。清空和每张图片分别计时。无进展时从 250 毫秒起按倍数延长重绘间隔。无关输出不重置计时。原截止与取消持续有效。
- `tui_diagnostic.attachment_expected` 和 `attachment_observed` 是可选非负整数，记录最近一次停滞。目标为零表示等待清空。实际值缺省表示暂时读不到。网关只投影计数，旧回执仍可处理。

### 4. Validation & Error Matrix

| 条件 | 处理 |
| --- | --- |
| 私有退出码为 75、写者已停止、令牌内容与强制过期副本一致且无明确拒绝 | 原操作持久化 `phase=retired` 和 `first_failure=refresh`。同操作通过 `recover-status` 重读终止证明 |
| 原厂明确 `invalid_grant` 且缺少有效新材料 | `reauthorization_required`。除结构化输出外，仅识别本次私有日志中 `browser.go` 的原生刷新拒绝记录 |
| 已经交付隧道、结果未知或材料改变 | 继续按同一操作核对。凭据有效时只用访问令牌核验身份 |
| 只读核验持续失败 | 保留同操作的 `reconcile` 材料，交给后台对账。明确 OAuth 拒绝沿用原重授权分支 |
| 单步无进展达到 `ATTACHMENT_STALL_SECONDS = 12` | 在正文写入前关闭旧终端，按原会话重新就绪并发现工具，依次重装历史图和当前图，最多重建一次 |
| 新终端再次停滞 | 通过 `BeforeSendRejected` 恢复原检查点，允许同文重试 |
| 本轮刚接续被中断的终端，或已可能提交正文 | 禁止借附件恢复重启并重放原轮。沿用原取消及防重逻辑 |

### 5. Scenarios and Examples

代理首次返回 503、第二次建连成功时，原厂只发送一次刷新。仅凭 `Service Unavailable` 文本或过期副本推断令牌尚未提交会造成重放风险。必须同时核对容器握手证明、写者退出和本轮凭据。

三张图每张 5 秒确认，整组可正常提交。若第二张停滞后恢复，成功回执可同时包含 `{"attachment_expected":2,"attachment_observed":1,"images_attached_ms":13500}`。在原终端重粘可能造成重复图片，应在新终端从第一张开始载入。

### 6. Tests Required

- `test_agy_auth.py` 验证首次握手失败、持续失败、代理拒绝、交付后断线、明确撤销、已轮换材料和重启恢复。额度查询区分网络故障与真实验证要求。
- `test_agy_auth.py` 验证轮换后首次身份为空、并发观察和同操作重读，刷新进程只启动一次。
- `test_tui_request_recovery.py` 联合注入身份失败和附件停滞，核对顺序与单次收件。覆盖慢图、取消、热续轮、持续异常后同文重试和纯文追问。

