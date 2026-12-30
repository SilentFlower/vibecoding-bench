//! Gemini / Messages 主请求入口、执行调度、重放与响应流封装。

use super::*;

/// 处理Gemini生成或SSE，许可保留到原生终态。@param state 应用。@param action 模型及动作。@param request 已限定路由。@return Gemini响应。
pub async fn generate(
    State(state): State<AppState>,
    Path(action): Path<String>,
    request: Request,
) -> Response {
    let token = match authenticate(&state, request.headers(), request.uri().query()).await {
        Ok(token) => token,
        Err(error) => return gemini_error(error),
    };
    let config = state.gateway_svc.request_diagnostics_config().await;
    CURRENT_LOG_MODE
        .scope(config.mode, async move {
            let trace = state
                .gateway_svc
                .diagnostics_store()
                .map(|store| TraceContext::for_protocol(store.clone(), "antigravity", "gemini"));
            if let Some(trace) = trace.as_ref() {
                trace.remember_ingress(
                    request.headers(),
                    &token.token,
                    config.full_rejected_ingress,
                );
            }
            let guard = trace
                .as_ref()
                .map(|trace| RequestTraceGuard::new(trace.clone()));
            let future =
                generate_inner(state, action, request, token, config.full_rejected_ingress);
            let result = if let Some(trace) = trace {
                CURRENT_TRACE.scope(trace, future).await
            } else {
                future.await
            };
            let response = match result {
                Ok(response) => response,
                Err(error) => {
                    if let Some(guard) = guard.as_ref() {
                        guard.error(&error);
                    }
                    gemini_error(error)
                }
            };
            if let Some(guard) = guard {
                guard.wrap(response)
            } else {
                response
            }
        })
        .await
}

/// 将 Gemini 入口合法的纯 `functionResponse` 工具结果条目归一化为 `role: "user"`：
/// - 兼容旧式客户端（含 `new-api`/部分 SDK）发送的 `role: "function"`；
/// - 兼容 AGY CLI（Go `google-genai-sdk`）紧跟在含 `functionCall` 的 `model` 轮之后发送的 `role: "model"` 纯 `functionResponse` 条目。
/// 仅当 `parts` 非空且全部为纯 `functionResponse` 对象时改写；无前置 `functionCall` 的孤立 `role: "model"` 或混杂分片保持原样交由后续 400 拒绝；
/// 不在此提前补齐缺省 `role`，以保留升级前存量省略 `role` 回执的 `legacy_prefix` 查找能力（新回执由 `BatchKey` 规范化 `prefix_key` 统一）。
/// @param body 已解析的入站 Gemini JSON 正文。@return 无。
pub(super) fn normalize_gemini_function_roles(body: &mut Value) {
    let Some(contents) = body.get_mut("contents").and_then(Value::as_array_mut) else {
        return;
    };
    let mut expecting_function_response = false;
    for content in contents {
        let Some(obj) = content.as_object_mut() else {
            expecting_function_response = false;
            continue;
        };
        let role = obj.get("role").and_then(Value::as_str);
        let all_function_responses = obj
            .get("parts")
            .and_then(Value::as_array)
            .is_some_and(|parts| {
                !parts.is_empty()
                    && parts.iter().all(|part| {
                        part.as_object().is_some_and(|fields| {
                            fields.len() == 1
                                && fields.get("functionResponse").is_some_and(Value::is_object)
                        })
                    })
            });
        // 允许纯 functionResponse 的 role="function" 或紧跟工具调用窗口内的 role="model" 归一为 "user"。
        if all_function_responses
            && (role == Some("function") || (role == Some("model") && expecting_function_response))
        {
            obj.insert("role".to_owned(), json!("user"));
            continue;
        }
        // 已是 user/缺省 role 的纯 functionResponse 行保持在工具结果窗口内，兼容并行结果拆分多条的场景。
        if all_function_responses && matches!(role, None | Some("user")) {
            continue;
        }
        // 仅当 model 轮含 functionCall 且不含 functionResponse 时，为后续条目开启工具结果归并窗口。
        expecting_function_response = role == Some("model")
            && obj
                .get("parts")
                .and_then(Value::as_array)
                .is_some_and(|parts| {
                    parts.iter().any(|part| part.get("functionCall").is_some())
                        && parts
                            .iter()
                            .all(|part| part.get("functionResponse").is_none())
                });
    }
}

pub(super) async fn generate_inner(
    state: AppState,
    action: String,
    request: Request,
    token: ApiToken,
    full_egress: bool,
) -> Result<Response, AppError> {
    let started = Instant::now();
    let cutover = request.extensions().get::<InferenceCutover>().cloned();
    diagnostics::request_context("antigravity", "gemini", None);
    let (model, action) = action
        .rsplit_once(':')
        .ok_or_else(|| invalid("Gemini动作无效"))?;
    validate_model(model)?;
    let streaming = match action {
        "generateContent" => false,
        "streamGenerateContent" => true,
        _ => return Err(AppError::NotFound),
    };
    diagnostics::request_context("antigravity", "gemini", Some(model));
    let (parts, ingress_body) = request.into_parts();
    let raw = axum::body::to_bytes(ingress_body, BODY_LIMIT)
        .await
        .map_err(|_| invalid("Gemini正文超过上限"))?;
    diagnostics::remember_ingress_body(&raw);
    let mut body: Value =
        serde_json::from_slice(&raw).map_err(|_| invalid("Gemini正文必须为JSON"))?;
    if !body.is_object() || !body["contents"].is_array() {
        return Err(invalid("Gemini contents无效"));
    }
    normalize_gemini_function_roles(&mut body);
    let session = RequestSession::gemini(token.id, &parts.headers, model, &body);
    execute(
        state.gemini_svc,
        state.account_svc,
        token,
        model,
        GenerationInput {
            raw,
            headers: parts.headers,
            body,
            system_context: Vec::new(),
            session,
            started,
            cutover,
            full_egress,
            streaming,
            protocol: ResponseProtocol::Gemini,
            messages_tier: None,
            search: None,
            auxiliary: MessagesAuxiliary::None,
            user_followup: false,
            safeguard_config_mode: AutoModeSafeguardMode::Passthrough,
            request_has_safeguard: false,
        },
    )
    .await
}

/// 在原准入边界执行 Messages 请求。@param service 当前会话服务。@param account_svc 账号服务。
/// @param token 已认证的访问范围。@param input 已解码入站。@return Anthropic Messages 响应。
pub(in crate::service) async fn generate_messages(
    service: Arc<GeminiService>,
    account_svc: Arc<AccountService>,
    token: ApiToken,
    input: MessagesIngress,
) -> Response {
    let result = async {
        if token.status != ApiTokenStatus::Active {
            return Err(AppError::Unauthorized);
        }
        diagnostics::error_stage("messages_conversion");
        let model = input.request["model"].as_str().unwrap_or_default();
        validate_model(model)?;
        let streaming = messages::streaming(&input.request)?;
        let compaction = input.auxiliary == MessagesAuxiliary::Compaction;
        let search = if compaction {
            None
        } else {
            SearchRequest::from_messages(&input.request)?
        };
        let (converted, messages_tier) = if search.is_some() {
            (
                messages::ConvertedRequest {
                    body: Value::Null,
                    summary: None,
                    system_context: Vec::new(),
                    user_followup: false,
                },
                None,
            )
        } else {
            (
                messages::convert_request(&input.request)?,
                messages::thinking_tier(&input.request),
            )
        };
        let messages::ConvertedRequest {
            mut body,
            summary,
            system_context,
            user_followup,
        } = converted;
        if compaction && let Some(fields) = body.as_object_mut() {
            // 压缩读取已有工具记录生成正文。只读历史读页仍可以由候选自行声明。
            fields.remove("tools");
            fields.remove("toolConfig");
        }
        if let Some(summary) = summary {
            let models = gemini_model_names(model, None);
            let media = requested_media(&body, true)?;
            let deadline = input.started + Duration::from_secs(AGY_REQUEST_SECONDS as u64);
            let accounts = timeout_at(
                deadline,
                account_svc.agy_candidates(&token, &models, &media),
            )
            .await
            .map_err(|_| AppError::AdmissionLimited { retry_after: 1 })??;
            if accounts.is_empty() {
                return Err(AppError::ServiceUnavailable("AGY账号不可用".into()));
            }
            // 摘要重带已经完成的结果，只生成本地状态。工具归属和响应缓存继续由主请求持有。
            // 若分叉摘要请求携带 dangerous_tool_use 且开启兜底模拟，补齐空 tool_uses 避免客户端锁存回退。
            diagnostics::error_stage("agy_agent_summary");
            diagnostics::local_outcome("local_response");
            let response = agent_summary_response(summary, model, streaming);
            let safeguard_mode = if input.request_has_safeguard {
                input.safeguard_config_mode
            } else {
                AutoModeSafeguardMode::Passthrough
            };
            return Ok(safeguard_fallback::apply_safeguard_fallback(response, safeguard_mode).await);
        }
        execute(
            service,
            account_svc,
            token,
            model,
            GenerationInput {
                raw: input.raw,
                headers: input.headers,
                body,
                system_context,
                session: input.session,
                started: input.started,
                cutover: input.cutover,
                full_egress: input.full_egress,
                streaming,
                protocol: ResponseProtocol::Messages,
                messages_tier,
                search,
                auxiliary: input.auxiliary,
                user_followup: user_followup && input.auxiliary == MessagesAuxiliary::None,
                safeguard_config_mode: input.safeguard_config_mode,
                request_has_safeguard: input.request_has_safeguard,
            },
        )
        .await
    }
    .await;
    match result {
        Ok(response) => response,
        Err(error) => messages::error_response(error),
    }
}

pub(super) fn validate_model(model: &str) -> Result<(), AppError> {
    if model.is_empty()
        || model.len() > 128
        || !model
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"-_.".contains(&byte))
    {
        return Err(invalid("模型名称无效"));
    }
    Ok(())
}

pub(super) async fn execute(
    service: Arc<GeminiService>,
    account_svc: Arc<AccountService>,
    token: ApiToken,
    model: &str,
    input: GenerationInput,
) -> Result<Response, AppError> {
    let GenerationInput {
        raw,
        headers,
        mut body,
        system_context,
        session,
        started,
        cutover,
        full_egress,
        streaming,
        protocol,
        messages_tier,
        search,
        auxiliary,
        user_followup,
        safeguard_config_mode,
        request_has_safeguard,
    } = input;
    let effective_safeguard_mode = if request_has_safeguard {
        safeguard_config_mode
    } else {
        AutoModeSafeguardMode::Passthrough
    };
    let ingress_headers = headers
        .iter()
        .filter_map(|(name, value)| {
            value
                .to_str()
                .ok()
                .map(|value| (name.as_str().to_string(), value.to_string()))
        })
        .collect::<Vec<_>>();
    let stop_sequences = stops::VisibleStops::new(&body)?;
    let media = requested_media(&body, matches!(protocol, ResponseProtocol::Messages))?;
    let thinking_config = body
        .pointer("/generationConfig/thinkingConfig")
        .filter(|_| model.starts_with("gemini-"));
    let requested_tier = thinking_config
        .map(gemini_thinking_tier)
        .transpose()?
        .flatten();
    let has_thinking_config = thinking_config.is_some();
    diagnostics::error_stage("account_selection");
    // 原工具轮按原截止完成。新一轮模型生成使用本次 HTTP 的时间预算。
    let mut deadline = started + Duration::from_secs(AGY_REQUEST_SECONDS as u64);
    // 搜索重放严格仅限显式会话头；常规 V2 会话/工具/检查点统一使用 effective_session（显式头优先，
    // 无显式头时仅多轮 Gemini 启用含首轮模型回复的派生历史会话，匿名首轮保持 None 防串用）。
    let explicit_header_session = session.original().and(session.key());
    let effective_session = session.agy_effective_session();
    let allow_unbound_origin = explicit_header_session.is_none() && effective_session.is_some();
    let search_binding = search
        .as_ref()
        .map(|search| service.claim_search(&token, model, explicit_header_session, &search.query))
        .transpose()?
        .flatten();
    let mut search_receipts = if let Some(binding) = &search_binding {
        deadline = deadline.min(binding.deadline);
        Some(
            timeout_at(deadline, binding.receipts.lock())
                .await
                .map_err(|_| AppError::AdmissionLimited { retry_after: 1 })?,
        )
    } else {
        None
    };
    if let Some(search) = &search
        && let Some(binding) = &search_binding
        && let Some(receipt) = search_receipts
            .as_ref()
            .and_then(|results| results.get(&search.query))
    {
        diagnostics::selected_account(binding.account.id);
        // 未核验的原提交仍占用本轮搜索归属。HTTP 200 只交付已核验的成功回执。
        let receipt = receipt.as_ref().ok_or_else(|| {
            diagnostics::error_stage("agy_search_replay_unavailable");
            AppError::BadGateway("AGY WebSearch 原作业没有可重读的成功回执".into())
        })?;
        diagnostics::local_outcome("agy_search_replayed");
        let response = search.response(model, receipt, streaming);
        let replay_mode = if request_has_safeguard {
            receipt.safeguard_mode
        } else {
            AutoModeSafeguardMode::Passthrough
        };
        return Ok(if matches!(protocol, ResponseProtocol::Messages) {
            safeguard_fallback::apply_safeguard_fallback(response, replay_mode).await
        } else {
            response
        });
    }
    let http_request_id =
        diagnostics::current_request_id().unwrap_or_else(|| Uuid::new_v4().to_string());
    diagnostics::error_stage("tool_continuation");
    // 辅助请求独立于主会话工具链，跳过工具续轮与回执认领，避免与主会话工具批次互相干扰。
    let continuation = if auxiliary != MessagesAuxiliary::None {
        Ok(None)
    } else {
        service
            .continuation_with_scope(
                &token,
                model,
                &body,
                &system_context,
                effective_session,
                protocol,
                user_followup,
                &http_request_id,
                deadline,
                cutover.clone(),
                allow_unbound_origin,
            )
            .await
    };
    let derived_session_id = match &continuation {
        Ok(Some(Continuation::Replay(replay))) => replay.derived_session_id.clone(),
        Ok(Some(Continuation::Generate(_, _, claim))) => claim.replay.derived_session_id.clone(),
        _ => session.derived().map(str::to_owned),
    };
    diagnostics::record_request_session(&session, derived_session_id.as_deref());
    let (mut tool_turn, mut history) = match continuation? {
        Some(Continuation::Replay(replay)) => {
            return replay_response(replay, streaming, protocol, model, request_has_safeguard).await;
        }
        Some(Continuation::Generate(account, admission, claim)) => {
            (Some((account, admission, claim)), None)
        }
        Some(Continuation::History(key, body_key, receipt)) => {
            (None, Some((key, body_key, receipt)))
        }
        None => (None, None),
    };
    diagnostics::error_stage("account_selection");
    // 匿名首轮开出的工具链以无会话 scope="tui:" 登记；命中该链时本轮继续沿 None 收口，
    // 保证发往监督器的会话与原热进程作用域一致，工具链结束后下一轮自然切入多轮派生会话。
    let unbound_tool_origin = allow_unbound_origin
        && (tool_turn
            .as_ref()
            .is_some_and(|(_, _, claim)| is_unbound_receipt_scope(&claim.receipt.scope))
            || history.as_ref().is_some_and(|(_, _, receipt)| {
                receipt
                    .as_ref()
                    .is_some_and(|entry| is_unbound_receipt_scope(&entry.scope))
            }));
    let (session, auxiliary) = if tool_turn.is_none() && history.is_none() && search.is_none() {
        service
            .unbind_messages_side_query(token.id, &body, protocol, session, auxiliary)
            .await
    } else {
        (session, auxiliary)
    };
    let explicit_session = if unbound_tool_origin {
        None
    } else {
        session.agy_effective_session()
    };
    let user_followup = user_followup && auxiliary != MessagesAuxiliary::SideQuery;

    let gemini_plain_followup = matches!(protocol, ResponseProtocol::Gemini)
        && body["contents"]
            .as_array()
            .is_some_and(|contents| contents.len() > 1)
        && !has_trailing_tool_result(&body);
    let text_history = if history.is_none()
        && tool_turn.is_none()
        && search.is_none()
        && let Some(session) = explicit_session
        && (user_followup
            && matches!(protocol, ResponseProtocol::Messages)
            && messages_history_followup(&body)
            || gemini_plain_followup)
        && ToolBatch::read(&body)?.is_none()
    {
        let identity = ReplayKey::new(token.id, model, &body)?.digest();
        let key = BatchKey::text_history(token.id, model, session, &identity);
        if let Continuation::Replay(replay) = service
            .text_history_replay(&key, &identity, &token, session, deadline)
            .await?
        {
            return replay_response(replay, streaming, protocol, model, request_has_safeguard).await;
        }
        Some((key, identity))
    } else {
        None
    };

    let mut model_names = gemini_model_names(model, messages_tier.or(requested_tier));
    if messages_tier.is_some() {
        // Claude 客户端可默认发送 effort。目录缺少该档位时保留 Messages 原来可用的型号。
        for candidate in gemini_model_names(model, None) {
            if !model_names.contains(&candidate) {
                model_names.push(candidate);
            }
        }
    }
    let log_mode = diagnostics::current_log_mode();
    let capture_requested = log_mode == RequestLogMode::Debug;
    let full_egress = capture_requested && full_egress;
    let mut unavailable_history_accounts = Vec::new();
    let mut draining_excluded_accounts = Vec::new();
    let mut retired_missing_source = false;
    let mut history_preparation_error = None;
    let PreparedGeneration {
        account: current,
        admission,
        mut claim,
        model,
        scheduling,
        snapshot,
        credential_relay,
        native_model,
        transport,
        gif_frames,
        ingress,
        deadline,
        first_output_deadline,
        prompt,
        permit,
    } = loop {
        diagnostics::error_stage("account_selection");
        let portable_history = history.as_ref().is_some_and(|(key, _, receipt)| {
            key.followup.is_some()
                || key.history_fork.is_some()
                    && receipt
                        .as_ref()
                        .is_none_or(|receipt| receipt.attempt.is_empty())
        });
        let (account, admission, mut claim, resolved_model, scheduling, mut prefetched_relay) =
            if let Some((account, admission, mut claim)) = tool_turn.take() {
                let current = account_svc.get_account(account.id).await?;
                if !current.is_antigravity() || current.status != AccountStatus::Active {
                    return Err(AppError::ServiceUnavailable("AGY账号当前不可用".into()));
                }
                let mut resolved_model = claim.resolved_model.clone();
                if messages_tier.or(requested_tier).is_some()
                    && claim.receipt.scope.starts_with("tui:")
                    && let Some(preferred) = model_names
                        .iter()
                        .find(|name| AccountService::agy_model(&current, name).is_some())
                    && preferred != &resolved_model
                    && paired_tool_history(&body)
                {
                    // 新档位直接用完整历史生成，避免先向旧档位暂存或交付结果。
                    resolved_model = preferred.clone();
                    claim.independent_history = true;
                    claim.runtime_contents = None;
                }
                let support = AccountService::agy_media_support(
                    &current,
                    &resolved_model,
                    &media,
                    current.agy_gif_frames_enabled,
                );
                if support != Some(true) {
                    return Err(AccountService::agy_media_error(&media, support.is_none()));
                }
                let scheduling = account_svc.begin_agy_scheduling(None, &resolved_model, streaming);
                scheduling.selected(&current, None);
                diagnostics::selected_account(current.id);
                scheduling.phase(RequestPhase::Preparing);
                diagnostics::error_stage("tool_continuation");
                let gif_frames = current.agy_gif_frames_enabled && media.contains("image/gif");
                let mut prefetched_relay = None;
                if !claim.independent_history
                    && let Some(admission_ref) = admission.as_ref()
                    && let Some((original_snapshot, true)) = claim.tui_snapshot_for_relay_check()
                    && original_snapshot.validate(runtime_transport::now_ms()).is_err()
                    && validate_tui_snapshot_structure(&original_snapshot).is_ok()
                {
                    // 原快照已到期但活体进程具备受管刷新能力：在持锁外预解析新代次，
                    // 确认同账号有未过期新令牌后再放行热续轮，否则沿用停放逻辑。
                    match timeout_at(
                        deadline,
                        account_svc.resolve_agy_access_with_admission(
                            current.id,
                            false,
                            Some(&admission_ref.credentials),
                        ),
                    )
                    .await
                    {
                        Ok(Ok(relayed))
                            if is_valid_hot_relay_snapshot(
                                &relayed,
                                current.id,
                                original_snapshot.credential_generation,
                                runtime_transport::now_ms(),
                            ) =>
                        {
                            prefetched_relay = Some(relayed);
                        }
                        _ => {
                            tracing::warn!(
                                account_id = current.id,
                                original_generation = original_snapshot.credential_generation,
                                "AGY受管刷新热续轮未取得有效新代次，回退停放路径"
                            );
                        }
                    }
                }
                let finished = if claim.independent_history {
                    Ok(())
                } else {
                    claim
                        .finish(
                            token.id,
                            protocol,
                            &body,
                            &system_context,
                            deadline,
                            gif_frames,
                            prefetched_relay.is_some(),
                        )
                        .await
                };
                match finished {
                    Err(AppError::AgyToolTurnMissing) if !retired_missing_source => {
                        // 当前监督器从未登记原作业，原进程已随上一次监督器退出。
                        // 登记可信收口后本请求按持久回执重新解析，与 CC V2 的孤儿回执收口一致。
                        retired_missing_source = true;
                        claim.retire_missing_source().await;
                        drop(claim);
                        match service
                            .continuation_with_scope(
                                &token,
                                model,
                                &body,
                                &system_context,
                                explicit_session,
                                protocol,
                                user_followup,
                                &http_request_id,
                                deadline,
                                cutover.clone(),
                                allow_unbound_origin && !unbound_tool_origin,
                            )
                            .await?
                        {
                            Some(Continuation::Replay(replay)) => {
                                return replay_response(replay, streaming, protocol, model, request_has_safeguard).await;
                            }
                            Some(Continuation::History(key, body, receipt)) => {
                                history = Some((key, body, receipt))
                            }
                            Some(Continuation::Generate(account, admission, claim)) => {
                                tool_turn = Some((account, admission, claim));
                            }
                            None => return Err(AppError::AgyToolReplayUnavailable),
                        }
                        continue;
                    }
                    Err(AppError::AgyTuiSession {
                        reason: reason @ (AGY_TUI_HISTORY_MISMATCH | AGY_TUI_SESSION_MODEL_CHANGED),
                        ..
                    }) if claim.receipt.scope.starts_with("tui:") && paired_tool_history(&body) => {
                        tracing::info!(
                            account_id = current.id,
                            request_id = %http_request_id,
                            protocol = if matches!(protocol, ResponseProtocol::Messages) {
                                "messages"
                            } else {
                                "gemini"
                            },
                            model = %resolved_model,
                            reason,
                            "AGY热续轮命中历史或模型冲突，降级独立历史分叉"
                        );
                        // 保留同一批次的重读及发送权。原控制调用已拒绝回填，独立执行只用客户端历史。
                        claim.independent_history = true;
                        claim.runtime_contents = None;
                        if claim.history_fork_detail.is_none() {
                            claim.history_fork_detail = Some(HistoryForkDiagnostic::with_kind(
                                "runtime_tool_finish_fork",
                                reason,
                            ));
                        }
                    }
                    result => result?,
                }
                let admission = match admission.filter(|_| !claim.used_history) {
                    Some(admission) => admission,
                    None => {
                        acquire_admission_with_continuation(&account_svc, &current, deadline, true)
                            .await?
                    }
                };
                (
                    current,
                    admission,
                    Some(claim),
                    resolved_model,
                    scheduling,
                    prefetched_relay,
                )
            } else if let Some(binding) = &search_binding {
                let scheduling =
                    account_svc.begin_agy_scheduling(None, &binding.resolved_model, streaming);
                scheduling.selected(&binding.account, None);
                (
                    binding.account.clone(),
                    binding.admission.clone(),
                    None,
                    binding.resolved_model.clone(),
                    scheduling,
                    None,
                )
            } else {
                let receipt_account = history
                    .as_ref()
                    .and_then(|(_, _, receipt)| receipt.as_ref().map(|value| value.account))
                    .filter(|account| !unavailable_history_accounts.contains(account));
                let shadow_session = agy_shadow_session_key(auxiliary, &session);
                let request = AgySelectionRequest {
                    token: &token,
                    models: &model_names,
                    media: &media,
                    session_key: explicit_session.or_else(|| session.key()),
                    preferred_session_key: shadow_session,
                    receipt_account,
                    streaming,
                    deadline,
                };
                let (model_index, account, scheduling) = if portable_history {
                    let mut combined_excluded = unavailable_history_accounts.clone();
                    for &id in &draining_excluded_accounts {
                        if !combined_excluded.contains(&id) {
                            combined_excluded.push(id);
                        }
                    }
                    let res = select_portable_history_account(
                        &account_svc,
                        request,
                        &mut combined_excluded,
                        &mut history_preparation_error,
                    )
                    .await?;
                    unavailable_history_accounts = combined_excluded;
                    res
                } else {
                    match account_svc
                        .select_agy_smart_excluding_draining(request, &draining_excluded_accounts)
                        .await
                    {
                        Ok(selected) => selected,
                        Err(error @ AppError::ServiceUnavailable(_)) => {
                            return Err(history_preparation_error.take().unwrap_or(error));
                        }
                        Err(error) => return Err(error),
                    }
                };
                let resolved = &model_names[model_index];
                let claim = if let Some((key, body_key, receipt)) = &history
                    && (!portable_history || key.followup.is_some())
                    // 无原工具回执的首次导入直到取到真实绑定才知道是否使用 V2 Messages 扩展正文键。
                    && !(receipt.is_none()
                        && account.agy_v2_preserve_client_context
                        && matches!(protocol, ResponseProtocol::Messages))
                {
                    let native =
                        AccountService::agy_model(&account, resolved).ok_or(AppError::NotFound)?;
                    match service.begin_history(
                        key,
                        body_key.clone(),
                        receipt.clone(),
                        &token,
                        &account,
                        resolved,
                        &native,
                        protocol,
                        explicit_session,
                        &http_request_id,
                        deadline,
                        cutover.clone(),
                        &body,
                        &system_context,
                    )? {
                        Continuation::Replay(replay) => {
                            if key.followup.is_some() && !replay.wait_submission(deadline).await? {
                                // 占位期间其它网关可能赢得原回执，重新定位实际所有者后再决定选号。
                                let parent = receipt.as_ref().expect("追问绑定到原回执");
                                match service
                                    .followup_continuation(
                                        key.clone(),
                                        parent,
                                        &token,
                                        explicit_session,
                                        deadline,
                                    )
                                    .await?
                                {
                                    Continuation::Replay(reader) => {
                                        return replay_response(reader, streaming, protocol, model, request_has_safeguard)
                                            .await;
                                    }
                                    Continuation::History(next, digest, current) => {
                                        history = Some((next, digest, current));
                                    }
                                    Continuation::Generate(..) => {
                                        unreachable!("重查追问仅定位原响应或回执")
                                    }
                                }
                                continue;
                            }
                            return replay_response(replay, streaming, protocol, model, request_has_safeguard).await;
                        }
                        Continuation::Generate(_, _, claim) => Some(claim),
                        Continuation::History(..) => unreachable!("历史续轮在此解析"),
                    }
                } else {
                    None
                };
                let admission = match acquire_admission_raw(&account_svc, &account, deadline, false)
                    .await
                {
                    Ok(admission) => admission,
                    Err(AgyAdmissionError::Draining)
                        if receipt_account.is_none() || portable_history =>
                    {
                        // 满槽等待期间账号进入滚动排空：撤销未发回执并 0ms 改选健康同组 AGY 账号。
                        if let Some(mut unsent) = claim {
                            let _ = unsent.restore_unsent().await;
                        }
                        if !draining_excluded_accounts.contains(&account.id) {
                            draining_excluded_accounts.push(account.id);
                        }
                        if portable_history && !unavailable_history_accounts.contains(&account.id) {
                            unavailable_history_accounts.push(account.id);
                        }
                        continue;
                    }
                    Err(AgyAdmissionError::Draining) => {
                        return Err(AppError::AdmissionLimited { retry_after: 1 });
                    }
                    Err(AgyAdmissionError::Error(error @ AppError::ServiceUnavailable(_)))
                        if (portable_history || receipt_account.is_none())
                            && Instant::now() < deadline =>
                    {
                        if let Some(mut unsent) = claim {
                            let _ = unsent.restore_unsent().await;
                        }
                        if !draining_excluded_accounts.contains(&account.id) {
                            draining_excluded_accounts.push(account.id);
                        }
                        if portable_history && !unavailable_history_accounts.contains(&account.id) {
                            unavailable_history_accounts.push(account.id);
                        }
                        history_preparation_error = Some(error);
                        continue;
                    }
                    Err(AgyAdmissionError::Error(error)) => return Err(error),
                };
                (account, admission, claim, resolved.clone(), scheduling, None)
            };
        scheduling.phase(RequestPhase::Preparing);
        let gif_frames = account.agy_gif_frames_enabled && media.contains("image/gif");
        diagnostics::selected_account(account.id);
        diagnostics::error_stage("credentials");
        let preparation = async {
            let mut hot_tui_snapshot = false;
            let snapshot = if let Some(snapshot) = claim
                .as_ref()
                .and_then(ContinuationClaim::original_tui_snapshot)
            {
                hot_tui_snapshot = true;
                // 原生进程只接受开出工具时绑定的快照。首轮的提前刷新会改变接续身份。
                // 仅当原作业与通道均启用受管刷新时，允许过期原快照等待下方强制校验的新代次接力。
                if snapshot.validate(runtime_transport::now_ms()).is_err() {
                    if claim
                        .as_ref()
                        .is_some_and(ContinuationClaim::uses_credential_relay)
                    {
                        validate_tui_snapshot_structure(&snapshot)?;
                    } else {
                        snapshot.validate(runtime_transport::now_ms())?;
                    }
                }
                snapshot
            } else {
                timeout_at(
                    deadline,
                    account_svc.resolve_agy_access_with_admission(
                        account.id,
                        false,
                        Some(&admission.credentials),
                    ),
                )
                .await
                .map_err(|_| AppError::ServiceUnavailable("AGY凭据等待超时".into()))??
            };
            let current = account_svc.get_account(account.id).await?;
            if !current.is_antigravity() || current.status != AccountStatus::Active {
                return Err(AppError::ServiceUnavailable("AGY账号当前不可用".into()));
            }
            let media_support =
                AccountService::agy_media_support(&current, &resolved_model, &media, gif_frames);
            if media_support != Some(true) {
                return Err(AccountService::agy_media_error(
                    &media,
                    media_support.is_none(),
                ));
            }
            let ingress = (search.is_none())
                .then(|| {
                    native_capture::ingress(
                        log_mode,
                        &ingress_headers,
                        &raw,
                        &body,
                        &snapshot.access_token,
                    )
                })
                .flatten();
            let native_model =
                AccountService::agy_model(&current, &resolved_model).ok_or(AppError::NotFound)?;
            if claim.as_ref().is_some_and(|claim| {
                claim.used_history && claim.original_native_model != native_model
            }) {
                return Err(AppError::ServiceUnavailable(
                    "AGY原工具轮的原生模型已变化".into(),
                ));
            }
            diagnostics::error_stage("runtime_prepare");
            let waiting_tui = claim
                .as_ref()
                .filter(|claim| !claim.used_history)
                .and_then(|claim| claim.key.as_ref())
                .and_then(|key| {
                    let registry = service.registry();
                    registry
                        .turns
                        .get(key)
                        .filter(|turn| turn.tui_revision.is_some())
                        .map(|turn| turn.transport.clone())
                });
            let transport = if let Some(original) = waiting_tui {
                original
            } else if let Some(binding) = &search_binding {
                binding.transport.clone()
            } else {
                Arc::new(
                    timeout_at(
                        deadline,
                        runtime_transport::prepare(
                            &current,
                            deadline.saturating_duration_since(Instant::now()),
                        ),
                    )
                    .await
                    .map_err(|_| AppError::ServiceUnavailable("AGY环境准备超时".into()))??,
                )
            };
            // 仅当账号镜像具备 PDF 渲染依赖且已选 V2 内核包含 pdf_render.py 时才放行 PDF，
            // 防止旧镜像或旧钉选内核把 tool_result PDF 当裸 base64 JSON 透传给上游。
            ensure_agy_pdf_render_capability(&media, &transport)?;
            if portable_history {
                if !transport.is_agy_tui() {
                    return Err(AppError::ServiceUnavailable(
                        "独立历史需要可用的AGY V2账号".into(),
                    ));
                }
                // 目录绑定可能还指向已经退出的发送器。先核验私有端口，再认领本次执行。
                let status = timeout_at(deadline, transport.agy_preparation_status())
                    .await
                    .map_err(|_| AppError::ServiceUnavailable("AGY发送器核验超时".into()))??;
                if status["agy"]["selected_backend"] != "agy_tui" {
                    return Err(AppError::ServiceUnavailable(
                        "AGY发送器的V2绑定已变化".into(),
                    ));
                }
            }
            // 热续轮仍以开出工具时的快照核对归属。原生进程到期前会自行刷新，
            // 当前代次交给它的本机刷新端点，热进程不必因旧令牌临近到期而冷启动。
            let credential_relay = if transport.agy_credential_relay()
                && claim
                    .as_ref()
                    .and_then(ContinuationClaim::original_tui_snapshot)
                    .is_some()
            {
                let cached = prefetched_relay.take().filter(|relayed| {
                    is_valid_hot_relay_snapshot(
                        relayed,
                        account.id,
                        snapshot.credential_generation,
                        runtime_transport::now_ms(),
                    )
                });
                if let Some(current) = cached {
                    Some(current)
                } else {
                    match timeout_at(
                        deadline,
                        account_svc.resolve_agy_access_with_admission(
                            account.id,
                            false,
                            Some(&admission.credentials),
                        ),
                    )
                    .await
                    {
                        Ok(Ok(current))
                            if is_valid_hot_relay_snapshot(
                                &current,
                                account.id,
                                snapshot.credential_generation,
                                runtime_transport::now_ms(),
                            ) =>
                        {
                            Some(current)
                        }
                        _ => {
                            tracing::warn!(
                                account_id = account.id,
                                "AGY热续轮暂未取得当前代次凭据"
                            );
                            None
                        }
                    }
                }
            } else {
                None
            };
            if hot_tui_snapshot {
                validate_hot_tui_snapshot_pair(
                    &snapshot,
                    claim
                        .as_ref()
                        .is_some_and(ContinuationClaim::uses_credential_relay)
                        && transport.agy_credential_relay(),
                    credential_relay.as_ref(),
                    account.id,
                    runtime_transport::now_ms(),
                )?;
            }
            Ok((
                snapshot,
                current,
                ingress,
                native_model,
                transport,
                credential_relay,
            ))
        }
        .await;
        let can_failover_fresh = !portable_history
            && history.is_none()
            && claim.is_none()
            && search_binding.is_none();
        let (snapshot, current, ingress, native_model, transport, credential_relay) =
            match preparation {
                Ok(prepared) => prepared,
                Err(
                    error @ (AppError::ServiceUnavailable(_)
                    | AppError::TuiSenderUnavailable(_)
                    | AppError::NotFound),
                ) if (portable_history || can_failover_fresh) && Instant::now() < deadline => {
                    // 此时发送权尚未认领（独立历史或无回执新轮次），可在原 HTTP 预算内排除故障号并换用同组健康账号。
                    if !draining_excluded_accounts.contains(&account.id) {
                        draining_excluded_accounts.push(account.id);
                    }
                    if portable_history && !unavailable_history_accounts.contains(&account.id) {
                        unavailable_history_accounts.push(account.id);
                    }
                    history_preparation_error = Some(error);
                    continue;
                }
                Err(error) => return Err(error),
            };
        if claim.is_none()
            && let Some((key, body_key, receipt)) = &history
        {
            let mut key = Cow::Borrowed(key);
            let mut selected = receipt.clone();
            let mut identity = body_key.clone();
            if transport.is_agy_tui()
                && matches!(protocol, ResponseProtocol::Messages)
                && current.agy_v2_preserve_client_context
                && selected.as_ref().is_none_or(|entry| {
                    key.history_fork.is_some()
                        && entry.attempt.is_empty()
                        && entry.source.is_empty()
                })
            {
                let batch = ToolBatch::read(&body)?.ok_or_else(|| tool_mismatch(None))?;
                identity = extension_body_key(
                    &body,
                    &system_context,
                    Some(&batch),
                    matches!(protocol, ResponseProtocol::Messages)
                        .then_some(current.agy_client_extensions),
                );
                // 首次导入仍用原始工具键核对归属。跨会话或编辑后的独立分支单独登记，
                // 在进入内存认领前按实际生效的正文查找其他网关已经提交的同一分支。
                if key.history_fork.is_some() {
                    key = Cow::Owned(key.extension_fork(model, explicit_session, &identity));
                    if let Some(previous) = service
                        .resume_history_fork(
                            &key,
                            &identity,
                            &token,
                            explicit_session,
                            deadline,
                            batch.contents.len() - 1,
                        )
                        .await?
                    {
                        match previous {
                            Continuation::Replay(replay) => {
                                return replay_response(replay, streaming, protocol, model, request_has_safeguard).await;
                            }
                            Continuation::History(next, _, previous) => {
                                key = Cow::Owned(next);
                                selected = previous;
                            }
                            Continuation::Generate(..) => unreachable!("分支重读只定位既有回执"),
                        }
                    }
                }
                let fresh = selected.get_or_insert_with(|| {
                    Receipt::new(
                        &key,
                        current.id,
                        tool_scope(true, explicit_session),
                        None,
                        batch.signature_keys().collect(),
                    )
                });
                if fresh.attempt.is_empty() {
                    fresh.key = key.exact.clone();
                    fresh.client_extensions = Some(current.agy_client_extensions);
                }
            }
            match service.begin_history(
                &key,
                identity,
                selected,
                &token,
                &current,
                &resolved_model,
                &native_model,
                protocol,
                explicit_session,
                &http_request_id,
                deadline,
                cutover.clone(),
                &body,
                &system_context,
            )? {
                Continuation::Replay(replay) => {
                    return replay_response(replay, streaming, protocol, model, request_has_safeguard).await;
                }
                Continuation::Generate(_, _, current) => claim = Some(current),
                Continuation::History(..) => unreachable!("独立历史已完成准备"),
            }
        }
        if !transport.is_agy_tui()
            && let Some(fallback) = claim.as_ref().and_then(ContinuationClaim::tui_history_fork)
        {
            return Err(fallback.clone());
        }
        if claim.as_ref().is_some_and(|claim| {
            claim.history_only && claim.receipt.scope.starts_with("tui:") && !transport.is_agy_tui()
        }) {
            return Err(AppError::ServiceUnavailable(
                "AGY 原工具轮需要原 V2 历史".into(),
            ));
        }
        if transport.is_agy_tui()
            && let Some(claim) = claim.as_mut().filter(|claim| {
                claim.history_only
                    && claim.receipt.source.is_empty()
                    && claim.receipt.attempt.is_empty()
            })
            && paired_tool_history(&body)
        {
            claim.independent_history = true;
            if claim.history_fork_detail.is_none() {
                claim.history_fork_detail =
                    Some(HistoryForkDiagnostic::simple("independent_tool_history"));
            }
        }
        if claim.as_ref().is_some_and(|claim| {
            !claim.history_only
                && claim.used_history
                && claim.original_location != transport.execution_location()
        }) {
            return Err(AppError::ServiceUnavailable(
                "AGY原工具轮的环境绑定已变化".into(),
            ));
        }
        if transport.is_agy_tui()
            && let Some((key, identity)) = &text_history
        {
            let session_key = explicit_session.expect("文本历史绑定到公开会话");
            // 仅 Messages 走排除顶层 systemInstruction 的 extension_body_key；
            // Gemini 入口始终使用含 systemInstruction 的完整 ReplayKey（守住 P1-6）。
            let effective = (matches!(protocol, ResponseProtocol::Messages)
                && current.agy_v2_preserve_client_context)
                .then(|| {
                    let digest = extension_body_key(
                        &body,
                        &system_context,
                        None,
                        Some(current.agy_client_extensions),
                    );
                    (
                        BatchKey::text_history(token.id, model, session_key, &digest),
                        digest,
                    )
                });
            let (key, identity) = effective
                .as_ref()
                .map_or((key, identity), |(k, id)| (k, id));
            loop {
                let (key, receipt) = match service
                    .text_history_replay(key, identity, &token, session_key, deadline)
                    .await?
                {
                    Continuation::Replay(replay) => {
                        return replay_response(replay, streaming, protocol, model, request_has_safeguard).await;
                    }
                    Continuation::History(key, _, receipt) => (key, receipt),
                    Continuation::Generate(..) => unreachable!("文本历史只返回重读或认领身份"),
                };
                match service.begin_history(
                    &key,
                    identity.clone(),
                    receipt,
                    &token,
                    &current,
                    &resolved_model,
                    &native_model,
                    protocol,
                    explicit_session,
                    &http_request_id,
                    deadline,
                    cutover.clone(),
                    &body,
                    &system_context,
                )? {
                    Continuation::Replay(replay) => {
                        if replay.needs_close_wait() {
                            // 并发同文重试恰在 begin_history 窗口撞上写前取消收口：等旧作业结算后重查认领。
                            replay
                                .wait_terminal(deadline.min(Instant::now() + AGY_JOB_CLOSE_LIMIT))
                                .await;
                            if replay.pending() {
                                return Err(AppError::AgyToolReplayUnavailable);
                            }
                            continue;
                        }
                        return replay_response(replay, streaming, protocol, model, request_has_safeguard).await;
                    }
                    Continuation::Generate(_, _, current) => {
                        claim = Some(current);
                        break;
                    }
                    Continuation::History(..) => unreachable!("文本历史已完成准备"),
                }
            }
        }
        let send_deadline = if search.is_some() {
            deadline
        } else if transport.agy_tui_long_stream(streaming) {
            started + transport.agy_generation_budget(true)
        } else {
            deadline.min(started + transport.agy_generation_budget(streaming))
        };
        let prompt = if search.is_none() {
            let previous_turn = claim
                .as_ref()
                .filter(|claim| !claim.history_only)
                .and_then(|claim| claim.key.as_ref())
                .and_then(|key| {
                    service.registry().turns.get(key).map(|turn| {
                        (
                            key.clone(),
                            turn.previous_request_id.clone(),
                            turn.tui_revision.clone(),
                            turn.system_prompt_policy.clone(),
                        )
                    })
                });
            // 绑定冲突时续轮仍需核对原正文，所有校验先在发送副本上完成。
            let mut wire_body = body.clone();
            if let Some(contents) = claim
                .as_ref()
                .and_then(|claim| claim.runtime_contents.as_deref())
            {
                wire_body["contents"] = contents.clone();
            }
            remove_routed_thinking(&mut wire_body, has_thinking_config);
            let mut system_prompt_policy = previous_turn
                .as_ref()
                .filter(|(_, _, revision, policy)| {
                    !claim
                        .as_ref()
                        .is_some_and(|claim| claim.independent_history)
                        && (revision.is_some()
                            || policy.progress_prompt.is_some()
                            || policy.subagent_prompt.is_some())
                })
                .map(|(_, _, _, policy)| policy.clone())
                .unwrap_or_else(|| {
                    let mut policy =
                        AgySystemPromptPolicy::new(current.agy_system_prompt_homoglyph_enabled);
                    // 追问重读键与首次认领冻结的账号策略一致，准备期间的设置变化由下一问读取。
                    let input = ClientSystemInput::for_request(
                        &current,
                        transport.is_agy_tui(),
                        claim.as_ref(),
                    );
                    policy.use_native_defaults = input != ClientSystemInput::All;
                    if input == ClientSystemInput::Extensions {
                        policy.client_extensions = Some(
                            claim
                                .as_ref()
                                .and_then(|claim| claim.receipt.delivery_extensions())
                                .unwrap_or(current.agy_client_extensions),
                        );
                    }
                    policy.progress_prompt = agy_progress_prompt(
                        transport.supports_agy_progress_prompt(),
                        auxiliary,
                        current.agy_progress_prompt,
                    );
                    if current.agy_system_prompt_as_user_reminder && !policy.use_native_defaults {
                        policy.user_reminder_index = system_reminder_target(&wire_body);
                    }
                    policy
                });
            system_prompt_policy.subagent_prompt = agy_subagent_prompt(
                transport.supports_agy_subagent_prompt(),
                auxiliary,
                &headers,
                system_prompt_policy
                    .subagent_prompt
                    .unwrap_or(current.agy_subagent_prompt),
            );
            let wire_body = agy_model_body(
                wire_body,
                &mut system_prompt_policy,
                &system_context,
                transport.is_agy_tui() && matches!(protocol, ResponseProtocol::Messages),
            )?;
            // 客户端可单独投递自动提醒。筛选后本轮已无输入时就地结束，避免重发上次对话。
            if system_prompt_policy.client_extensions.is_some()
                && matches!(protocol, ResponseProtocol::Messages)
                && body["contents"]
                    .as_array()
                    .and_then(|rows| rows.last())
                    .is_some_and(|row| row["role"] == "user")
                && wire_body["contents"]
                    .as_array()
                    .and_then(|rows| rows.last())
                    .is_none_or(|row| row["role"] != "user")
            {
                diagnostics::local_outcome("local_response");
                let response = messages::local_response(json!([]), model, streaming);
                return Ok(
                    safeguard_fallback::apply_safeguard_fallback(response, effective_safeguard_mode)
                        .await,
                );
            }
            Some(PreparedGenerationPrompt {
                wire_body,
                system_prompt_policy,
                previous_turn,
            })
        } else {
            None
        };
        // 准入等待受整体请求准备截止约束，避免节点维护恢复耗时超过首字窗口时误拒后续生成。
        let admission_deadline = deadline.min(send_deadline);
        ensure_generation_time(admission_deadline)?;
        let admission_cutover = search_binding
            .as_ref()
            .and_then(|binding| binding.cutover.as_ref())
            .or(cutover.as_ref());
        if admission_cutover.is_some_and(InferenceCutover::is_cancelled) {
            if search.is_some() {
                return Err(websearch::cutover_error());
            }
            return Err(AppError::AgyToolReplayUnavailable);
        }
        diagnostics::error_stage("account_selection");
        let permit = match timeout_at(admission_deadline, scheduling.admit(&current)).await {
            Ok(Err(AppError::SchedulingConflict)) => {
                drop(claim);
                if history.is_some() {
                    diagnostics::error_stage("tool_continuation");
                    match service
                        .continuation(
                            &token,
                            model,
                            &body,
                            &system_context,
                            explicit_session,
                            protocol,
                            user_followup,
                            &http_request_id,
                            deadline,
                            cutover.clone(),
                        )
                        .await?
                    {
                        Some(Continuation::Replay(replay)) => {
                            return replay_response(replay, streaming, protocol, model, request_has_safeguard).await;
                        }
                        Some(Continuation::History(key, body, receipt)) => {
                            history = Some((key, body, receipt))
                        }
                        Some(Continuation::Generate(account, admission, claim)) => {
                            history = None;
                            tool_turn = Some((account, admission, claim));
                        }
                        None => return Err(AppError::AgyToolReplayUnavailable),
                    }
                    diagnostics::error_stage("account_selection");
                }
                continue;
            }
            Ok(result) => result?,
            Err(_) => return Err(AppError::AdmissionLimited { retry_after: 1 }),
        };
        // 首字超时从准备与准入完成、真正开始上游派发前起算，防止节点同步或排队等待耗尽首字预算。
        let first_output_deadline = agy_first_output_deadline(
            Instant::now(),
            send_deadline,
            streaming,
            search.is_some(),
            transport.is_agy_tui(),
            auxiliary,
        );
        break PreparedGeneration {
            account: current,
            admission,
            claim,
            model: RoutedModel {
                requested: model.to_owned(),
                resolved: resolved_model,
            },
            scheduling,
            snapshot,
            credential_relay,
            native_model,
            transport,
            gif_frames,
            ingress,
            deadline: send_deadline,
            first_output_deadline,
            prompt,
            permit,
        };
    };
    if let Some(search) = search {
        let request_id = Uuid::new_v4().to_string();
        let previous = search_binding
            .as_ref()
            .map(|binding| binding.previous_request_id.as_str());
        let closing = search_binding
            .as_ref()
            .and_then(|binding| binding.cutover.clone())
            .or(cutover);
        let cancel_context = search_binding.as_ref().map(|binding| {
            websearch::SearchCancelContext {
                receipts: Arc::downgrade(&binding.receipts),
                transport: transport.clone(),
                token_id: token.id,
                account_id: current.id,
                location: transport.execution_location(),
            }
        });
        let mut receipt = search
            .submit(
                search_receipts.as_deref_mut(),
                cancel_context,
                closing,
                &request_id,
                current.id,
                deadline,
                async {
                    permit.submitted();
                    transport
                        .send_agy(
                            &request_id,
                            token.id,
                            snapshot,
                            &model.resolved,
                            native_model,
                            json!({"query":search.query,"previous_request_id":previous}),
                            AgySystemPromptPolicy::default(),
                            deadline,
                            false,
                            false,
                            false,
                            false,
                            AgyOperation::Search,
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
                },
            )
            .await?;
        receipt.safeguard_mode = safeguard_config_mode;
        if let Some(Some(stored)) = search_receipts
            .as_deref_mut()
            .and_then(|receipts| receipts.get_mut(&search.query))
        {
            stored.safeguard_mode = safeguard_config_mode;
        }
        let response = search.response(&model.requested, &receipt, streaming);
        return Ok(if matches!(protocol, ResponseProtocol::Messages) {
            safeguard_fallback::apply_safeguard_fallback(response, effective_safeguard_mode).await
        } else {
            response
        });
    }
    if let Some(claim) = claim.as_ref() {
        // 仅冻结管理员配置模式（与单次请求的 dangerous_tool_use 声明资格分离），保证回放时不随热更新漂移也不误补未声明请求。
        claim.replay.freeze_safeguard_mode(safeguard_config_mode);
    }
    let PreparedGenerationPrompt {
        wire_body,
        system_prompt_policy,
        previous_turn,
    } = prompt.expect("模型生成已准备发送正文");
    remove_routed_thinking(&mut body, has_thinking_config);
    let disable_safety_filtering = current.agy_disable_safety_filtering;
    let request_id = Uuid::new_v4().to_string();
    let trace = diagnostics::current_trace();
    let client_contents = claim
        .as_ref()
        .and_then(|claim| claim.runtime_contents.as_deref())
        .map(|contents| replace(&mut body["contents"], contents.clone()));
    let mut observation = AgyAttemptTrace::begin(
        trace.as_ref(),
        &current,
        &model.requested,
        &native_model,
        transport.execution_location(),
        snapshot.credential_generation,
        &system_prompt_policy,
        &request_id,
        &wire_body,
        streaming,
    );
    let submit_history_fork = claim
        .as_ref()
        .is_some_and(|claim| claim.independent_history);
    if let Some(observer) = observation.as_mut() {
        observer.track_scheduling(scheduling.clone());
        if submit_history_fork {
            observer.continuation_path(
                transport.tool_continuation_mode(),
                true,
                Some("tui_history_fork"),
            );
            if let Some(detail) = claim
                .as_ref()
                .and_then(|claim| claim.history_fork_detail.clone())
            {
                observer.history_fork_detail(detail);
            }
        }
    }
    if let Some(observer) = observation.as_mut()
        && let Some(claim) = claim.as_ref().filter(|claim| {
            claim.history_only
                && claim.receipt.phase == "retry"
                && claim.receipt.scope.starts_with("tui:")
        })
    {
        let previous = claim
            .previous_replay
            .as_ref()
            .and_then(|replay| replay.attempt());
        observer.continuation(
            &claim.receipt.source,
            previous
                .as_ref()
                .map_or(claim.receipt.attempt.as_str(), |value| &value.id),
        );
        observer.continuation_path(claim.configured_mode, true, Some("verified_tool_recovery"));
    }
    let tui_sse_keepalive = transport.agy_tui_long_stream(streaming);
    let replay = claim.as_ref().map(|claim| {
        claim
            .replay
            .set_first_output_deadline(first_output_deadline);
        if tui_sse_keepalive {
            claim.replay.enable_tui_sse_keepalive();
        }
        claim.replay.clone()
    });
    let (sender, receiver) = mpsc::channel(2);
    let mut output = GeminiOutput {
        primary: Some(sender),
        replay,
        protocol,
        first_output_deadline,
        delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
        first_output_ready: false,
        terminal_observed: false,
    };
    let response_model = model.requested.clone();
    let base_session_scope = session.agy_base_scope(token.id);
    let explicit_session = explicit_session.map(str::to_owned);
    let shadow_session = transport
        .is_agy_tui()
        .then(|| agy_shadow_session_key(auxiliary, &session))
        .flatten()
        .map(str::to_owned);
    let client_cwd = agy_tui_client_cwd(
        transport.is_agy_tui(),
        auxiliary == MessagesAuxiliary::None,
        &body,
    );
    let native_agent = runtime_transport::tui_cli_format(&headers).is_some()
        && runtime_transport::tui_agent_header(&headers).is_ok_and(|hint| hint.is_some());
    tokio::spawn(async move {
        let closing = cutover.clone();
        let mut permit = Some(permit);
        let result = async {
            ensure_generation_time(first_output_deadline.unwrap_or(deadline))?;
            if let Some(claim) = claim.as_mut() {
                claim.begin_submission(&request_id, deadline).await?;
            }
            // 发送权落盘后再决定是否绑定原进程，防止沿用准备阶段的过期热续轮身份。
            let parked = claim.as_ref().is_some_and(|claim| claim.used_history);
            let previous_tool = previous_turn.as_ref()
                .filter(|_| !submit_history_fork && !parked)
                .map(|(_, attempt, revision, _)| (attempt.as_str(), revision.as_deref()));
            let (snapshot, credential_relay) = if parked {
                (credential_relay.unwrap_or(snapshot), None)
            } else {
                (snapshot, credential_relay)
            };
            if let (Some(observer), Some((root, attempt, revision, _))) =
                (observation.as_mut(), previous_turn.as_ref())
            {
                observer.continuation(root, attempt);
                if let Some(claim) = &claim {
                    let reason = if claim.used_history && revision.is_some() {
                        Some("tui_parked")
                    } else if claim.used_history && claim.mode == AgyToolContinuationMode::ClaimWithHistory {
                        Some("original_closed")
                    } else if claim.configured_mode != claim.mode {
                        Some(if revision.is_some() { "tui_waiting" } else { "web_search" })
                    } else {
                        None
                    };
                    observer.continuation_path(claim.configured_mode, claim.used_history, reason);
                }
            }
            if output.first_output_expired() {
                if let Some(claim) = claim.as_mut() {
                    claim.restore_unsent().await?;
                }
                return Err(agy_first_output_timeout());
            }
            if submit_history_fork
                && let Some((_, previous, Some(_), _)) = &previous_turn
            {
                let (transport, previous) = (transport.clone(), previous.clone());
                let token_id = token.id;
                let until = deadline.min(Instant::now() + AGY_JOB_CLOSE_LIMIT);
                tokio::spawn(async move {
                    let _ = transport.cancel_agy(&previous, token_id, until, false).await;
                });
            }
            let attempt_started_at = Utc::now();
            let upstream = tokio::select! {
                biased;
                _ = output.wait_first_output_timeout() => {
                    if permit.is_some() && let Some(claim) = claim.as_mut() {
                        claim.restore_unsent().await?;
                    }
                    if let Some(observer) = observation.as_mut() {
                        observer.finish("transport_error", Some("first_output_timeout"));
                    }
                    return Err(agy_first_output_timeout());
                }
                _ = output.closed() => {
                    if permit.is_some() && let Some(claim) = claim.as_mut() {
                        claim.restore_unsent().await?;
                    }
                    if let Some(observer) = observation.as_mut() {
                        observer.finish("cancelled", Some("downstream_body"));
                    }
                    return Err(AppError::BadGateway("客户端已取消".into()));
                }
                upstream = async {
                    ensure_generation_time(first_output_deadline.unwrap_or(deadline))?;
                    permit.take().expect("首次生成持有发送许可").submitted();
                    transport.send_agy(
                        &request_id, token.id, snapshot.clone(), &model.resolved, native_model.clone(),
                        wire_body, system_prompt_policy.clone(), deadline, capture_requested,
                        full_egress, gif_frames, disable_safety_filtering, AgyOperation::Generate,
                        agy_tui_client_session(explicit_session.as_deref(), shadow_session.as_deref()),
                        previous_tool,
                        streaming, matches!(protocol, ResponseProtocol::Messages),
                        claim.as_ref().is_some_and(ContinuationClaim::tui_tool_followup),
                        claim.as_ref().is_some_and(ContinuationClaim::tui_tool_history_verified),
                        submit_history_fork,
                        credential_relay.clone(),
                        client_cwd.as_deref(),
                    ).await
                } => upstream,
            };
            let upstream = match upstream {
                Ok(response) => response,
                Err(error) => {
                    if matches!(error, AppError::AdmissionLimited { .. })
                        && let Some(claim) = claim.as_mut()
                    {
                        claim.restore_unsent().await?;
                    }
                    if let Some(observer) = observation.as_mut() {
                        observer.finish("transport_error", Some("transport"));
                    }
                    return Err(error);
                }
            };
            if let Some(observer) = observation.as_mut() {
                observer.headers(upstream.status().as_u16());
                if claim.as_ref().is_some_and(|claim| claim.receipt.scope.starts_with("tui:")) {
                    let recovered = claim.as_ref().is_some_and(|claim| claim.receipt.phase == "retry");
                    observer.agy_tui_recovery(u8::from(recovered));
                }
            }
            if !upstream.status().is_success() {
                return Err(finish_agy_sender_rejection(
                    &upstream,
                    submit_history_fork,
                    claim.as_mut(),
                    observation.as_mut(),
                )
                .await);
            }
            drive(
                upstream,
                service.clone(),
                &http_request_id,
                request_id,
                attempt_started_at,
                trace,
                observation,
                streaming,
                capture_requested,
                full_egress,
                ingress,
                token.id,
                current,
                model,
                body,
                system_context,
                client_contents,
                deadline,
                admission,
                transport,
                account_svc,
                snapshot,
                credential_relay,
                native_model,
                system_prompt_policy,
                gif_frames,
                disable_safety_filtering,
                scheduling,
                derived_session_id,
                protocol,
                explicit_session,
                shadow_session,
                client_cwd,
                base_session_scope,
                user_followup,
                native_agent,
                previous_tool.and_then(|(attempt, revision)| Some((attempt, revision?))),
                cutover,
                claim.as_mut(),
                &mut output,
                stop_sequences,
            )
            .await
        }
        .await;
        if let Err(error) = result {
            if let Some(claim) = claim.as_mut().filter(|claim| !claim.settled) {
                if claim.replay.attempt().is_some() {
                    // 缺少可信私有终态的传输仍保留实际送达未知的保护。
                    let _ = claim.finish_failure("failed").await;
                } else {
                    claim.release_preparation();
                }
            }
            output.fail(error).await;
        }
        let mut registry = service.registry();
        if closing.as_ref().is_some_and(InferenceCutover::is_cancelled)
            || registry
                .turns
                .get(&http_request_id)
                .is_none_or(|turn| !turn.retained)
        {
            registry.turns.remove(&http_request_id);
        } else if let Some(turn) = registry.turns.get_mut(&http_request_id)
            && turn.history_closed.is_some()
        {
            // 原私有流已经退出。状态不明时仍保留有界归属供对账，账号许可随私有流归还。
            turn.admission.take();
        }
    });
    let response = gemini_response_with_safeguard(
        ReceiverStream::new(receiver),
        deadline,
        first_output_deadline,
        streaming,
        protocol,
        &response_model,
        SafeguardModeSource::Fixed(effective_safeguard_mode),
    )
    .await?;
    Ok(if tui_sse_keepalive {
        keepalive::wrap(response)
    } else {
        response
    })
}

/// 为具备独立许可的历史续轮选择可用账号；原回执账号因不可用、额度耗尽、
/// 用量上限或局部准入受阻时排除原账号并回退至同令牌下其他获准账号。
/// @param account_svc 账号与调度服务。
/// @param request 本次选号条件（首轮可携带原回执账号提示）。
/// @param unavailable 本次提交前已确认不可用的账号集合。
/// @param last_error 保留上一轮具体失败原因，避免无备选时被通用 503 覆盖。
/// @return 选中的模型档位索引、账号与调度租约。
pub(super) async fn select_portable_history_account(
    account_svc: &AccountService,
    mut request: AgySelectionRequest<'_>,
    unavailable: &mut Vec<i64>,
    last_error: &mut Option<AppError>,
) -> Result<(usize, Account, SchedulingRequest), AppError> {
    loop {
        let receipt_account = request
            .receipt_account
            .filter(|account| !unavailable.contains(account));
        request.receipt_account = receipt_account;
        match account_svc
            .select_agy_history_account(request, unavailable)
            .await
        {
            Ok(selected) => return Ok(selected),
            Err(
                error @ (AppError::ServiceUnavailable(_)
                | AppError::NotFound
                | AppError::TooManyRequests(_)
                | AppError::AdmissionLimited { .. }),
            ) if receipt_account.is_some() => {
                // 整体请求已到截止时刻时不再无谓重选，直接返回限流错误。
                if matches!(error, AppError::AdmissionLimited { .. })
                    && Instant::now() >= request.deadline
                {
                    return Err(error);
                }
                unavailable.push(receipt_account.expect("已有原账号"));
                *last_error = Some(error);
            }
            Err(error @ AppError::ServiceUnavailable(_)) => {
                return Err(last_error.take().unwrap_or(error));
            }
            Err(error) => return Err(error),
        }
    }
}

/// 处理账号发送器返回非 2xx 响应时的工具回执写前撤回与观测收尾。
/// 仅当发送器签发可信 `before-send`（或旧发送器对历史分叉返回 422）时撤回本次发送权，避免误锁 409。
/// @param upstream 账号发送器的非 2xx HTTP 响应。
/// @param submit_history_fork 本次请求是否携带历史分叉字段。
/// @param claim 当前持有的工具续轮认领（如有）。
/// @param observation 本次尝试诊断观测器（如有）。
/// @return 固定返回 503 `AGY账号发送器拒绝请求`（撤回存储失败时返回存储错误）。
pub(super) async fn finish_agy_sender_rejection(
    upstream: &reqwest::Response,
    submit_history_fork: bool,
    claim: Option<&mut ContinuationClaim>,
    observation: Option<&mut AgyAttemptTrace>,
) -> AppError {
    if runtime_transport::agy_rejected_before_send(upstream, submit_history_fork)
        && let Some(claim) = claim
        && let Err(error) = claim.restore_unsent().await
    {
        return error;
    }
    if let Some(observer) = observation {
        observer.finish("upstream_error", Some("sender_rejection"));
    }
    AppError::ServiceUnavailable("AGY账号发送器拒绝请求".into())
}

enum AgyAdmissionError {
    Draining,
    Error(AppError),
}

async fn acquire_admission_raw(
    account_svc: &AccountService,
    account: &Account,
    deadline: Instant,
    continuation: bool,
) -> Result<Arc<Admission>, AgyAdmissionError> {
    let queue = account_svc
        .get_or_create_queue(account.id, account.concurrency)
        .await;
    let timeout = deadline.saturating_duration_since(Instant::now());
    let slot = if continuation {
        queue
            .acquire_tui(timeout, DEFAULT_REQUEST_SLOT_UNITS, true)
            .await
    } else {
        queue.acquire(timeout, DEFAULT_REQUEST_SLOT_UNITS).await
    }
    .map_err(|error| match error {
        crate::service::account::QueueWaitError::Draining => AgyAdmissionError::Draining,
        _ => AgyAdmissionError::Error(AppError::AdmissionLimited { retry_after: 1 }),
    })?;
    Ok(Arc::new(Admission {
        _slot: slot,
        credentials: account_svc
            .upstream_activity(account.id)
            .await
            .map_err(AgyAdmissionError::Error)?,
        _maintenance: system_update::admission().map_err(AgyAdmissionError::Error)?,
    }))
}

async fn acquire_admission_with_continuation(
    account_svc: &AccountService,
    account: &Account,
    deadline: Instant,
    continuation: bool,
) -> Result<Arc<Admission>, AppError> {
    acquire_admission_raw(account_svc, account, deadline, continuation)
        .await
        .map_err(|error| match error {
            AgyAdmissionError::Draining => AppError::AdmissionLimited { retry_after: 1 },
            AgyAdmissionError::Error(err) => err,
        })
}

pub(super) async fn acquire_admission(
    account_svc: &AccountService,
    account: &Account,
    deadline: Instant,
) -> Result<Arc<Admission>, AppError> {
    acquire_admission_with_continuation(account_svc, account, deadline, false).await
}

pub(super) async fn replay_response(
    replay: impl Into<ReplayHandle>,
    streaming: bool,
    protocol: ResponseProtocol,
    model: &str,
    request_has_safeguard: bool,
) -> Result<Response, AppError> {
    let handle = replay.into();
    let replay: Arc<ToolReplay> = Arc::clone(&handle);
    let trace = diagnostics::current_trace();
    if let Some(trace) = trace.as_ref() {
        let attempt = replay.attempt();
        let state = match &attempt {
            Some(attempt) if attempt.model_observed => "model_observed",
            Some(_) => "sending",
            None => "preparing",
        };
        trace.agy_replayed(
            replay.account_id,
            &replay.request_id,
            attempt.as_ref().map(|value| value.id.as_str()),
            state,
        );
    }
    if let Some(error) = replay.response_error() {
        return Err(error);
    }
    let deadline = replay.deadline();
    let stream = handle.into_stream().inspect(move |frame| {
        if frame.is_err()
            && let Some(trace) = trace.as_ref()
        {
            trace.agy_replay_failed();
        }
    });
    let response = gemini_response_with_safeguard(
        stream,
        deadline,
        None,
        streaming,
        protocol,
        model,
        SafeguardModeSource::Replay {
            replay: replay.clone(),
            request_has_safeguard,
        },
    )
    .await?;
    Ok(if streaming && replay.tui_sse_keepalive() {
        keepalive::wrap(response)
    } else {
        response
    })
}

/// 区分单次生成与共享回放的 `AutoModeSafeguardMode` 来源；共享回放在收到首帧后读取冻结配置并按当前声明资格决定是否启用。
pub(super) enum SafeguardModeSource {
    Fixed(AutoModeSafeguardMode),
    Replay {
        replay: Arc<ToolReplay>,
        request_has_safeguard: bool,
    },
}

impl SafeguardModeSource {
    fn resolve(&self) -> AutoModeSafeguardMode {
        match self {
            Self::Fixed(mode) => *mode,
            Self::Replay {
                replay,
                request_has_safeguard,
            } => {
                if *request_has_safeguard {
                    replay.safeguard_mode()
                } else {
                    AutoModeSafeguardMode::Passthrough
                }
            }
        }
    }
}

/// 仅测试使用的 6 参数便捷封装（缺省透传，保持既有单测简洁）。
/// @param frames 响应帧。@param deadline 原截止。@param first_output_deadline 首个有效帧截止。
/// @param streaming 是否返回事件流。@param protocol 入口协议。@param model 公开模型。
/// @return HTTP 响应或首帧前错误。
#[cfg(test)]
pub(super) async fn gemini_response(
    frames: impl Stream<Item = Result<Value, AppError>> + Send + 'static,
    deadline: Instant,
    first_output_deadline: Option<Instant>,
    streaming: bool,
    protocol: ResponseProtocol,
    model: &str,
) -> Result<Response, AppError> {
    gemini_response_with_safeguard(
        frames,
        deadline,
        first_output_deadline,
        streaming,
        protocol,
        model,
        SafeguardModeSource::Fixed(AutoModeSafeguardMode::Passthrough),
    )
    .await
}

/// 首发与重读使用相同的公开 SSE 和 JSON 聚合，并按冻结模式在 Messages 出口执行 `safeguard_results` 兜底。
/// @param frames 响应帧。@param deadline 原截止。@param first_output_deadline 首个有效帧截止。
/// @param streaming 是否返回事件流。@param protocol 入口协议。@param model 公开模型。
/// @param safeguard_source 冻结的安检兜底模式来源。@return HTTP 响应或首帧前错误。
pub(super) async fn gemini_response_with_safeguard(
    frames: impl Stream<Item = Result<Value, AppError>> + Send + 'static,
    deadline: Instant,
    first_output_deadline: Option<Instant>,
    streaming: bool,
    protocol: ResponseProtocol,
    model: &str,
    safeguard_source: SafeguardModeSource,
) -> Result<Response, AppError> {
    let messages_stream = streaming && matches!(protocol, ResponseProtocol::Messages);
    // 同一续轮可能改用另一种响应格式重读。私有工具开始帧只交给 Messages SSE。
    let mut frames = Box::pin(
        frames
            .filter(move |frame| {
                ready(
                    messages_stream
                        || !frame
                            .as_ref()
                            .is_ok_and(|frame| {
                                frame.get(messages::TOOL_START).is_some()
                                    || frame.get(messages::PROGRESS_PING).is_some()
                            }),
                )
            })
            .fuse(),
    );
    let mut output = Value::Null;
    let mut size = 0;
    loop {
        let frame = timeout_at(first_output_deadline.unwrap_or(deadline), frames.next())
            .await
            .map_err(|_| {
                if first_output_deadline.is_some() {
                    diagnostics::error_stage("first_output_timeout");
                    agy_first_output_timeout()
                } else {
                    AppError::ServiceUnavailable("AGY响应超时".into())
                }
            })?;
        let Some(frame) = frame else {
            if response_terminal(&output) {
                break;
            }
            return Err(AppError::BadGateway("AGY响应提前结束".into()));
        };
        let frame = frame?;
        if messages_stream && frame.get(messages::PROGRESS_PING).is_some() {
            // 用量仍留在首个消息中。进度事件本身不生成模型内容或公开用量。
            aggregate_bounded(&mut output, &mut size, frame)?;
            break;
        }
        let deliverable = response_ready(&frame, protocol);
        if deliverable && output.is_null() {
            output = frame;
            break;
        }
        // 只包含用量或结束原因时等控制结果。已经交付真实内容的流仍即时发送。
        aggregate_bounded(&mut output, &mut size, frame)?;
        if deliverable {
            break;
        }
    }
    let safeguard_mode = safeguard_source.resolve();
    if streaming {
        let stream = futures_util::stream::once(async { Ok(output) }).chain(frames);
        if matches!(protocol, ResponseProtocol::Messages) {
            let response = messages::stream_response(stream, model.to_owned());
            return Ok(
                safeguard_fallback::apply_safeguard_fallback(response, safeguard_mode).await,
            );
        }
        let stream = stream.map(|event| {
            let value = match event {
                Ok(value) => value,
                Err(
                    error @ (AppError::AgyUpstreamQuota
                    | AppError::AgyControl(_)
                    | AppError::AgyProvider { .. }
                    | AppError::AgyTuiSession { .. }
                    | AppError::AgyToolContinuationTerminal { .. }
                    | AppError::AgyToolResponseExpired
                    | AppError::AgyToolReplayUnavailable),
                ) => gemini_error_body(error).1,
                Err(_) => {
                    json!({"error":{"code":503,"status":"UNAVAILABLE","message":"AGY原生请求失败"}})
                }
            };
            Ok::<Bytes, IoError>(Bytes::from(format!("data: {value}\n\n")))
        });
        return Ok((
            [
                ("content-type", "text/event-stream"),
                ("cache-control", "no-cache"),
            ],
            Body::from_stream(stream),
        )
            .into_response());
    }
    while let Some(event) = timeout_at(deadline, frames.next())
        .await
        .map_err(|_| AppError::BadGateway("AGY响应超时".into()))?
    {
        aggregate_bounded(&mut output, &mut size, event?)?;
    }
    Ok(match protocol {
        ResponseProtocol::Gemini => Json(output).into_response(),
        ResponseProtocol::Messages => {
            let response = messages::json_response(&output, model);
            safeguard_fallback::apply_safeguard_fallback(response, safeguard_mode).await
        }
    })
}

pub(super) fn response_ready(frame: &Value, protocol: ResponseProtocol) -> bool {
    if matches!(protocol, ResponseProtocol::Messages) && frame.get(messages::TOOL_START).is_some() {
        return true;
    }
    frame["candidates"][0]["content"]["parts"]
        .as_array()
        .into_iter()
        .flatten()
        .any(|part| match protocol {
            ResponseProtocol::Messages => messages::deliverable_part(part),
            ResponseProtocol::Gemini => part.as_object().is_some_and(|part| {
                part.iter().any(|(key, value)| {
                    if key == "text" {
                        value.as_str().is_some_and(|text| !text.trim().is_empty())
                    } else {
                        key != "thought" && !value.is_null()
                    }
                })
            }),
        })
}

/// 计算 V2 流式生成的首个有效输出截止，从准备与调度准入完成后起算，避免节点维护等待挤占首字预算。
/// @param attempt_started 准备与准入完成、即将派发上游时的单调时刻。
/// @param send_deadline 本轮上游生成的总截止。
/// @param streaming 是否为流式响应。
/// @param search 是否为独立联网搜索。
/// @param is_agy_tui 是否使用 AGY V2 后端。
/// @param auxiliary Messages 辅助请求类型；主对话与 `/compact` 压缩流放宽至 240s，其余轻量辅助请求保持 120s。
/// @return 需要首帧超时保护时的单调截止，否则返回 `None`。
pub(super) fn agy_first_output_deadline(
    attempt_started: Instant,
    send_deadline: Instant,
    streaming: bool,
    search: bool,
    is_agy_tui: bool,
    auxiliary: MessagesAuxiliary,
) -> Option<Instant> {
    let timeout = if matches!(
        auxiliary,
        MessagesAuxiliary::None | MessagesAuxiliary::Compaction
    ) {
        // AGY TUI 思考阶段不向网关透出可见内容，高思考档位主对话与大上下文 /compact 首输出常超过 120s；
        // 放宽至 240s 对齐工具续轮与非流式预算，避免误杀已进入推理步的首轮并触发防重 409。
        AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT
    } else {
        AGY_TUI_FIRST_OUTPUT_TIMEOUT
    };
    (streaming && !search && is_agy_tui).then(|| send_deadline.min(attempt_started + timeout))
}

pub(super) fn agy_first_output_timeout() -> AppError {
    AppError::ServiceUnavailable("AGY首帧等待超时".into())
}

/// 已送达结果的原生生成到期。@return 客户端可重试的超时错误。
pub(super) fn agy_generation_timeout() -> AppError {
    AppError::ServiceUnavailable("AGY原生生成超时".into())
}

pub(super) fn response_terminal(frame: &Value) -> bool {
    prompt_blocked(frame)
        || frame["candidates"][0]["finishReason"]
            .as_str()
            .is_some_and(|reason| !matches!(reason, "" | "FINISH_REASON_UNSPECIFIED"))
}

pub(super) fn prompt_blocked(frame: &Value) -> bool {
    frame["promptFeedback"]["blockReason"]
        .as_str()
        .is_some_and(|reason| !matches!(reason, "" | "BLOCK_REASON_UNSPECIFIED"))
}

pub(super) fn aggregate_bounded(output: &mut Value, size: &mut usize, frame: Value) -> Result<(), AppError> {
    *size += serde_json::to_vec(&frame)
        .map_err(|_| AppError::BadGateway("Gemini 响应无效".into()))?
        .len();
    if *size > FRAME_LIMIT {
        return Err(AppError::BadGateway("AGY响应超过聚合上限".into()));
    }
    aggregate(output, frame)
}
