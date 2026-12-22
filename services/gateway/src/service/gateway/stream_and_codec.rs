//! 错误脱敏、响应解压重编码、保活流、被动限流头与槽位守卫。

use super::*;

/// Claude Code 主动扫描响应头检测 AI Gateway/代理（src/services/api/logging.ts）。
/// 过滤这些指纹前缀以防止客户端上报 gateway 类型。
/// Claude Code 扫描的 AI Gateway 响应头前缀（来源: src/services/api/logging.ts）。
pub(super) const GATEWAY_HEADER_PREFIXES: &[&str] = &[
    "x-litellm-",
    "helicone-",
    "x-portkey-",
    "cf-aig-",
    "x-kong-",
    "x-bt-",
];

pub(super) fn is_gateway_fingerprint_header(name: &str) -> bool {
    let lower = name.to_ascii_lowercase();
    GATEWAY_HEADER_PREFIXES.iter().any(|p| lower.starts_with(p))
}

/// 解析 429 响应的 `retry-after` 头（秒）。仅接受正整数秒;HTTP-date 形式忽略。
/// 上游给了明确退避时间时,据此精确冷却,优于自行猜测。
pub(super) fn parse_retry_after(headers: &reqwest::header::HeaderMap) -> Option<i64> {
    headers
        .get("retry-after")
        .and_then(|v| v.to_str().ok())
        .and_then(|s| s.trim().parse::<i64>().ok())
        .filter(|n| *n > 0)
}

pub(super) fn safe_body_summary(b: &[u8]) -> String {
    let digest = Sha256::digest(b);
    format!("{} bytes sha256:{}", b.len(), hex::encode(&digest[..8]))
}

pub(super) fn safe_upstream_error_log_body(body: &[u8], headers: &HeaderMap) -> String {
    if diagnostics::current_log_mode() != RequestLogMode::Debug {
        return format!("省略错误正文，原始长度{}字节", body.len());
    }
    let decoded = decode_upstream_error_body(body, headers);
    let raw = if let Ok(value) = serde_json::from_slice::<serde_json::Value>(&decoded) {
        serde_json::to_string(&value)
            .unwrap_or_else(|_| String::from_utf8_lossy(&decoded).into_owned())
    } else {
        String::from_utf8_lossy(&decoded).into_owned()
    };

    let mut out = String::new();
    let mut truncated = false;
    for (i, ch) in raw.chars().enumerate() {
        if i >= UPSTREAM_ERROR_LOG_BODY_LIMIT {
            truncated = true;
            break;
        }
        if ch.is_control() && ch != '\n' && ch != '\r' && ch != '\t' {
            out.push(' ');
        } else {
            out.push(ch);
        }
    }
    if truncated {
        out.push_str("...<truncated>");
    }
    out
}

pub(super) fn response_header_text(headers: &HeaderMap, name: &str) -> Option<String> {
    headers
        .get(name)
        .and_then(|value| value.to_str().ok())
        .filter(|value| !value.is_empty())
        .map(ToString::to_string)
}

pub(super) fn redact_sensitive_json_value(value: &mut serde_json::Value) {
    match value {
        serde_json::Value::Object(map) => {
            for (key, child) in map.iter_mut() {
                if is_sensitive_log_key(key) {
                    *child = serde_json::Value::String("***REDACTED***".into());
                } else {
                    redact_sensitive_json_value(child);
                }
            }
        }
        serde_json::Value::Array(items) => {
            for item in items {
                redact_sensitive_json_value(item);
            }
        }
        serde_json::Value::String(text) => {
            *text = redact_sensitive_text(text);
        }
        _ => {}
    }
}

pub(super) fn is_sensitive_log_key(key: &str) -> bool {
    let normalized = key
        .chars()
        .filter(|ch| *ch != '-' && *ch != '_')
        .flat_map(|ch| ch.to_lowercase())
        .collect::<String>();
    matches!(
        normalized.as_str(),
        "authorization"
            | "proxyauthorization"
            | "cookie"
            | "setcookie"
            | "xapikey"
            | "anthropicapikey"
            | "apikey"
            | "key"
            | "token"
            | "accesstoken"
            | "refreshtoken"
            | "setuptoken"
            | "password"
            | "secret"
            | "clientsecret"
    )
}

pub(super) fn redact_sensitive_text(input: &str) -> String {
    let mut out = Vec::with_capacity(input.len());
    let mut redact_next = false;
    for part in input.split_whitespace() {
        if redact_next || looks_like_sensitive_token_part(part) {
            out.push("***REDACTED***");
            redact_next = token_prefix_requires_next_redaction(part);
        } else {
            out.push(part);
            redact_next = false;
        }
    }
    out.join(" ")
}

pub(super) fn looks_like_sensitive_token_part(part: &str) -> bool {
    let lower = part.to_ascii_lowercase();
    lower.starts_with("bearer")
        || lower.starts_with("basic")
        || lower.starts_with("sk-")
        || lower.contains("access_token=")
        || lower.contains("refresh_token=")
        || lower.contains("authorization=")
        || lower.contains("api_key=")
        || lower.contains("token=")
        || lower.contains("password=")
        || lower.contains("secret=")
        || lower.contains("authorization:")
        || lower.contains("api_key:")
        || lower.contains("token:")
        || lower.contains("password:")
        || lower.contains("secret:")
}

pub(super) fn token_prefix_requires_next_redaction(part: &str) -> bool {
    let lower = part.to_ascii_lowercase();
    lower == "bearer"
        || lower == "basic"
        || lower.ends_with("=bearer")
        || lower.ends_with(":bearer")
        || lower.ends_with("token:")
        || lower.ends_with("password:")
        || lower.ends_with("secret:")
        || lower.ends_with("authorization:")
        || lower.ends_with("api_key:")
}

pub(super) fn truncate_log_text(raw: &str, limit: usize) -> String {
    if limit == 0 {
        return String::new();
    }
    let mut out = String::new();
    let mut truncated = false;
    for (idx, ch) in raw.chars().enumerate() {
        if idx >= limit {
            truncated = true;
            break;
        }
        if ch.is_control() && ch != '\n' && ch != '\r' && ch != '\t' {
            out.push(' ');
        } else {
            out.push(ch);
        }
    }
    if truncated {
        out.push_str("...<truncated>");
    }
    out
}

pub(super) fn decode_upstream_error_body(body: &[u8], headers: &HeaderMap) -> Vec<u8> {
    let codings = response_content_codings(headers);
    decode_response_body_with_codings(body, &codings)
}

pub(super) fn decode_response_body_with_codings(body: &[u8], codings: &[String]) -> Vec<u8> {
    match try_decode_response_body_with_codings(body, codings) {
        Ok(decoded) => decoded,
        Err(e) => format!(
            "<decode {} failed: {}; raw {}>",
            codings.join(","),
            e,
            safe_body_summary(body)
        )
        .into_bytes(),
    }
}

pub(super) fn try_decode_response_body_with_codings(
    body: &[u8],
    codings: &[String],
) -> std::io::Result<Vec<u8>> {
    let mut decoded = body.to_vec();
    for coding in codings.iter().rev() {
        decoded = decode_single_content_encoding(&coding, &decoded)?;
    }
    Ok(decoded)
}

pub(in crate::service) fn response_content_codings(headers: &HeaderMap) -> Vec<String> {
    headers
        .get_all(CONTENT_ENCODING)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .flat_map(|encoding| {
            encoding
                .split(',')
                .map(|v| v.trim().to_ascii_lowercase())
                .filter(|v| !v.is_empty() && v != "identity")
        })
        .collect()
}

pub(super) fn decode_single_content_encoding(coding: &str, body: &[u8]) -> std::io::Result<Vec<u8>> {
    match coding {
        "gzip" | "x-gzip" => {
            let mut decoder = flate2::read::GzDecoder::new(body);
            let mut out = Vec::new();
            decoder.read_to_end(&mut out)?;
            Ok(out)
        }
        "deflate" => decode_deflate_body(body),
        "br" => {
            let mut decoder = brotli::Decompressor::new(body, 4096);
            let mut out = Vec::new();
            decoder.read_to_end(&mut out)?;
            Ok(out)
        }
        "zstd" => zstd::stream::decode_all(body),
        _ => Ok(body.to_vec()),
    }
}

pub(super) fn decode_deflate_body(body: &[u8]) -> std::io::Result<Vec<u8>> {
    let mut zlib_decoder = flate2::read::ZlibDecoder::new(body);
    let mut out = Vec::new();
    match zlib_decoder.read_to_end(&mut out) {
        Ok(_) => Ok(out),
        Err(_) => {
            let mut deflate_decoder = flate2::read::DeflateDecoder::new(body);
            let mut out = Vec::new();
            deflate_decoder.read_to_end(&mut out)?;
            Ok(out)
        }
    }
}


pub(super) fn buffered_response_body_for_downstream(body_bytes: Bytes, headers: &HeaderMap) -> (Bytes, bool) {
    let codings = response_content_codings(headers);
    if codings.is_empty() {
        return (body_bytes, true);
    }
    match try_decode_response_body_for_downstream(&body_bytes, &codings) {
        Ok(decoded) => (Bytes::from(decoded), true),
        Err(e) => {
            warn!(
                "upstream body decode failed before downstream rebuild: encoding={} error={} raw={}",
                codings.join(","),
                e,
                safe_body_summary(&body_bytes)
            );
            (body_bytes, false)
        }
    }
}

pub(super) fn buffered_error_body_for_downstream(body_bytes: Bytes, headers: &HeaderMap) -> (Bytes, bool) {
    buffered_response_body_for_downstream(body_bytes, headers)
}

pub(super) fn try_decode_response_body_for_downstream(
    body: &[u8],
    codings: &[String],
) -> std::io::Result<Vec<u8>> {
    let mut decoded = body.to_vec();
    for coding in codings.iter().rev() {
        decoded = match coding.as_str() {
            "gzip" | "x-gzip" | "deflate" | "br" | "zstd" => {
                decode_single_content_encoding(coding, &decoded)?
            }
            other => {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::InvalidInput,
                    format!("unsupported content-encoding: {}", other),
                ));
            }
        };
    }
    Ok(decoded)
}


pub(super) fn rebuild_buffered_upstream_response(
    status_code: u16,
    headers: &HeaderMap,
    body_bytes: Bytes,
    remove_transport_headers: bool,
) -> Result<Response, AppError> {
    let mut rb = Response::builder()
        .status(StatusCode::from_u16(status_code).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR));
    for (k, v) in headers.iter() {
        if should_skip_buffered_response_header(k.as_str(), remove_transport_headers) {
            continue;
        }
        rb = rb.header(k.clone(), v.clone());
    }
    rb.body(Body::from(body_bytes))
        .map_err(|e| AppError::Internal(format!("build upstream response: {}", e)))
}

pub(super) fn should_skip_buffered_response_header(name: &str, remove_transport_headers: bool) -> bool {
    is_gateway_fingerprint_header(name)
        || (remove_transport_headers
            && (name.eq_ignore_ascii_case(CONTENT_ENCODING.as_str())
                || name.eq_ignore_ascii_case(CONTENT_LENGTH.as_str())
                || name.eq_ignore_ascii_case(TRANSFER_ENCODING.as_str())))
}

pub(super) fn is_fable_model_id(model: &str) -> bool {
    model.to_ascii_lowercase().starts_with("claude-fable-")
}


pub(in crate::service) fn request_slot_units(path: &str, body: &serde_json::Value) -> u32 {
    if path == "/v1/messages"
        && body
            .get("model")
            .and_then(|model| model.as_str())
            .map(is_haiku_model_id)
            .unwrap_or(false)
    {
        return HAIKU_REQUEST_SLOT_UNITS;
    }
    DEFAULT_REQUEST_SLOT_UNITS
}

pub(super) fn is_haiku_model_id(model: &str) -> bool {
    model.to_ascii_lowercase().contains("haiku")
}

pub(super) fn safe_header_log_value(name: &str, value: &str) -> String {
    if name.eq_ignore_ascii_case("authorization") {
        return "***".into();
    }
    value.to_string()
}

#[derive(Debug)]
pub(super) struct StreamForwardState<S> {
    pub(super) upstream: S,
    pub(super) account_id: String,
    pub(super) request_id: Option<String>,
    pub(super) cutover: Option<InferenceCutover>,
    pub(super) upstream_request_id: Option<String>,
    pub(super) config: StreamStabilityConfig,
    pub(super) stream_start: std::time::Instant,
    pub(super) last_chunk_at: Option<std::time::Instant>,
    pub(super) last_keepalive_at: Option<std::time::Instant>,
    pub(super) max_gap_ms: u128,
    pub(super) chunk_count: u64,
    pub(super) byte_count: u64,
    pub(super) first_chunk_seen: bool,
    pub(super) done: bool,
}

impl<S> StreamForwardState<S> {
    pub(super) fn log_end(
        &self,
        reason: &'static str,
        error: Option<crate::service::stream_error::StreamErrorSummary>,
    ) {
        info!(request_id = ?self.request_id, account_id = %self.account_id,
            upstream_request_id = ?self.upstream_request_id, layer = "gateway", reason,
            chunks = self.chunk_count, bytes = self.byte_count, max_gap_ms = self.max_gap_ms,
            elapsed_ms = self.stream_start.elapsed().as_millis(),
            last_chunk_ago_ms = self.last_chunk_at.map(|at| at.elapsed().as_millis()),
            idle_timeout_ms = self.config.upstream_idle_timeout.as_millis(),
            error_summary = ?error, "网关响应流收口观察");
    }
}

impl<S> Drop for StreamForwardState<S> {
    fn drop(&mut self) {
        if !self.done {
            let reason = if self
                .cutover
                .as_ref()
                .is_some_and(InferenceCutover::interrupted)
            {
                "system_update"
            } else {
                "downstream_body_dropped"
            };
            self.log_end(reason, None);
        }
    }
}

pub(super) fn stable_upstream_stream<S, E>(
    upstream: S,
    account_id: String,
    upstream_request_id: Option<String>,
    config: StreamStabilityConfig,
) -> impl futures_util::Stream<Item = Result<Bytes, std::io::Error>>
where
    S: futures_util::Stream<Item = Result<Bytes, E>> + Unpin + Send + 'static,
    E: std::error::Error + Send + Sync + 'static,
{
    futures_util::stream::unfold(
        StreamForwardState {
            upstream,
            account_id,
            request_id: diagnostics::current_request_id(),
            cutover: diagnostics::current_cutover(),
            upstream_request_id,
            config,
            stream_start: std::time::Instant::now(),
            last_chunk_at: None,
            last_keepalive_at: None,
            max_gap_ms: 0,
            chunk_count: 0,
            byte_count: 0,
            first_chunk_seen: false,
            done: false,
        },
        |mut state| async move {
            if state.done {
                return None;
            }

            let wait_timeout = if state.config.keepalive_enabled && state.first_chunk_seen {
                let now = std::time::Instant::now();
                let last_upstream_chunk = state.last_chunk_at.unwrap_or(state.stream_start);
                let idle_elapsed = now.duration_since(last_upstream_chunk);
                if idle_elapsed >= state.config.upstream_idle_timeout {
                    state.done = true;
                    return Some((Err(upstream_stream_timeout_error(&state)), state));
                }

                let last_keepalive = state.last_keepalive_at.unwrap_or(last_upstream_chunk);
                let keepalive_elapsed = now.duration_since(last_keepalive);
                if keepalive_elapsed >= state.config.keepalive_interval {
                    state.last_keepalive_at = Some(now);
                    info!(
                        "stream_keepalive_injected account={} after_idle={}s chunks={} max_gap_ms={}",
                        state.account_id,
                        state.config.keepalive_interval.as_secs(),
                        state.chunk_count,
                        state.max_gap_ms
                    );
                    return Some((Ok(Bytes::from_static(STREAM_KEEPALIVE_BYTES)), state));
                }

                // keep-alive 只维持下游字节活跃,不能重置“真实上游 chunk”静默超时。
                let idle_remaining = state.config.upstream_idle_timeout - idle_elapsed;
                let keepalive_remaining = state.config.keepalive_interval - keepalive_elapsed;
                keepalive_remaining.min(idle_remaining)
            } else {
                state.config.upstream_idle_timeout
            };

            match tokio::time::timeout(
                wait_timeout,
                futures_util::StreamExt::next(&mut state.upstream),
            )
            .await
            {
                Ok(Some(Ok(bytes))) => {
                    record_upstream_stream_chunk(&mut state, bytes.len());
                    Some((Ok(bytes), state))
                }
                Ok(Some(Err(e))) => {
                    state.log_end(
                        "upstream_body_error",
                        Some(crate::service::stream_error::summarize(&e)),
                    );
                    warn!(account_id = %state.account_id, upstream_request_id = ?state.upstream_request_id,
                        "upstream_stream_error");
                    state.done = true;
                    Some((Err(std::io::Error::other(e)), state))
                }
                Ok(None) => {
                    state.done = true;
                    state.log_end("upstream_eof", None);
                    None
                }
                Err(_elapsed) if state.config.keepalive_enabled && state.first_chunk_seen => {
                    let now = std::time::Instant::now();
                    let last_upstream_chunk = state.last_chunk_at.unwrap_or(state.stream_start);
                    if now.duration_since(last_upstream_chunk) >= state.config.upstream_idle_timeout
                    {
                        state.done = true;
                        return Some((Err(upstream_stream_timeout_error(&state)), state));
                    }

                    state.last_keepalive_at = Some(now);
                    info!(
                        "stream_keepalive_injected account={} after_idle={}s chunks={} max_gap_ms={}",
                        state.account_id,
                        state.config.keepalive_interval.as_secs(),
                        state.chunk_count,
                        state.max_gap_ms
                    );
                    Some((Ok(Bytes::from_static(STREAM_KEEPALIVE_BYTES)), state))
                }
                Err(_elapsed) => {
                    state.done = true;
                    Some((Err(upstream_stream_timeout_error(&state)), state))
                }
            }
        },
    )
}

pub(super) fn upstream_stream_timeout_error<S>(state: &StreamForwardState<S>) -> std::io::Error {
    let now = std::time::Instant::now();
    let wait_started_at = state.last_chunk_at.unwrap_or(state.stream_start);
    let wait_ms = now.duration_since(wait_started_at).as_millis();
    let request_id = state.upstream_request_id.as_deref().unwrap_or("unknown");
    state.log_end("local_upstream_idle_timeout", None);
    if state.chunk_count == 0 {
        warn!(
            "upstream_first_byte_timeout account={} upstream_request_id={} wait_ms={} chunk_count=0 max_gap_ms={}",
            state.account_id, request_id, wait_ms, state.max_gap_ms
        );
        std::io::Error::new(std::io::ErrorKind::TimedOut, "upstream first byte timeout")
    } else {
        warn!(
            "upstream_stream_idle_timeout account={} upstream_request_id={} wait_ms={} chunk_count={} max_gap_ms={}",
            state.account_id, request_id, wait_ms, state.chunk_count, state.max_gap_ms
        );
        std::io::Error::new(std::io::ErrorKind::TimedOut, "upstream stream idle timeout")
    }
}

pub(super) fn extract_upstream_request_id(headers: &HeaderMap) -> Option<String> {
    ["request-id", "x-request-id"]
        .into_iter()
        .find_map(|name| headers.get(name))
        .and_then(|value| value.to_str().ok())
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .map(|value| {
            if value.len() <= 128
                && value
                    .chars()
                    .all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '_' | '-' | '.'))
            {
                value.to_string()
            } else {
                format!("sha256:{}", short_hash_for_log(value.as_bytes()))
            }
        })
}

pub(super) fn record_upstream_stream_chunk<S>(state: &mut StreamForwardState<S>, bytes_len: usize) {
    let now = std::time::Instant::now();
    state.chunk_count += 1;
    state.byte_count = state.byte_count.saturating_add(bytes_len as u64);
    state.first_chunk_seen = true;
    state.last_keepalive_at = None;
    if let Some(prev) = state.last_chunk_at {
        let gap_ms = now.duration_since(prev).as_millis();
        if gap_ms > state.max_gap_ms {
            state.max_gap_ms = gap_ms;
        }
        if gap_ms > 10_000 {
            info!(
                "[chunk-gap] {}ms (account: {}, #{} chunk, {} bytes, 已过 {}ms)",
                gap_ms,
                state.account_id,
                state.chunk_count,
                bytes_len,
                now.duration_since(state.stream_start).as_millis()
            );
        }
    }
    state.last_chunk_at = Some(now);
}

/// 从上游响应头中提取 ratelimit 用量信息，构建与 OAuth usage API 格式一致的 JSON。
/// 仅保留 utilization 和 resets_at 都存在且可解析的完整窗口，避免不完整数据导致前端异常。
/// 没有任何完整窗口时返回 None。
///
/// @param headers Anthropic 上游响应头。
/// @return 至少包含一个完整窗口时返回归一化用量，否则返回 `None`。
pub(crate) fn extract_passive_usage(
    headers: &reqwest::header::HeaderMap,
) -> Option<serde_json::Value> {
    let mut usage = serde_json::json!({});

    for (usage_key, header_window) in PASSIVE_USAGE_WINDOWS {
        let max_ahead = if header_window == "5h" {
            chrono::Duration::hours(6)
        } else {
            chrono::Duration::days(8)
        };
        if let Some(window) = extract_passive_usage_window(headers, header_window, max_ahead) {
            usage[usage_key] = window;
        }
    }

    usage.as_object().filter(|value| !value.is_empty())?;
    Some(usage)
}

pub(super) const PASSIVE_USAGE_WINDOWS: [(&str, &str); 3] = [
    ("five_hour", "5h"),
    ("seven_day", "7d"),
    ("seven_day_fable", "7d_oi"),
];
pub(super) const PASSIVE_USAGE_HEADER_PREFIX: &str = "anthropic-ratelimit-unified-";

/// 核对私有响应里网关可用的额度头。@param name 上游头名。@return 是否属于已知窗口和字段。
#[cfg(target_os = "linux")]
pub(in crate::service) fn is_passive_usage_header(name: &str) -> bool {
    let Some((window, field)) = name
        .strip_prefix(PASSIVE_USAGE_HEADER_PREFIX)
        .and_then(|suffix| suffix.split_once('-'))
    else {
        return false;
    };
    PASSIVE_USAGE_WINDOWS
        .iter()
        .any(|(_, known)| *known == window)
        && matches!(
            field,
            "utilization" | "reset" | "status" | "surpassed-threshold"
        )
}

/// 从 429 响应头中识别实际拒绝请求的用量窗口。
///
/// `status` 是窗口级权威信号；仅在缺少明确状态时，才使用
/// `surpassed-threshold` 或 `utilization >= 1.0` 兼容旧响应。
///
/// @param headers Anthropic 上游响应头。
/// @return cc2api 稳定字段名组成的拒绝窗口列表。
pub(crate) fn extract_rejected_passive_usage_windows(
    headers: &reqwest::header::HeaderMap,
) -> Vec<String> {
    PASSIVE_USAGE_WINDOWS
        .iter()
        .filter_map(|(usage_key, header_window)| {
            passive_usage_window_rejected(headers, header_window).then(|| (*usage_key).to_string())
        })
        .collect()
}

pub(super) fn passive_usage_window_rejected(
    headers: &reqwest::header::HeaderMap,
    header_window: &str,
) -> bool {
    let prefix = format!("anthropic-ratelimit-unified-{}-", header_window);
    let status_name = format!("{}status", prefix);
    if let Some(status) = headers
        .get(status_name.as_str())
        .and_then(|value| value.to_str().ok())
        .map(str::trim)
    {
        if status.eq_ignore_ascii_case("rejected") {
            return true;
        }
        if status.eq_ignore_ascii_case("allowed") || status.eq_ignore_ascii_case("allowed_warning")
        {
            // 429 属于整条响应；窗口预警只说明达到通知阈值。
            return false;
        }
    }

    let surpassed_name = format!("{}surpassed-threshold", prefix);
    if let Some(surpassed) = headers
        .get(surpassed_name.as_str())
        .and_then(|value| value.to_str().ok())
        .map(str::trim)
    {
        if surpassed.eq_ignore_ascii_case("true")
            || surpassed
                .parse::<f64>()
                .is_ok_and(|value| value.is_finite() && value > 0.0)
        {
            return true;
        }
    }

    let utilization_name = format!("{}utilization", prefix);
    headers
        .get(utilization_name.as_str())
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.parse::<f64>().ok())
        .is_some_and(|value| value.is_finite() && value >= 1.0 - 1e-9)
}

pub(super) fn extract_passive_usage_window(
    headers: &reqwest::header::HeaderMap,
    header_window: &str,
    max_ahead: chrono::Duration,
) -> Option<serde_json::Value> {
    let utilization_name = format!("{PASSIVE_USAGE_HEADER_PREFIX}{header_window}-utilization");
    let reset_name = format!("{PASSIVE_USAGE_HEADER_PREFIX}{header_window}-reset");
    let utilization = headers
        .get(utilization_name.as_str())
        .and_then(|value| value.to_str().ok())?
        .parse::<f64>()
        .ok()?;
    // 响应头返回比例，乘以 100 后与 OAuth usage API 的百分比格式保持一致。
    let utilization = utilization * 100.0;
    if !utilization.is_finite() || utilization < 0.0 {
        return None;
    }
    let reset_raw = headers.get(reset_name.as_str())?.to_str().ok()?;
    let reset = normalize_passive_reset_timestamp(reset_raw, max_ahead)?;

    Some(serde_json::json!({
        "utilization": utilization,
        "resets_at": reset,
    }))
}

/// 将响应头中的重置时间统一为 RFC3339，并拒绝明显异常的窗口时间。
pub(super) fn normalize_passive_reset_timestamp(raw: &str, max_ahead: chrono::Duration) -> Option<String> {
    let reset = if let Ok(mut timestamp) = raw.parse::<i64>() {
        // 某些兼容实现会回传毫秒时间戳，统一降为秒。
        if timestamp > 100_000_000_000 {
            timestamp /= 1000;
        }
        chrono::DateTime::from_timestamp(timestamp, 0)?
    } else {
        chrono::DateTime::parse_from_rfc3339(raw)
            .ok()?
            .with_timezone(&Utc)
    };
    let now = Utc::now();
    if reset <= now || reset > now + max_ahead {
        return None;
    }
    Some(reset.to_rfc3339())
}

/// 并发槽位释放守卫：drop permit 时自动归还 semaphore，防止错误路径或 panic 导致泄漏。
/// 成功包装 stream 后调用 `defuse()` 把 permit 交给 `SlotGuardBody` 管理。
pub(super) struct SlotReleaseGuard {
    pub(super) permit: Option<AccountSlotPermit>,
}

impl SlotReleaseGuard {
    pub(super) fn new(permit: AccountSlotPermit) -> Self {
        Self {
            permit: Some(permit),
        }
    }

    /// 解除守卫并取出 permit，调用后本 guard drop 不再释放。
    pub(super) fn defuse(&mut self) -> AccountSlotPermit {
        self.permit
            .take()
            .expect("SlotReleaseGuard already defused")
    }
}

impl Drop for SlotReleaseGuard {
    fn drop(&mut self) {
        // permit 的 Drop 本身就会归还 semaphore,无需额外动作
        let _ = self.permit.take();
    }
}

/// 包装响应体 Body，在 body 传输完成或被丢弃时自动归还并发槽位。
///
/// 解决 Axum 流式响应中 handler 提前返回导致槽位过早释放的问题：
/// 将 permit 的生命周期绑定到 body 上，确保槽位覆盖整个传输过程。
pub(super) struct SlotGuardBody {
    pub(super) inner: Body,
    /// `Some(permit)` 表示槽位尚未归还；`Drop` 时 take 让 permit 自动归还 semaphore。
    pub(super) permit: Option<AccountSlotPermit>,
    /// 原样透传内容编码，用于本地用量观察器。
    pub(super) response_content_codings: Vec<String>,
    pub(super) req_start: std::time::Instant,
    pub(super) account_name: String,
    pub(super) account_id: i64,
    /// 是否已收到第一个 frame。
    pub(super) first_frame_logged: bool,
    /// 单次请求的本地用量记录。
    pub(super) usage_capture: Option<UsageCapture>,
    pub(super) tui_retirement: Option<Arc<AccountService>>,
}

impl SlotGuardBody {
    pub(super) fn new(
        inner: Body,
        permit: AccountSlotPermit,
        req_start: std::time::Instant,
        account: &Account,
        response_content_codings: Vec<String>,
    ) -> Self {
        Self {
            inner,
            permit: Some(permit),
            response_content_codings,
            req_start,
            account_name: account.name.clone(),
            account_id: account.id,
            first_frame_logged: false,
            usage_capture: None,
            tui_retirement: None,
        }
    }

    pub(super) fn with_usage_capture(mut self, mut capture: Option<UsageCapture>) -> Self {
        if let Some(capture) = capture.as_mut() {
            capture.configure_codings(&self.response_content_codings);
        }
        self.usage_capture = capture;
        self
    }

    pub(super) fn with_tui_retirement(mut self, service: Option<Arc<AccountService>>) -> Self {
        self.tui_retirement = service;
        self
    }

    pub(super) fn finish_usage_capture(&mut self, complete: bool) {
        if let Some(capture) = self.usage_capture.take() {
            capture.finish(complete);
        }
    }


}

impl http_body::Body for SlotGuardBody {
    type Data = bytes::Bytes;
    type Error = axum::Error;

    fn poll_frame(
        mut self: std::pin::Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
    ) -> std::task::Poll<Option<Result<http_body::Frame<Self::Data>, Self::Error>>> {
        let result = std::pin::Pin::new(&mut self.inner).poll_frame(cx);
        if !self.first_frame_logged {
            if let std::task::Poll::Ready(Some(Ok(_))) = &result {
                self.first_frame_logged = true;
                info!(
                    "[耗时] 首字到达: {:.0}ms → {}",
                    self.req_start.elapsed().as_millis(),
                    self.account_name
                );
            }
        }
        match &result {
            std::task::Poll::Ready(Some(Ok(frame))) => {
                if let Some(bytes) = frame.data_ref()
                    && let Some(capture) = self.usage_capture.as_mut()
                {
                    capture.observe(bytes);
                }
            }
            std::task::Poll::Ready(None) => self.finish_usage_capture(true),
            std::task::Poll::Ready(Some(Err(_))) => self.finish_usage_capture(false),
            std::task::Poll::Pending => {}
        }
        // 有确定长度的 Body 可能在最后一个数据帧后直接被 Hyper 丢弃，不再 poll EOF。
        if matches!(&result, std::task::Poll::Ready(Some(Ok(_)))) && self.inner.is_end_stream() {
            self.finish_usage_capture(true);
        }
        result
    }

    fn is_end_stream(&self) -> bool {
        self.inner.is_end_stream()
    }

    fn size_hint(&self) -> http_body::SizeHint {
        self.inner.size_hint()
    }
}

pub(super) fn next_char_boundary(value: &str, mut index: usize) -> usize {
    while index < value.len() && !value.is_char_boundary(index) {
        index += 1;
    }
    index
}

impl Drop for SlotGuardBody {
    fn drop(&mut self) {
        self.finish_usage_capture(false);
        info!(
            "[耗时] 传输结束: {:.0}ms → {}",
            self.req_start.elapsed().as_millis(),
            self.account_name
        );
        // permit 的 Drop 负责归还 semaphore
        drop(self.permit.take());
        if let Some(service) = self.tui_retirement.take() {
            service.notify_tui_response_retired(self.account_id);
        }
    }
}
