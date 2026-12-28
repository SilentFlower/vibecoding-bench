//! 账号发送器内部 HTTP 服务与路由入口。

use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use axum::body::{Body, Bytes, to_bytes};
use axum::extract::{DefaultBodyLimit, Request, State};
use axum::http::{HeaderMap, HeaderValue, StatusCode, header::CONTENT_LENGTH};
use axum::middleware::{Next, from_fn, from_fn_with_state};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use futures_util::{StreamExt, stream::unfold};
use serde::Deserialize;
use serde_json::{Value, json};
use subtle::ConstantTimeEq;
use tokio::net::TcpListener;
#[cfg(unix)]
use tokio::signal::unix::{SignalKind, signal};
use tokio::sync::{OwnedRwLockReadGuard, RwLock};
use tokio::time::{Instant, timeout, timeout_at};
use uuid::Uuid;

use crate::agy_runtime::{AgyCancelOutcome, AgyPool, CANCEL_AWAIT_BUDGET};
use crate::native_runtime::{NativePool, NativeSubmission};
#[cfg(target_os = "linux")]
use crate::tui_sender::TuiSender;
use sender_protocol::agy_contract::{
    AGY_REQUEST_SECONDS, AGY_TUI_STREAM_SECONDS, AgyOperation, AgySession, AgySubmission,
    AgyToolCompletion,
};
use sender_protocol::background::{BACKGROUND_HEADER, BackgroundPurpose};
use sender_protocol::error::AppError;
use sender_protocol::model::RequestLogMode;
use sender_protocol::native_contract::{
    NativeIdlePolicy, NativePreparation, NativePreparationControl, NativePreparationStatus,
    NativeReadinessStatus, NativeSourceVersion, validate_idle_timeout,
};
use sender_protocol::tlsfp::{TlsProfileId, get_background_request_client_for_profile};
use sender_protocol::wire::{
    AGY_AWAIT_FINALIZED, AGY_CLIENT_EXTENSION_HEADER, AGY_FIRST_OUTPUT_TIMEOUT,
    AGY_MESSAGES_HISTORY_HEADER, AGY_NATIVE_DEFAULTS_HEADER, AGY_TOOL_FINALIZATION_FAILED,
    AGY_TOOL_INPUT_REJECTION, AGY_TOOL_TURN_MISSING, AGY_TUI_PREVIOUS_HEADER,
    AGY_TUI_PROJECTION_HEADER, AGY_TUI_REVISION_HEADER, AGY_TUI_TOOL_HISTORY_VERIFIED_HEADER,
    AgyCancellation, ERROR_HEADER, INTERNAL_BODY_ENCODING_HEADER, META_HEADER, PreparedRequest,
    REQUEST_BUDGET_MS, SENDER_BODY_LIMIT, SenderConfig, TUI_ACCOUNT_EXPIRY, TUI_ACCOUNT_MODEL,
    TUI_CAPTURE, TUI_PREPARE_DETAIL, TUI_PREPARE_REASON, TuiReceiptProbe, TuiSenderStatus,
    TuiV2Unavailable, agy_tui_session, decode_agy_client_cwd, now_ms, record_headers,
    record_response_headers, send_background_with_client, send_direct, tui_binding_present,
    tui_projection_marker, tui_source_deadline, tui_v2_sender_status, validate_request,
    validate_request_budget,
};
use sender_protocol::zstd_codec::{RequestBodyCodecError, decode_zstd_bounded};

/// 账号发送器运行状态；活跃计数覆盖响应流生命周期。
#[derive(Clone)]
struct SenderState {
    config_path: String,
    native_pool: Arc<NativePool>,
    agy_pool: Arc<AgyPool>,
    native_transition: Arc<RwLock<()>>,
    active: Arc<AtomicU64>,
    evidence_error: Arc<AtomicBool>,
    evidence_lock: Arc<Mutex<()>>,
    #[cfg(target_os = "linux")]
    tui: Arc<TuiSender>,
}

struct ActiveRequest(Arc<AtomicU64>);

impl Drop for ActiveRequest {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::SeqCst);
    }
}

/// 读取账号角色当前冻结的私有发送配置。@param path 私有路径。@return 已校验配置。
pub fn read_config(path: &str) -> Result<SenderConfig, AppError> {
    Ok(read_sender_document(path)?.config)
}

#[derive(Deserialize)]
struct SenderDocument {
    #[serde(flatten)]
    config: SenderConfig,
    #[cfg(target_os = "linux")]
    tui_v2: Option<Value>,
}

fn read_sender_document(path: &str) -> Result<SenderDocument, AppError> {
    let bytes = std::fs::read(path)
        .map_err(|_| AppError::ServiceUnavailable("sender configuration unavailable".into()))?;
    let mut document: SenderDocument = serde_json::from_slice(&bytes)
        .map_err(|_| AppError::ServiceUnavailable("invalid sender configuration".into()))?;
    let config = &mut document.config;
    if let Some(agy) = &config.agy {
        agy.validate()?;
        if config.native.is_some() {
            return Err(AppError::ServiceUnavailable(
                "账号发送器平台配置冲突".into(),
            ));
        }
    }
    if let Some(native) = &mut config.native {
        // 历史字段兼容解码，执行身份统一由本平台固定清单决定。
        native.release = None;
        native.kernel_generation = None;
        // 老安装表可把 293 单独登记，剩余条目均为退役内核。280 单版根路径保留原身份，按不可用处理。
        if let Some(runtime) = native.runtimes.remove(&NativeSourceVersion::Cc293) {
            native.binary_path = runtime.binary_path;
            native.source_version = NativeSourceVersion::Cc293;
        }
        native.runtimes.clear();
    }
    Ok(document)
}

fn authenticate(headers: &HeaderMap, config: &SenderConfig) -> Result<(), AppError> {
    let actual = headers
        .get("authorization")
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.strip_prefix("Bearer "))
        .unwrap_or_default();
    if config.binding.secret.len() < 32
        || !bool::from(actual.as_bytes().ct_eq(config.binding.secret.as_bytes()))
    {
        return Err(AppError::Unauthorized);
    }
    Ok(())
}

/// 在读取私有 POST 正文前验证账号证明，handler 仍在提交前重读当前配置。
/// @param state 发送器状态。@param request 未读取的请求。@param next 下游路由。
/// @return 已授权的处理结果，或发送前拒绝。
async fn authenticate_sender_post(
    State(state): State<SenderState>,
    request: Request,
    next: Next,
) -> Response {
    let authenticated =
        read_config(&state.config_path).and_then(|config| authenticate(request.headers(), &config));
    match authenticated {
        Ok(()) => next.run(request).await,
        Err(error) => {
            let mut response = error.into_response();
            response
                .headers_mut()
                .insert(ERROR_HEADER, HeaderValue::from_static("before-send"));
            response
        }
    }
}

/// 在 Bearer 鉴权之后按需有界解压网关发来的内部 Zstd 请求体；未携带内部编码头时零拷贝直通。
/// @param request 已通过账号发送器鉴权的私有 POST 请求。@param next 下游路由处理。
/// @return 下游响应，或在解码/超限失败时返回带 `before-send` 标记的拒绝响应。
async fn decompress_sender_post(request: Request, next: Next) -> Response {
    if !request.headers().contains_key(INTERNAL_BODY_ENCODING_HEADER) {
        return next.run(request).await;
    }
    let reject = |mut response: Response| {
        response
            .headers_mut()
            .insert(ERROR_HEADER, HeaderValue::from_static("before-send"));
        response
    };
    let mut values = request
        .headers()
        .get_all(INTERNAL_BODY_ENCODING_HEADER)
        .iter();
    let valid = values.next().is_some_and(|value| {
        value
            .to_str()
            .ok()
            .is_some_and(|token| token.trim().eq_ignore_ascii_case("zstd"))
            && values.next().is_none()
    });
    if !valid {
        return reject(AppError::BadRequest("内部请求体压缩编码头无效".into()).into_response());
    }
    let (mut parts, body) = request.into_parts();
    let compressed = match to_bytes(body, SENDER_BODY_LIMIT).await {
        Ok(bytes) => bytes,
        Err(_) => {
            return reject(
                (StatusCode::PAYLOAD_TOO_LARGE, "内部压缩请求体超出发送器上限").into_response(),
            );
        }
    };
    let decoded = match tokio::task::spawn_blocking(move || {
        decode_zstd_bounded(&compressed, SENDER_BODY_LIMIT)
    })
    .await
    {
        Ok(Ok(bytes)) => bytes,
        Ok(Err(RequestBodyCodecError::TooLarge)) => {
            return reject(
                (StatusCode::PAYLOAD_TOO_LARGE, "内部解压后请求体超出发送器上限").into_response(),
            );
        }
        Ok(Err(RequestBodyCodecError::InvalidBody)) => {
            return reject(AppError::BadRequest("内部 Zstd 请求体解码失败".into()).into_response());
        }
        Ok(Err(_)) | Err(_) => {
            return reject(
                AppError::ServiceUnavailable("内部请求体解压服务暂不可用".into()).into_response(),
            );
        }
    };
    // 清除单跳编码头与旧长度，确保下游 Json/Bytes/tui_prepare 看到的请求与未压缩时逐字节一致。
    parts.headers.remove(INTERNAL_BODY_ENCODING_HEADER);
    parts.headers.remove(CONTENT_LENGTH);
    next.run(Request::from_parts(parts, Body::from(decoded)))
        .await
}

async fn status(
    State(state): State<SenderState>,
    headers: HeaderMap,
) -> Result<Json<Value>, AppError> {
    let document = read_sender_document(&state.config_path)?;
    let config = &document.config;
    authenticate(&headers, config)?;
    #[cfg(target_os = "linux")]
    let receipt_probe = TuiReceiptProbe::from_headers(&headers)?;
    #[cfg(target_os = "linux")]
    if receipt_probe.as_ref().and_then(|probe| probe.previous_generation)
        .is_some_and(|source| source == 0 || source >= config.binding.generation)
    {
        return Err(AppError::BadRequest("V2 回执探测代次无效".into()));
    }
    let tui_v2 = tui_v2_sender_status(config);
    let active = state
        .active
        .load(Ordering::SeqCst)
        .max(state.agy_pool.active().await);
    #[cfg(target_os = "linux")]
    let (tui_v2, active) = {
        let mut status = tui_v2;
        let mut tui_active = state.tui.active();
        if status["reason"] == json!(TuiV2Unavailable::MessagesToolAndUsageEventsUnavailable)
            && let Some(configuration) = document.tui_v2.as_ref()
        {
            let source_deadline = tui_source_deadline(&headers)?;
            match state
                .tui
                .status(
                    &config.binding,
                    Some(configuration),
                    receipt_probe.as_ref(),
                    source_deadline,
                )
                .await
            {
                Ok(TuiSenderStatus {
                    idle,
                    receipt_idle,
                    receipt_parked,
                    agent_summary,
                    system_prompt_policy,
                    subagent_prompt,
                    direct_https,
                    sender_body_zstd: _,
                    cli_version,
                }) => {
                    if agent_summary {
                        status["agent_summary_protocol"] = json!(1);
                    }
                    if system_prompt_policy {
                        status["client_system_prompt_policy_protocol"] = json!(1);
                    }
                    if subagent_prompt {
                        status["subagent_prompt_protocol"] = json!(1);
                    }
                    if direct_https {
                        status["direct_https_protocol"] = json!(1);
                    }
                    if let Some(version) = cli_version {
                        status["cli_version"] = json!(version);
                    }
                    status["ready"] = json!(true);
                    status["idle"] = json!(idle);
                    if let Some(receipt_idle) = receipt_idle {
                        // 此处的 active 仅统计非 V2 请求，回执空闲由 V2 会话独立证明。
                        status["receipt_idle"] = json!(receipt_idle);
                    }
                    if receipt_parked {
                        status["receipt_parked"] = json!(true);
                    }
                    status["event_source"] = json!("local_unix");
                    status.as_object_mut().unwrap().remove("reason");
                    tui_active = state.tui.active().max(u64::from(!idle));
                }
                Err(reason) => status["reason"] = json!(reason),
            }
        }
        (status, active + tui_active)
    };
    Ok(Json(serde_json::json!({"active": active,
        "environment_id": config.binding.environment_id, "generation": config.binding.generation,
        "tui_v2": tui_v2,
        "evidence_ok": !state.evidence_error.load(Ordering::SeqCst),
        "sender_body_zstd_protocol": 1,
        "agy_capture_available": config.agy.is_some() && config.native_capture_dir.is_some(),
        "agy":if config.agy.is_some() {Some(state.agy_pool.status(config).await)} else {None}})))
}

#[cfg(target_os = "linux")]
fn tui_document(state: &SenderState, headers: &HeaderMap) -> Result<SenderDocument, AppError> {
    let document = read_sender_document(&state.config_path)?;
    authenticate(headers, &document.config)?;
    if headers.get_all("authorization").iter().count() != 1 || document.config.agy.is_some() {
        return Err(AppError::Unauthorized);
    }
    if !tui_binding_present(&document.config.binding) {
        return Err(AppError::ServiceUnavailable(
            "V2 账号发送器绑定未通过校验".into(),
        ));
    }
    Ok(document)
}

#[cfg(target_os = "linux")]
async fn tui_prepare(
    State(state): State<SenderState>,
    request: Request,
) -> Result<Response, AppError> {
    let document = tui_document(&state, request.headers())?;
    let prepared = state
        .tui
        .prepare(&document.config.binding, document.tui_v2.as_ref(), request)
        .await;
    match prepared {
        Err(
            error @ (AppError::TuiInput { .. }
            | AppError::TuiSubagentCapacity
            | AppError::TuiSubagentAmbiguous
            | AppError::TuiProviderBackoff { .. }),
        ) => {
            let (reason, detail) = match error {
                AppError::TuiInput { code, detail, .. } => (code, detail),
                AppError::TuiSubagentCapacity => ("subagent_capacity", None),
                AppError::TuiProviderBackoff { .. } => ("local_provider_backoff", None),
                _ => ("subagent_ambiguous", None),
            };
            let mut reply = error.into_response();
            reply
                .headers_mut()
                .insert(TUI_PREPARE_REASON, HeaderValue::from_static(reason));
            if let Some(detail) = detail {
                reply
                    .headers_mut()
                    .insert(TUI_PREPARE_DETAIL, HeaderValue::from_static(detail));
            }
            Ok(reply)
        }
        Ok(mut reply)
            if document.config.native_capture_dir.is_none()
                && reply.headers().contains_key(TUI_CAPTURE) =>
        {
            reply
                .headers_mut()
                .insert(TUI_CAPTURE, HeaderValue::from_static("disabled"));
            Ok(reply)
        }
        other => other,
    }
}

#[cfg(target_os = "linux")]
async fn tui_control_request(request: Request, rejection: &str) -> Result<HeaderMap, AppError> {
    let (parts, body) = request.into_parts();
    // 认证中间件已核验账号。空分块流须读到结束，任何数据字节都拒绝。
    if !matches!(
        timeout(Duration::from_secs(2), to_bytes(body, 0)).await,
        Ok(Ok(_))
    ) {
        return Err(AppError::BadRequest(rejection.into()));
    }
    Ok(parts.headers)
}

#[cfg(target_os = "linux")]
async fn tui_send(
    State(state): State<SenderState>,
    request: Request,
) -> Result<Response, AppError> {
    let (headers, observation) = if tui_projection_marker(request.headers(), TUI_CAPTURE, "1") {
        // 采集信封由绑定的网关生成，先鉴权再读取有界正文；取消与旧版发送仍只接受空流。
        let document = tui_document(&state, request.headers())?;
        let deadline = TuiSender::capture_deadline(&document.config.binding, request.headers())?;
        let (parts, body) = request.into_parts();
        let value = timeout_at(
            deadline,
            to_bytes(body, sender_protocol::native_capture::SNAPSHOT_LIMIT),
        )
        .await
        .ok()
        .and_then(Result::ok)
        .and_then(|v| serde_json::from_slice(&v).ok())
        .ok_or_else(|| AppError::BadRequest("V2 采集信封无效".into()))?;
        (parts.headers, Some(value))
    } else {
        (
            tui_control_request(request, "V2 发送只接收原预留信封").await?,
            None,
        )
    };
    // 读完结束符后重读配置，避免把在途的旧信封交给新代。
    let document = tui_document(&state, &headers)?;
    state
        .tui
        .send(
            &document.config.binding,
            document.tui_v2.as_ref(),
            &headers,
            document
                .config
                .native_capture_dir
                .map(std::path::PathBuf::from)
                .zip(observation),
        )
        .await
}

#[cfg(target_os = "linux")]
async fn tui_cancel(
    State(state): State<SenderState>,
    request: Request,
) -> Result<StatusCode, AppError> {
    let headers = tui_control_request(request, "V2 取消只接收原预留信封").await?;
    let document = tui_document(&state, &headers)?;
    state.tui.cancel(&document.config.binding, &headers).await
}

#[cfg(target_os = "linux")]
async fn tui_repair(
    State(state): State<SenderState>,
    request: Request,
) -> Result<Response, AppError> {
    let headers = tui_control_request(request, "V2 签名修复只接收原预留信封").await?;
    let document = tui_document(&state, &headers)?;
    state.tui.repair(&document.config.binding, &headers).await
}

async fn forward(State(state): State<SenderState>, headers: HeaderMap, body: Bytes) -> Response {
    let mut submitted = false;
    let result =
        async {
            let mut config = read_config(&state.config_path)?;
            authenticate(&headers, &config)?;
            // 旧内核标记永远不获发送许可，升级期间的原轮由所属代次排空。
            if headers.contains_key(TUI_ACCOUNT_MODEL) || headers.contains_key(TUI_ACCOUNT_EXPIRY) {
                return Err(AppError::BadRequest("V2 模型请求须经账号 CLI 直发".into()));
            }
            if config.agy.is_some() {
                return Err(AppError::BadRequest("AGY账号只接受对应原生执行协议".into()));
            }
            if state.evidence_error.load(Ordering::SeqCst) {
                return Err(AppError::ServiceUnavailable(
                    "API evidence requires maintenance".into(),
                ));
            }
            let meta = headers
                .get(META_HEADER)
                .and_then(|value| value.to_str().ok())
                .ok_or_else(|| AppError::BadRequest("missing runtime request".into()))?;
            let bytes = STANDARD
                .decode(meta)
                .map_err(|_| AppError::BadRequest("invalid runtime request".into()))?;
            let prepared: PreparedRequest = serde_json::from_slice(&bytes)
                .map_err(|_| AppError::BadRequest("invalid runtime request".into()))?;
            let purpose = headers
                .get(BACKGROUND_HEADER)
                .map(|value| {
                    if headers.get_all(BACKGROUND_HEADER).iter().count() != 1 {
                        return Err(AppError::BadRequest("后台发送动作头重复".into()));
                    }
                    let value = value
                        .to_str()
                        .map_err(|_| AppError::BadRequest("后台发送动作头无效".into()))?;
                    BackgroundPurpose::parse(value)
                })
                .transpose()?;
            if let Some(purpose) = purpose {
                config.allowed_origin = purpose.validate(&prepared.method, &prepared.target_url)?;
            }
            let deadline = validate_request(&prepared, &config)?;
            state.active.fetch_add(1, Ordering::SeqCst);
            let guard = ActiveRequest(state.active.clone());
            let upstream = if purpose.is_some() {
                // 后台通道（如 OAuth 刷新）在确定零 HTTP 字节写出的客户端构造与建连前失败时保留 before-send，
                // 避免代理瞬断误锁一次性 RT；外层超时或写后异常仍保守置位 submitted=true 签发 uncertain。
                let client = get_background_request_client_for_profile(
                    &config.proxy_url,
                    prepared.tls_profile,
                )
                .map_err(|_| AppError::ServiceUnavailable("后台账号客户端不可用".into()))?;
                match timeout_at(
                    deadline,
                    send_background_with_client(&client, &prepared, body.to_vec()),
                )
                .await
                {
                    Ok(Ok(upstream)) => {
                        submitted = true;
                        upstream
                    }
                    Ok(Err(error @ (AppError::BadRequest(_) | AppError::ServiceUnavailable(_)))) => {
                        return Err(error);
                    }
                    Ok(Err(error)) => {
                        submitted = true;
                        return Err(error);
                    }
                    Err(_) => {
                        submitted = true;
                        return Err(AppError::BadGateway(
                            "upstream submission status unknown".into(),
                        ));
                    }
                }
            } else {
                submitted = true;
                timeout_at(deadline, send_direct(&config.proxy_url, &prepared, body.to_vec()))
                    .await
                    .map_err(|_| AppError::BadGateway("upstream submission status unknown".into()))??
            };
            let code = upstream.status();
            {
                let _lock = state.evidence_lock.lock().unwrap();
                // 遥测、usage和刷新成功不能充当模型额度恢复证据。
                if (purpose.is_none() || purpose == Some(BackgroundPurpose::TokenTest))
                    && record_headers(&config, &prepared, &upstream).is_err()
                {
                    // 当前 API 响应仍保持原样，故障通过健康状态阻止下一作业或新提交。
                    state.evidence_error.store(true, Ordering::SeqCst);
                }
            }
            let response_headers = upstream.headers().clone();
            // guard 跟随流；下游取消会 drop reqwest 流并关闭该响应，不在这里重放。
            let stream = unfold(
                (upstream.bytes_stream(), guard),
                |(mut stream, guard)| async move {
                    stream.next().await.map(|item| (item, (stream, guard)))
                },
            );
            let mut response = Response::new(Body::from_stream(stream));
            *response.status_mut() = code;
            *response.headers_mut() = response_headers;
            response.headers_mut().remove("transfer-encoding");
            // 发送状态由本地发送器签发，不能采用上游响应中的同名头。
            response.headers_mut().remove(ERROR_HEADER);
            Ok::<Response, AppError>(response)
        }
        .await;
    result.unwrap_or_else(|error| {
        let mut response = error.into_response();
        response.headers_mut().insert(
            ERROR_HEADER,
            if submitted {
                "uncertain"
            } else {
                "before-send"
            }
            .parse()
            .unwrap(),
        );
        response
    })
}

async fn native_status(
    State(state): State<SenderState>,
    headers: HeaderMap,
) -> Result<Json<Value>, AppError> {
    let config = read_config(&state.config_path)?;
    authenticate(&headers, &config)?;
    let native = config
        .native
        .as_ref()
        .ok_or_else(|| AppError::ServiceUnavailable("未配置原生运行时".into()))?;
    if state.evidence_error.load(Ordering::SeqCst) {
        return Err(AppError::ServiceUnavailable("账号证据写入异常".into()));
    }
    let available = state.native_pool.verify(native).is_ok();
    let mut version = json!({"available":available,"version":"2.1.293"});
    if available {
        // 新字段随已核验制品声明，未就绪的版本继续沿历史状态合同。
        version["ignore_system_prompt_protocol"] = json!(1);
        version["subagent_prompt_protocol"] = json!(1);
    }
    Ok(Json(
        serde_json::json!({"raw_input_protocol":1,"version":"2.1.293","environment_id":config.binding.environment_id,"generation":config.binding.generation,
            "sender_body_zstd_protocol":1,
            "versions":{"2.1.293":version},
            "release":config.native.as_ref().and_then(|native| native.release.as_ref()),
            "tls_observer":state.native_pool.tls_status(&config)}),
    ))
}

/// 在现有服务鉴权与绑定边界内执行零模型准备。
/// @param state sender 状态。
/// @param headers 服务鉴权头。
/// @param preparation 账号身份和准备截止。
/// @return 实际进程握手结果。
async fn native_prepare(
    State(state): State<SenderState>,
    headers: HeaderMap,
    Json(preparation): Json<NativePreparation>,
) -> Result<Json<NativePreparationStatus>, AppError> {
    let _guard = state.native_transition.read().await;
    prepare_sender(&state, &headers, preparation).await
}

/// 在私有鉴权和精确绑定内只检查原生池，页面检查不触发进程启动。
/// @param state sender 状态。
/// @param headers 服务鉴权头。
/// @param preparation 当前身份和检查截止。
/// @return 实时进程状态。
async fn native_readiness(
    State(state): State<SenderState>,
    headers: HeaderMap,
    Json(preparation): Json<NativePreparation>,
) -> Result<Json<NativeReadinessStatus>, AppError> {
    let config = read_config(&state.config_path)?;
    authenticate(&headers, &config)?;
    preparation.source_version.require_executable()?;
    let pool = &state.native_pool;
    if state.evidence_error.load(Ordering::SeqCst) {
        return Err(AppError::ServiceUnavailable("账号证据写入异常".into()));
    }
    let identity = preparation_identity(preparation, &config);
    let deadline = validate_request(&identity.request, &config)?;
    let status = timeout_at(deadline, pool.readiness(&config, &identity))
        .await
        .map_err(|_| AppError::ServiceUnavailable("原生检查超时".into()))??;
    if serde_json::to_vec(&read_config(&state.config_path)?).ok()
        != serde_json::to_vec(&config).ok()
    {
        return Err(AppError::ServiceUnavailable(
            "原生检查期间环境配置已变化".into(),
        ));
    }
    Ok(Json(status))
}

/// 管理端在运行绑定内同步回收策略，保持账号身份和活动请求的原生命周期。
/// @param state 当前sender。@param headers 私有鉴权。@param policy 账号及代次绑定。
/// @return 已应用的秒数，错误绑定或非法值拒绝。
async fn native_idle_policy(
    State(state): State<SenderState>,
    headers: HeaderMap,
    Json(policy): Json<NativeIdlePolicy>,
) -> Result<Json<Value>, AppError> {
    let config = read_config(&state.config_path)?;
    authenticate(&headers, &config)?;
    if config.native.is_none()
        || policy.account_id != config.binding.account_id
        || policy.environment_id != config.binding.environment_id
        || policy.generation != config.binding.generation
    {
        return Err(AppError::ServiceUnavailable(
            "空闲策略环境归属已变化".into(),
        ));
    }
    validate_idle_timeout(policy.idle_timeout_secs)?;
    state.native_pool.set_idle_timeout(policy.idle_timeout_secs);
    Ok(Json(
        json!({"ok":true,"idle_timeout_secs":policy.idle_timeout_secs}),
    ))
}

async fn prepare_sender(
    state: &SenderState,
    headers: &HeaderMap,
    preparation: NativePreparation,
) -> Result<Json<NativePreparationStatus>, AppError> {
    let config = read_config(&state.config_path)?;
    authenticate(headers, &config)?;
    preparation.source_version.require_executable()?;
    let pool = &state.native_pool;
    if state.evidence_error.load(Ordering::SeqCst) {
        return Err(AppError::ServiceUnavailable("账号证据写入异常".into()));
    }
    pool.verify(
        config
            .native
            .as_ref()
            .ok_or_else(|| AppError::ServiceUnavailable("未配置原生运行时".into()))?,
    )?;
    // 这里只借用既有绑定与截止校验结构；input 没有业务正文，也不会进入 execute。
    let identity = preparation_identity(preparation, &config);
    let deadline = validate_request(&identity.request, &config)?;
    let status = pool.prepare(config.clone(), identity, deadline).await?;
    let current = read_config(&state.config_path)?;
    if serde_json::to_vec(&current).ok() != serde_json::to_vec(&config).ok() {
        return Err(AppError::ServiceUnavailable(
            "原生准备期间环境配置已变化".into(),
        ));
    }
    Ok(Json(status))
}

/// 准备和只读检查使用同一身份信封，避免字段映射分叉。
pub fn preparation_identity(preparation: NativePreparation, config: &SenderConfig) -> NativeSubmission {
    NativeSubmission {
        source_version: preparation.source_version,
        cache_ttl_rewrite: None,
        message_cache_policy: None,
        ingress_capture: None,
        log_mode: RequestLogMode::Info,
        request: PreparedRequest {
            account_id: preparation.account_id,
            environment_id: preparation.environment_id,
            generation: preparation.generation,
            request_id: preparation.preparation_id.clone(),
            deadline_unix_ms: preparation.deadline_unix_ms,
            method: "POST".into(),
            target_url: format!("{}/v1/messages", config.allowed_origin),
            headers: Vec::new(),
            preserve_header_casing: false,
            tls_profile: TlsProfileId::default(),
        },
        input: serde_json::json!({"schema_version":1,"request_id":preparation.preparation_id}),
        bearer: preparation.bearer,
        device_id: preparation.device_id,
        account_uuid: preparation.account_uuid,
        organization_uuid: preparation.organization_uuid,
        email: preparation.email,
        concurrency: preparation.concurrency,
    }
}

/// 只取消本账号及当前环境代次的准备。
/// @param state sender 状态。
/// @param headers 服务鉴权头。
/// @param control 准备归属和 UUID。
/// @return 已登记撤销，覆盖准备尚未到达的情况。
async fn native_prepare_cancel(
    State(state): State<SenderState>,
    headers: HeaderMap,
    Json(control): Json<NativePreparationControl>,
) -> Result<Json<Value>, AppError> {
    let config = read_config(&state.config_path)?;
    authenticate(&headers, &config)?;
    if control.account_id != config.binding.account_id
        || control.environment_id != config.binding.environment_id
        || control.generation != config.binding.generation
        || Uuid::parse_str(&control.preparation_id).is_err()
    {
        return Err(AppError::BadRequest("准备取消归属不匹配".into()));
    }
    control.source_version.require_executable()?;
    if !state.native_pool.cancel_preparation(&control) {
        return Err(AppError::ServiceUnavailable("原生准备撤销登记已满".into()));
    }
    Ok(Json(serde_json::json!({"cancelled":true})))
}

/// 沿现有账号鉴权和环境准入分派AGY私有请求。@param state 发送器。@param headers 服务证明。@param submission 冻结信封。@param operation 目标操作。@return 原生私有事件流。
async fn agy_operation(
    state: SenderState,
    headers: HeaderMap,
    mut submission: AgySubmission,
    operation: AgyOperation,
) -> Response {
    let mut started = false;
    let result = async {
        let transition = state.native_transition.clone().read_owned().await;
        let config = read_config(&state.config_path)?;
        authenticate(&headers, &config)?;
        let Some(native) = config.agy.as_ref() else {
            return Err(AppError::ServiceUnavailable(
                "该账号环境未配置AGY内核".into(),
            ));
        };
        let tui_generation = native.is_tui() && operation == AgyOperation::Generate;
        if tui_generation && headers.contains_key(AGY_NATIVE_DEFAULTS_HEADER) {
            // 忽略动作沿私有请求头传递。同形体关闭时也要保留策略信封，以取得空系统段回执。
            submission.system_prompt_policy.use_native_defaults = true;
        }
        let session = if tui_generation {
            agy_tui_session(&headers)?
        } else {
            None
        };
        let tui_attempt = headers.get(AGY_TUI_PREVIOUS_HEADER);
        let tui_revision = headers.get(AGY_TUI_REVISION_HEADER).map(|value| {
            value.to_str().ok().filter(|id| id.len() == 64 && id.bytes().all(|c| matches!(c, b'0'..=b'9' | b'a'..=b'f')))
                .ok_or_else(|| AppError::BadRequest("AGY TUI 工具修订无效".into()))
        }).transpose()?;
        if tui_attempt.is_some() != tui_revision.is_some()
            || tui_attempt.is_some() && (!native.is_tui() || operation != AgyOperation::Generate)
        {
            return Err(AppError::BadRequest("AGY TUI 原工具绑定已变化".into()));
        }
        let previous_tool_attempt = tui_attempt
            .map(|value| {
                value.to_str().ok().filter(|id| Uuid::parse_str(id).is_ok())
                    .ok_or_else(|| AppError::BadRequest("AGY TUI 工具尝试身份无效".into()))
            })
            .transpose()?;
        // 热工具续轮按目标排空监督器自身的 module_root 判定能力模块与流超时，不误用已切新的当前配置目录。
        let effective_module_root = state
            .agy_pool
            .route_module_root(
                &config,
                previous_tool_attempt.map(|attempt| (attempt, tui_revision)),
            )
            .await;
        // 协议来源取自已鉴权的网关。旧登记目录没有此适配模块，沿用原提交形状。
        submission.messages_history = tui_generation
            && headers
                .get(AGY_MESSAGES_HISTORY_HEADER)
                .is_some_and(|value| value == "1")
            && Path::new(&effective_module_root)
                .join("agy_runtime/tui_messages_history.py")
                .is_file();
        if submission.messages_history
            && let Some(raw) = headers.get(AGY_CLIENT_EXTENSION_HEADER)
        {
            let offset = raw
                .to_str()
                .ok()
                .and_then(|value| value.parse::<usize>().ok());
            if !submission.system_prompt_policy.use_native_defaults
                || submission.body.get("systemInstruction").is_some()
                || headers.get_all(AGY_CLIENT_EXTENSION_HEADER).iter().count() != 1
                || offset.is_none_or(|value| value == 0)
            {
                return Err(AppError::BadRequest("AGY 客户端扩展位置无效".into()));
            }
            submission.system_prompt_policy.client_extension_offset = offset;
        }
        submission.tui_tool_history_verified = headers
            .get(AGY_TUI_TOOL_HISTORY_VERIFIED_HEADER)
            .is_some_and(|value| value == "1");
        // 只读影子轮与非 V2 生成不注入工作目录纠偏，保持原会话缓存与隔离语义。
        submission.client_cwd = (tui_generation && !matches!(session, Some(AgySession::Shadow(_))))
            .then(|| decode_agy_client_cwd(&headers))
            .flatten();
        if matches!(session, Some(AgySession::Shadow(_)))
            && (previous_tool_attempt.is_some()
                || submission.tui_tool_followup
                || submission.tui_history_fork)
        {
            return Err(AppError::BadRequest(
                "AGY 只读快照不能认领工具或历史分叉".into(),
            ));
        }
        if submission.tui_history_fork
            && (!tui_generation || previous_tool_attempt.is_some() || submission.tui_tool_followup)
        {
            return Err(AppError::BadRequest(
                "AGY 独立历史需要同一 V2 公开会话".into(),
            ));
        }
        if submission.tui_tool_history_verified && !submission.tui_tool_followup
            || submission.tui_tool_followup
                && (!submission.messages_history
                    || session.is_none()
                    || previous_tool_attempt.is_some())
        {
            return Err(AppError::BadRequest(
                "AGY 独立追问需要原 V2 会话历史".into(),
            ));
        }
        let project_text = tui_generation
            && headers.get(AGY_TUI_PROJECTION_HEADER).is_some_and(|value| value == "1");
        let budget_ms = if project_text
            && Path::new(&effective_module_root)
                .join("agy_runtime/tui_stream.py")
                .is_file()
        {
            AGY_TUI_STREAM_SECONDS * 1000
        } else if operation == AgyOperation::Generate {
            AGY_REQUEST_SECONDS as u64 * 1000
        } else {
            REQUEST_BUDGET_MS
        };
        let now = Instant::now();
        let deadline =
            now + validate_request_budget(&submission.request, &config, now_ms(), budget_ms)?;
        submission.validate(now_ms())?;
        let target = reqwest::Url::parse(&submission.request.target_url)
            .map_err(|_| AppError::BadRequest("AGY目标无效".into()))?;
        if submission.request.method != "POST"
            || target.path() != "/v1internal:streamGenerateContent"
            || target.query().is_some()
        {
            return Err(AppError::BadRequest("AGY目标与冻结业务协议不符".into()));
        }
        state.active.fetch_add(1, Ordering::SeqCst);
        let guard = ActiveRequest(state.active.clone());
        submission.capture_enabled = submission.capture_enabled
            && operation != AgyOperation::Search
            && config.native_capture_dir.is_some();
        submission.full_egress = operation == AgyOperation::Generate
            && submission.capture_enabled
            && headers
                .get("x-v3-agy-egress-body")
                .is_some_and(|value| value == "full");
        // 由 AgyPool::submit 在真正跨越物理写入边界（重复登记或进入 stdin 写入）时才置位 started，
        // 避免写前拒绝（如 requires_reconciliation、旧代次未收口、启动超时等）误标 uncertain 导致网关锁死工具回执 409。
        let response = state
            .agy_pool
            .submit(
                &config,
                &state.config_path,
                submission,
                deadline,
                operation,
                session,
                previous_tool_attempt.map(|attempt| (attempt, tui_revision)),
                project_text,
                &mut started,
            )
            .await?;
        Ok::<Response, AppError>(hold_agy_stream(response, guard, transition))
    }
    .await;
    result.unwrap_or_else(|error| {
        let before_send = !started;
        let mut response = error.into_response();
        response.headers_mut().insert(
            ERROR_HEADER,
            if before_send { "before-send" } else { "uncertain" }
                .parse()
                .unwrap(),
        );
        response
    })
}

fn hold_agy_stream(
    response: Response,
    guard: ActiveRequest,
    transition: OwnedRwLockReadGuard<()>,
) -> Response {
    let (parts, body) = response.into_parts();
    let stream = unfold(
        (body.into_data_stream(), guard, transition),
        |(mut stream, guard, transition)| async move {
            stream
                .next()
                .await
                .map(|item| (item, (stream, guard, transition)))
        },
    );
    Response::from_parts(parts, Body::from_stream(stream))
}

/// 已退役 V1 预热兼容路由：鉴权后明确告知 AGY V2 随对话按需启动。
/// @param state 发送器。@param headers 服务证明。@return 固定 409/503 错误。
async fn agy_warm(
    State(state): State<SenderState>,
    headers: HeaderMap,
) -> Result<Response, AppError> {
    let _transition = state.native_transition.clone().read_owned().await;
    let config = read_config(&state.config_path)?;
    authenticate(&headers, &config)?;
    if config.agy.is_none() {
        return Err(AppError::ServiceUnavailable(
            "该账号环境未配置AGY内核".into(),
        ));
    }
    Err(AppError::Conflict("AGY V2 随对话按需启动".into()))
}

/// 已退役 V1 准备兼容路由：鉴权后明确告知 AGY V2 按需启动并执行对话请求。
/// @param state 发送器。@param headers 服务证明。@return 带写前错误标记的 400/503 响应。
async fn agy_prepare(State(state): State<SenderState>, headers: HeaderMap) -> Response {
    let result = async {
        let _transition = state.native_transition.clone().read_owned().await;
        let config = read_config(&state.config_path)?;
        authenticate(&headers, &config)?;
        if config.agy.is_none() {
            return Err(AppError::ServiceUnavailable(
                "该账号环境未配置AGY内核".into(),
            ));
        }
        Err(AppError::BadRequest("AGY V2 按需启动并执行对话请求".into()))
    }
    .await;
    result.unwrap_or_else(|error| {
        let mut response = error.into_response();
        response
            .headers_mut()
            .insert(ERROR_HEADER, "before-send".parse().unwrap());
        response
    })
}

/// 验证原环境并完成工具回填，独立于新凭据发布。@param state 发送器。@param headers 受信证明。@param input 原工具归属。@return 真实收口回执。
async fn agy_tools(
    State(state): State<SenderState>,
    headers: HeaderMap,
    Json(input): Json<AgyToolCompletion>,
) -> Result<Response, AppError> {
    let _transition = state.native_transition.clone().read_owned().await;
    let config = read_config(&state.config_path)?;
    authenticate(&headers, &config)?;
    if config.agy.is_none() {
        return Err(AppError::ServiceUnavailable("原AGY环境不可用".into()));
    }
    let deadline = validate_request(&input.request, &config)?;
    let target = reqwest::Url::parse(&input.request.target_url)
        .map_err(|_| AppError::BadRequest("AGY工具目标无效".into()))?;
    if input.request.method != "POST"
        || target.path() != "/v1internal:streamGenerateContent"
        || target.query().is_some()
    {
        return Err(AppError::BadRequest("AGY工具目标与原协议不符".into()));
    }
    state.active.fetch_add(1, Ordering::SeqCst);
    let _guard = ActiveRequest(state.active.clone());
    let result = match state.agy_pool.finish_tools(input, deadline).await {
        Err(error @ AppError::AgyToolTurnFailed) => {
            let mut response = error.into_response();
            response
                .headers_mut()
                .insert(AGY_TOOL_FINALIZATION_FAILED, HeaderValue::from_static("1"));
            return Ok(response);
        }
        Err(error @ AppError::AgyToolTurnMissing) => {
            let mut response = error.into_response();
            response
                .headers_mut()
                .insert(AGY_TOOL_TURN_MISSING, HeaderValue::from_static("1"));
            return Ok(response);
        }
        result => result?,
    };
    if let Some(code) = result["input_rejection"].as_str() {
        let mut response = AppError::BadRequest("AGY原工具轮拒绝回填".into()).into_response();
        if let Ok(value) = HeaderValue::from_str(code) {
            response
                .headers_mut()
                .insert(AGY_TOOL_INPUT_REJECTION, value);
        }
        return Ok(response);
    }
    Ok(Json(result).into_response())
}

/// 投递AGY模型业务。@param state 发送器。@param headers 服务证明。@param submission 冻结请求。@return 私有原生事件流。
async fn agy_generate(
    State(state): State<SenderState>,
    headers: HeaderMap,
    Json(submission): Json<AgySubmission>,
) -> Response {
    agy_operation(state, headers, submission, AgyOperation::Generate).await
}

/// 执行同代账号的原版搜索。@param state 发送器。@param headers 服务证明。
/// @param submission 查询和账号归属。@return 搜索收口事件流。
async fn agy_search(
    State(state): State<SenderState>,
    headers: HeaderMap,
    Json(submission): Json<AgySubmission>,
) -> Response {
    agy_operation(state, headers, submission, AgyOperation::Search).await
}

/// 核对原发送器、尝试及调用方，再向原监督器登记取消；携带 `x-v3-agy-await-finalized: 1` 时在统一短预算内对账终态。
/// @param state 发送器。@param headers 服务证明。@param input 原请求归属。@return 204（常规取消）或 200/202 对账响应。
async fn agy_cancel(
    State(state): State<SenderState>,
    headers: HeaderMap,
    Json(input): Json<AgyCancellation>,
) -> Result<Response, AppError> {
    let config = read_config(&state.config_path)?;
    authenticate(&headers, &config)?;
    if config.agy.is_none()
        || input.account_id != config.binding.account_id
        || input.environment_id != config.binding.environment_id
        || input.generation != config.binding.generation
        || Uuid::parse_str(&input.request_id).is_err()
    {
        return Err(AppError::BadRequest("AGY取消归属无效".into()));
    }
    let first_output_timeout = headers
        .get(AGY_FIRST_OUTPUT_TIMEOUT)
        .is_some_and(|value| value == "1");
    if headers
        .get(AGY_AWAIT_FINALIZED)
        .is_some_and(|value| value == "1")
    {
        let outcome = state
            .agy_pool
            .cancel_await_finalized(
                &input.request_id,
                input.api_token_id,
                first_output_timeout,
                CANCEL_AWAIT_BUDGET,
            )
            .await?;
        return Ok(match outcome {
            AgyCancelOutcome::Finalized {
                event,
                tool_delivery_event,
                search_result_emitted,
            } => (
                StatusCode::OK,
                Json(json!({
                    "state": "finalized",
                    "event": event,
                    "tool_delivery_event": tool_delivery_event,
                    "search_result_emitted": search_result_emitted,
                })),
            )
                .into_response(),
            AgyCancelOutcome::Closing => {
                (StatusCode::ACCEPTED, Json(json!({"state": "closing"}))).into_response()
            }
            AgyCancelOutcome::Closed => {
                (StatusCode::OK, Json(json!({"state": "closed"}))).into_response()
            }
            AgyCancelOutcome::Unknown => {
                (StatusCode::OK, Json(json!({"state": "unknown"}))).into_response()
            }
        });
    }
    state
        .agy_pool
        .cancel(&input.request_id, input.api_token_id, first_output_timeout)
        .await?;
    Ok(StatusCode::NO_CONTENT.into_response())
}

/// 受信热加载控制请求：核对期望激活的内核修订并在预算内完成目标监督器握手。
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct AgyReloadControl {
    expected_adapter_revision: String,
    #[serde(default)]
    timeout_ms: Option<u64>,
}

/// 显式热加载新 AGY V2 内核监督器并完成 `supervisor_ready` 握手，旧代次转入排空而不中断在途请求。
/// @param state 发送器状态。@param headers 服务鉴权头。@param input 目标内核修订与超时预算。
/// @return 真实就绪后的加载摘要；前置失败或启动失败时保持旧活跃监督器不动。
async fn agy_reload(
    State(state): State<SenderState>,
    headers: HeaderMap,
    Json(input): Json<AgyReloadControl>,
) -> Result<Json<Value>, AppError> {
    let config = read_config(&state.config_path)?;
    authenticate(&headers, &config)?;
    if config.agy.is_none() {
        return Err(AppError::ServiceUnavailable(
            "该账号环境未配置AGY内核".into(),
        ));
    }
    let rev = input.expected_adapter_revision.as_str();
    if rev.len() != 64 || !rev.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')) {
        return Err(AppError::BadRequest("AGY热加载目标内核修订无效".into()));
    }
    let timeout_ms = input.timeout_ms.unwrap_or(15_000).clamp(1_000, 30_000);
    let receipt = state
        .agy_pool
        .reload(&state.config_path, rev, Duration::from_millis(timeout_ms))
        .await?;
    Ok(Json(receipt))
}

/// 受信配置生效时核对当前环境与期望的上限。
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct AgyCapacityControl {
    account_id: i64,
    environment_id: String,
    generation: u64,
    max_workers: usize,
}

/// 将当前文件的容量应用到此发送器的原监督器。@param state 发送器。@param headers 服务证明。@param input 已冻结的归属与上限。@return 实际生效回执。
async fn agy_capacity(
    State(state): State<SenderState>,
    headers: HeaderMap,
    Json(input): Json<AgyCapacityControl>,
) -> Result<Json<Value>, AppError> {
    let max_workers = state
        .agy_pool
        .apply_capacity(&state.config_path, |config| {
            authenticate(&headers, config)?;
            if input.account_id != config.binding.account_id
                || input.environment_id != config.binding.environment_id
                || input.generation != config.binding.generation
                || config.agy.as_ref().map(|agy| agy.max_workers) != Some(input.max_workers)
            {
                return Err(AppError::BadRequest("AGY容量配置或发送器代次已变化".into()));
            }
            Ok(())
        })
        .await?;
    Ok(Json(
        json!({"account_id":input.account_id,"environment_id":input.environment_id,
        "generation":input.generation,"max_workers":max_workers}),
    ))
}

async fn native_forward(
    State(state): State<SenderState>,
    headers: HeaderMap,
    Json(submission): Json<NativeSubmission>,
) -> Response {
    let mut submitted = false;
    let operation = async {
        let transition = state.native_transition.clone().read_owned().await;
        let config = read_config(&state.config_path)?;
        authenticate(&headers, &config)?;
        submission.source_version.require_executable()?;
        let pool = &state.native_pool;
        let deadline = validate_request(&submission.request, &config)?;
        let target = reqwest::Url::parse(&submission.request.target_url)
            .map_err(|_| AppError::BadRequest("原生目标无效".into()))?;
        if submission.request.method != "POST"
            || target.path() != "/v1/messages"
            || target.query().is_some()
        {
            return Err(AppError::BadRequest("原生方式只支持 Messages".into()));
        }
        if state.evidence_error.load(Ordering::SeqCst) {
            return Err(AppError::ServiceUnavailable("账号证据写入异常".into()));
        }
        pool.verify(
            config
                .native
                .as_ref()
                .ok_or_else(|| AppError::ServiceUnavailable("未配置原生运行时".into()))?,
        )?;
        state.active.fetch_add(1, Ordering::SeqCst);
        let guard = ActiveRequest(state.active.clone());
        submitted = true;
        let response = pool
            .submit_validated(config.clone(), submission.clone(), deadline)
            .await?;
        // 共用额度证据格式，进程池和响应流由同一活动许可覆盖。
        {
            let _lock = state.evidence_lock.lock().unwrap();
            if record_response_headers(
                &config,
                &submission.request,
                response.status().as_u16(),
                response.headers(),
            )
            .is_err()
            {
                state.evidence_error.store(true, Ordering::SeqCst);
            }
        }
        let (parts, body) = response.into_parts();
        let stream = unfold(
            (body.into_data_stream(), guard, transition),
            |(mut stream, guard, transition)| async move {
                stream
                    .next()
                    .await
                    .map(|item| (item, (stream, guard, transition)))
            },
        );
        Ok::<Response, AppError>(Response::from_parts(parts, Body::from_stream(stream)))
    };
    operation.await.unwrap_or_else(|error| {
        // 准备类错误在写入业务指令前产生；活动计数已经覆盖启动阶段。
        let before_send = !submitted
            || matches!(
                &error,
                AppError::ServiceUnavailable(_) | AppError::BadRequest(_) | AppError::Unauthorized
            );
        let mut response = error.into_response();
        response.headers_mut().insert(
            ERROR_HEADER,
            if before_send {
                "before-send"
            } else {
                "uncertain"
            }
            .parse()
            .unwrap(),
        );
        response
    })
}

/// 构建只服务单个账号环境的内部发送器路由。
///
/// @param config_path root 所有的账号配置文件路径。
/// @return 包含发送与活动状态接口的 Router。
/// 组装独立账号发送器路由。@param config_path 私有绑定文件。@return 发送器路由。
pub fn sender_router(config_path: String) -> Router {
    sender_components(config_path).0
}

/// 供跨模块单测取得发送器路由及底层 AGY 监督池，在临时目录预置状态而不触碰宿主机 `/native`。
/// @param config_path 临时配置文件路径。@return `(发送器 Router, 关联的 AgyPool)`。
#[cfg(any(test, feature = "test-support"))]
pub fn sender_components_for_test(config_path: String) -> (Router, Arc<AgyPool>) {
    sender_components(config_path)
}

/// 提供账号发送服务，正常停止时让原监督器写入真实退出回执。
/// @param listener 已绑定的账号内部端口。@param config_path 私有绑定文件。
/// @return HTTP 服务的退出结果。
pub async fn serve_sender(listener: TcpListener, config_path: String) -> std::io::Result<()> {
    let (router, agy_pool) = sender_components(config_path);
    #[cfg(unix)]
    let mut terminate = signal(SignalKind::terminate())?;
    let result = axum::serve(listener, router)
        .with_graceful_shutdown(async move {
            #[cfg(unix)]
            tokio::select! {
                _ = terminate.recv() => {}
                _ = tokio::signal::ctrl_c() => {}
            }
            #[cfg(not(unix))]
            let _ = tokio::signal::ctrl_c().await;
        })
        .await;
    agy_pool.shutdown_idle().await;
    result
}

fn sender_components(config_path: String) -> (Router, Arc<AgyPool>) {
    let agy_pool = Arc::new(AgyPool::default());
    let state = SenderState {
        #[cfg(target_os = "linux")]
        tui: Arc::new(TuiSender::new(Path::new(&config_path))),
        config_path,
        native_pool: Arc::new(NativePool::default()),
        agy_pool: agy_pool.clone(),
        native_transition: Arc::new(RwLock::new(())),
        active: Arc::new(AtomicU64::new(0)),
        evidence_error: Arc::new(AtomicBool::new(false)),
        evidence_lock: Arc::new(Mutex::new(())),
    };
    let router = Router::new()
        .route("/internal/send", post(forward))
        .route("/internal/agy/prepare", post(agy_prepare))
        .route("/internal/agy/warm", post(agy_warm))
        .route("/internal/agy/generate", post(agy_generate))
        .route("/internal/agy/search", post(agy_search))
        .route("/internal/agy/tools", post(agy_tools))
        .route("/internal/agy/cancel", post(agy_cancel))
        .route("/internal/agy/capacity", post(agy_capacity))
        .route("/internal/agy/reload", post(agy_reload))
        .route("/internal/native/prepare", post(native_prepare))
        .route("/internal/native/readiness", post(native_readiness))
        .route("/internal/native/idle-policy", post(native_idle_policy))
        .route(
            "/internal/native/prepare/cancel",
            post(native_prepare_cancel),
        )
        .route("/internal/native/messages", post(native_forward));
    #[cfg(target_os = "linux")]
    let router = router
        .route("/internal/tui-v2/prepare", post(tui_prepare))
        .route("/internal/tui-v2/send", post(tui_send))
        .route("/internal/tui-v2/repair", post(tui_repair))
        .route("/internal/tui-v2/cancel", post(tui_cancel));
    let router = router
        // 先经过最外层的 Bearer 鉴权，再按需有界解压内部 Zstd 正文，避免未鉴权流量触发解压消耗。
        .route_layer(from_fn(decompress_sender_post))
        .route_layer(from_fn_with_state(state.clone(), authenticate_sender_post))
        .route("/internal/native/status", get(native_status))
        .route("/internal/status", get(status))
        .layer(DefaultBodyLimit::max(SENDER_BODY_LIMIT))
        .with_state(state);
    (router, agy_pool)
}
