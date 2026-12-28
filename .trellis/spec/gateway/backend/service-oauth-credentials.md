---
applies_to: [services/gateway/src/service/oauth*.rs, services/gateway/src/service/credential_ownership.rs]
triggers: [OAuth凭据解析, 永久凭据错误切号, v3重授权凭据导入]
---

# OAuth 凭据解析、永久错误切号与 v3 重授权导入

## Scenario: 受信任管理端解析 OAuth 凭据

### 1. Scope / Trigger

- 修改 `POST /admin/accounts/:id/oauth-credentials/resolve`、`AccountService` OAuth refresh 锁、usage 获取 token，或新增需要消费最终 AT/RT 的受信任服务时适用。
- 该接口用于让外部 orchestrator 复用 cc2api 的单一 RT 刷新所有权，不是浏览器或普通网关 token 的公开接口。

### 2. Signatures

管理 API：

```http
POST /admin/accounts/:id/oauth-credentials/resolve
Authorization: Bearer <admin password>
Content-Type: application/json

{
  "min_validity_seconds": 2400,
  "force_refresh": false
}
```

响应：

```json
{
  "account_id": 1,
  "access_token": "<secret>",
  "refresh_token": "<secret>",
  "expires_at": 0
}
```

service 入口：

```rust
AccountService::resolve_oauth_credentials(
    id: i64,
    min_validity_seconds: i64,
    force_refresh: bool,
) -> Result<OAuthCredentialSnapshot, AppError>
```

### 3. Contracts

- handler 默认 `min_validity_seconds=2400`，只允许 `60..=7200`；`force_refresh` 默认 false。
- 只接受 `status=active` 且 `auth_type=oauth` 的账号，AT、RT、`expires_at` 任一缺失都拒绝返回。
- 每次 resolve 都必须获取 `oauth:refresh:account:<id>` cache lock，即使当前 AT 仍有效也不能走无锁快路径；这样返回快照不会与 Gateway、usage poller 或另一个 resolve 的 RT 轮换并发。
- 获锁后重新读取账号；需要刷新时复用同一 refresh 实现并落库；返回前再次读取账号，确保 AT/RT/过期时间来自同一次最终存储状态。
- `force_refresh=true` 只用于消费者已经观察到 401 的单次恢复。调用方不得用它做周期轮询，也不得自行拿响应 RT 调 OAuth endpoint。
- `resolve_upstream_token` 只允许临时刷新失败时使用仍有效 AT 的兼容 fallback；永久凭据错误不得回退。管理端 resolve 不允许返回不满足最小有效期的旧快照。
- `refresh_usage` 通过同一 token resolve 链路获取 AT，避免 usage poller 与管理端消费者形成第二条无锁刷新路径。
- tracing、错误和测试输出不得记录 AT、RT、Authorization、邮箱/UUID 的真实映射。

### 4. Validation & Error Matrix

| 条件 | 结果 |
|------|------|
| `min_validity_seconds < 60` 或 `> 7200` | `BadRequest` |
| 账号不存在 | 现有 store 的 not found 错误 |
| 账号 disabled | `BadRequest`，提示不是 active |
| SetupToken 账号 | `BadRequest`，提示不是 OAuth |
| AT 剩余时间满足要求 | 仍获取账号锁，最终重读后原样返回 |
| AT 临期或 `force_refresh=true` | 锁内刷新、落库、最终重读后返回 |
| refresh token 缺失 | 更新 auth error，返回 `PermanentCredential` |
| refresh 返回 `invalid_grant` | 返回 `PermanentCredential`，不使用旧 RT/AT 伪装成功 |
| 等待锁超时 | `ServiceUnavailable`，不返回锁前快照 |

### 5. Good/Base/Bad Cases

- Good：Gateway 正在轮换 RT，bench resolve 等待同一 lock；锁释放后重新读库并拿到新 AT/RT，而不是返回进入函数时的旧副本。
- Base：AT 仍有 1 小时有效期，resolve 获取锁后不发 refresh 请求，只最终重读并返回当前快照。
- Bad：先检查 `has_valid_oauth_access_token`，有效就直接返回；检查后到返回前另一个刷新者可能已经轮换 RT。
- Bad：管理端 resolve 刷新失败后返回仍有效旧 AT；bench 会把不满足本次运行窗口的凭据当作已准备完成。

### 6. Tests Required

- handler 单测覆盖默认值、60/7200 边界和越界拒绝。
- service 单测覆盖有效 AT 不刷新但仍返回完整快照、非 OAuth/disabled 拒绝。
- 人工占用账号 refresh lock，启动 resolve 后断言其等待；更新 store 的 AT/RT 并释放锁，断言返回更新后的最终快照。
- refresh 成功/失败路径断言 lock 总会释放，响应和日志不包含额外账号字段。
- 完整改动至少运行 `cargo fmt --check` 和 `cargo test`。

### 7. Wrong vs Correct

#### Wrong

```rust
let account = self.store.get_by_id(id).await?;
if account.has_valid_oauth_access_token(min_validity_seconds) {
    return Ok(snapshot_from(account));
}
```

#### Correct

```rust
let lock_key = format!("oauth:refresh:account:{}", id);
let lock_owner = Uuid::new_v4().to_string();
let acquired = self
    .cache
    .acquire_lock(&lock_key, &lock_owner, OAUTH_LOCK_TTL)
    .await?;
if acquired {
    let result = self.resolve_oauth_credentials_locked(id, policy).await;
    self.cache.release_lock(&lock_key, &lock_owner).await;
    return result;
}
```

有效 AT 也必须在同一账号锁内最终重读后返回。


## Scenario: OAuth Token 预解析永久凭据错误停用与切号

### 1. Scope / Trigger

- 修改 OAuth token endpoint 错误分类、`AccountService::resolve_upstream_token`、Gateway 请求转发前 Token 预解析，或账号认证失败停用逻辑时适用。
- 目标是在账号级凭据已确定永久失效时停用当前账号并在同一请求内切号，同时避免 OAuth endpoint 临时故障触发批量误停或逐账号放大。

### 2. Signatures

```rust
AppError::PermanentCredential(String)

oauth::refresh_oauth_token_at(
    refresh_token: &str,
    proxy_url: &str,
    token_url: &str,
) -> Result<RefreshedOAuthTokens, AppError>

AccountService::resolve_upstream_token(id: i64) -> Result<String, AppError>
AccountStore::disable_for_auth_failure(id: i64, reason: &str) -> Result<(), AppError>
AccountService::disable_for_auth_failure_if_current(expected: &Account, reason: &str) -> Result<(), AppError>
```

- Gateway 适用入口为 `/v1/messages` 与 `/v1/messages/count_tokens`。
- `PermanentCredential` 的外部 HTTP 映射保持 503；所有候选耗尽时返回 Anthropic `api_error` 形状的通用 503。

### 3. Contracts

- OAuth 非 2xx 响应只读取最多 4 KiB 错误体，并只接受最长 64 字符、由 ASCII 字母数字、`_`、`-` 组成的短 `error` 码。不得记录 `error_description`、完整响应正文、AT、RT、Authorization、Cookie 或代理密码。
- 仅客户端错误且状态不是 429、短错误码为 `invalid_grant` 时返回 `PermanentCredential`。429、5xx、网络/超时、响应解析失败和其他错误码保持临时错误；临时 HTTP 状态优先于响应体中的 `invalid_grant` 文本。
- OAuth 账号缺少 refresh token 时必须在有效 AT 快路径之前返回 `PermanentCredential`；有效 AT 不能掩盖已无法续期的账号状态。
- 永久凭据错误必须保留到 Gateway，不得包装回普通 `ServiceUnavailable`，也不得使用仍有效旧 AT fallback。临时错误可继续复用尚未过期的 AT，并且不得切换到其他账号放大 token endpoint 故障。
- 只有 Gateway 请求调度路径负责停用账号；管理端 resolve、usage、telemetry 和后台任务可观察该错误，但不得仅因一次解析调用自行修改账号状态。
- Gateway 收到 OAuth `PermanentCredential` 后调用 `disable_for_auth_failure_if_current`，按原 AT/RT 且仍为 active OAuth 的条件写入。实际命中时原子写入 `status=disabled`、相同的 `auth_error` / `disable_reason` 并清空两项限流时间；已换凭据或人工停用时忽略旧回包，SQL 失败仍向上返回。无条件 `disable_for_auth_failure` 保留给既有 SetupToken 路径。
- 停用成功后把账号加入本轮 `exclude_ids`；`/v1/messages` 还必须显式释放当前 slot，再继续账号选择。sticky 选择必须服从同一排除集合，同一请求内每个永久失效账号最多探测一次。
- 永久凭据排除必须使用独立状态判断，并在候选耗尽时优先于历史 429 返回通用 503；不得改变普通 401 恢复失败与历史 429 的既有优先级。

### 4. Validation & Error Matrix

| 条件 | 分类 | Gateway 行为 |
|------|------|--------------|
| HTTP 400，`error=invalid_grant` | `PermanentCredential` | 原子停用、排除并切号 |
| refresh token 缺失，即使 AT 仍有效 | `PermanentCredential` | 不调用 token endpoint，原子停用并切号 |
| HTTP 429，即使正文含 `invalid_grant` | 临时错误 | 不停用、不跨账号重试；有效 AT 可 fallback |
| HTTP 5xx，即使正文含 `invalid_grant` | 临时错误 | 不停用；有效 AT 可 fallback |
| 网络、超时或响应解析失败 | 临时错误 | 不停用；无有效 AT 时保持当前失败语义 |
| 首账号永久失效、后续账号可用 | 永久错误已隔离 | 当前请求由后续账号完成，不向客户端泄漏前一账号错误 |
| 所有候选永久失效 | 永久错误已隔离 | 返回通用 Anthropic 503，每个账号最多探测一次 |
| 先收到 429、后遇永久凭据错误 | 永久错误已隔离 | 返回通用 503，不返回旧 429 |
| 账号停用 SQL 失败 | 存储失败 | 立即返回错误，不继续切号 |

### 5. Good/Base/Bad Cases

- Good：高优先级 OAuth 账号刷新返回 `invalid_grant`，Gateway 原子停用并排除该账号，释放 slot 后由第二账号完成原请求；后续请求不再调度失效账号。
- Base：token endpoint 返回 503，旧 AT 仍有效；请求继续使用旧 AT，账号保持 active，备用账号不参与本次请求。
- Bad：根据完整错误字符串包含 `invalid_grant` 决定停号；429/5xx 代理错误可能夹带该文本，造成批量误停。
- Bad：先检查 AT 有效期再检查 RT 是否存在；缺失 RT 的历史账号会继续被调度，直到 AT 过期后才暴露故障。
- Bad：永久错误切号后仍优先返回之前缓存的 429，客户端会看到错误的失败原因，且无法确认永久失效账号已被隔离。

### 6. Tests Required

- OAuth 分类单测覆盖：标准 400 `invalid_grant`、错误描述脱敏、429/5xx 携带 `invalid_grant` 仍为临时错误、未知错误码保持临时错误。
- AccountService 单测覆盖：有效 AT 不能绕过缺失 RT、永久错误不 fallback、临时错误仍可 fallback、管理端凭据快照保留永久错误类别。
- Gateway 回归覆盖：普通 `/v1/messages`、sticky、`count_tokens` 的停用切号；缺失 RT；所有账号永久失效；先 429 后永久失效；5xx 和网络失败不误停、不切号。
- Store 测试断言 `disable_for_auth_failure` 同时写入 disabled、两类原因并清空两个限流时间。
- 完整验证至少运行 `cargo fmt --check`、OAuth/账号/Gateway 定向测试、`cargo test` 和双仓 `git diff --check`。

### 7. Wrong vs Correct

#### Wrong

```rust
let token = account_svc.resolve_upstream_token(account.id).await?;
```

该写法把永久凭据错误直接返回给客户端，账号仍保持 active 并在后续请求中反复入选。

#### Correct

```rust
match account_svc.resolve_upstream_token(account.id).await {
    Ok(token) => token,
    Err(AppError::PermanentCredential(reason)) => {
        account_svc
            .disable_for_auth_failure_if_current(&account, &reason)
            .await?;
        exclude_ids.push(account.id);
        drop(slot_guard);
        continue;
    }
    Err(error) => return Err(error),
}
```

实际永久错误停用后切号；旧凭据快照已过期时只排除本请求中的旧候选，不能停用新登录凭据。临时错误沿用原失败或有效 AT fallback 语义。


## Scenario: v3 重授权凭据导入与迟到回包保护

长期刷新权、上游活动排空、交接回执与双栈存储统一遵循 [凭据单一所有者与交接协议 1](../../orchestrator/backend/v3-credentials-and-reauth.md#scenario-v3-凭据单一所有者与交接协议-1)。这里的短期登录租约、导入幂等与认证状态恢复不能绕过该门禁；已提交导入操作通过所有权回执的 `import_operation_id` 关联。

### 1. Scope / Trigger

- 修改 CLI 重授权导入、OAuth 回执/锁、登录维护租约，或刷新/401 的认证状态写入时适用。bench 的暂存与恢复流程见 [固定账号环境](../../orchestrator/backend/v3-credentials-and-reauth.md#scenario-v3-关联重授权提交与恢复)。

### 2. Signatures

```text
POST /admin/accounts/:id/oauth-credentials/import
GET  /admin/accounts/:id/oauth-credentials/import/:operation_id
OAuthCredentialImport {
  operation_id: String, owner: String, generation: String, email: String,
  account_uuid: Option<String>, organization_uuid: Option<String>,
  access_token: String, refresh_token: String, expires_at: i64
}
oauth_credential_imports(
  operation_id TEXT PRIMARY KEY,
  account_id BIGINT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  request_hash TEXT NOT NULL, created_at TEXT NOT NULL)
AccountService::import_oauth_credentials(id: i64, input: &OAuthCredentialImport)
  -> Result<OAuthCredentialSnapshot, AppError>
AccountService::oauth_import_status(id: i64, operation_id: &str)
  -> Result<Option<OAuthCredentialSnapshot>, AppError>
AccountService::disable_oauth_for_failed_token(id: i64, failed_access_token: &str, reason: &str)
  -> Result<bool, AppError>
RuntimeGate::begin_oauth_import(owner: &str, generation: &str)
  -> Result<OAuthImportPermit, AppError>
```

### 3. Contracts

- 两路导入/对账要求管理 Bearer 和 `x-v3-service-token`；`V3_RUNTIME_URL` 非空，`V3_INTERNAL_TOKEN` 至少 32 字节且恒时比较。浏览器不持内部秘密，不公开凭据快照。
- DTO 拒绝未知字段。操作 ID 为 32 位十六进制；bench 生成小写 UUID hex。邮箱非空且最多 320 字节；AT/RT 非空、各不超过 16384 字节且只含非空白可见 ASCII。新提交有效期为 UTC 毫秒，至少剩余 60 秒。
- 原账号须为 OAuth；邮箱、已有非空 UUID/组织按 trim/ASCII 忽略大小写匹配。原 UUID/组织已存在时，新值不可缺失。接口不修改设备、画像、代理或身份字段。
- 复用 `oauth:refresh:account:{id}` 的 Memory/Redis 锁：TTL 180 秒（覆盖 `prepare 120s + headers 30s + body 15s`）、500ms 间隔最多 20 次等待。锁内重读回执/账号，首次导入要求未过期、claimed、exclusive 的同代 `login:` 租约，active/importing 均为 0；`reauth/prepare` 在 `gate.operation` 内先核验该锁空闲，防止在途刷新被提前改代丢新 RT。
- OAuth 刷新统一使用禁用重定向、10 秒建连超时与零空闲连接池的后台客户端，并在发送前为全部 Claude Code OAuth（含独立无归属 V1/V2）登记 `tui_oauth_refresh.pending=1`。仅客户端/请求构造或无重定向 `is_connect()` 建连前失败返回 `before-send`（`ServiceUnavailable`）并按「先清 `pending`、再开受管门禁」释放；写后断流、响应头/正文超时（独立总期限 30s、v3 正文 15s）与 429/5xx 保守保留 `reconcile` 与 `pending=1`。
- 受控人工恢复入口 `POST /admin/accounts/:id/oauth-credentials/recover-refresh`（v3 协同模式强制 `x-v3-service-token` 与 `expected_generation`）使用非阻塞 `gate.operation.try_lock()` 与单次抢锁防双击重放，先做同代确定终态只读核对（`Active+ready -> already_ready`，认证失效停用 `+ready -> permanent_credential_error`，零上游请求）支持丢包幂等收口；实际刷新在单事务内原子提交换票或精确 `reason` 停用 + 清 `pending` + 归属 CAS，`before-send`/`uncertain` 保持锁定。
- 凭据、回执与认证恢复同事务写入；按原 AT/RT、状态、停用原因、邮箱及 UUID/组织做条件更新。冲突回滚回执。SQLite/PostgreSQL 共同幂等建表，回执只存请求 SHA256 与元数据，不额外保存令牌。
- 同操作、同账号、同载荷返回当前权威快照，不重写首次 RT；载荷/账号冲突拒绝。提交响应包含 `imported:true`、账号/操作 ID、AT/RT/毫秒有效期。对账无回执返回 `imported:false` 与账号/操作 ID；导入仍在途时返回不可确认错误，不能伪报未提交。
- 导入清旧 auth_error。仅 disabled 且 auth_error 等于 disable_reason、原因属于已有 OAuth 401、缺 RT 或已分类的非 429 客户端 `invalid_grant` 时恢复 active。支持已有 `permanent credential failure: ` 前缀；人工/其他停用、限流及未知配置保持，不调用会清限流的通用 enable。
- import permit 固定在途占用，release 在 importing 非 0 时拒绝。`fence` 仅同代排他 `login:` 租约使用，将 phase 写为 reconcile、expires_at=0，撤销后续导入；已在途事务仍须对账收口。
- 所有 OAuth 刷新成功/失败/缺 RT 写入按调用时 AT/RT 条件更新；失配丢弃旧结果并重读。gateway/count_tokens/prime 的 401 按实际失败 AT 重读，再以当前 AT/RT 和 active OAuth 条件停用，不能用刷新前的账号副本停用刷新后的结果。prime 的失败 AT 仅内存传递，不进日志/回执；转发与重试协议保持。

### 4. Validation & Error Matrix

| 条件 | 结果 |
|---|---|
| 缺管理或内部服务证明、非 v3 | 401 |
| DTO/令牌/操作 ID/身份/有效期不合法 | 拒绝；service 的 BadRequest 为 400，JSON 结构错误由 Axum 拒绝 |
| 登录租约不存在 | 400，不导入 |
| 非 claimed 同代登录租约、未排空、锁等待超时、条件写入失配 | 503，不释放维护门禁 |
| 同 ID 不同载荷、对账账号冲突 | 400，原凭据/回执保持 |
| 回执已提交且租约已失效 | 只读返回当前快照，不再次导入 |
| 导入未知或仍在途 | 503，不能返回 imported:false |
| 迟到刷新/401，或已人工停用 | 条件写入不命中，保持新凭据/状态 |

### 5. Scenarios and Examples

- 正常：原登录租约导入一次，再查询同操作回执；只更新原账号，设备与限流不变。
- 基础：人工停用账号仍可修复凭据，但保持 disabled；认证恢复与养号开关、额度门禁分开。
- 错误用法：响应丢失后生成新操作或再次覆盖第一次 RT。正确处理：保留原操作/载荷，查询回执后使用当前权威快照。
- 错误用法：锁 TTL 足以防旧回包，或按旧账号 ID 无条件停用。正确处理：OAuth 锁加 AT/RT 条件写入；401 使用实际失败令牌。
- 错误用法：取消时先 release 再查询。正确处理：先 fence，等待在途提交确定，清理暂存后才 release。

### 6. Tests Required

- `login_import_*`：只恢复认证停用、保留限流/身份；UUID/组织缺失冲突；条件更新回滚回执；同操作返回进一步轮换后的 RT。
- gateway/prime 的迟到 OAuth 401 回归：新凭据保持 active；人工停用不被旧请求覆盖；普通刷新后再次 401 仍按既有规则停用。
- `login_import_fences_late_calls_and_prevents_early_release`：在途 pin、fence 后拒新导入、释放前 API 关闭、确认后放行。
- `cargo fmt --check && cargo test --locked`；SQLite 实测及 PostgreSQL SQL 兼容检查。隔离临时 DSN 未配置时明确记录已有 PostgreSQL 测试 skipped/ignored。

