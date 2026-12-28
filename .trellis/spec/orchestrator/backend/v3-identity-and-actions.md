---
applies_to: [services/orchestrator/account_runtime.py, services/orchestrator/main.py]
triggers: [原生TLS账号身份, 独立账号动作, 真实进程指标]
---

# v3 原生 TLS 账号身份同步与独立账号动作

## Scenario: v3 原生 TLS 账号身份与同步

### 1. Scope / Trigger

- 修改首次同步、已有账号绑定、环境身份状态、CLI 版本或网络模式时适用。切换原生 TLS 后不能继续要求普通任务生成只有 Recorder 才能写出的身份文件。

### 2. Signatures

```text
POST /api/accounts/{aid}/cc2api/sync
  -> {ok, created, cc2api_account: {id, ...}}
AccountRuntime.read_cli_identity(row: dict, version: str) -> dict
AccountRuntime.identity_import(account: dict, version: str) -> dict
source = cli:/v1/messages:metadata.user_id.device_id
       | cli:2.1.293:config.userID
       | cli:2.1.354:config.userID
CLI payload: device_id, environment_id, source, canonical_env, canonical_prompt,
             canonical_process（可选，实测格式见下方独立动作契约）
```

### 3. Contracts

- 官方 2.1.293 与 2.1.354 经实证确认：`metadata.user_id.device_id` 等于 `.claude.json.userID`，与独立 `machineID` 区分。仅对已验证精确版本开放本地来源；其他新版本须另做隔离验证，不根据同名字段猜测。
- 固定 HOME 的 userID 必须为 64 位小写 hex，账号 UUID 必须非空且与管理 profile 一致。不能生成新设备、只按邮箱匹配或回退 Linux machine-id。已完成登录无需额外模型任务或完整抓包。
- 外部既有 profile 迁入新固定环境时，`identity_import` 只 ensure 并读取身份，不替代登录对 HOME 的初始化。只允许对本次新建、未绑定且无任务历史的环境在空闲停止后创建缺失的 `home/.claude.json` 与 `home/.claude/.credentials.json`，保留原 userID/UUID；已有内容不匹配时拒绝覆盖。随后仍经正式创建/关联校验，绑定后三份运行快照只保留 AT。不能为让校验通过而生成新设备或削弱冲突检查。
- 已有 `runtime/identity.json` 的 JSON、来源、冲突标记、设备格式及账号归属均须校验；已验证版本的本地设备与旧观察不同仍阻止同步，不能覆盖证据。未知版本只接受已有正式请求观察。
- 同步按 owner → profile → environment 锁序读取；环境 GET 尝试非阻塞取得同序锁，维护时返回待核对状态，不创建／唤醒环境、不生成证据文件。身份状态必须反映实际校验，不只检查文件存在。
- cc2api 仍要求内部服务证明及合法环境；本地来源必须与 `canonical_env.version` 和 `version_base` 同为 `2.1.293` 或同为 `2.1.354` 精确匹配。已有设备不自动替换。
- 已绑定重授权成功返回 `credentials_synced:true` 与原绑定 ID；未绑定 v3 保存返回 `credentials_synced:false, cc2api_account_id:null`。浏览器授权完成不代表保存成功，首次绑定仍须显式同步。

### 4. Validation & Error Matrix

| 条件 | 结果 |
|---|---|
| 2.1.293 / 2.1.354 登录产物齐全，无任务／无 Recorder 文件 | 可导出原设备并同步 |
| 只有管理 profile、固定 HOME 登录文件缺失 | 409；新建空环境按迁移前置初始化，已有环境拒绝盲目覆盖 |
| userID 缺失／类型错误／非 64 位小写 hex，或 UUID 不符 | 409，准确错误，不替代身份 |
| 历史观察损坏、未知来源、冲突或账号不符 | 409，保留原观察 |
| 未验证版本且无请求观察 | 409，提示版本身份来源未验证 |
| 来源与版本不符、缺内部服务证明 | cc2api 401，不创建账号 |
| GET 遇到维护锁 | 显示设备身份待核对，不等待维护完成 |

### 5. Scenarios and Examples

- 正常：官方 2.1.293 登录后按原生 TLS 模式显式创建或关联，cc2api 保存同一 userID；旧 sync API 保持兼容，已绑定重授权更新原账号凭据。
- 迁移：先关闭源调度/刷新入口并完成锁屏障，再把最终权威登录态与原 CLI 身份放入目标 profile；新建空 HOME 补齐必要文件后走正式绑定。旧任务、会话和工作目录不随账号迁入。
- 基础：未绑定账号重授权仅保存本地，页面明确尚未关联；未知版本有历史请求观察时沿用旧来源。
- 错误用法：为了补身份让用户反复跑普通任务，或直接用 machineID 兜底。正确处理：对已验证版本读取官方持久 userID，并保留所有冲突保护。

### 6. Tests Required

- `test_account_runtime.py`：无任务／无抓包导出、缺失及错误类型、UUID 不符、损坏／冲突观察、未知版本、GET 不唤醒及维护锁释放。
- `verify_cli_quota.py`：真实官方 2.1.293、不同的合成 userID／machineID、两条本地请求身份相符；采集前后请求完全一致且零 usage，Docker network=none。
- `verify_reauth_stack.py`：空 runs 表、无 identity.json，经正式同步 API 创建及绑定后核对网关 device_id；真实页面重授权后检查两端 DB、profile、AT-only HOME、回执、原账号／设备／策略和可见结果提示。
- 既有登录态迁移验收：读取源版本真实 DTO；resolve 的有效期必须满足该版 handler（当前 60–7200 秒），不能把参数校验返回的 400 当作刷新锁屏障。核对停用后的锁内 inactive、唯一所有者、原身份/代理/策略、三份 AT-only、原生用户可读与 API Token 范围复原；不运行真实模型压力探针。
- `test_login_drafts.py` 与 `verify_login_drafts.py`：未绑定提交返回明确 false/null，页面显示仅本地保存。官方 CLI 实证与合成成功链分别报告，不以替身冒充官方验证。



## Scenario: v3 独立账号动作、真实进程指标与完整转发验收

### 1. Scope / Trigger

- 修改 bench → cc2api 创建/关联、进程观察、账号卡片或 v3 转发验收时适用。设备来源沿用上方原生身份契约；凭据更新沿用重授权事务，不能把指标更新接到 OAuth 刷新路径。

### 2. Signatures

```text
POST /api/accounts/{aid}/cc2api/create
POST /api/accounts/{aid}/cc2api/bind  {cc2api_account_id: StrictInt > 0}
POST /api/accounts/{aid}/cc2api/process
POST /admin/accounts/:id/cli-process/import
AccountRuntime.ensure(..., preserve_proxy: bool = False)
AccountRuntime.process_identity_import(account: dict, version: str) -> dict
AccountRuntime.process_import(row: dict, container, version: str) -> dict
process_metrics.sample_process_metrics(root, proc, cli, cgroup) -> dict
AccountService::import_cli_process(id: i64, input: &CliProcessImport) -> Result<Value, AppError>
AccountStore::update_cli_process(account: &Account, process: &Value) -> Result<(), AppError>
```

`CliProcessImport` 为 `device_id/email/account_uuid/environment_id/cli_version/canonical_process`，拒绝其它顶层字段。内部导入同时要求管理员鉴权、v3 服务证明和运行门禁。响应为 `{ok, account_id, canonical_process}`；bench 指标响应使用 `cc2api_account_id`，均不含凭据。

### 3. Contracts

- 页面未关联时显示“创建网关账号”“关联已有账号”；已关联账号的“更新进程指标”位于任务账号配置的折叠“高级维护”。“重新授权”保持独立。关联选择从养号表单移出，后者只保存养号/额度。按钮状态不能替代服务端绑定/身份/占用校验。公开凭据归属消息使用“网关”，内部 cc2api 字段和路径保持兼容。
- 创建只接受未关联账号；匹配到现有身份返回冲突及关联提示，不自动切换。关联接受显式目标，只匹配该账号，不创建；按原所有权保护镜像 cc2api 权威凭据，保留养号和目标策略。新 UI 不再调用 `/cc2api/sync`，旧 sync 和 warmup 绑定字段保持兼容。
- 任务侧真正创建的载荷显式设置 `request_backend="native293"`、`five_hour_usage_limit_percent=85`、`seven_day_usage_limit_percent=80`、`upstream_session_pool_enabled=true`、`upstream_session_pool_size=4`、`upstream_session_refresh_policy="owner_only"`、`concurrency=4`、`rpm_limit=50`。额度闸线按对应窗口已用百分比计算。TTL 时长沿用默认 60 分钟；不修改 cc2api 手工创建的全局默认，不覆盖关联、指标更新、重复兼容同步或重授权后的既有策略。
- 指标更新持有 owner → profile → environment 锁序，仅核对代理配置，不能调用 `_sync_proxy` 回写代理或解析/刷新 OAuth。内部服务在排他配置门禁下拒绝活动/等待请求；不为指标写入 quiesce/停止在途发送器。存储只条件更新原身份的 `canonical_process/updated_at`，不能把旧 Account 副本整行写回而覆盖轮换后的凭据/策略。
- 实际 cgroup v2 `memory.max` 或 v1 `memory.limit_in_bytes` 提供 RAM 上限；零只表示明确的无限制。读取失败不能当作无限制，导入须与固化 RAM 预算交叉核对，不能把 RAM＋swap 或容器占用当作 RAM 限制/RSS。
- root 监督循环每两秒只读 procfs；只采 UID1000、root 所有且组/其它用户不可写、已完成版本缓存中的原生 `/cli/<version>/node_modules/@anthropic-ai/claude-code/bin/claude.exe`。核对进程启动时刻防 PID 复用，不读取命令正文或环境变量，不把 Node 探针/发送器当 CLI。
- Docker 默认无 SYS_PTRACE；仅在读 exe 链接时匹配账号 fsuid/fsgid，立即恢复后由 root 核对缓存，不能增加容器权限。root 私有 `runtime/process-metrics.json` 使用 schema=1、环境归属及最多 32 个版本，私有锁内原子写入、0600、文件 fsync；坏记录保留并拒绝导入。采样不发请求、不启动额外模型任务，普通观察失败不停止 API。
- `canonical_process.observation` 固定 `source="v3:procfs:cli"`、32 位小写 hex `environment_id`、精确 `cli_version`、UTC 秒 `observed_at/sampled_at`、整数 `sample_count`、字节 `rss_bytes/rss_min_bytes/rss_max_bytes`。内存/样本计数必须非负且小于 2^53；时间有限且不超当前 60 秒，采样时刻不晚于观察时刻。count=0 时采样时间及三个 RSS 都为 null；count>0 时它们必须齐全且 `0 < min <= rss <= max < 2^53`。
- 容器上限可独立导入；RSS 没样本显示“未采集”，有样本显示真实时间。v3 observation 不填旧兼容默认堆/CPU/RSS 范围，上游只发送有依据的 constrainedMemory 和可选 rss，内部来源元数据不进入遥测。普通旧账号画像沿用既有兼容，已有 v3 账号通过独立按钮补齐，不批量迁移设备或凭据。
- 完整转发验收使用真实调度器、空 SQLite、随机部署、两账号发送器、HTTP CONNECT/SOCKS 与本地 HTTPS 上游；来源 IP、合成标记、发送器 request_id 和响应哈希须可关联。正式 messages JSON/SSE、实际 CLI/API 并行、取消收口和失败关闭分别验收，不能以 ClientHello/502 或 runs-stream 代替成功业务响应。
- 原生池验收探针显式以 `user='1001:1001'` 执行并校验 `geteuid()==1001`，避免 root 启动的 TLS broker 与降权 worker 的 procfs 权限混淆。保留六 worker、一个封存映像、内存预算和默认120秒空闲回收断言，不能因探针权限失败放宽数量要求。
- 隔离构建仅显式启用 Cargo `v3-verification` 与 Docker `verification-control/verification-account`，临时根位于 `/run/v3/verification-ca.der`，仍验证签名与主机名。正式 control/account 不依赖这些阶段，不含该读取路径，不新增运行时 CA/跳过校验开关。测试镜像/清单不发布；生产非模型 HTTPS 与真实模型推理分别报告，受限账号不用于模型探测。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 已关联时创建/关联、创建遇已有匹配、关联目标不存在 | bench 409，不自动创建/改绑 |
| 任务侧首次创建 cc2api 账号 | 原生运行时 native293；5h 已用闸线 85%，7d 已用闸线 80% |
| 非 v3 或未关联时更新指标 | 409；不可用账号 404 |
| 代理不一致、来源/版本/样本/内存预算错误 | 409，不改目标进程、代理或凭据 |
| 内部证明缺失/伪造 | cc2api 401，不写库 |
| 活动/等待 API 或 CLI 维护占用 | 内部拒绝，原数据与在途流保持；bench 返回受控 409/502 |
| 新账号无 CLI 样本 | 上限准确，RSS null / 未采集 |
| 发送路径、代理、证书/主机名、绑定/代次/目标错误 | 明确失败，无直连回退和不安全重放 |

### 5. Scenarios and Examples

- 正常：未关联账号点击创建，使用原生运行时 native293、5h 已用闸线 85%、7d 已用闸线 80%，其余六项为 rewrite/开启/4/owner_only/4/50；已存在则显式选择关联，保留管理员自定义 strip/关闭/2/mapped_request/2/17 及运行时、额度闸线。关联后更新指标只改进程字段。
- 基础：`constrained_memory=1610612736`、`sample_count=0`、`sampled_at/rss_*=null`，页面显示容器上限 1.50G 与 CLI RSS 未采集；之后真实 CLI 样本补齐 RSS 和时间，停止/重启不伪造新样本。
- 错误用法：点击“更新进程指标”顺便 resolve OAuth，或把缺失堆数据填成静态默认值。正确处理：独立身份/观察载荷与条件列更新，未知项不发送。
- 错误用法：首个 session ID 未改变就判定池无效，或丢弃 urllib3 读取器后再测试“在途”拒绝。正确处理：前四个属主可保留 ID，第五个映射到四成员内；保留读取器并先断言 active>0，再取消及核对上游 completed=false。

### 6. Tests Required

- `test_process_metrics.py`：真实跨 UID procfs 路径及文件身份恢复、v1/v2/无限/损坏 cgroup、官方缓存/权限/PID/RSS、空样本、持久化及归属冲突；`test_account_runtime.py` 断言预算核对和原身份导出。
- `test_main.py`：创建冲突不刷新/关联，`test_explicit_create_sends_runtime_quota_defaults_and_preserves_warmup` 断言九项创建默认配置及保留本地养号设置；显式关联不创建/改养号、未关联指标拒绝、更新不读凭据或改账号。Rust service/store 测试覆盖坏来源/身份/版本/样本、条件列写入与并发凭据/策略保护；identity/rewriter 测试覆盖对象及 base64 中未知堆/CPU 不外发、旧画像兼容。
- `verify_forwarding.py --build ...` 复用 canonical 冻结与联合清单；实际浏览器点击三入口、明暗与 1440/720px、官方 CLI RSS → API/SQLite/卡片。正式 `/v1/messages` JSON/SSE 响应哈希、Billing 与 5→4 session、两账号隔离、实际官方 CLI 与 API 并行、取消及全部故障场景均通过；网关专属网络命名空间的公网阻断计数为零，结束按本次精确标签清理。
- 正式镜像继续跑 `verify_stack.py --browser --reauth`，核对原 ID、AT-only HOME、完整 profile、创建默认策略/TTL、错误登录/取消/草稿恢复及旧哨兵。页面驱动等首次列表事件处理器就绪，避免人为并发初始查询；失败保留脱敏证据。
- `cargo fmt --check && cargo test`、Python 全量及前端构建保持。可用账号的真实 Anthropic 推理单独验收，不用测试替身/生产非模型 200 冒充。


