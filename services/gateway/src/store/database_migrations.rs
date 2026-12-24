//! 数据库版本台账及离线维护入口，保持原 PostgreSQL 初始化语义。
use std::collections::BTreeMap;
use std::time::Instant;

use chrono::Utc;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::any::AnyPoolOptions;
use sqlx::{AnyPool, Row};
use uuid::Uuid;

use crate::config::Config;
use crate::store::database_schema::migrate_legacy;
use crate::store::db::{connect_sqlite, sqlite_connection_options};
use crate::store::{
    account_platform_schema, account_system_prompt_schema, account_work_schema,
    agy_auto_compact_default_migration, agy_auto_compact_schema, agy_builtin_skills_schema,
    agy_client_extensions_schema, agy_media_schema,
    agy_progress_prompt_schema, agy_recovery_schema, agy_safety_schema, agy_subagent_prompt_schema,
    agy_system_reminder_schema, agy_tool_input_schema, agy_tool_receipts_schema,
    claude_legacy_retirement, claude_subagent_prompt_schema, native_system_reminder_schema,
    proxy_schema, proxy_sync_schema, request_diagnostics_admin_outcome_schema,
    request_records_schema, session_policy_block_schema, tui_backend_schema,
    tui_cli_version_354_schema, tui_cli_version_schema, tui_oauth_refresh_schema,
    tui_pool_telemetry_schema, tui_session_pool_schema, tui_system_prompt_schema,
    usage_history_schema,
};

/// 返回初始迁移源码摘要，测试代码不进入持久合同。
/// @return 纯迁移定义的 SHA256。
pub fn schema_checksum() -> String {
    let source = include_str!("database_schema.rs")
        .split("#[cfg(test)]")
        .next()
        .unwrap_or_default();
    format!("{:x}", Sha256::digest(source.as_bytes()))
}

fn registry() -> Result<Value, sqlx::Error> {
    let value: Value = serde_json::from_str(include_str!("database-migration-registry.json"))
        .map_err(|_| sqlx::Error::Protocol("迁移登记无效".into()))?;
    let steps = value["steps"]
        .as_array()
        .ok_or_else(|| sqlx::Error::Protocol("迁移登记步骤无效".into()))?;
    if value["schema_version"] != 1
        || value["database"] != "gateway"
        || steps.is_empty()
        || steps[0]["checksum"] != schema_checksum()
    {
        return Err(sqlx::Error::Protocol("迁移定义与登记不符".into()));
    }
    for (index, step) in steps.iter().enumerate() {
        if step["id"] == "gateway.tui-cli-version-354.32"
            && step["checksum"] != tui_cli_version_354_schema::checksum()
        {
            return Err(sqlx::Error::Protocol(
                "账号 V2 CLI 2.1.354 覆盖列迁移摘要无效".into(),
            ));
        }
        if step["id"] == "gateway.agy-auto-compact-default.31"
            && step["checksum"] != agy_auto_compact_default_migration::checksum()
        {
            return Err(sqlx::Error::Protocol(
                "AGY 自动压缩默认 100% 迁移摘要无效".into(),
            ));
        }
        if step["id"] == "gateway.agy-builtin-skills.30"
            && step["checksum"] != agy_builtin_skills_schema::checksum()
        {
            return Err(sqlx::Error::Protocol(
                "AGY V2 内置技能过滤迁移摘要无效".into(),
            ));
        }
        if step["id"] == "gateway.agy-client-extensions.29"
            && step["checksum"] != agy_client_extensions_schema::checksum()
        {
            return Err(sqlx::Error::Protocol(
                "AGY V2 客户端扩展迁移摘要无效".into(),
            ));
        }
        if step["id"] == "gateway.agy-tool-input.28"
            && step["checksum"] != agy_tool_input_schema::checksum()
        {
            return Err(sqlx::Error::Protocol("AGY 工具输入证明迁移摘要无效".into()));
        }
        if step["id"] == "gateway.request-diagnostics-admin-outcome.27"
            && step["checksum"] != request_diagnostics_admin_outcome_schema::checksum()
        {
            return Err(sqlx::Error::Protocol("请求诊断展示结果迁移摘要无效".into()));
        }
        if step["id"] == "gateway.agy-subagent-prompt.26"
            && step["checksum"] != agy_subagent_prompt_schema::checksum()
        {
            return Err(sqlx::Error::Protocol("AGY 子代理提示迁移摘要无效".into()));
        }
        if step["id"] == "gateway.agy-auto-compact.25"
            && step["checksum"] != agy_auto_compact_schema::checksum()
        {
            return Err(sqlx::Error::Protocol("AGY 自动压缩阈值迁移摘要无效".into()));
        }
        if step["id"] == "gateway.claude-subagent-prompt.24"
            && step["checksum"] != claude_subagent_prompt_schema::checksum()
        {
            return Err(sqlx::Error::Protocol("Claude 子代理提示迁移摘要无效".into()));
        }
        if step["id"] == "gateway.agy-progress-prompt.23"
            && step["checksum"] != agy_progress_prompt_schema::checksum()
        {
            return Err(sqlx::Error::Protocol("AGY 进度提示迁移摘要无效".into()));
        }
        if step["id"] == "gateway.tui-pool-telemetry.22"
            && step["checksum"] != tui_pool_telemetry_schema::checksum()
        {
            return Err(sqlx::Error::Protocol(
                "V2 事件退场迁移定义与登记不符".into(),
            ));
        }
        if step["id"] == "gateway.tui-session-pool.21"
            && step["checksum"] != tui_session_pool_schema::checksum()
        {
            return Err(sqlx::Error::Protocol("V2 上游池迁移定义与登记不符".into()));
        }
        if step["id"] == "gateway.native-system-reminder.20"
            && step["checksum"] != native_system_reminder_schema::checksum()
        {
            return Err(sqlx::Error::Protocol("账号 V1 提醒位置迁移摘要无效".into()));
        }
        if step["id"] == "gateway.tui-cli-version.19" && step["checksum"] != tui_cli_version_schema::checksum() {
            return Err(sqlx::Error::Protocol("账号 V2 CLI 版本迁移摘要无效".into()));
        }
        if step["id"] == "gateway.account-system-prompt.18"
            && step["checksum"] != account_system_prompt_schema::checksum()
        {
            return Err(sqlx::Error::Protocol(
                "账号系统提示词覆盖迁移摘要与登记不符".into(),
            ));
        }
        if step["id"] == "gateway.claude-legacy-retirement.17"
            && step["checksum"] != claude_legacy_retirement::checksum()
        {
            return Err(sqlx::Error::Protocol("Claude 转发迁移摘要与登记不符".into()));
        }
        if step["id"] == "gateway.tui-system-prompt.16"
            && step["checksum"] != tui_system_prompt_schema::checksum()
        {
            return Err(sqlx::Error::Protocol(
                "V2 系统提示词迁移摘要与登记不符".into(),
            ));
        }
        if step["id"] == "gateway.tui-oauth-refresh.15"
            && step["checksum"] != tui_oauth_refresh_schema::checksum()
        {
            return Err(sqlx::Error::Protocol("V2 OAuth 迁移定义与登记不符".into()));
        }
        if step["id"] == "gateway.agy-recovery.14"
            && step["checksum"] != agy_recovery_schema::checksum()
        {
            return Err(sqlx::Error::Protocol("AGY 恢复迁移定义与登记不符".into()));
        }
        if step["id"] == "gateway.usage-history.12"
            && step["checksum"] != usage_history_schema::checksum()
        {
            return Err(sqlx::Error::Protocol("历史用量迁移定义与登记不符".into()));
        }
        if step["id"] == "gateway.tui-backend.13"
            && step["checksum"] != tui_backend_schema::checksum()
        {
            return Err(sqlx::Error::Protocol("V2 工具轮迁移定义与登记不符".into()));
        }
        if step["id"] == "gateway.agy-tool-receipts.11"
            && step["checksum"] != agy_tool_receipts_schema::checksum()
        {
            return Err(sqlx::Error::Protocol(
                "AGY 工具回执迁移定义与登记不符".into(),
            ));
        }
        if step["id"] == "gateway.agy-system-reminder.10"
            && step["checksum"] != agy_system_reminder_schema::checksum()
        {
            return Err(sqlx::Error::Protocol(
                "AGY 提示词位置迁移定义与登记不符".into(),
            ));
        }
        if step["id"] == "gateway.agy-safety.9" && step["checksum"] != agy_safety_schema::checksum()
        {
            return Err(sqlx::Error::Protocol(
                "AGY 原生安全迁移定义与登记不符".into(),
            ));
        }
        if step["id"] == "gateway.agy-media.8" && step["checksum"] != agy_media_schema::checksum() {
            return Err(sqlx::Error::Protocol("AGY 媒体迁移定义与登记不符".into()));
        }
        if step["id"] == "gateway.account-work.7"
            && step["checksum"] != account_work_schema::checksum()
        {
            return Err(sqlx::Error::Protocol("账号工作迁移定义与登记不符".into()));
        }
        if step["id"] == "gateway.request-records.6"
            && step["checksum"] != request_records_schema::checksum()
        {
            return Err(sqlx::Error::Protocol("请求记录迁移定义与登记不符".into()));
        }
        if step["id"] == "gateway.account-platforms.5"
            && step["checksum"] != account_platform_schema::checksum()
        {
            return Err(sqlx::Error::Protocol("账号平台迁移定义与登记不符".into()));
        }
        if step["id"] == "gateway.proxies.2" && step["checksum"] != proxy_schema::checksum() {
            return Err(sqlx::Error::Protocol("代理目录迁移定义与登记不符".into()));
        }
        if step["id"] == "gateway.proxy-sync.3" && step["checksum"] != proxy_sync_schema::checksum()
        {
            return Err(sqlx::Error::Protocol("代理同步迁移定义与登记不符".into()));
        }
        if step["id"] == "gateway.session-policy-blocks.4"
            && step["checksum"] != session_policy_block_schema::checksum()
        {
            return Err(sqlx::Error::Protocol("会话封禁迁移定义与登记不符".into()));
        }
        if step["version"] != index + 1
            || step["predecessor"] != index
            || step["engine"] != "sqlite"
            || step["rollback_mode"] != "compatible"
            || !matches!(step["kind"].as_str(), Some("schema" | "data"))
        {
            return Err(sqlx::Error::Protocol("迁移登记版本链无效".into()));
        }
    }
    Ok(value)
}

fn contract(value: &Value) -> Result<String, sqlx::Error> {
    let mut steps = Vec::new();
    for step in value["steps"]
        .as_array()
        .ok_or_else(|| sqlx::Error::Protocol("迁移步骤缺失".into()))?
    {
        let sorted: BTreeMap<_, _> = step
            .as_object()
            .ok_or_else(|| sqlx::Error::Protocol("迁移步骤无效".into()))?
            .iter()
            .collect();
        steps.push(sorted);
    }
    let canonical = json!({"database":"gateway","schema_version":1,"steps":steps});
    let bytes = serde_json::to_vec(&canonical)
        .map_err(|_| sqlx::Error::Protocol("迁移摘要编码失败".into()))?;
    Ok(format!("{:x}", Sha256::digest(bytes)))
}

type SqliteStructure = BTreeMap<String, BTreeMap<String, (String, String)>>;

fn affinity(declaration: &str) -> String {
    let value = declaration.to_ascii_uppercase();
    if value.contains("INT") {
        "INTEGER"
    } else if ["CHAR", "CLOB", "TEXT"]
        .iter()
        .any(|part| value.contains(part))
    {
        "TEXT"
    } else if value.is_empty() || value.contains("BLOB") {
        "BLOB"
    } else if ["REAL", "FLOA", "DOUB"]
        .iter()
        .any(|part| value.contains(part))
    {
        "REAL"
    } else {
        "NUMERIC"
    }
    .to_string()
}

async fn structure(pool: &AnyPool) -> Result<SqliteStructure, sqlx::Error> {
    let tables: Vec<String> = sqlx::query_scalar("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name<>'system_schema_migrations'").fetch_all(pool).await?;
    let mut result = BTreeMap::new();
    for table in tables {
        let rows =
            sqlx::query("SELECT name,type,CAST(pk AS TEXT) AS position FROM pragma_table_info($1)")
                .bind(&table)
                .fetch_all(pool)
                .await?;
        let mut columns = BTreeMap::new();
        for row in rows {
            let name: String = row.try_get("name")?;
            let declaration: String = row.try_get("type")?;
            let position: String = row.try_get("position")?;
            columns.insert(name, (affinity(&declaration), position));
        }
        result.insert(table, columns);
    }
    Ok(result)
}

/// 从冻结基线核对 SQLite 最低结构，兼容后来新增字段。
/// @param pool 当前数据库池。
/// @param completed 已登记或执行完成时检查完整最低结构。
/// @param check_integrity 是否还需要扫描数据库完整性。
/// @return 结构符合合同或明确的拒绝原因。
async fn validate_structure(
    pool: &AnyPool,
    completed: bool,
    check_integrity: bool,
) -> Result<(), sqlx::Error> {
    // 独立内存库复用纯定义，避免把业务默认值重新引入持久合同。
    let expected_pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await?;
    migrate_legacy(&expected_pool, "sqlite").await?;
    let expected = structure(&expected_pool).await?;
    expected_pool.close().await;
    let actual = structure(pool).await?;
    let invalid: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='accounts' AND type<>'table'",
    )
    .fetch_one(pool)
    .await?;
    if invalid != 0 || (!completed && !actual.is_empty() && !actual.contains_key("accounts")) {
        return Err(sqlx::Error::Protocol("旧库账号基础结构无效".into()));
    }
    if !completed && actual.is_empty() {
        return Ok(());
    }
    let core = [
        "id",
        "email",
        "token",
        "status",
        "device_id",
        "canonical_env",
    ];
    for (table, columns) in &expected {
        if !completed && table != "accounts" {
            continue;
        }
        for (column, required) in columns {
            if !completed && !core.contains(&column.as_str()) {
                continue;
            }
            let observed = actual.get(table).and_then(|fields| fields.get(column));
            let matches = observed.is_some_and(|value| {
                let numeric = matches!(value.0.as_str(), "INTEGER" | "REAL" | "NUMERIC")
                    && matches!(required.0.as_str(), "INTEGER" | "REAL" | "NUMERIC");
                value.1 == required.1 && (value.0 == required.0 || (required.1 == "0" && numeric))
            });
            if !matches {
                return Err(sqlx::Error::Protocol(format!(
                    "数据库结构不符合迁移基线：{table}.{column}"
                )));
            }
        }
    }
    if completed && check_integrity {
        let integrity: Vec<String> = sqlx::query_scalar("PRAGMA integrity_check")
            .fetch_all(pool)
            .await?;
        if integrity != ["ok"] {
            return Err(sqlx::Error::Protocol("数据库完整性校验失败".into()));
        }
    }
    Ok(())
}

/// 读取并校验 SQLite 迁移登记，保持查询为只读。
/// @param pool 当前数据库池。
/// @param target 可选目标版本。
/// @return 当前计划或台账损坏错误。
pub async fn plan(pool: &AnyPool, target: Option<usize>) -> Result<Value, sqlx::Error> {
    plan_database(pool, target, false, None).await
}

async fn plan_database(
    pool: &AnyPool,
    target: Option<usize>,
    verified_database: bool,
    check_integrity_override: Option<bool>,
) -> Result<Value, sqlx::Error> {
    let registered = registry()?;
    let mut steps = registered["steps"].as_array().cloned().unwrap_or_default();
    let target = target.unwrap_or(steps.len());
    if target == 0 || target > steps.len() {
        return Err(sqlx::Error::Protocol("迁移目标无效".into()));
    }
    let exists: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='system_schema_migrations'",
    )
    .fetch_one(pool)
    .await?;
    let rows = if exists > 0 {
        sqlx::query("SELECT migration_id,CAST(version AS TEXT) AS version,checksum FROM system_schema_migrations ORDER BY system_schema_migrations.version").fetch_all(pool).await?
    } else {
        Vec::new()
    };
    for (index, row) in rows.iter().enumerate() {
        let version: String = row.try_get("version")?;
        let checksum: String = row.try_get("checksum")?;
        let identity: String = row.try_get("migration_id")?;
        if version != (index + 1).to_string()
            || checksum.len() != 64
            || !checksum.bytes().all(|b| b.is_ascii_hexdigit())
            || !identity.starts_with("gateway.")
            || steps
                .get(index)
                .is_some_and(|step| step["id"] != identity || step["checksum"] != checksum)
        {
            return Err(sqlx::Error::Protocol(
                "数据库迁移台账版本或摘要与当前程序不符".into(),
            ));
        }
    }
    let run_integrity =
        check_integrity_override.unwrap_or(!verified_database || rows.len() != target);
    validate_structure(pool, !rows.is_empty(), run_integrity).await?;
    if rows.len() >= 2 {
        proxy_schema::verify(pool).await?;
    }
    if rows.len() >= 3 {
        proxy_sync_schema::verify(pool).await?;
    }
    if rows.len() >= 4 {
        session_policy_block_schema::verify(pool).await?;
    }
    if rows.len() >= 5 {
        account_platform_schema::verify(pool).await?;
    }
    if rows.len() >= 6 {
        request_records_schema::verify(pool).await?;
    }
    if rows.len() >= 7 {
        account_work_schema::verify(pool).await?;
    }
    if rows.len() >= 8 {
        agy_media_schema::verify(pool).await?;
    }
    if rows.len() >= 9 {
        agy_safety_schema::verify(pool).await?;
    }
    if rows.len() >= 10 {
        agy_system_reminder_schema::verify(pool).await?;
    }
    if rows.len() >= 11 {
        agy_tool_receipts_schema::verify(pool).await?;
    }
    if rows.len() >= 12 {
        usage_history_schema::verify(pool).await?;
    }
    if rows.len() >= 13 {
        tui_backend_schema::verify(pool).await?;
    }
    if rows.len() >= 14 {
        agy_recovery_schema::verify(pool).await?;
    }
    if rows.len() >= 15 {
        tui_oauth_refresh_schema::verify(pool).await?;
    }
    if rows.len() >= 16 {
        tui_system_prompt_schema::verify(pool).await?;
    }
    if rows.len() >= 19 {
        tui_cli_version_schema::verify(pool).await?;
    }
    if rows.len() >= 23 {
        agy_progress_prompt_schema::verify(pool).await?;
    }
    if rows.len() >= 24 {
        claude_subagent_prompt_schema::verify(pool).await?;
    }
    if rows.len() >= 25 {
        agy_auto_compact_schema::verify(pool).await?;
    }
    if rows.len() >= 26 {
        agy_subagent_prompt_schema::verify(pool).await?;
    }
    if rows.len() >= 27 {
        request_diagnostics_admin_outcome_schema::verify(pool).await?;
    }
    if rows.len() >= 28 {
        agy_tool_input_schema::verify(pool).await?;
    }
    if rows.len() >= 29 {
        agy_client_extensions_schema::verify(pool).await?;
    }
    if rows.len() >= 30 {
        agy_builtin_skills_schema::verify(pool).await?;
    }
    if rows.len() >= 32 {
        tui_cli_version_354_schema::verify(pool).await?;
    }
    if rows.len() >= 22 {
        tui_pool_telemetry_schema::verify(pool).await?;
    }
    if rows.len() >= 21 {
        tui_session_pool_schema::verify(pool).await?;
    }
    if rows.len() >= 20 {
        native_system_reminder_schema::verify(pool).await?;
    }
    if rows.len() >= 18 {
        account_system_prompt_schema::verify(pool).await?;
    }
    for step in &mut steps {
        step["state"] = json!(
            if step["version"].as_u64().unwrap_or(u64::MAX) <= rows.len() as u64 {
                "completed"
            } else {
                "pending"
            }
        );
    }
    steps.truncate(target);
    Ok(
        json!({"database":"gateway","contract":contract(&registered)?,"current_version":rows.len(),"target_version":target,
        "steps":steps,"state":if rows.len()>target {"compatible_newer"}else{"ready"},"reason":null}),
    )
}

/// 核验待机槽（Standby）零迁移只读 schema 计划是否完全就绪，拒绝任何存在待执行 DDL 步骤的数据库。
/// @param plan `database_migrations::plan(&pool, None)` 返回的只读计划对象。
/// @return 无待执行迁移时返回 `Ok(())`，否则返回明确中文原因。
pub fn verify_standby_schema_plan(plan: &Value) -> Result<(), String> {
    let state = plan["state"].as_str().unwrap_or("");
    if state == "compatible_newer" {
        return Ok(());
    }
    if state != "ready" {
        return Err(format!("数据库状态不可直接待机启动: state={state}"));
    }
    let current = plan["current_version"].as_u64();
    let target = plan["target_version"].as_u64();
    if current.is_none() || current != target {
        return Err(format!(
            "待机槽检测到待执行数据库迁移: current={current:?}, target={target:?}"
        ));
    }
    let all_completed = plan["steps"]
        .as_array()
        .is_some_and(|steps| steps.iter().all(|step| step["state"] == "completed"));
    if !all_completed {
        return Err("待机槽存在未完成的迁移步骤，请走离线迁移路径".into());
    }
    Ok(())
}

/// 沿兼容调用入口执行原初始化，SQLite 完成后登记版本。
/// @param pool 当前数据库池。
/// @param driver 当前数据库驱动。
/// @return 初始化结果。
pub async fn migrate(pool: &AnyPool, driver: &str) -> Result<(), sqlx::Error> {
    if driver != "sqlite" {
        migrate_legacy(pool, driver).await?;
        let mut transaction = pool.begin().await?;
        proxy_schema::apply(&mut transaction).await?;
        proxy_sync_schema::apply(&mut transaction).await?;
        session_policy_block_schema::apply(&mut transaction).await?;
        account_platform_schema::apply(&mut transaction, driver).await?;
        request_records_schema::apply(&mut transaction, driver).await?;
        account_work_schema::apply(&mut transaction).await?;
        agy_media_schema::apply(&mut transaction, driver).await?;
        agy_safety_schema::apply(&mut transaction, driver).await?;
        agy_system_reminder_schema::apply(&mut transaction, driver).await?;
        agy_tool_receipts_schema::apply(&mut transaction).await?;
        usage_history_schema::apply(&mut transaction, driver).await?;
        tui_backend_schema::apply(&mut transaction).await?;
        agy_recovery_schema::apply(&mut transaction, driver).await?;
        tui_oauth_refresh_schema::apply(&mut transaction).await?;
        tui_system_prompt_schema::apply(&mut transaction, driver).await?;
        claude_legacy_retirement::apply(&mut transaction).await?;
        account_system_prompt_schema::apply(&mut transaction, driver).await?;
        tui_cli_version_schema::apply(&mut transaction, driver).await?;
        native_system_reminder_schema::apply(&mut transaction, driver).await?;
        tui_session_pool_schema::apply(&mut transaction).await?;
        tui_pool_telemetry_schema::apply(&mut transaction, driver).await?;
        agy_progress_prompt_schema::apply(&mut transaction, driver).await?;
        claude_subagent_prompt_schema::apply(&mut transaction, driver).await?;
        agy_auto_compact_schema::apply(&mut transaction, driver).await?;
        agy_subagent_prompt_schema::apply(&mut transaction, driver).await?;
        request_diagnostics_admin_outcome_schema::apply(&mut transaction, driver).await?;
        agy_tool_input_schema::apply(&mut transaction).await?;
        agy_client_extensions_schema::apply(&mut transaction, driver).await?;
        agy_builtin_skills_schema::apply(&mut transaction, driver).await?;
        agy_auto_compact_default_migration::apply(&mut transaction, driver).await?;
        tui_cli_version_354_schema::apply(&mut transaction, driver).await?;
        transaction.commit().await?;
        return Ok(());
    }
    migrate_sqlite(pool, false).await
}

/// 沿标准启动迁移检查复用已核验冻结库的物理扫描。
/// @param pool 当前维护操作绑定的 SQLite 池。
/// @return 初始化或实际结构错误。
pub(super) async fn migrate_verified_sqlite(pool: &AnyPool) -> Result<(), sqlx::Error> {
    migrate_sqlite(pool, true).await
}

async fn migrate_sqlite(pool: &AnyPool, verified_database: bool) -> Result<(), sqlx::Error> {
    apply_database(pool, &Uuid::new_v4().to_string(), None, verified_database, false).await?;
    // 回滚后二次升级时，旧程序可能已重新写入旧后端或设置。
    let mut transaction = pool.begin().await?;
    claude_legacy_retirement::apply(&mut transaction).await?;
    request_diagnostics_admin_outcome_schema::backfill(&mut transaction).await?;
    transaction.commit().await?;
    Ok(())
}

/// 执行本库完整幂等基线，成功后提交版本台账。
/// @param pool 当前 SQLite 数据库池。
/// @param operation_id 已验证的操作 UUID。
/// @param target 可选目标版本，省略时为程序最新版本。
/// @return 完成计划或受控数据库错误。
pub async fn apply(
    pool: &AnyPool,
    operation_id: &str,
    target: Option<usize>,
) -> Result<Value, sqlx::Error> {
    apply_database(pool, operation_id, target, false, false).await
}

/// 在线蓝绿增量迁移入口：抢占写事务避免 WAL 写锁升级冲突，跳过冗余全库完整性扫描并回报写锁耗时。
/// @param pool 当前 SQLite 数据库池（已启用 WAL 与 15s busy_timeout）。
/// @param operation_id 已验证的操作 UUID。
/// @param target 可选目标版本，省略时为程序最新版本。
/// @return 完成计划（附 `ddl_duration_ms`）或受控数据库错误。
pub async fn apply_online(
    pool: &AnyPool,
    operation_id: &str,
    target: Option<usize>,
) -> Result<Value, sqlx::Error> {
    apply_database(pool, operation_id, target, false, true).await
}

async fn apply_database(
    pool: &AnyPool,
    operation_id: &str,
    target: Option<usize>,
    verified_database: bool,
    online: bool,
) -> Result<Value, sqlx::Error> {
    if Uuid::parse_str(operation_id).is_err() {
        return Err(sqlx::Error::Protocol("数据库迁移操作身份无效".into()));
    }
    let integrity_override = if online { Some(false) } else { None };
    let mut current = plan_database(pool, target, verified_database, integrity_override).await?;
    if current["current_version"].as_u64() >= current["target_version"].as_u64() {
        if online {
            current["ddl_duration_ms"] = json!(0u64);
        }
        return Ok(current);
    }
    let mut ddl_duration_ms: u64 = 0;
    for step in current["steps"]
        .as_array()
        .ok_or_else(|| sqlx::Error::Protocol("迁移步骤缺失".into()))?
    {
        if step["state"] == "completed" {
            continue;
        }
        if online && step["id"] == "gateway.baseline.1" {
            return Err(sqlx::Error::Protocol("基线表重建迁移不支持在线模式".into()));
        }
        match step["id"].as_str() {
            Some("gateway.baseline.1") => migrate_legacy(pool, "sqlite").await?,
            Some(
                "gateway.proxies.2"
                | "gateway.proxy-sync.3"
                | "gateway.session-policy-blocks.4"
                | "gateway.account-platforms.5"
                | "gateway.request-records.6"
                | "gateway.account-work.7"
                | "gateway.agy-media.8"
                | "gateway.agy-safety.9"
                | "gateway.agy-system-reminder.10"
                | "gateway.agy-tool-receipts.11"
                | "gateway.usage-history.12"
                | "gateway.tui-backend.13"
                | "gateway.agy-recovery.14"
                | "gateway.tui-oauth-refresh.15"
                | "gateway.tui-system-prompt.16"
                | "gateway.claude-legacy-retirement.17"
                | "gateway.account-system-prompt.18"
                | "gateway.tui-cli-version.19"
                | "gateway.native-system-reminder.20"
                | "gateway.tui-session-pool.21"
                | "gateway.tui-pool-telemetry.22"
                | "gateway.agy-progress-prompt.23"
                | "gateway.claude-subagent-prompt.24"
                | "gateway.agy-auto-compact.25"
                | "gateway.agy-subagent-prompt.26"
                | "gateway.request-diagnostics-admin-outcome.27"
                | "gateway.agy-tool-input.28"
                | "gateway.agy-client-extensions.29"
                | "gateway.agy-builtin-skills.30"
                | "gateway.agy-auto-compact-default.31"
                | "gateway.tui-cli-version-354.32",
            ) => {}
            _ => return Err(sqlx::Error::Protocol("迁移实现尚未登记".into())),
        }
        validate_structure(pool, true, !online).await?;
        let step_started = Instant::now();
        let mut transaction = pool.begin().await?;
        if online {
            // 事务首条语句即执行零影响写操作抢占 SQLite 写锁（严禁先跑 CREATE TABLE IF NOT EXISTS 建读快照），
            // 确保 15s busy_timeout 生效而非因旧网关并发提交在升级写锁时触发 SQLITE_BUSY_SNAPSHOT。
            // 注：在线模式已在循环前拒绝 baseline.1，system_schema_migrations 必然已存在。
            sqlx::query("DELETE FROM system_schema_migrations WHERE 1=0")
                .execute(&mut *transaction)
                .await?;
            let step_version = step["version"]
                .as_u64()
                .ok_or_else(|| sqlx::Error::Protocol("迁移步骤版本无效".into()))? as usize;
            let step_id = step["id"].as_str().unwrap_or_default();
            let step_checksum = step["checksum"].as_str().unwrap_or_default();
            let recorded = sqlx::query(
                "SELECT migration_id,CAST(version AS TEXT) AS version,checksum FROM system_schema_migrations ORDER BY system_schema_migrations.version",
            )
            .fetch_all(&mut *transaction)
            .await?;
            if recorded.len() >= step_version {
                let row = &recorded[step_version - 1];
                let existing_id: String = row.try_get("migration_id")?;
                let existing_ver: String = row.try_get("version")?;
                let existing_sum: String = row.try_get("checksum")?;
                if existing_id != step_id
                    || existing_ver != step_version.to_string()
                    || existing_sum != step_checksum
                {
                    return Err(sqlx::Error::Protocol(
                        "数据库迁移台账版本或摘要与当前程序不符".into(),
                    ));
                }
                transaction.commit().await?;
                ddl_duration_ms =
                    ddl_duration_ms.saturating_add(step_started.elapsed().as_millis() as u64);
                continue;
            }
            if recorded.len() + 1 != step_version {
                return Err(sqlx::Error::Protocol("数据库迁移台账版本链无效".into()));
            }
        }
        if step["id"] == "gateway.proxies.2" {
            proxy_schema::apply(&mut transaction).await?;
            proxy_schema::verify_connection(&mut transaction).await?;
        }
        if step["id"] == "gateway.proxy-sync.3" {
            proxy_sync_schema::apply(&mut transaction).await?;
            proxy_sync_schema::verify_connection(&mut transaction).await?;
        }
        if step["id"] == "gateway.session-policy-blocks.4" {
            session_policy_block_schema::apply(&mut transaction).await?;
        }
        if step["id"] == "gateway.account-platforms.5" {
            account_platform_schema::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.request-records.6" {
            request_records_schema::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.account-work.7" {
            account_work_schema::apply(&mut transaction).await?;
        }
        if step["id"] == "gateway.agy-media.8" {
            agy_media_schema::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.agy-safety.9" {
            agy_safety_schema::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.agy-system-reminder.10" {
            agy_system_reminder_schema::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.agy-tool-receipts.11" {
            agy_tool_receipts_schema::apply(&mut transaction).await?;
        }
        if step["id"] == "gateway.usage-history.12" {
            usage_history_schema::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.tui-backend.13" {
            tui_backend_schema::apply(&mut transaction).await?;
            tui_backend_schema::verify_connection(&mut transaction).await?;
        }
        if step["id"] == "gateway.agy-recovery.14" {
            agy_recovery_schema::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.tui-oauth-refresh.15" {
            tui_oauth_refresh_schema::apply(&mut transaction).await?;
            tui_oauth_refresh_schema::verify_connection(&mut transaction).await?;
        }
        if step["id"] == "gateway.tui-system-prompt.16" {
            tui_system_prompt_schema::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.claude-legacy-retirement.17" {
            claude_legacy_retirement::apply(&mut transaction).await?;
        }
        if step["id"] == "gateway.tui-cli-version.19" {
            tui_cli_version_schema::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.account-system-prompt.18" {
            account_system_prompt_schema::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.tui-session-pool.21" {
            tui_session_pool_schema::apply(&mut transaction).await?;
        }
        if step["id"] == "gateway.agy-progress-prompt.23" {
            agy_progress_prompt_schema::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.claude-subagent-prompt.24" {
            claude_subagent_prompt_schema::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.agy-auto-compact.25" {
            agy_auto_compact_schema::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.agy-subagent-prompt.26" {
            agy_subagent_prompt_schema::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.request-diagnostics-admin-outcome.27" {
            request_diagnostics_admin_outcome_schema::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.agy-tool-input.28" {
            agy_tool_input_schema::apply(&mut transaction).await?;
        }
        if step["id"] == "gateway.agy-client-extensions.29" {
            agy_client_extensions_schema::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.agy-builtin-skills.30" {
            agy_builtin_skills_schema::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.agy-auto-compact-default.31" {
            agy_auto_compact_default_migration::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.tui-cli-version-354.32" {
            tui_cli_version_354_schema::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.tui-pool-telemetry.22" {
            tui_pool_telemetry_schema::apply(&mut transaction, "sqlite").await?;
        }
        if step["id"] == "gateway.native-system-reminder.20" {
            native_system_reminder_schema::apply(&mut transaction, "sqlite").await?;
        }
        sqlx::query("CREATE TABLE IF NOT EXISTS system_schema_migrations (migration_id TEXT PRIMARY KEY,version INTEGER NOT NULL UNIQUE,checksum TEXT NOT NULL,applied_at TEXT NOT NULL,operation_id TEXT NOT NULL)")
            .execute(&mut *transaction).await?;
        sqlx::query("INSERT INTO system_schema_migrations VALUES($1,$2,$3,$4,$5) ON CONFLICT(migration_id) DO NOTHING")
            .bind(step["id"].as_str().unwrap_or_default()).bind(step["version"].as_i64().unwrap_or_default())
            .bind(step["checksum"].as_str().unwrap_or_default()).bind(Utc::now().to_rfc3339()).bind(operation_id)
            .execute(&mut *transaction).await?;
        transaction.commit().await?;
        if online {
            ddl_duration_ms =
                ddl_duration_ms.saturating_add(step_started.elapsed().as_millis() as u64);
        }
    }
    let mut finished = plan_database(pool, target, verified_database, integrity_override).await?;
    if online {
        finished["ddl_duration_ms"] = json!(ddl_duration_ms);
    }
    Ok(finished)
}

/// 在启动业务服务前处理固定维护子命令。
/// @param arguments 包含程序名和维护参数的原始 argv。
/// @return 安全 JSON 结果；参数或执行失败返回固定说明。
pub async fn maintenance(arguments: &[String]) -> Result<Value, String> {
    let valid_len = arguments.len() == 7
        || (arguments.len() == 8 && arguments[2] == "apply" && arguments[7] == "--online");
    if !valid_len
        || !matches!(arguments[2].as_str(), "plan" | "apply" | "verify")
        || arguments[3] != "--operation-id"
        || arguments[5] != "--target-version"
        || Uuid::parse_str(&arguments[4])
            .map(|id| id.to_string() != arguments[4])
            .unwrap_or(true)
    {
        return Err("数据库维护参数无效".into());
    }
    let online = arguments.len() == 8;
    let target = arguments[6]
        .parse::<usize>()
        .map_err(|_| "迁移目标版本无效".to_string())?;
    let config = Config::load();
    if config.database.driver() != "sqlite" {
        return Err("离线维护仅支持本部署 SQLite".into());
    }
    let write = arguments[2] == "apply";
    let (options, filename) = sqlite_connection_options(&config.database.dsn(), !write)
        .map_err(|_| "数据库维护连接失败".to_string())?;
    if filename.is_symlink() {
        return Err("数据库维护路径无效".into());
    }
    sqlx::any::install_default_drivers();
    let pool = if write {
        connect_sqlite(options, &filename).await
    } else {
        AnyPool::connect_with(options).await
    }
    .map_err(|_| "数据库维护连接失败".to_string())?;
    let result = if write {
        if online {
            apply_online(&pool, &arguments[4], Some(target)).await
        } else {
            apply(&pool, &arguments[4], Some(target)).await
        }
    } else {
        plan(&pool, Some(target)).await
    };
    pool.close().await;
    let value = result.map_err(|_| "数据库迁移或台账校验失败".to_string())?;
    if arguments[2] == "verify"
        && value["current_version"].as_u64() < value["target_version"].as_u64()
    {
        return Err("数据库迁移尚未完成".into());
    }
    Ok(value)
}

#[cfg(test)]
mod tests {
    use super::claude_legacy_retirement;
    use super::{apply, migrate, plan};
    use crate::model::account::{AccountPromptPlacement, TuiSystemPromptPolicy};
    use crate::store::account_store::AccountStore;
    use crate::store::account_work_schema;
    use crate::store::database_schema::migrate_legacy;
    use crate::store::tui_backend_schema;
    use crate::store::usage_store::UsageStore;
    use chrono::{Duration, SecondsFormat, Utc};
    use sqlx::AnyPool;
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use std::env::var;
    use uuid::Uuid;

    async fn pool() -> AnyPool {
        install_default_drivers();
        AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap()
    }

    /// 核对旧版继续插入十五列回执、重启恢复及父记录过期清理。@return 无。
    #[tokio::test]
    async fn agy_tool_input_upgrade_preserves_old_owners_and_expires_with_parent() {
        let database = pool().await;
        sqlx::query("PRAGMA foreign_keys=ON")
            .execute(&database)
            .await
            .unwrap();
        apply(&database, &Uuid::new_v4().to_string(), Some(27))
            .await
            .unwrap();
        let old_insert = "INSERT INTO agy_tool_receipts VALUES
            ($1,'calls','prefix','shape',1,2,'tui:session','src','attempt','body','failed',0,0,100,'[]')";
        sqlx::query(old_insert)
            .bind("old")
            .execute(&database)
            .await
            .unwrap();
        let result = apply(&database, &Uuid::new_v4().to_string(), None)
            .await
            .unwrap();
        assert_eq!(result["current_version"], 32);
        assert_eq!(
            plan(&database, Some(27)).await.unwrap()["state"],
            "compatible_newer"
        );
        sqlx::query(old_insert)
            .bind("new")
            .execute(&database)
            .await
            .unwrap();
        sqlx::query("INSERT INTO agy_tool_input_proofs VALUES('new','attempt',2,'digest')")
            .execute(&database).await.unwrap();
        migrate(&database, "sqlite").await.unwrap();
        let original: String =
            sqlx::query_scalar("SELECT body_key FROM agy_tool_receipts WHERE batch_key='old'")
                .fetch_one(&database)
                .await
                .unwrap();
        assert_eq!(original, "body");
        let count = "SELECT COUNT(*) FROM agy_tool_input_proofs";
        assert_eq!(
            sqlx::query_scalar::<_, i64>(count)
                .fetch_one(&database)
                .await
                .unwrap(),
            1
        );
        sqlx::query("DELETE FROM agy_tool_receipts WHERE batch_key='new'")
            .execute(&database)
            .await
            .unwrap();
        assert_eq!(
            sqlx::query_scalar::<_, i64>(count)
                .fetch_one(&database)
                .await
                .unwrap(),
            0
        );
    }

    /// 从上线前结构追加池状态，保留旧账号和待交回原轮，旧版计划可读取新库。@return 无。
    #[tokio::test]
    async fn v2_pool_migration_preserves_v20_accounts_and_tool_receipts() {
        let database = pool().await;
        apply(&database, &Uuid::new_v4().to_string(), Some(20))
            .await
            .unwrap();
        sqlx::query("INSERT INTO accounts(id,email,token,device_id,upstream_session_pool_enabled,upstream_session_pool_size)
                     VALUES(51,'pool@example.invalid','synthetic','synthetic',1,4)")
            .execute(&database).await.unwrap();
        sqlx::query("INSERT INTO tui_native_turns(id,account_id,principal_id,session_id,binding,version,tools)
                     VALUES('pending',51,1,'original','sender','tui-v2:2.1.293:1','[\"tool_original\"]')")
            .execute(&database).await.unwrap();
        apply(&database, &Uuid::new_v4().to_string(), Some(21))
            .await
            .unwrap();
        sqlx::query("INSERT INTO tui_upstream_pool_accounts(account_id,revision) VALUES(51,7)")
            .execute(&database)
            .await
            .unwrap();
        let now = Utc::now().timestamp_millis();
        sqlx::query("INSERT INTO tui_upstream_pool_members VALUES(51,'mapped',$1)")
            .bind(now)
            .execute(&database)
            .await
            .unwrap();
        sqlx::query(
            "INSERT INTO tui_upstream_pool_bindings
                     VALUES('legacy',51,1,'scope','original','mapped',$1,$1)",
        )
        .bind(now)
        .execute(&database)
        .await
        .unwrap();
        sqlx::query("INSERT INTO tui_upstream_pool_turns VALUES('pending','legacy',0)")
            .execute(&database)
            .await
            .unwrap();
        let result = apply(&database, &Uuid::new_v4().to_string(), None)
            .await
            .unwrap();
        assert_eq!(result["current_version"], 32);
        let enabled: i64 =
            sqlx::query_scalar("SELECT upstream_session_pool_enabled FROM accounts WHERE id=51")
                .fetch_one(&database)
                .await
                .unwrap();
        let tools: String =
            sqlx::query_scalar("SELECT tools FROM tui_native_turns WHERE id='pending'")
                .fetch_one(&database)
                .await
                .unwrap();
        assert_eq!(enabled, 1);
        assert_eq!(tools, "[\"tool_original\"]");
        let binding: (String, String) = sqlx::query_as(
            "SELECT b.upstream_session_id,CAST(b.telemetry_retired_before_ms AS TEXT)
             FROM tui_upstream_pool_bindings b JOIN tui_upstream_pool_turns r ON r.binding_id=b.id
             WHERE r.turn_id='pending'",
        )
        .fetch_one(&database)
        .await
        .unwrap();
        assert_eq!(binding, ("mapped".into(), "0".into()));
        assert_eq!(
            crate::store::tui_session_pool::lookup(
                &database,
                51,
                1,
                "original",
                std::time::Duration::from_secs(300)
            )
            .await
            .unwrap()
            .as_deref(),
            Some("mapped")
        );
        assert_eq!(
            plan(&database, Some(21)).await.unwrap()["state"],
            "compatible_newer"
        );
        apply(&database, &Uuid::new_v4().to_string(), None)
            .await
            .unwrap();
    }

    /// v1.34.0 的在途刷新升级后仍保留原账号、操作和代次。@return 无。
    #[tokio::test]
    async fn agy_recovery_migration_preserves_v13_in_flight_operation() {
        let database = pool().await;
        let operation = Uuid::new_v4().to_string();
        apply(&database, &operation, Some(13)).await.unwrap();
        sqlx::query("INSERT INTO accounts(id,email,token,device_id,platform,auth_type,access_token,refresh_token)
            VALUES(41,'fixture@example.test','fixture','fixture','antigravity','oauth','fixture-at','fixture-rt')")
            .execute(&database).await.unwrap();
        sqlx::query("INSERT INTO account_credential_states(account_id,generation,phase,operation_id,updated_at_ms) VALUES(41,7,'reconcile','original',1)")
            .execute(&database).await.unwrap();
        assert_eq!(
            apply(&database, &operation, None).await.unwrap()["current_version"],
            32
        );
        let store = AccountStore::new(database.clone(), "sqlite".into());
        let account = store.get_by_id(41).await.unwrap();
        assert_eq!(
            (
                account.access_token.as_str(),
                account.refresh_token.as_str()
            ),
            ("fixture-at", "fixture-rt")
        );
        let state = store.agy_credential_state(41).await.unwrap();
        assert_eq!(
            (
                state.generation,
                state.phase.as_str(),
                state.operation_id.as_deref()
            ),
            (7, "reconcile", Some("original"))
        );
        assert!(state.first_failure.is_empty() && state.recovery_status.is_empty());
        assert_eq!(
            apply(&database, &Uuid::new_v4().to_string(), None)
                .await
                .unwrap()["current_version"],
            32
        );
        assert_eq!(
            plan(&database, Some(13)).await.unwrap()["state"],
            "compatible_newer"
        );
    }

    /// 旧库升级保留原明细，账号删除后仍可按原 ID 汇总，重复迁移与删除幂等。
    #[tokio::test]
    async fn deleted_account_retains_pre_upgrade_usage() {
        let database = pool().await;
        sqlx::query("PRAGMA foreign_keys=ON")
            .execute(&database)
            .await
            .unwrap();
        let operation = Uuid::new_v4().to_string();
        apply(&database, &operation, Some(11)).await.unwrap();
        sqlx::query("INSERT INTO accounts(id,email,token,device_id) VALUES(71,'history@example.test','fixture','fixture')")
            .execute(&database).await.unwrap();
        let now = Utc::now();
        let started = (now - Duration::minutes(1)).to_rfc3339_opts(SecondsFormat::Millis, true);
        sqlx::query("INSERT INTO usage_records VALUES('historic',71,$1,$1,'fixture',23,3,0,0,0,0,1.25,0,'v1')")
            .bind(&started).execute(&database).await.unwrap();
        apply(&database, &operation, None).await.unwrap();
        let accounts = AccountStore::new(database.clone(), "sqlite".into());
        let original = accounts.get_by_id(71).await.unwrap();
        accounts.delete(71).await.unwrap();
        accounts.delete(71).await.unwrap();
        apply(&database, &operation, None).await.unwrap();
        let history = UsageStore::new(database.clone())
            .summaries(&[original], now)
            .await
            .unwrap();
        for window in [&history[&71].five_hour, &history[&71].seven_day] {
            assert_eq!(
                (window.requests, window.tokens, window.cost_usd),
                (1, 26, 1.25)
            );
        }
        assert_eq!(
            plan(&database, Some(11)).await.unwrap()["state"],
            "compatible_newer"
        );
    }

    /// 既有账号沿用原厂默认阈值，重复迁移保留已保存的阈值。@return 无。
    #[tokio::test]
    async fn agy_auto_compact_migration_preserves_saved_threshold() {
        let database = pool().await;
        let operation = Uuid::new_v4().to_string();
        apply(&database, &operation, Some(24)).await.unwrap();
        sqlx::query("INSERT INTO accounts (id,email,token,device_id,platform) VALUES (43,'compact@example.test','synthetic','fixture','antigravity')")
            .execute(&database).await.unwrap();
        sqlx::query("INSERT INTO accounts (id,email,token,device_id,platform) VALUES (44,'compact-custom@example.test','synthetic','fixture','antigravity')")
            .execute(&database).await.unwrap();
        sqlx::query("INSERT INTO accounts (id,email,token,device_id,platform) VALUES (45,'compact-cc@example.test','synthetic','fixture','claude_code')")
            .execute(&database).await.unwrap();
        // 先升至 v25 验证补列缺省为空，并写入一个自定义阈值。
        assert_eq!(
            apply(&database, &operation, Some(25)).await.unwrap()["current_version"],
            25
        );
        let sql = "SELECT agy_auto_compact_override FROM accounts WHERE id=$1";
        assert_eq!(
            sqlx::query_scalar::<_, String>(sql)
                .bind(43_i64)
                .fetch_one(&database)
                .await
                .unwrap(),
            ""
        );
        sqlx::query("UPDATE accounts SET agy_auto_compact_override='800K' WHERE id=44")
            .execute(&database)
            .await
            .unwrap();
        // 升至 v31+：留空存量 AGY 账号一次性升级为 100%，自定义阈值与 Claude 账号保持不变。
        assert_eq!(
            apply(&database, &operation, None).await.unwrap()["current_version"],
            32
        );
        assert_eq!(
            sqlx::query_scalar::<_, String>(sql)
                .bind(43_i64)
                .fetch_one(&database)
                .await
                .unwrap(),
            "100%"
        );
        assert_eq!(
            sqlx::query_scalar::<_, String>(sql)
                .bind(44_i64)
                .fetch_one(&database)
                .await
                .unwrap(),
            "800K"
        );
        assert_eq!(
            sqlx::query_scalar::<_, String>(sql)
                .bind(45_i64)
                .fetch_one(&database)
                .await
                .unwrap(),
            ""
        );
        // 升级后管理员显式清空（恢复原厂默认）或修改自定义值，重复迁移/重启均须保留。
        sqlx::query("UPDATE accounts SET agy_auto_compact_override='' WHERE id=43")
            .execute(&database)
            .await
            .unwrap();
        sqlx::query("UPDATE accounts SET agy_auto_compact_override='90%' WHERE id=44")
            .execute(&database)
            .await
            .unwrap();
        migrate(&database, "sqlite").await.unwrap();
        // 模拟并发启动中第二个进程持旧计划在事务内再次调用 apply("sqlite")：
        // 台账 NOT EXISTS 保护须确保期间显式清空的账号 43 不被重新刷回 100%。
        {
            let mut stale_tx = database.begin().await.unwrap();
            super::agy_auto_compact_default_migration::apply(&mut stale_tx, "sqlite")
                .await
                .unwrap();
            stale_tx.commit().await.unwrap();
        }
        // 同理验证非 sqlite（PostgreSQL）幂等单次标记分支：已有台账记录时直接跳过不覆盖。
        {
            let mut pg_like_tx = database.begin().await.unwrap();
            super::agy_auto_compact_default_migration::apply(&mut pg_like_tx, "postgres")
                .await
                .unwrap();
            pg_like_tx.commit().await.unwrap();
        }
        assert_eq!(
            sqlx::query_scalar::<_, String>(sql)
                .bind(43_i64)
                .fetch_one(&database)
                .await
                .unwrap(),
            ""
        );
        assert_eq!(
            sqlx::query_scalar::<_, String>(sql)
                .bind(44_i64)
                .fetch_one(&database)
                .await
                .unwrap(),
            "90%"
        );
        assert_eq!(
            plan(&database, Some(30)).await.unwrap()["state"],
            "compatible_newer"
        );
    }

    /// 独立 PostgreSQL 核对第 31 版自动压缩默认 100% 迁移仅执行一次，显式清空后重启不回刷。@return 无。
    #[tokio::test]
    #[ignore = "需要 CC2API_AGY_AUTO_COMPACT_TEST_POSTGRES_DSN 指向独立临时数据库"]
    async fn agy_auto_compact_default_migration_postgres() {
        sqlx::any::install_default_drivers();
        let dsn = std::env::var("CC2API_AGY_AUTO_COMPACT_TEST_POSTGRES_DSN")
            .expect("缺少 PostgreSQL 测试连接串");
        let database = AnyPoolOptions::new()
            .max_connections(1)
            .connect(&dsn)
            .await
            .unwrap();
        migrate_legacy(&database, "postgres").await.unwrap();
        let mut setup = database.begin().await.unwrap();
        super::account_platform_schema::apply(&mut setup, "postgres")
            .await
            .unwrap();
        super::agy_auto_compact_schema::apply(&mut setup, "postgres")
            .await
            .unwrap();
        sqlx::query("INSERT INTO accounts (id,email,token,device_id,platform) VALUES (901,'pg-blank@example.test','synthetic','fixture','antigravity')")
            .execute(&mut *setup)
            .await
            .unwrap();
        sqlx::query("INSERT INTO accounts (id,email,token,device_id,platform,agy_auto_compact_override) VALUES (902,'pg-custom@example.test','synthetic','fixture','antigravity','800K')")
            .execute(&mut *setup)
            .await
            .unwrap();
        setup.commit().await.unwrap();
        migrate(&database, "postgres").await.unwrap();
        let sql = "SELECT agy_auto_compact_override FROM accounts WHERE id=$1";
        assert_eq!(
            sqlx::query_scalar::<_, String>(sql)
                .bind(901_i64)
                .fetch_one(&database)
                .await
                .unwrap(),
            "100%"
        );
        assert_eq!(
            sqlx::query_scalar::<_, String>(sql)
                .bind(902_i64)
                .fetch_one(&database)
                .await
                .unwrap(),
            "800K"
        );
        sqlx::query("UPDATE accounts SET agy_auto_compact_override='' WHERE id=901")
            .execute(&database)
            .await
            .unwrap();
        migrate(&database, "postgres").await.unwrap();
        assert_eq!(
            sqlx::query_scalar::<_, String>(sql)
                .bind(901_i64)
                .fetch_one(&database)
                .await
                .unwrap(),
            ""
        );
    }

    /// 既有账号关闭新提示，重复迁移保留后续选择。@return 无。
    #[tokio::test]
    async fn claude_subagent_prompt_migration_preserves_saved_placement() {
        let database = pool().await;
        let operation = Uuid::new_v4().to_string();
        apply(&database, &operation, Some(23)).await.unwrap();
        sqlx::query("INSERT INTO accounts (id,email,token,device_id) VALUES (41,'subagent@example.test','synthetic','fixture')")
            .execute(&database).await.unwrap();
        apply(&database, &operation, None).await.unwrap();
        let sql = "SELECT claude_subagent_prompt FROM accounts WHERE id=41";
        assert_eq!(
            sqlx::query_scalar::<_, String>(sql)
                .fetch_one(&database)
                .await
                .unwrap(),
            "off"
        );
        sqlx::query("UPDATE accounts SET claude_subagent_prompt='system' WHERE id=41")
            .execute(&database)
            .await
            .unwrap();
        apply(&database, &operation, None).await.unwrap();
        assert_eq!(
            sqlx::query_scalar::<_, String>(sql)
                .fetch_one(&database)
                .await
                .unwrap(),
            "system"
        );
    }

    /// 旧 AGY 账号的提示行为随升级保存，后续保存优先。@return 无。
    #[tokio::test]
    async fn agy_progress_prompt_migration_keeps_legacy_reminders() {
        let database = pool().await;
        let operation = Uuid::new_v4().to_string();
        apply(&database, &operation, Some(22)).await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,email,token,device_id,platform,agy_system_prompt_as_user_reminder,ignore_client_system_prompt)
             VALUES (31,'reminder@example.test','synthetic','fixture','antigravity',1,0),
                    (32,'ignore@example.test','synthetic','fixture','antigravity',1,1),
                    (33,'default@example.test','synthetic','fixture','antigravity',0,0)",
        )
        .execute(&database)
        .await
        .unwrap();
        apply(&database, &operation, None).await.unwrap();
        let modes: Vec<String> =
            sqlx::query_scalar("SELECT agy_progress_prompt FROM accounts ORDER BY id")
                .fetch_all(&database)
                .await
                .unwrap();
        assert_eq!(modes, ["system", "off", "off"]);
        sqlx::query("UPDATE accounts SET agy_progress_prompt='user_reminder' WHERE id=31")
            .execute(&database)
            .await
            .unwrap();
        apply(&database, &operation, None).await.unwrap();
        let mode: String =
            sqlx::query_scalar("SELECT agy_progress_prompt FROM accounts WHERE id=31")
                .fetch_one(&database)
                .await
                .unwrap();
        assert_eq!(mode, "user_reminder");
    }

    /// 从旧库升级后独立读写扩展策略，旧账号两个开关的四种组合都应保持原值。
    /// @param database 隔离测试库。@param driver 数据库驱动。@return 无。
    async fn check_agy_client_extensions_migration(database: &AnyPool, driver: &str) {
        for id in 1..=4 {
            sqlx::query("INSERT INTO accounts(id,email,token,device_id,platform,ignore_client_system_prompt,agy_system_prompt_as_user_reminder)
                VALUES($1,$2,'fixture','fixture','antigravity',$3,$4)")
                .bind(id + 60)
                .bind(format!("extension-{id}@example.test"))
                .bind(id % 2)
                .bind((id - 1) / 2)
                .execute(database).await.unwrap();
        }
        migrate(database, driver).await.unwrap();
        let store = AccountStore::new(database.clone(), driver.into());
        for id in 1..=4 {
            let mut account = store.get_by_id(id + 60).await.unwrap();
            assert!(!account.agy_v2_preserve_client_context);
            assert_eq!(account.agy_client_extensions, Default::default());
            assert_eq!(account.ignore_client_system_prompt, id % 2 == 1);
            assert_eq!(account.agy_system_prompt_as_user_reminder, id > 2);
            let stale = account.clone();
            account.agy_v2_preserve_client_context = true;
            account.agy_client_extensions.model_identity = id % 2 == 1;
            account.agy_client_extensions.git_attribution = id <= 2;
            account.agy_client_extensions.token_budget = id != 2;
            account.agy_client_extensions.builtin_claude_skills = id % 2 == 0;
            store
                .update_options(
                    &account,
                    &[
                        "agy_v2_preserve_client_context",
                        "agy_keep_model_identity",
                        "agy_keep_git_attribution",
                        "agy_keep_token_budget",
                        "agy_keep_builtin_claude_skills",
                    ],
                )
                .await
                .unwrap();
            store.update_options(&stale, &["priority"]).await.unwrap();
            let updated = store.get_by_id(id + 60).await.unwrap();
            assert!(updated.agy_v2_preserve_client_context);
            assert_eq!(updated.agy_client_extensions, account.agy_client_extensions);
            store
                .update_options(&stale, &["agy_keep_git_attribution"])
                .await
                .unwrap();
            account.agy_client_extensions.git_attribution = false;
            assert_eq!(
                store
                    .get_by_id(id + 60)
                    .await
                    .unwrap()
                    .agy_client_extensions,
                account.agy_client_extensions
            );
            assert_eq!(updated.ignore_client_system_prompt, id % 2 == 1);
            assert_eq!(updated.agy_system_prompt_as_user_reminder, id > 2);
        }
        for field in [
            "agy_v2_preserve_client_context",
            "agy_keep_model_identity",
            "agy_keep_git_attribution",
            "agy_keep_token_budget",
            "agy_keep_builtin_claude_skills",
        ] {
            assert!(
                sqlx::query(&format!("UPDATE accounts SET {field}=2 WHERE id=61"))
                    .execute(database)
                    .await
                    .is_err()
            );
        }
        migrate(database, driver).await.unwrap();
        let mut new_account = store.get_by_id(61).await.unwrap();
        assert!(new_account.agy_v2_preserve_client_context);
        new_account.email = "new-extension@example.test".into();
        new_account.agy_client_extensions.git_attribution = true;
        new_account.agy_client_extensions.builtin_claude_skills = true;
        store.create(&mut new_account).await.unwrap();
        let created = store.get_by_id(new_account.id).await.unwrap();
        assert!(created.agy_v2_preserve_client_context);
        assert_eq!(
            created.agy_client_extensions,
            new_account.agy_client_extensions
        );
    }

    /// SQLite 从 28/29 版升级，验证旧版本仍能读取和写入账号与回执扩展表。@return 无。
    #[tokio::test]
    async fn agy_client_extensions_migration_sqlite() {
        let database = pool().await;
        apply(&database, &Uuid::new_v4().to_string(), Some(28))
            .await
            .unwrap();
        check_agy_client_extensions_migration(&database, "sqlite").await;
        assert_eq!(
            plan(&database, Some(28)).await.unwrap()["state"],
            "compatible_newer"
        );
        assert_eq!(
            plan(&database, Some(29)).await.unwrap()["state"],
            "compatible_newer"
        );
        // 核对 v29 写入路径（只写 batch_key 与 options 0..=7）在 v30 库上仍完全兼容。
        sqlx::query("INSERT INTO agy_tool_receipts VALUES('v29-key','','p','s',1,61,'','src','','body','ready',0,0,9999999999999,'[]')")
            .execute(&database)
            .await
            .unwrap();
        sqlx::query("INSERT INTO agy_tool_client_extensions(batch_key,options) VALUES('v29-key',5)")
            .execute(&database)
            .await
            .unwrap();
        let builtin: i64 = sqlx::query_scalar(
            "SELECT builtin_claude_skills FROM agy_tool_client_extensions WHERE batch_key='v29-key'",
        )
        .fetch_one(&database)
        .await
        .unwrap();
        assert_eq!(builtin, 0);
        assert!(
            sqlx::query("UPDATE agy_tool_client_extensions SET builtin_claude_skills=2 WHERE batch_key='v29-key'")
                .execute(&database)
                .await
                .is_err()
        );
    }

    /// PostgreSQL 旧表已有原系统词开关，启动迁移追加独立扩展位。@return 无。
    #[tokio::test]
    #[ignore = "需要 CC2API_AGY_EXTENSIONS_TEST_POSTGRES_DSN 指向独立临时数据库"]
    async fn agy_client_extensions_migration_postgres() {
        install_default_drivers();
        let dsn = var("CC2API_AGY_EXTENSIONS_TEST_POSTGRES_DSN").expect("须提供独立临时数据库");
        let database = AnyPoolOptions::new()
            .max_connections(1)
            .connect(&dsn)
            .await
            .unwrap();
        migrate(&database, "postgres").await.unwrap();
        sqlx::query(
            "ALTER TABLE accounts DROP COLUMN agy_v2_preserve_client_context,
                     DROP COLUMN agy_keep_model_identity, DROP COLUMN agy_keep_git_attribution,
                     DROP COLUMN agy_keep_token_budget, DROP COLUMN agy_keep_builtin_claude_skills",
        )
        .execute(&database)
        .await
        .unwrap();
        sqlx::query("ALTER TABLE agy_tool_client_extensions DROP COLUMN builtin_claude_skills")
            .execute(&database)
            .await
            .unwrap();
        check_agy_client_extensions_migration(&database, "postgres").await;
    }

    async fn check_agy_subagent_prompt_migration(database: &AnyPool, driver: &str) {
        sqlx::query("INSERT INTO accounts(id,email,token,device_id) VALUES(44,'prompt@example.test','synthetic','fixture')")
            .execute(database).await.unwrap();
        migrate(database, driver).await.unwrap();
        let store = AccountStore::new(database.clone(), driver.into());
        let mut account = store.get_by_id(44).await.unwrap();
        assert_eq!(account.agy_subagent_prompt, AccountPromptPlacement::Off);
        account.agy_subagent_prompt = AccountPromptPlacement::System;
        store
            .update_options(&account, &["agy_subagent_prompt"])
            .await
            .unwrap();
        assert!(
            sqlx::query("UPDATE accounts SET agy_subagent_prompt='invalid' WHERE id=44")
                .execute(database)
                .await
                .is_err()
        );
        migrate(database, driver).await.unwrap();
        assert_eq!(
            store.get_by_id(44).await.unwrap().agy_subagent_prompt,
            AccountPromptPlacement::System
        );

        account.email = "new-prompt@example.test".into();
        account.agy_subagent_prompt = AccountPromptPlacement::UserReminder;
        store.create(&mut account).await.unwrap();
        let created = store.get_by_id(account.id).await.unwrap();
        assert_eq!(
            created.agy_subagent_prompt,
            AccountPromptPlacement::UserReminder
        );
    }

    /// 第 25 版 SQLite 账号升级后默认关闭，校验值域并保留已保存位置。@return 无。
    #[tokio::test]
    async fn agy_subagent_prompt_migration_sqlite() {
        let database = pool().await;
        apply(&database, &Uuid::new_v4().to_string(), Some(25))
            .await
            .unwrap();
        check_agy_subagent_prompt_migration(&database, "sqlite").await;
    }

    /// PostgreSQL 旧库按启动迁移补列，校验值域并保留已保存位置。@return 无。
    #[tokio::test]
    #[ignore = "需要 CC2API_AGY_SUBAGENT_TEST_POSTGRES_DSN 指向独立临时数据库"]
    async fn agy_subagent_prompt_migration_postgres() {
        install_default_drivers();
        let dsn = var("CC2API_AGY_SUBAGENT_TEST_POSTGRES_DSN").expect("须提供独立临时数据库");
        let database = AnyPoolOptions::new()
            .max_connections(1)
            .connect(&dsn)
            .await
            .unwrap();
        migrate_legacy(&database, "postgres").await.unwrap();
        check_agy_subagent_prompt_migration(&database, "postgres").await;
    }

    /// 旧账号补齐关闭值，重复执行保留已保存的设置。
    #[tokio::test]
    async fn account_system_reminder_migration_preserves_account_and_saved_value() {
        let database = pool().await;
        let operation = Uuid::new_v4().to_string();
        apply(&database, &operation, Some(9)).await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,email,token,device_id,platform) VALUES(17,'fixture@example.test','synthetic','fixture','antigravity')",
        )
        .execute(&database)
        .await
        .unwrap();
        let upgrade = apply(&database, &Uuid::new_v4().to_string(), None)
            .await
            .unwrap();
        assert_eq!(upgrade["current_version"], 32);
        let value: (i64, String, i32) = sqlx::query_as(
            "SELECT id,platform,agy_system_prompt_as_user_reminder FROM accounts WHERE id=17",
        )
        .fetch_one(&database)
        .await
        .unwrap();
        assert_eq!(value, (17, "antigravity".into(), 0));
        sqlx::query("UPDATE accounts SET agy_system_prompt_as_user_reminder=1 WHERE id=17")
            .execute(&database)
            .await
            .unwrap();
        apply(&database, &Uuid::new_v4().to_string(), None)
            .await
            .unwrap();
        assert_eq!(
            sqlx::query_scalar::<_, i32>(
                "SELECT agy_system_prompt_as_user_reminder FROM accounts WHERE id=17",
            )
            .fetch_one(&database)
            .await
            .unwrap(),
            1,
        );
        assert_eq!(
            plan(&database, Some(9)).await.unwrap()["state"],
            "compatible_newer"
        );
    }

    /// 升级仅转换 Claude 历史后端，清理退役设置并保留原切换归属。@return 无。
    #[tokio::test]
    async fn claude_legacy_retirement_converts_only_claude_and_recovers_after_rollback() {
        let database = pool().await;
        let operation = Uuid::new_v4().to_string();
        apply(&database, &operation, Some(16)).await.unwrap();
        for (id, platform, backend) in [
            (41_i64, "claude_code", "legacy"),
            (42, "claude_code", "tui_v2"),
            (43, "claude_code", "native293"),
            (44, "antigravity", "legacy"),
            (45, "claude_code", "tui_v2"),
        ] {
            sqlx::query("INSERT INTO accounts(id,email,token,device_id,platform,request_backend) VALUES($1,$2,'synthetic','fixture',$3,$4)")
                .bind(id)
                .bind(format!("upgrade{id}@example.test"))
                .bind(platform)
                .bind(backend)
                .execute(&database).await.unwrap();
        }
        sqlx::query("INSERT INTO tui_backend_intents VALUES (41,'tui_v2','first:1',4),(42,'legacy','second:2',9),(43,'legacy','',7),(45,'','fifth:5',2)")
            .execute(&database).await.unwrap();
        let classifier_modes = [
            ("intercept_auto_mode_classifier_stage1_mode", "mock_allow"),
            ("intercept_auto_mode_classifier_stage2_mode", "\t mock_allow\n"),
        ];
        for (key, value) in classifier_modes {
            sqlx::query("UPDATE settings SET value=$1 WHERE key=$2")
                .bind(value).bind(key).execute(&database).await.unwrap();
        }
        sqlx::query("INSERT INTO settings(key,value) VALUES('tui_direct_only','false'),('tui_local_agent_summary','true')")
            .execute(&database).await.unwrap();
        sqlx::query("UPDATE settings SET value='configured' WHERE key='bootstrap_model_options_mode'")
            .execute(&database).await.unwrap();

        assert_eq!(
            apply(&database, &operation, None).await.unwrap()["current_version"],
            32
        );
        let accounts = AccountStore::new(database.clone(), "sqlite".into());
        for (id, active, target, binding, revision) in [
            (41_i64, "native293", "tui_v2", "first:1", 5),
            (42, "tui_v2", "native293", "second:2", 10),
            (43, "native293", "", "", 8),
            (44, "legacy", "", "", 0),
            (45, "tui_v2", "", "fifth:5", 2),
        ] {
            let route = accounts.tui_backend(id).await.unwrap();
            assert_eq!((route.active.as_str(), route.target.as_str(), route.binding.as_str(), route.revision),
                (active, target, binding, revision));
        }
        let keys = sqlx::query_scalar::<_, String>("SELECT key FROM settings")
            .fetch_all(&database).await.unwrap();
        assert!(claude_legacy_retirement::RETIRED_SETTINGS.iter().all(|key| !keys.iter().any(|stored| stored == key)));
        for (key, value) in classifier_modes {
            assert_eq!(sqlx::query_scalar::<_, String>("SELECT value FROM settings WHERE key=$1")
                .bind(key).fetch_one(&database).await.unwrap(), value);
        }
        assert_eq!(plan(&database, Some(16)).await.unwrap()["state"], "compatible_newer");

        sqlx::query("UPDATE accounts SET request_backend='legacy' WHERE id=43")
            .execute(&database)
            .await
            .unwrap();
        sqlx::query("UPDATE settings SET value='mock_block' WHERE key=$1")
            .bind(classifier_modes[0].0).execute(&database).await.unwrap();
        super::migrate(&database, "sqlite").await.unwrap();
        assert_eq!(accounts.tui_backend(43).await.unwrap().active, "native293");
        assert_eq!(accounts.tui_backend(45).await.unwrap().revision, 2);
        assert_eq!(sqlx::query_scalar::<_, String>("SELECT value FROM settings WHERE key=$1")
            .bind(classifier_modes[0].0).fetch_one(&database).await.unwrap(), "mock_block");
    }

    /// 从第 15 版补齐默认动作，校验单账号变更与重新执行迁移。
    #[tokio::test]
    async fn tui_system_prompt_policy_migration_preserves_saved_account_action() {
        let database = pool().await;
        let operation = Uuid::new_v4().to_string();
        apply(&database, &operation, Some(15)).await.unwrap();
        for id in [16_i64, 17] {
            sqlx::query("INSERT INTO accounts(id,email,token,device_id) VALUES($1,$2,'synthetic','fixture')")
                .bind(id)
                .bind(format!("tui{id}@example.test"))
                .execute(&database)
                .await
                .unwrap();
        }
        apply(&database, &operation, None).await.unwrap();
        let accounts = AccountStore::new(database.clone(), "sqlite".into());
        let mut selected = accounts.get_by_id(16).await.unwrap();
        let mut previous = selected.clone();
        assert_eq!(selected.tui_system_prompt_policy.as_str(), "append");
        selected.tui_system_prompt_policy = TuiSystemPromptPolicy::Replace;
        accounts
            .update_options(&selected, &["tui_system_prompt_policy"])
            .await
            .unwrap();
        previous.name = "合成账号的新名称".into();
        accounts.update(&previous).await.unwrap();
        assert!(
            sqlx::query("UPDATE accounts SET tui_system_prompt_policy='independent' WHERE id=17")
                .execute(&database)
                .await
                .is_err()
        );
        apply(&database, &operation, None).await.unwrap();
        assert_eq!(
            accounts
                .get_by_id(16)
                .await
                .unwrap()
                .tui_system_prompt_policy
                .as_str(),
            "replace"
        );
        assert_eq!(
            accounts
                .get_by_id(17)
                .await
                .unwrap()
                .tui_system_prompt_policy
                .as_str(),
            "append"
        );
        assert_eq!(
            plan(&database, Some(15)).await.unwrap()["state"],
            "compatible_newer"
        );
        previous.tui_system_prompt_policy = TuiSystemPromptPolicy::UserReminder;
        accounts
            .update_with_system_prompt(&previous, &["tui_system_prompt_policy"])
            .await
            .unwrap();
        let saved = accounts.get_by_id(16).await.unwrap();
        assert_eq!(saved.name, previous.name);
        assert_eq!(
            saved.tui_system_prompt_policy,
            TuiSystemPromptPolicy::UserReminder
        );
    }

    /// 验证第 17 版存量位置原样升级，显式覆盖在重复迁移后仍按账号保存。@return 无。
    #[tokio::test]
    async fn account_system_prompt_override_preserves_previous_settings() {
        let database = pool().await;
        let operation = Uuid::new_v4().to_string();
        apply(&database, &operation, Some(17)).await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,email,token,device_id,platform,tui_system_prompt_policy,agy_system_prompt_as_user_reminder,agy_system_prompt_homoglyph_enabled)
            VALUES(18,'v2@example.test','synthetic','fixture','claude_code','user_reminder',0,0),
                (19,'agy@example.test','synthetic','fixture','antigravity','append',1,1)",
        )
        .execute(&database)
        .await
        .unwrap();
        apply(&database, &operation, None).await.unwrap();
        let accounts = AccountStore::new(database.clone(), "sqlite".into());
        let mut v2 = accounts.get_by_id(18).await.unwrap();
        let agy = accounts.get_by_id(19).await.unwrap();
        assert!(!v2.ignore_client_system_prompt && !agy.ignore_client_system_prompt);
        assert_eq!(
            v2.tui_system_prompt_policy,
            TuiSystemPromptPolicy::UserReminder
        );
        assert!(agy.agy_system_prompt_as_user_reminder && agy.agy_system_prompt_homoglyph_enabled);

        let stale = v2.clone();
        v2.ignore_client_system_prompt = true;
        accounts
            .update_with_system_prompt(&v2, &["ignore_client_system_prompt"])
            .await
            .unwrap();
        accounts.update(&stale).await.unwrap();
        apply(&database, &operation, None).await.unwrap();
        let saved = accounts.get_by_id(18).await.unwrap();
        assert!(saved.ignore_client_system_prompt);
        assert_eq!(
            saved.tui_system_prompt_policy,
            TuiSystemPromptPolicy::UserReminder
        );
        assert!(
            !accounts
                .get_by_id(19)
                .await
                .unwrap()
                .ignore_client_system_prompt
        );
        assert_eq!(
            plan(&database, Some(17)).await.unwrap()["state"],
            "compatible_newer"
        );
    }

    /// V1 提醒迁移保留历史位置和新选择。@return 重复初始化及兼容回退可读取原配置。
    #[tokio::test]
    async fn native_user_reminder_migration_preserves_existing_settings() {
        let database = pool().await;
        let operation = Uuid::new_v4().to_string();
        apply(&database, &operation, Some(19)).await.unwrap();
        sqlx::query("INSERT INTO accounts(id,email,token,device_id,request_backend,tui_system_prompt_policy)
            VALUES(12,'native@example.test','synthetic','fixture','native293','replace')")
            .execute(&database)
            .await
            .unwrap();
        apply(&database, &operation, None).await.unwrap();
        let accounts = AccountStore::new(database.clone(), "sqlite".into());
        let mut account = accounts.get_by_id(12).await.unwrap();
        assert!(!account.native_system_prompt_as_user_reminder);
        let stale = account.clone();
        account.native_system_prompt_as_user_reminder = true;
        accounts
            .update_options(&account, &["native_system_prompt_as_user_reminder"])
            .await
            .unwrap();
        accounts.update(&stale).await.unwrap();
        assert_eq!(
            plan(&database, Some(19)).await.unwrap()["state"],
            "compatible_newer"
        );
        apply(&database, &operation, None).await.unwrap();
        let saved = accounts.get_by_id(12).await.unwrap();
        assert!(saved.native_system_prompt_as_user_reminder);
        assert_eq!(saved.tui_system_prompt_policy, TuiSystemPromptPolicy::Replace);
    }

    /// 正式版本 12 只能在核对工具归属后登记版本 13，失败时回滚。@return 无。
    #[tokio::test]
    async fn tui_backend_migration_requires_original_account_and_preserves_rows() {
        let database = pool().await;
        let operation = Uuid::new_v4().to_string();
        apply(&database, &operation, Some(12)).await.unwrap();
        sqlx::query("CREATE TABLE tui_backend_intents(account_id BIGINT PRIMARY KEY, target TEXT NOT NULL, binding TEXT NOT NULL, revision BIGINT NOT NULL)")
            .execute(&database).await.unwrap();
        assert!(apply(&database, &operation, Some(13)).await.is_err());
        assert_eq!(
            plan(&database, Some(12)).await.unwrap()["current_version"],
            12
        );
        let partial: i64 =
            sqlx::query_scalar("SELECT COUNT(*) FROM sqlite_master WHERE name='tui_native_turns'")
                .fetch_one(&database)
                .await
                .unwrap();
        assert_eq!(partial, 0);
        sqlx::query("DROP TABLE tui_backend_intents")
            .execute(&database)
            .await
            .unwrap();
        let mut transaction = database.begin().await.unwrap();
        tui_backend_schema::apply(&mut transaction).await.unwrap();
        transaction.commit().await.unwrap();
        sqlx::query("INSERT INTO accounts(id,email,token,device_id) VALUES(27,'fixture@example.invalid','synthetic','fixture')")
            .execute(&database).await.unwrap();
        sqlx::query("INSERT INTO tui_backend_intents VALUES(27,'native293','fixture:3',4)")
            .execute(&database)
            .await
            .unwrap();
        assert_eq!(
            apply(&database, &operation, Some(13)).await.unwrap()["current_version"],
            13
        );
        assert_eq!(
            plan(&database, Some(12)).await.unwrap()["state"],
            "compatible_newer"
        );
        let saved: (String, String, i64) = sqlx::query_as(
            "SELECT target,binding,revision FROM tui_backend_intents WHERE account_id=27",
        )
        .fetch_one(&database)
        .await
        .unwrap();
        assert_eq!(saved, ("native293".into(), "fixture:3".into(), 4));
    }

    /// 从已发布版本6追加工作控制，保留原台账与平台结构。
    /// @return 无。
    #[tokio::test]
    async fn account_work_migration_preserves_published_version_six() {
        let database = pool().await;
        let operation = Uuid::new_v4().to_string();
        apply(&database, &operation, Some(6)).await.unwrap();
        let original: Vec<(String, String, String, String)> = sqlx::query_as(
            "SELECT migration_id,CAST(version AS TEXT),checksum,operation_id FROM system_schema_migrations ORDER BY version",
        )
        .fetch_all(&database)
        .await
        .unwrap();
        let absent: i64 = sqlx::query_scalar(
            "SELECT COUNT(*) FROM sqlite_master WHERE name='account_work_controls'",
        )
        .fetch_one(&database)
        .await
        .unwrap();
        assert_eq!(absent, 0);
        let result = apply(&database, &Uuid::new_v4().to_string(), None)
            .await
            .unwrap();
        assert_eq!(result["current_version"], 32);
        let preserved: Vec<(String, String, String, String)> = sqlx::query_as(
            "SELECT migration_id,CAST(version AS TEXT),checksum,operation_id FROM system_schema_migrations WHERE version<=6 ORDER BY version",
        )
        .fetch_all(&database)
        .await
        .unwrap();
        assert_eq!(preserved, original);
        account_work_schema::verify(&database).await.unwrap();
        assert_eq!(
            plan(&database, Some(6)).await.unwrap()["state"],
            "compatible_newer"
        );
    }

    /// 版本3升级只补充封禁表及缺省配置，保留已有管理员时长。
    #[tokio::test]
    async fn session_policy_block_migration_from_version_three() {
        let database = pool().await;
        apply(&database, &Uuid::new_v4().to_string(), Some(3))
            .await
            .unwrap();
        sqlx::query(
            "INSERT INTO settings(key,value) VALUES('session_policy_block_duration_minutes','60')",
        )
        .execute(&database)
        .await
        .unwrap();
        let result = apply(&database, &Uuid::new_v4().to_string(), None)
            .await
            .unwrap();
        assert_eq!(result["current_version"], 32);
        let duration: String = sqlx::query_scalar(
            "SELECT value FROM settings WHERE key='session_policy_block_duration_minutes'",
        )
        .fetch_one(&database)
        .await
        .unwrap();
        assert_eq!(duration, "60");
        let active: String = sqlx::query_scalar(
            "SELECT value FROM settings WHERE key='session_policy_block_enabled'",
        )
        .fetch_one(&database)
        .await
        .unwrap();
        assert_eq!(active, "true");
        assert_eq!(
            plan(&database, Some(3)).await.unwrap()["state"],
            "compatible_newer"
        );
    }

    /// 重复迁移保持合成配置及原操作台账。
    #[tokio::test]
    async fn repeated_apply_preserves_data_and_original_operation() {
        let database = pool().await;
        let operation = Uuid::new_v4().to_string();
        apply(&database, &operation, None).await.unwrap();
        sqlx::query("UPDATE settings SET value='debug' WHERE key='request_diagnostics_log_mode'")
            .execute(&database)
            .await
            .unwrap();
        sqlx::query("UPDATE settings SET value='2.1.280' WHERE key='claude_code_version_profile'")
            .execute(&database)
            .await
            .unwrap();
        let result = apply(&database, &Uuid::new_v4().to_string(), None)
            .await
            .unwrap();
        assert_eq!(result["current_version"], 32);
        let original: String =
            sqlx::query_scalar("SELECT operation_id FROM system_schema_migrations")
                .fetch_one(&database)
                .await
                .unwrap();
        assert_eq!(original, operation);
        let value: String = sqlx::query_scalar(
            "SELECT value FROM settings WHERE key='request_diagnostics_log_mode'",
        )
        .fetch_one(&database)
        .await
        .unwrap();
        assert_eq!(value, "debug");
        let profile: String = sqlx::query_scalar(
            "SELECT value FROM settings WHERE key='claude_code_version_profile'",
        )
        .fetch_one(&database)
        .await
        .unwrap();
        assert_eq!(profile, "2.1.280");
    }

    /// 新增表保持版本1数据，损坏的目录不登记为迁移成功。
    #[tokio::test]
    async fn proxy_migration_rejects_invalid_primary_key_before_ledger_commit() {
        let database = pool().await;
        apply(&database, &Uuid::new_v4().to_string(), Some(1))
            .await
            .unwrap();
        sqlx::query("CREATE TABLE proxy_routes(id TEXT,name TEXT,connection TEXT,public_url TEXT,expires_at TEXT,revision TEXT,observation TEXT,checked_at TEXT,status TEXT,created_at TEXT,updated_at TEXT)")
            .execute(&database).await.unwrap();
        assert!(
            apply(&database, &Uuid::new_v4().to_string(), None)
                .await
                .is_err()
        );
        let versions: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM system_schema_migrations")
            .fetch_one(&database)
            .await
            .unwrap();
        assert_eq!(versions, 1);
    }

    /// 台账摘要冲突在业务修改前明确拒绝。
    #[tokio::test]
    async fn corrupted_ledger_is_rejected() {
        let database = pool().await;
        apply(&database, &Uuid::new_v4().to_string(), None)
            .await
            .unwrap();
        sqlx::query("UPDATE system_schema_migrations SET checksum=$1")
            .bind("f".repeat(64))
            .execute(&database)
            .await
            .unwrap();
        assert!(
            apply(&database, &Uuid::new_v4().to_string(), None)
                .await
                .is_err()
        );
    }

    /// 旧程序保留兼容后续版本的结构与新写入。
    #[tokio::test]
    async fn compatible_newer_ledger_keeps_later_data() {
        let database = pool().await;
        let installed = apply(&database, &Uuid::new_v4().to_string(), None)
            .await
            .unwrap();
        let newer_version = installed["current_version"].as_i64().unwrap() + 1;
        sqlx::query("ALTER TABLE accounts ADD COLUMN synthetic_note TEXT")
            .execute(&database)
            .await
            .unwrap();
        sqlx::query("INSERT INTO system_schema_migrations VALUES($1,$2,$3,'synthetic-time',$4)")
            .bind(format!("gateway.synthetic.{newer_version}"))
            .bind(newer_version)
            .bind("a".repeat(64))
            .bind(Uuid::new_v4().to_string())
            .execute(&database)
            .await
            .unwrap();
        let result = apply(&database, &Uuid::new_v4().to_string(), None)
            .await
            .unwrap();
        assert_eq!(result["state"], "compatible_newer");
        assert_eq!(result["current_version"], newer_version);
        assert!(plan(&database, Some(0)).await.is_err());
    }

    /// 未登记旧库的必要 token 列缺失时保持台账为空。
    #[tokio::test]
    async fn missing_legacy_token_does_not_receive_a_ledger() {
        let database = pool().await;
        migrate_legacy(&database, "sqlite").await.unwrap();
        sqlx::query("ALTER TABLE accounts DROP COLUMN token")
            .execute(&database)
            .await
            .unwrap();
        assert!(
            apply(&database, &Uuid::new_v4().to_string(), None)
                .await
                .is_err()
        );
        let count: i64 = sqlx::query_scalar(
            "SELECT COUNT(*) FROM sqlite_master WHERE name='system_schema_migrations'",
        )
        .fetch_one(&database)
        .await
        .unwrap();
        assert_eq!(count, 0);
    }

    /// 已完成版本仍复核实际结构，拒绝损坏后的再次成功回执。
    #[tokio::test]
    async fn registered_schema_damage_is_rejected() {
        let database = pool().await;
        apply(&database, &Uuid::new_v4().to_string(), None)
            .await
            .unwrap();
        sqlx::query("ALTER TABLE accounts DROP COLUMN token")
            .execute(&database)
            .await
            .unwrap();
        assert!(plan(&database, None).await.is_err());
        assert!(
            apply(&database, &Uuid::new_v4().to_string(), None)
                .await
                .is_err()
        );
    }

    /// 账号核心主键类型异常在结构迁移前明确拒绝。
    #[tokio::test]
    async fn incompatible_legacy_primary_key_is_rejected() {
        let database = pool().await;
        sqlx::query("CREATE TABLE accounts(id TEXT PRIMARY KEY,email TEXT,token TEXT,status TEXT,device_id TEXT,canonical_env TEXT)")
            .execute(&database).await.unwrap();
        assert!(
            apply(&database, &Uuid::new_v4().to_string(), None)
                .await
                .is_err()
        );
    }

    /// v26 升级到 v27 时按现行规则一次性回填 admin_outcome 并启用覆盖索引。
    #[tokio::test]
    async fn request_diagnostics_admin_outcome_migration_backfills_v26_rows() {
        use sqlx::Row;
        let database = pool().await;
        assert_eq!(
            apply(&database, &Uuid::new_v4().to_string(), Some(26))
                .await
                .unwrap()["current_version"],
            26
        );
        let ts = "2026-12-09T12:00:00.000Z";
        let root_ok = r#"{"request_id":"req-ok","started_at":"2026-12-09T12:00:00.000Z","finished_at":"2026-12-09T12:00:01.000Z","status_code":200,"account_id":1,"response_request_id":null,"outcome":"success","error_stage":null,"attempt_count":1}"#;
        let root_done = r#"{"request_id":"req-agy-done","started_at":"2026-12-09T12:00:00.000Z","finished_at":"2026-12-09T12:00:02.000Z","status_code":200,"account_id":2,"response_request_id":null,"outcome":"incomplete","error_stage":"native_control","attempt_count":1}"#;
        let att_done = r#"{"attempt_id":"att-done","request_id":"req-agy-done","ordinal":1,"account_id":2,"profile_version":"2.1.293","profile_selection":"fixed","parameters":{},"sessions":{},"started_at":"2026-12-09T12:00:00.000Z","finished_at":"2026-12-09T12:00:02.000Z","ttft_ms":10,"first_output_ms":100,"duration_ms":200,"status_code":200,"upstream_request_id":null,"response_model":null,"response_message_hash":null,"stop_reason":null,"tokens":{},"partial":true,"outcome":"incomplete","error_stage":"native_control","error_type":null,"retry_reason":null,"context":{"platform":"antigravity","kernel":"agy_tui","agy_protocol_version":2,"control_state":"completed","control_observed_at":"2026-12-09T12:00:03.000Z","tui_completed_without_stop":true}}"#;
        let root_err = r#"{"request_id":"req-agy-err","started_at":"2026-12-09T12:00:00.000Z","finished_at":"2026-12-09T12:00:02.000Z","status_code":200,"account_id":2,"response_request_id":null,"outcome":"incomplete","error_stage":"native_control","attempt_count":1}"#;
        let att_err = r#"{"attempt_id":"att-err","request_id":"req-agy-err","ordinal":1,"account_id":2,"profile_version":"2.1.293","profile_selection":"fixed","parameters":{},"sessions":{},"started_at":"2026-12-09T12:00:00.000Z","finished_at":"2026-12-09T12:00:02.000Z","ttft_ms":10,"first_output_ms":100,"duration_ms":200,"status_code":200,"upstream_request_id":null,"response_model":null,"response_message_hash":null,"stop_reason":null,"tokens":{},"partial":true,"outcome":"incomplete","error_stage":"native_control","error_type":null,"retry_reason":null,"context":{"platform":"antigravity","kernel":"agy_tui","agy_protocol_version":2,"control_state":null}}"#;
        for (id, plat, outcome, json) in [
            ("req-ok", "claude_code", "success", root_ok),
            ("req-agy-done", "antigravity", "incomplete", root_done),
            ("req-agy-err", "antigravity", "incomplete", root_err),
        ] {
            sqlx::query("INSERT INTO request_diagnostics(request_id,started_at,finished_at,outcome,summary_json,platform) VALUES($1,$2,$2,$3,$4,$5)")
                .bind(id).bind(ts).bind(outcome).bind(json).bind(plat)
                .execute(&database).await.unwrap();
        }
        for (aid, rid, json) in [("att-done", "req-agy-done", att_done), ("att-err", "req-agy-err", att_err)] {
            sqlx::query("INSERT INTO request_diagnostic_attempts(attempt_id,request_id,ordinal,account_id,started_at,finished_at,summary_json,platform) VALUES($1,$2,1,2,$3,$3,$4,'antigravity')")
                .bind(aid).bind(rid).bind(ts).bind(json)
                .execute(&database).await.unwrap();
        }

        assert_eq!(
            apply(&database, &Uuid::new_v4().to_string(), None)
                .await
                .unwrap()["current_version"],
            32
        );
        let rows: Vec<(String, String)> = sqlx::query_as(
            "SELECT request_id, admin_outcome FROM request_diagnostics ORDER BY request_id",
        )
        .fetch_all(&database)
        .await
        .unwrap();
        assert_eq!(
            rows,
            vec![
                ("req-agy-done".into(), "completed".into()),
                ("req-agy-err".into(), "incomplete".into()),
                ("req-ok".into(), "success".into()),
            ]
        );
        let plan_rows = sqlx::query(
            "EXPLAIN QUERY PLAN SELECT COUNT(*), SUM(CASE WHEN admin_outcome='in_progress' THEN 1 ELSE 0 END) FROM request_diagnostics WHERE started_at >= '2026-12-01T00:00:00.000Z'",
        )
        .fetch_all(&database)
        .await
        .unwrap();
        let details: Vec<String> = plan_rows
            .iter()
            .map(|row| row.try_get::<String, _>("detail").unwrap())
            .collect();
        assert!(
            details
                .iter()
                .any(|d| d.contains("COVERING INDEX request_diagnostics_time_admin_outcome")),
            "expected covering index plan, got: {details:?}"
        );
        let latest_rows = sqlx::query(
            "EXPLAIN QUERY PLAN SELECT attempt_id FROM request_diagnostic_attempts WHERE request_id='req-agy-done' ORDER BY ordinal DESC, attempt_id DESC LIMIT 1",
        )
        .fetch_all(&database)
        .await
        .unwrap();
        let latest_details: Vec<String> = latest_rows
            .iter()
            .map(|row| row.try_get::<String, _>("detail").unwrap())
            .collect();
        assert!(
            latest_details
                .iter()
                .any(|d| d.contains("request_diagnostic_attempts_latest"))
                && !latest_details.iter().any(|d| d.contains("TEMP B-TREE")),
            "expected latest attempt index without temp b-tree, got: {latest_details:?}"
        );
    }

    /// connect_sqlite 启用内存临时区，大批量 v27 迁移及回滚后二次升级回填不漏行。
    #[tokio::test]
    async fn sqlite_connection_uses_memory_temp_store_for_bulk_v27_backfill() {
        sqlx::any::install_default_drivers();
        let dir = std::env::temp_dir().join(format!("gw-v27-temp-store-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let db_file = dir.join("gateway.sqlite");
        let database = crate::store::db::init_db("sqlite", db_file.to_str().unwrap())
            .await
            .unwrap();
        let temp_store: i64 = sqlx::query_scalar("PRAGMA temp_store")
            .fetch_one(&database)
            .await
            .unwrap();
        assert_eq!(temp_store, 2, "expected PRAGMA temp_store=MEMORY (2)");

        assert_eq!(
            apply(&database, &Uuid::new_v4().to_string(), Some(26))
                .await
                .unwrap()["current_version"],
            26
        );
        let ts = "2026-12-09T12:00:00.000Z";
        let mut tx = database.begin().await.unwrap();
        for i in 0..1200usize {
            let id = format!("bulk-ok-{i:04}");
            sqlx::query("INSERT INTO request_diagnostics(request_id,started_at,finished_at,outcome,summary_json,platform) VALUES($1,$2,$2,'success','{}','claude_code')")
                .bind(&id).bind(ts)
                .execute(&mut *tx).await.unwrap();
        }
        for i in 0..550usize {
            let id = format!("bulk-agy-{i:04}");
            sqlx::query("INSERT INTO request_diagnostics(request_id,started_at,finished_at,outcome,summary_json,platform) VALUES($1,$2,$2,'incomplete','{}','antigravity')")
                .bind(&id).bind(ts)
                .execute(&mut *tx).await.unwrap();
        }
        tx.commit().await.unwrap();

        assert_eq!(
            apply(&database, &Uuid::new_v4().to_string(), None)
                .await
                .unwrap()["current_version"],
            32
        );
        let empty: i64 = sqlx::query_scalar(
            "SELECT COUNT(*) FROM request_diagnostics WHERE admin_outcome=''",
        )
        .fetch_one(&database)
        .await
        .unwrap();
        let ok_count: i64 = sqlx::query_scalar(
            "SELECT COUNT(*) FROM request_diagnostics WHERE admin_outcome='success'",
        )
        .fetch_one(&database)
        .await
        .unwrap();
        let incomplete_count: i64 = sqlx::query_scalar(
            "SELECT COUNT(*) FROM request_diagnostics WHERE admin_outcome='incomplete'",
        )
        .fetch_one(&database)
        .await
        .unwrap();
        assert_eq!(empty, 0);
        assert_eq!(ok_count, 1200);
        assert_eq!(incomplete_count, 550);

        // 模拟回滚期间旧版本写入未物化记录，二次升级启动回填应幂等补齐。
        sqlx::query("INSERT INTO request_diagnostics(request_id,started_at,finished_at,outcome,summary_json,platform) VALUES('rollback-new',$1,$1,'upstream_error','{}','claude_code')")
            .bind(ts)
            .execute(&database)
            .await
            .unwrap();
        migrate(&database, "sqlite").await.unwrap();
        let after_rollback: String = sqlx::query_scalar(
            "SELECT admin_outcome FROM request_diagnostics WHERE request_id='rollback-new'",
        )
        .fetch_one(&database)
        .await
        .unwrap();
        assert_eq!(after_rollback, "upstream_error");
        database.close().await;
        std::fs::remove_dir_all(&dir).ok();
    }

    /// 核对迁移 #32 升级、全路径原子双写及旧网关回滚改回 2.1.293 时的覆盖列失效语义。@return 无。
    #[tokio::test]
    async fn tui_cli_version_354_migration_and_rollback_compatibility() {
        use crate::model::account::TuiCliVersion;

        let database = pool().await;
        let op = Uuid::new_v4().to_string();
        assert_eq!(
            apply(&database, &op, Some(31)).await.unwrap()["current_version"],
            31
        );
        sqlx::query(
            "INSERT INTO accounts(id,email,token,device_id,platform,request_backend,tui_cli_version)
             VALUES (71,'old293@example.test','synthetic','fixture','claude_code','tui_v2','2.1.293'),
                    (72,'old321@example.test','synthetic','fixture','claude_code','tui_v2','2.1.321')",
        )
        .execute(&database)
        .await
        .unwrap();

        assert_eq!(
            apply(&database, &Uuid::new_v4().to_string(), None)
                .await
                .unwrap()["current_version"],
            32
        );
        assert_eq!(
            plan(&database, Some(31)).await.unwrap()["state"],
            "compatible_newer"
        );
        let store = AccountStore::new(database.clone(), "sqlite".into());
        let template = store.get_by_id(71).await.unwrap();
        assert_eq!(template.tui_cli_version, TuiCliVersion::V293);
        // 历史已退役的 2.1.321 存量行读出时平滑降级至 2.1.293，不破坏旧库升级兼容性。
        assert_eq!(store.get_by_id(72).await.unwrap().tui_cli_version, TuiCliVersion::V293);

        // 1. AccountStore::create 原子双写 V354（基础列 2.1.293 + 覆盖列 2.1.354），回滚旧网关直接落回 2.1.293。
        let mut created = template.clone();
        created.id = 0;
        created.name = "new354".into();
        created.email = "new354@example.test".into();
        created.device_id = "fixture-354".into();
        created.tui_cli_version = TuiCliVersion::V354;
        store.create(&mut created).await.unwrap();
        let cols: (String, String) = sqlx::query_as(
            "SELECT tui_cli_version, COALESCE(tui_cli_version_override, '') FROM accounts WHERE id=$1",
        )
        .bind(created.id)
        .fetch_one(&database)
        .await
        .unwrap();
        assert_eq!(cols, ("2.1.293".into(), "2.1.354".into()));
        assert_eq!(
            store.get_by_id(created.id).await.unwrap().tui_cli_version,
            TuiCliVersion::V354
        );

        // 2. AccountStore::update 不含 tui_cli_version 时保留覆盖列；update_with_system_prompt 切回 293 时清空覆盖列。
        created.name = "renamed354".into();
        store.update(&created).await.unwrap();
        assert_eq!(
            store.get_by_id(created.id).await.unwrap().tui_cli_version,
            TuiCliVersion::V354
        );
        created.tui_cli_version = TuiCliVersion::V293;
        store
            .update_with_system_prompt(&created, &["tui_cli_version"])
            .await
            .unwrap();
        let cols: (String, String) = sqlx::query_as(
            "SELECT tui_cli_version, COALESCE(tui_cli_version_override, '') FROM accounts WHERE id=$1",
        )
        .bind(created.id)
        .fetch_one(&database)
        .await
        .unwrap();
        assert_eq!(cols, ("2.1.293".into(), "".into()));
        let is_null: i64 = sqlx::query_scalar(
            "SELECT tui_cli_version_override IS NULL FROM accounts WHERE id=$1",
        )
        .bind(created.id)
        .fetch_one(&database)
        .await
        .unwrap();
        assert_eq!(is_null, 1);
        assert_eq!(
            store.get_by_id(created.id).await.unwrap().tui_cli_version,
            TuiCliVersion::V293
        );

        // 3. AccountStore::update_options 原子双写 V354。
        created.tui_cli_version = TuiCliVersion::V354;
        store
            .update_options(&created, &["name", "tui_cli_version"])
            .await
            .unwrap();
        assert_eq!(
            store.get_by_id(created.id).await.unwrap().tui_cli_version,
            TuiCliVersion::V354
        );

        // 4. 模拟回滚旧网关后改写基础列为 2.1.321 再切回 2.1.293（旧网关仅写基础列），触发器须已持久清空覆盖列。
        sqlx::query("UPDATE accounts SET tui_cli_version='2.1.321' WHERE id=$1")
            .bind(created.id)
            .execute(&database)
            .await
            .unwrap();
        let cleared: i64 = sqlx::query_scalar(
            "SELECT tui_cli_version_override IS NULL FROM accounts WHERE id=$1",
        )
        .bind(created.id)
        .fetch_one(&database)
        .await
        .unwrap();
        assert_eq!(cleared, 1);
        assert_eq!(
            store.get_by_id(created.id).await.unwrap().tui_cli_version,
            TuiCliVersion::V293
        );
        // 旧网关再改回 2.1.293 后重升新网关，不得将残留覆盖值误还原为 2.1.354。
        sqlx::query("UPDATE accounts SET tui_cli_version='2.1.293' WHERE id=$1")
            .bind(created.id)
            .execute(&database)
            .await
            .unwrap();
        assert_eq!(
            store.get_by_id(created.id).await.unwrap().tui_cli_version,
            TuiCliVersion::V293
        );

        // 5. 新网关从 2.1.293 直接切 2.1.354（同语句双写两列），触发器不得误清空新的覆盖值。
        created.tui_cli_version = TuiCliVersion::V293;
        store
            .update_options(&created, &["tui_cli_version"])
            .await
            .unwrap();
        created.tui_cli_version = TuiCliVersion::V354;
        store
            .update_options(&created, &["tui_cli_version"])
            .await
            .unwrap();
        assert_eq!(
            store.get_by_id(created.id).await.unwrap().tui_cli_version,
            TuiCliVersion::V354
        );
        // 6. 预发布旧双写行 ('2.1.321', '2.1.354') 经两个更新入口再次保存 V354 时，须原子转换为 ('2.1.293', '2.1.354') 且不得触发清理。
        for use_options in [false, true] {
            sqlx::query("UPDATE accounts SET tui_cli_version_override=NULL WHERE id=$1")
                .bind(created.id)
                .execute(&database)
                .await
                .unwrap();
            sqlx::query(
                "UPDATE accounts SET tui_cli_version='2.1.321', tui_cli_version_override='2.1.354' WHERE id=$1",
            )
            .bind(created.id)
            .execute(&database)
            .await
            .unwrap();
            assert_eq!(
                store.get_by_id(created.id).await.unwrap().tui_cli_version,
                TuiCliVersion::V354
            );
            created.tui_cli_version = TuiCliVersion::V354;
            if use_options {
                store
                    .update_options(&created, &["tui_cli_version"])
                    .await
                    .unwrap();
            } else {
                store
                    .update_with_system_prompt(&created, &["tui_cli_version"])
                    .await
                    .unwrap();
            }
            let migrated: (String, String) = sqlx::query_as(
                "SELECT tui_cli_version, COALESCE(tui_cli_version_override, '') FROM accounts WHERE id=$1",
            )
            .bind(created.id)
            .fetch_one(&database)
            .await
            .unwrap();
            assert_eq!(migrated, ("2.1.293".into(), "2.1.354".into()));
            assert_eq!(
                store.get_by_id(created.id).await.unwrap().tui_cli_version,
                TuiCliVersion::V354
            );
        }
        // 7. 拒绝反序列化已退役的 2.1.321 写入值。
        assert!(serde_json::from_str::<TuiCliVersion>("\"2.1.321\"").is_err());
    }

    /// P0-01 回归：真实已迁移 SQLite 在 `plan()` 返回 `state="ready"` 且全部步骤 completed 时通过待机校验，
    /// 未迁移或缺少步骤的数据库被拒绝，防止零迁移待机启动崩溃。
    #[tokio::test]
    async fn standby_schema_plan_accepts_migrated_sqlite_and_rejects_pending() {
        use super::verify_standby_schema_plan;
        use serde_json::json;

        install_default_drivers();
        let dir = std::env::temp_dir().join(format!("v3-standby-mig-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let db_path = dir.join("gateway.sqlite");
        let _cleanup = scopeguard::guard(dir, |p| {
            let _ = std::fs::remove_dir_all(p);
        });
        let dsn = format!("sqlite://{}?mode=rwc", db_path.display());
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect(&dsn)
            .await
            .unwrap();

        // 1. 全新空库存在 pending 步骤：待机校验必须拒绝。
        let pending_plan = plan(&pool, None).await.unwrap();
        assert_eq!(pending_plan["state"], "ready");
        assert!(
            verify_standby_schema_plan(&pending_plan).is_err(),
            "存在待执行迁移步骤的库绝不可直接待机启动"
        );

        // 2. 执行完整迁移后再次只读 plan()：返回 state="ready" 且 current==target，待机校验必须通过！
        migrate(&pool, "sqlite").await.unwrap();
        let ready_plan = plan(&pool, None).await.unwrap();
        assert_eq!(ready_plan["state"], "ready");
        assert_eq!(ready_plan["current_version"], ready_plan["target_version"]);
        verify_standby_schema_plan(&ready_plan)
            .expect("已迁移至目标版本的真实 SQLite 必须通过 Standby 校验");

        // 3. 兼容更新版本（compatible_newer）亦允许通过。
        let newer = json!({"state": "compatible_newer", "current_version": 99, "target_version": 32, "steps": []});
        verify_standby_schema_plan(&newer).expect("compatible_newer 应放行");
    }

    /// 回归：在线增量迁移 `apply_online` 在老网关热连接池持续并发读写交错下，
    /// 依靠事务内先写后读写锁抢占绝不触发 `SQLITE_BUSY_SNAPSHOT`，返回有效 `ddl_duration_ms`，
    /// 且老连接池在 `ALTER TABLE ADD COLUMN` 后继续正常读写并保持幂等。
    #[tokio::test]
    async fn online_apply_survives_interleaved_writes_and_keeps_warm_pool_working() {
        use super::{apply_online, maintenance};
        use crate::store::db::{connect_sqlite, sqlite_connection_options};
        use std::sync::Arc;
        use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
        use std::time::Instant;

        install_default_drivers();
        let dir = std::env::temp_dir().join(format!("v3-online-ddl-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let db_path = dir.join("gateway.sqlite");
        let _cleanup = scopeguard::guard(dir, |p| {
            let _ = std::fs::remove_dir_all(p);
        });
        let dsn = db_path.to_string_lossy().to_string();
        let (init_opts, init_file) = sqlite_connection_options(&dsn, false).unwrap();
        let mig_pool = connect_sqlite(init_opts, &init_file).await.unwrap();

        // 1. 先离线迁移至 v31（留出 v32 ALTER TABLE accounts ADD COLUMN tui_cli_version_override 待在线执行）。
        apply(&mig_pool, &Uuid::new_v4().to_string(), Some(31))
            .await
            .unwrap();
        // 2. 启动独立的“老网关热连接池”并预热 accounts 表的真实读写。
        let (live_opts, live_file) = sqlite_connection_options(&dsn, false).unwrap();
        let live_pool = connect_sqlite(live_opts, &live_file).await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,email,token,device_id,platform,request_backend,tui_cli_version) \
             VALUES(91,'online@example.com','synthetic','dev-1','claude_code','tui_v2','2.1.293')",
        )
        .execute(&live_pool)
        .await
        .unwrap();
        let initial_email: String =
            sqlx::query_scalar("SELECT email FROM accounts WHERE id=91")
                .fetch_one(&live_pool)
                .await
                .unwrap();
        assert_eq!(initial_email, "online@example.com");

        // 3. 确定性并发写任务持续提交 accounts 更新，与 apply_online(..., Some(32)) 交错执行。
        let stop = Arc::new(AtomicBool::new(false));
        let writes_done = Arc::new(AtomicUsize::new(0));
        let writer_stop = Arc::clone(&stop);
        let writer_count = Arc::clone(&writes_done);
        let writer_pool = live_pool.clone();
        let writer = tokio::spawn(async move {
            let mut seq: i64 = 1;
            while !writer_stop.load(Ordering::Relaxed) {
                sqlx::query("UPDATE accounts SET priority=$1 WHERE id=91")
                    .bind(seq)
                    .execute(&writer_pool)
                    .await
                    .expect("老网关并发写入不得失败");
                let observed: i64 =
                    sqlx::query_scalar("SELECT priority FROM accounts WHERE id=91")
                        .fetch_one(&writer_pool)
                        .await
                        .expect("老网关并发读取不得失败");
                assert_eq!(observed, seq);
                seq += 1;
                writer_count.fetch_add(1, Ordering::Relaxed);
                tokio::time::sleep(std::time::Duration::from_millis(2)).await;
            }
        });
        // 等待并发写入确实开始后再触发在线迁移（带 5s 有界超时并监测写任务异常退出）。
        let wait_start = Instant::now();
        while writes_done.load(Ordering::Relaxed) < 3 {
            assert!(!writer.is_finished(), "并发写任务提前异常退出");
            assert!(
                wait_start.elapsed() < std::time::Duration::from_secs(5),
                "等待并发写任务启动超时"
            );
            tokio::time::sleep(std::time::Duration::from_millis(2)).await;
        }
        let op_id = Uuid::new_v4().to_string();
        let applied = apply_online(&mig_pool, &op_id, Some(32))
            .await
            .expect("在线增量迁移在并发写入交错下不得触发 SQLITE_BUSY_SNAPSHOT");
        assert_eq!(applied["current_version"], 32);
        assert!(applied["ddl_duration_ms"].as_u64().is_some());

        // 4. 在线迁移完成后继续让预热老连接池完成若干轮读写，确认 ALTER TABLE ADD COLUMN 不破坏既有连接池。
        let after_mark = writes_done.load(Ordering::Relaxed);
        let after_start = Instant::now();
        while writes_done.load(Ordering::Relaxed) < after_mark + 5 {
            assert!(!writer.is_finished(), "并发写任务在迁移后提前异常退出");
            assert!(
                after_start.elapsed() < std::time::Duration::from_secs(5),
                "等待并发写任务收尾超时"
            );
            tokio::time::sleep(std::time::Duration::from_millis(2)).await;
        }
        stop.store(true, Ordering::Relaxed);
        writer.await.unwrap();

        // 5. 幂等重跑返回 ddl_duration_ms == 0；且当台账已含两位数版本（>=10）并并发推进至 v32 时，
        // 事务内按数值 version 排序复核（ORDER BY system_schema_migrations.version）不得误报摘要冲突。
        let rerun = apply_online(&mig_pool, &Uuid::new_v4().to_string(), Some(32))
            .await
            .unwrap();
        assert_eq!(rerun["ddl_duration_ms"], 0);
        // 模拟两位数版本下的事务内已应用核对：验证已写入 v32 后重验 v31/v32 均通过。
        let plan_after = plan(&mig_pool, Some(32)).await.unwrap();
        assert_eq!(plan_after["current_version"], 32);
        let bad_args = vec![
            "claude-code-gateway".to_string(),
            "database-migrations".to_string(),
            "plan".to_string(),
            "--operation-id".to_string(),
            Uuid::new_v4().to_string(),
            "--target-version".to_string(),
            "32".to_string(),
            "--online".to_string(),
        ];
        assert!(maintenance(&bad_args).await.is_err());

        let fresh = pool().await;
        assert!(
            apply_online(&fresh, &Uuid::new_v4().to_string(), Some(1))
                .await
                .is_err(),
            "baseline.1 含表重建，必须拒绝在线模式"
        );
        live_pool.close().await;
        mig_pool.close().await;
    }
}
