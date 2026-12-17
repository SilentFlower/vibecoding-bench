//! 为 AGY V2 单独保存消息级扩展策略，保留 V1 和旧账号的系统词设置。
use sha2::{Digest, Sha256};
use sqlx::{AnyConnection, AnyPool};

const COLUMNS: [&str; 4] = [
    "agy_v2_preserve_client_context",
    "agy_keep_model_identity",
    "agy_keep_git_attribution",
    "agy_keep_token_budget",
];

/// 计算迁移源码的摘要。@return SHA256。
pub fn checksum() -> String {
    format!(
        "{:x}",
        Sha256::digest(include_bytes!("agy_client_extensions_schema.rs"))
    )
}

/// 为现有账号补列。@param connection 当前事务。@param driver 数据库驱动。@return 迁移结果。
pub async fn apply(connection: &mut AnyConnection, driver: &str) -> Result<(), sqlx::Error> {
    // 旧版用十五列位置写入回执。独立记录采用扩展策略的批次，随原回执到期清除。
    sqlx::query(
        "CREATE TABLE IF NOT EXISTS agy_tool_client_extensions (
            batch_key TEXT PRIMARY KEY NOT NULL REFERENCES agy_tool_receipts(batch_key) ON DELETE CASCADE,
            options INTEGER NOT NULL DEFAULT 0 CHECK(options BETWEEN 0 AND 7)
        )",
    )
    .execute(&mut *connection)
    .await?;
    for name in COLUMNS {
        let add = if driver == "sqlite" {
            let present: i64 = sqlx::query_scalar(
                "SELECT COUNT(*) FROM pragma_table_info('accounts') WHERE name=$1",
            )
            .bind(name)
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
            "ALTER TABLE accounts {add} {name} INTEGER NOT NULL DEFAULT 0 CHECK({name} IN (0,1))"
        ))
        .execute(&mut *connection)
        .await?;
    }
    if driver == "sqlite" {
        verify_connection(connection).await?;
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
        r#"SELECT COUNT(*) FROM pragma_table_info('accounts') WHERE name IN ($1, $2, $3, $4)
           AND type='INTEGER' AND "notnull"=1 AND dflt_value='0'
           AND EXISTS (SELECT 1 FROM pragma_table_info('agy_tool_client_extensions') WHERE name='batch_key' AND pk=1)
           AND EXISTS (SELECT 1 FROM pragma_table_info('agy_tool_client_extensions')
                       WHERE name='options' AND type='INTEGER' AND "notnull"=1 AND dflt_value='0')
           AND EXISTS (SELECT 1 FROM pragma_foreign_key_list('agy_tool_client_extensions')
                       WHERE "table"='agy_tool_receipts' AND "from"='batch_key' AND "to"='batch_key' AND on_delete='CASCADE')"#,
    )
    .bind(COLUMNS[0])
    .bind(COLUMNS[1])
    .bind(COLUMNS[2])
    .bind(COLUMNS[3])
    .fetch_one(&mut *connection)
    .await?;
    if valid != COLUMNS.len() as i64 {
        return Err(sqlx::Error::Protocol(
            "AGY V2 客户端扩展存储结构无效".into(),
        ));
    }
    Ok(())
}
