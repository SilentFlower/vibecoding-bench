use axum::http::HeaderMap;
use serde_json::{Number, Value};
use sha2::{Digest, Sha256};

use crate::service::gemini::is_gemini_bypass_signature;
use crate::service::rewriter::extract_session_id_from_body;

pub(super) const SESSION_HEADER: &str = "x-session-id";
// 兼容未发送 x-session-id 的常见对话客户端显式会话头（按优先级排列）。
const CONVERSATION_HEADERS: [&str; 3] = [
    SESSION_HEADER,
    "x-conversation-id",
    "x-astrbot-conversation-id",
];
const CLAUDE_EXPLICIT_DOMAIN: &[u8] = b"cc2api:v3:session\0";
const GEMINI_EXPLICIT_DOMAIN: &[u8] = b"cc2api:v3:agy:session\0";
const CLAUDE_CONTENT_DOMAIN: &[u8] = b"cc2api:v3:claude:content:1\0";
const GEMINI_CONTENT_DOMAIN: &[u8] = b"cc2api:v3:agy:content:1\0";
const GEMINI_HISTORY_SESSION_DOMAIN: &[u8] = b"cc2api:v3:agy:history_session:1\0";

/// 入站会话的显示值及平台和令牌隔离的调度键。
pub(super) struct RequestSession {
    original: Option<String>,
    key: Option<String>,
    shadow_key: Option<String>,
    derived_history_key: Option<String>,
    from_content: bool,
    pub(super) source_header: Option<&'static str>,
}

impl RequestSession {
    /// 解析 Claude 正文和会话头，保留已存在的显式绑定。
    /// @param token_id 启用 V3 调度时的入口令牌 ID。@param headers 原始头。@param body 已解码正文。
    /// @return 在账号选择、改写和重试间共用的会话。
    pub(super) fn claude(token_id: Option<i64>, headers: &HeaderMap, body: &Value) -> Self {
        let from_header = |name| header_id(headers, name).map(|id| (id, Some(name)));
        let explicit = extract_session_id_from_body(body)
            .map(|id| (id, None))
            .or_else(|| from_header("x-claude-code-session-id"))
            .or_else(|| token_id.and_then(|_| from_header(SESSION_HEADER)));
        if let Some((id, source_header)) = explicit {
            let key = token_id.map(|token_id| claude_explicit_key(token_id, &id));
            return Self {
                source_header,
                ..Self::explicit(id, key)
            };
        }

        Self::from_content(token_id.and_then(|token_id| {
            let first = first_user_content(body.get("messages")?, "content", false)?;
            let model = body.get("model")?.as_str()?.trim();
            content_key(
                CLAUDE_CONTENT_DOMAIN,
                token_id,
                model,
                [body.get("tools"), body.get("system"), Some(first)],
                true,
            )
        }))
    }

    /// 在 Messages 入口读取反重力会话。@param token_id 入口令牌。@param headers 原始头。
    /// @param body Messages 正文。@return 供反重力调度和原始会话展示的上下文。
    pub(super) fn agy_messages(token_id: i64, headers: &HeaderMap, body: &Value) -> Self {
        // 兼容仅携带对话头的客户端，避免退化为内容派生会话导致下游丢弃显式会话。
        let explicit = extract_session_id_from_body(body)
            .filter(|id| valid_id(id))
            .map(|id| (id, None))
            .or_else(|| {
                header_id(headers, "x-claude-code-session-id")
                    .map(|id| (id, Some("x-claude-code-session-id")))
            })
            .or_else(|| conversation_header_id(headers));
        if let Some((id, source_header)) = explicit {
            let key = explicit_key(GEMINI_EXPLICIT_DOMAIN, token_id, &id);
            return Self {
                source_header,
                ..Self::explicit(id, Some(agy_agent_key(key, headers)))
            };
        }
        let key = (|| {
            let first = first_user_content(body.get("messages")?, "content", false)?;
            content_key(
                GEMINI_CONTENT_DOMAIN,
                token_id,
                body.get("model")?.as_str()?.trim(),
                [body.get("tools"), body.get("system"), Some(first)],
                true,
            )
        })();
        Self::from_content(key.map(|key| agy_agent_key(key, headers)))
    }

    /// 按既有会话及历史摘要派生 AGY 执行键。@param summary 压缩后首条摘要。
    /// @return 保留公开会话 ID 的独立执行上下文。
    pub(super) fn agy_compacted(mut self, summary: &str) -> Self {
        if let Some(key) = self.key.as_mut() {
            let mut hash = Sha256::new();
            hash.update(b"cc2api:v3:agy:compacted\0");
            hash.update(key.as_bytes());
            hash.update(summary.as_bytes());
            *key = hex::encode(hash.finalize());
        }
        self
    }

    /// 为同一会话的 Claude Code 额度探测派生执行键。@param model 公开请求模型。
    /// @return 保留公开会话 ID、按会话和模型隔离的执行上下文。
    pub(super) fn agy_quota_probe(mut self, model: &str) -> Self {
        if let Some(key) = self.key.as_mut() {
            let mut hash = Sha256::new();
            hash.update(b"cc2api:v3:agy:unmarked\0");
            hash.update(key.as_bytes());
            hash.update(model.trim().as_bytes());
            *key = hex::encode(hash.finalize());
        }
        self
    }

    /// 去掉独立辅助轮的会话绑定。@return 保留诊断 ID 的临时执行上下文。
    pub(super) fn without_binding(mut self) -> Self {
        self.key = None;
        self.shadow_key = None;
        self.derived_history_key = None;
        self
    }

    /// 去掉独立辅助轮的会话绑定，但保留原显式会话的只读影子查找键（仅用于 AGY V2 Shadow Fork 与软亲和选号）。
    /// @return 无写绑定、保留诊断 ID 与只读影子键的执行上下文。
    pub(super) fn without_binding_with_shadow(mut self) -> Self {
        let key = self.key.take();
        self.shadow_key = self.original.as_ref().and(key);
        self.derived_history_key = None;
        self
    }

    /// 解析 Gemini 入口头与稳定首轮内容。
    /// @param token_id 入口令牌 ID。@param headers 原始头。@param model URL 请求模型。@param body 入站正文。
    /// @return 在账号选择、改写和重试间共用的会话。
    pub(super) fn gemini(token_id: i64, headers: &HeaderMap, model: &str, body: &Value) -> Self {
        // 兼容仅携带对话头的客户端，避免退化为内容派生会话导致下游丢弃显式会话。
        if let Some((id, source_header)) = conversation_header_id(headers) {
            let key = explicit_key(GEMINI_EXPLICIT_DOMAIN, token_id, &id);
            return Self {
                source_header,
                ..Self::explicit(id, Some(agy_agent_key(key, headers)))
            };
        }

        let content = body
            .get("contents")
            .and_then(|contents| first_user_content(contents, "parts", true))
            .and_then(|first| {
                content_key(
                    GEMINI_CONTENT_DOMAIN,
                    token_id,
                    model,
                    [
                        body.get("tools"),
                        body.pointer("/systemInstruction/parts"),
                        Some(first),
                    ],
                    false,
                )
            })
            .map(|key| agy_agent_key(key, headers));
        // 匿名首轮（不含首轮模型回复）绝不派生可写会话，防止同令牌不同用户共用首轮检查点导致串上下文；
        // 第 2 轮起把首轮模型回复纳入派生哈希，保证跨用户零碰撞且第 2～N 轮恒定命中同一工作区。
        let derived_history_key = gemini_history_session_key(token_id, model, body)
            .map(|key| agy_agent_key(key, headers));
        Self {
            derived_history_key,
            ..Self::from_content(content)
        }
    }

    fn explicit(id: String, key: Option<String>) -> Self {
        Self {
            original: Some(id).filter(|id| valid_id(id)),
            key,
            shadow_key: None,
            derived_history_key: None,
            from_content: false,
            source_header: None,
        }
    }

    fn from_content(key: Option<String>) -> Self {
        Self {
            original: None,
            key,
            shadow_key: None,
            derived_history_key: None,
            from_content: true,
            source_header: None,
        }
    }

    /// 返回符合诊断约定的客户端原始值。@return 有效原值或空。
    pub(super) fn original(&self) -> Option<&str> {
        self.original.as_deref()
    }

    /// 返回用于实际选号的键。@return 匿名键或空。
    pub(super) fn key(&self) -> Option<&str> {
        self.key.as_deref()
    }

    /// 返回 AGY V2 会话绑定、检查点与工具作用域使用的有效会话键。
    /// 显式会话头优先；无显式头时仅对带首轮模型回复的多轮 Gemini 请求返回派生历史会话，
    /// 匿名首轮返回 `None` 以彻底隔离跨用户共享检查点。
    /// @return 有效会话作用域键或空。
    pub(super) fn agy_effective_session(&self) -> Option<&str> {
        self.original()
            .and(self.key())
            .or(self.derived_history_key.as_deref())
    }

    /// 返回只读影子克隆查找键（仅用于不持主会话锁的辅助轮）。@return 匿名键或空。
    pub(super) fn shadow_key(&self) -> Option<&str> {
        self.shadow_key.as_deref()
    }

    /// 返回反重力绑定在压缩和子代理派生前的公开作用域。
    /// @param token_id 入口令牌 ID。@return 有显式绑定时的基础键。
    pub(super) fn agy_base_scope(&self, token_id: i64) -> Option<String> {
        self.key()?;
        self.original()
            .map(|id| explicit_key(GEMINI_EXPLICIT_DOMAIN, token_id, id))
    }

    /// 返回可用于缺省展示的内容派生键。@return 内容派生值或空。
    pub(super) fn derived(&self) -> Option<&str> {
        self.key().filter(|_| self.from_content)
    }
}

/// 使用原 V3 键域计算 Claude 显式绑定。
/// @param token_id 入口令牌 ID。@param id 改写前的会话 ID。
/// @return 与既有数据库绑定一致的键。
pub(super) fn claude_explicit_key(token_id: i64, id: &str) -> String {
    explicit_key(CLAUDE_EXPLICIT_DOMAIN, token_id, id)
}

fn explicit_key(domain: &[u8], token_id: i64, id: &str) -> String {
    let mut hash = Sha256::new();
    hash.update(domain);
    hash.update(token_id.to_be_bytes());
    hash.update(id.as_bytes());
    hex::encode(hash.finalize())
}

fn agy_agent_key(key: String, headers: &HeaderMap) -> String {
    let Some(agent) = header_id(headers, "x-claude-code-agent-id") else {
        return key;
    };
    // 子代理使用自己的工具和提示检查点，显式会话的公开 ID 仍用于展示。
    let mut hash = Sha256::new();
    hash.update(b"cc2api:v3:agy:agent\0");
    hash.update(key.as_bytes());
    hash.update(agent.as_bytes());
    hex::encode(hash.finalize())
}

/// 核对原始入口会话格式。@param id 会话原值。@return 合法时为 true。
pub(super) fn valid_id(id: &str) -> bool {
    id.len() <= 256 && !id.trim().is_empty() && !id.chars().any(char::is_control)
}

fn header_id(headers: &HeaderMap, name: &str) -> Option<String> {
    let mut values = headers.get_all(name).iter();
    let id = values.next()?.to_str().ok()?;
    (values.next().is_none() && valid_id(id)).then(|| id.to_owned())
}

/// 按优先级查找 AGY 兼容的客户端显式对话头，继续沿用单值与合法性校验。
/// @param headers 入站原始请求头。
/// @return 首个合法的显式对话 ID 与固定来源头名称，缺失时返回空。
fn conversation_header_id(headers: &HeaderMap) -> Option<(String, Option<&'static str>)> {
    CONVERSATION_HEADERS
        .into_iter()
        .find_map(|name| header_id(headers, name).map(|id| (id, Some(name))))
}

fn first_user_content<'a>(
    messages: &'a Value,
    field: &str,
    default_user: bool,
) -> Option<&'a Value> {
    messages.as_array()?.iter().find_map(|message| {
        let user = match message.get("role") {
            Some(role) => role.as_str() == Some("user"),
            None => default_user,
        };
        let content = user.then(|| message.get(field)).flatten()?;
        let meaningful = match content {
            Value::String(text) => !text.trim().is_empty(),
            Value::Array(blocks) => blocks.iter().any(meaningful_user_block),
            _ => false,
        };
        meaningful.then_some(content)
    })
}

fn meaningful_user_block(block: &Value) -> bool {
    if let Some(text) = block.get("text") {
        return text.as_str().is_some_and(|text| !text.trim().is_empty());
    }
    block.as_object().is_some_and(|fields| {
        !fields.is_empty()
            && !fields.contains_key("functionResponse")
            && block.get("type").and_then(Value::as_str) != Some("tool_result")
    })
}

fn gemini_history_session_key(token_id: i64, model: &str, body: &Value) -> Option<String> {
    if model.is_empty() {
        return None;
    }
    let contents = body.get("contents")?.as_array()?;
    if contents.len() < 2 {
        return None;
    }
    let first_user = first_user_content(body.get("contents")?, "parts", true)?;
    let first_model = &contents[1];
    if first_model.get("role").and_then(Value::as_str) != Some("model") {
        return None;
    }
    let model_parts = first_model
        .get("parts")
        .and_then(Value::as_array)
        .filter(|parts| !parts.is_empty())?;
    let mut hash = Sha256::new();
    hash.update(GEMINI_HISTORY_SESSION_DOMAIN);
    hash.update(token_id.to_be_bytes());
    hash_string(&mut hash, model);
    for field in [
        body.get("tools"),
        body.pointer("/systemInstruction/parts"),
        Some(first_user),
    ] {
        let value = field.filter(|value| match value {
            Value::String(text) => !text.is_empty(),
            Value::Array(items) => !items.is_empty(),
            Value::Object(fields) => !fields.is_empty(),
            _ => true,
        });
        hash_json(&mut hash, value.unwrap_or(&Value::Null), false);
    }
    hash_canonical_gemini_model_parts(&mut hash, model_parts);
    Some(hex::encode(hash.finalize()))
}

fn hash_canonical_gemini_model_parts(hash: &mut Sha256, parts: &[Value]) {
    hash.update(b"[");
    for part in parts {
        if let Some(fields) = part.as_object() {
            hash.update(b"{");
            let mut ordered: Vec<_> = fields.iter().collect();
            ordered.sort_unstable_by(|(left, _), (right, _)| left.cmp(right));
            for (key, value) in ordered {
                // 忽略客户端或中转（如 new-api/pi/AGY CLI）在回传历史时动态注入的占位绕过签名，保持多轮派生键恒定。
                if key == "thoughtSignature"
                    && value.as_str().is_some_and(is_gemini_bypass_signature)
                {
                    continue;
                }
                hash.update(b"k");
                hash_string(hash, key);
                if key == "functionCall"
                    && let Some(call_fields) = value.as_object()
                {
                    // 中转可能剥离 functionCall.id；按除 id 外的完整工具名与参数计算规范摘要。
                    hash_json_object(
                        hash,
                        call_fields.iter().filter(|(field, _)| *field != "id"),
                        false,
                    );
                } else {
                    hash_json(hash, value, false);
                }
            }
            hash.update(b"}");
        } else {
            hash_json(hash, part, false);
        }
    }
    hash.update(b"]");
}

fn content_key(
    domain: &[u8],
    token_id: i64,
    model: &str,
    fields: [Option<&Value>; 3],
    ignore_cache_control: bool,
) -> Option<String> {
    if model.is_empty() {
        return None;
    }
    let mut hash = Sha256::new();
    hash.update(domain);
    hash.update(token_id.to_be_bytes());
    hash_string(&mut hash, model);
    for field in fields {
        let value = field.filter(|value| match value {
            Value::String(text) => !text.is_empty(),
            Value::Array(items) => !items.is_empty(),
            Value::Object(fields) => !fields.is_empty(),
            _ => true,
        });
        hash_json(
            &mut hash,
            value.unwrap_or(&Value::Null),
            ignore_cache_control,
        );
    }
    Some(hex::encode(hash.finalize()))
}

fn hash_string(hash: &mut Sha256, text: &str) {
    hash.update((text.len() as u64).to_be_bytes());
    hash.update(text.as_bytes());
}

/// 归一跨语言能无损往返的整值浮点数。@param value JSON 数字。@return 安全整数或空。
pub(super) fn canonical_json_integer(value: &Number) -> Option<i64> {
    let float = value.is_f64().then(|| value.as_f64()).flatten()?;
    const MAX_SAFE_INTEGER: f64 = 9_007_199_254_740_991.0;
    (float.abs() <= MAX_SAFE_INTEGER && float.fract() == 0.0).then_some(float as i64)
}

/// 写入有类型的 JSON 比较摘要。@param hash 当前摘要。@param value JSON 值。
/// @param ignore_cache_control 是否忽略直接缓存断点。@return 无。
pub(super) fn hash_json(hash: &mut Sha256, value: &Value, ignore_cache_control: bool) {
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
pub(super) fn hash_json_object<'a>(
    hash: &mut Sha256,
    fields: impl IntoIterator<Item = (&'a String, &'a Value)>,
    ignore_cache_control: bool,
) {
    hash.update(b"{");
    // 入站 JSON 保留键顺序，这里只排序引用以避免复制多模态数据。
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

#[cfg(test)]
mod tests {
    use axum::http::HeaderMap;
    use serde_json::json;

    use super::{RequestSession, SESSION_HEADER, claude_explicit_key};

    /// 核对同会话子代理的执行键稳定性、令牌隔离和原会话显示。@return 无。
    #[test]
    fn agy_messages_isolates_agent_sessions() {
        let mut headers = HeaderMap::new();
        headers.insert("x-claude-code-session-id", "public-chat".parse().unwrap());
        let body = json!({"model":"gemini-4-neon-xhigh","messages":[{"role":"user","content":"合成请求"}]});
        let main = RequestSession::agy_messages(1, &headers, &body);
        headers.insert("x-claude-code-agent-id", "child-a".parse().unwrap());
        let child = RequestSession::agy_messages(1, &headers, &body);
        assert_eq!(child.original(), main.original());
        assert_eq!(child.key().map(str::len), Some(64));
        assert_ne!(child.key(), main.key());
        assert_eq!(child.agy_base_scope(1).as_deref(), main.key());
        let compacted = RequestSession::agy_messages(1, &headers, &body).agy_compacted("合成摘要");
        assert_eq!(compacted.agy_base_scope(1).as_deref(), main.key());
        assert!(compacted.without_binding().agy_base_scope(1).is_none());
        assert_eq!(
            RequestSession::agy_messages(1, &headers, &json!({})).key(),
            child.key()
        );
        assert_ne!(
            RequestSession::agy_messages(2, &headers, &body).key(),
            child.key()
        );
        headers.insert("x-claude-code-agent-id", "child-b".parse().unwrap());
        assert_ne!(
            RequestSession::agy_messages(1, &headers, &body).key(),
            child.key()
        );
        headers.append("x-claude-code-agent-id", "ambiguous".parse().unwrap());
        assert_eq!(
            RequestSession::agy_messages(1, &headers, &body).key(),
            main.key()
        );

        headers.clear();
        let main = RequestSession::agy_messages(1, &headers, &body);
        let gemini = json!({"contents":[{"parts":[{"text":"合成请求"}]}]});
        let main_gemini = RequestSession::gemini(1, &headers, "gemini-4-neon-xhigh", &gemini);
        headers.insert("x-claude-code-agent-id", "child-a".parse().unwrap());
        let child = RequestSession::agy_messages(1, &headers, &body);
        let child_gemini = RequestSession::gemini(1, &headers, "gemini-4-neon-xhigh", &gemini);
        assert_ne!(child.derived(), main.derived());
        assert_ne!(child_gemini.derived(), main_gemini.derived());
    }

    #[test]
    fn derived_sessions_are_stable_across_turns_and_isolated_by_scope() {
        let headers = HeaderMap::new();
        let claude_first = json!({
            "model": "test-model", "system": [{"text": "system", "type": "text"}],
            "messages": [{"role": "user", "content": [{"type": "text", "text": "first"}]}]
        });
        let claude_next = json!({
            "model": "test-model", "tools": [],
            "system": [{"type": "text", "text": "system", "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": [{"text": "first", "type": "text"}]},
                {"role": "assistant", "content": "reply"}, {"role": "user", "content": "next"}]
        });
        let first = RequestSession::claude(Some(1), &headers, &claude_first);
        assert_eq!(first.key().map(str::len), Some(64));
        assert_eq!(first.derived(), first.key());
        assert_eq!(
            RequestSession::claude(Some(1), &headers, &claude_next).key(),
            first.key()
        );
        assert_ne!(
            RequestSession::claude(Some(2), &headers, &claude_next).key(),
            first.key()
        );
        assert!(
            RequestSession::claude(None, &headers, &claude_first)
                .key()
                .is_none()
        );

        let gemini_first = json!({"contents": [{"parts":[{"text":"first"}]}]});
        let gemini_next = json!({"contents": [
            {"role":"user", "parts":[{"text":"first"}]},
            {"role":"model", "parts":[{"text":"reply"}]},
            {"role":"user", "parts":[{"text":"next"}]}]});
        let gemini = RequestSession::gemini(1, &headers, "test-model", &gemini_first);
        assert_eq!(gemini.key().map(str::len), Some(64));
        assert_ne!(gemini.key(), first.key());
        assert_eq!(
            RequestSession::gemini(1, &headers, "test-model", &gemini_next).key(),
            gemini.key()
        );
        assert_ne!(
            RequestSession::gemini(1, &headers, "other-model", &gemini_next).key(),
            gemini.key()
        );
        assert_ne!(
            RequestSession::gemini(
                1,
                &headers,
                "test-model",
                &json!({"contents":[{"parts":[{"text":"other"}]}]})
            )
            .key(),
            gemini.key()
        );
    }

    #[test]
    fn explicit_ids_take_precedence_and_invalid_headers_fall_back() {
        let mut headers = HeaderMap::new();
        headers.append(SESSION_HEADER, "shared".parse().unwrap());
        headers.append("x-claude-code-session-id", "claude-header".parse().unwrap());
        let body = json!({"metadata":{"user_id":"fixture_session_claude-body"}});
        let claude = RequestSession::claude(Some(1), &headers, &body);
        assert_eq!(claude.original(), Some("claude-body"));
        assert_eq!(claude.source_header, None);
        assert_eq!(
            RequestSession::claude(Some(1), &headers, &json!({})).source_header,
            Some("x-claude-code-session-id")
        );
        assert_eq!(
            claude.key(),
            Some(claude_explicit_key(1, "claude-body").as_str())
        );
        assert_eq!(
            RequestSession::claude(Some(1), &headers, &json!({})).original(),
            Some("claude-header")
        );
        let gemini = RequestSession::gemini(1, &headers, "gemini", &json!({}));
        assert_eq!(gemini.original(), Some("shared"));
        assert!(gemini.derived().is_none());
        headers.remove("x-claude-code-session-id");
        assert_eq!(
            RequestSession::claude(Some(1), &headers, &json!({})).source_header,
            Some(SESSION_HEADER)
        );
        assert_ne!(
            RequestSession::claude(Some(1), &headers, &json!({})).key(),
            gemini.key()
        );

        headers.append(SESSION_HEADER, "duplicate".parse().unwrap());
        assert!(
            RequestSession::gemini(
                1,
                &headers,
                "gemini",
                &json!({"contents":[{"parts":[{"text":" "}]}]})
            )
            .key()
            .is_none()
        );
        let body = json!({"contents":[{"parts":[{"inlineData":{"mimeType":"image/png","data":"a".repeat(1024*1024)}}]}]});
        assert!(
            RequestSession::gemini(1, &headers, "gemini", &body)
                .derived()
                .is_some()
        );
    }

    /// 核对 AGY 入口识别对话头、保持优先级且不影响 Claude 路径。@return 无。
    #[test]
    fn agy_conversation_headers_are_recognized_and_prioritized() {
        let astrbot_uuid = "550e8400-e29b-41d4-a716-446655440000";
        let conv_id = "conv-generic-01";
        let messages_body = json!({
            "model": "gemini-4-neon-xhigh",
            "messages": [{"role": "user", "content": "合成请求"}]
        });
        let gemini_body = json!({"contents": [{"parts": [{"text": "合成请求"}]}]});

        for (header_name, id) in [
            ("x-conversation-id", conv_id),
            ("X-Astrbot-Conversation-Id", astrbot_uuid),
        ] {
            let mut headers = HeaderMap::new();
            headers.insert(header_name, id.parse().unwrap());

            let mut ref_headers = HeaderMap::new();
            ref_headers.insert(SESSION_HEADER, id.parse().unwrap());
            let ref_session = RequestSession::gemini(1, &ref_headers, "gemini", &gemini_body);

            let agy_msg = RequestSession::agy_messages(1, &headers, &messages_body);
            assert_eq!(agy_msg.original(), Some(id));
            assert!(agy_msg.derived().is_none());
            assert_eq!(agy_msg.key().map(str::len), Some(64));
            assert_eq!(agy_msg.key(), ref_session.key());
            assert_eq!(agy_msg.agy_base_scope(1).as_deref(), agy_msg.key());
            assert_ne!(
                RequestSession::agy_messages(2, &headers, &messages_body).key(),
                agy_msg.key()
            );

            let gem = RequestSession::gemini(1, &headers, "gemini", &gemini_body);
            assert_eq!(gem.original(), Some(id));
            assert_eq!(gem.source_header, agy_msg.source_header);
            assert_eq!(gem.source_header.unwrap(), header_name.to_ascii_lowercase());
            let next = json!({"contents":[{"role":"user","parts":[{"text":"裁剪后的第一条"}]}]});
            let followup = RequestSession::gemini(1, &headers, "gemini", &next);
            assert_eq!(followup.key(), gem.key());
            assert!(gem.derived().is_none());
            assert_eq!(gem.key(), ref_session.key());
            assert_eq!(gem.agy_base_scope(1).as_deref(), gem.key());
            assert_ne!(
                RequestSession::gemini(2, &headers, "gemini", &gemini_body).key(),
                gem.key()
            );

            // CC 路径不得识别 AGY 对话头，保持原有内容派生回退行为。
            let claude = RequestSession::claude(Some(1), &headers, &messages_body);
            assert!(claude.original().is_none());
            assert!(claude.derived().is_some());
            assert_eq!(claude.source_header, None);
        }

        // agy_messages 优先级：metadata.user_id > x-claude-code-session-id > x-session-id > x-conversation-id > x-astrbot-conversation-id
        let mut headers = HeaderMap::new();
        headers.insert("x-claude-code-session-id", "claude-hdr".parse().unwrap());
        headers.insert(SESSION_HEADER, "session-hdr".parse().unwrap());
        headers.insert("x-conversation-id", conv_id.parse().unwrap());
        headers.insert("x-astrbot-conversation-id", astrbot_uuid.parse().unwrap());
        let body_with_user = json!({
            "metadata": {"user_id": "fixture_session_body-id"},
            "model": "gemini-4-neon-xhigh",
            "messages": [{"role": "user", "content": "合成请求"}]
        });
        let picked = RequestSession::agy_messages(1, &headers, &body_with_user);
        assert_eq!(picked.original(), Some("body-id"));
        assert!(picked.derived().is_none());

        let picked = RequestSession::agy_messages(1, &headers, &messages_body);
        assert_eq!(picked.original(), Some("claude-hdr"));
        assert!(picked.derived().is_none());

        headers.remove("x-claude-code-session-id");
        let picked = RequestSession::agy_messages(1, &headers, &messages_body);
        assert_eq!(picked.original(), Some("session-hdr"));
        assert!(picked.derived().is_none());

        headers.remove(SESSION_HEADER);
        let picked = RequestSession::agy_messages(1, &headers, &messages_body);
        assert_eq!(picked.original(), Some(conv_id));
        assert!(picked.derived().is_none());

        headers.remove("x-conversation-id");
        let picked = RequestSession::agy_messages(1, &headers, &messages_body);
        assert_eq!(picked.original(), Some(astrbot_uuid));
        assert!(picked.derived().is_none());

        // gemini 优先级：x-session-id > x-conversation-id > x-astrbot-conversation-id（忽略 x-claude-code-session-id）
        let mut gemini_headers = HeaderMap::new();
        gemini_headers.insert("x-claude-code-session-id", "claude-hdr".parse().unwrap());
        gemini_headers.insert(SESSION_HEADER, "session-hdr".parse().unwrap());
        gemini_headers.insert("x-conversation-id", conv_id.parse().unwrap());
        gemini_headers.insert("x-astrbot-conversation-id", astrbot_uuid.parse().unwrap());
        let picked = RequestSession::gemini(1, &gemini_headers, "gemini", &gemini_body);
        assert_eq!(picked.original(), Some("session-hdr"));
        assert!(picked.derived().is_none());

        gemini_headers.remove(SESSION_HEADER);
        let picked = RequestSession::gemini(1, &gemini_headers, "gemini", &gemini_body);
        assert_eq!(picked.original(), Some(conv_id));
        assert!(picked.derived().is_none());

        gemini_headers.remove("x-conversation-id");
        let picked = RequestSession::gemini(1, &gemini_headers, "gemini", &gemini_body);
        assert_eq!(picked.original(), Some(astrbot_uuid));
        assert!(picked.derived().is_none());
    }

    /// 核对重复或非法对话头在 AGY 双入口均安全回退到内容派生。@return 无。
    #[test]
    fn agy_conversation_headers_fall_back_on_duplicate_or_invalid_values() {
        let messages_body = json!({
            "model": "gemini-4-neon-xhigh",
            "messages": [{"role": "user", "content": "合成请求"}]
        });
        let gemini_body = json!({"contents": [{"parts": [{"text": "合成请求"}]}]});
        let empty = HeaderMap::new();
        let expected_msg = RequestSession::agy_messages(1, &empty, &messages_body);
        let expected_gem = RequestSession::gemini(1, &empty, "gemini", &gemini_body);
        assert!(expected_msg.derived().is_some());
        assert!(expected_gem.derived().is_some());

        let overlong = "a".repeat(257);
        for header_name in ["x-conversation-id", "x-astrbot-conversation-id"] {
            // 重复头回退内容派生
            let mut duplicate = HeaderMap::new();
            duplicate.append(header_name, "first-id".parse().unwrap());
            duplicate.append(header_name, "second-id".parse().unwrap());
            let msg = RequestSession::agy_messages(1, &duplicate, &messages_body);
            assert!(msg.original().is_none());
            assert_eq!(msg.derived(), expected_msg.derived());
            assert_eq!(msg.key(), expected_msg.key());
            let gem = RequestSession::gemini(1, &duplicate, "gemini", &gemini_body);
            assert!(gem.original().is_none());
            assert_eq!(gem.derived(), expected_gem.derived());
            assert_eq!(gem.key(), expected_gem.key());

            // 空白、控制字符、超长非法值均回退内容派生
            for invalid in ["   ", "\tbad-id", overlong.as_str()] {
                let mut headers = HeaderMap::new();
                headers.insert(header_name, invalid.parse().unwrap());
                let msg = RequestSession::agy_messages(1, &headers, &messages_body);
                assert!(msg.original().is_none());
                assert_eq!(msg.derived(), expected_msg.derived());
                assert_eq!(msg.key(), expected_msg.key());
                let gem = RequestSession::gemini(1, &headers, "gemini", &gemini_body);
                assert!(gem.original().is_none());
                assert_eq!(gem.derived(), expected_gem.derived());
                assert_eq!(gem.key(), expected_gem.key());
            }
        }

        // 高优先级对话头重复或非法时，继续尝试下一优先级对话头
        let astrbot_uuid = "550e8400-e29b-41d4-a716-446655440000";
        let mut fallback_headers = HeaderMap::new();
        fallback_headers.append("x-conversation-id", "dup-a".parse().unwrap());
        fallback_headers.append("x-conversation-id", "dup-b".parse().unwrap());
        fallback_headers.insert("x-astrbot-conversation-id", astrbot_uuid.parse().unwrap());
        let msg = RequestSession::agy_messages(1, &fallback_headers, &messages_body);
        assert_eq!(msg.original(), Some(astrbot_uuid));
        assert!(msg.derived().is_none());
        let gem = RequestSession::gemini(1, &fallback_headers, "gemini", &gemini_body);
        assert_eq!(gem.original(), Some(astrbot_uuid));
        assert!(gem.derived().is_none());
    }

    /// 核对对话头配合子代理头时保留原始会话 ID 并隔离执行键。@return 无。
    #[test]
    fn agy_conversation_headers_isolate_agent_sessions() {
        let messages_body = json!({
            "model": "gemini-4-neon-xhigh",
            "messages": [{"role": "user", "content": "合成请求"}]
        });
        let gemini_body = json!({"contents": [{"parts": [{"text": "合成请求"}]}]});

        for (header_name, id) in [
            ("x-conversation-id", "conv-agent-root"),
            (
                "x-astrbot-conversation-id",
                "550e8400-e29b-41d4-a716-446655440000",
            ),
        ] {
            let mut headers = HeaderMap::new();
            headers.insert(header_name, id.parse().unwrap());
            let main_msg = RequestSession::agy_messages(1, &headers, &messages_body);
            let main_gem = RequestSession::gemini(1, &headers, "gemini", &gemini_body);
            assert_eq!(main_msg.original(), Some(id));
            assert_eq!(main_gem.original(), Some(id));
            assert!(main_msg.derived().is_none());
            assert!(main_gem.derived().is_none());

            headers.insert("x-claude-code-agent-id", "child-a".parse().unwrap());
            let child_a_msg = RequestSession::agy_messages(1, &headers, &messages_body);
            let child_a_gem = RequestSession::gemini(1, &headers, "gemini", &gemini_body);
            assert_eq!(child_a_msg.original(), Some(id));
            assert_eq!(child_a_gem.original(), Some(id));
            assert!(child_a_msg.derived().is_none());
            assert!(child_a_gem.derived().is_none());
            assert_eq!(child_a_msg.key().map(str::len), Some(64));
            assert_eq!(child_a_gem.key(), child_a_msg.key());
            assert_ne!(child_a_msg.key(), main_msg.key());
            assert_ne!(child_a_gem.key(), main_gem.key());
            assert_eq!(child_a_msg.agy_base_scope(1).as_deref(), main_msg.key());
            assert_eq!(child_a_gem.agy_base_scope(1).as_deref(), main_gem.key());

            headers.insert("x-claude-code-agent-id", "child-b".parse().unwrap());
            assert_ne!(
                RequestSession::agy_messages(1, &headers, &messages_body).key(),
                child_a_msg.key()
            );
            assert_ne!(
                RequestSession::gemini(1, &headers, "gemini", &gemini_body).key(),
                child_a_gem.key()
            );

            // 重复子代理头不生效，回落至主会话执行键
            headers.append("x-claude-code-agent-id", "ambiguous".parse().unwrap());
            assert_eq!(
                RequestSession::agy_messages(1, &headers, &messages_body).key(),
                main_msg.key()
            );
            assert_eq!(
                RequestSession::gemini(1, &headers, "gemini", &gemini_body).key(),
                main_gem.key()
            );
        }
    }

    /// 核对无显式头 Gemini 匿名首轮绝不绑定共享检查点，多轮起按首轮问答派生唯一稳定会话并忽略中转改写。@return 无。
    #[test]
    fn gemini_derived_history_session_isolates_first_turn_and_stabilizes_multi_turn() {
        let headers = HeaderMap::new();
        let first_turn = json!({"contents": [{"parts": [{"text": "hi"}]}]});
        let first = RequestSession::gemini(1, &headers, "gemini-4-neon", &first_turn);
        assert!(first.derived().is_some());
        assert_eq!(first.agy_effective_session(), None);

        let turn2_a = json!({
            "contents": [
                {"parts": [{"text": "hi"}]},
                {"role": "model", "parts": [{"functionCall": {"id": "call_1", "name": "read", "args": {"p": "a"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"id": "call_1", "name": "read", "response": {"ok": true}}}]}
            ]
        });
        let turn3_a_proxied = json!({
            "contents": [
                {"role": "user", "parts": [{"text": "hi"}]},
                {"role": "model", "parts": [{
                    "functionCall": {"name": "read", "args": {"p": "a"}},
                    "thoughtSignature": "context_engineering_is_the_way_to_go"
                }]},
                {"role": "user", "parts": [{"functionResponse": {"name": "read", "response": {"ok": true}}}]},
                {"role": "model", "parts": [{"text": "done"}]},
                {"role": "user", "parts": [{"text": "next"}]}
            ]
        });
        let turn3_a_base64_bypass = json!({
            "contents": [
                {"role": "user", "parts": [{"text": "hi"}]},
                {"role": "model", "parts": [{
                    "functionCall": {"id": "call_1", "name": "read", "args": {"p": "a"}},
                    "thoughtSignature": "c2tpcF90aG91Z2h0X3NpZ25hdHVyZV92YWxpZGF0b3I="
                }]},
                {"role": "user", "parts": [{"functionResponse": {"id": "call_1", "name": "read", "response": {"ok": true}}}]},
                {"role": "model", "parts": [{"text": "done"}]},
                {"role": "user", "parts": [{"text": "next"}]}
            ]
        });
        let turn2_b = json!({
            "contents": [
                {"role": "user", "parts": [{"text": "hi"}]},
                {"role": "model", "parts": [{"text": "different reply for user B"}]},
                {"role": "user", "parts": [{"text": "continue"}]}
            ]
        });
        let s2_a = RequestSession::gemini(1, &headers, "gemini-4-neon", &turn2_a);
        let s3_a = RequestSession::gemini(1, &headers, "gemini-4-neon", &turn3_a_proxied);
        let s3_a_b64 = RequestSession::gemini(1, &headers, "gemini-4-neon", &turn3_a_base64_bypass);
        let s2_b = RequestSession::gemini(1, &headers, "gemini-4-neon", &turn2_b);
        let s2_a_other_token = RequestSession::gemini(2, &headers, "gemini-4-neon", &turn2_a);
        let s2_a_other_model = RequestSession::gemini(1, &headers, "gemini-4-hydrogen", &turn2_a);

        assert_eq!(s2_a.agy_effective_session().map(str::len), Some(64));
        assert_eq!(s2_a.agy_effective_session(), s3_a.agy_effective_session());
        assert_eq!(s2_a.agy_effective_session(), s3_a_b64.agy_effective_session());
        assert_ne!(s2_a.agy_effective_session(), s2_b.agy_effective_session());
        assert_ne!(
            s2_a.agy_effective_session(),
            s2_a_other_token.agy_effective_session()
        );
        assert_ne!(
            s2_a.agy_effective_session(),
            s2_a_other_model.agy_effective_session()
        );
        assert_eq!(
            RequestSession::gemini(1, &headers, "gemini-4-neon", &turn2_a)
                .without_binding()
                .agy_effective_session(),
            None
        );

        let mut explicit_headers = HeaderMap::new();
        explicit_headers.insert(SESSION_HEADER, "sess-1".parse().unwrap());
        let explicit = RequestSession::gemini(1, &explicit_headers, "gemini-4-neon", &first_turn);
        assert_eq!(explicit.agy_effective_session(), explicit.key());
        assert!(explicit.agy_effective_session().is_some());
    }
}
