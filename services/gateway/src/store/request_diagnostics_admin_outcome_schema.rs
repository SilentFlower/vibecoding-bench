//! 为请求诊断表物化管理端展示结果并建立覆盖与末次尝试索引，消除全表 JSON 解析扫描。
use serde_json::Value;
use sha2::{Digest, Sha256};
use sqlx::{AnyConnection, AnyPool, Row};

const COLUMN_DEFINITION: &str = "admin_outcome TEXT NOT NULL DEFAULT ''";
const SQLITE_BACKFILL_BATCH: i64 = 1000;
const ATTEMPTS_LATEST_INDEX: (&str, &str) = (
    "request_diagnostic_attempts_latest",
    "CREATE INDEX IF NOT EXISTS request_diagnostic_attempts_latest ON request_diagnostic_attempts(request_id,ordinal DESC,attempt_id DESC)",
);
const DIAGNOSTICS_INDEXES: [(&str, &str); 2] = [
    (
        "request_diagnostics_time_admin_outcome",
        "CREATE INDEX IF NOT EXISTS request_diagnostics_time_admin_outcome ON request_diagnostics(started_at,admin_outcome,request_id)",
    ),
    (
        "request_diagnostics_admin_outcome_time",
        "CREATE INDEX IF NOT EXISTS request_diagnostics_admin_outcome_time ON request_diagnostics(admin_outcome,started_at,request_id)",
    ),
];

/// 计算迁移源码摘要。@return SHA256。
pub fn checksum() -> String {
    format!(
        "{:x}",
        Sha256::digest(include_bytes!(
            "request_diagnostics_admin_outcome_schema.rs"
        ))
    )
}

/// 按持久摘要与末次尝试核定管理端展示结果。
/// @param outcome 根请求原始结果。
/// @param platform 根请求平台。
/// @param finished_at 根请求结束时刻。
/// @param root_json 根请求摘要 JSON。
/// @param last_attempt 末次尝试的序号、结束时刻与摘要 JSON。
/// @return 可直接索引的管理端展示结果。
pub fn resolve_admin_outcome(
    outcome: &str,
    platform: Option<&str>,
    finished_at: Option<&str>,
    root_json: &str,
    last_attempt: Option<(i64, Option<&str>, &str)>,
) -> String {
    if outcome != "incomplete" || platform != Some("antigravity") || finished_at.is_none() {
        return outcome.to_owned();
    }
    let Some((last_ordinal, Some(_), attempt_json)) = last_attempt else {
        return outcome.to_owned();
    };
    let (Ok(root), Ok(attempt)) = (
        serde_json::from_str::<Value>(root_json),
        serde_json::from_str::<Value>(attempt_json),
    ) else {
        return outcome.to_owned();
    };
    if is_verified_agy_tui_completion(&root, &attempt, last_ordinal) {
        "completed".to_owned()
    } else {
        outcome.to_owned()
    }
}

fn is_verified_agy_tui_completion(root: &Value, attempt: &Value, last_ordinal: i64) -> bool {
    let Some(ctx) = attempt.get("context").and_then(Value::as_object) else {
        return false;
    };
    if root.get("attempt_count").and_then(Value::as_i64) != Some(last_ordinal)
        || root.get("status_code").and_then(Value::as_u64) != Some(200)
        || root.get("error_stage").and_then(Value::as_str) != Some("native_control")
        || attempt.get("outcome").and_then(Value::as_str) != Some("incomplete")
        || attempt.get("error_stage").and_then(Value::as_str) != Some("native_control")
        || attempt.get("status_code").and_then(Value::as_u64) != Some(200)
        || !attempt.get("error_type").is_none_or(Value::is_null)
        || !attempt.get("first_output_ms").is_some_and(|v| !v.is_null())
        || !attempt.get("stop_reason").is_none_or(Value::is_null)
        || ctx.get("platform").and_then(Value::as_str) != Some("antigravity")
        || ctx.get("kernel").and_then(Value::as_str) != Some("agy_tui")
        || ctx.get("agy_protocol_version").and_then(Value::as_u64) != Some(2)
        || ctx.get("control_state").and_then(Value::as_str) != Some("completed")
        || !ctx
            .get("control_observed_at")
            .and_then(Value::as_str)
            .is_some_and(|s| !s.is_empty())
        || !ctx.get("control_error_code").is_none_or(Value::is_null)
        || !ctx.get("control_error_detail").is_none_or(Value::is_null)
        || !ctx.get("observed_control_http_status").is_none_or(|v| {
            v.is_null()
                || v.as_u64()
                    .is_some_and(|status| (200..=299).contains(&status))
        })
        || !ctx
            .get("tool_turn")
            .and_then(|v| v.get("state"))
            .is_none_or(|v| {
                v.is_null()
                    || v.as_str()
                        .is_some_and(|state| matches!(state, "completed" | "continuation"))
            })
    {
        return false;
    }
    if ctx
        .get("tui_completed_without_stop")
        .and_then(Value::as_bool)
        == Some(true)
    {
        return true;
    }
    if !ctx
        .get("tui_completed_without_stop")
        .is_none_or(Value::is_null)
        || ctx.get("kernel_version").and_then(Value::as_str) != Some("1.5.20")
        || !ctx
            .get("submitted_model")
            .and_then(Value::as_str)
            .is_some_and(|s| !s.is_empty())
        || ctx
            .get("usage")
            .and_then(|u| u.get("source"))
            .and_then(Value::as_str)
            != Some("gemini_usage_metadata")
    {
        return false;
    }
    let Some(env_id) = ctx.get("environment_id").and_then(Value::as_str) else {
        return false;
    };
    let Some(exec_env_id) = attempt
        .pointer("/execution_location/environment_id")
        .and_then(Value::as_str)
    else {
        return false;
    };
    let stripped = env_id.replace('-', "");
    stripped.len() == 32
        && stripped.eq_ignore_ascii_case(&exec_env_id.replace('-', ""))
        && ctx.get("environment_generation").and_then(Value::as_u64).is_some()
        && ctx.get("environment_generation") == attempt.pointer("/execution_location/generation")
}

/// 添加展示结果列、回填存量数据并创建查询索引。
/// @param connection 当前事务。
/// @param driver 数据库驱动。
/// @return 迁移结果。
pub async fn apply(connection: &mut AnyConnection, driver: &str) -> Result<(), sqlx::Error> {
    if driver == "sqlite" {
        let present: i64 = sqlx::query_scalar(
            "SELECT COUNT(*) FROM pragma_table_info('request_diagnostics') WHERE name='admin_outcome'",
        )
        .fetch_one(&mut *connection)
        .await?;
        if present == 0 {
            sqlx::query(&format!(
                "ALTER TABLE request_diagnostics ADD COLUMN {COLUMN_DEFINITION}"
            ))
            .execute(&mut *connection)
            .await?;
        }
    } else {
        sqlx::query(&format!(
            "ALTER TABLE request_diagnostics ADD COLUMN IF NOT EXISTS {COLUMN_DEFINITION}"
        ))
        .execute(&mut *connection)
        .await?;
    }
    // 先建末次尝试索引加速回填查询，待全表回填后再建请求诊断两张索引，避免先建空索引又整表重索引。
    sqlx::query(ATTEMPTS_LATEST_INDEX.1)
        .execute(&mut *connection)
        .await?;
    backfill_for_driver(connection, driver).await?;
    for (_, sql) in DIAGNOSTICS_INDEXES {
        sqlx::query(sql).execute(&mut *connection).await?;
    }
    if driver == "sqlite" {
        verify_connection(connection).await?;
    }
    Ok(())
}

/// 幂等回填 SQLite 尚未写入 `admin_outcome` 的历史或回滚期间记录。
/// @param connection 当前事务。
/// @return 回填结果。
pub async fn backfill(connection: &mut AnyConnection) -> Result<(), sqlx::Error> {
    backfill_for_driver(connection, "sqlite").await
}

async fn backfill_for_driver(
    connection: &mut AnyConnection,
    driver: &str,
) -> Result<(), sqlx::Error> {
    let pending: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM (SELECT 1 FROM request_diagnostics WHERE admin_outcome='' LIMIT 1) AS pending",
    )
    .fetch_one(&mut *connection)
    .await?;
    if pending == 0 {
        return Ok(());
    }
    if driver == "sqlite" {
        // 离线迁移容器 /tmp 仅 64 MiB，按 rowid 分批更新控制事务内 statement journal 峰值。
        let mut last_rowid: i64 = 0;
        loop {
            let next_rowid: i64 = sqlx::query_scalar(
                "SELECT COALESCE(MAX(rowid),0) FROM (
                     SELECT rowid FROM request_diagnostics
                     WHERE rowid>$1 AND admin_outcome=''
                       AND NOT (outcome='incomplete' AND COALESCE(platform,'')='antigravity')
                     ORDER BY rowid LIMIT $2
                 )",
            )
            .bind(last_rowid)
            .bind(SQLITE_BACKFILL_BATCH)
            .fetch_one(&mut *connection)
            .await?;
            if next_rowid <= last_rowid {
                break;
            }
            sqlx::query(
                "UPDATE request_diagnostics SET admin_outcome=outcome
                 WHERE rowid>$1 AND rowid<=$2 AND admin_outcome=''
                   AND NOT (outcome='incomplete' AND COALESCE(platform,'')='antigravity')",
            )
            .bind(last_rowid)
            .bind(next_rowid)
            .execute(&mut *connection)
            .await?;
            last_rowid = next_rowid;
        }
    } else {
        sqlx::query(
            "UPDATE request_diagnostics SET admin_outcome=outcome
             WHERE admin_outcome='' AND NOT (outcome='incomplete' AND COALESCE(platform,'')='antigravity')",
        )
        .execute(&mut *connection)
        .await?;
    }
    let rows = sqlx::query(
        "SELECT r.request_id,r.outcome,COALESCE(r.platform,'') AS platform,COALESCE(r.finished_at,'') AS finished_at,r.summary_json,
                COALESCE(d.ordinal,0) AS last_ordinal,COALESCE(d.finished_at,'') AS last_finished_at,COALESCE(d.summary_json,'') AS last_attempt
         FROM request_diagnostics r LEFT JOIN request_diagnostic_attempts d ON d.attempt_id=(
             SELECT latest.attempt_id FROM request_diagnostic_attempts latest
             WHERE latest.request_id=r.request_id ORDER BY latest.ordinal DESC,latest.attempt_id DESC LIMIT 1)
         WHERE r.admin_outcome=''",
    )
    .fetch_all(&mut *connection)
    .await?;
    if rows.is_empty() {
        return Ok(());
    }
    let mut completed_ids = Vec::new();
    let mut remaining_ids = Vec::new();
    for row in rows {
        let request_id: String = row.try_get("request_id")?;
        let outcome: String = row.try_get("outcome")?;
        let platform: String = row.try_get("platform")?;
        let finished_at: String = row.try_get("finished_at")?;
        let root_json: String = row.try_get("summary_json")?;
        let last_ordinal: i64 = row.try_get("last_ordinal")?;
        let last_finished_at: String = row.try_get("last_finished_at")?;
        let last_attempt: String = row.try_get("last_attempt")?;
        let resolved = resolve_admin_outcome(
            &outcome,
            (!platform.is_empty()).then_some(platform.as_str()),
            (!finished_at.is_empty()).then_some(finished_at.as_str()),
            &root_json,
            (!last_attempt.is_empty()).then_some((
                last_ordinal,
                (!last_finished_at.is_empty()).then_some(last_finished_at.as_str()),
                last_attempt.as_str(),
            )),
        );
        if resolved == "completed" {
            completed_ids.push(request_id);
        } else {
            remaining_ids.push(request_id);
        }
    }
    update_admin_outcome_chunks(connection, &completed_ids, true).await?;
    update_admin_outcome_chunks(connection, &remaining_ids, false).await?;
    Ok(())
}

async fn update_admin_outcome_chunks(
    connection: &mut AnyConnection,
    ids: &[String],
    completed: bool,
) -> Result<(), sqlx::Error> {
    let set_clause = if completed {
        "admin_outcome='completed'"
    } else {
        "admin_outcome=outcome"
    };
    for chunk in ids.chunks(500) {
        let placeholders = (1..=chunk.len())
            .map(|i| format!("${i}"))
            .collect::<Vec<_>>()
            .join(",");
        let sql = format!(
            "UPDATE request_diagnostics SET {set_clause} WHERE request_id IN ({placeholders})"
        );
        let mut query = sqlx::query(&sql);
        for id in chunk {
            query = query.bind(id);
        }
        query.execute(&mut *connection).await?;
    }
    Ok(())
}

/// 核对 SQLite 中已登记的列与索引。@param pool 当前连接池。@return 核验结果。
pub async fn verify(pool: &AnyPool) -> Result<(), sqlx::Error> {
    let mut connection = pool.acquire().await?;
    verify_connection(&mut connection).await
}

async fn verify_connection(connection: &mut AnyConnection) -> Result<(), sqlx::Error> {
    let valid: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM pragma_table_info('request_diagnostics') WHERE name='admin_outcome' AND type='TEXT' AND \"notnull\"=1 AND dflt_value=''''''",
    )
    .fetch_one(&mut *connection)
    .await?;
    if valid != 1 {
        return Err(sqlx::Error::Protocol("请求诊断展示结果列定义无效".into()));
    }
    for (name, _) in [ATTEMPTS_LATEST_INDEX]
        .into_iter()
        .chain(DIAGNOSTICS_INDEXES)
    {
        let count: i64 = sqlx::query_scalar(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND tbl_name IN ('request_diagnostics','request_diagnostic_attempts') AND name=$1",
        )
        .bind(name)
        .fetch_one(&mut *connection)
        .await?;
        if count != 1 {
            return Err(sqlx::Error::Protocol("请求诊断查询索引缺失".into()));
        }
    }
    Ok(())
}
