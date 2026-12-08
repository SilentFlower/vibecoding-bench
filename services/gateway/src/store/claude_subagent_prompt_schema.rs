//! 为 Claude 账号保存独立的子代理提示位置。
use sha2::{Digest, Sha256};
use sqlx::{AnyConnection, AnyPool};

const DEFINITION: &str = "claude_subagent_prompt TEXT NOT NULL DEFAULT 'off' CHECK(claude_subagent_prompt IN ('off','system','user_reminder'))";

/// 计算迁移源码的摘要。@return SHA256。
pub fn checksum() -> String {
    format!(
        "{:x}",
        Sha256::digest(include_bytes!("claude_subagent_prompt_schema.rs"))
    )
}

/// 为现有账号补列。@param connection 当前事务。@param driver 数据库驱动。@return 迁移结果。
pub async fn apply(connection: &mut AnyConnection, driver: &str) -> Result<(), sqlx::Error> {
    if driver == "sqlite" {
        let present: i64 = sqlx::query_scalar(
            "SELECT COUNT(*) FROM pragma_table_info('accounts') WHERE name='claude_subagent_prompt'",
        )
        .fetch_one(&mut *connection)
        .await?;
        if present == 0 {
            sqlx::query(&format!("ALTER TABLE accounts ADD COLUMN {DEFINITION}"))
                .execute(&mut *connection)
                .await?;
        }
        verify_connection(connection).await?;
    } else {
        sqlx::query(&format!(
            "ALTER TABLE accounts ADD COLUMN IF NOT EXISTS {DEFINITION}"
        ))
        .execute(&mut *connection)
        .await?;
    }
    Ok(())
}

/// 核对 SQLite 中已登记的列。@param pool 当前连接池。@return 核验结果。
pub async fn verify(pool: &AnyPool) -> Result<(), sqlx::Error> {
    let mut connection = pool.acquire().await?;
    verify_connection(&mut connection).await
}

async fn verify_connection(connection: &mut AnyConnection) -> Result<(), sqlx::Error> {
    let valid: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM pragma_table_info('accounts') WHERE name='claude_subagent_prompt' AND type='TEXT' AND \"notnull\"=1 AND dflt_value='''off'''",
    )
    .fetch_one(&mut *connection)
    .await?;
    if valid != 1 {
        return Err(sqlx::Error::Protocol("Claude 子代理提示列定义无效".into()));
    }
    Ok(())
}
