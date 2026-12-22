//! 为 V2 账号追加可空 CLI 版本覆盖列与兼容清理触发器，支持在不修改冻结迁移 #19 的前提下灰度启用 2.1.354。
use sha2::{Digest, Sha256};
use sqlx::{AnyConnection, AnyPool};

const DEFINITION: &str = "tui_cli_version_override TEXT DEFAULT NULL CHECK(tui_cli_version_override IS NULL OR (LENGTH(tui_cli_version_override) BETWEEN 5 AND 64))";
const TRIGGER_NAME: &str = "accounts_clear_tui_cli_version_override";
// 当回滚后的旧网关修改基础列 tui_cli_version 且未触碰覆盖列时，自动持久化清空残留覆盖值，
// 防止管理员经旧网关切 293 再切回 321、重升新网关后误恢复为 2.1.354。
const SQLITE_TRIGGER: &str = "CREATE TRIGGER IF NOT EXISTS accounts_clear_tui_cli_version_override \
AFTER UPDATE OF tui_cli_version ON accounts \
WHEN NEW.tui_cli_version != OLD.tui_cli_version \
  AND NEW.tui_cli_version_override IS OLD.tui_cli_version_override \
  AND NEW.tui_cli_version_override IS NOT NULL \
BEGIN \
  UPDATE accounts SET tui_cli_version_override = NULL WHERE id = NEW.id; \
END";
const PG_TRIGGER_FN: &str = "CREATE OR REPLACE FUNCTION accounts_clear_tui_cli_version_override_fn() \
RETURNS TRIGGER AS $$ \
BEGIN \
  IF NEW.tui_cli_version IS DISTINCT FROM OLD.tui_cli_version \
     AND NEW.tui_cli_version_override IS NOT DISTINCT FROM OLD.tui_cli_version_override \
     AND NEW.tui_cli_version_override IS NOT NULL THEN \
    NEW.tui_cli_version_override := NULL; \
  END IF; \
  RETURN NEW; \
END; \
$$ LANGUAGE plpgsql";
const PG_DROP_TRIGGER: &str = "DROP TRIGGER IF EXISTS accounts_clear_tui_cli_version_override ON accounts";
const PG_CREATE_TRIGGER: &str = "CREATE TRIGGER accounts_clear_tui_cli_version_override \
BEFORE UPDATE OF tui_cli_version ON accounts \
FOR EACH ROW EXECUTE FUNCTION accounts_clear_tui_cli_version_override_fn()";

/// 计算本次结构迁移的完整源码摘要。@return SHA256。
pub fn checksum() -> String {
    format!(
        "{:x}",
        Sha256::digest(include_bytes!("tui_cli_version_354_schema.rs"))
    )
}

/// 为双库账号表幂等追加 V2 CLI 版本覆盖列与旧网关写回清理触发器。
/// @param connection 当前事务。@param driver 数据库驱动。@return 写入及结构校验结果。
pub async fn apply(connection: &mut AnyConnection, driver: &str) -> Result<(), sqlx::Error> {
    if driver != "sqlite" {
        sqlx::query(&format!(
            "ALTER TABLE accounts ADD COLUMN IF NOT EXISTS {DEFINITION}"
        ))
        .execute(&mut *connection)
        .await?;
        sqlx::query(PG_TRIGGER_FN).execute(&mut *connection).await?;
        sqlx::query(PG_DROP_TRIGGER)
            .execute(&mut *connection)
            .await?;
        sqlx::query(PG_CREATE_TRIGGER)
            .execute(&mut *connection)
            .await?;
        return Ok(());
    }
    let present: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM pragma_table_info('accounts') WHERE name='tui_cli_version_override'",
    )
    .fetch_one(&mut *connection)
    .await?;
    if present == 0 {
        sqlx::query(&format!("ALTER TABLE accounts ADD COLUMN {DEFINITION}"))
            .execute(&mut *connection)
            .await?;
    }
    sqlx::query(SQLITE_TRIGGER)
        .execute(&mut *connection)
        .await?;
    verify_connection(connection).await
}

/// 核对已经登记的 SQLite 结构与触发器。@param pool 当前数据库连接池。@return 核对结果。
pub async fn verify(pool: &AnyPool) -> Result<(), sqlx::Error> {
    let mut connection = pool.acquire().await?;
    verify_connection(&mut connection).await
}

async fn verify_connection(connection: &mut AnyConnection) -> Result<(), sqlx::Error> {
    let valid: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM pragma_table_info('accounts') WHERE name='tui_cli_version_override' AND type='TEXT' AND \"notnull\"=0 AND (dflt_value IS NULL OR UPPER(dflt_value)='NULL')",
    )
    .fetch_one(&mut *connection)
    .await?;
    let trigger_present: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name=$1 AND tbl_name='accounts'",
    )
    .bind(TRIGGER_NAME)
    .fetch_one(&mut *connection)
    .await?;
    if valid != 1 || trigger_present != 1 {
        return Err(sqlx::Error::Protocol(
            "账号 V2 CLI 版本覆盖列或清理触发器定义无效".into(),
        ));
    }
    Ok(())
}
