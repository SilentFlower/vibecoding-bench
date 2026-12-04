//! V2 上游池的持久成员、真实会话绑定及原轮引用。
use sha2::{Digest, Sha256};
use sqlx::{AnyConnection, AnyPool};

/// 返回追加迁移定义摘要。@return SHA-256。
pub(super) fn checksum() -> String {
    format!(
        "{:x}",
        Sha256::digest(include_bytes!("tui_session_pool_schema.rs"))
    )
}

/// 在现有事务内创建双库通用结构。@param connection 当前事务。@return 迁移结果。
pub(super) async fn apply(connection: &mut AnyConnection) -> Result<(), sqlx::Error> {
    for statement in [
        "CREATE TABLE IF NOT EXISTS tui_upstream_pool_accounts (
            account_id BIGINT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
            revision BIGINT NOT NULL DEFAULT 0)",
        "CREATE TABLE IF NOT EXISTS tui_upstream_pool_members (
            account_id BIGINT NOT NULL REFERENCES tui_upstream_pool_accounts(account_id) ON DELETE CASCADE,
            session_id TEXT NOT NULL, last_seen_ms BIGINT NOT NULL,
            PRIMARY KEY(account_id,session_id))",
        "CREATE TABLE IF NOT EXISTS tui_upstream_pool_bindings (
            id TEXT PRIMARY KEY, account_id BIGINT NOT NULL,
            principal_id BIGINT NOT NULL, scope TEXT NOT NULL, real_session_id TEXT NOT NULL,
            upstream_session_id TEXT NOT NULL, last_seen_ms BIGINT NOT NULL,
            protected_until_ms BIGINT NOT NULL,
            UNIQUE(account_id,principal_id,scope),
            FOREIGN KEY(account_id,upstream_session_id)
                REFERENCES tui_upstream_pool_members(account_id,session_id) ON DELETE CASCADE)",
        "CREATE INDEX IF NOT EXISTS tui_upstream_pool_real ON tui_upstream_pool_bindings(account_id,real_session_id)",
        "CREATE INDEX IF NOT EXISTS tui_upstream_pool_member_binding ON tui_upstream_pool_bindings(account_id,upstream_session_id)",
        "CREATE TABLE IF NOT EXISTS tui_upstream_pool_turns (
            turn_id TEXT PRIMARY KEY REFERENCES tui_native_turns(id) ON DELETE CASCADE,
            binding_id TEXT NOT NULL REFERENCES tui_upstream_pool_bindings(id) ON DELETE CASCADE,
            protected_until_ms BIGINT NOT NULL DEFAULT 0)",
        "CREATE INDEX IF NOT EXISTS tui_upstream_pool_turn_binding ON tui_upstream_pool_turns(binding_id)",
    ] {
        sqlx::query(statement).execute(&mut *connection).await?;
    }
    Ok(())
}

/// 核对 SQLite 的字段、复合归属和删除级联。@param pool 当前数据库。@return 核验结果。
pub(super) async fn verify(pool: &AnyPool) -> Result<(), sqlx::Error> {
    for statement in [
        "SELECT account_id,revision FROM tui_upstream_pool_accounts LIMIT 0",
        "SELECT account_id,session_id,last_seen_ms FROM tui_upstream_pool_members LIMIT 0",
        "SELECT id,account_id,principal_id,scope,real_session_id,upstream_session_id,last_seen_ms,protected_until_ms FROM tui_upstream_pool_bindings LIMIT 0",
        "SELECT turn_id,binding_id,protected_until_ms FROM tui_upstream_pool_turns LIMIT 0",
    ] {
        sqlx::query(statement).execute(pool).await?;
    }
    for (table, owner, expected) in [
        ("tui_upstream_pool_accounts", "accounts", 1_i64),
        ("tui_upstream_pool_members", "tui_upstream_pool_accounts", 1),
        ("tui_upstream_pool_bindings", "tui_upstream_pool_members", 2),
        ("tui_upstream_pool_turns", "tui_native_turns", 1),
        ("tui_upstream_pool_turns", "tui_upstream_pool_bindings", 1),
    ] {
        let count: i64 = sqlx::query_scalar(
            "SELECT COUNT(*) FROM pragma_foreign_key_list($1) WHERE \"table\"=$2 AND on_delete='CASCADE'",
        ).bind(table).bind(owner).fetch_one(pool).await?;
        if count != expected {
            return Err(sqlx::Error::Protocol("V2 上游池归属约束无效".into()));
        }
    }
    for (table, primary) in [
        ("tui_upstream_pool_accounts", "account_id"),
        ("tui_upstream_pool_members", "account_id,session_id"),
        ("tui_upstream_pool_bindings", "id"),
        ("tui_upstream_pool_turns", "turn_id"),
    ] {
        let actual: Option<String> = sqlx::query_scalar(
            "SELECT group_concat(name,',') FROM (SELECT name FROM pragma_table_info($1) WHERE pk>0 ORDER BY pk)",
        ).bind(table).fetch_one(pool).await?;
        if actual.as_deref() != Some(primary) {
            return Err(sqlx::Error::Protocol("V2 上游池主键约束无效".into()));
        }
    }
    Ok(())
}
