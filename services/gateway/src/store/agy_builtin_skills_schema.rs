//! 为 AGY V2 客户端扩展增加 Claude Code 内置辅助技能保留开关，保持旧版回退兼容。
use sha2::{Digest, Sha256};
use sqlx::{AnyConnection, AnyPool};

const ACCOUNT_COLUMN: &str = "agy_keep_builtin_claude_skills";
const RECEIPT_COLUMN: &str = "builtin_claude_skills";

/// 计算迁移源码的摘要。@return SHA256。
pub fn checksum() -> String {
    format!(
        "{:x}",
        Sha256::digest(include_bytes!("agy_builtin_skills_schema.rs"))
    )
}

/// 为账号表与工具扩展回执表补列，不修改第 29 版既有的位图约束。
/// @param connection 当前事务。@param driver 数据库驱动。@return 迁移结果。
pub async fn apply(connection: &mut AnyConnection, driver: &str) -> Result<(), sqlx::Error> {
    for (table, column) in [
        ("accounts", ACCOUNT_COLUMN),
        ("agy_tool_client_extensions", RECEIPT_COLUMN),
    ] {
        let add = if driver == "sqlite" {
            let present: i64 = sqlx::query_scalar(&format!(
                "SELECT COUNT(*) FROM pragma_table_info('{table}') WHERE name=$1"
            ))
            .bind(column)
            .fetch_one(&mut *connection)
            .await?;
            if present != 0 {
                continue;
            }
            "ADD COLUMN"
        } else {
            "ADD COLUMN IF NOT EXISTS"
        };
        sqlx::query(&format!(
            "ALTER TABLE {table} {add} {column} INTEGER NOT NULL DEFAULT 0 CHECK({column} IN (0,1))"
        ))
        .execute(&mut *connection)
        .await?;
    }
    if driver == "sqlite" {
        verify_connection(connection).await?;
    }
    Ok(())
}

/// 核对 SQLite 中第 30 版已登记的两列结构。@param pool 当前连接池。@return 核验结果。
pub async fn verify(pool: &AnyPool) -> Result<(), sqlx::Error> {
    let mut connection = pool.acquire().await?;
    verify_connection(&mut connection).await
}

async fn verify_connection(connection: &mut AnyConnection) -> Result<(), sqlx::Error> {
    let valid: i64 = sqlx::query_scalar(
        r#"SELECT (
               SELECT COUNT(*) FROM pragma_table_info('accounts')
               WHERE name=$1 AND type='INTEGER' AND "notnull"=1 AND dflt_value='0'
           ) + (
               SELECT COUNT(*) FROM pragma_table_info('agy_tool_client_extensions')
               WHERE name=$2 AND type='INTEGER' AND "notnull"=1 AND dflt_value='0'
           )"#,
    )
    .bind(ACCOUNT_COLUMN)
    .bind(RECEIPT_COLUMN)
    .fetch_one(&mut *connection)
    .await?;
    if valid != 2 {
        return Err(sqlx::Error::Protocol(
            "AGY V2 内置技能过滤存储结构无效".into(),
        ));
    }
    Ok(())
}
