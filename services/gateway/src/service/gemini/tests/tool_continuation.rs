//! 工具续接、提交边界与拒绝处理单元测试（前半）。

//! 工具续接、提交边界与拒绝处理相关单元测试。

use super::*;

/// 核对跟随轮必须使用原工具尝试、原适配器和凭据代次。@return 无。
#[test]
fn tui_tool_delivery_requires_the_original_environment_and_revision() {
    let location = ExecutionLocation {
        node_key: "fixture-node".into(),
        environment_id: "fixture-environment".into(),
        generation: 7,
        assignment_revision: None,
    };
    let revision = "a".repeat(64);
    let event = json!({"type":"native_event","backend":"agy_tui","protocol_version":2,
        "source_sha256":AGY_CANDIDATE_SHA256,"adapter_revision":revision,"credential_generation":3,
        "environment_id":location.environment_id,"environment_generation":location.generation,
        "event":{"type":"tool_results_delivered","previous_request_id":"fixture-tool"}});
    let matches = |event: &Value| {
        tui_tool_delivery_matches(event, ("fixture-tool", &revision), Some(&location), 3)
    };
    assert!(matches(&event));
    for (path, incorrect) in [
        ("/event/previous_request_id", json!("foreign-tool")),
        ("/event/type", json!("request_accepted")),
        ("/adapter_revision", json!("b".repeat(64))),
        ("/credential_generation", json!(4)),
        ("/environment_generation", json!(8)),
    ] {
        let mut foreign = event.clone();
        *foreign.pointer_mut(path).unwrap() = incorrect;
        assert!(!matches(&foreign));
    }
}

/// 核对工具结果送达后将首真实输出窗口收紧为 240 秒且在真实输出到达后清空。@return 无。
#[tokio::test]
async fn delivered_first_output_deadline_caps_long_stream_and_allows_live_output() {
    use crate::service::agy_contract::AGY_TUI_STREAM_SECONDS;

    assert_eq!(AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT, Duration::from_secs(240));
    let (tx, mut rx) = mpsc::channel(8);
    let started = Instant::now();
    let long_deadline = started + Duration::from_secs(AGY_TUI_STREAM_SECONDS);
    let replay = Arc::new(ToolReplay::new(
        1,
        "fixture".into(),
        None,
        long_deadline,
        None,
        Arc::new(Semaphore::new(8192)),
    ));
    let mut output = GeminiOutput {
        primary: Some(tx),
        replay: Some(replay.clone()),
        protocol: ResponseProtocol::Messages,
        first_output_deadline: None,
        delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
        first_output_ready: false,
        terminal_observed: false,
    };
    let initial_deadline = started + AGY_TUI_FIRST_OUTPUT_TIMEOUT;
    output.set_first_output_deadline(Some(initial_deadline));
    assert!(replay.is_closing(initial_deadline));
    let delivered_at = started + Duration::from_secs(2);
    assert!(
        !output
            .send(json!({(messages::PROGRESS_PING):true}), long_deadline)
            .await
            .unwrap()
    );
    output.reset_first_output_deadline_after_delivery(delivered_at, long_deadline);
    assert_eq!(
        output.first_output_deadline,
        Some(delivered_at + Duration::from_secs(240))
    );
    assert!(!replay.is_closing(initial_deadline));
    // 非长流总截止更短时，送达窗口不得超过原生成总截止。
    let short_deadline = delivered_at + Duration::from_secs(100);
    output.reset_first_output_deadline_after_delivery(delivered_at, short_deadline);
    assert_eq!(output.first_output_deadline, Some(short_deadline));
    assert!(replay.is_closing(short_deadline));
    output.reset_first_output_deadline_after_delivery(delivered_at, long_deadline);
    // 仅用量帧和空白文本均不构成真实首输出，保留 240 秒截止约束。
    assert!(
        !output
            .send(
                json!({"usageMetadata":{"promptTokenCount":12,"cachedContentTokenCount":8}}),
                long_deadline
            )
            .await
            .unwrap()
    );
    assert!(
        !output
            .send(
                json!({"candidates":[{"content":{"parts":[{"text":"  \n"}]}}]}),
                long_deadline
            )
            .await
            .unwrap()
    );
    assert!(!output.first_output_ready);
    assert_eq!(
        output.first_output_deadline,
        Some(delivered_at + Duration::from_secs(240))
    );
    let delivered_deadline = output.first_output_deadline.unwrap();
    assert!(replay.is_closing(delivered_deadline));
    // 收到首个真实正文后立即清空首输出截止，后续生成按完整长流截止运行。
    assert!(
        output
            .send(
                json!({"candidates":[{"content":{"parts":[{"text":"真实正文"}]}}]}),
                long_deadline
            )
            .await
            .unwrap()
    );
    assert!(output.first_output_ready);
    assert_eq!(output.first_output_deadline, None);
    assert!(!replay.is_closing(delivered_deadline));
    while rx.try_recv().is_ok() {}
}

/// 核对 V2 长流在 `tool_results_delivered` 后无真实输出时于收紧截止主动取消、结算为 `retry` 并终结 `ToolReplay`，
/// 后续同文重试与追加「继续」均可直接恢复而不锁死。@return 无。
#[tokio::test]
async fn tui_delivered_first_output_timeout_cancels_settles_retry_and_unlocks_replay() {
    use axum::routing::{get, post};
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use std::sync::atomic::{AtomicBool, Ordering};
    use tokio::net::TcpListener;
    use tokio::sync::Notify;

    use crate::service::agy_contract::AGY_TUI_STREAM_SECONDS;
    use crate::store::{
        account_store::AccountStore, db, memory::MemoryStore, settings_store::SettingsStore,
    };

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    let account_store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
    let settings = Arc::new(SettingsStore::new(pool.clone()));
    let account_svc = Arc::new(AccountService::new(
        account_store.clone(),
        Arc::new(MemoryStore::new()),
        settings,
    ));
    let mut account: Account = serde_json::from_value(json!({
        "id": 0,
        "name": "tui-delivered-timeout",
        "email": "tui-delivered-timeout@example.test",
        "platform": "antigravity",
        "status": "active",
        "device_id": "synthetic-device",
        "canonical_env": {},
        "canonical_prompt_env": {},
        "canonical_process": {},
        "concurrency": 4,
        "priority": 50,
        "created_at": Utc::now(),
        "updated_at": Utc::now(),
    }))
    .unwrap();
    account_store.create(&mut account).await.unwrap();
    let account_id = account.id;

    let env_id = "fixture-env".to_owned();
    let env_gen = 6_u64;
    let cred_gen = 3_i64;
    let revision = "a".repeat(64);
    let previous_attempt = "prev-tool-attempt".to_owned();
    let attempt_id = "cont-attempt-timeout".to_owned();
    let policy = AgySystemPromptPolicy::default();

    let cancelled = Arc::new(Notify::new());
    let cancel_seen = Arc::new(AtomicBool::new(false));
    let cancel_had_text_timeout_header = Arc::new(AtomicBool::new(false));
    let stream_events = {
        let cancelled = cancelled.clone();
        let env_id = env_id.clone();
        let revision = revision.clone();
        let previous_attempt = previous_attempt.clone();
        let attempt_id = attempt_id.clone();
        move || {
            let cancelled = cancelled.clone();
            let env_id = env_id.clone();
            let revision = revision.clone();
            let previous_attempt = previous_attempt.clone();
            let attempt_id = attempt_id.clone();
            async move {
                let (tx, rx) = mpsc::channel::<Result<Bytes, IoError>>(8);
                tokio::spawn(async move {
                    let accepted = json!({
                        "type": "native_event",
                        "request_id": attempt_id,
                        "account_id": account_id,
                        "backend": "agy_tui",
                        "protocol_version": 2,
                        "source_sha256": AGY_CANDIDATE_SHA256,
                        "adapter_revision": revision,
                        "credential_generation": cred_gen,
                        "environment_id": env_id,
                        "environment_generation": env_gen,
                        "event": {"type": "request_accepted"}
                    });
                    let _ = tx.send(Ok(Bytes::from(format!("{accepted}\n")))).await;
                    let delivered = json!({
                        "type": "native_event",
                        "request_id": attempt_id,
                        "account_id": account_id,
                        "backend": "agy_tui",
                        "protocol_version": 2,
                        "source_sha256": AGY_CANDIDATE_SHA256,
                        "adapter_revision": revision,
                        "credential_generation": cred_gen,
                        "environment_id": env_id,
                        "environment_generation": env_gen,
                        "event": {
                            "type": "tool_results_delivered",
                            "previous_request_id": previous_attempt
                        }
                    });
                    let _ = tx.send(Ok(Bytes::from(format!("{delivered}\n")))).await;
                    // 送达后模拟上游静默挂死，直到网关按收紧截止主动发 cancel_agy。
                    cancelled.notified().await;
                    let finalized = json!({
                        "type": "job_finalized",
                        "request_id": attempt_id,
                        "account_id": account_id,
                        "status": "cancelled",
                        "tool_history_ready": true,
                        "backend": "agy_tui",
                        "protocol_version": 2,
                        "source_sha256": AGY_CANDIDATE_SHA256,
                        "adapter_revision": revision,
                        "credential_generation": cred_gen,
                        "environment_id": env_id,
                        "environment_generation": env_gen,
                    });
                    let _ = tx.send(Ok(Bytes::from(format!("{finalized}\n")))).await;
                });
                Body::from_stream(ReceiverStream::new(rx))
            }
        }
    };
    let cancel_handler = {
        let cancelled = cancelled.clone();
        let cancel_seen = cancel_seen.clone();
        let cancel_had_text_timeout_header = cancel_had_text_timeout_header.clone();
        move |headers: HeaderMap| {
            let cancelled = cancelled.clone();
            let cancel_seen = cancel_seen.clone();
            let cancel_had_text_timeout_header = cancel_had_text_timeout_header.clone();
            async move {
                cancel_seen.store(true, Ordering::SeqCst);
                if headers.contains_key("x-v3-agy-first-output-timeout") {
                    cancel_had_text_timeout_header.store(true, Ordering::SeqCst);
                }
                cancelled.notify_waiters();
                StatusCode::NO_CONTENT
            }
        }
    };
    let app = axum::Router::new()
        .route("/stream", get(stream_events))
        .route("/internal/agy/cancel", post(cancel_handler));
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let server = tokio::spawn(async move {
        let _ = axum::serve(listener, app).await;
    });

    let endpoint = format!("http://{addr}");
    let transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
        account_id,
        endpoint.clone(),
        env_id.clone(),
        env_gen,
        true,
    ));
    assert!(transport.agy_tui_long_stream(true));

    let service = Arc::new(GeminiService::new(pool));
    let token = ApiToken {
        id: 11,
        name: "fixture".into(),
        token: "fixture".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let model = "gemini-synthetic";
    let session = "session-delivered-timeout";
    let calls = vec![json!({"functionCall":{"id":"call_1","name":"Read","args":{"path":"a.rs"}}})];
    let body = json!({"contents":[
        {"role":"user","parts":[{"text":"读取文件"}]},
        {"role":"model","parts":calls},
        {"role":"user","parts":[{"functionResponse":{"id":"call_1","name":"Read","response":{"content":"ok"}}}]},
    ]});
    let batch = ToolBatch::read(&body).unwrap().unwrap();
    let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
    let scope = tool_scope(true, Some(session));
    let pending = Receipt::new(&key, account_id, scope.clone(), Some("source-req"), vec![None]);
    assert!(service.receipts.insert(&key, &pending).await.unwrap());

    let started = Instant::now();
    let long_deadline = started + Duration::from_secs(AGY_TUI_STREAM_SECONDS);
    let admission = acquire_admission(&account_svc, &account, long_deadline)
        .await
        .unwrap();
    let snapshot = AgyAccessSnapshot {
        account_id,
        credential_generation: cred_gen,
        access_token: "synthetic-at".into(),
        expires_at: Utc::now().timestamp_millis() + 3_600_000,
        email: account.email.clone(),
    };
    service.registry().turns.insert(
        "source-req".into(),
        ToolTurn {
            token_id: token.id,
            derived_session_id: Some(session.into()),
            account: account.clone(),
            model: RoutedModel {
                requested: model.into(),
                resolved: model.into(),
            },
            runtime_contents: None,
            contents: json!([{"role":"user","parts":[{"text":"读取文件"}]}]),
            calls: batch.calls.clone(),
            call_signatures: vec![None],
            strict_signatures: true,
            deadline: long_deadline,
            admission: Some(admission.clone()),
            transport: transport.clone(),
            previous_request_id: previous_attempt.clone(),
            tui_revision: Some(revision.clone()),
            tui_snapshot: Some(snapshot.clone()),
            tui_credential_relay: false,
            tui_text_followup_system: None,
            client_args: false,
            call_arg_schemas: None,
            bash_cd_strip: false,
            system_prompt_policy: policy.clone(),
            receipt_body: None,
            retained: false,
            claimed: false,
            cutover: None,
            search: None,
            configured_mode: AgyToolContinuationMode::Claim,
            mode: AgyToolContinuationMode::Claim,
            native_model: AgyModelId::Number(36),
            session_scope: Some(session.into()),
            history_closed: None,
            pending_tool_bytes: 0,
            physical_closed: false,
            parked_batch: None,
            base_session_scope: None,
            _history_bytes: None,
            unbudgeted_history: false,
        },
    );

    let Some(Continuation::Generate(_, _, mut claim)) = service
        .continuation(
            &token,
            model,
            &body,
            &[],
            Some(session),
            ResponseProtocol::Messages,
            false,
            "cont-http-1",
            long_deadline,
            None,
        )
        .await
        .unwrap()
    else {
        panic!("热工具轮应命中 Continuation::Generate");
    };
    claim
        .begin_submission(&attempt_id, long_deadline)
        .await
        .unwrap();
    let replay = claim.replay.clone();
    let mut replay_reader = Box::pin(replay.read());

    let (primary_tx, mut primary_rx) = mpsc::channel(8);
    let mut output = GeminiOutput {
        primary: Some(primary_tx),
        replay: Some(replay.clone()),
        protocol: ResponseProtocol::Messages,
        first_output_deadline: Some(started + AGY_TUI_FIRST_OUTPUT_TIMEOUT),
        // 缩短送达后首输出窗口至 80ms 以快速验证 1800s 长流下按送达截止提前收口。
        delivered_first_output_timeout: Duration::from_millis(80),
        first_output_ready: false,
        terminal_observed: false,
    };
    let upstream = reqwest::Client::new()
        .get(format!("{endpoint}/stream"))
        .send()
        .await
        .unwrap();
    let scheduling = account_svc.begin_agy_scheduling(Some(session), model, true);

    let result = tokio::time::timeout(
        Duration::from_secs(5),
        drive(
            upstream,
            service.clone(),
            "cont-http-1",
            attempt_id.clone(),
            Utc::now(),
            None,
            None,
            true,
            false,
            false,
            None,
            token.id,
            account.clone(),
            RoutedModel {
                requested: model.into(),
                resolved: model.into(),
            },
            body.clone(),
            Vec::new(),
            None,
            long_deadline,
            admission,
            transport,
            account_svc,
            snapshot,
            None,
            AgyModelId::Number(36),
            policy,
            false,
            false,
            scheduling,
            Some(session.into()),
            ResponseProtocol::Messages,
            Some(session.into()),
            None,
            None,
            None,
            false,
            false,
            Some((previous_attempt.as_str(), revision.as_str())),
            None,
            Some(&mut claim),
            &mut output,
            stops::VisibleStops::new(&body).unwrap(),
        ),
    )
    .await
    .expect("送达后无真实输出必须在收紧截止触发超时，不能挂等 1800 秒");
    let err = result.expect_err("静默超时必须返回错误");
    assert!(matches!(
        &err,
        AppError::ServiceUnavailable(message) if message == "AGY首帧等待超时"
    ));
    assert!(cancel_seen.load(Ordering::SeqCst), "超时必须触发 cancel_agy");
    assert!(
        !cancel_had_text_timeout_header.load(Ordering::SeqCst),
        "热续工具轮取消不得误带文本超时标记"
    );

    // 与 execute() 保持一致：drive 完成回执结算后，由 output.fail 终结主通道与 ToolReplay。
    assert!(replay.is_closing(started));
    output.fail(err).await;
    assert!(!replay.pending(), "超时收口后 ToolReplay 必须终结");

    // 主通道先收到送达开流 ping，随后收到首帧超时错误并结束。
    let first_primary = primary_rx.recv().await.unwrap().unwrap();
    assert_eq!(first_primary, json!({(messages::PROGRESS_PING):true}));
    let second_primary = primary_rx.recv().await.unwrap();
    assert!(matches!(
        second_primary,
        Err(AppError::ServiceUnavailable(message)) if message == "AGY首帧等待超时"
    ));

    // 订阅同一 ToolReplay 的重读读者同样收到开流 ping 后立即收到超时错误，不会锁死。
    let first_replay = replay_reader.next().await.unwrap().unwrap();
    assert_eq!(first_replay, json!({(messages::PROGRESS_PING):true}));
    let second_replay = replay_reader.next().await.unwrap();
    assert!(matches!(
        second_replay,
        Err(AppError::ServiceUnavailable(message)) if message == "AGY首帧等待超时"
    ));

    // 持久回执稳定结算为 retry。
    let settled = service.receipts.find(&key).await.unwrap().unwrap();
    assert_eq!(settled.phase, "retry");

    // 1. 同文重试直接进入历史恢复并生成新认领，不会被旧 ToolReplay 锁死或报 400/409。
    let Some(Continuation::History(retry_key, retry_body, Some(retry_receipt))) = service
        .continuation(
            &token,
            model,
            &body,
            &[],
            Some(session),
            ResponseProtocol::Messages,
            false,
            "cont-http-retry",
            long_deadline,
            None,
        )
        .await
        .unwrap()
    else {
        panic!("结算为 retry 后同文重试应进入 Continuation::History");
    };
    assert_eq!(retry_receipt.phase, "retry");
    let next_claim = service
        .begin_history(
            &retry_key,
            retry_body,
            Some(retry_receipt),
            &token,
            &account,
            model,
            &AgyModelId::Number(36),
            ResponseProtocol::Messages,
            Some(session),
            "cont-http-retry",
            long_deadline,
            None,
            &body,
            &[],
        )
        .unwrap();
    assert!(matches!(next_claim, Continuation::Generate(_, _, _)));

    // 2. 用户追加「继续」同样可沿已核验历史恢复，不会 400/409。
    let mut followup_body = body.clone();
    followup_body["contents"]
        .as_array_mut()
        .unwrap()
        .push(json!({"role":"user","parts":[{"text":"继续"}]}));
    let followup = service
        .continuation(
            &token,
            model,
            &followup_body,
            &[],
            Some(session),
            ResponseProtocol::Messages,
            true,
            "cont-http-followup",
            long_deadline,
            None,
        )
        .await
        .unwrap();
    assert!(matches!(
        followup,
        Some(Continuation::History(next, _, _)) if next.followup.is_some()
    ));

    server.abort();
}

/// 核对 V2 长流在 `tool_results_delivered` 后于窗口内收到真实输出时清空首输出截止，
/// 后续正文可跨过该窗口继续正常流式完成并结算为 `success`。@return 无。
#[tokio::test]
async fn tui_delivered_real_output_clears_deadline_and_continues_long_stream() {
    use axum::routing::{get, post};
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use std::sync::atomic::{AtomicBool, Ordering};
    use tokio::net::TcpListener;

    use crate::service::agy_contract::AGY_TUI_STREAM_SECONDS;
    use crate::store::{
        account_store::AccountStore, db, memory::MemoryStore, settings_store::SettingsStore,
    };

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    let account_store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
    let settings = Arc::new(SettingsStore::new(pool.clone()));
    let account_svc = Arc::new(AccountService::new(
        account_store.clone(),
        Arc::new(MemoryStore::new()),
        settings,
    ));
    let mut account: Account = serde_json::from_value(json!({
        "id": 0,
        "name": "tui-delivered-live",
        "email": "tui-delivered-live@example.test",
        "platform": "antigravity",
        "status": "active",
        "device_id": "synthetic-device",
        "canonical_env": {},
        "canonical_prompt_env": {},
        "canonical_process": {},
        "concurrency": 4,
        "priority": 50,
        "created_at": Utc::now(),
        "updated_at": Utc::now(),
    }))
    .unwrap();
    account_store.create(&mut account).await.unwrap();
    let account_id = account.id;

    let env_id = "fixture-env".to_owned();
    let env_gen = 6_u64;
    let cred_gen = 3_i64;
    let revision = "a".repeat(64);
    let previous_attempt = "prev-tool-attempt-live".to_owned();
    let attempt_id = "cont-attempt-live".to_owned();
    let policy = AgySystemPromptPolicy::default();

    let cancel_seen = Arc::new(AtomicBool::new(false));
    let stream_events = {
        let env_id = env_id.clone();
        let revision = revision.clone();
        let previous_attempt = previous_attempt.clone();
        let attempt_id = attempt_id.clone();
        move || {
            let env_id = env_id.clone();
            let revision = revision.clone();
            let previous_attempt = previous_attempt.clone();
            let attempt_id = attempt_id.clone();
            async move {
                let (tx, rx) = mpsc::channel::<Result<Bytes, IoError>>(8);
                tokio::spawn(async move {
                    let send_event = |event: Value| {
                        let envelope = json!({
                            "type": "native_event",
                            "request_id": attempt_id,
                            "account_id": account_id,
                            "backend": "agy_tui",
                            "protocol_version": 2,
                            "source_sha256": AGY_CANDIDATE_SHA256,
                            "adapter_revision": revision,
                            "credential_generation": cred_gen,
                            "environment_id": env_id,
                            "environment_generation": env_gen,
                            "event": event,
                        });
                        Bytes::from(format!("{envelope}\n"))
                    };
                    let _ = tx.send(Ok(send_event(json!({"type": "request_accepted"})))).await;
                    let _ = tx
                        .send(Ok(send_event(json!({
                            "type": "tool_results_delivered",
                            "previous_request_id": previous_attempt
                        }))))
                        .await;
                    // 在 80ms 窗口内发出首个真实正文，清空首输出截止。
                    tokio::time::sleep(Duration::from_millis(20)).await;
                    let first_frame = json!({"candidates":[{"content":{"parts":[{"text":"首段真实正文"}]}}]});
                    let _ = tx
                        .send(Ok(send_event(json!({
                            "type": "gemini_response",
                            "data": {"data_base64": STANDARD.encode(first_frame.to_string())}
                        }))))
                        .await;
                    // 跨过 80ms 窗口后继续生成并正常收口。
                    tokio::time::sleep(Duration::from_millis(130)).await;
                    let second_frame = json!({"candidates":[{"content":{"parts":[{"text":"长流后续正文"}]},"finishReason":"STOP"}]});
                    let _ = tx
                        .send(Ok(send_event(json!({
                            "type": "gemini_response",
                            "data": {"data_base64": STANDARD.encode(second_frame.to_string())}
                        }))))
                        .await;
                    let _ = tx
                        .send(Ok(send_event(json!({"type": "completed", "native_tool_pending": false}))))
                        .await;
                    let finalized = json!({
                        "type": "job_finalized",
                        "request_id": attempt_id,
                        "account_id": account_id,
                        "status": "completed",
                        "backend": "agy_tui",
                        "protocol_version": 2,
                        "source_sha256": AGY_CANDIDATE_SHA256,
                        "adapter_revision": revision,
                        "credential_generation": cred_gen,
                        "environment_id": env_id,
                        "environment_generation": env_gen,
                    });
                    let _ = tx.send(Ok(Bytes::from(format!("{finalized}\n")))).await;
                });
                Body::from_stream(ReceiverStream::new(rx))
            }
        }
    };
    let cancel_handler = {
        let cancel_seen = cancel_seen.clone();
        move || {
            let cancel_seen = cancel_seen.clone();
            async move {
                cancel_seen.store(true, Ordering::SeqCst);
                StatusCode::NO_CONTENT
            }
        }
    };
    let app = axum::Router::new()
        .route("/stream", get(stream_events))
        .route("/internal/agy/cancel", post(cancel_handler));
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let server = tokio::spawn(async move {
        let _ = axum::serve(listener, app).await;
    });

    let endpoint = format!("http://{addr}");
    let transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
        account_id,
        endpoint.clone(),
        env_id.clone(),
        env_gen,
        true,
    ));
    let service = Arc::new(GeminiService::new(pool));
    let token = ApiToken {
        id: 12,
        name: "fixture".into(),
        token: "fixture".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let model = "gemini-synthetic";
    let session = "session-delivered-live";
    let calls = vec![json!({"functionCall":{"id":"call_live","name":"Read","args":{"path":"b.rs"}}})];
    let body = json!({"contents":[
        {"role":"user","parts":[{"text":"读取文件"}]},
        {"role":"model","parts":calls},
        {"role":"user","parts":[{"functionResponse":{"id":"call_live","name":"Read","response":{"content":"ok"}}}]},
    ]});
    let batch = ToolBatch::read(&body).unwrap().unwrap();
    let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
    let scope = tool_scope(true, Some(session));
    let pending = Receipt::new(&key, account_id, scope, Some("source-live"), vec![None]);
    assert!(service.receipts.insert(&key, &pending).await.unwrap());

    let started = Instant::now();
    let long_deadline = started + Duration::from_secs(AGY_TUI_STREAM_SECONDS);
    let admission = acquire_admission(&account_svc, &account, long_deadline)
        .await
        .unwrap();
    let snapshot = AgyAccessSnapshot {
        account_id,
        credential_generation: cred_gen,
        access_token: "synthetic-at".into(),
        expires_at: Utc::now().timestamp_millis() + 3_600_000,
        email: account.email.clone(),
    };
    service.registry().turns.insert(
        "source-live".into(),
        ToolTurn {
            token_id: token.id,
            derived_session_id: Some(session.into()),
            account: account.clone(),
            model: RoutedModel {
                requested: model.into(),
                resolved: model.into(),
            },
            runtime_contents: None,
            contents: json!([{"role":"user","parts":[{"text":"读取文件"}]}]),
            calls: batch.calls.clone(),
            call_signatures: vec![None],
            strict_signatures: true,
            deadline: long_deadline,
            admission: Some(admission.clone()),
            transport: transport.clone(),
            previous_request_id: previous_attempt.clone(),
            tui_revision: Some(revision.clone()),
            tui_snapshot: Some(snapshot.clone()),
            tui_credential_relay: false,
            tui_text_followup_system: None,
            client_args: false,
            call_arg_schemas: None,
            bash_cd_strip: false,
            system_prompt_policy: policy.clone(),
            receipt_body: None,
            retained: false,
            claimed: false,
            cutover: None,
            search: None,
            configured_mode: AgyToolContinuationMode::Claim,
            mode: AgyToolContinuationMode::Claim,
            native_model: AgyModelId::Number(36),
            session_scope: Some(session.into()),
            history_closed: None,
            pending_tool_bytes: 0,
            physical_closed: false,
            parked_batch: None,
            base_session_scope: None,
            _history_bytes: None,
            unbudgeted_history: false,
        },
    );

    let Some(Continuation::Generate(_, _, mut claim)) = service
        .continuation(
            &token,
            model,
            &body,
            &[],
            Some(session),
            ResponseProtocol::Messages,
            false,
            "cont-live-http",
            long_deadline,
            None,
        )
        .await
        .unwrap()
    else {
        panic!("热工具轮应命中 Continuation::Generate");
    };
    claim
        .begin_submission(&attempt_id, long_deadline)
        .await
        .unwrap();
    let replay = claim.replay.clone();
    let (primary_tx, mut primary_rx) = mpsc::channel(8);
    let mut output = GeminiOutput {
        primary: Some(primary_tx),
        replay: Some(replay.clone()),
        protocol: ResponseProtocol::Messages,
        first_output_deadline: Some(started + AGY_TUI_FIRST_OUTPUT_TIMEOUT),
        delivered_first_output_timeout: Duration::from_millis(80),
        first_output_ready: false,
        terminal_observed: false,
    };
    let upstream = reqwest::Client::new()
        .get(format!("{endpoint}/stream"))
        .send()
        .await
        .unwrap();
    let scheduling = account_svc.begin_agy_scheduling(Some(session), model, true);

    drive(
        upstream,
        service.clone(),
        "cont-live-http",
        attempt_id,
        Utc::now(),
        None,
        None,
        true,
        false,
        false,
        None,
        token.id,
        account,
        RoutedModel {
            requested: model.into(),
            resolved: model.into(),
        },
        body.clone(),
        Vec::new(),
        None,
        long_deadline,
        admission,
        transport,
        account_svc,
        snapshot,
        None,
        AgyModelId::Number(36),
        policy,
        false,
        false,
        scheduling,
        Some(session.into()),
        ResponseProtocol::Messages,
        Some(session.into()),
        None,
        None,
        None,
        false,
        false,
        Some((previous_attempt.as_str(), revision.as_str())),
        None,
        Some(&mut claim),
        &mut output,
        stops::VisibleStops::new(&body).unwrap(),
    )
    .await
    .expect("窗口内收到真实首输出后应放开至长流预算并正常完成");

    assert!(!cancel_seen.load(Ordering::SeqCst), "正常长流不得触发 cancel_agy");
    assert!(output.first_output_ready);
    assert_eq!(output.first_output_deadline, None);
    let mut received = Vec::new();
    while let Some(frame) = primary_rx.recv().await {
        received.push(frame.unwrap());
    }
    assert_eq!(received.len(), 3);
    assert_eq!(received[0], json!({(messages::PROGRESS_PING):true}));
    assert_eq!(
        received[1]["candidates"][0]["content"]["parts"][0]["text"],
        "首段真实正文"
    );
    assert_eq!(
        received[2]["candidates"][0]["content"]["parts"][0]["text"],
        "长流后续正文"
    );
    let settled = service.receipts.find(&key).await.unwrap().unwrap();
    assert_eq!(settled.phase, "success");

    server.abort();
}

/// 核对热工具续轮在交付工具结果前收到 `agy_tui_native_tool_mismatch`（含 `rejected`/`error` 形态）
/// 与不含 `tool_history_ready` 的 `job_finalized` 时结算为 `orphaned`，
/// 且后续同体重试走 `Continuation::History` 分叉恢复而非 409；
/// 同时验证送达后仍缺少 `tool_history_ready` 时保持 `failed` 保护。@return 无。
#[tokio::test]
async fn tui_hot_continuation_native_tool_mismatch_orphans_and_recovers_via_history_fork() {
    use axum::routing::{get, post};
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use tokio::net::TcpListener;

    use crate::service::agy_contract::AGY_TUI_STREAM_SECONDS;
    use crate::store::{
        account_store::AccountStore, db, memory::MemoryStore, settings_store::SettingsStore,
    };

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    let account_store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
    let settings = Arc::new(SettingsStore::new(pool.clone()));
    let account_svc = Arc::new(AccountService::new(
        account_store.clone(),
        Arc::new(MemoryStore::new()),
        settings,
    ));
    let mut account: Account = serde_json::from_value(json!({
        "id": 0,
        "name": "tui-mismatch-orphan",
        "email": "tui-mismatch-orphan@example.test",
        "platform": "antigravity",
        "status": "active",
        "device_id": "synthetic-device",
        "canonical_env": {},
        "canonical_prompt_env": {},
        "canonical_process": {},
        "concurrency": 4,
        "priority": 50,
        "created_at": Utc::now(),
        "updated_at": Utc::now(),
    }))
    .unwrap();
    account_store.create(&mut account).await.unwrap();
    let account_id = account.id;

    let env_id = "fixture-env".to_owned();
    let env_gen = 6_u64;
    let cred_gen = 3_i64;
    let revision = "a".repeat(64);
    let previous_attempt = "prev-tool-attempt-mismatch".to_owned();
    let policy = AgySystemPromptPolicy::default();

    let stream_events = {
        let env_id = env_id.clone();
        let revision = revision.clone();
        let previous_attempt = previous_attempt.clone();
        move |Path((attempt_id, kind, code, delivered)): Path<(String, String, String, u8)>| {
            let env_id = env_id.clone();
            let revision = revision.clone();
            let previous_attempt = previous_attempt.clone();
            async move {
                let (tx, rx) = mpsc::channel::<Result<Bytes, IoError>>(8);
                tokio::spawn(async move {
                    let send_event = |event: Value| {
                        let envelope = json!({
                            "type": "native_event",
                            "request_id": attempt_id,
                            "account_id": account_id,
                            "backend": "agy_tui",
                            "protocol_version": 2,
                            "source_sha256": AGY_CANDIDATE_SHA256,
                            "adapter_revision": revision,
                            "credential_generation": cred_gen,
                            "environment_id": env_id,
                            "environment_generation": env_gen,
                            "event": event,
                        });
                        Bytes::from(format!("{envelope}\n"))
                    };
                    let _ = tx
                        .send(Ok(send_event(json!({"type": "request_accepted"}))))
                        .await;
                    if delivered != 0 {
                        let _ = tx
                            .send(Ok(send_event(json!({
                                "type": "tool_results_delivered",
                                "previous_request_id": previous_attempt
                            }))))
                            .await;
                    }
                    if kind == "partial_eof" {
                        // 模拟节点传输在结果已送达、模型已输出后断流，禁止重放同一批次。
                        let frame =
                            json!({"candidates":[{"content":{"parts":[{"text":"已输出第一段"}]}}]});
                        let _ = tx.send(Ok(send_event(json!({
                            "type":"gemini_response","data":{"data_base64":STANDARD.encode(frame.to_string())}
                        })))).await;
                        return;
                    }
                    let failure = if kind == "rejected" {
                        json!({"type": "rejected", "code": code})
                    } else if kind == "provider_403" || kind == "provider_403_no_history" {
                        json!({
                            "type": "error",
                            "code": "agy_tui_native_error",
                            "upstream_error": {"code": 403, "status": "PERMISSION_DENIED"},
                            "tui_diagnostic": {
                                "error_code": "provider_permission",
                                "provider_http_status": 403
                            }
                        })
                    } else if kind == "provider_401" {
                        json!({
                            "type": "error",
                            "code": "agy_tui_native_error",
                            "upstream_error": {"code": 401, "status": "UNAUTHENTICATED"},
                            "tui_diagnostic": {
                                "error_code": "provider_authentication",
                                "provider_http_status": 401
                            }
                        })
                    } else if kind == "provider_400" {
                        json!({
                            "type": "error",
                            "code": "agy_tui_native_error",
                            "upstream_error": {"code": 400, "status": "INVALID_ARGUMENT"}
                        })
                    } else {
                        json!({
                            "type": "error",
                            "code": code,
                            "tui_diagnostic": {"error_code": "native_tool_binding"}
                        })
                    };
                    let _ = tx.send(Ok(send_event(failure))).await;
                    let mut finalized = json!({
                        "type": "job_finalized",
                        "request_id": attempt_id,
                        "account_id": account_id,
                        "status": "error",
                        "backend": "agy_tui",
                        "protocol_version": 2,
                        "source_sha256": AGY_CANDIDATE_SHA256,
                        "adapter_revision": revision,
                        "credential_generation": cred_gen,
                        "environment_id": env_id,
                        "environment_generation": env_gen,
                    });
                    if matches!(kind.as_str(), "provider_403" | "provider_401" | "provider_400") {
                        finalized["tool_history_ready"] = json!(true);
                    }
                    let _ = tx.send(Ok(Bytes::from(format!("{finalized}\n")))).await;
                });
                Body::from_stream(ReceiverStream::new(rx))
            }
        }
    };
    let app = axum::Router::new()
        .route("/stream/:attempt/:kind/:code/:delivered", get(stream_events))
        .route("/internal/agy/cancel", post(|| async { StatusCode::NO_CONTENT }));
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let server = tokio::spawn(async move {
        let _ = axum::serve(listener, app).await;
    });

    let endpoint = format!("http://{addr}");
    let transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
        account_id,
        endpoint.clone(),
        env_id.clone(),
        env_gen,
        true,
    ));
    let service = Arc::new(GeminiService::new(pool));
    let token = ApiToken {
        id: 14,
        name: "fixture".into(),
        token: "fixture".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let model = "gemini-synthetic";
    let snapshot = AgyAccessSnapshot {
        account_id,
        credential_generation: cred_gen,
        access_token: "synthetic-at".into(),
        expires_at: Utc::now().timestamp_millis() + 3_600_000,
        email: account.email.clone(),
    };

    for (index, (kind, code, delivered, expect_orphaned)) in [
        ("rejected", "agy_tui_native_tool_mismatch", false, true),
        ("error", "agy_tui_native_tool_mismatch", false, true),
        ("rejected", "agy_tui_stream_mismatch", false, true),
        ("rejected", "agy_tui_native_tool_mismatch", true, false),
        ("provider_403", "agy_tui_native_error", true, true),
        ("provider_401", "agy_tui_native_error", true, true),
        ("provider_403_no_history", "agy_tui_native_error", true, false),
        ("provider_400", "agy_tui_native_error", true, false),
        ("partial_eof", "stream_closed", true, false),
    ]
    .into_iter()
    .enumerate()
    {
        let session = format!("session-mismatch-{index}");
        let source_id = format!("source-mismatch-{index}");
        let call_id = format!("call_mismatch_{index}");
        let attempt_id = format!("cont-attempt-mismatch-{index}");
        let http_id = format!("cont-mismatch-http-{index}");
        let calls = vec![
            json!({"functionCall":{"id":call_id,"name":"Read","args":{"path":"a.rs"}}}),
        ];
        // 400 会保留可重新领取的原轮。每个独立场景使用自己的前缀，避免命中另一会话的待回填保护。
        let body = json!({"contents":[
            {"role":"user","parts":[{"text":format!("读取文件-{index}")}]},
            {"role":"model","parts":calls},
            {"role":"user","parts":[{"functionResponse":{"id":call_id,"name":"Read","response":{"content":"ok"}}}]},
        ]});
        let batch = ToolBatch::read(&body).unwrap().unwrap();
        let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
        let scope = tool_scope(true, Some(session.as_str()));
        let pending = Receipt::new(&key, account_id, scope, Some(source_id.as_str()), vec![None]);
        assert!(service.receipts.insert(&key, &pending).await.unwrap());

        let started = Instant::now();
        let long_deadline = started + Duration::from_secs(AGY_TUI_STREAM_SECONDS);
        let admission = acquire_admission(&account_svc, &account, long_deadline)
            .await
            .unwrap();
        service.registry().turns.insert(
            source_id.clone(),
            ToolTurn {
                token_id: token.id,
                derived_session_id: Some(session.clone()),
                account: account.clone(),
                model: RoutedModel {
                    requested: model.into(),
                    resolved: model.into(),
                },
                runtime_contents: None,
                contents: json!(batch.prefix()),
                calls: batch.calls.clone(),
                call_signatures: vec![None],
                strict_signatures: true,
                deadline: long_deadline,
                admission: Some(admission.clone()),
                transport: transport.clone(),
                previous_request_id: previous_attempt.clone(),
                tui_revision: Some(revision.clone()),
                tui_snapshot: Some(snapshot.clone()),
                tui_credential_relay: false,
                tui_text_followup_system: None,
                client_args: false,
            call_arg_schemas: None,
            bash_cd_strip: false,
                system_prompt_policy: policy.clone(),
                receipt_body: None,
                retained: false,
                claimed: false,
                cutover: None,
                search: None,
                configured_mode: AgyToolContinuationMode::Claim,
                mode: AgyToolContinuationMode::Claim,
                native_model: AgyModelId::Number(36),
                session_scope: Some(session.clone()),
                history_closed: None,
                pending_tool_bytes: 0,
                physical_closed: false,
                parked_batch: None,
                base_session_scope: None,
                _history_bytes: None,
                unbudgeted_history: false,
            },
        );

        let Some(Continuation::Generate(_, _, mut claim)) = service
            .continuation(
                &token,
                model,
                &body,
                &[],
                Some(session.as_str()),
                ResponseProtocol::Messages,
                false,
                &http_id,
                long_deadline,
                None,
            )
            .await
            .unwrap()
        else {
            panic!("case {kind}/{code}: 热工具轮应命中 Continuation::Generate");
        };
        assert!(!claim.history_only);
        claim
            .begin_submission(&attempt_id, long_deadline)
            .await
            .unwrap();
        let (primary_tx, _primary_rx) = mpsc::channel(8);
        let mut output = GeminiOutput {
            primary: Some(primary_tx),
            replay: Some(claim.replay.clone()),
            protocol: ResponseProtocol::Messages,
            first_output_deadline: Some(started + AGY_TUI_FIRST_OUTPUT_TIMEOUT),
            delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
            first_output_ready: false,
            terminal_observed: false,
        };
        let upstream = reqwest::Client::new()
            .get(format!(
                "{endpoint}/stream/{attempt_id}/{kind}/{code}/{}",
                u8::from(delivered)
            ))
            .send()
            .await
            .unwrap();
        let scheduling = account_svc.begin_agy_scheduling(Some(session.as_str()), model, true);

        let result = drive(
            upstream,
            service.clone(),
            &http_id,
            attempt_id,
            Utc::now(),
            None,
            None,
            true,
            false,
            false,
            None,
            token.id,
            account.clone(),
            RoutedModel {
                requested: model.into(),
                resolved: model.into(),
            },
            body.clone(),
            Vec::new(),
            None,
            long_deadline,
            admission,
            transport.clone(),
            account_svc.clone(),
            snapshot.clone(),
            None,
            AgyModelId::Number(36),
            policy.clone(),
            false,
            false,
            scheduling,
            Some(session.clone()),
            ResponseProtocol::Messages,
            Some(session.clone()),
            None,
            None,
            None,
            false,
            false,
            Some((previous_attempt.as_str(), revision.as_str())),
            None,
            Some(&mut claim),
            &mut output,
            stops::VisibleStops::new(&body).unwrap(),
        )
        .await;
        let error = result.expect_err("原生失败应返回错误");
        if kind == "partial_eof" {
            assert!(output.first_output_ready);
            assert!(error.to_string().contains("工具结果已送达"));
        }
        if kind.starts_with("provider_") {
            assert!(
                matches!(&error, AppError::AgyProvider { .. }),
                "case {kind}/{code}/delivered={delivered}: {error}"
            );
        } else {
            assert!(
                matches!(&error, AppError::BadGateway(_)),
                "case {kind}/{code}/delivered={delivered}: {error}"
            );
        }
        output.fail(error).await;

        let settled = service.receipts.find(&key).await.unwrap().unwrap();
        let retry_req = format!("retry-same-body-{index}");
        let retry = service
            .continuation(
                &token,
                model,
                &body,
                &[],
                Some(session.as_str()),
                ResponseProtocol::Messages,
                false,
                &retry_req,
                long_deadline,
                None,
            )
            .await;
        if expect_orphaned {
            assert_eq!(
                settled.phase, "orphaned",
                "case {kind}/{code}: 送达前失配且已物理收口应结算为 orphaned"
            );
            let Some(Continuation::History(fork, retry_body_key, Some(next))) = retry.unwrap()
            else {
                panic!("case {kind}/{code}: 同体重试应进入 Continuation::History 历史分叉恢复");
            };
            assert!(fork.history_fork.is_some());
            assert!(next.recovered);
            let Continuation::Generate(_, _, recovered_claim) = service
                .begin_history(
                    &fork,
                    retry_body_key,
                    Some(next),
                    &token,
                    &account,
                    model,
                    &AgyModelId::Number(36),
                    ResponseProtocol::Messages,
                    Some(session.as_str()),
                    &retry_req,
                    long_deadline,
                    None,
                    &body,
                    &[],
                )
                .unwrap()
            else {
                panic!("case {kind}/{code}: 历史分叉应取得独立历史发送权");
            };
            assert!(recovered_claim.independent_history);
        } else if kind == "provider_400" {
            assert_eq!(
                settled.phase, "waiting",
                "未观测模型输出的 400 输入拒绝应走 restore_unsent 退回 waiting"
            );
        } else {
            assert_eq!(
                settled.phase, "failed",
                "送达后缺少 tool_history_ready 仍应维持 failed 保护"
            );
            assert!(matches!(
                retry,
                Err(AppError::AgyToolContinuationTerminal { .. })
            ));
        }
    }

    server.abort();
}

/// 核对 `tui_cancelled_exit` 仅认可状态为 `cancelled`、内核修订匹配且可选凭据代次一致的 V2 收口回执。@return 无。
#[test]
fn tui_cancelled_exit_verifies_status_revision_and_optional_generation() {
    let revision = "a".repeat(64);
    let base = json!({
        "type": "job_finalized",
        "status": "cancelled",
        "backend": "agy_tui",
        "protocol_version": 2,
        "source_sha256": AGY_CANDIDATE_SHA256,
        "adapter_revision": revision,
        "credential_generation": 3,
    });
    let previous = Some(("prev-attempt", revision.as_str()));
    assert!(tui_cancelled_exit(&base, 3, previous));
    assert!(tui_cancelled_exit(&base, 3, None));

    // 远端无诊断事实或 abandoned 路径允许省略 credential_generation。
    let mut without_gen = base.clone();
    without_gen.as_object_mut().unwrap().remove("credential_generation");
    assert!(tui_cancelled_exit(&without_gen, 3, previous));

    let mut null_gen = base.clone();
    null_gen["credential_generation"] = Value::Null;
    assert!(tui_cancelled_exit(&null_gen, 3, previous));

    // 显式携带不匹配凭据代次、错误修订或非 cancelled 状态时必须拒绝。
    for (field, bad) in [
        ("credential_generation", json!(4)),
        ("credential_generation", json!("3")),
        ("adapter_revision", json!("b".repeat(64))),
        ("status", json!("error")),
        ("status", json!("completed")),
    ] {
        let mut bad_event = base.clone();
        bad_event[field] = bad;
        assert!(!tui_cancelled_exit(&bad_event, 3, previous), "field={field}");
    }
}

/// 核对热工具续轮在 `system_update` cutover 排空取消时的回执结算边界：
/// - 送达前且零可见输出收到已认证 `job_finalized(status="cancelled")`（不含 `tool_history_ready`）时结算为 `orphaned`（`source_closed=1`），
///   且后续同体重试通过 `Continuation::History` 历史分叉恢复而非 409；
/// - 工具结果已送达（含 cutover 触发后在途到达）但缺少 `tool_history_ready`、已输出可见帧、
///   `job_finalized` 状态非 `cancelled` 或缺少 `job_finalized` 时仍维持 `failed` 保护；
/// - cutover 触发后在途到达 `tool_results_delivered` 且附带 `tool_history_ready=true` 时命中 `history_ready` 正常恢复。@return 无。
#[tokio::test]
async fn tui_hot_continuation_system_update_cutover_orphans_pre_delivery_and_protects_boundaries() {
    use axum::routing::{get, post};
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use std::collections::HashMap;
    use std::sync::Mutex;
    use tokio::net::TcpListener;
    use tokio::sync::{Notify, watch};

    use crate::service::agy_contract::AGY_TUI_STREAM_SECONDS;
    use crate::service::system_update::CutoverScope;
    use crate::store::{
        account_store::AccountStore, db, memory::MemoryStore, settings_store::SettingsStore,
    };

    #[derive(Clone, Copy)]
    enum DeliveryTiming {
        None,
        BeforeCutover,
        InFlightAfterCutover,
    }

    #[derive(Clone, Copy)]
    struct CutoverCase {
        name: &'static str,
        delivery: DeliveryTiming,
        visible_before_cutover: bool,
        finalized_status: Option<&'static str>,
        tool_history_ready: bool,
        include_cred_gen: bool,
        expect_orphaned: bool,
    }

    let cases = [
        CutoverCase {
            name: "pre_delivery_cancelled",
            delivery: DeliveryTiming::None,
            visible_before_cutover: false,
            finalized_status: Some("cancelled"),
            tool_history_ready: false,
            include_cred_gen: true,
            expect_orphaned: true,
        },
        CutoverCase {
            name: "pre_delivery_cancelled_without_cred_gen",
            delivery: DeliveryTiming::None,
            visible_before_cutover: false,
            finalized_status: Some("cancelled"),
            tool_history_ready: false,
            include_cred_gen: false,
            expect_orphaned: true,
        },
        CutoverCase {
            name: "delivered_before_cutover_without_history_ready",
            delivery: DeliveryTiming::BeforeCutover,
            visible_before_cutover: false,
            finalized_status: Some("cancelled"),
            tool_history_ready: false,
            include_cred_gen: true,
            expect_orphaned: false,
        },
        CutoverCase {
            name: "delivered_in_flight_after_cutover_without_history_ready",
            delivery: DeliveryTiming::InFlightAfterCutover,
            visible_before_cutover: false,
            finalized_status: Some("cancelled"),
            tool_history_ready: false,
            include_cred_gen: true,
            expect_orphaned: false,
        },
        CutoverCase {
            name: "delivered_in_flight_after_cutover_with_history_ready",
            delivery: DeliveryTiming::InFlightAfterCutover,
            visible_before_cutover: false,
            finalized_status: Some("cancelled"),
            tool_history_ready: true,
            include_cred_gen: true,
            expect_orphaned: true,
        },
        CutoverCase {
            name: "visible_output_before_cutover_without_history_ready",
            delivery: DeliveryTiming::None,
            visible_before_cutover: true,
            finalized_status: Some("cancelled"),
            tool_history_ready: false,
            include_cred_gen: true,
            expect_orphaned: false,
        },
        CutoverCase {
            name: "pre_delivery_finalized_error_without_history_ready",
            delivery: DeliveryTiming::None,
            visible_before_cutover: false,
            finalized_status: Some("error"),
            tool_history_ready: false,
            include_cred_gen: true,
            expect_orphaned: false,
        },
        CutoverCase {
            name: "pre_delivery_eof_without_finalized",
            delivery: DeliveryTiming::None,
            visible_before_cutover: false,
            finalized_status: None,
            tool_history_ready: false,
            include_cred_gen: true,
            expect_orphaned: false,
        },
    ];

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    let account_store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
    let settings = Arc::new(SettingsStore::new(pool.clone()));
    let account_svc = Arc::new(AccountService::new(
        account_store.clone(),
        Arc::new(MemoryStore::new()),
        settings,
    ));
    let mut account: Account = serde_json::from_value(json!({
        "id": 0,
        "name": "tui-cutover-orphan",
        "email": "tui-cutover-orphan@example.test",
        "platform": "antigravity",
        "status": "active",
        "device_id": "synthetic-device",
        "canonical_env": {},
        "canonical_prompt_env": {},
        "canonical_process": {},
        "concurrency": 4,
        "priority": 50,
        "created_at": Utc::now(),
        "updated_at": Utc::now(),
    }))
    .unwrap();
    account_store.create(&mut account).await.unwrap();
    let account_id = account.id;

    let env_id = "fixture-cutover-env".to_owned();
    let env_gen = 8_u64;
    let cred_gen = 5_i64;
    let revision = "c".repeat(64);
    let previous_attempt = "prev-tool-attempt-cutover".to_owned();
    let policy = AgySystemPromptPolicy::default();

    let case_map: Arc<Mutex<HashMap<String, (CutoverCase, Arc<Notify>, Arc<Notify>)>>> =
        Arc::new(Mutex::new(HashMap::new()));

    let stream_events = {
        let env_id = env_id.clone();
        let revision = revision.clone();
        let previous_attempt = previous_attempt.clone();
        let case_map = case_map.clone();
        move |Path(attempt_id): Path<String>| {
            let env_id = env_id.clone();
            let revision = revision.clone();
            let previous_attempt = previous_attempt.clone();
            let case_map = case_map.clone();
            async move {
                let (spec, ready, cancelled) = case_map
                    .lock()
                    .unwrap()
                    .get(&attempt_id)
                    .cloned()
                    .expect("测试夹具应提前登记 attempt_id");
                let (tx, rx) = mpsc::channel::<Result<Bytes, IoError>>(16);
                tokio::spawn(async move {
                    let send_event = |event: Value| {
                        let envelope = json!({
                            "type": "native_event",
                            "request_id": attempt_id,
                            "account_id": account_id,
                            "backend": "agy_tui",
                            "protocol_version": 2,
                            "source_sha256": AGY_CANDIDATE_SHA256,
                            "adapter_revision": revision,
                            "credential_generation": cred_gen,
                            "environment_id": env_id,
                            "environment_generation": env_gen,
                            "event": event,
                        });
                        Bytes::from(format!("{envelope}\n"))
                    };
                    let _ = tx
                        .send(Ok(send_event(json!({"type": "request_accepted"}))))
                        .await;
                    if matches!(spec.delivery, DeliveryTiming::BeforeCutover) {
                        let _ = tx
                            .send(Ok(send_event(json!({
                                "type": "tool_results_delivered",
                                "previous_request_id": previous_attempt
                            }))))
                            .await;
                    }
                    if spec.visible_before_cutover {
                        let frame = json!({
                            "candidates": [{"content": {"parts": [{"text": "排空前已输出的可见正文"}]}}]
                        });
                        let _ = tx
                            .send(Ok(send_event(json!({
                                "type": "gemini_response",
                                "data": {"data_base64": STANDARD.encode(frame.to_string())}
                            }))))
                            .await;
                    }
                    ready.notify_one();
                    cancelled.notified().await;
                    if matches!(spec.delivery, DeliveryTiming::InFlightAfterCutover) {
                        let _ = tx
                            .send(Ok(send_event(json!({
                                "type": "tool_results_delivered",
                                "previous_request_id": previous_attempt
                            }))))
                            .await;
                    }
                    if let Some(status) = spec.finalized_status {
                        let _ = tx
                            .send(Ok(send_event(json!({
                                "type": status,
                                "code": if status == "cancelled" { "request_cancelled" } else { "agy_tui_execution_failed" }
                            }))))
                            .await;
                        let mut finalized = json!({
                            "type": "job_finalized",
                            "request_id": attempt_id,
                            "account_id": account_id,
                            "status": status,
                            "backend": "agy_tui",
                            "protocol_version": 2,
                            "source_sha256": AGY_CANDIDATE_SHA256,
                            "adapter_revision": revision,
                            "environment_id": env_id,
                            "environment_generation": env_gen,
                        });
                        if spec.include_cred_gen {
                            finalized["credential_generation"] = json!(cred_gen);
                        }
                        if spec.tool_history_ready {
                            finalized["tool_history_ready"] = json!(true);
                        }
                        let _ = tx.send(Ok(Bytes::from(format!("{finalized}\n")))).await;
                    }
                });
                Body::from_stream(ReceiverStream::new(rx))
            }
        }
    };
    let cancel_handler = {
        let case_map = case_map.clone();
        move |Json(payload): Json<Value>| {
            let case_map = case_map.clone();
            async move {
                if let Some(id) = payload["request_id"].as_str()
                    && let Some((_, _, cancelled)) = case_map.lock().unwrap().get(id).cloned()
                {
                    cancelled.notify_one();
                }
                StatusCode::NO_CONTENT
            }
        }
    };
    let app = axum::Router::new()
        .route("/stream/:attempt", get(stream_events))
        .route("/internal/agy/cancel", post(cancel_handler));
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let server = tokio::spawn(async move {
        let _ = axum::serve(listener, app).await;
    });

    let endpoint = format!("http://{addr}");
    let transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
        account_id,
        endpoint.clone(),
        env_id.clone(),
        env_gen,
        true,
    ));
    let service = Arc::new(GeminiService::new(pool));
    let token = ApiToken {
        id: 19,
        name: "fixture-cutover".into(),
        token: "fixture-cutover".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let model = "gemini-synthetic";
    let snapshot = AgyAccessSnapshot {
        account_id,
        credential_generation: cred_gen,
        access_token: "synthetic-at".into(),
        expires_at: Utc::now().timestamp_millis() + 3_600_000,
        email: account.email.clone(),
    };

    for (index, spec) in cases.into_iter().enumerate() {
        let session = format!("session-cutover-{index}");
        let source_id = format!("source-cutover-{index}");
        let call_id = format!("call_cutover_{index}");
        let attempt_id = format!("cont-attempt-cutover-{index}");
        let http_id = format!("cont-cutover-http-{index}");
        let ready = Arc::new(Notify::new());
        let cancelled = Arc::new(Notify::new());
        case_map
            .lock()
            .unwrap()
            .insert(attempt_id.clone(), (spec, ready.clone(), cancelled));

        let calls = vec![
            json!({"functionCall":{"id":call_id,"name":"Read","args":{"path":"a.rs"}}}),
        ];
        let body = json!({"contents":[
            {"role":"user","parts":[{"text":"读取文件"}]},
            {"role":"model","parts":calls},
            {"role":"user","parts":[{"functionResponse":{"id":call_id,"name":"Read","response":{"content":"ok"}}}]},
        ]});
        let batch = ToolBatch::read(&body).unwrap().unwrap();
        let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
        let scope = tool_scope(true, Some(session.as_str()));
        let pending = Receipt::new(&key, account_id, scope, Some(source_id.as_str()), vec![None]);
        assert!(service.receipts.insert(&key, &pending).await.unwrap());

        let started = Instant::now();
        let long_deadline = started + Duration::from_secs(AGY_TUI_STREAM_SECONDS);
        let admission = acquire_admission(&account_svc, &account, long_deadline)
            .await
            .unwrap();
        let (cutover_tx, cutover_rx) = watch::channel(None);
        let cutover = InferenceCutover::new(cutover_rx);
        service.registry().turns.insert(
            source_id.clone(),
            ToolTurn {
                token_id: token.id,
                derived_session_id: Some(session.clone()),
                account: account.clone(),
                model: RoutedModel {
                    requested: model.into(),
                    resolved: model.into(),
                },
                runtime_contents: None,
                contents: json!([{"role":"user","parts":[{"text":"读取文件"}]}]),
                calls: batch.calls.clone(),
                call_signatures: vec![None],
                strict_signatures: true,
                deadline: long_deadline,
                admission: Some(admission.clone()),
                transport: transport.clone(),
                previous_request_id: previous_attempt.clone(),
                tui_revision: Some(revision.clone()),
                tui_snapshot: Some(snapshot.clone()),
                tui_credential_relay: false,
                tui_text_followup_system: None,
                client_args: false,
            call_arg_schemas: None,
            bash_cd_strip: false,
                system_prompt_policy: policy.clone(),
                receipt_body: None,
                retained: false,
                claimed: false,
                cutover: Some(cutover.clone()),
                search: None,
                configured_mode: AgyToolContinuationMode::Claim,
                mode: AgyToolContinuationMode::Claim,
                native_model: AgyModelId::Number(36),
                session_scope: Some(session.clone()),
                history_closed: None,
                pending_tool_bytes: 0,
                physical_closed: false,
                parked_batch: None,
                base_session_scope: None,
                _history_bytes: None,
                unbudgeted_history: false,
            },
        );

        let Some(Continuation::Generate(_, _, mut claim)) = service
            .continuation(
                &token,
                model,
                &body,
                &[],
                Some(session.as_str()),
                ResponseProtocol::Messages,
                false,
                &http_id,
                long_deadline,
                Some(cutover.clone()),
            )
            .await
            .unwrap()
        else {
            panic!("case {}: 热工具轮应命中 Continuation::Generate", spec.name);
        };
        assert!(!claim.history_only);
        claim
            .begin_submission(&attempt_id, long_deadline)
            .await
            .unwrap();
        let (primary_tx, mut primary_rx) = mpsc::channel(8);
        let mut output = GeminiOutput {
            primary: Some(primary_tx),
            replay: Some(claim.replay.clone()),
            protocol: ResponseProtocol::Messages,
            first_output_deadline: Some(started + AGY_TUI_FIRST_OUTPUT_TIMEOUT),
            delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
            first_output_ready: false,
            terminal_observed: false,
        };
        let upstream = reqwest::Client::new()
            .get(format!("{endpoint}/stream/{attempt_id}"))
            .send()
            .await
            .unwrap();
        let scheduling = account_svc.begin_agy_scheduling(Some(session.as_str()), model, true);

        let trigger = tokio::spawn(async move {
            // 按场景等待前置事件真正被 drive 消费后再触发 system_update cutover，避免时序竞争。
            if matches!(spec.delivery, DeliveryTiming::BeforeCutover) {
                let frame = primary_rx.recv().await.unwrap().unwrap();
                assert!(frame.get(messages::PROGRESS_PING).is_some());
            } else if spec.visible_before_cutover {
                let frame = primary_rx.recv().await.unwrap().unwrap();
                assert!(frame.get("candidates").is_some());
            } else {
                ready.notified().await;
            }
            let _ = cutover_tx.send(Some(CutoverScope {
                epoch: Uuid::new_v4(),
                preserve_tui: false,
                cancel_tui_inference: true,
            }));
        });

        let result = tokio::time::timeout(
            Duration::from_secs(5),
            drive(
                upstream,
                service.clone(),
                &http_id,
                attempt_id,
                Utc::now(),
                None,
                None,
                true,
                false,
                false,
                None,
                token.id,
                account.clone(),
                RoutedModel {
                    requested: model.into(),
                    resolved: model.into(),
                },
                body.clone(),
                Vec::new(),
                None,
                long_deadline,
                admission,
                transport.clone(),
                account_svc.clone(),
                snapshot.clone(),
                None,
                AgyModelId::Number(36),
                policy.clone(),
                false,
                false,
                scheduling,
                Some(session.clone()),
                ResponseProtocol::Messages,
                Some(session.clone()),
                None,
                None,
                None,
                false,
                false,
                Some((previous_attempt.as_str(), revision.as_str())),
                Some(cutover),
                Some(&mut claim),
                &mut output,
                stops::VisibleStops::new(&body).unwrap(),
            ),
        )
        .await
        .expect("cutover 收口不应超时");
        trigger.await.unwrap();
        if spec.finalized_status.is_some() {
            result.expect("收到 job_finalized 的排空取消应正常退出 drive 并完成结算");
        } else {
            assert!(
                matches!(result, Err(AppError::BadGateway(_))),
                "case {}: 缺少 job_finalized 的提前 EOF 应返回网关错误",
                spec.name
            );
        }
        assert!(
            !claim.replay.pending(),
            "case {}: 排空取消应终结 ToolReplay",
            spec.name
        );

        let settled = service.receipts.find(&key).await.unwrap().unwrap();
        let retry_req = format!("retry-cutover-{index}");
        let retry = service
            .continuation(
                &token,
                model,
                &body,
                &[],
                Some(session.as_str()),
                ResponseProtocol::Messages,
                false,
                &retry_req,
                long_deadline,
                None,
            )
            .await;
        if spec.expect_orphaned {
            assert_eq!(
                settled.phase, "orphaned",
                "case {}: 应结算为 orphaned",
                spec.name
            );
            assert!(
                settled.source_closed,
                "case {}: orphaned 落盘应同步置位 source_closed=1",
                spec.name
            );
            let Some(Continuation::History(fork, retry_body_key, Some(next))) = retry.unwrap()
            else {
                panic!("case {}: 同体重试应进入 Continuation::History 历史分叉恢复", spec.name);
            };
            assert!(fork.history_fork.is_some());
            assert!(next.recovered);
            let Continuation::Generate(_, _, recovered_claim) = service
                .begin_history(
                    &fork,
                    retry_body_key,
                    Some(next),
                    &token,
                    &account,
                    model,
                    &AgyModelId::Number(36),
                    ResponseProtocol::Messages,
                    Some(session.as_str()),
                    &retry_req,
                    long_deadline,
                    None,
                    &body,
                    &[],
                )
                .unwrap()
            else {
                panic!("case {}: 历史分叉应取得独立历史发送权", spec.name);
            };
            assert!(recovered_claim.independent_history);
        } else {
            assert_eq!(
                settled.phase, "failed",
                "case {}: 反向边界仍应维持 failed 保护",
                spec.name
            );
            assert!(
                matches!(retry, Err(AppError::AgyToolContinuationTerminal { .. })),
                "case {}: failed 保护下同体重试应返回 409 AGY_TOOL_CONTINUATION_TERMINAL",
                spec.name
            );
        }
    }

    server.abort();
}

/// 核对登记前拒绝和进度后的受信拒绝分别具备发送前依据。@return 无。
#[test]
fn tui_preflight_rejection_distinguishes_progress_and_submission() {
    let mut event = json!({"code":"agy_tui_history_mismatch"});
    assert!(tui_rejected_before_send(&event, false, false, 5));
    assert!(!tui_rejected_before_send(&event, false, true, 5));
    assert!(!tui_rejected_before_send(&event, true, false, 5));
    event["before_send"] = json!(true);
    event["credential_generation"] = json!(5);
    assert!(tui_rejected_before_send(&event, true, false, 5));
    assert!(!tui_rejected_before_send(&event, true, true, 5));
    assert!(!tui_rejected_before_send(&event, true, false, 6));
    event["code"] = json!("request_already_registered");
    assert!(!tui_rejected_before_send(&event, false, false, 5));
}

/// 核对热续轮私有流提前 EOF 时经 `/internal/agy/cancel` 短步长对账（含 `202->200` 期间并发重试 `mark_closing()`、
/// 送达前断流补核 `tool_delivery_event` 以及旧发送器 204/伪造归属 fail-closed）。@return 无。
#[tokio::test]
async fn tui_hot_continuation_premature_eof_reconciles_to_orphaned_and_protects_fail_closed() {
    use std::sync::atomic::{AtomicUsize, Ordering};
    use axum::Router;
    use axum::http::HeaderMap;
    use axum::response::IntoResponse;
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use tokio::net::TcpListener;

    use crate::service::system_update::CutoverScope;
    use crate::store::{
        account_store::AccountStore, db, memory::MemoryStore, settings_store::SettingsStore,
    };

    #[derive(Clone, Copy)]
    enum EofCase {
        DeliveredThenClosingThenOrphaned,
        PreDeliveryReconcilesDeliveryProof,
        PartialVisibleOutputEofStaysFailed,
        PartialVisibleOutputErrorThenEofStaysFailed,
        CutoverPreDeliveryEofReconcilesOrphaned,
        Legacy204FailClosed,
        SpoofedEnvFailClosed,
    }

    install_default_drivers();

    for case in [
        EofCase::DeliveredThenClosingThenOrphaned,
        EofCase::PreDeliveryReconcilesDeliveryProof,
        EofCase::PartialVisibleOutputEofStaysFailed,
        EofCase::PartialVisibleOutputErrorThenEofStaysFailed,
        EofCase::CutoverPreDeliveryEofReconcilesOrphaned,
        EofCase::Legacy204FailClosed,
        EofCase::SpoofedEnvFailClosed,
    ] {
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        db::migrate(&pool, "sqlite").await.unwrap();
        let account_store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
        let settings = Arc::new(SettingsStore::new(pool.clone()));
        let account_svc = Arc::new(AccountService::new(
            account_store.clone(),
            Arc::new(MemoryStore::new()),
            settings,
        ));
        let mut account: Account = serde_json::from_value(json!({
            "id": 0,
            "name": "tui-eof-reconcile",
            "email": "tui-eof-reconcile@example.test",
            "platform": "antigravity",
            "status": "active",
            "device_id": "synthetic-device",
            "canonical_env": {},
            "canonical_prompt_env": {},
            "canonical_process": {},
            "concurrency": 4,
            "priority": 50,
            "created_at": Utc::now(),
            "updated_at": Utc::now(),
        }))
        .unwrap();
        account_store.create(&mut account).await.unwrap();
        let service = Arc::new(GeminiService::new(pool));
        let token = ApiToken {
            id: 29,
            name: "fixture-eof".into(),
            token: "fixture-eof".into(),
            allowed_accounts: String::new(),
            blocked_accounts: String::new(),
            status: ApiTokenStatus::Active,
            created_at: Utc::now(),
            updated_at: Utc::now(),
        };
        let model = "gemini-4-neon";
        let session = format!("eof-sess-{}", Uuid::new_v4().simple());
        let env_id = format!("env-eof-{}", Uuid::new_v4().simple());
        let revision = "b".repeat(64);
        let source_id = Uuid::new_v4().to_string();
        let previous_attempt = Uuid::new_v4().to_string();
        let attempt_id = Uuid::new_v4().to_string();
        let http_id = Uuid::new_v4().to_string();
        let call = json!({"id":"call_eof_1","name":"Bash","args":{"command":"ls"}});
        let body = json!({"contents":[
            {"role":"user","parts":[{"text":"查看目录"}]},
            {"role":"model","parts":[{"functionCall":call.clone()}]},
            {"role":"user","parts":[{"functionResponse":{"id":"call_eof_1","name":"Bash","response":{"result":"ok"}}}]}
        ]});
        let batch = ToolBatch::read(&body).unwrap().unwrap();
        let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
        let receipt = Receipt::new(
            &key,
            account.id,
            tool_scope(true, Some(session.as_str())),
            Some(&source_id),
            vec![None],
        );
        assert!(service.receipts.insert(&key, &receipt).await.unwrap());

        let (first_closing_tx, mut first_closing_rx) = watch::channel(false);
        let (allow_finalized_tx, allow_finalized_rx) = watch::channel(false);
        let cancel_calls = Arc::new(AtomicUsize::new(0));
        let cancel_handler = {
            let env_id = env_id.clone();
            let revision = revision.clone();
            let previous_attempt = previous_attempt.clone();
            let attempt_id = attempt_id.clone();
            let first_closing_tx = first_closing_tx.clone();
            let allow_finalized_rx = allow_finalized_rx.clone();
            let cancel_calls = cancel_calls.clone();
            let account_id = account.id;
            move |headers: HeaderMap| {
                let count = cancel_calls.fetch_add(1, Ordering::SeqCst) + 1;
                let env_id = env_id.clone();
                let revision = revision.clone();
                let previous_attempt = previous_attempt.clone();
                let attempt_id = attempt_id.clone();
                let first_closing_tx = first_closing_tx.clone();
                let mut allow_finalized_rx = allow_finalized_rx.clone();
                async move {
                    if !matches!(
                        case,
                        EofCase::CutoverPreDeliveryEofReconcilesOrphaned
                            | EofCase::PartialVisibleOutputErrorThenEofStaysFailed
                    ) {
                        assert_eq!(
                            headers
                                .get("x-v3-agy-await-finalized")
                                .and_then(|v| v.to_str().ok()),
                            Some("1")
                        );
                    }
                    match case {
                        EofCase::DeliveredThenClosingThenOrphaned => {
                            if count == 1 {
                                let _ = first_closing_tx.send(true);
                                (StatusCode::ACCEPTED, axum::Json(json!({"state": "closing"})))
                                    .into_response()
                            } else {
                                let _ = allow_finalized_rx.wait_for(|ready| *ready).await;
                                (
                                    StatusCode::OK,
                                    axum::Json(json!({
                                        "state": "finalized",
                                        "event": {
                                            "type": "job_finalized",
                                            "request_id": attempt_id,
                                            "account_id": account_id,
                                            "environment_id": env_id,
                                            "environment_generation": 4,
                                            "source_sha256": crate::service::agy_contract::AGY_161_SHA256,
                                            "backend": "agy_tui",
                                            "protocol_version": 2,
                                            "adapter_revision": revision,
                                            "credential_generation": 9,
                                            "status": "cancelled",
                                            "tool_history_ready": true
                                        },
                                        "tool_delivery_event": null,
                                        "search_result_emitted": false
                                    })),
                                )
                                    .into_response()
                            }
                        }
                        EofCase::PartialVisibleOutputEofStaysFailed
                        | EofCase::PartialVisibleOutputErrorThenEofStaysFailed => {
                            if headers
                                .get("x-v3-agy-await-finalized")
                                .and_then(|v| v.to_str().ok())
                                != Some("1")
                            {
                                StatusCode::NO_CONTENT.into_response()
                            } else {
                                (
                                    StatusCode::OK,
                                    axum::Json(json!({
                                        "state": "finalized",
                                        "event": {
                                            "type": "job_finalized",
                                            "request_id": attempt_id,
                                            "account_id": account_id,
                                            "environment_id": env_id,
                                            "environment_generation": 4,
                                            "source_sha256": crate::service::agy_contract::AGY_161_SHA256,
                                            "backend": "agy_tui",
                                            "protocol_version": 2,
                                            "adapter_revision": revision,
                                            "credential_generation": 9,
                                            "status": "cancelled",
                                            "tool_history_ready": true
                                        },
                                        "tool_delivery_event": null,
                                        "search_result_emitted": false
                                    })),
                                )
                                    .into_response()
                            }
                        }
                        EofCase::CutoverPreDeliveryEofReconcilesOrphaned => {
                            if headers
                                .get("x-v3-agy-await-finalized")
                                .and_then(|v| v.to_str().ok())
                                != Some("1")
                            {
                                StatusCode::NO_CONTENT.into_response()
                            } else {
                                (
                                    StatusCode::OK,
                                    axum::Json(json!({
                                        "state": "finalized",
                                        "event": {
                                            "type": "job_finalized",
                                            "request_id": attempt_id,
                                            "account_id": account_id,
                                            "environment_id": env_id,
                                            "environment_generation": 4,
                                            "source_sha256": crate::service::agy_contract::AGY_161_SHA256,
                                            "backend": "agy_tui",
                                            "protocol_version": 2,
                                            "adapter_revision": revision,
                                            "credential_generation": 9,
                                            "status": "cancelled"
                                        },
                                        "tool_delivery_event": null,
                                        "search_result_emitted": false
                                    })),
                                )
                                    .into_response()
                            }
                        }
                        EofCase::PreDeliveryReconcilesDeliveryProof => (
                            StatusCode::OK,
                            axum::Json(json!({
                                "state": "finalized",
                                "event": {
                                    "type": "job_finalized",
                                    "request_id": attempt_id,
                                    "account_id": account_id,
                                    "environment_id": env_id,
                                    "environment_generation": 4,
                                    "source_sha256": crate::service::agy_contract::AGY_161_SHA256,
                                    "backend": "agy_tui",
                                    "protocol_version": 2,
                                    "adapter_revision": revision,
                                    "credential_generation": 9,
                                    "status": "cancelled",
                                    "tool_history_ready": true
                                },
                                "tool_delivery_event": {
                                    "type": "native_event",
                                    "request_id": attempt_id,
                                    "account_id": account_id,
                                    "environment_id": env_id,
                                    "environment_generation": 4,
                                    "source_sha256": crate::service::agy_contract::AGY_161_SHA256,
                                    "backend": "agy_tui",
                                    "protocol_version": 2,
                                    "adapter_revision": revision,
                                    "credential_generation": 9,
                                    "event": {
                                        "type": "tool_results_delivered",
                                        "previous_request_id": previous_attempt
                                    }
                                },
                                "search_result_emitted": false
                            })),
                        )
                            .into_response(),
                        EofCase::Legacy204FailClosed => StatusCode::NO_CONTENT.into_response(),
                        EofCase::SpoofedEnvFailClosed => (
                            StatusCode::OK,
                            axum::Json(json!({
                                "state": "finalized",
                                "event": {
                                    "type": "job_finalized",
                                    "request_id": attempt_id,
                                    "account_id": account_id,
                                    "environment_id": "wrong-env",
                                    "environment_generation": 4,
                                    "source_sha256": crate::service::agy_contract::AGY_161_SHA256,
                                    "backend": "agy_tui",
                                    "protocol_version": 2,
                                    "adapter_revision": revision,
                                    "credential_generation": 9,
                                    "status": "cancelled",
                                    "tool_history_ready": true
                                },
                                "tool_delivery_event": null,
                                "search_result_emitted": false
                            })),
                        )
                            .into_response(),
                    }
                }
            }
        };

        let (cutover_eof_tx, cutover_eof_rx) = watch::channel(None);
        let cutover_signal = matches!(case, EofCase::CutoverPreDeliveryEofReconcilesOrphaned)
            .then(|| InferenceCutover::new(cutover_eof_rx));
        let stream_handler = {
            let env_id = env_id.clone();
            let revision = revision.clone();
            let previous_attempt = previous_attempt.clone();
            let attempt_id = attempt_id.clone();
            let account_id = account.id;
            let cutover_eof_tx = cutover_eof_tx.clone();
            move || {
                let mut payload = String::new();
                payload.push_str(
                    &json!({
                        "type": "native_event",
                        "request_id": attempt_id,
                        "account_id": account_id,
                        "environment_id": env_id,
                        "environment_generation": 4,
                        "source_sha256": crate::service::agy_contract::AGY_161_SHA256,
                        "backend": "agy_tui",
                        "protocol_version": 2,
                        "adapter_revision": revision,
                        "credential_generation": 9,
                        "event": {"type": "request_accepted"}
                    })
                    .to_string(),
                );
                payload.push('\n');
                if !matches!(
                    case,
                    EofCase::PreDeliveryReconcilesDeliveryProof
                        | EofCase::CutoverPreDeliveryEofReconcilesOrphaned
                ) {
                    payload.push_str(
                        &json!({
                            "type": "native_event",
                            "request_id": attempt_id,
                            "account_id": account_id,
                            "environment_id": env_id,
                            "environment_generation": 4,
                            "source_sha256": crate::service::agy_contract::AGY_161_SHA256,
                            "backend": "agy_tui",
                            "protocol_version": 2,
                            "adapter_revision": revision,
                            "credential_generation": 9,
                            "event": {
                                "type": "tool_results_delivered",
                                "previous_request_id": previous_attempt
                            }
                        })
                        .to_string(),
                    );
                    payload.push('\n');
                }
                if matches!(
                    case,
                    EofCase::PartialVisibleOutputEofStaysFailed
                        | EofCase::PartialVisibleOutputErrorThenEofStaysFailed
                ) {
                    let frame = json!({"candidates":[{"content":{"parts":[{"text":"已交付部分正文"}]}}]});
                    payload.push_str(
                        &json!({
                            "type": "native_event",
                            "request_id": attempt_id,
                            "account_id": account_id,
                            "environment_id": env_id,
                            "environment_generation": 4,
                            "source_sha256": crate::service::agy_contract::AGY_161_SHA256,
                            "backend": "agy_tui",
                            "protocol_version": 2,
                            "adapter_revision": revision,
                            "credential_generation": 9,
                            "event": {
                                "type": "gemini_response",
                                "data": {"data_base64": STANDARD.encode(frame.to_string())}
                            }
                        })
                        .to_string(),
                    );
                    payload.push('\n');
                }
                if matches!(case, EofCase::PartialVisibleOutputErrorThenEofStaysFailed) {
                    // 复现部分正文 -> 原生 error -> 收口循环读流遇 EOF -> 发送器对账返回 tool_history_ready=true。
                    payload.push_str(
                        &json!({
                            "type": "native_event",
                            "request_id": attempt_id,
                            "account_id": account_id,
                            "environment_id": env_id,
                            "environment_generation": 4,
                            "source_sha256": crate::service::agy_contract::AGY_161_SHA256,
                            "backend": "agy_tui",
                            "protocol_version": 2,
                            "adapter_revision": revision,
                            "credential_generation": 9,
                            "event": {
                                "type": "error",
                                "code": "agy_tui_execution_failed"
                            }
                        })
                        .to_string(),
                    );
                    payload.push('\n');
                }
                let cutover_eof_tx = cutover_eof_tx.clone();
                async move {
                    if matches!(case, EofCase::CutoverPreDeliveryEofReconcilesOrphaned) {
                        let (tx, rx) = mpsc::channel::<Result<Bytes, IoError>>(4);
                        tokio::spawn(async move {
                            let _ = tx.send(Ok(Bytes::from(payload))).await;
                            let _ = cutover_eof_tx.send(Some(CutoverScope {
                                epoch: Uuid::new_v4(),
                                preserve_tui: false,
                                cancel_tui_inference: true,
                            }));
                            // 排空信号触发后不发 job_finalized 即刻关闭流（EOF）。
                            tokio::time::sleep(Duration::from_millis(30)).await;
                        });
                        return (
                            StatusCode::OK,
                            [(axum::http::header::CONTENT_TYPE, "application/x-ndjson")],
                            Body::from_stream(ReceiverStream::new(rx)),
                        );
                    }
                    // 刻意不发送 job_finalized 即刻 EOF，复现线上提前结束场景。
                    (
                        StatusCode::OK,
                        [(axum::http::header::CONTENT_TYPE, "application/x-ndjson")],
                        Body::from(payload),
                    )
                }
            }
        };

        let app = Router::new()
            .route("/stream", axum::routing::get(stream_handler))
            .route("/internal/agy/cancel", axum::routing::post(cancel_handler));
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let endpoint = format!("http://{}", listener.local_addr().unwrap());
        tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });

        let transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
            account.id,
            endpoint.clone(),
            env_id.clone(),
            4,
            true,
        ));
        let started = Instant::now();
        let long_deadline = started + Duration::from_secs(30);
        let admission = acquire_admission(&account_svc, &account, long_deadline)
            .await
            .unwrap();
        let snapshot = AgyAccessSnapshot {
            account_id: account.id,
            credential_generation: 9,
            access_token: "synthetic-token".into(),
            expires_at: Utc::now().timestamp_millis() + 600_000,
            email: account.email.clone(),
        };
        let policy = AgySystemPromptPolicy::default();
        service.registry().turns.insert(
            source_id.clone(),
            ToolTurn {
                token_id: token.id,
                derived_session_id: None,
                account: account.clone(),
                model: RoutedModel {
                    requested: model.into(),
                    resolved: model.into(),
                },
                runtime_contents: None,
                contents: json!(batch.prefix()),
                calls: batch.calls.clone(),
                call_signatures: vec![None],
                strict_signatures: true,
                deadline: long_deadline,
                admission: Some(admission.clone()),
                transport: transport.clone(),
                previous_request_id: previous_attempt.clone(),
                tui_revision: Some(revision.clone()),
                tui_snapshot: Some(snapshot.clone()),
                tui_credential_relay: false,
                tui_text_followup_system: None,
                client_args: false,
            call_arg_schemas: None,
            bash_cd_strip: false,
                system_prompt_policy: policy.clone(),
                receipt_body: None,
                retained: false,
                claimed: false,
                cutover: None,
                search: None,
                configured_mode: AgyToolContinuationMode::Claim,
                mode: AgyToolContinuationMode::Claim,
                native_model: AgyModelId::Number(36),
                session_scope: Some(session.clone()),
                history_closed: None,
                pending_tool_bytes: 0,
                physical_closed: false,
                parked_batch: None,
                base_session_scope: None,
                _history_bytes: None,
                unbudgeted_history: false,
            },
        );

        let Some(Continuation::Generate(_, _, mut claim)) = service
            .continuation(
                &token,
                model,
                &body,
                &[],
                Some(session.as_str()),
                ResponseProtocol::Messages,
                false,
                &http_id,
                long_deadline,
                None,
            )
            .await
            .unwrap()
        else {
            panic!("应持有热续轮发送权");
        };
        claim
            .begin_submission(&attempt_id, long_deadline)
            .await
            .unwrap();
        let (primary_tx, _primary_rx) = mpsc::channel(8);
        let mut output = GeminiOutput {
            primary: Some(primary_tx),
            replay: Some(claim.replay.clone()),
            protocol: ResponseProtocol::Messages,
            first_output_deadline: Some(started + AGY_TUI_FIRST_OUTPUT_TIMEOUT),
            delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
            first_output_ready: false,
            terminal_observed: false,
        };
        let upstream = reqwest::Client::new()
            .get(format!("{endpoint}/stream"))
            .send()
            .await
            .unwrap();
        let scheduling = account_svc.begin_agy_scheduling(Some(session.as_str()), model, true);

        // 场景 A：在首次 202 closing 与最终 200 finalized 之间发起并发同文重试，验证 mark_closing() 阻止订阅失败流并自动分叉恢复。
        let concurrent_retry = matches!(case, EofCase::DeliveredThenClosingThenOrphaned).then(|| {
            let service = service.clone();
            let token = token.clone();
            let body = body.clone();
            let session = session.clone();
            let allow_finalized_tx = allow_finalized_tx.clone();
            tokio::spawn(async move {
                let _ = first_closing_rx.wait_for(|ready| *ready).await;
                let retry_id = Uuid::new_v4().to_string();
                let mut retry_fut = Box::pin(service.continuation(
                    &token,
                    model,
                    &body,
                    &[],
                    Some(session.as_str()),
                    ResponseProtocol::Messages,
                    false,
                    &retry_id,
                    Instant::now() + Duration::from_secs(10),
                    None,
                ));
                // 确认在 202 对账窗口内重试被 mark_closing() 挂起等待结算，绝不直接订阅即将失败的原流。
                assert!(futures_util::poll!(&mut retry_fut).is_pending());
                let _ = allow_finalized_tx.send(true);
                retry_fut.await
            })
        });

        let drive_result = tokio::time::timeout(
            Duration::from_secs(10),
            drive(
                upstream,
                service.clone(),
                &http_id,
                attempt_id.clone(),
                Utc::now(),
                None,
                None,
                true,
                false,
                false,
                None,
                token.id,
                account.clone(),
                RoutedModel {
                    requested: model.into(),
                    resolved: model.into(),
                },
                body.clone(),
                Vec::new(),
                None,
                long_deadline,
                admission,
                transport.clone(),
                account_svc.clone(),
                snapshot.clone(),
                None,
                AgyModelId::Number(36),
                policy.clone(),
                false,
                false,
                scheduling,
                Some(session.clone()),
                ResponseProtocol::Messages,
                Some(session.clone()),
                None,
                None,
                None,
                false,
                false,
                Some((previous_attempt.as_str(), revision.as_str())),
                cutover_signal,
                Some(&mut claim),
                &mut output,
                stops::VisibleStops::new(&body).unwrap(),
            ),
        )
        .await
        .expect("EOF 对账不应超时");
        assert!(matches!(drive_result, Err(AppError::BadGateway(_))));
        output.finish(drive_result);

        let settled = service.receipts.find(&key).await.unwrap().unwrap();
        match case {
            EofCase::DeliveredThenClosingThenOrphaned => {
                assert_eq!(settled.phase, "orphaned");
                let retry_res = concurrent_retry
                    .unwrap()
                    .await
                    .unwrap()
                    .expect("并发重试应自动衔接 orphaned 分叉而非 409");
                let Some(Continuation::History(fork_key, _, _)) = retry_res else {
                    panic!("并发重试应切入历史分叉 Continuation::History");
                };
                assert_eq!(
                    fork_key
                        .history_fork_detail
                        .as_ref()
                        .map(|d| d.trigger.as_str()),
                    Some("orphaned")
                );
            }
            EofCase::PreDeliveryReconcilesDeliveryProof
            | EofCase::CutoverPreDeliveryEofReconcilesOrphaned => {
                assert_eq!(settled.phase, "orphaned");
                let next_id = Uuid::new_v4().to_string();
                let next = service
                    .continuation(
                        &token,
                        model,
                        &body,
                        &[],
                        Some(session.as_str()),
                        ResponseProtocol::Messages,
                        false,
                        &next_id,
                        Instant::now() + Duration::from_secs(5),
                        None,
                    )
                    .await
                    .unwrap();
                assert!(matches!(next, Some(Continuation::History(..))));
            }
            EofCase::PartialVisibleOutputEofStaysFailed
            | EofCase::PartialVisibleOutputErrorThenEofStaysFailed
            | EofCase::Legacy204FailClosed
            | EofCase::SpoofedEnvFailClosed => {
                assert_eq!(settled.phase, "failed");
                let next_id = Uuid::new_v4().to_string();
                let err = service
                    .continuation(
                        &token,
                        model,
                        &body,
                        &[],
                        Some(session.as_str()),
                        ResponseProtocol::Messages,
                        false,
                        &next_id,
                        Instant::now() + Duration::from_secs(5),
                        None,
                    )
                    .await
                    .err()
                    .expect("缺少可信收口证明时同文重试应维持 409 fail-closed");
                assert!(matches!(err, AppError::AgyToolContinuationTerminal { .. }));
            }
        }
    }
}

/// 核对工具续轮在真实 HTTP 发送器返回 `503 + x-v3-transport-error: before-send` 后，
/// 网关经 `agy_rejected_before_send` 退回 `ready`（而非落盘 `failed`），同文重试可立即接续且不触发 409。
/// @return 无。
#[tokio::test]
async fn tool_continuation_restores_receipt_after_before_send_503_and_retries_without_409() {
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use tokio::net::TcpListener;

    use crate::store::{account_store::AccountStore, db};

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    let account_store = AccountStore::new(pool.clone(), "sqlite".into());
    let mut account: Account = serde_json::from_value(json!({
        "id": 0,
        "name": "agy-before-send-retry",
        "email": "before-send@example.invalid",
        "platform": "antigravity",
        "status": "active",
        "device_id": "dev-before-send",
        "canonical_env": {},
        "canonical_prompt_env": {},
        "canonical_process": {},
        "concurrency": 4,
        "priority": 50,
        "created_at": Utc::now(),
        "updated_at": Utc::now(),
    }))
    .unwrap();
    account_store.create(&mut account).await.unwrap();
    let service = Arc::new(GeminiService::new(pool));
    let token = ApiToken {
        id: 31,
        name: "fixture-before-send".into(),
        token: "fixture-before-send".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let model = "gemini-4-neon";
    let session = format!("{}{}", Uuid::new_v4().simple(), Uuid::new_v4().simple());
    let env_id = "c".repeat(32);
    let source_id = Uuid::new_v4().to_string();
    let call = json!({"id": "call_bs_1", "name": "Bash", "args": {"command": "pwd"}});
    let body = json!({"contents": [
        {"role": "user", "parts": [{"text": "看目录"}]},
        {"role": "model", "parts": [{"functionCall": call.clone()}]},
        {"role": "user", "parts": [{"functionResponse": {"id": "call_bs_1", "name": "Bash", "response": {"result": "/work"}}}]}
    ]});
    let batch = ToolBatch::read(&body).unwrap().unwrap();
    let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
    let receipt = Receipt::new(
        &key,
        account.id,
        tool_scope(true, Some(session.as_str())),
        Some(&source_id),
        vec![None],
    );
    assert!(service.receipts.insert(&key, &receipt).await.unwrap());
    service
        .receipts
        .source_closed(&key.exact, &source_id)
        .await
        .unwrap();

    // 使用隔离临时目录预置旧代次活跃监督器（零触碰宿主机 /native），驱动真实 HTTP sender_router 返回 503 + before-send。
    let dir = std::env::temp_dir().join(format!("agy-tc-before-send-{}", Uuid::new_v4()));
    std::fs::create_dir_all(&dir).unwrap();
    let revision = "d".repeat(64);
    let secret = "synthetic-test-secret-0123456789abcdef";
    let config_path = dir.join("sender.json");
    std::fs::write(
        &config_path,
        serde_json::to_vec(&json!({
            "binding": {
                "account_id": account.id,
                "environment_id": env_id,
                "generation": 47,
                "endpoint": "http://127.0.0.1:1",
                "secret": secret,
                "release_id": "synthetic"
            },
            "proxy_url": "",
            "allowed_origin": "https://cloudcode-pa.googleapis.com",
            "agy": {
                "protocol_version": 2,
                "backend": "agy_tui",
                "adapter_revision": revision,
                "source_sha256": crate::service::agy_contract::AGY_161_SHA256,
                "binary_path": "/usr/local/bin/agy-1.6.1",
                "module_root": format!("/run/v3/agy-kernels/{revision}"),
                "work_root": format!("/native/agy/kernels/{revision}"),
                "max_workers": 1,
                "memory_mib": 0
            }
        }))
        .unwrap(),
    )
    .unwrap();
    let sender_cfg = runtime_transport::read_config(config_path.to_str().unwrap()).unwrap();
    let (router, agy_pool) =
        runtime_transport::sender_components_for_test(config_path.to_string_lossy().into_owned());
    let old_dir = dir.join("old-gen");
    std::fs::create_dir_all(&old_dir).unwrap();
    agy_pool
        .seed_isolated_active_controller_for_test(
            &old_dir,
            &sender_cfg,
            false,
            Uuid::new_v4().to_string(),
            token.id,
        )
        .await;
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!("http://{}", listener.local_addr().unwrap());
    let server = tokio::spawn(async move {
        let _ = axum::serve(listener, router).await;
    });

    let deadline = Instant::now() + Duration::from_secs(10);
    let first_http_id = Uuid::new_v4().to_string();
    let Some(Continuation::History(hist_key, hist_body, hist_receipt)) = service
        .continuation(
            &token,
            model,
            &body,
            &[],
            Some(session.as_str()),
            ResponseProtocol::Messages,
            false,
            &first_http_id,
            deadline,
            None,
        )
        .await
        .unwrap()
    else {
        panic!("已收口原轮应进入历史续轮");
    };
    let Continuation::Generate(_, _, mut claim) = service
        .begin_history(
            &hist_key,
            hist_body,
            hist_receipt,
            &token,
            &account,
            model,
            &AgyModelId::Number(36),
            ResponseProtocol::Messages,
            Some(session.as_str()),
            &first_http_id,
            deadline,
            None,
            &body,
            &[],
        )
        .unwrap()
    else {
        panic!("首次历史续轮应获得发送权");
    };
    let attempt_id = Uuid::new_v4().to_string();
    claim.begin_submission(&attempt_id, deadline).await.unwrap();

    // 1. 真实发送并经生产分支 finish_agy_sender_rejection 消费 503 + before-send，验证回执退回 ready 且重试取得发送权。
    let transport = PreparedTransport::agy_tui_test_fixture(
        account.id,
        endpoint,
        env_id,
        47,
        false,
    );
    let snapshot = AgyAccessSnapshot {
        account_id: account.id,
        credential_generation: 1,
        access_token: "synthetic-at".into(),
        expires_at: Utc::now().timestamp_millis() + 600_000,
        email: account.email.clone(),
    };
    let upstream = transport
        .send_agy(
            &attempt_id,
            token.id,
            snapshot.clone(),
            model,
            AgyModelId::Number(36),
            body.clone(),
            AgySystemPromptPolicy::default(),
            deadline,
            false,
            false,
            false,
            false,
            AgyOperation::Generate,
            Some(AgySession::Main(session.as_str())),
            None,
            true,
            true,
            false,
            false,
            true,
            None,
            None,
        )
        .await
        .unwrap();
    assert_eq!(upstream.status(), StatusCode::SERVICE_UNAVAILABLE);
    let err = finish_agy_sender_rejection(&upstream, true, Some(&mut claim), None).await;
    assert!(matches!(err, AppError::ServiceUnavailable(_)));
    assert!(claim.settled, "生产拒绝分支必须在 before-send 时同步撤回并标记 settled");
    drop(claim);

    let restored = service.receipts.find(&key).await.unwrap().unwrap();
    assert_eq!(
        restored.phase, "ready",
        "写前 503 经生产分支处理后必须将回执退回 ready，绝不能写死 failed 引爆后续 409"
    );
    agy_pool.stop_controller_for_test().await;

    // 2. 紧接着同文重试可重新进入 History 并取得发送权；再模拟 uncertain（重复活跃 request_id）验证 fail-closed 落 failed 拦 409。
    let retry_http_id = Uuid::new_v4().to_string();
    let Some(Continuation::History(retry_key, retry_body, retry_receipt)) = service
        .continuation(
            &token,
            model,
            &body,
            &[],
            Some(session.as_str()),
            ResponseProtocol::Messages,
            false,
            &retry_http_id,
            Instant::now() + Duration::from_secs(10),
            None,
        )
        .await
        .expect("写前 503 回退后同文重试绝不能返回 409")
    else {
        panic!("重试应重新进入历史续轮");
    };
    let Continuation::Generate(_, _, mut retry_claim) = service
        .begin_history(
            &retry_key,
            retry_body,
            retry_receipt,
            &token,
            &account,
            model,
            &AgyModelId::Number(36),
            ResponseProtocol::Messages,
            Some(session.as_str()),
            &retry_http_id,
            Instant::now() + Duration::from_secs(10),
            None,
            &body,
            &[],
        )
        .unwrap()
    else {
        panic!("重试应重新取得发送权");
    };
    let dup_attempt = Uuid::new_v4().to_string();
    retry_claim
        .begin_submission(&dup_attempt, Instant::now() + Duration::from_secs(10))
        .await
        .unwrap();

    let dup_dir = dir.join("dup-gen");
    std::fs::create_dir_all(&dup_dir).unwrap();
    agy_pool
        .seed_isolated_active_controller_for_test(
            &dup_dir,
            &sender_cfg,
            true,
            dup_attempt.clone(),
            token.id,
        )
        .await;
    let uncertain_resp = transport
        .send_agy(
            &dup_attempt,
            token.id,
            snapshot,
            model,
            AgyModelId::Number(36),
            body.clone(),
            AgySystemPromptPolicy::default(),
            Instant::now() + Duration::from_secs(10),
            false,
            false,
            false,
            false,
            AgyOperation::Generate,
            Some(AgySession::Main(session.as_str())),
            None,
            true,
            true,
            false,
            false,
            true,
            None,
            None,
        )
        .await
        .unwrap();
    assert_eq!(uncertain_resp.status(), StatusCode::BAD_REQUEST);
    let _ = finish_agy_sender_rejection(&uncertain_resp, true, Some(&mut retry_claim), None).await;
    assert!(
        !retry_claim.settled,
        "uncertain 拒绝绝不能走 before-send 撤回，应交由外层落盘 failed"
    );
    retry_claim.finish_failure("failed").await.unwrap();
    drop(retry_claim);

    let failed = service.receipts.find(&key).await.unwrap().unwrap();
    assert_eq!(failed.phase, "failed");
    let blocked = service
        .continuation(
            &token,
            model,
            &body,
            &[],
            Some(session.as_str()),
            ResponseProtocol::Messages,
            false,
            &Uuid::new_v4().to_string(),
            Instant::now() + Duration::from_secs(10),
            None,
        )
        .await
        .err()
        .expect("uncertain 落 failed 后后续同文重试必须维持 409 fail-closed");
    assert!(matches!(blocked, AppError::AgyToolContinuationTerminal { .. }));

    agy_pool.stop_controller_for_test().await;
    server.abort();
    let _ = std::fs::remove_dir_all(&dir);
}
