//! 给每次已提交的 AGY 工具回填保存输入边界。独立建表保留旧版回执的十五列写入约定。
use sha2::{Digest, Sha256};
use sqlx::{AnyConnection, AnyPool};

/// 计算冻结迁移定义的摘要。@return SHA-256。
pub fn checksum() -> String {
    format!(
        "{:x}",
        Sha256::digest(include_bytes!("agy_tool_input_schema.rs"))
    )
}

/// 在既有回执之后建立证明表。@param connection 当前迁移事务。@return 建表结果。
pub async fn apply(connection: &mut AnyConnection) -> Result<(), sqlx::Error> {
    // 未发送时可能归还上一次尝试。以尝试区分证明，随父回执过期清理，不保存原文或媒体。
    sqlx::query(
        "CREATE TABLE IF NOT EXISTS agy_tool_input_proofs (
            batch_key TEXT NOT NULL REFERENCES agy_tool_receipts(batch_key) ON DELETE CASCADE,
            attempt_id TEXT NOT NULL, part_count BIGINT NOT NULL, input_digest TEXT NOT NULL,
            PRIMARY KEY(batch_key, attempt_id)
        )",
    )
    .execute(&mut *connection)
    .await?;
    // 同一请求在不同网关恰好选中不同系统词策略时，由稳定请求别名裁决唯一赢家。
    // 原工具调用 ID 别名可能重复，仍按原规则处理。
    sqlx::query(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_agy_tool_followup_request
         ON agy_tool_receipts(call_key) WHERE substr(call_key,1,4)='tui:'",
    )
    .execute(connection)
    .await?;
    Ok(())
}

/// 核对 SQLite 的证明归属和清理规则。@param pool 迁移连接池。@return 核验结果。
pub async fn verify(pool: &AnyPool) -> Result<(), sqlx::Error> {
    let valid: i64 = sqlx::query_scalar(
        r#"SELECT COUNT(*) FROM pragma_table_info('agy_tool_input_proofs')
           WHERE ((name='batch_key' AND pk=1) OR (name='attempt_id' AND pk=2)
                  OR name IN ('part_count','input_digest'))
             AND EXISTS (SELECT 1 FROM pragma_foreign_key_list('agy_tool_input_proofs')
                         WHERE "table"='agy_tool_receipts' AND "from"='batch_key'
                           AND "to"='batch_key' AND on_delete='CASCADE')
             AND EXISTS (SELECT 1 FROM pragma_index_list('agy_tool_receipts')
                         WHERE name='idx_agy_tool_followup_request' AND "unique"=1 AND partial=1)"#,
    )
    .fetch_one(pool)
    .await?;
    if valid != 4 {
        return Err(sqlx::Error::Protocol("AGY 工具输入证明结构无效".into()));
    }
    Ok(())
}
