//! 为各账号追加缺省关闭的客户端系统提示词覆盖项。
use sha2::{Digest, Sha256};
use sqlx::{AnyConnection, AnyPool};

const DEFINITION: &str = "ignore_client_system_prompt INTEGER NOT NULL DEFAULT 0 CHECK(ignore_client_system_prompt IN (0,1))";

/// 计算此次迁移的源码摘要。@return SHA256。
pub fn checksum() -> String {
    format!(
        "{:x}",
        Sha256::digest(include_bytes!("account_system_prompt_schema.rs"))
    )
}

/// 幂等追加双库账号列。@param connection 当前事务。@param driver 数据库驱动。@return 迁移结果。
pub async fn apply(connection: &mut AnyConnection, driver: &str) -> Result<(), sqlx::Error> {
    if driver != "sqlite" {
        sqlx::query(&format!(
            "ALTER TABLE accounts ADD COLUMN IF NOT EXISTS {DEFINITION}"
        ))
        .execute(&mut *connection)
        .await?;
        return Ok(());
    }
    let present: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM pragma_table_info('accounts') WHERE name='ignore_client_system_prompt'",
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

/// 核对已登记的 SQLite 账号列。@param pool 当前连接池。@return 结构校验结果。
pub async fn verify(pool: &AnyPool) -> Result<(), sqlx::Error> {
    let mut connection = pool.acquire().await?;
    verify_connection(&mut connection).await
}

async fn verify_connection(connection: &mut AnyConnection) -> Result<(), sqlx::Error> {
    let valid: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM pragma_table_info('accounts') WHERE name='ignore_client_system_prompt' AND type='INTEGER' AND \"notnull\"=1 AND dflt_value='0'",
    )
    .fetch_one(&mut *connection)
    .await?;
    if valid != 1 {
        return Err(sqlx::Error::Protocol(
            "账号系统提示词覆盖列定义无效".into(),
        ));
    }
    Ok(())
}
