---
applies_to: [services/orchestrator/**]
triggers: [养号额度阈值, 被动采集, rate_limits]
---

# 账号级额度阈值与被动采集契约

## Scenario: 账号级任务与养号额度阈值及被动采集

### 1. Scope / Trigger

修改 v3 账号阈值、普通任务／批次／养号启动、本轮完成后的等待与恢复、CLI 状态栏、usage 手动查询或页面摘要时适用。v3 不在执行边界或 tick 查询 usage；抓包、续聊和网关 API 不受账号百分比阈值限制，共同耗尽及认证门禁仍生效。旧 runner 保持原兼容行为。

### 2. Signatures

```text
POST /api/accounts -> 新增已有 profile 的账号记录
POST /api/accounts/login/{sid}/commit -> 保存登录并新增或更新账号记录
PUT /api/accounts/{aid}/warmup -> 旧 runner {ok, enabled, next_run_at} / v3 {ok, engine: "projects"}
POST /api/accounts/{aid}/quota -> 标准化 usage
GET /api/accounts -> quota_policy / warmup_quota
GET /api/task-batches, GET /api/runs[/{rid}] -> quota_policy
accounts.warmup_quota_5h_limit_percent INTEGER NULL
accounts.warmup_quota_7d_limit_percent INTEGER NULL
QuotaGuard.record_manual_usage(account: dict, usage: dict, source: str = "manual") -> dict
QuotaGuard.policy_snapshot(account, workload, source=None, *, quota_state=None) -> dict
passive_recovery_decision(state: dict, limits: dict, now: float) -> dict
warmup_sample_used(decision: dict, admission: dict | None) -> bool
ProjectsService.recheck_waiting(account_id: int) -> None
_public_quota_policy(account, workload="normal") -> dict
statusline_quota_observation(rate_limits: object, observed_at: float) -> dict
collect_statusline(payload: object, configuration: dict, now: float) -> bool
AccountRuntime.wait_worker(container_id: str) -> int
Runner.wait_worker(worker_id: str) -> int
runs.status / stop_requested_at / error / exit_code / ended_at -> 现有停止意图与终态字段
```

历史字段和 warmup_quota_admissions 表保留；没有新 schema。v3 移除 refresh_usage／invalidate_usage 与进程内自动刷新失败元数据；认领正常恢复机会复用持久 admissions，服务重启不能再制造一次机会。

### 3. Contracts

- 阈值是 1～100 的已用整数百分比，两个窗口独立。任务侧通过已有 profile 添加账号或首次登录保存新增记录时，显式写入 `warmup_quota_5h_limit_percent=85`、`warmup_quota_7d_limit_percent=80`，工程额度窗口据实际记录启用两个开关；与任务侧创建 cc2api 账号使用同一组已用百分比默认常量。数据库列仍可为 NULL，历史账号、软删除恢复及同名重登／提交重试保留已保存值和关闭状态。编辑时省略保留，null 关闭，StrictInt 拒绝 bool／字符串／小数。保存不隐式改绑。
- v3 保存请求显式包含任一阈值时，先落库并发布额度快照，再分别通知项目迭代和养号迭代重查。`recheck_waiting` 只把已启用、`schedule_state='waiting'`、没有在途控制者的计划移到当前本地检查时间，保留控制代次、原工作及会话；保存接口不调用模型。正常轮间 `scheduled`、人工关闭及服务退出不重新排期。
- 重查仍通过原 `start(..., scheduled=True)` 核对模型／运行故障冷却、账号身份、输入对账及实时门禁，未解除限制时继续等待。成功认领控制者时清空旧 `schedule_message`，避免运行中继续显示旧额度等待原因。
- 未绑定账号有完整本地 OAuth 时可以启用定时养号；绑定账号核实身份与 active OAuth，只由 cc2api 刷新。未绑定配置缺凭据返回 409，不调用 cc2api；NULL 绑定的调度写入用 IS ?。
- 首次额度未知不写成 0%，也不因无样本、进程重启或 300 秒缓存年龄而等待主动查询；没有真实拒绝或有效命中时可启动已有正常任务，由正式响应更新。任一有效窗口已用等于或高于启用阈值时，只阻止下一轮；已启动的普通任务／养号按冻结计划完成本轮，包括原定补充、收尾和超时。运行中降低阈值同样只影响后续入场，本轮可能越过自设百分比。
- Docker exec 等待循环只等待原执行退出并返回真实退出码，不再接受百分比强停回调。Scheduler 在发布终态之前消费最后的本地观察，保证下一轮门禁看到本轮用量；不因百分比写 stopping/stopped，不提前注入收尾。缺失、非法或过期窗口不构成有效阈值命中。
- 真实额度耗尽、认证失败、用户停止、删除、原超时和清理失败保留各自处理。既有用户停止和自然终态不被百分比重新分类，明确 account_on_hold／invalid_grant 保留永久门禁。历史停止意图只完成旧轮收口；已持久化停止终态仅补实际退出码，不改原因或结束时刻，不改为 quota_wait 或再次提交。
- 旧命中窗口 reset 到期只给一个已有执行正常恢复机会。共同耗尽到期同样参与认领，即使百分比阈值关闭；普通任务／养号／续聊／抓包共用 `policy_key="v3-passive-recovery"`，周期键包含阈值与 reset，以及已耗尽通用窗口的 reset。同周期并发、失败和重启不能再发探测；真实允许的新周期事实才能继续推进。
- v3 管理端和 Recorder 必须共用 `passive_recovery_decision`。`warmup_quota.policy_key="v3-passive-recovery"` 选择该规则；内部 `sample_windows` 仅列实际到期的旧命中／共同耗尽窗口，`warmup_sample_used` 据此匹配同一持久周期。空闲 0% 且 reset 为空仍可正常启动，不能因缺少旧 runner 的未知单次许可就写 `pause.json`；旧 runner 继续使用原 `warmup_quota_decision`。Recorder 仍合并当前实际响应，不能直接信任发布快照中的旧 `blocked` 值跳过最新阈值或真实耗尽保护。
- 真正额度耗尽的 quota_wait 仍保留原 run／批次、prompt、workspace/session 与版本／effort／模型快照并按既有恢复流程续跑。百分比命中后，已完成本轮保持实际终态；下一未执行 run／item 等待额度和原 next_launch_at，不重新执行已完成或历史 stopped item，不清空随机间隔。定时养号按既有间隔安排新一轮；零 run 活动批次依本地事实和恢复机会创建首个正常工作，后台不补查。
- API 继续消费发送器白名单响应头；CLI 在普通任务、养号、原任务恢复和非抓包续聊临时包装 statusLine，stdin 的 `rate_limits.five_hour/seven_day.used_percentage` 为 0～100，`resets_at` 为 UTC 秒。bool、非有限值、越界值、非未来 reset、超过观察时间 6 小时／8 天的 reset 或缺失窗口不写入；缺失不补零，不删除其它窗口。
- collector 校验 cwd、主会话目录／文件名、非链接 transcript，最多读取尾部 512 KiB；仅使用本代开始后且不超过当前时间 5 秒的正常主 assistant 响应，排除子会话、synthetic/API 错误和会话冲突。ts 使用响应时间；flock 去重 session／response ID／窗口内容，重复缓存不伪造新观察时间。
- 观察只保存 source=`cli:<执行来源>`、identity、ts、origin=cli、session_id、response_id 和 rate_limits 白名单；不保存完整 stdin、prompt、工具内容或凭据。QuotaGuard 校验游标来源、身份与 origin，CLI 事件不能提供 account_error。现有用户状态栏获得原 stdin 并保持输出；collector 无网络调用，不增加定时刷新、usage 或模型请求。
- 采集目录仅为当前 UID1000 开放专用写入和必要路径穿越，不放宽 root runtime。先落盘原 statusLine／本代命令证明，再改 HOME settings；收口及重启对账停止进程后，仅恢复仍由本代管理的字段。抓包保留 Recorder，采集与执行实际路径见 [账号运行环境](account-runtime-v3.md)。
- 手动 usage 在固定容器使用 Node 原生 TLS，经账号代理发送 GET JSON，不安装 CLI、不切换监听、不注入 MITM CA；请求 15 秒截止，不在脚本内反复重试。只领取／释放共享 CLI 作业，API 可并行。owner 锁不可重入，绑定查询使用 _sync_bound_account_credentials_locked；HTTP／Docker IO 不在数据库锁内执行。
- 手动错误不安排后台重试，保留旧事实；只有结构化 `account_on_hold`／`invalid_grant` 固化永久门禁，普通 401／403、429、网络或 5xx 不凭状态码推断封禁。手动成功沿已有合并／恢复规则更新，不复活历史 auth_failed run。
- 任务账号卡片的 account_error 是任务侧持久认证门禁；普通业务成功或网关 auth_error 为空不自动清除。提示用户通过既有“额度”按钮执行 `POST /api/accounts/{aid}/quota`；返回后重新读取账号 passive_quota，再展示本次结果。后台仅在完整可信手动窗口满足原恢复条件时解除，失败保留门禁；切页后的回执不重开窗口。
- 公开 quota_policy 保留 enabled/limits/hit/unknown/blocked/resume_at/message/refresh_retry_at，后者为 null；不返回身份、许可或内部策略键。来源显示被动、manual 手动及 automatic 历史查询；页面读取、SSE 和批次等待均不主动查询。
- v3 lifespan 收口旧执行后恢复仍启用账号的 active 批次；先等待持久 next_launch_at，原 item 不重置，paused/done/deleted 或停用账号不恢复。旧 runner 启动行为保持。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 添加账号或首次登录保存新增记录 | 工程额度默认启用 5h 已用 85%、7d 已用 80% |
| 同名重登、提交重试或软删除恢复 | 保留已保存阈值及 NULL 关闭状态 |
| 首次未知且无真实拒绝 | 正常启动，页面显示未知，不请求 usage |
| v3 抓包启动，5h=0% 且 reset=null、无 admission | 不生成暂停信号或单次标记，终端及正常请求可继续 |
| 运行中任一有效窗口等于／跨过启用阈值 | 完成原轮次及补充/收尾，按实际结果收口，下一轮等待 |
| 本轮完成后窗口恢复 | 持久单次更新机会仍生效；下一未执行工作仍等原投放时间，不重跑已完成轮次 |
| 真正共同耗尽的 quota_wait 在 reset 到期 | 持久认领一次已有执行，沿原题／session 恢复 |
| 运行中提高／降低／关闭阈值 | 当前轮次不受百分比停止；下一轮使用最新配置 |
| Pi 已因阈值等待，再保存较高阈值或关闭阈值 | 下一次本地扫描按最新配置重查，不等旧 reset；仍超阈值或处于故障冷却时不调用模型 |
| 保存阈值时处于正常轮间间隔或人工关闭状态 | 保留原排期及关闭状态，不提前启动 |
| 已自然结束／用户停止／历史停止意图 | 保留实际终态和停止原因，不因额度更新复活 |
| 真实清理失败或明确认证失败 | 保留原清理/永久认证门禁，不被百分比策略掩盖 |
| 恢复机会已使用、并发 tick 或服务重启 | 等待被动更新，不再新增探测 |
| CLI 窗口缺失／非法／旧响应／重复缓存 | 不追加观察，不覆盖已有有效窗口 |
| 手动 0%＋过去或空 reset | 沿已有空闲窗口规则记录真实事实，不伪造 reset |
| 手动查询失败、429、普通 401／403 | 返回脱敏错误，保留旧事实且无自动查询重试 |
| 明确 account_on_hold／invalid_grant | 保留永久门禁及历史终态 |
| 普通成功观察 / 显式手动核验失败 | 原认证门禁保持，卡片沿服务端摘要展示 |
| 完整手动窗口符合原恢复条件 | 解除历史认证门禁，核验完成刷新卡片 |
| 关闭阈值 | 共同耗尽、恢复认领及认证保护保持 |
| 未绑定完整 OAuth / 缺本地凭据 | 可定时养号 / 配置返回 409 |
| 已绑定省略 ID | 保留当前绑定与唯一刷新权 |
| 用户停止、账号删除或身份变化 | 不因观察更新复活旧工作 |

### 5. Scenarios and Examples

- 正常：新账号首次保存后打开“工程额度”，5h 显示 85%、7d 显示 80%，两个窗口均启用。错误用法：表单展示默认值却仍保存 NULL，或重试登录时重置用户阈值。正确处理：仅新增账号记录时显式写入默认值，后续展示和编辑读取实际记录。
- 正常：5h 阈值 60%，普通任务从 55% 启动；正式响应报告 60% 或 68% 后仍完成原补充和收尾，实际退出 0 才记 success。下一 pending item 等待阈值恢复及原间隔；reset 到期只取得一次正常更新机会，不调用 usage。
- 边界：只启用 7d=80% 时，养号观察到 5h=55%／7d=80% 仍完成本轮；下一轮等待。关闭两个阈值不取消共同耗尽或认证保护。
- 基础：600 题批次尚无 run，未知状态可创建第一条正常工作；已有持久投放时间仍须等待，不能补发历史 item。
- 基础：未绑定账号持本地 OAuth 独立养号；明确绑定后才移交刷新权，不必为养号创建网关账号。
- 正常：7d 已用80%、旧阈值80%时 Pi 计划等待窗口重置；保存90%后，下一次本地扫描重新核对门禁并接续原计划，启动后清除旧额度等待提示。错误：只更新额度展示而保留旧检查时间；应同时通知两个迭代空间的等待计划重查。
- 错误用法：前置／后置／失败 tick 自动请求 usage，或用同一缓存状态栏不断刷新 observed_at。正确做法：仅消费正式响应／本地新响应观察，usage 留给手动按钮。
- 错误用法：取消阈值后让多个 CLI 同时试探耗尽窗口，或重启清掉恢复机会。正确做法：共同耗尽加入同一持久周期认领，真实新观察确认恢复。
- 错误用法：调度器按 v3 被动规则放行，Recorder 又按旧未知窗口规则要求许可，导致进程退出 43、页面只显示终端已释放。正确做法：两端使用同一纯函数、策略及周期键；真正旧窗口到期仍核精确来源与落盘单次标记，重启不再发放。
- 错误用法：owner 锁内再次调用 _sync_bound_account_credentials。正确做法：调用 locked 入口，并用真实不可重入锁回归。
- 正常：卡片保留 invalid_grant，点击额度核验成功后从新摘要恢复显示用量。错误用法：只关闭前端错误提示或凭普通 API 200 清门禁。正确处理：复用原 owner 核验与手动恢复规则，再读取服务端状态。
- 错误用法：运行中百分比命中就 cleanup，或先发布 success 再消费最后额度。正确处理：完成原轮次，先消费最后观察再发布实际终态，由下一轮准入处理等待；真实耗尽仍沿原 quota_wait 恢复。

### 6. Tests Required

- `test_main.py::ScheduledWarmupTests.test_new_local_account_defaults_quota_and_restoration_preserves_policy`：新增记录和历史 ID 重建均落库 85/80，软删除恢复保留 NULL/72。`test_login_drafts.py`：首次登录提交落库 85/80，保存中断后重试保留已保存 NULL/72 及原账号 ID。
- test_auto_usage.py：usage 调用即失败的替身覆盖未知启动、前后和 tick 不查询、有效高位阻断、reset 一次恢复、并发及重启不重复、共同耗尽／关闭阈值／续聊抓包共用恢复、部分返回、手动错误与零 run 批次。
- test_cli_quota.py：0%／100%、bool／NaN／时间边界／缺窗口、cwd／session／主响应／开始时间验证，重复状态栏不刷新时间、不写完整 payload；原命令输出保持。
- `test_auth_gate_requires_successful_explicit_usage_verification` 核验普通观察/失败手动查询保持认证门禁、完整手动核验后解除；`verify_management_ui.py` 核验失败卡片保留、成功摘要更新及离页后迟到核验不弹窗。
- AccountRuntime 回归：先保存 statusLine 证明、仅恢复本代字段、用户改写保留、真实 Runner 生成 driver 不清采集设置、UID1000 实际可写专用输出、收口／重启无遗留。
- 隔离官方 CLI＋本地 SSE 验证：采集命中 5h／7d，启用前后模型请求相同、usage 为零；安装在镜像中的 collector 被实际执行，测试替身和无真实账号边界明确。
- 重启批次回归：只注册 active 且账号启用未删除；未来 next_launch_at 必须等待，取消时不创建 run 或清空时间；终态 item 保持。
- test_warmup_quota.py/test_quota.py 保留旧 runner、Recorder 单次许可、停止／删除／永久异常、字段校验与历史合并回归。
- images/sidecar/test_recorder.py：v3 空闲无 reset 不误停；旧命中到期的许可跨重启仅一次；关闭阈值仍限制共同耗尽恢复；最新响应命中不被旧发布快照掩盖。真实隔离 Recorder＋tmux＋监督器验证旧版退出 43、修复后终端保持就绪；合成 CLI 不等于真实业务对话验证。
- test_projects_schedule.py：80%→90% 后在旧 reset 前重新认领；保存本身不调用模型，仍超阈值时继续等待，正常轮间间隔／人工暂停／模型冷却保留，启动后旧等待文案清除。
- test_warmup_quota.py/test_projects_engine_cycles.py：真实阈值落库后通知两个空间，省略阈值时不重排；两个空间只更新各自计划，养号随机间隔配置保持。
- test_quota_completion.py：等值／跨阈值、5h／7d、普通／养号、运行中降低阈值、下一轮及批次原间隔、真实超时/认证/用户停止、历史停止收口与原 exec 实际退出码。
- run_local_verification.py --manifest <本轮联合清单> --quota-completion-only：真实 driver／tmux 和正式 statusLine 验证 5h=60／68、7d=80 后完成原两条补充与收尾，下一轮等待；关闭阈值成功。旧 --quota-hard-stop-only 保留为参数别名，行为采用新契约。
- verify_stack.py --manifest <本轮联合清单> --browser --quota-completion：真实页面配置、当前说明、历史 stopped API／SQLite 原因不变、XSS 和 1280／390px 明暗主题；旧 --quota-hard-stop 参数保留为别名。
- 固定 Docker 验证：真实 TLS 手动 usage JSON、监听 PID 不变、无 MITM CA，普通任务／养号透传与显式抓包、独立 API 长流及重建保持；页面 1280/390 明暗主题、未知／被动／手动／历史来源，只有按钮产生一次查询。

---

