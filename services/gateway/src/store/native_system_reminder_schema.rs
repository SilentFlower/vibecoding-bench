//! 为原生 V1 账号登记独立的提醒位置，默认沿原有替换动作。
use sha2::{Digest, Sha256};
use sqlx::{AnyConnection, AnyPool};

const DEFINITION: &str = "native_system_prompt_as_user_reminder INTEGER NOT NULL DEFAULT 0 CHECK(native_system_prompt_as_user_reminder IN (0,1))";

/// 计算结构迁移源码摘要。@return SHA256。
pub(super) fn checksum() -> String {
    format!(
        "{:x}",
        Sha256::digest(include_bytes!("native_system_reminder_schema.rs"))
    )
}

/// 为双库账号补齐提醒位置。@param connection 当前事务。@param driver 数据库驱动。@return 迁移结果。
pub(super) async fn apply(connection: &mut AnyConnection, driver: &str) -> Result<(), sqlx::Error> {
    if driver != "sqlite" {
        sqlx::query(&format!(
            "ALTER TABLE accounts ADD COLUMN IF NOT EXISTS {DEFINITION}"
        ))
        .execute(&mut *connection)
        .await?;
        return Ok(());
    }
    let present: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM pragma_table_info('accounts') WHERE name='native_system_prompt_as_user_reminder'",
    )
    .fetch_one(&mut *connection)
    .await?;
    if present == 0 {
        sqlx::query(&format!("ALTER TABLE accounts ADD COLUMN {DEFINITION}"))
            .execute(&mut *connection)
            .await?;
    }
    verify_connection(connection).await
}

/// 核对已登记的 SQLite 账号列。@param pool 当前连接池。@return 结构核对结果。
pub(super) async fn verify(pool: &AnyPool) -> Result<(), sqlx::Error> {
    let mut connection = pool.acquire().await?;
    verify_connection(&mut connection).await
}

async fn verify_connection(connection: &mut AnyConnection) -> Result<(), sqlx::Error> {
    let valid: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM pragma_table_info('accounts') WHERE name='native_system_prompt_as_user_reminder' AND type='INTEGER' AND \"notnull\"=1 AND dflt_value='0'",
    )
    .fetch_one(connection)
    .await?;
    if valid != 1 {
        return Err(sqlx::Error::Protocol("账号 V1 提醒位置列定义无效".into()));
    }
    Ok(())
}
