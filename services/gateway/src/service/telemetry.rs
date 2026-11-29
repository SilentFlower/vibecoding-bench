use crate::service::version_profile::is_event_logging_path;

/// 识别客户端的真实遥测端点。@param path 请求路径。@return 是否沿非生成请求转发。
pub fn is_telemetry_path(path: &str) -> bool {
    is_event_logging_path(path)
        || path.starts_with("/api/eval/")
        || path.starts_with("/api/claude_code/metrics")
        || path.starts_with("/api/claude_code/organizations/metrics_enabled")
}
