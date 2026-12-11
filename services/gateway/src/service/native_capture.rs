//! 保存有界的 CC 组装与网关拒绝快照，预览只通过管理员接口读取。

use std::cmp::Reverse;
use std::collections::{BTreeMap, BTreeSet};
use std::fs::{self, OpenOptions};
use std::io::{self, Read, Write};
#[cfg(unix)]
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::{LazyLock, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

#[cfg(unix)]
use libc::{O_NOFOLLOW, O_NONBLOCK};
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;
use serde_json::{Deserializer, Value, json};
use sha2::{Digest, Sha256};
use tokio::sync::Semaphore;
use tokio::task::{JoinHandle, spawn_blocking};
use uuid::Uuid;

use crate::model::request_diagnostics::RequestLogMode;
use crate::service::gemini::BODY_LIMIT as GEMINI_BODY_LIMIT;
use crate::service::native_contract::NativeSubmission;
use axum::body::Bytes;
use axum::http::{HeaderMap, HeaderName};

const BODY_LIMIT: usize = 2 * 1024 * 1024;
const INGRESS_PREVIEW_LIMIT: usize = 1024 * 1024;
pub(super) const SNAPSHOT_LIMIT: usize = 6 * 1024 * 1024;
// 完整入站只存一份正文，为脱敏替换、JSON 字符串转义及请求头预留空间。
const REJECTED_SNAPSHOT_LIMIT: usize = 4 * GEMINI_BODY_LIMIT;
const HEADER_LIMIT: usize = 128 * 1024;
const STORAGE_LIMIT: u64 = 1024 * 1024 * 1024;
const GATEWAY_RETENTION: Duration = Duration::from_secs(7 * 86400);
static WRITERS: Semaphore = Semaphore::const_new(2);
static STORAGE: Mutex<()> = Mutex::new(());

/// 私有缓存诊断仅接受控制枚举、位置和计数。
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct MessageCacheDecision {
    mode: String,
    action: String,
    reason: String,
    selected: Vec<MessageCachePosition>,
    breakpoints: Option<u64>,
    ttl: Option<String>,
}

/// 单个协议消息块的位置。
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct MessageCachePosition {
    message: u32,
    block: u32,
}

/// 校验并投影原生返回的缓存决策，保持诊断有界且无业务文本。
/// @param value 私有事件中的缓存决策。
/// @return 已知合同的安全快照，畸形决策返回None。
pub(crate) fn message_cache_policy(value: &Value) -> Option<Value> {
    if value.as_object()?.len() != 6 || value["selected"].as_array()?.len() > 2 {
        return None;
    }
    let decision: MessageCacheDecision = serde_json::from_value(value.clone()).ok()?;
    if decision.selected.len() > 2 {
        return None;
    }
    let valid = match (
        decision.mode.as_str(),
        decision.action.as_str(),
        decision.reason.as_str(),
    ) {
        ("preserve", "preserved", "policy_preserve") => {
            decision.selected.is_empty() && decision.ttl.is_none()
        }
        ("sub2api", "applied", "sub2api_tail") => {
            !decision.selected.is_empty()
                && decision.breakpoints.is_some_and(|count| count <= 4)
                && matches!(decision.ttl.as_deref(), Some("5m" | "1h"))
        }
        (
            "sub2api",
            "skipped",
            "caller_message_breakpoints"
            | "root_cache_control_present"
            | "unsupported_cache_control"
            | "no_available_slots"
            | "no_cacheable_blocks",
        ) => decision.selected.is_empty() && decision.ttl.is_none(),
        _ => false,
    };
    valid.then(|| serde_json::to_value(decision).ok()).flatten()
}
static TOKEN: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"sk-ant-[A-Za-z0-9_-]+").unwrap());
static SECRET_STRING: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
    r#"(?i)("[^"\\]*(?:authorization|cookie|api[-_]?key|token|password|secret|credential)[^"\\]*"\s*:\s*)"(?:\\.|[^"\\])*""#
).unwrap()
});
static SECRET_SCALAR: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
    r#"(?i)("(?:authorization|cookie|api[-_]?key|access[-_]?token|refresh[-_]?token|password|secret|credential|token)"\s*:\s*)(?:-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?|true|false|null)"#
).unwrap()
});
static PROXY: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"://[^\s/:]+:[^\s/@]+@").unwrap());

fn sensitive(name: &str) -> bool {
    let name = name.to_ascii_lowercase().replace('-', "_");
    [
        "authorization",
        "cookie",
        "api_key",
        "access_token",
        "refresh_token",
        "password",
        "secret",
        "credential",
    ]
    .iter()
    .any(|part| name.contains(part))
        || name == "token"
        || name.ends_with("_token")
}

/// 收集敏感字段下的字符串叶值，用于遮蔽它们在普通字段和头部里的副本。
fn collect_values(value: &Value, secrets: &mut Vec<String>, inherited: bool) {
    match value {
        Value::Object(fields) => {
            for (name, value) in fields {
                collect_values(value, secrets, inherited || sensitive(name));
            }
        }
        Value::Array(values) => {
            // 原生输入也用有序二元组表示头部，第二项继承头名的敏感性。
            let sensitive_pair = matches!(values.as_slice(), [Value::String(name), _] if sensitive(name));
            for (index, value) in values.iter().enumerate() {
                collect_values(value, secrets, inherited || (sensitive_pair && index == 1));
            }
        }
        Value::String(secret) if inherited => add_secret(secret, secrets),
        _ => {}
    }
}

fn collect(value: &Value, secrets: &mut Vec<String>) {
    collect_values(value, secrets, false);
}

fn redact_sensitive_fields(value: &mut Value) {
    match value {
        Value::Object(fields) => {
            for (name, field) in fields {
                if sensitive(name) {
                    *field = json!("[REDACTED]");
                } else {
                    redact_sensitive_fields(field);
                }
            }
        }
        Value::Array(values) => {
            for value in values {
                redact_sensitive_fields(value);
            }
        }
        _ => {}
    }
}

fn add_secret(value: &str, secrets: &mut Vec<String>) {
    if value.len() >= 4 {
        secrets.push(value.to_owned());
    }
    if let Some((scheme, token)) = value.split_once(' ') {
        if scheme.eq_ignore_ascii_case("bearer") && token.len() >= 4 {
            secrets.push(token.to_owned());
        }
    }
}

fn text(value: &str, secrets: &[String]) -> String {
    let mut value = value.to_owned();
    for secret in secrets {
        value = value.replace(secret, "[REDACTED]");
    }
    PROXY
        .replace_all(&TOKEN.replace_all(&value, "[REDACTED]"), "://[REDACTED]@")
        .into_owned()
}

fn prefix(value: &str, limit: usize) -> (&str, bool) {
    let mut end = value.len().min(limit);
    while !value.is_char_boundary(end) {
        end -= 1;
    }
    (&value[..end], end < value.len())
}

/// 截断的 JSON 去掉末尾未闭合的字符串，避免后到的凭据只剩前缀而无法脱敏。
fn closed_json_prefix(original: &str) -> &str {
    let mut quote = None;
    let mut escaped = false;
    for (index, byte) in original.bytes().enumerate() {
        if escaped {
            escaped = false;
        } else if quote.is_some() && byte == b'\\' {
            escaped = true;
        } else if byte == b'"' {
            quote = if quote.is_some() { None } else { Some(index) };
        }
    }
    &original[..quote.unwrap_or(original.len())]
}

/// 按 JSON 字段边界遮蔽整值。用原文切片保留其它字段和空白，截断的敏感值一直遮蔽到末尾。
fn mask_json_fields(original: &str, secrets: &[String]) -> io::Result<String> {
    let mut output = String::new();
    let mut pending = original;
    let mut scan = original;
    while let Some(start) = scan.find('"') {
        let quoted = &scan[start..];
        let Ok(key) = <&RawValue>::deserialize(&mut Deserializer::from_str(quoted)) else {
            break;
        };
        let key = key.get();
        scan = &quoted[key.len()..];
        let Some(after_colon) = scan.trim_start().strip_prefix(':') else {
            // 同一秘密也可能以另一种 JSON 转义重复出现，按解码值遮蔽副本。
            if key.contains('\\') && !secrets.is_empty() {
                let decoded: String = serde_json::from_str(key)?;
                let masked = text(&decoded, secrets);
                if masked != decoded {
                    output.push_str(&pending[..pending.len() - quoted.len()]);
                    output.push_str(&serde_json::to_string(&masked)?);
                    pending = scan;
                }
            }
            continue;
        };
        let name: String = serde_json::from_str(key)?;
        if !sensitive(&name) {
            continue;
        }
        let field = after_colon.trim_start();
        output.push_str(&pending[..pending.len() - field.len()]);
        output.push_str(r#""[REDACTED]""#);
        let remainder = <&RawValue>::deserialize(&mut Deserializer::from_str(field))
            .map(|value| &field[value.get().len()..])
            .unwrap_or("");
        pending = remainder;
        scan = remainder;
    }
    output.push_str(pending);
    Ok(output)
}

/// 对原文进行统一秘密替换，保留键顺序与空白。@param original 原文。@param secrets 已知秘密。@return 脱敏原文。
fn redact_body(original: &str, secrets: &[String]) -> io::Result<String> {
    let escaped: Vec<String> = secrets
        .iter()
        .map(|secret| {
            serde_json::to_string(secret).map(|encoded| encoded[1..encoded.len() - 1].to_owned())
        })
        .collect::<Result<_, _>>()?;
    let body = text(&text(&mask_json_fields(original, secrets)?, &escaped), secrets);
    let body = SECRET_STRING.replace_all(&body, "${1}\"[REDACTED]\"");
    Ok(SECRET_SCALAR
        .replace_all(&body, "${1}\"[REDACTED]\"")
        .into_owned())
}

/// 有界脱敏有序头。@param pairs 原始头。@param secrets 已知秘密。@return 脱敏头与截断标志。
fn redact_headers(pairs: &[(String, String)], secrets: &[String]) -> (Vec<(String, String)>, bool) {
    let mut headers = Vec::new();
    let mut bytes = 0;
    for (name, value) in pairs {
        if name.len() + value.len() > HEADER_LIMIT.saturating_sub(bytes) {
            return (headers, true);
        }
        let name = text(name, secrets);
        let value = if sensitive(&name) {
            "[REDACTED]".into()
        } else {
            text(value, secrets)
        };
        bytes += name.len() + value.len();
        if bytes > HEADER_LIMIT {
            return (headers, true);
        }
        headers.push((name, value));
    }
    (headers, false)
}

/// 在会话映射前冻结有界脱敏入口，info在复制前返回。@param mode 同次模式。@param headers 入站头。@param raw 原始逻辑字节。@param parsed 已解析正文。@param bearer 当前上游秘密。@return 可选入口预览。
pub(crate) fn ingress(
    mode: RequestLogMode,
    headers: &[(String, String)],
    raw: &[u8],
    parsed: &Value,
    bearer: &str,
) -> Option<Value> {
    if mode != RequestLogMode::Debug {
        return None;
    }
    ingress_snapshot(headers, raw, parsed, bearer, false)
}

fn ingress_snapshot(
    headers: &[(String, String)],
    raw: &[u8],
    parsed: &Value,
    bearer: &str,
    full: bool,
) -> Option<Value> {
    let original = std::str::from_utf8(raw).ok()?;
    let mut secrets = vec![bearer.to_owned()];
    collect(parsed, &mut secrets);
    for (name, value) in headers {
        if sensitive(name) {
            add_secret(value, &mut secrets);
        }
    }
    secrets.retain(|secret| secret.len() >= 4);
    secrets.sort_by_key(|secret| Reverse(secret.len()));
    secrets.dedup();
    let (body, representation) = if full && !raw.is_empty() {
        let mut safe = parsed.clone();
        redact_sensitive_fields(&mut safe);
        (
            redact_body(&serde_json::to_string(&safe).ok()?, &secrets).ok()?,
            "redacted_json",
        )
    } else {
        (redact_body(original, &secrets).ok()?, "http_logical_bytes")
    };
    let (body, body_truncated) = if full {
        (body.as_str(), false)
    } else {
        prefix(&body, INGRESS_PREVIEW_LIMIT)
    };
    let (headers, headers_truncated) = redact_headers(headers, &secrets);
    Some(
        json!({"source":"gateway_http_ingress","representation":representation,
        "captured_at_ms":SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_millis() as u64,
        "headers":headers,"body":body,"body_truncated":body_truncated,"headers_truncated":headers_truncated,
        "original_body_bytes":raw.len(),"original_body_sha256":format!("{:x}",Sha256::digest(raw))}),
    )
}

/// 保存内核实际决策的有界副本。@param decisions 同次决策。@return 明确完整性及数量的快照。
pub(crate) fn header_policy(decisions: &[Value]) -> Value {
    let mut stored = Vec::new();
    let mut bytes = 0;
    for decision in decisions.iter().take(1024) {
        bytes += decision.to_string().len();
        if bytes > HEADER_LIMIT {
            break;
        }
        stored.push(decision.clone());
    }
    json!({"source":"native_header_policy","status":if stored.len()==decisions.len(){"complete"}else{"truncated"},
        "observed_count":decisions.len(),"stored_count":stored.len(),"decisions":stored})
}

/// 从已确认的 AGY V2 入口补出网关逐字段决策。@param snapshot 脱敏快照。
/// @param entry_protocol 本次尝试的入口协议。@return 无。
pub(crate) fn agy_tui_ingress_header_policy(snapshot: &mut Value, entry_protocol: Option<&str>) {
    if snapshot["stage"] != "agy_ingress" || snapshot["header_policy"].is_object() {
        return;
    }
    let ingress = &snapshot["ingress"];
    let Some(headers) = ingress["headers"].as_array() else {
        return;
    };
    let names: BTreeSet<_> = headers
        .iter()
        .filter_map(|pair| {
            let name = HeaderName::from_bytes(pair[0].as_str()?.as_bytes()).ok()?;
            Some(name.as_str().to_owned())
        })
        .collect();
    let decisions: Vec<_> = names
        .into_iter()
        .map(|name| {
            // AGY 发送信封使用空的调用方头列表。会话候选与鉴权在网关单独处理。
            let (action, reason) = match name.as_str() {
                "authorization" => ("runtime", "AGY 运行时使用账号凭据生成上游授权"),
                "x-api-key" => ("context", "网关将该头作为入口鉴权候选"),
                "x-goog-api-key" if entry_protocol == Some("gemini") => {
                    ("context", "网关将该头作为入口鉴权候选")
                }
                "x-session-id" | "x-conversation-id" | "x-astrbot-conversation-id" => {
                    ("context", "网关将该头作为入口会话标识候选")
                }
                "x-claude-code-session-id" if entry_protocol == Some("anthropic_messages") => {
                    ("context", "网关将该头作为入口会话标识候选")
                }
                _ => ("drop", "网关的 AGY 请求信封不转发此入口头"),
            };
            json!({"name":name, "action":action, "reason":reason, "stage":"ingress"})
        })
        .collect();
    let mut policy = header_policy(&decisions);
    policy["source"] = json!("gateway_header_policy");
    if ingress["headers_truncated"] == true {
        policy["status"] = json!("truncated");
        policy
            .as_object_mut()
            .expect("头部处理为对象")
            .remove("observed_count");
    }
    if let Some(stages) = snapshot.get_mut("stages").and_then(Value::as_array_mut) {
        stages.push(json!({"stage":"header_policy", "source":policy["source"], "representation":"json",
            "status":policy["status"], "note":"网关入口到反重力请求信封的逐字段处理"}));
    }
    snapshot["header_policy"] = policy;
}

/// 仅生成有界字段路径差异，字段值由脱敏阶段原文提供。@param before 入口JSON。@param after 组装JSON。@return 观察差异及完整性。
fn body_changes(before: &Value, after: &Value) -> Value {
    fn visit(
        before: Option<&Value>,
        after: Option<&Value>,
        path: String,
        depth: usize,
        nodes: &mut usize,
        items: &mut Vec<Value>,
        truncated: &mut bool,
    ) {
        if before == after {
            return;
        }
        *nodes += 1;
        if *nodes > 4096 || depth > 16 || items.len() >= 128 || path.len() > 2048 {
            *truncated = true;
            return;
        }
        if let (Some(Value::Object(left)), Some(Value::Object(right))) = (before, after) {
            let keys: BTreeSet<_> = left.keys().chain(right.keys()).collect();
            for key in keys {
                if *nodes > 4096 || items.len() >= 128 {
                    *truncated = true;
                    break;
                }
                let escaped = key.replace('~', "~0").replace('/', "~1");
                visit(
                    left.get(key),
                    right.get(key),
                    format!("{path}/{escaped}"),
                    depth + 1,
                    nodes,
                    items,
                    truncated,
                );
            }
            return;
        }
        if let (Some(Value::Array(left)), Some(Value::Array(right))) = (before, after) {
            if left.len() == right.len() {
                for (index, (left, right)) in left.iter().zip(right).enumerate() {
                    if *nodes > 4096 || items.len() >= 128 {
                        *truncated = true;
                        break;
                    }
                    visit(
                        Some(left),
                        Some(right),
                        format!("{path}/{index}"),
                        depth + 1,
                        nodes,
                        items,
                        truncated,
                    );
                }
                return;
            }
        }
        let action = if before.is_none() {
            "added"
        } else if after.is_none() {
            "removed"
        } else {
            "changed"
        };
        let reason = if action == "removed"
            && matches!(path.as_str(), "/settings" | "/claude_settings" | "/env")
        {
            "调用方根本机设置已清理"
        } else {
            "入口与原生组装结果的实际字段差异"
        };
        items.push(json!({"path":path,"action":action,"reason":reason}));
    }
    let mut items = Vec::new();
    let mut truncated = false;
    visit(
        Some(before),
        Some(after),
        String::new(),
        0,
        &mut 0,
        &mut items,
        &mut truncated,
    );
    json!({"source":"observed_diff","status":if truncated{"truncated"}else{"complete"},"items":items})
}

fn snapshot(submission: &NativeSubmission, payload: &Value) -> io::Result<Value> {
    let mut secrets = vec![submission.bearer.clone()];
    collect(&submission.input, &mut secrets);
    snapshot_parts(
        submission.request.account_id,
        &submission.request.request_id,
        submission.ingress_capture.as_ref(),
        secrets,
        payload,
    )
}

fn snapshot_parts(
    account_id: i64,
    attempt_id: &str,
    ingress: Option<&Value>,
    mut secrets: Vec<String>,
    payload: &Value,
) -> io::Result<Value> {
    let rejected = payload["type"] == "error";
    let tui_ingress = payload["type"] == "tui_ingress";
    let input_only = rejected || tui_ingress;
    let pairs: Vec<(String, String)> = if input_only {
        Vec::new()
    } else {
        serde_json::from_value(payload["headers"].clone())?
    };
    let body_value: Value = if input_only {
        Value::Null
    } else {
        serde_json::from_str(payload["body"].as_str().ok_or(io::ErrorKind::InvalidData)?)?
    };
    collect(&body_value, &mut secrets);
    if let Some(wire) = payload.get("_wire_final").filter(|_| !rejected) {
        if let Some(headers) = wire["headers"].as_array() {
            for pair in headers {
                if let (Some(name), Some(value)) = (pair[0].as_str(), pair[1].as_str()) {
                    if sensitive(name) { add_secret(value, &mut secrets); }
                }
            }
        }
        if let Some(body) = wire["body"]
            .as_str()
            .and_then(|body| serde_json::from_str::<Value>(body).ok())
        {
            collect(&body, &mut secrets);
        }
    }
    for (name, value) in &pairs {
        if sensitive(name) {
            add_secret(value, &mut secrets);
        }
    }
    secrets.retain(|value| value.len() >= 4);
    secrets.sort_by_key(|value| Reverse(value.len()));
    secrets.dedup();
    // 保留组装正文的顺序和空白，仅替换秘密，避免把重新序列化的结果称为原始快照。
    let original = if input_only {
        ""
    } else {
        payload["body"].as_str().ok_or(io::ErrorKind::InvalidData)?
    };
    let redacted = redact_body(original, &secrets)?;
    let (body, truncated) = prefix(&redacted, BODY_LIMIT);
    let (headers, headers_truncated) = redact_headers(&pairs, &secrets);
    let mut value = json!({"schema_version":1,"stage":if rejected {"ingress_rejected"} else {"cc_prepared"}, "account_id":account_id,
        "attempt_id":attempt_id,"captured_at_ms":SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_millis() as u64,
        "headers":headers,"body":body,"body_truncated":truncated,"headers_truncated":headers_truncated,
        "original_body_bytes":if input_only {Value::Null} else {payload["body_bytes"].clone()},"original_body_sha256":if input_only {Value::Null} else {payload["body_sha256"].clone()}});
    if let Some(policy) = payload.get("cache_policy").filter(|_| !rejected) {
        value["cache_policy"] = message_cache_policy(policy).ok_or(io::ErrorKind::InvalidData)?;
    }
    let mut ingress_status = "unavailable";
    if let Some(ingress) = ingress {
        let input = ingress["body"].as_str().ok_or(io::ErrorKind::InvalidData)?;
        let digest = ingress["original_body_sha256"]
            .as_str()
            .ok_or(io::ErrorKind::InvalidData)?;
        if input.len() > 1024 * 1024
            || ingress["captured_at_ms"].as_u64().is_none_or(|at| {
                at == 0
                    || at
                        > value["captured_at_ms"]
                            .as_u64()
                            .unwrap_or(0)
                            .saturating_add(300_000)
            })
            || ingress["original_body_bytes"].as_u64().is_none()
            || digest.len() != 64
            || !digest.bytes().all(|byte| byte.is_ascii_hexdigit())
            || !ingress["body_truncated"].is_boolean()
            || !ingress["headers_truncated"].is_boolean()
            || ingress["headers"]
                .as_array()
                .is_none_or(|pairs| pairs.len() > 4096)
        {
            return Err(io::ErrorKind::InvalidData.into());
        }
        // 只投影定义过的字段，私有报文的额外键也不能成为未脱敏落盘旁路。
        let mut preview = json!({"source":"gateway_http_ingress","representation":"http_logical_bytes",
            "captured_at_ms":ingress["captured_at_ms"],"original_body_bytes":ingress["original_body_bytes"],
            "original_body_sha256":digest});
        let input = if (tui_ingress || payload["type"] == "tui_provider_request") && ingress["body_truncated"] == true {
            closed_json_prefix(input)
        } else { input };
        let cleaned = redact_body(input, &secrets)?;
        let changes = if !input_only && ingress["body_truncated"] == false {
            serde_json::from_str::<Value>(&cleaned)
                .ok()
                .and_then(|before| {
                    serde_json::from_str::<Value>(&redacted)
                        .ok()
                        .map(|after| body_changes(&before, &after))
                })
        } else {
            None
        };
        let (input, clipped) = prefix(
            &cleaned,
            BODY_LIMIT.saturating_sub(body.len()).min(1024 * 1024),
        );
        preview["body"] = json!(input);
        preview["body_truncated"] = json!(clipped || ingress["body_truncated"] == true);
        let input_headers: Vec<(String, String)> =
            serde_json::from_value(ingress["headers"].clone())?;
        let (pairs, clipped_headers) = redact_headers(&input_headers, &secrets);
        preview["headers"] = json!(pairs);
        preview["headers_truncated"] =
            json!(clipped_headers || ingress["headers_truncated"] == true);
        ingress_status =
            if preview["body_truncated"] == true || preview["headers_truncated"] == true {
                "truncated"
            } else {
                "complete"
            };
        preview["status"] = json!(ingress_status);
        value["ingress"] = preview;
        value["body_changes"] = changes.unwrap_or_else(|| json!({"source":"observed_diff","status":"unavailable","items":[],"note":if rejected {"本次在原生组装前拒绝，仅保存入站证据"} else {"入口预览截断或缺少可解析JSON"}}));
    } else {
        value["body_changes"] = json!({"source":"observed_diff","status":"unavailable","items":[],"note":"本次未采集入口正文"});
    }
    let mut path_truncated = false;
    if let Some(items) = value["body_changes"]["items"].as_array_mut() {
        for item in items {
            if let Some(path) = item["path"].as_str() {
                let cleaned = text(path, &secrets);
                let (bounded, clipped) = prefix(&cleaned, 2048);
                item["path"] = json!(bounded);
                path_truncated |= clipped;
            }
        }
    }
    if path_truncated {
        value["body_changes"]["status"] = json!("truncated");
    }
    let mut policy = payload.get("_header_policy").cloned().unwrap_or_else(|| json!({"source":"native_header_policy","status":"unavailable","decisions":[],"note":"历史或本次头部决策未采集"}));
    let observed_policy = policy["status"] != "unavailable";
    if let Some(decisions) = policy["decisions"]
        .as_array_mut()
        .filter(|_| observed_policy)
    {
        for decision in decisions {
            for field in ["name", "reason"] {
                if let Some(raw) = decision[field].as_str() {
                    decision[field] = json!(text(raw, &secrets));
                }
            }
        }
        // 秘密替换可能增大字符串，落盘前再次应用相同预算，并保留原观察数量。
        let observed = policy["observed_count"].clone();
        let previous_truncated = policy["status"] == "truncated";
        let mut bounded = header_policy(policy["decisions"].as_array().unwrap());
        if observed.is_number() {
            bounded["observed_count"] = observed;
        } else {
            bounded.as_object_mut().unwrap().remove("observed_count");
        }
        if previous_truncated {
            bounded["status"] = json!("truncated");
        }
        policy = bounded;
    }
    value["header_policy"] = policy;
    if tui_ingress {
        value["stage"] = json!("tui_ingress");
        value["header_policy"]["source"] = json!("gateway_header_policy");
        value.as_object_mut().unwrap().remove("body_changes");
        value["stages"] = json!([
            {"stage":"ingress","source":"gateway_http_ingress","representation":"http_logical_bytes","status":ingress_status},
            {"stage":"header_policy","source":"gateway_header_policy","representation":"json","status":value["header_policy"]["status"],"note":"网关对本次入站请求头的实际处理"},
            {"stage":"wire_final","source":"unavailable","representation":"unavailable","status":"unsupported","note":"当前 V2 内核不支持最终 TLS 写出采集。"}
        ]);
        return Ok(value);
    }
    value["stages"] = json!([
        {"stage":"ingress","source":"gateway_http_ingress","representation":"http_logical_bytes","status":ingress_status,"note":"网关会话映射前的入站逻辑正文"},
        {"stage":"header_policy","source":"native_header_policy","representation":"json","status":value["header_policy"]["status"],"note":"内核实际返回的逐字段处理决策"},
        {"stage":"cc_prepared","source":"native_cc_prepared","representation":"json_before_native_transport","status":if rejected {"unavailable"} else if truncated || headers_truncated {"truncated"} else {"complete"},"note":if rejected {"本次在原生组装前拒绝"} else {"原生最终传输前的中间值"}},
        {"stage":"wire_final","source":"unavailable","representation":"unavailable","status":"unavailable","note":"平台本次未取得独立最终TLS写出采集"}
    ]);
    if payload["type"] == "tui_provider_request" {
        value["stage"] = json!("tui_provider_request");
        if !observed_policy {
            value.as_object_mut().unwrap().remove("header_policy");
        }
        let format = payload["submission_format"]
            .as_str()
            .unwrap_or("http_request_to_local_provider");
        let wire_note = match format {
            "request_from_interactive_cli" => {
                "已取得交互 CLI 实际提交给回环的模型正文。最终 TLS 写出未采集。"
            }
            "request_to_interactive_cli" => {
                "已记录交给交互 CLI 的正文与协议选项。CLI 最终 TLS 写出的有序请求头与字节尚未采集。"
            }
            "request_to_account_sender" => {
                "已记录交给账号发送器的请求。当前发送器未采集最终 TLS 写出。"
            }
            _ => "已记录回环 HTTP 请求。独立提供方的对外 TLS 写出尚未观测。",
        };
        value["stages"] = json!([
            {"stage":"ingress","source":"gateway_http_ingress","representation":"http_logical_bytes","status":ingress_status},
            {"stage":"tui_provider_request","source":"tui_sender_http","representation":format,
                "status":if truncated || headers_truncated {"truncated"} else {"complete"}},
            {"stage":"wire_final","source":"unavailable","representation":"unavailable","status":"unavailable",
                "note":wire_note}
        ]);
    }
    if let Some(policy) = value.get("cache_policy") {
        let note = format!(
            "原生最终传输前的中间值；消息缓存策略 {} / {}，新增断点 {} 个",
            policy["mode"].as_str().unwrap_or_default(),
            policy["reason"].as_str().unwrap_or_default(),
            policy["selected"].as_array().map_or(0, Vec::len)
        );
        value["stages"][2]["note"] = json!(note);
    }
    if let Some(wire) = payload.get("_wire_final").filter(|_| !rejected) {
        append_wire(&mut value, wire, &secrets)?;
        if wire["complete"] == true && wire["body_truncated"] == false {
            if let Some(after) = wire["body"]
                .as_str()
                .and_then(|body| serde_json::from_str::<Value>(body).ok())
            {
                let mut changes = body_changes(&body_value, &after);
                let mut clipped = false;
                for item in changes["items"].as_array_mut().unwrap() {
                    let cleaned = text(item["path"].as_str().unwrap_or(""), &secrets);
                    let (path, cut) = prefix(&cleaned, 2048);
                    clipped |= cut;
                    item["path"] = json!(path);
                    item["reason"] = json!("原生组装与TLS接受正文的实际字段差异");
                }
                if clipped {
                    changes["status"] = json!("truncated");
                }
                value["final_body_changes"] = changes;
            }
        }
        if wire["complete"] == true {
            let final_pairs: Vec<(String, String)> =
                serde_json::from_value(wire["headers"].clone())?;
            let group = |pairs: &[(String, String)]| {
                let mut fields = BTreeMap::<String, Vec<String>>::new();
                for (name, value) in pairs {
                    fields
                        .entry(name.to_ascii_lowercase())
                        .or_default()
                        .push(value.clone());
                }
                fields
            };
            let before = group(&pairs);
            let after = group(&final_pairs);
            let names: BTreeSet<_> = before.keys().chain(after.keys()).collect();
            let mut items = Vec::new();
            let mut truncated = false;
            let mut bytes = 0;
            for name in names {
                if before.get(name) == after.get(name) {
                    continue;
                }
                let action = if !before.contains_key(name) {
                    "added"
                } else if !after.contains_key(name) {
                    "removed"
                } else {
                    "changed"
                };
                let cleaned = text(name, &secrets);
                let (name, clipped) = prefix(&cleaned, 4096);
                if items.len() >= 128 || bytes + name.len() > HEADER_LIMIT {
                    truncated = true;
                    break;
                }
                bytes += name.len();
                truncated |= clipped;
                items.push(
                    json!({"name":name,"action":action,"reason":"原生组装与TLS接受头的实际差异"}),
                );
            }
            value["final_header_changes"] = json!({"source":"observed_diff","status":if truncated {"truncated"} else {"complete"},"items":items});
        }
    }
    Ok(value)
}

/// 对最终证据做独立白名单投影与共同预算分配。@param value 同次快照。@param wire 私有观测。@param secrets 已登记秘密。@return 归属后的有界快照或类型错误。
fn append_wire(value: &mut Value, wire: &Value, secrets: &[String]) -> io::Result<()> {
    let complete = wire["complete"]
        .as_bool()
        .ok_or(io::ErrorKind::InvalidData)?;
    let status = wire["status"].as_str().ok_or(io::ErrorKind::InvalidData)?;
    let original = wire["body"].as_str().ok_or(io::ErrorKind::InvalidData)?;
    let pairs: Vec<(String, String)> = serde_json::from_value(wire["headers"].clone())?;
    let truncated = wire["body_truncated"]
        .as_bool()
        .ok_or(io::ErrorKind::InvalidData)?;
    let header_truncated = wire["headers_truncated"]
        .as_bool()
        .ok_or(io::ErrorKind::InvalidData)?;
    let tui = value["stage"] == "tui_provider_request";
    let source_name = if tui { "tui_sender_tls" } else { "native_tls_uprobe" };
    if wire["source"] != source_name || (tui && (wire["request_id"] != value["attempt_id"]
        || value["stages"][1]["representation"] != "request_to_account_sender"))
        || wire["representation"] != "http_entity_from_tls_accepted_write"
        || !matches!(status, "complete" | "incomplete" | "unavailable")
        || (status == "complete") != complete
        || (complete && !wire["reason"].is_null())
        || !wire["flushed"].is_null()
        || original.len() > BODY_LIMIT
        || pairs.len() > 4096
        || pairs
            .iter()
            .map(|(name, value)| name.len() + value.len())
            .sum::<usize>()
            > HEADER_LIMIT
    {
        return Err(io::ErrorKind::InvalidData.into());
    }
    if complete {
        let bytes = wire["observed_body_bytes"]
            .as_u64()
            .ok_or(io::ErrorKind::InvalidData)?;
        let hash = wire["body_sha256"]
            .as_str()
            .ok_or(io::ErrorKind::InvalidData)?;
        if bytes < original.len() as u64
            || (!truncated && bytes != original.len() as u64)
            || hash.len() != 64
            || !hash.bytes().all(|byte| byte.is_ascii_hexdigit())
            || (!truncated && hash != format!("{:x}", Sha256::digest(original.as_bytes())))
        {
            return Err(io::ErrorKind::InvalidData.into());
        }
    } else if !wire["observed_body_bytes"].is_null() || !wire["body_sha256"].is_null() {
        return Err(io::ErrorKind::InvalidData.into());
    }
    // 仅连续的HTTP前缀可以截断展示；其余不完整证据清空原文，避免事件缺口绕过整串凭据脱敏。
    let unsafe_preview = !complete && wire["reason"].as_str() != Some("HTTP_PARTIAL");
    let original = if unsafe_preview { "" } else { original };
    let preview_pairs = if unsafe_preview { &[][..] } else { &pairs[..] };
    let source = if truncated || !complete { closed_json_prefix(original) } else { original };
    let cleaned = redact_body(source, secrets)?;
    let (body, clipped) = prefix(&cleaned, BODY_LIMIT);
    let (headers, headers_clipped) = redact_headers(preview_pairs, secrets);
    let reason = wire["reason"].as_str().filter(|reason| {
        matches!(
            *reason,
            "OBSERVER_NOT_CONFIGURED"
                | "OBSERVER_CONFIGURATION"
                | "OBSERVER_START_FAILED"
                | "OBSERVER_CHANNEL"
                | "OBSERVER_START_TIMEOUT"
                | "OBSERVER_UNAVAILABLE"
                | "OBSERVER_FRAME_INVALID"
                | "OBSERVER_BINDING"
                | "OBSERVER_FINISH_TIMEOUT"
                | "IMAGE_NOT_ADMITTED"
                | "IMAGE_MISMATCH"
                | "WORKER_OWNERSHIP"
                | "WORKER_UNAVAILABLE"
                | "PROBE_ARTIFACT"
                | "BPF_LOAD_FAILED"
                | "RING_UNAVAILABLE"
                | "PROBE_ATTACH_FAILED"
                | "EVENT_INVALID"
                | "EVENT_OWNERSHIP"
                | "EVENT_SEQUENCE"
                | "CONNECTION_LIMIT"
                | "RING_FAILED"
                | "PROBE_DETACH_FAILED"
                | "COUNTS_UNAVAILABLE"
                | "EVENT_LOSS"
                | "REQUEST_AMBIGUOUS"
                | "REQUEST_NOT_OBSERVED"
                | "COMMAND_INVALID"
                | "OBSERVER_FAILED"
                | "CAPTURE_INTERRUPTED"
                | "CAPTURE_PENDING"
                | "CAPTURE_PREPARING"
                | "HTTP_HEADER_LIMIT"
                | "HTTP_UNSUPPORTED"
                | "HTTP_INVALID"
                | "HTTP_LENGTH_UNKNOWN"
                | "HTTP_EXTRA_BYTES"
                | "HTTP_PARTIAL"
                | "BODY_ENCODING"
        )
    });
    let mut final_value = json!({"source":source_name,"representation":"http_entity_from_tls_accepted_write",
        "status":status,"reason":reason.or(if complete { None } else { Some("OBSERVER_FAILED") }),
        "headers":headers,"body":body,"body_truncated":truncated || clipped || source.len() < original.len() || (unsafe_preview && !wire["body"].as_str().unwrap_or("").is_empty()),
        "headers_truncated":header_truncated || headers_clipped || (unsafe_preview && !pairs.is_empty()),
        "observed_body_bytes":wire["observed_body_bytes"],"body_sha256":wire["body_sha256"],
        "original_body_bytes":wire["observed_body_bytes"],"original_body_sha256":wire["body_sha256"],
        "complete":complete,"flushed":null});
    if let (Some(bytes), Some(hash)) = (
        wire["observed_http_bytes"].as_u64(),
        wire["http_sha256"].as_str(),
    ) {
        if !complete
            || bytes < wire["observed_body_bytes"].as_u64().unwrap_or(u64::MAX)
            || hash.len() != 64
            || !hash.bytes().all(|byte| byte.is_ascii_hexdigit())
        {
            return Err(io::ErrorKind::InvalidData.into());
        }
        final_value["observed_http_bytes"] = json!(bytes);
        final_value["http_sha256"] = json!(hash);
    }
    for field in [
        "worker_pid",
        "captured_at_ms",
        "accepted_write_count",
        "binding_generation",
    ] {
        if let Some(number) = wire[field].as_u64() {
            final_value[field] = json!(number);
        }
    }
    for field in ["worker_id", "request_id", "capture_id", "connection_id"] {
        if let Some(raw) = wire[field].as_str().filter(|raw| raw.len() <= 128) {
            final_value[field] = json!(text(raw, secrets));
        }
    }
    let final_len = body.len();
    let (prepared, clipped_prepared) = prefix(
        value["body"].as_str().unwrap_or(""),
        BODY_LIMIT.saturating_sub(final_len),
    );
    value["body"] = json!(prepared);
    value["body_truncated"] = json!(value["body_truncated"] == true || clipped_prepared);
    let remaining =
        BODY_LIMIT.saturating_sub(final_len + value["body"].as_str().unwrap_or("").len());
    let mut ingress_clipped = false;
    if let Some(input) = value.get_mut("ingress") {
        let (body, clipped) = prefix(input["body"].as_str().unwrap_or(""), remaining);
        input["body"] = json!(body);
        input["body_truncated"] = json!(input["body_truncated"] == true || clipped);
        if clipped {
            ingress_clipped = true;
            input["status"] = json!("truncated");
        }
    }
    for stage in value["stages"]
        .as_array_mut()
        .ok_or(io::ErrorKind::InvalidData)?
    {
        if stage["stage"] == "wire_final" {
            *stage = json!({"stage":"wire_final","source":source_name,"representation":"http_entity_from_tls_accepted_write",
                "status":if complete && (final_value["body_truncated"] == true || final_value["headers_truncated"] == true) {"truncated"} else {status},
                "note":if tui {"账号发送器上游 TLS 实际接受的 HTTP 明文。"} else {"原生TLS实际接受的HTTP明文；网络刷出与上游实收保持独立"}});
        } else if ((stage["stage"] == "cc_prepared" || stage["stage"] == "tui_provider_request") && clipped_prepared)
            || (stage["stage"] == "ingress" && ingress_clipped)
        {
            stage["status"] = json!("truncated");
        }
    }
    value["wire_final"] = final_value;
    Ok(())
}

/// 已脱敏的网关入站副本，以及已交给该 sender 的业务数据中需要逐字脱敏的值。
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct TuiCaptureInput {
    ingress: Value,
    repeated: Vec<String>,
    // 只接受本次内部账号发送入口提供的组装标记。
    #[serde(skip)]
    assembly: Option<bool>,
}

impl TuiCaptureInput {
    /// 生成本轮采集旁路数据。@param headers 原入站头。@param raw 入站实体。@param parsed 原正文。
    /// @param model_header_policy 本次已协商的协议头规则。@return 有界私有信封。
    pub(super) fn encode(
        headers: &HeaderMap,
        raw: &[u8],
        parsed: &Value,
        context: &[Option<&str>],
        model_header_policy: bool,
    ) -> Option<Bytes> {
        let pairs: Vec<_> = headers
            .iter()
            .map(|(name, value)| {
                (
                    name.as_str().to_owned(),
                    value.as_bytes().iter().copied().map(char::from).collect(),
                )
            })
            .collect();
        let mut ingress = ingress_snapshot(&pairs, raw, parsed, "", false)?;
        let mut selected =
            super::runtime_transport::tui_model_headers(headers, model_header_policy).ok()?;
        // 公开非流式响应需要聚合，账号源保留原生模型请求的 Accept。
        if parsed["stream"] != true {
            selected.remove("accept");
        }
        // 旧 sender 仅读取 ingress 的既有字段。记录真正被协议选择器接纳的名称，不保存值。
        ingress["_tui_context"] = json!(context.iter().flatten().collect::<Vec<_>>());
        ingress["_tui_options"] = json!(selected.keys().collect::<Vec<_>>());
        ingress["_version_preserved"] =
            json!(selected.get("anthropic-version").is_some_and(|version| {
                headers.get_all("anthropic-version").iter().count() == 1
                    && headers
                        .get("anthropic-version")
                        .is_some_and(|raw| raw.as_bytes() == version.as_bytes())
            }));
        let mut repeated = Vec::new();
        collect(parsed, &mut repeated);
        let body = std::str::from_utf8(raw).ok()?;
        for (k, v) in &pairs {
            if sensitive(k) {
                let mut values = Vec::new();
                add_secret(v, &mut values);
                repeated.extend(values.into_iter().filter(|secret| {
                    let escaped = serde_json::to_string(secret).expect("字符串可编码");
                    body.contains(secret)
                        || body.contains(&escaped[1..escaped.len() - 1])
                        || selected.values().any(|v| v.contains(secret))
                }));
            }
        }
        repeated.sort_unstable();
        repeated.dedup();
        let bytes = serde_json::to_vec(&Self {
            ingress,
            repeated,
            assembly: None,
        })
        .ok()?;
        (bytes.len() <= SNAPSHOT_LIMIT).then(|| Bytes::from(bytes))
    }

    /// 合并网关实际选项与受管发送器组装声明。@param pairs 本次提交头。
    /// @param wire 同次传输证据。@return 有来源的逐名称决策；旧组件缺失的来源保持未知。
    fn decisions(&self, pairs: &[(String, String)], wire: Option<&Value>) -> Option<Value> {
        let mut rows = BTreeMap::new();
        if let Some(selected) = self.ingress["_tui_options"].as_array() {
            for pair in self.ingress["headers"].as_array()? {
                let name = pair[0].as_str()?.to_ascii_lowercase();
                let extracted = self.ingress["_tui_context"]
                    .as_array()
                    .is_some_and(|names| names.iter().any(|key| key.as_str() == Some(&name)));
                let entry = if extracted {
                    if name == "x-claude-code-agent-id" {
                        ("context", "网关读取子代理标识，用于核对本轮派工")
                    } else {
                        ("context", "网关读取本次请求的会话归属")
                    }
                } else if selected.iter().any(|key| key.as_str() == Some(&name)) {
                    if name == "anthropic-version" && self.ingress["_version_preserved"] == true {
                        ("keep", "网关保留调用方的协议版本")
                    } else if !matches!(name.as_str(), "anthropic-version" | "anthropic-beta") {
                        ("keep", "按已登记的协议头规则保留调用方值")
                    } else {
                        ("runtime", "网关规范化并汇总本轮协议声明")
                    }
                } else {
                    ("drop", "网关未将调用方该头转交给模型组装器")
                };
                rows.insert(name, entry);
            }
        }
        if let Some(explicit_version) = self.assembly {
            for (name, _) in pairs {
                let reason = match name.as_str() {
                    "authorization" => "由本轮账号授权生成",
                    "accept" if rows.get(name).is_some_and(|(action, _)| *action == "keep") => {
                        continue;
                    }
                    "accept" => "取自本轮 SDK 的流式请求或发送器默认值",
                    "content-type" | "accept-encoding" => "受管组装器按模型流式请求设置",
                    "anthropic-version" if !explicit_version => "受管组装器采用默认协议版本",
                    "anthropic-version" => {
                        rows.entry(name.clone())
                            .or_insert(("runtime", "受管组装器使用本轮协议版本"));
                        continue;
                    }
                    "anthropic-beta" => "受管组装器合并功能声明与账号必需的 OAuth 声明",
                    "user-agent" | "x-app" => "取自当前原生进程的模型回调",
                    name if name.starts_with("x-stainless-") => "取自当前原生 SDK 的模型回调",
                    "x-claude-code-session-id"
                        if rows
                            .get(name)
                            .is_some_and(|(action, _)| *action == "context") =>
                    {
                        rows.insert(
                            name.clone(),
                            (
                                "context",
                                "网关读取入站会话归属，发送器按本轮绑定设置出站会话",
                            ),
                        );
                        continue;
                    }
                    "x-claude-code-session-id" => "按本轮绑定设置出站会话",
                    _ => continue,
                };
                rows.insert(name.clone(), ("runtime", reason));
            }
        }
        if let Some(wire) = wire {
            rows.insert(
                "content-length".into(),
                ("runtime", "账号发送器按本次提交的正文字节数生成"),
            );
            if wire["headers"].as_array().is_some_and(|headers| {
                headers.iter().any(|pair| {
                    pair[0]
                        .as_str()
                        .is_some_and(|name| name.eq_ignore_ascii_case("host"))
                })
            }) && !pairs
                .iter()
                .any(|(name, _)| name.eq_ignore_ascii_case("host"))
            {
                rows.insert(
                    "host".into(),
                    ("runtime", "HTTP 客户端按目标地址补入，已在最终写出观测到"),
                );
            }
        }
        if rows.is_empty() {
            return None;
        }
        let decisions: Vec<_> = rows
            .into_iter()
            .map(|(name, (action, reason))| json!({"name":name, "action":action, "reason":reason}))
            .collect();
        let mut policy = header_policy(&decisions);
        if self.ingress["headers_truncated"] == true {
            policy["status"] = json!("truncated");
            policy.as_object_mut()?.remove("observed_count");
        }
        Some(policy)
    }

    /// 持久化独立于 CLI 的网关入口及头部决策。@param directory 私有目录。
    /// @param account 当前账号。@param attempt 已认领的发送尝试。@return 写入结果。
    pub(super) fn save_ingress(self, directory: &Path, account: i64, attempt: Uuid) -> io::Result<()> {
        let mut payload = json!({"type":"tui_ingress"});
        if let Some(policy) = self.decisions(&[], None) {
            payload["_header_policy"] = policy;
        }
        let value = snapshot_parts(account, &attempt.to_string(), Some(&self.ingress), self.repeated, &payload)?;
        save_snapshot(directory, attempt, &value)
    }

    /// 按实发回环观察落盘，复用账号采集的目录、脱敏、时间与容量合同。
    /// @param directory 账号私有目录。@param account 账号 ID。@param attempt 单次预留 UUID。
    /// @param pairs 实际提交头。@param raw 已提交实体。@param format 已协商的提交表示。
    /// @param legacy_reader 对旧读取器继续编码历史表示。@param wire 同一次尝试的最终写出。@return 保存结果。
    pub(super) fn save(
        self,
        directory: &Path,
        account: i64,
        attempt: Uuid,
        pairs: Vec<(String, String)>,
        raw: Vec<u8>,
        format: &'static str,
        legacy_reader: bool,
        wire: Option<Value>,
    ) -> io::Result<()> {
        let digest = hex::encode(Sha256::digest(&raw));
        let size = raw.len();
        let body = String::from_utf8(raw).map_err(|_| io::ErrorKind::InvalidData)?;
        let policy = self.decisions(&pairs, wire.as_ref());
        let mut payload = json!({"type":"tui_provider_request","headers":pairs,"body":body,
            "body_bytes":size,"body_sha256":digest,"submission_format":format});
        if let Some(policy) = policy {
            payload["_header_policy"] = policy;
        }
        if let Some(wire) = wire {
            payload["_wire_final"] = wire;
        }
        let mut value = snapshot_parts(
            account,
            &attempt.to_string(),
            Some(&self.ingress),
            self.repeated,
            &payload,
        )?;
        if legacy_reader {
            // 旧控制端只接受历史表示。另存已确认的提交去向，供升级后读取同一份文件。
            let stage = &mut value["stages"][1];
            stage["submission_format"] = json!(format);
            stage["representation"] = json!("http_request_to_local_provider");
        }
        save_snapshot(directory, attempt, &value)
    }
}

/// 预留现有后台写入容量。@return 忙时跳过本轮采集。
pub(super) fn tui_writer() -> Option<tokio::sync::SemaphorePermit<'static>> {
    WRITERS.try_acquire().ok()
}

fn save(directory: &Path, submission: &NativeSubmission, payload: &Value) -> io::Result<()> {
    let id =
        Uuid::parse_str(&submission.request.request_id).map_err(|_| io::ErrorKind::InvalidInput)?;
    let value = snapshot(submission, payload)?;
    save_snapshot(directory, id, &value)
}

fn save_snapshot(directory: &Path, id: Uuid, value: &Value) -> io::Result<()> {
    let rejected = value["stage"] == "ingress_rejected";
    let suffix = if rejected { ".rejected.json" } else { ".json" };
    let limit = if rejected {
        REJECTED_SNAPSHOT_LIMIT
    } else {
        SNAPSHOT_LIMIT
    };
    let bytes = serde_json::to_vec(&value)?;
    if bytes.len() > limit {
        return Err(io::ErrorKind::InvalidData.into());
    }
    let _guard = STORAGE.lock().map_err(|_| io::ErrorKind::Other)?;
    fs::create_dir_all(directory)?;
    if fs::symlink_metadata(directory)?.file_type().is_symlink() {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    #[cfg(unix)]
    fs::set_permissions(directory, fs::Permissions::from_mode(0o700))?;
    // 初始250ms慢写可能晚于最终采集完成；同一把锁内保留更完整的同请求证据。
    let destination = directory.join(format!("{id}{suffix}"));
    {
        let mut options = OpenOptions::new();
        options.read(true);
        #[cfg(unix)]
        options.custom_flags(O_NOFOLLOW | O_NONBLOCK);
        match options.open(&destination) {
            Ok(file) => {
                if !file.metadata()?.is_file() {
                    return Err(io::ErrorKind::InvalidData.into());
                }
                let mut previous = Vec::new();
                file.take(limit as u64 + 1).read_to_end(&mut previous)?;
                if previous.len() <= limit {
                    if let Ok(previous) = serde_json::from_slice::<Value>(&previous) {
                        let rank = |wire: &Value| match wire["status"].as_str() {
                            Some("complete") => 3,
                            Some("incomplete") => 2,
                            Some("unavailable") => 1,
                            _ => 0,
                        };
                        if previous["account_id"] == value["account_id"]
                            && previous["attempt_id"] == value["attempt_id"]
                            && rank(&previous["wire_final"]) > rank(&value["wire_final"])
                        {
                            return Ok(());
                        }
                    }
                }
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error),
        }
    }
    let mut files = Vec::new();
    for entry in fs::read_dir(directory)? {
        let entry = entry?;
        let path = entry.path();
        if path.extension().is_some_and(|ext| ext == "tmp")
            && path
                .file_stem()
                .and_then(|name| name.to_str())
                .is_some_and(|name| Uuid::parse_str(name).is_ok())
        {
            // 同一把锁覆盖所有写入，遗留临时文件来自中断的旧写入。
            fs::remove_file(&path)?;
            continue;
        }
        if path.extension().is_some_and(|ext| ext == "json")
            && path
                .file_stem()
                .and_then(|name| name.to_str())
                .is_some_and(|name| Uuid::parse_str(name.trim_end_matches(".rejected")).is_ok())
        {
            let metadata = match fs::symlink_metadata(&path) {
                Ok(metadata) => metadata,
                Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
                Err(error) => return Err(error),
            };
            if !metadata.is_file() {
                return Err(io::ErrorKind::InvalidData.into());
            }
            let protected = path
                .file_stem()
                .and_then(|name| name.to_str())
                .is_some_and(|name| name.ends_with(".rejected"));
            files.push((protected, metadata.modified()?, path, metadata.len()));
        }
    }
    // 拒绝证据优先于正常快照；正常请求不能通过容量轮转清掉失败入站。
    files.sort_by_key(|(protected, modified, _, _)| (*protected, *modified));
    let mut total: u64 = files.iter().map(|(_, _, _, length)| length).sum();
    for (protected, _, path, length) in files {
        if total + bytes.len() as u64 <= STORAGE_LIMIT {
            break;
        }
        if protected && !rejected {
            continue;
        }
        // 独立的按天清理可能已回收该旧文件，缺失仍代表空间已释放。
        match fs::remove_file(path) {
            Ok(()) => {}
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error),
        }
        total -= length;
    }
    if total + bytes.len() as u64 > STORAGE_LIMIT {
        return Err(io::ErrorKind::Other.into());
    }
    let temporary = directory.join(format!("{id}.tmp"));
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    options.mode(0o600);
    let result = (|| {
        let mut file = options.open(&temporary)?;
        file.write_all(&bytes)?;
        fs::rename(&temporary, destination)
    })();
    if result.is_err() {
        let _ = fs::remove_file(temporary);
    }
    result
}

/// 后台保存已鉴权的本地拒绝入站。@param directory 私有网关目录。@param id 根请求。@param headers 原始头。@param raw 已读取的正文。@param token 需要脱敏的入口密钥。@param full 是否保存完整正文。@return 采集队列状态。
pub(crate) fn record_gateway_rejection(
    directory: &Path,
    id: &str,
    headers: HeaderMap,
    raw: Option<Bytes>,
    token: String,
    full: bool,
) -> &'static str {
    let Ok(id) = Uuid::parse_str(id) else {
        return "dropped";
    };
    let Ok(permit) = WRITERS.try_acquire() else {
        return "dropped";
    };
    let directory = directory.to_path_buf();
    spawn_blocking(move || {
        let _permit = permit;
        let headers: Vec<(String, String)> = headers
            .iter()
            .filter_map(|(name, value)| Some((name.as_str().into(), value.to_str().ok()?.into())))
            .collect();
        let json_body = raw
            .as_ref()
            .and_then(|raw| serde_json::from_slice::<Value>(raw).ok());
        let (body, parsed) = json_body
            .as_ref()
            .map_or((&[][..], &Value::Null), |parsed| {
                (raw.as_deref().unwrap_or_default(), parsed)
            });
        let Some(mut preview) = ingress_snapshot(&headers, body, parsed, &token, full) else {
            return;
        };
        let available = json_body.is_some();
        if !available {
            preview["original_body_bytes"] = json!(raw.as_ref().map(Bytes::len));
            preview["original_body_sha256"] =
                json!(raw.as_ref().map(|raw| format!("{:x}", Sha256::digest(raw))));
        }
        let status = if !available {
            "unavailable"
        } else if preview["body_truncated"] == true {
            "truncated"
        } else {
            "complete"
        };
        let mut stage = json!({"stage":"ingress","source":"gateway_http_ingress","representation":preview["representation"],"status":status});
        if !available {
            stage["note"] = json!("已保存入站头部，正文读取、解码或 JSON 解析未完成");
        }
        let mut snapshot = if full { json!({}) } else { preview.clone() };
        snapshot["schema_version"] = json!(1);
        snapshot["stage"] = json!("ingress_rejected");
        snapshot["attempt_id"] = json!(id.to_string());
        snapshot["ingress"] = preview;
        snapshot["stages"] = json!([stage]);
        if let Err(error) = save_snapshot(&directory, id, &snapshot) {
            tracing::warn!(request_id=%id, reason=?error.kind(), "网关拒绝的入站采集保存失败");
        }
    });
    "queued"
}

/// 读取有界且匹配根请求的网关拒绝快照。@param directory 私有网关目录。@param id 根请求。@return 状态及脱敏证据。
pub(crate) async fn read_gateway_rejection(directory: &Path, id: &str) -> Value {
    let Ok(id) = Uuid::parse_str(id) else {
        return json!({"state":"missing"});
    };
    let path = directory.join(format!("{id}.rejected.json"));
    spawn_blocking(move || {
        let mut options = OpenOptions::new();
        options.read(true);
        #[cfg(unix)]
        options.custom_flags(O_NOFOLLOW | O_NONBLOCK);
        let Ok(file) = options.open(path) else {
            return json!({"state":"missing"});
        };
        let Ok(metadata) = file.metadata() else {
            return json!({"state":"missing"});
        };
        if !metadata.is_file() || metadata.len() > REJECTED_SNAPSHOT_LIMIT as u64 {
            return json!({"state":"missing"});
        }
        if metadata
            .modified()
            .ok()
            .and_then(|at| at.elapsed().ok())
            .is_some_and(|age| age >= GATEWAY_RETENTION)
        {
            return json!({"state":"expired"});
        }
        let mut bytes = Vec::new();
        if file
            .take(REJECTED_SNAPSHOT_LIMIT as u64 + 1)
            .read_to_end(&mut bytes)
            .is_err()
            || bytes.len() > REJECTED_SNAPSHOT_LIMIT
        {
            return json!({"state":"missing"});
        }
        let Ok(value) = serde_json::from_slice::<Value>(&bytes) else {
            return json!({"state":"missing"});
        };
        if value["stage"] != "ingress_rejected" || value["attempt_id"] != id.to_string() {
            return json!({"state":"missing"});
        }
        let mut result = json!({"state":"saved"});
        result["snapshot"] = value;
        result
    })
    .await
    .unwrap_or_else(|_| json!({"state":"missing"}))
}

/// 随诊断保留周期清理过期正文。@param directory 网关私有目录。
pub(crate) fn prune_gateway_rejections(directory: PathBuf) {
    spawn_blocking(move || {
        let Ok(_guard) = STORAGE.lock() else { return };
        let Ok(info) = fs::symlink_metadata(&directory) else {
            return;
        };
        if !info.is_dir() {
            return;
        }
        let Ok(entries) = fs::read_dir(&directory) else {
            return;
        };
        for entry in entries.flatten() {
            let name = entry.file_name();
            if !name
                .to_str()
                .and_then(|name| name.strip_suffix(".rejected.json"))
                .is_some_and(|id| Uuid::parse_str(id).is_ok())
            {
                continue;
            }
            let path = entry.path();
            if fs::symlink_metadata(&path).is_ok_and(|info| {
                info.is_file()
                    && info
                        .modified()
                        .ok()
                        .and_then(|at| at.elapsed().ok())
                        .is_some_and(|age| age >= GATEWAY_RETENTION)
            }) && let Err(error) = fs::remove_file(path)
            {
                tracing::warn!(reason=?error.kind(), "过期入站快照清理失败");
            }
        }
    });
}

/// 有界保存已验证事件；失败只影响采集状态。
/// @param directory 账号配置的私有目录；省略时关闭。
/// @param submission 当前尝试的归属与已知凭据。
/// @param payload 二进制输出的组装快照。
/// @param policy 同次内核实际头部决策。
/// @return 后台写入句柄，或disabled/dropped准入原因。
fn schedule(
    directory: Option<&str>,
    submission: &NativeSubmission,
    payload: &Value,
    policy: Option<&Value>,
) -> Result<JoinHandle<io::Result<()>>, &'static str> {
    // 在克隆正文和申请磁盘写入之前执行同次模式门控。
    if submission.log_mode != RequestLogMode::Debug {
        return Err("disabled");
    }
    let Some(directory) = directory else {
        return Err("disabled");
    };
    let Ok(permit) = WRITERS.try_acquire() else {
        return Err("dropped");
    };
    let directory = directory.to_owned();
    let submission = submission.clone();
    let mut payload = payload.clone();
    if let Some(policy) = policy {
        payload["_header_policy"] = policy.clone();
    }
    let write = spawn_blocking(move || {
        let _permit = permit;
        let result = save(Path::new(&directory), &submission, &payload);
        if let Err(error) = &result {
            tracing::warn!(request_id = %submission.request.request_id, account_id = submission.request.account_id,
                layer = "native_tls_capture", reason = ?error.kind(), "原生私有采集保存失败");
        }
        result
    });
    Ok(write)
}

/// 将私有快照排入有界后台写入。@param directory 私有目录。@param submission 当前归属。@param payload 原生快照。@param policy 同次决策。@return queued或即时拒绝原因。
pub(crate) fn record_queued(
    directory: Option<&str>,
    submission: &NativeSubmission,
    payload: &Value,
    policy: Option<&Value>,
) -> String {
    match schedule(directory, submission, payload, policy) {
        Ok(_) => "queued".into(),
        Err(reason) => reason.into(),
    }
}

/// 有界等待私有保存结果，适用于后台最终收口。@param directory 私有目录。@param submission 当前归属。@param payload 原生快照。@param policy 同次决策。@return 保存状态。
pub(crate) async fn record(
    directory: Option<&str>,
    submission: &NativeSubmission,
    payload: &Value,
    policy: Option<&Value>,
) -> String {
    let write = match schedule(directory, submission, payload, policy) {
        Ok(write) => write,
        Err(reason) => return reason.into(),
    };
    // 磁盘阻塞时及时交还模型响应，后台写入仍持有有界许可。
    let result = tokio::time::timeout(Duration::from_millis(250), write).await;
    if result.is_err() {
        return "timeout".into();
    }
    if matches!(result, Ok(Ok(Ok(())))) {
        "saved"
    } else {
        "failed"
    }
    .into()
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 仅有入口的 AGY V2 快照可显示鉴权、会话候选及删除动作，头部截断时保留未知总数。
    #[test]
    fn agy_tui_ingress_policy_uses_protocol_and_saved_header_names() {
        let snapshot = json!({"stage":"agy_ingress", "ingress":{
            "headers":[["X-Goog-Api-Key","synthetic-value"],["X-Session-Id","session"],
                ["x-session-id","duplicate"],["X-Claude-Code-Session-Id","other-session"],
                ["Authorization","[REDACTED]"],["X-Conversation-Id","generic-conversation"],
                ["X-Astrbot-Conversation-Id","conversation"],["X-Custom-Client-Tag","client-tag"]],
            "body":"{}", "headers_truncated":false},
            "stages":[{"stage":"ingress","status":"complete"}]});
        let actions = |value: &Value| {
            value["header_policy"]["decisions"]
                .as_array()
                .unwrap()
                .iter()
                .map(|row| {
                    (
                        row["name"].as_str().unwrap().to_owned(),
                        row["action"].as_str().unwrap().to_owned(),
                    )
                })
                .collect::<BTreeMap<_, _>>()
        };
        let mut gemini = snapshot.clone();
        agy_tui_ingress_header_policy(&mut gemini, Some("gemini"));
        agy_tui_ingress_header_policy(&mut gemini, Some("gemini"));
        let gemini_actions = actions(&gemini);
        assert_eq!(gemini_actions["x-goog-api-key"], "context");
        assert_eq!(gemini_actions["x-session-id"], "context");
        assert_eq!(gemini_actions["x-conversation-id"], "context");
        assert_eq!(gemini_actions["x-astrbot-conversation-id"], "context");
        assert_eq!(gemini_actions["x-claude-code-session-id"], "drop");
        assert_eq!(gemini_actions["x-custom-client-tag"], "drop");
        assert_eq!(gemini_actions["authorization"], "runtime");
        assert_eq!(gemini["header_policy"]["observed_count"], 7);
        assert!(!gemini["header_policy"].to_string().contains("synthetic-value"));
        assert_eq!(gemini["ingress"], snapshot["ingress"]);
        assert_eq!(gemini["stages"].as_array().unwrap().len(), 2);
        assert_eq!(gemini["stages"][1]["stage"], "header_policy");
        assert!(gemini.get("wire_final").is_none());

        let mut messages = snapshot;
        messages["ingress"]["headers_truncated"] = json!(true);
        agy_tui_ingress_header_policy(&mut messages, Some("anthropic_messages"));
        let messages_actions = actions(&messages);
        assert_eq!(messages_actions["x-goog-api-key"], "drop");
        assert_eq!(messages_actions["x-claude-code-session-id"], "context");
        assert_eq!(messages_actions["x-conversation-id"], "context");
        assert_eq!(messages_actions["x-astrbot-conversation-id"], "context");
        assert_eq!(messages_actions["x-custom-client-tag"], "drop");
        assert_eq!(messages["header_policy"]["status"], "truncated");
        assert!(messages["header_policy"].get("observed_count").is_none());
        assert_eq!(messages["stages"][1]["status"], "truncated");
    }

    /// 相同入口头只在实际选为归属线索时标记为上下文，代理来头仍按实际选择记录。
    #[test]
    fn tui_capture_records_only_consumed_context_headers() {
        let mut headers = HeaderMap::new();
        for name in [
            "x-claude-code-agent-id",
            "x-session-id",
            "cloudfront-forwarded-proto",
        ] {
            headers.insert(name, "fixture".parse().unwrap());
        }
        for used in [true, false] {
            let context = [
                used.then_some("x-claude-code-agent-id"),
                used.then_some("x-session-id"),
            ];
            let bytes =
                TuiCaptureInput::encode(&headers, b"{}", &json!({}), &context, false).unwrap();
            let input: TuiCaptureInput = serde_json::from_slice(&bytes).unwrap();
            let policy = input.decisions(&[], None).unwrap();
            let rows = policy["decisions"].as_array().unwrap();
            let action = |name: &str| {
                rows.iter().find(|row| row["name"] == name).unwrap()["action"]
                    .as_str()
                    .unwrap()
            };
            assert_eq!(
                action("x-claude-code-agent-id"),
                if used { "context" } else { "drop" }
            );
            assert_eq!(
                action("x-session-id"),
                if used { "context" } else { "drop" }
            );
            assert_eq!(action("cloudfront-forwarded-proto"), "drop");
        }
    }

    /// 真实回环提交使用独立阶段；两端凭据在任意头、正文副本中均脱敏。
    #[test]
    fn tui_provider_capture_keeps_actual_stage_and_redacts_both_ends() {
        let root = std::env::temp_dir().join(format!("tui-provider-capture-{}", Uuid::new_v4()));
        let attempt = Uuid::new_v4();
        let mut headers = HeaderMap::new();
        headers.insert("authorization", "Bearer outside-only-key".parse().unwrap());
        headers.insert("cookie", "strictly-header-only".parse().unwrap());
        let raw = br#"{"metadata":{"secret":"inside-metadata"},"messages":[{"role":"user","content":"outside-only-key inside-metadata provided-locally"}]}"#;
        let parsed = serde_json::from_slice(raw).unwrap();
        let input = TuiCaptureInput::encode(&headers, raw, &parsed, &[], false).unwrap();
        assert!(
            !std::str::from_utf8(&input)
                .unwrap()
                .contains("strictly-header-only")
        );
        let input: TuiCaptureInput = serde_json::from_slice(&input).unwrap();
        let sent = br#"{"messages":[{"role":"user","content":"outside-only-key inside-metadata provided-locally"}],"stream":true}"#;
        input
            .save(
                &root,
                7,
                attempt,
                vec![
                    ("Authorization".into(), "Bearer provided-locally".into()),
                    (
                        "X-Synthetic".into(),
                        "outside-only-key inside-metadata".into(),
                    ),
                ],
                sent.to_vec(),
                "http_request_written_to_loopback_provider", false, None,
            )
            .unwrap();
        let stored = fs::read_to_string(root.join(format!("{attempt}.json"))).unwrap();
        for secret in [
            "outside-only-key",
            "inside-metadata",
            "provided-locally",
            "strictly-header-only",
        ] {
            assert!(!stored.contains(secret));
        }
        let snapshot: Value = serde_json::from_str(&stored).unwrap();
        assert_eq!(snapshot["stage"], "tui_provider_request");
        assert_eq!(snapshot["stages"][1]["representation"], "http_request_written_to_loopback_provider");
        assert_eq!(
            snapshot["original_body_sha256"],
            hex::encode(Sha256::digest(sent))
        );
        assert_eq!(
            snapshot["ingress"]["original_body_sha256"],
            hex::encode(Sha256::digest(raw))
        );
        assert_eq!(snapshot["stages"][2]["status"], "unavailable");
        assert!(snapshot.get("wire_final").is_none());
        fs::remove_dir_all(root).unwrap();
    }

    /// 敏感对象和数组整值遮蔽，重复在普通字段中的叶值也须在落盘前替换。
    #[test]
    fn tui_ingress_masks_structured_fields_and_repeated_values() {
        let attempt = Uuid::new_v4();
        let dir = std::env::temp_dir().join(format!("tui-ingress-redaction-{attempt}"));
        let raw = br#"{ "credentials": {"item":"fixture-nested"}, "secr\u0065ts": [{"v":"fixture-array"},42], "password":false, "note":"fixt\u0075re-nested / fixture-array", "ordinary":"visible" }"#;
        let parsed = serde_json::from_slice(raw).unwrap();
        let encoded = TuiCaptureInput::encode(&HeaderMap::new(), raw, &parsed, &[], true).unwrap();
        let input: TuiCaptureInput = serde_json::from_slice(&encoded).unwrap();
        input.save_ingress(&dir, 1, attempt).unwrap();
        let stored = fs::read_to_string(dir.join(format!("{attempt}.json"))).unwrap();
        assert!(!stored.contains("fixture-nested") && !stored.contains("fixture-array"));
        let snapshot: Value = serde_json::from_str(&stored).unwrap();
        let preview = &snapshot["ingress"];
        assert_eq!(preview["original_body_sha256"], hex::encode(Sha256::digest(raw)));
        assert_eq!(preview["body"], r#"{ "credentials": "[REDACTED]", "secr\u0065ts": "[REDACTED]", "password":"[REDACTED]", "note":"[REDACTED] / [REDACTED]", "ordinary":"visible" }"#);
        assert_eq!(mask_json_fields(r#"{"credentials":{"value":"partial"#, &[]).unwrap(),
                   r#"{"credentials":"[REDACTED]""#);
        fs::remove_dir_all(dir).unwrap();
    }

    /// 入口在提供方口令中间被裁剪时，未闭合字段不能将口令前缀写入私有文件。
    #[test]
    fn tui_capture_clips_before_unclosed_secret() {
        let root = std::env::temp_dir().join(format!("tui-clipped-{}", Uuid::new_v4()));
        let attempt = Uuid::new_v4();
        let start = "{\"metadata\":{\"note\":\"";
        let secret = "unique-CANARY-and-the-remainder";
        let visibly_cut = "unique-CANARY";
        let raw = format!("{start}{}{secret}\"}}}}", "x".repeat(INGRESS_PREVIEW_LIMIT-start.len()-visibly_cut.len()));
        let parsed = serde_json::from_str(&raw).unwrap();
        let input = TuiCaptureInput::encode(&HeaderMap::new(), raw.as_bytes(), &parsed, &[], false)
            .unwrap();
        let input: TuiCaptureInput = serde_json::from_slice(&input).unwrap();
        assert!(input.ingress["body"].as_str().unwrap().ends_with(visibly_cut));
        input.save(&root,7,attempt,vec![("Authorization".into(),format!("Bearer {secret}"))],b"{}".to_vec(),"request_to_account_sender",false,None).unwrap();
        let stored = fs::read_to_string(root.join(format!("{attempt}.json"))).unwrap();
        let snapshot: Value = serde_json::from_str(&stored).unwrap();
        assert_eq!(snapshot["stages"][1]["representation"], "request_to_account_sender");
        assert_eq!(snapshot["stages"][2]["status"], "unavailable");
        assert!(!stored.contains(visibly_cut));
        fs::remove_dir_all(root).unwrap();
    }

    /// 发送前拒绝仍保存脱敏入站，明确标记组装与TLS尚未发生。
    /// @return 无；原始哈希、秘密脱敏或阶段归属变化时失败。
    #[tokio::test]
    async fn rejected_input_keeps_private_ingress_without_fabricated_outbound() {
        let mut submission = submission();
        let raw = "{ \"metadata\": {\"api_key\":\"synthetic-bearer\"}, \"messages\": [] }";
        submission.ingress_capture = ingress(
            RequestLogMode::Debug,
            &[("Authorization".into(), "Bearer synthetic-bearer".into())],
            raw.as_bytes(),
            &serde_json::from_str(raw).unwrap(),
            &submission.bearer,
        );
        let payload = json!({"type":"error","error":"private-runtime-error", "body":"untrusted-error-body", "body_bytes":99});
        let directory = std::env::temp_dir().join(format!("native-rejected-{}", Uuid::new_v4()));
        let result = record(directory.to_str(), &submission, &payload, None).await;
        assert!(matches!(result.as_str(), "saved" | "timeout"));
        let path = directory.join(format!("{}.rejected.json", submission.request.request_id));
        for _ in 0..100 {
            if path.exists() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        let stored = fs::read_to_string(path).unwrap();
        assert!(!stored.contains("synthetic-bearer"));
        assert!(!stored.contains("private-runtime-error"));
        assert!(!stored.contains("untrusted-error-body"));
        let value: Value = serde_json::from_str(&stored).unwrap();
        assert_eq!(value["stage"], "ingress_rejected");
        assert_eq!(
            value["ingress"]["original_body_sha256"],
            format!("{:x}", Sha256::digest(raw.as_bytes()))
        );
        assert_eq!(
            value["ingress"]["body"],
            raw.replace("synthetic-bearer", "[REDACTED]")
        );
        assert_eq!(value["stages"][2]["status"], "unavailable");
        assert_eq!(value["stages"][3]["status"], "unavailable");
        assert_eq!(value["body"], "");
        assert!(value["original_body_sha256"].is_null());
        submission.log_mode = RequestLogMode::Info;
        assert_eq!(
            record(directory.to_str(), &submission, &payload, None).await,
            "disabled"
        );
        fs::remove_dir_all(directory).unwrap();
    }

    /// 缓存诊断只持久化已知枚举与有界位置，私有扩展和畸形结构受控拒绝。
    /// @return 无；秘密扩展可进入快照或诊断丢失时失败。
    #[test]
    fn message_cache_policy_snapshot_is_bounded_and_explicit() {
        let policy = json!({"mode":"sub2api","action":"applied","reason":"sub2api_tail",
            "selected":[{"message":2,"block":0},{"message":4,"block":0}],"breakpoints":2,"ttl":"1h"});
        assert_eq!(message_cache_policy(&policy), Some(policy.clone()));
        for (key, bad) in [
            ("reason", json!("synthetic-private-secret")),
            ("selected", json!([{"message":-1,"block":0}])),
            (
                "selected",
                json!([{"message":0,"block":0,"secret":"synthetic"}]),
            ),
            ("breakpoints", json!(5)),
            ("ttl", json!(["1h"])),
            ("secret", json!("synthetic-private-secret")),
        ] {
            let mut invalid = policy.clone();
            invalid[key] = bad;
            assert!(message_cache_policy(&invalid).is_none());
        }
        let payload = json!({"headers":[],"body":"{\"messages\":[]}","cache_policy":policy});
        let stored = snapshot(&submission(), &payload).unwrap();
        assert_eq!(stored["cache_policy"], policy);
        assert!(
            stored["stages"][2]["note"]
                .as_str()
                .unwrap()
                .contains("sub2api")
        );
    }

    #[tokio::test]
    async fn info_short_circuits_before_creating_capture_files() {
        let mut submission = submission();
        submission.log_mode = RequestLogMode::Info;
        let root = std::env::temp_dir().join(format!("info-capture-{}", Uuid::new_v4()));
        assert_eq!(
            record(
                root.to_str(),
                &submission,
                &json!({"body":"无效采集输入"}),
                None
            )
            .await,
            "disabled"
        );
        assert!(!root.exists());
        let mut value = serde_json::to_value(&submission).unwrap();
        value.as_object_mut().unwrap().remove("log_mode");
        assert_eq!(
            serde_json::from_value::<NativeSubmission>(value.clone())
                .unwrap()
                .log_mode,
            RequestLogMode::Info
        );
        value["log_mode"] = json!("trace");
        assert!(serde_json::from_value::<NativeSubmission>(value).is_err());
    }

    fn submission() -> NativeSubmission {
        serde_json::from_value(json!({
            "request":{"account_id":7,"environment_id":"synthetic","generation":1,"request_id":Uuid::new_v4().to_string(),
                "deadline_unix_ms":1,"method":"POST","target_url":"https://api.anthropic.com/v1/messages","headers":[],"preserve_header_casing":false},
            "log_mode":"debug","input":{"body":{"metadata":{"access_token":"echo-secret"}}},"bearer":"synthetic-bearer",
            "device_id":"a".repeat(64),"account_uuid":null,"organization_uuid":null,"email":"fixture@example.test","concurrency":2
        })).unwrap()
    }

    #[test]
    fn snapshot_preserves_duplicate_headers_and_masks_credentials_before_clipping() {
        let submission = submission();
        let body = json!({"model":"claude-sonnet-4-6","max_tokens":64,"messages":[{"role":"user","content":"synthetic-bearer echo-secret cookie-secret sk-ant-test"}],"metadata":{"password":"private-password"}}).to_string();
        let payload = json!({"headers":[["Authorization","Bearer synthetic-bearer"],["Cookie","cookie-secret"],["x-custom","first"],["x-custom","second"]],"body":body,"body_bytes":body.len(),"body_sha256":"a".repeat(64)});
        let value = snapshot(&submission, &payload).unwrap();
        let serialized = value.to_string();
        for secret in [
            "synthetic-bearer",
            "echo-secret",
            "cookie-secret",
            "private-password",
            "sk-ant-test",
        ] {
            assert!(!serialized.contains(secret));
        }
        assert_eq!(value["headers"][2], json!(["x-custom", "first"]));
        assert_eq!(value["headers"][3], json!(["x-custom", "second"]));
        let body: Value = serde_json::from_str(value["body"].as_str().unwrap()).unwrap();
        assert_eq!(body["max_tokens"], 64);
        assert_eq!(value["stage"], "cc_prepared");
        assert_eq!(value["body_truncated"], false);
        assert_eq!(value["header_policy"]["status"], "unavailable");
        let original = "{ \"z\": 1, \"a\": 2, \"password\": 1234, \"api_key\": \"x\" }";
        let ordered = snapshot(&submission, &json!({"headers":[],"body":original})).unwrap();
        assert_eq!(
            ordered["body"],
            "{ \"z\": 1, \"a\": 2, \"password\": \"[REDACTED]\", \"api_key\": \"[REDACTED]\" }"
        );
        let payload =
            json!({"headers":[],"body":json!({"content":"中".repeat(BODY_LIMIT)}).to_string()});
        let clipped = snapshot(&submission, &payload).unwrap();
        assert_eq!(clipped["body_truncated"], true);
        assert!(clipped["body"].as_str().unwrap().len() <= BODY_LIMIT);
    }

    /// 最终副本经脱敏保存，慢到的组装写入和缺证收口保持已有完整证据。@return 无。
    #[test]
    fn tls_final_is_redacted_bounded_and_monotonic() {
        let submission = submission();
        let directory = std::env::temp_dir().join(format!("native-wire-{}", Uuid::new_v4()));
        let body = r#"{ "password": "synthetic-hidden", "text": "ok", "cch": "final" }"#;
        let mut payload = json!({"headers":[["authorization","Bearer synthetic-native-token"]],"body":"{\"cch\":\"00000\"}",
            "_wire_final":{"source":"native_tls_uprobe","representation":"http_entity_from_tls_accepted_write","status":"complete",
            "complete":true,"flushed":null,"headers":[["Authorization","Bearer synthetic-native-token"],["Host","api.anthropic.com"]],
            "body":body,"body_truncated":false,"headers_truncated":false,"observed_body_bytes":body.len(),
            "body_sha256":format!("{:x}",Sha256::digest(body)),"reason":null}});
        save(&directory, &submission, &payload).unwrap();
        let path = directory.join(format!("{}.json", submission.request.request_id));
        let bytes = fs::read(&path).unwrap();
        let value: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(value["wire_final"]["headers"][0][1], "[REDACTED]");
        assert!(!String::from_utf8_lossy(&bytes).contains("synthetic-hidden"));
        assert!(!String::from_utf8_lossy(&bytes).contains("synthetic-native-token"));
        assert_eq!(value["wire_final"]["observed_body_bytes"], body.len());
        assert!(
            value["final_body_changes"]["items"]
                .as_array()
                .unwrap()
                .iter()
                .any(|item| item["path"] == "/cch")
        );
        payload.as_object_mut().unwrap().remove("_wire_final");
        save(&directory, &submission, &payload).unwrap();
        assert_eq!(fs::read(&path).unwrap(), bytes);
        payload["_wire_final"] = json!({"source":"native_tls_uprobe","representation":"http_entity_from_tls_accepted_write",
            "status":"unavailable","complete":false,"flushed":null,"headers":[],"body":"","body_truncated":false,
            "headers_truncated":false,"observed_body_bytes":null,"body_sha256":null,"reason":"CAPTURE_INTERRUPTED"});
        save(&directory, &submission, &payload).unwrap();
        assert_eq!(fs::read(&path).unwrap(), bytes);
        fs::remove_dir_all(directory).unwrap();
    }

    /// 缺口不生成全量哈希，截断秘密残片及共同正文预算得到保护。@return 无。
    #[test]
    fn tls_partial_and_shared_budget_preserve_unknown_ranges() {
        let submission = submission();
        let partial = "{\"password\":\"synthetic-partial";
        let mut payload = json!({"headers":[],"body":"{}","_wire_final":{
            "source":"native_tls_uprobe","representation":"http_entity_from_tls_accepted_write","status":"incomplete",
            "complete":false,"flushed":null,"reason":"HTTP_PARTIAL","headers":[],"body":partial,
            "body_truncated":true,"headers_truncated":false,"observed_body_bytes":null,"body_sha256":null}});
        let value = snapshot(&submission, &payload).unwrap();
        assert!(!value.to_string().contains("synthetic-partial"));
        assert!(value["wire_final"]["body_sha256"].is_null());
        payload["_wire_final"]["body_sha256"] = json!("a".repeat(64));
        assert!(snapshot(&submission, &payload).is_err());
        payload["_wire_final"]["body_sha256"] = Value::Null;
        payload["_wire_final"]["body"] = json!("x".repeat(BODY_LIMIT));
        payload["_wire_final"]["reason"] = Value::Null;
        payload["_wire_final"]["complete"] = json!(true);
        payload["_wire_final"]["status"] = json!("complete");
        payload["_wire_final"]["observed_body_bytes"] = json!(BODY_LIMIT);
        payload["_wire_final"]["body_sha256"] =
            json!(format!("{:x}", Sha256::digest("x".repeat(BODY_LIMIT))));
        let value = snapshot(&submission, &payload).unwrap();
        assert_eq!(value["body"], "");
        assert_eq!(value["body_truncated"], true);
        assert_eq!(
            value["wire_final"]["body"].as_str().unwrap().len(),
            BODY_LIMIT
        );
    }

    /// 缺口后的合法JSON及扩展头也丢弃，持久文件排除凭据残片。@return 无。
    #[test]
    fn tls_discontinuous_previews_are_withheld_before_persistence() {
        for reason in [
            "EVENT_SEQUENCE",
            "EVENT_LOSS",
            "EVENT_INVALID",
            "COUNTS_UNAVAILABLE",
            "HTTP_EXTRA_BYTES",
        ] {
            let submission = submission();
            let directory = std::env::temp_dir().join(format!("native-gap-{}", Uuid::new_v4()));
            let payload = json!({"headers":[],"body":"{}","_wire_final":{
                "source":"native_tls_uprobe","representation":"http_entity_from_tls_accepted_write",
                "status":"incomplete","complete":false,"flushed":null,"reason":reason,
                "headers":[["x-custom","synthetic-credential-prefix"]],
                "body":"{\"text\":\"synthetic-credential-prefix\"}","body_truncated":false,
                "headers_truncated":false,"observed_body_bytes":null,"body_sha256":null}});
            save(&directory, &submission, &payload).unwrap();
            let bytes = fs::read(directory.join(format!("{}.json", submission.request.request_id)))
                .unwrap();
            assert!(!String::from_utf8_lossy(&bytes).contains("synthetic-credential-prefix"));
            let value: Value = serde_json::from_slice(&bytes).unwrap();
            assert_eq!(value["wire_final"]["body"], "");
            assert_eq!(value["wire_final"]["headers"], json!([]));
            assert_eq!(value["wire_final"]["body_truncated"], true);
            assert_eq!(value["wire_final"]["headers_truncated"], true);
            assert_eq!(value["wire_final"]["reason"], reason);
            assert!(value["wire_final"]["body_sha256"].is_null());
            fs::remove_dir_all(directory).unwrap();
        }
    }

    /// 核对被过滤的入站凭据在正文和扩展头中重复出现时仍先脱敏。
    /// @return 私有文件、普通头顺序及转发输入均符合合同。
    #[tokio::test]
    async fn incoming_header_credentials_are_redacted_across_persisted_content() {
        let directory = std::env::temp_dir().join(format!("native-capture-{}", Uuid::new_v4()));
        let mut submission = submission();
        submission.input["headers"] = json!([
            ["aUtHoRiZaTiOn", "bEaReR synthetic-client-key"],
            ["Cookie", "synthetic-client-cookie"],
            ["X-API-Key", "synthetic-client-api-key"],
            ["x-custom", "ordinary-value"]
        ]);
        let original = "{ \"z\": 1, \"messages\": [{\"role\":\"user\",\"content\":\"synthetic-client-key synthetic-client-cookie synthetic-client-api-key ordinary-value\"}], \"max_tokens\":64 }";
        let payload = json!({"headers":[
            ["authorization","Bearer synthetic-bearer"],
            ["x-reference","synthetic-client-key synthetic-client-cookie synthetic-client-api-key"],
            ["x-custom","first"],["x-custom","second"]
        ],"body":original,"body_bytes":original.len(),"body_sha256":"a".repeat(64)});
        let input_before = submission.input.clone();
        let payload_before = payload.clone();
        assert_eq!(
            record(directory.to_str(), &submission, &payload, None).await,
            "saved"
        );
        let stored =
            fs::read_to_string(directory.join(format!("{}.json", submission.request.request_id)))
                .unwrap();
        for secret in [
            "synthetic-client-key",
            "synthetic-client-cookie",
            "synthetic-client-api-key",
            "synthetic-bearer",
        ] {
            assert!(!stored.contains(secret));
        }
        let value: Value = serde_json::from_str(&stored).unwrap();
        assert_eq!(value["headers"][1][1], "[REDACTED] [REDACTED] [REDACTED]");
        assert_eq!(value["headers"][2], json!(["x-custom", "first"]));
        assert_eq!(value["headers"][3], json!(["x-custom", "second"]));
        assert_eq!(
            value["body"],
            original
                .replace("synthetic-client-key", "[REDACTED]")
                .replace("synthetic-client-cookie", "[REDACTED]")
                .replace("synthetic-client-api-key", "[REDACTED]")
        );
        assert_eq!(value["original_body_bytes"], original.len());
        assert_eq!(submission.input, input_before);
        assert_eq!(payload, payload_before);
        fs::remove_dir_all(directory).unwrap();
    }

    /// 入口、实际头部决策与字段差异保持同次归属，已过滤秘密在所有阶段统一脱敏。
    /// @return 保存结果与原始观测摘要一致。
    #[test]
    fn stages_preserve_actual_policy_and_observed_changes_without_secret_echoes() {
        let mut submission = submission();
        let before = json!({"model":"claude-sonnet-4-6","settings":{"secret":"private-setting"},"env":{"PATH":"synthetic"},
            "messages":[{"role":"user","content":"synthetic-client-key synthetic-bearer"}],
            "tools":[{"name":"fixture","input_schema":{"properties":{"env":{"type":"string"}}}}],
            "metadata":{"user_id":"original-user"}});
        let raw = before.to_string();
        let headers = vec![
            ("Authorization".into(), "Bearer synthetic-client-key".into()),
            ("new-api-user".into(), "ordinary-value".into()),
        ];
        submission.input = json!({"body":before,"headers":headers});
        submission.ingress_capture = ingress(
            RequestLogMode::Debug,
            &headers,
            raw.as_bytes(),
            &before,
            &submission.bearer,
        );
        assert!(
            ingress(
                RequestLogMode::Info,
                &headers,
                raw.as_bytes(),
                &before,
                &submission.bearer
            )
            .is_none()
        );
        let mut after = before.clone();
        after.as_object_mut().unwrap().remove("settings");
        after.as_object_mut().unwrap().remove("env");
        after["metadata"]["user_id"] = json!("generated-user");
        let body = after.to_string();
        let decisions = json!([
            {"name":"Authorization","action":"drop","reason":"调用方凭据不作为上游凭据"},
            {"name":"new-api-user","action":"drop","reason":"调用方请求头未登记到协议白名单"},
            {"name":"new-api-user","action":"drop","reason":"调用方请求头未登记到协议白名单"}
        ]);
        let payload = json!({"headers":[["authorization","Bearer synthetic-bearer"]],"body":body,"body_bytes":body.len(),
            "body_sha256":format!("{:x}",Sha256::digest(body.as_bytes())),"_header_policy":header_policy(decisions.as_array().unwrap())});
        let value = snapshot(&submission, &payload).unwrap();
        for secret in [
            "synthetic-client-key",
            "synthetic-bearer",
            "private-setting",
        ] {
            assert!(!value.to_string().contains(secret));
        }
        assert_eq!(
            value["ingress"]["original_body_sha256"],
            format!("{:x}", Sha256::digest(raw.as_bytes()))
        );
        assert_eq!(value["ingress"]["original_body_bytes"], raw.len());
        assert_eq!(value["header_policy"]["decisions"], decisions);
        let changes = value["body_changes"]["items"].as_array().unwrap();
        for path in ["/settings", "/env"] {
            assert!(
                changes
                    .iter()
                    .any(|item| item["path"] == path && item["action"] == "removed")
            );
        }
        assert!(
            changes
                .iter()
                .any(|item| item["path"] == "/metadata/user_id")
        );
        assert!(
            !changes
                .iter()
                .any(|item| item["path"].as_str().unwrap().starts_with("/tools"))
        );
        assert_eq!(value["stages"][0]["status"], "complete");
        assert_eq!(value["stages"][3]["status"], "unavailable");
        let mut legacy_request = submission.clone();
        legacy_request.ingress_capture = None;
        let legacy = snapshot(&legacy_request, &payload).unwrap();
        assert_eq!(legacy["body_changes"]["status"], "unavailable");
    }

    /// 预算耗尽和损坏入口明确暴露，额外私有字段不落盘。
    /// @return 截断、差异数量和入口投影符合共享上限。
    #[test]
    fn stage_budgets_and_invalid_private_previews_are_visible() {
        let mut request = submission();
        let raw = json!({"content":"中".repeat(400_000)}).to_string();
        request.ingress_capture = ingress(
            RequestLogMode::Debug,
            &[],
            raw.as_bytes(),
            &serde_json::from_str::<Value>(&raw).unwrap(),
            &request.bearer,
        );
        request.ingress_capture.as_mut().unwrap()["unexpected_secret"] =
            json!("never-persist-this-field");
        let body = json!({"content":"中".repeat(BODY_LIMIT)}).to_string();
        let payload = json!({"headers":[],"body":body});
        let value = snapshot(&request, &payload).unwrap();
        assert_eq!(value["body_truncated"], true);
        assert_eq!(value["ingress"]["body_truncated"], true);
        assert!(
            value["body"].as_str().unwrap().len()
                + value["ingress"]["body"].as_str().unwrap().len()
                <= BODY_LIMIT
        );
        assert_eq!(value["body_changes"]["status"], "unavailable");
        assert!(!value.to_string().contains("never-persist-this-field"));
        let many = (0..1100)
            .map(|index| json!({"name":format!("x-{index}"),"action":"drop","reason":"未登记"}))
            .collect::<Vec<_>>();
        let bounded = header_policy(&many);
        assert_eq!(bounded["status"], "truncated");
        assert_eq!(bounded["observed_count"], 1100);
        assert_eq!(bounded["stored_count"], 1024);
        let before = json!({});
        let after: Value = (0..200)
            .map(|index| (format!("field-{index}"), json!(index)))
            .collect();
        let changes = body_changes(&before, &after);
        assert_eq!(changes["status"], "truncated");
        assert_eq!(changes["items"].as_array().unwrap().len(), 128);
        let captured = request.ingress_capture.as_ref().unwrap()["captured_at_ms"].clone();
        request.ingress_capture.as_mut().unwrap()["captured_at_ms"] = json!(0);
        assert!(snapshot(&request, &payload).is_err());
        request.ingress_capture.as_mut().unwrap()["captured_at_ms"] = captured;
        request.ingress_capture.as_mut().unwrap()["original_body_sha256"] = json!("invalid");
        assert!(snapshot(&request, &payload).is_err());
    }

    #[tokio::test]
    async fn retention_is_bounded_and_storage_failure_is_visible() {
        let directory = std::env::temp_dir().join(format!("native-capture-{}", Uuid::new_v4()));
        let mut submission = submission();
        let payload = json!({"headers":[],"body":"{}","body_bytes":2,"body_sha256":"a".repeat(64)});
        assert_eq!(record(None, &submission, &payload, None).await, "disabled");
        for _ in 0..51 {
            submission.request.request_id = Uuid::new_v4().to_string();
            save(&directory, &submission, &payload).unwrap();
        }
        assert_eq!(fs::read_dir(&directory).unwrap().count(), 51);
        let metadata =
            fs::metadata(directory.join(format!("{}.json", submission.request.request_id)))
                .unwrap();
        #[cfg(unix)]
        assert_eq!(metadata.permissions().mode() & 0o777, 0o600);
        // 稀疏文件覆盖总量上限，避免测试实际写入大正文。
        for _ in 0..2 {
            let path = directory.join(format!("{}.json", Uuid::new_v4()));
            fs::File::create(path)
                .unwrap()
                .set_len(STORAGE_LIMIT / 2 + 1)
                .unwrap();
        }
        submission.request.request_id = Uuid::new_v4().to_string();
        save(&directory, &submission, &payload).unwrap();
        let total: u64 = fs::read_dir(&directory)
            .unwrap()
            .map(|entry| entry.unwrap().metadata().unwrap().len())
            .sum();
        assert!(total <= STORAGE_LIMIT);
        let invalid = directory.join("ordinary-file");
        fs::write(&invalid, b"blocked").unwrap();
        assert_eq!(
            record(invalid.to_str(), &submission, &payload, None).await,
            "failed"
        );
        fs::remove_dir_all(directory).unwrap();
    }

    /// 正常请求容量轮转只回收正常快照，拒绝入站优先保留且总量仍有界。
    /// @return 无；正常流量挤掉拒绝证据或超出总量时失败。
    #[test]
    fn normal_snapshots_cannot_evict_rejected_ingress() {
        let directory = std::env::temp_dir().join(format!("native-capture-{}", Uuid::new_v4()));
        let mut submission = submission();
        let rejected = json!({"type":"error","error":"private-error"});
        save(&directory, &submission, &rejected).unwrap();
        let protected = directory.join(format!("{}.rejected.json", submission.request.request_id));
        let payload = json!({"headers":[],"body":"{}"});
        for _ in 0..2 {
            let path = directory.join(format!("{}.json", Uuid::new_v4()));
            fs::File::create(path)
                .unwrap()
                .set_len(STORAGE_LIMIT / 2 + 1)
                .unwrap();
        }
        submission.request.request_id = Uuid::new_v4().to_string();
        save(&directory, &submission, &payload).unwrap();
        assert!(protected.exists());
        // 拒绝证据占满预算时放弃正常副本，不影响业务也不删除失败证据。
        fs::OpenOptions::new()
            .write(true)
            .open(&protected)
            .unwrap()
            .set_len(STORAGE_LIMIT)
            .unwrap();
        submission.request.request_id = Uuid::new_v4().to_string();
        assert!(save(&directory, &submission, &payload).is_err());
        assert!(protected.exists());
        save(&directory, &submission, &rejected).unwrap();
        assert!(!protected.exists());
        assert!(
            directory
                .join(format!("{}.rejected.json", submission.request.request_id))
                .exists()
        );
        let total: u64 = fs::read_dir(&directory)
            .unwrap()
            .map(|entry| entry.unwrap().metadata().unwrap().len())
            .sum();
        assert!(total <= STORAGE_LIMIT);
        fs::remove_dir_all(directory).unwrap();
    }
}
