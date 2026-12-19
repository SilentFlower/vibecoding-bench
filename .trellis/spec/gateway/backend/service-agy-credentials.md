---
applies_to: [services/gateway/src/service/agy_account.rs, services/gateway/src/service/account.rs]
triggers: [多平台账号, AGY原生凭据管理, 反重力并发上限]
---

# 多平台账号、AGY 原生凭据管理与并发在线调整

## Scenario: 多平台账号与AGY原生凭据管理

### 1. Scope / Trigger

- 修改账号平台、AGY授权/刷新、能力保存或授权制品交付时适用。权威实现为AccountService、OAuthFlowService、AccountStore及services/orchestrator/agy_auth.py。
- 本节的选号等待适用于 Messages 和 Gemini 的 AGY 模型请求。
- CC既有管理接口和凭据返回保持兼容。AGY业务worker、Gemini路由及同形体转换由后续任务承接。AGY与工程/养号的交互属于范围外。

### 2. Signatures

- Account.platform：claude_code / antigravity，省略为claude_code。agy_system_prompt_homoglyph_enabled：bool，默认false，按账号独立保存。
- GET /admin/accounts：platform缺省claude_code；all显式查询全部平台，指定平台参与SQL过滤、计数及分页；返回当前平台范围account_counts。
- POST /admin/oauth/generate-auth-url：扩展platform、account_id，沿用proxy_url或proxy_id/proxy_revision。已有 AGY 账号换线须显式传 replace_proxy=true，并提交新目录 ID 与修订号或以 proxy_url="" 选择直连。exchange-code 沿 session_id/code 分派。
- POST /admin/oauth/:session_id/cancel?platform=antigravity；GET /admin/accounts/:id/agy-credentials；POST /admin/accounts/:id/agy-credentials/recover。
- 内部POST /internal/v3/agy-auth/{action}：start/exchange/cancel/verify/refresh/prepare/recover/retire/proxy-references。start 在重授权换线时携带 replace_proxy=true。refresh、prepare 输入 operation_id/account_id/generation/document/proxy_url，recover、retire 输入前三项。proxy-references 接收原操作 ID 列表 operations，回传 `{references: [[operation_id, proxy_url]]}` 供网关内部引用。
- gateway.account-platforms.5追加accounts.platform、INTEGER开关、UNIQUE(platform,email)及account_credential_states(account_id,generation,phase,operation_id,updated_at_ms)。阶段为ready/refresh_pending/reauth/reconcile；元数据表不存令牌。
- 网关迁移 `gateway.agy-recovery.14` 为 `account_credential_states` 增加 `first_failure` 与 `recovery_status`。私有接口 `POST /internal/v3/agy-auth/recover-status` 按账号、操作 ID 和代次返回恢复结果。
- `AccountService::select_agy_smart(AgySelectionRequest)` 接收已鉴权的令牌、目标模型与媒体、会话键、可选的回执账号、流式标志和原 HTTP 截止时间。
- AGY 账号列表和详情的 `agy_quota_exhaustion` 复用选号判断。可选字段 `gemini_until`、`claude_gpt_until` 为对应组所有已耗尽窗口中最晚的有效重置时间。

### 3. Contracts

- 迁移追加独立定义和登记摘要，冻结旧步骤。历史行按CC读取，同邮箱跨平台可并存，同平台重复迁移失败；保留账号ID、绑定、凭据及配置。未知输入拒绝，未知存量仅可见并隔离平台操作。
- AGY使用完整OAuth凭据及带时区expiry，通过AT-only原生已认证状态核对邮箱，不能信任文件id_token_email作为认证证明。CC专用调度、绑定、额度、遥测和预热均按平台守卫。
- 复用账号刷新锁，锁内重读权威账号，先以原AT/RT/邮箱条件持久关闭门禁再调用唯一RT所有者。驱动按账号文件锁串行，原操作请求摘要冻结账号、代次、凭据及代理；结果未知保留同操作材料进入reconcile，不重放RT。对于原生刷新中确认 OAuth 隧道始终未交付的操作，后台通过 `recover-status` 获取 `retired=true, phase=retired`。按原账号、操作 ID 和代次校验后，`retire_agy_credentials` 清除占用并恢复 `ready`，保留原凭据及代次。
- complete_agy_observation按原身份、原AT/RT、操作和代次CAS，在同一事务保存新AT、RT、expiry、代理、能力和新代次。失败整体回滚。同操作已提交仅确认当前同结果，禁止回写覆盖后续编辑。
- 重授权默认继承账号当前线路。显式候选随同一原生会话冻结，经过 AT-only 账号核验后，与凭据同事务提交。提交重试校验已保存线路。原生私有回执携带实际核验路线，网关重启后可按持久操作恢复。迁移持有者仍优先。
- 待提交的候选连接通过持久操作关联到原生授权材料，在代理目录投影为授权引用。连接修改和删除遵循引用保护，目录名称等元数据独立更新。目录引用失败时返回待核对。公开交换响应不包含代理连接。
- 交换授权码及恢复同次授权以原生 `GetUserStatus` 核验的已认证身份为准。创建账号、手工导入和用量刷新沿管理流程探测模型目录。管理探测先查原生状态服务和目录枚举，回收该容器后在独立同线路 AT-only 容器执行固定 CLI 的 `models`。可发送映射须同时得到两个来源的确认。
- 创建能力同事务保存。目录暂不可用时，新账号以 `model_mapping_status=unavailable` 保存，映射留空，已有账号保留其已核验映射。额度沿原生独立观测更新。能力保存在 `usage_data.capabilities`，保留 `source` 和 `observed_at_ms`，`usage_fetched_at` 为 UTC 观测时间。SQLite 和历史 PG 的这两列均为 TEXT，OAuth 专用 PG 时间列沿 TIMESTAMPTZ 转换。
- prepare先持久保存手工候选。有效AT采用AT-only核验；到期AT在同操作内用候选代理执行一次原生models刷新，再核验身份。恢复停止原RT进程，优先采用当前私有文件的新RT，原生省略RT时沿用同操作input，代理和能力取同操作回执。
- 缺失操作的recover在账号锁→操作锁内先保存not_started终止记录。显式retire核对同账号、代次和操作，停止原进程并持久retired记录，网关取得完整终止证明后才以CAS解除旧门禁。终止记录跨重启保留，迟到refresh/prepare/exchange拒绝。重新授权替代reconcile之前先走retire。
- AGY固定1.5.9、私有HOME、OOB与PKCE白名单；制品身份沿[AGY凭据研究合同](../../archive/agy-credential-contract.md)。内部操作沿Bearer及UPDATE_GATE认证准入，公开错误脱敏，完整材料不进入日志或浏览器持久缓存。
- 可选构建输入V3_AGY_AUTH_ASSET通过固定大小及完整SHA校验后冻结，省略时声明未就绪。经auth_asset_identity校验的可用制品身份进入account.content_sha256；旧清单缺省及显式未提供等价，制品双向启停均触发account_rebuild_required。control的vibebench.account-platforms=1与宿主旧版兼容门禁共同阻止旧程序误读新平台记录。
- UI在既有账号页显式选择平台，保持草稿及焦点；平台/账号切换、关闭和旧回执按generation隔离。平台筛选保留读屏标签，桌面与状态组同高，390px平台/搜索首行、状态组次行。能力目录、套餐及额度按真实来源展示，未知、过期和零分别表达。
- 启动与周期巡检用原操作已落盘的访问凭据核验账号身份。身份核对成功后按原代次提交一次。首次故障用受控阶段记录。
- 绑定账号的授权链接在登记操作 ID 与代次后建立。刷新先发时，等待原操作收尾。缓存锁到期后仍以原生写者状态为准。
- 按现有模型档位优先级选号。同档位的会话绑定可以等原账号刷新，历史回执限定候选为原账号。无绑定的独立请求优先使用就绪账号。缺少合资格的就绪候选时，可等待一个已登记的刷新。
- 选号等待先于模型准入，只读核对 `refresh_pending` 对应的原操作 ID 和代次。原操作提交新代后，重新核对同一账号及模型能力，再进行准入和读取权威凭据。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 未知平台、修改平台、AGY Setup Token、错账号身份 | 400且保持权威账号归属 |
| 重复同平台邮箱或历史迁移冲突 | 拒绝创建/迁移，保留原行 |
| 非ready发起刷新、未知回执、驱动未就绪 | 阻止新RT消费，保持可恢复阶段 |
| 选号等待中，原刷新进入待对账或操作身份被替代 | HTTP 503，公开凭据刷新失败或待核对，诊断阶段为 `credentials` |
| 选号等待达到本次请求的截止时间 | HTTP 503，公开凭据刷新等待超时，原刷新按其自身生命周期继续 |
| 驱动尚未落盘即失败 | 保存同归属终止记录后允许恢复或新重授权 |
| 代理刷新已轮换RT后核验/回执失败 | 保留同操作新RT，恢复核验后原子提交 |
| 重授权候选目录修订过期或原生结果线路不符 | 拒绝生成或提交，保留原账号状态 |
| 正在重授权的候选连接被修改或删除 | 线路受原操作引用保护，重启后仍可核对 |
| 旧操作、错误代次、跨账号终止证明 | 拒绝解除门禁或提交 |
| 制品字段、版本、大小或摘要不匹配 | 签发前拒绝；缺省未提供兼容读取 |
| 同一操作的原生写者仍在运行 | 返回 `in_flight`，授权调用继续等待 |
| 刷新材料已过期且缺少终止证明，或原厂明确拒绝 | 分别显示需要核对或重新授权，保留原操作首个失败阶段 |

### 5. Scenarios and Examples

- 正常：CC旧客户端不传platform沿旧路径；新账号页显式请求all。AGY完成OOB后按已认证身份保存，再按账号保存同形体开关。
- 边界：旧AT到期且旧代理不可用，候选新代理在唯一操作内刷新。回执丢失后recover读取已轮换材料，代理、凭据和能力同代保存。
- 正常：重授权显示实际线路，管理员可以另选目录或直连。仅成功核验原账号的授权应用该线路。
- 错误使用：只清数据库pending后重发旧RT，或把新代理单独先保存再提交凭据。正确处理：先取得持久终止证明，或按同操作恢复，并以原子CAS发布一致结果。
- 自动标题先启动 OAuth 刷新，原账号的续问随后到达。按原操作等到新代就绪，再通过普通选号和准入继续。候选暂时没有就绪账号时，直接按缺失模型账号返回 503 会耗尽客户端的重试。
- 错误使用：源码相同就复用未携带AGY的旧账号镜像。正确处理：签发时纳入已校验制品身份，由既有内容身份比较选择镜像。

### 6. Tests Required

- cargo fmt --check与cargo test --locked；SQLite/PG历史迁移、跨平台同邮箱、重复冲突、原代次CAS、能力创建与事务回滚、终止归属和迟到回执。
- test_agy_auth*.py：真实私有文件/跨进程锁，原码单次投递、RT轮换及省略、终止记录跨重启、到期新代理刷新与已落盘RT恢复；ASGI鉴权与错误脱敏。
- test_system_release.py：固定源码下制品启停双向账号重建、历史缺省、错误声明拒绝、实际签名校验；数据库定义与宿主兼容门禁回归。
- verify_agy_accounts_api.py：真实HTTP/SQLite配合合成原生服务，断连、重启、错账号、未落盘恢复及重授权、能力回读、新代理到期刷新和丢回执。
- 重授权选线由 verify_agy_accounts_ui.py 核对当前线路、目录选择载荷及成功回读。verify_agy_accounts_api.py 核对过期修订、重启引用保护、原账号提交及显式直连。
- 前端构建与verify_accounts_design.py、verify_agy_accounts_ui.py、verify_account_filters_ui.py：旧CC载荷、两账号开关、草稿/焦点、取消与迟到结果、组合筛选及390/720/1440/1920px。
- 原生OOB启动/取消与合成身份回执分别记证据。真实Google登录、身份及刷新由具备授权测试账号的外部验收独立记录，不能用合成通过冒充真实验收，模型提交预算为0。
- `verify_agy_accounts_api.py --slow-refresh` 验证先发刷新跨越普通等待时间与缓存锁租期、维护关闸和等待中断连。成功链接绑定新代次，原刷新只执行一次。
- `agy_selection_*` 验证绑定、历史回执、唯一候选、备选账号及权限模型门禁。并发请求在新代提交后复用同一凭据，等候时占用并发单位为零。测试也验证截止后原刷新状态仍在。
- `verify_agy_accounts_api.py` 验证未交付 OAuth 隧道后自动释放占用，后续续期使用新操作，原代次仅在凭据提交时递增。
- `refresh_failure_is_reported_by_gemini_and_messages` 用 SQLite 和真实入口验证待对账错误的 HTTP 状态及公开消息。


## Scenario: 反重力账号并发上限在线调整

### 1. Scope / Trigger

- 适用于反重力账号编辑、网关队列容量、原生工作池及 Docker 角色额度变更。三角色初始分配见[账号运行环境合同](../../orchestrator/backend/v3-agy-runtime-core.md#scenario-agy账号运行环境与gemini业务接入)。

### 2. Signatures

- 原管理入口 `PUT /admin/accounts/{id}` 接收整数 `concurrency`，反重力范围为 1 至 64。
- 受信 `POST /internal/v3/agy-capacity/{account_id}` 接收 `{operation_id,before,target,phase}`。操作 ID 为 32 位小写十六进制，`phase` 为 `prepare|settle|reconcile`。成功回执为 `{ok:true,operation_id}`。
- `GET /admin/runtime/accounts/{id}/config?capacity_operation=<id>` 可返回 `capacity_edit_active` 布尔值。省略查询参数保持既有配置响应。
- 发送器 `POST /internal/agy/capacity` 接收 `{account_id,environment_id,generation,max_workers}`，通过账号私有 Bearer 鉴权后核对当前配置并回传相同四字段。监督器命令 `capacity` 携带 `max_workers`、`restore_allowed`，对应 `capacity_applied` 回执。状态提供 `capacity_protocol=1`、`allocated_workers` 和生效的 `max_workers`。

### 3. Contracts

- 网关在原账号更新路径登记操作。扩容核对并实际应用角色及工作池额度后按列保存，在原 `AccountQueue` 增加容量。缩容先保存网关上限，原队列通过归还许可收紧准入。真实代理或组合凭据变更沿原维护边界。
- 监督器身份继续绑定账号、环境、代次、内核和代理。容量字段由原监督器在池锁内应用。已接单和待回填的实例继续运行，超出的空闲实例先回收，基础热进程保留到可用名额耗尽或原失效条件成立。CRIU 继续按当前额度准入。
- 编排器按同一资源计算更新角色 `Memory`、`MemorySwap` 和发送器 `PidsLimit`，核对实际容量和角色主进程。有限 RAM 在账号总额内分配，发送器额度为 `512 + 256 × max_workers` MiB，进程数额度为 `128 + 64 × max_workers`。缩容时在途数量或实际占用高于新额度则暂留原角色额度。
- 私有 `runtime/agy-capacity.json` 记录 schema 版本、账号、环境、代次、操作 ID 和原目标容量。准备中的合法差异继续使用原传输绑定。原操作结束后按持久 `concurrency` 收口；未知回包先查询实际资源及原回执，确认后清记录。新准备读取权威上限，停止环境保存容量时保持停止。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 容量非法、环境代次不符、原操作未持有 | 拒绝写入或应用该容量 |
| 旧运行发送器缺少容量协议 | 显示升级提示，保留原运行容量 |
| 内存不足或资源暂不可安全划拨 | 返回对应的资源原因，保留原网关上限 |
| 4 路在途时缩到 3 | 保留原许可和在途实例。继续按新目标归还许可和回收资源 |
| Docker 或发送器的应用结果未知 | 读取同代实例和已保存的网关上限后继续原操作 |

### 5. Scenarios and Examples

- 执行 3 路时提交 `{"concurrency":4}`。先确认发送器容纳第 4 个进程，再由原队列放行等待者。
- 缩容后仍有工具结果待回填时，回填沿原账号和进程执行。对应角色额度在实际占用允许时调低。
- 仅修改 `sender.json` 会漏过监督器回执与网关队列更新。通过原管理入口执行，按同一个操作 ID 比较角色和工作池实际状态。

### 6. Tests Required

- `test_agy_capacity` 覆盖有限额度、停止环境、连续缩扩、旧发送器以及 Docker 回包丢失恢复。`test_agy_supervisor` 核对动态进程数和原工具续接。
- `agy_sender_test` 核对鉴权、过时代次与配置不符的容量拒绝。`verify_agy_native_loopback.py --live-capacity` 验证同一监督器下 3→4→3、五笔请求各提交一次。

