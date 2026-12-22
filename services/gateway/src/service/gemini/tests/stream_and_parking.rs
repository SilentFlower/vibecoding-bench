//! 流式输出、首次输出超时、历史闭包与停放相关单元测试。

use super::*;

#[test]
fn parallel_results_reserve_ids_and_follow_order_within_each_name() {
    let calls = [
        json!({"name": "List", "id": "list"}),
        json!({"name": "Read", "id": "first", "args": {"path": "a.txt"}}),
        json!({"name": "Read", "id": "second", "args": {"path": "b.txt"}}),
        json!({"name": "Read", "id": "third", "args": {"path": "c.txt"}}),
    ];
    let read = json!({"name": "Read", "response": {}});
    let list = json!({"name": "List", "response": {}});
    let first = json!({"name": "Read", "id": "first", "response": {}});
    let second = json!({"name": "second", "response": {}});
    assert_eq!(
        pair_tool_responses(&calls, &[&read, &read, &read, &list]),
        Some(vec![1, 2, 3, 0])
    );
    assert_eq!(
        pair_tool_responses(&calls, &[&read, &list, &second, &first]),
        Some(vec![3, 0, 2, 1])
    );
    let wrong_id = json!({"name": "Read", "id": "list", "response": {}});
    let unknown_id = json!({"name": "Read", "id": "unknown", "response": {}});
    for responses in [
        [&read, &read, &read, &read],
        [&read, &first, &first, &list],
        [&read, &read, &wrong_id, &list],
        [&read, &read, &unknown_id, &list],
    ] {
        assert_eq!(pair_tool_responses(&calls, &responses), None);
    }
    assert_eq!(pair_tool_responses(&calls, &[&read, &read, &list]), None);
}

#[tokio::test]
async fn usage_prefix_retains_http_error_until_the_first_deliverable_frame() {
    use axum::body::to_bytes;
    use futures_util::stream::iter;

    let deadline = Instant::now() + Duration::from_secs(2);
    let usage = json!({"usageMetadata":{"promptTokenCount":14,"cachedContentTokenCount":9}});
    let payload = json!({"candidates":[{"content":{"parts":[{"text":"合成结果"}]}}]});
    for protocol in [ResponseProtocol::Messages, ResponseProtocol::Gemini] {
        for streaming in [true, false] {
            let prefix = iter(vec![
                Ok(usage.clone()),
                Err(AppError::AgyControl(StatusCode::INTERNAL_SERVER_ERROR)),
            ]);
            assert!(matches!(
                gemini_response(prefix, deadline, None, streaming, protocol, "fixture").await,
                Err(AppError::AgyControl(StatusCode::INTERNAL_SERVER_ERROR))
            ));
            let terminator = iter(vec![
                Ok(json!({"candidates":[{"finishReason":"STOP"}]})),
                Err(AppError::AgyControl(StatusCode::INTERNAL_SERVER_ERROR)),
            ]);
            assert!(matches!(
                gemini_response(terminator, deadline, None, streaming, protocol, "fixture").await,
                Err(AppError::AgyControl(StatusCode::INTERNAL_SERVER_ERROR))
            ));
        }
    }
    let stream = iter(vec![
        Ok(usage),
        Ok(payload),
        Err(AppError::AgyControl(StatusCode::INTERNAL_SERVER_ERROR)),
    ]);
    let response = gemini_response(
        stream,
        deadline,
        None,
        true,
        ResponseProtocol::Messages,
        "fixture",
    )
    .await
    .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    let bytes = to_bytes(response.into_body(), 8192).await.unwrap();
    let body = String::from_utf8(bytes.to_vec()).unwrap();
    assert!(body.contains("\"cache_read_input_tokens\":9") && body.contains("合成结果"));
    assert!(body.contains("event: error") && !body.contains("event: message_stop"));
}

/// 首个工具可单独开流，等完整批次后才交付参数并结束。@return 无。
#[tokio::test]
async fn messages_tool_start_precedes_the_confirmed_batch() {
    use axum::body::to_bytes;
    use futures_util::stream::iter;
    use http_body_util::BodyExt;
    use std::str::from_utf8;

    let deadline = Instant::now() + Duration::from_secs(2);
    let (tx, rx) = mpsc::channel(4);
    let mut output = GeminiOutput {
        primary: Some(tx),
        replay: None,
        protocol: ResponseProtocol::Messages,
        first_output_deadline: Some(deadline),
        delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
        first_output_ready: false,
        terminal_observed: false,
    };
    let early = json!({(messages::TOOL_START):{"id":"first","name":"lookup"}});
    let complete = json!({"candidates":[{"content":{"parts":[
        {"functionCall":{"id":"first","name":"lookup","args":{"slot":1}}},
        {"functionCall":{"id":"second","name":"lookup","args":{"slot":2}}}
    ]},"finishReason":"STOP"}]});
    let usage = json!({"usageMetadata":{"promptTokenCount":14,"cachedContentTokenCount":9}});
    let whitespace = json!({"candidates":[{"content":{"parts":[{"text":" "}]}}]});
    assert!(!output.send(usage, deadline).await.unwrap());
    assert!(!output.send(whitespace, deadline).await.unwrap());
    assert_eq!(output.first_output_deadline, Some(deadline));
    assert!(!output.first_output_ready);
    assert!(output.send(early.clone(), deadline).await.unwrap());
    assert_eq!(output.first_output_deadline, None);
    assert!(output.first_output_ready);
    let response = gemini_response(
        ReceiverStream::new(rx),
        deadline,
        Some(deadline),
        true,
        ResponseProtocol::Messages,
        "fixture",
    )
    .await
    .unwrap();
    let mut body = response.into_body();
    let prefix = body.frame().await.unwrap().unwrap().into_data().unwrap();
    let prefix = from_utf8(&prefix).unwrap();
    assert!(prefix.contains("\"cache_read_input_tokens\":9"));
    assert!(prefix.contains("\"text\":\" \""));
    assert!(prefix.contains("\"index\":1,\"content_block\":{\"type\":\"tool_use\",\"id\":\"first\",\"name\":\"lookup\",\"input\":{}}"));
    assert!(!prefix.contains("input_json_delta"));
    assert!(!prefix.contains("message_stop"));

    assert!(!output.send(complete.clone(), deadline).await.unwrap());
    drop(output);
    let tail = to_bytes(body, 8192).await.unwrap();
    let events: Vec<Value> = from_utf8(&tail)
        .unwrap()
        .lines()
        .filter_map(|line| line.strip_prefix("data: "))
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    assert_eq!(events[0]["index"], 1);
    assert_eq!(events[0]["delta"]["partial_json"], r#"{"slot":1}"#);
    assert_eq!(events[1], json!({"type":"content_block_stop","index":1}));
    assert_eq!(events[2]["index"], 2);
    assert_eq!(events[2]["content_block"]["id"], "second");
    assert_eq!(events[3]["delta"]["partial_json"], r#"{"slot":2}"#);
    assert_eq!(events[4], json!({"type":"content_block_stop","index":2}));
    assert_eq!(events[5]["delta"]["stop_reason"], "tool_use");
    assert_eq!(events[6]["type"], "message_stop");

    // 同一结果可按其他格式重读。开始帧只供 Messages SSE 使用。
    for (streaming, protocol) in [
        (true, ResponseProtocol::Gemini),
        (false, ResponseProtocol::Gemini),
        (false, ResponseProtocol::Messages),
    ] {
        let frames = iter([Ok(early.clone()), Ok(complete.clone())]);
        let response = gemini_response(frames, deadline, None, streaming, protocol, "fixture")
            .await
            .unwrap();
        let bytes = to_bytes(response.into_body(), 8192).await.unwrap();
        let body = from_utf8(&bytes).unwrap();
        assert!(!body.contains(messages::TOOL_START));
        assert_eq!(body.matches("\"first\"").count(), 1);
        assert_eq!(body.matches("\"second\"").count(), 1);
    }
}

/// 已送达工具结果时 Messages 可开流，等待期间只交付 ping。@return 无。
#[tokio::test]
async fn messages_progress_opens_sse_without_a_model_output() {
    use axum::body::to_bytes;
    use futures_util::stream::iter;

    let deadline = Instant::now() + Duration::from_secs(1);
    let ping = json!({(messages::PROGRESS_PING):true});
    let usage = json!({"usageMetadata":{"promptTokenCount":5}});
    let result = gemini_response(
        iter([Ok(usage), Ok(ping.clone()), Err(agy_generation_timeout())]),
        deadline,
        Some(deadline),
        true,
        ResponseProtocol::Messages,
        "fixture",
    )
    .await
    .unwrap();
    let bytes = to_bytes(result.into_body(), 4096).await.unwrap();
    let wire = std::str::from_utf8(&bytes).unwrap();
    assert!(wire.starts_with("event: ping\ndata: {\"type\":\"ping\"}\n\n"));
    assert!(wire.contains("event: error"));
    assert!(!wire.contains("message_start") && !wire.contains("message_stop"));
    for (protocol, streaming) in [
        (ResponseProtocol::Gemini, true),
        (ResponseProtocol::Messages, false),
    ] {
        let result = gemini_response(
            iter([Ok(ping.clone()), Err(agy_generation_timeout())]),
            deadline,
            Some(deadline),
            streaming,
            protocol,
            "fixture",
        )
        .await;
        assert!(matches!(result, Err(AppError::ServiceUnavailable(_))));
    }
}

/// 开始块之后出现终止故障时结束流，并保留未完成块。@return 无。
#[tokio::test]
async fn messages_open_tool_requires_a_confirmed_batch() {
    use axum::body::to_bytes;
    use futures_util::stream::iter;
    use std::iter::once;
    use std::str::from_utf8;

    let early = json!({(messages::TOOL_START):{"id":"first","name":"lookup"}});
    for error in [None, Some(AppError::BadGateway("工具身份失配".into()))] {
        let frames = iter(once(Ok(early.clone())).chain(error.map(Err)));
        let response = gemini_response(
            frames,
            Instant::now() + Duration::from_secs(2),
            None,
            true,
            ResponseProtocol::Messages,
            "fixture",
        )
        .await
        .unwrap();
        let bytes = to_bytes(response.into_body(), 8192).await.unwrap();
        let body = from_utf8(&bytes).unwrap();
        assert!(body.contains("event: content_block_start"));
        assert!(body.contains("event: error"));
        assert!(!body.contains("event: content_block_stop"));
        assert!(!body.contains("event: message_stop"));
    }
}

#[tokio::test]
async fn first_output_timeout_distinguishes_usage_from_a_live_stream() {
    use axum::body::to_bytes;
    use futures_util::stream::{once, pending};

    let deadline = Instant::now() + Duration::from_secs(5);
    let usage = once(async { Ok(json!({"usageMetadata":{"promptTokenCount":14}})) });
    assert!(matches!(
        gemini_response(
            usage.chain(pending()),
            deadline,
            Some(Instant::now()),
            true,
            ResponseProtocol::Gemini,
            "fixture",
        )
        .await,
        Err(AppError::ServiceUnavailable(message)) if message == "AGY首帧等待超时"
    ));

    let first_output_deadline = Instant::now() + Duration::from_millis(50);
    let frames = once(async {
        Ok(json!({"candidates":[{"content":{"parts":[{"text":"先到的正文"}]}}]}))
    })
    .chain(once(async move {
        sleep_until(first_output_deadline).await;
        Ok(json!({"candidates":[{"content":{"parts":[{"text":"稍后的正文"}]},"finishReason":"STOP"}]}))
    }));
    let response = gemini_response(
        frames,
        deadline,
        Some(first_output_deadline),
        true,
        ResponseProtocol::Gemini,
        "fixture",
    )
    .await
    .unwrap();
    let bytes = to_bytes(response.into_body(), 8192).await.unwrap();
    let body = String::from_utf8(bytes.to_vec()).unwrap();
    assert!(body.contains("先到的正文") && body.contains("稍后的正文"));
}

#[tokio::test]
async fn history_closure_requires_the_original_worker_and_request() {
    let (signal, receiver) = watch::channel(false);
    let closure = HistoryClosure {
        signal,
        environment: ExecutionLocation {
            node_key: "local".into(),
            environment_id: "fixture-environment".into(),
            generation: 7,
            assignment_revision: None,
        },
        identity: HistoryCloseIdentity::Worker { generation: "fixture-worker".into(), request_seq: 1 },
    };
    let mut envelope = json!({"environment_id":"fixture-environment","environment_generation":7,
        "history_closed":{"request_id":"fixture-attempt","generation":"fixture-worker","request_seq":1}});
    assert!(closure.confirmed(&envelope, "fixture-attempt"));
    assert!(!closure.confirmed(&envelope, "foreign-attempt"));
    envelope["history_closed"]["request_seq"] = json!(2);
    assert!(!closure.confirmed(&envelope, "fixture-attempt"));
    drop(closure);
    assert!(
        !wait_for_history_closure(Some(receiver), Instant::now() + Duration::from_secs(1)).await
    );
    let (_signal, closed) = watch::channel(true);
    assert!(!wait_for_history_closure(Some(closed), Instant::now()).await);
}

#[test]
fn tui_park_closure_requires_the_completed_original_worker_and_revision() {
    let (signal, _) = watch::channel(false);
    let revision = "d".repeat(64);
    let worker = Uuid::new_v4();
    let session = Uuid::new_v4();
    let closure = HistoryClosure {
        signal,
        environment: ExecutionLocation {
            node_key: "local".into(), environment_id: "fixture-environment".into(), generation: 7,
            assignment_revision: None,
        },
        identity: HistoryCloseIdentity::Tui { revision: revision.clone(), session, worker, credential_generation: 5 },
    };
    let envelope = json!({"type":"job_finalized","backend":"agy_tui","protocol_version":2,
        "source_sha256":AGY_CANDIDATE_SHA256,"adapter_revision":revision,"status":"completed",
        "environment_id":"fixture-environment","environment_generation":7,"credential_generation":5,
        "history_closed":{"request_id":"fixture-attempt","native_cascade_id":session.to_string(),"worker_id":worker.to_string()}});
    assert!(closure.confirmed(&envelope, "fixture-attempt"));
    assert!(!closure.confirmed(&envelope, "wrong-attempt"));
    for (pointer, replacement) in [
        ("/environment_generation", json!(8)),
        ("/credential_generation", json!(6)),
        ("/adapter_revision", json!("e".repeat(64))),
        ("/history_closed/worker_id", json!(Uuid::new_v4().to_string())),
        ("/history_closed/native_cascade_id", json!(Uuid::new_v4().to_string())),
        ("/status", json!("cancelled")),
    ] {
        let mut wrong = envelope.clone();
        *wrong.pointer_mut(pointer).unwrap() = replacement;
        assert!(!closure.confirmed(&wrong, "fixture-attempt"));
    }
}

/// 核对需要启动侧路的工具在监督器给出停放许可时主动让位。@return 无。
#[test]
fn tui_webfetch_parks_with_the_supervisors_offer() {
    let offer = json!({"native_tui_tool_parkable": true});
    let webfetch = json!({"name": "WebFetch"});
    let bash = json!({"name": "Bash"});
    let calls = [bash.clone(), webfetch];
    assert!(tui_tool_parking_offered(&offer, &calls, false));
    assert!(!tui_tool_parking_offered(&json!({}), &calls, false));
    assert!(!tui_tool_parking_offered(&offer, &[bash], false));
    assert!(tui_tool_parking_offered(
        &offer,
        &[json!({"name": "Agent"})],
        false
    ));
    let handback = [json!({"name": "SubagentHandback"})];
    assert!(!tui_tool_parking_offered(&offer, &handback, false));
    assert!(tui_tool_parking_offered(&offer, &handback, true));
}

/// 核对启用受管刷新且取得有效新代次时，过期原快照不会触发停放强杀；缺新代次、未启用或带非热后缀仍按原逻辑停放。@return 无。
#[test]
fn tui_credential_relay_prevents_parking_when_valid_refresh_exists() {
    let now = 1_700_000_000_000_u64;
    let expired = AgyAccessSnapshot {
        account_id: 27,
        credential_generation: 84,
        access_token: "synthetic-old-token".into(),
        expires_at: (now - 1_000) as i64,
        email: "acct27@example.invalid".into(),
    };
    let valid = AgyAccessSnapshot {
        expires_at: (now + 600_000) as i64,
        ..expired.clone()
    };
    let malformed = AgyAccessSnapshot {
        access_token: "bad token\n".into(),
        ..expired.clone()
    };
    let zero_expiry = AgyAccessSnapshot {
        expires_at: 0,
        ..expired.clone()
    };

    // 过期原快照 + 原作业与通道均启用受管刷新 + 已取得有效新代次 -> 保持热续轮不停放。
    assert_eq!(
        should_park_tui_turn(&expired, now, true, true, true, false, false, false),
        (false, None)
    );
    // 同上但附带可热追问的纯文本后缀 -> 仍保持热续轮。
    assert_eq!(
        should_park_tui_turn(&expired, now, true, true, true, false, true, true),
        (false, None)
    );
    // 附带不可热追问的后缀 -> 仍须按后缀停放。
    assert_eq!(
        should_park_tui_turn(&expired, now, true, true, true, false, true, false),
        (true, Some("suffix"))
    );
    // 未取得新代次 / 原作业未声明 / 通道未协商 / 原快照结构损坏 -> 必须按过期停放。
    for (snapshot, tui_relay, transport_relay, relay_ready) in [
        (&expired, true, true, false),
        (&expired, false, true, true),
        (&expired, true, false, true),
        (&malformed, true, true, true),
        (&zero_expiry, true, true, true),
    ] {
        assert_eq!(
            should_park_tui_turn(
                snapshot,
                now,
                tui_relay,
                transport_relay,
                relay_ready,
                false,
                false,
                false,
            ),
            (true, Some("credential_expired"))
        );
    }
    // 原快照未过期且无后缀 -> 不停放。
    assert_eq!(
        should_park_tui_turn(&valid, now, false, false, false, false, false, false),
        (false, None)
    );
}

/// 核对准备阶段在原快照过期时强制要求同账号未过期且代次不回退的受管刷新中继快照。@return 无。
#[test]
fn tui_hot_snapshot_pair_requires_valid_relay_for_expired_original() {
    let now = 1_700_000_000_000_u64;
    let expired = AgyAccessSnapshot {
        account_id: 27,
        credential_generation: 84,
        access_token: "synthetic-old-token".into(),
        expires_at: (now - 1_000) as i64,
        email: "acct27@example.invalid".into(),
    };
    let fresh_next = AgyAccessSnapshot {
        account_id: 27,
        credential_generation: 85,
        access_token: "synthetic-new-token".into(),
        expires_at: (now + 3_000_000) as i64,
        email: "acct27@example.invalid".into(),
    };
    let fresh_same_gen = AgyAccessSnapshot {
        credential_generation: 84,
        ..fresh_next.clone()
    };
    let expired_relay = AgyAccessSnapshot {
        expires_at: now as i64,
        ..fresh_next.clone()
    };
    let wrong_account = AgyAccessSnapshot {
        account_id: 28,
        ..fresh_next.clone()
    };
    let older_gen = AgyAccessSnapshot {
        credential_generation: 83,
        ..fresh_next.clone()
    };
    let malformed_original = AgyAccessSnapshot {
        access_token: String::new(),
        ..expired.clone()
    };

    assert!(validate_hot_tui_snapshot_pair(&fresh_next, false, None, 27, now).is_ok());
    assert!(validate_hot_tui_snapshot_pair(&expired, true, Some(&fresh_next), 27, now).is_ok());
    assert!(validate_hot_tui_snapshot_pair(&expired, true, Some(&fresh_same_gen), 27, now).is_ok());

    for (orig, uses_relay, relay) in [
        (&expired, false, Some(&fresh_next)),
        (&expired, true, None),
        (&expired, true, Some(&expired_relay)),
        (&expired, true, Some(&wrong_account)),
        (&expired, true, Some(&older_gen)),
        (&malformed_original, true, Some(&fresh_next)),
    ] {
        assert!(validate_hot_tui_snapshot_pair(orig, uses_relay, relay, 27, now).is_err());
    }
}

/// 核对过期原快照在无有效受管刷新新代次时，`ContinuationClaim::finish` 仍发送 `{"tuiPark":true}` 并切换历史接续。@return 无。
#[tokio::test]
async fn tui_finish_parks_expired_snapshot_when_relay_unavailable() {
    use axum::{Router, extract::Json, routing::post};
    use std::sync::Mutex;
    use tokio::net::TcpListener;

    let (service, token, mut turn, backfill) = side_query_tool_turn_fixture().await;
    let recorded = Arc::new(Mutex::new(Vec::<Value>::new()));
    let captured = recorded.clone();
    let (closed_tx, closed_rx) = watch::channel(false);
    let closed_signal = Arc::new(closed_tx);
    let app = Router::new().route(
        "/internal/agy/tools",
        post(move |Json(payload): Json<Value>| {
            let captured = captured.clone();
            let closed_signal = closed_signal.clone();
            async move {
                captured.lock().unwrap().push(payload.clone());
                if payload["body"] == json!({"tuiPark": true}) {
                    let _ = closed_signal.send(true);
                }
                let line = json!({
                    "type": "tools_finished",
                    "request_id": payload["request"]["request_id"],
                    "account_id": payload["request"]["account_id"],
                    "previous_request_id": payload["previous_request_id"],
                });
                format!("{line}\n")
            }
        }),
    );
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!("http://{}", listener.local_addr().unwrap());
    let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });

    let session = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2";
    let expired = AgyAccessSnapshot {
        account_id: turn.account.id,
        credential_generation: 84,
        access_token: "synthetic-expired-token".into(),
        expires_at: runtime_transport::now_ms() as i64 - 5_000,
        email: turn.account.email.clone(),
    };
    turn.transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
        turn.account.id,
        endpoint,
        "fixture-env".into(),
        1,
        true,
    ));
    turn.tui_snapshot = Some(expired);
    turn.tui_credential_relay = true;
    turn.history_closed = Some(closed_rx);
    turn.session_scope = Some(session.into());
    let batch = ToolBatch::read(&backfill).unwrap().unwrap();
    let key = BatchKey::new(token.id, "gemini-synthetic", batch.prefix(), &batch.calls);
    let pending = Receipt::new(
        &key,
        turn.account.id,
        tool_scope(true, Some(session)),
        Some("source-expired"),
        vec![None],
    );
    assert!(service.receipts.insert(&key, &pending).await.unwrap());
    service.registry().turns.insert("source-expired".into(), turn);

    let deadline = Instant::now() + Duration::from_secs(5);
    let Some(Continuation::Generate(_, _, mut claim)) = service
        .continuation(
            &token,
            "gemini-synthetic",
            &backfill,
            &[],
            Some(session),
            ResponseProtocol::Messages,
            false,
            "http-expired-park",
            deadline,
            None,
        )
        .await
        .unwrap()
    else {
        panic!("应命中原工具轮热续轮认领");
    };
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
    assert!(claim.receipt.scope.starts_with(TUI_PARKED_SCOPE));
    let payloads = recorded.lock().unwrap();
    assert!(
        payloads.iter().any(|item| item["body"] == json!({"tuiPark": true})),
        "无有效中继新代次时必须发送停放指令"
    );
    server.abort();
}

/// 核对监督器在 `Claim` 热等期间主动发送带认证 `history_closed` 的 `job_finalized(status="completed")` 时，
/// `drive()` 自动将工具轮切为 `History`、置位 `parked_batch` 并将 SQLite 回执原子更新为 `TUI_PARKED_SCOPE + ready + source_closed=1`，
/// 且后续工具回填正常按 `History` 接续；无认证 `history_closed` 时不得误置 `TUI_PARKED_SCOPE`。@param 无。@return 无。
#[tokio::test]
async fn tui_drive_supervisor_auto_park_switches_claim_turn_to_parked_history() {
    verify_tui_park("authenticated").await;
}

/// 安装时已交付的工具先申请停放，重启后按原批次领取。@param 无。@return 无。
#[tokio::test]
async fn tui_drive_install_parks_published_tool_and_recovers_after_restart() {
    verify_tui_park("install").await;
}

/// 首读断开且无人重读时应主动停放，之后仍可重读完整工具帧。@param 无。@return 无。
#[tokio::test]
async fn tui_park_detached_replay_preserves_tool_frame() {
    verify_tui_park("detached").await;
}

/// 活跃重读者仍需要热续轮，首读断开时应保留原认领。@param 无。@return 无。
#[tokio::test]
async fn tui_park_detached_replay_with_reader_keeps_claim() {
    verify_tui_park("reader").await;
}

/// 历史容量耗尽时应继续交付并保留热续轮。@param 无。@return 无。
#[tokio::test]
async fn tui_park_detached_replay_without_history_budget_keeps_claim() {
    verify_tui_park("no_budget").await;
}

/// 核对 `ContinuationClaim::finish()` 在 `Claim` 模式下遭遇临界竞态（`finish_agy_tools` 返回
/// `AgyToolTurnFailed` 或 `ServiceUnavailable`）且并发 `history_closed` 停放证明就绪时，
/// 自动切为 `History`、`used_history = true` 与 `TUI_PARKED_SCOPE` 并成功返回 `Ok(())`；
/// 若未收到停放证明信号，则继续返回原错误。@return 无。
#[tokio::test]
async fn tui_finish_claim_race_falls_back_to_parked_history_on_closure() {
    use axum::{
        Router,
        extract::Json,
        http::{HeaderMap, HeaderValue},
        routing::post,
    };
    use std::sync::Mutex;
    use tokio::net::TcpListener;

    let session = "b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3";
    let active_scope = tool_scope(true, Some(session));
    let parked_scope = receipt_scope(TUI_PARKED_SCOPE, Some(session));

    // 正向竞态 1 & 2：分别模拟 AgyToolTurnFailed 与 ServiceUnavailable 下并发停放信号就绪。
    for (label, finalization_failed) in [("tool_turn_failed", true), ("service_unavailable", false)]
    {
        let (service, token, mut turn, backfill) = side_query_tool_turn_fixture().await;
        let batch = ToolBatch::read(&backfill).unwrap().unwrap();
        let key = BatchKey::new(token.id, "gemini-synthetic", batch.prefix(), &batch.calls);
        let source = format!("source-race-{label}");
        let pending = Receipt::new(
            &key,
            turn.account.id,
            active_scope.clone(),
            Some(&source),
            vec![None],
        );
        assert!(service.receipts.insert(&key, &pending).await.unwrap());

        let (closed_tx, closed_rx) = watch::channel(false);
        let closed_slot = Arc::new(Mutex::new(Some(closed_tx)));
        let receipts_for_srv = service.receipts.clone();
        let batch_key_srv = key.exact.clone();
        let source_srv = source.clone();
        let active_srv = active_scope.clone();
        let parked_srv = parked_scope.clone();
        let app = Router::new().route(
            "/internal/agy/tools",
            post(move |Json(_payload): Json<Value>| {
                let closed_slot = closed_slot.clone();
                let receipts_for_srv = receipts_for_srv.clone();
                let batch_key_srv = batch_key_srv.clone();
                let source_srv = source_srv.clone();
                let active_srv = active_srv.clone();
                let parked_srv = parked_srv.clone();
                async move {
                    // 模拟原流在 150s 临界刚刚并发完成 source_parked 落盘并发送停放证明信号。
                    tokio::spawn(async move {
                        tokio::time::sleep(Duration::from_millis(15)).await;
                        let parked = receipts_for_srv
                            .source_parked(&batch_key_srv, &source_srv, &active_srv, &parked_srv)
                            .await
                            .unwrap();
                        assert!(parked);
                        if let Some(tx) = closed_slot.lock().unwrap().take() {
                            tx.send_replace(true);
                        }
                    });
                    let mut headers = HeaderMap::new();
                    if finalization_failed {
                        headers.insert(
                            "x-flower2api-agy-finalization-failed",
                            HeaderValue::from_static("1"),
                        );
                        (StatusCode::BAD_GATEWAY, headers, "parked")
                    } else {
                        (StatusCode::SERVICE_UNAVAILABLE, headers, "closing")
                    }
                }
            }),
        );
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let endpoint = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });

        let valid_snapshot = AgyAccessSnapshot {
            account_id: turn.account.id,
            credential_generation: 84,
            access_token: "synthetic-valid-token".into(),
            expires_at: runtime_transport::now_ms() as i64 + 3_600_000,
            email: turn.account.email.clone(),
        };
        turn.transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
            turn.account.id,
            endpoint,
            "fixture-env".into(),
            1,
            false,
        ));
        turn.mode = AgyToolContinuationMode::Claim;
        turn.tui_snapshot = Some(valid_snapshot);
        turn.history_closed = Some(closed_rx);
        turn.session_scope = Some(session.into());
        service.registry().turns.insert(source.clone(), turn);

        let deadline = Instant::now() + Duration::from_secs(5);
        let Some(Continuation::Generate(_, _, mut claim)) = service
            .continuation(
                &token,
                "gemini-synthetic",
                &backfill,
                &[],
                Some(session),
                ResponseProtocol::Messages,
                false,
                &format!("http-race-{label}"),
                deadline,
                None,
            )
            .await
            .unwrap()
        else {
            panic!("case {label}: 应命中热续轮认领");
        };
        assert_eq!(claim.mode, AgyToolContinuationMode::Claim);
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
        assert!(claim.used_history, "case {label}: 应自动切走历史接续");
        assert_eq!(claim.mode, AgyToolContinuationMode::History, "case {label}");
        assert_eq!(claim.receipt.scope, parked_scope, "case {label}");

        // 验证同请求随后的 begin_submission 可与已落盘的 TUI_PARKED_SCOPE 回执原子衔接。
        claim
            .begin_submission(&format!("attempt-race-{label}"), deadline)
            .await
            .unwrap();
        let sending = service.receipts.find(&key).await.unwrap().unwrap();
        assert_eq!(sending.phase, "sending", "case {label}");
        assert_eq!(sending.scope, parked_scope, "case {label}");
        assert!(sending.source_closed, "case {label}");
        server.abort();
    }

    // 反向验证：若原流未发送停放证明（发送端关闭但值仍为 false），必须返回原 AgyToolTurnFailed 错误。
    let (service, token, mut turn, backfill) = side_query_tool_turn_fixture().await;
    let batch = ToolBatch::read(&backfill).unwrap().unwrap();
    let key = BatchKey::new(token.id, "gemini-synthetic", batch.prefix(), &batch.calls);
    let source = "source-race-unconfirmed";
    let pending = Receipt::new(
        &key,
        turn.account.id,
        active_scope.clone(),
        Some(source),
        vec![None],
    );
    assert!(service.receipts.insert(&key, &pending).await.unwrap());
    let (closed_tx, closed_rx) = watch::channel(false);
    let closed_slot = Arc::new(Mutex::new(Some(closed_tx)));
    let app = Router::new().route(
        "/internal/agy/tools",
        post(move |Json(_payload): Json<Value>| {
            let closed_slot = closed_slot.clone();
            async move {
                // 丢弃发送端模拟无停放证明的普通退出。
                drop(closed_slot.lock().unwrap().take());
                let mut headers = HeaderMap::new();
                headers.insert(
                    "x-flower2api-agy-finalization-failed",
                    HeaderValue::from_static("1"),
                );
                (StatusCode::BAD_GATEWAY, headers, "failed")
            }
        }),
    );
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!("http://{}", listener.local_addr().unwrap());
    let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    turn.transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
        turn.account.id,
        endpoint,
        "fixture-env".into(),
        1,
        false,
    ));
    turn.mode = AgyToolContinuationMode::Claim;
    turn.tui_snapshot = Some(AgyAccessSnapshot {
        account_id: turn.account.id,
        credential_generation: 84,
        access_token: "synthetic-valid-token".into(),
        expires_at: runtime_transport::now_ms() as i64 + 3_600_000,
        email: turn.account.email.clone(),
    });
    turn.history_closed = Some(closed_rx);
    turn.session_scope = Some(session.into());
    service.registry().turns.insert(source.into(), turn);
    let deadline = Instant::now() + Duration::from_secs(5);
    let Some(Continuation::Generate(_, _, mut claim)) = service
        .continuation(
            &token,
            "gemini-synthetic",
            &backfill,
            &[],
            Some(session),
            ResponseProtocol::Messages,
            false,
            "http-race-unconfirmed",
            deadline,
            None,
        )
        .await
        .unwrap()
    else {
        panic!("应命中热续轮认领");
    };
    let err = claim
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
        .unwrap_err();
    assert!(matches!(err, AppError::AgyToolTurnFailed));
    assert!(!claim.used_history);
    assert_eq!(claim.mode, AgyToolContinuationMode::Claim);
    assert!(!claim.receipt.scope.starts_with(TUI_PARKED_SCOPE));
    server.abort();
}

/// 停放判断只反映当前读者，断线后原生成仍供重连。@param 无。@return 无。
#[tokio::test]
async fn replay_reader_keeps_the_original_output_alive_after_disconnect() {
    let deadline = Instant::now() + Duration::from_secs(10);
    let replay = Arc::new(ToolReplay::new(
        1,
        "request".into(),
        None,
        deadline,
        None,
        Arc::new(Semaphore::new(8192)),
    ));
    let (primary, receiver) = mpsc::channel(2);
    let mut output = GeminiOutput {
        primary: Some(primary),
        replay: Some(replay.clone()),
        protocol: ResponseProtocol::Gemini,
        first_output_deadline: None,
        delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
        first_output_ready: false,
        terminal_observed: false,
    };
    assert!(!output.detached_without_readers());
    let mut reader = Box::pin(replay.read());
    drop(receiver);
    assert!(!output.detached_without_readers());
    assert!(futures_util::poll!(Box::pin(output.closed())).is_pending());
    output
        .send(json!({"text": "仍在生成"}), deadline)
        .await
        .unwrap();
    assert_eq!(
        reader.next().await.unwrap().unwrap(),
        json!({"text": "仍在生成"})
    );
    drop(reader);
    assert!(output.detached_without_readers());
    assert!(futures_util::poll!(Box::pin(output.closed())).is_pending());
}
