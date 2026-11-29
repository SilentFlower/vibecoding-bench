//! 退役 Claude 旧生成器时转换账号路由并移除旧设置。

use sha2::{Digest, Sha256};
use sqlx::AnyConnection;

/// 版本 17 退役的设置键，管理设置接口继续过滤旧客户端的载荷。
pub(crate) const RETIRED_SETTINGS: &[&str] = &[
    "bootstrap_additional_model_options",
    "bootstrap_model_options_mode",
    "claude_code_context_sanitizer_mode",
    "intercept_cli_bg_status_classifier_identity_injection_enabled",
    "intercept_warmup_non_stream_aux_enabled",
    "intercept_warmup_non_stream_aux_mode",
    "log_429_request_body_limit",
    "log_429_request_enabled",
    "log_non_stream_request_enabled",
    "message_body_order_fingerprint_enabled",
    "message_top_field_filter_enabled",
    "non_stream_probe_cache_enabled",
    "passthrough_os_version",
    "passthrough_shell",
    "passthrough_working_dir",
    "session_hello_probe_enabled",
    "session_hello_probe_failure_cooldown_secs",
    "session_hello_probe_strict",
    "session_hello_probe_success_ttl_secs",
    "session_hello_probe_timeout_secs",
    "tui_direct_only",
    "tui_local_agent_summary",
];

/// 返回冻结的数据迁移源码摘要。@return SHA-256。
pub(crate) fn checksum() -> String {
    format!(
        "{:x}",
        Sha256::digest(include_bytes!("claude_legacy_retirement.rs"))
    )
}

/// 在同一事务转换 Claude 生效值与待切目标，保留 AGY 的旧占位。
/// @param connection 当前迁移连接。@return 数据迁移结果。
pub(crate) async fn apply(connection: &mut AnyConnection) -> Result<(), sqlx::Error> {
    // 从 V2 退出的意向仍按旧绑定排空。已经等到目标为 V1 的意向可以清空。
    sqlx::query(
        "UPDATE tui_backend_intents
         SET target=CASE WHEN target<>'legacy' THEN target
                         WHEN account_id IN (SELECT id FROM accounts WHERE request_backend='tui_v2') THEN 'native293'
                         ELSE '' END,
             binding=CASE WHEN target='legacy' AND account_id IN
                 (SELECT id FROM accounts WHERE request_backend IN ('legacy','native293')) THEN '' ELSE binding END,
             revision=revision+1
         WHERE account_id IN (SELECT id FROM accounts WHERE platform='claude_code'
             AND (request_backend='legacy' OR tui_backend_intents.target='legacy'))",
    )
    .execute(&mut *connection)
    .await?;
    sqlx::query(
        "UPDATE accounts SET request_backend='native293'
         WHERE platform='claude_code' AND request_backend='legacy'",
    )
    .execute(&mut *connection)
    .await?;
    for key in RETIRED_SETTINGS {
        sqlx::query("DELETE FROM settings WHERE key=$1")
            .bind(*key)
            .execute(&mut *connection)
            .await?;
    }
    Ok(())
}
