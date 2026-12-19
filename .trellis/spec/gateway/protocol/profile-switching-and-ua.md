---
applies_to: [services/gateway/src/service/version_profile.rs, services/gateway/src/service/access_policy.rs]
triggers: [版本画像切换, 按客户端UA选择画像]
---

# 版本画像切换与按客户端 UA 选择画像

## Scenario: Claude Code 版本画像切换

### 1. Scope / Trigger

- Trigger: 新增或修改 `claude_code_version_profile` 可选版本，或让系统设置切换 Claude Code 版本特征。
- 本场景属于跨层契约：settings、账号 `canonical_env`、访问策略、请求重写、telemetry、前端 Settings 必须一起更新。
- 版本画像切换必须只允许内置 profile key，不能接受任意版本字符串拼装请求特征。

### 2. Signatures

关键代码入口：

```text
src/service/version_profile.rs
src/store/settings_store.rs
src/store/account_store.rs
src/service/account.rs
src/handler/router.rs
src/service/rewriter.rs
src/service/telemetry.rs
apps/web/src/api.ts
apps/web/src/components/Settings.vue
```

关键 setting：

```text
claude_code_version_profile=<profile key>
allowed_claude_code_versions=<客户端模式独立准入范围；账号模式为目标画像范围>
allowed_user_agents=<管理员自定义值，版本切换不得覆盖>
```

账号身份字段：

```json
{
  "version": "<profile.identity.version>",
  "version_base": "<profile.identity.version_base>",
  "build_time": "<profile.identity.build_time>",
  "node_version": "<profile.identity.stainless_runtime_version>"
}
```

### 3. Contracts

- `src/service/version_profile.rs` 是唯一版本画像注册表。新增版本必须声明 `identity`、`access_policy`、`request`、`billing`、`telemetry`、`endpoints` 及可选 `tls_profile` 绑定；TLS 未采样时留空并按下方默认规则兼容，不宣称已验证。
- `claude_code_version_profile` 保存时必须校验为内置 profile key；未知 key 返回 `BadRequest`，不能落库。
- 切换 profile 必须在同一事务中完成：
  - 写入 `settings.claude_code_version_profile`。
  - 客户端模式保存显式提交的 `allowed_claude_code_versions`；profile-only payload 保留存量范围。账号模式覆盖为目标画像范围。
  - 批量覆盖所有账号 `canonical_env.version/version_base/build_time/node_version`。
- 本次提交的其它 settings 也必须在同一事务中提交；任一写入失败，settings 与账号软件字段整体回滚。
- 切换 profile 不得覆盖 `allowed_user_agents`，该 setting 仍由管理员独立维护。
- 新账号创建必须读取当前 `claude_code_version_profile`，再把目标 `identity` 写入 `canonical_env`。
- 客户端模式下，请求入口冻结原始 UA 对应的内置画像或配置的默认画像，使用请求级账号副本完成重写和 telemetry；账号模式沿用账号 `canonical_env.version`。映射失败只能回退内置画像，不能拼出未验证特征，具体规则见下方「按客户端 UA 选择请求画像」。
- 只提交 `claude_code_version_profile` 的 settings payload 时，也必须调用 `reload_access_profile_config` 原子刷新准入与画像选择；未匹配 UA 的默认画像需要立即生效，账号模式还会同步改写允许范围。
- 前端 Settings 保存成功后必须重新加载 settings，回显实际落库值；客户端模式的版本范围可编辑，账号模式只读。

### 4. Validation & Error Matrix

| 条件 | 期望 |
|------|------|
| settings 提交未知 `claude_code_version_profile` | 返回 `BadRequest`，不更新 settings 和账号 env |
| 客户端模式只提交 `claude_code_version_profile` | 保留存量允许范围，原子 reload 准入与画像选择 |
| 账号模式提交 `claude_code_version_profile` | 同步目标画像允许范围，原子 reload 准入与画像选择 |
| 切换 profile 时存在自定义 `allowed_user_agents` | 原值保持不变 |
| 切换 profile 后已有账号仍保留旧 `canonical_env.version` | 视为失败，检查事务内账号批量更新 |
| 账号 env.version 不是内置版本 | 热路径回退默认 profile，避免组合未验证请求/telemetry 特征 |
| 新增 profile 只填版本号 | 视为不完整，必须补齐 request/billing/telemetry/endpoints 子画像和测试 |

### 5. Good/Base/Bad Cases

**Good**：新增 `2.1.xxx` 时先把抓包差异整理成 profile 子画像，补 settings 切换测试、账号 env 批量更新测试、rewriter/telemetry shape 测试，再开放前端选项。

**Base**：两个版本暂时共享 request/billing 子画像，也要在 profile 中显式声明共享字段，便于后续版本局部拆分。

**Bad**：在 `telemetry.rs` 或 `rewriter.rs` 里散落 `if version == "2.1.xxx"`，导致新增版本需要多处猜测。

**Bad**：允许管理员输入任意版本号，并用该字符串直接生成 UA、billing header 或 telemetry payload。

### 6. Tests Required

- profile registry：
  - profile key 唯一。
  - 默认 profile 存在。
  - 每个 profile 的 identity、access policy、telemetry UA、endpoint 字段非空。
- settings：
  - 未知 `claude_code_version_profile` 返回错误。
  - 切换 profile 后 settings 与所有账号 env 在同一事务结果中一致。
  - 客户端模式的显式范围与 profile-only 存量范围保留；账号模式使用目标画像范围。两种模式均保留未提交的 `allowed_user_agents`。
  - settings 任一写入失败时，配置与账号软件字段整体回滚；SQLite/PostgreSQL 都需覆盖。
  - profile-only payload 触发 access policy reload 的可观察行为。
- account：
  - 新账号使用当前 profile 的 `identity`。
- protocol：
  - rewriter 按请求级账号副本的 env.version 选择 UA、beta、billing/CCH 子画像；账号模式沿用持久账号。
  - telemetry 按 profile shape 切换 event logging 和 GrowthBook payload。

### 7. Wrong vs Correct

#### Wrong: 任意版本字符串直通

```rust
settings.insert("claude_code_version_profile".into(), user_input_version);
```

这会让请求和 telemetry 进入没有抓包验证的组合状态。

#### Correct: 只能选择内置画像

```rust
let profile = profile_for_key(&user_input_version)?;
settings.insert("claude_code_version_profile".into(), profile.key.to_string());
```

随后由 `upsert_many_with_profile(&settings, Some(profile))` 在同一事务内按生效模式处理允许范围与账号软件字段。

#### Wrong: 切版本时顺手覆盖 UA 白名单

```rust
settings.insert("allowed_user_agents".into(), profile_default_user_agents);
```

这样会覆盖管理员的独立安全策略。

#### Correct: 不顺带写入 UA 白名单

```rust
settings.insert(
    "claude_code_version_profile".into(),
    profile.key.to_string(),
);
```

---


## Scenario: 按客户端 UA 选择请求画像

### 1. Scope / Trigger

- Trigger：修改请求版本选择、默认回退、配置热刷新，或同账号多版本遥测与缓存时适用。
- 客户端模式精确适配 `2.1.260`、`2.1.280`、`2.1.293`；出厂默认画像为 293。版本匹配仅依赖原始 Claude UA。请求体版本字段不参与选择，新增版本必须先补齐抓包证据和内置画像。
- 画像表示软件协议特征，账号设备身份、凭证和总容量仍由同一持久账号承载，防止两版交错请求互相覆盖或扩大容量。

### 2. Signatures

```text
GET /admin/settings -> JSON 字符串映射
PUT /admin/settings <- JSON 字符串映射
ClaudeCodeProfileSelectionMode::parse(value: &str) -> Result<Self, AppError>
ClaudeCodeProfileSelectionConfig::resolve(self, user_agent: &str) -> Option<&'static ClaudeCodeProfile>
account_for_request_profile(account: &Account, profile: Option<&'static ClaudeCodeProfile>) -> Account
GatewayService::reload_access_profile_config(&self) -> Result<(), AppError>  // async
GatewayService::reload_profile_selection_config(&self) -> Result<(), AppError>  // async
TelemetryService::get_session_expires_at(&self, account_id: i64) -> Option<DateTime<Utc>>  // async
```

配置字段的类型均为字符串：

```json
{
  "claude_code_profile_selection_mode": "client_version",
  "claude_code_version_profile": "2.1.293"
}
```

### 3. Contracts

- `claude_code_profile_selection_mode` 仅接受精确值 `client_version` 或 `account`，默认前者；不 trim、不接受空白变体。GET 补齐默认值，PUT 在任何写入前校验。无需新增环境变量。
- 客户端模式只识别以 `claude-code/` 或 `claude-cli/` 开头的原始 UA，前缀不区分大小写；取斜杠后第一个空白分隔 token，只有精确 `2.1.260`、`2.1.280`、`2.1.293` 自动匹配。
- 缺少 UA、非法 UA、Bun/axios 等辅助 UA，以及未匹配版本，均使用 `claude_code_version_profile` 指定的内置默认画像，出厂为 `2.1.293`。不得按邻近版本、请求体 `appVersion` 或其它字段推断。
- 准入策略先检查原始 UA，再于读取 body 和账号重试前冻结画像。默认回退不绕过 `allowed_user_agents`、`allowed_claude_code_versions`；准入拒绝的请求仍被拒绝。
- `account` 模式的 `resolve` 返回 `None`，沿用最终选中账号的持久 env 和旧选择规则；换号后使用新账号原有画像。客户端模式冻结的 `Some(profile)` 在 401、签名重试、换号和配置热刷新期间保持一致。
- 每次选定账号后调用 `account_for_request_profile` 生成副本，只覆盖 `version/version_base/build_time/node_version` 软件字段。旧账号 env 无法反序列化时，先使用既有 `device_profile` 归一化已知字段并保留未知字段，再覆盖软件版本；副本不得写回存储。
- 原账号用于调度、sticky、RPM/并发 admission、凭证和上游 Session 池；副本用于 headers/body、模型/beta、billing/CCH、count_tokens、bootstrap、客户端遥测。公开 `GET/HEAD /api/hello` 继续保持无状态，不选择账号。
- 启动和 mode/default/允许范围/禁止版本/允许 UA 保存后，通过 `reload_access_profile_config` 从同一次 `get_all` 读取准入与选择配置，并在 `AccessProfileConfig` 的一把 `RwLock` 中原子替换。写锁覆盖读取和替换，防止并发 reload 的旧读取覆盖新快照；policy 解析失败保留旧快照。请求在同一读锁内先准入、再冻结画像。
- 非法存量 mode 回退 `client_version`，非法存量默认 key 回退 `2.1.293`；已冻结的客户端画像不受后续 reload 影响。旧 reload 方法委托给组合刷新。
- 数据库仅补齐缺失的 mode key：SQLite 使用 `INSERT OR IGNORE`，PostgreSQL 使用 `ON CONFLICT (key) DO NOTHING`，保留显式值。只切 mode 不写账号 env；保存默认 profile 执行上方全局事务，允许范围按模式处理。出厂组合升级边界见 [Settings & Database](../backend/settings-database.md#迁移规则)。
- 客户端提交的遥测沿该次请求画像转发。账号侧的模拟遥测服务、模拟会话及其发送计数已退役。

版本相关缓存必须使用以下维度；延迟提交沿用请求阶段已经捕获的 key：

| 状态 | key 契约 |
|------|----------|
| Stateful blocks | `<account_id>:<profile_key>:<real_session_id>`，保留真实下游 Session，不改成上游池 Session |
| Hello 状态和 singleflight | `session_hello_probe:v3:<account_id>:<profile_key>:<tls_profile_id>:<sha256(upstream_session_id)>:<sha256(proxy_url)>` |
| 非流式探针 | 既有 JSON key 增加 `profile` 字段，即使两版 headers/body 相同也隔离 |

sticky、RPM、并发与上游 Session 池容量不得因 profile 增加独立配额。

### 4. Validation & Error Matrix

以下选择行为以请求通过原始 UA 准入检查为前提：

| 条件 | 期望 |
|------|------|
| `claude-code/2.1.260 (external, cli)` 或大小写变体 | 使用 260；body 声明 280 也不覆盖 |
| `claude-cli/2.1.280` | 使用 280 |
| `claude-cli/2.1.293` | 使用 293 |
| 缺少 UA，body 声明 260 | 使用配置默认画像，出厂 293 |
| Bun/axios、`2.1.294`、`2.1.2600`、`2.1.260-beta` | 使用配置默认画像，不自动适配新版本 |
| 默认画像改为内置 260，UA 未匹配 | 新请求使用 260；原有已冻结请求继续原画像 |
| PUT mode 为 `invalid`、` account ` 或非字符串 | 参数错误；校验失败不得更新 settings 或账号 env |
| PUT profile 为未知内置 key | `BadRequest`，不落库 |
| 账号模式，持久账号为 280，UA 为 260 | 继续账号 280；切回客户端模式后新请求使用 260 |
| 原始 UA 被访问策略拒绝 | 按既有准入错误返回，不因默认回退放行 |

### 5. Scenarios and Examples

**正常场景**：同一账号接收交错或并发的 260/280/293 请求，每次上游 headers、body 和 CCH 都使用对应画像；持久设备身份和账号容量共享。既有遥测容器隔离契约继续适用，本轮不扩展遥测。

**边界场景**：无 Claude 版本 UA 的 GrowthBook/event logging 请求使用配置默认画像；body 中版本字段仍按所选画像重写，不能充当选择依据。

Gateway 在读取 body 和开始账号循环前固定选择，在最终账号选出后生成副本：

```rust
let request_profile = {
    let snapshot = self.access_profile_config.read().await;
    if let Err(rejection) = snapshot.policy.check_user_agent(&ua) {
        return Ok(access_policy_error_response(&rejection));
    }
    snapshot.selection.resolve(&ua)
};
// 每次选定最终账号后，协议改写使用副本；调度和存储继续使用原账号。
let request_account = account_for_request_profile(&account, request_profile);
```

**错误用法**：用请求体 `attributes.appVersion` 选择画像，或将请求副本写回账号表；前者破坏 UA 唯一来源，后者导致交错请求污染持久身份。

**正确处理**：入口仅从原始 UA 冻结选择；所有异步发送、重试与缓存提交使用该选择对应的副本和 key，始终保留原账号供容量与存储操作使用。

### 6. Tests Required

- Resolver：前缀大小写、260/280/293 精确 token、缺失/非法/未匹配 UA、非默认回退、body 不参与选择、账号模式与非法 mode。
- Settings/迁移：缺失 key 补齐、显式 `account` 保留、非法参数写入前失败、GET 字符串默认、mode/default 热刷新；两种数据库插入语法保持兼容。
- Gateway mock：同账号交错与并发的各版本 headers/body/billing/CCH 一致，持久身份未变；401 期间 reload、签名重试、换号保持客户端画像；覆盖 count_tokens、bootstrap 和辅助遥测准入。
- Telemetry/identity：同秒运行 ID 隔离、设备身份共享、交错续期不覆盖画像、延迟结果正确归属、UA/payload 一致、单容器 TTL 清理与账号过期时间/计数聚合。
- 缓存：同账号同真实 Session 的两版 stateful 状态隔离，反序延迟提交不串版；同上游 Session 两版 Hello 各探一次；非流式探针在相同 headers/body 时仍分 key。
- 保留旧版本 fixture、CCH 和未知字段/SSE 行为回归；执行 `cargo fmt --check`、`cargo test`、`cargo test cch`，设置页变更还需 `npm run build`。

---

