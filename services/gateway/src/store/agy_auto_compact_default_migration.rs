//! 将既有未配置阈值的 AGY 账号一次性升级为默认 100%，避免原厂提前远程压缩击穿客户端 1M 前缀缓存。
//! 保留账号清空恢复原厂默认的能力：SQLite 经事务内台账条件单次执行，PostgreSQL 经同表幂等标记单次执行。
use sha2::{Digest, Sha256};
use sqlx::AnyConnection;

const DEFAULT_OVERRIDE: &str = "100%";
const MIGRATION_ID: &str = "gateway.agy-auto-compact-default.31";
const MIGRATION_VERSION: i64 = 31;

/// 计算迁移源码的摘要。@return SHA256。
pub fn checksum() -> String {
    format!(
        "{:x}",
        Sha256::digest(include_bytes!("agy_auto_compact_default_migration.rs"))
    )
}

/// 将既有留空的 AGY 账号一次性升级为 `100%`，保留自定义阈值及非 AGY 账号不变。
/// @param connection 当前迁移事务。
/// @param driver 数据库驱动（`sqlite` 或 `postgres`）。
/// @return 迁移结果。
pub async fn apply(connection: &mut AnyConnection, driver: &str) -> Result<(), sqlx::Error> {
    if driver != "sqlite" {
        // PostgreSQL 初始化在每次启动时重跑全部迁移，需先以台账表登记单次执行标记，
        // 确保管理员后续手动清空（恢复原厂默认）不会在下次重启时被重新刷回 100%。
        sqlx::query(
            "CREATE TABLE IF NOT EXISTS system_schema_migrations (\
             migration_id TEXT PRIMARY KEY,\
             version INTEGER NOT NULL UNIQUE,\
             checksum TEXT NOT NULL,\
             applied_at TEXT NOT NULL,\
             operation_id TEXT NOT NULL)",
        )
        .execute(&mut *connection)
        .await?;
        let inserted = sqlx::query(
            "INSERT INTO system_schema_migrations \
             (migration_id, version, checksum, applied_at, operation_id) \
             VALUES ($1, $2, $3, 'postgres', 'postgres') \
             ON CONFLICT(migration_id) DO NOTHING",
        )
        .bind(MIGRATION_ID)
        .bind(MIGRATION_VERSION)
        .bind(checksum())
        .execute(&mut *connection)
        .await?;
        if inserted.rows_affected() == 0 {
            return Ok(());
        }
        sqlx::query(
            "UPDATE accounts SET agy_auto_compact_override = $1 \
             WHERE platform = 'antigravity' AND agy_auto_compact_override = ''",
        )
        .bind(DEFAULT_OVERRIDE)
        .execute(&mut *connection)
        .await?;
        return Ok(());
    }
    // SQLite 计划在事务外生成；将 NOT EXISTS 判定与 UPDATE 合并为本事务首条写语句，
    // 防止两个并发启动进程同时从 v30 升级时后提交事务再次覆盖期间显式清空的账号阈值。
    sqlx::query(
        "UPDATE accounts SET agy_auto_compact_override = $1 \
         WHERE platform = 'antigravity' AND agy_auto_compact_override = '' \
         AND NOT EXISTS (\
             SELECT 1 FROM system_schema_migrations WHERE migration_id = $2\
         )",
    )
    .bind(DEFAULT_OVERRIDE)
    .bind(MIGRATION_ID)
    .execute(&mut *connection)
    .await?;
    Ok(())
}
