//! v3 账号容器传输边界：复用原 HTTP/TLS 发送规则，不负责协议改写或重试。

use std::collections::{BTreeMap, HashSet};
use std::fs::{self, OpenOptions};
use std::io::{Error as IoError, Write};
use std::iter::once;
#[cfg(unix)]
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{LazyLock, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tokio::net::TcpListener;
#[cfg(unix)]
use tokio::signal::unix::{SignalKind, signal};
use tokio::sync::{OwnedRwLockReadGuard, RwLock};
use tokio::time::{Instant, sleep, timeout, timeout_at};
use uuid::Uuid;

use axum::Json;
use axum::Router;
use axum::body::to_bytes;
use axum::body::{Body, Bytes};
use axum::extract::{DefaultBodyLimit, Request, State};
use axum::http::header::{
    CONNECTION, CONTENT_ENCODING, CONTENT_LENGTH, CONTENT_TYPE, RETRY_AFTER, USER_AGENT,
};
use axum::http::{HeaderMap, HeaderValue, Method};
use axum::middleware::{Next, from_fn, from_fn_with_state};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use base64::Engine;
use base64::engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD};
use futures_util::future::{BoxFuture, Shared, WeakShared};
use futures_util::stream::{empty, unfold};
use futures_util::{FutureExt, StreamExt};
use regex::Regex;
use reqwest::redirect::Policy;
use reqwest::{Body as RequestBody, Client, Response as PrivateResponse, StatusCode};
use serde::{Deserialize, Serialize};
use serde_json::value::{RawValue, to_raw_value};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;

use crate::error::AppError;
use crate::model::account::{
    Account, AccountAuthType, AccountPromptPlacement, TuiCliVersion, TuiSystemPromptPolicy,
};
use crate::model::request_diagnostics::{ExecutionLocation, RequestLogMode};
use crate::service::account::{AccountService, CredentialActivity};
use crate::service::agy_contract::{
    AGY_REQUEST_SECONDS, AGY_TUI_STREAM_SECONDS, AgyAccessSnapshot, AgyModelId, AgyOperation,
    AgySenderConfig, AgySession, AgySubmission, AgySystemPromptPolicy, AgyToolCompletion,
    AgyToolContinuationMode,
};
use crate::service::gemini::agy_input_rejection;
use crate::service::native_contract::{NativeIdlePolicy, validate_idle_timeout};
use crate::service::native_contract::{
    NativePreparation, NativePreparationControl, NativePreparationStatus, NativeReadinessStatus,
    NativeSourceVersion,
};
use crate::service::native_contract::{NativeSenderConfig, NativeSubmission};
use crate::service::request_body_codec::{
    RequestBodyCodecError, decode_zstd_bounded, encode_zstd,
};
#[cfg(target_os = "linux")]
use crate::service::request_session::valid_id;
use crate::service::rewriter::{
    CLAUDE_CODE_SYSTEM_PROMPT, CacheControlTtlRewrite, MessageCacheControlRewrite,
};
use crate::service::runtime_background::{BACKGROUND_HEADER, BackgroundPurpose};
use crate::service::runtime_bridge::config as runtime_management_config;
use crate::service::tui_backend::TUI_V2;
use crate::service::tui_reconnect::BeforeHeaders;
#[cfg(target_os = "linux")]
use crate::service::tui_sender_response;
use crate::service::tui_tool_history::{SUGGESTION_SESSION_PREFIX, auxiliary_original_session};
use crate::service::raw_json::RawObject;
use crate::tlsfp::{
    TlsProfileId, get_background_request_client_for_profile, get_request_client_for_profile,
};
pub use sender_protocol::wire::*;
#[cfg(test)]
pub(crate) use account_sender::{sender_components_for_test, sender_router};
#[cfg(test)]
pub(crate) use account_sender::server::{preparation_identity, read_config};

#[cfg(all(test, target_os = "linux"))]
fn tui_source_deadline(headers: &HeaderMap) -> Result<Option<Instant>, AppError> {
    sender_protocol::wire::tui_source_deadline(headers).map_err(AppError::from)
}

const TUI_LEDGER_REPLY_WINDOW: Duration = Duration::from_millis(250);

/// 使用现有客户端发送已经完成改写的请求，转换为网关 `AppError`。
pub async fn send_direct(
    proxy_url: &str,
    prepared: &PreparedRequest,
    body: Vec<u8>,
) -> Result<reqwest::Response, AppError> {
    sender_protocol::wire::send_direct(proxy_url, prepared, body)
        .await
        .map_err(AppError::from)
}

/// 构造已发出私有提交但尚未确认回复时使用的公开错误。
pub(super) fn tui_submission_unknown_error() -> AppError {
    sender_protocol::wire::tui_submission_unknown_error().into()
}

/// 将受信 V2 准备错误还原为网关 `AppError`。
pub(super) fn tui_input_rejection(reason: &str) -> Option<AppError> {
    sender_protocol::wire::tui_input_rejection(reason).map(AppError::from)
}

/// 生成仅供已协商的 sender 使用的凭据头（返回网关 `AppError`）。
pub(super) fn tui_account_token_header(token: &str) -> Result<HeaderValue, AppError> {
    sender_protocol::wire::tui_account_token_header(token).map_err(AppError::from)
}

/// 按协商版本选取 Messages 协议头（返回网关 `AppError`）。
pub(super) fn tui_model_headers(
    headers: &HeaderMap,
    full_policy: bool,
) -> Result<BTreeMap<&'static str, String>, AppError> {
    sender_protocol::wire::tui_model_headers(headers, full_policy).map_err(AppError::from)
}

fn tui_header_value(value: &str) -> Result<HeaderValue, AppError> {
    sender_protocol::wire::tui_header_value(value).map_err(AppError::from)
}

/// 网关单次对账请求上限（含发送与响应体读取），严格小于远端隧道 15 秒控制读超时。
const AGY_RECONCILE_HTTP_STEP: Duration = Duration::from_secs(10);
const AGY_RECONCILE_POLL_INTERVAL: Duration = Duration::from_millis(200);

/// 核对账号源在模型认领前发出的 CLI 输入拒绝。@param response 已绑定的私有响应。
/// @return 是否有受信的单值来源和匹配的 HTTP 状态。
pub(super) fn tui_cli_input_rejected(response: &PrivateResponse) -> bool {
    response.status() == StatusCode::UNPROCESSABLE_ENTITY
        && tui_projection_marker(response.headers(), TUI_ERROR_SOURCE, TUI_CLI_INPUT_GUARD)
}

/// 判断目标发送器地址是否经由跨节点 SSH 中继转发，本机直连容器无需压缩。
/// @param endpoint 绑定的发送器根地址。@return 经由 `/cluster-transports/v2/` 时为 true。
fn is_remote_endpoint(endpoint: &str) -> bool {
    reqwest::Url::parse(endpoint)
        .ok()
        .is_some_and(|url| url.path().starts_with(NODE_RELAY_PREFIX))
}

/// 在远端发送器已声明支持且正文达到阈值时尝试 Zstd 3 级压缩；压缩失败或无收益时静默回退原文。
/// @param endpoint 目标发送器根地址。@param supported 目标发送器是否声明支持内部 Zstd 解压。
/// @param body 原始请求体字节（`Bytes` 引用计数零拷贝）。@return `(最终待发送字节, 是否已使用 zstd 编码)`。
async fn maybe_compress_remote_body(
    endpoint: &str,
    supported: bool,
    body: Bytes,
) -> (Bytes, bool) {
    if !supported || !is_remote_endpoint(endpoint) || body.len() < REMOTE_BODY_ZSTD_THRESHOLD {
        return (body, false);
    }
    let raw_len = body.len();
    let input = body.clone();
    match tokio::task::spawn_blocking(move || encode_zstd(&input, REMOTE_BODY_ZSTD_LEVEL)).await {
        Ok(Ok(compressed)) if compressed.len() < raw_len => (Bytes::from(compressed), true),
        _ => (body, false),
    }
}

/// 将内部 JSON 载荷按需压缩后写入 reqwest 请求；未满足远端大包条件时与 `.json()` 字节一致。
/// @param request 已填目标与认证头的请求构造器。@param endpoint 绑定根地址。
/// @param supported 发送器是否支持内部 Zstd 解压。@param payload 可序列化载荷。
/// @return 填好正文与头部的请求构造器。
async fn apply_remote_json_body<T: Serialize>(
    request: reqwest::RequestBuilder,
    endpoint: &str,
    supported: bool,
    payload: &T,
) -> Result<reqwest::RequestBuilder, AppError> {
    let raw = serde_json::to_vec(payload)
        .map_err(|_| AppError::Internal("内部请求 JSON 序列化失败".into()))?;
    let (body, compressed) = maybe_compress_remote_body(endpoint, supported, Bytes::from(raw)).await;
    let request = request.header(CONTENT_TYPE, "application/json");
    let request = if compressed {
        request.header(INTERNAL_BODY_ENCODING_HEADER, "zstd")
    } else {
        request
    };
    Ok(request.body(body))
}

#[derive(Deserialize)]
struct RuntimeBinding {
    #[serde(flatten)]
    binding: TransportBinding,
    #[serde(default)]
    agy_tool_continuation_mode: AgyToolContinuationMode,
    #[serde(default)]
    agy_tool_continuation_protocol: u32,
    #[serde(default)]
    agy_generation_seconds: u64,
    #[serde(default)]
    agy_tui_stream_seconds: u64,
    #[serde(default)]
    agy_progress_prompt_protocol: u32,
    #[serde(default)]
    agy_subagent_prompt_protocol: u32,
    #[serde(default)]
    agy_auto_compact_protocol: u32,
    #[serde(default)]
    agy_credential_relay_protocol: u32,
    #[serde(default)]
    agy_pdf_render_protocol: u32,
    #[serde(default)]
    sender_body_zstd_protocol: u32,
    #[serde(default)]
    agy_request_backend: Option<String>,
    #[serde(default)]
    tui_predecessors: Vec<TuiBindingProof>,
    tui_oauth_profile: Option<Map<String, Value>>,
}

/// 编排器核对过的源位置，仅用于比较原绑定，不能访问源发送器。
#[derive(Deserialize)]
#[derive(Clone)]
struct TuiBindingProof {
    #[serde(default)]
    system_install: bool,
    account_id: i64,
    environment_id: String,
    generation: u64,
    endpoint: String,
    release_id: String,
}

impl TuiBindingProof {
    fn key(self) -> String {
        tui_sender_key(
            &TransportBinding {
                account_id: self.account_id,
                environment_id: self.environment_id,
                generation: self.generation,
                endpoint: self.endpoint,
                release_id: self.release_id,
                secret: String::new(),
            },
            false,
        )
    }
}

/// 回切许可依赖实际运行状态，已停止环境应用后继续按需启动。
#[derive(Debug, PartialEq, Eq)]
pub(super) enum TuiRollbackReadiness {
    Running,
    Stopped,
}

#[derive(Deserialize)]
struct TuiRollbackProof {
    scope: TuiBindingProof,
    predecessors: Vec<TuiBindingProof>,
    stopped: bool,
}

/// 已完成环境准备的发送通道；不持有正文或发送许可。
pub struct PreparedTransport {
    account_id: i64,
    v2_selected: bool,
    route: PreparedRoute,
    tool_continuation_mode: AgyToolContinuationMode,
    long_agy_generation: bool,
    agy_tui_stream: bool,
    agy_tui: bool,
    agy_progress_prompt: bool,
    agy_subagent_prompt: bool,
    /// 绑定确认发送器与 V2 内核支持时冻结的账号阈值，空值不进入私有信封。
    agy_auto_compact_override: Option<String>,
    /// 绑定确认发送器与 V2 内核都能把新代次交给原生进程的本机刷新端点。
    agy_credential_relay: bool,
    /// 绑定确认账号镜像具备 PDF 渲染依赖且已选 V2 内核包含独立渲染模块。
    agy_pdf_render: bool,
    /// 绑定或原生状态确认账号发送器支持内部 `x-v3-body-encoding: zstd` 有界解压。
    sender_body_zstd: AtomicBool,
    tui_predecessors: Vec<TuiBindingProof>,
    tui_oauth_profile: Option<Map<String, Value>>,
}

/// 受信账号 sender 当前可以传递的原生提示词选项。
pub(super) struct NativePromptCapabilities {
    pub ignore_system_prompt: bool,
    pub subagent_prompt: bool,
}

impl PreparedTransport {
    /// 返回编排器为本次派发确认的交互内核身份。@return 是否使用 AGY V2。
    pub(super) fn is_agy_tui(&self) -> bool {
        self.agy_tui
    }

    /// 核对热续轮可以向原生进程推送当前代次。@return 发送器与 V2 内核都已声明受管刷新。
    pub(super) fn agy_credential_relay(&self) -> bool {
        self.agy_credential_relay
    }

    /// 核对账号镜像与已选 V2 内核共同支持独立 PDF 渲染。@return 是否允许派发 PDF 请求。
    pub(super) fn supports_agy_pdf_render(&self) -> bool {
        self.agy_pdf_render
    }

    #[cfg(test)]
    pub(super) fn with_agy_pdf_render(mut self, enabled: bool) -> Self {
        self.agy_pdf_render = enabled;
        self
    }

    /// 核对发送器与当前内核是否共同支持进度提示。@return 已核验能力。
    pub(super) fn supports_agy_progress_prompt(&self) -> bool {
        self.agy_progress_prompt
    }

    /// 核对发送器和所选内核对子代理提示的支持。@return 已协商能力。
    pub(super) fn supports_agy_subagent_prompt(&self) -> bool {
        self.agy_subagent_prompt
    }

    /// 判断本次流式生成可用长预算。@param streaming 公开入口是否为 SSE。@return 当前链路是否支持。
    pub(super) fn agy_tui_long_stream(&self, streaming: bool) -> bool {
        self.agy_tui && self.agy_tui_stream && streaming
    }

    /// 读取发送器和已选内核共同支持的生成预算。@param streaming 公开入口是否为 SSE。@return 原生生成时长。
    pub(super) fn agy_generation_budget(&self, streaming: bool) -> Duration {
        Duration::from_millis(if self.agy_tui_long_stream(streaming) {
            AGY_TUI_STREAM_SECONDS * 1000
        } else if self.long_agy_generation {
            AGY_REQUEST_SECONDS as u64 * 1000
        } else {
            REQUEST_BUDGET_MS
        })
    }

    /// 为单元测试构造指向本地模拟发送器的 AGY V2 长流通道。
    /// @param account_id 测试账号。@param endpoint 模拟发送器地址。
    /// @param environment_id 环境标识。@param generation 环境代次。
    /// @param long_stream 是否启用 1800 秒长流预算。@return 已准备好的测试发送通道。
    #[cfg(test)]
    pub(super) fn agy_tui_test_fixture(
        account_id: i64,
        endpoint: String,
        environment_id: String,
        generation: u64,
        long_stream: bool,
    ) -> Self {
        Self {
            account_id,
            v2_selected: true,
            route: PreparedRoute::V3 {
                client: Client::new(),
                binding: TransportBinding {
                    account_id,
                    environment_id,
                    generation,
                    endpoint,
                    secret: "synthetic-test-secret-0123456789abcdef".into(),
                    release_id: "test".into(),
                },
            },
            tool_continuation_mode: AgyToolContinuationMode::Claim,
            long_agy_generation: true,
            agy_tui_stream: long_stream,
            agy_tui: true,
            agy_progress_prompt: true,
            agy_subagent_prompt: false,
            agy_auto_compact_override: None,
            agy_credential_relay: false,
            agy_pdf_render: false,
            sender_body_zstd: AtomicBool::new(false),
            tui_predecessors: Vec::new(),
            tui_oauth_profile: None,
        }
    }

    /// 核对编排器授予的 AGY 后台绑定。@param account_id 权威账号。
    /// @param binding 已运行或首次获准启动的环境。@param client 内部管理客户端。
    /// @param secret 私有转接认证。@return 只用于当前已确认环境的发送通道。
    pub(super) fn for_agy_preparation(
        account_id: i64,
        binding: TransportBinding,
        client: Client,
        secret: &str,
    ) -> Result<Self, AppError> {
        validate_binding(
            &binding,
            account_id,
            &std::env::var("V3_DEPLOYMENT_ID").unwrap_or_default(),
            &configured_account_release(),
        )?;
        let client = binding_client(client, &binding, secret)?;
        Ok(Self {
            account_id,
            v2_selected: false,
            route: PreparedRoute::V3 { client, binding },
            tool_continuation_mode: AgyToolContinuationMode::Claim,
            long_agy_generation: false,
            agy_tui_stream: false,
            agy_tui: false,
            agy_progress_prompt: false,
            agy_subagent_prompt: false,
            agy_auto_compact_override: None,
            agy_credential_relay: false,
            agy_pdf_render: false,
            sender_body_zstd: AtomicBool::new(false),
            tui_predecessors: Vec::new(),
            tui_oauth_profile: None,
        })
    }

    /// 只读核对绑定和实际池。@return 当前环境的发送器状态。
    pub(super) async fn agy_preparation_status(&self) -> Result<Value, AppError> {
        let unavailable = || AppError::ServiceUnavailable("agy_status_failed".into());
        let PreparedRoute::V3 { client, binding } = &self.route else {
            return Err(unavailable());
        };
        let status: Value = client
            .get(format!("{}/internal/status", binding.endpoint))
            .bearer_auth(&binding.secret)
            .timeout(Duration::from_secs(10))
            .send()
            .await
            .and_then(reqwest::Response::error_for_status)
            .map_err(|_| unavailable())?
            .json()
            .await
            .map_err(|_| unavailable())?;
        if status["environment_id"].as_str() != Some(binding.environment_id.as_str())
            || status["generation"].as_u64() != Some(binding.generation)
            || !status["agy"].is_object()
        {
            return Err(unavailable());
        }
        Ok(status)
    }

    /// 读取管理面本次派发选择。@return 冻结的工具续轮策略。
    pub(crate) fn tool_continuation_mode(&self) -> AgyToolContinuationMode {
        self.tool_continuation_mode
    }

    /// 向原发送器登记取消，原事件流负责接收实际收口。
    /// @param request_id 原尝试。@param api_token_id 原调用方。@param deadline 截止。
    /// @param first_output_timeout 是否由普通轮首输出截止触发。@return 取消已登记。
    pub(crate) async fn cancel_agy(
        &self,
        request_id: &str,
        api_token_id: i64,
        deadline: Instant,
        first_output_timeout: bool,
    ) -> Result<(), AppError> {
        let PreparedRoute::V3 { client, binding } = &self.route else {
            return Err(AppError::ServiceUnavailable("原AGY环境不可用".into()));
        };
        let mut request = client
            .post(format!("{}/internal/agy/cancel", binding.endpoint))
            .bearer_auth(&binding.secret)
            .json(&AgyCancellation {
                account_id: self.account_id,
                environment_id: binding.environment_id.clone(),
                generation: binding.generation,
                request_id: request_id.into(),
                api_token_id,
            });
        if first_output_timeout {
            // 旧发送器继续按原 JSON 登记取消，忽略这个私有头。
            request = request.header(AGY_FIRST_OUTPUT_TIMEOUT, "1");
        }
        let response = timeout_at(deadline, request.send())
            .await
            .map_err(|_| AppError::ServiceUnavailable("AGY取消登记超时".into()))?
            .map_err(|_| AppError::ServiceUnavailable("AGY取消登记待核对".into()))?;
        if response.status() != StatusCode::NO_CONTENT {
            return Err(AppError::ServiceUnavailable("AGY发送器拒绝取消登记".into()));
        }
        Ok(())
    }

    /// 私有流提前断开后，经既有 `/internal/agy/cancel` 以短步长向原发送器对账，取回已核验的 `job_finalized` 与工具送达证明。
    /// 旧发送器忽略 `x-v3-agy-await-finalized` 返回 `204` 时立即 fail-closed 返回 `None`；单步截止同时覆盖请求发送与响应体读取。
    /// @param request_id 原尝试身份。@param api_token_id 原调用方。@param deadline 总收口对账截止。
    /// @param first_output_timeout 是否由首输出超时触发。@return 经发送器确认的终态证明，或无法确认时返回 `None`。
    pub(crate) async fn reconcile_agy_closure(
        &self,
        request_id: &str,
        api_token_id: i64,
        deadline: Instant,
        first_output_timeout: bool,
    ) -> Option<AgyClosureProof> {
        let PreparedRoute::V3 { client, binding } = &self.route else {
            return None;
        };
        let payload = AgyCancellation {
            account_id: self.account_id,
            environment_id: binding.environment_id.clone(),
            generation: binding.generation,
            request_id: request_id.into(),
            api_token_id,
        };
        while Instant::now() < deadline {
            let step_deadline = deadline.min(Instant::now() + AGY_RECONCILE_HTTP_STEP);
            let mut request = client
                .post(format!("{}/internal/agy/cancel", binding.endpoint))
                .bearer_auth(&binding.secret)
                .header(AGY_AWAIT_FINALIZED, "1")
                .json(&payload);
            if first_output_timeout {
                request = request.header(AGY_FIRST_OUTPUT_TIMEOUT, "1");
            }
            let step = timeout_at(step_deadline, async {
                let response = request.send().await.ok()?;
                let status = response.status();
                let bytes = response.bytes().await.ok()?;
                Some((status, bytes))
            })
            .await
            .ok()
            .flatten()?;
            match step.0 {
                // 旧发送器忽略终态等待头并返回 204，按 fail-closed 立即结束对账。
                StatusCode::NO_CONTENT => return None,
                StatusCode::ACCEPTED => {
                    let remaining = deadline.saturating_duration_since(Instant::now());
                    if remaining.is_zero() {
                        return None;
                    }
                    sleep(remaining.min(AGY_RECONCILE_POLL_INTERVAL)).await;
                }
                StatusCode::OK => {
                    let body: Value = serde_json::from_slice(&step.1).ok()?;
                    if body["state"] != "finalized" {
                        return None;
                    }
                    let event = body.get("event").filter(|value| value.is_object())?.clone();
                    let tool_delivery_event = body
                        .get("tool_delivery_event")
                        .filter(|value| value.is_object())
                        .cloned();
                    // 缺失或非法布尔值按保守值 true 处理，防止搜索 Drop 误清占位。
                    let search_result_emitted = body
                        .get("search_result_emitted")
                        .and_then(Value::as_bool)
                        .unwrap_or(true);
                    return Some(AgyClosureProof {
                        event,
                        tool_delivery_event,
                        search_result_emitted,
                    });
                }
                _ => return None,
            }
        }
        None
    }

    /// 无新凭据地回填原工具轮，并等待真实收口。@param previous 原私有请求。@param api_token_id 原调用方。@param body 真实工具结果。@param deadline 原冻结截止。@param gif_frames 下一轮 GIF 预检策略。@return 原工具已结束。
    pub async fn finish_agy_tools(
        &self,
        previous: &str,
        api_token_id: i64,
        body: Value,
        deadline: Instant,
        gif_frames: bool,
    ) -> Result<(), AppError> {
        let PreparedRoute::V3 { client, binding } = &self.route else {
            return Err(AppError::ServiceUnavailable("原AGY环境不可用".into()));
        };
        let id = Uuid::new_v4().to_string();
        let deadline = deadline.min(Instant::now() + Duration::from_millis(REQUEST_BUDGET_MS));
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err(AppError::ServiceUnavailable("AGY 原工具轮已到期".into()));
        }
        let input = AgyToolCompletion {
            request: PreparedRequest {
                account_id: self.account_id,
                environment_id: binding.environment_id.clone(),
                generation: binding.generation,
                request_id: id.clone(),
                deadline_unix_ms: now_ms() + remaining.as_millis() as u64,
                method: "POST".into(),
                target_url: "https://cloudcode-pa.googleapis.com/v1internal:streamGenerateContent"
                    .into(),
                headers: vec![],
                preserve_header_casing: false,
                tls_profile: TlsProfileId::default(),
            },
            api_token_id,
            previous_request_id: previous.into(),
            body,
            gif_frames,
        };
        let request = apply_remote_json_body(
            client
                .post(format!("{}/internal/agy/tools", binding.endpoint))
                .bearer_auth(&binding.secret),
            &binding.endpoint,
            self.sender_body_zstd.load(Ordering::Relaxed),
            &input,
        )
        .await?;
        let response = timeout_at(deadline, request.send())
            .await
            .map_err(|_| AppError::ServiceUnavailable("AGY工具回填结果待对账".into()))?
            .map_err(|_| AppError::ServiceUnavailable("AGY工具回填结果待对账".into()))?;
        if !response.status().is_success() {
            if response.status() == StatusCode::BAD_REQUEST {
                if let Some(code) = response
                    .headers()
                    .get(AGY_TOOL_INPUT_REJECTION)
                    .and_then(|header| header.to_str().ok())
                {
                    tracing::info!(
                        account_id = self.account_id,
                        previous_request_id = previous,
                        rejection_code = code,
                        "AGY工具回填被远端输入校验拒绝"
                    );
                    return Err(agy_input_rejection(code));
                }
            }
            if response.status() == StatusCode::BAD_GATEWAY
                && response
                    .headers()
                    .contains_key(AGY_TOOL_FINALIZATION_FAILED)
            {
                return Err(AppError::AgyToolTurnFailed);
            }
            if response.status() == StatusCode::SERVICE_UNAVAILABLE
                && response.headers().contains_key(AGY_TOOL_TURN_MISSING)
            {
                return Err(AppError::AgyToolTurnMissing);
            }
            if response.status().is_server_error() {
                return Err(AppError::ServiceUnavailable(
                    "AGY原工具轮状态暂时不可用".into(),
                ));
            }
            return Err(AppError::ServiceUnavailable("AGY原工具轮拒绝回填".into()));
        }
        let result: Value = timeout_at(deadline, response.json())
            .await
            .map_err(|_| AppError::ServiceUnavailable("AGY工具收口超时".into()))?
            .map_err(|_| AppError::ServiceUnavailable("AGY工具收口回执无效".into()))?;
        if result["finished"] != true
            || result["request_id"] != id
            || result["previous_request_id"] != previous
        {
            return Err(AppError::ServiceUnavailable("AGY工具收口归属无效".into()));
        }
        Ok(())
    }
    /// 在既有受信绑定中提交AGY请求。@param request_id 公共请求身份。@param api_token_id 调用方。@param snapshot AT-only快照。@param model 公开模型。@param native_model 观测枚举。@param body 操作正文。@param system_prompt_policy 本HTTP冻结的账号策略。@param deadline 原单调截止。@param capture 采集策略。@param full_egress 保存完整脱敏出站正文。@param gif_frames 冻结的 GIF 策略。@param disable_safety_filtering 冻结的原生安全策略。@param operation 目标操作。@param session 私有调用方会话键。@param previous_tool_attempt 已核验的原工具尝试。@param streaming 公开入口是否为 SSE。@param messages_history 是否为 Messages 历史。@param tui_tool_followup 是否为 V2 独立追问。@param tui_tool_history_verified 旧工具结果是否已与持久回执核对。@param tui_history_fork 本次是否使用独立原生工作区。@param credential_relay 热续轮交给本机刷新端点的当前代次快照。@param client_cwd 客户端声明的本机初始主工作目录（仅用于 AGY V2 提示纠偏）。@return 持续到原生作业收口的私有事件流。
    pub(super) async fn send_agy(
        &self,
        request_id: &str,
        api_token_id: i64,
        snapshot: AgyAccessSnapshot,
        model: &str,
        native_model: AgyModelId,
        body: Value,
        system_prompt_policy: AgySystemPromptPolicy,
        deadline: Instant,
        capture: bool,
        full_egress: bool,
        gif_frames: bool,
        disable_safety_filtering: bool,
        operation: AgyOperation,
        session: Option<AgySession<'_>>,
        previous_tool_attempt: Option<(&str, Option<&str>)>,
        streaming: bool,
        messages_history: bool,
        tui_tool_followup: bool,
        tui_tool_history_verified: bool,
        tui_history_fork: bool,
        credential_relay: Option<AgyAccessSnapshot>,
        client_cwd: Option<&str>,
    ) -> Result<reqwest::Response, AppError> {
        if system_prompt_policy.use_native_defaults && body.get("systemInstruction").is_some() {
            return Err(AppError::Internal("AGY 默认系统段投影不完整".into()));
        }
        let PreparedRoute::V3 { client, binding } = &self.route else {
            return Err(AppError::ServiceUnavailable(
                "AGY需要受管账号运行环境".into(),
            ));
        };
        let budget = if operation == AgyOperation::Generate {
            self.agy_generation_budget(streaming)
        } else {
            Duration::from_millis(REQUEST_BUDGET_MS)
        };
        let deadline = deadline.min(Instant::now() + budget);
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err(AppError::AdmissionLimited { retry_after: 1 });
        }
        let submission = AgySubmission {
            request: PreparedRequest {
                account_id: self.account_id,
                environment_id: binding.environment_id.clone(),
                generation: binding.generation,
                request_id: request_id.into(),
                deadline_unix_ms: now_ms() + remaining.as_millis() as u64,
                method: "POST".into(),
                target_url: "https://cloudcode-pa.googleapis.com/v1internal:streamGenerateContent"
                    .into(),
                headers: vec![],
                preserve_header_casing: false,
                tls_profile: TlsProfileId::default(),
            },
            api_token_id,
            credential_snapshot: snapshot,
            model: model.into(),
            native_model,
            body,
            system_prompt_policy,
            capture_enabled: capture,
            full_egress: false,
            messages_history: false,
            tui_tool_followup,
            tui_tool_history_verified: false,
            client_cwd: None,
            tui_history_fork,
            gif_frames,
            disable_safety_filtering,
            // 阈值只作用于 V2 交互生成进程，搜索和预热不携带。
            auto_compact_override: (operation == AgyOperation::Generate)
                .then(|| self.agy_auto_compact_override.clone())
                .flatten(),
            credential_relay: credential_relay
                .filter(|_| self.agy_credential_relay && operation == AgyOperation::Generate),
        };
        let mut request = apply_remote_json_body(
            client
                .post(format!("{}{}", binding.endpoint, operation.path()))
                .bearer_auth(&binding.secret),
            &binding.endpoint,
            self.sender_body_zstd.load(Ordering::Relaxed),
            &submission,
        )
        .await?;
        if let Some(session) = session {
            let (name, key) = match session {
                AgySession::Main(key) => (AGY_TUI_SESSION_HEADER, key),
                AgySession::Shadow(key) => (AGY_TUI_SHADOW_HEADER, key),
            };
            request = request.header(name, key);
        }
        if messages_history {
            request = request.header(AGY_MESSAGES_HISTORY_HEADER, "1");
        }
        if tui_tool_history_verified {
            request = request.header(AGY_TUI_TOOL_HISTORY_VERIFIED_HEADER, "1");
        }
        if streaming {
            request = request.header(AGY_TUI_PROJECTION_HEADER, "1");
        }
        if operation == AgyOperation::Generate
            && let Some((attempt, Some(revision))) = previous_tool_attempt
        {
            request = request
                .header(AGY_TUI_PREVIOUS_HEADER, attempt)
                .header(AGY_TUI_REVISION_HEADER, revision);
        }
        if submission.system_prompt_policy.use_native_defaults {
            request = request.header(AGY_NATIVE_DEFAULTS_HEADER, "1");
            if messages_history
                && let Some(offset) = submission.system_prompt_policy.client_extension_offset
            {
                // 私有头只传位置。旧发送器仍可直接使用用户消息中的扩展。
                request = request.header(AGY_CLIENT_EXTENSION_HEADER, offset);
            }
        }
        if full_egress {
            request = request.header("x-v3-agy-egress-body", "full");
        }
        if operation == AgyOperation::Generate
            && let Some(cwd) = client_cwd
        {
            request = request.header(AGY_TUI_CLIENT_CWD_HEADER, encode_agy_client_cwd(cwd));
        }
        timeout_at(deadline, request.send())
            .await
            .map_err(|_| AppError::ServiceUnavailable("AGY发送等待超时".into()))?
            .map_err(|_| AppError::BadGateway("AGY提交状态待对账".into()))
    }
}

/// 已确认归属的内部通道或原有直连兼容通道。
enum PreparedRoute {
    Direct(String),
    V3 {
        client: Client,
        binding: TransportBinding,
    },
}

/// 准备传输环境，供 v3 在环境就绪后取得平滑发送许可。
/// @param account 已选定账号。
/// @param preparation_timeout 本请求剩余准入预算。
/// @return 已验证账号、环境、代次和发布归属的通道。
pub async fn prepare(
    account: &Account,
    preparation_timeout: Duration,
) -> Result<PreparedTransport, AppError> {
    prepare_transport(account, preparation_timeout, false, None).await
}

/// 携带人工刷新恢复内存租约准备传输绑定，仅用于 `recover_oauth_refresh` 回调编排器。
///
/// @param account 目标账号。
/// @param preparation_timeout 环境准备最长等待时间。
/// @param recovery_lease 可选的 32 位十六进制一次性恢复租约。
/// @return 已校验的私有传输绑定。
pub(crate) async fn prepare_with_recovery_lease(
    account: &Account,
    preparation_timeout: Duration,
    recovery_lease: Option<&str>,
) -> Result<PreparedTransport, AppError> {
    prepare_transport(account, preparation_timeout, false, recovery_lease).await
}

async fn prepare_transport(
    account: &Account,
    preparation_timeout: Duration,
    prepare_tui: bool,
    recovery_lease: Option<&str>,
) -> Result<PreparedTransport, AppError> {
    let base = std::env::var("V3_RUNTIME_URL").unwrap_or_default();
    if base.is_empty() {
        if account.is_antigravity() {
            return Err(AppError::ServiceUnavailable(
                "AGY需要受管账号运行环境".into(),
            ));
        }
        if !std::env::var("V3_DEPLOYMENT_ID")
            .unwrap_or_default()
            .is_empty()
        {
            return Err(AppError::ServiceUnavailable(
                "v3 runtime is required".into(),
            ));
        }
        return Ok(PreparedTransport {
            account_id: account.id,
            v2_selected: account.request_backend == TUI_V2,
            route: PreparedRoute::Direct(account.proxy_url.clone()),
            tool_continuation_mode: AgyToolContinuationMode::Claim,
            long_agy_generation: false,
            agy_tui_stream: false,
            agy_tui: false,
            agy_progress_prompt: false,
            agy_subagent_prompt: false,
            agy_auto_compact_override: None,
            agy_credential_relay: false,
            agy_pdf_render: false,
            sender_body_zstd: AtomicBool::new(false),
            tui_predecessors: Vec::new(),
            tui_oauth_profile: None,
        });
    }
    let secret = std::env::var("V3_INTERNAL_TOKEN").map_err(|_| {
        AppError::ServiceUnavailable("v3 runtime authentication unavailable".into())
    })?;
    // 内部传输不继承代理或上游 TLS，也不设置会误杀长流的总超时。
    let client = Client::builder()
        .no_proxy()
        .redirect(Policy::none())
        .no_gzip()
        .no_brotli()
        .no_deflate()
        .connect_timeout(Duration::from_secs(10))
        .build()
        .map_err(|_| AppError::ServiceUnavailable("v3 bridge unavailable".into()))?;
    let deployment = std::env::var("V3_DEPLOYMENT_ID").unwrap_or_default();
    let release = configured_account_release();
    prepare_from_runtime(
        account,
        client,
        &base,
        &secret,
        &deployment,
        &release,
        preparation_timeout,
        prepare_tui,
        recovery_lease,
    )
    .await
}

const TUI_CANDIDATE_RELEASE: &str = "fixture-tui-v2-candidate";

/// 核对通用 HTTP 可承接的非生成动作。@param method 实际方法。@param path 实际路径。@return 可转发非生成请求。
pub(super) fn direct_claude_metadata_request(method: &str, path: &str) -> bool {
    (method == "POST"
        && matches!(
            path,
            "/v1/messages/count_tokens" | "/v1/messages/count_tokens/"
        ))
        || (matches!(method, "GET" | "HEAD")
            && (path == "/v1/models"
                || path.strip_prefix("/v1/models/").is_some_and(|id| {
                    !id.is_empty()
                        && id.bytes().all(|byte| {
                            byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_' | b'.')
                        })
                })))
        || (matches!(method, "GET" | "HEAD" | "POST") && super::telemetry::is_telemetry_path(path))
}

/// 检查是否配置了可信编排登记。@return 是否可读取账号运行绑定。
pub fn tui_runtime_configured() -> bool {
    std::env::var("V3_RUNTIME_URL").is_ok_and(|value| !value.is_empty())
}

/// 检查账号是否属于 Claude 的已配置运行环境。@param account 已授权账号。@return 是否进入切换管控。
pub(crate) fn tui_scope(account: &Account) -> bool {
    account.is_claude_code()
        && if configured_account_release() == TUI_CANDIDATE_RELEASE {
            tui_fixture(account)
        } else {
            tui_runtime_configured()
        }
}

/// 区分显式隔离夹具与正常账号 sender。@param account 已授权账号。@return 是否使用回环夹具。
pub(super) fn tui_fixture(account: &Account) -> bool {
    #[cfg(feature = "tui-v2-candidate")]
    {
        tui_candidate_scope(account)
    }
    #[cfg(not(feature = "tui-v2-candidate"))]
    {
        let _ = account;
        false
    }
}

/// 候选入口只接受显式回环验证运行时及合成账号。@param account 当前账号。@return 是否在候选范围。
#[cfg(feature = "tui-v2-candidate")]
fn tui_candidate_scope(account: &Account) -> bool {
    account.is_claude_code()
        && account.auth_type == AccountAuthType::SetupToken
        && account.setup_token.starts_with("fixture-")
        && tui_candidate_configured()
}

/// 核对显式候选标识与固定回环登记地址。@return 配置是否进入候选范围。
#[cfg(feature = "tui-v2-candidate")]
fn tui_candidate_configured() -> bool {
    configured_account_release() == TUI_CANDIDATE_RELEASE
        && std::env::var("V3_RUNTIME_URL")
            .ok()
            .and_then(|value| reqwest::Url::parse(&value).ok())
            .is_some_and(|url| {
                url.scheme() == "http"
                    && url.host_str() == Some("127.0.0.1")
                    && url.username().is_empty()
                    && url.password().is_none()
                    && url.path() == "/"
                    && url.query().is_none()
                    && url.fragment().is_none()
            })
}

/// sender 预留所需的受信账号、主体、原会话与截止时间。
#[derive(Serialize)]
struct TuiReservationIdentity<'a> {
    account_id: i64,
    environment_id: &'a str,
    generation: u64,
    principal_id: i64,
    session_id: &'a str,
    reservation_id: String,
    deadline_unix_ms: u64,
    continuation_only: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    receipt_generation: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    agent_hint: Option<&'a str>,
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    agent_summary: bool,
}

#[cfg(feature = "tui-v2-candidate")]
fn tui_candidate_client(binding: &TransportBinding) -> Result<Client, AppError> {
    let endpoint = reqwest::Url::parse(&binding.endpoint)
        .map_err(|_| AppError::ServiceUnavailable("候选 sender 地址无效".into()))?;
    let host = endpoint
        .host_str()
        .filter(|_| {
            endpoint.scheme() == "http" && endpoint.path() == "/" && endpoint.port() == Some(8091)
        })
        .filter(|_| binding.release_id == TUI_CANDIDATE_RELEASE)
        .ok_or_else(|| AppError::ServiceUnavailable("候选 sender 绑定不符".into()))?;
    // 登记仍使用真实 v3 合同，候选数据通道固定解析到当前命名空间的回环。
    Client::builder()
        .no_proxy()
        .http1_only()
        .redirect(Policy::none())
        .resolve(host, std::net::SocketAddr::from(([127, 0, 0, 1], 8091)))
        .build()
        .map_err(|_| AppError::ServiceUnavailable("候选 sender 通道不可用".into()))
}

async fn tui_status(
    client: &Client,
    binding: &TransportBinding,
    fixture: bool,
    probe: Option<&TuiReceiptProbe>,
    request_deadline: Option<Instant>,
) -> Result<TuiSenderStatus, TuiV2Unavailable> {
    let mut request = client
        .get(format!(
            "{}/internal/status",
            binding.endpoint.trim_end_matches('/')
        ))
        .bearer_auth(&binding.secret);
    if let Some(deadline) = request_deadline {
        let remaining = deadline
            .saturating_duration_since(Instant::now())
            .min(Duration::from_millis(REQUEST_BUDGET_MS));
        let expires = now_ms().saturating_add(remaining.as_millis() as u64);
        request = request
            .header(TUI_READINESS_DEADLINE_HEADER, expires.to_string())
            .timeout(remaining);
    } else {
        request = request.timeout(Duration::from_secs(2));
    }
    if let Some(probe) = probe {
        let value = serde_json::to_vec(probe).expect("纯会话身份可编码");
        request = request.header(TUI_RECEIPT_PROBE_HEADER, STANDARD.encode(value));
    }
    let response = request
        .send()
        .await
        .map_err(|_| TuiV2Unavailable::ReadinessUnverified)?;
    match response.status() {
        StatusCode::UNAUTHORIZED | StatusCode::FORBIDDEN => {
            return Err(TuiV2Unavailable::BindingUnverified);
        }
        StatusCode::SERVICE_UNAVAILABLE => return Err(TuiV2Unavailable::NotConfigured),
        StatusCode::OK => {}
        _ => return Err(TuiV2Unavailable::ReadinessUnverified),
    }
    let status = response
        .json()
        .await
        .map_err(|_| TuiV2Unavailable::ReadinessUnverified)?;
    let idle = tui_status_snapshot(binding, &status, fixture)?;
    let tui = &status["tui_v2"];
    let receipt_idle = if probe.is_some() {
        if !fixture && status["evidence_ok"] != true {
            return Err(TuiV2Unavailable::ReadinessUnverified);
        }
        // 旧 sender 没有逐轮报告，只有完全空闲才能证明原轮已退出。
        tui["receipt_idle"].as_bool()
    } else {
        None
    };
    Ok(TuiSenderStatus {
        idle: receipt_idle.unwrap_or(idle),
        receipt_idle,
        receipt_parked: probe.is_some() && receipt_idle == Some(false) && tui["receipt_parked"] == true,
        agent_summary: tui["agent_summary_protocol"] == 1,
        system_prompt_policy: tui["client_system_prompt_policy_protocol"] == 1,
        subagent_prompt: tui["subagent_prompt_protocol"] == 1,
        direct_https: !fixture && tui["direct_https_protocol"] == 1,
        sender_body_zstd: status["sender_body_zstd_protocol"] == 1,
        cli_version: tui_status_cli_version(tui),
    })
}

fn tui_status_snapshot(
    binding: &TransportBinding,
    status: &Value,
    fixture: bool,
) -> Result<bool, TuiV2Unavailable> {
    let tui = &status["tui_v2"];
    if tui["protocol"] != TUI_V2_STATUS_PROTOCOL {
        return Err(TuiV2Unavailable::ReadinessUnverified);
    }
    if status["environment_id"] != binding.environment_id
        || status["generation"] != binding.generation
        || (!fixture
            && (tui["account_id"] != binding.account_id || tui["release_id"] != binding.release_id))
    {
        return Err(TuiV2Unavailable::BindingUnverified);
    }
    if tui["ready"] == false {
        return Err(serde_json::from_value(tui["reason"].clone())
            .unwrap_or(TuiV2Unavailable::ReadinessUnverified));
    }
    if tui["ready"] != true || (!fixture && tui["event_source"] != "local_unix") {
        return Err(TuiV2Unavailable::ReadinessUnverified);
    }
    let idle = tui["idle"]
        .as_bool()
        .ok_or(TuiV2Unavailable::ReadinessUnverified)?;
    if fixture {
        return Ok(idle);
    }
    let active = status["active"]
        .as_u64()
        .ok_or(TuiV2Unavailable::ReadinessUnverified)?;
    Ok(idle && active == 0)
}

#[derive(Clone)]
struct TuiTransport {
    client: Client,
    binding: TransportBinding,
    fixture: bool,
    predecessors: Vec<String>,
    install_predecessors: Vec<String>,
    tui_oauth_profile: Option<Map<String, Value>>,
}

type TuiBindingRead = BoxFuture<'static, Result<TuiTransport, TuiV2Unavailable>>;
type PendingTuiBinding = Shared<TuiBindingRead>;

/// 同批后台回执可共享正在执行的绑定查询。
#[derive(Default)]
pub(super) struct TuiReceiptLookups {
    pending: Mutex<BTreeMap<(i64, i64, String), WeakShared<TuiBindingRead>>>,
}

impl TuiReceiptLookups {
    fn begin(
        &self,
        scope: (i64, i64, String),
        start: impl FnOnce() -> TuiBindingRead,
    ) -> PendingTuiBinding {
        let mut pending = self
            .pending
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        // 只利用请求重叠的时间窗口，后到的对账应取当时的实际绑定。
        if let Some(lookup) = pending.get(&scope).and_then(WeakShared::upgrade)
            && lookup.peek().is_none()
        {
            return lookup;
        }
        let lookup = start().shared();
        // 最后一位调用者取消时，允许原查询随之取消。
        if let Some(weak) = lookup.downgrade() {
            pending.insert(scope, weak);
        }
        lookup
    }
}

/// 将运行绑定读取或准备阶段的底层错误归类为 V2 不可用原因。
/// 传输/超时/未就绪故障映射为 `ReadinessUnverified`，避免编排器超时被误归因到绑定校验失败。
/// @param error `prepare_transport` 或 `prepare_existing_binding` 返回的底层错误。
/// @return 对应的 V2 不可用分类。
fn classify_tui_transport_error(error: &AppError) -> TuiV2Unavailable {
    match error {
        AppError::ServiceUnavailable(message)
            if matches!(
                message.as_str(),
                "运行绑定读取失败"
                    | "运行绑定未就绪"
                    | "v3 bridge unavailable"
                    | "node relay unavailable"
                    | "account environment unavailable"
                    | "account environment not ready"
                    | "native_sender_budget_missing"
                    | "native_sender_budget_insufficient"
                    | "account_memory_insufficient"
            ) =>
        {
            TuiV2Unavailable::ReadinessUnverified
        }
        _ => TuiV2Unavailable::BindingUnverified,
    }
}

/// 核对已读取到的运行绑定是否满足 V2 必备身份且未误用候选夹具发行。
/// @param binding 已通过归属验证的运行绑定。
/// @param fixture 当前账号是否启用候选夹具。
/// @return 绑定有效返回 `Ok(())`，否则返回 `BindingUnverified`。
fn validate_tui_transport_binding(
    binding: &TransportBinding,
    fixture: bool,
) -> Result<(), TuiV2Unavailable> {
    if !tui_binding_present(binding) || (!fixture && binding.release_id == TUI_CANDIDATE_RELEASE) {
        return Err(TuiV2Unavailable::BindingUnverified);
    }
    Ok(())
}

async fn tui_transport(
    account: &Account,
    wake_wait: Option<Duration>,
    registered: Option<&str>,
    include_profile: bool,
) -> Result<TuiTransport, TuiV2Unavailable> {
    if !tui_scope(account) {
        return Err(TuiV2Unavailable::NotConfigured);
    }
    let fixture = tui_fixture(account);
    let transport = if let Some(wait) = wake_wait {
        prepare_transport(account, wait, !fixture, None).await.map(Some)
    } else {
        prepare_existing_binding(account, registered, include_profile).await
    }
    .map_err(|error| classify_tui_transport_error(&error))?;
    let Some(PreparedTransport {
        route: PreparedRoute::V3 { client, binding },
        tui_predecessors,
        tui_oauth_profile,
        ..
    }) = transport
    else {
        return Err(TuiV2Unavailable::NotRunning);
    };
    validate_tui_transport_binding(&binding, fixture)?;
    #[cfg(feature = "tui-v2-candidate")]
    let client = if fixture {
        tui_candidate_client(&binding).map_err(|_| TuiV2Unavailable::BindingUnverified)?
    } else {
        client
    };
    let (predecessors, install_predecessors) = if fixture {
        (Vec::new(), Vec::new())
    } else {
        let install = tui_predecessor_keys(&binding, tui_predecessors.iter()
            .filter(|proof| proof.system_install).cloned().collect());
        (tui_predecessor_keys(&binding, tui_predecessors), install)
    };
    Ok(TuiTransport {
        client,
        binding,
        fixture,
        predecessors,
        install_predecessors,
        tui_oauth_profile,
    })
}

async fn probe_tui_account(
    account: &Account,
    budget: Duration,
    registered: Option<&str>,
    probe: Option<&TuiReceiptProbe>,
    background: Option<(&TuiReceiptLookups, i64)>,
) -> Result<TuiBindingStatus, TuiV2Unavailable> {
    timeout(budget, async {
        let transport =
            match (background, registered) {
                (Some((lookups, revision)), Some(registered)) => lookups
                    .begin((account.id, revision, registered.to_owned()), || {
                        let account = account.clone();
                        let registered = registered.to_owned();
                        async move { tui_transport(&account, None, Some(&registered), false).await }
                            .boxed()
                    })
                    .await?,
                _ => tui_transport(account, None, registered, false).await?,
            };
        let TuiTransport {
            client,
            binding,
            fixture,
            predecessors,
            install_predecessors,
            ..
        } = transport;
        let proof = probe.cloned().map(|mut probe| {
            probe.previous_generation = registered.and_then(|key| install_generation(&install_predecessors, key));
            probe
        });
        let status = tui_status(&client, &binding, fixture, proof.as_ref(), None).await?;
        Ok(TuiBindingStatus {
            key: tui_sender_key(&binding, fixture),
            current_release: fixture || binding.release_id == configured_account_release(),
            idle: status.idle,
            receipt_parked: status.receipt_parked,
            system_prompt_policy: status.system_prompt_policy,
            subagent_prompt: status.subagent_prompt,
            direct_https: status.direct_https,
            cli_version: status.cli_version,
            predecessors,
            install_predecessors,
        })
    })
    .await
    .map_err(|_| TuiV2Unavailable::ReadinessUnverified)?
}

/// 只探测已经登记的账号 sender。@param account 已授权账号。@return 可核验的绑定和空闲状态。
pub(crate) async fn tui_account_status(account: &Account) -> Result<(String, bool), AppError> {
    probe_tui_account(account, Duration::from_secs(2), None, None, None)
        .await
        .map(|status| (status.key, status.idle))
        .map_err(|err| err.into_error().into())
}

/// 当前真实发送器及经控制端授权的前驱。无需启动或重绑定账号。
#[derive(Debug)]
pub(super) struct TuiBindingStatus {
    pub(super) key: String,
    pub(super) current_release: bool,
    pub(super) idle: bool,
    pub(super) receipt_parked: bool,
    pub(super) system_prompt_policy: bool,
    pub(super) subagent_prompt: bool,
    pub(super) direct_https: bool,
    pub(super) cli_version: Option<String>,
    predecessors: Vec<String>,
    install_predecessors: Vec<String>,
}

impl TuiBindingStatus {
    /// 核对原工具回执的安装前驱。@param registered 原绑定。@return 经证实的源代次。
    pub(super) fn install_generation(&self, registered: &str) -> Option<u64> {
        install_generation(&self.install_predecessors, registered)
    }

    /// 判断原绑定已获准推进。@param registered 原绑定。@return 本次证据覆盖原登记。
    pub(super) fn can_advance(&self, registered: &str) -> bool {
        tui_binding_reaches(registered, &self.key)
            || self
                .predecessors
                .iter()
                .any(|key| tui_binding_reaches(registered, key))
    }
}

/// 只读查询可用于变更的同账号绑定证明。@param account 账号。@return 当前状态与前驱。
pub(super) async fn tui_transition_status(
    account: &Account,
) -> Result<TuiBindingStatus, TuiV2Unavailable> {
    probe_tui_account(account, Duration::from_secs(2), None, None, None).await
}

/// 检查账号自身的直发前置条件。@param account 原账号。@return 未满足的条件。
pub(super) fn tui_direct_prerequisite(account: &Account) -> Option<TuiV2Unavailable> {
    if tui_fixture(account) {
        return None;
    }
    if account.auth_type != AccountAuthType::Oauth {
        return Some(TuiV2Unavailable::OauthRequired);
    }
    if account.proxy_url.trim().is_empty() {
        return Some(TuiV2Unavailable::ProxyRequired);
    }
    None
}

/// 核对离开 V2 所需的空闲和原绑定。@param account 当前账号。@param registered 原登记。
/// @return 可切回的实际状态，或等待更多证据。
pub(super) async fn tui_rollback_readiness(
    account: &Account,
    registered: &str,
) -> Result<Option<TuiRollbackReadiness>, AppError> {
    let current = match probe_tui_account(account, Duration::from_secs(2), None, None, None).await {
        Ok(status) if !status.idle => return Ok(None),
        Ok(status) if status.can_advance(registered) => {
            return Ok(Some(TuiRollbackReadiness::Running));
        }
        Ok(status) => Some(status.key),
        Err(TuiV2Unavailable::NotRunning) => None,
        Err(error) => return Err(error.into_error().into()),
    };
    let generation = tui_sender_key_parts(registered).map_or(0, |(_, generation, _, _)| generation);
    let (base, secret, client) = runtime_management_config()?;
    let unavailable = || AppError::ServiceUnavailable("V2 回切环境待核对".into());
    let proof = client
        .get(format!("{base}/internal/v3/transport/{}", account.id))
        .query(&[
            ("wake", "false".to_owned()),
            ("tui_rollback_generation", generation.to_string()),
        ])
        .bearer_auth(secret)
        .timeout(Duration::from_secs(2))
        .send()
        .await
        .and_then(reqwest::Response::error_for_status)
        .map_err(|_| unavailable())?
        .json::<Option<TuiRollbackProof>>()
        .await
        .map_err(|_| unavailable())?;
    Ok(proof.and_then(|proof| proof.confirm(account.id, registered, current.as_deref())))
}

impl TuiRollbackProof {
    fn confirm(
        self,
        account: i64,
        registered: &str,
        current: Option<&str>,
    ) -> Option<TuiRollbackReadiness> {
        if self.scope.account_id != account || self.scope.generation == 0 {
            return None;
        }
        let environment = self.scope.environment_id.clone();
        let generation = self.scope.generation;
        let scope = self.scope.key();
        let readiness = match current {
            Some(current) if !self.stopped && current == scope => TuiRollbackReadiness::Running,
            None if self.stopped => TuiRollbackReadiness::Stopped,
            _ => return None,
        };
        // 空闲观测与归属凭据须指向同一个当前发送器。旧版凭据只用于收口原登记。
        let matches = |key: &str| tui_binding_reaches(registered, key);
        (matches(&scope)
            || self.predecessors.into_iter().any(|proof| {
                proof.account_id == account
                    && proof.environment_id == environment
                    && proof.generation > 0
                    && (proof.generation < generation
                        || self.stopped && proof.generation == generation)
                    && matches(&proof.key())
            }))
        .then_some(readiness)
    }
}

/// 只核对本轮登记过的实际 sender，包括滚动期间受限保留的旧远端。
/// @param account 原账号。@param registered 回执绑定。@param probe 原轮身份。
/// @param background 同批后台绑定查询及后端修订。@return 已认证的 sender 状态。
pub(super) async fn tui_receipt_status(
    account: &Account,
    registered: &str,
    probe: Option<&TuiReceiptProbe>,
    background: Option<(&TuiReceiptLookups, i64)>,
) -> Result<TuiBindingStatus, AppError> {
    probe_tui_account(
        account,
        Duration::from_secs(4),
        Some(registered),
        probe,
        background,
    )
    .await
    .map_err(|err| err.into_error().into())
}

/// 保存切换时按需唤醒同一账号，以实际 sender 状态核对绑定。
/// @param account 本次选择的账号。@return 同账号就绪状态。
pub(super) async fn tui_switch_status(account: &Account) -> Result<TuiBindingStatus, AppError> {
    if let Some(reason) = tui_direct_prerequisite(account) {
        return Err(reason.into_error().into());
    }
    // 保存可以等待远端只读检查完成，列表和详情仍沿用短预算。
    let status = probe_tui_account(account, Duration::from_secs(12), None, None, None).await;
    if tui_fixture(account) {
        return status.map_err(|err| err.into_error().into());
    }
    match status {
        Ok(status) if status.direct_https => return Ok(status),
        Ok(_) | Err(TuiV2Unavailable::NotRunning | TuiV2Unavailable::NotConfigured
                   | TuiV2Unavailable::ReadinessSource) => {}
        Err(error) => return Err(error.into_error().into()),
    }
    // 保存 V2 选择时才让编排准备固定交互 CLI，原生 V1 的常规准备无需安装该版本。
    let sender = ready_tui_sender(
        account,
        Instant::now() + Duration::from_millis(REQUEST_BUDGET_MS),
        true,
        None,
    )
    .await?;
    Ok(TuiBindingStatus {
        key: sender.key,
        current_release: true,
        idle: sender.idle,
        receipt_parked: false,
        system_prompt_policy: sender.system_prompt_policy,
        subagent_prompt: sender.subagent_prompt,
        direct_https: sender.direct_https,
        cli_version: sender.cli_version,
        predecessors: sender.predecessors,
        install_predecessors: sender.install_predecessors,
    })
}

fn reject_tui(account: i64, reason: TuiV2Unavailable) -> AppError {
    tracing::warn!(
        layer = "tui_v2",
        account_id = account,
        ?reason,
        "发送前拒绝 V2 请求"
    );
    reason.into_error().into()
}

/// 诊断未由管理动作绑定的 V2 账号。@param account 已授权账号。@return 发送前的不可用原因。
pub(super) async fn tui_unbound(account: &Account) -> AppError {
    let reason = probe_tui_account(account, Duration::from_secs(2), None, None, None)
        .await
        .err()
        .unwrap_or(TuiV2Unavailable::BindingUnverified);
    reject_tui(account.id, reason)
}

/// 对远端 `/cluster-transports/v2/...` 中继地址执行槽位无关主机归一化，
/// 将 `orchestrator-blue` / `orchestrator-green` 统一为规范稳定主机名 `orchestrator`，
/// 保证蓝绿切流前后远端 CC V2 持久回执绑定摘要与历史 `http://orchestrator:8000/...` 100% 字节一致。
/// @param endpoint 原始发送器绑定地址。@return 参与摘要计算的规范化地址。
fn canonical_binding_endpoint(endpoint: &str) -> std::borrow::Cow<'_, str> {
    if let Ok(mut url) = reqwest::Url::parse(endpoint)
        && url.path().starts_with(NODE_RELAY_PREFIX)
        && matches!(url.host_str(), Some("orchestrator-blue" | "orchestrator-green"))
        && url.set_host(Some("orchestrator")).is_ok()
    {
        return std::borrow::Cow::Owned(url.to_string());
    }
    std::borrow::Cow::Borrowed(endpoint)
}

fn tui_binding_key(binding: &TransportBinding, fixture: bool) -> String {
    if fixture {
        return format!("{}:{}", binding.environment_id, binding.generation);
    }
    let endpoint = canonical_binding_endpoint(&binding.endpoint);
    // 固定代次、发行和节点分配；私有 bearer 仅留在传输边界。
    format!(
        "v1:{:x}",
        Sha256::digest(
            serde_json::to_vec(&(
                binding.account_id,
                &binding.environment_id,
                binding.generation,
                &binding.release_id,
                endpoint.as_ref(),
            ))
            .expect("纯绑定字段可编码")
        )
    )
}

fn tui_sender_key(binding: &TransportBinding, fixture: bool) -> String {
    let exact = tui_binding_key(binding, fixture);
    if fixture {
        return exact;
    }
    let digest = exact.strip_prefix("v1:").expect("正式传输绑定带摘要");
    let endpoint = canonical_binding_endpoint(&binding.endpoint);
    // 远端路径含节点身份和分配修订。本机使用已核验的账号 sender 端点。
    let location = Sha256::digest(
        serde_json::to_vec(&(
            binding.account_id,
            &binding.environment_id,
            &binding.release_id,
            endpoint.as_ref(),
        ))
        .expect("纯绑定字段可编码"),
    );
    format!(
        "v3:{}:{}:{location:x}:{digest}",
        binding.environment_id, binding.generation
    )
}

fn tui_sender_key_parts(key: &str) -> Option<(&str, u64, &str, &str)> {
    let mut parts = key.strip_prefix("v3:")?.splitn(4, ':');
    Some((
        parts.next()?,
        parts.next()?.parse().ok()?,
        parts.next()?,
        parts.next()?,
    ))
}

fn tui_predecessor_keys(current: &TransportBinding, proofs: Vec<TuiBindingProof>) -> Vec<String> {
    proofs
        .into_iter()
        .filter_map(|proof| {
            if proof.account_id != current.account_id
                || proof.environment_id != current.environment_id
                || proof.generation == 0
                || proof.generation >= current.generation
                || proof.endpoint.is_empty()
                || proof.release_id.is_empty()
            {
                return None;
            }
            Some(proof.key())
        })
        .collect()
}

/// 确认实际与已登记的完整 sender 绑定相同。@param registered 已保存的键。@param actual 实际键。@return 是否同代同绑定。
pub(super) fn tui_same_binding(registered: &str, actual: &str) -> bool {
    if registered == actual {
        return true;
    }
    let Some((environment, generation, _, exact)) = tui_sender_key_parts(actual) else {
        return false;
    };
    registered.strip_prefix("v1:") == Some(exact)
        || registered == format!("v2:{environment}:{generation}:{exact}")
}

/// 校验账号、环境、发行和节点分配相同且代次严格前进。
/// @param registered 原登记键。@param actual 由当前受信登记生成的键。@return 是否仅推进代次。
pub(super) fn tui_later_generation(registered: &str, actual: &str) -> bool {
    let Some((environment, generation, location, _)) = tui_sender_key_parts(registered) else {
        return false;
    };
    tui_sender_key_parts(actual).is_some_and(|(current, next, binding, _)| {
        environment == current && generation < next && location == binding
    })
}

/// 判断受信前驱是否覆盖原登记。@param registered 原绑定。@param verified 编排已核验绑定。
/// @return 同一绑定或先在同一位置严格推进到该前驱。
fn tui_binding_reaches(registered: &str, verified: &str) -> bool {
    tui_same_binding(registered, verified) || tui_later_generation(registered, verified)
}

fn install_generation(predecessors: &[String], registered: &str) -> Option<u64> {
    predecessors.iter().find(|key| tui_same_binding(registered, key))
        .and_then(|key| tui_sender_key_parts(key).map(|(_, generation, _, _)| generation))
}

/// 已核验能力的当前 sender。后续准备直接复用同一已认证传输。
#[derive(Clone)]
pub(super) struct TuiReadySender {
    client: Client,
    binding: TransportBinding,
    pub(super) key: String,
    pub(super) idle: bool,
    agent_summary: bool,
    system_prompt_policy: bool,
    subagent_prompt: bool,
    direct_https: bool,
    sender_body_zstd: bool,
    cli_version: Option<String>,
    direct_required: bool,
    predecessors: Vec<String>,
    install_predecessors: Vec<String>,
    tui_oauth_profile: Option<Map<String, Value>>,
}

impl TuiReadySender {
    /// 核对安装授权覆盖的原回执绑定。@param registered 原键。@return 原进程代次。
    pub(super) fn install_generation(&self, registered: &str) -> Option<u64> {
        install_generation(&self.install_predecessors, registered)
    }

    /// 核对当前受信传输是否允许推进原登记。@param registered 旧键。@return 有已授权前驱时为真。
    pub(super) fn can_advance(&self, registered: &str) -> bool {
        tui_later_generation(registered, &self.key)
            || self
                .predecessors
                .iter()
                .any(|key| tui_binding_reaches(registered, key))
    }
    /// 报告真实 sender 与账号原绑定之间的冲突。@return 提交前的不可用错误。
    pub(super) fn binding_unavailable(&self) -> AppError {
        match reject_tui(self.binding.account_id, TuiV2Unavailable::BindingUnverified) {
            AppError::ServiceUnavailable(message) => AppError::TuiSenderUnavailable(message),
            error => error,
        }
    }
}

/// 解析账号登记并核验 sender 的实际能力。@param account 已授权账号。
/// @param deadline 请求的单调时钟截止。@param wake 是否允许沿编排合同唤醒。
/// @param registered 原回执已登记的绑定。
/// @return 原传输及其就绪证明，新轮只使用当前发行。
pub(super) async fn ready_tui_sender(
    account: &Account,
    deadline: Instant,
    wake: bool,
    registered: Option<&str>,
) -> Result<TuiReadySender, AppError> {
    if let Some(reason) = tui_direct_prerequisite(account) {
        super::diagnostics::tui_admission_rejected(reason.admission_branch());
        return Err(reject_tui(account.id, reason));
    }
    let deadline_reached = || {
        super::diagnostics::tui_admission_rejected("tui_readiness_deadline");
        AppError::AdmissionLimited { retry_after: 1 }
    };
    let budget = deadline
        .checked_duration_since(Instant::now())
        .ok_or_else(deadline_reached)?;
    let (transport, status) = timeout(budget, async {
        let transport = tui_transport(account, wake.then_some(budget), registered, true).await?;
        if registered.is_none()
            && !transport.fixture
            && transport.binding.release_id != configured_account_release()
            && !is_authorized_previous_remote_binding(&transport.binding)
        {
            // 滚动更新的旧本机绑定仍可被发现。仅已登记回执（或经宿主 remote_nodes 精确放行的远端滚动账号）
            // 可以继续使用旧发行发送器。
            return Err(TuiV2Unavailable::BindingUnverified);
        }
        let status = tui_status(
            &transport.client,
            &transport.binding,
            transport.fixture,
            None,
            Some(deadline),
        )
        .await?;
        if !transport.fixture && !status.direct_https {
            return Err(TuiV2Unavailable::DirectUnavailable);
        }
        Ok((transport, status))
    })
    .await
    .map_err(|_| deadline_reached())?
    .map_err(|reason| {
        super::diagnostics::tui_admission_rejected(reason.admission_branch());
        super::diagnostics::error_stage(reason.readiness_stage());
        reject_tui(account.id, reason)
    })?;
    let TuiTransport {
        client,
        binding,
        fixture,
        predecessors,
        install_predecessors,
        tui_oauth_profile,
    } = transport;
    let key = tui_sender_key(&binding, fixture);
    Ok(TuiReadySender {
        client,
        binding,
        key,
        idle: status.idle,
        agent_summary: status.agent_summary,
        system_prompt_policy: status.system_prompt_policy,
        subagent_prompt: status.subagent_prompt,
        direct_https: status.direct_https,
        sender_body_zstd: status.sender_body_zstd,
        cli_version: status.cli_version,
        direct_required: !fixture,
        predecessors,
        install_predecessors,
        tui_oauth_profile,
    })
}

/// 预留随本次 Gateway 请求持有，发出提交请求前可通知 sender 取消。
pub(super) struct TuiReservation {
    client: Client,
    binding: TransportBinding,
    identity_header: String,
    admission_deadline: Instant,
    pub(super) attempt_id: String,
    pub(super) capture_state: Option<&'static str>,
    pub(super) wire_capture: bool,
    capture: Option<Bytes>,
    agent_header_used: bool,
    submission_started: bool,
    signature_repair: bool,
    pub(super) repair_pending: bool,
    input_policy: bool,
    model_header_policy: bool,
    session_mapping: bool,
    native_session_pool: bool,
    pool_binding: Option<String>,
    title_session_mapping: bool,
    upstream_session: Option<String>,
    pub(super) managed_oauth: bool,
    pub(super) oauth_file: bool,
    tui_oauth_profile: Option<Map<String, Value>>,
    pub(super) continuation: bool,
    pub(super) recovered: bool,
}

impl TuiReservation {
    /// 按原预留的账号和已协商模式取本轮凭据。
    /// @param accounts 原账号服务。@param original_tool 是否交还原工具。
    /// @return 私有头、供账号恢复比较的已发 AT，以及覆盖本轮的活动许可。
    pub(super) async fn resolve_account_credentials(
        &self,
        accounts: &AccountService,
        original_tool: bool,
    ) -> Result<(Option<HeaderValue>, Option<String>, CredentialActivity), AppError> {
        let id = self.binding.account_id;
        if self.oauth_file {
            let (mut file, activity) = accounts.resolve_tui_oauth_file(id, original_tool).await?;
            file.profile = self.tui_oauth_profile.clone();
            Ok((Some(file.header()?), Some(file.access_token), activity))
        } else if self.managed_oauth {
            let (bearer, activity) = accounts
                .resolve_tui_upstream_token(id, original_tool)
                .await?;
            Ok((Some(tui_account_token_header(&bearer)?), None, activity))
        } else {
            Ok((
                None,
                None,
                accounts.upstream_tui_activity(id, original_tool).await?,
            ))
        }
    }
    /// 查询原来源是否确认出站会话映射协议。@return 是否支持本轮映射。
    pub(super) fn supports_session_mapping(&self) -> bool {
        self.session_mapping
    }

    /// 判断本轮已确认正式原生池协议。@return 同一源声明版本 2。
    pub(super) fn supports_native_pool(&self) -> bool {
        self.native_session_pool
    }

    /// 读取热进程或有效回执的已绑定 ID。@return 旧会话标记或原生 UUID，新分配时为空。
    pub(super) fn upstream_binding(&self) -> Option<&str> {
        self.pool_binding.as_deref()
    }

    /// 读取稳定的账号环境作用域。@return 环境 ID，进程代次变化不改变它。
    pub(super) fn pool_environment(&self) -> &str {
        &self.binding.environment_id
    }

    /// 查询来源是否可从标题的执行键恢复出站映射的原会话。@return 是否支持标题映射。
    pub(super) fn supports_title_session_mapping(&self) -> bool {
        self.session_mapping && self.title_session_mapping
    }

    /// 设置只在单次提交时传递的账号池结果。@param session 已解析的上游 UUID。
    pub(super) fn set_upstream_session(&mut self, session: &str) {
        debug_assert!(self.session_mapping);
        self.upstream_session = Some(session.to_owned());
    }

    /// 验证会改变隐私或字段准入的请求已由配套源完成准备。@param body 已解析入站。
    /// @return 旧源处理的普通文本可继续；受影响的请求在模型提交前返回升级提示。
    pub(super) fn verify_input_policy(&self, body: &Value) -> Result<(), AppError> {
        if self.input_policy || legacy_tui_input_compatible(body) {
            return Ok(());
        }
        Err(AppError::ServiceUnavailable(
            "当前 V2 sender 或事件源缺少输入校验能力，请升级账号内核".into(),
        ))
    }

    fn request(&self, action: &str) -> reqwest::RequestBuilder {
        self.client
            .post(format!(
                "{}/internal/tui-v2/{action}",
                self.binding.endpoint.trim_end_matches('/')
            ))
            .bearer_auth(&self.binding.secret)
            .header("x-v3-tui-reservation", &self.identity_header)
    }

    /// 只为已协商并启用采集的账号生成本轮入站观察。@param headers 原始入站头。@param raw 解码实体。@param parsed 正文对象。
    pub(super) fn observe_ingress(
        &mut self,
        headers: &HeaderMap,
        raw: &[u8],
        parsed: &Value,
        session_header: Option<&str>,
    ) {
        if self.capture_state == Some("available") {
            let context = [
                self.agent_header_used.then_some("x-claude-code-agent-id"),
                session_header,
            ];
            self.capture = super::native_capture::TuiCaptureInput::encode(
                headers,
                raw,
                parsed,
                &context,
                self.model_header_policy,
            );
            self.capture_state = Some(if self.capture.is_some() {
                "queued"
            } else {
                "dropped"
            });
        }
    }

    /// 使用已准备的单次预留发出实际请求。@param timeout 回包头期限。@return 原 sender 响应。
    #[cfg(test)]
    pub(super) async fn submit(
        mut self,
        ttfb_timeout: Duration,
    ) -> Result<reqwest::Response, AppError> {
        self.submit_with_account_credentials(Instant::now() + ttfb_timeout, None, None)
            .await
    }

    /// 提交原预留，按原来源协商的凭据协议发放本轮凭据。
    /// @param ttfb_deadline 公开回包头截止。@param credentials 敏感私有凭据头。
    /// @param reconnect 已登记可重连的工具回复。@return 原 sender 响应。
    pub(super) async fn submit_with_account_credentials(
        &mut self,
        ttfb_deadline: Instant,
        credentials: Option<HeaderValue>,
        reconnect: Option<&BeforeHeaders>,
    ) -> Result<reqwest::Response, AppError> {
        if self.managed_oauth != credentials.is_some() {
            return Err(AppError::ServiceUnavailable("V2 账号凭据协议未确认".into()));
        }
        // 发出请求后，断连或超时也可能已有 sender 接管。交由 sender 收尾，避免误取消原轮。
        self.submission_started = true;
        // 即使附带受信采集元数据，提交仍使用不可重放的流。
        let request = self
            .request("send")
            .header(TUI_GATEWAY_ID_HEADER, TUI_JSON_PROJECTION_V1)
            .header(TUI_SSE_PROJECTION_HEADER, TUI_SSE_PROJECTION_V1);
        let request = if let Some(credentials) = credentials {
            let name = if self.oauth_file {
                TUI_OAUTH_FILE
            } else {
                TUI_MANAGED_OAUTH
            };
            request.header(name, credentials)
        } else {
            request
        };
        let request = if let Some(session) = &self.upstream_session {
            request.header(TUI_UPSTREAM_SESSION, session)
        } else {
            request
        };
        let request = if let Some(bytes) = self.capture.take() {
            let request = if self.wire_capture { request.header(TUI_FINAL_CAPTURE, "1") } else { request };
            request.header(TUI_CAPTURE, "1")
                .body(reqwest::Body::wrap_stream(futures_util::stream::once(
                    async move { Ok::<_, IoError>(bytes) },
                )))
        } else {
            request.body(reqwest::Body::wrap_stream(empty::<Result<Bytes, IoError>>()))
        };
        // 等账本锁与网关准入共用截止。仅给明确的发送前拒绝留出私有回包时间。
        let reply_deadline = if self.continuation && ttfb_deadline == self.admission_deadline {
            ttfb_deadline + TUI_LEDGER_REPLY_WINDOW
        } else {
            ttfb_deadline
        };
        let private_deadline = Instant::now() + Duration::from_millis(REQUEST_BUDGET_MS);
        let sending = request.send();
        tokio::pin!(sending);
        let response = match timeout_at(reply_deadline, &mut sending).await {
            Ok(response) => response,
            Err(_) => {
                let reconnect = reconnect.ok_or_else(tui_submission_unknown_error)?;
                // 公开 502 后继续同一个不可重放的 HTTP future，保留正在生成的回复。
                reconnect.public_timeout().await;
                timeout_at(private_deadline, &mut sending)
                    .await
                    .map_err(|_| tui_submission_unknown_error())?
            }
        }
        .map_err(|_| tui_submission_unknown_error())?;
        // 定时器与响应可能同时就绪，须按实际观察时间核对迟到的私有回包。
        let observed = Instant::now();
        if observed >= reply_deadline
            || (observed >= ttfb_deadline
                && (response.status() != StatusCode::TOO_MANY_REQUESTS
                    || !tui_projection_marker(
                        response.headers(),
                        TUI_ERROR_SOURCE,
                        TUI_SUBMISSION_LEDGER,
                    )))
        {
            let reconnect = reconnect.ok_or_else(tui_submission_unknown_error)?;
            reconnect.public_timeout().await;
        }
        self.repair_pending = self.signature_repair
            && response.status() == StatusCode::BAD_REQUEST
            && tui_projection_marker(response.headers(), TUI_SIGNATURE_REPAIR, "pending");
        Ok(response)
    }

    /// 恢复已暂停的原轮。@param attempt 额外发送 UUID。@param remaining 原请求剩余时间。
    /// @return 已关联的第二次响应或明确拒绝提交。
    pub(super) async fn submit_signature_repair(
        &mut self,
        attempt: Uuid,
        remaining: Duration,
    ) -> Result<Option<reqwest::Response>, AppError> {
        debug_assert!(self.repair_pending);
        let id = attempt.to_string();
        let request = self
            .request("repair")
            .header(TUI_REPAIR_ATTEMPT, &id)
            .header(TUI_GATEWAY_ID_HEADER, TUI_JSON_PROJECTION_V1)
            .header(TUI_SSE_PROJECTION_HEADER, TUI_SSE_PROJECTION_V1)
            .body(reqwest::Body::wrap_stream(empty::<Result<Bytes, IoError>>()));
        let unknown = || AppError::BadGateway("V2 签名修复提交状态未知".into());
        let response = timeout(remaining, request.send())
            .await
            .map_err(|_| unknown())?
            .map_err(|_| unknown())?;
        if tui_projection_marker(response.headers(), TUI_REPAIR_ATTEMPT, &id) {
            self.repair_pending = false;
            return Ok(Some(response));
        }
        if response.status() == StatusCode::CONFLICT
            && tui_projection_marker(response.headers(), TUI_SIGNATURE_REPAIR, "declined")
        {
            self.repair_pending = false;
            return Ok(None);
        }
        if tui_projection_marker(response.headers(), ERROR_HEADER, "before-send") {
            // 旧中继明确未转发恢复请求，原发送器仍在等待，需要按原预留取消。
            return Ok(None);
        }
        Err(unknown())
    }
}

impl Drop for TuiReservation {
    fn drop(&mut self) {
        if (!self.submission_started || self.repair_pending)
            && let Ok(runtime) = tokio::runtime::Handle::try_current()
        {
            let request = self.request("cancel").timeout(Duration::from_secs(2));
            // 原 sender 按同一预留 ID 幂等取消，并保留自己的有界过期机制。
            runtime.spawn(async move {
                let _ = request.send().await;
            });
        }
    }
}

/// 只采信一份非负十进制秒数，日期已经由实际 HTTP 接收端在收到限流时换算。
fn tui_retry_seconds(headers: &HeaderMap) -> Option<u64> {
    let mut values = headers.get_all(RETRY_AFTER).iter();
    let raw = values.next()?.to_str().ok()?;
    if values.next().is_some() || !raw.bytes().all(|byte| byte.is_ascii_digit()) {
        return None;
    }
    raw.parse().ok()
}

/// 仅将绑定 Sender 的真实上游认证拒绝交给原账号恢复。
/// @param accounts 账号服务。@param id 原预留账号。@param failed_token 文件模式已发 AT。
/// @param response 受信私有响应头。@return 恢复尝试的生命周期独立于原请求取消。
pub(super) async fn recover_tui_oauth_after_response(
    accounts: &Arc<AccountService>,
    id: i64,
    failed_token: Option<String>,
    response: &reqwest::Response,
) {
    if let Some(token) = failed_token
        && response.status() == StatusCode::UNAUTHORIZED
        && tui_projection_marker(response.headers(), TUI_ERROR_SOURCE, "managed_oauth_http")
    {
        // 保证下一轮能看到拒绝。本轮只等待本地记账，上游刷新随后台任务继续。
        let accounts = accounts.clone();
        let (recorded, ready) = tokio::sync::oneshot::channel();
        tokio::spawn(async move {
            let state = accounts.record_tui_oauth_rejection(id, &token).await;
            let _ = recorded.send(());
            match state {
                Ok(true) => {
                    if accounts
                        .recover_upstream_token_after_unauthorized(id, &token)
                        .await
                        .is_err()
                    {
                        tracing::warn!(account_id = id, "V2 账号凭据恢复待处理");
                    }
                }
                Ok(false) => {}
                Err(_) => tracing::warn!(account_id = id, "V2 账号凭据拒绝登记失败"),
            }
        });
        let _ = ready.await;
    }
}

/// 在 sender 回包头到达之后投影已委托的原始响应，按原始事件判断会话拒答。
/// @param response 绑定且已鉴权的 sender HTTP 响应。@param account_id 正式账号。@return 公开 Messages 响应。
pub(super) async fn tui_public_response(
    response: reqwest::Response,
    account_id: Option<i64>,
) -> Result<Response, AppError> {
    let headers = response.headers();
    let retry_after = (response.status() == StatusCode::TOO_MANY_REQUESTS
        && (tui_projection_marker(headers, TUI_ERROR_SOURCE, "local_provider_http")
            || tui_projection_marker(headers, TUI_ERROR_SOURCE, "managed_oauth_http")
            || tui_projection_marker(headers, TUI_ERROR_SOURCE, TUI_SUBMISSION_LEDGER)
            || tui_projection_marker(headers, TUI_ERROR_SOURCE, TUI_WORKSPACE_BIND)
            || tui_projection_marker(headers, TUI_ERROR_SOURCE, "local_provider_backoff")))
    .then(|| tui_retry_seconds(headers))
    .flatten()
    .map(HeaderValue::from);
    let delegated = if tui_delegates_json(headers) {
        Some("application/json")
    } else if tui_projection_marker(headers, TUI_GATEWAY_ID_HEADER, TUI_SSE_PROJECTION_V1) {
        Some("text/event-stream")
    } else {
        None
    };
    if let Some(content_type) = delegated {
        if !response
            .headers()
            .get(CONTENT_TYPE)
            .is_some_and(|value| value == content_type)
            || response.headers().contains_key(CONTENT_ENCODING)
        {
            return Err(AppError::BadGateway("V2 sender 的委托响应头无效".into()));
        }
        // 私有控制面故障与模型策略拒绝都可能返回 403，仅模型给出的错误触发封禁。
        let policy_account = account_id.filter(|_| {
            response.status().is_success()
                || tui_projection_marker(headers, TUI_ERROR_SOURCE, "local_provider_http")
                || tui_projection_marker(headers, TUI_ERROR_SOURCE, "local_provider_event")
                || tui_projection_marker(headers, TUI_ERROR_SOURCE, "managed_oauth_http")
        });
        // 内部首响应期限已经结束。正文沿 sender 的分块空闲期限和正常化大小预算读取。
        let mut public = tui_sender_response::project_observed(
            response.status(),
            content_type,
            tui_private_body(response),
            policy_account,
        )
        .await?;
        public.extensions_mut().insert(TuiGatewayIds);
        if public.status() == StatusCode::TOO_MANY_REQUESTS
            && let Some(value) = retry_after
        {
            public.headers_mut().insert(RETRY_AFTER, value);
        }
        return Ok(public);
    }
    let mut public = Response::builder().status(response.status());
    if let Some(value) = retry_after {
        public = public.header(RETRY_AFTER, value);
    }
    if response
        .headers()
        .get(TUI_GATEWAY_ID_HEADER)
        .is_some_and(|value| value == "gateway")
    {
        public = public.extension(TuiGatewayIds);
    }
    for name in [CONTENT_TYPE, CONTENT_ENCODING] {
        if let Some(value) = response.headers().get(&name) {
            public = public.header(name, value);
        }
    }
    public
        .body(tui_private_body(response))
        .map_err(|_| AppError::BadGateway("V2 sender 响应头无效".into()))
}

/// 在投影前观察私有 HTTP 正文的实际读取结果。@param response 原私有响应。@return 原字节流。
fn tui_private_body(response: reqwest::Response) -> Body {
    #[cfg(all(target_os = "linux", feature = "v3-verification"))]
    if std::env::var("FLOWER_V2_STARTUP_TRACE").as_deref() == Ok("1") {
        use super::diagnostics::tui_reply_event;

        let result = if response.status().is_success() {
            "received"
        } else {
            "received_error"
        };
        let body = unfold(
            (Box::pin(response.bytes_stream()), false),
            move |(mut source, failed)| async move {
                match source.next().await {
                    Some(frame) => {
                        if frame.is_err() && !failed {
                            tui_reply_event("gateway_tui_private_body", "read_failed");
                        }
                        let failed = failed || frame.is_err();
                        Some((frame, (source, failed)))
                    }
                    None => {
                        if !failed {
                            tui_reply_event("gateway_tui_private_body", result);
                        }
                        None
                    }
                }
            },
        );
        return Body::from_stream(body);
    }
    Body::from_stream(response.bytes_stream())
}

/// 同一公开请求的原文和解析线索；身份、路由与认证始终由预留绑定独立校验。
#[derive(Clone, Copy)]
pub(super) struct TuiMessagesInput<'a> {
    pub body: &'a Bytes,
    pub headers: &'a HeaderMap,
    pub native_cc: bool,
    pub input_format: Option<&'static str>,
    pub agent_summary: bool,
    pub permission_classifier: bool,
    pub cli_version: TuiCliVersion,
    pub pressure_reclaim_secs: u64,
    pub oauth_file: bool,
    pub body_policy: TuiBodyPolicy,
    pub system_prompt_policy: TuiSystemPromptPolicy,
    pub claude_subagent_prompt: AccountPromptPlacement,
    pub signature_repair: Option<bool>,
}

/// 判断正文是否自报原生 billing 格式。@param body 入站正文。@return 是否含原生格式标记。
pub(super) fn has_tui_billing_marker(body: &Value) -> bool {
    let system = &body["system"];
    system.as_str().is_some_and(tui_billing_text)
        || system.as_array().is_some_and(|blocks| {
            blocks
                .iter()
                .any(|block| block["text"].as_str().is_some_and(tui_billing_text))
        })
}

fn tui_billing_text(text: &str) -> bool {
    text.trim_start().starts_with("x-anthropic-billing-header:")
}

/// 识别系统数组首段的官方 CLI 或 Agent SDK 身份。@param system 系统字段。@return 匹配的身份文本。
pub(super) fn tui_cli_system_identity(system: &Value) -> Option<&str> {
    let block = system.as_array()?.first()?;
    let text = block["text"].as_str()?;
    (block["type"] == "text"
        && matches!(
            text,
            CLAUDE_CODE_SYSTEM_PROMPT
                | "You are a Claude agent, built on Anthropic's Claude Agent SDK."
        ))
    .then_some(text)
}

/// 按 sender 的原生格式约定识别分叉候选。@param body 原请求。@param format 已核验的 CLI 格式。
/// @return 是否有 billing 标记，或具备受支持的 CLI 格式、官方身份和合法原生元数据。
pub(super) fn has_tui_native_format(body: &Value, format: Option<&str>) -> bool {
    if has_tui_billing_marker(body) {
        return true;
    }
    if format != Some("claude_code") || tui_cli_system_identity(&body["system"]).is_none() {
        return false;
    }
    let Some(user) = body
        .pointer("/metadata/user_id")
        .and_then(Value::as_str)
        .and_then(|user| serde_json::from_str::<Value>(user).ok())
    else {
        return false;
    };
    user["device_id"]
        .as_str()
        .is_some_and(|id| id.len() == 64 && id.bytes().all(|byte| byte.is_ascii_hexdigit()))
        && user["session_id"].as_str().is_some_and(tui_session_uuid)
        && user["account_uuid"]
            .as_str()
            .is_some_and(|id| id.is_empty() || tui_session_uuid(id))
}

fn tui_native_system_carrier(
    system: &RawValue,
    format: Option<&str>,
) -> Result<Option<Box<RawValue>>, AppError> {
    let invalid_native =
        || tui_input_rejection("invalid_native_request").expect("已登记原生输入错误");
    let system: Value = serde_json::from_str(system.get())
        .map_err(|_| tui_input_rejection("invalid_system").expect("已登记系统段格式错误"))?;
    if let Some(text) = system.as_str() {
        return if tui_billing_text(text) {
            Err(invalid_native())
        } else {
            Ok(None)
        };
    }
    let blocks = system
        .as_array()
        .ok_or_else(|| tui_input_rejection("invalid_system").expect("已登记系统段格式错误"))?;
    let mut billing = blocks.iter().enumerate().filter(|(_, block)| {
        block["text"].as_str().is_some_and(tui_billing_text)
    });
    let carrier = if let Some((index, block)) = billing.next() {
        if index != 0 || billing.next().is_some() {
            return Err(invalid_native());
        }
        // 首段仍交给事件源核对归因格式和账号元数据，原生构造器会以自己的账单段发送。
        block.clone()
    } else if format.is_some()
        && let Some(text) = tui_cli_system_identity(&system)
    {
        // 固定身份仅用于缺省归因的本地 CLI 分类，完整指令仍由内层 CLI 生成。
        json!({"type": "text", "text": text})
    } else {
        return Ok(None);
    };
    to_raw_value(&[carrier])
        .map(Some)
        .map_err(|_| AppError::Internal("V2 原生归因载体编码失败".into()))
}

#[derive(Deserialize)]
struct TuiSystemRow<'a> {
    role: String,
    #[serde(borrow)]
    output_config: Option<&'a RawValue>,
}

/// 使用旧源已支持的省略指令合同。@param body 原始正文。@param format 已核验 CLI 格式。
/// @return 只含相同业务消息、工具和必要协议载体的发送副本。
fn omit_tui_system_prompt(body: &Bytes, format: Option<&str>) -> Result<Bytes, AppError> {
    let invalid = |reason| tui_input_rejection(reason).expect("已登记 Messages 输入错误");
    let encode_error = |_| AppError::Internal("V2 正文投影编码失败".into());
    let mut root: RawObject =
        serde_json::from_slice(body).map_err(|_| invalid("invalid_parameter"))?;
    let mut keys = HashSet::with_capacity(root.0.len());
    if !root.0.iter().all(|(name, _)| keys.insert(name)) {
        return Err(invalid("invalid_parameter"));
    }
    if let Some(system) = root.field("system") {
        if let Some(carrier) = tui_native_system_carrier(system, format)? {
            *system = carrier;
        } else {
            root.remove("system");
        }
    }
    let messages = root.field("messages").ok_or_else(|| invalid("invalid_messages"))?;
    let rows: Vec<Box<RawValue>> =
        serde_json::from_str(messages.get()).map_err(|_| invalid("invalid_messages"))?;
    let mut dialogue = Vec::with_capacity(rows.len());
    for raw in rows {
        let row: TuiSystemRow<'_> =
            serde_json::from_str(raw.get()).map_err(|_| invalid("invalid_message"))?;
        if row.role != "system" {
            dialogue.push(raw);
        } else if row.output_config.is_some() {
            // 轮次控制与系统文本分开处理，留空内容可保留原位置和参数。
            let mut control: RawObject =
                serde_json::from_str(raw.get()).map_err(|_| invalid("invalid_message"))?;
            let position = control.0.iter().position(|(key, _)| key == "content")
                .ok_or_else(|| invalid("invalid_content"))?;
            // 控制行保留字段顺序；所有同名正文必须一起清除，才能保证忽略策略一致。
            control.remove("content");
            control.0.insert(position, ("content".into(), to_raw_value(&[] as &[Value]).map_err(encode_error)?));
            dialogue.push(to_raw_value(&control).map_err(encode_error)?);
        }
    }
    *messages = to_raw_value(&dialogue).map_err(encode_error)?;
    serde_json::to_vec(&root).map(Bytes::from).map_err(encode_error)
}

/// 旧源仅放行已知不会在新合同中删除字段或改变准入的基本 Messages 形状。
fn legacy_tui_input_compatible(body: &Value) -> bool {
    body.as_object().is_some_and(|obj| {
        obj.keys().all(|k| {
            matches!(
                k.as_str(),
                "model"
                    | "messages"
                    | "max_tokens"
                    | "stream"
                    | "tools"
                    | "tool_choice"
                    | "thinking"
                    | "temperature"
                    | "system"
                    | "output_config"
            )
        })
    }) && body["messages"].as_array().is_some_and(|rows| {
        rows.iter().all(|row| {
            row.as_object()
                .is_some_and(|obj| obj.keys().all(|k| matches!(k.as_str(), "role" | "content")))
        })
    }) && !has_tui_billing_marker(body)
        && !body["system"].as_array().is_some_and(|blocks| {
            blocks.iter().any(|block| {
                !block.as_object().is_some_and(|fields| {
                    fields
                        .keys()
                        .all(|key| matches!(key.as_str(), "type" | "text"))
                })
            })
        })
}

/// 按 CLI 协议格式与入口识别来源，客户端版本准入由网关访问策略负责。
/// @param headers 原始入口头。@return 原生格式线索；鉴权与工具归属沿原合同核对。
pub(super) fn tui_cli_format(headers: &HeaderMap) -> Option<&'static str> {
    static CLI: LazyLock<Regex> = LazyLock::new(|| {
        // 兼容 Claude Code 定时任务（workload/cron）等官方附加标签，避免识别为空后跳过压缩会话归属。
        Regex::new(r"^claude-cli/([0-9]+\.[0-9]+\.[0-9]+) \(external, (?:cli|sdk-cli|claude-vscode)(?:, (?:agent-sdk|workload)/[0-9A-Za-z._+-]+)*\)$")
            .expect("CLI 来源格式表达式")
    });
    let mut values = headers.get_all(USER_AGENT).iter();
    let ua = values.next()?.to_str().ok()?;
    if values.next().is_some() {
        return None;
    }
    Some(if &CLI.captures(ua)?[1] == "2.1.280" {
        "claude_code_280"
    } else {
        "claude_code"
    })
}

fn tui_agent_hint<'a>(input: &TuiMessagesInput<'a>) -> Result<Option<&'a str>, AppError> {
    if !input.native_cc {
        return Ok(None);
    }
    tui_agent_header(input.headers)
}

/// 读取唯一且有效的原生子代理标识。@param headers 公开入口头。@return 可选的标识。
pub(super) fn tui_agent_header(headers: &HeaderMap) -> Result<Option<&str>, AppError> {
    let mut hints = headers.get_all("x-claude-code-agent-id").iter();
    let Some(value) = hints.next() else {
        return Ok(None);
    };
    let invalid = || AppError::BadRequest("V2 客户端代理标识无效".into());
    let value = value.to_str().map_err(|_| invalid())?;
    if hints.next().is_some() || !super::request_session::valid_id(value) {
        return Err(invalid());
    }
    Ok(Some(value))
}

/// 在取得 HTTP 槽前，让受信 sender 准备原轮或保留新进程。
/// @param sender 同次核验且已按账号登记的传输。@param principal_id 真实入口令牌 ID。
/// @param session_id 已解析的显式会话。@param input 同轮入站正文与协议选项。@param deadline 原请求截止。
/// @param continuation_only 是否只接纳已登记的原轮。@return 绑定原 sender、主体与正文的单次预留。
pub(super) async fn prepare_tui(
    sender: TuiReadySender,
    principal_id: i64,
    session_id: &str,
    input: TuiMessagesInput<'_>,
    deadline: Instant,
    continuation_only: bool,
    receipt_generation: Option<u64>,
) -> Result<TuiReservation, AppError> {
    let limited = || AppError::AdmissionLimited { retry_after: 1 };
    let remaining = || {
        deadline
            .checked_duration_since(Instant::now())
            .ok_or_else(limited)
    };
    if input.agent_summary && !sender.agent_summary {
        super::diagnostics::tui_admission_rejected("tui_prepare_agent_summary_capability");
        return Err(AppError::ServiceUnavailable(
            "原生进度请求需要支持独立摘要的账号发送器".into(),
        ));
    }
    let format = input.input_format;
    let ignore_system_prompt = input.system_prompt_policy == TuiSystemPromptPolicy::Ignore;
    let (body, system_policy) = if ignore_system_prompt {
        // 在私有准备之前完成投影。状态查询和实际绑定可跨事件源换代。
        (omit_tui_system_prompt(input.body, format)?, TuiSystemPromptPolicy::Append)
    } else {
        (input.body.clone(), input.system_prompt_policy)
    };
    let explicit_system_policy = !input.native_cc && system_policy != TuiSystemPromptPolicy::Append;
    let subagent_prompt =
        sender.subagent_prompt && input.claude_subagent_prompt != AccountPromptPlacement::Off;
    if explicit_system_policy && !sender.system_prompt_policy {
        super::diagnostics::tui_admission_rejected("tui_prepare_system_prompt_capability");
        return Err(AppError::ServiceUnavailable(
            "原生账号发送器尚未支持客户端系统提示词动作".into(),
        ));
    }
    let TuiReadySender {
        client,
        binding,
        tui_oauth_profile,
        direct_required,
        sender_body_zstd,
        ..
    } = sender;
    let agent_hint = tui_agent_hint(&input)?;
    if agent_hint.is_some()
        && session_id.starts_with(super::tui_tool_history::SERVER_SESSION_PREFIX)
    {
        return Err(AppError::BadRequest(
            "V2 子代理需要已登记的客户端会话".into(),
        ));
    }
    let identity = TuiReservationIdentity {
        account_id: binding.account_id,
        environment_id: &binding.environment_id,
        generation: binding.generation,
        principal_id,
        session_id,
        reservation_id: Uuid::new_v4().to_string(),
        deadline_unix_ms: now_ms().saturating_add(
            remaining()
                .inspect_err(|_| super::diagnostics::tui_admission_rejected("tui_prepare_deadline"))?
                .as_millis() as u64,
        ),
        continuation_only,
        receipt_generation,
        agent_hint,
        agent_summary: input.agent_summary,
    };
    let identity_header = STANDARD.encode(
        serde_json::to_vec(&identity)
            .map_err(|_| AppError::Internal("V2 预留身份编码失败".into()))?,
    );
    let attempt_id = identity.reservation_id.clone();
    super::diagnostics::tui_reservation(&attempt_id);
    let mut reservation = TuiReservation {
        client,
        binding,
        identity_header,
        admission_deadline: deadline,
        attempt_id,
        agent_header_used: agent_hint.is_some(),
        capture_state: None,
        wire_capture: false,
        capture: None,
        input_policy: false,
        model_header_policy: false,
        session_mapping: false,
        native_session_pool: false,
        pool_binding: None,
        title_session_mapping: false,
        upstream_session: None,
        managed_oauth: false,
        oauth_file: false,
        tui_oauth_profile,
        submission_started: false,
        signature_repair: false,
        repair_pending: false,
        continuation: false,
        recovered: false,
    };
    let mut prepare = reservation.request("prepare");
    if let Some(known) = input.signature_repair {
        prepare = prepare.header(TUI_SIGNATURE_REPAIR, if known { "known" } else { "1" });
    }
    if input.oauth_file {
        prepare = prepare.header(TUI_OAUTH_FILE, "1");
    }
    if direct_required {
        prepare = prepare.header(TUI_DIRECT_HTTPS, "1");
    }
    let observe = super::diagnostics::current_log_mode() == RequestLogMode::Debug;
    if observe {
        prepare = prepare.header(TUI_CAPTURE, "1").header(TUI_CLI_SUBMISSION, "1")
            .header(TUI_INGRESS_CAPTURE, "1");
        // 辅助轮沿用账号转发正文。这里只观察入口和组装，保留最终写出未采集的边界。
        if auxiliary_original_session(session_id).is_none() {
            prepare = prepare.header(TUI_FINAL_CAPTURE, "1");
        }
    }
    let apply_policy = input.body_policy != TuiBodyPolicy::default();
    if apply_policy {
        prepare = prepare.header(
            TUI_BODY_POLICY,
            serde_json::to_string(&input.body_policy)
                .map_err(|_| AppError::Internal("V2 本轮正文设置无法编码".into()))?,
        );
    }
    if explicit_system_policy {
        prepare = prepare.header(TUI_SYSTEM_PROMPT_POLICY, system_policy.as_str());
    }
    if subagent_prompt {
        prepare = prepare.header(TUI_SUBAGENT_PROMPT, input.claude_subagent_prompt.as_str());
    }
    if let Some(format) = format {
        prepare = prepare.header(TUI_INPUT_FORMAT, format);
    }
    prepare = prepare.header(TUI_MODEL_HEADER_POLICY, "1");
    if input.permission_classifier {
        prepare = prepare.header(TUI_PERMISSION_CLASSIFIER, "1");
    }
    prepare = prepare.header(TUI_CLI_PREFERENCE, input.cli_version.as_str());
    prepare = prepare.header(TUI_PRESSURE_RECLAIM, input.pressure_reclaim_secs.to_string());
    let model_headers = tui_model_headers(input.headers, true)?;
    // 私有 HTTP 客户端会自动补 Accept；在此保留公开入口筛选后的真实缺省状态。
    if !model_headers.contains_key("accept") {
        prepare = prepare.header(TUI_MODEL_ACCEPT_OMITTED, "1");
    }
    for (name, value) in model_headers {
        prepare = prepare.header(name, tui_header_value(&value)?);
    }
    let (body, compressed) =
        maybe_compress_remote_body(&reservation.binding.endpoint, sender_body_zstd, body).await;
    if compressed {
        prepare = prepare.header(INTERNAL_BODY_ENCODING_HEADER, "zstd");
    }
    let response = prepare
        .body(body)
        .timeout(remaining()?)
        .send()
        .await
        .map_err(|error| {
            super::diagnostics::error_stage("tui_prepare_http");
            if error.is_timeout() {
                limited()
            } else {
                AppError::TuiSenderUnavailable("V2 sender 准备通道不可用".into())
            }
        })?;
    if matches!(
        response.status(),
        StatusCode::SERVICE_UNAVAILABLE | StatusCode::TOO_MANY_REQUESTS
    ) {
        let stage = tui_failure_stage(
            response.headers(),
            &[
                TUI_SENDER_CONFIG,
                TUI_PREPARE_LEDGER,
                TUI_PREPARE_BIND,
                TUI_PREPARE_EXCHANGE,
                TUI_PREPARE_POOL_PROTOCOL,
                TUI_DIRECT_UNAVAILABLE,
            ],
        );
        if let Some(stage) = stage.or_else(|| {
            (response.status() == StatusCode::SERVICE_UNAVAILABLE).then_some("tui_prepare")
        }) {
            super::diagnostics::error_stage(stage);
        }
        if stage == Some(TUI_PREPARE_POOL_PROTOCOL)
            && response.status() == StatusCode::SERVICE_UNAVAILABLE
        {
            return Err(AppError::TuiSenderUnavailable(
                "V2 sender 未确认本轮上游会话协议".into(),
            ));
        }
    }
    if let Some(mut error) = response
        .headers()
        .get(TUI_PREPARE_REASON)
        .and_then(|value| value.to_str().ok())
        .and_then(tui_input_rejection)
        && let AppError::TuiInput { status, code, detail, .. } = &mut error
        && (response.status() == *status
            || *code == "unrecoverable_tool" && response.status() == StatusCode::BAD_REQUEST)
    {
        if continuation_only && *code == "tool_history_changed" {
            let mut details = response.headers().get_all(TUI_PREPARE_DETAIL).iter();
            *detail = details
                .next()
                .filter(|_| details.next().is_none())
                .and_then(|value| value.to_str().ok())
                .and_then(tui_tool_history_detail);
            if let Some(detail) = *detail {
                super::diagnostics::tui_tool_history_changed(detail);
            }
        }
        return Err(error);
    }
    match response.status() {
        StatusCode::NO_CONTENT => {
            if subagent_prompt
                && !tui_projection_marker(response.headers(), TUI_SUBAGENT_PROMPT, "1")
            {
                return Err(AppError::ServiceUnavailable("V2 子代理提示准备回执缺失".into()));
            }
            if session_id.starts_with(SUGGESTION_SESSION_PREFIX)
                && !tui_projection_marker(response.headers(), TUI_PROMPT_SUGGESTION, "1")
            {
                super::diagnostics::error_stage(TUI_PREPARE_EXCHANGE);
                return Err(AppError::ServiceUnavailable("V2 建议请求需要支持独立建议的账号发送器".into()));
            }
            reservation.managed_oauth =
                tui_projection_marker(response.headers(), TUI_MANAGED_OAUTH, "1");
            reservation.oauth_file = tui_projection_marker(response.headers(), TUI_OAUTH_FILE, "1");
            if reservation.oauth_file && (!input.oauth_file || !reservation.managed_oauth) {
                return Err(AppError::ServiceUnavailable("V2 文件凭据协议不匹配".into()));
            }
            if direct_required
                && (!reservation.oauth_file
                    || !tui_projection_marker(response.headers(), TUI_DIRECT_HTTPS, "1")
                    || !tui_projection_marker(
                        response.headers(),
                        TUI_CLI_PREFERENCE,
                        input.cli_version.as_str(),
                    ))
            {
                super::diagnostics::error_stage(TUI_DIRECT_UNAVAILABLE);
                return Err(TuiV2Unavailable::DirectUnavailable.into_error().into());
            }
            reservation.input_policy =
                tui_projection_marker(response.headers(), TUI_INPUT_POLICY, "1");
            reservation.model_header_policy =
                tui_projection_marker(response.headers(), TUI_MODEL_HEADER_POLICY, "1");
            reservation.session_mapping =
                tui_projection_marker(response.headers(), TUI_UPSTREAM_SESSION, "1")
                    || tui_projection_marker(response.headers(), TUI_UPSTREAM_SESSION, "2");
            reservation.native_session_pool =
                tui_projection_marker(response.headers(), TUI_UPSTREAM_SESSION, "2");
            reservation.pool_binding = if reservation.native_session_pool {
                response
                    .headers()
                    .get(TUI_UPSTREAM_BOUND)
                    .map(|v| {
                        v.to_str()
                            .ok()
                            .filter(|v| *v == "legacy" || tui_session_uuid(v))
                            .map(str::to_owned)
                            .ok_or_else(|| AppError::BadGateway("V2 上游绑定响应无效".into()))
                    })
                    .transpose()?
            } else {
                None
            };
            reservation.title_session_mapping =
                tui_projection_marker(response.headers(), TUI_TITLE_SESSION_MAPPING, "1")
                    || tui_projection_marker(response.headers(), TUI_TITLE_SESSION_MAPPING, "2");
            reservation.signature_repair = input.signature_repair.is_some()
                && tui_projection_marker(response.headers(), TUI_SIGNATURE_REPAIR, "1");
            if observe {
                reservation.wire_capture = tui_projection_marker(response.headers(), TUI_FINAL_CAPTURE, "1");
                reservation.capture_state = match response
                    .headers()
                    .get(TUI_CAPTURE)
                    .map(HeaderValue::as_bytes)
                {
                    Some(b"1") => Some("available"),
                    Some(b"disabled") => Some("disabled"),
                    _ => None,
                };
            }
            if apply_policy
                && response
                    .headers()
                    .get(TUI_BODY_POLICY)
                    .is_none_or(|v| v != "1")
            {
                return Err(AppError::ServiceUnavailable(
                    "V2 sender 未确认本轮正文设置".into(),
                ));
            }
            if explicit_system_policy
                && !tui_projection_marker(response.headers(), TUI_SYSTEM_PROMPT_POLICY, "1")
            {
                return Err(AppError::ServiceUnavailable(
                    "V2 sender 未确认客户端系统提示词动作".into(),
                ));
            }
            if ignore_system_prompt && input.permission_classifier
                && !tui_projection_marker(response.headers(), TUI_PERMISSION_CLASSIFIER, "1")
            {
                // 旧源需要从系统正文识别该独立轮。缺少工作区回执时停在准备阶段。
                return Err(AppError::ServiceUnavailable(
                    "当前 V2 事件源未确认独立权限判定工作区".into(),
                ));
            }
            match response
                .headers()
                .get("x-v3-tui-handoff-kind")
                .map(HeaderValue::as_bytes)
            {
                Some(b"continuation") => reservation.continuation = true,
                Some(b"recovered") if continuation_only => {
                    reservation.continuation = true;
                    reservation.recovered = true;
                }
                Some(b"new") if !continuation_only => {}
                _ => {
                    return Err(AppError::ServiceUnavailable(
                        "V2 sender 未确认预留类别".into(),
                    ));
                }
            }
            Ok(reservation)
        }
        StatusCode::TOO_MANY_REQUESTS
            if response
                .headers()
                .get(TUI_PREPARE_REASON)
                .is_some_and(|value| value == "local_provider_backoff") =>
        {
            match tui_retry_seconds(response.headers()) {
                Some(retry_after) => Err(AppError::TuiProviderBackoff { retry_after }),
                None => Err(AppError::BadGateway(
                    "V2 sender 的提供方退避期限无效".into(),
                )),
            }
        }
        StatusCode::TOO_MANY_REQUESTS => Err(limited()),
        StatusCode::SERVICE_UNAVAILABLE | StatusCode::UNPROCESSABLE_ENTITY
            if response
                .headers()
                .get(TUI_PREPARE_REASON)
                .is_some_and(|value| value == "subagent_capacity") =>
        {
            Err(AppError::TuiSubagentCapacity)
        }
        StatusCode::UNPROCESSABLE_ENTITY => Err(AppError::TuiInputUnsupported),
        StatusCode::BAD_REQUEST | StatusCode::CONFLICT
            if response
                .headers()
                .get(TUI_PREPARE_REASON)
                .is_some_and(|value| value == "subagent_ambiguous") =>
        {
            Err(AppError::TuiSubagentAmbiguous)
        }
        StatusCode::BAD_REQUEST | StatusCode::FORBIDDEN => Err(AppError::BadGateway(
            "V2 sender 未确认准备请求的归属".into(),
        )),
        StatusCode::CONFLICT => Err(AppError::Conflict("V2 sender 预留待收口".into())),
        _ => Err(AppError::ServiceUnavailable("V2 sender 未准备就绪".into())),
    }
}

/// 只解析已经运行的账号环境，后台准备不会唤醒休眠环境。
/// @param account 当前账号快照。
/// @return 已验证绑定；环境停止或未配置 V3 时为空。
pub(crate) async fn prepare_existing(
    account: &Account,
) -> Result<Option<PreparedTransport>, AppError> {
    prepare_existing_binding(account, None, false).await
}

fn wants_tui_oauth_profile(account: &Account) -> bool {
    account.request_backend == TUI_V2 && account.auth_type == AccountAuthType::Oauth
}

async fn prepare_existing_binding(
    account: &Account,
    registered: Option<&str>,
    include_profile: bool,
) -> Result<Option<PreparedTransport>, AppError> {
    let base = std::env::var("V3_RUNTIME_URL").unwrap_or_default();
    if base.is_empty() {
        return Ok(None);
    }
    let secret = std::env::var("V3_INTERNAL_TOKEN").map_err(|_| {
        AppError::ServiceUnavailable("v3 runtime authentication unavailable".into())
    })?;
    let client = Client::builder()
        .no_proxy()
        .redirect(Policy::none())
        .no_gzip()
        .no_brotli()
        .no_deflate()
        .connect_timeout(Duration::from_secs(5))
        .build()
        .map_err(|_| AppError::ServiceUnavailable("v3 bridge unavailable".into()))?;
    let deployment = std::env::var("V3_DEPLOYMENT_ID").unwrap_or_default();
    let release = configured_account_release();
    prepare_existing_binding_from_runtime(
        account,
        client,
        &base,
        &secret,
        &deployment,
        &release,
        registered,
        include_profile,
        Duration::from_secs(10),
    )
    .await
}

/// 分离配置来源与传输，便于测试注入回环编排器并覆盖超时、未就绪与非法绑定错误归类。
/// @param account 当前账号。@param client 不继承代理的内部客户端。@param base 调度器入口。
/// @param secret 内部鉴权值。@param deployment 部署归属。@param release 发布归属。
/// @param registered 已登记绑定键。@param include_profile 是否读取 OAuth 档案。
/// @param request_timeout 本次只读查询的请求超时上限。@return 已验证绑定或未运行空值。
#[allow(clippy::too_many_arguments)]
async fn prepare_existing_binding_from_runtime(
    account: &Account,
    client: Client,
    base: &str,
    secret: &str,
    deployment: &str,
    release: &str,
    registered: Option<&str>,
    include_profile: bool,
    request_timeout: Duration,
) -> Result<Option<PreparedTransport>, AppError> {
    let wire: Option<RuntimeBinding> = client
        .get(format!(
            "{}/internal/v3/transport/{}?wake=false",
            base.trim_end_matches('/'),
            account.id
        ))
        .query(&[(
            "tui_oauth_profile",
            include_profile && wants_tui_oauth_profile(account),
        )])
        .query(
            &registered
                .map(|_| ("tui_previous_release", true))
                .into_iter()
                .collect::<Vec<_>>(),
        )
        .bearer_auth(secret)
        .timeout(request_timeout)
        .send()
        .await
        .map_err(|_| AppError::ServiceUnavailable("运行绑定读取失败".into()))?
        .error_for_status()
        .map_err(|_| AppError::ServiceUnavailable("运行绑定未就绪".into()))?
        .json()
        .await
        .map_err(|_| AppError::ServiceUnavailable("运行绑定无效".into()))?;
    let Some(RuntimeBinding {
        binding,
        agy_progress_prompt_protocol,
        agy_subagent_prompt_protocol,
        agy_auto_compact_protocol,
        agy_credential_relay_protocol,
        agy_pdf_render_protocol,
        sender_body_zstd_protocol,
        agy_request_backend,
        tui_predecessors,
        tui_oauth_profile,
        ..
    }) = wire
    else {
        return Ok(None);
    };
    validate_existing_binding(&binding, account.id, deployment, release, registered)?;
    let client = binding_client(client, &binding, secret)?;
    Ok(Some(PreparedTransport {
        account_id: account.id,
        v2_selected: account.request_backend == TUI_V2,
        route: PreparedRoute::V3 { client, binding },
        tool_continuation_mode: AgyToolContinuationMode::Claim,
        long_agy_generation: false,
        agy_tui_stream: false,
        agy_tui: agy_request_backend.as_deref() == Some("agy_tui"),
        agy_progress_prompt: agy_progress_prompt_protocol == 1,
        agy_subagent_prompt: agy_subagent_prompt_protocol == 1,
        agy_auto_compact_override: agy_auto_compact(
            account,
            agy_auto_compact_protocol,
            agy_request_backend.as_deref(),
        ),
        agy_credential_relay: agy_credential_relay_protocol == 1
            && agy_request_backend.as_deref() == Some("agy_tui"),
        agy_pdf_render: agy_pdf_render_protocol == 1
            && agy_request_backend.as_deref() == Some("agy_tui"),
        sender_body_zstd: AtomicBool::new(sender_body_zstd_protocol == 1),
        tui_predecessors,
        tui_oauth_profile,
    }))
}

/// 绑定确认发送器与 V2 内核都支持时，冻结账号当前的自动压缩阈值。
/// @param account 本次准入读取的账号。@param protocol 编排器授予的能力位。@param backend 已选请求后端。
/// @return 非空阈值；未配置或链路不支持时为空，私有信封随之省略字段。
fn agy_auto_compact(account: &Account, protocol: u32, backend: Option<&str>) -> Option<String> {
    (protocol == 1 && backend == Some("agy_tui") && !account.agy_auto_compact_override.is_empty())
        .then(|| account.agy_auto_compact_override.clone())
}

/// 分离配置来源与传输，测试可注入仅解析到回环地址的客户端。
/// @param account 当前账号。
/// @param client 不继承代理的内部客户端。
/// @param base 调度器入口。
/// @param secret 内部鉴权值。
/// @param deployment 部署归属。
/// @param release 发布归属。
/// @param preparation_timeout 剩余准备期限。
/// @param prepare_tui 是否准备本账号的正式交互 CLI。
/// @return 身份验证后的发送通道。
#[allow(clippy::too_many_arguments)]
async fn prepare_from_runtime(
    account: &Account,
    client: Client,
    base: &str,
    secret: &str,
    deployment: &str,
    release: &str,
    preparation_timeout: Duration,
    prepare_tui: bool,
    recovery_lease: Option<&str>,
) -> Result<PreparedTransport, AppError> {
    let request = client
        .get(format!(
            "{}/internal/v3/transport/{}",
            base.trim_end_matches('/'),
            account.id
        ))
        .query(&[("tui_oauth_profile", wants_tui_oauth_profile(account))]);
    let request = if prepare_tui { request.query(&[("prepare_tui", true)]) } else { request };
    // 恢复租约经私有请求头透传，避免出现在访问日志 URL 查询串中。
    let request = if let Some(lease) = recovery_lease {
        request.header("x-v3-recovery-lease", lease)
    } else {
        request
    };
    let response = request
        .bearer_auth(secret)
        .timeout(preparation_timeout.min(Duration::from_secs(120)))
        .send()
        .await
        .map_err(|_| AppError::ServiceUnavailable("account environment unavailable".into()))?;
    if !response.status().is_success() {
        // 内部错误仅接受明确资源码，未知状态不能伪装成预算不足。
        let reason = response
            .headers()
            .get("x-v3-runtime-reason")
            .and_then(|value| value.to_str().ok())
            .filter(|value| {
                matches!(
                    *value,
                    "native_sender_budget_missing"
                        | "native_sender_budget_insufficient"
                        | "account_memory_insufficient"
                )
            })
            .unwrap_or("account environment not ready");
        return Err(AppError::ServiceUnavailable(reason.into()));
    }
    let RuntimeBinding {
        binding,
        agy_tool_continuation_mode,
        agy_tool_continuation_protocol,
        agy_generation_seconds,
        agy_tui_stream_seconds,
        agy_progress_prompt_protocol,
        agy_subagent_prompt_protocol,
        agy_auto_compact_protocol,
        agy_credential_relay_protocol,
        agy_pdf_render_protocol,
        sender_body_zstd_protocol,
        agy_request_backend,
        tui_predecessors,
        tui_oauth_profile,
    } = response
        .json()
        .await
        .map_err(|_| AppError::ServiceUnavailable("invalid runtime binding".into()))?;
    validate_binding(&binding, account.id, deployment, release)?;
    if agy_tool_continuation_mode != AgyToolContinuationMode::Claim
        && agy_tool_continuation_protocol != 1
    {
        return Err(AppError::ServiceUnavailable(
            "当前 AGY 发送器或请求内核暂不支持所选续轮模式".into(),
        ));
    }
    let client = binding_client(client, &binding, secret)?;
    Ok(PreparedTransport {
        account_id: account.id,
        v2_selected: account.request_backend == TUI_V2,
        route: PreparedRoute::V3 { client, binding },
        tool_continuation_mode: agy_tool_continuation_mode,
        long_agy_generation: agy_generation_seconds == AGY_REQUEST_SECONDS as u64,
        agy_tui_stream: agy_tui_stream_seconds == AGY_TUI_STREAM_SECONDS,
        agy_tui: agy_request_backend.as_deref() == Some("agy_tui"),
        agy_progress_prompt: agy_progress_prompt_protocol == 1,
        agy_subagent_prompt: agy_subagent_prompt_protocol == 1,
        agy_auto_compact_override: agy_auto_compact(
            account,
            agy_auto_compact_protocol,
            agy_request_backend.as_deref(),
        ),
        agy_credential_relay: agy_credential_relay_protocol == 1
            && agy_request_backend.as_deref() == Some("agy_tui"),
        agy_pdf_render: agy_pdf_render_protocol == 1
            && agy_request_backend.as_deref() == Some("agy_tui"),
        sender_body_zstd: AtomicBool::new(sender_body_zstd_protocol == 1),
        tui_predecessors,
        tui_oauth_profile,
    })
}

impl PreparedTransport {
    /// 从已经验证的绑定提取本次实际发送位置，不公开地址或认证材料。
    /// @return 原节点、环境和代次；直连兼容通道为空。
    pub(crate) fn execution_location(&self) -> Option<ExecutionLocation> {
        let PreparedRoute::V3 { binding, .. } = &self.route else {
            return None;
        };
        let endpoint = reqwest::Url::parse(&binding.endpoint).ok()?;
        let (node_key, assignment_revision) =
            if let Some(rest) = endpoint.path().strip_prefix(NODE_RELAY_PREFIX) {
                let parts: Vec<_> = rest.split('/').collect();
                (parts.get(1)?.to_string(), Some(parts.get(3)?.parse().ok()?))
            } else {
                ("local".into(), None)
            };
        Some(ExecutionLocation {
            node_key,
            environment_id: binding.environment_id.clone(),
            generation: binding.generation,
            assignment_revision,
        })
    }

    /// 经已验证运行绑定同步空闲策略，兼容尚在切换的旧sender。
    /// @param seconds 已验证的全局回收秒数。
    /// @return 支持该接口时返回true，旧sender返回false，传输故障返回错误。
    pub(crate) async fn sync_native_idle_timeout(&self, seconds: u64) -> Result<bool, AppError> {
        validate_idle_timeout(seconds)?;
        let PreparedRoute::V3 { client, binding } = &self.route else {
            return Err(AppError::ServiceUnavailable("空闲策略需要V3 sender".into()));
        };
        let response = client
            .post(format!(
                "{}/internal/native/idle-policy",
                binding.endpoint.trim_end_matches('/')
            ))
            .bearer_auth(&binding.secret)
            .json(&NativeIdlePolicy {
                account_id: self.account_id,
                environment_id: binding.environment_id.clone(),
                generation: binding.generation,
                idle_timeout_secs: seconds,
            })
            .timeout(Duration::from_secs(5))
            .send()
            .await
            .map_err(|_| AppError::ServiceUnavailable("空闲策略同步通道不可用".into()))?;
        if response.status() == StatusCode::NOT_FOUND {
            return Ok(false);
        }
        let value: Value = response
            .error_for_status()
            .map_err(|_| AppError::ServiceUnavailable("空闲策略同步失败".into()))?
            .json()
            .await
            .map_err(|_| AppError::ServiceUnavailable("空闲策略回执无效".into()))?;
        if value["ok"] != true || value["idle_timeout_secs"] != seconds {
            return Err(AppError::ServiceUnavailable("空闲策略回执不符".into()));
        }
        Ok(true)
    }

    /// 核对两次只读解析是否仍指向同一受信任 sender。
    /// @param other 当前重新读取的传输绑定。
    /// @return 账号、代次、服务与鉴权配置完全一致时为 true。
    pub(crate) fn same_binding(&self, other: &Self) -> bool {
        match (&self.route, &other.route) {
            (PreparedRoute::V3 { binding: left, .. }, PreparedRoute::V3 { binding: right, .. }) => {
                self.account_id == other.account_id
                    && left.account_id == right.account_id
                    && left.environment_id == right.environment_id
                    && left.generation == right.generation
                    && left.endpoint == right.endpoint
                    && left.secret == right.secret
                    && left.release_id == right.release_id
            }
            _ => false,
        }
    }

    /// 只读取已绑定 sender 的当前身份就绪状态。
    /// @param identity 当前权威账号身份，绑定由此 transport 冻结。
    /// @return 新鲜安全状态；不支持或检查失败时明确报错。
    pub(crate) async fn native_readiness(
        &self,
        mut identity: NativePreparation,
    ) -> Result<NativeReadinessStatus, AppError> {
        identity.source_version.require_executable()?;
        let PreparedRoute::V3 { client, binding } = &self.route else {
            return Err(AppError::ServiceUnavailable(
                "原生检查需要 V3 sender".into(),
            ));
        };
        identity.account_id = self.account_id;
        identity.environment_id = binding.environment_id.clone();
        identity.generation = binding.generation;
        let status: NativeReadinessStatus = client
            .post(format!(
                "{}/internal/native/readiness",
                binding.endpoint.trim_end_matches('/')
            ))
            .bearer_auth(&binding.secret)
            .json(&identity)
            .timeout(Duration::from_secs(5))
            .send()
            .await
            .map_err(|_| AppError::ServiceUnavailable("原生检查通道不可用".into()))?
            .error_for_status()
            .map_err(|_| AppError::ServiceUnavailable("原生检查失败或能力不支持".into()))?
            .json()
            .await
            .map_err(|_| AppError::ServiceUnavailable("原生检查回执无效".into()))?;
        if status.source_version != identity.source_version
            || status.account_id != self.account_id
            || status.environment_id != binding.environment_id
            || status.generation != binding.generation
            || !matches!(
                status.state.as_str(),
                "ready" | "busy" | "preparing" | "unprepared" | "failed"
            )
            || (status.state == "ready" && (status.pid.is_none() || status.idle_workers == 0))
        {
            return Err(AppError::ServiceUnavailable("原生检查回执归属不符".into()));
        }
        Ok(status)
    }

    /// 使用已绑定环境准备一个原生进程，不提交模型作业。
    /// @param preparation 网关冻结的账号身份与准备标识。
    /// @return 真实握手后的准备状态。
    pub(crate) async fn prepare_native(
        &self,
        mut preparation: NativePreparation,
    ) -> Result<NativePreparationStatus, AppError> {
        preparation.source_version.require_executable()?;
        let PreparedRoute::V3 { client, binding } = &self.route else {
            return Err(AppError::ServiceUnavailable(
                "原生准备需要 V3 sender".into(),
            ));
        };
        preparation.account_id = self.account_id;
        preparation.environment_id = binding.environment_id.clone();
        preparation.generation = binding.generation;
        let request = client
            .post(format!(
                "{}/internal/native/prepare",
                binding.endpoint.trim_end_matches('/')
            ))
            .bearer_auth(&binding.secret)
            .json(&preparation);
        let response = request
            .timeout(Duration::from_secs(110))
            .send()
            .await
            .map_err(|_| AppError::ServiceUnavailable("原生准备通道不可用".into()))?
            .error_for_status()
            .map_err(|_| AppError::ServiceUnavailable("原生准备失败".into()))?;
        let status: NativePreparationStatus = response
            .json()
            .await
            .map_err(|_| AppError::ServiceUnavailable("原生准备回执无效".into()))?;
        if status.account_id != self.account_id
            || status.environment_id != binding.environment_id
            || status.generation != binding.generation
            || status.preparation_id != preparation.preparation_id
            || status.version != preparation.source_version.as_str()
            || status.raw_input_protocol != 1
            || !matches!(status.state.as_str(), "ready" | "busy")
            || (status.state == "ready" && (status.pid.is_none() || status.idle_workers == 0))
        {
            return Err(AppError::ServiceUnavailable("原生准备回执归属不符".into()));
        }
        Ok(status)
    }

    /// 取消当前绑定中指定的准备，保留在途业务。
    /// @param preparation_id 本次准备 UUID。
    /// @return 已提交取消控制或明确通道错误。
    pub(crate) async fn cancel_native_preparation(
        &self,
        preparation_id: &str,
    ) -> Result<(), AppError> {
        let PreparedRoute::V3 { client, binding } = &self.route else {
            return Ok(());
        };
        client
            .post(format!(
                "{}/internal/native/prepare/cancel",
                binding.endpoint.trim_end_matches('/')
            ))
            .bearer_auth(&binding.secret)
            .json(&NativePreparationControl {
                source_version: Default::default(),
                account_id: self.account_id,
                environment_id: binding.environment_id.clone(),
                generation: binding.generation,
                preparation_id: preparation_id.into(),
            })
            .timeout(Duration::from_secs(5))
            .send()
            .await
            .map_err(|_| AppError::ServiceUnavailable("原生准备取消失败".into()))?
            .error_for_status()
            .map_err(|_| AppError::ServiceUnavailable("原生准备取消被拒绝".into()))?;
        Ok(())
    }

    /// 在发送准入之前校验账号原生能力，准备失败不记录模型提交。
    /// @return 账号 sender 支持的私有提示词字段，或明确准备错误。
    pub(super) async fn native_ready(&self) -> Result<NativePromptCapabilities, AppError> {
        let PreparedRoute::V3 { client, binding } = &self.route else {
            return Err(AppError::ServiceUnavailable(
                "原生方式需要 V3 账号 sender".into(),
            ));
        };
        let capability = client
            .get(format!(
                "{}/internal/native/status",
                binding.endpoint.trim_end_matches('/')
            ))
            .bearer_auth(&binding.secret)
            .send()
            .await
            .map_err(|_| AppError::ServiceUnavailable("原生 sender 能力不可用".into()))?;
        if !capability.status().is_success() {
            return Err(AppError::ServiceUnavailable("原生 sender 准备失败".into()));
        }
        let capability: serde_json::Value = capability
            .json()
            .await
            .map_err(|_| AppError::ServiceUnavailable("原生 sender 能力无效".into()))?;
        if capability["raw_input_protocol"] != 1
            || capability["environment_id"] != binding.environment_id
            || capability["generation"] != binding.generation
        {
            return Err(AppError::ServiceUnavailable(
                "原生 sender 能力或代次不匹配".into(),
            ));
        }
        let version = NativeSourceVersion::Cc293.as_str();
        let available = match capability.get("versions") {
            Some(versions) => versions[version]["available"] == true,
            // 旧的单版 sender 可以省略版本。显式声明的内核仍须匹配。
            None => capability
                .get("version")
                .is_none_or(|declared| declared == version),
        };
        if !available {
            return Err(AppError::ServiceUnavailable(
                "原生运行时 2.1.293 尚未就绪".into(),
            ));
        }
        if capability["sender_body_zstd_protocol"] == 1 {
            self.sender_body_zstd.store(true, Ordering::Relaxed);
        }
        // 原始输入协议版本不代表旧进程能解析新增信封字段。
        Ok(NativePromptCapabilities {
            ignore_system_prompt: capability["versions"][version]["ignore_system_prompt_protocol"] == 1,
            subagent_prompt: capability["versions"][version]["subagent_prompt_protocol"] == 1,
        })
    }

    /// 向具备原始输入能力的 V3 sender 提交一次请求。
    /// @param submission 已冻结的调用方信封与当前账号授权。
    /// @param ttfb_timeout 包括能力检查及首次响应的预算。
    /// @return 上游响应；缺能力或提交失败时返回明确错误。
    pub async fn submit_native(
        self,
        mut submission: NativeSubmission,
        ttfb_timeout: Duration,
    ) -> Result<reqwest::Response, AppError> {
        if self.v2_selected {
            return Err(AppError::BadRequest("V2 模型请求须经账号 CLI 直发".into()));
        }
        submission.source_version.require_executable()?;
        let PreparedRoute::V3 { client, binding } = self.route else {
            return Err(AppError::ServiceUnavailable(
                "原生方式需要 V3 账号 sender".into(),
            ));
        };
        let operation = async {
            submission.request.account_id = self.account_id;
            submission.request.environment_id = binding.environment_id;
            submission.request.generation = binding.generation;
            submission.request.deadline_unix_ms =
                now_ms() + ttfb_timeout.as_millis().min(REQUEST_BUDGET_MS as u128) as u64;
            let request = apply_remote_json_body(
                client
                    .post(format!(
                        "{}/internal/native/messages",
                        binding.endpoint.trim_end_matches('/')
                    ))
                    .bearer_auth(binding.secret),
                &binding.endpoint,
                self.sender_body_zstd.load(Ordering::Relaxed),
                &submission,
            )
            .await?;
            let response = request
                .send()
                .await
                .map_err(|_| AppError::BadGateway("原生请求提交状态未知".into()))?;
            if let Some(error) = response.headers().get(ERROR_HEADER) {
                return Err(if error == "before-send" {
                    AppError::ServiceUnavailable("原生请求准备失败".into())
                } else {
                    AppError::BadGateway("原生请求提交状态未知".into())
                });
            }
            Ok(response)
        };
        timeout(ttfb_timeout, operation)
            .await
            .map_err(|_| AppError::BadGateway("原生请求响应超时，提交状态未知".into()))?
    }

    /// 提交冻结请求；调用者必须已经完成本次准入。
    /// @param prepared 不再改写的协议元信息。
    /// @param body 不再修改的原始传输字节。
    /// @param ttfb_timeout 从本次提交开始的响应头期限。
    /// @return 上游响应或提交未知错误；不会自动重放。
    pub async fn submit(
        self,
        prepared: PreparedRequest,
        body: &[u8],
        ttfb_timeout: Duration,
    ) -> Result<reqwest::Response, AppError> {
        self.submit_inner(prepared, body, ttfb_timeout, None).await
    }

    /// 提交固定后台动作，并为整个后台响应保留有界期限。
    /// @param prepared 原冻结请求。
    /// @param body 原字节。
    /// @param ttfb_timeout 原后台期限。
    /// @param purpose 服务端固定动作。
    /// @return 原响应及明确提交边界。
    pub(crate) async fn submit_background(
        self,
        prepared: PreparedRequest,
        body: &[u8],
        ttfb_timeout: Duration,
        purpose: BackgroundPurpose,
    ) -> Result<reqwest::Response, AppError> {
        purpose.validate(&prepared.method, &prepared.target_url)?;
        self.submit_inner(prepared, body, ttfb_timeout, Some(purpose))
            .await
    }

    async fn submit_inner(
        self,
        mut prepared: PreparedRequest,
        body: &[u8],
        ttfb_timeout: Duration,
        purpose: Option<BackgroundPurpose>,
    ) -> Result<reqwest::Response, AppError> {
        if self.v2_selected {
            // 只有与模型生成独立的动作可以使用通用账号传输。
            let metadata = match purpose {
                Some(purpose) => purpose != BackgroundPurpose::TokenTest,
                None => reqwest::Url::parse(&prepared.target_url).is_ok_and(|url| {
                    direct_claude_metadata_request(&prepared.method, url.path())
                }),
            };
            if !metadata {
                return Err(AppError::BadRequest("V2 模型请求须经账号 CLI 直发".into()));
            }
        }
        let PreparedRoute::V3 { client, binding } = self.route else {
            let PreparedRoute::Direct(proxy_url) = self.route else {
                unreachable!()
            };
            return timeout(
                ttfb_timeout,
                send_direct(&proxy_url, &prepared, body.to_vec()),
            )
            .await
            .map_err(|_| AppError::BadGateway("upstream TTFB timeout".into()))?;
        };
        if prepared.request_id.is_empty() {
            prepared.request_id = Uuid::new_v4().to_string();
        } else if Uuid::parse_str(&prepared.request_id).is_err() {
            return Err(AppError::BadRequest("内部请求标识无效".into()));
        }
        prepared.deadline_unix_ms = now_ms() + ttfb_timeout.as_millis() as u64;
        prepared.account_id = self.account_id;
        prepared.environment_id = binding.environment_id;
        prepared.generation = binding.generation;
        let meta = STANDARD.encode(
            serde_json::to_vec(&prepared)
                .map_err(|_| AppError::Internal("serialize runtime request".into()))?,
        );
        let mut request = client
            .post(format!(
                "{}/internal/send",
                binding.endpoint.trim_end_matches('/')
            ))
            .bearer_auth(binding.secret)
            .header(META_HEADER, meta)
            .body(body.to_vec());
        if let Some(purpose) = purpose {
            request = request
                .header(BACKGROUND_HEADER, purpose.as_str())
                .timeout(ttfb_timeout);
        }
        let response = timeout(ttfb_timeout, request.send())
            .await
            .map_err(|_| AppError::BadGateway("account submission status unknown".into()))?
            .map_err(|err| {
                // 后台通道连内网发送器或编排中继在 TCP 建连阶段即被拒，确保零字节到达远端。
                if purpose.is_some() && err.is_connect() {
                    AppError::ServiceUnavailable("account request rejected before submission".into())
                } else {
                    AppError::BadGateway("account submission status unknown".into())
                }
            })?;
        if let Some(error) = response.headers().get(ERROR_HEADER) {
            return Err(if error == "before-send" {
                AppError::ServiceUnavailable("account request rejected before submission".into())
            } else {
                AppError::BadGateway("account submission status unknown".into())
            });
        }
        Ok(response)
    }
}

/// 兼容发送入口，环境准备与原有 TTFB 分开计时。
/// @param account 已选定账号。
/// @param prepared 冻结的传输元信息。
/// @param body 原始 body 字节。
/// @param ttfb_timeout 提交后的响应头期限。
/// @return 原有传输响应或错误。
pub async fn send(
    account: &Account,
    prepared: PreparedRequest,
    body: &[u8],
    ttfb_timeout: Duration,
) -> Result<reqwest::Response, AppError> {
    prepare(account, Duration::from_secs(120))
        .await?
        .submit(prepared, body, ttfb_timeout)
        .await
}

/// 获取底座已明确配置的账号来源；legacy 继续使用联合发布身份。
/// @return 当前账号镜像的精确来源批次。
fn configured_account_release() -> String {
    if !std::env::var("V3_UPDATE_GATE_DIR")
        .unwrap_or_default()
        .is_empty()
    {
        return std::env::var("V3_ACCOUNT_RELEASE").unwrap_or_default();
    }
    std::env::var("V3_RELEASE").unwrap_or_default()
}

#[cfg(unix)]
fn read_account_rollout() -> Option<(String, Value)> {
    let directory = std::env::var("V3_UPDATE_GATE_DIR").ok()?;
    let control = std::env::var("V3_RELEASE").ok()?;
    let valid_build = control
        .strip_prefix("ci-")
        .and_then(|build| build.split_once('-'))
        .is_some_and(|(run, attempt)| {
            [run, attempt].into_iter().all(|part| {
                part.as_bytes()
                    .first()
                    .is_some_and(|byte| (b'1'..=b'9').contains(byte))
                    && part.bytes().all(|byte| byte.is_ascii_digit())
            })
        });
    if directory.is_empty() || !valid_build {
        return None;
    }
    let path = Path::new(&directory).join(format!("account-rollout-{control}.json"));
    let record = crate::service::system_update::read_update_record::<Value>(&path, 8 * 1024 * 1024).ok()?;
    Some((control, record))
}

#[cfg(unix)]
fn authorized_previous_release(binding: &TransportBinding, deployment: &str, release: &str) -> bool {
    read_account_rollout().is_some_and(|(control, record)| {
        rollout_matches(&record, binding, deployment, &control, release)
    })
}

#[cfg(unix)]
fn authorized_previous_remote_release(
    binding: &TransportBinding,
    node_key: &str,
    deployment: &str,
    release: &str,
) -> bool {
    read_account_rollout().is_some_and(|(control, record)| {
        remote_rollout_matches(&record, binding, node_key, deployment, &control, release)
    })
}

/// 由宿主安装和原环境证明限定的账号停止许可。
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SystemInstallScope {
    operation_id: String,
    epoch: String,
    environment_id: String,
    generation: u64,
    node_id: Option<i64>,
}

impl SystemInstallScope {
    /// 按当前发行的宿主记录核对原账号许可。@param account 网关账号。@param owner 租约归属。@return 是否可停止旧环境。
    pub(crate) fn authorized(&self, account: i64, owner: &str) -> bool {
        #[cfg(unix)]
        if let Some((control, record)) = read_account_rollout() {
            let deployment = std::env::var("V3_DEPLOYMENT_ID").unwrap_or_default();
            return record["deployment"] == deployment
                && record["control_release"] == control
                && record["account_release"] == configured_account_release()
                && self.matches(&record, account, owner);
        }
        false
    }

    #[cfg(any(unix, test))]
    fn matches(&self, record: &Value, account: i64, owner: &str) -> bool {
        if record["schema_version"] != 1
            || record["operation_id"] != self.operation_id
            || record["epoch"] != self.epoch
            || !record["tui_install_nodes"].is_object()
            || self.generation == 0
        {
            return false;
        }
        if let Some(node) = self.node_id {
            let entry = &record["tui_install_nodes"][node.to_string()]["environments"][&self.environment_id];
            return entry["gateway_account_id"] == account
                && entry["generation"] == self.generation
                && owner.strip_prefix("node-sync:").and_then(|scope| scope.split_once(':'))
                    .is_some_and(|(job, account)| job.len() == 32
                        && Uuid::parse_str(job).is_ok()
                        && account.parse::<i64>().is_ok_and(|owner| entry["account_id"] == owner));
        }
        let entry = &record["environments"][&self.environment_id];
        entry["gateway_account_id"] == account
            && entry["generation"] == self.generation
            && owner == format!("maintenance:system-update:{}:{}", self.operation_id, self.environment_id)
    }
}

#[cfg(any(unix, test))]
fn rollout_matches(
    record: &Value,
    binding: &TransportBinding,
    deployment: &str,
    control: &str,
    release: &str,
) -> bool {
    let entry = &record["environments"][&binding.environment_id];
    record["schema_version"] == 1
        && record["deployment"] == deployment
        && record["control_release"] == control
        && record["account_release"] == release
        && entry["gateway_account_id"].as_i64() == Some(binding.account_id)
        && entry["generation"].as_u64() == Some(binding.generation)
        && entry["origin"]["release"] == binding.release_id
        && entry["origin"]["environment_id"] == binding.environment_id
        && entry["origin"]["protocol"] == 1
}

#[cfg(any(unix, test))]
fn remote_rollout_matches(
    record: &Value,
    binding: &TransportBinding,
    node_key: &str,
    deployment: &str,
    control: &str,
    release: &str,
) -> bool {
    let entry = &record["remote_nodes"][node_key]["environments"][&binding.environment_id];
    record["schema_version"] == 1
        && record["deployment"] == deployment
        && record["control_release"] == control
        && record["account_release"] == release
        && entry["gateway_account_id"].as_i64() == Some(binding.account_id)
        && entry["generation"].as_u64() == Some(binding.generation)
        && entry["release_id"].as_str() == Some(binding.release_id.as_str())
}

fn remote_node_key_from_endpoint(endpoint: &reqwest::Url) -> Option<&str> {
    let rest = endpoint.path().strip_prefix(NODE_RELAY_PREFIX)?;
    rest.split('/').nth(1)
}

/// 核对远端绑定在给定中继基址与宿主滚动记录下是否允许承接 CC V2 新轮。
/// @param binding 已核验的发送器绑定。@param runtime_url 中央编排中继基址。
/// @param deployment 部署标识。@param control 当前控制发行。@param release 当前目标账号发行。
/// @param record 宿主 `account-rollout-<control>.json` 记录。
/// @return 仅当绑定指向合法远端中继且精确命中 `remote_nodes` 授权项时返回 true；本机与未授权远端返回 false。
#[cfg(any(unix, test))]
fn is_authorized_previous_remote_binding_with(
    binding: &TransportBinding,
    runtime_url: &str,
    deployment: &str,
    control: &str,
    release: &str,
    record: &Value,
) -> bool {
    if deployment.is_empty() || release.is_empty() || runtime_url.is_empty() {
        return false;
    }
    let (Ok(endpoint), Ok(base)) = (
        reqwest::Url::parse(&binding.endpoint),
        reqwest::Url::parse(runtime_url),
    ) else {
        return false;
    };
    let deployment_key = format!("{:x}", Sha256::digest(deployment.as_bytes()));
    remote_endpoint_matches(&endpoint, &base, &binding.environment_id, &deployment_key[..12])
        && remote_node_key_from_endpoint(&endpoint).is_some_and(|node_key| {
            remote_rollout_matches(record, binding, node_key, deployment, control, release)
        })
}

/// 核对远端绑定是否处于宿主 `remote_nodes` 签发的跨版本滚动放行范围。
/// @param binding 已通过 `validate_existing_binding` 核验的发送器绑定。
/// @return 属于已授权远端滚动旧发行时返回 true；本机或未授权远端返回 false。
#[cfg(unix)]
fn is_authorized_previous_remote_binding(binding: &TransportBinding) -> bool {
    let deployment = std::env::var("V3_DEPLOYMENT_ID").unwrap_or_default();
    let runtime_url = std::env::var("V3_RUNTIME_URL").unwrap_or_default();
    let release = configured_account_release();
    read_account_rollout().is_some_and(|(control, record)| {
        is_authorized_previous_remote_binding_with(
            binding,
            &runtime_url,
            &deployment,
            &control,
            &release,
            &record,
        )
    })
}

#[cfg(not(unix))]
fn is_authorized_previous_remote_binding(_binding: &TransportBinding) -> bool {
    false
}

#[cfg(not(unix))]
fn authorized_previous_release(
    _binding: &TransportBinding,
    _deployment: &str,
    _release: &str,
) -> bool {
    false
}

#[cfg(not(unix))]
fn authorized_previous_remote_release(
    _binding: &TransportBinding,
    _node_key: &str,
    _deployment: &str,
    _release: &str,
) -> bool {
    false
}

/// 按调度器的短 DNS 名核对部署归属，防止旧前缀条件拒绝合法账号环境。
fn validate_binding(
    binding: &TransportBinding,
    account_id: i64,
    deployment: &str,
    release: &str,
) -> Result<(), AppError> {
    validate_existing_binding(binding, account_id, deployment, release, None)
}

fn validate_existing_binding(
    binding: &TransportBinding,
    account_id: i64,
    deployment: &str,
    release: &str,
    registered: Option<&str>,
) -> Result<(), AppError> {
    let endpoint = reqwest::Url::parse(&binding.endpoint)
        .map_err(|_| AppError::ServiceUnavailable("invalid sender endpoint".into()))?;
    let deployment_key = format!("{:x}", Sha256::digest(deployment.as_bytes()));
    // 新名称省略 account 段以满足 DNS 标签长度；旧精确名称保留历史部署读取能力。
    let hosts = [
        format!(
            "flower2api-{}-{}",
            &deployment_key[..12],
            binding.environment_id
        ),
        format!(
            "v3-{}-account-{}",
            &deployment_key[..12],
            binding.environment_id
        ),
    ];
    let local_endpoint = hosts
        .iter()
        .any(|host| endpoint.host_str() == Some(host.as_str()))
        && endpoint.scheme() == "http"
        && endpoint.port() == Some(8091)
        && endpoint.path() == "/";
    let remote_endpoint = std::env::var("V3_RUNTIME_URL")
        .ok()
        .and_then(|value| reqwest::Url::parse(&value).ok())
        .is_some_and(|base| {
            remote_endpoint_matches(
                &endpoint,
                &base,
                &binding.environment_id,
                &deployment_key[..12],
            )
        });
    // 旧远端只用于已登记回执。摘要包含同一原账号、代次、发行和节点中继位置。
    let retained_remote = remote_endpoint
        && registered.is_some_and(|key| tui_same_binding(key, &tui_sender_key(binding, false)));
    if deployment.is_empty()
        || release.is_empty()
        || binding.environment_id.len() != 32
        || !binding
            .environment_id
            .bytes()
            .all(|byte| byte.is_ascii_hexdigit())
        || !(local_endpoint || remote_endpoint)
        || binding.account_id != account_id
        || binding.secret.len() < 32
        || !endpoint.username().is_empty()
        || endpoint.password().is_some()
        || endpoint.query().is_some()
        || endpoint.fragment().is_some()
        || (binding.release_id != release
            && !(local_endpoint && authorized_previous_release(binding, deployment, release))
            && !(remote_endpoint
                && remote_node_key_from_endpoint(&endpoint).is_some_and(|node_key| {
                    authorized_previous_remote_release(binding, node_key, deployment, release)
                }))
            && !retained_remote)
    {
        return Err(AppError::ServiceUnavailable(
            "runtime binding mismatch".into(),
        ));
    }
    Ok(())
}

fn remote_endpoint_matches(
    endpoint: &reqwest::Url,
    base: &reqwest::Url,
    environment_id: &str,
    deployment_key: &str,
) -> bool {
    if endpoint.origin() != base.origin()
        || !matches!(base.scheme(), "http" | "https")
        || base.path() != "/"
        || !base.username().is_empty()
        || base.password().is_some()
        || base.query().is_some()
        || base.fragment().is_some()
    {
        return false;
    }
    let Some(rest) = endpoint.path().strip_prefix(NODE_RELAY_PREFIX) else {
        return false;
    };
    let parts: Vec<_> = rest.split('/').collect();
    parts.len() == 4
        && parts[0] == deployment_key
        && parts[1].len() == 32
        && parts[1].bytes().all(|value| value.is_ascii_hexdigit())
        && parts[2] == environment_id
        && parts[3]
            .parse::<u64>()
            .is_ok_and(|revision| revision > 0 && revision.to_string() == parts[3])
}

fn binding_client(
    client: Client,
    binding: &TransportBinding,
    secret: &str,
) -> Result<Client, AppError> {
    let endpoint = reqwest::Url::parse(&binding.endpoint)
        .map_err(|_| AppError::ServiceUnavailable("invalid sender endpoint".into()))?;
    if !endpoint.path().starts_with(NODE_RELAY_PREFIX) {
        return Ok(client);
    }
    // 中央认证只发送给已核对 origin 的内部转接；账号 bearer 继续由 sender 独立核验。
    let mut headers = HeaderMap::new();
    let mut value = HeaderValue::from_str(secret).map_err(|_| {
        AppError::ServiceUnavailable("node relay authentication unavailable".into())
    })?;
    value.set_sensitive(true);
    headers.insert("x-v3-relay-token", value);
    Client::builder()
        .no_proxy()
        .redirect(Policy::none())
        .no_gzip()
        .no_brotli()
        .no_deflate()
        .default_headers(headers)
        .connect_timeout(Duration::from_secs(10))
        .build()
        .map_err(|_| AppError::ServiceUnavailable("node relay unavailable".into()))
}

#[cfg(test)]
mod tests {
    use super::*;

    use std::str;

    use crate::service::agy_contract::AGY_SOURCE_SHA256;
    use crate::tlsfp::{parse_test_clienthello, test_request_client};
    use rustls_pki_types::CertificateDer;
    use serde_json::{Value, json};
    use std::env::temp_dir;
    use std::io::{BufRead, BufReader};
    use std::net::{Ipv4Addr, SocketAddr};
    use std::path::PathBuf;
    use std::process::{Child, Command, Stdio};
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    /// 后台只共享同一绑定修订且仍在等待的查询。完成和取消后必须重新查询。@return 无。
    /// V2 流式长预算需要已选 V2、公开 SSE 及镜像和内核共同声明能力。@return 无。
    #[test]
    fn agy_tui_stream_budget_requires_v2_streaming_and_declared_capability() {
        let transport = |agy_tui, agy_tui_stream, long_agy_generation| PreparedTransport {
            v2_selected: false,
            tool_continuation_mode: AgyToolContinuationMode::Claim,
            long_agy_generation,
            agy_tui_stream,
            agy_tui,
            agy_progress_prompt: false,
            agy_subagent_prompt: false,
            agy_auto_compact_override: None,
            agy_credential_relay: false,
            agy_pdf_render: false,
            sender_body_zstd: AtomicBool::new(false),
            tui_predecessors: Vec::new(),
            tui_oauth_profile: None,
            account_id: 7,
            route: PreparedRoute::Direct(String::new()),
        };
        assert_eq!(
            transport(true, true, true).agy_generation_budget(true),
            Duration::from_secs(AGY_TUI_STREAM_SECONDS)
        );
        // 非流式请求、旧镜像或旧内核未声明能力时沿 240 秒预算。
        let legacy = Duration::from_secs(AGY_REQUEST_SECONDS as u64);
        assert_eq!(
            transport(true, true, true).agy_generation_budget(false),
            legacy
        );
        assert_eq!(
            transport(true, false, true).agy_generation_budget(true),
            legacy
        );
        assert_eq!(
            transport(false, true, true).agy_generation_budget(true),
            legacy
        );
        assert_eq!(
            transport(true, false, false).agy_generation_budget(true),
            Duration::from_millis(REQUEST_BUDGET_MS)
        );
    }

    #[tokio::test]
    async fn tui_receipt_lookups_join_only_current_pending_scope() {
        let lookups = TuiReceiptLookups::default();
        let scope = (1, 2, "original-binding".to_owned());
        let start = || async { Err(TuiV2Unavailable::NotRunning) }.boxed();
        let first = lookups.begin(scope.clone(), start);
        let joined = lookups.begin(scope.clone(), || panic!("同范围应复用正在等待的查询"));
        let other_account = lookups.begin((2, scope.1, scope.2.clone()), start);
        let other_revision = lookups.begin((scope.0, 3, scope.2.clone()), start);
        let other_binding = lookups.begin((scope.0, scope.1, "previous-binding".into()), start);
        assert!(matches!(first.await, Err(TuiV2Unavailable::NotRunning)));
        assert!(joined.peek().is_some());
        assert!(other_account.peek().is_none());
        assert!(other_revision.peek().is_none());
        assert!(other_binding.peek().is_none());
        let fresh = lookups.begin(scope.clone(), || {
            async { Err(TuiV2Unavailable::BindingUnverified) }.boxed()
        });
        drop(fresh);
        let after_cancel = lookups.begin(scope, start);
        assert!(matches!(
            after_cancel.await,
            Err(TuiV2Unavailable::NotRunning)
        ));
    }

    /// 本机与 SSH 租约只接受宿主在本次安装冻结的账号和环境代次。@return 无。
    #[test]
    fn system_install_scope_requires_the_original_account_and_generation() {
        let scope = SystemInstallScope {
            operation_id: Uuid::new_v4().to_string(),
            epoch: Uuid::new_v4().to_string(),
            environment_id: "e".repeat(32),
            generation: 3,
            node_id: Some(9),
        };
        let entry = json!({"gateway_account_id":7,"account_id":8,"generation":3});
        let record = json!({"schema_version":1,"operation_id":scope.operation_id,"epoch":scope.epoch,
            "environments":{(scope.environment_id.clone()):entry},
            "tui_install_nodes":{"9":{"environments":{(scope.environment_id.clone()):entry}}}});
        let job = Uuid::new_v4().simple().to_string();
        assert!(scope.matches(&record, 7, &format!("node-sync:{job}:8")));
        assert!(!scope.matches(&record, 9, &format!("node-sync:{job}:8")));
        assert!(!scope.matches(&record, 7, &format!("node-sync:{job}:9")));
        let local = SystemInstallScope { node_id: None, ..scope };
        let owner = format!("maintenance:system-update:{}:{}", local.operation_id, local.environment_id);
        assert!(local.matches(&record, 7, &owner));
        assert!(!local.matches(&record, 7, &format!("node-sync:{job}:8")));
        assert!(!SystemInstallScope { generation: 4, ..local }.matches(&record, 7, &owner));
    }

    /// 业务期限只接受单值毫秒，过期拒绝，最长沿现有请求预算。@return 无。
    #[cfg(target_os = "linux")]
    #[test]
    fn tui_business_status_checks_private_deadline() {
        let mut headers = HeaderMap::new();
        assert_eq!(tui_source_deadline(&headers).unwrap(), None);
        for value in ["invalid", "+42", "0"] {
            headers.insert(
                TUI_READINESS_DEADLINE_HEADER,
                HeaderValue::from_static(value),
            );
            assert!(matches!(
                tui_source_deadline(&headers),
                Err(AppError::BadRequest(_))
            ));
        }
        headers.insert(TUI_READINESS_DEADLINE_HEADER, HeaderValue::from_static("1"));
        assert!(matches!(
            tui_source_deadline(&headers),
            Err(AppError::AdmissionLimited { retry_after: 1 })
        ));
        headers.insert(
            TUI_READINESS_DEADLINE_HEADER,
            HeaderValue::from_str(&(now_ms() + REQUEST_BUDGET_MS + 1_000).to_string()).unwrap(),
        );
        let before = Instant::now();
        let deadline = tui_source_deadline(&headers).unwrap().unwrap();
        let limit = Duration::from_millis(REQUEST_BUDGET_MS);
        assert!(deadline >= before + limit && deadline <= Instant::now() + limit);
        headers.append(TUI_READINESS_DEADLINE_HEADER, HeaderValue::from_static("1"));
        assert!(matches!(
            tui_source_deadline(&headers),
            Err(AppError::BadRequest(_))
        ));
    }

    #[test]
    fn direct_claude_metadata_guard_only_allows_non_generation_requests() {
        for (method, path) in [
            ("POST", "/v1/messages/count_tokens"),
            ("GET", "/v1/models"),
            ("GET", "/v1/models/claude-sonnet-4-6"),
            ("GET", "/api/claude_code/organizations/metrics_enabled"),
        ] {
            assert!(direct_claude_metadata_request(method, path), "{method} {path}");
        }
        for (method, path) in [
            ("POST", "/v1/messages"),
            ("POST", "/v1/messages/"),
            ("POST", "/v1/messages/batches"),
            ("GET", "/v1/messages/batches/batch_123"),
            ("POST", "/v1/complete"),
            ("POST", "/v1/models/claude-sonnet-4-6"),
            ("GET", "/v1/models/claude%2fmessages"),
        ] {
            assert!(!direct_claude_metadata_request(method, path), "{method} {path}");
        }
    }

    #[test]
    fn tui_transition_requires_exact_trusted_predecessor() {
        let binding =
            |account_id, environment_id: &str, generation, release: &str, endpoint: &str| {
                TransportBinding {
                    account_id,
                    environment_id: environment_id.into(),
                    generation,
                    release_id: release.into(),
                    endpoint: endpoint.into(),
                    secret: String::new(),
                }
            };
        let environment = "a".repeat(32);
        let local = "http://flower2api-local:8091";
        let remote = "http://orchestrator:8000/cluster-transports/v2/synthetic";
        let old = binding(17, &environment, 1, "old-release", local);
        let old_key = tui_sender_key(&old, false);
        for (release, endpoint) in [
            ("new-release", local),
            ("old-release", remote),
            ("old-release", local),
        ] {
            let current = binding(17, &environment, 8, release, endpoint);
            let proof = |account_id, environment_id: &str, generation| TuiBindingProof {
                system_install: false,
                account_id,
                environment_id: environment_id.into(),
                generation,
                release_id: old.release_id.clone(),
                endpoint: old.endpoint.clone(),
            };
            let mut state = TuiBindingStatus {
                install_predecessors: Vec::new(),
                key: tui_sender_key(&current, false),
                current_release: true,
                idle: true,
                receipt_parked: false,
                system_prompt_policy: false,
                subagent_prompt: false,
                direct_https: false,
                cli_version: None,
                predecessors: tui_predecessor_keys(
                    &current,
                    vec![
                        proof(18, &environment, 1),
                        proof(17, &"b".repeat(32), 1),
                        proof(17, &environment, 8),
                    ],
                ),
            };
            assert!(state.predecessors.is_empty());
            assert_eq!(
                state.can_advance(&old_key),
                release == "old-release" && endpoint == local
            );
            let mut history = (3..8)
                .map(|generation| TuiBindingProof {
                    system_install: false,
                    release_id: format!("intermediate-{generation}"),
                    ..proof(17, &environment, generation)
                })
                .collect::<Vec<_>>();
            history.push(proof(17, &environment, 2));
            state.predecessors = tui_predecessor_keys(&current, history);
            assert!(state.can_advance(&old_key));
            let unrelated = binding(17, &environment, 1, "other-release", local);
            assert!(!state.can_advance(&tui_sender_key(&unrelated, false)));
        }
    }

    /// 已鉴权状态还须核对代次与发行，心跳及候选就绪不可充当正式诊断。@return 无。
    #[test]
    fn tui_v2_status_confirms_binding_without_inventing_readiness() {
        let config: SenderConfig = serde_json::from_value(json!({
            "binding": {"account_id": 17, "environment_id": "c".repeat(32), "generation": 2,
                "endpoint": "http://localhost:8091", "secret": "synthetic-transport-secret".repeat(2),
                "release_id": "local-test"},
            "proxy_url": "", "allowed_origin": "https://api.anthropic.com"
        }))
        .unwrap();
        let binding = &config.binding;
        let mut status = json!({"active": 0, "environment_id": binding.environment_id,
            "generation": binding.generation});
        assert_eq!(
            tui_status_snapshot(binding, &status, false),
            Err(TuiV2Unavailable::ReadinessUnverified)
        );
        status["tui_v2"] = tui_v2_sender_status(&config);
        assert_eq!(
            tui_status_snapshot(binding, &status, false),
            Err(TuiV2Unavailable::MessagesToolAndUsageEventsUnavailable)
        );
        status["tui_v2"]["release_id"] = json!("wrong-release");
        assert_eq!(
            tui_status_snapshot(binding, &status, false),
            Err(TuiV2Unavailable::BindingUnverified)
        );
        status["tui_v2"] = json!({"protocol": 1, "ready": true, "idle": true});
        assert_eq!(
            tui_status_snapshot(binding, &status, false),
            Err(TuiV2Unavailable::BindingUnverified)
        );
        status["tui_v2"]["account_id"] = json!(binding.account_id);
        status["tui_v2"]["release_id"] = json!(binding.release_id);
        assert_eq!(
            tui_status_snapshot(binding, &status, false),
            Err(TuiV2Unavailable::ReadinessUnverified)
        );
        status["tui_v2"]["event_source"] = json!("local_unix");
        assert_eq!(tui_status_snapshot(binding, &status, false), Ok(true));
        let tui = &mut status["tui_v2"];
        assert_eq!(tui_status_cli_version(tui), None);
        tui["cli_version"] = json!("v1.47.0");
        assert_eq!(tui_status_cli_version(tui), None);
        tui["cli_version"] = json!("2.1.321");
        assert_eq!(tui_status_cli_version(tui).as_deref(), Some("2.1.321"));
        status["active"] = json!(1);
        assert_eq!(tui_status_snapshot(binding, &status, false), Ok(false));
        status["generation"] = json!(binding.generation + 1);
        assert_eq!(
            tui_status_snapshot(binding, &status, false),
            Err(TuiV2Unavailable::BindingUnverified)
        );
    }

    /// 无 billing 时只认可支持的 CLI 版本、首段官方身份和合法 JSON 元数据。@return 无。
    #[test]
    fn tui_native_format_matches_sender_identity_and_metadata() {
        let session = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA";
        let mut user =
            json!({"device_id": "Ab".repeat(32), "session_id": session, "account_uuid": ""});
        let mut body = json!({
            "system": [{"type":"text", "text":CLAUDE_CODE_SYSTEM_PROMPT,
                        "cache_control":{"type":"ephemeral"}}],
            "metadata": {"user_id": user.to_string()}
        });
        let format = Some("claude_code");
        assert!(has_tui_native_format(&body, format));
        assert!(!has_tui_native_format(&body, Some("claude_code_280")));
        assert!(!has_tui_native_format(&body, None));
        user["account_uuid"] = json!(session);
        body["metadata"]["user_id"] = json!(user.to_string());
        assert!(has_tui_native_format(&body, format));
        for system in [
            json!(CLAUDE_CODE_SYSTEM_PROMPT),
            json!({"0":{"type":"text", "text":CLAUDE_CODE_SYSTEM_PROMPT}}),
            json!([{"type":"image", "text":CLAUDE_CODE_SYSTEM_PROMPT}]),
            json!([{"type":"text", "text":format!("{CLAUDE_CODE_SYSTEM_PROMPT} ")}]),
            json!([{"type":"text", "text":"合成前置段"}, {"type":"text", "text":CLAUDE_CODE_SYSTEM_PROMPT}]),
        ] {
            let mut invalid = body.clone();
            invalid["system"] = system;
            assert!(!has_tui_native_format(&invalid, format));
        }
        for (field, value) in [
            ("device_id", json!("a".repeat(63))),
            ("device_id", json!("z".repeat(64))),
            ("device_id", json!(42)),
            ("session_id", json!(session.replace('-', ""))),
            ("session_id", json!("zzzzzzzz-aaaa-aaaa-aaaa-aaaaaaaaaaaa")),
            ("account_uuid", Value::Null),
            ("account_uuid", json!("非 UUID")),
        ] {
            let mut invalid = user.clone();
            invalid[field] = value;
            body["metadata"]["user_id"] = json!(invalid.to_string());
            assert!(!has_tui_native_format(&body, format), "{field}");
        }
        for value in [Value::Null, json!("{"), user] {
            body["metadata"]["user_id"] = value;
            assert!(!has_tui_native_format(&body, format));
        }
        body["system"] = json!([{"type":"text", "text":"x-anthropic-billing-header: cc_version=2.1.293.abc; cc_entrypoint=cli;"}]);
        assert!(has_tui_native_format(&body, None));
    }

    /// 省略指令时只编辑系统位置，并复用旧源识别的原生格式载体。
    #[test]
    fn tui_ignore_uses_legacy_default_without_reencoding_tool_values() {
        let raw = Bytes::from_static(
            br#"{"system":[{"type":"text","text":"ignored"}],"messages":[{"role":"user","content":"user"},{"role":"system","content":"ignored"},{"role":"system","content":[{"type":"text","text":"ignored"}],"output_config":{"effort":"high"},"content":"ignored duplicate"},{"role":"assistant","content":[{"type":"tool_use","id":"toolu_test","input":{"number":12345678901234567890.000012300}}]},{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_test","content":"result"}]}],"tools":[{"name":"test","input_schema":{"example":123456789012345678900000}}]}"#,
        );
        let filtered = omit_tui_system_prompt(&raw, None).unwrap();
        let wire = str::from_utf8(&filtered).unwrap();
        assert!(!wire.contains("ignored"));
        assert!(wire.contains("12345678901234567890.000012300"));
        assert!(wire.contains("123456789012345678900000"));
        let projected: Value = serde_json::from_slice(&filtered).unwrap();
        assert!(projected.get("system").is_none());
        assert_eq!(projected["messages"][0]["content"], "user");
        assert_eq!(projected["messages"][1], json!({
            "role":"system","content":[],"output_config":{"effort":"high"},
        }));
        assert_eq!(projected["messages"][3]["content"][0]["content"], "result");
        for (carrier, format) in [
            ("x-anthropic-billing-header: cc_version=2.1.293.abc; cc_entrypoint=cli;", None),
            (CLAUDE_CODE_SYSTEM_PROMPT, Some("claude_code")),
            (
                "You are a Claude agent, built on Anthropic's Claude Agent SDK.",
                Some("claude_code"),
            ),
        ] {
            let block = json!({"type":"text","text":carrier});
            let raw = Bytes::from(serde_json::to_vec(&json!({
                "messages":[{"role":"user","content":"user"}],
                "system":[block, {"type":"text","text":"ignored"}],
            })).unwrap());
            let filtered = omit_tui_system_prompt(&raw, format).unwrap();
            let projected: Value = serde_json::from_slice(&filtered).unwrap();
            assert_eq!(projected["system"], json!([block]));
        }
    }

    /// 覆盖同一已登记位置换代、节点分配变化、发行变化与历史摘要。
    #[test]
    fn tui_sender_generation_keeps_registered_account_environment_node_and_release() {
        let environment_id = "a".repeat(32);
        let node = "b".repeat(32);
        let endpoint = format!(
            "http://runtime.test/cluster-transports/v2/0123456789ab/{node}/{environment_id}/3"
        );
        let original = TransportBinding {
            account_id: 7,
            environment_id,
            generation: 8,
            endpoint,
            secret: "synthetic-secret".into(),
            release_id: "synthetic-release".into(),
        };
        let mut replacement = original.clone();
        replacement.generation += 1;
        replacement.secret = "rotated-internal-secret".into();
        let registered = tui_sender_key(&original, false);
        let current = tui_sender_key(&replacement, false);
        assert!(tui_same_binding(&registered, &registered));
        assert!(!tui_same_binding(&registered, &current));
        assert!(tui_later_generation(&registered, &current));
        assert!(!tui_later_generation(&registered, &registered));
        assert!(!tui_later_generation(&current, &registered));
        for changed in [
            TransportBinding {
                account_id: 8,
                ..replacement.clone()
            },
            TransportBinding {
                environment_id: "c".repeat(32),
                ..replacement.clone()
            },
            TransportBinding {
                endpoint: replacement
                    .endpoint
                    .replacen("runtime.test", "other-runtime.test", 1),
                ..replacement.clone()
            },
            TransportBinding {
                endpoint: replacement.endpoint.replace(&node, &"d".repeat(32)),
                ..replacement.clone()
            },
            TransportBinding {
                endpoint: format!("{}/4", replacement.endpoint.rsplit_once('/').unwrap().0),
                ..replacement.clone()
            },
            TransportBinding {
                release_id: "different-release".into(),
                ..replacement.clone()
            },
        ] {
            assert!(!tui_later_generation(
                &registered,
                &tui_sender_key(&changed, false)
            ));
        }
        let legacy = tui_binding_key(&original, false);
        let legacy_v2 = format!(
            "v2:{}:{}:{}",
            original.environment_id,
            original.generation,
            legacy.strip_prefix("v1:").unwrap(),
        );
        for stored in [legacy, legacy_v2] {
            assert!(tui_same_binding(&stored, &registered));
            assert!(!tui_same_binding(&stored, &current));
            assert!(!tui_later_generation(&stored, &current));
        }
        let fixture = tui_sender_key(&original, true);
        assert!(tui_same_binding(&fixture, &fixture));
        assert!(!tui_later_generation(&fixture, &current));
    }

    /// 历史凭据覆盖原位置的早期代次。新状态仍要和实际空闲观测吻合。
    #[test]
    fn tui_rollback_requires_original_scope_and_current_observation() {
        let environment = "a".repeat(32);
        let endpoint = format!("http://flower2api-0123456789ab-{environment}:8091");
        let binding = |generation, release: &str| TuiBindingProof {
            system_install: false,
            account_id: 7,
            environment_id: environment.clone(),
            generation,
            endpoint: endpoint.clone(),
            release_id: release.into(),
        };
        let old = binding(168, "older-release").key();
        let current = binding(174, "current-release").key();
        let proof = |stopped, predecessors| TuiRollbackProof {
            scope: binding(174, "current-release"),
            stopped,
            predecessors,
        };
        assert_eq!(
            proof(false, vec![binding(172, "previous-release")]).confirm(7, &old, Some(&current)),
            None
        );
        assert_eq!(
            proof(false, vec![binding(171, "older-release")]).confirm(7, &old, Some(&current)),
            Some(TuiRollbackReadiness::Running)
        );
        assert_eq!(
            proof(true, vec![binding(171, "older-release")]).confirm(7, &old, None),
            Some(TuiRollbackReadiness::Stopped)
        );
        assert_eq!(
            proof(true, vec![]).confirm(7, &current, Some(&current)),
            None
        );
        assert_eq!(proof(false, vec![]).confirm(7, &current, None), None);
        assert_eq!(proof(true, vec![]).confirm(8, &current, None), None);
        let later = binding(175, "current-release").key();
        assert_eq!(
            proof(false, vec![binding(171, "older-release")]).confirm(7, &old, Some(&later)),
            None
        );
        let mut different_assignment = binding(171, "older-release");
        different_assignment.endpoint.push_str("/different");
        assert_eq!(
            proof(true, vec![different_assignment]).confirm(7, &old, None),
            None
        );
    }

    /// 公开 V2 错误保持 sender 原状态和字节，提交超时之后也不调用取消。
    #[tokio::test]
    async fn tui_reservation_sends_once_and_only_cancels_before_submission() {
        use axum::body::to_bytes;
        use futures_util::stream::once;
        use tokio::sync::{Notify, mpsc, oneshot};
        use tokio::time::sleep_until;

        let (observations, mut events) = mpsc::unbounded_channel();
        let app = Router::new().route(
            "/internal/tui-v2/cancel",
            post(move |headers: HeaderMap| {
                let observations = observations.clone();
                async move {
                    observations
                        .send(("cancel", headers["x-v3-tui-reservation"].clone()))
                        .unwrap();
                    StatusCode::NO_CONTENT
                }
            }),
        );
        let (sends, mut sent) = mpsc::unbounded_channel();
        let release_body = Arc::new(Notify::new());
        let sender_barrier = release_body.clone();
        let (late_replies, mut late_reply) = mpsc::unbounded_channel();
        let app = app.route(
            "/internal/tui-v2/send",
            post(move |headers: HeaderMap| {
                let sends = sends.clone();
                let sender_barrier = sender_barrier.clone();
                let late_replies = late_replies.clone();
                async move {
                    assert!(tui_delegates_json(&headers));
                    let reservation = headers["x-v3-tui-reservation"].to_str().unwrap().to_owned();
                    sends.send(reservation.clone()).unwrap();
                    if reservation == "legacy-relay" {
                        return (
                            StatusCode::BAD_REQUEST,
                            [(TUI_SIGNATURE_REPAIR, "pending")],
                            "首个签名拒绝",
                        )
                            .into_response();
                    }
                    if reservation == "delegated" {
                        let body = Body::from_stream(once(async move {
                            sender_barrier.notified().await;
                            Ok::<_, IoError>(Bytes::from_static(br#"{"id":"msg_upstream","type":"message","content":[],"usage":{"cache_read_input_tokens":4210}}"#))
                        }));
                        return ([(CONTENT_TYPE.as_str(), "application/json"), (TUI_GATEWAY_ID_HEADER, TUI_JSON_PROJECTION_V1)], body).into_response();
                    }
                    if reservation == "unknown" {
                        tokio::time::sleep(Duration::from_secs(1)).await;
                    }
                    if reservation.starts_with("late-") {
                        let (release, ready) = oneshot::channel();
                        late_replies.send(release).unwrap();
                        let _ = ready.await;
                        if reservation == "late-model" {
                            return StatusCode::OK.into_response();
                        }
                        let stage = if reservation == "late-provider" {
                            "local_provider_http"
                        } else {
                            TUI_SUBMISSION_LEDGER
                        };
                        let mut response = (
                            StatusCode::TOO_MANY_REQUESTS,
                            [(TUI_ERROR_SOURCE, stage), (RETRY_AFTER.as_str(), "1")],
                        ).into_response();
                        if reservation == "late-duplicate-ledger" {
                            response.headers_mut().append(TUI_ERROR_SOURCE, HeaderValue::from_static(stage));
                        }
                        return response;
                    }
                    if reservation == "delegated429" {
                        return (
                            StatusCode::TOO_MANY_REQUESTS,
                            [(CONTENT_TYPE.as_str(), "application/json"), (TUI_GATEWAY_ID_HEADER, TUI_JSON_PROJECTION_V1),
                             (TUI_ERROR_SOURCE, "local_provider_http"), (RETRY_AFTER.as_str(), "0")],
                            r#"{"type":"error","error":{"type":"rate_limit_error","message":"busy"}}"#,
                        ).into_response();
                    }
                    let status =
                        StatusCode::from_bytes(reservation.as_bytes()).unwrap_or(StatusCode::OK);
                    let mut response =
                        (status, [(CONTENT_TYPE, "application/json")], "原始错误字节")
                            .into_response();
                    response.headers_mut().insert(TUI_ERROR_SOURCE, HeaderValue::from_static("local_provider_http"));
                    response.headers_mut().insert(RETRY_AFTER, HeaderValue::from_static("57"));
                    if reservation == "projected" {
                        response
                            .headers_mut()
                            .insert(TUI_GATEWAY_ID_HEADER, HeaderValue::from_static("gateway"));
                    }
                    response
                }
            }),
        )
        .route(
            "/internal/tui-v2/repair",
            post(async |headers: HeaderMap| {
                assert_eq!(headers["x-v3-tui-reservation"], "legacy-relay");
                assert!(Uuid::parse_str(headers[TUI_REPAIR_ATTEMPT].to_str().unwrap()).is_ok());
                (StatusCode::NOT_FOUND, [(ERROR_HEADER, "before-send")])
            }),
        );
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let endpoint = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let reservation = |id: &str| TuiReservation {
            client: Client::builder()
                .no_proxy()
                .redirect(Policy::none())
                .build()
                .unwrap(),
            binding: TransportBinding {
                account_id: 1,
                environment_id: "synthetic".into(),
                generation: 1,
                endpoint: endpoint.clone(),
                secret: "synthetic-private".into(),
                release_id: "synthetic".into(),
            },
            identity_header: id.into(),
            admission_deadline: Instant::now() + Duration::from_secs(5),
            attempt_id: id.into(),
            agent_header_used: false,
            capture_state: None,
            wire_capture: false,
            capture: None,
            input_policy: false,
            model_header_policy: false,
            session_mapping: false,
            native_session_pool: false,
            pool_binding: None,
            title_session_mapping: false,
            upstream_session: None,
            managed_oauth: false,
            oauth_file: false,
            tui_oauth_profile: None,
            submission_started: false,
            signature_repair: false,
            repair_pending: false,
            continuation: false,
            recovered: false,
        };
        drop(reservation("before-send"));
        let (action, identity) = timeout(Duration::from_secs(2), events.recv())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(
            (action, identity.to_str().unwrap()),
            ("cancel", "before-send")
        );
        let mut legacy_relay = reservation("legacy-relay");
        legacy_relay.signature_repair = true;
        let first = legacy_relay
            .submit_with_account_credentials(Instant::now() + Duration::from_secs(2), None, None)
            .await
            .unwrap();
        assert_eq!(first.status(), StatusCode::BAD_REQUEST);
        assert!(legacy_relay.repair_pending);
        assert_eq!(sent.recv().await.unwrap(), "legacy-relay");
        assert!(
            legacy_relay
                .submit_signature_repair(Uuid::new_v4(), Duration::from_secs(2))
                .await
                .unwrap()
                .is_none()
        );
        drop(legacy_relay);
        let (action, identity) = timeout(Duration::from_secs(2), events.recv())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(
            (action, identity.to_str().unwrap()),
            ("cancel", "legacy-relay")
        );
        assert_eq!(first.text().await.unwrap(), "首个签名拒绝");
        for status in [401, 403, 429] {
            let id = status.to_string();
            let response = reservation(&id)
                .submit(Duration::from_secs(2))
                .await
                .unwrap();
            let public = tui_public_response(response, None).await.unwrap();
            assert_eq!(public.status().as_u16(), status);
            assert_eq!(
                public.headers().get(RETRY_AFTER).map(HeaderValue::as_bytes),
                (status == 429).then_some(b"57".as_slice())
            );
            assert!(!public.headers().contains_key(TUI_ERROR_SOURCE));
            assert_eq!(
                to_bytes(public.into_body(), 1024).await.unwrap(),
                "原始错误字节"
            );
            assert_eq!(sent.recv().await.unwrap(), id);
        }
        let response = reservation("delegated429")
            .submit(Duration::from_secs(2))
            .await
            .unwrap();
        let public = tui_public_response(response, None).await.unwrap();
        assert_eq!(public.status(), StatusCode::TOO_MANY_REQUESTS);
        assert_eq!(public.headers()[RETRY_AFTER], "0");
        assert!(!public.headers().contains_key(TUI_ERROR_SOURCE));
        assert_eq!(sent.recv().await.unwrap(), "delegated429");
        let projected = reservation("projected")
            .submit(Duration::from_secs(2))
            .await
            .unwrap();
        let public = tui_public_response(projected, None).await.unwrap();
        assert!(public.extensions().get::<TuiGatewayIds>().is_some());
        assert!(!public.headers().contains_key(TUI_GATEWAY_ID_HEADER));
        assert_eq!(sent.recv().await.unwrap(), "projected");

        let budget = Duration::from_secs(2);
        let expiry = Instant::now() + budget;
        let delegated = reservation("delegated").submit(budget).await.unwrap();
        assert!(Instant::now() < expiry);
        assert!(tui_delegates_json(delegated.headers()));
        let (public, ()) = tokio::join!(tui_public_response(delegated, None), async {
            sleep_until(expiry + Duration::from_millis(100)).await;
            assert!(Instant::now() > expiry);
            release_body.notify_one();
        });
        let public = public.unwrap();
        assert_eq!(public.status(), StatusCode::OK);
        assert!(public.extensions().get::<TuiGatewayIds>().is_some());
        assert!(!public.headers().contains_key(TUI_GATEWAY_ID_HEADER));
        let body: Value =
            serde_json::from_slice(&to_bytes(public.into_body(), 1024).await.unwrap()).unwrap();
        assert!(
            Uuid::parse_str(body["id"].as_str().unwrap().strip_prefix("msg_").unwrap()).is_ok()
        );
        assert_eq!(body["usage"]["cache_read_input_tokens"], 4210);
        assert_eq!(sent.recv().await.unwrap(), "delegated");
        for (id, shared, continuation, expected_rejection) in [
            ("late-ledger", true, true, true),
            ("late-provider", true, true, false),
            ("late-model", true, true, false),
            ("late-duplicate-ledger", true, true, false),
            ("late-ledger", false, true, false),
            ("late-ledger", true, false, false),
        ] {
            let mut prepared = reservation(id);
            prepared.continuation = continuation;
            let deadline = Instant::now() + Duration::from_millis(150);
            if shared {
                prepared.admission_deadline = deadline;
            }
            let (result, ()) = tokio::join!(
                prepared.submit_with_account_credentials(deadline, None, None),
                async {
                    assert_eq!(sent.recv().await.unwrap(), id);
                    let release = late_reply.recv().await.unwrap();
                    sleep_until(deadline + Duration::from_millis(25)).await;
                    let _ = release.send(());
                }
            );
            if expected_rejection {
                let response = result.unwrap();
                assert_eq!(
                    tui_failure_stage(response.headers(), &[TUI_SUBMISSION_LEDGER]),
                    Some(TUI_SUBMISSION_LEDGER)
                );
                let public = tui_public_response(response, None).await.unwrap();
                assert_eq!(public.status(), StatusCode::TOO_MANY_REQUESTS);
                assert_eq!(public.headers()[RETRY_AFTER], "1");
                assert!(!public.headers().contains_key(TUI_ERROR_SOURCE));
            } else {
                assert!(
                    matches!(result, Err(AppError::BadGateway(_))),
                    "{id} 共用截止={shared} 原工具回执={continuation}"
                );
            }
        }
        let mut unknown = reservation("unknown");
        let deadline = Instant::now() + Duration::from_millis(500);
        unknown.continuation = true;
        unknown.admission_deadline = deadline;
        let failed = unknown
            .submit_with_account_credentials(deadline, None, None)
            .await;
        assert!(matches!(failed, Err(AppError::BadGateway(_))));
        assert_eq!(sent.recv().await.unwrap(), "unknown");
        drop(unknown);
        assert!(
            timeout(Duration::from_millis(100), events.recv())
                .await
                .is_err()
        );
        assert!(sent.try_recv().is_err());
        server.abort();
    }

    /// 真实 sender 路由接受空分块信封，并在记录提交或取消前拒绝附带的数据。
    #[cfg(target_os = "linux")]
    #[tokio::test]
    async fn tui_sender_control_routes_accept_empty_chunked_requests() {
        use futures_util::stream::iter;
        use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
        use tokio::net::TcpStream;

        let config_path = std::env::temp_dir().join(format!("tui-control-{}.json", Uuid::new_v4()));
        let secret = "synthetic-tui-control-sender-secret";
        let config = json!({
            "binding": {
                "account_id": 7, "environment_id": "a".repeat(32), "generation": 5,
                "endpoint": "http://localhost:8091", "secret": secret, "release_id": "synthetic",
            },
            "proxy_url": "", "allowed_origin": "https://api.anthropic.com",
        });
        fs::write(&config_path, config.to_string()).unwrap();
        let app = sender_router(config_path.to_str().unwrap().into());
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let origin = format!("http://{address}");
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let client = Client::builder().no_proxy().http1_only().build().unwrap();

        for (action, message) in [
            ("send", "V2 发送只接收原预留信封"),
            ("cancel", "V2 取消只接收原预留信封"),
        ] {
            let request = || {
                client
                    .post(format!("{origin}/internal/tui-v2/{action}"))
                    .bearer_auth(secret)
                    .timeout(Duration::from_secs(3))
            };
            let empty = request()
                .body(reqwest::Body::wrap_stream(empty::<Result<Bytes, IoError>>()))
                .send()
                .await
                .unwrap();
            assert_eq!(empty.status(), StatusCode::BAD_REQUEST);
            assert!(
                empty
                    .text()
                    .await
                    .unwrap()
                    .contains("V2 预留身份或正文不匹配")
            );
            let nonempty = request()
                .body(reqwest::Body::wrap_stream(iter([Ok::<_, IoError>(
                    Bytes::from_static(b"x"),
                )])))
                .send()
                .await
                .unwrap();
            assert_eq!(nonempty.status(), StatusCode::BAD_REQUEST);
            assert!(nonempty.text().await.unwrap().contains(message));

            // 不发送分块结束符也必须在读取预算内返回，避免半开的控制请求占住 sender。
            let mut stalled = BufReader::new(TcpStream::connect(address).await.unwrap());
            let headers = format!(
                "POST /internal/tui-v2/{action} HTTP/1.1\r\nHost: {address}\r\nAuthorization: Bearer {secret}\r\nTransfer-Encoding: chunked\r\n\r\n"
            );
            stalled
                .get_mut()
                .write_all(headers.as_bytes())
                .await
                .unwrap();
            let mut head = String::new();
            timeout(Duration::from_secs(4), stalled.read_line(&mut head))
                .await
                .unwrap()
                .unwrap();
            assert!(head.starts_with("HTTP/1.1 400"), "{head}");
        }
        server.abort();
        fs::remove_file(config_path).unwrap();
    }

    /// 精确AGY动作通过共享准入，跨平台路径和不同上游继续拒绝。@return 无。
    #[test]
    fn agy_action_uses_platform_specific_target_admission() {
        let mut config: SenderConfig = serde_json::from_value(json!({
            "binding":{"account_id":17,"environment_id":"synthetic-env","generation":2,
                "endpoint":"http://localhost:8091","secret":"synthetic-private-secret","release_id":"synthetic"},
            "proxy_url":"","allowed_origin":"https://cloudcode-pa.googleapis.com",
            "agy":{"protocol_version":1,"source_sha256":AGY_SOURCE_SHA256,
                "module_root":"/synthetic/modules","binary_path":"/synthetic/binary","work_root":"/synthetic/work",
                "max_workers":1,"memory_mib":0}
        })).unwrap();
        let mut prepared: PreparedRequest = serde_json::from_value(json!({
            "account_id":17,"environment_id":"synthetic-env","generation":2,
            "request_id":Uuid::new_v4().to_string(),"deadline_unix_ms":now_ms()+60000,
            "method":"POST","target_url":"https://cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
            "headers":[],"preserve_header_casing":false
        })).unwrap();
        assert!(validate_request(&prepared, &config).is_ok());
        for target in [
            "https://cloudcode-pa.googleapis.com/v1/messages",
            "https://cloudcode-pa.googleapis.com/v1internal:generateContent",
            "https://other.example.test/v1internal:streamGenerateContent",
        ] {
            prepared.target_url = target.into();
            assert!(validate_request(&prepared, &config).is_err());
        }
        prepared.target_url =
            "https://cloudcode-pa.googleapis.com/v1internal:streamGenerateContent".into();
        config.agy = None;
        assert!(validate_request(&prepared, &config).is_err());
    }

    /// 历史root和每版发行选择兼容解码，执行配置收敛为平台内置。@return 无。
    #[test]
    fn legacy_release_selections_are_normalized_before_sender_execution() {
        let path = temp_dir().join(format!("builtin-sender-{}.json", Uuid::new_v4()));
        let reference = json!({"release":"v0.1.0-beta.6","launcher_sha256":"a".repeat(64)});
        let value = json!({"binding":{"account_id":7,"environment_id":"synthetic","generation":3,
            "endpoint":"http://localhost:8091","secret":"synthetic-private-secret","release_id":"synthetic"},
            "proxy_url":"socks5://127.0.0.1:1080","allowed_origin":"https://api.anthropic.com",
            "native":{"binary_path":"/usr/local/bin/ccrb-runtime","work_root":"/native","memory_mib":0,
                "max_workers":6,"release":reference,"kernel_generation":"old-root",
                "runtimes":{"2.1.280":{"binary_path":"/usr/local/bin/ccrb-runtime-280",
                    "release":reference,"kernel_generation":"old-280"}}}});
        fs::write(&path, serde_json::to_vec(&value).unwrap()).unwrap();
        let config = read_config(path.to_str().unwrap()).unwrap();
        let native = config.native.as_ref().unwrap();
        assert!(native.release.is_none());
        assert!(native.kernel_generation.is_none());
        assert!(native.runtimes.is_empty());
        assert_eq!(native.max_workers, 6);
        assert_eq!(native.source_version, NativeSourceVersion::Cc293);
        assert_eq!(native.binary_path, "/usr/local/bin/ccrb-runtime");
        fs::remove_file(path).unwrap();
    }

    /// 固定后台动作的方法、目标、认证及旧分配在发送前被核对。@return 无。
    #[tokio::test]
    async fn background_sender_rejects_wrong_purpose_target_and_binding_before_upstream() {
        let path = temp_dir().join(format!("background-sender-{}.json", Uuid::new_v4()));
        let secret = "synthetic-background-private-service-secret";
        let proxy = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let config: SenderConfig = serde_json::from_value(json!({
            "binding":{"account_id":7,"environment_id":"synthetic","generation":3,
                "endpoint":"http://localhost:8091","secret":secret,"release_id":"synthetic"},
            "proxy_url":format!("http://{}",proxy.local_addr().unwrap()),"allowed_origin":"https://api.anthropic.com"
        })).unwrap();
        fs::write(&path, serde_json::to_vec(&config).unwrap()).unwrap();
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let endpoint = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(
            axum::serve(listener, sender_router(path.to_string_lossy().into_owned())).into_future(),
        );
        let prepared = PreparedRequest {
            account_id: 7,
            environment_id: "synthetic".into(),
            generation: 3,
            request_id: Uuid::new_v4().to_string(),
            deadline_unix_ms: now_ms() + 5000,
            method: "GET".into(),
            target_url: crate::service::runtime_background::USAGE_URL.into(),
            headers: vec![],
            preserve_header_casing: false,
            tls_profile: TlsProfileId::ClaudeCode293,
        };
        for (purpose, token, change) in [
            ("arbitrary-url", secret, ""),
            ("usage", secret, "url"),
            ("usage", secret, "generation"),
            ("oauth-refresh", secret, ""),
            ("usage", "wrong", ""),
        ] {
            let mut request = prepared.clone();
            if change == "url" {
                request.target_url = "https://api.anthropic.com/v1/messages".into();
            }
            if change == "generation" {
                request.generation = 2;
            }
            let meta = STANDARD.encode(serde_json::to_vec(&request).unwrap());
            let response = Client::new()
                .post(format!("{endpoint}/internal/send"))
                .bearer_auth(token)
                .header(META_HEADER, meta)
                .header(BACKGROUND_HEADER, purpose)
                .send()
                .await
                .unwrap();
            assert!(!response.status().is_success());
            assert_eq!(response.headers().get(ERROR_HEADER).unwrap(), "before-send");
        }
        assert!(
            timeout(Duration::from_millis(50), proxy.accept())
                .await
                .is_err()
        );
        server.abort();
        let _ = server.await;
        fs::remove_file(path).unwrap();
    }

    /// 实际HTTP桥收到原后台purpose和绑定，正文及原TLS画像保持同一次冻结。@return 无。
    #[tokio::test]
    async fn background_transport_preserves_original_scope_and_fixed_purpose() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let endpoint = format!("http://{}", listener.local_addr().unwrap());
        let router = Router::new().route(
            "/internal/send",
            post(|headers: HeaderMap, body: Bytes| async move {
                assert_eq!(headers.get(BACKGROUND_HEADER).unwrap(), "usage");
                assert_eq!(
                    headers.get("authorization").unwrap(),
                    "Bearer synthetic-background-secret"
                );
                let decoded = STANDARD.decode(headers.get(META_HEADER).unwrap()).unwrap();
                let request: PreparedRequest = serde_json::from_slice(&decoded).unwrap();
                assert_eq!(request.account_id, 7);
                assert_eq!(request.environment_id, "original-environment");
                assert_eq!(request.generation, 9);
                assert_eq!(request.tls_profile, TlsProfileId::ClaudeCode293);
                assert_eq!(
                    request.target_url,
                    crate::service::runtime_background::USAGE_URL
                );
                assert_eq!(body, Bytes::new());
                Json(json!({"window":"original-usage"}))
            }),
        );
        let server = tokio::spawn(axum::serve(listener, router).into_future());
        let transport = PreparedTransport {
            v2_selected: false,
            tool_continuation_mode: AgyToolContinuationMode::Claim,
            long_agy_generation: false,
            agy_tui_stream: false,
            agy_tui: false,
            agy_progress_prompt: false,
            agy_subagent_prompt: false,
            agy_auto_compact_override: None,
            agy_credential_relay: false,
            agy_pdf_render: false,
            sender_body_zstd: AtomicBool::new(false),
            tui_predecessors: Vec::new(),
            tui_oauth_profile: None,
            account_id: 7,
            route: PreparedRoute::V3 {
                client: Client::new(),
                binding: TransportBinding {
                    account_id: 7,
                    environment_id: "original-environment".into(),
                    generation: 9,
                    endpoint,
                    secret: "synthetic-background-secret".into(),
                    release_id: "synthetic".into(),
                },
            },
        };
        let request = PreparedRequest {
            account_id: 0,
            environment_id: String::new(),
            generation: 0,
            request_id: String::new(),
            deadline_unix_ms: 0,
            method: "GET".into(),
            target_url: crate::service::runtime_background::USAGE_URL.into(),
            headers: vec![],
            preserve_header_casing: false,
            tls_profile: TlsProfileId::ClaudeCode293,
        };
        let response = transport
            .submit_background(
                request,
                &[],
                Duration::from_secs(5),
                BackgroundPurpose::Usage,
            )
            .await
            .unwrap();
        assert_eq!(
            response.json::<Value>().await.unwrap()["window"],
            "original-usage"
        );
        server.abort();
        let _ = server.await;
    }

    /// 真实HTTP策略同步检查鉴权、账号代次、范围及旧sender兼容。@return 无。
    #[tokio::test]
    async fn native_idle_policy_requires_authentication_and_exact_binding() {
        let path = temp_dir().join(format!("native-idle-policy-{}.json", Uuid::new_v4()));
        let secret = "synthetic-idle-policy-private-service-secret";
        let config: SenderConfig = serde_json::from_value(json!({
            "native":{"binary_path":"/unused","work_root":"/unused","memory_mib":0,"max_workers":8},
            "binding":{"account_id":7,"environment_id":"synthetic","generation":1,
                "endpoint":"http://localhost:8091","secret":secret,"release_id":"synthetic"},
            "proxy_url":"","allowed_origin":"https://api.anthropic.com"
        }))
        .unwrap();
        fs::write(&path, serde_json::to_vec(&config).unwrap()).unwrap();
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let endpoint = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(
            axum::serve(listener, sender_router(path.to_string_lossy().into_owned())).into_future(),
        );
        let transport = PreparedTransport {
            v2_selected: false,
            tool_continuation_mode: AgyToolContinuationMode::Claim,
            long_agy_generation: false,
            agy_tui_stream: false,
            agy_tui: false,
            agy_progress_prompt: false,
            agy_subagent_prompt: false,
            agy_auto_compact_override: None,
            agy_credential_relay: false,
            agy_pdf_render: false,
            sender_body_zstd: AtomicBool::new(false),
            tui_predecessors: Vec::new(),
            tui_oauth_profile: None,
            account_id: 7,
            route: PreparedRoute::V3 {
                client: Client::new(),
                binding: TransportBinding {
                    endpoint: endpoint.clone(),
                    ..config.binding.clone()
                },
            },
        };
        assert!(transport.sync_native_idle_timeout(60).await.unwrap());
        assert!(transport.sync_native_idle_timeout(300).await.unwrap());
        for (token, account_id, generation, seconds, expected) in [
            ("wrong", 7, 1, 120, StatusCode::UNAUTHORIZED),
            (secret, 8, 1, 120, StatusCode::SERVICE_UNAVAILABLE),
            (secret, 7, 2, 120, StatusCode::SERVICE_UNAVAILABLE),
            (secret, 7, 1, 0, StatusCode::BAD_REQUEST),
            (secret, 7, 1, 3601, StatusCode::BAD_REQUEST),
        ] {
            let response = Client::new().post(format!("{endpoint}/internal/native/idle-policy"))
                .bearer_auth(token).json(&json!({"account_id":account_id,"environment_id":"synthetic","generation":generation,"idle_timeout_secs":seconds}))
                .send().await.unwrap();
            assert_eq!(response.status(), expected);
        }
        server.abort();
        let _ = server.await;
        fs::remove_file(path).unwrap();
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let endpoint = format!("http://{}", listener.local_addr().unwrap());
        let old = tokio::spawn(async move {
            axum::serve(listener, Router::new()).await.unwrap();
        });
        let transport = PreparedTransport {
            v2_selected: false,
            tool_continuation_mode: AgyToolContinuationMode::Claim,
            long_agy_generation: false,
            agy_tui_stream: false,
            agy_tui: false,
            agy_progress_prompt: false,
            agy_subagent_prompt: false,
            agy_auto_compact_override: None,
            agy_credential_relay: false,
            agy_pdf_render: false,
            sender_body_zstd: AtomicBool::new(false),
            tui_predecessors: Vec::new(),
            tui_oauth_profile: None,
            account_id: 7,
            route: PreparedRoute::V3 {
                client: Client::new(),
                binding: TransportBinding {
                    endpoint,
                    ..config.binding
                },
            },
        };
        assert!(!transport.sync_native_idle_timeout(120).await.unwrap());
        old.abort();
        let _ = old.await;
    }

    /// 老 sender 的单版默认和双版报告均须能定位 293。显式的 280 单版报告不能通过。
    #[tokio::test]
    async fn native_ready_requires_293_in_legacy_or_versioned_capabilities() {
        let app = Router::new().route(
            "/:case/internal/native/status",
            get(
                |axum::extract::Path(case): axum::extract::Path<String>| async move {
                    let mut reply =
                        json!({"raw_input_protocol":1,"environment_id":"synthetic","generation":1});
                    match case.as_str() {
                        "legacy-default" => {}
                        "legacy-293" => reply["version"] = json!("2.1.293"),
                        "legacy-280" => reply["version"] = json!("2.1.280"),
                        "dual" => {
                            reply["versions"] =
                                json!({"2.1.280":{"available":true},"2.1.293":{"available":true}})
                        }
                        "ignore" => {
                            reply["versions"] = json!({"2.1.293":{"available":true,"ignore_system_prompt_protocol":1}})
                        }
                        "future-ignore" => {
                            reply["versions"] = json!({"2.1.293":{"available":true,"ignore_system_prompt_protocol":2}})
                        }
                        "missing-293" => reply["versions"] = json!({"2.1.280":{"available":true}}),
                        _ => unreachable!(),
                    }
                    Json(reply)
                },
            ),
        );
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let origin = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(axum::serve(listener, app).into_future());
        for (case, support) in [
            ("legacy-default", Some(false)),
            ("legacy-293", Some(false)),
            ("legacy-280", None),
            ("dual", Some(false)),
            ("ignore", Some(true)),
            ("future-ignore", Some(false)),
            ("missing-293", None),
        ] {
            let transport = PreparedTransport {
                v2_selected: false,
                tool_continuation_mode: AgyToolContinuationMode::Claim,
                long_agy_generation: false,
                agy_tui_stream: false,
                agy_tui: false,
                agy_progress_prompt: false,
                agy_subagent_prompt: false,
                agy_auto_compact_override: None,
                agy_credential_relay: false,
                agy_pdf_render: false,
                sender_body_zstd: AtomicBool::new(false),
                tui_predecessors: Vec::new(),
                tui_oauth_profile: None,
                account_id: 7,
                route: PreparedRoute::V3 {
                    client: Client::builder().no_proxy().build().unwrap(),
                    binding: TransportBinding {
                        environment_id: "synthetic".into(),
                        generation: 1,
                        account_id: 7,
                        endpoint: format!("{origin}/{case}"),
                        secret: "fixture".into(),
                        release_id: "fixture".into(),
                    },
                },
            };
            assert_eq!(
                transport.native_ready().await.ok().map(|caps| caps.ignore_system_prompt),
                support,
                "{case}"
            );
        }
        server.abort();
    }

    /// 只有绑定声明受管刷新的 V2 生成信封携带当前代次快照，搜索和旧绑定保持原形状。@return 无。
    #[tokio::test]
    async fn agy_submission_carries_the_relay_snapshot_only_when_negotiated() {
        let captured = Arc::new(std::sync::Mutex::new(Vec::<(HeaderMap, Value)>::new()));
        let record = |captured: Arc<std::sync::Mutex<Vec<(HeaderMap, Value)>>>| {
            move |headers: HeaderMap, Json(body): Json<Value>| async move {
                captured.lock().unwrap().push((headers, body));
                StatusCode::OK
            }
        };
        let app = Router::new()
            .route("/internal/agy/generate", post(record(captured.clone())))
            .route("/internal/agy/search", post(record(captured.clone())));
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let origin = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(axum::serve(listener, app).into_future());
        let snapshot = |access: &str, generation: i64| AgyAccessSnapshot {
            account_id: 7,
            credential_generation: generation,
            access_token: access.into(),
            expires_at: now_ms() as i64 + 600_000,
            email: "agy@example.invalid".into(),
        };
        let main_key = "a".repeat(64);
        let shadow_key = "b".repeat(64);
        for (negotiated, operation, session, cwd, expected_relay, expected_cwd) in [
            (false, AgyOperation::Generate, Some(AgySession::Main(&main_key)), Some("/root/project/xhgj-ai-workorders"), false, Some("/root/project/xhgj-ai-workorders")),
            (true, AgyOperation::Search, None, Some("/root/project/xhgj-ai-workorders"), false, None),
            (true, AgyOperation::Generate, Some(AgySession::Shadow(&shadow_key)), Some("/root/project/xhgj-ai-workorders"), true, Some("/root/project/xhgj-ai-workorders")),
        ] {
            let mut transport = PreparedTransport::agy_tui_test_fixture(
                7,
                origin.clone(),
                "synthetic".into(),
                1,
                false,
            );
            transport.agy_credential_relay = negotiated;
            transport
                .send_agy(
                    &Uuid::new_v4().to_string(),
                    3,
                    snapshot("original", 1),
                    "gemini-3-flash",
                    AgyModelId::Number(36),
                    json!({"contents":[]}),
                    AgySystemPromptPolicy::default(),
                    Instant::now() + Duration::from_secs(10),
                    false,
                    false,
                    false,
                    false,
                    operation,
                    session,
                    None,
                    false,
                    false,
                    false,
                    false,
                    false,
                    Some(snapshot("current", 2)),
                    cwd,
                )
                .await
                .unwrap();
            let (headers, body) = captured.lock().unwrap().pop().unwrap();
            assert_eq!(body["credential_snapshot"]["access_token"], "original");
            assert_eq!(
                body.get("credential_relay")
                    .map(|relay| relay["access_token"].clone()),
                expected_relay.then(|| json!("current")),
                "{negotiated} {}",
                operation.path()
            );
            assert_eq!(decode_agy_client_cwd(&headers).as_deref(), expected_cwd);
            // 同步核对接收端对影子会话的剥离逻辑：Shadow 会话即使收到私有头也必须置空。
            let parsed_session = agy_tui_session(&headers).unwrap();
            let effective = (operation == AgyOperation::Generate
                && !matches!(parsed_session, Some(AgySession::Shadow(_))))
                .then(|| decode_agy_client_cwd(&headers))
                .flatten();
            assert_eq!(
                effective.as_deref(),
                (operation == AgyOperation::Generate
                    && !matches!(session, Some(AgySession::Shadow(_))))
                    .then_some("/root/project/xhgj-ai-workorders")
            );
        }
        server.abort();
    }

    /// 鉴权后的每个原生入口拒绝显式 280，历史双版配置只公布 293 能力。
    #[tokio::test]
    async fn native_sender_rejects_retired_version_before_any_execution() {
        let directory = temp_dir().join(format!("retired-worker-{}", Uuid::new_v4()));
        fs::create_dir(&directory).unwrap();
        let path = directory.join("sender.json");
        let work = directory.join("workers");
        let secret = "synthetic-retired-private-service-secret";
        fs::write(&path, json!({
            "binding":{"account_id":7,"environment_id":"synthetic","generation":1,
                "endpoint":"http://localhost:8091","secret":secret,"release_id":"synthetic"},
            "proxy_url":"","allowed_origin":"https://api.anthropic.com",
            "native":{"binary_path":"/missing-293","work_root":work,"memory_mib":0,"max_workers":8,
                "runtimes":{"2.1.280":{"binary_path":"/retired-280"}}}
        }).to_string()).unwrap();
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let origin = format!("http://{}/internal/native", listener.local_addr().unwrap());
        let server = tokio::spawn(
            axum::serve(listener, sender_router(path.to_string_lossy().into_owned())).into_future(),
        );
        let client = Client::builder().no_proxy().build().unwrap();
        let status: Value = client
            .get(format!("{origin}/status"))
            .bearer_auth(secret)
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(
            status["versions"],
            json!({"2.1.293":{"available":false,"version":"2.1.293"}})
        );
        let id = Uuid::new_v4().to_string();
        let deadline = now_ms() + 30_000;
        let control = json!({"source_version":"2.1.280","account_id":7,"environment_id":"synthetic",
            "generation":1,"preparation_id":id});
        let mut prepare = control.clone();
        prepare.as_object_mut().unwrap().extend(
            json!({"deadline_unix_ms":deadline,
            "bearer":"synthetic-bearer","device_id":"a".repeat(64),"email":"test@example.invalid",
            "concurrency":4})
            .as_object()
            .unwrap()
            .clone(),
        );
        let submission = serde_json::to_value(preparation_identity(
            serde_json::from_value(prepare.clone()).unwrap(),
            &read_config(path.to_str().unwrap()).unwrap(),
        ))
        .unwrap();
        for (route, body) in [
            ("prepare", &prepare),
            ("readiness", &prepare),
            ("prepare/cancel", &control),
            ("messages", &submission),
        ] {
            let reply = client
                .post(format!("{origin}/{route}"))
                .bearer_auth(secret)
                .json(body)
                .send()
                .await
                .unwrap();
            assert_eq!(reply.status(), StatusCode::BAD_REQUEST, "{route}");
            if route == "messages" {
                assert_eq!(reply.headers()[ERROR_HEADER], "before-send");
            }
            assert!(reply.text().await.unwrap().contains("2.1.293"), "{route}");
        }
        assert!(!work.exists());
        server.abort();
        fs::remove_dir_all(directory).unwrap();
    }

    /// 旧账号从历史版本表取回 293 路径和原额度，缺少 293 时明确拒绝执行。
    #[test]
    fn legacy_native_installations_admit_only_the_registered_293_runtime() {
        let path = temp_dir().join(format!("legacy-sender-{}.json", Uuid::new_v4()));
        let mut document = json!({
            "native":{"source_version":"2.1.280","binary_path":"/usr/local/bin/ccrb-runtime-280",
                "work_root":"/native","memory_mib":128,"max_workers":8},
            "binding":{"account_id":7,"environment_id":"synthetic","generation":1,
                "endpoint":"http://localhost:8091","secret":"synthetic","release_id":"synthetic"},
            "proxy_url":"","allowed_origin":"https://api.anthropic.com"
        });
        fs::write(&path, document.to_string()).unwrap();
        let retired = read_config(path.to_str().unwrap()).unwrap().native.unwrap();
        assert_eq!(retired.source_version, NativeSourceVersion::Cc280);
        assert!(account_sender::native_runtime::verify_distribution(&retired).is_err());
        document["native"]["runtimes"] = json!({
            "2.1.280":{"binary_path":"/unused-old-worker"},
            "2.1.293":{"binary_path":"/registered-293"}
        });
        fs::write(&path, document.to_string()).unwrap();
        let native = read_config(path.to_str().unwrap()).unwrap().native.unwrap();
        assert_eq!(native.source_version, NativeSourceVersion::Cc293);
        assert_eq!(
            (native.binary_path.as_str(), native.work_root.as_str()),
            ("/registered-293", "/native")
        );
        assert!(native.runtimes.is_empty());
        assert_eq!((native.memory_mib, native.max_workers), (128, 8));
        fs::remove_file(path).unwrap();
    }

    #[tokio::test]
    async fn sender_preserves_tls_profile_legacy_default_and_rejects_unknown_before_submission() {
        let proxy = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let proxy_url = format!("http://{}", proxy.local_addr().unwrap());
        let capture = tokio::spawn(async move {
            let mut records = Vec::new();
            for _ in 0..3 {
                let (mut stream, _) = proxy.accept().await.unwrap();
                let mut connect = Vec::new();
                while !connect.ends_with(b"\r\n\r\n") {
                    assert!(connect.len() < 8192);
                    let mut byte = [0];
                    stream.read_exact(&mut byte).await.unwrap();
                    connect.extend_from_slice(&byte);
                }
                assert!(connect.starts_with(b"CONNECT api.anthropic.com:443 "));
                stream
                    .write_all(b"HTTP/1.1 200 Connection established\r\n\r\n")
                    .await
                    .unwrap();
                let mut header = [0; 5];
                stream.read_exact(&mut header).await.unwrap();
                let size = usize::from(u16::from_be_bytes([header[3], header[4]]));
                assert!(size <= 16384);
                let mut wire = header.to_vec();
                wire.resize(5 + size, 0);
                stream.read_exact(&mut wire[5..]).await.unwrap();
                records.push(wire);
            }
            // 不再接受上游；若未知 ID 错误放行，将表现为提交失败而不是预期的本地400。
            records
        });
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let endpoint = format!("http://{}", listener.local_addr().unwrap());
        let config = SenderConfig {
            agy: None,
            native: None,
            binding: TransportBinding {
                account_id: 7,
                environment_id: "synthetic-tls".into(),
                generation: 1,
                endpoint: endpoint.clone(),
                secret: "synthetic-private-sender-key".repeat(3),
                release_id: "test".into(),
            },
            proxy_url,
            allowed_origin: "https://api.anthropic.com".into(),
            evidence_file: None,
            native_capture_dir: None,
            native_adaptive_prewarm: false,
            quota_identity: String::new(),
        };
        let path = temp_dir().join(format!("sender-tls-{}.json", Uuid::new_v4()));
        fs::write(&path, serde_json::to_vec(&config).unwrap()).unwrap();
        let app = sender_router(path.to_string_lossy().into_owned());
        let sender = tokio::spawn(async move {
            axum::serve(listener, app).await.unwrap();
        });
        let request = PreparedRequest {
            account_id: 7,
            environment_id: config.binding.environment_id.clone(),
            generation: 1,
            request_id: Uuid::new_v4().to_string(),
            deadline_unix_ms: now_ms() + 30_000,
            method: "POST".into(),
            target_url: "https://api.anthropic.com/v1/messages".into(),
            headers: vec![("Content-Type".into(), "application/json".into())],
            preserve_header_casing: true,
            tls_profile: TlsProfileId::default(),
        };
        let client = Client::builder().no_proxy().build().unwrap();
        for profile in [
            Some(TlsProfileId::ClaudeCode293),
            Some(TlsProfileId::TestReordered),
            None,
        ] {
            let mut meta = serde_json::to_value(&request).unwrap();
            match profile {
                Some(profile) => meta["tls_profile"] = serde_json::to_value(profile).unwrap(),
                None => {
                    meta.as_object_mut().unwrap().remove("tls_profile");
                }
            }
            let response = client
                .post(format!("{endpoint}/internal/send"))
                .bearer_auth(&config.binding.secret)
                .header(
                    META_HEADER,
                    STANDARD.encode(serde_json::to_vec(&meta).unwrap()),
                )
                .body("{}")
                .send()
                .await
                .unwrap();
            assert_eq!(response.status().as_u16(), 502);
        }
        let records = timeout(Duration::from_secs(5), capture)
            .await
            .unwrap()
            .unwrap();
        let parsed: Vec<Value> = records
            .iter()
            .map(|wire| parse_test_clienthello(wire))
            .collect();
        assert_eq!(parsed[0]["ja3"]["md5"], "1523504b38f0fae0d881d4b6554aac1b");
        assert_ne!(parsed[0]["ja3"], parsed[1]["ja3"]);
        assert_eq!(parsed[0]["ja3"], parsed[2]["ja3"]);
        let mut meta = serde_json::to_value(&request).unwrap();
        meta["tls_profile"] = json!("unknown-unregistered");
        let response = client
            .post(format!("{endpoint}/internal/send"))
            .bearer_auth(&config.binding.secret)
            .header(
                META_HEADER,
                STANDARD.encode(serde_json::to_vec(&meta).unwrap()),
            )
            .body("{}")
            .send()
            .await
            .unwrap();
        assert_eq!(response.status().as_u16(), 400);
        assert_eq!(response.headers()[ERROR_HEADER], "before-send");
        let status: Value = client
            .get(format!("{endpoint}/internal/status"))
            .bearer_auth(&config.binding.secret)
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(status["active"], 0);
        sender.abort();
        fs::remove_file(path).unwrap();
    }

    #[test]
    fn execution_location_freezes_remote_identity_and_omits_secrets() {
        let environment_id = "e".repeat(32);
        let node_key = "a".repeat(32);
        let binding = TransportBinding {
            account_id: 7,
            environment_id: environment_id.clone(),
            generation: 5,
            endpoint: format!(
                "http://orchestrator:8000/cluster-transports/v2/0123456789ab/{node_key}/{environment_id}/3"
            ),
            secret: "synthetic-private-transport-secret".into(),
            release_id: "synthetic-release".into(),
        };
        let mut transport = PreparedTransport {
            v2_selected: false,
            tool_continuation_mode: AgyToolContinuationMode::Claim,
            long_agy_generation: false,
            agy_tui_stream: false,
            agy_tui: false,
            agy_progress_prompt: false,
            agy_subagent_prompt: false,
            agy_auto_compact_override: None,
            agy_credential_relay: false,
            agy_pdf_render: false,
            sender_body_zstd: AtomicBool::new(false),
            tui_predecessors: Vec::new(),
            tui_oauth_profile: None,
            account_id: 7,
            route: PreparedRoute::V3 {
                client: Client::new(),
                binding,
            },
        };
        let frozen = transport.execution_location().unwrap();
        assert_eq!(
            frozen,
            ExecutionLocation {
                node_key,
                environment_id,
                generation: 5,
                assignment_revision: Some(3)
            }
        );
        let public = serde_json::to_string(&frozen).unwrap();
        assert!(!public.contains("secret"));
        assert!(!public.contains("orchestrator"));
        if let PreparedRoute::V3 { binding, .. } = &mut transport.route {
            binding.endpoint = "http://flower2api-local:8091".into();
            binding.generation = 6;
        }
        let local = transport.execution_location().unwrap();
        assert_eq!(local.node_key, "local");
        assert_eq!(local.assignment_revision, None);
        assert_eq!(frozen.generation, 5);
        assert!(
            PreparedTransport {
                v2_selected: false,
                tool_continuation_mode: AgyToolContinuationMode::Claim,
                long_agy_generation: false,
                agy_tui_stream: false,
                agy_tui: false,
                agy_progress_prompt: false,
                agy_subagent_prompt: false,
                agy_auto_compact_override: None,
                agy_credential_relay: false,
                agy_pdf_render: false,
                sender_body_zstd: AtomicBool::new(false),
                tui_predecessors: Vec::new(),
                tui_oauth_profile: None,
                account_id: 7,
                route: PreparedRoute::Direct(String::new())
            }
            .execution_location()
            .is_none()
        );
    }

    #[test]
    fn node_relay_endpoint_requires_fixed_origin_and_full_identity() {
        let base = reqwest::Url::parse("http://orchestrator:8000").unwrap();
        let environment_id = "e".repeat(32);
        let node_key = "a".repeat(32);
        let deployment_key = "0123456789ab";
        let endpoint = format!(
            "http://orchestrator:8000/cluster-transports/v2/{deployment_key}/{node_key}/{environment_id}/3"
        );
        let matches = |value: &str| {
            remote_endpoint_matches(
                &reqwest::Url::parse(value).unwrap(),
                &base,
                &environment_id,
                deployment_key,
            )
        };
        assert!(matches(&endpoint));
        for invalid in [
            endpoint.replace("orchestrator", "foreign-node"),
            endpoint.replace(":8000", ":8001"),
            endpoint.replace("http:", "https:"),
            endpoint.replace(deployment_key, "other-release"),
            endpoint.replace(&node_key, "short-node"),
            endpoint.replace(&environment_id, &"f".repeat(32)),
            endpoint.replace("/3", "/03"),
            endpoint.replace("/3", "/0"),
            endpoint.replace("/3", "/-1"),
            format!("{endpoint}/internal/send"),
        ] {
            assert!(!matches(&invalid), "accepted {invalid}");
        }
    }

    #[test]
    fn previous_account_source_requires_the_same_environment_and_generation() {
        let mut binding = TransportBinding {
            account_id: 7,
            environment_id: "a".repeat(32),
            generation: 2,
            endpoint: String::new(),
            secret: String::new(),
            release_id: "ci-1-1".into(),
        };
        let record = json!({
            "schema_version": 1, "deployment": "isolated", "control_release": "ci-2-1", "account_release": "ci-2-1",
            "environments": { (&binding.environment_id): { "gateway_account_id": 7, "generation": 2,
                "origin": { "environment_id": &binding.environment_id, "release": "ci-1-1", "protocol": 1 } } }
        });
        let matches = |binding: &TransportBinding| {
            rollout_matches(&record, binding, "isolated", "ci-2-1", "ci-2-1")
        };
        assert!(matches(&binding));
        assert!(!rollout_matches(
            &record, &binding, "isolated", "ci-3-1", "ci-2-1"
        ));
        binding.generation = 3;
        assert!(!matches(&binding));
        binding.generation = 2;
        binding.account_id = 8;
        assert!(!matches(&binding));
        binding.account_id = 7;
        binding.environment_id = "b".repeat(32);
        assert!(!matches(&binding));
    }

    #[test]
    fn gateway_accepts_short_account_dns_and_rejects_foreign_bindings() {
        let deployment = "synthetic-deployment";
        let key = format!("{:x}", Sha256::digest(deployment.as_bytes()));
        let environment_id = "a".repeat(32);
        let binding = TransportBinding {
            account_id: 7,
            environment_id: environment_id.clone(),
            generation: 2,
            endpoint: format!("http://v3-{}-account-{environment_id}:8091", &key[..12]),
            secret: "synthetic-secret-".repeat(4),
            release_id: "test".into(),
        };
        assert!(validate_binding(&binding, 7, deployment, "test").is_ok());
        let renamed = TransportBinding {
            endpoint: format!("http://flower2api-{}-{environment_id}:8091", &key[..12]),
            ..binding.clone()
        };
        assert!(validate_binding(&renamed, 7, deployment, "test").is_ok());
        assert!(validate_binding(&renamed, 8, deployment, "test").is_err());
        assert!(validate_binding(&renamed, 7, "other-deployment", "test").is_err());
        assert!(validate_binding(&binding, 8, deployment, "test").is_err());
        assert!(validate_binding(&binding, 7, "other-deployment", "test").is_err());
        assert!(validate_binding(&binding, 7, deployment, "other-release").is_err());
        assert!(validate_binding(&binding, 7, "", "test").is_err());
        assert!(validate_binding(&binding, 7, deployment, "").is_err());
        for endpoint in [
            format!("http://vibebench-v3-{deployment}-account-{environment_id}:8091"),
            format!(
                "http://flower2api-{}-account-{environment_id}:8091",
                &key[..12]
            ),
            format!("http://flower2api-{}-{}:8091", &key[..12], "b".repeat(32)),
            format!("http://v3-{}-account-{}:8091", &key[..12], "b".repeat(32)),
            binding.endpoint.replace(":8091", ":8092"),
            binding.endpoint.replace("http://", "https://"),
            format!("{}/internal/send", binding.endpoint),
            format!("{}?token=synthetic", binding.endpoint),
            format!("{}#fragment", binding.endpoint),
            binding.endpoint.replace("http://", "http://synthetic@"),
        ] {
            let invalid = TransportBinding {
                endpoint,
                ..binding.clone()
            };
            assert!(validate_binding(&invalid, 7, deployment, "test").is_err());
        }
        let invalid = TransportBinding {
            secret: "short".into(),
            ..binding.clone()
        };
        assert!(validate_binding(&invalid, 7, deployment, "test").is_err());
        let invalid = TransportBinding {
            environment_id: "z".repeat(32),
            ..binding
        };
        assert!(validate_binding(&invalid, 7, deployment, "test").is_err());
    }

    /// 私有临时证书和回环 TLS 服务，退出时收口进程并删除资料。
    struct TlsFixture {
        root: PathBuf,
        child: Child,
        address: SocketAddr,
    }

    impl TlsFixture {
        fn start() -> Self {
            let root = std::env::temp_dir().join(format!("v3-tls-{}", Uuid::new_v4()));
            fs::create_dir(&root).unwrap();
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                fs::set_permissions(&root, fs::Permissions::from_mode(0o700)).unwrap();
            }
            let child = Command::new("python3")
                .arg(Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/tls_http.py"))
                .arg(&root)
                .stdin(Stdio::null())
                .stdout(Stdio::piped())
                .spawn()
                .unwrap();
            let mut fixture = Self {
                root,
                child,
                address: SocketAddr::from((Ipv4Addr::LOCALHOST, 0)),
            };
            let mut line = String::new();
            BufReader::new(fixture.child.stdout.take().unwrap())
                .read_line(&mut line)
                .unwrap();
            let value: serde_json::Value = serde_json::from_str(&line).unwrap();
            fixture
                .address
                .set_port(value["port"].as_u64().unwrap().try_into().unwrap());
            fixture
        }

        fn client(&self, trusted: bool, hostname: &str) -> Client {
            let certificate =
                trusted.then(|| CertificateDer::from(fs::read(self.root.join("ca.der")).unwrap()));
            test_request_client(certificate, hostname, self.address).unwrap()
        }

        fn request(&self, hostname: &str, path: &str) -> PreparedRequest {
            PreparedRequest {
                tls_profile: TlsProfileId::default(),
                account_id: 7,
                environment_id: "synthetic".into(),
                generation: 1,
                request_id: Uuid::new_v4().to_string(),
                deadline_unix_ms: now_ms() + 5000,
                method: "POST".into(),
                target_url: format!("https://{hostname}:{}{path}", self.address.port()),
                headers: vec![
                    ("Authorization".into(), "Bearer synthetic".into()),
                    ("Content-Type".into(), "application/json".into()),
                    ("X-Order-A".into(), "a".into()),
                    ("X-Order-B".into(), "b".into()),
                ],
                preserve_header_casing: true,
            }
        }
    }

    impl Drop for TlsFixture {
        fn drop(&mut self) {
            let _ = self.child.kill();
            let _ = self.child.wait();
            let _ = fs::remove_dir_all(&self.root);
        }
    }

    #[tokio::test]
    async fn local_https_preserves_bytes_and_rejects_untrusted_or_wrong_hostname() {
        let fixture = TlsFixture::start();
        let prepared = fixture.request("api.anthropic.com", "/v1/messages");
        let body = b"{ \"synthetic\" : true }\n".to_vec();
        let response = timeout(
            Duration::from_secs(5),
            send_with_client(
                &fixture.client(true, "api.anthropic.com"),
                &prepared,
                body.clone(),
            ),
        )
        .await
        .unwrap()
        .unwrap();
        assert_eq!(response.status().as_u16(), 429);
        assert_eq!(response.headers()["x-tls-fixture"], "verified");
        assert_eq!(response.bytes().await.unwrap(), body);
        let record = fs::read_to_string(fixture.root.join("requests.jsonl")).unwrap();
        let record: serde_json::Value =
            serde_json::from_str(record.lines().next().unwrap()).unwrap();
        let headers = record["headers"].as_array().unwrap();
        assert!(
            headers
                .iter()
                .position(|key| key == "Authorization")
                .unwrap()
                < headers
                    .iter()
                    .position(|key| key == "Content-Type")
                    .unwrap()
        );
        assert!(
            headers.iter().position(|key| key == "X-Order-A").unwrap()
                < headers.iter().position(|key| key == "X-Order-B").unwrap()
        );
        assert!(
            timeout(
                Duration::from_secs(5),
                send_with_client(
                    &fixture.client(false, "api.anthropic.com"),
                    &prepared,
                    vec![]
                )
            )
            .await
            .unwrap()
            .is_err()
        );
        let wrong = fixture.request("wrong.invalid", "/v1/messages");
        assert!(
            timeout(
                Duration::from_secs(5),
                send_with_client(&fixture.client(true, "wrong.invalid"), &wrong, vec![])
            )
            .await
            .unwrap()
            .is_err()
        );
        assert_eq!(
            fs::read_to_string(fixture.root.join("requests.jsonl"))
                .unwrap()
                .lines()
                .count(),
            1
        );
    }

    #[tokio::test]
    async fn local_https_stream_cancel_closes_connection_without_replay() {
        let fixture = TlsFixture::start();
        let prepared = fixture.request("api.anthropic.com", "/stream");
        let client = fixture.client(true, "api.anthropic.com");
        let mut response = timeout(
            Duration::from_secs(5),
            send_with_client(&client, &prepared, b"{}".to_vec()),
        )
        .await
        .unwrap()
        .unwrap();
        assert_eq!(
            timeout(Duration::from_secs(2), response.chunk())
                .await
                .unwrap()
                .unwrap()
                .unwrap(),
            &b"data: a\n\n"[..]
        );
        drop(response);
        timeout(Duration::from_secs(5), async {
            while !fixture.root.join("stream_closed").exists() {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap();
        assert_eq!(
            fs::read_to_string(fixture.root.join("requests.jsonl"))
                .unwrap()
                .lines()
                .count(),
            1
        );
    }

    #[test]
    fn rejects_wrong_environment_and_arbitrary_target() {
        let binding = TransportBinding {
            account_id: 7,
            environment_id: "env-a".into(),
            generation: 2,
            endpoint: "http://account-a:8091".into(),
            secret: "x".repeat(64),
            release_id: "test".into(),
        };
        let config = SenderConfig {
            agy: None,
            native: None,
            binding,
            proxy_url: String::new(),
            allowed_origin: "https://api.anthropic.com".into(),
            evidence_file: None,
            native_capture_dir: None,
            native_adaptive_prewarm: false,
            quota_identity: String::new(),
        };
        let mut prepared = PreparedRequest {
            tls_profile: TlsProfileId::default(),
            account_id: 7,
            environment_id: "env-a".into(),
            generation: 2,
            request_id: Uuid::new_v4().to_string(),
            deadline_unix_ms: now_ms() + 30_000,
            method: "POST".into(),
            target_url: "https://api.anthropic.com/v1/messages?beta=true".into(),
            headers: vec![],
            preserve_header_casing: true,
        };
        assert!(validate_request(&prepared, &config).is_ok());
        // 真实宿主采集到约1.3秒回拨；相同合法信封在接收时仍应保持有界预算。
        let issued = 1_800_000_000_000;
        prepared.deadline_unix_ms = issued + 120_000;
        assert_eq!(
            validate_request_at(&prepared, &config, issued - 1275).unwrap(),
            Duration::from_secs(120)
        );
        assert_eq!(
            validate_request_at(&prepared, &config, issued - CLOCK_SKEW_MS).unwrap(),
            Duration::from_secs(120)
        );
        assert!(validate_request_at(&prepared, &config, issued - CLOCK_SKEW_MS - 1).is_err());
        assert!(validate_request_at(&prepared, &config, issued + 120_000).is_err());
        assert!(validate_request_at(&prepared, &config, issued + 120_001).is_err());
        assert_eq!(
            validate_request_at(&prepared, &config, issued + 119_000).unwrap(),
            Duration::from_secs(1)
        );
        let agy_budget_ms = AGY_REQUEST_SECONDS as u64 * 1000;
        prepared.deadline_unix_ms = issued + agy_budget_ms;
        assert!(validate_request_at(&prepared, &config, issued).is_err());
        assert_eq!(
            validate_request_budget(&prepared, &config, issued - CLOCK_SKEW_MS, agy_budget_ms)
                .unwrap(),
            Duration::from_secs(240)
        );
        assert!(
            validate_request_budget(
                &prepared,
                &config,
                issued - CLOCK_SKEW_MS - 1,
                agy_budget_ms
            )
            .is_err()
        );
        assert!(
            validate_request_budget(&prepared, &config, issued + agy_budget_ms, agy_budget_ms)
                .is_err()
        );
        prepared.deadline_unix_ms = now_ms() + 30_000;
        prepared.generation = 1;
        assert!(validate_request(&prepared, &config).is_err());
        prepared.generation = 2;
        prepared.target_url = "http://169.254.169.254/api/metadata".into();
        assert!(validate_request(&prepared, &config).is_err());
    }
    /// 冷环境 HTTP 请求同时就绪后，真实提交仍经过同一账号闸门，压缩流字节不改变。
    #[tokio::test]
    async fn cold_environment_ready_cohort_still_submits_smoothly() {
        use crate::service::v3_scheduling::{RequestPhase, V3Scheduler};
        use crate::store::scheduling_store::SchedulingStore;
        use flate2::{Compression, write::GzEncoder};
        use futures_util::future::join_all;
        use sqlx::any::AnyPoolOptions;
        use std::sync::atomic::AtomicUsize;
        use std::time::Instant as StdInstant;
        use tokio::sync::Barrier;

        sqlx::any::install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        sqlx::query(
            "CREATE TABLE accounts(id BIGINT PRIMARY KEY,rpm_limit INTEGER NOT NULL DEFAULT 300)",
        )
        .execute(&pool)
        .await
        .unwrap();
        sqlx::query("INSERT INTO accounts(id) VALUES(7)")
            .execute(&pool)
            .await
            .unwrap();
        SchedulingStore::migrate(&pool).await.unwrap();
        let scheduler = Arc::new(V3Scheduler::new(Arc::new(SchedulingStore::new(
            pool.clone(),
        ))));
        let account:Account=serde_json::from_value(json!({"id":7,"name":"合成账号","email":"runtime@example.invalid","status":"active","device_id":"synthetic","canonical_env":{},"canonical_prompt_env":{},"canonical_process":{},"billing_mode":"strip","concurrency":4,"rpm_limit":300,"created_at":chrono::Utc::now(),"updated_at":chrono::Utc::now()})).unwrap();
        let ip = Ipv4Addr::new(
            127,
            77,
            rand::random::<u8>().max(1),
            rand::random::<u8>().max(1),
        );
        let listener = tokio::net::TcpListener::bind(SocketAddr::from((ip, 8091)))
            .await
            .unwrap();
        let deployment = "synthetic-deployment";
        let release = "synthetic-release";
        let env = "abcdef0123456789abcdef0123456789";
        let hash = format!("{:x}", Sha256::digest(deployment.as_bytes()));
        let host = format!("v3-{}-account-{env}", &hash[..12]);
        let binding = TransportBinding {
            account_id: 7,
            environment_id: env.into(),
            generation: 3,
            endpoint: format!("http://{host}:8091"),
            secret: "s".repeat(32),
            release_id: release.into(),
        };
        let ready = Arc::new(AtomicUsize::new(0));
        let barrier = Arc::new(Barrier::new(5));
        let received = Arc::new(Mutex::new(Vec::<StdInstant>::new()));
        let mut encoder = GzEncoder::new(Vec::new(), Compression::default());
        encoder
            .write_all(b"data: {\"type\":\"message_stop\"}\n\n")
            .unwrap();
        let compressed = encoder.finish().unwrap();
        let app = Router::new()
            .route(
                "/internal/v3/transport/:id",
                get({
                    let binding = binding.clone();
                    let ready = ready.clone();
                    let barrier = barrier.clone();
                    move || {
                        let binding = binding.clone();
                        let ready = ready.clone();
                        let barrier = barrier.clone();
                        async move {
                            ready.fetch_add(1, Ordering::SeqCst);
                            barrier.wait().await;
                            Json(binding)
                        }
                    }
                }),
            )
            .route(
                "/internal/send",
                post({
                    let received = received.clone();
                    let compressed = compressed.clone();
                    move |headers: HeaderMap, body: Bytes| {
                        let received = received.clone();
                        let compressed = compressed.clone();
                        async move {
                            let meta: PreparedRequest = serde_json::from_slice(
                                &STANDARD.decode(headers[META_HEADER].as_bytes()).unwrap(),
                            )
                            .unwrap();
                            assert_eq!(meta.account_id, 7);
                            assert_eq!(meta.generation, 3);
                            assert_eq!(meta.target_url, "https://synthetic.invalid/v1/messages");
                            assert_eq!(body.as_ref(), b"{\"synthetic\":true}");
                            received.lock().unwrap().push(StdInstant::now());
                            (
                                [
                                    ("content-type", "text/event-stream"),
                                    ("content-encoding", "gzip"),
                                ],
                                compressed,
                            )
                                .into_response()
                        }
                    }
                }),
            );
        let server = tokio::spawn(async move {
            axum::serve(listener, app).await.unwrap();
        });
        let client = Client::builder()
            .no_proxy()
            .no_gzip()
            .no_brotli()
            .no_deflate()
            .resolve(&host, SocketAddr::from((ip, 8091)))
            .build()
            .unwrap();
        let base = format!("http://{ip}:8091");
        let mut jobs = Vec::new();
        for _ in 0..4 {
            let scheduler = scheduler.clone();
            let account = account.clone();
            let client = client.clone();
            let base = base.clone();
            jobs.push(tokio::spawn(async move {
                let request = scheduler.begin(1, None);
                request.selected(&account, None);
                request.phase(RequestPhase::Preparing);
                let transport = prepare_from_runtime(
                    &account,
                    client,
                    &base,
                    "synthetic-control",
                    deployment,
                    release,
                    Duration::from_secs(5),
                    false,
                    None,
                )
                .await
                .unwrap();
                let permit = request.admit(&account).await.unwrap();
                let prepared = PreparedRequest {
                    account_id: 7,
                    environment_id: String::new(),
                    generation: 0,
                    request_id: Uuid::new_v4().to_string(),
                    deadline_unix_ms: 0,
                    method: "POST".into(),
                    target_url: "https://synthetic.invalid/v1/messages".into(),
                    headers: vec![("Content-Type".into(), "application/json".into())],
                    preserve_header_casing: true,
                    tls_profile: TlsProfileId::default(),
                };
                permit.submitted();
                transport
                    .submit(prepared, b"{\"synthetic\":true}", Duration::from_secs(5))
                    .await
                    .unwrap()
                    .bytes()
                    .await
                    .unwrap()
            }));
        }
        timeout(Duration::from_secs(5), async {
            while ready.load(Ordering::SeqCst) < 4 {
                tokio::task::yield_now().await;
            }
        })
        .await
        .unwrap();
        assert!(scheduler.snapshot(7).events.is_empty());
        barrier.wait().await;
        for result in join_all(jobs).await {
            assert_eq!(result.unwrap().as_ref(), compressed.as_slice());
        }
        let observed = received.lock().unwrap();
        assert_eq!(observed.len(), 4);
        assert!(observed[3].duration_since(observed[0]) >= Duration::from_millis(400));
        let events = scheduler.snapshot(7).events;
        assert_eq!(events.len(), 4);
        assert!(
            events
                .windows(2)
                .all(|pair| pair[1].submitted_at_ms - pair[0].submitted_at_ms >= 195)
        );
        server.abort();
    }

    /// 源端能力缺失时拒绝生效的策略。关闭策略时向老 sender 交付原文并丢弃客户端冒充的私有头。
    #[tokio::test]
    async fn tui_body_policy_requires_ack_and_ignores_ingress_private_header() {
        use tokio::sync::mpsc;

        let (seen, mut requests) = mpsc::unbounded_channel();
        let app = Router::new().route(
            "/internal/tui-v2/prepare",
            post(move |headers: HeaderMap, body: Bytes| {
                let seen = seen.clone();
                async move {
                    seen.send((headers.get(TUI_BODY_POLICY).cloned(), body))
                        .unwrap();
                    (StatusCode::NO_CONTENT, [("x-v3-tui-handoff-kind", "new")])
                }
            }),
        );
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let endpoint = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let body = Bytes::from_static(br#"{ "model":"m", "messages":[] }"#);
        let mut headers = HeaderMap::new();
        headers.insert(TUI_BODY_POLICY, HeaderValue::from_static("client"));
        let enabled = TuiBodyPolicy::new(
            MessageCacheControlRewrite::Sub2api,
            CacheControlTtlRewrite::OneHour,
            true,
        );
        for body_policy in [TuiBodyPolicy::default(), enabled] {
            let binding = TransportBinding {
                account_id: 3,
                environment_id: "env".into(),
                generation: 1,
                endpoint: endpoint.clone(),
                secret: "fixture".into(),
                release_id: "test".into(),
            };
            let sender = TuiReadySender {
                client: Client::builder().no_proxy().build().unwrap(),
                key: tui_sender_key(&binding, true),
                binding,
                idle: true,
                agent_summary: false,
                system_prompt_policy: false,
                subagent_prompt: false,
                direct_https: false,
                sender_body_zstd: false,
                cli_version: None,
                direct_required: false,
                predecessors: Vec::new(),
                install_predecessors: Vec::new(),
                tui_oauth_profile: None,
            };
            let input = TuiMessagesInput {
                body: &body,
                headers: &headers,
                native_cc: false,
                input_format: None,
                signature_repair: None,
                agent_summary: false,
                permission_classifier: false,
                cli_version: Default::default(),
                pressure_reclaim_secs: 60,
                oauth_file: false,
                system_prompt_policy: TuiSystemPromptPolicy::Append,
                claude_subagent_prompt: AccountPromptPlacement::Off,
                body_policy,
            };
            let result = prepare_tui(
                sender,
                1,
                "test-session",
                input,
                Instant::now() + Duration::from_secs(2),
                false,
                None,
            )
            .await;
            let (option, original) = requests.recv().await.unwrap();
            assert_eq!(original, body);
            if body_policy == enabled {
                assert_eq!(
                    serde_json::from_slice::<TuiBodyPolicy>(option.unwrap().as_bytes()).unwrap(),
                    enabled
                );
                assert!(matches!(result, Err(AppError::ServiceUnavailable(_))));
            } else {
                assert!(option.is_none());
                let old = result.unwrap();
                let base = json!({"model":"m","messages":[{"role":"user","content":"x"}]});
                old.verify_input_policy(&base).unwrap();
                for (field, value) in [
                    ("metadata", json!({"private":123})),
                    ("context_management", json!({})),
                    ("mcp_servers", json!([])),
                    ("top_p", json!(0.9)),
                ] {
                    let mut changed = base.clone();
                    changed[field] = value;
                    assert!(matches!(
                        old.verify_input_policy(&changed),
                        Err(AppError::ServiceUnavailable(_))
                    ));
                }
                let mut extra = base.clone();
                extra["messages"][0]["custom"] = json!(true);
                assert!(old.verify_input_policy(&extra).is_err());
            }
        }
        server.abort();
    }

    /// 严格直发必须从当前一次预留收到直发和文件凭据确认。@return 用例成功时无返回值。
    #[tokio::test]
    async fn tui_direct_policy_requires_same_prepare_ack() {
        let app = Router::new().route(
            "/internal/tui-v2/prepare",
            post(|headers: HeaderMap, body: Bytes| async move {
                assert!(tui_projection_marker(&headers, TUI_DIRECT_HTTPS, "1"));
                let mut reply = HeaderMap::new();
                reply.insert("x-v3-tui-handoff-kind", HeaderValue::from_static("new"));
                reply.insert(TUI_MANAGED_OAUTH, HeaderValue::from_static("1"));
                if body.as_ref() != b"without-file" {
                    reply.insert(TUI_OAUTH_FILE, HeaderValue::from_static("1"));
                }
                if body.as_ref() != b"without-direct" {
                    reply.insert(TUI_DIRECT_HTTPS, HeaderValue::from_static("1"));
                    reply.insert(TUI_CLI_PREFERENCE, HeaderValue::from_static("2.1.293"));
                }
                (StatusCode::NO_CONTENT, reply)
            }),
        );
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let endpoint = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        for (body, allowed) in [
            ("without-file", false),
            ("without-direct", false),
            ("both", true),
        ] {
            let binding = TransportBinding {
                account_id: 12,
                environment_id: "a".repeat(32),
                generation: 3,
                endpoint: endpoint.clone(),
                secret: "fixture".into(),
                release_id: "test".into(),
            };
            let sender = TuiReadySender {
                client: Client::builder().no_proxy().build().unwrap(),
                key: tui_sender_key(&binding, false),
                binding,
                idle: true,
                agent_summary: false,
                system_prompt_policy: false,
                subagent_prompt: false,
                direct_https: true,
                sender_body_zstd: false,
                cli_version: None,
                direct_required: true,
                predecessors: Vec::new(),
                install_predecessors: Vec::new(),
                tui_oauth_profile: None,
            };
            let input = TuiMessagesInput {
                body: &Bytes::copy_from_slice(body.as_bytes()),
                headers: &HeaderMap::new(),
                native_cc: false,
                input_format: None,
                signature_repair: None,
                agent_summary: false,
                permission_classifier: false,
                cli_version: Default::default(),
                pressure_reclaim_secs: 60,
                oauth_file: true,
                system_prompt_policy: TuiSystemPromptPolicy::Append,
                claude_subagent_prompt: AccountPromptPlacement::Off,
                body_policy: TuiBodyPolicy::default(),
            };
            let result = prepare_tui(
                sender,
                7,
                "direct-session",
                input,
                Instant::now() + Duration::from_secs(2),
                false,
                None,
            )
            .await;
            if allowed {
                assert!(result.unwrap().oauth_file);
            } else {
                assert!(matches!(result, Err(AppError::ServiceUnavailable(_))));
            }
        }
        server.abort();
    }

    /// 账号选择 2.1.354 时必须收到同版本的 TUI_CLI_PREFERENCE 确认，缺席或降级回执须 fail-closed。
    #[tokio::test]
    async fn tui_direct_v354_requires_exact_cli_preference_ack() {
        let app = Router::new().route(
            "/internal/tui-v2/prepare",
            post(|headers: HeaderMap, body: Bytes| async move {
                assert!(tui_projection_marker(&headers, TUI_CLI_PREFERENCE, "2.1.354"));
                let mut reply = HeaderMap::new();
                reply.insert("x-v3-tui-handoff-kind", HeaderValue::from_static("new"));
                reply.insert(TUI_MANAGED_OAUTH, HeaderValue::from_static("1"));
                reply.insert(TUI_OAUTH_FILE, HeaderValue::from_static("1"));
                reply.insert(TUI_DIRECT_HTTPS, HeaderValue::from_static("1"));
                if body.as_ref() == b"ack-354" {
                    reply.insert(TUI_CLI_PREFERENCE, HeaderValue::from_static("2.1.354"));
                } else if body.as_ref() == b"ack-293" {
                    reply.insert(TUI_CLI_PREFERENCE, HeaderValue::from_static("2.1.293"));
                }
                (StatusCode::NO_CONTENT, reply)
            }),
        );
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let endpoint = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        for (body, allowed) in [("missing-ack", false), ("ack-293", false), ("ack-354", true)] {
            let binding = TransportBinding {
                account_id: 12,
                environment_id: "a".repeat(32),
                generation: 3,
                endpoint: endpoint.clone(),
                secret: "fixture".into(),
                release_id: "test".into(),
            };
            let sender = TuiReadySender {
                client: Client::builder().no_proxy().build().unwrap(),
                key: tui_sender_key(&binding, false),
                binding,
                idle: true,
                agent_summary: false,
                system_prompt_policy: false,
                subagent_prompt: false,
                direct_https: true,
                sender_body_zstd: false,
                cli_version: None,
                direct_required: true,
                predecessors: Vec::new(),
                install_predecessors: Vec::new(),
                tui_oauth_profile: None,
            };
            let input = TuiMessagesInput {
                body: &Bytes::copy_from_slice(body.as_bytes()),
                headers: &HeaderMap::new(),
                native_cc: false,
                input_format: None,
                signature_repair: None,
                agent_summary: false,
                permission_classifier: false,
                cli_version: TuiCliVersion::V354,
                pressure_reclaim_secs: 60,
                oauth_file: true,
                system_prompt_policy: TuiSystemPromptPolicy::Append,
                claude_subagent_prompt: AccountPromptPlacement::Off,
                body_policy: TuiBodyPolicy::default(),
            };
            let result = prepare_tui(
                sender,
                7,
                "direct-session-354",
                input,
                Instant::now() + Duration::from_secs(2),
                false,
                None,
            )
            .await;
            if allowed {
                assert!(result.unwrap().oauth_file);
            } else {
                assert!(matches!(result, Err(AppError::ServiceUnavailable(_))));
            }
        }
        server.abort();
    }

    /// 对照 V1 的协议头、连接级过滤、重复和版本错误。
    #[test]
    fn tui_model_header_policy_matches_v1_field_and_value_rules() {
        let mut headers = HeaderMap::new();
        headers.append("accept", HeaderValue::from_static("application/json"));
        headers.append("accept", HeaderValue::from_static("text/event-stream"));
        headers.append(
            "accept-language",
            HeaderValue::from_bytes(b"caf\xe9").unwrap(),
        );
        headers.append("cache-control", HeaderValue::from_static("no-cache"));
        headers.append("connection", HeaderValue::from_static("CACHE-Control"));
        headers.append("anthropic-version", HeaderValue::from_static("2023-06-01"));
        headers.append("anthropic-beta", HeaderValue::from_static("one"));
        headers.append("anthropic-beta", HeaderValue::from_static("two"));
        headers.append(
            "anthropic-dangerous-direct-browser-access",
            HeaderValue::from_static("false"),
        );
        headers.append(
            "x-claude-code-prev-tool-durations",
            HeaderValue::from_static("Read=12"),
        );
        headers.append("x-claude-code-compaction", HeaderValue::from_static("true"));
        headers.append(
            "x-claude-code-context-compacted",
            HeaderValue::from_static("true"),
        );
        headers.append("x-stainless-arch", HeaderValue::from_static("caller"));
        headers.append("authorization", HeaderValue::from_static("synthetic"));
        headers.append("anthropic-other", HeaderValue::from_static("ignored"));
        let selected = tui_model_headers(&headers, true).unwrap();
        assert_eq!(selected.len(), 8);
        assert_eq!(selected["accept"], "application/json, text/event-stream");
        assert_eq!(selected["anthropic-beta"], "one,two");
        assert_eq!(
            selected["anthropic-dangerous-direct-browser-access"],
            "false"
        );
        assert_eq!(
            tui_header_value(&selected["accept-language"])
                .unwrap()
                .as_bytes(),
            b"caf\xe9"
        );
        assert_eq!(tui_model_headers(&headers, false).unwrap().len(), 2);
        headers.append("anthropic-version", HeaderValue::from_static("2023-06-01"));
        assert!(matches!(
            tui_model_headers(&headers, true),
            Err(AppError::TuiInput {
                code: "duplicate_header",
                status: StatusCode::BAD_REQUEST,
                ..
            })
        ));
        assert!(tui_model_headers(&headers, false).is_ok());
        headers.insert("anthropic-version", HeaderValue::from_static("2024-01-01"));
        assert!(matches!(
            tui_model_headers(&headers, true),
            Err(AppError::TuiInput {
                code: "unsupported_parameter",
                status: StatusCode::UNPROCESSABLE_ENTITY,
                ..
            })
        ));
    }

    /// 无 billing 的原生输入只接收 V1 已认识的单个 UA；重复声明仍按普通 API 校验。
    #[test]
    fn tui_cli_format_requires_one_recognized_version_and_entry() {
        for (ua, expected) in [
            ("claude-cli/2.1.293 (external, cli)", Some("claude_code")),
            ("claude-cli/2.1.321 (external, cli)", Some("claude_code")),
            ("claude-cli/3.0.1 (external, cli)", Some("claude_code")),
            (
                "claude-cli/2.1.293 (external, sdk-cli, agent-sdk/0.2.1)",
                Some("claude_code"),
            ),
            (
                "claude-cli/2.1.280 (external, claude-vscode)",
                Some("claude_code_280"),
            ),
            ("claude-cli/2.1.293 (external, anything)", None),
        ] {
            let mut headers = HeaderMap::new();
            headers.append(USER_AGENT, ua.parse().unwrap());
            assert_eq!(tui_cli_format(&headers), expected);
            headers.append(USER_AGENT, ua.parse().unwrap());
            assert_eq!(tui_cli_format(&headers), None);
        }
    }

    /// 核对定时任务 workload 标签、agent-sdk 组合形态及非法后缀的识别边界。
    #[test]
    fn tui_cli_format_accepts_workload_and_combined_tags() {
        for (ua, expected) in [
            (
                "claude-cli/2.1.293 (external, cli, workload/cron)",
                Some("claude_code"),
            ),
            (
                "claude-cli/2.1.293 (external, sdk-cli, agent-sdk/0.2.1)",
                Some("claude_code"),
            ),
            (
                "claude-cli/2.1.293 (external, sdk-cli, agent-sdk/0.2.1, workload/cron)",
                Some("claude_code"),
            ),
            (
                "claude-cli/2.1.293 (external, cli, workload/cron, agent-sdk/0.2.1+build_1)",
                Some("claude_code"),
            ),
            (
                "claude-cli/2.1.280 (external, claude-vscode, workload/cron)",
                Some("claude_code_280"),
            ),
            ("claude-cli/2.1.293 (external, cli, workload/)", None),
            ("claude-cli/2.1.293 (external, cli, unknown/cron)", None),
            ("claude-cli/2.1.293 (external, cli, workload/cron extra)", None),
            ("claude-cli/2.1.293 (internal, cli, workload/cron)", None),
        ] {
            let mut headers = HeaderMap::new();
            headers.append(USER_AGENT, ua.parse().unwrap());
            assert_eq!(tui_cli_format(&headers), expected, "{ua}");
            headers.append(USER_AGENT, ua.parse().unwrap());
            assert_eq!(tui_cli_format(&headers), None, "duplicate {ua}");
        }
    }

    /// 普通 API 自报头保持无权，官方形状的重复标识明确拒绝。
    #[test]
    fn tui_agent_hint_is_a_single_native_ingress_hint() {
        let mut headers = HeaderMap::new();
        let body = Bytes::new();
        headers.append("x-claude-code-agent-id", "agent-a".parse().unwrap());
        assert_eq!(
            tui_agent_hint(&TuiMessagesInput {
                body: &body,
                headers: &headers,
                native_cc: true,
                input_format: None,
                signature_repair: None,
                agent_summary: false,
                permission_classifier: false,
                cli_version: Default::default(),
                pressure_reclaim_secs: 60,
                oauth_file: false,
                system_prompt_policy: TuiSystemPromptPolicy::Append,
                claude_subagent_prompt: AccountPromptPlacement::Off,
                body_policy: TuiBodyPolicy::default(),
            })
            .unwrap(),
            Some("agent-a")
        );
        assert_eq!(
            tui_agent_hint(&TuiMessagesInput {
                body: &body,
                headers: &headers,
                native_cc: false,
                input_format: None,
                signature_repair: None,
                agent_summary: false,
                permission_classifier: false,
                cli_version: Default::default(),
                pressure_reclaim_secs: 60,
                oauth_file: false,
                system_prompt_policy: TuiSystemPromptPolicy::Append,
                claude_subagent_prompt: AccountPromptPlacement::Off,
                body_policy: TuiBodyPolicy::default(),
            })
            .unwrap(),
            None
        );
        headers.append("x-claude-code-agent-id", "agent-b".parse().unwrap());
        assert!(
            tui_agent_hint(&TuiMessagesInput {
                body: &body,
                headers: &headers,
                native_cc: true,
                input_format: None,
                signature_repair: None,
                agent_summary: false,
                permission_classifier: false,
                cli_version: Default::default(),
                pressure_reclaim_secs: 60,
                oauth_file: false,
                system_prompt_policy: TuiSystemPromptPolicy::Append,
                claude_subagent_prompt: AccountPromptPlacement::Off,
                body_policy: TuiBodyPolicy::default(),
            })
            .is_err()
        );
    }

    /// 区分编排器超时/未就绪与绑定校验失败，保留缺失字段和候选发行的绑定拒绝。@return 无。
    #[tokio::test]
    async fn tui_transport_classifies_readiness_timeout_separately_from_invalid_binding() {
        let mode = Arc::new(Mutex::new("timeout"));
        let deployment = "synthetic-deployment";
        let release = "synthetic-release";
        let env = "abcdef0123456789abcdef0123456789";
        let hash = format!("{:x}", Sha256::digest(deployment.as_bytes()));
        let host = format!("flower2api-{}-{env}", &hash[..12]);
        let app = Router::new().route(
            "/internal/v3/transport/:id",
            get({
                let mode = mode.clone();
                let host = host.clone();
                move || {
                    let current = *mode.lock().unwrap();
                    let host = host.clone();
                    async move {
                        match current {
                            "timeout" => {
                                tokio::time::sleep(Duration::from_millis(250)).await;
                                (StatusCode::OK, "null").into_response()
                            }
                            "not_ready" => {
                                (StatusCode::SERVICE_UNAVAILABLE, "orchestrator busy")
                                    .into_response()
                            }
                            "invalid_json" => {
                                (StatusCode::OK, "not-valid-json").into_response()
                            }
                            "invalid_binding" => Json(json!({
                                "account_id": 999,
                                "environment_id": env,
                                "generation": 1,
                                "endpoint": format!("http://{host}:8091"),
                                "secret": "s".repeat(32),
                                "release_id": release,
                            }))
                            .into_response(),
                            "invalid_endpoint" => Json(json!({
                                "account_id": 7,
                                "environment_id": env,
                                "generation": 1,
                                "endpoint": "not-a-valid-url",
                                "secret": "s".repeat(32),
                                "release_id": release,
                            }))
                            .into_response(),
                            _ => unreachable!("未登记的测试模式"),
                        }
                    }
                }
            }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move {
            axum::serve(listener, app).await.unwrap();
        });
        let client = Client::builder()
            .no_proxy()
            .redirect(Policy::none())
            .no_gzip()
            .no_brotli()
            .no_deflate()
            .build()
            .unwrap();
        let account: Account = serde_json::from_value(json!({
            "id": 7,
            "name": "合成账号",
            "email": "runtime@example.invalid",
            "status": "active",
            "device_id": "synthetic",
            "canonical_env": {},
            "canonical_prompt_env": {},
            "canonical_process": {},
            "billing_mode": "strip",
            "concurrency": 4,
            "rpm_limit": 300,
            "created_at": chrono::Utc::now(),
            "updated_at": chrono::Utc::now(),
        }))
        .unwrap();

        for (case, expected_reason, expected_stage) in [
            ("timeout", TuiV2Unavailable::ReadinessUnverified, "tui_v2_readiness"),
            ("not_ready", TuiV2Unavailable::ReadinessUnverified, "tui_v2_readiness"),
            ("invalid_json", TuiV2Unavailable::BindingUnverified, "tui_v2_binding"),
            ("invalid_binding", TuiV2Unavailable::BindingUnverified, "tui_v2_binding"),
            ("invalid_endpoint", TuiV2Unavailable::BindingUnverified, "tui_v2_binding"),
        ] {
            *mode.lock().unwrap() = case;
            let existing_err = prepare_existing_binding_from_runtime(
                &account,
                client.clone(),
                &base,
                "synthetic-secret",
                deployment,
                release,
                None,
                false,
                Duration::from_millis(60),
            )
            .await
            .err()
            .unwrap_or_else(|| panic!("{case} 应返回错误"));
            let mapped = classify_tui_transport_error(&existing_err);
            assert_eq!(mapped, expected_reason, "existing:{case}");
            assert_eq!(mapped.readiness_stage(), expected_stage, "existing_stage:{case}");

            let wake_err = prepare_from_runtime(
                &account,
                client.clone(),
                &base,
                "synthetic-secret",
                deployment,
                release,
                Duration::from_millis(60),
                true,
                None,
            )
            .await
            .err()
            .unwrap_or_else(|| panic!("wake:{case} 应返回错误"));
            let wake_mapped = classify_tui_transport_error(&wake_err);
            assert_eq!(wake_mapped, expected_reason, "wake:{case}");
            assert_eq!(wake_mapped.readiness_stage(), expected_stage, "wake_stage:{case}");
        }

        // 桥接客户端构建失败归入就绪待核对，绑定结构缺失与非夹具候选发行仍保持绑定校验失败。
        assert_eq!(
            classify_tui_transport_error(&AppError::ServiceUnavailable(
                "v3 bridge unavailable".into()
            )),
            TuiV2Unavailable::ReadinessUnverified
        );
        let valid_binding = TransportBinding {
            account_id: 7,
            environment_id: env.into(),
            generation: 1,
            endpoint: format!("http://{host}:8091"),
            secret: "s".repeat(32),
            release_id: release.into(),
        };
        assert_eq!(validate_tui_transport_binding(&valid_binding, false), Ok(()));
        assert_eq!(
            validate_tui_transport_binding(
                &TransportBinding {
                    generation: 0,
                    ..valid_binding.clone()
                },
                false
            ),
            Err(TuiV2Unavailable::BindingUnverified)
        );
        let candidate_binding = TransportBinding {
            release_id: TUI_CANDIDATE_RELEASE.into(),
            ..valid_binding
        };
        assert_eq!(
            validate_tui_transport_binding(&candidate_binding, false),
            Err(TuiV2Unavailable::BindingUnverified)
        );
        assert_eq!(validate_tui_transport_binding(&candidate_binding, true), Ok(()));

        server.abort();
    }

    /// 跨节点 Zstd 压缩只在远端中继、发送器已声明支持且正文达到 256 KiB 时启用，不可压缩载荷静默回退原文。
    /// @return 用例成功时无返回值。
    #[tokio::test]
    async fn remote_body_zstd_only_compresses_large_remote_capable_requests() {
        let remote = "http://orchestrator:8000/cluster-transports/v2/0123456789ab/node/env/1";
        let local = "http://172.26.0.9:8091";
        let small = Bytes::from(vec![b'a'; REMOTE_BODY_ZSTD_THRESHOLD - 1]);
        let large = Bytes::from(format!(
            "{{\"messages\":[{{\"role\":\"user\",\"content\":\"{}\"}}]}}",
            "hello-zstd-cache-continuity-".repeat(12_000)
        ));
        assert!(large.len() >= REMOTE_BODY_ZSTD_THRESHOLD);

        // 本地容器、旧发送器与小于阈值正文均保持无压缩零拷贝。
        let (out, flag) = maybe_compress_remote_body(local, true, large.clone()).await;
        assert!(!flag);
        assert_eq!(out, large);
        let (out, flag) = maybe_compress_remote_body(remote, false, large.clone()).await;
        assert!(!flag);
        assert_eq!(out, large);
        let (out, flag) = maybe_compress_remote_body(remote, true, small.clone()).await;
        assert!(!flag);
        assert_eq!(out, small);

        // 远端 + 支持能力 + 达阈值：触发 Zstd 3 级压缩并可逐字节无损还原。
        let (compressed, flag) = maybe_compress_remote_body(remote, true, large.clone()).await;
        assert!(flag);
        assert!(compressed.len() * 4 < large.len());
        let restored = decode_zstd_bounded(&compressed, SENDER_BODY_LIMIT).unwrap();
        assert_eq!(restored, large.as_ref());

        // 不可压缩伪随机载荷压缩后无体积收益，必须静默回退原文而不是报错。
        let mut state: u64 = 0x9e37_79b9_7f4a_7c15;
        let incompressible: Vec<u8> = (0..(REMOTE_BODY_ZSTD_THRESHOLD + 4096))
            .map(|_| {
                state ^= state << 13;
                state ^= state >> 7;
                state ^= state << 17;
                (state & 0xff) as u8
            })
            .collect();
        let incompressible = Bytes::from(incompressible);
        let (fallback, flag) =
            maybe_compress_remote_body(remote, true, incompressible.clone()).await;
        assert!(!flag);
        assert_eq!(fallback, incompressible);

        // 验证 prepare_tui 在远端中继路径下依据 sender_body_zstd 能力位决定是否启用 Zstd。
        let captured = Arc::new(std::sync::Mutex::new(Vec::<(Option<String>, Bytes)>::new()));
        let sink = captured.clone();
        let app = Router::new().route(
            "/cluster-transports/v2/0123456789ab/node/env/1/internal/tui-v2/prepare",
            post(move |headers: HeaderMap, body: Bytes| {
                let sink = sink.clone();
                async move {
                    let encoding = headers
                        .get(INTERNAL_BODY_ENCODING_HEADER)
                        .and_then(|value| value.to_str().ok())
                        .map(str::to_owned);
                    sink.lock().unwrap().push((encoding, body));
                    let mut reply = HeaderMap::new();
                    reply.insert("x-v3-tui-handoff-kind", HeaderValue::from_static("new"));
                    (StatusCode::NO_CONTENT, reply)
                }
            }),
        );
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let endpoint = format!(
            "http://{}/cluster-transports/v2/0123456789ab/node/env/1",
            listener.local_addr().unwrap()
        );
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        for supported in [false, true] {
            let binding = TransportBinding {
                account_id: 9,
                environment_id: "env".into(),
                generation: 1,
                endpoint: endpoint.clone(),
                secret: "fixture".into(),
                release_id: "test".into(),
            };
            let sender = TuiReadySender {
                client: Client::builder().no_proxy().build().unwrap(),
                key: tui_sender_key(&binding, true),
                binding,
                idle: true,
                agent_summary: false,
                system_prompt_policy: false,
                subagent_prompt: false,
                direct_https: false,
                sender_body_zstd: supported,
                cli_version: None,
                direct_required: false,
                predecessors: Vec::new(),
                install_predecessors: Vec::new(),
                tui_oauth_profile: None,
            };
            let input = TuiMessagesInput {
                body: &large,
                headers: &HeaderMap::new(),
                native_cc: false,
                input_format: None,
                signature_repair: None,
                agent_summary: false,
                permission_classifier: false,
                cli_version: Default::default(),
                pressure_reclaim_secs: 60,
                oauth_file: false,
                system_prompt_policy: TuiSystemPromptPolicy::Append,
                claude_subagent_prompt: AccountPromptPlacement::Off,
                body_policy: TuiBodyPolicy::default(),
            };
            prepare_tui(
                sender,
                1,
                "zstd-session",
                input,
                Instant::now() + Duration::from_secs(5),
                false,
                None,
            )
            .await
            .unwrap();
        }
        server.abort();
        let records = captured.lock().unwrap();
        assert_eq!(records.len(), 2);
        assert_eq!(records[0].0, None);
        assert_eq!(records[0].1, large);
        assert_eq!(records[1].0.as_deref(), Some("zstd"));
        assert!(records[1].1.len() < large.len());
        assert_eq!(
            decode_zstd_bounded(&records[1].1, SENDER_BODY_LIMIT).unwrap(),
            large.as_ref()
        );
    }

    /// 真实 sender_router 须先做 Bearer 鉴权再按需有界解压 Zstd，并向 `/internal/status` 宣告压缩能力。
    /// @return 用例成功时无返回值。
    #[tokio::test]
    async fn sender_router_decompresses_authenticated_zstd_and_rejects_unauthenticated_before_decode()
    {
        let path = temp_dir().join(format!("sender-zstd-{}.json", Uuid::new_v4()));
        let secret = "synthetic-sender-zstd-private-service-secret";
        let config: SenderConfig = serde_json::from_value(json!({
            "native":{"binary_path":"/unused","work_root":"/unused","memory_mib":0,"max_workers":8},
            "binding":{"account_id":7,"environment_id":"synthetic","generation":1,
                "endpoint":"http://localhost:8091","secret":secret,"release_id":"synthetic"},
            "proxy_url":"","allowed_origin":"https://api.anthropic.com"
        }))
        .unwrap();
        fs::write(&path, serde_json::to_vec(&config).unwrap()).unwrap();
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let endpoint = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(
            axum::serve(listener, sender_router(path.to_string_lossy().into_owned())).into_future(),
        );
        let client = Client::builder().no_proxy().build().unwrap();

        // 1. `/internal/status` 与 `/internal/native/status` 均宣告 sender_body_zstd_protocol=1。
        let status: Value = client
            .get(format!("{endpoint}/internal/status"))
            .bearer_auth(secret)
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(status["sender_body_zstd_protocol"], 1);
        let native_status_reply: Value = client
            .get(format!("{endpoint}/internal/native/status"))
            .bearer_auth(secret)
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(native_status_reply["sender_body_zstd_protocol"], 1);

        // 2. 未鉴权请求即使携带非法压缩头与垃圾字节，也必须在解压前返回 401 + before-send。
        let unauth = client
            .post(format!("{endpoint}/internal/native/idle-policy"))
            .bearer_auth("wrong-secret")
            .header(CONTENT_TYPE, "application/json")
            .header(INTERNAL_BODY_ENCODING_HEADER, "zstd")
            .body(vec![0xffu8; 64])
            .send()
            .await
            .unwrap();
        assert_eq!(unauth.status(), StatusCode::UNAUTHORIZED);
        assert_eq!(unauth.headers().get(ERROR_HEADER).unwrap(), "before-send");

        // 3. 已鉴权但编码头不受支持或压缩流损坏，返回 400 + before-send。
        let bad_header = client
            .post(format!("{endpoint}/internal/native/idle-policy"))
            .bearer_auth(secret)
            .header(CONTENT_TYPE, "application/json")
            .header(INTERNAL_BODY_ENCODING_HEADER, "gzip")
            .body(b"{}".to_vec())
            .send()
            .await
            .unwrap();
        assert_eq!(bad_header.status(), StatusCode::BAD_REQUEST);
        assert_eq!(bad_header.headers().get(ERROR_HEADER).unwrap(), "before-send");

        let corrupt = client
            .post(format!("{endpoint}/internal/native/idle-policy"))
            .bearer_auth(secret)
            .header(CONTENT_TYPE, "application/json")
            .header(INTERNAL_BODY_ENCODING_HEADER, "zstd")
            .body(b"not-a-valid-zstd-frame".to_vec())
            .send()
            .await
            .unwrap();
        assert_eq!(corrupt.status(), StatusCode::BAD_REQUEST);
        assert_eq!(corrupt.headers().get(ERROR_HEADER).unwrap(), "before-send");

        // 4. 已鉴权且为有效 Zstd 3 级大 JSON 载荷：透明解压并被 Json<NativeIdlePolicy> 正确消费。
        let padded_json = format!(
            "{{\"account_id\":7,\"environment_id\":\"synthetic\",\"generation\":1,\"idle_timeout_secs\":180{}}}",
            " ".repeat(REMOTE_BODY_ZSTD_THRESHOLD)
        );
        let compressed = encode_zstd(padded_json.as_bytes(), REMOTE_BODY_ZSTD_LEVEL).unwrap();
        assert!(compressed.len() < 1024);
        let ok = client
            .post(format!("{endpoint}/internal/native/idle-policy"))
            .bearer_auth(secret)
            .header(CONTENT_TYPE, "application/json")
            .header(INTERNAL_BODY_ENCODING_HEADER, "zstd")
            .body(compressed)
            .send()
            .await
            .unwrap();
        assert_eq!(ok.status(), StatusCode::OK);
        let reply: Value = ok.json().await.unwrap();
        assert_eq!(reply["ok"], true);
        assert_eq!(reply["idle_timeout_secs"], 180);

        server.abort();
        let _ = server.await;
        fs::remove_file(path).unwrap();
    }

    /// AGY 远端 `/internal/agy/tools` 与 `/internal/agy/generate` 大包在启用能力位时自动走 Zstd 3 级压缩并在服务端还原为完整 JSON。
    /// @return 用例成功时无返回值。
    #[tokio::test]
    async fn agy_remote_tools_and_generate_compress_large_bodies_and_roundtrip() {
        let observed = Arc::new(std::sync::Mutex::new(
            Vec::<(String, Option<String>, usize, Value)>::new(),
        ));
        let capture_route = |path_tag: &'static str,
                             sink: Arc<
            std::sync::Mutex<Vec<(String, Option<String>, usize, Value)>>,
        >| {
            move |headers: HeaderMap, body: Bytes| {
                let sink = sink.clone();
                async move {
                    let encoding = headers
                        .get(INTERNAL_BODY_ENCODING_HEADER)
                        .and_then(|value| value.to_str().ok())
                        .map(str::to_owned);
                    let wire_len = body.len();
                    let decoded = if encoding.as_deref() == Some("zstd") {
                        decode_zstd_bounded(&body, SENDER_BODY_LIMIT).unwrap()
                    } else {
                        body.to_vec()
                    };
                    let parsed: Value = serde_json::from_slice(&decoded).unwrap();
                    let req_id = parsed["request"]["request_id"]
                        .as_str()
                        .unwrap_or_default()
                        .to_owned();
                    let prev_id = parsed["previous_request_id"]
                        .as_str()
                        .unwrap_or_default()
                        .to_owned();
                    sink.lock()
                        .unwrap()
                        .push((path_tag.into(), encoding, wire_len, parsed));
                    if path_tag == "tools" {
                        Json(json!({
                            "finished": true,
                            "request_id": req_id,
                            "previous_request_id": prev_id
                        }))
                        .into_response()
                    } else {
                        StatusCode::OK.into_response()
                    }
                }
            }
        };
        let prefix = "/cluster-transports/v2/0123456789ab/node/env/1";
        let app = Router::new()
            .route(
                &format!("{prefix}/internal/agy/tools"),
                post(capture_route("tools", observed.clone())),
            )
            .route(
                &format!("{prefix}/internal/agy/generate"),
                post(capture_route("generate", observed.clone())),
            );
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let endpoint = format!("http://{}{prefix}", listener.local_addr().unwrap());
        let server = tokio::spawn(axum::serve(listener, app).into_future());

        let big_text = "agy-tool-history-chunk-".repeat(15_000);
        let big_body = json!({"contents": [{"role": "user", "parts": [{"text": big_text}]}]});
        let raw_len = serde_json::to_vec(&big_body).unwrap().len();
        assert!(raw_len >= REMOTE_BODY_ZSTD_THRESHOLD);

        for supported in [false, true] {
            let mut transport = PreparedTransport::agy_tui_test_fixture(
                27,
                endpoint.clone(),
                "synthetic".into(),
                1,
                false,
            );
            transport
                .sender_body_zstd
                .store(supported, Ordering::Relaxed);
            let prev = Uuid::new_v4().to_string();
            transport
                .finish_agy_tools(
                    &prev,
                    3,
                    big_body.clone(),
                    Instant::now() + Duration::from_secs(10),
                    false,
                )
                .await
                .unwrap();
            let snapshot = AgyAccessSnapshot {
                account_id: 27,
                credential_generation: 1,
                access_token: "synthetic-at".into(),
                expires_at: now_ms() as i64 + 600_000,
                email: "agy@example.invalid".into(),
            };
            transport
                .send_agy(
                    &Uuid::new_v4().to_string(),
                    3,
                    snapshot,
                    "gemini-3-flash",
                    AgyModelId::Number(36),
                    big_body.clone(),
                    AgySystemPromptPolicy::default(),
                    Instant::now() + Duration::from_secs(10),
                    false,
                    false,
                    false,
                    false,
                    AgyOperation::Generate,
                    None,
                    None,
                    false,
                    false,
                    false,
                    false,
                    false,
                    None,
                    None,
                )
                .await
                .unwrap();
        }
        server.abort();

        let rows = observed.lock().unwrap();
        assert_eq!(rows.len(), 4);
        // 旧发送器（supported=false）保持未压缩。
        assert_eq!(rows[0].0, "tools");
        assert_eq!(rows[0].1, None);
        assert!(rows[0].2 >= raw_len);
        assert_eq!(rows[0].3["body"], big_body);
        assert_eq!(rows[1].0, "generate");
        assert_eq!(rows[1].1, None);
        assert!(rows[1].2 >= raw_len);
        assert_eq!(rows[1].3["body"], big_body);
        // 新发送器（supported=true）两侧大包均压缩并逐字段无损还原。
        assert_eq!(rows[2].0, "tools");
        assert_eq!(rows[2].1.as_deref(), Some("zstd"));
        assert!(rows[2].2 * 4 < raw_len);
        assert_eq!(rows[2].3["body"], big_body);
        assert_eq!(rows[3].0, "generate");
        assert_eq!(rows[3].1.as_deref(), Some("zstd"));
        assert!(rows[3].2 * 4 < raw_len);
        assert_eq!(rows[3].3["body"], big_body);
    }

    /// 核对 RuntimeBinding 仅在 agy_tui + agy_pdf_render_protocol=1 时开启 supports_agy_pdf_render，
    /// 以及 finish_agy_tools 透传 pdf_conversion_limit(400) 与 agy_pdf_renderer_unavailable(503)。@return 无。
    #[tokio::test]
    async fn agy_pdf_render_capability_negotiation_and_finish_tools_error_projection() {
        let deployment = "dep-pdf";
        let release = "rel-pdf";
        let env_id = "e".repeat(32);
        let host = format!(
            "flower2api-{}-{env_id}",
            hex::encode(Sha256::digest(deployment.as_bytes()))
                .chars()
                .take(12)
                .collect::<String>()
        );
        let account: Account = serde_json::from_value(json!({
            "id": 7,
            "name": "agy-pdf",
            "email": "pdf@example.invalid",
            "platform": "antigravity",
            "status": "active",
            "device_id": "dev-pdf",
            "canonical_env": {},
            "canonical_prompt_env": {},
            "canonical_process": {},
            "concurrency": 4,
            "priority": 50,
            "created_at": chrono::Utc::now(),
            "updated_at": chrono::Utc::now(),
        }))
        .unwrap();

        for (backend, protocol, expected) in [
            (Some("agy_tui"), 1_u32, true),
            (Some("agy_tui"), 0_u32, false),
            (None, 1_u32, false),
        ] {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let addr = listener.local_addr().unwrap();
            let endpoint = format!("http://{host}:8091");
            let env_id_srv = env_id.clone();
            let app = Router::new().route(
                "/internal/v3/transport/7",
                get(move || {
                    let endpoint = endpoint.clone();
                    let env_id_srv = env_id_srv.clone();
                    async move {
                        let mut body = json!({
                            "account_id": 7,
                            "environment_id": env_id_srv,
                            "generation": 1,
                            "endpoint": endpoint,
                            "secret": "synthetic-secret-at-least-32-bytes",
                            "release_id": release,
                            "agy_pdf_render_protocol": protocol,
                        });
                        if let Some(name) = backend {
                            body["agy_request_backend"] = json!(name);
                        }
                        Json(body)
                    }
                }),
            );
            let server = tokio::spawn(async move {
                axum::serve(listener, app).await.unwrap();
            });
            let client = Client::builder()
                .no_proxy()
                .resolve(&host, addr)
                .build()
                .unwrap();
            let transport = prepare_from_runtime(
                &account,
                client,
                &format!("http://{addr}"),
                "synthetic-control",
                deployment,
                release,
                Duration::from_secs(5),
                false,
                None,
            )
            .await
            .unwrap();
            assert_eq!(
                transport.supports_agy_pdf_render(),
                expected,
                "backend={backend:?} protocol={protocol}"
            );
            server.abort();
        }

        // 验证 finish_agy_tools 将 AGY_TOOL_INPUT_REJECTION 头正确投影为 400 与 503。
        for code in [
            "pdf_conversion_limit:/body/contents/0/parts/0/inlineData/data",
            "agy_pdf_renderer_unavailable",
        ] {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let endpoint = format!("http://{}", listener.local_addr().unwrap());
            let app = Router::new().route(
                "/internal/agy/tools",
                post(move || async move {
                    let mut resp = StatusCode::BAD_REQUEST.into_response();
                    resp.headers_mut()
                        .insert(AGY_TOOL_INPUT_REJECTION, HeaderValue::from_static(code));
                    resp
                }),
            );
            let server = tokio::spawn(async move {
                axum::serve(listener, app).await.unwrap();
            });
            let transport = PreparedTransport::agy_tui_test_fixture(
                7,
                endpoint,
                "synthetic".into(),
                1,
                false,
            );
            let err = transport
                .finish_agy_tools(
                    &Uuid::new_v4().to_string(),
                    3,
                    json!({"contents": []}),
                    Instant::now() + Duration::from_secs(5),
                    false,
                )
                .await
                .unwrap_err();
            if code.starts_with("pdf_conversion_limit") {
                assert!(matches!(
                    err,
                    AppError::AgyInput {
                        reason: "AGY_PDF_CONVERSION_LIMIT",
                        field: Some(ref f),
                        ..
                    } if f == "contents[0].parts[0].inlineData"
                ));
            } else {
                assert!(matches!(
                    err,
                    AppError::ServiceUnavailable(ref msg) if msg.contains("PDF 渲染依赖")
                ));
            }
            server.abort();
        }
    }

    /// 核对真实 HTTP `sender_router` 的 `/internal/agy/generate` 在隔离测试监督器下：
    /// 1) 写前拒绝（旧代次仍有活动 503）签发 `x-v3-transport-error: before-send`；
    /// 2) 重复活跃 `request_id`（400）签发 `x-v3-transport-error: uncertain`（守住 fail-closed 红线），
    /// 全程仅使用临时目录，绝不触碰宿主机 `/native`。@return 无。
    #[tokio::test]
    async fn agy_generate_sender_router_emits_before_send_on_pre_write_startup_unavailable() {
        let dir = temp_dir().join(format!("agy-sender-before-send-{}", Uuid::new_v4()));
        fs::create_dir_all(&dir).unwrap();
        let revision = "f".repeat(64);
        let secret = "synthetic-service-secret-32-bytes";
        let env_id = "e".repeat(32);
        let config_path = dir.join("sender.json");
        let cfg_json = json!({
            "binding": {
                "account_id": 27,
                "environment_id": env_id,
                "generation": 47,
                "endpoint": "http://127.0.0.1:1",
                "secret": secret,
                "release_id": "synthetic"
            },
            "proxy_url": "",
            "allowed_origin": "https://cloudcode-pa.googleapis.com",
            "agy": {
                "protocol_version": 2,
                "backend": "agy_tui",
                "adapter_revision": revision,
                "source_sha256": crate::service::agy_contract::AGY_161_SHA256,
                "binary_path": "/usr/local/bin/agy-1.6.1",
                "module_root": format!("/run/v3/agy-kernels/{revision}"),
                "work_root": format!("/native/agy/kernels/{revision}"),
                "max_workers": 1,
                "memory_mib": 0
            }
        });
        fs::write(&config_path, serde_json::to_vec(&cfg_json).unwrap()).unwrap();
        let sender_cfg = read_config(config_path.to_str().unwrap()).unwrap();

        let (router, agy_pool) = sender_components_for_test(config_path.to_string_lossy().into_owned());
        // 1. 预置隔离临时目录中的旧代次活跃监督器，触发真实写前 503（AGY原代次仍有活动），零触碰 /native。
        let old_dir = dir.join("old-gen");
        fs::create_dir_all(&old_dir).unwrap();
        agy_pool
            .seed_isolated_active_controller_for_test(
                &old_dir,
                &sender_cfg,
                false,
                Uuid::new_v4().to_string(),
                5,
            )
            .await;

        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let endpoint = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(axum::serve(listener, router).into_future());
        let transport = PreparedTransport::agy_tui_test_fixture(27, endpoint, env_id, 47, false);
        let PreparedRoute::V3 { client, mut binding } = transport.route else {
            unreachable!();
        };
        binding.secret = secret.into();
        let transport = PreparedTransport {
            route: PreparedRoute::V3 { client, binding },
            ..transport
        };
        let snapshot = AgyAccessSnapshot {
            account_id: 27,
            credential_generation: 398,
            access_token: "synthetic-at".into(),
            expires_at: now_ms() as i64 + 600_000,
            email: "agy@example.invalid".into(),
        };
        let response = transport
            .send_agy(
                &Uuid::new_v4().to_string(),
                5,
                snapshot.clone(),
                "gemini-4-neon",
                AgyModelId::Number(36),
                json!({"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}),
                AgySystemPromptPolicy::default(),
                Instant::now() + Duration::from_secs(10),
                false,
                false,
                false,
                false,
                AgyOperation::Generate,
                None,
                None,
                true,
                true,
                false,
                false,
                false,
                None,
                None,
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
        assert_eq!(
            response
                .headers()
                .get(ERROR_HEADER)
                .and_then(|v| v.to_str().ok()),
            Some("before-send"),
            "写前拒绝必须签发 before-send，绝不能因提前置位 started 错标 uncertain"
        );
        assert!(agy_rejected_before_send(&response, false));
        agy_pool.stop_controller_for_test().await;

        // 2. 负例对照：预置匹配身份的隔离监督器并登记同一 request_id，验证重复提交签发 uncertain（fail-closed）。
        let dup_dir = dir.join("dup-gen");
        fs::create_dir_all(&dup_dir).unwrap();
        let dup_req_id = Uuid::new_v4().to_string();
        agy_pool
            .seed_isolated_active_controller_for_test(
                &dup_dir,
                &sender_cfg,
                true,
                dup_req_id.clone(),
                5,
            )
            .await;
        let dup_resp = transport
            .send_agy(
                &dup_req_id,
                5,
                snapshot,
                "gemini-4-neon",
                AgyModelId::Number(36),
                json!({"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}),
                AgySystemPromptPolicy::default(),
                Instant::now() + Duration::from_secs(10),
                false,
                false,
                false,
                false,
                AgyOperation::Generate,
                None,
                None,
                true,
                true,
                false,
                false,
                false,
                None,
                None,
            )
            .await
            .unwrap();
        assert_eq!(dup_resp.status(), StatusCode::BAD_REQUEST);
        assert_eq!(
            dup_resp
                .headers()
                .get(ERROR_HEADER)
                .and_then(|v| v.to_str().ok()),
            Some("uncertain"),
            "重复活跃 request_id 必须签发 uncertain 以守住 fail-closed"
        );
        assert!(!agy_rejected_before_send(&dup_resp, false));
        agy_pool.stop_controller_for_test().await;

        server.abort();
        let _ = fs::remove_dir_all(&dir);
    }

    /// 核对远端节点预热/滚动期 `remote_rollout_matches` 严格校验部署、双版本、节点、环境、账号与代次。@return 无。
    #[test]
    fn remote_rollout_matches_accepts_authorized_remote_env_and_rejects_mismatched_fields() {
        let node_key = "a".repeat(32);
        let env_id = "e".repeat(32);
        let binding: TransportBinding = serde_json::from_value(json!({
            "account_id": 29,
            "environment_id": env_id,
            "generation": 5,
            "endpoint": format!(
                "http://orchestrator:8000/cluster-transports/v2/0123456789ab/{node_key}/{env_id}/3"
            ),
            "secret": "synthetic-service-secret-at-least-32-bytes",
            "release_id": "ci-old-1",
        }))
        .unwrap();
        let record = json!({
            "schema_version": 1,
            "deployment": "dep-1",
            "control_release": "ci-new-2",
            "account_release": "ci-new-2",
            "remote_nodes": {
                &node_key: {
                    "previous_control_release": "ci-old-1",
                    "previous_account_release": "ci-old-1",
                    "environments": {
                        &env_id: {
                            "gateway_account_id": 29,
                            "kind": "agy",
                            "generation": 5,
                            "release_id": "ci-old-1"
                        }
                    }
                }
            }
        });
        assert!(remote_rollout_matches(
            &record,
            &binding,
            &node_key,
            "dep-1",
            "ci-new-2",
            "ci-new-2"
        ));
        assert!(!remote_rollout_matches(
            &record,
            &binding,
            &"b".repeat(32),
            "dep-1",
            "ci-new-2",
            "ci-new-2"
        ));
        let mut bad_gen = binding.clone();
        bad_gen.generation = 6;
        assert!(!remote_rollout_matches(
            &record,
            &bad_gen,
            &node_key,
            "dep-1",
            "ci-new-2",
            "ci-new-2"
        ));
        let mut bad_release = binding.clone();
        bad_release.release_id = "ci-rogue-9".into();
        assert!(!remote_rollout_matches(
            &record,
            &bad_release,
            &node_key,
            "dep-1",
            "ci-new-2",
            "ci-new-2"
        ));
    }

    /// 核对 A-02：蓝绿切流后 V3_RUNTIME_URL 在 orchestrator / orchestrator-blue / orchestrator-green 间切换时，
    /// 远端 CC V2 绑定的 tui_binding_key 与 tui_sender_key 保持 100% 字节一致。@return 无。
    #[test]
    fn remote_cc_v2_binding_digest_is_slot_agnostic_across_blue_and_green() {
        let node_key = "a".repeat(32);
        let env_id = "e".repeat(32);
        let mk = |host: &str| -> TransportBinding {
            serde_json::from_value(json!({
                "account_id": 12,
                "environment_id": env_id,
                "generation": 9,
                "endpoint": format!("http://{host}:8000/cluster-transports/v2/0123456789ab/{node_key}/{env_id}/3"),
                "secret": "synthetic-service-secret-at-least-32-bytes",
                "release_id": "ci-100-1",
            }))
            .unwrap()
        };
        let legacy = mk("orchestrator");
        let blue = mk("orchestrator-blue");
        let green = mk("orchestrator-green");
        let other = mk("orchestrator-custom");

        assert_eq!(tui_binding_key(&legacy, false), tui_binding_key(&blue, false));
        assert_eq!(tui_binding_key(&legacy, false), tui_binding_key(&green, false));
        assert_eq!(tui_sender_key(&legacy, false), tui_sender_key(&blue, false));
        assert_eq!(tui_sender_key(&legacy, false), tui_sender_key(&green, false));
        assert_ne!(tui_binding_key(&legacy, false), tui_binding_key(&other, false));
    }

    /// 核对 P1-03：蓝绿跨账号发行期间，`ready_tui_sender` 仅放行经 `remote_nodes` 精确授权的远端旧发行新轮，
    /// 严禁放行本机旧发行或未授权远端旧发行。@return 无。
    #[test]
    fn remote_cc_v2_fresh_turn_release_check_allows_authorized_remote_and_blocks_local_or_rogue() {
        let deployment = "us";
        let dep_key = format!("{:x}", Sha256::digest(deployment.as_bytes()));
        let dep_prefix = &dep_key[..12];
        let node_key = "a".repeat(32);
        let env_id = "e".repeat(32);
        let runtime_url = "http://orchestrator-green:8000";

        let remote_binding: TransportBinding = serde_json::from_value(json!({
            "account_id": 16,
            "environment_id": env_id,
            "generation": 4,
            "endpoint": format!("{runtime_url}/cluster-transports/v2/{dep_prefix}/{node_key}/{env_id}/2"),
            "secret": "synthetic-service-secret-at-least-32-bytes",
            "release_id": "ci-100-1",
        }))
        .unwrap();
        let local_binding: TransportBinding = serde_json::from_value(json!({
            "account_id": 16,
            "environment_id": env_id,
            "generation": 4,
            "endpoint": format!("http://flower2api-{dep_prefix}-{env_id}:8091/"),
            "secret": "synthetic-service-secret-at-least-32-bytes",
            "release_id": "ci-100-1",
        }))
        .unwrap();
        let record = json!({
            "schema_version": 1,
            "deployment": deployment,
            "control_release": "ci-200-1",
            "account_release": "ci-200-1",
            "environments": {
                &env_id: {
                    "gateway_account_id": 16,
                    "generation": 4,
                    "origin": {
                        "release": "ci-100-1",
                        "environment_id": &env_id,
                        "protocol": 1
                    }
                }
            },
            "remote_nodes": {
                &node_key: {
                    "previous_control_release": "ci-100-1",
                    "previous_account_release": "ci-100-1",
                    "environments": {
                        &env_id: {
                            "gateway_account_id": 16,
                            "kind": "claude",
                            "generation": 4,
                            "release_id": "ci-100-1"
                        }
                    }
                }
            }
        });

        // 1. 经 remote_nodes 精确授权的远端旧发行 CC V2 新轮必须放行。
        assert!(is_authorized_previous_remote_binding_with(
            &remote_binding,
            runtime_url,
            deployment,
            "ci-200-1",
            "ci-200-1",
            &record
        ));
        // 2. 即使本机旧发行记录也在 environments 中，新轮仍必须严格拒绝（只限远端滚动放行）。
        assert!(!is_authorized_previous_remote_binding_with(
            &local_binding,
            runtime_url,
            deployment,
            "ci-200-1",
            "ci-200-1",
            &record
        ));
        // 3. 槽位中继基址不匹配或代次/发行不匹配时必须拒绝。
        assert!(!is_authorized_previous_remote_binding_with(
            &remote_binding,
            "http://orchestrator-blue:8000",
            deployment,
            "ci-200-1",
            "ci-200-1",
            &record
        ));
        let mut wrong_release = remote_binding.clone();
        wrong_release.release_id = "ci-999-1".into();
        assert!(!is_authorized_previous_remote_binding_with(
            &wrong_release,
            runtime_url,
            deployment,
            "ci-200-1",
            "ci-200-1",
            &record
        ));
    }
}
