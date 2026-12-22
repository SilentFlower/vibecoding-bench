//! Thinking 剥离、屏蔽工具过滤、系统角色校验与请求体统计指标。

use super::*;

pub(super) fn headers_without_content_length(
    headers: &std::collections::HashMap<String, String>,
) -> std::collections::HashMap<String, String> {
    headers
        .iter()
        .filter(|(k, _)| !k.eq_ignore_ascii_case("content-length"))
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect()
}

pub(super) fn is_signature_related_error_body(body: &[u8]) -> bool {
    let mut text = String::new();
    if let Some(message) = extract_upstream_error_message(body) {
        text.push_str(&message);
        text.push('\n');
    }
    text.push_str(&String::from_utf8_lossy(body));

    let lower = text.to_ascii_lowercase();
    if lower.contains("thought_signature") || lower.contains("signature") {
        return true;
    }
    lower.contains("expected")
        && (lower.contains("thinking") || lower.contains("redacted_thinking"))
}

pub(super) fn extract_upstream_error_message(body: &[u8]) -> Option<String> {
    let parsed = serde_json::from_slice::<serde_json::Value>(body).ok()?;
    parsed
        .get("error")
        .and_then(|e| e.get("message"))
        .and_then(|m| m.as_str())
        .filter(|m| !m.trim().is_empty())
        .map(ToString::to_string)
        .or_else(|| {
            parsed
                .get("message")
                .and_then(|m| m.as_str())
                .filter(|m| !m.trim().is_empty())
                .map(ToString::to_string)
        })
}

pub(super) fn strip_thinking_from_messages_request(body: &[u8]) -> Option<Vec<u8>> {
    let mut parsed = serde_json::from_slice::<serde_json::Value>(body).ok()?;
    let mut changed = false;

    if let Some(obj) = parsed.as_object_mut() {
        if obj.remove("thinking").is_some() {
            changed = true;
            if remove_thinking_dependent_context_strategies(obj) {
                changed = true;
            }
        }
    }

    if let Some(messages) = parsed.get_mut("messages").and_then(|m| m.as_array_mut()) {
        for message in messages.iter_mut() {
            if sanitize_message_content(message) {
                changed = true;
            }
        }
    }

    if !changed {
        return None;
    }

    serde_json::to_vec(&parsed).ok()
}

pub(super) fn remove_thinking_dependent_context_strategies(
    obj: &mut serde_json::Map<String, serde_json::Value>,
) -> bool {
    let Some(context_management) = obj
        .get_mut("context_management")
        .and_then(|v| v.as_object_mut())
    else {
        return false;
    };
    let Some(edits) = context_management
        .get_mut("edits")
        .and_then(|v| v.as_array_mut())
    else {
        return false;
    };

    let original_len = edits.len();
    edits.retain(|edit| edit.get("type").and_then(|v| v.as_str()) != Some(CLEAR_THINKING));
    if edits.len() == original_len {
        return false;
    }

    if edits.is_empty() {
        context_management.remove("edits");
    }
    true
}

pub(super) fn sanitize_message_content(message: &mut serde_json::Value) -> bool {
    let content = match message.get_mut("content") {
        Some(content) => content,
        None => return false,
    };
    let blocks = match content.as_array_mut() {
        Some(blocks) => blocks,
        None => return false,
    };

    let original = std::mem::take(blocks);
    let mut sanitized = Vec::with_capacity(original.len());
    let mut changed = false;

    for block in original {
        match sanitize_content_block(block) {
            BlockSanitizeResult::Keep(block) => sanitized.push(block),
            BlockSanitizeResult::Replace(block) => {
                sanitized.push(block);
                changed = true;
            }
            BlockSanitizeResult::Remove => {
                changed = true;
            }
        }
    }

    if changed && sanitized.is_empty() {
        sanitized.push(serde_json::json!({
            "type": "text",
            "text": EMPTY_MESSAGE
        }));
    }

    *blocks = sanitized;
    changed
}

pub(super) enum BlockSanitizeResult {
    Keep(serde_json::Value),
    Replace(serde_json::Value),
    Remove,
}

pub(super) fn sanitize_content_block(block: serde_json::Value) -> BlockSanitizeResult {
    let obj = match block {
        serde_json::Value::Object(obj) => obj,
        other => return BlockSanitizeResult::Keep(other),
    };
    let block_type = obj.get("type").and_then(|t| t.as_str()).unwrap_or("");
    match thinking_rewrite(block_type, obj.get("thinking").and_then(|v| v.as_str())) {
        ThinkingRewrite::Text(text) => BlockSanitizeResult::Replace(text_block(text.to_owned())),
        ThinkingRewrite::Drop => BlockSanitizeResult::Remove,
        ThinkingRewrite::Keep => BlockSanitizeResult::Keep(serde_json::Value::Object(obj)),
    }
}

pub(super) fn text_block(text: String) -> serde_json::Value {
    serde_json::json!({
        "type": "text",
        "text": text
    })
}

pub(super) fn has_system_role_message(body: &serde_json::Value) -> bool {
    body.get("messages")
        .and_then(|m| m.as_array())
        .map(|messages| {
            messages
                .iter()
                .any(|message| message.get("role").and_then(|role| role.as_str()) == Some("system"))
        })
        .unwrap_or(false)
}

/// 按工具名精确移除禁用的客户端工具声明。
/// 只在入口处理一次：CC V1 原样转发、CC V2 交给原生 CLI、AGY 转成函数声明，都从这份正文派生。
/// @param body Messages 或 count_tokens 正文。@param blocked 禁用的工具名。
/// @return 是否实际移除。强制工具选择无法满足时返回拒绝文案。
pub(super) fn remove_blocked_client_tools(body: &mut JsonValue, blocked: &[String]) -> Result<bool, String> {
    if blocked.is_empty() {
        return Ok(false);
    }
    let is_blocked = |name: &str| blocked.iter().any(|item| item == name);
    if body["tool_choice"]["type"] == "tool"
        && let Some(name) = body["tool_choice"]["name"]
            .as_str()
            .filter(|name| is_blocked(name))
    {
        return Err(format!("工具 {name} 已被管理员禁用"));
    }
    let Some(tools) = body.get_mut("tools").and_then(JsonValue::as_array_mut) else {
        return Ok(false);
    };
    let before = tools.len();
    let blocked_tool = |tool: &JsonValue| tool["name"].as_str().is_some_and(is_blocked);
    let cache_control = tools
        .iter()
        .rev()
        .filter(|tool| blocked_tool(tool))
        .find_map(|tool| tool.get("cache_control"))
        .cloned();
    tools.retain(|tool| !blocked_tool(tool));
    if let Some(marker) = cache_control
        && let Some(last) = tools.last_mut().and_then(JsonValue::as_object_mut)
    {
        // 原断点随声明删除时，将缓存边界保留在工具列表末尾。
        last.entry("cache_control").or_insert(marker);
    }
    let removed = tools.len() != before;
    if removed && tools.is_empty() {
        match body["tool_choice"]["type"].as_str() {
            Some("any") => return Err("已声明的工具均被管理员禁用".into()),
            Some("auto") => {
                body.as_object_mut().unwrap().remove("tool_choice");
            }
            _ => {}
        }
    }
    Ok(removed)
}

pub(super) fn is_system_role_model_allowed(model: &str, allowed_models: &[String]) -> bool {
    allowed_models.iter().any(|allowed| allowed == model)
}

pub(super) fn system_role_model_error_body(model: &str, allowed_models: &[String]) -> serde_json::Value {
    let message = "messages[].role=system is not allowed for this model";
    serde_json::json!({
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "message": message,
            "code": "system_role_model_not_allowed",
        },
        "model": model,
        "allowed_system_role_models": allowed_models,
    })
}

pub(super) fn system_role_model_error_response(model: &str, allowed_models: &[String]) -> Response {
    (
        StatusCode::BAD_REQUEST,
        axum::Json(system_role_model_error_body(model, allowed_models)),
    )
        .into_response()
}

pub(super) fn final_beta_header(headers: &std::collections::HashMap<String, String>) -> String {
    headers
        .iter()
        .find(|(key, _)| key.eq_ignore_ascii_case("anthropic-beta"))
        .map(|(_, value)| value.clone())
        .unwrap_or_default()
}

pub(super) fn extract_message_session_id(body: &serde_json::Value) -> Option<String> {
    let user_id = body
        .get("metadata")
        .and_then(|m| m.get("user_id"))
        .and_then(|u| u.as_str())?;
    let parsed = serde_json::from_str::<serde_json::Value>(user_id).ok()?;
    parsed
        .get("session_id")
        .and_then(|s| s.as_str())
        .map(|s| s.to_string())
}

pub(super) fn count_messages(body: &serde_json::Value) -> usize {
    body.get("messages")
        .and_then(|messages| messages.as_array())
        .map(|messages| messages.len())
        .unwrap_or(0)
}

pub(super) fn count_message_content_blocks(body: &serde_json::Value) -> usize {
    body.get("messages")
        .and_then(|messages| messages.as_array())
        .map(|messages| {
            messages
                .iter()
                .map(|message| match message.get("content") {
                    Some(serde_json::Value::Array(content)) => content.len(),
                    Some(serde_json::Value::String(_)) => 1,
                    _ => 0,
                })
                .sum()
        })
        .unwrap_or(0)
}

pub(super) fn count_cache_breakpoints_in_array_field(body: &serde_json::Value, field: &str) -> usize {
    body.get(field)
        .and_then(|items| items.as_array())
        .map(|items| {
            items
                .iter()
                .filter(|item| item.get("cache_control").is_some())
                .count()
        })
        .unwrap_or(0)
}

pub(super) fn count_message_cache_breakpoints(body: &serde_json::Value) -> usize {
    body.get("messages")
        .and_then(|messages| messages.as_array())
        .map(|messages| {
            messages
                .iter()
                .filter_map(|message| {
                    message
                        .get("content")
                        .and_then(|content| content.as_array())
                })
                .flat_map(|content| content.iter())
                .filter(|block| block.get("cache_control").is_some())
                .count()
        })
        .unwrap_or(0)
}

pub(super) fn stable_body_hash_for_log(body: &serde_json::Value) -> String {
    match serde_json::to_vec(body) {
        Ok(bytes) => short_hash_for_log(&bytes),
        Err(_) => "serialize_error".into(),
    }
}

pub(super) fn short_hash_for_log(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    hex::encode(&digest[..6])
}

pub(super) fn count_system_prompt_blocks(body: &serde_json::Value) -> usize {
    match body.get("system") {
        Some(serde_json::Value::Array(items)) => items
            .iter()
            .filter(|item| item.get("type").and_then(|t| t.as_str()) == Some("text"))
            .count(),
        Some(serde_json::Value::String(s)) if !s.is_empty() => 1,
        _ => 0,
    }
}

pub(super) fn system_prompt_text_length(body: &serde_json::Value) -> usize {
    match body.get("system") {
        Some(serde_json::Value::Array(items)) => items
            .iter()
            .filter_map(|item| item.get("text").and_then(|text| text.as_str()))
            .map(str::len)
            .sum(),
        Some(serde_json::Value::String(text)) => text.len(),
        _ => 0,
    }
}

pub(super) fn count_attachment_blocks(body: &serde_json::Value) -> usize {
    let mut count = 0;
    if let Some(messages) = body.get("messages").and_then(|m| m.as_array()) {
        for message in messages {
            count +=
                count_attachment_value(message.get("content").unwrap_or(&serde_json::Value::Null));
        }
    }
    count
}

pub(super) fn count_attachment_value(value: &serde_json::Value) -> usize {
    match value {
        serde_json::Value::Array(items) => items.iter().map(count_attachment_value).sum(),
        serde_json::Value::Object(map) => {
            let kind = map.get("type").and_then(|t| t.as_str()).unwrap_or("");
            let self_count = matches!(
                kind,
                "image" | "image_url" | "document" | "file" | "input_image" | "input_file"
            ) as usize;
            self_count
                + map
                    .get("content")
                    .map(count_attachment_value)
                    .unwrap_or_default()
        }
        _ => 0,
    }
}

pub(super) fn count_blocks_by_types(body: &serde_json::Value, types: &[&str]) -> usize {
    let mut count = 0;
    if let Some(messages) = body.get("messages").and_then(|m| m.as_array()) {
        for message in messages {
            count += count_blocks_by_types_value(
                message.get("content").unwrap_or(&serde_json::Value::Null),
                types,
            );
        }
    }
    count
}

pub(super) fn count_blocks_by_types_value(value: &serde_json::Value, types: &[&str]) -> usize {
    match value {
        serde_json::Value::Array(items) => items
            .iter()
            .map(|item| count_blocks_by_types_value(item, types))
            .sum(),
        serde_json::Value::Object(map) => {
            let kind = map.get("type").and_then(|t| t.as_str()).unwrap_or("");
            let self_count = types.contains(&kind) as usize;
            self_count
                + map
                    .get("content")
                    .map(|content| count_blocks_by_types_value(content, types))
                    .unwrap_or_default()
        }
        _ => 0,
    }
}

pub(super) fn estimate_payload_bytes_by_types(body: &serde_json::Value, types: &[&str]) -> usize {
    let mut bytes = 0;
    if let Some(messages) = body.get("messages").and_then(|m| m.as_array()) {
        for message in messages {
            bytes += estimate_payload_bytes_by_types_value(
                message.get("content").unwrap_or(&serde_json::Value::Null),
                types,
            );
        }
    }
    bytes
}

pub(super) fn estimate_payload_bytes_by_types_value(value: &serde_json::Value, types: &[&str]) -> usize {
    match value {
        serde_json::Value::Array(items) => items
            .iter()
            .map(|item| estimate_payload_bytes_by_types_value(item, types))
            .sum(),
        serde_json::Value::Object(map) => {
            let kind = map.get("type").and_then(|t| t.as_str()).unwrap_or("");
            let own_bytes = if types.contains(&kind) {
                estimate_payload_bytes(map)
            } else {
                0
            };
            own_bytes
                + map
                    .get("content")
                    .map(|content| estimate_payload_bytes_by_types_value(content, types))
                    .unwrap_or_default()
        }
        _ => 0,
    }
}

pub(super) fn estimate_payload_bytes(map: &serde_json::Map<String, serde_json::Value>) -> usize {
    estimate_payload_bytes_from_value(map.get("source"))
        .or_else(|| estimate_payload_bytes_from_value(map.get("data")))
        .or_else(|| estimate_payload_bytes_from_value(map.get("url")))
        .or_else(|| estimate_payload_bytes_from_value(map.get("file_id")))
        .unwrap_or(0)
}

pub(super) fn estimate_payload_bytes_from_value(value: Option<&serde_json::Value>) -> Option<usize> {
    match value {
        Some(serde_json::Value::String(text)) => Some(estimated_encoded_payload_len(text)),
        Some(serde_json::Value::Object(map)) => {
            if let Some(data) = map.get("data").and_then(|data| data.as_str()) {
                return Some(estimated_encoded_payload_len(data));
            }
            if let Some(url) = map.get("url").and_then(|url| url.as_str()) {
                return Some(url.len());
            }
            None
        }
        _ => None,
    }
}

pub(super) fn estimated_encoded_payload_len(text: &str) -> usize {
    let len = text.len();
    if text.len() >= 8
        && text
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '/' | '='))
    {
        len.saturating_mul(3) / 4
    } else {
        len
    }
}

pub(super) fn first_tool_name(body: &serde_json::Value) -> Option<String> {
    body.get("tools")
        .and_then(|tools| tools.as_array())
        .and_then(|tools| tools.first())
        .and_then(|tool| tool.get("name"))
        .and_then(|name| name.as_str())
        .map(|name| name.to_string())
}

pub(super) fn input_text_char_length(body: &serde_json::Value) -> usize {
    body.get("messages")
        .and_then(|messages| messages.as_array())
        .map(|messages| {
            messages
                .iter()
                .filter_map(|message| message.get("content"))
                .map(text_char_length_value)
                .sum()
        })
        .unwrap_or(0)
}

pub(super) fn text_char_length_value(value: &serde_json::Value) -> usize {
    match value {
        serde_json::Value::String(text) => text.len(),
        serde_json::Value::Array(items) => items.iter().map(text_char_length_value).sum(),
        serde_json::Value::Object(map) => {
            map.get("text")
                .and_then(|text| text.as_str())
                .map(str::len)
                .unwrap_or(0)
                + map.get("content").map(text_char_length_value).unwrap_or(0)
        }
        _ => 0,
    }
}
