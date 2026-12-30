//! 错误映射、鉴权、模型列表、PDF 能力门禁、帧聚合与账号自动禁用。

use super::*;

pub(super) fn invalid(message: &str) -> AppError {
    AppError::BadRequest(message.into())
}

pub(super) const AGY_TUI_HISTORY_MISMATCH: &str = "AGY_TUI_HISTORY_MISMATCH";
pub(super) const AGY_TUI_SESSION_MODEL_CHANGED: &str = "AGY_TUI_SESSION_MODEL_CHANGED";

pub(super) fn gemini_error(error: AppError) -> Response {
    let (status, body) = gemini_error_body(error);
    (status, Json(body)).into_response()
}

/// 普通响应与 SSE 错误帧使用同一个公开错误合同。@param error 已分类错误。@return HTTP 状态及安全正文。
pub(super) fn gemini_error_body(error: AppError) -> (StatusCode, Value) {
    if let AppError::AgyTuiSession { reason, .. } = &error {
        return (
            StatusCode::CONFLICT,
            json!({"error": {
                "code":409,"status":"ABORTED","message":error.to_string(),
                "details":[{"@type":"type.googleapis.com/google.rpc.ErrorInfo",
                    "reason":reason,"domain":"flower2api"}]
            }}),
        );
    }
    if let AppError::AgyToolContinuationTerminal { request_id, reason } = &error {
        return (
            StatusCode::CONFLICT,
            json!({"error": {
                "code":409,"status":"ABORTED","message":error.to_string(),
                "details":[{"@type":"type.googleapis.com/google.rpc.ErrorInfo",
                    "reason":"AGY_TOOL_CONTINUATION_TERMINAL","domain":"flower2api",
                    "metadata":{"request_id":request_id,"detail":reason}}]
            }}),
        );
    }
    if let AppError::AgyInput {
        reason,
        message,
        field,
    } = &error
    {
        let message = match field {
            Some(field) => format!("{message}（{field}，{reason}）"),
            None => format!("{message}（{reason}）"),
        };
        let mut details = vec![json!({"@type":"type.googleapis.com/google.rpc.ErrorInfo",
            "reason":reason,"domain":"flower2api"})];
        if let Some(field) = field {
            details.push(json!({"@type":"type.googleapis.com/google.rpc.BadRequest",
                "fieldViolations":[{"field":field,"description":message}]}));
        }
        return (
            StatusCode::BAD_REQUEST,
            json!({"error":{"code":400,"status":"INVALID_ARGUMENT","message":message,"details":details}}),
        );
    }
    let (code, status, message) = match error {
        AppError::Unauthorized => (
            StatusCode::UNAUTHORIZED,
            "UNAUTHENTICATED",
            "API令牌无效".to_string(),
        ),
        AppError::BadRequest(message) => (StatusCode::BAD_REQUEST, "INVALID_ARGUMENT", message),
        AppError::Conflict(message) => (StatusCode::CONFLICT, "ABORTED", message),
        AppError::BadGateway(message) => (StatusCode::BAD_GATEWAY, "UNAVAILABLE", message),
        AppError::NotFound => (
            StatusCode::NOT_FOUND,
            "NOT_FOUND",
            "模型不存在。请通过 GET /v1beta/models 查看可用模型".into(),
        ),
        AppError::TooManyRequests(_) | AppError::AdmissionLimited { .. } => (
            StatusCode::TOO_MANY_REQUESTS,
            "RESOURCE_EXHAUSTED",
            "账号当前容量不足".into(),
        ),
        error @ AppError::AgyUpstreamQuota => (
            StatusCode::TOO_MANY_REQUESTS,
            "RESOURCE_EXHAUSTED",
            error.to_string(),
        ),
        error @ (AppError::AgyToolTurnFailed | AppError::AgyAttachmentStalled) => {
            (StatusCode::BAD_GATEWAY, "UNAVAILABLE", error.to_string())
        }
        error @ AppError::AgyToolReplayUnavailable => (
            StatusCode::SERVICE_UNAVAILABLE,
            "UNAVAILABLE",
            error.to_string(),
        ),
        error @ (AppError::AgyCredentialRefreshFailed | AppError::AgyCredentialRefreshTimeout) => (
            StatusCode::SERVICE_UNAVAILABLE,
            "UNAVAILABLE",
            error.to_string(),
        ),
        error @ AppError::AgyToolResponseExpired => {
            (StatusCode::GONE, "FAILED_PRECONDITION", error.to_string())
        }
        AppError::AgyProvider { status, canonical, message } => (status, canonical, message),
        error @ AppError::AgyControl(code) => {
            let status = match code {
                StatusCode::BAD_REQUEST => "INVALID_ARGUMENT",
                StatusCode::UNAUTHORIZED => "UNAUTHENTICATED",
                StatusCode::FORBIDDEN => "PERMISSION_DENIED",
                StatusCode::NOT_FOUND => "NOT_FOUND",
                StatusCode::CONFLICT => "ABORTED",
                StatusCode::PRECONDITION_FAILED => "FAILED_PRECONDITION",
                StatusCode::PAYLOAD_TOO_LARGE | StatusCode::TOO_MANY_REQUESTS => {
                    "RESOURCE_EXHAUSTED"
                }
                StatusCode::NOT_IMPLEMENTED => "UNIMPLEMENTED",
                StatusCode::BAD_GATEWAY | StatusCode::SERVICE_UNAVAILABLE => "UNAVAILABLE",
                StatusCode::GATEWAY_TIMEOUT => "DEADLINE_EXCEEDED",
                code if code.is_server_error() => "INTERNAL",
                _ => "UNKNOWN",
            };
            (code, status, error.to_string())
        }
        AppError::ServiceUnavailable(message)
            if message == AGY_PDF_CAPABILITY_UNAVAILABLE_MESSAGE
                || message == AGY_PDF_RENDERER_UNAVAILABLE_MESSAGE =>
        {
            (StatusCode::SERVICE_UNAVAILABLE, "UNAVAILABLE", message)
        }
        _ => (
            StatusCode::SERVICE_UNAVAILABLE,
            "UNAVAILABLE",
            "AGY请求失败，请查询原请求状态".into(),
        ),
    };
    (
        code,
        json!({"error":{"code":code.as_u16(),"status":status,"message":message}}),
    )
}

/// 仅在Gemini入口解析四种令牌来源，拒绝冲突和重复查询密钥。@param headers 原头。@param query 原查询。@return 唯一密钥。
pub fn api_key(headers: &HeaderMap, query: Option<&str>) -> Result<String, AppError> {
    let mut keys = Vec::new();
    for name in ["x-api-key", "x-goog-api-key", "authorization"] {
        for value in headers.get_all(name) {
            let value = value.to_str().map_err(|_| AppError::Unauthorized)?;
            let key = if name == "authorization" {
                value
                    .strip_prefix("Bearer ")
                    .ok_or(AppError::Unauthorized)?
            } else {
                value
            };
            if key.is_empty() {
                return Err(AppError::Unauthorized);
            }
            keys.push(key.to_string());
        }
    }
    let query: Vec<(String, String)> =
        reqwest::Url::parse(&format!("http://local/?{}", query.unwrap_or_default()))
            .map_err(|_| invalid("查询参数无效"))?
            .query_pairs()
            .map(|(key, value)| (key.into_owned(), value.into_owned()))
            .collect();
    let query_keys: Vec<_> = query.iter().filter(|(key, _)| key == "key").collect();
    if query_keys.len() > 1 {
        return Err(AppError::Unauthorized);
    }
    for (_, value) in query_keys {
        keys.push(value.clone());
    }
    let key = keys
        .first()
        .filter(|key| !key.is_empty())
        .ok_or(AppError::Unauthorized)?;
    if keys.iter().any(|value| value != key) {
        return Err(AppError::Unauthorized);
    }
    Ok(key.clone())
}

pub(super) async fn authenticate(
    state: &AppState,
    headers: &HeaderMap,
    query: Option<&str>,
) -> Result<ApiToken, AppError> {
    let key = api_key(headers, query)?;
    let token = state
        .token_store
        .get_by_token(&key)
        .await?
        .ok_or(AppError::Unauthorized)?;
    if token.status != ApiTokenStatus::Active {
        return Err(AppError::Unauthorized);
    }
    Ok(token)
}

/// 按当前令牌可见的真实目录聚合 Gemini 档位。@param state 应用。@param request 原请求。@return 可请求的模型目录。
pub async fn models(State(state): State<AppState>, request: Request) -> Response {
    let (parts, _) = request.into_parts();
    let result = async {
        let token = authenticate(&state, &parts.headers, parts.uri.query()).await?;
        let accounts = state
            .account_svc
            .agy_candidates(&token, &[], &BTreeSet::new())
            .await?;
        let mut names = BTreeSet::new();
        for (_, account) in &accounts {
            if let Some(mapping) = account.usage_data["capabilities"]["model_mappings"].as_object()
            {
                for name in mapping.keys() {
                    if AccountService::agy_model(account, name).is_some() {
                        names.insert(gemini_variant_base(name).unwrap_or(name));
                    }
                }
            }
        }
        let models: Vec<_> = names
            .into_iter()
            .map(|name| {
                json!({
                    "name": format!("models/{name}"),
                    "displayName": name,
                    "version": AGY_REQUEST_VERSION,
                    "supportedGenerationMethods": ["generateContent", "streamGenerateContent"],
                })
            })
            .collect();
        Ok::<_, AppError>(Json(json!({"models": models})).into_response())
    }
    .await;
    result.unwrap_or_else(gemini_error)
}

pub(super) const GEMINI_DEFAULT_TIERS: [&str; 5] = ["high", "medium", "low", "tiered", "xhigh"];

pub(super) fn gemini_has_tier(model: &str) -> bool {
    model
        .rsplit_once('-')
        .is_some_and(|(_, tail)| GEMINI_DEFAULT_TIERS.contains(&tail))
}

pub(super) fn gemini_variant_base(model: &str) -> Option<&str> {
    let (base, tier) = model.rsplit_once('-')?;
    let name = base.strip_prefix("gemini-")?;
    // 只公开选号时能够还原的基础名称，避免合并已经带档位的名称。
    (!name.is_empty() && GEMINI_DEFAULT_TIERS.contains(&tier) && !gemini_has_tier(base))
        .then_some(base)
}

pub(super) fn gemini_thinking_level_tier(level: &str) -> Option<&'static str> {
    match level.to_ascii_lowercase().as_str() {
        "minimal" | "low" => Some("low"),
        "medium" => Some("medium"),
        "high" => Some("high"),
        "xhigh" => Some("xhigh"),
        _ => None,
    }
}

pub(super) fn gemini_thinking_budget_tier(budget: i64) -> Option<&'static str> {
    // 沿用 Sub2API 的预算区间，只选择档位，原生执行仍由目录型号决定。
    match budget {
        -1 | 8193.. => Some("high"),
        0..=1024 => Some("low"),
        1025..=8192 => Some("medium"),
        _ => None,
    }
}

pub(super) fn gemini_thinking_tier(config: &Value) -> Result<Option<&'static str>, AppError> {
    let config = config
        .as_object()
        .ok_or_else(|| invalid("Gemini thinkingConfig 必须为对象"))?;
    if config.keys().any(|key| {
        !matches!(
            key.as_str(),
            "thinkingLevel" | "thinkingBudget" | "includeThoughts"
        )
    }) || config
        .get("includeThoughts")
        .is_some_and(|value| !value.is_boolean())
    {
        return Err(invalid("Gemini thinkingConfig 包含无效字段"));
    }
    let level = config
        .get("thinkingLevel")
        .map(|value| {
            value
                .as_str()
                .and_then(gemini_thinking_level_tier)
                .ok_or_else(|| invalid("Gemini thinkingLevel 无效"))
        })
        .transpose()?;
    let budget_tier = config
        .get("thinkingBudget")
        .map(|value| {
            value
                .as_i64()
                .and_then(gemini_thinking_budget_tier)
                .ok_or_else(|| invalid("Gemini thinkingBudget 无效"))
        })
        .transpose()?;
    Ok(level.or(budget_tier))
}

pub(super) fn gemini_model_names(model: &str, tier: Option<&str>) -> Vec<String> {
    if !model.starts_with("gemini-") || gemini_has_tier(model) {
        return vec![model.to_string()];
    }
    if let Some(tier) = tier {
        return vec![format!("{model}-{tier}"), model.to_string()];
    }
    // 未指定档位时优先实际存在的同名型号，再按默认顺序找变体。
    let mut names = vec![model.to_string()];
    names.extend(
        GEMINI_DEFAULT_TIERS
            .iter()
            .map(|tier| format!("{model}-{tier}")),
    );
    names
}

/// 核验后需要自动停用 AGY 账号时的停用原因、卡片展示文案与可选白名单验证链接。
pub(super) struct AgyAutoDisable {
    pub(super) disable_reason: &'static str,
    pub(super) eligibility_error: &'static str,
    pub(super) validation_url: Option<String>,
}

/// 判断 403 原厂错误日志是否属于 Google 服务条款封禁。
/// @param cli_error_log 诊断事件携带的原厂 CLI 错误日志片段。
/// @return 命中 Google 服务条款停用特征时为真。
pub(super) fn is_agy_tos_violation(cli_error_log: Option<&str>) -> bool {
    cli_error_log.is_some_and(|log| {
        let lower = log.to_ascii_lowercase();
        lower.contains("violation of terms of service")
            && (lower.contains("disabled") || lower.contains("suspended"))
    })
}

/// 从已核对归属的 V2 私有事件中提取可触发 AGY 账号自动停用的原因与卡片提示。
/// @param event 发送器回报的事件信封。
/// @param attempt_id 当前尝试 ID。
/// @param account_id 当前账号 ID。
/// @param location 当前核验的执行环境位置。
/// @param credential_generation 当前请求冻结的凭据代次。
/// @return 需要自动暂停时的停用决策，不满足条件时返回 None。
pub(super) fn agy_auto_disable_reason(
    event: &Value,
    attempt_id: &str,
    account_id: i64,
    location: Option<&ExecutionLocation>,
    credential_generation: i64,
) -> Option<AgyAutoDisable> {
    if event["request_id"] != attempt_id
        || event["account_id"].as_i64() != Some(account_id)
        || event["credential_generation"].as_i64() != Some(credential_generation)
        || !event_environment_matches(event, location)
        || tui_adapter_revision(event).is_none()
    {
        return None;
    }
    let report = match event["type"].as_str() {
        Some("job_finalized") => &event["tui_diagnostic"],
        Some("native_event")
            if matches!(
                event["event"]["type"].as_str(),
                Some("error" | "cancelled")
            ) =>
        {
            &event["event"]["tui_diagnostic"]
        }
        _ => return None,
    };
    let validation_url =
        AccountService::sanitize_agy_validation_url(report["validation_url"].as_str());
    match tui_error_code(report) {
        Some("account_verification_required") => Some(AgyAutoDisable {
            disable_reason: "账号需完成 Google 验证",
            eligibility_error: AGY_ELIGIBILITY_ERROR_MESSAGE,
            validation_url,
        }),
        Some("account_ineligible") => Some(AgyAutoDisable {
            disable_reason: "账号无 Antigravity 使用资格",
            eligibility_error: AGY_INELIGIBLE_ERROR_MESSAGE,
            validation_url,
        }),
        // 上游 403 且附带 Google 账号验证链接属于账号验证拦截。
        Some("provider_permission")
            if report["provider_http_status"].as_u64() == Some(403)
                && validation_url.is_some() =>
        {
            Some(AgyAutoDisable {
                disable_reason: "账号需完成 Google 验证",
                eligibility_error: AGY_ELIGIBILITY_ERROR_MESSAGE,
                validation_url,
            })
        }
        // 上游 403 且明确返回 Google 服务条款停用错误，自动停用并在账号卡片持久化提示。
        Some("provider_permission")
            if report["provider_http_status"].as_u64() == Some(403)
                && is_agy_tos_violation(report["cli_error_log"].as_str()) =>
        {
            Some(AgyAutoDisable {
                disable_reason: "账号违反 Google 服务条款已被停用",
                eligibility_error: AGY_TOS_DISABLED_ERROR_MESSAGE,
                validation_url: None,
            })
        }
        _ => None,
    }
}

/// 若事件携带经核验的 AGY 账号验证、资格或服务条款封禁诊断，则按当前凭据代次自动暂停账号并落盘卡片提示。
/// @param account_service 账号服务。
/// @param event 发送器回报的事件信封。
/// @param attempt_id 当前尝试 ID。
/// @param account_id 当前账号 ID。
/// @param location 当前核验的执行环境位置。
/// @param credential_generation 当前请求冻结的凭据代次。
/// @return 本次是否实际触发了停用。
pub(super) async fn maybe_disable_agy_account(
    account_service: &AccountService,
    event: &Value,
    attempt_id: &str,
    account_id: i64,
    location: Option<&ExecutionLocation>,
    credential_generation: i64,
) -> bool {
    let Some(decision) = agy_auto_disable_reason(
        event,
        attempt_id,
        account_id,
        location,
        credential_generation,
    ) else {
        return false;
    };
    match account_service
        .disable_agy_account_if_current_generation(
            account_id,
            credential_generation,
            decision.disable_reason,
        )
        .await
    {
        Ok(disabled) => {
            // 停用生效后持久化固定安全提示与可选白名单验证链接，便于管理员在账号卡片直接排查。
            if disabled {
                if let Err(error) = account_service
                    .record_agy_eligibility_if_current_generation(
                        account_id,
                        credential_generation,
                        decision.eligibility_error,
                        decision.validation_url.as_deref(),
                    )
                    .await
                {
                    tracing::warn!(
                        account_id,
                        credential_generation,
                        %error,
                        "AGY 账号资格或条款停用提示持久化写入失败"
                    );
                }
            }
            disabled
        }
        Err(error) => {
            tracing::warn!(
                account_id,
                credential_generation,
                reason = decision.disable_reason,
                %error,
                "AGY 账号自动暂停写入失败"
            );
            false
        }
    }
}

pub(super) fn agy_tui_session_error(code: &str, text_timeout_replay: bool) -> Option<AppError> {
    let (reason, message) = match code {
        "agy_tui_turn_cancelled" => (
            "AGY_TUI_TURN_CANCELLED",
            "原轮已取消。请在当前会话提交新的问题。发起同文新轮时请使用新的客户端会话标识。",
        ),
        "agy_tui_session_uncertain" if text_timeout_replay => (
            "AGY_TUI_SESSION_UNCERTAIN",
            "原模型提交状态待核对。请保留原请求编号，并在当前会话发一条新消息，例如「继续」。",
        ),
        "agy_tui_session_uncertain" => (
            "AGY_TUI_SESSION_UNCERTAIN",
            "原模型提交状态待核对。请保留原请求编号。确需继续时，请使用新的客户端会话标识提交明确的新问题。",
        ),
        "agy_tui_session_busy" => (
            "AGY_TUI_SESSION_BUSY",
            "本会话的上一轮正在运行或收口。请等待原轮结束后提交新问题。",
        ),
        "agy_tui_session_model_changed" => (
            AGY_TUI_SESSION_MODEL_CHANGED,
            "本会话已绑定模型。请使用原模型继续，或换用新的客户端会话标识。",
        ),
        _ => return None,
    };
    Some(AppError::AgyTuiSession { reason, message })
}

pub(super) fn observe_agy_rejection(observer: Option<&mut AgyAttemptTrace>, error: &AppError) {
    if let Some(observer) = observer {
        match error {
            AppError::AgyInput { .. } => observer.input_rejected(error),
            AppError::AgyAttachmentStalled => {
                observer.finish("local_rejected", Some("attach_images"))
            }
            AppError::AgyTuiSession { .. } => {
                observer.finish("local_rejected", Some("agy_tui_session"))
            }
            _ => observer.finish("local_rejected", Some("agy_runtime")),
        }
    }
}

/// 判断执行端错误码是否属于工具或流执行回执失配，供热续轮在送达前确认物理收口后转入历史分叉自愈。
/// @param code 私有分类和可选字段。@return 属于原生工具或流回执失配分类时为真。
pub(super) fn is_agy_tui_native_tool_mismatch(code: &str) -> bool {
    let kind = code.split_once(':').map_or(code, |(kind, _)| kind);
    matches!(
        kind,
        "agy_tui_native_tool_mismatch" | "agy_tui_stream_mismatch" | "invalid_caller_arguments"
    )
}

pub(super) const AGY_PDF_CAPABILITY_UNAVAILABLE_MESSAGE: &str =
    "当前账号镜像或已选内核尚未支持 PDF 渲染，请升级账号镜像并切换至新版 V2 内核后重试";
pub(super) const AGY_PDF_RENDERER_UNAVAILABLE_MESSAGE: &str =
    "当前账号运行镜像未安装 PDF 渲染依赖，请升级账号镜像后重试";

/// 在派发给发送器前核对 PDF 渲染能力位，防止旧镜像或旧钉选内核将工具回包 PDF 当裸 base64 透传。
/// @param media 请求采集到的媒体类型集合。@param transport 本次冻结的发送通道。@return 满足能力返回 Ok，否则返回 503。
pub(super) fn ensure_agy_pdf_render_capability(
    media: &BTreeSet<&str>,
    transport: &PreparedTransport,
) -> Result<(), AppError> {
    if media.contains("application/pdf") && !transport.supports_agy_pdf_render() {
        return Err(AppError::ServiceUnavailable(
            AGY_PDF_CAPABILITY_UNAVAILABLE_MESSAGE.into(),
        ));
    }
    Ok(())
}

/// 判断错误是否为运行镜像缺少 PDF 渲染依赖，避免热工具续轮对其误等停放关闭信号。
/// @param error 待检查的应用错误。@return 是否为 PDF 渲染器缺失错误。
pub(super) fn is_pdf_renderer_unavailable(error: &AppError) -> bool {
    matches!(error, AppError::ServiceUnavailable(message) if message == AGY_PDF_RENDERER_UNAVAILABLE_MESSAGE)
}

/// 投影受信发送器的输入错误。@param code 私有分类和字段。@return 允许公开的错误。
pub(crate) fn agy_input_rejection(code: &str) -> AppError {
    let (kind, field) = code.split_once(':').map_or((code, ""), |parts| parts);
    if kind == "agy_pdf_renderer_unavailable" {
        return AppError::ServiceUnavailable(AGY_PDF_RENDERER_UNAVAILABLE_MESSAGE.into());
    }
    if let Some(error) = agy_tui_session_error(kind, false) {
        return error;
    }
    if tui_history_conflict(kind) {
        return AppError::AgyTuiSession {
            reason: AGY_TUI_HISTORY_MISMATCH,
            message: "AGY 原会话历史与本次请求不一致，请稍后重试",
        };
    }
    let (reason, message) = match kind {
        "tool_continuation_identity"
        | "tool_continuation_already_claimed"
        | "request_already_registered" => {
            return AppError::Conflict("AGY 原批次的提交或绑定待核对，请稍后重试".into());
        }
        "agy_tui_native_tool_mismatch" | "agy_tui_stream_mismatch" | "invalid_caller_arguments" => {
            return AppError::BadGateway("AGY 原生工具执行回执待核对，请稍后重试".into());
        }
        "agy_tui_history_reader_required" => (
            "AGY_HISTORY_READER_REQUIRED",
            "完整历史超过单次终端输入容量，需要启用历史读页",
        ),
        "agy_max_output_tokens_unsupported" => (
            "AGY_MAX_OUTPUT_TOKENS_UNSUPPORTED",
            "当前 AGY 1.5.20 候选无法向原生模型传递调用方的输出上限",
        ),
        "unsupported_gemini_field"
        | "unsupported_gemini_tool_mode"
        | "unsupported_gemini_output_modality"
        | "unsupported_gemini_generation_parameter"
        | "agy_tui_input_unsupported"
        | "invalid_gemini_object"
        | "invalid_gemini_content"
        | "invalid_gemini_part"
        | "invalid_gemini_thought"
        | "invalid_user_thought"
        | "invalid_gemini_thought_signature"
        | "invalid_gemini_max_output_tokens"
        | "invalid_gemini_stop_sequences"
        | "invalid_gemini_safety_settings"
        | "invalid_gemini_tools"
        | "invalid_function_declarations"
        | "conflicting_function_schema"
        | "invalid_system_parts"
        | "unsupported_system_role"
        | "unsupported_gemini_last_role"
        | "invalid_schema_properties"
        | "invalid_tool_name"
        | "invalid_tool_schema"
        | "invalid_schema"
        | "unsupported_tool_schema" => ("AGY_UNSUPPORTED_INPUT", "AGY 请求字段的结构或取值无效"),
        "invalid_gemini_contents" => ("AGY_UNSUPPORTED_INPUT", "当前 AGY 内核需要一条可提交的消息"),
        "agy_tui_terminal_text_unsupported" => ("AGY_INVALID_TERMINAL_TEXT", "本轮正文包含终端控制字符"),
        "invalid_gemini_media" => ("AGY_INVALID_MEDIA", "内嵌媒体的结构或数据无效"),
        "unsupported_gemini_media_type" => {
            ("AGY_UNSUPPORTED_MEDIA_TYPE", "AGY 入口不支持该媒体类型")
        }
        "gif_conversion_limit" => (
            "AGY_GIF_CONVERSION_LIMIT",
            "GIF 抽帧超过帧数、像素或请求大小上限",
        ),
        "pdf_conversion_limit" => (
            "AGY_PDF_CONVERSION_LIMIT",
            "PDF 转换超过文档数、页数或输出大小上限",
        ),
        "media_too_large" => (
            "AGY_MEDIA_TOO_LARGE",
            "内嵌媒体体积超过上游单文件上限",
        ),
        "invalid_gemini_png" => ("AGY_INVALID_PNG", "内嵌 PNG 的结构或数据无效"),
        "unsupported_gemini_image_type" => {
            ("AGY_UNSUPPORTED_IMAGE_TYPE", "AGY 内嵌图片仅支持 image/png")
        }
        "ambiguous_or_unknown_function_response"
        | "missing_function_response"
        | "invalid_gemini_function_response_order"
        | "invalid_function_response"
        | "invalid_function_response_schema"
        | "invalid_function_response_value"
        | "invalid_history_tool_record"
        | "invalid_history_tool_parts"
        | "invalid_gemini_function_call"
        | "invalid_gemini_function_call_order" => {
            ("AGY_TOOL_RESULT_MISMATCH", "工具调用和回填结果无法对应")
        }
        _ => return AppError::ServiceUnavailable("AGY 运行时未能处理本次请求，请稍后重试".into()),
    };
    AppError::AgyInput { reason, message, field: public_input_field(kind, field) }
}

pub(super) fn public_input_field(kind: &str, field: &str) -> Option<String> {
    // 私有异常可能含调用方自定义字段，公开路径仅投影固定前缀和数组位置。
    let content_field = field.strip_prefix("/body/contents/").and_then(|rest| {
        let mut parts = rest.split('/');
        let index = parts.next()?.parse::<usize>().ok()?;
        let mut field = format!("contents[{index}]");
        if parts.next() == Some("parts") {
            let part = parts.next()?.parse::<usize>().ok()?;
            field.push_str(&format!(".parts[{part}]"));
            if let Some(
                key @ ("inlineData" | "inline_data" | "fileData" | "functionCall" | "functionResponse"),
            ) = parts.next()
            {
                field.push('.');
                field.push_str(key);
                if key == "functionResponse" {
                    // 仅投影标准附件嵌套路径，不透出业务结果自定义键名。
                    match (parts.next(), parts.next(), parts.next(), parts.next()) {
                        (
                            Some("parts"),
                            Some(nested),
                            Some(nested_key @ ("inlineData" | "inline_data")),
                            _,
                        ) => {
                            if let Ok(nested) = nested.parse::<usize>() {
                                field.push_str(&format!(".parts[{nested}].{nested_key}"));
                            }
                        }
                        (Some("response"), Some("result"), Some(result_index), Some("source")) => {
                            if let Ok(result_index) = result_index.parse::<usize>() {
                                field.push_str(&format!(".response.result[{result_index}].source"));
                            }
                        }
                        _ => {}
                    }
                }
            }
        }
        Some(field)
    });
    content_field.or_else(|| {
        let mut parts = field.strip_prefix("/body/").unwrap_or_default().split('/');
        let known = match parts.next().unwrap_or_default() {
            "generationConfig" => match parts.next() {
                Some(
                    key @ ("candidateCount"
                    | "enableEnhancedCivicAnswers"
                    | "frequencyPenalty"
                    | "imageConfig"
                    | "logprobs"
                    | "maxOutputTokens"
                    | "mediaResolution"
                    | "presencePenalty"
                    | "responseJsonSchema"
                    | "responseLogprobs"
                    | "responseMimeType"
                    | "responseModalities"
                    | "responseSchema"
                    | "seed"
                    | "speechConfig"
                    | "stopSequences"
                    | "temperature"
                    | "thinkingConfig"
                    | "thinking_config"
                    | "topK"
                    | "topP"),
                ) => {
                    return Some(format!("generationConfig.{key}"));
                }
                _ => "generationConfig",
            },
            "cachedContent" => "cachedContent",
            "labels" => "labels",
            "contents" => "contents",
            "requests" => "requests",
            "safetySettings" => "safetySettings",
            "systemInstruction" => {
                if let (Some("parts"), Some(index)) = (parts.next(), parts.next())
                    && let Ok(index) = index.parse::<usize>() {
                    return Some(format!("systemInstruction.parts[{index}]"));
                }
                "systemInstruction"
            }
            "toolConfig" => match (parts.next(), parts.next()) {
                (Some("functionCallingConfig"), Some(key @ ("mode" | "allowedFunctionNames"))) =>
                    return Some(format!("toolConfig.functionCallingConfig.{key}")),
                _ => "toolConfig",
            },
            "tools" => {
                if let (Some(group), Some("functionDeclarations"), Some(index)) = (parts.next(), parts.next(), parts.next())
                    && let (Ok(group), Ok(index)) = (group.parse::<usize>(), index.parse::<usize>()) {
                    let mut path = format!("tools[{group}].functionDeclarations[{index}]");
                    if let Some(key @ ("behavior" | "parameters" | "parametersJsonSchema")) = parts.next() {
                        path.push('.'); path.push_str(key);
                    }
                    return Some(path);
                }
                "tools"
            },
            _ => match kind {
                "invalid_gemini_max_output_tokens" | "agy_max_output_tokens_unsupported" => {
                    "generationConfig.maxOutputTokens"
                }
                "unsupported_gemini_output_modality" => "generationConfig.responseModalities",
                "invalid_gemini_safety_settings"
                | "unsupported_gemini_safety_settings"
                | "unsupported_partial_safety_settings" => "safetySettings",
                "unsupported_gemini_tool_mode" => "toolConfig.functionCallingConfig.mode",
                "invalid_system_parts" | "unsupported_system_role" => "systemInstruction",
                "invalid_gemini_tools" => "tools",
                "invalid_gemini_contents"
                | "invalid_gemini_thought_signature"
                | "unsupported_gemini_last_role" => "contents",
                _ => return None,
            },
        };
        Some(known.into())
    })
}

/// 从独立的模型错误帧提取公开分类。模型提供的自由文本及调试详情可能携带请求数据。
pub(super) fn provider_frame_error(frame: &Value) -> AppError {
    let invalid = || AppError::BadGateway("AGY 上游错误帧格式无效".into());
    if frame.get("candidates").is_some() || frame.get("usageMetadata").is_some() {
        return invalid();
    }
    let error = &frame["error"];
    let Some(status) = error["code"].as_u64()
        .and_then(|code| u16::try_from(code).ok())
        .and_then(|code| StatusCode::from_u16(code).ok())
        .filter(|code| code.is_client_error() || code.is_server_error())
    else { return invalid() };
    let canonical = match (status.as_u16(), error["status"].as_str()) {
        (400, Some("INVALID_ARGUMENT")) => "INVALID_ARGUMENT",
        (400 | 412, Some("FAILED_PRECONDITION")) => "FAILED_PRECONDITION",
        (400, Some("OUT_OF_RANGE")) => "OUT_OF_RANGE",
        (401, Some("UNAUTHENTICATED")) => "UNAUTHENTICATED",
        (403, Some("PERMISSION_DENIED")) => "PERMISSION_DENIED",
        (404, Some("NOT_FOUND")) => "NOT_FOUND",
        (409, Some("ABORTED")) => "ABORTED",
        (409, Some("ALREADY_EXISTS")) => "ALREADY_EXISTS",
        (429, Some("RESOURCE_EXHAUSTED")) => "RESOURCE_EXHAUSTED",
        (499, Some("CANCELLED")) => "CANCELLED",
        (500, Some("INTERNAL")) => "INTERNAL",
        (500, Some("UNKNOWN")) => "UNKNOWN",
        (500, Some("DATA_LOSS")) => "DATA_LOSS",
        (501, Some("UNIMPLEMENTED")) => "UNIMPLEMENTED",
        (502 | 503, Some("UNAVAILABLE")) => "UNAVAILABLE",
        (504, Some("DEADLINE_EXCEEDED")) => "DEADLINE_EXCEEDED",
        (400 | 422, _) => "INVALID_ARGUMENT",
        (403, _) => "PERMISSION_DENIED",
        (404, _) => "NOT_FOUND",
        (409, _) => "ABORTED",
        (413 | 429, _) => "RESOURCE_EXHAUSTED",
        (500, _) => "INTERNAL",
        (502 | 503, _) => "UNAVAILABLE",
        (504, _) => "DEADLINE_EXCEEDED",
        _ => "UNKNOWN",
    };
    let public_field = |path: &str| {
        // 复用本地字段投影，只有完整匹配的标准路径可以出现在公开错误中。
        let pointer = path.replace('.', "/").replace('[', "/").replace(']', "");
        let field = public_input_field("", &format!("/body/{pointer}"))?;
        (field == path).then_some(field)
    };
    let field = error["details"].as_array().into_iter().flatten()
        .filter(|item| item["@type"] == "type.googleapis.com/google.rpc.BadRequest")
        .flat_map(|item| item["fieldViolations"].as_array().into_iter().flatten())
        .filter_map(|violation| violation["field"].as_str().and_then(public_field))
        .next()
        .or_else(|| error["message"].as_str()?.strip_prefix("Invalid value at ").and_then(public_field));
    let message = match field {
        Some(field) => format!("AGY 上游返回 {canonical}（{field}）"),
        None => format!("AGY 上游返回 {canonical}"),
    };
    AppError::AgyProvider { status, canonical, message }
}

/// 只识别原生Google源帧的完整认证错误。@param frame 原始Gemini逻辑帧。@return 是否明确401认证失败。
pub fn verified_auth_failure(frame: &Value) -> bool {
    frame["error"]["code"] == 401
        && frame["error"]["status"] == "UNAUTHENTICATED"
        && frame.get("candidates").is_none()
        && frame.get("usageMetadata").is_none()
}

/// 按原候选顺序拼接响应Parts，终态与usage只采用原生字段。@param output 聚合对象。@param frame 原生帧。@return 合同校验结果。
pub fn aggregate(output: &mut Value, frame: Value) -> Result<(), AppError> {
    let invalid = |message: &str| AppError::BadGateway(message.into());
    if !frame.is_object() {
        return Err(invalid("Gemini响应必须为对象"));
    }
    if output.is_null() {
        *output = frame;
        return Ok(());
    }
    let target = output
        .as_object_mut()
        .ok_or_else(|| invalid("聚合状态无效"))?;
    for (key, value) in frame.as_object().ok_or_else(|| invalid("Gemini帧无效"))? {
        if key != "candidates" {
            target.insert(key.clone(), value.clone());
            continue;
        }
        let candidates = value.as_array().ok_or_else(|| invalid("Gemini候选无效"))?;
        let destination = target
            .entry("candidates")
            .or_insert(json!([]))
            .as_array_mut()
            .ok_or_else(|| invalid("候选状态无效"))?;
        for (index, candidate) in candidates.iter().enumerate() {
            if index >= destination.len() {
                destination.push(candidate.clone());
                continue;
            }
            let original = destination[index]
                .as_object_mut()
                .ok_or_else(|| invalid("候选无效"))?;
            for (key, value) in candidate.as_object().ok_or_else(|| invalid("候选无效"))? {
                if key == "content" {
                    let content = original
                        .entry("content")
                        .or_insert(json!({}))
                        .as_object_mut()
                        .ok_or_else(|| invalid("内容无效"))?;
                    for (key, value) in value.as_object().ok_or_else(|| invalid("内容无效"))? {
                        if key == "parts" {
                            content
                                .entry("parts")
                                .or_insert(json!([]))
                                .as_array_mut()
                                .ok_or_else(|| invalid("Parts无效"))?
                                .extend(
                                    value
                                        .as_array()
                                        .ok_or_else(|| invalid("Parts无效"))?
                                        .iter()
                                        .cloned(),
                                );
                        } else {
                            content.insert(key.clone(), value.clone());
                        }
                    }
                } else {
                    original.insert(key.clone(), value.clone());
                }
            }
        }
    }
    Ok(())
}
