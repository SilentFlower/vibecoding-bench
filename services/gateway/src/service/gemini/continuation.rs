//! 历史闭包、续接声明、工具注册表与热切换快照校验。

use super::*;

pub(super) struct GenerationInput {
    pub(super) raw: Bytes,
    pub(super) headers: HeaderMap,
    pub(super) body: Value,
    pub(super) system_context: Vec<messages::TurnSystemContext>,
    pub(super) session: RequestSession,
    pub(super) started: Instant,
    pub(super) cutover: Option<InferenceCutover>,
    pub(super) full_egress: bool,
    pub(super) streaming: bool,
    pub(super) protocol: ResponseProtocol,
    pub(super) messages_tier: Option<&'static str>,
    pub(super) search: Option<SearchRequest>,
    pub(super) auxiliary: MessagesAuxiliary,
    pub(super) user_followup: bool,
    pub(super) safeguard_config_mode: AutoModeSafeguardMode,
    pub(super) request_has_safeguard: bool,
}

/// 完成账号、凭据与发送器准备的生成请求。
pub(super) struct PreparedGeneration {
    pub(super) account: Account,
    pub(super) admission: Arc<Admission>,
    pub(super) claim: Option<ContinuationClaim>,
    pub(super) model: RoutedModel,
    pub(super) scheduling: SchedulingRequest,
    pub(super) snapshot: AgyAccessSnapshot,
    /// 热续轮交给原生进程本机刷新端点的当前代次快照。
    pub(super) credential_relay: Option<AgyAccessSnapshot>,
    pub(super) native_model: AgyModelId,
    pub(super) transport: Arc<PreparedTransport>,
    pub(super) gif_frames: bool,
    pub(super) ingress: Option<Value>,
    pub(super) deadline: Instant,
    pub(super) first_output_deadline: Option<Instant>,
    pub(super) prompt: Option<PreparedGenerationPrompt>,
    pub(super) permit: SendPermit,
}

/// 发送前校验过的生成正文和工具轮提示策略。
pub(super) struct PreparedGenerationPrompt {
    pub(super) wire_body: Value,
    pub(super) system_prompt_policy: AgySystemPromptPolicy,
    pub(super) previous_turn: Option<(String, String, Option<String>, AgySystemPromptPolicy)>,
}

/// 原工具轮中单个被调工具的精简参数白名单，用于核对客户端按自身 schema 剥离未声明键或可选空键，避免依赖回填轮工具声明。
#[derive(Debug, Clone, PartialEq, Eq)]
pub(super) struct ToolArgSchema {
    /// 已归一化 schema 声明的顶层 `properties` 键集合；缺失或开放对象时为 `None`，此时不放行剥离非空键。
    pub(super) properties: Option<BTreeSet<String>>,
    /// 已归一化 schema 声明的 `required` 必填键集合；其中任一键被删除（含原值为 `null`）均严格拒绝。
    pub(super) required: BTreeSet<String>,
}

/// 仍在等待客户端工具结果的原生请求归属。
pub(super) struct ToolTurn {
    pub(super) token_id: i64,
    pub(super) derived_session_id: Option<String>,
    pub(super) account: Account,
    pub(super) model: RoutedModel,
    pub(super) contents: Value,
    pub(super) runtime_contents: Option<Value>,
    pub(super) calls: Vec<Value>,
    pub(super) call_signatures: Vec<Option<String>>,
    pub(super) strict_signatures: bool,
    pub(super) deadline: Instant,
    pub(super) admission: Option<Arc<Admission>>,
    pub(super) transport: Arc<PreparedTransport>,
    pub(super) previous_request_id: String,
    pub(super) tui_revision: Option<String>,
    pub(super) tui_snapshot: Option<AgyAccessSnapshot>,
    /// 原作业声明启用受管刷新代理，旧快照到期后只要取得有效新代次即可继续热续轮。
    pub(super) tui_credential_relay: bool,
    pub(super) tui_text_followup_system: Option<String>,
    /// 原生内核按调用 ID 与名称核对回填，接受客户端补全的默认参数。
    pub(super) client_args: bool,
    /// 原生 V2 内核随工具等待事件冻结下发的被调工具参数白名单；旧内核缺省为 `None` 以保持既有严格核对。
    pub(super) call_arg_schemas: Option<HashMap<String, ToolArgSchema>>,
    /// 原生 V2 内核声明支持 Bash `cd <dir> && ` 单前缀剥离等价核对；旧内核缺省为 `false` 保障零停机滚动升级。
    pub(super) bash_cd_strip: bool,
    pub(super) system_prompt_policy: AgySystemPromptPolicy,
    pub(super) receipt_body: Option<Value>,
    pub(super) retained: bool,
    pub(super) claimed: bool,
    pub(super) cutover: Option<InferenceCutover>,
    pub(super) search: Option<SearchTurn>,
    pub(super) configured_mode: AgyToolContinuationMode,
    pub(super) mode: AgyToolContinuationMode,
    pub(super) native_model: AgyModelId,
    pub(super) history_closed: Option<watch::Receiver<bool>>,
    pub(super) pending_tool_bytes: usize,
    pub(super) physical_closed: bool,
    /// 可信原生回执已确认停放。用原批次核对是否还有待回填的发送权。
    pub(super) parked_batch: Option<String>,
    pub(super) session_scope: Option<String>,
    pub(super) base_session_scope: Option<String>,
    pub(super) _history_bytes: Option<OwnedSemaphorePermit>,
    /// 停放历史记忆池耗尽时走软记账停放的标记，持久化停放后撤回/收口须立即移除内存。
    pub(super) unbudgeted_history: bool,
}

/// 只采纳原发送器对同一代次和同一作业的关闭证明。
pub(super) struct HistoryClosure {
    pub(super) signal: watch::Sender<bool>,
    pub(super) environment: ExecutionLocation,
    pub(super) identity: HistoryCloseIdentity,
}

pub(super) enum HistoryCloseIdentity {
    Worker {
        generation: String,
        request_seq: u64,
    },
    Tui {
        revision: String,
        session: Uuid,
        worker: Uuid,
        credential_generation: i64,
    },
}

impl HistoryClosure {
    pub(super) fn confirmed(&self, envelope: &Value, attempt_id: &str) -> bool {
        let proof = &envelope["history_closed"];
        event_environment_matches(envelope, Some(&self.environment))
            && proof["request_id"] == attempt_id
            && match &self.identity {
                HistoryCloseIdentity::Worker { generation, request_seq } => {
                    proof["generation"] == *generation
                        && proof["request_seq"].as_u64() == Some(*request_seq)
                }
                HistoryCloseIdentity::Tui { revision, session, worker, credential_generation } => {
                    envelope["status"] == "completed"
                        && tui_adapter_revision(envelope) == Some(revision)
                        && envelope["credential_generation"].as_i64() == Some(*credential_generation)
                        && proof["native_cascade_id"].as_str().and_then(|id| id.parse::<Uuid>().ok()) == Some(*session)
                        && proof["worker_id"].as_str().and_then(|id| id.parse::<Uuid>().ok()) == Some(*worker)
                }
            }
    }
}

pub(super) struct ContinuationClaim {
    pub(super) service: Arc<GeminiService>,
    pub(super) key: Option<String>,
    pub(super) resolved_model: String,
    pub(super) receipt: Receipt,
    pub(super) replay: Arc<ToolReplay>,
    pub(super) previous_replay: Option<Arc<ToolReplay>>,
    pub(super) runtime_contents: Option<Arc<Value>>,
    pub(super) fresh_batch: Option<BatchKey>,
    pub(super) followup_system: Option<ClientSystemInput>,
    pub(super) history_only: bool,
    pub(super) independent_history: bool,
    pub(super) history_fork_detail: Option<HistoryForkDiagnostic>,
    pub(super) settled: bool,
    pub(super) configured_mode: AgyToolContinuationMode,
    pub(super) mode: AgyToolContinuationMode,
    pub(super) used_history: bool,
    pub(super) original_location: Option<ExecutionLocation>,
    pub(super) original_native_model: AgyModelId,
}

pub(super) enum Continuation {
    Generate(Account, Option<Arc<Admission>>, ContinuationClaim),
    Replay(ReplayHandle),
    History(BatchKey, String, Option<Receipt>),
}

impl Drop for ContinuationClaim {
    fn drop(&mut self) {
        if self.replay.attempt().is_none() {
            self.release_preparation();
            self.replay.finish(Err(AppError::AgyToolReplayUnavailable));
        }
    }
}

/// 仅核对原 TUI 快照的账号归属、代次与令牌格式，放行受管刷新热续轮中的过期时间检查。
/// @param snapshot 原工具轮冻结的凭据快照。
/// @return 快照结构是否合法。
pub(super) fn validate_tui_snapshot_structure(snapshot: &AgyAccessSnapshot) -> Result<(), AppError> {
    if snapshot.account_id < 1
        || snapshot.credential_generation < 1
        || snapshot.expires_at <= 0
        || snapshot.access_token.is_empty()
        || snapshot.access_token.len() > 16384
        || !snapshot
            .access_token
            .bytes()
            .all(|byte| (33..127).contains(&byte))
    {
        return Err(AppError::ServiceUnavailable("AGY运行凭据快照无效".into()));
    }
    Ok(())
}

/// 核对热续轮中继快照与当前账号及原代次是否匹配且未过期。
/// @param relayed 网关最新解析的访问快照。
/// @param account_id 当前请求绑定的账号 ID。
/// @param min_generation 原工具轮冻结的最小凭据代次。
/// @param now_ms 当前 UTC 毫秒时间戳。
/// @return 中继快照是否可用于维持热续轮。
pub(super) fn is_valid_hot_relay_snapshot(
    relayed: &AgyAccessSnapshot,
    account_id: i64,
    min_generation: i64,
    now_ms: u64,
) -> bool {
    relayed.account_id == account_id
        && relayed.credential_generation >= min_generation
        && relayed.validate(now_ms).is_ok()
}

/// 判定等待中的 TUI 工具轮在回填前是否需要切换为停放并走历史接续。
/// @param snapshot 原工具轮冻结的凭据快照。
/// @param now_ms 当前 UTC 毫秒时间戳。
/// @param tui_credential_relay 原作业是否声明启用受管刷新。
/// @param transport_credential_relay 通道是否协商了受管刷新能力。
/// @param relay_ready 网关是否已取得可覆盖原快照到期的有效新代次。
/// @param has_receipt_body 原轮是否已暂存回执正文。
/// @param has_suffix 客户端回填后是否携带额外后缀或改写。
/// @param hot_followup 是否命中同热进程纯文本追问。
/// @return `(是否停放, 停放原因标识)`。
#[allow(clippy::too_many_arguments)]
pub(super) fn should_park_tui_turn(
    snapshot: &AgyAccessSnapshot,
    now_ms: u64,
    tui_credential_relay: bool,
    transport_credential_relay: bool,
    relay_ready: bool,
    has_receipt_body: bool,
    has_suffix: bool,
    hot_followup: bool,
) -> (bool, Option<&'static str>) {
    let snapshot_expired = snapshot.validate(now_ms).is_err();
    let relay_covers_expiry = snapshot_expired
        && relay_ready
        && tui_credential_relay
        && transport_credential_relay
        && validate_tui_snapshot_structure(snapshot).is_ok();
    if snapshot_expired && !relay_covers_expiry {
        (true, Some("credential_expired"))
    } else if !has_receipt_body && has_suffix && !hot_followup {
        (true, Some("suffix"))
    } else {
        (false, None)
    }
}

/// 核对热续轮准备阶段的快照与受管刷新中继配对不变量。
/// @param snapshot 原工具轮冻结快照。
/// @param uses_credential_relay 原作业与通道是否均启用受管刷新。
/// @param credential_relay 本次已解析的中继快照（若有）。
/// @param account_id 当前请求绑定的账号 ID。
/// @param now_ms 当前 UTC 毫秒时间戳。
/// @return 校验结果；原快照过期且无有效中继时必须拒绝放行。
pub(super) fn validate_hot_tui_snapshot_pair(
    snapshot: &AgyAccessSnapshot,
    uses_credential_relay: bool,
    credential_relay: Option<&AgyAccessSnapshot>,
    account_id: i64,
    now_ms: u64,
) -> Result<(), AppError> {
    if snapshot.validate(now_ms).is_ok() {
        return Ok(());
    }
    if !uses_credential_relay {
        return snapshot.validate(now_ms).map_err(AppError::from);
    }
    validate_tui_snapshot_structure(snapshot)?;
    if credential_relay.is_some_and(|relayed| {
        is_valid_hot_relay_snapshot(relayed, account_id, snapshot.credential_generation, now_ms)
    }) {
        Ok(())
    } else {
        Err(AppError::ServiceUnavailable("AGY运行凭据快照无效".into()))
    }
}

impl ContinuationClaim {
    pub(super) fn release_preparation(&mut self) {
        let mut registry = self.service.registry();
        if !registry
            .replays
            .get(&self.receipt.key)
            .is_some_and(|current| Arc::ptr_eq(current, &self.replay))
        {
            return;
        }
        registry.remove_replay(&self.receipt.key, &self.replay);
        if let Some(previous) = self
            .previous_replay
            .take()
            .filter(|replay| replay.retained(Instant::now()))
        {
            registry.replays.insert(self.receipt.key.clone(), previous);
        }
        if let Some(key) = self.key.take() {
            let drop_unbudgeted_parked = registry.turns.get_mut(&key).is_some_and(|turn| {
                turn.claimed = false;
                // 仅对因 history_budget 耗尽而走软记账停放的原轮，在确认持久化停放后降级移除大块历史，
                // 同时保留轻量 ParkedSideQuery 维持未消费前的侧路解绑资格。
                turn.unbudgeted_history && turn.parked_batch.is_some()
            });
            if drop_unbudgeted_parked {
                registry.demote_unbudgeted_parked_turn(&key);
            } else if let Some(entry) = registry.parked_side_queries.get_mut(&key) {
                entry.claimed = false;
            }
        }
    }

    pub(super) async fn restore_unsent(&mut self) -> Result<(), AppError> {
        // 已知未发送时，外层失败收口无权把本次记录升级为模型执行失败。
        self.settled = true;
        self.service
            .receipts
            .restore_unsent(
                &self.receipt,
                &self.replay.request_id,
                self.fresh_batch.is_some(),
            )
            .await?;
        self.replay.discard_runtime_contents();
        self.release_preparation();
        Ok(())
    }

    pub(super) fn release_original_turn(&mut self) {
        if let Some(key) = self.key.take() {
            let mut registry = self.service.registry();
            registry.turns.remove(&key);
            registry.parked_side_queries.remove(&key);
        }
        self.previous_replay = None;
    }

    /// 原监督器已退出时释放内存工具轮并登记可信收口，持久回执随后可按历史接续。@return 无。
    pub(super) async fn retire_missing_source(&mut self) {
        self.release_original_turn();
        if self
            .service
            .receipts
            .source_closed(&self.receipt.key, &self.receipt.source)
            .await
            .is_err()
        {
            tracing::warn!(request_id = %self.replay.request_id, "AGY已退出原工具轮的持久回执待核对");
        }
    }

    pub(super) fn original_tui_snapshot(&self) -> Option<AgyAccessSnapshot> {
        if self.used_history || self.independent_history {
            return None;
        }
        self.service
            .registry()
            .turns
            .get(self.key.as_ref()?)?
            .tui_snapshot
            .clone()
    }

    /// 判断当前热续轮对应的原作业和通道是否共同启用了受管刷新代理。
    /// @return 是否具备受管刷新热续轮能力。
    pub(super) fn uses_credential_relay(&self) -> bool {
        if self.used_history || self.independent_history {
            return false;
        }
        let Some(key) = self.key.as_ref() else {
            return false;
        };
        self.service
            .registry()
            .turns
            .get(key)
            .is_some_and(|turn| {
                turn.tui_snapshot.is_some()
                    && turn.tui_credential_relay
                    && turn.transport.agy_credential_relay()
            })
    }

    /// 在持锁时间极短的前提下读取原 TUI 快照与受管刷新标记，供 `finish()` 前无锁预解析新代次。
    /// @return `(原快照, 是否可受管刷新)`；非热续轮或已进入历史路径时为空。
    pub(super) fn tui_snapshot_for_relay_check(&self) -> Option<(AgyAccessSnapshot, bool)> {
        if self.history_only || self.used_history || self.independent_history {
            return None;
        }
        let registry = self.service.registry();
        let turn = registry.turns.get(self.key.as_ref()?)?;
        if turn.mode != AgyToolContinuationMode::Claim {
            return None;
        }
        let snapshot = turn.tui_snapshot.clone()?;
        let relay = turn.tui_credential_relay && turn.transport.agy_credential_relay();
        Some((snapshot, relay))
    }

    pub(super) fn is_text_history(&self) -> bool {
        self.fresh_batch
            .as_ref()
            .is_some_and(|key| key.text_history)
    }

    // 独立历史另建原生工作区，不再是原会话追问；发送器拒绝两者同时声明。
    pub(super) fn tui_tool_followup(&self) -> bool {
        !self.independent_history && self.verified_tool_input()
    }

    // 输入归属在切换到独立历史后仍然成立。只对发送器的互斥标志应用独立工作区限制。
    pub(super) fn verified_tool_input(&self) -> bool {
        self.followup_system.is_some()
    }

    pub(super) fn tui_tool_history_verified(&self) -> bool {
        self.tui_tool_followup()
    }

    pub(super) fn tui_history_fork(&self) -> Option<&AppError> {
        self.fresh_batch.as_ref()?.history_fork.as_ref()
    }

    pub(super) async fn finish_success(&mut self) {
        self.settled = true;
        // 本轮续接已成功交付，立即释放原工具轮及可能占用的 history_budget 许可，避免普通正文收口后滞留至 3600s 到期。
        self.release_original_turn();
        if !matches!(
            self.service
                .receipts
                .transition(
                    &self.receipt.key,
                    &self.replay.request_id,
                    "sending",
                    "success",
                )
                .await,
            Ok(true)
        ) {
            tracing::warn!(request_id = %self.replay.request_id, "AGY已交付响应的成功回执待核对");
        }
        if self.is_text_history() && !self.replay.text_history_readable() {
            self.release_preparation();
        }
    }

    pub(super) async fn finish_failure(&mut self, phase: &str) -> Result<(), AppError> {
        self.release_original_turn();
        if phase != "retry" {
            self.replay.discard_runtime_contents();
        }
        self.service
            .receipts
            .transition(
                &self.receipt.key,
                &self.replay.request_id,
                "sending",
                phase,
            )
            .await?;
        if phase == "orphaned" {
            self.receipt.source_closed = true;
        }
        self.settled = true;
        if self.is_text_history() {
            self.release_preparation();
        }
        Ok(())
    }

    pub(super) async fn finish(
        &mut self,
        token_id: i64,
        protocol: ResponseProtocol,
        body: &Value,
        system_context: &[messages::TurnSystemContext],
        deadline: Instant,
        gif_frames: bool,
        relay_ready: bool,
    ) -> Result<(), AppError> {
        if self.history_only {
            return Ok(());
        }
        let key = self
            .key
            .as_ref()
            .ok_or(AppError::AgyToolReplayUnavailable)?;
        let batch = ToolBatch::read(body)?.ok_or_else(|| tool_mismatch(None))?;
        let media = requested_media(body, matches!(protocol, ResponseProtocol::Messages))?;
        // 当轮系统文本也影响原热进程能否继续，因此这里仍计入后缀。
        let has_suffix = has_user_suffix(batch.contents, &[], |part| {
            user_text_part(part).is_some_and(|text| !text.trim().is_empty())
                || is_user_image_part(part)
        });
        let (
            transport,
            previous,
            finished,
            previous_deadline,
            history_closed,
            mut original_policy,
            park_tui,
        ) = {
            let mut registry = self.service.registry();
            let turn = registry
                .turns
                .get_mut(key)
                .ok_or(AppError::AgyToolReplayUnavailable)?;
            // 热回填发送控制请求或切换停放前先核对原工具轮绑定是否支持 PDF 渲染，
            // 防止旧钉选 V2 内核提前暂存原始回填、污染等待轮状态。
            if turn.receipt_body.is_none() {
                ensure_agy_pdf_render_capability(&media, &turn.transport)?;
            }
            let hot_followup = has_suffix
                && batch.has_plain_text_suffix()
                && turn
                    .tui_text_followup_system
                    .as_ref()
                    .is_some_and(|expected| {
                        turn.system_prompt_policy.use_native_defaults
                            || (!system_context.iter().any(|span| {
                                span.start < span.end && span.message > batch.model_index
                            }) && *expected == receipts::digest(&body["systemInstruction"]))
                    });
            let (park_tui, park_reason) = if turn.history_closed.is_some()
                && let Some(snapshot) = turn.tui_snapshot.as_ref()
            {
                should_park_tui_turn(
                    snapshot,
                    runtime_transport::now_ms(),
                    turn.tui_credential_relay,
                    turn.transport.agy_credential_relay(),
                    relay_ready,
                    turn.receipt_body.is_some(),
                    has_suffix,
                    hot_followup,
                )
            } else {
                (false, None)
            };
            if park_tui && turn.mode == AgyToolContinuationMode::Claim {
                tracing::info!(
                    account_id = turn.account.id,
                    previous_request_id = %turn.previous_request_id,
                    park_reason = park_reason.unwrap_or("unknown"),
                    tui_credential_relay = turn.tui_credential_relay,
                    relay_ready,
                    "AGY热续轮切换为停放并走历史接续"
                );
                // 续轮客户端已经到达并即将消费原工具轮，优先软记账不阻塞 tuiPark，
                // 避免全局停放预算被其他长驻停放会话占满时将正在接续的请求硬拒 503 并让原热进程空等 150s。
                match self.service.reserve_history(
                    &turn.contents,
                    turn.runtime_contents.as_ref(),
                    turn.pending_tool_bytes,
                ) {
                    Ok(permit) => {
                        turn._history_bytes = Some(permit);
                        turn.unbudgeted_history = false;
                    }
                    Err(_) => {
                        turn._history_bytes = None;
                        turn.unbudgeted_history = true;
                    }
                }
                turn.mode = AgyToolContinuationMode::History;
            }
            self.mode = turn.mode;
            (
                turn.transport.clone(),
                turn.previous_request_id.clone(),
                turn.receipt_body.is_some(),
                turn.deadline,
                turn.history_closed.clone(),
                if turn.tui_revision.is_some() {
                    turn.system_prompt_policy.clone()
                } else {
                    let mut policy = AgySystemPromptPolicy::default();
                    policy.use_native_defaults = turn.account.ignore_client_system_prompt;
                    policy
                },
                turn.tui_snapshot.is_some()
                    && turn.mode == AgyToolContinuationMode::History
                    && !self.receipt.scope.starts_with(TUI_PARKED_SCOPE),
            )
        };
        if !finished || self.mode == AgyToolContinuationMode::History {
            let mut runtime_body = || -> Result<Value, AppError> {
                let mut runtime_body = body.clone();
                if let Some(contents) = self.runtime_contents.as_deref() {
                    runtime_body["contents"] = contents.clone();
                }
                // 原轮用实际发送的前缀认领回执。新模型提交在当前账号设置下另行组装。
                agy_model_body(
                    runtime_body,
                    &mut original_policy,
                    system_context,
                    transport.is_agy_tui() && matches!(protocol, ResponseProtocol::Messages),
                )
            };
            let until = deadline.min(previous_deadline);
            self.used_history = match self.mode {
                AgyToolContinuationMode::Claim => {
                    match transport
                        .finish_agy_tools(&previous, token_id, runtime_body()?, until, gif_frames)
                        .await
                    {
                        Ok(()) => false,
                        Err(
                            error @ (AppError::AgyToolTurnFailed
                            | AppError::AgyToolTurnMissing
                            | AppError::ServiceUnavailable(_)),
                        ) if history_closed.is_some() && !is_pdf_renderer_unavailable(&error) => {
                            // 客户端恰于 150s 热等临界抵达时，监督器可能刚完成主动停放并关闭热进程；
                            // 仅在有界窗口内等到原流持久化 source_parked 后的停放证明信号，才无感切走历史接续。
                            let close_until = until.min(Instant::now() + AGY_JOB_CLOSE_LIMIT);
                            if !wait_for_history_closure(history_closed, close_until).await {
                                return Err(error);
                            }
                            self.mode = AgyToolContinuationMode::History;
                            self.receipt.scope = receipt_scope(
                                TUI_PARKED_SCOPE,
                                self.replay.session_scope.as_deref(),
                            );
                            true
                        }
                        Err(error) => return Err(error),
                    }
                }
                AgyToolContinuationMode::History => {
                    let until = if park_tui {
                        until.min(Instant::now() + AGY_JOB_CLOSE_LIMIT)
                    } else {
                        until
                    };
                    if park_tui
                        && history_closed
                            .as_ref()
                            .is_some_and(|signal| !*signal.borrow())
                    {
                        // 控制请求可能丢回包。只有原流的持久停放证明能授予历史接续。
                        let transport = transport.clone();
                        tokio::spawn(async move {
                            let _ = transport
                                .finish_agy_tools(
                                    &previous,
                                    token_id,
                                    json!({"tuiPark":true}),
                                    until,
                                    false,
                                )
                                .await;
                        });
                    }
                    if !wait_for_history_closure(history_closed, until).await {
                        return Err(AppError::ServiceUnavailable("AGY原工具轮关闭未确认".into()));
                    }
                    if park_tui {
                        self.receipt.scope =
                            receipt_scope(TUI_PARKED_SCOPE, self.replay.session_scope.as_deref());
                    }
                    true
                }
                AgyToolContinuationMode::ClaimWithHistory => {
                    let finish = transport.finish_agy_tools(
                        &previous,
                        token_id,
                        runtime_body()?,
                        until,
                        gif_frames,
                    );
                    tokio::pin!(finish);
                    // 旧轮退出证明和领取回执在不同流上到达。兜底仍持有同一次回填的提交权。
                    tokio::select! {
                        biased;
                        closed = wait_for_history_closure(history_closed.clone(), until) => {
                            if !closed {
                                finish.await?;
                            }
                            closed
                        }
                        result = &mut finish => {
                            match result {
                                Ok(()) => false,
                                Err(
                                    error @ (AppError::AgyToolTurnFailed
                                    | AppError::ServiceUnavailable(_)
                                    | AppError::BadRequest(_)),
                                ) if !is_pdf_renderer_unavailable(&error) => {
                                    if !wait_for_history_closure(history_closed, until).await {
                                        return Err(error);
                                    }
                                    true
                                }
                                Err(error) => return Err(error),
                            }
                        }
                    }
                }
            };
            let mut registry = self.service.registry();
            let turn = registry
                .turns
                .get_mut(key)
                .ok_or(AppError::AgyToolReplayUnavailable)?;
            // 领取回执有副作用，发送前失败的重试仍需匹配同一正文。
            if !self.used_history {
                turn.receipt_body = Some(body.clone());
            }
        }
        Ok(())
    }

    // tools_finished 只表示结果已暂存。原轮随后仍可能主动停放，必须等同一批次的关闭证明持久化。
    pub(super) async fn adopt_parked_source(&mut self, deadline: Instant) -> bool {
        if self.used_history
            || self.independent_history
            || self.history_only
            || self.key.as_deref() != Some(self.receipt.source.as_str())
        {
            return false;
        }
        let signal = self
            .service
            .registry()
            .turns
            .get(&self.receipt.source)
            .filter(|turn| turn.tui_snapshot.is_some() && turn.claimed)
            .and_then(|turn| turn.history_closed.clone());
        if !wait_for_history_closure(signal, deadline.min(Instant::now() + AGY_JOB_CLOSE_LIMIT))
            .await
            || !self
                .service
                .registry()
                .turns
                .get(&self.receipt.source)
                .is_some_and(|turn| turn.parked_batch.as_ref() == Some(&self.receipt.key))
        {
            return false;
        }
        self.mode = AgyToolContinuationMode::History;
        self.used_history = true;
        self.receipt.source_closed = true;
        self.receipt.scope = receipt_scope(TUI_PARKED_SCOPE, self.replay.session_scope.as_deref());
        true
    }

    pub(super) async fn begin_submission(
        &mut self,
        attempt_id: &str,
        deadline: Instant,
    ) -> Result<(), AppError> {
        ensure_generation_time(deadline)?;
        if self
            .replay
            .cutover
            .as_ref()
            .is_some_and(InferenceCutover::is_cancelled)
        {
            return Err(AppError::AgyToolReplayUnavailable);
        }
        // 沿历史路径取得发送权时（原热轮已确认收口或随重启缺失），原子落盘 source_closed=1，
        // 避免后续失败、退回或跨请求恢复保留陈旧的 source_closed=0。
        let started = loop {
            let scope = receipt_scope(&self.receipt.scope, self.replay.session_scope.as_deref());
            let result = self
                .service
                .receipts
                .start_sending(
                    &self.receipt,
                    self.fresh_batch.as_ref(),
                    &self.replay.request_id,
                    &self.replay.body_key,
                    &scope,
                    self.used_history,
                    self.replay.submitted_input.get(),
                )
                .await;
            // 停放先将 waiting 改为 parked ready 时，仅允许原认领者以新作用域重试一次 CAS。
            if matches!(result, Ok(false))
                && self
                    .service
                    .registry()
                    .turns
                    .get(&self.receipt.source)
                    .is_some_and(|turn| turn.parked_batch.as_ref() == Some(&self.receipt.key))
                && self.adopt_parked_source(deadline).await
            {
                continue;
            }
            break result;
        };
        let started = match started {
            Ok(started) => started,
            Err(error) => {
                // 写入回包未知，但这条本地路径尚未调用 sender，按本次所有者安全撤销。
                self.restore_unsent().await?;
                return Err(error);
            }
        };
        if !started {
            if self.is_text_history() {
                return Err(text_history_conflict());
            }
            if let Some(key) = self
                .fresh_batch
                .as_ref()
                .filter(|key| key.followup.is_some())
                && let Some(owner) = self.service.receipts.find(key).await?
            {
                return Err(continuation_terminal(&owner, "原追问已由其它请求领取"));
            }
            return Err(continuation_terminal(
                &self.receipt,
                "原工具批次的发送权已变化",
            ));
        }
        if self.used_history {
            self.receipt.source_closed = true;
        }
        self.replay.set_sender_deadline(deadline);
        self.replay.mark_sending(attempt_id);
        if let Err(error) = ensure_generation_time(deadline) {
            self.restore_unsent().await?;
            return Err(error);
        }
        if self
            .replay
            .cutover
            .as_ref()
            .is_some_and(InferenceCutover::is_cancelled)
        {
            self.restore_unsent().await?;
            return Err(AppError::AgyToolReplayUnavailable);
        }
        if let Some(contents) = self.runtime_contents.take() {
            // V2 恢复不限次数，每次实际派发都保留同一份历史，供下一次确认收口后的恢复使用。
            self.service.keep_recovery_history(&self.replay, contents);
        }
        let service = Arc::downgrade(&self.service);
        let replay = Arc::downgrade(&self.replay);
        let deadline = self.replay.deadline();
        let receipt_deadline = self.replay.receipt_deadline();
        let key = self.receipt.key.clone();
        let text_history = self.is_text_history();
        tokio::spawn(async move {
            sleep_until(deadline).await;
            if let Some(response) = replay.upgrade() {
                response.expire_frames();
                if text_history && !response.pending() {
                    // 普通续问的成功回执仍在账本。响应到期即可释放进程内重读预算。
                    if let Some(service) = service.upgrade() {
                        service.registry().remove_replay(&key, &response);
                    }
                    return;
                }
            }
            sleep_until(
                deadline + AGY_JOB_CLOSE_LIMIT + Duration::from_secs(AGY_REQUEST_SECONDS as u64),
            )
            .await;
            if let Some(response) = replay.upgrade() {
                response.discard_runtime_contents();
            }
            sleep_until(receipt_deadline).await;
            if let (Some(service), Some(replay)) = (service.upgrade(), replay.upgrade()) {
                service.registry().remove_replay(&key, &replay);
            }
        });
        Ok(())
    }
}

pub(super) async fn wait_for_history_closure(signal: Option<watch::Receiver<bool>>, until: Instant) -> bool {
    let Some(mut signal) = signal else {
        return false;
    };
    matches!(
        timeout_at(until, signal.wait_for(|closed| *closed)).await,
        Ok(Ok(_))
    ) && Instant::now() < until
}

pub(super) fn ensure_generation_time(deadline: Instant) -> Result<(), AppError> {
    if Instant::now() >= deadline {
        return Err(AppError::AdmissionLimited { retry_after: 1 });
    }
    Ok(())
}

/// 无预算许可的已停放工具轮释放大块历史正文后保留的轻量侧路解绑元数据（不含历史或传输载荷）。
pub(super) struct ParkedSideQuery {
    pub(super) token_id: i64,
    pub(super) session_scope: Option<String>,
    pub(super) base_session_scope: Option<String>,
    pub(super) deadline: Instant,
    pub(super) parked_batch: String,
    pub(super) claimed: bool,
    pub(super) cutover: Option<InferenceCutover>,
}

#[derive(Default)]
pub(super) struct ToolRegistry {
    pub(super) turns: HashMap<String, ToolTurn>,
    pub(super) parked_side_queries: HashMap<String, ParkedSideQuery>,
    pub(super) replays: HashMap<String, Arc<ToolReplay>>,
    /// 跨请求记忆：排空蓝组执行中的原 attempt 集合（有界 1024 条 / 600s TTL），
    /// 确保绿组连续收到多次同文 503 重试时，对已在蓝组 `sending -> success` 成功的同一尝试始终禁止派生后继键双发。
    pub(super) draining_watched_attempts: HashMap<String, Instant>,
}

impl ToolRegistry {
    /// 登记排空蓝组正在处理的尝试 ID，并清理过期条目控制内存上限。
    /// @param attempt 原回执 `attempt` 标识。@return 无。
    pub(super) fn record_draining_attempt(&mut self, attempt: &str) {
        let now = Instant::now();
        let ttl = Duration::from_secs(600);
        self.draining_watched_attempts
            .retain(|_, recorded| now.saturating_duration_since(*recorded) < ttl);
        if self.draining_watched_attempts.len() >= 1024
            && !self.draining_watched_attempts.contains_key(attempt)
        {
            if let Some(oldest) = self
                .draining_watched_attempts
                .iter()
                .min_by_key(|(_, at)| **at)
                .map(|(k, _)| k.clone())
            {
                self.draining_watched_attempts.remove(&oldest);
            }
        }
        self.draining_watched_attempts
            .insert(attempt.to_owned(), now);
    }

    /// 核验该 `attempt` 是否曾在排空蓝组观测过（有效期内返回 true）。
    /// @param attempt 回执 `attempt` 标识。@return 是否命中跨请求防重记录。
    pub(super) fn is_draining_attempt(&mut self, attempt: &str) -> bool {
        let now = Instant::now();
        let ttl = Duration::from_secs(600);
        self.draining_watched_attempts
            .retain(|_, recorded| now.saturating_duration_since(*recorded) < ttl);
        self.draining_watched_attempts.contains_key(attempt)
    }

    pub(super) fn remove_replay(&mut self, key: &str, replay: &Arc<ToolReplay>) {
        if self
            .replays
            .get(key)
            .is_some_and(|current| Arc::ptr_eq(current, replay))
        {
            self.replays.remove(key);
        }
    }

    /// 移除无预算许可的已停放原工具轮以释放大块历史载荷，仅保留轻量元数据供侧路查询解绑核对。
    /// @param source 原工具轮的请求 ID 键。
    /// @return 无。
    pub(super) fn demote_unbudgeted_parked_turn(&mut self, source: &str) {
        let Some(turn) = self.turns.remove(source) else {
            return;
        };
        if let Some(parked_batch) = turn.parked_batch
            && turn.deadline > Instant::now()
            && !turn
                .cutover
                .as_ref()
                .is_some_and(InferenceCutover::is_cancelled)
        {
            self.parked_side_queries.insert(
                source.to_owned(),
                ParkedSideQuery {
                    token_id: turn.token_id,
                    session_scope: turn.session_scope,
                    base_session_scope: turn.base_session_scope,
                    deadline: turn.deadline,
                    parked_batch,
                    claimed: false,
                    cutover: turn.cutover,
                },
            );
        }
    }
}
