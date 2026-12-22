//! 工具续接、提交边界与拒绝处理单元测试（后半）。

//! 工具续接、提交边界与拒绝处理相关单元测试。

use super::*;

/// 验证控制回执成功之后、领取发送权之前完成停放的批次只切换一次作用域。@return 无。
#[tokio::test]
async fn tui_auto_park_after_tools_finished_before_sending() {
    let (service, token, mut turn, body) = side_query_tool_turn_fixture().await;
    let session = Some("park-before-sending");
    let model = "gemini-synthetic";
    let batch = ToolBatch::read(&body).unwrap().unwrap();
    let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
    let active = tool_scope(true, session);
    let parked = receipt_scope(TUI_PARKED_SCOPE, session);
    let source = "source";
    let waiting = Receipt::new(
        &key,
        turn.account.id,
        active.clone(),
        Some(source),
        vec![None],
    );
    assert!(service.receipts.insert(&key, &waiting).await.unwrap());
    let (tx, rx) = watch::channel(false);
    turn.history_closed = Some(rx);
    turn.session_scope = session.map(str::to_owned);
    turn.receipt_body = Some(body.clone());
    turn.tui_snapshot = Some(AgyAccessSnapshot {
        account_id: turn.account.id,
        credential_generation: 1,
        access_token: "synthetic".into(),
        expires_at: runtime_transport::now_ms() as i64 + 600_000,
        email: turn.account.email.clone(),
    });
    let deadline = turn.deadline;
    service.registry().turns.insert(source.into(), turn);
    let Some(Continuation::Generate(_, _, mut claim)) = service
        .continuation(
            &token,
            model,
            &body,
            &[],
            session,
            ResponseProtocol::Messages,
            false,
            "http-owner",
            deadline,
            None,
        )
        .await
        .unwrap()
    else {
        panic!("应取得原工具轮");
    };
    claim
        .finish(
            token.id,
            ResponseProtocol::Messages,
            &body,
            &[],
            deadline,
            false,
            false,
        )
        .await
        .unwrap();
    assert!(!claim.used_history);
    service
        .registry()
        .turns
        .get_mut(source)
        .unwrap()
        .parked_batch = Some(key.exact.clone());
    assert!(
        service
            .receipts
            .source_parked(&key.exact, source, &active, &parked)
            .await
            .unwrap()
    );
    tx.send_replace(true);
    claim.begin_submission("attempt", deadline).await.unwrap();
    assert!(claim.used_history);
    let held = service.receipts.find(&key).await.unwrap().unwrap();
    assert_eq!(held.phase, "sending");
    assert_eq!(held.attempt, "http-owner");
    assert_eq!(held.scope, parked);
    assert!(held.source_closed);
    for duplicate in ["retry1", "retry2", "retry3"] {
        let Some(Continuation::Replay(replay)) = service
            .continuation(
                &token,
                model,
                &body,
                &[],
                session,
                ResponseProtocol::Messages,
                false,
                duplicate,
                deadline,
                None,
            )
            .await
            .unwrap()
        else {
            panic!("重复提交应共享本次响应");
        };
        assert!(Arc::ptr_eq(&claim.replay, &replay));
    }
}

/// 通过回环发送器验证工具回填和 Gemini 文本历史的发送前降级及在途防重。@return 无。
#[tokio::test]
async fn tui_tool_history_conflicts_resend_only_before_submission() {
    use axum::routing::{get, post};
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use std::sync::atomic::{AtomicUsize, Ordering};
    use tokio::net::TcpListener;

    use crate::store::{
        account_store::AccountStore, db, diagnostics_store::DiagnosticsStore, memory::MemoryStore,
        settings_store::SettingsStore,
    };

    fn envelope(id: &str, kind: &str) -> Value {
        json!({"type":kind,"request_id":id,"account_id":18,"backend":"agy_tui",
            "protocol_version":2,"source_sha256":AGY_CANDIDATE_SHA256,"adapter_revision":"a".repeat(64),
            "credential_generation":3,"environment_id":"fixture-env","environment_generation":6})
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
    let text_body = json!({"contents":[
        {"role":"user","parts":[{"text":"原问题"}]},
        {"role":"model","parts":[{"text":"原回答"}]},
        {"role":"user","parts":[{"text":"请继续"}]},
    ], "generationConfig":{"thinkingConfig":{"thinkingLevel":"HIGH"}}});
    let submit = {
        let submissions = submissions.clone();
        let text_body = text_body.clone();
        move |headers: HeaderMap, Json(input): Json<Value>| {
            let submissions = submissions.clone();
            let text_body = text_body.clone();
            async move {
                assert_eq!(input["tui_history_fork"], true);
                assert!(!headers.contains_key("x-v3-agy-tui-previous-attempt"));
                let model_part = &input["body"]["contents"][1]["parts"][0];
                if model_part.get("functionCall").is_some() {
                    assert_eq!(model_part["functionCall"]["args"]["path"], "  a\nb ");
                } else {
                    assert_eq!(input["body"], text_body);
                }
                submissions.fetch_add(1, Ordering::SeqCst);
                let id = input["request"]["request_id"].as_str().unwrap();
                let mut frame = envelope(id, "native_event");
                frame["event"] = json!({"type":"gemini_response","data":{"data_base64":STANDARD.encode(
                    br#"{"candidates":[{"content":{"parts":[{"text":"ok"}]},"finishReason":"STOP"}]}"#)}});
                let mut done = envelope(id, "native_event");
                done["event"] = json!({"type":"completed"});
                let mut finalized = envelope(id, "job_finalized");
                finalized["status"] = json!("completed");
                format!("{frame}\n{done}\n{finalized}\n")
            }
        }
    };
    let app = axum::Router::new()
        .route(
            "/fixture/:attempt/:code/:progress",
            get(
                async |Path((attempt, code, progress)): Path<(String, String, u8)>| {
                    let mut rejected = envelope(&attempt, "rejected");
                    if code == "agy_tui_session_uncertain" {
                        rejected["tui_history_fork_allowed"] = json!(true);
                    }
                    if code == "agy_tui_execution_failed" {
                        rejected["before_send"] = json!(true);
                        rejected["tui_diagnostic"] = json!({
                            "pre_write_stage":"attach_images", "attachment_expected":2, "attachment_observed":1
                        });
                    }
                    rejected["code"] = json!(code);
                    if progress == 0 {
                        return format!("{rejected}\n");
                    }
                    let mut accepted = envelope(&attempt, "native_event");
                    accepted["event"] = json!({"type":"request_accepted"});
                    rejected["before_send"] = json!(true);
                    format!("{accepted}\n{rejected}\n")
                },
            ),
        )
        .route(AgyOperation::Generate.path(), post(submit));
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
    let model = "gemini-synthetic";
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
    let snapshot = AgyAccessSnapshot {
        account_id: 18,
        credential_generation: 3,
        access_token: "synthetic-at".into(),
        expires_at: Utc::now().timestamp_millis() + 3600_000,
        email: account.email.clone(),
    };
    let codes = [
        "gemini_pending_history_mismatch",
        "gemini_pending_turn_mismatch",
        "gemini_pending_call_mismatch",
        "gemini_pending_results_mismatch",
        "agy_tui_history_cancelled",
        "agy_tui_system_reminder_history_mismatch",
        "agy_tui_history_mismatch",
        "agy_tui_history_unverified",
        "agy_tui_session_missing",
        "agy_tui_session_model_changed",
        "agy_tui_system_prompt_session_changed",
    ];
    let tools = codes
        .into_iter()
        .map(|code| (false, code, false, StatusCode::OK))
        .chain([
            (false, codes[0], true, StatusCode::CONFLICT),
            (
                false,
                "agy_tui_native_tool_mismatch",
                false,
                StatusCode::BAD_GATEWAY,
            ),
        ]);
    let text = [
        (true, "agy_tui_session_model_changed", false, StatusCode::OK),
        (true, "agy_tui_session_missing", false, StatusCode::OK),
        (true, "agy_tui_history_mismatch", false, StatusCode::OK),
        (true, "agy_tui_history_mismatch", true, StatusCode::CONFLICT),
        (
            true,
            "agy_tui_execution_failed",
            false,
            StatusCode::BAD_GATEWAY,
        ),
        (
            true,
            "agy_tui_session_uncertain",
            false,
            StatusCode::CONFLICT,
        ),
        (
            true,
            "unsupported_gemini_tool_mode",
            false,
            StatusCode::BAD_REQUEST,
        ),
        (
            true,
            "agy_tui_external_history_unsupported",
            false,
            StatusCode::SERVICE_UNAVAILABLE,
        ),
    ];
    for (index, (is_text, code, progressed, status)) in tools.chain(text).enumerate() {
        let protocol = if is_text || index % 2 == 0 {
            ResponseProtocol::Gemini
        } else {
            ResponseProtocol::Messages
        };
        let session = (is_text || matches!(protocol, ResponseProtocol::Messages))
            .then_some("fixture-session");
        let id = format!("call-{index}");
        let body = if is_text {
            text_body.clone()
        } else {
            json!({"contents":[{"role":"user","parts":[{"text":"原问题"}]},
                {"role":"model","parts":[{"functionCall":{"id":id,"name":"Read","args":{"path":"  a\nb "}}}]},
                {"role":"user","parts":[{"functionResponse":{"id":id,"name":"Read","response":{}}}]}]})
        };
        let deadline = Instant::now() + Duration::from_secs(5);
        let native = AgyModelId::Number(36);
        let attempt = Uuid::new_v4().to_string();
        let (key, mut claim) = if let Some(batch) = ToolBatch::read(&body).unwrap() {
            let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
            let Continuation::Generate(_, _, mut claim) = service
                .begin_history(
                    &key,
                    batch.body_key(token.id, model, &body).unwrap(),
                    None,
                    &token,
                    &account,
                    model,
                    &native,
                    protocol,
                    session,
                    &id,
                    deadline,
                    None,
                    &body,
                    &[],
                )
                .unwrap()
            else {
                panic!("本轮应持有首个发送权")
            };
            claim.begin_submission(&attempt, deadline).await.unwrap();
            (Some(key), Some(claim))
        } else {
            (None, None)
        };
        let admission = acquire_admission(&account_svc, &account, deadline)
            .await
            .unwrap();
        let mut output = GeminiOutput {
            primary: None,
            replay: claim.as_ref().map(|claim| claim.replay.clone()),
            protocol,
            first_output_deadline: None,
            delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
            first_output_ready: false,
            terminal_observed: false,
        };
        let upstream = client
            .get(format!(
                "{endpoint}/fixture/{attempt}/{code}/{}",
                u8::from(progressed)
            ))
            .send()
            .await
            .unwrap()
            .error_for_status()
            .unwrap();
        let scheduling = account_svc.begin_agy_scheduling(None, model, false);
        let before = submissions.load(Ordering::SeqCst);
        let trace = TraceContext::for_protocol(diagnostics_store.clone(), "antigravity", "gemini");
        let trace_id = CURRENT_TRACE
            .scope(trace.clone(), async {
                diagnostics::current_request_id().unwrap()
            })
            .await;
        let policy = AgySystemPromptPolicy::default();
        let observation = AgyAttemptTrace::begin(
            Some(&trace),
            &account,
            model,
            &native,
            transport.execution_location(),
            snapshot.credential_generation,
            &policy,
            &attempt,
            &body,
            false,
        );
        let result = drive(
            upstream,
            service.clone(),
            &id,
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
            body.clone(),
            Vec::new(),
            None,
            deadline,
            admission,
            transport.clone(),
            account_svc.clone(),
            snapshot.clone(),
            None,
            native,
            policy,
            false,
            false,
            scheduling,
            None,
            protocol,
            session.map(str::to_owned),
            None,
            None,
            None,
            false,
            false,
            None,
            None,
            claim.as_mut(),
            &mut output,
            stops::VisibleStops::new(&body).unwrap(),
        )
        .await;
        if status == StatusCode::OK {
            result.unwrap_or_else(|error| panic!("{code}: {error}"));
            assert_eq!(submissions.load(Ordering::SeqCst), before + 1);
            if let Some(key) = key {
                assert_eq!(
                    service.receipts.find(&key).await.unwrap().unwrap().phase,
                    "success"
                );
            }
        } else {
            let error = result.unwrap_err();
            if code == "agy_tui_execution_failed" {
                assert!(matches!(&error, AppError::AgyAttachmentStalled));
                assert_eq!(
                    messages::error_response(AppError::AgyAttachmentStalled).status(),
                    status
                );
            }
            assert_eq!(gemini_error_body(error).0, status, "{code}");
            assert_eq!(submissions.load(Ordering::SeqCst), before);
        }
        let expected_stage = match status {
            StatusCode::BAD_GATEWAY if code == "agy_tui_execution_failed" => "attach_images",
            StatusCode::BAD_REQUEST => "native_input",
            StatusCode::BAD_GATEWAY | StatusCode::SERVICE_UNAVAILABLE => "agy_runtime",
            _ => "agy_tui_session",
        };
        diagnostics_store.flush().await.unwrap();
        let detail = diagnostics_store.detail(&trace_id).await.unwrap();
        if status == StatusCode::OK {
            assert_eq!(detail.attempts[0].error_type.as_deref(), Some(code));
            let failed = detail.attempts[0].context.as_ref().unwrap();
            assert_eq!(failed.input_rejection_reason.as_deref(), Some(code));
            assert_eq!(failed.native_model_calls, Some(0));
            assert!(
                detail.attempts[1]
                    .context
                    .as_ref()
                    .unwrap()
                    .input_rejection_reason
                    .is_none()
            );
        }
        assert_eq!(
            detail.attempts[0].error_stage.as_deref(),
            Some(expected_stage),
            "{code}"
        );
    }
    // 空闲超回执 TTL（claim=None）且携带历史工具对与新追问时，原会话 .db 缺失也应自动 history_fork 自愈。
    let idle_missing_body = json!({"contents":[
        {"role":"user","parts":[{"text":"原问题"}]},
        {"role":"model","parts":[{"functionCall":{"id":"call-expired","name":"Read","args":{"path":"  a\nb "}}}]},
        {"role":"user","parts":[
            {"functionResponse":{"id":"call-expired","name":"Read","response":{}}},
            {"text":"继续任务"}
        ]}
    ]});
    let deadline = Instant::now() + Duration::from_secs(5);
    let native = AgyModelId::Number(36);
    let attempt = Uuid::new_v4().to_string();
    let admission = acquire_admission(&account_svc, &account, deadline)
        .await
        .unwrap();
    let mut output = GeminiOutput {
        primary: None,
        replay: None,
        protocol: ResponseProtocol::Messages,
        first_output_deadline: None,
        delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
        first_output_ready: false,
        terminal_observed: false,
    };
    let upstream = client
        .get(format!(
            "{endpoint}/fixture/{attempt}/agy_tui_session_missing/0"
        ))
        .send()
        .await
        .unwrap()
        .error_for_status()
        .unwrap();
    let scheduling = account_svc.begin_agy_scheduling(None, model, false);
    let before = submissions.load(Ordering::SeqCst);
    let trace = TraceContext::for_protocol(diagnostics_store.clone(), "antigravity", "messages");
    let policy = AgySystemPromptPolicy::default();
    let observation = AgyAttemptTrace::begin(
        Some(&trace),
        &account,
        model,
        &native,
        transport.execution_location(),
        snapshot.credential_generation,
        &policy,
        &attempt,
        &idle_missing_body,
        false,
    );
    drive(
        upstream,
        service.clone(),
        "idle-missing-req",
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
        idle_missing_body.clone(),
        Vec::new(),
        None,
        deadline,
        admission,
        transport.clone(),
        account_svc.clone(),
        snapshot.clone(),
        None,
        native,
        policy,
        false,
        false,
        scheduling,
        None,
        ResponseProtocol::Messages,
        Some("fixture-session".into()),
        None,
        None,
        None,
        true,
        false,
        None,
        None,
        None,
        &mut output,
        stops::VisibleStops::new(&idle_missing_body).unwrap(),
    )
    .await
    .unwrap();
    assert_eq!(submissions.load(Ordering::SeqCst), before + 1);
    server.abort();
}

/// 校验尾轮工具结果判定：历史已完结工具轮不阻断普通续问，尾轮工具结果与无模型轮孤立结果继续拦截。@return 无。
#[test]
fn has_trailing_tool_result_only_inspects_turns_after_last_model() {
    let historical_tools_then_text = json!({"contents": [
        {"role": "user", "parts": [{"text": "先查一下"}]},
        {"role": "model", "parts": [{"functionCall": {"id": "c1", "name": "Read", "args": {}}}]},
        {"role": "user", "parts": [{"functionResponse": {"id": "c1", "name": "Read", "response": {"ok": true}}}]},
        {"role": "model", "parts": [{"text": "已查完"}]},
        {"role": "user", "parts": [{"text": "继续下一步"}]}
    ]});
    assert!(has_tool_result(&historical_tools_then_text));
    assert!(!has_trailing_tool_result(&historical_tools_then_text));

    let trailing_tool = json!({"contents": [
        {"role": "user", "parts": [{"text": "先查一下"}]},
        {"role": "model", "parts": [{"functionCall": {"id": "c1", "name": "Read", "args": {}}}]},
        {"role": "user", "parts": [
            {"functionResponse": {"id": "c1", "name": "Read", "response": {"ok": true}}},
            {"text": "附言"}
        ]}
    ]});
    assert!(has_trailing_tool_result(&trailing_tool));

    let orphan_without_model = json!({"contents": [
        {"role": "user", "parts": [{"functionResponse": {"id": "c1", "name": "Read", "response": {}}}]},
        {"role": "user", "parts": [{"text": "继续"}]}
    ]});
    assert!(has_trailing_tool_result(&orphan_without_model));

    let pure_text = json!({"contents": [
        {"role": "user", "parts": [{"text": "原问题"}]},
        {"role": "model", "parts": [{"text": "原回答"}]},
        {"role": "user", "parts": [{"text": "继续"}]}
    ]});
    assert!(!has_trailing_tool_result(&pure_text));
}

/// 用公开 Messages 分片验证新问题、旧断流指令和工具回填的发送权归属。@return 无。
#[test]
fn messages_history_followup_accepts_images_and_preserves_tool_ownership() {
    let image = json!({"type":"image","source":{"type":"base64","media_type":"image/png","data":"aW1hZ2U="}});
    let text = json!({"type":"text","text":"继续"});
    let blank = json!({"type":"text","text":" "});
    let convert = |content: Value| {
        messages::convert_request(&json!({"messages":[
            {"role":"user","content":"上一问"},
            {"role":"assistant","content":"已完成"},
            {"role":"user","content":content}
        ]}))
        .unwrap()
    };
    for content in [
        json!([text]),
        json!([image]),
        json!([blank, image]),
        json!([text, image]),
        json!([{"type":"text","text":"<system-reminder>系统</system-reminder>"}]),
        json!([{"type":"text","text":format!("请解释这段提示“{CUT_OFF_REWRITE}”")}, image]),
        json!([image, text, image]),
    ] {
        let input = convert(content);
        assert!(input.user_followup);
        assert!(messages_history_followup(&input.body));
        assert!(ToolBatch::read(&input.body).unwrap().is_none());
    }
    for content in [
        json!([blank]),
        json!([image, {"type":"text","text":CUT_OFF_REWRITE}]),
        json!([{"type":"tool_result","tool_use_id":"missing","content":"结果"}, image]),
    ] {
        assert!(!messages_history_followup(&convert(content).body));
    }
    let with_result = messages::convert_request(&json!({"messages":[
        {"role":"user","content":"查询"},
        {"role":"assistant","content":[{"type":"tool_use","id":"c1","name":"Read","input":{}}]},
        {"role":"user","content":[{"type":"tool_result","tool_use_id":"c1","content":"结果"}]},
        {"role":"user","content":[image, text]}
    ]}))
    .unwrap();
    assert!(with_result.user_followup);
    assert!(ToolBatch::read(&with_result.body).unwrap().is_some());
    assert!(!messages_history_followup(&with_result.body));
}

/// 单独的空白、系统提醒不能遮蔽前面的真实追问，固定断流重写仍沿原尝试处理。@return 无。
#[test]
fn messages_history_followup_keeps_the_question_before_trailing_metadata() {
    let reminder = "<system-reminder>当前状态</system-reminder>";
    let image =
        json!({"type":"image","source":{"type":"base64","media_type":"image/png","data":"YQ=="}});
    for question in [
        json!("请继续"),
        json!([image]),
        json!([image, {"type":"text","text":"请解释"}]),
    ] {
        let input = messages::convert_request(&json!({"messages":[
            {"role":"user","content":"上一问"},{"role":"assistant","content":"已完成"},
            {"role":"user","content":question},{"role":"user","content":" "},
            {"role":"user","content":reminder}
        ]}))
        .unwrap();
        assert!(input.user_followup && messages_history_followup(&input.body));
        let wire = agy_model_body(
            input.body.clone(),
            &mut AgySystemPromptPolicy::default(),
            &input.system_context,
            true,
        )
        .unwrap();
        assert_eq!(wire["contents"].as_array().unwrap().len(), 3);
        let original: Vec<_> = input.body["contents"].as_array().unwrap()[2..]
            .iter()
            .flat_map(|row| row["parts"].as_array().unwrap())
            .collect();
        assert_eq!(wire["contents"][2]["parts"], json!(original));
        let mut pasted = input.body.clone();
        pasted["contents"].as_array_mut().unwrap().extend([
            json!({"role":"model","parts":[{"text":"已回答"}]}),
            json!({"role":"user","parts":[{"text":"下一问"}]}),
        ]);
        let next = agy_model_body(
            pasted,
            &mut AgySystemPromptPolicy::default(),
            &input.system_context,
            true,
        )
        .unwrap();
        assert_eq!(next["contents"].as_array().unwrap().len(), 5);
        assert_eq!(
            next["contents"].as_array().unwrap()[..3],
            wire["contents"].as_array().unwrap()[..]
        );
    }
    let initial = messages::convert_request(&json!({"system":"系统词","messages":[
        {"role":"user","content":" "},{"role":"user","content":"第一问"},
        {"role":"assistant","content":"回答"},{"role":"user","content":"下一问"}
    ]}))
    .unwrap();
    let mut policy = AgySystemPromptPolicy::default();
    policy.user_reminder_index = system_reminder_target(&initial.body);
    assert_eq!(policy.user_reminder_index, Some(1));
    for _ in 0..2 {
        let wire = agy_model_body(
            initial.body.clone(),
            &mut policy,
            &initial.system_context,
            true,
        )
        .unwrap();
        assert_eq!(policy.user_reminder_index, Some(0));
        assert_eq!(wire["contents"][0]["role"], "user");
    }
    for text in [" ", reminder, CUT_OFF_REWRITE] {
        let mut input = messages::convert_request(&json!({"messages":[
            {"role":"user","content":"上一问"},{"role":"assistant","content":"已完成"},
            {"role":"user","content":text},{"role":"user","content":reminder}
        ]}))
        .unwrap();
        assert_eq!(
            messages_history_followup(&input.body),
            text != CUT_OFF_REWRITE
        );
        if text == CUT_OFF_REWRITE {
            input.body["contents"][3]["parts"][0]["text"] = json!("请继续");
            assert!(!messages_history_followup(&input.body));
        }
    }
}

/// 验证含历史工具调用的 Gemini 普通续问与 Messages 图文缺失会话均可在发送前冲突时自动 history_fork 自愈，
/// 而进度后冲突与尾轮未配对工具结果继续按 409 拒绝。@return 无。
#[tokio::test]
async fn tui_gemini_historical_tool_followup_recovers_via_history_fork() {
    use axum::routing::{get, post};
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use std::sync::atomic::{AtomicUsize, Ordering};
    use tokio::net::TcpListener;

    use crate::store::{
        account_store::AccountStore, db, diagnostics_store::DiagnosticsStore, memory::MemoryStore,
        settings_store::SettingsStore,
    };

    fn envelope(id: &str, kind: &str) -> Value {
        json!({
            "type": kind,
            "request_id": id,
            "account_id": 18,
            "backend": "agy_tui",
            "protocol_version": 2,
            "source_sha256": AGY_CANDIDATE_SHA256,
            "adapter_revision": "a".repeat(64),
            "credential_generation": 3,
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
    let submit = {
        let submissions = submissions.clone();
        move |headers: HeaderMap, Json(input): Json<Value>| {
            let submissions = submissions.clone();
            async move {
                assert_eq!(input["tui_history_fork"], true);
                assert!(!headers.contains_key("x-v3-agy-tui-previous-attempt"));
                assert_eq!(input["body"]["contents"].as_array().unwrap().len(), 5);
                submissions.fetch_add(1, Ordering::SeqCst);
                let id = input["request"]["request_id"].as_str().unwrap();
                let mut frame = envelope(id, "native_event");
                frame["event"] = json!({"type":"gemini_response","data":{"data_base64":STANDARD.encode(
                    br#"{"candidates":[{"content":{"parts":[{"text":"ok"}]},"finishReason":"STOP"}]}"#)}});
                let mut done = envelope(id, "native_event");
                done["event"] = json!({"type":"completed"});
                let mut finalized = envelope(id, "job_finalized");
                finalized["status"] = json!("completed");
                format!("{frame}\n{done}\n{finalized}\n")
            }
        }
    };
    let app = axum::Router::new()
        .route(
            "/fixture/:attempt/:code/:progress",
            get(
                async |Path((attempt, code, progress)): Path<(String, String, u8)>| {
                    let mut rejected = envelope(&attempt, "rejected");
                    rejected["code"] = json!(code);
                    if progress == 0 {
                        return format!("{rejected}\n");
                    }
                    let mut accepted = envelope(&attempt, "native_event");
                    accepted["event"] = json!({"type": "request_accepted"});
                    let mut started = envelope(&attempt, "native_event");
                    started["event"] = json!({"type": "prompt_write"});
                    format!("{accepted}\n{started}\n{rejected}\n")
                },
            ),
        )
        .route(AgyOperation::Generate.path(), post(submit));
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
    let model = "gemini-synthetic";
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
    let snapshot = AgyAccessSnapshot {
        account_id: 18,
        credential_generation: 3,
        access_token: "synthetic-at".into(),
        expires_at: Utc::now().timestamp_millis() + 3600_000,
        email: account.email.clone(),
    };

    let gemini_historical_tools_body = json!({"contents": [
        {"role": "user", "parts": [{"text": "帮我查一下"}]},
        {"role": "model", "parts": [{"functionCall": {"id": "call-hist", "name": "Read", "args": {"path": "a.txt"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"id": "call-hist", "name": "Read", "response": {"ok": true}}}]},
        {"role": "model", "parts": [{"text": "查询完成"}]},
        {"role": "user", "parts": [{"text": "基于上面继续总结"}]}
    ]});
    let gemini_unpaired_trailing_body = json!({"contents": [
        {"role": "user", "parts": [{"text": "帮我查一下"}]},
        {"role": "model", "parts": [{"functionCall": {"id": "call-1", "name": "Read", "args": {}}}]},
        {"role": "user", "parts": [
            {"functionResponse": {"id": "call-other", "name": "Write", "response": {}}},
            {"text": "继续"}
        ]}
    ]});
    let messages_historical_tools_image_body = json!({"contents": [
        {"role": "user", "parts": [{"text": "帮我查一下"}]},
        {"role": "model", "parts": [{"functionCall": {"id": "call-msg", "name": "Read", "args": {}}}]},
        {"role": "user", "parts": [{"functionResponse": {"id": "call-msg", "name": "Read", "response": {"ok": true}}}]},
        {"role": "model", "parts": [{"text": "查询完成"}]},
        {"role": "user", "parts": [
            {"text": "看图继续"},
            {"inlineData": {"mimeType": "image/png", "data": "iVBORw0KGgo="}}
        ]}
    ]});

    let cases = [
        (
            "gemini-hist-tools-mismatch-recovers",
            ResponseProtocol::Gemini,
            gemini_historical_tools_body.clone(),
            "agy_tui_history_mismatch",
            0u8,
            StatusCode::OK,
            1usize,
        ),
        (
            "gemini-hist-tools-progressed-stays-409",
            ResponseProtocol::Gemini,
            gemini_historical_tools_body,
            "agy_tui_history_mismatch",
            1u8,
            StatusCode::CONFLICT,
            0usize,
        ),
        (
            "gemini-unpaired-trailing-tool-stays-409",
            ResponseProtocol::Gemini,
            gemini_unpaired_trailing_body,
            "agy_tui_history_mismatch",
            0u8,
            StatusCode::CONFLICT,
            0usize,
        ),
        (
            "messages-hist-tools-image-missing-recovers",
            ResponseProtocol::Messages,
            messages_historical_tools_image_body,
            "agy_tui_session_missing",
            0u8,
            StatusCode::OK,
            1usize,
        ),
    ];

    for (label, protocol, body, code, progress, expected_status, expected_delta) in cases {
        let deadline = Instant::now() + Duration::from_secs(5);
        let native = AgyModelId::Number(36);
        let attempt = Uuid::new_v4().to_string();
        let admission = acquire_admission(&account_svc, &account, deadline)
            .await
            .unwrap();
        let mut output = GeminiOutput {
            primary: None,
            replay: None,
            protocol,
            first_output_deadline: None,
            delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
            first_output_ready: false,
            terminal_observed: false,
        };
        let upstream = client
            .get(format!("{endpoint}/fixture/{attempt}/{code}/{progress}"))
            .send()
            .await
            .unwrap()
            .error_for_status()
            .unwrap();
        let scheduling = account_svc.begin_agy_scheduling(None, model, false);
        let before = submissions.load(Ordering::SeqCst);
        let trace = TraceContext::for_protocol(
            diagnostics_store.clone(),
            "antigravity",
            if matches!(protocol, ResponseProtocol::Gemini) {
                "gemini"
            } else {
                "messages"
            },
        );
        let policy = AgySystemPromptPolicy::default();
        let observation = AgyAttemptTrace::begin(
            Some(&trace),
            &account,
            model,
            &native,
            transport.execution_location(),
            snapshot.credential_generation,
            &policy,
            &attempt,
            &body,
            false,
        );
        let outcome = drive(
            upstream,
            service.clone(),
            label,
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
            body.clone(),
            Vec::new(),
            None,
            deadline,
            admission,
            transport.clone(),
            account_svc.clone(),
            snapshot.clone(),
            None,
            native,
            policy,
            false,
            false,
            scheduling,
            None,
            protocol,
            Some("fixture-session".into()),
            None,
            None,
            None,
            true,
            false,
            None,
            None,
            None,
            &mut output,
            stops::VisibleStops::new(&body).unwrap(),
        )
        .await;
        match outcome {
            Ok(()) => assert_eq!(expected_status, StatusCode::OK, "{label}"),
            Err(error) => assert_eq!(gemini_error_body(error).0, expected_status, "{label}"),
        }
        assert_eq!(
            submissions.load(Ordering::SeqCst),
            before + expected_delta,
            "{label}"
        );
    }
    server.abort();
}

/// 验证 `AwaySummary` / `Suggestion` 经由只读 `shadow_session` 向 AGY V2 发送器透传只读头，
/// 保持 `explicit_session=None` 且诊断完整记录 `shadow_fork=tail` / `shadow_clone_ms`，
/// 同时验证标题请求不携带会话身份。@return 无。
#[tokio::test]
async fn agy_away_summary_shadow_session_forwards_header_and_records_shadow_fork() {
    use axum::routing::post;
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use tokio::net::TcpListener;

    use crate::store::{
        account_store::AccountStore, db::migrate, diagnostics_store::DiagnosticsStore,
        memory::MemoryStore, settings_store::SettingsStore,
    };

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    migrate(&pool, "sqlite").await.unwrap();
    let store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
    let account_svc = Arc::new(AccountService::new(
        store.clone(),
        Arc::new(MemoryStore::new()),
        Arc::new(SettingsStore::new(pool.clone())),
    ));
    let service = Arc::new(GeminiService::new(pool.clone()));
    let diag_store = Arc::new(DiagnosticsStore::new(pool.clone()));
    let mut account: Account = serde_json::from_value(json!({
        "id": 0, "name": "agy-shadow-loopback", "email": "shadow-loopback@example.test",
        "platform": "antigravity", "status": "active", "device_id": "synthetic",
        "canonical_env": {}, "canonical_prompt_env": {}, "canonical_process": {},
        "concurrency": 4, "created_at": Utc::now(), "updated_at": Utc::now(),
        "agy_progress_prompt": "user_reminder", "agy_subagent_prompt": "user_reminder"
    }))
    .unwrap();
    store.create(&mut account).await.unwrap();
    let token = ApiToken {
        id: 77,
        name: "shadow-test".into(),
        token: "tok".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };

    let mut req_headers = HeaderMap::new();
    req_headers.insert(
        "x-session-id",
        "9601afe3-43fd-4e01-a735-c89b0d04ce2f".parse().unwrap(),
    );
    let main_session = RequestSession::agy_messages(token.id, &req_headers, &Value::Null);
    let expected_shadow_key = main_session.key().unwrap().to_owned();
    let away_session = main_session.without_binding_with_shadow();
    assert!(away_session.key().is_none());
    assert_eq!(
        agy_shadow_session_key(MessagesAuxiliary::AwaySummary, &away_session),
        Some(expected_shadow_key.as_str())
    );
    assert_eq!(
        agy_shadow_session_key(MessagesAuxiliary::Suggestion, &away_session),
        Some(expected_shadow_key.as_str())
    );
    assert_eq!(
        agy_shadow_session_key(MessagesAuxiliary::TextTitle, &away_session),
        None
    );
    assert_eq!(
        agy_shadow_session_key(MessagesAuxiliary::JsonTitle, &away_session),
        None
    );
    assert_eq!(
        agy_shadow_session_key(MessagesAuxiliary::SideQuery, &away_session),
        None
    );
    let title_session =
        RequestSession::agy_messages(token.id, &req_headers, &Value::Null).without_binding();
    assert_eq!(
        agy_shadow_session_key(MessagesAuxiliary::AwaySummary, &title_session),
        None
    );

    let captured_sessions: Arc<Mutex<Vec<(Option<String>, Option<String>)>>> =
        Arc::new(Mutex::new(Vec::new()));
    let revision = "a".repeat(64);
    let app = axum::Router::new().route(
        AgyOperation::Generate.path(),
        post({
            let captured_sessions = captured_sessions.clone();
            move |headers: HeaderMap, Json(input): Json<Value>| {
                let revision = revision.clone();
                let captured_sessions = captured_sessions.clone();
                async move {
                    assert!(!headers.contains_key("x-v3-agy-tui-session"));
                    let tui_session = headers
                        .get("x-v3-agy-tui-shadow-session")
                        .and_then(|v| v.to_str().ok())
                        .map(str::to_owned);
                    let msg_hist = headers
                        .get("x-v3-agy-messages-history")
                        .and_then(|v| v.to_str().ok())
                        .map(str::to_owned);
                    captured_sessions.lock().unwrap().push((tui_session, msg_hist));
                    let id = input["request"]["request_id"].as_str().unwrap();
                    let env = |kind: &str| {
                        json!({
                            "schema_version": 1,
                            "type": kind,
                            "request_id": id,
                            "account_id": input["request"]["account_id"],
                            "environment_id": input["request"]["environment_id"],
                            "environment_generation": input["request"]["generation"],
                            "backend": "agy_tui",
                            "protocol_version": 2,
                            "source_sha256": AGY_CANDIDATE_SHA256,
                            "adapter_revision": revision,
                            "credential_generation": input["credential_snapshot"]["credential_generation"],
                        })
                    };
                    // 只有本次尝试的策略回执通过后，网关才会交付实际模型帧。
                    let mut report = input["system_prompt_policy"].clone();
                    report["source"] = json!("cortex_native_default");
                    report["changed"] = json!(false);
                    report["system_codepoints"] = json!(0);
                    report["replaced_codepoints"] = json!(0);
                    report["rule_sha256"] = json!("a".repeat(64));
                    report["progress_prompt_applied"] = json!("off");
                    report["subagent_prompt_applied"] = json!("off");
                    let mut accepted = env("native_event");
                    accepted["event"] = json!({"type":"request_accepted","system_prompt_policy":report});
                    let mut frame = env("native_event");
                    frame["event"] = json!({"type":"gemini_response","data":{"data_base64":STANDARD.encode(
                        r#"{"candidates":[{"content":{"parts":[{"text":"简短离席回顾。"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":255562,"candidatesTokenCount":12,"cachedContentTokenCount":255462,"totalTokenCount":255574}}"#
                    )}});
                    let mut done = env("native_event");
                    done["event"] = json!({"type":"completed"});
                    let mut finalized = env("job_finalized");
                    finalized["status"] = json!("completed");
                    finalized["tui_diagnostic"] = json!({
                        "shadow_fork": "tail",
                        "shadow_clone_ms": 11,
                        "native_model_step_ms": 1200,
                        "native_output_ms": 1250,
                    });
                    format!("{accepted}\n{frame}\n{done}\n{finalized}\n")
                }
            }
        }),
    );
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!("http://{}", listener.local_addr().unwrap());
    let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    let transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
        account.id,
        endpoint,
        "fixture-env".into(),
        27,
        false,
    ));
    let snapshot = AgyAccessSnapshot {
        account_id: account.id,
        credential_generation: 119,
        access_token: "synthetic-at".into(),
        expires_at: runtime_transport::now_ms() as i64 + 600_000,
        email: account.email.clone(),
    };
    let body = json!({
        "contents": [
            {"role": "user", "parts": [{"text": "主会话旧问题"}]},
            {"role": "model", "parts": [{"text": "主会话已完成的详细答复内容超过十六字"}]},
            {"role": "user", "parts": [{"text": "The user stepped away and is coming back. Recap in under 40 words, 1-2 plain sentences, no markdown. Lead with the overall goal and current task, then the one next action. Skip root-cause narrative, fix internals, secondary to-dos, and em-dash tangents."}]},
        ]
    });
    let mut policy = AgySystemPromptPolicy::new(false);
    policy.use_native_defaults = true;
    policy.progress_prompt = agy_progress_prompt(
        true,
        MessagesAuxiliary::AwaySummary,
        account.agy_progress_prompt,
    );
    policy.subagent_prompt = agy_subagent_prompt(
        true,
        MessagesAuxiliary::AwaySummary,
        &req_headers,
        account.agy_subagent_prompt,
    );
    assert_eq!(policy.progress_prompt, Some(AgyProgressPrompt::Off));
    assert_eq!(policy.subagent_prompt, Some(AccountPromptPlacement::Off));

    let explicit_session: Option<String> = None;
    let shadow_session = transport
        .is_agy_tui()
        .then(|| agy_shadow_session_key(MessagesAuxiliary::AwaySummary, &away_session))
        .flatten()
        .map(str::to_owned);
    assert_eq!(
        shadow_session.as_deref(),
        Some(expected_shadow_key.as_str())
    );

    let deadline = Instant::now() + Duration::from_secs(10);
    let attempt_id = Uuid::new_v4().to_string();
    let native = AgyModelId::Number(37);
    let upstream = transport
        .send_agy(
            &attempt_id,
            token.id,
            snapshot.clone(),
            "gemini-4-neon-xhigh",
            native.clone(),
            body.clone(),
            policy.clone(),
            deadline,
            false,
            false,
            false,
            false,
            AgyOperation::Generate,
            agy_tui_client_session(explicit_session.as_deref(), shadow_session.as_deref()),
            None,
            true,
            true,
            false,
            false,
            false,
            None,
            None,
        )
        .await
        .unwrap();
    assert!(upstream.status().is_success());

    let trace = TraceContext::for_protocol(diag_store.clone(), "antigravity", "anthropic_messages");
    let trace_id = CURRENT_TRACE
        .scope(trace.clone(), async {
            diagnostics::current_request_id().unwrap()
        })
        .await;
    let observation = AgyAttemptTrace::begin(
        Some(&trace),
        &account,
        "gemini-4-neon",
        &native,
        transport.execution_location(),
        snapshot.credential_generation,
        &policy,
        &attempt_id,
        &body,
        true,
    );
    let (tx, mut rx) = mpsc::channel(8);
    let mut output = GeminiOutput {
        primary: Some(tx),
        replay: None,
        protocol: ResponseProtocol::Messages,
        first_output_deadline: Some(deadline),
        delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
        first_output_ready: false,
        terminal_observed: false,
    };
    let scheduling = account_svc.begin_agy_scheduling(None, "gemini-4-neon-xhigh", true);
    let admission = acquire_admission(&account_svc, &account, deadline)
        .await
        .unwrap();
    let drive_task = tokio::spawn(async move {
        let mut received_frames = 0usize;
        while rx.recv().await.is_some() {
            received_frames += 1;
        }
        received_frames
    });
    drive(
        upstream,
        service.clone(),
        &trace_id,
        attempt_id.clone(),
        Utc::now(),
        Some(trace),
        observation,
        true,
        false,
        false,
        None,
        token.id,
        account.clone(),
        RoutedModel {
            requested: "gemini-4-neon".into(),
            resolved: "gemini-4-neon-xhigh".into(),
        },
        body.clone(),
        Vec::new(),
        None,
        deadline,
        admission,
        transport.clone(),
        account_svc.clone(),
        snapshot.clone(),
        None,
        native.clone(),
        policy.clone(),
        false,
        false,
        scheduling,
        None,
        ResponseProtocol::Messages,
        explicit_session,
        shadow_session,
        None,
        None,
        false,
        false,
        None,
        None,
        None,
        &mut output,
        stops::VisibleStops::new(&body).unwrap(),
    )
    .await
    .unwrap();
    drop(output);
    assert!(drive_task.await.unwrap() > 0);

    // 验证 TextTitle 不带 x-v3-agy-tui-session
    let title_attempt = Uuid::new_v4().to_string();
    let title_resp = transport
        .send_agy(
            &title_attempt,
            token.id,
            snapshot,
            "gemini-4-neon-xhigh",
            native,
            body,
            policy,
            deadline,
            false,
            false,
            false,
            false,
            AgyOperation::Generate,
            agy_tui_client_session(
                None,
                agy_shadow_session_key(MessagesAuxiliary::TextTitle, &title_session),
            ),
            None,
            true,
            true,
            false,
            false,
            false,
            None,
            None,
        )
        .await
        .unwrap();
    assert!(title_resp.status().is_success());

    let seen = captured_sessions.lock().unwrap().clone();
    assert_eq!(seen.len(), 2);
    assert_eq!(seen[0], (Some(expected_shadow_key), Some("1".into())));
    assert_eq!(seen[1], (None, Some("1".into())));

    // 验证诊断尝试库持久化记录了 shadow_fork="tail" 与 shadow_clone_ms=11
    diag_store.flush().await.unwrap();
    let detail = diag_store.detail(&trace_id).await.unwrap();
    assert_eq!(detail.attempts.len(), 1);
    let attempt = detail.attempts[0].context.as_ref().unwrap();
    let usage = &attempt.usage.as_ref().unwrap().usage_metadata;
    assert_eq!(usage["cachedContentTokenCount"], 255462);
    assert_eq!(usage["promptTokenCount"], 255562);
    let agy_diag = attempt
        .agy_tui_diagnostic
        .as_ref()
        .expect("应记录 agy_tui_diagnostic");
    assert_eq!(agy_diag.shadow_fork.as_deref(), Some("tail"));
    assert_eq!(agy_diag.shadow_clone_ms, Some(11));

    server.abort();
}

/// 核对客户端工作目录提取覆盖 Claude Code、Codex 与常见 Agent 环境声明，拒绝普通用户引用，并受限于 V2 非辅助轮。@return 无。
#[test]
fn agy_tui_client_cwd_extracts_bounded_declarations_and_scopes_to_v2() {
    let tools = json!([{"functionDeclarations": [{"name": "Read", "parameters": {"type": "object"}}]}]);
    let cc_system = json!({
        "systemInstruction": {"parts": [{"text": "You are Claude Code.\n\n# Environment\nYou have been invoked in the following environment:\n - Primary working directory: /root/project/xhgj-ai-workorders\n - Is a git repository: true\n# Other\n"}]},
        "contents": [{"role": "user", "parts": [{"text": "帮我看下代码"}]}],
        "tools": tools,
    });
    assert_eq!(
        extract_client_cwd(&cc_system).as_deref(),
        Some("/root/project/xhgj-ai-workorders")
    );
    assert_eq!(
        agy_tui_client_cwd(true, true, &cc_system).as_deref(),
        Some("/root/project/xhgj-ai-workorders")
    );
    assert_eq!(agy_tui_client_cwd(false, true, &cc_system), None);
    assert_eq!(agy_tui_client_cwd(true, false, &cc_system), None);
    // 无工具编码问答若声明了真实工作目录，同样应纠偏容器路径；无目录声明的纯聊天返回 None。
    let mut no_tools = cc_system.clone();
    no_tools.as_object_mut().unwrap().remove("tools");
    assert_eq!(
        agy_tui_client_cwd(true, true, &no_tools).as_deref(),
        Some("/root/project/xhgj-ai-workorders")
    );
    let plain_chat = json!({"contents": [{"role": "user", "parts": [{"text": "你好"}]}]});
    assert_eq!(agy_tui_client_cwd(true, true, &plain_chat), None);

    // <env> 不含目录时不得短接跳过后面的 ## Environment；重复相同路径允许，冲突不同路径拒绝。
    let env_fallthrough = json!({
        "systemInstruction": {"parts": [{"text": "<env>\nOS: linux\n</env>\n## Environment\n- Current working directory: `/srv/app`\n* **Working directory**: /srv/app\n"}]},
        "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
    });
    assert_eq!(extract_client_cwd(&env_fallthrough).as_deref(), Some("/srv/app"));
    let conflicting_env = json!({
        "systemInstruction": {"parts": [{"text": "## Environment\n- Primary working directory: /srv/a\n- Working directory: /srv/b\n"}]},
        "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
    });
    assert_eq!(extract_client_cwd(&conflicting_env), None);

    // 受信任 systemInstruction 顶层直接声明 Current working directory 也能提取。
    let top_level_system = json!({
        "systemInstruction": {"parts": [{"text": "You are a coding assistant.\nCurrent working directory: C:\\Users\\开发\\repo\n"}]},
        "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
    });
    assert_eq!(
        extract_client_cwd(&top_level_system).as_deref(),
        Some(r"C:\Users\开发\repo")
    );

    let env_tag = json!({
        "systemInstruction": {"parts": [{"text": "Here is useful information:\n<env>\nWorking directory: C:\\Users\\开发\\repo\nPlatform: win32\n</env>"}]},
        "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
    });
    assert_eq!(
        extract_client_cwd(&env_tag).as_deref(),
        Some(r"C:\Users\开发\repo")
    );

    let user_reminder = json!({
        "contents": [{"role": "user", "parts": [
            {"text": "<system-reminder>\n# Environment\n- Primary working directory: /root/project/vibecoding-bench\n</system-reminder>"},
            {"text": "继续"}
        ]}],
    });
    assert_eq!(
        extract_client_cwd(&user_reminder).as_deref(),
        Some("/root/project/vibecoding-bench")
    );

    // Codex 多轮中途切目录在后续 user 消息追加 <environment_context>，倒序扫描取最新目录。
    let codex_switch = json!({
        "contents": [
            {"role": "user", "parts": [{"text": "<environment_context>\n  <cwd>/srv/workspace-a</cwd>\n</environment_context>"}]},
            {"role": "model", "parts": [{"text": "好的"}]},
            {"role": "user", "parts": [{"text": "<environment_context>\n  <cwd>/srv/workspace-b</cwd>\n</environment_context>"}, {"text": "切目录继续"}]}
        ],
    });
    assert_eq!(
        extract_client_cwd(&codex_switch).as_deref(),
        Some("/srv/workspace-b")
    );

    let quoted_user = json!({
        "contents": [{"role": "user", "parts": [
            {"text": "# Environment\n- Primary working directory: /fake/quoted"}
        ]}],
    });
    assert_eq!(extract_client_cwd(&quoted_user), None);

    // 反例 05a：首尾均为 <system-reminder> 但中间夹着用户引用的环境示例，必须拒绝。
    let sandwiched_user = json!({
        "contents": [{"role": "user", "parts": [
            {"text": "<system-reminder>A</system-reminder>\n# Environment\n- Primary working directory: /fake/sandwiched\n<system-reminder>B</system-reminder>"}
        ]}],
    });
    assert_eq!(extract_client_cwd(&sandwiched_user), None);

    // 反例 05b：systemInstruction.parts 把标题与路径拆在两个分片中，仍按换行合并语义提取。
    let split_system = json!({
        "systemInstruction": {"parts": [
            {"text": "You are Claude Code.\n# Environment"},
            {"text": " - Primary working directory: /root/project/split-repo"}
        ]},
        "contents": [{"role": "user", "parts": [{"text": "继续"}]}],
        "tools": tools,
    });
    assert_eq!(
        agy_tui_client_cwd(true, true, &split_system).as_deref(),
        Some("/root/project/split-repo")
    );

    // 停放恢复省略 tools 仍能正常提取目录交给监督器裁决。
    let parked_resume = json!({
        "systemInstruction": {"parts": [{"text": "# Environment\n- Primary working directory: /project/B"}]},
        "contents": [
            {"role": "user", "parts": [{"text": "读文件"}]},
            {"role": "model", "parts": [{"functionCall": {"id": "c1", "name": "Read", "args": {}}}]},
            {"role": "user", "parts": [{"functionResponse": {"id": "c1", "name": "Read", "response": {"ok": true}}}]}
        ],
    });
    assert_eq!(
        agy_tui_client_cwd(true, true, &parked_resume).as_deref(),
        Some("/project/B")
    );

    // 完整正向链路 Messages -> convert_request -> agy_tui_client_cwd -> omit_system_prompt -> 私有头编解码。
    let raw_messages = json!({
        "model": "gemini-4-neon",
        "system": [
            {"type": "text", "text": "You are Claude Code.\n# Environment"},
            {"type": "text", "text": " - Primary working directory: /root/project/xhgj-ai-workorders"}
        ],
        "messages": [{"role": "user", "content": "读取 workorder_sync/development.py"}],
        "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
    });
    let mut converted = messages::convert_request(&raw_messages).unwrap();
    let extracted = agy_tui_client_cwd(true, true, &converted.body).unwrap();
    assert_eq!(extracted, "/root/project/xhgj-ai-workorders");
    messages::omit_system_prompt(&mut converted.body, &converted.system_context).unwrap();
    assert!(converted.body.get("systemInstruction").is_none());
    let mut headers = HeaderMap::new();
    headers.insert(
        "x-v3-agy-tui-client-cwd",
        axum::http::HeaderValue::from_str(&runtime_transport::encode_agy_client_cwd(&extracted))
            .unwrap(),
    );
    assert_eq!(
        runtime_transport::decode_agy_client_cwd(&headers).as_deref(),
        Some("/root/project/xhgj-ai-workorders")
    );
}
