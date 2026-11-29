use base64::Engine;
use once_cell::sync::Lazy;
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use std::ops::Range;
use tracing::info;

use crate::error::AppError;
use crate::model::account::Account;
use crate::model::identity::{
    DeviceProfile, device_profile, process_snapshot, process_snapshot_json, request_profile,
};
use crate::service::version_profile::{
    CchProfile, ClaudeCodeProfile, EndpointHeaderProfile, HaikuTitleProfile,
    MCP_PROTOCOL_VERSION, OAUTH_BETA_TOKEN, RequestProfile,
    TelemetryShape, claude_cli_user_agent, claude_code_user_agent,
    exact_profile_for_version, is_event_logging_path, normalize_version, profile_for_version,
};
use crate::store::cache::UpstreamSessionPoolResolve;

/// header wire 大小写映射。
/// Go 的 HTTP 服务器规范化 header，此映射还原 Claude CLI 抓包原始大小写。
static HEADER_WIRE_CASING: Lazy<HashMap<&str, &str>> = Lazy::new(|| {
    let mut m = HashMap::new();
    m.insert("accept", "Accept");
    m.insert("user-agent", "User-Agent");
    m.insert("x-stainless-retry-count", "X-Stainless-Retry-Count");
    m.insert("x-stainless-timeout", "X-Stainless-Timeout");
    m.insert("x-stainless-lang", "X-Stainless-Lang");
    m.insert("x-stainless-package-version", "X-Stainless-Package-Version");
    m.insert("x-stainless-os", "X-Stainless-OS");
    m.insert("x-stainless-arch", "X-Stainless-Arch");
    m.insert("x-stainless-runtime", "X-Stainless-Runtime");
    m.insert("x-stainless-runtime-version", "X-Stainless-Runtime-Version");
    m.insert("x-stainless-helper-method", "x-stainless-helper-method");
    m.insert(
        "anthropic-dangerous-direct-browser-access",
        "anthropic-dangerous-direct-browser-access",
    );
    m.insert("anthropic-version", "anthropic-version");
    m.insert("anthropic-beta", "anthropic-beta");
    m.insert(
        "anthropic-mcp-client-capabilities",
        "anthropic-mcp-client-capabilities",
    );
    m.insert("mcp-protocol-version", "mcp-protocol-version");
    m.insert("x-app", "x-app");
    m.insert("x-service-name", "x-service-name");
    m.insert("anthropic-client-platform", "anthropic-client-platform");
    m.insert("x-organization-uuid", "x-organization-uuid");
    m.insert("content-type", "content-type");
    m.insert("accept-language", "accept-language");
    m.insert("sec-fetch-mode", "sec-fetch-mode");
    m.insert("accept-encoding", "accept-encoding");
    m.insert("authorization", "authorization");
    m.insert("x-claude-code-session-id", "X-Claude-Code-Session-Id");
    m.insert("x-client-request-id", "x-client-request-id");
    m.insert("x-claude-code-agent-id", "x-claude-code-agent-id");
    m.insert(
        "x-claude-code-parent-agent-id",
        "x-claude-code-parent-agent-id",
    );
    m.insert("x-claude-code-agent-type", "x-claude-code-agent-type");
    m.insert("x-claude-code-prompt-id", "x-claude-code-prompt-id");
    m.insert("x-claude-code-request-class", "x-claude-code-request-class");
    m.insert(
        "x-claude-code-prev-tool-durations",
        "x-claude-code-prev-tool-durations",
    );
    m.insert("x-frame-cp", "X-Frame-CP");
    m.insert("x-frame-surface", "X-Frame-Surface");
    m.insert("x-frame-platform", "X-Frame-Platform");
    m.insert("x-frame-client-version", "X-Frame-Client-Version");
    m.insert("x-frame-session-id", "X-Frame-Session-Id");
    m.insert("x-mcp-client-session-id", "X-Mcp-Client-Session-Id");
    m.insert("mcp-method", "mcp-method");
    m.insert("content-length", "content-length");
    m
});

/// 将规范化 key 转换为真实 wire 大小写。
fn resolve_wire_casing(key: &str) -> String {
    let lower = key.to_lowercase();
    if let Some(wk) = HEADER_WIRE_CASING.get(lower.as_str()) {
        wk.to_string()
    } else {
        key.to_string()
    }
}

/// 请求来源类型。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ClientType {
    ClaudeCode,
    API,
}

impl ClientType {
    /// 返回日志中使用的稳定客户端类型名。
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            Self::ClaudeCode => "claude_code",
            Self::API => "api",
        }
    }
}

/// 上游 session 改写上下文。
#[derive(Debug, Clone, Default)]
pub struct UpstreamSessionRewrite {
    /// `/v1/messages` 主请求的 session 改写结果。
    pub message: Option<UpstreamSessionPoolResolve>,
    /// event_logging 等遥测请求的只读 session 映射表。
    pub telemetry_session_map: HashMap<String, String>,
}

const CONTEXT_1M_BETA_TOKEN: &str = "context-1m-2025-08-07";
const FAST_MODE_BETA_TOKEN: &str = "fast-mode-2026-02-01";
// 293 的可选字段仍位于已观察的位置，缺失字段跳过，未知字段按原相对顺序保留。

/// 从逗号分隔的 anthropic-beta header 中剥离指定 token，保留其它 token 和相对顺序。
///
/// 对应 sub2api 的 `stripBetaTokensWithSet`：对非白名单模型默认过滤掉
/// `context-1m-2025-08-07` 这类受控 beta，防止 Sonnet/Haiku 误开 1M 档计费。
pub(crate) fn strip_beta_token(beta: &str, token: &str) -> String {
    beta.split(',')
        .map(|t| t.trim())
        .filter(|t| !t.is_empty() && *t != token)
        .collect::<Vec<_>>()
        .join(",")
}

/// 判断 model_id 是否命中账号配置的 1M 上下文白名单。
///
/// `allow_1m_models` 是逗号分隔的子串列表（大小写不敏感，空段被忽略）。
/// 任一子串在 model_id 中出现即视为命中。全空白名单 → 全部 filter。
pub(crate) fn matches_1m_whitelist(model_id: &str, allow_1m_models: &str) -> bool {
    let m = model_id.to_lowercase();
    allow_1m_models
        .split(',')
        .map(|t| t.trim())
        .filter(|t| !t.is_empty())
        .any(|pat| m.contains(pat.to_lowercase().as_str()))
}

/// 根据账号能力过滤客户端传入的受控 beta token。
///
/// # 参数
///
/// - `beta`: 客户端或已改写请求中的 `anthropic-beta` 值。
/// - `account`: 决定 1M 与 Fast Mode 是否允许透传的账号。
/// - `model_id`: 用于匹配账号 1M 模型白名单的最终模型 ID。
///
/// # 返回
///
/// 过滤后的 beta 值；未被过滤的 token 保持原始相对顺序。
pub(crate) fn filter_account_beta_tokens(beta: &str, account: &Account, model_id: &str) -> String {
    let mut filtered = if matches_1m_whitelist(model_id, &account.allow_1m_models) {
        beta.to_string()
    } else {
        strip_beta_token(beta, CONTEXT_1M_BETA_TOKEN)
    };
    if !account.allow_fast_mode {
        filtered = strip_beta_token(&filtered, FAST_MODE_BETA_TOKEN);
    }
    filtered
}

/// 合并必需的 beta 令牌与客户端传入的 beta 令牌。
pub(crate) fn merge_anthropic_beta(required: &str, incoming: &str) -> String {
    let mut seen = std::collections::HashSet::new();
    let mut tokens = Vec::new();
    for t in required.split(',') {
        let t = t.trim();
        if !t.is_empty() && seen.insert(t.to_string()) {
            tokens.push(t.to_string());
        }
    }
    for t in incoming.split(',') {
        let t = t.trim();
        if !t.is_empty() && seen.insert(t.to_string()) {
            tokens.push(t.to_string());
        }
    }
    tokens.join(",")
}

/// 按抓包顺序把 `context-1m` 插入到 `oauth` 后面。
pub(crate) fn order_context_1m_after_oauth(beta: String) -> String {
    let tokens = beta
        .split(',')
        .map(|t| t.trim())
        .filter(|t| !t.is_empty())
        .collect::<Vec<_>>();
    if !tokens.contains(&CONTEXT_1M_BETA_TOKEN) {
        return tokens.join(",");
    }

    let mut ordered = Vec::with_capacity(tokens.len());
    let mut inserted_context = false;
    for token in tokens
        .iter()
        .copied()
        .filter(|token| *token != CONTEXT_1M_BETA_TOKEN)
    {
        ordered.push(token);
        if token == OAUTH_BETA_TOKEN {
            ordered.push(CONTEXT_1M_BETA_TOKEN);
            inserted_context = true;
        }
    }
    if !inserted_context {
        ordered.push(CONTEXT_1M_BETA_TOKEN);
    }
    ordered.join(",")
}

/// 根据模型返回正确的 anthropic-beta 值。
fn beta_header_for_model(request_profile: &RequestProfile, model_id: &str) -> String {
    request_profile
        .main_model(model_id)
        .map(|profile| profile.message_beta_tokens)
        .or_else(|| {
            request_profile
                .fable_model(model_id)
                .map(|profile| profile.message_beta_tokens)
        })
        .unwrap_or(request_profile.message_beta_tokens)
        .to_string()
}

/// 根据 endpoint 返回当前 Claude Code 画像的必需 beta token。
fn beta_header_for_path(
    request_profile: &RequestProfile,
    path: &str,
    model_id: &str,
    body: &serde_json::Value,
) -> String {
    let safeguard_beta = (path == "/v1/messages")
        .then(|| safeguard_beta_header(request_profile, model_id, body))
        .flatten();
    let beta = if path == "/v1/messages/count_tokens" {
        request_profile.count_tokens_beta_tokens.to_string()
    } else if is_event_logging_path(path)
        || path.starts_with("/api/eval/")
        || path.starts_with("/api/oauth/")
        || path.starts_with("/api/claude_cli/bootstrap")
        || path.starts_with("/api/claude_code_grove")
        || path.starts_with("/api/claude_code_penguin_mode")
    {
        request_profile.oauth_beta_token.to_string()
    } else if path.starts_with("/v1/code/triggers") {
        request_profile.code_triggers_beta_token.to_string()
    } else if path.starts_with("/v1/mcp_servers") {
        request_profile.mcp_servers_beta_token.to_string()
    } else if path.starts_with("/v1/messages") {
        if let Some(beta) = safeguard_beta {
            beta.to_string()
        } else {
            match haiku_request_kind(request_profile, model_id, body) {
                Some(HaikuRequestKind::Probe) => {
                    request_profile.haiku_probe_beta_tokens.to_string()
                }
                Some(HaikuRequestKind::Title) => request_profile
                    .haiku_streaming_title_beta_tokens
                    .to_string(),
                Some(HaikuRequestKind::NonStreamAux) => {
                    request_profile.haiku_non_stream_aux_beta_tokens.to_string()
                }
                Some(HaikuRequestKind::Main) => {
                    if let Some(profile) = request_profile.main_model(model_id) {
                        if body.get("diagnostics").is_none() {
                            request_profile
                                .haiku_main_no_diagnostics_beta_tokens
                                .to_string()
                        } else {
                            profile.message_beta_tokens.to_string()
                        }
                    } else if request_profile.main_models.is_empty() {
                        // 旧画像没有精确主模型表，继续保留已经验证过的 Haiku 族分类行为。
                        if body.get("diagnostics").is_none() {
                            request_profile
                                .haiku_main_no_diagnostics_beta_tokens
                                .to_string()
                        } else {
                            request_profile.haiku_main_beta_tokens.to_string()
                        }
                    } else {
                        beta_header_for_model(request_profile, model_id)
                    }
                }
                None => beta_header_for_model(request_profile, model_id),
            }
        }
    } else {
        beta_header_for_model(request_profile, model_id)
    };
    if safeguard_beta.is_none()
        && path == "/v1/messages"
        && body.get("fallbacks").is_some_and(|value| !value.is_null())
        && !request_profile.message_fallback_beta_tokens.is_empty()
    {
        let fallback_beta = request_profile.message_fallback_beta_tokens.join(",");
        order_message_fallback_beta_tokens(
            merge_anthropic_beta(&beta, &fallback_beta),
            request_profile.message_fallback_beta_tokens,
        )
    } else {
        beta
    }
}

fn has_dangerous_tool_use_safeguard(body: &serde_json::Value) -> bool {
    body.get("safeguards")
        .and_then(serde_json::Value::as_array)
        .is_some_and(|safeguards| {
            safeguards.iter().any(|safeguard| {
                safeguard.get("type").and_then(serde_json::Value::as_str)
                    == Some("dangerous_tool_use")
            })
        })
}

fn safeguard_beta_header<'a>(
    request_profile: &'a RequestProfile,
    model_id: &str,
    body: &serde_json::Value,
) -> Option<&'a str> {
    has_dangerous_tool_use_safeguard(body)
        .then(|| request_profile.safeguard_model(model_id))
        .flatten()
        .map(|profile| profile.message_beta_tokens)
}

fn order_message_fallback_beta_tokens(beta: String, fallback_tokens: &[&str]) -> String {
    let tokens = beta
        .split(',')
        .map(str::trim)
        .filter(|token| !token.is_empty())
        .collect::<Vec<_>>();
    let mut ordered = tokens
        .iter()
        .copied()
        .filter(|token| !fallback_tokens.contains(token))
        .collect::<Vec<_>>();
    let insert_at = ordered
        .iter()
        .position(|token| *token == "thinking-binding-controls-2026-08-01")
        .or_else(|| {
            ordered
                .iter()
                .position(|token| *token == "extended-cache-ttl-2025-04-11")
        })
        .unwrap_or(ordered.len());
    // fallback token 的相对位置属于 wire 指纹，固定插在 thinking-binding/缓存 token 前。
    ordered.splice(insert_at..insert_at, fallback_tokens.iter().copied());
    ordered.join(",")
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum HaikuRequestKind {
    Probe,
    Title,
    Main,
    NonStreamAux,
}

fn haiku_request_kind(
    request_profile: &RequestProfile,
    model_id: &str,
    body: &serde_json::Value,
) -> Option<HaikuRequestKind> {
    if !model_id.to_ascii_lowercase().contains("haiku") {
        return None;
    }
    let max_tokens = body.get("max_tokens").and_then(|v| v.as_u64()).unwrap_or(0);
    if tools_are_empty(body) && max_tokens == 1 && !is_streaming_messages_body(body) {
        return Some(HaikuRequestKind::Probe);
    }
    if request_profile.haiku_title_profile == HaikuTitleProfile::Legacy
        && tools_are_empty(body)
        && max_tokens == 32_000
        && (is_structured_haiku_title_request(body) || has_title_prompt_marker(body))
    {
        return Some(HaikuRequestKind::Title);
    }
    if request_profile.haiku_title_profile == HaikuTitleProfile::ClaudeCode21293
        && is_structured_haiku_title_request_for_profile(body, request_profile)
    {
        return Some(HaikuRequestKind::Title);
    }
    if tools_are_empty(body) && max_tokens == 1_024 && !is_streaming_messages_body(body) {
        return Some(HaikuRequestKind::NonStreamAux);
    }
    Some(HaikuRequestKind::Main)
}

fn requires_exact_beta_profile(
    request_profile: &RequestProfile,
    path: &str,
    model_id: &str,
    body: &serde_json::Value,
) -> bool {
    path.starts_with("/v1/messages")
        && (safeguard_beta_header(request_profile, model_id, body).is_some()
            || matches!(
                haiku_request_kind(request_profile, model_id, body),
                Some(HaikuRequestKind::Probe | HaikuRequestKind::Title)
            ))
}

/// 仅保留标题抓包已确认的可选 token，避免把父模型的整套 beta 合入辅助请求。
fn title_beta_header(request_profile: &RequestProfile, incoming_beta: &str) -> String {
    let incoming = incoming_beta
        .split(',')
        .map(str::trim)
        .collect::<HashSet<_>>();
    let mut tokens = request_profile
        .haiku_streaming_title_beta_tokens
        .split(',')
        .collect::<Vec<_>>();
    let index = tokens
        .iter()
        .position(|token| *token == "cache-diagnosis-2026-04-07")
        .unwrap_or(tokens.len());
    tokens.splice(
        index..index,
        request_profile
            .haiku_title_optional_beta_tokens
            .iter()
            .copied()
            .filter(|token| incoming.contains(token)),
    );
    tokens.join(",")
}

/// 2.1.280 抓包已验证的非遥测后台端点。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum BusinessEndpoint {
    Frame,
    Mcp,
    OrganizationResource,
}

/// 精确匹配路径段，避免把同前缀的新接口误套为不带 beta 的画像。
fn business_endpoint(path: &str) -> Option<BusinessEndpoint> {
    let parts: Vec<_> = path.split('/').collect();
    match parts.as_slice() {
        ["", "api", "frame", "contract", "latest"] => Some(BusinessEndpoint::Frame),
        ["", "v1", "mcp", id] if !id.is_empty() => Some(BusinessEndpoint::Mcp),
        ["", "api", "organizations", id, "model_selector", "cc"] if !id.is_empty() => {
            Some(BusinessEndpoint::OrganizationResource)
        }
        ["", "api", "oauth", "organizations", id, "marketplaces"]
        | [
            "",
            "api",
            "oauth",
            "organizations",
            id,
            "plugins",
            "list-plugins",
        ]
        | [
            "",
            "api",
            "oauth",
            "organizations",
            id,
            "skills",
            "list-skills",
        ] if !id.is_empty() => Some(BusinessEndpoint::OrganizationResource),
        [
            "",
            "api",
            "oauth",
            "organizations",
            id,
            "skills",
            skill,
            "download",
        ] if !id.is_empty() && !skill.is_empty() => Some(BusinessEndpoint::OrganizationResource),
        _ => None,
    }
}

/// 按已验证的路径段选择后台 UA/beta；不把相似或新增路径自动纳入画像。
fn auxiliary_endpoint_headers(
    profile: &ClaudeCodeProfile,
    path: &str,
) -> Option<(String, Option<&'static str>)> {
    if profile.endpoints.header_profile == EndpointHeaderProfile::Legacy {
        return None;
    }
    let version = profile.identity.version;
    if profile.endpoints.header_profile == EndpointHeaderProfile::ClaudeCode21293 {
        // 仅扩展本轮采到的端点，不将旧版其它后台路径推断为 293 的新合同。
        return match path {
            "/api/hello" => Some((profile.telemetry.growthbook_user_agent.to_string(), None)),
            "/api/claude_code_grove" => Some((
                claude_cli_user_agent(version),
                Some(profile.request.oauth_beta_token),
            )),
            "/api/claude_code_penguin_mode" | "/api/claude_cli/bootstrap" => Some((
                claude_code_user_agent(version),
                Some(profile.request.oauth_beta_token),
            )),
            "/v1/mcp_servers" => Some((
                claude_code_user_agent(version),
                Some(profile.request.mcp_servers_beta_token),
            )),
            _ if path.starts_with("/api/eval/") => Some((
                claude_code_user_agent(version),
                Some(profile.request.oauth_beta_token),
            )),
            _ => None,
        };
    }
    if profile.endpoints.header_profile == EndpointHeaderProfile::ClaudeCode21280 {
        match business_endpoint(path) {
            Some(BusinessEndpoint::Frame) => {
                return Some((
                    claude_cli_user_agent(version),
                    Some(profile.request.oauth_beta_token),
                ));
            }
            Some(BusinessEndpoint::Mcp) => {
                return Some((format!("{} (cli)", claude_code_user_agent(version)), None));
            }
            Some(BusinessEndpoint::OrganizationResource) => {
                return Some((claude_cli_user_agent(version), None));
            }
            None => {}
        }
    }
    let code_suffix = path
        .strip_prefix("/v1/code/sessions/")
        .and_then(|rest| rest.split_once('/'))
        .filter(|(session_id, _)| !session_id.is_empty())
        .map(|(_, suffix)| suffix);
    if code_suffix == Some("client/presence") {
        return Some(("axios/1.15.2".to_string(), None));
    }
    if path == "/v1/code/sessions"
        || matches!(
            code_suffix,
            Some(
                "bridge"
                    | "worker"
                    | "worker/events"
                    | "worker/events/stream"
                    | "worker/internal-events"
                    | "worker/heartbeat"
            )
        )
    {
        return Some((claude_code_user_agent(version), None));
    }
    if let Some(rest) = path.strip_prefix("/v1/sessions/") {
        let (session_id, suffix) = rest.split_once('/').unwrap_or((rest, ""));
        if !session_id.is_empty() && (rest == session_id || suffix == "archive") {
            return Some((claude_code_user_agent(version), Some("ccr-byoc-2025-07-29")));
        }
    }
    match path {
        "/api/claude_code/notification/preferences" => Some((
            claude_cli_user_agent(version),
            Some(profile.request.oauth_beta_token),
        )),
        "/v1/ultrareview/quota" => Some((claude_cli_user_agent(version), None)),
        _ => None,
    }
}

fn is_streaming_messages_body(body: &serde_json::Value) -> bool {
    body.get("stream")
        .and_then(|stream| stream.as_bool())
        .unwrap_or(false)
}

fn has_title_prompt_marker(body: &serde_json::Value) -> bool {
    text_values(body).iter().any(|text| {
        text.contains("Generate a concise, sentence-case title")
            || text.contains("Please write a 5-10 word title for the following conversation:")
            || text.contains("extract a 2-3 word title")
    })
}

/// 判断请求是否为当前 Claude Code 画像使用的结构化 Haiku 标题请求。
///
/// @param body `/v1/messages` JSON 请求体。
/// @return 同时命中 Haiku、流式、空 tools、disabled thinking 和 title schema 时返回 true。
pub(crate) fn is_structured_haiku_title_request(body: &serde_json::Value) -> bool {
    let is_haiku = body
        .get("model")
        .and_then(|model| model.as_str())
        .map(|model| model.to_ascii_lowercase().contains("haiku"))
        .unwrap_or(false);
    let thinking_disabled = body
        .pointer("/thinking/type")
        .and_then(|value| value.as_str())
        == Some("disabled");
    is_haiku
        && is_streaming_messages_body(body)
        && tools_are_empty(body)
        && body.get("max_tokens").and_then(|value| value.as_u64()) == Some(32_000)
        && thinking_disabled
        && body
            .pointer("/output_config/format")
            .map(schema_requires_only_title)
            .unwrap_or(false)
}

/// 按请求画像识别标题，保留旧画像的结构和提示词兼容边界。
///
/// @param body 消息请求体。
/// @param request_profile 本次请求冻结的协议画像。
/// @return 命中该版本已验证的结构化标题时返回 true。
pub(crate) fn is_structured_haiku_title_request_for_profile(
    body: &serde_json::Value,
    request_profile: &RequestProfile,
) -> bool {
    match request_profile.haiku_title_profile {
        HaikuTitleProfile::Legacy => is_structured_haiku_title_request(body),
        HaikuTitleProfile::ClaudeCode21293 => {
            body.get("model").and_then(serde_json::Value::as_str) == Some("claude-haiku-5-5")
                && is_streaming_messages_body(body)
                && tools_are_empty(body)
                && body.get("max_tokens").and_then(serde_json::Value::as_u64) == Some(128_000)
                && body.get("thinking").is_none()
                && body
                    .pointer("/output_config/format")
                    .is_some_and(schema_requires_only_title)
        }
    }
}

fn tools_are_empty(body: &serde_json::Value) -> bool {
    body.get("tools")
        .and_then(|tools| tools.as_array())
        .map(|tools| tools.is_empty())
        .unwrap_or(true)
}

fn schema_requires_only_title(value: &serde_json::Value) -> bool {
    match value {
        serde_json::Value::Object(map) => {
            let required_title = map
                .get("required")
                .and_then(|required| required.as_array())
                .map(|required| required.len() == 1 && required[0].as_str() == Some("title"))
                .unwrap_or(false);
            let declares_title = map
                .get("properties")
                .and_then(|properties| properties.as_object())
                .map(|properties| properties.contains_key("title"))
                .unwrap_or(false);
            (required_title && declares_title) || map.values().any(schema_requires_only_title)
        }
        serde_json::Value::Array(items) => items.iter().any(schema_requires_only_title),
        _ => false,
    }
}

fn text_values(value: &serde_json::Value) -> Vec<&str> {
    let mut out = Vec::new();
    collect_text_values(value, &mut out);
    out
}

fn collect_text_values<'a>(value: &'a serde_json::Value, out: &mut Vec<&'a str>) {
    match value {
        serde_json::Value::String(s) => out.push(s),
        serde_json::Value::Array(arr) => {
            for item in arr {
                collect_text_values(item, out);
            }
        }
        serde_json::Value::Object(map) => {
            for value in map.values() {
                collect_text_values(value, out);
            }
        }
        _ => {}
    }
}

/// 判断该 endpoint 是否应该发送 anthropic-beta。
fn requires_anthropic_beta(path: &str) -> bool {
    !path.starts_with("/mcp-registry/") && path != "/"
}

/// 判断该 endpoint 是否应该主动发送 JSON content-type。
///
/// 当前抓包中部分 GET 配置类端点不带 content-type；保留这些差异可以避免
/// “值正确但 header 集合不像真实客户端”的 wire 指纹偏差。
fn requires_json_content_type(path: &str) -> bool {
    !(path == "/"
        || path.starts_with("/mcp-registry/")
        || path.starts_with("/api/oauth/")
        || path.starts_with("/api/claude_code_grove")
        || path.starts_with("/api/claude_code_penguin_mode"))
}

/// 按当前 Claude Code 抓包中的 endpoint wire 顺序组织上游 header。
///
/// 调用方通过请求级 http1_header_casing 将本列表的大小写交给发送层。
///
/// @param path 上游端点路径。
/// @param headers 已完成画像改写的请求头。
/// @return 按抓包大小写和顺序排列的名称与值。
pub fn ordered_anthropic_headers(
    path: &str,
    headers: &HashMap<String, String>,
) -> Vec<(String, String)> {
    let mut ordered = Vec::new();
    let mut used = std::collections::HashSet::<String>::new();

    for name in wire_header_order(path) {
        let lower = name.to_ascii_lowercase();
        if lower == "host" {
            ordered.push(((*name).to_string(), "api.anthropic.com".to_string()));
            used.insert(lower);
            continue;
        }
        if lower == "connection" {
            let value = find_header_value(headers, name)
                .cloned()
                .unwrap_or_else(|| "keep-alive".to_string());
            ordered.push(((*name).to_string(), value));
            used.insert(lower);
            continue;
        }
        if let Some(value) = find_header_value(headers, name) {
            ordered.push(((*name).to_string(), value.clone()));
            used.insert(lower);
        }
    }

    let mut rest = headers
        .iter()
        .filter(|(k, _)| !used.contains(k.to_ascii_lowercase().as_str()))
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect::<Vec<_>>();
    rest.sort_by(|a, b| a.0.to_ascii_lowercase().cmp(&b.0.to_ascii_lowercase()));
    ordered.extend(rest);
    ordered
}

fn find_header_value<'a>(headers: &'a HashMap<String, String>, name: &str) -> Option<&'a String> {
    headers
        .iter()
        .find(|(k, _)| k.eq_ignore_ascii_case(name))
        .map(|(_, v)| v)
}

fn wire_header_order(path: &str) -> &'static [&'static str] {
    if path.starts_with("/v1/messages") {
        &[
            "Accept",
            "Authorization",
            "Content-Type",
            "User-Agent",
            "X-Claude-Code-Session-Id",
            "X-Stainless-Arch",
            "X-Stainless-Lang",
            "X-Stainless-OS",
            "X-Stainless-Package-Version",
            "X-Stainless-Retry-Count",
            "X-Stainless-Runtime",
            "X-Stainless-Runtime-Version",
            "X-Stainless-Timeout",
            "anthropic-beta",
            "anthropic-dangerous-direct-browser-access",
            "anthropic-version",
            "x-app",
            "x-claude-code-prev-tool-durations",
            "x-claude-code-request-class",
            "x-client-request-id",
            "Connection",
            "Host",
            "Accept-Encoding",
        ]
    } else if business_endpoint(path) == Some(BusinessEndpoint::Frame) {
        &[
            "Accept",
            "User-Agent",
            "Authorization",
            "anthropic-beta",
            "X-Frame-CP",
            "X-Frame-Surface",
            "X-Frame-Platform",
            "X-Frame-Client-Version",
            "X-Frame-Session-Id",
            "Accept-Encoding",
            "Host",
            "Connection",
        ]
    } else if business_endpoint(path) == Some(BusinessEndpoint::Mcp) {
        &[
            "Accept",
            "Accept-Encoding",
            "Authorization",
            "Content-Type",
            "User-Agent",
            "X-Mcp-Client-Session-Id",
            "mcp-method",
            "mcp-protocol-version",
            "Connection",
            "Host",
        ]
    } else if business_endpoint(path) == Some(BusinessEndpoint::OrganizationResource) {
        &[
            "Accept",
            "Content-Type",
            "User-Agent",
            "Authorization",
            "anthropic-version",
            "anthropic-client-platform",
            "x-organization-uuid",
            "Accept-Encoding",
            "Host",
            "Connection",
        ]
    } else if path.starts_with("/api/eval/") {
        &[
            "Authorization",
            "Content-Type",
            "anthropic-beta",
            "Connection",
            "User-Agent",
            "Accept",
            "Host",
            "Accept-Encoding",
        ]
    } else if path.starts_with("/api/event_logging/") {
        &[
            "Accept",
            "Accept-Encoding",
            "Authorization",
            "Content-Type",
            "User-Agent",
            "anthropic-beta",
            "x-service-name",
            "Connection",
            "Host",
        ]
    } else if path.starts_with("/api/claude_cli/bootstrap") {
        &[
            "Accept",
            "Accept-Encoding",
            "Authorization",
            "Content-Type",
            "User-Agent",
            "anthropic-beta",
            "Connection",
            "Host",
        ]
    } else if path.starts_with("/mcp-registry/") {
        &[
            "Accept",
            "Accept-Encoding",
            "User-Agent",
            "Connection",
            "Host",
        ]
    } else if path.starts_with("/api/oauth/")
        || path.starts_with("/api/claude_code_grove")
        || path.starts_with("/api/claude_code_penguin_mode")
    {
        &[
            "Accept",
            "Accept-Encoding",
            "Authorization",
            "User-Agent",
            "anthropic-beta",
            "Connection",
            "Host",
        ]
    } else if path.starts_with("/v1/code/triggers") {
        &[
            "Accept",
            "Accept-Encoding",
            "Authorization",
            "Content-Type",
            "User-Agent",
            "anthropic-beta",
            "anthropic-client-platform",
            "anthropic-version",
            "x-organization-uuid",
            "Connection",
            "Host",
        ]
    } else if path.starts_with("/v1/mcp_servers") {
        &[
            "Accept",
            "Accept-Encoding",
            "Authorization",
            "Content-Type",
            "User-Agent",
            "anthropic-beta",
            "anthropic-mcp-client-capabilities",
            "anthropic-version",
            "mcp-protocol-version",
            "Connection",
            "Host",
        ]
    } else {
        &[
            "Accept",
            "Accept-Encoding",
            "Authorization",
            "Content-Type",
            "User-Agent",
            "anthropic-beta",
            "Connection",
            "Host",
        ]
    }
}

/// `thinking.type=disabled` 的兼容改写配置。
///
/// 该配置只处理请求体顶层 `thinking` 参数,不处理历史 assistant thinking block。
/// 历史 block 带 Anthropic 签名,修改内容会造成另一类签名错误,仍交给网关的签名降级重试。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct DisabledThinkingRewrite {
    /// 是否启用 `disabled` 到 `adaptive` 的自动改写。
    pub enabled: bool,
    /// 需要改写的精确模型 ID 列表。
    pub models: Vec<String>,
}

impl DisabledThinkingRewrite {
    /// 判断请求是否需要执行顶层兼容改写，供各发送路径共用精确匹配规则。
    /// @param body 本次实际业务正文。
    /// @return 开关开启、完整模型名命中且顶层类型为disabled时返回true。
    pub(crate) fn should_rewrite(&self, body: &Value) -> bool {
        self.enabled
            && body
                .get("model")
                .and_then(|value| value.as_str())
                .is_some_and(|model| disabled_thinking_model_matches(model, &self.models))
            && body
                .pointer("/thinking/type")
                .and_then(|value| value.as_str())
                == Some("disabled")
    }

    /// 构造关闭状态的配置。
    ///
    /// @return 不改写任何请求的配置。
    pub fn off() -> Self {
        Self::default()
    }
}

/// Anthropic ephemeral cache_control TTL 改写模式。
///
/// 该设置只决定是否覆盖已有 `cache_control.type == "ephemeral"` 的 `ttl`;
/// 不创建新的 `cache_control`,避免无意增加缓存断点。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
pub enum CacheControlTtlRewrite {
    /// 不改写请求体中的 cache_control ttl。
    #[default]
    #[serde(rename = "off")]
    Off,
    /// 将已有 ephemeral cache_control 的 ttl 改写为 5m。
    #[serde(rename = "5m")]
    FiveMinutes,
    /// 将已有 ephemeral cache_control 的 ttl 改写为 1h。
    #[serde(rename = "1h")]
    OneHour,
}

impl CacheControlTtlRewrite {
    /// 从 settings 字符串解析 TTL 改写模式。
    ///
    /// @param raw settings 中保存的原始字符串。
    /// @return 解析成功返回枚举值,非法值返回业务错误。
    pub fn parse(raw: &str) -> Result<Self, AppError> {
        Self::parse_setting("cache_control_ttl_rewrite", raw)
    }

    /// 按具体设置键校验缓存时长。
    /// @param key 提示中的设置键。
    /// @param raw 原始字符串。
    /// @return 解析后的时长或字段错误。
    pub(crate) fn parse_setting(key: &str, raw: &str) -> Result<Self, AppError> {
        match raw.trim() {
            "off" => Ok(Self::Off),
            "5m" => Ok(Self::FiveMinutes),
            "1h" => Ok(Self::OneHour),
            other => Err(AppError::BadRequest(format!(
                "'{key}' 必须是 off、5m 或 1h,当前值: {other}"
            ))),
        }
    }

    /// 返回日志中使用的稳定设置名。
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            Self::Off => "off",
            Self::FiveMinutes => "5m",
            Self::OneHour => "1h",
        }
    }
}

/// Claude Code messages 缓存断点改写模式。
///
/// `Auto` 会使用无状态保守滚动策略,稳定 Claude Code cache prefix 后只在相对稳定的
/// message 边界放置断点。`Rolling` 保留更积极的滚动策略,方便线上对照。
/// `Stateful` 在 `Auto` 基础上按会话保留上一轮实际发送的断点指纹,并避免异常暴涨
/// 请求污染正常主线。`Sub2api` 使用最后一条 message + 倒数第二个 user message
/// 的通用稳定断点策略,用于 API 模式默认策略和 Claude Code 对照实验。旧设置值
/// `stable` / `anchored` 会兼容解析到 `Auto`,避免历史配置继续进入已废弃的实验路径。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub enum MessageCacheControlRewrite {
    /// 保持客户端原始 message cache_control。
    #[default]
    Off,
    /// sub2api 风格的通用稳定尾部断点策略。
    Sub2api,
}

impl MessageCacheControlRewrite {
    /// 解析当前系统设置公开支持的原生消息断点模式。
    /// @param raw 管理接口或存储提供的设置字符串。
    /// @return off或sub2api；废弃及非法模式返回参数错误。
    pub fn parse_setting(raw: &str) -> Result<Self, AppError> {
        match raw {
            "off" => Ok(Self::Off),
            "sub2api" => Ok(Self::Sub2api),
            _ => Err(AppError::BadRequest(
                "message_cache_control_rewrite 必须是 off 或 sub2api".into(),
            )),
        }
    }

    /// 返回日志中使用的稳定设置名。
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            Self::Off => "off",
            Self::Sub2api => "sub2api",
        }
    }

}

/// 处理所有请求的反检测改写。
pub struct Rewriter;

impl Rewriter {
    /// 创建请求体与请求头改写器。
    ///
    /// @return 请求体与请求头改写器实例。
    pub fn new() -> Self {
        Self
    }

    // --- Header 改写 ---

    /// 按所选版本画像改写出站请求头。
    ///
    /// @param headers 客户端请求头。
    /// @param path 不含查询参数的请求路径。
    /// @param account 已选择的上游账号。
    /// @param client_type 客户端类型。
    /// @param model_id 当前请求模型。
    /// @param body_map 改写后的请求体，用于辅助请求分类。
    /// @return 尚未注入上游 Authorization 的请求头。
    pub fn rewrite_headers(
        &self,
        headers: &HashMap<String, String>,
        path: &str,
        account: &Account,
        client_type: ClientType,
        model_id: &str,
        body_map: &serde_json::Value,
    ) -> HashMap<String, String> {
        let profile = device_profile(account);
        let env = &profile.env;
        let version = normalize_version(&env.version);
        let version_profile = profile_for_version(version);
        let business = (version_profile.endpoints.header_profile
            == EndpointHeaderProfile::ClaudeCode21280)
            .then(|| business_endpoint(path))
            .flatten();

        let mut out = HashMap::new();

        if client_type == ClientType::API {
            // API 模式：使用按 endpoint 拆分的当前 Claude Code header profile。
            out.insert("Accept".into(), "application/json".into());
            if requires_anthropic_beta(path) {
                out.insert(
                    "anthropic-beta".into(),
                    beta_header_for_path(&version_profile.request, path, model_id, body_map),
                );
            }
            if requires_json_content_type(path) {
                out.insert("content-type".into(), "application/json".into());
            }
            if path.starts_with("/api/eval/") {
                out.insert("Accept".into(), "*/*".into());
                out.insert(
                    "User-Agent".into(),
                    version_profile.telemetry.growthbook_user_agent.into(),
                );
                out.insert("accept-encoding".into(), "gzip, deflate, br, zstd".into());
            } else if is_event_logging_path(path) {
                out.insert("Accept".into(), "application/json, text/plain, */*".into());
                out.insert("User-Agent".into(), claude_code_user_agent(version));
                out.insert(
                    "accept-encoding".into(),
                    "gzip, compress, deflate, br".into(),
                );
                out.insert("x-service-name".into(), "claude-code".into());
            } else if path.starts_with("/api/claude_code_penguin_mode") {
                out.insert("Accept".into(), "application/json, text/plain, */*".into());
                out.insert("User-Agent".into(), "axios/1.15.2".into());
                out.insert(
                    "accept-encoding".into(),
                    "gzip, compress, deflate, br".into(),
                );
            } else if path.starts_with("/api/claude_cli/bootstrap") {
                out.insert("Accept".into(), "application/json, text/plain, */*".into());
                out.insert("User-Agent".into(), claude_code_user_agent(version));
                out.insert(
                    "accept-encoding".into(),
                    "gzip, compress, deflate, br".into(),
                );
            } else if path.starts_with("/v1/code/triggers") {
                out.insert("Accept".into(), "application/json, text/plain, */*".into());
                out.insert("User-Agent".into(), claude_cli_user_agent(version));
                out.insert("anthropic-version".into(), "2023-06-01".into());
                out.insert("anthropic-client-platform".into(), "claude_code_cli".into());
                if let Some(ref org) = account.organization_uuid {
                    out.insert("x-organization-uuid".into(), org.clone());
                }
                out.insert(
                    "accept-encoding".into(),
                    "gzip, compress, deflate, br".into(),
                );
            } else if path.starts_with("/v1/mcp_servers") {
                out.insert("Accept".into(), "application/json, text/plain, */*".into());
                out.insert("User-Agent".into(), "axios/1.15.2".into());
                out.insert(
                    "anthropic-mcp-client-capabilities".into(),
                    version_profile.endpoints.mcp_client_capabilities().into(),
                );
                out.insert("anthropic-version".into(), "2023-06-01".into());
                out.insert("mcp-protocol-version".into(), MCP_PROTOCOL_VERSION.into());
                out.insert(
                    "accept-encoding".into(),
                    "gzip, compress, deflate, br".into(),
                );
            } else if path.starts_with("/api/")
                || path.starts_with("/mcp-registry/")
                || path.starts_with("/")
            {
                out.insert("Accept".into(), "application/json, text/plain, */*".into());
                out.insert("User-Agent".into(), claude_cli_user_agent(version));
                out.insert(
                    "accept-encoding".into(),
                    "gzip, compress, deflate, br".into(),
                );
            }

            if path.starts_with("/v1/messages") {
                out.insert("Accept".into(), "application/json".into());
                out.insert("User-Agent".into(), claude_cli_user_agent(version));
                out.insert("anthropic-version".into(), "2023-06-01".into());
                out.insert(
                    "anthropic-dangerous-direct-browser-access".into(),
                    "true".into(),
                );
                out.insert("x-app".into(), "cli".into());
                out.insert("accept-encoding".into(), "gzip, deflate, br, zstd".into());
                let stainless_os = stainless_os_from_platform(&env.platform);
                out.insert("X-Stainless-Lang".into(), "js".into());
                out.insert(
                    "X-Stainless-Package-Version".into(),
                    version_profile.identity.stainless_package_version.into(),
                );
                out.insert("X-Stainless-OS".into(), stainless_os.into());
                out.insert("X-Stainless-Arch".into(), env.arch.clone());
                out.insert("X-Stainless-Runtime".into(), "node".into());
                out.insert(
                    "X-Stainless-Runtime-Version".into(),
                    version_profile.identity.stainless_runtime_version.into(),
                );
                out.insert("X-Stainless-Retry-Count".into(), "0".into());
                out.insert("X-Stainless-Timeout".into(), "600".into());

                let request = request_profile(account, extract_session_id_from_body(body_map));
                out.insert("X-Claude-Code-Session-Id".into(), request.session_id);
                out.insert("x-client-request-id".into(), request.client_request_id);
            }
        } else {
            // CC 客户端模式：白名单 + 改写
            let allowed: std::collections::HashSet<&str> = [
                "accept",
                "user-agent",
                "content-type",
                "accept-encoding",
                "accept-language",
                "anthropic-beta",
                "anthropic-version",
                "anthropic-mcp-client-capabilities",
                "mcp-protocol-version",
                "anthropic-dangerous-direct-browser-access",
                "x-app",
                "sec-fetch-mode",
                "x-stainless-retry-count",
                "x-stainless-timeout",
                "x-stainless-lang",
                "x-stainless-package-version",
                "x-stainless-os",
                "x-stainless-arch",
                "x-stainless-runtime",
                "x-stainless-runtime-version",
                "x-stainless-helper-method",
                "x-claude-code-session-id",
                "x-client-request-id",
                "x-service-name",
                "anthropic-client-platform",
                "x-organization-uuid",
            ]
            .into_iter()
            .collect();

            let stainless_os = stainless_os_from_platform(&env.platform);
            for (k, v) in headers {
                let lower = k.to_lowercase();
                let endpoint_header = match lower.as_str() {
                    // 分类和关联字段来自同一原生调用，不能只保留 subagent 标记却丢失其身份。
                    "x-claude-code-request-class"
                    | "x-claude-code-prev-tool-durations"
                    | "x-claude-code-agent-id"
                    | "x-claude-code-parent-agent-id"
                    | "x-claude-code-agent-type"
                    | "x-claude-code-prompt-id" => path == "/v1/messages",
                    "x-frame-cp"
                    | "x-frame-surface"
                    | "x-frame-platform"
                    | "x-frame-client-version"
                    | "x-frame-session-id" => business == Some(BusinessEndpoint::Frame),
                    "x-mcp-client-session-id" | "mcp-method" => {
                        business == Some(BusinessEndpoint::Mcp)
                    }
                    _ => false,
                };
                if !allowed.contains(lower.as_str()) && !endpoint_header {
                    continue;
                }
                let wire_key = resolve_wire_casing(k);
                match lower.as_str() {
                    "x-frame-client-version" => {
                        out.insert(wire_key, version.to_string());
                    }
                    "user-agent" => {
                        let user_agent = if path.starts_with("/api/eval/") {
                            version_profile.telemetry.growthbook_user_agent.to_string()
                        } else if is_event_logging_path(path)
                            || path.starts_with("/api/claude_cli/bootstrap")
                        {
                            claude_code_user_agent(version)
                        } else if path.starts_with("/v1/mcp_servers")
                            || path.starts_with("/api/claude_code_penguin_mode")
                        {
                            "axios/1.15.2".to_string()
                        } else {
                            claude_cli_user_agent(version)
                        };
                        out.insert(wire_key, user_agent);
                    }
                    "x-stainless-package-version" => {
                        out.insert(
                            wire_key,
                            version_profile
                                .identity
                                .stainless_package_version
                                .to_string(),
                        );
                    }
                    "x-stainless-os" => {
                        out.insert(wire_key, stainless_os.to_string());
                    }
                    "x-stainless-arch" => {
                        out.insert(wire_key, env.arch.clone());
                    }
                    "x-stainless-runtime-version" => {
                        out.insert(
                            wire_key,
                            version_profile
                                .identity
                                .stainless_runtime_version
                                .to_string(),
                        );
                    }
                    "x-organization-uuid" => {
                        if let Some(ref org) = account.organization_uuid {
                            out.insert(wire_key, org.clone());
                        }
                    }
                    _ => {
                        out.insert(wire_key, v.clone());
                    }
                }
            }

            if path.starts_with("/v1/messages") {
                out.entry("anthropic-dangerous-direct-browser-access".into())
                    .or_insert_with(|| "true".into());
            }

            // 先按账号能力过滤客户端 beta，再与必需画像合并。Fast Mode 默认禁止，
            // 只有管理员显式放行后才允许透传；1M 继续沿用现有模型白名单。
            let existing_beta = out.get("anthropic-beta").cloned().unwrap_or_default();
            let filtered_existing = filter_account_beta_tokens(&existing_beta, account, model_id);
            if requires_anthropic_beta(path) {
                let mut required_beta =
                    beta_header_for_path(&version_profile.request, path, model_id, body_map);
                if path == "/v1/messages" {
                    if let Some(model) = version_profile.request.main_model(model_id) {
                        // 客户端掌握 feature flag 和会话条件；只保留其显式携带的可选 token。
                        required_beta = required_beta
                            .split(',')
                            .filter(|token| {
                                !model.client_optional_beta_tokens.contains(token)
                                    || (version_profile.endpoints.header_profile
                                        == EndpointHeaderProfile::ClaudeCode21293
                                        && filtered_existing
                                            .split(',')
                                            .any(|incoming| incoming == *token))
                            })
                            .collect::<Vec<_>>()
                            .join(",");
                    }
                }
                let beta = if requires_exact_beta_profile(
                    &version_profile.request,
                    path,
                    model_id,
                    body_map,
                ) {
                    if version_profile.endpoints.header_profile
                        == EndpointHeaderProfile::ClaudeCode21293
                    {
                        let optional = version_profile
                            .request
                            .main_model(model_id)
                            .map(|model| {
                                filtered_existing
                                    .split(',')
                                    .filter(|token| {
                                        model.client_optional_beta_tokens.contains(token)
                                    })
                                    .collect::<Vec<_>>()
                                    .join(",")
                            })
                            .unwrap_or_default();
                        // 精确 safeguard 仍只接受已验证的客户端可选项，1M 先经过账号白名单。
                        order_context_1m_after_oauth(merge_anthropic_beta(
                            &required_beta,
                            &optional,
                        ))
                    } else {
                        required_beta
                    }
                } else {
                    order_context_1m_after_oauth(merge_anthropic_beta(
                        required_beta.as_str(),
                        &filtered_existing,
                    ))
                };
                out.insert("anthropic-beta".into(), beta);
            }
            if is_event_logging_path(path) {
                out.insert("x-service-name".into(), "claude-code".into());
            }
            if path.starts_with("/v1/code/triggers") {
                out.insert("anthropic-client-platform".into(), "claude_code_cli".into());
                if let Some(ref org) = account.organization_uuid {
                    out.insert("x-organization-uuid".into(), org.clone());
                }
            }
            if path.starts_with("/v1/mcp_servers") || path.starts_with("/v1/code/triggers") {
                out.insert("anthropic-version".into(), "2023-06-01".into());
            }
            if path.starts_with("/v1/mcp_servers") {
                out.insert(
                    "anthropic-mcp-client-capabilities".into(),
                    version_profile.endpoints.mcp_client_capabilities().into(),
                );
                out.insert("mcp-protocol-version".into(), MCP_PROTOCOL_VERSION.into());
            }
        }

        // 两种客户端入口共用末端规范化，避免 API 注入和原生客户端合并出现不同结果。
        if path == "/v1/messages"
            && haiku_request_kind(&version_profile.request, model_id, body_map)
                == Some(HaikuRequestKind::Title)
        {
            let incoming_beta = find_header_value(headers, "anthropic-beta")
                .map(String::as_str)
                .unwrap_or_default();
            let filtered_beta = filter_account_beta_tokens(incoming_beta, account, model_id);
            out.insert(
                "anthropic-beta".into(),
                title_beta_header(&version_profile.request, &filtered_beta),
            );
        }
        if let Some((user_agent, beta)) = auxiliary_endpoint_headers(version_profile, path) {
            out.insert("User-Agent".into(), user_agent);
            if let Some(beta) = beta {
                out.insert("anthropic-beta".into(), beta.to_string());
            } else {
                out.remove("anthropic-beta");
            }
        }
        if version_profile.endpoints.header_profile == EndpointHeaderProfile::ClaudeCode21293 {
            match path {
                "/api/hello" => {
                    out.remove("content-type");
                    out.remove("anthropic-version");
                    out.insert("Accept".into(), "*/*".into());
                    out.insert("accept-encoding".into(), "gzip, deflate, br, zstd".into());
                }
                "/api/claude_code_grove" | "/api/claude_code_penguin_mode" => {
                    out.remove("content-type");
                    out.remove("anthropic-version");
                }
                "/api/claude_cli/bootstrap" => {
                    out.insert("content-type".into(), "application/json".into());
                    out.remove("anthropic-version");
                }
                _ => {}
            }
        }
        if client_type == ClientType::API && business == Some(BusinessEndpoint::Frame) {
            // Frame 合同 GET 的原始请求没有 JSON 正文，也没有 Content-Type。
            out.remove("content-type");
        }

        out
    }

    // --- Body 改写 ---

    /// 应用通用 HTTP 端点的身份和遥测映射，保留非 JSON 请求的原始字节。
    /// @param body 逻辑正文。@param path HTTP 路径。@param account 本次请求画像。
    /// @param client_type 调用方类型。@param session_rewrite 已存在的会话映射。
    /// @return 对应端点的逻辑正文。
    pub(crate) fn rewrite_non_generation_body(
        &self,
        body: &[u8],
        path: &str,
        account: &Account,
        client_type: ClientType,
        session_rewrite: &UpstreamSessionRewrite,
    ) -> Vec<u8> {
        let Ok(mut parsed) = serde_json::from_slice(body) else {
            return body.to_vec();
        };
        if is_event_logging_path(path) {
            self.rewrite_event_batch(&mut parsed, account, &session_rewrite.telemetry_session_map);
        } else if path.starts_with("/api/eval/") {
            self.rewrite_growthbook_eval(&mut parsed, account);
        } else {
            self.rewrite_generic_identity(&mut parsed, account);
        }
        if client_type == ClientType::API {
            clean_session_id_from_body(&mut parsed);
        }
        serde_json::to_vec(&parsed).unwrap_or_else(|_| body.to_vec())
    }

    /// 账号禁止 Fast 时删除根级 Fast 申请，并保留其它字段的相对顺序。
    ///
    /// @param body 当前账号待发送的逻辑 JSON 正文。
    /// @param account 已选中的请求账号，决定是否允许 Fast。
    /// @return 只有实际删除根级 `speed: "fast"` 时返回新正文，其它情况返回 None。
    pub(crate) fn filter_account_fast_mode_body(body: &Value, account: &Account) -> Option<Value> {
        if account.allow_fast_mode || body.get("speed").and_then(Value::as_str) != Some("fast") {
            return None;
        }
        let mut filtered = body.as_object()?.clone();
        // 稳定删除避免交换尾键，账号策略不应改变其它字段的 wire 顺序。
        filtered.shift_remove("speed");
        Some(Value::Object(filtered))
    }

    /// 正文策略实际修改后，按请求账号画像刷新最终正文中已有的唯一 billing CCH。
    ///
    /// @param body 三分支完成其它改写后的最终正文。
    /// @param account 已冻结请求画像的账号副本。
    /// @return 刷新已有五位 CCH；无合法唯一目标时保持输入，不生成 billing 或身份块。
    pub(crate) fn refresh_message_body_policy_cch(
        &self,
        body: Vec<u8>,
        account: &Account,
    ) -> Vec<u8> {
        let profile = device_profile(account);
        // Strip 的 identity-only 旁路仍可能保留已有 CCH，不受公开签名重试入口的门禁限制。
        refresh_cch_attestation(body, normalize_version(&profile.env.version))
    }

    // --- 系统提示词改写（仅 CC 客户端模式）---

    // --- 事件日志批量改写 ---

    fn rewrite_event_batch(
        &self,
        body: &mut serde_json::Value,
        account: &Account,
        telemetry_session_map: &HashMap<String, String>,
    ) {
        let profile = device_profile(account);
        let telemetry_shape = profile_for_version(&profile.env.version).telemetry.shape;

        let Some(events) = body.get_mut("events").and_then(|e| e.as_array_mut()) else {
            rewrite_session_fields_recursive(body, telemetry_session_map);
            return;
        };

        let canonical_env = build_event_env_map(&profile, telemetry_shape);

        for event in events.iter_mut() {
            let e = match event.as_object_mut() {
                Some(e) => e,
                None => continue,
            };

            rewrite_event_fields(e, &profile, telemetry_shape, &canonical_env);
            if let Some(event_data) = e.get_mut("event_data").and_then(|v| v.as_object_mut()) {
                rewrite_event_fields(event_data, &profile, telemetry_shape, &canonical_env);
                rewrite_session_fields_in_map(event_data, telemetry_session_map);
            }
            rewrite_session_fields_in_map(e, telemetry_session_map);
        }
        // 部分 event_logging 变体会把 session 字段放在 batch 根级或更深层结构里；
        // 最后做一次全量递归，只替换明确命名的 session 字段，避免遥测绕过池映射。
        rewrite_session_fields_recursive(body, telemetry_session_map);
    }

    // --- GrowthBook remoteEval 改写 (POST /api/eval/{clientKey}) ---

    fn rewrite_growthbook_eval(&self, body: &mut serde_json::Value, account: &Account) {
        let profile = device_profile(account);
        let telemetry_shape = profile_for_version(&profile.env.version).telemetry.shape;
        {
            let attrs = match body.get_mut("attributes").and_then(|a| a.as_object_mut()) {
                Some(a) => a,
                None => return,
            };

            apply_growthbook_attributes(attrs, &profile, telemetry_shape);
        }
        rewrite_growthbook_payload_shape(body, telemetry_shape);
    }

    // --- 通用身份改写 ---

    fn rewrite_generic_identity(&self, body: &mut serde_json::Value, account: &Account) {
        if let Some(obj) = body.as_object_mut() {
            let profile = device_profile(account);
            if obj.contains_key("device_id") {
                obj.insert(
                    "device_id".into(),
                    serde_json::Value::String(profile.device_id),
                );
            }
            if obj.contains_key("email") {
                obj.insert("email".into(), serde_json::Value::String(profile.email));
            }
        }
    }
}

// --- 正则表达式 ---

/// 仅匹配 cc_version 值部分，用于 Rewrite 模式保留 cc_entrypoint。
static BILLING_VERSION_REGEX: Lazy<Regex> =
    Lazy::new(|| Regex::new(r"cc_version=[\d.]+\.[a-f0-9]{3}").unwrap());
static CLAUDE_CODE_BILLING_BLOCK_REGEX: Lazy<Regex> = Lazy::new(|| {
    Regex::new(
        r"^x-anthropic-billing-header: cc_version=[\d.]+\.[a-f0-9]{3}; cc_entrypoint=cli;(?: cch=[a-f0-9]{5};)?$",
    )
    .unwrap()
});
// 用户名只占当前行的文本，不能跨过标签边界或吞掉 CRLF 的回车。

// --- CCH Attestation (xxhash64) ---

const CCH_ATTESTATION_SEED_LEGACY: u64 = 0x6E52736AC806831E;
const CCH_ATTESTATION_SEED_2156: u64 = 0x4D659218E32A3268;
const CCH_PLACEHOLDER: &[u8] = b"cch=00000";
const BILLING_HEADER_PREFIX: &str = "x-anthropic-billing-header:";

/// 对序列化后的 body 字节计算 cch attestation 并原地替换占位符。
/// 算法：xxhash64(body_with_placeholder, seed) 取低 20 bits → 5 位十六进制。
fn compute_cch_attestation(mut body: Vec<u8>, version: &str) -> Vec<u8> {
    if let Some(pos) = find_cch_value(&body)
        && &body[pos..pos + 5] == &CCH_PLACEHOLDER[4..]
    {
        let hash_input = cch_attestation_input(&body, version);
        let hash = xxhash_rust::xxh64::xxh64(&hash_input, cch_attestation_seed(version));
        let cch = format!("{:05x}", hash & 0xFFFFF);
        body[pos..pos + 5].copy_from_slice(cch.as_bytes());
    }
    body
}

/// 刷新根级 billing 的已有校验值。@param body 最终正文。@param version 来源版本。@return 封口后的正文。
pub(super) fn refresh_cch_attestation(mut body: Vec<u8>, version: &str) -> Vec<u8> {
    if let Some(pos) = find_cch_value(&body) {
        body[pos..pos + 5].copy_from_slice(&CCH_PLACEHOLDER[4..]);
        compute_cch_attestation(body, version)
    } else {
        body
    }
}

fn cch_attestation_input(body: &[u8], version: &str) -> Vec<u8> {
    let profile = match normalize_version(version) {
        "2.1.172" => CchProfile::ClaudeCode2172DropFallbacks,
        normalized => match exact_profile_for_version(normalized) {
            Some(profile) => profile.billing.cch_profile,
            None => return body.to_vec(),
        },
    };
    let mut normalized = match profile {
        CchProfile::ClaudeCodeAllModelValues => {
            replace_all_exact_string_field_values(body, "model", b"\"\"")
        }
        _ => replace_top_level_string_value(body, "model", b"\"\""),
    };
    normalized = remove_top_level_field(&normalized, "max_tokens");
    match profile {
        CchProfile::ClaudeCode2172DropFallbacks => remove_top_level_field(&normalized, "fallbacks"),
        CchProfile::ClaudeCodeModelAware {
            preserve_fallback_models,
        } if top_level_string_field(body, "model")
            .as_deref()
            .map(|model| preserve_fallback_models.contains(&model))
            .unwrap_or(false) =>
        {
            normalized
        }
        CchProfile::ClaudeCodeModelAware { .. } => remove_top_level_field(&normalized, "fallbacks"),
        CchProfile::ClaudeCodeAllModelValues => normalized,
    }
}

fn top_level_string_field(body: &[u8], field: &str) -> Option<String> {
    let range = find_top_level_field_value_range(body, field)?;
    serde_json::from_slice(&body[range]).ok()
}

/// 定位以 billing 开头的文本中唯一合法 CCH，后续普通文本不参与归因识别。
fn billing_cch_value_range(text: &str) -> Option<Range<usize>> {
    let billing = text.trim_start_matches([' ', '\t', '\r', '\n']);
    let line_end = billing.find('\n').unwrap_or(billing.len());
    if billing[line_end..]
        .lines()
        .any(|line| line.trim_start().starts_with(BILLING_HEADER_PREFIX))
    {
        return None;
    }
    let fields = billing[..line_end].strip_prefix(BILLING_HEADER_PREFIX)?;
    let mut offset = text.len() - billing.len() + BILLING_HEADER_PREFIX.len();
    let mut has_version = false;
    let mut has_entrypoint = false;
    let mut cch = None;
    // 未知归因字段属于既有透传内容；只按独立字段边界识别 CCH，不限定键集合或顺序。
    for raw_field in fields.split_inclusive(';') {
        let field = raw_field.trim_start_matches([' ', '\t']);
        let field_start = offset + raw_field.len() - field.len();
        offset += raw_field.len();
        let terminated = field.ends_with(';');
        let field = field.strip_suffix(';').unwrap_or(field);
        let Some((key, value)) = field.split_once('=') else {
            if field.trim_end_matches([' ', '\t']) == "cch" {
                return None;
            }
            continue;
        };
        match key.trim_end_matches([' ', '\t']) {
            "cc_version" => {
                has_version |= BILLING_VERSION_REGEX
                    .find(field)
                    .is_some_and(|matched| matched.start() == 0 && matched.end() == field.len());
            }
            "cc_entrypoint" => {
                has_entrypoint |= key == "cc_entrypoint"
                    && !value.is_empty()
                    && !value.chars().any(char::is_whitespace);
            }
            "cch" => {
                if key != "cch"
                    || !terminated
                    || value.len() != 5
                    || !value.bytes().all(|byte| byte.is_ascii_hexdigit())
                    || cch.is_some()
                {
                    return None;
                }
                cch = Some(field_start + 4..field_start + 9);
            }
            _ => {}
        }
    }
    if has_version && has_entrypoint {
        cch
    } else {
        None
    }
}

/// 只扫描根级 system 及直接 text 块，返回五位值在原始 JSON 中的字节下标。
fn find_cch_value(body: &[u8]) -> Option<usize> {
    let system_range = find_unique_json_field_value_range(body, "system").ok()??;
    let system = &body[system_range.clone()];
    let mut text_ranges = Vec::new();
    match system.first()? {
        b'"' => text_ranges.push(system_range),
        b'[' => {
            let mut index = skip_json_ws(system, 1);
            while system.get(index) != Some(&b']') {
                let end = scan_json_value_end(system, index)?;
                if end <= index {
                    return None;
                }
                let block = &system[index..end];
                if block.first() == Some(&b'{') {
                    let kind = find_unique_json_field_value_range(block, "type").ok()?;
                    let text = find_unique_json_field_value_range(block, "text").ok()?;
                    if kind
                        .and_then(|range| parse_json_string_bytes(&block[range]))
                        .as_deref()
                        == Some("text")
                        && let Some(range) = text
                    {
                        let start = system_range.start + index;
                        text_ranges.push(start + range.start..start + range.end);
                    }
                }
                index = skip_json_ws(system, end);
                match system.get(index) {
                    Some(b',') => {
                        index = skip_json_ws(system, index + 1);
                        if system.get(index) == Some(&b']') {
                            return None;
                        }
                    }
                    Some(b']') => break,
                    _ => return None,
                }
            }
        }
        _ => return None,
    }

    let mut target = None;
    for range in text_ranges {
        let raw = &body[range.clone()];
        let text = parse_json_string_bytes(raw)?;
        if !text.trim_start().starts_with(BILLING_HEADER_PREFIX) {
            continue;
        }
        let value = billing_cch_value_range(&text)?;
        let field_start = value.start.checked_sub(4)?;
        let field = &text.as_bytes()[field_start..value.end];
        // 单次映射解码偏移，避免每个同名示例都重新解析整个前缀；字段被转义时仍保守跳过。
        let raw_start = json_string_raw_offset(raw, field_start)?;
        if raw.get(raw_start..raw_start + field.len())? != field {
            return None;
        }
        let raw_position = range.start + raw_start + 4;
        if target.replace(raw_position).is_some() {
            return None;
        }
    }
    target
}

/// 将已通过 JSON 校验的字符串解码字节偏移映射回原始字节，不分配前缀副本。
/// @param raw 包含双引号的原始 JSON 字符串，调用方已完成严格解码校验。
/// @param offset 目标在解码后 UTF-8 字符串中的字节偏移。
/// @return 对应的原始字节下标；偏移位于转义字符内部或越界时返回 None。
fn json_string_raw_offset(raw: &[u8], offset: usize) -> Option<usize> {
    if raw.first() != Some(&b'"') {
        return None;
    }
    let mut raw_offset = 1;
    let mut decoded_offset = 0;
    while decoded_offset < offset {
        match *raw.get(raw_offset)? {
            b'"' => return None,
            b'\\' => match *raw.get(raw_offset + 1)? {
                b'u' => {
                    let unit = raw.get(raw_offset + 2..raw_offset + 6)?.iter().try_fold(
                        0u16,
                        |value, byte| {
                            char::from(*byte)
                                .to_digit(16)
                                .map(|digit| (value << 4) | digit as u16)
                        },
                    )?;
                    if (0xD800..=0xDBFF).contains(&unit) {
                        // 严格 JSON 解码已经验证后续低代理项；整个代理对对应一个四字节字符。
                        raw_offset += 12;
                        decoded_offset += 4;
                    } else {
                        raw_offset += 6;
                        decoded_offset += char::from_u32(u32::from(unit))?.len_utf8();
                    }
                }
                b'"' | b'\\' | b'/' | b'b' | b'f' | b'n' | b'r' | b't' => {
                    raw_offset += 2;
                    decoded_offset += 1;
                }
                _ => return None,
            },
            _ => {
                // 未转义 UTF-8 的原始与解码字节相同，可以逐字节计数。
                raw_offset += 1;
                decoded_offset += 1;
            }
        }
    }
    (decoded_offset == offset && raw_offset < raw.len()).then_some(raw_offset)
}

/// 与 CCH 投影的首字段查找分开，归因定位遇到重复键或无效结构必须停止写入。
fn find_unique_json_field_value_range(
    body: &[u8],
    field: &str,
) -> Result<Option<Range<usize>>, ()> {
    let mut index = skip_json_ws(body, 0);
    if body.get(index) != Some(&b'{') {
        return Err(());
    }
    index = skip_json_ws(body, index + 1);
    let mut found = None;
    loop {
        if body.get(index) == Some(&b'}') {
            return (skip_json_ws(body, index + 1) == body.len())
                .then_some(found)
                .ok_or(());
        }
        let key_end = scan_json_string_end(body, index).ok_or(())?;
        let key = parse_json_string_bytes(&body[index..key_end]).ok_or(())?;
        index = skip_json_ws(body, key_end);
        if body.get(index) != Some(&b':') {
            return Err(());
        }
        let start = skip_json_ws(body, index + 1);
        let end = scan_json_value_end(body, start).ok_or(())?;
        if start == end {
            return Err(());
        }
        if key == field && found.replace(start..end).is_some() {
            return Err(());
        }
        index = skip_json_ws(body, end);
        match body.get(index) {
            Some(b',') => {
                index = skip_json_ws(body, index + 1);
                if body.get(index) == Some(&b'}') {
                    return Err(());
                }
            }
            Some(b'}') => {}
            _ => return Err(()),
        }
    }
}

// --- CCH fingerprint (SHA256) ---


/// 返回指定 Claude Code 版本使用的 CCH attestation seed。
fn cch_attestation_seed(version: &str) -> u64 {
    match normalize_version(version) {
        "2.1.156" | "2.1.169" | "2.1.172" | "2.1.173" | "2.1.185" | "2.1.187" | "2.1.195"
        | "2.1.197" | "2.1.220" | "2.1.257" | "2.1.260" | "2.1.280" | "2.1.293" => {
            CCH_ATTESTATION_SEED_2156
        }
        _ => CCH_ATTESTATION_SEED_LEGACY,
    }
}

fn replace_top_level_string_value(body: &[u8], field: &str, replacement: &[u8]) -> Vec<u8> {
    if let Some(range) = find_top_level_field_value_range(body, field) {
        let mut out = Vec::with_capacity(body.len() - range.len() + replacement.len());
        out.extend_from_slice(&body[..range.start]);
        out.extend_from_slice(replacement);
        out.extend_from_slice(&body[range.end..]);
        out
    } else {
        body.to_vec()
    }
}

fn replace_all_exact_string_field_values(body: &[u8], field: &str, replacement: &[u8]) -> Vec<u8> {
    let exact_key = format!("\"{}\"", field);
    let mut normalized = Vec::with_capacity(body.len());
    let mut copied = 0usize;
    let mut idx = 0usize;
    while idx < body.len() {
        if body[idx] != b'"' {
            idx += 1;
            continue;
        }
        let Some(string_end) = scan_json_string_end(body, idx) else {
            return body.to_vec();
        };
        if &body[idx..string_end] == exact_key.as_bytes() {
            let colon = skip_json_ws(body, string_end);
            if body.get(colon) == Some(&b':') {
                let value_start = skip_json_ws(body, colon + 1);
                if body.get(value_start) == Some(&b'"') {
                    let Some(value_end) = scan_json_string_end(body, value_start) else {
                        return body.to_vec();
                    };
                    // 顺序复制切片，每段原始字节只搬移一次，避免多次替换反复搬移尾部。
                    normalized.extend_from_slice(&body[copied..value_start]);
                    normalized.extend_from_slice(replacement);
                    copied = value_end;
                    idx = value_end;
                    continue;
                }
            }
        }
        idx = string_end;
    }
    normalized.extend_from_slice(&body[copied..]);
    normalized
}

fn remove_top_level_field(body: &[u8], field: &str) -> Vec<u8> {
    if let Some(range) = find_top_level_field_range(body, field) {
        let mut out = Vec::with_capacity(body.len() - range.len());
        out.extend_from_slice(&body[..range.start]);
        out.extend_from_slice(&body[range.end..]);
        out
    } else {
        body.to_vec()
    }
}

fn find_top_level_field_range(body: &[u8], field: &str) -> Option<std::ops::Range<usize>> {
    let found = find_top_level_field_ranges(body, field)?;
    let mut start = found.key_start;
    let mut end = found.value_end;
    let next = skip_json_ws(body, end);
    if next < body.len() && body[next] == b',' {
        end = next + 1;
    } else {
        let mut prev = start;
        while prev > 0 && is_json_ws(body[prev - 1]) {
            prev -= 1;
        }
        if prev > 0 && body[prev - 1] == b',' {
            start = prev - 1;
        }
    }
    Some(start..end)
}

fn find_top_level_field_value_range(body: &[u8], field: &str) -> Option<std::ops::Range<usize>> {
    let found = find_top_level_field_ranges(body, field)?;
    Some(found.value_start..found.value_end)
}

struct TopLevelFieldRanges {
    key_start: usize,
    value_start: usize,
    value_end: usize,
}

fn find_top_level_field_ranges(body: &[u8], field: &str) -> Option<TopLevelFieldRanges> {
    let mut idx = skip_json_ws(body, 0);
    if body.get(idx) != Some(&b'{') {
        return None;
    }
    idx += 1;

    loop {
        idx = skip_json_ws(body, idx);
        match body.get(idx) {
            Some(b'}') | None => return None,
            Some(b',') => {
                idx += 1;
                continue;
            }
            Some(b'"') => {}
            _ => return None,
        }

        let key_start = idx;
        let key_end = scan_json_string_end(body, key_start)?;
        let key = parse_json_string_bytes(&body[key_start..key_end])?;
        idx = skip_json_ws(body, key_end);
        if body.get(idx) != Some(&b':') {
            return None;
        }
        idx = skip_json_ws(body, idx + 1);
        let value_start = idx;
        let value_end = scan_json_value_end(body, value_start)?;
        if key == field {
            return Some(TopLevelFieldRanges {
                key_start,
                value_start,
                value_end,
            });
        }
        idx = skip_json_ws(body, value_end);
        if body.get(idx) == Some(&b',') {
            idx += 1;
        }
    }
}

fn scan_json_string_end(body: &[u8], start: usize) -> Option<usize> {
    if body.get(start) != Some(&b'"') {
        return None;
    }
    let mut idx = start + 1;
    let mut escaped = false;
    while idx < body.len() {
        let byte = body[idx];
        if escaped {
            escaped = false;
        } else if byte == b'\\' {
            escaped = true;
        } else if byte == b'"' {
            return Some(idx + 1);
        }
        idx += 1;
    }
    None
}

fn scan_json_value_end(body: &[u8], start: usize) -> Option<usize> {
    let mut idx = start;
    let mut depth = 0usize;
    let mut in_string = false;
    let mut escaped = false;
    while idx < body.len() {
        let byte = body[idx];
        if in_string {
            if escaped {
                escaped = false;
            } else if byte == b'\\' {
                escaped = true;
            } else if byte == b'"' {
                in_string = false;
            }
            idx += 1;
            continue;
        }
        match byte {
            b'"' => in_string = true,
            b'{' | b'[' => depth += 1,
            b'}' | b']' => {
                if depth == 0 {
                    return Some(idx);
                }
                depth -= 1;
            }
            b',' if depth == 0 => return Some(idx),
            _ => {}
        }
        idx += 1;
    }
    Some(idx)
}

fn parse_json_string_bytes(bytes: &[u8]) -> Option<String> {
    serde_json::from_slice(bytes).ok()
}

fn skip_json_ws(body: &[u8], mut idx: usize) -> usize {
    while idx < body.len() && is_json_ws(body[idx]) {
        idx += 1;
    }
    idx
}

fn is_json_ws(byte: u8) -> bool {
    matches!(byte, b' ' | b'\n' | b'\r' | b'\t')
}

fn build_event_env_map(profile: &DeviceProfile, shape: TelemetryShape) -> serde_json::Value {
    let mut env_obj = crate::model::identity::build_full_env_json(&profile.env);
    if shape == TelemetryShape::ClaudeCode2185 {
        if let Some(map) = env_obj.as_object_mut() {
            map.insert(
                "shell".into(),
                serde_json::Value::String(profile.prompt.shell.clone()),
            );
            map.insert(
                "is_running_with_bun".into(),
                serde_json::Value::Bool(profile.env.is_running_with_bun),
            );
        }
    }
    env_obj
}

/// 收集遥测 payload 中明确的 session 字段值。
///
/// @param body 已解析的 event_logging 请求体。
/// @return 去重后的 session id 列表。
pub fn collect_telemetry_session_ids(body: &serde_json::Value) -> Vec<String> {
    let mut out = Vec::new();
    collect_telemetry_session_ids_inner(body, &mut out);
    out.sort();
    out.dedup();
    out
}

fn collect_telemetry_session_ids_inner(value: &serde_json::Value, out: &mut Vec<String>) {
    match value {
        serde_json::Value::Object(map) => {
            for (key, child) in map {
                if is_explicit_session_field(key) {
                    if let Some(session_id) =
                        child.as_str().filter(|session_id| !session_id.is_empty())
                    {
                        out.push(session_id.to_string());
                    }
                }
                collect_telemetry_session_ids_inner(child, out);
            }
        }
        serde_json::Value::Array(items) => {
            for item in items {
                collect_telemetry_session_ids_inner(item, out);
            }
        }
        _ => {}
    }
}

fn rewrite_session_fields_in_map(
    map: &mut serde_json::Map<String, serde_json::Value>,
    telemetry_session_map: &HashMap<String, String>,
) {
    if telemetry_session_map.is_empty() {
        return;
    }
    for (key, value) in map.iter_mut() {
        if is_explicit_session_field(key) {
            if let Some(current) = value.as_str() {
                if let Some(mapped) = telemetry_session_map.get(current) {
                    *value = serde_json::Value::String(mapped.clone());
                    continue;
                }
            }
        }
        rewrite_session_fields_recursive(value, telemetry_session_map);
    }
}

fn rewrite_session_fields_recursive(
    value: &mut serde_json::Value,
    telemetry_session_map: &HashMap<String, String>,
) {
    match value {
        serde_json::Value::Object(map) => rewrite_session_fields_in_map(map, telemetry_session_map),
        serde_json::Value::Array(items) => {
            for item in items {
                rewrite_session_fields_recursive(item, telemetry_session_map);
            }
        }
        _ => {}
    }
}

fn is_explicit_session_field(key: &str) -> bool {
    let normalized = key.replace(['-', '_'], "").to_ascii_lowercase();
    matches!(normalized.as_str(), "sessionid" | "parentsessionid")
}

/// 改写 event_logging 事件字段，兼容旧顶层结构和 2.1.156 的 event_data 结构。
fn rewrite_event_fields(
    map: &mut serde_json::Map<String, serde_json::Value>,
    profile: &DeviceProfile,
    shape: TelemetryShape,
    canonical_env: &serde_json::Value,
) {
    if map.contains_key("device_id") {
        map.insert(
            "device_id".into(),
            serde_json::Value::String(profile.device_id.clone()),
        );
    }
    if shape == TelemetryShape::ClaudeCode2173 && map.contains_key("email") {
        map.insert(
            "email".into(),
            serde_json::Value::String(profile.email.clone()),
        );
    } else if shape == TelemetryShape::ClaudeCode2185 {
        map.remove("email");
    }

    map.remove("baseUrl");
    map.remove("base_url");
    map.remove("gateway");

    if map.contains_key("account_uuid") {
        map.insert(
            "account_uuid".into(),
            serde_json::Value::String(profile.account_uuid.clone()),
        );
    }
    if map.contains_key("organization_uuid") {
        if let Some(ref org) = profile.organization_uuid {
            map.insert(
                "organization_uuid".into(),
                serde_json::Value::String(org.clone()),
            );
        } else {
            map.remove("organization_uuid");
        }
    }

    if map.contains_key("env") {
        map.insert("env".into(), canonical_env.clone());
    }

    if let Some(p) = map.remove("process") {
        map.insert("process".into(), rewrite_process(&p, profile));
    }

    if let Some(am) = map.get("additional_metadata").and_then(|v| v.as_str()) {
        let rewritten = rewrite_additional_metadata(am);
        map.insert(
            "additional_metadata".into(),
            serde_json::Value::String(rewritten),
        );
    }

    if let Some(ua_str) = map.get("user_attributes").and_then(|v| v.as_str()) {
        let rewritten = rewrite_user_attributes_json_with_profile(ua_str, profile);
        map.insert(
            "user_attributes".into(),
            serde_json::Value::String(rewritten),
        );
    }
}

// --- 进程指纹改写 ---

fn rewrite_process(original: &serde_json::Value, profile: &DeviceProfile) -> serde_json::Value {
    let engine = base64::engine::general_purpose::STANDARD;
    match original {
        serde_json::Value::String(s) => {
            let decoded = match engine.decode(s) {
                Ok(d) => d,
                Err(_) => return original.clone(),
            };
            let mut obj: serde_json::Value = match serde_json::from_slice(&decoded) {
                Ok(v) => v,
                Err(_) => return original.clone(),
            };
            rewrite_process_fields(&mut obj, profile);
            let out = serde_json::to_vec(&obj).unwrap_or_default();
            serde_json::Value::String(engine.encode(&out))
        }
        serde_json::Value::Object(_) => {
            let mut obj = original.clone();
            rewrite_process_fields(&mut obj, profile);
            obj
        }
        _ => original.clone(),
    }
}

fn rewrite_process_fields(obj: &mut serde_json::Value, profile: &DeviceProfile) {
    if let Some(map) = obj.as_object_mut() {
        let uptime = map.get("uptime").and_then(|v| v.as_f64()).unwrap_or(0.0);
        let snapshot = process_snapshot(&profile.process, &profile.device_id, uptime);
        let snapshot_json = process_snapshot_json(&snapshot);
        if profile.process.observation.is_some() {
            // v3 缺失的堆/CPU 数据不可用调用方指标或兼容默认值冒充本容器实测。
            map.clear();
        }
        if let Some(snapshot_map) = snapshot_json.as_object() {
            for (key, value) in snapshot_map {
                map.insert(key.clone(), value.clone());
            }
        }
    }
}

// --- Base64 additional_metadata 改写 ---

fn rewrite_additional_metadata(encoded: &str) -> String {
    let engine = base64::engine::general_purpose::STANDARD;
    let decoded = match engine.decode(encoded) {
        Ok(d) => d,
        Err(_) => return encoded.to_string(),
    };
    let mut obj: serde_json::Value = match serde_json::from_slice(&decoded) {
        Ok(v) => v,
        Err(_) => return encoded.to_string(),
    };
    if let Some(map) = obj.as_object_mut() {
        map.remove("baseUrl");
        map.remove("base_url");
        map.remove("gateway");
    }
    let out = serde_json::to_vec(&obj).unwrap_or_default();
    engine.encode(&out)
}

/// 改写 GrowthBook 实验事件中 user_attributes JSON 字符串内的身份字段。
fn rewrite_user_attributes_json(json_str: &str, account: &Account) -> String {
    let profile = device_profile(account);
    rewrite_user_attributes_json_with_profile(json_str, &profile)
}

/// 改写 GrowthBook 实验事件中 user_attributes JSON 字符串内的身份字段。
fn rewrite_user_attributes_json_with_profile(json_str: &str, profile: &DeviceProfile) -> String {
    let shape = profile_for_version(&profile.env.version).telemetry.shape;
    let mut obj: serde_json::Value = match serde_json::from_str(json_str) {
        Ok(v) => v,
        Err(_) => return json_str.to_string(),
    };
    if let Some(map) = obj.as_object_mut() {
        apply_growthbook_attributes(map, profile, shape);
    }
    serde_json::to_string(&obj).unwrap_or_else(|_| json_str.to_string())
}

/// 对 GrowthBook attributes 补齐当前版本画像中的关键身份字段。
fn apply_growthbook_attributes(
    map: &mut serde_json::Map<String, serde_json::Value>,
    profile: &DeviceProfile,
    shape: TelemetryShape,
) {
    map.insert(
        "id".into(),
        serde_json::Value::String(profile.device_id.clone()),
    );
    map.insert(
        "deviceID".into(),
        serde_json::Value::String(profile.device_id.clone()),
    );
    if shape == TelemetryShape::ClaudeCode2173 {
        map.insert(
            "email".into(),
            serde_json::Value::String(profile.email.clone()),
        );
    } else {
        map.remove("email");
    }
    map.insert(
        "accountUUID".into(),
        serde_json::Value::String(profile.account_uuid.clone()),
    );
    if let Some(ref org) = profile.organization_uuid {
        map.insert(
            "organizationUUID".into(),
            serde_json::Value::String(org.clone()),
        );
    } else {
        map.remove("organizationUUID");
    }
    if let Some(ref sub) = profile.subscription_type {
        map.insert(
            "subscriptionType".into(),
            serde_json::Value::String(sub.clone()),
        );
    }
    map.insert(
        "userType".into(),
        serde_json::Value::String("external".into()),
    );
    if let Some(tier) = profile.effective_rate_limit_tier() {
        map.insert("rateLimitTier".into(), serde_json::Value::String(tier));
    } else {
        map.remove("rateLimitTier");
    }
    map.insert("entrypoint".into(), serde_json::Value::String("cli".into()));
    map.remove("apiBaseUrlHost");

    if !profile.env.platform.is_empty() {
        map.insert(
            "platform".into(),
            serde_json::Value::String(profile.env.platform.clone()),
        );
    }
    if !profile.env.version.is_empty() {
        map.insert(
            "appVersion".into(),
            serde_json::Value::String(profile.env.version.clone()),
        );
    }
}

fn rewrite_growthbook_payload_shape(body: &mut serde_json::Value, shape: TelemetryShape) {
    let Some(map) = body.as_object_mut() else {
        return;
    };
    match shape {
        TelemetryShape::ClaudeCode2173 => {
            map.remove("forcedVariations");
            map.remove("url");
            map.insert("forcedFeatures".into(), serde_json::json!({}));
        }
        TelemetryShape::ClaudeCode2185 => {
            map.insert("forcedVariations".into(), serde_json::json!({}));
            map.insert("forcedFeatures".into(), serde_json::json!([]));
            map.insert("url".into(), serde_json::Value::String(String::new()));
        }
    }
}

/// 移除 system 和消息内容块中的 cache_control。
fn strip_cache_control(body: &mut serde_json::Value) {
    if let Some(sys) = body.get_mut("system").and_then(|s| s.as_array_mut()) {
        for item in sys.iter_mut() {
            if let Some(block) = item.as_object_mut() {
                block.remove("cache_control");
            }
        }
    }
    if let Some(messages) = body.get_mut("messages").and_then(|m| m.as_array_mut()) {
        for msg in messages.iter_mut() {
            if let Some(content) = msg.get_mut("content").and_then(|c| c.as_array_mut()) {
                for item in content.iter_mut() {
                    if let Some(block) = item.as_object_mut() {
                        block.remove("cache_control");
                    }
                }
            }
        }
    }
}


impl Rewriter {

}

/// stateful 会话缓存快照,用于锁外完成选点。
#[derive(Clone)]
struct StatefulCacheSnapshot {
    normal_profile: StatefulRequestProfile,
    normal_anchors: Vec<AnchorRecord>,
    generation: u64,
    confirmed_cache_read_tokens: Option<u64>,
}

/// 需要持久到内存中的断点记录。
#[derive(Clone)]
struct AnchorRecord {
    fingerprint: String,
    prefix_hash: String,
    message_idx: usize,
    block_idx: usize,
    block_type: String,
}

/// 当前请求的结构画像。
#[derive(Clone, Debug, PartialEq, Eq)]
struct StatefulRequestProfile {
    block_count: usize,
    message_count: usize,
    tool_result_count: usize,
    assistant_tool_use_count: usize,
    last_user_text_hash: Option<String>,
    tail_role_type: String,
}

/// 从 Claude Code metadata.user_id 中提取 session_id。
fn extract_claude_code_session_id(body: &serde_json::Value) -> Option<String> {
    let user_id = body
        .get("metadata")
        .and_then(|metadata| metadata.get("user_id"))
        .and_then(|user_id| user_id.as_str())?;

    if let Ok(parsed) = serde_json::from_str::<serde_json::Value>(user_id) {
        if let Some(session_id) = parsed.get("session_id").and_then(|value| value.as_str()) {
            if !session_id.is_empty() {
                return Some(session_id.to_string());
            }
        }
    }

    user_id
        .rfind("_session_")
        .map(|idx| user_id[idx + 9..].to_string())
        .filter(|session_id| !session_id.is_empty())
}

/// 将匹配模型上的顶层 `thinking.type=disabled` 改写为 `adaptive`。
///
/// 这个改写只碰顶层请求参数,用于兼容上游已不接受 disabled thinking 的模型。
/// 历史消息里的 signed thinking block 不在这里处理,避免破坏 Anthropic 签名校验。
/// @param body 本次实际业务正文。
/// @param config 请求冻结的开关和精确模型名单。
/// @return 无；只原地替换命中的顶层类型。
pub(crate) fn rewrite_disabled_thinking_to_adaptive(
    body: &mut serde_json::Value,
    config: &DisabledThinkingRewrite,
) {
    if !config.should_rewrite(body) {
        return;
    }
    let Some(thinking) = body
        .get_mut("thinking")
        .and_then(|value| value.as_object_mut())
    else {
        return;
    };
    thinking.insert("type".into(), serde_json::Value::String("adaptive".into()));
}

/// 判断模型是否命中 `thinking.type=disabled` 兼容改写列表。
fn disabled_thinking_model_matches(model: &str, configured_models: &[String]) -> bool {
    configured_models
        .iter()
        .any(|configured| configured.as_str() == model)
}

/// 移除消息和 system 中的空文本内容块。
pub(crate) fn strip_empty_text_blocks(body: &mut serde_json::Value) {
    fn filter_blocks(blocks: &mut Vec<serde_json::Value>) {
        blocks.retain(|item| {
            if let Some(block) = item.as_object() {
                if block.get("type").and_then(|t| t.as_str()) == Some("text") {
                    let text = block.get("text").and_then(|t| t.as_str()).unwrap_or("");
                    if text.is_empty() {
                        return false;
                    }
                }
            }
            true
        });
        // 递归清理 tool_result 里的嵌套空文本,避免上游拒绝空 block。
        for item in blocks.iter_mut() {
            if let Some(block) = item.as_object_mut() {
                if block.get("type").and_then(|t| t.as_str()) == Some("tool_result") {
                    if let Some(content) = block.get_mut("content").and_then(|c| c.as_array_mut()) {
                        filter_blocks(content);
                    }
                }
            }
        }
    }

    if let Some(sys) = body.get_mut("system").and_then(|s| s.as_array_mut()) {
        filter_blocks(sys);
    }
    if let Some(messages) = body.get_mut("messages").and_then(|m| m.as_array_mut()) {
        for msg in messages.iter_mut() {
            if let Some(content) = msg.get_mut("content").and_then(|c| c.as_array_mut()) {
                filter_blocks(content);
            }
        }
    }
}

/// 从 body 中提取 Claude Code session_id。
///
/// @param body 已解析的请求体。
/// @return 能从 `metadata.user_id` 解析到 session 时返回 session_id。
pub fn extract_session_id_from_body(body: &serde_json::Value) -> Option<String> {
    extract_claude_code_session_id(body)
}

/// 清理 body 中的内部 _session_id 标记。
///
/// @param body 需要清理的请求体。
pub fn clean_session_id_from_body(body: &mut serde_json::Value) {
    if let Some(metadata) = body.get_mut("metadata").and_then(|m| m.as_object_mut()) {
        metadata.remove("_session_id");
    }
}

/// 判断请求来自 Claude Code 还是纯 API。
///
/// @param user_agent 下游请求的 User-Agent。
/// @param path 当前转发的 upstream path。
/// @param body 已解析的请求体。
/// @return 返回识别出的客户端类型。
pub fn detect_client_type(user_agent: &str, path: &str, body: &serde_json::Value) -> ClientType {
    let ua_lower = user_agent.to_lowercase();
    let is_claude_code_ua =
        ua_lower.starts_with("claude-code/") || ua_lower.starts_with("claude-cli/");
    let metadata_diag = claude_code_metadata_user_id_diagnostic(body);
    let client_type = if is_claude_code_ua {
        ClientType::ClaudeCode
    } else {
        ClientType::API
    };
    if path.starts_with("/v1/messages") {
        info!(
            target: "cc2api::cache",
            "[缓存诊断] 客户端识别: type={} ua={} metadata={}",
            client_type.as_str(),
            if is_claude_code_ua { "claude_code" } else { "api" },
            metadata_diag.human_summary()
        );
    }
    client_type
}

/// `metadata.user_id` 的脱敏诊断信息。
struct MetadataUserIdDiagnostic {
    strict_valid: bool,
    session_usable: bool,
    reason: &'static str,
    metadata_type: &'static str,
    metadata_keys: Vec<String>,
    user_id_type: &'static str,
    user_id_len: usize,
    user_id_hash: String,
    user_id_json_keys: Vec<String>,
    has_device_id: bool,
    has_account_uuid: bool,
    has_session_id: bool,
    account_uuid_like: bool,
    session_uuid_like: bool,
    legacy_account_marker: bool,
    legacy_session_marker: bool,
}

impl MetadataUserIdDiagnostic {
    /// 生成人类可读的脱敏摘要。
    fn human_summary(&self) -> String {
        let keys = if self.metadata_keys.is_empty() {
            "-".to_string()
        } else {
            self.metadata_keys.join(",")
        };
        let json_keys = if self.user_id_json_keys.is_empty() {
            "-".to_string()
        } else {
            self.user_id_json_keys.join(",")
        };
        let status = if self.strict_valid {
            "ok"
        } else if self.session_usable {
            "present"
        } else if matches!(self.reason, "missing_metadata" | "missing_user_id") {
            "missing"
        } else {
            "invalid"
        };
        if self.strict_valid {
            return format!(
                "{}(reason={},strict=Y,uid={} len={} hash={} keys={} json_keys={})",
                status,
                self.reason,
                self.user_id_type,
                self.user_id_len,
                empty_dash(&self.user_id_hash),
                keys,
                json_keys
            );
        }
        format!(
            "{}(reason={},strict={},meta={} keys={},uid={} len={} hash={},json_keys={},json_fields=device:{}/account:{}/session:{},uuid=account:{}/session:{},legacy=account:{}/session:{})",
            status,
            self.reason,
            yes_no(self.strict_valid),
            self.metadata_type,
            keys,
            self.user_id_type,
            self.user_id_len,
            empty_dash(&self.user_id_hash),
            json_keys,
            yes_no(self.has_device_id),
            yes_no(self.has_account_uuid),
            yes_no(self.has_session_id),
            yes_no(self.account_uuid_like),
            yes_no(self.session_uuid_like),
            yes_no(self.legacy_account_marker),
            yes_no(self.legacy_session_marker)
        )
    }
}

/// 生成 `metadata.user_id` 诊断,只记录结构、长度与 hash,不记录原值。
fn claude_code_metadata_user_id_diagnostic(body: &serde_json::Value) -> MetadataUserIdDiagnostic {
    let Some(metadata) = body.get("metadata") else {
        return metadata_user_id_diag("missing_metadata");
    };
    let Some(metadata_obj) = metadata.as_object() else {
        let mut diag = metadata_user_id_diag("metadata_not_object");
        diag.metadata_type = json_type_name(metadata);
        return diag;
    };

    let mut metadata_keys = metadata_obj.keys().cloned().collect::<Vec<_>>();
    metadata_keys.sort();
    let Some(user_id_value) = metadata_obj.get("user_id") else {
        let mut diag = metadata_user_id_diag("missing_user_id");
        diag.metadata_type = "object";
        diag.metadata_keys = metadata_keys;
        return diag;
    };
    let Some(user_id) = user_id_value.as_str().map(str::trim) else {
        let mut diag = metadata_user_id_diag("user_id_not_string");
        diag.metadata_type = "object";
        diag.metadata_keys = metadata_keys;
        diag.user_id_type = json_type_name(user_id_value);
        return diag;
    };
    if user_id.is_empty() {
        let mut diag = metadata_user_id_diag("user_id_empty");
        diag.metadata_type = "object";
        diag.metadata_keys = metadata_keys;
        diag.user_id_type = "string";
        return diag;
    }

    let mut diag = metadata_user_id_diag("invalid_user_id");
    diag.metadata_type = "object";
    diag.metadata_keys = metadata_keys;
    diag.user_id_type = "string";
    diag.user_id_len = user_id.len();
    diag.user_id_hash = short_sha256(user_id.as_bytes());

    if let Ok(parsed) = serde_json::from_str::<serde_json::Value>(user_id) {
        let Some(parsed_obj) = parsed.as_object() else {
            diag.reason = "json_user_id_not_object";
            return diag;
        };
        diag.user_id_json_keys = parsed_obj.keys().cloned().collect();
        diag.user_id_json_keys.sort();
        diag.has_device_id = parsed_obj
            .get("device_id")
            .and_then(|value| value.as_str())
            .map(|value| !value.trim().is_empty())
            .unwrap_or(false);
        diag.has_account_uuid = parsed_obj
            .get("account_uuid")
            .and_then(|value| value.as_str())
            .map(|value| !value.trim().is_empty())
            .unwrap_or(false);
        diag.has_session_id = parsed_obj
            .get("session_id")
            .and_then(|value| value.as_str())
            .map(|value| !value.trim().is_empty())
            .unwrap_or(false);
        diag.account_uuid_like = parsed_obj
            .get("account_uuid")
            .and_then(|value| value.as_str())
            .map(is_uuid_like)
            .unwrap_or(false);
        diag.session_uuid_like = parsed_obj
            .get("session_id")
            .and_then(|value| value.as_str())
            .map(is_uuid_like)
            .unwrap_or(false);
        diag.session_usable = diag.has_session_id;
        diag.strict_valid = diag.has_device_id && diag.account_uuid_like && diag.session_uuid_like;
        diag.reason = if diag.strict_valid {
            "valid_json"
        } else if diag.session_usable {
            "json_session_present"
        } else {
            "invalid_json_shape"
        };
        return diag;
    }

    diag.legacy_account_marker = user_id.contains("_account_");
    diag.legacy_session_marker = user_id.contains("_session_");
    let Some(account_idx) = user_id.find("_account_") else {
        diag.reason = "missing_legacy_account_marker";
        return diag;
    };
    let Some(session_idx) = user_id[account_idx + 9..].find("_session_") else {
        diag.reason = "missing_legacy_session_marker";
        return diag;
    };
    let session_idx = account_idx + 9 + session_idx;
    let account_uuid = &user_id[account_idx + 9..session_idx];
    let session_uuid = &user_id[session_idx + 9..];
    diag.account_uuid_like = is_uuid_like(account_uuid);
    diag.session_uuid_like = is_uuid_like(session_uuid);
    diag.session_usable = !session_uuid.trim().is_empty();
    diag.strict_valid =
        user_id.starts_with("user_") && diag.account_uuid_like && diag.session_uuid_like;
    diag.reason = if diag.strict_valid {
        "valid_legacy"
    } else if diag.session_usable {
        "legacy_session_present"
    } else {
        "invalid_legacy_shape"
    };
    diag
}

/// 构造空白 `metadata.user_id` 诊断。
fn metadata_user_id_diag(reason: &'static str) -> MetadataUserIdDiagnostic {
    MetadataUserIdDiagnostic {
        strict_valid: false,
        session_usable: false,
        reason,
        metadata_type: "missing",
        metadata_keys: Vec::new(),
        user_id_type: "missing",
        user_id_len: 0,
        user_id_hash: String::new(),
        user_id_json_keys: Vec::new(),
        has_device_id: false,
        has_account_uuid: false,
        has_session_id: false,
        account_uuid_like: false,
        session_uuid_like: false,
        legacy_account_marker: false,
        legacy_session_marker: false,
    }
}

/// 返回 JSON 值的简短类型名。
fn json_type_name(value: &serde_json::Value) -> &'static str {
    match value {
        serde_json::Value::Null => "null",
        serde_json::Value::Bool(_) => "bool",
        serde_json::Value::Number(_) => "number",
        serde_json::Value::String(_) => "string",
        serde_json::Value::Array(_) => "array",
        serde_json::Value::Object(_) => "object",
    }
}

/// 计算日志用 12 位 SHA-256 摘要。
fn short_sha256(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    hex::encode(&digest[..6])
}

/// bool 的中文短值,让日志更容易肉眼扫读。
fn yes_no(value: bool) -> &'static str {
    if value { "Y" } else { "N" }
}

/// 空字符串在日志里显示为 `-`。
fn empty_dash(value: &str) -> &str {
    if value.is_empty() { "-" } else { value }
}

/// 校验 UUID 字符串格式,避免普通 API metadata 误触 ClaudeCode 分支。
fn is_uuid_like(value: &str) -> bool {
    let value = value.trim();
    let bytes = value.as_bytes();
    if bytes.len() != 36 {
        return false;
    }
    for (idx, byte) in bytes.iter().enumerate() {
        if matches!(idx, 8 | 13 | 18 | 23) {
            if *byte != b'-' {
                return false;
            }
        } else if !byte.is_ascii_hexdigit() {
            return false;
        }
    }
    true
}

/// Claude Code 官方 system 身份块文本。
pub(crate) const CLAUDE_CODE_SYSTEM_PROMPT: &str =
    "You are Claude Code, Anthropic's official CLI for Claude.";

/// 判断 system block 是否为精确 Claude Code billing attribution block。
///
/// @param block 待检查的 system block。
/// @return 仅包含标准 `type/text` 字段且 billing 文本合法时返回 `true`。
pub(crate) fn is_claude_code_billing_system_block(block: &serde_json::Value) -> bool {
    let Some(object) = block.as_object() else {
        return false;
    };
    object.len() == 2
        && object.get("type").and_then(|value| value.as_str()) == Some("text")
        && object
            .get("text")
            .and_then(|value| value.as_str())
            .is_some_and(|text| CLAUDE_CODE_BILLING_BLOCK_REGEX.is_match(text))
}

/// 判断 system block 是否为精确 Claude Code 官方身份块。
///
/// @param block 待检查的 system block。
/// @return 仅包含标准 `type/text` 字段且文本精确匹配时返回 `true`。
pub(crate) fn is_claude_code_identity_system_block(block: &serde_json::Value) -> bool {
    let Some(object) = block.as_object() else {
        return false;
    };
    object.len() == 2
        && object.get("type").and_then(|value| value.as_str()) == Some("text")
        && object.get("text").and_then(|value| value.as_str()) == Some(CLAUDE_CODE_SYSTEM_PROMPT)
}

/// 将 canonical env 的 platform 映射为 X-Stainless-OS 值。
fn stainless_os_from_platform(platform: &str) -> &str {
    match platform {
        "darwin" => "Mac OS X",
        "win32" => "Windows",
        _ => "Linux",
    }
}

#[cfg(test)]
mod tests {
    use super::{
        CacheControlTtlRewrite,
         ClientType, DisabledThinkingRewrite,
        Rewriter, UpstreamSessionRewrite, cch_attestation_input,
        cch_attestation_seed,  compute_cch_attestation,
         matches_1m_whitelist, ordered_anthropic_headers,
        rewrite_disabled_thinking_to_adaptive,  strip_beta_token,
    };
    use crate::model::account::{
        Account, AccountAuthType, AccountStatus, BillingMode, CanonicalEnvData,
        CanonicalProcessData, CanonicalPromptEnvData, DEFAULT_ALLOW_1M_MODELS,
        DEFAULT_UPSTREAM_SESSION_POOL_SIZE, DEFAULT_UPSTREAM_SESSION_REFRESH_POLICY,
        DEFAULT_UPSTREAM_SESSION_TTL_MINUTES,
    };
    use crate::model::identity::device_profile;
    use crate::service::version_profile::{
        FABLE_5_MESSAGE_BETA_TOKENS_2_1_257, HAIKU_MAIN_BETA_TOKENS_2_1_280,
        HAIKU_MAIN_NO_DIAGNOSTICS_BETA_TOKENS_2_1_280, HAIKU_NON_STREAM_AUX_BETA_TOKENS_2_1_257,
        HAIKU_PROBE_BETA_TOKENS, HAIKU_STREAMING_TITLE_BETA_TOKENS, MCP_PROTOCOL_VERSION,
        MESSAGE_BETA_TOKENS, OPUS_4_8_MESSAGE_BETA_TOKENS_2_1_280,
        OPUS_5_5_MESSAGE_BETA_TOKENS_2_1_280,
        SONNET_4_5_MESSAGE_BETA_TOKENS_2_1_280,
        STAINLESS_RUNTIME_VERSION, apply_identity_to_env_json, claude_cli_user_agent,
        claude_code_user_agent, profile_for_key,
    };
    use crate::store::cache::{UpstreamSessionPoolAction, UpstreamSessionPoolResolve};
    use base64::Engine;
    use chrono::Utc;
    use serde_json::{Value, json};
    use std::collections::HashMap;
    use xxhash_rust::xxh64::xxh64;

    // 历史回归固定 280，新增 293 用例显式选择新画像，避免默认升级改变旧用例含义。
    const TEST_VERSION: &str = "2.1.280";
    const TEST_VERSION_BASE: &str = "2.1.280";
    const TEST_BUILD_TIME: &str = "2026-09-21T20:40:17Z";
    const TEST_SDK_VERSION: &str = "0.112.1";

    const CTX_1M: &str = "context-1m-2025-08-07";
    const FAST_MODE: &str = "fast-mode-2026-02-01";

    fn test_account() -> Account {
        let env = CanonicalEnvData {
            platform: "linux".into(),
            platform_raw: "linux".into(),
            arch: "x64".into(),
            node_version: "v22.15.0".into(),
            terminal: "ssh-session".into(),
            package_managers: "npm".into(),
            runtimes: "node".into(),
            is_claude_ai_auth: true,
            version: TEST_VERSION.into(),
            version_base: TEST_VERSION_BASE.into(),
            build_time: TEST_BUILD_TIME.into(),
            deployment_environment: "unknown-linux".into(),
            vcs: "git".into(),
            ..Default::default()
        };
        let prompt = CanonicalPromptEnvData {
            platform: "linux".into(),
            shell: "bash".into(),
            os_version: "Linux 6.5.0-generic".into(),
            working_dir: "/home/user/project".into(),
        };
        let process = CanonicalProcessData {
            constrained_memory: 0,
            rss_range: [1, 2],
            heap_total_range: [1, 2],
            heap_used_range: [1, 2],
            external_range: [1, 2],
            array_buffers_range: [1, 2],
            observation: None,
        };
        Account {
            platform: "claude_code".into(),
            agy_system_prompt_homoglyph_enabled: false,
            agy_gif_frames_enabled: false,
            agy_disable_safety_filtering: false,
            agy_system_prompt_as_user_reminder: false,
            ignore_client_system_prompt: false,
            tui_system_prompt_policy: Default::default(),
            id: 1,
            name: "测试账号".into(),
            email: "user@example.com".into(),
            status: AccountStatus::Active,
            auth_type: AccountAuthType::Oauth,
            setup_token: String::new(),
            access_token: "access".into(),
            refresh_token: "refresh".into(),
            expires_at: None,
            oauth_refreshed_at: None,
            auth_error: String::new(),
            proxy_url: String::new(),
            device_id: "device-1".into(),
            canonical_env: serde_json::to_value(env).unwrap(),
            canonical_prompt: serde_json::to_value(prompt).unwrap(),
            canonical_process: serde_json::to_value(process).unwrap(),
            request_backend: "legacy".into(),
            billing_mode: BillingMode::Rewrite,
            account_uuid: Some("account-uuid".into()),
            organization_uuid: Some("org-uuid".into()),
            subscription_type: Some("max".into()),
            rate_limit_tier: None,
            concurrency: 3,
            priority: 50,
            rpm_limit: 0,
            five_hour_usage_limit_percent: 0,
            seven_day_usage_limit_percent: 0,
            rate_limited_at: None,
            rate_limit_reset_at: None,
            disable_reason: String::new(),
            auto_telemetry: false,
            auto_poll_usage: false,
            allow_1m_models: DEFAULT_ALLOW_1M_MODELS.into(),
            allow_fast_mode: false,
            upstream_session_pool_enabled: false,
            upstream_session_pool_size: DEFAULT_UPSTREAM_SESSION_POOL_SIZE,
            upstream_session_ttl_minutes: DEFAULT_UPSTREAM_SESSION_TTL_MINUTES,
            upstream_session_refresh_policy: DEFAULT_UPSTREAM_SESSION_REFRESH_POLICY.into(),
            telemetry_count: 0,
            usage_data: json!({}),
            usage_fetched_at: None,
            created_at: Utc::now(),
            updated_at: Utc::now(),
        }
    }

    fn test_account_with_profile(key: &str) -> Account {
        let mut account = test_account();
        let profile = profile_for_key(key).expect("profile");
        apply_identity_to_env_json(&mut account.canonical_env, &profile.identity);
        account
    }

    fn upstream_session_rewrite(
        real_session_id: &str,
        upstream_session_id: &str,
    ) -> UpstreamSessionRewrite {
        UpstreamSessionRewrite {
            message: Some(UpstreamSessionPoolResolve {
                real_session_id: real_session_id.to_string(),
                upstream_session_id: Some(upstream_session_id.to_string()),
                action: UpstreamSessionPoolAction::Mapped,
                active_count: 1,
                oldest_last_seen_ms: None,
                newest_last_seen_ms: None,
            }),
            telemetry_session_map: HashMap::new(),
        }
    }

    fn top_level_keys(body: &[u8]) -> Vec<String> {
        let parsed: serde_json::Value = serde_json::from_slice(body).unwrap();
        parsed
            .as_object()
            .unwrap()
            .keys()
            .map(|key| key.to_string())
            .collect()
    }

    fn message_cache_control_positions(body: &serde_json::Value) -> Vec<(usize, usize)> {
        let Some(messages) = body.get("messages").and_then(|m| m.as_array()) else {
            return Vec::new();
        };

        let mut positions = Vec::new();
        for (message_idx, msg) in messages.iter().enumerate() {
            let Some(content) = msg.get("content").and_then(|c| c.as_array()) else {
                continue;
            };
            for (block_idx, block) in content.iter().enumerate() {
                if block.get("cache_control").is_some() {
                    positions.push((message_idx, block_idx));
                }
            }
        }
        positions
    }

    fn stateful_session_body(session_id: &str, block_count: usize) -> serde_json::Value {
        let messages: Vec<serde_json::Value> = (0..block_count)
            .map(|idx| {
                json!({
                    "role": if idx % 2 == 0 { "user" } else { "assistant" },
                    "content": [{
                        "type": "text",
                        "text": format!("main-block-{}", idx)
                    }]
                })
            })
            .collect();
        json!({
            "metadata": {
                "user_id": json!({
                    "device_id": "device-1",
                    "account_uuid": "account-uuid",
                    "session_id": session_id
                }).to_string()
            },
            "messages": messages
        })
    }

    fn stateful_session_body_with_prefix(
        session_id: &str,
        block_count: usize,
        prefix: &str,
    ) -> serde_json::Value {
        let messages: Vec<serde_json::Value> = (0..block_count)
            .map(|idx| {
                json!({
                    "role": if idx % 2 == 0 { "user" } else { "assistant" },
                    "content": [{
                        "type": "text",
                        "text": format!("{}-block-{}", prefix, idx)
                    }]
                })
            })
            .collect();
        json!({
            "metadata": {
                "user_id": json!({
                    "device_id": "device-1",
                    "account_uuid": "account-uuid",
                    "session_id": session_id
                }).to_string()
            },
            "messages": messages
        })
    }

    fn stateful_tool_result_tail_body(
        session_id: &str,
        tool_result_count: usize,
    ) -> serde_json::Value {
        let mut messages = vec![json!({
            "role": "user",
            "content": [{
                "type": "text",
                "text": "stable text anchor"
            }]
        })];
        for idx in 0..tool_result_count {
            messages.push(json!({
                "role": "user",
                "content": [{
                    "type": "tool_result",
                    "tool_use_id": format!("toolu_{}", idx),
                    "content": format!("tool result {}", idx)
                }]
            }));
        }
        json!({
            "metadata": {
                "user_id": json!({
                    "device_id": "device-1",
                    "account_uuid": "account-uuid",
                    "session_id": session_id
                }).to_string()
            },
            "messages": messages
        })
    }

    #[test]
    fn native_293_headers_match_every_observed_variant() {
        let fixture: serde_json::Value = serde_json::from_str(include_str!(
            "../../tests/fixtures/claude-code-2.1.293-profile.json"
        ))
        .unwrap();
        let account = crate::service::version_profile::account_for_request_profile(
            &test_account(),
            Some(profile_for_key("2.1.293").unwrap()),
        );
        for case in fixture["native_header_cases"].as_array().unwrap() {
            let headers = HashMap::from([
                (
                    "User-Agent".into(),
                    "claude-cli/2.1.293 (external, cli)".into(),
                ),
                ("x-stainless-package-version".into(), "0.1.0".into()),
                (
                    "anthropic-beta".into(),
                    case["beta"].as_str().unwrap().into(),
                ),
            ]);
            let body = &case["body"];
            let result = Rewriter::new().rewrite_headers(
                &headers,
                "/v1/messages",
                &account,
                ClientType::ClaudeCode,
                body["model"].as_str().unwrap(),
                body,
            );
            assert_eq!(
                result["anthropic-beta"],
                case["beta"].as_str().unwrap(),
                "{}",
                case
            );
            assert_eq!(
                super::find_header_value(&result, "x-stainless-package-version")
                    .map(String::as_str),
                Some("0.128.0")
            );
            assert_eq!(result["User-Agent"], "claude-cli/2.1.293 (external, cli)");
        }
    }

    #[test]
    fn auxiliary_293_header_sets_match_captured_endpoints_and_keep_280_identity() {
        let fixture: serde_json::Value = serde_json::from_str(include_str!(
            "../../tests/fixtures/claude-code-2.1.293-profile.json"
        ))
        .unwrap();
        let account = crate::service::version_profile::account_for_request_profile(
            &test_account(),
            Some(profile_for_key("2.1.293").unwrap()),
        );
        let rewriter = Rewriter::new();
        for case in fixture["endpoint_header_cases"].as_array().unwrap() {
            let path = case["path"].as_str().unwrap();
            let incoming: HashMap<String, String> = case["headers"]
                .as_object()
                .unwrap()
                .iter()
                .filter_map(|(key, value)| value.as_str().map(|value| (key.clone(), value.into())))
                .collect();
            for client in [ClientType::API, ClientType::ClaudeCode] {
                let headers = rewriter.rewrite_headers(
                    &incoming,
                    path,
                    &account,
                    client,
                    "claude-opus-5-5",
                    &json!({}),
                );
                for (key, expected) in case["headers"].as_object().unwrap() {
                    assert_eq!(
                        super::find_header_value(&headers, key).map(String::as_str),
                        expected.as_str(),
                        "{path} {key}"
                    );
                }
            }
        }
        let legacy = test_account();
        for (path, expected) in [
            ("/api/eval/synthetic", "Bun/1.4.3"),
            ("/api/claude_code_penguin_mode", "axios/1.15.2"),
            ("/v1/mcp_servers", "axios/1.15.2"),
        ] {
            let headers = rewriter.rewrite_headers(
                &HashMap::new(),
                path,
                &legacy,
                ClientType::API,
                "claude-opus-5-5",
                &json!({}),
            );
            assert_eq!(
                super::find_header_value(&headers, "user-agent").map(String::as_str),
                Some(expected)
            );
        }
    }

    #[test]
    fn safeguard_293_context_beta_requires_incoming_token_and_account_permission() {
        let fixture: serde_json::Value = serde_json::from_str(include_str!(
            "../../tests/fixtures/claude-code-2.1.293-profile.json"
        ))
        .unwrap();
        let case = fixture["native_header_cases"]
            .as_array()
            .unwrap()
            .iter()
            .find(|case| {
                case["body"]["model"] == "claude-opus-5-5"
                    && case["body"].get("safeguards").is_some()
            })
            .unwrap();
        let mut account = crate::service::version_profile::account_for_request_profile(
            &test_account(),
            Some(profile_for_key("2.1.293").unwrap()),
        );
        let incoming = HashMap::from([(
            "anthropic-beta".into(),
            format!("{},synthetic-extra", case["beta"].as_str().unwrap()),
        )]);
        let rewriter = Rewriter::new();
        let beta = rewriter.rewrite_headers(
            &incoming,
            "/v1/messages",
            &account,
            ClientType::ClaudeCode,
            "claude-opus-5-5",
            &case["body"],
        )["anthropic-beta"]
            .clone();
        assert!(beta.contains("context-1m-2025-08-07"));
        assert!(!beta.contains("synthetic-extra"));
        account.allow_1m_models.clear();
        let blocked = rewriter.rewrite_headers(
            &incoming,
            "/v1/messages",
            &account,
            ClientType::ClaudeCode,
            "claude-opus-5-5",
            &case["body"],
        )["anthropic-beta"]
            .clone();
        assert!(!blocked.contains("context-1m-2025-08-07"));
        let absent = rewriter.rewrite_headers(
            &HashMap::new(),
            "/v1/messages",
            &account,
            ClientType::ClaudeCode,
            "claude-opus-5-5",
            &case["body"],
        )["anthropic-beta"]
            .clone();
        assert!(!absent.contains("context-1m-2025-08-07"));
    }

    #[test]
    fn cache_control_ttl_rewrite_parse_accepts_known_values() {
        assert_eq!(
            CacheControlTtlRewrite::parse("off").unwrap(),
            CacheControlTtlRewrite::Off
        );
        assert_eq!(
            CacheControlTtlRewrite::parse("5m").unwrap(),
            CacheControlTtlRewrite::FiveMinutes
        );
        assert_eq!(
            CacheControlTtlRewrite::parse("1h").unwrap(),
            CacheControlTtlRewrite::OneHour
        );
    }

    #[test]
    fn cache_control_ttl_rewrite_parse_rejects_unknown_value() {
        let err = CacheControlTtlRewrite::parse("30m").unwrap_err();

        assert!(err.to_string().contains("cache_control_ttl_rewrite"));
    }

    #[test]
    fn disabled_thinking_rewrite_only_changes_top_level_type() {
        let original = json!({
            "model": "claude-fable-5[1m]",
            "thinking": {"type": "disabled", "display": "updates", "budget_tokens": 1024},
            "system": [{"type": "text", "text": "合成系统", "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
            "tools": [{"name": "lookup", "input_schema": {"type": "object"}}],
            "messages": [{"role": "assistant", "content": [
                {"type": "thinking", "thinking": "合成历史", "signature": "synthetic-signature"},
                {"type": "text", "text": "合成回答", "cache_control": {"type": "ephemeral", "ttl": "5m"}}
            ]}]
        });
        let config = DisabledThinkingRewrite {
            enabled: true,
            models: vec!["claude-fable-5[1m]".into()],
        };
        let mut actual = original.clone();
        rewrite_disabled_thinking_to_adaptive(&mut actual, &config);
        let mut expected = original;
        expected["thinking"]["type"] = json!("adaptive");
        assert_eq!(actual, expected);
    }

    #[test]
    fn disabled_thinking_rewrite_respects_switch_exact_model_and_shape() {
        for enabled in [false, true] {
            for model in ["claude-fable-5", "claude-fable-5[1m]", "claude-opus-5"] {
                for thinking in [
                    Value::Null,
                    json!({}),
                    json!({"type":"disabled"}),
                    json!({"type":"enabled"}),
                    json!({"type":"adaptive"}),
                    json!("disabled"),
                ] {
                    let mut input = json!({"model":model,"thinking":thinking});
                    let mut expected = input.clone();
                    let applies = enabled
                        && model == "claude-fable-5"
                        && thinking == json!({"type":"disabled"});
                    if applies {
                        expected["thinking"]["type"] = json!("adaptive");
                    }
                    let config = DisabledThinkingRewrite {
                        enabled,
                        models: vec!["claude-fable-5".into()],
                    };
                    assert_eq!(config.should_rewrite(&input), applies);
                    rewrite_disabled_thinking_to_adaptive(&mut input, &config);
                    assert_eq!(input, expected);
                }
            }
        }
        let config = DisabledThinkingRewrite {
            enabled: true,
            models: vec!["claude-fable-5".into()],
        };
        for mut input in [
            json!({"model":"claude-fable-5"}),
            json!({"thinking":{"type":"disabled"}}),
        ] {
            let expected = input.clone();
            rewrite_disabled_thinking_to_adaptive(&mut input, &config);
            assert_eq!(input, expected);
        }
    }

    #[test]
    fn api_messages_headers_use_current_profile() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let body = json!({
            "metadata": {
                "user_id": json!({
                    "device_id": "device-1",
                    "account_uuid": "account-uuid",
                    "session_id": "session-1"
                }).to_string()
            }
        });
        let headers = rewriter.rewrite_headers(
            &std::collections::HashMap::new(),
            "/v1/messages",
            &account,
            ClientType::API,
            "claude-opus-4-8",
            &body,
        );
        assert_eq!(
            headers.get("User-Agent").unwrap(),
            claude_cli_user_agent(TEST_VERSION).as_str()
        );
        assert_eq!(
            headers.get("anthropic-beta").unwrap(),
            OPUS_4_8_MESSAGE_BETA_TOKENS_2_1_280
        );
        assert_eq!(
            headers.get("X-Stainless-Package-Version").unwrap(),
            TEST_SDK_VERSION
        );
        assert_eq!(
            headers.get("X-Stainless-Runtime-Version").unwrap(),
            STAINLESS_RUNTIME_VERSION
        );
        assert_eq!(
            headers.get("X-Claude-Code-Session-Id").unwrap(),
            "session-1"
        );
    }


    #[test]
    fn sonnet_4_5_does_not_invent_message_threads_beta_without_safeguards() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let ordinary_headers = rewriter.rewrite_headers(
            &std::collections::HashMap::new(),
            "/v1/messages",
            &account,
            ClientType::ClaudeCode,
            "claude-sonnet-4-5",
            &json!({}),
        );

        assert_eq!(
            ordinary_headers["anthropic-beta"],
            SONNET_4_5_MESSAGE_BETA_TOKENS_2_1_280.trim_end_matches(",message-threads-2026-08-12")
        );
        assert!(!ordinary_headers["anthropic-beta"].contains("message-threads-2026-08-12"));
        assert!(!ordinary_headers["anthropic-beta"].contains("dangerous-tool-use-2026-09-03"));

        let safeguard_headers = rewriter.rewrite_headers(
            &std::collections::HashMap::new(),
            "/v1/messages",
            &account,
            ClientType::ClaudeCode,
            "claude-sonnet-4-5",
            &json!({"safeguards": [{"type": "dangerous_tool_use"}]}),
        );
        assert_eq!(safeguard_headers, ordinary_headers);
    }

    #[test]
    fn messages_observed_headers_are_preserved_only_on_messages() {
        let account = test_account();
        let rewriter = Rewriter::new();
        for class in ["main", "auxiliary"] {
            let incoming = HashMap::from([
                ("X-Claude-Code-Request-Class".into(), class.into()),
                ("X-Claude-Code-Prev-Tool-Durations".into(), "Bash=54".into()),
                ("x-untrusted-header".into(), "discard".into()),
            ]);
            for path in [
                "/v1/messages",
                "/v1/messages/count_tokens",
                "/api/oauth/account/settings",
            ] {
                let headers = rewriter.rewrite_headers(
                    &incoming,
                    path,
                    &account,
                    ClientType::ClaudeCode,
                    "claude-sonnet-4-5",
                    &json!({}),
                );
                if path == "/v1/messages" {
                    assert_eq!(headers["x-claude-code-request-class"], class);
                    assert_eq!(headers["x-claude-code-prev-tool-durations"], "Bash=54");
                    let order = ordered_anthropic_headers(path, &headers);
                    let names: Vec<_> = order.iter().map(|(name, _)| name.as_str()).collect();
                    assert!(
                        names
                            .iter()
                            .position(|name| *name == "x-claude-code-prev-tool-durations")
                            < names
                                .iter()
                                .position(|name| *name == "x-claude-code-request-class")
                    );
                } else {
                    assert!(!headers.contains_key("x-claude-code-request-class"));
                    assert!(!headers.contains_key("x-claude-code-prev-tool-durations"));
                }
                assert!(!headers.contains_key("x-untrusted-header"));
            }
        }
        let generated = rewriter.rewrite_headers(
            &HashMap::new(),
            "/v1/messages",
            &account,
            ClientType::API,
            "claude-sonnet-4-5",
            &json!({}),
        );
        assert!(!generated.contains_key("x-claude-code-prev-tool-durations"));
    }

    #[test]
    fn messages_agent_context_headers_are_preserved_only_for_native_messages() {
        let rewriter = Rewriter::new();
        let context = [
            ("x-claude-code-agent-id", "synthetic-child"),
            ("x-claude-code-parent-agent-id", "synthetic-parent"),
            ("x-claude-code-agent-type", "Explore"),
            (
                "x-claude-code-prompt-id",
                "11111111-1111-4111-8111-111111111111",
            ),
        ];
        for version in ["2.1.280", "2.1.293"] {
            let account = test_account_with_profile(version);
            let mut incoming =
                HashMap::from([("X-Claude-Code-Request-Class".into(), "subagent".into())]);
            incoming.extend(
                context
                    .iter()
                    .map(|(name, value)| (name.to_ascii_uppercase(), value.to_string())),
            );
            for client in [ClientType::ClaudeCode, ClientType::API] {
                for path in [
                    "/v1/messages",
                    "/v1/messages/count_tokens",
                    "/api/oauth/account/settings",
                    "/api/hello",
                ] {
                    let headers = rewriter.rewrite_headers(
                        &incoming,
                        path,
                        &account,
                        client,
                        "claude-sonnet-4-5",
                        &json!({}),
                    );
                    for (name, value) in context {
                        if client == ClientType::ClaudeCode && path == "/v1/messages" {
                            assert_eq!(
                                headers.get(name).map(String::as_str),
                                Some(value),
                                "{version} {client:?} {path}: {name}"
                            );
                            let ordered = ordered_anthropic_headers(path, &headers);
                            assert!(ordered.iter().any(|(key, val)| key == name && val == value));
                            assert_eq!(
                                headers
                                    .keys()
                                    .filter(|key| key.eq_ignore_ascii_case(name))
                                    .count(),
                                1
                            );
                        } else {
                            assert!(!headers.keys().any(|key| key.eq_ignore_ascii_case(name)));
                        }
                    }
                }
            }
        }
    }

    #[test]
    fn native_main_prompt_id_is_preserved_without_inventing_agent_identity() {
        let rewriter = Rewriter::new();
        let account = test_account_with_profile("2.1.293");
        for prompt in [None, Some("22222222-2222-4222-8222-222222222222")] {
            let mut incoming =
                HashMap::from([("x-claude-code-request-class".into(), "main".into())]);
            if let Some(prompt) = prompt {
                incoming.insert("x-claude-code-prompt-id".into(), prompt.into());
            }
            let headers = rewriter.rewrite_headers(
                &incoming,
                "/v1/messages",
                &account,
                ClientType::ClaudeCode,
                "claude-sonnet-4-5",
                &json!({"messages": [{"role": "user", "content": "synthetic subagent Explore"}]}),
            );
            assert_eq!(headers["x-claude-code-request-class"], "main");
            assert_eq!(
                headers.get("x-claude-code-prompt-id").map(String::as_str),
                prompt
            );
            for name in [
                "x-claude-code-agent-id",
                "x-claude-code-parent-agent-id",
                "x-claude-code-agent-type",
            ] {
                assert!(!headers.contains_key(name));
            }
        }
    }

    #[test]
    fn sonnet_4_5_threads_beta_follows_native_client_and_keeps_api_default() {
        let mut account = test_account();
        let rewriter = Rewriter::new();
        let token = "message-threads-2026-08-12";
        for present in [false, true] {
            for allow_fast in [false, true] {
                account.allow_fast_mode = allow_fast;
                let beta = format!(
                    "{FAST_MODE},{CTX_1M},client-extra-2099-01-01{}",
                    if present {
                        format!(",{token},{token}")
                    } else {
                        String::new()
                    }
                );
                let incoming = HashMap::from([("anthropic-beta".into(), beta)]);
                // 是否携带 thread 正文不由网关推测：只有 header 是客户端选择的依据。
                for body in [json!({}), json!({"thread": {"id": "synthetic-thread"}})] {
                    let headers = rewriter.rewrite_headers(
                        &incoming,
                        "/v1/messages",
                        &account,
                        ClientType::ClaudeCode,
                        "claude-sonnet-4-5",
                        &body,
                    );
                    let tokens: Vec<_> = headers["anthropic-beta"].split(',').collect();
                    assert_eq!(
                        tokens.iter().filter(|value| **value == token).count(),
                        usize::from(present)
                    );
                    assert_eq!(tokens.contains(&FAST_MODE), allow_fast);
                    assert!(!tokens.contains(&CTX_1M));
                    assert!(tokens.contains(&"client-extra-2099-01-01"));
                    let generated = rewriter.rewrite_headers(
                        &incoming,
                        "/v1/messages",
                        &account,
                        ClientType::API,
                        "claude-sonnet-4-5",
                        &body,
                    );
                    assert_eq!(
                        generated["anthropic-beta"],
                        SONNET_4_5_MESSAGE_BETA_TOKENS_2_1_280
                    );
                }
            }
        }
    }

    #[test]
    fn business_21280_profiles_preserve_scoped_headers_and_exact_betas() {
        let rewriter = Rewriter::new();
        let account = test_account();
        let incoming = HashMap::from([
            (
                "user-agent".into(),
                "claude-cli/2.1.280 (external, cli)".into(),
            ),
            ("anthropic-beta".into(), "client-extra-2099-01-01".into()),
            ("x-frame-cp".into(), "go".into()),
            ("x-frame-surface".into(), "code".into()),
            ("x-frame-platform".into(), "cli".into()),
            ("x-frame-client-version".into(), "2.1.260".into()),
            (
                "x-frame-session-id".into(),
                "synthetic-frame-session".into(),
            ),
            (
                "x-mcp-client-session-id".into(),
                "synthetic-mcp-session".into(),
            ),
            ("Mcp-Method".into(), "tools/list".into()),
        ]);
        for (path, beta, ua) in [
            (
                "/api/frame/contract/latest",
                Some("oauth-2025-04-20"),
                "claude-cli/2.1.280 (external, cli)",
            ),
            ("/v1/mcp/synthetic", None, "claude-code/2.1.280 (cli)"),
            (
                "/api/organizations/synthetic/model_selector/cc",
                None,
                "claude-cli/2.1.280 (external, cli)",
            ),
            (
                "/api/oauth/organizations/synthetic/marketplaces",
                None,
                "claude-cli/2.1.280 (external, cli)",
            ),
            (
                "/api/oauth/organizations/synthetic/plugins/list-plugins",
                None,
                "claude-cli/2.1.280 (external, cli)",
            ),
            (
                "/api/oauth/organizations/synthetic/skills/list-skills",
                None,
                "claude-cli/2.1.280 (external, cli)",
            ),
            (
                "/api/oauth/organizations/synthetic/skills/synthetic-skill/download",
                None,
                "claude-cli/2.1.280 (external, cli)",
            ),
        ] {
            for client in [ClientType::ClaudeCode, ClientType::API] {
                let headers =
                    rewriter.rewrite_headers(&incoming, path, &account, client, "", &json!({}));
                assert_eq!(
                    headers.get("anthropic-beta").map(String::as_str),
                    beta,
                    "{path}"
                );
                assert_eq!(headers["User-Agent"], ua, "{path}");
                let frame =
                    client == ClientType::ClaudeCode && path == "/api/frame/contract/latest";
                for key in [
                    "X-Frame-CP",
                    "X-Frame-Surface",
                    "X-Frame-Platform",
                    "X-Frame-Client-Version",
                    "X-Frame-Session-Id",
                ] {
                    assert_eq!(headers.contains_key(key), frame, "{path}: {key}");
                }
                if frame {
                    assert_eq!(headers["X-Frame-Client-Version"], "2.1.280");
                    assert_eq!(headers["X-Frame-Session-Id"], "synthetic-frame-session");
                }
                let mcp = client == ClientType::ClaudeCode && path == "/v1/mcp/synthetic";
                assert_eq!(headers.contains_key("X-Mcp-Client-Session-Id"), mcp);
                assert_eq!(headers.contains_key("mcp-method"), mcp);
                if mcp {
                    assert_eq!(headers["X-Mcp-Client-Session-Id"], "synthetic-mcp-session");
                    assert_eq!(headers["mcp-method"], "tools/list");
                }
            }
        }
        for path in [
            "/v1/messages",
            "/api/frame/contract/latest/extra",
            "/v1/mcp/",
            "/v1/mcp/synthetic/extra",
            "/api/organizations//model_selector/cc",
            "/api/oauth/organizations/synthetic/skills/new-operation",
            "/api/oauth/organizations/synthetic/marketplaces/extra",
        ] {
            let headers = rewriter.rewrite_headers(
                &incoming,
                path,
                &account,
                ClientType::ClaudeCode,
                "",
                &json!({}),
            );
            assert!(headers.contains_key("anthropic-beta"), "{path}");
            assert!(!headers.contains_key("X-Frame-CP"), "{path}");
            assert!(!headers.contains_key("X-Mcp-Client-Session-Id"), "{path}");
        }
    }

    #[test]
    fn business_profiles_keep_rollback_and_versioned_mcp_capabilities() {
        let rewriter = Rewriter::new();
        for version in ["2.1.257", "2.1.260", "2.1.280"] {
            let account = test_account_with_profile(version);
            for client in [ClientType::ClaudeCode, ClientType::API] {
                let headers = rewriter.rewrite_headers(
                    &HashMap::new(),
                    "/v1/mcp_servers",
                    &account,
                    client,
                    "",
                    &json!({}),
                );
                let bytes = base64::engine::general_purpose::STANDARD
                    .decode(&headers["anthropic-mcp-client-capabilities"])
                    .unwrap();
                let capabilities: serde_json::Value = serde_json::from_slice(&bytes).unwrap();
                assert_eq!(
                    capabilities["roots"],
                    if version == "2.1.280" {
                        json!({"listChanged":true})
                    } else {
                        json!({})
                    }
                );
                for path in [
                    "/api/frame/contract/latest",
                    "/v1/mcp/synthetic",
                    "/api/organizations/synthetic/model_selector/cc",
                    "/api/oauth/organizations/synthetic/marketplaces",
                ] {
                    let headers = rewriter.rewrite_headers(
                        &HashMap::new(),
                        path,
                        &account,
                        client,
                        "",
                        &json!({}),
                    );
                    if version != "2.1.280" {
                        assert!(headers.contains_key("anthropic-beta"), "{version}: {path}");
                    }
                }
            }
        }
    }

    #[test]
    fn sonnet5_context_1m_beta_keeps_claude_code_order_when_allowed_by_default() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let mut incoming = std::collections::HashMap::new();
        incoming.insert("anthropic-beta".to_string(), CTX_1M.to_string());

        let headers = rewriter.rewrite_headers(
            &incoming,
            "/v1/messages",
            &account,
            ClientType::ClaudeCode,
            "claude-sonnet-5",
            &json!({}),
        );
        let beta = headers.get("anthropic-beta").unwrap();

        assert_eq!(
            beta,
            "claude-code-20250219,oauth-2025-04-20,context-1m-2025-08-07,interleaved-thinking-2025-05-14,thinking-token-count-2026-05-13,context-management-2025-06-27,prompt-caching-scope-2026-01-05,mid-conversation-system-2026-04-07,advisor-tool-2026-03-01,advanced-tool-use-2025-11-20,mid-conversation-system-clear-at-2026-08-21,effort-2025-11-24,thinking-binding-controls-2026-08-01,thinking-display-updates-2026-08-18,extended-cache-ttl-2025-04-11,cache-diagnosis-2026-04-07,message-threads-2026-08-12"
        );
    }

    #[test]
    fn fast_mode_body_filter_preserves_nested_fields_and_order() {
        let account = test_account();
        let body: Value = serde_json::from_str(
            r#"{"before":1,"speed":"fast","nested":{"speed":"fast"},"after":2}"#,
        )
        .unwrap();
        let filtered = Rewriter::filter_account_fast_mode_body(&body, &account).unwrap();
        assert_eq!(
            filtered.to_string(),
            r#"{"before":1,"nested":{"speed":"fast"},"after":2}"#
        );
        assert_eq!(body["speed"], "fast", "公共输入必须保留供下一个账号使用");
        let mut allowed = account;
        allowed.allow_fast_mode = true;
        assert!(Rewriter::filter_account_fast_mode_body(&body, &allowed).is_none());
    }

    #[test]
    fn fast_mode_body_filter_only_matches_exact_root_string() {
        let account = test_account();
        for body in [
            json!({}),
            json!({"speed":"standard"}),
            json!({"speed":"FAST"}),
            json!({"speed":" fast "}),
            json!({"speed":null}),
            json!({"speed":true}),
            json!({"speed":1}),
            json!({"nested":{"speed":"fast"}}),
            json!([{"speed":"fast"}]),
            json!("speed=fast"),
        ] {
            assert!(Rewriter::filter_account_fast_mode_body(&body, &account).is_none());
        }
    }

    #[test]
    fn fast_mode_beta_is_filtered_by_default_without_reordering_other_client_tokens() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let mut incoming = std::collections::HashMap::new();
        incoming.insert(
            "anthropic-beta".to_string(),
            format!("client-before,{FAST_MODE},{CTX_1M},client-after"),
        );

        let headers = rewriter.rewrite_headers(
            &incoming,
            "/v1/messages",
            &account,
            ClientType::ClaudeCode,
            "claude-sonnet-5",
            &json!({}),
        );
        let beta = headers.get("anthropic-beta").unwrap();

        assert!(!beta.split(',').any(|token| token == FAST_MODE));
        assert!(beta.split(',').any(|token| token == CTX_1M));
        assert!(beta.find("client-before").unwrap() < beta.find("client-after").unwrap());
    }

    #[test]
    fn fast_mode_beta_is_preserved_when_account_allows_it() {
        let mut account = test_account();
        account.allow_fast_mode = true;
        let rewriter = Rewriter::new();
        let mut incoming = std::collections::HashMap::new();
        incoming.insert("anthropic-beta".to_string(), FAST_MODE.to_string());

        let headers = rewriter.rewrite_headers(
            &incoming,
            "/v1/messages",
            &account,
            ClientType::ClaudeCode,
            "claude-opus-4-8",
            &json!({}),
        );
        let beta = headers.get("anthropic-beta").unwrap();

        assert_eq!(
            beta.split(',').filter(|token| *token == FAST_MODE).count(),
            1
        );
    }

    #[test]
    fn fast_mode_filter_uses_exact_beta_token_matching() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let partial_token = format!("{FAST_MODE}-extra");
        let mut incoming = std::collections::HashMap::new();
        incoming.insert("anthropic-beta".to_string(), partial_token.clone());

        let headers = rewriter.rewrite_headers(
            &incoming,
            "/v1/messages",
            &account,
            ClientType::ClaudeCode,
            "claude-opus-4-8",
            &json!({}),
        );
        let beta = headers.get("anthropic-beta").unwrap();

        assert!(beta.split(',').any(|token| token == partial_token));
    }

    #[test]
    fn sonnet46_context_1m_beta_is_filtered_by_default() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let mut incoming = std::collections::HashMap::new();
        incoming.insert("anthropic-beta".to_string(), CTX_1M.to_string());

        let headers = rewriter.rewrite_headers(
            &incoming,
            "/v1/messages",
            &account,
            ClientType::ClaudeCode,
            "claude-sonnet-4-6",
            &json!({}),
        );
        let beta = headers.get("anthropic-beta").unwrap();

        assert_eq!(beta, OPUS_5_5_MESSAGE_BETA_TOKENS_2_1_280);
        assert!(!beta.contains(CTX_1M));
    }

    #[test]
    fn fable_21257_headers_use_corrected_fallback_beta_without_context_1m() {
        let account = test_account_with_profile("2.1.257");
        let rewriter = Rewriter::new();
        let headers = rewriter.rewrite_headers(
            &std::collections::HashMap::new(),
            "/v1/messages",
            &account,
            ClientType::API,
            "claude-fable-5",
            &json!({}),
        );
        let beta = headers.get("anthropic-beta").unwrap();

        assert_eq!(beta, FABLE_5_MESSAGE_BETA_TOKENS_2_1_257);
        assert!(!beta.contains(CTX_1M));
        assert!(beta.contains("effort-2025-11-24,server-side-fallback-2026-07-01"));
        assert!(beta.contains("fallback-credit-2026-06-01,extended-cache-ttl-2025-04-11"));
    }

    #[test]
    fn fable_context_1m_beta_keeps_claude_code_order_when_allowed() {
        let mut account = test_account_with_profile("2.1.257");
        account.allow_1m_models = "fable".into();
        let rewriter = Rewriter::new();
        let mut incoming = std::collections::HashMap::new();
        incoming.insert("anthropic-beta".to_string(), CTX_1M.to_string());

        let headers = rewriter.rewrite_headers(
            &incoming,
            "/v1/messages",
            &account,
            ClientType::ClaudeCode,
            "claude-fable-5",
            &json!({}),
        );
        let beta = headers.get("anthropic-beta").unwrap();

        assert_eq!(
            beta,
            "claude-code-20250219,oauth-2025-04-20,context-1m-2025-08-07,interleaved-thinking-2025-05-14,redact-thinking-2026-02-12,thinking-token-count-2026-05-13,context-management-2025-06-27,prompt-caching-scope-2026-01-05,mid-conversation-system-2026-04-07,advisor-tool-2026-03-01,advanced-tool-use-2025-11-20,effort-2025-11-24,server-side-fallback-2026-07-01,fallback-credit-2026-06-01,extended-cache-ttl-2025-04-11,cache-diagnosis-2026-04-07"
        );
    }

    #[test]
    fn fable_1m_model_without_incoming_context_1m_does_not_inject_beta() {
        let mut account = test_account_with_profile("2.1.257");
        account.allow_1m_models = "fable".into();
        let rewriter = Rewriter::new();

        let headers = rewriter.rewrite_headers(
            &std::collections::HashMap::new(),
            "/v1/messages",
            &account,
            ClientType::ClaudeCode,
            "claude-fable-5",
            &json!({}),
        );
        let beta = headers.get("anthropic-beta").unwrap();

        assert_eq!(beta, FABLE_5_MESSAGE_BETA_TOKENS_2_1_257);
        assert!(!beta.contains(CTX_1M));
    }

    #[test]
    fn fable_5_1_headers_use_21280_profile_without_context_1m() {
        let account = test_account();
        let rewriter = Rewriter::new();

        let headers = rewriter.rewrite_headers(
            &std::collections::HashMap::new(),
            "/v1/messages",
            &account,
            ClientType::API,
            "claude-fable-5-1",
            &json!({}),
        );
        let beta = headers.get("anthropic-beta").unwrap();

        assert_eq!(beta, OPUS_5_5_MESSAGE_BETA_TOKENS_2_1_280);
        assert!(!beta.contains("redact-thinking-2026-02-12"));
        assert!(beta.contains("per-turn-control-2026-07-01"));
        assert!(beta.contains("mid-conversation-tool-changes-2026-07-01"));
        assert!(!beta.contains("server-side-fallback-2026-07-01"));
        assert!(beta.contains("thinking-display-updates-2026-08-18"));
        assert!(!beta.contains(CTX_1M));
    }

    #[test]
    fn opus_5_5_fallback_beta_uses_21280_capture_order_in_both_client_modes() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let body = json!({"fallbacks": "default"});

        for client_type in [ClientType::API, ClientType::ClaudeCode] {
            let headers = rewriter.rewrite_headers(
                &std::collections::HashMap::new(),
                "/v1/messages",
                &account,
                client_type,
                "claude-opus-5-5",
                &body,
            );
            let beta = headers.get("anthropic-beta").unwrap();

            assert!(beta.contains(
                "effort-2025-11-24,server-side-fallback-2026-07-01,fallback-credit-2026-06-01,thinking-binding-controls-2026-08-01"
            ));
            assert_eq!(
                beta.split(',')
                    .filter(|token| *token == "server-side-fallback-2026-07-01")
                    .count(),
                1,
                "{client_type:?}"
            );
        }
    }

    #[test]
    fn count_tokens_does_not_inherit_message_fallback_beta() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let body = json!({"fallbacks": "default"});

        for client_type in [ClientType::API, ClientType::ClaudeCode] {
            let headers = rewriter.rewrite_headers(
                &std::collections::HashMap::new(),
                "/v1/messages/count_tokens",
                &account,
                client_type,
                "claude-opus-5-5",
                &body,
            );
            let beta = headers.get("anthropic-beta").unwrap();

            assert!(!beta.contains("server-side-fallback-2026-07-01"));
            assert!(!beta.contains("fallback-credit-2026-06-01"));
            assert!(beta.contains("token-counting-2024-11-01"));
        }
    }

    #[test]
    fn fable_5_1_explicit_context_1m_obeys_account_allowlist() {
        let rewriter = Rewriter::new();
        let mut incoming = std::collections::HashMap::new();
        incoming.insert("anthropic-beta".to_string(), CTX_1M.to_string());

        let filtered = rewriter.rewrite_headers(
            &incoming,
            "/v1/messages",
            &test_account(),
            ClientType::ClaudeCode,
            "claude-fable-5-1",
            &json!({}),
        );
        assert!(!filtered.get("anthropic-beta").unwrap().contains(CTX_1M));

        let mut allowed_account = test_account();
        allowed_account.allow_1m_models = "fable".into();
        let allowed = rewriter.rewrite_headers(
            &incoming,
            "/v1/messages",
            &allowed_account,
            ClientType::ClaudeCode,
            "claude-fable-5-1",
            &json!({}),
        );
        assert!(allowed.get("anthropic-beta").unwrap().contains(CTX_1M));
    }

    #[test]
    fn haiku_non_stream_probe_uses_capture_narrow_beta() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let body = json!({
            "model": "claude-haiku-4-5-20251001",
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "count"}]
        });

        let headers = rewriter.rewrite_headers(
            &std::collections::HashMap::new(),
            "/v1/messages",
            &account,
            ClientType::API,
            "claude-haiku-4-5-20251001",
            &body,
        );

        assert_eq!(
            headers.get("anthropic-beta").unwrap(),
            HAIKU_PROBE_BETA_TOKENS
        );
    }

    #[test]
    fn haiku_streaming_title_uses_capture_narrow_beta() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let body = json!({
            "model": "claude-haiku-4-5-20251001",
            "stream": true,
            "max_tokens": 32000,
            "tools": [],
            "system": [
                {
                    "type": "text",
                    "text": "You are Claude Code. Generate a concise, sentence-case title (3-7 words) that captures the main topic or goal of this coding session."
                }
            ],
            "messages": [{"role": "user", "content": "hello"}]
        });
        let mut incoming = std::collections::HashMap::new();
        incoming.insert(
            "anthropic-beta".to_string(),
            MESSAGE_BETA_TOKENS.replace(",fallback-credit-2026-06-01", ""),
        );

        let headers = rewriter.rewrite_headers(
            &incoming,
            "/v1/messages",
            &account,
            ClientType::ClaudeCode,
            "claude-haiku-4-5-20251001",
            &body,
        );

        assert_eq!(
            headers.get("anthropic-beta").unwrap(),
            HAIKU_STREAMING_TITLE_BETA_TOKENS
        );
    }

    #[test]
    fn haiku_structured_title_uses_schema_without_prompt_marker() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let body = json!({
            "model": "claude-haiku-4-5-20251001",
            "stream": true,
            "max_tokens": 32000,
            "tools": [],
            "thinking": {"type": "disabled"},
            "output_config": {
                "format": {
                    "type": "json_schema",
                    "schema": {
                        "type": "object",
                        "properties": {"title": {"type": "string"}},
                        "required": ["title"],
                        "additionalProperties": false
                    }
                }
            },
            "messages": [{"role": "user", "content": "new title wording"}]
        });

        let headers = rewriter.rewrite_headers(
            &std::collections::HashMap::new(),
            "/v1/messages",
            &account,
            ClientType::ClaudeCode,
            "claude-haiku-4-5-20251001",
            &body,
        );

        assert!(super::is_structured_haiku_title_request(&body));
        assert_eq!(
            headers.get("anthropic-beta").unwrap(),
            HAIKU_STREAMING_TITLE_BETA_TOKENS
        );
    }

    #[test]
    fn haiku_main_request_uses_21280_beta() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let body = json!({
            "model": "claude-haiku-4-5-20251001",
            "stream": true,
            "max_tokens": 32000,
            "tools": [{"name": "Read"}],
            "diagnostics": {"previous_message_id": "msg_previous"},
            "messages": [{"role": "user", "content": "请分析这个项目"}]
        });

        let headers = rewriter.rewrite_headers(
            &std::collections::HashMap::new(),
            "/v1/messages",
            &account,
            ClientType::API,
            "claude-haiku-4-5-20251001",
            &body,
        );

        assert_eq!(
            headers.get("anthropic-beta").unwrap(),
            HAIKU_MAIN_BETA_TOKENS_2_1_280
        );
    }

    #[test]
    fn haiku_main_without_diagnostics_omits_claude_code_beta() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let body = json!({
            "model": "claude-haiku-4-5-20251001",
            "stream": true,
            "max_tokens": 32000,
            "tools": [{"name": "Read"}],
            "messages": [{"role": "user", "content": "请分析这个项目"}]
        });

        let headers = rewriter.rewrite_headers(
            &std::collections::HashMap::new(),
            "/v1/messages",
            &account,
            ClientType::API,
            "claude-haiku-4-5-20251001",
            &body,
        );

        assert_eq!(
            headers.get("anthropic-beta").unwrap(),
            HAIKU_MAIN_NO_DIAGNOSTICS_BETA_TOKENS_2_1_280
        );
        assert!(
            !headers
                .get("anthropic-beta")
                .unwrap()
                .contains("claude-code-20250219")
        );
    }

    #[test]
    fn unobserved_haiku_main_uses_generic_21260_beta() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let body = json!({
            "model": "claude-haiku-unobserved",
            "stream": true,
            "max_tokens": 32000,
            "tools": [{"name": "Read"}],
            "messages": [{"role": "user", "content": "请分析这个项目"}]
        });

        let headers = rewriter.rewrite_headers(
            &std::collections::HashMap::new(),
            "/v1/messages",
            &account,
            ClientType::API,
            "claude-haiku-unobserved",
            &body,
        );

        assert_eq!(
            headers.get("anthropic-beta").unwrap(),
            OPUS_5_5_MESSAGE_BETA_TOKENS_2_1_280
        );
    }

    #[test]
    fn haiku_non_stream_aux_uses_21257_narrow_beta() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let body = json!({
            "model": "claude-haiku-4-5-20251001",
            "stream": false,
            "max_tokens": 1024,
            "tools": [],
            "thinking": {"type": "disabled"},
            "system": [{"type": "text", "text": "auxiliary request"}],
            "messages": [{"role": "user", "content": "auxiliary input"}]
        });

        let headers = rewriter.rewrite_headers(
            &std::collections::HashMap::new(),
            "/v1/messages",
            &account,
            ClientType::ClaudeCode,
            "claude-haiku-4-5-20251001",
            &body,
        );

        assert_eq!(
            headers.get("anthropic-beta").unwrap(),
            HAIKU_NON_STREAM_AUX_BETA_TOKENS_2_1_257
        );
    }

    #[test]
    fn opus_claude_code_headers_preserve_context_1m_when_allowed() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let mut incoming = std::collections::HashMap::new();
        incoming.insert("anthropic-beta".to_string(), CTX_1M.to_string());

        let headers = rewriter.rewrite_headers(
            &incoming,
            "/v1/messages",
            &account,
            ClientType::ClaudeCode,
            "claude-opus-4-8[1m]",
            &json!({}),
        );
        let beta = headers.get("anthropic-beta").unwrap();

        assert!(beta.contains(CTX_1M));
        assert!(beta.contains("claude-code-20250219"));
        assert!(!beta.contains("server-side-fallback-2026-06-01"));
    }

    #[test]
    fn event_logging_session_fields_use_read_only_upstream_mapping() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let mut session_map = HashMap::new();
        session_map.insert("real-session".to_string(), "upstream-session".to_string());
        let rewrite = UpstreamSessionRewrite {
            message: None,
            telemetry_session_map: session_map,
        };
        let body = json!({
            "session_id": "real-session",
            "metadata": {
                "parentSessionId": "real-session"
            },
            "events": [{
                "session_id": "real-session",
                "event_data": {
                    "parent_session_id": "real-session",
                    "nested": { "sessionId": "real-session" }
                }
            }]
        });

        let out = rewriter.rewrite_non_generation_body(
            &serde_json::to_vec(&body).unwrap(),
            "/api/event_logging/v2/batch",
            &account,
            ClientType::ClaudeCode,
            &rewrite,
        );
        let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();

        assert_eq!(parsed["session_id"], json!("upstream-session"));
        assert_eq!(
            parsed["metadata"]["parentSessionId"],
            json!("upstream-session")
        );
        assert_eq!(parsed["events"][0]["session_id"], json!("upstream-session"));
        assert_eq!(
            parsed["events"][0]["event_data"]["parent_session_id"],
            json!("upstream-session")
        );
        assert_eq!(
            parsed["events"][0]["event_data"]["nested"]["sessionId"],
            json!("upstream-session")
        );
    }

    #[test]
    fn event_logging_session_fields_rewrite_without_events_array() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let mut session_map = HashMap::new();
        session_map.insert("real-session".to_string(), "upstream-session".to_string());
        let rewrite = UpstreamSessionRewrite {
            message: None,
            telemetry_session_map: session_map,
        };
        let body = json!({
            "session_id": "real-session",
            "metadata": {
                "parentSessionId": "real-session"
            }
        });

        let out = rewriter.rewrite_non_generation_body(
            &serde_json::to_vec(&body).unwrap(),
            "/api/event_logging/v2/batch",
            &account,
            ClientType::ClaudeCode,
            &rewrite,
        );
        let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();

        assert_eq!(parsed["session_id"], json!("upstream-session"));
        assert_eq!(
            parsed["metadata"]["parentSessionId"],
            json!("upstream-session")
        );
    }

    #[test]
    fn client_type_uses_claude_code_ua_as_authoritative_signal() {
        let valid_json_user_id = json!({
            "device_id": "device-1",
            "account_uuid": "550e8400-e29b-41d4-a716-446655440000",
            "session_id": "123e4567-e89b-12d3-a456-426614174000"
        })
        .to_string();
        let valid_legacy_user_id = "user_a1b2c3d4_account_550e8400-e29b-41d4-a716-446655440000_session_123e4567-e89b-12d3-a456-426614174000";

        assert_eq!(
            super::detect_client_type(
                "claude-cli/2.1.156 (external, cli)",
                "/v1/messages",
                &json!({"metadata": {"user_id": valid_json_user_id}})
            ),
            ClientType::ClaudeCode
        );
        assert_eq!(
            super::detect_client_type(
                "Claude-Code/2.1.156",
                "/v1/messages",
                &json!({"metadata": {"user_id": valid_legacy_user_id}})
            ),
            ClientType::ClaudeCode
        );
        assert_eq!(
            super::detect_client_type(
                "curl/8.0",
                "/v1/messages",
                &json!({"metadata": {"user_id": valid_legacy_user_id}})
            ),
            ClientType::API
        );
        assert_eq!(
            super::detect_client_type(
                "claude-cli/2.1.156",
                "/v1/messages",
                &json!({"metadata": {"user_id": "session_abc"}})
            ),
            ClientType::ClaudeCode
        );
        assert_eq!(
            super::detect_client_type(
                "claude-cli/2.1.156",
                "/v1/messages",
                &json!({"messages": []})
            ),
            ClientType::ClaudeCode
        );
        assert_eq!(
            super::detect_client_type(
                "claude-cli/2.1.156",
                "/api/event_logging/2024-06-01/events",
                &json!({"events": []})
            ),
            ClientType::ClaudeCode
        );
    }

    #[test]
    fn metadata_user_id_diagnostic_treats_json_session_as_present() {
        let user_id = json!({
            "device_id": "device-1",
            "account_uuid": "not-a-uuid",
            "session_id": "123e4567-e89b-12d3-a456-426614174000"
        })
        .to_string();

        let diag = super::claude_code_metadata_user_id_diagnostic(
            &json!({"metadata": {"user_id": user_id}}),
        );
        let summary = diag.human_summary();

        assert!(summary.starts_with("present("), "{summary}");
        assert!(summary.contains("reason=json_session_present"), "{summary}");
        assert!(
            summary.contains("json_fields=device:Y/account:Y/session:Y"),
            "{summary}"
        );
        assert!(summary.contains("uuid=account:N/session:Y"), "{summary}");
    }

    #[test]
    fn message_beta_tokens_include_cache_features_without_forcing_1m() {
        let account = Account {
            allow_1m_models: String::new(),
            ..test_account()
        };
        let rewriter = Rewriter::new();
        let mut incoming = std::collections::HashMap::new();
        incoming.insert(
            "anthropic-beta".to_string(),
            "context-1m-2025-08-07,extended-cache-ttl-2025-04-11".to_string(),
        );

        let headers = rewriter.rewrite_headers(
            &incoming,
            "/v1/messages",
            &account,
            ClientType::ClaudeCode,
            "claude-sonnet-4-6",
            &json!({}),
        );
        let beta = headers.get("anthropic-beta").unwrap();

        assert!(beta.contains("extended-cache-ttl-2025-04-11"));
        assert!(beta.contains("cache-diagnosis-2026-04-07"));
        assert!(!beta.contains("context-1m-2025-08-07"));
    }

    #[test]
    fn title_fallback_beta_matches_capture_variants_in_both_client_modes() {
        let fixture: serde_json::Value = serde_json::from_str(include_str!(
            "../../tests/fixtures/claude-code-2.1.260-header-compat.json"
        ))
        .unwrap();
        let rewriter = Rewriter::new();
        let body = json!({
            "model": "claude-haiku-4-5-20251001",
            "max_tokens": 32000,
            "stream": true,
            "tools": [],
            "thinking": {"type": "disabled"},
            "output_config": {"format": {
                "type": "json_schema",
                "schema": {
                    "type": "object",
                    "properties": {"title": {"type": "string"}},
                    "required": ["title"],
                    "additionalProperties": false
                }
            }},
            "messages": [{"role": "user", "content": "合成标题样本"}]
        });
        for version in ["2.1.257", "2.1.260"] {
            let mut account = test_account_with_profile(version);
            account.allow_fast_mode = true;
            account.allow_1m_models = "*".to_string();
            for case in fixture["title_variants"].as_array().unwrap() {
                let optional = case["optional_beta"].as_str().unwrap();
                let reversed = optional.split(',').rev().collect::<Vec<_>>().join(", ");
                // 刻意混入重复、乱序、相似未知 token 及已放行的能力，验证标题窄画像边界。
                let incoming = HashMap::from([(
                    "AnThRoPiC-BeTa".to_string(),
                    format!(
                        "{reversed}, {optional},claude-code-20250219,{FAST_MODE},{CTX_1M},server-side-fallback-2026-06-01,fallback-credit-2026-06-01-extra,client-extra"
                    ),
                )]);
                for client_type in [ClientType::ClaudeCode, ClientType::API] {
                    let headers = rewriter.rewrite_headers(
                        &incoming,
                        "/v1/messages",
                        &account,
                        client_type,
                        "claude-haiku-4-5-20251001",
                        &body,
                    );
                    assert_eq!(
                        headers.get("anthropic-beta").map(String::as_str),
                        case["expected_beta"].as_str(),
                        "{version} {client_type:?} {optional}"
                    );
                }
            }
        }
    }

    #[test]
    fn title_fallback_fix_keeps_probe_and_rollback_profiles_narrow() {
        let rewriter = Rewriter::new();
        let incoming = HashMap::from([(
            "anthropic-beta".to_string(),
            "server-side-fallback-2026-07-01,fallback-credit-2026-06-01".to_string(),
        )]);
        for version in [
            "2.1.173", "2.1.185", "2.1.187", "2.1.195", "2.1.197", "2.1.220", "2.1.257", "2.1.260",
        ] {
            let account = test_account_with_profile(version);
            for client_type in [ClientType::ClaudeCode, ClientType::API] {
                let probe = rewriter.rewrite_headers(
                    &incoming,
                    "/v1/messages",
                    &account,
                    client_type,
                    "claude-haiku-4-5-20251001",
                    &json!({"max_tokens": 1, "messages": [{"role": "user", "content": "合成探针"}]}),
                );
                assert_eq!(probe["anthropic-beta"], HAIKU_PROBE_BETA_TOKENS);
                if !matches!(version, "2.1.257" | "2.1.260") {
                    let title = rewriter.rewrite_headers(
                        &incoming,
                        "/v1/messages",
                        &account,
                        client_type,
                        "claude-haiku-4-5-20251001",
                        &json!({
                            "max_tokens": 32000,
                            "system": "Generate a concise, sentence-case title (3-7 words)",
                            "messages": [{"role": "user", "content": "合成标题样本"}]
                        }),
                    );
                    assert_eq!(title["anthropic-beta"], HAIKU_STREAMING_TITLE_BETA_TOKENS);
                }
            }
        }
    }

    #[test]
    fn auxiliary_endpoint_ua_and_beta_match_capture_in_both_client_modes() {
        let fixture: serde_json::Value = serde_json::from_str(include_str!(
            "../../tests/fixtures/claude-code-2.1.260-header-compat.json"
        ))
        .unwrap();
        let rewriter = Rewriter::new();
        let incoming = HashMap::from([
            ("User-Agent".to_string(), "claude-cli/2.1.173".to_string()),
            (
                "AnThRoPiC-BeTa".to_string(),
                format!("{MESSAGE_BETA_TOKENS},client-extra"),
            ),
        ]);
        for version in ["2.1.257", "2.1.260"] {
            let account = test_account_with_profile(version);
            for case in fixture["endpoints"].as_array().unwrap() {
                let path = case["path"].as_str().unwrap();
                for client_type in [ClientType::ClaudeCode, ClientType::API] {
                    let headers = rewriter.rewrite_headers(
                        &incoming,
                        path,
                        &account,
                        client_type,
                        "",
                        &json!({}),
                    );
                    assert_eq!(
                        headers["User-Agent"],
                        case["user_agent"]
                            .as_str()
                            .unwrap()
                            .replace("{version}", version),
                        "{path} {version} {client_type:?}"
                    );
                    assert_eq!(
                        headers.get("anthropic-beta").map(String::as_str),
                        case["beta"].as_str(),
                        "{path} {version} {client_type:?}"
                    );
                }
            }
        }
    }

    #[test]
    fn auxiliary_endpoint_fix_preserves_unknown_paths_and_rollback() {
        let rewriter = Rewriter::new();
        let account = test_account();
        for path in [
            "/v1/code/sessions-extra",
            "/v1/code/sessions/synthetic/worker/new-feature",
            "/v1/code/sessions/synthetic/client/presence-extra",
            "/v1/code/sessions//worker",
            "/v1/sessions/",
            "/v1/sessions/synthetic/",
            "/v1/sessions/synthetic/new-feature",
            "/v1/sessions/synthetic/archive/extra",
            "/api/claude_code/notification/preferences-extra",
            "/v1/ultrareview/quota-extra",
        ] {
            let headers = rewriter.rewrite_headers(
                &HashMap::new(),
                path,
                &account,
                ClientType::API,
                "",
                &json!({}),
            );
            assert_eq!(headers["User-Agent"], claude_cli_user_agent(TEST_VERSION));
            assert_eq!(
                headers["anthropic-beta"], OPUS_5_5_MESSAGE_BETA_TOKENS_2_1_280,
                "{path}"
            );
        }
        for version in [
            "2.1.173", "2.1.185", "2.1.187", "2.1.195", "2.1.197", "2.1.220",
        ] {
            let account = test_account_with_profile(version);
            let headers = rewriter.rewrite_headers(
                &HashMap::new(),
                "/v1/sessions/synthetic",
                &account,
                ClientType::API,
                "",
                &json!({}),
            );
            assert_eq!(headers["User-Agent"], claude_cli_user_agent(version));
            assert_eq!(
                headers["anthropic-beta"],
                profile_for_key(version)
                    .unwrap()
                    .request
                    .message_beta_tokens
            );
        }
    }

    #[test]
    fn endpoint_headers_use_distinct_profiles() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let empty = std::collections::HashMap::new();
        let body = json!({});

        let event_headers = rewriter.rewrite_headers(
            &empty,
            "/api/event_logging/v2/batch",
            &account,
            ClientType::API,
            "",
            &body,
        );
        assert_eq!(
            event_headers.get("User-Agent").unwrap(),
            claude_code_user_agent(TEST_VERSION).as_str()
        );
        assert_eq!(event_headers.get("x-service-name").unwrap(), "claude-code");
        assert_eq!(
            event_headers.get("anthropic-beta").unwrap(),
            "oauth-2025-04-20"
        );

        let legacy_event_headers = rewriter.rewrite_headers(
            &empty,
            "/api/event_logging/batch",
            &account,
            ClientType::API,
            "",
            &body,
        );
        assert_eq!(
            legacy_event_headers.get("anthropic-beta").unwrap(),
            "oauth-2025-04-20"
        );

        let eval_headers = rewriter.rewrite_headers(
            &empty,
            "/api/eval/sdk-zAZezfDKGoZuXXKe",
            &account,
            ClientType::API,
            "",
            &body,
        );
        assert_eq!(eval_headers.get("User-Agent").unwrap(), "Bun/1.4.3");

        let trigger_headers = rewriter.rewrite_headers(
            &empty,
            "/v1/code/triggers",
            &account,
            ClientType::API,
            "",
            &body,
        );
        assert_eq!(
            trigger_headers.get("anthropic-beta").unwrap(),
            "ccr-triggers-2026-01-30"
        );
        assert_eq!(
            trigger_headers.get("anthropic-client-platform").unwrap(),
            "claude_code_cli"
        );
        assert_eq!(
            trigger_headers.get("x-organization-uuid").unwrap(),
            "org-uuid"
        );

        let mcp_headers = rewriter.rewrite_headers(
            &empty,
            "/v1/mcp_servers",
            &account,
            ClientType::API,
            "",
            &body,
        );
        assert_eq!(
            mcp_headers.get("anthropic-beta").unwrap(),
            "mcp-servers-2025-12-04"
        );
        assert_eq!(mcp_headers.get("User-Agent").unwrap(), "axios/1.15.2");
        assert_eq!(
            mcp_headers
                .get("anthropic-mcp-client-capabilities")
                .unwrap(),
            profile_for_key("2.1.280")
                .unwrap()
                .endpoints
                .mcp_client_capabilities()
        );
        assert_eq!(
            mcp_headers.get("mcp-protocol-version").unwrap(),
            MCP_PROTOCOL_VERSION
        );

        let mut incoming_mcp_headers = std::collections::HashMap::new();
        incoming_mcp_headers.insert("User-Agent".to_string(), "claude-cli/2.1.172".to_string());
        incoming_mcp_headers.insert("anthropic-beta".to_string(), "client-token".to_string());
        let cc_mcp_headers = rewriter.rewrite_headers(
            &incoming_mcp_headers,
            "/v1/mcp_servers",
            &account,
            ClientType::ClaudeCode,
            "",
            &body,
        );
        assert_eq!(
            cc_mcp_headers
                .get("anthropic-mcp-client-capabilities")
                .unwrap(),
            profile_for_key("2.1.280")
                .unwrap()
                .endpoints
                .mcp_client_capabilities()
        );
        assert_eq!(
            cc_mcp_headers.get("mcp-protocol-version").unwrap(),
            MCP_PROTOCOL_VERSION
        );

        let registry_headers = rewriter.rewrite_headers(
            &empty,
            "/mcp-registry/v0/servers",
            &account,
            ClientType::API,
            "",
            &body,
        );
        assert!(registry_headers.get("anthropic-beta").is_none());

        let oauth_headers = rewriter.rewrite_headers(
            &empty,
            "/api/oauth/account/settings",
            &account,
            ClientType::API,
            "",
            &body,
        );
        assert_eq!(
            oauth_headers.get("anthropic-beta").unwrap(),
            "oauth-2025-04-20"
        );
        assert_eq!(
            oauth_headers.get("User-Agent").unwrap(),
            claude_cli_user_agent(TEST_VERSION).as_str()
        );

        let penguin_headers = rewriter.rewrite_headers(
            &empty,
            "/api/claude_code_penguin_mode",
            &account,
            ClientType::API,
            "",
            &body,
        );
        assert_eq!(
            penguin_headers.get("anthropic-beta").unwrap(),
            "oauth-2025-04-20"
        );
        assert_eq!(penguin_headers.get("User-Agent").unwrap(), "axios/1.15.2");
    }

    #[test]
    fn endpoint_wire_order_matches_current_capture() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let empty = std::collections::HashMap::new();
        let body = json!({
            "metadata": {
                "user_id": json!({
                    "device_id": "device-1",
                    "account_uuid": "account-uuid",
                    "session_id": "session-1"
                }).to_string()
            }
        });

        let mut message_headers = rewriter.rewrite_headers(
            &empty,
            "/v1/messages",
            &account,
            ClientType::API,
            "claude-opus-4-8",
            &body,
        );
        message_headers.insert("Authorization".into(), "Bearer redacted".into());
        assert_eq!(
            ordered_header_names("/v1/messages", &message_headers),
            vec![
                "Accept",
                "Authorization",
                "Content-Type",
                "User-Agent",
                "X-Claude-Code-Session-Id",
                "X-Stainless-Arch",
                "X-Stainless-Lang",
                "X-Stainless-OS",
                "X-Stainless-Package-Version",
                "X-Stainless-Retry-Count",
                "X-Stainless-Runtime",
                "X-Stainless-Runtime-Version",
                "X-Stainless-Timeout",
                "anthropic-beta",
                "anthropic-dangerous-direct-browser-access",
                "anthropic-version",
                "x-app",
                "x-client-request-id",
                "Connection",
                "Host",
                "Accept-Encoding",
            ]
        );

        let mut event_headers = rewriter.rewrite_headers(
            &empty,
            "/api/event_logging/v2/batch",
            &account,
            ClientType::API,
            "",
            &json!({}),
        );
        event_headers.insert("Authorization".into(), "Bearer redacted".into());
        assert_eq!(
            ordered_header_names("/api/event_logging/v2/batch", &event_headers),
            vec![
                "Accept",
                "Accept-Encoding",
                "Authorization",
                "Content-Type",
                "User-Agent",
                "anthropic-beta",
                "x-service-name",
                "Connection",
                "Host",
            ]
        );

        let mut eval_headers = rewriter.rewrite_headers(
            &empty,
            "/api/eval/sdk-zAZezfDKGoZuXXKe",
            &account,
            ClientType::API,
            "",
            &json!({}),
        );
        eval_headers.insert("Authorization".into(), "Bearer redacted".into());
        assert_eq!(
            ordered_header_names("/api/eval/sdk-zAZezfDKGoZuXXKe", &eval_headers),
            vec![
                "Authorization",
                "Content-Type",
                "anthropic-beta",
                "Connection",
                "User-Agent",
                "Accept",
                "Host",
                "Accept-Encoding",
            ]
        );

        let mut trigger_headers = rewriter.rewrite_headers(
            &empty,
            "/v1/code/triggers",
            &account,
            ClientType::API,
            "",
            &json!({}),
        );
        trigger_headers.insert("Authorization".into(), "Bearer redacted".into());
        assert_eq!(
            ordered_header_names("/v1/code/triggers", &trigger_headers),
            vec![
                "Accept",
                "Accept-Encoding",
                "Authorization",
                "Content-Type",
                "User-Agent",
                "anthropic-beta",
                "anthropic-client-platform",
                "anthropic-version",
                "x-organization-uuid",
                "Connection",
                "Host",
            ]
        );

        let mut mcp_headers = rewriter.rewrite_headers(
            &empty,
            "/v1/mcp_servers",
            &account,
            ClientType::API,
            "",
            &json!({}),
        );
        mcp_headers.insert("Authorization".into(), "Bearer redacted".into());
        assert_eq!(
            ordered_header_names("/v1/mcp_servers", &mcp_headers),
            vec![
                "Accept",
                "Accept-Encoding",
                "Authorization",
                "Content-Type",
                "User-Agent",
                "anthropic-beta",
                "anthropic-mcp-client-capabilities",
                "anthropic-version",
                "mcp-protocol-version",
                "Connection",
                "Host",
            ]
        );
    }

    #[test]
    fn get_profile_omits_content_type_when_capture_has_none() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let empty = std::collections::HashMap::new();
        let body = json!({});

        for path in [
            "/api/oauth/account/settings",
            "/api/claude_code_grove",
            "/api/claude_code_penguin_mode",
            "/mcp-registry/v0/servers",
        ] {
            let headers =
                rewriter.rewrite_headers(&empty, path, &account, ClientType::API, "", &body);
            assert!(
                !headers.contains_key("content-type"),
                "{} should not include content-type",
                path
            );
        }
    }

    fn ordered_header_names(
        path: &str,
        headers: &std::collections::HashMap<String, String>,
    ) -> Vec<String> {
        ordered_anthropic_headers(path, headers)
            .into_iter()
            .map(|(name, _)| name)
            .collect()
    }

    #[test]
    fn growthbook_rewrite_adds_current_attributes() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let body = json!({
            "attributes": {
                "apiBaseUrlHost": "proxy.local",
                "platform": "darwin",
                "appVersion": "old"
            }
        });
        let out = rewriter.rewrite_non_generation_body(&serde_json::to_vec(&body).unwrap(), "/api/eval/sdk-zAZezfDKGoZuXXKe", &account, ClientType::ClaudeCode, &UpstreamSessionRewrite::default());
        let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();
        let attrs = parsed.get("attributes").unwrap();
        assert_eq!(attrs.get("id").unwrap(), "device-1");
        assert!(attrs.get("email").is_none());
        assert_eq!(attrs.get("userType").unwrap(), "external");
        assert_eq!(
            attrs.get("rateLimitTier").unwrap(),
            "default_claude_max_20x"
        );
        assert_eq!(attrs.get("entrypoint").unwrap(), "cli");
        assert_eq!(attrs.get("appVersion").unwrap(), TEST_VERSION);
        assert!(parsed.get("forcedVariations").unwrap().is_object());
        assert!(parsed.get("forcedFeatures").unwrap().is_array());
        assert_eq!(parsed.get("url").unwrap(), "");
        assert!(attrs.get("apiBaseUrlHost").is_none());
    }

    #[test]
    fn growthbook_rewrite_uses_2173_payload_shape() {
        let account = test_account_with_profile("2.1.173");
        let rewriter = Rewriter::new();
        let body = json!({
            "attributes": {
                "email": "old@example.com",
                "apiBaseUrlHost": "proxy.local"
            },
            "forcedVariations": {},
            "forcedFeatures": [],
            "url": "",
        });

        let out = rewriter.rewrite_non_generation_body(&serde_json::to_vec(&body).unwrap(), "/api/eval/sdk-zAZezfDKGoZuXXKe", &account, ClientType::ClaudeCode, &UpstreamSessionRewrite::default());
        let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();
        let attrs = parsed.get("attributes").unwrap();

        assert_eq!(attrs.get("email").unwrap(), "user@example.com");
        assert_eq!(attrs.get("appVersion").unwrap(), "2.1.173");
        assert!(parsed.get("forcedVariations").is_none());
        assert!(parsed.get("forcedFeatures").unwrap().is_object());
        assert!(parsed.get("url").is_none());
    }

    #[test]
    fn event_logging_v2_path_is_rewritten() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let process = {
            let process = json!({
                "uptime": 12.0,
                "rss": 999,
                "heapTotal": 999,
                "heapUsed": 999,
                "external": 999,
                "arrayBuffers": 999,
                "constrainedMemory": 999,
            });
            base64::engine::general_purpose::STANDARD.encode(serde_json::to_vec(&process).unwrap())
        };
        let body = json!({
            "events": [{
                "event_type": "ClaudeCodeInternalEvent",
                "event_data": {
                    "device_id": "old",
                    "email": "old@example.com",
                    "account_uuid": "old-account",
                    "organization_uuid": "old-org",
                    "env": {},
                    "process": process,
                    "additional_metadata": "",
                    "user_attributes": "{\"id\":\"old\",\"apiBaseUrlHost\":\"proxy.local\"}"
                }
            }]
        });
        let out = rewriter.rewrite_non_generation_body(&serde_json::to_vec(&body).unwrap(), "/api/event_logging/v2/batch", &account, ClientType::ClaudeCode, &UpstreamSessionRewrite::default());
        let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();
        let event = &parsed["events"][0]["event_data"];
        assert_eq!(event["device_id"], "device-1");
        assert!(event.get("email").is_none());
        assert_eq!(event["account_uuid"], "account-uuid");
        assert_eq!(event["organization_uuid"], "org-uuid");
        let attrs: serde_json::Value =
            serde_json::from_str(event["user_attributes"].as_str().unwrap()).unwrap();
        assert!(attrs.get("email").is_none());
        assert_eq!(attrs["userType"], "external");
        assert!(attrs.get("apiBaseUrlHost").is_none());

        let rewritten_process_b64 = event["process"].as_str().unwrap();
        let rewritten_process_bytes = base64::engine::general_purpose::STANDARD
            .decode(rewritten_process_b64)
            .unwrap();
        let rewritten_process: serde_json::Value =
            serde_json::from_slice(&rewritten_process_bytes).unwrap();
        assert_eq!(rewritten_process["uptime"], 12.0);
        assert!(
            rewritten_process["heapUsed"].as_i64().unwrap()
                <= rewritten_process["heapTotal"].as_i64().unwrap()
        );
        assert_eq!(rewritten_process["constrainedMemory"], 0);
    }

    #[test]
    fn observed_cli_process_removes_client_heap_and_internal_metadata() {
        let mut account = test_account();
        account.canonical_process = json!({"constrained_memory": 1610612736_i64, "observation": {
            "source": "v3:procfs:cli", "environment_id": "a".repeat(32), "cli_version": "2.1.293",
            "observed_at": 100.0, "sampled_at": null, "sample_count": 0,
            "rss_bytes": null, "rss_min_bytes": null, "rss_max_bytes": null
        }});
        let profile = device_profile(&account);
        let original = json!({"uptime": 12.0, "rss": 999, "heapTotal": 999, "cpuPercent": 12});
        let encoded = base64::engine::general_purpose::STANDARD
            .encode(serde_json::to_vec(&original).unwrap());
        for value in [original, json!(encoded)] {
            let rewritten = super::rewrite_process(&value, &profile);
            let decoded = if let Some(encoded) = rewritten.as_str() {
                serde_json::from_slice(
                    &base64::engine::general_purpose::STANDARD
                        .decode(encoded)
                        .unwrap(),
                )
                .unwrap()
            } else {
                rewritten
            };
            assert_eq!(decoded, json!({"constrainedMemory": 1610612736_i64}));
        }
    }

    #[test]
    fn event_logging_2187_env_preserves_bun_and_shell_profile() {
        let account = test_account();
        let rewriter = Rewriter::new();
        let body = json!({
            "events": [{
                "event_type": "ClaudeCodeInternalEvent",
                "event_data": {
                    "env": {
                        "is_running_with_bun": true,
                        "shell": "bash"
                    }
                }
            }]
        });

        let out = rewriter.rewrite_non_generation_body(&serde_json::to_vec(&body).unwrap(), "/api/event_logging/v2/batch", &account, ClientType::ClaudeCode, &UpstreamSessionRewrite::default());
        let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();
        let env = &parsed["events"][0]["event_data"]["env"];

        assert_eq!(env["version"], TEST_VERSION);
        assert_eq!(env["shell"], "bash");
        assert_eq!(env["is_running_with_bun"], true);
    }

    #[test]
    fn event_logging_rewrite_uses_2173_shape() {
        let account = test_account_with_profile("2.1.173");
        let rewriter = Rewriter::new();
        let body = json!({
            "events": [{
                "event_type": "ClaudeCodeInternalEvent",
                "event_data": {
                    "device_id": "old",
                    "email": "old@example.com",
                    "env": {},
                    "user_attributes": "{\"email\":\"old@example.com\"}"
                }
            }]
        });

        let out = rewriter.rewrite_non_generation_body(&serde_json::to_vec(&body).unwrap(), "/api/event_logging/v2/batch", &account, ClientType::ClaudeCode, &UpstreamSessionRewrite::default());
        let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();
        let event = &parsed["events"][0]["event_data"];
        let attrs: serde_json::Value =
            serde_json::from_str(event["user_attributes"].as_str().unwrap()).unwrap();

        assert_eq!(event["email"], "user@example.com");
        assert_eq!(event["env"]["version"], "2.1.173");
        assert_eq!(attrs["email"], "user@example.com");
    }

    #[test]
    fn cch_seed_is_versioned() {
        assert_eq!(cch_attestation_seed(TEST_VERSION), 0x4D659218E32A3268);
        assert_eq!(cch_attestation_seed("2.1.156"), 0x4D659218E32A3268);
        assert_eq!(cch_attestation_seed("2.1.169"), 0x4D659218E32A3268);
        assert_eq!(cch_attestation_seed("2.1.172"), 0x4D659218E32A3268);
        assert_eq!(cch_attestation_seed("2.1.173"), 0x4D659218E32A3268);
        assert_eq!(cch_attestation_seed("2.1.185"), 0x4D659218E32A3268);
        assert_eq!(cch_attestation_seed("2.1.187"), 0x4D659218E32A3268);
        assert_eq!(cch_attestation_seed("2.1.195"), 0x4D659218E32A3268);
        assert_eq!(cch_attestation_seed("2.1.197"), 0x4D659218E32A3268);
        assert_eq!(cch_attestation_seed("2.1.220"), 0x4D659218E32A3268);
        assert_eq!(cch_attestation_seed("2.1.257"), 0x4D659218E32A3268);
        assert_eq!(cch_attestation_seed("2.1.260"), 0x4D659218E32A3268);
        assert_eq!(cch_attestation_seed("2.1.280"), 0x4D659218E32A3268);
        assert_eq!(cch_attestation_seed("2.1.81"), 0x6E52736AC806831E);
        assert_eq!(cch_attestation_seed("2.1.999"), 0x6E52736AC806831E);
    }

    #[test]
    fn cch_initial_seal_preserves_user_placeholder_before_billing() {
        let body = r#"{"messages":[{"role":"user","content":"示例 cch=00000"}],"system":[{"type":"text","text":"x-anthropic-billing-header: cc_version=2.1.293.abc; cc_entrypoint=cli; cch=00000;"}]}"#.as_bytes();
        let output = compute_cch_attestation(body.to_vec(), "2.1.293");
        let parsed: serde_json::Value = serde_json::from_slice(&output).unwrap();

        assert_eq!(parsed["messages"][0]["content"], "示例 cch=00000");
        assert!(
            !parsed["system"][0]["text"]
                .as_str()
                .unwrap()
                .contains("cch=00000")
        );
    }

    #[test]
    fn cch_duplicate_json_fields_and_escaped_values_do_not_fall_back() {
        let billing = r#""x-anthropic-billing-header: cc_version=2.1.293.abc; cc_entrypoint=cli; cch=00000;""#;
        let systems = [
            format!(r#""system":{billing},"system":{billing}"#),
            format!(r#""system":{billing},"\u0073ystem":{billing}"#),
            format!(r#""system":[{{"type":"text","text":{billing},"text":{billing}}}]"#),
            format!(r#""system":[{{"type":"text","\u0074ype":"text","text":{billing}}}]"#),
            format!(
                r#""system":{}"#,
                billing.replace("cch=00000", r"cch=\u00300000")
            ),
            format!(
                r#""system":{}"#,
                billing.replace("cch=00000", r"\u0063ch=00000")
            ),
        ];
        for system in systems {
            let raw = format!(
                r#"{{"messages":[{{"role":"user","content":"cch=00000 cch=12345"}}],{system}}}"#
            )
            .into_bytes();
            assert_eq!(compute_cch_attestation(raw.clone(), "2.1.293"), raw);
            assert_eq!(super::refresh_cch_attestation(raw.clone(), "2.1.293"), raw);
        }
    }

    /// 原始偏移映射覆盖短转义、不同 UTF-8 宽度和 UTF-16 代理对。
    #[test]
    fn cch_raw_offset_preserves_json_escape_boundaries() {
        for raw in [
            r#""中文😀 cch=00000;""#,
            r#""\"\\\/\b\f\n\r\t cch=00000;""#,
            r#""\u0020\u007F\u0080\u07FF\u0800\u4e2d\u6587 cch=00000;""#,
            r#""\uD83D\uDE00\uD800\uDC00\uDBFF\uDFFF cch=00000;""#,
        ] {
            let decoded: String = serde_json::from_str(raw).unwrap();
            let offset = decoded.find("cch=00000").unwrap();
            assert_eq!(
                super::json_string_raw_offset(raw.as_bytes(), offset),
                raw.find("cch=00000"),
                "{raw}"
            );
        }
        let raw = br#""\uD83D\uDE00cch=00000;""#;
        for offset in 1..4 {
            assert_eq!(super::json_string_raw_offset(raw, offset), None);
        }
    }

    /// 大量字段值中的同名示例不能影响唯一目标，也不能改写其它原始字节。
    #[test]
    fn cch_many_decoys_preserve_exact_bytes_and_unicode_offsets() {
        for count in [4096, 8192] {
            let text = format!(
                "x-anthropic-billing-header: cc_version=2.1.293.abc; cc_entrypoint=cli; note=中文😀\\\"/; {}cch=00000;",
                "note=cch=00000; ".repeat(count)
            );
            let raw = serde_json::to_string(&json!({"system":[{"type":"text","text":text}]}))
                .unwrap()
                .replace("中文😀", r"\u4e2d\u6587\uD83D\uDE00")
                .into_bytes();
            let position = raw
                .windows(b"cch=00000".len())
                .rposition(|bytes| bytes == b"cch=00000")
                .unwrap()
                + 4;
            let mut expected = raw.clone();
            let hash = xxh64(&raw, 0x4D659218E32A3268);
            expected[position..position + 5]
                .copy_from_slice(format!("{:05x}", hash & 0xFFFFF).as_bytes());
            assert_eq!(compute_cch_attestation(raw, "2.1.293"), expected);
        }
    }

    #[test]
    fn cch_rewrite_uses_2169_seed() {
        let body = br#"{"system":[{"type":"text","text":"x-anthropic-billing-header: cc_version=2.1.169.b94; cc_entrypoint=cli; cch=00000;"}],"messages":[]}"#;
        let out = compute_cch_attestation(body.to_vec(), "2.1.169");
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains("cch=27300"));
    }

    #[test]
    fn cch_2172_2173_2185_and_2187_opus_normalize_top_level_model_and_max_tokens() {
        let body = br#"{"model":"claude-opus-4-8","max_tokens":64000,"system":[{"type":"text","text":"x-anthropic-billing-header: cc_version=2.1.173.b94; cc_entrypoint=cli; cch=00000;"}],"messages":[]}"#;
        let normalized = cch_attestation_input(body, "2.1.173");

        assert_eq!(
            normalized,
            br#"{"model":"","system":[{"type":"text","text":"x-anthropic-billing-header: cc_version=2.1.173.b94; cc_entrypoint=cli; cch=00000;"}],"messages":[]}"#
        );
        assert_eq!(cch_attestation_input(body, "2.1.172"), normalized);
        assert_eq!(cch_attestation_input(body, "2.1.185"), normalized);
        assert_eq!(cch_attestation_input(body, "2.1.187"), normalized);
        assert_eq!(cch_attestation_input(body, "2.1.195"), normalized);
        assert_eq!(cch_attestation_input(body, "2.1.197"), normalized);
        assert_eq!(cch_attestation_input(body, "2.1.220"), normalized);

        let out = compute_cch_attestation(body.to_vec(), "2.1.173");
        let expected_hash = xxhash_rust::xxh64::xxh64(&normalized, cch_attestation_seed("2.1.173"));
        let expected_cch = format!("cch={:05x}", expected_hash & 0xFFFFF);
        assert!(String::from_utf8(out).unwrap().contains(&expected_cch));
    }

    #[test]
    fn cch_2172_2173_2185_and_2187_fable_normalize_top_level_fallbacks_only() {
        let body = br#"{"model":"claude-fable-5","max_tokens":64000,"tools":[{"name":"Nested","input_schema":{"type":"object","properties":{"fallbacks":{"model":"keep-nested"},"max_tokens":{"type":"integer"}}}}],"fallbacks":[{"model":"claude-opus-4-8"}],"system":[{"type":"text","text":"x-anthropic-billing-header: cc_version=2.1.173.b94; cc_entrypoint=cli; cch=00000;"}],"messages":[{"role":"user","content":[{"type":"text","text":"nested model and fallbacks stay"}]}]}"#;
        let normalized = String::from_utf8(cch_attestation_input(body, "2.1.173")).unwrap();
        let normalized_2172 = String::from_utf8(cch_attestation_input(body, "2.1.172")).unwrap();
        let normalized_2185 = String::from_utf8(cch_attestation_input(body, "2.1.185")).unwrap();
        let normalized_2187 = String::from_utf8(cch_attestation_input(body, "2.1.187")).unwrap();
        let normalized_2195 = String::from_utf8(cch_attestation_input(body, "2.1.195")).unwrap();
        let normalized_2197 = String::from_utf8(cch_attestation_input(body, "2.1.197")).unwrap();
        let normalized_21220 = String::from_utf8(cch_attestation_input(body, "2.1.220")).unwrap();

        assert_eq!(normalized_2172, normalized);
        assert_eq!(normalized_2185, normalized);
        assert_eq!(normalized_2187, normalized);
        assert_eq!(normalized_2195, normalized);
        assert_eq!(normalized_2197, normalized);
        assert_eq!(normalized_21220, normalized);
        assert!(normalized.contains(r#""model":"""#));
        assert!(!normalized.contains(r#","max_tokens":64000"#));
        assert!(!normalized.contains(r#","fallbacks":[{"model":"claude-opus-4-8"}]"#));
        assert!(normalized.contains(r#""fallbacks":{"model":"keep-nested"}"#));
        assert!(normalized.contains(r#""max_tokens":{"type":"integer"}"#));
        assert!(normalized.contains("nested model and fallbacks stay"));
    }

    #[test]
    fn cch_21257_fable_5_1_keeps_top_level_default_fallback() {
        let body = br#"{"model":"claude-fable-5-1","max_tokens":64000,"fallbacks":"default","system":[{"type":"text","text":"x-anthropic-billing-header: cc_version=2.1.257.e73; cc_entrypoint=cli; cch=00000;"}],"messages":[{"role":"user","content":[{"type":"text","text":"fable continuation"}]}]}"#;

        let normalized = cch_attestation_input(body, "2.1.257");

        assert_eq!(
            normalized,
            br#"{"model":"","fallbacks":"default","system":[{"type":"text","text":"x-anthropic-billing-header: cc_version=2.1.257.e73; cc_entrypoint=cli; cch=00000;"}],"messages":[{"role":"user","content":[{"type":"text","text":"fable continuation"}]}]}"#
        );
        let output = String::from_utf8(compute_cch_attestation(body.to_vec(), "2.1.257"))
            .expect("cch output");
        assert!(!output.contains("cch=00000"));
    }

    #[test]
    fn cch_21280_clears_every_exact_string_model_value_only() {
        let body = br#"{"model":"top","max_tokens":128000,"tools":[{"model":"advisor"},{"description":"literal \"model\":\"keep\"","model":42},{"\u006dodel":"escaped-key"}],"fallbacks":[{"model":"fallback"}],"system":[{"type":"text","text":"x-anthropic-billing-header: cc_version=2.1.280.90c; cc_entrypoint=cli; cch=00000;"}],"messages":[]}"#;

        let normalized = String::from_utf8(cch_attestation_input(body, "2.1.280")).unwrap();

        assert_eq!(normalized.matches(r#""model":"""#).count(), 3);
        assert!(!normalized.contains("max_tokens"));
        assert!(normalized.contains(r#""description":"literal \"model\":\"keep\"""#));
        assert!(normalized.contains(r#""model":42"#));
        assert!(normalized.contains(r#""\u006dodel":"escaped-key""#));
        assert!(normalized.contains(r#""fallbacks":[{"model":""}]"#));
    }

    #[test]
    fn cch_280_and_293_keep_exact_bytes_across_many_model_values() {
        let input_item = r#"{"model":"nested", "text":"literal \"model\":\"keep\"", "\u006dodel":"keep", "value":{"model":42}}"#;
        let expected_item = r#"{"model":"", "text":"literal \"model\":\"keep\"", "\u006dodel":"keep", "value":{"model":42}}"#;
        let item_count = 16_384;
        let body = format!(
            r#"{{"model":"root","max_tokens":128000,"tools":[{}],"messages":[]}}"#,
            vec![input_item; item_count].join(",")
        );
        let expected = format!(
            r#"{{"model":"","tools":[{}],"messages":[]}}"#,
            vec![expected_item; item_count].join(",")
        );
        for version in ["2.1.280", "2.1.293"] {
            assert_eq!(
                cch_attestation_input(body.as_bytes(), version),
                expected.as_bytes()
            );
        }
    }

    #[test]
    fn cch_21257_non_fable_5_1_still_removes_top_level_fallbacks() {
        let body = br#"{"model":"claude-opus-5","max_tokens":64000,"fallbacks":"default","system":[{"type":"text","text":"x-anthropic-billing-header: cc_version=2.1.257.e73; cc_entrypoint=cli; cch=00000;"}],"messages":[]}"#;
        let normalized = String::from_utf8(cch_attestation_input(body, "2.1.257")).unwrap();

        assert!(normalized.contains(r#""model":"""#));
        assert!(!normalized.contains("max_tokens"));
        assert!(!normalized.contains("fallbacks"));
    }

    #[test]
    fn cch_2169_keeps_full_body_profile() {
        let body = br#"{"model":"claude-opus-4-8","max_tokens":64000,"system":[{"type":"text","text":"x-anthropic-billing-header: cc_version=2.1.169.b94; cc_entrypoint=cli; cch=00000;"}],"messages":[]}"#;

        assert_eq!(cch_attestation_input(body, "2.1.169"), body);
    }

    #[test]
    fn cch_rewrite_keeps_legacy_seed_for_old_versions() {
        let body = br#"{"system":[{"type":"text","text":"x-anthropic-billing-header: cc_version=2.1.81.b94; cc_entrypoint=cli; cch=00000;"}],"messages":[]}"#;
        let out = compute_cch_attestation(body.to_vec(), "2.1.81");
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains("cch=afd26"));
    }

    #[test]
    fn cch_refresh_recomputes_existing_value_after_retry_body_change() {
        let body = br#"{"system":[{"type":"text","text":"x-anthropic-billing-header: cc_version=2.1.156.b94; cc_entrypoint=cli; cch=40943;"}],"messages":[{"role":"assistant","content":[{"type":"text","text":"sanitized"}]}]}"#;
        let out = super::refresh_cch_attestation(body.to_vec(), TEST_VERSION);
        let text = String::from_utf8(out).unwrap();

        assert!(!text.contains("cch=40943"));
        assert!(!text.contains("cch=00000"));
        assert!(text.contains("cch="));
    }

    #[test]
    fn strip_token_in_middle() {
        let got = strip_beta_token(
            "oauth-2025-04-20,context-1m-2025-08-07,interleaved-thinking-2025-05-14",
            CTX_1M,
        );
        assert_eq!(got, "oauth-2025-04-20,interleaved-thinking-2025-05-14");
    }

    #[test]
    fn strip_token_at_start() {
        let got = strip_beta_token(
            "context-1m-2025-08-07,oauth-2025-04-20,interleaved-thinking-2025-05-14",
            CTX_1M,
        );
        assert_eq!(got, "oauth-2025-04-20,interleaved-thinking-2025-05-14");
    }

    #[test]
    fn strip_token_at_end() {
        let got = strip_beta_token(
            "oauth-2025-04-20,interleaved-thinking-2025-05-14,context-1m-2025-08-07",
            CTX_1M,
        );
        assert_eq!(got, "oauth-2025-04-20,interleaved-thinking-2025-05-14");
    }

    #[test]
    fn strip_token_not_present() {
        let got = strip_beta_token("oauth-2025-04-20,interleaved-thinking-2025-05-14", CTX_1M);
        assert_eq!(got, "oauth-2025-04-20,interleaved-thinking-2025-05-14");
    }

    #[test]
    fn strip_token_with_whitespace() {
        // 客户端常发带空格格式；trim 后仍能匹配。
        let got = strip_beta_token(
            "oauth-2025-04-20, context-1m-2025-08-07 , interleaved-thinking-2025-05-14",
            CTX_1M,
        );
        assert_eq!(got, "oauth-2025-04-20,interleaved-thinking-2025-05-14");
    }

    #[test]
    fn strip_token_empty_header() {
        assert_eq!(strip_beta_token("", CTX_1M), "");
    }

    #[test]
    fn strip_token_header_is_only_the_token() {
        assert_eq!(strip_beta_token(CTX_1M, CTX_1M), "");
    }

    #[test]
    fn strip_token_multiple_occurrences() {
        // 理论上不应该出现，但工具必须全部剥干净。
        let got = strip_beta_token(
            "context-1m-2025-08-07,oauth-2025-04-20,context-1m-2025-08-07",
            CTX_1M,
        );
        assert_eq!(got, "oauth-2025-04-20");
    }

    #[test]
    fn strip_token_ignores_empty_segments() {
        // ",,context-1m-2025-08-07,,oauth-2025-04-20,," 这种脏数据也能处理。
        let got = strip_beta_token(",,context-1m-2025-08-07,,oauth-2025-04-20,,", CTX_1M);
        assert_eq!(got, "oauth-2025-04-20");
    }

    // ---- matches_1m_whitelist ----

    #[test]
    fn whitelist_default_matches_opus_and_sonnet5_models() {
        assert!(matches_1m_whitelist(
            "claude-opus-4-7",
            DEFAULT_ALLOW_1M_MODELS
        ));
        assert!(matches_1m_whitelist(
            "claude-opus-4-6",
            DEFAULT_ALLOW_1M_MODELS
        ));
        assert!(matches_1m_whitelist(
            "claude-sonnet-5",
            DEFAULT_ALLOW_1M_MODELS
        ));
        // 大小写不敏感
        assert!(matches_1m_whitelist(
            "Claude-Opus-4-7",
            DEFAULT_ALLOW_1M_MODELS
        ));
        assert!(matches_1m_whitelist(
            "claude-sonnet-5",
            "OPUS,CLAUDE-SONNET-5"
        ));
    }

    #[test]
    fn whitelist_default_rejects_sonnet46_and_haiku() {
        assert!(!matches_1m_whitelist(
            "claude-sonnet-4-6",
            DEFAULT_ALLOW_1M_MODELS
        ));
        assert!(!matches_1m_whitelist(
            "claude-haiku-4-5",
            DEFAULT_ALLOW_1M_MODELS
        ));
    }

    #[test]
    fn whitelist_empty_means_block_everyone() {
        // 运维显式置空 = 所有模型都不放行
        assert!(!matches_1m_whitelist("claude-opus-4-7", ""));
        assert!(!matches_1m_whitelist("claude-sonnet-4-5", ""));
    }

    #[test]
    fn whitelist_multiple_patterns() {
        // 运维配置 "opus,sonnet" → opus 和 sonnet 都放行
        assert!(matches_1m_whitelist("claude-opus-4-7", "opus,sonnet"));
        assert!(matches_1m_whitelist("claude-sonnet-4-5", "opus,sonnet"));
        assert!(!matches_1m_whitelist("claude-haiku-4-5", "opus,sonnet"));
    }

    #[test]
    fn whitelist_ignores_whitespace_and_empty_segments() {
        // 脏输入："opus, , ,sonnet,," 也能解析
        assert!(matches_1m_whitelist("claude-opus-4-7", "opus, , ,sonnet,,"));
        assert!(matches_1m_whitelist(
            "claude-sonnet-4-5",
            "opus, , ,sonnet,,"
        ));
    }

    #[test]
    fn whitelist_precise_model_id_match() {
        // 配置可以用完整 model id 做精确控制
        assert!(matches_1m_whitelist("claude-opus-4-7", "claude-opus-4-7"));
        assert!(!matches_1m_whitelist("claude-opus-4-6", "claude-opus-4-7"));
    }
}
