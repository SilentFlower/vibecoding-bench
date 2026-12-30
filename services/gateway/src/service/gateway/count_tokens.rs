//! Anthropic 与 AGY count_tokens 校验、估算与转发实现。

use super::*;

impl GatewayService {

    /// Claude 原生 count_tokens 专用链路。
    ///
    /// 该入口只转发 `POST /v1/messages/count_tokens?beta=true`，不进入普通
    /// `/v1/messages` 的 RPM、并发槽、非流探针缓存、usage、telemetry 和 429 换号重试。
    ///
    /// @param req 下游 HTTP 请求。
    /// @param api_token 已通过网关鉴权的 API token。
    /// @return 返回上游透传响应或 Anthropic 风格本地错误。
    pub async fn handle_count_tokens_request(
        &self,
        req: Request,
        api_token: Option<&ApiToken>,
    ) -> Response {
        match session_policy_block::scope(self.handle_count_tokens_request_inner(req, api_token))
            .await
        {
            Ok(resp) => resp,
            Err(e) => count_tokens_app_error_response(e),
        }
    }

    pub(super) async fn handle_count_tokens_request_inner(
        &self,
        req: Request,
        api_token: Option<&ApiToken>,
    ) -> Result<Response, AppError> {
        let method = req.method().clone();
        if method != axum::http::Method::POST {
            return Ok(anthropic_error_response(
                StatusCode::METHOD_NOT_ALLOWED,
                "invalid_request_error",
                "count_tokens only supports POST",
            ));
        }

        let headers = extract_headers(req.headers());
        let ua = headers
            .get("User-Agent")
            .or_else(|| headers.get("user-agent"))
            .cloned()
            .unwrap_or_default();

        let (request_profile, default_tls_profile) = {
            let snapshot = self.access_profile_config.read().await;
            if let Err(rejection) = snapshot.policy.check_user_agent(&ua) {
                warn!(
                    "access policy rejected count_tokens request: setting={} reason={}",
                    rejection.setting, rejection.reason
                );
                return Ok(access_policy_error_response(&rejection));
            }
            // 准入通过后，在同一个读锁内冻结；body 与重试不重新决定画像。
            (
                snapshot.selection.resolve(&ua),
                snapshot.selection.default_tls_profile(),
            )
        };

        let request_encoding = match RequestBodyEncoding::from_headers(req.headers()) {
            Ok(encoding) => encoding,
            Err(error) => return Ok(request_body_codec_error_response(error)),
        };
        let body_bytes = match axum::body::to_bytes(req.into_body(), INGRESS_BODY_LIMIT).await {
            Ok(bytes) => bytes,
            Err(error) if request_encoding.is_encoded() => {
                return Ok(request_body_codec_error_response(
                    compressed_body_read_error(&error),
                ));
            }
            Err(e) => {
                warn!("count_tokens body read failed: {}", e);
                return Ok(anthropic_error_response(
                    StatusCode::BAD_REQUEST,
                    "invalid_request_error",
                    "Failed to read request body",
                ));
            }
        };
        let body_bytes = match request_encoding.decode(body_bytes).await {
            Ok(bytes) => bytes,
            Err(error) => return Ok(request_body_codec_error_response(error)),
        };
        if body_bytes.is_empty() {
            return Ok(anthropic_error_response(
                StatusCode::BAD_REQUEST,
                "invalid_request_error",
                "Request body is empty",
            ));
        }

        let mut body_map = match serde_json::from_slice::<serde_json::Value>(&body_bytes) {
            Ok(value) if value.is_object() => value,
            Ok(_) => {
                return Ok(anthropic_error_response(
                    StatusCode::BAD_REQUEST,
                    "invalid_request_error",
                    "Request body must be a JSON object",
                ));
            }
            Err(_) => {
                return Ok(anthropic_error_response(
                    StatusCode::BAD_REQUEST,
                    "invalid_request_error",
                    "Failed to parse request body",
                ));
            }
        };

        if let Some(response) = self
            .session_policy_block_svc
            .begin(api_token.map_or(0, |token| token.id), &body_map)
            .await?
        {
            return Ok(response);
        }

        let mut model_id = match body_map.get("model").and_then(|model| model.as_str()) {
            Some(model) if !model.trim().is_empty() => model.to_string(),
            _ => {
                return Ok(anthropic_error_response(
                    StatusCode::BAD_REQUEST,
                    "invalid_request_error",
                    "model is required",
                ));
            }
        };

        let client_type = detect_client_type(&ua, COUNT_TOKENS_PATH, &body_map);
        let session_hash =
            crate::service::account::generate_session_hash(&ua, &body_map, client_type);
        let (allowed_ids, blocked_ids) = if let Some(t) = api_token {
            (t.allowed_account_ids(), t.blocked_account_ids())
        } else {
            (vec![], vec![])
        };

        strip_empty_text_blocks(&mut body_map);
        sanitize_count_tokens_body(&mut body_map);
        // 计数与实际生成看到同一组工具，禁用工具不计入 token。
        if let Err(response) = self.filter_blocked_client_tools(&mut body_map).await {
            return Ok(response);
        }
        // 与 /v1/messages 保持同一 Antigravity 模型判定边界：gemini-* 走 AGY 权限核验与本地计数，
        // 避免落入 Claude 选号链路导致 AGY-only 令牌触发 503 与无意义 WARN 刷屏。
        if is_antigravity_messages_model(&model_id) {
            return self
                .handle_agy_count_tokens_request(&model_id, &body_map, api_token)
                .await;
        }
        if let Some(mapped_model) = normalize_count_tokens_model_id(&model_id) {
            if let Some(obj) = body_map.as_object_mut() {
                obj.insert(
                    "model".into(),
                    serde_json::Value::String(mapped_model.into()),
                );
            }
            model_id = mapped_model.to_string();
        }
        let final_body = serde_json::to_vec(&body_map)
            .map_err(|e| AppError::Internal(format!("serialize count_tokens body: {}", e)))?;
        let mut exclude_ids = blocked_ids.clone();

        loop {
            let selected = match self
                .account_svc
                .select_account_with_context(&session_hash, &exclude_ids, &allowed_ids)
                .await
            {
                Ok(selected) => selected,
                Err(e) => {
                    warn!("count_tokens account selection failed: {}", e);
                    return Ok(anthropic_error_response(
                        StatusCode::SERVICE_UNAVAILABLE,
                        "api_error",
                        "Service temporarily unavailable",
                    ));
                }
            };
            let account = selected.account;
            let _credential_activity = self.account_svc.upstream_activity(account.id).await?;
            let request_account = account_for_request_profile(&account, request_profile);
            let tls_profile = tls_profile_for_account(&request_account, default_tls_profile);
            let filtered_body_map =
                Rewriter::filter_account_fast_mode_body(&body_map, &request_account);
            // 每个账号都从公共正文重新派生，禁止账号的删除不能污染后续允许账号。
            let account_body: Cow<'_, [u8]> = if let Some(filtered) = filtered_body_map.as_ref() {
                let serialized = serde_json::to_vec(filtered).map_err(|error| {
                    AppError::Internal(format!("serialize count_tokens fast mode body: {error}"))
                })?;
                Cow::Owned(
                    self.rewriter
                        .refresh_message_body_policy_cch(serialized, &request_account),
                )
            } else {
                Cow::Borrowed(&final_body)
            };
            let mut final_headers = self.rewriter.rewrite_headers(
                &headers,
                COUNT_TOKENS_PATH,
                &request_account,
                client_type,
                &model_id,
                filtered_body_map.as_ref().unwrap_or(&body_map),
            );
            apply_count_tokens_beta_header(&mut final_headers, &headers, &request_account);

            let upstream_token = match self.account_svc.resolve_upstream_token(account.id).await {
                Ok(token) => token,
                Err(AppError::PermanentCredential(reason)) => {
                    self.disable_account_after_permanent_credential_failure(
                        &account,
                        &reason,
                        "count_tokens",
                    )
                    .await?;
                    exclude_ids.push(account.id);
                    continue;
                }
                Err(e) => {
                    warn!(
                        "count_tokens upstream token resolve failed: account={} error={}",
                        account.id, e
                    );
                    return Ok(anthropic_error_response(
                        StatusCode::BAD_GATEWAY,
                        "upstream_error",
                        "Failed to get access token",
                    ));
                }
            };
            final_headers.insert("authorization".into(), format!("Bearer {}", upstream_token));
            final_headers = headers_without_content_length(&final_headers);

            info!(
                "count_tokens_forward account={} model={} body={}",
                account.id,
                model_id,
                safe_body_summary(&account_body)
            );

            let mut resp = self
                .forward_count_tokens_request(
                    &final_headers,
                    &account_body,
                    &request_encoding,
                    &account,
                    tls_profile,
                )
                .await?;
            if resp.status() != StatusCode::UNAUTHORIZED {
                return Ok(resp);
            }

            if let Some(refreshed_token) = self
                .recover_account_after_unauthorized(&account, &upstream_token, "count_tokens")
                .await?
            {
                final_headers.insert(
                    "authorization".into(),
                    format!("Bearer {}", refreshed_token),
                );
                resp = self
                    .forward_count_tokens_request(
                        &final_headers,
                        &account_body,
                        &request_encoding,
                        &account,
                        tls_profile,
                    )
                    .await?;
                if resp.status() != StatusCode::UNAUTHORIZED {
                    return Ok(resp);
                }
                self.disable_account_after_repeated_unauthorized(
                    &account,
                    &refreshed_token,
                    "count_tokens",
                )
                .await?;
            }

            exclude_ids.push(account.id);
        }
    }

    /// 处理 Antigravity（`gemini-*`）模型的 `/v1/messages/count_tokens` 请求。
    /// 严守 API Token 状态、模型格式、请求体结构以及令牌允许的 AGY 账号与模型目录校验，
    /// 通过后采用确定性本地 token 估算返回 Anthropic 标准 `{"input_tokens": N}` 响应。
    ///
    /// @param model_id 已校验非空的 `gemini-*` 模型 ID。
    /// @param body_map 已清洗并过滤禁用工具后的请求体 JSON 对象。
    /// @param api_token 入口鉴权解析的 API 令牌。
    /// @return Anthropic 标准 JSON 计数响应或对应 4xx/5xx 错误响应。
    pub(super) async fn handle_agy_count_tokens_request(
        &self,
        model_id: &str,
        body_map: &JsonValue,
        api_token: Option<&ApiToken>,
    ) -> Result<Response, AppError> {
        let Some(token) = api_token else {
            return Err(AppError::Unauthorized);
        };
        if token.status != ApiTokenStatus::Active {
            return Err(AppError::Unauthorized);
        }
        validate_agy_count_tokens_model(model_id)?;
        validate_agy_count_tokens_body(body_map)?;

        let model_names = agy_count_tokens_model_names(model_id);
        let candidates = self
            .account_svc
            .agy_candidates(token, &model_names, &BTreeSet::new())
            .await?;
        if candidates.is_empty() {
            // 区分令牌无权访问任何 AGY 账号（返回 403）与已授权账号暂不可用（返回 503）。
            let allowed = token.allowed_account_ids();
            let blocked = token.blocked_account_ids();
            let has_permitted_agy_account = self
                .account_svc
                .list_platform_accounts()
                .await?
                .into_iter()
                .any(|account| {
                    account.is_antigravity()
                        && !blocked.contains(&account.id)
                        && (allowed.is_empty() || allowed.contains(&account.id))
                });
            if !has_permitted_agy_account {
                return Ok(anthropic_error_response(
                    StatusCode::FORBIDDEN,
                    "permission_error",
                    "API token is not authorized for this model",
                ));
            }
            debug!(
                "agy count_tokens no available account: model={} token_id={}",
                model_id, token.id
            );
            return Ok(anthropic_error_response(
                StatusCode::SERVICE_UNAVAILABLE,
                "api_error",
                "Service temporarily unavailable",
            ));
        }

        let input_tokens = estimate_agy_count_tokens(body_map);
        debug!(
            "agy_count_tokens_local model={} token_id={} input_tokens={}",
            model_id, token.id, input_tokens
        );
        Ok((StatusCode::OK, Json(json!({ "input_tokens": input_tokens }))).into_response())
    }

    /// 发送独立 count_tokens 请求，在传输边界恢复入站编码。
    /// @param headers 已完成计数请求业务改写的请求头。
    /// @param body 计数请求的最终逻辑正文。
    /// @param request_encoding 入站冻结的编码链。
    /// @param account 当前选定账号。
    /// @param tls_profile 请求入口冻结的 TLS 标识。
    /// @return 上游计数结果或本地编解码错误。
    pub(super) async fn forward_count_tokens_request(
        &self,
        headers: &HashMap<String, String>,
        body: &[u8],
        request_encoding: &RequestBodyEncoding,
        account: &Account,
        tls_profile: TlsProfileId,
    ) -> Result<Response, AppError> {
        let target_url = count_tokens_upstream_url_with_base(&self.upstream_base);
        debug!("count_tokens upstream URL: {}", target_url);

        let wire_body = match request_encoding.encode(body).await {
            Ok(bytes) => bytes,
            Err(error) => return Ok(request_body_codec_error_response(error)),
        };
        let wire_headers = request_headers_for_encoding(headers, request_encoding);
        let prepared = PreparedRequest {
            tls_profile,
            account_id: account.id,
            environment_id: String::new(),
            generation: 0,
            request_id: String::new(),
            deadline_unix_ms: 0,
            method: "POST".into(),
            target_url,
            headers: ordered_anthropic_headers(COUNT_TOKENS_PATH, &wire_headers),
            preserve_header_casing: true,
        };
        if let Some(response) = session_policy_block::check_current().await? {
            return Ok(response);
        }
        let resp =
            runtime_transport::send(account, prepared, wire_body.as_ref(), UPSTREAM_TTFB_TIMEOUT)
                .await?;

        let status_code = resp.status().as_u16();
        let response_headers = resp.headers().clone();
        let upstream_body_bytes = resp.bytes().await.unwrap_or_default();
        if status_code >= 400 {
            warn!(
                "count_tokens upstream error: account={} status={} body={}",
                account.id,
                status_code,
                safe_upstream_error_log_body(&upstream_body_bytes, &response_headers)
            );
        }
        let (downstream_body, remove_transport_headers) =
            buffered_response_body_for_downstream(upstream_body_bytes, &response_headers);
        rebuild_buffered_upstream_response(
            status_code,
            &response_headers,
            downstream_body,
            remove_transport_headers,
        )
    }
}

pub(super) fn count_tokens_upstream_url() -> String {
    count_tokens_upstream_url_with_base(UPSTREAM_BASE)
}

pub(super) fn count_tokens_upstream_url_with_base(upstream_base: &str) -> String {
    format!("{}{}?beta=true", upstream_base, COUNT_TOKENS_PATH)
}

pub(super) fn sanitize_count_tokens_body(body: &mut serde_json::Value) {
    let Some(obj) = body.as_object_mut() else {
        return;
    };
    for key in [
        "max_tokens",
        "stream",
        "temperature",
        "top_p",
        "top_k",
        "stop_sequences",
        "stop",
    ] {
        obj.remove(key);
    }
}

pub(super) fn normalize_count_tokens_model_id(model_id: &str) -> Option<&'static str> {
    match model_id {
        "claude-sonnet-4-5" => Some("claude-sonnet-4-5-20250929"),
        "claude-opus-4-5" => Some("claude-opus-4-5-20251101"),
        "claude-haiku-4-5" => Some("claude-haiku-4-5-20251001"),
        _ => None,
    }
}

/// Antigravity 默认档位后缀，与 `service::gemini` 保持同一候选展开顺序。
pub(super) const AGY_COUNT_TOKENS_DEFAULT_TIERS: [&str; 5] = ["high", "medium", "low", "tiered", "xhigh"];

/// 判定 Messages / count_tokens 入口的模型是否归属 Antigravity 平台。
/// @param model 客户端请求的公开模型 ID。
/// @return 以 `gemini-` 开头时返回 true，其余 Claude 等模型走原链路。
pub(super) fn is_antigravity_messages_model(model: &str) -> bool {
    model.starts_with("gemini-")
}

/// 校验 Antigravity 模型名称字符集与长度，与 `service::gemini::validate_model` 保持一致。
/// @param model 客户端请求的公开模型 ID。
/// @return 合法返回 `Ok(())`，非法返回 400 错误。
pub(super) fn validate_agy_count_tokens_model(model: &str) -> Result<(), AppError> {
    if model.is_empty()
        || model.len() > 128
        || !model
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"-_.".contains(&byte))
    {
        return Err(AppError::BadRequest("模型名称无效".into()));
    }
    Ok(())
}

/// 校验 Antigravity `count_tokens` 请求体的基本结构合法性。
/// @param body 已解析为 JSON 对象的请求体。
/// @return 字段形状合法返回 `Ok(())`，否则返回 400 错误。
pub(super) fn validate_agy_count_tokens_body(body: &JsonValue) -> Result<(), AppError> {
    let Some(messages) = body.get("messages").and_then(JsonValue::as_array) else {
        return Err(AppError::BadRequest("messages must be an array".into()));
    };
    if !messages.iter().all(JsonValue::is_object) {
        return Err(AppError::BadRequest(
            "each message must be a JSON object".into(),
        ));
    }
    if let Some(system) = body.get("system").filter(|value| !value.is_null())
        && !system.is_string()
        && !system.is_array()
    {
        return Err(AppError::BadRequest(
            "system must be a string or an array".into(),
        ));
    }
    if let Some(tools) = body.get("tools").filter(|value| !value.is_null())
        && !tools.is_array()
    {
        return Err(AppError::BadRequest("tools must be an array".into()));
    }
    Ok(())
}

/// 展开无档位 `gemini-*` 基础型号对应的目录候选名列表，复用 AGY 账号能力目录匹配。
/// @param model 客户端请求的公开模型 ID。
/// @return 按优先顺序排列的候选模型名列表。
pub(super) fn agy_count_tokens_model_names(model: &str) -> Vec<String> {
    let has_tier = model
        .rsplit_once('-')
        .is_some_and(|(_, tail)| AGY_COUNT_TOKENS_DEFAULT_TIERS.contains(&tail));
    if !is_antigravity_messages_model(model) || has_tier {
        return vec![model.to_string()];
    }
    let mut names = vec![model.to_string()];
    names.extend(
        AGY_COUNT_TOKENS_DEFAULT_TIERS
            .iter()
            .map(|tier| format!("{model}-{tier}")),
    );
    names
}

/// 按 UTF-8 字符估算文本的四分之一 token 权重。
/// ASCII 字符按约 4 字符 ≈ 1 token（+1），非 ASCII（含 CJK/Emoji）按约 1 字符 ≈ 1 token（+4），
/// 避免字节切片 panic 或低估中文提示词长度。
/// @param text 待估算的 UTF-8 字符串。
/// @return 四分之一 token 单位计数（饱和加法，永不溢出）。
pub(super) fn estimate_text_quarter_tokens(text: &str) -> u64 {
    text.chars().fold(0u64, |acc, ch| {
        let weight = if ch.is_ascii() { 1 } else { 4 };
        acc.saturating_add(weight)
    })
}

/// 迭代遍历任意 JSON 值并估算四分之一 token 权重，避免深层嵌套引发递归栈溢出。
/// @param root 工具参数或 schema 等结构化 JSON 值。
/// @return 四分之一 token 单位计数。
pub(super) fn estimate_json_quarter_tokens(root: &JsonValue) -> u64 {
    let mut total = 0u64;
    let mut stack = vec![root];
    while let Some(value) = stack.pop() {
        match value {
            JsonValue::Null | JsonValue::Bool(_) => {
                total = total.saturating_add(4);
            }
            JsonValue::Number(num) => {
                total = total.saturating_add(estimate_text_quarter_tokens(&num.to_string()).max(4));
            }
            JsonValue::String(text) => {
                total = total.saturating_add(estimate_text_quarter_tokens(text).saturating_add(2));
            }
            JsonValue::Array(items) => {
                total = total.saturating_add(2);
                for item in items {
                    stack.push(item);
                }
            }
            JsonValue::Object(map) => {
                total = total.saturating_add(2);
                for (key, val) in map {
                    // 缓存断点与签名属于传输元数据，不计入有效输入 token。
                    if key == "cache_control" || key == "signature" {
                        continue;
                    }
                    total =
                        total.saturating_add(estimate_text_quarter_tokens(key).saturating_add(2));
                    stack.push(val);
                }
            }
        }
    }
    total
}

/// 按 Anthropic 内容字段（字符串或内容块数组）估算四分之一 token 权重。
/// 使用显式栈展开嵌套 `tool_result.content`，并对图片/二进制文档采用固定或有界估算，
/// 防止将大体积 base64 当作普通文本计数导致客户端误判上下文溢出。
/// @param content `system` 或 `messages[].content` JSON 值。
/// @return 四分之一 token 单位计数。
pub(super) fn estimate_content_blocks_quarter_tokens(content: &JsonValue) -> u64 {
    const IMAGE_BLOCK_QUARTER_TOKENS: u64 = 1024 * 4;
    const REDACTED_THINKING_QUARTER_TOKENS: u64 = 16;

    let mut total = 0u64;
    let mut stack = vec![content];
    while let Some(node) = stack.pop() {
        match node {
            JsonValue::String(text) => {
                total = total.saturating_add(estimate_text_quarter_tokens(text));
            }
            JsonValue::Array(items) => {
                for item in items {
                    stack.push(item);
                }
            }
            JsonValue::Object(map) => match map.get("type").and_then(JsonValue::as_str) {
                Some("text") => {
                    if let Some(text) = map.get("text").and_then(JsonValue::as_str) {
                        total = total.saturating_add(estimate_text_quarter_tokens(text));
                    }
                }
                Some("thinking") => {
                    if let Some(thinking) = map.get("thinking").and_then(JsonValue::as_str) {
                        total = total.saturating_add(estimate_text_quarter_tokens(thinking));
                    }
                }
                Some("redacted_thinking") => {
                    total = total.saturating_add(REDACTED_THINKING_QUARTER_TOKENS);
                }
                Some("image") => {
                    total = total.saturating_add(IMAGE_BLOCK_QUARTER_TOKENS);
                }
                Some("document") => {
                    let source = map.get("source");
                    let is_text = source
                        .and_then(|s| s.get("type"))
                        .and_then(JsonValue::as_str)
                        == Some("text");
                    let data = source
                        .and_then(|s| s.get("data"))
                        .and_then(JsonValue::as_str)
                        .unwrap_or_default();
                    if is_text {
                        total = total.saturating_add(estimate_text_quarter_tokens(data));
                    } else {
                        // 二进制文档（如 PDF base64）按近似解码字节体积做有界估算。
                        let decoded_bytes = (data.len() as u64 / 4).saturating_mul(3);
                        let doc_tokens = (decoded_bytes / 1024).clamp(256, 8192);
                        total = total.saturating_add(doc_tokens.saturating_mul(4));
                    }
                }
                Some("video") => {
                    let data = map
                        .get("source")
                        .and_then(|s| s.get("data"))
                        .and_then(JsonValue::as_str)
                        .unwrap_or_default();
                    // 二进制视频（base64）按近似解码字节体积做有界估算，避免按字符估算撑爆上下文。
                    let decoded_bytes = (data.len() as u64 / 4).saturating_mul(3);
                    let media_tokens = (decoded_bytes / 1024).clamp(256, 8192);
                    total = total.saturating_add(media_tokens.saturating_mul(4));
                }
                Some("tool_use") => {
                    total = total.saturating_add(24);
                    if let Some(name) = map.get("name").and_then(JsonValue::as_str) {
                        total = total.saturating_add(estimate_text_quarter_tokens(name));
                    }
                    if let Some(input) = map.get("input") {
                        total = total.saturating_add(estimate_json_quarter_tokens(input));
                    }
                }
                Some("tool_result") => {
                    total = total.saturating_add(16);
                    if let Some(inner) = map.get("content") {
                        stack.push(inner);
                    }
                }
                _ => {
                    total = total.saturating_add(estimate_json_quarter_tokens(node));
                }
            },
            JsonValue::Null => {}
            other => {
                total = total.saturating_add(estimate_json_quarter_tokens(other));
            }
        }
    }
    total
}

/// 为 Antigravity 模型的 `/v1/messages/count_tokens` 计算确定性本地输入 token 估算值。
/// 覆盖 `system`、`messages` 与 `tools` 字段，确保 UTF-8/CJK 安全、永不 panic 且结果至少为 1。
/// @param body 已清洗并过滤禁用工具后的请求体 JSON 对象。
/// @return 估算的 `input_tokens` 数量（>= 1）。
pub(super) fn estimate_agy_count_tokens(body: &JsonValue) -> u64 {
    let mut quarter_tokens = 0u64;

    if let Some(system) = body.get("system").filter(|value| !value.is_null()) {
        let system_units = estimate_content_blocks_quarter_tokens(system);
        if system_units > 0 {
            quarter_tokens = quarter_tokens
                .saturating_add(16)
                .saturating_add(system_units);
        }
    }

    if let Some(messages) = body.get("messages").and_then(JsonValue::as_array) {
        for message in messages {
            // 每条消息计入固定角色/信封开销，避免短消息被明显低估。
            quarter_tokens = quarter_tokens.saturating_add(16);
            if let Some(role) = message.get("role").and_then(JsonValue::as_str) {
                quarter_tokens = quarter_tokens.saturating_add(estimate_text_quarter_tokens(role));
            }
            if let Some(content) = message.get("content") {
                quarter_tokens =
                    quarter_tokens.saturating_add(estimate_content_blocks_quarter_tokens(content));
            }
        }
    }

    if let Some(tools) = body.get("tools").and_then(JsonValue::as_array) {
        for tool in tools {
            quarter_tokens = quarter_tokens
                .saturating_add(48)
                .saturating_add(estimate_json_quarter_tokens(tool));
        }
    }

    quarter_tokens.div_ceil(4).max(1)
}

pub(super) fn apply_count_tokens_beta_header(
    headers: &mut std::collections::HashMap<String, String>,
    original_headers: &std::collections::HashMap<String, String>,
    account: &Account,
) {
    let incoming_beta = original_headers
        .iter()
        .find(|(key, _)| key.eq_ignore_ascii_case("anthropic-beta"))
        .map(|(_, value)| value.as_str())
        .unwrap_or_default();
    let existing_beta = headers
        .iter()
        .find(|(key, _)| key.eq_ignore_ascii_case("anthropic-beta"))
        .map(|(_, value)| value.as_str())
        .unwrap_or_default();
    let base_beta = if incoming_beta.is_empty() {
        existing_beta
    } else {
        incoming_beta
    };
    let filtered_beta = filter_account_beta_tokens(base_beta, account);
    let beta = order_context_1m_after_oauth(merge_anthropic_beta(
        COUNT_TOKENS_BETA_TOKENS,
        &filtered_beta,
    ));
    let beta = ensure_beta_token(beta, COUNT_TOKENS_BETA_TOKEN);

    headers.retain(|key, _| !key.eq_ignore_ascii_case("anthropic-beta"));
    headers.insert("anthropic-beta".into(), beta);
}

pub(super) fn ensure_beta_token(beta: String, token: &str) -> String {
    if beta.split(',').map(str::trim).any(|item| item == token) {
        return beta;
    }
    if beta.trim().is_empty() {
        token.to_string()
    } else {
        format!("{},{}", beta, token)
    }
}

pub(super) fn anthropic_error_body(error_type: &str, message: &str) -> serde_json::Value {
    serde_json::json!({
        "type": "error",
        "error": {
            "type": error_type,
            "message": message,
        },
    })
}

pub(super) fn anthropic_error_response(status: StatusCode, error_type: &str, message: &str) -> Response {
    (
        status,
        axum::Json(anthropic_error_body(error_type, message)),
    )
        .into_response()
}

/// 将压缩请求的原始读体错误区分为大小超限或无效正文。
/// @param error Axum 有界读体返回的错误，不检查不稳定的库错误字符串。
/// @return 大小限制返回 TooLarge，其它读取失败返回 InvalidBody。
pub(super) fn compressed_body_read_error(error: &AxumError) -> RequestBodyCodecError {
    if error
        .source()
        .is_some_and(|source| source.is::<LengthLimitError>())
    {
        RequestBodyCodecError::TooLarge
    } else {
        RequestBodyCodecError::InvalidBody
    }
}

/// 生成不会泄露原始编码声明、正文或库内部细节的 Anthropic 错误。
/// @param error 请求编解码模块的稳定错误分类。
/// @return 对应 400、413、415 或 500 的可解析错误响应。
pub(super) fn request_body_codec_error_response(error: RequestBodyCodecError) -> Response {
    diagnostics::error_stage("request_body_codec");
    let (status, error_type, message) = match error {
        RequestBodyCodecError::InvalidEncoding => (
            StatusCode::BAD_REQUEST,
            "invalid_request_error",
            "Content-Encoding 声明无效，最多支持 32 个列表片段",
        ),
        RequestBodyCodecError::UnsupportedEncoding => (
            StatusCode::UNSUPPORTED_MEDIA_TYPE,
            "invalid_request_error",
            "不支持请求的 Content-Encoding，最多支持 4 层 gzip、x-gzip、deflate、br 或 zstd",
        ),
        RequestBodyCodecError::TooLarge => (
            StatusCode::PAYLOAD_TOO_LARGE,
            "invalid_request_error",
            "压缩请求原始正文或任一解码层超过 100 MiB",
        ),
        RequestBodyCodecError::InvalidBody => (
            StatusCode::BAD_REQUEST,
            "invalid_request_error",
            "请求正文无法在支持范围内完整解码（标准 br，zstd 窗口最大 16 MiB）",
        ),
        RequestBodyCodecError::Internal => (
            StatusCode::INTERNAL_SERVER_ERROR,
            "api_error",
            "请求正文编解码失败",
        ),
    };
    anthropic_error_response(status, error_type, message)
}

/// 用本次实际传输表示重建编码头，长度交给 transport 根据最终字节生成。
/// @param headers 业务改写后的头，可能包含其它大小写形式的旧传输声明。
/// @param request_encoding 入站冻结的有效编码链。
/// @return 无旧长度或传输编码、且最多有一个 Content-Encoding 的头副本。
pub(super) fn request_headers_for_encoding(
    headers: &HashMap<String, String>,
    request_encoding: &RequestBodyEncoding,
) -> HashMap<String, String> {
    let mut headers = headers.clone();
    headers.retain(|name, _| {
        !name.eq_ignore_ascii_case(CONTENT_LENGTH.as_str())
            && !name.eq_ignore_ascii_case(TRANSFER_ENCODING.as_str())
            && !name.eq_ignore_ascii_case(CONTENT_ENCODING.as_str())
    });
    if let Some(encoding) = request_encoding.content_encoding() {
        headers.insert("Content-Encoding".into(), encoding);
    }
    headers
}

pub(super) fn count_tokens_app_error_response(err: AppError) -> Response {
    match err {
        e @ (AppError::AdmissionLimited { .. }
        | AppError::TuiProviderBackoff { .. }
        | AppError::TuiSubagentCapacity
        | AppError::TuiSubagentAmbiguous
        | AppError::TuiInput { .. }) => e.into_response(),
        AppError::SchedulingConflict => anthropic_error_response(
            StatusCode::SERVICE_UNAVAILABLE,
            "api_error",
            "会话绑定已更新，请重试",
        ),
        AppError::BadRequest(message) => {
            anthropic_error_response(StatusCode::BAD_REQUEST, "invalid_request_error", &message)
        }
        AppError::Conflict(message)
        | AppError::TuiReceiptCompleted(message)
        | AppError::TuiReceiptChanged(message) => {
            anthropic_error_response(StatusCode::CONFLICT, "api_error", &message)
        }
        error @ AppError::AgyTuiSession { .. } => {
            anthropic_error_response(StatusCode::CONFLICT, "api_error", &error.to_string())
        }
        AppError::AgyInput { message, .. } => {
            anthropic_error_response(StatusCode::BAD_REQUEST, "invalid_request_error", message)
        }
        err @ AppError::TuiInputUnsupported => anthropic_error_response(
            StatusCode::UNPROCESSABLE_ENTITY,
            "invalid_request_error",
            &err.to_string(),
        ),
        AppError::Unauthorized => anthropic_error_response(
            StatusCode::UNAUTHORIZED,
            "authentication_error",
            "unauthorized",
        ),
        AppError::TooManyRequests(message) => {
            anthropic_error_response(StatusCode::TOO_MANY_REQUESTS, "rate_limit_error", &message)
        }
        error @ AppError::AgyUpstreamQuota => anthropic_error_response(
            StatusCode::TOO_MANY_REQUESTS,
            "rate_limit_error",
            &error.to_string(),
        ),
        error @ AppError::AgyControl(status) | error @ AppError::AgyProvider { status, .. } => {
            anthropic_error_response(status, "upstream_error", &error.to_string())
        }
        error @ (AppError::AgyToolTurnFailed | AppError::AgyAttachmentStalled) => {
            anthropic_error_response(
                StatusCode::BAD_GATEWAY,
                "upstream_error",
                &error.to_string(),
            )
        }
        error @ AppError::AgyToolResponseExpired => {
            anthropic_error_response(StatusCode::GONE, "api_error", &error.to_string())
        }
        error @ (AppError::AgyCredentialRefreshFailed
        | AppError::AgyCredentialRefreshTimeout
        | AppError::AgyToolTurnMissing) => anthropic_error_response(
            StatusCode::SERVICE_UNAVAILABLE,
            "overloaded_error",
            &error.to_string(),
        ),
        error @ AppError::AgyToolContinuationTerminal { .. } => {
            anthropic_error_response(StatusCode::CONFLICT, "api_error", &error.to_string())
        }
        AppError::BadGateway(_) => anthropic_error_response(
            StatusCode::BAD_GATEWAY,
            "upstream_error",
            "Upstream request failed",
        ),
        AppError::ServiceUnavailable(_)
        | AppError::TuiSenderUnavailable(_)
        | AppError::AgyToolReplayUnavailable => anthropic_error_response(
            StatusCode::SERVICE_UNAVAILABLE,
            "api_error",
            "Service temporarily unavailable",
        ),
        AppError::PermanentCredential(_) => anthropic_error_response(
            StatusCode::SERVICE_UNAVAILABLE,
            "api_error",
            "Service temporarily unavailable",
        ),
        AppError::NotFound => {
            anthropic_error_response(StatusCode::NOT_FOUND, "not_found_error", "not found")
        }
        AppError::Internal(detail) => {
            warn!("count_tokens internal error: {}", detail);
            anthropic_error_response(
                StatusCode::INTERNAL_SERVER_ERROR,
                "api_error",
                "internal error",
            )
        }
    }
}
