//! 被动用量、请求编码解码与错误脱敏单元测试。

use super::*;

#[test]
fn native_pool_maps_only_session_and_preserves_original_conflicts() {
    let real = "11111111-1111-4111-8111-111111111111";
    let target = "22222222-2222-4222-8222-222222222222";
    let original = serde_json::json!({"metadata":{"user_id":serde_json::json!({"session_id":real,"device_id":"synthetic","extra":"kept"}).to_string()},
        "system":[{"type":"text","text":"合成 billing 原文"}],"messages":[{"role":"user","content":"合成历史"}],"thread":{"previous_message_id":"msg_original"}});
    let headers = vec![
        ("X-Claude-Code-Session-Id".into(), real.into()),
        ("x-claude-code-prompt-id".into(), target.into()),
        ("x-claude-code-agent-id".into(), "child-original".into()),
        (
            "x-claude-code-parent-agent-id".into(),
            "parent-original".into(),
        ),
    ];
    let rewrite = UpstreamSessionRewrite {
        message: Some(UpstreamSessionPoolResolve {
            real_session_id: real.into(),
            upstream_session_id: Some(target.into()),
            action: UpstreamSessionPoolAction::Mapped,
            active_count: 1,
            oldest_last_seen_ms: None,
            newest_last_seen_ms: None,
        }),
        ..Default::default()
    };
    let (mapped, outgoing, context) =
        map_native_session(&original, &headers, &rewrite).unwrap();
    assert_eq!(context, serde_json::json!({}), "显式子代理身份保持原来源");
    assert_eq!(
        extract_session_id_from_body(&mapped).as_deref(),
        Some(target)
    );
    assert_eq!(
        extract_session_id_from_body(&original).as_deref(),
        Some(real)
    );
    for field in ["system", "messages", "thread"] {
        assert_eq!(mapped[field], original[field]);
    }
    let user: Value =
        serde_json::from_str(mapped["metadata"]["user_id"].as_str().unwrap()).unwrap();
    assert_eq!(user["device_id"], "synthetic");
    assert_eq!(user["extra"], "kept");
    assert_eq!(outgoing[0].1, target);
    assert_eq!(&outgoing[1..], &headers[1..]);
    for invalid in [
        vec![("x-claude-code-session-id".into(), target.into())],
        vec![headers[0].clone(), headers[0].clone()],
        vec![("x-claude-code-session-id".into(), String::new())],
    ] {
        assert!(native_pool_session(&invalid, &original).is_none());
        assert!(map_native_session(&original, &invalid, &rewrite).is_err());
    }
    let head_only = serde_json::json!({"messages":[]});
    let (mapped, outgoing, context) =
        map_native_session(&head_only, &headers, &rewrite).unwrap();
    assert_eq!(context, serde_json::json!({}));
    assert_eq!(mapped.as_ref(), &head_only);
    assert_eq!(
        native_pool_session(&outgoing, &mapped).as_deref(),
        Some(target)
    );
    assert!(native_pool_session(&[], &head_only).is_none());
    let main_headers = vec![headers[0].clone()];
    let (_, _, context) = map_native_session(&original, &main_headers, &rewrite).unwrap();
    assert_eq!(context["agentKind"], "main");
    assert_eq!(
        context["agentId"], real,
        "隐式主代理 ID 仍指向真实会话，供子代理关联"
    );
    let incomplete_child = vec![
        headers[0].clone(),
        ("x-claude-code-request-class".into(), "subagent".into()),
    ];
    let (_, _, context) = map_native_session(&head_only, &incomplete_child, &rewrite).unwrap();
    assert_eq!(
        context,
        serde_json::json!({}),
        "缺失子代理身份继续交原校验拒绝"
    );
    let (same, same_headers, _) =
        map_native_session(&original, &headers, &UpstreamSessionRewrite::default()).unwrap();
    assert_eq!(same.as_ref(), &original);
    assert_eq!(same_headers.as_ref(), headers);
}

/// 普通请求在任一发送器代次使用相同信封，逐轮配置与工具正文保持原位。
#[test]
fn native_ignore_projects_api_before_sender_cutover() {
    let original = json!({
        "system": "调用方根指令",
        "messages": [
            {"role": "user", "content": "保留用户问题"},
            {"role": "system", "content": "调用方当轮指令",
             "output_config": {"effort": "high"}, "clear_at": "next_user_message"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_fixture"}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_fixture"}]}
        ],
        "tools": [{"name": "lookup", "input_schema": {"type": "object"}}]
    });
    let mut expected = original.clone();
    expected.as_object_mut().unwrap().remove("system");
    expected["messages"][1]["content"] = json!([]);
    for supports_native_ignore in [false, true] {
        let mut body = original.clone();
        let mut context = json!({"sessionId": "fixture"});
        assert!(
            !prepare_native_system_ignore(
                &mut body,
                &mut context,
                ClientType::API,
                supports_native_ignore,
            )
            .unwrap()
        );
        assert_eq!(body, expected);
        assert_eq!(context, json!({"sessionId": "fixture"}));
    }
}

/// V1 提醒只追加到首条合适用户消息。@return 原提示词、历史和控制段符合各自合同。
#[test]
fn native_user_reminder_projects_only_ordinary_messages() {
    let mut body = json!({
        "system":[{"type":"text","text":"指令一"},{"type":"text","text":"指令二"}],
        "messages":[
            {"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_fixture","content":"结果"}]},
            {"role":"system","content":[{"type":"text","text":"本轮控制"}],"clear_at":"next_user_message"},
            {"role":"user","content":"原问题"},
            {"role":"user","content":[{"type":"text","text":"后续原文"}]}
        ]
    });
    let original = body.clone();
    assert!(!prepare_native_system_reminder(&mut body, ClientType::API));
    assert!(body.get("system").is_none());
    assert_eq!(body["messages"][0], original["messages"][0]);
    assert_eq!(body["messages"][1], original["messages"][1]);
    assert_eq!(body["messages"][3], original["messages"][3]);
    assert_eq!(
        body["messages"][2]["content"],
        json!([
            {"type":"text","text":"原问题"},
            {"type":"text","text":"<system-reminder>\n指令一\n指令二\n</system-reminder>"}
        ])
    );
    let once = body.clone();
    assert!(!prepare_native_system_reminder(&mut body, ClientType::API));
    assert_eq!(body, once);

    for system in [json!(""), json!([])] {
        let mut empty = json!({"system":system,"messages":[{"role":"user","content":"原文"}]});
        let messages = empty["messages"].clone();
        assert!(!prepare_native_system_reminder(&mut empty, ClientType::API));
        assert!(empty.get("system").is_none());
        assert_eq!(empty["messages"], messages);
    }
    let mut cli = json!({
        "system":[{"type":"text","text":"x-anthropic-billing-header: 合成归因"}],
        "messages":[{"role":"user","content":"原文"}]
    });
    let native = cli.clone();
    assert!(!prepare_native_system_reminder(
        &mut cli,
        ClientType::ClaudeCode
    ));
    assert_eq!(cli, native);
}

/// 原系统断点成功迁移后保护该轮缓存布局。@return 原生及不支持系统断点的请求继续沿原入口。
#[test]
fn native_user_reminder_identifies_moved_system_cache() {
    let marker = json!({"type":"ephemeral","ttl":"1h"});
    let mut body = json!({
        "system":[{"type":"text","text":"原指令","cache_control":marker}],
        "messages":[
            {"role":"user","content":"原消息"},
            {"role":"assistant","content":"原回答"},
            {"role":"system","content":"本轮指令","clear_at":"next_user_message"},
            {"role":"user","content":"本轮用户消息"}
        ]
    });
    let mut ordinary = body.clone();
    ordinary["messages"].as_array_mut().unwrap().remove(2);
    let original = ordinary.clone();
    assert!(!prepare_native_system_reminder(
        &mut ordinary,
        ClientType::API
    ));
    assert_eq!(ordinary, original);
    assert!(prepare_native_system_reminder(&mut body, ClientType::API));
    assert!(body.get("system").is_none());
    assert_eq!(body["messages"][0]["content"][1]["cache_control"], marker);
    assert_eq!(
        body["messages"][0]["content"][1]["text"],
        "<system-reminder>\n原指令\n</system-reminder>"
    );
    assert!(!prepare_native_system_reminder(&mut body, ClientType::API));
}

/// 封禁状态未知时在本地返回503，原生准备与上游提交均在其后。
#[tokio::test]
async fn session_policy_block_query_failure_is_local_503() {
    let service = test_gateway_service().await;
    service.settings_store.database_pool().close().await;
    let response = service
        .handle_request(
            claude_code_messages_request("123e4567-e89b-12d3-a456-426614174802"),
            None,
        )
        .await;
    assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
}

#[tokio::test]
async fn fable_weekly_usage_limit_setting_reloads_and_rejects_dirty_stored_value() {
    let service = test_gateway_service().await;
    let mut settings = std::collections::HashMap::from([(
        "fable_weekly_usage_limit_percent".into(),
        "75".into(),
    )]);
    service
        .settings_store
        .upsert_many(&settings)
        .await
        .expect("写入 Fable 周用量上限");

    service
        .reload_fable_weekly_usage_limit_percent()
        .await
        .expect("热加载 Fable 周用量上限");
    assert_eq!(*service.fable_weekly_usage_limit_percent.read().await, 75);

    settings.insert("fable_weekly_usage_limit_percent".into(), "invalid".into());
    service
        .settings_store
        .upsert_many(&settings)
        .await
        .expect("写入非法 Fable 周用量上限");
    service
        .reload_fable_weekly_usage_limit_percent()
        .await
        .expect("非法存量值应回退默认配置");

    assert_eq!(
        *service.fable_weekly_usage_limit_percent.read().await,
        default_fable_weekly_usage_limit_percent()
    );
}

#[test]
fn passive_usage_extracts_common_and_fable_windows() {
    let mut headers = reqwest::header::HeaderMap::new();
    let five_hour_reset = (Utc::now() + chrono::Duration::hours(5)).timestamp();
    let seven_day_reset = (Utc::now() + chrono::Duration::days(7)).timestamp_millis();
    headers.insert(
        "anthropic-ratelimit-unified-5h-utilization",
        reqwest::header::HeaderValue::from_static("0.25"),
    );
    headers.insert(
        "anthropic-ratelimit-unified-5h-reset",
        reqwest::header::HeaderValue::from_str(&five_hour_reset.to_string()).unwrap(),
    );
    headers.insert(
        "anthropic-ratelimit-unified-7d-utilization",
        reqwest::header::HeaderValue::from_static("0.60"),
    );
    headers.insert(
        "anthropic-ratelimit-unified-7d-reset",
        reqwest::header::HeaderValue::from_str(&seven_day_reset.to_string()).unwrap(),
    );
    headers.insert(
        "anthropic-ratelimit-unified-7d_oi-utilization",
        reqwest::header::HeaderValue::from_static("0.87"),
    );
    headers.insert(
        "anthropic-ratelimit-unified-7d_oi-reset",
        reqwest::header::HeaderValue::from_str(&seven_day_reset.to_string()).unwrap(),
    );

    let usage = extract_passive_usage(&headers).expect("完整窗口应被解析");

    assert_eq!(usage["five_hour"]["utilization"], json!(25.0));
    assert_eq!(usage["seven_day"]["utilization"], json!(60.0));
    assert_eq!(usage["seven_day_fable"]["utilization"], json!(87.0));
}

#[test]
fn passive_usage_ignores_incomplete_or_invalid_windows() {
    let mut headers = reqwest::header::HeaderMap::new();
    let expired_reset = (Utc::now() - chrono::Duration::minutes(1)).timestamp();
    let too_far_reset = (Utc::now() + chrono::Duration::days(9)).timestamp();
    headers.insert(
        "anthropic-ratelimit-unified-5h-utilization",
        reqwest::header::HeaderValue::from_static("NaN"),
    );
    headers.insert(
        "anthropic-ratelimit-unified-5h-reset",
        reqwest::header::HeaderValue::from_str(&expired_reset.to_string()).unwrap(),
    );
    headers.insert(
        "anthropic-ratelimit-unified-7d-utilization",
        reqwest::header::HeaderValue::from_static("0.50"),
    );
    headers.insert(
        "anthropic-ratelimit-unified-7d-reset",
        reqwest::header::HeaderValue::from_str(&too_far_reset.to_string()).unwrap(),
    );
    headers.insert(
        "anthropic-ratelimit-unified-7d_oi-utilization",
        reqwest::header::HeaderValue::from_static("-0.1"),
    );

    assert!(extract_passive_usage(&headers).is_none());

    let future_5h_reset = (Utc::now() + chrono::Duration::hours(1)).timestamp();
    headers.insert(
        "anthropic-ratelimit-unified-5h-reset",
        HeaderValue::from_str(&future_5h_reset.to_string()).unwrap(),
    );
    headers.insert(
        "anthropic-ratelimit-unified-5h-utilization",
        HeaderValue::from_static("1e308"),
    );
    assert!(extract_passive_usage(&headers).is_none());
}

#[test]
fn rejected_passive_usage_windows_respect_explicit_window_status() {
    let mut headers = reqwest::header::HeaderMap::new();
    for window in ["5h", "7d", "7d_oi"] {
        headers.insert(
            format!("anthropic-ratelimit-unified-{}-utilization", window)
                .parse::<reqwest::header::HeaderName>()
                .unwrap(),
            reqwest::header::HeaderValue::from_static("1.0"),
        );
    }
    headers.insert(
        "anthropic-ratelimit-unified-5h-status",
        reqwest::header::HeaderValue::from_static("rejected"),
    );
    headers.insert(
        "anthropic-ratelimit-unified-7d-status",
        reqwest::header::HeaderValue::from_static("allowed"),
    );
    headers.insert(
        "anthropic-ratelimit-unified-7d_oi-status",
        reqwest::header::HeaderValue::from_static("allowed"),
    );

    assert_eq!(
        extract_rejected_passive_usage_windows(&headers),
        vec!["five_hour".to_string()]
    );
}

#[test]
fn rejected_passive_usage_windows_support_numeric_surpassed_threshold() {
    let mut headers = reqwest::header::HeaderMap::new();
    headers.insert(
        "anthropic-ratelimit-unified-7d_oi-surpassed-threshold",
        reqwest::header::HeaderValue::from_static("1.0"),
    );

    assert_eq!(
        extract_rejected_passive_usage_windows(&headers),
        vec!["seven_day_fable".to_string()]
    );
}

#[test]
fn rejected_passive_usage_windows_keep_weekly_warning_available() {
    let mut headers = reqwest::header::HeaderMap::new();
    for (name, value) in [
        ("anthropic-ratelimit-unified-5h-status", "rejected"),
        ("anthropic-ratelimit-unified-7d-status", "allowed_warning"),
        ("anthropic-ratelimit-unified-7d-surpassed-threshold", "0.75"),
        ("anthropic-ratelimit-unified-7d-utilization", "0.78"),
    ] {
        headers.insert(name, reqwest::header::HeaderValue::from_static(value));
    }
    assert_eq!(
        extract_rejected_passive_usage_windows(&headers),
        vec!["five_hour".to_string()]
    );
}

#[test]
fn request_slot_units_counts_haiku_messages_as_half_slot() {
    assert_eq!(
        request_slot_units(
            "/v1/messages",
            &json!({ "model": "claude-haiku-4-5-20251001" })
        ),
        HAIKU_REQUEST_SLOT_UNITS
    );
    assert_eq!(
        request_slot_units(
            "/v1/messages",
            &json!({ "model": "CLAUDE-HAIKU-4-5-20251001" })
        ),
        HAIKU_REQUEST_SLOT_UNITS
    );
    assert_eq!(
        request_slot_units("/v1/messages", &json!({ "model": "claude-opus-4-8" })),
        DEFAULT_REQUEST_SLOT_UNITS
    );
    assert_eq!(
        request_slot_units(
            "/v1/messages/count_tokens",
            &json!({ "model": "claude-haiku-4-5-20251001" })
        ),
        DEFAULT_REQUEST_SLOT_UNITS
    );
}

#[tokio::test]
async fn business_forwarding_preserves_actual_http1_casing_and_telemetry_default() {
    for (path, version, request_class) in [
        (COUNT_TOKENS_PATH, "2.1.280", "main"),
        ("/api/frame/contract/latest", "2.1.280", "main"),
        ("/v1/mcp/synthetic", "2.1.280", "main"),
        ("/api/event_logging/v2/batch", "2.1.280", "main"),
        ("/api/eval/synthetic", "2.1.280", "main"),
        (COUNT_TOKENS_PATH, "2.1.293", "subagent"),
    ] {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        // 依赖初始化先收口，网络接收的10秒预算只覆盖本次转发。
        let service = test_gateway_service_with_urls(base, String::new()).await;
        let received = tokio::spawn(async move {
            timeout(Duration::from_secs(10), async move {
                let (mut socket, _) = listener.accept().await.unwrap();
                let mut raw = Vec::new();
                loop {
                    let mut buf = [0; 4096];
                    let count = socket.read(&mut buf).await.unwrap();
                    assert!(count > 0);
                    raw.extend_from_slice(&buf[..count]);
                    assert!(raw.len() < 64 * 1024);
                    if let Some(end) = raw.windows(4).position(|chunk| chunk == b"\r\n\r\n") {
                        let head = String::from_utf8_lossy(&raw[..end]);
                        let length = head
                            .lines()
                            .filter_map(|line| line.split_once(':'))
                            .find(|(name, _)| name.eq_ignore_ascii_case("content-length"))
                            .map(|(_, value)| value.trim().parse::<usize>().unwrap())
                            .unwrap_or(0);
                        if raw.len() >= end + 4 + length {
                            break;
                        }
                    }
                }
                socket
                    .write_all(
                        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}",
                    )
                    .await
                    .unwrap();
                String::from_utf8(raw).unwrap()
            })
            .await
            .expect("业务请求原始字节接收超时")
        });
        let account = account_for_request_profile(
            &test_account(),
            Some(profile_for_key(version).unwrap()),
        );
        let mut incoming = HashMap::from([
            (
                "User-Agent".into(),
                format!("claude-cli/{version} (external, cli)"),
            ),
            ("x-claude-code-request-class".into(), request_class.into()),
            ("x-frame-session-id".into(), "synthetic-frame".into()),
            ("x-mcp-client-session-id".into(), "synthetic-mcp".into()),
        ]);
        let agent_context = [
            ("x-claude-code-agent-id", "synthetic-child"),
            ("x-claude-code-parent-agent-id", "synthetic-parent"),
            ("x-claude-code-agent-type", "Explore"),
            (
                "x-claude-code-prompt-id",
                "11111111-1111-4111-8111-111111111111",
            ),
        ];
        if request_class == "subagent" {
            incoming.extend(
                agent_context
                    .iter()
                    .map(|(name, value)| (name.to_ascii_uppercase(), value.to_string())),
            );
        }
        let headers = service.rewriter.rewrite_headers(
            &incoming,
            path,
            &account,
            ClientType::ClaudeCode,
            "claude-sonnet-4-5",
            &json!({}),
        );
        let response = if path == COUNT_TOKENS_PATH {
            service
                .forward_count_tokens_request(
                    &headers,
                    b"{}",
                    &RequestBodyEncoding::default(),
                    &account,
                    TlsProfileId::default(),
                )
                .await
                .unwrap()
        } else {
            service
                .forward_request(
                    "POST",
                    path,
                    "",
                    &headers,
                    b"{}",
                    &RequestBodyEncoding::default(),
                    &account,
                    TlsProfileId::default(),
                    &AccountSelectionContext::disabled(),
                    None,
                )
                .await
                .unwrap()
        };
        assert_eq!(
            body::to_bytes(response.into_body(), 1024).await.unwrap(),
            "{}"
        );
        let raw = received.await.unwrap();
        if path.starts_with("/api/event_logging/") || path.starts_with("/api/eval/") {
            assert!(raw.contains("\r\nuser-agent: "), "{path}");
            assert!(!raw.contains("\r\nUser-Agent: "), "{path}");
        } else {
            assert!(raw.contains("\r\nUser-Agent: "), "{path}");
            assert!(raw.contains("\r\nContent-Length: 2\r\n"), "{path}");
        }
        match path {
            "/api/frame/contract/latest" => {
                assert!(raw.contains("\r\nX-Frame-Session-Id: synthetic-frame\r\n"))
            }
            "/v1/mcp/synthetic" => {
                assert!(raw.contains("\r\nUser-Agent: claude-code/2.1.280 (cli)\r\n"));
                assert!(raw.contains("\r\nX-Mcp-Client-Session-Id: synthetic-mcp\r\n"));
                assert!(!raw.contains("anthropic-beta:"));
            }
            _ => {}
        }
        for (name, value) in agent_context {
            let marker = format!("\r\n{name}:");
            if path == "/v1/messages" && request_class == "subagent" {
                assert!(raw.contains(&format!("{marker} {value}\r\n")), "{name}");
                assert_eq!(raw.to_ascii_lowercase().matches(&marker).count(), 1);
            } else {
                assert!(
                    !raw.to_ascii_lowercase().contains(&marker),
                    "{path}: {name}"
                );
            }
        }
    }
}

#[tokio::test]
async fn count_tokens_selects_actual_tls_by_effective_profile() {
    let proxy = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let proxy_url = format!("http://{}", proxy.local_addr().unwrap());
    let capture = tokio::spawn(async move {
        let mut records = Vec::new();
        for _ in 0..6 {
            let (mut stream, _) = proxy.accept().await.unwrap();
            let mut connect = Vec::new();
            while !connect.ends_with(b"\r\n\r\n") {
                assert!(connect.len() < 8192);
                let mut byte = [0];
                stream.read_exact(&mut byte).await.unwrap();
                connect.extend_from_slice(&byte);
            }
            assert!(connect.starts_with(b"CONNECT api.anthropic.com:443 "));
            stream
                .write_all(b"HTTP/1.1 200 Connection established\r\n\r\n")
                .await
                .unwrap();
            let mut header = [0; 5];
            stream.read_exact(&mut header).await.unwrap();
            let size = usize::from(u16::from_be_bytes([header[3], header[4]]));
            assert!(size <= 16384);
            let mut wire = header.to_vec();
            wire.resize(5 + size, 0);
            stream.read_exact(&mut wire[5..]).await.unwrap();
            records.push(wire);
        }
        records
    });
    let (service, store) = test_gateway_service_with_cache_store_and_urls(
        Arc::new(MemoryStore::new()),
        "https://api.anthropic.com".into(),
        String::new(),
    )
    .await;
    let service = Arc::new(service);
    let mut account = create_setup_gateway_account(
        &service,
        "tls-profiles@example.invalid",
        "synthetic-tls",
        50,
    )
    .await;
    account.proxy_url = proxy_url;
    let synthetic_default = Box::leak(Box::new(ClaudeCodeProfile {
        tls_profile: Some(TlsProfileId::TestReordered),
        ..*profile_for_key("2.1.280").unwrap()
    }));
    for (mode, account_version, ua_version) in [
        (
            ClaudeCodeProfileSelectionMode::ClientVersion,
            "2.1.293",
            "2.1.280",
        ),
        (
            ClaudeCodeProfileSelectionMode::ClientVersion,
            "2.1.280",
            "2.1.293",
        ),
        (
            ClaudeCodeProfileSelectionMode::Account,
            "2.1.280",
            "2.1.293",
        ),
        (
            ClaudeCodeProfileSelectionMode::Account,
            "2.1.293",
            "2.1.280",
        ),
    ] {
        account = account_for_request_profile(
            &account,
            Some(profile_for_key(account_version).unwrap()),
        );
        service.account_svc.update_account(&account).await.unwrap();
        // 普通账号配置保存刻意不写 canonical_env，测试沿现有版本更新专用入口。
        store
            .update_all_canonical_env_identity(
                &profile_for_key(account_version).unwrap().identity,
            )
            .await
            .unwrap();
        assert_eq!(
            service
                .account_svc
                .get_account(account.id)
                .await
                .unwrap()
                .canonical_env["version"],
            account_version
        );
        service.access_profile_config.write().await.selection =
            ClaudeCodeProfileSelectionConfig {
                mode,
                default_profile: synthetic_default,
            };
        for path in [COUNT_TOKENS_PATH] {
            let payload = if path == COUNT_TOKENS_PATH {
                json!({"model":"claude-sonnet-5-5","messages":[{"role":"user","content":"synthetic"}]})
            } else {
                profile_messages_payload_for(ua_version)
            };
            let request =
                profile_request(path, Some(&format!("claude-cli/{ua_version}")), payload);
            let response = if path == COUNT_TOKENS_PATH {
                service.handle_count_tokens_request(request, None).await
            } else {
                service.handle_request(request, None).await
            };
            assert_eq!(response.status(), StatusCode::BAD_GATEWAY);
        }
    }
    for path in [COUNT_TOKENS_PATH] {
        service.access_profile_config.write().await.selection =
            ClaudeCodeProfileSelectionConfig {
                mode: ClaudeCodeProfileSelectionMode::ClientVersion,
                default_profile: synthetic_default,
            };
        let payload = if path == COUNT_TOKENS_PATH {
            json!({"model":"claude-sonnet-5-5","messages":[{"role":"user","content":"synthetic"}]})
        } else {
            profile_messages_payload_for("2.1.280")
        };
        let (observed, observed_wait) = tokio::sync::oneshot::channel();
        let (resume, resume_wait) = tokio::sync::oneshot::channel();
        let bytes = Bytes::from(serde_json::to_vec(&payload).unwrap());
        let delayed = Body::from_stream(futures_util::stream::once(async move {
            observed.send(()).unwrap();
            resume_wait.await.unwrap();
            Ok::<_, std::io::Error>(bytes)
        }));
        let request =
            profile_request(path, Some("claude-cli/2.1.280"), payload.clone()).map(|_| delayed);
        let running = service.clone();
        let pending = tokio::spawn(async move {
            if path == COUNT_TOKENS_PATH {
                running.handle_count_tokens_request(request, None).await
            } else {
                running.handle_request(request, None).await
            }
        });
        timeout(Duration::from_secs(5), observed_wait)
            .await
            .unwrap()
            .unwrap();
        // 请求已通过准入并开始读体，之后配置变化不得改变本次 TLS。
        service.access_profile_config.write().await.selection =
            ClaudeCodeProfileSelectionConfig::default();
        resume.send(()).unwrap();
        assert_eq!(pending.await.unwrap().status(), StatusCode::BAD_GATEWAY);
        let next = profile_request(path, Some("claude-cli/2.1.280"), payload);
        let response = if path == COUNT_TOKENS_PATH {
            service.handle_count_tokens_request(next, None).await
        } else {
            service.handle_request(next, None).await
        };
        assert_eq!(response.status(), StatusCode::BAD_GATEWAY);
    }
    let records = timeout(Duration::from_secs(10), capture)
        .await
        .unwrap()
        .unwrap();
    let parsed: Vec<_> = records
        .iter()
        .map(|wire| parse_test_clienthello(wire))
        .collect();
    for (index, value) in parsed.iter().enumerate() {
        let native = matches!(index, 1 | 3 | 5);
        assert_eq!(
            value["cipher_suites"][0],
            if native { 4865 } else { 4866 },
            "request {index}"
        );
        assert_eq!(
            value["ja3"]["md5"] == "1523504b38f0fae0d881d4b6554aac1b",
            native
        );
    }
}

#[test]
fn native_backend_preserves_account_feature_authorization_without_rewriting() {
    let mut account = test_account();
    account.allow_fast_mode = false;
    let body =
        json!({"model":"claude-sonnet-4-6","messages":[{"role":"user","content":"synthetic"}]});
    assert!(validate_native_account_features(&account, &[], &body).is_ok());
    let mut fast = body.clone();
    fast["speed"] = json!("fast");
    assert!(validate_native_account_features(&account, &[], &fast).is_err());
    let betas = vec![(
        "Anthropic-Beta".into(),
        "oauth-2025-04-20,context-1m-2025-08-07".into(),
    )];
    assert!(validate_native_account_features(&account, &betas, &body).is_ok());
    let mut body_1m = body.clone();
    body_1m["model"] = json!("claude-sonnet-4-6[1m]");
    body_1m["betas"] = json!(["context-1m-2025-08-07"]);
    assert!(validate_native_account_features(&account, &[], &body_1m).is_ok());
    assert!(validate_native_account_features(&account, &betas, &fast).is_err());
    account.allow_fast_mode = true;
    assert!(validate_native_account_features(&account, &betas, &fast).is_ok());
    assert_eq!(fast["speed"], "fast");
    assert_eq!(betas[0].1, "oauth-2025-04-20,context-1m-2025-08-07");
}


/// 通过 V1 的公开消息入口核对三种 1M 申请和上游错误。
/// @return 每次申请到达测试发送器，模型回复或原错误可回到客户端。
#[tokio::test]
#[ignore = "由 tests/native_signature_fixture.py 提供回环发送器"]
async fn native_v1_requested_1m_roundtrip() {
    let (service, _) = test_gateway_service_with_scheduling(
        Arc::new(MemoryStore::new()),
        "https://api.anthropic.com".into(),
        "http://127.0.0.1:1".into(),
        true,
    )
    .await;
    let account = create_gateway_account(&service, "v1-1m@example.invalid", 3, 0).await;
    let beta = "context-1m-2025-08-07";
    for models in ["", "custom"] {
        sqlx::query("UPDATE accounts SET allow_1m_models=$1, auto_telemetry=1 WHERE id=$2")
            .bind(models)
            .bind(account.id)
            .execute(&service.settings_store.database_pool())
            .await
            .unwrap();
        for (model, body_beta, header_beta, content) in [
            ("claude-sonnet-4-6", false, true, "普通请求"),
            ("claude-sonnet-4-6", true, false, "普通请求"),
            ("claude-sonnet-4-6[1m]", false, false, "普通请求"),
            ("claude-sonnet-4-6[1m]", false, true, "ordinary-400"),
        ] {
            let mut body = json!({"model":model, "max_tokens":16, "stream":false,
                "messages":[{"role":"user","content":content}]});
            if body_beta {
                body["betas"] = json!([beta]);
            }
            let mut request = profile_request(
                "/v1/messages",
                Some("claude-cli/2.1.293 (external, cli)"),
                body,
            );
            if header_beta {
                request
                    .headers_mut()
                    .append("anthropic-beta", beta.parse().unwrap());
            }
            let response = service.handle_request(request, None).await;
            let status = response.status();
            let bytes = body::to_bytes(response.into_body(), 16384).await.unwrap();
            let result: Value = serde_json::from_slice(&bytes).unwrap();
            if content == "ordinary-400" {
                assert_eq!(status, StatusCode::BAD_REQUEST, "{result}");
                assert_eq!(result["error"]["message"], "max_tokens invalid");
            } else {
                assert_eq!(status, StatusCode::OK, "{result}");
                assert_eq!(result["id"], "msg_fixture");
                assert_eq!(result["model"], model);
            }
        }
    }
}

/// 真实网关经回环sender完成首次400修复、续轮预处理和错误隔离，诊断记录实际发送次数。
/// @return 无；多发、换号、错误缓存或重试归属异常时失败。
#[tokio::test]
#[ignore = "由 tests/native_signature_fixture.py 提供隔离进程及回环sender"]
async fn native_signature_repair_gateway_roundtrip() {
    assert_eq!(std::env::var("FLOWER_SIGNATURE_FIXTURE").unwrap(), "1");
    let (service, store) = test_gateway_service_with_scheduling(
        Arc::new(MemoryStore::new()),
        "https://api.anthropic.com".into(),
        "http://127.0.0.1:1".into(),
        true,
    )
    .await;
    let mut account =
        create_gateway_account(&service, "native-repair@example.invalid", 3, 0).await;
    account.request_backend = "native293".into();
    store.update(&account).await.unwrap();
    let client = reqwest::Client::builder().no_proxy().build().unwrap();
    let observations = format!("{}/observations", std::env::var("V3_RUNTIME_URL").unwrap());
    let snapshot = || async {
        client
            .get(&observations)
            .send()
            .await
            .unwrap()
            .json::<Vec<Value>>()
            .await
            .unwrap()
    };
    let session = Uuid::new_v4().to_string();
    let original = json!({"model":"claude-opus-5-5","max_tokens":128,"stream":false,"thinking":{"type":"adaptive"},
        "metadata":{"user_id":json!({"session_id":session}).to_string()},
        "messages":[{"role":"user","content":"合成问题"},{"role":"assistant","content":[{"type":"thinking","thinking":"保留合成思考文本","signature":"synthetic-invalid"},{"type":"text","text":"合成回答"}]},{"role":"user","content":"继续"}]});
    for (version, initial_attempts) in [("2.1.280", 2), ("2.1.293", 1)] {
        let make = |body: &Value| {
            Request::builder()
                .method("POST")
                .uri("/v1/messages")
                .header(
                    "user-agent",
                    format!("claude-cli/{version} (external, cli)"),
                )
                .header("content-type", "application/json")
                .body(Body::from(body.to_string()))
                .unwrap()
        };
        let mut switched_model = original.clone();
        switched_model["model"] = json!("claude-sonnet-4-6");
        for (mut body, expected, attempts) in [
            (original.clone(), 200, initial_attempts),
            (switched_model, 200, 1),
        ] {
            body["messages"]
                .as_array_mut()
                .unwrap()
                .push(json!({"role":"user","content":"新增普通轮次"}));
            let before = snapshot().await.len();
            let response = service.handle_request(make(&body), None).await;
            assert_eq!(response.status(), expected);
            let id = response.headers()["x-cc2api-request-id"]
                .to_str()
                .unwrap()
                .to_string();
            body::to_bytes(response.into_body(), 1024 * 1024)
                .await
                .unwrap();
            let sent = snapshot().await;
            assert_eq!(sent.len() - before, attempts);
            assert!(
                sent[before..]
                    .iter()
                    .all(|request| request["account_id"] == account.id
                        && request["version"] == "2.1.293")
            );
            assert!(
                sent.last().unwrap()["body"]["messages"]
                    .to_string()
                    .contains("保留合成思考文本")
            );
            assert!(
                !sent.last().unwrap()["body"]["messages"]
                    .to_string()
                    .contains("synthetic-invalid")
            );
            let diagnostics = service.diagnostics_store().unwrap();
            diagnostics.flush().await.unwrap();
            let detail = diagnostics.detail(&id).await.unwrap();
            assert_eq!(detail.request.attempt_count as usize, attempts);
            if attempts == 2 {
                assert_eq!(detail.attempts[0].status_code, Some(400));
                assert_eq!(
                    detail.attempts[1].retry_reason.as_deref(),
                    Some("signature_repair")
                );
                assert_ne!(detail.attempts[0].attempt_id, detail.attempts[1].attempt_id);
            }
        }
        let rejected_session = Uuid::new_v4().to_string();
        for (label, expected, attempts) in [
            ("ordinary-400", 400, 1),
            ("always-signature", 400, 2),
            ("always-signature", 400, 2),
            ("transport-failure", 502, 1),
            ("rate-limit", 429, 1),
        ] {
            let mut body = original.clone();
            body["metadata"]["user_id"] =
                json!(json!({"session_id":rejected_session}).to_string());
            body["messages"][0]["content"] = json!(label);
            let before = snapshot().await.len();
            let response = service.handle_request(make(&body), None).await;
            assert_eq!(response.status(), expected, "{label}");
            body::to_bytes(response.into_body(), 1024 * 1024)
                .await
                .unwrap();
            assert_eq!(snapshot().await.len() - before, attempts, "{label}");
        }
    }
    let mut other_account =
        create_gateway_account(&service, "native-repair-other@example.invalid", 3, 0).await;
    other_account.request_backend = "native293".into();
    store.update(&other_account).await.unwrap();
    let mut without_session = original.clone();
    without_session.as_object_mut().unwrap().remove("metadata");
    let mut different_session = original.clone();
    different_session["metadata"]["user_id"] =
        json!(json!({"session_id":Uuid::new_v4().to_string()}).to_string());
    for (candidate, header_session, attempts) in [
        (original.clone(), None, 1),
        (without_session.clone(), Some(session.as_str()), 1),
        (different_session, None, 2),
        (without_session.clone(), None, 2),
        (without_session, None, 2),
    ] {
        let before = snapshot().await.len();
        let bytes = serde_json::to_vec(&candidate).unwrap();
        let mut headers = vec![(
            "user-agent".into(),
            "claude-cli/2.1.293 (external, cli)".into(),
        )];
        if let Some(session) = header_session {
            headers.push(("x-claude-code-session-id".into(), session.into()));
        }
        let response = service
            .forward_native_messages(
                &other_account,
                &headers,
                &bytes,
                &candidate,
                ClientType::ClaudeCode,
                &session,
                &AccountSelectionContext::disabled(),
                None,
                false,
                MessageCacheControlRewrite::Off,
                &DisabledThinkingRewrite::off(),
                true,
                &mut false,
                None,
            )
            .await
            .unwrap();
        assert_eq!(response.status(), 200);
        body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        let sent = snapshot().await;
        assert_eq!(
            sent.len() - before,
            attempts,
            "同会话跨账号及头部复用；不同会话或缺少实际会话独立确认"
        );
        assert!(
            sent[before..]
                .iter()
                .all(|request| request["account_id"] == other_account.id)
        );
    }
    service
        .settings_store
        .upsert_many(&HashMap::from([(
            "v3_admission_wait_seconds".into(),
            "1".into(),
        )]))
        .await
        .unwrap();
    service
        .account_svc
        .scheduler()
        .unwrap()
        .reload(&service.settings_store)
        .await
        .unwrap();
    let body = json!({"model":"claude-opus-5-5","max_tokens":128,
        "metadata":{"user_id":json!({"session_id":Uuid::new_v4().to_string()}).to_string()},
        "messages":[{"role":"user","content":"budget-exhausted"},{"role":"assistant","content":[{"type":"thinking","thinking":"合成历史","signature":"synthetic-invalid"}]},{"role":"user","content":"继续"}]});
    let before = snapshot().await.len();
    let response = service
        .handle_request(
            Request::builder()
                .method("POST")
                .uri("/v1/messages")
                .header("user-agent", "claude-cli/2.1.293 (external, cli)")
                .body(Body::from(body.to_string()))
                .unwrap(),
            None,
        )
        .await;
    assert_eq!(response.status(), 400);
    body::to_bytes(response.into_body(), 1024 * 1024)
        .await
        .unwrap();
    assert_eq!(
        snapshot().await.len() - before,
        1,
        "原预算已耗尽时保持首次拒绝"
    );
    assert_native_oauth_recovery().await;
    assert_native_revoked_oauth().await;
}

/// 在相同入站形状和设置下核对 V1/V2 公共策略。@return 无；发生准备、提交或伪造批准时失败。
#[tokio::test]
#[ignore = "由 tests/native_signature_fixture.py 提供隔离进程和准备计数"]
async fn claude_kernels_share_preprocessing_before_admission() {
    let base = std::env::var("V3_RUNTIME_URL").unwrap();
    let (gateway, store) = test_gateway_service_with_scheduling(
        Arc::new(MemoryStore::new()),
        "https://api.anthropic.com".into(),
        "http://127.0.0.1:1".into(),
        true,
    ).await;
    let mut account = create_oauth_gateway_account(
        &gateway, "claude-helpers@example.invalid", "synthetic-helpers-oauth",
    ).await;
    account.proxy_url = "socks5://127.0.0.1:1".into();
    let api = ApiToken {
        id: 1, name: "合成调用方".into(), token: "synthetic-helpers-token".into(),
        allowed_accounts: account.id.to_string(), blocked_accounts: String::new(),
        status: ApiTokenStatus::Active, created_at: Utc::now(), updated_at: Utc::now(),
    };
    let client = reqwest::Client::builder().no_proxy().build().unwrap();
    let binding_url = format!("{base}/binding-reads");
    let observations_url = format!("{base}/observations");
    let binding_reads = || async {
        client.get(&binding_url).send().await.unwrap().json::<u64>().await.unwrap()
    };
    let observations = || async {
        client.get(&observations_url).send().await.unwrap().json::<Vec<Value>>().await.unwrap().len()
    };
    let before = binding_reads().await;
    let model_calls = observations().await;
    let send = |payload: Value, app: &'static str| {
        gateway.handle_request(
            Request::builder()
                .method("POST")
                .uri("/v1/messages")
                .header("user-agent", "claude-cli/2.1.293 (external, cli)")
                .header("x-app", app)
                .header("content-type", "application/json")
                .body(Body::from(payload.to_string())).unwrap(),
            Some(&api),
        )
    };
    *gateway.warmup_intercept_config.write().await = WarmupInterceptConfig {
        title_enabled: true,
        suggestion_enabled: true,
        away_summary_enabled: true,
        haiku_probe_enabled: true,
        auto_mode_classifier_stage1_mode: AutoModeClassifierMode::MockBlock,
        auto_mode_classifier_stage2_mode: AutoModeClassifierMode::Error,
        auto_mode_safeguard_mode: AutoModeSafeguardMode::Passthrough,
    };
    *gateway.assistant_prefill_intercept_config.write().await = AssistantPrefillInterceptConfig {
        enabled: true, models: vec!["claude-sonnet-5".to_owned()],
    };
    *gateway.cli_bg_status_classifier_config.write().await = CliBgStatusClassifierConfig {
        mode: CliBgStatusClassifierMode::Mock, models: vec!["claude-fable-5-1".to_owned()],
    };
    let haiku = json!({"model":"claude-haiku-4-5-20251001","max_tokens":1,"stream":false,
        "messages":[{"role":"user","content":"合成探针"}]});
    let title = json!({"model":"claude-haiku-4-5-20251001","max_tokens":64,
        "messages":[{"role":"user","content":"Please write a 5-10 word title for the following conversation: 合成主题"}]});
    let suggestion = json!({"model":"claude-sonnet-5","max_tokens":64,"messages":[
        {"role":"assistant","content":"合成回答"},
        {"role":"user","content":[{"type":"text","text":"[SUGGESTION MODE: Suggest what the user might naturally type next into Claude Code.]"}]}]});
    let away_summary = json!({"model":"claude-sonnet-5","max_tokens":64,
        "tools":[{"name":"Read","input_schema":{"type":"object"}}],
        "messages":[
            {"role":"assistant","content":"合成回答"},
            {"role":"user","content":[{"type":"text","text":super::AWAY_SUMMARY_PROMPT}]}]});
    let prefill = json!({"model":"claude-sonnet-5","max_tokens":32,
        "messages":[{"role":"user","content":"合成问题"},{"role":"assistant","content":"半句"}]});
    let stage1 = classifier_body(64, "合成工具判定");
    let stage2 = severity_classifier_body(4096, "合成工具判定");
    let background = cli_bg_status_classifier_body("working", "合成后台状态");
    let cases = [
        (&title, "cli", "text_title", 200, "mock", "/id", "msg_mock_warmup"),
        (&suggestion, "cli", "suggestion", 200, "mock", "/id", "msg_mock_suggestion"),
        (&away_summary, "cli", "away_summary", 200, "mock", "/id", "msg_mock_away_summary"),
        (&haiku, "cli", "haiku_probe", 200, "mock", "/id", "msg_mock_haiku_probe"),
        (&background, "cli-bg", "cli_bg_status", 200, "mock", "/id", "msg_mock_cli_bg_status_classifier"),
        (&prefill, "cli", "assistant_prefill", 400, "local_rejected", "/error/code", "assistant_prefill_intercepted"),
        (&stage1, "cli", "auto_mode_classifier_stage1", 200, "mock", "/content/0/text",
            "<block>yes</block><reason>blocked by local policy</reason>"),
        (&stage2, "cli", "auto_mode_classifier_stage2", 400, "local_rejected", "/error/code", "auto_mode_classifier_intercepted"),
    ];
    for backend in ["native293", super::TUI_V2] {
        account.request_backend = backend.into();
        store.update(&account).await.unwrap();
        for (payload, app, policy, status, outcome, pointer, expected) in cases {
            let response = send(payload.clone(), app).await;
            assert_eq!(response.status(), status, "{backend} {policy}");
            let id = response.headers()["x-cc2api-request-id"].to_str().unwrap().to_owned();
            let bytes = body::to_bytes(response.into_body(), 1024 * 1024).await.unwrap();
            let body: Value = serde_json::from_slice(&bytes).unwrap();
            assert_eq!(body.pointer(pointer).and_then(Value::as_str), Some(expected));
            let diagnostics = gateway.diagnostics_store().unwrap();
            diagnostics.flush().await.unwrap();
            let detail = diagnostics.detail(&id).await.unwrap();
            assert_eq!(detail.request.outcome, outcome);
            assert_eq!(detail.request.attempt_count, 0);
            assert!(detail.request.account_id.is_none());
            let decision = detail.request.context.unwrap().preprocessing.unwrap();
            assert_eq!(serde_json::to_value(decision).unwrap(),
                json!({"action":"local_policy","policy":policy}));
        }
        assert_eq!(binding_reads().await, before);
        assert_eq!(observations().await, model_calls);
    }

    {
        let mut config = gateway.warmup_intercept_config.write().await;
        config.haiku_probe_enabled = false;
        config.auto_mode_classifier_stage1_mode = AutoModeClassifierMode::Passthrough;
    }
    for (payload, policy) in [(haiku, "haiku_probe"), (stage1, "auto_mode_classifier_stage1")] {
        let response = send(payload, "cli").await;
        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
        let id = response.headers()["x-cc2api-request-id"].to_str().unwrap().to_owned();
        body::to_bytes(response.into_body(), 1024 * 1024).await.unwrap();
        let diagnostics = gateway.diagnostics_store().unwrap();
        diagnostics.flush().await.unwrap();
        let detail = diagnostics.detail(&id).await.unwrap();
        let decision = detail.request.context.unwrap().preprocessing.unwrap();
        assert_eq!(serde_json::to_value(decision).unwrap(),
            json!({"action":"passthrough","policy":policy}));
    }
    assert!(binding_reads().await > before);
    assert_eq!(observations().await, model_calls);
}

/// 验证 V1 工具历史经正常接口转发。@return 无；存量账本干扰或写入新账本时失败。
#[tokio::test]
#[ignore = "由 tests/native_signature_fixture.py 提供隔离进程及回环 sender"]
async fn native_v1_receipt_gateway_roundtrip() {
    use reqwest::Client;

    assert_eq!(std::env::var("FLOWER_SIGNATURE_FIXTURE").unwrap(), "1");
    let (service, store) = test_gateway_service_with_scheduling(
        Arc::new(MemoryStore::new()),
        "https://api.anthropic.com".into(),
        "http://127.0.0.1:1".into(),
        true,
    )
    .await;
    let mut account =
        create_gateway_account(&service, "native-receipt@example.invalid", 8, 0).await;
    account.request_backend = "native293".into();
    store.update(&account).await.unwrap();
    let receipts = service.account_svc.tui_database();
    let reconnects = service.tui_reconnects.clone();
    let cache_layout = *service.message_cache_control_rewrite.read().await;
    let cache_ttl = service.cache_control_ttls.read().await.main;
    let (router, token) = authenticated_gateway_router(Arc::new(service)).await;
    let client = Client::builder().no_proxy().build().unwrap();
    let observations = format!("{}/observations", std::env::var("V3_RUNTIME_URL").unwrap());
    let snapshot = || async {
        client
            .get(&observations)
            .send()
            .await
            .unwrap()
            .json::<Vec<Value>>()
            .await
            .unwrap()
    };
    let send = |payload: &Value, session: Option<&str>| {
        let mut request = Request::builder()
            .method("POST")
            .uri("/v1/messages")
            .header("x-api-key", &token.token)
            .header("user-agent", "claude-cli/2.1.293 (external, cli)")
            .header("content-type", "application/json");
        if let Some(session) = session {
            request = request.header("x-claude-code-session-id", session);
        }
        let request = request.body(Body::from(payload.to_string())).unwrap();
        router.clone().oneshot(request)
    };
    let receipt_count = || async {
        sqlx::query_scalar::<_, i64>(
            "SELECT COUNT(*) FROM tui_native_turns WHERE account_id=$1",
        )
        .bind(account.id)
        .fetch_one(&receipts)
        .await
        .unwrap()
    };

    let cases = [(true, false), (true, true), (false, false), (false, true)];
    for (explicit, interrupted) in cases {
        let session = Uuid::new_v4().to_string();
        let header_session = explicit.then_some(session.as_str());
        let mut payload = json!({"model":"claude-opus-5-5","max_tokens":128,"stream":false,
            "messages":[{"role":"user","content":"v1-receipt-fixture"}]});
        let before = receipt_count().await;
        let offered = send(&payload, header_session).await.unwrap();
        let status = offered.status();
        let bytes = body::to_bytes(offered.into_body(), 4096).await.unwrap();
        let answer = String::from_utf8_lossy(&bytes);
        assert_eq!(status, StatusCode::OK, "{answer}");
        assert_eq!(receipt_count().await, before);
        let offered: Value = serde_json::from_slice(&bytes).unwrap();
        let tool = &offered["content"][0];
        assert_eq!(tool["type"], "tool_use");
        let messages = payload["messages"].as_array_mut().unwrap();
        messages.push(json!({"role":"assistant","content":[tool]}));
        messages.push(json!({"role":"user","content":[
            {"type":"tool_result","tool_use_id":tool["id"],"content":"合成结果"}]}));

        // 同一正文可能仍命中切换前的 V2 响应缓存。
        let mut headers = axum::http::HeaderMap::new();
        headers.insert(
            "user-agent",
            "claude-cli/2.1.293 (external, cli)".parse().unwrap(),
        );
        let key = super::tui_reconnect::key(
            token.id,
            header_session,
            &payload,
            &headers,
            true,
            super::runtime_transport::TuiBodyPolicy::new(cache_layout, cache_ttl, false),
            "",
        )
        .unwrap();
        let _cached = match reconnects
            .reserve(key, account.id, "old-v2-binding")
            .unwrap()
        {
            super::Reservation::First(writer) => writer,
            super::Reservation::Existing(_) => panic!("测试应登记独立缓存"),
        };
        // 模拟升级前留下的已认领记录和终态摘要。
        let group = json!([tool["id"]]).to_string();
        let tools = if interrupted {
            format!("!{group}")
        } else {
            let marker = if explicit { 'E' } else { ':' };
            format!("#{:020}{marker}{:x}", u64::MAX, Sha256::digest(&group))
        };
        sqlx::query(
            "INSERT INTO tui_native_turns (id,account_id,principal_id,session_id,binding,version,tools)
                 VALUES ($1,$2,$3,$4,'old-binding','2.1.293',$5)",
        )
        .bind(Uuid::new_v4().to_string())
        .bind(account.id)
        .bind(token.id)
        .bind(&session)
        .bind(tools)
        .execute(&receipts)
        .await
        .unwrap();

        let first_index = snapshot().await.len();
        let first = send(&payload, header_session).await.unwrap();
        assert_eq!(first.status(), StatusCode::OK);
        if interrupted {
            // 下游在读取响应体之前断开。
            drop(first);
        } else {
            body::to_bytes(first.into_body(), 4096).await.unwrap();
        }

        let retry = send(&payload, header_session).await.unwrap();
        let status = retry.status();
        let bytes = body::to_bytes(retry.into_body(), 4096).await.unwrap();
        let answer = String::from_utf8_lossy(&bytes);
        assert_eq!(status, StatusCode::OK, "{answer}");
        let sent = snapshot().await;
        assert_eq!(sent.len() - first_index, 2);
        for request in &sent[first_index..] {
            assert_eq!(request["account_id"], account.id);
            assert_eq!(request["body"]["messages"], payload["messages"]);
        }
        assert_eq!(receipt_count().await, before + 1);
    }
}
