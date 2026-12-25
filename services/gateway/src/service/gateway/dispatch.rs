//! GatewayService 请求鉴权、准入、会话重写与主路由分发实现。

use super::*;

impl GatewayService {

    /// 构造本次请求的上游 session 改写上下文。
    ///
    /// @param account 已选定且通过 admission 的账号。
    /// @param path 当前请求路径。
    /// @param body_map 原始下游请求体。
    /// @param client_type 当前客户端类型。
    /// @param explicit_session 原生入口已校验的头部会话；legacy 传空。
    /// @param telemetry_principal 事件请求的已鉴权主体。
    /// @return 返回主请求 override 和 telemetry 只读映射表。
    pub(super) async fn build_upstream_session_rewrite(
        &self,
        account: &Account,
        path: &str,
        body_map: &serde_json::Value,
        client_type: ClientType,
        explicit_session: Option<&str>,
        telemetry_principal: Option<i64>,
    ) -> UpstreamSessionRewrite {
        let mut rewrite = UpstreamSessionRewrite::default();
        if path == "/v1/messages" && client_type == ClientType::ClaudeCode {
            if let Some(real_session_id) = explicit_session
                .map(str::to_string)
                .or_else(|| extract_session_id_from_body(body_map))
            {
                match self
                    .account_svc
                    .resolve_upstream_session_pool(account, &real_session_id, true)
                    .await
                {
                    Ok(Some(resolved)) => {
                        let upstream_log = resolved
                            .upstream_session_id
                            .as_ref()
                            .map(|session| short_hash_for_log(session.as_bytes()))
                            .unwrap_or_else(|| "none".into());
                        info!(
                            "upstream session pool account={} capacity={} action={} active={} real={} upstream={}",
                            account.id,
                            account.upstream_session_pool_size,
                            resolved.action.as_str(),
                            resolved.active_count,
                            short_hash_for_log(real_session_id.as_bytes()),
                            upstream_log
                        );
                        rewrite.message = Some(resolved);
                    }
                    Ok(None) => {}
                    Err(e) => {
                        warn!(
                            "upstream session pool failed open: account={} real={} error={}",
                            account.id,
                            short_hash_for_log(real_session_id.as_bytes()),
                            e
                        );
                    }
                }
            }
        } else if is_event_logging_path(path)
            && ((account.upstream_session_pool_enabled && account.upstream_session_pool_size > 0)
                || account.request_backend == TUI_V2)
        {
            for real_session_id in collect_telemetry_session_ids(body_map) {
                match self
                    .account_svc
                    .lookup_upstream_session_for_event(
                        account,
                        &real_session_id,
                        telemetry_principal,
                    )
                    .await
                {
                    Ok(Some(upstream_session_id)) => {
                        rewrite
                            .telemetry_session_map
                            .insert(real_session_id, upstream_session_id);
                    }
                    Ok(None) => {}
                    Err(e) => {
                        warn!(
                            "upstream session pool telemetry map failed open: account={} real={} error={}",
                            account.id,
                            short_hash_for_log(real_session_id.as_bytes()),
                            e
                        );
                    }
                }
            }
        }
        rewrite
    }

    /// 获取账号执行槽位，并在槽位到手后才预占 RPM。
    ///
    /// @param account 目标账号。
    /// @param sticky_account 当前请求是否命中粘性会话账号。
    /// @param session_hash 会话哈希，仅用于 RPM 日志。
    /// @param timeout 并发槽位等待超时时间。
    /// @param slot_units 当前请求需要占用的内部并发单位数。
    /// @return 成功返回槽位 permit 与实际槽位等待耗时；失败返回队列或 RPM admission 错误。
    pub(super) async fn acquire_account_admission(
        &self,
        account: &Account,
        sticky_account: bool,
        session_hash: &str,
        timeout: std::time::Duration,
        slot_units: u32,
    ) -> Result<GatewayAccountAdmission, GatewayAdmissionError> {
        let t_slot = std::time::Instant::now();
        let work_admission = self
            .account_svc
            .work_controls
            .admit(account.id)
            .await
            .map_err(GatewayAdmissionError::Rpm)?;
        let queue = self
            .account_svc
            .get_or_create_queue(account.id, account.concurrency)
            .await;
        let permit = queue
            .acquire(timeout, slot_units)
            .await
            .map_err(GatewayAdmissionError::Queue)?;
        let slot_wait = t_slot.elapsed();

        // RPM 表示即将发往上游的请求数；排队阶段不能提前消耗 RPM。
        if let Err(e) = self
            .account_svc
            .acquire_account_rpm(account, sticky_account, session_hash)
            .await
        {
            return Err(GatewayAdmissionError::Rpm(e));
        }

        Ok(GatewayAccountAdmission {
            permit: permit.with_work_admission(work_admission),
            slot_wait,
        })
    }

    /// 使用请求级期限取得 v3 并发许可，不提前消耗发送预算。
    /// @param account 当前账号。
    /// @param request 冻结的请求期限和状态租约。
    /// @param slot_units 请求的加权单位。
    /// @param tui 当前 V2 请求是否为已绑定原回执，其他路径留空。
    /// @return 随流存活的许可或明确本地 429。
    pub(super) async fn acquire_v3_admission(
        &self,
        account: &Account,
        request: &SchedulingRequest,
        slot_units: u32,
        tui: Option<bool>,
    ) -> Result<GatewayAccountAdmission, GatewayAdmissionError> {
        let started = std::time::Instant::now();
        let work_admission = self
            .account_svc
            .work_controls
            .admit(account.id)
            .await
            .map_err(GatewayAdmissionError::Rpm)?;
        request.phase(RequestPhase::WaitingConcurrency);
        let queue = await_preparation(
            Some(request),
            self.account_svc
                .get_or_create_queue(account.id, account.concurrency),
        )
        .await
        .map_err(GatewayAdmissionError::Rpm)?;
        let timeout = request.remaining().map_err(GatewayAdmissionError::Rpm)?;
        let permit = match tui {
            Some(continuation) => queue.acquire_tui(timeout, slot_units, continuation).await,
            None => queue.acquire(timeout, slot_units).await,
        }
        .map_err(|error| match error {
            QueueWaitError::Closed | QueueWaitError::Draining => GatewayAdmissionError::Queue(error),
            _ => GatewayAdmissionError::Rpm(AppError::AdmissionLimited { retry_after: 1 }),
        })?;
        request.phase(RequestPhase::Preparing);
        Ok(GatewayAccountAdmission {
            permit: permit
                .with_scheduling_request(request.clone())
                .with_work_admission(work_admission),
            slot_wait: started.elapsed(),
        })
    }

    /// 按当前设置移除 Messages 正文中禁用的客户端工具。
    /// @param body 已解析的正文，命中时原地改写。
    /// @return 是否移除了声明。强制工具选择无法满足时返回本地 400 响应。
    pub(super) async fn filter_blocked_client_tools(&self, body: &mut JsonValue) -> Result<bool, Response> {
        let blocked = self.blocked_client_tools.read().await;
        remove_blocked_client_tools(body, &blocked).map_err(|message| {
            diagnostics::error_stage("client_tools");
            anthropic_error_response(StatusCode::BAD_REQUEST, "invalid_request_error", &message)
        })
    }

    /// 过滤 Messages 入口正文，命中时按过滤后的结构重新序列化原始字节。
    /// @param body 已解析的正文。@param raw 解码后的入站字节。
    /// @return 后续各内核使用的字节，未命中时原样返回。强制工具选择无法满足时返回本地 400 响应。
    pub(super) async fn filter_messages_ingress(
        &self,
        body: &mut JsonValue,
        raw: Bytes,
    ) -> Result<Result<Bytes, Response>, AppError> {
        Ok(match self.filter_blocked_client_tools(body).await {
            Ok(true) => Ok(Bytes::from(serde_json::to_vec(body).map_err(|error| {
                AppError::Internal(format!("serialize filtered messages body: {error}"))
            })?)),
            Ok(false) => Ok(raw),
            Err(response) => Err(response),
        })
    }

    /// 将 2.1.352+ 代理/自定义 CA 客户端可能发出的 `/v1/messages/` 与 `/v1/messages/count_tokens/`
    /// 归一化为标准无尾斜杠路径。
    /// @param path 原始 HTTP 请求路径。@return 归一化后的路径。
    pub(super) fn normalize_messages_path(path: &str) -> &str {
        match path {
            "/v1/messages/" => "/v1/messages",
            "/v1/messages/count_tokens/" => COUNT_TOKENS_PATH,
            _ => path,
        }
    }

    /// 执行已鉴权的公开请求，并允许已提交的 V2 工具轮等待首次响应头。
    /// @param req 入口请求。@param token 真实令牌。@return 公开网关响应。
    pub async fn handle_authenticated(
        self: Arc<Self>,
        mut req: Request,
        token: ApiToken,
    ) -> Response {
        if req.method() != Method::POST
            || Self::normalize_messages_path(req.uri().path()) != "/v1/messages"
            || !runtime_transport::tui_runtime_configured()
        {
            return self.handle_request(req, Some(&token)).await;
        }
        let before = BeforeHeaders::default();
        let cutover = req.extensions().get::<InferenceCutover>().cloned();
        req.extensions_mut().insert(before.clone());
        before
            .run(
                async move { self.handle_request(req, Some(&token)).await },
                cutover,
                || {
                    count_tokens_app_error_response(
                        runtime_transport::tui_submission_unknown_error(),
                    )
                },
            )
            .await
    }

    /// 核心网关逻辑 -- axum handler。
    /// @param req 已通过入口鉴权的请求。
    /// @param api_token 已校验的账号访问范围。
    /// @return 原有业务响应及可用的诊断关联头。
    pub async fn handle_request(&self, req: Request, api_token: Option<&ApiToken>) -> Response {
        let config = self.request_diagnostics_config().await;
        diagnostics::CURRENT_LOG_MODE
            .scope(
                config.mode,
                session_policy_block::scope(self.handle_request_with_diagnostics(
                    req,
                    api_token,
                    config.full_rejected_ingress,
                )),
            )
            .await
    }

    /// 在已冻结内容策略的作用域中装配诊断，保持独立存储的旁路性质。
    /// @param req 已鉴权请求。
    /// @param api_token 当前访问范围。
    /// @param full_rejected_ingress 是否保存完整拒绝正文。
    /// @return 包含关联标识的响应。
    pub(super) async fn handle_request_with_diagnostics(
        &self,
        req: Request,
        api_token: Option<&ApiToken>,
        full_rejected_ingress: bool,
    ) -> Response {
        let Some(store) = self
            .diagnostics_store
            .as_ref()
            .filter(|_| Self::normalize_messages_path(req.uri().path()) == "/v1/messages")
        else {
            return match self
                .handle_request_inner(req, api_token, full_rejected_ingress)
                .await
            {
                Ok(resp) => resp,
                Err(e) => {
                    if self.account_svc.scheduler().is_some() {
                        count_tokens_app_error_response(e)
                    } else {
                        e.into_response()
                    }
                }
            };
        };
        let trace = TraceContext::new(store.clone()).with_cutover(req.extensions().get().cloned());
        trace.remember_ingress(
            req.headers(),
            api_token.map_or("", |token| token.token.as_str()),
            full_rejected_ingress,
        );
        let guard = RequestTraceGuard::new(trace.clone());
        let response = match CURRENT_TRACE
            .scope(
                trace,
                self.handle_request_inner(req, api_token, full_rejected_ingress),
            )
            .await
        {
            Ok(resp) => resp,
            Err(e) => {
                guard.error(&e);
                if self.account_svc.scheduler().is_some() {
                    count_tokens_app_error_response(e)
                } else {
                    e.into_response()
                }
            }
        };
        guard.wrap(response)
    }

    /// 对已通过入口鉴权的 Claude Messages 执行公共设置。
    /// @param body 入站逻辑正文。@param headers 入站头。@param client_type 客户端形状。
    /// @param profile 入口快照。@param auxiliary 已识别的独立辅助会话。
    /// @return 本地响应或继续原生转发；调用前尚未选号或分配容量。
    pub(super) async fn preprocess_claude_messages(
        &self,
        body: &JsonValue,
        headers: &HashMap<String, String>,
        client_type: ClientType,
        profile: &ClaudeCodeProfile,
        auxiliary: Option<&str>,
    ) -> Result<Option<Response>, AppError> {
        // 工具结果由原会话消费。即使正文像探针也不能用本地响应结束这一轮。
        if tui_tool_history::has_result(body)
            || body["model"]
                .as_str()
                .is_none_or(|model| model.trim().is_empty())
            || body.get("stream").is_some_and(|stream| !stream.is_boolean())
        {
            return Ok(None);
        }
        let prefill = {
            let config = self.assistant_prefill_intercept_config.read().await;
            assistant_prefill_target(body, &config.models).map(|model| {
                (
                    "assistant_prefill",
                    config.enabled.then(|| assistant_prefill_intercept_response(model)),
                )
            })
        };
        let (policy, response) = if let Some(prefill) = prefill {
            prefill
        } else {
            let status = {
                let config = self.cli_bg_status_classifier_config.read().await;
                (messages_without_tools(body)
                    && is_cli_bg_status_classifier_request(
                        "/v1/messages", headers, body, client_type, &config.models,
                    ))
                    .then_some(config.mode)
            };
            if let Some(mode) = status {
                log_cli_bg_status_classifier_hit(
                    mode,
                    headers,
                    body,
                    detect_claude_code_status_classifier_request(
                        "/v1/messages", headers, body, client_type,
                    ),
                );
                let response = (mode == CliBgStatusClassifierMode::Mock)
                    .then(|| mock_cli_bg_status_classifier_response(body))
                    .transpose()?;
                ("cli_bg_status", response)
            } else {
                let kind = detect_auto_mode_classifier_request("/v1/messages", body, client_type)
                    .or_else(|| {
                        // 离席摘要透传到 CC V2 时复用 SUGGESTION_SESSION_PREFIX 保持滚动升级与容器兼容，
                        // 预处理需先识别离席摘要，避免误归入 suggestion_enabled 开关。
                        if client_type == ClientType::ClaudeCode && is_tui_away_summary(body, true) {
                            Some(WarmupInterceptType::AwaySummary)
                        } else {
                            match auxiliary {
                                Some(TITLE_SESSION_PREFIX) => Some(WarmupInterceptType::JsonTitle),
                                Some(SUGGESTION_SESSION_PREFIX) => {
                                    Some(WarmupInterceptType::Suggestion)
                                }
                                _ => detect_warmup_intercept(body, client_type, profile),
                            }
                        }
                    });
                let Some(kind) = kind else {
                    return Ok(None);
                };
                return self.preprocess_warmup(kind, body).await;
            }
        };
        let response = match response {
            Some(response)
                if response.status() == StatusCode::OK
                    && crate::service::rewriter::has_dangerous_tool_use_safeguard(body) =>
            {
                let mode = self
                    .warmup_intercept_config
                    .read()
                    .await
                    .auto_mode_safeguard_mode;
                Some(Self::apply_local_safeguard_fallback(response, body, mode).await)
            }
            other => other,
        };
        record_preprocessing(policy, response.as_ref());
        Ok(response)
    }

    pub(super) async fn preprocess_warmup(
        &self,
        kind: WarmupInterceptType,
        body: &JsonValue,
    ) -> Result<Option<Response>, AppError> {
        let config = *self.warmup_intercept_config.read().await;
        let enabled = match kind {
            WarmupInterceptType::TextTitle | WarmupInterceptType::JsonTitle => config.title_enabled,
            WarmupInterceptType::Suggestion => config.suggestion_enabled,
            WarmupInterceptType::AwaySummary => config.away_summary_enabled,
            WarmupInterceptType::HaikuProbe => config.haiku_probe_enabled,
            WarmupInterceptType::AutoModeClassifierStage1
            | WarmupInterceptType::AutoModeClassifierStage2 => {
                auto_mode_classifier_mode_for_type(config, kind).intercepts_upstream()
            }
        };
        let response = enabled
            .then(|| warmup_intercept_response(kind, config, body))
            .transpose()?;
        let response = match response {
            Some(response) => Some(
                Self::apply_local_safeguard_fallback(response, body, config.auto_mode_safeguard_mode)
                    .await,
            ),
            None => None,
        };
        record_preprocessing(kind.as_str(), response.as_ref());
        Ok(response)
    }

    /// 为声明了 `dangerous_tool_use` 的本地预处理 200 响应补齐缺失的 `safeguard_results`。
    ///
    /// Claude Code 的分叉辅助请求（如 `prompt_suggestion`、`away_summary`）会继承主会话的
    /// `safeguards` 以复用缓存前缀；若本地 mock 返回不含 `safeguard_results` 的响应，客户端
    /// 会在 `message_stop` 永久锁存该进程为服务端分类器不可用并回退本地分类器。
    ///
    /// @param response 本地构造的 HTTP 响应。
    /// @param body 入站逻辑请求体。
    /// @param config_mode 当前生效的 `intercept_auto_mode_safeguard_mode`。
    /// @return 原样透传或已补齐 `safeguard_results` 的响应。
    async fn apply_local_safeguard_fallback(
        response: Response,
        body: &JsonValue,
        config_mode: AutoModeSafeguardMode,
    ) -> Response {
        if !config_mode.is_active()
            || !crate::service::rewriter::has_dangerous_tool_use_safeguard(body)
        {
            return response;
        }
        safeguard_fallback::apply_safeguard_fallback(response, config_mode).await
    }

    pub(super) async fn handle_request_inner(
        &self,
        req: Request,
        api_token: Option<&ApiToken>,
        full_egress: bool,
    ) -> Result<Response, AppError> {
        let req_start = std::time::Instant::now();
        let method = req.method().clone();
        let path = Self::normalize_messages_path(req.uri().path()).to_string();
        let query = req.uri().query().unwrap_or("").to_string();
        let messages_request = method == Method::POST && path == "/v1/messages";
        let metadata_request = runtime_transport::direct_claude_metadata_request(method.as_str(), &path)
            && reqwest::Url::parse(&upstream_url_with_base(&self.upstream_base, &path, &query))
                .is_ok_and(|url| runtime_transport::direct_claude_metadata_request(method.as_str(), url.path()));
        let gemini = req.extensions().get::<Arc<GeminiService>>().cloned();
        let cutover: Option<InferenceCutover> = req.extensions().get().cloned();
        let before_headers = req.extensions().get::<BeforeHeaders>().cloned();
        let update_activity = req.extensions().get::<Arc<UpdateActivity>>().cloned();

        let mut native_header_map = req.headers().clone();
        let tui_ingress_headers = (path == "/v1/messages"
            && diagnostics::current_log_mode() == RequestLogMode::Debug)
            .then(|| native_header_map.clone());
        // 提取 header
        let mut headers = extract_headers(req.headers());
        let ua = headers
            .get("User-Agent")
            .or_else(|| headers.get("user-agent"))
            .cloned()
            .unwrap_or_default();

        let (request_profile, default_tls_profile) = {
            let snapshot = self.access_profile_config.read().await;
            if let Err(rejection) = snapshot.policy.check_user_agent(&ua) {
                drop(snapshot);
                diagnostics::error_stage("access_policy");
                warn!(
                    "access policy rejected request: setting={} reason={}",
                    rejection.setting, rejection.reason
                );
                if diagnostics::observes_rejected_ingress() {
                    // 原准入已判定拒绝。只在短预算内观察已经送达的 Debug 正文。
                    let observe = async {
                        if let Ok(encoding) = RequestBodyEncoding::from_headers(&native_header_map)
                            && let Ok(raw) =
                                axum::body::to_bytes(req.into_body(), INGRESS_BODY_LIMIT).await
                            && let Ok(decoded) = encoding.decode(raw).await
                        {
                            diagnostics::remember_ingress_body(&decoded);
                        }
                    };
                    let _ = tokio::time::timeout(Duration::from_millis(250), observe).await;
                }
                return Ok(access_policy_error_response(&rejection));
            }
            // 准入通过后，在同一个读锁内冻结；body 与重试不重新决定画像。
            (
                snapshot.selection.resolve(&ua),
                snapshot.selection.default_tls_profile(),
            )
        };

        diagnostics::profile_selection(request_profile.is_some());

        // 从原始多值头冻结编码链，解码必须先于正文策略和账号相关副作用。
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
            Err(error) => {
                return Err(AppError::BadRequest(format!(
                    "failed to read body: {}",
                    error
                )));
            }
        };
        let body_bytes = match request_encoding.decode(body_bytes).await {
            Ok(bytes) => bytes,
            Err(error) => return Ok(request_body_codec_error_response(error)),
        };

        diagnostics::remember_ingress_body(&body_bytes);
        // 解析请求体
        let mut body_map: serde_json::Value = if body_bytes.is_empty() {
            serde_json::json!({})
        } else {
            serde_json::from_slice(&body_bytes).unwrap_or(serde_json::json!({}))
        };
        // 在分流到 CC V1/V2 与 AGY V1/V2 之前统一移除禁用工具，各内核和回执只看到过滤后的正文。
        let body_bytes = if messages_request {
            match self
                .filter_messages_ingress(&mut body_map, body_bytes)
                .await?
            {
                Ok(bytes) => bytes,
                Err(response) => return Ok(response),
            }
        } else {
            body_bytes
        };

        let request_has_safeguard =
            messages_request && crate::service::rewriter::has_dangerous_tool_use_safeguard(&body_map);
        let safeguard_config_mode = if messages_request {
            self.warmup_intercept_config
                .read()
                .await
                .auto_mode_safeguard_mode
        } else {
            AutoModeSafeguardMode::Passthrough
        };
        let safeguard_mode = if request_has_safeguard {
            safeguard_config_mode
        } else {
            AutoModeSafeguardMode::Passthrough
        };

        let agy = gemini.zip(api_token).filter(|_| {
            method == Method::POST
                && path == "/v1/messages"
                && body_map["model"]
                    .as_str()
                    .is_some_and(is_antigravity_messages_model)
        });
        if let Some((service, token)) = agy {
            let session = RequestSession::agy_messages(token.id, &native_header_map, &body_map);
            let (session, auxiliary) = agy_messages_session(session, &native_header_map, &body_map);
            diagnostics::request_context(
                "antigravity",
                "anthropic_messages",
                body_map["model"].as_str(),
            );
            diagnostics::record_request_session(&session, session.derived());
            if let Some(response) = self
                .session_policy_block_svc
                .begin(token.id, &body_map)
                .await?
            {
                return Ok(response);
            }
            use gemini::MessagesAuxiliary;
            let client_type = detect_client_type(&ua, &path, &body_map);
            let warmup = detect_auto_mode_classifier_request("/v1/messages", &body_map, client_type)
                .or_else(|| match auxiliary {
                    MessagesAuxiliary::JsonTitle => Some(WarmupInterceptType::JsonTitle),
                    MessagesAuxiliary::TextTitle => Some(WarmupInterceptType::TextTitle),
                    MessagesAuxiliary::Suggestion => Some(WarmupInterceptType::Suggestion),
                    MessagesAuxiliary::AwaySummary => Some(WarmupInterceptType::AwaySummary),
                    MessagesAuxiliary::QuotaProbe
                        if client_type == ClientType::ClaudeCode
                            && single_user_text(&body_map).is_some() =>
                    {
                        Some(WarmupInterceptType::HaikuProbe)
                    }
                    MessagesAuxiliary::None
                    | MessagesAuxiliary::Compaction
                    | MessagesAuxiliary::QuotaProbe
                    | MessagesAuxiliary::SideQuery => None,
                });
            if token.status == ApiTokenStatus::Active
                && let Some(kind) = warmup
                && let Some(response) = self.preprocess_warmup(kind, &body_map).await?
            {
                return Ok(response);
            }
            return Ok(gemini::generate_messages(
                service,
                self.account_svc.clone(),
                token.clone(),
                MessagesIngress {
                    request: body_map,
                    raw: body_bytes,
                    headers: native_header_map,
                    session,
                    auxiliary,
                    started: req_start.into(),
                    cutover,
                    full_egress,
                    safeguard_config_mode,
                    request_has_safeguard,
                },
            )
            .await);
        }

        let scheduler = self
            .account_svc
            .scheduler()
            .filter(|_| path == "/v1/messages");
        let routing_session_header = native_header_map.get(SESSION_HEADER).cloned();
        let session = (path == "/v1/messages").then(|| {
            let token_id = scheduler.map(|_| api_token.map_or(0, |token| token.id));
            let session = RequestSession::claude(token_id, &native_header_map, &body_map);
            diagnostics::claude_request_session(&session, &body_map);
            native_header_map.remove(SESSION_HEADER);
            headers.remove(SESSION_HEADER);
            session
        });

        if path == "/v1/messages" {
            if let Some(response) = self
                .session_policy_block_svc
                .begin(api_token.map_or(0, |token| token.id), &body_map)
                .await?
            {
                diagnostics::settings_preprocessing("session_policy_block", true);
                return Ok(response);
            }
        }

        if path.starts_with("/v1/messages") && has_system_role_message(&body_map) {
            let allowed_models = self.system_role_models.read().await;
            let model = body_map
                .get("model")
                .and_then(|m| m.as_str())
                .unwrap_or_default();
            if !is_system_role_model_allowed(model, &allowed_models) {
                diagnostics::settings_preprocessing("system_role", true);
                diagnostics::error_stage("request_policy");
                return Ok(system_role_model_error_response(model, &allowed_models));
            }
        }

        // 检测客户端类型
        let client_type = detect_client_type(&ua, &path, &body_map);

        let original_session = session.as_ref().and_then(RequestSession::original);
        // 受管 WebSearch 只承接独立查询。会话中的供应商声明留给普通交互续轮筛选。
        let web_search = messages_request
            && body_map["messages"]
                .as_array()
                .is_some_and(|rows| rows.len() == 1)
            && body_map["tools"].as_array().is_some_and(|tools| {
                tools
                    .iter()
                    .any(|tool| tool["type"] == "web_search_20250305")
            });
        let auxiliary_session_prefix = if method == "POST"
            && path == "/v1/messages"
            && client_type == ClientType::ClaudeCode
            && original_session.is_some()
            && runtime_transport::tui_cli_format(&native_header_map) == Some("claude_code")
            && !native_header_map.contains_key("x-claude-code-agent-id")
            && native_session_candidate(
                native_header_map.get_all("x-claude-code-session-id").iter(),
                |value| value.to_str().ok(),
                &body_map,
            )
            .as_deref()
                == original_session
        {
            if is_tui_session_title(&body_map, false, TITLE_SYSTEM_SHAS) {
                Some(TITLE_SESSION_PREFIX)
            } else if is_tui_prompt_suggestion(&body_map, false, SUGGESTION_SHAS)
                || is_tui_away_summary(&body_map, false)
            {
                // 离席摘要与建议同样复用主会话历史与工具声明且仅返回纯文本，复用既有前缀以兼容运行中 CC V2 发送器与容器。
                Some(SUGGESTION_SESSION_PREFIX)
            } else if tui_tool_history::is_compaction(&body_map) {
                Some(COMPACT_SESSION_PREFIX)
            } else {
                None
            }
        } else {
            None
        };
        let compaction = auxiliary_session_prefix == Some(COMPACT_SESSION_PREFIX);
        let native_title = auxiliary_session_prefix == Some(TITLE_SESSION_PREFIX);
        let tui_subagent = client_type == ClientType::ClaudeCode
            && runtime_transport::tui_agent_header(&native_header_map)
                .is_ok_and(|hint| hint.is_some());
        let has_billing = runtime_transport::has_tui_billing_marker(&body_map);
        let tui_format = runtime_transport::tui_cli_format(&native_header_map);
        let permission_classifier = method == "POST"
            && path == "/v1/messages"
            && client_type == ClientType::ClaudeCode
            && has_billing
            && tui_format.is_some()
            && original_session.is_some_and(|value| !value.starts_with(SERVER_SESSION_PREFIX))
            && native_session_candidate(
                native_header_map.get_all("x-claude-code-session-id").iter(),
                |value| value.to_str().ok(),
                &body_map,
            ).as_deref() == original_session
            && is_tui_permission_classifier(&body_map);
        let native_receipt = client_type == ClientType::ClaudeCode
            && tui_format == Some("claude_code")
            && runtime_transport::has_tui_native_format(&body_map, tui_format);
        let native_agent_fork =
            tui_subagent && native_receipt && tui_tool_history::agent_receipt_question(&body_map);
        let summary_request = if tui_subagent {
            crate::service::agent_summary::messages_summary(&body_map)
        } else {
            None
        };
        let main_prompt = messages_request
            && auxiliary_session_prefix.is_none()
            && !tui_subagent
            && !permission_classifier;
        if messages_request
            && !compaction
            && summary_request.is_none()
            && let Some(response) = self
                .preprocess_claude_messages(
                    &body_map,
                    &headers,
                    client_type,
                    request_profile.unwrap_or_else(default_profile),
                    auxiliary_session_prefix,
                )
                .await?
        {
            return Ok(response);
        }

        // 生成会话哈希
        let session_hash =
            crate::service::account::generate_session_hash(&ua, &body_map, client_type);

        let scheduling_request = scheduler.zip(session.as_ref()).map(|(scheduler, session)| {
            scheduler.begin_with_key(
                session.key(),
                &DiagnosticParameters::from_request(&body_map),
            )
        });

        // 根据令牌限制构建账号过滤条件
        let (allowed_ids, blocked_ids) = if let Some(t) = api_token {
            (t.allowed_account_ids(), t.blocked_account_ids())
        } else {
            (vec![], vec![])
        };
        let summary = if !native_agent_fork
            && method == "POST"
            && path == "/v1/messages"
            && tui_subagent
            && runtime_transport::tui_runtime_configured()
            && let (Some(principal), Some(session)) = (api_token, original_session)
            && !session.starts_with(SERVER_SESSION_PREFIX)
            && body_map["model"].is_string()
            && body_map.get("stream").is_none_or(|v| v.is_boolean())
            && let Some((_, ids)) = summary_request.as_ref()
            && let Some(owner) = summary_account(
                &self.account_svc.tui_database(),
                principal.id,
                session,
                ids,
            )
            .await?
        {
            Some(owner)
        } else {
            None
        };
        let native_message_cache = *self.message_cache_control_rewrite.read().await;
        let tui_cache_ttl = {
            let modes = self.cache_control_ttls.read().await;
            if tui_subagent {
                modes.subagent
            } else {
                modes.main
            }
        };
        let native_disabled_thinking = self.disabled_thinking_rewrite.read().await.clone();
        let body_policy = runtime_transport::TuiBodyPolicy::new(
            native_message_cache,
            tui_cache_ttl,
            native_disabled_thinking.should_rewrite(&body_map),
        );
        let reconnect_key = if !compaction && summary.is_none()
            && method == "POST"
            && path == "/v1/messages"
            && runtime_transport::tui_runtime_configured()
            && let Some(token) = api_token
            && tui_tool_history::has_result(&body_map)
        {
            tui_reconnect::key(
                token.id,
                original_session,
                &body_map,
                &native_header_map,
                client_type == ClientType::ClaudeCode,
                body_policy,
                &query,
            )
            .ok()
        } else {
            None
        };
        let mut replay_route = reconnect_key
            .as_ref()
            .and_then(|key| self.tui_reconnects.route(key));
        if let Some((owner, backend)) = replay_route {
            // 响应缓存可能早于内核切换，按当前生效值决定是否接回。
            match self.account_svc.tui_backend(owner).await {
                Ok(state) if state.active == backend => {}
                Ok(_) | Err(AppError::NotFound) => replay_route = None,
                Err(error) => return Err(error),
            }
        }
        let fork_input = if let (Some(key), Some(token)) = (reconnect_key.as_ref(), api_token)
            && original_session.is_none_or(|session| !session.starts_with(SERVER_SESSION_PREFIX))
        {
            if let Some(body_session) = extract_session_id_from_body(&body_map)
                && let Some(header) = native_header_map
                    .get("x-claude-code-session-id")
                    .or(routing_session_header.as_ref())
                    .and_then(|value| value.to_str().ok())
                && header != body_session
            {
                return Err(AppError::BadRequest("V2 会话头与正文会话不符".into()));
            }
            Some((key, token.id, original_session))
        } else {
            None
        };
        let history_verified = tui_tool_history::result_ids(&body_map)
                .is_some_and(|ids| tui_tool_history::continuation_proof(&body_map, &ids).is_some());
        let stateless_fork = if let Some((key, principal, None)) = fork_input {
            receipt_fork(
                &self.account_svc.tui_database(),
                principal,
                None,
                &body_map,
                key,
                true,
            )
            .await?
        } else {
            None
        };
        let history_for = |account, source_distinct| {
            match fork_input {
                Some((key, principal, session)) if history_verified => {
                    Some(stateless_fork.as_ref().map_or_else(
                        || ReceiptFork::from_history(account, principal, session, key, &body_map),
                        |fork| fork.on_account(account),
                    ))
                }
                _ => None,
            }
            .map(ReceiptFork::retry_unreadable)
            .map(|fork| fork.after_source_rejection(source_distinct))
        };
        let mut fork = if let Some((key, principal, session)) = fork_input {
            receipt_fork(
                &self.account_svc.tui_database(),
                principal,
                session,
                &body_map,
                key,
                false,
            )
            .await?
            .map(ReceiptFork::retry_unreadable)
        } else {
            None
        };
        #[cfg(test)]
        tests::ReceiptRace::BeforeOwnerLookup.finish_parent().await;
        let tool_owner = if let Some(owner) = summary {
            Some(owner)
        } else if let Some((owner, _)) = replay_route {
            Some(owner)
        } else if let Some(fork) = &fork {
            Some(fork.account)
        } else if !compaction && method == "POST"
            && path == "/v1/messages"
            && runtime_transport::tui_runtime_configured()
            && let Some(principal) = api_token
        {
            let pool = self.account_svc.tui_database();
            let current =
                continuation_account(pool.clone(), (principal.id, original_session), &body_map)
                    .await;
            // 先读活动归属，再读恢复凭据。后台可能在两次读取间确认原进程退出。
            if reconnect_key.is_some()
                && let Some(row) = recovery_row(&pool, principal.id, original_session, &body_map)
                    .await
                    .inspect_err(|_| diagnostics::tui_admission_rejected("tui_recovery_lookup"))?
            {
                Some(row.account_id)
            } else if matches!(
                &current,
                Err(AppError::TuiReceiptCompleted(_) | AppError::TuiReceiptChanged(_))
            ) && let Some((key, principal, session)) = fork_input
                && let Some(completed) =
                    receipt_fork(&pool, principal, session, &body_map, key, true).await?
            {
                // 原工具轮可能在两次查询间刚收口。本次追问沿已验证的历史归属继续选号。
                let account = completed.account;
                fork = Some(completed.retry_unreadable());
                Some(account)
            } else {
                current.inspect_err(|error| {
                    if matches!(error, AppError::ServiceUnavailable(_)) {
                        diagnostics::tui_admission_rejected("tui_tool_owner_lookup");
                    }
                })?
            }
        } else {
            None
        };
        let has_tool_result = tui_tool_history::has_result(&body_map);
        // 仅官方 Claude Code 子代理（非摘要/搜索/分类/辅助轮）满足独立历史或无工具独立执行资格；
        // 断流重放（replay_route）保留优先权以避开旧 #A 400，但重放期间仍严格禁止换号。
        let agent_portable = tui_subagent
            && scheduling_request.is_some()
            && summary.is_none()
            && !web_search
            && !permission_classifier
            && auxiliary_session_prefix.is_none()
            && if has_tool_result {
                history_verified && fork_input.is_some()
            } else {
                tui_format == Some("claude_code")
            };
        let mut agent_account = if method == "POST"
            && path == "/v1/messages"
            && client_type == ClientType::ClaudeCode
            && runtime_transport::tui_runtime_configured()
            && let (Some(principal), Some(session)) = (api_token, original_session)
            && let Some(hint) = native_header_map
                .get("x-claude-code-agent-id")
                .and_then(|value| value.to_str().ok())
        {
            match active_agent_account(self.account_svc.tui_database(), principal.id, session, hint)
                .await
            {
                Ok(account) => account,
                // 主会话切号窗口内若双账号同时留有开放轮且无有效绑定，可独立执行的子代理交由调度池或 tool_owner 裁决。
                Err(AppError::ServiceUnavailable(_)) if agent_portable => None,
                Err(error) => return Err(error),
            }
        } else {
            None
        };
        if agent_account.is_some() && tool_owner.is_some() && agent_account != tool_owner {
            if agent_portable {
                // 切号后的第 2 轮工具回填及 V2/native293 断流重放（replay_route）以已核验的 tool_owner 为准，
                // 避免旧账号残留的 1 小时 #A 路由线索误报 400。
                agent_account = tool_owner;
            } else {
                return Err(AppError::BadRequest(
                    "V2 子代理和工具结果的原账号不符".into(),
                ));
            }
        }
        let search_account = if web_search
            && runtime_transport::tui_runtime_configured()
            && let (Some(principal), Some(session)) = (api_token, original_session)
        {
            if let Some(owner) = agent_account {
                Some(owner)
            } else {
                active_session_account(&self.account_svc.tui_database(), principal.id, session)
                    .await?
            }
        } else {
            None
        };
        let history_can_restart = scheduling_request.is_some()
            && history_verified
            && fork_input.is_some()
            && summary.is_none()
            && !web_search
            && !permission_classifier
            && auxiliary_session_prefix.is_none();
        let history_can_move = history_can_restart
            && (agent_account.is_none() || agent_portable)
            && search_account.is_none();
        let mut history_fallback = false;
        let mut source_distinct = false;
        let mut preserved_reconnect = None;
        if tool_owner.is_none()
            && search_account.is_none()
            && agent_portable
            && replay_route.is_none()
            && let Some(owner) = agent_account
            && (blocked_ids.contains(&owner)
                || (!allowed_ids.is_empty() && !allowed_ids.contains(&owner)))
        {
            // 原账号已被移出令牌白名单或拉黑时，无工具归属的可迁移子代理在当前授权池重新选号，不被旧 #A 回执锁死 400。
            agent_account = None;
        }
        let forced_owner = tool_owner.or(agent_account).or(search_account);
        if let Some(owner) = forced_owner {
            if blocked_ids.contains(&owner)
                || (!allowed_ids.is_empty() && !allowed_ids.contains(&owner))
            {
                return Err(AppError::BadRequest(
                    "工具结果的原账号已超出入口授权范围".into(),
                ));
            }
        }
        // 先冻结本次模式。只有已核对原工具组的进度读取可以获得独立模型预留。
        let native_summary = summary.is_some();
        let request_model = body_map
            .get("model")
            .and_then(|model| model.as_str())
            .map(str::to_string);
        let fable_quota_fallback_enabled =
            path == "/v1/messages" && *self.fable_sticky_quota_fallback_enabled.read().await;
        let fable_weekly_usage_limit_percent = *self.fable_weekly_usage_limit_percent.read().await;
        let account_selection_context = AccountSelectionContext {
            usage_limits_enabled: path == "/v1/messages",
            fable_quota_fallback_enabled,
            fable_weekly_usage_limit_percent,
            request_model,
        };

        // 429 自动换号 / 并发降级重试循环
        let mut exclude_ids = blocked_ids.clone();
        let mut backoff_retry_ids: Vec<i64> = Vec::new();
        let mut last_resp: Option<Response> = None;
        let mut last_selection_error: Option<AppError> = None;
        let mut auth_failure_excluded = false;
        let mut native_oauth_retry_used = false;
        let mut permanent_credential_excluded = false;
        let mut scheduling_conflict_retries: u8 = 0;

        loop {
            let agent_can_move = agent_portable && replay_route.is_none();
            // 存在有效子代理归属时先尝试原账号，确认失败进入 history_fallback 后再扩大历史分叉候选池，保留原账号优先契约。
            let portable_fork = history_can_move
                && replay_route.is_none()
                && (history_fallback || (fork.is_some() && agent_account.is_none()));
            let owner_excluded = forced_owner.is_some_and(|owner| exclude_ids.contains(&owner));
            let owner_released = portable_fork
                || (agent_can_move && (owner_excluded || scheduling_conflict_retries > 0));
            let can_reselect = (agent_account.is_none() || agent_can_move)
                && search_account.is_none()
                && (tool_owner.is_none() || portable_fork);
            let candidates = match forced_owner.as_ref() {
                Some(owner) if !owner_released => std::slice::from_ref(owner),
                _ => allowed_ids.as_slice(),
            };
            let attempt = exclude_ids.len().saturating_sub(blocked_ids.len());
            // 选择账号
            let t0 = std::time::Instant::now();
            let selection = if let Some(request) = scheduling_request.as_ref() {
                tokio::time::timeout_at(
                    request.deadline(),
                    self.account_svc.select_v3_account(
                        request,
                        &exclude_ids,
                        candidates,
                        &account_selection_context,
                        request_slot_units(&path, &body_map),
                    ),
                )
                .await
                .unwrap_or(Err(AppError::AdmissionLimited { retry_after: 1 }))
            } else {
                self.account_svc
                    .select_account_with_selection_context(
                        &session_hash,
                        &exclude_ids,
                        candidates,
                        &account_selection_context,
                    )
                    .await
            };
            if let Err(
                error @ (AppError::ServiceUnavailable(_)
                | AppError::TooManyRequests(_)
                | AppError::AdmissionLimited { .. }),
            ) = &selection
            {
                let deadline_exhausted = matches!(error, AppError::AdmissionLimited { .. })
                    && scheduling_request
                        .as_ref()
                        .is_some_and(|request| request.check_deadline().is_err());
                if let Some(owner) = tool_owner {
                    if preserved_reconnect.is_none()
                        && let Some(key) = reconnect_key.as_ref()
                    {
                        if replay_route.is_none()
                            && let Some(route) = self.tui_reconnects.route(key)
                            && route.0 == owner
                        {
                            // 并发请求在选号期间取得原轮后，仅在期限内再核验一次原账号。
                            replay_route = Some(route);
                            if !deadline_exhausted {
                                continue;
                            }
                        }
                        if replay_route.is_some()
                            && let Some(existing) = self.tui_reconnects.existing(key)
                        {
                            let response = existing.subscribe(false).await;
                            diagnostics::selected_account(
                                existing.authorized_account(&allowed_ids, &blocked_ids)?,
                            );
                            return response;
                        }
                    }
                    if history_can_move
                        && !portable_fork
                        && replay_route.is_none()
                        && !deadline_exhausted
                    {
                        diagnostics::retry_reason(match error {
                            AppError::TooManyRequests(_) => "tui_tool_account_usage_limit",
                            AppError::AdmissionLimited { .. } => {
                                "tui_tool_account_admission_limited"
                            }
                            _ => "tui_tool_account_unavailable",
                        });
                        if matches!(
                            error,
                            AppError::TooManyRequests(_) | AppError::AdmissionLimited { .. }
                        ) {
                            last_selection_error = selection.err();
                        }
                        history_fallback = true;
                        exclude_ids.push(owner);
                        continue;
                    }
                } else if let Some(owner) = agent_account
                    && agent_can_move
                    && !owner_released
                    && !deadline_exhausted
                {
                    diagnostics::retry_reason(match error {
                        AppError::TooManyRequests(_) => "tui_agent_account_usage_limit",
                        AppError::AdmissionLimited { .. } => "tui_agent_account_admission_limited",
                        _ => "tui_agent_account_unavailable",
                    });
                    if matches!(
                        error,
                        AppError::TooManyRequests(_) | AppError::AdmissionLimited { .. }
                    ) {
                        last_selection_error = selection.err();
                    }
                    exclude_ids.push(owner);
                    continue;
                }
            }
            let selected = match selection.inspect_err(|error| {
                if matches!(error, AppError::ServiceUnavailable(_)) {
                    diagnostics::error_stage("account_selection");
                    if tool_owner.is_some() {
                        diagnostics::tui_admission_rejected("tui_tool_account_selection");
                    }
                }
            }) {
                Ok(selected) => {
                    info!(
                        "[耗时] 账号选择: {:.0}ms → {}",
                        t0.elapsed().as_millis(),
                        selected.account.name
                    );
                    selected
                }
                Err(_) if permanent_credential_excluded => {
                    return Ok(anthropic_error_response(
                        StatusCode::SERVICE_UNAVAILABLE,
                        "api_error",
                        "Service temporarily unavailable",
                    ));
                }
                Err(_) if last_resp.is_some() => {
                    // 无可用账号但有上一次的 429 响应，返回给客户端
                    return Ok(last_resp.unwrap());
                }
                Err(e @ (AppError::TooManyRequests(_) | AppError::AdmissionLimited { .. })) => {
                    return Err(e);
                }
                Err(AppError::ServiceUnavailable(_)) if last_selection_error.is_some() => {
                    return Err(last_selection_error.take().unwrap());
                }
                Err(e) if scheduling_request.is_some() => return Err(e),
                Err(e) => {
                    if auth_failure_excluded {
                        return Err(AppError::ServiceUnavailable(
                            "no accounts with valid upstream credentials".into(),
                        ));
                    }
                    // 仅当是"无可用账号"且有运行时排除的账号时，返回 429
                    if exclude_ids.len() > blocked_ids.len() {
                        if matches!(&e, AppError::ServiceUnavailable(_)) {
                            return Err(AppError::TooManyRequests("all accounts are busy".into()));
                        }
                    }
                    return Err(AppError::ServiceUnavailable(format!(
                        "no available account: {}",
                        e
                    )));
                }
            };
            let account = selected.account;
            diagnostics::selected_account(account.id);
            let sticky_account = selected.sticky;
            let should_bind_session = selected.should_bind_session;

            if attempt > 0 {
                warn!(
                    "upstream retry attempt {} with account {}",
                    attempt, account.id
                );
            }

            let (account, tui_route) = if !metadata_request {
                let bootstrap_deadline = scheduling_request
                    .as_ref()
                    .filter(|_| {
                        messages_request
                            && !native_summary
                            && (history_fallback
                                || owner_released
                                || agent_account.is_none()
                                    && (portable_fork || !tui_tool_history::has_result(&body_map)))
                    })
                    .map(|request| request.deadline());
                let account_id = account.id;
                match tui_backend::request_route(&self.account_svc, account, bootstrap_deadline)
                    .await
                {
                    Ok(route) => route,
                    Err(
                        AppError::ServiceUnavailable(_)
                        | AppError::TuiSenderUnavailable(_)
                        | AppError::AdmissionLimited { .. }
                        | AppError::NotFound,
                    ) if (history_can_move || agent_can_move) && replay_route.is_none() => {
                        if history_can_move {
                            history_fallback = true;
                        }
                        exclude_ids.push(account_id);
                        continue;
                    }
                    Err(error) => return Err(error),
                }
            } else {
                (account, None)
            };
            let selected_v2 = account.request_backend == TUI_V2;
            if selected_v2 && !messages_request && !metadata_request {
                return Err(unsupported_tui_generation_endpoint());
            }
            // 瞬时 429 软退避是账号级、进程内状态。等待放在并发/RPM 前,
            // 避免把上游临时锁定窗口算进本地 RPM 或占住账号并发槽。
            if let Some(request) = scheduling_request.as_ref() {
                request.phase(RequestPhase::Backoff);
                tokio::time::timeout_at(
                    request.deadline(),
                    self.account_svc.wait_transient_rate_limit_backoff(&account),
                )
                .await
                .map_err(|_| AppError::AdmissionLimited { retry_after: 1 })?;
            } else {
                self.account_svc
                    .wait_transient_rate_limit_backoff(&account)
                    .await;
            }

            let slot_units = request_slot_units(&path, &body_map);

            let replay_native_fork = replay_route == Some((account.id, NATIVE_FORK_BINDING));
            if tool_owner.is_some() && !selected_v2 && !portable_fork && !replay_native_fork {
                if history_can_move && replay_route.is_none() {
                    history_fallback = true;
                    continue;
                }
                return Err(AppError::ServiceUnavailable(
                    "工具结果的原执行路径已退场".into(),
                ));
            }
            if search_account.is_some() && !selected_v2 {
                return Err(AppError::ServiceUnavailable(
                    "WebSearch 的原执行路径已退场".into(),
                ));
            }
            if ((agent_account.is_some() && !agent_can_move && !replay_native_fork)
                || native_summary)
                && account.request_backend != TUI_V2
            {
                return Err(AppError::ServiceUnavailable(
                    "V2 子代理的原执行路径已退场".into(),
                ));
            }

            if messages_request && !matches!(account.request_backend.as_str(), "native293" | TUI_V2) {
                return Err(AppError::ServiceUnavailable("账号的 Claude 生成运行时未配置".into()));
            }
            if messages_request && selected_v2 {
                let route = tui_route
                    .as_ref()
                    .ok_or_else(|| {
                        diagnostics::tui_admission_rejected("tui_route_missing");
                        AppError::ServiceUnavailable("V2 路由未就绪".into())
                    })?;
                let principal = api_token.ok_or(AppError::Unauthorized)?;
                let request = scheduling_request
                    .as_ref()
                    .ok_or_else(|| {
                        diagnostics::tui_admission_rejected("tui_admission_missing");
                        AppError::ServiceUnavailable("V2 入口需要 v3 准入".into())
                    })?;
                if let Some(response) = session_policy_block::check_current().await? {
                    return Ok(response);
                }
                if original_session.is_some_and(|value| value.starts_with(SERVER_SESSION_PREFIX)) {
                    return Err(AppError::BadRequest("V2 服务端会话不可由客户端声明".into()));
                }
                let fixture = runtime_transport::tui_fixture(&account);
                let auxiliary = native_summary
                    || auxiliary_session_prefix.is_some()
                    || permission_classifier
                    || web_search;
                let owner = (!auxiliary && (original_session.is_none() || !fixture))
                    .then_some((principal.id, original_session));
                let local_fork = fork
                    .as_ref()
                    .filter(|fork| !history_fallback && fork.account == account.id);
                // 命中健康原账号的 local_fork 后，原账号优先契约已履行；若后续准备容量不足或上游 429，允许撤回并切向健康备用账号。
                let can_reselect = can_reselect
                    || (local_fork.is_some() && history_can_move && replay_route.is_none());
                // 独立历史只用调用方提供的正文，在备用账号按新一轮准备。
                let mut fresh = if !auxiliary
                    && (history_fallback
                        || tool_owner.is_none()
                        || (portable_fork && local_fork.is_none()))
                {
                    history_for(account.id, source_distinct)
                } else {
                    None
                };
                let returning_tool = !auxiliary
                    && fresh.is_none()
                    && local_fork.is_none()
                    && tui_tool_history::has_result(&body_map);
                if returning_tool && !history_verified {
                    return Err(AppError::BadRequest(
                        "工具调用与结果必须在本次历史中完整配对".into(),
                    ));
                }
                if owner.is_some() && returning_tool && tool_owner != Some(account.id) {
                    return Err(AppError::ServiceUnavailable("V2 工具轮暂不可接续".into()));
                }
                if route.binding.is_empty() {
                    if (history_can_move || agent_can_move) && replay_route.is_none() {
                        if history_fallback || !returning_tool || !history_can_move {
                            exclude_ids.push(account.id);
                        }
                        if history_can_move {
                            history_fallback = true;
                        }
                        diagnostics::retry_reason("tui_sender_unbound");
                        continue;
                    }
                    diagnostics::tui_admission_rejected("tui_binding_unregistered");
                    diagnostics::error_stage("tui_v2_readiness");
                    return Err(runtime_transport::tui_unbound(&account).await);
                }
                if (returning_tool || agent_account == Some(account.id))
                    && !auxiliary
                    && let Some(signal) = cutover.as_ref()
                {
                    signal.protect_tui();
                }
                let reconnect = if let Some(writer) = preserved_reconnect.take() {
                    tui_reconnect::Writer::move_to(&writer, account.id, &route.binding);
                    Some(writer)
                } else if permission_classifier {
                    let key = tui_reconnect::key(
                        principal.id, original_session, &body_map, &native_header_map, true, body_policy, &query,
                    )?;
                    match self.tui_reconnects.reserve_classifier(
                        key,
                        account.id,
                        &route.binding,
                        &body_bytes,
                        account.effective_tui_system_prompt_policy().as_str(),
                    )? {
                        Reservation::First(writer) => {
                            if let Some(before) = &before_headers {
                                before.classifier_started(&writer);
                            }
                            Some(writer)
                        }
                        Reservation::Existing(reply) => {
                            diagnostics::selected_account(account.id);
                            return reply.subscribe(false).await;
                        }
                    }
                } else if let Some(key) = reconnect_key
                    && owner.is_some()
                {
                    loop {
                        match self
                            .tui_reconnects
                            .reserve(key, account.id, &route.binding)?
                        {
                            Reservation::First(writer) => break Some(writer),
                            Reservation::Existing(reply) => {
                                let response = reply.subscribe(false).await;
                                diagnostics::selected_account(
                                    reply.authorized_account(&allowed_ids, &blocked_ids)?,
                                );
                                if response.is_err()
                                    && let Some(history) = history_for(account.id, source_distinct)
                                    && reply.spent_tool_reply().await?
                                {
                                    fresh.get_or_insert(history);
                                    self.tui_reconnects.forget(&key, &reply);
                                    continue;
                                }
                                return response;
                            }
                        }
                    }
                } else {
                    None
                };
                let classifier_writer = reconnect.as_ref().filter(|_| permission_classifier);
                let reject_classifier = |error: &AppError| {
                    if let Some(writer) = classifier_writer {
                        writer.rejected(error);
                    }
                };
                let returning_tool = returning_tool && fresh.is_none();
                request.phase(RequestPhase::Preparing);
                let wake = match route
                    .may_wake_v2(&self.account_svc, &account, returning_tool)
                    .await
                {
                    Ok(wake) => wake,
                    Err(AppError::AdmissionLimited { .. })
                        if (history_can_move || agent_can_move)
                            && !returning_tool
                            && replay_route.is_none() =>
                    {
                        exclude_ids.push(account.id);
                        if history_can_move {
                            history_fallback = true;
                        }
                        preserved_reconnect = reconnect;
                        continue;
                    }
                    Err(error) => {
                        reject_classifier(&error);
                        return Err(error);
                    }
                };
                let ready = runtime_transport::ready_tui_sender(
                    &account,
                    request.deadline(),
                    wake,
                    (returning_tool && owner.is_some()).then_some(route.binding.as_str()),
                )
                .await;
                let sender = match ready {
                    Ok(sender) => sender,
                    Err(AppError::ServiceUnavailable(_) | AppError::TuiSenderUnavailable(_))
                        if replay_route.is_none()
                            && (history_can_move
                                || agent_can_move
                                || (history_can_restart && returning_tool)) =>
                    {
                        diagnostics::retry_reason("tui_sender_unavailable");
                        if !returning_tool || history_fallback || !history_can_move {
                            exclude_ids.push(account.id);
                        }
                        if history_can_restart {
                            history_fallback = true;
                        }
                        preserved_reconnect = reconnect;
                        continue;
                    }
                    Err(error) => {
                        reject_classifier(&error);
                        return Err(error);
                    }
                };
                // 选号与就绪检查期间原进程可能已退出。持原账号路由读锁时按最新回执阶段准备。
                #[cfg(test)]
                tests::ReceiptRace::BeforeClaim.finish_parent().await;
                let fork = fresh.as_ref().or(local_fork);
                let recovery = if reconnect.is_some() && fork.is_none() {
                    recovery_row(
                        &self.account_svc.tui_database(),
                        principal.id,
                        original_session,
                        &body_map,
                    )
                    .await
                    .inspect_err(|error| {
                        diagnostics::tui_admission_rejected("tui_recovery_lookup");
                        reject_classifier(error);
                    })?
                } else {
                    None
                };
                let mut checking_recovery = recovery.is_some();
                let mut source_exited = recovery
                    .as_ref()
                    .is_some_and(|row| row.recovered().is_some());
                let mut started = route
                    .begin_v2(
                        &self.account_svc,
                        &account,
                        owner,
                        &body_map,
                        &sender,
                        returning_tool,
                        recovery,
                        fork,
                        reconnect_key.as_ref(),
                    )
                    .await;
                if matches!(
                    &started,
                    Err(AppError::TuiReceiptChanged(_) | AppError::TuiReceiptCompleted(_))
                ) && returning_tool
                    && !checking_recovery
                    && fork.is_none()
                    && reconnect.is_some()
                    && let Some(row) = recovery_row(
                        &self.account_svc.tui_database(),
                        principal.id,
                        original_session,
                        &body_map,
                    )
                    .await?
                {
                    // 原轮可能刚被另一个请求领用，先用同归属的凭据询问原发送器。
                    checking_recovery = true;
                    source_exited = row.recovered().is_some();
                    started = route
                        .begin_v2(
                            &self.account_svc,
                            &account,
                            owner,
                            &body_map,
                            &sender,
                            true,
                            Some(row),
                            None,
                            reconnect_key.as_ref(),
                        )
                        .await;
                }
                let (binding, mut turn, draining) = match started {
                    Ok(started) => started,
                    Err(AppError::TuiReceiptCompleted(_) | AppError::TuiReceiptChanged(_))
                        if returning_tool && history_can_restart && replay_route.is_none() =>
                    {
                        // 账本在登记独立生成时仍会拦住正在领用的原回执。
                        history_fallback = true;
                        preserved_reconnect = reconnect;
                        continue;
                    }
                    Err(AppError::AdmissionLimited { .. })
                        if (history_can_move || agent_can_move)
                            && !returning_tool
                            && replay_route.is_none() =>
                    {
                        exclude_ids.push(account.id);
                        if history_can_move {
                            history_fallback = true;
                        }
                        preserved_reconnect = reconnect;
                        continue;
                    }
                    Err(AppError::TuiSenderUnavailable(_))
                        if replay_route.is_none()
                            && (portable_fork
                                || agent_can_move
                                || (history_can_restart && returning_tool)) =>
                    {
                        diagnostics::retry_reason("tui_sender_binding_changed");
                        if !returning_tool || history_fallback || !history_can_move {
                            exclude_ids.push(account.id);
                        }
                        if history_can_restart {
                            history_fallback = true;
                        }
                        preserved_reconnect = reconnect;
                        continue;
                    }
                    Err(error) => {
                        reject_classifier(&error);
                        if matches!(
                            error,
                            AppError::ServiceUnavailable(_) | AppError::TuiSenderUnavailable(_)
                        ) {
                            diagnostics::error_stage("tui_v2_binding");
                        }
                        return Err(error);
                    }
                };
                let assigned_session = turn
                    .as_ref()
                    .and_then(NativeTurn::stateless_session)
                    .map(|session_id| format!("{SERVER_SESSION_PREFIX}{session_id}"));
                // 辅助轮复用公开会话的账号和用量归属。执行键独立，避免等原轮归还工具会话。
                let auxiliary_session = auxiliary_session_prefix
                    .zip(original_session)
                    .map(|(prefix, session)| format!("{prefix}{session}"));
                let standalone_search = (web_search && original_session.is_none())
                    .then(|| format!("{SERVER_SESSION_PREFIX}{}", Uuid::new_v4()));
                let sender_session = auxiliary_session
                    .as_deref()
                    .or(original_session)
                    .or(assigned_session.as_deref())
                    .or(standalone_search.as_deref())
                    .ok_or_else(|| AppError::Internal("V2 会话登记缺失".into()))
                    .inspect_err(reject_classifier)?;
                let owned_tool_group = turn.as_ref().is_some_and(NativeTurn::owns_continuation);
                let repair_session = extract_session_id_from_body(&body_map).or_else(|| {
                    native_session_candidate(
                        native_header_map.get_all("x-claude-code-session-id").iter(),
                        |value| value.to_str().ok(),
                        &body_map,
                    )
                });
                // 完整工具历史可以使用公开 Messages 格式。CLI 标识只影响原生正文扩展，入口归属仍沿已核验的会话。
                let input_format = tui_format.filter(|_| {
                    client_type == ClientType::ClaudeCode
                        && (auxiliary
                            || !history_verified
                            || runtime_transport::has_tui_native_format(&body_map, tui_format))
                });
                let input = runtime_transport::TuiMessagesInput {
                    body: &body_bytes,
                    headers: &native_header_map,
                    native_cc: client_type == ClientType::ClaudeCode,
                    input_format,
                    agent_summary: native_summary,
                    permission_classifier,
                    cli_version: account.tui_cli_version,
                    pressure_reclaim_secs: self.tui_pressure_reclaim_secs().await,
                    oauth_file: account.auth_type == AccountAuthType::Oauth,
                    body_policy,
                    system_prompt_policy: account.effective_tui_system_prompt_policy(),
                    claude_subagent_prompt: if main_prompt {
                        account.claude_subagent_prompt
                    } else {
                        AccountPromptPlacement::Off
                    },
                    signature_repair: Some(repair_session.as_deref().is_some_and(|session| {
                        self.native_signature_repairs.contains(session, &body_map)
                    })),
                };
                let receipt_generation = turn.as_ref().and_then(NativeTurn::receipt_generation);
                let prepared = runtime_transport::prepare_tui(
                    sender.clone(),
                    principal.id,
                    sender_session,
                    input,
                    request.deadline(),
                    draining || owned_tool_group,
                    receipt_generation,
                )
                .await;
                // 旧发送器可能只给通用输入拒绝。只有账本已经确认原进程退出时可凭它转完整历史。
                let needs_history = matches!(
                    &prepared,
                    Err(AppError::TuiInput {
                        code: "tool_history_changed" | "unrecoverable_tool",
                        ..
                    })
                ) || source_exited
                    && matches!(&prepared, Err(AppError::TuiInputUnsupported));
                if needs_history && owned_tool_group && history_can_restart {
                    turn.take()
                        .expect("已确认原轮")
                        .release_rejected_prepare()
                        .await
                        .inspect_err(reject_classifier)?;
                    // 远端发送器仅在原进程缺失、执行不同请求，或无在途认领（actor.claim is None）且期望回执已推进时
                    // 返回下列 detail；真并发在途认领会先落入 actor_dead_or_claimed，仍保留旧 !T 行 409 拦截。
                    source_distinct = matches!(
                        &prepared,
                        Err(AppError::TuiInput {
                            code: "tool_history_changed",
                            detail: Some(
                                "actor_missing" | "distinct_receipt" | "receipt_mismatch"
                            ),
                            ..
                        })
                    );
                    if draining && history_can_move && replay_route.is_none() {
                        exclude_ids.push(account.id);
                    }
                    diagnostics::retry_reason("tui_tool_history_fallback");
                    history_fallback = true;
                    replay_route = None;
                    preserved_reconnect = reconnect;
                    continue;
                }
                let can_reselect =
                    can_reselect || (history_fallback && history_can_move && replay_route.is_none());
                let prepared = prepared
                .map_err(|error| match error {
                    AppError::TuiInputUnsupported if checking_recovery => AppError::TuiInput {
                        status: StatusCode::CONFLICT,
                        code: "tool_recovery_unconfirmed",
                        message: "当前账号发送器未确认这轮的恢复凭据。请核对原会话、工具回执和请求参数，使用旧版账号后台时请更新后重试",
                        detail: None,
                    },
                    error => error,
                });
                let mut prepared = match prepared {
                    Ok(prepared) => prepared,
                    Err(error @ AppError::AdmissionLimited { .. })
                        if !auxiliary
                            && replay_route.is_none()
                            && request.check_deadline().is_ok()
                            && ((!owned_tool_group && !returning_tool && can_reselect)
                                || ((owned_tool_group || returning_tool) && history_can_move)) =>
                    {
                        if let Some(turn) = turn.take() {
                            turn.release_rejected_prepare().await?;
                        }
                        if owned_tool_group || returning_tool || local_fork.is_some() {
                            history_fallback = true;
                        }
                        last_selection_error = Some(error);
                        diagnostics::retry_reason("tui_prepare_admission_limited");
                        exclude_ids.push(account.id);
                        preserved_reconnect = reconnect;
                        continue;
                    }
                    Err(error @ AppError::TuiSubagentCapacity)
                        if !auxiliary
                            && replay_route.is_none()
                            && request.check_deadline().is_ok()
                            && ((!owned_tool_group && !returning_tool && can_reselect)
                                || ((owned_tool_group || returning_tool) && history_can_move)) =>
                    {
                        // 尚未投递且满足普通重选或完整历史迁移条件时尝试其他候选，保留原容量错误作为兜底。
                        if let Some(turn) = turn.take() {
                            turn.release_rejected_prepare().await?;
                        }
                        if owned_tool_group || returning_tool || local_fork.is_some() {
                            history_fallback = true;
                        }
                        diagnostics::retry_reason("tui_subagent_capacity");
                        last_resp = Some(error.into_response());
                        exclude_ids.push(account.id);
                        preserved_reconnect = reconnect;
                        continue;
                    }
                    Err(AppError::TuiSenderUnavailable(_))
                        if !auxiliary
                            && replay_route.is_none()
                            && (history_fallback
                                || portable_fork
                                || (history_can_restart && owned_tool_group)
                                || agent_can_move) =>
                    {
                        if let Some(turn) = turn.take() {
                            turn.release_rejected_prepare().await?;
                        }
                        diagnostics::retry_reason("tui_sender_prepare_unavailable");
                        if !owned_tool_group || history_fallback || !history_can_move {
                            exclude_ids.push(account.id);
                        }
                        if history_can_restart {
                            history_fallback = true;
                        }
                        preserved_reconnect = reconnect;
                        continue;
                    }
                    Err(AppError::ServiceUnavailable(_))
                        if !auxiliary && replay_route.is_none() && agent_can_move =>
                    {
                        // 仅可迁移子代理在投递前准备通道 503 时排除故障原账号并切往健康备用账号，
                        // 保留主会话既有 receipt-prepare-unavailable 直接返回 503 的契约。
                        if let Some(turn) = turn.take() {
                            turn.release_rejected_prepare().await?;
                        }
                        diagnostics::retry_reason("tui_sender_prepare_unavailable");
                        exclude_ids.push(account.id);
                        if history_can_move {
                            history_fallback = true;
                        }
                        preserved_reconnect = reconnect;
                        continue;
                    }
                    Err(error) => {
                        diagnostics::observe_tui_model(
                            diagnostics::TuiModelObservation::RejectedBeforeSend,
                        );
                        if let Some(turn) = turn.take()
                            && let Err(release_error) = turn.release_rejected_prepare().await
                        {
                            warn!(account_id = account.id, %release_error, "V2 准备拒绝后的回执待对账");
                        }
                        if let Some(writer) = &reconnect {
                            writer.rejected(&error);
                        }
                        return Err(error);
                    }
                };
                prepared.verify_input_policy(&body_map).inspect_err(reject_classifier)?;
                if let Some(turn) = &mut turn {
                    let reclaiming_recovery = turn.has_pending_recovery();
                    turn.confirm_recovery(prepared.recovered, prepared.continuation)
                        .await
                        .inspect_err(reject_classifier)?;
                    if prepared.recovered {
                        diagnostics::retry_reason("tui_reconnect_regenerated");
                    } else if reclaiming_recovery {
                        diagnostics::retry_reason("tui_reconnect_live_continuation");
                    }
                }
                if let Some(headers) = &tui_ingress_headers {
                    prepared.observe_ingress(
                        headers,
                        &body_bytes,
                        &body_map,
                        session.as_ref().and_then(|s| s.source_header),
                    );
                }
                if (turn.is_some() || auxiliary) && owned_tool_group != prepared.continuation {
                    warn!(
                        account_id = account.id,
                        owned_tool_group,
                        prepared_continuation = prepared.continuation,
                        auxiliary,
                        "V2 sender 工具归属与网关登记不符"
                    );
                    return Err(AppError::ServiceUnavailable(
                        "V2 sender 工具归属与登记不符".into(),
                    )).inspect_err(reject_classifier);
                }

                // 先准备物理进程或原轮身份，两类请求仍经过相同普通并发和发送准入。
                let admission = match self
                    .acquire_v3_admission(&account, request, slot_units, Some(owned_tool_group))
                    .await
                {
                    Ok(admission) => admission,
                    Err(GatewayAdmissionError::Rpm(error @ AppError::AdmissionLimited { .. }))
                        if !auxiliary
                            && replay_route.is_none()
                            && request.check_deadline().is_ok()
                            && ((can_reselect && !owned_tool_group)
                                || (owned_tool_group && history_can_move)) =>
                    {
                        if let Some(turn) = turn.take() {
                            turn.release_rejected_prepare().await?;
                        }
                        if (owned_tool_group || local_fork.is_some()) && history_can_move {
                            history_fallback = true;
                        }
                        last_selection_error = Some(error);
                        diagnostics::retry_reason("tui_admission_limited");
                        exclude_ids.push(account.id);
                        preserved_reconnect = reconnect;
                        continue;
                    }
                    Err(GatewayAdmissionError::Rpm(AppError::ServiceUnavailable(_)))
                        if can_reselect && !auxiliary && !owned_tool_group =>
                    {
                        // 选号后才关闭接收。私有预留尚未提交，可归还登记并走原候选集。
                        if let Some(turn) = turn.take() {
                            turn.release_rejected_prepare().await?;
                        }
                        if local_fork.is_some() && history_can_move {
                            history_fallback = true;
                        }
                        exclude_ids.push(account.id);
                        preserved_reconnect = reconnect;
                        continue;
                    }
                    Err(GatewayAdmissionError::Queue(QueueWaitError::Draining))
                        if !auxiliary
                            && replay_route.is_none()
                            && request.check_deadline().is_ok()
                            && ((can_reselect && !owned_tool_group)
                                || (owned_tool_group && history_can_move)) =>
                    {
                        // 满槽等待期间账号进入滚动排空：0ms 归还预留并立即改选健康同组账号。
                        if let Some(turn) = turn.take() {
                            turn.release_rejected_prepare().await?;
                        }
                        if (owned_tool_group || local_fork.is_some()) && history_can_move {
                            history_fallback = true;
                        }
                        diagnostics::retry_reason("tui_account_draining");
                        exclude_ids.push(account.id);
                        preserved_reconnect = reconnect;
                        continue;
                    }
                    Err(GatewayAdmissionError::Queue(QueueWaitError::Draining)) => {
                        return Err(GatewayAdmissionError::Rpm(AppError::AdmissionLimited {
                            retry_after: 1,
                        })
                        .report_tui(classifier_writer));
                    }
                    Err(error) => return Err(error.report_tui(classifier_writer)),
                };
                let original_tool = owned_tool_group && prepared.continuation;
                let (credentials, mut failed_token, activity) = await_preparation(
                    Some(request),
                    prepared.resolve_account_credentials(&self.account_svc, original_tool),
                )
                .await
                .and_then(|result| result)
                .inspect_err(reject_classifier)?;
                let mut guard =
                    SlotReleaseGuard::new(admission.permit.with_credential_activity(activity));
                let send_permit = match request.admit(&account).await {
                    Ok(permit) => permit,
                    Err(AppError::SchedulingConflict)
                        if can_reselect
                            && !owned_tool_group
                            && scheduling_conflict_retries < MAX_SCHEDULING_CONFLICT_RETRIES
                            && request.check_deadline().is_ok() =>
                    {
                        scheduling_conflict_retries += 1;
                        if let Some(turn) = turn.take() {
                            turn.release_rejected_prepare().await?;
                        }
                        if local_fork.is_some() && history_can_move {
                            history_fallback = true;
                        }
                        // 下轮读取刚提交的会话绑定，并按绑定账号继续准备。
                        preserved_reconnect = reconnect;
                        continue;
                    }
                    Err(error) => {
                        reject_classifier(&error);
                        return Err(error);
                    }
                };
                if let Some(response) = session_policy_block::check_current()
                    .await
                    .inspect_err(reject_classifier)?
                {
                    if permission_classifier && let Some(writer) = reconnect {
                        return writer.publish(response, cutover.clone(), None, None, None).await;
                    }
                    return Ok(response);
                }
                let mut rewrite = UpstreamSessionRewrite::default();
                if !fixture
                    && account.upstream_session_pool_enabled
                    && account.upstream_session_pool_size > 0
                    && client_type == ClientType::ClaudeCode
                {
                    let mode = if !prepared.supports_native_pool() {
                        "sender_upgrade_required"
                    } else if prepared.upstream_binding() == Some("legacy") {
                        "legacy_hot_session"
                    } else {
                        "native_protocol_ready"
                    };
                    if mode != "native_protocol_ready" {
                        warn!(account_id = account.id, mode, "V2 上游池沿兼容路径发送");
                    }
                    diagnostics::tui_reply_event("gateway_session_pool", mode);
                }
                // 旧 fixture 保留正文映射；正式原生池在能力协商后固定 CLI 运行身份。
                if fixture
                    && account.upstream_session_pool_enabled
                    && account.upstream_session_pool_size > 0
                    && client_type == ClientType::ClaudeCode
                    && let Some(real_session) = native_session_candidate(
                        native_header_map.get_all("x-claude-code-session-id").iter(),
                        |value| value.to_str().ok(),
                        &body_map,
                    )
                    && Some(real_session.as_str()) == original_session
                    && (native_title || prepared.supports_session_mapping())
                {
                    if native_title && !prepared.supports_title_session_mapping() {
                        diagnostics::error_stage("tui_prepare_exchange");
                        return Err(AppError::ServiceUnavailable(
                            "V2 标题会话池需要配套的账号发送器".into(),
                        )).inspect_err(reject_classifier);
                    }
                    // 池只接触已获准提交的原生会话。原预留和工具归属始终使用入站值。
                    rewrite = await_preparation(
                        Some(request),
                        self.build_upstream_session_rewrite(
                            &account,
                            &path,
                            &body_map,
                            client_type,
                            Some(&real_session),
                            None,
                        ),
                    )
                    .await
                    .inspect_err(reject_classifier)?;
                    if let Some(target) = rewrite
                        .message
                        .as_ref()
                        .and_then(|resolved| resolved.upstream_session_id.as_deref())
                    {
                        if native_session_uuid(target) {
                            prepared.set_upstream_session(target);
                        } else {
                            warn!(
                                "V2 会话池映射失败开放: account={} reason=invalid_target",
                                account.id
                            );
                            rewrite.message = None;
                        }
                    }
                }
                if !fixture
                    && client_type == ClientType::ClaudeCode
                    && let Some(real_session) = native_session_candidate(
                        native_header_map.get_all("x-claude-code-session-id").iter(),
                        |value| value.to_str().ok(),
                        &body_map,
                    )
                    && Some(real_session.as_str()) == original_session
                {
                    let unpooled = if prepared.supports_native_pool()
                        && prepared.upstream_binding() != Some("legacy")
                    {
                        let scope = serde_json::to_string(&(
                            prepared.pool_environment(),
                            real_session.as_str(),
                        ))
                        .expect("已核验的字符串作用域可编码");
                        let bound = prepared.upstream_binding().map(str::to_owned);
                        let resolved = await_preparation(
                            Some(request),
                            self.account_svc.resolve_native_upstream_pool(
                                &account,
                                PoolSession {
                                    principal: principal.id,
                                    scope: &scope,
                                    real_session: &real_session,
                                    turn: turn.as_ref().map(NativeTurn::pool_turn_id),
                                    bound: bound.as_deref(),
                                },
                            ),
                        )
                        .await
                        .inspect_err(reject_classifier)?;
                        match resolved {
                            Ok(resolved) => {
                                rewrite.message = resolved;
                                if rewrite.message.is_some()
                                    && let Some(turn) = turn.as_mut()
                                {
                                    turn.mark_pool_bound();
                                }
                                rewrite.message.is_none()
                            }
                            Err(error) => {
                                warn!(account_id=account.id, error=%error, "V2 上游池解析失败开放，保留已核验的运行身份");
                                // 原生热绑定来自同一已鉴权源。池暂不可用时继续固定该身份，避免工具续轮换 ID。
                                rewrite.message = bound.map(|target| UpstreamSessionPoolResolve {
                                    action: if target == real_session {
                                        UpstreamSessionPoolAction::OwnerHit
                                    } else {
                                        UpstreamSessionPoolAction::Mapped
                                    },
                                    real_session_id: real_session.clone(),
                                    upstream_session_id: Some(target),
                                    active_count: 0,
                                    oldest_last_seen_ms: None,
                                    newest_last_seen_ms: None,
                                });
                                false
                            }
                        }
                    } else {
                        // 普通会话协商回退后，当前轮的运行身份仍是客户端 UUID。
                        true
                    };
                    if unpooled
                        && !auxiliary
                        && !returning_tool
                        && fork.is_none()
                        && !prepared.continuation
                        && !prepared.recovered
                        && let Some(turn) = turn.as_mut()
                    {
                        turn.mark_unpooled(account.id, principal.id);
                    }
                    if let Some(target) = rewrite
                        .message
                        .as_ref()
                        .and_then(|value| value.upstream_session_id.as_deref())
                    {
                        prepared.set_upstream_session(target);
                    }
                }
                diagnostics::session_context(
                    account.id,
                    original_session,
                    rewrite.message.as_ref(),
                );
                let configuration = route
                    .allow_submit(
                        &self.account_svc,
                        account.id,
                        &binding,
                        prepared.continuation,
                    )
                    .await
                    .inspect_err(reject_classifier)?;
                request.check_deadline().inspect_err(reject_classifier)?;
                let ttfb_deadline = request
                    .deadline()
                    .min(TokioInstant::now() + UPSTREAM_TTFB_TIMEOUT);
                let started = std::time::Instant::now();
                let usage_started_at = Utc::now();
                let delivery = if let (Some(writer), Some(turn)) = (&reconnect, &mut turn) {
                    let delivery = turn.track_delivery();
                    if let Some(before) = &before_headers {
                        before.submitted(writer, &delivery);
                    }
                    Some(delivery)
                } else {
                    None
                };
                let unreadable_reply = async |error: AppError| {
                    if let Some(writer) = &reconnect {
                        writer.rejected(&error);
                    }
                    if let Some(delivery) = &delivery {
                        delivery.retire_unreadable_fork().await;
                    }
                    error
                };
                send_permit.submitted();
                if let Some(turn) = &turn {
                    turn.mark_submitted();
                }
                drop(configuration);
                // 提交等待仅覆盖私有 HTTP 头。委托的 JSON 在收到头以后聚合。
                let attempt_id = prepared.attempt_id.clone();
                let capture_state = prepared.capture_state;
                // 写出可能早于私有响应头。提前绑定尝试 ID，首包前断连也能查询已接受的字节。
                let mut wire_attempt = if !fixture
                    && prepared.wire_capture
                    && prepared.managed_oauth
                    && capture_state == Some("queued")
                {
                    diagnostics::prepare_tui_attempt(&account, &body_map)
                } else {
                    None
                };
                if let Some(trace) = &mut wire_attempt {
                    trace.tui_capture(attempt_id.clone(), capture_state);
                    trace.commit_native(started);
                }
                let submitted_response = prepared
                    .submit_with_account_credentials(
                        ttfb_deadline,
                        credentials,
                        delivery.as_ref().and(before_headers.as_ref()),
                    )
                    .await
                    .inspect_err(|error| {
                        reject_classifier(error);
                        diagnostics::tui_reply_event("gateway_tui_private_body", "no_response");
                        if matches!(error, AppError::BadGateway(_)) {
                            diagnostics::tui_submission_unknown();
                        } else {
                            diagnostics::error_stage("tui_send_http");
                        }
                        if let Some(trace) = &mut wire_attempt {
                            trace.transport_error();
                        }
                    });
                let response = match submitted_response {
                    Ok(response) => response,
                    Err(error) => return Err(unreadable_reply(error).await),
                };
                let sender_rejected_before_model = matches!(
                    response.status(),
                    StatusCode::TOO_MANY_REQUESTS | StatusCode::SERVICE_UNAVAILABLE
                )
                .then(|| {
                    runtime_transport::tui_failure_stage(
                        response.headers(),
                        &[
                            runtime_transport::TUI_SENDER_CONFIG,
                            runtime_transport::TUI_SEND_CLAIM,
                            runtime_transport::TUI_SUBMISSION_LEDGER,
                            runtime_transport::TUI_WORKSPACE_BIND,
                            "tui_session_before_model",
                        ],
                    )
                })
                .flatten();
                if let Some(stage) = sender_rejected_before_model {
                    diagnostics::error_stage(stage);
                }
                let release_sender_rejection = matches!(
                    sender_rejected_before_model,
                    Some(
                        runtime_transport::TUI_SUBMISSION_LEDGER
                            | runtime_transport::TUI_WORKSPACE_BIND
                            | "tui_session_before_model"
                    )
                ) || (!fixture
                    && runtime_transport::tui_cli_input_rejected(&response));
                let file_rejected_before_model = failed_token.is_some()
                    && response.status() == StatusCode::SERVICE_UNAVAILABLE
                    && runtime_transport::tui_projection_marker(
                        response.headers(),
                        runtime_transport::TUI_ERROR_SOURCE,
                        "oauth_file_before_model",
                    );
                if (file_rejected_before_model || release_sender_rejection)
                    && let Some(turn) = &turn
                    && let Err(error) = turn.release_tui_before_model().await
                {
                    warn!(account_id = account.id, %error, "V2 发送前拒绝后的回执待对账");
                }
                if !prepared.repair_pending {
                    runtime_transport::recover_tui_oauth_after_response(
                        &self.account_svc,
                        account.id,
                        failed_token.take(),
                        &response,
                    )
                    .await;
                }
                let observed_response = self
                    .finish_tui_attempt(
                        response,
                        &account,
                        request,
                        &body_map,
                        wire_attempt,
                        attempt_id,
                        capture_state,
                        started,
                        fixture,
                        file_rejected_before_model || sender_rejected_before_model.is_some(),
                        false,
                    )
                    .await;
                let mut response = match observed_response {
                    Ok(response) => response,
                    Err(error) => return Err(unreadable_reply(error).await),
                };
                if prepared.repair_pending
                    && response
                        .extensions()
                        .get::<session_policy_block::PolicyRefusal>()
                        .is_none()
                {
                    // 先完成首次拒绝的观察。再次准入过程中保留它，原工具轮仍在同一发送器内。
                    let (parts, body) = response.into_parts();
                    let rejection = to_bytes(body, SIGNATURE_ERROR_BODY_LIMIT)
                        .await
                        .map_err(|_| AppError::BadGateway("V2 签名拒绝响应无效".into()))?;
                    response = Response::from_parts(parts, Body::from(rejection));
                    let admission = timeout_at(ttfb_deadline, async {
                        let permit = request.admit(&account).await?;
                        let configuration = route
                            .allow_submit(
                                &self.account_svc,
                                account.id,
                                &binding,
                                prepared.continuation,
                            )
                            .await?;
                        Ok::<_, AppError>(
                            session_policy_block::check_current()
                                .await?
                                .is_none()
                                .then_some((permit, configuration)),
                        )
                    })
                    .await;
                    if let Ok(Ok(Some((permit, configuration)))) = admission
                        && let Some(remaining) =
                            ttfb_deadline.checked_duration_since(TokioInstant::now())
                        && !remaining.is_zero()
                    {
                        let retry_id = Uuid::new_v4();
                        let retry_started = std::time::Instant::now();
                        permit.submitted();
                        drop(configuration);
                        let retried = prepared
                            .submit_signature_repair(retry_id, remaining)
                            .await
                            .inspect_err(|_| request.submission_failed(account.id))?;
                        if let Some(retried) = retried {
                            runtime_transport::recover_tui_oauth_after_response(
                                &self.account_svc,
                                account.id,
                                failed_token,
                                &retried,
                            )
                            .await;
                            diagnostics::retry_reason("signature_repair");
                            response = self
                                .finish_tui_attempt(
                                    retried,
                                    &account,
                                    request,
                                    &body_map,
                                    None,
                                    retry_id.to_string(),
                                    capture_state,
                                    retry_started,
                                    fixture,
                                    false,
                                    true,
                                )
                                .await?;
                            if response.status().is_success()
                                && let Some(session) = repair_session.as_deref()
                            {
                                self.native_signature_repairs.remember(session, &body_map);
                            }
                        } else {
                            request.response_headers(account.id, response.status().as_u16());
                        }
                    }
                }
                let mut rejection_retired = true;
                if response.status().is_client_error()
                    && !release_sender_rejection
                    && let Some(turn) = turn.as_mut()
                    && let Err(error) = turn.retire_rejection().await
                {
                    rejection_retired = false;
                    warn!(account_id = account.id, %error, "V2 拒绝响应的轮次状态待核对");
                }
                if response
                    .extensions()
                    .get::<RateLimitResponseDecision>()
                    .is_some()
                    && rejection_retired
                    && !original_tool
                    && !auxiliary
                    && can_reselect
                    && request.check_deadline().is_ok()
                {
                    // 本次已被模型明确拒绝。收完错误响应、归还本次槽位，再按原请求期限换号。
                    let (parts, body) = response.into_parts();
                    let response = match timeout_at(
                        request.deadline(),
                        to_bytes(body, SIGNATURE_ERROR_BODY_LIMIT),
                    )
                    .await
                    {
                        Ok(Ok(body)) => Response::from_parts(parts, Body::from(body)),
                        _ => {
                            let mut fallback = anthropic_error_response(
                                StatusCode::TOO_MANY_REQUESTS,
                                "rate_limit_error",
                                "本机模型返回 HTTP 429",
                            );
                            if let Some(retry_after) = parts.headers.get("retry-after") {
                                fallback
                                    .headers_mut()
                                    .insert("retry-after", retry_after.clone());
                            }
                            fallback
                        }
                    };
                    if request.check_deadline().is_err() {
                        return Ok(response);
                    }
                    if let Some(response) = self
                        .prepare_rate_limit_retry(
                            response,
                            &account,
                            Some(request),
                            guard,
                            &mut exclude_ids,
                            &mut backoff_retry_ids,
                            &mut last_resp,
                        )
                        .await?
                    {
                        return Ok(response);
                    }
                    if history_can_move && tool_owner.is_some() {
                        history_fallback = true;
                    }
                    self.account_svc.notify_tui_response_retired(account.id);
                    preserved_reconnect = reconnect;
                    continue;
                }
                let codings = response_content_codings(response.headers());
                let status = response.status().as_u16();
                if let Some(partial) = response
                    .extensions()
                    .get::<runtime_transport::TuiPartialUsage>()
                {
                    let mut capture = UsageCapture::new(
                        self.usage_store.clone(),
                        account.id,
                        &body_map,
                        usage_started_at,
                    );
                    capture.observe_partial_usage(&partial.0);
                    capture.finish(false);
                }
                let mut usage = response.status().is_success().then(|| {
                    let mut capture = UsageCapture::new(
                        self.usage_store.clone(),
                        account.id,
                        &body_map,
                        usage_started_at,
                    );
                    if response
                        .extensions()
                        .get::<runtime_transport::TuiOpeningUsagePlaceholder>()
                        .is_some()
                    {
                        capture.ignore_opening_usage();
                    }
                    capture
                });
                let mut retained_usage_capture = if reconnect.is_some() && status == 200 {
                    usage.take()
                } else {
                    None
                };
                let response = match turn {
                    Some(turn) => turn.observe_v2_response(response, &codings, cutover.clone()),
                    None => response,
                };
                let (parts, body) = response.into_parts();
                let guarded = SlotGuardBody::new(
                    body,
                    guard.defuse(),
                    req_start,
                    &account,
                    codings,
                )
                .with_usage_capture(usage)
                .with_tui_retirement(Some(self.account_svc.clone()));
                // 在共享发布前完成 safeguard 兜底补齐，保证首次与重连读者消费完全一致的响应且不提前确认订阅读者。
                let response = safeguard_fallback::apply_safeguard_fallback(
                    Response::from_parts(parts, Body::new(guarded)),
                    safeguard_mode,
                )
                .await;
                let publish_codings = response_content_codings(response.headers());
                let retained_usage = retained_usage_capture
                    .take()
                    .map(|capture| ReconnectUsage::new(capture, &publish_codings));
                return match (reconnect, delivery) {
                    (Some(writer), verified) if permission_classifier || verified.is_some() => {
                        writer
                            .publish(
                                response,
                                cutover.clone(),
                                verified,
                                update_activity,
                                retained_usage,
                            )
                            .await
                    }
                    _ => Ok(response),
                };
            }

            let mut native_fork = if (portable_fork || replay_native_fork)
                && let (Some(key), Some(principal)) = (reconnect_key, api_token)
            {
                let reservation = if let Some(writer) = preserved_reconnect.take() {
                    writer.move_to(account.id, NATIVE_FORK_BINDING);
                    Reservation::First(writer)
                } else {
                    self.tui_reconnects.reserve_native_fork(key, account.id)?
                };
                match reservation {
                    Reservation::Existing(reply) => {
                        let response = reply.subscribe(false).await;
                        diagnostics::selected_account(
                            reply.authorized_account(&allowed_ids, &blocked_ids)?,
                        );
                        return response;
                    }
                    Reservation::First(writer)
                        if portable_fork
                            && let Some(history) = history_for(account.id, source_distinct) =>
                    {
                        let mut turn = history
                            .claim(
                                self.account_svc.tui_database(),
                                account.id,
                                NATIVE_FORK_BINDING,
                                (principal.id, original_session),
                            )
                            .await?;
                        let delivery = turn.track_delivery();
                        Some((writer, turn, delivery))
                    }
                    Reservation::First(_) => {
                        return Err(AppError::ServiceUnavailable("原回复已释放".into()));
                    }
                }
            } else {
                None
            };

            // 先获得并发槽位，再做 RPM admission：排队中的请求还没有准备发往上游，
            // 不能提前占用当前分钟 RPM。若 RPM 饱和导致换号，返回前会释放本账号槽位。
            let admission_result = if let Some(request) = scheduling_request.as_ref() {
                self.acquire_v3_admission(&account, request, slot_units, None)
                    .await
            } else {
                self.acquire_account_admission(
                    &account,
                    sticky_account,
                    &session_hash,
                    SLOT_WAIT_TIMEOUT,
                    slot_units,
                )
                .await
            };
            let admission = match admission_result {
                Ok(admission) => admission,
                Err(GatewayAdmissionError::Queue(QueueWaitError::QueueFull)) => {
                    warn!(
                        "account {} wait queue full, falling back to another account",
                        account.id
                    );
                    exclude_ids.push(account.id);
                    continue;
                }
                Err(GatewayAdmissionError::Queue(QueueWaitError::Timeout)) => {
                    warn!(
                        "account {} slot wait timed out, falling back to another account",
                        account.id
                    );
                    exclude_ids.push(account.id);
                    continue;
                }
                Err(GatewayAdmissionError::Queue(QueueWaitError::Draining)) => {
                    warn!(
                        "account {} entered rolling drain while waiting for slot, rerouting immediately",
                        account.id
                    );
                    exclude_ids.push(account.id);
                    continue;
                }
                Err(GatewayAdmissionError::Queue(QueueWaitError::Closed)) => {
                    return Err(AppError::Internal("slot semaphore closed".into()));
                }
                Err(GatewayAdmissionError::Rpm(AppError::ServiceUnavailable(_)))
                    if !sticky_account =>
                {
                    exclude_ids.push(account.id);
                    continue;
                }
                Err(GatewayAdmissionError::Rpm(e)) => return Err(e),
            };

            // 槽位释放绑定到响应体 stream 的生命周期上。
            // SlotReleaseGuard 兜底：若转发前出错或 panic，drop permit 自动归还槽位。
            // 成功包装 stream 后 defuse() 解除，由 SlotGuardBody 持有 permit 直到流结束。
            let slot_ms = admission.slot_wait.as_millis();
            if slot_ms > 10 {
                info!("[耗时] 槽位获取: {:.0}ms (排队等待)", slot_ms);
            } else {
                info!("[耗时] 槽位获取: {:.0}ms", slot_ms);
            }
            let activity = self.account_svc.upstream_activity(account.id).await?;
            let mut slot_guard =
                SlotReleaseGuard::new(admission.permit.with_credential_activity(activity));
            if messages_request {
                // HTTP 头按 Latin-1 字节串交给统一白名单，合法 obs-text 也能先被过滤。
                let native_headers: Vec<(String, String)> = native_header_map
                    .iter()
                    .map(|(name, value)| {
                        (
                            name.to_string(),
                            value.as_bytes().iter().copied().map(char::from).collect(),
                        )
                    })
                    .collect();
                let usage_started_at = Utc::now();
                let response = match self
                    .forward_native_messages(
                        &account,
                        &native_headers,
                        &body_bytes,
                        &body_map,
                        client_type,
                        &session_hash,
                        &account_selection_context,
                        scheduling_request.as_ref(),
                        should_bind_session,
                        native_message_cache,
                        &native_disabled_thinking,
                        main_prompt,
                        &mut native_oauth_retry_used,
                        native_fork.as_ref().map(|(_, turn, _)| turn),
                    )
                    .await
                {
                    Ok(response) => response,
                    Err(AppError::SchedulingConflict) => {
                        if let Some((_, turn, _)) = native_fork.take() {
                            turn.release_rejected_prepare().await?;
                        }
                        continue;
                    }
                    Err(error) => {
                        if let Some((writer, turn, delivery)) = &native_fork
                            && turn.submitted()
                        {
                            writer.rejected(&error);
                            delivery.retire_unreadable_fork().await;
                        }
                        return Err(error);
                    }
                };
                if response.status().is_client_error()
                    && let Some((_, turn, _)) = &mut native_fork
                {
                    turn.retire_rejection().await?;
                }
                if response.status() == StatusCode::TOO_MANY_REQUESTS {
                    if let Some(response) = self
                        .prepare_rate_limit_retry(
                            response,
                            &account,
                            scheduling_request.as_ref(),
                            slot_guard,
                            &mut exclude_ids,
                            &mut backoff_retry_ids,
                            &mut last_resp,
                        )
                        .await?
                    {
                        return Ok(response);
                    }
                    continue;
                }
                let usage = response.status().is_success().then(|| {
                    UsageCapture::new(
                        self.usage_store.clone(),
                        account.id,
                        &body_map,
                        usage_started_at,
                    )
                });
                let codings = response_content_codings(response.headers());
                let (response, replay) = if let Some((writer, turn, delivery)) = native_fork {
                    (
                        turn.observe_native_fork_response(response, &codings),
                        Some((writer, delivery)),
                    )
                } else {
                    (response, None)
                };
                let (parts, body) = response.into_parts();
                let guarded = SlotGuardBody::new(
                    body,
                    slot_guard.defuse(),
                    req_start,
                    &account,
                    codings,
                )
                .with_usage_capture(usage);
                let guarded = guarded
                    .with_tui_retirement(tui_route.as_ref().map(|_| self.account_svc.clone()));
                let response = safeguard_fallback::apply_safeguard_fallback(
                    Response::from_parts(parts, Body::new(guarded)),
                    safeguard_mode,
                )
                .await;
                return match replay {
                    Some((writer, delivery)) => {
                        writer
                            .publish(
                                response,
                                cutover.clone(),
                                Some(delivery),
                                update_activity,
                                None,
                            )
                            .await
                    }
                    None => Ok(response),
                };
            }
            let request_account = account_for_request_profile(&account, request_profile);
            let tls_profile = tls_profile_for_account(&request_account, default_tls_profile);

            let t_rewrite = std::time::Instant::now();
            // 遥测继续使用只读会话映射。普通 HTTP 保留自己的画像和传输编码。
            let upstream_session_rewrite = await_preparation(
                scheduling_request.as_ref(),
                self.build_upstream_session_rewrite(
                    &account,
                    &path,
                    &body_map,
                    client_type,
                    None,
                    api_token.map(|token| token.id),
                ),
            )
            .await?;
            let final_body = self.rewriter.rewrite_non_generation_body(
                &body_bytes,
                &path,
                &request_account,
                client_type,
                &upstream_session_rewrite,
            );
            let rewritten_body_map = serde_json::from_slice(&final_body).unwrap_or(JsonValue::Null);
            let model_id = body_map.get("model").and_then(JsonValue::as_str).unwrap_or("");
            let mut final_headers = self.rewriter.rewrite_headers(
                &headers,
                &path,
                &request_account,
                client_type,
                model_id,
                &rewritten_body_map,
            );

            let upstream_token = if requires_upstream_authorization(&path) {
                match await_preparation(
                    scheduling_request.as_ref(),
                    self.account_svc.resolve_upstream_token(account.id),
                )
                .await?
                {
                    Ok(t) => Some(t),
                    Err(AppError::PermanentCredential(reason)) => {
                        diagnostics::error_stage("credentials");
                        self.disable_account_after_permanent_credential_failure(
                            &account, &reason, "gateway",
                        )
                        .await?;
                        permanent_credential_excluded = true;
                        exclude_ids.push(account.id);
                        drop(slot_guard);
                        continue;
                    }
                    Err(e) => {
                        // SlotReleaseGuard drop 会自动释放槽位
                        diagnostics::error_stage("credentials");
                        return Err(e);
                    }
                }
            } else {
                None
            };
            info!(
                "[耗时] 请求改写+Token解析: {:.0}ms",
                t_rewrite.elapsed().as_millis()
            );
            if let Some(upstream_token) = upstream_token.as_ref() {
                final_headers.insert("authorization".into(), format!("Bearer {}", upstream_token));
            }

            if let Some(response) = session_policy_block::check_current().await? {
                return Ok(response);
            }
            if should_bind_session {
                // 新会话绑定必须等到当前账号真正准备发往上游后再提交，避免 RPM/排队/Token
                // 失败把 session 提前污染到未实际承载请求的账号上。
                let _ = self
                    .account_svc
                    .bind_selected_session(&session_hash, account.id)
                    .await;
            }

            // 转发到上游
            let mut resp = match self
                .forward_request(
                    &method.to_string(),
                    &path,
                    &query,
                    &final_headers,
                    &final_body,
                    &request_encoding,
                    &request_account,
                    tls_profile,
                    &account_selection_context,
                    scheduling_request.as_ref(),
                )
                .await
            {
                Ok(r) => r,
                Err(AppError::SchedulingConflict) => continue,
                Err(e) => return Err(e),
            };
            if resp.status() == StatusCode::UNAUTHORIZED
                && let Some(failed_access_token) = upstream_token.as_deref()
            {
                match await_preparation(
                    scheduling_request.as_ref(),
                    self.recover_account_after_unauthorized(
                        &account,
                        failed_access_token,
                        "gateway",
                    ),
                )
                .await??
                {
                    Some(refreshed_token) => {
                        diagnostics::retry_reason("oauth_recovery");
                        final_headers.insert(
                            "authorization".into(),
                            format!("Bearer {}", refreshed_token),
                        );
                        resp = self
                            .forward_request(
                                method.as_ref(),
                                &path,
                                &query,
                                &final_headers,
                                &final_body,
                                &request_encoding,
                                &request_account,
                                tls_profile,
                                &account_selection_context,
                                scheduling_request.as_ref(),
                            )
                            .await?;
                        if resp.status() == StatusCode::UNAUTHORIZED {
                            diagnostics::error_stage("auth_recovery");
                            diagnostics::retry_reason("credentials_rejected");
                            self.disable_account_after_repeated_unauthorized(
                                &account,
                                &refreshed_token,
                                "gateway",
                            )
                            .await?;
                            auth_failure_excluded = true;
                            exclude_ids.push(account.id);
                            drop(slot_guard);
                            continue;
                        }
                    }
                    None => {
                        diagnostics::error_stage("auth_recovery");
                        diagnostics::retry_reason("credentials_rejected");
                        auth_failure_excluded = true;
                        exclude_ids.push(account.id);
                        drop(slot_guard);
                        continue;
                    }
                }
            }
            if resp.status() != StatusCode::TOO_MANY_REQUESTS {
                let codings = response_content_codings(resp.headers());
                let (parts, body) = resp.into_parts();
                let guarded = SlotGuardBody::new(
                    body,
                    slot_guard.defuse(),
                    req_start,
                    &account,
                    codings,
                )
                .with_tui_retirement(tui_route.as_ref().map(|_| self.account_svc.clone()));
                return Ok(safeguard_fallback::apply_safeguard_fallback(
                    Response::from_parts(parts, Body::new(guarded)),
                    safeguard_mode,
                )
                .await);
            }

            if let Some(response) = self
                .prepare_rate_limit_retry(
                    resp,
                    &account,
                    scheduling_request.as_ref(),
                    slot_guard,
                    &mut exclude_ids,
                    &mut backoff_retry_ids,
                    &mut last_resp,
                )
                .await?
            {
                return Ok(response);
            }
        }
    }
}
