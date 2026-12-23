//! 固定AGY内核仅支持Linux x86_64，其余平台受控拒绝。
use std::sync::Arc;
use std::time::Duration;

use axum::response::Response;
use serde_json::{Value, json};
use tokio::time::Instant;

use sender_protocol::agy_contract::{
    AgyOperation, AgySession, AgySubmission, AgyToolCompletion,
};
use sender_protocol::error::AppError;
use sender_protocol::wire::SenderConfig;

/// 取消对账统一等待上限占位，保持与 Linux 实现接口一致。
pub(crate) const CANCEL_AWAIT_BUDGET: Duration = Duration::from_secs(5);

/// 取消对账结果占位枚举，保持跨平台接口一致。
#[derive(Debug)]
pub(crate) enum AgyCancelOutcome {
    Finalized {
        event: Value,
        tool_delivery_event: Option<Value>,
        search_result_emitted: bool,
    },
    Closing,
    Closed,
    Unknown,
}

/// 保持账号发送器在非目标平台上的接口可编译。
#[derive(Default)]
pub struct AgyPool;

impl AgyPool {
    /// 收口无执行体的平台。@return 空池已结束。
    pub(super) async fn shutdown_idle(&self) {}

    /// 拒绝非目标平台的请求取消。@param _request_id 原尝试。@param _api_token_id 原调用方。
    /// @param _first_output_timeout 首输出超时标记。@return 固定不可用错误。
    pub(crate) async fn cancel(
        &self,
        _request_id: &str,
        _api_token_id: i64,
        _first_output_timeout: bool,
    ) -> Result<(), AppError> {
        Err(AppError::ServiceUnavailable(
            "AGY内核需要Linux x86_64环境".into(),
        ))
    }

    /// 拒绝非目标平台的取消对账。@return 固定不可用错误。
    pub(crate) async fn cancel_await_finalized(
        &self,
        _request_id: &str,
        _api_token_id: i64,
        _first_output_timeout: bool,
        _budget: Duration,
    ) -> Result<AgyCancelOutcome, AppError> {
        Err(AppError::ServiceUnavailable(
            "AGY内核需要Linux x86_64环境".into(),
        ))
    }

    /// 拒绝非目标平台的工具回填。@param input 原输入。@param deadline 原截止。@return 固定错误。
    pub async fn finish_tools(
        &self,
        _input: AgyToolCompletion,
        _deadline: Instant,
    ) -> Result<Value, AppError> {
        Err(AppError::ServiceUnavailable(
            "AGY内核需要Linux x86_64环境".into(),
        ))
    }

    /// 非目标平台回落当前配置的 module_root。@return 配置路径。
    pub(crate) async fn route_module_root(
        &self,
        config: &SenderConfig,
        _previous_tool_attempt: Option<(&str, Option<&str>)>,
    ) -> String {
        config
            .agy
            .as_ref()
            .map(|agy| agy.module_root.clone())
            .unwrap_or_default()
    }

    /// 拒绝非目标平台的热加载。@return 固定不可用错误。
    pub(crate) async fn reload(
        self: &Arc<Self>,
        _config_path: &str,
        _expected_revision: &str,
        _timeout_budget: Duration,
    ) -> Result<Value, AppError> {
        Err(AppError::ServiceUnavailable(
            "AGY内核需要Linux x86_64环境".into(),
        ))
    }

    /// 拒绝不支持的平台执行。@param config 账号配置。@param config_path 私有配置。@param submission 原请求。@param deadline 原截止。@param operation 原操作。@param session 已验证的会话键。@param project_text 是否转发已归属正文。@param _write_started 写入边界输出标记。@return 固定不可用错误。
    pub(super) async fn submit(
        self: &Arc<Self>,
        _config: &SenderConfig,
        _config_path: &str,
        _submission: AgySubmission,
        _deadline: Instant,
        _operation: AgyOperation,
        _session: Option<AgySession<'_>>,
        _previous_tool_attempt: Option<(&str, Option<&str>)>,
        _project_text: bool,
        _write_started: &mut bool,
    ) -> Result<Response, AppError> {
        Err(AppError::ServiceUnavailable(
            "AGY内核需要Linux x86_64环境".into(),
        ))
    }

    /// 拒绝非目标平台的容量操作。@param config_path 私有配置入口。@param authorize 原鉴权。@return 固定不可用错误。
    pub(super) async fn apply_capacity(
        self: &Arc<Self>,
        _config_path: &str,
        _authorize: impl FnOnce(&SenderConfig) -> Result<(), AppError>,
    ) -> Result<usize, AppError> {
        Err(AppError::ServiceUnavailable(
            "AGY内核需要Linux x86_64环境".into(),
        ))
    }

    /// 返回本平台已知的零进程活动。@return 零。
    pub async fn active(&self) -> u64 {
        0
    }

    /// 返回受控平台状态。@return 不支持状态。
    pub async fn status(&self, _config: &SenderConfig) -> Value {
        json!({"state":"unsupported"})
    }
}
