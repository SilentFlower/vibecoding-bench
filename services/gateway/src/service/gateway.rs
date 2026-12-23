mod config;
mod count_tokens;
mod dispatch;
mod forward;
mod intercept;
pub(in crate::service) mod safeguard_fallback;
mod sanitize_and_metrics;
mod stream_and_codec;

use config::*;
use count_tokens::*;
use forward::*;
use intercept::*;
use sanitize_and_metrics::*;
use stream_and_codec::*;

pub use config::{AutoModeClassifierMode, AutoModeSafeguardMode, CliBgStatusClassifierMode};
pub(super) use config::parse_fable_weekly_usage_limit_percent;
pub(crate) use stream_and_codec::{extract_passive_usage, extract_rejected_passive_usage_windows};
pub(super) use stream_and_codec::{is_passive_usage_header, request_slot_units, response_content_codings};

use crate::service::session_policy_block::{self, SessionPolicyBlockService};
use axum::Error as AxumError;
use axum::Json;
use axum::body::{Body, to_bytes};
use axum::extract::Request;
use axum::http::{
    HeaderMap, HeaderValue, Method, StatusCode,
    header::{CONTENT_ENCODING, CONTENT_LENGTH, CONTENT_TYPE, TRANSFER_ENCODING},
};
use axum::response::{IntoResponse, Response};
use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use bytes::Bytes;
use chrono::{DateTime, Utc};
use http_body_util::LengthLimitError;
use percent_encoding::percent_decode_str;
use serde_json::{Value as JsonValue, json};
use sha2::{Digest, Sha256};
use std::borrow::Cow;
use std::collections::{BTreeSet, HashMap};
use std::error::Error;
use std::future::Future;
use std::io::Read;
use std::mem::take;
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::sync::RwLock;
use tokio::time::{Instant as TokioInstant, timeout_at};
use tracing::{debug, info, warn};
use uuid::Uuid;

use crate::error::AppError;
use crate::model::account::{
    Account, AccountAuthType, AccountPromptPlacement, AccountStatus, CLAUDE_SUBAGENT_INSTRUCTION,
    TuiSystemPromptPolicy,
};
use crate::model::api_token::{ApiToken, ApiTokenStatus};
use crate::model::request_diagnostics::{
    DiagnosticParameters, NATIVE_OBSERVATION_HEADER, NativeRequestObservation, RequestLogMode,
    TuiBodySource, TuiInstructionLocation, TuiSessionOrigin,
};
use crate::model::request_usage::RequestUsage;
use crate::service::access_policy::{
    AccessPolicy, DEFAULT_ALLOWED_CLAUDE_CODE_VERSIONS, DEFAULT_ALLOWED_USER_AGENTS,
    DEFAULT_BLOCKED_CLAUDE_CODE_VERSIONS, access_policy_error_response,
};
use crate::service::account::{
    AccountSelectionContext, AccountService, AccountSlotPermit, DEFAULT_REQUEST_SLOT_UNITS,
    HAIKU_REQUEST_SLOT_UNITS, NATIVE_OAUTH_REVOKED_REASON, QueueWaitError, RateLimitDecision,
    UsageObservationKind,
};
use crate::service::diagnostics::{
    self, CURRENT_TRACE, RequestDiagnosticsConfig, RequestTraceGuard, TraceContext,
};
use crate::service::gemini::{self, GeminiService, MessagesIngress};
use crate::service::native_contract::NativeSourceVersion;
use crate::service::native_contract::{
    DEFAULT_TUI_V2_PRESSURE_RECLAIM_SECS, validate_idle_timeout,
};
use crate::service::native_error::{REJECTION_CAPTURE_HEADER, REJECTION_HEADER, rejection_reason};
use crate::service::native_prewarm::NativePrewarmer;
use crate::service::native_contract::NativeSubmission;
use crate::service::native_signature_repair::{
    CLEAR_THINKING, EMPTY_MESSAGE, NativeSignatureRepairs, SIGNATURE_ERROR_BODY_LIMIT,
    SignatureRejection, ThinkingRewrite, is_signature_rejection, thinking_rewrite,
};
use crate::service::request_body_codec::{
    INGRESS_BODY_LIMIT, RequestBodyCodecError, RequestBodyEncoding,
};
use crate::service::request_session::{RequestSession, SESSION_HEADER};
use crate::service::rewriter::{
    CacheControlTtlRewrite, ClientType, DisabledThinkingRewrite, FAST_MODE_BETA_TOKEN,
    MessageCacheControlRewrite, Rewriter, UpstreamSessionRewrite, collect_telemetry_session_ids,
    detect_client_type, extract_session_id_from_body, filter_account_beta_tokens,
    is_claude_code_billing_system_block, is_claude_code_identity_system_block,
    is_structured_haiku_title_request_for_profile, merge_anthropic_beta,
    order_context_1m_after_oauth, ordered_anthropic_headers, rewrite_disabled_thinking_to_adaptive,
    strip_empty_text_blocks,
};
use crate::service::runtime_transport::{
    self, PreparedRequest, tui_session_uuid as native_session_uuid,
};
use crate::service::system_update::{InferenceCutover, UpdateActivity};
use crate::service::tui_backend::{self, TUI_V2};
use crate::service::tui_native_drain::{
    NATIVE_FORK_BINDING, NativeTurn, ReceiptFork, active_agent_account, active_session_account,
    continuation_account, receipt_fork, recovery_row, summary_account,
};
use crate::service::tui_reconnect::{self, BeforeHeaders, Reconnects, Reservation};
use crate::service::tui_sender_response::RefusalProjectionFailure;
use crate::service::tui_tool_history::{
    self, COMPACT_SESSION_PREFIX, SERVER_SESSION_PREFIX, SUGGESTION_SESSION_PREFIX,
    TITLE_SESSION_PREFIX,
};
use crate::service::usage::{ReconnectUsage, UsageCapture};
use crate::service::v3_scheduling::{RequestPhase, SchedulingRequest};
use crate::service::version_profile::{
    COUNT_TOKENS_BETA_TOKEN, COUNT_TOKENS_BETA_TOKENS, ClaudeCodeProfile,
    ClaudeCodeProfileSelectionConfig, ClaudeCodeProfileSelectionMode, account_for_request_profile,
    default_profile, is_event_logging_path, profile_for_key, tls_profile_for_account,
};
use crate::store::cache::{UpstreamSessionPoolAction, UpstreamSessionPoolResolve};
use crate::store::diagnostics_store::DiagnosticsStore;
use crate::store::settings_store::DEFAULT_NATIVE_IDLE_TIMEOUT_SECS;
use crate::store::settings_store::{
    BLOCKED_CLIENT_TOOLS_KEY, CACHE_CONTROL_TTL_REWRITE_KEY, DEFAULT_ALLOW_SYSTEM_ROLE_MODELS,
    DEFAULT_BLOCKED_CLIENT_TOOLS, DEFAULT_CACHE_CONTROL_TTL_REWRITE,
    DEFAULT_CLAUDE_CODE_PROFILE_SELECTION_MODE_SETTING,
    DEFAULT_CLAUDE_CODE_VERSION_PROFILE_SETTING, DEFAULT_FABLE_STICKY_QUOTA_FALLBACK_ENABLED,
    DEFAULT_FABLE_WEEKLY_USAGE_LIMIT_PERCENT, DEFAULT_INTERCEPT_ASSISTANT_PREFILL_ENABLED,
    DEFAULT_INTERCEPT_ASSISTANT_PREFILL_MODELS, DEFAULT_INTERCEPT_AUTO_MODE_CLASSIFIER_STAGE1_MODE,
    DEFAULT_INTERCEPT_AUTO_MODE_CLASSIFIER_STAGE2_MODE, DEFAULT_INTERCEPT_AUTO_MODE_SAFEGUARD_MODE,
    DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODE,
    DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODELS,
    DEFAULT_INTERCEPT_WARMUP_AWAY_SUMMARY_ENABLED, DEFAULT_INTERCEPT_WARMUP_HAIKU_PROBE_ENABLED,
    DEFAULT_INTERCEPT_WARMUP_SUGGESTION_ENABLED, DEFAULT_INTERCEPT_WARMUP_TITLE_ENABLED,
    DEFAULT_MESSAGE_CACHE_CONTROL_REWRITE,
    DEFAULT_REQUEST_DIAGNOSTICS_LOG_MODE, DEFAULT_REQUEST_DIAGNOSTICS_REJECTED_BODY,
    DEFAULT_REWRITE_DISABLED_THINKING_ENABLED, DEFAULT_REWRITE_DISABLED_THINKING_MODELS,
    DEFAULT_STREAM_KEEPALIVE_ENABLED, DEFAULT_STREAM_KEEPALIVE_INTERVAL_SECS,
    DEFAULT_STREAM_UPSTREAM_IDLE_TIMEOUT_SECS, SUBAGENT_CACHE_CONTROL_TTL_REWRITE_KEY,
    SettingsStore,
};
use crate::store::tui_session_pool::PoolSession;
use crate::store::usage_store::UsageStore;
use crate::tlsfp::{
    TlsProfileId, configured_default_tls_profile, get_request_client_for_profile,
    set_configured_default_tls_profile,
};

/// 让 v3 的前置异步准备共用原期限；兼容路径不改变等待行为。
/// @param request 可选 v3 请求租约。
/// @param work 不包含实际上游提交的准备过程。
/// @return 原结果，或本地准入超时；不会重置计时器。
async fn await_preparation<F: Future>(
    request: Option<&SchedulingRequest>,
    work: F,
) -> Result<F::Output, AppError> {
    if let Some(request) = request {
        tokio::time::timeout_at(request.deadline(), work)
            .await
            .map_err(|_| AppError::AdmissionLimited { retry_after: 1 })
    } else {
        Ok(work.await)
    }
}

const UPSTREAM_BASE: &str = "https://api.anthropic.com";
const COUNT_TOKENS_PATH: &str = "/v1/messages/count_tokens";
const MAX_SCHEDULING_CONFLICT_RETRIES: u8 = 4;
/// 账号级 FIFO 排队的最长等待时长。超时后会降级到其他账号；队列上限仍由 concurrency 控制。
const SLOT_WAIT_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(120);
/// TTFB（Time To First Byte）超时：从 send() 到收到响应头的最长等待时间。
/// 握手 + 发请求 + 等上游开始响应，120s 足以覆盖非流式 Opus + 扩展思考场景；超过则认为上游卡住。
const UPSTREAM_TTFB_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(120);
/// 流式读间隔超时：两次 bytes_stream chunk 之间允许的最长静默时间。
/// Anthropic SSE 每几秒至少有一个 ping event，120s 无数据视为连接卡死。
/// 该超时不限制流总时长，健康长流（Opus 扩展思考等）可持续任意时间。
const UPSTREAM_STREAM_IDLE_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(120);
const STREAM_KEEPALIVE_BYTES: &[u8] = b": cc2api-keepalive\n\n";
const NATIVE_AUTH_ERROR_BODY_LIMIT: usize = 4096;
/// 上游错误响应日志最多输出的字符数，避免异常错误体刷屏。
const UPSTREAM_ERROR_LOG_BODY_LIMIT: usize = 4096;
/// stateful usage SSE 解析保留的最大未完成行长度。
/// stateful usage 旁路采样的最大响应体字节数。
///
/// 正常 Anthropic SSE 的 usage 会在尾部出现；这里仅在压缩响应上保留一份内部副本用于解压解析,
/// 不改变转发给 Claude Code 的原始响应字节。
/// 非流式单消息探针缓存固定 TTL。只缓存强特征探针,避免误缓存真实业务请求。
fn align_mapped_upstream_session_header(
    headers: &mut HashMap<String, String>,
    upstream_session_rewrite: &UpstreamSessionRewrite,
) {
    let Some(resolved) = upstream_session_rewrite.message.as_ref() else {
        return;
    };
    let Some(upstream_session_id) = resolved.upstream_session_id.as_deref() else {
        return;
    };
    // 抓包中的 warmup probe 允许 header/body 不同；这里只修复池实际改变 body session 的请求。
    if upstream_session_id == resolved.real_session_id {
        return;
    }
    headers.insert(
        "X-Claude-Code-Session-Id".into(),
        upstream_session_id.to_string(),
    );
}

/// 判断是否属于允许 Session header/body 不同的单 token 探针形状。
/// @param body 原始请求体，避免后续正文改写影响兼容分类。
/// @return 非流、无工具且只有一条 user 消息的整数单 token 请求返回 true。
fn is_session_header_alignment_probe(body: &serde_json::Value) -> bool {
    let no_tools = match body.get("tools") {
        None => true,
        Some(tools) => tools.as_array().is_some_and(|tools| tools.is_empty()),
    };
    body.get("max_tokens").and_then(|tokens| tokens.as_u64()) == Some(1)
        && !is_streaming_messages_request(body)
        && no_tools
        && body
            .get("messages")
            .and_then(|messages| messages.as_array())
            .is_some_and(|messages| {
                messages.len() == 1
                    && messages[0].get("role").and_then(|role| role.as_str()) == Some("user")
            })
}

/// 将普通 CC Messages 的已有非空 Session header 对齐到最终 body。
/// @param headers 已完成规范头名改写和池映射对齐的出站头。
/// @param path 不含查询参数的请求路径。
/// @param client_type 根据入站 UA 识别的客户端类型。
/// @param original_body 原始请求体，仅用于探针兼容分类。
/// @param rewritten_body 已完成全部正文改写和 CCH 封口的最终请求体。
/// @return 无；只更新可安全且保真表示为 HTTP header 的既有值，不改正文或补头。
fn align_claude_code_session_header(
    headers: &mut HashMap<String, String>,
    path: &str,
    client_type: ClientType,
    original_body: &serde_json::Value,
    rewritten_body: &serde_json::Value,
) {
    if path != "/v1/messages"
        || client_type != ClientType::ClaudeCode
        || is_session_header_alignment_probe(original_body)
    {
        return;
    }
    let Some(session_id) = extract_session_id_from_body(rewritten_body) else {
        return;
    };
    let Some(header) = headers.get_mut("X-Claude-Code-Session-Id") else {
        return;
    };
    // HTTP/1 会去掉头值首尾 SP/HTAB，直接跳过以保留原头和正文会话，不做修剪写回。
    if session_id.trim().is_empty()
        || session_id.starts_with([' ', '\t'])
        || session_id.ends_with([' ', '\t'])
        || header.trim().is_empty()
        || header == &session_id
        || HeaderValue::from_str(&session_id).is_err()
    {
        return;
    }
    *header = session_id;
}

fn unsupported_tui_generation_endpoint() -> AppError {
    AppError::TuiInput {
        status: StatusCode::UNPROCESSABLE_ENTITY,
        code: "claude_generation_endpoint_unsupported",
        message: "交互运行时 V2 的生成请求请使用 POST /v1/messages",
        detail: None,
    }
}

fn upstream_request_client(account: &Account) -> Result<reqwest::Client, AppError> {
    let profile = tls_profile_for_account(account, configured_default_tls_profile());
    get_request_client_for_profile(&account.proxy_url, profile).map_err(|_| {
        // 代理 URL 可能含凭据，失败日志只记录是否配置代理，不输出原值或底层错误文本。
        warn!(
            "upstream request client unavailable: account={} proxy_configured={}",
            account.id,
            !account.proxy_url.trim().is_empty()
        );
        AppError::BadGateway("upstream request client unavailable".into())
    })
}

/// 保存完整分类，确保业务透传决定也能到达外层重试循环。
#[derive(Clone)]
struct RateLimitResponseDecision(Arc<RateLimitDecision>);

/// 私有标记：已完整收到真实原生上游的认证拒绝。
#[derive(Clone, Copy, PartialEq, Eq)]
enum NativeOAuthRejection {
    Authentication,
    Revoked,
}

/// 已确认撤销的原请求只由原身份收口，包括同账号恢复后的限流响应。
#[derive(Clone)]
struct NativeOAuthIdentityBound;

/// 只在同一调用中比较首发凭据并复用原有的出站映射。
struct RejectedNativeOAuthAttempt {
    reason: NativeOAuthRejection,
    bearer_digest: [u8; 32],
    session_rewrite: UpstreamSessionRewrite,
    cache_ttl: CacheControlTtlRewrite,
}

/// 绑定到同账号和原截止的单次凭据重放。
struct NativeOAuthRetry<'a> {
    first: &'a RejectedNativeOAuthAttempt,
    bearer: String,
    expires_at: DateTime<Utc>,
    deadline: TokioInstant,
    submitted: &'a mut bool,
}

struct GatewayAccountAdmission {
    permit: AccountSlotPermit,
    slot_wait: std::time::Duration,
}

#[derive(Debug)]
enum GatewayAdmissionError {
    Queue(QueueWaitError),
    Rpm(AppError),
}

impl GatewayAdmissionError {
    fn report_tui(self, classifier: Option<&tui_reconnect::Writer>) -> AppError {
        let error = match self {
            Self::Queue(_) => AppError::AdmissionLimited { retry_after: 1 },
            Self::Rpm(error) => error,
        };
        if let Some(writer) = classifier {
            writer.rejected(&error);
        }
        error
    }
}

pub struct GatewayService {
    tui_reconnects: Reconnects,
    tui_pressure_reclaim_secs: RwLock<u64>,
    native_signature_repairs: NativeSignatureRepairs,
    native_prewarmer: NativePrewarmer,
    pub(crate) session_policy_block_svc: Arc<SessionPolicyBlockService>,
    account_svc: Arc<AccountService>,
    rewriter: Arc<Rewriter>,
    usage_store: Arc<UsageStore>,
    diagnostics_store: Option<Arc<DiagnosticsStore>>,
    settings_store: Arc<SettingsStore>,
    upstream_base: String,
    system_role_models: RwLock<Vec<String>>,
    access_profile_config: RwLock<AccessProfileConfig>,
    cache_control_ttls: RwLock<CacheControlTtls>,
    message_cache_control_rewrite: RwLock<MessageCacheControlRewrite>,
    fable_sticky_quota_fallback_enabled: RwLock<bool>,
    fable_weekly_usage_limit_percent: RwLock<u32>,
    warmup_intercept_config: RwLock<WarmupInterceptConfig>,
    cli_bg_status_classifier_config: RwLock<CliBgStatusClassifierConfig>,
    disabled_thinking_rewrite: RwLock<DisabledThinkingRewrite>,
    assistant_prefill_intercept_config: RwLock<AssistantPrefillInterceptConfig>,
    /// 入口统一移除的客户端工具名，CC 与 AGY 各内核共用同一份正文。
    blocked_client_tools: RwLock<Vec<String>>,
    request_diagnostics_config: Arc<RwLock<RequestDiagnosticsConfig>>,
    stream_stability_config: RwLock<StreamStabilityConfig>,
}

impl GatewayService {

    /// 返回当前原生池回收配置。@return 已加载的空闲秒数。
    pub fn native_idle_timeout(&self) -> u64 {
        self.native_prewarmer.idle_timeout()
    }

    /// 当前 V2 压力回收阈值。@return 已加载秒数。
    pub(crate) async fn tui_pressure_reclaim_secs(&self) -> u64 {
        *self.tui_pressure_reclaim_secs.read().await
    }

    /// 构造 Gateway 服务和各原生运行时连接。
    ///
    /// @param account_svc 账号调度服务。
    /// @param rewriter 请求改写服务。
    /// @param settings_store 全局设置存储。
    /// @param cache Memory 或 Redis 缓存实现。
    /// @param usage_store 本地网关用量统计存储。
    /// @return Gateway 服务实例。
    pub fn new(
        account_svc: Arc<AccountService>,
        rewriter: Arc<Rewriter>,
        settings_store: Arc<SettingsStore>,
        usage_store: Arc<UsageStore>,
    ) -> Self {
        let request_diagnostics_config = Arc::new(RwLock::default());
        Self {
            tui_reconnects: Default::default(),
            tui_pressure_reclaim_secs: RwLock::new(DEFAULT_TUI_V2_PRESSURE_RECLAIM_SECS),
            native_signature_repairs: NativeSignatureRepairs::default(),
            session_policy_block_svc: Arc::new(SessionPolicyBlockService::new(&settings_store)),
            native_prewarmer: NativePrewarmer::new(account_svc.clone()),
            account_svc,
            rewriter,
            usage_store,
            diagnostics_store: None,
            settings_store,
            upstream_base: UPSTREAM_BASE.to_string(),
            system_role_models: RwLock::new(parse_system_role_model_list(
                DEFAULT_ALLOW_SYSTEM_ROLE_MODELS,
            )),
            access_profile_config: RwLock::new(AccessProfileConfig {
                policy: AccessPolicy::parse(
                    DEFAULT_ALLOWED_CLAUDE_CODE_VERSIONS,
                    DEFAULT_BLOCKED_CLAUDE_CODE_VERSIONS,
                    DEFAULT_ALLOWED_USER_AGENTS,
                )
                .expect("默认访问策略必须合法"),
                selection: ClaudeCodeProfileSelectionConfig::default(),
            }),
            cache_control_ttls: RwLock::new(default_cache_control_ttls()),
            message_cache_control_rewrite: RwLock::new(default_message_cache_control_rewrite()),
            fable_sticky_quota_fallback_enabled: RwLock::new(
                default_fable_sticky_quota_fallback_enabled(),
            ),
            fable_weekly_usage_limit_percent: RwLock::new(
                default_fable_weekly_usage_limit_percent(),
            ),
            warmup_intercept_config: RwLock::new(default_warmup_intercept_config()),
            cli_bg_status_classifier_config: RwLock::new(default_cli_bg_status_classifier_config()),
            disabled_thinking_rewrite: RwLock::new(default_disabled_thinking_rewrite()),
            assistant_prefill_intercept_config: RwLock::new(
                default_assistant_prefill_intercept_config(),
            ),
            blocked_client_tools: RwLock::new(parse_client_tool_names(
                DEFAULT_BLOCKED_CLIENT_TOOLS,
            )),
            request_diagnostics_config,
            stream_stability_config: RwLock::new(default_stream_stability_config()),
        }
    }

    /// 接入独立请求诊断，保留原构造函数的兼容性。
    /// @param store 已启动的有界诊断存储。
    /// @return 启用诊断的网关。
    pub fn with_diagnostics(mut self, store: Arc<DiagnosticsStore>) -> Self {
        self.diagnostics_store = Some(store);
        self
    }

    /// 取得管理员查询使用的诊断存储。
    /// @return 未装配时返回 None。
    pub fn diagnostics_store(&self) -> Option<&Arc<DiagnosticsStore>> {
        self.diagnostics_store.as_ref()
    }

    /// 启动账号原生准备协调器，保持环境基础 ready 的原语义。
    /// @return 无返回值。
    pub fn start_native_prewarm(&self) {
        self.native_prewarmer.start();
    }

    /// 查询指定账号的独立准备摘要。
    /// @param account_id 已授权账号 ID。
    /// @return 原生准备状态。
    pub fn native_preparation_status(&self, account_id: i64) -> JsonValue {
        self.native_prewarmer.status(account_id)
    }

    /// 查询当前原生进程池，不发模型作业或唤醒休眠账号。
    /// @param account_id 已授权账号 ID。
    /// @return 新鲜就绪状态。
    pub async fn inspect_native_preparation(&self, account_id: i64) -> JsonValue {
        self.native_prewarmer.inspect(account_id).await
    }

    /// 为环境列表批量提供最近巡检快照。
    /// @return 含检查时间与过期语义的状态数组。
    pub fn native_preparation_snapshots(&self) -> Vec<JsonValue> {
        self.native_prewarmer.statuses()
    }

    /// 读取当前账号页的两个用量窗口，不触发上游请求。
    /// @param accounts 当前页账号及额度缓存。
    /// @return 按账号 ID 索引的本地用量统计。
    pub async fn request_usage(
        &self,
        accounts: &[Account],
    ) -> Result<HashMap<i64, RequestUsage>, AppError> {
        self.usage_store.summaries(accounts, Utc::now()).await
    }

    /// 取得与反重力入口共用的用量存储。@return 进程内的共享实例。
    pub(crate) fn usage_store(&self) -> &Arc<UsageStore> {
        &self.usage_store
    }

    /// 返回当前实际生效的请求诊断设置。
    /// @return 下一个请求入口将冻结的设置。
    pub(crate) async fn request_diagnostics_config(&self) -> RequestDiagnosticsConfig {
        *self.request_diagnostics_config.read().await
    }

    /// 获取管理页显示的当前画像选择快照。
    ///
    /// @return 当前选择方式与默认画像。
    pub async fn profile_selection_config(&self) -> ClaudeCodeProfileSelectionConfig {
        self.access_profile_config.read().await.selection
    }
}

#[cfg(test)]
mod tests;
