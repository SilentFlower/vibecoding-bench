//! TUI / Native 事件流驱动循环、输出缓冲与取消/拒绝判定。

use super::*;

pub(super) struct EventReader {
    pub(super) stream: Pin<Box<dyn Stream<Item = Result<Bytes, reqwest::Error>> + Send>>,
    pub(super) pending: Vec<u8>,
    pub(super) deadline: Instant,
}

impl EventReader {
    pub(super) async fn next(&mut self) -> Result<Option<Value>, AppError> {
        loop {
            if let Some(index) = self.pending.iter().position(|byte| *byte == b'\n') {
                let line: Vec<_> = self.pending.drain(..=index).collect();
                return serde_json::from_slice(&line)
                    .map(Some)
                    .map_err(|_| AppError::BadGateway("AGY事件格式错误".into()));
            }
            match timeout_at(self.deadline, self.stream.next())
                .await
                .map_err(|_| AppError::BadGateway("AGY原截止到期".into()))?
            {
                Some(Ok(bytes)) if self.pending.len() + bytes.len() <= FRAME_LIMIT => {
                    self.pending.extend_from_slice(&bytes)
                }
                None if self.pending.is_empty() => return Ok(None),
                _ => return Err(AppError::BadGateway("AGY事件流异常".into())),
            }
        }
    }
}

/// 核对原生监督器提供的主动停放和客户端工具批次。
/// @param event 原生完成事件。@param calls 已确认的工具。@param native_agent 是否为原生子代理。
/// @return 是否可以在等待回填前主动停放。
pub(super) fn tui_tool_parking_offered(event: &Value, calls: &[Value], native_agent: bool) -> bool {
    event["native_tui_tool_parkable"] == true
        && (calls
            .iter()
            .any(|call| matches!(call["name"].as_str(), Some("Agent" | "WebFetch")))
            || native_agent && calls.len() == 1 && calls[0]["name"] == "SubagentHandback")
}

/// 将私有工具等待回执换算为本机截止。@param event 原生完成事件。@param request_deadline 旧发送器使用的生成截止。@return 工具等待截止。
pub(super) fn tool_wait_deadline(event: &Value, request_deadline: Instant) -> Result<Instant, AppError> {
    let Some(expires) = event.get("tool_wait_expires_at_ms") else {
        return Ok(request_deadline);
    };
    let now = Instant::now();
    let unix_ms = runtime_transport::now_ms();
    let remaining = expires
        .as_u64()
        .and_then(|value| value.checked_sub(unix_ms))
        .filter(|value| *value > 0)
        .ok_or_else(|| AppError::BadGateway("AGY工具等待回执无效或已到期".into()))?;
    // 远程发送器的时钟偏差不能扩大本地保留窗口。
    Ok(now + Duration::from_millis(remaining).min(AGY_TOOL_WAIT_LIMIT))
}

/// 首笔调用保持原通道背压，重试连接独立读取同一份有界缓存。
pub(super) struct GeminiOutput {
    pub(super) primary: Option<mpsc::Sender<Result<Value, AppError>>>,
    pub(super) replay: Option<Arc<ToolReplay>>,
    pub(super) protocol: ResponseProtocol,
    pub(super) first_output_deadline: Option<Instant>,
    pub(super) delivered_first_output_timeout: Duration,
    pub(super) first_output_ready: bool,
    pub(super) terminal_observed: bool,
}

impl GeminiOutput {
    pub(super) fn first_output_expired(&self) -> bool {
        self.first_output_deadline
            .is_some_and(|deadline| Instant::now() >= deadline)
    }

    pub(super) fn set_first_output_deadline(&mut self, deadline: Option<Instant>) {
        self.first_output_deadline = deadline;
        if let Some(replay) = &self.replay {
            replay.set_first_output_deadline(deadline);
        }
    }

    /// 工具结果确认送达后，将首真实输出截止重置为不超过总生成截止的有界窗口，
    /// 避免 30 分钟长流预算下上游静默挂死；收到真实内容或 `tool_start` 后由 `send` 清空该截止。
    /// @param delivered_at 核验送达的单调时刻。
    /// @param deadline 本轮原生生成总截止。
    /// @return 无。
    pub(super) fn reset_first_output_deadline_after_delivery(
        &mut self,
        delivered_at: Instant,
        deadline: Instant,
    ) {
        if !self.first_output_ready {
            self.set_first_output_deadline(Some(
                deadline.min(delivered_at + self.delivered_first_output_timeout),
            ));
        }
    }

    pub(super) async fn wait_first_output_timeout(&self) {
        if let Some(deadline) = self.first_output_deadline {
            sleep_until(deadline).await;
        } else {
            std::future::pending::<()>().await;
        }
    }

    /// 仅在工具批次完成时判断是否还需热等。@param self 输出通道。@return 首读已断且无人重读时为真。
    pub(super) fn detached_without_readers(&self) -> bool {
        self.primary.as_ref().is_some_and(mpsc::Sender::is_closed)
            && !self
                .replay
                .as_ref()
                .is_some_and(|replay| replay.has_readers())
    }

    pub(super) async fn closed(&self) {
        if self.replay.is_some() {
            // 已受理的续轮按原生截止继续，断开的首个客户端可以用同一回执重连。
            std::future::pending::<()>().await;
        }
        match &self.primary {
            Some(primary) => primary.closed().await,
            None => std::future::pending().await,
        }
    }

    /// 仅用于 `text_history` 写前阶段：等待主连接与全部并发重读订阅者均断开。
    /// @return 所有读者均已断开；无主连接时保持挂起。
    pub(super) async fn wait_pre_write_detached(&self) {
        let Some(primary) = &self.primary else {
            return std::future::pending::<()>().await;
        };
        primary.closed().await;
        if let Some(replay) = &self.replay {
            replay.wait_no_readers().await;
        }
    }

    /// 判断本轮输出是否已交付至少一条可公开首帧或原生终态帧（`finishReason`/`blockReason`）。
    /// @return 为真表示主连接与重放流均可正常收口，不会在 `gemini_response` 触发提前结束 502。
    pub(super) fn has_deliverable_or_terminal(&self) -> bool {
        self.first_output_ready || self.terminal_observed
    }

    pub(super) async fn send(&mut self, frame: Value, deadline: Instant) -> Result<bool, AppError> {
        let Some(primary) = &self.primary else {
            return Ok(false);
        };
        if self.first_output_expired() {
            return Err(agy_first_output_timeout());
        }
        let first_ready = !self.first_output_ready && response_ready(&frame, self.protocol);
        // 有效帧进入可重读的响应后，原续轮失败也不能从头再发。
        self.first_output_ready |= first_ready;
        self.terminal_observed |= response_terminal(&frame);
        let deadline = deadline.min(self.first_output_deadline.unwrap_or(deadline));
        if let Some(replay) = &self.replay {
            replay.push(&frame);
        }
        let sent = timeout_at(deadline, primary.send(Ok(frame)))
            .await
            .map_err(|_| AppError::BadGateway("客户端背压超时".into()))?;
        if sent.is_ok() || self.replay.is_some() {
            if first_ready {
                // 服务端控制帧和仅用量帧继续等正文，已发送的有效帧切回本轮原截止。
                self.set_first_output_deadline(None);
            }
            return Ok(first_ready && sent.is_ok());
        }
        Err(AppError::BadGateway("客户端已取消".into()))
    }

    pub(super) async fn send_observed(
        &mut self,
        frame: Value,
        deadline: Instant,
        observer: Option<&mut AgyAttemptTrace>,
    ) -> Result<(), AppError> {
        if self.send(frame, deadline).await?
            && let Some(observer) = observer
        {
            observer.agy_tui_progress("public_output");
        }
        Ok(())
    }

    pub(super) fn finish(&mut self, terminal: Result<(), AppError>) {
        self.first_output_deadline = None;
        self.primary.take();
        if let Some(replay) = self.replay.take() {
            replay.finish(terminal);
        }
    }

    pub(super) async fn complete(&mut self, claim: Option<&mut ContinuationClaim>) {
        let Some(claim) = claim else {
            return self.finish(Ok(()));
        };
        // 独立历史的下一问可能只更新 Hook。先完成回执结算，再通知首读和重读者，
        // 否则用户已收到成功终态，下一问却仍会读到旧的 sending 并被当作重复回填。
        if claim.history_only && claim.receipt.delivery_extensions().is_some() {
            claim.finish_success().await;
            self.finish(Ok(()));
        } else {
            self.finish(Ok(()));
            claim.finish_success().await;
        }
    }

    pub(super) async fn fail(&mut self, error: AppError) {
        self.first_output_deadline = None;
        if let Some(replay) = self.replay.take() {
            replay.finish(Err(error.clone()));
        }
        if let Some(primary) = self.primary.take() {
            let _ = primary.send(Err(error)).await;
        }
    }
}

impl Drop for GeminiOutput {
    fn drop(&mut self) {
        self.finish(Err(AppError::AgyToolReplayUnavailable));
    }
}

pub(super) fn job_close_matches(
    event: &Value,
    attempt_id: &str,
    account_id: i64,
    location: Option<&ExecutionLocation>,
) -> bool {
    event["type"] == "job_finalized"
        && event["request_id"] == attempt_id
        && event["account_id"].as_i64() == Some(account_id)
        && event_environment_matches(event, location)
}

pub(super) fn tui_recovery_exit(event: &Value, generation: i64, previous: Option<(&str, &str)>) -> bool {
    matches!(event["status"].as_str(), Some("cancelled" | "error"))
        && event["tool_history_ready"] == true
        && event["credential_generation"].as_i64() == Some(generation)
        && tui_adapter_revision(event)
            .is_some_and(|revision| previous.is_none_or(|(_, expected)| revision == expected))
}

/// 核对 V2 作业在排空取消时收到的已认证 `cancelled` 终态回执（不要求 `tool_history_ready`）。
/// @param event 已通过 `job_close_matches` 的 `job_finalized` 事件。
/// @param generation 当前请求冻结的凭据代次；若回执携带该字段则须一致。
/// @param previous 热工具续轮的原尝试与内核修订；存在时须与修订一致。
/// @return 经核验为同一 V2 内核主动取消收口时为真。
pub(super) fn tui_cancelled_exit(event: &Value, generation: i64, previous: Option<(&str, &str)>) -> bool {
    event["status"].as_str() == Some("cancelled")
        && event
            .get("credential_generation")
            .filter(|value| !value.is_null())
            .is_none_or(|value| value.as_i64() == Some(generation))
        && tui_adapter_revision(event)
            .is_some_and(|revision| previous.is_none_or(|(_, expected)| revision == expected))
}

pub(super) fn event_environment_matches(event: &Value, location: Option<&ExecutionLocation>) -> bool {
    location.is_some_and(|location| {
        event["environment_id"] == location.environment_id
            && event["environment_generation"].as_u64() == Some(location.generation)
    })
}

pub(super) fn tool_scope(tui: bool, session: Option<&str>) -> String {
    let scope = session_scope(session);
    if tui { format!("tui:{scope}") } else { scope }
}

pub(super) const TUI_PARKED_SCOPE: &str = "tui:parked:";

pub(super) fn receipt_scope(recorded: &str, session: Option<&str>) -> String {
    if recorded.starts_with(TUI_PARKED_SCOPE) {
        format!("{TUI_PARKED_SCOPE}{}", session_scope(session))
    } else {
        tool_scope(recorded.starts_with("tui:"), session)
    }
}

pub(super) fn tui_adapter_revision(event: &Value) -> Option<&str> {
    if event["backend"] != "agy_tui"
        || event["protocol_version"] != 2
        || !event["source_sha256"]
            .as_str()
            .is_some_and(is_recognized_tui_source)
    {
        return None;
    }
    event["adapter_revision"].as_str().filter(|revision| {
        revision.len() == 64
            && revision
                .bytes()
                .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
    })
}

pub(super) fn tui_tool_owner(event: &Value, location: Option<&ExecutionLocation>, generation: i64) -> Option<(String, Uuid, Uuid)> {
    if !event_environment_matches(event, location) || event["credential_generation"].as_i64() != Some(generation) {
        return None;
    }
    let native = &event["event"];
    Some((tui_adapter_revision(event)?.into(), native["native_cascade_id"].as_str()?.parse().ok()?,
          native["worker_id"].as_str()?.parse().ok()?))
}

/// 核对原工具交付后跟随轮的私有通知。
/// @param event 已核对当前请求与账号的私有事件。@param previous 原工具尝试与内核修订。
/// @param location 执行环境。@param generation 已冻结的凭据代次。@return 同一工具轮交付后为真。
pub(super) fn tui_tool_delivery_matches(
    event: &Value,
    previous: (&str, &str),
    location: Option<&ExecutionLocation>,
    generation: i64,
) -> bool {
    let native = &event["event"];
    event["type"] == "native_event"
        && native["type"] == "tool_results_delivered"
        && native["previous_request_id"] == previous.0
        && tui_adapter_revision(event) == Some(previous.1)
        && event["credential_generation"].as_i64() == Some(generation)
        && event_environment_matches(event, location)
}

pub(super) fn decode_native_frame(native: &Value) -> Result<(Value, usize), AppError> {
    let raw = STANDARD
        .decode(
            native["data"]["data_base64"]
                .as_str()
                .ok_or_else(|| AppError::BadGateway("AGY 帧缺失".into()))?,
        )
        .map_err(|_| AppError::BadGateway("AGY 帧编码错误".into()))?;
    let frame =
        serde_json::from_slice(&raw).map_err(|_| AppError::BadGateway("AGY 帧格式错误".into()))?;
    Ok((frame, raw.len()))
}

pub(super) fn rejected_before_registration(event: &Value, location: Option<&ExecutionLocation>) -> bool {
    event["type"] == "rejected"
        && event_environment_matches(event, location)
        && (matches!(
            event["code"].as_str(),
            Some(
                "stale_credential_generation"
                    | "invalid_request_deadline"
                    | "invalid_submission"
                    | "submission_binding_mismatch"
                    | "invalid_caller_identity"
                    | "invalid_request_id"
                    | "credential_binding_mismatch"
                    | "invalid_access_snapshot"
                    | "invalid_model_or_body"
            )
        ) || (tui_adapter_revision(event).is_some()
            && event["code"] == "tool_continuation_identity"))
}

/// 识别发送前可改走独立历史的热状态失配。@param code 监督器短码。@return 是否属于热状态失配。
pub(in crate::service) fn tui_history_conflict(code: &str) -> bool {
    matches!(
        code,
        "agy_tui_history_mismatch"
            | "agy_tui_history_unverified"
            | "agy_tui_history_cancelled"
            | "agy_tui_visible_history_required"
            | "agy_tui_session_missing"
            | "agy_tui_session_model_changed"
            | "agy_tui_system_prompt_session_changed"
            | "agy_tui_system_reminder_history_mismatch"
            | "agy_tui_tool_system_prompt_changed"
            | "gemini_pending_history_mismatch"
            | "gemini_pending_turn_mismatch"
            | "gemini_pending_call_mismatch"
            | "gemini_pending_results_mismatch"
    )
}

pub(super) fn tui_preflight_rejection(code: &str) -> bool {
    tui_history_conflict(code)
        || matches!(
            code,
            "agy_tui_session_busy"
                | "agy_tui_session_uncertain"
                | "agy_tui_turn_cancelled"
                | "agy_tui_session_invalid"
                | "agy_tui_input_unsupported"
                | "agy_tui_history_reader_required"
                | "agy_tui_external_history_unsupported"
                | "agy_tui_system_prompt_unsupported"
                | "agy_tui_operation_unsupported"
        )
        || code.starts_with("agy_tui_caller_tools_unsupported:")
}

pub(super) fn tui_rejected_before_send(
    event: &Value,
    registered: bool,
    progressed: bool,
    generation: i64,
) -> bool {
    let code = event["code"].as_str().unwrap_or_default();
    if progressed || code == "request_already_registered" {
        return false;
    }
    !registered && tui_preflight_rejection(code)
        || event["before_send"] == true
            && event["credential_generation"].as_i64() == Some(generation)
}

/// 驱动原生事件流，交付工具批次后沿原作业核对停放证明。
/// @param upstream 原生响应。@param service 工具归属与历史预算。@param output 首读与重读通道。
/// @return 本次作业的处理结果。
#[allow(clippy::too_many_arguments)]
pub(super) async fn drive(
    upstream: reqwest::Response,
    service: Arc<GeminiService>,
    request_id: &str,
    initial_attempt_id: String,
    attempt_started_at: DateTime<Utc>,
    trace: Option<TraceContext>,
    mut observation: Option<AgyAttemptTrace>,
    streaming: bool,
    capture_requested: bool,
    full_egress: bool,
    ingress: Option<Value>,
    token_id: i64,
    account: Account,
    model: RoutedModel,
    body: Value,
    system_context: Vec<messages::TurnSystemContext>,
    mut client_contents: Option<Value>,
    deadline: Instant,
    admission: Arc<Admission>,
    transport: Arc<PreparedTransport>,
    account_service: Arc<AccountService>,
    mut snapshot: AgyAccessSnapshot,
    credential_relay: Option<AgyAccessSnapshot>,
    native_model: AgyModelId,
    mut system_prompt_policy: AgySystemPromptPolicy,
    gif_frames: bool,
    disable_safety_filtering: bool,
    scheduling: SchedulingRequest,
    derived_session_id: Option<String>,
    protocol: ResponseProtocol,
    explicit_session: Option<String>,
    shadow_session: Option<String>,
    client_cwd: Option<String>,
    base_session_scope: Option<String>,
    user_followup: bool,
    native_agent: bool,
    mut previous_tui_tool: Option<(&str, &str)>,
    mut cutover: Option<InferenceCutover>,
    mut claim: Option<&mut ContinuationClaim>,
    output: &mut GeminiOutput,
    mut stops: stops::VisibleStops,
) -> Result<(), AppError> {
    let mut reader = EventReader {
        stream: Box::pin(upstream.bytes_stream()),
        pending: Vec::new(),
        deadline,
    };
    let mut calls = Vec::new();
    let mut call_signatures = Vec::new();
    let mut pending_tool_frames = Vec::new();
    let mut pending_tool_bytes = 0;
    let mut completed = false;
    let mut stopping_tool = false;
    let mut tui_completed_revision = None;
    let mut tui_call_owner: Option<(String, Uuid, Uuid)> = None;
    let mut early_tool = None;
    let mut attempt_id = initial_attempt_id;
    let mut usage_recorder = AgyUsageRecorder::new(
        service.usage_store.clone(),
        &attempt_id,
        account.id,
        &model.resolved,
        attempt_started_at,
    );
    let mut attempted_recovery = false;
    let mut forwarded = 0;
    let mut policy_acknowledged = system_prompt_policy.is_disabled();
    let mut ingress_sent = false;
    let mut cutting_over = false;
    let mut parking_for_update = false;
    let mut history_closure: Option<HistoryClosure> = None;
    let mut confirmed_history = None;
    let mut published_batch = None;
    let mut finalized = false;
    let mut stream_ended = false;
    let mut tui_terminal_reported = false;
    let mut input_rejected = false;
    let mut unsent_rejection = false;
    let mut retire_unsent_source = false;
    let mut pre_write_downstream_closed = false;
    let mut registered = false;
    let mut submission_progress = false;
    let mut tui_results_delivered = false;
    let mut tui_tool_history_ready = false;
    let mut tui_cancelled_finalized = false;
    let mut tui_native_tool_mismatch = false;
    let mut next_tui_ping = None;
    let mut native_generation_expired = false;
    let first_output_limit = output.first_output_deadline;
    let location = transport.execution_location();
    let guarded_followup = claim
        .as_ref()
        .is_some_and(|claim| claim.tui_tool_followup());
    let merge_users = transport.is_agy_tui() && matches!(protocol, ResponseProtocol::Messages);
    let verified_followup = claim
        .as_ref()
        .is_some_and(|claim| claim.tui_tool_history_verified());
    let mut history_fork = claim
        .as_ref()
        .is_some_and(|claim| claim.independent_history);
    let text_history = claim.as_ref().is_some_and(|claim| claim.is_text_history());
    let gemini_text_history = matches!(protocol, ResponseProtocol::Gemini)
        && explicit_session.is_some()
        && body["contents"]
            .as_array()
            .is_some_and(|contents| contents.len() > 1)
        && !has_trailing_tool_result(&body);
    let paired_tools = paired_tool_history(&body);
    let paired_history = explicit_session.is_some() && paired_tools;
    let mut complete_history = paired_history
        && claim
            .as_ref()
            .is_some_and(|claim| (claim.history_only || claim.used_history) && !text_history);
    let closed_tool_source = complete_history
        && claim.as_ref().is_some_and(|claim| {
            claim.receipt.closed_tui_tool_source()
                && !claim.receipt.scope.starts_with(TUI_PARKED_SCOPE)
        });
    let resend_generation = async |current_attempt: &mut String,
                                   current_finalized: &mut bool,
                                   current_stream_ended: &mut bool,
                                   credentials: &AgyAccessSnapshot,
                                   policy: &AgySystemPromptPolicy,
                                   attempt: &mut Option<AgyAttemptTrace>,
                                   usage_recorder: &mut AgyUsageRecorder,
                                   previous: Option<(&str, &str)>,
                                   mut retry_receipt: Option<(&ContinuationClaim, &mut bool)>,
                                   output: &GeminiOutput,
                                   original_contents: Option<&Value>,
                                   independent: bool,
                                   fork_detail: Option<HistoryForkDiagnostic>,
                                   rejection: &'static str|
           -> Result<EventReader, AppError> {
        let mut wire_body = body.clone();
        if independent && let Some(contents) = original_contents {
            wire_body["contents"] = contents.clone();
        }
        let mut policy = policy.clone();
        let wire_body = agy_model_body(wire_body, &mut policy, &system_context, merge_users)?;
        let until = output.first_output_deadline.unwrap_or(deadline);
        let id = Uuid::new_v4().to_string();
        let retry = tokio::select! {
            biased;
            _ = output.wait_first_output_timeout() => return Err(agy_first_output_timeout()),
            _ = output.closed() => return Err(AppError::BadGateway("客户端已取消".into())),
            reply = async {
                // 执行期重试沿用同一账号的 FIFO 节拍与本次重试截止时间，不受首轮准入窗口限制也不重抢会话绑定。
                let permit = scheduling.admit_retry(&account, until).await?;
                ensure_generation_time(until)?;
                *attempt = AgyAttemptTrace::begin(
                    trace.as_ref(), &account, &model.requested, &native_model, location.clone(),
                    credentials.credential_generation, &policy, &id, &wire_body, streaming,
                );
                if let Some(observer) = attempt.as_mut() {
                    observer.track_scheduling(scheduling.clone());
                    if independent {
                        observer.continuation_path(
                            transport.tool_continuation_mode(),
                            true,
                            Some("tui_history_fork"),
                        );
                        if let Some(detail) = fork_detail.clone() {
                            observer.history_fork_detail(detail);
                        }
                    }
                }
                // 每个实际重发有独立尝试编号，替换记录器时收口上一笔已观察的用量。
                *usage_recorder = AgyUsageRecorder::new(
                    service.usage_store.clone(), &id, account.id, &model.resolved, Utc::now(),
                );
                if let Some((claim, unsent)) = retry_receipt.as_mut() {
                    claim.replay.mark_sending(&id);
                    **unsent = false;
                }
                // 等待失败时仍保留旧尝试的身份，避免向未提交的尝试发送取消。
                *current_attempt = id;
                *current_finalized = false;
                *current_stream_ended = false;
                permit.submitted();
                transport.send_agy(
                    current_attempt, token_id, credentials.clone(), &model.resolved, native_model.clone(),
                    wire_body, policy, deadline, capture_requested, full_egress, gif_frames,
                    disable_safety_filtering, AgyOperation::Generate,
                    agy_tui_client_session(explicit_session.as_deref(), shadow_session.as_deref()),
                    previous.map(|(attempt, revision)| (attempt, Some(revision))),
                    streaming, matches!(protocol, ResponseProtocol::Messages),
                    guarded_followup && !independent, verified_followup && !independent,
                    independent, None, client_cwd.as_deref(),
                ).await
            } => reply?,
        };
        if let Some(observer) = attempt.as_mut() {
            observer.headers(retry.status().as_u16());
        }
        if !retry.status().is_success() {
            if let Some(observer) = attempt.as_mut() {
                observer.finish("upstream_error", Some("sender_rejection"));
            }
            if (independent
                || retry_receipt
                    .as_ref()
                    .is_some_and(|(claim, _)| claim.used_history))
                && runtime_transport::agy_rejected_before_send(&retry, independent)
            {
                if let Some((_, unsent)) = retry_receipt {
                    *unsent = true;
                }
                return Err(AppError::TuiSenderUnavailable(rejection.into()));
            }
            return Err(AppError::ServiceUnavailable(rejection.into()));
        }
        Ok(EventReader {
            stream: Box::pin(retry.bytes_stream()),
            pending: Vec::new(),
            deadline,
        })
    };
    let mut result = async {
    loop {
        let event = tokio::select! {
            biased;
            _ = async {
                match cutover.as_mut() {
                    Some(signal) => signal.cancelled().await,
                    None => std::future::pending().await,
                }
            }, if !cutting_over => {
                if let Some(observer) = observation.as_mut() {
                    observer.finish("cancelled", Some("system_update"));
                }
                output.finish(Err(AppError::AgyToolReplayUnavailable));
                // 先断开客户端。保留原私有流核对 job_finalized，给宿主最后的状态核对留出时间。
                reader.deadline = Instant::now() + AGY_JOB_CLOSE_LIMIT;
                cutting_over = true;
                // 仅接管已经向客户端交付、具备原生停放能力的工具批次。普通生成和回填在途仍走取消。
                parking_for_update = completed && published_batch.is_some()
                    && history_closure.as_ref().is_some_and(|closure| {
                        matches!(closure.identity, HistoryCloseIdentity::Tui { .. })
                    });
                let (transport, id, until) = (transport.clone(), attempt_id.clone(), reader.deadline);
                tokio::spawn(async move {
                    if parking_for_update
                        && transport.finish_agy_tools(&id, token_id, json!({"tuiPark":true}), until, false).await.is_ok()
                    {
                        return;
                    }
                    let _ = transport.cancel_agy(&id, token_id, until, false).await;
                });
                continue;
            }
            _ = output.wait_first_output_timeout() => {
                return Err(agy_first_output_timeout());
            }
            _ = output.closed() => {
                return Err(AppError::BadGateway("客户端已取消".into()));
            }
            _ = async {
                if let Some(at) = next_tui_ping {
                    sleep_until(at).await;
                } else {
                    std::future::pending::<()>().await;
                }
            }, if !output.first_output_ready => {
                output.send(json!({(messages::PROGRESS_PING):true}), deadline).await?;
                next_tui_ping = Some(Instant::now() + AGY_TUI_PROGRESS_INTERVAL);
                continue;
            }
            event = reader.next() => match event {
                Ok(Some(event)) => Some(event),
                Ok(None) => {
                    stream_ended = true;
                    None
                }
                Err(error) => {
                    if !matches!(&error, AppError::BadGateway(message) if message == "AGY原截止到期") {
                        stream_ended = true;
                    }
                    return Err(error);
                }
            },
            _ = output.wait_pre_write_detached(),
                if text_history
                    && transport.is_agy_tui()
                    && !submission_progress
                    && previous_tui_tool.is_none()
                    && !cutting_over
                    && output.replay.is_some() =>
            {
                // 排在 reader.next() 之后：已到达流缓冲区的 prompt_write 必先被消费，
                // 仅当尚无写进展且主连接与重读者全断时，才持 frames 锁抢占收口权。
                if output
                    .replay
                    .as_ref()
                    .is_some_and(|replay| !replay.try_mark_closing_if_no_readers())
                {
                    continue;
                }
                pre_write_downstream_closed = true;
                return Err(AppError::BadGateway("客户端已取消".into()));
            }
        };
        let Some(event) = event else {
            break;
        };
        if event["request_id"] != attempt_id || event["account_id"].as_i64() != Some(account.id) {
            return Err(AppError::BadGateway("AGY事件归属错误".into()));
        }
        let tui_diagnostic_received = if event_environment_matches(&event, location.as_ref())
            && let Some(observer) = observation.as_mut()
        {
            observer.source(&event);
            observer.tui_diagnostic(&event)
        } else {
            false
        };
        maybe_disable_agy_account(
            &account_service,
            &event,
            &attempt_id,
            account.id,
            location.as_ref(),
            snapshot.credential_generation,
        )
        .await;
        if event["type"] == "job_finalized" {
            if !job_close_matches(&event, &attempt_id, account.id, location.as_ref()) {
                return Err(AppError::BadGateway("AGY作业收口归属不符".into()));
            }
            finalized = true;
            tui_tool_history_ready = tui_recovery_exit(&event, snapshot.credential_generation, previous_tui_tool);
            tui_cancelled_finalized = tui_cancelled_exit(
                &event,
                snapshot.credential_generation,
                previous_tui_tool.filter(|_| !history_fork),
            );
            let status = event["status"].as_str().unwrap_or("error");
            if (stopping_tool || completed && stops.matched() && tui_completed_revision.is_none()) && !cutting_over {
                if status != "completed" && !(stopping_tool && status == "cancelled") {
                    return Err(AppError::BadGateway("AGY 停止词命中后的工具作业收口失败".into()));
                }
                if let Some(frame) = stops.finish(matches!(protocol, ResponseProtocol::Messages)) {
                    output.send_observed(frame, deadline, observation.as_mut()).await?;
                }
                if let Some(observer) = observation.as_mut() {
                    observer.completed(false, &[]);
                    observer.finalized(status);
                }
                usage_recorder.finish(status == "completed");
                output.complete(claim.as_deref_mut()).await;
                return Ok(());
            }
            if let Some(revision) = tui_completed_revision.as_deref().filter(|_| !cutting_over) {
                // TUI 本轮完成只确认正文。公开成功收口须等原作业的认证回执。
                if status != "completed" || tui_adapter_revision(&event) != Some(revision) {
                    if let Some(observer) = observation.as_mut() {
                        observer.control_failed(None, status == "cancelled");
                        observer.finalized(status);
                    }
                    return Err(AppError::BadGateway("AGY TUI 作业收口失败".into()));
                }
                if let Some(frame) = stops.finish(matches!(protocol, ResponseProtocol::Messages)) {
                    output.send_observed(frame, deadline, observation.as_mut()).await?;
                }
                if output.primary.is_some() && !output.has_deliverable_or_terminal() {
                    // 上游虽返回 completed，但全流未交付任何可公开内容或原生终态（如纯空白/仅用量帧）；
                    // 拒绝调用 output.complete 写入 ToolReplay 与 success 回执，避免后续重试陷入 502 重放风暴。
                    completed = false;
                    if let Some(observer) = observation.as_mut() {
                        observer.control_failed(None, false);
                        observer.finalized(status);
                    }
                    return Err(AppError::BadGateway("AGY响应提前结束".into()));
                }
                if let Some(observer) = observation.as_mut() {
                    observer.completed(false, &calls);
                }
                usage_recorder.finish(true);
                output.complete(claim.as_deref_mut()).await;
            }
            if let Some(observer) = observation.as_mut() {
                // 普通正文及已交付的工具轮各自持有原轮版本。诊断只采用同版成功收口。
                let turn_revision = tui_completed_revision.as_deref()
                    .or_else(|| tui_call_owner.as_ref().map(|(revision, _, _)| revision.as_str()));
                let matched = turn_revision.filter(|&revision| !cutting_over && completed
                    && status == "completed" && tui_adapter_revision(&event) == Some(revision));
                observer.finalized_with_tui_receipt(status, matched);
            }
            if !completed && !cutting_over {
                return Err(AppError::BadGateway("AGY缺少原生终态".into()));
            }
            if !cutting_over || parking_for_update {
                confirmed_history = history_closure
                    .take()
                    .filter(|closure| closure.confirmed(&event, &attempt_id));
            }
            if !cutting_over {
                usage_recorder.finish(status == "completed");
            }
            return Ok(());
        }
        if cutting_over || stopping_tool {
            if event["type"] == "native_event" {
                let native = &event["event"];
                if native["type"] == "tool_turn_finalized"
                    && let Some(observer) = observation.as_mut()
                {
                    observer.tool_finalized(native["status"].as_str().unwrap_or("error"));
                } else if cutting_over
                    && !tui_results_delivered
                    && let Some(previous) = previous_tui_tool.filter(|_| !history_fork)
                    && tui_tool_delivery_matches(
                        &event,
                        previous,
                        location.as_ref(),
                        snapshot.credential_generation,
                    )
                    && claim
                        .as_ref()
                        .is_some_and(|claim| claim.replay.mark_tool_results_delivered(&attempt_id))
                {
                    // 排空取消在途时工具结果可能已在远端实际交付，须同步更新送达标记，
                    // 既防止误判为送达前取消而削弱无 tool_history_ready 时的 failed 保护，
                    // 也保证远端附带 tool_history_ready 时能正常命中 history_ready。
                    tui_results_delivered = true;
                    if let Some(observer) = observation.as_mut() {
                        observer.agy_tui_progress("tool_results_delivered");
                    }
                }
            }
            continue;
        }
        if event["type"] == "rejected" {
            let code = event["code"].as_str().unwrap_or_default();
            let trusted_tui = tui_adapter_revision(&event).is_some()
                && event_environment_matches(&event, location.as_ref());
            // 冷导入可以在已发布进度后失败。只有受信的当前代次证明可归还这次发送权。
            unsent_rejection = !registered && !submission_progress
                && rejected_before_registration(&event, location.as_ref())
                || trusted_tui && tui_rejected_before_send(
                    &event, registered, submission_progress, snapshot.credential_generation,
                );
            // 预检拒绝可能早于入站快照。仅记录分片形态和恢复条件，避免排障时读取消息正文。
            let tail_image = client_contents.as_ref().unwrap_or(&body["contents"])
                .as_array()
                .and_then(|rows| rows.last())
                .and_then(|row| row["parts"].as_array())
                .is_some_and(|parts| parts.iter().any(is_user_image_part));
            tracing::warn!(
                account_id = account.id,
                request_id,
                attempt_id = %attempt_id,
                code,
                unsent_rejection,
                history_fork,
                trusted_tui,
                user_followup,
                text_history,
                paired_tools,
                tail_image,
                "AGY原生拒绝事件"
            );
            if unsent_rejection && trusted_tui && event["before_send"] == true
                && let Some(observer) = observation.as_mut()
            {
                observer.source(&event);
                observer.tui_diagnostic(&event);
            }
            if capture_requested
                && (!registered || unsent_rejection)
                && trusted_tui
                && let Some(status @ ("queued" | "disabled" | "failed")) = event["capture_status"].as_str()
                && let Some(observer) = observation.as_mut()
            {
                observer.capture_status(status);
            }
            if unsent_rejection && trusted_tui && !attempted_recovery
                && let Some(claim) = claim.as_ref()
            {
                let corrected = if (claim.used_history || history_fork) && code == "stale_credential_generation" {
                    timeout_at(
                        first_output_limit.unwrap_or(deadline),
                        account_service.resolve_agy_access_with_admission(account.id, false, Some(&admission.credentials)),
                    ).await.ok().and_then(Result::ok).filter(|fresh| {
                        fresh.account_id == account.id && fresh.credential_generation > snapshot.credential_generation
                    })
                } else if code == "tool_continuation_identity" && previous_tui_tool.is_some_and(|(_, revision)| {
                    tui_adapter_revision(&event) == Some(revision)
                }) {
                    claim.original_tui_snapshot().filter(|original| {
                        original.account_id == account.id
                            && original.credential_generation != snapshot.credential_generation
                            && original.validate(runtime_transport::now_ms()).is_ok()
                    })
                } else {
                    None
                };
                if let Some(corrected) = corrected {
                    if let Some(observer) = observation.as_mut() {
                        observer.agy_tool_credential_retry(&agy_input_rejection(code));
                    }
                    attempted_recovery = true;
                    // 第一笔已确认未登记。修正后的尝试沿同一工具回执取得唯一发送权。
                    reader = resend_generation(
                        &mut attempt_id, &mut finalized, &mut stream_ended, &corrected, &system_prompt_policy, &mut observation,
                        &mut usage_recorder, previous_tui_tool.filter(|_| !history_fork), Some((claim, &mut unsent_rejection)), output,
                        client_contents.as_ref(),
                        history_fork,
                        claim.history_fork_detail.clone(),
                        "AGY凭据修正提交失败",
                    ).await?;
                    if let Some(observer) = observation.as_mut() {
                        observer.agy_tui_recovery(1);
                    }
                    snapshot = corrected;
                    registered = false;
                    submission_progress = false;
                    policy_acknowledged = system_prompt_policy.is_disabled();
                    ingress_sent = false;
                    continue;
                }
            }
            if event["code"] == "stale_credential_generation" {
                let error = AppError::ServiceUnavailable(
                    "AGY凭据代次已更新，请重新请求".into(),
                );
                observe_agy_rejection(observation.as_mut(), &error);
                return Err(error);
            }
            if event["backend"] == "agy_tui"
                && event["source_sha256"]
                    .as_str()
                    .is_some_and(is_recognized_tui_source)
            {
                if code == "agy_tui_system_prompt_session_changed"
                    && unsent_rejection
                    && !attempted_recovery
                    && claim.is_none()
                    && explicit_session.is_some()
                    && matches!(protocol, ResponseProtocol::Gemini)
                    && tui_adapter_revision(&event).is_some()
                    && event_environment_matches(&event, location.as_ref())
                    && system_prompt_policy.user_reminder_index.take().is_some()
                {
                    // 旧 V2 在登记前拒绝更换 Agent 正文。由原生端核对原独立系统段摘要后才能接续。
                    if let Some(observer) = observation.as_mut() {
                        observer.finish("local_rejected", Some("agy_tui_session"));
                    }
                    reader = resend_generation(
                        &mut attempt_id, &mut finalized, &mut stream_ended, &snapshot, &system_prompt_policy, &mut observation,
                        &mut usage_recorder, None, None, output, client_contents.as_ref(), history_fork,
                        claim.as_ref().and_then(|c| c.history_fork_detail.clone()),
                        "AGY 原系统段续接提交失败",
                    ).await?;
                    unsent_rejection = false;
                    registered = false;
                    submission_progress = false;
                    policy_acknowledged = system_prompt_policy.is_disabled();
                    continue;
                }
                let fork_allowed = event["tui_history_fork_allowed"] == true;
                let occupied = matches!(code, "agy_tui_session_busy" | "agy_tui_session_uncertain");
                // 同一续问的前一次执行已不可重读时，后继执行凭本次完整历史接过原工作区中
                // 未决、超时或已取消的同文轮，在独立工作区生成，不再要求客户端改发新消息。
                let text_successor = text_history
                    && claim.as_ref().is_some_and(|claim| !claim.receipt.source.is_empty());
                let successor_takeover = text_successor
                    && (occupied || code == "agy_tui_turn_cancelled");
                // 旧版或未声明受管刷新能力的内核在原快照过期后可能拒绝热续轮（invalid_access_snapshot），
                // 若本次已携受管刷新代次且确认发送前未登记，直接转入独立历史并使用新鲜代次自愈，避免连续 503 循环。
                let expired_hot_relay_rejection = code == "invalid_access_snapshot"
                    && previous_tui_tool.is_some()
                    && paired_tools
                    && claim.is_some()
                    && credential_relay.is_some()
                    && snapshot.validate(runtime_transport::now_ms()).is_err();
                // 控制请求已成功、热续轮尚未登记时也可能跨过停放边界。只有原流的停放证明
                // 和本次同版发送前拒绝同时成立，才能沿用同一发送权，直接加载原检查点。
                let parked = if matches!(code, "agy_tui_tool_parking" | "agy_tui_history_unverified")
                    && paired_history && trusted_tui && unsent_rejection && !history_fork
                    && !registered && !submission_progress && !tui_results_delivered
                    && !output.first_output_ready && forwarded == 0 && early_tool.is_none()
                    && event["before_send"] == true
                    && event["credential_generation"].as_i64() == Some(snapshot.credential_generation)
                    && previous_tui_tool.is_some_and(|(_, revision)| tui_adapter_revision(&event) == Some(revision))
                    && let Some(claim) = claim.as_deref_mut()
                {
                    claim.adopt_parked_source(first_output_limit.unwrap_or(deadline)).await
                } else {
                    false
                };
                if parked && cutover.as_ref().is_some_and(InferenceCutover::is_cancelled) {
                    return Err(AppError::AgyToolReplayUnavailable);
                }
                if code == "agy_tui_tool_parking" && !parked {
                    return Err(AppError::ServiceUnavailable("AGY原工具轮停放待确认".into()));
                }
                if trusted_tui && unsent_rejection && !history_fork
                    && (event["tui_text_timeout_replay"] != true || successor_takeover)
                    && (parked || text_history && (tui_history_conflict(code) || fork_allowed && occupied
                            || successor_takeover)
                        || expired_hot_relay_rejection
                        || (gemini_text_history
                            || paired_tools && claim.is_some()
                            // 空闲超回执 TTL 或多轮图文会话的原 .db 已缺失且确认发送前拒绝，直接冷导入自愈。
                            || explicit_session.is_some()
                                && code == "agy_tui_session_missing"
                                && body["contents"]
                                    .as_array()
                                    .is_some_and(|contents| contents.len() > 1)
                                && (!has_trailing_tool_result(&body) || paired_tools))
                            && tui_history_conflict(code)
                        || complete_history && (fork_allowed || closed_tool_source && occupied
                            || user_followup && occupied))
                {
                    // 两种历史接续均不再绑定原热进程。停放恢复优先使用已核对的新代次。
                    let fork_now = runtime_transport::now_ms();
                    let refreshed_fork_snapshot = if parked && credential_relay.as_ref().is_some_and(|relay|
                        is_valid_hot_relay_snapshot(relay, account.id, snapshot.credential_generation, fork_now))
                    {
                        credential_relay.clone()
                    } else if snapshot.validate(fork_now).is_err() {
                        let relayed = credential_relay
                            .as_ref()
                            .filter(|relayed| {
                                relayed.account_id == account.id
                                    && relayed.validate(fork_now).is_ok()
                            })
                            .cloned();
                        let fresh = match relayed {
                            Some(relayed) => Some(relayed),
                            None => timeout_at(
                                first_output_limit.unwrap_or(deadline),
                                account_service.resolve_agy_access_with_admission(
                                    account.id,
                                    false,
                                    Some(&admission.credentials),
                                ),
                            )
                            .await
                            .ok()
                            .and_then(Result::ok)
                            .filter(|relayed| {
                                relayed.account_id == account.id
                                    && relayed.validate(fork_now).is_ok()
                            }),
                        };
                        let Some(fresh) = fresh else {
                            let error = agy_input_rejection(code);
                            observe_agy_rejection(observation.as_mut(), &error);
                            return Err(error);
                        };
                        Some(fresh)
                    } else {
                        None
                    };
                    // 原生预检已经拒绝这次尝试。继续使用同一公开请求的唯一派发权。
                    if let Some(observer) = observation.as_mut() {
                        observer.history_fork_rejected(code);
                    }
                    if parked {
                        previous_tui_tool = None;
                        // 热续轮中途转为停放历史恢复后，同步刷新 complete_history，避免二次派发失败误锁 failed 409。
                        complete_history = paired_history && !text_history;
                    } else if let Some((previous, _)) = previous_tui_tool {
                        // 本批已取得发送权且跟随轮未提交，可以释放旧工位，独立生成仍沿本次重读。
                        let (transport, previous) = (transport.clone(), previous.to_owned());
                        let until = deadline.min(Instant::now() + AGY_JOB_CLOSE_LIMIT);
                        tokio::spawn(async move {
                            let _ = transport.cancel_agy(&previous, token_id, until, false).await;
                        });
                    }
                    if let Some(fresh) = refreshed_fork_snapshot {
                        snapshot = fresh;
                    }
                    history_fork = !parked;
                    reader = resend_generation(
                        &mut attempt_id, &mut finalized, &mut stream_ended, &snapshot, &system_prompt_policy, &mut observation,
                        &mut usage_recorder, None,
                        claim.as_deref().map(|claim| (claim, &mut unsent_rejection)),
                        output, client_contents.as_ref(), history_fork,
                        history_fork.then(|| HistoryForkDiagnostic::with_kind("runtime_before_send_fork", code)),
                        "AGY 历史接续提交失败",
                    ).await?;
                    if parked && let Some(observer) = observation.as_mut() {
                        observer.continuation_path(transport.tool_continuation_mode(), true, Some("tui_parked"));
                    }
                    unsent_rejection = false;
                    registered = false;
                    submission_progress = false;
                    ingress_sent = false;
                    continue;
                }
                if code.starts_with("agy_tui_caller_tools_unsupported:")
                    || tui_history_conflict(code)
                    || code == "agy_tui_external_history_unsupported"
                {
                    let error = agy_input_rejection(code);
                    observe_agy_rejection(observation.as_mut(), &error);
                    return Err(error);
                }
                let text_timeout_replay = trusted_tui && event["tui_text_timeout_replay"] == true;
                if let Some(error) = agy_tui_session_error(code, text_timeout_replay) {
                    observe_agy_rejection(observation.as_mut(), &error);
                    return Err(error);
                }
                if unsent_rejection && matches!(code, "agy_tui_execution_failed" | "agy_tui_process_ended"
                    | "request_cancelled" | "request_deadline_exceeded")
                {
                    let error = if trusted_tui && code == "agy_tui_execution_failed"
                        && event["tui_diagnostic"]["pre_write_stage"] == "attach_images"
                        && event["tui_diagnostic"]["attachment_expected"].is_u64()
                    {
                        AppError::AgyAttachmentStalled
                    } else {
                        AppError::BadGateway("AGY 原生作业在提交前结束".into())
                    };
                    observe_agy_rejection(observation.as_mut(), &error);
                    return Err(error);
                }
                if trusted_tui
                    && let (Some(kind), Some(path)) = (event["input_code"].as_str(), event["input_field"].as_str())
                {
                    let error = agy_input_rejection(&format!("{kind}:{path}"));
                    if kind == "media_too_large"
                        && previous_tui_tool.is_some()
                        && !tui_results_delivered
                        && !output.first_output_ready
                        && forwarded == 0
                        && event["before_send"] == true
                        && event["credential_generation"].as_i64() == Some(snapshot.credential_generation)
                        && event_environment_matches(&event, location.as_ref())
                    {
                        // 忙态热工具轮在工具结果真正送达前因原厂拒挂超限媒体已关闭旧进程并签发写前拒绝：
                        // 退役失效热源并归还回执资格，允许客户端缩小附件后沿历史接续重提，避免回执锁死 409。
                        retire_unsent_source = true;
                        unsent_rejection = true;
                    }
                    observe_agy_rejection(observation.as_mut(), &error);
                    return Err(error);
                }
            }
            let error = if event_environment_matches(&event, location.as_ref()) {
                tui_native_tool_mismatch = is_agy_tui_native_tool_mismatch(code);
                agy_input_rejection(code)
            } else {
                AppError::BadGateway("AGY 输入拒绝回执的环境归属待核对".into())
            };
            observe_agy_rejection(observation.as_mut(), &error);
            return Err(error);
        }
        if event["type"] == "error" {
            if completed && history_closure.is_some() {
                continue;
            }
            return Err(AppError::BadGateway("AGY原生执行失败".into()));
        }
        if event["type"] != "native_event" {
            continue;
        }
        registered = true;
        let native = &event["event"];
        submission_progress |= !matches!(native["type"].as_str(), Some("worker_acquired" | "capture_status"));
        if let Some(observer) = observation.as_mut() {
            observer.native(native, &event);
            if tui_adapter_revision(&event).is_some()
                && event["credential_generation"].as_i64() == Some(snapshot.credential_generation)
                && event_environment_matches(&event, location.as_ref())
                && let Some(stage @ ("worker_acquired" | "prompt_write")) = native["type"].as_str()
            {
                observer.agy_tui_progress(stage);
            }
        }
        if !ingress_sent && native["capture_status"] == "queued" {
            if let (Some(ingress), Some(generation)) =
                (ingress.as_ref(), event["environment_generation"].as_u64())
            {
                runtime_bridge::publish_agy_ingress(
                    account.id,
                    &attempt_id,
                    generation,
                    transport
                        .execution_location()
                        .is_some_and(|location| location.assignment_revision.is_some()),
                    ingress.clone(),
                );
                ingress_sent = true;
            }
        }
        tracing::info!(
            platform = "antigravity",
            account_id = account.id,
            request_id,
            attempt_id,
            model = model.requested.as_str(),
            resolved_model = model.resolved.as_str(),
            credential_generation = event["credential_generation"].as_i64(),
            environment_id = event["environment_id"].as_str(),
            environment_generation = event["environment_generation"].as_u64(),
            kernel = event["backend"].as_str(),
            protocol_version = event["protocol_version"].as_u64(),
            source_sha256 = event["source_sha256"].as_str(),
            adapter_revision = event["adapter_revision"].as_str(),
            worker_id = native["worker_id"].as_str(),
            worker_generation = native["generation"].as_str(),
            request_seq = native["request_seq"].as_u64(),
            conversation_id = native["native_cascade_id"].as_str(),
            trajectory_id = native["native_trajectory_id"].as_str(),
            tool_call_id = native["tool_call_id"].as_str(),
            tool_execution_id = native["tool_execution_id"].as_str(),
            event_type = native["type"].as_str(),
            native_model_calls = native["native_model_calls"].as_u64(),
            system_prompt_requested = !system_prompt_policy.is_disabled(),
            system_prompt_rule = system_prompt_policy.rule_version.as_str(),
            system_prompt_source = native["system_prompt_policy"]["source"].as_str(),
            system_prompt_changed = native["system_prompt_policy"]["changed"].as_bool(),
            system_prompt_replaced = native["system_prompt_policy"]["replaced_codepoints"].as_u64(),
            system_prompt_rule_sha256 = native["system_prompt_policy"]["rule_sha256"].as_str(),
            "AGY原生事件"
        );
        match native["type"].as_str() {
            Some("model_start") => {
                if let Some(claim) = claim.as_deref_mut() {
                    claim.release_original_turn();
                }
                if let Some(replay) = output.replay.as_ref() {
                    replay.mark_model_observed(&attempt_id);
                }
            }
            Some("request_accepted") => {
                if let Some(report) = native
                    .get("system_prompt_policy")
                    .filter(|value| !value.is_null())
                {
                    if !system_prompt_policy.matches_report(report) {
                        return Err(AppError::BadGateway("AGY系统文本策略回执不符".into()));
                    }
                    policy_acknowledged = true;
                } else if !system_prompt_policy.is_disabled() {
                    return Err(AppError::BadGateway("AGY执行端缺少系统文本策略支持".into()));
                }
            }
            Some("tool_results_delivered") => {
                if !tui_results_delivered
                    && let Some(previous) = previous_tui_tool
                    && tui_tool_delivery_matches(&event, previous, location.as_ref(), snapshot.credential_generation)
                    && let Some(replay) = output.replay.as_ref()
                    && replay.mark_tool_results_delivered(&attempt_id)
                {
                    tui_results_delivered = true;
                    if let Some(observer) = observation.as_mut() {
                        observer.agy_tui_progress("tool_results_delivered");
                    }
                    if matches!(protocol, ResponseProtocol::Messages)
                        && streaming
                        && !output.first_output_ready
                    {
                        // 用已确认的送达开流，保留实际首输出语义并将首真实输出窗口收紧为有界 240 秒。
                        output.send(json!({(messages::PROGRESS_PING):true}), deadline).await?;
                        // 送达开流后仍须在有界窗口内收到首个有效正文或 tool_start，
                        // 防止 30 分钟长流预算下静默挂死；收到真实首输出后由 send 清空该截止恢复完整长流。
                        output.reset_first_output_deadline_after_delivery(Instant::now(), deadline);
                        if !transport.agy_tui_long_stream(streaming) {
                            next_tui_ping = Some(Instant::now() + AGY_TUI_PROGRESS_INTERVAL);
                        }
                    }
                }
            }
            Some("tool_start") if streaming && matches!(protocol, ResponseProtocol::Messages) => {
                if !policy_acknowledged || completed || early_tool.is_some() || !calls.is_empty() {
                    return Err(AppError::BadGateway("AGY TUI 工具起始顺序失配".into()));
                }
                let owner = tui_tool_owner(&event, location.as_ref(), snapshot.credential_generation)
                    .ok_or_else(|| AppError::BadGateway("AGY TUI 工具起始归属不符".into()))?;
                let call = &native["call"];
                let id = call["id"].as_str().filter(|id| !id.is_empty());
                let name = call["name"].as_str().filter(|name| !name.is_empty());
                let (Some(id), Some(name)) = (id, name) else {
                    return Err(AppError::BadGateway("AGY TUI 工具起始缺少身份".into()));
                };
                early_tool = Some((id.to_owned(), name.to_owned(), owner));
                if !output.first_output_ready
                    && first_output_limit.is_some_and(|limit| Instant::now() >= limit)
                    && let Some(observer) = observation.as_mut()
                {
                    observer.agy_tui_progress("late_output");
                }
                output.send_observed(json!({(messages::TOOL_START):{"id":id,"name":name}}), deadline, observation.as_mut()).await?;
                forwarded += 1;
                if let Some(observer) = observation.as_mut() {
                    observer.tool_start();
                }
            }
            Some("gemini_response") => {
                if !policy_acknowledged {
                    return Err(AppError::BadGateway("AGY系统文本策略尚未确认".into()));
                }
                let (mut frame, raw_len) = decode_native_frame(native)?;
                let archive_output = if event["backend"] == "agy_tui"
                    && event["protocol_version"] == 2
                    && event_environment_matches(&event, location.as_ref())
                {
                    native["data"]["output_tokens"].as_u64()
                } else {
                    None
                };
                usage_recorder.observe(&frame, archive_output);
                if let Some(observer) = observation.as_mut() {
                    observer.frame(&frame, archive_output);
                    observer.tui_execution_identity(&event, Some(&frame));
                    if !output.first_output_ready
                        && first_output_limit.is_some_and(|limit| Instant::now() >= limit)
                        && tui_adapter_revision(&event).is_some()
                        && event["credential_generation"].as_i64() == Some(snapshot.credential_generation)
                        && event_environment_matches(&event, location.as_ref())
                        && response_ready(&frame, protocol)
                    {
                        observer.agy_tui_progress("late_output");
                    }
                }
                if let Some(object) = frame.as_object_mut() {
                    // 合计只由已归属的发送器事件提供，并只流入 Messages 转换。
                    object.remove(messages::ARCHIVE_OUTPUT_TOKENS);
                    object.remove(messages::TOOL_START);
                    object.remove(messages::PROGRESS_PING);
                    if matches!(protocol, ResponseProtocol::Messages) {
                        if let Some(tokens) = archive_output {
                            object.insert(messages::ARCHIVE_OUTPUT_TOKENS.into(), tokens.into());
                        }
                    }
                }
                if frame.get("error").is_some() {
                    if frame["error"]["code"] == 429
                        && frame["error"]["status"] == "RESOURCE_EXHAUSTED"
                        && frame.get("candidates").is_none()
                        && frame.get("usageMetadata").is_none()
                    {
                        account_service.trigger_agy_quota_refresh(account.id, AgyRefreshReason::ResourceExhausted);
                        if let Some(observer) = observation.as_mut() {
                            observer.upstream_quota();
                        }
                        return Err(AppError::AgyUpstreamQuota);
                    }
                    if !verified_auth_failure(&frame)
                        || attempted_recovery
                        || completed
                        || forwarded != 0
                        || !calls.is_empty()
                        || has_tool_result(&body)
                    {
                        // 用于登录上游的账号凭据与调用方的 API 令牌分别归属。沿用既有认证恢复结果。
                        if verified_auth_failure(&frame) {
                            return Err(AppError::BadGateway("AGY 上游账号认证失败".into()));
                        }
                        let error = provider_frame_error(&frame);
                        if let (Some(observer), AppError::AgyProvider { status, canonical, .. }) =
                            (observation.as_mut(), &error)
                        {
                            observer.provider_failed(status.as_u16(), canonical);
                        }
                        return Err(error);
                    }
                    attempted_recovery = true;
                    if let Some(observer) = observation.as_mut() {
                        observer.recovery();
                    }
                    // 只有源Gemini帧的明确401可恢复；先观察原作业物理收口，再换同账号新AT。
                    while let Some(ending) = reader.next().await? {
                        if ending["request_id"] != attempt_id
                            || ending["account_id"].as_i64() != Some(account.id)
                        {
                            return Err(AppError::BadGateway("AGY恢复归属错误".into()));
                        }
                        if ending["type"] == "job_finalized" {
                            if let Some(observer) = observation.as_mut() {
                                observer.tui_diagnostic(&ending);
                                observer.finalized(ending["status"].as_str().unwrap_or("error"));
                            }
                            finalized = true;
                            break;
                        }
                    }
                    if !finalized {
                        return Err(AppError::BadGateway("AGY原作业待对账".into()));
                    }
                    let refreshed = timeout_at(
                        first_output_limit.unwrap_or(deadline),
                        account_service.resolve_agy_access_with_admission(
                            account.id,
                            true,
                            Some(&admission.credentials),
                        ),
                    )
                    .await
                    .map_err(|_| AppError::ServiceUnavailable("AGY认证恢复到期".into()))??;
                    if refreshed.credential_generation <= snapshot.credential_generation
                        || refreshed.access_token == snapshot.access_token
                    {
                        return Err(AppError::ServiceUnavailable(
                            "AGY认证恢复缺少有效新代".into(),
                        ));
                    }
                    reader = resend_generation(
                        &mut attempt_id, &mut finalized, &mut stream_ended, &refreshed, &system_prompt_policy, &mut observation,
                        &mut usage_recorder, None, None, output, client_contents.as_ref(), history_fork,
                        claim.as_ref().and_then(|c| c.history_fork_detail.clone()),
                        "AGY认证恢复提交失败",
                    ).await?;
                    tracing::info!(
                        platform = "antigravity",
                        account_id = account.id,
                        request_id,
                        attempt_id,
                        reason = "oauth_recovery",
                        "AGY有界认证恢复"
                    );
                    snapshot = refreshed;
                    registered = false;
                    submission_progress = false;
                    policy_acknowledged = system_prompt_policy.is_disabled();
                    ingress_sent = false;
                    continue;
                }
                let was_discarded = stops.discarded_call;
                stops.project(&mut frame);
                // 已开始的块只能接完整工具。用量帧没有 Part，可以继续交付。
                if early_tool.is_some()
                    && calls.is_empty()
                    && frame["candidates"][0]["content"]["parts"]
                        .get(0)
                        .is_some_and(|part| !part["functionCall"].is_object())
                {
                    return Err(AppError::BadGateway("AGY TUI 工具起始后的内容顺序失配".into()));
                }
                if !was_discarded && stops.discarded_call && event["backend"] == "agy_tui" {
                    tui_call_owner = Some(tui_tool_owner(&event, location.as_ref(), snapshot.credential_generation)
                        .ok_or_else(|| AppError::BadGateway("AGY 停止词后的工具归属不符".into()))?);
                }
                for candidate in frame["candidates"].as_array().into_iter().flatten() {
                    for part in candidate["content"]["parts"]
                        .as_array()
                        .into_iter()
                        .flatten()
                    {
                        if let Some(call) = part.get("functionCall") {
                            if event["backend"] == "agy_tui" {
                                let owner = tui_tool_owner(&event, location.as_ref(), snapshot.credential_generation)
                                    .ok_or_else(|| AppError::BadGateway("AGY TUI 工具来源不符".into()))?;
                                if tui_call_owner.as_ref().is_some_and(|original| original != &owner) {
                                    return Err(AppError::BadGateway("AGY TUI 工具来源发生变化".into()));
                                }
                                tui_call_owner = Some(owner);
                            }
                            calls.push(call.clone());
                            call_signatures.push(part["thoughtSignature"].as_str().map(str::to_owned));
                        }
                    }
                }
                if !calls.is_empty() {
                    // 首个调用后的帧须等整轮归属确认，之前的内容继续即时发送。
                    pending_tool_bytes += raw_len;
                    if pending_tool_bytes > FRAME_LIMIT {
                        return Err(AppError::BadGateway("AGY工具响应超过聚合上限".into()));
                    }
                    pending_tool_frames.push(frame);
                    continue;
                }
                if output.primary.is_some() {
                    output.send_observed(frame, deadline, observation.as_mut()).await?;
                    forwarded += 1;
                }
            }
            Some("completed") if event["backend"] == "agy_tui" && native["native_tool_pending"] != true => {
                let revision = tui_adapter_revision(&event)
                    .filter(|_| {
                        event_environment_matches(&event, location.as_ref())
                            && event["credential_generation"].as_i64()
                                == Some(snapshot.credential_generation)
                    })
                    .ok_or_else(|| AppError::BadGateway("AGY TUI 完成回执归属不符".into()))?;
                if completed || !calls.is_empty() || early_tool.is_some() {
                    return Err(AppError::BadGateway("AGY TUI 完成回执失配".into()));
                }
                completed = true;
                tui_completed_revision = Some(revision.to_string());
            }
            Some("completed") => {
                let tool_pending = native["native_tool_pending"] == true;
                if tool_pending && stops.discarded_call && calls.is_empty() {
                    // 命中后的工具尚未向调用方发布。沿原作业取消并等待物理收口，避免悬挂回填。
                    if event["backend"] == "agy_tui" && (tui_call_owner.is_none()
                        || tui_call_owner != tui_tool_owner(&event, location.as_ref(), snapshot.credential_generation)) {
                        return Err(AppError::BadGateway("AGY 停止词后的工具等待归属不符".into()));
                    }
                    stopping_tool = true;
                    reader.deadline = Instant::now() + AGY_JOB_CLOSE_LIMIT;
                    let (transport, id, until) = (transport.clone(), attempt_id.clone(), reader.deadline);
                    tokio::spawn(async move { let _ = transport.cancel_agy(&id, token_id, until, false).await; });
                    continue;
                }
                let tui = event["backend"] == "agy_tui";
                if tui && (completed || tui_call_owner.is_none() || native["native_tui_tool_wait"] != true
                    || tui_call_owner != tui_tool_owner(&event, location.as_ref(), snapshot.credential_generation))
                {
                    return Err(AppError::BadGateway("AGY TUI 工具等待身份失配".into()));
                }
                if let Some((id, name, owner)) = early_tool.as_ref()
                    && (tui_call_owner.as_ref() != Some(owner)
                        || !calls.first().is_some_and(|call| call["id"] == *id && call["name"] == *name))
                {
                    return Err(AppError::BadGateway("AGY TUI 工具起始与完成批次失配".into()));
                }
                let has_calls = !calls.is_empty();
                if tool_pending != has_calls {
                    return Err(AppError::BadGateway("AGY工具调用归属未确认".into()));
                }
                let tool_deadline = tool_pending
                    .then(|| tool_wait_deadline(native, deadline))
                    .transpose()?;
                if (streaming || output.replay.is_some()) && pending_tool_frames.len() > 1 {
                    // AstrBot 在首条工具事件后停止读取，必须一次交付本轮的全部调用。
                    let mut response = Value::Null;
                    for frame in pending_tool_frames.drain(..) {
                        aggregate(&mut response, frame)?;
                    }
                    pending_tool_frames.push(response);
                }
                if let Some(observer) = observation.as_mut() {
                    observer.completed(tool_pending, &calls);
                }
                if let Some(claim) = claim.as_deref_mut() {
                    claim.release_original_turn();
                }
                if let Some(tool_deadline) = tool_deadline {
                    reader.deadline = tool_deadline;
                    let configured_mode = transport.tool_continuation_mode();
                    let search = if matches!(protocol, ResponseProtocol::Messages) && explicit_session.is_some() {
                        SearchTurn::new(&calls)
                    } else {
                        None
                    };
                    let offered_park_tui = tui && search.is_none() && explicit_session.is_some()
                        && matches!(protocol, ResponseProtocol::Messages)
                        && tui_tool_parking_offered(native, &calls, native_agent);
                    let can_park_tui = offered_park_tui || tui_call_owner.is_some()
                        && tui && search.is_none() && explicit_session.is_some()
                        && native["native_tui_tool_can_park"] == true;
                    let reserve_history = || service.reserve_history(&body["contents"], client_contents.as_ref(), pending_tool_bytes);
                    // 断线停放只为提前归还工位，历史容量不足时仍按 Claim 交付并保留重读。
                    let detached_history = if !offered_park_tui && can_park_tui && output.detached_without_readers() {
                        reserve_history().ok()
                    } else { None };
                    let park_tui = offered_park_tui || detached_history.is_some();
                    if park_tui {
                        tracing::info!(
                            account_id = account.id,
                            attempt_id = %attempt_id,
                            park_reason = if offered_park_tui { "offered" } else { "client_disconnected" },
                            "AGY工具轮主动停放"
                        );
                    }
                    let mode = if park_tui {
                        AgyToolContinuationMode::History
                    } else if tui || search.is_some() {
                        AgyToolContinuationMode::Claim
                    } else {
                        configured_mode
                    };
                    let (history_closed, history_bytes) = if !can_park_tui && mode == AgyToolContinuationMode::Claim
                    {
                        (None, None)
                    } else {
                        let environment = transport
                            .execution_location()
                            .filter(|location| {
                                event["environment_id"] == location.environment_id
                                    && event["environment_generation"].as_u64()
                                        == Some(location.generation)
                            })
                            .ok_or_else(|| {
                                AppError::BadGateway("AGY历史工具轮环境归属缺失".into())
                            })?;
                        let identity = if can_park_tui {
                            let (revision, session, worker) = tui_call_owner.as_ref().ok_or_else(|| {
                                AppError::BadGateway("AGY TUI 待停放的工具归属缺失".into())
                            })?;
                            HistoryCloseIdentity::Tui {
                                revision: revision.clone(), session: *session, worker: *worker,
                                credential_generation: snapshot.credential_generation,
                            }
                        } else {
                            let generation = native["generation"].as_str().filter(|id| !id.is_empty())
                                .ok_or_else(|| AppError::BadGateway("AGY历史工具轮内核身份缺失".into()))?;
                            let request_seq = native["request_seq"].as_u64()
                                .ok_or_else(|| AppError::BadGateway("AGY历史工具轮请求序号缺失".into()))?;
                            HistoryCloseIdentity::Worker { generation: generation.into(), request_seq }
                        };
                        let bytes = match detached_history {
                            None if mode != AgyToolContinuationMode::Claim => Some(reserve_history()?),
                            permit => permit,
                        };
                        let (signal, receiver) = watch::channel(false);
                        history_closure = Some(HistoryClosure {
                            signal,
                            environment,
                            identity,
                        });
                        (Some(receiver), bytes)
                    };
                    if let Some(observer) = observation.as_mut() {
                        observer.continuation_path(
                            configured_mode,
                            mode == AgyToolContinuationMode::History,
                            if park_tui { Some("tui_parked") } else if configured_mode != mode {
                                Some(if tui { "tui_waiting" } else { "web_search" })
                            } else { None },
                        );
                    }
                    let contents = client_contents.as_ref().unwrap_or(&body["contents"]);
                    let key = BatchKey::new(token_id, &model.requested,
                        contents.as_array().ok_or_else(|| AppError::BadGateway("AGY 工具批次缺少历史".into()))?, &calls);
                    let signatures: Vec<_> = call_signatures.iter().map(|signature|
                        signature.as_deref().map(receipts::digest)).collect();
                    let scope = if park_tui {
                        receipt_scope(TUI_PARKED_SCOPE, explicit_session.as_deref())
                    } else {
                        tool_scope(tui, explicit_session.as_deref())
                    };
                    let mut receipt = Receipt::new(&key, account.id, scope, Some(request_id), signatures);
                    if tui && matches!(protocol, ResponseProtocol::Messages) {
                        receipt.client_extensions = system_prompt_policy.client_extensions;
                    }
                    if !service.receipts.insert(&key, &receipt).await? {
                        return Err(AppError::Conflict("AGY 工具批次已登记".into()));
                    }
                    published_batch = Some(key.exact);
                    service.registry().turns.insert(
                        request_id.into(),
                        ToolTurn {
                            token_id,
                            derived_session_id: derived_session_id.clone(),
                            account: account.clone(),
                            model: model.clone(),
                            runtime_contents: client_contents
                                .as_ref()
                                .map(|_| body["contents"].clone()),
                            contents: client_contents
                                .take()
                                .unwrap_or_else(|| body["contents"].clone()),
                            calls: calls.clone(),
                            call_signatures: call_signatures.clone(),
                            strict_signatures: matches!(protocol, ResponseProtocol::Messages) || configured_mode != AgyToolContinuationMode::Claim,
                            deadline: tool_deadline,
                            admission: (mode != AgyToolContinuationMode::History)
                                .then(|| admission.clone()),
                            transport: transport.clone(),
                            previous_request_id: attempt_id.clone(),
                            tui_revision: tui_call_owner.as_ref().map(|(revision, _, _)| revision.clone()),
                            tui_snapshot: tui_call_owner.as_ref().map(|_| snapshot.clone()),
                            tui_credential_relay: tui_call_owner.is_some()
                                && tui
                                && native["native_tui_credential_relay"] == true,
                            client_args: tui && native["native_tui_tool_client_args"] == true,
                            call_arg_schemas: (tui
                                && native["native_tui_tool_client_args"] == true)
                                .then(|| parse_tui_call_arg_schemas(native))
                                .flatten(),
                            bash_cd_strip: tui
                                && native["native_tui_tool_client_args"] == true
                                && native["native_tui_tool_bash_cd_strip"] == true,
                            tui_text_followup_system: (tui && native["native_tui_tool_text_followup"] == true)
                                .then(|| receipts::digest(&body["systemInstruction"])),
                            system_prompt_policy: system_prompt_policy.clone(),
                            receipt_body: None,
                            retained: false,
                            claimed: false,
                            cutover: cutover.clone(),
                            search,
                            configured_mode,
                            mode,
                            native_model: native_model.clone(),
                            session_scope: explicit_session.clone(),
                            base_session_scope: base_session_scope.clone(),
                            history_closed,
                            pending_tool_bytes,
                            physical_closed: false,
                            parked_batch: None,
                            _history_bytes: history_bytes,
                            unbudgeted_history: false,
                        },
                    );
                    let weak = Arc::downgrade(&service);
                    let id = request_id.to_string();
                    tokio::spawn(async move {
                        sleep_until(tool_deadline).await;
                        if let Some(service) = weak.upgrade() {
                            let mut registry = service.registry();
                            registry.turns.remove(&id);
                            registry.parked_side_queries.remove(&id);
                        }
                    });
                    for frame in pending_tool_frames.drain(..) {
                        output.send_observed(frame, deadline, observation.as_mut()).await?;
                    }
                    if mode != AgyToolContinuationMode::Claim
                        && let Some(turn) = service.registry().turns.get_mut(request_id)
                    {
                        // 工具已交付。旧轮结束后仍须保留来源和签名供历史接续校验。
                        turn.retained = true;
                    }
                    completed = true;
                    // 工具回填可能长时间等待。模型已结束本轮并交付工具批次时即可记账。
                    usage_recorder.finish(true);
                    output.complete(claim.as_deref_mut()).await;
                    if mode == AgyToolContinuationMode::History {
                        // 停放控制与关闭证明使用独立连接。登记回包丢失时继续读取原作业。
                        let close_limit = if park_tui { AGY_JOB_CLOSE_LIMIT } else { Duration::from_secs(AGY_REQUEST_SECONDS as u64) };
                        reader.deadline = tool_deadline.min(Instant::now() + close_limit);
                        let (transport, original, until) =
                            (transport.clone(), attempt_id.clone(), reader.deadline);
                        tokio::spawn(async move {
                            let result = if park_tui {
                                transport.finish_agy_tools(&original, token_id, json!({"tuiPark":true}), until, false).await
                            } else {
                                transport.cancel_agy(&original, token_id, until, false).await
                            };
                            if result.is_err() {
                                tracing::warn!(attempt_id = %original, "AGY历史续轮停放待核对");
                            }
                        });
                    }
                    continue;
                }
                if stops.matched() {
                    completed = true;
                    continue;
                }
                if let Some(frame) = stops.finish(matches!(protocol, ResponseProtocol::Messages)) {
                    output.send_observed(frame, deadline, observation.as_mut()).await?;
                }
                if output.primary.is_some() && !output.has_deliverable_or_terminal() {
                    // 非 TUI 通道同理：未交付任何可公开内容或终态标记时禁止污染重放缓存与成功回执。
                    return Err(AppError::BadGateway("AGY响应提前结束".into()));
                }
                completed = true;
                output.complete(claim.as_deref_mut()).await;
            }
            Some("rejected") => {
                let code = native["code"].as_str().unwrap_or_default();
                let error = agy_input_rejection(code);
                input_rejected = matches!(&error, AppError::AgyInput { .. });
                tui_native_tool_mismatch = is_agy_tui_native_tool_mismatch(code)
                    && event_environment_matches(&event, location.as_ref());
                observe_agy_rejection(observation.as_mut(), &error);
                return Err(error);
            }
            Some("tool_turn_finalized") => {
                if let Some(observer) = observation.as_mut() {
                    observer.tool_finalized(native["status"].as_str().unwrap_or("error"));
                }
            }
            Some("error" | "cancelled") => {
                tui_terminal_reported = tui_diagnostic_received;
                let cancelled = native["type"] == "cancelled";
                tui_native_tool_mismatch = !cancelled
                    && is_agy_tui_native_tool_mismatch(native["code"].as_str().unwrap_or_default())
                    && event_environment_matches(&event, location.as_ref());
                native_generation_expired = tui_results_delivered
                    && !cancelled
                    && native["code"] == "request_deadline_exceeded"
                    && previous_tui_tool.is_some_and(|(_, revision)| tui_adapter_revision(&event) == Some(revision))
                    && event["credential_generation"].as_i64() == Some(snapshot.credential_generation)
                    && event_environment_matches(&event, location.as_ref());
                if !cancelled && let Some(source) = native.get("upstream_error") {
                    input_rejected |= source["code"] == 400;
                    if source["code"] == 429 && source["status"] == "RESOURCE_EXHAUSTED" {
                        account_service.trigger_agy_quota_refresh(account.id, AgyRefreshReason::ResourceExhausted);
                    }
                    let error = provider_frame_error(&json!({"error": source}));
                    if let (Some(observer), AppError::AgyProvider { status, canonical, .. }) =
                        (observation.as_mut(), &error)
                    {
                        observer.provider_failed(status.as_u16(), canonical);
                    }
                    return Err(error);
                }
                if !cancelled && native["upstream_http_status"] == 429 {
                    account_service.trigger_agy_quota_refresh(account.id, AgyRefreshReason::ResourceExhausted);
                    if let Some(observer) = observation.as_mut() {
                        observer.upstream_quota();
                    }
                    return Err(AppError::AgyUpstreamQuota);
                }
                // 只有失败终态附带的 4xx/5xx 才能覆盖网关的兜底状态。
                let status = native["control_http_status"]
                    .as_u64()
                    .filter(|status| !cancelled && (400..600).contains(status))
                    .and_then(|status| StatusCode::from_u16(status as u16).ok());
                if let Some(observer) = observation.as_mut() {
                    if native_generation_expired {
                        observer.finish("transport_error", Some("generation_timeout"));
                    } else {
                        observer.control_failed(status.map(|code| code.as_u16()), cancelled);
                    }
                }
                if let Some(status) = status {
                    if status == StatusCode::BAD_REQUEST && event["backend"] == "agy_tui" {
                        return Err(AppError::BadGateway("AGY 原生控制接口请求失败".into()));
                    }
                    return Err(AppError::AgyControl(status));
                }
                return Err(AppError::BadGateway("AGY原生请求失败".into()));
            }
            _ => {}
        }
    }
    if tui_results_delivered && output.first_output_ready {
        return Err(AppError::BadGateway(
            "AGY 工具结果已送达。模型输出中断，请核对原请求后用新消息继续。".into(),
        ));
    }
    Err(AppError::BadGateway("AGY原生作业提前结束".into()))
    }.await;
    let downstream_closed = pre_write_downstream_closed
        || (result.is_err()
            && output.replay.is_none()
            && output.primary.as_ref().is_some_and(mpsc::Sender::is_closed));
    let first_output_timed_out = result.is_err() && output.first_output_expired();
    let generation_timed_out = result.is_err()
        && tui_results_delivered
        && !completed
        && (native_generation_expired || Instant::now() >= deadline);
    let tui_claim_timeout = (first_output_timed_out || generation_timed_out)
        && !cutting_over
        && !output.first_output_ready
        && previous_tui_tool.is_some()
        && matches!(protocol, ResponseProtocol::Messages)
        && claim
            .as_ref()
            .is_some_and(|claim| claim.receipt.scope.starts_with("tui:"));
    if first_output_timed_out || generation_timed_out {
        if let Some(replay) = &output.replay {
            replay.mark_closing();
        }
        let (stage, error) = if first_output_timed_out {
            ("first_output_timeout", agy_first_output_timeout())
        } else {
            ("generation_timeout", agy_generation_timeout())
        };
        if let Some(observer) = observation.as_mut() {
            observer.finish("transport_error", Some(stage));
        }
        // 工具响应结束前先结算回执。客户端收到失败后可立即依据最新回执重读或继续追问。
        if claim.is_none() {
            output.fail(error.clone()).await;
        }
        result = Err(error);
    } else if downstream_closed && let Some(observer) = observation.as_mut() {
        observer.finish("cancelled", Some("downstream_body"));
    }
    let cancel_pending = first_output_timed_out
        || downstream_closed
        || claim.is_some() && (!text_history || stream_ended)
        || published_batch.is_some()
        || early_tool.is_some();
    let reconcile_normal = result.is_err()
        && !finalized
        && !cutting_over
        && !unsent_rejection
        && (cancel_pending || tui_terminal_reported);
    let reconcile_cutover_eof =
        cutting_over && !parking_for_update && stream_ended && !finalized && !unsent_rejection;
    if reconcile_normal || reconcile_cutover_eof {
        let text_timeout = first_output_timed_out
            && (claim.is_none()
                || text_history
                || claim.as_ref().is_some_and(|claim| {
                    claim.used_history && claim.receipt.scope.starts_with(TUI_PARKED_SCOPE)
                }))
            && matches!(protocol, ResponseProtocol::Messages);
        // 写前无读者断连复用既有可重试取消通道，避免监督器在未写原厂时落 cancelled/ 墓碑误拦立即重试。
        let allow_unsent_retry_cancel = text_timeout || pre_write_downstream_closed;
        if reconcile_normal {
            // 原生失败可以先回给调用方。保留原私有流核对独立的物理收口。
            if tui_terminal_reported
                && !cancel_pending
                && let Err(error) = &result
            {
                output.fail(error.clone()).await;
            }
            if stream_ended && let Some(replay) = &output.replay {
                // 进入 EOF/断流对账等待窗口前立即标记重放收口，避免并发同文重试订阅即将失败的原流。
                replay.mark_closing();
            }
            reader.deadline = Instant::now() + AGY_JOB_CLOSE_LIMIT;
            if !stream_ended {
                if cancel_pending {
                    let cancel_transport = transport.clone();
                    let cancel_id = attempt_id.clone();
                    let cancel_deadline = reader.deadline;
                    tokio::spawn(async move {
                        let _ = cancel_transport
                            .cancel_agy(&cancel_id, token_id, cancel_deadline, allow_unsent_retry_cancel)
                            .await;
                    });
                }
                loop {
                    let event = match reader.next().await {
                        Ok(Some(event)) => event,
                        Ok(None) => {
                            stream_ended = true;
                            break;
                        }
                        Err(error) => {
                            if !matches!(&error, AppError::BadGateway(message) if message == "AGY原截止到期")
                            {
                                stream_ended = true;
                            }
                            break;
                        }
                    };
                    let job_closed = job_close_matches(&event, &attempt_id, account.id, location.as_ref());
                    if !job_closed {
                        if event["type"] == "rejected"
                            && event["before_send"] == true
                            && event_environment_matches(&event, location.as_ref())
                        {
                            let verified_before_send = event["request_id"] == attempt_id
                                && event["account_id"].as_i64() == Some(account.id)
                                && tui_adapter_revision(&event).is_some()
                                && tui_rejected_before_send(
                                    &event,
                                    registered,
                                    submission_progress,
                                    snapshot.credential_generation,
                                );
                            if let Some(observer) = observation.as_mut() {
                                observer.source(&event);
                                observer.tui_diagnostic(&event);
                            }
                            if let Some(report) = event["tui_diagnostic"].as_object() {
                                tracing::warn!(
                                    account_id = account.id,
                                    attempt_id = %attempt_id,
                                    code = event["code"].as_str().unwrap_or(""),
                                    pre_write_stage = report.get("pre_write_stage").and_then(|v| v.as_str()).unwrap_or(""),
                                    ready_ms = report.get("ready_ms").and_then(|v| v.as_u64()),
                                    mcp_listed_ms = report.get("mcp_listed_ms").and_then(|v| v.as_u64()),
                                    history_seed_ms = report.get("history_seed_ms").and_then(|v| v.as_u64()),
                                    shadow_fork = report.get("shadow_fork").and_then(|v| v.as_str()).unwrap_or(""),
                                    shadow_clone_ms = report.get("shadow_clone_ms").and_then(|v| v.as_u64()),
                                    seed_ready_ms = report.get("seed_ready_ms").and_then(|v| v.as_u64()),
                                    seed_mcp_listed_ms = report.get("seed_mcp_listed_ms").and_then(|v| v.as_u64()),
                                    cli_process_state = report.get("cli_process_state").and_then(|v| v.as_str()).unwrap_or(""),
                                    pty_pending_input_bytes = report.get("pty_pending_input_bytes").and_then(|v| v.as_u64()),
                                    "AGY V2 写前阶段中止诊断"
                                );
                            }
                            if verified_before_send {
                                // 监督器已确认本次取消未越过写入边界，立刻结束收口并交由下游 restore_unsent 退回回执。
                                unsent_rejection = true;
                                break;
                            }
                        }
                        if let Some(observer) = observation.as_mut() {
                            observer.tui_diagnostic(&event);
                        }
                    }
                    maybe_disable_agy_account(
                        &account_service,
                        &event,
                        &attempt_id,
                        account.id,
                        location.as_ref(),
                        snapshot.credential_generation,
                    )
                    .await;
                    if first_output_timed_out
                        && !output.first_output_ready
                        && event["type"] == "native_event"
                        && event["request_id"] == attempt_id
                        && event["account_id"].as_i64() == Some(account.id)
                        && tui_adapter_revision(&event).is_some()
                        && event["credential_generation"].as_i64() == Some(snapshot.credential_generation)
                        && event_environment_matches(&event, location.as_ref())
                        && let Some(observer) = observation.as_mut()
                    {
                        let native = &event["event"];
                        let deliverable = match native["type"].as_str() {
                            Some("gemini_response") => decode_native_frame(native)
                                .is_ok_and(|(frame, _)| response_ready(&frame, protocol)),
                            Some("tool_start")
                                if streaming && matches!(protocol, ResponseProtocol::Messages) =>
                            {
                                tui_tool_owner(&event, location.as_ref(), snapshot.credential_generation)
                                    .is_some()
                                    && ["id", "name"].iter().all(|&key| {
                                        native["call"][key]
                                            .as_str()
                                            .is_some_and(|value| !value.is_empty())
                                    })
                            }
                            _ => false,
                        };
                        if deliverable {
                            observer.agy_tui_progress("late_output");
                        }
                    }
                    // 下游可能先于已提交作业的回执断开。只用原作业回执补写执行身份，保留取消时刻。
                    if downstream_closed
                        && (job_closed
                            || (event["type"] == "native_event"
                                && event["request_id"] == attempt_id
                                && event["account_id"].as_i64() == Some(account.id)
                                && event_environment_matches(&event, location.as_ref())))
                        && let Some(observer) = observation.as_mut()
                    {
                        observer.source(&event);
                        if event["event"]["type"] == "cancelled" {
                            observer.tui_execution_identity(&event, None);
                        }
                    }
                    if job_closed {
                        if let Some(observer) = observation.as_mut() {
                            observer.source(&event);
                            observer.tui_diagnostic(&event);
                            observer.finalized(event["status"].as_str().unwrap_or("error"));
                        }
                        finalized = true;
                        tui_tool_history_ready =
                            tui_recovery_exit(&event, snapshot.credential_generation, previous_tui_tool);
                        if (!cutting_over || parking_for_update) && completed {
                            confirmed_history = history_closure
                                .take()
                                .filter(|closure| closure.confirmed(&event, &attempt_id));
                        }
                        break;
                    }
                }
            }
        }
        // 原私有事件流已提前 EOF（含升级排空取消途中 EOF）或在收口等待途中中断，经既有 `/internal/agy/cancel` 短步长对账取回终态；
        // 已核验写前拒绝（unsent_rejection）时发送器不会缓存 job_finalized，直接跳过冗余对账。
        if !finalized && !unsent_rejection && Instant::now() < reader.deadline {
            if let Some(replay) = &output.replay {
                replay.mark_closing();
            }
            if let Some(proof) = transport
                .reconcile_agy_closure(&attempt_id, token_id, reader.deadline, allow_unsent_retry_cancel)
                .await
            {
                maybe_disable_agy_account(
                    &account_service,
                    &proof.event,
                    &attempt_id,
                    account.id,
                    location.as_ref(),
                    snapshot.credential_generation,
                )
                .await;
                if job_close_matches(&proof.event, &attempt_id, account.id, location.as_ref()) {
                    // 热续轮在收到 tool_results_delivered 前断流时，凭发送器保留的已核验送达事件补齐送达证明。
                    if !tui_results_delivered
                        && let Some(delivery) = proof.tool_delivery_event.as_ref()
                        && let Some(previous) = previous_tui_tool
                        && tui_tool_delivery_matches(
                            delivery,
                            previous,
                            location.as_ref(),
                            snapshot.credential_generation,
                        )
                    {
                        tui_results_delivered = true;
                        if let Some(replay) = output.replay.as_ref() {
                            replay.mark_tool_results_delivered(&attempt_id);
                        }
                        if let Some(observer) = observation.as_mut() {
                            observer.agy_tui_progress("tool_results_delivered");
                        }
                    }
                    if let Some(observer) = observation.as_mut() {
                        observer.source(&proof.event);
                        observer.tui_diagnostic(&proof.event);
                        observer.finalized(proof.event["status"].as_str().unwrap_or("error"));
                    }
                    finalized = true;
                    tui_tool_history_ready = tui_recovery_exit(
                        &proof.event,
                        snapshot.credential_generation,
                        previous_tui_tool,
                    );
                    tui_cancelled_finalized = tui_cancelled_exit(
                        &proof.event,
                        snapshot.credential_generation,
                        previous_tui_tool.filter(|_| !history_fork),
                    );
                    if (!cutting_over || parking_for_update) && completed {
                        confirmed_history = history_closure
                            .take()
                            .filter(|closure| closure.confirmed(&proof.event, &attempt_id));
                    }
                }
            }
        }
    }
    if finalized && let Some(key) = published_batch.as_deref() {
        let park_tui = {
            let mut registry = service.registry();
            registry.turns.get_mut(request_id).is_some_and(|turn| {
                turn.physical_closed = true;
                turn.admission.take();
                // 监督器在热等临界主动自动停放时，客户端尚未回传且 turn.mode 仍为 Claim；
                // 仅当收到已验签的 confirmed_history 停放证明才切换为 History，普通关闭继续走 source_closed。
                if turn.tui_snapshot.is_some()
                    && confirmed_history.is_some()
                    && turn.mode == AgyToolContinuationMode::Claim
                {
                    tracing::info!(
                        account_id = turn.account.id,
                        request_id,
                        previous_request_id = %turn.previous_request_id,
                        "AGY监督器主动停放工具轮，切换为历史接续"
                    );
                    turn.mode = AgyToolContinuationMode::History;
                    if turn._history_bytes.is_none() {
                        match service.reserve_history(
                            &turn.contents,
                            turn.runtime_contents.as_ref(),
                            turn.pending_tool_bytes,
                        ) {
                            Ok(permit) => {
                                turn._history_bytes = Some(permit);
                                turn.retained = true;
                                turn.unbudgeted_history = false;
                            }
                            Err(_) => {
                                turn.unbudgeted_history = true;
                            }
                        }
                    }
                }
                let park_tui =
                    turn.tui_snapshot.is_some() && turn.mode == AgyToolContinuationMode::History;
                if park_tui && confirmed_history.is_some() {
                    turn.parked_batch = Some(key.to_owned());
                }
                park_tui
            })
        };
        // 维护路由可先于私有流终态清掉内存。仍须用已核验的原作业关闭证明和原批次 CAS 交接。
        let park_tui = park_tui || parking_for_update && confirmed_history.is_some();
        // 原停放证明持久化后才唤醒接续，保证重启后按同一会话和工具批次接回。
        let recorded = if park_tui {
            if confirmed_history.is_some() {
                service
                    .receipts
                    .source_parked(
                        key,
                        request_id,
                        &tool_scope(true, explicit_session.as_deref()),
                        &receipt_scope(TUI_PARKED_SCOPE, explicit_session.as_deref()),
                    )
                    .await
                    .unwrap_or(false)
            } else {
                false
            }
        } else {
            service
                .receipts
                .source_closed(key, request_id)
                .await
                .is_ok()
        };
        if !recorded {
            tracing::warn!(request_id, "AGY已收口工具轮的持久回执待核对");
        }
        if park_tui && recorded {
            // 若预算耗尽的软记账停放轮无人认领，立即降级移除大块历史，仅留轻量元数据维持侧路解绑。
            let mut registry = service.registry();
            let demote = registry
                .turns
                .get(request_id)
                .is_some_and(|turn| !turn.claimed && turn.unbudgeted_history);
            if demote {
                registry.demote_unbudgeted_parked_turn(request_id);
            }
        }
        if (!park_tui || recorded)
            && let Some(closure) = confirmed_history
        {
            closure.signal.send_replace(true);
        }
    }
    if !completed && let Some(claim) = claim {
        if unsent_rejection
            || matches!(result, Err(AppError::TuiSenderUnavailable(_)))
            || (input_rejected
                && finalized
                && !attempted_recovery
                && claim
                    .replay
                    .attempt()
                    .is_some_and(|attempt| !attempt.model_observed))
        {
            if retire_unsent_source {
                claim.retire_missing_source().await;
            }
            claim.restore_unsent().await?;
            return result;
        }
        if result.is_err() || cutting_over {
            let transient = cutting_over
                || result.as_ref().err().is_some_and(|error| {
                    matches!(error, AppError::BadGateway(_) | AppError::AgyUpstreamQuota)
                        || matches!(error, AppError::AgyControl(status) | AppError::AgyProvider { status, .. }
                            if status.is_server_error())
                });
            // V2 对齐 CC V2 分支：前一次确认收口且无可读回复即可再次恢复，不设次数上限。
            // V1 与 Gemini 沿原有单次恢复额度。
            let spent = !claim.receipt.scope.starts_with("tui:")
                && (claim.receipt.recovered || claim.receipt.phase == "retry");
            // 旧批次及可见帧归原尝试。已交付可见帧后发生私有流中断时严禁转入 orphaned/retry 重复生成。
            let partial_visible_stream_break =
                stream_ended && (output.first_output_ready || forwarded > 0);
            let recoverable = finalized
                && !spent
                && published_batch.is_none()
                && !partial_visible_stream_break;
            let tui_transient = transient
                || first_output_timed_out
                || generation_timed_out
                || matches!(
                    &result,
                    Err(AppError::AgyProvider { status, .. })
                        if *status == StatusCode::TOO_MANY_REQUESTS
                            || (matches!(
                                *status,
                                StatusCode::UNAUTHORIZED | StatusCode::FORBIDDEN
                            ) && !output.first_output_ready
                                && forwarded == 0)
                );
            let tui_recoverable =
                recoverable && tui_transient && !input_rejected && early_tool.is_none();
            let history_ready =
                tui_tool_history_ready && (complete_history || tui_results_delivered);
            // 热续轮在交付工具结果前遇到原生工具回执失配时，执行端会直接关闭进程并落盘 empty
            // （不含 tool_history_ready）；确认物理收口且无任何可见输出后结算为 orphaned，
            // 让后续同体重试通过历史分叉（tui_history_fork）自愈，避免卡死在 failed 409。
            let pre_delivery_tool_mismatch = tui_native_tool_mismatch
                && !tui_results_delivered
                && !cutting_over
                && !downstream_closed
                && !output.first_output_ready
                && forwarded == 0;
            // 升级排空取消（system_update cutover）在工具结果交付前且零可见输出时，
            // 远端关闭原进程后因未触发 tool_results_delivered 不会附带 tool_history_ready；
            // 确认已认证的 cancelled 物理收口后结算为 orphaned，避免升级恢复后同体重试卡死 409。
            // 已送达工具结果或已输出可见帧时仍要求显式 tool_history_ready，不削弱原有 failed 保护。
            let pre_delivery_cutover = cutting_over
                && tui_cancelled_finalized
                && !tui_results_delivered
                && !downstream_closed
                && !output.first_output_ready
                && forwarded == 0;
            // 热续轮在监督器从未登记/交付工具结果、零可见输出且确认物理收口时（如兼容旧监督器竞态退出），
            // 结算为 orphaned 交由后续同体重试通过历史接续自愈，避免卡死永久 409。
            let pre_delivery_unregistered = previous_tui_tool.is_some()
                && !registered
                && !submission_progress
                && !tui_results_delivered
                && !cutting_over
                && !downstream_closed
                && !output.first_output_ready
                && forwarded == 0;
            let orphaned = tui_recoverable
                && paired_history
                && transport.is_agy_tui()
                && (history_ready
                    || (complete_history && !cutting_over && !downstream_closed)
                    || pre_delivery_tool_mismatch
                    || pre_delivery_cutover
                    || pre_delivery_unregistered);
            let retry = if claim.receipt.scope.starts_with("tui:") {
                tui_recoverable && history_ready && (tui_claim_timeout || !orphaned)
            } else {
                recoverable && transient && !orphaned
            };
            let phase = if retry {
                "retry"
            } else if orphaned {
                "orphaned"
            } else {
                "failed"
            };
            if phase == "orphaned" {
                claim.replay.mark_closing();
            }
            claim.finish_failure(phase).await?;
            let native_failure =
                transport.is_agy_tui() && matches!(result, Err(AppError::BadGateway(_)));
            if !retry
                && spent
                && !native_failure
                && !matches!(result, Err(AppError::AgyProvider { .. }))
            {
                return Err(AppError::AgyToolContinuationTerminal {
                    request_id: request_id.to_owned(),
                    reason: "AGY历史恢复已结束，工具批次的重试额度已用尽",
                });
            }
        }
    }
    result
}
