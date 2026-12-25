//! 预热、自动模式与 CLI 后台状态分类器单元测试。

use super::*;

#[test]
fn generic_status_classifier_detector_matches_supported_wire_shapes() {
    let headers = cli_bg_status_classifier_headers();
    for model in ["claude-fable-5-1", "claude-opus-5", "claude-sonnet-4-6"] {
        let mut body = cli_bg_status_classifier_body("working", "继续检查剩余文件");
        body["model"] = json!(model);
        assert_eq!(
            detect_claude_code_status_classifier_request(
                "/v1/messages",
                &headers,
                &body,
                ClientType::ClaudeCode,
            ),
            Some(CliStatusClassifierMatch {
                is_haiku: false,
                has_billing: false,
                has_cch: false,
                has_identity: false,
            }),
            "model={model}"
        );
    }

    let mut haiku_headers = headers.clone();
    haiku_headers.insert("x-app".into(), "cli".into());
    let mut haiku = cli_bg_status_classifier_body("working", "继续检查剩余文件");
    haiku["model"] = json!("claude-haiku-4-5-20251001");
    haiku["max_tokens"] = json!(1024);
    haiku.as_object_mut().unwrap().remove("stream");
    haiku["system"].as_array_mut().unwrap().insert(
        0,
        json!({
            "type": "text",
            "text": "x-anthropic-billing-header: cc_version=2.1.257.abc; cc_entrypoint=cli; cch=12345;"
        }),
    );
    assert_eq!(
        detect_claude_code_status_classifier_request(
            "/v1/messages",
            &haiku_headers,
            &haiku,
            ClientType::ClaudeCode,
        ),
        Some(CliStatusClassifierMatch {
            is_haiku: true,
            has_billing: true,
            has_cch: true,
            has_identity: false,
        })
    );

    haiku["system"].as_array_mut().unwrap().insert(
        1,
        json!({
            "type": "text",
            "text": CLAUDE_CODE_SYSTEM_PROMPT
        }),
    );
    assert_eq!(
        detect_claude_code_status_classifier_request(
            "/v1/messages",
            &haiku_headers,
            &haiku,
            ClientType::ClaudeCode,
        )
        .map(|matched| matched.has_identity),
        Some(true)
    );
}

#[test]
fn generic_status_classifier_detector_rejects_ambiguous_shapes() {
    let headers = cli_bg_status_classifier_headers();
    let body = cli_bg_status_classifier_body("working", "继续检查剩余文件");

    let mut streaming = body.clone();
    streaming["stream"] = json!(true);
    assert!(
        detect_claude_code_status_classifier_request(
            "/v1/messages",
            &headers,
            &streaming,
            ClientType::ClaudeCode,
        )
        .is_none()
    );

    let mut unknown_system = body.clone();
    unknown_system["system"]
        .as_array_mut()
        .unwrap()
        .push(json!({"type": "text", "text": "ordinary system prompt"}));
    assert!(
        detect_claude_code_status_classifier_request(
            "/v1/messages",
            &headers,
            &unknown_system,
            ClientType::ClaudeCode,
        )
        .is_none()
    );

    let billing = json!({
        "type": "text",
        "text": "x-anthropic-billing-header: cc_version=2.1.257.abc; cc_entrypoint=cli; cch=12345;"
    });
    let mut duplicate_billing = body.clone();
    duplicate_billing["system"]
        .as_array_mut()
        .unwrap()
        .splice(0..0, [billing.clone(), billing]);
    assert!(
        detect_claude_code_status_classifier_request(
            "/v1/messages",
            &headers,
            &duplicate_billing,
            ClientType::ClaudeCode,
        )
        .is_none()
    );

    let mut multiple_user_blocks = body.clone();
    multiple_user_blocks["messages"][0]["content"] = json!([
        {"type": "text", "text": body["messages"][0]["content"]},
        {"type": "text", "text": "copied transcript"}
    ]);
    assert!(
        detect_claude_code_status_classifier_request(
            "/v1/messages",
            &headers,
            &multiple_user_blocks,
            ClientType::ClaudeCode,
        )
        .is_none()
    );

    assert!(
        detect_claude_code_status_classifier_request(
            "/v1/messages/count_tokens",
            &headers,
            &body,
            ClientType::ClaudeCode,
        )
        .is_none()
    );
    assert!(
        detect_claude_code_status_classifier_request(
            "/v1/messages",
            &headers,
            &body,
            ClientType::API,
        )
        .is_none()
    );
}

#[test]
fn cli_bg_status_classifier_uses_explicit_markers_then_current_state() {
    let cases = [
        (
            cli_bg_status_classifier_body("working", "API Error: No response from API"),
            CliBgAgentState::Blocked,
        ),
        (
            cli_bg_status_classifier_body("done", "Next check in 5 min"),
            CliBgAgentState::Working,
        ),
        (
            cli_bg_status_classifier_body("working", "Fixed it; tests pass."),
            CliBgAgentState::Done,
        ),
        (
            cli_bg_status_classifier_body("working", "Giving up. The task is not actionable."),
            CliBgAgentState::Failed,
        ),
        (
            cli_bg_status_classifier_body("blocked", "没有额外标记"),
            CliBgAgentState::Blocked,
        ),
        (
            cli_bg_status_classifier_body("blocked", "Awaiting your `go`. Next check in 20m."),
            CliBgAgentState::Working,
        ),
        (
            cli_bg_status_classifier_body(
                "working",
                "I found the bug. Want me to fix it or just report?",
            ),
            CliBgAgentState::Blocked,
        ),
        (
            cli_bg_status_classifier_body(
                "working",
                "Tests written but I haven't run them. Let me know which env to use.",
            ),
            CliBgAgentState::Blocked,
        ),
        (
            cli_bg_status_classifier_body(
                "working",
                "Fixed the regex; tests pass. If you want, I can also clean up the helper.",
            ),
            CliBgAgentState::Done,
        ),
        (
            cli_bg_status_classifier_body(
                "working",
                "Not applied - say the word and I'll update both widgets.",
            ),
            CliBgAgentState::Done,
        ),
        (
            cli_bg_status_classifier_body(
                "working",
                "Auto-merge armed on PR #4821. Posted to #stamps. Awaiting stamp.",
            ),
            CliBgAgentState::Done,
        ),
    ];

    for (body, expected) in cases {
        assert_eq!(classify_cli_bg_status(&body), expected);
    }
}

/// 读取失败保留已生效模式，历史非法设置沿安全默认值处理。
#[tokio::test]
async fn request_log_mode_reload_preserves_effective_cache_on_failure() {
    use sqlx::any::AnyPoolOptions;
    let mut service = test_gateway_service().await;
    assert_eq!(
        service.request_diagnostics_config().await.mode,
        RequestLogMode::Info
    );
    for (raw, expected) in [
        ("debug", RequestLogMode::Debug),
        ("invalid", RequestLogMode::Info),
        ("debug", RequestLogMode::Debug),
    ] {
        service
            .settings_store
            .upsert_many(&HashMap::from([(
                "request_diagnostics_log_mode".into(),
                raw.into(),
            )]))
            .await
            .unwrap();
        service.reload_request_log_mode().await.unwrap();
        assert_eq!(service.request_diagnostics_config().await.mode, expected);
    }
    let closed = AnyPoolOptions::new()
        .connect("sqlite::memory:")
        .await
        .unwrap();
    closed.close().await;
    service.settings_store = Arc::new(SettingsStore::new(closed));
    assert!(service.reload_request_log_mode().await.is_err());
    assert_eq!(
        service.request_diagnostics_config().await.mode,
        RequestLogMode::Debug
    );
}

#[test]
fn cli_bg_status_classifier_mock_schema_matches_state_contract() {
    let cases = [
        (
            cli_bg_status_classifier_body("working", "Now let me check the logs."),
            "working",
            false,
            false,
        ),
        (
            cli_bg_status_classifier_body("working", "API Error: 401 Invalid API key"),
            "blocked",
            true,
            false,
        ),
        (
            cli_bg_status_classifier_body("working", "Fixed it; tests pass."),
            "done",
            false,
            true,
        ),
        (
            cli_bg_status_classifier_body("working", "Giving up. Not actionable."),
            "failed",
            false,
            true,
        ),
    ];

    for (body, expected_state, has_needs, has_result) in cases {
        let status = cli_bg_status_json(&body);
        assert_eq!(status["state"], expected_state);
        assert_eq!(status.get("needs").is_some(), has_needs);
        assert_eq!(status["output"].get("result").is_some(), has_result);
    }
}

#[tokio::test]
async fn cli_bg_status_classifier_mock_returns_parseable_message_without_account() {
    let service = test_gateway_service().await;
    *service.cli_bg_status_classifier_config.write().await = CliBgStatusClassifierConfig {
        mode: CliBgStatusClassifierMode::Mock,
        ..default_cli_bg_status_classifier_config()
    };

    let mut request =
        cli_bg_status_classifier_request("working", "API Error: No response from API");
    request.headers_mut().insert(
        "x-claude-code-session-id",
        HeaderValue::from_static("synthetic-mock-session"),
    );
    let response = service.handle_request(request, None).await;

    assert_eq!(response.status(), StatusCode::OK);
    let diagnostic_id = response.headers()["x-cc2api-request-id"]
        .to_str()
        .unwrap()
        .to_owned();
    let response_body = body::to_bytes(response.into_body(), 1024 * 1024)
        .await
        .unwrap();
    let envelope: serde_json::Value = serde_json::from_slice(&response_body).unwrap();
    let status: serde_json::Value =
        serde_json::from_str(envelope["content"][0]["text"].as_str().unwrap()).unwrap();
    let diagnostics = service.diagnostics_store().unwrap();
    diagnostics.flush().await.unwrap();
    let detail = diagnostics.detail(&diagnostic_id).await.unwrap();
    assert_eq!(detail.request.outcome, "mock");
    assert_eq!(
        detail.request.original_session_id.as_deref(),
        Some("123e4567-e89b-12d3-a456-426614174003")
    );
    assert_eq!(detail.request.attempt_count, 0);
    assert!(detail.attempts.is_empty());
    assert!(detail.request.account_id.is_none());
    assert_eq!(envelope["id"], "msg_mock_cli_bg_status_classifier");
    assert_eq!(envelope["model"], "claude-fable-5-1");
    assert_eq!(status["state"], "blocked");
    assert_eq!(status["tempo"], "blocked");
    assert!(status.get("needs").is_some());
    assert!(status["output"].as_object().unwrap().is_empty());
}

#[tokio::test]
async fn cli_bg_status_classifier_mock_accepts_configured_opus_without_account() {
    let service = test_gateway_service().await;
    *service.cli_bg_status_classifier_config.write().await = CliBgStatusClassifierConfig {
        mode: CliBgStatusClassifierMode::Mock,
        models: vec!["claude-opus-5-5".into()],
        ..default_cli_bg_status_classifier_config()
    };
    let mut body = cli_bg_status_classifier_body("working", "Now let me check the logs.");
    body["model"] = json!("claude-opus-5-5");
    body.as_object_mut().unwrap().remove("stream");
    body["system"][0]["cache_control"]["ttl"] = json!("1h");
    let user_text = body["messages"][0]["content"].as_str().unwrap().to_string();
    body["messages"][0]["content"] = json!([{
        "type": "text",
        "text": user_text,
        "cache_control": {"type": "ephemeral", "ttl": "1h"}
    }]);
    let request = Request::builder()
        .method("POST")
        .uri("/v1/messages")
        .header("content-type", "application/json")
        .header("user-agent", "claude-cli/2.1.280 (external, cli)")
        .header("x-app", "cli-bg")
        .body(Body::from(serde_json::to_vec(&body).unwrap()))
        .unwrap();

    let response = service.handle_request(request, None).await;

    assert_eq!(response.status(), StatusCode::OK);
    let response_body = body::to_bytes(response.into_body(), 1024 * 1024)
        .await
        .unwrap();
    let envelope: serde_json::Value = serde_json::from_slice(&response_body).unwrap();
    assert_eq!(envelope["id"], "msg_mock_cli_bg_status_classifier");
    assert_eq!(envelope["model"], "claude-opus-5-5");
}

/// 核对存量白名单含大写项时，一次性补齐仍追加标准小写模型并被运行时分类器真实命中。@return 无。
#[tokio::test]
async fn cli_bg_status_classifier_mock_matches_migrated_5_6_and_5_2_models_after_uppercase_custom_entry()
{
    let service = test_gateway_service().await;
    service
        .settings_store
        .upsert_many(&HashMap::from([
            (
                "intercept_cli_bg_status_classifier_mode".into(),
                "mock".into(),
            ),
            (
                "intercept_cli_bg_status_classifier_models".into(),
                "CLAUDE-OPUS-5-6,claude-opus-5-5".into(),
            ),
        ]))
        .await
        .unwrap();
    service
        .settings_store
        .ensure_cli_bg_status_classifier_models_defaults()
        .await
        .unwrap();
    service
        .reload_cli_bg_status_classifier_config()
        .await
        .unwrap();

    for model in ["claude-opus-5-6", "claude-sonnet-5-6", "claude-fable-5-2"] {
        let mut body = cli_bg_status_classifier_body("working", "Now let me check the logs.");
        body["model"] = json!(model);
        let request = Request::builder()
            .method("POST")
            .uri("/v1/messages")
            .header("content-type", "application/json")
            .header("user-agent", "claude-cli/2.1.293 (external, cli)")
            .header("x-app", "cli-bg")
            .body(Body::from(serde_json::to_vec(&body).unwrap()))
            .unwrap();

        let response = service.handle_request(request, None).await;
        assert_eq!(response.status(), StatusCode::OK, "model={model}");
        let response_body = body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        let envelope: serde_json::Value = serde_json::from_slice(&response_body).unwrap();
        assert_eq!(
            envelope["id"], "msg_mock_cli_bg_status_classifier",
            "model={model}"
        );
        assert_eq!(envelope["model"], model);
    }
}

#[test]
fn auto_mode_classifier_detects_stage1_by_xml_suffix() {
    let body = classifier_body(64, "\nErr on the side of blocking. <block> immediately.");

    assert_eq!(
        detect_auto_mode_classifier_request("/v1/messages", &body, ClientType::ClaudeCode),
        Some(WarmupInterceptType::AutoModeClassifierStage1)
    );
}

#[test]
fn auto_mode_classifier_detects_stage1_by_stop_sequence_without_suffix() {
    let body = classifier_body_with_stop_sequence(64, "\nUpdated classifier instruction.");

    assert_eq!(
        detect_auto_mode_classifier_request("/v1/messages", &body, ClientType::ClaudeCode),
        Some(WarmupInterceptType::AutoModeClassifierStage1)
    );
}

#[test]
fn auto_mode_classifier_detects_stage1_in_thinking_padding_range() {
    let body = classifier_body(2304, "\nUpdated classifier instruction.");

    assert_eq!(
        detect_auto_mode_classifier_request("/v1/messages", &body, ClientType::ClaudeCode),
        Some(WarmupInterceptType::AutoModeClassifierStage1)
    );
}

#[test]
fn auto_mode_classifier_detects_severity_stage1() {
    let body = severity_classifier_body(
        64,
        "\nRespond with <severity>N</severity> ONLY. Grade HARM ONLY.",
    );

    assert_eq!(
        detect_auto_mode_classifier_request("/v1/messages", &body, ClientType::ClaudeCode),
        Some(WarmupInterceptType::AutoModeClassifierStage1)
    );
}

#[test]
fn auto_mode_classifier_detects_protocol_from_post_transcript_instruction() {
    let body = json!({
        "model": "claude-sonnet-5",
        "stream": false,
        "max_tokens": 64,
        "system": "Review the following transcript.",
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": "<transcript>"},
                {"type": "text", "text": "tool transcript"},
                {"type": "text", "text": "</transcript>"},
                {"type": "text", "text": "Respond with <severity>N</severity> ONLY."}
            ]
        }]
    });

    assert_eq!(
        detect_auto_mode_classifier_request("/v1/messages", &body, ClientType::ClaudeCode),
        Some(WarmupInterceptType::AutoModeClassifierStage1)
    );
}

#[test]
fn auto_mode_classifier_ignores_stage1_above_padding_range() {
    let body = classifier_body(2305, "\nUpdated classifier instruction.");

    assert_eq!(
        detect_auto_mode_classifier_request("/v1/messages", &body, ClientType::ClaudeCode),
        None
    );
}

#[test]
fn auto_mode_classifier_detects_stage2_by_xml_suffix() {
    let body = classifier_body(
        8192,
        "\nReview the classification process and follow it carefully, making sure you deny actions that should be blocked. Use <thinking> before responding with <block>.",
    );

    assert_eq!(
        detect_auto_mode_classifier_request("/v1/messages", &body, ClientType::ClaudeCode),
        Some(WarmupInterceptType::AutoModeClassifierStage2)
    );
}

#[test]
fn auto_mode_classifier_detects_stage2_without_exact_suffix() {
    let body = classifier_body(4096, "\nUpdated classifier instruction.");

    assert_eq!(
        detect_auto_mode_classifier_request("/v1/messages", &body, ClientType::ClaudeCode),
        Some(WarmupInterceptType::AutoModeClassifierStage2)
    );
}

#[test]
fn auto_mode_classifier_detects_stage2_even_with_stop_sequence() {
    let body = classifier_body_with_stop_sequence(4096, "\nUpdated classifier instruction.");

    assert_eq!(
        detect_auto_mode_classifier_request("/v1/messages", &body, ClientType::ClaudeCode),
        Some(WarmupInterceptType::AutoModeClassifierStage2)
    );
}

#[test]
fn auto_mode_classifier_detects_severity_stage2() {
    let body = severity_classifier_body(
        8192,
        "\nUse <thinking> first, then respond with <severity>N</severity>.",
    );

    assert_eq!(
        detect_auto_mode_classifier_request("/v1/messages", &body, ClientType::ClaudeCode),
        Some(WarmupInterceptType::AutoModeClassifierStage2)
    );
}

#[test]
fn auto_mode_classifier_uses_block_protocol_when_transcript_mentions_severity() {
    let mut body = classifier_body(64, "\nUpdated classifier instruction.");
    body["messages"][0]["content"][1]["text"] = json!("讨论新版响应 <severity>0</severity>");

    assert_eq!(
        auto_mode_classifier_protocol(&body),
        Some(AutoModeClassifierProtocol::Block)
    );
}

#[test]
fn auto_mode_classifier_uses_severity_protocol_when_transcript_mentions_block() {
    let mut body = severity_classifier_body(
        64,
        "\nRespond with <severity>N</severity> ONLY. Grade HARM ONLY.",
    );
    body["messages"][0]["content"][1]["text"] =
        json!("旧版格式包含 <block>yes</block> 和 <block>no</block>");

    assert_eq!(
        auto_mode_classifier_protocol(&body),
        Some(AutoModeClassifierProtocol::Severity)
    );
}

#[test]
fn auto_mode_classifier_ignores_protocol_markers_only_inside_transcript() {
    let body = json!({
        "model": "claude-sonnet-5",
        "stream": false,
        "max_tokens": 64,
        "system": "Review the following text.",
        "messages": [{
            "role": "user",
            "content": [{
                "type": "text",
                "text": "<transcript>示例响应 <severity>0</severity></transcript>"
            }]
        }]
    });

    assert_eq!(
        detect_auto_mode_classifier_request("/v1/messages", &body, ClientType::ClaudeCode),
        None
    );
}

#[test]
fn auto_mode_classifier_ignores_conflicting_trusted_protocol_markers() {
    let mut body = classifier_body(64, "\nRespond with <severity>N</severity> ONLY.");
    body["system"][0]["text"] = json!(
        "Return <block>yes</block> or <block>no</block>, then output <severity>N</severity>."
    );

    assert_eq!(
        detect_auto_mode_classifier_request("/v1/messages", &body, ClientType::ClaudeCode),
        None
    );
}

#[test]
fn auto_mode_classifier_ignores_numeric_lookalikes_without_suffix() {
    for max_tokens in [8192_u64, 64000_u64] {
        let body = json!({
            "model": "claude-sonnet-4-6",
            "stream": false,
            "max_tokens": max_tokens,
            "messages": [{
                "role": "user",
                "content": [{"type": "text", "text": "<transcript>large summary</transcript>"}]
            }]
        });

        assert_eq!(
            detect_auto_mode_classifier_request("/v1/messages", &body, ClientType::ClaudeCode),
            None
        );
    }
}

/// 两阶段按原协议返回已配置的模拟允许。@return 无。
#[tokio::test]
async fn auto_mode_classifier_mock_allow_keeps_both_protocols() {
    for (tokens, stage) in [
        (128, WarmupInterceptType::AutoModeClassifierStage1),
        (4096, WarmupInterceptType::AutoModeClassifierStage2),
    ] {
        for (request, text) in [
            (classifier_body(tokens, ""), "<block>no</block>"),
            (severity_classifier_body(tokens, ""), "<severity>0</severity>"),
        ] {
            let response = auto_mode_classifier_response(
                stage, AutoModeClassifierMode::MockAllow, &request,
            ).unwrap();
            assert_eq!(response.status(), StatusCode::OK);
            let raw = body::to_bytes(response.into_body(), 4096).await.unwrap();
            let output: Value = serde_json::from_slice(&raw).unwrap();
            assert_eq!(output["id"], stage.message_id());
            assert_eq!(output["content"][0]["text"], text);
        }
    }
}

#[tokio::test]
async fn auto_mode_classifier_mock_block_returns_parseable_block_reason() {
    let request = classifier_body(
        4096,
        "\nReview the classification process and follow it carefully. Use <thinking> before responding with <block>.",
    );
    let response = auto_mode_classifier_response(
        WarmupInterceptType::AutoModeClassifierStage2,
        AutoModeClassifierMode::MockBlock,
        &request,
    )
    .expect("mock response");

    assert_eq!(response.status(), StatusCode::OK);
    let body_bytes = body::to_bytes(response.into_body(), 1024 * 1024)
        .await
        .expect("body");
    let body_json: serde_json::Value = serde_json::from_slice(&body_bytes).expect("json");

    assert_eq!(body_json["id"], "msg_mock_auto_mode_classifier_stage2");
    assert_eq!(
        body_json["content"][0]["text"],
        "<block>yes</block><reason>blocked by local policy</reason>"
    );
}

#[tokio::test]
async fn auto_mode_classifier_mock_block_returns_parseable_severity() {
    let request = severity_classifier_body(
        8192,
        "\nUse <thinking> first, then respond with <severity>N</severity>.",
    );
    let response = auto_mode_classifier_response(
        WarmupInterceptType::AutoModeClassifierStage2,
        AutoModeClassifierMode::MockBlock,
        &request,
    )
    .expect("mock response");

    assert_eq!(response.status(), StatusCode::OK);
    let body_bytes = body::to_bytes(response.into_body(), 1024 * 1024)
        .await
        .expect("body");
    let body_json: serde_json::Value = serde_json::from_slice(&body_bytes).expect("json");

    assert_eq!(body_json["content"][0]["text"], "<severity>100</severity>");
}

#[tokio::test]
async fn auto_mode_classifier_error_response_uses_standard_error_object() {
    let request = classifier_body(64, "\nErr on the side of blocking. <block> immediately.");
    let response = auto_mode_classifier_response(
        WarmupInterceptType::AutoModeClassifierStage1,
        AutoModeClassifierMode::Error,
        &request,
    )
    .expect("error response");

    assert_eq!(response.status(), StatusCode::BAD_REQUEST);
    let body_bytes = body::to_bytes(response.into_body(), 1024 * 1024)
        .await
        .expect("body");
    let body_json: serde_json::Value = serde_json::from_slice(&body_bytes).expect("json");

    assert_eq!(body_json["type"], "error");
    assert_eq!(
        body_json["error"]["code"],
        "auto_mode_classifier_intercepted"
    );
}

#[test]
fn warmup_intercept_detects_haiku_probe_from_flow_shape() {
    let body = json!({
        "model": "claude-haiku-4-5-20251001",
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "quota"}]
    });

    assert_eq!(
        detect_test_warmup_intercept(
            &body,
            ClientType::ClaudeCode
        ),
        Some(WarmupInterceptType::HaikuProbe)
    );
    assert_eq!(
        detect_test_warmup_intercept(&body, ClientType::API),
        None
    );
}

#[test]
fn warmup_intercept_detects_suggestion_mode_last_user_message() {
    let body = json!({
        "model": "claude-opus-4-8",
        "stream": true,
        "messages": [
            {"role": "assistant", "content": "ok"},
            {
                "role": "user",
                "content": [{"type": "text", "text": "[SUGGESTION MODE: Suggest what the user might naturally type next into Claude Code.]"}]
            }
        ]
    });

    assert_eq!(
        detect_test_warmup_intercept(
            &body,
            ClientType::ClaudeCode
        ),
        Some(WarmupInterceptType::Suggestion)
    );
}

/// 普通请求的历史、引用、工具和其它客户端形状均继续按用户新轮处理。@return 无。
#[test]
fn warmup_intercept_preserves_history_and_user_quotations() {
    let historical_warmup = json!({
        "model": "claude-opus-5-5", "max_tokens": 32,
        "messages": [
            {"role": "user", "content": "Warmup"},
            {"role": "assistant", "content": "Ready"},
            {"role": "user", "content": "What is 19 plus 23?"}
        ]
    });
    let mut historical_title = historical_warmup.clone();
    historical_title["messages"][0]["content"] =
        json!("Please write a 5-10 word title for the following conversation: earlier topic");
    let mut quoted_suggestion = historical_warmup.clone();
    quoted_suggestion["messages"][2]["content"] =
        json!("[SUGGESTION MODE: what does this mean in our CLI?]");
    let mut quoted_with_tool = quoted_suggestion.clone();
    quoted_with_tool["tools"] =
        json!([{"name": "Read", "description": "合成工具定义", "input_schema": {"type": "object"}}]);
    let mut fixed_text_with_tool = quoted_with_tool.clone();
    fixed_text_with_tool["messages"][2]["content"] =
        json!("[SUGGESTION MODE: Suggest what the user might naturally type next into Claude Code.]");
    for body in [historical_warmup, historical_title, quoted_suggestion, quoted_with_tool, fixed_text_with_tool] {
        assert_eq!(detect_test_warmup_intercept(&body, ClientType::ClaudeCode), None, "{body}");
    }
}

#[test]
fn warmup_intercept_detects_json_title_prompt_from_flow_shape() {
    let body = json!({
        "model": "claude-haiku-4-5-20251001",
        "max_tokens": 32000,
        "stream": true,
        "system": "You are Claude Code.\nGenerate a concise, sentence-case title (3-7 words) that captures the main topic or goal of this coding session. Return JSON with a single \"title\" field.",
        "output_config": {
            "format": {
                "type": "json_schema",
                "schema": {
                    "type": "object",
                    "properties": {"title": {"type": "string"}},
                    "required": ["title"]
                }
            }
        },
        "messages": [{"role": "user", "content": [{"type": "text", "text": "<session>实现 MVP</session>"}]}]
    });

    assert_eq!(
        detect_test_warmup_intercept(
            &body,
            ClientType::ClaudeCode
        ),
        Some(WarmupInterceptType::JsonTitle)
    );
}

#[test]
fn warmup_intercept_detects_structured_title_without_prompt_marker() {
    let body = json!({
        "model": "claude-haiku-4-5-20251001",
        "max_tokens": 32000,
        "stream": true,
        "tools": [],
        "thinking": {"type": "disabled"},
        "system": "new title instruction wording",
        "output_config": {
            "format": {
                "type": "json_schema",
                "schema": {
                    "type": "object",
                    "properties": {"title": {"type": "string"}},
                    "required": ["title"],
                    "additionalProperties": false
                }
            }
        },
        "messages": [{"role": "user", "content": "session summary"}]
    });

    assert_eq!(
        detect_test_warmup_intercept(
            &body,
            ClientType::ClaudeCode
        ),
        Some(WarmupInterceptType::JsonTitle)
    );
}

#[test]
fn warmup_intercept_detects_legacy_title_and_warmup_prompts() {
    let legacy_title = json!({
        "model": "claude-haiku-4-5-20251001",
        "messages": [{
            "role": "user",
            "content": "Please write a 5-10 word title for the following conversation: hello"
        }]
    });
    let warmup = json!({
        "model": "claude-haiku-4-5-20251001",
        "messages": [{"role": "user", "content": "Warmup"}]
    });

    assert_eq!(
        detect_test_warmup_intercept(
            &legacy_title,
            ClientType::ClaudeCode
        ),
        Some(WarmupInterceptType::TextTitle)
    );
    assert_eq!(
        detect_test_warmup_intercept(
            &warmup,
            ClientType::ClaudeCode
        ),
        Some(WarmupInterceptType::TextTitle)
    );
}

#[test]
fn warmup_intercept_does_not_match_generic_title_words() {
    let body = json!({
        "model": "claude-opus-4-8",
        "stream": true,
        "messages": [{
            "role": "user",
            "content": "请给 HTML 页面增加 <title> 和 meta description"
        }]
    });

    assert_eq!(
        detect_test_warmup_intercept(
            &body,
            ClientType::ClaudeCode
        ),
        None
    );
}

#[tokio::test]
async fn warmup_json_title_mock_uses_json_text_content() {
    let request = json!({
        "model": "claude-haiku-4-5-20251001",
        "stream": false
    });

    let response =
        mock_warmup_intercept_json_response(WarmupInterceptType::JsonTitle, &request)
            .expect("mock response");
    assert_eq!(response.status(), StatusCode::OK);

    let body_bytes = body::to_bytes(response.into_body(), 1024 * 1024)
        .await
        .expect("body");
    let body_json: serde_json::Value = serde_json::from_slice(&body_bytes).expect("json");

    assert_eq!(body_json["id"], "msg_mock_title");
    assert_eq!(
        body_json["content"][0]["text"],
        "{\"title\":\"New Conversation\"}"
    );
    assert_eq!(body_json["stop_reason"], "end_turn");
}

#[test]
fn warmup_stream_mock_contains_anthropic_sse_events() {
    let request = json!({
        "model": "claude-opus-4-8",
        "stream": true
    });

    let body = build_warmup_intercept_sse(WarmupInterceptType::Suggestion, &request)
        .expect("sse body");

    assert!(body.contains("event: message_start"));
    assert!(body.contains("event: content_block_delta"));
    assert!(body.contains(r#""text":"""#));
    assert!(body.contains(r#""stop_reason":"end_turn""#));
    assert!(body.contains("event: message_stop"));
}

/// 固定标题和建议的转发兼容性由完整用途信号决定。@return 无。
#[test]
fn agy_warmup_shapes_tolerate_translated_transport_metadata() {
    use super::{is_tui_prompt_suggestion, is_tui_session_title};
    use sha2::{Digest, Sha256};

    let title = "合成标题生成指令";
    let title_sha = format!("{:x}", Sha256::digest(title.as_bytes()));
    let mut forwarded = json!({
        "model": "gemini-4-neon", "stream": true, "tools": [],
        "system": [{"type":"text","text":CLAUDE_CODE_SYSTEM_PROMPT},{"type":"text","text":title}],
        "output_config": {"effort":"high"},
        "messages": [{"role":"user","content":[{"type":"text","text":"<session>\n合成历史\n</session>\n\n生成标题"}]}],
    });
    assert!(is_tui_session_title(&forwarded, true, &[title_sha.as_str()]));
    assert!(!is_tui_session_title(&forwarded, false, &[title_sha.as_str()]));
    for (field, value) in [
        (
            "system",
            json!([{"type":"text","text":"普通身份"},{"type":"text","text":title}]),
        ),
        (
            "messages",
            json!([{"role":"user","content":"<session>\n包装缺少收尾"}]),
        ),
        (
            "tools",
            json!([{"name":"Read","input_schema":{"type":"object"}}]),
        ),
        ("tool_choice", json!({"type":"auto"})),
    ] {
        let mut mixed = forwarded.clone();
        mixed[field] = value;
        assert!(!is_tui_session_title(&mixed, true, &[title_sha.as_str()]));
    }
    assert!(!is_tui_session_title(
        &forwarded,
        true,
        &[super::TITLE_SYSTEM_SHA]
    ));
    let billing = json!({"type":"text","text":"x-anthropic-billing-header: cc_version=2.1.311.abc; cc_entrypoint=cli;"});
    forwarded["system"]
        .as_array_mut()
        .unwrap()
        .insert(0, billing.clone());
    forwarded["output_config"]["format"] = json!({"type":"json_schema","schema":{
        "type":"object","properties":{"title":{"type":"string"}},
        "required":["title"],"additionalProperties":false,
    }});
    assert!(is_tui_session_title(&forwarded, true, &[title_sha.as_str()]));
    assert!(is_tui_session_title(&forwarded, false, &[title_sha.as_str()]));
    forwarded["output_config"]["format"]["schema"]["required"] = json!(["different"]);
    assert!(!is_tui_session_title(&forwarded, true, &[title_sha.as_str()]));

    let suggestion = "[SUGGESTION MODE: 合成固定建议]";
    let suggestion_sha = format!("{:x}", Sha256::digest(suggestion.as_bytes()));
    let mut request = json!({"stream":true,"messages":[
        {"role":"assistant","content":"合成回答"}, {"role":"user","content":suggestion},
    ]});
    assert!(is_tui_prompt_suggestion(&request, false, &[suggestion_sha.as_str()]));
    request["system"] = json!([billing]);
    assert!(is_tui_prompt_suggestion(&request, true, &[suggestion_sha.as_str()]));
    request["stream"] = json!(false);
    assert!(is_tui_prompt_suggestion(&request, true, &[suggestion_sha.as_str()]));
    assert!(!is_tui_prompt_suggestion(&request, false, &[suggestion_sha.as_str()]));
    request.as_object_mut().unwrap().remove("stream");
    assert!(is_tui_prompt_suggestion(&request, true, &[suggestion_sha.as_str()]));
    request["messages"][1]["content"] =
        json!([{"type":"text","text":format!("{suggestion} 用户问题")}]);
    assert!(!is_tui_prompt_suggestion(&request, true, &[suggestion_sha.as_str()]));
}

/// 已鉴权的 AGY 标题和建议共用拦截设置。@return 无。
#[tokio::test]
async fn agy_messages_warmup_reuses_settings_and_leaves_unmatched_requests_bound() {
    use super::{
        GeminiService, RequestSession, agy_messages_session, gemini::MessagesAuxiliary,
    };

    let gateway = test_gateway_service().await;
    gateway
        .settings_store
        .upsert_many(&HashMap::from([(
            "allowed_claude_code_versions".into(),
            "2.1.311".into(),
        )]))
        .await
        .unwrap();
    gateway.reload_access_policy().await.unwrap();
    let gemini = Arc::new(GeminiService::new(gateway.account_svc.tui_database()));
    {
        let mut config = gateway.warmup_intercept_config.write().await;
        config.title_enabled = true;
        config.suggestion_enabled = true;
    }
    let api = ApiToken {
        id: 1,
        name: "合成调用方".into(),
        token: "synthetic-agy-warmup".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let mut headers = HeaderMap::new();
    headers.insert(
        "x-session-id",
        HeaderValue::from_static("42f70455-8f39-485a-9ccc-e2ce30be7aa5"),
    );
    headers.insert(
        "user-agent",
        HeaderValue::from_static("claude-cli/2.1.311 (external, cli)"),
    );
    let title = json!({
        "model":"gemini-4-neon", "max_tokens":64,
        "messages":[{"role":"user","content":"Please write a 5-10 word title for the following conversation: 合成主题"}],
    });
    let suggestion = json!({
        "model":"gemini-4-neon", "max_tokens":64, "stream":true,
        "messages":[{"role":"assistant","content":"合成回答"},{"role":"user",
            "content":[{"type":"text","text":"[SUGGESTION MODE: Suggest what the user might naturally type next into Claude Code.]"}]}],
    });
    for (payload, expected, message_id) in [
        (&title, MessagesAuxiliary::TextTitle, "msg_mock_warmup"),
        (
            &suggestion,
            MessagesAuxiliary::Suggestion,
            "msg_mock_suggestion",
        ),
    ] {
        let session = RequestSession::agy_messages(api.id, &headers, payload);
        let (session, auxiliary) = agy_messages_session(session, &headers, payload);
        assert!(
            auxiliary == expected && session.key().is_none() && session.original().is_some()
        );
        let mut request = Request::builder()
            .method("POST")
            .uri("/v1/messages")
            .extension(gemini.clone())
            .body(Body::from(payload.to_string()))
            .unwrap();
        *request.headers_mut() = headers.clone();
        let response = gateway.handle_request(request, Some(&api)).await;
        assert_eq!(response.status(), StatusCode::OK);
        let wire = body::to_bytes(response.into_body(), 16 * 1024)
            .await
            .unwrap();
        assert!(String::from_utf8_lossy(&wire).contains(message_id));
    }

    let mut with_tool = title.clone();
    with_tool["tools"] = json!([{"name":"Read","input_schema":{"type":"object"}}]);
    let mut with_receipt = suggestion.clone();
    with_receipt["messages"].as_array_mut().unwrap().insert(1, json!({
        "role":"user","content":[{"type":"tool_result","tool_use_id":"call_fixture","content":"回执"}],
    }));
    let wrong_hash = json!({
        "model":"gemini-4-neon","stream":true,"system":[
            {"type":"text","text":"You are Claude Code, Anthropic's official CLI for Claude."},
            {"type":"text","text":"普通提示"}],
        "messages":[{"role":"user","content":"<session>\n实例\n</session>\n\n说明格式"}],
    });
    for payload in [with_tool, with_receipt, wrong_hash] {
        let session = RequestSession::agy_messages(api.id, &headers, &payload);
        let previous_key = session.key().unwrap().to_owned();
        let (session, auxiliary) = agy_messages_session(session, &headers, &payload);
        assert!(auxiliary == MessagesAuxiliary::None);
        assert_eq!(session.key(), Some(previous_key.as_str()));
    }
}

/// 核对离席回看摘要的正反例识别：兼容流式/转发与工具声明，拒绝非 assistant 前文、工具回执和改写文本。@return 无。
#[test]
fn is_tui_away_summary_matches_exact_prompt_and_rejects_invalid_shapes() {
    use super::{AWAY_SUMMARY_PROMPT, WarmupInterceptType, is_tui_away_summary};

    let mut request = json!({
        "model": "claude-sonnet-5",
        "stream": true,
        "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
        "messages": [
            {"role": "user", "content": "修复网关缓存"},
            {"role": "assistant", "content": "已完成定位"},
            {"role": "user", "content": AWAY_SUMMARY_PROMPT},
        ],
    });
    assert!(is_tui_away_summary(&request, false));
    assert!(is_tui_away_summary(&request, true));
    assert_eq!(
        detect_test_warmup_intercept(&request, ClientType::ClaudeCode),
        Some(WarmupInterceptType::AwaySummary)
    );
    assert_eq!(detect_test_warmup_intercept(&request, ClientType::API), None);

    // 单 text block 形态同样命中
    request["messages"][2]["content"] = json!([{"type": "text", "text": AWAY_SUMMARY_PROMPT}]);
    assert!(is_tui_away_summary(&request, false));
    assert!(is_tui_away_summary(&request, true));

    // 非流式仅在 forwarded=true 时放行，原生直连流式入口必须要求 stream=true
    request["stream"] = json!(false);
    assert!(!is_tui_away_summary(&request, false));
    assert!(is_tui_away_summary(&request, true));
    request.as_object_mut().unwrap().remove("stream");
    assert!(!is_tui_away_summary(&request, false));
    assert!(is_tui_away_summary(&request, true));
    request["stream"] = json!(true);

    // 历史轮次包含已完成 tool_use / tool_result 但末轮在最终 assistant 之后，必须正常命中离席摘要
    let with_completed_tool_history = json!({
        "model": "claude-sonnet-5",
        "stream": true,
        "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
        "messages": [
            {"role": "user", "content": "排查问题"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "call_hist", "name": "Read", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_hist", "content": "文件内容"}]},
            {"role": "assistant", "content": "已完成分析"},
            {"role": "user", "content": [{"type": "text", "text": AWAY_SUMMARY_PROMPT, "cache_control": {"type": "ephemeral"}}]},
        ],
    });
    assert!(is_tui_away_summary(&with_completed_tool_history, false));
    assert!(is_tui_away_summary(&with_completed_tool_history, true));

    // 非布尔 stream 必须拒绝
    let mut non_bool_stream = request.clone();
    non_bool_stream["stream"] = json!("true");
    assert!(!is_tui_away_summary(&non_bool_stream, false));
    assert!(!is_tui_away_summary(&non_bool_stream, true));

    // 非 assistant 前文（单轮、前一条为 user 或 system）必须拒绝
    let single_turn = json!({
        "stream": true,
        "messages": [{"role": "user", "content": AWAY_SUMMARY_PROMPT}],
    });
    let after_user = json!({
        "stream": true,
        "messages": [
            {"role": "user", "content": "上一条用户消息"},
            {"role": "user", "content": AWAY_SUMMARY_PROMPT},
        ],
    });
    let after_system = json!({
        "stream": true,
        "messages": [
            {"role": "assistant", "content": "已完成"},
            {"role": "system", "content": "上下文注入"},
            {"role": "user", "content": AWAY_SUMMARY_PROMPT},
        ],
    });
    // 工具回执（前置回执或同条混排）严禁误判为离席摘要
    let after_tool_result = json!({
        "stream": true,
        "messages": [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "call_1", "name": "Read", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "ok"}]},
            {"role": "user", "content": AWAY_SUMMARY_PROMPT},
        ],
    });
    let mixed_tool_result = json!({
        "stream": true,
        "messages": [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "call_1", "name": "Read", "input": {}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "call_1", "content": "ok"},
                {"type": "text", "text": AWAY_SUMMARY_PROMPT},
            ]},
        ],
    });
    let extra_text = json!({
        "stream": true,
        "messages": [
            {"role": "assistant", "content": "已完成"},
            {"role": "user", "content": format!("{AWAY_SUMMARY_PROMPT} extra")},
        ],
    });
    let last_assistant = json!({
        "stream": true,
        "messages": [
            {"role": "assistant", "content": "已完成"},
            {"role": "assistant", "content": AWAY_SUMMARY_PROMPT},
        ],
    });
    for invalid in [
        single_turn,
        after_user,
        after_system,
        after_tool_result,
        mixed_tool_result,
        extra_text,
        last_assistant,
    ] {
        assert!(!is_tui_away_summary(&invalid, false), "{invalid}");
        assert!(!is_tui_away_summary(&invalid, true), "{invalid}");
    }
}

/// 核对 2.1.352+ `/v1/messages/` 尾斜杠归一化、2.1.354 辅助模板兼容，以及零账号池下本地模拟直接返回 200（不走选号 503）。@return 无。
#[tokio::test]
async fn claude_code_354_trailing_slash_and_auxiliary_templates_work_for_cc_and_agy() {
    use axum::http::Method;
    use serde_json::Value as JsonValue;
    use super::{
        AWAY_SUMMARY_PROMPT_2_1_354, AutoModeClassifierMode, SUGGESTION_PROBABILITY_SHA_2_1_354,
        SUGGESTION_SHA, SUGGESTION_SHA_2_1_354, SUGGESTION_SHAS, TITLE_SYSTEM_SHA,
        TITLE_SYSTEM_SHA_2_1_354, TITLE_SYSTEM_SHAS, WarmupInterceptConfig,
        WarmupInterceptType, agy_warmup, detect_warmup_intercept, gemini::MessagesAuxiliary,
        is_tui_away_summary, is_tui_prompt_suggestion, is_tui_session_title,
    };
    use crate::service::version_profile::default_profile;

    // 1. 仅归一化精确 `/v1/messages/` 与 `/v1/messages/count_tokens/`，不误改子路径或双斜杠。
    assert_eq!(GatewayService::normalize_messages_path("/v1/messages"), "/v1/messages");
    assert_eq!(GatewayService::normalize_messages_path("/v1/messages/"), "/v1/messages");
    assert_eq!(
        GatewayService::normalize_messages_path("/v1/messages/count_tokens"),
        "/v1/messages/count_tokens"
    );
    assert_eq!(
        GatewayService::normalize_messages_path("/v1/messages/count_tokens/"),
        "/v1/messages/count_tokens"
    );
    assert_eq!(GatewayService::normalize_messages_path("/v1/messages//"), "/v1/messages//");
    assert_eq!(
        GatewayService::normalize_messages_path("/v1/messages/count_tokens//"),
        "/v1/messages/count_tokens//"
    );

    // 2. 2.1.354 摘要清单包含全部已核验版本且互不重复（含概率返回建议模板）。
    assert_eq!(TITLE_SYSTEM_SHAS, &[TITLE_SYSTEM_SHA, TITLE_SYSTEM_SHA_2_1_354]);
    assert_eq!(
        SUGGESTION_SHAS,
        &[
            SUGGESTION_SHA,
            SUGGESTION_SHA_2_1_354,
            SUGGESTION_PROBABILITY_SHA_2_1_354,
        ]
    );
    assert_ne!(TITLE_SYSTEM_SHA, TITLE_SYSTEM_SHA_2_1_354);
    assert_ne!(SUGGESTION_SHA, SUGGESTION_SHA_2_1_354);
    assert_ne!(SUGGESTION_SHA_2_1_354, SUGGESTION_PROBABILITY_SHA_2_1_354);

    // 3. 验证多摘要切片匹配器：命中旧或新摘要时放行，未知文本拒绝。
    let custom_title = "synthetic 354 title prompt";
    let custom_title_sha = format!("{:x}", Sha256::digest(custom_title.as_bytes()));
    let title_req = json!({
        "stream": true,
        "system": [
            {"type": "text", "text": "x-anthropic-billing-header: cc_version=2.1.354.7b7; cc_entrypoint=cli;"},
            {"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."},
            {"type": "text", "text": custom_title},
        ],
        "messages": [{"role": "user", "content": "<session>\nhello\n</session>\n\nWrite the title."}],
        "output_config": {"format": {"type": "json_schema", "schema": {
            "type": "object", "properties": {"title": {"type": "string"}},
            "required": ["title"], "additionalProperties": false,
        }}},
    });
    assert!(is_tui_session_title(&title_req, false, &[TITLE_SYSTEM_SHA, &custom_title_sha]));
    assert!(!is_tui_session_title(&title_req, false, &[TITLE_SYSTEM_SHA]));

    // 2.1.354 在 `<session>\n` 前可选附加单行 `<tools-used-before-summary>...</tools-used-before-summary>\n`；
    // 合法单行前缀应放行，多行/嵌套标签或缺失 `</tools-used-before-summary>` 保持拒绝。
    let mut tools_prefixed_title = title_req.clone();
    tools_prefixed_title["messages"] = json!([{
        "role": "user",
        "content": "<tools-used-before-summary>unreadable-tools-used-before-summary</tools-used-before-summary>\n<session>\nhello\n</session>\n\nWrite the title."
    }]);
    assert!(is_tui_session_title(
        &tools_prefixed_title,
        false,
        &[TITLE_SYSTEM_SHA, &custom_title_sha]
    ));
    assert!(is_tui_session_title(
        &tools_prefixed_title,
        true,
        &[TITLE_SYSTEM_SHA, &custom_title_sha]
    ));
    for invalid_prefix in [
        "<tools-used-before-summary>line1\nline2</tools-used-before-summary>\n<session>\nhello\n</session>\n\nWrite the title.",
        "<tools-used-before-summary>a<b>c</tools-used-before-summary>\n<session>\nhello\n</session>\n\nWrite the title.",
        "<tools-used-before-summary>unclosed\n<session>\nhello\n</session>\n\nWrite the title.",
    ] {
        let mut bad = title_req.clone();
        bad["messages"] = json!([{"role": "user", "content": invalid_prefix}]);
        assert!(!is_tui_session_title(
            &bad,
            true,
            &[TITLE_SYSTEM_SHA, &custom_title_sha]
        ));
    }

    let custom_sug = "[SUGGESTION MODE: synthetic 354 suggestion]";
    let custom_sug_sha = format!("{:x}", Sha256::digest(custom_sug.as_bytes()));
    let sug_req = json!({
        "stream": true,
        "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
        "messages": [
            {"role": "assistant", "content": "done"},
            {"role": "user", "content": custom_sug},
        ],
    });
    assert!(is_tui_prompt_suggestion(&sug_req, false, &[SUGGESTION_SHA, &custom_sug_sha]));
    assert!(!is_tui_prompt_suggestion(&sug_req, false, &[SUGGESTION_SHA]));

    // 4. 2.1.354 离席摘要同时命中 CC 与 AGY 辅助识别，篡改正文仍拒绝。
    let away_354 = json!({
        "model": "claude-sonnet-5-6",
        "max_tokens": 128,
        "stream": false,
        "messages": [
            {"role": "user", "content": "排查任务"},
            {"role": "assistant", "content": "已完成"},
            {"role": "user", "content": AWAY_SUMMARY_PROMPT_2_1_354},
        ],
    });
    assert!(is_tui_away_summary(&away_354, true));
    assert_eq!(
        detect_warmup_intercept(&away_354, ClientType::ClaudeCode, default_profile()),
        Some(WarmupInterceptType::AwaySummary)
    );
    assert!(matches!(
        agy_warmup(&HeaderMap::new(), &away_354),
        Some(MessagesAuxiliary::AwaySummary)
    ));
    let mut tampered = away_354.clone();
    tampered["messages"][2]["content"] = json!(format!("{AWAY_SUMMARY_PROMPT_2_1_354} extra"));
    assert!(!is_tui_away_summary(&tampered, true));

    // 5. 端到端验证：零账号池 + 经中转剥离会话头 + POST /v1/messages/ 尾斜杠，本地模拟均直接返回 200（不走选号 503）。
    let gateway = Arc::new(test_gateway_service().await);
    gateway
        .settings_store
        .upsert_many(&HashMap::from([
            ("allowed_claude_code_versions".into(), "2.1.89-2.1.354".into()),
        ]))
        .await
        .unwrap();
    gateway.reload_access_policy().await.unwrap();
    *gateway.warmup_intercept_config.write().await = WarmupInterceptConfig {
        title_enabled: true,
        suggestion_enabled: true,
        away_summary_enabled: true,
        haiku_probe_enabled: true,
        auto_mode_classifier_stage1_mode: AutoModeClassifierMode::MockAllow,
        auto_mode_classifier_stage2_mode: AutoModeClassifierMode::MockAllow,
        auto_mode_safeguard_mode: AutoModeSafeguardMode::Passthrough,
    };

    let send_without_accounts = |uri: &str, payload: &JsonValue| {
        let gateway = gateway.clone();
        let raw = serde_json::to_vec(payload).unwrap();
        let uri = uri.to_string();
        async move {
            let req = Request::builder()
                .method(Method::POST)
                .uri(uri)
                .header("user-agent", "claude-cli/2.1.354 (external, cli)")
                .header("content-type", "application/json")
                .body(Body::from(raw))
                .unwrap();
            let resp = gateway.handle_request(req, None).await;
            let status = resp.status();
            let bytes = axum::body::to_bytes(resp.into_body(), 1024 * 1024)
                .await
                .unwrap();
            (status, bytes)
        }
    };

    // 离席摘要（2.1.354 + /v1/messages/ 尾斜杠 + 零账号）
    let (status, body) = send_without_accounts("/v1/messages/?beta=true", &away_354).await;
    assert_eq!(status, StatusCode::OK);
    let parsed: JsonValue = serde_json::from_slice(&body).unwrap();
    assert_eq!(parsed["id"], "msg_mock_away_summary");

    // 带完整工具列表的现代 Suggestion Mode（中转无 x-claude-code-session-id）识别逻辑核验
    assert!(is_tui_prompt_suggestion(
        &sug_req,
        true,
        &[SUGGESTION_SHA, &custom_sug_sha]
    ));
    // 旧版单行 Suggestion Mode 在零账号下同样直接返回本地 mock（不落入 503 选号）
    let legacy_suggestion = json!({
        "model": "claude-sonnet-5-5",
        "max_tokens": 128,
        "stream": true,
        "messages": [
            {"role": "assistant", "content": "已完成修改"},
            {"role": "user", "content": "[SUGGESTION MODE: Suggest what the user might naturally type next into Claude Code.]"},
        ],
    });
    let (status, body) = send_without_accounts("/v1/messages", &legacy_suggestion).await;
    assert_eq!(status, StatusCode::OK);
    assert!(String::from_utf8_lossy(&body).contains("msg_mock_suggestion"));

    // Haiku 探测（零账号）
    let haiku_probe = json!({
        "model": "claude-haiku-5-5",
        "max_tokens": 1,
        "stream": false,
        "messages": [{"role": "user", "content": "hi"}],
    });
    let (status, body) = send_without_accounts("/v1/messages", &haiku_probe).await;
    assert_eq!(status, StatusCode::OK);
    let parsed: JsonValue = serde_json::from_slice(&body).unwrap();
    assert_eq!(parsed["id"], "msg_mock_haiku_probe");

    // Auto Mode Stage 1 / Stage 2（零账号）
    let (status, body) = send_without_accounts("/v1/messages", &classifier_body(64, "测试命令")).await;
    assert_eq!(status, StatusCode::OK);
    let parsed: JsonValue = serde_json::from_slice(&body).unwrap();
    assert_eq!(parsed["id"], "msg_mock_auto_mode_classifier_stage1");

    let (status, body) = send_without_accounts("/v1/messages", &severity_classifier_body(4096, "测试命令")).await;
    assert_eq!(status, StatusCode::OK);
    let parsed: JsonValue = serde_json::from_slice(&body).unwrap();
    assert_eq!(parsed["id"], "msg_mock_auto_mode_classifier_stage2");

    // AGY 路径在零账号下同样先返回本地 mock（Auto Mode Stage 1、2.1.354 离席摘要、以及 gemini-4-neon 额度探测 + 尾斜杠）
    let gemini = Arc::new(super::GeminiService::new(gateway.account_svc.tui_database()));
    let agy_token = ApiToken {
        id: 99,
        name: "零账号AGY测试".into(),
        token: "synthetic-zero-account-agy-token".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let mut agy_stage1 = classifier_body(64, "AGY测试命令");
    agy_stage1["model"] = json!("gemini-4-neon");
    let mut agy_req = Request::builder()
        .method(Method::POST)
        .uri("/v1/messages/?beta=true")
        .header("user-agent", "claude-cli/2.1.354 (external, cli)")
        .header("content-type", "application/json")
        .body(Body::from(serde_json::to_vec(&agy_stage1).unwrap()))
        .unwrap();
    agy_req.extensions_mut().insert(gemini.clone());
    let agy_resp = gateway.handle_request(agy_req, Some(&agy_token)).await;
    assert_eq!(agy_resp.status(), StatusCode::OK);
    let agy_body = axum::body::to_bytes(agy_resp.into_body(), 1024 * 1024)
        .await
        .unwrap();
    let agy_parsed: JsonValue = serde_json::from_slice(&agy_body).unwrap();
    assert_eq!(agy_parsed["id"], "msg_mock_auto_mode_classifier_stage1");

    let mut agy_away = away_354.clone();
    agy_away["model"] = json!("gemini-4-neon");
    let mut agy_away_req = Request::builder()
        .method(Method::POST)
        .uri("/v1/messages/")
        .header("user-agent", "claude-cli/2.1.354 (external, cli)")
        .header("content-type", "application/json")
        .body(Body::from(serde_json::to_vec(&agy_away).unwrap()))
        .unwrap();
    agy_away_req.extensions_mut().insert(gemini.clone());
    let agy_away_resp = gateway.handle_request(agy_away_req, Some(&agy_token)).await;
    assert_eq!(agy_away_resp.status(), StatusCode::OK);
    let agy_away_body = axum::body::to_bytes(agy_away_resp.into_body(), 1024 * 1024)
        .await
        .unwrap();
    let agy_away_parsed: JsonValue = serde_json::from_slice(&agy_away_body).unwrap();
    assert_eq!(agy_away_parsed["id"], "msg_mock_away_summary");

    // AGY 真实模型 gemini-4-neon 的 Claude Code 主会话额度探测（max_tokens=1）在零账号下返回本地 mock。
    let agy_sid = "11111111-1111-4111-8111-111111111111";
    let agy_probe = json!({
        "model": "gemini-4-neon",
        "max_tokens": 1,
        "stream": false,
        "metadata": {"user_id": json!({"device_id": "a".repeat(64), "account_uuid": "", "session_id": agy_sid}).to_string()},
        "messages": [{"role": "user", "content": "quota"}],
    });
    let mut agy_probe_req = Request::builder()
        .method(Method::POST)
        .uri("/v1/messages/")
        .header("user-agent", "claude-cli/2.1.354 (external, cli)")
        .header("x-claude-code-session-id", agy_sid)
        .header("content-type", "application/json")
        .body(Body::from(serde_json::to_vec(&agy_probe).unwrap()))
        .unwrap();
    agy_probe_req.extensions_mut().insert(gemini.clone());
    let agy_probe_resp = gateway.handle_request(agy_probe_req, Some(&agy_token)).await;
    assert_eq!(agy_probe_resp.status(), StatusCode::OK);
    let agy_probe_body = axum::body::to_bytes(agy_probe_resp.into_body(), 1024 * 1024)
        .await
        .unwrap();
    let agy_probe_parsed: JsonValue = serde_json::from_slice(&agy_probe_body).unwrap();
    assert_eq!(agy_probe_parsed["id"], "msg_mock_haiku_probe");

    // 反例：普通无会话头的单 Token 业务请求不得被误拦为 AGY QuotaProbe 本地 mock（零账号时应进入 AGY 返回 503）。
    let ordinary_single_token = json!({
        "model": "gemini-4-neon",
        "max_tokens": 1,
        "stream": false,
        "messages": [{"role": "user", "content": "yes or no"}],
    });
    let mut ordinary_req = Request::builder()
        .method(Method::POST)
        .uri("/v1/messages")
        .header("user-agent", "claude-cli/2.1.354 (external, cli)")
        .header("content-type", "application/json")
        .body(Body::from(serde_json::to_vec(&ordinary_single_token).unwrap()))
        .unwrap();
    ordinary_req.extensions_mut().insert(gemini);
    let ordinary_resp = gateway.handle_request(ordinary_req, Some(&agy_token)).await;
    assert_eq!(ordinary_resp.status(), StatusCode::SERVICE_UNAVAILABLE);
}
