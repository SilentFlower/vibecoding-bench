//! TUI 与 Native 运行时交接、工具回执及恢复单元测试。

use super::*;

/// 核对离席回看摘要在 AGY 下的无绑定隔离分类、配置热加载以及开关开/关下的 SSE/JSON mock 响应。@return 无。
#[tokio::test]
async fn agy_messages_away_summary_classifies_and_toggles_mock_responses() {
    use super::{
        AWAY_SUMMARY_PROMPT, GeminiService, RequestSession, WarmupInterceptType,
        agy_messages_session, agy_warmup, gemini::MessagesAuxiliary,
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
    gateway.reload_warmup_intercept_config().await.unwrap();
    assert!(!gateway.warmup_intercept_config.read().await.away_summary_enabled);

    let gemini = Arc::new(GeminiService::new(gateway.account_svc.tui_database()));
    let api = ApiToken {
        id: 1,
        name: "合成调用方".into(),
        token: "synthetic-agy-away-summary".into(),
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

    let away_stream = json!({
        "model": "gemini-4-neon",
        "max_tokens": 128,
        "stream": true,
        "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
        "messages": [
            {"role": "assistant", "content": "合成回答"},
            {"role": "user", "content": [{"type": "text", "text": AWAY_SUMMARY_PROMPT}]},
        ],
    });
    let mut away_json = away_stream.clone();
    away_json["stream"] = json!(false);

    let main_payload = json!({
        "model": "gemini-4-neon",
        "max_tokens": 128,
        "stream": true,
        "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
        "messages": [{"role": "user", "content": "主会话问题"}],
    });
    let main_key = RequestSession::agy_messages(api.id, &headers, &main_payload)
        .key()
        .unwrap()
        .to_owned();

    // 即使拦截关闭，AGY 仍必须将其归类为 AwaySummary 并解绑主会话，同时保留只读 shadow_key 供 V2 Shadow Fork 命中
    for payload in [&away_stream, &away_json] {
        assert!(agy_warmup(&headers, payload) == Some(MessagesAuxiliary::AwaySummary));
        let session = RequestSession::agy_messages(api.id, &headers, payload);
        let (session, auxiliary) = agy_messages_session(session, &headers, payload);
        assert!(
            auxiliary == MessagesAuxiliary::AwaySummary
                && session.key().is_none()
                && session.original().is_some()
                && session.shadow_key() == Some(main_key.as_str())
        );
        assert!(
            gateway
                .preprocess_warmup(WarmupInterceptType::AwaySummary, payload)
                .await
                .unwrap()
                .is_none()
        );
    }

    // 旧版短提示只在无工具时是建议。带工具的同文输入仍应按普通对话处理。
    let mut suggestion_payload = json!({
        "model": "gemini-4-neon",
        "max_tokens": 64,
        "stream": true,
        "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
        "messages": [
            {"role": "assistant", "content": "合成回答"},
            {"role": "user", "content": "[SUGGESTION MODE: Suggest what the user might naturally type next into Claude Code.]"},
        ],
    });
    assert!(agy_warmup(&headers, &suggestion_payload).is_none());
    suggestion_payload.as_object_mut().unwrap().remove("tools");
    let (sugg_session, sugg_aux) = agy_messages_session(
        RequestSession::agy_messages(api.id, &headers, &suggestion_payload),
        &headers,
        &suggestion_payload,
    );
    assert!(
        sugg_aux == MessagesAuxiliary::Suggestion
            && sugg_session.key().is_none()
            && sugg_session.shadow_key() == Some(main_key.as_str())
    );

    let title_payload = json!({
        "model": "gemini-4-neon",
        "max_tokens": 64,
        "stream": false,
        "messages": [{"role": "user", "content": "Please write a 5-10 word title for the following conversation:\nhello"}],
    });
    let (title_session, title_aux) = agy_messages_session(
        RequestSession::agy_messages(api.id, &headers, &title_payload),
        &headers,
        &title_payload,
    );
    assert!(
        title_aux == MessagesAuxiliary::TextTitle
            && title_session.key().is_none()
            && title_session.shadow_key().is_none()
    );

    // 匿名（无显式会话头/metadata）AwaySummary 不生成 shadow_key
    let anon_headers = HeaderMap::new();
    let (anon_session, anon_aux) = agy_messages_session(
        RequestSession::agy_messages(api.id, &anon_headers, &away_stream),
        &anon_headers,
        &away_stream,
    );
    assert!(
        anon_aux == MessagesAuxiliary::AwaySummary
            && anon_session.key().is_none()
            && anon_session.shadow_key().is_none()
    );

    // 客户端压缩后的主会话：AwaySummary 的 shadow_key 须同步叠入 agy_compacted 与主轮对齐
    let mut cc_headers = HeaderMap::new();
    cc_headers.insert(
        "x-claude-code-session-id",
        HeaderValue::from_static("42f70455-8f39-485a-9ccc-e2ce30be7aa5"),
    );
    cc_headers.insert(
        "user-agent",
        HeaderValue::from_static("claude-cli/2.1.311 (external, cli)"),
    );
    let compacted_prefix = "This session is being continued from a previous conversation that ran out of context. The summary below covers the earlier portion of the conversation.\n\nSummary:\n保留压缩摘要上下文";
    let compacted_main = json!({
        "model": "gemini-4-neon",
        "max_tokens": 128,
        "stream": true,
        "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
        "messages": [
            {"role": "user", "content": compacted_prefix},
            {"role": "assistant", "content": "已衔接压缩前文"},
            {"role": "user", "content": "继续排查"},
        ],
    });
    let (compacted_main_session, compacted_main_aux) = agy_messages_session(
        RequestSession::agy_messages(api.id, &cc_headers, &compacted_main),
        &cc_headers,
        &compacted_main,
    );
    assert!(compacted_main_aux == MessagesAuxiliary::None);
    let compacted_main_key = compacted_main_session.key().unwrap().to_owned();
    assert_ne!(compacted_main_key, main_key);

    let compacted_away = json!({
        "model": "gemini-4-neon",
        "max_tokens": 128,
        "stream": true,
        "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
        "messages": [
            {"role": "user", "content": compacted_prefix},
            {"role": "assistant", "content": "已衔接压缩前文"},
            {"role": "user", "content": [{"type": "text", "text": AWAY_SUMMARY_PROMPT}]},
        ],
    });
    let (compacted_away_session, compacted_away_aux) = agy_messages_session(
        RequestSession::agy_messages(api.id, &cc_headers, &compacted_away),
        &cc_headers,
        &compacted_away,
    );
    assert!(
        compacted_away_aux == MessagesAuxiliary::AwaySummary
            && compacted_away_session.key().is_none()
            && compacted_away_session.shadow_key() == Some(compacted_main_key.as_str())
    );

    // 带 tool_result 或非法 stream 字段不得误判为 AwaySummary
    let mut with_receipt = away_stream.clone();
    with_receipt["messages"].as_array_mut().unwrap().insert(
        1,
        json!({
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "回执"}],
        }),
    );
    let mut bad_stream = away_stream.clone();
    bad_stream["stream"] = json!("true");
    for payload in [with_receipt, bad_stream] {
        let session = RequestSession::agy_messages(api.id, &headers, &payload);
        let previous_key = session.key().unwrap().to_owned();
        let (session, auxiliary) = agy_messages_session(session, &headers, &payload);
        assert!(auxiliary == MessagesAuxiliary::None);
        assert_eq!(session.key(), Some(previous_key.as_str()));
    }

    // 开启开关并热加载后，校验 JSON 与 SSE mock 响应结构（空文本、end_turn、msg_mock_away_summary）
    gateway
        .settings_store
        .upsert_many(&HashMap::from([(
            "intercept_warmup_away_summary_enabled".into(),
            "true".into(),
        )]))
        .await
        .unwrap();
    gateway.reload_warmup_intercept_config().await.unwrap();
    assert!(gateway.warmup_intercept_config.read().await.away_summary_enabled);

    let mut json_request = Request::builder()
        .method("POST")
        .uri("/v1/messages")
        .extension(gemini.clone())
        .body(Body::from(away_json.to_string()))
        .unwrap();
    *json_request.headers_mut() = headers.clone();
    let json_response = gateway.handle_request(json_request, Some(&api)).await;
    assert_eq!(json_response.status(), StatusCode::OK);
    assert_eq!(
        json_response.headers().get("content-type").and_then(|v| v.to_str().ok()),
        Some("application/json")
    );
    let json_bytes = body::to_bytes(json_response.into_body(), 16 * 1024).await.unwrap();
    let json_body: Value = serde_json::from_slice(&json_bytes).unwrap();
    assert_eq!(json_body["id"], "msg_mock_away_summary");
    assert_eq!(json_body["content"][0]["text"], "");
    assert_eq!(json_body["stop_reason"], "end_turn");
    assert_eq!(json_body["usage"]["output_tokens"], 0);

    let mut sse_request = Request::builder()
        .method("POST")
        .uri("/v1/messages")
        .extension(gemini)
        .body(Body::from(away_stream.to_string()))
        .unwrap();
    *sse_request.headers_mut() = headers;
    let sse_response = gateway.handle_request(sse_request, Some(&api)).await;
    assert_eq!(sse_response.status(), StatusCode::OK);
    assert_eq!(
        sse_response.headers().get("content-type").and_then(|v| v.to_str().ok()),
        Some("text/event-stream")
    );
    let sse_bytes = body::to_bytes(sse_response.into_body(), 16 * 1024).await.unwrap();
    let sse_text = String::from_utf8(sse_bytes.to_vec()).unwrap();
    let events: Vec<Value> = sse_text
        .lines()
        .filter_map(|line| line.strip_prefix("data: "))
        .map(|payload| serde_json::from_str::<Value>(payload).unwrap())
        .collect();
    assert_eq!(events[0]["type"], "message_start");
    assert_eq!(events[0]["message"]["id"], "msg_mock_away_summary");
    assert_eq!(events[2]["type"], "content_block_delta");
    assert_eq!(events[2]["delta"]["text"], "");
    assert_eq!(events[4]["type"], "message_delta");
    assert_eq!(events[4]["delta"]["stop_reason"], "end_turn");
    assert_eq!(events[4]["usage"]["output_tokens"], 0);
    assert_eq!(events[5]["type"], "message_stop");

    // CC 路径复用 SUGGESTION_SESSION_PREFIX 时，suggestion_enabled 与 away_summary_enabled 必须互不串台
    let cc_away = json!({
        "model": "claude-sonnet-5",
        "max_tokens": 128,
        "stream": true,
        "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
        "messages": [
            {"role": "assistant", "content": "已完成"},
            {"role": "user", "content": AWAY_SUMMARY_PROMPT},
        ],
    });
    let cc_headers = HashMap::new();
    let cc_profile = profile_for_key("2.1.280").unwrap();
    gateway
        .settings_store
        .upsert_many(&HashMap::from([
            ("intercept_warmup_suggestion_enabled".into(), "true".into()),
            ("intercept_warmup_away_summary_enabled".into(), "false".into()),
        ]))
        .await
        .unwrap();
    gateway.reload_warmup_intercept_config().await.unwrap();
    assert!(
        gateway
            .preprocess_claude_messages(
                &cc_away,
                &cc_headers,
                ClientType::ClaudeCode,
                cc_profile,
                Some(super::SUGGESTION_SESSION_PREFIX),
            )
            .await
            .unwrap()
            .is_none()
    );
    gateway
        .settings_store
        .upsert_many(&HashMap::from([
            ("intercept_warmup_suggestion_enabled".into(), "false".into()),
            ("intercept_warmup_away_summary_enabled".into(), "true".into()),
        ]))
        .await
        .unwrap();
    gateway.reload_warmup_intercept_config().await.unwrap();
    let intercepted = gateway
        .preprocess_claude_messages(
            &cc_away,
            &cc_headers,
            ClientType::ClaudeCode,
            cc_profile,
            Some(super::SUGGESTION_SESSION_PREFIX),
        )
        .await
        .unwrap()
        .expect("开启 away_summary 拦截后应命中本地 mock");
    let wire = body::to_bytes(intercepted.into_body(), 16 * 1024).await.unwrap();
    assert!(String::from_utf8_lossy(&wire).contains("msg_mock_away_summary"));
}

/// 核对已标明的侧路请求独立执行，工具回填和子代理仍使用自己的会话。@return 无。
#[test]
fn agy_messages_side_query_class_removes_session_binding() {
    use serde_json::Value;

    use super::{RequestSession, agy_messages_session, gemini::MessagesAuxiliary};

    let session_id = "synthetic-main";
    let mut headers = HeaderMap::new();
    headers.insert(
        "x-claude-code-session-id",
        HeaderValue::from_static(session_id),
    );
    headers.insert(
        "user-agent",
        HeaderValue::from_static("claude-cli/2.1.293 (external, cli)"),
    );
    let mut body = json!({
        "model": "gemini-4-neon",
        "messages": [{"role": "user", "content": "Warmup"}],
    });
    let classify = |headers: &HeaderMap, body: &Value| {
        agy_messages_session(
            RequestSession::agy_messages(3, headers, body),
            headers,
            body,
        )
    };
    headers.insert(
        "x-claude-code-request-class",
        HeaderValue::from_static("auxiliary"),
    );
    let (warmup_session, warmup_auxiliary) = classify(&headers, &body);
    assert!(warmup_auxiliary == MessagesAuxiliary::TextTitle);
    assert_eq!(warmup_session.key(), None);

    body["messages"][0]["content"] = json!("合成侧路请求");
    for class in ["auxiliary", "side_reply"] {
        headers.insert(
            "x-claude-code-request-class",
            HeaderValue::from_static(class),
        );
        let (session, auxiliary) = classify(&headers, &body);
        assert!(auxiliary == MessagesAuxiliary::SideQuery);
        assert_eq!(session.original(), Some(session_id));
        assert_eq!(session.key(), None);
    }

    headers.append(
        "x-claude-code-request-class",
        HeaderValue::from_static("auxiliary"),
    );
    let (session, auxiliary) = classify(&headers, &body);
    assert!(auxiliary == MessagesAuxiliary::None && session.key().is_some());

    headers.insert(
        "x-claude-code-request-class",
        HeaderValue::from_static("auxiliary"),
    );
    headers.insert(
        "x-claude-code-agent-id",
        HeaderValue::from_static("synthetic-child"),
    );
    let (session, auxiliary) = classify(&headers, &body);
    assert!(auxiliary == MessagesAuxiliary::None && session.key().is_some());

    headers.remove("x-claude-code-agent-id");
    body["messages"][0]["content"] = json!([
        {"type": "tool_result", "tool_use_id": "call_fixture", "content": "合成结果"},
    ]);
    let (session, auxiliary) = classify(&headers, &body);
    assert!(auxiliary == MessagesAuxiliary::None && session.key().is_some());
}

#[test]
fn agy_compaction_changes_only_the_verified_history_binding() {
    use super::{agy_messages_session, gemini::MessagesAuxiliary, RequestSession};

    let id = "42f70455-8f39-485a-9ccc-e2ce30be7aa5";
    let mut headers = HeaderMap::new();
    headers.insert("x-claude-code-session-id", HeaderValue::from_static(id));
    headers.insert("user-agent", HeaderValue::from_static("claude-cli/2.1.293 (external, cli)"));
    let mut body = json!({
        "model":"gemini-4-neon", "system":[{"type":"text","text":"x-anthropic-billing-header: cc_version=2.1.293.fixture;"}],
        "messages":[{"role":"user","content":"早期历史"},
            {"role":"assistant","content":"助手正文"}, {"role":"user","content":"继续"}],
    });
    let original = RequestSession::agy_messages(3, &headers, &body).key().unwrap().to_string();
    body["messages"][2]["content"] = json!("Your task is to create a detailed summary of the conversation so far.\nCRITICAL: Respond with TEXT ONLY.");
    let (summary, auxiliary) = agy_messages_session(RequestSession::agy_messages(3, &headers, &body), &headers, &body);
    assert!(auxiliary == MessagesAuxiliary::Compaction && summary.key().is_none());
    assert_eq!(summary.original(), Some(id));
    assert_eq!(summary.shadow_key(), Some(original.as_str()));

    let mut unmarked = body.clone();
    unmarked.as_object_mut().unwrap().remove("system");
    let (summary, auxiliary) = agy_messages_session(
        RequestSession::agy_messages(3, &headers, &unmarked),
        &headers,
        &unmarked,
    );
    assert!(auxiliary == MessagesAuxiliary::Compaction && summary.key().is_none());
    assert_eq!(summary.shadow_key(), Some(original.as_str()));
    unmarked["messages"][2]["content"] = json!("普通无工具续问");
    let (followup, auxiliary) = agy_messages_session(
        RequestSession::agy_messages(3, &headers, &unmarked),
        &headers,
        &unmarked,
    );
    // 渠道删除计费标记后，主窗口仍按公开会话接续。
    assert!(auxiliary == MessagesAuxiliary::None);
    assert_eq!(followup.key(), Some(original.as_str()));
    assert_eq!(followup.original(), Some(id));
    let mut quota = json!({
        "model":"gemini-4-neon","max_tokens":1,"messages":[{"role":"user","content":"quota"}],
    });
    let (probe, auxiliary) = agy_messages_session(
        RequestSession::agy_messages(3, &headers, &quota),
        &headers,
        &quota,
    );
    // 额度探测不占主会话，同会话同模型的探测共用派生作用域并标记为 QuotaProbe 以关闭账号提示。
    assert!(auxiliary == MessagesAuxiliary::QuotaProbe);
    let probe_key = probe.key().unwrap().to_owned();
    assert_ne!(probe_key, original);
    assert_eq!(probe.original(), Some(id));
    let mut streamed = quota.clone();
    streamed["stream"] = json!(true);
    let (streamed, _) = agy_messages_session(
        RequestSession::agy_messages(3, &headers, &streamed),
        &headers,
        &streamed,
    );
    assert_eq!(streamed.key(), Some(original.as_str()));
    quota["model"] = json!("claude-haiku-4-5-20251001");
    let (other_model, _) = agy_messages_session(
        RequestSession::agy_messages(3, &headers, &quota),
        &headers,
        &quota,
    );
    assert!(
        other_model
            .key()
            .is_some_and(|key| key != probe_key && key != original)
    );

    let carryover = concat!(
        "This session is being continued from a previous conversation that ran out of context. ",
        "The summary below covers the earlier portion of the conversation.\n\n",
        "已经完成第一步。",
    );
    body["messages"][0]["content"] = json!([
        {"type":"text","text":"<system-reminder>\nCLAUDE.md\n</system-reminder>\n"},
        {"type":"text","text":"<system-reminder>\ngitStatus\n</system-reminder>\n"},
        {"type":"text","text":carryover,"cache_control":{"type":"ephemeral"}},
    ]);
    body["messages"][2]["content"] = json!("请继续处理第二步");
    let (compacted, auxiliary) = agy_messages_session(
        RequestSession::agy_messages(3, &headers, &body),
        &headers,
        &body,
    );
    assert!(auxiliary == MessagesAuxiliary::None);
    assert_eq!(compacted.original(), Some(id));
    assert_ne!(compacted.key(), Some(original.as_str()));
    let expected = RequestSession::agy_messages(3, &headers, &body).agy_compacted(carryover);
    assert_eq!(compacted.key(), expected.key());
    body["messages"].as_array_mut().unwrap().extend([
        json!({"role":"assistant","content":"第二步已完成"}),
        json!({"role":"user","content":"请检查结果"}),
    ]);
    let (followup, _) = agy_messages_session(
        RequestSession::agy_messages(3, &headers, &body),
        &headers,
        &body,
    );
    assert_eq!(followup.key(), compacted.key());
    body["messages"][0]["content"] = json!(carryover);
    let (plain_summary, _) = agy_messages_session(
        RequestSession::agy_messages(3, &headers, &body),
        &headers,
        &body,
    );
    assert_eq!(plain_summary.key(), compacted.key());
    let (other_token, _) = agy_messages_session(RequestSession::agy_messages(4, &headers, &body), &headers, &body);
    assert_ne!(other_token.key(), compacted.key());
    headers.insert("user-agent", HeaderValue::from_static("other-client"));
    let (ordinary, _) = agy_messages_session(RequestSession::agy_messages(3, &headers, &body), &headers, &body);
    assert_eq!(ordinary.key(), Some(original.as_str()));
}

#[test]
fn signature_error_detector_matches_anthropic_and_structural_errors() {
    assert!(is_signature_related_error_body(
        br#"{"type":"error","error":{"type":"invalid_request_error","message":"messages.1.content.0: Invalid `signature` in `thinking` block"}}"#
    ));
    assert!(is_signature_related_error_body(
        br#"{"error":{"message":"Corrupted thought_signature."}}"#
    ));
    assert!(is_signature_related_error_body(
        br#"{"error":{"message":"Expected `thinking` or `redacted_thinking`, but found `text`"}}"#
    ));
    assert!(is_signature_related_error_body(
        br#"{"error":{"message":"invalid request","status":"INVALID_ARGUMENT","details":[{"reason":"Corrupted thought_signature."}]}}"#
    ));
    assert!(!is_signature_related_error_body(
        br#"{"error":{"message":"model is overloaded"}}"#
    ));
}

#[test]
fn strip_thinking_retry_converts_thinking_and_keeps_tools() {
    let body = br#"{
            "model":"claude-opus-4-8",
            "thinking":{"type":"enabled","budget_tokens":1024},
            "messages":[
                {
                    "role":"assistant",
                    "content":[
                        {"type":"thinking","thinking":"secret plan","signature":"bad"},
                        {"type":"tool_use","id":"t1","name":"Bash","input":{"command":"ls"}}
                    ]
                },
                {
                    "role":"user",
                    "content":[
                        {"type":"redacted_thinking","data":"opaque"},
                        {"type":"text","text":"ok"}
                    ]
                }
            ]
        }"#;

    let stripped = strip_thinking_from_messages_request(body).unwrap();
    let value: serde_json::Value = serde_json::from_slice(&stripped).unwrap();

    assert!(value.get("thinking").is_none());
    let assistant_blocks = value["messages"][0]["content"].as_array().unwrap();
    assert_eq!(
        assistant_blocks[0],
        json!({"type":"text","text":"secret plan"})
    );
    assert_eq!(assistant_blocks[1]["type"], "tool_use");
    let user_blocks = value["messages"][1]["content"].as_array().unwrap();
    assert_eq!(user_blocks, &vec![json!({"type":"text","text":"ok"})]);
}

#[test]
fn strip_thinking_retry_removes_thinking_dependent_context_strategy() {
    let body = br#"{
            "model":"claude-opus-4-8",
            "thinking":{"type":"enabled","budget_tokens":1024},
            "context_management":{
                "edits":[
                    {"type":"clear_thinking_20251015","keep":"all"},
                    {"type":"other_strategy","keep":"all"}
                ]
            },
            "messages":[
                {"role":"assistant","content":[{"type":"thinking","thinking":"secret","signature":"bad"}]}
            ]
        }"#;

    let stripped = strip_thinking_from_messages_request(body).unwrap();
    let value: serde_json::Value = serde_json::from_slice(&stripped).unwrap();

    assert!(value.get("thinking").is_none());
    let edits = value["context_management"]["edits"].as_array().unwrap();
    assert_eq!(edits.len(), 1);
    assert_eq!(edits[0]["type"], "other_strategy");
}

/// 大小写 UUID 在原生池入口保持真实入站写法。@return 无。
#[test]
fn native_pool_session_accepts_uuid_case_without_changing_real_identity() {
    for session in [
        "ab12cd34-ef56-4789-8abc-0123def45678",
        "AB12CD34-EF56-4789-8ABC-0123DEF45678",
        "Ab12Cd34-Ef56-4789-8AbC-0123Def45678",
    ] {
        let header = session.to_owned();
        let body = json!({"metadata":{"user_id":json!({"session_id":session}).to_string()}});
        assert_eq!(
            native_session_candidate(std::iter::once(&header), |v| Some(v.as_str()), &body)
                .as_deref(),
            Some(session)
        );
    }
}

#[test]
fn unchanged_upstream_session_preserves_client_session_header() {
    let mut headers = HashMap::from([(
        "X-Claude-Code-Session-Id".to_string(),
        "warmup-header-session".to_string(),
    )]);
    let rewrite = UpstreamSessionRewrite {
        message: Some(UpstreamSessionPoolResolve {
            real_session_id: "body-session".into(),
            upstream_session_id: Some("body-session".into()),
            action: UpstreamSessionPoolAction::OwnerHit,
            active_count: 1,
            oldest_last_seen_ms: None,
            newest_last_seen_ms: None,
        }),
        telemetry_session_map: HashMap::new(),
    };

    align_mapped_upstream_session_header(&mut headers, &rewrite);

    assert_eq!(
        headers.get("X-Claude-Code-Session-Id").map(String::as_str),
        Some("warmup-header-session")
    );
}

/// 正文策略在选择账号前拒绝时，两个日志模式仍记录原始会话。
#[tokio::test]
async fn original_session_diagnostics_survive_local_policy_rejection() {
    let service = test_gateway_service().await;
    service.system_role_models.write().await.clear();
    for mode in ["info", "debug"] {
        service
            .settings_store
            .upsert_many(&HashMap::from([(
                "request_diagnostics_log_mode".into(),
                mode.into(),
            )]))
            .await
            .unwrap();
        service.reload_request_log_mode().await.unwrap();
        let response = service
            .handle_request(
                profile_request(
                    "/v1/messages",
                    Some("claude-code/2.1.293"),
                    json!({
                        "model":"claude-sonnet-5-5", "max_tokens":32,
                        "messages":[{"role":"system","content":"合成策略测试"}],
                        "metadata":{"user_id":"user_synthetic_session_original-policy-session"}
                    }),
                ),
                None,
            )
            .await;
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        let id = response.headers()["x-cc2api-request-id"]
            .to_str()
            .unwrap()
            .to_owned();
        body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        let diagnostics = service.diagnostics_store().unwrap();
        diagnostics.flush().await.unwrap();
        let detail = diagnostics.detail(&id).await.unwrap();
        assert_eq!(
            detail.request.original_session_id.as_deref(),
            Some("original-policy-session")
        );
        assert_eq!(detail.request.log_mode.unwrap().as_str(), mode);
        assert_eq!(
            detail.request.error_stage.as_deref(),
            Some("request_policy")
        );
        assert!(detail.attempts.is_empty());
    }
}

#[test]
fn system_role_guard_detects_messages_role_system() {
    let body = json!({
        "model": "claude-opus-4-7",
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "system", "content": "runtime reminder"}
        ]
    });

    assert!(has_system_role_message(&body));
    assert!(!has_system_role_message(&json!({
        "messages": [{"role": "assistant", "content": "ok"}]
    })));
    assert!(!has_system_role_message(
        &json!({"system": "top level only"})
    ));
}

#[test]
fn system_role_model_list_uses_exact_trimmed_matches() {
    let allowed =
        parse_system_role_model_list(" claude-opus-4-8,claude-sonnet-4-6,,claude.test:model ");

    assert_eq!(
        allowed,
        vec![
            "claude-opus-4-8".to_string(),
            "claude-sonnet-4-6".to_string(),
            "claude.test:model".to_string()
        ]
    );
    assert!(is_system_role_model_allowed("claude-opus-4-8", &allowed));
    assert!(!is_system_role_model_allowed("opus", &allowed));
    assert!(!is_system_role_model_allowed("claude-opus-4-7", &allowed));
    let defaults = parse_system_role_model_list(DEFAULT_ALLOW_SYSTEM_ROLE_MODELS);
    assert!(is_system_role_model_allowed("claude-fable-5-1", &defaults));
}

#[test]
fn system_role_error_body_includes_model_and_allowed_list() {
    let allowed = vec!["claude-opus-4-8".to_string()];
    let body = system_role_model_error_body("claude-opus-4-7", &allowed);

    assert_eq!(
        body,
        json!({
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "messages[].role=system is not allowed for this model",
                "code": "system_role_model_not_allowed"
            },
            "model": "claude-opus-4-7",
            "allowed_system_role_models": ["claude-opus-4-8"]
        })
    );
}
/// 使用真实 HTTP 断开等待中的客户端，确认 Hyper 取消会释放排队和观察租约。
#[tokio::test]
async fn v3_real_http_disconnect_releases_waiting_request() {
    use crate::service::v3_scheduling::RequestPhase;
    use axum::routing::any;
    use tokio::net::TcpStream;
    let (service, _) = test_gateway_service_with_scheduling(
        Arc::new(MemoryStore::new()),
        "http://127.0.0.1:9".into(),
        String::new(),
        true,
    )
    .await;
    let account = create_gateway_account(&service, "disconnect@example.invalid", 1, 0).await;
    let queue = service.account_svc.get_or_create_queue(account.id, 1).await;
    let held = queue.acquire(Duration::from_secs(1), 2).await.unwrap();
    let service = Arc::new(service);
    let app = Router::new().fallback(any({
        let service = service.clone();
        move |request: Request| {
            let service = service.clone();
            async move { service.handle_request(request, None).await }
        }
    }));
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let server = tokio::spawn(async move {
        axum::serve(listener, app).await.unwrap();
    });
    let body=serde_json::to_vec(&json!({"model":"claude-opus-4-8","max_tokens":16,"messages":[{"role":"user","content":"synthetic"}]})).unwrap();
    let mut client = TcpStream::connect(address).await.unwrap();
    client.write_all(format!("POST /v1/messages HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nUser-Agent: AI-Hub-Monitor/1.0\r\nContent-Length: {}\r\n\r\n",body.len()).as_bytes()).await.unwrap();
    client.write_all(&body).await.unwrap();
    let scheduler = service.account_svc.scheduler().unwrap();
    timeout(Duration::from_secs(3), async {
        while scheduler
            .snapshot(account.id)
            .requests
            .iter()
            .all(|r| r.phase != RequestPhase::WaitingConcurrency)
        {
            tokio::task::yield_now().await;
        }
    })
    .await
    .expect("请求没有进入真实并发等待");
    drop(client);
    timeout(Duration::from_secs(3), async {
        while !scheduler.snapshot(account.id).requests.is_empty() || queue.waiting_count() != 0
        {
            tokio::task::yield_now().await;
        }
    })
    .await
    .expect("断连后等待资源未释放");
    assert!(scheduler.snapshot(account.id).events.is_empty());
    drop(held);
    assert_eq!(queue.active_request_count(), 0);
    server.abort();
}

/// 用回环 V2 发送器验证活跃 !T 占位行遇 receipt_mismatch 放行分叉，而真并发 actor_dead_or_claimed 仍严格返回 409。
/// @return 无；任一场景偏离预期即失败。
#[test]
fn tui_submitted_active_claim_receipt_mismatch_vs_claimed_conflict() {
    use std::env;
    use std::process::Command;

    let fixture = r#"
import base64
import json
import os
import subprocess
import sys
import threading
from http.server import ThreadingHTTPServer

from native_rate_limit_fixture import TuiQuotaHandler

class ReceiptMismatchHandler(TuiQuotaHandler):
    """复用正式 V2 准备与发送协议，区分 receipt_mismatch 与 actor_dead_or_claimed。"""

    def do_POST(self):
        """对原轮续接准备按场景标签返回目标 detail，独立分叉准备返回 204 并交回基类发送。@return None。"""
        if self.path.endswith('/internal/tui-v2/prepare'):
            identity = json.loads(base64.b64decode(self.headers['x-v3-tui-reservation']))
            body = json.loads(self.rfile.read(int(self.headers['content-length'])))
            label = body['messages'][0]['content']
            reservation = identity['reservation_id']
            with self.lock:
                self.receipt_prepares.append({
                    'label': label,
                    'continuation_only': identity['continuation_only'],
                    'reservation': reservation,
                })
            if identity['continuation_only']:
                if label.startswith('submitted-mismatch-'):
                    detail = 'receipt_mismatch'
                elif label.startswith('submitted-claimed-'):
                    detail = 'actor_dead_or_claimed'
                else:
                    raise AssertionError(f'unexpected continuation_only label: {label}')
                self.reply(409, {}, {
                    'x-v3-tui-prepare-reason': 'tool_history_changed',
                    'x-v3-tui-prepare-detail': detail,
                })
                return
            with self.lock:
                self.pending[reservation] = (label, body, 'new')
            self.send_response(204)
            for name, value in {
                'x-v3-tui-handoff-kind': 'new',
                'x-v3-tui-managed-oauth': '1',
                'x-v3-tui-oauth-file': '1',
                'x-v3-tui-direct-https': '1',
                'x-v3-tui-preferred-cli': '2.1.293',
                'x-v3-tui-input-policy': '1',
                'x-v3-tui-body-policy': '1',
            }.items():
                self.send_header(name, value)
            self.end_headers()
            return
        super().do_POST()

with ThreadingHTTPServer(('127.0.0.1', 0), ReceiptMismatchHandler) as server:
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = dict(
        os.environ,
        V3_RUNTIME_URL=f'http://127.0.0.1:{server.server_port}',
        V3_INTERNAL_TOKEN='synthetic-control-token' * 2,
        V3_DEPLOYMENT_ID='native-repair-fixture',
        V3_RELEASE='native-repair-fixture',
        V3_UPDATE_GATE_DIR='',
    )
    raise SystemExit(subprocess.call(
        [
            sys.argv[1],
            'tui_submitted_active_claim_receipt_mismatch_vs_claimed_conflict_roundtrip',
            '--ignored',
            '--nocapture',
            '--test-threads=1',
        ],
        env=env,
    ))
"#;
    let status = Command::new("python3")
        .current_dir(concat!(env!("CARGO_MANIFEST_DIR"), "/tests"))
        .args(["-B", "-c", fixture])
        .arg(env::current_exe().unwrap())
        .status()
        .unwrap();
    assert!(status.success());
}

/// 覆盖真实故障链路：submitted=true 活跃 !T 遇 receipt_mismatch 放行 history_fallback 分叉，
/// 真并发 actor_dead_or_claimed 仍在账本层严格拦截并返回 409。@return 无。
#[tokio::test]
#[ignore = "由 tui_submitted_active_claim_receipt_mismatch_vs_claimed_conflict 启动回环发送器"]
async fn tui_submitted_active_claim_receipt_mismatch_vs_claimed_conflict_roundtrip() {
    use crate::service::runtime_transport::tui_account_status;
    use crate::service::tui_backend::TUI_V2;
    use crate::service::tui_native_drain::{TUI_V2_RECEIPT_VERSION, claim};
    use axum::body::to_bytes;
    use reqwest::Client;
    use std::env;

    let client = Client::builder().no_proxy().build().unwrap();
    let runtime = env::var("V3_RUNTIME_URL").unwrap();
    let (service, _) = test_gateway_service_with_scheduling(
        Arc::new(MemoryStore::new()),
        "http://127.0.0.1:1".into(),
        "http://127.0.0.1:1".into(),
        true,
    )
    .await;
    let mut account = create_oauth_gateway_account_with_credentials(
        &service,
        "tui-receipt-mismatch@example.invalid",
        "synthetic-v2-access-1",
        "synthetic-v2-refresh-1",
        Utc::now() + ChronoDuration::hours(1),
        10,
    )
    .await;
    account.proxy_url = "http://127.0.0.1:1".into();
    service.account_svc.update_account(&account).await.unwrap();
    assert_eq!(account.id, 1);
    let (binding, idle) = tui_account_status(&account).await.unwrap();
    assert!(idle);
    let state = service.account_svc.tui_backend(account.id).await.unwrap();
    service
        .account_svc
        .update_tui_backend(account.id, &state, TUI_V2, "", &binding)
        .await
        .unwrap();

    let token = ApiToken {
        id: 123,
        name: "合成令牌".into(),
        token: "synthetic-secret".into(),
        allowed_accounts: account.id.to_string(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let pool = service.account_svc.tui_database();
    let group = r#"["tool_stuck"]"#;
    let active_claim = format!("!{group}");

    for (prefix, expected_status, expected_prepares, expected_submissions) in [
        ("submitted-mismatch", StatusCode::OK, &[true, false][..], 1usize),
        ("submitted-claimed", StatusCode::CONFLICT, &[true][..], 0usize),
    ] {
        let session = Uuid::new_v4().to_string();
        let label = format!("{prefix}-{session}");
        let turn_id = format!("parent-{prefix}");
        let payload = json!({
            "model": "claude-sonnet-4-6",
            "max_tokens": 128,
            "stream": false,
            "system": [{"type": "text", "text": CLAUDE_CODE_SYSTEM_PROMPT}],
            "metadata": {
                "user_id": json!({
                    "device_id": "a".repeat(64),
                    "account_uuid": "",
                    "session_id": session
                }).to_string()
            },
            "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
            "messages": [
                {"role": "user", "content": label},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "tool_stuck", "name": "Read", "input": {"file_path": "test.txt"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool_stuck", "content": "合成工具结果"}]}
            ]
        });

        // 模拟原轮认领并提交后遭遇流中途断链（RemoteProtocolError），Drop 保留活跃 !T 占位行。
        sqlx::query("INSERT INTO tui_native_turns VALUES($1,1,$2,$3,$4,$5,$6)")
            .bind(&turn_id)
            .bind(token.id)
            .bind(&session)
            .bind(&binding)
            .bind(TUI_V2_RECEIPT_VERSION)
            .bind(group)
            .execute(&pool)
            .await
            .unwrap();
        let original = claim(
            pool.clone(),
            account.id,
            (token.id, Some(session.as_str())),
            &payload,
            binding.clone(),
            false,
        )
        .await
        .unwrap();
        assert!(original.owns_continuation());
        original.mark_submitted();
        drop(original);

        let held_before: String =
            sqlx::query_scalar("SELECT tools FROM tui_native_turns WHERE id=$1")
                .bind(&turn_id)
                .fetch_one(&pool)
                .await
                .unwrap();
        assert_eq!(held_before, active_claim, "{prefix}");

        let request = Request::builder()
            .method("POST")
            .uri("/v1/messages")
            .header("content-type", "application/json")
            .header("user-agent", "claude-cli/2.1.293 (external, cli)")
            .header("x-claude-code-session-id", &session)
            .body(Body::from(payload.to_string()))
            .unwrap();
        let response = service.handle_request(request, Some(&token)).await;
        let status = response.status();
        let body_bytes = to_bytes(response.into_body(), 8192).await.unwrap();
        assert_eq!(
            status,
            expected_status,
            "{prefix}: {}",
            String::from_utf8_lossy(&body_bytes)
        );
        if expected_status == StatusCode::CONFLICT {
            let error: Value = serde_json::from_slice(&body_bytes).unwrap();
            assert_eq!(
                error["error"]["message"],
                "原工具轮或本次历史分支仍待收口，请稍后重试",
                "{prefix}"
            );
        }

        // 两种场景均保留原活跃 !T 行等待后台对账，不会破坏原轮提交事实。
        let held_after: String =
            sqlx::query_scalar("SELECT tools FROM tui_native_turns WHERE id=$1")
                .bind(&turn_id)
                .fetch_one(&pool)
                .await
                .unwrap();
        assert_eq!(held_after, active_claim, "{prefix}");

        let prepares: Vec<Value> = client
            .get(format!("{runtime}/receipt-prepares"))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        let observed_prepares: Vec<bool> = prepares
            .iter()
            .filter(|event| event["label"] == label)
            .map(|event| event["continuation_only"].as_bool().unwrap())
            .collect();
        assert_eq!(observed_prepares, expected_prepares, "{prefix}");

        let observations: Vec<Value> = client
            .get(format!("{runtime}/observations"))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        let sent: Vec<&Value> = observations
            .iter()
            .filter(|record| record["label"] == label)
            .collect();
        assert_eq!(sent.len(), expected_submissions, "{prefix}");
        if let [record] = sent.as_slice() {
            assert_eq!(record["handoff"], "new", "{prefix}");
            assert_eq!(record["account_id"], account.id, "{prefix}");
        }
    }
}
