//! 发送器与网关共用的纯常量、缓存改写枚举、JSON 哈希、探针与 293 CCH 校验辅助。

use std::ops::Range;

use once_cell::sync::Lazy;
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{Number, Value};
use sha2::{Digest, Sha256};

use crate::error::AppError;

/// 原生池默认空闲超时秒数字符串。
pub const DEFAULT_NATIVE_IDLE_TIMEOUT_SECS: &str = "120";
/// Gemini/AGY 采集单请求正文大小上限（16 MiB）。
pub const GEMINI_BODY_LIMIT: usize = 16 * 1024 * 1024;
/// Anthropic OAuth 令牌刷新固定地址。
pub const OAUTH_TOKEN_URL: &str = "https://platform.claude.com/v1/oauth/token";

/// 被动限流用量响应头窗口映射表。
pub const PASSIVE_USAGE_WINDOWS: [(&str, &str); 3] = [
    ("five_hour", "5h"),
    ("seven_day", "7d"),
    ("seven_day_fable", "7d_oi"),
];
/// 被动限流用量响应头固定前缀。
pub const PASSIVE_USAGE_HEADER_PREFIX: &str = "anthropic-ratelimit-unified-";

/// 核对私有响应里网关可用的额度头。@param name 上游头名。@return 是否属于已知窗口和字段。
pub fn is_passive_usage_header(name: &str) -> bool {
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

/// 不创建新的 `cache_control`，避免无意增加缓存断点。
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
    /// 从 settings 字符串解析 TTL 改写模式。@param raw 原始字符串。@return 枚举值或业务错误。
    pub fn parse(raw: &str) -> Result<Self, AppError> {
        Self::parse_setting("cache_control_ttl_rewrite", raw)
    }

    /// 按具体设置键校验缓存时长。@param key 提示中的设置键。@param raw 原始字符串。@return 解析结果。
    pub fn parse_setting(key: &str, raw: &str) -> Result<Self, AppError> {
        match raw.trim() {
            "off" => Ok(Self::Off),
            "5m" => Ok(Self::FiveMinutes),
            "1h" => Ok(Self::OneHour),
            other => Err(AppError::BadRequest(format!(
                "'{key}' 必须是 off、5m 或 1h,当前值: {other}"
            ))),
        }
    }

    /// 返回日志中使用的稳定设置名。@return 稳定设置名。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Off => "off",
            Self::FiveMinutes => "5m",
            Self::OneHour => "1h",
        }
    }
}

/// Claude Code messages 缓存断点改写模式。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub enum MessageCacheControlRewrite {
    /// 保持客户端原始 message cache_control。
    #[default]
    Off,
    /// sub2api 风格的通用稳定尾部断点策略。
    Sub2api,
}

impl MessageCacheControlRewrite {
    /// 解析当前系统设置公开支持的原生消息断点模式。@param raw 设置字符串。@return 解析结果。
    pub fn parse_setting(raw: &str) -> Result<Self, AppError> {
        match raw {
            "off" => Ok(Self::Off),
            "sub2api" => Ok(Self::Sub2api),
            _ => Err(AppError::BadRequest(
                "message_cache_control_rewrite 必须是 off 或 sub2api".into(),
            )),
        }
    }

    /// 返回日志中使用的稳定设置名。@return 稳定设置名。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Off => "off",
            Self::Sub2api => "sub2api",
        }
    }
}

/// 从 Claude Code `metadata.user_id` 中提取 `session_id`。
/// @param body 已解析的请求正文。@return 提取出的会话 ID。
pub fn extract_session_id_from_body(body: &Value) -> Option<String> {
    let user_id = body
        .get("metadata")
        .and_then(|metadata| metadata.get("user_id"))
        .and_then(|user_id| user_id.as_str())?;

    if let Ok(parsed) = serde_json::from_str::<Value>(user_id) {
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

/// 核对原始入口会话格式。@param id 会话原值。@return 合法时为 true。
pub fn valid_id(id: &str) -> bool {
    id.len() <= 256 && !id.trim().is_empty() && !id.chars().any(char::is_control)
}

fn hash_string(hash: &mut Sha256, text: &str) {
    hash.update((text.len() as u64).to_be_bytes());
    hash.update(text.as_bytes());
}

/// 归一跨语言能无损往返的整值浮点数。@param value JSON 数字。@return 安全整数或空。
pub fn canonical_json_integer(value: &Number) -> Option<i64> {
    let float = value.is_f64().then(|| value.as_f64()).flatten()?;
    const MAX_SAFE_INTEGER: f64 = 9_007_199_254_740_991.0;
    (float.abs() <= MAX_SAFE_INTEGER && float.fract() == 0.0).then_some(float as i64)
}

/// 写入有类型的 JSON 比较摘要。@param hash 当前摘要。@param value JSON 值。
/// @param ignore_cache_control 是否忽略直接缓存断点。@return 无。
pub fn hash_json(hash: &mut Sha256, value: &Value, ignore_cache_control: bool) {
    match value {
        Value::Null => hash.update(b"n"),
        Value::Bool(value) => hash.update([b'b', u8::from(*value)]),
        Value::Number(value) => {
            hash.update(b"d");
            let text = canonical_json_integer(value)
                .map_or_else(|| value.to_string(), |integer| integer.to_string());
            hash_string(hash, &text);
        }
        Value::String(text) => {
            hash.update(b"s");
            hash_string(hash, text);
        }
        Value::Array(values) => {
            hash.update(b"[");
            for value in values {
                hash_json(hash, value, ignore_cache_control);
            }
            hash.update(b"]");
        }
        Value::Object(fields) => hash_json_object(hash, fields, ignore_cache_control),
    }
}

/// 写入有序 JSON 对象摘要。@param hash 当前摘要。@param fields 字段引用。
/// @param ignore_cache_control 是否忽略对象的顶层缓存断点。@return 无。
pub fn hash_json_object<'a>(
    hash: &mut Sha256,
    fields: impl IntoIterator<Item = (&'a String, &'a Value)>,
    ignore_cache_control: bool,
) {
    hash.update(b"{");
    let mut ordered: Vec<_> = fields.into_iter().collect();
    ordered.sort_unstable_by(|(left, _), (right, _)| left.cmp(right));
    for (key, value) in ordered {
        if ignore_cache_control && key == "cache_control" {
            continue;
        }
        hash.update(b"k");
        hash_string(hash, key);
        hash_json(hash, value, false);
    }
    hash.update(b"}");
}

/// 写入隔离验证的单调时钟事件。@param stage 固定阶段。@param id 已分配的 sender 预留 ID。
/// @param request 仅网关持有的公开请求 ID。@param result 固定阶段结果。@return 无。
pub fn tui_startup_event(
    stage: &'static str,
    id: Option<&str>,
    request: Option<&str>,
    result: Option<&'static str>,
) {
    #[cfg(all(target_os = "linux", feature = "v3-verification"))]
    if std::env::var("FLOWER_V2_STARTUP_TRACE").as_deref() == Ok("1") {
        use std::io::Write;
        let mut clock = libc::timespec {
            tv_sec: 0,
            tv_nsec: 0,
        };
        if unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut clock) } == 0 {
            let ticks = clock.tv_sec as u64 * 1_000_000_000 + clock.tv_nsec as u64;
            let mut event =
                serde_json::json!({"event": "tui_startup", "stage": stage, "monotonic_ns": ticks});
            if let Some(id) = id {
                event["reservation_id"] = serde_json::json!(id);
            }
            if let Some(request) = request {
                event["request_id"] = serde_json::json!(request);
            }
            if let Some(result) = result {
                event["result"] = serde_json::json!(result);
            }
            let line = format!("{event}\n");
            let _ = std::io::stderr().lock().write_all(line.as_bytes());
        }
    }
    #[cfg(not(all(target_os = "linux", feature = "v3-verification")))]
    let _ = (stage, id, request, result);
}

// --- 293 CCH Attestation 与纯 JSON 字节扫描辅助（供签名修复与改写器共用） ---

static BILLING_VERSION_REGEX: Lazy<Regex> =
    Lazy::new(|| Regex::new(r"cc_version=[\d.]+\.[a-f0-9]{3}").unwrap());

const CCH_ATTESTATION_SEED_2156: u64 = 0x4D659218E32A3268;
const CCH_PLACEHOLDER: &[u8] = b"cch=00000";
const BILLING_HEADER_PREFIX: &str = "x-anthropic-billing-header:";

/// 刷新 2.1.293 根级 billing 的已有 CCH 校验值（采用 `ClaudeCodeAllModelValues` 规范化）。
/// @param body 最终正文。@return 封口后的正文。
pub fn refresh_cch_attestation_293(mut body: Vec<u8>) -> Vec<u8> {
    if let Some(pos) = find_cch_value(&body) {
        body[pos..pos + 5].copy_from_slice(&CCH_PLACEHOLDER[4..]);
        let mut normalized = replace_all_exact_string_field_values(&body, "model", b"\"\"");
        normalized = remove_top_level_field(&normalized, "max_tokens");
        let hash = xxhash_rust::xxh64::xxh64(&normalized, CCH_ATTESTATION_SEED_2156);
        let cch = format!("{:05x}", hash & 0xFFFFF);
        body[pos..pos + 5].copy_from_slice(cch.as_bytes());
    }
    body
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
pub fn find_cch_value(body: &[u8]) -> Option<usize> {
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
                raw_offset += 1;
                decoded_offset += 1;
            }
        }
    }
    (decoded_offset == offset && raw_offset < raw.len()).then_some(raw_offset)
}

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

/// 将 JSON 字节流中全部精确键名的字符串字段值原地替换为指定字节。
pub fn replace_all_exact_string_field_values(
    body: &[u8],
    field: &str,
    replacement: &[u8],
) -> Vec<u8> {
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

/// 删除 JSON 顶层对象的指定字段。
pub fn remove_top_level_field(body: &[u8], field: &str) -> Vec<u8> {
    if let Some(range) = find_top_level_field_range(body, field) {
        let mut out = Vec::with_capacity(body.len() - range.len());
        out.extend_from_slice(&body[..range.start]);
        out.extend_from_slice(&body[range.end..]);
        out
    } else {
        body.to_vec()
    }
}

fn find_top_level_field_range(body: &[u8], field: &str) -> Option<Range<usize>> {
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
