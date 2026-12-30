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

/// 核对 V2 `text_history` 在 `worker_acquired` 后、`prompt_write` 前主连接断开且无重读订阅者时：
/// 1) 网关立刻置位收口并发送带 `x-v3-agy-first-output-timeout: 1` 的 `/internal/agy/cancel`；
/// 2) 收到受信 `rejected(before_send=true)` 后直接置位 `unsent_rejection` 退出收口，不发冗余 `x-v3-agy-await-finalized` 对账；
/// 3) `claim.restore_unsent()` 删回执释放内存重放，紧接着同文重试直接获准认领无 409/503。@return 无。
#[tokio::test]
async fn pre_write_text_history_disconnect_cancels_before_prompt_write_and_restores_receipt() {
    use axum::routing::{get, post};
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
    use tokio::net::TcpListener;
    use tokio::sync::Notify;

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    crate::store::db::migrate(&pool, "sqlite").await.unwrap();
    let service = Arc::new(GeminiService::new(pool.clone()));
    let account_store = Arc::new(crate::store::account_store::AccountStore::new(
        pool.clone(),
        "sqlite".into(),
    ));
    let account_svc = Arc::new(AccountService::new(
        account_store.clone(),
        Arc::new(crate::store::memory::MemoryStore::new()),
        Arc::new(crate::store::settings_store::SettingsStore::new(
            pool.clone(),
        )),
    ));
    let mut account: Account = serde_json::from_value(json!({
        "id": 0,
        "name": "pre-write-cancel",
        "email": "pre-write@example.test",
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
    let env_id = "env-pre-write-cancel-test".to_string();
    let env_gen = 9u64;
    let cred_gen = 301i64;
    let revision = "c".repeat(64);
    let attempt_id = Uuid::new_v4().to_string();

    let worker_emitted = Arc::new(Notify::new());
    let cancel_received = Arc::new(Notify::new());
    let cancel_calls = Arc::new(AtomicUsize::new(0));
    let cancel_had_retry_header = Arc::new(AtomicBool::new(false));
    let reconcile_calls = Arc::new(AtomicUsize::new(0));

    let stream_handler = {
        let worker_emitted = worker_emitted.clone();
        let cancel_received = cancel_received.clone();
        let env_id = env_id.clone();
        let revision = revision.clone();
        let attempt_id = attempt_id.clone();
        move || {
            let worker_emitted = worker_emitted.clone();
            let cancel_received = cancel_received.clone();
            let env_id = env_id.clone();
            let revision = revision.clone();
            let attempt_id = attempt_id.clone();
            async move {
                let (tx, rx) = mpsc::channel::<Result<Bytes, IoError>>(8);
                tokio::spawn(async move {
                    let acquired = json!({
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
                        "event": {"type": "worker_acquired"}
                    });
                    let _ = tx.send(Ok(Bytes::from(format!("{acquired}\n")))).await;
                    worker_emitted.notify_one();
                    // 阻塞在 prompt_write 之前，等待网关写前断连取消。
                    cancel_received.notified().await;
                    let rejected = json!({
                        "type": "rejected",
                        "request_id": attempt_id,
                        "account_id": account_id,
                        "code": "request_cancelled",
                        "before_send": true,
                        "backend": "agy_tui",
                        "protocol_version": 2,
                        "source_sha256": AGY_CANDIDATE_SHA256,
                        "adapter_revision": revision,
                        "credential_generation": cred_gen,
                        "environment_id": env_id,
                        "environment_generation": env_gen,
                    });
                    let _ = tx.send(Ok(Bytes::from(format!("{rejected}\n")))).await;
                });
                Body::from_stream(ReceiverStream::new(rx))
            }
        }
    };
    let cancel_handler = {
        let cancel_received = cancel_received.clone();
        let cancel_calls = cancel_calls.clone();
        let cancel_had_retry_header = cancel_had_retry_header.clone();
        let reconcile_calls = reconcile_calls.clone();
        move |headers: HeaderMap| {
            let cancel_received = cancel_received.clone();
            let cancel_calls = cancel_calls.clone();
            let cancel_had_retry_header = cancel_had_retry_header.clone();
            let reconcile_calls = reconcile_calls.clone();
            async move {
                if headers.contains_key("x-v3-agy-await-finalized") {
                    reconcile_calls.fetch_add(1, Ordering::SeqCst);
                } else {
                    cancel_calls.fetch_add(1, Ordering::SeqCst);
                }
                if headers
                    .get("x-v3-agy-first-output-timeout")
                    .is_some_and(|v| v == "1")
                {
                    cancel_had_retry_header.store(true, Ordering::SeqCst);
                }
                cancel_received.notify_one();
                StatusCode::NO_CONTENT
            }
        }
    };
    let app = axum::Router::new()
        .route("/stream", get(stream_handler))
        .route("/internal/agy/cancel", post(cancel_handler));
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!("http://{}", listener.local_addr().unwrap());
    let server = tokio::spawn(async move {
        let _ = axum::serve(listener, app).await;
    });

    let token = ApiToken {
        id: 21,
        token: "tok-pre-write".into(),
        name: "pre-write".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let session = "d9db85fff2da4dd69796febe8ac4ec59d9db85fff2da4dd69796febe8ac4ec59";
    let model = "gemini-4-neon";
    let body = json!({
        "contents": [
            {"role": "user", "parts": [{"text": "第一轮"}]},
            {"role": "model", "parts": [{"text": "第一轮答复"}]},
            {"role": "user", "parts": [{"text": "啥进度了"}]}
        ]
    });
    let deadline = Instant::now() + Duration::from_secs(10);
    let identity = ReplayKey::new(token.id, model, &body).unwrap().digest();
    let key = BatchKey::text_history(token.id, model, session, &identity);
    let Continuation::Generate(_, _, mut claim) = service
        .begin_history(
            &key,
            identity.clone(),
            None,
            &token,
            &account,
            model,
            &AgyModelId::Number(36),
            ResponseProtocol::Messages,
            Some(session),
            "http-pre-write-1",
            deadline,
            None,
            &body,
            &[],
        )
        .unwrap()
    else {
        panic!("text_history 首次应取得发送权");
    };
    claim.begin_submission(&attempt_id, deadline).await.unwrap();

    let (primary_tx, primary_rx) = mpsc::channel(4);
    let mut output = GeminiOutput {
        primary: Some(primary_tx),
        replay: Some(claim.replay.clone()),
        protocol: ResponseProtocol::Messages,
        first_output_deadline: Some(Instant::now() + Duration::from_secs(30)),
        delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
        first_output_ready: false,
        terminal_observed: false,
    };
    let transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
        account_id,
        endpoint.clone(),
        env_id,
        env_gen,
        true,
    ));
    let upstream = reqwest::Client::new()
        .get(format!("{endpoint}/stream"))
        .send()
        .await
        .unwrap();
    let admission = acquire_admission(&account_svc, &account, deadline)
        .await
        .unwrap();
    let scheduling = account_svc.begin_agy_scheduling(Some(session), model, true);
    let snapshot = AgyAccessSnapshot {
        account_id,
        credential_generation: cred_gen,
        access_token: "synthetic".into(),
        expires_at: runtime_transport::now_ms() as i64 + 600_000,
        email: account.email.clone(),
    };

    // 收到 worker_acquired 后（仍在 prompt_write 之前）断开下游主连接。
    let drop_task = tokio::spawn(async move {
        worker_emitted.notified().await;
        tokio::time::sleep(Duration::from_millis(15)).await;
        drop(primary_rx);
    });

    let err = tokio::time::timeout(
        Duration::from_secs(5),
        drive(
            upstream,
            service.clone(),
            "http-pre-write-1",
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
            deadline,
            admission,
            transport,
            account_svc,
            snapshot,
            None,
            AgyModelId::Number(36),
            AgySystemPromptPolicy::default(),
            false,
            false,
            scheduling,
            Some(session.into()),
            ResponseProtocol::Messages,
            Some(session.into()),
            None,
            None,
            None,
            true,
            false,
            None,
            None,
            Some(&mut claim),
            &mut output,
            stops::VisibleStops::new(&body).unwrap(),
        ),
    )
    .await
    .expect("写前断连取消必须在短窗口内收口")
    .unwrap_err();
    drop_task.await.unwrap();
    output.fail(err.clone()).await;

    assert!(matches!(err, AppError::BadGateway(msg) if msg == "客户端已取消"));
    assert_eq!(cancel_calls.load(Ordering::SeqCst), 1, "必须触发一次写前取消");
    assert!(
        cancel_had_retry_header.load(Ordering::SeqCst),
        "写前断连取消须携带可重试头，避免监督器落 cancelled/ 墓碑"
    );
    assert_eq!(
        reconcile_calls.load(Ordering::SeqCst),
        0,
        "收到受信 before_send 拒绝后不得发起冗余终态对账"
    );
    assert!(claim.settled, "restore_unsent 须已结算并清理回执");
    assert!(
        service.receipts.find(&key).await.unwrap().is_none(),
        "未发送的全新 text_history 回执应被撤回"
    );

    // 紧接着同文重试必须干净重新认领，不触发 409/503。
    let retry = service
        .text_history_replay(&key, &identity, &token, session, deadline)
        .await
        .unwrap();
    assert!(
        matches!(retry, Continuation::History(next_key, _, None) if next_key.exact == key.exact),
        "写前退回后同文重试应以全新身份重新认领"
    );
    server.abort();
}

/// 核对 `ToolReplay` 原子订阅与写前收口两种精确交错顺序：
/// 1) 订阅抢先：主连接断连时 `try_mark_closing_if_no_readers()` 返回 `false`，流保活，订阅者收到完整帧；
/// 2) 收口抢先：`try_subscribe_text_history()` 返回 `None`，`text_history_replay()` 留在规划循环等待结算后再认领，不产生 503。
/// @return 无。
#[tokio::test]
async fn pre_write_disconnect_interleaving_with_replay_subscription_has_no_503_race() {
    use sqlx::any::{AnyPoolOptions, install_default_drivers};

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    crate::store::db::migrate(&pool, "sqlite").await.unwrap();
    let service = Arc::new(GeminiService::new(pool.clone()));
    let account_store = Arc::new(crate::store::account_store::AccountStore::new(
        pool.clone(),
        "sqlite".into(),
    ));
    let mut account: Account = serde_json::from_value(json!({
        "id": 0,
        "name": "interleave",
        "email": "i@example.test",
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
    let token = ApiToken {
        id: 22,
        token: "tok-interleave".into(),
        name: "interleave".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let session = "e1e2e3e4e5e6e7e8e1e2e3e4e5e6e7e8e1e2e3e4e5e6e7e8e1e2e3e4e5e6e7e8";
    let model = "gemini-4-neon";
    let body = json!({
        "contents": [
            {"role": "user", "parts": [{"text": "前文"}]},
            {"role": "model", "parts": [{"text": "前答"}]},
            {"role": "user", "parts": [{"text": "追问"}]}
        ]
    });
    let deadline = Instant::now() + Duration::from_secs(10);
    let identity = ReplayKey::new(token.id, model, &body).unwrap().digest();
    let key = BatchKey::text_history(token.id, model, session, &identity);

    // 交错 1：并发同文重读先在锁内订阅，主连接随后断连，收口抢占必须失败并保留输出给重读者。
    let Continuation::Generate(_, _, mut claim1) = service
        .begin_history(
            &key,
            identity.clone(),
            None,
            &token,
            &account,
            model,
            &AgyModelId::Number(36),
            ResponseProtocol::Messages,
            Some(session),
            "http-interleave-1",
            deadline,
            None,
            &body,
            &[],
        )
        .unwrap()
    else {
        panic!("应取得首次发送权");
    };
    claim1.begin_submission("attempt-1", deadline).await.unwrap();
    let Continuation::Replay(subscribed) = service
        .text_history_replay(&key, &identity, &token, session, deadline)
        .await
        .unwrap()
    else {
        panic!("并发同文重读应持锁订阅原流");
    };
    assert!(
        !claim1.replay.try_mark_closing_if_no_readers(),
        "已有持锁订阅的重读者时，写前断连不得抢占收口"
    );
    claim1.replay.push(&json!({
        "candidates": [{"content": {"role": "model", "parts": [{"text": "共享答复"}]}, "finishReason": "STOP"}]
    }));
    claim1.replay.finish(Ok(()));
    claim1.finish_success().await;
    let resp = replay_response(subscribed, false, ResponseProtocol::Messages, model, false)
        .await
        .unwrap();
    let bytes = axum::body::to_bytes(resp.into_body(), 8192).await.unwrap();
    let reply: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(reply["content"][0]["text"], "共享答复");

    // 交错 2：先收口抢占成功，并发同文重读留在 text_history_replay 规划循环等结算后重新认领，不返 503。
    let body2 = json!({
        "contents": [
            {"role": "user", "parts": [{"text": "前文"}]},
            {"role": "model", "parts": [{"text": "前答"}]},
            {"role": "user", "parts": [{"text": "第二问"}]}
        ]
    });
    let identity2 = ReplayKey::new(token.id, model, &body2).unwrap().digest();
    let key2 = BatchKey::text_history(token.id, model, session, &identity2);
    let Continuation::Generate(_, _, mut claim2) = service
        .begin_history(
            &key2,
            identity2.clone(),
            None,
            &token,
            &account,
            model,
            &AgyModelId::Number(36),
            ResponseProtocol::Messages,
            Some(session),
            "http-interleave-2",
            deadline,
            None,
            &body2,
            &[],
        )
        .unwrap()
    else {
        panic!("第二问应取得首次发送权");
    };
    claim2.begin_submission("attempt-2", deadline).await.unwrap();
    assert!(
        claim2.replay.try_mark_closing_if_no_readers(),
        "无重读者时收口抢占必须成功"
    );
    assert!(
        claim2.replay.try_subscribe_text_history(Instant::now()).is_none(),
        "已进入收口后锁内订阅必须返回 None"
    );

    let svc_waiter = service.clone();
    let key_waiter = key2.clone();
    let id_waiter = identity2.clone();
    let tok_waiter = token.clone();
    let waiter = tokio::spawn(async move {
        svc_waiter
            .text_history_replay(&key_waiter, &id_waiter, &tok_waiter, session, deadline)
            .await
    });
    tokio::time::sleep(Duration::from_millis(25)).await;
    // 原作业收到 before_send 拒绝后执行 restore_unsent 并终结 replay。
    claim2.restore_unsent().await.unwrap();
    claim2
        .replay
        .finish(Err(AppError::BadGateway("客户端已取消".into())));

    let next = waiter.await.unwrap().expect("等待结算后不应返回 503");
    assert!(
        matches!(next, Continuation::History(k, _, None) if k.exact == key2.exact),
        "原作业退回后等待方应直接重新认领"
    );
}

/// 核对写前断连取消严格限定于 `!submission_progress && text_history`：
/// 1) 收到 `prompt_write` 越过写入边界后客户端断开，仍保活 `ToolReplay` 供同文重试读取；
/// 2) 非 `text_history`（停放工具冷回填）在写前断连不触发取消，防止满槽排队断连锁死批次。@return 无。
#[tokio::test]
async fn post_prompt_write_and_parked_tool_cold_backfill_keep_replay_alive_on_disconnect() {
    use axum::routing::{get, post};
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use std::sync::atomic::{AtomicBool, Ordering};
    use tokio::net::TcpListener;
    use tokio::sync::Notify;

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    crate::store::db::migrate(&pool, "sqlite").await.unwrap();
    let account_store = Arc::new(crate::store::account_store::AccountStore::new(
        pool.clone(),
        "sqlite".into(),
    ));
    let mut account: Account = serde_json::from_value(json!({
        "id": 0,
        "name": "keep-alive",
        "email": "keep-alive@example.test",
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
    let env_id = "env-keep-alive-test".to_string();
    let env_gen = 5u64;
    let cred_gen = 401i64;
    let revision = "f".repeat(64);

    for (label, is_text_history) in [("post_prompt_write", true), ("parked_tool_cold", false)] {
        let stage_ready = Arc::new(Notify::new());
        let allow_finish = Arc::new(Notify::new());
        let cancel_seen = Arc::new(AtomicBool::new(false));
        let attempt_id = Uuid::new_v4().to_string();

        let stream_handler = {
            let stage_ready = stage_ready.clone();
            let allow_finish = allow_finish.clone();
            let env_id = env_id.clone();
            let revision = revision.clone();
            let attempt_id = attempt_id.clone();
            move || {
                let stage_ready = stage_ready.clone();
                let allow_finish = allow_finish.clone();
                let env_id = env_id.clone();
                let revision = revision.clone();
                let attempt_id = attempt_id.clone();
                async move {
                    let (tx, rx) = mpsc::channel::<Result<Bytes, IoError>>(8);
                    tokio::spawn(async move {
                        let first_event = if is_text_history {
                            // 模拟已越过 prompt_write（submission_progress = true）。
                            json!({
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
                                "event": {"type": "prompt_write"}
                            })
                        } else {
                            // 停放工具冷回填仍在 worker_acquired 写前阶段。
                            json!({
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
                                "event": {"type": "worker_acquired"}
                            })
                        };
                        let _ = tx.send(Ok(Bytes::from(format!("{first_event}\n")))).await;
                        stage_ready.notify_one();
                        allow_finish.notified().await;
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
                        let frame = STANDARD.encode(
                            serde_json::to_vec(&json!({
                                "candidates": [{"content": {"role": "model", "parts": [{"text": "断连后仍保活输出"}]}, "finishReason": "STOP"}]
                            }))
                            .unwrap(),
                        );
                        let resp_ev = json!({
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
                                "type": "gemini_response",
                                "native_cascade_id": "7f36dd53-067b-41c2-bbb8-ba2feee4ab23",
                                "worker_id": "w1",
                                "data": {"data_base64": frame}
                            }
                        });
                        let _ = tx.send(Ok(Bytes::from(format!("{resp_ev}\n")))).await;
                        let completed = json!({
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
                                "type": "completed",
                                "native_cascade_id": "7f36dd53-067b-41c2-bbb8-ba2feee4ab23",
                                "cli_model": "gemini-4-neon",
                                "worker_id": "w1",
                                "native_tool_pending": false
                            }
                        });
                        let _ = tx.send(Ok(Bytes::from(format!("{completed}\n")))).await;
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
            .route("/stream", get(stream_handler))
            .route("/internal/agy/cancel", post(cancel_handler));
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let endpoint = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });

        let service = Arc::new(GeminiService::new(pool.clone()));
        let account_svc = Arc::new(AccountService::new(
            account_store.clone(),
            Arc::new(crate::store::memory::MemoryStore::new()),
            Arc::new(crate::store::settings_store::SettingsStore::new(
                pool.clone(),
            )),
        ));
        let token = ApiToken {
            id: 23,
            token: format!("tok-{label}"),
            name: label.into(),
            allowed_accounts: String::new(),
            blocked_accounts: String::new(),
            status: ApiTokenStatus::Active,
            created_at: Utc::now(),
            updated_at: Utc::now(),
        };
        let session = if is_text_history {
            "a1a2a3a4a5a6a7a8a1a2a3a4a5a6a7a8a1a2a3a4a5a6a7a8a1a2a3a4a5a6a7a8"
        } else {
            "b1b2b3b4b5b6b7b8b1b2b3b4b5b6b7b8b1b2b3b4b5b6b7b8b1b2b3b4b5b6b7b8"
        };
        let model = "gemini-4-neon";
        let deadline = Instant::now() + Duration::from_secs(10);
        let (body, mut claim) = if is_text_history {
            let body = json!({
                "contents": [
                    {"role": "user", "parts": [{"text": "问"}]},
                    {"role": "model", "parts": [{"text": "答"}]},
                    {"role": "user", "parts": [{"text": "写后断连"}]}
                ]
            });
            let identity = ReplayKey::new(token.id, model, &body).unwrap().digest();
            let key = BatchKey::text_history(token.id, model, session, &identity);
            let Continuation::Generate(_, _, claim) = service
                .begin_history(
                    &key,
                    identity,
                    None,
                    &token,
                    &account,
                    model,
                    &AgyModelId::Number(36),
                    ResponseProtocol::Messages,
                    Some(session),
                    "http-keep-text",
                    deadline,
                    None,
                    &body,
                    &[],
                )
                .unwrap()
            else {
                panic!("应取得 text_history 发送权");
            };
            (body, claim)
        } else {
            let body = json!({
                "contents": [
                    {"role": "user", "parts": [{"text": "读文件"}]},
                    {"role": "model", "parts": [{"functionCall": {"id": "call-p1", "name": "Read", "args": {"path": "a.txt"}}}]},
                    {"role": "user", "parts": [{"functionResponse": {"id": "call-p1", "name": "Read", "response": {"result": "ok"}}}]}
                ]
            });
            let batch = ToolBatch::read(&body).unwrap().unwrap();
            let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
            let parked_receipt = Receipt::new(
                &key,
                account_id,
                receipt_scope(TUI_PARKED_SCOPE, Some(session)),
                Some("src-parked-1"),
                vec![None],
            );
            assert!(service.receipts.insert(&key, &parked_receipt).await.unwrap());
            service
                .receipts
                .source_closed(&key.exact, "src-parked-1")
                .await
                .unwrap();
            let identity = ReplayKey::new(token.id, model, &body).unwrap().digest();
            let Continuation::Generate(_, _, claim) = service
                .begin_history(
                    &key,
                    identity,
                    service.receipts.find(&key).await.unwrap(),
                    &token,
                    &account,
                    model,
                    &AgyModelId::Number(36),
                    ResponseProtocol::Messages,
                    Some(session),
                    "http-keep-parked",
                    deadline,
                    None,
                    &body,
                    &[],
                )
                .unwrap()
            else {
                panic!("应取得停放冷回填发送权");
            };
            (body, claim)
        };
        claim.begin_submission(&attempt_id, deadline).await.unwrap();
        let shared_replay = claim.replay.clone();
        let (primary_tx, primary_rx) = mpsc::channel(4);
        let mut output = GeminiOutput {
            primary: Some(primary_tx),
            replay: Some(shared_replay.clone()),
            protocol: ResponseProtocol::Messages,
            first_output_deadline: Some(Instant::now() + Duration::from_secs(30)),
            delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
            first_output_ready: false,
            terminal_observed: false,
        };
        let transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
            account_id,
            endpoint.clone(),
            env_id.clone(),
            env_gen,
            true,
        ));
        let upstream = reqwest::Client::new()
            .get(format!("{endpoint}/stream"))
            .send()
            .await
            .unwrap();
        let admission = acquire_admission(&account_svc, &account, deadline)
            .await
            .unwrap();
        let scheduling = account_svc.begin_agy_scheduling(Some(session), model, true);
        let snapshot = AgyAccessSnapshot {
            account_id,
            credential_generation: cred_gen,
            access_token: "synthetic".into(),
            expires_at: runtime_transport::now_ms() as i64 + 600_000,
            email: account.email.clone(),
        };

        let drop_and_release = tokio::spawn(async move {
            stage_ready.notified().await;
            // 确保 drive 已从流中读取首条阶段事件（如 prompt_write）再模拟下游断连。
            tokio::time::sleep(Duration::from_millis(40)).await;
            drop(primary_rx);
            // 给驱动循环留出调度窗口确认未误发取消，再放行上游完成响应。
            tokio::time::sleep(Duration::from_millis(60)).await;
            allow_finish.notify_one();
        });

        let res = tokio::time::timeout(
            Duration::from_secs(5),
            drive(
                upstream,
                service.clone(),
                "http-keep",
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
                deadline,
                admission,
                transport,
                account_svc,
                snapshot,
                None,
                AgyModelId::Number(36),
                AgySystemPromptPolicy::default(),
                false,
                false,
                scheduling,
                Some(session.into()),
                ResponseProtocol::Messages,
                Some(session.into()),
                None,
                None,
                None,
                is_text_history,
                false,
                None,
                None,
                Some(&mut claim),
                &mut output,
                stops::VisibleStops::new(&body).unwrap(),
            ),
        )
        .await
        .expect("驱动循环应正常完成")
        .expect("该场景下客户端断连不得触发取消");
        let _ = res;
        drop_and_release.await.unwrap();
        assert!(
            !cancel_seen.load(Ordering::SeqCst),
            "case {label}: 不得发送 /internal/agy/cancel"
        );
        // 断连后同文重读依然能完整读出生成结果。
        let resp = replay_response(shared_replay, false, ResponseProtocol::Messages, model, false)
            .await
            .unwrap();
        let bytes = axum::body::to_bytes(resp.into_body(), 8192).await.unwrap();
        let reply: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(reply["content"][0]["text"], "断连后仍保活输出");
        server.abort();
    }
}

/// P1-1 回归测试：当 `prompt_write` 已到达流缓冲区且下游主连接同时已断开时，
/// `biased;` 下 `reader.next()` 必须优先于 `wait_pre_write_detached()` 消费 `prompt_write`，
/// 将 `submission_progress` 置真后继续保活完成并供同文重读，绝不误发写前取消。@return 无。
#[tokio::test]
async fn pre_write_disconnect_drains_ready_prompt_write_first_under_biased_select() {
    use axum::routing::{get, post};
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use std::sync::atomic::{AtomicBool, Ordering};
    use tokio::net::TcpListener;
    use tokio::sync::Notify;

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    crate::store::db::migrate(&pool, "sqlite").await.unwrap();
    let account_store = Arc::new(crate::store::account_store::AccountStore::new(
        pool.clone(),
        "sqlite".into(),
    ));
    let mut account: Account = serde_json::from_value(json!({
        "id": 0,
        "name": "biased-prompt-write",
        "email": "biased@example.test",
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
    let env_id = "env-biased-test".to_string();
    let env_gen = 7u64;
    let cred_gen = 501i64;
    let revision = "b".repeat(64);
    let attempt_id = Uuid::new_v4().to_string();
    let prompt_sent = Arc::new(Notify::new());
    let cancel_seen = Arc::new(AtomicBool::new(false));

    let stream_handler = {
        let prompt_sent = prompt_sent.clone();
        let env_id = env_id.clone();
        let revision = revision.clone();
        let attempt_id = attempt_id.clone();
        move || {
            let prompt_sent = prompt_sent.clone();
            let env_id = env_id.clone();
            let revision = revision.clone();
            let attempt_id = attempt_id.clone();
            async move {
                let (tx, rx) = mpsc::channel::<Result<Bytes, IoError>>(8);
                tokio::spawn(async move {
                    let prompt_ev = json!({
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
                        "event": {"type": "prompt_write"}
                    });
                    let _ = tx.send(Ok(Bytes::from(format!("{prompt_ev}\n")))).await;
                    prompt_sent.notify_one();
                    tokio::time::sleep(Duration::from_millis(50)).await;
                    let frame = STANDARD.encode(
                        serde_json::to_vec(&json!({
                            "candidates": [{"content": {"role": "model", "parts": [{"text": "写后并发断连保活成功"}]}, "finishReason": "STOP"}]
                        }))
                        .unwrap(),
                    );
                    for ev in [
                        json!({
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
                                "type": "gemini_response",
                                "native_cascade_id": "2c8736a9-912c-414b-a1fa-6404231802f9",
                                "worker_id": "w1",
                                "data": {"data_base64": frame}
                            }
                        }),
                        json!({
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
                                "type": "completed",
                                "native_cascade_id": "2c8736a9-912c-414b-a1fa-6404231802f9",
                                "cli_model": "gemini-4-neon",
                                "worker_id": "w1",
                                "native_tool_pending": false
                            }
                        }),
                        json!({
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
                        }),
                    ] {
                        let _ = tx.send(Ok(Bytes::from(format!("{ev}\n")))).await;
                    }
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
        .route("/stream", get(stream_handler))
        .route("/internal/agy/cancel", post(cancel_handler));
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!("http://{}", listener.local_addr().unwrap());
    let server = tokio::spawn(async move {
        let _ = axum::serve(listener, app).await;
    });

    let service = Arc::new(GeminiService::new(pool.clone()));
    let account_svc = Arc::new(AccountService::new(
        account_store,
        Arc::new(crate::store::memory::MemoryStore::new()),
        Arc::new(crate::store::settings_store::SettingsStore::new(
            pool.clone(),
        )),
    ));
    let token = ApiToken {
        id: 24,
        token: "tok-biased".into(),
        name: "biased".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let session = "c1c2c3c4c5c6c7c8c1c2c3c4c5c6c7c8c1c2c3c4c5c6c7c8c1c2c3c4c5c6c7c8";
    let model = "gemini-4-neon";
    let deadline = Instant::now() + Duration::from_secs(10);
    let body = json!({
        "contents": [
            {"role": "user", "parts": [{"text": "前文"}]},
            {"role": "model", "parts": [{"text": "前答"}]},
            {"role": "user", "parts": [{"text": "与 prompt_write 同时断连"}]}
        ]
    });
    let identity = ReplayKey::new(token.id, model, &body).unwrap().digest();
    let key = BatchKey::text_history(token.id, model, session, &identity);
    let Continuation::Generate(_, _, mut claim) = service
        .begin_history(
            &key,
            identity,
            None,
            &token,
            &account,
            model,
            &AgyModelId::Number(36),
            ResponseProtocol::Messages,
            Some(session),
            "http-biased",
            deadline,
            None,
            &body,
            &[],
        )
        .unwrap()
    else {
        panic!("应取得 text_history 发送权");
    };
    claim.begin_submission(&attempt_id, deadline).await.unwrap();
    let shared_replay = claim.replay.clone();
    let (primary_tx, primary_rx) = mpsc::channel(4);
    let mut output = GeminiOutput {
        primary: Some(primary_tx),
        replay: Some(shared_replay.clone()),
        protocol: ResponseProtocol::Messages,
        first_output_deadline: Some(Instant::now() + Duration::from_secs(30)),
        delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
        first_output_ready: false,
        terminal_observed: false,
    };
    let transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
        account_id,
        endpoint.clone(),
        env_id,
        env_gen,
        true,
    ));
    let upstream = reqwest::Client::new()
        .get(format!("{endpoint}/stream"))
        .send()
        .await
        .unwrap();
    // 等 prompt_write 已发往本地 socket 缓冲区后，在进入 drive() 前即刻断开主连接，
    // 制造 reader.next() 与 wait_pre_write_detached() 在首轮 select! 同时就绪的精确交错。
    prompt_sent.notified().await;
    tokio::time::sleep(Duration::from_millis(20)).await;
    drop(primary_rx);

    let admission = acquire_admission(&account_svc, &account, deadline)
        .await
        .unwrap();
    let scheduling = account_svc.begin_agy_scheduling(Some(session), model, true);
    let snapshot = AgyAccessSnapshot {
        account_id,
        credential_generation: cred_gen,
        access_token: "synthetic".into(),
        expires_at: runtime_transport::now_ms() as i64 + 600_000,
        email: account.email.clone(),
    };
    tokio::time::timeout(
        Duration::from_secs(5),
        drive(
            upstream,
            service.clone(),
            "http-biased",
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
            deadline,
            admission,
            transport,
            account_svc,
            snapshot,
            None,
            AgyModelId::Number(36),
            AgySystemPromptPolicy::default(),
            false,
            false,
            scheduling,
            Some(session.into()),
            ResponseProtocol::Messages,
            Some(session.into()),
            None,
            None,
            None,
            true,
            false,
            None,
            None,
            Some(&mut claim),
            &mut output,
            stops::VisibleStops::new(&body).unwrap(),
        ),
    )
    .await
    .expect("驱动循环应正常完成")
    .expect("已缓冲 prompt_write 须优先于断连分支消费，不得误杀");
    assert!(
        !cancel_seen.load(Ordering::SeqCst),
        "已到达 prompt_write 的请求不得触发 /internal/agy/cancel"
    );
    let resp = replay_response(shared_replay, false, ResponseProtocol::Messages, model, false)
        .await
        .unwrap();
    let bytes = axum::body::to_bytes(resp.into_body(), 8192).await.unwrap();
    let reply: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(reply["content"][0]["text"], "写后并发断连保活成功");
    server.abort();
}
