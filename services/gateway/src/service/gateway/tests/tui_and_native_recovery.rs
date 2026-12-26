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
    for compaction_prompt in [
        "Your task is to create a detailed summary of the conversation so far.\nCRITICAL: Respond with TEXT ONLY.",
        "CRITICAL: Respond with TEXT ONLY. Do NOT call any tools.\n\nYour task is to create a detailed summary of the RECENT portion of the conversation — the messages that follow earlier retained context.",
        "CRITICAL: Respond with TEXT ONLY. Do NOT call any tools.\n\nYour task is to create a detailed summary of this conversation. This summary will be placed at the start of a continuing session; newer messages that build on this context will follow after your summary.",
    ] {
        body["messages"][2]["content"] = json!(compaction_prompt);
        let (summary, auxiliary) =
            agy_messages_session(RequestSession::agy_messages(3, &headers, &body), &headers, &body);
        assert!(auxiliary == MessagesAuxiliary::Compaction && summary.key().is_none());
        assert_eq!(summary.original(), Some(id));
        assert_eq!(summary.shadow_key(), Some(original.as_str()));
    }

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

/// 端到端验证 CC V2 子代理原账号满额/容量不足/准备期 503/白名单摘除/双活歧义切号、切号后第 2 轮与 V2/native293 断流重放、
/// 已有分叉原账号优先、跨网关逆序互斥防双投及全部负向安全边界。@return 无。
#[test]
fn tui_subagent_failover_across_quota_capacity_prepare_replay_and_security_boundaries() {
    use std::env;
    use std::process::Command;

    let fixture = r#"
import base64
import json
import os
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer

from native_rate_limit_fixture import TuiQuotaHandler

class SubagentFailoverHandler(TuiQuotaHandler):
    """支持双 V2 账号、原生 native293 备份、子代理容量/准备 503/绑定拒绝及跨网关竞态门控的回环测试桩。"""

    def do_POST(self):
        """按账号与测试标签返回准备结果或原生消息响应。@return None。"""
        if '/internal/tui-v2/prepare' in self.path:
            identity = json.loads(base64.b64decode(self.headers['x-v3-tui-reservation']))
            body = json.loads(self.rfile.read(int(self.headers['content-length'])))
            label = body['messages'][0]['content']
            account = identity['account_id']
            reservation = identity['reservation_id']
            cont = identity['continuation_only']
            agent_hint = identity.get('agent_hint')
            with self.lock:
                self.receipt_prepares.append({
                    'label': label,
                    'account_id': account,
                    'continuation_only': cont,
                    'agent_hint': agent_hint,
                    'reservation': reservation,
                })
            if account == 1 and label.startswith('subagent-prepare503-'):
                self.reply(503, {}, {'x-v3-tui-error-source': 'tui_prepare_exchange'})
                return
            if account == 1 and label.startswith(('subagent-parked-cap-', 'subagent-localfork-cap-')):
                self.reply(503, {}, {'x-v3-tui-prepare-reason': 'subagent_capacity'})
                return
            if account == 1 and label.startswith('subagent-binding400-'):
                self.reply(400, {}, {'x-v3-tui-prepare-reason': 'subagent_binding'})
                return
            handoff = 'continuation' if cont else 'new'
            with self.lock:
                self.pending[reservation] = (label, body, handoff)
            self.send_response(204)
            headers = {
                'x-v3-tui-handoff-kind': handoff,
                'x-v3-tui-managed-oauth': '1',
                'x-v3-tui-oauth-file': '1',
                'x-v3-tui-direct-https': '1',
                'x-v3-tui-preferred-cli': '2.1.293',
                'x-v3-tui-input-policy': '1',
                'x-v3-tui-body-policy': '1',
            }
            if agent_hint is not None:
                headers['x-v3-tui-agent-session'] = f'v3-tui-session:{reservation}'
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            return
        if '/internal/tui-v2/send' in self.path:
            identity = json.loads(base64.b64decode(self.headers['x-v3-tui-reservation']))
            account = identity['account_id']
            reservation = identity['reservation_id']
            with self.lock:
                label, body, handoff = self.pending.pop(reservation)
                self.records.append({
                    'label': label,
                    'account_id': account,
                    'reservation': reservation,
                    'handoff': handoff,
                    'agent_hint': identity.get('agent_hint'),
                })
                release = None
                if label.startswith('subagent-xrw-race-') and account == 2:
                    release = self.receipt_release.setdefault(label, threading.Event())
                    self.receipt_started.setdefault(label, threading.Event()).set()
            if release is not None and not release.wait(15):
                self.reply(504, {})
                return
            headers = {'x-v3-tui-message-id-mode': 'gateway'}
            if (account == 2 and label.startswith('subagent-fork429-')) or (
                account == 1 and label.startswith('subagent-localfork-429-')
            ):
                headers.update({
                    'x-v3-tui-error-source': 'managed_oauth_http',
                    'anthropic-ratelimit-unified-5h-status': 'rejected',
                    'anthropic-ratelimit-unified-5h-utilization': '1',
                    'anthropic-ratelimit-unified-5h-reset': str(int(time.time()) + 3600),
                })
                self.reply(
                    429,
                    {'type': 'error', 'error': {'type': 'rate_limit_error', 'message': '合成模型 429'}},
                    headers,
                )
                return
            if label.startswith('subagent-tool-t1-') and account == 2 and handoff == 'new':
                self.reply(200, {
                    'id': f'msg_acct{account}_{label}',
                    'type': 'message',
                    'role': 'assistant',
                    'model': body['model'],
                    'content': [{
                        'type': 'tool_use',
                        'id': 'tool_on_b',
                        'name': 'Read',
                        'input': {'file_path': 'b.txt'},
                    }],
                    'stop_reason': 'tool_use',
                    'usage': {'input_tokens': 2, 'output_tokens': 1},
                }, headers)
                return
            self.reply(200, {
                'id': f'msg_acct{account}_{label}',
                'type': 'message',
                'role': 'assistant',
                'model': body['model'],
                'content': [{'type': 'text', 'text': f'ok-acct-{account}'}],
                'stop_reason': 'end_turn',
                'usage': {'input_tokens': 2, 'output_tokens': 1},
            }, headers)
            return
        super().do_POST()

with ThreadingHTTPServer(('127.0.0.1', 0), SubagentFailoverHandler) as server:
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
            'tui_subagent_failover_roundtrip',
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

/// 真实网关入口端到端验证 CC V2 子代理全场景切号、重放、跨网关逆序防双投与负向安全边界。@return 无。
#[tokio::test]
#[ignore = "由 tui_subagent_failover_across_quota_capacity_prepare_replay_and_security_boundaries 启动回环发送器"]
async fn tui_subagent_failover_roundtrip() {
    use crate::service::agent_summary::{AGENT_SUMMARY_EXAMPLES, AGENT_SUMMARY_HEADER};
    use crate::service::request_session::claude_explicit_key;
    use crate::service::runtime_transport::tui_account_status;
    use crate::service::tui_backend::TUI_V2;
    use crate::service::tui_native_drain::TUI_V2_RECEIPT_VERSION;
    use axum::body::to_bytes;
    use reqwest::Client;
    use sha2::{Digest, Sha256};
    use std::env;

    let client = Client::builder().no_proxy().build().unwrap();
    let runtime = env::var("V3_RUNTIME_URL").unwrap();
    let (service, account_store) = test_gateway_service_with_scheduling(
        Arc::new(MemoryStore::new()),
        runtime.clone(),
        "http://127.0.0.1:1".into(),
        true,
    )
    .await;

    let setup_v2 = |idx: i64, prio: i32| {
        let service = &service;
        async move {
            let mut account = create_oauth_gateway_account_with_credentials(
                service,
                &format!("subagent-v2-{idx}@example.invalid"),
                &format!("synthetic-v2-access-{idx}"),
                &format!("synthetic-v2-refresh-{idx}"),
                Utc::now() + ChronoDuration::hours(1),
                10,
            )
            .await;
            account.priority = prio;
            account.proxy_url = "http://127.0.0.1:1".into();
            service.account_svc.update_account(&account).await.unwrap();
            let (binding, idle) = tui_account_status(&account).await.unwrap();
            assert!(idle);
            let state = service.account_svc.tui_backend(account.id).await.unwrap();
            service
                .account_svc
                .update_tui_backend(account.id, &state, TUI_V2, "", &binding)
                .await
                .unwrap();
            (account, binding)
        }
    };
    let (acct_a, binding_a) = setup_v2(1, 10).await;
    let (acct_b, binding_b) = setup_v2(2, 20).await;
    let mut acct_v1 = create_oauth_gateway_account_with_credentials(
        &service,
        "subagent-v1-3@example.invalid",
        "synthetic-v1-access-3",
        "synthetic-v1-refresh-3",
        Utc::now() + ChronoDuration::hours(1),
        10,
    )
    .await;
    acct_v1.priority = 30;
    service.account_svc.update_account(&acct_v1).await.unwrap();
    let v1_state = service.account_svc.tui_backend(acct_v1.id).await.unwrap();
    service
        .account_svc
        .update_tui_backend(acct_v1.id, &v1_state, "native293", "", "")
        .await
        .unwrap();

    let pool = service.account_svc.tui_database();
    let make_token = |id: i64, allowed: &str| ApiToken {
        id,
        name: format!("token-{id}"),
        token: format!("secret-{id}"),
        allowed_accounts: allowed.into(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let token_ab = make_token(401, "1,2");
    let token_a_only = make_token(402, "1");
    let token_av1 = make_token(403, "1,3");

    let sha256_hex = |value: &str| format!("{:x}", Sha256::digest(value.as_bytes()));
    let future_ms = || (Utc::now() + ChronoDuration::hours(1)).timestamp_millis();

    let set_rate_limit = |account_id: i64, limited: bool| {
        let account_store = &account_store;
        async move {
            if limited {
                account_store
                    .set_rate_limit(account_id, Utc::now() + ChronoDuration::hours(1))
                    .await
                    .unwrap();
            } else {
                account_store.clear_rate_limit(account_id).await.unwrap();
            }
        }
    };

    async fn insert_agent_receipt(
        pool: &sqlx::AnyPool,
        account_id: i64,
        token_id: i64,
        session: &str,
        binding: &str,
        agent_id: &str,
        expires_ms: i64,
    ) {
        let marker = format!(
            "#{:020}A{:x}",
            expires_ms,
            Sha256::digest(agent_id.as_bytes())
        );
        sqlx::query("INSERT INTO tui_native_turns VALUES($1,$2,$3,$4,$5,$6,$7)")
            .bind(Uuid::new_v4().to_string())
            .bind(account_id)
            .bind(token_id)
            .bind(session)
            .bind(binding)
            .bind(TUI_V2_RECEIPT_VERSION)
            .bind(marker)
            .execute(pool)
            .await
            .unwrap();
    }

    let build_payload = |session: &str, label: &str, extra_msgs: Vec<Value>| {
        let mut messages = vec![json!({"role": "user", "content": label})];
        messages.extend(extra_msgs);
        json!({
            "model": "claude-opus-5-5",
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
            "messages": messages
        })
    };

    async fn send_req(
        svc: &GatewayService,
        tok: &ApiToken,
        session: &str,
        agent_id: &str,
        ua: &str,
        payload: &Value,
    ) -> (StatusCode, Value) {
        let req = Request::builder()
            .method("POST")
            .uri("/v1/messages")
            .header("content-type", "application/json")
            .header("user-agent", ua)
            .header("x-claude-code-session-id", session)
            .header("x-claude-code-agent-id", agent_id)
            .body(Body::from(payload.to_string()))
            .unwrap();
        let resp = svc.handle_request(req, Some(tok)).await;
        let status = resp.status();
        let bytes = to_bytes(resp.into_body(), 16384).await.unwrap();
        let body: Value = serde_json::from_slice(&bytes)
            .unwrap_or_else(|_| json!({"raw": String::from_utf8_lossy(&bytes)}));
        (status, body)
    }

    let fetch_observations = || {
        let client = &client;
        let runtime = &runtime;
        async move {
            client
                .get(format!("{runtime}/observations"))
                .send()
                .await
                .unwrap()
                .json::<Vec<Value>>()
                .await
                .unwrap()
        }
    };

    let ua_293 = "claude-cli/2.1.293 (external, cli)";
    let agent_id = "ab5683dca17ef1410";

    // 1. 首轮子代理满额切号：账号 1 有 #A 回执且 5h 满额，账号 2 健康 -> 自动切账号 2 成功（200）。
    set_rate_limit(acct_a.id, true).await;
    let s1 = Uuid::new_v4().to_string();
    insert_agent_receipt(&pool, acct_a.id, token_ab.id, &s1, &binding_a, agent_id, future_ms()).await;
    let label_t1 = format!("subagent-turn1-{s1}");
    let p_t1 = build_payload(&s1, &label_t1, vec![]);
    let (st, body) = send_req(&service, &token_ab, &s1, agent_id, ua_293, &p_t1).await;
    assert_eq!(st, StatusCode::OK, "场景1首轮切号失败: {body}");
    assert_eq!(body["id"], format!("msg_acct2_{label_t1}"));

    // 2. 工具历史子代理满额切号 + P1-1 真实断流重放（V2 replay_route 命中账号 2）+ 切号后第 2 轮在账号 2 热续（账号 1 仍留未过期 #A）。
    let s2 = Uuid::new_v4().to_string();
    insert_agent_receipt(&pool, acct_a.id, token_ab.id, &s2, &binding_a, agent_id, future_ms()).await;
    sqlx::query("INSERT INTO tui_native_turns VALUES($1,$2,$3,$4,$5,$6,$7)")
        .bind(Uuid::new_v4().to_string())
        .bind(acct_a.id)
        .bind(token_ab.id)
        .bind(&s2)
        .bind(&binding_a)
        .bind(TUI_V2_RECEIPT_VERSION)
        .bind(r#"["tool_on_a"]"#)
        .execute(&pool)
        .await
        .unwrap();
    let label_tool = format!("subagent-tool-t1-{s2}");
    let p_tool1 = build_payload(
        &s2,
        &label_tool,
        vec![
            json!({"role": "assistant", "content": [{"type": "tool_use", "id": "tool_on_a", "name": "Read", "input": {"file_path": "a.txt"}}]}),
            json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool_on_a", "content": "A结果"}]}),
        ],
    );
    // 2a. 首个客户端切到账号 2 收到 200 后模拟断流（drop 响应体未读），保留 tui_reconnects 缓存。
    let req_2a = Request::builder()
        .method("POST")
        .uri("/v1/messages")
        .header("content-type", "application/json")
        .header("user-agent", ua_293)
        .header("x-claude-code-session-id", &s2)
        .header("x-claude-code-agent-id", agent_id)
        .body(Body::from(p_tool1.to_string()))
        .unwrap();
    let resp_2a = service.handle_request(req_2a, Some(&token_ab)).await;
    assert_eq!(resp_2a.status(), StatusCode::OK, "场景2a工具历史切号失败");
    drop(resp_2a);
    // 2b. P1-1 V2 断流原样重连（replay_route 命中账号 2，同时账号 1 仍有旧 #A）：直接重放原响应，零新增投递且不报 400。
    let obs_before_replay = fetch_observations().await.len();
    let (st_rep, body_rep) = send_req(&service, &token_ab, &s2, agent_id, ua_293, &p_tool1).await;
    assert_eq!(st_rep, StatusCode::OK, "场景2b V2 断流重放失败: {body_rep}");
    assert_eq!(body_rep["id"], format!("msg_acct2_{label_tool}"));
    assert_eq!(fetch_observations().await.len(), obs_before_replay);
    // 2c. 账号 2 返回了 tool_on_b，第 2 轮携 tool_result(tool_on_b) 与同 agent_id 到达：直达账号 2 热续，不报 400。
    let p_tool2 = build_payload(
        &s2,
        &label_tool,
        vec![
            json!({"role": "assistant", "content": [{"type": "tool_use", "id": "tool_on_a", "name": "Read", "input": {"file_path": "a.txt"}}]}),
            json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool_on_a", "content": "A结果"}]}),
            json!({"role": "assistant", "content": [{"type": "tool_use", "id": "tool_on_b", "name": "Read", "input": {"file_path": "b.txt"}}]}),
            json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool_on_b", "content": "B结果"}]}),
        ],
    );
    let (st2, body2) = send_req(&service, &token_ab, &s2, agent_id, ua_293, &p_tool2).await;
    assert_eq!(st2, StatusCode::OK, "场景2c第2轮热续失败: {body2}");
    assert_eq!(body2["id"], format!("msg_acct2_{label_tool}"));
    let obs = fetch_observations().await;
    let last_rec = obs.iter().rev().find(|r| r["label"] == label_tool).unwrap();
    assert_eq!(last_rec["account_id"], 2);
    assert_eq!(last_rec["handoff"], "continuation");

    // 3. P1-1 native293 切号与真实断流重放：账号 1 满额（有 #A），切到 native293 账号 3 后断流，原样重放仍 200 且零新增投递。
    let s_v1 = Uuid::new_v4().to_string();
    insert_agent_receipt(&pool, acct_a.id, token_av1.id, &s_v1, &binding_a, agent_id, future_ms()).await;
    sqlx::query("INSERT INTO tui_native_turns VALUES($1,$2,$3,$4,$5,$6,$7)")
        .bind(Uuid::new_v4().to_string())
        .bind(acct_a.id)
        .bind(token_av1.id)
        .bind(&s_v1)
        .bind(&binding_a)
        .bind(TUI_V2_RECEIPT_VERSION)
        .bind(r#"["tool_to_v1"]"#)
        .execute(&pool)
        .await
        .unwrap();
    let label_v1 = format!("subagent-v1-{s_v1}");
    let p_v1 = build_payload(
        &s_v1,
        &label_v1,
        vec![
            json!({"role": "assistant", "content": [{"type": "tool_use", "id": "tool_to_v1", "name": "Read", "input": {"file_path": "v.txt"}}]}),
            json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool_to_v1", "content": "V1结果"}]}),
        ],
    );
    let req_v1 = Request::builder()
        .method("POST")
        .uri("/v1/messages")
        .header("content-type", "application/json")
        .header("user-agent", ua_293)
        .header("x-claude-code-session-id", &s_v1)
        .header("x-claude-code-agent-id", agent_id)
        .body(Body::from(p_v1.to_string()))
        .unwrap();
    let resp_v1 = service.handle_request(req_v1, Some(&token_av1)).await;
    assert_eq!(resp_v1.status(), StatusCode::OK, "场景3a native293 切号失败");
    drop(resp_v1);
    let obs_v1_before = fetch_observations().await.len();
    let (st_v1_rep, body_v1_rep) = send_req(&service, &token_av1, &s_v1, agent_id, ua_293, &p_v1).await;
    assert_eq!(st_v1_rep, StatusCode::OK, "场景3b native293 断流重放失败: {body_v1_rep}");
    assert_eq!(body_v1_rep["id"], "msg_rate_limit");
    let obs_v1_after = fetch_observations().await;
    assert_eq!(obs_v1_after.len(), obs_v1_before);
    assert_eq!(obs_v1_after.last().unwrap()["account_id"], 3);

    // 4. 单账号池保护 + 负向安全边界（账号 1 仍满额）：
    // 4a. 单账号池仅授权满额的账号 1 -> 直接返回 503，不误转 429 all accounts are busy。
    let s_alone = Uuid::new_v4().to_string();
    insert_agent_receipt(&pool, acct_a.id, token_a_only.id, &s_alone, &binding_a, agent_id, future_ms()).await;
    let p_alone = build_payload(&s_alone, &format!("subagent-alone-{s_alone}"), vec![]);
    let (st_alone, body_alone) = send_req(&service, &token_a_only, &s_alone, agent_id, ua_293, &p_alone).await;
    assert_eq!(st_alone, StatusCode::SERVICE_UNAVAILABLE, "场景4a单账号池不应转429: {body_alone}");
    // 4b. claude_code_280 无工具子代理不切号（仍 503）。
    let (st_280, _) = send_req(&service, &token_ab, &s1, agent_id, "claude-cli/2.1.280 (external, cli)", &p_t1).await;
    assert_eq!(st_280, StatusCode::SERVICE_UNAVAILABLE);
    // 4c. 未配对 tool_result（history_verified=false）不得切号至健康账号 2（锁定满额账号 1 返回 503，零新增投递）。
    let obs_unp_before = fetch_observations().await.len();
    let p_unpaired = build_payload(
        &s1,
        &format!("subagent-unpaired-{s1}"),
        vec![json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool_missing", "content": "孤儿"}]})],
    );
    let (st_unp, _) = send_req(&service, &token_ab, &s1, agent_id, ua_293, &p_unpaired).await;
    assert_eq!(st_unp, StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(fetch_observations().await.len(), obs_unp_before);
    // 4d. native_summary 进度摘要仍锁定原工具账号 1，不切账号 2。
    let s_sum = Uuid::new_v4().to_string();
    sqlx::query("INSERT INTO tui_native_turns VALUES($1,$2,$3,$4,$5,$6,$7)")
        .bind(Uuid::new_v4().to_string())
        .bind(acct_a.id)
        .bind(token_ab.id)
        .bind(&s_sum)
        .bind(&binding_a)
        .bind(TUI_V2_RECEIPT_VERSION)
        .bind(r#"["tool_sum"]"#)
        .execute(&pool)
        .await
        .unwrap();
    let mut p_sum = build_payload(
        &s_sum,
        &format!("subagent-sum-{s_sum}"),
        vec![
            json!({"role": "assistant", "content": [{"type": "tool_use", "id": "tool_sum", "name": "Read", "input": {"file_path": "s.txt"}}]}),
            json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool_sum", "content": "摘要材料"}]}),
            json!({"role": "user", "content": format!("{AGENT_SUMMARY_HEADER}{AGENT_SUMMARY_EXAMPLES}")}),
        ],
    );
    p_sum.as_object_mut().unwrap().remove("tools");
    p_sum.as_object_mut().unwrap().remove("system");
    assert!(crate::service::agent_summary::messages_summary(&p_sum).is_some());
    let (st_sum, _) = send_req(&service, &token_ab, &s_sum, agent_id, ua_293, &p_sum).await;
    assert_eq!(st_sum, StatusCode::SERVICE_UNAVAILABLE);

    // 4e. 凭证交接保护（!gateway_ready()）：主会话绑定账号 1 且账号 1 处于本地管理/交接中 -> 拒绝切号返回 503。
    let s_hand = Uuid::new_v4().to_string();
    insert_agent_receipt(&pool, acct_a.id, token_ab.id, &s_hand, &binding_a, agent_id, future_ms()).await;
    let hand_key = claude_explicit_key(token_ab.id, &s_hand);
    sqlx::query("INSERT INTO gateway_session_bindings VALUES($1,$2,'rev-hand',$3,$3,$4)")
        .bind(&hand_key)
        .bind(acct_a.id)
        .bind(Utc::now().timestamp_millis())
        .bind(future_ms())
        .execute(&pool)
        .await
        .unwrap();
    sqlx::query("INSERT INTO oauth_account_ownerships(account_id, record_json) VALUES($1, $2)")
        .bind(acct_a.id)
        .bind(json!({"schema_version": 1, "owner": "local", "updated_at_ms": Utc::now().timestamp_millis()}).to_string())
        .execute(&pool)
        .await
        .unwrap();
    let p_hand = build_payload(&s_hand, &format!("subagent-handoff-{s_hand}"), vec![]);
    let (st_hand, _) = send_req(&service, &token_ab, &s_hand, agent_id, ua_293, &p_hand).await;
    assert_eq!(st_hand, StatusCode::SERVICE_UNAVAILABLE);
    sqlx::query("DELETE FROM oauth_account_ownerships WHERE account_id=$1")
        .bind(acct_a.id)
        .execute(&pool)
        .await
        .unwrap();

    // 恢复账号 1 健康，验证以下场景：
    set_rate_limit(acct_a.id, false).await;

    // 5. P1-2 准备通道 503 切号 + P1-3 停放工具冷续 subagent_capacity 切号 + subagent_binding 400 不切号。
    let s5 = Uuid::new_v4().to_string();
    insert_agent_receipt(&pool, acct_a.id, token_ab.id, &s5, &binding_a, agent_id, future_ms()).await;
    let label_p503 = format!("subagent-prepare503-{s5}");
    let (st_p503, body_p503) = send_req(&service, &token_ab, &s5, agent_id, ua_293, &build_payload(&s5, &label_p503, vec![])).await;
    assert_eq!(st_p503, StatusCode::OK, "场景5a准备期503切号失败: {body_p503}");
    assert_eq!(body_p503["id"], format!("msg_acct2_{label_p503}"));

    let s5_cap = Uuid::new_v4().to_string();
    insert_agent_receipt(&pool, acct_a.id, token_ab.id, &s5_cap, &binding_a, agent_id, future_ms()).await;
    sqlx::query("INSERT INTO tui_native_turns VALUES($1,$2,$3,$4,$5,$6,$7)")
        .bind(Uuid::new_v4().to_string())
        .bind(acct_a.id)
        .bind(token_ab.id)
        .bind(&s5_cap)
        .bind(&binding_a)
        .bind(TUI_V2_RECEIPT_VERSION)
        .bind(r#"["tool_parked_cap"]"#)
        .execute(&pool)
        .await
        .unwrap();
    let label_cap = format!("subagent-parked-cap-{s5_cap}");
    let p_cap = build_payload(
        &s5_cap,
        &label_cap,
        vec![
            json!({"role": "assistant", "content": [{"type": "tool_use", "id": "tool_parked_cap", "name": "Read", "input": {"file_path": "c.txt"}}]}),
            json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool_parked_cap", "content": "停放结果"}]}),
        ],
    );
    let (st_cap, body_cap) = send_req(&service, &token_ab, &s5_cap, agent_id, ua_293, &p_cap).await;
    assert_eq!(st_cap, StatusCode::OK, "场景5b停放容量不足切号失败: {body_cap}");
    assert_eq!(body_cap["id"], format!("msg_acct2_{label_cap}"));

    let label_bind400 = format!("subagent-binding400-{s5}");
    let (st_b400, _) = send_req(&service, &token_ab, &s5, agent_id, ua_293, &build_payload(&s5, &label_bind400, vec![])).await;
    assert_eq!(st_b400, StatusCode::BAD_REQUEST, "场景5c subagent_binding 400 不应切号");
    let (st_unp_healthy, _) = send_req(&service, &token_ab, &s1, agent_id, ua_293, &p_unpaired).await;
    assert_eq!(st_unp_healthy, StatusCode::BAD_REQUEST, "场景5d 原账号健康时未配对工具结果应报 400");

    // 6. P1-4 已有历史分叉保留健康原账号优先：主会话已绑账号 2，但账号 1 健康且持 #A 与已完成 #E -> 优先命中账号 1。
    let s6 = Uuid::new_v4().to_string();
    insert_agent_receipt(&pool, acct_a.id, token_ab.id, &s6, &binding_a, agent_id, future_ms()).await;
    let done_marker = format!("#{:020}E{}", future_ms(), sha256_hex(r#"["tool_done_a"]"#));
    sqlx::query("INSERT INTO tui_native_turns VALUES($1,$2,$3,$4,$5,$6,$7)")
        .bind(Uuid::new_v4().to_string())
        .bind(acct_a.id)
        .bind(token_ab.id)
        .bind(&s6)
        .bind(&binding_a)
        .bind(TUI_V2_RECEIPT_VERSION)
        .bind(done_marker)
        .execute(&pool)
        .await
        .unwrap();
    let s6_key = claude_explicit_key(token_ab.id, &s6);
    sqlx::query("INSERT INTO gateway_session_bindings VALUES($1,$2,'rev-s6',$3,$3,$4)")
        .bind(&s6_key)
        .bind(acct_b.id)
        .bind(Utc::now().timestamp_millis())
        .bind(future_ms())
        .execute(&pool)
        .await
        .unwrap();
    let label_p14 = format!("subagent-p14-{s6}");
    let p_p14 = build_payload(
        &s6,
        &label_p14,
        vec![
            json!({"role": "assistant", "content": [{"type": "tool_use", "id": "tool_done_a", "name": "Read", "input": {"file_path": "d.txt"}}]}),
            json!({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "tool_done_a", "content": "已完成结果"},
                {"type": "text", "text": "继续追问"}
            ]}),
        ],
    );
    let (st_p14, body_p14) = send_req(&service, &token_ab, &s6, agent_id, ua_293, &p_p14).await;
    assert_eq!(st_p14, StatusCode::OK, "场景6已有分叉原账号优先失败: {body_p14}");
    assert_eq!(body_p14["id"], format!("msg_acct1_{label_p14}"));

    // 7. 双活开放轮歧义自愈 + 原账号移出白名单自愈。
    let s7 = Uuid::new_v4().to_string();
    for (aid, b) in [(acct_a.id, &binding_a), (acct_b.id, &binding_b)] {
        sqlx::query("INSERT INTO tui_native_turns VALUES($1,$2,$3,$4,$5,$6,$7)")
            .bind(Uuid::new_v4().to_string())
            .bind(aid)
            .bind(token_ab.id)
            .bind(&s7)
            .bind(b)
            .bind(TUI_V2_RECEIPT_VERSION)
            .bind(r#"["tool_other_live"]"#)
            .execute(&pool)
            .await
            .unwrap();
    }
    let label_amb = format!("subagent-ambig-{s7}");
    let (st_amb, body_amb) = send_req(&service, &token_ab, &s7, "fresh-agent-ambig", ua_293, &build_payload(&s7, &label_amb, vec![])).await;
    assert_eq!(st_amb, StatusCode::OK, "场景7a双活歧义自愈失败: {body_amb}");

    let token_b_only = make_token(404, "2");
    let s7_wl = Uuid::new_v4().to_string();
    insert_agent_receipt(&pool, acct_a.id, token_b_only.id, &s7_wl, &binding_a, agent_id, future_ms()).await;
    let label_wl = format!("subagent-whitelist-{s7_wl}");
    let (st_wl, body_wl) = send_req(&service, &token_b_only, &s7_wl, agent_id, ua_293, &build_payload(&s7_wl, &label_wl, vec![])).await;
    assert_eq!(st_wl, StatusCode::OK, "场景7b白名单摘除自愈失败: {body_wl}");
    assert_eq!(body_wl["id"], format!("msg_acct2_{label_wl}"));

    // 8. P0-1 端到端跨网关逆序竞争（两台独立 GatewayService 共享同一 SQLite，G1 先切 B 在途，A 恢复后 G2 同请求重试必被 409 拦住、仅投递 1 次）。
    let store2 = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
    let usage2 = Arc::new(UsageStore::new(pool.clone()));
    let diag2 = Arc::new(DiagnosticsStore::new(pool.clone()));
    let settings2 = Arc::new(SettingsStore::new(pool.clone()));
    let sched2 = Arc::new(V3Scheduler::new(Arc::new(SchedulingStore::new(pool.clone()))));
    sched2.reload(&settings2).await.unwrap();
    let acct_svc2 = Arc::new(
        AccountService::new_with_oauth_token_url(
            store2,
            Arc::new(MemoryStore::new()),
            settings2.clone(),
            "http://127.0.0.1:1".into(),
        )
        .with_scheduler(sched2),
    );
    let mut service2 = GatewayService::new(acct_svc2, Arc::new(Rewriter::new()), settings2, usage2)
        .with_diagnostics(diag2);
    service2.upstream_base = runtime.clone();

    set_rate_limit(acct_a.id, true).await;
    let s8 = Uuid::new_v4().to_string();
    insert_agent_receipt(&pool, acct_a.id, token_ab.id, &s8, &binding_a, agent_id, future_ms()).await;
    sqlx::query("INSERT INTO tui_native_turns VALUES($1,$2,$3,$4,$5,$6,$7)")
        .bind(Uuid::new_v4().to_string())
        .bind(acct_a.id)
        .bind(token_ab.id)
        .bind(&s8)
        .bind(&binding_a)
        .bind(TUI_V2_RECEIPT_VERSION)
        .bind(r#"["tool_xrw"]"#)
        .execute(&pool)
        .await
        .unwrap();
    let label_xrw = format!("subagent-xrw-race-{s8}");
    let p_xrw = build_payload(
        &s8,
        &label_xrw,
        vec![
            json!({"role": "assistant", "content": [{"type": "tool_use", "id": "tool_xrw", "name": "Read", "input": {"file_path": "x.txt"}}]}),
            json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool_xrw", "content": "跨网关结果"}]}),
        ],
    );
    let (res_g1, res_g2) = tokio::join!(
        send_req(&service, &token_ab, &s8, agent_id, ua_293, &p_xrw),
        async {
            client
                .get(format!("{runtime}/receipt-started/{label_xrw}"))
                .send()
                .await
                .unwrap()
                .error_for_status()
                .unwrap();
            // A 此时恢复健康，独立网关 G2 收到完全相同请求尝试热续 A，必须被双向互斥拦截 409。
            set_rate_limit(acct_a.id, false).await;
            let g2 = send_req(&service2, &token_ab, &s8, agent_id, ua_293, &p_xrw).await;
            client
                .post(format!("{runtime}/receipt-release/{label_xrw}"))
                .send()
                .await
                .unwrap()
                .error_for_status()
                .unwrap();
            g2
        }
    );
    assert_eq!(res_g1.0, StatusCode::OK, "场景8 G1 分叉至 B 应成功: {}", res_g1.1);
    assert_eq!(res_g2.0, StatusCode::CONFLICT, "场景8 G2 逆序热续 A 必须报 409: {}", res_g2.1);
    let final_obs = fetch_observations().await;
    let xrw_sent: Vec<_> = final_obs.iter().filter(|r| r["label"] == label_xrw).collect();
    assert_eq!(xrw_sent.len(), 1, "跨网关逆序竞争下实际模型只能投递 1 次: {xrw_sent:?}");
    assert_eq!(xrw_sent[0]["account_id"], 2);

    // 9. P1-1 独立分叉收到明确 HTTP 429 耗尽后不得落 1 小时终态：A 满额 -> 分叉至 B 收 429 ->
    //    随后 A 恢复（B 仍在 429 冷却中），客户端原样重试必须命中原账号 A 成功 200，绝不误报 409。
    set_rate_limit(acct_a.id, true).await;
    let s9 = Uuid::new_v4().to_string();
    insert_agent_receipt(&pool, acct_a.id, token_ab.id, &s9, &binding_a, agent_id, future_ms()).await;
    sqlx::query("INSERT INTO tui_native_turns VALUES($1,$2,$3,$4,$5,$6,$7)")
        .bind(Uuid::new_v4().to_string())
        .bind(acct_a.id)
        .bind(token_ab.id)
        .bind(&s9)
        .bind(&binding_a)
        .bind(TUI_V2_RECEIPT_VERSION)
        .bind(r#"["tool_fork429"]"#)
        .execute(&pool)
        .await
        .unwrap();
    let label_f429 = format!("subagent-fork429-{s9}");
    let p_f429 = build_payload(
        &s9,
        &label_f429,
        vec![
            json!({"role": "assistant", "content": [{"type": "tool_use", "id": "tool_fork429", "name": "Read", "input": {"file_path": "f.txt"}}]}),
            json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool_fork429", "content": "限流测试"}]}),
        ],
    );
    let (st_f429_1, body_f429_1) = send_req(&service, &token_ab, &s9, agent_id, ua_293, &p_f429).await;
    assert_eq!(st_f429_1, StatusCode::TOO_MANY_REQUESTS, "场景9首次全池429应返回429: {body_f429_1}");
    // 恢复 A 健康，B 因 5h 429 仍处于限流状态 -> 原样重试必须直接热续 A 返回 200。
    set_rate_limit(acct_a.id, false).await;
    let (st_f429_2, body_f429_2) = send_req(&service, &token_ab, &s9, agent_id, ua_293, &p_f429).await;
    assert_eq!(st_f429_2, StatusCode::OK, "场景9分叉429后原账号恢复重试不应被误杀409: {body_f429_2}");
    assert_eq!(body_f429_2["id"], format!("msg_acct1_{label_f429}"));
    set_rate_limit(acct_b.id, false).await;

    // 10. P1-2 健康原账号命中 local_fork 后，准备期 subagent_capacity 与上游 429 均须撤回原准备并切向备用账号 B。
    for (prefix, tool_id) in [
        ("subagent-localfork-cap", "tool_lf_cap"),
        ("subagent-localfork-429", "tool_lf_429"),
    ] {
        set_rate_limit(acct_a.id, false).await;
        set_rate_limit(acct_b.id, false).await;
        let s10 = Uuid::new_v4().to_string();
        insert_agent_receipt(&pool, acct_a.id, token_ab.id, &s10, &binding_a, agent_id, future_ms()).await;
        let done_lf = format!(
            "#{:020}E{}",
            future_ms(),
            sha256_hex(&serde_json::to_string(&[tool_id]).unwrap())
        );
        sqlx::query("INSERT INTO tui_native_turns VALUES($1,$2,$3,$4,$5,$6,$7)")
            .bind(Uuid::new_v4().to_string())
            .bind(acct_a.id)
            .bind(token_ab.id)
            .bind(&s10)
            .bind(&binding_a)
            .bind(TUI_V2_RECEIPT_VERSION)
            .bind(done_lf)
            .execute(&pool)
            .await
            .unwrap();
        let label_lf = format!("{prefix}-{s10}");
        let p_lf = build_payload(
            &s10,
            &label_lf,
            vec![
                json!({"role": "assistant", "content": [{"type": "tool_use", "id": tool_id, "name": "Read", "input": {"file_path": "lf.txt"}}]}),
                json!({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": tool_id, "content": "已完成工具"},
                    {"type": "text", "text": "继续分析"}
                ]}),
            ],
        );
        let (st_lf, body_lf) = send_req(&service, &token_ab, &s10, agent_id, ua_293, &p_lf).await;
        assert_eq!(st_lf, StatusCode::OK, "场景10 local_fork({prefix})切号失败: {body_lf}");
        assert_eq!(body_lf["id"], format!("msg_acct2_{label_lf}"));
    }

    // 11. P0-1 & P1-3：CC V2 非流式 JSON 带 safeguards 取得 200 后丢弃响应体并热更新模式重连，
    // 必须零重复投递且重连仍返回首次冻结的 MockBlock 结论（不随热更新漂移为 not_flagged）。
    set_rate_limit(acct_a.id, true).await;
    service.warmup_intercept_config.write().await.auto_mode_safeguard_mode =
        AutoModeSafeguardMode::MockBlock;
    let s11 = Uuid::new_v4().to_string();
    insert_agent_receipt(&pool, acct_a.id, token_ab.id, &s11, &binding_a, agent_id, future_ms()).await;
    sqlx::query("INSERT INTO tui_native_turns VALUES($1,$2,$3,$4,$5,$6,$7)")
        .bind(Uuid::new_v4().to_string())
        .bind(acct_a.id)
        .bind(token_ab.id)
        .bind(&s11)
        .bind(&binding_a)
        .bind(TUI_V2_RECEIPT_VERSION)
        .bind(r#"["tool_sg_a"]"#)
        .execute(&pool)
        .await
        .unwrap();
    let label_sg = format!("subagent-tool-t1-sg-{s11}");
    let mut p_sg = build_payload(
        &s11,
        &label_sg,
        vec![
            json!({"role": "assistant", "content": [{"type": "tool_use", "id": "tool_sg_a", "name": "Read", "input": {"file_path": "sg.txt"}}]}),
            json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool_sg_a", "content": "SG结果"}]}),
        ],
    );
    p_sg["safeguards"] = json!([{"type": "dangerous_tool_use"}]);
    let req_sg1 = Request::builder()
        .method("POST")
        .uri("/v1/messages")
        .header("content-type", "application/json")
        .header("user-agent", ua_293)
        .header("x-claude-code-session-id", &s11)
        .header("x-claude-code-agent-id", agent_id)
        .body(Body::from(p_sg.to_string()))
        .unwrap();
    let resp_sg1 = service.handle_request(req_sg1, Some(&token_ab)).await;
    assert_eq!(resp_sg1.status(), StatusCode::OK, "场景11a 首次带 safeguards 生成失败");
    drop(resp_sg1);
    let obs_sg_before = fetch_observations().await.len();
    // 管理员在重连窗口内热更新为 MockAllow，同一生成重连仍须保持首次冻结的 MockBlock 且零新增投递。
    service.warmup_intercept_config.write().await.auto_mode_safeguard_mode =
        AutoModeSafeguardMode::MockAllow;
    let (st_sg2, body_sg2) = send_req(&service, &token_ab, &s11, agent_id, ua_293, &p_sg).await;
    assert_eq!(st_sg2, StatusCode::OK, "场景11b 带 safeguards 重连失败: {body_sg2}");
    assert_eq!(fetch_observations().await.len(), obs_sg_before, "JSON 兜底不得提前确认交付导致二次投递");
    assert_eq!(
        body_sg2["safeguard_results"][0]["status"]["tool_uses"]["tool_on_b"]["outcome"],
        "flagged",
        "重连响应须保持首次冻结的 MockBlock 结论: {body_sg2}"
    );
    service.warmup_intercept_config.write().await.auto_mode_safeguard_mode =
        AutoModeSafeguardMode::Passthrough;
}

/// 核对本地预处理 mock（suggestion、away_summary、cli_bg_status）在入站声明 `dangerous_tool_use`
/// 且开启 `intercept_auto_mode_safeguard_mode` 时补齐空 `tool_uses` 的 `safeguard_results`，避免
/// Claude Code 在辅助分叉请求结束后锁存整条会话回退本地分类器；未开启或未声明时不注入。@return 无。
#[tokio::test]
async fn local_preprocess_mocks_inject_safeguard_results_when_request_declares_dangerous_tool_use() {
    use super::{
        AWAY_SUMMARY_PROMPT, AssistantPrefillInterceptConfig, AutoModeSafeguardMode,
        CliBgStatusClassifierConfig, CliBgStatusClassifierMode, GeminiService,
    };

    let gateway = test_gateway_service().await;
    gateway
        .settings_store
        .upsert_many(&HashMap::from([
            ("allowed_claude_code_versions".into(), "2.1.293".into()),
            ("intercept_warmup_suggestion_enabled".into(), "true".into()),
            ("intercept_warmup_away_summary_enabled".into(), "true".into()),
            ("intercept_auto_mode_safeguard_mode".into(), "mock_allow".into()),
        ]))
        .await
        .unwrap();
    gateway.reload_access_policy().await.unwrap();
    gateway.reload_warmup_intercept_config().await.unwrap();
    *gateway.assistant_prefill_intercept_config.write().await = AssistantPrefillInterceptConfig {
        enabled: true,
        models: vec!["claude-sonnet-5".to_owned()],
    };
    *gateway.cli_bg_status_classifier_config.write().await = CliBgStatusClassifierConfig {
        mode: CliBgStatusClassifierMode::Mock,
        models: vec!["claude-fable-5-1".to_owned()],
    };

    let gemini = Arc::new(GeminiService::new(gateway.account_svc.tui_database()));
    let api = ApiToken {
        id: 1,
        name: "合成调用方".into(),
        token: "synthetic-local-safeguard".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let expected_safeguard = json!([{
        "type": "dangerous_tool_use",
        "status": {
            "type": "available",
            "tool_uses": {},
        },
    }]);
    let safeguard_field = json!([{
        "type": "dangerous_tool_use",
        "classifier_context": {"permission_mode": "auto"},
    }]);

    let make_headers = |app: &str| {
        let mut headers = HeaderMap::new();
        headers.insert(
            "x-session-id",
            HeaderValue::from_static("8dfd6fef-6d14-4e5d-b179-cef20132f120"),
        );
        headers.insert(
            "user-agent",
            HeaderValue::from_static("claude-cli/2.1.293 (external, cli)"),
        );
        headers.insert("x-app", HeaderValue::from_str(app).unwrap());
        headers
    };
    let send = |payload: Value, app: &str| {
        let gateway = &gateway;
        let gemini = gemini.clone();
        let api = api.clone();
        let headers = make_headers(app);
        async move {
            let mut req = Request::builder()
                .method("POST")
                .uri("/v1/messages")
                .extension(gemini)
                .body(Body::from(payload.to_string()))
                .unwrap();
            *req.headers_mut() = headers;
            gateway.handle_request(req, Some(&api)).await
        }
    };
    let parse_sse = |bytes: &[u8]| -> Vec<Value> {
        std::str::from_utf8(bytes)
            .unwrap()
            .lines()
            .filter_map(|line| line.strip_prefix("data: "))
            .map(|payload| serde_json::from_str::<Value>(payload).unwrap())
            .collect()
    };

    // 1. AGY 路径 suggestion SSE（命中线上真实复现场景）与 away_summary JSON
    let mut agy_suggestion = json!({
        "model": "gemini-4-neon",
        "max_tokens": 64,
        "stream": true,
        "safeguards": safeguard_field,
        "messages": [
            {"role": "assistant", "content": "合成回答"},
            {"role": "user", "content": [{"type": "text", "text": "[SUGGESTION MODE: Suggest what the user might naturally type next into Claude Code.]"}]},
        ],
    });
    let resp = send(agy_suggestion.clone(), "cli").await;
    assert_eq!(resp.status(), StatusCode::OK);
    let wire = body::to_bytes(resp.into_body(), 16 * 1024).await.unwrap();
    let events = parse_sse(&wire);
    let delta = events
        .iter()
        .find(|event| event["type"] == "message_delta")
        .expect("AGY suggestion SSE 应含 message_delta");
    assert_eq!(delta["delta"]["safeguard_results"], expected_safeguard);

    let agy_away_json = json!({
        "model": "gemini-4-neon",
        "max_tokens": 64,
        "stream": false,
        "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
        "safeguards": safeguard_field,
        "messages": [
            {"role": "assistant", "content": "合成回答"},
            {"role": "user", "content": [{"type": "text", "text": AWAY_SUMMARY_PROMPT}]},
        ],
    });
    let resp = send(agy_away_json, "cli").await;
    assert_eq!(resp.status(), StatusCode::OK);
    let body_json: Value =
        serde_json::from_slice(&body::to_bytes(resp.into_body(), 16 * 1024).await.unwrap())
            .unwrap();
    assert_eq!(body_json["id"], "msg_mock_away_summary");
    assert_eq!(body_json["safeguard_results"], expected_safeguard);

    // 2. CC 路径 suggestion SSE、cli_bg_status JSON 与 assistant_prefill 400
    let cc_suggestion = json!({
        "model": "claude-opus-5-5",
        "max_tokens": 64,
        "stream": true,
        "safeguards": safeguard_field,
        "messages": [
            {"role": "assistant", "content": "合成回答"},
            {"role": "user", "content": [{"type": "text", "text": "[SUGGESTION MODE: Suggest what the user might naturally type next into Claude Code.]"}]},
        ],
    });
    let resp = send(cc_suggestion.clone(), "cli").await;
    assert_eq!(resp.status(), StatusCode::OK);
    let wire = body::to_bytes(resp.into_body(), 16 * 1024).await.unwrap();
    let events = parse_sse(&wire);
    let delta = events
        .iter()
        .find(|event| event["type"] == "message_delta")
        .expect("CC suggestion SSE 应含 message_delta");
    assert_eq!(delta["delta"]["safeguard_results"], expected_safeguard);

    let mut bg_status = cli_bg_status_classifier_body("working", "合成后台状态");
    bg_status["safeguards"] = safeguard_field.clone();
    let resp = send(bg_status, "cli-bg").await;
    assert_eq!(resp.status(), StatusCode::OK);
    let bg_json: Value =
        serde_json::from_slice(&body::to_bytes(resp.into_body(), 16 * 1024).await.unwrap())
            .unwrap();
    assert_eq!(bg_json["id"], "msg_mock_cli_bg_status_classifier");
    assert_eq!(bg_json["safeguard_results"], expected_safeguard);

    let prefill = json!({
        "model": "claude-sonnet-5",
        "max_tokens": 32,
        "safeguards": safeguard_field,
        "messages": [
            {"role": "user", "content": "合成问题"},
            {"role": "assistant", "content": "半句"},
        ],
    });
    let resp = send(prefill, "cli").await;
    assert_eq!(resp.status(), StatusCode::BAD_REQUEST);

    // 3. 未声明 dangerous_tool_use 时不得注入 safeguard_results
    agy_suggestion.as_object_mut().unwrap().remove("safeguards");
    let resp = send(agy_suggestion, "cli").await;
    assert_eq!(resp.status(), StatusCode::OK);
    let wire = body::to_bytes(resp.into_body(), 16 * 1024).await.unwrap();
    let events = parse_sse(&wire);
    let delta = events
        .iter()
        .find(|event| event["type"] == "message_delta")
        .unwrap();
    assert!(delta["delta"].get("safeguard_results").is_none());

    // 4. 关闭兜底（passthrough）时即使声明 safeguards 也不得注入
    gateway
        .warmup_intercept_config
        .write()
        .await
        .auto_mode_safeguard_mode = AutoModeSafeguardMode::Passthrough;
    let resp = send(cc_suggestion, "cli").await;
    assert_eq!(resp.status(), StatusCode::OK);
    let wire = body::to_bytes(resp.into_body(), 16 * 1024).await.unwrap();
    let events = parse_sse(&wire);
    let delta = events
        .iter()
        .find(|event| event["type"] == "message_delta")
        .unwrap();
    assert!(delta["delta"].get("safeguard_results").is_none());
}
