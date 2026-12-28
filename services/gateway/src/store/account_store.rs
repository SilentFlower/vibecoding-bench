use std::collections::HashSet;

use chrono::{DateTime, Utc};
use serde_json::Value;
use sha2::{Digest, Sha256};
use sqlx::Row;
use sqlx::any::{AnyArguments, AnyRow};
use sqlx::{AnyPool, Arguments};

use crate::error::AppError;
use crate::model::account::{
    Account, AccountPromptPlacement, AccountStatus, AgyClientExtensions, AgyProgressPrompt,
    DEFAULT_UPSTREAM_SESSION_POOL_SIZE, DEFAULT_UPSTREAM_SESSION_REFRESH_POLICY,
    DEFAULT_UPSTREAM_SESSION_TTL_MINUTES, OAuthCredentialImport, TuiCliVersion,
    TuiSystemPromptPolicy,
};
use crate::model::credential_ownership::CredentialOwnershipChange;
use crate::service::version_profile::IdentityProfile;

#[path = "agy_credentials.rs"]
mod agy_credentials;
pub use agy_credentials::AgyCredentialState;

#[path = "credential_ownership.rs"]
mod credential_ownership;

/// 统一保存和读取 SQLite/PostgreSQL 账号配置与凭据。
pub struct AccountStore {
    pool: AnyPool,
    driver: String,
}

/// 候选账号的持久转发生效值、待切目标和修订号。
pub(crate) struct TuiBackendSnapshot {
    pub active: String,
    pub target: String,
    pub revision: i64,
    pub binding: String,
}

/// 账号 `usage_data` 原始文本快照，供跨进程 CAS 条件更新按原串比对以避免 JSON 键序差异。
pub struct UsageSnapshotRow {
    pub platform: String,
    pub raw_usage_data: String,
    pub usage_data: Value,
    pub usage_fetched_at: Option<DateTime<Utc>>,
}

/// 当前凭据对应的持久刷新状态。
#[derive(PartialEq, Eq)]
pub(crate) enum TuiOAuthRefreshState {
    Ready,
    Rejected,
    Pending,
}

fn token_sha256(token: &str) -> String {
    hex::encode(Sha256::digest(token.as_bytes()))
}

impl AccountStore {
    /// 查询当前凭据是否已被拒绝或正在等待确定刷新结果。@param account 凭据快照。@return 刷新状态。
    pub(crate) async fn tui_oauth_refresh_state(
        &self,
        account: &Account,
    ) -> Result<TuiOAuthRefreshState, AppError> {
        let row = sqlx::query(
            "SELECT rejected_access_sha256,pending FROM tui_oauth_refresh
             WHERE account_id=$1 AND refresh_sha256=$2",
        )
        .bind(account.id)
        .bind(token_sha256(&account.refresh_token))
        .fetch_optional(&self.pool)
        .await?;
        let Some(row) = row else {
            return Ok(TuiOAuthRefreshState::Ready);
        };
        if row.try_get::<i32, _>("pending")? == 1 {
            return Ok(TuiOAuthRefreshState::Pending);
        }
        let rejected: String = row.try_get("rejected_access_sha256")?;
        Ok(if rejected == token_sha256(&account.access_token) {
            TuiOAuthRefreshState::Rejected
        } else {
            TuiOAuthRefreshState::Ready
        })
    }

    /// 只为仍在使用的 AT 记下真实上游 401。@param account 被拒绝的凭据。@return 是否新记下拒绝。
    pub(crate) async fn record_tui_oauth_rejection(
        &self,
        account: &Account,
    ) -> Result<bool, AppError> {
        // PostgreSQL 中与换票提交共用账号行的锁顺序。SQLite 的写操作已串行。
        let lock = if self.driver == "sqlite" {
            ""
        } else {
            " FOR UPDATE"
        };
        let query = format!(
            "INSERT INTO tui_oauth_refresh (account_id,refresh_sha256,rejected_access_sha256,pending)
             SELECT id,$1,$2,0 FROM accounts
             WHERE id=$3 AND auth_type='oauth' AND access_token=$4 AND refresh_token=$5{lock}
             ON CONFLICT(account_id) DO UPDATE SET
                 refresh_sha256=excluded.refresh_sha256,
                 rejected_access_sha256=excluded.rejected_access_sha256,
                 pending=CASE WHEN tui_oauth_refresh.refresh_sha256=excluded.refresh_sha256
                              THEN tui_oauth_refresh.pending ELSE 0 END
             WHERE tui_oauth_refresh.refresh_sha256<>excluded.refresh_sha256
                OR tui_oauth_refresh.rejected_access_sha256<>excluded.rejected_access_sha256"
        );
        Ok(sqlx::query(&query)
            .bind(token_sha256(&account.refresh_token))
            .bind(token_sha256(&account.access_token))
            .bind(account.id)
            .bind(&account.access_token)
            .bind(&account.refresh_token)
            .execute(&self.pool)
            .await?
            .rows_affected()
            == 1)
    }

    /// 在刷新发往上游之前独占当前 RT。@param account 当前凭据。@return 是否取得发送权。
    pub(crate) async fn begin_tui_oauth_refresh(
        &self,
        account: &Account,
    ) -> Result<bool, AppError> {
        let lock = if self.driver == "sqlite" {
            ""
        } else {
            " FOR UPDATE"
        };
        let query = format!(
            "INSERT INTO tui_oauth_refresh (account_id,refresh_sha256,rejected_access_sha256,pending)
             SELECT id,$1,'',1 FROM accounts
             WHERE id=$2 AND auth_type='oauth' AND access_token=$3 AND refresh_token=$4{lock}
             ON CONFLICT(account_id) DO UPDATE SET
                 refresh_sha256=excluded.refresh_sha256,
                 rejected_access_sha256=CASE WHEN tui_oauth_refresh.refresh_sha256=excluded.refresh_sha256
                     THEN tui_oauth_refresh.rejected_access_sha256 ELSE '' END,
                 pending=1
             WHERE tui_oauth_refresh.refresh_sha256<>excluded.refresh_sha256 OR tui_oauth_refresh.pending=0"
        );
        Ok(sqlx::query(&query)
            .bind(token_sha256(&account.refresh_token))
            .bind(account.id)
            .bind(&account.access_token)
            .bind(&account.refresh_token)
            .execute(&self.pool)
            .await?
            .rows_affected()
            == 1)
    }

    /// 确定刷新失败后释放 RT 发送权，保留旧 AT 的拒绝。@param account 尝试的凭据。@return 写入结果。
    pub(crate) async fn finish_tui_oauth_refresh_failure(
        &self,
        account: &Account,
    ) -> Result<(), AppError> {
        sqlx::query(
            "UPDATE tui_oauth_refresh SET pending=0 WHERE account_id=$1 AND refresh_sha256=$2",
        )
        .bind(account.id)
        .bind(token_sha256(&account.refresh_token))
        .execute(&self.pool)
        .await?;
        Ok(())
    }

    /// 批量读取当前 RT 处于待确认刷新（`pending=1`）的 OAuth 账号集合，供列表与调度摘要复用。
    /// @return 处于待确认刷新状态的账号 ID 集合。
    pub(crate) async fn pending_tui_oauth_refresh_ids(&self) -> Result<HashSet<i64>, AppError> {
        let rows = sqlx::query(
            "SELECT a.id, a.refresh_token, r.refresh_sha256
             FROM accounts a
             JOIN tui_oauth_refresh r ON r.account_id = a.id
             WHERE r.pending = 1 AND a.auth_type = 'oauth'",
        )
        .fetch_all(&self.pool)
        .await?;
        let mut ids = HashSet::new();
        for row in rows {
            let id: i64 = row.try_get("id")?;
            let refresh_token: String = row.try_get("refresh_token")?;
            let refresh_sha256: String = row.try_get("refresh_sha256")?;
            if token_sha256(&refresh_token) == refresh_sha256 {
                ids.insert(id);
            }
        }
        Ok(ids)
    }

    /// 同一次读取返回生效值和切换意向。@param id 账号。@return 持久快照。
    pub(crate) async fn tui_backend(&self, id: i64) -> Result<TuiBackendSnapshot, AppError> {
        let row = sqlx::query(
            "SELECT a.request_backend, COALESCE(i.target,'') AS target, COALESCE(i.binding,'') AS binding,
                    COALESCE(i.revision,0) AS revision
             FROM accounts a LEFT JOIN tui_backend_intents i ON i.account_id=a.id WHERE a.id=$1",
        )
        .bind(id)
        .fetch_one(&self.pool)
        .await?;
        Ok(TuiBackendSnapshot {
            active: row.try_get("request_backend")?,
            target: row.try_get("target")?,
            revision: row.try_get("revision")?,
            binding: row.try_get("binding")?,
        })
    }

    /// 同事务修改生效值和意向，拒绝覆盖较新修订。
    /// @param id 账号。@param before 原快照。@param active 生效值。@param target 待切目标。
    /// @param binding 排空所对应的环境绑定。@return 新快照。
    pub(crate) async fn update_tui_backend(
        &self,
        id: i64,
        before: &TuiBackendSnapshot,
        active: &str,
        target: &str,
        binding: &str,
    ) -> Result<TuiBackendSnapshot, AppError> {
        let mut tx = self.pool.begin().await?;
        sqlx::query("INSERT INTO tui_backend_intents (account_id,target,binding,revision) VALUES ($1,'','',0)
            ON CONFLICT(account_id) DO NOTHING")
            .bind(id).execute(&mut *tx).await?;
        let changed = sqlx::query(
            "UPDATE tui_backend_intents SET target=$1, binding=$2, revision=revision+1
            WHERE account_id=$3 AND revision=$4",
        )
        .bind(target)
        .bind(binding)
        .bind(id)
        .bind(before.revision)
        .execute(&mut *tx)
        .await?;
        if changed.rows_affected() != 1 {
            return Err(AppError::SchedulingConflict);
        }
        // 账号状态可在预检查后变化。与修订在同一事务核对新进入 V2 的资格。
        let enabling_v2 = before.active != "tui_v2" && (active == "tui_v2" || target == "tui_v2");
        let updated = sqlx::query(
            "UPDATE accounts SET request_backend=$1 WHERE id=$2 AND request_backend=$3
             AND (NOT $4 OR status='active')",
        )
        .bind(active)
        .bind(id)
        .bind(&before.active)
        .bind(enabling_v2)
        .execute(&mut *tx)
        .await?;
        if updated.rows_affected() != 1 {
            return Err(AppError::SchedulingConflict);
        }
        tx.commit().await?;
        Ok(TuiBackendSnapshot {
            active: active.into(),
            target: target.into(),
            binding: binding.into(),
            revision: before.revision + 1,
        })
    }

    /// 按平台统计账号状态。@param platform 平台或 all。@return 状态计数。
    pub async fn platform_counts(&self, platform: &str) -> Result<Value, AppError> {
        let rows = sqlx::query("SELECT status,COUNT(*) AS count FROM accounts WHERE $1='all' OR platform=$1 GROUP BY status")
            .bind(platform).fetch_all(&self.pool).await?;
        let mut counts = serde_json::json!({"total":0,"active":0,"error":0,"disabled":0});
        for row in rows {
            let status: String = row.try_get("status")?;
            let count: i64 = row.try_get("count")?;
            counts["total"] = Value::from(counts["total"].as_i64().unwrap_or(0) + count);
            counts[status] = Value::from(count);
        }
        Ok(counts)
    }
    /// 仅同步代理列，保留期间变化的凭据、限额和状态。
    /// @param id 账号。@param expected 原连接。@param replacement 新连接。@return CAS是否成功。
    pub async fn replace_proxy_connection(
        &self,
        id: i64,
        expected: &str,
        replacement: &str,
    ) -> Result<bool, AppError> {
        let sql = format!(
            "UPDATE accounts SET proxy_url=$1,updated_at={} WHERE id=$2 AND proxy_url=$3",
            self.now_expr()
        );
        let result = sqlx::query(&sql)
            .bind(replacement)
            .bind(id)
            .bind(expected)
            .execute(&self.pool)
            .await
            .map_err(|_| AppError::ServiceUnavailable("关联代理配置暂不可更新".into()))?;
        Ok(result.rows_affected() == 1)
    }
    /// 创建与目标数据库驱动匹配的账号存储。
    /// @param pool 数据库连接池。
    /// @param driver sqlite 或 postgres。
    /// @return 账号存储实例。
    pub fn new(pool: AnyPool, driver: String) -> Self {
        Self { pool, driver }
    }

    fn now_expr(&self) -> &str {
        if self.driver == "sqlite" {
            "strftime('%Y-%m-%dT%H:%M:%SZ','now')"
        } else {
            "NOW()"
        }
    }

    fn is_pg(&self) -> bool {
        self.driver == "postgres"
    }

    fn fmt_time(&self, t: DateTime<Utc>) -> String {
        t.format("%Y-%m-%dT%H:%M:%SZ").to_string()
    }

    /// 为 PostgreSQL 显式转换文本时间参数，SQLite 保留原占位符。
    fn ts(&self, n: u32) -> String {
        if self.is_pg() {
            // SQLx Any 将无类型 NULL 编成 i32，先转 TEXT 让 NULL 与实际时间字符串共用转换。
            format!("${}::TEXT::TIMESTAMPTZ", n)
        } else {
            format!("${}", n)
        }
    }

    /// 按可空参数的实际编码类型划分PG预编译缓存，原始绑定值保持不变。
    /// @param query 已参数化的SQL。
    /// @param present 各可空参数是否具有实际值，顺序与调用点固定。
    /// @return PG附加有限布尔缓存键，SQLite返回原SQL。
    fn nullable_query(&self, mut query: String, present: &[bool]) -> String {
        if self.is_pg() {
            // SQLx Any把NULL编码为i32，PG缓存仅以SQL为键；同一缓存项必须保持参数类型。
            query.push_str(" /* any-null:");
            for value in present {
                query.push(if *value { '1' } else { '0' });
            }
            query.push_str(" */");
        }
        query
    }

    /// 固定账号创建和全量更新中的六个可空参数。@param query 参数化SQL。@param account 待写账号。@return 类型稳定的缓存SQL。
    fn account_query(&self, query: String, account: &Account) -> String {
        self.nullable_query(
            query,
            &[
                account.expires_at.is_some(),
                account.oauth_refreshed_at.is_some(),
                account.account_uuid.is_some(),
                account.organization_uuid.is_some(),
                account.subscription_type.is_some(),
                account.rate_limit_tier.is_some(),
            ],
        )
    }

    /// SQLx Any 不直接支持 JSONB，写入 PostgreSQL 原生 JSON 列时需要显式转换。
    fn json(&self, n: u32) -> String {
        if self.is_pg() {
            format!("${n}::JSONB")
        } else {
            format!("${n}")
        }
    }

    /// 兼容 SQLite 的 RFC3339 和 PostgreSQL 文本化后的带时区时间。
    fn parse_stored_time(value: &str) -> Option<DateTime<Utc>> {
        DateTime::parse_from_rfc3339(value)
            .or_else(|_| DateTime::parse_from_str(value, "%Y-%m-%d %H:%M:%S%.f%#z"))
            .ok()
            .map(|time| time.with_timezone(&Utc))
    }

    fn parse_time(row: &AnyRow, col: &str) -> DateTime<Utc> {
        row.try_get::<String, _>(col)
            .ok()
            .and_then(|value| Self::parse_stored_time(&value))
            .unwrap_or_default()
    }

    fn parse_optional_time(row: &AnyRow, col: &str) -> Option<DateTime<Utc>> {
        row.try_get::<Option<String>, _>(col)
            .ok()
            .flatten()
            .and_then(|value| Self::parse_stored_time(&value))
    }

    fn parse_json(row: &AnyRow, col: &str) -> Value {
        if let Ok(s) = row.try_get::<String, _>(col) {
            serde_json::from_str(&s).unwrap_or_else(|_| Value::Object(Default::default()))
        } else {
            Value::Object(Default::default())
        }
    }

    fn row_to_account(row: &AnyRow) -> Account {
        Account {
            platform: row
                .try_get::<String, _>("platform")
                .unwrap_or_else(|_| "claude_code".into()),
            agy_system_prompt_homoglyph_enabled: row
                .try_get::<i32, _>("agy_system_prompt_homoglyph_enabled")
                .unwrap_or(0)
                != 0,
            agy_system_prompt_as_user_reminder: row
                .try_get::<i32, _>("agy_system_prompt_as_user_reminder")
                .unwrap_or(0)
                != 0,
            agy_v2_preserve_client_context: row
                .try_get::<i32, _>("agy_v2_preserve_client_context")
                .unwrap_or(0)
                != 0,
            agy_client_extensions: AgyClientExtensions {
                model_identity: row
                    .try_get::<i32, _>("agy_keep_model_identity")
                    .unwrap_or(0)
                    != 0,
                git_attribution: row
                    .try_get::<i32, _>("agy_keep_git_attribution")
                    .unwrap_or(0)
                    != 0,
                token_budget: row.try_get::<i32, _>("agy_keep_token_budget").unwrap_or(0) != 0,
                builtin_claude_skills: row
                    .try_get::<i32, _>("agy_keep_builtin_claude_skills")
                    .unwrap_or(0)
                    != 0,
            },
            agy_progress_prompt: row
                .try_get::<String, _>("agy_progress_prompt")
                .ok()
                .and_then(|value| AgyProgressPrompt::parse(&value))
                .unwrap_or_default(),
            agy_subagent_prompt: row
                .try_get::<String, _>("agy_subagent_prompt")
                .ok()
                .and_then(|value| AccountPromptPlacement::parse(&value))
                .unwrap_or_default(),
            agy_auto_compact_override: row
                .try_get::<String, _>("agy_auto_compact_override")
                .unwrap_or_default(),
            claude_subagent_prompt: row
                .try_get::<String, _>("claude_subagent_prompt")
                .ok()
                .and_then(|value| AccountPromptPlacement::parse(&value))
                .unwrap_or_default(),
            ignore_client_system_prompt: row
                .try_get::<i32, _>("ignore_client_system_prompt")
                .unwrap_or(0)
                != 0,
            native_system_prompt_as_user_reminder: row
                .try_get::<i32, _>("native_system_prompt_as_user_reminder")
                .unwrap_or(0)
                != 0,
            tui_cli_version: crate::model::account::TuiCliVersion::from_columns(
                row.try_get::<String, _>("tui_cli_version").ok().as_deref(),
                row.try_get::<String, _>("tui_cli_version_override")
                    .ok()
                    .filter(|value| !value.is_empty())
                    .as_deref(),
            ),
            tui_system_prompt_policy: row
                .try_get::<String, _>("tui_system_prompt_policy")
                .ok()
                .and_then(|value| TuiSystemPromptPolicy::parse(&value))
                .unwrap_or_default(),
            agy_gif_frames_enabled: row.try_get::<i32, _>("agy_gif_frames_enabled").unwrap_or(0)
                != 0,
            agy_disable_safety_filtering: row.try_get::<i32, _>("agy_disable_safety_filtering").unwrap_or(0)
                != 0,
            id: row.try_get::<i64, _>("id").unwrap_or_default(),
            name: row.try_get::<String, _>("name").unwrap_or_default(),
            email: row.try_get::<String, _>("email").unwrap_or_default(),
            status: row
                .try_get::<String, _>("status")
                .unwrap_or_else(|_| "active".into())
                .into(),
            auth_type: row
                .try_get::<String, _>("auth_type")
                .unwrap_or_else(|_| "setup_token".into())
                .into(),
            setup_token: row.try_get::<String, _>("token").unwrap_or_default(),
            access_token: row.try_get::<String, _>("access_token").unwrap_or_default(),
            refresh_token: row
                .try_get::<String, _>("refresh_token")
                .unwrap_or_default(),
            expires_at: Self::parse_optional_time(row, "oauth_expires_at"),
            oauth_refreshed_at: Self::parse_optional_time(row, "oauth_refreshed_at"),
            auth_error: row.try_get::<String, _>("auth_error").unwrap_or_default(),
            proxy_url: row.try_get::<String, _>("proxy_url").unwrap_or_default(),
            device_id: row.try_get::<String, _>("device_id").unwrap_or_default(),
            canonical_env: Self::parse_json(row, "canonical_env"),
            canonical_prompt: Self::parse_json(row, "canonical_prompt_env"),
            canonical_process: Self::parse_json(row, "canonical_process"),
            request_backend: row
                .try_get::<String, _>("request_backend")
                .unwrap_or_else(|_| "legacy".into()),
            account_uuid: row
                .try_get::<Option<String>, _>("account_uuid")
                .unwrap_or(None),
            organization_uuid: row
                .try_get::<Option<String>, _>("organization_uuid")
                .unwrap_or(None),
            subscription_type: row
                .try_get::<Option<String>, _>("subscription_type")
                .unwrap_or(None),
            rate_limit_tier: row
                .try_get::<Option<String>, _>("rate_limit_tier")
                .unwrap_or(None),
            concurrency: row.try_get::<i32, _>("concurrency").unwrap_or(3),
            priority: row.try_get::<i32, _>("priority").unwrap_or(50),
            rpm_limit: row.try_get::<i32, _>("rpm_limit").unwrap_or(0),
            five_hour_usage_limit_percent: row
                .try_get::<i32, _>("five_hour_usage_limit_percent")
                .unwrap_or(0),
            seven_day_usage_limit_percent: row
                .try_get::<i32, _>("seven_day_usage_limit_percent")
                .unwrap_or(0),
            rate_limited_at: Self::parse_optional_time(row, "rate_limited_at"),
            rate_limit_reset_at: Self::parse_optional_time(row, "rate_limit_reset_at"),
            disable_reason: row
                .try_get::<String, _>("disable_reason")
                .unwrap_or_default(),
            auto_poll_usage: row.try_get::<i32, _>("auto_poll_usage").unwrap_or(0) != 0,
            allow_fast_mode: row.try_get::<i32, _>("allow_fast_mode").unwrap_or(0) != 0,
            upstream_session_pool_enabled: row
                .try_get::<i32, _>("upstream_session_pool_enabled")
                .unwrap_or(0)
                != 0,
            upstream_session_pool_size: row
                .try_get::<i32, _>("upstream_session_pool_size")
                .unwrap_or(DEFAULT_UPSTREAM_SESSION_POOL_SIZE),
            upstream_session_ttl_minutes: row
                .try_get::<i32, _>("upstream_session_ttl_minutes")
                .unwrap_or(DEFAULT_UPSTREAM_SESSION_TTL_MINUTES),
            upstream_session_refresh_policy: row
                .try_get::<String, _>("upstream_session_refresh_policy")
                .unwrap_or_else(|_| DEFAULT_UPSTREAM_SESSION_REFRESH_POLICY.into()),
            usage_data: Self::parse_json(row, "usage_data"),
            usage_fetched_at: Self::parse_optional_time(row, "usage_fetched_at"),
            created_at: Self::parse_time(row, "created_at"),
            updated_at: Self::parse_time(row, "updated_at"),
        }
    }

    /// 创建账号并等待写入完成，使后续独立连接可以立即解析凭据。
    /// @param a 待创建账号；成功后回填 ID 和数据库时间。
    /// @return 持久化结果；失败不报告创建成功。
    pub async fn create(&self, a: &mut Account) -> Result<(), AppError> {
        self.create_with_ownership(a, None).await
    }

    /// 同事务创建账号及初始交接状态，避免半创建账号提前刷新。
    /// @param a 已校验账号。@param ownership 初始归属。@return 创建并提交的结果。
    pub(crate) async fn create_with_ownership(
        &self,
        a: &mut Account,
        ownership: Option<CredentialOwnershipChange>,
    ) -> Result<(), AppError> {
        let count: i64 = sqlx::query_scalar(
            "SELECT COUNT(*) as cnt FROM accounts WHERE email=$1 AND platform=$2",
        )
        .bind(&a.email)
        .bind(&a.platform)
        .fetch_one(&self.pool)
        .await
        .unwrap_or(0);

        if count > 0 {
            return Err(AppError::BadRequest(format!(
                "email {} already exists",
                a.email
            )));
        }

        let env_str = serde_json::to_string(&a.canonical_env).unwrap_or_else(|_| "{}".into());
        let prompt_str = serde_json::to_string(&a.canonical_prompt).unwrap_or_else(|_| "{}".into());
        let process_str =
            serde_json::to_string(&a.canonical_process).unwrap_or_else(|_| "{}".into());
        let expires_at = a.expires_at.map(|t| self.fmt_time(t));
        let oauth_refreshed_at = a.oauth_refreshed_at.map(|t| self.fmt_time(t));

        let auto_poll_usage_int: i32 = if a.auto_poll_usage { 1 } else { 0 };
        let allow_fast_mode_int: i32 = if a.allow_fast_mode { 1 } else { 0 };
        let upstream_session_pool_enabled_int: i32 = if a.upstream_session_pool_enabled {
            1
        } else {
            0
        };
        let q = format!(
            r#"INSERT INTO accounts (name, email, status, token, proxy_url,
                auth_type, access_token, refresh_token, oauth_expires_at, oauth_refreshed_at, auth_error,
                device_id, canonical_env, canonical_prompt_env, canonical_process,
                account_uuid, organization_uuid, subscription_type,
                concurrency, priority, rpm_limit, auto_poll_usage,
                allow_fast_mode, upstream_session_pool_enabled, upstream_session_pool_size, upstream_session_ttl_minutes,
                upstream_session_refresh_policy, five_hour_usage_limit_percent, seven_day_usage_limit_percent, rate_limit_tier, request_backend, platform, agy_system_prompt_homoglyph_enabled, agy_gif_frames_enabled, agy_disable_safety_filtering, agy_system_prompt_as_user_reminder, ignore_client_system_prompt, tui_cli_version, native_system_prompt_as_user_reminder, agy_progress_prompt, claude_subagent_prompt, agy_auto_compact_override, agy_subagent_prompt, agy_v2_preserve_client_context, agy_keep_model_identity, agy_keep_git_attribution, agy_keep_token_budget, agy_keep_builtin_claude_skills, tui_cli_version_override)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,{},{},{},$12,{},{},{},$16,$17,$18,$19,$20,$21,$22,$23,$24,$25,$26,$27,$28,$29,$30,$31,$32,$33,$34,$35,$36,$37,$38,$39,$40,$41,$42,$43,$44,$45,$46,$47,$48,NULLIF($49,''))
            RETURNING id, CAST(created_at AS TEXT) AS created_at, CAST(updated_at AS TEXT) AS updated_at"#,
            self.ts(9),
            self.ts(10),
            "$11",
            self.json(13),
            self.json(14),
            self.json(15)
        );
        let q = self.account_query(q, a);
        // SQLite WAL 下只取 RETURNING 首行会在语句完成前返回，必须消费到结束才确认提交。
        let mut transaction = self.pool.begin().await?;
        let rows: Vec<AnyRow> = sqlx::query(&q)
            .bind(&a.name)
            .bind(&a.email)
            .bind(a.status.to_string())
            .bind(&a.setup_token)
            .bind(&a.proxy_url)
            .bind(a.auth_type.to_string())
            .bind(&a.access_token)
            .bind(&a.refresh_token)
            .bind(expires_at)
            .bind(oauth_refreshed_at)
            .bind(&a.auth_error)
            .bind(&a.device_id)
            .bind(&env_str)
            .bind(&prompt_str)
            .bind(&process_str)
            .bind(&a.account_uuid)
            .bind(&a.organization_uuid)
            .bind(&a.subscription_type)
            .bind(a.concurrency)
            .bind(a.priority)
            .bind(a.rpm_limit)
            .bind(auto_poll_usage_int)
            .bind(allow_fast_mode_int)
            .bind(upstream_session_pool_enabled_int)
            .bind(a.upstream_session_pool_size)
            .bind(a.upstream_session_ttl_minutes)
            .bind(&a.upstream_session_refresh_policy)
            .bind(a.five_hour_usage_limit_percent)
            .bind(a.seven_day_usage_limit_percent)
            .bind(&a.rate_limit_tier)
            .bind(&a.request_backend)
            .bind(&a.platform)
            .bind(i32::from(a.agy_system_prompt_homoglyph_enabled))
            .bind(i32::from(a.agy_gif_frames_enabled))
            .bind(i32::from(a.agy_disable_safety_filtering))
            .bind(i32::from(a.agy_system_prompt_as_user_reminder))
            .bind(i32::from(a.ignore_client_system_prompt))
            .bind(a.tui_cli_version.legacy_column())
            .bind(i32::from(a.native_system_prompt_as_user_reminder))
            .bind(a.agy_progress_prompt.as_str())
            .bind(a.claude_subagent_prompt.as_str())
            .bind(a.agy_auto_compact_override.as_str())
            .bind(a.agy_subagent_prompt.as_str())
            .bind(i32::from(a.agy_v2_preserve_client_context))
            .bind(i32::from(a.agy_client_extensions.model_identity))
            .bind(i32::from(a.agy_client_extensions.git_attribution))
            .bind(i32::from(a.agy_client_extensions.token_budget))
            .bind(i32::from(a.agy_client_extensions.builtin_claude_skills))
            .bind(a.tui_cli_version.override_column())
            .fetch_all(&mut *transaction)
            .await?;
        let row = rows.first().ok_or(AppError::NotFound)?;

        a.id = row.try_get::<i64, _>("id").unwrap_or_default();
        a.created_at = Self::parse_time(row, "created_at");
        a.updated_at = Self::parse_time(row, "updated_at");
        if a.is_antigravity() {
            a.usage_fetched_at = Some(Utc::now());
            // 两种数据库的能力观测时间均为TEXT，沿用原始UTC文本写入。
            sqlx::query("UPDATE accounts SET usage_data=$1,usage_fetched_at=$2 WHERE id=$3")
                .bind(a.usage_data.to_string())
                .bind(self.fmt_time(a.usage_fetched_at.unwrap()))
                .bind(a.id)
                .execute(&mut *transaction)
                .await?;
            sqlx::query("INSERT INTO account_credential_states(account_id,generation,phase,updated_at_ms) VALUES($1,1,'ready',$2)")
                .bind(a.id).bind(Utc::now().timestamp_millis()).execute(&mut *transaction).await?;
        }
        if let Some(mut change) = ownership {
            change.next.account_id = a.id;
            change.receipt.account_id = a.id;
            credential_ownership::apply_ownership_change(&mut transaction, &change).await?;
        }
        transaction.commit().await?;
        Ok(())
    }

    /// 保存账号的可编辑配置并保留独立更新的用量与进程指标。
    /// @param a 已校验的完整账号配置。
    /// @return 数据库写入结果。
    pub async fn update(&self, a: &Account) -> Result<(), AppError> {
        self.update_with_system_prompt(a, &[]).await
    }

    /// 同次保存配置和显式提交的提示词设置。@param a 已校验的完整配置。
    /// @param prompt_fields 本次显式提交的提示词列。@return 数据库写入结果。
    pub async fn update_with_system_prompt(
        &self,
        a: &Account,
        prompt_fields: &[&str],
    ) -> Result<(), AppError> {
        let expires_at = a.expires_at.map(|t| self.fmt_time(t));
        let oauth_refreshed_at = a.oauth_refreshed_at.map(|t| self.fmt_time(t));
        let auto_poll_usage_int: i32 = if a.auto_poll_usage { 1 } else { 0 };
        let allow_fast_mode_int: i32 = if a.allow_fast_mode { 1 } else { 0 };
        let upstream_session_pool_enabled_int: i32 = if a.upstream_session_pool_enabled {
            1
        } else {
            0
        };
        let q = format!(
            r#"UPDATE accounts SET name=$1, email=$2, status=$3, token=$4,
                auth_type=$5, access_token=$6, refresh_token=$7, oauth_expires_at={}, oauth_refreshed_at={},
                auth_error=$10, proxy_url=$11,
                account_uuid=$12, organization_uuid=$13, subscription_type=$14,
                concurrency=$15, priority=$16, rpm_limit=$17, auto_poll_usage=$18,
                allow_fast_mode=$19, upstream_session_pool_enabled=$20,
                upstream_session_pool_size=$21, upstream_session_ttl_minutes=$22,
                upstream_session_refresh_policy=$23, five_hour_usage_limit_percent=$24,
                seven_day_usage_limit_percent=$25, rate_limit_tier=$26, request_backend=$27, agy_system_prompt_homoglyph_enabled=$29, agy_gif_frames_enabled=$30, agy_disable_safety_filtering=$31, agy_system_prompt_as_user_reminder=$32,
                tui_system_prompt_policy=COALESCE(NULLIF($33,''),tui_system_prompt_policy),
                ignore_client_system_prompt=COALESCE(NULLIF($34,-1),ignore_client_system_prompt),
                tui_cli_version=COALESCE(NULLIF($35,''),tui_cli_version),
                tui_cli_version_override=CASE WHEN $35='' THEN tui_cli_version_override ELSE NULLIF($38,'') END,
                native_system_prompt_as_user_reminder=COALESCE(NULLIF($36,-1),native_system_prompt_as_user_reminder),
                claude_subagent_prompt=COALESCE(NULLIF($37,''),claude_subagent_prompt), updated_at={}
            WHERE id=$28"#,
            self.ts(8),
            self.ts(9),
            self.now_expr()
        );
        let q = self.account_query(q, a);
        let normalize_v354 = prompt_fields.contains(&"tui_cli_version")
            && a.tui_cli_version == TuiCliVersion::V354;
        let update = sqlx::query(&q)
            .bind(&a.name)
            .bind(&a.email)
            .bind(a.status.to_string())
            .bind(&a.setup_token)
            .bind(a.auth_type.to_string())
            .bind(&a.access_token)
            .bind(&a.refresh_token)
            .bind(expires_at)
            .bind(oauth_refreshed_at)
            .bind(&a.auth_error)
            .bind(&a.proxy_url)
            .bind(&a.account_uuid)
            .bind(&a.organization_uuid)
            .bind(&a.subscription_type)
            .bind(a.concurrency)
            .bind(a.priority)
            .bind(a.rpm_limit)
            .bind(auto_poll_usage_int)
            .bind(allow_fast_mode_int)
            .bind(upstream_session_pool_enabled_int)
            .bind(a.upstream_session_pool_size)
            .bind(a.upstream_session_ttl_minutes)
            .bind(&a.upstream_session_refresh_policy)
            .bind(a.five_hour_usage_limit_percent)
            .bind(a.seven_day_usage_limit_percent)
            .bind(&a.rate_limit_tier)
            .bind(&a.request_backend)
            .bind(a.id)
            .bind(i32::from(a.agy_system_prompt_homoglyph_enabled))
            .bind(i32::from(a.agy_gif_frames_enabled))
            .bind(i32::from(a.agy_disable_safety_filtering))
            .bind(i32::from(a.agy_system_prompt_as_user_reminder))
            .bind(
                prompt_fields
                    .contains(&"tui_system_prompt_policy")
                    .then(|| a.tui_system_prompt_policy.as_str())
                    .unwrap_or_default(),
            )
            .bind(
                prompt_fields
                    .contains(&"ignore_client_system_prompt")
                    .then(|| i32::from(a.ignore_client_system_prompt))
                    .unwrap_or(-1),
            )
            .bind(
                prompt_fields
                    .contains(&"tui_cli_version")
                    .then(|| a.tui_cli_version.legacy_column())
                    .unwrap_or_default(),
            )
            .bind(
                prompt_fields
                    .contains(&"native_system_prompt_as_user_reminder")
                    .then(|| i32::from(a.native_system_prompt_as_user_reminder))
                    .unwrap_or(-1),
            )
            .bind(
                prompt_fields
                    .contains(&"claude_subagent_prompt")
                    .then(|| a.claude_subagent_prompt.as_str())
                    .unwrap_or_default(),
            )
            .bind(
                prompt_fields
                    .contains(&"tui_cli_version")
                    .then(|| a.tui_cli_version.override_column())
                    .unwrap_or_default(),
            );
        if normalize_v354 {
            // 同事务内先清旧双写行 ('2.1.321', '2.1.354') 的覆盖列，避免主更新把基础列改回 '2.1.293' 时误触发旧网关清理触发器。
            let mut tx = self.pool.begin().await?;
            sqlx::query(
                "UPDATE accounts SET tui_cli_version_override=NULL WHERE id=$1 AND tui_cli_version='2.1.321' AND tui_cli_version_override='2.1.354'",
            )
            .bind(a.id)
            .execute(&mut *tx)
            .await?;
            update.execute(&mut *tx).await?;
            tx.commit().await?;
            return Ok(());
        }
        update.execute(&self.pool).await?;
        Ok(())
    }

    /// 仅写入白名单内明确提交的普通配置，避免旧快照覆盖并行变化的凭据和状态。
    /// @param account 已校验的配置快照。
    /// @param fields 本次需要更新的字段名，未知或受保护字段会被拒绝。
    /// @return 数据库写入结果；空字段列表不执行写入。
    pub async fn update_options(&self, account: &Account, fields: &[&str]) -> Result<(), AppError> {
        let mut args = AnyArguments::default();
        let mut assignments = Vec::new();
        for field in fields {
            if *field == "tui_cli_version" {
                // 原子双写基础列与覆盖列，保障回滚旧网关兼容性并在切回 293/321 时立即清空覆盖值。
                let base_index = assignments.len() + 1;
                args.add(account.tui_cli_version.legacy_column());
                assignments.push(format!("tui_cli_version=${base_index}"));
                let override_index = assignments.len() + 1;
                args.add(account.tui_cli_version.override_column());
                assignments.push(format!(
                    "tui_cli_version_override=NULLIF(${override_index},'')"
                ));
                continue;
            }
            let text = match *field {
                "name" => Some(Some(account.name.clone())),
                "agy_progress_prompt" => Some(Some(account.agy_progress_prompt.as_str().into())),
                "agy_subagent_prompt" => Some(Some(account.agy_subagent_prompt.as_str().into())),
                "agy_auto_compact_override" => {
                    Some(Some(account.agy_auto_compact_override.clone()))
                }
                "claude_subagent_prompt" => {
                    Some(Some(account.claude_subagent_prompt.as_str().into()))
                }
                "proxy_url" => Some(Some(account.proxy_url.clone())),
                "request_backend" => Some(Some(account.request_backend.clone())),
                "tui_system_prompt_policy" => {
                    Some(Some(account.tui_system_prompt_policy.as_str().into()))
                }
                "subscription_type" => Some(account.subscription_type.clone()),
                "rate_limit_tier" => Some(account.rate_limit_tier.clone()),
                "upstream_session_refresh_policy" => {
                    Some(Some(account.upstream_session_refresh_policy.clone()))
                }
                _ => None,
            };
            let index = assignments.len() + 1;
            if let Some(value) = text {
                // 固定绑定文本类型，避免 Any 的 NULL 在预编译缓存中先被记成整数类型。
                args.add(value.unwrap_or_default());
                let expression = if matches!(*field, "subscription_type" | "rate_limit_tier") {
                    format!("NULLIF(${index},'')")
                } else {
                    format!("${index}")
                };
                assignments.push(format!("{field}={expression}"));
                continue;
            }
            let value = match *field {
                "concurrency" => account.concurrency,
                "priority" => account.priority,
                "rpm_limit" => account.rpm_limit,
                "agy_system_prompt_homoglyph_enabled" => {
                    i32::from(account.agy_system_prompt_homoglyph_enabled)
                }
                "agy_system_prompt_as_user_reminder" => {
                    i32::from(account.agy_system_prompt_as_user_reminder)
                }
                "agy_v2_preserve_client_context" => {
                    i32::from(account.agy_v2_preserve_client_context)
                }
                "agy_keep_model_identity" => {
                    i32::from(account.agy_client_extensions.model_identity)
                }
                "agy_keep_git_attribution" => {
                    i32::from(account.agy_client_extensions.git_attribution)
                }
                "agy_keep_token_budget" => i32::from(account.agy_client_extensions.token_budget),
                "agy_keep_builtin_claude_skills" => {
                    i32::from(account.agy_client_extensions.builtin_claude_skills)
                }
                "ignore_client_system_prompt" => i32::from(account.ignore_client_system_prompt),
                "native_system_prompt_as_user_reminder" => {
                    i32::from(account.native_system_prompt_as_user_reminder)
                }
                "agy_gif_frames_enabled" => i32::from(account.agy_gif_frames_enabled),
                "agy_disable_safety_filtering" => i32::from(account.agy_disable_safety_filtering),
                "auto_poll_usage" => i32::from(account.auto_poll_usage),
                "allow_fast_mode" => i32::from(account.allow_fast_mode),
                "upstream_session_pool_enabled" => i32::from(account.upstream_session_pool_enabled),
                "upstream_session_pool_size" => account.upstream_session_pool_size,
                "upstream_session_ttl_minutes" => account.upstream_session_ttl_minutes,
                "five_hour_usage_limit_percent" => account.five_hour_usage_limit_percent,
                "seven_day_usage_limit_percent" => account.seven_day_usage_limit_percent,
                _ => return Err(AppError::BadRequest("字段不支持运行中更新".into())),
            };
            args.add(value);
            assignments.push(format!("{field}=${index}"));
        }
        if assignments.is_empty() {
            return Ok(());
        }
        args.add(account.id);
        let query = format!(
            "UPDATE accounts SET {}, updated_at={} WHERE id=${}",
            assignments.join(", "),
            self.now_expr(),
            assignments.len() + 1
        );
        if fields.contains(&"tui_cli_version") && account.tui_cli_version == TuiCliVersion::V354 {
            // 同事务内先清旧双写行 ('2.1.321', '2.1.354') 的覆盖列，避免主更新触发旧网关清理触发器。
            let mut tx = self.pool.begin().await?;
            sqlx::query(
                "UPDATE accounts SET tui_cli_version_override=NULL WHERE id=$1 AND tui_cli_version='2.1.321' AND tui_cli_version_override='2.1.354'",
            )
            .bind(account.id)
            .execute(&mut *tx)
            .await?;
            sqlx::query_with(&query, args).execute(&mut *tx).await?;
            tx.commit().await?;
            return Ok(());
        }
        sqlx::query_with(&query, args).execute(&self.pool).await?;
        Ok(())
    }

    /// 只更新账号的两个用量控制线，避免状态快捷操作覆盖其它配置或凭据。
    /// @param account 已通过值域校验的账号控制线快照。
    /// @return 数据库写入结果。
    pub async fn update_usage_limits(&self, account: &Account) -> Result<(), AppError> {
        let query = format!(
            "UPDATE accounts SET five_hour_usage_limit_percent=$1, seven_day_usage_limit_percent=$2, updated_at={} WHERE id=$3",
            self.now_expr()
        );
        sqlx::query(&query)
            .bind(account.five_hour_usage_limit_percent)
            .bind(account.seven_day_usage_limit_percent)
            .bind(account.id)
            .execute(&self.pool)
            .await?;
        Ok(())
    }

    /// 只更新原身份的进程指标，避免用旧账号副本覆盖并发刷新的 OAuth 或策略。
    /// @param account 校验时读取的账号身份。
    /// @param process 已校验的进程 JSON。
    /// @return 条件写入结果；身份已改变时拒绝。
    pub async fn update_cli_process(
        &self,
        account: &Account,
        process: &Value,
    ) -> Result<(), AppError> {
        let query = format!(
            "UPDATE accounts SET canonical_process={}, updated_at={} \
            WHERE id=$2 AND device_id=$3 AND COALESCE(account_uuid,'')=$4 AND email=$5 AND auth_type='oauth'",
            self.json(1),
            self.now_expr()
        );
        let changed = sqlx::query(&query)
            .bind(
                serde_json::to_string(process)
                    .map_err(|_| AppError::BadRequest("进程指标格式无效".into()))?,
            )
            .bind(account.id)
            .bind(&account.device_id)
            .bind(account.account_uuid.as_deref().unwrap_or_default())
            .bind(&account.email)
            .execute(&self.pool)
            .await?;
        if changed.rows_affected() != 1 {
            return Err(AppError::BadRequest(
                "账号身份已变化，未更新进程指标".into(),
            ));
        }
        Ok(())
    }

    /// 批量覆盖所有账号 canonical env 中的 Claude Code 版本身份字段。
    ///
    /// @param identity 目标版本身份画像。
    /// @return 更新成功返回 `Ok(())`，数据库失败时返回业务错误。
    pub async fn update_all_canonical_env_identity(
        &self,
        identity: &IdentityProfile,
    ) -> Result<(), AppError> {
        let q = if self.is_pg() {
            format!(
                r#"
                UPDATE accounts
                SET canonical_env = jsonb_set(
                        jsonb_set(
                            jsonb_set(
                                jsonb_set(canonical_env, '{{version}}', to_jsonb($1::text), true),
                                '{{version_base}}', to_jsonb($2::text), true
                            ),
                            '{{build_time}}', to_jsonb($3::text), true
                        ),
                        '{{node_version}}', to_jsonb($4::text), true
                    ),
                updated_at={}
                "#,
                self.now_expr()
            )
        } else {
            format!(
                r#"
                UPDATE accounts
                SET canonical_env = json_set(
                    CASE
                        WHEN json_valid(canonical_env) THEN canonical_env
                        ELSE '{{}}'
                    END,
                    '$.version', $1,
                    '$.version_base', $2,
                    '$.build_time', $3,
                    '$.node_version', $4
                ),
                updated_at={}
                "#,
                self.now_expr()
            )
        };
        sqlx::query(&q)
            .bind(identity.version)
            .bind(identity.version_base)
            .bind(identity.build_time)
            .bind(identity.stainless_runtime_version)
            .execute(&self.pool)
            .await?;
        Ok(())
    }

    pub async fn update_oauth_tokens(
        &self,
        id: i64,
        access_token: &str,
        refresh_token: &str,
        expires_at: DateTime<Utc>,
    ) -> Result<(), AppError> {
        let q = format!(
            r#"UPDATE accounts SET access_token=$1, refresh_token=$2, oauth_expires_at={},
                oauth_refreshed_at={}, auth_error='', updated_at={}
            WHERE id=$5"#,
            self.ts(3),
            self.ts(4),
            self.now_expr()
        );
        sqlx::query(&q)
            .bind(access_token)
            .bind(refresh_token)
            .bind(self.fmt_time(expires_at))
            .bind(self.fmt_time(Utc::now()))
            .bind(id)
            .execute(&self.pool)
            .await?;
        Ok(())
    }

    pub async fn update_auth_error(&self, id: i64, auth_error: &str) -> Result<(), AppError> {
        let q = format!(
            "UPDATE accounts SET auth_error=$1, updated_at={} WHERE id=$2",
            self.now_expr()
        );
        sqlx::query(&q)
            .bind(auth_error)
            .bind(id)
            .execute(&self.pool)
            .await?;
        Ok(())
    }

    /// 只提交仍属于调用时凭据的刷新结果，拒绝覆盖重授权产生的新令牌。
    /// @param expected 刷新开始时的账号快照。
    /// @param access_token 新 AT。
    /// @param refresh_token 新 RT。
    /// @param expires_at 新有效期。
    /// @return 是否更新了调用时的同一份凭据。
    pub async fn update_oauth_tokens_if_current(
        &self,
        expected: &Account,
        access_token: &str,
        refresh_token: &str,
        expires_at: DateTime<Utc>,
    ) -> Result<bool, AppError> {
        self.update_oauth_tokens_if_current_owned(
            expected,
            access_token,
            refresh_token,
            expires_at,
            None,
        )
        .await
    }

    /// 在单事务内条件更新 OAuth 凭据、清理 `tui_oauth_refresh` 并可选执行归属 CAS，杜绝换票与解锁撕裂。
    ///
    /// @param expected 刷新开始时的账号快照。
    /// @param access_token 新 AT。
    /// @param refresh_token 新 RT。
    /// @param expires_at 新有效期。
    /// @param ownership 可选的归属恢复条件变更（`reconcile -> ready`）。
    /// @return 是否更新了同一份凭据并提交全部归属变更。
    pub(crate) async fn update_oauth_tokens_if_current_owned(
        &self,
        expected: &Account,
        access_token: &str,
        refresh_token: &str,
        expires_at: DateTime<Utc>,
        ownership: Option<&CredentialOwnershipChange>,
    ) -> Result<bool, AppError> {
        let query = format!(
            "UPDATE accounts SET access_token=$1,refresh_token=$2,
            oauth_expires_at={},oauth_refreshed_at={},auth_error='',updated_at={}
            WHERE id=$5 AND auth_type='oauth' AND access_token=$6 AND refresh_token=$7",
            self.ts(3),
            self.ts(4),
            self.now_expr()
        );
        let mut transaction = self.pool.begin().await?;
        let changed = sqlx::query(&query)
            .bind(access_token)
            .bind(refresh_token)
            .bind(self.fmt_time(expires_at))
            .bind(self.fmt_time(Utc::now()))
            .bind(expected.id)
            .bind(&expected.access_token)
            .bind(&expected.refresh_token)
            .execute(&mut *transaction)
            .await?
            .rows_affected()
            == 1;
        if !changed {
            return Ok(false);
        }
        // 与新凭据及归属恢复一起提交，覆盖上游刷新成功但复用同一 RT 的情况，防止崩溃残留 reconcile。
        sqlx::query("DELETE FROM tui_oauth_refresh WHERE account_id=$1 AND refresh_sha256=$2")
            .bind(expected.id)
            .bind(token_sha256(&expected.refresh_token))
            .execute(&mut *transaction)
            .await?;
        if let Some(change) = ownership {
            credential_ownership::apply_ownership_change(&mut transaction, change).await?;
        }
        transaction.commit().await?;
        Ok(true)
    }

    /// 在单事务内处理确认的永久凭据失效：条件停用账号、清理 `tui_oauth_refresh.pending` 并可选恢复归属 `ready`。
    ///
    /// @param expected 刷新开始时的账号快照（要求当前仍为 `active` 且凭据未变）。
    /// @param reason 精确的脱敏永久失效原因（须保持 `oauth_import_restores_auth` 可识别）。
    /// @param clear_tui_pending 是否清理当前 RT 的 `pending` 标记。
    /// @param ownership 可选的归属恢复条件变更（`reconcile -> ready`）。
    /// @return 条件停用命中且单事务提交成功时返回 `true`，凭据或状态已变化时回滚并返回 `false`。
    pub(crate) async fn finish_permanent_oauth_failure_owned(
        &self,
        expected: &Account,
        reason: &str,
        clear_tui_pending: bool,
        ownership: Option<&CredentialOwnershipChange>,
    ) -> Result<bool, AppError> {
        let query = format!(
            "UPDATE accounts SET status='disabled',auth_error=$1,disable_reason=$1,
            rate_limited_at=NULL,rate_limit_reset_at=NULL,updated_at={}
            WHERE id=$2 AND status='active' AND auth_type='oauth' AND access_token=$3 AND refresh_token=$4",
            self.now_expr()
        );
        let mut transaction = self.pool.begin().await?;
        let changed = sqlx::query(&query)
            .bind(reason)
            .bind(expected.id)
            .bind(&expected.access_token)
            .bind(&expected.refresh_token)
            .execute(&mut *transaction)
            .await?
            .rows_affected()
            == 1;
        if !changed {
            return Ok(false);
        }
        if clear_tui_pending {
            sqlx::query(
                "UPDATE tui_oauth_refresh SET pending=0 WHERE account_id=$1 AND refresh_sha256=$2",
            )
            .bind(expected.id)
            .bind(token_sha256(&expected.refresh_token))
            .execute(&mut *transaction)
            .await?;
        }
        if let Some(change) = ownership {
            credential_ownership::apply_ownership_change(&mut transaction, change).await?;
        }
        transaction.commit().await?;
        Ok(true)
    }

    /// 旧刷新失败不能污染已经重新授权的账号。
    /// @param expected 刷新开始时的账号快照。
    /// @param error 脱敏认证错误。
    /// @return 错误是否仍属于当前凭据。
    pub async fn update_auth_error_if_current(
        &self,
        expected: &Account,
        error: &str,
    ) -> Result<bool, AppError> {
        let query = format!(
            "UPDATE accounts SET auth_error=$1,updated_at={}
            WHERE id=$2 AND auth_type='oauth' AND access_token=$3 AND refresh_token=$4",
            self.now_expr()
        );
        Ok(sqlx::query(&query)
            .bind(error)
            .bind(expected.id)
            .bind(&expected.access_token)
            .bind(&expected.refresh_token)
            .execute(&self.pool)
            .await?
            .rows_affected()
            == 1)
    }

    /// 读取不含凭据的导入回执，供超时重试与恢复确认。
    /// @param operation_id 唯一提交操作 ID。
    /// @return 原账号 ID 和请求摘要；不存在时返回 None。
    pub async fn oauth_import_receipt(
        &self,
        operation_id: &str,
    ) -> Result<Option<(i64, String)>, AppError> {
        let record = sqlx::query(
            "SELECT account_id,request_hash FROM oauth_credential_imports WHERE operation_id=$1",
        )
        .bind(operation_id)
        .fetch_optional(&self.pool)
        .await?;
        record
            .map(|row| Ok((row.try_get("account_id")?, row.try_get("request_hash")?)))
            .transpose()
    }

    /// 同事务保存重授权凭据和回执，保留其他账号策略与限流。
    /// @param expected 已完成身份核对的当前账号快照。
    /// @param input CLI 产生的新凭据。
    /// @param request_hash 请求摘要，用于识别重试与操作 ID 冲突。
    /// @param restore_auth 是否只恢复已确认的认证停用。
    /// @return 成功返回空值；冲突或失败回滚凭据与回执。
    pub async fn import_oauth_credentials(
        &self,
        expected: &Account,
        input: &OAuthCredentialImport,
        request_hash: &str,
        restore_auth: bool,
    ) -> Result<(), AppError> {
        self.import_oauth_credentials_owned(expected, input, request_hash, restore_auth, None)
            .await
    }

    /// 将登录/回交凭据与归属阶段原子提交，复用原导入回执和身份条件。
    /// @param expected 原账号。@param input 凭据。@param request_hash 摘要。
    /// @param restore_auth 是否恢复认证停用。@param ownership 同批归属变更。@return 提交结果。
    pub(crate) async fn import_oauth_credentials_owned(
        &self,
        expected: &Account,
        input: &OAuthCredentialImport,
        request_hash: &str,
        restore_auth: bool,
        ownership: Option<&CredentialOwnershipChange>,
    ) -> Result<(), AppError> {
        let expires_at = DateTime::from_timestamp_millis(input.expires_at)
            .ok_or_else(|| AppError::BadRequest("凭据有效期不合法".into()))?;
        let mut transaction = self.pool.begin().await?;
        let inserted = sqlx::query(
            "INSERT INTO oauth_credential_imports(operation_id,account_id,request_hash,created_at)
            VALUES($1,$2,$3,$4) ON CONFLICT(operation_id) DO NOTHING",
        )
        .bind(&input.operation_id)
        .bind(expected.id)
        .bind(request_hash)
        .bind(self.fmt_time(Utc::now()))
        .execute(&mut *transaction)
        .await?
        .rows_affected();
        if inserted == 0 {
            let receipt = sqlx::query("SELECT account_id,request_hash FROM oauth_credential_imports WHERE operation_id=$1")
                .bind(&input.operation_id).fetch_one(&mut *transaction).await?;
            if receipt.try_get::<i64, _>("account_id")? != expected.id
                || receipt.try_get::<String, _>("request_hash")? != request_hash
            {
                return Err(AppError::BadRequest("凭据提交操作 ID 冲突".into()));
            }
            // 重试只读当前权威凭据，绝不再次写入第一次提交的旧 RT。
            transaction.commit().await?;
            return Ok(());
        }
        let query = format!("UPDATE accounts SET access_token=$1,refresh_token=$2,oauth_expires_at={},
            auth_error='',status=CASE WHEN $4=1 THEN 'active' ELSE status END,
            disable_reason=CASE WHEN $4=1 THEN '' ELSE disable_reason END,oauth_refreshed_at={},updated_at={},
            rate_limit_tier=CASE WHEN $16=1 THEN CAST($17 AS TEXT)
                WHEN $14=1 AND COALESCE(subscription_type,'')<>COALESCE(CAST($15 AS TEXT),'') THEN NULL ELSE rate_limit_tier END,
            subscription_type=CASE WHEN $14=1 THEN CAST($15 AS TEXT) ELSE subscription_type END
            WHERE id=$6 AND auth_type='oauth' AND access_token=$7 AND refresh_token=$8
                AND status=$9 AND disable_reason=$10 AND email=$11
                AND COALESCE(account_uuid,'')=$12 AND COALESCE(organization_uuid,'')=$13",
            self.ts(3), self.ts(5), self.now_expr());
        let updated = sqlx::query(&query)
            .bind(&input.access_token)
            .bind(&input.refresh_token)
            .bind(self.fmt_time(expires_at))
            .bind(i32::from(restore_auth))
            .bind(self.fmt_time(Utc::now()))
            .bind(expected.id)
            .bind(&expected.access_token)
            .bind(&expected.refresh_token)
            .bind(expected.status.to_string())
            .bind(&expected.disable_reason)
            .bind(&expected.email)
            .bind(expected.account_uuid.as_deref().unwrap_or_default())
            .bind(expected.organization_uuid.as_deref().unwrap_or_default())
            .bind(i32::from(input.subscription_type.is_some()))
            .bind(
                input
                    .subscription_type
                    .as_deref()
                    .map(str::trim)
                    .filter(|value| !value.is_empty()),
            )
            .bind(i32::from(input.rate_limit_tier.is_some()))
            .bind(
                input
                    .rate_limit_tier
                    .as_deref()
                    .map(str::trim)
                    .filter(|value| !value.is_empty()),
            )
            .execute(&mut *transaction)
            .await?
            .rows_affected();
        if updated != 1 {
            return Err(AppError::ServiceUnavailable(
                "账号状态或凭据已改变，请重试提交".into(),
            ));
        }
        if let Some(change) = ownership {
            credential_ownership::apply_ownership_change(&mut transaction, change).await?;
        }
        transaction.commit().await?;
        Ok(())
    }

    /// 局部更新原始套餐元数据，避免旧账号快照覆盖轮换后的凭据。
    /// @param id 目标账号。
    /// @param subscription_type 外层为空表示未提交，内层为空表示清除。
    /// @param rate_limit_tier 外层为空表示未提交，内层为空表示清除。
    /// @return 保存结果；套餐改变而未提供真实分级时清除旧分级。
    pub async fn update_subscription_metadata(
        &self,
        id: i64,
        subscription_type: Option<Option<String>>,
        rate_limit_tier: Option<Option<String>>,
    ) -> Result<(), AppError> {
        // 始终绑定文本，清除用 NULLIF 表达，避免 NULL/文本交替时缓存的参数类型冲突。
        let query = format!("UPDATE accounts SET
            rate_limit_tier=CASE WHEN $1=1 THEN NULLIF($2,'')
                WHEN $3=1 AND COALESCE(subscription_type,'')<>$4 THEN NULL ELSE rate_limit_tier END,
            subscription_type=CASE WHEN $3=1 THEN NULLIF($4,'') ELSE subscription_type END,updated_at={}
            WHERE id=$5", self.now_expr());
        let changed = sqlx::query(&query)
            .bind(i32::from(rate_limit_tier.is_some()))
            .bind(rate_limit_tier.flatten().unwrap_or_default())
            .bind(i32::from(subscription_type.is_some()))
            .bind(subscription_type.flatten().unwrap_or_default())
            .bind(id)
            .execute(&self.pool)
            .await?
            .rows_affected();
        if changed != 1 {
            return Err(AppError::NotFound);
        }
        Ok(())
    }

    pub async fn update_status(&self, id: i64, status: AccountStatus) -> Result<(), AppError> {
        let q = format!(
            "UPDATE accounts SET status=$1, updated_at={} WHERE id=$2",
            self.now_expr()
        );
        sqlx::query(&q)
            .bind(status.to_string())
            .bind(id)
            .execute(&self.pool)
            .await?;
        Ok(())
    }

    pub async fn set_rate_limit(&self, id: i64, reset_at: DateTime<Utc>) -> Result<(), AppError> {
        let q = format!(
            "UPDATE accounts SET rate_limited_at={}, rate_limit_reset_at={}, updated_at={} WHERE id=$3",
            self.ts(1),
            self.ts(2),
            self.now_expr()
        );
        sqlx::query(&q)
            .bind(self.fmt_time(Utc::now()))
            .bind(self.fmt_time(reset_at))
            .bind(id)
            .execute(&self.pool)
            .await?;
        Ok(())
    }

    /// 对当前活跃账号写入额度冷却，保留已存在的更长冷却和人工状态。
    /// @param id 发生限流的账号。@param reason 已脱敏的限流原因。
    /// @param reset_at 本次确定的恢复时间。@return 持久化结果。
    pub(crate) async fn record_rate_limit_cooldown(
        &self,
        id: i64,
        reason: &str,
        reset_at: DateTime<Utc>,
    ) -> Result<(), AppError> {
        let reset_param = self.ts(2);
        let q = format!(
            "UPDATE accounts SET rate_limited_at={}, rate_limit_reset_at={reset_param},
                disable_reason=$3, updated_at={}
            WHERE id=$4 AND status='active'
                AND (rate_limit_reset_at IS NULL OR rate_limit_reset_at <= {reset_param})",
            self.ts(1),
            self.now_expr()
        );
        sqlx::query(&q)
            .bind(self.fmt_time(Utc::now()))
            .bind(self.fmt_time(reset_at))
            .bind(reason)
            .bind(id)
            .execute(&self.pool)
            .await?;
        Ok(())
    }

    /// 保存账号停用状态及可选限流时间。
    /// @param id 目标账号ID。
    /// @param status 调用方决定的账号状态。
    /// @param reason 已脱敏的停用原因。
    /// @param rate_limit_reset_at 可选恢复时间，省略时清除原限流时间。
    /// @return 数据库写入结果。
    pub async fn disable_account(
        &self,
        id: i64,
        status: AccountStatus,
        reason: &str,
        rate_limit_reset_at: Option<DateTime<Utc>>,
    ) -> Result<(), AppError> {
        let q = format!(
            r#"UPDATE accounts SET status=$1, disable_reason=$2,
                rate_limited_at={}, rate_limit_reset_at={}, updated_at={}
            WHERE id=$5"#,
            self.ts(3),
            self.ts(4),
            self.now_expr()
        );
        let limited_str = rate_limit_reset_at.map(|_| self.fmt_time(Utc::now()));
        let reset_str = rate_limit_reset_at.map(|t| self.fmt_time(t));
        let q = self.nullable_query(q, &[rate_limit_reset_at.is_some()]);
        sqlx::query(&q)
            .bind(status.to_string())
            .bind(reason)
            .bind(limited_str)
            .bind(reset_str)
            .bind(id)
            .execute(&self.pool)
            .await?;
        Ok(())
    }

    /// 因上游认证失败停用账号，并原子记录认证错误。
    ///
    /// @param id 账号 ID。
    /// @param reason 不包含凭据内容的认证失败原因。
    /// @return 更新成功时返回空值。
    pub async fn disable_for_auth_failure(&self, id: i64, reason: &str) -> Result<(), AppError> {
        let q = format!(
            r#"UPDATE accounts SET status='disabled', auth_error=$1, disable_reason=$1,
                rate_limited_at=NULL, rate_limit_reset_at=NULL, updated_at={}
            WHERE id=$2"#,
            self.now_expr()
        );
        sqlx::query(&q)
            .bind(reason)
            .bind(id)
            .execute(&self.pool)
            .await?;
        Ok(())
    }

    /// 永久凭据失败的迟到回调不能停用新登录凭据或覆盖人工停用。
    /// @param expected 失败解析时的账号快照。
    /// @param reason 脱敏永久凭据错误。
    /// @return 是否仍属于同一份 active OAuth 凭据。
    pub async fn disable_for_auth_failure_if_current(
        &self,
        expected: &Account,
        reason: &str,
    ) -> Result<bool, AppError> {
        let query = format!("UPDATE accounts SET status='disabled',auth_error=$1,disable_reason=$1,
            rate_limited_at=NULL,rate_limit_reset_at=NULL,updated_at={}
            WHERE id=$2 AND status='active' AND auth_type='oauth' AND access_token=$3 AND refresh_token=$4", self.now_expr());
        Ok(sqlx::query(&query)
            .bind(reason)
            .bind(expected.id)
            .bind(&expected.access_token)
            .bind(&expected.refresh_token)
            .execute(&self.pool)
            .await?
            .rows_affected()
            == 1)
    }

    pub async fn enable_account(&self, id: i64) -> Result<(), AppError> {
        let q = format!(
            r#"UPDATE accounts SET status='active', disable_reason='',
                rate_limited_at=NULL, rate_limit_reset_at=NULL, updated_at={}
            WHERE id=$1"#,
            self.now_expr()
        );
        sqlx::query(&q).bind(id).execute(&self.pool).await?;
        Ok(())
    }

    pub async fn clear_rate_limit(&self, id: i64) -> Result<(), AppError> {
        let q = format!(
            "UPDATE accounts SET rate_limited_at=NULL, rate_limit_reset_at=NULL, updated_at={} WHERE id=$1",
            self.now_expr()
        );
        sqlx::query(&q).bind(id).execute(&self.pool).await?;
        Ok(())
    }

    pub async fn delete(&self, id: i64) -> Result<(), AppError> {
        let mut transaction = self.pool.begin().await?;
        for table in ["gateway_session_bindings", "gateway_account_send_state"] {
            sqlx::query(&format!("DELETE FROM {table} WHERE account_id=$1"))
                .bind(id)
                .execute(&mut *transaction)
                .await?;
        }
        sqlx::query("DELETE FROM account_credential_states WHERE account_id=$1")
            .bind(id)
            .execute(&mut *transaction)
            .await?;
        sqlx::query("DELETE FROM oauth_handoff_operations WHERE account_id=$1")
            .bind(id)
            .execute(&mut *transaction)
            .await?;
        sqlx::query("DELETE FROM oauth_account_ownerships WHERE account_id=$1")
            .bind(id)
            .execute(&mut *transaction)
            .await?;
        sqlx::query("DELETE FROM accounts WHERE id=$1")
            .bind(id)
            .execute(&mut *transaction)
            .await?;
        transaction.commit().await?;
        Ok(())
    }

    pub async fn get_by_id(&self, id: i64) -> Result<Account, AppError> {
        let row: AnyRow = sqlx::query(&format!(
            "SELECT {} FROM accounts WHERE id=$1",
            ACCOUNT_COLS
        ))
        .bind(id)
        .fetch_one(&self.pool)
        .await?;
        Ok(Self::row_to_account(&row))
    }

    /// 在单条 SQL 查询内同时读取账号结构体与原始 `usage_data` 文本，保证合并依据与 CAS 预期值来自同一行快照。
    /// @param id 账号 ID。
    /// @return `(Account, raw_usage_data)` 元组。
    pub async fn get_by_id_with_raw_usage(&self, id: i64) -> Result<(Account, String), AppError> {
        let row: AnyRow = sqlx::query(&format!(
            "SELECT {} FROM accounts WHERE id=$1",
            ACCOUNT_COLS
        ))
        .bind(id)
        .fetch_one(&self.pool)
        .await?;
        let raw_usage_data: String = row.try_get("usage_data").unwrap_or_else(|_| "{}".into());
        Ok((Self::row_to_account(&row), raw_usage_data))
    }

    /// 读取管理目录的全部平台引用。@return 全部账号。
    pub async fn list_all_platforms(&self) -> Result<Vec<Account>, AppError> {
        let rows = sqlx::query(&format!(
            "SELECT {} FROM accounts ORDER BY id",
            ACCOUNT_COLS
        ))
        .fetch_all(&self.pool)
        .await?;
        Ok(rows.iter().map(Self::row_to_account).collect())
    }

    pub async fn list(&self) -> Result<Vec<Account>, AppError> {
        let rows: Vec<AnyRow> = sqlx::query(&format!(
            "SELECT {} FROM accounts WHERE platform='claude_code' ORDER BY priority ASC, id ASC",
            ACCOUNT_COLS
        ))
        .fetch_all(&self.pool)
        .await?;
        Ok(rows.iter().map(Self::row_to_account).collect())
    }

    pub async fn count(&self) -> Result<i64, AppError> {
        let count: i64 =
            sqlx::query_scalar("SELECT COUNT(*) FROM accounts WHERE platform='claude_code'")
                .fetch_one(&self.pool)
                .await
                .unwrap_or(0);
        Ok(count)
    }

    pub async fn list_paged(&self, page: i64, page_size: i64) -> Result<Vec<Account>, AppError> {
        let offset = (page - 1) * page_size;
        let q = format!(
            "SELECT {} FROM accounts WHERE platform='claude_code' ORDER BY priority ASC, id ASC LIMIT $1 OFFSET $2",
            ACCOUNT_COLS
        );
        let rows: Vec<AnyRow> = sqlx::query(&q)
            .bind(page_size)
            .bind(offset)
            .fetch_all(&self.pool)
            .await?;
        Ok(rows.iter().map(Self::row_to_account).collect())
    }

    /// 按名称/邮箱字面子串及状态筛选后分页，计数使用同一过滤条件。
    /// @param page 从1开始的页码。
    /// @param page_size 每页上限由管理入口校验。
    /// @param search 搜索文本；空字符串匹配全部。
    /// @param status active/error/disabled；空字符串匹配全部。
    /// @return 当前页账号与筛选总数。
    pub async fn list_filtered(
        &self,
        page: i64,
        page_size: i64,
        search: &str,
        status: &str,
        platform: &str,
    ) -> Result<(Vec<Account>, i64), AppError> {
        // 使用显式转义字符，让百分号与下划线按用户输入原样搜索。
        let pattern = format!(
            "%{}%",
            search
                .replace('!', "!!")
                .replace('%', "!%")
                .replace('_', "!_")
        );
        let filter = "($3 = 'all' OR platform = $3) AND ($2 = '' OR status = $2) AND (LOWER(name) LIKE LOWER($1) ESCAPE '!' OR LOWER(email) LIKE LOWER($1) ESCAPE '!')";
        let total: i64 =
            sqlx::query_scalar(&format!("SELECT COUNT(*) FROM accounts WHERE {filter}"))
                .bind(&pattern)
                .bind(status)
                .bind(platform)
                .fetch_one(&self.pool)
                .await?;
        let rows: Vec<AnyRow> = sqlx::query(&format!(
            "SELECT {} FROM accounts WHERE {filter} ORDER BY priority ASC, id ASC LIMIT $4 OFFSET $5",
            ACCOUNT_COLS
        ))
        .bind(&pattern)
        .bind(status)
        .bind(platform)
        .bind(page_size)
        .bind((page - 1).saturating_mul(page_size))
        .fetch_all(&self.pool)
        .await?;
        Ok((rows.iter().map(Self::row_to_account).collect(), total))
    }

    pub async fn update_usage(&self, id: i64, usage_data: &str) -> Result<(), AppError> {
        let q = format!(
            "UPDATE accounts SET usage_data=$1, usage_fetched_at={}, updated_at={} WHERE id=$3",
            self.ts(2),
            self.now_expr()
        );
        sqlx::query(&q)
            .bind(usage_data)
            .bind(self.fmt_time(Utc::now()))
            .bind(id)
            .execute(&self.pool)
            .await?;
        Ok(())
    }

    /// 读取账号原始 `usage_data` 文本、解析后 JSON 与上次刷新时刻，供 CAS 合并使用。
    /// @param id 账号 ID。
    /// @return 原始与解析后的快照；账号不存在时返回 `AppError::NotFound`。
    pub async fn get_usage_snapshot(&self, id: i64) -> Result<UsageSnapshotRow, AppError> {
        let row = sqlx::query(
            "SELECT platform, CAST(usage_data AS TEXT) AS usage_data, CAST(usage_fetched_at AS TEXT) AS usage_fetched_at FROM accounts WHERE id=$1",
        )
        .bind(id)
        .fetch_optional(&self.pool)
        .await?
        .ok_or(AppError::NotFound)?;
        let raw_usage_data: String = row.try_get("usage_data").unwrap_or_else(|_| "{}".into());
        let usage_data =
            serde_json::from_str(&raw_usage_data).unwrap_or_else(|_| serde_json::json!({}));
        Ok(UsageSnapshotRow {
            platform: row
                .try_get::<String, _>("platform")
                .unwrap_or_else(|_| "claude_code".into()),
            raw_usage_data,
            usage_data,
            usage_fetched_at: Self::parse_optional_time(&row, "usage_fetched_at"),
        })
    }

    /// 按原始 `usage_data` 文本执行数据库级 CAS 条件更新，可选推进 `usage_fetched_at` 与校验 AGY `ready` 凭据代次。
    /// @param id 账号 ID。
    /// @param expected_raw 读取到的数据库原始 `usage_data` 文本。
    /// @param next_raw 待写入的新 `usage_data` 文本。
    /// @param fetched_at `Some` 时同步更新 `usage_fetched_at`；`None` 时保持原值不变（用于手动重锚）。
    /// @param require_agy_ready_generation `Some(gen)` 时要求 `account_credential_states` 处于同代次 `ready` 阶段。
    /// @return 更新生效返回 `true`，被并发写入或凭据阶段变化拒绝返回 `false`。
    pub async fn compare_and_swap_usage(
        &self,
        id: i64,
        expected_raw: &str,
        next_raw: &str,
        fetched_at: Option<DateTime<Utc>>,
        require_agy_ready_generation: Option<i64>,
    ) -> Result<bool, AppError> {
        let result = match (fetched_at, require_agy_ready_generation) {
            (Some(ts), Some(generation)) => {
                let q = format!(
                    "UPDATE accounts SET usage_data=$1, usage_fetched_at={}, updated_at={} \
                     WHERE id=$3 AND CAST(usage_data AS TEXT)=$4 \
                     AND EXISTS(SELECT 1 FROM account_credential_states WHERE account_id=$3 AND generation=$5 AND phase='ready')",
                    self.ts(2),
                    self.now_expr()
                );
                sqlx::query(&q)
                    .bind(next_raw)
                    .bind(self.fmt_time(ts))
                    .bind(id)
                    .bind(expected_raw)
                    .bind(generation)
                    .execute(&self.pool)
                    .await?
            }
            (Some(ts), None) => {
                let q = format!(
                    "UPDATE accounts SET usage_data=$1, usage_fetched_at={}, updated_at={} \
                     WHERE id=$3 AND CAST(usage_data AS TEXT)=$4",
                    self.ts(2),
                    self.now_expr()
                );
                sqlx::query(&q)
                    .bind(next_raw)
                    .bind(self.fmt_time(ts))
                    .bind(id)
                    .bind(expected_raw)
                    .execute(&self.pool)
                    .await?
            }
            (None, Some(generation)) => {
                let q = format!(
                    "UPDATE accounts SET usage_data=$1, updated_at={} \
                     WHERE id=$2 AND CAST(usage_data AS TEXT)=$3 \
                     AND EXISTS(SELECT 1 FROM account_credential_states WHERE account_id=$2 AND generation=$4 AND phase='ready')",
                    self.now_expr()
                );
                sqlx::query(&q)
                    .bind(next_raw)
                    .bind(id)
                    .bind(expected_raw)
                    .bind(generation)
                    .execute(&self.pool)
                    .await?
            }
            (None, None) => {
                let q = format!(
                    "UPDATE accounts SET usage_data=$1, updated_at={} \
                     WHERE id=$2 AND CAST(usage_data AS TEXT)=$3",
                    self.now_expr()
                );
                sqlx::query(&q)
                    .bind(next_raw)
                    .bind(id)
                    .bind(expected_raw)
                    .execute(&self.pool)
                    .await?
            }
        };
        Ok(result.rows_affected() > 0)
    }

    /// 检查账号在指定 UTC 时刻之后是否存在真实推理用量记录，用于门控低频后台额度刷新。
    pub async fn has_usage_since(&self, id: i64, since: DateTime<Utc>) -> Result<bool, AppError> {
        let row = sqlx::query_scalar::<_, i64>(
            "SELECT 1 FROM usage_records WHERE account_id = $1 AND started_at > $2 LIMIT 1",
        )
        .bind(id)
        .bind(since.to_rfc3339_opts(chrono::SecondsFormat::Millis, true))
        .fetch_optional(&self.pool)
        .await?;
        Ok(row.is_some())
    }

    #[cfg(test)]
    pub(crate) fn pool(&self) -> &AnyPool {
        &self.pool
    }

    pub async fn list_schedulable(&self) -> Result<Vec<Account>, AppError> {
        let q = format!(
            r#"SELECT {} FROM accounts
            WHERE platform='claude_code' AND status='active'
              AND (rate_limit_reset_at IS NULL OR rate_limit_reset_at < {})
            ORDER BY priority ASC, id ASC"#,
            ACCOUNT_COLS,
            self.now_expr()
        );
        let rows: Vec<AnyRow> = sqlx::query(&q).fetch_all(&self.pool).await?;
        Ok(rows.iter().map(Self::row_to_account).collect())
    }
}

// 将原生 JSON/时间列统一投影为文本，避免 SQLx Any 无法解码 PostgreSQL 类型。
const ACCOUNT_COLS: &str = r#"id, platform, agy_system_prompt_homoglyph_enabled, agy_system_prompt_as_user_reminder, agy_v2_preserve_client_context, agy_keep_model_identity, agy_keep_git_attribution, agy_keep_token_budget, agy_keep_builtin_claude_skills, agy_progress_prompt, agy_subagent_prompt, agy_auto_compact_override, claude_subagent_prompt, ignore_client_system_prompt, native_system_prompt_as_user_reminder, tui_cli_version, COALESCE(tui_cli_version_override, '') AS tui_cli_version_override, tui_system_prompt_policy, agy_gif_frames_enabled, agy_disable_safety_filtering, name, email, status, token, auth_type, access_token, refresh_token,
    CAST(oauth_expires_at AS TEXT) AS oauth_expires_at,
    CAST(oauth_refreshed_at AS TEXT) AS oauth_refreshed_at, auth_error, proxy_url, device_id,
    CAST(canonical_env AS TEXT) AS canonical_env,
    CAST(canonical_prompt_env AS TEXT) AS canonical_prompt_env,
    CAST(canonical_process AS TEXT) AS canonical_process,
    request_backend, account_uuid, organization_uuid, subscription_type, rate_limit_tier,
    concurrency, priority, rpm_limit, five_hour_usage_limit_percent, seven_day_usage_limit_percent,
    CAST(rate_limited_at AS TEXT) AS rate_limited_at,
    CAST(rate_limit_reset_at AS TEXT) AS rate_limit_reset_at,
    disable_reason, auto_poll_usage, allow_fast_mode,
    upstream_session_pool_enabled, upstream_session_pool_size, upstream_session_ttl_minutes,
    upstream_session_refresh_policy,
    CAST(usage_data AS TEXT) AS usage_data,
    CAST(usage_fetched_at AS TEXT) AS usage_fetched_at,
    CAST(created_at AS TEXT) AS created_at, CAST(updated_at AS TEXT) AS updated_at"#;

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::account::AccountAuthType;
    use crate::store::database_migrations::migrate as migrate_legacy;
    use sqlx::any::AnyPoolOptions;

    async fn make_store(driver: &str) -> AccountStore {
        sqlx::any::install_default_drivers();
        let tmp = std::env::temp_dir().join(format!("ccgw_unit_{}.db", rand::random::<u64>()));
        let dsn = format!("sqlite:{}?mode=rwc", tmp.display());
        let pool = AnyPool::connect(&dsn).await.expect("pool");
        AccountStore {
            pool,
            driver: driver.to_string(),
        }
    }

    /// 迟到的短周期额度拒绝不能缩短长冷却或覆盖人工停用。@return 无。
    #[tokio::test]
    async fn rate_limit_cooldown_preserves_later_reset_and_manual_status() {
        let store = make_store("sqlite").await;
        migrate_legacy(&store.pool, "sqlite").await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,name,email,status,token,device_id)
                     VALUES(1,'quota','quota@example.invalid','active','synthetic','device')",
        )
        .execute(&store.pool)
        .await
        .unwrap();
        let long = Utc::now() + chrono::Duration::days(2);
        let short = Utc::now() + chrono::Duration::hours(2);
        store
            .record_rate_limit_cooldown(1, "周额度", long)
            .await
            .unwrap();
        store
            .record_rate_limit_cooldown(1, "五小时", short)
            .await
            .unwrap();
        let current = store.get_by_id(1).await.unwrap();
        assert_eq!(
            current.rate_limit_reset_at.unwrap().timestamp(),
            long.timestamp()
        );
        assert_eq!(current.disable_reason, "周额度");
        store
            .disable_account(1, AccountStatus::Disabled, "人工停用", None)
            .await
            .unwrap();
        store
            .record_rate_limit_cooldown(1, "五小时", short)
            .await
            .unwrap();
        let current = store.get_by_id(1).await.unwrap();
        assert_eq!(current.status, AccountStatus::Disabled);
        assert_eq!(current.disable_reason, "人工停用");
        assert!(current.rate_limit_reset_at.is_none());
    }

    /// 验证过滤发生在分页前，搜索特殊字符按字面匹配。
    /// 同步只修改代理且以实际原值CAS，避免覆盖并发账号编辑。
    #[tokio::test]
    async fn proxy_sync_updates_only_current_connection() {
        let store = make_store("sqlite").await;
        migrate_legacy(&store.pool, "sqlite").await.unwrap();
        sqlx::query("INSERT INTO accounts(name,email,status,token,device_id,canonical_env,canonical_prompt_env,canonical_process,proxy_url) VALUES('保持名称','test@example.test','disabled','synthetic','device','{}','{}','{}','http://old.test:80')").execute(&store.pool).await.unwrap();
        let id: i64 = sqlx::query_scalar("SELECT id FROM accounts LIMIT 1")
            .fetch_one(&store.pool)
            .await
            .unwrap();
        assert!(
            store
                .replace_proxy_connection(id, "http://old.test:80", "http://new.test:80")
                .await
                .unwrap()
        );
        assert!(
            !store
                .replace_proxy_connection(id, "http://old.test:80", "http://other.test:80")
                .await
                .unwrap()
        );
        let row = sqlx::query("SELECT name,status,token,proxy_url FROM accounts WHERE id=$1")
            .bind(id)
            .fetch_one(&store.pool)
            .await
            .unwrap();
        assert_eq!(row.get::<String, _>("name"), "保持名称");
        assert_eq!(row.get::<String, _>("status"), "disabled");
        assert_eq!(row.get::<String, _>("token"), "synthetic");
        assert_eq!(row.get::<String, _>("proxy_url"), "http://new.test:80");
    }

    #[tokio::test]
    async fn filtered_accounts_preserve_pagination_and_literal_search() {
        let store = make_store("sqlite").await;
        migrate_legacy(&store.pool, "sqlite").await.unwrap();
        for (name, email, status) in [
            ("研发_%!", "Alpha@example.test", "active"),
            ("研发其他", "beta@example.test", "disabled"),
            ("后续账号", "gamma@example.test", "error"),
        ] {
            sqlx::query("INSERT INTO accounts(name,email,status,token,device_id,canonical_env,canonical_prompt_env,canonical_process) VALUES($1,$2,$3,'synthetic','device','{}','{}','{}')")
                .bind(name).bind(email).bind(status).execute(&store.pool).await.unwrap();
        }
        let (rows, total) = store
            .list_filtered(1, 1, "", "", "claude_code")
            .await
            .unwrap();
        assert_eq!(total, 3);
        assert_eq!(rows.len(), 1);
        let (rows, total) = store
            .list_filtered(1, 1, "GAMMA", "error", "claude_code")
            .await
            .unwrap();
        assert_eq!(total, 1);
        assert_eq!(rows[0].email, "gamma@example.test");
        let (rows, total) = store
            .list_filtered(1, 12, "_%!", "", "claude_code")
            .await
            .unwrap();
        assert_eq!(total, 1);
        assert_eq!(rows[0].name, "研发_%!");
        let (rows, total) = store
            .list_filtered(2, 1, "", "disabled", "claude_code")
            .await
            .unwrap();
        assert_eq!(total, 1);
        assert!(rows.is_empty());
        let (rows, total) = store
            .list_filtered(1, 12, "no-match", "", "claude_code")
            .await
            .unwrap();
        assert_eq!(total, 0);
        assert!(rows.is_empty());
    }

    #[tokio::test]
    async fn historical_backend_migration_and_account_updates_are_independent() {
        let store = make_store("sqlite").await;
        // 历史夹具模拟引入版本台账前的数据库，后续再由正式入口登记基线。
        crate::store::database_schema::migrate_legacy(&store.pool, "sqlite")
            .await
            .unwrap();
        sqlx::query("ALTER TABLE accounts DROP COLUMN request_backend")
            .execute(&store.pool)
            .await
            .unwrap();
        for email in ["a@example.test", "b@example.test"] {
            sqlx::query("INSERT INTO accounts(email,token,device_id,canonical_env,canonical_prompt_env,canonical_process) VALUES($1,'synthetic','device','{}','{}','{}')").bind(email).execute(&store.pool).await.unwrap();
        }
        crate::store::db::migrate(&store.pool, "sqlite")
            .await
            .unwrap();
        let mut accounts = store.list().await.unwrap();
        assert_eq!(accounts.len(), 2);
        assert!(
            accounts
                .iter()
                .all(|account| account.request_backend == "native293")
        );
        accounts[0].request_backend = "tui_v2".into();
        store
            .update_options(&accounts[0], &["request_backend"])
            .await
            .unwrap();
        assert_eq!(
            store
                .get_by_id(accounts[0].id)
                .await
                .unwrap()
                .request_backend,
            "tui_v2"
        );
        assert_eq!(
            store
                .get_by_id(accounts[1].id)
                .await
                .unwrap()
                .request_backend,
            "native293"
        );
        accounts[0].request_backend = "legacy".into();
        store.update(&accounts[0]).await.unwrap();
        assert_eq!(
            store
                .get_by_id(accounts[0].id)
                .await
                .unwrap()
                .request_backend,
            "legacy"
        );
    }

    #[tokio::test]
    #[ignore = "需要独立、全新的合成 PostgreSQL 测试库 CCRB_TEST_POSTGRES_URL"]
    async fn postgres_native_backend_migration_create_update_and_rollback() {
        sqlx::any::install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect(&std::env::var("CCRB_TEST_POSTGRES_URL").unwrap())
            .await
            .unwrap();
        // 从引入版本台账前的旧库升级，使正式迁移覆盖历史 Claude 账号。
        crate::store::database_schema::migrate_legacy(&pool, "postgres")
            .await
            .unwrap();
        sqlx::query("ALTER TABLE accounts DROP COLUMN request_backend")
            .execute(&pool)
            .await
            .unwrap();
        sqlx::query("INSERT INTO accounts(email,token,device_id,canonical_env,canonical_prompt_env,canonical_process) VALUES('historical@example.test','synthetic','device','{}','{}','{}')").execute(&pool).await.unwrap();
        crate::store::db::migrate(&pool, "postgres").await.unwrap();
        let store = AccountStore::new(pool, "postgres".into());
        let old = store.list().await.unwrap().remove(0);
        assert_eq!(old.request_backend, "native293");
        let mut native = old.clone();
        native.id = 0;
        native.email = "native@example.test".into();
        native.request_backend = "native293".into();
        store.create(&mut native).await.unwrap();
        // 同一连接的同一SQL必须覆盖NULL和实际时间交替，防止参数类型缓存漂移。
        let timestamp = DateTime::parse_from_rfc3339("2030-01-02T03:04:05Z")
            .unwrap()
            .with_timezone(&Utc);
        let mut dated = old.clone();
        dated.id = 0;
        dated.email = "dated@example.test".into();
        dated.expires_at = Some(timestamp);
        dated.oauth_refreshed_at = Some(timestamp);
        dated.account_uuid = Some("11111111-1111-4111-8111-111111111111".into());
        dated.organization_uuid = Some("22222222-2222-4222-8222-222222222222".into());
        dated.subscription_type = Some("pro".into());
        dated.rate_limit_tier = Some("synthetic-tier".into());
        dated.auth_type = AccountAuthType::Oauth;
        dated.access_token = "synthetic-old-at".into();
        dated.refresh_token = "synthetic-old-rt".into();
        store.create(&mut dated).await.unwrap();
        assert_eq!(
            store.get_by_id(dated.id).await.unwrap().expires_at,
            Some(timestamp)
        );
        assert!(store.record_tui_oauth_rejection(&dated).await.unwrap());
        assert!(store.begin_tui_oauth_refresh(&dated).await.unwrap());
        assert!(!store.begin_tui_oauth_refresh(&dated).await.unwrap());
        assert!(
            store.tui_oauth_refresh_state(&dated).await.unwrap() == TuiOAuthRefreshState::Pending
        );
        assert!(
            store
                .update_oauth_tokens_if_current(
                    &dated,
                    "synthetic-new-at",
                    "synthetic-old-rt",
                    timestamp
                )
                .await
                .unwrap()
        );
        let new = store.get_by_id(dated.id).await.unwrap();
        assert!(store.tui_oauth_refresh_state(&new).await.unwrap() == TuiOAuthRefreshState::Ready);
        assert_eq!(
            store.get_by_id(native.id).await.unwrap().request_backend,
            "native293"
        );
        native.request_backend = "legacy".into();
        store.update(&native).await.unwrap();
        assert_eq!(
            store.get_by_id(native.id).await.unwrap().request_backend,
            "legacy"
        );
        native.request_backend = "native293".into();
        native.expires_at = Some(timestamp);
        native.oauth_refreshed_at = Some(timestamp);
        native.account_uuid = dated.account_uuid.clone();
        native.organization_uuid = dated.organization_uuid.clone();
        native.subscription_type = dated.subscription_type.clone();
        native.rate_limit_tier = dated.rate_limit_tier.clone();
        store.update(&native).await.unwrap();
        assert_eq!(
            store.get_by_id(native.id).await.unwrap().expires_at,
            Some(timestamp)
        );
        native.expires_at = None;
        native.oauth_refreshed_at = None;
        native.account_uuid = None;
        native.organization_uuid = None;
        native.subscription_type = None;
        native.rate_limit_tier = None;
        store.update(&native).await.unwrap();
        assert!(
            store
                .get_by_id(native.id)
                .await
                .unwrap()
                .expires_at
                .is_none()
        );
        native.account_uuid = Some(String::new());
        store.update(&native).await.unwrap();
        assert_eq!(
            store.get_by_id(native.id).await.unwrap().account_uuid,
            Some(String::new())
        );
        for reset in [None, Some(timestamp), None] {
            store
                .disable_account(
                    native.id,
                    AccountStatus::Disabled,
                    "synthetic-disable",
                    reset,
                )
                .await
                .unwrap();
            assert_eq!(
                store
                    .get_by_id(native.id)
                    .await
                    .unwrap()
                    .rate_limit_reset_at,
                reset
            );
        }
        store
            .update_options(&native, &["request_backend"])
            .await
            .unwrap();
        assert_eq!(
            store.get_by_id(native.id).await.unwrap().request_backend,
            "native293"
        );
        assert_eq!(
            store.get_by_id(old.id).await.unwrap().request_backend,
            "native293"
        );
        // 同邮箱跨平台仍独立，PG 同时验证代次条件更新和毫秒合同转换。
        let mut agy = old.clone();
        agy.id = 0;
        agy.platform = "antigravity".into();
        agy.auth_type = AccountAuthType::Oauth;
        agy.access_token = "synthetic-agy-at".into();
        agy.refresh_token = "synthetic-agy-rt".into();
        agy.expires_at = Some(timestamp);
        agy.usage_data = serde_json::json!({"platform":"antigravity","capabilities":{"source":"synthetic-pg","observed_at_ms":1000,"models":["gemini-first"]}});
        store.create(&mut agy).await.unwrap();
        let created = store.get_by_id(agy.id).await.unwrap();
        assert_eq!(created.usage_data, agy.usage_data);
        assert!(created.usage_fetched_at.is_some());
        assert_eq!(
            store.agy_credential_state(agy.id).await.unwrap().phase,
            "ready"
        );
        store
            .begin_agy_credentials(&agy, "synthetic-pg-operation", "refresh_pending")
            .await
            .unwrap();
        let mut observed = agy.clone();
        observed.access_token = "synthetic-next-at".into();
        observed.refresh_token = "synthetic-next-rt".into();
        observed.proxy_url = "http://synthetic-proxy.example.test:8080".into();
        observed.usage_data["capabilities"]["models"] = serde_json::json!(["gemini-next"]);
        store
            .complete_agy_observation(&agy, "synthetic-pg-operation", 1, &observed)
            .await
            .unwrap();
        assert_eq!(
            store.get_by_id(agy.id).await.unwrap().refresh_token,
            "synthetic-next-rt"
        );
        let saved = store.get_by_id(agy.id).await.unwrap();
        assert_eq!(saved.proxy_url, observed.proxy_url);
        assert_eq!(saved.usage_data, observed.usage_data);
        assert!(saved.usage_fetched_at.is_some());
        assert_eq!(
            store.agy_credential_state(agy.id).await.unwrap().generation,
            2
        );
    }

    #[tokio::test]
    async fn test_ts_sqlite_plain_placeholder() {
        let store = make_store("sqlite").await;
        assert_eq!(store.ts(1), "$1");
        assert_eq!(store.ts(5), "$5");
        assert_eq!(store.ts(10), "$10");
    }

    #[tokio::test]
    async fn test_ts_postgres_casts_to_timestamptz() {
        let store = make_store("postgres").await;
        assert_eq!(store.ts(1), "$1::TEXT::TIMESTAMPTZ");
        assert_eq!(store.ts(5), "$5::TEXT::TIMESTAMPTZ");
        assert_eq!(store.ts(10), "$10::TEXT::TIMESTAMPTZ");
    }

    #[tokio::test]
    async fn test_is_pg() {
        assert!(make_store("postgres").await.is_pg());
        assert!(!make_store("sqlite").await.is_pg());
    }

    #[tokio::test]
    async fn test_now_expr_sqlite() {
        let store = make_store("sqlite").await;
        assert_eq!(store.now_expr(), "strftime('%Y-%m-%dT%H:%M:%SZ','now')");
    }

    #[tokio::test]
    async fn test_now_expr_postgres() {
        let store = make_store("postgres").await;
        assert_eq!(store.now_expr(), "NOW()");
    }

    #[tokio::test]
    async fn test_fmt_time_iso8601() {
        let store = make_store("sqlite").await;
        let t = chrono::NaiveDate::from_ymd_opt(2026, 4, 9)
            .unwrap()
            .and_hms_opt(12, 30, 45)
            .unwrap()
            .and_utc();
        assert_eq!(store.fmt_time(t), "2026-04-09T12:30:45Z");
    }

    #[tokio::test]
    async fn update_all_canonical_env_identity_preserves_other_env_fields() {
        let store = make_store("sqlite").await;
        crate::store::db::migrate(&store.pool, "sqlite")
            .await
            .expect("migrate");
        sqlx::query(
            r#"INSERT INTO accounts (
                email, token, device_id, canonical_env, canonical_prompt_env, canonical_process
            ) VALUES ($1, $2, $3, $4, $5, $6)"#,
        )
        .bind("user@example.com")
        .bind("token")
        .bind("device-1")
        .bind(r#"{"version":"2.1.185","version_base":"2.1.185","build_time":"old","platform":"linux"}"#)
        .bind("{}")
        .bind("{}")
        .execute(&store.pool)
        .await
        .expect("insert account");

        let profile = crate::service::version_profile::profile_for_key("2.1.173").unwrap();
        store
            .update_all_canonical_env_identity(&profile.identity)
            .await
            .expect("update identity");

        let raw: String = sqlx::query_scalar("SELECT canonical_env FROM accounts WHERE email=$1")
            .bind("user@example.com")
            .fetch_one(&store.pool)
            .await
            .expect("canonical_env");
        let env: serde_json::Value = serde_json::from_str(&raw).expect("env json");
        assert_eq!(env["version"], "2.1.173");
        assert_eq!(env["version_base"], "2.1.173");
        assert_eq!(env["build_time"], "2026-06-11T01:23:13Z");
        assert_eq!(
            env["node_version"],
            crate::service::version_profile::profile_for_key("2.1.173")
                .unwrap()
                .identity
                .stainless_runtime_version
        );
        assert_eq!(env["platform"], "linux");
    }
}
