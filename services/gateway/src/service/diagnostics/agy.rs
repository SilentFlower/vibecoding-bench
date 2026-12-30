//! 只观察AGY的Gemini源帧和控制事实，复用现有诊断队列。
use std::time::Instant;

use serde_json::{Map, Value, json};
use uuid::Uuid;

use super::{TraceContext, identity_hash, now};
use crate::error::AppError;
use crate::model::account::{Account, normalize_agy_auto_compact};
use crate::model::request_diagnostics::{
    AgyTuiDiagnostic, AttemptDiagnostic, DiagnosticContext, DiagnosticParameters,
    DiagnosticSessions, DiagnosticTokens, ExecutionLocation, GeminiDiagnosticUsage,
    HistoryForkDiagnostic, NativeRuntimeObservation, SystemPromptDiagnostic, ToolTurnDiagnostic,
};
use crate::service::agy_contract::{
    AgyModelId, AgySystemPromptPolicy, AgyToolContinuationMode, is_recognized_tui_source,
    source_version,
};
use crate::service::gemini::tui_history_conflict;
use crate::service::v3_scheduling::SchedulingRequest;

/// 按最大 UTF-8 字节长度安全截断字符串，避免切开多字节字符。
/// @param value 原始文本。@param max_bytes 允许的最大字节数。
/// @return 截断后的字符串副本。
fn truncate_utf8_bytes(value: &str, max_bytes: usize) -> String {
    if value.len() <= max_bytes {
        return value.to_owned();
    }
    let mut end = max_bytes;
    while end > 0 && !value.is_char_boundary(end) {
        end -= 1;
    }
    value[..end].trim_end().to_owned()
}

/// 兼容仍在运行的旧 V2 对用户信息连接错误的误报。诊断和自动停用共用同一分类。
/// @param report 已核验归属的尝试诊断。@return 归一化后的错误码。
pub(crate) fn tui_error_code(report: &Value) -> Option<&str> {
    let code = report["error_code"].as_str()?;
    if code != "account_ineligible" {
        return Some(code);
    }
    // 只认触发本轮失败的首条记录，附带的历史链接或其它并发请求的错误不能改变主因。
    let cause = report["cli_error_log"]
        .as_str()
        .and_then(|log| log.lines().next())
        .and_then(|line| line.split_once("SendUserMessage failed: "))
        .and_then(|(_, reason)| {
            let primary = reason
                .strip_prefix("send failed; already reported to the user: ")
                .unwrap_or(reason);
            primary.strip_prefix(
                "Eligibility check failed: Get \"https://www.googleapis.com/oauth2/v2/userinfo\": ",
            )
        });
    match cause {
        Some("Service Unavailable" | "Bad Gateway" | "Gateway Timeout") => {
            Some("model_proxy_error")
        }
        Some(reason) if reason.starts_with("proxyconnect tcp:") => Some("model_proxy_error"),
        Some(reason) if !reason.is_empty() => Some("model_connection_error"),
        _ => Some(code),
    }
}

/// 持有一次真实AGY提交的观察归属，HTTP结束后仅补工具收口。
pub(crate) struct AgyAttemptTrace {
    trace: TraceContext,
    record: AttemptDiagnostic,
    started: Instant,
    finished: bool,
    source_terminal: bool,
    source_error: bool,
    tui_visible_content: bool,
    reported_finish_reason: bool,
    policy: AgySystemPromptPolicy,
    scheduling: Option<SchedulingRequest>,
    model_started_ms: Option<u64>,
}

impl AgyAttemptTrace {
    /// 在实际发送边界建立独立尝试。@param trace HTTP根。@param account 已选账号。@param model 请求模型。@param native_model 实际枚举。@param execution_location 已核验通道的实际位置。@param generation AT代次。@param policy 冻结策略。@param id 尝试UUID。@param body 原始Gemini对象。@param streaming 公共SSE。@return 可选观察器。
    pub(crate) fn begin(
        trace: Option<&TraceContext>,
        account: &Account,
        model: &str,
        native_model: &AgyModelId,
        execution_location: Option<ExecutionLocation>,
        generation: i64,
        policy: &AgySystemPromptPolicy,
        id: &str,
        body: &Value,
        streaming: bool,
    ) -> Option<Self> {
        let trace = trace?.clone();
        let mut state = trace.lock();
        state.request.attempt_count = state.request.attempt_count.saturating_add(1);
        state.request.account_id = Some(account.id);
        state.request.error_stage = None;
        let submitted_model = match native_model {
            AgyModelId::Name(name) => name.clone(),
            AgyModelId::Number(id) => id.to_string(),
        };
        let record = AttemptDiagnostic {
            execution_location,
            context: Some(DiagnosticContext {
                platform: Some("antigravity".into()),
                entry_protocol: state
                    .request
                    .context
                    .as_ref()
                    .and_then(|context| context.entry_protocol.clone()),
                requested_model: Some(model.into()),
                kernel_version: None,
                source_sha256: None,
                submitted_model: Some(submitted_model),
                credential_generation: Some(generation),
                system_prompt_policy: Some(SystemPromptDiagnostic {
                    enabled: policy.enabled,
                    rule_version: policy.rule_version.clone(),
                    rule_sha256: None,
                    source: None,
                    changed: None,
                    replaced_codepoints: None,
                    system_codepoints: None,
                    client_extensions_configured: Some(account.agy_v2_preserve_client_context),
                    client_extensions_present: policy
                        .client_extensions
                        .map(|_| policy.client_extensions_present),
                    client_extension_checkpoint: None,
                    progress_prompt: policy.progress_prompt.map(|mode| mode.as_str().to_owned()),
                    progress_prompt_applied: None,
                    subagent_prompt: policy.subagent_prompt.map(|mode| mode.as_str().to_owned()),
                    subagent_prompt_applied: None,
                }),
                response_headers_source: Some("agy_account_sender".into()),
                ..Default::default()
            }),
            runtime: None,
            log_mode: state.request.log_mode,
            capture_status: None,
            attempt_id: id.into(),
            request_id: state.request.request_id.clone(),
            ordinal: state.request.attempt_count,
            account_id: account.id,
            account_name: None,
            account_email: None,
            profile_version: "history_unknown".into(),
            profile_selection: "agy_native".into(),
            parameters: DiagnosticParameters {
                model: Some(model.into()),
                max_tokens: body
                    .pointer("/generationConfig/maxOutputTokens")
                    .and_then(Value::as_u64),
                stream: Some(streaming),
                tools_count: body["tools"].as_array().map(|groups| {
                    groups
                        .iter()
                        .filter_map(|g| g["functionDeclarations"].as_array())
                        .map(Vec::len)
                        .sum()
                }),
                ..Default::default()
            },
            sessions: DiagnosticSessions::default(),
            started_at: now(),
            finished_at: None,
            ttft_ms: None,
            first_output_ms: None,
            duration_ms: None,
            status_code: None,
            upstream_request_id: None,
            response_model: None,
            response_message_hash: None,
            stop_reason: None,
            tokens: DiagnosticTokens::default(),
            partial: true,
            outcome: "in_progress".into(),
            error_stage: None,
            error_type: None,
            retry_reason: state.next_retry.take().map(str::to_owned),
        };
        drop(state);
        trace.emit(Some(record.clone()));
        Some(Self {
            trace,
            record,
            started: Instant::now(),
            finished: false,
            source_terminal: false,
            source_error: false,
            tui_visible_content: false,
            reported_finish_reason: false,
            policy: policy.clone(),
            scheduling: None,
            model_started_ms: None,
        })
    }

    /// 记录实际私有响应头时刻，明确其来源。@param status sender实际HTTP状态。@return 无。
    pub(crate) fn headers(&mut self, status: u16) {
        self.record.ttft_ms = Some(self.elapsed());
        self.record.status_code = Some(status);
        self.publish();
    }

    /// 记录发送器核对的 V2 实际来源。@param envelope 已核对账号和环境的尝试回执。@return 无。
    pub(crate) fn source(&mut self, envelope: &Value) {
        let Some(revision) = envelope["adapter_revision"].as_str().filter(|value| {
            value.len() == 64 && value.bytes().all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
        }) else {
            return;
        };
        let Some(digest) = envelope["source_sha256"]
            .as_str()
            .filter(|value| is_recognized_tui_source(value))
        else {
            return;
        };
        let Some(version) = source_version(digest) else {
            return;
        };
        let context = self.record.context.as_mut().expect("AGY固定上下文");
        if context.kernel.is_none()
            && envelope["backend"] == "agy_tui"
            && envelope["protocol_version"] == 2
        {
            context.kernel = Some("agy_tui".into());
            context.kernel_version = Some(version.into());
            context.source_sha256 = Some(digest.into());
            context.agy_protocol_version = Some(2);
            context.agy_adapter_revision = Some(revision.into());
            context.submitted_model = None;
            self.record.profile_version = version.into();
            self.publish();
        }
    }

    fn owns_tui_event(&self, envelope: &Value) -> bool {
        envelope["type"] == "native_event" && self.owns_tui_attempt(envelope)
    }

    fn owns_tui_attempt(&self, envelope: &Value) -> bool {
        let context = self.record.context.as_ref().expect("AGY固定上下文");
        let Some(revision) = context.agy_adapter_revision.as_deref() else {
            return false;
        };
        let Some(expected_source) = context.source_sha256.as_deref() else {
            return false;
        };
        envelope["request_id"] == self.record.attempt_id
            && envelope["account_id"].as_i64() == Some(self.record.account_id)
            && self
                .record
                .execution_location
                .as_ref()
                .is_some_and(|location| {
                    envelope["environment_id"] == location.environment_id
                        && envelope["environment_generation"].as_u64() == Some(location.generation)
                })
            && envelope["backend"] == "agy_tui"
            && envelope["protocol_version"] == 2
            && is_recognized_tui_source(expected_source)
            && envelope["source_sha256"].as_str() == Some(expected_source)
            && context.kernel.as_deref() == Some("agy_tui")
            && envelope["adapter_revision"].as_str() == Some(revision)
            && envelope["credential_generation"].as_i64() == context.credential_generation
    }

    /// 记录同一 V2 原作业在清理前取得的诊断。
    /// @param envelope 已接收的私有失败或收尾回执。@return 是否接收了本轮摘要。
    pub(crate) fn tui_diagnostic(&mut self, envelope: &Value) -> bool {
        let report = match envelope["type"].as_str() {
            Some("job_finalized") => &envelope["tui_diagnostic"],
            Some("rejected") if envelope["before_send"] == true => &envelope["tui_diagnostic"],
            Some("native_event")
                if matches!(
                    envelope["event"]["type"].as_str(),
                    Some("error" | "cancelled")
                ) =>
            {
                &envelope["event"]["tui_diagnostic"]
            }
            _ => return false,
        };
        if !report.is_object() || !self.owns_tui_attempt(envelope) {
            return false;
        }
        let (code, status) = match tui_error_code(report) {
            Some(code @ "provider_rejected_input") => (Some(code), Some(400)),
            Some(code @ "provider_authentication") => (Some(code), Some(401)),
            Some(code @ "provider_permission") => (Some(code), Some(403)),
            Some(code @ "provider_rate_limit") => (Some(code), Some(429)),
            Some(code @ "provider_internal") => (Some(code), Some(500)),
            Some(code @ "provider_unavailable") => (Some(code), Some(503)),
            Some(code @ "provider_timeout") => (Some(code), Some(504)),
            Some(
                code @ ("oauth_token_expired"
                | "managed_credential_unavailable"
                | "account_verification_required"
                | "account_ineligible"
                | "model_dns_error"
                | "model_tls_error"
                | "model_proxy_error"
                | "model_connection_error"
                | "model_io_timeout"
                | "cli_process_exited"
                | "cli_execution_error"
                | "cli_protocol_error"
                | "native_tool_arguments"
                | "native_tool_declaration"
                | "native_tool_plan"
                | "native_tool_conversation"
                | "native_tool_progress"
                | "native_tool_trajectory"
                | "native_tool_binding"
                | "native_tool_caller_missing"
                | "native_tool_wait_expired"
                | "native_tool_rejected_locally"
                | "native_tool_steer_timeout"
                | "native_tool_steer_failed"
                | "native_tool_steer_unconsumed"
                | "unverified_user_media"
                | "unverified_duplicate_planner"
                | "unverified_planner_source"
                | "unverified_planner_model"
                | "unverified_internal_tool"
                | "unverified_empty_output"
                | "unverified_planner_shape"
                | "ownership_unexpected_user_input"
                | "ownership_steer_source"
                | "ownership_steer_content"
                | "ownership_steer_status"
                | "ownership_after_cancel"),
            ) => (Some(code), None),
            _ => (None, None),
        };
        let provider_http_status = status
            .filter(|&status| report["provider_http_status"].as_u64() == Some(u64::from(status)));
        let cli_error_log = report["cli_error_log"]
            .as_str()
            .map(|value| truncate_utf8_bytes(value.trim(), 8192))
            .filter(|value| !value.is_empty());
        let validation_url = report["validation_url"]
            .as_str()
            .map(str::trim)
            .filter(|value| {
                value.starts_with("https://accounts.google.com/")
                    && value.len() <= 2048
                    && !value.chars().any(char::is_whitespace)
            })
            .map(str::to_owned);
        let diagnostic = AgyTuiDiagnostic {
            prompt_written_ms: report["prompt_written_ms"].as_u64(),
            pty_output_after_write_ms: report["pty_output_after_write_ms"].as_u64(),
            pty_pending_input_bytes: report["pty_pending_input_bytes"].as_u64(),
            cli_process_state: report["cli_process_state"]
                .as_str()
                .filter(|state| matches!(*state, "R" | "S" | "D" | "T" | "t" | "Z" | "X" | "I"))
                .map(str::to_owned),
            cli_input_ms: report["cli_input_ms"].as_u64(),
            native_model_step_ms: report["native_model_step_ms"].as_u64(),
            native_output_ms: report["native_output_ms"].as_u64(),
            error_code: code
                .filter(|_| status.is_none() || provider_http_status.is_some())
                .map(str::to_owned),
            provider_http_status,
            cli_error_log,
            validation_url,
            // 只保留规范阈值，空串表示原厂默认；不合规的私有值不进入诊断。
            auto_compact_override: report["auto_compact_override"]
                .as_str()
                .filter(|value| normalize_agy_auto_compact(value).as_deref() == Some(*value))
                .map(str::to_owned),
            compact_restart: report["compact_restart"]
                .as_bool()
                .filter(|restart| *restart),
            native_tool_arguments_aligned: report["native_tool_arguments_aligned"]
                .as_bool()
                .filter(|aligned| *aligned),
            pre_write_stage: report["pre_write_stage"]
                .as_str()
                .filter(|stage| {
                    matches!(
                        *stage,
                        "spawn_worker"
                            | "wait_ready"
                            | "mcp_list"
                            | "experiments_ready"
                            | "continue_interrupted"
                            | "seed_db"
                            | "seed_wait_ready"
                            | "seed_mcp_list"
                            | "seed_experiments_ready"
                            | "seed_adopted"
                            | "attach_images"
                            | "prompt_write"
                    )
                })
                .map(str::to_owned),
            ready_ms: report["ready_ms"].as_u64(),
            mcp_listed_ms: report["mcp_listed_ms"].as_u64(),
            experiments_ready_ms: report["experiments_ready_ms"].as_u64(),
            experiments_wait_timeout: report["experiments_wait_timeout"]
                .as_bool()
                .filter(|timed_out| *timed_out),
            history_seed_ms: report["history_seed_ms"].as_u64(),
            history_seed_reason: report["history_seed_reason"]
                .as_str()
                .filter(|reason| {
                    report["history_seed_ms"].is_u64()
                        && matches!(
                            *reason,
                            "mcp_upgrade"
                                | "parked_tool"
                                | "history_fork"
                                | "auxiliary"
                                | "stop_history"
                                | "external_history"
                        )
                })
                .map(str::to_owned),
            checkpoint_step: report["checkpoint_step"].as_u64(),
            checkpoint_resume: report["checkpoint_resume"]
                .as_str()
                .filter(|kind| {
                    matches!(
                        *kind,
                        "upgrade" | "upgrade_tool" | "parked_tool" | "rollback"
                    )
                })
                .map(str::to_owned),
            tool_park_reason: report["tool_park_reason"]
                .as_str()
                .filter(|reason| {
                    matches!(*reason, "requested" | "hot_wait")
                        && envelope["type"] == "job_finalized"
                        && envelope["status"] == "completed"
                        && envelope["history_closed"]["request_id"] == self.record.attempt_id
                })
                .map(str::to_owned),
            seed_ready_ms: report["seed_ready_ms"].as_u64(),
            seed_mcp_listed_ms: report["seed_mcp_listed_ms"].as_u64(),
            images_attached_ms: report["images_attached_ms"].as_u64(),
            attachment_expected: report["attachment_expected"].as_u64(),
            attachment_observed: report["attachment_observed"].as_u64(),
            shadow_fork: report["shadow_fork"]
                .as_str()
                .filter(|mode| matches!(*mode, "exact" | "tail"))
                .map(str::to_owned),
            shadow_clone_ms: report["shadow_clone_ms"].as_u64(),
            shadow_fork_fallback: report["shadow_fork_fallback"]
                .as_str()
                .filter(|reason| matches!(*reason, "db_changed" | "clone_error"))
                .map(str::to_owned),
            tool_output_steered: report["tool_output_steered"]
                .as_bool()
                .filter(|steered| *steered),
            tool_steer_chunks: report["tool_steer_chunks"]
                .as_u64()
                .filter(|&count| count > 0),
            tool_steer_fallback: report["tool_steer_fallback"]
                .as_str()
                .filter(|reason| {
                    matches!(
                        *reason,
                        "chunks_rejected"
                            | "budget_exceeded"
                            | "unnormalizable"
                            | "ready_timeout"
                            | "paste_timeout"
                    )
                })
                .map(str::to_owned),
        };
        let context = self.record.context.as_mut().expect("AGY固定上下文");
        if diagnostic == AgyTuiDiagnostic::default() || context.agy_tui_diagnostic.is_some() {
            return false;
        }
        context.agy_tui_diagnostic = Some(diagnostic.clone());
        if self.finished {
            self.trace.store.agy_tui_diagnostic(
                &self.record.attempt_id,
                self.record.account_id,
                diagnostic,
            );
        } else {
            self.publish();
        }
        true
    }

    /// 保留已认证 TUI 正文或取消回执中的实际执行身份。
    /// @param envelope 原尝试已解析的正文事件或取消回执。@param frame 同一事件解码后的模型帧。@return 无。
    pub(crate) fn tui_execution_identity(&mut self, envelope: &Value, frame: Option<&Value>) {
        let native = &envelope["event"];
        if !self.owns_tui_event(envelope)
            || !matches!(
                native["type"].as_str(),
                Some("gemini_response" | "cancelled")
            )
        {
            return;
        }
        let context = self.record.context.as_mut().expect("AGY固定上下文");
        if let Some(frame) = frame {
            // 先行思考和纯用量帧均不能证明本轮已经交付正文。只采用原尝试与原修订的模型帧。
            for candidate in frame["candidates"].as_array().into_iter().flatten() {
                self.reported_finish_reason |= candidate["finishReason"]
                    .as_str()
                    .is_some_and(|reason| !reason.is_empty());
                self.tui_visible_content |=
                    candidate["content"]["parts"]
                        .as_array()
                        .is_some_and(|parts| {
                            parts.iter().any(|part| {
                                (part["thought"] != true
                                    && part["text"].as_str().is_some_and(|text| !text.is_empty()))
                                    || part["functionCall"].is_object()
                            })
                        });
            }
        }
        let mut changed = false;
        if context.environment_id.is_none()
            && let Some(id) = uuid(envelope["environment_id"].as_str())
        {
            context.environment_id = Some(id);
            context.environment_generation = envelope["environment_generation"].as_u64();
            changed = true;
        }
        if context.worker_id.is_none()
            && let Some(id) = uuid(native["worker_id"].as_str())
        {
            context.worker_id = Some(id);
            changed = true;
        }
        if context.conversation_id.is_none()
            && let Some(id) = uuid(native["native_cascade_id"].as_str())
        {
            context.conversation_id = Some(id);
            changed = true;
        }
        if changed {
            // 收尾期间只补原尝试身份；冻结的终态和模型观察仍由原路径持久化。
            self.publish();
        }
    }

    /// 接收已核对归属的控制事件白名单。@param native 原生事件。@param envelope 监督器身份。@return 无。
    pub(crate) fn native(&mut self, native: &Value, envelope: &Value) {
        if let Some(status) = native["capture_status"]
            .as_str()
            .filter(|v| matches!(*v, "queued" | "saved" | "disabled" | "dropped" | "failed"))
        {
            self.capture_status(status);
        }
        if self.finished {
            return;
        }
        match native["type"].as_str() {
            Some("request_prepared") => {
                if let Ok(runtime) =
                    serde_json::from_value::<NativeRuntimeObservation>(native["runtime"].clone())
                {
                    if runtime.is_valid()
                        && native["worker_id"].as_str() == Some(runtime.worker_id.as_str())
                        && native["generation"].as_str() == runtime.kernel_generation.as_deref()
                    {
                        if let Some(digest) = envelope["source_sha256"].as_str()
                            && let Some(version) = source_version(digest)
                            && let Some(context) = self.record.context.as_mut()
                        {
                            context.kernel = Some("agy".into());
                            context.agy_protocol_version = Some(1);
                            context.kernel_version = Some(version.into());
                            context.source_sha256 = Some(digest.into());
                            self.record.profile_version = version.into();
                        }
                        self.record.runtime = Some(runtime);
                        self.publish();
                    }
                }
                return;
            }
            Some("model_start") => {
                if self.model_started_ms.is_none() {
                    self.model_started_ms = Some(self.elapsed());
                    if let Some(request) = &self.scheduling {
                        request.submitted(self.record.account_id);
                    }
                }
                // 源错误可能先于 completed 收口。仅用本次已就绪进程的同代观察补记会话。
                if envelope["request_id"].as_str() == Some(self.record.attempt_id.as_str())
                    && envelope["account_id"].as_i64() == Some(self.record.account_id)
                    && native["request_id"].as_str() == Some(self.record.attempt_id.as_str())
                    && self
                        .record
                        .execution_location
                        .as_ref()
                        .is_none_or(|location| {
                            envelope["environment_id"].as_str()
                                == Some(location.environment_id.as_str())
                                && envelope["environment_generation"].as_u64()
                                    == Some(location.generation)
                        })
                    && self.record.runtime.as_ref().is_some_and(|runtime| {
                        native["worker_id"].as_str() == Some(runtime.worker_id.as_str())
                            && runtime
                                .kernel_generation
                                .as_deref()
                                .is_some_and(|generation| {
                                    native["generation"].as_str() == Some(generation)
                                        && native["data"]["generation"].as_str() == Some(generation)
                                })
                    })
                    && let Some(id) =
                        uuid(native["data"]["native_context"]["ConversationID"].as_str())
                    && let Some(context) = self.record.context.as_mut()
                    && context.conversation_id.is_none()
                {
                    context.conversation_id = Some(id);
                    self.publish();
                }
                return;
            }
            _ => {}
        }
        if !matches!(
            native["type"].as_str(),
            Some(
                "request_accepted"
                    | "completed"
                    | "error"
                    | "cancelled"
                    | "tool_turn_finalized"
                    | "capture_status"
            )
        ) {
            return;
        }
        let tui_failure = native["code"].as_str().filter(|code| {
            native["type"] == "error"
                && matches!(
                    *code,
                    "agy_tui_unverified_answer"
                        | "agy_tui_native_tool_mismatch"
                        | "agy_tui_stream_mismatch"
                        | "agy_tui_turn_ownership_changed"
                        | "agy_tui_native_error"
                        | "agy_tui_process_ended"
                        | "agy_tui_start_failed"
                        | "agy_tui_execution_failed"
                        | "request_deadline_exceeded"
                )
                && self.owns_tui_event(envelope)
        });
        if let Some(code) = tui_failure {
            // 受信控制码填补失败归因。模型返回的分类在收口时仍有优先权。
            self.record.error_type.get_or_insert_with(|| code.into());
        }
        let context = self.record.context.as_mut().expect("AGY固定上下文");
        if context.kernel.as_deref() == Some("agy_tui")
            && let Some(model) = label(native["cli_model"].as_str())
        {
            context.submitted_model = Some(model);
        }
        context.environment_id = uuid(envelope["environment_id"].as_str());
        context.environment_generation = envelope["environment_generation"].as_u64();
        context.worker_id = uuid(native["worker_id"].as_str());
        context.worker_generation = uuid(native["generation"].as_str());
        if let Some(id) = uuid(native["native_cascade_id"].as_str()) {
            context.conversation_id = Some(id);
        }
        if let Some(id) = uuid(native["native_trajectory_id"].as_str()) {
            context.trajectory_id = Some(id);
        }
        if let Some(calls) = native["native_model_calls"].as_u64() {
            context.native_model_calls = Some(calls);
        }
        if let Some(status) = native["observed_control_http_status"]
            .as_u64()
            .filter(|status| (100..=599).contains(status))
        {
            context.observed_control_http_status = Some(status as u16);
        }
        if native["control_error_detail"] == "unexpected_eof" {
            context.control_error_detail = Some("unexpected_eof".into());
        }
        if let Some(detail) = native["tool_protocol_detail"].as_str().filter(|detail| {
            matches!(
                *detail,
                "planner_identity"
                    | "mcp_callback_rejected"
                    | "invalid_native_tool_step"
                    | "mcp_callback_missing"
            )
        }) {
            context.control_error_detail = Some(detail.into());
        }
        if let Some(ended) = native["native_receive_ended"].as_bool() {
            context.native_receive_ended = Some(ended);
        }
        if let Some(terminal) = native["native_source_terminal"].as_bool() {
            context.native_source_terminal = Some(terminal);
        }
        let control_code = match native["type"].as_str() {
            Some("completed") => native["control_error_code"].as_str(),
            Some("error" | "cancelled" | "tool_turn_finalized") => native["code"].as_str(),
            _ => None,
        }
        .filter(|code| {
            matches!(
                *code,
                "cancelled"
                    | "cancel_timeout"
                    | "native_request_failed"
                    | "native_transport_error"
                    | "native_control_timeout"
                    | "native_not_idle"
                    | "native_process_exited"
                    | "native_protocol_error"
                    | "native_stream_incomplete"
                    | "native_delivery_error"
                    | "native_start_rejected"
                    | "tool_protocol_error"
                    | "native_tool_yield_timeout"
                    | "native_tool_yield_failed"
                    | "ambiguous_parallel_function_calls"
                    | "native_tool_frame_identity"
                    | "invalid_native_tool_id"
                    | "unsupported_gemini_candidate_count"
                    | "invalid_native_gemini_parts"
                    | "native_safety_endpoint_rejected"
                    | "native_safety_egress_unobserved"
                    | "kernel_internal_error"
            )
        })
        .or(tui_failure);
        if let Some(code) = control_code {
            context.control_error_code = Some(code.into());
            context.control_recovery = native["control_recovery"]
                .as_str()
                .filter(|reason| {
                    matches!(
                        *reason,
                        "kept"
                            | "ineligible_error"
                            | "unsupported_protocol"
                            | "cancelled"
                            | "compatibility_error"
                            | "model_call_count"
                            | "missing_model_eof"
                            | "model_error"
                            | "tool_pending"
                            | "source_error"
                            | "missing_stop"
                            | "missing_text"
                            | "missing_usage"
                            | "delivery_error"
                            | "model_http_status"
                            | "observer_before_eof"
                    )
                })
                .map(str::to_owned);
        }
        let report = &native["system_prompt_policy"];
        if self.policy.matches_report(report)
            && let Some(policy) = context.system_prompt_policy.as_mut()
        {
            // 只补齐受信内核回执，保留准入时的账号设置和本次组装事实。
            policy.rule_sha256 = report["rule_sha256"].as_str().map(str::to_owned);
            policy.source = report["source"].as_str().map(str::to_owned);
            policy.changed = report["changed"].as_bool();
            policy.replaced_codepoints = report["replaced_codepoints"].as_u64();
            policy.system_codepoints = report["system_codepoints"].as_u64();
            policy.client_extension_checkpoint = self
                .policy
                .client_extension_offset
                .and_then(|_| report["client_extension_checkpoint"].as_bool());
            policy.progress_prompt_applied = self.policy.progress_prompt.and_then(|_| {
                report["progress_prompt_applied"]
                    .as_str()
                    .map(str::to_owned)
            });
            policy.subagent_prompt_applied = self.policy.subagent_prompt.and_then(|_| {
                report["subagent_prompt_applied"]
                    .as_str()
                    .map(str::to_owned)
            });
        }
        self.publish();
    }

    /// 记录首个经归属校验的 Messages 工具开始事件。@return 无。
    pub(crate) fn tool_start(&mut self) {
        if !self.finished && self.record.first_output_ms.is_none() {
            self.record.first_output_ms = Some(self.elapsed());
            self.publish();
        }
    }

    /// 记录受信 V2 事件的首次到达时间。@param stage 已核验的阶段。@return 无。
    pub(crate) fn agy_tui_progress(&mut self, stage: &str) {
        let elapsed = self.elapsed();
        let context = self.record.context.as_mut().expect("AGY固定上下文");
        if stage == "public_output" && context.kernel.as_deref() != Some("agy_tui") {
            return;
        }
        let timing = context.agy_tui_timing.get_or_insert_default();
        let time = match stage {
            "worker_acquired" => &mut timing.worker_acquired_ms,
            "prompt_write" => &mut timing.prompt_write_ms,
            "tool_results_delivered" => &mut timing.tool_results_delivered_ms,
            "late_output" => &mut timing.late_output_ms,
            "public_output" => &mut timing.public_output_ms,
            _ => return,
        };
        if time.is_none() {
            *time = Some(elapsed);
            self.publish();
        }
    }

    /// 记录工具续轮的实际恢复序号。@param attempt 已进入发送边界的恢复次数。@return 无。
    pub(crate) fn agy_tui_recovery(&mut self, attempt: u8) {
        self.record
            .context
            .as_mut()
            .unwrap()
            .agy_tui_timing
            .get_or_insert_default()
            .recovery_attempts = Some(attempt);
        self.publish();
    }

    /// 观察源帧，累计计数取最大值并保留未知。@param frame 已解析Gemini帧。
    /// @param archive_output TUI 原生档案的输出合计。@return 无。
    pub(crate) fn frame(&mut self, frame: &Value, archive_output: Option<u64>) {
        if self.finished {
            return;
        }
        let first_output = self.record.first_output_ms;
        let terminal = self.source_terminal;
        if frame.get("error").is_some() {
            self.source_error = true;
            self.record.error_type = Some("gemini_source_error".into());
        }
        for candidate in frame["candidates"].as_array().into_iter().flatten() {
            if let Some(reason) = candidate["finishReason"].as_str().filter(|r| {
                matches!(
                    *r,
                    "STOP"
                        | "MAX_TOKENS"
                        | "SAFETY"
                        | "RECITATION"
                        | "OTHER"
                        | "BLOCKLIST"
                        | "PROHIBITED_CONTENT"
                        | "SPII"
                        | "MALFORMED_FUNCTION_CALL"
                        | "UNEXPECTED_TOOL_CALL"
                        | "TOO_MANY_TOOL_CALLS"
                )
            }) {
                self.source_terminal = true;
                self.record.stop_reason = Some(reason.into());
            }
            let output = candidate["content"]["parts"]
                .as_array()
                .is_some_and(|parts| {
                    parts.iter().any(|p| {
                        p["text"].as_str().is_some_and(|t| !t.is_empty())
                            || p.get("functionCall").is_some()
                    })
                });
            if output && self.record.first_output_ms.is_none() {
                self.record.first_output_ms = Some(self.elapsed());
            }
        }
        if frame
            .pointer("/promptFeedback/blockReason")
            .and_then(Value::as_str)
            .is_some_and(|r| matches!(r, "SAFETY" | "OTHER" | "BLOCKLIST" | "PROHIBITED_CONTENT"))
        {
            self.source_terminal = true;
        }
        if let Some(version) = label(frame["modelVersion"].as_str()) {
            self.record.response_model = Some(version.clone());
            self.record.context.as_mut().unwrap().response_model_version = Some(version);
        }
        if let Some(output) = archive_output {
            let previous = self.record.tokens.output_tokens.unwrap_or(0);
            self.record.tokens.output_tokens = Some(previous.max(output));
        }
        if let Some(usage) = frame["usageMetadata"].as_object() {
            for (key, target) in [
                ("promptTokenCount", &mut self.record.tokens.input_tokens),
                (
                    "candidatesTokenCount",
                    &mut self.record.tokens.output_tokens,
                ),
                (
                    "cachedContentTokenCount",
                    &mut self.record.tokens.cache_read_tokens,
                ),
            ] {
                if let Some(value) = usage.get(key).and_then(Value::as_u64) {
                    *target = Some(target.unwrap_or(0).max(value));
                }
            }
            let (raw, complete) = usage_metadata(usage);
            let context = self.record.context.as_mut().unwrap();
            let previous = context.usage.as_ref();
            let maximum =
                |key: &str, old: Option<u64>| match (usage.get(key).and_then(Value::as_u64), old) {
                    (Some(a), Some(b)) => Some(a.max(b)),
                    (a, b) => a.or(b),
                };
            let total = maximum("totalTokenCount", previous.and_then(|u| u.total_tokens));
            let thoughts = maximum(
                "thoughtsTokenCount",
                previous.and_then(|u| u.thoughts_tokens),
            );
            context.usage = Some(GeminiDiagnosticUsage {
                source: "gemini_usage_metadata".into(),
                usage_metadata: raw,
                total_tokens: total,
                thoughts_tokens: thoughts,
                complete,
            });
        }
        // 文本分块不产生新摘要事实，减少队列压力以保留终态写入容量。
        if first_output != self.record.first_output_ms
            || terminal != self.source_terminal
            || frame.get("usageMetadata").is_some()
            || archive_output.is_some()
            || frame.get("error").is_some()
        {
            self.publish();
        }
    }

    /// 登记已验证的跨HTTP前驱。@param root 原HTTP根。@param attempt 原尝试。@return 无。
    pub(crate) fn continuation(&mut self, root: &str, attempt: &str) {
        self.record.context.as_mut().unwrap().tool_turn = Some(ToolTurnDiagnostic {
            continuation_of_request_id: uuid(Some(root)),
            previous_attempt_id: uuid(Some(attempt)),
            state: "continuation".into(),
            observed_at: now(),
            call_hashes: vec![],
        });
        self.publish();
    }

    /// 保存本次续轮路径，后续工具批次使用自己的策略。
    /// @param mode 配置策略。@param history 本次使用历史。@param reason 固定切换原因。@return 无返回值。
    pub(crate) fn continuation_path(
        &mut self,
        mode: AgyToolContinuationMode,
        history: bool,
        reason: Option<&'static str>,
    ) {
        let context = self.record.context.as_mut().expect("AGY固定上下文");
        if context.tool_continuation_path.is_none() {
            context.tool_continuation_mode = Some(mode.as_str().into());
            context.tool_continuation_path = Some(if history { "history" } else { "claim" }.into());
            context.tool_continuation_reason = reason.map(str::to_owned);
            self.publish();
        }
    }

    /// 记录切入 `tui_history_fork` 时的脱敏结构化差异原因（仅首次写入生效）。
    /// @param detail 受控分叉诊断元数据。@return 无返回值。
    pub(crate) fn history_fork_detail(&mut self, detail: HistoryForkDiagnostic) {
        let context = self.record.context.as_mut().expect("AGY固定上下文");
        if context.history_fork_detail.is_none() {
            context.history_fork_detail = Some(detail);
            self.publish();
        }
    }

    /// 记录本次采集状态。@param status 受控采集结果。@return 无。
    pub(crate) fn capture_status(&mut self, status: &str) {
        if self.finished {
            self.trace.store.capture_status(
                &self.record.attempt_id,
                self.record.account_id,
                status,
            );
        } else {
            self.record.capture_status = Some(status.into());
            self.publish();
        }
    }

    /// 原认证尝试终结后标记下一真实提交的恢复原因。@return 无。
    pub(crate) fn recovery(&mut self) {
        self.finish("upstream_error", Some("upstream_body"));
        self.trace.lock().next_retry = Some("oauth_recovery");
    }

    /// 源与控制终态完成一次模型尝试，工具等待另持状态。@param pending 是否等待真实工具。@param calls 源函数调用。@return 无。
    pub(crate) fn completed(&mut self, pending: bool, calls: &[Value]) {
        if pending {
            let mut turn = self
                .record
                .context
                .as_mut()
                .unwrap()
                .tool_turn
                .take()
                .unwrap_or_default();
            turn.state = "waiting".into();
            turn.observed_at = now();
            turn.call_hashes = calls
                .iter()
                .take(64)
                .map(|c| {
                    identity_hash(
                        self.record.account_id,
                        "tool",
                        c["id"].as_str().unwrap_or_default(),
                    )
                })
                .collect();
            self.record.context.as_mut().unwrap().tool_turn = Some(turn);
        }
        let success = self.source_terminal && !self.source_error;
        self.finish(
            if success { "success" } else { "incomplete" },
            if success {
                None
            } else {
                Some("native_control")
            },
        );
    }

    /// 记录工具自身结果，物理控制状态继续等待作业回执。@param status 实际工具终态。@return 无。
    pub(crate) fn tool_finalized(&mut self, status: &str) {
        if let Some(mut turn) = self
            .record
            .context
            .as_ref()
            .and_then(|c| c.tool_turn.clone())
            .filter(|t| t.state == "waiting")
        {
            turn.state = match status {
                "completed" => "completed",
                "cancelled" => "cancelled",
                _ => "error",
            }
            .into();
            turn.observed_at = now();
            self.record.context.as_mut().unwrap().tool_turn = Some(turn.clone());
            self.trace
                .store
                .tool_turn(&self.record.attempt_id, self.record.account_id, turn);
        }
    }

    /// 仅由实际job_finalized回执登记物理收口。@param status 实际控制终态。@return 无。
    pub(crate) fn finalized(&mut self, status: &str) {
        self.finalized_with_tui_receipt(status, None);
    }

    /// 持久化同一原作业的物理收口及本轮回执核验结果。
    /// @param status 作业终态。@param revision 已交付的 TUI 轮次与收口回执共同核验的修订。@return 无。
    pub(crate) fn finalized_with_tui_receipt(&mut self, status: &str, revision: Option<&str>) {
        let status = match status {
            "completed" => "completed",
            "cancelled" => "cancelled",
            _ => "error",
        };
        self.tool_finalized(status);
        if !self.finished {
            self.finish("incomplete", Some("native_control"));
        }
        self.trace.store.control_state(
            &self.record.attempt_id,
            self.record.account_id,
            status,
            &now(),
            revision.is_some_and(|revision| {
                self.record
                    .context
                    .as_ref()
                    .and_then(|ctx| ctx.agy_adapter_revision.as_deref())
                    == Some(revision)
            }) && self.tui_visible_content
                && !self.reported_finish_reason
                && !self.source_error,
        );
    }

    /// 仅记录已核验的分叉前拒绝短码，避免把恢复尝试的用量归给原尝试。
    /// @param code 监督器预检码。@return 无。
    pub(crate) fn history_fork_rejected(&mut self, code: &str) {
        if tui_history_conflict(code)
            || matches!(
                code,
                "agy_tui_session_busy"
                    | "agy_tui_tool_parking"
                    | "agy_tui_session_uncertain"
                    | "agy_tui_turn_cancelled"
                    | "invalid_access_snapshot"
            )
        {
            self.record.error_type = Some(code.to_owned());
            if let Some(context) = self.record.context.as_mut() {
                context.native_model_calls = Some(0);
                context.input_rejection_reason = Some(code.to_owned());
            }
        }
        self.finish("local_rejected", Some("agy_tui_session"));
    }

    /// 记录模型提交前的受控输入拒绝。@param error 已投影的错误。@return 无。
    pub(crate) fn input_rejected(&mut self, error: &AppError) {
        self.record_input_rejection(error, true);
    }

    /// 记录等待换代的原尝试，后续尝试独立登记。@param error 已核对的提交前拒绝。@return 无。
    pub(crate) fn agy_tool_credential_retry(&mut self, error: &AppError) {
        self.record_input_rejection(error, false);
        self.trace.lock().next_retry = Some("agy_tool_credential_generation");
    }

    fn record_input_rejection(&mut self, error: &AppError, save_ingress: bool) {
        if let (AppError::AgyInput { reason, field, .. }, Some(context)) =
            (error, self.record.context.as_mut())
        {
            self.record.error_type = Some((*reason).into());
            context.input_rejection_reason = Some((*reason).into());
            context.input_rejection_field = field.clone();
            context.native_model_calls = Some(0);
            // 账号侧确认内容采集后，才允许网关持久化该次完整入口。
            if save_ingress && matches!(
                self.record.capture_status.as_deref(),
                Some("queued" | "saved")
            ) {
                self.trace.save_rejected_ingress(
                    &mut self.trace.lock(),
                    Some((*reason).into()),
                    true,
                );
            }
        }
        self.finish("local_rejected", Some("native_input"));
    }

    /// 保存已核实的上游额度或限流标记。@return 无。
    pub(crate) fn upstream_quota(&mut self) {
        if !self.finished {
            self.record.error_type = Some("RESOURCE_EXHAUSTED".into());
            self.finish("upstream_error", Some("upstream_model"));
        }
    }

    /// 保存模型实际返回的状态和协议分类。@param status 模型错误码。@param canonical 公开分类。@return 无。
    pub(crate) fn provider_failed(&mut self, status: u16, canonical: &str) {
        if !self.finished {
            self.record.status_code = Some(status);
            self.record.error_type = Some(canonical.into());
            self.finish("upstream_error", Some("upstream_model"));
        }
    }

    /// 将控制错误记为实际尝试状态。@param status 已核对的控制 HTTP 状态。@param cancelled 是否取消。@return 无。
    pub(crate) fn control_failed(&mut self, status: Option<u16>, cancelled: bool) {
        if self.finished {
            return;
        }
        if let Some(status) = status {
            self.record.status_code = Some(status);
        }
        let outcome = if cancelled {
            "cancelled"
        } else {
            "upstream_error"
        };
        self.finish(outcome, Some("native_control"));
    }

    /// 终结异常尝试，重复终结保持首次结果。@param outcome 受控结果。@param stage 实际阶段。@return 无。
    pub(crate) fn finish(&mut self, outcome: &str, stage: Option<&str>) {
        if self.finished {
            return;
        }
        self.finished = true;
        self.record.outcome = outcome.into();
        self.record.error_stage = stage.map(str::to_owned);
        self.record.finished_at = Some(now());
        self.record.duration_ms = Some(self.elapsed());
        self.record.partial = !self.source_terminal
            || self.source_error
            || self
                .record
                .context
                .as_ref()
                .and_then(|c| c.usage.as_ref())
                .is_none_or(|u| !u.complete);
        if let (Some(request), Some(model_started)) =
            (self.scheduling.as_ref(), self.model_started_ms)
        {
            // 预算不足是请求自己的终止原因。进程准备时间也不计入模型首输出样本。
            if self.record.error_type.as_deref() == Some("RESOURCE_EXHAUSTED") {
                request.capacity_rejected(self.record.account_id);
            } else if self.record.stop_reason.as_deref() != Some("MAX_TOKENS")
                || outcome == "success"
            {
                request.finish_observed_attempt(
                    self.record.account_id,
                    None,
                    outcome,
                    self.record.error_type.as_deref(),
                    self.record
                        .first_output_ms
                        .and_then(|ms| ms.checked_sub(model_started)),
                    self.record
                        .duration_ms
                        .and_then(|ms| ms.checked_sub(model_started)),
                );
            }
        }
        let mut state = self.trace.lock();
        if state
            .last_attempt
            .as_ref()
            .is_none_or(|(ordinal, _, _)| *ordinal <= self.record.ordinal)
        {
            state.last_attempt = Some((
                self.record.ordinal,
                self.record.outcome.clone(),
                self.record.error_stage.clone(),
            ));
        }
        drop(state);
        self.publish();
    }

    /// 将本次可核验的原生模型终态反馈给选号器。@param request 当前调度租约。@return 无。
    pub(crate) fn track_scheduling(&mut self, request: SchedulingRequest) {
        self.scheduling = Some(request);
    }

    fn elapsed(&self) -> u64 {
        self.started.elapsed().as_millis().min(u64::MAX as u128) as u64
    }
    fn publish(&self) {
        self.trace.emit(Some(self.record.clone()));
    }
}

impl Drop for AgyAttemptTrace {
    /// 观察路径提前结束时保留不完整结果。@return 无。
    fn drop(&mut self) {
        self.finish(
            if self.source_error {
                "upstream_error"
            } else {
                "incomplete"
            },
            Some("native_control"),
        );
    }
}

fn uuid(value: Option<&str>) -> Option<String> {
    value
        .and_then(|v| Uuid::parse_str(v).ok())
        .map(|id| id.to_string())
}
fn label(value: Option<&str>) -> Option<String> {
    value
        .filter(|v| {
            v.len() <= 128
                && !v.starts_with("sk-")
                && v.bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))
        })
        .map(str::to_owned)
}

fn usage_metadata(raw: &Map<String, Value>) -> (Value, bool) {
    let mut result = Map::new();
    let mut complete = [
        "promptTokenCount",
        "candidatesTokenCount",
        "totalTokenCount",
    ]
    .iter()
    .all(|key| raw.get(*key).and_then(Value::as_u64).is_some());
    for (name, value) in raw.iter().take(32) {
        if label(Some(name)).is_none() {
            complete = false;
            continue;
        }
        if value.as_u64().is_some() {
            result.insert(name.clone(), value.clone());
        } else if let Some(rows) = value.as_array() {
            let mut items = vec![];
            for row in rows.iter().take(32) {
                let modality = row["modality"]
                    .as_str()
                    .filter(|v| matches!(*v, "TEXT" | "IMAGE" | "VIDEO" | "AUDIO" | "DOCUMENT"));
                if let (Some(modality), Some(count)) = (modality, row["tokenCount"].as_u64()) {
                    items.push(json!({"modality":modality,"tokenCount":count}));
                } else {
                    complete = false;
                }
            }
            complete &= rows.len() <= 32;
            result.insert(name.clone(), Value::Array(items));
        } else {
            complete = false;
        }
    }
    complete &= raw.len() <= 32;
    let value = Value::Object(result);
    if value.to_string().len() > 4096 {
        (Value::Null, false)
    } else {
        (value, complete)
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use axum::body::{Body, to_bytes};
    use axum::response::Response;
    use serde_json::{Value, json};
    use sqlx::any::AnyPoolOptions;
    use uuid::Uuid;

    use super::{AgyAttemptTrace, tui_error_code, usage_metadata};
    use crate::model::account::Account;
    use crate::model::request_diagnostics::ExecutionLocation;
    use crate::service::agy_contract::{AGY_CANDIDATE_SHA256, AgyModelId, AgySystemPromptPolicy};
    use crate::service::diagnostics::{RequestTraceGuard, TraceContext};
    use crate::store::db::migrate;
    use crate::store::diagnostics_store::DiagnosticsStore;

    /// 建立真实SQLite诊断和合成提交。@return 观察器、存储与HTTP根。
    async fn fixture() -> (AgyAttemptTrace, Arc<DiagnosticsStore>, TraceContext) {
        fixture_protocol(Some("gemini")).await
    }

    /// 按根协议建立独立诊断。@param protocol 已冻结的实际入口或未知值。@return 观察器、存储与HTTP根。
    async fn fixture_protocol(
        protocol: Option<&str>,
    ) -> (AgyAttemptTrace, Arc<DiagnosticsStore>, TraceContext) {
        sqlx::any::install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        let store = Arc::new(DiagnosticsStore::new(pool));
        let trace = TraceContext::for_protocol(store.clone(), "antigravity", "gemini");
        trace.lock().request.context.as_mut().unwrap().entry_protocol = protocol.map(str::to_owned);
        let account: Account = serde_json::from_value(json!({
            "id":7,"name":"合成测试","email":"fixture@example.invalid","status":"active","device_id":"synthetic-device",
            "canonical_env":{},"canonical_prompt_env":{},"canonical_process":{},"billing_mode":"strip",
            "created_at":"2026-11-18T00:00:00Z","updated_at":"2026-11-18T00:00:00Z"
        })).unwrap();
        let policy = AgySystemPromptPolicy::default();
        let observer = AgyAttemptTrace::begin(
            Some(&trace),
            &account,
            "claude-sonnet",
            &AgyModelId::Name("MODEL_SYNTHETIC".into()),
            Some(ExecutionLocation {
                node_key: "local".into(),
                environment_id: "synthetic-agy".into(),
                generation: 3,
                assignment_revision: None,
            }),
            1,
            &policy,
            &Uuid::new_v4().to_string(),
            &json!({}),
            false,
        )
        .unwrap();
        (observer, store, trace)
    }

    /// 尝试冻结根的入口协议，后续根更新与缺省值各保持自身归属。@return 无。
    #[tokio::test]
    async fn attempt_protocol_is_frozen_from_the_root() {
        for protocol in [Some("gemini"), Some("anthropic_messages"), None] {
            let (mut observer, store, trace) = fixture_protocol(protocol).await;
            let later = if protocol == Some("gemini") {
                "anthropic_messages"
            } else {
                "gemini"
            };
            trace
                .lock()
                .request
                .context
                .as_mut()
                .unwrap()
                .entry_protocol = Some(later.into());
            observer.finish("upstream_error", Some("native_execution"));
            store.flush().await.unwrap();
            let detail = store.detail(&observer.record.request_id).await.unwrap();
            assert_eq!(
                detail.attempts[0]
                    .context
                    .as_ref()
                    .unwrap()
                    .entry_protocol
                    .as_deref(),
                protocol
            );
        }
    }

    /// Messages 源错提前收口时，同时保留实际协议和同尝试的原生会话。@return 无。
    #[tokio::test]
    async fn messages_source_error_keeps_protocol_and_verified_conversation() {
        let (mut observer, store, _) = fixture_protocol(Some("anthropic_messages")).await;
        let (event, envelope) = prepared_model_start(&mut observer);
        observer.native(&event, &envelope);
        observer.frame(&json!({"error": {"code": 400, "status": "INVALID_ARGUMENT"}}), None);
        observer.finish("upstream_error", Some("native_execution"));
        store.flush().await.unwrap();
        let detail = store.detail(&observer.record.request_id).await.unwrap();
        let attempt = &detail.attempts[0];
        let context = attempt.context.as_ref().unwrap();
        assert_eq!(
            context.entry_protocol.as_deref(),
            Some("anthropic_messages")
        );
        assert_eq!(
            context.conversation_id.as_deref(),
            event["data"]["native_context"]["ConversationID"].as_str()
        );
        assert_eq!(attempt.outcome, "upstream_error");
        assert!(attempt.partial);
    }

    /// 建立同尝试的已就绪进程及原生模型观察。@param observer 当前诊断。@return 模型事件与监督器信封。
    fn prepared_model_start(observer: &mut AgyAttemptTrace) -> (Value, Value) {
        let worker = Uuid::new_v4().to_string();
        let generation = Uuid::new_v4().to_string();
        let envelope = json!({
            "request_id": observer.record.attempt_id, "account_id": observer.record.account_id,
            "environment_id": "synthetic-agy", "environment_generation": 3
        });
        observer.native(
            &json!({
                "type": "request_accepted", "request_id": observer.record.attempt_id,
                "worker_id": worker, "generation": generation
            }),
            &envelope,
        );
        observer.native(
            &json!({
                "type": "request_prepared", "worker_id": worker, "generation": generation,
                "runtime": {"worker_id": worker, "worker_pid": 12, "kernel_generation": generation,
                    "warm_hit": false, "preparation_wait_ms": 2, "checkout_ms": 310,
                    "worker_start_ms": 300, "prepared_ms": 330}
            }),
            &envelope,
        );
        (
            json!({
                "type": "model_start", "request_id": observer.record.attempt_id,
                "worker_id": worker, "generation": generation,
                "data": {"event": "model_start", "generation": generation, "request_id": "r-1", "call_id": "r-1.1",
                    "native_context": {"ConversationID": Uuid::new_v4().to_string(), "RequestID": "",
                        "RequestType": "agent", "Model": 1036, "Messages": 1, "Tools": 0}}
            }),
            envelope,
        )
    }

    /// 源错误先于控制终态时，会话已按本次原生观察写入SQLite。@return 无。
    #[tokio::test]
    async fn model_start_persists_conversation_before_source_error() {
        let (mut observer, store, _) = fixture().await;
        let (event, envelope) = prepared_model_start(&mut observer);
        let id = event["data"]["native_context"]["ConversationID"]
            .as_str()
            .unwrap();
        observer.native(&event, &envelope);
        store.flush().await.unwrap();
        let before = store.detail(&observer.record.request_id).await.unwrap();
        assert_eq!(
            before.attempts[0]
                .context
                .as_ref()
                .unwrap()
                .conversation_id
                .as_deref(),
            Some(id)
        );
        assert_eq!(before.attempts[0].outcome, "in_progress");
        observer.frame(&json!({"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "私有错误正文"}}), None);
        observer.finish("upstream_error", Some("native_execution"));
        store.flush().await.unwrap();
        let after = store.detail(&observer.record.request_id).await.unwrap();
        let attempt = &after.attempts[0];
        assert_eq!(
            attempt.context.as_ref().unwrap().conversation_id.as_deref(),
            Some(id)
        );
        assert_eq!(attempt.outcome, "upstream_error");
        assert_eq!(attempt.error_type.as_deref(), Some("gemini_source_error"));
        assert!(attempt.partial);
        assert!(attempt.stop_reason.is_none());
        let persisted = serde_json::to_string(&after).unwrap();
        assert!(!persisted.contains("私有错误正文"));
        assert!(!persisted.contains("native_context"));
    }

    /// 异尝试、worker、代次与环境的模型观察均不能污染当前会话。@return 无。
    #[tokio::test]
    async fn model_start_requires_matching_attempt_worker_and_generation() {
        for field in [
            "envelope_attempt",
            "native_attempt",
            "account",
            "worker",
            "generation",
            "observed_generation",
            "environment",
            "environment_generation",
            "unprepared",
            "unknown_generation",
            "missing_id",
            "invalid_id",
        ] {
            let (mut observer, store, _) = fixture().await;
            let (event, envelope) = prepared_model_start(&mut observer);
            let mut wrong_event = event.clone();
            let mut wrong_envelope = envelope.clone();
            let original_runtime = observer.record.runtime.clone();
            match field {
                "envelope_attempt" => {
                    wrong_envelope["request_id"] = json!(Uuid::new_v4().to_string())
                }
                "native_attempt" => wrong_event["request_id"] = json!(Uuid::new_v4().to_string()),
                "account" => wrong_envelope["account_id"] = json!(8),
                "worker" => wrong_event["worker_id"] = json!(Uuid::new_v4().to_string()),
                "generation" => wrong_event["generation"] = json!(Uuid::new_v4().to_string()),
                "observed_generation" => {
                    wrong_event["data"]["generation"] = json!(Uuid::new_v4().to_string())
                }
                "environment" => {
                    wrong_envelope["environment_id"] = json!(Uuid::new_v4().to_string())
                }
                "environment_generation" => wrong_envelope["environment_generation"] = json!(4),
                "unprepared" => observer.record.runtime = None,
                "unknown_generation" => {
                    observer.record.runtime.as_mut().unwrap().kernel_generation = None
                }
                "missing_id" => {
                    wrong_event["data"]["native_context"]["ConversationID"] =
                        serde_json::Value::Null
                }
                "invalid_id" => {
                    wrong_event["data"]["native_context"]["ConversationID"] = json!("私有正文")
                }
                _ => unreachable!(),
            }
            observer.native(&wrong_event, &wrong_envelope);
            store.flush().await.unwrap();
            let rejected = store.detail(&observer.record.request_id).await.unwrap();
            assert!(
                rejected.attempts[0]
                    .context
                    .as_ref()
                    .unwrap()
                    .conversation_id
                    .is_none(),
                "{field}"
            );
            observer.record.runtime = original_runtime;
            observer.native(&event, &envelope);
            wrong_event["data"]["native_context"]["ConversationID"] =
                json!(Uuid::new_v4().to_string());
            observer.native(&wrong_event, &wrong_envelope);
            observer.finish("upstream_error", Some("native_execution"));
            store.flush().await.unwrap();
            let final_record = store.detail(&observer.record.request_id).await.unwrap();
            assert_eq!(
                final_record.attempts[0]
                    .context
                    .as_ref()
                    .unwrap()
                    .conversation_id
                    .as_deref(),
                event["data"]["native_context"]["ConversationID"].as_str(),
                "{field}"
            );
        }
    }

    /// 已收口且缺会话的旧记录保持原值，迟到观察不补写。@return 无。
    #[tokio::test]
    async fn model_start_does_not_rewrite_finished_unknown_conversation() {
        let (mut observer, store, _) = fixture().await;
        let (event, envelope) = prepared_model_start(&mut observer);
        observer.finish("upstream_error", Some("native_execution"));
        store.flush().await.unwrap();
        let before = store.detail(&observer.record.request_id).await.unwrap();
        observer.native(&event, &envelope);
        store.flush().await.unwrap();
        let after = store.detail(&observer.record.request_id).await.unwrap();
        assert_eq!(
            serde_json::to_value(&after).unwrap(),
            serde_json::to_value(&before).unwrap()
        );
        assert!(
            after.attempts[0]
                .context
                .as_ref()
                .unwrap()
                .conversation_id
                .is_none()
        );
    }

    /// 保存 AGY 真实恢复观测，兼容版本较旧的执行记录。@return 无。
    #[tokio::test]
    async fn keeps_verified_runtime_start_source() {
        for source in [None, Some("criu_restore"), Some("unverified")] {
            let (mut observer, store, _) = fixture().await;
            let worker = Uuid::new_v4().to_string();
            let generation = Uuid::new_v4().to_string();
            let mut event = json!({
                "type": "request_prepared", "worker_id": worker, "generation": generation,
                "runtime": {"worker_id": worker, "worker_pid": 12, "kernel_generation": generation,
                    "warm_hit": false, "preparation_wait_ms": 2, "checkout_ms": 310,
                    "worker_start_ms": 300, "prepared_ms": 330}
            });
            if let Some(source) = source {
                event["runtime"]["start_source"] = json!(source);
            }
            observer.native(&event, &json!({}));
            observer.finish("success", None);
            store.flush().await.unwrap();
            let detail = store.detail(&observer.record.request_id).await.unwrap();
            let runtime = serde_json::to_value(&detail.attempts[0].runtime).unwrap();
            if source == Some("unverified") {
                assert!(runtime.is_null());
            } else {
                assert_eq!(runtime["worker_pid"], 12);
                assert_eq!(runtime["checkout_ms"], 310);
                assert_eq!(runtime["start_source"].as_str(), source);
            }
        }
    }

    /// 版本归属取本次已就绪进程的回执。@return 无。
    #[tokio::test]
    async fn native_version_requires_a_matching_prepared_worker() {
        for (digest, expected) in [
            ("39816d49d5ab92229952987225c23ea3fed7580699dcb4a444e0388e0ac1ce43", Some("1.5.9")),
            ("f4fd2a6b777d25a19f08a48c6959908fd1fbb3bd63d918d4937ae8f925e59b48", Some("1.5.20")),
            ("unknown", None),
        ] {
            let (mut observer, _, _) = fixture().await;
            assert_eq!(observer.record.profile_version, "history_unknown");
            let worker = Uuid::new_v4().to_string();
            let generation = Uuid::new_v4().to_string();
            let mut event = json!({
                "type": "request_prepared", "worker_id": worker, "generation": generation,
                "runtime": {"worker_id": Uuid::new_v4().to_string(), "worker_pid": 12,
                    "kernel_generation": generation, "warm_hit": false, "preparation_wait_ms": 2,
                    "checkout_ms": 310, "worker_start_ms": 300, "prepared_ms": 330}
            });
            let receipt = json!({"source_sha256": digest});
            observer.native(&event, &receipt);
            assert_eq!(observer.record.profile_version, "history_unknown");
            event["runtime"]["worker_id"] = json!(worker);
            observer.native(&event, &receipt);
            let context = observer.record.context.as_ref().unwrap();
            assert_eq!(context.kernel_version.as_deref(), expected);
            assert_eq!(context.source_sha256.as_deref(), expected.map(|_| digest));
        }
    }

    /// 正文和取消回执各自可保留同尝试身份，晚到回执保持已冻结的诊断。@return 无。
    #[tokio::test]
    async fn tui_identity_uses_only_the_authenticated_attempt() {
        for body_has_identity in [true, false] {
            let (mut observer, store, _) = fixture_protocol(Some("anthropic_messages")).await;
            let environment = Uuid::new_v4();
            let worker = Uuid::new_v4().to_string();
            let conversation = Uuid::new_v4().to_string();
            let revision = "a".repeat(64);
            observer
                .record
                .execution_location
                .as_mut()
                .unwrap()
                .environment_id = environment.simple().to_string();
            let mut receipt = json!({
                "type": "native_event",
                "request_id": observer.record.attempt_id,
                "account_id": observer.record.account_id,
                "environment_id": environment.simple().to_string(),
                "environment_generation": 3,
                "backend": "agy_tui",
                "protocol_version": 2,
                "source_sha256": AGY_CANDIDATE_SHA256,
                "adapter_revision": revision,
                "credential_generation": 1,
                "event": {"type": "gemini_response", "worker_id": worker,
                    "native_cascade_id": conversation, "native_model_calls": 99},
            });
            observer.source(&receipt);
            for (key, value) in [
                ("request_id", json!(Uuid::new_v4().to_string())),
                ("account_id", json!(8)),
                ("environment_id", json!(Uuid::new_v4().to_string())),
                ("environment_generation", json!(4)),
                ("adapter_revision", json!("b".repeat(64))),
                ("credential_generation", json!(2)),
                ("type", json!("rejected")),
            ] {
                let mut different = receipt.clone();
                different[key] = value;
                let frame = json!({"candidates":[{"content":{"parts":[{"text":"其他轮次正文"}]}}]});
                observer.tui_execution_identity(&different, Some(&frame));
                assert!(!observer.tui_visible_content);
            }
            let context = observer.record.context.as_ref().unwrap();
            assert!(context.environment_id.is_none() && context.environment_generation.is_none());
            assert!(context.worker_id.is_none() && context.conversation_id.is_none());
            observer.frame(
                &json!({"candidates":[{"content":{"parts":[{"text":"合成前缀"}]}}]}),
                None,
            );
            if body_has_identity {
                observer.tui_execution_identity(&receipt, None);
            }
            observer.finish("cancelled", Some("downstream_body"));
            store.flush().await.unwrap();
            let before = store.detail(&observer.record.request_id).await.unwrap();
            let old_context = before.attempts[0].context.as_ref().unwrap();
            assert_eq!(old_context.worker_id.is_some(), body_has_identity);
            assert_eq!(old_context.conversation_id.is_some(), body_has_identity);
            receipt["event"]["type"] = json!("cancelled");
            if body_has_identity {
                // 迟到事件有缺失或冲突字段时，保留首个已验证身份。
                receipt["event"]["worker_id"] = json!(Uuid::new_v4().to_string());
                receipt["event"]["native_cascade_id"] = json!(null);
            }
            observer.tui_execution_identity(&receipt, None);
            observer.finalized("cancelled");
            store.flush().await.unwrap();
            let after = store.detail(&observer.record.request_id).await.unwrap();
            let attempt = &after.attempts[0];
            let context = attempt.context.as_ref().unwrap();
            assert_eq!(context.environment_id, Some(environment.to_string()));
            assert_eq!(context.environment_generation, Some(3));
            assert_eq!(context.worker_id, Some(worker));
            assert_eq!(context.conversation_id, Some(conversation));
            assert_eq!(context.control_state.as_deref(), Some("cancelled"));
            assert!(context.native_model_calls.is_none());
            let mut after_summary = serde_json::to_value(attempt).unwrap();
            let before_summary = serde_json::to_value(&before.attempts[0]).unwrap();
            for key in [
                "environment_id",
                "environment_generation",
                "worker_id",
                "conversation_id",
                "control_state",
                "control_observed_at",
            ] {
                after_summary["context"][key] = before_summary["context"][key].clone();
            }
            assert_eq!(after_summary, before_summary);
        }
    }

    /// 公开 503 后补写原作业摘要，保留公开结果和独立的原生作业终态。@return 无。
    #[tokio::test]
    async fn tui_diagnostic_survives_a_finished_http_attempt() {
        let (mut observer, store, trace) = fixture_protocol(Some("anthropic_messages")).await;
        let mut receipt = json!({
            "type": "job_finalized", "status": "cancelled",
            "request_id": observer.record.attempt_id, "account_id": 7,
            "environment_id": "synthetic-agy", "environment_generation": 3,
            "backend": "agy_tui", "protocol_version": 2, "source_sha256": AGY_CANDIDATE_SHA256,
            "adapter_revision": "a".repeat(64), "credential_generation": 1,
            "tui_diagnostic": {
                "prompt_written_ms": 0, "pty_output_after_write_ms": 21,
                "pty_pending_input_bytes": 0, "cli_process_state": "T",
                "error_code": "oauth_token_expired", "provider_http_status": 401,
                "auto_compact_override": "800K", "compact_restart": true,
                "native_tool_arguments_aligned": true,
                "log": "合成私有日志"
            }
        });
        observer.source(&receipt);
        observer.headers(200);
        observer.finish("transport_error", Some("first_output_timeout"));
        let response = RequestTraceGuard::new(trace)
            .wrap(Response::builder().status(503).body(Body::empty()).unwrap());
        to_bytes(response.into_body(), 1024).await.unwrap();
        store.flush().await.unwrap();
        let finished = store.detail(&observer.record.request_id).await.unwrap();
        assert_eq!(finished.request.status_code, Some(503));
        for (key, value) in [
            ("request_id", json!(Uuid::new_v4().to_string())),
            ("account_id", json!(8)),
            ("environment_generation", json!(4)),
            ("credential_generation", json!(2)),
            ("adapter_revision", json!("b".repeat(64))),
        ] {
            let mut different = receipt.clone();
            different[key] = value;
            assert!(!observer.tui_diagnostic(&different));
            assert!(
                observer
                    .record
                    .context
                    .as_ref()
                    .unwrap()
                    .agy_tui_diagnostic
                    .is_none()
            );
        }
        let mut different = receipt.clone();
        different["tui_diagnostic"] = json!({"error_code": "provider_rate_limit", "provider_http_status": 403,
            "pty_pending_input_bytes": -2, "cli_process_state":"合成私有进程状态",
            "auto_compact_override": "800k", "compact_restart": false});
        assert!(!observer.tui_diagnostic(&different));
        assert!(observer.tui_diagnostic(&receipt));
        receipt["tui_diagnostic"]["error_code"] = json!("provider_rate_limit");
        receipt["tui_diagnostic"]["provider_http_status"] = json!(429);
        assert!(!observer.tui_diagnostic(&receipt));
        observer.finalized("cancelled");
        store.flush().await.unwrap();
        let detail = store.detail(&observer.record.request_id).await.unwrap();
        assert_eq!(detail.request.status_code, Some(503));
        assert_eq!(detail.request.finished_at, finished.request.finished_at);
        assert_eq!(
            detail.request.error_stage.as_deref(),
            Some("first_output_timeout")
        );
        let attempt = &detail.attempts[0];
        assert_eq!(attempt.status_code, Some(200));
        let context = attempt.context.as_ref().unwrap();
        assert_eq!(context.control_state.as_deref(), Some("cancelled"));
        let diagnostic = context.agy_tui_diagnostic.as_ref().unwrap();
        assert_eq!(diagnostic.prompt_written_ms, Some(0));
        assert_eq!(diagnostic.pty_output_after_write_ms, Some(21));
        assert_eq!(diagnostic.pty_pending_input_bytes, Some(0));
        assert_eq!(diagnostic.cli_process_state.as_deref(), Some("T"));
        assert!(diagnostic.cli_input_ms.is_none());
        assert_eq!(
            diagnostic.error_code.as_deref(),
            Some("oauth_token_expired")
        );
        assert!(diagnostic.native_output_ms.is_none() && diagnostic.provider_http_status.is_none());
        assert_eq!(diagnostic.auto_compact_override.as_deref(), Some("800K"));
        assert_eq!(diagnostic.compact_restart, Some(true));
        assert_eq!(diagnostic.native_tool_arguments_aligned, Some(true));
        assert!(
            !serde_json::to_string(diagnostic)
                .unwrap()
                .contains("合成私有日志")
        );
    }

    /// 缺少可用凭据的受控码只保留码本身，不附带上游状态。@return 无。
    #[tokio::test]
    async fn tui_diagnostic_keeps_managed_credential_code_without_status() {
        let (mut observer, _store, _trace) = fixture_protocol(Some("anthropic_messages")).await;
        let receipt = json!({
            "type": "job_finalized", "status": "error",
            "request_id": observer.record.attempt_id, "account_id": 7,
            "environment_id": "synthetic-agy", "environment_generation": 3,
            "backend": "agy_tui", "protocol_version": 2, "source_sha256": AGY_CANDIDATE_SHA256,
            "adapter_revision": "a".repeat(64), "credential_generation": 1,
            "tui_diagnostic": {"error_code": "managed_credential_unavailable", "provider_http_status": 401}
        });
        observer.source(&receipt);
        assert!(observer.tui_diagnostic(&receipt));
        let diagnostic = observer
            .record
            .context
            .as_ref()
            .unwrap()
            .agy_tui_diagnostic
            .as_ref()
            .unwrap();
        assert_eq!(
            diagnostic.error_code.as_deref(),
            Some("managed_credential_unavailable")
        );
        assert!(diagnostic.provider_http_status.is_none());
    }

    /// 核对 AGY V2 新增的 9 个固定受控诊断子码均可正常投影到 `error_code`，未知值仍保持为 `None`。@return 无。
    #[tokio::test]
    async fn tui_diagnostic_projects_v2_controlled_subcodes_and_rejects_unknown() {
        let allowed = [
            "native_tool_wait_expired",
            "native_tool_rejected_locally",
            "unverified_user_media",
            "unverified_duplicate_planner",
            "unverified_planner_source",
            "unverified_planner_model",
            "unverified_internal_tool",
            "unverified_empty_output",
            "unverified_planner_shape",
        ];
        for code in allowed {
            let (mut observer, store, _trace) = fixture_protocol(Some("anthropic_messages")).await;
            let receipt = json!({
                "type": "job_finalized",
                "status": "error",
                "request_id": observer.record.attempt_id,
                "account_id": 7,
                "environment_id": "synthetic-agy",
                "environment_generation": 3,
                "backend": "agy_tui",
                "protocol_version": 2,
                "source_sha256": AGY_CANDIDATE_SHA256,
                "adapter_revision": "a".repeat(64),
                "credential_generation": 1,
                "tui_diagnostic": {
                    "error_code": code,
                    "provider_http_status": 503
                }
            });
            observer.source(&receipt);
            assert!(observer.tui_diagnostic(&receipt), "受控子码 {code} 应被接受");
            observer.finish("upstream_error", Some("native_control"));
            store.flush().await.unwrap();
            let detail = store.detail(&observer.record.request_id).await.unwrap();
            let diagnostic = detail.attempts[0]
                .context
                .as_ref()
                .unwrap()
                .agy_tui_diagnostic
                .as_ref()
                .unwrap();
            assert_eq!(diagnostic.error_code.as_deref(), Some(code));
            assert!(diagnostic.provider_http_status.is_none());
        }

        // 未知错误码单独出现时不得落盘；与合法字段同传时 error_code 仍必须落空为 None。
        let (mut unknown_only, _store_only, _trace_only) =
            fixture_protocol(Some("anthropic_messages")).await;
        let unknown_only_receipt = json!({
            "type": "job_finalized",
            "status": "error",
            "request_id": unknown_only.record.attempt_id,
            "account_id": 7,
            "environment_id": "synthetic-agy",
            "environment_generation": 3,
            "backend": "agy_tui",
            "protocol_version": 2,
            "source_sha256": AGY_CANDIDATE_SHA256,
            "adapter_revision": "a".repeat(64),
            "credential_generation": 1,
            "tui_diagnostic": {
                "error_code": "unverified_synthetic_unknown"
            }
        });
        unknown_only.source(&unknown_only_receipt);
        assert!(!unknown_only.tui_diagnostic(&unknown_only_receipt));
        assert!(
            unknown_only
                .record
                .context
                .as_ref()
                .unwrap()
                .agy_tui_diagnostic
                .is_none()
        );

        let (mut unknown_mixed, _store_mixed, _trace_mixed) =
            fixture_protocol(Some("anthropic_messages")).await;
        let unknown_mixed_receipt = json!({
            "type": "job_finalized",
            "status": "error",
            "request_id": unknown_mixed.record.attempt_id,
            "account_id": 7,
            "environment_id": "synthetic-agy",
            "environment_generation": 3,
            "backend": "agy_tui",
            "protocol_version": 2,
            "source_sha256": AGY_CANDIDATE_SHA256,
            "adapter_revision": "a".repeat(64),
            "credential_generation": 1,
            "tui_diagnostic": {
                "error_code": "unverified_synthetic_unknown",
                "ready_ms": 42
            }
        });
        unknown_mixed.source(&unknown_mixed_receipt);
        assert!(unknown_mixed.tui_diagnostic(&unknown_mixed_receipt));
        let mixed_diag = unknown_mixed
            .record
            .context
            .as_ref()
            .unwrap()
            .agy_tui_diagnostic
            .as_ref()
            .unwrap();
        assert!(mixed_diag.error_code.is_none());
        assert_eq!(mixed_diag.ready_ms, Some(42));
    }

    /// 旧 V2 的资格检查连接故障沿用网络诊断，附加行和明确拒绝保持原判断。@return 无。
    #[tokio::test]
    async fn userinfo_transport_failure_is_not_an_account_rejection() {
        let first = "E1216 17:02:11.611255 623 input_loop.go:1247] SendUserMessage failed: ";
        let unavailable = format!(
            "{first}Eligibility check failed: Get \"https://www.googleapis.com/oauth2/v2/userinfo\": Service Unavailable"
        );
        let (mut observer, _store, _trace) = fixture_protocol(Some("gemini")).await;
        let receipt = json!({
            "type": "job_finalized", "status": "error",
            "request_id": observer.record.attempt_id, "account_id": 7,
            "environment_id": "synthetic-agy", "environment_generation": 3,
            "backend": "agy_tui", "protocol_version": 2, "source_sha256": AGY_CANDIDATE_SHA256,
            "adapter_revision": "a".repeat(64), "credential_generation": 1,
            "tui_diagnostic": {"error_code": "account_ineligible", "cli_error_log": unavailable}
        });
        observer.source(&receipt);
        assert!(observer.tui_diagnostic(&receipt));
        let diagnostic = observer
            .record
            .context
            .as_ref()
            .unwrap()
            .agy_tui_diagnostic
            .as_ref()
            .unwrap();
        assert_eq!(diagnostic.error_code.as_deref(), Some("model_proxy_error"));
        assert!(diagnostic.provider_http_status.is_none());
        assert_eq!(
            tui_error_code(&json!({
                "error_code": "account_ineligible",
                "cli_error_log": format!("{first}Account ineligible\n---\n{unavailable}")
            })),
            Some("account_ineligible")
        );
        assert_eq!(
            tui_error_code(&json!({
                "error_code": "account_verification_required", "cli_error_log": unavailable
            })),
            Some("account_verification_required")
        );
    }

    /// 账号验证与原厂错误日志完整保留验证链接并按字节上限安全截断，非法链接与未列字段仍被丢弃。@return 无。
    #[tokio::test]
    async fn tui_diagnostic_keeps_cli_error_log_and_validation_url() {
        let (mut observer, store, _trace) = fixture_protocol(Some("anthropic_messages")).await;
        let url = "https://accounts.google.com/v3/signin/continue?plt=TEST_TOKEN_123&continue=https://developers.google.com/gemini-code-assist/auth/auth_success_gemini";
        let cli_log = format!(
            "E1210 02:44:25.059877 470 input_loop.go:1247] SendUserMessage failed: Eligibility check failed: Verify your account to continue.\n\nPlease verify your account in your browser to continue:\n{url}"
        );
        let receipt = json!({
            "type": "job_finalized", "status": "error",
            "request_id": observer.record.attempt_id, "account_id": 7,
            "environment_id": "synthetic-agy", "environment_generation": 3,
            "backend": "agy_tui", "protocol_version": 2, "source_sha256": AGY_CANDIDATE_SHA256,
            "adapter_revision": "a".repeat(64), "credential_generation": 1,
            "tui_diagnostic": {
                "error_code": "account_verification_required",
                "cli_error_log": cli_log,
                "validation_url": url,
                "log": "未白名单字段应丢弃"
            }
        });
        observer.source(&receipt);
        assert!(observer.tui_diagnostic(&receipt));
        observer.finish("upstream_error", Some("native_control"));
        store.flush().await.unwrap();
        let detail = store.detail(&observer.record.request_id).await.unwrap();
        let diagnostic = detail.attempts[0]
            .context
            .as_ref()
            .unwrap()
            .agy_tui_diagnostic
            .as_ref()
            .unwrap();
        assert_eq!(
            diagnostic.error_code.as_deref(),
            Some("account_verification_required")
        );
        assert!(diagnostic.provider_http_status.is_none());
        assert_eq!(diagnostic.validation_url.as_deref(), Some(url));
        assert_eq!(diagnostic.cli_error_log.as_deref(), Some(cli_log.as_str()));
        assert!(!serde_json::to_string(diagnostic)
            .unwrap()
            .contains("未白名单字段应丢弃"));

        // 验证超长多字节错误日志安全截断，以及非 Google 验证链接与 account_ineligible 处理。
        let (mut second, _store2, _trace2) = fixture_protocol(Some("anthropic_messages")).await;
        let long_log = "错".repeat(4000);
        let second_receipt = json!({
            "type": "job_finalized", "status": "error",
            "request_id": second.record.attempt_id, "account_id": 7,
            "environment_id": "synthetic-agy", "environment_generation": 3,
            "backend": "agy_tui", "protocol_version": 2, "source_sha256": AGY_CANDIDATE_SHA256,
            "adapter_revision": "a".repeat(64), "credential_generation": 1,
            "tui_diagnostic": {
                "error_code": "account_ineligible",
                "cli_error_log": long_log,
                "validation_url": "javascript:alert(1)"
            }
        });
        second.source(&second_receipt);
        assert!(second.tui_diagnostic(&second_receipt));
        let second_diag = second
            .record
            .context
            .as_ref()
            .unwrap()
            .agy_tui_diagnostic
            .as_ref()
            .unwrap();
        assert_eq!(second_diag.error_code.as_deref(), Some("account_ineligible"));
        assert!(second_diag.validation_url.is_none());
        let saved_log = second_diag.cli_error_log.as_deref().unwrap();
        assert!(saved_log.len() <= 8192 && saved_log.len() >= 8190);
    }

    /// 写前拒绝回执保留固定阶段枚举与里程碑毫秒数，拒绝未知阶段名。
    #[tokio::test]
    async fn tui_diagnostic_captures_before_send_rejection_and_filters_stage() {
        let (mut observer, store, _trace) = fixture_protocol(Some("anthropic_messages")).await;
        let rejected = json!({
            "type": "rejected",
            "before_send": true,
            "code": "request_cancelled",
            "request_id": observer.record.attempt_id,
            "account_id": 7,
            "environment_id": "synthetic-agy",
            "environment_generation": 3,
            "backend": "agy_tui",
            "protocol_version": 2,
            "source_sha256": AGY_CANDIDATE_SHA256,
            "adapter_revision": "a".repeat(64),
            "credential_generation": 1,
            "tui_diagnostic": {
                "pre_write_stage": "wait_ready",
                "ready_ms": 120,
                "mcp_listed_ms": 240,
                "cli_process_state": "S"
            }
        });
        observer.source(&rejected);
        assert!(observer.tui_diagnostic(&rejected));
        observer.finish("transport_error", Some("first_output_timeout"));
        store.flush().await.unwrap();
        let detail = store.detail(&observer.record.request_id).await.unwrap();
        let diagnostic = detail.attempts[0]
            .context
            .as_ref()
            .unwrap()
            .agy_tui_diagnostic
            .as_ref()
            .unwrap();
        assert_eq!(diagnostic.pre_write_stage.as_deref(), Some("wait_ready"));
        assert_eq!(diagnostic.ready_ms, Some(120));
        assert_eq!(diagnostic.mcp_listed_ms, Some(240));
        assert_eq!(diagnostic.cli_process_state.as_deref(), Some("S"));

        // 未知阶段名必须丢弃，非 before_send 拒绝不提取诊断。
        let (mut second, _store2, _trace2) = fixture_protocol(Some("anthropic_messages")).await;
        let non_before = json!({
            "type": "rejected",
            "before_send": false,
            "request_id": second.record.attempt_id,
            "account_id": 7,
            "environment_id": "synthetic-agy",
            "environment_generation": 3,
            "backend": "agy_tui",
            "protocol_version": 2,
            "source_sha256": AGY_CANDIDATE_SHA256,
            "adapter_revision": "a".repeat(64),
            "credential_generation": 1,
            "tui_diagnostic": {"pre_write_stage": "wait_ready"}
        });
        second.source(&non_before);
        assert!(!second.tui_diagnostic(&non_before));
        let bad_stage = json!({
            "type": "rejected",
            "before_send": true,
            "request_id": second.record.attempt_id,
            "account_id": 7,
            "environment_id": "synthetic-agy",
            "environment_generation": 3,
            "backend": "agy_tui",
            "protocol_version": 2,
            "source_sha256": AGY_CANDIDATE_SHA256,
            "adapter_revision": "a".repeat(64),
            "credential_generation": 1,
            "tui_diagnostic": {"pre_write_stage": "arbitrary_stage", "ready_ms": 50,
                               "attachment_expected": -1, "attachment_observed": "合成私有文本"}
        });
        assert!(second.tui_diagnostic(&bad_stage));
        let second_diag = second
            .record
            .context
            .as_ref()
            .unwrap()
            .agy_tui_diagnostic
            .as_ref()
            .unwrap();
        assert!(second_diag.pre_write_stage.is_none());
        assert_eq!(second_diag.ready_ms, Some(50));
        assert_eq!(second_diag.attachment_expected, None);
        assert_eq!(second_diag.attachment_observed, None);
    }

    /// 恢复成功的请求也保留原附件停滞的计数，明确区分零和未知。@return 无。
    #[tokio::test]
    async fn tui_attachment_stall_survives_recovery() {
        let (mut observer, store, _trace) = fixture_protocol(Some("anthropic_messages")).await;
        let receipt = json!({
            "type":"job_finalized", "status":"completed", "request_id":observer.record.attempt_id,
            "account_id":7, "environment_id":"synthetic-agy", "environment_generation":3,
            "backend":"agy_tui", "protocol_version":2, "source_sha256":AGY_CANDIDATE_SHA256,
            "adapter_revision":"a".repeat(64), "credential_generation":1,
            "tui_diagnostic":{"attachment_expected":1,"attachment_observed":0,"images_attached_ms":12800}
        });
        observer.source(&receipt);
        assert!(observer.tui_diagnostic(&receipt));
        observer.finish("success", None);
        store.flush().await.unwrap();
        let detail = store.detail(&observer.record.request_id).await.unwrap();
        let diagnostic = detail.attempts[0]
            .context
            .as_ref()
            .unwrap()
            .agy_tui_diagnostic
            .as_ref()
            .unwrap();
        assert_eq!(diagnostic.attachment_expected, Some(1));
        assert_eq!(diagnostic.attachment_observed, Some(0));
        assert_eq!(diagnostic.images_attached_ms, Some(12800));
    }

    /// 影子克隆与回退受控诊断字段只保留枚举白名单，忽略非法值。@return 无。
    #[tokio::test]
    async fn tui_diagnostic_projects_shadow_fork_fields_and_filters_unknown() {
        let (mut exact_obs, _, _) = fixture_protocol(Some("anthropic_messages")).await;
        let receipt = json!({
            "type": "job_finalized",
            "request_id": exact_obs.record.attempt_id,
            "account_id": 7,
            "environment_id": "synthetic-agy",
            "environment_generation": 3,
            "backend": "agy_tui",
            "protocol_version": 2,
            "source_sha256": AGY_CANDIDATE_SHA256,
            "adapter_revision": "a".repeat(64),
            "credential_generation": 1,
            "tui_diagnostic": {
                "shadow_fork": "exact",
                "shadow_clone_ms": 14,
                "checkpoint_step": 47,
                "checkpoint_resume": "upgrade_tool",
                "tool_park_reason": "hot_wait",
                "shadow_fork_fallback": "unknown_reason"
            }
        });
        exact_obs.source(&receipt);
        assert!(exact_obs.tui_diagnostic(&receipt));
        let exact_diag = exact_obs
            .record
            .context
            .as_ref()
            .unwrap()
            .agy_tui_diagnostic
            .as_ref()
            .unwrap();
        assert_eq!(exact_diag.shadow_fork.as_deref(), Some("exact"));
        assert_eq!(exact_diag.shadow_clone_ms, Some(14));
        assert_eq!(exact_diag.checkpoint_step, Some(47));
        assert_eq!(
            exact_diag.checkpoint_resume.as_deref(),
            Some("upgrade_tool")
        );
        assert!(exact_diag.tool_park_reason.is_none());
        assert!(exact_diag.shadow_fork_fallback.is_none());

        let (mut fallback_obs, _, _) = fixture_protocol(Some("anthropic_messages")).await;
        let fallback = json!({
            "type": "job_finalized",
            "request_id": fallback_obs.record.attempt_id,
            "account_id": 7,
            "environment_id": "synthetic-agy",
            "environment_generation": 3,
            "backend": "agy_tui",
            "protocol_version": 2,
            "source_sha256": AGY_CANDIDATE_SHA256,
            "adapter_revision": "a".repeat(64),
            "credential_generation": 1,
            "tui_diagnostic": {
                "shadow_fork": "tail",
                "checkpoint_resume": "rollback",
                "shadow_fork_fallback": "db_changed"
            }
        });
        fallback_obs.source(&fallback);
        assert!(fallback_obs.tui_diagnostic(&fallback));
        let fallback_diag = fallback_obs
            .record
            .context
            .as_ref()
            .unwrap()
            .agy_tui_diagnostic
            .as_ref()
            .unwrap();
        assert_eq!(fallback_diag.shadow_fork.as_deref(), Some("tail"));
        assert_eq!(
            fallback_diag.checkpoint_resume.as_deref(),
            Some("rollback")
        );
        assert_eq!(
            fallback_diag.shadow_fork_fallback.as_deref(),
            Some("db_changed")
        );

        let (mut invalid_obs, _, _) = fixture_protocol(Some("anthropic_messages")).await;
        let invalid = json!({
            "type": "job_finalized",
            "request_id": invalid_obs.record.attempt_id,
            "account_id": 7,
            "environment_id": "synthetic-agy",
            "environment_generation": 3,
            "backend": "agy_tui",
            "protocol_version": 2,
            "source_sha256": AGY_CANDIDATE_SHA256,
            "adapter_revision": "a".repeat(64),
            "credential_generation": 1,
            "tui_diagnostic": {
                "checkpoint_step": -1,
                "tool_park_reason": "custom",
                "history_seed_reason": "history_fork",
                "shadow_fork": "arbitrary_mode",
                "shadow_fork_fallback": "arbitrary_fallback"
            }
        });
        invalid_obs.source(&invalid);
        assert!(!invalid_obs.tui_diagnostic(&invalid));

        // 核对超 10KB 工具回包 steer 子码与非敏感诊断字段白名单，拒绝未登记回退字符串或零切片。
        let (mut steer_obs, _, _) = fixture_protocol(Some("anthropic_messages")).await;
        let steer_ok = json!({
            "type": "job_finalized",
            "request_id": steer_obs.record.attempt_id,
            "account_id": 7,
            "environment_id": "synthetic-agy",
            "environment_generation": 3,
            "backend": "agy_tui",
            "protocol_version": 2,
            "source_sha256": AGY_CANDIDATE_SHA256,
            "adapter_revision": "a".repeat(64),
            "credential_generation": 1,
            "tui_diagnostic": {
                "tool_output_steered": true,
                "tool_steer_chunks": 2,
                "tool_steer_fallback": "arbitrary_unknown"
            }
        });
        steer_obs.source(&steer_ok);
        assert!(steer_obs.tui_diagnostic(&steer_ok));
        let steer_diag = steer_obs
            .record
            .context
            .as_ref()
            .unwrap()
            .agy_tui_diagnostic
            .as_ref()
            .unwrap();
        assert_eq!(steer_diag.tool_output_steered, Some(true));
        assert_eq!(steer_diag.tool_steer_chunks, Some(2));
        assert!(steer_diag.tool_steer_fallback.is_none());

        // 单笔隔离场景允许 tool_output_steered=true 与细分回退原因并存，兼容历史 chunks_rejected。
        for reason in ["budget_exceeded", "unnormalizable", "chunks_rejected"] {
            let (mut part_obs, _, _) = fixture_protocol(Some("anthropic_messages")).await;
            let part_event = json!({
                "type": "job_finalized",
                "request_id": part_obs.record.attempt_id,
                "account_id": 7,
                "environment_id": "synthetic-agy",
                "environment_generation": 3,
                "backend": "agy_tui",
                "protocol_version": 2,
                "source_sha256": AGY_CANDIDATE_SHA256,
                "adapter_revision": "a".repeat(64),
                "credential_generation": 1,
                "tui_diagnostic": {
                    "tool_output_steered": true,
                    "tool_steer_chunks": 1,
                    "tool_steer_fallback": reason
                }
            });
            part_obs.source(&part_event);
            assert!(part_obs.tui_diagnostic(&part_event));
            let part_diag = part_obs
                .record
                .context
                .as_ref()
                .unwrap()
                .agy_tui_diagnostic
                .as_ref()
                .unwrap();
            assert_eq!(part_diag.tool_output_steered, Some(true));
            assert_eq!(part_diag.tool_steer_chunks, Some(1));
            assert_eq!(part_diag.tool_steer_fallback.as_deref(), Some(reason));
        }

        for code in [
            "native_tool_steer_timeout",
            "native_tool_steer_failed",
            "native_tool_steer_unconsumed",
            "ownership_unexpected_user_input",
            "ownership_steer_source",
            "ownership_steer_content",
            "ownership_steer_status",
            "ownership_after_cancel",
        ] {
            let (mut err_obs, _, _) = fixture_protocol(Some("anthropic_messages")).await;
            let err_event = json!({
                "type": "job_finalized",
                "request_id": err_obs.record.attempt_id,
                "account_id": 7,
                "environment_id": "synthetic-agy",
                "environment_generation": 3,
                "backend": "agy_tui",
                "protocol_version": 2,
                "source_sha256": AGY_CANDIDATE_SHA256,
                "adapter_revision": "a".repeat(64),
                "credential_generation": 1,
                "tui_diagnostic": {
                    "error_code": code,
                    "tool_steer_fallback": "ready_timeout"
                }
            });
            err_obs.source(&err_event);
            assert!(err_obs.tui_diagnostic(&err_event));
            let err_diag = err_obs
                .record
                .context
                .as_ref()
                .unwrap()
                .agy_tui_diagnostic
                .as_ref()
                .unwrap();
            assert_eq!(err_diag.error_code.as_deref(), Some(code));
            assert_eq!(err_diag.tool_steer_fallback.as_deref(), Some("ready_timeout"));
        }
    }

    /// 确认停放和历史导入原因仅接受同尝试回执中的受控值。@return 无。
    #[tokio::test]
    async fn tui_diagnostic_preserves_verified_parking_and_seed_reasons() {
        let (mut obs, _, _) = fixture_protocol(Some("anthropic_messages")).await;
        let receipt = json!({
            "type": "job_finalized", "status": "completed",
            "request_id": obs.record.attempt_id, "account_id": 7,
            "environment_id": "synthetic-agy", "environment_generation": 3,
            "backend": "agy_tui", "protocol_version": 2,
            "source_sha256": AGY_CANDIDATE_SHA256, "adapter_revision": "a".repeat(64),
            "credential_generation": 1,
            "history_closed": {"request_id": obs.record.attempt_id},
            "tui_diagnostic": {"tool_park_reason": "hot_wait", "history_seed_ms": 0,
                               "history_seed_reason": "parked_tool"}
        });
        obs.source(&receipt);
        assert!(obs.tui_diagnostic(&receipt));
        let diag = obs
            .record
            .context
            .as_ref()
            .unwrap()
            .agy_tui_diagnostic
            .as_ref()
            .unwrap();
        assert_eq!(diag.tool_park_reason.as_deref(), Some("hot_wait"));
        assert_eq!(diag.history_seed_reason.as_deref(), Some("parked_tool"));
    }

    /// 缺少合法修订的正文和取消回执均保留未知执行身份。@return 无。
    #[tokio::test]
    async fn tui_identity_requires_an_authenticated_revision() {
        let (mut observer, store, _) = fixture_protocol(Some("anthropic_messages")).await;
        let environment = Uuid::new_v4().simple().to_string();
        observer
            .record
            .execution_location
            .as_mut()
            .unwrap()
            .environment_id = environment.clone();
        let mut receipt = json!({
            "type": "native_event",
            "request_id": observer.record.attempt_id,
            "account_id": observer.record.account_id,
            "environment_id": environment,
            "environment_generation": 3,
            "backend": "agy_tui",
            "protocol_version": 2,
            "source_sha256": AGY_CANDIDATE_SHA256,
            "credential_generation": 1,
            "event": {"type": "gemini_response", "worker_id": Uuid::new_v4().to_string(),
                "native_cascade_id": Uuid::new_v4().to_string()},
        });
        observer.source(&receipt);
        observer.tui_execution_identity(&receipt, None);
        let context = observer.record.context.as_ref().unwrap();
        assert!(context.kernel.is_none());
        assert!(context.kernel_version.is_none() && context.source_sha256.is_none());
        assert!(context.agy_protocol_version.is_none());
        assert!(context.agy_adapter_revision.is_none());
        assert!(context.worker_id.is_none() && context.conversation_id.is_none());
        assert!(context.environment_id.is_none() && context.environment_generation.is_none());

        observer.finish("cancelled", Some("downstream_body"));
        receipt["event"]["type"] = json!("cancelled");
        observer.source(&receipt);
        observer.tui_execution_identity(&receipt, None);
        observer.finalized("cancelled");
        store.flush().await.unwrap();
        let detail = store.detail(&observer.record.request_id).await.unwrap();
        let attempt = &detail.attempts[0];
        let context = attempt.context.as_ref().unwrap();
        assert!(context.kernel.is_none());
        assert!(context.kernel_version.is_none() && context.source_sha256.is_none());
        assert!(context.agy_protocol_version.is_none());
        assert!(context.agy_adapter_revision.is_none());
        assert!(context.worker_id.is_none() && context.conversation_id.is_none());
        assert!(context.environment_id.is_none() && context.environment_generation.is_none());
        assert_eq!(attempt.outcome, "cancelled");
        assert_eq!(context.control_state.as_deref(), Some("cancelled"));
        assert!(attempt.partial);
    }

    /// 通过原生观察、作业回执及 HTTP 终结验证新轮次的管理结果。
    /// @return 无。
    #[tokio::test]
    async fn tui_completion_requires_visible_output_and_matched_receipts() {
        for (part, reason, matched, expected) in [
            (json!({"text":"正文"}), None, true, "completed"),
            (json!({"text":"仅有先行正文"}), None, false, "incomplete"),
            (
                json!({"functionCall":{"name":"synthetic","args":{}}}),
                None,
                true,
                "completed",
            ),
            (
                json!({"thought":true,"text":"思考"}),
                None,
                true,
                "incomplete",
            ),
            (json!({"text":""}), None, true, "incomplete"),
            (
                json!({"text":"正文"}),
                Some("FUTURE_REASON"),
                true,
                "incomplete",
            ),
            (json!({"text":"正文"}), Some("STOP"), true, "success"),
        ] {
            let (mut observer, store, trace) = fixture().await;
            observer.headers(200);
            let revision = "a".repeat(64);
            let envelope = json!({"type":"native_event","request_id":observer.record.attempt_id,
                "account_id":observer.record.account_id,"environment_id":"synthetic-agy",
                "environment_generation":3,"credential_generation":1,"event":{"type":"gemini_response"},
                "backend":"agy_tui","protocol_version":2,"source_sha256":AGY_CANDIDATE_SHA256,
                "adapter_revision":revision});
            observer.source(&envelope);
            let frame = json!({
                "candidates":[{"content":{"parts":[part]},"finishReason":reason}],
                "usageMetadata":{"promptTokenCount": 1}
            });
            observer.frame(&frame, None);
            observer.tui_execution_identity(&envelope, Some(&frame));
            let calls = if let Some(call) = part.get("functionCall") {
                vec![call.clone()]
            } else {
                vec![]
            };
            observer.native(
                &json!({"type":"completed","cli_model":"synthetic"}),
                &json!({}),
            );
            observer.completed(!calls.is_empty(), &calls);
            observer.finalized_with_tui_receipt("completed", matched.then_some(revision.as_str()));
            let response = RequestTraceGuard::new(trace).wrap(Response::new(Body::empty()));
            to_bytes(response.into_body(), 1024).await.unwrap();
            store.flush().await.unwrap();
            let detail = store.detail(&observer.record.request_id).await.unwrap();
            let last = &detail.attempts[0];
            assert_eq!(detail.request.outcome, expected);
            assert_eq!(last.outcome, expected);
            assert!(last.partial);
            assert_eq!(
                last.context.as_ref().unwrap().tui_completed_without_stop,
                Some(expected == "completed")
            );
            assert_eq!(last.stop_reason.as_deref(), reason.filter(|r| *r == "STOP"));
        }
    }

    /// 重复累计帧保留真实零值，异常扩展保持缺口并拒绝字符串。@return 无。
    #[tokio::test]
    async fn source_usage_keeps_zero_maximum_and_unknown_separate() {
        let (mut observer, _, _) = fixture().await;
        assert_eq!(
            observer
                .record
                .execution_location
                .as_ref()
                .unwrap()
                .node_key,
            "local"
        );
        assert_eq!(
            observer
                .record
                .context
                .as_ref()
                .unwrap()
                .platform
                .as_deref(),
            Some("antigravity")
        );
        assert_eq!(observer.record.tokens.input_tokens, None);
        assert!(observer.record.context.as_ref().unwrap().usage.is_none());
        let frame = json!({"usageMetadata":{"promptTokenCount":0,"candidatesTokenCount":4,"totalTokenCount":4,"cachedContentTokenCount":0,"thoughtsTokenCount":0}});
        observer.frame(&frame, None);
        observer.frame(&frame, None);
        assert_eq!(observer.record.tokens.input_tokens, Some(0));
        assert_eq!(observer.record.tokens.output_tokens, Some(4));
        assert_eq!(observer.record.tokens.cache_read_tokens, Some(0));
        observer.frame(&json!({"usageMetadata":{"promptTokenCount":0,"candidatesTokenCount":2,"totalTokenCount":2}}), None);
        assert_eq!(observer.record.tokens.output_tokens, Some(4));
        assert_eq!(
            observer
                .record
                .context
                .as_ref()
                .unwrap()
                .usage
                .as_ref()
                .unwrap()
                .total_tokens,
            Some(4)
        );
        observer.frame(&json!({"candidates":[{"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":-1,"candidatesTokenCount":"synthetic-secret"}}), None);
        observer.completed(false, &[]);
        assert!(observer.record.partial);
        assert_eq!(observer.record.outcome, "success");
        assert!(
            !serde_json::to_string(&observer.record)
                .unwrap()
                .contains("synthetic-secret")
        );
    }

    /// 工具完成后仍等待物理回执，后续失败与重复回执保持独立归属。@return 无。
    #[tokio::test]
    async fn tool_completion_waits_for_job_receipt_and_preserves_http_result() {
        for status in ["completed", "error"] {
            let (mut observer, store, trace) = fixture().await;
            observer.frame(&json!({"candidates":[{"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":1,"candidatesTokenCount":1,"totalTokenCount":2}}), None);
            observer.completed(true, &[json!({"id":"synthetic-tool"})]);
            let response = RequestTraceGuard::new(trace).wrap(Response::new(Body::empty()));
            to_bytes(response.into_body(), 1024).await.unwrap();
            store.flush().await.unwrap();
            let before = store.detail(&observer.record.request_id).await.unwrap();
            observer.tool_finalized("completed");
            store.flush().await.unwrap();
            let waiting = store.detail(&observer.record.request_id).await.unwrap();
            let context = waiting.attempts[0].context.as_ref().unwrap();
            assert_eq!(context.tool_turn.as_ref().unwrap().state, "completed");
            assert!(context.control_state.is_none());
            assert!(context.control_observed_at.is_none());
            observer.finalized(status);
            store.flush().await.unwrap();
            let first = store.detail(&observer.record.request_id).await.unwrap();
            observer.finalized(if status == "completed" {
                "error"
            } else {
                "completed"
            });
            store.flush().await.unwrap();
            let final_record = store.detail(&observer.record.request_id).await.unwrap();
            let context = final_record.attempts[0].context.as_ref().unwrap();
            assert_eq!(context.control_state.as_deref(), Some(status));
            assert_eq!(
                context.control_observed_at,
                first.attempts[0]
                    .context
                    .as_ref()
                    .unwrap()
                    .control_observed_at
            );
            assert_eq!(context.tool_turn.as_ref().unwrap().state, "completed");
            assert_eq!(final_record.request.finished_at, before.request.finished_at);
            assert_eq!(final_record.request.started_at, before.request.started_at);
            assert_eq!(final_record.request.outcome, "success");
            assert_eq!(final_record.request.attempt_count, 1);
            assert_eq!(
                final_record.attempts[0].finished_at,
                before.attempts[0].finished_at
            );
            assert_eq!(
                final_record.attempts[0].duration_ms,
                before.attempts[0].duration_ms
            );
        }
    }

    /// 保存白名单控制码，并在收到退役回执后保留真实的模型成功结果。@return 无。
    #[tokio::test]
    async fn completed_source_preserves_control_failure_independently() {
        let (mut observer, store, trace) = fixture().await;
        observer.native(
            &json!({"type":"error","code":"opaque-credential"}),
            &json!({}),
        );
        assert!(
            observer
                .record
                .context
                .as_ref()
                .unwrap()
                .control_error_code
                .is_none()
        );
        observer.frame(&json!({"candidates":[{"finishReason":"STOP","content":{"parts":[{"text":"合成模型结果"}]}}],
            "usageMetadata":{"promptTokenCount":12,"candidatesTokenCount":2,"totalTokenCount":14}}), None);
        observer.native(&json!({"type":"completed","control_error_code":"native_request_failed","control_recovery":"kept","native_model_calls":1}), &json!({}));
        observer.completed(false, &[]);
        let response = RequestTraceGuard::new(trace).wrap(Response::new(Body::empty()));
        to_bytes(response.into_body(), 1024).await.unwrap();
        observer.finalized("error");
        store.flush().await.unwrap();
        let detail = store.detail(&observer.record.request_id).await.unwrap();
        let attempt = &detail.attempts[0];
        let context = attempt.context.as_ref().unwrap();
        assert_eq!(detail.request.outcome, "success");
        assert_eq!(attempt.outcome, "success");
        assert!(!attempt.partial);
        assert_eq!(context.control_state.as_deref(), Some("error"));
        assert_eq!(
            context.control_error_code.as_deref(),
            Some("native_request_failed")
        );
        assert_eq!(context.native_model_calls, Some(1));
        assert_eq!(context.control_recovery.as_deref(), Some("kept"));
    }

    /// 控制失败仅为同一尝试记录受控原因，真实上游失败优先。@return 无。
    #[tokio::test]
    async fn verified_tui_control_failure_persists_the_bounded_reason() {
        for (changed, provider, expected) in [
            (None, false, Some("agy_tui_unverified_answer")),
            (Some(("account_id", json!(8))), false, None),
            (Some(("environment_generation", json!(4))), false, None),
            (Some(("credential_generation", json!(2))), false, None),
            (
                Some(("adapter_revision", json!("f".repeat(64)))),
                false,
                None,
            ),
            (
                Some(("request_id", json!(Uuid::new_v4().to_string()))),
                false,
                None,
            ),
            (
                Some((
                    "event",
                    json!({"type":"error","code":"synthetic-private-detail"}),
                )),
                false,
                None,
            ),
            (None, true, Some("UNAVAILABLE")),
        ] {
            let (mut observer, store, _) = fixture().await;
            let mut event = json!({
                "type":"native_event","request_id":observer.record.attempt_id,"account_id":7,
                "environment_id":"synthetic-agy","environment_generation":3,"credential_generation":1,
                "adapter_revision":"a".repeat(64),"source_sha256":AGY_CANDIDATE_SHA256,
                "protocol_version":2,"backend":"agy_tui",
                "event":{"type":"error","code":"agy_tui_unverified_answer","control_http_status":503},
            });
            observer.source(&event);
            if let Some((field, value)) = changed {
                event[field] = value;
            }
            observer.native(&event["event"], &event);
            if provider {
                observer.provider_failed(503, "UNAVAILABLE");
            } else {
                observer.control_failed(Some(503), false);
            }
            store.flush().await.unwrap();
            let detail = store.detail(&observer.record.request_id).await.unwrap();
            let attempt = &detail.attempts[0];
            assert_eq!(attempt.status_code, Some(503));
            assert_eq!(attempt.error_type.as_deref(), expected);
            assert_eq!(
                attempt
                    .context
                    .as_ref()
                    .unwrap()
                    .control_error_code
                    .as_deref(),
                expected.map(|_| "agy_tui_unverified_answer")
            );
        }
    }

    /// 原生取消先于idle时，只记录已观测的尝试取消。@return 无。
    #[tokio::test]
    async fn native_cancellation_keeps_physical_closure_unknown_until_receipt() {
        let (mut observer, store, _) = fixture().await;
        observer.finish("cancelled", Some("native_control"));
        store.flush().await.unwrap();
        let before = store.detail(&observer.record.request_id).await.unwrap();
        assert_eq!(before.attempts[0].outcome, "cancelled");
        assert!(
            before.attempts[0]
                .context
                .as_ref()
                .unwrap()
                .control_state
                .is_none()
        );
        observer.finalized("cancelled");
        store.flush().await.unwrap();
        let after = store.detail(&observer.record.request_id).await.unwrap();
        assert_eq!(
            after.attempts[0]
                .context
                .as_ref()
                .unwrap()
                .control_state
                .as_deref(),
            Some("cancelled")
        );
        assert_eq!(
            after.attempts[0].finished_at,
            before.attempts[0].finished_at
        );
        assert_eq!(after.attempts[0].outcome, "cancelled");
    }

    /// 字节及条目预算保持明确的不完整标记。@return 无。
    #[test]
    fn source_usage_rejects_invalid_and_oversized_fields() {
        let raw = json!({"promptTokenCount":0,"candidatesTokenCount":0,"totalTokenCount":0});
        assert!(usage_metadata(raw.as_object().unwrap()).1);
        assert!(!usage_metadata(json!({}).as_object().unwrap()).1);
        let mut raw = raw.as_object().unwrap().clone();
        raw.insert("private".into(), json!("synthetic-secret"));
        let (safe, complete) = usage_metadata(&raw);
        assert!(!complete);
        assert!(safe.get("private").is_none());
        for index in 0..40 {
            raw.insert(format!("extension{index}"), json!(index));
        }
        let (safe, complete) = usage_metadata(&raw);
        assert!(!complete);
        assert!(safe.as_object().unwrap().len() <= 32);
    }

    /// 1.6.1 V2 上报应记录 1.6.1 版本、隔离跨源 1.5.20 事件并投影实验标志等待诊断字段。@return 无。
    #[tokio::test]
    async fn tui_161_identity_and_experiments_diagnostics_are_projected_and_isolated() {
        let (mut observer, store, _trace) = fixture_protocol(Some("anthropic_messages")).await;
        let rev = "c".repeat(64);
        let source_161 = crate::service::agy_contract::AGY_161_SHA256;
        let env_161 = json!({
            "type": "job_finalized",
            "request_id": observer.record.attempt_id,
            "account_id": 7,
            "environment_id": "synthetic-agy",
            "environment_generation": 3,
            "credential_generation": 1,
            "backend": "agy_tui",
            "protocol_version": 2,
            "source_sha256": source_161,
            "adapter_revision": rev,
            "tui_diagnostic": {
                "pre_write_stage": "experiments_ready",
                "ready_ms": 110,
                "mcp_listed_ms": 160,
                "experiments_ready_ms": 1420,
                "experiments_wait_timeout": true
            }
        });
        observer.source(&env_161);
        assert_eq!(observer.record.profile_version, "1.6.1");
        let ctx = observer.record.context.as_ref().unwrap();
        assert_eq!(ctx.kernel_version.as_deref(), Some("1.6.1"));
        assert_eq!(ctx.source_sha256.as_deref(), Some(source_161));

        // 跨源 1.5.20 事件不能污染 1.6.1 尝试诊断。
        let mut cross_source = env_161.clone();
        cross_source["source_sha256"] = json!(AGY_CANDIDATE_SHA256);
        assert!(!observer.tui_diagnostic(&cross_source));

        // 同源 1.6.1 事件正确投影 pre_write_stage 与实验标志等待耗时/超时。
        assert!(observer.tui_diagnostic(&env_161));
        observer.finish("completed", None);
        store.flush().await.unwrap();
        let detail = store.detail(&observer.record.request_id).await.unwrap();
        let diag = detail.attempts[0]
            .context
            .as_ref()
            .unwrap()
            .agy_tui_diagnostic
            .as_ref()
            .unwrap();
        assert_eq!(diag.pre_write_stage.as_deref(), Some("experiments_ready"));
        assert_eq!(diag.experiments_ready_ms, Some(1420));
        assert_eq!(diag.experiments_wait_timeout, Some(true));

        // 过渡期远端/旧容器上报的 1.5.20 V2 回执仍被中央识别，且版本固定记录为 1.5.20 而非误标 1.6.1。
        let (mut transitional, _, _) = fixture_protocol(Some("anthropic_messages")).await;
        let mut env_1520 = env_161.clone();
        env_1520["request_id"] = json!(transitional.record.attempt_id);
        env_1520["source_sha256"] = json!(AGY_CANDIDATE_SHA256);
        transitional.source(&env_1520);
        assert_eq!(transitional.record.profile_version, "1.5.20");
        assert_eq!(
            transitional
                .record
                .context
                .as_ref()
                .unwrap()
                .kernel_version
                .as_deref(),
            Some("1.5.20")
        );
        assert!(transitional.tui_diagnostic(&env_1520));
    }
}
