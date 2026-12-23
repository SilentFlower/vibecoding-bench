use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};

/// 应用统一错误类型及其 HTTP 响应映射。
#[derive(Clone, Debug, thiserror::Error)]
pub enum AppError {
    #[error("not found")]
    NotFound,
    #[error("bad request: {0}")]
    BadRequest(String),
    /// 原 V2 工具回执已完成，准备阶段可重新核对该轮的历史分支资格。
    #[error("bad request: {0}")]
    TuiReceiptCompleted(String),
    /// V2 工具组已改变，原请求可以重新核对恢复凭据。
    #[error("bad request: {0}")]
    TuiReceiptChanged(String),
    /// 账号交互 CLI 无法保留此请求的输入语义，准备阶段拒绝且未提交模型。
    #[error("此请求的内容或工具约定尚不受当前交互式 V2 支持")]
    TuiInputUnsupported,
    /// 绑定的准备源按 native293 业务合同拒绝输入，仅公开预先登记的错误分类。
    #[error("{message}")]
    TuiInput {
        status: StatusCode,
        code: &'static str,
        message: &'static str,
        /// 准备通道核验的固定诊断码。
        detail: Option<&'static str>,
    },
    /// 子代理在本地交互进程等待期内未取得名额。
    #[error("当前 V2 账号的交互进程名额暂满，请稍后重试")]
    TuiSubagentCapacity,
    /// 同形工具等不到可核验的 Agent 配对，必须在投递模型前拒绝。
    #[error("同提示子代理缺少可核验的工具归属。请使用不同提示，或等待后台启动配对")]
    TuiSubagentAmbiguous,
    /// AGY 输入拒绝的公开分类和允许披露的字段路径。
    #[error("{message}")]
    AgyInput {
        reason: &'static str,
        message: &'static str,
        field: Option<String>,
    },
    /// 已鉴权的 AGY TUI 会话处于不可提交的生命周期状态。
    #[error("{reason}：{message}")]
    AgyTuiSession {
        reason: &'static str,
        message: &'static str,
    },
    /// 管理视图已过期，刷新后才能继续同一记录。
    #[error("{0}")]
    Conflict(String),
    #[error("unauthorized")]
    Unauthorized,
    #[error("too many requests: {0}")]
    TooManyRequests(String),
    /// AGY 模型返回的确证限流或配额耗尽。
    #[error("AGY 上游额度不足或触发限流")]
    AgyUpstreamQuota,
    /// 已归属的模型错误帧，只包含公开状态和标准字段。
    #[error("{message}")]
    AgyProvider {
        status: StatusCode,
        canonical: &'static str,
        message: String,
    },
    /// AGY 本地控制接口实际返回的 HTTP 错误状态。
    #[error("AGY 控制接口请求失败")]
    AgyControl(StatusCode),
    /// 原刷新操作的发起方或等待方尚未取得有效回执。
    #[error("AGY 账号凭据刷新失败或结果待核对")]
    AgyCredentialRefreshFailed,
    /// 当前请求等候原刷新操作时达到自己的截止时间。
    #[error("等待 AGY 账号凭据刷新超时，请重试")]
    AgyCredentialRefreshTimeout,
    /// 附件停滞且本轮正文尚未提交，原会话仍可重试。
    #[error("AGY 附件载入暂时停滞，请重试当前消息")]
    AgyAttachmentStalled,
    /// 已经接纳回填的原生工具轮未能正常收尾。
    #[error("AGY已接纳回填，但原工具轮收尾失败")]
    AgyToolTurnFailed,
    /// 当前监督器从未登记原工具作业，原进程已随上一次监督器退出。
    #[error("AGY原工具轮已不在执行进程中")]
    AgyToolTurnMissing,
    /// 续轮已有归属，但原响应无法从网关的短期缓存继续读取。
    #[error("AGY 工具轮的原响应暂时无法重读，请查询原请求状态")]
    AgyToolReplayUnavailable,
    /// 已有提交回执，公开响应的字节已到期回收。
    #[error("AGY 原工具回填响应已过期，请查询原请求状态")]
    AgyToolResponseExpired,
    /// 原工具续轮已经越过安全恢复边界，回包带可核对的 HTTP 根。
    #[error("AGY_TOOL_CONTINUATION_TERMINAL：{reason}（原请求 {request_id}）")]
    AgyToolContinuationTerminal {
        request_id: String,
        reason: &'static str,
    },
    /// 本地准入拒绝，携带保守重试提示，保持账号绑定。
    #[error("本地准入容量不足或等待超时")]
    AdmissionLimited { retry_after: u64 },
    /// 当前 sender 的独立模型提供方要求在此期限内暂停提交。
    #[error("本机模型提供方仍在限流等待期")]
    TuiProviderBackoff { retry_after: u64 },
    /// 发送前绑定 CAS 冲突，仅供网关重新选择，不能盲目提交。
    #[error("会话绑定已变化")]
    SchedulingConflict,
    #[error("bad gateway: {0}")]
    BadGateway(String),
    #[error("service unavailable: {0}")]
    ServiceUnavailable(String),
    /// 原发送器的准备通道或绑定失效，模型仍未提交。
    #[error("service unavailable: {0}")]
    TuiSenderUnavailable(String),
    /// 账号凭据已永久失效，需要停用账号并由管理员重新授权。
    #[error("permanent credential failure: {0}")]
    PermanentCredential(String),
    #[error("internal: {0}")]
    Internal(String),
}

impl From<sqlx::Error> for AppError {
    fn from(e: sqlx::Error) -> Self {
        match e {
            sqlx::Error::RowNotFound => AppError::NotFound,
            _ => AppError::Internal(e.to_string()),
        }
    }
}

impl From<sender_protocol::error::AppError> for AppError {
    fn from(error: sender_protocol::error::AppError) -> Self {
        use sender_protocol::error::AppError as P;
        match error {
            P::NotFound => Self::NotFound,
            P::BadRequest(v) => Self::BadRequest(v),
            P::TuiReceiptCompleted(v) => Self::TuiReceiptCompleted(v),
            P::TuiReceiptChanged(v) => Self::TuiReceiptChanged(v),
            P::TuiInputUnsupported => Self::TuiInputUnsupported,
            P::TuiInput { status, code, message, detail } => Self::TuiInput { status, code, message, detail },
            P::TuiSubagentCapacity => Self::TuiSubagentCapacity,
            P::TuiSubagentAmbiguous => Self::TuiSubagentAmbiguous,
            P::AgyInput { reason, message, field } => Self::AgyInput { reason, message, field },
            P::AgyTuiSession { reason, message } => Self::AgyTuiSession { reason, message },
            P::Conflict(v) => Self::Conflict(v),
            P::Unauthorized => Self::Unauthorized,
            P::TooManyRequests(v) => Self::TooManyRequests(v),
            P::AgyUpstreamQuota => Self::AgyUpstreamQuota,
            P::AgyProvider { status, canonical, message } => Self::AgyProvider { status, canonical, message },
            P::AgyControl(s) => Self::AgyControl(s),
            P::AgyCredentialRefreshFailed => Self::AgyCredentialRefreshFailed,
            P::AgyCredentialRefreshTimeout => Self::AgyCredentialRefreshTimeout,
            P::AgyAttachmentStalled => Self::AgyAttachmentStalled,
            P::AgyToolTurnFailed => Self::AgyToolTurnFailed,
            P::AgyToolTurnMissing => Self::AgyToolTurnMissing,
            P::AgyToolReplayUnavailable => Self::AgyToolReplayUnavailable,
            P::AgyToolResponseExpired => Self::AgyToolResponseExpired,
            P::AgyToolContinuationTerminal { request_id, reason } => Self::AgyToolContinuationTerminal { request_id, reason },
            P::AdmissionLimited { retry_after } => Self::AdmissionLimited { retry_after },
            P::TuiProviderBackoff { retry_after } => Self::TuiProviderBackoff { retry_after },
            P::SchedulingConflict => Self::SchedulingConflict,
            P::BadGateway(v) => Self::BadGateway(v),
            P::ServiceUnavailable(v) => Self::ServiceUnavailable(v),
            P::TuiSenderUnavailable(v) => Self::TuiSenderUnavailable(v),
            P::PermanentCredential(v) => Self::PermanentCredential(v),
            P::Internal(v) => Self::Internal(v),
        }
    }
}

impl From<AppError> for sender_protocol::error::AppError {
    fn from(error: AppError) -> Self {
        use sender_protocol::error::AppError as P;
        match error {
            AppError::NotFound => P::NotFound,
            AppError::BadRequest(v) => P::BadRequest(v),
            AppError::TuiReceiptCompleted(v) => P::TuiReceiptCompleted(v),
            AppError::TuiReceiptChanged(v) => P::TuiReceiptChanged(v),
            AppError::TuiInputUnsupported => P::TuiInputUnsupported,
            AppError::TuiInput { status, code, message, detail } => P::TuiInput { status, code, message, detail },
            AppError::TuiSubagentCapacity => P::TuiSubagentCapacity,
            AppError::TuiSubagentAmbiguous => P::TuiSubagentAmbiguous,
            AppError::AgyInput { reason, message, field } => P::AgyInput { reason, message, field },
            AppError::AgyTuiSession { reason, message } => P::AgyTuiSession { reason, message },
            AppError::Conflict(v) => P::Conflict(v),
            AppError::Unauthorized => P::Unauthorized,
            AppError::TooManyRequests(v) => P::TooManyRequests(v),
            AppError::AgyUpstreamQuota => P::AgyUpstreamQuota,
            AppError::AgyProvider { status, canonical, message } => P::AgyProvider { status, canonical, message },
            AppError::AgyControl(s) => P::AgyControl(s),
            AppError::AgyCredentialRefreshFailed => P::AgyCredentialRefreshFailed,
            AppError::AgyCredentialRefreshTimeout => P::AgyCredentialRefreshTimeout,
            AppError::AgyAttachmentStalled => P::AgyAttachmentStalled,
            AppError::AgyToolTurnFailed => P::AgyToolTurnFailed,
            AppError::AgyToolTurnMissing => P::AgyToolTurnMissing,
            AppError::AgyToolReplayUnavailable => P::AgyToolReplayUnavailable,
            AppError::AgyToolResponseExpired => P::AgyToolResponseExpired,
            AppError::AgyToolContinuationTerminal { request_id, reason } => P::AgyToolContinuationTerminal { request_id, reason },
            AppError::AdmissionLimited { retry_after } => P::AdmissionLimited { retry_after },
            AppError::TuiProviderBackoff { retry_after } => P::TuiProviderBackoff { retry_after },
            AppError::SchedulingConflict => P::SchedulingConflict,
            AppError::BadGateway(v) => P::BadGateway(v),
            AppError::ServiceUnavailable(v) => P::ServiceUnavailable(v),
            AppError::TuiSenderUnavailable(v) => P::TuiSenderUnavailable(v),
            AppError::PermanentCredential(v) => P::PermanentCredential(v),
            AppError::Internal(v) => P::Internal(v),
        }
    }
}

impl IntoResponse for AppError {
    fn into_response(self) -> Response {
        sender_protocol::error::AppError::from(self).into_response()
    }
}
