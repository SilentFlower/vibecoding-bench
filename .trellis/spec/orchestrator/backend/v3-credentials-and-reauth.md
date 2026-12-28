---
applies_to: [services/orchestrator/account_runtime.py, services/orchestrator/main.py]
triggers: [凭据单一所有者, 交接协议1, 关联重授权, US宿主管理工具]
---

# v3 凭据单一所有者、关联重授权与 US 口令例外

## Scenario: US 宿主管理工具继承既有口令例外

### 1. Scope / Trigger

- 更新 `/opt/vibebench-v3-us/deploy/v3/manage.py` 时，核对该宿主已有 `server-password-override.json`。通用仓库管理工具保持全部秘密至少 32 字符；US 宿主覆盖继承其已批准的现有管理员口令。

### 2. Signatures

```text
宿主覆盖函数：_existing_us_admin_password(values: dict, deployment: str) -> bool
宿主记录：/opt/vibebench-v3-us/server-password-override.json
预检：preflight(values) -> Path
兼容检查：check_credential_compatibility(root, manifest) -> None
```

### 3. Contracts

- 工具升级先核对旧宿主文件和部署配置摘要，使用确认 CI 的通用源文件，再继承已有服务器覆盖；运维记录保留来源、base_revision、original_sha256、override_sha256 和批准原因。服务配置与现有口令保持，不把秘密写入命令行、日志或任务记录。
- 例外只对 `deployment=us`、`V3_DATA_ROOT=/srv/vibebench-v3-us` 生效。记录必须为非链接普通文件，kind 为“服务器管理密码运维调整”，override_file 为 deploy/v3/manage.py；私有 approved_admin_sha256 必须与当前已批准管理员口令一致。字段值留在宿主受保护记录，不在文档写入实际摘要。
- 仅管理员口令可使用这项既有例外；V3_INTERNAL_TOKEN、V3_SESSION_SECRET 继续至少 32 字符，新口令或其它部署沿用通用长度检查。
- 候选环境只改变 release/control image/account image/manifest 四项，其他配置逐值相等。按当前 US 选择跳过 RAM 重算时，仍保留此前的端口、归属、镜像能力及凭据所有权回退检查。
- 发布只读验证包括同批实际镜像源文件、协议能力、两库、管理鉴权与接口响应；自建采样会话单独撤销，用户会话保持。是否等待 API 转发按本次用户授权执行，CLI/Pi 和未确认输入仍须收口。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| US 现有口令与受保护批准记录匹配 | 继承既有口令例外 |
| 新短口令、其它部署或记录缺失/损坏/链接 | 不使用例外，沿通用长度检查 |
| 内部服务或会话秘密不足 32 字符 | 预检拒绝 |
| 工具/配置摘要漂移、镜像协议不匹配 | 停止发布，不覆盖当前配置 |

### 5. Scenarios and Examples

- 正常：从确认 CI 更新宿主工具，保留记录批准的现有管理员口令；新所有权回退保护与原内部秘密校验同时生效。
- 基础：其它部署继续使用仓库通用管理工具，无 US 例外。
- 错误用法：直接覆盖宿主工具后，发现旧口令不满足通用长度要求便换密码，或删除所有秘密检查。正确处理：核对已有批准记录，仅继承对应管理员口令，保留内部和会话秘密校验。

### 6. Tests Required

- 宿主定向检查：原已批准口令命中；替换为另一短口令、另一 deployment 均不命中；内部/会话秘密短值分别抛出对应长度错误，且尚未运行资源计算。
- 正式 CI 镜像在断网空库启动，验证归属协议及迁移；同批预检和实际源文件摘要通过，环境候选仅四项变化。
- 部署后健康、归属/导航、原持久身份/目标/设置、非目标容器和两库 quick_check 通过。真实供应商 OAuth、真实模型探针与这组检查分别记录。


## Scenario: v3 凭据单一所有者与交接协议 1

### 1. Scope / Trigger

- 修改创建/关联/解绑、关联重授权、OAuth 刷新、后台上游活动、归属展示或联合回退时适用。短期运行租约与长期刷新权分别持久管理，租约过期不能解除长期暂停。

### 2. Signatures

```text
GET  /admin/runtime/credential-capabilities
GET  /admin/accounts/{id}/oauth-ownership
POST /admin/accounts/{id}/oauth-ownership
POST /api/accounts/{aid}/cc2api/create
POST /api/accounts/{aid}/cc2api/bind
DELETE /api/accounts/{aid}/cc2api-binding
POST /api/environments/{environment_id}/maintenance
POST /api/gateway-accounts/{gateway_id}/oauth-credentials/recover-refresh
CredentialOwnership.record_local_authorization(account_id, version=None) -> None
CredentialOwnership.guard(account, source=None) -> None
CredentialOwnership.recover_gateway_refresh(account: dict) -> dict
check_credential_compatibility(root: Path, manifest: dict) -> None
```

- 网关表：`oauth_account_ownerships(account_id BIGINT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE, record_json TEXT NOT NULL)`；`oauth_handoff_operations(operation_id TEXT PRIMARY KEY, account_id BIGINT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE, record_json TEXT NOT NULL)`。SQLite/PostgreSQL 同事务保存所有权、回执及交接凭据，按完整原所有权 JSON 条件更新。
- bench 表：`account_credential_ownerships(account_id INTEGER PRIMARY KEY, record_json TEXT NOT NULL)`；`local_credential_authorizations(account_id INTEGER PRIMARY KEY, record_json TEXT NOT NULL)`。本地绑定与相应交接阶段用同一短事务保存；HTTP 在数据库锁外。

### 3. Contracts

- 内部接口同时要求管理 Bearer 与 `x-v3-service-token`；能力返回 `{credential_ownership_protocol:1}`。交接响应含 `protocol:1/ownership/receipt`，完整凭据快照只向受信任内部调用方返回。浏览器仅接收无身份秘密的 `owner/phase/message/remote_id/environment_id/direction/gateway_refresh_pending` 与网关 `oauth_refresh_pending` 摘要；列表批量读取，非 `gateway/ready` 或待确认刷新在 `v3_summary` 中一律标记 `account_unavailable`。
- 输入为 `protocol/operation_id/action/direction/identity/expected_generation/source_refresh_sha256/lease_owner/credentials`，拒绝未知字段；action 为 prepare/commit/finish/cancel/status，direction 为 create/attach/return/authorize/detach/reauth/retire。操作和代次为 32 位小写十六进制；identity 固定 deployment_id、environment_id、bench_account_id、device_id、email、account_uuid、organization_uuid，device_id 为 64 位十六进制。凭据为 access_token/refresh_token/expires_at（UTC 毫秒），不保存到待办、回执或证明表。
- owner 为 gateway/local；phase 为 ready/handoff/reauth/reconcile。仅 gateway/ready 允许网关新上游活动；无所有权记录的普通账号沿用原行为。坏记录只隔离所属账号，不影响整个账号列表或其他账号调度。
- prepare 先关闭新准入、持久归属并排空最多 8 秒。活动许可必须覆盖实际网络发送至结束，SSE 持有到流释放；模型、count_tokens、Hello/bootstrap、预热、额度、测试、遥测、OAuth/401 共用门禁。作用域允许的原 sticky 账号暂停时返回维护，保留绑定；不跨号绕过。归属拒绝不应触发认证停用，RPM/并发/优先级等普通配置仍可热编辑。
- detach 在本地空闲、网关排空后取当前权威快照，镜像/解绑并发布完整 HOME，远端提交 local/ready 后完成。return 必须有原本地接管回执、原 ID 与代次；由本地所有者按需刷新后交回当前 HOME，绑定并恢复 AT-only，再 finish 为 gateway/ready。root profile 落后时不能作为当前 HOME 的来源证明。
- attach 仅在当前 RT 摘要及设备/账号证明一致时认可远端当前凭据；来源不明拒绝。成功本地强制重授权可记录无令牌证明：原环境/设备/身份、RT 摘要及本次登录冻结的 `session.version`；关联时再次按该版本核验当前 HOME 后使用 authorize。独立登录未具备设备来源时允许保存本地账号、清除旧证明；不能据此解除 retired/refresh_pending 或跳过后续关联校验。
- reauth 保留原绑定及原 `login:` 租约；凭据导入回执 `import_operation_id` 与所有权回执关联，确认实际新授权导入后才允许 finish。回执保存 source_phase，取消返回原阶段，原 reconcile 不能被取消变 ready；若 `begin_reauth` 遇网关刷新锁忙 503 未生成回执，`close_reauth` 核对同代后按原操作 ID 幂等补发 `prepare -> cancel` 收口。普通执行不得冒用登录来源；未完成原操作不能开启另一个交接。
- 受管刷新发送前落库待确认；确定结果单事务保存后才恢复 ready，建连前零字节写出失败（`before-send`）安全释放，写后断流/超时/解析失败/崩溃严禁自动重试旧 RT。`finish` 已提交而响应丢失查同操作回执；静态 `gateway_refresh_pending` 仅可通过显式二次确认入口 `POST /api/gateway-accounts/{gateway_id}/oauth-credentials/recover-refresh` 协调恢复：非阻塞取 `_oauth_owner_lock`，生成内存级一次性 `x-v3-recovery-lease` 供单账号 `v3_transport`/`guard` 放行，仅做纯归属收口（禁止 `resolve_credentials` 与远端 `sync_bound`），活跃 `handoff`/`reauth`/`local`/`retired`/未绑定/坏记录一律拒绝。
- retire 无需有效 RT：先暂停原网关账号再本地删除，保留原 ID/HOME/历史；本地 retired 继续关闭普通执行，明确且身份核验成功的本地重授权才可恢复。远端明确删除仍须原绑定完整缺失证明，不能将新目标 404 当成成功。
- 两角色镜像标签 `vibebench.credential-ownership-protocol=1`，联合清单 `credential_ownership_protocol:1`；已有任一所有权记录时，只读兼容检查拒绝旧清单回退。US 沿用现有资源参数、不做生产备份、不重新计算内存；最终同批发布及健康验收由部署流程承接。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 缺内部证明、协议不匹配、未知字段或代次/来源冲突 | 拒绝交接，原凭据与回执保持 |
| 网关账号由本地管理或维护中 | 上游准入 503，不发请求、不按认证失败停用 |
| 本地归属、绑定或固定环境不一致 | 拒绝执行并提示对账，不按空绑定降级 |
| 交接超时、写入失败或回包未知 | 保留持久待办和维护，查同操作回执恢复 |
| 历史 receipt 与当前代次不符 | 拒绝旧回执，不覆盖当前 RT、不释放维护 |
| 独立未知版本登录 / 受管恢复身份未知 | 本地保存但无关联证明 / 继续维护并明确报错 |
| 任一受管记录 + 旧版联合清单 | 部署兼容检查拒绝，不写数据库 |

### 5. Scenarios and Examples

- 正常：解绑原远端 7 → local/ready；本地连续轮换三次 → return 到原 7 → HOME 仅 AT → gateway/ready，设备、缓存、策略和历史保持。
- 边界：commit 已生效而 HTTP 回包丢失，重启读取 status 的同代回执，再补镜像/绑定/finish，不能重复上传历史 RT。
- 错误用法：用到期时间较大的副本覆盖远端，或本地强制授权按后来修改的默认 CLI 版本生成证明。正确处理：按所有者/回执确认来源，证明及重验均使用实际登录冻结版本；不能确认时保留维护或明确重授权。

### 6. Tests Required

- `test_credential_ownership` 与原 runtime/reauth/deleted-binding/publication/main 回归：六个落盘边界、回包丢失、当前 HOME 来源、坏记录隔离、未知刷新关闭、原绑定重授权、独立未知版本登录与冻结版本证明。
- Rust 归属/活动许可/401/调度回归及 `account_store_timestamp_test` 的 SQLite、独立 PostgreSQL `credential_ownership_storage` 合同：双栈迁移幂等、凭据/回执原子性、条件失配、删除清理、旧 receipt 拒绝与其他账号继续准入。
- `test_manage.py`：旧联合清单拒绝且数据库字节不变。`verify_stack.py --manifest <联合清单> --browser --ownership`、`--reauth`、`--deleted-binding`：真实 HTTP、两库、Chrome、Docker 和本地合成 TLS 刷新，暂停零上游、三次刷新交回原 ID、AT-only、故障对账及删除恢复。`--source-overlay` 仅本地 dirty 清单可用且记录只读覆盖摘要；生产仍用最终干净 CI。
- 真实第三方 OAuth 可用性不以合成结果代替；部署后只读验证镜像协议、状态和既有工作，不擅自发起真实授权、解绑或模型请求。


## Scenario: v3 关联重授权提交与恢复

### 1. Scope / Trigger

- 修改绑定账号的 CLI 登录、凭据镜像、取消、启动对账及环境页维护时适用。cc2api 导入 DTO/回执/条件写入以 [服务契约](../../gateway/backend/service-oauth-credentials.md#scenario-v3-重授权凭据导入与迟到回包保护) 为准；页面连接以 [终端生命周期](../../legacy-web/frontend/login-terminal.md#scenario-v3-登录终端重连与授权链接) 为准。

### 2. Signatures

```text
POST   /api/accounts/login/start
GET    /api/accounts/login/{sid}/status
POST   /api/accounts/login/{sid}/commit
DELETE /api/accounts/login/{sid}
WS     /api/accounts/login/ws/{sid}
POST   /api/environments/{environment_id}/maintenance
AccountRuntime.ensure(account, version=None, allow_inactive_login=False, allow_login_recovery=False)
AccountRuntime.login_commit_context(session) -> dict
AccountRuntime.finish_bound_login(record: dict, snapshot: dict) -> None
LoginManager.commit_bound(session: LoginSession) -> dict
LoginManager.cleanup_reconciled(environment_id: str) -> None
```

### 3. Contracts

- 仅 v3 且明确 `force_reauth:true` 的原绑定 OAuth 账号进入重授权。该路径才允许读取非 active 配置；普通执行仍拒绝。代理沿用 cc2api，时区沿用原账号；固定容器、环境 ID、userID 与固化设备字段保留。活动 run（含 quota_wait）、续聊或其它登录拒绝开始；现有 API 等待排空，不强行截断。
- start 返回 `session_id/ws_path/name/has_sidecar/reconnectable/cc2api_account_id`。LoginSession 记录原 bench ID、绑定 ID、邮箱/UUID/组织、环境/代次、租约、phase 与提交操作。phase 为 authorizing/submitting/committed/cancelled；成功结果无 AT/RT。
- force 在原 HOME 下的 `.v3-login/<sid>` 暂存登录；复制设备配置/设置，去掉旧 oauthAccount，不复制旧 credentials。新身份必须来自 CLI 登录产物和 auth status，不从旧配置补齐 UUID/组织。
- 提交先在 owner 锁内重读原绑定/活动状态，再按 owner → profile 顺序镜像。环境页维护使用 owner → profile → environment 顺序；`cleanup_reconciled` 自行取得非重入 owner 锁，必须在维护外层锁释放后调用。HTTP 在 `_db_lock` 外。
- HTTP 导入之前原子写 root 私有 `runtime/login-commit.json`（0600），保存 sid、name、两端账号 ID、操作 ID、环境/代次、租约、phase、auth_method 与已验证身份；不保存令牌、授权码或终端全文。内存 payload 保存同操作载荷供重试。
- 导入成功先镜像权威 AT/RT/expiry 到管理 profile，保留未知配置；主 HOME 与 runtime 只发布 AT，顶层配置只更新已核对的身份字段，保留 userID。不改 bench enabled、养号开关/阈值、限流或已有额度状态。
- 本地写入/清理未完成时保留暂存和记录，不报成功。重试先查回执，用当前快照；只有明确未提交才以原操作重试。收口 tmux/进程/Recorder并销毁暂存 RT 后再 release。成功结果缓存 1800 秒，仅含账号/同步状态，允许同名同 sid 的重复 commit。
- pending 记录优先于普通执行恢复。对账先停止新心跳、核对原租约，必要时取得新维护门禁，再 fence；等待 API/发送器收口、停止原容器、查询回执。已提交则镜像当前快照；明确未提交保留原 profile。删暂存、release、删执行/提交记录后才完成。未知结果或租约被其它代次接管时保留 reconcile 和门禁。
- 普通 TTL 清理处理 authorizing/ended/ready_to_submit；不确定提交不可自动删除。取消已提交只关闭终端，不回滚远端凭据。服务重启恢复结果，不承诺恢复同一交互终端；未提交草稿沿用下方独立契约。
- status 为 `Cache-Control:no-store`，返回 phase、credentials_ready、expires_at（UTC 秒）、reconnectable 与 authorization_url；已完成返回最小 committed 状态。URL 从同 tmux 的有界屏幕提取，不持久化终端全文。

### 4. Validation & Error Matrix

| 条件 | bench 行为 |
|---|---|
| 旧部署绑定重授权、绑定但未 force_reauth | 409，保持原保护 |
| 账号有活动工作、原绑定/环境改变、身份不符或缺失 | 409，不写其它账号或原 profile |
| 未登录或导入尚不能确认 | 提交未完成；连接/导入未知为 503，保留维护资料 |
| profile/HOME/cleanup 写入失败 | 500 或受控冲突，明确重试/对账，不假报成功 |
| 无 SID、authorizing 到期 | status 404/410；WS 拒绝失效输入 |
| 环境维护占用/归属冲突、对账连接未知 | 409/503；不强行放行 |

### 5. Scenarios and Examples

- 正常：原绑定账号用 `{"name":"账号名","force_reauth":true}` 登录，提交后仍为原 cc2api ID，管理 profile 有新 AT/RT，HOME 只有 AT。
- 基础：认证自动停用可恢复，人工停用保持；未绑定登录、普通 CLI/API 并行行为沿用原分支。
- 错误用法：读复制来的旧 oauthAccount 判断新登录身份，或调用普通 commit_login 把 RT 发到绑定 HOME。正确处理：暂存去旧身份，验证本次登录，走 finish_bound_login。
- 错误用法：HTTP 超时就清暂存/放门禁，或环境页对账绕开 owner 锁。正确处理：保留记录和原操作，fence 后对账，镜像与提交共用锁顺序。

### 6. Tests Required

- `test_login_reauth.py` 使用临时真实 SQLite/文件覆盖同 ID、设备/策略保留、AT-only、身份冲突/缺失、改绑、响应丢失、部分落盘、重启/未知结果、对账占用清理和维护等待 owner 锁；显式声明远端/Docker 替身。
- `verify_stack.py --manifest <联合清单> --browser --reauth`：随机独立部署、合成 CLI/本地代理，真实页面/HTTP/WS/tmux/双 DB 验证；控制 `.synthetic-login.json` 仅在验证目录，fixtures 不进正式镜像。
- `verify_browser.py` 的 insecure_http 模式用 `v3-verify.test` 只解析到回环，Chrome 仍阻止其它公网请求；检查真实非安全上下文的复制降级。原 localhost 属于安全上下文，不能以 HTTP 协议名冒充此验证。
- 两侧凭据、回执、设备、策略、租约与暂存前后比对；结束只按随机部署精确标签清理，核对旧哨兵 StartedAt/hash 不变。恢复测试数据后再验证无遗留。
- 单测/模拟通过不证明真实 OAuth 成功或账号限制解除；上线后由部署负责人安排可用测试账号，经真实 CLI 重授权和正式 API 验收。回滚前收口所有 pending 登录，不删除新回执表。

