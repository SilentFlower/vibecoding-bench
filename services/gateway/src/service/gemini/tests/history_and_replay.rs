//! 历史续接、重放与会话分叉相关单元测试。

use super::*;

/// 验证携过期原快照与新鲜受管刷新代次的热续轮遇到 `invalid_access_snapshot` 或热状态失配时，
/// 会在独立历史分叉前切换为未过期的新代次，避免连续 503 循环或分叉本身因旧快照过期失败。
/// 同时验证暂存后发生停放时优先恢复原检查点，关闭证明缺失时保留待回填状态。@return 无。
#[tokio::test]
async fn tui_expired_hot_relay_rejection_and_conflict_fork_with_fresh_snapshot() {
    use axum::routing::{get, post};
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use std::sync::atomic::{AtomicUsize, Ordering};
    use tokio::net::TcpListener;

    use crate::store::{
        account_store::AccountStore, db, diagnostics_store::DiagnosticsStore, memory::MemoryStore,
        settings_store::SettingsStore,
    };

    fn envelope(id: &str, kind: &str, generation: i64) -> Value {
        json!({
            "type": kind,
            "request_id": id,
            "account_id": 18,
            "backend": "agy_tui",
            "protocol_version": 2,
            "source_sha256": AGY_CANDIDATE_SHA256,
            "adapter_revision": "b".repeat(64),
            "credential_generation": generation,
            "environment_id": "fixture-env",
            "environment_generation": 6,
        })
    }

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    sqlx::query(
        "INSERT INTO accounts(id,name,email,platform,status,token,device_id,concurrency)
         VALUES(18,'fixture','fixture@example.test','antigravity','active','','',4)",
    )
    .execute(&pool)
    .await
    .unwrap();
    let accounts = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
    let account = accounts.get_by_id(18).await.unwrap();
    let account_svc = Arc::new(AccountService::new(
        accounts,
        Arc::new(MemoryStore::new()),
        Arc::new(SettingsStore::new(pool.clone())),
    ));
    let diagnostics_store = Arc::new(DiagnosticsStore::new(pool.clone()));
    let service = Arc::new(GeminiService::new(pool));
    let submissions = Arc::new(AtomicUsize::new(0));
    let cancels = Arc::new(AtomicUsize::new(0));
    let submit = {
        let submissions = submissions.clone();
        move |headers: HeaderMap, Json(input): Json<Value>| {
            let submissions = submissions.clone();
            async move {
                let call = &input["body"]["contents"][1]["parts"][0]["functionCall"];
                let parked = matches!(call["id"].as_str(), Some("call-2" | "call-3"));
                assert_eq!(input["tui_history_fork"] == true, !parked);
                assert!(!headers.contains_key("x-v3-agy-tui-previous-attempt"));
                // 独立历史分叉必须改用未过期的新代次（generation=90），且不再携带 credential_relay。
                assert_eq!(input["credential_snapshot"]["credential_generation"], 90);
                assert_eq!(input["credential_snapshot"]["access_token"], "fresh-token-90");
                assert!(input.get("credential_relay").is_none());
                submissions.fetch_add(1, Ordering::SeqCst);
                let id = input["request"]["request_id"].as_str().unwrap();
                let mut frame = envelope(id, "native_event", 90);
                frame["event"] = json!({"type":"gemini_response","data":{"data_base64":STANDARD.encode(
                    br#"{"candidates":[{"content":{"parts":[{"text":"recovered-ok"}]},"finishReason":"STOP"}]}"#)}});
                let mut done = envelope(id, "native_event", 90);
                done["event"] = json!({"type":"completed"});
                let mut finalized = envelope(id, "job_finalized", 90);
                finalized["status"] = json!("completed");
                format!("{frame}\n{done}\n{finalized}\n")
            }
        }
    };
    let cancel = {
        let cancels = cancels.clone();
        move || {
            let cancels = cancels.clone();
            async move {
                cancels.fetch_add(1, Ordering::SeqCst);
                Json(json!({"accepted": true}))
            }
        }
    };
    let app = axum::Router::new()
        .route(
            "/fixture/:attempt/:code",
            get(async |Path((attempt, code)): Path<(String, String)>| {
                let mut rejected = envelope(&attempt, "rejected", 89);
                rejected["code"] = json!(code);
                rejected["before_send"] = json!(true);
                format!("{rejected}\n")
            }),
        )
        .route(AgyOperation::Generate.path(), post(submit))
        .route("/internal/agy/cancel", post(cancel));
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!("http://{}", listener.local_addr().unwrap());
    let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    let transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
        18,
        endpoint.clone(),
        "fixture-env".into(),
        6,
        false,
    ));
    let client = reqwest::Client::new();
    let token = ApiToken {
        id: 10,
        name: "fixture".into(),
        token: "fixture".into(),
        allowed_accounts: "18".into(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let model = "gemini-4-neon";
    let revision = "b".repeat(64);
    let now = runtime_transport::now_ms() as i64;
    let expired_snapshot = AgyAccessSnapshot {
        account_id: 18,
        credential_generation: 89,
        access_token: "expired-token-89".into(),
        expires_at: now - 5_000,
        email: account.email.clone(),
    };
    let fresh_relay = AgyAccessSnapshot {
        account_id: 18,
        credential_generation: 90,
        access_token: "fresh-token-90".into(),
        expires_at: now + 3_600_000,
        email: account.email.clone(),
    };
    let deadline = Instant::now() + Duration::from_secs(30);
    for (idx, (rejection_code, proof)) in [
        ("invalid_access_snapshot", false),
        ("gemini_pending_results_mismatch", false),
        ("agy_tui_tool_parking", true),
        ("agy_tui_history_unverified", true),
        ("agy_tui_tool_parking", false),
    ]
    .into_iter()
    .enumerate()
    {
        let call_id = format!("call-{idx}");
        let tool_body = json!({
            "contents": [
                {"role": "user", "parts": [{"text": "检查配置"}]},
                {"role": "model", "parts": [{"functionCall": {"id": call_id, "name": "read", "args": {"path": "a.txt"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"id": call_id, "name": "read", "response": {"content": "ok"}}}]}
            ],
            "tools": [{"functionDeclarations": [{"name": "read", "description": "read"}]}],
        });
        let attempt = Uuid::new_v4().to_string();
        let previous = format!("previous-waiting-{idx}");
        let session = format!("fixture-session-{idx}");
        let native = AgyModelId::Number(36);
        let batch = ToolBatch::read(&tool_body).unwrap().unwrap();
        let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
        let parking = matches!(
            rejection_code,
            "agy_tui_tool_parking" | "agy_tui_history_unverified"
        );
        let mut claim = if parking {
            // 先领取发送权，再让原轮的停放证明落盘，模拟控制回执与跟随轮之间的交接。
            let (_, _, mut turn, _) = side_query_tool_turn_fixture().await;
            let source = format!("source-{idx}");
            let active = tool_scope(true, Some(&session));
            let parked = receipt_scope(TUI_PARKED_SCOPE, Some(&session));
            let waiting = Receipt::new(&key, account.id, active.clone(), Some(&source), vec![None]);
            assert!(service.receipts.insert(&key, &waiting).await.unwrap());
            let (tx, rx) = watch::channel(false);
            turn.model = RoutedModel {
                requested: model.into(),
                resolved: model.into(),
            };
            turn.calls = batch.calls.clone();
            turn.contents = json!(batch.prefix());
            turn.session_scope = Some(session.clone());
            turn.transport = transport.clone();
            turn.previous_request_id = previous.clone();
            turn.tui_revision = Some(revision.clone());
            turn.tui_snapshot = Some(expired_snapshot.clone());
            turn.history_closed = Some(rx);
            turn.receipt_body = Some(tool_body.clone());
            service.registry().turns.insert(source.clone(), turn);
            let Some(Continuation::Generate(_, _, mut claim)) = service
                .continuation(
                    &token,
                    model,
                    &tool_body,
                    &[],
                    Some(&session),
                    ResponseProtocol::Messages,
                    false,
                    &call_id,
                    deadline,
                    None,
                )
                .await
                .unwrap()
            else {
                panic!("应持有原轮的热接续权");
            };
            claim.begin_submission(&attempt, deadline).await.unwrap();
            if proof {
                service
                    .registry()
                    .turns
                    .get_mut(&source)
                    .unwrap()
                    .parked_batch = Some(key.exact.clone());
                assert!(
                    service
                        .receipts
                        .source_parked(&key.exact, &source, &active, &parked)
                        .await
                        .unwrap()
                );
                tx.send_replace(true);
            }
            claim
        } else {
            let Continuation::Generate(_, _, mut claim) = service
                .begin_history(
                    &key,
                    batch.body_key(token.id, model, &tool_body).unwrap(),
                    None,
                    &token,
                    &account,
                    model,
                    &native,
                    ResponseProtocol::Messages,
                    Some(session.as_str()),
                    &call_id,
                    deadline,
                    None,
                    &tool_body,
                    &[],
                )
                .unwrap()
            else {
                panic!("本轮应持有首个发送权");
            };
            claim.begin_submission(&attempt, deadline).await.unwrap();
            claim
        };
        let upstream = client
            .get(format!("{endpoint}/fixture/{attempt}/{rejection_code}"))
            .send()
            .await
            .unwrap()
            .error_for_status()
            .unwrap();
        let (tx, mut rx) = mpsc::channel(4);
        let mut output = GeminiOutput {
            primary: Some(tx),
            replay: Some(claim.replay.clone()),
            protocol: ResponseProtocol::Messages,
            first_output_deadline: None,
            delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
            first_output_ready: false,
            terminal_observed: false,
        };
        let admission = acquire_admission(&account_svc, &account, deadline)
            .await
            .unwrap();
        let scheduling = account_svc.begin_agy_scheduling(None, model, false);
        let trace = TraceContext::for_protocol(
            diagnostics_store.clone(),
            "antigravity",
            "anthropic_messages",
        );
        let trace_id = CURRENT_TRACE
            .scope(trace.clone(), async {
                diagnostics::current_request_id().unwrap()
            })
            .await;
        let observation = AgyAttemptTrace::begin(
            Some(&trace),
            &account,
            model,
            &native,
            transport.execution_location(),
            expired_snapshot.credential_generation,
            &AgySystemPromptPolicy::default(),
            &attempt,
            &tool_body,
            false,
        );
        let result = drive(
            upstream,
            service.clone(),
            &trace_id,
            attempt,
            Utc::now(),
            Some(trace),
            observation,
            false,
            false,
            false,
            None,
            token.id,
            account.clone(),
            RoutedModel {
                requested: model.into(),
                resolved: model.into(),
            },
            tool_body.clone(),
            Vec::new(),
            None,
            deadline,
            admission,
            transport.clone(),
            account_svc.clone(),
            expired_snapshot.clone(),
            Some(fresh_relay.clone()),
            native,
            AgySystemPromptPolicy::default(),
            false,
            false,
            scheduling,
            None,
            ResponseProtocol::Messages,
            Some(session),
            None,
            None,
            None,
            false,
            false,
            Some((previous.as_str(), revision.as_str())),
            None,
            Some(&mut claim),
            &mut output,
            stops::VisibleStops::new(&tool_body).unwrap(),
        )
        .await;
        if parking && !proof {
            assert!(matches!(result, Err(AppError::ServiceUnavailable(_))));
            let saved = service.receipts.find(&key).await.unwrap().unwrap();
            assert_eq!(saved.phase, "waiting");
            assert!(!saved.source_closed);
            assert!(!claim.used_history);
            continue;
        }
        result.unwrap();
        if parking {
            let saved = service.receipts.find(&key).await.unwrap().unwrap();
            assert_eq!(saved.phase, "success");
            assert_eq!(saved.attempt, call_id);
            assert!(saved.scope.starts_with(TUI_PARKED_SCOPE));
            assert!(claim.used_history);
        }
        let mut received = Vec::new();
        while let Some(item) = rx.recv().await {
            received.push(item.unwrap());
        }
        assert!(
            received
                .iter()
                .any(|frame| frame.to_string().contains("recovered-ok")),
            "case {rejection_code}: 恢复应交付新代次生成结果"
        );
    }
    assert_eq!(submissions.load(Ordering::SeqCst), 4);
    server.abort();
}

/// 核对热续轮中途切停放后二次派发遇瞬时失败，以及未登记零输出提前物理收口时，均结算为 orphaned 而非永久 failed 409。@return 无。
#[tokio::test]
async fn tui_parked_retry_failure_and_unregistered_hot_exit_settle_orphaned() {
    use axum::{Router, extract::Path, routing::{get, post}};
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use tokio::net::TcpListener;

    use crate::store::{
        account_store::AccountStore, db, diagnostics_store::DiagnosticsStore, memory::MemoryStore,
        settings_store::SettingsStore,
    };

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    let account_store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
    let settings_store = Arc::new(SettingsStore::new(pool.clone()));
    let diagnostics_store = Arc::new(DiagnosticsStore::new(pool.clone()));
    let account_svc = Arc::new(AccountService::new(
        account_store.clone(),
        Arc::new(MemoryStore::new()),
        settings_store,
    ));
    let mut account: Account = serde_json::from_value(json!({
        "id": 0, "name": "agy-orphan-guard", "email": "agy-orphan-guard@example.test",
        "platform": "antigravity", "status": "active", "device_id": "synthetic-device",
        "canonical_env": {}, "canonical_prompt_env": {}, "canonical_process": {},
        "concurrency": 2, "priority": 50, "created_at": Utc::now(), "updated_at": Utc::now(),
    }))
    .unwrap();
    account_store.create(&mut account).await.unwrap();

    let revision = "d".repeat(64);
    let rev_get = revision.clone();
    let rev_post = revision.clone();
    let acct_id = account.id;
    let app = Router::new()
        .route(
            "/fixture/:attempt/:mode",
            get(move |Path((attempt, mode)): Path<(String, String)>| {
                let revision = rev_get.clone();
                async move {
                    if mode == "parking" {
                        // 热续轮收到写前 agy_tui_tool_parking，驱动 drive() 中途切停放后二次派发
                        format!(
                            "{}\n",
                            json!({
                                "protocol": "agy-account-supervisor", "schema_version": 1,
                                "type": "rejected", "request_id": attempt, "account_id": acct_id,
                                "environment_id": "synthetic-env", "environment_generation": 27,
                                "backend": "agy_tui", "protocol_version": 2,
                                "source_sha256": AGY_CANDIDATE_SHA256, "adapter_revision": revision,
                                "before_send": true, "credential_generation": 89,
                                "code": "agy_tui_tool_parking",
                            })
                        )
                    } else {
                        // 兼容旧监督器遗弃跟随轮：从未登记/交付即发裸 job_finalized(completed)
                        format!(
                            "{}\n",
                            json!({
                                "protocol": "agy-account-supervisor", "schema_version": 1,
                                "type": "job_finalized", "status": "completed",
                                "request_id": attempt, "account_id": acct_id,
                                "environment_id": "synthetic-env", "environment_generation": 27,
                                "backend": "agy_tui", "protocol_version": 2,
                                "source_sha256": AGY_CANDIDATE_SHA256, "adapter_revision": revision,
                                "credential_generation": 89,
                            })
                        )
                    }
                }
            }),
        )
        .route(
            AgyOperation::Generate.path(),
            post(move |Json(payload): Json<Value>| {
                let revision = rev_post.clone();
                async move {
                    // 停放二次派发遇上游 503 并物理收口
                    let attempt_id = payload["request"]["request_id"].as_str().unwrap().to_owned();
                    let cred_gen = payload["credential_snapshot"]["credential_generation"].as_i64().unwrap();
                    let err_ev = json!({
                        "protocol": "agy-account-supervisor", "schema_version": 1,
                        "type": "native_event", "request_id": attempt_id, "account_id": acct_id,
                        "environment_id": "synthetic-env", "environment_generation": 27,
                        "backend": "agy_tui", "protocol_version": 2,
                        "source_sha256": AGY_CANDIDATE_SHA256, "adapter_revision": revision,
                        "credential_generation": cred_gen,
                        "event": {
                            "type": "error", "code": "agy_tui_native_error",
                            "upstream_error": {"code": 503, "status": "UNAVAILABLE"}
                        }
                    });
                    let fin_ev = json!({
                        "protocol": "agy-account-supervisor", "schema_version": 1,
                        "type": "job_finalized", "status": "error",
                        "request_id": attempt_id, "account_id": acct_id,
                        "environment_id": "synthetic-env", "environment_generation": 27,
                        "backend": "agy_tui", "protocol_version": 2,
                        "source_sha256": AGY_CANDIDATE_SHA256, "adapter_revision": revision,
                        "credential_generation": cred_gen,
                    });
                    format!("{err_ev}\n{fin_ev}\n")
                }
            }),
        );
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!("http://{}", listener.local_addr().unwrap());
    let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });

    let service = Arc::new(GeminiService::new(pool));
    let transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
        account.id,
        endpoint.clone(),
        "synthetic-env".into(),
        27,
        false,
    ));
    let client = reqwest::Client::new();
    let token = ApiToken {
        id: 12,
        name: "orphan-fixture".into(),
        token: "orphan-fixture".into(),
        allowed_accounts: account.id.to_string(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let model = "gemini-4-neon";
    let now = runtime_transport::now_ms() as i64;
    let snapshot = AgyAccessSnapshot {
        account_id: account.id,
        credential_generation: 89,
        access_token: "fresh-token-89".into(),
        expires_at: now + 3_600_000,
        email: account.email.clone(),
    };
    let deadline = Instant::now() + Duration::from_secs(30);

    for (idx, mode) in ["parking", "abandoned"].into_iter().enumerate() {
        let call_id = format!("orphan-call-{idx}");
        let tool_body = json!({
            "contents": [
                {"role": "user", "parts": [{"text": "检查停放回执"}]},
                {"role": "model", "parts": [{"functionCall": {"id": call_id, "name": "read", "args": {"path": "a.txt"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"id": call_id, "name": "read", "response": {"content": "ok"}}}]}
            ],
            "tools": [{"functionDeclarations": [{"name": "read", "description": "read"}]}],
        });
        let attempt = Uuid::new_v4().to_string();
        let previous = format!("prev-orphan-{idx}");
        let session = format!("orphan-session-{idx}");
        let source = format!("source-orphan-{idx}");
        let native = AgyModelId::Number(36);
        let batch = ToolBatch::read(&tool_body).unwrap().unwrap();
        let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
        let active = tool_scope(true, Some(&session));
        let parked_scope = receipt_scope(TUI_PARKED_SCOPE, Some(&session));
        let waiting = Receipt::new(&key, account.id, active.clone(), Some(&source), vec![None]);
        assert!(service.receipts.insert(&key, &waiting).await.unwrap());
        let (_, _, mut turn, _) = side_query_tool_turn_fixture().await;
        let (tx_closed, rx_closed) = watch::channel(false);
        turn.token_id = token.id;
        turn.account = account.clone();
        turn.model = RoutedModel { requested: model.into(), resolved: model.into() };
        turn.calls = batch.calls.clone();
        turn.contents = json!(batch.prefix());
        turn.session_scope = Some(session.clone());
        turn.transport = transport.clone();
        turn.previous_request_id = previous.clone();
        turn.tui_revision = Some(revision.clone());
        turn.tui_snapshot = Some(snapshot.clone());
        turn.history_closed = Some(rx_closed);
        turn.receipt_body = Some(tool_body.clone());
        service.registry().turns.insert(source.clone(), turn);

        let Some(Continuation::Generate(_, _, mut claim)) = service
            .continuation(
                &token, model, &tool_body, &[], Some(&session), ResponseProtocol::Messages,
                false, &call_id, deadline, None,
            )
            .await
            .unwrap()
        else {
            panic!("应持有热续轮发送权");
        };
        claim.begin_submission(&attempt, deadline).await.unwrap();
        if mode == "parking" {
            service.registry().turns.get_mut(&source).unwrap().parked_batch = Some(key.exact.clone());
            assert!(service.receipts.source_parked(&key.exact, &source, &active, &parked_scope).await.unwrap());
            tx_closed.send_replace(true);
        }
        let upstream = client
            .get(format!("{endpoint}/fixture/{attempt}/{mode}"))
            .send()
            .await
            .unwrap()
            .error_for_status()
            .unwrap();
        let (tx, _rx) = mpsc::channel(4);
        let mut output = GeminiOutput {
            primary: Some(tx),
            replay: Some(claim.replay.clone()),
            protocol: ResponseProtocol::Messages,
            first_output_deadline: None,
            delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
            first_output_ready: false,
            terminal_observed: false,
        };
        let admission = acquire_admission(&account_svc, &account, deadline).await.unwrap();
        let scheduling = account_svc.begin_agy_scheduling(None, model, false);
        let trace = TraceContext::for_protocol(diagnostics_store.clone(), "antigravity", "anthropic_messages");
        let trace_id = CURRENT_TRACE
            .scope(trace.clone(), async { diagnostics::current_request_id().unwrap() })
            .await;
        let observation = AgyAttemptTrace::begin(
            Some(&trace), &account, model, &native, transport.execution_location(),
            snapshot.credential_generation, &AgySystemPromptPolicy::default(), &attempt, &tool_body, false,
        );
        let res = drive(
            upstream, service.clone(), &trace_id, attempt, Utc::now(), Some(trace), observation,
            false, false, false, None, token.id, account.clone(),
            RoutedModel { requested: model.into(), resolved: model.into() },
            tool_body.clone(), Vec::new(), None, deadline, admission, transport.clone(),
            account_svc.clone(), snapshot.clone(), None, native, AgySystemPromptPolicy::default(),
            false, false, scheduling, None, ResponseProtocol::Messages, Some(session), None, None, None,
            false, false, Some((previous.as_str(), revision.as_str())), None, Some(&mut claim),
            &mut output, stops::VisibleStops::new(&tool_body).unwrap(),
        )
        .await;
        assert!(res.is_err(), "mode={mode} 应返回可重试错误");
        let saved = service.receipts.find(&key).await.unwrap().unwrap();
        assert_eq!(saved.phase, "orphaned", "mode={mode} 必须结算为 orphaned 而非永久 failed 409");
        assert!(saved.source_closed);
    }
    server.abort();
}

#[test]
fn old_incomplete_batch_requires_real_followup_and_cannot_match_a_live_call() {
    let mut body = json!({"contents":[
        {"role":"model","parts":[{"functionCall":{"name":"read","id":"a"}},
                                 {"functionCall":{"name":"read","id":"b"}}]},
        {"role":"user","parts":[{"functionResponse":{"name":"read","id":"unrelated","response":{}}}]}
    ]});
    assert!(ToolBatch::read(&body).is_err());
    body["contents"][1]["parts"].as_array_mut().unwrap().push(json!({"text":CUT_OFF_REWRITE}));
    assert!(ToolBatch::read(&body).is_err());
    body["contents"][1]["parts"][1] = json!({"text":"旧思考","thought":true});
    assert!(ToolBatch::read(&body).is_err());
    body["contents"][1]["parts"][1] = json!({"text":"继续原来的问题"});
    let batch = ToolBatch::read(&body).unwrap().unwrap();
    assert!(batch.pair(&batch.calls).is_none());
    assert!(!batch.has_plain_text_suffix());
    body["contents"].as_array_mut().unwrap().remove(0);
    assert!(ToolBatch::read(&body).unwrap().is_none());
    body["contents"][0]["parts"].as_array_mut().unwrap().pop();
    assert!(ToolBatch::read(&body).is_err());
}

#[test]
fn cutoff_prompt_is_an_alias_only_after_a_complete_tool_batch() {
    let original = json!({"contents":[
        {"role":"user","parts":[{"text":"合成工具任务"}]},
        {"role":"model","parts":[{"functionCall":{"id":"alpha","name":"Read","args":{"n":1}}}]},
        {"role":"user","parts":[{"functionResponse":{"id":"alpha","name":"Read","response":{"value":1}}}]}
    ]});
    let key = |body: &Value| {
        ToolBatch::read(body)
            .unwrap()
            .unwrap()
            .body_key(7, "fixture", body)
            .unwrap()
    };
    let mut combined = original.clone();
    combined["contents"][2]["parts"]
        .as_array_mut()
        .unwrap()
        .push(json!({"text":CUT_OFF_REWRITE}));
    assert_eq!(key(&combined), key(&original));
    assert!(!ToolBatch::read(&combined).unwrap().unwrap().has_plain_text_suffix());
    let mut separate = original.clone();
    separate["contents"]
        .as_array_mut()
        .unwrap()
        .push(json!({"role":"user","parts":[{"text":CUT_OFF_REWRITE}]}));
    assert_eq!(key(&separate), key(&original));
    let mut changed = combined.clone();
    changed["contents"][2]["parts"][0]["functionResponse"]["response"]["value"] = json!(2);
    assert_ne!(key(&changed), key(&original));
    separate["contents"][3]["parts"][0]["text"] = json!("继续按工具结果写作");
    assert_ne!(key(&separate), key(&original));
    assert!(ToolBatch::read(&separate).unwrap().unwrap().has_plain_text_suffix());
    separate["contents"][3]["parts"][0] = json!({"inlineData":{"mimeType":"image/png","data":"AAAA"}});
    assert!(!ToolBatch::read(&separate).unwrap().unwrap().has_plain_text_suffix());
    combined["contents"][2]["parts"]
        .as_array_mut()
        .unwrap()
        .swap(0, 1);
    assert!(ToolBatch::read(&combined).is_err());
}

#[test]
fn physical_job_close_must_match_the_submitted_environment_and_attempt() {
    let location = ExecutionLocation {
        node_key: "fixture-node".into(),
        environment_id: "fixture-environment".into(),
        generation: 7,
        assignment_revision: None,
    };
    let mut event = json!({"type":"job_finalized","request_id":"fixture-attempt","account_id":18,
        "environment_id":"fixture-environment","environment_generation":7,"status":"error"});
    assert!(job_close_matches(
        &event,
        "fixture-attempt",
        18,
        Some(&location)
    ));
    assert!(!job_close_matches(
        &event,
        "other-attempt",
        18,
        Some(&location)
    ));
    assert!(!job_close_matches(
        &event,
        "fixture-attempt",
        19,
        Some(&location)
    ));
    event["environment_generation"] = json!(8);
    assert!(!job_close_matches(
        &event,
        "fixture-attempt",
        18,
        Some(&location)
    ));
    event["environment_generation"] = json!(7);
    event["type"] = json!("cancelled");
    assert!(!job_close_matches(
        &event,
        "fixture-attempt",
        18,
        Some(&location)
    ));
    event["type"] = json!("rejected");
    event["code"] = json!("stale_credential_generation");
    assert!(rejected_before_registration(&event, Some(&location)));
    event["environment_generation"] = json!(8);
    assert!(!rejected_before_registration(&event, Some(&location)));
    event["environment_generation"] = json!(7);
    event["code"] = json!("request_already_registered");
    assert!(!rejected_before_registration(&event, Some(&location)));
    event["code"] = json!("tool_continuation_identity");
    assert!(!rejected_before_registration(&event, Some(&location)));
    event["backend"] = json!("agy_tui");
    event["protocol_version"] = json!(2);
    event["source_sha256"] = json!(AGY_CANDIDATE_SHA256);
    event["adapter_revision"] = json!("a".repeat(64));
    assert!(rejected_before_registration(&event, Some(&location)));
}

/// 验证首笔历史选号、撤销恢复准备和快照容量的真实回执。@return 无。
#[tokio::test]
async fn history_preparation_does_not_bind_the_database_or_lose_the_original_replay() {
    use chrono::Utc;
    use sqlx::any::{AnyPoolOptions, install_default_drivers};

    use crate::store::{account_store::AccountStore, db};

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    for id in [18_i64, 19] {
        sqlx::query("INSERT INTO accounts(id,name,email,platform,token,device_id) VALUES($1,'fixture',$2,'antigravity','','')")
            .bind(id).bind(format!("fixture-{id}@example.test")).execute(&pool).await.unwrap();
    }
    let store = AccountStore::new(pool.clone(), "sqlite".into());
    let a = store.get_by_id(18).await.unwrap();
    let b = store.get_by_id(19).await.unwrap();
    let service = Arc::new(GeminiService::new(pool));
    let token = ApiToken {
        id: 10,
        name: "fixture".into(),
        token: "fixture".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let model = "gemini-synthetic";
    let body = json!({"contents":[
        {"role":"user","parts":[{"text":"合成用户请求"}]},
        {"role":"model","parts":[{"functionCall":{"id":"call_1","name":"Read","args":{}}}]},
        {"role":"user","parts":[{"functionResponse":{"id":"call_1","name":"Read","response":{}}}]}
    ]});
    let batch = ToolBatch::read(&body).unwrap().unwrap();
    let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
    let body_key = batch.body_key(token.id, model, &body).unwrap();
    let deadline = Instant::now() + Duration::from_secs(10);
    let prepare = |account: &Account, receipt: Option<Receipt>, request_id: &str| {
        service
            .begin_history(
                &key,
                body_key.clone(),
                receipt,
                &token,
                account,
                model,
                &AgyModelId::Number(36),
                ResponseProtocol::Messages,
                Some("fixture"),
                request_id,
                deadline,
                None,
                &body,
                &[],
            )
            .unwrap()
    };
    let Continuation::Generate(_, _, mut first) = prepare(&a, None, "first") else {
        panic!("首笔准备")
    };
    let Continuation::Replay(attached) = prepare(&b, None, "parallel") else {
        panic!("并发复用")
    };
    assert_eq!(attached.account_id, a.id);
    assert!(service.receipts.find(&key).await.unwrap().is_none());
    assert!(matches!(
        first.begin_submission("expired", Instant::now()).await,
        Err(AppError::AdmissionLimited { .. })
    ));
    drop(first);
    assert!(service.receipts.find(&key).await.unwrap().is_none());

    let Continuation::Generate(_, _, mut selected) = prepare(&b, None, "selected") else {
        panic!("重新选号")
    };
    selected
        .begin_submission("native-selected", deadline)
        .await
        .unwrap();
    let original = selected.replay.clone();
    let normalized = Arc::new(json!([{"role":"user","parts":[{"text":"合成规范化历史"}]}]));
    service.keep_recovery_history(&original, normalized.clone());
    selected.finish_failure("retry").await.unwrap();
    drop(selected);
    let retry = service.receipts.find(&key).await.unwrap().unwrap();
    assert_eq!(retry.phase, "retry");
    let Continuation::Generate(_, _, replacement) = prepare(&b, Some(retry), "replacement") else {
        panic!("准备恢复")
    };
    assert!(Arc::ptr_eq(
        replacement.runtime_contents.as_ref().unwrap(),
        &normalized
    ));
    drop(replacement);
    assert_eq!(
        service.receipts.find(&key).await.unwrap().unwrap().phase,
        "retry"
    );
    assert!(Arc::ptr_eq(
        service.registry().replays.get(&key.exact).unwrap(),
        &original
    ));
    let free = service.recovery_budget.available_permits() as u32;
    let _hold = service
        .recovery_budget
        .clone()
        .try_acquire_many_owned(free)
        .unwrap();
    let _tool_history = service.reserve_history(&body["contents"], None, 0).unwrap();
    assert!(original.runtime_contents().is_some());
}

/// 核对已收口的纯回填仍沿原 V2 作用域派发，同文文字续问可重读成功回复。@return 无。
#[tokio::test]
async fn tui_closed_tool_and_successful_text_retries_share_the_original_submission() {
    use axum::body::to_bytes;
    use sqlx::any::{AnyPoolOptions, install_default_drivers};

    use crate::store::{account_store::AccountStore, db};

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    sqlx::query("INSERT INTO accounts(id,name,email,platform,token,device_id) VALUES(18,'fixture','fixture@example.test','antigravity','','')")
        .execute(&pool).await.unwrap();
    let account = AccountStore::new(pool.clone(), "sqlite".into())
        .get_by_id(18)
        .await
        .unwrap();
    let service = Arc::new(GeminiService::new(pool));
    let token = ApiToken {
        id: 10,
        name: "fixture".into(),
        token: "fixture".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let model = "gemini-synthetic";
    let session = "fixture";
    let protocol = ResponseProtocol::Messages;
    let deadline = Instant::now() + Duration::from_secs(10);
    let calls: Vec<_> = (0..5)
        .map(|index| json!({"functionCall":{"id":format!("call_{index}"),"name":"Read","args":{}}}))
        .collect();
    let results: Vec<_> = (0..5)
        .map(|index| json!({"functionResponse":{"id":format!("call_{index}"),"name":"Read","response":{"result":index}}}))
        .collect();
    let body = json!({"contents":[
        {"role":"user","parts":[{"text":"合成请求"}]},
        {"role":"model","parts":calls},
        {"role":"user","parts":results},
    ]});
    let batch = ToolBatch::read(&body).unwrap().unwrap();
    let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
    let scope = tool_scope(true, Some(session));
    let pending = Receipt::new(
        &key,
        account.id,
        scope.clone(),
        Some("source"),
        vec![None; 5],
    );
    assert!(service.receipts.insert(&key, &pending).await.unwrap());
    let read = async |session: &str, request: &str| {
        service
            .continuation(
                &token,
                model,
                &body,
                &[],
                Some(session),
                protocol,
                false,
                request,
                deadline,
                None,
            )
            .await
    };
    assert!(matches!(
        read(session, "waiting").await,
        Ok(Some(Continuation::History(found, _, Some(receipt))))
            if found.exact == key.exact && receipt.phase == "waiting"
    ));
    service
        .receipts
        .source_closed(&key.exact, "source")
        .await
        .unwrap();
    assert!(matches!(
        read("foreign", "wrong-session").await,
        Err(AppError::AgyInput {
            reason: "AGY_TOOL_RESULT_MISMATCH",
            ..
        })
    ));
    let Some(Continuation::History(history_key, body_key, receipt)) =
        read(session, "continuation").await.unwrap()
    else {
        panic!("已收口的纯回填取得历史续轮路径");
    };
    let prepare = |key: &BatchKey, identity: &str, receipt, request, body: &Value| {
        service
            .begin_history(
                key,
                identity.into(),
                receipt,
                &token,
                &account,
                model,
                &AgyModelId::Number(36),
                protocol,
                Some(session),
                request,
                deadline,
                None,
                body,
                &[],
            )
            .unwrap()
    };
    let Continuation::Generate(_, _, mut claim) =
        prepare(&history_key, &body_key, receipt, "continuation", &body)
    else {
        panic!("同一回执应取得发送权");
    };
    assert_eq!(claim.receipt.scope, scope);
    claim
        .begin_submission("tool-model", deadline)
        .await
        .unwrap();
    for index in 1..9 {
        let request = format!("duplicate-{index}");
        let Some(Continuation::Replay(replay)) = read(session, &request).await.unwrap() else {
            panic!("同文回填应读取原提交");
        };
        assert!(Arc::ptr_eq(&replay, &claim.replay));
    }
    assert_eq!(
        service.receipts.find(&key).await.unwrap().unwrap().attempt,
        "continuation"
    );
    claim.replay.finish(Ok(()));
    claim.finish_success().await;

    let text_body = json!({"contents":[
        {"role":"user","parts":[{"text":"合成旧问题"}]},
        {"role":"model","parts":[{"text":"合成旧回答"}]},
        {"role":"user","parts":[{"text":"合成新问题"}]},
    ]});
    let identity = ReplayKey::new(token.id, model, &text_body)
        .unwrap()
        .digest();
    let text_key = BatchKey::text_history(token.id, model, session, &identity);
    let Continuation::Generate(_, _, mut text) =
        prepare(&text_key, &identity, None, "text", &text_body)
    else {
        panic!("新文字续问取得发送权");
    };
    text.begin_submission("text-model", deadline).await.unwrap();
    text.replay.push(&json!({"candidates":[{"content":{"role":"model","parts":[{"text":"合成新回答"}]},"finishReason":"STOP"}]}));
    text.replay.finish(Ok(()));
    text.finish_success().await;

    let Continuation::Replay(replay) = service
        .text_history_replay(&text_key, &identity, &token, session, deadline)
        .await
        .unwrap()
    else {
        panic!("成功响应在缓存期内重读");
    };
    assert!(Arc::ptr_eq(&text.replay, &replay));
    let response = replay_response(replay, false, protocol, model, false)
        .await
        .unwrap();
    let bytes = to_bytes(response.into_body(), 8192).await.unwrap();
    let reply: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(reply["content"][0]["text"], "合成新回答");
    text.replay.expire_frames();
    // 响应回收后同一完整历史重发不再返回会话冲突，沿同一前缀认领下一次执行。
    let Continuation::History(second_key, _, second_receipt) = service
        .text_history_replay(&text_key, &identity, &token, session, deadline)
        .await
        .unwrap()
    else {
        panic!("回收后的同文续问认领后继执行");
    };
    assert_ne!(second_key.exact, text_key.exact);
    assert_eq!(second_receipt.as_ref().unwrap().source, "text");
    let Continuation::Generate(_, _, mut second) = prepare(
        &second_key,
        &identity,
        second_receipt.clone(),
        "text-second",
        &text_body,
    ) else {
        panic!("后继执行取得发送权");
    };
    assert!(matches!(
        prepare(&second_key, &identity, second_receipt, "text-parallel", &text_body),
        Continuation::Replay(reader) if Arc::ptr_eq(&reader, &second.replay)
    ));
    second
        .begin_submission("text-model-second", deadline)
        .await
        .unwrap();
    assert!(matches!(
        service.text_history_replay(&text_key, &identity, &token, session, deadline).await.unwrap(),
        Continuation::Replay(reader) if Arc::ptr_eq(&reader, &second.replay)
    ));
    second
        .replay
        .finish(Err(AppError::AgyToolReplayUnavailable));
    second.finish_failure("failed").await.unwrap();
    // 后继执行失败后仍可继续认领，不设次数上限。
    let Continuation::History(third_key, _, third_receipt) = service
        .text_history_replay(&text_key, &identity, &token, session, deadline)
        .await
        .unwrap()
    else {
        panic!("失败后的同文续问继续认领");
    };
    assert!(third_key.exact != second_key.exact && third_key.exact != text_key.exact);
    assert_eq!(third_receipt.unwrap().source, "text-second");
}

/// 核对首输出超时后的同文重试等待旧回执结算，再在本次请求中领取新执行。@return 无。
#[tokio::test]
async fn first_output_timeout_retries_wait_for_receipt_settlement() {
    use sqlx::any::{AnyPoolOptions, install_default_drivers};

    use crate::store::{account_store::AccountStore, db};

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    sqlx::query("INSERT INTO accounts(id,name,email,platform,token,device_id) VALUES(18,'fixture','fixture@example.test','antigravity','','')")
        .execute(&pool).await.unwrap();
    let account = AccountStore::new(pool.clone(), "sqlite".into())
        .get_by_id(18)
        .await
        .unwrap();
    let service = Arc::new(GeminiService::new(pool));
    let token = ApiToken {
        id: 10,
        name: "fixture".into(),
        token: "fixture".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let model = "gemini-synthetic";
    let protocol = ResponseProtocol::Messages;
    let deadline = Instant::now() + Duration::from_secs(1800);
    for (session, phase) in [
        ("text", Some("failed")),
        ("tool", Some("retry")),
        ("fork", Some("orphaned")),
        ("unsent-fork", None),
    ] {
        let text = session == "text";
        let body = if text {
            json!({"contents":[
                {"role":"user","parts":[{"text":"旧问题"}]},
                {"role":"model","parts":[{"text":"旧回答"}]},
                {"role":"user","parts":[{"text":"新问题"}]}
            ]})
        } else {
            json!({"contents":[
                {"role":"user","parts":[{"text":"合成工具请求"}]},
                {"role":"model","parts":[{"functionCall":{"id":session,"name":"Read","args":{}}}]},
                {"role":"user","parts":[{"functionResponse":{"id":session,"name":"Read","response":{}}}]}
            ]})
        };
        let identity = ReplayKey::new(token.id, model, &body).unwrap().digest();
        let text_key = BatchKey::text_history(token.id, model, session, &identity);
        if !text {
            let batch = ToolBatch::read(&body).unwrap().unwrap();
            let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
            let mut origin = Receipt::new(
                &key,
                account.id,
                tool_scope(true, Some(session)),
                Some("source"),
                vec![None],
            );
            origin.source_closed = true;
            if session == "tool" {
                origin.phase = "ready".into();
            } else {
                origin.phase = "orphaned".into();
                origin.attempt = "origin".into();
                origin.body = batch.body_key(token.id, model, &body).unwrap();
            }
            assert!(service.receipts.insert(&key, &origin).await.unwrap());
        }
        let read = async |request: &str, until| {
            if text {
                service
                    .text_history_replay(&text_key, &identity, &token, session, until)
                    .await
            } else {
                service
                    .continuation(
                        &token,
                        model,
                        &body,
                        &[],
                        Some(session),
                        protocol,
                        false,
                        request,
                        until,
                        None,
                    )
                    .await
                    .map(|next| next.expect("存在待续工具轮"))
            }
        };
        let prepare = |next, request| {
            let Continuation::History(key, body_key, receipt) = next else {
                panic!("{session} 应领取新的执行");
            };
            let Continuation::Generate(_, _, claim) = service
                .begin_history(
                    &key,
                    body_key,
                    receipt,
                    &token,
                    &account,
                    model,
                    &AgyModelId::Number(36),
                    protocol,
                    Some(session),
                    request,
                    deadline,
                    None,
                    &body,
                    &[],
                )
                .unwrap()
            else {
                panic!("{session} 应取得实际发送权");
            };
            (key, claim)
        };
        let (key, mut first) = prepare(read("first", deadline).await.unwrap(), "first");
        first
            .begin_submission("native-first", deadline)
            .await
            .unwrap();
        let (tx, rx) = mpsc::channel(2);
        let mut output = GeminiOutput {
            primary: Some(tx),
            replay: Some(first.replay.clone()),
            protocol,
            first_output_deadline: None,
            delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
            first_output_ready: false,
            terminal_observed: false,
        };
        let first_deadline = Instant::now();
        output.set_first_output_deadline(Some(first_deadline));
        let error = gemini_response(
            ReceiverStream::new(rx),
            deadline,
            Some(first_deadline),
            true,
            protocol,
            model,
        )
        .await
        .expect_err("原请求先收到首输出超时");
        assert!(
            matches!(&error, AppError::ServiceUnavailable(message) if message == "AGY首帧等待超时")
        );
        // 此时后台仍未标记收口，重试也应按已到期的首输出截止等待终态。
        assert!(
            matches!(
                read("bounded", Instant::now()).await,
                Err(AppError::AgyToolReplayUnavailable)
            ),
            "{session}"
        );
        assert_eq!(
            service.receipts.find(&key).await.unwrap().unwrap().attempt,
            "first"
        );
        let mut retry = Box::pin(read("retry", deadline));
        assert!(
            timeout_at(Instant::now() + Duration::from_millis(25), retry.as_mut())
                .await
                .is_err(),
            "{session}"
        );
        if let Some(phase) = phase {
            first.finish_failure(phase).await.unwrap();
        } else {
            first.restore_unsent().await.unwrap();
        }
        output.fail(error).await;

        let (_, mut next) = prepare(retry.await.unwrap(), "retry");
        next.begin_submission("native-retry", deadline)
            .await
            .unwrap();
        assert!(matches!(read("parallel", deadline).await,
            Ok(Continuation::Replay(reader)) if Arc::ptr_eq(&reader, &next.replay)));
        next.replay.push(&json!({"candidates":[{"content":{"parts":[{"text":"重试成功"}]},"finishReason":"STOP"}]}));
        next.replay.finish(Ok(()));
        next.finish_success().await;
        let response = replay_response(next.replay.clone(), false, protocol, model, false)
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::OK);
    }
}

/// 核对重启后缺失原热轮的 waiting 回执在提交时同步闭源，超时落盘 orphaned 后不再重放 503，
/// 且同文重试与追加“继续”均沿独立历史分叉自愈。@return 无。
#[tokio::test]
async fn restarted_waiting_receipt_closes_source_and_orphaned_recovers_without_replay_loop() {
    use chrono::Utc;
    use sqlx::any::{AnyPoolOptions, install_default_drivers};

    use crate::store::{account_store::AccountStore, db};

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    sqlx::query("INSERT INTO accounts(id,name,email,platform,token,device_id) VALUES(27,'fixture','fixture@example.test','antigravity','','')")
        .execute(&pool)
        .await
        .unwrap();
    let account = AccountStore::new(pool.clone(), "sqlite".into())
        .get_by_id(27)
        .await
        .unwrap();
    let service = Arc::new(GeminiService::new(pool));
    let token = ApiToken {
        id: 10,
        name: "fixture".into(),
        token: "fixture".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let model = "gemini-synthetic";
    let session = "restarted-session";
    let protocol = ResponseProtocol::Messages;
    let deadline = Instant::now() + Duration::from_secs(1800);
    let body = json!({"contents":[
        {"role":"user","parts":[{"text":"合成任务"}]},
        {"role":"model","parts":[{"functionCall":{"id":"call_restart","name":"Read","args":{}}}]},
        {"role":"user","parts":[{"functionResponse":{"id":"call_restart","name":"Read","response":{"ok":true}}}]}
    ]});
    let batch = ToolBatch::read(&body).unwrap().unwrap();
    let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
    let waiting = Receipt::new(
        &key,
        account.id,
        tool_scope(true, Some(session)),
        Some("pre-restart-source"),
        vec![None],
    );
    assert!(!waiting.source_closed);
    assert!(service.receipts.insert(&key, &waiting).await.unwrap());

    let read = async |payload: &Value, request: &str, user_followup: bool| {
        service
            .continuation(
                &token,
                model,
                payload,
                &[],
                Some(session),
                protocol,
                user_followup,
                request,
                deadline,
                None,
            )
            .await
    };
    let prepare = |next: Continuation, request: &str, payload: &Value| {
        let Continuation::History(key, body_key, receipt) = next else {
            panic!("应沿历史路径取得发送权");
        };
        let Continuation::Generate(_, _, claim) = service
            .begin_history(
                &key,
                body_key,
                receipt,
                &token,
                &account,
                model,
                &AgyModelId::Number(36),
                protocol,
                Some(session),
                request,
                deadline,
                None,
                payload,
                &[],
            )
            .unwrap()
        else {
            panic!("应取得独立历史发送权");
        };
        (key, claim)
    };

    // 1. 重启后内存 turns 为空，waiting 回执走独立历史并在 begin_submission 原子置位 source_closed=1。
    let first_next = read(&body, "4f0983ea", false)
        .await
        .unwrap()
        .expect("缺失原热轮时应走持久回执历史路径");
    let (_, mut first) = prepare(first_next, "4f0983ea", &body);
    assert!(first.independent_history);
    first
        .begin_submission("native-4f0983ea", deadline)
        .await
        .unwrap();
    let sending = service.receipts.find(&key).await.unwrap().unwrap();
    assert_eq!(sending.phase, "sending");
    assert!(sending.source_closed);

    // 在途并发同文重试仍共享原 ToolReplay，防止并发双发。
    assert!(matches!(
        read(&body, "parallel-in-flight", false).await.unwrap(),
        Some(Continuation::Replay(reader)) if Arc::ptr_eq(&reader, &first.replay)
    ));

    // 2. 首输出超时：先标 closing 并落盘 orphaned，再终结 ToolReplay。
    // 落盘后、output.fail 终结前的竞态重试应等待终结并直接转入历史分叉恢复。
    let (tx, _rx) = mpsc::channel(2);
    let mut output = GeminiOutput {
        primary: Some(tx),
        replay: Some(first.replay.clone()),
        protocol,
        first_output_deadline: Some(Instant::now()),
        delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
        first_output_ready: false,
        terminal_observed: false,
    };
    first.replay.set_first_output_deadline(Some(Instant::now()));
    first.replay.mark_closing();
    first.finish_failure("orphaned").await.unwrap();
    let orphaned = service.receipts.find(&key).await.unwrap().unwrap();
    assert_eq!(orphaned.phase, "orphaned");
    assert!(orphaned.source_closed);

    let mut race_retry = Box::pin(read(&body, "race-retry", false));
    assert!(
        timeout_at(Instant::now() + Duration::from_millis(25), race_retry.as_mut())
            .await
            .is_err()
    );
    output.fail(agy_first_output_timeout()).await;
    let recovered_next = race_retry
        .await
        .unwrap()
        .expect("收口结束后竞态重试应直接转入历史分叉");
    assert!(matches!(
        &recovered_next,
        Continuation::History(fork, _, Some(next)) if fork.history_fork.is_some() && next.recovered
    ));

    // 3. ToolReplay 仍在内存保留期内（已终结为 503），同文重试绝不能再返回 Continuation::Replay（503 tool_continuation）。
    assert!(
        service
            .registry()
            .replays
            .get(&key.exact)
            .is_some_and(|replay| replay.retained(Instant::now()))
    );
    let same_body_next = read(&body, "same-body-retry", false)
        .await
        .unwrap()
        .expect("orphaned 后的同文重试应进入独立历史分叉");
    assert!(matches!(
        &same_body_next,
        Continuation::History(fork, _, Some(next)) if fork.history_fork.is_some() && next.recovered
    ));
    let (_, mut retry_claim) = prepare(same_body_next, "same-body-retry", &body);
    retry_claim
        .begin_submission("native-same-body-retry", deadline)
        .await
        .unwrap();
    retry_claim.replay.finish(Ok(()));
    retry_claim.finish_success().await;

    // 4. 用户追加新输入“继续”同样走独立历史分叉，绝不返回 409。
    let mut followup = body.clone();
    followup["contents"]
        .as_array_mut()
        .unwrap()
        .push(json!({"role":"user","parts":[{"text":"继续"}]}));
    let followup_next = read(&followup, "user-continue", true)
        .await
        .unwrap()
        .expect("orphaned 后追加继续应进入独立历史分叉");
    assert!(matches!(
        &followup_next,
        Continuation::History(fork, _, Some(next)) if fork.history_fork.is_some() && next.recovered
    ));
    let (_, mut followup_claim) = prepare(followup_next, "user-continue", &followup);
    followup_claim
        .begin_submission("native-user-continue", deadline)
        .await
        .unwrap();
    followup_claim.replay.finish(Ok(()));
    followup_claim.finish_success().await;
}

/// 核对升级前 DB 中已存量的 `phase='orphaned', source_closed=0` 记录，
/// 在下一次同文重试或追加“继续”时均可自动安全恢复，且仍严格校验归属隔离。@return 无。
#[tokio::test]
async fn legacy_orphaned_receipt_with_unclosed_source_self_heals_on_retry_and_followup() {
    use chrono::Utc;
    use sqlx::any::{AnyPoolOptions, install_default_drivers};

    use crate::store::{account_store::AccountStore, db};

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    sqlx::query("INSERT INTO accounts(id,name,email,platform,token,device_id) VALUES(27,'fixture','fixture@example.test','antigravity','','')")
        .execute(&pool)
        .await
        .unwrap();
    let account = AccountStore::new(pool.clone(), "sqlite".into())
        .get_by_id(27)
        .await
        .unwrap();
    let service = Arc::new(GeminiService::new(pool));
    let token = ApiToken {
        id: 10,
        name: "fixture".into(),
        token: "fixture".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let model = "gemini-synthetic";
    let session = "legacy-orphaned-session";
    let protocol = ResponseProtocol::Messages;
    let deadline = Instant::now() + Duration::from_secs(1800);
    let body = json!({"contents":[
        {"role":"user","parts":[{"text":"历史任务"}]},
        {"role":"model","parts":[{"functionCall":{"id":"call_legacy","name":"Read","args":{}}}]},
        {"role":"user","parts":[{"functionResponse":{"id":"call_legacy","name":"Read","response":{"result":"ok"}}}]}
    ]});
    let batch = ToolBatch::read(&body).unwrap().unwrap();
    let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
    let orig_body_key = batch.body_key(token.id, model, &body).unwrap();
    // 直接构造线上存量脏状态：phase='orphaned', recovered=0, source_closed=0。
    let mut legacy = Receipt::new(
        &key,
        account.id,
        tool_scope(true, Some(session)),
        Some("old-source"),
        vec![None],
    );
    legacy.phase = "orphaned".into();
    legacy.attempt = "4f0983ea".into();
    legacy.body = orig_body_key.clone();
    legacy.recovered = false;
    legacy.source_closed = false;
    assert!(service.receipts.insert(&key, &legacy).await.unwrap());

    // 同时模拟内存残留已终结的 503 ToolReplay，确认不会再次命中 503 tool_continuation。
    let stale_replay = service
        .new_replay(
            &legacy,
            "4f0983ea",
            orig_body_key,
            Some(session),
            None,
            deadline,
            None,
        )
        .unwrap();
    stale_replay.mark_sending("native-4f0983ea");
    stale_replay.finish(Err(agy_first_output_timeout()));
    service
        .registry()
        .replays
        .insert(legacy.key.clone(), stale_replay);

    let read = async |caller: &ApiToken, payload: &Value, sess: &str, user_followup: bool| {
        service
            .continuation(
                caller,
                model,
                payload,
                &[],
                Some(sess),
                protocol,
                user_followup,
                "heal-req",
                deadline,
                None,
            )
            .await
    };

    // 1. 同文重试自动走历史分叉恢复，不返回 503 也不返回 409。
    let Some(Continuation::History(same_fork, same_body_key, Some(same_next))) =
        read(&token, &body, session, false).await.unwrap()
    else {
        panic!("存量 orphaned + source_closed=0 同文重试应自动恢复");
    };
    assert!(same_fork.history_fork.is_some());
    assert!(same_next.recovered);
    assert!(same_next.source_closed);
    let Continuation::Generate(_, _, mut same_claim) = service
        .begin_history(
            &same_fork,
            same_body_key,
            Some(same_next),
            &token,
            &account,
            model,
            &AgyModelId::Number(36),
            protocol,
            Some(session),
            "heal-same",
            deadline,
            None,
            &body,
            &[],
        )
        .unwrap()
    else {
        panic!("同文恢复分叉应取得发送权");
    };
    same_claim
        .begin_submission("native-heal-same", deadline)
        .await
        .unwrap();
    same_claim.replay.finish(Ok(()));
    same_claim.finish_success().await;

    // 2. 用户追加“继续”同样走历史分叉恢复，绝不 409。
    let mut continued = body.clone();
    continued["contents"]
        .as_array_mut()
        .unwrap()
        .push(json!({"role":"user","parts":[{"text":"继续"}]}));
    let Some(Continuation::History(cont_fork, cont_body_key, Some(cont_next))) =
        read(&token, &continued, session, true).await.unwrap()
    else {
        panic!("存量 orphaned + source_closed=0 追加继续应自动恢复");
    };
    assert!(cont_fork.history_fork.is_some());
    assert!(cont_next.recovered);
    assert!(cont_next.source_closed);
    let Continuation::Generate(_, _, mut cont_claim) = service
        .begin_history(
            &cont_fork,
            cont_body_key,
            Some(cont_next),
            &token,
            &account,
            model,
            &AgyModelId::Number(36),
            protocol,
            Some(session),
            "heal-continue",
            deadline,
            None,
            &continued,
            &[],
        )
        .unwrap()
    else {
        panic!("追问恢复分叉应取得发送权");
    };
    cont_claim
        .begin_submission("native-heal-continue", deadline)
        .await
        .unwrap();
    cont_claim.replay.finish(Ok(()));
    cont_claim.finish_success().await;

    // 3. 非原会话或非原令牌仍严格隔离拒绝。
    let mut foreign_token = token.clone();
    foreign_token.id += 1;
    assert!(matches!(
        read(&foreign_token, &body, session, false).await,
        Err(AppError::AgyInput {
            reason: "AGY_TOOL_RESULT_MISMATCH",
            ..
        })
    ));
    assert!(matches!(
        read(&token, &body, "other-session", false).await,
        Err(AppError::AgyInput {
            reason: "AGY_TOOL_RESULT_MISMATCH",
            ..
        })
    ));
}

/// 核对 V2 流式首字截止从准备与准入完成后起算，不受节点同步或排队等待挤占，同时受总生成截止上限约束。@return 无。
#[test]
fn first_output_deadline_starts_after_preparation_wait() {
    let started = Instant::now();
    // 模拟节点维护同步耗时 87 秒后才进入上游派发，长流总预算 1800 秒。
    let attempt_started = started + Duration::from_secs(87);
    let long_send_deadline = started + Duration::from_secs(1800);
    // 主对话流与 /compact 压缩流在长思考阶段放宽至 240s 对齐非流式与工具续轮预算，其余轻量辅助类型保持 120s。
    assert_eq!(
        agy_first_output_deadline(
            attempt_started,
            long_send_deadline,
            true,
            false,
            true,
            MessagesAuxiliary::None,
        ),
        Some(attempt_started + AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT)
    );
    assert_eq!(
        agy_first_output_deadline(
            attempt_started,
            long_send_deadline,
            true,
            false,
            true,
            MessagesAuxiliary::Compaction,
        ),
        Some(attempt_started + AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT)
    );
    assert_eq!(
        agy_first_output_deadline(
            attempt_started,
            long_send_deadline,
            true,
            false,
            true,
            MessagesAuxiliary::AwaySummary,
        ),
        Some(attempt_started + AGY_TUI_FIRST_OUTPUT_TIMEOUT)
    );
    assert_eq!(
        agy_first_output_deadline(
            attempt_started,
            long_send_deadline,
            true,
            false,
            true,
            MessagesAuxiliary::Suggestion,
        ),
        Some(attempt_started + AGY_TUI_FIRST_OUTPUT_TIMEOUT)
    );
    // 即便准备等待超过 120 秒（仍在 240 秒总准备预算内），真正派发时主对话仍给足 240 秒首字预算。
    let slow_attempt_started = started + Duration::from_secs(130);
    let request_deadline = started + Duration::from_secs(AGY_REQUEST_SECONDS as u64);
    assert!(request_deadline.min(long_send_deadline) > slow_attempt_started);
    assert_eq!(
        agy_first_output_deadline(
            slow_attempt_started,
            long_send_deadline,
            true,
            false,
            true,
            MessagesAuxiliary::None,
        ),
        Some(slow_attempt_started + AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT)
    );
    // 非长流总生成截止更短时，首字截止（含 /compact）不超过总生成截止。
    let short_send_deadline = attempt_started + Duration::from_secs(40);
    assert_eq!(
        agy_first_output_deadline(
            attempt_started,
            short_send_deadline,
            true,
            false,
            true,
            MessagesAuxiliary::None,
        ),
        Some(short_send_deadline)
    );
    assert_eq!(
        agy_first_output_deadline(
            attempt_started,
            short_send_deadline,
            true,
            false,
            true,
            MessagesAuxiliary::Compaction,
        ),
        Some(short_send_deadline)
    );
    assert_eq!(
        agy_first_output_deadline(
            attempt_started,
            long_send_deadline,
            false,
            false,
            true,
            MessagesAuxiliary::Compaction,
        ),
        None
    );
    assert_eq!(
        agy_first_output_deadline(
            attempt_started,
            long_send_deadline,
            true,
            true,
            true,
            MessagesAuxiliary::None,
        ),
        None
    );
    assert_eq!(
        agy_first_output_deadline(
            attempt_started,
            long_send_deadline,
            true,
            false,
            false,
            MessagesAuxiliary::Compaction,
        ),
        None
    );
}

/// 核对续轮在途、失联与重启后的工具归属，区分新问题和变化的系统补充。@return 无。
#[tokio::test]
async fn tui_uncertain_tool_followup_distinguishes_turn_context_from_user_input() {
    for (prior_question, prior_context, cold) in [
        (true, false, true),
        (true, true, true),
        (false, true, true),
        (true, false, false),
        (false, true, false),
        (true, true, false),
    ] {
        let (service, token, mut turn, _) = side_query_tool_turn_fixture().await;
        let session = Some("tool-turn-context");
        let deadline = turn.deadline;
        let model = "gemini-synthetic";
        let convert = |extra: &[Value], separate: bool, context: Option<&str>, result: &str| {
            let mut blocks =
                vec![json!({"type":"tool_result","tool_use_id":"fetch","content":result})];
            if prior_question {
                blocks.push(json!({"type":"text","text":"原问题"}));
            }
            if !separate {
                blocks.extend_from_slice(extra);
            }
            let mut rows = vec![
                json!({"role":"user","content":"请读取资料"}),
                json!({"role":"assistant","content":[{"type":"tool_use","id":"fetch","name":"WebFetch","input":{}}]}),
                json!({"role":"user","content":blocks}),
            ];
            if separate {
                rows.push(json!({"role":"user","content":extra}));
            }
            if let Some(text) = context {
                rows.push(json!({"role":"system","content":text}));
            }
            messages::convert_request(&json!({"system":"顶层指令","messages":rows})).unwrap()
        };
        let original = convert(&[], false, prior_context.then_some("旧补充"), "资料");
        let batch = ToolBatch::read(&original.body).unwrap().unwrap();
        let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
        let receipt = Receipt::new(
            &key,
            turn.account.id,
            tool_scope(true, session),
            Some("source"),
            vec![None],
        );
        assert!(service.receipts.insert(&key, &receipt).await.unwrap());
        turn.session_scope = session.map(str::to_owned);
        let account = turn.account.clone();
        if !cold {
            service.registry().turns.insert("source".into(), turn);
        }
        let read = async |input: &messages::ConvertedRequest, request: &str| {
            service
                .continuation(
                    &token,
                    model,
                    &input.body,
                    &input.system_context,
                    session,
                    ResponseProtocol::Messages,
                    input.user_followup,
                    request,
                    deadline,
                    None,
                )
                .await
        };
        let first = read(&original, "original").await.unwrap().unwrap();
        let first = match first {
            Continuation::History(k, body_key, receipt) if cold => service
                .begin_history(
                    &k,
                    body_key,
                    receipt,
                    &token,
                    &account,
                    model,
                    &AgyModelId::Number(36),
                    ResponseProtocol::Messages,
                    session,
                    "original",
                    deadline,
                    None,
                    &original.body,
                    &original.system_context,
                )
                .unwrap(),
            other => other,
        };
        let Continuation::Generate(_, _, mut claim) = first else {
            panic!("原工具轮应取得发送权");
        };
        claim.begin_submission("private", deadline).await.unwrap();
        assert!(matches!(
            read(&original, "reader").await,
            Ok(Some(Continuation::Replay(_)))
        ));
        let updated = Some("新补充");
        let system_only = convert(&[], false, updated, "资料");
        let live_system = read(&system_only, "system-only").await;
        assert!(
            matches!(
                live_system,
                Err(AppError::AgyToolContinuationTerminal { .. })
            ),
            "原轮仍在发送时，仅增加系统补充不应取得新发送权"
        );
        let extra = [
            json!({"type":"text","text":"继续"}),
            json!({"type":"image","source":{
                "type":"base64","media_type":"image/png","data":"aW1hZ2U="
            }}),
        ];
        let mut changed_options = convert(&extra, true, updated, "资料");
        changed_options.body["systemInstruction"]["parts"][0]["text"] = json!("本轮顶层指令");
        changed_options.body["tools"] = json!([{"functionDeclarations":[
            {"name":"NewTool","parameters":{"type":"object"}}
        ]}]);
        changed_options.body["toolConfig"] = json!({"functionCallingConfig":{"mode":"AUTO"}});
        changed_options.body["generationConfig"] = json!({"maxOutputTokens":8192});
        let mut split = convert(&extra, false, updated, "资料");
        // 同一轮的相邻用户行可被客户端拆开。旧问题与本次图文的顺序保持。
        let parts = split.body["contents"][2]["parts"]
            .as_array_mut()
            .unwrap()
            .split_off(1);
        split.body["contents"]
            .as_array_mut()
            .unwrap()
            .push(json!({"role":"user","parts":parts}));
        for span in &mut split.system_context {
            span.message += 1;
            span.start -= 1;
            span.end -= 1;
        }
        let reminder = json!({"type":"text","text":"<system-reminder>更新</system-reminder>"});
        let blank = json!({"type":"text","text":"  "});
        let mut changed_old = convert(&extra, false, updated, "资料");
        if prior_question {
            changed_old.body["contents"][2]["parts"][1]["text"] = json!("改写原问题");
        } else {
            changed_old.body["contents"][1]["parts"][0]["functionCall"]["args"] =
                json!({"url":"已改写"});
        }
        let valid = [
            convert(
                &[
                    json!({"type":"text","text":"<system-reminder>A</system-reminder>继续<system-reminder>B</system-reminder>"}),
                ],
                false,
                updated,
                "资料",
            ),
            convert(&extra[..1], false, updated, "资料"),
            convert(&extra, true, updated, "资料"),
            convert(&[extra[1].clone(), blank.clone()], false, updated, "资料"),
            convert(&[reminder.clone(), extra[1].clone()], true, updated, "资料"),
            split,
            changed_options,
        ];
        let mut prefix_only = convert(&[], false, updated, "资料");
        prefix_only.body["contents"][0]["parts"][0]["text"] = json!("缩减过的前文");
        let rejected = [
            system_only,
            prefix_only,
            convert(&extra, false, updated, "改写旧结果"),
            changed_old,
            convert(&[reminder], false, updated, "资料"),
            convert(
                &[
                    json!({"type":"text","text":"<system-reminder>A</system-reminder> <system-reminder>B</system-reminder>"}),
                ],
                true,
                updated,
                "资料",
            ),
            convert(
                &[json!({"type":"text","text":CUT_OFF_REWRITE})],
                false,
                updated,
                "资料",
            ),
            convert(&[blank], false, updated, "资料"),
        ];
        for stage in ["sending", "failed", "restart"] {
            if stage == "failed" {
                claim.finish_failure("failed").await.unwrap();
                claim.replay.finish(Err(AppError::AgyToolReplayUnavailable));
                assert!(matches!(
                    read(&original, "same").await,
                    Err(AppError::AgyToolContinuationTerminal { request_id, reason })
                        if request_id == "original" && reason.contains("追加新问题")
                ));
            } else if stage == "restart" {
                service.registry().replays.remove(&key.exact);
            }
            for (index, input) in valid.iter().enumerate() {
                assert!(
                    matches!(read(input, "new-question").await,
                        Ok(Some(Continuation::History(k, _, _))) if k.followup.is_some()),
                    "同一工具结果上的真实追问应继续，阶段 {stage}，冷续 {cold}，样例 {index}"
                );
            }
            for (index, input) in rejected.iter().enumerate() {
                assert!(
                    matches!(
                        read(input, "retry").await,
                        Err(AppError::AgyToolContinuationTerminal { .. })
                    ),
                    "仅变更补充或改写原输入不能获得新发送权，阶段 {stage}，冷续 {cold}，样例 {index}"
                );
            }
        }
        let old = service.receipts.find(&key).await.unwrap().unwrap();
        assert_eq!(old.phase, "failed");
        assert_eq!(old.attempt, "original");
        assert_eq!(old.source_closed, cold);
        // 两份不同的前文都能按原调用 ID 核对回填，生效的历史仍须进入各自的重读身份。
        let mut aliases = BTreeSet::new();
        for prefix in ["使用甲图", "使用乙图"] {
            let mut input = convert(&extra, false, updated, "资料");
            input.body["contents"][0]["parts"][0]["text"] = json!(prefix);
            let Some(Continuation::History(variant, _, _)) = read(&input, "prefix").await.unwrap()
            else {
                panic!("同会话真实追加应保留本次历史")
            };
            assert!(variant.followup.is_some());
            aliases.insert(variant.exact);
        }
        assert_eq!(aliases.len(), 2);

        // 在同一份持久输入证明上模拟监督器确认本次收口。系统补充更新时应恢复原批次，
        // 未送达就撤销时必须仍能按上次的正文及尝试继续。
        assert!(
            service
                .receipts
                .transition(&key.exact, &old.attempt, "failed", "retry")
                .await
                .unwrap()
        );
        let mut retry = convert(&[], false, updated, "资料");
        retry.body["generationConfig"] = json!({"maxOutputTokens":2048});
        retry.body["systemInstruction"]["parts"][0]["text"] = json!("本次新系统词");
        let Some(Continuation::History(k, digest, Some(previous))) =
            read(&retry, "retry").await.unwrap()
        else {
            panic!("合法重试应沿原批次恢复");
        };
        assert_eq!(k.exact, key.exact);
        assert_eq!(previous.attempt, old.attempt);
        assert_ne!(digest, old.body);
        let Continuation::Generate(_, _, mut retry_claim) = service
            .begin_history(
                &k,
                digest.clone(),
                Some(previous),
                &token,
                &account,
                model,
                &AgyModelId::Number(36),
                ResponseProtocol::Messages,
                session,
                "retry",
                deadline,
                None,
                &retry.body,
                &retry.system_context,
            )
            .unwrap()
        else {
            panic!("预期沿原回执认领")
        };
        retry_claim
            .begin_submission("private-retry", deadline)
            .await
            .unwrap();
        let sending = service.receipts.find(&key).await.unwrap().unwrap();
        assert_eq!(sending.attempt, "retry");
        assert_eq!(sending.body, digest);
        assert!(matches!(
            read(&retry, "reader").await,
            Ok(Some(Continuation::Replay(_)))
        ));
        // 带最初元数据的读者也要等第二次恢复收口，避免直接订阅一个即将失败的流。
        retry_claim.replay.mark_closing();
        let mut waiting = Box::pin(read(&original, "older-reader"));
        assert!(
            timeout_at(Instant::now() + Duration::from_millis(25), waiting.as_mut())
                .await
                .is_err()
        );
        retry_claim.restore_unsent().await.unwrap();
        retry_claim
            .replay
            .finish(Err(AppError::AgyToolReplayUnavailable));
        assert!(
            matches!(waiting.await, Ok(Some(Continuation::History(_, _, Some(r)))) if r.phase == "retry")
        );
        let restored = service.receipts.find(&key).await.unwrap().unwrap();
        assert_eq!(restored.body, old.body);
        assert_eq!(restored.attempt, old.attempt);
        assert_eq!(restored.phase, "retry");
        assert!(matches!(read(&valid[1], "more").await,
            Ok(Some(Continuation::History(k, _, _))) if k.followup.is_some()));
        assert!(matches!(
            read(&convert(&[], false, updated, "改写旧结果"), "changed").await,
            Err(AppError::AgyToolContinuationTerminal { .. })
        ));

        // 等到恢复响应与持久成功状态均已完成，再重发最初的旧提交或篡改工具结果。
        let Continuation::Generate(_, _, mut completed) = service
            .begin_history(
                &k,
                digest,
                Some(restored),
                &token,
                &account,
                model,
                &AgyModelId::Number(36),
                ResponseProtocol::Messages,
                session,
                "completed",
                deadline,
                None,
                &retry.body,
                &retry.system_context,
            )
            .unwrap()
        else {
            panic!("应继续沿原回执恢复")
        };
        completed
            .begin_submission("restored-native", deadline)
            .await
            .unwrap();
        completed.replay.finish(Ok(()));
        completed.finish_success().await;
        let saved = service.receipts.find(&key).await.unwrap().unwrap();
        assert!(saved.recovered && saved.phase == "success");
        for request in [&original, &retry] {
            assert!(matches!(read(request, "read-complete").await,
                Ok(Some(Continuation::Replay(reader))) if Arc::ptr_eq(&completed.replay, &reader)));
        }
        // 已经完成且编辑过的合法历史进入独立分支，不能向原工具再次交付。
        let mut clipped = convert(&[], false, updated, "资料");
        clipped.body["contents"][0]["parts"][0]["text"] = json!("精简后的前文");
        for edited in [clipped, convert(&[], false, updated, "修订过的结果")] {
            let Some(Continuation::History(fork, digest, Some(initial))) =
                read(&edited, "edited").await.unwrap()
            else {
                panic!("已完成的历史允许客户端编辑")
            };
            assert!(fork.history_fork.is_some() && fork.exact != key.exact);
            let prepare = |id| {
                service
                    .begin_history(
                        &fork,
                        digest.clone(),
                        Some(initial.clone()),
                        &token,
                        &account,
                        model,
                        &AgyModelId::Number(36),
                        ResponseProtocol::Messages,
                        session,
                        id,
                        deadline,
                        None,
                        &edited.body,
                        &edited.system_context,
                    )
                    .unwrap()
            };
            let Continuation::Generate(_, _, mut independent) = prepare("edited") else {
                panic!("应独立导入")
            };
            assert!(
                independent.independent_history
                    && independent.history_only
                    && independent.key.is_none()
            );
            assert!(
                matches!(prepare("parallel"), Continuation::Replay(reader) if Arc::ptr_eq(&reader, &independent.replay))
            );
            independent
                .begin_submission("edited-sender", deadline)
                .await
                .unwrap();
            independent.replay.finish(Ok(()));
            independent.finish_success().await;
            assert!(
                matches!(read(&edited, "replay").await, Ok(Some(Continuation::Replay(reader))) if Arc::ptr_eq(&reader, &independent.replay))
            );
            let original_receipt = service.receipts.find(&key).await.unwrap().unwrap();
            assert_eq!(original_receipt.attempt, saved.attempt);
            assert_eq!(original_receipt.phase, "success");
        }
        assert!(matches!(read(&valid[1], "additional").await,
            Ok(Some(Continuation::History(k, _, _))) if k.followup.is_some()));
        service.registry().replays.remove(&key.exact);
        assert!(matches!(
            read(&original, "read-expired").await,
            Err(AppError::AgyToolResponseExpired)
        ));
    }
}

/// 核对异构账号、准备期并发、重启和迟到响应下的同一工具追问。@return 无。
#[tokio::test]
async fn tui_followup_replays_before_scheduling_and_retains_the_selected_owner() {
    for (ignore, extensions) in [(true, false), (false, false), (true, true), (false, true)] {
        let (service, token, turn, mut body) = side_query_tool_turn_fixture().await;
        let session = Some("fixture");
        let model = "gemini-synthetic";
        let mut account = turn.account;
        let batch = ToolBatch::read(&body).unwrap().unwrap();
        let root = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
        let mut parent = Receipt::new(
            &root,
            account.id,
            tool_scope(true, session),
            Some("source"),
            vec![None],
        );
        parent.body = batch.body_key(token.id, model, &body).unwrap();
        parent.attempt = "first".into();
        parent.phase = "sending".into();
        parent.source_closed = true;
        assert!(service.receipts.insert(&root, &parent).await.unwrap());
        body["contents"]
            .as_array_mut()
            .unwrap()
            .push(json!({"role":"user","parts":[{"text":"请继续"}]}));
        body["generationConfig"] = json!({"maxOutputTokens":1024});
        body["systemInstruction"] = json!({"parts":[{"text":"系统甲"}]});
        let read = async |token: &ApiToken, input: &Value| {
            service
                .continuation(
                    token,
                    model,
                    input,
                    &[],
                    session,
                    ResponseProtocol::Messages,
                    true,
                    "reader",
                    turn.deadline,
                    None,
                )
                .await
        };
        let Some(Continuation::History(key, identity, previous)) =
            read(&token, &body).await.unwrap()
        else {
            panic!("首次追问应走独立历史")
        };
        account.id += 1;
        account.ignore_client_system_prompt = ignore;
        account.agy_v2_preserve_client_context = extensions;
        account.agy_client_extensions = AgyClientExtensions::from_mask(5);
        assert_eq!(
            ClientSystemInput::for_account(&account, false) == ClientSystemInput::Ignore,
            ignore
        );
        let prepare = |owner: &Account| {
            service
                .begin_history(
                    &key,
                    identity.clone(),
                    previous.clone(),
                    &token,
                    owner,
                    model,
                    &AgyModelId::Number(36),
                    ResponseProtocol::Messages,
                    session,
                    "next",
                    turn.deadline,
                    None,
                    &body,
                    &[],
                )
                .unwrap()
        };
        let mut other = account.clone();
        other.id = parent.account;
        other.ignore_client_system_prompt = !ignore;
        other.agy_v2_preserve_client_context = false;
        let Continuation::Generate(_, _, preparing) = prepare(&other) else {
            panic!("先准备原账号")
        };
        let Continuation::Replay(waiting) = prepare(&account) else {
            panic!("准备期间并发读者应接到占位响应")
        };
        drop(preparing);
        assert!(!waiting.wait_submission(turn.deadline).await.unwrap());
        let Continuation::Generate(_, _, mut claim) = prepare(&account) else {
            panic!("撤回后由备用账号取得发送权")
        };
        assert_eq!(
            claim.followup_system == Some(ClientSystemInput::Extensions),
            extensions
        );
        assert!(
            matches!(prepare(&other), Continuation::Replay(r) if Arc::ptr_eq(&r, &claim.replay))
        );
        let (preparing, submitted) = tokio::join!(
            read(&token, &body),
            claim.begin_submission("native", turn.deadline),
        );
        submitted.unwrap();
        assert!(
            matches!(preparing, Ok(Some(Continuation::Replay(r))) if Arc::ptr_eq(&r, &claim.replay))
        );
        let phase = if ignore { "orphaned" } else { "success" };
        assert!(
            service
                .receipts
                .transition(&root.exact, "first", "sending", phase)
                .await
                .unwrap()
        );
        assert!(
            matches!(read(&token, &body).await, Ok(Some(Continuation::Replay(r))) if Arc::ptr_eq(&r, &claim.replay))
        );
        let submitted = service.receipts.find(&key).await.unwrap().unwrap();
        assert_eq!(submitted.account, account.id);
        assert_eq!(
            submitted.client_extensions,
            extensions.then_some(account.agy_client_extensions)
        );
        assert!(
            service
                .receipts
                .submitted_input(&submitted)
                .await
                .unwrap()
                .is_none()
        );
        let mut limited = token.clone();
        limited.blocked_accounts = account.id.to_string();
        assert!(matches!(
            read(&limited, &body).await,
            Err(AppError::AgyInput { .. })
        ));
        let mut changed = body.clone();
        changed["generationConfig"]["maxOutputTokens"] = json!(8192);
        assert!(
            matches!(read(&token, &changed).await, Ok(Some(Continuation::Replay(r))) if Arc::ptr_eq(&r, &claim.replay))
        );
        changed["systemInstruction"]["parts"][0]["text"] = json!("系统乙");
        assert_eq!(
            matches!(
                read(&token, &changed).await.unwrap(),
                Some(Continuation::Replay(_))
            ),
            ignore || extensions
        );
        let mut other_tools = changed.clone();
        other_tools["tools"] = json!([{"functionDeclarations":[{"name":"Lookup"}]}]);
        assert!(matches!(
            read(&token, &other_tools).await,
            Ok(Some(Continuation::History(..)))
        ));
        service.registry().replays.remove(&submitted.key);
        for state in ["sending", "failed"] {
            if state == "failed" {
                claim.finish_failure("failed").await.unwrap();
            }
            for input in [&body, &changed, &other_tools] {
                assert!(matches!(read(&token, input).await,
                    Err(AppError::AgyToolContinuationTerminal { request_id, .. }) if request_id == "next"));
            }
            let mut added = changed.clone();
            added["contents"][3]["parts"]
                .as_array_mut()
                .unwrap()
                .push(json!({"text":"还有新问题"}));
            assert!(matches!(
                read(&token, &added).await,
                Ok(Some(Continuation::History(..)))
            ));
        }
        assert_eq!(
            service.receipts.find(&root).await.unwrap().unwrap().attempt,
            "first"
        );
    }
}

/// 已确认收口的独立追问重启后切换账号，保留首次提交时的扩展选项和原工具归属。@return 无。
#[tokio::test]
async fn client_extension_followup_survives_restart_and_reassignment() {
    let (service, token, turn, body) = side_query_tool_turn_fixture().await;
    let mut account = turn.account;
    let model = "gemini-synthetic";
    let session = Some("fixture");
    let convert = |number| {
        messages::convert_request(&json!({"messages":[
            {"role":"user","content":"请读取资料"},
            {"role":"system","content":format!("<total_tokens>{number} tokens left</total_tokens>")},
            {"role":"assistant","content":[{"type":"tool_use","id":"fetch","name":"WebFetch","input":{}}]},
            {"role":"user","content":[{"type":"tool_result","tool_use_id":"fetch","content":"合成资料"},
               {"type":"text","text":"请继续"}]}
        ]})).unwrap()
    };
    let question = convert(100);
    let batch = ToolBatch::read(&question.body).unwrap().unwrap();
    let root = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
    let mut parent = Receipt::new(
        &root,
        account.id,
        tool_scope(true, session),
        Some("source"),
        vec![None],
    );
    parent.client_extensions = Some(Default::default());
    assert!(service.receipts.insert(&root, &parent).await.unwrap());
    let original = ToolBatch::read(&body).unwrap().unwrap();
    let proof = original.submitted_input(&[], None).unwrap();
    assert!(
        service
            .receipts
            .start_sending(
                &parent,
                None,
                "initial",
                &extension_body_key(&body, &[], None, parent.client_extensions),
                &parent.scope,
                true,
                Some(&proof)
            )
            .await
            .unwrap()
    );
    let read = async |service: &Arc<GeminiService>, request: &messages::ConvertedRequest| {
        service
            .continuation(
                &token,
                model,
                &request.body,
                &request.system_context,
                session,
                ResponseProtocol::Messages,
                true,
                "reader",
                turn.deadline,
                None,
            )
            .await
    };
    let prepare = |service: &Arc<GeminiService>, account: &Account, continuation: Continuation| {
        let Continuation::History(key, digest, receipt) = continuation else {
            panic!("有效追问应获得独立的发送准备")
        };
        let Continuation::Generate(_, _, claim) = service
            .begin_history(
                &key,
                digest,
                receipt,
                &token,
                account,
                model,
                &AgyModelId::Number(36),
                ResponseProtocol::Messages,
                session,
                "next",
                turn.deadline,
                None,
                &question.body,
                &question.system_context,
            )
            .unwrap()
        else {
            panic!("已收口的追问应允许重新准备")
        };
        claim
    };
    account.id += 1;
    account.agy_v2_preserve_client_context = true;
    account.agy_client_extensions = AgyClientExtensions::from_mask(4);
    let mut original = prepare(
        &service,
        &account,
        read(&service, &question).await.unwrap().unwrap(),
    );
    let submitted = original.replay.body_key.clone();
    original
        .begin_submission("first", turn.deadline)
        .await
        .unwrap();
    original.finish_failure("orphaned").await.unwrap();
    drop(original);

    let restarted = Arc::new(GeminiService::new(service.receipts.0.clone()));
    account.id += 1;
    account.agy_client_extensions = Default::default();
    let mut recovered = prepare(
        &restarted,
        &account,
        read(&restarted, &question).await.unwrap().unwrap(),
    );
    assert_eq!(recovered.receipt.delivery_account(), account.id);
    assert_eq!(
        recovered.receipt.client_extensions,
        Some(AgyClientExtensions::from_mask(4))
    );
    assert_eq!(recovered.replay.body_key, submitted);
    assert!(recovered.independent_history);
    recovered
        .begin_submission("resumed", turn.deadline)
        .await
        .unwrap();
    // 占住本测试库唯一连接，精确停在成功记录落盘之前。两个响应出口都应等待结算。
    let (primary, receiver) = mpsc::channel(1);
    let replay = recovered.replay.clone();
    let mut output = GeminiOutput {
        primary: Some(primary),
        replay: Some(replay.clone()),
        protocol: ResponseProtocol::Messages,
        first_output_deadline: None,
        delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
        first_output_ready: true,
        terminal_observed: false,
    };
    let hold = restarted.receipts.0.acquire().await.unwrap();
    let mut finish = Box::pin(output.complete(Some(&mut recovered)));
    assert!(futures_util::poll!(&mut finish).is_pending());
    assert!(!receiver.is_closed() && replay.pending());
    drop(hold);
    finish.await;
    assert!(receiver.is_closed() && !replay.pending());
    assert!(
        matches!(read(&restarted, &question).await, Ok(Some(Continuation::Replay(r))) if Arc::ptr_eq(&r, &replay))
    );
    drop(recovered);
    assert!(matches!(read(&restarted, &convert(200)).await,
        Ok(Some(Continuation::History(_, _, Some(r)))) if r.attempt.is_empty()));
    assert_eq!(
        restarted
            .receipts
            .find(&root)
            .await
            .unwrap()
            .unwrap()
            .attempt,
        "initial"
    );
}

/// 非扩展账号失败后的 V2 追问切到扩展账号恢复时，必须冻结扩展选择并保留先结算保护；
/// 若未发送即撤回则回滚扩展标记，若再次恢复换到另一账号仍沿用冻结的扩展开关。@return 无。
#[tokio::test]
async fn tui_followup_all_to_extensions_recovery_preserves_frozen_options() {
    let (service, token, turn, body) = side_query_tool_turn_fixture().await;
    let account = turn.account;
    let model = "gemini-synthetic";
    let session = Some("fixture");
    let question = messages::convert_request(&json!({"messages":[
        {"role":"user","content":"请读取资料"},
        {"role":"system","content":"<total_tokens>100 tokens left</total_tokens>"},
        {"role":"assistant","content":[{"type":"tool_use","id":"fetch","name":"WebFetch","input":{}}]},
        {"role":"user","content":[{"type":"tool_result","tool_use_id":"fetch","content":"合成资料"},
           {"type":"text","text":"请继续"}]}
    ]}))
    .unwrap();
    let batch = ToolBatch::read(&question.body).unwrap().unwrap();
    let root = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
    let parent = Receipt::new(
        &root,
        account.id,
        tool_scope(true, session),
        Some("source"),
        vec![None],
    );
    assert!(service.receipts.insert(&root, &parent).await.unwrap());
    let original = ToolBatch::read(&body).unwrap().unwrap();
    let proof = original.submitted_input(&[], None).unwrap();
    assert!(
        service
            .receipts
            .start_sending(
                &parent,
                None,
                "initial",
                &original.body_key(token.id, model, &body).unwrap(),
                &parent.scope,
                true,
                Some(&proof),
            )
            .await
            .unwrap()
    );
    let read = async |svc: &Arc<GeminiService>| {
        svc.continuation(
            &token,
            model,
            &question.body,
            &question.system_context,
            session,
            ResponseProtocol::Messages,
            true,
            "reader",
            turn.deadline,
            None,
        )
        .await
        .unwrap()
        .unwrap()
    };
    let prepare = |svc: &Arc<GeminiService>, acc: &Account, continuation: Continuation| {
        let Continuation::History(key, digest, receipt) = continuation else {
            panic!("有效追问应获得独立的发送准备")
        };
        let Continuation::Generate(_, _, claim) = svc
            .begin_history(
                &key,
                digest,
                receipt,
                &token,
                acc,
                model,
                &AgyModelId::Number(36),
                ResponseProtocol::Messages,
                session,
                "next",
                turn.deadline,
                None,
                &question.body,
                &question.system_context,
            )
            .unwrap()
        else {
            panic!("已收口的追问应允许重新准备")
        };
        claim
    };

    // 第 1 次在非扩展账号（All）发送后孤立。
    let mut first = prepare(&service, &account, read(&service).await);
    assert!(first.receipt.delivery_extensions().is_none());
    first
        .begin_submission("attempt-all", turn.deadline)
        .await
        .unwrap();
    first.finish_failure("orphaned").await.unwrap();
    first.replay.finish(Err(AppError::AgyToolReplayUnavailable));
    drop(first);

    // 第 2 次切到启用扩展（mask=5）的账号 B：先验证未发送撤回会清理扩展标记。
    let mut account_b = account.clone();
    account_b.id += 1;
    account_b.agy_v2_preserve_client_context = true;
    account_b.agy_client_extensions = AgyClientExtensions::from_mask(5);
    let mut unsent = prepare(&service, &account_b, read(&service).await);
    assert_eq!(
        unsent.receipt.delivery_extensions(),
        Some(AgyClientExtensions::from_mask(5))
    );
    unsent
        .begin_submission("attempt-ext-unsent", turn.deadline)
        .await
        .unwrap();
    unsent.restore_unsent().await.unwrap();
    drop(unsent);

    // 重新由账号 B 实际派发并再次孤立，此时扩展掩码 5 必须持久化到数据库。
    let mut second = prepare(&service, &account_b, read(&service).await);
    let frozen_body = second.replay.body_key.clone();
    assert_eq!(
        second.receipt.delivery_extensions(),
        Some(AgyClientExtensions::from_mask(5))
    );
    second
        .begin_submission("attempt-ext", turn.deadline)
        .await
        .unwrap();
    second.finish_failure("orphaned").await.unwrap();
    second.replay.finish(Err(AppError::AgyToolReplayUnavailable));
    drop(second);

    // 第 3 次重启后落到默认 mask=0 的普通账号 C，仍须沿用已冻结的 mask=5 及同一正文身份。
    let restarted = Arc::new(GeminiService::new(service.receipts.0.clone()));
    let mut account_c = account.clone();
    account_c.id += 2;
    account_c.agy_v2_preserve_client_context = false;
    account_c.agy_client_extensions = Default::default();
    let third = prepare(&restarted, &account_c, read(&restarted).await);
    assert!(third.followup_system == Some(ClientSystemInput::Extensions));
    assert_eq!(
        third.receipt.delivery_extensions(),
        Some(AgyClientExtensions::from_mask(5))
    );
    assert_eq!(third.replay.body_key, frozen_body);
    // 即使删除扩展表模拟旧版仅写 body_key 的记录，也能从 body_key 反查还原 mask=5。
    sqlx::query("DELETE FROM agy_tool_client_extensions WHERE batch_key=$1")
        .bind(&third.receipt.key)
        .execute(&restarted.receipts.0)
        .await
        .unwrap();
    drop(third);
    let mut fallback = prepare(&restarted, &account_c, read(&restarted).await);
    assert!(fallback.receipt.client_extensions.is_none());
    assert_eq!(
        fallback.receipt.delivery_extensions(),
        Some(AgyClientExtensions::from_mask(5))
    );
    assert_eq!(fallback.replay.body_key, frozen_body);
    // 验证先结算后通知保护对 recovery_extensions 同样生效。
    fallback
        .begin_submission("attempt-c", turn.deadline)
        .await
        .unwrap();
    let (primary, receiver) = mpsc::channel(1);
    let replay = fallback.replay.clone();
    let mut output = GeminiOutput {
        primary: Some(primary),
        replay: Some(replay.clone()),
        protocol: ResponseProtocol::Messages,
        first_output_deadline: None,
        delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
        first_output_ready: true,
        terminal_observed: false,
    };
    let hold = restarted.receipts.0.acquire().await.unwrap();
    let mut finish = Box::pin(output.complete(Some(&mut fallback)));
    assert!(futures_util::poll!(&mut finish).is_pending());
    assert!(!receiver.is_closed() && replay.pending());
    drop(hold);
    finish.await;
    assert!(receiver.is_closed() && !replay.pending());
}

/// AGY 共享 ToolReplay 首次冻结 safeguard_mode 后，多次 SSE 与 JSON 重放始终输出一致的 tool_use 安检结论。@return 无。
#[tokio::test]
async fn agy_tool_replay_freezes_safeguard_mode_across_streaming_and_json_replays() {
    use axum::body::to_bytes;
    let replay = Arc::new(ToolReplay::new(
        1,
        "req-agy-sg".into(),
        None,
        Instant::now() + Duration::from_secs(30),
        None,
        Arc::new(Semaphore::new(1024 * 1024)),
    ));
    replay.freeze_safeguard_mode(crate::service::gateway::AutoModeSafeguardMode::MockBlock);
    // 后续重复冻结不得覆盖首次冻结结果（防热更新漂移）。
    replay.freeze_safeguard_mode(crate::service::gateway::AutoModeSafeguardMode::MockAllow);
    replay.push(&json!({
        "candidates": [{
            "content": {
                "role": "model",
                "parts": [{
                    "functionCall": {
                        "id": "toolu_agy_1",
                        "name": "Bash",
                        "args": {"command": "ls"}
                    }
                }]
            },
            "finishReason": "STOP"
        }]
    }));
    replay.finish(Ok(()));

    // 1) 当前请求声明了 dangerous_tool_use：JSON 与 SSE 重放均遵循首次冻结的 MockBlock。
    let json_resp = replay_response(
        replay.clone(),
        false,
        ResponseProtocol::Messages,
        "gemini-2.5-pro",
        true,
    )
    .await
    .unwrap();
    let json_bytes = to_bytes(json_resp.into_body(), 64 * 1024).await.unwrap();
    let json_body: Value = serde_json::from_slice(&json_bytes).unwrap();
    assert_eq!(
        json_body["safeguard_results"][0]["status"]["tool_uses"]["toolu_agy_1"]["outcome"],
        "flagged"
    );

    let sse_resp = replay_response(
        replay.clone(),
        true,
        ResponseProtocol::Messages,
        "gemini-2.5-pro",
        true,
    )
    .await
    .unwrap();
    let sse_bytes = to_bytes(sse_resp.into_body(), 64 * 1024).await.unwrap();
    let sse_text = String::from_utf8(sse_bytes.to_vec()).unwrap();
    assert!(
        sse_text.contains("\"safeguard_results\"")
            && sse_text.contains("\"toolu_agy_1\"")
            && sse_text.contains("\"flagged\"")
    );

    // 2) 客户端切出 Auto Mode 重读同一生成（request_has_safeguard=false）：绝不误补 safeguard_results。
    let plain_json_resp = replay_response(
        replay.clone(),
        false,
        ResponseProtocol::Messages,
        "gemini-2.5-pro",
        false,
    )
    .await
    .unwrap();
    let plain_json_bytes = to_bytes(plain_json_resp.into_body(), 64 * 1024)
        .await
        .unwrap();
    let plain_json: Value = serde_json::from_slice(&plain_json_bytes).unwrap();
    assert!(plain_json.get("safeguard_results").is_none());

    let plain_sse_resp = replay_response(
        replay,
        true,
        ResponseProtocol::Messages,
        "gemini-2.5-pro",
        false,
    )
    .await
    .unwrap();
    let plain_sse_bytes = to_bytes(plain_sse_resp.into_body(), 64 * 1024)
        .await
        .unwrap();
    assert!(!String::from_utf8_lossy(&plain_sse_bytes).contains("safeguard_results"));
}

/// P0 A-01 实并发测试：蓝绿双网关共享同一 SQLite，蓝组正在执行显式会话纯文追问（phase="sending"）时，
/// 绿组收到相同历史重试，必须经 live-replay 核实蓝组活跃归属，严禁派生后继键二次派发；
/// 蓝组退出并清空 draining_gateway_url 后，绿组正常走崩溃恢复。@return 无。
#[tokio::test]
async fn cross_gateway_sending_receipt_prevents_double_send_until_draining_blue_exits() {
    use axum::Router;
    use axum::extract::Query;
    use axum::routing::get;
    use serde::Deserialize;
    use sqlx::any::{AnyPoolOptions, install_default_drivers};

    use crate::service::slot_lifecycle;
    use crate::store::db;

    install_default_drivers();
    let dir = std::env::temp_dir().join(format!("v3-a01-{}", uuid::Uuid::new_v4()));
    std::fs::create_dir_all(&dir).unwrap();
    let db_path = dir.join("gateway.sqlite");
    let _cleanup_dir = scopeguard::guard(dir.clone(), |path| {
        let _ = std::fs::remove_dir_all(path);
    });
    let dsn = format!("sqlite://{}?mode=rwc", db_path.display());
    let blue_pool = AnyPoolOptions::new()
        .max_connections(2)
        .connect(&dsn)
        .await
        .unwrap();
    db::migrate(&blue_pool, "sqlite").await.unwrap();
    let green_pool = AnyPoolOptions::new()
        .max_connections(2)
        .connect(&dsn)
        .await
        .unwrap();
    let blue = Arc::new(GeminiService::new(blue_pool));
    let green = Arc::new(GeminiService::new(green_pool));

    let token = ApiToken {
        id: 7,
        name: "synthetic".into(),
        token: "synthetic-a01".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let model = "gemini-synthetic";
    let session = "sess-a01-double-send";
    let text_body = json!({"contents":[
        {"role":"user","parts":[{"text":"合成旧问题"}]},
        {"role":"model","parts":[{"text":"合成旧回答"}]},
        {"role":"user","parts":[{"text":"跨网关重试防双发问题"}]},
    ]});
    let body_key = ReplayKey::new(token.id, model, &text_body)
        .unwrap()
        .digest();
    let key = BatchKey::text_history(token.id, model, session, &body_key);
    let mut receipt = Receipt::new(&key, 27, tool_scope(true, Some(session)), None, Vec::new());
    receipt.attempt = "blue-attempt-1".into();
    receipt.body = body_key.clone();
    receipt.phase = "sending".into();
    assert!(blue.receipts.insert(&key, &receipt).await.unwrap());

    // 在蓝组内存登记活跃 ToolReplay，并暴露真实 HTTP /admin/runtime/system-update/live-replay 端点。
    let blue_replay = Arc::new(ToolReplay::new(
        27,
        "req-blue-1".into(),
        Some(session.into()),
        Instant::now() + Duration::from_secs(30),
        None,
        Arc::new(Semaphore::new(1024 * 1024)),
    ));
    blue.registry()
        .replays
        .insert(key.exact.clone(), blue_replay.clone());

    let blue_probe = blue.clone();
    #[derive(Deserialize)]
    struct LiveQ {
        key: String,
    }
    let blue_app = Router::new().route(
        "/admin/runtime/system-update/live-replay",
        get(move |Query(q): Query<LiveQ>| {
            let svc = blue_probe.clone();
            async move {
                axum::Json(json!({
                    "key": q.key,
                    "state": svc.live_replay_state(&q.key),
                }))
            }
        }),
    );
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let blue_srv = tokio::spawn(async move {
        let _ = axum::serve(listener, blue_app).await;
    });

    slot_lifecycle::set_draining_gateway_url_for_test(Some(format!("http://{addr}")));
    let _reset = scopeguard::guard((), |_| {
        slot_lifecycle::clear_draining_gateway_url_override_for_test();
    });

    // 1. 蓝组仍在执行该 sending 回执：绿组在短截止内绝不可派生后继键，必须受控拒绝（物理发送次数 == 1）。
    let blocked = green
        .text_history_replay(
            &key,
            &body_key,
            &token,
            session,
            Instant::now() + Duration::from_millis(320),
        )
        .await;
    assert!(
        matches!(blocked, Err(AppError::ServiceUnavailable(ref msg)) if msg.contains("原控制槽仍在执行")),
        "蓝组仍活跃持有 sending 重放时，绿组绝不能派生后继键双发"
    );

    // 2. P0-02 真实回归：绿组等待期间蓝组正常将回执从 sending 推进至 success，绿组绝不能派生后继键二次物理发送！
    let blue_for_finish = blue.clone();
    let blue_replay_finish = blue_replay.clone();
    let key_exact_finish = key.exact.clone();
    let finish_task = tokio::spawn(async move {
        tokio::time::sleep(Duration::from_millis(120)).await;
        sqlx::query("UPDATE agy_tool_receipts SET phase='success' WHERE batch_key=?")
            .bind(&key_exact_finish)
            .execute(&blue_for_finish.receipts.0)
            .await
            .unwrap();
        blue_replay_finish.finish(Ok(()));
        blue_for_finish.registry().replays.remove(&key_exact_finish);
    });
    let after_blue_success = green
        .text_history_replay(
            &key,
            &body_key,
            &token,
            session,
            Instant::now() + Duration::from_secs(3),
        )
        .await;
    finish_task.await.unwrap();
    assert!(
        matches!(after_blue_success, Err(AppError::AgyToolReplayUnavailable)),
        "蓝组等待期内正常完成 sending->success 时，绿组严禁调用 history_after 二次派发"
    );
    // 2b. P0-02 连续重试回归：客户端对上述 503 再次提交相同历史（DB 仍为 success）时，仍必须拒绝且绝不派生后继键！
    let second_retry = green
        .text_history_replay(
            &key,
            &body_key,
            &token,
            session,
            Instant::now() + Duration::from_secs(3),
        )
        .await;
    assert!(
        matches!(second_retry, Err(AppError::AgyToolReplayUnavailable)),
        "客户端连续第二次重试同文历史时仍须保持跨请求防重，严禁物理双发"
    );

    // 3. 蓝组异常退出并清空 draining_gateway_url 后，对残留 sending 行恢复原有崩溃后继键路径。
    sqlx::query("UPDATE agy_tool_receipts SET phase='sending' WHERE batch_key=?")
        .bind(&key.exact)
        .execute(&blue.receipts.0)
        .await
        .unwrap();
    slot_lifecycle::set_draining_gateway_url_for_test(None);

    let recovered = green
        .text_history_replay(
            &key,
            &body_key,
            &token,
            session,
            Instant::now() + Duration::from_secs(3),
        )
        .await
        .unwrap();
    match recovered {
        Continuation::History(next_key, _, Some(next_receipt)) => {
            assert_eq!(next_key.exact, key.history_after("blue-attempt-1").exact);
            assert_eq!(next_receipt.source, "blue-attempt-1");
        }
        _ => panic!("蓝组退出后应按既有崩溃恢复路径生成后继键"),
    }

    blue_srv.abort();
}

/// 核对 `history_fork_detail` 准确覆盖 `edited_history`（工具结果裁剪/系统提醒变化/前缀增删/参数修改/热轮已释放）、
/// `foreign_history`、`orphaned` 与 `source_closed`，且序列化 JSON 绝不泄露任何正文或参数敏感词。@return 无。
#[tokio::test]
async fn history_fork_detail_records_sanitized_causes_without_leaking_content() {
    use sqlx::any::{AnyPoolOptions, install_default_drivers};

    use crate::store::{account_store::AccountStore, db};

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    sqlx::query(
        "INSERT INTO accounts(id,name,email,platform,token,device_id) VALUES(21,'diag-fork','diag@example.test','antigravity','','')",
    )
    .execute(&pool)
    .await
    .unwrap();
    let account = AccountStore::new(pool.clone(), "sqlite".into())
        .get_by_id(21)
        .await
        .unwrap();
    let service = Arc::new(GeminiService::new(pool));
    let token = ApiToken {
        id: 21,
        name: "diag-token".into(),
        token: "diag-token".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let model = "gemini-4-neon";
    let session = "sess-diag-fork";
    let deadline = Instant::now() + Duration::from_secs(10);

    let secret_tool_output = "SECRET_LONG_TOOL_OUTPUT_PAYLOAD_".repeat(8);
    let secret_reminder = "<system-reminder>\nSECRET_REMINDER_TOKEN_ALPHA\n</system-reminder>";
    let secret_arg = "SECRET_PATH_ARG_BETA";

    let prior_call = json!({"id": "call_prev", "name": "Read", "args": {"path": "a.rs"}});
    let prior_resp = json!({"id": "call_prev", "name": "Read", "response": {"result": secret_tool_output}});
    let cur_call = json!({"id": "call_cur", "name": "Bash", "args": {"command": secret_arg}});
    let cur_resp = json!({"id": "call_cur", "name": "Bash", "response": {"result": "done"}});

    let original_prefix = vec![
        json!({"role": "user", "parts": [{"text": "SECRET_USER_PROMPT_GAMMA"}, {"text": secret_reminder}]}),
        json!({"role": "model", "parts": [{"functionCall": prior_call}]}),
        json!({"role": "user", "parts": [{"functionResponse": prior_resp}]}),
    ];
    let make_body = |prefix: Vec<Value>, call: Value| {
        let mut contents = prefix;
        contents.push(json!({"role": "model", "parts": [{"functionCall": call}]}));
        contents.push(json!({"role": "user", "parts": [{"functionResponse": cur_resp.clone()}]}));
        json!({"contents": contents})
    };

    let seed_origin = |tag: &str, keep_hot_turn: bool, phase: &str, scope_name: &str| {
        let service = service.clone();
        let account = account.clone();
        let original_prefix = original_prefix.clone();
        let cur_call = cur_call.clone();
        let tag = tag.to_owned();
        let phase = phase.to_owned();
        let scope_name = scope_name.to_owned();
        async move {
            let call_id = format!("call_{tag}");
            let mut call_tagged = cur_call;
            call_tagged["id"] = json!(call_id.clone());
            let mut body_orig = make_body(original_prefix.clone(), call_tagged.clone());
            body_orig["contents"][4]["parts"][0]["functionResponse"]["id"] = json!(call_id.clone());
            let batch = ToolBatch::read(&body_orig).unwrap().unwrap();
            let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
            let source = Uuid::new_v4().to_string();
            let mut receipt = Receipt::new(
                &key,
                account.id,
                tool_scope(true, Some(&scope_name)),
                Some(&source),
                vec![None],
            );
            receipt.phase = phase.clone();
            receipt.source_closed = phase == "success";
            assert!(service.receipts.insert(&key, &receipt).await.unwrap());
            if keep_hot_turn {
                let (_, _, mut turn, _) = side_query_tool_turn_fixture().await;
                turn.token_id = token.id;
                turn.account = account;
                turn.model = RoutedModel {
                    requested: model.into(),
                    resolved: model.into(),
                };
                turn.contents = json!(batch.prefix());
                turn.calls = batch.calls.clone();
                turn.session_scope = Some(scope_name);
                turn.tui_revision = Some("c".repeat(64));
                service.registry().turns.insert(source, turn);
            }
            (call_id, call_tagged)
        }
    };

    let mut all_details = Vec::new();

    // 1. 前序工具结果被客户端截断 -> prefix_tool_result 且 old_len_bytes > new_len_bytes。
    let (id1, call1) = seed_origin("trunc", true, "waiting", session).await;
    let mut prefix1 = original_prefix.clone();
    prefix1[2]["parts"][0]["functionResponse"]["response"]["result"] = json!("short");
    let mut body1 = make_body(prefix1, call1);
    body1["contents"][4]["parts"][0]["functionResponse"]["id"] = json!(id1);
    let Some(Continuation::History(fork1, _, _)) = service
        .continuation(&token, model, &body1, &[], Some(session), ResponseProtocol::Messages, false, "req1", deadline, None)
        .await
        .unwrap()
    else {
        panic!("裁剪工具结果应触发 History fork");
    };
    let d1 = fork1.history_fork_detail.expect("应携带 history_fork_detail");
    assert_eq!(d1.trigger, "edited_history");
    assert_eq!(d1.mismatch_kind.as_deref(), Some("prefix_tool_result"));
    assert!(d1.old_len_bytes.unwrap() > d1.new_len_bytes.unwrap());
    all_details.push(d1);

    // 2. 系统提醒文本被原地修改 -> prefix_text 且 first_diff_is_reminder=true。
    let (id2, call2) = seed_origin("rem", true, "waiting", session).await;
    let mut prefix2 = original_prefix.clone();
    prefix2[0]["parts"][1]["text"] = json!("<system-reminder>\nCHANGED_REMINDER\n</system-reminder>");
    let mut body2 = make_body(prefix2, call2);
    body2["contents"][4]["parts"][0]["functionResponse"]["id"] = json!(id2);
    let Some(Continuation::History(fork2, _, _)) = service
        .continuation(&token, model, &body2, &[], Some(session), ResponseProtocol::Messages, false, "req2", deadline, None)
        .await
        .unwrap()
    else {
        panic!("修改系统提醒应触发 History fork");
    };
    let d2 = fork2.history_fork_detail.unwrap();
    assert_eq!(d2.trigger, "edited_history");
    assert_eq!(d2.mismatch_kind.as_deref(), Some("prefix_text"));
    assert_eq!(d2.first_diff_is_reminder, Some(true));
    assert_eq!(d2.first_diff_role.as_deref(), Some("user"));
    all_details.push(d2);

    // 3. 前缀轮次数量被删减 -> prefix_count。
    let (id3, call3) = seed_origin("cnt", true, "waiting", session).await;
    let prefix3 = vec![original_prefix[0].clone()];
    let mut body3 = make_body(prefix3, call3);
    body3["contents"][2]["parts"][0]["functionResponse"]["id"] = json!(id3);
    let Some(Continuation::History(fork3, _, _)) = service
        .continuation(&token, model, &body3, &[], Some(session), ResponseProtocol::Messages, false, "req3", deadline, None)
        .await
        .unwrap()
    else {
        panic!("删减前缀轮次应触发 History fork");
    };
    let d3 = fork3.history_fork_detail.unwrap();
    assert_eq!(d3.trigger, "edited_history");
    assert_eq!(d3.mismatch_kind.as_deref(), Some("prefix_count"));
    assert!(d3.old_prefix_len.unwrap() > d3.new_prefix_len.unwrap());
    all_details.push(d3);

    // 4. 工具调用参数值被改写 -> call_args。
    let (id4, mut call4) = seed_origin("args", true, "waiting", session).await;
    call4["args"]["command"] = json!("SECRET_MODIFIED_ARG_DELTA");
    let mut body4 = make_body(original_prefix.clone(), call4);
    body4["contents"][4]["parts"][0]["functionResponse"]["id"] = json!(id4);
    let Some(Continuation::History(fork4, _, _)) = service
        .continuation(&token, model, &body4, &[], Some(session), ResponseProtocol::Messages, false, "req4", deadline, None)
        .await
        .unwrap()
    else {
        panic!("改写工具参数应触发 History fork");
    };
    let d4 = fork4.history_fork_detail.unwrap();
    assert_eq!(d4.trigger, "edited_history");
    assert_eq!(d4.mismatch_kind.as_deref(), Some("call_args"));
    assert_eq!(d4.call_args_diff.as_deref(), Some("value_changed"));
    assert!(d4.old_len_bytes.is_some() && d4.new_len_bytes.is_some());
    all_details.push(d4);

    // 5. 内存热轮已释放时仅凭持久化回执键不匹配 -> receipt_key_only，未知字段留空。
    let (id5, call5) = seed_origin("evicted", false, "waiting", session).await;
    let mut prefix5 = original_prefix.clone();
    prefix5[0]["parts"][0]["text"] = json!("MODIFIED_AFTER_EVICT");
    let mut body5 = make_body(prefix5, call5);
    body5["contents"][4]["parts"][0]["functionResponse"]["id"] = json!(id5);
    let Some(Continuation::History(fork5, _, _)) = service
        .continuation(&token, model, &body5, &[], Some(session), ResponseProtocol::Messages, false, "req5", deadline, None)
        .await
        .unwrap()
    else {
        panic!("热轮释放后前缀变化应触发 History fork");
    };
    let d5 = fork5.history_fork_detail.unwrap();
    assert_eq!(d5.trigger, "edited_history");
    assert_eq!(d5.mismatch_kind.as_deref(), Some("receipt_key_only"));
    assert!(d5.first_diff_index.is_none());
    all_details.push(d5);

    // 6. 跨作用域压缩历史 -> foreign_history；orphaned 与已关闭成功回执 -> orphaned / source_closed。
    let (id6, call6) = seed_origin("foreign", false, "waiting", "other-session-scope").await;
    let mut body6 = make_body(vec![original_prefix[0].clone()], call6);
    body6["contents"][2]["parts"][0]["functionResponse"]["id"] = json!(id6);
    let Some(Continuation::History(fork6, _, _)) = service
        .continuation(&token, model, &body6, &[], Some(session), ResponseProtocol::Messages, false, "req6", deadline, None)
        .await
        .unwrap()
    else {
        panic!("跨作用域旧工具对压入新会话应触发 foreign_history");
    };
    let d6 = fork6.history_fork_detail.unwrap();
    assert_eq!(d6.trigger, "foreign_history");
    all_details.push(d6);

    let (id7, call7) = seed_origin("orph", false, "orphaned", session).await;
    let mut body7 = make_body(original_prefix.clone(), call7);
    body7["contents"][4]["parts"][0]["functionResponse"]["id"] = json!(id7);
    let Some(Continuation::History(fork7, _, _)) = service
        .continuation(&token, model, &body7, &[], Some(session), ResponseProtocol::Messages, false, "req7", deadline, None)
        .await
        .unwrap()
    else {
        panic!("orphaned 回执应触发 History fork");
    };
    let d7 = fork7.history_fork_detail.unwrap();
    assert_eq!(d7.trigger, "orphaned");
    all_details.push(d7);

    let (id8, call8) = seed_origin("closed", false, "success", session).await;
    let mut body8 = make_body(original_prefix.clone(), call8);
    body8["contents"][4]["parts"][0]["functionResponse"]["id"] = json!(id8);
    let Some(Continuation::History(fork8, _, _)) = service
        .continuation(&token, model, &body8, &[], Some(session), ResponseProtocol::Messages, false, "req8", deadline, None)
        .await
        .unwrap()
    else {
        panic!("已关闭且响应过期的成功回执应触发 source_closed fork");
    };
    let d8 = fork8.history_fork_detail.unwrap();
    assert_eq!(d8.trigger, "source_closed");
    all_details.push(d8);

    // 脱敏红线断言：序列化 JSON 严禁泄露任何测试正文、提醒内容或工具实参。
    let serialized = serde_json::to_string(&all_details).unwrap();
    for forbidden in [
        "SECRET_LONG_TOOL_OUTPUT_PAYLOAD_",
        "SECRET_REMINDER_TOKEN_ALPHA",
        "SECRET_PATH_ARG_BETA",
        "SECRET_USER_PROMPT_GAMMA",
        "SECRET_MODIFIED_ARG_DELTA",
        "CHANGED_REMINDER",
        "MODIFIED_AFTER_EVICT",
    ] {
        assert!(
            !serialized.contains(forbidden),
            "诊断字段绝不能泄露敏感内容: {forbidden}"
        );
    }
}
