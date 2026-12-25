//! 上游/Native/TUI 请求转发、被动用量观察与账号未授权恢复实现。

use super::*;

impl GatewayService {

    /// 两种发送路径共用明确429的后续动作，保留原请求期限及末次拒绝。
    /// @param response 已缓冲并完成分类的上游429。
    /// @param account 本次实际发送账号。
    /// @param scheduling 原请求的准入及绑定上下文。
    /// @param slot_guard 当前槽位及凭据活动，等待或换号前释放。
    /// @param exclude_ids 本轮已经排除的账号。
    /// @param backoff_retry_ids 已经执行过一次临时退避重试的账号。
    /// @param last_response 换号后候选耗尽时保留的末次429。
    /// @return 业务类拒绝返回响应；完成重试准备返回None；超出原期限返回错误。
    pub(super) async fn prepare_rate_limit_retry(
        &self,
        response: Response,
        account: &Account,
        scheduling: Option<&SchedulingRequest>,
        slot_guard: SlotReleaseGuard,
        exclude_ids: &mut Vec<i64>,
        backoff_retry_ids: &mut Vec<i64>,
        last_response: &mut Option<Response>,
    ) -> Result<Option<Response>, AppError> {
        let decision = response
            .extensions()
            .get::<RateLimitResponseDecision>()
            .map(|decision| decision.0.as_ref());
        let identity_bound = response
            .extensions()
            .get::<NativeOAuthIdentityBound>()
            .is_some();
        if matches!(decision, Some(RateLimitDecision::PassThrough)) {
            return Ok(Some(response));
        }
        if let Some(RateLimitDecision::RequestBackoff(delay)) = decision {
            self.account_svc
                .set_transient_rate_limit_backoff(account.id, *delay)
                .await;
            if !identity_bound && !backoff_retry_ids.contains(&account.id) {
                backoff_retry_ids.push(account.id);
                diagnostics::retry_reason("transient_rate_limit");
                // 退避与下一轮准备共用原截止，等待期间归还槽位及凭据活动。
                drop(slot_guard);
                await_preparation(
                    scheduling,
                    self.account_svc.wait_transient_rate_limit_backoff(account),
                )
                .await?;
                return Ok(None);
            }
        }
        if identity_bound {
            return Ok(Some(response));
        }
        warn!(
            "account {} returned 429, excluding and retrying",
            account.id,
        );
        exclude_ids.push(account.id);
        drop(slot_guard);
        diagnostics::retry_reason("account_rate_limit");
        *last_response = Some(response);
        Ok(None)
    }

    /// 转发通用 HTTP 请求并按入站编码链重新编码。
    /// @param method HTTP 方法。@param path 原请求路径。@param query 原查询字符串。
    /// @param headers 业务改写后的请求头。@param body 逻辑正文。@param request_encoding 入站编码。
    /// @param account 当前请求画像。@param tls_profile HTTP TLS 画像。
    /// @param account_selection_context 当前账号选择条件。@param scheduling_request 当前调度准入。
    /// @return 实际 HTTP 响应或本地错误。
    pub(super) async fn forward_request(
        &self,
        method: &str,
        path: &str,
        query: &str,
        headers: &HashMap<String, String>,
        body: &[u8],
        request_encoding: &RequestBodyEncoding,
        account: &Account,
        tls_profile: TlsProfileId,
        account_selection_context: &AccountSelectionContext,
        scheduling_request: Option<&SchedulingRequest>,
    ) -> Result<Response, AppError> {
        let target_url = upstream_url_with_base(&self.upstream_base, path, query);
        let url = reqwest::Url::parse(&target_url)
            .map_err(|_| AppError::BadRequest("无效的 Claude HTTP 路径".into()))?;
        let target_path = url.path();
        if account.request_backend == TUI_V2
            && !runtime_transport::direct_claude_metadata_request(method, target_path)
        {
            return Err(unsupported_tui_generation_endpoint());
        }
        let decoded_path = percent_decode_str(target_path).decode_utf8_lossy();
        if method == "POST" && matches!(decoded_path.trim_end_matches('/'),
            "/v1/messages" | "/v1/messages/batches" | "/v1/complete")
        {
            return Err(AppError::BadRequest("Claude 生成请求请使用 POST /v1/messages".into()));
        }

        debug!("upstream URL: {}", target_url);

        // 正文和 CCH 在上层已完成；此后只改变传输表示，诊断仍观察逻辑正文。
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
            method: method.to_string(),
            target_url,
            headers: ordered_anthropic_headers(path, &wire_headers),
            preserve_header_casing: !is_event_logging_path(path) && !path.starts_with("/api/eval/"),
        };
        let transport = if let Some(request) = scheduling_request {
            request.phase(RequestPhase::Preparing);
            let transport = await_preparation(
                Some(request),
                runtime_transport::prepare(account, request.remaining()?),
            )
            .await?
            .inspect_err(|_| diagnostics::error_stage("runtime_prepare"))?;
            Some((transport, request.admit(account).await?))
        } else {
            None
        };
        if let Some(response) = session_policy_block::check_current().await? {
            return Ok(response);
        }
        let response_result = if let Some((transport, permit)) = transport {
            permit.submitted();
            transport
                .submit(prepared, wire_body.as_ref(), UPSTREAM_TTFB_TIMEOUT)
                .await
        } else {
            runtime_transport::send(account, prepared, wire_body.as_ref(), UPSTREAM_TTFB_TIMEOUT)
                .await
        };
        let resp = match response_result {
            Ok(response) => response,
            Err(error) => {
                if matches!(error, AppError::BadGateway(_)) {
                    if let Some(request) = scheduling_request {
                        request.submission_failed(account.id);
                    }
                }
                return Err(error);
            }
        };

        self.finish_forward_response(
            resp,
            None,
            false,
            path,
            account,
            account_selection_context,
            scheduling_request,
        )
        .await
        .map(|response| {
            let codings = response_content_codings(response.headers());
            session_policy_block::observe_response(response, account.id, codings)
        })
    }

    pub(super) async fn observe_tui_passive_usage(
        &self,
        account_id: i64,
        status: StatusCode,
        headers: &HeaderMap,
    ) -> Option<RateLimitDecision> {
        let Some(usage) = extract_passive_usage(headers) else {
            return None;
        };
        let kind = match status {
            StatusCode::OK => UsageObservationKind::Allowed,
            StatusCode::TOO_MANY_REQUESTS
                if runtime_transport::tui_projection_marker(
                    headers,
                    runtime_transport::TUI_ERROR_SOURCE,
                    "managed_oauth_http",
                ) =>
            {
                UsageObservationKind::RejectedWindows(extract_rejected_passive_usage_windows(
                    headers,
                ))
            }
            _ => return None,
        };
        let rejected = kind.rejected_usage(&usage);
        self.record_passive_usage(account_id, usage, kind);
        let rejected = rejected?;
        match self
            .account_svc
            .handle_confirmed_quota_rejection(account_id, &rejected, parse_retry_after(headers))
            .await
        {
            Ok(decision) => decision,
            Err(error) => {
                warn!(account_id, %error, "V2 上游额度冷却写入失败");
                None
            }
        }
    }

    pub(super) fn record_passive_usage(&self, account_id: i64, usage: JsonValue, kind: UsageObservationKind) {
        let observed_at = chrono::Utc::now();
        let service = self.account_svc.clone();
        tokio::spawn(async move {
            if let Err(error) = service
                .update_passive_usage_observed_at(account_id, usage, kind, observed_at)
                .await
            {
                debug!(account_id, %error, "被动额度更新失败");
            }
        });
    }

    pub(super) async fn finish_tui_attempt(
        &self,
        response: reqwest::Response,
        account: &Account,
        request: &SchedulingRequest,
        body: &JsonValue,
        mut wire_attempt: Option<diagnostics::AttemptTrace>,
        attempt_id: String,
        capture_state: Option<&'static str>,
        started: std::time::Instant,
        fixture: bool,
        rejected_before_model: bool,
        repaired: bool,
    ) -> Result<Response, AppError> {
        let cli_input_rejected = !fixture && runtime_transport::tui_cli_input_rejected(&response);
        let rejected_before_model = rejected_before_model || cli_input_rejected;
        let capture_state = if capture_state == Some("queued") {
            match response.headers().get(runtime_transport::TUI_CAPTURE).map(HeaderValue::as_bytes) {
                // 即使模型步骤被拒绝，发送器仍可独立保存已经处理过的网关入口。
                Some(b"ingress_queued") => Some("queued"),
                _ if rejected_before_model => Some("not_submitted"),
                Some(b"queued") => Some("queued"),
                Some(b"disabled") => Some("disabled"),
                _ => Some("dropped"),
            }
        } else {
            capture_state
        };
        let repaired = repaired
            || runtime_transport::tui_projection_marker(
                response.headers(),
                runtime_transport::TUI_SIGNATURE_REPAIR,
                "applied",
            );
        let quota_decision = if !fixture {
            self.observe_tui_passive_usage(account.id, response.status(), response.headers())
                .await
        } else {
            None
        };
        let cli_version = response
            .headers()
            .get(runtime_transport::TUI_CLI_VERSION)
            .filter(|_| !fixture)
            .and_then(|value| value.to_str().ok())
            .map(str::to_owned);
        let body_source = response
            .headers()
            .get(runtime_transport::TUI_BODY_SOURCE)
            .and_then(|header| header.to_str().ok())
            .and_then(TuiBodySource::from_wire);
        let session_origin = response
            .headers()
            .get(runtime_transport::TUI_SESSION_ORIGIN)
            .and_then(|header| header.to_str().ok())
            .and_then(TuiSessionOrigin::from_wire);
        let instruction_location = response
            .headers()
            .get(runtime_transport::TUI_INSTRUCTION_LOCATION)
            .and_then(|header| header.to_str().ok())
            .and_then(TuiInstructionLocation::from_wire);
        let provider_error_source = runtime_transport::tui_failure_stage(
            response.headers(),
            &[
                "local_provider_http",
                "managed_oauth_http",
                "local_provider_event",
            ],
        );
        let model_response_received = body_source.is_some_and(|source| {
            runtime_transport::tui_projection_marker(
                response.headers(),
                runtime_transport::TUI_BODY_SOURCE,
                source.as_str(),
            )
        }) || matches!(
            provider_error_source,
            Some("local_provider_http" | "managed_oauth_http")
        );
        let opening_usage_placeholder = !fixture
            && model_response_received
            && body_source == Some(TuiBodySource::InteractiveCli)
            && runtime_transport::tui_projection_marker(
                response.headers(),
                runtime_transport::TUI_OPENING_USAGE_PLACEHOLDER,
                "1",
            );
        if !fixture {
            if rejected_before_model {
                diagnostics::observe_tui_model(
                    diagnostics::TuiModelObservation::RejectedBeforeSend,
                );
            } else if model_response_received {
                // 私有头已经收到模型证据，公开投影或正文读取随后仍可能失败。
                diagnostics::observe_tui_model(
                    diagnostics::TuiModelObservation::ResponseReceived,
                );
            }
        }
        let partial_usage = (!fixture)
            .then(|| runtime_transport::TuiPartialUsage::from_response(&response))
            .flatten();
        let mut response =
            runtime_transport::tui_public_response(response, (!fixture).then_some(account.id))
                .await
                .inspect_err(|_| {
                    if let Some(trace) = &mut wire_attempt {
                        trace.transport_error();
                    }
                })?;
        if let Some(usage) = &partial_usage {
            response.extensions_mut().insert(usage.clone());
        }
        let refusal_projection = response
            .extensions_mut()
            .remove::<RefusalProjectionFailure>()
            .filter(|_| !fixture && provider_error_source == Some("local_provider_event"));
        if response.status() == StatusCode::TOO_MANY_REQUESTS
            && let Some(decision) = quota_decision
        {
            request.capacity_rejected(account.id);
            response
                .extensions_mut()
                .insert(RateLimitResponseDecision(Arc::new(decision)));
        }
        if refusal_projection.is_some() && !model_response_received {
            diagnostics::observe_tui_model(diagnostics::TuiModelObservation::ResponseReceived);
        }
        let projected = !fixture
            && response
                .extensions_mut()
                .remove::<runtime_transport::TuiGatewayIds>()
                .is_some();
        let opening_usage_placeholder =
            opening_usage_placeholder && projected && response.status() == StatusCode::OK;
        if opening_usage_placeholder {
            response
                .extensions_mut()
                .insert(runtime_transport::TuiOpeningUsagePlaceholder);
        }
        let submission_unknown = !fixture
            && response.status() == StatusCode::BAD_GATEWAY
            && !model_response_received
            && provider_error_source.is_none()
            && !rejected_before_model;
        if submission_unknown {
            // JSON 委托只证明账号侧交付了私有响应。缺少模型来源时，仍需保留提交状态未知。
            diagnostics::tui_submission_unknown();
            if !projected && let Some(mut attempt) = wire_attempt.take() {
                attempt.transport_error();
            }
        }
        if projected || wire_attempt.is_some() {
            // 诊断反馈仍使用实际正文终态。收到 HTTP 200 只代表已经打开响应。
            if let Some(mut attempt) =
                wire_attempt.or_else(|| diagnostics::prepare_tui_attempt(account, body))
            {
                if repaired {
                    attempt.tui_thinking_removed();
                }
                if cli_input_rejected {
                    attempt.tui_cli_input_rejected();
                }
                if let Some(failure) = &refusal_projection {
                    attempt.tui_refusal_projection_failed(failure.upstream_status);
                }
                if submission_unknown {
                    attempt.tui_submission_unknown();
                    // 与裸私有 502 一致，账号调度仍收到传输失败反馈。
                    request.response_headers(account.id, response.status().as_u16());
                } else {
                    attempt.with_feedback(request.clone());
                }
                attempt.tui_sources(
                    cli_version.as_deref(),
                    body_source,
                    session_origin,
                    instruction_location,
                    (!fixture).then_some(
                        !rejected_before_model
                            && (model_response_received || refusal_projection.is_some()),
                    ),
                );
                if opening_usage_placeholder {
                    attempt.ignore_opening_usage();
                }
                attempt.tui_capture(attempt_id, capture_state);
                if let Some(usage) = &partial_usage {
                    attempt.tui_partial_usage(&usage.0);
                }
                attempt.commit_native(started);
                if !submission_unknown && refusal_projection.is_none() {
                    attempt.headers(
                        response.status().as_u16(),
                        response.headers(),
                        response_content_codings(response.headers()),
                    );
                }
                return Ok(attempt.wrap(response));
            }
            if response.status().is_success() {
                return Ok(response);
            }
        }
        if refusal_projection.is_none() {
            request.response_headers(account.id, response.status().as_u16());
        }
        Ok(response)
    }

    /// 共用被动额度观察与响应字节处理，业务重试由各自调用方决定。
    /// @param resp 实际提交取得的原始 HTTP 响应。
    /// @param diagnostic 当前真实构造的诊断观察器。
    /// @param native_upstream 本次原生 OAuth 发送已取得受信 sender 的上游证据。
    /// @param path 上游路径。
    /// @param account 承载账号。
    /// @param account_selection_context 限额决策上下文。
    /// @param scheduling_request 当前准入上下文。
    /// @return 保持状态、用量和流生命周期的响应。
    pub(super) async fn finish_forward_response(
        &self,
        resp: reqwest::Response,
        mut diagnostic: Option<diagnostics::AttemptTrace>,
        native_upstream: bool,
        path: &str,
        account: &Account,
        account_selection_context: &AccountSelectionContext,
        scheduling_request: Option<&SchedulingRequest>,
    ) -> Result<Response, AppError> {
        if diagnostic.is_none() {
            if let Some(request) = scheduling_request {
                request.response_headers(account.id, resp.status().as_u16());
            }
        }

        if let Some(trace) = diagnostic.as_mut() {
            trace.headers(
                resp.status().as_u16(),
                resp.headers(),
                response_content_codings(resp.headers()),
            );
        }

        let status_code = resp.status().as_u16();
        debug!("upstream response: {}", status_code);

        // 429：上游拒绝了这条请求。先缓冲（很小的）响应体,据此区分两类 429：
        // - 「单请求级拒绝」（如长上下文需 usage credits、额度不足）：与账号容量无关,
        //   绝不隔离账号,直接把 429 透传回客户端(否则一条坏请求会把整个号打成「限流中」)。
        // - 「账号级限流」（撞 5h/7d 墙、真·速率限制）：交给 handle_rate_limit 决定隔离时长。
        // 判定依据(响应体关键字 / retry-after 头)由 handle_rate_limit 内部处理。
        if status_code == 429 {
            // bytes() 会消费 resp,故先克隆需要的响应头
            let headers_429 = resp.headers().clone();
            let retry_after = parse_retry_after(&headers_429);
            // 用这条 429 响应自带的 ratelimit 头做撞墙判断(被动,不再主动查 usage 接口)
            let usage_from_headers = extract_passive_usage(&headers_429);
            let usage_kind = UsageObservationKind::RejectedWindows(
                extract_rejected_passive_usage_windows(&headers_429),
            );
            let rate_limit_usage = usage_from_headers.as_ref().map(|usage| {
                usage_kind
                    .rejected_usage(usage)
                    .unwrap_or_else(|| serde_json::json!({}))
            });
            if let Some(usage_json) = usage_from_headers.clone() {
                self.record_passive_usage(account.id, usage_json, usage_kind);
            }
            let body_result = resp.bytes().await;
            let complete = body_result.is_ok();
            let body_bytes = body_result.unwrap_or_default();
            if let Some(trace) = diagnostic.as_mut() {
                trace.buffered(&body_bytes, complete);
            }
            // 业务判断使用解压后的文本；下游响应稍后用统一的 buffered error 逻辑保持 body 与传输头一致。
            let decoded_body = decode_upstream_error_body(&body_bytes, &headers_429);
            let body_snippet = String::from_utf8_lossy(&decoded_body).into_owned();
            warn!(
                "上游错误响应: account={} path={} status={} body={}",
                account.id,
                path,
                status_code,
                safe_upstream_error_log_body(&body_bytes, &headers_429)
            );

            let rate_limit_decision = match self
                .account_svc
                .handle_rate_limit_with_context(
                    account,
                    retry_after,
                    &body_snippet,
                    rate_limit_usage,
                    account_selection_context,
                )
                .await
            {
                Ok(decision) => Some(decision),
                Err(e) => {
                    warn!(
                        "failed to handle rate limit for account {}: {}",
                        account.id, e
                    );
                    None
                }
            };
            if let Some(request) = scheduling_request {
                if rate_limit_decision
                    .as_ref()
                    .is_some_and(|decision| !matches!(decision, RateLimitDecision::PassThrough))
                {
                    request.capacity_rejected(account.id);
                }
            }
            let (downstream_body, remove_transport_headers) =
                buffered_error_body_for_downstream(body_bytes.clone(), &headers_429);

            // 用缓冲的 body 重建 429 响应（无需流式）。若 body 已为下游解压,同步移除编码/长度等传输头。
            let mut rb = Response::builder().status(StatusCode::TOO_MANY_REQUESTS);
            for (k, v) in headers_429.iter() {
                if should_skip_buffered_response_header(k.as_str(), remove_transport_headers) {
                    continue;
                }
                rb = rb.header(k.clone(), v.clone());
            }
            let mut response = rb
                .body(Body::from(downstream_body))
                .map_err(|e| AppError::Internal(format!("build 429 response: {}", e)))?;
            if let Some(decision) = rate_limit_decision {
                response
                    .extensions_mut()
                    .insert(RateLimitResponseDecision(Arc::new(decision)));
            }
            return Ok(response);
        }

        // 成功响应只做被动采集，不触发 usage API；429 已在上方按拒绝样本持久化。
        if resp.status().is_success()
            && let Some(usage_json) = extract_passive_usage(resp.headers())
        {
            self.record_passive_usage(account.id, usage_json, UsageObservationKind::Allowed);
        }

        if status_code >= 400 {
            let response_headers = resp.headers().clone();
            let body_result = resp.bytes().await;
            let complete = body_result.is_ok();
            let upstream_body_bytes = body_result.unwrap_or_default();
            let policy_reason = if status_code != 401 && status_code != 429 {
                serde_json::from_slice::<serde_json::Value>(&decode_upstream_error_body(
                    &upstream_body_bytes,
                    &response_headers,
                ))
                .ok()
                .as_ref()
                .and_then(session_policy_block::classify)
            } else {
                None
            };
            if let Some(reason) = policy_reason {
                session_policy_block::remember_current(account.id, reason).await?;
            }
            if policy_reason.is_none() {
                // 处理认证失败：403 永久停用（但如果账号已处于 429 限流中则跳过，避免误判）
                if status_code == 403 {
                    let is_rate_limited = account
                        .rate_limit_reset_at
                        .map(|reset| Utc::now() < reset)
                        .unwrap_or(false);
                    if is_rate_limited {
                        warn!(
                            "account {} got 403 while rate-limited, skipping permanent disable",
                            account.id
                        );
                    } else if let Err(e) = self
                        .account_svc
                        .disable_account(account.id, AccountStatus::Disabled, "403 认证失败", None)
                        .await
                    {
                        warn!("failed to disable account {} for 403: {}", account.id, e);
                    } else {
                        warn!("account {} permanently disabled for 403", account.id);
                    }
                }
            }
            if let Some(trace) = diagnostic.as_mut() {
                trace.buffered(&upstream_body_bytes, complete);
            }
            // sender 已去除压缩头并返回逻辑字节；仅识别完整的有界 JSON 认证拒绝。
            let native_oauth_rejected = if native_upstream
                && status_code == 401
                && complete
                && upstream_body_bytes.len() <= NATIVE_AUTH_ERROR_BODY_LIMIT
                && response_content_codings(&response_headers).is_empty()
            {
                serde_json::from_slice::<JsonValue>(&upstream_body_bytes)
                    .ok()
                    .and_then(|value| {
                        let error = &value["error"];
                        (error["type"] == "authentication_error").then(|| {
                            if error["message"] == "OAuth access token has been revoked." {
                                NativeOAuthRejection::Revoked
                            } else {
                                NativeOAuthRejection::Authentication
                            }
                        })
                    })
            } else {
                None
            };
            warn!(
                "上游错误响应: account={} path={} status={} body={}",
                account.id,
                path,
                status_code,
                safe_upstream_error_log_body(&upstream_body_bytes, &response_headers)
            );
            let (body_bytes, remove_transport_headers) =
                buffered_error_body_for_downstream(upstream_body_bytes.clone(), &response_headers);
            let mut response = rebuild_buffered_upstream_response(
                status_code,
                &response_headers,
                body_bytes,
                remove_transport_headers,
            )?;
            if policy_reason.is_some() {
                response
                    .extensions_mut()
                    .insert(session_policy_block::PolicyRefusal);
            } else if let Some(rejection) = native_oauth_rejected {
                response.extensions_mut().insert(rejection);
            } else if status_code == 400
                && complete
                && upstream_body_bytes.len() <= SIGNATURE_ERROR_BODY_LIMIT
                && is_signature_rejection(&decode_upstream_error_body(
                    &upstream_body_bytes,
                    &response_headers,
                ))
            {
                // 只交付已完整收到的明确签名拒绝；普通400和不完整响应沿原路径返回。
                response.extensions_mut().insert(SignatureRejection);
            }
            return Ok(response);
        }

        // 构建响应
        let mut response_builder = Response::builder()
            .status(StatusCode::from_u16(status_code).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR));

        for (k, v) in resp.headers() {
            let name = k.as_str();
            // 过滤已知 AI Gateway / 代理指纹响应头，防止客户端检测并上报
            if is_gateway_fingerprint_header(name) {
                continue;
            }
            response_builder = response_builder.header(k.clone(), v.clone());
        }

        let is_sse = resp.headers().get(CONTENT_TYPE)
            .and_then(|value| value.to_str().ok())
            .is_some_and(|value| value.split(';').next().is_some_and(|kind| kind.trim().eq_ignore_ascii_case("text/event-stream")));
        let mut config = if is_sse && path != "/v1/messages" {
            *self.stream_stability_config.read().await
        } else {
            default_stream_stability_config()
        };
        // 插入心跳会改变字节数，保持压缩、固定长度和非 SSE 的传输表示。
        config.keepalive_enabled &= is_sse
            && response_content_codings(resp.headers()).is_empty()
            && !resp.headers().contains_key(CONTENT_LENGTH);
        let upstream_request_id = extract_upstream_request_id(resp.headers());
        let body = Body::from_stream(stable_upstream_stream(
            resp.bytes_stream(),
            account.id.to_string(),
            upstream_request_id,
            config,
        ));

        let response = response_builder
            .body(body)
            .map_err(|e| AppError::Internal(format!("build response: {}", e)))?;
        Ok(match diagnostic {
            Some(trace) => trace.wrap(response),
            None => response,
        })
    }

    /// 原生消息仅对明确签名400同账号降级一次，已确认历史在后续发送前降级。
    /// @param account 已选定账号，重试保持归属。
    /// @param headers 原始调用方头。
    /// @param body 原始HTTP逻辑正文，用于入站证据。
    /// @param body_map 原始消息历史。
    /// @param client_type 已识别的客户端类型。
    /// @param session_hash 真实会话作用域。
    /// @param selection 当前账号选择条件。
    /// @param scheduling 原请求准入和截止时间。
    /// @param bind_session 首次发送是否建立会话绑定。
    /// @param message_cache 原请求冻结的消息断点策略。
    /// @param disabled_thinking 原请求冻结的顶层thinking兼容配置。
    /// @param main_prompt 仅主会话生成启用账号子代理提示。
    /// @param oauth_retry_used 本请求是否已实际提交过认证重试。
    /// @param native_fork V1 接手时对应的独立生成登记。
    /// @return 最多一次修复或认证重试后的原生响应。
    pub(super) async fn forward_native_messages(
        &self,
        account: &Account,
        headers: &[(String, String)],
        body: &[u8],
        body_map: &JsonValue,
        client_type: ClientType,
        session_hash: &str,
        selection: &AccountSelectionContext,
        scheduling: Option<&SchedulingRequest>,
        bind_session: bool,
        message_cache: MessageCacheControlRewrite,
        disabled_thinking: &DisabledThinkingRewrite,
        main_prompt: bool,
        oauth_retry_used: &mut bool,
        native_fork: Option<&NativeTurn>,
    ) -> Result<Response, AppError> {
        let deadline = scheduling
            .map(SchedulingRequest::deadline)
            .unwrap_or_else(|| TokioInstant::now() + UPSTREAM_TTFB_TIMEOUT)
            .min(TokioInstant::now() + UPSTREAM_TTFB_TIMEOUT);
        // 修复记录跟随改写前真实会话；缺少明确会话时只做本次修复，避免启发式会话哈希误合并。
        let real_session = extract_session_id_from_body(body_map)
            .or_else(|| native_pool_session(headers, body_map));
        let cached = if real_session
            .as_deref()
            .is_some_and(|session| self.native_signature_repairs.contains(session, body_map))
        {
            serde_json::to_vec(body_map)
                .ok()
                .and_then(|body| strip_thinking_from_messages_request(&body))
                .and_then(|body| serde_json::from_slice::<JsonValue>(&body).ok())
        } else {
            None
        };
        let sending = cached.as_ref().unwrap_or(body_map);
        let subagent_prompt = if main_prompt {
            account.claude_subagent_prompt
        } else {
            AccountPromptPlacement::Off
        };
        let (response, rejected_oauth) = self
            .forward_native_messages_once(
                account,
                headers,
                body,
                body_map,
                sending,
                client_type,
                session_hash,
                selection,
                scheduling,
                bind_session,
                message_cache,
                disabled_thinking,
                subagent_prompt,
                None,
                native_fork,
            )
            .await?;
        if let Some(first) = rejected_oauth
            && !*oauth_retry_used
            && TokioInstant::now() < deadline
        {
            // 这里只接受已提交的新凭据，避免因一个 401 发起新的换票。
            let current = timeout_at(deadline, async {
                let _activity = self.account_svc.upstream_activity(account.id).await?;
                self.account_svc.get_account(account.id).await
            })
            .await;
            let Ok(Ok(current)) = current else {
                return Ok(response);
            };
            let Some(expires_at) = current.expires_at else {
                return Ok(response);
            };
            if current.status != AccountStatus::Active
                || !current.has_valid_oauth_access_token(0)
                || first.bearer_digest == <[u8; 32]>::from(Sha256::digest(&current.access_token))
                || TokioInstant::now() >= deadline
            {
                return Ok(response);
            }
            let mut submitted = false;
            let replay = NativeOAuthRetry {
                first: &first,
                bearer: current.access_token,
                expires_at,
                deadline,
                submitted: &mut submitted,
            };
            let retried = timeout_at(
                deadline,
                self.forward_native_messages_once(
                    account,
                    headers,
                    body,
                    body_map,
                    sending,
                    client_type,
                    session_hash,
                    selection,
                    scheduling,
                    false,
                    message_cache,
                    disabled_thinking,
                    subagent_prompt,
                    Some(replay),
                    native_fork,
                ),
            )
            .await;
            // 尚未提交时保持原 401；提交状态不明时不得再次发送。
            return if submitted {
                *oauth_retry_used = true;
                let (mut response, _) = retried
                    .map_err(|_| AppError::BadGateway("原生认证恢复超时，提交状态未知".into()))??;
                if first.reason == NativeOAuthRejection::Revoked {
                    response.extensions_mut().insert(NativeOAuthIdentityBound);
                }
                Ok(response)
            } else {
                Ok(response)
            };
        }
        if response.extensions().get::<SignatureRejection>().is_none() {
            return Ok(response);
        }
        let repair = serde_json::to_vec(sending)
            .ok()
            .and_then(|body| strip_thinking_from_messages_request(&body))
            .and_then(|body| serde_json::from_slice::<JsonValue>(&body).ok());
        let Some(repair) = repair else {
            return Ok(response);
        };
        if TokioInstant::now() >= deadline {
            return Ok(response);
        }
        // 第一次错误已经完整读取且尝试已收口；同一准入对象为第二次发送重新取得许可。
        drop(response);
        diagnostics::retry_reason("signature_repair");
        // 修复沿用第一次调用开始时的总预算，准备和发送都不能重置超时。
        let (response, _) = timeout_at(
            deadline,
            self.forward_native_messages_once(
                account,
                headers,
                body,
                body_map,
                &repair,
                client_type,
                session_hash,
                selection,
                scheduling,
                false,
                message_cache,
                disabled_thinking,
                subagent_prompt,
                None,
                native_fork,
            ),
        )
        .await
        .map_err(|_| AppError::BadGateway("原生签名修复超时，提交结果未知".into()))??;
        if response.status().is_success()
            && let Some(session) = real_session.as_deref()
        {
            self.native_signature_repairs.remember(session, body_map);
        }
        Ok(response)
    }

    /// 原始 Messages 交给固定源版本，每个作业只提交一次模型调用。
    /// @param account 准入已冻结的账号。
    /// @param headers 保留重复值的调用方请求头。
    /// @param body 原始逻辑正文。
    /// @param ingress_body_map 映射和签名修复前的原始入站正文。
    /// @param body_map 原始 JSON，用于会话及用量观察。
    /// @param client_type 原始客户端类别，只对已识别 CC 会话应用既有池。
    /// @param session_hash 现有网关稳定会话标识。
    /// @param selection 账号限额决策上下文。
    /// @param scheduling 当前调度准入。
    /// @param bind_session 是否提交新会话绑定。
    /// @param message_cache 原请求冻结的消息断点策略。
    /// @param disabled_thinking 原请求冻结的顶层thinking兼容配置。
    /// @param subagent_prompt 本次账号冻结的子代理提示落点。
    /// @param oauth_retry 已核验可复用的新凭据及首发映射。
    /// @param native_fork 本次独立生成登记。
    /// @return 单次响应及仅供本请求比较的首发认证拒绝快照。
    pub(super) async fn forward_native_messages_once(
        &self,
        account: &Account,
        headers: &[(String, String)],
        body: &[u8],
        ingress_body_map: &JsonValue,
        body_map: &serde_json::Value,
        client_type: ClientType,
        session_hash: &str,
        selection: &AccountSelectionContext,
        scheduling: Option<&SchedulingRequest>,
        bind_session: bool,
        message_cache: MessageCacheControlRewrite,
        disabled_thinking: &DisabledThinkingRewrite,
        subagent_prompt: AccountPromptPlacement,
        mut oauth_retry: Option<NativeOAuthRetry<'_>>,
        native_fork: Option<&NativeTurn>,
    ) -> Result<(Response, Option<RejectedNativeOAuthAttempt>), AppError> {
        validate_native_account_features(account, headers, body_map)?;
        let log_mode = diagnostics::current_log_mode();
        let ingress_headers = headers;
        let ingress_body = ingress_body_map;
        let pool_session = native_pool_session(headers, body_map);
        let original_session =
            extract_session_id_from_body(body_map).or_else(|| pool_session.clone());
        // 冲突或重复 session 头交给原二进制拒绝，不能先映射而抹去错误证据。
        let mut rewrite = if let Some(retry) = oauth_retry.as_ref() {
            retry.first.session_rewrite.clone()
        } else if client_type == ClientType::ClaudeCode && pool_session.is_some() {
            await_preparation(
                scheduling,
                self.build_upstream_session_rewrite(
                    account,
                    "/v1/messages",
                    body_map,
                    client_type,
                    pool_session.as_deref(),
                    None,
                ),
            )
            .await?
        } else {
            UpstreamSessionRewrite::default()
        };
        if rewrite
            .message
            .as_ref()
            .and_then(|resolved| resolved.upstream_session_id.as_deref())
            .is_some_and(|session| session.len() != 36 || Uuid::parse_str(session).is_err())
        {
            warn!(
                "原生会话池映射失败开放: account={} reason=invalid_target",
                account.id
            );
            rewrite.message = None;
        }
        diagnostics::session_context(
            account.id,
            original_session.as_deref(),
            rewrite.message.as_ref(),
        );
        let (mut native_body, native_headers, mut context) =
            map_native_session(body_map, headers, &rewrite)?;
        // 仅命中时取得业务副本，复用已有会话映射分配；原始诊断与历史签名保持各自归属。
        if disabled_thinking.should_rewrite(native_body.as_ref()) {
            rewrite_disabled_thinking_to_adaptive(native_body.to_mut(), disabled_thinking);
        }
        let body_map = native_body.as_ref();
        let headers = native_headers.as_ref();
        let bearer = if let Some(retry) = oauth_retry.as_mut() {
            std::mem::take(&mut retry.bearer)
        } else {
            await_preparation(
                scheduling,
                self.account_svc.resolve_upstream_token(account.id),
            )
            .await?
            .inspect_err(|_| diagnostics::error_stage("credentials"))?
        };
        let bearer_digest =
            (account.auth_type == AccountAuthType::Oauth).then(|| Sha256::digest(&bearer).into());
        let ingress_capture =
            crate::service::native_capture::ingress(log_mode, ingress_headers, body, ingress_body, &bearer);
        let transport = await_preparation(
            scheduling,
            runtime_transport::prepare(
                account,
                scheduling
                    .map(|request| request.remaining())
                    .transpose()?
                    .unwrap_or(std::time::Duration::from_secs(120)),
            ),
        )
        .await?
        .inspect_err(|_| diagnostics::error_stage("runtime_prepare"))?;
        let execution_location = transport.execution_location();
        let native_capabilities = await_preparation(scheduling, transport.native_ready())
            .await?
            .inspect_err(|_| diagnostics::error_stage("native_prepare"))?;
        if extract_session_id_from_body(body_map).is_none()
            && !headers
                .iter()
                .any(|(name, _)| name.eq_ignore_ascii_case("x-claude-code-session-id"))
        {
            // 普通 API 沿用网关稳定会话；完整原生上下文由二进制按同次正文解析。
            let digest = Sha256::digest(session_hash.as_bytes());
            let mut bytes = [0; 16];
            bytes.copy_from_slice(&digest[..16]);
            context["sessionId"] = serde_json::json!(Uuid::from_bytes(bytes).to_string());
        }
        let mut native_body = native_body.into_owned();
        let (apply_native_ignore, moved_system_cache) =
            match account.effective_native_system_prompt_policy() {
                TuiSystemPromptPolicy::UserReminder => (
                    false,
                    prepare_native_system_reminder(&mut native_body, client_type),
                ),
                TuiSystemPromptPolicy::Ignore => (
                    prepare_native_system_ignore(
                        &mut native_body,
                        &mut context,
                        client_type,
                        native_capabilities.ignore_system_prompt,
                    )?,
                    false,
                ),
                _ => (false, false),
            };
        let id = Uuid::new_v4().to_string();
        let mut input = serde_json::json!({"schema_version":1,"request_id":id,"headers":headers,"context":context});
        // 映射副本直接移入信封，大正文无需在 json! 中再次完整序列化和复制。
        input["body"] = native_body;
        if apply_native_ignore {
            input["ignore_client_system_prompt"] = JsonValue::Bool(true);
        }
        if subagent_prompt != AccountPromptPlacement::Off && native_capabilities.subagent_prompt {
            input["claude_subagent_prompt"] = serde_json::json!({
                "position": subagent_prompt, "text": CLAUDE_SUBAGENT_INSTRUCTION,
            });
        }
        let cache_ttl = if let Some(retry) = oauth_retry.as_ref() {
            retry.first.cache_ttl
        } else {
            self.cache_control_ttls.read().await.main
        };
        let submission = NativeSubmission {
            source_version: NativeSourceVersion::Cc293,
            // 系统断点移入提醒后，固定运行时无法识别其来源。沿现有保留布局能力保护整轮断点。
            message_cache_policy: (message_cache == MessageCacheControlRewrite::Sub2api
                && !moved_system_cache)
                .then(|| "sub2api".into()),
            cache_ttl_rewrite: Some(cache_ttl.as_str().to_string()),
            ingress_capture,
            log_mode,
            request: PreparedRequest {
                account_id: account.id,
                environment_id: String::new(),
                generation: 0,
                request_id: id.clone(),
                deadline_unix_ms: 0,
                method: "POST".into(),
                target_url: format!("{}/v1/messages", self.upstream_base.trim_end_matches('/')),
                headers: Vec::new(),
                preserve_header_casing: false,
                tls_profile: TlsProfileId::default(),
            },
            input,
            bearer,
            device_id: account.device_id.clone(),
            account_uuid: account.account_uuid.clone(),
            organization_uuid: account.organization_uuid.clone(),
            email: account.email.clone(),
            concurrency: account.concurrency,
        };
        let permit = if let Some(request) = scheduling {
            Some(request.admit(account).await?)
        } else {
            None
        };
        if bind_session {
            let _ = self
                .account_svc
                .bind_selected_session(session_hash, account.id)
                .await;
        }
        if let Some(response) = session_policy_block::check_current().await? {
            return Ok((response, None));
        }
        let submit_budget = if let Some(retry) = oauth_retry {
            let remaining = retry
                .deadline
                .saturating_duration_since(TokioInstant::now());
            if remaining.as_millis() == 0 || retry.expires_at <= Utc::now() {
                return Err(AppError::ServiceUnavailable("原生认证重试期限已到".into()));
            }
            diagnostics::retry_reason("oauth_recovery");
            *retry.submitted = true;
            remaining
        } else {
            UPSTREAM_TTFB_TIMEOUT
        };
        if let Some(permit) = permit {
            permit.submitted();
        }
        if let Some(turn) = native_fork {
            turn.mark_submitted();
        }
        info!(request_id = ?diagnostics::current_request_id(), native_job_id = %id,
            account_id = account.id, layer = "gateway", reason = "native_submission",
            "已提交本次原生作业");
        let native_started = Instant::now();
        let mut response = match transport.submit_native(submission, submit_budget).await {
            Ok(response) => response,
            Err(error) => {
                if matches!(error, AppError::ServiceUnavailable(_)) {
                    diagnostics::error_stage("native_prepare");
                }
                if matches!(error, AppError::BadGateway(_)) {
                    if let Some(request) = scheduling {
                        request.submission_failed(account.id);
                    }
                }
                return Err(error);
            }
        };
        // 仅消费受信 sender 的固定诊断；私有头在返回调用方之前移除。
        let rejection = response
            .headers_mut()
            .remove(REJECTION_HEADER)
            .and_then(|value| value.to_str().ok().and_then(rejection_reason));
        let rejection_capture = response
            .headers_mut()
            .remove(REJECTION_CAPTURE_HEADER)
            .and_then(|value| {
                value
                    .to_str()
                    .ok()
                    .filter(|value| matches!(*value, "queued" | "disabled" | "dropped"))
                    .map(str::to_owned)
            });
        if response.status().is_client_error()
            && let Some(status) = rejection_capture
        {
            diagnostics::native_rejection(rejection, &id, &status);
        }
        let observation = response
            .headers_mut()
            .remove(NATIVE_OBSERVATION_HEADER)
            .and_then(|value| {
                value
                    .to_str()
                    .ok()
                    .filter(|value| value.len() <= 8192)
                    .and_then(|value| STANDARD.decode(value).ok())
            })
            .and_then(|bytes| serde_json::from_slice::<NativeRequestObservation>(&bytes).ok())
            .filter(|observation| observation.source_version == NativeSourceVersion::Cc293);
        let native_upstream = observation.as_ref().is_some_and(|observation| {
            observation.schema_version == 1
                && observation.body_sha256.len() == 64
                && observation
                    .body_sha256
                    .bytes()
                    .all(|byte| byte.is_ascii_hexdigit())
        });
        let mut diagnostic = observation
            .and_then(|observation| diagnostics::prepare_native_attempt(account, observation, &id));
        if let Some(trace) = diagnostic.as_mut() {
            if let Some(request) = scheduling {
                trace.with_feedback(request.clone());
            }
            trace.with_execution_location(execution_location);
            trace.commit_native(native_started);
        } else if response.status().is_success() || response.status().is_server_error() {
            diagnostics::local_outcome("native293_unobserved");
            diagnostics::error_stage("native_observation");
        } else {
            diagnostics::error_stage("native_prepare");
        }
        // 此处分流尚无最终出站正文；禁止把调用方快照写成最终构造的全文证据。
        let mut response = self
            .finish_forward_response(
                response,
                diagnostic,
                native_upstream && bearer_digest.is_some(),
                "/v1/messages",
                account,
                selection,
                scheduling,
            )
            .await?;
        let rejected_oauth = response
            .extensions_mut()
            .remove::<NativeOAuthRejection>()
            .zip(bearer_digest)
            .map(|(reason, bearer_digest)| RejectedNativeOAuthAttempt {
                reason,
                bearer_digest,
                session_rewrite: rewrite,
                cache_ttl,
            });
        if let Some(rejection) = &rejected_oauth
            && rejection.reason == NativeOAuthRejection::Revoked
            && self
                .account_svc
                .disable_oauth_for_failed_token_digest(
                    account.id,
                    rejection.bearer_digest,
                    NATIVE_OAUTH_REVOKED_REASON,
                )
                .await
                .is_err()
        {
            // 隔离写入异常时仍交付已经收到的上游鉴权证据。
            warn!(account_id = account.id, "原生撤销凭据条件停用失败");
        }
        let codings = response_content_codings(response.headers());
        Ok((
            session_policy_block::observe_response(response, account.id, codings),
            rejected_oauth,
        ))
    }

    pub(super) async fn recover_account_after_unauthorized(
        &self,
        account: &Account,
        failed_access_token: &str,
        request_kind: &str,
    ) -> Result<Option<String>, AppError> {
        match account.auth_type {
            AccountAuthType::Oauth => {
                match self
                    .account_svc
                    .recover_upstream_token_after_unauthorized(account.id, failed_access_token)
                    .await
                {
                    Ok(token) => {
                        warn!(
                            "account {} recovered OAuth token after upstream 401, retrying {} once",
                            account.id, request_kind
                        );
                        Ok(Some(token))
                    }
                    Err(e) => {
                        warn!(
                            "account {} OAuth recovery failed after upstream 401 for {}: {}",
                            account.id, request_kind, e
                        );
                        self.disable_oauth_for_failed_token(
                            account.id,
                            failed_access_token,
                            "401 OAuth 认证恢复失败",
                        )
                        .await?;
                        Ok(None)
                    }
                }
            }
            AccountAuthType::SetupToken => {
                warn!(
                    "account {} SetupToken rejected with upstream 401 for {}",
                    account.id, request_kind
                );
                self.account_svc
                    .disable_for_auth_failure(account.id, "401 SetupToken 认证失败")
                    .await?;
                Ok(None)
            }
        }
    }

    pub(super) async fn disable_account_after_repeated_unauthorized(
        &self,
        account: &Account,
        failed_access_token: &str,
        request_kind: &str,
    ) -> Result<(), AppError> {
        warn!(
            "account {} still returned upstream 401 after OAuth recovery for {}",
            account.id, request_kind
        );
        self.disable_oauth_for_failed_token(
            account.id,
            failed_access_token,
            "401 OAuth 刷新后仍认证失败",
        )
        .await
    }

    /// 只按真正收到 401 的令牌停用，保护刷新/重授权之后的新凭据。
    /// @param id 原请求账号。
    /// @param failed_access_token 上游拒绝的实际 AT。
    /// @param reason 已有认证停用原因。
    /// @return 完成条件写入或忽略过期回包。
    pub(super) async fn disable_oauth_for_failed_token(
        &self,
        id: i64,
        failed_access_token: &str,
        reason: &str,
    ) -> Result<(), AppError> {
        self.account_svc
            .disable_oauth_for_failed_token(id, failed_access_token, reason)
            .await
            .map(|_| ())
    }

    pub(super) async fn disable_account_after_permanent_credential_failure(
        &self,
        account: &Account,
        reason: &str,
        request_kind: &str,
    ) -> Result<(), AppError> {
        warn!(
            "account {} has permanent credential failure before {} forwarding: {}",
            account.id, request_kind, reason
        );
        self.account_svc
            .disable_for_auth_failure_if_current(account, reason)
            .await
    }
}

/// 提取可转为字符串的请求头，仅对 beta 合并所有同名值。
/// @param headers 原始请求头，同名 beta 值按插入顺序读取。
/// @return 保留有效空 beta、跳过非法值且其它头仍取最后有效值的映射。
pub(super) fn extract_headers(headers: &HeaderMap) -> HashMap<String, String> {
    let mut map = HashMap::new();
    for (k, v) in headers {
        if k.as_str() == "anthropic-beta" {
            continue;
        }
        if let Ok(val) = v.to_str() {
            map.insert(k.to_string(), val.to_string());
        }
    }
    let mut beta: Option<String> = None;
    for value in headers.get_all("anthropic-beta").iter() {
        if let Ok(value) = value.to_str() {
            beta = Some(merge_anthropic_beta(
                beta.as_deref().unwrap_or_default(),
                value,
            ));
        }
    }
    if let Some(beta) = beta {
        map.insert("anthropic-beta".into(), beta);
    }
    map
}

pub(super) fn requires_upstream_authorization(path: &str) -> bool {
    !path.starts_with("/mcp-registry/") && path != "/"
}

pub(super) fn requires_upstream_beta_query(path: &str) -> bool {
    path == "/v1/messages" || path == COUNT_TOKENS_PATH
}

pub(super) fn upstream_url(path: &str, query: &str) -> String {
    upstream_url_with_base(UPSTREAM_BASE, path, query)
}

// 只改变可由固定二进制无歧义表达的 session；其余输入仍走原来的校验与错误路径。
pub(super) fn native_pool_session(headers: &[(String, String)], body: &JsonValue) -> Option<String> {
    native_session_candidate(
        headers
            .iter()
            .filter(|(name, _)| name.eq_ignore_ascii_case("x-claude-code-session-id")),
        |(_, value)| Some(value.as_str()),
        body,
    )
}

pub(super) fn native_session_candidate<'a, H: 'a>(
    mut values: impl Iterator<Item = &'a H>,
    raw_value: impl FnOnce(&'a H) -> Option<&'a str>,
    body: &JsonValue,
) -> Option<String> {
    let header = match values.next() {
        Some(value) => Some(raw_value(value)?),
        None => None,
    };
    if values.next().is_some() {
        return None;
    }
    let session = if let Some(value) = body.pointer("/metadata/user_id") {
        let user: JsonValue = serde_json::from_str(value.as_str()?).ok()?;
        let session = user.get("session_id")?.as_str()?;
        if header.is_some_and(|header| header != session) {
            return None;
        }
        session.to_string()
    } else {
        header?.to_string()
    };
    native_session_uuid(&session).then_some(session)
}

pub(super) fn map_native_session<'a>(
    body: &'a JsonValue,
    headers: &'a [(String, String)],
    rewrite: &UpstreamSessionRewrite,
) -> Result<(Cow<'a, JsonValue>, Cow<'a, [(String, String)]>, JsonValue), AppError> {
    let Some(resolved) = rewrite.message.as_ref() else {
        return Ok((
            Cow::Borrowed(body),
            Cow::Borrowed(headers),
            serde_json::json!({}),
        ));
    };
    let Some(target) = resolved
        .upstream_session_id
        .as_deref()
        .filter(|target| *target != resolved.real_session_id)
    else {
        return Ok((
            Cow::Borrowed(body),
            Cow::Borrowed(headers),
            serde_json::json!({}),
        ));
    };
    if native_pool_session(headers, body).as_deref() != Some(resolved.real_session_id.as_str())
        || target.len() != 36
        || Uuid::parse_str(target).is_err()
    {
        return Err(AppError::BadRequest("原生会话映射上下文不一致".into()));
    }
    let mut mapped_body = Cow::Borrowed(body);
    if let Some(value) = body
        .pointer("/metadata/user_id")
        .and_then(JsonValue::as_str)
    {
        let mut user: JsonValue = serde_json::from_str(value)
            .map_err(|_| AppError::BadRequest("原生会话归属结构无效".into()))?;
        user["session_id"] = JsonValue::String(target.into());
        mapped_body.to_mut()["metadata"]["user_id"] = JsonValue::String(
            serde_json::to_string(&user)
                .map_err(|_| AppError::Internal("原生会话编码失败".into()))?,
        );
    }
    let mut context = serde_json::json!({});
    let request_classes: Vec<&str> = headers
        .iter()
        .filter(|(name, _)| name.eq_ignore_ascii_case("x-claude-code-request-class"))
        .map(|(_, value)| value.as_str())
        .collect();
    if !headers
        .iter()
        .any(|(name, _)| name.eq_ignore_ascii_case("x-claude-code-agent-id"))
        && request_classes.len() <= 1
        && request_classes
            .iter()
            .all(|class| matches!(*class, "main" | "compaction" | "auxiliary" | "side_reply"))
    {
        // 原运行时以真实 session 派生隐式主代理 ID；单改 session 会断开孩子的 parentAgentId。
        // 显式保留这份身份，原生 billing 中的子代理冲突仍由原校验拒绝。
        context["agentKind"] = JsonValue::String("main".into());
        context["agentId"] = JsonValue::String(resolved.real_session_id.clone());
    }
    let mut headers = headers.to_vec();
    if let Some((_, value)) = headers
        .iter_mut()
        .find(|(name, _)| name.eq_ignore_ascii_case("x-claude-code-session-id"))
    {
        *value = target.into();
    } else {
        headers.push(("x-claude-code-session-id".into(), target.into()));
    }
    Ok((mapped_body, Cow::Owned(headers), context))
}

/// 按当前发送器能力准备 V1 的忽略策略，由执行中的 CLI 生成缺省系统段。
/// @param body 已应用会话映射的 V1 正文。
/// @param context 当前会话映射及显式原生上下文。
/// @param client_type 请求声明的客户端类别。
/// @param supports_native_ignore 当前发送器已验证的忽略策略能力。
/// @return 完整原生正文由新内核处理时为 true，已投影兼容正文时为 false。
pub(super) fn prepare_native_system_ignore(
    body: &mut JsonValue,
    context: &mut JsonValue,
    client_type: ClientType,
    supports_native_ignore: bool,
) -> Result<bool, AppError> {
    let cli_input = native_system_prompt_is_cli(body, client_type);
    // 普通 API 始终使用两版都接受的正文，发送器换代时也无需新增信封字段。
    if supports_native_ignore && cli_input {
        return Ok(true);
    }
    if cli_input && is_tui_permission_classifier(body) {
        return Err(AppError::ServiceUnavailable(
            "忽略客户端系统提示词时，V1 权限判定需要支持该策略的运行时".into(),
        ));
    }
    let Some(body) = body.as_object_mut() else {
        return Ok(false);
    };
    let system = body.remove("system");
    if cli_input {
        if let Some(billing) = system
            .as_ref()
            .and_then(JsonValue::as_array)
            .and_then(|blocks| blocks.first())
            .and_then(|block| block["text"].as_str())
            .and_then(|text| text.trim_start().strip_prefix("x-anthropic-billing-header:"))
        {
            let mut agent_kind = "main";
            for field in billing.split(';').map(str::trim) {
                if let Some(id) = field.strip_prefix("cc_prompt_id=") {
                    context["promptId"] = JsonValue::String(id.to_owned());
                } else if field == "cc_is_subagent=true" {
                    agent_kind = "subagent";
                }
            }
            if context
                .get("agentKind")
                .is_some_and(|value| value != agent_kind)
            {
                return Err(AppError::BadRequest("原生正文与代理上下文冲突".into()));
            }
            context["agentKind"] = JsonValue::String(agent_kind.into());
        }
        // 旧普通 API 入口由 SDK 生成诊断。空关联可省略，有值的 CLI 扩展仍由内核校验。
        if body.get("diagnostics") == Some(&serde_json::json!({"previous_message_id": null})) {
            body.remove("diagnostics");
        }
    }
    if let Some(messages) = body.get_mut("messages").and_then(JsonValue::as_array_mut) {
        for row in messages {
            if row["role"] == "system" {
                // 保留既有空载体可沿用原生 API 的功能头与逐轮控制，并完整发送工具及历史。
                row["content"] = JsonValue::Array(Vec::new());
            }
        }
    }
    Ok(false)
}

pub(super) fn native_system_prompt_is_cli(body: &JsonValue, client_type: ClientType) -> bool {
    runtime_transport::has_tui_billing_marker(body)
        || (client_type == ClientType::ClaudeCode
            && runtime_transport::tui_cli_system_identity(&body["system"]).is_some())
}

/// 将普通 Messages 顶层指令放入首条合适的用户消息，交给现有 V1 原生构造。
/// @param body 已完成会话映射的发送副本。
/// @param client_type 用于保留完整客户端原生正文。
/// @return 确有原系统段的显式缓存断点被移入提醒时为真。
pub(super) fn prepare_native_system_reminder(body: &mut JsonValue, client_type: ClientType) -> bool {
    if native_system_prompt_is_cli(body, client_type) {
        return false;
    }
    let Some(object) = body.as_object_mut() else {
        return false;
    };
    let Some(system) = object.get("system") else {
        return false;
    };
    let Some(messages) = object.get("messages").and_then(JsonValue::as_array) else {
        return false;
    };
    let supports_system_cache = messages.iter().any(|row| row["role"] == "system");
    let mut reminder = match system {
        JsonValue::String(text) if !text.trim().is_empty() => {
            vec![serde_json::json!({"type":"text","text":format!("<system-reminder>\n{text}\n</system-reminder>")})]
        }
        JsonValue::String(_) => Vec::new(),
        JsonValue::Array(blocks)
            if blocks.iter().all(|block| {
                block["type"] == "text"
                    && block["text"].is_string()
                    && block.as_object().is_some_and(|fields| {
                        fields.keys().all(|key| {
                            matches!(key.as_str(), "type" | "text")
                                || (supports_system_cache && key == "cache_control")
                        })
                    })
            }) =>
        {
            let joined = blocks
                .iter()
                .filter_map(|block| block["text"].as_str())
                .collect::<Vec<_>>()
                .join("\n");
            if joined.trim().is_empty() {
                Vec::new()
            } else if blocks.iter().any(|block| block.get("cache_control").is_some()) {
                // 逐轮控制入口支持显式系统缓存断点，移动指令时保留这些断点的顺序。
                let last = blocks.len() - 1;
                blocks
                    .iter()
                    .enumerate()
                    .map(|(index, block)| {
                        let mut block = block.clone();
                        let prefix = if index == 0 { "<system-reminder>\n" } else { "" };
                        let suffix = if index == last { "\n</system-reminder>" } else { "\n" };
                        block["text"] = JsonValue::String(format!(
                            "{prefix}{}{suffix}",
                            block["text"].as_str().unwrap_or_default()
                        ));
                        block
                    })
                    .collect()
            } else {
                vec![serde_json::json!({"type":"text","text":format!("<system-reminder>\n{joined}\n</system-reminder>")})]
            }
        }
        // 畸形系统段交给既有原生校验返回原错误。
        _ => return false,
    };
    let moved_system_cache = if !reminder.is_empty()
        && let Some(messages) = object.get_mut("messages").and_then(JsonValue::as_array_mut)
        && let Some(content) = messages.iter_mut().find_map(|message| {
            if message["role"] != "user" {
                return None;
            }
            let content = message.get_mut("content")?;
            let eligible = content.is_string()
                || content.as_array().is_some_and(|blocks| {
                    blocks.iter().all(|block| block["type"] != "tool_result")
                });
            eligible.then_some(content)
        }) {
        let has_system_cache = reminder
            .iter()
            .any(|block| block.get("cache_control").is_some());
        match content {
            JsonValue::String(text) => {
                reminder.insert(0, serde_json::json!({"type":"text","text":take(text)}));
                *content = JsonValue::Array(reminder);
            }
            JsonValue::Array(blocks) => blocks.append(&mut reminder),
            _ => unreachable!("已选用户内容是文本或块数组"),
        }
        has_system_cache
    } else {
        false
    };
    object.remove("system");
    moved_system_cache
}

/// 在 V1 发送前核对账号的 Fast Mode 授权。
/// @param account 当前账号功能授权。
/// @param headers 保留多值的入站头。
/// @param body 原始逻辑正文。
/// @return 授权有效时继续构造，超范围申请返回本地 400。
pub(super) fn validate_native_account_features(
    account: &Account,
    headers: &[(String, String)],
    body: &JsonValue,
) -> Result<(), AppError> {
    if account.allow_fast_mode {
        return Ok(());
    }
    let requests_fast = |beta: &str| {
        beta.split(',')
            .any(|token| token.trim() == FAST_MODE_BETA_TOKEN)
    };
    let denied = body.get("speed").and_then(JsonValue::as_str) == Some("fast")
        || headers.iter().any(|(name, value)| {
            name.eq_ignore_ascii_case("anthropic-beta") && requests_fast(value)
        })
        || body
            .get("betas")
            .and_then(JsonValue::as_array)
            .is_some_and(|betas| {
                betas
                    .iter()
                    .filter_map(JsonValue::as_str)
                    .any(requests_fast)
            });
    if denied {
        return Err(AppError::BadRequest(
            "当前账号未授权请求中的 Fast 能力".into(),
        ));
    }
    Ok(())
}

pub(super) fn upstream_url_with_base(upstream_base: &str, path: &str, query: &str) -> String {
    let mut target_url = format!("{}{}", upstream_base, path);
    let mut query = query.to_string();
    if requires_upstream_beta_query(path) {
        let mut beta_seen = false;
        let mut parts = Vec::new();
        if !query.is_empty() {
            // 只替换 beta 片段，避免整条 query 解码重编码改变其它参数及空片段。
            for part in query.split('&') {
                let key = part.split_once('=').map_or(part, |(key, _)| key);
                if is_beta_query_key(key) {
                    if !beta_seen {
                        parts.push("beta=true");
                        beta_seen = true;
                    }
                } else {
                    parts.push(part);
                }
            }
        }
        if !beta_seen {
            parts.push("beta=true");
        }
        query = parts.join("&");
    }
    if !query.is_empty() {
        target_url = format!("{}?{}", target_url, query);
    }
    target_url
}

/// 一次百分号解码后精确比较 query 键，避免误合并相似键或递归解码。
/// @param key 原始 query 片段中第一个等号之前的键。
/// @return 仅解码后精确等于小写 beta 时返回 true，畸形编码保持不匹配。
pub(super) fn is_beta_query_key(key: &str) -> bool {
    let mut bytes = key.bytes();
    for expected in b"beta" {
        let Some(mut actual) = bytes.next() else {
            return false;
        };
        if actual == b'%' {
            let Some(high) = bytes.next().and_then(|byte| char::from(byte).to_digit(16)) else {
                return false;
            };
            let Some(low) = bytes.next().and_then(|byte| char::from(byte).to_digit(16)) else {
                return false;
            };
            actual = ((high << 4) | low) as u8;
        }
        if actual != *expected {
            return false;
        }
    }
    bytes.next().is_none()
}
