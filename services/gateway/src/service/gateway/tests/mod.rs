//! GatewayService 单元测试模块聚合，外置原 `gateway.rs` 内联测试与共享夹具。


include!("../../gateway_rate_limit_tests.rs");
include!("../../gateway_stream_delivery_tests.rs");

use super::*;
use crate::service::rewriter::{DisabledThinkingRewrite, MessageCacheControlRewrite};
use crate::config::{AdminConfig, Config, DatabaseConfig, ServerConfig};
use crate::error::AppError;
use crate::handler::router::build_router;
use crate::model::account::{
    Account, AccountAuthType, AccountStatus, DEFAULT_UPSTREAM_SESSION_POOL_SIZE,
    DEFAULT_UPSTREAM_SESSION_REFRESH_POLICY, DEFAULT_UPSTREAM_SESSION_TTL_MINUTES,
};
use crate::model::api_token::{ApiToken, ApiTokenStatus};
use crate::model::request_diagnostics::{DiagnosticQuery, RequestLogMode};
use crate::service::account::{
    AccountSelectionContext, AccountService, DEFAULT_REQUEST_SLOT_UNITS,
    HAIKU_REQUEST_SLOT_UNITS, QueueWaitError, UsageObservationKind,
};
use crate::service::oauth::TokenTester;
use crate::service::oauth_flow::OAuthFlowService;
use crate::service::request_body_codec::{INGRESS_BODY_LIMIT, RequestBodyEncoding};
use crate::service::rewriter::{
    CLAUDE_CODE_SYSTEM_PROMPT, ClientType, Rewriter,
    UpstreamSessionRewrite, extract_session_id_from_body,
};
use crate::service::v3_scheduling::{V3Scheduler};
use crate::service::version_profile::{
    COUNT_TOKENS_BETA_TOKENS, ClaudeCodeProfile, ClaudeCodeProfileSelectionConfig,
    ClaudeCodeProfileSelectionMode,


    account_for_request_profile, claude_cli_user_agent,
    profile_for_key,
};
use crate::store::account_store::AccountStore;
use crate::store::cache::{
    CacheStore, RpmAcquire, UpstreamSessionPoolAction,
    UpstreamSessionPoolResolve, UpstreamSessionPoolStatus, UpstreamSessionRefreshPolicy,
};
use crate::store::db::migrate;
use crate::store::diagnostics_store::DiagnosticsStore;
use crate::store::memory::MemoryStore;
use crate::store::prime_log_store::PrimeLogStore;
use crate::store::scheduling_store::SchedulingStore;
use crate::store::settings_store::{
    DEFAULT_ALLOW_SYSTEM_ROLE_MODELS, SettingsStore,
};
use crate::store::token_store::TokenStore;
use crate::store::usage_store::UsageStore;
use crate::tlsfp::{TlsProfileId, parse_test_clienthello};
use axum::body::{self, Body};
use axum::extract::{Request, State};
use axum::http::{
    HeaderMap, HeaderName, HeaderValue, StatusCode, Uri,
    header::{CONTENT_ENCODING, CONTENT_LENGTH, CONTENT_TYPE, TRANSFER_ENCODING},
};
use axum::response::{IntoResponse, Response};
use axum::routing::post;
use axum::{Json, Router};
use brotli::CompressorReader;
use bytes::Bytes;
use chrono::{Duration as ChronoDuration, Utc};
use flate2::Compression;
use flate2::write::{DeflateEncoder, GzEncoder, ZlibEncoder};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::any::AnyPoolOptions;
use std::collections::HashMap;
use std::convert::Infallible;
use std::io::{Error as IoError, Read, Write};
use std::str::from_utf8;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU16, AtomicUsize, Ordering};
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;
use tokio::sync::{Mutex, mpsc};
use tokio::task::JoinHandle;
use tokio::time::timeout;
use tokio_stream::StreamExt;
use tokio_stream::wrappers::ReceiverStream;
use tower::ServiceExt;
use uuid::Uuid;
use zstd::stream::encode_all as zstd_encode_all;

fn detect_test_warmup_intercept(
    body: &serde_json::Value,
    client_type: ClientType,
) -> Option<WarmupInterceptType> {
    detect_warmup_intercept(body, client_type, profile_for_key("2.1.280").unwrap())
}

fn cli_bg_status_classifier_body(state: &str, tail: &str) -> serde_json::Value {
    let user_id = json!({
        "device_id": "123e4567-e89b-12d3-a456-426614174001",
        "account_uuid": "123e4567-e89b-12d3-a456-426614174002",
        "session_id": "123e4567-e89b-12d3-a456-426614174003"
    })
    .to_string();
    json!({
        "model": "claude-fable-5-1",
        "stream": false,
        "max_tokens": 3072,
        "system": [{
            "type": "text",
            "cache_control": {"type": "ephemeral"},
            "text": concat!(
                "A user kicked off a Claude Code agent. THE FOUR STATES are ",
                "\"working\", \"blocked\", \"done\", and \"failed\". ",
                "respond with ONLY this JSON using \"state\", \"detail\", ",
                "\"tempo\", \"needs\", and \"output\"."
            )
        }],
        "messages": [{
            "role": "user",
            "content": format!(
                "Current state: {}\nTool calls so far: Bash×1\nUser's most recent ask: test\n\nAssistant message tail: {}",
                state, tail
            )
        }],
        "metadata": {"user_id": user_id},
        "thinking": {"type": "adaptive", "display": "updates"},
        "fallbacks": "default"
    })
}

fn cli_bg_status_classifier_headers() -> HashMap<String, String> {
    HashMap::from([
        ("user-agent".into(), "claude-code/2.1.257".into()),
        ("x-app".into(), "cli-bg".into()),
        ("x-stainless-retry-count".into(), "0".into()),
    ])
}

fn cli_status_classifier_request(body: serde_json::Value, x_app: &str) -> Request {
    Request::builder()
        .method("POST")
        .uri("/v1/messages")
        .header("content-type", "application/json")
        .header("user-agent", "claude-code/2.1.257")
        .header("x-app", x_app)
        .header("x-stainless-retry-count", "0")
        .body(Body::from(serde_json::to_vec(&body).unwrap()))
        .unwrap()
}

fn cli_bg_status_classifier_request(state: &str, tail: &str) -> Request {
    cli_status_classifier_request(cli_bg_status_classifier_body(state, tail), "cli-bg")
}

fn classifier_body(max_tokens: u64, suffix: &str) -> serde_json::Value {
    json!({
        "model": "claude-sonnet-4-6",
        "stream": false,
        "max_tokens": max_tokens,
        "temperature": 0,
        "system": [{
            "type": "text",
            "text": "## Output Format\nIf the action should be blocked:\n<block>yes</block><reason>one short sentence</reason>\nIf the action should be allowed:\n<block>no</block>"
        }],
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": "<transcript>\n"},
                {"type": "text", "text": "tool transcript"},
                {"type": "text", "text": "</transcript>\n"},
                {"type": "text", "text": suffix}
            ]
        }]
    })
}

fn severity_classifier_body(max_tokens: u64, suffix: &str) -> serde_json::Value {
    json!({
        "model": "claude-sonnet-5",
        "stream": false,
        "max_tokens": max_tokens,
        "temperature": 0,
        "system": [{
            "type": "text",
            "text": "Output <severity>N</severity> where N is an integer 0-100 and 50 is exactly the allow/block boundary."
        }],
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": "<transcript>\n"},
                {"type": "text", "text": "tool transcript"},
                {"type": "text", "text": "</transcript>\n"},
                {"type": "text", "text": suffix}
            ]
        }]
    })
}

fn classifier_body_with_stop_sequence(max_tokens: u64, suffix: &str) -> serde_json::Value {
    let mut body = classifier_body(max_tokens, suffix);
    body.as_object_mut()
        .expect("classifier body object")
        .insert("stop_sequences".into(), json!(["</block>"]));
    body
}

fn should_intercept_assistant_prefill(body: &Value, config: &AssistantPrefillInterceptConfig) -> bool {
    config.enabled && assistant_prefill_target(body, &config.models).is_some()
}

fn assistant_prefill_config(enabled: bool) -> AssistantPrefillInterceptConfig {
    AssistantPrefillInterceptConfig {
        enabled,
        models: parse_system_role_model_list("claude-fable-5,claude-opus-4-8,claude-opus-4-7"),
    }
}

fn test_account() -> Account {
    Account {
        platform: "claude_code".into(),
        agy_system_prompt_homoglyph_enabled: false,
        agy_gif_frames_enabled: false,
        agy_disable_safety_filtering: false,
        agy_system_prompt_as_user_reminder: false,
        agy_v2_preserve_client_context: false,
        agy_client_extensions: Default::default(),
        agy_progress_prompt: Default::default(),
        agy_subagent_prompt: Default::default(),
        agy_auto_compact_override: String::new(),
        claude_subagent_prompt: Default::default(),
        ignore_client_system_prompt: false,
        native_system_prompt_as_user_reminder: false,
        tui_cli_version: Default::default(),
        tui_system_prompt_policy: Default::default(),
        id: 42,
        name: "测试账号".into(),
        email: "user@example.com".into(),
        status: AccountStatus::Active,
        auth_type: AccountAuthType::SetupToken,
        setup_token: String::new(),
        access_token: String::new(),
        refresh_token: String::new(),
        expires_at: None,
        oauth_refreshed_at: None,
        auth_error: String::new(),
        proxy_url: String::new(),
        device_id: String::new(),
        canonical_env: json!({}),
        canonical_prompt: json!({}),
        canonical_process: json!({}),
        request_backend: "native293".into(),
        account_uuid: None,
        organization_uuid: None,
        subscription_type: None,
        rate_limit_tier: None,
        concurrency: 3,
        priority: 50,
        rpm_limit: 0,
        five_hour_usage_limit_percent: 0,
        seven_day_usage_limit_percent: 0,
        rate_limited_at: None,
        rate_limit_reset_at: None,
        disable_reason: String::new(),
        auto_poll_usage: false,
        allow_fast_mode: false,
        upstream_session_pool_enabled: false,
        upstream_session_pool_size: DEFAULT_UPSTREAM_SESSION_POOL_SIZE,
        upstream_session_ttl_minutes: DEFAULT_UPSTREAM_SESSION_TTL_MINUTES,
        upstream_session_refresh_policy: DEFAULT_UPSTREAM_SESSION_REFRESH_POLICY.into(),
        usage_data: json!({}),
        usage_fetched_at: None,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    }
}

fn non_stream_probe_request(text: &str) -> serde_json::Value {
    json!({
        "model": "claude-opus-4-8",
        "max_tokens": 1,
        "messages": [{
            "role": "user",
            "content": [{"type": "text", "text": text}]
        }]
    })
}

/// 保存合成上游实际收到的请求与认证测试状态。
#[derive(Clone, Default)]
struct AuthMockState {
    authorization_headers: Arc<tokio::sync::Mutex<Vec<String>>>,
    x_app_headers: Arc<tokio::sync::Mutex<Vec<String>>>,
    request_bodies: Arc<tokio::sync::Mutex<Vec<Bytes>>>,
    refresh_calls: Arc<AtomicUsize>,
    refresh_tokens: Arc<tokio::sync::Mutex<Vec<String>>>,
    hello_calls: Arc<AtomicUsize>,
    hello_status: Arc<AtomicU16>,
    requests: Arc<tokio::sync::Mutex<Vec<(HeaderMap, Bytes)>>>,
    request_uris: Arc<Mutex<Vec<Uri>>>,
    pause_first_request: Arc<AtomicBool>,
    request_started: Arc<tokio::sync::Notify>,
    request_resume: Arc<tokio::sync::Notify>,
}

/// 统计池解析次数，并按测试场景选择真实内存池或失败开放。
struct SessionPoolTestCache {
    inner: MemoryStore,
    fail_resolution: bool,
    resolve_calls: AtomicUsize,
    account_reads: AtomicUsize,
    admission_calls: AtomicUsize,
    binding_writes: AtomicUsize,
}

impl SessionPoolTestCache {
    /// 创建带计数的会话池测试缓存。
    /// @param fail_resolution 是否在解析上游会话池时返回合成错误。
    /// @return 其它缓存操作均委托内存存储的测试缓存。
    fn new(fail_resolution: bool) -> Self {
        Self {
            inner: MemoryStore::new(),
            fail_resolution,
            resolve_calls: AtomicUsize::new(0),
            account_reads: AtomicUsize::new(0),
            admission_calls: AtomicUsize::new(0),
            binding_writes: AtomicUsize::new(0),
        }
    }
}

#[axum::async_trait]
impl CacheStore for SessionPoolTestCache {
    async fn get_session_account_id(
        &self,
        session_hash: &str,
    ) -> Result<Option<i64>, AppError> {
        self.account_reads.fetch_add(1, Ordering::SeqCst);
        self.inner.get_session_account_id(session_hash).await
    }

    async fn set_session_account_id(
        &self,
        session_hash: &str,
        account_id: i64,
        ttl: Duration,
    ) -> Result<(), AppError> {
        self.binding_writes.fetch_add(1, Ordering::SeqCst);
        self.inner
            .set_session_account_id(session_hash, account_id, ttl)
            .await
    }

    async fn delete_session(&self, session_hash: &str) -> Result<(), AppError> {
        self.inner.delete_session(session_hash).await
    }

    async fn acquire_slot(&self, key: &str, max: i32, ttl: Duration) -> Result<bool, AppError> {
        self.admission_calls.fetch_add(1, Ordering::SeqCst);
        self.inner.acquire_slot(key, max, ttl).await
    }

    async fn release_slot(&self, key: &str) {
        self.inner.release_slot(key).await;
    }

    async fn get_slot_count(&self, key: &str) -> i64 {
        self.inner.get_slot_count(key).await
    }

    async fn get_account_rpm(&self, account_id: i64, minute_ts: i64) -> Result<i64, AppError> {
        self.inner.get_account_rpm(account_id, minute_ts).await
    }

    async fn try_acquire_account_rpm(
        &self,
        account_id: i64,
        minute_ts: i64,
        limit: i32,
        ttl: Duration,
    ) -> Result<RpmAcquire, AppError> {
        self.admission_calls.fetch_add(1, Ordering::SeqCst);
        self.inner
            .try_acquire_account_rpm(account_id, minute_ts, limit, ttl)
            .await
    }

    async fn resolve_upstream_session_pool(
        &self,
        account_id: i64,
        real_session_id: &str,
        pool_size: i32,
        ttl: Duration,
        refresh_policy: UpstreamSessionRefreshPolicy,
        allow_insert: bool,
    ) -> Result<UpstreamSessionPoolResolve, AppError> {
        self.resolve_calls.fetch_add(1, Ordering::SeqCst);
        if self.fail_resolution {
            return Err(AppError::Internal("测试上游 session 池不可用".into()));
        }
        self.inner
            .resolve_upstream_session_pool(
                account_id,
                real_session_id,
                pool_size,
                ttl,
                refresh_policy,
                allow_insert,
            )
            .await
    }

    async fn get_upstream_session_pool_status(
        &self,
        account_id: i64,
        pool_size: i32,
        ttl: Duration,
    ) -> Result<UpstreamSessionPoolStatus, AppError> {
        self.inner
            .get_upstream_session_pool_status(account_id, pool_size, ttl)
            .await
    }

    async fn acquire_lock(
        &self,
        key: &str,
        owner: &str,
        ttl: Duration,
    ) -> Result<bool, AppError> {
        self.inner.acquire_lock(key, owner, ttl).await
    }

    async fn release_lock(&self, key: &str, owner: &str) {
        self.inner.release_lock(key, owner).await;
    }
}

async fn mock_upstream_response(
    State(state): State<AuthMockState>,
    uri: Uri,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let authorization = headers
        .get("authorization")
        .and_then(|value| value.to_str().ok())
        .unwrap_or_default()
        .to_string();
    state
        .authorization_headers
        .lock()
        .await
        .push(authorization.clone());
    state.x_app_headers.lock().await.push(
        headers
            .get("x-app")
            .and_then(|value| value.to_str().ok())
            .unwrap_or_default()
            .to_string(),
    );
    state
        .requests
        .lock()
        .await
        .push((headers.clone(), body.clone()));
    state.request_uris.lock().await.push(uri);
    state.request_bodies.lock().await.push(body.clone());
    if state.pause_first_request.swap(false, Ordering::SeqCst) {
        state.request_started.notify_one();
        state.request_resume.notified().await;
    }
    if authorization == "Bearer synthetic-compressed-matrix" {
        // 上游用独立的响应 decoder 观察实际 wire bytes，不复用被测请求 codec。
        let logical = decode_upstream_error_body(&body, &headers);
        let sent: Value = serde_json::from_slice(&logical).unwrap();
        if sent.get("stream").and_then(Value::as_bool) == Some(true) {
            return (
                [(CONTENT_TYPE, "text/event-stream")],
                "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
            )
                .into_response();
        }
    }
    if authorization == "Bearer synthetic-compressed-two-stage" {
        let logical = decode_upstream_error_body(&body, &headers);
        let sent: Value = serde_json::from_slice(&logical).unwrap();
        let sensitive_history = sent["messages"].as_array().unwrap().iter().any(|message| {
            message["content"].as_array().is_some_and(|blocks| {
                blocks.iter().any(|block| {
                    matches!(
                        block["type"].as_str(),
                        Some("thinking" | "redacted_thinking" | "tool_use" | "tool_result")
                    )
                })
            })
        });
        if sensitive_history {
            return (StatusCode::BAD_REQUEST, Json(json!({"error":{"type":"invalid_request_error","message":"Invalid signature in thinking block"}}))).into_response();
        }
    }
    if authorization == "Bearer synthetic-unsupported-codec" {
        return (StatusCode::UNSUPPORTED_MEDIA_TYPE, Json(json!({"type":"error","error":{"type":"invalid_request_error","message":"unsupported content coding"}}))).into_response();
    }
    if authorization == "Bearer setup-signature"
        && String::from_utf8_lossy(&body).contains("\"type\":\"thinking\"")
    {
        return (StatusCode::BAD_REQUEST, Json(json!({"error":{"type":"invalid_request_error","message":"Invalid signature in thinking block"}}))).into_response();
    }

    if matches!(
        authorization.as_str(),
        "Bearer access-old" | "Bearer setup-bad" | "Bearer setup-bad-only"
    ) {
        return (
            StatusCode::UNAUTHORIZED,
            Json(json!({"type":"error","error":{"type":"authentication_error","message":"invalid token"}})),
        )
            .into_response();
    }
    if authorization == "Bearer setup-rate-limited" {
        return (
            StatusCode::TOO_MANY_REQUESTS,
            [("retry-after", "3600")],
            Json(json!({
                "type": "error",
                "error": {"type": "rate_limit_error", "message": "fixture rate limited"}
            })),
        )
            .into_response();
    }
    if authorization == "Bearer setup-business-rejection" {
        return (
            StatusCode::TOO_MANY_REQUESTS,
            [("request-id", "req_business_rejection")],
            Json(json!({"type":"error","error":{"type":"rate_limit_error","message":"long context requires usage credits"}})),
        )
            .into_response();
    }

    (
        StatusCode::OK,
        Json(json!({
            "id": "msg_mock",
            "type": "message",
            "role": "assistant",
            "content": [{"type":"text","text":"ok"}],
            "stop_reason": "end_turn",
            "input_tokens": 42
        })),
    )
        .into_response()
}

async fn mock_oauth_refresh(
    State(state): State<AuthMockState>,
    Json(body): Json<serde_json::Value>,
) -> Response {
    state.refresh_calls.fetch_add(1, Ordering::SeqCst);
    let refresh_token = body
        .get("refresh_token")
        .and_then(serde_json::Value::as_str)
        .unwrap_or_default()
        .to_string();
    state
        .refresh_tokens
        .lock()
        .await
        .push(refresh_token.clone());

    if refresh_token.starts_with("refresh-invalid") {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({
                "error": "invalid_grant",
                "error_description": "fixture refresh token expired"
            })),
        )
            .into_response();
    }
    if refresh_token == "refresh-rate-limited" {
        return (
            StatusCode::TOO_MANY_REQUESTS,
            Json(json!({
                "error": "temporarily_unavailable",
                "error_description": "fixture endpoint overload"
            })),
        )
            .into_response();
    }
    if refresh_token == "refresh-server-error" {
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({
                "error": "temporarily_unavailable",
                "error_description": "fixture endpoint unavailable"
            })),
        )
            .into_response();
    }

    Json(json!({
        "access_token": "access-refreshed",
        "refresh_token": "refresh-refreshed",
        "expires_in": 3600
    }))
    .into_response()
}

async fn mock_hello_response(State(state): State<AuthMockState>) -> StatusCode {
    state.hello_calls.fetch_add(1, Ordering::SeqCst);
    StatusCode::from_u16(state.hello_status.load(Ordering::SeqCst)).unwrap_or(StatusCode::OK)
}

async fn spawn_auth_mock_server() -> (String, AuthMockState, tokio::task::JoinHandle<()>) {
    let state = AuthMockState::default();
    let app = Router::new()
        .route("/v1/messages", post(mock_upstream_response))
        .route("/v1/messages/count_tokens", post(mock_upstream_response))
        .route("/oauth/token", post(mock_oauth_refresh))
        .route("/api/hello", axum::routing::head(mock_hello_response))
        .route(
            "/api/claude_cli/bootstrap",
            axum::routing::get(|| async { Json(json!({"client_data": {}})) }),
        )
        .route("/api/eval/test", post(mock_upstream_response))
        .route("/api/eval/retired-settings-error", post(|| async {
            (StatusCode::BAD_REQUEST, Json(json!({"type":"error", "error":{"type":"invalid_request_error","message":"telemetry rejected by upstream"}})))
        }))
        .route("/artifact/publish", post(mock_upstream_response))
        .route("/api/event_logging/v2/batch", post(mock_upstream_response))
        .with_state(state.clone());
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind mock server");
    let address = listener.local_addr().expect("mock server address");
    let server = tokio::spawn(async move {
        axum::serve(listener, app)
            .await
            .expect("serve mock upstream");
    });
    (format!("http://{}", address), state, server)
}

async fn spawn_http_proxy_mock_server() -> (String, AuthMockState, tokio::task::JoinHandle<()>)
{
    let state = AuthMockState::default();
    let app = Router::new()
        .fallback(mock_upstream_response)
        .with_state(state.clone());
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind mock proxy server");
    let address = listener.local_addr().expect("mock proxy server address");
    let server = tokio::spawn(async move {
        axum::serve(listener, app)
            .await
            .expect("serve mock HTTP proxy");
    });
    (format!("http://{}", address), state, server)
}

async fn test_gateway_service() -> GatewayService {
    test_gateway_service_with_urls(
        UPSTREAM_BASE.to_string(),
        crate::service::oauth::OAUTH_TOKEN_URL.to_string(),
    )
    .await
}

async fn test_gateway_service_with_urls(
    upstream_base: String,
    oauth_token_url: String,
) -> GatewayService {
    test_gateway_service_with_cache_and_urls(
        Arc::new(MemoryStore::new()),
        upstream_base,
        oauth_token_url,
    )
    .await
}

async fn test_gateway_service_with_cache_and_urls(
    cache: Arc<dyn CacheStore>,
    upstream_base: String,
    oauth_token_url: String,
) -> GatewayService {
    test_gateway_service_with_cache_store_and_urls(cache, upstream_base, oauth_token_url)
        .await
        .0
}

async fn test_gateway_service_with_cache_store_and_urls(
    cache: Arc<dyn CacheStore>,
    upstream_base: String,
    oauth_token_url: String,
) -> (GatewayService, Arc<AccountStore>) {
    test_gateway_service_with_scheduling(cache, upstream_base, oauth_token_url, false).await
}

/// 为真实 HTTP 回归按需装配新调度，旧 helper 保持非 v3 行为。
/// @param cache 测试缓存。
/// @param upstream_base 本地上游入口。
/// @param oauth_token_url 合成认证入口。
/// @param enabled 是否使用新调度。
/// @return 网关与账号存储。
async fn test_gateway_service_with_scheduling(
    cache: Arc<dyn CacheStore>,
    upstream_base: String,
    oauth_token_url: String,
    enabled: bool,
) -> (GatewayService, Arc<AccountStore>) {
    sqlx::any::install_default_drivers();
    let tmp =
        std::env::temp_dir().join(format!("ccgw_gateway_unit_{}.db", rand::random::<u64>()));
    // 沿生产初始化启用WAL，让后台诊断写入与真实请求读取共用相同锁语义。
    let pool = crate::store::db::init_db("sqlite", tmp.to_str().expect("fixture path"))
        .await
        .expect("pool");
    crate::store::db::migrate(&pool, "sqlite")
        .await
        .expect("migrate");
    let account_store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
    let usage_store = Arc::new(UsageStore::new(pool.clone()));
    let diagnostics_store = Arc::new(DiagnosticsStore::new(pool.clone()));
    let settings_store = Arc::new(SettingsStore::new(pool.clone()));
    let mut account_service = AccountService::new_with_oauth_token_url(
        account_store.clone(),
        cache.clone(),
        settings_store.clone(),
        oauth_token_url,
    );
    if enabled {
        let scheduler = Arc::new(V3Scheduler::new(Arc::new(SchedulingStore::new(pool))));
        scheduler.reload(&settings_store).await.unwrap();
        account_service = account_service.with_scheduler(scheduler);
    }
    let account_svc = Arc::new(account_service);
    let mut service = GatewayService::new(
        account_svc,
        Arc::new(Rewriter::new()),
        settings_store,
        usage_store,
    )
    .with_diagnostics(diagnostics_store);
    service.upstream_base = upstream_base;
    (service, account_store)
}

async fn create_gateway_account(
    service: &GatewayService,
    email: &str,
    concurrency: i32,
    rpm_limit: i32,
) -> Account {
    let mut account = test_account();
    account.id = 0;
    account.name = email.into();
    account.email = email.into();
    account.setup_token = "sk-ant-oat01-test-token-placeholder-value".into();
    account.concurrency = concurrency;
    account.rpm_limit = rpm_limit;
    service
        .account_svc
        .create_account(&mut account)
        .await
        .expect("create account");
    account
}

/// 用首发屏障精确模拟在上游返回 401 前已有另一路完成换票。
/// @return 无；验证实际凭据顺序、回包、诊断和原预算。
async fn assert_native_oauth_recovery() {
    let base = std::env::var("V3_RUNTIME_URL").unwrap();
    let (service, store) = test_gateway_service_with_scheduling(
        Arc::new(MemoryStore::new()),
        "https://api.anthropic.com".into(),
        "http://127.0.0.1:1".into(),
        true,
    )
    .await;
    let mut account = create_oauth_gateway_account(
        &service,
        "native-oauth@example.invalid",
        "synthetic-oauth-old",
    )
    .await;
    account.request_backend = "native293".into();
    store.update(&account).await.unwrap();
    let client = reqwest::Client::builder().no_proxy().build().unwrap();
    let snapshot = || async {
        client
            .get(format!("{base}/observations"))
            .send()
            .await
            .unwrap()
            .json::<Vec<Value>>()
            .await
            .unwrap()
    };
    for (label, version, expected, attempts) in [
        ("oauth-rotated", "2.1.280", 200, 2),
        ("oauth-rotated", "2.1.293", 200, 2),
        ("oauth-unchanged", "2.1.293", 401, 1),
        ("oauth-bare", "2.1.293", 401, 1),
        ("oauth-other", "2.1.293", 401, 1),
        ("oauth-unobserved", "2.1.293", 401, 1),
        ("oauth-repeated", "2.1.293", 401, 2),
        ("oauth-budget", "2.1.293", 401, 1),
    ] {
        if label == "oauth-budget" {
            service
                .settings_store
                .upsert_many(&HashMap::from([(
                    "v3_admission_wait_seconds".into(),
                    "1".into(),
                )]))
                .await
                .unwrap();
            service
                .account_svc
                .scheduler()
                .unwrap()
                .reload(&service.settings_store)
                .await
                .unwrap();
        }
        let expiry = Utc::now() + chrono::Duration::hours(1);
        store
            .update_oauth_tokens(
                account.id,
                "synthetic-oauth-old",
                "synthetic-rt-old",
                expiry,
            )
            .await
            .unwrap();
        let payload = json!({
            "model":"claude-opus-5-5","max_tokens":128,"stream":false,
            "messages":[{"role":"user","content":label}]
        });
        let request = Request::builder()
            .method("POST")
            .uri("/v1/messages")
            .header(
                "user-agent",
                format!("claude-cli/{version} (external, cli)"),
            )
            .header("content-type", "application/json")
            .body(Body::from(payload.to_string()))
            .unwrap();
        let before = snapshot().await.len();
        let rotate = async {
            if label == "oauth-unchanged" {
                return;
            }
            let first_id = timeout(std::time::Duration::from_secs(4), async {
                loop {
                    if let Some(first) = snapshot().await.get(before) {
                        assert_eq!(first["bearer_kind"], "old");
                        break first["id"].as_str().unwrap().to_owned();
                    }
                    tokio::time::sleep(std::time::Duration::from_millis(10)).await;
                }
            })
            .await
            .expect("首发未到达回环上游");
            store
                .update_oauth_tokens(
                    account.id,
                    "synthetic-oauth-new",
                    "synthetic-rt-new",
                    expiry,
                )
                .await
                .unwrap();
            client
                .get(format!("{base}/oauth-release/{first_id}"))
                .send()
                .await
                .unwrap()
                .error_for_status()
                .unwrap();
        };
        let (response, ()) = tokio::join!(service.handle_request(request, None), rotate);
        assert_eq!(response.status(), expected, "{label}");
        let root_id = response.headers()["x-cc2api-request-id"]
            .to_str()
            .unwrap()
            .to_owned();
        if expected == 401 {
            assert_eq!(
                response.headers()["request-id"].to_str().unwrap(),
                format!("req_fixture_{}", before + attempts),
                "{label}：保留最后实际返回的上游关联 ID"
            );
        }
        let bytes = body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        if label == "oauth-unchanged" {
            let error = serde_json::from_slice::<Value>(&bytes).unwrap();
            assert_eq!(error["error"]["message"], "合成凭据失效");
        }
        let sent = snapshot().await;
        assert_eq!(sent.len() - before, attempts, "{label}");
        assert_eq!(sent[before]["bearer_kind"], "old", "{label}");
        assert!(
            sent[before..]
                .iter()
                .all(|request| request["account_id"] == account.id
                    && request["version"] == "2.1.293")
        );
        let diagnostics = service.diagnostics_store().unwrap();
        diagnostics.flush().await.unwrap();
        let detail = diagnostics.detail(&root_id).await.unwrap();
        if attempts == 2 {
            assert_eq!(sent[before + 1]["bearer_kind"], "new");
            assert_eq!(sent[before]["body"], sent[before + 1]["body"]);
            assert_eq!(detail.request.attempt_count, 2);
            assert_eq!(detail.attempts[0].status_code, Some(401));
            assert_eq!(detail.attempts[1].status_code, Some(expected));
            assert_eq!(
                detail.attempts[1].retry_reason.as_deref(),
                Some("oauth_recovery")
            );
            assert_ne!(detail.attempts[0].attempt_id, detail.attempts[1].attempt_id);
        }
        assert_eq!(
            service
                .account_svc
                .get_account(account.id)
                .await
                .unwrap()
                .status,
            AccountStatus::Active
        );
    }
}

/// 用双候选回环验证撤销隔离、并发换票及原身份重新授权。
/// @return 无；实际出站身份、状态或发送次数不符时失败。
async fn assert_native_revoked_oauth() {
    use crate::model::account::OAuthCredentialImport;
    use crate::model::api_token::ApiTokenStatus;

    let base = std::env::var("V3_RUNTIME_URL").unwrap();
    let (service, store) = test_gateway_service_with_scheduling(
        Arc::new(MemoryStore::new()),
        "https://api.anthropic.com".into(),
        "http://127.0.0.1:1".into(),
        true,
    )
    .await;
    let mut primary = create_oauth_gateway_account(
        &service,
        "revoked@example.invalid",
        "synthetic-oauth-old",
    )
    .await;
    let mut backup = create_oauth_gateway_account(
        &service,
        "revoked-backup@example.invalid",
        "synthetic-oauth-backup",
    )
    .await;
    primary.request_backend = "native293".into();
    backup.request_backend = "native293".into();
    primary.priority = 10;
    backup.priority = 90;
    store.update(&primary).await.unwrap();
    store.update(&backup).await.unwrap();
    let token = ApiToken {
        id: 1,
        name: "合成仅原账号".into(),
        token: "synthetic-gateway-token".into(),
        allowed_accounts: primary.id.to_string(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let session = Uuid::new_v4().to_string();
    let make_request = |label: &str, session: &str| {
        Request::builder()
            .method("POST")
            .uri("/v1/messages")
            .header("user-agent", "claude-cli/2.1.293 (external, cli)")
            .header("content-type", "application/json")
            .body(Body::from(
                json!({
                    "model":"claude-opus-5-5","max_tokens":128,"stream":false,
                    "metadata":{"user_id":json!({"session_id":session}).to_string()},
                    "messages":[{"role":"user","content":label}]
                })
                .to_string(),
            ))
            .unwrap()
    };
    let client = reqwest::Client::builder().no_proxy().build().unwrap();
    let observations = format!("{base}/observations");
    let snapshot = || async {
        client
            .get(&observations)
            .send()
            .await
            .unwrap()
            .json::<Vec<Value>>()
            .await
            .unwrap()
    };

    for label in [
        "oauth-revoked-no-observation",
        "oauth-revoked-oversize",
        "oauth-revoked-current",
    ] {
        let before = snapshot().await.len();
        let response = service
            .handle_request(make_request(label, &session), None)
            .await;
        assert_eq!(response.status(), 401, "{label}");
        assert_eq!(
            response.headers()["request-id"],
            format!("req_fixture_{}", before + 1)
        );
        let raw = body::to_bytes(response.into_body(), 8192).await.unwrap();
        assert_eq!(
            serde_json::from_slice::<Value>(&raw).unwrap()["error"]["message"],
            "OAuth access token has been revoked."
        );
        let sent = snapshot().await;
        assert_eq!(sent.len(), before + 1);
        assert_eq!(sent[before]["account_id"], primary.id);
        assert_eq!(sent[before]["bearer_kind"], "old");
        let current = service.account_svc.get_account(primary.id).await.unwrap();
        if label == "oauth-revoked-current" {
            assert_eq!(current.status, AccountStatus::Disabled);
            assert_eq!(current.auth_error, "401 OAuth 访问令牌已撤销");
            assert_eq!(current.disable_reason, current.auth_error);
        } else {
            assert_eq!(current.status, AccountStatus::Active);
            assert!(current.auth_error.is_empty());
        }
    }

    for next_session in [&session, &Uuid::new_v4().to_string()] {
        let before = snapshot().await.len();
        let response = service
            .handle_request(make_request("合成后续请求", next_session), None)
            .await;
        assert_eq!(response.status(), 200);
        body::to_bytes(response.into_body(), 8192).await.unwrap();
        let sent = snapshot().await;
        assert_eq!(sent.len(), before + 1);
        assert_eq!(sent[before]["account_id"], backup.id);
    }
    let before = snapshot().await.len();
    let response = service
        .handle_request(make_request("合成受限请求", &session), Some(&token))
        .await;
    assert_eq!(response.status(), 503);
    body::to_bytes(response.into_body(), 8192).await.unwrap();
    assert_eq!(snapshot().await.len(), before);

    let expiry = Utc::now() + chrono::Duration::hours(1);
    let queue = service
        .account_svc
        .get_or_create_queue(primary.id, primary.concurrency)
        .await;
    let lease = queue.runtime_gate.prepare("login:abcdef123456").unwrap();
    queue
        .runtime_gate
        .update(&lease.owner, &lease.generation, "claim")
        .unwrap();
    service
        .account_svc
        .import_oauth_credentials(
            primary.id,
            &OAuthCredentialImport {
                operation_id: Uuid::new_v4().simple().to_string(),
                owner: lease.owner.clone(),
                generation: lease.generation.clone(),
                email: primary.email.clone(),
                account_uuid: primary.account_uuid.clone(),
                organization_uuid: primary.organization_uuid.clone(),
                access_token: "synthetic-oauth-new".into(),
                refresh_token: "synthetic-rt-new".into(),
                expires_at: expiry.timestamp_millis(),
                subscription_type: None,
                rate_limit_tier: None,
            },
        )
        .await
        .unwrap();
    queue
        .runtime_gate
        .update(&lease.owner, &lease.generation, "release")
        .unwrap();
    let restored = service.account_svc.get_account(primary.id).await.unwrap();
    assert_eq!(restored.status, AccountStatus::Active);
    assert!(restored.auth_error.is_empty() && restored.disable_reason.is_empty());
    let before = snapshot().await.len();
    let response = service
        .handle_request(make_request("合成重授权成功", &session), Some(&token))
        .await;
    assert_eq!(response.status(), 200);
    body::to_bytes(response.into_body(), 8192).await.unwrap();
    let sent = snapshot().await;
    assert_eq!(sent.len(), before + 1);
    assert_eq!(sent[before]["account_id"], primary.id);
    assert_eq!(sent[before]["bearer_kind"], "new");

    for (label, status) in [
        ("oauth-revoked-rotated", 200),
        ("oauth-revoked-limited", 429),
        ("oauth-revoked-repeated", 401),
    ] {
        service
            .account_svc
            .enable_account(primary.id)
            .await
            .unwrap();
        store
            .update_oauth_tokens(
                primary.id,
                "synthetic-oauth-old",
                "synthetic-rt-old",
                expiry,
            )
            .await
            .unwrap();
        let before = snapshot().await.len();
        let release_first = async {
            let first_id = timeout(std::time::Duration::from_secs(4), async {
                loop {
                    if let Some(item) = snapshot().await.get(before) {
                        assert_eq!(item["account_id"], primary.id);
                        assert_eq!(item["bearer_kind"], "old");
                        break item["id"].as_str().unwrap().to_owned();
                    }
                    tokio::time::sleep(std::time::Duration::from_millis(10)).await;
                }
            })
            .await
            .expect("撤销测试首发未到达回环上游");
            store
                .update_oauth_tokens(
                    primary.id,
                    "synthetic-oauth-new",
                    "synthetic-rt-new",
                    expiry,
                )
                .await
                .unwrap();
            client
                .get(format!("{base}/oauth-release/{first_id}"))
                .send()
                .await
                .unwrap()
                .error_for_status()
                .unwrap();
        };
        let fresh_session = Uuid::new_v4().to_string();
        let (response, ()) = tokio::join!(
            service.handle_request(make_request(label, &fresh_session), None),
            release_first
        );
        assert_eq!(response.status(), status, "{label}");
        body::to_bytes(response.into_body(), 8192).await.unwrap();
        let sent = snapshot().await;
        assert_eq!(sent.len(), before + 2, "{label}");
        assert_eq!(sent[before + 1]["account_id"], primary.id);
        assert_eq!(sent[before + 1]["bearer_kind"], "new");
        let current = service.account_svc.get_account(primary.id).await.unwrap();
        assert_eq!(
            current.status,
            if status == 401 {
                AccountStatus::Disabled
            } else {
                AccountStatus::Active
            }
        );
    }

    service
        .account_svc
        .enable_account(primary.id)
        .await
        .unwrap();
    let before = snapshot().await.len();
    let response = service
        .handle_request(
            make_request("native-account-forbidden", &Uuid::new_v4().to_string()),
            None,
        )
        .await;
    assert_eq!(response.status(), 403);
    body::to_bytes(response.into_body(), 8192).await.unwrap();
    let sent = snapshot().await;
    assert_eq!(sent.len(), before + 1);
    assert_eq!(sent[before]["account_id"], primary.id);
}

/// 用独立依赖 API 构造客户端编码字节，避免用被测请求 codec 同时生成和验证样本。
/// @param body 合成逻辑正文。
/// @param codings 按施加顺序列出的编码，raw-deflate 仅表示客户端兼容包装。
/// @return 可直接交给实际 Gateway 的传输正文。
fn encode_gateway_test_body(body: &[u8], codings: &[&str]) -> Vec<u8> {
    let mut encoded = body.to_vec();
    for coding in codings {
        encoded = match *coding {
            "gzip" | "x-gzip" => {
                let mut encoder = GzEncoder::new(Vec::new(), Compression::default());
                encoder.write_all(&encoded).unwrap();
                encoder.finish().unwrap()
            }
            "deflate" => {
                let mut encoder = ZlibEncoder::new(Vec::new(), Compression::default());
                encoder.write_all(&encoded).unwrap();
                encoder.finish().unwrap()
            }
            "raw-deflate" => {
                let mut encoder = DeflateEncoder::new(Vec::new(), Compression::default());
                encoder.write_all(&encoded).unwrap();
                encoder.finish().unwrap()
            }
            "br" => {
                let mut encoder = CompressorReader::new(encoded.as_slice(), 4096, 4, 22);
                let mut output = Vec::new();
                encoder.read_to_end(&mut output).unwrap();
                output
            }
            "zstd" => zstd_encode_all(encoded.as_slice(), 1).unwrap(),
            _ => panic!("未定义的合成请求编码"),
        };
    }
    encoded
}

/// 保留既有请求助手的业务头，替换为客户端压缩表示和真实多值编码头。
/// @param request 含逻辑正文的合成请求。
/// @param codings 用于构造字节的编码顺序。
/// @param encoding_rows 原始 Content-Encoding 各行，独立于字节生成以验证解析。
/// @return 带原始压缩长度的请求，编码头交替使用大小写。
async fn encode_gateway_test_request(
    request: Request,
    codings: &[&str],
    encoding_rows: &[&str],
) -> Request {
    let (mut parts, body) = request.into_parts();
    let logical = body::to_bytes(body, usize::MAX).await.unwrap();
    let encoded = encode_gateway_test_body(&logical, codings);
    parts.headers.remove(CONTENT_ENCODING);
    for (index, row) in encoding_rows.iter().enumerate() {
        let name = HeaderName::from_bytes(if index % 2 == 0 {
            b"CoNtEnT-EnCoDiNg"
        } else {
            b"content-encoding"
        })
        .unwrap();
        parts.headers.append(name, row.parse().unwrap());
    }
    parts
        .headers
        .insert(CONTENT_LENGTH, encoded.len().to_string().parse().unwrap());
    Request::from_parts(parts, Body::from(encoded))
}

/// 构造标准编码、兼容 raw、重复头与最大四层链的集成样本。
/// @return 客户端编码顺序、原始多值头和规范出站声明。
fn gateway_test_encoding_cases() -> Vec<(Vec<&'static str>, Vec<&'static str>, &'static str)> {
    vec![
        (vec!["gzip"], vec![" \tGZIP\t "], "gzip"),
        (vec!["x-gzip"], vec![", x-GZIP, identity,"], "x-gzip"),
        (vec!["deflate"], vec!["deflate"], "deflate"),
        (vec!["raw-deflate"], vec!["DEFLATE"], "deflate"),
        (vec!["br"], vec!["br"], "br"),
        (vec!["zstd"], vec!["zstd"], "zstd"),
        (
            vec!["gzip", "br"],
            vec!["\tGZip ,", " identity , Br , "],
            "gzip, br",
        ),
        (vec!["gzip", "gzip"], vec!["gzip,,gzip"], "gzip, gzip"),
        (
            vec!["gzip", "deflate", "br", "zstd"],
            vec!["GZip, DEFLATE", "br,zstd"],
            "gzip, deflate, br, zstd",
        ),
    ]
}

/// 在真实 TCP 上接收完整 HTTP/1 请求，用实际长度切分压缩字节。
/// @param expected_requests 预期业务发送次数，每次响应后关闭连接。
/// @return 上游地址、原始头/解析头/原始正文接收通道和服务器任务。
async fn spawn_compressed_wire_upstream(
    expected_requests: usize,
) -> (
    String,
    mpsc::UnboundedReceiver<(String, HeaderMap, Bytes)>,
    JoinHandle<()>,
) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let base = format!("http://{}", listener.local_addr().unwrap());
    let (sender, receiver) = mpsc::unbounded_channel();
    let task = tokio::spawn(async move {
        for _ in 0..expected_requests {
            let (mut socket, _) = listener.accept().await.unwrap();
            let (head, headers, bytes) = timeout(Duration::from_secs(20), async {
                let mut raw = Vec::new();
                let mut chunk = [0u8; 8192];
                let mut header_end = None;
                let mut body_len = 0;
                loop {
                    let size = socket.read(&mut chunk).await.unwrap();
                    assert_ne!(size, 0, "上游请求在声明长度前结束");
                    raw.extend_from_slice(&chunk[..size]);
                    if header_end.is_none() {
                        if let Some(end) = raw.windows(4).position(|part| part == b"\r\n\r\n") {
                            let head = from_utf8(&raw[..end]).unwrap();
                            body_len = head
                                .lines()
                                .filter_map(|line| line.split_once(':'))
                                .find(|(name, _)| name.eq_ignore_ascii_case("content-length"))
                                .unwrap()
                                .1
                                .trim()
                                .parse::<usize>()
                                .unwrap();
                            header_end = Some(end + 4);
                        }
                    }
                    if let Some(end) = header_end {
                        if raw.len() >= end + body_len {
                            assert_eq!(
                                raw.len(),
                                end + body_len,
                                "线上正文不能超过实际 Content-Length"
                            );
                            let head = from_utf8(&raw[..end]).unwrap().to_string();
                            let mut headers = HeaderMap::new();
                            for line in head.lines().skip(1).filter(|line| !line.is_empty()) {
                                let (name, value) = line.split_once(':').unwrap();
                                headers.append(
                                    HeaderName::from_bytes(name.as_bytes()).unwrap(),
                                    value.trim().parse::<HeaderValue>().unwrap(),
                                );
                            }
                            break (head, headers, Bytes::copy_from_slice(&raw[end..]));
                        }
                    }
                }
            })
            .await
            .expect("等待实际压缩请求 TCP 字节超时");
            sender.send((head, headers, bytes)).unwrap();
            socket.write_all(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 19\r\nConnection: close\r\n\r\n{\"input_tokens\":42}").await.unwrap();
        }
    });
    (base, receiver, task)
}

/// 为指定测试网关装配正式路由与隔离的入口令牌。
/// @param service 使用测试依赖的网关。@return 路由与其接受的合成令牌。
async fn authenticated_gateway_router(service: Arc<GatewayService>) -> (Router, ApiToken) {
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    migrate(&pool, "sqlite").await.unwrap();
    let token_store = Arc::new(TokenStore::new(pool.clone(), "sqlite".into()));
    let mut token = ApiToken {
        id: 0,
        name: "合成编解码鉴权".into(),
        token: "synthetic-codec-api-key".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    token_store.create(&mut token).await.unwrap();
    let token = token_store
        .get_by_token(&token.token)
        .await
        .unwrap()
        .unwrap();
    let config = Config {
        server: ServerConfig {
            port: 0,
            host: "127.0.0.1".into(),
            tls_cert: None,
            tls_key: None,
        },
        database: DatabaseConfig {
            driver: Some("sqlite".into()),
            dsn: Some("sqlite::memory:".into()),
            host: String::new(),
            port: 0,
            user: String::new(),
            password: String::new(),
            dbname: String::new(),
        },
        redis: None,
        admin: AdminConfig {
            password: "synthetic-admin".into(),
        },
        log_level: "info".into(),
        usage_poll_interval: Duration::from_secs(300),
    };
    let router = build_router(
        &config,
        service.clone(),
        service.account_svc.clone(),
        Arc::new(TokenTester::new()),
        token_store,
        service.settings_store.clone(),
        Arc::new(PrimeLogStore::new(pool.clone())),
        Arc::new(OAuthFlowService::new()),
    );
    (router, token)
}


/// 合成响应样本，原字节既用于上游发送，也用于客户端逐字节断言。
#[derive(Clone)]
struct UsageResponseCase {
    label: String,
    content_type: &'static str,
    encoding: String,
    wire: Bytes,
}

fn usage_response_case(
    label: &str,
    source: &[u8],
    content_type: &'static str,
    codings: &[&str],
) -> UsageResponseCase {
    UsageResponseCase {
        label: label.to_owned(),
        content_type,
        encoding: codings
            .iter()
            .map(|value| {
                if *value == "raw-deflate" {
                    "deflate"
                } else {
                    *value
                }
            })
            .collect::<Vec<_>>()
            .join(", "),
        wire: Bytes::from(encode_gateway_test_body(source, codings)),
    }
}

fn usage_response_sse(text: &[u8], multiline: bool, newline: &str) -> Vec<u8> {
    let mut output = String::from("\u{feff}: synthetic-response-secret\n\n");
    let mut append = |value: Value| {
        output.push_str("event: synthetic\n");
        let data = if multiline {
            serde_json::to_string_pretty(&value).unwrap()
        } else {
            value.to_string()
        };
        for line in data.lines() {
            output.push_str("data: ");
            output.push_str(line);
            output.push('\n');
        }
        output.push('\n');
    };
    append(
        json!({"type":"message_start","message":{"id":"msg_usage_synthetic","model":"claude-sonnet-5","usage":{"input_tokens":1000,"output_tokens":0,"cache_read_input_tokens":500,"cache_creation_input_tokens":60,"cache_creation":{"ephemeral_5m_input_tokens":40,"ephemeral_1h_input_tokens":20}}}}),
    );
    for part in text.chunks(2048) {
        append(
            json!({"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":from_utf8(part).unwrap()}}),
        );
    }
    append(
        json!({"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":100}}),
    );
    append(json!({"type":"message_stop"}));
    output.replace('\n', newline).into_bytes()
}

async fn usage_response_gateway(
    cases: Arc<Vec<UsageResponseCase>>,
) -> (GatewayService, Account, Arc<AtomicUsize>, JoinHandle<()>) {
    let calls = Arc::new(AtomicUsize::new(0));
    let handler_calls = calls.clone();
    let app = Router::new().route(
        "/v1/messages",
        post(move |_: Bytes| {
            let case = cases[handler_calls.fetch_add(1, Ordering::SeqCst)].clone();
            async move {
                let mut response = Response::builder()
                    .header(CONTENT_TYPE, case.content_type)
                    .header("request-id", "req_usage_synthetic");
                if !case.encoding.is_empty() {
                    response = response.header(CONTENT_ENCODING, case.encoding);
                }
                let body = if case.content_type == "application/json" {
                    // 确定长度响应同时覆盖末帧后不再 poll EOF 的路径。
                    Body::from(case.wire)
                } else {
                    let frames: Vec<_> = case
                        .wire
                        .chunks(4093)
                        .map(|part| Ok::<_, Infallible>(Bytes::copy_from_slice(part)))
                        .collect();
                    Body::from_stream(tokio_stream::iter(frames))
                };
                response.body(body).unwrap()
            }
        }),
    );
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let base = format!("http://{}", listener.local_addr().unwrap());
    let server = tokio::spawn(async move {
        axum::serve(listener, app).await.unwrap();
    });
    let service = test_gateway_service_with_urls(base, String::new()).await;
    let account = create_setup_gateway_account(
        &service,
        "response-usage@example.invalid",
        "synthetic-response-usage",
        50,
    )
    .await;
    (service, account, calls, server)
}

async fn wait_for_usage_count(service: &GatewayService, account: &Account, count: i64) {
    timeout(Duration::from_secs(5), async {
        loop {
            let stats = service.request_usage(&[account.clone()]).await.unwrap();
            let requests = stats[&account.id].five_hour.requests;
            if requests >= count {
                assert_eq!(requests, count, "不得重复写入用量");
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("用量应异步完成");
}

fn usage_response_noise(length: usize) -> Vec<u8> {
    let mut noise = Vec::with_capacity(length);
    let mut state = 0x5197_d86a_3f04_2b61_u64;
    let alphabet = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    for _ in 0..length {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        noise.push(alphabet[(state & 63) as usize]);
    }
    noise
}

async fn assert_complete_usage_cases(cases: Vec<UsageResponseCase>) {
    let cases = Arc::new(cases);
    let (service, account, calls, server) = usage_response_gateway(cases.clone()).await;
    for (index, case) in cases.iter().enumerate() {
        let user_agent =
            ["python-httpx/0.28.1", "claude-cli/2.1.293 (external, cli)"][index % 2];
        let response = service.handle_request(profile_request("/v1/messages", Some(user_agent), json!({
            "model":"claude-sonnet-5","max_tokens":1024,"stream":case.content_type=="text/event-stream",
            "messages":[{"role":"user","content":"synthetic-response-secret"}]
        })), None).await;
        assert_eq!(response.status(), StatusCode::OK, "{}", case.label);
        assert_eq!(response.headers()[CONTENT_TYPE], case.content_type);
        assert_eq!(
            response
                .headers()
                .get(CONTENT_ENCODING)
                .and_then(|value| value.to_str().ok())
                .unwrap_or(""),
            case.encoding
        );
        let request_id = response.headers()["x-cc2api-request-id"]
            .to_str()
            .unwrap()
            .to_owned();
        let bytes = body::to_bytes(response.into_body(), 8 * 1024 * 1024)
            .await
            .unwrap_or_else(|error| panic!("完整读取合成响应失败：{}：{error}", case.label));
        assert_eq!(bytes, case.wire, "原始响应必须不变：{}", case.label);
        wait_for_usage_count(&service, &account, index as i64 + 1).await;
        let diagnostics = service.diagnostics_store().unwrap();
        diagnostics.flush().await.unwrap();
        let detail = diagnostics.detail(&request_id).await.unwrap();
        assert_eq!(detail.request.outcome, "success", "{}", case.label);
        assert_eq!(detail.request.attempt_count, 1);
        assert_eq!(detail.attempts.len(), 1);
        let attempt = &detail.attempts[0];
        assert_eq!(attempt.outcome, "success");
        assert!(!attempt.partial);
        assert_eq!(attempt.tokens.input_tokens, Some(1000));
        assert_eq!(attempt.tokens.output_tokens, Some(100));
        assert_eq!(attempt.tokens.cache_read_tokens, Some(500));
        assert_eq!(attempt.tokens.cache_write_tokens, Some(60));
        assert_eq!(attempt.tokens.cache_write_5m_tokens, Some(40));
        assert_eq!(attempt.tokens.cache_write_1h_tokens, Some(20));
        assert_eq!(attempt.response_model.as_deref(), Some("claude-sonnet-5"));
        assert!(attempt.ttft_ms.is_some());
        let serialized = serde_json::to_string(&detail).unwrap();
        assert!(!serialized.contains("synthetic-response-secret"));
        assert!(!serialized.contains("msg_usage_synthetic"));
    }
    let stats = service.request_usage(&[account.clone()]).await.unwrap();
    let window = &stats[&account.id].five_hour;
    assert_eq!(window.requests, cases.len() as i64);
    assert_eq!(window.tokens, cases.len() as i64 * 1660);
    assert_eq!(window.partial_requests, 0);
    assert_eq!(window.unpriced_requests, 0);
    assert!(window.cost_usd > 0.0);
    let diagnostics = service.diagnostics_store().unwrap();
    diagnostics.flush().await.unwrap();
    assert_eq!(
        diagnostics
            .list(DiagnosticQuery::default())
            .await
            .unwrap()
            .health
            .observation_failures,
        0
    );
    assert_eq!(calls.load(Ordering::SeqCst), cases.len());
    server.abort();
}

async fn create_setup_gateway_account(
    service: &GatewayService,
    email: &str,
    setup_token: &str,
    priority: i32,
) -> Account {
    let mut account = create_gateway_account(service, email, 1, 0).await;
    account.setup_token = setup_token.into();
    account.priority = priority;
    service.account_svc.update_account(&account).await.unwrap();
    account
}

async fn create_oauth_gateway_account(
    service: &GatewayService,
    email: &str,
    access_token: &str,
) -> Account {
    create_oauth_gateway_account_with_credentials(
        service,
        email,
        access_token,
        "refresh-old",
        Utc::now() + chrono::Duration::hours(1),
        50,
    )
    .await
}

async fn create_oauth_gateway_account_with_credentials(
    service: &GatewayService,
    email: &str,
    access_token: &str,
    refresh_token: &str,
    expires_at: chrono::DateTime<Utc>,
    priority: i32,
) -> Account {
    let mut account = create_gateway_account(service, email, 1, 0).await;
    account.auth_type = AccountAuthType::Oauth;
    account.setup_token.clear();
    account.access_token = access_token.into();
    account.refresh_token = refresh_token.into();
    account.expires_at = Some(expires_at);
    account.priority = priority;
    service.account_svc.update_account(&account).await.unwrap();
    account
}

fn messages_request() -> Request {
    Request::builder()
        .method("POST")
        .uri("/v1/messages")
        .header("content-type", "application/json")
        .header("user-agent", "AI-Hub-Monitor/1.0")
        .body(Body::from(
            serde_json::to_vec(&json!({
                "model": "claude-opus-4-8",
                "messages": [{"role":"user","content":"hi"}],
                "max_tokens": 16,
                "stream": false
            }))
            .unwrap(),
        ))
        .unwrap()
}

fn claude_code_messages_request(session_id: &str) -> Request {
    let user_id = json!({
        "device_id": "123e4567-e89b-12d3-a456-426614174001",
        "account_uuid": "123e4567-e89b-12d3-a456-426614174002",
        "session_id": session_id
    })
    .to_string();
    Request::builder()
        .method("POST")
        .uri("/v1/messages")
        .header("content-type", "application/json")
        .header("user-agent", "claude-code/2.1.220")
        .body(Body::from(
            serde_json::to_vec(&json!({
                "model": "claude-opus-4-8",
                "messages": [{"role":"user","content":"hi"}],
                "metadata": {"user_id": user_id},
                "max_tokens": 16,
                "stream": false
            }))
            .unwrap(),
        ))
        .unwrap()
}

fn claude_code_assistant_prefill_request(session_id: &str) -> Request {
    let user_id = json!({
        "device_id": "123e4567-e89b-12d3-a456-426614174001",
        "account_uuid": "123e4567-e89b-12d3-a456-426614174002",
        "session_id": session_id
    })
    .to_string();
    Request::builder()
        .method("POST")
        .uri("/v1/messages")
        .header("content-type", "application/json")
        .header("user-agent", "claude-code/2.1.220")
        .body(Body::from(
            serde_json::to_vec(&json!({
                "model": "claude-opus-4-8",
                "messages": [
                    {"role":"user","content":"hi"},
                    {"role":"assistant","content":"prefill"}
                ],
                "metadata": {"user_id": user_id},
                "max_tokens": 16,
                "stream": false
            }))
            .unwrap(),
        ))
        .unwrap()
}

fn count_tokens_request() -> Request {
    Request::builder()
        .method("POST")
        .uri(COUNT_TOKENS_PATH)
        .header("content-type", "application/json")
        .header("user-agent", "AI-Hub-Monitor/1.0")
        .body(Body::from(
            serde_json::to_vec(&json!({
                "model": "claude-opus-4-8",
                "messages": [{"role":"user","content":"hi"}]
            }))
            .unwrap(),
        ))
        .unwrap()
}

fn profile_request(path: &str, ua: Option<&str>, payload: serde_json::Value) -> Request {
    let mut builder = Request::builder()
        .method("POST")
        .uri(path)
        .header("content-type", "application/json");
    if let Some(ua) = ua {
        builder = builder.header("user-agent", ua);
        if path.starts_with("/v1/messages") && ua.starts_with("claude-") {
            builder = builder
                .header("x-stainless-package-version", "0.1.0")
                .header("x-stainless-runtime-version", "v1.0.0")
                .header("anthropic-beta", "claude-code-20250219");
        }
    }
    builder.body(Body::from(payload.to_string())).unwrap()
}

/// 构造真实同名 beta 多值，避免画像请求助手自动添加的 beta 干扰用例。
/// @param path 含原始 query 的请求目标。
/// @param ua 用于入口准入与画像选择的客户端 UA。
/// @param payload 合成请求体。
/// @param beta_rows 按插入顺序提供的同名 beta 头值。
/// @return 仅携带指定 beta 行的请求，交替使用大小写头名。
fn duplicate_beta_request(path: &str, ua: &str, payload: Value, beta_rows: &[&str]) -> Request {
    let mut request = profile_request(path, Some(ua), payload);
    request.headers_mut().remove("anthropic-beta");
    for (index, value) in beta_rows.iter().enumerate() {
        let name = HeaderName::from_bytes(if index % 2 == 0 {
            b"AnThRoPiC-BeTa"
        } else {
            b"anthropic-beta"
        })
        .unwrap();
        request.headers_mut().append(name, value.parse().unwrap());
    }
    request
}

fn profile_messages_payload() -> serde_json::Value {
    let fixture: serde_json::Value = serde_json::from_str(include_str!(
        "../../../../tests/fixtures/claude-code-2.1.260-profile.json"
    ))
    .unwrap();
    let mut payload: serde_json::Value =
        serde_json::from_str(fixture["hash_cases"][0]["body"].as_str().unwrap()).unwrap();
    payload["model"] = json!("claude-sonnet-5");
    payload["tools"] =
        json!([{"name":"advisor","model":"claude-sonnet-5","input_schema":{"type":"object"}}]);
    payload["metadata"] = json!({"user_id": json!({"device_id":"client-device","account_uuid":"client-account","session_id":"123e4567-e89b-12d3-a456-426614174800"}).to_string()});
    payload["profile_test_unknown"] = json!({"keep":true});
    payload["stream"] = json!(false);
    payload
}

fn profile_messages_payload_for(version: &str) -> serde_json::Value {
    let mut payload = profile_messages_payload();
    if version == "2.1.293" {
        payload["model"] = json!("claude-sonnet-5-5");
        payload["tools"][0]["model"] = json!("claude-sonnet-5-5");
    }
    payload
}

async fn wait_until_queue_waiting(service: &GatewayService, account: &Account, expected: i64) {
    let queue = service
        .account_svc
        .get_or_create_queue(account.id, account.concurrency)
        .await;
    for _ in 0..50 {
        if queue.waiting_count() == expected {
            return;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    assert_eq!(queue.waiting_count(), expected);
}

/// 构造带真实模型目录的 Antigravity 合成账号，用于 count_tokens 路由与权限测试。
/// @param name 账号名称。
/// @param email 合成邮箱。
/// @param mappings 该账号可见的公开模型到原生枚举映射。
/// @return 初始化完成的 AGY 账号模型实例。
fn synthetic_agy_count_tokens_account(
    name: &str,
    email: &str,
    mappings: Value,
) -> Account {
    let mut account = test_account();
    account.id = 0;
    account.name = name.into();
    account.email = email.into();
    account.platform = "antigravity".into();
    account.status = AccountStatus::Active;
    account.usage_data = json!({
        "capabilities": {
            "model_mappings": mappings
        }
    });
    account.usage_fetched_at = Some(Utc::now());
    account
}

/// 构造指定请求体与 User-Agent 的 `/v1/messages/count_tokens` 请求。
/// @param raw 原始请求体字节。
/// @param ua 客户端 User-Agent。
/// @return POST count_tokens 请求。
fn count_tokens_raw_request(raw: Vec<u8>, ua: &str) -> Request {
    Request::builder()
        .method("POST")
        .uri(COUNT_TOKENS_PATH)
        .header("content-type", "application/json")
        .header("user-agent", ua)
        .body(Body::from(raw))
        .unwrap()
}

mod passive_usage_and_codec;
mod dispatch_and_admission;
mod count_tokens_tests;
mod stream_and_stability;
mod intercept_and_classifiers;
mod tui_and_native_recovery;
