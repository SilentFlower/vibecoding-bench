//! 将进度提示从客户端系统词的位置设置中独立出来。
use sha2::{Digest, Sha256};
use sqlx::{AnyConnection, AnyPool};

const DEFINITION: &str = "agy_progress_prompt TEXT NOT NULL DEFAULT 'off' CHECK(agy_progress_prompt IN ('off','system','user_reminder'))";

/// 计算此次迁移的源码摘要。@return SHA256。
pub fn checksum() -> String {
    format!(
        "{:x}",
        Sha256::digest(include_bytes!("agy_progress_prompt_schema.rs"))
    )
}

/// 首次追加账号列并迁移旧的进度提示。@param connection 当前事务。@param driver 数据库驱动。@return 迁移结果。
pub async fn apply(connection: &mut AnyConnection, driver: &str) -> Result<(), sqlx::Error> {
    let sqlite = driver == "sqlite";
    let presence = if sqlite {
        "SELECT COUNT(*) FROM pragma_table_info('accounts') WHERE name='agy_progress_prompt'"
    } else {
        "SELECT COUNT(*) FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='accounts' AND column_name='agy_progress_prompt'"
    };
    let present: i64 = sqlx::query_scalar(presence)
        .fetch_one(&mut *connection)
        .await?;
    if present == 0 {
        sqlx::query(&format!("ALTER TABLE accounts ADD COLUMN {DEFINITION}"))
            .execute(&mut *connection)
            .await?;
        // 旧规则只在客户端系统词放入用户提醒时提供进度提示。
        sqlx::query("UPDATE accounts SET agy_progress_prompt='system' WHERE platform='antigravity' AND agy_system_prompt_as_user_reminder=1 AND ignore_client_system_prompt=0")
            .execute(&mut *connection)
            .await?;
    }
    if sqlite {
        verify_connection(connection).await?;
    }
    Ok(())
}

/// 核对登记后的 SQLite 账号列。@param pool 当前连接池。@return 结构校验结果。
pub async fn verify(pool: &AnyPool) -> Result<(), sqlx::Error> {
    let mut connection = pool.acquire().await?;
    verify_connection(&mut connection).await
}

async fn verify_connection(connection: &mut AnyConnection) -> Result<(), sqlx::Error> {
    let valid: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM pragma_table_info('accounts') WHERE name='agy_progress_prompt' AND type='TEXT' AND \"notnull\"=1 AND dflt_value='''off'''",
    )
    .fetch_one(&mut *connection)
    .await?;
    if valid != 1 {
        return Err(sqlx::Error::Protocol("AGY 进度提示列定义无效".into()));
    }
    Ok(())
}
