//! GeminiService 模型路由、凭据准备与生成规划实现。

use super::*;

impl GeminiService {
    pub(super) async fn continuation(
        self: &Arc<Self>,
        token: &ApiToken,
        model: &str,
        body: &Value,
        system_context: &[messages::TurnSystemContext],
        explicit_session: Option<&str>,
        protocol: ResponseProtocol,
        user_followup: bool,
        request_id: &str,
        deadline: Instant,
        cutover: Option<InferenceCutover>,
    ) -> Result<Option<Continuation>, AppError> {
        self.continuation_with_scope(
            token,
            model,
            body,
            system_context,
            explicit_session,
            protocol,
            user_followup,
            request_id,
            deadline,
            cutover,
            false,
        )
        .await
    }

    pub(super) async fn continuation_with_scope(
        self: &Arc<Self>,
        token: &ApiToken,
        model: &str,
        body: &Value,
        system_context: &[messages::TurnSystemContext],
        mut explicit_session: Option<&str>,
        protocol: ResponseProtocol,
        user_followup: bool,
        request_id: &str,
        deadline: Instant,
        cutover: Option<InferenceCutover>,
        allow_unbound_origin: bool,
    ) -> Result<Option<Continuation>, AppError> {
        let Some(batch) = ToolBatch::read(body)? else {
            return Ok(None);
        };
        let mut key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
        let paired = batch.pair(&batch.calls).is_some();
        let mut receipt = self.receipts.find(&key).await?;
        // 升级前的回执按原身份接续。会话作用域规则同时变化，旧回执落在其它作用域时按历史资料处理。
        let legacy_receipt = key.adopt_legacy(receipt.as_ref());
        let allowed = token.allowed_account_ids();
        let blocked = token.blocked_account_ids();
        let eligible = |account_id| {
            !blocked.contains(&account_id) && (allowed.is_empty() || allowed.contains(&account_id))
        };
        // 无显式会话头的匿名首轮工具链以无会话 scope="tui:" 登记；第 2 轮已具备多轮派生会话键，
        // 命中该匿名首轮回执时沿无会话作用域收口原热链，不跨显式会话头认领。
        if allow_unbound_origin
            && let Some(entry) = receipt.as_ref()
            && entry.token == token.id
            && eligible(entry.account)
            && is_unbound_receipt_scope(&entry.scope)
        {
            explicit_session = None;
        }
        // 客户端把上次分开的用户消息合并回贴时，按已核对的原调用 ID 与完整分片接回热进程。
        // 否则唯一的发送名额仍被原工具轮占用，独立历史只能等待原轮停放。
        if matches!(protocol, ResponseProtocol::Messages)
            && let Some(entry) = receipt.as_ref()
            && entry.key != key.exact
            && entry.shape == key.shape
            && matches!(entry.phase.as_str(), "waiting" | "ready")
            && entry.scope.starts_with("tui:")
            && entry.token == token.id
            && eligible(entry.account)
            && entry.scope == receipt_scope(&entry.scope, explicit_session)
            && self
                .registry()
                .turns
                .get(&entry.source)
                .is_some_and(|turn| {
                    turn.tui_revision.is_some()
                        && match_tool_turn(turn, model, &batch, protocol).is_some()
                })
        {
            key.exact = entry.key.clone();
        }
        // Gemini 无 ID 中转（如 new-api）按 prefix_key 命中带 ID 登记的原 V2 回执时，
        // 提前在 edited_history 之前归并到原批次主键，走热认领或停放检查点恢复而非误入冷分叉。
        if matches!(protocol, ResponseProtocol::Gemini)
            && batch.calls.iter().any(|call| call.get("id").is_none())
            && let Some(entry) = receipt.as_ref()
            && entry.key != key.exact
            && entry.shape == key.shape
            && matches!(entry.phase.as_str(), "waiting" | "ready")
            && entry.scope.starts_with("tui:")
            && entry.token == token.id
            && eligible(entry.account)
            && entry.scope == receipt_scope(&entry.scope, explicit_session)
            && batch.matches_signatures(&entry.signatures)
            && {
                let registry = self.registry();
                match registry.turns.get(&entry.source) {
                    Some(turn) => {
                        turn.tui_revision.is_some()
                            && match_tool_turn(turn, model, &batch, protocol).is_some()
                    }
                    // 跨网关并发或停放/重启后本地无内存热轮：本条回执已通过唯一 prefix_key、
                    // token、eligible、scope、shape 与 signatures 全量核验，归并原主键走原批次 DB CAS 互斥，
                    // 防止无热轮网关另起 history_fork 导致跨网关双发（P0-1）。
                    None => true,
                }
            }
        {
            key.exact = entry.key.clone();
        }
        if receipt.is_none() && batch.calls.iter().any(|call| call.get("id").is_none()) {
            // 旧无 ID 中转按原生参数摘要登记。等价值换了表示（如补全默认 role 或注入占位签名）时，
            // 仍可用已授权的唯一活跃批次定位。
            let original = {
                let registry = self.registry();
                let mut candidates = registry.turns.values().filter(|turn| {
                    turn.tui_revision.is_some()
                        && turn.token_id == token.id
                        && eligible(turn.account.id)
                        && (turn.session_scope.as_deref() == explicit_session
                            || allow_unbound_origin && turn.session_scope.is_none())
                        && !turn.physical_closed
                        && turn.deadline > Instant::now()
                        && match_tool_turn(turn, model, &batch, protocol).is_some()
                });
                let original = candidates.next();
                (candidates.next().is_none())
                    .then(|| {
                        original.and_then(|turn| {
                            turn.contents.as_array().map(|prefix| {
                                (
                                    BatchKey::new(token.id, model, prefix, &turn.calls),
                                    turn.session_scope.is_none(),
                                )
                            })
                        })
                    })
                    .flatten()
            };
            if let Some((original, unbound_turn)) = original
                && let Some(found) = self.receipts.find(&original).await?
            {
                if allow_unbound_origin && unbound_turn {
                    explicit_session = None;
                }
                key = original;
                receipt = Some(found);
            }
        }
        // 原批次可能已停放或换过进程，按发布时的标记核对，避免账号改值使回执重读失效。
        let body_key = if let Some(options) = receipt.as_ref().and_then(|r| r.client_extensions) {
            extension_body_key(
                body,
                system_context,
                Some(&batch),
                matches!(protocol, ResponseProtocol::Messages).then_some(options),
            )
        } else {
            batch.body_key(token.id, model, body)?
        };
        let mismatch = || tool_mismatch(Some(batch.contents.len() - 1));
        let validate_receipt = |receipt: &Receipt| {
            if receipt.token != token.id
                || !eligible(receipt.account)
                || !receipt.scope.is_empty() && receipt.scope != receipt_scope(&receipt.scope, explicit_session)
            {
                return Err(mismatch());
            }
            if receipt.shape != key.shape || !receipt.body.is_empty() && receipt.body != body_key {
                return if receipt.scope.starts_with("tui:") && paired {
                    let reason = if receipt.phase == "success" {
                        "原工具续答已完成，本次回填与成功记录不同，请保留原结果并追加新问题"
                    } else {
                        "本次历史与原提交不同，原尝试状态待核对"
                    };
                    Err(continuation_terminal(receipt, reason))
                } else {
                    Err(mismatch())
                };
            }
            if (!receipt.body.is_empty() && receipt.phase != "retry")
                || batch.matches_signatures(&receipt.signatures)
            {
                return Ok(());
            }
            let registry = self.registry();
            let active_claim = matches!(protocol, ResponseProtocol::Gemini)
                && registry.turns.get(&receipt.source).is_some_and(|turn| {
                    !turn.strict_signatures
                        && (!turn.physical_closed || turn.receipt_body.is_some())
                        && turn.deadline > Instant::now()
                        && match_tool_turn(turn, model, &batch, protocol).is_some()
                });
            let trusted_history = receipt.phase == "retry"
                && registry.replays.get(&receipt.key).is_some_and(|replay| {
                    replay.request_id == receipt.attempt && replay.runtime_contents().is_some()
                });
            if active_claim || trusted_history {
                Ok(())
            } else {
                Err(mismatch())
            }
        };
        if let Some(entry) = receipt.as_ref().filter(|entry| {
            entry.phase == "sending"
                && (entry.body == body_key
                    || entry.recovered
                        && paired
                        && entry.scope.starts_with("tui:")
                        && matches!(protocol, ResponseProtocol::Messages))
                && entry.token == token.id
                && eligible(entry.account)
                && entry.scope == receipt_scope(&entry.scope, explicit_session)
        }) {
            let replay = self.registry().replays.get(&entry.key).cloned();
            // 读到 sending 后，后台可能已结算并终结或摘除重放。
            if replay
                .as_ref()
                .is_none_or(|replay| replay.is_closing(Instant::now()) || !replay.pending())
            {
                if let Some(replay) = replay {
                    replay
                        .wait_terminal(deadline.min(Instant::now() + AGY_JOB_CLOSE_LIMIT))
                        .await;
                    if replay.pending() {
                        return Err(AppError::AgyToolReplayUnavailable);
                    }
                }
                receipt = self.receipts.find(&key).await?;
            }
        }
        let has_suffix = has_followup_after_results(batch.contents, system_context);
        let user_input = user_followup && has_suffix;
        // 压缩等派生作用域会原样保留被中断的旧工具对。仅按调用 ID 别名命中同令牌其它作用域的回执时，
        // 这组调用和结果是已执行的历史资料：原回执、原作业及其响应缓存仍归原作用域，本次按完整历史独立生成。
        let foreign_history = explicit_session.is_some()
            && matches!(protocol, ResponseProtocol::Messages)
            && receipt.as_ref().is_some_and(|entry| {
                (entry.key != key.exact || legacy_receipt)
                    && entry.token == token.id
                    && eligible(entry.account)
                    && entry.scope != receipt_scope(&entry.scope, explicit_session)
            });
        let scoped_replay = |entry: &Receipt| self.scoped_tool_replay(entry, explicit_session);
        // 工具源关闭不代表其后的回填生成已收口。同会话按调用 ID 找回的批次也要核对本次提交，
        // 避免改动更早的对话就能重复派发。跨作用域的压缩历史仍沿 foreign_history 处理。
        let submitted = receipt.as_ref().filter(|entry| {
            matches!(protocol, ResponseProtocol::Messages)
                && explicit_session.is_some()
                && entry.token == token.id
                && eligible(entry.account)
                && entry.scope.starts_with("tui:")
                && entry.scope == receipt_scope(&entry.scope, explicit_session)
                && (matches!(entry.phase.as_str(), "sending" | "failed" | "retry")
                    || entry.phase == "success" && entry.recovered)
                && !entry.body.is_empty()
                && entry.body != body_key
        });
        let verified_followup = if let Some(entry) = submitted
            && (user_input || entry.phase == "retry" || entry.recovered)
            && paired
            && entry.shape == key.shape
            && batch.matches_signatures(&entry.signatures)
        {
            let previous = match scoped_replay(entry)
                .filter(|replay| replay.body_key == entry.body)
                .and_then(|replay| replay.submitted_input.get().copied())
            {
                Some(input) => Some(input),
                None => self.receipts.submitted_input(entry).await?,
            };
            if let Some(previous) = previous {
                // V2 retry 由本次尝试的物理收口及历史可恢复证明产生。旧结果和实质输入相同
                // 时沿原批次 CAS 重试，让动态系统词和请求选项随本次发送更新。
                if (entry.phase == "retry" || entry.recovered)
                    && entry.key == key.exact
                    && batch.submitted_input(system_context, None) == Some(previous)
                {
                    if entry.phase == "retry" {
                        return Ok(Some(Continuation::History(key, body_key, receipt)));
                    }
                    // 恢复成功后，旧版请求和更新过元数据的版本共用这个已完成的响应。
                    if let Some(replay) = scoped_replay(entry)
                        .filter(|r| r.body_key == entry.body && r.text_history_readable())
                    {
                        return Ok(Some(Continuation::Replay(replay.into())));
                    }
                    if entry.phase == "success" {
                        return Err(AppError::AgyToolResponseExpired);
                    }
                }
                user_input
                    && batch.submitted_input(system_context, Some(previous.count)) == Some(previous)
            } else {
                // 升级前的老回执只有全文摘要。旧工具的停放并不确认本次生成结果。
                let appended =
                    user_input && batch.matches_previous_input(body, system_context, &entry.body);
                if !appended && entry.phase == "retry" && entry.key == key.exact {
                    // 仅 retry 已确认本次物理退出且历史可恢复。按原批次发送权导入当前完整历史，
                    // 不把本次正文当作已核实的旧输入，亦不向原进程再次交付工具结果。
                    return Ok(Some(Continuation::History(key, body_key, receipt)));
                }
                appended
            }
        } else {
            false
        };
        let known_tui = receipt
            .as_ref()
            .is_some_and(|entry| entry.scope.starts_with("tui:"));
        if (known_tui
            || explicit_session.is_some() && matches!(protocol, ResponseProtocol::Messages))
            && paired
            && (known_tui || foreign_history || user_input || !has_suffix)
            && (foreign_history
                || receipt.as_ref().is_none_or(|entry| {
                    entry.token == token.id
                        && eligible(entry.account)
                        && entry.scope == receipt_scope(&entry.scope, explicit_session)
                        && !entry.scope.is_empty()
                        && (known_tui
                            || entry.shape == key.shape
                                && batch.matches_signatures(&entry.signatures))
                }))
        {
            let session = explicit_session.unwrap_or("");
            let readable = |entry: &Receipt, replay: &ToolReplay| {
                replay.body_key == body_key
                    && (replay.pending()
                        || entry.phase == "success" && replay.response_error().is_none())
            };
            let origin = receipt.as_ref().filter(|_| !foreign_history);
            // 旧版普通作用域也记录过 V2 尝试。实际发送后端要到现有账号绑定准备时才能确认。
            let fallback = origin.map_or_else(mismatch, |entry| {
                if !entry.body.is_empty() && entry.body != body_key {
                    return mismatch();
                }
                match entry.phase.as_str() {
                    "success" => AppError::AgyToolResponseExpired,
                    "failed" | "orphaned" => {
                        continuation_terminal(entry, "原尝试失败，不可恢复或收口未确认")
                    }
                    "sending" | "waiting" => {
                        continuation_terminal(entry, "原尝试未确认结束，暂不可安全重新提交")
                    }
                    _ => AppError::ServiceUnavailable("AGY 原工具轮需要原 V2 历史".into()),
                }
            });
            let fork = key.history_fork(session, &body_key, fallback, None);
            if let Some(previous) = self
                .resume_history_fork(
                    &fork,
                    &body_key,
                    token,
                    explicit_session,
                    deadline,
                    batch.contents.len() - 1,
                )
                .await?
            {
                return Ok(Some(previous));
            }
            if foreign_history && let Some(entry) = &receipt {
                let next = Receipt::new(
                    &fork,
                    entry.account,
                    tool_scope(true, explicit_session),
                    None,
                    batch.signature_keys().collect(),
                );
                return Ok(Some(Continuation::History(
                    fork.with_history_fork_detail(HistoryForkDiagnostic::simple("foreign_history")),
                    body_key,
                    Some(next),
                )));
            }
            if let Some(origin) = origin {
                let tui_owned = origin.scope.starts_with("tui:");
                // 父回填可能在独立追问开始后才结束。先找已认领的追问，再考虑可恢复的完整历史，
                // 避免父回执从 sending 转为 success 或 orphaned 后为同一问题再开一个分支。
                if verified_followup
                    || tui_owned
                        && user_input
                        && explicit_session.is_some()
                        && matches!(protocol, ResponseProtocol::Messages)
                        && matches!(origin.phase.as_str(), "success" | "orphaned")
                        && origin.body != body_key
                {
                    let next = tui_followup_key(
                        origin,
                        &key.exact,
                        &body_key,
                        &batch,
                        body,
                        system_context,
                    );
                    let result = self
                        .followup_continuation(next, origin, token, explicit_session, deadline)
                        .await?;
                    if verified_followup
                        || !matches!(&result, Continuation::History(_, _, Some(r)) if r.attempt.is_empty())
                    {
                        return Ok(Some(result));
                    }
                }
                let edited_history_detail =
                    if tui_owned && matches!(origin.phase.as_str(), "waiting" | "ready") {
                        let turn_diff = self.registry().turns.get(&origin.source).and_then(|turn| {
                            inspect_tool_turn_match(turn, model, &batch, protocol).err()
                        });
                        if let Some(detail) = turn_diff {
                            Some(detail)
                        } else if origin.shape != key.shape {
                            Some(HistoryForkDiagnostic::with_kind(
                                "edited_history",
                                "call_shape",
                            ))
                        } else if !batch.matches_signatures(&origin.signatures) {
                            Some(HistoryForkDiagnostic::with_kind(
                                "edited_history",
                                "call_signature",
                            ))
                        } else if origin.key != key.exact {
                            Some(HistoryForkDiagnostic::with_kind(
                                "edited_history",
                                "receipt_key_only",
                            ))
                        } else {
                            None
                        }
                    } else {
                        None
                    };
                let edited_history = edited_history_detail.is_some();
                // phase="orphaned" 仅在 V2 尝试确认物理收口后落盘，无需额外依赖 source_closed=1，
                // 以兼容升级前存量 DB 中遗留的 phase="orphaned" 且 source_closed=0 记录并自动恢复。
                // 同一输入的已恢复回复已在上面重读。原轮已成功且关闭后，裁剪前文或修订结果
                // 都只在独立工作区导入新历史，不向已完成的工具进程再次回填。
                let unavailable = origin.phase == "orphaned"
                    || origin.source_closed
                        && (origin.phase == "success"
                            || matches!(origin.phase.as_str(), "failed" | "retry")
                                && tui_owned
                                && origin.body != body_key
                                && submitted.is_none()
                            || origin.phase == "failed" && !tui_owned && origin.source.is_empty());
                let replay = scoped_replay(origin);
                if origin.phase == "success" && origin.recovered && origin.body == body_key {
                    // 热路径的恢复可以覆盖原回执。只允许重读这次已完成的恢复。
                    return replay
                        .filter(|replay| readable(origin, replay))
                        .map(ReplayHandle::from)
                        .map(Continuation::Replay)
                        .map(Some)
                        .ok_or(AppError::AgyToolResponseExpired);
                }
                if unavailable
                    && let Some(closing) = replay.as_ref().filter(|replay| {
                        readable(origin, replay) && replay.is_closing(Instant::now())
                    })
                {
                    // 原回执已结算但同文重放仍处于取消收口竞态窗口，有界等待终结后可直接转入历史分叉恢复。
                    closing
                        .wait_terminal(deadline.min(Instant::now() + AGY_JOB_CLOSE_LIMIT))
                        .await;
                    if closing.pending() {
                        return Err(AppError::AgyToolReplayUnavailable);
                    }
                }
                let different_live_input = user_input
                    && origin.body != body_key
                    && submitted.is_none()
                    && replay
                        .as_ref()
                        .is_some_and(|replay| replay.body_key != body_key && replay.pending());
                let unreadable = unavailable
                    && !replay
                        .as_ref()
                        .is_some_and(|replay| readable(origin, replay));
                if edited_history
                    && let Some(replay) = replay.as_ref().filter(|replay| replay.pending())
                {
                    if readable(origin, replay) {
                        return Ok(Some(Continuation::Replay(replay.clone().into())));
                    }
                    return Err(continuation_terminal(origin, "原工具轮正被另一笔请求领取"));
                }
                if edited_history || different_live_input || unreadable {
                    let mut next = Receipt::new(
                        &fork,
                        origin.account,
                        tool_scope(true, explicit_session),
                        None,
                        batch.signature_keys().collect(),
                    );
                    next.recovered = origin.phase == "orphaned";
                    let detail = if let Some(detail) = edited_history_detail {
                        detail
                    } else if different_live_input {
                        HistoryForkDiagnostic::simple("different_live_input")
                    } else if origin.phase == "orphaned" {
                        HistoryForkDiagnostic::simple("orphaned")
                    } else {
                        HistoryForkDiagnostic::simple("source_closed")
                    };
                    return Ok(Some(Continuation::History(
                        fork.with_history_fork_detail(detail),
                        body_key,
                        Some(next),
                    )));
                }
            }
        }
        if let Some(entry) = &receipt {
            if batch.archive_only {
                return Err(mismatch());
            }
            validate_receipt(entry)?;
        }
        if let Some(entry) = receipt.as_ref().filter(|entry| {
            explicit_session.is_some()
                && entry.key == key.exact
                && entry.phase == "waiting"
                && entry.scope.starts_with("tui:")
                && entry.body.is_empty()
                && batch.pair(&batch.calls).is_some()
        }) {
            let closing = {
                let registry = self.registry();
                registry.turns.get(&entry.source).and_then(|turn| {
                    if registry
                        .replays
                        .get(&entry.key)
                        .is_some_and(|replay| replay.retained(Instant::now()))
                    {
                        return None;
                    }
                    let parking = turn.tui_snapshot.is_some()
                        && turn.mode == AgyToolContinuationMode::History;
                    (turn.physical_closed || parking)
                        .then(|| (parking, turn.history_closed.clone()))
                })
            };
            if let Some((parking, signal)) = closing {
                if parking {
                    // 停放的原轮会先持久化关闭证明，再唤醒回填。
                    wait_for_history_closure(
                        signal,
                        deadline.min(Instant::now() + AGY_JOB_CLOSE_LIMIT),
                    )
                    .await;
                } else {
                    // 内存先观察到原作业收口时，用同一来源补齐持久回执。
                    self.receipts
                        .source_closed(&entry.key, &entry.source)
                        .await?;
                }
                receipt = self.receipts.find(&key).await?;
                if let Some(entry) = &receipt {
                    validate_receipt(entry)?;
                }
            }
        }
        let closed_history =
            |entry: &Receipt| entry.key == key.exact && entry.closed_tui_tool_source() && paired;
        let claim = {
            let mut registry = self.registry();
            let replay_key = receipt.as_ref().map_or(&key.exact, |receipt| &receipt.key);
            if let Some(replay) = registry.replays.get(replay_key)
                && replay.retained(Instant::now())
            {
                if !eligible(replay.account_id)
                    || replay
                        .session_scope
                        .as_deref()
                        .is_some_and(|session| Some(session) != explicit_session)
                {
                    return Err(mismatch());
                }
                if replay.body_key != body_key
                    || registry.turns.iter().any(|(id, turn)| {
                        receipt.as_ref().is_none_or(|receipt| id != &receipt.source)
                            && turn.token_id == token.id
                            && eligible(turn.account.id)
                            && !turn.physical_closed
                            && turn.deadline > Instant::now()
                            && turn
                                .session_scope
                                .as_deref()
                                .is_none_or(|scope| Some(scope) == explicit_session)
                            && match_tool_turn(turn, model, &batch, protocol).is_some()
                    })
                {
                    return Err(if paired && known_tui {
                        AppError::Conflict("AGY 原工具批次仍有未结算的提交".into())
                    } else {
                        mismatch()
                    });
                }
                // 已终结的 orphaned 回执不能继续重放失效的 503 ToolReplay，避免同文重试持续命中 tool_continuation。
                if receipt.as_ref().is_none_or(|receipt| {
                    !matches!(receipt.phase.as_str(), "retry" | "failed" | "orphaned")
                        || (receipt.phase == "orphaned" && replay.pending())
                        || replay.request_id != receipt.attempt
                }) {
                    return Ok(Some(Continuation::Replay(replay.clone().into())));
                }
            }
            let now = Instant::now();
            let matches: Vec<_> = registry
                .turns
                .iter()
                .filter_map(|(id, turn)| {
                    if turn.token_id != token.id
                        || !eligible(turn.account.id)
                        || turn.deadline <= now
                        || turn
                            .session_scope
                            .as_deref()
                            .is_some_and(|session| Some(session) != explicit_session)
                        || turn
                            .cutover
                            .as_ref()
                            .is_some_and(InferenceCutover::is_cancelled)
                        || turn.physical_closed
                            && turn.mode == AgyToolContinuationMode::Claim
                            && turn.receipt_body.is_none()
                    {
                        return None;
                    }
                    match_tool_turn(turn, model, &batch, protocol)
                        .map(|indices| (id.clone(), indices))
                })
                .collect();
            match (matches.as_slice(), &receipt) {
                ([(id, indices)], Some(receipt))
                    if &receipt.source == id
                        && matches!(receipt.phase.as_str(), "waiting" | "ready") =>
                {
                    let turn = registry.turns.get_mut(id).ok_or_else(mismatch)?;
                    if turn
                        .search
                        .as_ref()
                        .is_some_and(|search| search.active != 0)
                    {
                        return Err(AppError::AdmissionLimited { retry_after: 1 });
                    }
                    if turn.claimed {
                        return Err(continuation_terminal(receipt, "原工具轮正被另一笔请求领取"));
                    }
                    if let Some(received) = &turn.receipt_body
                        && received != body
                        && !(paired && turn.tui_revision.is_some())
                    {
                        let stored = ToolBatch::read(received)?.ok_or_else(mismatch)?;
                        if stored.body_key(token.id, model, received)? != body_key {
                            return Err(mismatch());
                        }
                    }
                    if turn.physical_closed
                        && turn.mode == AgyToolContinuationMode::Claim
                        && turn.search.is_none()
                        && closed_history(receipt)
                    {
                        // 原生侧暂存的回填已核对，已结束的热作业交给持久回执恢复。
                        return Ok(Some(Continuation::History(
                            key,
                            body_key,
                            Some(receipt.clone()),
                        )));
                    }
                    let replay = self.new_replay(
                        receipt,
                        request_id,
                        body_key,
                        explicit_session,
                        turn.derived_session_id.clone(),
                        deadline,
                        cutover,
                    )?;
                    let runtime_contents =
                        runtime_tool_contents(turn, &batch, indices, protocol).map(Arc::new);
                    turn.claimed = true;
                    turn.retained = true;
                    let result = (
                        turn.account.clone(),
                        turn.admission.clone(),
                        ContinuationClaim {
                            service: self.clone(),
                            key: Some(id.clone()),
                            resolved_model: turn.model.resolved.clone(),
                            receipt: receipt.clone(),
                            replay: replay.clone(),
                            previous_replay: None,
                            runtime_contents,
                            fresh_batch: None,
                            followup_system: None,
                            history_only: false,
                            independent_history: false,
                            history_fork_detail: None,
                            settled: false,
                            configured_mode: turn.configured_mode,
                            mode: turn.mode,
                            used_history: false,
                            original_location: turn.transport.execution_location(),
                            original_native_model: turn.native_model.clone(),
                        },
                    );
                    registry.replays.insert(receipt.key.clone(), replay);
                    result
                }
                ([], receipt) => {
                    if let Some(entry) = receipt.as_ref().filter(|entry| closed_history(entry)) {
                        // 已确认收口的原批次按自己的回执续轮，相关旧工位无需再参与领取。
                        return Ok(Some(Continuation::History(
                            key,
                            body_key,
                            Some(entry.clone()),
                        )));
                    }
                    if let Some(entry) = receipt.as_ref().filter(|entry| {
                        paired
                            && entry.scope.starts_with("tui:")
                            && entry.key == key.exact
                            && entry.phase == "waiting"
                    }) {
                        // 内存热进程缺失时沿原批次 CAS 取得发送权，并发同批不得另建一笔。
                        return Ok(Some(Continuation::History(
                            key,
                            body_key,
                            Some(entry.clone()),
                        )));
                    }
                    for turn in registry.turns.values().filter(|turn| {
                        turn.token_id == token.id
                            && turn.model.requested == model
                            && !turn.physical_closed
                            && turn.deadline > now
                            && (turn
                                .contents
                                .as_array()
                                .is_some_and(|old| old == batch.prefix())
                                || turn.calls.iter().any(|known| {
                                    batch.calls.iter().any(|call| {
                                        call.get("id").is_some_and(|id| Some(id) == known.get("id"))
                                    })
                                }))
                    }) {
                        if !paired
                            || turn.tui_revision.is_none()
                            || !eligible(turn.account.id)
                            || turn.session_scope.as_deref() != explicit_session
                        {
                            return Err(mismatch());
                        }
                        if turn.claimed {
                            return Err(AppError::Conflict("AGY 原工具批次仍在领取或执行".into()));
                        }
                    }
                    match receipt.as_ref().map(|receipt| receipt.phase.as_str()) {
                        Some("success") => return Err(AppError::AgyToolResponseExpired),
                        Some("failed")
                            if paired
                                && known_tui
                                && explicit_session.is_some()
                                && matches!(protocol, ResponseProtocol::Messages) =>
                        {
                            return Err(continuation_terminal(
                                receipt.as_ref().unwrap(),
                                "原工具轮送达状态待核对。请保留原工具结果，在原会话追加新问题",
                            ));
                        }
                        Some("failed" | "orphaned") => {
                            return Err(continuation_terminal(
                                receipt.as_ref().unwrap(),
                                "原尝试失败，不可恢复或收口未确认",
                            ));
                        }
                        Some("preparing" | "sending" | "waiting") => {
                            return Err(continuation_terminal(
                                receipt.as_ref().unwrap(),
                                "原尝试未确认结束，暂不可安全重新提交",
                            ));
                        }
                        _ => {}
                    }
                    if batch.pair(&batch.calls).is_none() {
                        if receipt.is_none() && has_suffix {
                            // 上面已排除活跃原工具和持久回执；归属未知的结果只随新问题作历史资料。
                            return Ok(None);
                        }
                        // 旧 Gemini 中转会用结果名称承载省略的调用 ID，最终由 Python 完整历史校验。
                        let legacy = batch.calls.len() == 1
                            && batch.responses.len() == 1
                            && batch.calls[0].get("id").is_none()
                            && batch.responses[0].2.get("id").is_none();
                        if !legacy {
                            return Err(mismatch());
                        }
                    }
                    return Ok(Some(Continuation::History(key, body_key, receipt.clone())));
                }
                _ if paired && known_tui => {
                    return Err(AppError::Conflict("AGY 原工具批次待核对".into()));
                }
                _ => return Err(mismatch()),
            }
        };
        let (account, admission, claim) = claim;
        if known_tui
            && paired
            && explicit_session.is_some()
            && matches!(protocol, ResponseProtocol::Messages)
        {
            // 只保存已投影的用户输入边界和定长摘要。离开注册表锁后计算，避免阻塞其他会话。
            if let Some(input) = batch.submitted_input(system_context, None) {
                let _ = claim.replay.submitted_input.set(input);
            }
        }
        Ok(Some(Continuation::Generate(account, admission, claim)))
    }

    /// 仅返回批次、尝试、账号和公开会话都属于原提交的响应。
    pub(super) fn scoped_tool_replay(
        &self,
        entry: &Receipt,
        session: Option<&str>,
    ) -> Option<Arc<ToolReplay>> {
        self.registry()
            .replays
            .get(&entry.key)
            .filter(|replay| {
                replay.account_id == entry.account
                    && replay.session_scope.as_deref() == session
                    && (entry.attempt.is_empty() || replay.request_id == entry.attempt)
                    && replay.retained(Instant::now())
            })
            .cloned()
    }

    /// 在选号前查原始分支，或绑定后按扩展内容查找。两条路径共用权限、结算与恢复次数检查。
    pub(super) async fn resume_history_fork(
        &self,
        fork: &BatchKey,
        body: &str,
        token: &ApiToken,
        session: Option<&str>,
        deadline: Instant,
        last: usize,
    ) -> Result<Option<Continuation>, AppError> {
        let mut refreshed_sending = false;
        let mut draining_checked_attempt: Option<String> = None;
        while let Some(saved) = self.receipts.find_history_fork(fork).await? {
            let allowed = token.allowed_account_ids();
            if saved.token != token.id
                || token.blocked_account_ids().contains(&saved.account)
                || !allowed.is_empty() && !allowed.contains(&saved.account)
                || saved.scope != tool_scope(true, session)
            {
                return Err(tool_mismatch(Some(last)));
            }
            if let Some(replay) = self.scoped_tool_replay(&saved, session) {
                if replay.is_closing(Instant::now()) {
                    replay
                        .wait_terminal(deadline.min(Instant::now() + AGY_JOB_CLOSE_LIMIT))
                        .await;
                    if replay.pending() {
                        return Err(AppError::AgyToolReplayUnavailable);
                    }
                    continue;
                }
                if replay.body_key == body
                    && (replay.pending()
                        || saved.phase == "success" && replay.response_error().is_none())
                {
                    return Ok(Some(Continuation::Replay(replay.into())));
                }
            }
            if saved.phase == "sending" {
                // P0 跨网关防双发守卫：绿组本地无重放时先向排空中蓝组核验该 key 归属；
                // 在进程级 ToolRegistry 登记已核验的 attempt，使同一请求连续多次 HTTP 重试均不派生后继键双发。
                if crate::service::slot_lifecycle::draining_gateway_url().is_some() {
                    draining_checked_attempt = Some(saved.attempt.clone());
                    self.registry().record_draining_attempt(&saved.attempt);
                }
                if self
                    .wait_draining_gateway_sending(&saved.key, deadline)
                    .await?
                {
                    continue;
                }
                if !refreshed_sending {
                    // 收口可能在读到 sending 后撤回回执或结束重放，先用结算后的分支身份。
                    refreshed_sending = true;
                    continue;
                }
            }
            if saved.phase == "success"
                && (draining_checked_attempt.as_deref() == Some(saved.attempt.as_str())
                    || self.registry().is_draining_attempt(&saved.attempt))
            {
                // 该尝试已在排空蓝组正常完成（success），跨槽无本地响应帧缓存时严禁调用 history_after 二次物理发送。
                return Err(AppError::AgyToolReplayUnavailable);
            }
            if saved.phase == "success" && saved.recovered {
                return Err(AppError::AgyToolResponseExpired);
            }
            if matches!(saved.phase.as_str(), "orphaned" | "success") {
                // 前一分支仍留在账本。竞争的读者都计算出同一个后续认领键。
                let key = fork.history_after(&saved.attempt).with_history_fork_detail(
                    HistoryForkDiagnostic::simple(if saved.phase == "orphaned" {
                        "orphaned"
                    } else {
                        "source_closed"
                    }),
                );
                let mut next =
                    Receipt::new(&key, saved.account, saved.scope, None, saved.signatures);
                next.source = saved.attempt;
                next.recovered = saved.phase == "orphaned";
                next.client_extensions = saved.client_extensions;
                return Ok(Some(Continuation::History(
                    key,
                    body.to_owned(),
                    Some(next),
                )));
            }
            let mut key = fork.clone();
            key.exact = saved.key.clone();
            return Ok(Some(Continuation::History(
                key,
                body.to_owned(),
                Some(saved),
            )));
        }
        Ok(None)
    }

    /// 先接回同一追问的已受理响应。重读不依赖当下的账号名额、策略或发送器状态。
    /// @param key 追问身份。@param parent 已核对的父回执。@param token 本次令牌。
    /// @param session 公开会话。@param deadline 请求截止。@return 原响应、可恢复的原尝试或首次发送的历史。
    pub(super) async fn followup_continuation(
        &self,
        mut key: BatchKey,
        parent: &Receipt,
        token: &ApiToken,
        session: Option<&str>,
        deadline: Instant,
    ) -> Result<Continuation, AppError> {
        let mut saved = self.receipts.find(&key).await?;
        let allowed = token.allowed_account_ids();
        let blocked = token.blocked_account_ids();
        let eligible = |account| {
            !blocked.contains(&account) && (allowed.is_empty() || allowed.contains(&account))
        };
        let keys = key.followup.as_ref().expect("已核验的工具追问");
        loop {
            let live = {
                let registry = self.registry();
                let original = saved
                    .as_ref()
                    .filter(|r| keys.matches_body(&r.body))
                    .map(|r| &r.key);
                keys.ids().chain(original).find_map(|id| {
                    registry
                        .replays
                        .get(id)
                        .filter(|r| r.retained(Instant::now()))
                        .cloned()
                })
            };
            let Some(replay) = live else { break };
            if !eligible(replay.account_id) || replay.session_scope.as_deref() != session {
                return Err(tool_mismatch(None));
            }
            // 先等准备者拿到真实发送权。准备失败切号时，读者重新查找而非订阅已撤销的占位响应。
            if !replay.wait_submission(deadline).await? {
                saved = self.receipts.find(&key).await?;
                continue;
            }
            if replay.is_closing(Instant::now()) {
                replay
                    .wait_terminal(deadline.min(Instant::now() + AGY_JOB_CLOSE_LIMIT))
                    .await;
                if replay.pending() {
                    return Err(AppError::AgyToolReplayUnavailable);
                }
                saved = self.receipts.find(&key).await?;
            }
            if replay.text_history_readable() {
                return Ok(Continuation::Replay(replay.into()));
            }
            break;
        }
        if let Some(previous) = saved {
            if previous.token != token.id
                || previous.scope != parent.scope
                || !eligible(previous.account)
            {
                return Err(tool_mismatch(None));
            }
            if keys.ids().any(|id| *id == previous.key) || keys.matches_body(&previous.body) {
                match previous.phase.as_str() {
                    "success" => return Err(AppError::AgyToolResponseExpired),
                    "retry" | "orphaned" => {
                        key.exact = previous.key.clone();
                        return Ok(Continuation::History(
                            key,
                            previous.body.clone(),
                            Some(previous),
                        ));
                    }
                    _ => {
                        return Err(continuation_terminal(
                            &previous,
                            "原追问送达状态待核对，请追加新问题",
                        ));
                    }
                }
            }
            // 同一实质追问的旧提交已失联时，改变工具目录等选项不能绕过待核对状态。
            // 仍有持有者的不同有效输入（例如不同停止词）保留各自的派发权。
            if previous.phase == "failed"
                || !self
                    .registry()
                    .replays
                    .get(&previous.key)
                    .is_some_and(|r| r.request_id == previous.attempt && r.retained(Instant::now()))
            {
                return Err(continuation_terminal(
                    &previous,
                    "原追问送达状态待核对，请追加新问题",
                ));
            }
        }
        let initial = Receipt::new(
            &key,
            parent.account,
            parent.scope.clone(),
            None,
            parent.signatures.clone(),
        );
        Ok(Continuation::History(
            key,
            initial.key.clone(),
            Some(initial),
        ))
    }

    /// 定位正文相同的普通续问。原响应仍可读时共享，前一次执行不可重读时沿同一前缀认领下一次独立执行。
    /// @param key 首次身份。@param body 正文摘要。@param token 调用方。@param session 公开会话。
    /// @param deadline 本次请求截止，用于有界等待原回执结算。
    /// @return 可重读的原响应，或本次认领使用的身份及后继回执。
    pub(super) async fn text_history_replay(
        &self,
        key: &BatchKey,
        body: &str,
        token: &ApiToken,
        session: &str,
        deadline: Instant,
    ) -> Result<Continuation, AppError> {
        let allowed = token.allowed_account_ids();
        let blocked = token.blocked_account_ids();
        let eligible = |account| {
            !blocked.contains(&account) && (allowed.is_empty() || allowed.contains(&account))
        };
        let mut refreshed_sending = false;
        let mut draining_checked_attempt: Option<String> = None;
        let latest = loop {
            let latest = self.receipts.find_history_fork(key).await?;
            if let Some(receipt) = &latest
                && (receipt.token != token.id
                    || !eligible(receipt.account)
                    || receipt.scope != tool_scope(true, Some(session))
                    || receipt.body != body)
            {
                return Err(tool_mismatch(None));
            }
            let current = latest
                .as_ref()
                .map_or(key.exact.as_str(), |receipt| receipt.key.as_str());
            let replay = self
                .registry()
                .replays
                .get(current)
                .filter(|replay| replay.retained(Instant::now()))
                .cloned();
            if let Some(replay) = replay {
                if !eligible(replay.account_id)
                    || replay.session_scope.as_deref() != Some(session)
                    || replay.body_key != body
                {
                    return Err(tool_mismatch(None));
                }
                let now = Instant::now();
                // 持 frames 锁原子判断未收口/可读并提前创建订阅守卫，避免返回后与写前断连取消竞态 503。
                if let Some(subscribed) = replay.try_subscribe_text_history(now) {
                    return Ok(Continuation::Replay(subscribed));
                }
                if replay.is_closing(now) {
                    replay
                        .wait_terminal(deadline.min(Instant::now() + AGY_JOB_CLOSE_LIMIT))
                        .await;
                    if replay.pending() {
                        return Err(AppError::AgyToolReplayUnavailable);
                    }
                    continue;
                }
            }
            if let Some(receipt) = latest
                .as_ref()
                .filter(|receipt| receipt.phase == "sending")
            {
                // P0 跨网关防双发守卫：蓝组仍在执行该 sending 回执时，绿组在进程级 ToolRegistry 登记原 attempt，
                // 保证即便客户端在收到 503 后连续再次重试同文历史，也不会派生 history_after 物理双发。
                if crate::service::slot_lifecycle::draining_gateway_url().is_some() {
                    draining_checked_attempt = Some(receipt.attempt.clone());
                    self.registry().record_draining_attempt(&receipt.attempt);
                }
                if self
                    .wait_draining_gateway_sending(&receipt.key, deadline)
                    .await?
                {
                    continue;
                }
                if !refreshed_sending {
                    // 回执可能已撤回且重放也被摘除，用最新前缀记录确定下一次认领键。
                    refreshed_sending = true;
                    continue;
                }
            }
            if let Some(receipt) = latest.as_ref()
                && receipt.phase == "success"
                && (draining_checked_attempt.as_deref() == Some(receipt.attempt.as_str())
                    || self.registry().is_draining_attempt(&receipt.attempt))
            {
                // 蓝组已成功完成该次发送；跨槽无内存重放帧时严禁派生后继键重发。
                return Err(AppError::AgyToolReplayUnavailable);
            }
            break latest;
        };
        let Some(previous) = latest else {
            return Ok(Continuation::History(key.clone(), body.to_owned(), None));
        };
        // 前一次执行已失败、响应已回收或网关重启后不可接回。客户端重发同一完整历史时认领下一次执行，
        // 并发的同文请求得到同一后继键并共享这次派发。会话占用或历史不符由后续独立工作区承接。
        let next = key.history_after(&previous.attempt);
        let mut receipt = Receipt::new(&next, previous.account, previous.scope, None, Vec::new());
        receipt.source = previous.attempt;
        Ok(Continuation::History(next, body.to_owned(), Some(receipt)))
    }

    pub(super) fn new_replay(
        &self,
        receipt: &Receipt,
        request: &str,
        body_key: String,
        session: Option<&str>,
        derived_session: Option<String>,
        deadline: Instant,
        cutover: Option<InferenceCutover>,
    ) -> Result<Arc<ToolReplay>, AppError> {
        let mut replay = ToolReplay::new(
            receipt.delivery_account(),
            request.to_owned(),
            derived_session,
            deadline,
            cutover,
            self.replay_budget.clone(),
        );
        replay.session_scope = session.map(str::to_owned);
        replay.body_key = body_key;
        replay.reserve_receipt(&receipt.key, &self.receipt_budget)?;
        Ok(Arc::new(replay))
    }

    pub(super) fn begin_history(
        self: &Arc<Self>,
        key: &BatchKey,
        body_key: String,
        receipt: Option<Receipt>,
        token: &ApiToken,
        account: &Account,
        selected_model: &str,
        native: &AgyModelId,
        protocol: ResponseProtocol,
        explicit_session: Option<&str>,
        request_id: &str,
        deadline: Instant,
        cutover: Option<InferenceCutover>,
        body: &Value,
        system_context: &[messages::TurnSystemContext],
    ) -> Result<Continuation, AppError> {
        let scope = if key.text_history {
            tool_scope(true, explicit_session)
        } else if let Some(receipt) = receipt.as_ref().filter(|receipt| {
            key.followup.is_some()
                || key.history_fork.is_some()
                || receipt.scope.starts_with(TUI_PARKED_SCOPE)
                || receipt.phase == "retry"
                || key.exact == receipt.key && receipt.scope.starts_with("tui:")
        }) {
            receipt_scope(&receipt.scope, explicit_session)
        } else {
            session_scope(explicit_session)
        };
        let batch = if key.text_history {
            None
        } else {
            Some(ToolBatch::read(body)?.ok_or_else(|| tool_mismatch(None))?)
        };
        let mut fresh_batch = receipt
            .as_ref()
            .is_none_or(|receipt| {
                (key.is_portable_history()
                    || key.text_history
                    || receipt.client_extensions.is_some()
                        && receipt.source.is_empty()
                        && receipt.phase == "ready")
                    && receipt.attempt.is_empty()
            })
            .then(|| key.clone());
        let mut receipt = receipt.unwrap_or_else(|| {
            Receipt::new(
                key,
                account.id,
                scope.clone(),
                None,
                batch
                    .as_ref()
                    .map_or_else(Vec::new, |batch| batch.signature_keys().collect()),
            )
        });
        if (key.is_portable_history() || key.text_history) && fresh_batch.is_some() {
            // 独立分支首次提交才取得实际账号。旧工具回执仍归原账号。
            receipt.account = account.id;
        }
        let mut body_key = body_key;
        // 已核验的 V2 追问只能绑定 V2。接手账号与原派发取共同允许的输入，避免重试重新引入已省略的文本。
        let followup_system = key.followup.as_ref().map(|keys| {
            let selected = ClientSystemInput::for_account(account, true);
            if receipt.key == keys.ignored
                || receipt.body == keys.ignored
                || selected == ClientSystemInput::Ignore
            {
                ClientSystemInput::Ignore
            } else if receipt.client_extensions.is_some() || keys.matches_body(&receipt.body) {
                ClientSystemInput::Extensions
            } else {
                selected
            }
        });
        let followup_extensions = key.followup.as_ref().and_then(|keys| {
            (followup_system == Some(ClientSystemInput::Extensions)).then(|| {
                receipt
                    .client_extensions
                    .or_else(|| keys.extension_options(&receipt.body))
                    .unwrap_or(account.agy_client_extensions)
            })
        });
        let effective_key = key
            .followup
            .as_ref()
            .and_then(|keys| match followup_system {
                Some(ClientSystemInput::Ignore) => Some(&keys.ignored),
                Some(ClientSystemInput::Extensions) => {
                    followup_extensions.map(|options| keys.extension(options))
                }
                _ => None,
            });
        if let (Some(fresh), Some(effective)) = (&mut fresh_batch, effective_key) {
            if let Some(options) = followup_extensions {
                receipt.client_extensions = Some(options);
            }
            fresh.exact = effective.clone();
            receipt.key = effective.clone();
            body_key = effective.clone();
        }
        // continuation 已核对 retry 的旧输入。保留原回执快照，以便发送前撤回时恢复原正文；
        // 更新过的系统分片位置只对本次正文有效，不能再套用上次发送副本。
        let updated_retry = receipt.phase == "retry"
            && receipt.scope.starts_with("tui:")
            && receipt.body != body_key
            && matches!(protocol, ResponseProtocol::Messages);
        if !receipt.scope.is_empty() && receipt.scope != scope
            || !receipt.body.is_empty() && receipt.body != body_key && !updated_retry
        {
            return Err(tool_mismatch(None));
        }
        if key.followup.is_some() && matches!(receipt.phase.as_str(), "retry" | "orphaned") {
            receipt.recovery_account = Some(account.id);
            if receipt.client_extensions.is_none()
                && let Some(options) = followup_extensions
            {
                // 非扩展尝试恢复切入扩展账号时暂存本次选项，落盘与结算顺序与首次扩展派发保持一致。
                receipt.recovery_extensions = Some(options);
            }
            if let Some(effective) = effective_key {
                body_key = effective.clone();
            }
        }
        let claim = {
            let mut registry = self.registry();
            // 不同策略的候选号可能在首次查询后同时到达。查找和登记必须共享同一把锁。
            let previous = if let Some(keys) = &key.followup {
                keys.ids().chain([&receipt.key]).find_map(|id| {
                    registry
                        .replays
                        .get(id)
                        .filter(|r| r.retained(Instant::now()))
                })
            } else {
                registry.replays.get(&receipt.key)
            };
            let recovering =
                receipt.phase == "retry" || key.followup.is_some() && receipt.phase == "orphaned";
            if let Some(previous) = previous
                && previous.retained(Instant::now())
                && (!recovering || previous.request_id != receipt.attempt)
                // 普通续问的旧响应不可重读时，本次认领直接替换内存中的旧响应。
                && !(key.text_history && !previous.text_history_readable())
            {
                let allowed = token.allowed_account_ids();
                if key.followup.is_none() && previous.body_key != body_key
                    || previous.session_scope.as_deref() != explicit_session
                    || token.blocked_account_ids().contains(&previous.account_id)
                    || !allowed.is_empty() && !allowed.contains(&previous.account_id)
                {
                    return Err(tool_mismatch(None));
                }
                if key.text_history {
                    let now = Instant::now();
                    if let Some(subscribed) = previous.try_subscribe_text_history(now) {
                        return Ok(Continuation::Replay(subscribed));
                    }
                    if previous.is_closing(now) {
                        return Ok(Continuation::Replay(ReplayHandle::closing(
                            previous.clone(),
                        )));
                    }
                } else {
                    return Ok(Continuation::Replay(previous.clone().into()));
                }
            }
            if receipt.delivery_account() != account.id {
                return Err(AppError::SchedulingConflict);
            }
            if receipt.phase == "success" {
                return Err(AppError::AgyToolResponseExpired);
            }
            let missing_hot_turn = receipt.phase == "waiting" && receipt.scope.starts_with("tui:");
            if !missing_hot_turn && !recovering && receipt.phase != "ready" {
                return Err(continuation_terminal(&receipt, "原尝试无法安全重新提交"));
            }
            let runtime_contents = previous
                .filter(|replay| !updated_retry && replay.request_id == receipt.attempt)
                .and_then(|replay| replay.runtime_contents())
                .map(|snapshot| {
                    let mut runtime = snapshot.value.clone();
                    // 原样重读与官方重写共用恢复权，后者首次实际派发时保留重写文本。
                    if batch.as_ref().is_some_and(|batch| batch.rewrite.is_some())
                        && let Some(user) = Arc::make_mut(&mut runtime)
                            .as_array_mut()
                            .and_then(|contents| contents.last_mut())
                        && let Some(parts) = user["parts"].as_array_mut()
                        && !parts.iter().any(|part| part["text"] == CUT_OFF_REWRITE)
                    {
                        parts.push(json!({"text":CUT_OFF_REWRITE}));
                    }
                    runtime
                });
            if runtime_contents.is_none()
                && let Some(batch) = &batch
                && !batch.matches_signatures(&receipt.signatures)
            {
                return Err(tool_mismatch(Some(batch.contents.len() - 1)));
            }
            let replay = self.new_replay(
                &receipt,
                request_id,
                body_key,
                explicit_session,
                None,
                deadline,
                cutover,
            )?;
            let parked_turn = if fresh_batch.is_none()
                && let Some(turn) = registry.turns.get_mut(&receipt.source)
                && turn.parked_batch.as_deref() == Some(receipt.key.as_str())
                && turn.session_scope.as_deref() == explicit_session
            {
                // 同一原回执的冷续轮也沿认领收口。准备失败可归还认领，独立历史分支保留原轮。
                turn.claimed = true;
                Some(receipt.source.clone())
            } else if fresh_batch.is_none()
                && let Some(entry) = registry.parked_side_queries.get_mut(&receipt.source)
                && entry.parked_batch == receipt.key
                && entry.session_scope.as_deref() == explicit_session
            {
                // 无预算停放轮降级为轻量侧路元数据时同样参与认领与撤回对称收口。
                entry.claimed = true;
                Some(receipt.source.clone())
            } else {
                None
            };
            let previous_replay = registry.replays.insert(receipt.key.clone(), replay.clone());
            // 无显式会话绑定的热工具源已确认收口后，本机无磁盘检查点可恢复；
            // 沿原回执发送权直接启用独立历史导入（tui_history_fork=true），
            // 避免匿名工具续轮因同时缺少 client_session 与 tui_history_fork 被监督器按普通输入拒为 400。
            let unbound_closed_source = explicit_session.is_none()
                && receipt.closed_tui_tool_source()
                && paired_tool_history(body);
            let independent_history = key.history_fork.is_some()
                || missing_hot_turn
                || unbound_closed_source
                || updated_retry
                || recovering && key.followup.is_some();
            let history_fork_detail = if independent_history {
                key.history_fork_detail.clone().or_else(|| {
                    Some(HistoryForkDiagnostic::simple(if missing_hot_turn {
                        "missing_hot_turn"
                    } else if unbound_closed_source {
                        "source_closed"
                    } else if updated_retry {
                        "updated_retry"
                    } else if recovering && key.followup.is_some() {
                        "followup_recovery"
                    } else {
                        "history_fork"
                    }))
                })
            } else {
                None
            };
            ContinuationClaim {
                service: self.clone(),
                key: parked_turn,
                resolved_model: selected_model.to_owned(),
                receipt,
                replay,
                previous_replay,
                runtime_contents,
                fresh_batch,
                followup_system,
                history_only: true,
                independent_history,
                history_fork_detail,
                settled: false,
                configured_mode: AgyToolContinuationMode::History,
                mode: AgyToolContinuationMode::History,
                used_history: true,
                original_location: None,
                original_native_model: native.clone(),
            }
        };
        // 原工具批次的冷续与热续共用输入证明。派生回执已用独立身份绑定本次输入。
        if !key.is_portable_history()
            && matches!(protocol, ResponseProtocol::Messages)
            && explicit_session.is_some()
            && let Some(batch) = batch
            && let Some(input) = batch.submitted_input(system_context, None)
        {
            let _ = claim.replay.submitted_input.set(input);
        }
        Ok(Continuation::Generate(account.clone(), None, claim))
    }
}
