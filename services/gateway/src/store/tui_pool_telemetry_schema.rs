//! 让旧运行绑定在退场期间继续服务原工具，事件可以独立改回客户端身份。
use sha2::{Digest, Sha256};
use sqlx::{AnyConnection, AnyPool};

const DEFINITION: &str = "telemetry_retired_before_ms BIGINT NOT NULL DEFAULT 0";

/// 计算本次结构迁移定义摘要。@return SHA-256。
pub(super) fn checksum() -> String {
    format!(
        "{:x}",
        Sha256::digest(include_bytes!("tui_pool_telemetry_schema.rs"))
    )
}

/// 为双库绑定加事件退场标记。@param connection 当前事务。@param driver 库类型。
/// @return 新旧绑定共同可用的结构核验结果。
pub(super) async fn apply(connection: &mut AnyConnection, driver: &str) -> Result<(), sqlx::Error> {
    if driver != "sqlite" {
        sqlx::query(&format!(
            "ALTER TABLE tui_upstream_pool_bindings ADD COLUMN IF NOT EXISTS {DEFINITION}"
        ))
        .execute(connection)
        .await?;
        return Ok(());
    }
    let present: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM pragma_table_info('tui_upstream_pool_bindings') WHERE name='telemetry_retired_before_ms'",
    )
    .fetch_one(&mut *connection)
    .await?;
    if present == 0 {
        sqlx::query(&format!(
            "ALTER TABLE tui_upstream_pool_bindings ADD COLUMN {DEFINITION}"
        ))
        .execute(&mut *connection)
        .await?;
    }
    verify_connection(connection).await
}

/// 核对已登记的 SQLite 事件列。@param pool 当前数据库。@return 列定义核对结果。
pub(super) async fn verify(pool: &AnyPool) -> Result<(), sqlx::Error> {
    let mut connection = pool.acquire().await?;
    verify_connection(&mut connection).await
}

async fn verify_connection(connection: &mut AnyConnection) -> Result<(), sqlx::Error> {
    let valid: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM pragma_table_info('tui_upstream_pool_bindings')
         WHERE name='telemetry_retired_before_ms' AND type='BIGINT' AND \"notnull\"=1 AND dflt_value='0'",
    )
    .fetch_one(connection)
    .await?;
    if valid != 1 {
        return Err(sqlx::Error::Protocol("V2 事件退场列定义无效".into()));
    }
    Ok(())
}
