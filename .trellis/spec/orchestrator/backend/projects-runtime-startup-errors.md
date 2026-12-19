---
applies_to: [services/orchestrator/project*.py]
triggers: [ProjectRuntimeError, Python补丁兼容, 持久启动故障]
---

# Python 补丁兼容与持久启动故障契约

## Scenario: Python 补丁兼容与持久启动故障

### 1. Scope / Trigger

- 修改冻结环境准入、离线依赖缓存、原生验收的版本前置条件、Claude 启动故障、Pi 交接或页面恢复提示时适用。Projects、工程养号与 legacy 场景共享版本判断；两个工程空间共享故障合同。
- 兼容补丁差异只改变环境准入，冻结制品摘要、原回归节点／插件／结果、工作区身份、未知输入及严格清理仍受原合同约束。

### 2. Signatures

```python
python_versions_match(expected: str, actual: str, policy: str = 'minor') -> bool
python_plugins_match(expected: list[dict], actual: list[dict], policy: str = 'minor') -> bool
check_python_runtime(profile: dict, actual: str) -> dict
ProjectRuntimeError(code: str, message: str, *, retryable: bool = False,
                    phase: str = 'preparing', details: dict | None = None)
runtime_failure(error: BaseException, phase: str, context: dict | None = None) -> dict
write_runtime_failure(directory: Path, record: dict) -> Path | None
ProjectsTerminal.prepare_startup_recovery(account: dict, work: dict) -> None
ProjectsTerminal.startup_recovery_ready(account: dict, work: dict) -> bool
```

- `projects_work.failure_json TEXT` 为可空新增列，初始化幂等升级；原 SQL 命名空间映射同样升级 `warmup_projects_work`。旧记录为 NULL，不追溯造数。
- 原状态、snapshot、历史列表／分页、work 详情和 SSE 的 work 投影增加 `failure: object | null`。既有前缀为 `/api/projects` 与 `/api/accounts/warmup/pi`；详情仍为 `GET <prefix>/work/{work_id}`，不增设错误 API。
- 真实启动故障的 `claude_start` 回执为 `{status:'waiting'|'rejected', message, controller_yield:true, failure}`；这不是 `project_submit` 的目标通过标志。
- 网络入口 `/usr/local/bin/v3-network-context` 的实际切换异常返回状态 1 和 `VIBEBENCH_NETWORK_ERROR_V1 <JSON>`；管理端仅接收匹配本次 `QUOTA_SOURCE` 的固定字段记录，以 `NetworkContextError(ValueError)` 保留私有事实，不透传任意 stderr。

### 3. Contracts

- `profile.python` 保留冻结验证版本；可选 `python_compatibility` 仅接受 `minor|exact`，默认 minor。版本只接受正常数字主次或主次补丁格式；minor 比较主次，exact 比较全部数字段及补丁是否存在。非法版本／策略不能默认为兼容。
- 原生插件元数据通过 `python_plugins_match` 统一比较。仅 `distribution='stdlib'` 的版本字段沿用 Python 兼容策略，`module_sha256`、模块身份、全部其他字段及列表顺序仍须精确相等；第三方插件的版本和源码摘要不放宽。比较不改写冻结或实测元数据，新控制器和已核历史控制器共用此规则。
- 每次准备都先探测实际解释器，命中缓存也执行。缓存仍按 `profile_digest` 定位；兼容复核后在证明中保存 `expected_python/actual_python/python_compatibility`，旧证明可补齐。补丁变化本身不重复安装相同固定 wheel。
- 独立验收将共享策略与 `native.json.python_profile` 暂存到只读 `/request-data`。环境不兼容输出 `VIBEBENCH_RUNTIME_ERROR_V1` 并返回 `status='error', reason='python_incompatible', details`；准备就绪后输出 `VIBEBENCH_PYTHON_RUNTIME_V1`，宿主复核并在报告保留 `python_runtime`。不能把环境拒绝算成业务失败。
- 历史 runner 适配仅接受 `_PYTHON_RUNNER_SHA256` 中已核来源，且旧版本比较与导入定位片段均唯一匹配。只在可信临时副本替换版本判断，并记录原始／实际摘要；原合同和冻结文件不改。与重复身份适配组合时仍反查原始字节；Arrow 外层入口的内层 runner 同样核源并只读暂存。新控制器的共享策略须在执行函数局部导入，兼容复制为隔离 worker 的运行方式。
- `failure` 包含字符串 `code/phase/message`、布尔 `retryable`、时间 `first_at/last_at`、整数 `attempt_count/generation`、可空 `retry_at/resolved_at` 及 `details`。message 至多 400 字符；details 仅允许 `expected_python/actual_python/python_compatibility/exception_type` 的至多 120 字符字符串，不透传任意异常正文、凭据或私有路径。
- 写故障必须在服务锁内确认当前 agent 代次、current_work、账号身份及非终态工作；合法恢复允许原 work 代次较旧。故障行、对应 error 事件和 agent 摘要同事务保存；同 code 且未解决才累计连续真实尝试，换原因或已恢复后重开序列。
- 临时故障在计划开启时，前三次失败分别保存 60／120／300 秒后的恢复时间，此后使用 `max(900, schedule_interval_sec)`；等待不持续调用模型。收尾时才开启计划或旧截止已过，必须保存至少 60 秒后的实际截止。计划关闭不安排自动重试；重启／计划认领不能提前该截止。
- 实际终端启动、基线及启动后门禁均确认后才设置 `resolved_at`、清空故障 retry_at 并记录 `runtime_recovered`。启动 Pi、开始准备或 Pi settled 均不算恢复。未解决故障优先于正常收尾，但后续明确的模型阻断、人工暂停／停止和新代次继续优先。
- 宿主仅对 `claude_start` 的 waiting／rejected、严格布尔 `controller_yield === true` 及字符串 `failure.code` 结束当前循环；先让 SDK 持久化原工具回执，同批后续工具及额外推理停止，不声明目标已通过。
- 页面当前目标、工程历史和详情读取同一事实，按 started_at 区分启动／恢复失败。自动重试时间使用当前工作对应账号的真实 `schedule.next_run_at`，历史工作不能借用当前计划；已停止先显示停止。所有外部文本转义，未保存配置不被 SSE 回填，旧记录正常展示。
- 私有启动诊断使用 schema1：`at/phase/context/exceptions`，可嵌套一层 `network`；仅保留固定账号／工作／代次／handle／source、异常类型、可用 errno 和栈的文件名／函数／行号。因果链最多 4 项、每项最多 32 帧、单记录最多 64 KiB；不读取异常正文、源码行、局部变量或任意上下文字段。网络端记录在 `/run/v3/diagnostics/<随机ID>.json`，管理端记录在 `<数据根>/<projects|warmup>/startup-failures/<随机ID>.json`，目录 0700、文件 0600、原子发布并拒绝链接；保存失败不覆盖原异常或放行执行。
- 原准备错误须在 cleanup 前留证；cleanup 再失败时独立记录并保留原因果链，公开阶段为 cleanup 时继续阻塞。`runtime_files.py` 共用原安全目录／原子发布实现，`account_runtime` 保留 `atomic_json/atomic_text` 导出；control 与 account 同批镜像都必须包含诊断及文件模块。
- 只有现有人工 start、`scheduled=False` 且 `recovering=False` 可以准备和核对 `startup_unknown` 的未启动工作。须为preparing，原started_at/segment_started_at/runtime_json为空、没有任何输入动作，最近故障事件及代次匹配；核对当前身份、计划、执行准入和其它未知输入后，在服务锁外调用prepare_startup_recovery，以prepare_sender=False做零模型基础环境准备。准备失败公开固定runtime_preparation_failed说明并保留原阻塞。
- 准备后在服务锁内重读并比较原agent、work、最近错误与账号身份，后来暂停、换代、改绑或新故障均优先。独立startup_recovery_ready仍只读：环境锁内核对布局2、ready、三角色归属且运行、无内存／持久执行登记和评审交接、累计工作区注册唯一且合法、原生会话不存在，实际v3-cli-control orphans成功且为空。证明自身不创建资源或改写现场；缺失／损坏／未知证据继续拒绝。
- 人工恢复仍核对原身份、授权、冻结合同、前置、额度与控制权，沿原事务重读工作／最近错误并原子保存 manual_retry 和新控制代次；不先清空 failure 或在事务外把工作改成 paused。自动扫描及服务 recover 不核发该许可；已开始过的工作、已有输入、未知收口和旧错误不能借本分支恢复。
- 监听进程的 `/proc` 文件已打开后退出可能返回 `ProcessLookupError / ESRCH`，与路径消失一样表示原进程已结束；未知 PID／内核启动时刻核验和定向 TERM／KILL 仍保持。socket 重试只包建连探测，CA 发布或 ACK 写入的 OSError 必须按原步骤失败并留证，不能被重试吞成监听超时。

### 4. Validation & Error Matrix

| 条件 | 故障／行为 |
| --- | --- |
| 3.12.15 → 3.12.16，默认 minor，标准库源码摘要相同 | 自动适配解释器及 doctest／unittest 的版本字段，保留实测版本；业务／回归条件不变 |
| 标准库源码摘要、插件身份／顺序／其他字段或第三方版本变化 | 拒绝原生回归准入，要求复核同平台原版基线；不能仅凭补丁兼容忽略源码变化 |
| 跨主次、exact 不满足或非法版本 | `python_incompatible`；profile 自身非法则校验拒绝 |
| 探测进程非零或账号资源暂占 | `python_probe_failed`／`runtime_busy`，可按计划等待 |
| 缓存证明冲突、制品摘要不符或离线安装失败 | `python_cache_invalid`／`artifact_invalid`／`offline_install_failed`，处理后显式重试 |
| 工作区归属冲突 | `workspace_conflict`，保留原现场，仍核对身份及未知输入 |
| 未知启动、基线或收口结果 | `startup_unknown`；固定说明和异常类型，先人工核对，不自动重发 |
| 人工恢复的未启动工作处于停止环境 | 先核原故障和准入，锁外零模型准备；重读身份/代次后再核实际现场 |
| 准备期间出现暂停、改绑、工作或最近故障变化 | 拒绝旧点击，保留后来状态 |
| preparing 未启动、无输入，实际环境／工作区／进程证明全部通过 | 仅明确人工 start 接续原工作；真实启动成功前保留故障 |
| 已有输入／会话／运行时、曾启动、收口或归属未知、自动扫描／recover | 保留 blocked，不能以空运行时或旧清理回执放行 |
| `/proc` 打开后原进程退出／CA 或 ACK 写盘失败 | 前者按已结束继续；后者保存原阶段和 errno，不能伪装为连接重试 |
| 诊断路径为链接、他人可写或保存失败 | 不越界写入，不覆盖原故障，不解除执行门禁 |
| 迟到旧代次、已结束工作或账号身份变化 | 拒绝写入；不能复活计划或清除新状态 |
| Pi 正常结束、刷新或服务重启 | 保留未解决故障和真实次数；不覆盖后续明确模型错误 |

### 5. Scenarios and Examples

- 正常：`{"python":"3.12.15"}` 在 3.12.16 准备依赖并执行完整 Cerberus 原生回归；缓存及验收报告同时保留两个版本，原版业务仍应失败，参考实现应通过。
- 正常：ConfigObj 的冻结 doctest 版本为 3.12.15，实际为 3.12.16 且源码摘要相同，自动继续全部 79 个原生节点及 524 个补充示例。不能只放宽解释器而遗漏标准库元数据，也不能为兼容版本改写冻结合同。
- 边界：旧缓存只有 profile_digest，实测兼容后补齐证明；原工作较旧代次可恢复，重启不增加尝试次数。显式 `{"python":"3.12.15","python_compatibility":"exact"}` 在 3.12.16 返回明确环境拒绝。
- 错误：Pi settled 后改写成“正常结束”、把历史任务显示为当前计划的下次重试，或在每次计划到期重新请求模型解释同一确定故障。正确：读取持久 failure，历史停止任务保留停止说明，确定问题处理后从原入口恢复同一工作。
- 错误：把普通工具参数拒绝或未知执行结果加入自动重试白名单。正确：仅真实启动边界记录故障；显式恢复仍经过原身份、输入、额度、工作区及清理门禁。
- 正常：基础环境停止、旧工作在准备阶段失败且没有发过输入，人工start先零模型准备环境，再取得实际空闲证明，续原work/session/cwd与冻结设置。API/SSE在实际启动确认后才展示故障已解除。错误：自动扫描调用人工准备，或准备成功就清除旧failure。正确：自动路径保持阻塞，恢复仍需现场证明及原事务。
- 基础：`/proc/<pid>/cmdline` 已打开后，进程在读取前退出并返回 ESRCH；只移交原监听生命周期，不杀同 PID 的未知进程。CA 磁盘故障则保存 publish_ca／errno，而非反复探测端口。
- 错误：为排障保存 `str(error)`、完整 traceback 源码／locals，或把全部 startup_unknown 加入人工白名单。正确：使用固定字段私有记录，只对满足全部未启动证明的原目标开放人工恢复。

### 6. Tests Required

- `test_manual_environment_preparation_is_separate_from_read_only_proof` 核对CLI准备职责、独立真实现场证明及失败脱敏；`test_manual_unknown_startup_prepares_outside_lock_and_rejects_later_pause` 核准备期间另一线程可暂停且旧点击拒绝。`test_manual_preparation_failure_and_denied_gate_keep_original_block` 保留原故障；自动扫描/recover不得调用prepare_startup_recovery。

- `test_projects_runtime_resilience`：版本／策略边界、标准库兼容补丁及源码摘要／第三方版本／插件元数据漂移拒绝、输入不变、全部已核冻结来源及篡改拒绝、缓存实测、两空间故障投影、无模型空转、真实计数、成功才解除、重启截止、迟到取消、启动后异常脱敏及后续模型错误优先。
- `test_runtime_diagnostics`、`test_capture_settings_runtime`：原故障与清理故障独立、类型／errno／栈位置保持且合成敏感值不入记录，权限／拒绝链接／写入失败、网络协议来源和两空间 handle 归属；`test_startup_recovery` 以真实环境表和注册核对实际角色、原生会话、孤儿、执行登记和未知状态拒绝。
- `test_projects_runtime_resilience`、`test_projects_agent`：人工未启动恢复保留 work/session/冻结设置且只审计一次，自动扫描／recover、任何输入动作、已启动、运行时、cleanup／starting 和代次不符均拒绝；沿原身份／合同／授权门禁，不提前解除故障。
- `images/account/test_network_context.py` 用真实内核进程验证 stat/cmdline 已打开后的退出竞争，保留未知 PID 拒绝和定向强停；故障注入核 CA 错误只发布一次且保留阶段。`deploy/flower2api/verify_network_context.py --image <本地account镜像> --cycles 3` 在禁网合成容器内执行 7 次真实透传／抓包切换，核监听确认、持久 CA 和优雅收口，记录当前源码摘要；该底座覆盖测试不代替正式联合镜像和生产恢复验收。
- `test_project_native_verifier`、`test_project_duplicate_adapter`、`test_project_arrow_adapter`：环境错误分类与版本事实、组合适配、原文件不改及可信内层只读挂载；`test_project_native_regression` 继续核冻结节点与结果约束。
- `test_projects_pi_round` 和 `images/pi-agent/host.test.mjs`：真实 Python／Node／SDK 回执先落盘，故障交接仅一次上游请求，伪造／非布尔标志无效，混合批次及下一轮边界正确。
- 两个 `deploy/flower2api/verify_*pi*browser.py` 既有入口：API／SQLite／SSE 驱动真实 Chrome，核明暗主题、390／1280、刷新、次数／阶段／实际版本、恢复解除、XSS、旧历史不借当前时间和未保存配置保护。
- 实际核对为 3.12.16 的本地禁网容器：冻结 Cerberus 环境准备及缓存复用，原版失败、参考和完整原生回归通过；显式 exact 返回带期望／实际版本的环境错误。不以 mock 版本函数代替此证据。
- 同版禁网容器另核 ConfigObj 冻结原版及原线上候选：业务检查通过、79 个原生节点及 524 个补充示例全部匹配原合同；改变标准库源码摘要仍返回环境 error。`test_project_native_regression` 在补丁版本不同的真实 unittest 子进程中继续拒绝错误候选、跳过漂移和空集合。

