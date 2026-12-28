use crate::handler::proxies;
use crate::handler::session_policy_blocks;
use crate::model::proxy::ProxyConnection;
use crate::service::account::AccountCapacityInfo;
use crate::service::oauth_flow::GenerateAuthUrlRequest;
use crate::service::proxy::ProxyService;
use crate::service::runtime_transport::SystemInstallScope;
use crate::service::session_policy_block::SessionPolicyBlockConfig;
use crate::store::settings_store::{
    DEFAULT_SESSION_POLICY_BLOCK_DURATION_MINUTES, DEFAULT_SESSION_POLICY_BLOCK_ENABLED,
};
use axum::extract::{Path, Query, Request, State};
use axum::http::{HeaderMap, HeaderValue, StatusCode};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post, put};
use axum::{Json, Router};
use chrono::{TimeZone, Utc};
use futures_util::{StreamExt, TryStreamExt, stream};
use rust_embed::Embed;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::HashMap;
use std::sync::Arc;
use subtle::ConstantTimeEq;
use tracing::warn;
use uuid::Uuid;

use crate::config::Config;
use crate::error::AppError;
use crate::middleware::auth::{admin_auth, extract_key};
use crate::model::account::{
    AGY_AUTO_COMPACT_INVALID, Account, AccountAuthType, AccountPromptPlacement, AccountStatus,
    AgyClientExtensions, AgyProgressPrompt, CanonicalEnvData, CanonicalProcessData,
    CanonicalPromptEnvData, CliProcessImport, DEFAULT_AGY_AUTO_COMPACT_OVERRIDE,
    DEFAULT_UPSTREAM_SESSION_POOL_SIZE, DEFAULT_UPSTREAM_SESSION_REFRESH_POLICY,
    DEFAULT_UPSTREAM_SESSION_TTL_MINUTES, OAuthCredentialImport, TuiCliVersion,
    TuiSystemPromptPolicy, normalize_agy_auto_compact,
};
use crate::model::api_token::{self, ApiToken};
use crate::model::credential_ownership::{
    CredentialOwnershipInput, CredentialOwnershipSummary, OAuthRefreshRecoverRequest,
};
use crate::model::request_diagnostics::{
    AgyRequestUsage, DiagnosticDetail, DiagnosticPage, DiagnosticQuery, RequestLogMode,
};
use crate::model::request_usage::AgyGroupRequestUsage;
use crate::service::access_policy::{
    DEFAULT_ALLOWED_CLAUDE_CODE_VERSIONS, DEFAULT_ALLOWED_USER_AGENTS,
    DEFAULT_BLOCKED_CLAUDE_CODE_VERSIONS, validate_blocked_claude_code_versions,
    validate_claude_code_versions, validate_user_agent_patterns,
};
use crate::service::account::AccountService;
use crate::service::account_work::{AccountWorkSnapshot, AccountWorkUpdate};
use crate::service::gateway::{
    AutoModeClassifierMode, AutoModeSafeguardMode, CliBgStatusClassifierMode, GatewayService,
};
use crate::service::gemini::{self, GeminiService};
use crate::service::native_capture;
use crate::service::native_contract::{
    TUI_V2_PRESSURE_RECLAIM_SETTING, parse_tui_pressure_reclaim_secs, validate_idle_timeout,
};
use crate::service::oauth::TokenTester;
use crate::service::oauth_flow::OAuthFlowService;
use crate::service::rewriter::{
    CacheControlTtlRewrite, MessageCacheControlRewrite,
};
use crate::service::runtime_bridge::{self, RuntimeConfigPermit};
use crate::service::runtime_transport::tui_runtime_configured;
use crate::service::system_update;
use crate::service::tui_backend::TUI_V2;
use crate::service::tui_receipt_recovery::{self, ReceiptPage, ReceiptView};
use crate::service::v3_scheduling::{PhaseCounts, SchedulingConfig, now_ms};
use crate::service::version_profile::{
    ClaudeCodeProfileSelectionMode, all_profiles, profile_for_key,
};
use crate::store::prime_log_store::PrimeLogStore;
use crate::store::settings_store::{
    BLOCKED_CLIENT_TOOLS_KEY, CACHE_CONTROL_TTL_REWRITE_KEY, DEFAULT_BLOCKED_CLIENT_TOOLS,
    DEFAULT_CACHE_CONTROL_TTL_REWRITE, DEFAULT_CLAUDE_CODE_PROFILE_SELECTION_MODE_SETTING,
    DEFAULT_CLAUDE_CODE_VERSION_PROFILE_SETTING, DEFAULT_FABLE_STICKY_QUOTA_FALLBACK_ENABLED,
    DEFAULT_FABLE_WEEKLY_USAGE_LIMIT_PERCENT, DEFAULT_INTERCEPT_ASSISTANT_PREFILL_ENABLED,
    DEFAULT_INTERCEPT_ASSISTANT_PREFILL_MODELS, DEFAULT_INTERCEPT_AUTO_MODE_CLASSIFIER_STAGE1_MODE,
    DEFAULT_INTERCEPT_AUTO_MODE_CLASSIFIER_STAGE2_MODE, DEFAULT_INTERCEPT_AUTO_MODE_SAFEGUARD_MODE,

    DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODE,
    DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODELS,
    DEFAULT_INTERCEPT_WARMUP_AWAY_SUMMARY_ENABLED, DEFAULT_INTERCEPT_WARMUP_HAIKU_PROBE_ENABLED,
    DEFAULT_INTERCEPT_WARMUP_SUGGESTION_ENABLED, DEFAULT_INTERCEPT_WARMUP_TITLE_ENABLED,

    DEFAULT_MESSAGE_CACHE_CONTROL_REWRITE,

    DEFAULT_PROXY_CLIENT_POOL_ENABLED, DEFAULT_REWRITE_DISABLED_THINKING_ENABLED,
    DEFAULT_REWRITE_DISABLED_THINKING_MODELS,


    DEFAULT_STREAM_KEEPALIVE_ENABLED, DEFAULT_STREAM_KEEPALIVE_INTERVAL_SECS,
    DEFAULT_STREAM_UPSTREAM_IDLE_TIMEOUT_SECS, SUBAGENT_CACHE_CONTROL_TTL_REWRITE_KEY,
    SettingsStore,
};
use crate::store::settings_store::{OBSOLETE_SCHEDULING_KEYS, V3_SCHEDULING_DEFAULTS};
use crate::store::token_store::TokenStore;
use crate::store::claude_legacy_retirement::RETIRED_SETTINGS;

#[derive(Clone)]
pub struct AppState {
    pub gemini_svc: Arc<GeminiService>,
    pub gateway_svc: Arc<GatewayService>,
    pub account_svc: Arc<AccountService>,
    pub token_tester: Arc<TokenTester>,
    pub token_store: Arc<TokenStore>,
    pub settings_store: Arc<SettingsStore>,
    pub prime_log_store: Arc<PrimeLogStore>,
    pub oauth_flow_svc: Arc<OAuthFlowService>,
    pub proxy_svc: Arc<ProxyService>,
    pub admin_password: String,
}

pub fn build_router(
    cfg: &Config,
    gateway_svc: Arc<GatewayService>,
    account_svc: Arc<AccountService>,
    token_tester: Arc<TokenTester>,
    token_store: Arc<TokenStore>,
    settings_store: Arc<SettingsStore>,
    prime_log_store: Arc<PrimeLogStore>,
    oauth_flow_svc: Arc<OAuthFlowService>,
) -> Router {
    let proxy_svc = Arc::new(ProxyService::new(settings_store.database_pool()));
    let state = AppState {
        gemini_svc: Arc::new(GeminiService::with_usage_store(
            settings_store.database_pool(),
            gateway_svc.usage_store().clone(),
        )),
        proxy_svc,
        gateway_svc,
        account_svc,
        token_tester,
        token_store,
        settings_store,
        prime_log_store,
        oauth_flow_svc,
        admin_password: cfg.admin.password.clone(),
    };

    let admin_password = state.admin_password.clone();
    super::proxy_sync::start(state.clone());

    // 前端页面（显式注册 SPA 路由）
    let mut frontend_routes = Router::new().route("/", get(spa_handler));
    for path in [
        "/login",
        "/tokens",
        "/requests",
        "/session-blocks",
        "/tasks",
        "/settings",
        "/theme",
        "/proxies",
        "/updates",
        "/environments",
        "/nodes",
    ] {
        // 只为实际页面登记尾斜杠别名，API与未知路径继续沿原网关鉴权。
        frontend_routes = frontend_routes
            .route(path, get(spa_handler))
            .route(&format!("{path}/"), get(spa_handler));
    }

    // 前端静态资源
    let asset_routes = Router::new()
        .route("/assets/*rest", get(asset_handler))
        .route("/favicon.svg", get(asset_handler));

    // 管理 API（密码认证，完整路径注册）
    let admin_routes = Router::new()
        .route("/admin/proxies", get(proxies::list).post(proxies::create))
        .route("/admin/proxies/import", post(proxies::import))
        .route("/admin/proxies/identify", post(proxies::identify))
        .route(
            "/admin/proxies/:id",
            put(proxies::update).delete(proxies::delete),
        )
        .route("/admin/proxies/:id/probe", post(proxies::probe))
        .route(
            "/admin/runtime/system-update/status",
            get(system_update_status),
        )
        .route(
            "/admin/runtime/system-update/ack",
            post(system_update_status),
        )
        .route(
            "/admin/runtime/system-update/cutover",
            post(system_update_cutover),
        )
        .route(
            "/admin/runtime/system-update/tui-receipts",
            get(system_update_tui_receipts),
        )
        .route(
            "/admin/runtime/system-update/tui-receipts/:account/:id",
            post(system_update_recover_tui_receipt),
        )
        .route("/admin/accounts", get(list_accounts).post(create_account))
        .route(
            "/admin/accounts/:id",
            get(get_account).put(update_account).delete(delete_account),
        )
        .route("/admin/accounts/:id/test", post(test_account))
        .route("/admin/accounts/:id/usage", post(refresh_usage))
        .route("/admin/accounts/:id/usage-anchor", post(reanchor_usage_window))
        .route("/admin/accounts/:id/scheduling", get(account_scheduling))
        .route(
            "/admin/accounts/:id/native-preparation",
            get(native_preparation_status).post(request_native_preparation),
        )
        .route(
            "/admin/native-preparations",
            get(native_preparation_snapshots),
        )
        .route(
            "/admin/accounts/:id/scheduling/sessions",
            get(account_scheduling_sessions),
        )
        .route(
            "/admin/accounts/:id/cli-process/import",
            post(import_cli_process),
        )
        .route(
            "/admin/runtime/accounts/:id/lease",
            get(runtime_lease_status).post(runtime_lease_update),
        )
        .route(
            "/admin/accounts/:id/work-control",
            get(get_account_work).put(update_account_work),
        )
        .route(
            "/admin/runtime/accounts/:id/config",
            get(runtime_account_config),
        )
        .route(
            "/admin/runtime/accounts/:id/proxy-selection",
            post(commit_task_proxy_selection),
        )
        .route(
            "/admin/runtime/task-proxy-operations/:operation/claim",
            post(claim_task_proxy_selection),
        )
        .route(
            "/admin/accounts/:id/oauth-credentials/resolve",
            post(resolve_oauth_credentials),
        )
        .route(
            "/admin/runtime/credential-capabilities",
            get(credential_capabilities),
        )
        .route(
            "/admin/accounts/:id/oauth-ownership",
            get(credential_ownership).post(credential_handoff),
        )
        .route(
            "/admin/accounts/:id/oauth-credentials/import",
            post(import_oauth_credentials),
        )
        .route(
            "/admin/accounts/:id/oauth-credentials/import/:operation_id",
            get(oauth_import_status),
        )
        .route(
            "/admin/accounts/:id/oauth-credentials/recover-refresh",
            post(recover_oauth_refresh),
        )
        .route("/admin/tokens", get(list_tokens).post(create_token))
        .route(
            "/admin/tokens/:id",
            put(update_token).delete(delete_token_handler),
        )
        .route("/admin/dashboard", get(get_dashboard))
        .route(
            "/admin/runtime/session",
            post(runtime_bridge::grant_session),
        )
        .route("/runtime/logout", post(runtime_bridge::revoke_session))
        .route(
            "/admin/oauth/generate-auth-url",
            post(oauth_generate_auth_url),
        )
        .route(
            "/admin/oauth/generate-setup-token-url",
            post(oauth_generate_setup_token_url),
        )
        .route("/admin/oauth/exchange-code", post(oauth_exchange_code))
        .route(
            "/admin/oauth/:session_id/cancel",
            post(oauth_cancel_session),
        )
        .route(
            "/admin/accounts/:id/agy-credentials",
            get(agy_credential_status),
        )
        .route(
            "/admin/accounts/:id/agy-credentials/recover",
            post(agy_credential_recover),
        )
        .route(
            "/admin/oauth/exchange-setup-token-code",
            post(oauth_exchange_setup_token_code),
        )
        .route("/admin/settings", get(get_settings).put(update_settings))
        .route(
            "/admin/session-policy-blocks",
            get(session_policy_blocks::list),
        )
        .route(
            "/admin/session-policy-blocks/:id/release",
            post(session_policy_blocks::release),
        )
        .route("/admin/prime-logs", get(get_prime_logs))
        .route("/admin/request-diagnostics", get(list_request_diagnostics))
        .route(
            "/admin/request-diagnostics/:request_id/captures/:attempt_id",
            get(request_native_capture),
        )
        .route(
            "/admin/request-diagnostics/:request_id",
            get(request_diagnostic_detail),
        )
        .layer(middleware::from_fn(move |req, next: Next| {
            let pwd = admin_password.clone();
            admin_auth(pwd, req, next)
        }))
        .with_state(state.clone());

    // 蓝绿切流与待机预热内部控制路由（仅接受 V3_INTERNAL_TOKEN，不依赖后台密码，且绕过 standby/draining 拦截）。
    let internal_slot_routes = Router::new()
        .route("/internal/standby/ready", get(standby_ready))
        .route(
            "/internal/standby/activate-serving",
            post(standby_activate_serving),
        )
        .route(
            "/internal/standby/activate-background",
            post(standby_activate_background),
        )
        .route(
            "/admin/runtime/system-update/slot-drain",
            post(system_update_slot_drain),
        )
        .route(
            "/admin/runtime/system-update/slot-resume",
            post(system_update_slot_resume),
        )
        .route(
            "/admin/runtime/system-update/live-replay",
            get(system_update_live_replay),
        )
        .with_state(state.clone());

    // 组合路由：前端 + 管理 API + 蓝绿槽位控制 + 其余全部透传网关
    Router::new()
        .merge(frontend_routes)
        .merge(asset_routes)
        .merge(admin_routes)
        .merge(internal_slot_routes)
        .merge(
            if std::env::var("V3_RUNTIME_URL")
                .unwrap_or_default()
                .is_empty()
            {
                Router::new()
            } else {
                runtime_bridge::routes()
            },
        )
        .route("/api/hello", get(hello_get).head(hello_head))
        .route("/v1beta/models", get(gemini::models))
        .route("/v1beta/models/:action", post(gemini::generate))
        .route("/v1/messages/count_tokens", post(gateway_count_tokens))
        .route("/v1/messages/count_tokens/", post(gateway_count_tokens))
        .fallback(gateway_fallback)
        .layer(middleware::from_fn(system_update::middleware))
        .with_state(state)
}

// --- Handlers ---

/// 读取双端维护接管证明；管理员鉴权沿用管理路由。
/// @return 精确 epoch、完整响应生命周期内的进程活动数与活跃账号 ID 列表。
async fn system_update_status(State(state): State<AppState>) -> Result<Json<Value>, AppError> {
    let mut snapshot = system_update::snapshot()?;
    snapshot["tui_tool_pending"] = json!(state.account_svc.awaiting_tui_tools().await?);
    snapshot["active_accounts"] = json!(state.account_svc.active_account_ids().await);
    Ok(Json(snapshot))
}

/// 核验内部控制服务令牌（兼容 `x-v3-service-token` 与 `Authorization: Bearer`）。
fn require_internal_slot_token(headers: &HeaderMap) -> Result<(), AppError> {
    let expected = std::env::var("V3_INTERNAL_TOKEN").unwrap_or_default();
    if expected.len() < 32 {
        return Err(AppError::Unauthorized);
    }
    let service_hdr = headers
        .get("x-v3-service-token")
        .and_then(|v| v.to_str().ok())
        .unwrap_or_default();
    let bearer_hdr = headers
        .get("authorization")
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.strip_prefix("Bearer "))
        .unwrap_or_default();
    let ok = bool::from(expected.as_bytes().ct_eq(service_hdr.as_bytes()))
        || bool::from(expected.as_bytes().ct_eq(bearer_hdr.as_bytes()));
    if !ok {
        return Err(AppError::Unauthorized);
    }
    Ok(())
}

/// 蓝绿待机槽就绪探针：在 `standby`/`serving`/`active` 任一阶段零 DB 写入回报槽位身份。
async fn standby_ready(headers: HeaderMap) -> Result<Json<Value>, AppError> {
    require_internal_slot_token(&headers)?;
    Ok(Json(json!({
        "ready": true,
        "slot": crate::service::slot_lifecycle::current_slot(),
        "stage": crate::service::slot_lifecycle::current_stage().as_str(),
        "draining": crate::service::slot_lifecycle::is_slot_draining(),
    })))
}

/// 推进绿组至 `serving` 阶段：执行幂等默认配置初始化并开放代理接单，仍不启动后台循环。
async fn standby_activate_serving(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, AppError> {
    require_internal_slot_token(&headers)?;
    let stage = run_standby_activate_serving(&state.settings_store).await?;
    Ok(Json(json!({
        "ok": true,
        "slot": crate::service::slot_lifecycle::current_slot(),
        "stage": stage.as_str(),
    })))
}

async fn run_standby_activate_serving(
    settings_store: &SettingsStore,
) -> Result<crate::service::slot_lifecycle::SlotStage, AppError> {
    settings_store.ensure_scheduling_defaults().await?;
    settings_store
        .ensure_native_message_cache_defaults()
        .await?;
    settings_store.ensure_subagent_cache_ttl().await?;
    Ok(crate::service::slot_lifecycle::activate_serving())
}

/// 推进绿组至完整 `active` 阶段：在蓝绿不可逆提交后执行一次性配置补齐并唤醒后台调度循环。
async fn standby_activate_background(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, AppError> {
    require_internal_slot_token(&headers)?;
    let stage = run_standby_activate_background(&state.settings_store, &state.gateway_svc).await?;
    Ok(Json(json!({
        "ok": true,
        "slot": crate::service::slot_lifecycle::current_slot(),
        "stage": stage.as_str(),
    })))
}

async fn run_standby_activate_background(
    settings_store: &SettingsStore,
    gateway_svc: &GatewayService,
) -> Result<crate::service::slot_lifecycle::SlotStage, AppError> {
    // 仅在切流提交与蓝组持久排空之后才持久化补齐共享白名单，确保切前失败回退蓝组零副作用。
    settings_store
        .ensure_cli_bg_status_classifier_models_defaults()
        .await?;
    // 绿组在 Standby 阶段已按旧库值预加载过分类器配置，补齐后立即刷新内存快照生效。
    gateway_svc.reload_cli_bg_status_classifier_config().await?;
    Ok(crate::service::slot_lifecycle::activate_background())
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SlotDrainInput {
    #[serde(default)]
    drain_hold_ms: Option<u64>,
    #[serde(default)]
    persistent: bool,
}

/// 将本槽位置入有界暂存排空（默认 4000ms 自愈）或切流确认后的持久排空态。
async fn system_update_slot_drain(
    headers: HeaderMap,
    Json(input): Json<SlotDrainInput>,
) -> Result<Json<Value>, AppError> {
    require_internal_slot_token(&headers)?;
    let hold_ms = input.drain_hold_ms.unwrap_or(4_000);
    crate::service::slot_lifecycle::enter_slot_drain(hold_ms, input.persistent);
    Ok(Json(json!({
        "draining": true,
        "persistent": input.persistent,
        "drain_hold_ms": hold_ms,
        "slot": crate::service::slot_lifecycle::current_slot(),
    })))
}

/// 切前失败回退时撤销蓝组排空，立即恢复接单。
async fn system_update_slot_resume(headers: HeaderMap) -> Result<Json<Value>, AppError> {
    require_internal_slot_token(&headers)?;
    crate::service::slot_lifecycle::resume_slot();
    Ok(Json(json!({
        "draining": false,
        "slot": crate::service::slot_lifecycle::current_slot(),
    })))
}

#[derive(Deserialize)]
struct LiveReplayQuery {
    key: String,
}

/// 只读核验本网关是否仍在活跃执行指定 AGY `batch_key`（供绿组 P0 防跨网关双发）。
async fn system_update_live_replay(
    State(state): State<AppState>,
    headers: HeaderMap,
    Query(query): Query<LiveReplayQuery>,
) -> Result<Json<Value>, AppError> {
    require_internal_slot_token(&headers)?;
    let live_state = state.gemini_svc.live_replay_state(&query.key);
    Ok(Json(json!({
        "key": query.key,
        "state": live_state,
    })))
}

#[derive(Deserialize)]
struct ReceiptPageQuery {
    #[serde(default)]
    after: String,
}

/// 读取公开回执状态。@param state 应用。@param query 页游标。@return 管理分页。
async fn system_update_tui_receipts(
    State(state): State<AppState>,
    Query(query): Query<ReceiptPageQuery>,
) -> Result<Json<ReceiptPage>, AppError> {
    Ok(Json(
        tui_receipt_recovery::list(&state.account_svc, &query.after).await?,
    ))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ReceiptRecoveryInput {
    revision: String,
}

/// 立即恢复同一账号的原记录。@param state 应用。@param path 冻结的账号及回执。@param input 当前修订。
/// @return 单条核对结果。
async fn system_update_recover_tui_receipt(
    State(state): State<AppState>,
    Path((account, id)): Path<(i64, String)>,
    Json(input): Json<ReceiptRecoveryInput>,
) -> Result<Json<ReceiptView>, AppError> {
    Ok(Json(
        tui_receipt_recovery::recover(&state.account_svc, account, &id, &input.revision).await?,
    ))
}

/// 原维护身份和明确协商的推理取消范围。
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SystemUpdateCutover {
    operation_id: String,
    epoch: String,
    #[serde(default)]
    preserve_tui: bool,
    #[serde(default)]
    cancel_tui_inference: bool,
}

/// 通知本代网关结束普通推理，凭据事务继续沿原活动证明收口。
/// @param state 应用。@param headers 内部服务证明。@param input 原维护身份。@return 同代接管回执。
async fn system_update_cutover(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(input): Json<SystemUpdateCutover>,
) -> Result<Json<Value>, AppError> {
    require_v3_credential_service(&headers)?;
    if !input.preserve_tui && state.account_svc.awaiting_tui_tools().await? {
        return Err(AppError::ServiceUnavailable(
            "请先完成原 V2 工具轮，再切换服务".into(),
        ));
    }
    let receipt = system_update::cutover(
        &input.operation_id,
        &input.epoch,
        input.preserve_tui,
        input.cancel_tui_inference,
    )?;
    state.gemini_svc.release_tools_for_cutover();
    Ok(Json(receipt))
}

const CLAUDE_CODE_HELLO_BODY: &[u8] = br#"{"message": "hello"}"#;

/// 返回 Claude Code 连通性预检的 GET 响应。
async fn hello_get() -> Response {
    hello_response(true)
}

/// 返回 Claude Code 连通性预检的 HEAD 响应。
async fn hello_head() -> Response {
    hello_response(false)
}

fn hello_response(include_body: bool) -> Response {
    Response::builder()
        .status(StatusCode::OK)
        .header("content-type", "application/json; charset=utf-8")
        .header("content-length", CLAUDE_CODE_HELLO_BODY.len().to_string())
        .body(axum::body::Body::from(if include_body {
            CLAUDE_CODE_HELLO_BODY
        } else {
            &[]
        }))
        .expect("固定 hello 响应必须可构造")
}

/// 网关透传 fallback：鉴权 + 代理上游
async fn gateway_fallback(State(state): State<AppState>, mut req: Request) -> Response {
    let api_token = match authenticate_gateway_token(&state, extract_key(&req)).await {
        Ok(t) => t,
        Err(resp) => return resp,
    };
    req.extensions_mut().insert(state.gemini_svc.clone());
    state.gateway_svc.handle_authenticated(req, api_token).await
}

/// count_tokens 专用入口：鉴权 + 代理 Anthropic token counting API。
async fn gateway_count_tokens(State(state): State<AppState>, req: Request) -> Response {
    let api_token = match authenticate_gateway_token(&state, extract_key(&req)).await {
        Ok(t) => t,
        Err(resp) => return resp,
    };
    state
        .gateway_svc
        .handle_count_tokens_request(req, Some(&api_token))
        .await
}

/// 校验网关 API token。
async fn authenticate_gateway_token(state: &AppState, key: String) -> Result<ApiToken, Response> {
    if key.is_empty() {
        return Err(err_json(StatusCode::UNAUTHORIZED, "missing api key"));
    }
    match state.token_store.get_by_token(&key).await {
        Ok(Some(t)) => Ok(t),
        Ok(None) => Err(err_json(StatusCode::UNAUTHORIZED, "invalid api key")),
        Err(_) => Err(err_json(
            StatusCode::INTERNAL_SERVER_ERROR,
            "authentication failed",
        )),
    }
}

/// 统一 JSON 错误响应
fn err_json(status: StatusCode, msg: &str) -> Response {
    (status, Json(serde_json::json!({"error": msg}))).into_response()
}

// --- Account Handlers ---

#[derive(Deserialize)]
struct PageQuery {
    page: Option<i64>,
    page_size: Option<i64>,
}

/// 管理账号筛选参数，旧分页请求仍可省略新增字段。
#[derive(Deserialize)]
struct AccountListQuery {
    platform: Option<String>,
    page: Option<i64>,
    page_size: Option<i64>,
    q: Option<String>,
    status: Option<String>,
}

/// 分页返回账号和网关当前生效的画像配置。
///
/// @param state 管理应用状态。
/// @param query 分页参数。
/// @return 账号分页与只读画像配置。
async fn list_accounts(
    State(state): State<AppState>,
    Query(query): Query<AccountListQuery>,
) -> Result<Json<serde_json::Value>, AppError> {
    let page = query.page.unwrap_or(1).max(1);
    let page_size = query.page_size.unwrap_or(12).clamp(1, 100);
    let search = query.q.as_deref().unwrap_or("").trim();
    let status = query.status.as_deref().unwrap_or("");
    let platform = query.platform.as_deref().unwrap_or("claude_code");
    if !["claude_code", "antigravity", "all"].contains(&platform) {
        return Err(AppError::BadRequest("账号平台筛选无效".into()));
    }
    if search.chars().count() > 256 || !["", "active", "error", "disabled"].contains(&status) {
        return Err(AppError::BadRequest("账号搜索或状态参数无效".into()));
    }
    let (accounts, total) = state
        .account_svc
        .list_accounts_filtered(page, page_size, search, status, platform)
        .await?;
    let total_pages = (total + page_size - 1) / page_size;
    let profile_config = state.gateway_svc.profile_selection_config().await;
    let request_usage = match state.gateway_svc.request_usage(&accounts).await {
        Ok(stats) => Some(stats),
        Err(error) => {
            warn!("账号用量统计读取失败: {}", error);
            None
        }
    };
    let agy_ids = accounts
        .iter()
        .filter(|account| account.is_antigravity())
        .map(|account| account.id)
        .collect::<Vec<_>>();
    let agy_usage = agy_account_usage(&state, &agy_ids).await;
    let agy_group_usage = agy_account_group_usage(&state, &accounts).await;
    let profile_selection_mode = match profile_config.mode {
        ClaudeCodeProfileSelectionMode::ClientVersion => "client_version",
        ClaudeCodeProfileSelectionMode::Account => "account",
    };

    let ids = accounts
        .iter()
        .map(|account| account.id)
        .collect::<Vec<_>>();
    let binding_counts = account_binding_counts(&state.account_svc, &ids).await;

    let credential_ownerships = state.account_svc.credential_ownerships().await?;
    let pending_refresh_ids = state.account_svc.pending_tui_oauth_refresh_ids().await?;
    let connections = accounts
        .iter()
        .filter_map(|account| {
            ProxyConnection::parse(&account.proxy_url)
                .ok()
                .map(|value| value.private_url)
        })
        .collect::<Vec<_>>();
    let proxy_records = state.proxy_svc.store.matching(&connections).await?;

    // 账号列表仍须报告编辑能力。探测并行有界，避免离线账号串行拖慢整页。
    let views: Vec<Value> = stream::iter(accounts.iter().cloned())
        .map(|account| {
            let service = state.account_svc.clone();
            async move {
                let mut value = account_api_value(&account);
                crate::service::tui_backend::append_view(&service, &account, &mut value).await?;
                Ok::<_, AppError>(value)
            }
        })
        .buffered(8)
        .try_collect()
        .await?;
    // 为每个账号附加遥测会话过期时间 + 调度评分信息
    let mut data: Vec<serde_json::Value> = Vec::with_capacity(accounts.len());
    for (a, mut obj) in accounts.iter().zip(views) {
        obj["work_control"] =
            serde_json::to_value(state.account_svc.work_controls.snapshot(a.id).await?)
                .map_err(|_| AppError::Internal("账号工作状态编码失败".into()))?;
        if let Ok(connection) = ProxyConnection::parse(&a.proxy_url) {
            if let Some(proxy) = proxy_records
                .iter()
                .find(|proxy| proxy.connection.private_url == connection.private_url)
            {
                obj["proxy_id"] = json!(proxy.id);
                obj["proxy_name"] = json!(proxy.name);
            }
        }

        if !a.is_claude_code() {
            if a.is_antigravity() {
                obj["credential_state"] = state.account_svc.agy_state(a.id).await?;
                obj["agy_request_usage"] = json!(agy_usage.get(&a.id));
                obj["agy_group_request_usage"] = json!(agy_group_usage.get(&a.id));
                append_agy_account_metrics(
                    &state.account_svc,
                    a,
                    binding_counts.as_ref(),
                    &mut obj,
                )
                .await;
            }
            data.push(obj);
            continue;
        }

        let ownership = credential_ownerships.get(&a.id);
        let oauth_refresh_pending =
            a.auth_type == AccountAuthType::Oauth && pending_refresh_ids.contains(&a.id);
        obj["credential_ownership"] = ownership
            .map(|value| json!({"owner":value.owner,"phase":value.phase,"protocol":value.protocol}))
            .unwrap_or(Value::Null);
        obj["oauth_refresh_pending"] = json!(oauth_refresh_pending);
        obj["request_usage"] = request_usage
            .as_ref()
            .and_then(|stats| stats.get(&a.id))
            .map(|stats| serde_json::to_value(stats).unwrap_or_default())
            .unwrap_or_default();
        // 附加实时调度评分和并发/排队状态
        let si = append_account_live_metrics(&state.account_svc, a, &mut obj).await;
        append_scheduling_view_with_credential_state(
            &state.account_svc,
            a,
            &si,
            binding_counts.as_ref(),
            ownership,
            oauth_refresh_pending,
            &mut obj,
        )
        .await;
        match state.account_svc.get_upstream_session_pool_status(a).await {
            Ok(pool) => {
                obj["upstream_session_pool_active_count"] = serde_json::json!(pool.active_count);
                obj["upstream_session_pool_capacity"] =
                    serde_json::json!(a.upstream_session_pool_size.max(0));
                obj["upstream_session_pool_oldest_last_seen_ms"] =
                    serde_json::json!(pool.oldest_last_seen_ms);
                obj["upstream_session_pool_newest_last_seen_ms"] =
                    serde_json::json!(pool.newest_last_seen_ms);
            }
            Err(e) => {
                warn!(
                    "upstream session pool status read failed: account={} error={}",
                    a.id, e
                );
                obj["upstream_session_pool_active_count"] = serde_json::json!(0);
                obj["upstream_session_pool_capacity"] =
                    serde_json::json!(a.upstream_session_pool_size.max(0));
            }
        }
        data.push(obj);
    }

    Ok(Json(serde_json::json!({
        "account_counts": state.account_svc.platform_counts(platform).await?,
        "data": data,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "claude_code_profile_selection_mode": profile_selection_mode,
        "claude_code_version_profile": profile_config.default_profile.key,
    })))
}

/// 管理端的客户端系统提示词动作，按已验证的内核能力提供。
#[derive(Clone, Copy, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum ClientSystemPromptPolicy {
    Append,
    Replace,
    Independent,
    UserReminder,
    NativeWithExtensions,
    Ignore,
}

fn account_api_value(account: &Account) -> Value {
    let mut value = json!(account);
    if let Some(row) = value.as_object_mut() {
        row.remove("agy_v2_preserve_client_context");
    }
    if !account.is_antigravity()
        && let Some(row) = value.as_object_mut()
    {
        row.remove("agy_subagent_prompt");
        row.remove("agy_keep_model_identity");
        row.remove("agy_keep_git_attribution");
        row.remove("agy_keep_token_budget");
        row.remove("agy_keep_builtin_claude_skills");
    }
    if account.is_antigravity() {
        if let Some(row) = value.as_object_mut() {
            row.remove("tui_cli_version");
            row.remove("claude_subagent_prompt");
        }
        let policy = if account.agy_v2_preserve_client_context {
            ClientSystemPromptPolicy::NativeWithExtensions
        } else if account.ignore_client_system_prompt {
            ClientSystemPromptPolicy::Ignore
        } else if account.agy_system_prompt_as_user_reminder {
            ClientSystemPromptPolicy::UserReminder
        } else {
            ClientSystemPromptPolicy::Independent
        };
        value["client_system_prompt_policy"] = json!(policy);
    } else if account.is_claude_code() {
        if let Some(row) = value.as_object_mut() {
            row.remove("agy_progress_prompt");
            row.remove("agy_auto_compact_override");
        }
        crate::service::tui_backend::append_v1_system_prompt(
            &mut value,
            account,
            &account.request_backend,
        );
    }
    value
}

/// 管理端创建账号载荷，省略账号用量控制线时默认关闭。
#[derive(Deserialize)]
struct CreateAccountRequest {
    platform: Option<String>,
    agy_system_prompt_homoglyph_enabled: Option<bool>,
    agy_system_prompt_as_user_reminder: Option<bool>,
    agy_v2_preserve_client_context: Option<Value>,
    agy_keep_model_identity: Option<bool>,
    agy_keep_git_attribution: Option<bool>,
    agy_keep_token_budget: Option<bool>,
    agy_keep_builtin_claude_skills: Option<bool>,
    agy_progress_prompt: Option<AgyProgressPrompt>,
    agy_subagent_prompt: Option<AccountPromptPlacement>,
    agy_auto_compact_override: Option<String>,
    claude_subagent_prompt: Option<AccountPromptPlacement>,
    client_system_prompt_policy: Option<ClientSystemPromptPolicy>,
    agy_gif_frames_enabled: Option<bool>,
    agy_disable_safety_filtering: Option<bool>,
    agy_oauth_unified: Option<bool>,
    agy_kernel_preset: Option<String>,
    cli_identity: Option<CliIdentityImport>,
    credential_ownership: Option<CredentialOwnershipInput>,
    name: Option<String>,
    email: String,
    token: Option<String>,
    setup_token: Option<String>,
    auth_type: Option<String>,
    access_token: Option<String>,
    refresh_token: Option<String>,
    expires_at: Option<i64>,
    proxy_url: Option<String>,
    proxy_id: Option<String>,
    proxy_revision: Option<String>,
    tui_cli_version: Option<TuiCliVersion>,
    request_backend: Option<String>,
    account_uuid: Option<String>,
    organization_uuid: Option<String>,
    subscription_type: Option<String>,
    rate_limit_tier: Option<String>,
    concurrency: Option<i32>,
    priority: Option<i32>,
    rpm_limit: Option<i32>,
    #[serde(default)]
    five_hour_usage_limit_percent: i32,
    #[serde(default)]
    seven_day_usage_limit_percent: i32,
    auto_poll_usage: Option<bool>,
    allow_fast_mode: Option<bool>,
    upstream_session_pool_enabled: Option<bool>,
    upstream_session_pool_size: Option<i32>,
    upstream_session_ttl_minutes: Option<i32>,
    upstream_session_refresh_policy: Option<String>,
}

/// 受控 CLI 导入，只接受已经观测到的设备字段和实际基础环境。
#[derive(Deserialize)]
struct CliIdentityImport {
    device_id: String,
    environment_id: String,
    source: String,
    canonical_env: CanonicalEnvData,
    canonical_prompt: CanonicalPromptEnvData,
    canonical_process: Option<CanonicalProcessData>,
}

impl CliIdentityImport {
    /// 核对请求观察或已通过官方 CLI 实测的本地字段来源。
    /// @return 来源与版本相符时为 true；未知映射保持拒绝。
    fn has_confirmed_source(&self) -> bool {
        self.source == "cli:/v1/messages:metadata.user_id.device_id"
            || matches!(
                (
                    self.source.as_str(),
                    self.canonical_env.version.as_str(),
                    self.canonical_env.version_base.as_str(),
                ),
                ("cli:2.1.293:config.userID", "2.1.293", "2.1.293")
                    | ("cli:2.1.354:config.userID", "2.1.354", "2.1.354")
            )
    }
}

const DEFAULT_OAUTH_CREDENTIAL_VALIDITY_SECONDS: i64 = 2400;

/// 凭据导入只允许可信 v3 服务调用，管理密码本身不能替代服务证明。
/// @param headers 服务请求头。
/// @return 服务证明有效时返回空值。
fn require_v3_credential_service(headers: &HeaderMap) -> Result<(), AppError> {
    let expected = std::env::var("V3_INTERNAL_TOKEN").unwrap_or_default();
    let supplied = headers
        .get("x-v3-service-token")
        .and_then(|value| value.to_str().ok())
        .unwrap_or_default();
    if std::env::var("V3_RUNTIME_URL")
        .unwrap_or_default()
        .is_empty()
        || expected.len() < 32
        || !bool::from(expected.as_bytes().ct_eq(supplied.as_bytes()))
    {
        return Err(AppError::Unauthorized);
    }
    Ok(())
}

/// 将真实 CLI 重授权凭据提交到原关联账号。
/// @param state 应用服务。
/// @param id 原账号 ID。
/// @param headers 可信服务证明。
/// @param input 身份、新凭据与登录租约。
/// @return 最终持久化的最小凭据快照。
async fn import_oauth_credentials(
    State(state): State<AppState>,
    Path(id): Path<i64>,
    headers: HeaderMap,
    Json(input): Json<OAuthCredentialImport>,
) -> Result<Json<serde_json::Value>, AppError> {
    require_v3_credential_service(&headers)?;
    let snapshot = state
        .account_svc
        .import_oauth_credentials(id, &input)
        .await?;
    Ok(Json(
        serde_json::json!({"imported": true, "account_id": snapshot.account_id,
        "operation_id": input.operation_id, "access_token": snapshot.access_token,
        "refresh_token": snapshot.refresh_token, "expires_at": snapshot.expires_at}),
    ))
}

/// 查询持久提交回执，不将网络错误误当作未提交。
/// @param state 应用服务。
/// @param id 账号 ID。
/// @param operation_id 唯一操作 ID。
/// @param headers 可信服务证明。
/// @return 未提交结果或当前权威凭据快照。
async fn oauth_import_status(
    State(state): State<AppState>,
    Path((id, operation_id)): Path<(i64, String)>,
    headers: HeaderMap,
) -> Result<Json<serde_json::Value>, AppError> {
    require_v3_credential_service(&headers)?;
    let snapshot = state
        .account_svc
        .oauth_import_status(id, &operation_id)
        .await?;
    Ok(Json(match snapshot {
        Some(value) => serde_json::json!({"imported": true, "account_id": value.account_id,
            "operation_id": operation_id, "access_token": value.access_token,
            "refresh_token": value.refresh_token, "expires_at": value.expires_at}),
        None => {
            serde_json::json!({"imported": false, "account_id": id, "operation_id": operation_id})
        }
    }))
}

/// 受信任调度器对单账号占用租约的操作。
#[derive(Deserialize)]
struct RuntimeLeaseInput {
    operation: String,
    owner: String,
    generation: Option<String>,
    system_install: Option<SystemInstallScope>,
}

/// 查询账号门禁，便于在服务重启后对账。
/// @param state 管理服务状态。
/// @param id 当前账号 ID。
/// @return 持久租约和活动请求数。
async fn runtime_lease_status(
    State(state): State<AppState>,
    Path(id): Path<i64>,
) -> Result<Json<serde_json::Value>, AppError> {
    let account = state.account_svc.get_account(id).await?;
    let queue = state
        .account_svc
        .get_or_create_queue(id, account.concurrency)
        .await;
    let mut snapshot = queue.runtime_gate.snapshot();
    snapshot["waiting"] = serde_json::json!(queue.waiting_count());
    if account.is_claude_code() {
        snapshot["tui_pending"] = json!(state.account_svc.tui_pending(id).await?);
    } else if account.is_antigravity() {
        snapshot["agy_pending"] = json!(state.account_svc.agy_pending(id).await?);
    }
    Ok(Json(snapshot))
}

/// 提供账号配置的唯一来源，避免调度器使用已经漂移的代理。
/// @param id 绑定账号 ID。
/// @return 不包含 OAuth 凭据的配置。
#[derive(Deserialize)]
struct RuntimeConfigQuery {
    capacity_operation: Option<String>,
}

async fn runtime_account_config(
    State(state): State<AppState>,
    Path(id): Path<i64>,
    Query(query): Query<RuntimeConfigQuery>,
) -> Result<Json<serde_json::Value>, AppError> {
    let account = state.account_svc.get_account(id).await?;
    if account.is_antigravity() {
        let work = state.account_svc.work_controls.snapshot(id).await?;
        let mut configuration = json!({"account_id":account.id,"platform":account.platform,"proxy_url":account.proxy_url,
            "auth_type":account.auth_type,"status":account.status,"email":account.email,"concurrency":account.concurrency,
            "work_enabled":work.work_enabled,"api_accepting":work.api_accepting,
            "request_backend":"agy159","credential_state":state.account_svc.agy_state(id).await?});
        if let Some(preset) = account.usage_data["initial_kernel_preset"]
            .as_str()
            .filter(|value| *value == "1.6.1-v2")
        {
            configuration["initial_kernel_preset"] = json!(preset);
        }
        if let Some(operation) = query.capacity_operation {
            configuration["capacity_edit_active"] =
                json!(state.account_svc.agy_capacity_edit_active(id, &operation));
        }
        return Ok(Json(configuration));
    }
    Ok(Json(
        serde_json::json!({"account_id": account.id, "platform": account.platform, "proxy_url": account.proxy_url,
        "auth_type": account.auth_type, "status": account.status, "email": account.email,
        "request_backend": account.request_backend, "concurrency": account.concurrency,
        "account_uuid": account.account_uuid, "organization_uuid": account.organization_uuid,
        "credential_ownership_protocol":1,
        "credential_ownership":state.account_svc.credential_ownership(id).await?}),
    ))
}

/// 编排持有任务身份锁，外层管理桥持有目录锁的内部选线回调。
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct TaskProxyCommit {
    operation_id: String,
    expected_connection: String,
    connection: String,
}

/// 运行时在登记活动后请求领取固定任务的选择。字段只用于内部核对。
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct TaskProxyClaim {
    account_id: i64,
    gateway_account_id: Option<i64>,
    selection_revision: String,
    connection: String,
}

/// 拒绝超时后才到达或重复领取的请求。@param state 服务。@param operation 票据。@param headers 内部证明。@param input 冻结选择。@return 领取结果。
async fn claim_task_proxy_selection(
    State(state): State<AppState>,
    Path(operation): Path<String>,
    headers: HeaderMap,
    Json(input): Json<TaskProxyClaim>,
) -> Result<Json<Value>, AppError> {
    require_v3_credential_service(&headers)?;
    state.proxy_svc.task_selections.claim(
        &operation,
        input.account_id,
        input.gateway_account_id,
        &input.selection_revision,
        &input.connection,
    )?;
    Ok(Json(json!({"claimed":true})))
}

/// 在原配置许可内按原连接比较更新，禁止将账号凭据快照整行写回。
/// @param state 应用状态。@param id 网关身份。@param headers 内部服务证明。@param input 原连接和目标。
/// @return 明确的单字段写入回执。
async fn commit_task_proxy_selection(
    State(state): State<AppState>,
    Path(id): Path<i64>,
    headers: HeaderMap,
    Json(input): Json<TaskProxyCommit>,
) -> Result<Json<Value>, AppError> {
    require_v3_credential_service(&headers)?;
    let _ticket = state.proxy_svc.task_selections.gateway_commit(
        &input.operation_id,
        id,
        &input.connection,
    )?;
    if !input.connection.is_empty() {
        ProxyConnection::parse(&input.connection)?;
    }
    let account = state.account_svc.get_account(id).await?;
    if !account.is_claude_code() {
        return Err(AppError::BadRequest(
            "此运行接口仅适用于 Claude Code".into(),
        ));
    }
    if account.proxy_url != input.expected_connection {
        return Err(AppError::BadRequest("账号代理已变化，请重新读取".into()));
    }
    if account.proxy_url == input.connection {
        return Ok(Json(json!({"ok":true})));
    }
    if state
        .account_svc
        .credential_ownership(id)
        .await?
        .is_some_and(|ownership| !ownership.gateway_ready())
    {
        return Err(AppError::BadRequest(
            "账号凭据正在维护，请完成后再切换代理".into(),
        ));
    }
    let _permit = config_permit(&state, &account, true).await?;
    let current = state.account_svc.get_account(id).await?;
    if current.proxy_url != input.expected_connection {
        return Err(AppError::BadRequest("账号代理已变化，请重新读取".into()));
    }
    if current.proxy_url != input.connection
        && !state
            .account_svc
            .synchronize_proxy_connection(&current, &input.connection)
            .await?
    {
        return Err(AppError::BadRequest("账号代理保存冲突，请重新读取".into()));
    }
    Ok(Json(json!({"ok":true})))
}

/// 管理共享 CLI 租约与排他维护；只有维护原子关闭 API 入场。
/// @param state 管理服务状态。
/// @param id 当前账号 ID。
/// @param input owner、代次和操作。
/// @return 当前租约及活动数；不同 owner/旧代次拒绝。
async fn runtime_lease_update(
    State(state): State<AppState>,
    Path(id): Path<i64>,
    headers: HeaderMap,
    Json(input): Json<RuntimeLeaseInput>,
) -> Result<Json<serde_json::Value>, AppError> {
    if std::env::var("V3_RUNTIME_URL")
        .unwrap_or_default()
        .is_empty()
    {
        return Err(AppError::BadRequest("v3 runtime is not configured".into()));
    }
    let _update_activity = if matches!(
        input.operation.as_str(),
        "prepare" | "prepare-cli" | "prepare-cli-shared"
    ) {
        Some(system_update::cli_admission(id, &input.owner).await?)
    } else {
        None
    };
    let account = state.account_svc.get_account(id).await?;
    let system_install = if let Some(scope) = input.system_install.as_ref() {
        require_v3_credential_service(&headers)?;
        if input.operation != "claim" || !account.is_claude_code() || !scope.authorized(id, &input.owner) {
            return Err(AppError::Conflict("账号安装许可与当前维护范围不符".into()));
        }
        true
    } else {
        false
    };
    let agy_migration = account.is_antigravity()
        && input
            .owner
            .strip_prefix("node-migration:")
            .is_some_and(|operation| {
                operation.len() == 32
                    && operation
                        .bytes()
                        .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
            });
    let agy_node_sync =
        account.is_antigravity() && input.owner.starts_with("maintenance:node-sync:");
    if account.is_antigravity()
        && (!(input.owner.starts_with("maintenance:") || agy_migration)
            || !matches!(
                input.operation.as_str(),
                "prepare" | "claim" | "heartbeat" | "release"
            ))
    {
        return Err(AppError::BadRequest("AGY账号仅开放环境维护许可".into()));
    }
    if matches!(
        input.operation.as_str(),
        "prepare" | "prepare-cli" | "prepare-cli-shared" | "claim"
    ) {
        if let Some(ownership) = state.account_svc.credential_ownership(id).await? {
            let controlled = input.owner.starts_with("binding:")
                || (ownership.phase == "reauth"
                    && ownership.lease_owner.as_deref() == Some(input.owner.as_str()));
            if !ownership.gateway_ready() && !controlled {
                return Err(AppError::ServiceUnavailable(
                    "账号凭据正在交接或需要核对，不能启动普通 CLI 作业".into(),
                ));
            }
        }
    }
    let queue = state
        .account_svc
        .get_or_create_queue(id, account.concurrency)
        .await;
    if input.operation == "prepare" {
        if agy_migration {
            state
                .account_svc
                .prepare_agy_migration(id, &input.owner)
                .await?;
        } else if agy_node_sync {
            state
                .account_svc
                .prepare_agy_node_sync(id, &input.owner)
                .await?;
        } else {
            queue.runtime_gate.prepare(&input.owner)?;
        }
    } else if input.operation == "prepare-cli" {
        queue.runtime_gate.prepare_cli(&input.owner)?;
    } else if input.operation == "prepare-cli-shared" {
        queue.runtime_gate.prepare_shared_cli(&input.owner)?;
    } else {
        if input.operation == "claim"
            && !system_install
            && account.is_claude_code()
            && crate::service::runtime_lease::is_rolling_drain_owner(&input.owner)
            && state.account_svc.tui_pending(id).await?
        {
            return Err(AppError::ServiceUnavailable(
                "原 V2 工具轮仍需在源节点收口".into(),
            ));
        }
        if input.operation == "claim"
            && !system_install
            && account.is_antigravity()
            && crate::service::runtime_lease::is_rolling_drain_owner(&input.owner)
            && state.account_svc.agy_pending(id).await?
        {
            return Err(AppError::ServiceUnavailable(
                "原 AGY 活跃回执仍需在源节点收口".into(),
            ));
        }
        queue.runtime_gate.update(
            &input.owner,
            input.generation.as_deref().unwrap_or_default(),
            &input.operation,
        )?;
    }
    let mut snapshot = queue.runtime_gate.snapshot();
    snapshot["waiting"] = serde_json::json!(queue.waiting_count());
    Ok(Json(snapshot))
}
const MIN_OAUTH_CREDENTIAL_VALIDITY_SECONDS: i64 = 60;
const MAX_OAUTH_CREDENTIAL_VALIDITY_SECONDS: i64 = 7200;

/// 管理端解析 OAuth 凭据的请求体。
#[derive(Deserialize)]
struct ResolveOAuthCredentialsRequest {
    min_validity_seconds: Option<i64>,
    force_refresh: Option<bool>,
}

/// 管理端返回给受信任消费者的最小 OAuth 凭据快照。
#[derive(Serialize)]
struct ResolveOAuthCredentialsResponse {
    account_id: i64,
    access_token: String,
    refresh_token: String,
    expires_at: i64,
}

fn normalize_oauth_credential_validity_seconds(value: Option<i64>) -> Result<i64, AppError> {
    let value = value.unwrap_or(DEFAULT_OAUTH_CREDENTIAL_VALIDITY_SECONDS);
    if !(MIN_OAUTH_CREDENTIAL_VALIDITY_SECONDS..=MAX_OAUTH_CREDENTIAL_VALIDITY_SECONDS)
        .contains(&value)
    {
        return Err(AppError::BadRequest(format!(
            "min_validity_seconds 必须为 {}-{}",
            MIN_OAUTH_CREDENTIAL_VALIDITY_SECONDS, MAX_OAUTH_CREDENTIAL_VALIDITY_SECONDS
        )));
    }
    Ok(value)
}

/// 校验独立保存的 V1 后端。@param value 提交的值。@return 后端值或校验错误。
fn validate_request_backend(value: &str) -> Result<String, AppError> {
    match value {
        "native293" => Ok(value.into()),
        _ => Err(AppError::BadRequest(
            "转发方式仅支持原生运行时 V1 或交互运行时 V2".into(),
        )),
    }
}

/// 附加两平台共用的实时容量和速率数据。@param service 账号服务。@param account 当前账号。@param view 账号视图。@return 调度摘要可复用的容量快照。
async fn append_account_live_metrics(
    service: &AccountService,
    account: &Account,
    view: &mut Value,
) -> AccountCapacityInfo {
    let capacity = service.get_account_capacity_info(account).await;
    view["current_concurrency"] = json!(capacity.current_concurrency);
    view["current_concurrency_units"] = json!(capacity.current_concurrency_units);
    view["max_concurrency_units"] = json!(capacity.max_concurrency_units);
    view["active_requests"] = json!(capacity.active_requests);
    view["queued_requests"] = json!(capacity.queued);
    view["queued_request_units"] = json!(capacity.queued_request_units);
    view["transient_backoff_waiting"] = json!(capacity.transient_backoff_waiting);
    view["transient_backoff_remaining_ms"] = json!(capacity.transient_backoff_remaining_ms);
    if let Ok(rpm) = service.get_account_rpm_status(account).await {
        view["rpm_current"] = json!(rpm.current);
        view["rpm_remaining"] = json!(rpm.remaining);
        view["rpm_window_reset_at"] = json!(rpm.window_reset_at.to_rfc3339());
        view["rpm_saturated"] = json!(rpm.saturated);
    }
    capacity
}

/// 附加反重力账号的实时容量、评分和模型组额度。
/// @param service 账号服务。@param account 当前账号。@param binding_counts 有效绑定数。
/// @param view 账号视图。@return 无。
async fn append_agy_account_metrics(
    service: &AccountService,
    account: &Account,
    binding_counts: Option<&HashMap<i64, i64>>,
    view: &mut Value,
) {
    let capacity = append_account_live_metrics(service, account, view).await;
    view["agy_quota_exhaustion"] = json!(AccountService::agy_quota_exhaustion(account, Utc::now()));
    append_scheduling_view(service, account, &capacity, binding_counts, view).await;
}

/// 批量读取管理页当前有效绑定。
/// @param service 账号服务。@param ids 账号 ID。@return 失败和未启用时为空。
async fn account_binding_counts(
    service: &AccountService,
    ids: &[i64],
) -> Option<HashMap<i64, i64>> {
    let scheduler = service.scheduler()?;
    match scheduler.store.counts(ids, now_ms()).await {
        Ok(counts) => Some(counts),
        Err(error) => {
            warn!(%error, "账号调度绑定数读取失败");
            None
        }
    }
}

/// 将两平台共用的调度摘要写入管理视图。
/// @param service 账号服务。@param account 当前账号。@param capacity 当前容量。
/// @param binding_counts 有效绑定数。@param view 响应对象。@return 无。
async fn append_scheduling_view(
    service: &AccountService,
    account: &Account,
    capacity: &AccountCapacityInfo,
    binding_counts: Option<&HashMap<i64, i64>>,
    view: &mut Value,
) {
    if service.scheduler().is_none() {
        return;
    }
    if let Some(counts) = binding_counts
        && let Ok(summary) = service
            .v3_summary(
                account,
                capacity,
                counts.get(&account.id).copied().unwrap_or(0),
            )
            .await
    {
        view["v3_scheduling"] = json!(summary);
    } else {
        view["v3_scheduling_error"] = json!("调度观测不可用");
    }
}

/// 复用列表批量读取的凭据归属与刷新待确认状态写入调度摘要，避免逐账号查询。
/// @param service 账号服务。@param account 当前账号。@param capacity 当前容量。
/// @param binding_counts 有效绑定数。@param ownership 脱敏归属摘要。@param oauth_refresh_pending 是否刷新待确认。
/// @param view 响应对象。@return 无。
async fn append_scheduling_view_with_credential_state(
    service: &AccountService,
    account: &Account,
    capacity: &AccountCapacityInfo,
    binding_counts: Option<&HashMap<i64, i64>>,
    ownership: Option<&CredentialOwnershipSummary>,
    oauth_refresh_pending: bool,
    view: &mut Value,
) {
    if service.scheduler().is_none() {
        return;
    }
    if let Some(counts) = binding_counts
        && let Ok(summary) = service
            .v3_summary_with_credential_state(
                account,
                capacity,
                counts.get(&account.id).copied().unwrap_or(0),
                ownership,
                oauth_refresh_pending,
            )
            .await
    {
        view["v3_scheduling"] = json!(summary);
    } else {
        view["v3_scheduling_error"] = json!("调度观测不可用");
    }
}

/// 读取反重力模型组的真实账本统计。
/// @param state 网关状态。@param accounts 当前管理视图账号。@return 按账号索引的统计。
async fn agy_account_group_usage(
    state: &AppState,
    accounts: &[Account],
) -> HashMap<i64, AgyGroupRequestUsage> {
    match state
        .gateway_svc
        .usage_store()
        .agy_summaries(accounts, Utc::now())
        .await
    {
        Ok(stats) => stats,
        Err(error) => {
            warn!(%error, "反重力模型组账本统计读取失败");
            HashMap::new()
        }
    }
}

/// 读取当前账号视图的已记录用量。@param state 网关状态。@param ids 反重力账号。@return 缺失表示诊断统计不可用。
async fn agy_account_usage(state: &AppState, ids: &[i64]) -> HashMap<i64, AgyRequestUsage> {
    let Some(store) = state.gateway_svc.diagnostics_store() else {
        return HashMap::new();
    };
    match store.agy_request_usage(ids, Utc::now()).await {
        Ok(stats) => stats,
        Err(error) => {
            warn!(%error, "反重力网关用量统计读取失败");
            HashMap::new()
        }
    }
}

/// 按身份读取配置供跨页直达编辑。@param state 服务。@param id 身份。@return 账号配置。
async fn get_account(
    State(state): State<AppState>,
    Path(id): Path<i64>,
) -> Result<Json<Value>, AppError> {
    let account = state.account_svc.get_account(id).await?;
    let mut value = account_api_value(&account);
    crate::service::tui_backend::append_view(&state.account_svc, &account, &mut value).await?;
    if account.is_antigravity() {
        value["credential_state"] = state.account_svc.agy_state(id).await?;
        value["agy_request_usage"] = json!(agy_account_usage(&state, &[id]).await.get(&id));
        let usage = agy_account_group_usage(&state, std::slice::from_ref(&account)).await;
        value["agy_group_request_usage"] = json!(usage.get(&id));
        let counts = account_binding_counts(&state.account_svc, &[id]).await;
        append_agy_account_metrics(&state.account_svc, &account, counts.as_ref(), &mut value).await;
    } else if account.is_claude_code() {
        value["credential_ownership"] = state
            .account_svc
            .credential_ownership_summary(id)
            .await?
            .map(|item| json!({"owner":item.owner,"phase":item.phase,"protocol":item.protocol}))
            .unwrap_or(Value::Null);
        value["oauth_refresh_pending"] = json!(
            state
                .account_svc
                .is_oauth_refresh_pending(&account)
                .await?
        );
        value["request_usage"] = cc_account_request_usage(&state, &account).await;
    }
    value["work_control"] =
        serde_json::to_value(state.account_svc.work_controls.snapshot(id).await?)
            .map_err(|_| AppError::Internal("账号工作状态编码失败".into()))?;
    Ok(Json(value))
}

/// 读取独立工作控制。@param state 服务。@param id 账号。@return 实际准入与收尾状态。
async fn get_account_work(
    State(state): State<AppState>,
    Path(id): Path<i64>,
) -> Result<Json<AccountWorkSnapshot>, AppError> {
    state.account_svc.get_account(id).await?;
    Ok(Json(state.account_svc.work_controls.snapshot(id).await?))
}

/// 热更新接单；关联部署的整体工作由编排协调。@param state 服务。@param id 账号。@param headers 内部证明。@param input 增量。@return 已保存状态。
async fn update_account_work(
    State(state): State<AppState>,
    Path(id): Path<i64>,
    headers: HeaderMap,
    Json(input): Json<AccountWorkUpdate>,
) -> Result<Json<AccountWorkSnapshot>, AppError> {
    let account = state.account_svc.get_account(id).await?;
    if input.work_enabled.is_some()
        && std::env::var("V3_RUNTIME_URL").is_ok_and(|value| !value.is_empty())
    {
        require_v3_credential_service(&headers)?;
    }
    let snapshot = state.account_svc.work_controls.update(id, input).await?;
    if account.is_antigravity() {
        state.account_svc.notify_native_change(id, true);
    }
    Ok(Json(snapshot))
}

async fn create_account(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(req): Json<CreateAccountRequest>,
) -> Result<(StatusCode, Json<Value>), AppError> {
    let _proxy_guard = state.proxy_svc.mutations.lock().await;
    let selected_proxy = if let Some(id) = req.proxy_id.as_deref() {
        if req.proxy_url.is_some() {
            return Err(AppError::BadRequest("代理ID与地址不能同时提交".into()));
        }
        let proxy = state.proxy_svc.store.get(id).await?;
        if req
            .proxy_revision
            .as_deref()
            .is_some_and(|revision| revision != proxy.revision)
        {
            return Err(AppError::BadRequest("所选代理已变化，请重新选择".into()));
        }
        Some(proxy.connection.private_url)
    } else {
        req.proxy_url
    };
    if req.email.is_empty() {
        return Err(AppError::BadRequest("email is required".into()));
    }
    let platform = req.platform.as_deref().unwrap_or("claude_code");
    if !["claude_code", "antigravity"].contains(&platform) {
        return Err(AppError::BadRequest("账号平台无效".into()));
    }
    if platform == "antigravity" && req.auth_type.as_deref() != Some("oauth") {
        return Err(AppError::BadRequest("AGY 账号仅支持原生 OAuth".into()));
    }
    if platform == "claude_code" && req.agy_system_prompt_homoglyph_enabled == Some(true) {
        return Err(AppError::BadRequest("同形体开关仅适用于 AGY 账号".into()));
    }
    if platform != "antigravity" && req.agy_progress_prompt.is_some() {
        return Err(AppError::BadRequest("进度提示仅适用于 AGY 账号".into()));
    }
    if platform != "antigravity" && req.agy_subagent_prompt.is_some() {
        return Err(AppError::BadRequest("子代理提示仅适用于 AGY 账号".into()));
    }
    if platform != "antigravity" && req.agy_auto_compact_override.is_some() {
        return Err(AppError::BadRequest("自动压缩阈值仅适用于 AGY 账号".into()));
    }
    let agy_auto_compact_override = if platform == "antigravity" {
        // 新建 AGY 账号省略该字段时默认使用 100%，显式传空串仍保留为原厂默认。
        let raw = req
            .agy_auto_compact_override
            .as_deref()
            .unwrap_or(DEFAULT_AGY_AUTO_COMPACT_OVERRIDE);
        normalize_agy_auto_compact(raw)
            .ok_or_else(|| AppError::BadRequest(AGY_AUTO_COMPACT_INVALID.into()))?
    } else {
        String::new()
    };
    if platform != "claude_code" && req.claude_subagent_prompt.is_some() {
        return Err(AppError::BadRequest("子代理提示仅适用于 Claude 账号".into()));
    }
    if platform != "antigravity" && req.agy_system_prompt_as_user_reminder == Some(true) {
        return Err(AppError::BadRequest(
            "提示词位置试验仅适用于 AGY 账号".into(),
        ));
    }
    if platform == "antigravity"
        && (req.cli_identity.is_some()
            || req.credential_ownership.is_some()
            || req
                .request_backend
                .as_deref()
                .is_some_and(|value| value != "legacy")
            || req.auto_poll_usage == Some(true)
            || req.five_hour_usage_limit_percent != 0
            || req.seven_day_usage_limit_percent != 0)
    {
        return Err(AppError::BadRequest(
            "AGY 账号配置包含 Claude Code 专用字段".into(),
        ));
    }
    if platform != "antigravity" && req.agy_gif_frames_enabled == Some(true) {
        return Err(AppError::BadRequest("GIF 抽帧仅适用于 AGY 账号".into()));
    }
    if platform != "antigravity" && req.agy_disable_safety_filtering == Some(true) {
        return Err(AppError::BadRequest("原生安全开关仅适用于 AGY 账号".into()));
    }
    if platform != "antigravity"
        && (req.agy_oauth_unified.is_some() || req.agy_kernel_preset.is_some())
    {
        return Err(AppError::BadRequest("AGY OAuth 选项仅适用于 AGY 账号".into()));
    }
    if let Some(preset) = req.agy_kernel_preset.as_deref()
        && preset != "1.6.1-v2"
    {
        return Err(AppError::BadRequest(
            "初始请求内核预设仅支持 1.6.1-v2".into(),
        ));
    }
    if platform == "antigravity" && req.tui_cli_version.is_some() {
        return Err(AppError::BadRequest("V2 CLI 版本仅适用于 Claude 账号".into()));
    }
    let backend = if platform == "antigravity" {
        "legacy".to_owned()
    } else {
        match req.request_backend.as_deref() {
            // 旧创建客户端显式发送 legacy 时也使用当前 V1 默认值。
            None | Some("legacy") => "native293".to_owned(),
            Some(TUI_V2) if tui_runtime_configured() => TUI_V2.to_owned(),
            Some(value) => validate_request_backend(value)?,
        }
    };
    let policy = req.client_system_prompt_policy;
    if req.agy_v2_preserve_client_context.is_some() {
        return Err(AppError::BadRequest(
            "请使用公开的客户端系统提示词动作".into(),
        ));
    }
    if platform != "antigravity"
        && (req.agy_keep_model_identity.is_some()
            || req.agy_keep_git_attribution.is_some()
            || req.agy_keep_token_budget.is_some()
            || req.agy_keep_builtin_claude_skills.is_some())
    {
        return Err(AppError::BadRequest(
            "客户端扩展条目仅适用于 AGY 账号".into(),
        ));
    }
    let agy_user_reminder = match (platform, backend.as_str(), policy) {
        ("antigravity", _, Some(ClientSystemPromptPolicy::UserReminder)) => true,
        ("antigravity", _, Some(ClientSystemPromptPolicy::Independent)) => false,
        (
            "antigravity",
            _,
            None
            | Some(ClientSystemPromptPolicy::Ignore | ClientSystemPromptPolicy::NativeWithExtensions),
        ) => req.agy_system_prompt_as_user_reminder.unwrap_or_default(),
        (
            "claude_code",
            "native293",
            Some(
                ClientSystemPromptPolicy::Replace
                    | ClientSystemPromptPolicy::Ignore
                    | ClientSystemPromptPolicy::UserReminder,
            ),
        )
        | (
            "claude_code",
            TUI_V2,
            Some(ClientSystemPromptPolicy::Append | ClientSystemPromptPolicy::Ignore),
        )
        | ("claude_code", _, None) => false,
        _ => {
            return Err(AppError::BadRequest(
                "当前账号的客户端系统提示词动作无效".into(),
            ));
        }
    };
    let default_auth = if backend == TUI_V2 {
        "oauth"
    } else {
        "setup_token"
    };
    let auth_type = req.auth_type.unwrap_or_else(|| default_auth.into()).into();
    if backend == TUI_V2 && auth_type != AccountAuthType::Oauth {
        return Err(AppError::BadRequest("交互运行时 V2 需要 OAuth 凭据".into()));
    }
    let setup_token = req.setup_token.or(req.token).unwrap_or_default();
    let mut account = Account {
        platform: platform.into(),
        agy_system_prompt_homoglyph_enabled: req
            .agy_system_prompt_homoglyph_enabled
            .unwrap_or(false),
        agy_system_prompt_as_user_reminder: agy_user_reminder,
        agy_v2_preserve_client_context: matches!(
            policy,
            Some(ClientSystemPromptPolicy::NativeWithExtensions)
        ),
        agy_client_extensions: AgyClientExtensions {
            model_identity: req.agy_keep_model_identity.unwrap_or_default(),
            git_attribution: req.agy_keep_git_attribution.unwrap_or_default(),
            token_budget: req.agy_keep_token_budget.unwrap_or_default(),
            builtin_claude_skills: req.agy_keep_builtin_claude_skills.unwrap_or_default(),
        },
        agy_progress_prompt: req.agy_progress_prompt.unwrap_or_default(),
        agy_subagent_prompt: req.agy_subagent_prompt.unwrap_or_default(),
        agy_auto_compact_override,
        claude_subagent_prompt: req.claude_subagent_prompt.unwrap_or_default(),
        ignore_client_system_prompt: matches!(policy, Some(ClientSystemPromptPolicy::Ignore)),
        native_system_prompt_as_user_reminder: backend == "native293"
            && matches!(policy, Some(ClientSystemPromptPolicy::UserReminder)),
        tui_cli_version: req.tui_cli_version.unwrap_or_default(),
        tui_system_prompt_policy: Default::default(),
        agy_gif_frames_enabled: req.agy_gif_frames_enabled.unwrap_or_default(),
        agy_disable_safety_filtering: req.agy_disable_safety_filtering.unwrap_or_default(),
        id: 0,
        name: req.name.unwrap_or_default(),
        email: req.email,
        status: AccountStatus::Active,
        auth_type,
        setup_token,
        access_token: req.access_token.unwrap_or_default(),
        refresh_token: req.refresh_token.unwrap_or_default(),
        expires_at: req.expires_at.and_then(timestamp_millis_to_utc),
        oauth_refreshed_at: None,
        auth_error: String::new(),
        proxy_url: selected_proxy.unwrap_or_default(),
        device_id: String::new(),
        canonical_env: serde_json::json!({}),
        canonical_prompt: serde_json::json!({}),
        canonical_process: serde_json::json!({}),
        request_backend: backend,
        account_uuid: req.account_uuid,
        organization_uuid: req.organization_uuid,
        subscription_type: req.subscription_type,
        rate_limit_tier: req.rate_limit_tier,
        concurrency: req.concurrency.unwrap_or(3),
        priority: req.priority.unwrap_or(50),
        rpm_limit: req.rpm_limit.unwrap_or(0).max(0),
        five_hour_usage_limit_percent: req.five_hour_usage_limit_percent,
        seven_day_usage_limit_percent: req.seven_day_usage_limit_percent,
        rate_limited_at: None,
        rate_limit_reset_at: None,
        disable_reason: String::new(),
        auto_poll_usage: req.auto_poll_usage.unwrap_or(false),
        allow_fast_mode: req.allow_fast_mode.unwrap_or(false),
        upstream_session_pool_enabled: req.upstream_session_pool_enabled.unwrap_or(false),
        upstream_session_pool_size: req
            .upstream_session_pool_size
            .unwrap_or(DEFAULT_UPSTREAM_SESSION_POOL_SIZE),
        upstream_session_ttl_minutes: req
            .upstream_session_ttl_minutes
            .unwrap_or(DEFAULT_UPSTREAM_SESSION_TTL_MINUTES),
        upstream_session_refresh_policy: req
            .upstream_session_refresh_policy
            .unwrap_or_else(|| DEFAULT_UPSTREAM_SESSION_REFRESH_POLICY.to_string()),
        usage_data: {
            let mut usage = serde_json::json!({});
            if platform == "antigravity" {
                if req.agy_oauth_unified == Some(true) {
                    usage["platform"] = json!("antigravity");
                    usage["oauth_unified"] = json!(true);
                }
                if req.agy_kernel_preset.as_deref() == Some("1.6.1-v2") {
                    usage["platform"] = json!("antigravity");
                    usage["initial_kernel_preset"] = json!("1.6.1-v2");
                }
            }
            usage
        },
        usage_fetched_at: None,
        created_at: chrono::Utc::now(),
        updated_at: chrono::Utc::now(),
    };
    if let Some(identity) = req.cli_identity {
        let expected = std::env::var("V3_INTERNAL_TOKEN").unwrap_or_default();
        let supplied = headers
            .get("x-v3-service-token")
            .and_then(|value| value.to_str().ok())
            .unwrap_or_default();
        if expected.len() < 32
            || !bool::from(expected.as_bytes().ct_eq(supplied.as_bytes()))
            || identity.environment_id.len() != 32
            || !identity
                .environment_id
                .bytes()
                .all(|value| value.is_ascii_hexdigit())
            || !identity.has_confirmed_source()
        {
            return Err(AppError::Unauthorized);
        }
        account.device_id = identity.device_id;
        account.canonical_env = serde_json::to_value(identity.canonical_env)
            .map_err(|_| AppError::BadRequest("invalid CLI environment".into()))?;
        account.canonical_prompt = serde_json::to_value(identity.canonical_prompt)
            .map_err(|_| AppError::BadRequest("invalid CLI prompt environment".into()))?;
        if let Some(process) = identity.canonical_process {
            let version = account.canonical_env["version"]
                .as_str()
                .unwrap_or_default();
            if !process.has_valid_cli_observation(&identity.environment_id, version) {
                return Err(AppError::BadRequest(
                    "invalid CLI process observation".into(),
                ));
            }
            account.canonical_process = serde_json::to_value(process)
                .map_err(|_| AppError::BadRequest("invalid CLI process observation".into()))?;
        }
        let ownership = req
            .credential_ownership
            .as_ref()
            .ok_or_else(|| AppError::BadRequest("CLI 账号创建需要凭据交接协议 1".into()))?;
        if ownership.identity.environment_id != identity.environment_id {
            return Err(AppError::BadRequest("创建归属与 CLI 环境不一致".into()));
        }
        state
            .account_svc
            .create_cli_account_owned(&mut account, Some(ownership))
            .await?;
    } else {
        state.account_svc.create_account(&mut account).await?;
    }
    let mut value = account_api_value(&account);
    if account.request_backend == TUI_V2 {
        crate::service::tui_backend::append_view(&state.account_svc, &account, &mut value).await?;
    }
    Ok((StatusCode::CREATED, Json(value)))
}

/// 仅导入已绑定账号的进程实测值，不调用凭据解析或停止发送器。
/// @param state 当前应用服务。
/// @param id 原关联账号 ID。
/// @param headers 管理鉴权与内部服务证明。
/// @param input 独立进程指标载荷。
/// @return 更新后的进程指标，不含凭据。
async fn import_cli_process(
    State(state): State<AppState>,
    Path(id): Path<i64>,
    headers: HeaderMap,
    Json(input): Json<CliProcessImport>,
) -> Result<Json<serde_json::Value>, AppError> {
    require_v3_credential_service(&headers)?;
    let account = state.account_svc.get_account(id).await?;
    let queue = state
        .account_svc
        .get_or_create_queue(id, account.concurrency)
        .await;
    let lease = queue
        .runtime_gate
        .prepare(&format!("gateway-config:{}", Uuid::new_v4()))?;
    let permit = RuntimeConfigPermit { queue, lease };
    if permit.queue.runtime_gate.snapshot()["active"]
        .as_i64()
        .unwrap_or(0)
        != 0
        || permit.queue.waiting_count() != 0
    {
        return Err(AppError::BadRequest(
            "账号当前有活动请求，请稍后更新进程指标".into(),
        ));
    }
    let process = state.account_svc.import_cli_process(id, &input).await?;
    Ok(Json(
        serde_json::json!({"ok": true, "account_id": id, "canonical_process": process}),
    ))
}

pub(super) async fn config_permit(
    state: &AppState,
    account: &Account,
    force: bool,
) -> Result<Option<RuntimeConfigPermit>, AppError> {
    runtime_bridge::account_config_permit(&state.account_svc, account, force, None).await
}

/// 解码可选套餐字段，区分未提交与明确清除。
/// @param updates 原始增量载荷。
/// @param key 受控字段名。
/// @return 外层为空表示保持原值，内层为空表示清除。
fn subscription_update(
    updates: &serde_json::Value,
    key: &str,
) -> Result<Option<Option<String>>, AppError> {
    let Some(value) = updates.get(key) else {
        return Ok(None);
    };
    if value.is_null() {
        return Ok(Some(None));
    }
    let raw = value
        .as_str()
        .ok_or_else(|| AppError::BadRequest(format!("{key} 必须为文本或空值")))?;
    if raw.len() > 256 || raw.chars().any(char::is_control) {
        return Err(AppError::BadRequest(format!(
            "{key} 必须为不含控制字符的短文本"
        )));
    }
    Ok(Some(
        (!raw.trim().is_empty()).then(|| raw.trim().to_string()),
    ))
}

async fn update_account(
    State(state): State<AppState>,
    Path(id): Path<i64>,
    Json(updates): Json<serde_json::Value>,
) -> Result<Json<Value>, AppError> {
    let _proxy_guard = if updates.get("proxy_id").is_some() || updates.get("proxy_url").is_some() {
        Some(state.proxy_svc.mutations.lock().await)
    } else {
        None
    };
    let mut updates = updates;
    // 老客户端可能随表单提交已退役的键，先剔除它们再判断本次更新的类型。
    if let Some(fields) = updates.as_object_mut() {
        for retired in ["billing_mode", "allow_1m_models", "auto_telemetry"] {
            fields.remove(retired);
        }
    }
    if let Some(selected) = updates.get("proxy_id").cloned() {
        if updates.get("proxy_url").is_some() {
            return Err(AppError::BadRequest("代理ID与地址不能同时提交".into()));
        }
        let url = if selected.is_null() {
            String::new()
        } else {
            let id = selected
                .as_str()
                .ok_or_else(|| AppError::BadRequest("代理ID格式无效".into()))?;
            let proxy = state.proxy_svc.store.get(id).await?;
            if updates
                .get("proxy_revision")
                .and_then(Value::as_str)
                .is_some_and(|revision| revision != proxy.revision)
            {
                return Err(AppError::BadRequest("所选代理已变化，请重新选择".into()));
            }
            proxy.connection.private_url
        };
        let object = updates
            .as_object_mut()
            .ok_or_else(|| AppError::BadRequest("账号更新必须是对象".into()))?;
        object.remove("proxy_id");
        object.remove("proxy_revision");
        object.insert("proxy_url".into(), json!(url));
    }
    let mut existing = state.account_svc.get_account(id).await?;
    let _tui_config = {
        use crate::service::{runtime_transport::tui_scope, tui_backend};

        if tui_scope(&existing) {
            let queue = state
                .account_svc
                .get_or_create_queue(id, existing.concurrency)
                .await;
            let lock = queue.tui_config.clone().lock_owned().await;
            existing = state.account_svc.get_account(id).await?;
            let expected = updates
                .get("request_backend_revision")
                .map(|value| {
                    value
                        .as_i64()
                        .filter(|number| *number >= 0)
                        .ok_or_else(|| AppError::BadRequest("转发方式修订必须为非负整数".into()))
                })
                .transpose()?;
            let route = state.account_svc.tui_backend(id).await?;
            let backend_only = updates.as_object().is_some_and(|fields| {
                fields.keys().all(|key| {
                    matches!(key.as_str(), "request_backend" | "request_backend_revision")
                })
            });
            if let Some(target) = updates.get("request_backend")
                && (target == tui_backend::TUI_V2
                    || route.active == tui_backend::TUI_V2
                    || !route.target.is_empty()
                    // 切回 V1 的回包丢失后，旧修订的重试应读取完成状态，避免重复申请原生维护。
                    || (backend_only && expected.is_some() && route.revision > 0
                        && target.as_str() == Some(route.active.as_str())))
            {
                let target = target
                    .as_str()
                    .ok_or_else(|| AppError::BadRequest("request_backend 必须为文本".into()))?;
                if !backend_only {
                    return Err(AppError::BadRequest("请独立保存 V2 转发方式".into()));
                }
                return Ok(Json(
                    tui_backend::change_locked(
                        &state.account_svc,
                        &existing,
                        &queue,
                        target,
                        expected,
                    )
                    .await?,
                ));
            }
            if expected.is_some_and(|revision| revision != route.revision) {
                return Err(AppError::SchedulingConflict);
            }
            Some(lock)
        } else {
            None
        }
    };
    if !existing.is_claude_code() && !existing.is_antigravity() {
        return Err(AppError::BadRequest("未知账号平台，请核对原记录".into()));
    }
    if updates.get("ignore_client_system_prompt").is_some()
        || updates.get("native_system_prompt_as_user_reminder").is_some()
        || updates.get("agy_v2_preserve_client_context").is_some()
    {
        return Err(AppError::BadRequest(
            "请使用公开的客户端系统提示词动作".into(),
        ));
    }
    if updates.get("claude_subagent_prompt").is_some() && !existing.is_claude_code() {
        return Err(AppError::BadRequest("子代理提示仅适用于 Claude 账号".into()));
    }
    if updates.get("agy_subagent_prompt").is_some() && !existing.is_antigravity() {
        return Err(AppError::BadRequest("子代理提示仅适用于 AGY 账号".into()));
    }
    if existing.is_antigravity() {
        if let Some(fields) = updates.as_object_mut()
            && let Some(value) = fields.remove("client_system_prompt_policy")
        {
            let policy: ClientSystemPromptPolicy = serde_json::from_value(value)
                .map_err(|_| AppError::BadRequest("当前账号的客户端系统提示词动作无效".into()))?;
            let extensions = matches!(policy, ClientSystemPromptPolicy::NativeWithExtensions);
            fields.insert("agy_v2_preserve_client_context".into(), json!(extensions));
            match policy {
                ClientSystemPromptPolicy::NativeWithExtensions => {
                    // 只写 V2 覆盖位，切换到 V1 时保留此前保存的两个开关。
                    fields.remove("agy_system_prompt_as_user_reminder");
                }
                ClientSystemPromptPolicy::Ignore => {
                    // 启用覆盖时留下此前保存的位置，避免从旧字段意外重写。
                    fields.remove("agy_system_prompt_as_user_reminder");
                    fields.insert("ignore_client_system_prompt".into(), json!(true));
                }
                ClientSystemPromptPolicy::Independent | ClientSystemPromptPolicy::UserReminder => {
                    fields.insert(
                        "agy_system_prompt_as_user_reminder".into(),
                        json!(matches!(policy, ClientSystemPromptPolicy::UserReminder)),
                    );
                    fields.insert("ignore_client_system_prompt".into(), json!(false));
                }
                _ => {
                    return Err(AppError::BadRequest(
                        "当前账号的客户端系统提示词动作无效".into(),
                    ));
                }
            }
        }
        let proxy_changed = updates
            .get("proxy_url")
            .is_some_and(|value| value.as_str() != Some(existing.proxy_url.as_str()));
        let capacity_changed = updates
            .get("concurrency")
            .and_then(Value::as_i64)
            .is_some_and(|value| value != i64::from(existing.concurrency));
        let credential_edit = ["access_token", "refresh_token", "expires_at"]
            .iter()
            .any(|key| updates.get(*key).is_some());
        let runtime_changed = proxy_changed || (capacity_changed && credential_edit);
        let _runtime_permit = if runtime_changed {
            config_permit(&state, &existing, false).await?
        } else {
            None
        };
        let saved = state.account_svc.update_agy_fields(id, &updates).await?;
        return Ok(Json(account_api_value(&saved)));
    }

    if [
        "agy_keep_model_identity",
        "agy_keep_git_attribution",
        "agy_keep_token_budget",
        "agy_keep_builtin_claude_skills",
    ]
    .iter()
    .any(|field| updates.get(*field).is_some())
    {
        return Err(AppError::BadRequest(
            "客户端扩展条目仅适用于 AGY 账号".into(),
        ));
    }
    let prompt_fields: &[&str] = if let Some(value) = updates.get("client_system_prompt_policy") {
        let policy = value
            .as_str()
            .and_then(TuiSystemPromptPolicy::parse)
            .ok_or_else(|| AppError::BadRequest("当前账号的客户端系统提示词动作无效".into()))?;
        let mut view = json!({});
        crate::service::tui_backend::append_view(&state.account_svc, &existing, &mut view).await?;
        existing.ignore_client_system_prompt = policy == TuiSystemPromptPolicy::Ignore;
        match view["request_backend"]
            .as_str()
            .unwrap_or(&existing.request_backend)
        {
            "native293"
                if matches!(
                    policy,
                    TuiSystemPromptPolicy::Replace
                        | TuiSystemPromptPolicy::Ignore
                        | TuiSystemPromptPolicy::UserReminder
                ) =>
            {
                if existing.ignore_client_system_prompt {
                    &["ignore_client_system_prompt"]
                } else {
                    existing.native_system_prompt_as_user_reminder =
                        policy == TuiSystemPromptPolicy::UserReminder;
                    &[
                        "ignore_client_system_prompt",
                        "native_system_prompt_as_user_reminder",
                    ]
                }
            }
            TUI_V2 => {
                if policy != TuiSystemPromptPolicy::Append
                    && view["tui_system_prompt_policy_available"] != true
                {
                    return Err(AppError::ServiceUnavailable(
                        "账号发送器尚未确认系统提示词动作能力".into(),
                    ));
                }
                if existing.ignore_client_system_prompt {
                    &["ignore_client_system_prompt"]
                } else {
                    existing.tui_system_prompt_policy = policy;
                    &["ignore_client_system_prompt", "tui_system_prompt_policy"]
                }
            }
            _ => {
                return Err(AppError::BadRequest(
                    "当前账号的客户端系统提示词动作无效".into(),
                ));
            }
        }
    } else {
        &[]
    };
    if updates.get("tui_system_prompt_policy").is_some() {
        return Err(AppError::BadRequest(
            "请使用公开的客户端系统提示词动作".into(),
        ));
    }

    if updates
        .get("platform")
        .is_some_and(|value| value.as_str() != Some(existing.platform.as_str()))
    {
        return Err(AppError::BadRequest("账号平台在创建后保持固定".into()));
    }
    if let Some(fields) = updates.as_object_mut() {
        fields.remove("platform");
    }
    if updates.get("agy_gif_frames_enabled").is_some() {
        return Err(AppError::BadRequest("GIF 抽帧仅适用于 AGY 账号".into()));
    }
    if updates.get("agy_disable_safety_filtering").is_some() {
        return Err(AppError::BadRequest("原生安全开关仅适用于 AGY 账号".into()));
    }
    if updates.get("agy_progress_prompt").is_some() {
        return Err(AppError::BadRequest("进度提示仅适用于 AGY 账号".into()));
    }
    if updates.get("agy_auto_compact_override").is_some() {
        return Err(AppError::BadRequest("自动压缩阈值仅适用于 AGY 账号".into()));
    }
    if updates.get("agy_system_prompt_as_user_reminder").is_some() {
        return Err(AppError::BadRequest(
            "提示词位置试验仅适用于 AGY 账号".into(),
        ));
    }
    if let Some(value) = updates.get("agy_system_prompt_homoglyph_enabled") {
        if !existing.is_antigravity() {
            return Err(AppError::BadRequest("同形体策略仅用于 AGY 账号".into()));
        }
        existing.agy_system_prompt_homoglyph_enabled = value
            .as_bool()
            .ok_or_else(|| AppError::BadRequest("同形体开关必须为布尔值".into()))?;
    }
    let mut prompt_fields = prompt_fields.to_vec();
    if let Some(value) = updates.get("claude_subagent_prompt") {
        existing.claude_subagent_prompt = value
            .as_str()
            .and_then(AccountPromptPlacement::parse)
            .ok_or_else(|| AppError::BadRequest("子代理提示位置无效".into()))?;
        prompt_fields.push("claude_subagent_prompt");
    }
    if let Some(version) = updates.get("tui_cli_version") {
        if !existing.is_claude_code() {
            return Err(AppError::BadRequest("V2 CLI 版本仅适用于 Claude 账号".into()));
        }
        existing.tui_cli_version = serde_json::from_value(version.clone())
            .map_err(|_| AppError::BadRequest("V2 CLI 版本须为 2.1.293 或 2.1.354".into()))?;
        prompt_fields.push("tui_cli_version");
    }
    let mut option_fields: Vec<&str> = updates
        .as_object()
        .ok_or_else(|| AppError::BadRequest("账号更新必须是对象".into()))?
        .keys()
        .map(String::as_str)
        .filter(|field| {
            !matches!(
                *field,
                "client_system_prompt_policy" | "tui_cli_version" | "claude_subagent_prompt"
            )
        })
        .chain(prompt_fields.iter().copied())
        .collect();
    if let Some(value) = updates.get("request_backend") {
        existing.request_backend = validate_request_backend(
            value
                .as_str()
                .ok_or_else(|| AppError::BadRequest("request_backend 必须为文本".into()))?,
        )?;
    }
    let subscription = subscription_update(&updates, "subscription_type")?;
    let tier = subscription_update(&updates, "rate_limit_tier")?;
    if (subscription.is_some() || tier.is_some())
        && updates.as_object().is_some_and(|fields| {
            fields
                .keys()
                .all(|key| matches!(key.as_str(), "subscription_type" | "rate_limit_tier"))
        })
    {
        // 同步套餐不能顺便写回旧 AT/RT；元数据使用独立 SQL 和刷新锁。
        state
            .account_svc
            .update_subscription_metadata(id, subscription, tier)
            .await?;
        return Ok(Json(json!(state.account_svc.get_account(id).await?)));
    }
    if let Some(value) = &subscription {
        if value != &existing.subscription_type && tier.is_none() {
            existing.rate_limit_tier = None;
            option_fields.push("rate_limit_tier");
        }
        existing.subscription_type = value.clone();
    }
    if let Some(value) = &tier {
        existing.rate_limit_tier = value.clone();
    }
    // 先校验新字段，避免状态快捷操作或其它配置先写入后才发现限额无效。
    for (key, limit) in [
        (
            "five_hour_usage_limit_percent",
            &mut existing.five_hour_usage_limit_percent,
        ),
        (
            "seven_day_usage_limit_percent",
            &mut existing.seven_day_usage_limit_percent,
        ),
    ] {
        if let Some(value) = updates.get(key) {
            let number = value
                .as_i64()
                .filter(|number| (0..=100).contains(number))
                .ok_or_else(|| AppError::BadRequest(format!("{key} 必须是 0～100 的整数")))?;
            *limit = number as i32;
        }
    }
    let runtime_update = [
        "request_backend",
        "email",
        "proxy_url",
        "auth_type",
        "access_token",
        "refresh_token",
        "status",
        "token",
        "setup_token",
        "account_uuid",
        "organization_uuid",
        "expires_at",
    ]
    .iter()
    .any(|key| updates.get(key).is_some());
    // 普通限额、优先级等仍可热改；受管凭据只能在已确认的网关归属下修改。
    let credential_update = [
        "email",
        "auth_type",
        "access_token",
        "refresh_token",
        "token",
        "setup_token",
        "account_uuid",
        "organization_uuid",
        "expires_at",
    ]
    .iter()
    .any(|key| updates.get(key).is_some());
    let _credential_activity = if credential_update {
        Some(state.account_svc.upstream_activity(existing.id).await?)
    } else {
        None
    };
    let _runtime_permit = if runtime_update {
        config_permit(&state, &existing, updates.get("request_backend").is_some()).await?
    } else {
        None
    };

    if let Some(name) = updates.get("name").and_then(|v| v.as_str()) {
        if !name.is_empty() {
            existing.name = name.to_string();
        }
    }
    if let Some(email) = updates.get("email").and_then(|v| v.as_str()) {
        if !email.is_empty() {
            existing.email = email.to_string();
        }
    }
    if let Some(auth_type) = updates.get("auth_type").and_then(|v| v.as_str()) {
        existing.auth_type = auth_type.to_string().into();
        match existing.auth_type {
            AccountAuthType::SetupToken => {
                existing.access_token.clear();
                existing.refresh_token.clear();
                existing.expires_at = None;
                existing.oauth_refreshed_at = None;
                existing.auth_error.clear();
            }
            AccountAuthType::Oauth => {
                existing.setup_token.clear();
            }
        }
    }
    if let Some(token) = updates.get("token").and_then(|v| v.as_str()) {
        existing.setup_token = token.to_string();
    }
    if let Some(setup_token) = updates.get("setup_token").and_then(|v| v.as_str()) {
        existing.setup_token = setup_token.to_string();
    }
    if let Some(access_token) = updates.get("access_token").and_then(|v| v.as_str()) {
        existing.access_token = access_token.to_string();
    }
    if let Some(refresh_token) = updates.get("refresh_token").and_then(|v| v.as_str()) {
        existing.refresh_token = refresh_token.to_string();
    }
    if updates.get("expires_at").is_some() {
        existing.expires_at = updates
            .get("expires_at")
            .and_then(|v| v.as_i64())
            .and_then(timestamp_millis_to_utc);
    }
    if let Some(proxy_url) = updates.get("proxy_url").and_then(|v| v.as_str()) {
        existing.proxy_url = proxy_url.to_string();
    }
    for (key, target, minimum) in [
        ("concurrency", &mut existing.concurrency, 1),
        ("priority", &mut existing.priority, 1),
        ("rpm_limit", &mut existing.rpm_limit, 0),
    ] {
        if let Some(value) = updates.get(key) {
            *target = value
                .as_i64()
                .and_then(|number| i32::try_from(number).ok())
                .filter(|number| *number >= minimum)
                .ok_or_else(|| {
                    AppError::BadRequest(format!("{key} 必须是 {minimum}～{} 的整数", i32::MAX))
                })?;
        }
    }
    if let Some(status) = updates.get("status").and_then(|v| v.as_str()) {
        if !status.is_empty() {
            if status == "active" {
                state.account_svc.enable_account(id).await?;
            } else if status == "disabled" {
                state
                    .account_svc
                    .disable_account(id, AccountStatus::Disabled, "手动停用", None)
                    .await?;
            } else {
                existing.status = status.to_string().into();
            }
            if status == "active" || status == "disabled" {
                if updates.get("five_hour_usage_limit_percent").is_some()
                    || updates.get("seven_day_usage_limit_percent").is_some()
                {
                    // 只写控制线，不能把状态操作前的旧凭据或状态整行写回。
                    state
                        .account_svc
                        .update_account_usage_limits(&existing)
                        .await?;
                }
                if subscription.is_some() || tier.is_some() {
                    state
                        .account_svc
                        .update_subscription_metadata(id, subscription.clone(), tier.clone())
                        .await?;
                }
                if updates.get("request_backend").is_some() {
                    state
                        .account_svc
                        .update_account_options(&existing, &["request_backend"])
                        .await?;
                }
                if !prompt_fields.is_empty() {
                    state
                        .account_svc
                        .update_account_options(&existing, &prompt_fields)
                        .await?;
                }
                existing = state.account_svc.get_account(id).await?;
                drop(_runtime_permit);
                if updates.get("request_backend").is_some()
                    && existing.request_backend == "native293"
                    && existing.status == AccountStatus::Active
                {
                    state.account_svc.request_native_wake(id);
                }
                let mut result = account_api_value(&existing);
                if !prompt_fields.is_empty() {
                    crate::service::tui_backend::append_view(
                        &state.account_svc,
                        &existing,
                        &mut result,
                    )
                    .await?;
                }
                return Ok(Json(result));
            }
        }
    }
    if updates.get("account_uuid").is_some() {
        existing.account_uuid = updates
            .get("account_uuid")
            .and_then(|v| v.as_str())
            .map(|s| s.to_string());
    }
    if updates.get("organization_uuid").is_some() {
        existing.organization_uuid = updates
            .get("organization_uuid")
            .and_then(|v| v.as_str())
            .map(|s| s.to_string());
    }
    if let Some(auto_poll_usage) = updates.get("auto_poll_usage").and_then(|v| v.as_bool()) {
        existing.auto_poll_usage = auto_poll_usage;
    }
    if let Some(allow_fast_mode) = updates.get("allow_fast_mode").and_then(|v| v.as_bool()) {
        existing.allow_fast_mode = allow_fast_mode;
    }
    if let Some(enabled) = updates
        .get("upstream_session_pool_enabled")
        .and_then(|v| v.as_bool())
    {
        existing.upstream_session_pool_enabled = enabled;
    }
    if let Some(size) = updates
        .get("upstream_session_pool_size")
        .and_then(|v| v.as_i64())
    {
        existing.upstream_session_pool_size = i32::try_from(size).unwrap_or(i32::MIN);
    }
    if let Some(ttl_minutes) = updates
        .get("upstream_session_ttl_minutes")
        .and_then(|v| v.as_i64())
    {
        existing.upstream_session_ttl_minutes = i32::try_from(ttl_minutes).unwrap_or(i32::MIN);
    }
    if let Some(policy) = updates
        .get("upstream_session_refresh_policy")
        .and_then(|v| v.as_str())
    {
        existing.upstream_session_refresh_policy = policy.to_string();
    }

    if runtime_update {
        state
            .account_svc
            .update_account_with_system_prompt(&existing, &prompt_fields)
            .await?;
    } else {
        state
            .account_svc
            .update_account_options(&existing, &option_fields)
            .await?;
    }
    existing = state.account_svc.get_account(id).await?;
    // 准备会反向读取环境及凭据，必须在配置排他门禁释放后才允许唤醒。
    drop(_runtime_permit);
    if updates.get("request_backend").is_some()
        && existing.request_backend == "native293"
        && existing.status == AccountStatus::Active
    {
        state.account_svc.request_native_wake(id);
    }
    let mut result = account_api_value(&existing);
    if !prompt_fields.is_empty() {
        crate::service::tui_backend::append_view(&state.account_svc, &existing, &mut result)
            .await?;
    }
    Ok(Json(result))
}

/// 在 cc2api 账号锁内解析满足有效期要求的 OAuth 凭据。
///
/// @param state 应用状态。
/// @param id cc2api 账号 ID。
/// @param req 最小有效期和强制刷新选项。
/// @return 同一次最终落库状态中的 AT、RT 和过期时间。
async fn resolve_oauth_credentials(
    State(state): State<AppState>,
    Path(id): Path<i64>,
    Json(req): Json<ResolveOAuthCredentialsRequest>,
) -> Result<Json<ResolveOAuthCredentialsResponse>, AppError> {
    let account = state.account_svc.get_account(id).await?;
    let queue = state
        .account_svc
        .get_or_create_queue(id, account.concurrency)
        .await;
    let _update_activity = system_update::continuation(|| {
        let snapshot = queue.runtime_gate.snapshot();
        snapshot["active"].as_u64().unwrap_or(0) > 0
            || !snapshot["lease"].is_null()
            || snapshot["holders"]
                .as_array()
                .is_some_and(|items| !items.is_empty())
    })?;
    let min_validity_seconds =
        normalize_oauth_credential_validity_seconds(req.min_validity_seconds)?;
    let snapshot = state
        .account_svc
        .resolve_oauth_credentials(id, min_validity_seconds, req.force_refresh.unwrap_or(false))
        .await?;
    Ok(Json(ResolveOAuthCredentialsResponse {
        account_id: snapshot.account_id,
        access_token: snapshot.access_token,
        refresh_token: snapshot.refresh_token,
        expires_at: snapshot.expires_at,
    }))
}

/// 后台重试携带的原运行环境，普通人工删除沿当前账号解析。
#[derive(Deserialize)]
pub(crate) struct DeletionSelector {
    pub(crate) environment_id: Option<String>,
}

async fn delete_account(
    State(state): State<AppState>,
    Path(id): Path<i64>,
    Query(selector): Query<DeletionSelector>,
) -> Result<Json<serde_json::Value>, AppError> {
    let account = match state.account_svc.get_account(id).await {
        Ok(account) => account,
        // 网关提交成功后可能丢失节点响应，重复删除继续核对原 AGY 归属。
        Err(AppError::NotFound) if runtime_bridge::finish_agy_deletion(id).await? => {
            return Ok(Json(serde_json::json!({"status": "deleted"})));
        }
        Err(error) => return Err(error),
    };
    if selector.environment_id.is_some() && !account.is_antigravity() {
        return Err(AppError::BadRequest("删除重试的账号平台已变化".into()));
    }
    let _runtime_permit = runtime_bridge::account_config_permit(
        &state.account_svc,
        &account,
        false,
        account.is_antigravity().then_some(&selector),
    )
    .await?;
    state.account_svc.delete_account(id).await?;
    if account.is_antigravity() {
        runtime_bridge::finish_agy_deletion(id).await?;
    }
    Ok(Json(serde_json::json!({"status": "deleted"})))
}

/// 返回受信任交接能力，不接触账号令牌。
/// @param headers 管理及服务证明。@return 当前协议版本。
async fn credential_capabilities(headers: HeaderMap) -> Result<Json<Value>, AppError> {
    require_v3_credential_service(&headers)?;
    Ok(Json(json!({"credential_ownership_protocol":1})))
}

/// 查询原账号凭据归属，不触发刷新。
/// @param state 服务。@param id 原账号。@param headers 服务证明。@return 脱敏归属。
async fn credential_ownership(
    State(state): State<AppState>,
    Path(id): Path<i64>,
    headers: HeaderMap,
) -> Result<Json<Value>, AppError> {
    require_v3_credential_service(&headers)?;
    Ok(Json(
        json!({"protocol":1,"ownership":state.account_svc.credential_ownership(id).await?}),
    ))
}

/// 推进同代交接或查询回执；完整凭据只返回内部受信任调用方。
/// @param state 服务。@param id 原账号。@param headers 服务证明。@param input 操作。
/// @return 同操作回执与允许的凭据快照。
async fn credential_handoff(
    State(state): State<AppState>,
    Path(id): Path<i64>,
    headers: HeaderMap,
    Json(input): Json<CredentialOwnershipInput>,
) -> Result<Json<Value>, AppError> {
    require_v3_credential_service(&headers)?;
    Ok(Json(
        state.account_svc.credential_handoff(id, &input).await?,
    ))
}

/// 受控「解锁并重试刷新」管理接口；v3 协同部署下必须经编排器携带内部服务令牌调用，防止双端归属分裂。
///
/// @param state 服务状态。
/// @param id 目标网关账号 ID。
/// @param headers 请求头（v3 协同模式校验 `x-v3-service-token`）。
/// @param input 可选的期望代次与恢复租约（空体等价于默认空对象）。
/// @return 无凭据秘密的结构化恢复结果。
async fn recover_oauth_refresh(
    State(state): State<AppState>,
    Path(id): Path<i64>,
    headers: HeaderMap,
    input: Option<Json<OAuthRefreshRecoverRequest>>,
) -> Result<Json<Value>, AppError> {
    if std::env::var("V3_RUNTIME_URL").is_ok_and(|value| !value.is_empty()) {
        require_v3_credential_service(&headers)?;
    }
    let body = input.map(|Json(value)| value).unwrap_or_default();
    Ok(Json(
        state
            .account_svc
            .recover_oauth_refresh(id, &body)
            .await?,
    ))
}

async fn test_account(
    State(state): State<AppState>,
    Path(id): Path<i64>,
) -> Result<Json<serde_json::Value>, AppError> {
    if !state
        .account_svc
        .work_controls
        .snapshot(id)
        .await?
        .work_enabled
    {
        return Err(AppError::BadRequest("账号已整体停用".into()));
    }
    let _credential_activity = state.account_svc.upstream_activity(id).await?;
    let account = state.account_svc.get_account(id).await?;
    if account.is_antigravity() {
        let usage = state
            .account_svc
            .refresh_usage_with_agy_capabilities(id)
            .await?;
        return Ok(Json(json!({"status":"ok","usage":usage})));
    }
    if account.request_backend == TUI_V2 {
        let usage = state.account_svc.refresh_usage(id).await?;
        return Ok(Json(json!({"status":"ok","usage":usage})));
    }
    let token = match state.account_svc.resolve_upstream_token(id).await {
        Ok(token) => token,
        Err(e) => {
            return Ok(Json(
                serde_json::json!({"status": "error", "message": e.to_string()}),
            ));
        }
    };
    match state.token_tester.test_token(&token, &account).await {
        Ok(()) => Ok(Json(serde_json::json!({"status": "ok"}))),
        Err(e) => Ok(Json(
            serde_json::json!({"status": "error", "message": e.to_string()}),
        )),
    }
}

#[derive(Deserialize)]
struct ReanchorUsageWindowRequest {
    window: String,
}

/// 读取单个 CC 账号的网关请求窗口统计；数据库异常时记录日志并返回空值而不阻断管理页。
/// @param state 网关应用状态。
/// @param account 目标 CC 账号。
/// @return 序列化后的 `RequestUsage` 或 `Value::Null`。
async fn cc_account_request_usage(state: &AppState, account: &Account) -> Value {
    match state
        .gateway_svc
        .request_usage(std::slice::from_ref(account))
        .await
    {
        Ok(stats) => stats
            .get(&account.id)
            .and_then(|item| serde_json::to_value(item).ok())
            .unwrap_or(Value::Null),
        Err(error) => {
            warn!("账号用量统计读取失败: {}", error);
            Value::Null
        }
    }
}

/// 手动为账号的指定有效官方额度周期写入重新起算锚点（不删账本，不推进上次刷新时间）。
/// @param state 网关应用状态。
/// @param id 账号 ID。
/// @param req 目标规范窗口标识。
/// @return 更新后的 `usage_data` JSON。
async fn reanchor_usage_window(
    State(state): State<AppState>,
    Path(id): Path<i64>,
    Json(req): Json<ReanchorUsageWindowRequest>,
) -> Result<Json<Value>, AppError> {
    let usage = state
        .account_svc
        .reanchor_usage_window(id, &req.window)
        .await?;
    Ok(Json(json!({ "status": "ok", "usage": usage })))
}

async fn refresh_usage(
    State(state): State<AppState>,
    Path(id): Path<i64>,
) -> Result<Json<serde_json::Value>, AppError> {
    match state.account_svc.refresh_usage(id).await {
        Ok(usage) => Ok(Json(serde_json::json!({"status": "ok", "usage": usage}))),
        Err(e) => {
            let message = match &e {
                AppError::TooManyRequests(_) => "用量查询接口超限，请一分钟后再试".to_string(),
                _ => e.to_string(),
            };
            Ok(Json(
                serde_json::json!({"status": "error", "message": message}),
            ))
        }
    }
}

// --- Token Handlers ---

async fn list_tokens(
    State(state): State<AppState>,
    Query(query): Query<PageQuery>,
) -> Result<Json<serde_json::Value>, AppError> {
    let page = query.page.unwrap_or(1).max(1);
    let page_size = query.page_size.unwrap_or(20).clamp(1, 100);
    let total = state.token_store.count().await?;
    let tokens = state.token_store.list_paged(page, page_size).await?;
    let total_pages = (total + page_size - 1) / page_size;
    Ok(Json(serde_json::json!({
        "data": tokens,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    })))
}

#[derive(Deserialize)]
struct CreateTokenRequest {
    name: Option<String>,
    allowed_accounts: Option<String>,
    blocked_accounts: Option<String>,
}

async fn create_token(
    State(state): State<AppState>,
    Json(req): Json<CreateTokenRequest>,
) -> Result<(StatusCode, Json<ApiToken>), AppError> {
    let mut token = ApiToken {
        id: 0,
        name: req.name.unwrap_or_default(),
        token: api_token::generate_token(),
        allowed_accounts: req.allowed_accounts.unwrap_or_default(),
        blocked_accounts: req.blocked_accounts.unwrap_or_default(),
        status: api_token::ApiTokenStatus::Active,
        created_at: chrono::Utc::now(),
        updated_at: chrono::Utc::now(),
    };
    state.token_store.create(&mut token).await?;
    Ok((StatusCode::CREATED, Json(token)))
}

async fn update_token(
    State(state): State<AppState>,
    Path(id): Path<i64>,
    Json(updates): Json<serde_json::Value>,
) -> Result<Json<ApiToken>, AppError> {
    let mut existing = state.token_store.get_by_id(id).await?;

    if let Some(name) = updates.get("name").and_then(|v| v.as_str()) {
        existing.name = name.to_string();
    }
    if let Some(allowed) = updates.get("allowed_accounts").and_then(|v| v.as_str()) {
        existing.allowed_accounts = allowed.to_string();
    }
    if let Some(blocked) = updates.get("blocked_accounts").and_then(|v| v.as_str()) {
        existing.blocked_accounts = blocked.to_string();
    }
    if let Some(status) = updates.get("status").and_then(|v| v.as_str()) {
        if !status.is_empty() {
            existing.status = status.to_string().into();
        }
    }

    state.token_store.update(&existing).await?;
    Ok(Json(existing))
}

async fn delete_token_handler(
    State(state): State<AppState>,
    Path(id): Path<i64>,
) -> Result<Json<serde_json::Value>, AppError> {
    state.token_store.delete(id).await?;
    Ok(Json(serde_json::json!({"status": "deleted"})))
}

// --- Dashboard ---

async fn get_dashboard(State(state): State<AppState>) -> Result<Json<serde_json::Value>, AppError> {
    let accounts = state.account_svc.list_accounts().await?;
    let token_count = state.token_store.count().await.unwrap_or(0);

    let mut active = 0;
    let mut err_count = 0;
    let mut disabled = 0;
    for a in &accounts {
        match a.status {
            AccountStatus::Active => active += 1,
            AccountStatus::Error => err_count += 1,
            AccountStatus::Disabled => disabled += 1,
        }
    }

    Ok(Json(serde_json::json!({
        "accounts": {
            "total": accounts.len(),
            "active": active,
            "error": err_count,
            "disabled": disabled,
        },
        "tokens": token_count,
    })))
}

// --- OAuth Flow Handlers ---

/// 从目录解析授权线路，私有认证仅传入服务器内存会话。
/// @param state 管理服务。@param req 原授权请求。@return 完整私有授权配置。
async fn resolve_oauth_proxy(
    state: &AppState,
    mut req: GenerateAuthUrlRequest,
) -> Result<GenerateAuthUrlRequest, AppError> {
    if let Some(id) = req.proxy_id.as_deref() {
        if req.proxy_url.is_some() {
            return Err(AppError::BadRequest("代理ID与地址不能同时提交".into()));
        }
        let proxy = state.proxy_svc.store.get(id).await?;
        if req
            .proxy_revision
            .as_deref()
            .is_some_and(|revision| revision != proxy.revision)
        {
            return Err(AppError::BadRequest("所选代理已变化，请重新选择".into()));
        }
        req.proxy_url = Some(proxy.connection.private_url);
    }
    Ok(req)
}

/// HTTP 请求取消时按原操作补偿，覆盖预占后等待目录锁和原生启动的窗口。
struct AgyAuthorizationReservation {
    accounts: Arc<AccountService>,
    id: i64,
    operation: String,
    generation: i64,
    armed: bool,
    start_attempted: bool,
}

impl Drop for AgyAuthorizationReservation {
    fn drop(&mut self) {
        if self.armed {
            let accounts = Arc::clone(&self.accounts);
            let id = self.id;
            let operation = std::mem::take(&mut self.operation);
            let generation = self.generation;
            let start_attempted = self.start_attempted;
            tokio::spawn(async move {
                let _ = accounts
                    .abort_agy_reauth(id, &operation, generation, start_attempted)
                    .await;
            });
        }
    }
}

async fn resolve_agy_auth_proxy(
    state: &AppState,
    req: GenerateAuthUrlRequest,
) -> Result<GenerateAuthUrlRequest, AppError> {
    let mut req = resolve_oauth_proxy(state, req).await?;
    if req.platform.as_deref() != Some("antigravity") {
        return Ok(req);
    }
    if let Some(proxy) = req.proxy_url.as_mut().filter(|value| !value.is_empty()) {
        *proxy = ProxyConnection::parse(proxy)?.private_url;
    }
    if let Some(id) = req.account_id {
        let account = state.account_svc.get_account(id).await?;
        if !account.is_antigravity() {
            return Err(AppError::BadRequest("该账号属于其他平台".into()));
        }
        if !req.replace_proxy {
            if req
                .proxy_url
                .as_ref()
                .is_some_and(|proxy| proxy != &account.proxy_url)
            {
                return Err(AppError::BadRequest(
                    "账号代理已变化，请重新读取后授权".into(),
                ));
            }
            req.proxy_url = Some(account.proxy_url);
        }
    }
    Ok(req)
}

async fn oauth_generate_auth_url(
    State(state): State<AppState>,
    Json(req): Json<crate::service::oauth_flow::GenerateAuthUrlRequest>,
) -> Result<Json<crate::service::oauth_flow::GenerateAuthUrlResponse>, AppError> {
    let agy = req.platform.as_deref() == Some("antigravity");
    let explicit_line = (req.proxy_id.is_some() && req.proxy_revision.is_some())
        || req.proxy_url.as_deref() == Some("");
    if req.replace_proxy && (!agy || req.account_id.is_none() || !explicit_line) {
        return Err(AppError::BadRequest(
            "请为原 AGY 账号明确选择授权线路".into(),
        ));
    }
    if !agy && req.account_id.is_some() {
        return Err(AppError::BadRequest("此目标参数仅适用于 AGY 授权".into()));
    }
    if let Some(preset) = req.kernel_preset.as_deref()
        && (!agy || req.account_id.is_some() || preset != "1.6.1-v2")
    {
        return Err(AppError::BadRequest(
            "初始请求内核预设仅支持新建 AGY 账号的 1.6.1-v2".into(),
        ));
    }
    let mut reservation = if let Some(id) = req.account_id {
        // 等待原刷新期间开放目录操作。开始原生授权前在目录锁内重读线路及修订。
        resolve_agy_auth_proxy(&state, req.clone()).await?;
        let operation = Uuid::new_v4().simple().to_string();
        let generation = state.account_svc.begin_agy_reauth(id, &operation).await?;
        Some(AgyAuthorizationReservation {
            accounts: Arc::clone(&state.account_svc),
            id,
            operation,
            generation,
            armed: true,
            start_attempted: false,
        })
    } else {
        None
    };
    let _guard = state.proxy_svc.mutations.lock().await;
    let result = async {
        let _update = system_update::admission()?;
        let req = resolve_agy_auth_proxy(&state, req).await?;
        if let Some(value) = &mut reservation {
            value.start_attempted = true;
        }
        let response = state
            .oauth_flow_svc
            .generate_platform_auth_url(
                &req,
                reservation
                    .as_ref()
                    .map(|value| (value.operation.as_str(), value.generation)),
            )
            .await?;
        if let Some(value) = &reservation {
            state
                .account_svc
                .confirm_agy_authorization(value.id, &value.operation, value.generation)
                .await?;
        }
        Ok::<_, AppError>(response)
    }
    .await;
    if let Some(value) = &mut reservation {
        if result.is_err() {
            let compensated = state
                .account_svc
                .abort_agy_reauth(
                    value.id,
                    &value.operation,
                    value.generation,
                    value.start_attempted,
                )
                .await;
            value.armed = false;
            compensated?;
        }
        value.armed = false;
    }
    Ok(Json(result?))
}

async fn oauth_generate_setup_token_url(
    State(state): State<AppState>,
    Json(req): Json<crate::service::oauth_flow::GenerateAuthUrlRequest>,
) -> Result<Json<crate::service::oauth_flow::GenerateAuthUrlResponse>, AppError> {
    let _guard = state.proxy_svc.mutations.lock().await;
    let req = resolve_oauth_proxy(&state, req).await?;
    if req.platform.as_deref().unwrap_or("claude_code") != "claude_code"
        || req.account_id.is_some()
        || req.replace_proxy
        || req.kernel_preset.is_some()
    {
        return Err(AppError::BadRequest(
            "Setup Token 仅适用于 Claude Code".into(),
        ));
    }
    Ok(Json(state.oauth_flow_svc.generate_setup_token_url(&req)))
}

async fn oauth_exchange_code(
    State(state): State<AppState>,
    Json(req): Json<crate::service::oauth_flow::ExchangeCodeRequest>,
) -> Result<Json<crate::service::oauth_flow::ExchangeCodeResponse>, AppError> {
    let _guard = state.proxy_svc.mutations.lock().await;
    let target = state.oauth_flow_svc.native_target(&req.session_id);
    let resp = state.oauth_flow_svc.exchange_code(&req).await?;
    if let Some((id, proxy_url)) = target {
        let expiry = chrono::DateTime::from_timestamp(resp.expires_at, 0)
            .ok_or_else(|| AppError::ServiceUnavailable("AGY 授权有效期无效".into()))?;
        state.account_svc.finish_agy_operation(id, &req.session_id, &json!({
            "email_address":resp.email_address,"capabilities":resp.capabilities,"proxy_url":proxy_url,"document":{
            "unified":resp.oauth_unified == Some(true),"token":{"access_token":resp.access_token,
            "refresh_token":resp.refresh_token,"expiry":expiry.to_rfc3339()}}})).await?;
    }
    Ok(Json(resp))
}

/// 授权取消的冻结平台。
#[derive(Deserialize)]
struct OAuthCancelQuery {
    platform: Option<String>,
}

/// 关闭原授权会话及其原生进程。@param state 服务。@param session_id 原会话。@return 终态。
async fn oauth_cancel_session(
    State(state): State<AppState>,
    Path(session_id): Path<String>,
    Query(query): Query<OAuthCancelQuery>,
) -> Result<Json<Value>, AppError> {
    let phase = if query.platform.as_deref() == Some("antigravity") {
        state
            .oauth_flow_svc
            .cancel_native_session(&session_id)
            .await?
    } else {
        state.oauth_flow_svc.cancel_session(&session_id).await?
    };
    state
        .account_svc
        .cancel_agy_operation(&session_id, &phase)
        .await?;
    Ok(Json(json!({"phase":phase})))
}

/// 读取 AGY 管理操作。@param state 服务。@param id 账号。@return 脱敏状态。
async fn agy_credential_status(
    State(state): State<AppState>,
    Path(id): Path<i64>,
) -> Result<Json<Value>, AppError> {
    Ok(Json(state.account_svc.agy_state(id).await?))
}

/// 恢复原操作已产生的结果。@param state 服务。@param id 账号。@return 脱敏终态。
async fn agy_credential_recover(
    State(state): State<AppState>,
    Path(id): Path<i64>,
) -> Result<Json<Value>, AppError> {
    let _guard = state.proxy_svc.mutations.lock().await;
    Ok(Json(state.account_svc.recover_agy_operation(id).await?))
}

async fn oauth_exchange_setup_token_code(
    State(state): State<AppState>,
    Json(req): Json<crate::service::oauth_flow::ExchangeCodeRequest>,
) -> Result<Json<crate::service::oauth_flow::ExchangeCodeResponse>, AppError> {
    let _guard = state.proxy_svc.mutations.lock().await;
    let resp = state.oauth_flow_svc.exchange_setup_token_code(&req).await?;
    Ok(Json(resp))
}

// --- 内嵌前端静态资源 ---

#[derive(Embed)]
#[folder = "../../apps/web/dist"]
struct Assets;

/// SPA 页面：返回 index.html
async fn spa_handler() -> impl IntoResponse {
    match Assets::get("index.html") {
        Some(index) => Response::builder()
            .header("content-type", "text/html")
            .body(axum::body::Body::from(index.data.to_vec()))
            .unwrap(),
        None => Response::builder()
            .status(StatusCode::NOT_FOUND)
            .body(axum::body::Body::from("frontend not built"))
            .unwrap(),
    }
}

/// 前端静态资源：/assets/*
async fn asset_handler(req: Request) -> impl IntoResponse {
    let path = req.uri().path().trim_start_matches('/');
    if let Some(file) = Assets::get(path) {
        let mime = mime_from_path(path);
        return Response::builder()
            .header("content-type", mime)
            .body(axum::body::Body::from(file.data.to_vec()))
            .unwrap();
    }
    Response::builder()
        .status(StatusCode::NOT_FOUND)
        .body(axum::body::Body::from("not found"))
        .unwrap()
}

fn mime_from_path(path: &str) -> &'static str {
    match path.rsplit('.').next() {
        Some("html") => "text/html",
        Some("css") => "text/css",
        Some("js") => "application/javascript",
        Some("json") => "application/json",
        Some("png") => "image/png",
        Some("jpg" | "jpeg") => "image/jpeg",
        Some("svg") => "image/svg+xml",
        Some("ico") => "image/x-icon",
        Some("woff") => "font/woff",
        Some("woff2") => "font/woff2",
        Some("ttf") => "font/ttf",
        _ => "application/octet-stream",
    }
}

fn timestamp_millis_to_utc(ts: i64) -> Option<chrono::DateTime<chrono::Utc>> {
    chrono::Utc.timestamp_millis_opt(ts).single()
}

/// 获取单账号只读调度快照，不续期或触发上游调用。
/// @param state 已通过管理员认证的状态。
/// @param id 正式账号 ID。
/// @return 真实状态、最近事件与完整性信息。
async fn account_scheduling(
    State(state): State<AppState>,
    Path(id): Path<i64>,
) -> Result<Json<serde_json::Value>, AppError> {
    let account = state.account_svc.get_account(id).await?;
    let scheduler = state
        .account_svc
        .scheduler()
        .ok_or_else(|| AppError::ServiceUnavailable("当前部署未启用 v3 调度".into()))?;
    let score = state.account_svc.get_account_capacity_info(&account).await;
    let counts = scheduler.store.counts(&[id], now_ms()).await?;
    let summary = state
        .account_svc
        .v3_summary(&account, &score, counts.get(&id).copied().unwrap_or(0))
        .await?;
    let mut value = json!({"summary":summary,"snapshot":scheduler.snapshot(id)});
    if account.is_antigravity() {
        let usage = agy_account_group_usage(&state, std::slice::from_ref(&account)).await;
        value["agy_group_request_usage"] = json!(usage.get(&id));
    } else if account.is_claude_code() {
        value["request_usage"] = cc_account_request_usage(&state, &account).await;
    }
    Ok(Json(value))
}

/// 会话查询仅接受有界分页、活跃状态和十六进制匿名摘要前缀。
#[derive(Deserialize)]
struct SchedulingSessionQuery {
    page: Option<i64>,
    page_size: Option<i64>,
    state: Option<String>,
    prefix: Option<String>,
}

/// 分页读取网关绑定及阶段数，不返回原会话 ID 或凭据。
/// @param state 管理员状态。
/// @param id 正式账号 ID。
/// @param query 已解码查询参数。
/// @return 绑定列表、总数与观测时间。
async fn account_scheduling_sessions(
    State(state): State<AppState>,
    Path(id): Path<i64>,
    Query(query): Query<SchedulingSessionQuery>,
) -> Result<Json<serde_json::Value>, AppError> {
    state.account_svc.get_account(id).await?;
    let scheduler = state
        .account_svc
        .scheduler()
        .ok_or_else(|| AppError::ServiceUnavailable("当前部署未启用 v3 调度".into()))?;
    let page = query.page.unwrap_or(1);
    let page_size = query.page_size.unwrap_or(20);
    let prefix = query.prefix.unwrap_or_default().to_ascii_lowercase();
    if page < 1
        || !(1..=100).contains(&page_size)
        || prefix.len() > 64
        || !prefix.bytes().all(|c| c.is_ascii_hexdigit())
    {
        return Err(AppError::BadRequest("会话分页或摘要筛选不合法".into()));
    }
    let active = match query.state.as_deref().unwrap_or("all") {
        "all" => None,
        "active" => Some(true),
        "idle" => Some(false),
        _ => return Err(AppError::BadRequest("会话状态筛选不合法".into())),
    };
    let now = now_ms();
    let snapshot = scheduler.snapshot(id);
    let active_keys = scheduler.active_keys(id);
    let (bindings, total) = scheduler
        .store
        .sessions(id, now, page, page_size, &prefix, &active_keys, active)
        .await?;
    let items=bindings.into_iter().map(|b| {
        let requests=snapshot.requests.iter().filter(|r|r.bound && r.session_key.as_deref()==Some(b.session_key.as_str()));
        serde_json::json!({"session_key":b.session_key,"account_id":b.account_id,"created_at_ms":b.created_at_ms,"last_seen_at_ms":b.last_seen_at_ms,"expires_at_ms":b.expires_at_ms,"phases":PhaseCounts::of(requests)})
    }).collect::<Vec<_>>();
    Ok(Json(
        serde_json::json!({"items":items,"total":total,"page":page,"page_size":page_size,"observed_at_ms":now}),
    ))
}

// --- Settings Handlers ---

/// 获取所有设置项。
async fn get_settings(State(state): State<AppState>) -> Result<Json<serde_json::Value>, AppError> {
    let mut settings = state.settings_store.get_all().await?;
    settings
        .entry("session_policy_block_enabled".into())
        .or_insert_with(|| DEFAULT_SESSION_POLICY_BLOCK_ENABLED.into());
    settings
        .entry("session_policy_block_duration_minutes".into())
        .or_insert_with(|| DEFAULT_SESSION_POLICY_BLOCK_DURATION_MINUTES.into());
    for (key, value) in V3_SCHEDULING_DEFAULTS {
        settings
            .entry((*key).to_string())
            .or_insert_with(|| (*value).to_string());
    }
    for key in RETIRED_SETTINGS
        .iter()
        .chain(OBSOLETE_SCHEDULING_KEYS)
    {
        settings.remove(*key);
    }
    settings
        .entry("allow_system_role_models".into())
        .or_insert_with(|| {
            crate::store::settings_store::DEFAULT_ALLOW_SYSTEM_ROLE_MODELS.to_string()
        });
    settings
        .entry("allowed_claude_code_versions".into())
        .or_insert_with(|| DEFAULT_ALLOWED_CLAUDE_CODE_VERSIONS.to_string());
    settings
        .entry("blocked_claude_code_versions".into())
        .or_insert_with(|| DEFAULT_BLOCKED_CLAUDE_CODE_VERSIONS.to_string());
    settings
        .entry("claude_code_version_profile".into())
        .or_insert_with(|| DEFAULT_CLAUDE_CODE_VERSION_PROFILE_SETTING.to_string());
    settings
        .entry("claude_code_profile_selection_mode".into())
        .or_insert_with(|| DEFAULT_CLAUDE_CODE_PROFILE_SELECTION_MODE_SETTING.to_string());
    settings.insert(
        "claude_code_version_profiles".into(),
        serde_json::to_string(&claude_code_version_profile_options())
            .unwrap_or_else(|_| "[]".into()),
    );
    settings
        .entry("allowed_user_agents".into())
        .or_insert_with(|| DEFAULT_ALLOWED_USER_AGENTS.to_string());
    settings
        .entry(BLOCKED_CLIENT_TOOLS_KEY.into())
        .or_insert_with(|| DEFAULT_BLOCKED_CLIENT_TOOLS.to_string());
    for key in [
        CACHE_CONTROL_TTL_REWRITE_KEY,
        SUBAGENT_CACHE_CONTROL_TTL_REWRITE_KEY,
    ] {
        settings
            .entry(key.into())
            .or_insert_with(|| DEFAULT_CACHE_CONTROL_TTL_REWRITE.into());
    }
    let message_cache = settings
        .entry("message_cache_control_rewrite".into())
        .or_insert_with(|| DEFAULT_MESSAGE_CACHE_CONTROL_REWRITE.to_string());
    *message_cache = MessageCacheControlRewrite::parse_setting(message_cache)
        .unwrap_or(MessageCacheControlRewrite::Off)
        .as_str()
        .into();
    settings
        .entry("fable_sticky_quota_fallback_enabled".into())
        .or_insert_with(|| DEFAULT_FABLE_STICKY_QUOTA_FALLBACK_ENABLED.to_string());
    settings
        .entry("fable_weekly_usage_limit_percent".into())
        .or_insert_with(|| DEFAULT_FABLE_WEEKLY_USAGE_LIMIT_PERCENT.to_string());
    settings
        .entry("proxy_client_pool_enabled".into())
        .or_insert_with(|| DEFAULT_PROXY_CLIENT_POOL_ENABLED.to_string());
    settings
        .entry("intercept_warmup_title_enabled".into())
        .or_insert_with(|| DEFAULT_INTERCEPT_WARMUP_TITLE_ENABLED.to_string());
    settings
        .entry("intercept_warmup_suggestion_enabled".into())
        .or_insert_with(|| DEFAULT_INTERCEPT_WARMUP_SUGGESTION_ENABLED.to_string());
    settings
        .entry("intercept_warmup_away_summary_enabled".into())
        .or_insert_with(|| DEFAULT_INTERCEPT_WARMUP_AWAY_SUMMARY_ENABLED.to_string());
    settings
        .entry("intercept_warmup_haiku_probe_enabled".into())
        .or_insert_with(|| DEFAULT_INTERCEPT_WARMUP_HAIKU_PROBE_ENABLED.to_string());
    settings
        .entry("intercept_auto_mode_classifier_stage1_mode".into())
        .or_insert_with(|| DEFAULT_INTERCEPT_AUTO_MODE_CLASSIFIER_STAGE1_MODE.to_string());
    settings
        .entry("intercept_auto_mode_classifier_stage2_mode".into())
        .or_insert_with(|| DEFAULT_INTERCEPT_AUTO_MODE_CLASSIFIER_STAGE2_MODE.to_string());
    settings
        .entry("intercept_auto_mode_safeguard_mode".into())
        .or_insert_with(|| DEFAULT_INTERCEPT_AUTO_MODE_SAFEGUARD_MODE.to_string());
    settings
        .entry("intercept_cli_bg_status_classifier_mode".into())
        .or_insert_with(|| DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODE.to_string());
    settings
        .entry("intercept_cli_bg_status_classifier_models".into())
        .or_insert_with(|| DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODELS.to_string());
    settings
        .entry("rewrite_disabled_thinking_enabled".into())
        .or_insert_with(|| DEFAULT_REWRITE_DISABLED_THINKING_ENABLED.to_string());
    settings
        .entry("rewrite_disabled_thinking_models".into())
        .or_insert_with(|| DEFAULT_REWRITE_DISABLED_THINKING_MODELS.to_string());
    settings
        .entry("intercept_assistant_prefill_enabled".into())
        .or_insert_with(|| DEFAULT_INTERCEPT_ASSISTANT_PREFILL_ENABLED.to_string());
    settings
        .entry("intercept_assistant_prefill_models".into())
        .or_insert_with(|| DEFAULT_INTERCEPT_ASSISTANT_PREFILL_MODELS.to_string());
    let request_diagnostics = state.gateway_svc.request_diagnostics_config().await;
    settings.insert(
        "request_diagnostics_log_mode".into(),
        request_diagnostics.mode.as_str().into(),
    );
    settings.insert(
        "request_diagnostics_rejected_body".into(),
        if request_diagnostics.full_rejected_ingress {
            "full"
        } else {
            "preview"
        }
        .into(),
    );
    settings
        .entry("stream_keepalive_enabled".into())
        .or_insert_with(|| DEFAULT_STREAM_KEEPALIVE_ENABLED.to_string());
    settings
        .entry("stream_keepalive_interval_secs".into())
        .or_insert_with(|| DEFAULT_STREAM_KEEPALIVE_INTERVAL_SECS.to_string());
    settings
        .entry("stream_upstream_idle_timeout_secs".into())
        .or_insert_with(|| DEFAULT_STREAM_UPSTREAM_IDLE_TIMEOUT_SECS.to_string());
    settings.insert(
        "native_idle_timeout_secs".into(),
        state.gateway_svc.native_idle_timeout().to_string(),
    );
    settings.insert(
        TUI_V2_PRESSURE_RECLAIM_SETTING.into(),
        state.gateway_svc.tui_pressure_reclaim_secs().await.to_string(),
    );
    Ok(Json(serde_json::json!(settings)))
}

/// 构造前端可选 Claude Code 版本画像列表。
///
/// @return 可序列化的版本画像摘要列表。
fn claude_code_version_profile_options() -> Vec<serde_json::Value> {
    all_profiles()
        .iter()
        .map(|profile| {
            serde_json::json!({
                "key": profile.key,
                "version": profile.identity.version,
                "version_base": profile.identity.version_base,
                "build_time": profile.identity.build_time,
                "allowed_claude_code_versions": profile.access_policy.allowed_claude_code_versions,
                "growthbook_user_agent": profile.telemetry.growthbook_user_agent,
                "telemetry_shape": profile.telemetry.shape.as_str(),
            })
        })
        .collect()
}

/// 批量更新设置项。
async fn update_settings(
    State(state): State<AppState>,
    Json(mut body): Json<std::collections::HashMap<String, String>>,
) -> Result<Json<serde_json::Value>, AppError> {
    for key in RETIRED_SETTINGS
        .iter()
        .chain(OBSOLETE_SCHEDULING_KEYS)
    {
        body.remove(*key);
    }
    let _v3_settings_guard = if body.keys().any(|key| key.starts_with("v3_")) {
        Some(state.account_svc.lock_v3_settings().await)
    } else {
        None
    };
    if body
        .keys()
        .any(|key| key.starts_with("session_policy_block_"))
    {
        let mut merged = state.settings_store.get_all().await?;
        merged.extend(body.clone());
        SessionPolicyBlockConfig::parse(&merged)?;
    }
    // 峰值预热开关:仅允许 "true" / "false"
    if let Some(val) = body.get("peak_prime_enabled") {
        if val != "true" && val != "false" {
            return Err(AppError::BadRequest(
                "'peak_prime_enabled' 必须是 true 或 false".into(),
            ));
        }
    }
    // 峰值预热小时列表:逗号分隔,每段必须是 0-23 整数;允许空串(等价于禁用)
    if let Some(val) = body.get("peak_prime_hours") {
        for seg in val.split(',').map(|s| s.trim()).filter(|s| !s.is_empty()) {
            match seg.parse::<u32>() {
                Ok(h) if h < 24 => {}
                _ => {
                    return Err(AppError::BadRequest(format!(
                        "'peak_prime_hours' 包含非法小时: {}",
                        seg
                    )));
                }
            }
        }
    }
    // 峰值预热模型:非空字符串,具体模型名由 Anthropic 侧校验
    if let Some(val) = body.get("peak_prime_model") {
        if val.trim().is_empty() {
            return Err(AppError::BadRequest("'peak_prime_model' 不能为空".into()));
        }
    }
    // 允许 messages[].role=system 的模型列表:逗号分隔,允许为空;非空项必须是模型 ID 安全集。
    if let Some(val) = body.get("allow_system_role_models") {
        validate_model_id_list("allow_system_role_models", val)?;
    }
    if let Some(val) = body.get("claude_code_profile_selection_mode") {
        ClaudeCodeProfileSelectionMode::parse(val)?;
    }
    let selected_profile = if let Some(val) = body.get("claude_code_version_profile") {
        Some(profile_for_key(val)?)
    } else {
        None
    };
    if let Some(val) = body.get("allowed_claude_code_versions") {
        validate_claude_code_versions(val)?;
    }
    if let Some(val) = body.get("blocked_claude_code_versions") {
        validate_blocked_claude_code_versions(val)?;
    }
    if let Some(val) = body.get("allowed_user_agents") {
        validate_user_agent_patterns(val)?;
    }
    let ttl_keys = [
        CACHE_CONTROL_TTL_REWRITE_KEY,
        SUBAGENT_CACHE_CONTROL_TTL_REWRITE_KEY,
    ];
    for key in ttl_keys {
        if let Some(value) = body.get_mut(key) {
            *value = CacheControlTtlRewrite::parse_setting(key, value)?
                .as_str()
                .into();
        }
    }
    if let Some(val) = body.get("request_diagnostics_log_mode") {
        if RequestLogMode::parse(val).is_none() {
            return Err(AppError::BadRequest(
                "request_diagnostics_log_mode 必须是 info 或 debug".into(),
            ));
        }
    }
    if let Some(value) = body.get("request_diagnostics_rejected_body")
        && !matches!(value.as_str(), "preview" | "full")
    {
        return Err(AppError::BadRequest(
            "本地拒绝入站正文必须选择限长预览或完整正文".into(),
        ));
    }
    if let Some(val) = body.get("message_cache_control_rewrite") {
        MessageCacheControlRewrite::parse_setting(val)?;
    }
    if let Some(val) = body.get("proxy_client_pool_enabled") {
        if val != "true" && val != "false" {
            return Err(AppError::BadRequest(
                "'proxy_client_pool_enabled' 必须是 true 或 false".into(),
            ));
        }
    }
    if let Some(val) = body.get("fable_weekly_usage_limit_percent") {
        validate_usize_range("fable_weekly_usage_limit_percent", val, 1, 100)?;
    }
    for key in &[
        "intercept_warmup_title_enabled",
        "intercept_warmup_suggestion_enabled",
        "intercept_warmup_away_summary_enabled",
        "intercept_warmup_haiku_probe_enabled",
        "rewrite_disabled_thinking_enabled",
        "intercept_assistant_prefill_enabled",
        "stream_keepalive_enabled",
        "fable_sticky_quota_fallback_enabled",
    ] {
        if let Some(val) = body.get(*key) {
            if val != "true" && val != "false" {
                return Err(AppError::BadRequest(format!(
                    "'{}' 必须是 true 或 false",
                    key
                )));
            }
        }
    }
    if let Some(val) = body.get("rewrite_disabled_thinking_models") {
        validate_model_id_list("rewrite_disabled_thinking_models", val)?;
    }
    if let Some(val) = body.get("intercept_assistant_prefill_models") {
        validate_model_id_list("intercept_assistant_prefill_models", val)?;
    }
    if let Some(val) = body.get(BLOCKED_CLIENT_TOOLS_KEY) {
        validate_client_tool_names(val)?;
    }
    if let Some(val) = body.get("intercept_cli_bg_status_classifier_models") {
        validate_model_id_list("intercept_cli_bg_status_classifier_models", val)?;
    }
    if let Some(val) = body.get("stream_keepalive_interval_secs") {
        validate_usize_range("stream_keepalive_interval_secs", val, 5, 240)?;
    }
    if let Some(val) = body.get("stream_upstream_idle_timeout_secs") {
        validate_usize_range("stream_upstream_idle_timeout_secs", val, 30, 1800)?;
    }
    if let Some(val) = body.get("native_idle_timeout_secs") {
        let seconds = val.parse::<u64>().map_err(|_| {
            AppError::BadRequest("额外空闲进程回收时间必须是30到3600秒的整数".into())
        })?;
        validate_idle_timeout(seconds)?;
    }
    if let Some(val) = body.get(TUI_V2_PRESSURE_RECLAIM_SETTING)
        && parse_tui_pressure_reclaim_secs(val).is_none()
    {
        return Err(AppError::BadRequest("V2 满载等待工具回收时间必须是 30 到 3600 秒的整数".into()));
    }
    for key in ["intercept_auto_mode_classifier_stage1_mode", "intercept_auto_mode_classifier_stage2_mode"] {
        if let Some(value) = body.get(key) {
            AutoModeClassifierMode::parse(value)?;
        }
    }
    if let Some(value) = body.get("intercept_auto_mode_safeguard_mode") {
        AutoModeSafeguardMode::parse(value)?;
    }
    if let Some(val) = body.get("intercept_cli_bg_status_classifier_mode") {
        CliBgStatusClassifierMode::parse(val)?;
    }
    let v3_config_update = if body.keys().any(|key| key.starts_with("v3_")) {
        let mut merged = state.settings_store.get_all().await?;
        merged.extend(body.clone());
        Some(SchedulingConfig::parse(&merged)?)
    } else {
        None
    };
    state
        .settings_store
        .upsert_many_with_profile(&body, selected_profile)
        .await?;
    if let Some(config) = v3_config_update {
        state.account_svc.apply_scheduling_config(config);
    }

    if selected_profile.is_some()
        || body.contains_key("claude_code_profile_selection_mode")
        || body.contains_key("allowed_claude_code_versions")
        || body.contains_key("blocked_claude_code_versions")
        || body.contains_key("allowed_user_agents")
    {
        state.gateway_svc.reload_access_profile_config().await?;
    }
    if let Some(val) = body.get("proxy_client_pool_enabled") {
        crate::tlsfp::set_request_client_pool_enabled(val == "true");
    }
    if body.contains_key("allow_system_role_models") {
        state.gateway_svc.reload_system_role_models().await?;
    }
    if ttl_keys.iter().any(|key| body.contains_key(*key)) {
        state.gateway_svc.reload_cache_control_ttl_rewrite().await?;
    }
    if body.contains_key("message_cache_control_rewrite") {
        state
            .gateway_svc
            .reload_message_cache_control_rewrite()
            .await?;
    }
    if body.contains_key("fable_sticky_quota_fallback_enabled") {
        state
            .gateway_svc
            .reload_fable_sticky_quota_fallback_enabled()
            .await?;
    }
    if body.contains_key("fable_weekly_usage_limit_percent") {
        state
            .gateway_svc
            .reload_fable_weekly_usage_limit_percent()
            .await?;
    }
    if body.contains_key("intercept_warmup_title_enabled")
        || body.contains_key("intercept_warmup_suggestion_enabled")
        || body.contains_key("intercept_warmup_away_summary_enabled")
        || body.contains_key("intercept_warmup_haiku_probe_enabled")
        || body.contains_key("intercept_auto_mode_classifier_stage1_mode")
        || body.contains_key("intercept_auto_mode_classifier_stage2_mode")
        || body.contains_key("intercept_auto_mode_safeguard_mode")
    {
        state.gateway_svc.reload_warmup_intercept_config().await?;
    }
    if body.contains_key("intercept_cli_bg_status_classifier_mode")
        || body.contains_key("intercept_cli_bg_status_classifier_models")
    {
        state
            .gateway_svc
            .reload_cli_bg_status_classifier_config()
            .await?;
    }
    if body.contains_key("rewrite_disabled_thinking_enabled")
        || body.contains_key("rewrite_disabled_thinking_models")
    {
        state.gateway_svc.reload_disabled_thinking_rewrite().await?;
    }
    if body.contains_key("intercept_assistant_prefill_enabled")
        || body.contains_key("intercept_assistant_prefill_models")
    {
        state
            .gateway_svc
            .reload_assistant_prefill_intercept_config()
            .await?;
    }
    if body.contains_key(BLOCKED_CLIENT_TOOLS_KEY) {
        state.gateway_svc.reload_blocked_client_tools().await?;
    }
    if body.contains_key("request_diagnostics_log_mode")
        || body.contains_key("request_diagnostics_rejected_body")
    {
        state.gateway_svc.reload_request_log_mode().await?;
    }
    if body.contains_key("stream_keepalive_enabled")
        || body.contains_key("stream_keepalive_interval_secs")
        || body.contains_key("stream_upstream_idle_timeout_secs")
    {
        state.gateway_svc.reload_stream_stability_config().await?;
    }
    if body
        .keys()
        .any(|key| key.starts_with("session_policy_block_"))
    {
        state
            .gateway_svc
            .reload_session_policy_block_config()
            .await?;
    }
    // 通知 AccountService 刷新缓存
    if body.contains_key("native_idle_timeout_secs") {
        state.gateway_svc.reload_native_idle_timeout().await?;
    }
    if body.contains_key(TUI_V2_PRESSURE_RECLAIM_SETTING) {
        state.gateway_svc.reload_tui_pressure_reclaim_secs().await?;
    }
    Ok(Json(serde_json::json!({"ok": true})))
}

/// 校验逗号分隔的模型 ID 列表。
///
/// @param key 设置项 key,用于错误提示。
/// @param raw 原始逗号分隔字符串。
/// @return 校验通过返回 `Ok(())`,否则返回业务错误。
fn validate_model_id_list(key: &str, raw: &str) -> Result<(), AppError> {
    for item in raw.split(',').map(str::trim).filter(|s| !s.is_empty()) {
        if !item
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.' | ':'))
        {
            return Err(AppError::BadRequest(format!(
                "'{}' 包含非法模型 ID: {}",
                key, item
            )));
        }
    }
    Ok(())
}

/// 校验禁用的客户端工具名列表。
///
/// @param raw 逗号或换行分隔的工具名，留空表示不过滤。
/// @return 校验通过返回 `Ok(())`,否则返回业务错误。
fn validate_client_tool_names(raw: &str) -> Result<(), AppError> {
    for name in raw
        .split([',', '\n'])
        .map(str::trim)
        .filter(|name| !name.is_empty())
    {
        if name.len() > 128
            || !name
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.' | ':'))
        {
            return Err(AppError::BadRequest(format!(
                "'{BLOCKED_CLIENT_TOOLS_KEY}' 包含非法工具名: {name}"
            )));
        }
    }
    Ok(())
}

/// 校验 usize 数字范围。
///
/// @param key 设置项 key,用于错误提示。
/// @param raw 原始字符串。
/// @param min 允许的最小值。
/// @param max 允许的最大值。
/// @return 校验通过返回 `Ok(())`,否则返回业务错误。
fn validate_usize_range(key: &str, raw: &str, min: usize, max: usize) -> Result<(), AppError> {
    match raw.trim().parse::<usize>() {
        Ok(value) if value >= min && value <= max => Ok(()),
        _ => Err(AppError::BadRequest(format!(
            "'{}' 必须是 {} 到 {} 之间的整数",
            key, min, max
        ))),
    }
}

/// 显式管理员重试可允许唤醒；旧环境就绪通知缺省仅检查运行绑定。
#[derive(Deserialize, Default)]
struct NativePreparationQuery {
    #[serde(default)]
    wake: bool,
    #[serde(default)]
    cancel: bool,
}

/// 将账号准备入队，调用方不等待本地加载。
/// @param state 已鉴权服务。@param id 账号。@param query 明确唤醒选择。
/// @return 入队确认及当前安全状态。
async fn request_native_preparation(
    State(state): State<AppState>,
    Path(id): Path<i64>,
    Query(query): Query<NativePreparationQuery>,
) -> Result<Json<serde_json::Value>, AppError> {
    let account = state.account_svc.get_account(id).await?;
    if query.wake && query.cancel {
        return Err(AppError::BadRequest("准备与取消不能同时请求".into()));
    }
    if query.cancel {
        state.account_svc.notify_native_change(id, true);
    } else if query.wake {
        state.account_svc.request_native_wake(id);
    } else {
        state.account_svc.notify_native_change(id, false);
        if account.request_backend == TUI_V2 {
            state.account_svc.notify_tui_sender_ready(id);
        }
    }
    Ok(Json(
        serde_json::json!({"queued":true,"preparation":state.gateway_svc.native_preparation_status(id)}),
    ))
}

/// 查询独立的原生进程准备状态。
/// @param state 已通过管理鉴权的共享服务。
/// @param id 当前账号 ID。
/// @return 真实准备阶段的受控摘要。
async fn native_preparation_status(
    State(state): State<AppState>,
    Path(id): Path<i64>,
) -> Result<Json<serde_json::Value>, AppError> {
    state.account_svc.get_account(id).await?;
    Ok(Json(state.gateway_svc.inspect_native_preparation(id).await))
}

/// 环境列表批量读取最近检查状态，避免逐账号串行访问 sender。
/// @param state 已通过管理鉴权的共享服务。
/// @return 安全状态快照数组。
async fn native_preparation_snapshots(
    State(state): State<AppState>,
) -> Result<Json<Vec<serde_json::Value>>, AppError> {
    let snapshots = state.gateway_svc.native_preparation_snapshots();
    let accounts = state.account_svc.list_platform_accounts().await?;
    Ok(Json(
        accounts
            .into_iter()
            .map(|account| {
                let mut value = snapshots
                    .iter()
                    .find(|item| item["account_id"] == account.id)
                    .cloned()
                    .unwrap_or_else(|| json!({"account_id":account.id,"state":"unprepared"}));
                value["request_backend"] = if account.is_antigravity() {
                    json!("agy159")
                } else {
                    json!(account.request_backend)
                };
                value
            })
            .collect(),
    ))
}

/// 分页查询已鉴权业务请求的白名单诊断。
/// @param state 管理端共享状态。
/// @param query 时间、账号、关联 ID 和结果筛选。
/// @return 诊断列表及采集健康状态。
async fn list_request_diagnostics(
    State(state): State<AppState>,
    Query(query): Query<DiagnosticQuery>,
) -> Result<Json<DiagnosticPage>, AppError> {
    let store = state
        .gateway_svc
        .diagnostics_store()
        .ok_or_else(|| AppError::ServiceUnavailable("请求诊断尚未装配".into()))?;
    Ok(Json(store.list(query).await?))
}

/// 读取单次请求的实际发送与重试链。
/// @param state 管理端共享状态。
/// @param request_id 诊断列表中的内部请求 UUID。
/// @return 请求摘要及各次尝试。
async fn request_diagnostic_detail(
    State(state): State<AppState>,
    Path(request_id): Path<String>,
) -> Result<Json<DiagnosticDetail>, AppError> {
    let store = state
        .gateway_svc
        .diagnostics_store()
        .ok_or_else(|| AppError::ServiceUnavailable("请求诊断尚未装配".into()))?;
    Ok(Json(store.detail(&request_id).await?))
}

/// 读取属于指定请求的私有组装快照。
/// @param state 管理共享状态。
/// @param request_id 已保存的请求 UUID。
/// @param attempt_id 属于本请求的尝试 UUID。
/// @return 禁止缓存的管理员快照。
async fn request_native_capture(
    State(state): State<AppState>,
    Path((request_id, attempt_id)): Path<(String, String)>,
) -> Result<Response, AppError> {
    let store = state
        .gateway_svc
        .diagnostics_store()
        .ok_or_else(|| AppError::ServiceUnavailable("请求诊断尚未装配".into()))?;
    let detail = store.detail(&request_id).await?;
    if let Some(rejected) = detail
        .request
        .native_rejection
        .as_ref()
        .filter(|rejected| rejected.capture_id == attempt_id)
    {
        let value = if detail.request.log_mode == Some(RequestLogMode::Info) {
            serde_json::json!({"state":"summary", "message":"本次请求仅保存摘要"})
        } else if rejected.capture_status == "disabled" {
            serde_json::json!({"state":"disabled", "message":"本次请求发生时内容采集已关闭"})
        } else if rejected.capture_id == detail.request.request_id {
            if let Some(directory) = store.rejected_ingress_dir() {
                native_capture::read_gateway_rejection(directory, &rejected.capture_id).await
            } else {
                serde_json::json!({"state":"missing", "message":"本地入站快照不可用"})
            }
        } else {
            let account_id = detail.request.account_id.ok_or(AppError::NotFound)?;
            runtime_bridge::native_capture(account_id, &rejected.capture_id).await?
        };
        let mut response = Json(value).into_response();
        response
            .headers_mut()
            .insert("cache-control", HeaderValue::from_static("no-store"));
        return Ok(response);
    }
    let attempt = detail
        .attempts
        .iter()
        .find(|attempt| attempt.attempt_id == attempt_id)
        .ok_or(AppError::NotFound)?;
    let tui = attempt.context.as_ref().and_then(|c| c.kernel.as_deref()) == Some("tui_v2");
    let value = if attempt.capture_status.as_deref() == Some("disabled") {
        serde_json::json!({"state":"disabled", "message":"本次请求发生时账号内容采集已关闭，设置对后续请求生效"})
    } else if attempt.capture_status.as_deref() == Some("not_submitted") {
        serde_json::json!({"state":"missing", "message":"账号凭据准备失败，本次请求在模型提交前结束"})
    } else if attempt.log_mode == Some(RequestLogMode::Info) {
        serde_json::json!({"state":"summary", "message":"本次请求仅保存摘要"})
    } else if attempt.context.as_ref().and_then(|c| c.platform.as_deref()) == Some("antigravity") {
        let mut capture = runtime_bridge::agy_capture(attempt.account_id, &attempt.attempt_id).await?;
        if let Some(context) = attempt
            .context
            .as_ref()
            .filter(|c| c.kernel.as_deref() == Some("agy_tui"))
            && let Some(snapshot) = capture.get_mut("snapshot")
        {
            native_capture::agy_tui_ingress_header_policy(snapshot, context.entry_protocol.as_deref());
        }
        capture
    } else if matches!(
        attempt.profile_selection.as_str(),
        "native280_cc_prepared" | "native293_cc_prepared"
    ) {
        runtime_bridge::native_capture(attempt.account_id, &attempt.attempt_id).await?
    } else if tui && attempt.capture_status.as_deref() == Some("queued") {
        runtime_bridge::tui_capture(attempt.account_id, &attempt.attempt_id).await?
    } else if tui && attempt.capture_status.as_deref() == Some("dropped") {
        serde_json::json!({"state":"missing", "message":"本次 V2 请求采集未进入保存队列"})
    } else {
        serde_json::json!({"state":"unsupported", "message":"此尝试使用其他转发方式"})
    };
    let mut response = Json(value).into_response();
    response
        .headers_mut()
        .insert("cache-control", HeaderValue::from_static("no-store"));
    Ok(response)
}

/// 获取最近 50 条峰值预热调用记录,按时间倒序。
async fn get_prime_logs(
    State(state): State<AppState>,
) -> Result<Json<serde_json::Value>, AppError> {
    let logs = state.prime_log_store.list_recent(50).await?;
    Ok(Json(serde_json::json!(logs)))
}

#[cfg(test)]
mod tests {
    use super::{
        CliBgStatusClassifierMode, CliIdentityImport,
        DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODELS, MAX_OAUTH_CREDENTIAL_VALIDITY_SECONDS,
        MIN_OAUTH_CREDENTIAL_VALIDITY_SECONDS, build_router, hello_get, hello_head,
        normalize_oauth_credential_validity_seconds, run_standby_activate_background,
        run_standby_activate_serving, validate_model_id_list,
    };
    use crate::config::{AdminConfig, Config, DatabaseConfig, ServerConfig};
    use crate::model::account::{Account, CanonicalEnvData, CanonicalPromptEnvData, TuiSystemPromptPolicy};
    use crate::service::account::{AccountSelectionContext, AccountService};
    use crate::service::gateway::GatewayService;
    use crate::service::oauth::TokenTester;
    use crate::service::oauth_flow::OAuthFlowService;
    use crate::service::rewriter::Rewriter;
    use crate::service::usage::MessageUsage;
    use crate::service::v3_scheduling::{RequestPhase, SchedulingConfig, V3Scheduler, now_ms};
    use crate::service::version_profile::ClaudeCodeProfileSelectionMode;
    use crate::store::account_store::AccountStore;
    use crate::store::diagnostics_store::DiagnosticsStore;
    use crate::store::memory::MemoryStore;
    use crate::store::prime_log_store::PrimeLogStore;
    use crate::store::scheduling_store::SchedulingStore;
    use crate::store::settings_store::{
        BLOCKED_CLIENT_TOOLS_KEY, CACHE_CONTROL_TTL_REWRITE_KEY, DEFAULT_BLOCKED_CLIENT_TOOLS,
        OBSOLETE_SCHEDULING_KEYS, SUBAGENT_CACHE_CONTROL_TTL_REWRITE_KEY, SettingsStore,
    };
    use crate::store::token_store::TokenStore;
    use crate::store::usage_store::{UsageRecord, UsageStore};
    use axum::Router;
    use axum::body::{self, Body};
    use axum::http::{Method, Request, StatusCode, header};
    use chrono::{Duration as ChronoDuration, Utc};
    use serde_json::{Value, json};
    use sqlx::AnyPool;
    use sqlx::any::AnyPoolOptions;
    use std::collections::HashMap;
    use std::sync::Arc;
    use std::time::Duration;
    use tower::ServiceExt;
    use uuid::Uuid;

    async fn test_router_with_gateway() -> (Router, Arc<GatewayService>) {
        let (router, gateway, _, _) = test_router_with_gateway_and_settings().await;
        (router, gateway)
    }

    /// 构造可校验历史设置与 Gateway 热刷新的管理路由。
    /// @return 管理路由、网关、设置存储及隔离内存连接池。
    async fn test_router_with_gateway_and_settings()
    -> (Router, Arc<GatewayService>, Arc<SettingsStore>, AnyPool) {
        let (router, gateway, settings, pool, _) = test_router_with_scheduling(false).await;
        (router, gateway, settings, pool)
    }

    /// 在隔离数据库中按需装配新调度，保留所有旧路由测试的原行为。
    /// @param enabled 是否启用 v3 调度。
    /// @return 路由、网关、设置、池与账号服务。
    async fn test_router_with_scheduling(
        enabled: bool,
    ) -> (
        Router,
        Arc<GatewayService>,
        Arc<SettingsStore>,
        AnyPool,
        Arc<AccountService>,
    ) {
        sqlx::any::install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .expect("连接测试数据库");
        crate::store::db::migrate(&pool, "sqlite")
            .await
            .expect("初始化测试数据库");
        let account_store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
        let settings_store = Arc::new(SettingsStore::new(pool.clone()));
        settings_store
            .ensure_cli_bg_status_classifier_models_defaults()
            .await
            .expect("初始化后台状态分类模型默认配置");
        let cache = Arc::new(MemoryStore::new());
        let mut account_service =
            AccountService::new(account_store.clone(), cache.clone(), settings_store.clone());
        if enabled {
            let scheduler = Arc::new(V3Scheduler::new(Arc::new(SchedulingStore::new(
                pool.clone(),
            ))));
            scheduler.reload(&settings_store).await.unwrap();
            account_service = account_service.with_scheduler(scheduler);
        }
        let account_svc = Arc::new(account_service);
        let gateway_svc = Arc::new(
            GatewayService::new(
                account_svc.clone(),
                Arc::new(Rewriter::new()),
                settings_store.clone(),
                Arc::new(UsageStore::new(pool.clone())),
            )
            .with_diagnostics(Arc::new(DiagnosticsStore::new(pool.clone()))),
        );
        let cfg = Config {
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
                password: "admin".into(),
            },
            log_level: "info".into(),
            usage_poll_interval: Duration::from_secs(300),
        };

        let router = build_router(
            &cfg,
            gateway_svc.clone(),
            account_svc.clone(),
            Arc::new(TokenTester::new()),
            Arc::new(TokenStore::new(pool.clone(), "sqlite".into())),
            settings_store.clone(),
            Arc::new(PrimeLogStore::new(pool.clone())),
            Arc::new(OAuthFlowService::new()),
        );
        (router, gateway_svc, settings_store, pool, account_svc)
    }

    /// 诊断查询只对管理员开放，并支持关联 ID 反查和受控参数错误。
    #[tokio::test]
    async fn diagnostics_routes_require_admin_and_expose_committed_requests() {
        let (app, gateway) = test_router_with_gateway().await;
        let response = gateway
            .handle_request(
                Request::builder()
                    .uri("/v1/messages")
                    .header("user-agent", "synthetic-denied-client")
                    .body(Body::empty())
                    .unwrap(),
                None,
            )
            .await;
        let id = response.headers()["x-cc2api-request-id"]
            .to_str()
            .unwrap()
            .to_owned();
        assert_eq!(response.status(), StatusCode::FORBIDDEN);
        let _ = body::to_bytes(response.into_body(), 4096).await.unwrap();
        gateway.diagnostics_store().unwrap().flush().await.unwrap();
        for path in [
            "/admin/request-diagnostics".to_owned(),
            format!("/admin/request-diagnostics/{id}"),
        ] {
            let denied = app
                .clone()
                .oneshot(Request::builder().uri(&path).body(Body::empty()).unwrap())
                .await
                .unwrap();
            assert_eq!(denied.status(), StatusCode::UNAUTHORIZED);
            let accepted = app
                .clone()
                .oneshot(
                    Request::builder()
                        .uri(&path)
                        .header(header::AUTHORIZATION, "Bearer admin")
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(accepted.status(), StatusCode::OK);
            let value: serde_json::Value =
                serde_json::from_slice(&body::to_bytes(accepted.into_body(), 65536).await.unwrap())
                    .unwrap();
            if path.ends_with(&id) {
                assert_eq!(value["request"]["outcome"], "local_rejected");
                assert_eq!(value["attempts"], serde_json::json!([]));
            } else {
                assert_eq!(value["total"], 1);
            }
        }
        let capture_path = format!(
            "/admin/request-diagnostics/{id}/captures/{}",
            Uuid::new_v4()
        );
        let denied = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri(&capture_path)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(denied.status(), StatusCode::UNAUTHORIZED);
        for (path, expected) in [
            (capture_path, StatusCode::NOT_FOUND),
            (
                format!("/admin/request-diagnostics?correlation_id={id}"),
                StatusCode::OK,
            ),
            (
                "/admin/request-diagnostics?page=0".into(),
                StatusCode::BAD_REQUEST,
            ),
            (
                "/admin/request-diagnostics?since=bad".into(),
                StatusCode::BAD_REQUEST,
            ),
            (
                "/admin/request-diagnostics/missing".into(),
                StatusCode::NOT_FOUND,
            ),
        ] {
            let response = app
                .clone()
                .oneshot(
                    Request::builder()
                        .uri(path)
                        .header(header::AUTHORIZATION, "Bearer admin")
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(response.status(), expected);
        }
    }

    /// 管理封禁列表沿用鉴权，设置校验失败保持原值，解除保留历史。
    #[tokio::test]
    async fn session_policy_block_admin_contract() {
        let (app, _, settings, pool) = test_router_with_gateway_and_settings().await;
        let page = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/session-blocks")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(page.status(), StatusCode::OK);
        assert!(
            page.headers()[header::CONTENT_TYPE]
                .to_str()
                .unwrap()
                .contains("text/html")
        );
        let denied = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/admin/session-policy-blocks")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(denied.status(), StatusCode::UNAUTHORIZED);
        let (status, value) =
            account_admin_json(&app, Method::GET, "/admin/settings", json!({})).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(value["session_policy_block_duration_minutes"], "1440");
        for raw in ["0", "-1", "1.5", "", "9223372036854775807"] {
            let (status, _) = account_admin_json(
                &app,
                Method::PUT,
                "/admin/settings",
                json!({"session_policy_block_duration_minutes":raw}),
            )
            .await;
            assert_eq!(status, StatusCode::BAD_REQUEST);
        }
        assert_eq!(
            settings
                .get_value("session_policy_block_duration_minutes", "missing")
                .await
                .unwrap(),
            "1440"
        );
        let (status, _) = account_admin_json(
            &app,
            Method::PUT,
            "/admin/settings",
            json!({"session_policy_block_duration_minutes":"60"}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let id = Uuid::new_v4().to_string();
        let key = "a".repeat(64);
        let now = Utc::now().timestamp_millis();
        sqlx::query("INSERT INTO session_policy_block_keys(session_key) VALUES($1)")
            .bind(&key)
            .execute(&pool)
            .await
            .unwrap();
        sqlx::query("INSERT INTO session_policy_blocks(id,session_key,api_token_id,account_id,model,reason,blocked_at_ms,expires_at_ms) VALUES($1,$2,21,7,'synthetic-model','usage_policy',$3,$4)")
            .bind(&id).bind(&key).bind(now).bind(now+86_400_000).execute(&pool).await.unwrap();
        let (status, page) = account_admin_json(
            &app,
            Method::GET,
            "/admin/session-policy-blocks?state=active&page=1&page_size=20",
            json!({}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(page["total"], 1);
        assert_eq!(page["items"][0]["session_key"], key);
        assert_eq!(
            page["counts"],
            json!({"active":1,"expired":0,"released":0,"all":1})
        );
        for query in [
            "state=unknown",
            "page=0",
            "page_size=101",
            "session_prefix=%25",
            "page=9223372036854775807",
        ] {
            let (status, _) = account_admin_json(
                &app,
                Method::GET,
                &format!("/admin/session-policy-blocks?{query}"),
                json!({}),
            )
            .await;
            assert_eq!(status, StatusCode::BAD_REQUEST);
        }
        let (status, released) = account_admin_json(
            &app,
            Method::POST,
            &format!("/admin/session-policy-blocks/{id}/release"),
            json!({}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(released["state"], "released");
        let (_, page) = account_admin_json(
            &app,
            Method::GET,
            "/admin/session-policy-blocks?state=released",
            json!({}),
        )
        .await;
        assert_eq!(page["total"], 1);
        assert_eq!(
            page["counts"],
            json!({"active":0,"expired":0,"released":1,"all":1})
        );
    }

    /// 代理目录总览按服务端时间统计已过期与 7 天内到期，不读取使用情况时不返回总览。
    #[tokio::test]
    async fn proxy_directory_counts_expiry() {
        let (app, _, _, _, _) = test_router_with_scheduling(false).await;
        let now = Utc::now();
        for (name, host, deadline) in [
            (
                "已过期线路",
                "expired.invalid",
                now - ChronoDuration::days(1),
            ),
            (
                "即将到期线路",
                "expiring.invalid",
                now + ChronoDuration::days(1),
            ),
        ] {
            let (status, _) = account_admin_json(
                &app,
                Method::POST,
                "/admin/proxies",
                json!({"name":name,"protocol":"http","host":host,"port":8080,"expires_at":deadline.to_rfc3339()}),
            )
            .await;
            assert_eq!(status, StatusCode::OK);
        }
        let (status, page) =
            account_admin_json(&app, Method::GET, "/admin/proxies", json!({})).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(page["counts"]["all"], 2);
        assert_eq!(page["counts"]["expired"], 1);
        assert_eq!(page["counts"]["expiring"], 1);
        let (status, page) =
            account_admin_json(&app, Method::GET, "/admin/proxies?usage=false", json!({})).await;
        assert_eq!(status, StatusCode::OK);
        assert!(page["counts"].is_null());
    }

    /// 授权从目录解析连接并保护未完成会话，公开回执不泄露账密。
    #[tokio::test]
    async fn oauth_directory_selection_validates_revision_and_registers_reference() {
        let (app, _, _, pool, _) = test_router_with_scheduling(false).await;
        let (status, created) = account_admin_json(
            &app,
            Method::POST,
            "/admin/proxies",
            json!({
                "name":"合成授权线路", "protocol":"socks5", "host":"synthetic.invalid", "port":1080,
                "username":"synthetic-user", "password":"synthetic-secret"
            }),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let id = created["id"].as_str().unwrap();
        let revision: String = sqlx::query_scalar("SELECT revision FROM proxy_routes WHERE id=$1")
            .bind(id)
            .fetch_one(&pool)
            .await
            .unwrap();
        for path in [
            "/admin/oauth/generate-auth-url",
            "/admin/oauth/generate-setup-token-url",
        ] {
            let (status, _) = account_admin_json(
                &app,
                Method::POST,
                path,
                json!({"proxy_id":id,"proxy_revision":"stale"}),
            )
            .await;
            assert_eq!(status, StatusCode::BAD_REQUEST);
            let (status, result) = account_admin_json(
                &app,
                Method::POST,
                path,
                json!({"proxy_id":id,"proxy_revision":revision}),
            )
            .await;
            assert_eq!(status, StatusCode::OK);
            assert!(result["session_id"].is_string());
            assert!(!result.to_string().contains("synthetic-secret"));
        }
        let (_, list) = account_admin_json(&app, Method::GET, "/admin/proxies", json!({})).await;
        assert_eq!(list["data"][0]["users"].as_array().unwrap().len(), 2);
        assert_eq!(list["data"][0]["users"][0]["kind"], "authorization");
        assert!(!list.to_string().contains("synthetic-secret"));
        let (status, _) = account_admin_json(
            &app,
            Method::POST,
            "/admin/oauth/generate-auth-url",
            json!({"proxy_id":id,"proxy_url":"http://other.invalid:80"}),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
    }

    /// 调用管理 JSON 接口并读取受限大小的返回值。
    /// @param app 测试路由。
    /// @param method HTTP 方法。
    /// @param path 管理接口路径。
    /// @param payload 合成请求载荷。
    /// @return 状态码和 JSON；反序列化拒绝可能返回非 JSON，此时以 null 表示。
    async fn account_admin_json(
        app: &Router,
        method: Method,
        path: &str,
        payload: Value,
    ) -> (StatusCode, Value) {
        let response = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(method)
                    .uri(path)
                    .header(header::AUTHORIZATION, "Bearer admin")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(payload.to_string()))
                    .unwrap(),
            )
            .await
            .unwrap();
        let status = response.status();
        let bytes = body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        (
            status,
            serde_json::from_slice(&bytes).unwrap_or(Value::Null),
        )
    }

    /// 忙碌账号保留旧连接，空闲后后台真实同步；公开响应不包含认证字段。
    #[tokio::test]
    async fn used_proxy_edit_queues_until_idle_and_synchronizes() {
        let (app, _, _, pool, accounts) = test_router_with_scheduling(true).await;
        let (_,proxy)=account_admin_json(&app,Method::POST,"/admin/proxies",json!({"name":"同步线路","protocol":"http","host":"old.test","port":8080,"username":"demo","password":"synthetic-private"})).await;
        let proxy_id = proxy["id"].as_str().unwrap();
        let revision: String = sqlx::query_scalar("SELECT revision FROM proxy_routes WHERE id=$1")
            .bind(proxy_id)
            .fetch_one(&pool)
            .await
            .unwrap();
        let (status,created)=account_admin_json(&app,Method::POST,"/admin/accounts",json!({"name":"保持名称","email":"sync@example.invalid","auth_type":"oauth","access_token":"synthetic-access","refresh_token":"synthetic-refresh","expires_at":(Utc::now()+ChronoDuration::hours(2)).timestamp_millis(),"proxy_id":proxy_id,"proxy_revision":revision,"concurrency":2})).await;
        assert_eq!(status, StatusCode::CREATED, "{created}");
        let id = created["id"].as_i64().unwrap();
        let queue = accounts.get_or_create_queue(id, 2).await;
        let active = queue.acquire(Duration::from_secs(1), 1).await.unwrap();
        let (status,saved)=account_admin_json(&app,Method::PUT,&format!("/admin/proxies/{proxy_id}"),json!({"name":"同步线路","protocol":"socks5","host":"new.test","port":1080,"revision":revision})).await;
        assert_eq!(status, StatusCode::OK, "{saved}");
        assert_eq!(saved["sync_pending"], true);
        let (_, list) = account_admin_json(&app, Method::GET, "/admin/proxies", json!({})).await;
        assert_eq!(list["data"][0]["users"].as_array().unwrap().len(), 1);
        assert_eq!(list["data"][0]["sync_pending"], true);
        assert!(!list.to_string().contains("synthetic-private"));
        assert!(
            accounts
                .get_account(id)
                .await
                .unwrap()
                .proxy_url
                .contains("old.test")
        );
        drop(active);
        tokio::time::timeout(Duration::from_secs(10), async {
            loop {
                let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM proxy_route_sync")
                    .fetch_one(&pool)
                    .await
                    .unwrap();
                if count == 0 {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
        })
        .await
        .unwrap();
        let account = accounts.get_account(id).await.unwrap();
        assert!(account.proxy_url.contains("new.test:1080"));
        assert_eq!(account.name, "保持名称");
        assert_eq!(account.access_token, "synthetic-access");
    }

    /// bench 现有创建载荷省略新字段时继续成功，后续局部更新不覆盖已保存限制。
    /// @return 无；旧 API 载荷、默认值或局部更新兼容性异常时测试失败。
    #[tokio::test]
    async fn usage_limits_bench_creation_and_partial_update_are_compatible() {
        let (app, _) = test_router_with_gateway().await;
        let payload = json!({
            "name": "synthetic-bench", "email": "bench-created@example.invalid",
            "auth_type": "oauth", "access_token": "synthetic-access", "refresh_token": "synthetic-refresh",
            "expires_at": (Utc::now() + ChronoDuration::hours(2)).timestamp_millis(),
            "proxy_url": "", "account_uuid": "synthetic-account", "organization_uuid": "synthetic-org",
            "subscription_type": "max", "allow_fast_mode": false, "billing_mode": "rewrite",
            "upstream_session_pool_enabled": true, "upstream_session_pool_size": 4,
            "upstream_session_refresh_policy": "owner_only", "concurrency": 4, "rpm_limit": 50,
        });
        let (status, account) =
            account_admin_json(&app, Method::POST, "/admin/accounts", payload).await;
        assert_eq!(status, StatusCode::CREATED);
        assert_eq!(account["five_hour_usage_limit_percent"], 0);
        assert_eq!(account["seven_day_usage_limit_percent"], 0);
        for (key, value) in [
            ("concurrency", 4),
            ("rpm_limit", 50),
            ("upstream_session_pool_size", 4),
        ] {
            assert_eq!(account[key], value);
        }
        for field in [
            "billing_mode",
            "auto_telemetry",
            "allow_1m_models",
            "telemetry_count",
            "telemetry_expires_at",
        ] {
            assert!(account.get(field).is_none(), "{field}");
        }
        assert_eq!(account["upstream_session_refresh_policy"], "owner_only");
        let path = format!("/admin/accounts/{}", account["id"].as_i64().unwrap());
        for payload in [
            json!({"five_hour_usage_limit_percent": 80, "seven_day_usage_limit_percent": 60}),
            json!({"proxy_url": "", "name": "bench-updated"}),
        ] {
            let (status, updated) = account_admin_json(&app, Method::PUT, &path, payload).await;
            assert_eq!(status, StatusCode::OK);
            assert_eq!(updated["five_hour_usage_limit_percent"], 80);
            assert_eq!(updated["seven_day_usage_limit_percent"], 60);
            assert_eq!(updated["rpm_limit"], 50);
            assert_eq!(updated["concurrency"], 4);
        }
        let (status, updated) = account_admin_json(
            &app,
            Method::PUT,
            &path,
            json!({"five_hour_usage_limit_percent": 0}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(updated["five_hour_usage_limit_percent"], 0);
        assert_eq!(updated["seven_day_usage_limit_percent"], 60);
        let (status, listed) = account_admin_json(
            &app,
            Method::GET,
            "/admin/accounts?page=1&page_size=100",
            Value::Null,
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(listed["data"][0]["seven_day_usage_limit_percent"], 60);
        for (status, payload, expected) in [
            (
                "disabled",
                json!({"five_hour_usage_limit_percent": 70}),
                (70, 60),
            ),
            (
                "active",
                json!({"seven_day_usage_limit_percent": 50}),
                (70, 50),
            ),
        ] {
            let mut update = payload;
            update["status"] = json!(status);
            let (code, updated) = account_admin_json(&app, Method::PUT, &path, update).await;
            assert_eq!(code, StatusCode::OK);
            assert_eq!(updated["status"], status);
            assert_eq!(updated["five_hour_usage_limit_percent"], expected.0);
            assert_eq!(updated["seven_day_usage_limit_percent"], expected.1);
            assert_eq!(updated["rpm_limit"], 50);
        }
    }

    /// 私有账号配置为编排提供当前平台、认证和状态，保留凭据的发放边界。
    #[tokio::test]
    async fn runtime_claude_config_exposes_platform_for_direct_preparation() {
        let (app, _) = test_router_with_gateway().await;
        let (status, created) = account_admin_json(
            &app,
            Method::POST,
            "/admin/accounts",
            json!({
                "name": "direct-platform",
                "email": "direct-platform@example.invalid",
                "auth_type": "oauth",
                "access_token": "synthetic-access",
                "refresh_token": "synthetic-refresh",
                "expires_at": (Utc::now() + ChronoDuration::hours(2)).timestamp_millis(),
            }),
        )
        .await;
        assert_eq!(status, StatusCode::CREATED);
        let id = created["id"].as_i64().unwrap();
        let (status, config) = account_admin_json(
            &app,
            Method::GET,
            &format!("/admin/runtime/accounts/{id}/config"),
            json!({}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(config["account_id"], id);
        assert_eq!(config["platform"], "claude_code");
        assert_eq!(config["auth_type"], "oauth");
        assert_eq!(config["status"], "active");
        assert!(config.get("access_token").is_none());
        assert!(config.get("refresh_token").is_none());
    }

    /// 活动 API 与 CLI 不妨碍普通配置保存，真正身份修改仍须排空且不能覆盖轮换凭据。
    #[tokio::test]
    async fn account_options_hot_update_preserves_active_api_cli_and_credentials() {
        let (app, _, _, pool, accounts) = test_router_with_scheduling(true).await;
        let (status, created) = account_admin_json(&app, Method::POST, "/admin/accounts", json!({
            "name":"hot-options", "email":"hot-options@example.invalid", "auth_type":"oauth",
            "access_token":"synthetic-old-access", "refresh_token":"synthetic-old-refresh",
            "expires_at":(Utc::now() + ChronoDuration::hours(2)).timestamp_millis(), "concurrency":3
        })).await;
        assert_eq!(status, StatusCode::CREATED);
        let id = created["id"].as_i64().unwrap();
        let path = format!("/admin/accounts/{id}");
        let queue = accounts.get_or_create_queue(id, 3).await;
        let active = queue.acquire(Duration::from_secs(1), 2).await.unwrap();
        let cli = queue
            .runtime_gate
            .prepare_shared_cli("run:synthetic-hot-edit")
            .unwrap();
        sqlx::query("UPDATE accounts SET access_token='synthetic-new-access', refresh_token='synthetic-new-refresh', status='error' WHERE id=$1")
            .bind(id).execute(&pool).await.unwrap();
        let (code, updated) = account_admin_json(
            &app,
            Method::PUT,
            &path,
            json!({
                "concurrency":1,"rpm_limit":17,"priority":23,"name":"hot-updated",
                "five_hour_usage_limit_percent":81,"auto_telemetry":true,"allow_1m_models":"","billing_mode":"rewrite",
                "subscription_type":"ultra", "rate_limit_tier":null
            }),
        )
        .await;
        assert_eq!(code, StatusCode::OK, "{updated}");
        let (noop, unchanged) = account_admin_json(
            &app,
            Method::PUT,
            &path,
            json!({"auto_telemetry":true,"allow_1m_models":"custom","billing_mode":"strip"}),
        )
        .await;
        assert_eq!(noop, StatusCode::OK);
        assert_eq!(unchanged["name"], "hot-updated");
        assert_eq!(updated["rpm_limit"], 17);
        assert_eq!(updated["priority"], 23);
        assert_eq!(updated["concurrency"], 1);
        assert_eq!(queue.active_request_count(), 1);
        assert_eq!(queue.max_units(), 2);
        assert_eq!(accounts.get_or_create_queue(id, 3).await.max_units(), 2);
        let saved = accounts.get_account(id).await.unwrap();
        assert_eq!(saved.access_token, "synthetic-new-access");
        assert_eq!(saved.refresh_token, "synthetic-new-refresh");
        assert_eq!(saved.status.to_string(), "error");
        assert_eq!(saved.subscription_type.as_deref(), Some("ultra"));
        assert!(saved.rate_limit_tier.is_none());
        for protected in [
            json!({"proxy_url":"http://synthetic.invalid:1"}),
            json!({"access_token":"must-not-write"}),
        ] {
            let (code, _) = account_admin_json(&app, Method::PUT, &path, protected).await;
            assert!(!code.is_success());
        }
        // 维护尝试失败不能释放已有 CLI 租约，也不能取消 API。
        assert_eq!(queue.active_request_count(), 1);
        queue
            .runtime_gate
            .update(&cli.owner, &cli.generation, "release")
            .unwrap();
        let (code, _) = account_admin_json(
            &app,
            Method::PUT,
            &path,
            json!({"proxy_url":"http://synthetic.invalid:1"}),
        )
        .await;
        assert_eq!(code, StatusCode::BAD_REQUEST);
        drop(active);
        for (key, value) in [
            ("rpm_limit", json!(-1)),
            ("priority", json!(0)),
            ("concurrency", json!(i64::MAX)),
        ] {
            let mut update = json!({"name":"must-not-write"});
            update[key] = value;
            assert_eq!(
                account_admin_json(&app, Method::PUT, &path, update).await.0,
                StatusCode::BAD_REQUEST
            );
        }
        assert_eq!(accounts.get_account(id).await.unwrap().name, "hot-updated");
    }

    /// 管理接口严格拒绝错误类型和范围，不能静默忽略或部分写入。
    /// @return 无；非法控制线被接受、账号被额外创建或原配置变化时测试失败。
    #[tokio::test]
    async fn usage_limits_admin_rejects_invalid_values_before_any_write() {
        let (app, _) = test_router_with_gateway().await;
        let (status, account) = account_admin_json(&app, Method::POST, "/admin/accounts", json!({
            "name": "original", "email": "limits-validation@example.invalid", "setup_token": "synthetic-setup",
            "five_hour_usage_limit_percent": 80, "seven_day_usage_limit_percent": 60,
        })).await;
        assert_eq!(status, StatusCode::CREATED);
        let path = format!("/admin/accounts/{}", account["id"].as_i64().unwrap());
        for key in [
            "five_hour_usage_limit_percent",
            "seven_day_usage_limit_percent",
        ] {
            for value in [
                json!(-1),
                json!(101),
                json!(50.5),
                json!("80"),
                json!(true),
                Value::Null,
                json!(i64::MAX),
            ] {
                let mut update = json!({"name": "must-not-save", "status": "disabled"});
                update[key] = value.clone();
                let (status, _) = account_admin_json(&app, Method::PUT, &path, update).await;
                assert_eq!(status, StatusCode::BAD_REQUEST);
                let mut create = json!({"email": "invalid-create@example.invalid", "setup_token": "synthetic-setup"});
                create[key] = value;
                assert!(
                    !account_admin_json(&app, Method::POST, "/admin/accounts", create)
                        .await
                        .0
                        .is_success()
                );
            }
        }
        let (_, listed) =
            account_admin_json(&app, Method::GET, "/admin/accounts", Value::Null).await;
        assert_eq!(listed["total"], 1);
        let unchanged = &listed["data"][0];
        assert_eq!(unchanged["name"], "original");
        assert_eq!(unchanged["status"], "active");
        assert_eq!(unchanged["five_hour_usage_limit_percent"], 80);
        assert_eq!(unchanged["seven_day_usage_limit_percent"], 60);
    }

    /// 接单热更新可在真实活动槽位中完成，账号健康与环境配置保持独立。
    /// @return 无。
    #[tokio::test]
    async fn account_work_route_changes_admission_while_runtime_is_active() {
        let (app, _, _, _, accounts) = test_router_with_scheduling(true).await;
        let (status, created) = account_admin_json(&app, Method::POST, "/admin/accounts",
            json!({"email":"work-route@example.invalid","setup_token":"synthetic-work","auto_telemetry":false})).await;
        assert!(status.is_success());
        let id = created["id"].as_i64().unwrap();
        let queue = accounts.get_or_create_queue(id, 3).await;
        let held = queue
            .acquire(Duration::from_secs(1), 2)
            .await
            .unwrap()
            .with_work_admission(accounts.work_controls.admit(id).await.unwrap());
        let (status, saved) = account_admin_json(
            &app,
            Method::PUT,
            &format!("/admin/accounts/{id}/work-control"),
            json!({"api_accepting":false,"expected_revision":0}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(saved["admitted_requests"], 1);
        assert_eq!(saved["work_enabled"], true);
        assert!(accounts.work_controls.admit(id).await.is_err());
        let (_, account) = account_admin_json(
            &app,
            Method::GET,
            &format!("/admin/accounts/{id}"),
            Value::Null,
        )
        .await;
        assert_eq!(account["status"], "active");
        assert_eq!(account["setup_token"], "synthetic-work");
        assert_eq!(account["work_control"]["api_accepting"], false);
        assert_eq!(queue.runtime_gate.snapshot()["active"], 1);
        drop(held);
        assert_eq!(
            accounts
                .work_controls
                .snapshot(id)
                .await
                .unwrap()
                .admitted_requests,
            0
        );
    }

    /// 账号列表随刷新返回本地用量，不把读取转换成主动额度查询。
    /// @return 无；窗口字段缺失、读取失败或主动查询污染时间时测试失败。
    #[tokio::test]
    async fn accounts_list_exposes_both_usage_windows_without_triggering_usage_refresh() {
        let (app, _) = test_router_with_gateway().await;
        let response=app.clone().oneshot(Request::builder().method(Method::POST).uri("/admin/accounts")
            .header(header::AUTHORIZATION,"Bearer admin").header(header::CONTENT_TYPE,"application/json")
            .body(Body::from(serde_json::json!({"email":"usage@example.invalid","setup_token":"synthetic-setup","auto_telemetry":false,"auto_poll_usage":false}).to_string())).unwrap()).await.unwrap();
        assert!(response.status().is_success());
        for _ in 0..2 {
            let response = app
                .clone()
                .oneshot(
                    Request::builder()
                        .uri("/admin/accounts")
                        .header(header::AUTHORIZATION, "Bearer admin")
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(response.status(), StatusCode::OK);
            let value: serde_json::Value = serde_json::from_slice(
                &body::to_bytes(response.into_body(), 1024 * 1024)
                    .await
                    .unwrap(),
            )
            .unwrap();
            let usage = &value["data"][0]["request_usage"];
            assert!(usage["recorded_since"].is_string());
            for key in ["five_hour", "seven_day"] {
                assert_eq!(usage[key]["requests"], 0);
                assert_eq!(usage[key]["basis"], "rolling");
                assert!(usage[key]["estimated_total_cost_usd"].is_null());
            }
            assert!(value["data"][0]["usage_fetched_at"].is_null());
        }
    }

    /// 反重力账号列表和详情复用实际网关槽位、RPM、评分和模型组额度。@return 无。
    #[tokio::test]
    async fn agy_account_views_report_live_capacity() {
        let (app, gateway, _, pool, service) = test_router_with_scheduling(true).await;
        let (status, saved) = account_admin_json(
            &app,
            Method::POST,
            "/admin/accounts",
            json!({"email":"agy-capacity@example.invalid","setup_token":"synthetic","rpm_limit":2}),
        )
        .await;
        assert!(status.is_success());
        let id = saved["id"].as_i64().unwrap();
        sqlx::query("UPDATE accounts SET platform='antigravity',auth_type='oauth' WHERE id=$1")
            .bind(id)
            .execute(&pool)
            .await
            .unwrap();
        sqlx::query("INSERT INTO account_credential_states(account_id,generation,phase,updated_at_ms) VALUES($1,1,'ready',0)")
            .bind(id).execute(&pool).await.unwrap();
        let reset = Utc::now() + ChronoDuration::hours(1);
        let week_reset = Utc::now() + ChronoDuration::days(2);
        let usage = json!({"platform_quota": {"groups": {
            "observed_at_ms": Utc::now().timestamp_millis(),
            "items": [
                {"name": "Gemini Models", "windows": [
                    {"id": "gemini-5h", "period": "5h", "remaining_fraction": 0, "reset_at": reset},
                    {"id": "gemini-weekly", "period": "weekly", "remaining_amount": 0, "reset_at": week_reset}
                ]},
                {"name": "Claude and GPT models", "windows": [
                    {"id": "3p-5h", "period": "5h", "remaining_fraction": 0.2, "reset_at": reset},
                    {"id": "3p-weekly", "period": "weekly", "remaining_fraction": 0,
                     "reset_at": Utc::now() - ChronoDuration::hours(1)}
                ]}
            ]
        }}});
        sqlx::query("UPDATE accounts SET usage_data=$1 WHERE id=$2")
            .bind(usage.to_string())
            .bind(id)
            .execute(&pool)
            .await
            .unwrap();
        let path = format!("/admin/accounts/{id}");
        let (status, saved) = account_admin_json(
            &app,
            Method::PUT,
            &path,
            json!({"five_hour_usage_limit_percent":80,"seven_day_usage_limit_percent":90}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(saved["five_hour_usage_limit_percent"], 80);
        assert_eq!(saved["seven_day_usage_limit_percent"], 90);
        for invalid in [
            json!({"five_hour_usage_limit_percent":101}),
            json!({"seven_day_usage_limit_percent":-1}),
            json!({"five_hour_usage_limit_percent":2.5}),
            json!({"auto_poll_usage":false}),
        ] {
            assert_eq!(
                account_admin_json(&app, Method::PUT, &path, invalid)
                    .await
                    .0,
                StatusCode::BAD_REQUEST,
            );
        }
        let account = service.get_account(id).await.unwrap();
        let queue = service.get_or_create_queue(id, account.concurrency).await;
        let _held = queue.acquire(Duration::from_secs(1), 2).await.unwrap();
        let scheduler = service.scheduler().unwrap();
        let config = SchedulingConfig {
            reset_weight: 2.0,
            ..scheduler.config()
        };
        scheduler.apply_config(config.clone());
        let request =
            service.begin_agy_scheduling(Some(&"a".repeat(64)), "gemini-synthetic", false);
        request.selected(&account, None);
        request.admit(&account).await.unwrap().submitted();
        let next_send_at = scheduler.store.next_send(id, 30_000).await.unwrap();
        for (model, tokens, cost) in [("gemini-synthetic", 10, 0.03), ("gpt-synthetic", 20, 0.06)] {
            gateway
                .usage_store()
                .record(&UsageRecord {
                    record_id: model.into(),
                    account_id: id,
                    started_at: Utc::now() - ChronoDuration::seconds(1),
                    model: model.into(),
                    usage: MessageUsage {
                        input_tokens: tokens,
                        ..MessageUsage::default()
                    },
                    cost_usd: Some(cost),
                    partial: false,
                })
                .await
                .unwrap();
        }
        let (status, listed) = account_admin_json(
            &app,
            Method::GET,
            "/admin/accounts?platform=antigravity",
            Value::Null,
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let (status, detail) = account_admin_json(&app, Method::GET, &path, Value::Null).await;
        assert_eq!(status, StatusCode::OK);
        for view in [&listed["data"][0], &detail] {
            assert_eq!(view["current_concurrency"].as_f64(), Some(1.0));
            assert_eq!(view["active_requests"], 1);
            assert_eq!(view["queued_requests"], 0);
            assert_eq!(view["rpm_current"], 1);
            assert_eq!(view["agy_request_usage"]["seven_day"]["requests"], 0);
            assert_eq!(
                view["agy_quota_exhaustion"],
                json!({"gemini_until": week_reset})
            );
        }
        let scheduling_path = format!("{path}/scheduling");
        let (status, scheduling) =
            account_admin_json(&app, Method::GET, &scheduling_path, Value::Null).await;
        assert_eq!(status, StatusCode::OK);
        for (summary, view) in [
            (&listed["data"][0]["v3_scheduling"], &listed["data"][0]),
            (&detail["v3_scheduling"], &detail),
            (&scheduling["summary"], &scheduling),
        ] {
            assert_eq!(summary["bound_sessions"], 1);
            assert_eq!(summary["submissions_last_60s"], 1);
            assert_eq!(summary["next_send_at_ms"], next_send_at);
            assert_eq!(summary["config"]["weights"][1], config.weights[1]);
            assert_eq!(summary["config"]["reset_weight"], 2.0);
            let groups = &summary["groups"];
            assert_eq!(groups["gemini"]["capacity"]["reason"], "quota_exhausted");
            assert_eq!(groups["gemini"]["quota_exhausted"], true);
            assert_eq!(
                groups["claude_gpt"]["capacity"]["reason"],
                "usage_limit_reached"
            );
            assert_eq!(
                groups["claude_gpt"]["factors"]["quota_state"],
                "reset_pending"
            );
            assert_eq!(summary["capacity"]["reason"], "quota_exhausted");
            let usage = &view["agy_group_request_usage"];
            assert_eq!(usage["gemini"]["five_hour"]["requests"], 1);
            assert_eq!(usage["gemini"]["five_hour"]["tokens"], 10);
            assert_eq!(usage["gemini"]["seven_day"]["cost_usd"], 0.03);
            assert_eq!(
                usage["gemini"]["seven_day"]["estimated_total_cost_usd"],
                0.03
            );
            assert_eq!(usage["claude_gpt"]["seven_day"]["tokens"], 20);
            assert_eq!(usage["claude_gpt"]["seven_day"]["basis"], "rolling");
        }

        sqlx::query("DROP TABLE usage_records")
            .execute(&pool)
            .await
            .unwrap();
        let (status, listed) = account_admin_json(
            &app,
            Method::GET,
            "/admin/accounts?platform=antigravity",
            Value::Null,
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert!(listed["data"][0]["agy_group_request_usage"].is_null());
        assert_eq!(listed["data"][0]["v3_scheduling"]["bound_sessions"], 1);
    }

    /// 端到端验证 POST /admin/accounts/:id/usage-anchor 校验边界，以及列表/详情/调度三处 GET 对 CC 与 AGY 均返回重锚统计。@return 无。
    #[tokio::test]
    async fn usage_anchor_endpoint_and_three_get_routes_expose_cc_and_agy_anchors() {
        let (app, gateway, _, pool, _) = test_router_with_scheduling(true).await;

        // 1. 创建 CC 账号与 AGY 账号。
        let (status, cc_created) = account_admin_json(
            &app,
            Method::POST,
            "/admin/accounts",
            json!({"email":"cc-anchor@example.invalid","setup_token":"synthetic"}),
        )
        .await;
        assert_eq!(status, StatusCode::CREATED);
        let cc_id = cc_created["id"].as_i64().unwrap();

        let (status, agy_created) = account_admin_json(
            &app,
            Method::POST,
            "/admin/accounts",
            json!({"email":"agy-anchor@example.invalid","setup_token":"synthetic"}),
        )
        .await;
        assert_eq!(status, StatusCode::CREATED);
        let agy_id = agy_created["id"].as_i64().unwrap();
        sqlx::query("UPDATE accounts SET platform='antigravity',auth_type='oauth' WHERE id=$1")
            .bind(agy_id)
            .execute(&pool)
            .await
            .unwrap();
        sqlx::query("INSERT INTO account_credential_states(account_id,generation,phase,updated_at_ms) VALUES($1,1,'ready',0)")
            .bind(agy_id)
            .execute(&pool)
            .await
            .unwrap();

        let now = Utc::now();
        let obs = now - ChronoDuration::minutes(10);
        let week_reset = now + ChronoDuration::days(4);
        let cc_usage = json!({
            "seven_day": {
                "utilization": 8.4,
                "resets_at": week_reset.to_rfc3339()
            },
            "five_hour": {
                "utilization": 10.0,
                "resets_at": (now - ChronoDuration::minutes(5)).to_rfc3339()
            }
        });
        let fixed_fetched = obs.to_rfc3339();
        sqlx::query("UPDATE accounts SET usage_data=$1, usage_fetched_at=$2 WHERE id=$3")
            .bind(cc_usage.to_string())
            .bind(&fixed_fetched)
            .bind(cc_id)
            .execute(&pool)
            .await
            .unwrap();

        let agy_usage = json!({
            "platform": "antigravity",
            "platform_quota": {
                "checked_at_ms": obs.timestamp_millis(),
                "status": "ok",
                "groups": {
                    "observed_at_ms": obs.timestamp_millis(),
                    "items": [
                        {
                            "name": "Gemini Models",
                            "windows": [
                                {"id": "gemini-weekly", "period": "weekly", "remaining_fraction": 0.916, "reset_at": week_reset.to_rfc3339()},
                                {"id": "gemini-5h", "period": "5h", "reset_at": (now + ChronoDuration::hours(2)).to_rfc3339()}
                            ]
                        }
                    ]
                }
            }
        });
        sqlx::query("UPDATE accounts SET usage_data=$1, usage_fetched_at=$2 WHERE id=$3")
            .bind(agy_usage.to_string())
            .bind(&fixed_fetched)
            .bind(agy_id)
            .execute(&pool)
            .await
            .unwrap();

        // 写入重置前的历史账本，验证重锚不删除记录且立即排除旧费用。
        for (aid, model) in [(cc_id, "claude-sonnet-5"), (agy_id, "gemini-4-neon")] {
            gateway
                .usage_store()
                .record(&UsageRecord {
                    record_id: format!("pre-reset-{aid}"),
                    account_id: aid,
                    started_at: now - ChronoDuration::days(2),
                    model: model.into(),
                    usage: MessageUsage {
                        input_tokens: 1000,
                        ..MessageUsage::default()
                    },
                    cost_usd: Some(500.0),
                    partial: false,
                })
                .await
                .unwrap();
        }

        // 2. 校验错误边界：无效窗口 / 平台不匹配 / 过期窗口 / 缺占用率 / 不存在账号。
        assert_eq!(
            account_admin_json(&app, Method::POST, "/admin/accounts/999999/usage-anchor", json!({"window":"seven_day"})).await.0,
            StatusCode::NOT_FOUND
        );
        for (aid, win) in [
            (cc_id, "invalid"),
            (cc_id, "gemini-weekly"),
            (cc_id, "five_hour"), // 已过期
            (agy_id, "seven_day"),
            (agy_id, "gemini-5h"), // 缺 remaining_fraction 与 remaining_amount
        ] {
            let (code, _) = account_admin_json(
                &app,
                Method::POST,
                &format!("/admin/accounts/{aid}/usage-anchor"),
                json!({"window": win}),
            )
            .await;
            assert_eq!(code, StatusCode::BAD_REQUEST, "aid={aid}, win={win}");
        }

        // 3. 合法重锚 + 重复调用幂等。
        for _ in 0..2 {
            let (code, body) = account_admin_json(
                &app,
                Method::POST,
                &format!("/admin/accounts/{cc_id}/usage-anchor"),
                json!({"window": "seven_day"}),
            )
            .await;
            assert_eq!(code, StatusCode::OK);
            assert_eq!(body["status"], "ok");

            let (code, body) = account_admin_json(
                &app,
                Method::POST,
                &format!("/admin/accounts/{agy_id}/usage-anchor"),
                json!({"window": "gemini-weekly"}),
            )
            .await;
            assert_eq!(code, StatusCode::OK);
            assert_eq!(body["status"], "ok");
        }

        // 原始账本零删除。
        let record_count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM usage_records")
            .fetch_one(&pool)
            .await
            .unwrap();
        assert_eq!(record_count, 2);

        // 4. 校验三处 GET 接口均返回 CC request_usage 与 AGY agy_group_request_usage 锚点字段。
        let (s1, cc_list) = account_admin_json(&app, Method::GET, "/admin/accounts?platform=claude_code", Value::Null).await;
        let (s2, cc_detail) = account_admin_json(&app, Method::GET, &format!("/admin/accounts/{cc_id}"), Value::Null).await;
        let (s3, cc_sched) = account_admin_json(&app, Method::GET, &format!("/admin/accounts/{cc_id}/scheduling"), Value::Null).await;
        assert_eq!((s1, s2, s3), (StatusCode::OK, StatusCode::OK, StatusCode::OK));
        for view in [&cc_list["data"][0], &cc_detail, &cc_sched] {
            let w = &view["request_usage"]["seven_day"];
            assert_eq!(w["basis"], "quota");
            assert_eq!(w["requests"], 0);
            assert_eq!(w["cost_usd"], 0.0);
            assert!(w["estimated_total_cost_usd"].is_null());
            assert_eq!(w["anchor_reason"], "manual");
            assert!(w["anchor_started_at"].is_string());
            assert!((w["anchor_base_used_pct"].as_f64().unwrap() - 8.4).abs() < 1e-6);
        }

        let (s4, agy_list) = account_admin_json(&app, Method::GET, "/admin/accounts?platform=antigravity", Value::Null).await;
        let (s5, agy_detail) = account_admin_json(&app, Method::GET, &format!("/admin/accounts/{agy_id}"), Value::Null).await;
        let (s6, agy_sched) = account_admin_json(&app, Method::GET, &format!("/admin/accounts/{agy_id}/scheduling"), Value::Null).await;
        assert_eq!((s4, s5, s6), (StatusCode::OK, StatusCode::OK, StatusCode::OK));
        for view in [&agy_list["data"][0], &agy_detail, &agy_sched] {
            let w = &view["agy_group_request_usage"]["gemini"]["seven_day"];
            assert_eq!(w["basis"], "quota");
            assert_eq!(w["requests"], 0);
            assert_eq!(w["cost_usd"], 0.0);
            assert!(w["estimated_total_cost_usd"].is_null());
            assert_eq!(w["anchor_reason"], "manual");
            assert!(w["anchor_started_at"].is_string());
            assert!((w["anchor_base_used_pct"].as_f64().unwrap() - 8.4).abs() < 1e-6);
        }
    }

    /// 旧 AGY 值经统一动作读回，两账号各自保存，位置更新只写入同一个持久字段。@return 无。
    #[tokio::test]
    async fn agy_client_system_prompt_policy_preserves_legacy_values_and_other_options() {
        let (app, _, _, pool, service) = test_router_with_scheduling(true).await;
        let mut ids = Vec::new();
        for legacy in [false, true] {
            let (status, saved) = account_admin_json(
                &app,
                Method::POST,
                "/admin/accounts",
                json!({"email":format!("agy-{legacy}@example.invalid"),"setup_token":"synthetic"}),
            )
            .await;
            assert_eq!(status, StatusCode::CREATED);
            let id = saved["id"].as_i64().unwrap();
            sqlx::query(
                "UPDATE accounts SET platform='antigravity',auth_type='oauth',
                 agy_system_prompt_as_user_reminder=$2,agy_system_prompt_homoglyph_enabled=1,
                 agy_gif_frames_enabled=1,agy_disable_safety_filtering=1 WHERE id=$1",
            )
            .bind(id)
            .bind(i32::from(legacy))
            .execute(&pool)
            .await
            .unwrap();
            sqlx::query("INSERT INTO account_credential_states(account_id,generation,phase,updated_at_ms) VALUES($1,1,'ready',0)")
                .bind(id).execute(&pool).await.unwrap();
            let (status, detail) = account_admin_json(
                &app,
                Method::GET,
                &format!("/admin/accounts/{id}"),
                Value::Null,
            )
            .await;
            assert_eq!(status, StatusCode::OK);
            let expected = if legacy {
                "user_reminder"
            } else {
                "independent"
            };
            assert_eq!(detail["client_system_prompt_policy"], expected);
            assert!(detail.get("agy_v2_preserve_client_context").is_none());
            let path = format!("/admin/accounts/{id}");
            for ignore in [false, true] {
                sqlx::query("UPDATE accounts SET ignore_client_system_prompt=$1 WHERE id=$2")
                    .bind(i32::from(ignore))
                    .bind(id)
                    .execute(&pool)
                    .await
                    .unwrap();
                let (status, saved) = account_admin_json(
                    &app,
                    Method::PUT,
                    &path,
                    json!({"client_system_prompt_policy":"native_with_extensions",
                        "agy_system_prompt_as_user_reminder":!legacy}),
                )
                .await;
                assert_eq!(status, StatusCode::OK);
                assert_eq!(
                    saved["client_system_prompt_policy"],
                    "native_with_extensions"
                );
                assert!(saved.get("agy_v2_preserve_client_context").is_none());
                let original = service.get_account(id).await.unwrap();
                assert!(original.agy_v2_preserve_client_context);
                assert_eq!(original.agy_system_prompt_as_user_reminder, legacy);
                assert_eq!(original.ignore_client_system_prompt, ignore);
                let (status, _) = account_admin_json(
                    &app,
                    Method::PUT,
                    &path,
                    json!({"agy_v2_preserve_client_context":false}),
                )
                .await;
                assert_eq!(status, StatusCode::BAD_REQUEST);
                let (status, _) =
                    account_admin_json(&app, Method::PUT, &path, json!({"priority":31})).await;
                assert_eq!(status, StatusCode::OK);
                let (_, detail) = account_admin_json(&app, Method::GET, &path, Value::Null).await;
                assert_eq!(
                    detail["client_system_prompt_policy"],
                    "native_with_extensions"
                );
                let (status, saved) = account_admin_json(
                    &app,
                    Method::PUT,
                    &path,
                    json!({"client_system_prompt_policy":expected}),
                )
                .await;
                assert_eq!(status, StatusCode::OK);
                assert_eq!(saved["client_system_prompt_policy"], expected);
                assert!(
                    !service
                        .get_account(id)
                        .await
                        .unwrap()
                        .agy_v2_preserve_client_context
                );
            }
            ids.push(id);
        }

        let path = format!("/admin/accounts/{}", ids[0]);
        let (status, _) = account_admin_json(
            &app,
            Method::PUT,
            &path,
            json!({"client_system_prompt_policy":"unsupported"}),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        let (status, saved) = account_admin_json(
            &app, Method::PUT, &path, json!({
                "client_system_prompt_policy":"user_reminder","agy_system_prompt_as_user_reminder":false
            }),
        ).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(saved["client_system_prompt_policy"], "user_reminder");

        let (status, saved) = account_admin_json(
            &app,
            Method::PUT,
            &format!("/admin/accounts/{}", ids[1]),
            json!({"agy_system_prompt_as_user_reminder":false}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(saved["client_system_prompt_policy"], "independent");
        let (status, listed) = account_admin_json(
            &app,
            Method::GET,
            "/admin/accounts?platform=antigravity",
            Value::Null,
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        for (id, reminder) in ids.into_iter().zip([true, false]) {
            let account = service.get_account(id).await.unwrap();
            assert_eq!(account.agy_system_prompt_as_user_reminder, reminder);
            assert!(account.agy_system_prompt_homoglyph_enabled);
            assert!(account.agy_gif_frames_enabled);
            assert!(account.agy_disable_safety_filtering);
            let view = listed["data"]
                .as_array()
                .unwrap()
                .iter()
                .find(|row| row["id"] == id)
                .unwrap();
            let expected = if reminder {
                "user_reminder"
            } else {
                "independent"
            };
            assert_eq!(view["client_system_prompt_policy"], expected);
        }
        for action in ["independent", "native_with_extensions"] {
            let (status, _) = account_admin_json(
                &app, Method::POST, "/admin/accounts",
                json!({"email":"cc-policy@example.invalid","setup_token":"synthetic","client_system_prompt_policy":action}),
            ).await;
            assert_eq!(status, StatusCode::BAD_REQUEST);
        }
    }

    /// AGY 自动压缩阈值按账号独立保存、规范化与回读，非法写法和非 AGY 账号受控拒绝。@return 无。
    #[tokio::test]
    async fn agy_auto_compact_override_is_an_independent_account_setting() {
        let (app, _, _, pool, service) = test_router_with_scheduling(true).await;
        let mut ids = Vec::new();
        for index in 0..2 {
            let (status, saved) = account_admin_json(
                &app,
                Method::POST,
                "/admin/accounts",
                json!({"email":format!("agy-compact-{index}@example.invalid"),"setup_token":"synthetic"}),
            )
            .await;
            assert_eq!(status, StatusCode::CREATED);
            let id = saved["id"].as_i64().unwrap();
            assert!(saved.get("agy_auto_compact_override").is_none());
            sqlx::query("UPDATE accounts SET platform='antigravity',auth_type='oauth' WHERE id=$1")
                .bind(id)
                .execute(&pool)
                .await
                .unwrap();
            sqlx::query("INSERT INTO account_credential_states(account_id,generation,phase,updated_at_ms) VALUES($1,1,'ready',0)")
                .bind(id).execute(&pool).await.unwrap();
            ids.push(id);
        }
        // 两个账号各自保存，简写单位统一大写，首尾空白去除。
        for (id, input, expected) in [(ids[0], "800k", "800K"), (ids[1], " 90% ", "90%")] {
            let (status, saved) = account_admin_json(
                &app,
                Method::PUT,
                &format!("/admin/accounts/{id}"),
                json!({"agy_auto_compact_override":input}),
            )
            .await;
            assert_eq!(status, StatusCode::OK);
            assert_eq!(saved["agy_auto_compact_override"], expected);
        }
        let first = format!("/admin/accounts/{}", ids[0]);
        for invalid in [
            json!("0"),
            json!("120%"),
            json!("abc"),
            json!("0K"),
            json!("123456789"),
            json!(true),
        ] {
            let (status, _) = account_admin_json(
                &app,
                Method::PUT,
                &first,
                json!({"agy_auto_compact_override":invalid}),
            )
            .await;
            assert_eq!(status, StatusCode::BAD_REQUEST, "{invalid}");
        }
        // 局部更新其他字段时保留原阈值。
        let (status, saved) = account_admin_json(
            &app,
            Method::PUT,
            &first,
            json!({"name":"已编辑","agy_progress_prompt":"system"}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(saved["agy_auto_compact_override"], "800K");
        // 清空即恢复原厂默认。
        let (status, saved) = account_admin_json(
            &app,
            Method::PUT,
            &format!("/admin/accounts/{}", ids[1]),
            json!({"agy_auto_compact_override":""}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(saved["agy_auto_compact_override"], "");
        let (status, detail) = account_admin_json(&app, Method::GET, &first, Value::Null).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(detail["agy_auto_compact_override"], "800K");
        let (status, listed) = account_admin_json(
            &app,
            Method::GET,
            "/admin/accounts?platform=antigravity",
            Value::Null,
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        for (id, expected) in ids.iter().zip(["800K", ""]) {
            let account = service.get_account(*id).await.unwrap();
            assert_eq!(account.agy_auto_compact_override, expected);
            let rows = listed["data"].as_array().unwrap();
            assert!(
                rows.iter().any(|row| {
                    row["id"] == *id && row["agy_auto_compact_override"] == expected
                })
            );
        }
        // Claude 账号不接受也不展示该设置。
        let (status, _) = account_admin_json(
            &app,
            Method::POST,
            "/admin/accounts",
            json!({"email":"cc-compact@example.invalid","setup_token":"synthetic","agy_auto_compact_override":"800K"}),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        let (status, claude) = account_admin_json(
            &app,
            Method::POST,
            "/admin/accounts",
            json!({"email":"cc-compact-plain@example.invalid","setup_token":"synthetic"}),
        )
        .await;
        assert_eq!(status, StatusCode::CREATED);
        let (status, _) = account_admin_json(
            &app,
            Method::PUT,
            &format!("/admin/accounts/{}", claude["id"]),
            json!({"agy_auto_compact_override":"800K"}),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
    }

    /// 新建 AGY 账号省略自动压缩阈值时默认落库 100%，显式传空串或自定义值时如实保存。@return 无。
    #[tokio::test]
    async fn agy_create_account_defaults_auto_compact_to_100_and_allows_explicit_blank() {
        use axum::{Json, routing::post};
        const CHILD_ENV: &str = "FLOWER_TEST_AGY_CREATE_DEFAULT_COMPACT_CHILD";
        if std::env::var_os(CHILD_ENV).is_none() {
            let output = std::process::Command::new(std::env::current_exe().unwrap())
                .arg("--exact")
                .arg("handler::router::tests::agy_create_account_defaults_auto_compact_to_100_and_allows_explicit_blank")
                .arg("--nocapture")
                .env(CHILD_ENV, "1")
                .output()
                .expect("启动子进程失败");
            assert!(
                output.status.success(),
                "子进程失败:\nstdout={}\nstderr={}",
                String::from_utf8_lossy(&output.stdout),
                String::from_utf8_lossy(&output.stderr)
            );
            return;
        }
        let mock_runtime = Router::new()
            .route(
                "/internal/v3/agy-auth/verify",
                post(|Json(body): Json<Value>| async move {
                    let doc = body["document"].clone();
                    let email = doc["id_token_email"]
                        .as_str()
                        .unwrap_or("agy-default@example.invalid")
                        .to_string();
                    (
                        StatusCode::OK,
                        Json(json!({
                            "email_address": email,
                            "proxy_url": body["proxy_url"],
                            "document": doc,
                            "capabilities": {
                                "source": "agy:1.5.20:native",
                                "observed_at_ms": 1_700_000_000_000_i64,
                                "models": ["gemini-3-pro"],
                                "model_mappings": {"gemini-3-pro": 36},
                                "model_mapping_status": "observed"
                            }
                        })),
                    )
                }),
            )
            .fallback(|| async { (StatusCode::OK, Json(json!({"ok": true}))) });
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let _ = axum::serve(listener, mock_runtime).await;
        });
        // 测试已隔离于独立子进程，设置编排桩地址不与其他测试并发冲突。
        unsafe {
            std::env::set_var("V3_RUNTIME_URL", format!("http://{addr}"));
            std::env::set_var("V3_INTERNAL_TOKEN", "synthetic-agy-create-default-token-123456");
        }
        let (app, _, _, _, service) = test_router_with_scheduling(true).await;

        let cases = [
            ("agy-default@example.invalid", None, "100%"),
            ("agy-native@example.invalid", Some(""), ""),
            ("agy-custom@example.invalid", Some("750k"), "750K"),
        ];
        for (email, override_val, expected) in cases {
            let mut payload = json!({
                "platform": "antigravity",
                "auth_type": "oauth",
                "email": email,
                "access_token": "synthetic-at",
                "refresh_token": "synthetic-rt",
                "expires_at": 4_102_444_800_000_i64
            });
            if let Some(val) = override_val {
                payload["agy_auto_compact_override"] = json!(val);
            }
            let (status, saved) =
                account_admin_json(&app, Method::POST, "/admin/accounts", payload).await;
            assert_eq!(status, StatusCode::CREATED, "email={email} saved={saved}");
            assert_eq!(saved["agy_auto_compact_override"], expected);
            let stored = service
                .get_account(saved["id"].as_i64().unwrap())
                .await
                .unwrap();
            assert_eq!(stored.agy_auto_compact_override, expected);
        }
        server.abort();
    }

    /// AGY 子代理提示按平台隔离，与客户端系统词和进度提示独立保存。@return 无。
    #[tokio::test]
    async fn agy_subagent_prompt_is_an_independent_account_setting() {
        let (app, _, _, pool, _) = test_router_with_scheduling(true).await;
        let path = "/admin/accounts";
        let base = json!({"email":"subagent-agy@example.invalid","setup_token":"synthetic"});
        let (status, _) = account_admin_json(&app, Method::POST, path,
            json!({"email":"subagent-agy@example.invalid","setup_token":"synthetic","agy_subagent_prompt":"off"})).await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        let (status, created) = account_admin_json(&app, Method::POST, path, base).await;
        assert_eq!(status, StatusCode::CREATED);
        let id = created["id"].as_i64().unwrap();
        let detail_path = format!("{path}/{id}");
        let (status, _) = account_admin_json(
            &app,
            Method::PUT,
            &detail_path,
            json!({"agy_subagent_prompt":"system"}),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        let (_, detail) = account_admin_json(&app, Method::GET, &detail_path, Value::Null).await;
        let (_, listed) = account_admin_json(&app, Method::GET, path, Value::Null).await;
        assert!(detail.get("agy_subagent_prompt").is_none());
        assert!(listed["data"][0].get("agy_subagent_prompt").is_none());

        // 预置已完成原生凭据核验的账号，管理更新走原校验和局部持久化入口。
        sqlx::query("UPDATE accounts SET platform='antigravity',auth_type='oauth' WHERE id=$1")
            .bind(id)
            .execute(&pool)
            .await
            .unwrap();
        sqlx::query("INSERT INTO account_credential_states(account_id,generation,phase,updated_at_ms) VALUES($1,1,'ready',0)")
            .bind(id).execute(&pool).await.unwrap();
        let (status, saved) = account_admin_json(
            &app,
            Method::PUT,
            &detail_path,
            json!({"agy_progress_prompt":"system","client_system_prompt_policy":"ignore"}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(saved["agy_subagent_prompt"], "off");
        for placement in ["system", "off", "user_reminder"] {
            let (status, saved) = account_admin_json(
                &app,
                Method::PUT,
                &detail_path,
                json!({"agy_subagent_prompt":placement}),
            )
            .await;
            assert_eq!(status, StatusCode::OK);
            assert_eq!(saved["agy_subagent_prompt"], placement);
            assert_eq!(saved["agy_progress_prompt"], "system");
            assert_eq!(saved["client_system_prompt_policy"], "ignore");
        }
        for invalid in [json!(true), json!("unknown")] {
            let (status, _) = account_admin_json(
                &app,
                Method::PUT,
                &detail_path,
                json!({"agy_subagent_prompt":invalid}),
            )
            .await;
            assert_eq!(status, StatusCode::BAD_REQUEST);
            let (status, _) = account_admin_json(&app, Method::POST, path,
                json!({"platform":"antigravity","auth_type":"oauth","email":"invalid@example.invalid","agy_subagent_prompt":invalid})).await;
            assert!(matches!(
                status,
                StatusCode::BAD_REQUEST | StatusCode::UNPROCESSABLE_ENTITY
            ));
        }
        let (_, detail) = account_admin_json(&app, Method::GET, &detail_path, Value::Null).await;
        let (status, listed) = account_admin_json(
            &app,
            Method::GET,
            "/admin/accounts?platform=antigravity",
            Value::Null,
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(detail["agy_subagent_prompt"], "user_reminder");
        assert_eq!(listed["data"][0]["agy_subagent_prompt"], "user_reminder");
    }

    /// CC 子代理提示在创建、局部保存和普通资料修改后保留独立位置。@return 无。
    #[tokio::test]
    async fn claude_subagent_prompt_is_an_independent_account_setting() {
        let (app, _, _, _, _) = test_router_with_scheduling(true).await;
        let (status, created) = account_admin_json(
            &app,
            Method::POST,
            "/admin/accounts",
            json!({"email":"subagent@example.invalid","setup_token":"synthetic","claude_subagent_prompt":"user_reminder"}),
        )
        .await;
        assert_eq!(status, StatusCode::CREATED);
        assert_eq!(created["claude_subagent_prompt"], "user_reminder");
        let id = created["id"].as_i64().unwrap();
        let path = format!("/admin/accounts/{id}");
        for value in [json!("system"), json!("off"), json!("user_reminder")] {
            let (status, saved) = account_admin_json(
                &app,
                Method::PUT,
                &path,
                json!({"claude_subagent_prompt":value}),
            )
            .await;
            assert_eq!(status, StatusCode::OK);
            assert_eq!(saved["claude_subagent_prompt"], value);
        }
        let (status, _) = account_admin_json(
            &app,
            Method::PUT,
            &path,
            json!({"claude_subagent_prompt":true}),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        let (status, saved) = account_admin_json(
            &app,
            Method::PUT,
            &path,
            json!({"name":"已编辑","client_system_prompt_policy":"ignore"}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(saved["client_system_prompt_policy"], "ignore");
        assert_eq!(saved["claude_subagent_prompt"], "user_reminder");
        let (status, detail) = account_admin_json(&app, Method::GET, &path, Value::Null).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(detail["claude_subagent_prompt"], "user_reminder");
        let (status, list) =
            account_admin_json(&app, Method::GET, "/admin/accounts", Value::Null).await;
        assert_eq!(status, StatusCode::OK);
        assert!(
            list["data"].as_array().unwrap().iter().any(|account|
                account["id"] == id && account["claude_subagent_prompt"] == "user_reminder")
        );
    }

    /// V1 新建、编辑和重新读取均按已保存的覆盖项回报。@return 无。
    #[tokio::test]
    async fn native293_saves_and_reports_client_system_prompt_policy() {
        let (app, _, _, _, service) = test_router_with_scheduling(true).await;
        let (status, created) = account_admin_json(
            &app,
            Method::POST,
            "/admin/accounts",
            json!({"email":"native-v1@example.invalid","setup_token":"synthetic","request_backend":"native293"}),
        )
        .await;
        assert_eq!(status, StatusCode::CREATED);
        assert_eq!(created["client_system_prompt_policy"], "replace");
        let id = created["id"].as_i64().unwrap();
        let path = format!("/admin/accounts/{id}");
        for action in ["append", "independent"] {
            let (status, _) = account_admin_json(
                &app,
                Method::PUT,
                &path,
                json!({"client_system_prompt_policy":action}),
            )
            .await;
            assert_eq!(status, StatusCode::BAD_REQUEST);
        }
        let (status, saved) = account_admin_json(
            &app,
            Method::PUT,
            &path,
            json!({"client_system_prompt_policy":"user_reminder"}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(saved["client_system_prompt_policy"], "user_reminder");
        let (status, saved) = account_admin_json(
            &app,
            Method::PUT,
            &path,
            json!({"client_system_prompt_policy":"ignore"}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(saved["client_system_prompt_policy"], "ignore");
        assert!(service.get_account(id).await.unwrap().native_system_prompt_as_user_reminder);
        let (status, saved) =
            account_admin_json(&app, Method::PUT, &path, json!({"name":"已编辑的 V1"})).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(saved["client_system_prompt_policy"], "ignore");
        let (status, detail) = account_admin_json(&app, Method::GET, &path, Value::Null).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(detail["client_system_prompt_policy"], "ignore");
        assert_eq!(detail["name"], "已编辑的 V1");
        let (status, list) =
            account_admin_json(&app, Method::GET, "/admin/accounts", Value::Null).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(list["data"][0]["client_system_prompt_policy"], "ignore");
        let (status, saved) = account_admin_json(
            &app,
            Method::PUT,
            &path,
            json!({"client_system_prompt_policy":"replace"}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(saved["client_system_prompt_policy"], "replace");
        assert!(!service.get_account(id).await.unwrap().native_system_prompt_as_user_reminder);
        assert_eq!(
            service.get_account(id).await.unwrap().tui_system_prompt_policy,
            TuiSystemPromptPolicy::Append
        );
        let (status, created) = account_admin_json(
            &app,
            Method::POST,
            "/admin/accounts",
            json!({"email":"native-ignore@example.invalid","setup_token":"synthetic","client_system_prompt_policy":"ignore"}),
        )
        .await;
        assert_eq!(status, StatusCode::CREATED);
        assert_eq!(created["client_system_prompt_policy"], "ignore");
        let id = created["id"].as_i64().unwrap();
        assert!(
            service
                .get_account(id)
                .await
                .unwrap()
                .ignore_client_system_prompt
        );
        let (status, created) = account_admin_json(
            &app,
            Method::POST,
            "/admin/accounts",
            json!({"email":"native-reminder@example.invalid","setup_token":"synthetic","client_system_prompt_policy":"user_reminder"}),
        )
        .await;
        assert_eq!(status, StatusCode::CREATED);
        assert_eq!(created["client_system_prompt_policy"], "user_reminder");
        let path = format!("/admin/accounts/{}", created["id"].as_i64().unwrap());
        let (status, detail) = account_admin_json(&app, Method::GET, &path, Value::Null).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(detail["client_system_prompt_policy"], "user_reminder");
    }

    /// 已验证字段映射必须与精确版本绑定，旧请求观察继续兼容。
    /// @return 无；来源或版本判断异常时测试失败。
    #[test]
    fn cli_identity_sources_require_verified_version() {
        let mut identity = CliIdentityImport {
            device_id: "d".repeat(64),
            environment_id: "a".repeat(32),
            source: "cli:2.1.293:config.userID".into(),
            canonical_env: CanonicalEnvData {
                version: "2.1.293".into(),
                version_base: "2.1.293".into(),
                ..Default::default()
            },
            canonical_prompt: CanonicalPromptEnvData::default(),
            canonical_process: None,
        };
        assert!(identity.has_confirmed_source());
        identity.source = "cli:2.1.354:config.userID".into();
        identity.canonical_env.version = "2.1.354".into();
        identity.canonical_env.version_base = "2.1.354".into();
        assert!(identity.has_confirmed_source());
        identity.canonical_env.version = "2.1.293".into();
        assert!(!identity.has_confirmed_source());
        identity.canonical_env.version = "2.1.354".into();
        identity.canonical_env.version_base = "2.1.293".into();
        assert!(!identity.has_confirmed_source());
        identity.source = "cli:2.1.293:config.userID".into();
        identity.canonical_env.version = "2.1.294".into();
        assert!(!identity.has_confirmed_source());
        identity.canonical_env.version = "2.1.293".into();
        identity.canonical_env.version_base = "2.1.294".into();
        assert!(!identity.has_confirmed_source());
        for source in [
            "cli:2.1.294:config.userID",
            "cli:config.machineID",
            "unknown",
        ] {
            identity.source = source.into();
            assert!(!identity.has_confirmed_source());
        }
        identity.source = "cli:/v1/messages:metadata.user_id.device_id".into();
        assert!(identity.has_confirmed_source());
    }

    /// 普通管理鉴权不能代替受信任 v3 服务证明。
    /// @return 无；未授权导入被接受时测试失败。
    #[tokio::test]
    async fn cli_identity_import_requires_internal_service_proof() {
        let (app, _) = test_router_with_gateway().await;
        let payload = serde_json::json!({
            "email": "synthetic@example.invalid",
            "auth_type": "oauth",
            "access_token": "synthetic-access",
            "refresh_token": "synthetic-refresh",
            "cli_identity": {
                "device_id": "d".repeat(64),
                "environment_id": "a".repeat(32),
                "source": "cli:2.1.293:config.userID",
                "canonical_env": CanonicalEnvData {
                    version: "2.1.293".into(),
                    version_base: "2.1.293".into(),
                    ..Default::default()
                },
                "canonical_prompt": CanonicalPromptEnvData::default(),
            },
        });
        let response = app
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/admin/accounts")
                    .header(header::AUTHORIZATION, "Bearer admin")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(payload.to_string()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn settings_selection_mode_validates_and_hot_reloads_with_default_profile() {
        let (app, gateway) = test_router_with_gateway().await;
        for (payload, status, mode, profile) in [
            (
                serde_json::json!({"claude_code_profile_selection_mode":"invalid", "claude_code_version_profile":"2.1.260"}),
                StatusCode::BAD_REQUEST,
                ClaudeCodeProfileSelectionMode::ClientVersion,
                "2.1.293",
            ),
            (
                serde_json::json!({"claude_code_profile_selection_mode":"account"}),
                StatusCode::OK,
                ClaudeCodeProfileSelectionMode::Account,
                "2.1.293",
            ),
            (
                serde_json::json!({"claude_code_version_profile":"2.1.260"}),
                StatusCode::OK,
                ClaudeCodeProfileSelectionMode::Account,
                "2.1.260",
            ),
            (
                serde_json::json!({"claude_code_profile_selection_mode":"client_version"}),
                StatusCode::OK,
                ClaudeCodeProfileSelectionMode::ClientVersion,
                "2.1.260",
            ),
        ] {
            let response = app
                .clone()
                .oneshot(
                    Request::builder()
                        .method(Method::PUT)
                        .uri("/admin/settings")
                        .header(header::AUTHORIZATION, "Bearer admin")
                        .header(header::CONTENT_TYPE, "application/json")
                        .body(Body::from(payload.to_string()))
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(response.status(), status);
            let config = gateway.profile_selection_config().await;
            assert_eq!(config.mode, mode);
            assert_eq!(config.default_profile.key, profile);
            let account_response = app
                .clone()
                .oneshot(
                    Request::builder()
                        .uri("/admin/accounts")
                        .header(header::AUTHORIZATION, "Bearer admin")
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(account_response.status(), StatusCode::OK);
            let account_bytes = body::to_bytes(account_response.into_body(), usize::MAX)
                .await
                .unwrap();
            let account_list: serde_json::Value = serde_json::from_slice(&account_bytes).unwrap();
            assert_eq!(
                ClaudeCodeProfileSelectionMode::parse(
                    account_list["claude_code_profile_selection_mode"]
                        .as_str()
                        .unwrap()
                )
                .unwrap(),
                mode
            );
            assert_eq!(account_list["claude_code_version_profile"], profile);
            let response = app
                .clone()
                .oneshot(
                    Request::builder()
                        .uri("/admin/settings")
                        .header(header::AUTHORIZATION, "Bearer admin")
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(response.status(), StatusCode::OK);
            let settings: serde_json::Value = serde_json::from_slice(
                &body::to_bytes(response.into_body(), 1024 * 1024)
                    .await
                    .unwrap(),
            )
            .unwrap();
            assert_eq!(settings["claude_code_version_profile"], profile);
            assert_eq!(
                settings["claude_code_profile_selection_mode"],
                if mode == ClaudeCodeProfileSelectionMode::Account {
                    "account"
                } else {
                    "client_version"
                }
            );
        }
    }

    async fn test_router() -> Router {
        test_router_with_gateway().await.0
    }

    #[tokio::test]
    async fn account_backend_defaults_validate_and_obey_busy_gate() {
        let (app, _, _, _, accounts) = test_router_with_scheduling(false).await;
        let request = |method: Method, path: &str, value: serde_json::Value| {
            Request::builder()
                .method(method)
                .uri(path)
                .header(header::AUTHORIZATION, "Bearer admin")
                .header(header::CONTENT_TYPE, "application/json")
                .body(Body::from(value.to_string()))
                .unwrap()
        };
        let first = app.clone().oneshot(request(Method::POST, "/admin/accounts", json!({"email":"native-a@example.test","setup_token":"synthetic","auto_telemetry":false}))).await.unwrap();
        assert_eq!(first.status(), StatusCode::CREATED);
        let first: Account =
            serde_json::from_slice(&body::to_bytes(first.into_body(), usize::MAX).await.unwrap())
                .unwrap();
        assert_eq!(first.request_backend, "native293");
        let second = app.clone().oneshot(request(Method::POST, "/admin/accounts", json!({"email":"native-b@example.test","setup_token":"synthetic","request_backend":"legacy","auto_telemetry":false}))).await.unwrap();
        assert_eq!(second.status(), StatusCode::CREATED);
        let second: Account = serde_json::from_slice(
            &body::to_bytes(second.into_body(), usize::MAX)
                .await
                .unwrap(),
        )
        .unwrap();
        assert_eq!(second.request_backend, "native293");
        let path = format!("/admin/accounts/{}", first.id);
        for backend in [json!("invalid"), json!("legacy"), json!(true)] {
            let response = app
                .clone()
                .oneshot(request(
                    Method::PUT,
                    &path,
                    json!({"request_backend":backend}),
                ))
                .await
                .unwrap();
            assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        }
        let queue = accounts
            .get_or_create_queue(first.id, first.concurrency)
            .await;
        let permit = queue.acquire(Duration::from_secs(1), 2).await.unwrap();
        let response = app
            .clone()
            .oneshot(request(
                Method::PUT,
                &path,
                json!({"request_backend":"native293"}),
            ))
            .await
            .unwrap();
        assert!(!response.status().is_success());
        assert_eq!(
            accounts
                .get_account(first.id)
                .await
                .unwrap()
                .request_backend,
            "native293"
        );
        drop(permit);
        let mut changes = accounts.subscribe_native_changes();
        for backend in ["native293"] {
            let response = app
                .clone()
                .oneshot(request(
                    Method::PUT,
                    &path,
                    json!({"request_backend":backend}),
                ))
                .await
                .unwrap();
            assert_eq!(response.status(), StatusCode::OK);
            assert_eq!(
                accounts
                    .get_account(first.id)
                    .await
                    .unwrap()
                    .request_backend,
                backend
            );
            assert_eq!(
                accounts
                    .get_account(second.id)
                    .await
                    .unwrap()
                    .request_backend,
                "native293"
            );
            let mut wakes = 0;
            while let Ok((id, _, wake)) = changes.try_recv() {
                assert_eq!(id, first.id);
                wakes += usize::from(wake);
            }
            assert_eq!(wakes, usize::from(backend == "native293"));
            assert!(queue.runtime_gate.snapshot()["lease"].is_null());
        }
        for status in ["active", "disabled"] {
            let response = app
                .clone()
                .oneshot(request(
                    Method::PUT,
                    &path,
                    json!({"request_backend":"native293","status":status}),
                ))
                .await
                .unwrap();
            assert_eq!(response.status(), StatusCode::OK);
            let mut wakes = 0;
            while let Ok((_, _, wake)) = changes.try_recv() {
                wakes += usize::from(wake);
            }
            assert_eq!(wakes, usize::from(status == "active"));
            assert!(queue.runtime_gate.snapshot()["lease"].is_null());
        }
    }

    #[tokio::test]
    async fn target_profile_settings_round_trip_and_invalid_rule_is_atomic() {
        let (app, gateway) = test_router_with_gateway().await;
        let target = serde_json::json!({
            "claude_code_profile_selection_mode":"client_version",
            "claude_code_version_profile":"2.1.293",
            "allowed_claude_code_versions":"2.1.89-2.1.293",
            "blocked_claude_code_versions":"2.1.89-2.1.279,2.1.281-2.1.292",
            "allowed_user_agents":"synthetic-client*"
        });
        for (payload, status) in [
            (target.clone(), StatusCode::OK),
            (
                serde_json::json!({"claude_code_version_profile":"2.1.280", "blocked_claude_code_versions":"invalid"}),
                StatusCode::BAD_REQUEST,
            ),
        ] {
            let response = app
                .clone()
                .oneshot(
                    Request::builder()
                        .method(Method::PUT)
                        .uri("/admin/settings")
                        .header(header::AUTHORIZATION, "Bearer admin")
                        .header(header::CONTENT_TYPE, "application/json")
                        .body(Body::from(payload.to_string()))
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(response.status(), status);
            let config = gateway.profile_selection_config().await;
            assert_eq!(config.mode, ClaudeCodeProfileSelectionMode::ClientVersion);
            assert_eq!(config.default_profile.key, "2.1.293");
            let response = app
                .clone()
                .oneshot(
                    Request::builder()
                        .uri("/admin/settings")
                        .header(header::AUTHORIZATION, "Bearer admin")
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(response.status(), StatusCode::OK);
            let settings: serde_json::Value = serde_json::from_slice(
                &body::to_bytes(response.into_body(), 1024 * 1024)
                    .await
                    .unwrap(),
            )
            .unwrap();
            for (key, value) in target.as_object().unwrap() {
                assert_eq!(&settings[key], value);
            }
        }
    }

    #[tokio::test]
    async fn account_list_reports_base_version_and_effective_profile_configuration() {
        let app = test_router().await;
        let created = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/admin/accounts")
                    .header(header::AUTHORIZATION, "Bearer admin")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        serde_json::json!({
                            "email": "account-display@example.invalid",
                            "setup_token": "test-token",
                            "auto_telemetry": false
                        })
                        .to_string(),
                    ))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(created.status(), StatusCode::CREATED);
        let response = app
            .oneshot(
                Request::builder()
                    .uri("/admin/accounts?page=1&page_size=12")
                    .header(header::AUTHORIZATION, "Bearer admin")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::OK);
        let bytes = body::to_bytes(response.into_body(), usize::MAX)
            .await
            .unwrap();
        let payload: serde_json::Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(
            payload["claude_code_profile_selection_mode"],
            "client_version"
        );
        assert_eq!(payload["claude_code_version_profile"], "2.1.293");
        assert_eq!(payload["total"], 1);
        assert_eq!(payload["data"][0]["canonical_env"]["version"], "2.1.293");
        assert!(payload["data"][0].get("auto_telemetry").is_none());
    }

    #[tokio::test]
    async fn hello_get_returns_capture_compatible_json() {
        let response = hello_get().await;

        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(
            response.headers()[header::CONTENT_TYPE],
            "application/json; charset=utf-8"
        );
        assert_eq!(response.headers()[header::CONTENT_LENGTH], "20");
        let body = body::to_bytes(response.into_body(), 1024).await.unwrap();
        assert_eq!(body.as_ref(), br#"{"message": "hello"}"#);
    }

    #[tokio::test]
    async fn hello_head_returns_length_without_body() {
        let response = hello_head().await;

        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(response.headers()[header::CONTENT_LENGTH], "20");
        let body = body::to_bytes(response.into_body(), 1024).await.unwrap();
        assert!(body.is_empty());
    }

    #[tokio::test]
    async fn frontend_routes_support_direct_navigation_and_reload() {
        let app = test_router().await;
        for path in [
            "/",
            "/login",
            "/tokens",
            "/requests",
            "/session-blocks",
            "/tasks",
            "/settings",
            "/theme",
            "/proxies",
            "/updates",
            "/environments",
            "/nodes",
            "/nodes/",
            "/tasks/",
            "/environments/",
            "/settings/",
            "/theme/",
            "/tasks?tab=warmup&account=42",
        ] {
            let response = app
                .clone()
                .oneshot(Request::builder().uri(path).body(Body::empty()).unwrap())
                .await
                .unwrap();
            assert_eq!(response.status(), StatusCode::OK, "{path}");
            assert_eq!(response.headers()[header::CONTENT_TYPE], "text/html");
            let html = body::to_bytes(response.into_body(), 1024 * 1024)
                .await
                .unwrap();
            assert!(
                String::from_utf8_lossy(&html).contains("id=\"app\""),
                "{path}"
            );
        }
    }

    #[tokio::test]
    async fn assembled_router_keeps_hello_public_and_fallback_authenticated() {
        let app = test_router().await;
        let get_response = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::GET)
                    .uri("/api/hello")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        let head_response = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::HEAD)
                    .uri("/api/hello")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        let fallback_response = app
            .oneshot(
                Request::builder()
                    .method(Method::GET)
                    .uri("/not-registered")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();

        assert_eq!(get_response.status(), StatusCode::OK);
        assert_eq!(head_response.status(), StatusCode::OK);
        assert_eq!(head_response.headers()[header::CONTENT_LENGTH], "20");
        assert!(
            body::to_bytes(head_response.into_body(), 1024)
                .await
                .unwrap()
                .is_empty()
        );
        assert_eq!(fallback_response.status(), StatusCode::UNAUTHORIZED);
    }

    /// 日志模式默认摘要，非法值在批量写入前拒绝，合法模式可热保存。
    #[tokio::test]
    async fn log_mode_setting_validates_atomically_and_defaults_to_info() {
        let app = test_router().await;
        let update = |mode: &str| {
            Request::builder().method(Method::PUT).uri("/admin/settings")
            .header(header::AUTHORIZATION, "Bearer admin").header(header::CONTENT_TYPE, "application/json")
            .body(Body::from(serde_json::json!({"request_diagnostics_log_mode":mode,"stream_keepalive_enabled":"true"}).to_string())).unwrap()
        };
        assert_eq!(
            app.clone().oneshot(update("trace")).await.unwrap().status(),
            StatusCode::BAD_REQUEST
        );
        for expected in ["info", "debug"] {
            let response = app
                .clone()
                .oneshot(
                    Request::builder()
                        .uri("/admin/settings")
                        .header(header::AUTHORIZATION, "Bearer admin")
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap();
            let value: serde_json::Value = serde_json::from_slice(
                &body::to_bytes(response.into_body(), 1024 * 1024)
                    .await
                    .unwrap(),
            )
            .unwrap();
            assert_eq!(value["request_diagnostics_log_mode"], expected);
            if expected == "info" {
                assert_eq!(
                    value["stream_keepalive_enabled"], "false",
                    "无效模式不能部分写入同批设置"
                );
                assert_eq!(
                    app.clone().oneshot(update("debug")).await.unwrap().status(),
                    StatusCode::OK
                );
            }
        }
    }

    #[tokio::test]
    async fn settings_return_fable_weekly_usage_limit_default() {
        let response = test_router()
            .await
            .oneshot(
                Request::builder()
                    .method(Method::GET)
                    .uri("/admin/settings")
                    .header(header::AUTHORIZATION, "Bearer admin")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();

        assert_eq!(response.status(), StatusCode::OK);
        let body = body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        let value: serde_json::Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(value["fable_weekly_usage_limit_percent"], "50");
    }

    /// 管理面接受旧版完整设置载荷并过滤已归档的键。@return 无。
    #[tokio::test]
    async fn retired_settings_remain_hidden_after_legacy_put() {
        let app = test_router().await;
        let request = |method, body: Body| {
            Request::builder()
                .method(method)
                .uri("/admin/settings")
                .header(header::AUTHORIZATION, "Bearer admin")
                .header(header::CONTENT_TYPE, "application/json")
                .body(body)
                .unwrap()
        };
        let updates = json!({
            "tui_direct_only":"false",
            "tui_local_agent_summary":"true",
            "bootstrap_model_options_mode":"configured",
            "bootstrap_additional_model_options":"[{}]"
        });
        let response = app
            .clone()
            .oneshot(request(Method::PUT, Body::from(updates.to_string())))
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::OK);
        let response = app
            .oneshot(request(Method::GET, Body::empty()))
            .await
            .unwrap();
        let body = body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        let stored: Value = serde_json::from_slice(&body).unwrap();
        for key in updates.as_object().unwrap().keys() {
            assert!(stored.get(key).is_none(), "{key}");
        }
    }

    /// 两阶段分别保存旧客户端写入的模拟允许和既有模式。@return 无。
    #[tokio::test]
    async fn settings_preserve_auto_mode_allow_on_legacy_put() {
        let app = test_router().await;
        let send = |method, payload: Option<Value>| {
            app.clone().oneshot(
                Request::builder()
                    .method(method)
                    .uri("/admin/settings")
                    .header(header::AUTHORIZATION, "Bearer admin")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(payload.map_or_else(Body::empty, |value| Body::from(value.to_string())))
                    .unwrap(),
            )
        };
        let mut saved = json!({
            "intercept_auto_mode_classifier_stage1_mode": "mock_allow",
            "intercept_auto_mode_classifier_stage2_mode": "\t mock_allow\n",
            "intercept_warmup_title_enabled": "false",
        });
        assert_eq!(send(Method::PUT, Some(saved.clone())).await.unwrap().status(), StatusCode::OK);
        for replacement in [None, Some("mock_block")] {
            if let Some(mode) = replacement {
                let key = "intercept_auto_mode_classifier_stage1_mode";
                let update = json!({"intercept_auto_mode_classifier_stage1_mode": mode});
                assert_eq!(send(Method::PUT, Some(update)).await.unwrap().status(), StatusCode::OK);
                saved[key] = json!(mode);
            }
            let response = send(Method::GET, None).await.unwrap();
            let raw = body::to_bytes(response.into_body(), 1024 * 1024).await.unwrap();
            let stored: Value = serde_json::from_slice(&raw).unwrap();
            for (key, value) in saved.as_object().unwrap() {
                assert_eq!(&stored[key], value, "{key}");
            }
        }
    }

    /// 集成式 safeguard_results 缺失兜底设置默认 passthrough，支持 mock_allow/mock_block 热更新并拒绝非法值。@return 无。
    #[tokio::test]
    async fn settings_validate_and_reload_auto_mode_safeguard_mode() {
        let app = test_router().await;
        let send = |method, payload: Option<Value>| {
            app.clone().oneshot(
                Request::builder()
                    .method(method)
                    .uri("/admin/settings")
                    .header(header::AUTHORIZATION, "Bearer admin")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(payload.map_or_else(Body::empty, |value| Body::from(value.to_string())))
                    .unwrap(),
            )
        };
        let initial = send(Method::GET, None).await.unwrap();
        assert_eq!(initial.status(), StatusCode::OK);
        let initial_body = body::to_bytes(initial.into_body(), 1024 * 1024).await.unwrap();
        let initial_json: Value = serde_json::from_slice(&initial_body).unwrap();
        assert_eq!(initial_json["intercept_auto_mode_safeguard_mode"], "passthrough");

        for valid in ["mock_allow", "mock_block", "passthrough"] {
            let put = send(
                Method::PUT,
                Some(json!({"intercept_auto_mode_safeguard_mode": valid})),
            )
            .await
            .unwrap();
            assert_eq!(put.status(), StatusCode::OK, "valid={valid}");
            let get = send(Method::GET, None).await.unwrap();
            let raw = body::to_bytes(get.into_body(), 1024 * 1024).await.unwrap();
            let stored: Value = serde_json::from_slice(&raw).unwrap();
            assert_eq!(stored["intercept_auto_mode_safeguard_mode"], valid);
        }

        for invalid in ["error", "always_allow", ""] {
            let put = send(
                Method::PUT,
                Some(json!({"intercept_auto_mode_safeguard_mode": invalid})),
            )
            .await
            .unwrap();
            assert_eq!(put.status(), StatusCode::BAD_REQUEST, "invalid={invalid}");
        }
    }

    #[tokio::test]
    async fn settings_return_cli_bg_status_classifier_default() {
        let response = test_router()
            .await
            .oneshot(
                Request::builder()
                    .method(Method::GET)
                    .uri("/admin/settings")
                    .header(header::AUTHORIZATION, "Bearer admin")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();

        assert_eq!(response.status(), StatusCode::OK);
        let body = body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        let value: serde_json::Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(
            value["intercept_cli_bg_status_classifier_mode"],
            "passthrough"
        );
        assert_eq!(
            value["intercept_cli_bg_status_classifier_models"],
            DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODELS
        );
        assert!(value.get("_internal_cli_bg_status_classifier_models_v2").is_none());
        assert!(value.get("intercept_cli_bg_status_classifier_identity_injection_enabled").is_none());

        let rejected = test_router()
            .await
            .oneshot(
                Request::builder()
                    .method(Method::PUT)
                    .uri("/admin/settings")
                    .header(header::AUTHORIZATION, "Bearer admin")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({"_internal_cli_bg_status_classifier_models_v2": "0"}).to_string(),
                    ))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(rejected.status(), StatusCode::BAD_REQUEST);
    }

    /// 核对蓝绿切前 `activate-serving` 失败回退不污染共享分类器白名单，提交后 `activate-background` 才补齐并热刷新。@return 无。
    #[tokio::test]
    async fn standby_activate_serving_leaves_cli_bg_models_untouched_until_background_commit() {
        sqlx::any::install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .expect("连接测试数据库");
        crate::store::db::migrate(&pool, "sqlite")
            .await
            .expect("初始化测试数据库");
        let settings_store = Arc::new(SettingsStore::new(pool.clone()));
        let account_store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
        let account_svc = Arc::new(AccountService::new(
            account_store,
            Arc::new(MemoryStore::new()),
            settings_store.clone(),
        ));
        let gateway_svc = Arc::new(GatewayService::new(
            account_svc,
            Arc::new(Rewriter::new()),
            settings_store.clone(),
            Arc::new(UsageStore::new(pool.clone())),
        ));
        // 模拟绿组在 Standby 阶段仅只读加载旧库配置。
        let before_models: String = sqlx::query_scalar(
            "SELECT value FROM settings WHERE key='intercept_cli_bg_status_classifier_models'",
        )
        .fetch_one(&pool)
        .await
        .unwrap();
        assert_ne!(
            before_models,
            DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODELS
        );
        gateway_svc
            .reload_cli_bg_status_classifier_config()
            .await
            .unwrap();

        // 切前阶段执行 activate-serving（若后续验收失败回退蓝组，必须保持共享配置与标记原状）。
        run_standby_activate_serving(&settings_store).await.unwrap();
        let after_serving_models: String = sqlx::query_scalar(
            "SELECT value FROM settings WHERE key='intercept_cli_bg_status_classifier_models'",
        )
        .fetch_one(&pool)
        .await
        .unwrap();
        assert_eq!(after_serving_models, before_models);
        let marker_before_commit: Option<String> = sqlx::query_scalar(
            "SELECT value FROM settings WHERE key='_internal_cli_bg_status_classifier_models_v2'",
        )
        .fetch_optional(&pool)
        .await
        .unwrap();
        assert!(marker_before_commit.is_none());
        let in_memory_before = gateway_svc.cli_bg_status_classifier_models_for_test().await;
        assert!(!in_memory_before.iter().any(|m| m == "claude-opus-5-6"));

        // 切流不可逆提交后执行 activate-background，才持久化补齐并热刷新内存配置。
        run_standby_activate_background(&settings_store, &gateway_svc)
            .await
            .unwrap();
        let after_commit_models: String = sqlx::query_scalar(
            "SELECT value FROM settings WHERE key='intercept_cli_bg_status_classifier_models'",
        )
        .fetch_one(&pool)
        .await
        .unwrap();
        assert_eq!(
            after_commit_models,
            DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODELS
        );
        let in_memory_after = gateway_svc.cli_bg_status_classifier_models_for_test().await;
        for model in ["claude-fable-5-2", "claude-opus-5-6", "claude-sonnet-5-6"] {
            assert!(
                in_memory_after.iter().any(|m| m == model),
                "missing in-memory model {model}"
            );
        }
        let marker_after_commit: Option<String> = sqlx::query_scalar(
            "SELECT value FROM settings WHERE key='_internal_cli_bg_status_classifier_models_v2'",
        )
        .fetch_optional(&pool)
        .await
        .unwrap();
        assert_eq!(marker_after_commit.as_deref(), Some("1"));
        assert!(
            !settings_store
                .get_all()
                .await
                .unwrap()
                .contains_key("_internal_cli_bg_status_classifier_models_v2")
        );
    }

    /// 核对离席摘要拦截开关通过管理接口默认返回 false、允许 true/false 切换并拒绝非法布尔值。@return 无。
    #[tokio::test]
    async fn settings_roundtrip_and_validate_away_summary_intercept() {
        let app = test_router().await;
        let send = |method, payload: Option<Value>| {
            app.clone().oneshot(
                Request::builder()
                    .method(method)
                    .uri("/admin/settings")
                    .header(header::AUTHORIZATION, "Bearer admin")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(payload.map_or_else(Body::empty, |value| Body::from(value.to_string())))
                    .unwrap(),
            )
        };

        let response = send(Method::GET, None).await.unwrap();
        assert_eq!(response.status(), StatusCode::OK);
        let raw = body::to_bytes(response.into_body(), 1024 * 1024).await.unwrap();
        let stored: Value = serde_json::from_slice(&raw).unwrap();
        assert_eq!(stored["intercept_warmup_away_summary_enabled"], "false");

        for invalid in ["", "yes", "1"] {
            let response = send(
                Method::PUT,
                Some(json!({"intercept_warmup_away_summary_enabled": invalid})),
            )
            .await
            .unwrap();
            assert_eq!(response.status(), StatusCode::BAD_REQUEST, "invalid={invalid}");
        }

        for expected in ["true", "false"] {
            let response = send(
                Method::PUT,
                Some(json!({"intercept_warmup_away_summary_enabled": expected})),
            )
            .await
            .unwrap();
            assert_eq!(response.status(), StatusCode::OK);

            let response = send(Method::GET, None).await.unwrap();
            let raw = body::to_bytes(response.into_body(), 1024 * 1024).await.unwrap();
            let stored: Value = serde_json::from_slice(&raw).unwrap();
            assert_eq!(stored["intercept_warmup_away_summary_enabled"], expected);
        }
    }

    #[tokio::test]
    async fn settings_reject_invalid_cli_bg_status_classifier_mode() {
        for value in ["", "error", "mock_allow"] {
            let response = test_router()
                .await
                .oneshot(
                    Request::builder()
                        .method(Method::PUT)
                        .uri("/admin/settings")
                        .header(header::AUTHORIZATION, "Bearer admin")
                        .header(header::CONTENT_TYPE, "application/json")
                        .body(Body::from(
                            serde_json::json!({
                                "intercept_cli_bg_status_classifier_mode": value
                            })
                            .to_string(),
                        ))
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(response.status(), StatusCode::BAD_REQUEST, "value={value}");
        }
    }

    #[tokio::test]
    async fn settings_reject_invalid_cli_bg_status_classifier_models() {
        let response = test_router()
            .await
            .oneshot(
                Request::builder()
                    .method(Method::PUT)
                    .uri("/admin/settings")
                    .header(header::AUTHORIZATION, "Bearer admin")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        serde_json::json!({
                            "intercept_cli_bg_status_classifier_models": "claude-opus-5-5,bad/model"
                        })
                        .to_string(),
                    ))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
    }

    #[tokio::test]
    async fn settings_update_hot_reloads_cli_bg_status_classifier_mode() {
        let (app, gateway_svc) = test_router_with_gateway().await;
        let response = app
            .oneshot(
                Request::builder()
                    .method(Method::PUT)
                    .uri("/admin/settings")
                    .header(header::AUTHORIZATION, "Bearer admin")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        serde_json::json!({
                            "intercept_cli_bg_status_classifier_mode": "mock",
                            "intercept_cli_bg_status_classifier_models": "claude-opus-5-5",
                            "intercept_cli_bg_status_classifier_identity_injection_enabled": "true"
                        })
                        .to_string(),
                    ))
                    .unwrap(),
            )
            .await
            .unwrap();

        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(
            gateway_svc.cli_bg_status_classifier_mode_for_test().await,
            CliBgStatusClassifierMode::Mock
        );
        assert_eq!(
            gateway_svc.cli_bg_status_classifier_models_for_test().await,
            ["claude-opus-5-5"]
        );
    }

    /// 禁用工具设置缺省展示默认清单，非法工具名拒绝且不写入，保存后热加载。
    /// @return 无；默认值、校验或生效缓存不符时失败。
    #[tokio::test]
    async fn blocked_client_tools_setting_validates_and_hot_reloads() {
        let (app, gateway, settings, _) = test_router_with_gateway_and_settings().await;
        let (status, response) =
            account_admin_json(&app, Method::GET, "/admin/settings", Value::Null).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(
            response[BLOCKED_CLIENT_TOOLS_KEY],
            DEFAULT_BLOCKED_CLIENT_TOOLS
        );
        for invalid in ["Artifact,含空格 工具", "Bad/Name", &"x".repeat(129)] {
            let (status, _) = account_admin_json(
                &app,
                Method::PUT,
                "/admin/settings",
                json!({BLOCKED_CLIENT_TOOLS_KEY: invalid}),
            )
            .await;
            assert_eq!(status, StatusCode::BAD_REQUEST, "{invalid}");
        }
        assert!(
            !settings
                .get_all()
                .await
                .unwrap()
                .contains_key(BLOCKED_CLIENT_TOOLS_KEY)
        );
        for (raw, expected) in [
            (
                "Artifact\nmcp__fixture__tool",
                vec!["Artifact", "mcp__fixture__tool"],
            ),
            ("", vec![]),
        ] {
            let (status, _) = account_admin_json(
                &app,
                Method::PUT,
                "/admin/settings",
                json!({BLOCKED_CLIENT_TOOLS_KEY: raw}),
            )
            .await;
            assert_eq!(status, StatusCode::OK);
            assert_eq!(gateway.blocked_client_tools_for_test().await, expected);
            let (_, response) =
                account_admin_json(&app, Method::GET, "/admin/settings", Value::Null).await;
            assert_eq!(response[BLOCKED_CLIENT_TOOLS_KEY], raw);
        }
    }

    /// 消息缓存模式经管理接口校验并热加载，旧模式和内部标记均受控。
    /// @return 无；非法批次写入、标记泄露或运行期失配时失败。
    #[tokio::test]
    async fn native_message_cache_settings_validate_and_hot_reload() {
        let (app, gateway, settings, _) = test_router_with_gateway_and_settings().await;
        settings
            .ensure_native_message_cache_defaults()
            .await
            .unwrap();
        for mode in ["sub2api", "off"] {
            let (status, _) = account_admin_json(
                &app,
                Method::PUT,
                "/admin/settings",
                json!({"message_cache_control_rewrite":mode}),
            )
            .await;
            assert_eq!(status, StatusCode::OK);
            assert_eq!(gateway.message_cache_mode_for_test().await.as_str(), mode);
            let (_, response) =
                account_admin_json(&app, Method::GET, "/admin/settings", Value::Null).await;
            assert_eq!(response["message_cache_control_rewrite"], mode);
            assert!(response.get("_internal_native_message_cache_v1").is_none());
        }
        for value in [
            "auto", "rolling", "stateful", "stable", "anchored", "invalid",
        ] {
            let (status, _) = account_admin_json(
                &app,
                Method::PUT,
                "/admin/settings",
                json!({"message_cache_control_rewrite":value,"synthetic_cache_atomic":"changed"}),
            )
            .await;
            assert_eq!(status, StatusCode::BAD_REQUEST);
            assert!(
                !settings
                    .get_all()
                    .await
                    .unwrap()
                    .contains_key("synthetic_cache_atomic")
            );
            assert_eq!(gateway.message_cache_mode_for_test().await.as_str(), "off");
        }
        let (status, _) = account_admin_json(
            &app,
            Method::PUT,
            "/admin/settings",
            json!({"_internal_native_message_cache_v1":"reset"}),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        settings
            .upsert_many(&HashMap::from([(
                "message_cache_control_rewrite".into(),
                "invalid".into(),
            )]))
            .await
            .unwrap();
        gateway
            .reload_message_cache_control_rewrite()
            .await
            .unwrap();
        let (_, response) =
            account_admin_json(&app, Method::GET, "/admin/settings", Value::Null).await;
        assert_eq!(response["message_cache_control_rewrite"], "off");
        assert_eq!(gateway.message_cache_mode_for_test().await.as_str(), "off");
    }

    /// 核对 TTL 两字段的存量承接、独立保存、热刷新和无效批次回滚。
    /// @return 无；设置读回或生效快照不匹配时失败。
    #[tokio::test]
    async fn cache_ttl_settings_save_main_and_subagent_independently() {
        let (app, gateway, settings, _) = test_router_with_gateway_and_settings().await;
        let (_, defaults) =
            account_admin_json(&app, Method::GET, "/admin/settings", Value::Null).await;
        assert_eq!(defaults[CACHE_CONTROL_TTL_REWRITE_KEY], "off");
        assert_eq!(defaults[SUBAGENT_CACHE_CONTROL_TTL_REWRITE_KEY], "off");

        settings
            .upsert_many(&HashMap::from([(
                CACHE_CONTROL_TTL_REWRITE_KEY.into(),
                "1h".into(),
            )]))
            .await
            .unwrap();
        settings.ensure_subagent_cache_ttl().await.unwrap();
        gateway.reload_cache_control_ttl_rewrite().await.unwrap();
        assert_eq!(gateway.cache_control_ttls_for_test().await, ("1h", "1h"));

        for (main, subagent) in [("1h", "5m"), ("5m", "1h"), ("1h", "off")] {
            let (status, _) = account_admin_json(
                &app,
                Method::PUT,
                "/admin/settings",
                json!({(CACHE_CONTROL_TTL_REWRITE_KEY):main,(SUBAGENT_CACHE_CONTROL_TTL_REWRITE_KEY):subagent}),
            )
            .await;
            assert_eq!(status, StatusCode::OK);
            assert_eq!(
                gateway.cache_control_ttls_for_test().await,
                (main, subagent)
            );
            let (_, saved) =
                account_admin_json(&app, Method::GET, "/admin/settings", Value::Null).await;
            assert_eq!(saved[CACHE_CONTROL_TTL_REWRITE_KEY], main);
            assert_eq!(saved[SUBAGENT_CACHE_CONTROL_TTL_REWRITE_KEY], subagent);
        }

        let (status, _) = account_admin_json(
            &app,
            Method::PUT,
            "/admin/settings",
            json!({(CACHE_CONTROL_TTL_REWRITE_KEY):"5m",(SUBAGENT_CACHE_CONTROL_TTL_REWRITE_KEY):"30m"}),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        gateway.reload_cache_control_ttl_rewrite().await.unwrap();
        assert_eq!(gateway.cache_control_ttls_for_test().await, ("1h", "off"));

        let (status, _) = account_admin_json(
            &app,
            Method::PUT,
            "/admin/settings",
            json!({(CACHE_CONTROL_TTL_REWRITE_KEY):"5m"}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        settings.ensure_subagent_cache_ttl().await.unwrap();
        gateway.reload_cache_control_ttl_rewrite().await.unwrap();
        assert_eq!(gateway.cache_control_ttls_for_test().await, ("5m", "off"));
    }

    #[tokio::test]
    async fn settings_reject_invalid_fable_weekly_usage_limits() {
        for value in ["0", "101", "50.5", "invalid"] {
            let response = test_router()
                .await
                .oneshot(
                    Request::builder()
                        .method(Method::PUT)
                        .uri("/admin/settings")
                        .header(header::AUTHORIZATION, "Bearer admin")
                        .header(header::CONTENT_TYPE, "application/json")
                        .body(Body::from(
                            serde_json::json!({
                                "fable_weekly_usage_limit_percent": value
                            })
                            .to_string(),
                        ))
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(response.status(), StatusCode::BAD_REQUEST, "value={value}");
        }
    }

    /// 新默认、持久化、热刷新及非法值原子拒绝沿真实管理路由验证。@return 无。
    #[tokio::test]
    async fn native_idle_settings_default_reload_and_atomic_validation() {
        let (app, gateway, settings, _) = test_router_with_gateway_and_settings().await;
        gateway.reload_native_idle_timeout().await.unwrap();
        assert_eq!(gateway.native_idle_timeout(), 120);
        assert_eq!(
            settings
                .get_value("native_idle_timeout_secs", "missing")
                .await
                .unwrap(),
            "120"
        );
        for value in ["30", "60", "300", "3600", "120"] {
            let response = app
                .clone()
                .oneshot(
                    Request::builder()
                        .method(Method::PUT)
                        .uri("/admin/settings")
                        .header(header::AUTHORIZATION, "Bearer admin")
                        .header(header::CONTENT_TYPE, "application/json")
                        .body(Body::from(
                            json!({"native_idle_timeout_secs":value}).to_string(),
                        ))
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(response.status(), StatusCode::OK);
            assert_eq!(gateway.native_idle_timeout(), value.parse::<u64>().unwrap());
            gateway.reload_native_idle_timeout().await.unwrap();
            assert_eq!(
                settings
                    .get_value("native_idle_timeout_secs", "missing")
                    .await
                    .unwrap(),
                value
            );
        }
        for value in ["", "0", "29", "3601", "60.5", "bad", "-1", " 120"] {
            let response = app.clone().oneshot(Request::builder()
                .method(Method::PUT).uri("/admin/settings")
                .header(header::AUTHORIZATION, "Bearer admin")
                .header(header::CONTENT_TYPE, "application/json")
                .body(Body::from(json!({"native_idle_timeout_secs":value,"stream_keepalive_interval_secs":"100"}).to_string())).unwrap()).await.unwrap();
            assert_eq!(response.status(), StatusCode::BAD_REQUEST, "值={value}");
            assert_eq!(gateway.native_idle_timeout(), 120);
            assert_ne!(
                settings
                    .get_value("stream_keepalive_interval_secs", "45")
                    .await
                    .unwrap(),
                "100"
            );
        }
        settings
            .upsert_many(&HashMap::from([(
                "native_idle_timeout_secs".into(),
                "invalid".into(),
            )]))
            .await
            .unwrap();
        gateway.reload_native_idle_timeout().await.unwrap();
        assert_eq!(gateway.native_idle_timeout(), 120);
        let response = app
            .oneshot(
                Request::builder()
                    .uri("/admin/settings")
                    .header(header::AUTHORIZATION, "Bearer admin")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::OK);
    }

    /// V2 压力回收和 V1 空闲回收各自保存，非法批量整体拒绝。@return 无。
    #[tokio::test]
    async fn tui_pressure_reclaim_settings_reload_independently() {
        let (app, gateway, settings, _) = test_router_with_gateway_and_settings().await;
        let request = |method, value: serde_json::Value| {
            app.clone().oneshot(
                Request::builder()
                    .method(method)
                    .uri("/admin/settings")
                    .header(header::AUTHORIZATION, "Bearer admin")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(value.to_string()))
                    .unwrap(),
            )
        };
        let defaults = request(Method::GET, json!(null)).await.unwrap();
        assert_eq!(defaults.status(), StatusCode::OK);
        let body: serde_json::Value = serde_json::from_slice(
            &axum::body::to_bytes(defaults.into_body(), 1 << 20).await.unwrap(),
        ).unwrap();
        assert_eq!(body["tui_v2_pressure_reclaim_secs"], "60");
        assert_eq!(body["native_idle_timeout_secs"], "120");
        let changed = request(Method::PUT, json!({"tui_v2_pressure_reclaim_secs":"45"})).await.unwrap();
        assert_eq!(changed.status(), StatusCode::OK);
        assert_eq!(settings.tui_pressure_reclaim_secs().await.unwrap(), 45);
        assert_eq!(gateway.tui_pressure_reclaim_secs().await, 45);
        assert_eq!(gateway.native_idle_timeout(), 120);
        for invalid in ["29", "3601", "1.5", "+60", " 60"] {
            let response = request(Method::PUT, json!({
                "tui_v2_pressure_reclaim_secs":invalid, "native_idle_timeout_secs":"180",
            })).await.unwrap();
            assert_eq!(response.status(), StatusCode::BAD_REQUEST);
            assert_eq!(gateway.tui_pressure_reclaim_secs().await, 45);
            assert_eq!(gateway.native_idle_timeout(), 120);
        }
    }

    #[tokio::test]
    async fn settings_update_hot_reloads_fable_weekly_usage_limit() {
        let (app, gateway_svc) = test_router_with_gateway().await;
        let response = app
            .oneshot(
                Request::builder()
                    .method(Method::PUT)
                    .uri("/admin/settings")
                    .header(header::AUTHORIZATION, "Bearer admin")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        serde_json::json!({
                            "fable_weekly_usage_limit_percent": "75"
                        })
                        .to_string(),
                    ))
                    .unwrap(),
            )
            .await
            .unwrap();

        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(
            gateway_svc
                .fable_weekly_usage_limit_percent_for_test()
                .await,
            75
        );
    }

    #[test]
    fn model_id_list_allows_empty_and_valid_ids() {
        assert!(validate_model_id_list("allow_system_role_models", "").is_ok());
        assert!(
            validate_model_id_list(
                "allow_system_role_models",
                "claude-opus-4-8, claude.test:model_1"
            )
            .is_ok()
        );
    }

    #[test]
    fn model_id_list_rejects_unsafe_chars() {
        let err = validate_model_id_list("allow_system_role_models", "claude-opus-4-8, bad/model")
            .unwrap_err();

        assert!(err.to_string().contains("bad/model"));
    }

    #[test]
    fn oauth_credential_validity_uses_default_and_rejects_out_of_range() {
        assert_eq!(
            normalize_oauth_credential_validity_seconds(None).unwrap(),
            2400
        );
        assert!(
            normalize_oauth_credential_validity_seconds(Some(
                MIN_OAUTH_CREDENTIAL_VALIDITY_SECONDS - 1
            ))
            .is_err()
        );
        assert!(
            normalize_oauth_credential_validity_seconds(Some(
                MAX_OAUTH_CREDENTIAL_VALIDITY_SECONDS + 1
            ))
            .is_err()
        );
    }
    /// 会话观察经过真实管理员路由；只读查询不续租，不把请求数当会话数。
    #[tokio::test]
    async fn scheduling_routes_are_admin_only_bounded_and_read_only() {
        use sqlx::Row;
        let (app, _, _, pool, accounts) = test_router_with_scheduling(true).await;
        let rows=sqlx::query("INSERT INTO accounts(name,email,token,device_id) VALUES('合成账号','scheduling@example.invalid','synthetic','synthetic-device') RETURNING id").fetch_all(&pool).await.unwrap();
        let id: i64 = rows[0].get(0);
        let account = accounts.get_account(id).await.unwrap();
        let scheduler = accounts.scheduler().unwrap();
        let first = scheduler.begin(1, Some("synthetic-private-session"));
        first.selected(&account, None);
        first.admit(&account).await.unwrap().submitted();
        let second = scheduler.begin(1, Some("synthetic-private-session"));
        accounts
            .select_v3_account(&second, &[], &[], &AccountSelectionContext::disabled(), 2)
            .await
            .unwrap();
        second.phase(RequestPhase::WaitingSend);
        let before = scheduler
            .store
            .binding(first.key().unwrap(), now_ms())
            .await
            .unwrap()
            .unwrap();
        for path in [
            format!("/admin/accounts/{id}/scheduling"),
            format!("/admin/accounts/{id}/scheduling/sessions"),
        ] {
            let denied = app
                .clone()
                .oneshot(Request::builder().uri(&path).body(Body::empty()).unwrap())
                .await
                .unwrap();
            assert_eq!(denied.status(), StatusCode::UNAUTHORIZED);
        }
        let (status, detail) = account_admin_json(
            &app,
            Method::GET,
            &format!("/admin/accounts/{id}/scheduling"),
            Value::Null,
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(detail["summary"]["bound_sessions"], 1);
        assert_eq!(detail["summary"]["active_sessions"], 1);
        assert_eq!(detail["summary"]["phases"]["running"], 1);
        assert_eq!(detail["summary"]["phases"]["waiting_send"], 1);
        assert_eq!(detail["snapshot"]["events"].as_array().unwrap().len(), 1);
        let (status, sessions) = account_admin_json(
            &app,
            Method::GET,
            &format!("/admin/accounts/{id}/scheduling/sessions?state=active"),
            Value::Null,
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(sessions["total"], 1);
        assert!(!sessions.to_string().contains("synthetic-private-session"));
        let after = scheduler
            .store
            .binding(first.key().unwrap(), now_ms())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(before.expires_at_ms, after.expires_at_ms);
        assert_eq!(before.last_seen_at_ms, after.last_seen_at_ms);
        for suffix in ["page=0", "page_size=101", "prefix=not-hex", "state=unknown"] {
            let (status, _) = account_admin_json(
                &app,
                Method::GET,
                &format!("/admin/accounts/{id}/scheduling/sessions?{suffix}"),
                Value::Null,
            )
            .await;
            assert_eq!(status, StatusCode::BAD_REQUEST);
        }
        let (status, list) =
            account_admin_json(&app, Method::GET, "/admin/accounts", Value::Null).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(list["data"][0]["v3_scheduling"]["bound_sessions"], 1);
    }

    /// 新偏好经管理接口原子生效，旧评分键和分数退出公开合同。
    #[tokio::test]
    async fn scheduling_preferences_hot_reload_and_retired_scores_are_removed() {
        let (app, _, _, _, accounts) = test_router_with_scheduling(true).await;
        let (status, _) = account_admin_json(
            &app,
            Method::PUT,
            "/admin/settings",
            json!({
                "v3_smart_weight_reset":"1.2", "v3_smart_weight_queue":"0.8",
                "v3_smart_reset_weight_5h":"1", "v3_smart_reset_weight_7d":"0"
            }),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let config = accounts.scheduler().unwrap().config();
        assert_eq!(config.reset_weight, 1.2);
        assert_eq!(config.queue_weight, 0.8);
        assert_eq!(config.reset_window_weights, [1.0, 0.0]);
        let (status, _) = account_admin_json(
            &app,
            Method::PUT,
            "/admin/settings",
            json!({"v3_smart_weight_queue":"0.01"}),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        assert_eq!(accounts.scheduler().unwrap().config().queue_weight, 0.8);
        let (status, _) = account_admin_json(
            &app,
            Method::PUT,
            "/admin/settings",
            json!({"v3_scheduling_mode":"legacy_score","score_weight_7d":"10"}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let (_, settings) =
            account_admin_json(&app, Method::GET, "/admin/settings", Value::Null).await;
        for key in OBSOLETE_SCHEDULING_KEYS {
            assert!(settings.get(*key).is_none());
        }
        let (_, list) = account_admin_json(&app, Method::GET, "/admin/accounts", Value::Null).await;
        for account in list["data"].as_array().unwrap() {
            assert!(account.get("scheduling_score").is_none());
            assert!(account.get("scheduling_detail").is_none());
        }
    }

    /// 并发局部设置更新不能共同持久化出全零权重。
    #[tokio::test]
    async fn scheduling_settings_merge_validate_and_apply_atomically() {
        let (app, _, settings, _, accounts) = test_router_with_scheduling(true).await;
        let left = account_admin_json(
            &app,
            Method::PUT,
            "/admin/settings",
            json!({"v3_smart_weight_load":"0","v3_smart_weight_quota":"0"}),
        );
        let right = account_admin_json(
            &app,
            Method::PUT,
            "/admin/settings",
            json!({"v3_smart_weight_health":"0","v3_smart_weight_latency":"0"}),
        );
        let (left, right) = tokio::join!(left, right);
        assert!(
            (left.0 == StatusCode::OK && right.0 == StatusCode::BAD_REQUEST)
                || (right.0 == StatusCode::OK && left.0 == StatusCode::BAD_REQUEST)
        );
        let stored = settings.get_all().await.unwrap();
        let config = SchedulingConfig::parse(&stored).unwrap();
        assert_eq!(
            config.weights,
            accounts.scheduler().unwrap().config().weights
        );
        let (status, _) = account_admin_json(
            &app,
            Method::PUT,
            "/admin/settings",
            json!({"v3_scheduling_mode":"legacy_score","v3_admission_wait_seconds":"10"}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(accounts.scheduler().unwrap().config().mode, "smart");
        let (status, _) = account_admin_json(
            &app,
            Method::PUT,
            "/admin/settings",
            json!({"v3_admission_wait_seconds":"121"}),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        assert_eq!(accounts.scheduler().unwrap().config().wait_seconds, 10);
    }
    /// 管理接口元数据更新保留最新凭据，非法元数据不能先改变账号状态。
    /// @return 无；创建、局部更新、清除或拒绝顺序异常时失败。
    #[tokio::test]
    async fn subscription_metadata_admin_roundtrip_and_atomic_validation() {
        let (app, _, _, pool, _) = test_router_with_scheduling(false).await;
        let (status, account) = account_admin_json(
            &app,
            Method::POST,
            "/admin/accounts",
            json!({
                "name":"synthetic-tier", "email":"tier-admin@example.invalid", "auth_type":"oauth",
                "access_token":"synthetic-old-access", "refresh_token":"synthetic-old-refresh",
                "subscription_type":"max", "rate_limit_tier":"default_claude_max_20x"
            }),
        )
        .await;
        assert_eq!(status, StatusCode::CREATED);
        assert_eq!(account["rate_limit_tier"], "default_claude_max_20x");
        let id = account["id"].as_i64().unwrap();
        let path = format!("/admin/accounts/{id}");
        sqlx::query("UPDATE accounts SET access_token='synthetic-rotated-access',refresh_token='synthetic-rotated-refresh' WHERE id=$1")
            .bind(id).execute(&pool).await.unwrap();
        let (status, updated) = account_admin_json(
            &app,
            Method::PUT,
            &path,
            json!({"rate_limit_tier":"default_claude_max_5x"}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(updated["refresh_token"], "synthetic-rotated-refresh");
        assert_eq!(updated["subscription_type"], "max");
        assert_eq!(updated["rate_limit_tier"], "default_claude_max_5x");
        for value in [json!(7), json!("bad\nvalue"), json!("x".repeat(257))] {
            let (status, _) = account_admin_json(
                &app,
                Method::PUT,
                &path,
                json!({"status":"disabled","rate_limit_tier":value}),
            )
            .await;
            assert_eq!(status, StatusCode::BAD_REQUEST);
        }
        let (_, list) = account_admin_json(&app, Method::GET, "/admin/accounts", Value::Null).await;
        assert_eq!(list["data"][0]["status"], "active");
        let (_, updated) = account_admin_json(
            &app,
            Method::PUT,
            &path,
            json!({"subscription_type":"ultra"}),
        )
        .await;
        assert!(updated.get("rate_limit_tier").is_none());
        assert_eq!(updated["refresh_token"], "synthetic-rotated-refresh");
    }

    /// 核对 AGY Unified OAuth 路由边界校验、runtime config 暴露 initial_kernel_preset 以及更新路由拒收新建专属字段。@return 无。
    #[tokio::test]
    async fn agy_oauth_kernel_preset_validation_and_runtime_config() {
        let (app, _, _, pool, _) = test_router_with_scheduling(true).await;

        // 1. OAuth 生成链接路由校验 kernel_preset 仅允许新建 AGY 的 1.6.1-v2（拒收已退役 1.5.20-v2 / 1.5.9）。
        for (path, payload) in [
            (
                "/admin/oauth/generate-auth-url",
                json!({"platform": "claude_code", "kernel_preset": "1.6.1-v2"}),
            ),
            (
                "/admin/oauth/generate-auth-url",
                json!({"platform": "antigravity", "account_id": 1, "kernel_preset": "1.6.1-v2"}),
            ),
            (
                "/admin/oauth/generate-auth-url",
                json!({"platform": "antigravity", "kernel_preset": "1.5.20-v2"}),
            ),
            (
                "/admin/oauth/generate-auth-url",
                json!({"platform": "antigravity", "kernel_preset": "1.5.9"}),
            ),
            (
                "/admin/oauth/generate-setup-token-url",
                json!({"platform": "claude_code", "kernel_preset": "1.6.1-v2"}),
            ),
        ] {
            let (status, _) = account_admin_json(&app, Method::POST, path, payload).await;
            assert_eq!(status, StatusCode::BAD_REQUEST, "path={path}");
        }

        // 2. 创建账号路由：非 AGY 账号拒收 agy_oauth_unified / agy_kernel_preset；AGY 账号拒收已退役 1.5.20-v2 / 非法预设。
        for payload in [
            json!({"email": "cc-u@example.invalid", "setup_token": "synthetic", "agy_oauth_unified": true}),
            json!({"email": "cc-k@example.invalid", "setup_token": "synthetic", "agy_kernel_preset": "1.6.1-v2"}),
            json!({"platform": "antigravity", "auth_type": "oauth", "email": "agy-1520@example.invalid",
                   "access_token": "at", "refresh_token": "rt", "agy_kernel_preset": "1.5.20-v2"}),
            json!({"platform": "antigravity", "auth_type": "oauth", "email": "agy-bad@example.invalid",
                   "access_token": "at", "refresh_token": "rt", "agy_kernel_preset": "1.5.9"}),
        ] {
            let (status, _) = account_admin_json(&app, Method::POST, "/admin/accounts", payload).await;
            assert_eq!(status, StatusCode::BAD_REQUEST);
        }

        // 3. runtime_account_config 对含 initial_kernel_preset='1.6.1-v2' 的 AGY 账号输出该字段；
        //    PUT 更新路由拒收新建专属字段 agy_oauth_unified / agy_kernel_preset。
        let (status, saved) = account_admin_json(
            &app,
            Method::POST,
            "/admin/accounts",
            json!({"email": "agy-preset@example.invalid", "setup_token": "synthetic"}),
        )
        .await;
        assert_eq!(status, StatusCode::CREATED);
        let id = saved["id"].as_i64().unwrap();
        sqlx::query(
            "UPDATE accounts SET platform='antigravity',auth_type='oauth',usage_data=$2 WHERE id=$1",
        )
        .bind(id)
        .bind(json!({"platform": "antigravity", "oauth_unified": true, "initial_kernel_preset": "1.6.1-v2"}).to_string())
        .execute(&pool)
        .await
        .unwrap();
        sqlx::query(
            "INSERT INTO account_credential_states(account_id,generation,phase,updated_at_ms) VALUES($1,1,'ready',0)",
        )
        .bind(id)
        .execute(&pool)
        .await
        .unwrap();

        let (status, cfg) = account_admin_json(
            &app,
            Method::GET,
            &format!("/admin/runtime/accounts/{id}/config"),
            Value::Null,
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(cfg["initial_kernel_preset"], "1.6.1-v2");

        for forbidden_edit in [
            json!({"agy_oauth_unified": false}),
            json!({"agy_kernel_preset": "1.5.20-v2"}),
        ] {
            let (status, _) = account_admin_json(
                &app,
                Method::PUT,
                &format!("/admin/accounts/{id}"),
                forbidden_edit,
            )
            .await;
            assert_eq!(status, StatusCode::BAD_REQUEST);
        }
    }

    /// 真实路由层同时受理 `/v1/messages/count_tokens` 与尾斜杠 `/v1/messages/count_tokens/`，返回 AGY 本地估算 200 而非误落入 fallback 503。
    /// @return 无。
    #[tokio::test]
    async fn count_tokens_trailing_slash_routes_to_count_tokens_handler() {
        let (app, gateway, settings_store, pool, _) = test_router_with_scheduling(true).await;
        settings_store
            .upsert_many(&HashMap::from([(
                "allowed_claude_code_versions".into(),
                "2.1.89-2.1.354".into(),
            )]))
            .await
            .unwrap();
        gateway.reload_access_policy().await.unwrap();
        let (status, created) = account_admin_json(
            &app,
            Method::POST,
            "/admin/accounts",
            json!({"email":"agy-count-slash@example.invalid","setup_token":"synthetic"}),
        )
        .await;
        assert_eq!(status, StatusCode::CREATED);
        let id = created["id"].as_i64().unwrap();
        let usage = json!({
            "platform": "antigravity",
            "capabilities": {
                "source": "agy:1.6.1:native",
                "model_mappings": {
                    "gemini-4-neon": "MODEL_PLACEHOLDER_M325",
                },
            }
        });
        sqlx::query(
            "UPDATE accounts SET platform='antigravity', auth_type='oauth', usage_data=$1 WHERE id=$2",
        )
        .bind(usage.to_string())
        .bind(id)
        .execute(&pool)
        .await
        .unwrap();
        sqlx::query(
            "INSERT INTO account_credential_states(account_id,generation,phase,updated_at_ms) VALUES($1,1,'ready',0)",
        )
        .bind(id)
        .execute(&pool)
        .await
        .unwrap();
        let (status, tok) = account_admin_json(
            &app,
            Method::POST,
            "/admin/tokens",
            json!({"name": "count-slash-tok"}),
        )
        .await;
        assert_eq!(status, StatusCode::CREATED);
        let key = tok["token"].as_str().unwrap().to_owned();

        let payload = serde_json::to_vec(&json!({
            "model": "gemini-4-neon",
            "messages": [{"role": "user", "content": "统计 token 数量"}],
        }))
        .unwrap();
        let mut counts = Vec::new();
        for uri in ["/v1/messages/count_tokens", "/v1/messages/count_tokens/"] {
            let resp = app
                .clone()
                .oneshot(
                    Request::builder()
                        .method(Method::POST)
                        .uri(uri)
                        .header("x-api-key", &key)
                        .header(header::CONTENT_TYPE, "application/json")
                        .header(header::USER_AGENT, "claude-code/2.1.354")
                        .body(Body::from(payload.clone()))
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(resp.status(), StatusCode::OK, "uri={uri}");
            let body: Value =
                serde_json::from_slice(&body::to_bytes(resp.into_body(), 4096).await.unwrap())
                    .unwrap();
            let input_tokens = body["input_tokens"].as_u64().unwrap();
            assert!(input_tokens > 0, "uri={uri}");
            counts.push(input_tokens);
        }
        assert_eq!(counts[0], counts[1]);
    }

    #[tokio::test]
    async fn list_get_and_scheduling_reflect_credential_ownership_and_refresh_pending() {
        use sha2::{Digest, Sha256};

        let (app, _gateway, _settings, pool, svc) = test_router_with_scheduling(true).await;
        let expires_at = (Utc::now() + ChronoDuration::hours(2)).timestamp_millis();
        let (status, created) = account_admin_json(
            &app,
            Method::POST,
            "/admin/accounts",
            json!({
                "name": "reconcile-view-test",
                "email": "reconcile-view@example.invalid",
                "auth_type": "oauth",
                "access_token": "at-view",
                "refresh_token": "rt-view",
                "expires_at": expires_at
            }),
        )
        .await;
        assert_eq!(status, StatusCode::CREATED, "body={created}");
        let id = created["id"].as_i64().unwrap();
        let account = svc.get_account(id).await.unwrap();

        let fetch_json = |uri: String| {
            let app = app.clone();
            async move {
                let (status, value) = account_admin_json(&app, Method::GET, &uri, Value::Null).await;
                assert_eq!(status, StatusCode::OK, "uri={uri} body={value}");
                value
            }
        };

        // 1. 初始无归属且无 pending：三端均为 ready。
        let sched = fetch_json(format!("/admin/accounts/{id}/scheduling")).await;
        assert_eq!(sched["summary"]["capacity"]["reason"], "ready");
        let single = fetch_json(format!("/admin/accounts/{id}")).await;
        assert!(single["credential_ownership"].is_null());
        assert_eq!(single["oauth_refresh_pending"], false);

        // 2. 写入 tui_oauth_refresh.pending=1（独立账号）：列表、单账号与调度均反映 pending 与 account_unavailable。
        let rt_hash = hex::encode(Sha256::digest(account.refresh_token.as_bytes()));
        sqlx::query(
            "INSERT INTO tui_oauth_refresh (account_id,refresh_sha256,rejected_access_sha256,pending) VALUES ($1,$2,'',1)",
        )
        .bind(id)
        .bind(&rt_hash)
        .execute(&pool)
        .await
        .unwrap();
        let list = fetch_json("/admin/accounts?page=1&page_size=12".into()).await;
        let row = list["data"].as_array().unwrap().iter().find(|r| r["id"] == id).unwrap();
        assert_eq!(row["oauth_refresh_pending"], true);
        assert_eq!(row["v3_scheduling"]["capacity"]["reason"], "account_unavailable");
        assert_eq!(row["v3_scheduling"]["capacity"]["immediate"], false);
        assert_eq!(row["v3_scheduling"]["capacity"]["can_queue"], false);
        let single = fetch_json(format!("/admin/accounts/{id}")).await;
        assert_eq!(single["oauth_refresh_pending"], true);
        let sched = fetch_json(format!("/admin/accounts/{id}/scheduling")).await;
        assert_eq!(sched["summary"]["capacity"]["reason"], "account_unavailable");
        sqlx::query("DELETE FROM tui_oauth_refresh WHERE account_id=$1")
            .bind(id)
            .execute(&pool)
            .await
            .unwrap();

        // 3. 覆盖受管归属各阶段（reconcile / handoff / reauth / local / 损坏记录）与恢复 ready。
        let op = "a".repeat(32);
        let identity = json!({
            "deployment_id": "test-deploy",
            "environment_id": "c".repeat(32),
            "bench_account_id": 24,
            "device_id": "b".repeat(64),
            "email": account.email,
            "account_uuid": Uuid::new_v4().to_string(),
            "organization_uuid": Value::Null
        });
        for (owner, phase) in [
            ("gateway", "reconcile"),
            ("gateway", "handoff"),
            ("gateway", "reauth"),
            ("local", "ready"),
        ] {
            let record = json!({
                "protocol": 1,
                "account_id": id,
                "identity": identity,
                "owner": owner,
                "phase": phase,
                "generation": op,
                "operation_id": op,
                "direction": "attach",
                "lease_owner": Value::Null
            });
            sqlx::query(
                "INSERT INTO oauth_account_ownerships(account_id,record_json) VALUES($1,$2)
                 ON CONFLICT(account_id) DO UPDATE SET record_json=excluded.record_json",
            )
            .bind(id)
            .bind(record.to_string())
            .execute(&pool)
            .await
            .unwrap();
            let list = fetch_json("/admin/accounts?page=1&page_size=12".into()).await;
            let row = list["data"].as_array().unwrap().iter().find(|r| r["id"] == id).unwrap();
            assert_eq!(row["credential_ownership"]["owner"], owner);
            assert_eq!(row["credential_ownership"]["phase"], phase);
            assert_eq!(row["v3_scheduling"]["capacity"]["reason"], "account_unavailable");
            let single = fetch_json(format!("/admin/accounts/{id}")).await;
            assert_eq!(single["credential_ownership"]["owner"], owner);
            assert_eq!(single["credential_ownership"]["phase"], phase);
            let sched = fetch_json(format!("/admin/accounts/{id}/scheduling")).await;
            assert_eq!(sched["summary"]["capacity"]["reason"], "account_unavailable");
        }

        // 损坏记录：单账号读取与列表同构降级，且调度不可用。
        sqlx::query("UPDATE oauth_account_ownerships SET record_json='broken-json' WHERE account_id=$1")
            .bind(id)
            .execute(&pool)
            .await
            .unwrap();
        let single = fetch_json(format!("/admin/accounts/{id}")).await;
        assert_eq!(single["credential_ownership"]["protocol"], 0);
        assert_eq!(single["credential_ownership"]["owner"], "unknown");
        assert_eq!(single["credential_ownership"]["phase"], "reconcile");
        let sched = fetch_json(format!("/admin/accounts/{id}/scheduling")).await;
        assert_eq!(sched["summary"]["capacity"]["reason"], "account_unavailable");

        // 恢复 gateway/ready 后重新变为 ready，并验证独立模式 recover-refresh 路由返回 already_ready。
        let ready = json!({
            "protocol": 1,
            "account_id": id,
            "identity": identity,
            "owner": "gateway",
            "phase": "ready",
            "generation": op,
            "operation_id": op,
            "direction": "attach",
            "lease_owner": Value::Null
        });
        sqlx::query("UPDATE oauth_account_ownerships SET record_json=$1 WHERE account_id=$2")
            .bind(ready.to_string())
            .bind(id)
            .execute(&pool)
            .await
            .unwrap();
        let sched = fetch_json(format!("/admin/accounts/{id}/scheduling")).await;
        assert_eq!(sched["summary"]["capacity"]["reason"], "ready");

        let (recover_status, recover_body) = account_admin_json(
            &app,
            Method::POST,
            &format!("/admin/accounts/{id}/oauth-credentials/recover-refresh"),
            json!({}),
        )
        .await;
        assert_eq!(recover_status, StatusCode::OK);
        assert_eq!(recover_body["outcome"], "already_ready");

        let (bad_gen_status, _) = account_admin_json(
            &app,
            Method::POST,
            &format!("/admin/accounts/{id}/oauth-credentials/recover-refresh"),
            json!({"expected_generation": "not-hex"}),
        )
        .await;
        assert_eq!(bad_gen_status, StatusCode::BAD_REQUEST);
    }
}
