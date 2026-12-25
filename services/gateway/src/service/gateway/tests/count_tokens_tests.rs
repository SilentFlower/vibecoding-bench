//! Anthropic 与 AGY count_tokens 估算与转发单元测试。

use super::*;

/// 默认禁用工具在生成入口和 count_tokens 上游正文中都被移除，点名禁用工具本地 400，清空设置后原样转发。
/// @return 无；上游正文仍含禁用工具、误删其它工具或拒绝未发生时测试失败。
#[tokio::test]
async fn blocked_client_tools_are_removed_before_forwarding() {
    let (upstream, state, server) = spawn_auth_mock_server().await;
    let service =
        test_gateway_service_with_urls(upstream.clone(), format!("{upstream}/oauth/token"))
            .await;
    create_setup_gateway_account(&service, "tools@example.invalid", "setup-tools", 1).await;
    let tools = json!([
        {"name":"Read","input_schema":{"type":"object"}},
        {"name":"Artifact","input_schema":{"type":"object"}},
        {"name":"ArtifactComments","input_schema":{"type":"object"}},
        {"name":"ArtifactData","input_schema":{"type":"object"}},
        {"name":"ArtifactCheck","input_schema":{"type":"object"}},
        {"name":"DesignSync","input_schema":{"type":"object"}},
        {"name":"mcp__fixture__Artifact","input_schema":{"type":"object"}}
    ]);
    let request = |path: &str, extra: Value| {
        let mut body = json!({"model":"claude-opus-4-8","max_tokens":16,"stream":false,
            "messages":[{"role":"user","content":"hi"}],"tools":tools});
        body.as_object_mut()
            .unwrap()
            .extend(extra.as_object().unwrap().clone());
        Request::builder()
            .method("POST")
            .uri(path)
            .header("content-type", "application/json")
            .header("user-agent", "AI-Hub-Monitor/1.0")
            .body(Body::from(serde_json::to_vec(&body).unwrap()))
            .unwrap()
    };
    let sent_tools = |wire: &Bytes| -> Vec<String> {
        let body: Value = serde_json::from_slice(wire).unwrap();
        body["tools"]
            .as_array()
            .unwrap()
            .iter()
            .map(|tool| tool["name"].as_str().unwrap().to_owned())
            .collect()
    };
    let kept = vec!["Read".to_owned(), "mcp__fixture__Artifact".to_owned()];
    // 生成入口：各内核共用重新序列化的正文；未命中时保留原字节。
    let raw = Bytes::from(
        serde_json::to_vec(&json!({"model":"claude-opus-4-8","tools":tools})).unwrap(),
    );
    let mut parsed: Value = serde_json::from_slice(&raw).unwrap();
    let Ok(Ok(filtered)) = service
        .filter_messages_ingress(&mut parsed, raw.clone())
        .await
    else {
        panic!("默认设置应过滤禁用工具");
    };
    assert_eq!(sent_tools(&filtered), kept);
    assert_eq!(serde_json::from_slice::<Value>(&filtered).unwrap(), parsed);
    let clean =
        Bytes::from_static(br#"{"model":"claude-opus-4-8", "tools":[{"name":"Read"}]}"#);
    let mut parsed: Value = serde_json::from_slice(&clean).unwrap();
    let Ok(Ok(unchanged)) = service
        .filter_messages_ingress(&mut parsed, clean.clone())
        .await
    else {
        panic!("没有禁用工具时不应拒绝");
    };
    assert_eq!(unchanged.as_ptr(), clean.as_ptr());
    let response = service
        .handle_count_tokens_request(request(COUNT_TOKENS_PATH, json!({})), None)
        .await;
    assert_eq!(response.status(), StatusCode::OK);
    {
        let requests = state.requests.lock().await;
        assert_eq!(requests.len(), 1);
        assert_eq!(sent_tools(&requests[0].1), kept);
    }
    // 点名禁用工具无法按管理员设置执行，本地拒绝且不发往上游。
    let forced = json!({"tool_choice":{"type":"tool","name":"Artifact"}});
    for path in ["/v1/messages", COUNT_TOKENS_PATH] {
        let response = if path == COUNT_TOKENS_PATH {
            service
                .handle_count_tokens_request(request(path, forced.clone()), None)
                .await
        } else {
            service
                .handle_request(request(path, forced.clone()), None)
                .await
        };
        assert_eq!(response.status(), StatusCode::BAD_REQUEST, "{path}");
        let bytes = body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        let error: Value = serde_json::from_slice(&bytes).unwrap();
        assert!(error.to_string().contains("Artifact"), "{path}");
    }
    assert_eq!(state.requests.lock().await.len(), 1);
    // 清空设置即关闭过滤，后续请求按客户端原样转发。
    service
        .settings_store
        .upsert_many(&HashMap::from([(
            BLOCKED_CLIENT_TOOLS_KEY.into(),
            String::new(),
        )]))
        .await
        .unwrap();
    service.reload_blocked_client_tools().await.unwrap();
    let response = service
        .handle_count_tokens_request(request(COUNT_TOKENS_PATH, json!({})), None)
        .await;
    assert_eq!(response.status(), StatusCode::OK);
    let (_, wire) = state.requests.lock().await.last().unwrap().clone();
    assert_eq!(sent_tools(&wire).len(), 7);
    server.abort();
}

/// 解析设置与过滤函数只按完整工具名精确匹配。
/// @return 无；误删、漏删或 tool_choice 判定错误时测试失败。
#[test]
fn blocked_client_tool_names_match_exactly() {
    assert_eq!(
        parse_client_tool_names(" Artifact ,\nDesignSync,,Artifact\n"),
        vec!["Artifact".to_owned(), "DesignSync".to_owned()]
    );
    let blocked = parse_client_tool_names(DEFAULT_BLOCKED_CLIENT_TOOLS);
    let mut body = json!({"tools":[
        {"name":"Artifact","cache_control":{"type":"ephemeral","ttl":"5m"}},
        {"name":"artifact"},
        {"type":"web_search_20250305","name":"web_search"},
        {"name":"DesignSync","cache_control":{"type":"ephemeral","ttl":"1h"}}
    ]});
    assert_eq!(remove_blocked_client_tools(&mut body, &blocked), Ok(true));
    assert_eq!(
        body["tools"],
        json!([{"name":"artifact"},{"type":"web_search_20250305","name":"web_search",
            "cache_control":{"type":"ephemeral","ttl":"1h"}}])
    );
    assert_eq!(remove_blocked_client_tools(&mut body, &blocked), Ok(false));
    let mut marked = json!({"tools":[
        {"name":"Read","cache_control":{"type":"ephemeral","ttl":"5m"}},
        {"name":"Artifact","cache_control":{"type":"ephemeral","ttl":"1h"}}
    ]});
    assert_eq!(remove_blocked_client_tools(&mut marked, &blocked), Ok(true));
    assert_eq!(marked["tools"][0]["cache_control"]["ttl"], "5m");
    let mut forced =
        json!({"tools":[{"name":"Read"}],"tool_choice":{"type":"tool","name":"DesignSync"}});
    assert_eq!(
        remove_blocked_client_tools(&mut forced, &blocked),
        Err("工具 DesignSync 已被管理员禁用".into())
    );
    let mut auto = json!({"tool_choice":{"type":"auto"}});
    assert_eq!(remove_blocked_client_tools(&mut auto, &blocked), Ok(false));
    auto["tools"] = json!([{"name":"Artifact"}]);
    assert_eq!(remove_blocked_client_tools(&mut auto, &blocked), Ok(true));
    assert_eq!(auto, json!({"tools":[]}));
    let mut any = json!({"tools":[{"name":"Artifact"}],"tool_choice":{"type":"any"}});
    assert_eq!(
        remove_blocked_client_tools(&mut any, &blocked),
        Err("已声明的工具均被管理员禁用".into())
    );
    let mut untouched = json!({"tools":[{"name":"Artifact"}]});
    assert_eq!(remove_blocked_client_tools(&mut untouched, &[]), Ok(false));
    assert_eq!(untouched["tools"].as_array().unwrap().len(), 1);
}

/// 两个账号均达线时拒绝生成，count_tokens 继续可用。
/// @return 无；入口范围、热生效或真实上游选择异常时测试失败。
#[tokio::test]
async fn usage_limits_reject_messages_and_preserve_count_tokens() {
    let (upstream, state, server) = spawn_auth_mock_server().await;
    let service =
        test_gateway_service_with_urls(upstream.clone(), format!("{upstream}/oauth/token"))
            .await;
    let mut first =
        create_setup_gateway_account(&service, "quota-first@example.invalid", "setup-quota", 1)
            .await;
    let mut second = create_setup_gateway_account(
        &service,
        "quota-second@example.invalid",
        "setup-spare",
        50,
    )
    .await;
    first.five_hour_usage_limit_percent = 80;
    second.five_hour_usage_limit_percent = 90;
    let reset = (Utc::now() + ChronoDuration::hours(2)).to_rfc3339();
    for (account, utilization) in [(&first, 80), (&second, 90)] {
        service.account_svc.update_account(account).await.unwrap();
        service
            .account_svc
            .update_passive_usage(
                account.id,
                json!({
                    "five_hour": {"utilization": utilization, "resets_at": reset},
                }),
                UsageObservationKind::Allowed,
            )
            .await
            .unwrap();
    }
    let response = service.handle_request(messages_request(), None).await;
    assert_eq!(response.status(), StatusCode::TOO_MANY_REQUESTS);
    let bytes = body::to_bytes(response.into_body(), 1024 * 1024)
        .await
        .unwrap();
    let error: Value = serde_json::from_slice(&bytes).unwrap();
    assert!(error["error"].as_str().unwrap().contains("用量上限"));
    assert_eq!(state.requests.lock().await.len(), 0, "达线请求不得发送上游");
    let response = service
        .handle_count_tokens_request(count_tokens_request(), None)
        .await;
    assert_eq!(response.status(), StatusCode::OK);
    body::to_bytes(response.into_body(), 1024 * 1024)
        .await
        .unwrap();
    assert_eq!(state.requests.lock().await.len(), 1);
    server.abort();
}

/// 独立 count_tokens、event_logging 与通用非 JSON 转发共用编解码边界。
/// @return 无；路径语义、身份改写、计数清理、重复编码头或实际长度异常即失败。
#[tokio::test]
async fn gateway_compressed_request_other_endpoints_match_plaintext() {
    let (base, state, server) = spawn_auth_mock_server().await;
    let service = test_gateway_service_with_urls(base, String::new()).await;
    let account = create_setup_gateway_account(
        &service,
        "compressed-paths@example.invalid",
        "synthetic-paths",
        50,
    )
    .await;
    for ua in ["claude-code/2.1.293", "python-httpx/0.28.1"] {
        for path in [
            COUNT_TOKENS_PATH,
            "/api/event_logging/v2/batch",
            "/api/eval/test",
            "/artifact/publish",
        ] {
            let payload = match path {
                COUNT_TOKENS_PATH => {
                    json!({"model":"claude-sonnet-5-5", "messages":[{"role":"user","content":[{"type":"text","text":""},{"type":"text","text":"合成计数"}]}], "max_tokens":32, "stream":false, "settings":{"keep":"count"}})
                }
                "/api/event_logging/v2/batch" => {
                    json!({"events":[{"event_data":{"device_id":"client-device","account_uuid":"client-account","session_id":"event-session","event_name":"synthetic"}}]})
                }
                _ => json!({"device_id":"client-device"}),
            };
            let mut reference = None;
            let mut cases = vec![(Vec::new(), Vec::new(), "")];
            cases.extend(gateway_test_encoding_cases());
            for (codings, rows, outgoing) in cases {
                let mut request = profile_request(path, Some(ua), payload.clone());
                if path == "/api/eval/test" || path == "/artifact/publish" {
                    *request.body_mut() =
                        Body::from(Bytes::from_static(b"\x00synthetic artifact\xff\r\n"));
                }
                let request = encode_gateway_test_request(request, &codings, &rows).await;
                let response = if path == COUNT_TOKENS_PATH {
                    service.handle_count_tokens_request(request, None).await
                } else {
                    service.handle_request(request, None).await
                };
                assert_eq!(
                    response.status(),
                    StatusCode::OK,
                    "UA={ua} 路径={path} 编码={outgoing}"
                );
                body::to_bytes(response.into_body(), 1024 * 1024)
                    .await
                    .unwrap();
                let (headers, wire) = state.requests.lock().await.last().unwrap().clone();
                assert_eq!(
                    headers.get(CONTENT_ENCODING).and_then(|v| v.to_str().ok()),
                    if outgoing.is_empty() {
                        None
                    } else {
                        Some(outgoing)
                    }
                );
                assert_eq!(headers[CONTENT_LENGTH], wire.len().to_string());
                assert!(!headers.contains_key(TRANSFER_ENCODING));
                let logical = decode_upstream_error_body(&wire, &headers);
                if path == COUNT_TOKENS_PATH {
                    let sent: Value = serde_json::from_slice(&logical).unwrap();
                    assert!(sent.get("max_tokens").is_none());
                    assert!(sent.get("stream").is_none());
                    assert_eq!(sent["settings"], payload["settings"]);
                    assert_eq!(sent["messages"][0]["content"].as_array().unwrap().len(), 1);
                    assert_eq!(
                        state.request_uris.lock().await.last().unwrap().query(),
                        Some("beta=true")
                    );
                } else if path.contains("event_logging") {
                    let sent: Value = serde_json::from_slice(&logical).unwrap();
                    assert_eq!(
                        sent["events"][0]["event_data"]["device_id"],
                        account.device_id
                    );
                    assert_ne!(
                        sent["events"][0]["event_data"]["account_uuid"],
                        "client-account"
                    );
                } else {
                    assert_eq!(logical, b"\x00synthetic artifact\xff\r\n");
                }
                if let Some(reference) = &reference {
                    assert_eq!(&logical, reference);
                } else {
                    reference = Some(logical);
                }
            }
        }
    }
    assert_eq!(state.requests.lock().await.len(), 80);
    server.abort();
}

/// 入站编码拒绝必须发生在账号选择、RPM、槽位、池和 Hello 前。
/// @return 无；任一入口错误状态、错误对象或零副作用边界不符即失败。
#[tokio::test]
async fn gateway_compressed_request_rejections_have_no_account_side_effects() {
    let (base, state, server) = spawn_auth_mock_server().await;
    let cache = Arc::new(SessionPoolTestCache::new(false));
    let service = test_gateway_service_with_cache_and_urls(
        cache.clone(),
        base.clone(),
        format!("{base}/oauth/token"),
    )
    .await;
    let mut account = create_setup_gateway_account(
        &service,
        "compressed-reject@example.invalid",
        "synthetic-reject",
        50,
    )
    .await;
    account.rpm_limit = 100;
    account.upstream_session_pool_enabled = true;
    service.account_svc.update_account(&account).await.unwrap();
    let logical = serde_json::to_vec(&profile_messages_payload_for("2.1.293")).unwrap();
    let gzip = encode_gateway_test_body(&logical, &["gzip"]);
    let mut corrupt = gzip.clone();
    let crc_offset = corrupt.len() - 8;
    corrupt[crc_offset] ^= 1;
    let mut trailing = gzip.clone();
    trailing.extend_from_slice(b"trailing");
    let oversized = Bytes::from(vec![b'a'; INGRESS_BODY_LIMIT + 1]);
    let bomb = Bytes::from(encode_gateway_test_body(&oversized, &["gzip"]));
    let empty_member = encode_gateway_test_body(b"", &["gzip"]);
    let inner = empty_member.repeat(INGRESS_BODY_LIMIT / empty_member.len() + 1);
    let intermediate_bomb = Bytes::from(encode_gateway_test_body(&inner, &["gzip"]));
    let cases = vec![
        (
            "未知编码",
            vec![HeaderValue::from_static("compress")],
            Bytes::from(logical.clone()),
            StatusCode::UNSUPPORTED_MEDIA_TYPE,
        ),
        (
            "非法参数",
            vec![HeaderValue::from_static("gzip;q=1")],
            Bytes::from(gzip.clone()),
            StatusCode::BAD_REQUEST,
        ),
        (
            "非法非ASCII",
            vec![HeaderValue::from_bytes(b"gzip,\xff").unwrap()],
            Bytes::from(gzip.clone()),
            StatusCode::BAD_REQUEST,
        ),
        (
            "片段超限",
            vec![HeaderValue::from_str(&",".repeat(32)).unwrap()],
            Bytes::from(gzip.clone()),
            StatusCode::BAD_REQUEST,
        ),
        (
            "编码层超限",
            vec![HeaderValue::from_static("gzip,gzip,gzip,gzip,gzip")],
            Bytes::from(gzip.clone()),
            StatusCode::UNSUPPORTED_MEDIA_TYPE,
        ),
        (
            "后续头非法",
            vec![
                HeaderValue::from_static("gzip"),
                HeaderValue::from_static("\"br\""),
            ],
            Bytes::from(gzip.clone()),
            StatusCode::BAD_REQUEST,
        ),
        (
            "空压缩正文",
            vec![HeaderValue::from_static("gzip")],
            Bytes::new(),
            StatusCode::BAD_REQUEST,
        ),
        (
            "截断",
            vec![HeaderValue::from_static("gzip")],
            Bytes::copy_from_slice(&gzip[..gzip.len() - 1]),
            StatusCode::BAD_REQUEST,
        ),
        (
            "校验失败",
            vec![HeaderValue::from_static("gzip")],
            Bytes::from(corrupt),
            StatusCode::BAD_REQUEST,
        ),
        (
            "尾随垃圾",
            vec![HeaderValue::from_static("gzip")],
            Bytes::from(trailing),
            StatusCode::BAD_REQUEST,
        ),
        (
            "原始字节超限",
            vec![HeaderValue::from_static("gzip")],
            oversized,
            StatusCode::PAYLOAD_TOO_LARGE,
        ),
        (
            "解码结果超限",
            vec![HeaderValue::from_static("gzip")],
            bomb,
            StatusCode::PAYLOAD_TOO_LARGE,
        ),
        (
            "中间层超限",
            vec![HeaderValue::from_static("gzip,gzip")],
            intermediate_bomb,
            StatusCode::PAYLOAD_TOO_LARGE,
        ),
    ];
    for path in [
        "/v1/messages",
        COUNT_TOKENS_PATH,
        "/api/event_logging/v2/batch",
        "/artifact/publish",
    ] {
        for (name, encodings, bytes, status) in &cases {
            let mut request = profile_request(path, Some("claude-code/2.1.293"), json!({}));
            for encoding in encodings {
                request
                    .headers_mut()
                    .append(CONTENT_ENCODING, encoding.clone());
            }
            *request.body_mut() = Body::from(bytes.clone());
            let response = if path == COUNT_TOKENS_PATH {
                service.handle_count_tokens_request(request, None).await
            } else {
                service.handle_request(request, None).await
            };
            assert_eq!(response.status(), *status, "路径={path} 场景={name}");
            let body = body::to_bytes(response.into_body(), 4096).await.unwrap();
            let error: Value = serde_json::from_slice(&body).unwrap();
            assert_eq!(error["type"], "error");
            assert_eq!(error["error"]["type"], "invalid_request_error");
            assert!(
                error["error"]["message"]
                    .as_str()
                    .is_some_and(|message| !message.is_empty())
            );
            assert!(!String::from_utf8_lossy(&body).contains("synthetic-reject"));
        }
    }
    assert!(state.requests.lock().await.is_empty());
    assert_eq!(state.refresh_calls.load(Ordering::SeqCst), 0);
    assert_eq!(state.hello_calls.load(Ordering::SeqCst), 0);
    assert_eq!(cache.account_reads.load(Ordering::SeqCst), 0);
    assert_eq!(cache.admission_calls.load(Ordering::SeqCst), 0);
    assert_eq!(cache.binding_writes.load(Ordering::SeqCst), 0);
    assert_eq!(cache.resolve_calls.load(Ordering::SeqCst), 0);
    assert_eq!(
        service
            .account_svc
            .get_account_rpm_status(&account)
            .await
            .unwrap()
            .current,
        0
    );
    server.abort();
}


/// 真实 TCP 验证唯一编码头、自动长度和近上限正文的合法重编码膨胀。
/// @return 无；旧传输声明残留、画像头名变化或编码容器被误套入站上限即失败。
#[tokio::test]
async fn gateway_compressed_request_tcp_headers_and_near_limit() {
    let (base, mut captured, server) = spawn_compressed_wire_upstream(5).await;
    let service = test_gateway_service_with_urls(base, String::new()).await;
    create_setup_gateway_account(
        &service,
        "compressed-wire@example.invalid",
        "synthetic-wire",
        50,
    )
    .await;
    for path in [
        COUNT_TOKENS_PATH,
        "/api/event_logging/v2/batch",
        "/artifact/publish",
    ] {
        let mut request = encode_gateway_test_request(
            profile_request(
                path,
                Some("claude-code/2.1.293"),
                profile_messages_payload_for("2.1.293"),
            ),
            &["gzip", "br"],
            &["GZip", "identity, BR"],
        )
        .await;
        request.headers_mut().remove(CONTENT_LENGTH);
        request
            .headers_mut()
            .insert(TRANSFER_ENCODING, "chunked".parse().unwrap());
        let response = if path == COUNT_TOKENS_PATH {
            service.handle_count_tokens_request(request, None).await
        } else {
            service.handle_request(request, None).await
        };
        assert_eq!(response.status(), StatusCode::OK, "路径={path}");
        body::to_bytes(response.into_body(), 1024).await.unwrap();
        let (head, headers, wire) = captured.recv().await.unwrap();
        assert_eq!(headers[CONTENT_ENCODING], "gzip, br");
        assert_eq!(headers.get_all(CONTENT_ENCODING).iter().count(), 1);
        assert_eq!(headers.get_all(CONTENT_LENGTH).iter().count(), 1);
        assert_eq!(headers[CONTENT_LENGTH], wire.len().to_string());
        assert!(!headers.contains_key(TRANSFER_ENCODING));
        if path.starts_with("/api/event_logging/") {
            assert!(head.contains("\r\nuser-agent: "));
            assert!(!head.contains("\r\nUser-Agent: "));
        } else {
            assert!(head.contains("\r\nUser-Agent: "));
            assert!(head.contains(&format!("\r\nContent-Length: {}\r\n", wire.len())));
        }
        let logical = decode_upstream_error_body(&wire, &headers);
        assert!(serde_json::from_slice::<Value>(&logical).is_ok());
    }

    let exact = vec![b'x'; INGRESS_BODY_LIMIT];
    let mut request =
        profile_request("/artifact/publish", Some("claude-code/2.1.293"), json!({}));
    *request.body_mut() = Body::from(exact.clone());
    let request = encode_gateway_test_request(request, &["gzip"], &["gzip"]).await;
    let response = service.handle_request(request, None).await;
    assert_eq!(response.status(), StatusCode::OK);
    body::to_bytes(response.into_body(), 1024).await.unwrap();
    let (_, headers, wire) = captured.recv().await.unwrap();
    let decoded = decode_upstream_error_body(&wire, &headers);
    assert_eq!(decoded.len(), INGRESS_BODY_LIMIT);
    assert_eq!(Sha256::digest(&decoded), Sha256::digest(&exact));

    // raw-deflate 与标准 zlib 只差容器开销；调整合成噪声长度使入站合法而出站略超 100 MiB。
    let mut noise = vec![0u8; INGRESS_BODY_LIMIT];
    let mut noise_state = 0x4a3b_2c1d_98ab_7654u64;
    for byte in &mut noise {
        noise_state ^= noise_state << 13;
        noise_state ^= noise_state >> 7;
        noise_state ^= noise_state << 17;
        *byte = noise_state as u8;
    }
    let mut logical_len = INGRESS_BODY_LIMIT;
    let mut near_limit = None;
    for _ in 0..8 {
        let raw = encode_gateway_test_body(&noise[..logical_len], &["raw-deflate"]);
        if raw.len() > INGRESS_BODY_LIMIT {
            logical_len -= raw.len() - INGRESS_BODY_LIMIT;
            continue;
        }
        let zlib = encode_gateway_test_body(&noise[..logical_len], &["deflate"]);
        if zlib.len() > INGRESS_BODY_LIMIT {
            near_limit = Some((raw, zlib.len()));
            break;
        }
        logical_len += INGRESS_BODY_LIMIT - raw.len();
    }
    let (raw, expected_wire_len) = near_limit.expect("应能构造近上限 raw-deflate 合法输入");
    assert!(raw.len() <= INGRESS_BODY_LIMIT);
    assert!(logical_len <= INGRESS_BODY_LIMIT);
    let request = Request::builder()
        .method("POST")
        .uri("/artifact/publish")
        .header("user-agent", "claude-code/2.1.293")
        .header(CONTENT_ENCODING, "deflate")
        .header(CONTENT_LENGTH, raw.len())
        .body(Body::from(raw))
        .unwrap();
    let response = service.handle_request(request, None).await;
    assert_eq!(response.status(), StatusCode::OK);
    body::to_bytes(response.into_body(), 1024).await.unwrap();
    let (_, headers, wire) = captured.recv().await.unwrap();
    assert_eq!(headers[CONTENT_ENCODING], "deflate");
    assert_eq!(wire.len(), expected_wire_len);
    assert!(wire.len() > INGRESS_BODY_LIMIT);
    assert_eq!(headers[CONTENT_LENGTH], wire.len().to_string());
    let decoded = decode_upstream_error_body(&wire, &headers);
    assert_eq!(decoded.len(), logical_len);
    assert_eq!(
        Sha256::digest(&decoded),
        Sha256::digest(&noise[..logical_len])
    );
    server.await.unwrap();
}

/// 无编码与 identity 保留读体错误和 count_tokens 严格 JSON 校验，压缩 I/O 错误为对象错误。
/// @return 无；未压缩状态或错误形状扩大改变、读体失败产生上游请求即失败。
#[tokio::test]
async fn gateway_compressed_request_read_errors_and_count_json_boundaries() {
    let (base, state, server) = spawn_auth_mock_server().await;
    let service = test_gateway_service_with_urls(base, String::new()).await;
    for path in ["/v1/messages", COUNT_TOKENS_PATH] {
        for encoding in [None, Some("identity"), Some("gzip")] {
            for oversized in [false, true] {
                let mut request = profile_request(path, Some("claude-code/2.1.293"), json!({}));
                if let Some(encoding) = encoding {
                    request
                        .headers_mut()
                        .insert(CONTENT_ENCODING, encoding.parse().unwrap());
                }
                *request.body_mut() = if oversized {
                    Body::from(vec![0u8; INGRESS_BODY_LIMIT + 1])
                } else {
                    Body::from_stream(tokio_stream::iter(vec![Err::<Bytes, _>(
                        IoError::other("合成读取失败"),
                    )]))
                };
                let response = if path == COUNT_TOKENS_PATH {
                    service.handle_count_tokens_request(request, None).await
                } else {
                    service.handle_request(request, None).await
                };
                assert_eq!(
                    response.status(),
                    if oversized && encoding == Some("gzip") {
                        StatusCode::PAYLOAD_TOO_LARGE
                    } else {
                        StatusCode::BAD_REQUEST
                    }
                );
                let bytes = body::to_bytes(response.into_body(), 4096).await.unwrap();
                let error: Value = serde_json::from_slice(&bytes).unwrap();
                assert_eq!(
                    error["error"].is_object(),
                    path == COUNT_TOKENS_PATH || encoding == Some("gzip")
                );
            }
        }
    }
    for invalid in ["", "[]", "null", "{}", "{\"model\":\" \"}", "not-json"] {
        let mut reference = None;
        for (codings, rows) in [
            (&[][..], &[][..]),
            (&["gzip"][..], &["gzip"][..]),
            (&["br"][..], &["br"][..]),
        ] {
            let mut request =
                profile_request(COUNT_TOKENS_PATH, Some("claude-code/2.1.293"), json!({}));
            *request.body_mut() = Body::from(invalid.to_string());
            let request = encode_gateway_test_request(request, codings, rows).await;
            let response = service.handle_count_tokens_request(request, None).await;
            assert_eq!(response.status(), StatusCode::BAD_REQUEST);
            let bytes = body::to_bytes(response.into_body(), 4096).await.unwrap();
            if let Some(reference) = &reference {
                assert_eq!(&bytes, reference);
            } else {
                reference = Some(bytes);
            }
        }
    }
    assert!(state.requests.lock().await.is_empty());
    server.abort();
}

/// 旧库的账号配置退出请求链后，普通遥测应经真实上游产生响应。
/// @return 成功与错误均由隔离上游产生，历史字段不会改变请求结果。
#[tokio::test]
async fn retired_account_options_preserve_real_telemetry() {
    let (base, state, server) = spawn_auth_mock_server().await;
    let service = Arc::new(test_gateway_service_with_urls(base, String::new()).await);
    let account = create_setup_gateway_account(
        &service,
        "retired@example.invalid",
        "synthetic-telemetry",
        3,
    )
    .await;
    let (router, token) = authenticated_gateway_router(service.clone()).await;
    for legacy_settings in [None, Some((1, "")), Some((0, "custom"))] {
        if let Some((enabled, models)) = legacy_settings {
            sqlx::query("UPDATE accounts SET auto_telemetry=$1, allow_1m_models=$2, billing_mode='rewrite' WHERE id=$3")
                .bind(enabled).bind(models).bind(account.id)
                .execute(&service.settings_store.database_pool()).await.unwrap();
        }
        let fresh = service.account_svc.get_account(account.id).await.unwrap();
        let request = json!({"model":"test-model[1m]", "betas":["context-1m-2025-08-07"]});
        assert!(validate_native_account_features(&fresh, &[], &request).is_ok());
        for (path, expected) in [
            ("/api/event_logging/v2/batch", StatusCode::OK),
            ("/api/eval/retired-settings-error", StatusCode::BAD_REQUEST),
        ] {
            let request = Request::builder()
                .method("POST")
                .uri(path)
                .header("x-api-key", &token.token)
                .header("user-agent", "claude-code/2.1.293")
                .header(CONTENT_TYPE, "application/json")
                .body(Body::from("{}"))
                .unwrap();
            let response = router.clone().oneshot(request).await.unwrap();
            let status = response.status();
            let body = body::to_bytes(response.into_body(), 16384).await.unwrap();
            assert_eq!(status, expected, "{}", String::from_utf8_lossy(&body));
            let value: Value = serde_json::from_slice(&body).unwrap();
            if expected == StatusCode::OK {
                assert_eq!(value["id"], "msg_mock");
            } else {
                assert_eq!(value["error"]["message"], "telemetry rejected by upstream");
            }
        }
    }
    assert_eq!(state.requests.lock().await.len(), 3);
    server.abort();
}

/// V2 显式遥测只读复用池绑定，普通轮接替后保留客户端的会话字段。@return 无。
#[tokio::test]
async fn v2_pool_telemetry_reuses_persistent_mapping_without_admission_or_refresh() {
    use crate::store::tui_session_pool::{PoolSession, retire_before_unpooled_turn};
    let (base, state, server) = spawn_auth_mock_server().await;
    let service = Arc::new(test_gateway_service_with_urls(base, String::new()).await);
    let account = create_setup_gateway_account(
        &service,
        "pool-events@example.invalid",
        "synthetic-pool-events",
        3,
    )
    .await;
    let pool = service.settings_store.database_pool();
    sqlx::query("UPDATE accounts SET request_backend='tui_v2',upstream_session_pool_enabled=1,upstream_session_pool_size=1 WHERE id=$1")
        .bind(account.id).execute(&pool).await.unwrap();
    let fresh = service.account_svc.get_account(account.id).await.unwrap();
    let (router, token) = authenticated_gateway_router(service.clone()).await;
    let owner = Uuid::new_v4().to_string();
    let real = Uuid::new_v4().to_string();
    for session in [&owner, &real] {
        service
            .account_svc
            .resolve_native_upstream_pool(
                &fresh,
                PoolSession {
                    principal: token.id,
                    scope: session,
                    real_session: session,
                    turn: None,
                    bound: None,
                },
            )
            .await
            .unwrap();
    }
    let revision: i64 = sqlx::query_scalar(
        "SELECT revision FROM tui_upstream_pool_accounts WHERE account_id=$1",
    )
    .bind(account.id)
    .fetch_one(&pool)
    .await
    .unwrap();
    for (enabled, expected) in [(1_i64, &owner), (0, &owner), (0, &real)] {
        sqlx::query("UPDATE accounts SET upstream_session_pool_enabled=$1 WHERE id=$2")
            .bind(enabled)
            .bind(account.id)
            .execute(&pool)
            .await
            .unwrap();
        if expected == &real {
            retire_before_unpooled_turn(&pool, account.id, token.id, &real, i64::MAX)
                .await
                .unwrap();
        }
        let incoming = json!({"session_id": real, "metadata": {"parentSessionId": real},
            "events":[{"session_id":real,"event_data":{"parent_session_id":real,"nested":{"sessionId":real}}}]});
        let request = Request::builder()
            .method("POST")
            .uri("/api/event_logging/v2/batch")
            .header("x-api-key", &token.token)
            .header("user-agent", "claude-code/2.1.293")
            .header(CONTENT_TYPE, "application/json")
            .body(Body::from(serde_json::to_vec(&incoming).unwrap()))
            .unwrap();
        let response = router.clone().oneshot(request).await.unwrap();
        assert_eq!(response.status(), StatusCode::OK);
        let requests = state.requests.lock().await;
        let payload: Value = serde_json::from_slice(&requests.last().unwrap().1).unwrap();
        for pointer in [
            "/session_id",
            "/metadata/parentSessionId",
            "/events/0/session_id",
            "/events/0/event_data/parent_session_id",
            "/events/0/event_data/nested/sessionId",
        ] {
            assert_eq!(
                payload.pointer(pointer).and_then(Value::as_str),
                Some(expected.as_str())
            );
        }
    }
    let after: i64 = sqlx::query_scalar(
        "SELECT revision FROM tui_upstream_pool_accounts WHERE account_id=$1",
    )
    .bind(account.id)
    .fetch_one(&pool)
    .await
    .unwrap();
    assert_eq!(revision, after);
    assert_eq!(state.requests.lock().await.len(), 3);
    server.abort();
}

/// 真实 Router 先校验 API token，已认证请求才会进入编码声明校验。
/// @return 无；畸形编码抢先覆盖缺失/无效 token 的 401 或合法 token 未进入 Gateway 即失败。
#[tokio::test]
async fn gateway_compressed_request_router_authentication_precedes_decoding() {
    let service = Arc::new(test_gateway_service().await);
    let (router, token) = authenticated_gateway_router(service).await;
    for path in [
        "/v1/messages",
        COUNT_TOKENS_PATH,
        "/api/event_logging/v2/batch",
        "/artifact/publish",
    ] {
        for api_key in [
            None,
            Some("invalid-synthetic-key"),
            Some(token.token.as_str()),
        ] {
            let mut request = profile_request(path, Some("claude-code/2.1.293"), json!({}));
            request
                .headers_mut()
                .insert(CONTENT_ENCODING, "gzip;q=1".parse().unwrap());
            if let Some(api_key) = api_key {
                request
                    .headers_mut()
                    .insert("x-api-key", api_key.parse().unwrap());
            }
            let response = router.clone().oneshot(request).await.unwrap();
            assert_eq!(
                response.status(),
                if api_key == Some(token.token.as_str()) {
                    StatusCode::BAD_REQUEST
                } else {
                    StatusCode::UNAUTHORIZED
                }
            );
            body::to_bytes(response.into_body(), 4096).await.unwrap();
        }
    }
}

/// count_tokens 实际入口共用多值收集和账号过滤，保留专用 beta 与固定 URL。
/// @return 无；280/293/API、能力开关、行交换或固定 query 合同回退时失败。
#[tokio::test]
async fn gateway_beta_count_tokens_merges_before_account_filters() {
    let (base, state, server) = spawn_auth_mock_server().await;
    let service = test_gateway_service_with_urls(base, String::new()).await;
    let mut account = create_setup_gateway_account(
        &service,
        "beta-count@example.invalid",
        "synthetic-beta-count",
        50,
    )
    .await;
    let rows = [
        "context-1m-2025-08-07, client-first,token-counting-2024-11-01",
        "fast-mode-2026-02-01, client-second,client-first,fast-mode-2026-02-01-extra",
    ];
    for ua in [
        "claude-code/2.1.280",
        "claude-code/2.1.293",
        "python-httpx/0.28.1",
    ] {
        for request_1m in [false, true] {
            let mut rows = rows;
            if !request_1m {
                rows[0] = "client-first,token-counting-2024-11-01";
            }
            for allow_fast in [false, true] {
                account.allow_fast_mode = allow_fast;
                service.account_svc.update_account(&account).await.unwrap();
                for reverse in [false, true] {
                    let mut payload = profile_messages_payload_for("2.1.293");
                    payload["model"] = json!("claude-opus-5-5");
                    payload["fallbacks"] = json!("default");
                    let request = duplicate_beta_request(
                        "/v1/messages/count_tokens?beta=false&raw=%2f&%62eta=&beta=true",
                        ua,
                        payload,
                        &if reverse { [rows[1], rows[0]] } else { rows },
                    );
                    let response = service.handle_count_tokens_request(request, None).await;
                    assert_eq!(response.status(), StatusCode::OK);
                    body::to_bytes(response.into_body(), 1024 * 1024)
                        .await
                        .unwrap();
                    let uris = state.request_uris.lock().await;
                    let uri = uris.last().unwrap();
                    assert_eq!(uri.path(), COUNT_TOKENS_PATH);
                    assert_eq!(uri.query(), Some("beta=true"));
                    let requests = state.requests.lock().await;
                    let (headers, bytes) = requests.last().unwrap();
                    let mut expected: Vec<_> = COUNT_TOKENS_BETA_TOKENS.split(',').collect();
                    if request_1m {
                        expected.insert(2, "context-1m-2025-08-07");
                    }
                    let mut tail = if reverse {
                        vec![
                            "client-second",
                            "client-first",
                            "fast-mode-2026-02-01-extra",
                        ]
                    } else {
                        vec![
                            "client-first",
                            "client-second",
                            "fast-mode-2026-02-01-extra",
                        ]
                    };
                    if allow_fast {
                        tail.insert(if reverse { 0 } else { 1 }, "fast-mode-2026-02-01");
                    }
                    expected.extend(tail);
                    assert_eq!(
                        headers["anthropic-beta"],
                        expected.join(","),
                        "UA={ua} 1M={request_1m} Fast={allow_fast} 交换={reverse}"
                    );
                    assert_eq!(headers.get_all("anthropic-beta").iter().count(), 1);
                    let sent: Value = serde_json::from_slice(bytes).unwrap();
                    assert!(sent.get("stream").is_none());
                    assert!(sent.get("max_tokens").is_none());
                }
            }
        }
    }
    assert_eq!(state.requests.lock().await.len(), 24);
    server.abort();
}

/// 非目标路径的实际 URI 保留原始 query，包括近似 Messages/count_tokens 路径。
/// @return 无；目标端点范围被扩大或其它 query 被解析重编码时失败。
#[tokio::test]
async fn gateway_beta_query_preserves_non_target_paths() {
    let (base, state, server) = spawn_http_proxy_mock_server().await;
    let service = test_gateway_service_with_urls(base, String::new()).await;
    create_setup_gateway_account(
        &service,
        "beta-paths@example.invalid",
        "synthetic-beta-paths",
        50,
    )
    .await;
    let query = "raw=%2f+%20&beta=false&%62eta=&beta=true&&raw=%2F&";
    for ua in ["claude-code/2.1.280", "claude-code/2.1.293"] {
        for path in [
            "/v1/messages/extra",
            "/v1/messagesish",
            "/v1/messages/count_tokens//",
            "/v1/messages/count_tokens/extra",
            "/mcp-registry/v0/servers",
            "/api/eval/test",
            "/synthetic/beta",
        ] {
            let response = service
                .handle_request(
                    duplicate_beta_request(
                        &format!("{path}?{query}"),
                        ua,
                        profile_messages_payload_for("2.1.293"),
                        &["client-first", "client-second"],
                    ),
                    None,
                )
                .await;
            assert_eq!(response.status(), StatusCode::OK, "UA={ua} path={path}");
            body::to_bytes(response.into_body(), 1024 * 1024)
                .await
                .unwrap();
            let uris = state.request_uris.lock().await;
            let uri = uris.last().unwrap();
            assert_eq!(uri.path(), path);
            assert_eq!(uri.query(), Some(query), "UA={ua} path={path}");
        }
    }
    assert_eq!(state.requests.lock().await.len(), 14);
    // 2.1.352+ 代理/自定义 CA 客户端可能向 `/v1/messages/` 发起标准 Messages 请求，须与 `/v1/messages` 进入相同原生分支。
    let standard = service
        .handle_request(
            profile_request(
                "/v1/messages",
                Some("claude-code/2.1.293"),
                profile_messages_payload_for("2.1.293"),
            ),
            None,
        )
        .await;
    let trailing = service
        .handle_request(
            profile_request(
                "/v1/messages/",
                Some("claude-code/2.1.293"),
                profile_messages_payload_for("2.1.293"),
            ),
            None,
        )
        .await;
    assert_eq!(trailing.status(), standard.status());
    assert_eq!(
        body::to_bytes(trailing.into_body(), 1024 * 1024).await.unwrap(),
        body::to_bytes(standard.into_body(), 1024 * 1024).await.unwrap()
    );
    for path in ["/v1/%6dessages", "/v1/messages/batches", "/v1/complete"] {
        let response = service.handle_request(
            profile_request(path, Some("claude-code/2.1.293"), profile_messages_payload_for("2.1.293")),
            None,
        ).await;
        assert_eq!(response.status(), StatusCode::BAD_REQUEST, "{path}");
    }
    assert_eq!(state.requests.lock().await.len(), 14);
    server.abort();
}

#[tokio::test]
async fn gateway_auxiliary_body_version_cannot_replace_ua_or_bypass_access_policy() {
    let (base, state, server) = spawn_auth_mock_server().await;
    let service = test_gateway_service_with_urls(base, String::new()).await;
    service
        .settings_store
        .upsert_many(&HashMap::from([("allowed_user_agents".into(), "".into())]))
        .await
        .unwrap();
    service.reload_access_policy().await.unwrap();
    create_gateway_account(&service, "profile-aux@example.com", 1, 0).await;
    for (ua, expected) in [
        (None, "2.1.293"),
        (Some("Bun/1.4.1"), "2.1.293"),
        (Some("claude-code/2.1.260"), "2.1.260"),
    ] {
        let response = service
            .handle_request(
                profile_request(
                    "/api/eval/test",
                    ua,
                    json!({"attributes":{"appVersion":"2.1.260"}}),
                ),
                None,
            )
            .await;
        assert_eq!(response.status(), StatusCode::OK);
        body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        let requests = state.requests.lock().await;
        let (headers, bytes) = requests.last().unwrap();
        let payload: serde_json::Value = serde_json::from_slice(bytes).unwrap();
        assert_eq!(payload["attributes"]["appVersion"], expected);
        assert_eq!(
            headers["user-agent"],
            if expected == "2.1.260" {
                "Bun/1.4.1"
            } else if expected == "2.1.293" {
                "claude-code/2.1.293"
            } else {
                "Bun/1.4.3"
            }
        );
    }
    service
        .settings_store
        .upsert_many(&HashMap::from([(
            "allowed_claude_code_versions".into(),
            "2.1.280".into(),
        )]))
        .await
        .unwrap();
    service.reload_access_policy().await.unwrap();
    let response = service
        .handle_request(
            profile_request(
                "/api/eval/test",
                Some("claude-code/2.1.260"),
                json!({"attributes":{"appVersion":"2.1.280"}}),
            ),
            None,
        )
        .await;
    assert_eq!(response.status(), StatusCode::FORBIDDEN);
    assert_eq!(state.requests.lock().await.len(), 3);
    server.abort();
}


#[tokio::test]
async fn count_tokens_uses_client_default_and_legacy_account_profiles() {
    let (base, state, server) = spawn_auth_mock_server().await;
    let service = test_gateway_service_with_urls(base, String::new()).await;
    service
        .settings_store
        .upsert_many(&HashMap::from([("allowed_user_agents".into(), "".into())]))
        .await
        .unwrap();
    service.reload_access_policy().await.unwrap();
    create_gateway_account(&service, "profile-count@example.com", 1, 0).await;
    service
        .settings_store
        .upsert_many(&HashMap::from([(
            "claude_code_version_profile".into(),
            "2.1.260".into(),
        )]))
        .await
        .unwrap();
    service.reload_profile_selection_config().await.unwrap();
    for (ua, expected) in [(Some("claude-code/2.1.280"), "2.1.280"), (None, "2.1.260")] {
        let response = service.handle_count_tokens_request(profile_request(COUNT_TOKENS_PATH, ua, json!({"model":"claude-sonnet-5","version":"2.1.280","messages":[{"role":"user","content":"合成样本"}]})), None).await;
        assert_eq!(response.status(), StatusCode::OK);
        body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        assert_eq!(
            state.requests.lock().await.last().unwrap().0["user-agent"],
            claude_cli_user_agent(expected)
        );
    }
    service
        .settings_store
        .upsert_many(&HashMap::from([(
            "claude_code_profile_selection_mode".into(),
            "account".into(),
        )]))
        .await
        .unwrap();
    service.reload_profile_selection_config().await.unwrap();
    let response = service.handle_count_tokens_request(profile_request(COUNT_TOKENS_PATH, Some("claude-code/2.1.260"), json!({"model":"claude-sonnet-5","messages":[{"role":"user","content":"合成样本"}]})), None).await;
    assert_eq!(response.status(), StatusCode::OK);
    body::to_bytes(response.into_body(), 1024 * 1024)
        .await
        .unwrap();
    assert_eq!(
        state.requests.lock().await.last().unwrap().0["user-agent"],
        claude_cli_user_agent("2.1.293")
    );
    server.abort();
}

/// 核对 tui_v2 2.1.354 账号在 count_tokens 入口优先对齐 2.1.354 / v26.12.1，不受旧 CC V1 全局画像干扰。@return 无。
#[tokio::test]
async fn count_tokens_aligns_tui_v2_354_account_to_its_tui_cli_version() {
    let (base, state, server) = spawn_auth_mock_server().await;
    let service = test_gateway_service_with_urls(base, String::new()).await;
    service
        .settings_store
        .upsert_many(&HashMap::from([
            ("allowed_user_agents".into(), "".into()),
            ("allowed_claude_code_versions".into(), "2.1.89-2.1.400".into()),
            ("claude_code_version_profile".into(), "2.1.260".into()),
        ]))
        .await
        .unwrap();
    service.reload_access_policy().await.unwrap();
    service.reload_profile_selection_config().await.unwrap();

    let account = create_gateway_account(&service, "v2-354-count@example.com", 1, 0).await;
    sqlx::query(
        "UPDATE accounts SET request_backend=$1, tui_cli_version='2.1.293', tui_cli_version_override='2.1.354' WHERE id=$2",
    )
    .bind(super::TUI_V2)
    .bind(account.id)
    .execute(&service.settings_store.database_pool())
    .await
    .unwrap();

    for ua in [
        Some("claude-cli/2.1.280 (external, cli)"),
        Some("claude-cli/2.1.354 (external, cli)"),
        None,
    ] {
        let response = service
            .handle_count_tokens_request(
                profile_request(
                    COUNT_TOKENS_PATH,
                    ua,
                    json!({
                        "model": "claude-opus-5-6",
                        "messages": [{"role": "user", "content": "合成样本"}]
                    }),
                ),
                None,
            )
            .await;
        assert_eq!(response.status(), StatusCode::OK, "ua={ua:?}");
        body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        let captured = state.requests.lock().await;
        let headers = &captured.last().unwrap().0;
        assert_eq!(
            headers["user-agent"],
            claude_cli_user_agent("2.1.354"),
            "ua={ua:?}"
        );
        assert_eq!(
            headers["x-stainless-runtime-version"], "v26.12.1",
            "ua={ua:?}"
        );
        assert_eq!(
            headers["x-stainless-package-version"], "0.128.0",
            "ua={ua:?}"
        );
    }
    server.abort();
}

/// 确认启动接口保留上游菜单、查询参数和压缩表示。@return 无。
#[tokio::test]
async fn bootstrap_passes_upstream_catalogue_and_wire_bytes() {
    const BODY: &[u8] = br#"{ "client_data": {"upstream": true}, "additional_model_options": [{"model": "claude-fable-5"}] }"#;
    const PATH: &str = "/api/claude_cli/bootstrap";
    const QUERY: &str = "model=claude-fable-5&entrypoint=cli";
    let mut encoder = GzEncoder::new(Vec::new(), Compression::default());
    encoder.write_all(BODY).unwrap();
    let compressed = Bytes::from(encoder.finish().unwrap());
    let fixture = compressed.clone();
    let upstream = Router::new().route(
        PATH,
        axum::routing::get(move |uri: Uri| {
            let fixture = fixture.clone();
            async move {
                assert_eq!(uri.query(), Some(QUERY));
                let mut response = Response::new(Body::from(fixture.clone()));
                response.headers_mut().insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
                response.headers_mut().insert(CONTENT_ENCODING, HeaderValue::from_static("gzip"));
                response.headers_mut().insert(CONTENT_LENGTH, HeaderValue::from(fixture.len()));
                response
            }
        }),
    );
    let (base, server) = serve_stream_test_router(upstream).await;
    let service = test_gateway_service_with_urls(base, String::new()).await;
    create_gateway_account(&service, "bootstrap@example.invalid", 1, 0).await;
    let request = Request::builder().uri(format!("{PATH}?{QUERY}"))
        .header("user-agent", "claude-cli/2.1.293 (external, cli)")
        .body(Body::empty()).unwrap();
    let response = service.handle_request(request, None).await;
    assert_eq!(response.status(), StatusCode::OK);
    assert_eq!(response.headers()[CONTENT_TYPE], "application/json");
    assert_eq!(response.headers()[CONTENT_ENCODING], "gzip");
    assert_eq!(response.headers()[CONTENT_LENGTH], HeaderValue::from(compressed.len()));
    assert_eq!(body::to_bytes(response.into_body(), 4096).await.unwrap(), compressed);
    server.abort();
}

#[tokio::test]
async fn oauth_invalid_grant_disables_and_switches_count_tokens_account() {
    let (base_url, state, server) = spawn_auth_mock_server().await;
    let service =
        test_gateway_service_with_urls(base_url.clone(), format!("{}/oauth/token", base_url))
            .await;
    let rejected = create_oauth_gateway_account_with_credentials(
        &service,
        "count-oauth-invalid@example.com",
        "fixture-count-access-invalid",
        "refresh-invalid-count",
        Utc::now() + chrono::Duration::minutes(1),
        10,
    )
    .await;
    create_setup_gateway_account(
        &service,
        "count-oauth-fallback@example.com",
        "setup-good",
        20,
    )
    .await;

    let response = service
        .handle_count_tokens_request(count_tokens_request(), None)
        .await;
    assert_eq!(response.status(), StatusCode::OK);
    let response_body = body::to_bytes(response.into_body(), 1024 * 1024)
        .await
        .unwrap();
    assert_eq!(
        serde_json::from_slice::<serde_json::Value>(&response_body).unwrap()["input_tokens"],
        42
    );

    assert_eq!(state.refresh_calls.load(Ordering::SeqCst), 1);
    assert_eq!(
        state.authorization_headers.lock().await.as_slice(),
        ["Bearer setup-good"]
    );
    assert_eq!(
        service
            .account_svc
            .get_account(rejected.id)
            .await
            .unwrap()
            .status,
        AccountStatus::Disabled
    );
    server.abort();
}

#[tokio::test]
async fn count_tokens_unauthorized_disables_and_switches_setup_account() {
    let (base_url, state, server) = spawn_auth_mock_server().await;
    let service = test_gateway_service_with_urls(
        base_url,
        crate::service::oauth::OAUTH_TOKEN_URL.to_string(),
    )
    .await;
    let rejected =
        create_setup_gateway_account(&service, "count-bad@example.com", "setup-bad", 10).await;
    let accepted =
        create_setup_gateway_account(&service, "count-good@example.com", "setup-good", 20)
            .await;

    let response = service
        .handle_count_tokens_request(count_tokens_request(), None)
        .await;
    assert_eq!(response.status(), StatusCode::OK);
    let body_bytes = body::to_bytes(response.into_body(), 1024 * 1024)
        .await
        .unwrap();
    assert_eq!(
        serde_json::from_slice::<serde_json::Value>(&body_bytes).unwrap()["input_tokens"],
        42
    );

    assert_eq!(
        state.authorization_headers.lock().await.as_slice(),
        ["Bearer setup-bad", "Bearer setup-good"]
    );
    assert_eq!(
        service
            .account_svc
            .get_account(rejected.id)
            .await
            .unwrap()
            .status,
        AccountStatus::Disabled
    );
    assert_eq!(
        service
            .account_svc
            .get_account(accepted.id)
            .await
            .unwrap()
            .status,
        AccountStatus::Active
    );
    server.abort();
}

#[tokio::test]
async fn count_tokens_returns_service_unavailable_when_all_accounts_fail_authentication() {
    let (base_url, _state, server) = spawn_auth_mock_server().await;
    let service = test_gateway_service_with_urls(
        base_url,
        crate::service::oauth::OAUTH_TOKEN_URL.to_string(),
    )
    .await;
    let account = create_setup_gateway_account(
        &service,
        "count-all-bad@example.com",
        "setup-bad-only",
        10,
    )
    .await;

    let response = service
        .handle_count_tokens_request(count_tokens_request(), None)
        .await;

    assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(
        service
            .account_svc
            .get_account(account.id)
            .await
            .unwrap()
            .status,
        AccountStatus::Disabled
    );
    server.abort();
}

#[tokio::test]
async fn setup_token_unauthorized_disables_account() {
    let service = test_gateway_service().await;
    let account = create_gateway_account(&service, "setup-401@example.com", 1, 0).await;

    let recovered = service
        .recover_account_after_unauthorized(&account, &account.setup_token, "test")
        .await
        .unwrap();

    assert!(recovered.is_none());
    let stored = service.account_svc.get_account(account.id).await.unwrap();
    assert_eq!(stored.status, AccountStatus::Disabled);
    assert_eq!(stored.auth_error, "401 SetupToken 认证失败");
    assert_eq!(stored.disable_reason, "401 SetupToken 认证失败");
}

#[tokio::test]
async fn repeated_oauth_unauthorized_disables_account() {
    let service = test_gateway_service().await;
    let mut account = create_gateway_account(&service, "oauth-401@example.com", 1, 0).await;
    account.auth_type = AccountAuthType::Oauth;
    account.setup_token.clear();
    account.access_token = "access-refreshed".into();
    account.refresh_token = "refresh-token".into();
    account.expires_at = Some(Utc::now() + chrono::Duration::hours(1));
    service.account_svc.update_account(&account).await.unwrap();

    service
        .disable_account_after_repeated_unauthorized(&account, &account.access_token, "test")
        .await
        .unwrap();

    let stored = service.account_svc.get_account(account.id).await.unwrap();
    assert_eq!(stored.status, AccountStatus::Disabled);
    assert_eq!(stored.auth_error, "401 OAuth 刷新后仍认证失败");
    assert_eq!(stored.disable_reason, "401 OAuth 刷新后仍认证失败");
}

#[tokio::test]
async fn late_oauth_unauthorized_preserves_new_credentials_and_manual_disable() {
    let service = test_gateway_service().await;
    let mut account =
        create_gateway_account(&service, "late-oauth-401@example.invalid", 1, 0).await;
    account.auth_type = AccountAuthType::Oauth;
    account.access_token = "new-access".into();
    account.refresh_token = "new-refresh".into();
    service.account_svc.update_account(&account).await.unwrap();
    service
        .disable_account_after_repeated_unauthorized(&account, "old-access", "test")
        .await
        .unwrap();
    let stored = service.account_svc.get_account(account.id).await.unwrap();
    assert_eq!(stored.status, AccountStatus::Active);
    assert!(stored.auth_error.is_empty());
    service
        .account_svc
        .disable_account(account.id, AccountStatus::Disabled, "手动停用", None)
        .await
        .unwrap();
    service
        .disable_account_after_repeated_unauthorized(&account, "new-access", "test")
        .await
        .unwrap();
    let stored = service.account_svc.get_account(account.id).await.unwrap();
    assert_eq!(stored.disable_reason, "手动停用");
    assert!(stored.auth_error.is_empty());
}
