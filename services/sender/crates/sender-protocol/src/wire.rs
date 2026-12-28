//! 网关与账号发送器共用的线协议 DTO、私有请求头、校验、直发客户端与状态投影。

use std::collections::BTreeMap;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::iter::once;
#[cfg(unix)]
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;
use std::sync::LazyLock;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use axum::http::{HeaderMap, HeaderValue, StatusCode, header::CONNECTION};
use base64::{
    Engine,
    engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD},
};
use regex::Regex;
use reqwest::{Body as RequestBody, Client, Method};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use tokio::time::Instant;
use uuid::Uuid;

use crate::agy_contract::{AgySenderConfig, AgySession};
use crate::error::AppError;
use crate::helpers::{CacheControlTtlRewrite, MessageCacheControlRewrite, valid_id};
use crate::native_contract::NativeSenderConfig;
use crate::tlsfp::{TlsProfileId, get_request_client_for_profile};

/// AGY 输入拒绝的内部单值分类头。
pub const AGY_TOOL_INPUT_REJECTION: &str = "x-flower2api-agy-input-rejection";
/// AGY 工具回填收尾失败的内部标记头。
pub const AGY_TOOL_FINALIZATION_FAILED: &str = "x-flower2api-agy-finalization-failed";
/// AGY 监督器未登记原工具轮的内部标记头。
pub const AGY_TOOL_TURN_MISSING: &str = "x-flower2api-agy-tool-turn-missing";
/// AGY 首输出超时内部头。
pub const AGY_FIRST_OUTPUT_TIMEOUT: &str = "x-v3-agy-first-output-timeout";
/// AGY 取消时等待终态对账的内部扩展头。
pub const AGY_AWAIT_FINALIZED: &str = "x-v3-agy-await-finalized";

/// 发送器经 `/internal/agy/cancel` 终态对账返回的已认证终态证明。
#[derive(Clone, Debug, PartialEq)]
pub struct AgyClosureProof {
    pub event: Value,
    pub tool_delivery_event: Option<Value>,
    pub search_result_emitted: bool,
}

/// 网关发往账号发送器的 AGY 取消/对账载荷。
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct AgyCancellation {
    pub account_id: i64,
    pub environment_id: String,
    pub generation: u64,
    pub request_id: String,
    pub api_token_id: i64,
}

pub const TUI_V2_STATUS_PROTOCOL: u8 = 1;
pub const TUI_GATEWAY_ID_HEADER: &str = "x-v3-tui-message-id-mode";
pub const TUI_CAPTURE: &str = "x-v3-tui-http-capture";
pub const TUI_BODY_SOURCE: &str = "x-v3-tui-body-source";
pub const TUI_PARTIAL_USAGE: &str = "x-v3-tui-partial-usage";
pub const TUI_OPENING_USAGE_PLACEHOLDER: &str = "x-v3-tui-opening-usage-placeholder";
pub const TUI_CLI_VERSION: &str = "x-v3-tui-cli-version";
pub const TUI_SESSION_ORIGIN: &str = "x-v3-tui-session-origin";
pub const TUI_INSTRUCTION_LOCATION: &str = "x-v3-tui-instruction-location";
pub const TUI_FINAL_CAPTURE: &str = "x-v3-tui-final-capture";
pub const TUI_INGRESS_CAPTURE: &str = "x-v3-tui-ingress-capture";
pub const TUI_CLI_SUBMISSION: &str = "x-v3-tui-cli-submission";
pub const TUI_UPSTREAM_SESSION: &str = "x-v3-tui-upstream-session";
pub const TUI_UPSTREAM_BOUND: &str = "x-v3-tui-upstream-bound";
pub const TUI_TITLE_SESSION_MAPPING: &str = "x-v3-tui-title-session-mapping";
pub const TUI_PROMPT_SUGGESTION: &str = "x-v3-tui-prompt-suggestion";
pub const TUI_MANAGED_OAUTH: &str = "x-v3-tui-managed-oauth";
pub const TUI_SYSTEM_PROMPT_POLICY: &str = "x-v3-tui-system-prompt-policy";
pub const TUI_SUBAGENT_PROMPT: &str = "x-v3-tui-subagent-prompt";
pub const TUI_MODEL_HEADER_POLICY: &str = "x-v3-tui-model-header-policy";
pub const TUI_MODEL_ACCEPT_OMITTED: &str = "x-v3-tui-model-accept-omitted";
pub const TUI_OAUTH_FILE: &str = "x-v3-tui-oauth-file";
pub const TUI_DIRECT_HTTPS: &str = "x-v3-tui-direct-https";
pub const TUI_DIRECT_UNAVAILABLE: &str = "tui_direct_unavailable";
pub const TUI_ACCOUNT_EXPIRY: &str = "x-v3-tui-account-expiry";
pub const TUI_ACCOUNT_MODEL: &str = "x-v3-tui-account-model";
pub const TUI_SIGNATURE_REPAIR: &str = "x-v3-tui-signature-repair";
pub const TUI_REPAIR_ATTEMPT: &str = "x-v3-tui-repair-attempt";
pub const TUI_ERROR_SOURCE: &str = "x-v3-tui-error-source";
pub const TUI_CLI_INPUT_GUARD: &str = "tui_cli_input_guard";
pub const TUI_SENDER_CONFIG: &str = "tui_sender_config";
pub const TUI_PREPARE_LEDGER: &str = "tui_prepare_ledger";
pub const TUI_PREPARE_BIND: &str = "tui_prepare_bind";
pub const TUI_PREPARE_EXCHANGE: &str = "tui_prepare_exchange";
pub const TUI_PREPARE_POOL_PROTOCOL: &str = "tui_prepare_pool_protocol";
pub const TUI_SEND_CLAIM: &str = "tui_send_claim";
pub const TUI_SUBMISSION_LEDGER: &str = "tui_submission_ledger";
pub const TUI_WORKSPACE_BIND: &str = "tui_workspace_bind";
pub const TUI_JSON_PROJECTION_V1: &str = "gateway-json-v1";
pub const TUI_SSE_PROJECTION_HEADER: &str = "x-v3-tui-sse-projection";
pub const TUI_SSE_PROJECTION_V1: &str = "gateway-sse-v1";

pub const META_HEADER: &str = "x-v3-request";
pub const ERROR_HEADER: &str = "x-v3-transport-error";
pub const AGY_TUI_PREVIOUS_HEADER: &str = "x-v3-agy-tui-previous-attempt";
pub const AGY_TUI_REVISION_HEADER: &str = "x-v3-agy-tui-previous-revision";
pub const AGY_TUI_SESSION_HEADER: &str = "x-v3-agy-tui-session";
pub const AGY_TUI_SHADOW_HEADER: &str = "x-v3-agy-tui-shadow-session";
pub const AGY_TUI_TOOL_HISTORY_VERIFIED_HEADER: &str = "x-v3-agy-tui-tool-history-verified";
pub const AGY_MESSAGES_HISTORY_HEADER: &str = "x-v3-agy-messages-history";
pub const AGY_TUI_PROJECTION_HEADER: &str = "x-v3-agy-tui-projection";
pub const AGY_NATIVE_DEFAULTS_HEADER: &str = "x-v3-agy-native-defaults";
pub const AGY_CLIENT_EXTENSION_HEADER: &str = "x-v3-agy-client-extension-offset";
pub const AGY_TUI_CLIENT_CWD_HEADER: &str = "x-v3-agy-tui-client-cwd";
pub const AGY_CLIENT_CWD_MAX_BYTES: usize = 4096;

pub const NODE_RELAY_PREFIX: &str = "/cluster-transports/v2/";
pub const INTERNAL_BODY_ENCODING_HEADER: &str = "x-v3-body-encoding";
pub const SENDER_BODY_LIMIT: usize = 128 * 1024 * 1024;
pub const REMOTE_BODY_ZSTD_THRESHOLD: usize = 256 * 1024;
pub const REMOTE_BODY_ZSTD_LEVEL: i32 = 3;
/// 私有请求最多持有的单调执行预算。
pub const REQUEST_BUDGET_MS: u64 = 120_000;
/// 绑定校验允许的跨进程墙钟偏差。
pub const CLOCK_SKEW_MS: u64 = 5_000;

pub const TUI_RECEIPT_PROBE_HEADER: &str = "x-v3-tui-receipt-probe";
pub const TUI_READINESS_DEADLINE_HEADER: &str = "x-v3-tui-readiness-deadline-ms";

pub const TUI_BODY_POLICY: &str = "x-v3-tui-body-policy";
pub const TUI_PERMISSION_CLASSIFIER: &str = "x-v3-tui-permission-classifier";
pub const TUI_CLI_PREFERENCE: &str = "x-v3-tui-preferred-cli";
pub const TUI_PRESSURE_RECLAIM: &str = "x-v3-tui-pressure-reclaim-secs";
pub const TUI_INPUT_POLICY: &str = "x-v3-tui-input-policy";
pub const TUI_INPUT_FORMAT: &str = "x-v3-tui-input-format";
pub const TUI_PREPARE_REASON: &str = "x-v3-tui-prepare-reason";
pub const TUI_PREPARE_DETAIL: &str = "x-v3-tui-prepare-detail";
pub const TUI_OAUTH_FILE_LIMIT: usize = 8192;

/// 返回当前 Unix 毫秒，用于私有请求的同一时钟截止。@return UTC 毫秒。
pub fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

/// 核对原生上游会话 UUID，接受十六进制大小写并保留原写法。
/// @param value 已认证来源的会话值。@return 是否为 36 位连字符 UUID。
pub fn tui_session_uuid(value: &str) -> bool {
    value.len() == 36 && Uuid::parse_str(value).is_ok()
}

/// 限制私有 V2 帧的 Bearer 令牌格式。@param token 账号凭据。@return 是否可安全编码。
pub fn valid_tui_account_token(token: &str) -> bool {
    !token.is_empty()
        && token.len() <= 2048
        && token
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"-._~+/=".contains(&byte))
}

/// 生成仅供已协商的 sender 使用的凭据头。@param token 账号 AT。@return 标记为敏感的私有头。
pub fn tui_account_token_header(token: &str) -> Result<HeaderValue, AppError> {
    let invalid = || AppError::ServiceUnavailable("V2 账号凭据格式无效".into());
    if !valid_tui_account_token(token) {
        return Err(invalid());
    }
    let mut header = HeaderValue::from_str(token).map_err(|_| invalid())?;
    header.set_sensitive(true);
    Ok(header)
}

/// 按同一次账号读取冻结的完整 V2 OAuth 凭据，仅供已认证的账号发送链使用。
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct TuiOAuthFile {
    pub access_token: String,
    pub refresh_token: String,
    pub expires_at: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub subscription_type: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub rate_limit_tier: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub profile: Option<Map<String, Value>>,
}

impl TuiOAuthFile {
    /// 校验本轮快照可以交付。@return 令牌与实际到期时间有效。
    pub fn valid(&self) -> bool {
        self.valid_format() && self.expires_at > now_ms()
    }

    /// 在发送器边界验证线协议结构。@return 凭据字段和毫秒时间均可读取。
    pub fn valid_format(&self) -> bool {
        valid_tui_account_token(&self.access_token)
            && valid_tui_account_token(&self.refresh_token)
            && self.expires_at > 0
            && self
                .subscription_type
                .as_ref()
                .is_none_or(|value| !value.is_empty())
            && self
                .rate_limit_tier
                .as_ref()
                .is_none_or(|value| !value.is_empty())
            && self.profile.as_ref().is_none_or(|profile| {
                !["accessToken", "refreshToken", "expiresAt"]
                    .iter()
                    .any(|key| profile.contains_key(*key))
                    && profile.get("scopes").is_none_or(|scopes| {
                        scopes.as_array().is_some_and(|scopes| {
                            scopes
                                .iter()
                                .all(|value| value.as_str().is_some_and(|scope| !scope.is_empty()))
                        })
                    })
            })
    }

    /// 编码协商后的私有提交头。@return 包含完整凭据的敏感头。
    pub fn header(&self) -> Result<HeaderValue, AppError> {
        let invalid = || AppError::ServiceUnavailable("V2 账号凭据无效或已过期".into());
        if !self.valid() {
            return Err(invalid());
        }
        let payload = serde_json::to_vec(self).map_err(|_| invalid())?;
        if payload.len() > TUI_OAUTH_FILE_LIMIT {
            return Err(invalid());
        }
        let mut header = HeaderValue::from_str(&STANDARD.encode(payload)).map_err(|_| invalid())?;
        header.set_sensitive(true);
        Ok(header)
    }
}

/// 核对已鉴权私有链路的 JSON 委托版本。@param headers 私有头。@return 是否启用。
pub fn tui_delegates_json(headers: &HeaderMap) -> bool {
    tui_projection_marker(headers, TUI_GATEWAY_ID_HEADER, TUI_JSON_PROJECTION_V1)
}

/// 核对私有协商标记，重复或未知值不构成委托。
/// @param headers 私有头。@param name 头名。@param expected 协商版本。@return 是否匹配。
pub fn tui_projection_marker(headers: &HeaderMap, name: &str, expected: &str) -> bool {
    let mut values = headers.get_all(name).iter();
    values.next().is_some_and(|value| value == expected) && values.next().is_none()
}

/// 读取已绑定 sender 的单值失败阶段。@param headers 私有响应头。@param permitted 固定阶段列表。@return 已核验阶段。
pub fn tui_failure_stage(headers: &HeaderMap, permitted: &[&'static str]) -> Option<&'static str> {
    permitted
        .iter()
        .copied()
        .find(|stage| tui_projection_marker(headers, TUI_ERROR_SOURCE, stage))
}

/// 构造已发出私有提交但尚未确认回复时使用的公开错误。@return 提交状态未知的错误。
pub fn tui_submission_unknown_error() -> AppError {
    AppError::BadGateway("V2 请求提交状态未知".into())
}

/// 内部响应模式，供公开路由采用正文终态记账。
#[derive(Clone)]
pub struct TuiGatewayIds;

/// 已鉴权直发响应的首帧用量由投影补齐。
#[derive(Clone, Copy)]
pub struct TuiOpeningUsagePlaceholder;

/// 已鉴权事件源在 JSON 投影失败前旁读的实际开场用量，终态始终不完整。
#[derive(Clone)]
pub struct TuiPartialUsage(pub Value);

impl TuiPartialUsage {
    /// 只投影固定数值摘要，忽略与用量无关的扩展。@param value 私有旁读值。@return 安全用量。
    pub fn from_wire(value: &Value) -> Option<Self> {
        let source = value.as_object()?;
        let mut usage = Map::new();
        for key in [
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        ] {
            if let Some(count) = source.get(key).and_then(Value::as_u64) {
                usage.insert(key.into(), count.into());
            }
        }
        if let Some(split) = source.get("cache_creation").and_then(Value::as_object) {
            let mut selected = Map::new();
            for key in ["ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"] {
                if let Some(count) = split.get(key).and_then(Value::as_u64) {
                    selected.insert(key.into(), count.into());
                }
            }
            if !selected.is_empty() {
                usage.insert("cache_creation".into(), Value::Object(selected));
            }
        }
        Some(Self(Value::Object(usage)))
    }

    /// 读取已绑定 sender 的单值私有用量头。@param response 交互来源回包。@return 部分用量证据。
    pub fn from_response(response: &reqwest::Response) -> Option<Self> {
        if response.status() != StatusCode::BAD_GATEWAY
            || !tui_delegates_json(response.headers())
            || !tui_projection_marker(response.headers(), TUI_BODY_SOURCE, "interactive_cli")
        {
            return None;
        }
        let mut values = response.headers().get_all(TUI_PARTIAL_USAGE).iter();
        let raw = values.next()?;
        if values.next().is_some() {
            return None;
        }
        let value: Value = serde_json::from_slice(&STANDARD.decode(raw.as_bytes()).ok()?).ok()?;
        Self::from_wire(&value)
    }
}

/// 校验客户端声明的工作目录是否为无控制字符的绝对路径，绝不用于宿主或容器目录访问。
/// @param text 候选路径。@return Unix/Windows/UNC 绝对路径且无控制字符时为真。
pub fn absolute_client_path(text: &str) -> bool {
    let b = text.as_bytes();
    let drive =
        b.len() >= 3 && b[0].is_ascii_alphabetic() && b[1] == b':' && matches!(b[2], b'/' | b'\\');
    let unc = text
        .strip_prefix(r"\\")
        .and_then(|tail| tail.split_once('\\'))
        .is_some_and(|(server, rest)| {
            !matches!(server, "" | "?" | ".")
                && rest
                    .split('\\')
                    .next()
                    .is_some_and(|share| !share.is_empty())
        });
    (text.starts_with('/') || drive || unc) && !text.chars().any(char::is_control)
}

/// 从独立行 `<cwd>...</cwd>` 标签中提取唯一合法绝对路径。@param text 有边界文本。@return 路径或空。
pub fn cwd_from_cwd_tag(text: &str) -> Option<&str> {
    let mut declarations = text.match_indices("<cwd>");
    let (index, tag) = declarations.next()?;
    let (dir, tail) = text[index + tag.len()..].split_once("</cwd>")?;
    if !text[..index].rsplit('\n').next()?.trim().is_empty()
        || !tail.split('\n').next()?.trim().is_empty()
        || declarations.next().is_some()
    {
        return None;
    }
    let dir = dir.trim();
    absolute_client_path(dir).then_some(dir)
}

/// 编码客户端工作目录供受信任私有头透传。@param cwd 已校验的客户端路径。@return 无填充 base64url 文本。
pub fn encode_agy_client_cwd(cwd: &str) -> String {
    URL_SAFE_NO_PAD.encode(cwd.as_bytes())
}

/// 解码受信任网关传来的客户端工作目录头。@param headers 已鉴权私有请求头。@return 合法目录或空。
pub fn decode_agy_client_cwd(headers: &HeaderMap) -> Option<String> {
    let mut values = headers.get_all(AGY_TUI_CLIENT_CWD_HEADER).iter();
    let raw = values.next()?.to_str().ok()?;
    if values.next().is_some() || raw.is_empty() || raw.len() > AGY_CLIENT_CWD_MAX_BYTES * 2 {
        return None;
    }
    let decoded = URL_SAFE_NO_PAD.decode(raw).ok()?;
    if decoded.is_empty() || decoded.len() > AGY_CLIENT_CWD_MAX_BYTES {
        return None;
    }
    let text = String::from_utf8(decoded).ok()?;
    (!text.chars().any(char::is_control)).then_some(text)
}

/// 读取受信网关传来的唯一会话身份，拒绝重复或冲突的写入权限。
/// @param headers 已鉴权的私有请求头。@return 主会话、只读快照、匿名或格式错误。
pub fn agy_tui_session(headers: &HeaderMap) -> Result<Option<AgySession<'_>>, AppError> {
    let mut session = None;
    for name in [AGY_TUI_SESSION_HEADER, AGY_TUI_SHADOW_HEADER] {
        for value in headers.get_all(name) {
            let key = value.to_str().ok().filter(|id| {
                id.len() == 64
                    && id
                        .bytes()
                        .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
            });
            let Some(key) = key.filter(|_| session.is_none()) else {
                return Err(AppError::BadRequest("AGY TUI 会话身份无效".into()));
            };
            session = Some(if name == AGY_TUI_SESSION_HEADER {
                AgySession::Main(key)
            } else {
                AgySession::Shadow(key)
            });
        }
    }
    Ok(session)
}

/// 核对可信 sender 在原生提交前的拒绝。@param response 绑定的私有响应。
/// @param history_fork 本次是否携带新信封字段。@return 未进入发送边界。
pub fn agy_rejected_before_send(response: &reqwest::Response, history_fork: bool) -> bool {
    response.headers().get(ERROR_HEADER).map_or_else(
        || history_fork && response.status() == StatusCode::UNPROCESSABLE_ENTITY,
        |value| value == "before-send",
    )
}

/// 由调度器登记的单账号传输实例；秘密仅用于服务间鉴权。
#[derive(Clone, Deserialize, Serialize)]
pub struct TransportBinding {
    pub account_id: i64,
    pub environment_id: String,
    pub generation: u64,
    pub endpoint: String,
    pub secret: String,
    #[serde(default)]
    pub release_id: String,
}

/// 请求元信息与原始 body 分开传输，避免重新序列化改变协议字节。
#[derive(Clone, Deserialize, Serialize)]
pub struct PreparedRequest {
    pub account_id: i64,
    pub environment_id: String,
    pub generation: u64,
    pub request_id: String,
    pub deadline_unix_ms: u64,
    pub method: String,
    pub target_url: String,
    pub headers: Vec<(String, String)>,
    pub preserve_header_casing: bool,
    /// 网关冻结的已注册 TLS 标识；历史报文缺字段时保留原内置默认。
    #[serde(default)]
    pub tls_profile: TlsProfileId,
}

/// 账号进程的受限配置；由管理进程原子写入，CLI 用户不可读取。
#[derive(Clone, Deserialize, Serialize)]
pub struct SenderConfig {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub agy: Option<AgySenderConfig>,
    #[serde(default)]
    pub native: Option<NativeSenderConfig>,
    #[serde(default)]
    pub native_capture_dir: Option<String>,
    #[serde(default)]
    pub native_adaptive_prewarm: bool,
    pub binding: TransportBinding,
    pub proxy_url: String,
    pub allowed_origin: String,
    #[serde(default)]
    pub evidence_file: Option<String>,
    #[serde(default)]
    pub quota_identity: String,
}

/// 私有 sender 就绪与绑定核验的失败类别。
#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum TuiV2Unavailable {
    AccountInactive,
    OauthRequired,
    ProxyRequired,
    NotConfigured,
    NotRunning,
    BindingUnverified,
    MessagesToolAndUsageEventsUnavailable,
    ReadinessUnverified,
    ReadinessConfig,
    ReadinessLedger,
    ReadinessSource,
    DirectUnavailable,
}

impl TuiV2Unavailable {
    /// 将受管发送器拒绝映射到公开错误。@return 投递前的不可用原因。
    pub fn into_error(self) -> AppError {
        AppError::ServiceUnavailable(
            match self {
                Self::AccountInactive => "当前账号未启用，无法准备交互 V2",
                Self::OauthRequired => "交互运行时 V2 需要已授权的 OAuth 凭据",
                Self::ProxyRequired => "交互运行时 V2 需要账号代理",
                Self::NotConfigured | Self::NotRunning => "V2 没有已配置并运行的账号发送器",
                Self::BindingUnverified => "V2 账号发送器绑定未通过校验",
                Self::DirectUnavailable => "V2 账号的 CLI 直发未就绪",
                Self::MessagesToolAndUsageEventsUnavailable => {
                    "V2 缺少官方交互终端的完整 Messages 工具和用量事件源"
                }
                Self::ReadinessSource => "V2 的账号交互 CLI 或受管策略未就绪",
                Self::ReadinessUnverified
                | Self::ReadinessConfig
                | Self::ReadinessLedger => "V2 账号发送器就绪状态待核对",
            }
            .into(),
        )
    }

    pub fn readiness_stage(self) -> &'static str {
        match self {
            Self::BindingUnverified => "tui_v2_binding",
            Self::ReadinessConfig => "tui_readiness_config",
            Self::ReadinessLedger => "tui_readiness_ledger",
            Self::ReadinessSource => "tui_readiness_source",
            Self::DirectUnavailable => TUI_DIRECT_UNAVAILABLE,
            _ => "tui_v2_readiness",
        }
    }

    pub fn admission_branch(self) -> &'static str {
        match self {
            Self::NotConfigured => "tui_readiness_not_configured",
            Self::NotRunning => "tui_readiness_not_running",
            Self::MessagesToolAndUsageEventsUnavailable => "tui_readiness_events_unavailable",
            Self::ReadinessUnverified => "tui_readiness_unverified",
            _ => self.readiness_stage(),
        }
    }
}

/// 核对传输绑定基础字段是否完整。@param binding 当前绑定。@return 完整时为 true。
pub fn tui_binding_present(binding: &TransportBinding) -> bool {
    binding.account_id > 0
        && binding.environment_id.len() == 32
        && binding
            .environment_id
            .bytes()
            .all(|byte| byte.is_ascii_hexdigit())
        && binding.generation > 0
        && !binding.release_id.is_empty()
}

/// 构造未配置或无事件源时的 V2 发送器默认状态快照。@param config 发送器配置。@return JSON 状态。
pub fn tui_v2_sender_status(config: &SenderConfig) -> Value {
    let binding = &config.binding;
    let reason = if !tui_binding_present(binding) {
        TuiV2Unavailable::BindingUnverified
    } else if config.agy.is_some() {
        TuiV2Unavailable::NotConfigured
    } else {
        TuiV2Unavailable::MessagesToolAndUsageEventsUnavailable
    };
    json!({"protocol": TUI_V2_STATUS_PROTOCOL, "ready": false, "idle": null,
        "reason": reason, "account_id": binding.account_id, "release_id": binding.release_id})
}

/// 将上游响应头写入账号私有配额证据文件。
pub fn record_headers(
    config: &SenderConfig,
    prepared: &PreparedRequest,
    upstream: &reqwest::Response,
) -> Result<(), AppError> {
    record_response_headers(
        config,
        prepared,
        upstream.status().as_u16(),
        upstream.headers(),
    )
}

/// 将已解析的上游状态与头写入有界滚动的配额证据文件。
pub fn record_response_headers(
    config: &SenderConfig,
    prepared: &PreparedRequest,
    status: u16,
    response_headers: &HeaderMap,
) -> Result<(), AppError> {
    let Some(path) = &config.evidence_file else {
        return Ok(());
    };
    let headers: serde_json::Map<String, serde_json::Value> = response_headers
        .iter()
        .filter(|(name, _)| {
            name.as_str().starts_with("anthropic-ratelimit-unified-")
                || name.as_str() == "retry-after"
        })
        .filter_map(|(name, value)| {
            value
                .to_str()
                .ok()
                .map(|value| (name.to_string(), serde_json::json!(value)))
        })
        .collect();
    let record = serde_json::json!({"source": format!("api:{}:{}", config.binding.environment_id, config.quota_identity),
        "identity": config.quota_identity, "origin": "api", "environment_id": config.binding.environment_id,
        "account_id": config.binding.account_id, "generation": config.binding.generation,
        "request_id": prepared.request_id, "ts": now_ms() as f64 / 1000.0,
        "status": status, "headers": headers});
    let path = Path::new(path);
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)
            .map_err(|_| AppError::Internal("API evidence unavailable".into()))?;
    }
    if fs::metadata(path)
        .map(|value| value.len() >= 16 * 1024 * 1024)
        .unwrap_or(false)
    {
        fs::rename(path, path.with_extension("jsonl.previous"))
            .map_err(|_| AppError::Internal("API evidence rotation unavailable".into()))?;
    }
    let mut options = OpenOptions::new();
    options.create(true).append(true);
    #[cfg(unix)]
    options.mode(0o600);
    let mut file = options
        .open(path)
        .map_err(|_| AppError::Internal("API evidence unavailable".into()))?;
    let mut bytes = serde_json::to_vec(&record)
        .map_err(|_| AppError::Internal("API evidence unavailable".into()))?;
    bytes.push(b'\n');
    file.write_all(&bytes)
        .map_err(|_| AppError::Internal("API evidence unavailable".into()))
}

/// 使用现有客户端发送已经完成改写的请求，不增加重试。
/// @param proxy_url 当前账号的上游代理。@param prepared 冻结元信息。@param body 最终上游字节。@return 上游响应。
pub async fn send_direct(
    proxy_url: &str,
    prepared: &PreparedRequest,
    body: Vec<u8>,
) -> Result<reqwest::Response, AppError> {
    let client = get_request_client_for_profile(proxy_url, prepared.tls_profile)
        .map_err(|_| AppError::BadGateway("upstream request client unavailable".into()))?;
    send_with_client(&client, prepared, body).await
}

/// 使用已创建的 HTTP/TLS 客户端发送冻结请求。
///
/// @param client 已创建的请求客户端。
/// @param prepared 冻结的请求元信息。
/// @param body 最终上游请求体。
/// @return 上游响应；普通转发统一将传输异常映射为未知提交 `BadGateway`。
pub async fn send_with_client(
    client: &Client,
    prepared: &PreparedRequest,
    body: impl Into<RequestBody>,
) -> Result<reqwest::Response, AppError> {
    build_upstream_request(client, prepared, body)?
        .send()
        .await
        .map_err(|_| AppError::BadGateway("upstream submission status unknown".into()))
}

/// 使用禁用重定向的后台客户端发送受限后台请求，区分建连前零字节写出失败与写后未知状态。
///
/// @param client 禁用重定向与空闲连接池的后台 HTTP/TLS 客户端。
/// @param prepared 冻结的请求元信息。
/// @param body 最终上游请求体。
/// @return 上游响应；仅代理/TCP/TLS 建连阶段失败（`is_connect()`）返回 `ServiceUnavailable`，其余维持 `BadGateway`。
pub async fn send_background_with_client(
    client: &Client,
    prepared: &PreparedRequest,
    body: impl Into<RequestBody>,
) -> Result<reqwest::Response, AppError> {
    build_upstream_request(client, prepared, body)?
        .send()
        .await
        .map_err(|err| {
            // 在客户端禁用重定向前提下，hyper-util 的 ErrorKind::Connect 位于 try_send_request 写出任何 HTTP 字节之前。
            if err.is_connect() {
                AppError::ServiceUnavailable("upstream connect failed before submission".into())
            } else {
                AppError::BadGateway("upstream submission status unknown".into())
            }
        })
}

fn build_upstream_request(
    client: &Client,
    prepared: &PreparedRequest,
    body: impl Into<RequestBody>,
) -> Result<reqwest::RequestBuilder, AppError> {
    let method = Method::from_bytes(prepared.method.as_bytes())
        .map_err(|_| AppError::BadRequest("invalid upstream method".into()))?;
    let mut request = client.request(method, &prepared.target_url);
    if prepared.preserve_header_casing {
        request = request.http1_header_casing(
            prepared
                .headers
                .iter()
                .map(|(name, _)| name.as_str())
                .chain(once("Content-Length")),
        );
    }
    for (name, value) in &prepared.headers {
        if name.eq_ignore_ascii_case("authorization") {
            let mut authorization = HeaderValue::from_str(value)
                .map_err(|_| AppError::BadRequest("上游凭据格式无效".into()))?;
            authorization.set_sensitive(true);
            request = request.header(name, authorization);
        } else {
            request = request.header(name, value);
        }
    }
    Ok(request.body(body))
}

/// 解析私有头中的 V2 就绪截止时间。
#[cfg(target_os = "linux")]
pub fn tui_source_deadline(headers: &HeaderMap) -> Result<Option<Instant>, AppError> {
    let mut values = headers.get_all(TUI_READINESS_DEADLINE_HEADER).iter();
    let Some(value) = values.next() else {
        return Ok(None);
    };
    let invalid = || AppError::BadRequest("V2 业务就绪期限无效".into());
    if values.next().is_some() {
        return Err(invalid());
    }
    let expires = value
        .to_str()
        .ok()
        .filter(|value| value.bytes().all(|byte| byte.is_ascii_digit()))
        .and_then(|value| value.parse::<u64>().ok())
        .filter(|value| *value > 0)
        .ok_or_else(invalid)?;
    let remaining = expires
        .checked_sub(now_ms())
        .filter(|value| *value > 0)
        .ok_or(AppError::AdmissionLimited { retry_after: 1 })?;
    Ok(Some(
        Instant::now() + Duration::from_millis(remaining.min(REQUEST_BUDGET_MS)),
    ))
}

/// 只在原 sender 的内部状态请求中使用的会话身份。
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct TuiReceiptProbe {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_group: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub previous_generation: Option<u64>,
    pub principal_id: i64,
    pub session_id: String,
}

impl TuiReceiptProbe {
    /// 从私有状态请求头解析回执探测身份。
    #[cfg(target_os = "linux")]
    pub fn from_headers(headers: &HeaderMap) -> Result<Option<Self>, AppError> {
        let mut values = headers.get_all(TUI_RECEIPT_PROBE_HEADER).iter();
        let Some(value) = values.next() else {
            return Ok(None);
        };
        let invalid = || AppError::BadRequest("V2 回执探测身份无效".into());
        if values.next().is_some() || value.len() > 2304 {
            return Err(invalid());
        }
        let raw = STANDARD.decode(value.as_bytes()).map_err(|_| invalid())?;
        let probe: Self = serde_json::from_slice(&raw).map_err(|_| invalid())?;
        if probe.principal_id <= 0
            || !valid_id(&probe.session_id)
            || probe.tool_group.as_ref().is_some_and(|digest| {
                digest.len() != 64 || !digest.bytes().all(|b| b.is_ascii_hexdigit())
            })
        {
            return Err(invalid());
        }
        Ok(Some(probe))
    }
}

/// 受信 V2 发送器的状态能力与已选内层版本。
#[derive(Debug, Default, PartialEq, Eq)]
pub struct TuiSenderStatus {
    pub idle: bool,
    pub receipt_idle: Option<bool>,
    pub receipt_parked: bool,
    pub agent_summary: bool,
    pub system_prompt_policy: bool,
    pub subagent_prompt: bool,
    pub direct_https: bool,
    pub sender_body_zstd: bool,
    pub cli_version: Option<String>,
}

/// 读取状态帧专用的 CLI 版本字段。@param status 已核验状态帧。@return 已报告的官方版本号。
pub fn tui_status_cli_version(status: &Value) -> Option<String> {
    static VERSION: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"\A[0-9]{1,9}(?:\.[0-9]{1,9}){2}\z").expect("固定 CLI 版本格式")
    });
    status["cli_version"]
        .as_str()
        .filter(|value| VERSION.is_match(value))
        .map(str::to_owned)
}

/// 冻结的账号源正文缓存断点与 thinking 策略。
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct TuiBodyPolicy {
    pub sub2api: bool,
    pub ttl: CacheControlTtlRewrite,
    pub adaptive: bool,
}

impl TuiBodyPolicy {
    /// 冻结账号源的策略。@param layout 管理员断点策略。@param ttl 断点时长。
    /// @param adaptive 当前模型和顶层 thinking 是否命中兼容设置。@return 仅限本轮的决策。
    pub fn new(
        layout: MessageCacheControlRewrite,
        ttl: CacheControlTtlRewrite,
        adaptive: bool,
    ) -> Self {
        Self {
            sub2api: layout == MessageCacheControlRewrite::Sub2api,
            ttl,
            adaptive,
        }
    }
}

/// 核验工具历史分流短码。@param value 私有准备协议的候选值。@return 可记录的固定短码。
pub fn tui_tool_history_detail(value: &str) -> Option<&'static str> {
    const DETAILS: &[&str] = &[
        "rewritten_receipt",
        "interrupted_receipt",
        "install_interrupted_receipt",
        "actor_missing",
        "actor_dead_or_claimed",
        "distinct_receipt",
        "receipt_mismatch",
        "native_mode_mismatch",
        "receipt_plan_mismatch",
        "missing_cold_history",
        "receipt_boundary_mismatch",
    ];
    DETAILS.iter().copied().find(|detail| *detail == value)
}

/// 将受信 V2 准备错误还原为和 V1 一致的状态及错误码。
/// @param reason 源端固定错误码。@return 匹配的公开错误，未知来源值不可披露。
pub fn tui_input_rejection(reason: &str) -> Option<AppError> {
    use StatusCode as S;
    const REASONS: &[(&str, S, &str)] = &[
        ("tool_history_changed", S::CONFLICT, "本次历史需要独立执行"),
        (
            "outstanding_tool",
            S::CONFLICT,
            "该轮已开始交付新的工具。请提交该工具 ID 的执行结果后继续",
        ),
        (
            "recovery_used",
            S::CONFLICT,
            "本轮替代生成已提交，请先核对该次响应",
        ),
        (
            "unrecoverable_tool",
            S::CONFLICT,
            "缺少原工具轮的有效恢复记录，请核对原会话和工具结果",
        ),
        ("invalid_header", S::BAD_REQUEST, "请求头格式不合法"),
        ("duplicate_header", S::BAD_REQUEST, "单值协议请求头重复"),
        ("invalid_model", S::BAD_REQUEST, "model 必须为非空字符串"),
        ("invalid_messages", S::BAD_REQUEST, "messages 必须为非空数组"),
        ("invalid_message", S::BAD_REQUEST, "消息角色无效"),
        ("invalid_content", S::BAD_REQUEST, "消息 content 必须为文本或内容块数组"),
        ("invalid_system", S::BAD_REQUEST, "system 必须为文本或文本块数组"),
        ("invalid_tools", S::BAD_REQUEST, "tools 必须为对象数组"),
        (
            "invalid_web_search",
            S::BAD_REQUEST,
            "WebSearch 需要有效的独立声明、文本查询及搜索约束",
        ),
        ("invalid_max_tokens", S::BAD_REQUEST, "max_tokens 必须为有限数值"),
        ("invalid_temperature", S::BAD_REQUEST, "temperature 必须为有限数值"),
        ("invalid_stream", S::BAD_REQUEST, "stream 必须为布尔值"),
        (
            "invalid_context_management",
            S::BAD_REQUEST,
            "context_management 参数结构不合法",
        ),
        ("invalid_metadata", S::BAD_REQUEST, "metadata 必须含合法的会话信息"),
        (
            "context_conflict",
            S::BAD_REQUEST,
            "metadata 会话与已登记的会话不一致",
        ),
        ("invalid_parameter", S::BAD_REQUEST, "消息参数结构不合法"),
        ("subagent_binding", S::BAD_REQUEST, "V2 子代理不属于本次入口和会话"),
        (
            "unsupported_parameter",
            S::UNPROCESSABLE_ENTITY,
            "当前接口不支持该业务字段或策略",
        ),
        (
            "direct_message_system_unsupported",
            S::UNPROCESSABLE_ENTITY,
            "当前交互 CLI 无法保留消息列表中的 system 指令位置",
        ),
        (
            "direct_error_result_image_unsupported",
            S::UNPROCESSABLE_ENTITY,
            "当前交互 CLI 无法保留错误工具结果中的图片",
        ),
        (
            "direct_current_cache_unsupported",
            S::UNPROCESSABLE_ENTITY,
            "当前交互 CLI 无法保留本轮用户文本的显式缓存断点",
        ),
        (
            "direct_current_image_unsupported",
            S::UNPROCESSABLE_ENTITY,
            "当前交互 CLI 无法原样提交该本轮图片",
        ),
        (
            "direct_signed_history_unsupported",
            S::UNPROCESSABLE_ENTITY,
            "交互 CLI 无法保留该签名历史。请使用已绑定且可核验来源的历史",
        ),
        (
            "direct_input_unsupported",
            S::UNPROCESSABLE_ENTITY,
            "当前交互 CLI 无法完整提交该消息、工具或账号设置组合",
        ),
        (
            "direct_output_format_unsupported",
            S::UNPROCESSABLE_ENTITY,
            "当前交互 CLI 直发无法保留结构化输出格式",
        ),
        (
            "direct_tool_choice_unsupported",
            S::UNPROCESSABLE_ENTITY,
            "当前交互 CLI 直发无法指定单个工具",
        ),
        (
            "direct_required_tool_unsupported",
            S::UNPROCESSABLE_ENTITY,
            "当前交互 CLI 直发无法强制调用至少一个工具",
        ),
        (
            "direct_serial_tools_unsupported",
            S::UNPROCESSABLE_ENTITY,
            "当前交互 CLI 直发无法禁止并行工具调用",
        ),
        (
            "direct_temperature_unsupported",
            S::UNPROCESSABLE_ENTITY,
            "当前交互 CLI 直发无法保留非默认 temperature",
        ),
        ("invalid_native_request", S::UNPROCESSABLE_ENTITY, "原生 CC 正文格式不合法"),
    ];
    REASONS
        .iter()
        .find(|(code, _, _)| *code == reason)
        .map(|&(code, status, message)| AppError::TuiInput {
            code,
            status,
            message,
            detail: None,
        })
}

const TUI_LEGACY_MODEL_HEADERS: &[&str] = &["anthropic-version", "anthropic-beta"];
const TUI_PROTOCOL_HEADERS: &[&str] = &[
    "anthropic-version",
    "anthropic-beta",
    "accept",
    "accept-language",
    "cache-control",
    "anthropic-dangerous-direct-browser-access",
    "x-claude-code-prev-tool-durations",
    "x-claude-code-compaction",
    "x-claude-code-context-compacted",
];

/// 按协商版本选取 Messages 协议头。@param headers HTTP 入站头。
/// @param full_policy 是否使用 V1 的完整协议头规则。@return 可送往账号事件源的选项。
pub fn tui_model_headers(
    headers: &HeaderMap,
    full_policy: bool,
) -> Result<BTreeMap<&'static str, String>, AppError> {
    let fields = if full_policy {
        TUI_PROTOCOL_HEADERS
    } else {
        TUI_LEGACY_MODEL_HEADERS
    };
    let connection = headers.get_all(CONNECTION);
    let connection_fields: Vec<_> = connection
        .iter()
        .flat_map(|value| value.as_bytes().split(|byte| *byte == b','))
        .map(|name| name.trim_ascii())
        .collect();
    let mut options: BTreeMap<_, String> = BTreeMap::new();
    for &name in fields {
        if full_policy
            && connection_fields
                .iter()
                .any(|field| field.eq_ignore_ascii_case(name.as_bytes()))
        {
            continue;
        }
        for raw in headers.get_all(name) {
            let value = if full_policy {
                raw.as_bytes()
                    .trim_ascii()
                    .iter()
                    .copied()
                    .map(char::from)
                    .collect()
            } else {
                raw.to_str()
                    .map_err(|_| AppError::BadRequest("Messages 协议头格式无效".into()))?
                    .trim()
                    .replace('\t', " ")
            };
            match options.get_mut(name) {
                None => {
                    options.insert(name, value);
                }
                Some(previous) if name == "anthropic-beta" => {
                    previous.push(',');
                    previous.push_str(&value);
                }
                Some(previous)
                    if full_policy
                        && matches!(name, "accept" | "accept-language" | "cache-control") =>
                {
                    previous.push_str(", ");
                    previous.push_str(&value);
                }
                Some(_) if full_policy => {
                    return Err(tui_input_rejection("duplicate_header").expect("已登记重复头错误"));
                }
                Some(previous) if *previous == value => {}
                Some(_) => return Err(AppError::BadRequest("Messages 协议版本声明冲突".into())),
            }
        }
    }
    if full_policy
        && options
            .get("anthropic-version")
            .is_some_and(|version| version != "2023-06-01")
    {
        return Err(tui_input_rejection("unsupported_parameter").expect("已登记不支持参数错误"));
    }
    Ok(options)
}

/// 将单值协议头编码为 `HeaderValue`。
pub fn tui_header_value(value: &str) -> Result<HeaderValue, AppError> {
    let invalid = || tui_input_rejection("invalid_header").expect("已登记请求头格式错误");
    if value.is_ascii() {
        return HeaderValue::from_str(value).map_err(|_| invalid());
    }
    let bytes = value
        .chars()
        .map(|character| u8::try_from(u32::from(character)))
        .collect::<Result<Vec<_>, _>>()
        .map_err(|_| invalid())?;
    HeaderValue::from_bytes(&bytes).map_err(|_| invalid())
}

/// 核对私有请求归属、时限和目标，并冻结本次单调截止。
/// @param prepared 冻结元信息。@param config 当前账号绑定。@return 剩余预算的单调截止。
pub fn validate_request(
    prepared: &PreparedRequest,
    config: &SenderConfig,
) -> Result<Instant, AppError> {
    let monotonic_now = Instant::now();
    validate_request_at(prepared, config, now_ms()).map(|budget| monotonic_now + budget)
}

/// 按给定墙钟核对私有请求归属与预算。
pub fn validate_request_at(
    prepared: &PreparedRequest,
    config: &SenderConfig,
    wall_now_ms: u64,
) -> Result<Duration, AppError> {
    validate_request_budget(prepared, config, wall_now_ms, REQUEST_BUDGET_MS)
}

/// 按给定墙钟与协议上限核对私有请求归属、目标与预算。
pub fn validate_request_budget(
    prepared: &PreparedRequest,
    config: &SenderConfig,
    wall_now_ms: u64,
    budget_ms: u64,
) -> Result<Duration, AppError> {
    let url = reqwest::Url::parse(&prepared.target_url)
        .map_err(|_| AppError::BadRequest("invalid upstream URL".into()))?;
    let allowed = reqwest::Url::parse(&config.allowed_origin)
        .map_err(|_| AppError::ServiceUnavailable("invalid allowed origin".into()))?;
    let allowed_path = if config.agy.is_some() {
        url.path() == "/v1internal:streamGenerateContent"
    } else {
        ["/v1/", "/api/"]
            .iter()
            .any(|prefix| url.path().starts_with(prefix))
    };
    if url.origin() != allowed.origin()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.fragment().is_some()
        || !allowed_path
    {
        return Err(AppError::BadRequest(
            "runtime request binding or target mismatch".into(),
        ));
    }
    request_budget(
        &config.binding,
        prepared.account_id,
        &prepared.environment_id,
        prepared.generation,
        &prepared.request_id,
        prepared.deadline_unix_ms,
        wall_now_ms,
        budget_ms,
    )
}

/// 核对绑定、UUID 和原截止。@return 钳制在协议上限内的剩余预算。
pub fn request_budget(
    binding: &TransportBinding,
    account_id: i64,
    environment_id: &str,
    generation: u64,
    request_id: &str,
    deadline_ms: u64,
    wall_now_ms: u64,
    budget_ms: u64,
) -> Result<Duration, AppError> {
    if Uuid::parse_str(request_id).is_err()
        || deadline_ms <= wall_now_ms
        || deadline_ms > wall_now_ms.saturating_add(budget_ms + CLOCK_SKEW_MS)
        || account_id != binding.account_id
        || environment_id != binding.environment_id
        || generation != binding.generation
    {
        return Err(AppError::BadRequest(
            "runtime request binding or target mismatch".into(),
        ));
    }
    Ok(Duration::from_millis(
        (deadline_ms - wall_now_ms).min(budget_ms),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn numeric_projection_drops_secrets_and_keeps_missing_counts_unknown() {
        let value = json!({"input_tokens":37,"output_tokens":-1,"authorization":"synthetic-secret",
            "cache_creation":{"ephemeral_5m_input_tokens":5,"unknown":"synthetic-secret"}});
        assert_eq!(
            TuiPartialUsage::from_wire(&value).unwrap().0,
            json!({"input_tokens":37,"cache_creation":{"ephemeral_5m_input_tokens":5}})
        );
        assert!(TuiPartialUsage::from_wire(&json!(null)).is_none());
        assert_eq!(TuiPartialUsage::from_wire(&json!({})).unwrap().0, json!({}));
    }

    #[test]
    fn agy_shadow_header_is_read_only_and_unambiguous() {
        let mut headers = HeaderMap::new();
        let key = "a".repeat(64);
        let value = HeaderValue::from_str(&key).unwrap();
        assert_eq!(agy_tui_session(&headers).unwrap(), None);
        headers.insert(AGY_TUI_SHADOW_HEADER, HeaderValue::from_static("invalid"));
        assert!(agy_tui_session(&headers).is_err());
        headers.insert(AGY_TUI_SHADOW_HEADER, value.clone());
        assert_eq!(
            agy_tui_session(&headers).unwrap(),
            Some(AgySession::Shadow(&key))
        );
        headers.append(AGY_TUI_SHADOW_HEADER, value.clone());
        assert!(agy_tui_session(&headers).is_err());
        headers.insert(AGY_TUI_SHADOW_HEADER, value.clone());
        headers.insert(AGY_TUI_SESSION_HEADER, value);
        assert!(agy_tui_session(&headers).is_err());
        headers.remove(AGY_TUI_SHADOW_HEADER);
        assert_eq!(
            agy_tui_session(&headers).unwrap(),
            Some(AgySession::Main(&key))
        );
    }

    #[test]
    fn agy_client_cwd_header_roundtrips_utf8_and_rejects_malformed() {
        let mut headers = HeaderMap::new();
        assert_eq!(decode_agy_client_cwd(&headers), None);
        for path in [
            "/root/project/xhgj-ai-workorders",
            "/root/项目/工作区",
            r"C:\Users\开发者\workspace",
        ] {
            headers.insert(
                AGY_TUI_CLIENT_CWD_HEADER,
                HeaderValue::from_str(&encode_agy_client_cwd(path)).unwrap(),
            );
            assert_eq!(decode_agy_client_cwd(&headers).as_deref(), Some(path));
        }
        headers.append(
            AGY_TUI_CLIENT_CWD_HEADER,
            HeaderValue::from_str(&encode_agy_client_cwd("/other")).unwrap(),
        );
        assert_eq!(decode_agy_client_cwd(&headers), None);
        headers.insert(
            AGY_TUI_CLIENT_CWD_HEADER,
            HeaderValue::from_str(&encode_agy_client_cwd("/bad\npath")).unwrap(),
        );
        assert_eq!(decode_agy_client_cwd(&headers), None);
        headers.insert(
            AGY_TUI_CLIENT_CWD_HEADER,
            HeaderValue::from_static("!!!not-base64!!!"),
        );
        assert_eq!(decode_agy_client_cwd(&headers), None);
    }

    #[tokio::test]
    async fn send_background_distinguishes_preconnect_from_post_write_disconnect() {
        use std::net::Ipv4Addr;
        use tokio::io::AsyncReadExt;
        use tokio::net::TcpListener;

        let client = crate::tlsfp::get_background_request_client_for_profile(
            "",
            TlsProfileId::ClaudeCode293,
        )
        .unwrap();

        // 1. 建连阶段未监听端口 -> 必须归类为可安全释放的 ServiceUnavailable (before-send)。
        let closed = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).await.unwrap();
        let closed_port = closed.local_addr().unwrap().port();
        drop(closed);
        let preconnect_req = PreparedRequest {
            account_id: 1,
            environment_id: "a".repeat(32),
            generation: 1,
            request_id: Uuid::new_v4().to_string(),
            deadline_unix_ms: now_ms() + 10_000,
            method: "POST".into(),
            target_url: format!("http://127.0.0.1:{closed_port}/v1/oauth/token"),
            headers: vec![("content-type".into(), "application/json".into())],
            preserve_header_casing: false,
            tls_profile: TlsProfileId::ClaudeCode293,
        };
        let preconnect_err =
            send_background_with_client(&client, &preconnect_req, b"{}".to_vec())
                .await
                .unwrap_err();
        assert!(
            matches!(preconnect_err, AppError::ServiceUnavailable(_)),
            "未监听端口建连失败必须返回 ServiceUnavailable，实际={preconnect_err:?}"
        );

        // 2. 服务端读完请求字节后直接断连（写后断流） -> 必须保守归类为 BadGateway (uncertain)。
        let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = tokio::spawn(async move {
            let (mut stream, _) = listener.accept().await.unwrap();
            let mut buf = [0u8; 1024];
            let n = stream.read(&mut buf).await.unwrap();
            assert!(n > 0, "服务端必须实际收到请求字节后再断连");
            drop(stream);
        });
        let post_write_req = PreparedRequest {
            target_url: format!("http://127.0.0.1:{port}/v1/oauth/token"),
            ..preconnect_req
        };
        let post_write_err = send_background_with_client(
            &client,
            &post_write_req,
            br#"{"grant_type":"refresh_token"}"#.to_vec(),
        )
        .await
        .unwrap_err();
        server.await.unwrap();
        assert!(
            matches!(post_write_err, AppError::BadGateway(_)),
            "写后断连必须保守返回 BadGateway，实际={post_write_err:?}"
        );
    }
}
