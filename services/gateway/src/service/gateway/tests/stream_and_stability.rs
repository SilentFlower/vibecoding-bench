//! 流式传输、保活与稳定性超时单元测试。

use super::*;

#[test]
fn safe_body_summary_hides_raw_body() {
    let body = br#"{"private_text":"raw-prompt-marker","private_token":"raw-token-marker"}"#;
    let summary = safe_body_summary(body);

    assert!(summary.starts_with(&format!("{} bytes sha256:", body.len())));
    assert!(!summary.contains("raw-prompt-marker"));
    assert!(!summary.contains("raw-token-marker"));
}


/// 独立关接单与整体停用保护真实排队许可，后续请求拒绝，取消后无占用泄漏。
/// @return 无。
#[tokio::test]
async fn account_work_close_drains_existing_queue_and_rejects_new_admission() {
    use crate::service::account_work::AccountWorkUpdate;

    let service = Arc::new(test_gateway_service().await);
    let account = create_gateway_account(&service, "work-control@example.invalid", 1, 0).await;
    let first = service
        .acquire_account_admission(
            &account,
            false,
            "",
            Duration::from_secs(5),
            DEFAULT_REQUEST_SLOT_UNITS,
        )
        .await
        .unwrap();
    let waiter_service = service.clone();
    let waiter_account = account.clone();
    let waiter = tokio::spawn(async move {
        waiter_service
            .acquire_account_admission(
                &waiter_account,
                false,
                "",
                Duration::from_secs(5),
                DEFAULT_REQUEST_SLOT_UNITS,
            )
            .await
    });
    wait_until_queue_waiting(&service, &account, 1).await;
    let state = service
        .account_svc
        .work_controls
        .update(
            account.id,
            AccountWorkUpdate {
                api_accepting: Some(false),
                work_enabled: Some(false),
                ..Default::default()
            },
        )
        .await
        .unwrap();
    assert_eq!(state.admitted_requests, 2);
    assert_eq!(state.phase, "draining");
    assert!(
        service
            .acquire_account_admission(
                &account,
                false,
                "",
                Duration::from_secs(1),
                DEFAULT_REQUEST_SLOT_UNITS
            )
            .await
            .is_err()
    );
    drop(first);
    let queued = waiter.await.unwrap().unwrap();
    assert_eq!(
        service
            .account_svc
            .work_controls
            .snapshot(account.id)
            .await
            .unwrap()
            .admitted_requests,
        1
    );
    drop(queued);
    assert_eq!(
        service
            .account_svc
            .work_controls
            .snapshot(account.id)
            .await
            .unwrap()
            .phase,
        "disabled"
    );
    assert_eq!(
        service
            .account_svc
            .get_account(account.id)
            .await
            .unwrap()
            .status,
        AccountStatus::Active
    );
}

#[tokio::test]
async fn account_admission_waiting_slot_does_not_consume_rpm() {
    let service = Arc::new(test_gateway_service().await);
    let account = create_gateway_account(&service, "rpm-waiting-slot@example.com", 1, 10).await;
    let queue = service
        .account_svc
        .get_or_create_queue(account.id, account.concurrency)
        .await;
    let held_permit = queue
        .acquire(Duration::from_secs(1), DEFAULT_REQUEST_SLOT_UNITS)
        .await
        .expect("hold active slot");

    let waiter_service = service.clone();
    let waiter_account = account.clone();
    let waiter = tokio::spawn(async move {
        waiter_service
            .acquire_account_admission(
                &waiter_account,
                false,
                "",
                Duration::from_secs(5),
                DEFAULT_REQUEST_SLOT_UNITS,
            )
            .await
    });

    wait_until_queue_waiting(&service, &account, 1).await;
    let waiting_status = service
        .account_svc
        .get_account_rpm_status(&account)
        .await
        .expect("rpm status while waiting");
    assert_eq!(waiting_status.current, 0);

    drop(held_permit);
    let admission = waiter
        .await
        .expect("waiter task")
        .expect("waiter admission");
    let admitted_status = service
        .account_svc
        .get_account_rpm_status(&account)
        .await
        .expect("rpm status after admission");
    assert_eq!(admitted_status.current, 1);
    drop(admission.permit);
}

#[tokio::test]
async fn account_admission_slot_timeout_does_not_consume_rpm() {
    let service = test_gateway_service().await;
    let account = create_gateway_account(&service, "rpm-slot-timeout@example.com", 1, 10).await;
    let queue = service
        .account_svc
        .get_or_create_queue(account.id, account.concurrency)
        .await;
    let held_permit = queue
        .acquire(Duration::from_secs(1), DEFAULT_REQUEST_SLOT_UNITS)
        .await
        .expect("hold active slot");

    let result = service
        .acquire_account_admission(
            &account,
            false,
            "",
            Duration::from_millis(10),
            DEFAULT_REQUEST_SLOT_UNITS,
        )
        .await;
    match result {
        Err(GatewayAdmissionError::Queue(QueueWaitError::Timeout)) => {}
        _ => panic!("expected slot timeout"),
    }
    let status = service
        .account_svc
        .get_account_rpm_status(&account)
        .await
        .expect("rpm status after timeout");
    assert_eq!(status.current, 0);
    drop(held_permit);
}

/// 同一权限判定在实际账号等待位已满时，两个读者共享首个公开拒绝。
#[tokio::test]
async fn tui_classifier_flight_shares_actual_account_queue_rejection() {
    let (service, _) = test_gateway_service_with_scheduling(
        Arc::new(MemoryStore::new()),
        "http://127.0.0.1:9".into(),
        String::new(),
        true,
    )
    .await;
    let account = create_gateway_account(&service, "classifier-queue@example.test", 1, 0).await;
    let queue = service
        .account_svc
        .get_or_create_queue(account.id, account.concurrency)
        .await;
    let _active = queue
        .acquire_tui(Duration::from_secs(1), DEFAULT_REQUEST_SLOT_UNITS, false)
        .await
        .unwrap();
    let first_waiter = queue.acquire_tui(Duration::from_secs(5), DEFAULT_REQUEST_SLOT_UNITS, false);
    let second_waiter = queue.acquire_tui(Duration::from_secs(5), DEFAULT_REQUEST_SLOT_UNITS, false);
    tokio::pin!(first_waiter, second_waiter);
    assert!(futures_util::poll!(&mut first_waiter).is_pending());
    assert!(futures_util::poll!(&mut second_waiter).is_pending());

    let reserve = || service.tui_reconnects
        .reserve_classifier([42; 32], account.id, "same-generation", b"same body", "append")
        .unwrap();
    let super::Reservation::First(writer) = reserve() else {
        panic!("首个判定须写入真实结果");
    };
    let super::Reservation::Existing(reply) = reserve() else {
        panic!("相同判定须共享原结果");
    };
    let subscriber = reply.subscribe(false);
    tokio::pin!(subscriber);
    assert!(futures_util::poll!(&mut subscriber).is_pending());

    let request = service.account_svc.scheduler().unwrap().begin(0, Some("same"));
    let admission = service.acquire_v3_admission(
        &account, &request, DEFAULT_REQUEST_SLOT_UNITS, Some(false),
    ).await;
    let first = admission.err().expect("原账号等待队列已满").report_tui(Some(&writer)).into_response();
    drop(writer);
    let second = subscriber.await.err().expect("合流读者应收到同一拒绝").into_response();
    for response in [&first, &second] {
        assert_eq!(response.status(), StatusCode::TOO_MANY_REQUESTS);
        assert_eq!(response.headers()[axum::http::header::RETRY_AFTER], "1");
    }
    assert_eq!(
        axum::body::to_bytes(first.into_body(), 4096).await.unwrap(),
        axum::body::to_bytes(second.into_body(), 4096).await.unwrap(),
    );
}

#[tokio::test]
async fn account_admission_queue_full_does_not_consume_rpm() {
    let service = Arc::new(test_gateway_service().await);
    let account = create_gateway_account(&service, "rpm-queue-full@example.com", 1, 10).await;
    let queue = service
        .account_svc
        .get_or_create_queue(account.id, account.concurrency)
        .await;
    let held_permit = queue
        .acquire(Duration::from_secs(1), DEFAULT_REQUEST_SLOT_UNITS)
        .await
        .expect("hold active slot");

    let first_service = service.clone();
    let first_account = account.clone();
    let first_waiter = tokio::spawn(async move {
        first_service
            .acquire_account_admission(
                &first_account,
                false,
                "",
                Duration::from_secs(5),
                DEFAULT_REQUEST_SLOT_UNITS,
            )
            .await
    });
    let second_service = service.clone();
    let second_account = account.clone();
    let second_waiter = tokio::spawn(async move {
        second_service
            .acquire_account_admission(
                &second_account,
                false,
                "",
                Duration::from_secs(5),
                DEFAULT_REQUEST_SLOT_UNITS,
            )
            .await
    });
    wait_until_queue_waiting(&service, &account, 2).await;

    let result = service
        .acquire_account_admission(
            &account,
            false,
            "",
            Duration::from_secs(1),
            DEFAULT_REQUEST_SLOT_UNITS,
        )
        .await;
    match result {
        Err(GatewayAdmissionError::Queue(QueueWaitError::QueueFull)) => {}
        _ => panic!("expected queue full"),
    }
    let status = service
        .account_svc
        .get_account_rpm_status(&account)
        .await
        .expect("rpm status after queue full");
    assert_eq!(status.current, 0);

    first_waiter.abort();
    second_waiter.abort();
    let _ = first_waiter.await;
    let _ = second_waiter.await;
    drop(held_permit);
}

#[test]
fn count_tokens_upstream_url_uses_native_endpoint_with_beta() {
    assert_eq!(
        super::count_tokens_upstream_url(),
        "https://api.anthropic.com/v1/messages/count_tokens?beta=true"
    );
}

#[test]
fn upstream_url_adds_beta_query_only_for_messages_paths() {
    assert_eq!(
        super::upstream_url("/v1/messages", ""),
        "https://api.anthropic.com/v1/messages?beta=true"
    );
    assert_eq!(
        super::upstream_url("/v1/messages", "beta=true"),
        "https://api.anthropic.com/v1/messages?beta=true"
    );
    assert_eq!(
        super::upstream_url("/v1/messages", "foo=bar"),
        "https://api.anthropic.com/v1/messages?foo=bar&beta=true"
    );
    assert_eq!(
        super::upstream_url(COUNT_TOKENS_PATH, "raw=%2f&%62eta=false&beta=true&raw=%2F"),
        "https://api.anthropic.com/v1/messages/count_tokens?raw=%2f&beta=true&raw=%2F"
    );
    assert_eq!(
        super::upstream_url("/api/event_logging/v2/batch", ""),
        "https://api.anthropic.com/api/event_logging/v2/batch"
    );
    assert_eq!(
        super::upstream_url("/mcp-registry/v0/servers", "version=latest&limit=100"),
        "https://api.anthropic.com/mcp-registry/v0/servers?version=latest&limit=100"
    );
}

#[test]
fn public_registry_paths_do_not_require_upstream_authorization() {
    assert!(!super::requires_upstream_authorization(
        "/mcp-registry/v0/servers"
    ));
    assert!(!super::requires_upstream_authorization("/"));
    assert!(super::requires_upstream_authorization("/v1/messages"));
    assert!(super::requires_upstream_authorization(
        "/api/event_logging/v2/batch"
    ));
}

#[test]
fn count_tokens_body_sanitizer_removes_generation_fields() {
    let mut body = json!({
        "model": "claude-opus-4-8",
        "stream": true,
        "max_tokens": 1,
        "temperature": 0,
        "top_p": 0.9,
        "top_k": 5,
        "stop_sequences": ["x"],
        "messages": [{"role": "user", "content": "hi"}],
        "tools": []
    });

    sanitize_count_tokens_body(&mut body);

    for key in [
        "stream",
        "max_tokens",
        "temperature",
        "top_p",
        "top_k",
        "stop_sequences",
    ] {
        assert!(body.get(key).is_none(), "{key} should be removed");
    }
    assert_eq!(body["model"], "claude-opus-4-8");
    assert!(body.get("messages").is_some());
    assert!(body.get("tools").is_some());
}

#[test]
fn count_tokens_model_normalizer_maps_anthropic_short_ids_only() {
    assert_eq!(
        super::normalize_count_tokens_model_id("claude-sonnet-4-5"),
        Some("claude-sonnet-4-5-20250929")
    );
    assert_eq!(
        super::normalize_count_tokens_model_id("claude-opus-4-8"),
        None
    );
}

#[tokio::test]
async fn count_tokens_success_response_preserves_input_tokens_schema() {
    let headers = HeaderMap::new();
    let response = super::rebuild_buffered_upstream_response(
        200,
        &headers,
        Bytes::from_static(br#"{"input_tokens":123}"#),
        false,
    )
    .expect("response");
    let status = response.status();
    let body = body::to_bytes(response.into_body(), 1024)
        .await
        .expect("body");
    let value: serde_json::Value = serde_json::from_slice(&body).expect("json");

    assert_eq!(status, StatusCode::OK);
    assert_eq!(value, json!({"input_tokens": 123}));
}

#[test]
fn count_tokens_beta_injects_token_counting_and_preserves_client_beta() {
    let account = test_account();
    let mut headers = HashMap::new();
    headers.insert("anthropic-beta".into(), "oauth-2025-04-20".into());
    let mut original = HashMap::new();
    original.insert(
        "Anthropic-Beta".into(),
        "oauth-2025-04-20,context-management-2025-06-27".into(),
    );

    super::apply_count_tokens_beta_header(&mut headers, &original, &account);

    let beta = headers.get("anthropic-beta").expect("beta header");
    assert!(beta.contains("claude-code-20250219"));
    assert!(beta.contains("oauth-2025-04-20"));
    assert!(beta.contains("interleaved-thinking-2025-05-14"));
    assert!(beta.contains("context-management-2025-06-27"));
    assert!(beta.contains("token-counting-2024-11-01"));
}

#[test]
fn count_tokens_beta_preserves_requested_context_1m() {
    let account = test_account();
    let mut headers = HashMap::new();
    let mut original = HashMap::new();
    original.insert(
        "anthropic-beta".into(),
        "oauth-2025-04-20,context-1m-2025-08-07".into(),
    );

    super::apply_count_tokens_beta_header(&mut headers, &original, &account);

    let beta = headers.get("anthropic-beta").expect("beta header");
    assert!(beta.contains("context-1m-2025-08-07"));
    assert!(beta.contains("token-counting-2024-11-01"));
}

#[test]
fn count_tokens_beta_filters_fast_mode_by_default() {
    let account = test_account();
    let mut headers = HashMap::new();
    let mut original = HashMap::new();
    original.insert(
        "anthropic-beta".into(),
        "oauth-2025-04-20,fast-mode-2026-02-01,client-beta".into(),
    );

    super::apply_count_tokens_beta_header(&mut headers, &original, &account);

    let beta = headers.get("anthropic-beta").expect("beta header");
    assert!(!beta.contains("fast-mode-2026-02-01"));
    assert!(beta.contains("client-beta"));
    assert!(beta.contains("token-counting-2024-11-01"));
}

#[test]
fn count_tokens_beta_preserves_fast_mode_when_account_allows_it() {
    let mut account = test_account();
    account.allow_fast_mode = true;
    let mut headers = HashMap::new();
    let mut original = HashMap::new();
    original.insert(
        "anthropic-beta".into(),
        "oauth-2025-04-20,fast-mode-2026-02-01".into(),
    );

    super::apply_count_tokens_beta_header(&mut headers, &original, &account);

    let beta = headers.get("anthropic-beta").expect("beta header");
    assert!(beta.contains("fast-mode-2026-02-01"));
    assert!(beta.contains("token-counting-2024-11-01"));
}

#[test]
fn count_tokens_local_error_uses_anthropic_shape() {
    let body = super::anthropic_error_body("invalid_request_error", "model is required");

    assert_eq!(body["type"], "error");
    assert_eq!(body["error"]["type"], "invalid_request_error");
    assert_eq!(body["error"]["message"], "model is required");
}

/// AGY-only API Token 对 `gemini-4-neon` 调用 count_tokens 走本地确定性估算返回 200，不触达 Anthropic 上游。
/// @return 测试成功无返回值。
#[tokio::test]
async fn count_tokens_agy_model_with_agy_only_token_returns_local_input_tokens() {
    // 使用不可达端口作为 Anthropic 上游地址，确保 AGY count_tokens 不会误发上游请求。
    let (service, account_store) = test_gateway_service_with_cache_store_and_urls(
        Arc::new(MemoryStore::new()),
        "http://127.0.0.1:1".into(),
        String::new(),
    )
    .await;
    let mut agy_a = synthetic_agy_count_tokens_account(
        "agy-26",
        "agy26@example.invalid",
        json!({
            "gemini-4-neon-high": "MODEL_GEMINI_4_NEON_HIGH",
            "gemini-4-neon-xhigh": "MODEL_GEMINI_4_NEON_XHIGH"
        }),
    );
    let mut agy_b = synthetic_agy_count_tokens_account(
        "agy-27",
        "agy27@example.invalid",
        json!({
            "gemini-4-neon-high": "MODEL_GEMINI_4_NEON_HIGH"
        }),
    );
    account_store.create(&mut agy_a).await.unwrap();
    account_store.create(&mut agy_b).await.unwrap();

    let agy_only_token = ApiToken {
        id: 101,
        name: "agy-only-token".into(),
        token: "synthetic-agy-only".into(),
        allowed_accounts: format!("{},{}", agy_a.id, agy_b.id),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };

    let payload = json!({
        "model": "gemini-4-neon",
        "system": [{"type": "text", "text": "你是资深架构师，请给出精简结论。"}],
        "messages": [
            {"role": "user", "content": "请分析这段 Rust 异步代码 🦀"},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "call_1", "name": "Read", "input": {"path": "src/main.rs"}}
                ]
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "call_1", "content": "fn main() {}"}
                ]
            }
        ],
        "tools": [
            {
                "name": "Read",
                "description": "Read a file from workspace",
                "input_schema": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}}
                }
            },
            {
                "name": "Artifact",
                "description": "Blocked tool should be stripped before estimation",
                "input_schema": {"type": "object"}
            }
        ]
    });

    let response = service
        .handle_count_tokens_request(
            count_tokens_raw_request(serde_json::to_vec(&payload).unwrap(), "AI-Hub-Monitor/1.0"),
            Some(&agy_only_token),
        )
        .await;
    assert_eq!(response.status(), StatusCode::OK);
    let bytes = body::to_bytes(response.into_body(), 16 * 1024)
        .await
        .unwrap();
    let value: Value = serde_json::from_slice(&bytes).unwrap();
    let count = value["input_tokens"].as_u64().expect("input_tokens u64");
    assert!(count >= 1);
    assert_eq!(value.as_object().unwrap().len(), 1);

    // 显式档位型号同样命中目录并返回相同确定性结果。
    let mut tiered_payload = payload.clone();
    tiered_payload["model"] = json!("gemini-4-neon-xhigh");
    let tiered_resp = service
        .handle_count_tokens_request(
            count_tokens_raw_request(
                serde_json::to_vec(&tiered_payload).unwrap(),
                "AI-Hub-Monitor/1.0",
            ),
            Some(&agy_only_token),
        )
        .await;
    assert_eq!(tiered_resp.status(), StatusCode::OK);
    let tiered_bytes = body::to_bytes(tiered_resp.into_body(), 16 * 1024)
        .await
        .unwrap();
    let tiered_value: Value = serde_json::from_slice(&tiered_bytes).unwrap();
    assert_eq!(tiered_value["input_tokens"].as_u64(), Some(count));

    // 强制指定被禁用的客户端工具仍按现有策略返回 400。
    let mut forced_blocked = payload;
    forced_blocked["tool_choice"] = json!({"type": "tool", "name": "Artifact"});
    let blocked_resp = service
        .handle_count_tokens_request(
            count_tokens_raw_request(
                serde_json::to_vec(&forced_blocked).unwrap(),
                "AI-Hub-Monitor/1.0",
            ),
            Some(&agy_only_token),
        )
        .await;
    assert_eq!(blocked_resp.status(), StatusCode::BAD_REQUEST);
}

/// Antigravity `count_tokens` 严守鉴权、令牌账号范围、模型目录权限、访问策略与非法 JSON 校验（返回 4xx）。
/// @return 测试成功无返回值。
#[tokio::test]
async fn count_tokens_agy_rejects_unauthorized_models_tokens_and_invalid_requests() {
    let (service, account_store) = test_gateway_service_with_cache_store_and_urls(
        Arc::new(MemoryStore::new()),
        "http://127.0.0.1:1".into(),
        String::new(),
    )
    .await;
    let mut cc = test_account();
    cc.id = 0;
    account_store.create(&mut cc).await.unwrap();
    let cc_id = cc.id;
    let mut agy = synthetic_agy_count_tokens_account(
        "agy-26",
        "agy26-auth@example.invalid",
        json!({
            "gemini-4-neon-high": "MODEL_GEMINI_4_NEON_HIGH"
        }),
    );
    account_store.create(&mut agy).await.unwrap();

    let agy_token = ApiToken {
        id: 201,
        name: "agy-token".into(),
        token: "synthetic-agy-auth".into(),
        allowed_accounts: agy.id.to_string(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let cc_only_token = ApiToken {
        id: 202,
        name: "cc-only-token".into(),
        token: "synthetic-cc-only".into(),
        allowed_accounts: cc_id.to_string(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let disabled_token = ApiToken {
        status: ApiTokenStatus::Disabled,
        ..agy_token.clone()
    };

    let valid_body = serde_json::to_vec(&json!({
        "model": "gemini-4-neon",
        "messages": [{"role": "user", "content": "hi"}]
    }))
    .unwrap();

    // 1. 不在 AGY 模型目录内的未授权/未知模型 -> 404
    let unknown_model_body = serde_json::to_vec(&json!({
        "model": "gemini-999-unauthorized",
        "messages": [{"role": "user", "content": "hi"}]
    }))
    .unwrap();
    let resp = service
        .handle_count_tokens_request(
            count_tokens_raw_request(unknown_model_body, "AI-Hub-Monitor/1.0"),
            Some(&agy_token),
        )
        .await;
    assert_eq!(resp.status(), StatusCode::NOT_FOUND);

    // 2. 仅绑定 Claude 账号的令牌请求 AGY 模型 -> 403
    let resp = service
        .handle_count_tokens_request(
            count_tokens_raw_request(valid_body.clone(), "AI-Hub-Monitor/1.0"),
            Some(&cc_only_token),
        )
        .await;
    assert_eq!(resp.status(), StatusCode::FORBIDDEN);

    // 3. 缺失令牌或已停用令牌 -> 401
    for token in [None, Some(&disabled_token)] {
        let resp = service
            .handle_count_tokens_request(
                count_tokens_raw_request(valid_body.clone(), "AI-Hub-Monitor/1.0"),
                token,
            )
            .await;
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
    }

    // 4. 非法 JSON / 非对象 JSON / 非法模型名 / 缺少或非法 messages/system/tools -> 400
    for bad_raw in [
        b"{invalid-json".to_vec(),
        b"[1,2,3]".to_vec(),
        serde_json::to_vec(&json!({
            "model": "gemini-bad/model",
            "messages": [{"role": "user", "content": "hi"}]
        }))
        .unwrap(),
        serde_json::to_vec(&json!({
            "model": "gemini-4-neon"
        }))
        .unwrap(),
        serde_json::to_vec(&json!({
            "model": "gemini-4-neon",
            "messages": "not-an-array"
        }))
        .unwrap(),
        serde_json::to_vec(&json!({
            "model": "gemini-4-neon",
            "messages": [123]
        }))
        .unwrap(),
        serde_json::to_vec(&json!({
            "model": "gemini-4-neon",
            "system": 42,
            "messages": [{"role": "user", "content": "hi"}]
        }))
        .unwrap(),
        serde_json::to_vec(&json!({
            "model": "gemini-4-neon",
            "tools": {"name": "Read"},
            "messages": [{"role": "user", "content": "hi"}]
        }))
        .unwrap(),
    ] {
        let resp = service
            .handle_count_tokens_request(
                count_tokens_raw_request(bad_raw, "AI-Hub-Monitor/1.0"),
                Some(&agy_token),
            )
            .await;
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
    }

    // 5. UA 访问策略拒绝同样生效，不被 AGY 本地计数绕过 -> 403
    service
        .settings_store
        .upsert_many(&HashMap::from([(
            "allowed_user_agents".into(),
            "claude-cli/*".into(),
        )]))
        .await
        .unwrap();
    service.reload_access_policy().await.unwrap();
    let rejected = service
        .handle_count_tokens_request(
            count_tokens_raw_request(valid_body, "disallowed-client/1.0"),
            Some(&agy_token),
        )
        .await;
    assert_eq!(rejected.status(), StatusCode::FORBIDDEN);
}

/// 验证本地估算函数对空消息、UTF-8/CJK/Emoji、`system`、`tools` 与大图片 base64 的确定性与安全性。
/// @return 测试成功无返回值。
#[test]
fn count_tokens_agy_estimator_handles_utf8_cjk_tools_system_and_media_safely() {
    let empty = json!({"model": "gemini-4-neon", "messages": []});
    assert_eq!(super::estimate_agy_count_tokens(&empty), 1);

    let ascii = json!({
        "model": "gemini-4-neon",
        "messages": [{"role": "user", "content": "hello world"}]
    });
    let ascii_tokens = super::estimate_agy_count_tokens(&ascii);
    assert_eq!(ascii_tokens, super::estimate_agy_count_tokens(&ascii));
    assert!(ascii_tokens > 1);

    let cjk = json!({
        "model": "gemini-4-neon",
        "messages": [{"role": "user", "content": "你好世界，请分析这段多字节文本🦀🚀"}]
    });
    let cjk_tokens = super::estimate_agy_count_tokens(&cjk);
    assert!(cjk_tokens > ascii_tokens);

    let mut with_system = cjk.clone();
    with_system["system"] = json!("系统提示：输出中文技术摘要");
    let with_system_tokens = super::estimate_agy_count_tokens(&with_system);
    assert!(with_system_tokens > cjk_tokens);

    let mut with_tools = with_system.clone();
    with_tools["tools"] = json!([{
        "name": "Read",
        "description": "读取指定路径文件",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"]
        }
    }]);
    let with_tools_tokens = super::estimate_agy_count_tokens(&with_tools);
    assert!(with_tools_tokens > with_system_tokens);

    // 大体积 base64 图片按固定图片权重估算，不把 base64 文本误算成数万 token。
    let large_base64 = "A".repeat(120_000);
    let with_image = json!({
        "model": "gemini-4-neon",
        "messages": [{
            "role": "user",
            "content": [{
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": large_base64}
            }]
        }]
    });
    let image_tokens = super::estimate_agy_count_tokens(&with_image);
    assert!((1024..2048).contains(&image_tokens));

    // 大体积 base64 视频（type=video 与 type=document）同样按有界体积估算，不按字符计数撑爆上下文。
    let huge_video_b64 = "A".repeat(4_000_000);
    for block in [
        json!({"type": "video", "source": {"type": "base64", "media_type": "video/mp4", "data": huge_video_b64}}),
        json!({"type": "document", "source": {"type": "base64", "media_type": "video/webm", "data": huge_video_b64}}),
    ] {
        let with_video = json!({
            "model": "gemini-4-neon",
            "messages": [{"role": "user", "content": [block]}]
        });
        let video_tokens = super::estimate_agy_count_tokens(&with_video);
        assert!(
            (256..=8300).contains(&video_tokens),
            "大视频估算应保持有界，实际={video_tokens}"
        );
    }
}

#[test]
fn assistant_prefill_intercept_matches_enabled_model_and_last_assistant() {
    let body = json!({
        "model": "claude-opus-4-8",
        "stream": false,
        "messages": [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "{"}
        ]
    });

    assert!(should_intercept_assistant_prefill(
        &body,
        &assistant_prefill_config(true)
    ));
}

#[test]
fn assistant_prefill_intercept_ignores_disabled_unmatched_or_last_user() {
    let last_assistant = json!({
        "model": "claude-opus-4-8",
        "messages": [{"role": "assistant", "content": "prefill"}]
    });
    let unmatched_model = json!({
        "model": "claude-sonnet-4-5",
        "messages": [{"role": "assistant", "content": "prefill"}]
    });
    let last_user = json!({
        "model": "claude-opus-4-8",
        "messages": [{"role": "user", "content": "go"}]
    });

    assert!(!should_intercept_assistant_prefill(
        &last_assistant,
        &assistant_prefill_config(false)
    ));
    assert!(!should_intercept_assistant_prefill(
        &unmatched_model,
        &assistant_prefill_config(true)
    ));
    assert!(!should_intercept_assistant_prefill(
        &last_user,
        &assistant_prefill_config(true)
    ));
}

#[test]
fn assistant_prefill_intercept_body_uses_stable_error_code() {
    let body = assistant_prefill_intercept_body("claude-opus-4-8");

    assert_eq!(body["error"]["type"], "invalid_request_error");
    assert_eq!(body["error"]["code"], "assistant_prefill_intercepted");
    assert_eq!(body["model"], "claude-opus-4-8");
}

#[test]
fn buffered_error_body_decodes_gzip_before_removing_encoding_header() {
    let body = br#"{"type":"error","error":{"message":"prompt is too long"}}"#;
    let mut encoder = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
    encoder.write_all(body).expect("write gzip");
    let compressed = encoder.finish().expect("finish gzip");
    let mut headers = HeaderMap::new();
    headers.insert(CONTENT_ENCODING, "gzip".parse().unwrap());
    headers.insert(
        "content-length",
        compressed.len().to_string().parse().unwrap(),
    );

    let (downstream_body, remove_transport_headers) =
        buffered_error_body_for_downstream(bytes::Bytes::from(compressed), &headers);

    assert!(remove_transport_headers);
    assert_eq!(downstream_body.as_ref(), body);
}

#[test]
fn buffered_success_body_decodes_gzip_before_removing_encoding_header() {
    let body = br#"{"type":"message","content":[{"type":"text","text":"ok"}]}"#;
    let mut encoder = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
    encoder.write_all(body).expect("write gzip");
    let compressed = encoder.finish().expect("finish gzip");
    let mut headers = HeaderMap::new();
    headers.insert(CONTENT_ENCODING, "gzip".parse().unwrap());
    headers.insert("transfer-encoding", "chunked".parse().unwrap());

    let (downstream_body, remove_transport_headers) =
        buffered_response_body_for_downstream(bytes::Bytes::from(compressed), &headers);

    assert!(remove_transport_headers);
    assert_eq!(downstream_body.as_ref(), body);
}

#[test]
fn buffered_error_body_keeps_encoding_header_for_unknown_encoding() {
    let body = bytes::Bytes::from_static(b"encoded-body");
    let mut headers = HeaderMap::new();
    headers.insert(CONTENT_ENCODING, "customzip".parse().unwrap());

    let (downstream_body, remove_transport_headers) =
        buffered_error_body_for_downstream(body.clone(), &headers);

    assert!(!remove_transport_headers);
    assert_eq!(downstream_body, body);
}

#[test]
fn rate_limit_request_log_redacts_free_text_token_values() {
    let redacted = redact_sensitive_text(
        "authorization: Bearer raw-token token: raw-token-2 password=raw-password",
    );

    assert!(redacted.contains("***REDACTED***"));
    assert!(!redacted.contains("raw-token"));
    assert!(!redacted.contains("raw-token-2"));
    assert!(!redacted.contains("raw-password"));
}

#[test]
fn truncate_log_text_handles_zero_limit() {
    assert_eq!(truncate_log_text("hello", 0), "");
    assert_eq!(truncate_log_text("hello", 3), "hel...<truncated>");
}

#[tokio::test]
async fn stable_stream_logs_distinguish_body_error_timeout_eof_and_drop() {
    let (subscriber, output) = crate::service::stream_error::test_support::capture();
    let _guard = tracing::subscriber::set_default(subscriber);
    let config = StreamStabilityConfig {
        keepalive_enabled: false,
        keepalive_interval: Duration::from_millis(10),
        upstream_idle_timeout: Duration::from_millis(20),
    };
    let (tx, rx) = mpsc::channel::<Result<Bytes, std::io::Error>>(4);
    tx.send(Ok(Bytes::from_static(b"private response text")))
        .await
        .unwrap();
    tx.send(Err(std::io::Error::new(
        std::io::ErrorKind::ConnectionReset,
        "http://user:synthetic-secret@proxy.example/private",
    )))
    .await
    .unwrap();
    let mut stream = Box::pin(stable_upstream_stream(
        ReceiverStream::new(rx),
        "1".into(),
        Some("req_error".into()),
        config,
    ));
    assert_eq!(
        stream.next().await.unwrap().unwrap(),
        "private response text"
    );
    assert!(stream.next().await.unwrap().is_err());
    drop(stream);
    drop(tx);

    let (tx, rx) = mpsc::channel::<Result<Bytes, std::io::Error>>(1);
    let mut stream = Box::pin(stable_upstream_stream(
        ReceiverStream::new(rx),
        "1".into(),
        Some("req_timeout".into()),
        config,
    ));
    assert_eq!(
        stream.next().await.unwrap().unwrap_err().kind(),
        std::io::ErrorKind::TimedOut
    );
    drop(stream);
    drop(tx);

    let (tx, rx) = mpsc::channel::<Result<Bytes, std::io::Error>>(1);
    tx.send(Ok(Bytes::from_static(b"abc"))).await.unwrap();
    let mut stream = Box::pin(stable_upstream_stream(
        ReceiverStream::new(rx),
        "1".into(),
        Some("req_drop".into()),
        config,
    ));
    stream.next().await.unwrap().unwrap();
    drop(stream);
    assert!(tx.is_closed());

    let stream = futures_util::stream::empty::<Result<Bytes, std::io::Error>>();
    let mut stream = Box::pin(stable_upstream_stream(
        stream,
        "1".into(),
        Some("req_eof".into()),
        config,
    ));
    assert!(stream.next().await.is_none());
    drop(stream);
    let logs = String::from_utf8(output.lock().unwrap().clone()).unwrap();
    for reason in [
        "upstream_body_error",
        "local_upstream_idle_timeout",
        "downstream_body_dropped",
        "upstream_eof",
    ] {
        assert!(logs.contains(reason), "缺少结束原因 {reason}: {logs}");
    }
    assert!(logs.contains("ConnectionReset"));
    assert!(logs.contains("bytes=3"));
    assert_eq!(logs.matches("downstream_body_dropped").count(), 1);
    assert!(!logs.contains("synthetic-secret"));
    assert!(!logs.contains("private response text"));
}

#[tokio::test]
async fn stable_stream_keepalive_is_not_emitted_before_first_upstream_chunk() {
    let (_tx, rx) = mpsc::channel::<Result<Bytes, Infallible>>(4);
    let mut stream = Box::pin(stable_upstream_stream(
        ReceiverStream::new(rx),
        "测试账号".into(),
        Some("req_first_byte".into()),
        StreamStabilityConfig {
            keepalive_enabled: true,
            keepalive_interval: Duration::from_millis(10),
            upstream_idle_timeout: Duration::from_millis(80),
        },
    ));

    let next = tokio::time::timeout(Duration::from_millis(30), stream.next()).await;

    assert!(next.is_err());
    let timeout = stream
        .next()
        .await
        .expect("first byte timeout item")
        .expect_err("first byte timeout");
    assert_eq!(timeout.kind(), std::io::ErrorKind::TimedOut);
    assert_eq!(timeout.to_string(), "upstream first byte timeout");
}

#[tokio::test]
async fn stable_stream_keepalive_emits_comment_after_first_chunk_idle() {
    let (tx, rx) = mpsc::channel::<Result<Bytes, Infallible>>(4);
    tx.send(Ok(Bytes::from_static(b"data: first\n\n")))
        .await
        .expect("send first chunk");
    let mut stream = Box::pin(stable_upstream_stream(
        ReceiverStream::new(rx),
        "测试账号".into(),
        Some("req_keepalive".into()),
        StreamStabilityConfig {
            keepalive_enabled: true,
            keepalive_interval: Duration::from_millis(10),
            upstream_idle_timeout: Duration::from_millis(80),
        },
    ));

    let first = stream
        .next()
        .await
        .expect("first item")
        .expect("first chunk");
    let keepalive = stream
        .next()
        .await
        .expect("keepalive item")
        .expect("keepalive chunk");

    assert_eq!(first, Bytes::from_static(b"data: first\n\n"));
    assert_eq!(keepalive, Bytes::from_static(STREAM_KEEPALIVE_BYTES));
}

#[tokio::test]
async fn stable_stream_preserves_safeguard_results_event() {
    let event = Bytes::from_static(
        br#"event: message_delta
data: {"type":"message_delta","delta":{"safeguard_results":[{"type":"dangerous_tool_use","status":{"type":"available","tool_uses":{"toolu_1":{"type":"evaluated","outcome":"not_flagged"}}}}]}}

"#,
    );
    let (tx, rx) = mpsc::channel::<Result<Bytes, Infallible>>(1);
    tx.send(Ok(event.clone()))
        .await
        .expect("send safeguard event");
    drop(tx);
    let mut stream = Box::pin(stable_upstream_stream(
        ReceiverStream::new(rx),
        "测试账号".into(),
        Some("req_safeguard".into()),
        StreamStabilityConfig {
            keepalive_enabled: false,
            keepalive_interval: Duration::from_millis(10),
            upstream_idle_timeout: Duration::from_secs(1),
        },
    ));

    let forwarded = stream
        .next()
        .await
        .expect("safeguard event item")
        .expect("safeguard event chunk");

    assert_eq!(forwarded, event);
    assert!(stream.next().await.is_none());
}

#[tokio::test]
async fn stable_stream_keepalive_still_times_out_by_upstream_idle_deadline() {
    let (tx, rx) = mpsc::channel::<Result<Bytes, Infallible>>(4);
    tx.send(Ok(Bytes::from_static(b"data: first\n\n")))
        .await
        .expect("send first chunk");
    let mut stream = Box::pin(stable_upstream_stream(
        ReceiverStream::new(rx),
        "测试账号".into(),
        Some("req_idle".into()),
        StreamStabilityConfig {
            keepalive_enabled: true,
            keepalive_interval: Duration::from_millis(10),
            upstream_idle_timeout: Duration::from_millis(35),
        },
    ));

    let first = stream
        .next()
        .await
        .expect("first item")
        .expect("first chunk");
    let keepalive = stream
        .next()
        .await
        .expect("keepalive item")
        .expect("keepalive chunk");
    let mut keepalive_count = 1;
    let idle_result = loop {
        let item = stream.next().await.expect("idle timeout item");
        match item {
            Ok(bytes) => {
                assert_eq!(bytes, Bytes::from_static(STREAM_KEEPALIVE_BYTES));
                keepalive_count += 1;
            }
            Err(err) => break err,
        }
    };

    assert_eq!(first, Bytes::from_static(b"data: first\n\n"));
    assert_eq!(keepalive, Bytes::from_static(STREAM_KEEPALIVE_BYTES));
    assert!(keepalive_count >= 1);
    assert_eq!(idle_result.kind(), std::io::ErrorKind::TimedOut);
    assert_eq!(idle_result.to_string(), "upstream stream idle timeout");
}

#[tokio::test]
async fn stable_stream_keepalive_disabled_keeps_waiting_until_idle_timeout() {
    let (tx, rx) = mpsc::channel::<Result<Bytes, Infallible>>(4);
    tx.send(Ok(Bytes::from_static(b"data: first\n\n")))
        .await
        .expect("send first chunk");
    let mut stream = Box::pin(stable_upstream_stream(
        ReceiverStream::new(rx),
        "测试账号".into(),
        Some("req_disabled".into()),
        StreamStabilityConfig {
            keepalive_enabled: false,
            keepalive_interval: Duration::from_millis(10),
            upstream_idle_timeout: Duration::from_millis(40),
        },
    ));

    let first = stream
        .next()
        .await
        .expect("first item")
        .expect("first chunk");
    let idle_result = stream.next().await.expect("idle timeout item");

    assert_eq!(first, Bytes::from_static(b"data: first\n\n"));
    assert_eq!(
        idle_result.expect_err("idle timeout").kind(),
        std::io::ErrorKind::TimedOut
    );
}

#[test]
fn upstream_request_id_prefers_request_id_and_hashes_unsafe_values() {
    let mut headers = HeaderMap::new();
    headers.insert("x-request-id", "req_fallback".parse().unwrap());
    headers.insert("request-id", "req_primary".parse().unwrap());
    assert_eq!(
        extract_upstream_request_id(&headers).as_deref(),
        Some("req_primary")
    );

    headers.insert("request-id", "unsafe/request/id".parse().unwrap());
    let sanitized = extract_upstream_request_id(&headers).expect("sanitized request id");
    assert!(sanitized.starts_with("sha256:"));
    assert!(!sanitized.contains("unsafe/request/id"));
}

#[test]
fn cli_bg_status_classifier_mode_accepts_only_supported_values() {
    assert_eq!(
        CliBgStatusClassifierMode::parse("passthrough").unwrap(),
        CliBgStatusClassifierMode::Passthrough
    );
    assert_eq!(
        CliBgStatusClassifierMode::parse("mock").unwrap(),
        CliBgStatusClassifierMode::Mock
    );
    assert!(CliBgStatusClassifierMode::parse("error").is_err());
}

#[test]
fn cli_bg_status_classifier_detector_matches_only_strong_shape() {
    let headers = cli_bg_status_classifier_headers();
    let body = cli_bg_status_classifier_body("working (for 21m)", "文档组还在跑");
    let models = default_cli_bg_status_classifier_config().models;

    assert!(is_cli_bg_status_classifier_request(
        "/v1/messages",
        &headers,
        &body,
        ClientType::ClaudeCode,
        &models
    ));

    let mut wrong_headers = headers.clone();
    wrong_headers.insert("x-app".into(), "cli".into());
    assert!(!is_cli_bg_status_classifier_request(
        "/v1/messages",
        &wrong_headers,
        &body,
        ClientType::ClaudeCode,
        &models
    ));
    assert!(!is_cli_bg_status_classifier_request(
        "/v1/messages/count_tokens",
        &headers,
        &body,
        ClientType::ClaudeCode,
        &models
    ));
    assert!(!is_cli_bg_status_classifier_request(
        "/v1/messages",
        &headers,
        &body,
        ClientType::API,
        &models
    ));

    for model in &models {
        let mut changed = body.clone();
        changed["model"] = json!(model);
        assert!(is_cli_bg_status_classifier_request(
            "/v1/messages",
            &headers,
            &changed,
            ClientType::ClaudeCode,
            &models
        ));
    }

    for model in ["claude-sonnet-4-6", "claude-fable-5-1[1m]"] {
        let mut changed = body.clone();
        changed["model"] = json!(model);
        assert!(!is_cli_bg_status_classifier_request(
            "/v1/messages",
            &headers,
            &changed,
            ClientType::ClaudeCode,
            &models
        ));
    }
    assert!(!is_cli_bg_status_classifier_request(
        "/v1/messages",
        &headers,
        &body,
        ClientType::ClaudeCode,
        &[]
    ));

    let mut streaming = body.clone();
    streaming["stream"] = json!(true);
    assert!(!is_cli_bg_status_classifier_request(
        "/v1/messages",
        &headers,
        &streaming,
        ClientType::ClaudeCode,
        &models
    ));
    let mut non_stream = body.clone();
    non_stream.as_object_mut().unwrap().remove("stream");
    assert!(is_cli_bg_status_classifier_request(
        "/v1/messages",
        &headers,
        &non_stream,
        ClientType::ClaudeCode,
        &models
    ));
    non_stream["stream"] = serde_json::Value::Null;
    assert!(!is_cli_bg_status_classifier_request(
        "/v1/messages",
        &headers,
        &non_stream,
        ClientType::ClaudeCode,
        &models
    ));

    let mut wrong_tokens = body.clone();
    wrong_tokens["max_tokens"] = json!(3073);
    assert!(!is_cli_bg_status_classifier_request(
        "/v1/messages",
        &headers,
        &wrong_tokens,
        ClientType::ClaudeCode,
        &models
    ));

    let mut missing_system_marker = body.clone();
    missing_system_marker["system"][0]["text"] = json!("generic classifier prompt");
    assert!(!is_cli_bg_status_classifier_request(
        "/v1/messages",
        &headers,
        &missing_system_marker,
        ClientType::ClaudeCode,
        &models
    ));

    let mut missing_user_marker = body.clone();
    missing_user_marker["messages"][0]["content"] = json!("Current state: working");
    assert!(!is_cli_bg_status_classifier_request(
        "/v1/messages",
        &headers,
        &missing_user_marker,
        ClientType::ClaudeCode,
        &models
    ));

    let mut multiple_system_blocks = body.clone();
    multiple_system_blocks["system"]
        .as_array_mut()
        .unwrap()
        .push(json!({"type": "text", "text": "extra"}));
    assert!(!is_cli_bg_status_classifier_request(
        "/v1/messages",
        &headers,
        &multiple_system_blocks,
        ClientType::ClaudeCode,
        &models
    ));

    let mut multiple_messages = body.clone();
    multiple_messages["messages"]
        .as_array_mut()
        .unwrap()
        .push(json!({"role": "assistant", "content": "copied prompt"}));
    assert!(!is_cli_bg_status_classifier_request(
        "/v1/messages",
        &headers,
        &multiple_messages,
        ClientType::ClaudeCode,
        &models
    ));

    let mut multiple_user_blocks = body.clone();
    multiple_user_blocks["messages"][0]["content"] = json!([
        {"type": "text", "text": body["messages"][0]["content"]},
        {"type": "text", "text": "copied transcript"}
    ]);
    assert!(!is_cli_bg_status_classifier_request(
        "/v1/messages",
        &headers,
        &multiple_user_blocks,
        ClientType::ClaudeCode,
        &models
    ));

    assert!(!is_cli_bg_status_classifier_request(
        "/v1/messages",
        &headers,
        &classifier_body(256, "<block> immediately"),
        ClientType::ClaudeCode,
        &models
    ));
}
