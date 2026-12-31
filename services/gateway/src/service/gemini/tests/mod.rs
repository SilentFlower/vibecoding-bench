//! Gemini / AGY 服务单元测试模块聚合，外置原 `gemini.rs` 内联测试并共享父模块私有项。

use super::*;
use crate::service::agy_contract::AGY_CANDIDATE_SHA256;

mod stream_and_parking;
mod tool_continuation;
mod tool_continuation_extended;
mod history_and_replay;
mod side_query_and_search;
mod prompt_and_messages;
mod auto_disable_and_media;


/// 通过实际 HTTP 流核对停放请求与续轮归属。@param scenario 模拟的工具等待场景。@return 无。
async fn verify_tui_park(scenario: &str) {
    use crate::service::system_update::CutoverScope;
    use axum::{
        Router,
        extract::Path,
        routing::{get, post},
    };
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use tokio::net::TcpListener;
    use tokio::sync::Notify;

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
    let service = Arc::new(GeminiService::new(pool.clone()));

    let install = scenario == "install";
    let revision = "a".repeat(64);
    let session_uuid = Uuid::new_v4();
    let worker_uuid = Uuid::new_v4();
    let wrong_worker = Uuid::new_v4();
    let revision_srv = revision.clone();
    let parked = Arc::new(Notify::new());
    let cutover_service = service.clone();
    let tool_stream = {
        let event = parked.clone();
        move |Path((case, attempt, call_id)): Path<(String, String, String)>| {
            let revision = revision_srv.clone();
            let event = event.clone();
            async move {
                let envelope = |kind: &str| {
                    json!({
                        "type": kind,
                        "request_id": attempt,
                        "account_id": 18,
                        "backend": "agy_tui",
                        "protocol_version": 2,
                        "source_sha256": AGY_CANDIDATE_SHA256,
                        "adapter_revision": revision,
                        "credential_generation": 3,
                        "environment_id": "fixture-env",
                        "environment_generation": 6,
                    })
                };
                let frame = json!({
                    "candidates": [{
                        "content": {
                            "role": "model",
                            "parts": [{
                                "functionCall": {
                                    "id": call_id,
                                    "name": "Read",
                                    "args": {"path": "sample.txt"}
                                }
                            }]
                        }
                    }]
                });
                let encoded = STANDARD.encode(serde_json::to_vec(&frame).unwrap());
                let mut tool_frame = envelope("native_event");
                tool_frame["event"] = json!({
                    "type": "gemini_response",
                    "native_cascade_id": session_uuid.to_string(),
                    "worker_id": worker_uuid.to_string(),
                    "data": {"data_base64": encoded},
                });
                let mut completed = envelope("native_event");
                completed["event"] = json!({
                    "type": "completed",
                    "native_tool_pending": true,
                    "native_tui_tool_wait": true,
                    "native_tui_tool_can_park": true,
                    "native_cascade_id": session_uuid.to_string(),
                    "worker_id": worker_uuid.to_string(),
                    "tool_wait_expires_at_ms": runtime_transport::now_ms() + 300_000,
                });
                let mut finalized = envelope("job_finalized");
                finalized["status"] = json!("completed");
                match case.as_str() {
                    "authenticated" | "install" | "detached" => {
                        finalized["history_closed"] = json!({
                            "request_id": attempt,
                            "native_cascade_id": session_uuid.to_string(),
                            "worker_id": worker_uuid.to_string(),
                        });
                    }
                    "mismatched_worker" => {
                        finalized["history_closed"] = json!({
                            "request_id": attempt,
                            "native_cascade_id": session_uuid.to_string(),
                            "worker_id": wrong_worker.to_string(),
                        });
                    }
                    _ => {}
                }
                let (tx, rx) = mpsc::channel::<Result<Bytes, IoError>>(2);
                tokio::spawn(async move {
                    let frames = format!("{tool_frame}\n{completed}\n");
                    tx.send(Ok(frames.into())).await.unwrap();
                    // 在发送关闭证明前核对控制请求，避免监督器自行收口掩盖漏发或误发。
                    if matches!(case.as_str(), "install" | "detached") {
                        timeout_at(Instant::now() + Duration::from_secs(2), event.notified())
                            .await
                            .expect("应收到主动停放请求");
                    } else if matches!(case.as_str(), "reader" | "no_budget") {
                        let until = Instant::now() + Duration::from_millis(200);
                        assert!(timeout_at(until, event.notified()).await.is_err());
                    }
                    tx.send(Ok(format!("{finalized}\n").into())).await.unwrap();
                });
                Body::from_stream(ReceiverStream::new(rx))
            }
        }
    };
    let app = Router::new().route("/fixture/:case/:attempt/:call_id", get(tool_stream));
    let app = app.route(
        "/internal/agy/tools",
        post(move |Json(value): Json<Value>| {
            let parked = parked.clone();
            let cutover_service = cutover_service.clone();
            async move {
                assert_eq!(value["body"], json!({"tuiPark": true}));
                // 真实维护路由发布切换信号后立即清内存。关闭证明到达时内存归属可能已经消失。
                cutover_service.release_tools_for_cutover();
                parked.notify_one();
                Json(
                    json!({"finished":true,"request_id":value["request"]["request_id"],
                    "previous_request_id":value["previous_request_id"]}),
                )
            }
        }),
    );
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
    let session = "session-auto-park";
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
        expires_at: runtime_transport::now_ms() as i64 + 3_600_000,
        email: account.email.clone(),
    };

    // 正向验证：带认证 history_closed 的主动停放切为 History + parked_batch + TUI_PARKED_SCOPE。
    let request_id = "req-auto-park-ok";
    let cutover = install.then(|| {
        let (tx, rx) = watch::channel(None);
        let gateway = service.clone();
        tokio::spawn(async move {
            while !gateway.registry().turns.contains_key(request_id) {
                tokio::task::yield_now().await;
            }
            tx.send(Some(CutoverScope {
                epoch: Uuid::new_v4(),
                preserve_tui: false,
                cancel_tui_inference: true,
            }))
            .unwrap();
        });
        InferenceCutover::new(rx)
    });
    let attempt = Uuid::new_v4().to_string();
    let call_id = "call-auto-park-ok";
    let prefix = json!([{"role": "user", "parts": [{"text": "请读取 sample.txt"}]}]);
    let body = json!({"contents": prefix});
    let deadline = Instant::now() + Duration::from_secs(10);
    let admission = acquire_admission(&account_svc, &account, deadline)
        .await
        .unwrap();
    let upstream = client
        .get(format!("{endpoint}/fixture/{scenario}/{attempt}/{call_id}"))
        .send()
        .await
        .unwrap()
        .error_for_status()
        .unwrap();
    let keep_claim = matches!(scenario, "reader" | "no_budget");
    let detached = keep_claim || scenario == "detached";
    let (primary, receiver) = mpsc::channel(1);
    drop(receiver);
    let replay = Arc::new(ToolReplay::new(
        account.id,
        request_id.into(),
        None,
        deadline,
        None,
        service.replay_budget.clone(),
    ));
    // 只让活跃读者提前订阅，其余场景等工具轮完成后再从缓存读取。
    let reader = (scenario == "reader").then(|| replay.read());
    if scenario == "no_budget" {
        service
            .history_budget
            .forget_permits(service.history_budget.available_permits());
    }
    let mut output = GeminiOutput {
        primary: detached.then_some(primary),
        replay: detached.then(|| replay.clone()),
        protocol: ResponseProtocol::Messages,
        first_output_deadline: None,
        delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
        first_output_ready: false,
        terminal_observed: false,
    };
    drive(
        upstream,
        service.clone(),
        request_id,
        attempt,
        Utc::now(),
        None,
        None,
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
        AgyModelId::Number(36),
        AgySystemPromptPolicy::default(),
        false,
        false,
        account_svc.begin_agy_scheduling(None, model, false),
        None,
        ResponseProtocol::Messages,
        Some(session.into()),
        None,
        None,
        None,
        false,
        false,
        None,
        cutover,
        None,
        &mut output,
        stops::VisibleStops::new(&body).unwrap(),
    )
    .await
    .unwrap();

    let call = json!({"id": call_id, "name": "Read", "args": {"path": "sample.txt"}});
    if detached {
        let mut frames = Box::pin(reader.unwrap_or_else(|| replay.read()));
        assert_eq!(
            frames.next().await.unwrap().unwrap(),
            json!({"candidates": [{"content": {"role": "model", "parts": [{"functionCall": call}]}}]})
        );
        assert!(frames.next().await.is_none());
        if keep_claim {
            let registry = service.registry();
            let turn = &registry.turns[request_id];
            assert_eq!(turn.mode, AgyToolContinuationMode::Claim);
            assert!(turn._history_bytes.is_none());
            server.abort();
            return;
        }
    }
    let backfill = json!({
        "contents": [
            prefix[0],
            {"role": "model", "parts": [{"functionCall": call}]},
            {"role": "user", "parts": [{"functionResponse": {
                "id": call_id,
                "name": "Read",
                "response": {"result": "文件内容"}
            }}]}
        ]
    });
    let batch = ToolBatch::read(&backfill).unwrap().unwrap();
    let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
    let parked_scope = receipt_scope(TUI_PARKED_SCOPE, Some(session));
    if install {
        assert!(!service.registry().turns.contains_key(request_id));
    } else {
        let registry = service.registry();
        let turn = registry.turns.get(request_id).expect("停放工具轮应保留在内存中");
        assert_eq!(turn.mode, AgyToolContinuationMode::History);
        assert_eq!(turn.parked_batch.as_deref(), Some(key.exact.as_str()));
        assert!(turn.physical_closed);
        assert!(turn.retained);
        assert!(turn._history_bytes.is_some());
        assert!(
            turn.history_closed
                .as_ref()
                .is_some_and(|signal| *signal.borrow()),
            "持久化停放回执后应已唤醒关闭证明信号"
        );
    }
    let receipt = service.receipts.find(&key).await.unwrap().unwrap();
    assert_eq!(receipt.scope, parked_scope);
    assert_eq!(receipt.phase, "ready");
    assert!(receipt.source_closed);

    // 跨进程/重启场景（无内存轮）也可直接通过持久化 TUI_PARKED_SCOPE 回执走 History 接续。
    let restarted_gateway = Arc::new(GeminiService::new(pool.clone()));
    let Some(Continuation::History(_, _, Some(persisted))) = restarted_gateway
        .continuation(
            &token,
            model,
            &backfill,
            &[],
            Some(session),
            ResponseProtocol::Messages,
            false,
            "http-restarted-backfill",
            deadline,
            None,
        )
        .await
        .unwrap()
    else {
        panic!("无内存轮时应凭已落盘的停放回执进入 Continuation::History");
    };
    assert_eq!(persisted.scope, parked_scope);
    assert_eq!(persisted.phase, "ready");
    assert!(persisted.source_closed);
    if install {
        // 切换后的旧网关同样只能凭已落盘的交接证明恢复，不能领取旧代内存中的发送权。
        let next = service
            .continuation(
                &token,
                model,
                &backfill,
                &[],
                Some(session),
                ResponseProtocol::Messages,
                false,
                "post-install-backfill",
                deadline,
                None,
            )
            .await
            .unwrap();
        assert!(
            matches!(next, Some(Continuation::History(_, _, Some(ref receipt)))
            if receipt.scope == parked_scope && receipt.source_closed)
        );
        server.abort();
        return;
    }

    // 本机内存轮存在时，后续工具回填正常匹配并以 History 接续完成认领与发送前状态迁移。
    let Some(Continuation::Generate(_, admission, mut claim)) = service
        .continuation(
            &token,
            model,
            &backfill,
            &[],
            Some(session),
            ResponseProtocol::Messages,
            false,
            "http-local-backfill",
            deadline,
            None,
        )
        .await
        .unwrap()
    else {
        panic!("本机停放工具轮应命中 Continuation::Generate");
    };
    assert!(admission.is_none(), "已收口停放轮的旧准入许可应已归还");
    assert_eq!(claim.mode, AgyToolContinuationMode::History);
    assert_eq!(claim.receipt.scope, parked_scope);
    claim
        .finish(
            token.id,
            ResponseProtocol::Messages,
            &backfill,
            &[],
            deadline,
            false,
            false,
        )
        .await
        .unwrap();
    assert!(claim.used_history);
    assert_eq!(claim.receipt.scope, parked_scope);
    claim
        .begin_submission("attempt-auto-park-continued", deadline)
        .await
        .unwrap();
    let sending = service.receipts.find(&key).await.unwrap().unwrap();
    assert_eq!(sending.phase, "sending");
    assert_eq!(sending.scope, parked_scope);
    assert!(sending.source_closed);

    // 反向验证：缺失或未通过验签的 history_closed 不得误置 History / parked_batch / TUI_PARKED_SCOPE。
    let active_scope = tool_scope(true, Some(session));
    for (case, req_id, call_id, prompt_text) in [
        ("missing", "req-unauth-missing", "call-unauth-missing", "普通关闭无证明"),
        ("mismatched_worker", "req-unauth-worker", "call-unauth-worker", "伪造 worker 证明"),
    ] {
        let attempt = Uuid::new_v4().to_string();
        let neg_prefix = json!([{"role": "user", "parts": [{"text": prompt_text}]}]);
        let neg_body = json!({"contents": neg_prefix});
        let admission = acquire_admission(&account_svc, &account, deadline)
            .await
            .unwrap();
        let upstream = client
            .get(format!("{endpoint}/fixture/{case}/{attempt}/{call_id}"))
            .send()
            .await
            .unwrap()
            .error_for_status()
            .unwrap();
        let mut neg_output = GeminiOutput {
            primary: None,
            replay: None,
            protocol: ResponseProtocol::Messages,
            first_output_deadline: None,
            delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
            first_output_ready: false,
            terminal_observed: false,
        };
        drive(
            upstream,
            service.clone(),
            req_id,
            attempt,
            Utc::now(),
            None,
            None,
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
            neg_body.clone(),
            Vec::new(),
            None,
            deadline,
            admission,
            transport.clone(),
            account_svc.clone(),
            snapshot.clone(),
            None,
            AgyModelId::Number(36),
            AgySystemPromptPolicy::default(),
            false,
            false,
            account_svc.begin_agy_scheduling(None, model, false),
            None,
            ResponseProtocol::Messages,
            Some(session.into()),
            None,
            None,
            None,
            false,
            false,
            None,
            None,
            None,
            &mut neg_output,
            stops::VisibleStops::new(&neg_body).unwrap(),
        )
        .await
        .unwrap();

        let neg_call = json!({"id": call_id, "name": "Read", "args": {"path": "sample.txt"}});
        let neg_key = BatchKey::new(
            token.id,
            model,
            neg_prefix.as_array().unwrap(),
            &[neg_call],
        );
        {
            let registry = service.registry();
            let turn = registry.turns.get(req_id).expect("工具轮仍在注册表中");
            assert_eq!(turn.mode, AgyToolContinuationMode::Claim, "case {case}");
            assert!(turn.parked_batch.is_none(), "case {case}");
            assert!(turn.physical_closed, "case {case}");
        }
        let neg_receipt = service.receipts.find(&neg_key).await.unwrap().unwrap();
        assert_eq!(neg_receipt.scope, active_scope, "case {case} 不得误置 TUI_PARKED_SCOPE");
        assert!(!neg_receipt.scope.starts_with(TUI_PARKED_SCOPE), "case {case}");
        assert_eq!(neg_receipt.phase, "ready", "case {case}");
        assert!(neg_receipt.source_closed, "case {case}");
    }

    server.abort();
}

/// 构造等待回填的侧路测试工具轮。@return 服务、令牌、原轮和完整回填。
async fn side_query_tool_turn_fixture() -> (Arc<GeminiService>, ApiToken, ToolTurn, Value) {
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
    let deadline = Instant::now() + Duration::from_secs(30);
    let prefix = json!([{"role": "user", "parts": [{"text": "请读取资料"}]}]);
    let call = json!({"id": "fetch", "name": "WebFetch", "args": {}});
    let backfill = json!({"contents": [prefix[0],
        {"role": "model", "parts": [{"functionCall": call}]},
        {"role": "user", "parts": [{"functionResponse": {
            "id": "fetch", "name": "WebFetch", "response": {"result": "合成资料"},
        }}]},
    ]});
    let turn = ToolTurn {
        token_id: token.id,
        derived_session_id: None,
        account,
        model: RoutedModel {
            requested: model.into(),
            resolved: model.into(),
        },
        contents: prefix,
        runtime_contents: None,
        calls: vec![call],
        call_signatures: vec![None],
        strict_signatures: true,
        deadline,
        admission: None,
        transport: Arc::new(PreparedTransport::agy_tui_test_fixture(
            18,
            "http://127.0.0.1:9".into(),
            "fixture-env".into(),
            1,
            false,
        )),
        previous_request_id: "source-attempt".into(),
        tui_revision: Some("fixture-revision".into()),
        tui_snapshot: None,
        tui_credential_relay: false,
        tui_text_followup_system: None,
        client_args: true,
        call_arg_schemas: None,
        bash_cd_strip: false,
        system_prompt_policy: AgySystemPromptPolicy::default(),
        receipt_body: None,
        retained: false,
        claimed: false,
        cutover: None,
        search: None,
        configured_mode: AgyToolContinuationMode::Claim,
        mode: AgyToolContinuationMode::Claim,
        native_model: AgyModelId::Number(36),
        history_closed: None,
        pending_tool_bytes: 0,
        physical_closed: false,
        parked_batch: None,
        session_scope: None,
        base_session_scope: None,
        _history_bytes: None,
        unbudgeted_history: false,
    };
    (service, token, turn, backfill)
}

/// 建立持有真实账号许可的 WebSearch 工具轮。@return 会话服务、账号服务、令牌和原工具轮。
async fn websearch_tool_turn_fixture()
-> (Arc<GeminiService>, Arc<AccountService>, ApiToken, ToolTurn) {
    use chrono::Duration as ChronoDuration;

    use crate::model::account::AccountAuthType;
    use crate::store::{
        account_store::AccountStore, memory::MemoryStore, settings_store::SettingsStore,
    };

    let (service, token, mut turn, _) = side_query_tool_turn_fixture().await;
    let pool = service.receipts.0.clone();
    let store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
    turn.account.email = "websearch@example.test".into();
    turn.account.auth_type = AccountAuthType::Oauth;
    turn.account.access_token = "synthetic-at".into();
    turn.account.refresh_token = "synthetic-rt".into();
    turn.account.expires_at = Some(Utc::now() + ChronoDuration::hours(1));
    turn.account.usage_data = json!({"capabilities": {"model_mappings": {"gemini-synthetic": 36}}});
    store.create(&mut turn.account).await.unwrap();
    let account_svc = Arc::new(AccountService::new(
        store,
        Arc::new(MemoryStore::new()),
        Arc::new(SettingsStore::new(pool)),
    ));
    turn.admission = Some(
        acquire_admission(&account_svc, &turn.account, turn.deadline)
            .await
            .unwrap(),
    );
    // 错误地址由真实发送逻辑拒绝，以便核对公开入口的传输错误和重试。
    turn.transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
        turn.account.id,
        "invalid-sender-url".into(),
        "fixture-env".into(),
        1,
        false,
    ));
    turn.previous_request_id = Uuid::new_v4().to_string();
    turn.calls = vec![json!({"id":"search","name":"WebSearch","args":{"query":"合成查询"}})];
    turn.search = SearchTurn::new(&turn.calls);
    (service, account_svc, token, turn)
}
