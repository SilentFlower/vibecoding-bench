//! 请求分发、多账号调度与准入边界单元测试。

use super::*;

/// 独立网络夹具通过真实 Gateway、私有 HTTP sender 和实际二进制执行单次模型提交。
#[tokio::test]
#[ignore = "由 cc2api-native 隔离夹具提供二进制、V3 归属及 TLS 上游"]
async fn native_real_gateway() {
    use crate::model::request_diagnostics::DiagnosticQuery;
    use crate::service::native_contract::NativeSourceVersion;
    use crate::service::native_runtime::NativeSenderConfig;
    use crate::service::runtime_bridge;
    use crate::service::runtime_transport::{SenderConfig, TransportBinding, sender_router};
    use crate::store::diagnostics_store::DiagnosticsStore;
    use std::collections::HashSet;
    use std::env::{temp_dir, var, var_os};
    use std::fs;
    use tokio::time::{Instant as TokioInstant, sleep as tokio_sleep, timeout};

    let unlimited = var("CCRB_TEST_UNLIMITED").as_deref() == Ok("1");
    let root = temp_dir().join(format!("cc2api-native-gateway-{}", Uuid::new_v4()));
    fs::create_dir(&root).unwrap();
    let (service, store) = test_gateway_service_with_cache_store_and_urls(
        Arc::new(MemoryStore::new()),
        "https://api.anthropic.com".into(),
        "http://127.0.0.1:1".into(),
    )
    .await;
    let mut account = create_gateway_account(&service, "gateway@example.test", 3, 0).await;
    service
        .settings_store
        .upsert_many(&HashMap::from([(
            "request_diagnostics_log_mode".into(),
            "debug".into(),
        )]))
        .await
        .unwrap();
    service.reload_request_log_mode().await.unwrap();
    account.account_uuid = Some("11111111-1111-4111-8111-111111111111".into());
    account.request_backend = "native293".into();
    account.setup_token = "synthetic-bearer-a".into();
    account.upstream_session_pool_enabled = true;
    account.upstream_session_pool_size = 1;
    store.update(&account).await.unwrap();
    reqwest::Client::builder().no_proxy().build().unwrap().post(format!("{}/identity", var("CCRB_TEST_CONTROL").unwrap().trim_end_matches('/')))
        .json(&serde_json::json!({"device_id":account.device_id,"account_uuid":account.account_uuid})).send().await.unwrap().error_for_status().unwrap();
    let binding = TransportBinding {
        account_id: account.id,
        environment_id: "a".repeat(32),
        generation: 1,
        endpoint: format!("http://{}:8091", var("CCRB_TEST_SENDER_HOST").unwrap()),
        secret: "synthetic-private-key".repeat(3),
        release_id: "native-offline".into(),
    };
    let config = SenderConfig {
        agy: None,
        native: Some(NativeSenderConfig {
            source_version: Default::default(),
            runtimes: Default::default(),
            kernel_generation: None,
            release: var("CCRB_TEST_RELEASE_REF")
                .ok()
                .map(|value| serde_json::from_str(&value).unwrap()),
            binary_path: var("CCRB_TEST_BINARY").unwrap(),
            work_root: root.join("workers").to_string_lossy().into_owned(),
            // 用低于旧公式的上限验证实际额度准入。
            memory_mib: if unlimited { 0 } else { 128 },
            max_workers: 6,
        }),
        binding,
        proxy_url: var("CCRB_TEST_PROXY").unwrap(),
        allowed_origin: "https://api.anthropic.com".into(),
        evidence_file: Some(root.join("evidence.jsonl").to_string_lossy().into_owned()),
        native_adaptive_prewarm: false,
        native_capture_dir: Some(
            var("CCRB_TEST_CAPTURE_DIR")
                .unwrap_or_else(|_| root.join("captures").to_string_lossy().into_owned()),
        ),
        quota_identity: String::new(),
    };
    let capture_directory = config.native_capture_dir.clone().unwrap();
    let path = root.join("sender.json");
    fs::write(&path, serde_json::to_vec(&config).unwrap()).unwrap();
    let sender_path = path.clone();
    let listener = tokio::net::TcpListener::bind("0.0.0.0:8091").await.unwrap();
    let sender = tokio::spawn(async move {
        axum::serve(listener, sender_router(path.to_string_lossy().into_owned()))
            .await
            .unwrap();
    });
    let request = |body: serde_json::Value| {
        Request::builder()
            .method("POST")
            .uri("/v1/messages")
            .header("user-agent", "claude-cli/2.1.293 (external, cli)")
            .header("authorization", "Bearer synthetic-client-gateway")
            .header("cf-ray", "synthetic-cdn")
            .header(
                "x-native-obs-text",
                HeaderValue::from_bytes(&[0xff]).unwrap(),
            )
            .header("x-unregistered", "synthetic-client")
            .header("content-type", "application/json")
            .body(Body::from(body.to_string()))
            .unwrap()
    };
    let control = var("CCRB_TEST_CONTROL").unwrap();
    let client = reqwest::Client::builder().no_proxy().build().unwrap();
    if var("CCRB_TEST_THINKING_ONLY").as_deref() == Ok("1") {
        let diagnostics = service.diagnostics_store().unwrap();
        assert!(!service.disabled_thinking_rewrite.read().await.enabled);
        for version in ["2.1.280", "2.1.293"] {
            for native in [false, true] {
                for index in 0..6 {
                    let enabled = index != 0 && index != 5;
                    let matched = index != 2;
                    service
                        .settings_store
                        .upsert_many(&HashMap::from([
                            (
                                "rewrite_disabled_thinking_enabled".into(),
                                enabled.to_string(),
                            ),
                            (
                                "rewrite_disabled_thinking_models".into(),
                                if matched {
                                    "claude-sonnet-4-6"
                                } else {
                                    "claude-fable-5"
                                }
                                .into(),
                            ),
                            ("message_cache_control_rewrite".into(), "sub2api".into()),
                            ("cache_control_ttl_rewrite".into(), "1h".into()),
                        ]))
                        .await
                        .unwrap();
                    service.reload_disabled_thinking_rewrite().await.unwrap();
                    service
                        .reload_message_cache_control_rewrite()
                        .await
                        .unwrap();
                    service.reload_cache_control_ttl_rewrite().await.unwrap();
                    let label = format!(
                        "gateway-dual-thinking-{}-{native}-{index}",
                        version.replace('.', "")
                    );
                    let mut input = json!({"model":"claude-sonnet-4-6","max_tokens":128,"stream":false,
                        "thinking":{"type":if index == 3 {"adaptive"} else {"disabled"}},
                        "messages":[{"role":"user","content":label}]});
                    if index == 4 {
                        input.as_object_mut().unwrap().remove("thinking");
                    }
                    if native {
                        input["system"] = json!([{"type":"text","text":format!("x-anthropic-billing-header: cc_version={version}.abc; cc_entrypoint=cli; cch=12345;")}]);
                        input["metadata"] = json!({"user_id":json!({"device_id":"c".repeat(64),"account_uuid":"","session_id":Uuid::new_v4().to_string()}).to_string()});
                        if index == 1 {
                            input["thinking"]["display"] = json!("updates");
                        }
                    }
                    let original = input.clone();
                    let mut value = request(input);
                    value.headers_mut().insert(
                        "user-agent",
                        HeaderValue::from_str(&format!("claude-cli/{version} (external, cli)"))
                            .unwrap(),
                    );
                    let response = service.handle_request(value, None).await;
                    if native && version == "2.1.280" {
                        assert_eq!(response.status(), StatusCode::UNPROCESSABLE_ENTITY);
                        body::to_bytes(response.into_body(), 8192).await.unwrap();
                        continue;
                    }
                    let status = response.status();
                    let id = response.headers()["x-cc2api-request-id"]
                        .to_str()
                        .unwrap()
                        .to_string();
                    let bytes = body::to_bytes(response.into_body(), 1024 * 1024)
                        .await
                        .unwrap();
                    assert_eq!(
                        status,
                        StatusCode::OK,
                        "{label}: {}",
                        String::from_utf8_lossy(&bytes)
                    );
                    timeout(Duration::from_secs(30), async {
                        while diagnostics.flush().await.is_err() {
                            tokio_sleep(Duration::from_millis(20)).await;
                        }
                    })
                    .await
                    .unwrap();
                    let detail = diagnostics.detail(&id).await.unwrap();
                    assert_eq!(detail.request.attempt_count, 1);
                    assert_eq!(detail.attempts[0].profile_version, "2.1.293");
                    let path =
                        format!("{capture_directory}/{}.json", detail.attempts[0].attempt_id);
                    let snapshot: Value = timeout(Duration::from_secs(4), async {
                        loop {
                            if let Ok(bytes) = fs::read(&path) {
                                if let Ok(snapshot) = serde_json::from_slice::<Value>(&bytes) {
                                    break snapshot;
                                }
                            }
                            tokio_sleep(Duration::from_millis(10)).await;
                        }
                    })
                    .await
                    .unwrap();
                    let ingress: Value =
                        serde_json::from_str(snapshot["ingress"]["body"].as_str().unwrap())
                            .unwrap();
                    assert_eq!(
                        ingress["thinking"], original["thinking"],
                        "原始入站保持调用方值"
                    );
                    let prepared: Value =
                        serde_json::from_str(snapshot["body"].as_str().unwrap()).unwrap();
                    let expected = if index == 4 && native {
                        Value::Null
                    } else if index == 3 || index == 4 || (enabled && matched) {
                        json!("adaptive")
                    } else {
                        json!("disabled")
                    };
                    assert_eq!(prepared["thinking"]["type"], expected, "{label}");
                    if native && index == 1 {
                        assert_eq!(prepared["thinking"]["display"], "updates");
                    }
                    let observed: Value = client
                        .get(&control)
                        .send()
                        .await
                        .unwrap()
                        .json()
                        .await
                        .unwrap();
                    let actual = observed["messages"].as_array().unwrap().last().unwrap();
                    assert_eq!(actual["label"], label);
                    assert_eq!(actual["source_version"], "2.1.293");
                    assert_eq!(actual["thinking"], prepared["thinking"]);
                    assert!(
                        actual["cache_ttls"]
                            .as_array()
                            .unwrap()
                            .iter()
                            .all(|ttl| ttl == "1h")
                    );
                    assert_eq!(snapshot["cache_policy"]["mode"], "sub2api");
                }
            }
            service
                .settings_store
                .upsert_many(&HashMap::from([
                    ("rewrite_disabled_thinking_enabled".into(), "true".into()),
                    (
                        "rewrite_disabled_thinking_models".into(),
                        "claude-sonnet-4-6".into(),
                    ),
                ]))
                .await
                .unwrap();
            service.reload_disabled_thinking_rewrite().await.unwrap();
            if version == "2.1.280" {
                continue;
            }
            let label = format!(
                "gateway-dual-thinking-signature-{}",
                version.replace('.', "")
            );
            let input = json!({"model":"claude-sonnet-4-6","max_tokens":128,"stream":false,"thinking":{"type":"disabled"},
                "system":[{"type":"text","text":format!("x-anthropic-billing-header: cc_version={version}.abc; cc_entrypoint=cli; cch=12345;")}],
                "metadata":{"user_id":json!({"device_id":"c".repeat(64),"account_uuid":"","session_id":Uuid::new_v4().to_string()}).to_string()},
                "messages":[{"role":"user","content":label},{"role":"assistant","content":[{"type":"thinking","thinking":"合成历史","signature":"synthetic-invalid"},{"type":"text","text":"合成回答"}]},{"role":"user","content":"继续"}]});
            for _ in 0..2 {
                let mut value = request(input.clone());
                value.headers_mut().insert(
                    "user-agent",
                    HeaderValue::from_str(&format!("claude-cli/{version} (external, cli)"))
                        .unwrap(),
                );
                let response = service.handle_request(value, None).await;
                let status = response.status();
                let bytes = body::to_bytes(response.into_body(), 1024 * 1024)
                    .await
                    .unwrap();
                assert_eq!(
                    status,
                    StatusCode::OK,
                    "签名兼容：{}",
                    String::from_utf8_lossy(&bytes)
                );
            }
            let observed: Value = client
                .get(&control)
                .send()
                .await
                .unwrap()
                .json()
                .await
                .unwrap();
            let attempts: Vec<&Value> = observed["messages"]
                .as_array()
                .unwrap()
                .iter()
                .filter(|item| item["label"] == label)
                .collect();
            assert_eq!(attempts.len(), 3);
            assert_eq!(attempts[0]["thinking"]["type"], "adaptive");
            assert!(attempts[1]["thinking"].is_null());
            assert!(attempts[2]["thinking"].is_null());
        }
        let make = |label: &str| {
            request(
                json!({"model":"claude-sonnet-4-6","max_tokens":128,"stream":false,"thinking":{"type":"disabled"},"messages":[{"role":"user","content":label}]}),
            )
        };
        let (response, ()) = tokio::join!(
            service.handle_request(make("gateway-dual-thinking-freeze"), None),
            async {
                timeout(Duration::from_secs(10), async {
                    loop {
                        let observed: Value = client
                            .get(&control)
                            .send()
                            .await
                            .unwrap()
                            .json()
                            .await
                            .unwrap();
                        if observed["messages"]
                            .as_array()
                            .unwrap()
                            .iter()
                            .any(|item| item["label"] == "gateway-dual-thinking-freeze")
                        {
                            break;
                        }
                        tokio_sleep(Duration::from_millis(10)).await;
                    }
                })
                .await
                .unwrap();
                service
                    .settings_store
                    .upsert_many(&HashMap::from([
                        ("rewrite_disabled_thinking_enabled".into(), "false".into()),
                        (
                            "rewrite_disabled_thinking_models".into(),
                            "claude-fable-5".into(),
                        ),
                    ]))
                    .await
                    .unwrap();
                service.reload_disabled_thinking_rewrite().await.unwrap();
            }
        );
        assert_eq!(response.status(), StatusCode::OK);
        body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        let response = service
            .handle_request(make("gateway-dual-thinking-after-freeze"), None)
            .await;
        assert_eq!(response.status(), StatusCode::OK);
        body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        let observed: Value = client
            .get(&control)
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        let frozen: Vec<&Value> = observed["messages"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|item| item["label"] == "gateway-dual-thinking-freeze")
            .collect();
        assert_eq!(frozen.len(), 2);
        assert!(
            frozen
                .iter()
                .all(|item| item["thinking"]["type"] == "adaptive")
        );
        assert_eq!(
            observed["messages"].as_array().unwrap().last().unwrap()["thinking"]["type"],
            "disabled"
        );
        sender.abort();
        let _ = fs::remove_dir_all(root);
        return;
    }
    if var("CCRB_TEST_PRIME_ONLY").as_deref() == Ok("1") {
        use crate::service::native_contract::NativePreparation;
        use crate::service::prime_poller::PrimePollerService;
        use crate::service::runtime_transport;
        use crate::service::version_profile::profile_for_key;
        let logs = Arc::new(PrimeLogStore::new(service.settings_store.database_pool()));
        let prime = PrimePollerService::new(
            service.account_svc.clone(),
            service.settings_store.clone(),
            logs.clone(),
        );
        for version in ["2.1.280", "2.1.293"] {
            store
                .update_all_canonical_env_identity(&profile_for_key(version).unwrap().identity)
                .await
                .unwrap();
            account = service.account_svc.get_account(account.id).await.unwrap();
            assert_eq!(account.canonical_env["version"], version);
            account.status = AccountStatus::Active;
            account.rate_limit_reset_at = None;
            account.rate_limited_at = None;
            store.update(&account).await.unwrap();
            store.clear_rate_limit(account.id).await.unwrap();
            let transport = runtime_transport::prepare(&account, Duration::from_secs(30))
                .await
                .unwrap();
            let ready = transport
                .prepare_native(NativePreparation {
                    source_version: NativeSourceVersion::Cc293,
                    account_id: account.id,
                    environment_id: String::new(),
                    generation: 0,
                    preparation_id: Uuid::new_v4().to_string(),
                    deadline_unix_ms: chrono::Utc::now().timestamp_millis() as u64 + 30000,
                    bearer: account.setup_token.clone(),
                    device_id: account.device_id.clone(),
                    account_uuid: account.account_uuid.clone(),
                    organization_uuid: account.organization_uuid.clone(),
                    email: account.email.clone(),
                    concurrency: account.concurrency,
                })
                .await
                .unwrap();
            assert!(ready.pid.is_some());
            let before: Value = client
                .get(&control)
                .send()
                .await
                .unwrap()
                .json()
                .await
                .unwrap();
            assert_eq!(
                before["messages"].as_array().unwrap().len(),
                if version == "2.1.280" { 0 } else { 4 },
                "进程准备保持零模型调用"
            );
            for status in [200, 429, 403, 401] {
                account.status = AccountStatus::Active;
                account.rate_limit_reset_at = None;
                account.rate_limited_at = None;
                store.update(&account).await.unwrap();
                store.clear_rate_limit(account.id).await.unwrap();
                client
                    .post(format!(
                        "{}/prime-status/{status}",
                        control.trim_end_matches('/')
                    ))
                    .send()
                    .await
                    .unwrap()
                    .error_for_status()
                    .unwrap();
                prime.test_run_round(4, "claude-haiku-4-5-20251001").await;
                let entry = logs.list_recent(1).await.unwrap().remove(0);
                assert_eq!(entry.account_id, account.id);
                assert_eq!(entry.hour, 4);
                assert_eq!(entry.model, "claude-haiku-4-5-20251001");
                assert_eq!(entry.success, status == 200, "{}", entry.error_message);
                if status != 200 {
                    assert!(
                        entry.error_message.contains(&format!("http {status}")),
                        "{}",
                        entry.error_message
                    );
                }
                let observed: Value = client
                    .get(&control)
                    .send()
                    .await
                    .unwrap()
                    .json()
                    .await
                    .unwrap();
                let actual = observed["messages"].as_array().unwrap().last().unwrap();
                assert_eq!(actual["label"], "hi");
                assert_eq!(actual["source_version"], "2.1.293");
                if status == 200 {
                    assert_eq!(
                        observed["prime_drains"],
                        if version == "2.1.280" { 1 } else { 2 },
                        "成功响应须耗尽真实SSE"
                    );
                }
                if status == 401 || status == 403 {
                    assert_eq!(
                        service
                            .account_svc
                            .get_account(account.id)
                            .await
                            .unwrap()
                            .status,
                        AccountStatus::Disabled
                    );
                }
            }
            account.status = AccountStatus::Active;
            account.rate_limit_reset_at = Some(chrono::Utc::now() + chrono::Duration::hours(1));
            store.update(&account).await.unwrap();
            store
                .set_rate_limit(account.id, account.rate_limit_reset_at.unwrap())
                .await
                .unwrap();
            prime.test_run_round(4, "claude-haiku-4-5-20251001").await;
            assert!(
                logs.list_recent(1).await.unwrap()[0]
                    .error_message
                    .starts_with("skipped:")
            );
        }
        // 首响应超时与200后的流中断分别沿原预热结果口径记录。
        account.status = AccountStatus::Active;
        store.update(&account).await.unwrap();
        store.clear_rate_limit(account.id).await.unwrap();
        for (mode, success, reason) in [(-1, false, "首响应超时"), (-2, true, "")] {
            client
                .post(format!(
                    "{}/prime-status/{mode}",
                    control.trim_end_matches('/')
                ))
                .send()
                .await
                .unwrap()
                .error_for_status()
                .unwrap();
            prime.test_run_round(4, "claude-haiku-4-5-20251001").await;
            let entry = logs.list_recent(1).await.unwrap().remove(0);
            assert_eq!(entry.success, success, "{}", entry.error_message);
            assert!(
                entry.error_message.contains(reason),
                "{}",
                entry.error_message
            );
            if mode == -1 {
                assert!(entry.duration_ms >= 29000, "首响应期限须由30秒预算触发");
            }
        }
        assert_eq!(logs.list_recent(200).await.unwrap().len(), 12);
        sender.abort();
        let _ = fs::remove_dir_all(root);
        return;
    }
    if var("CCRB_TEST_CACHE_POLICY_ONLY").as_deref() == Ok("1") {
        /// 等待异步诊断落盘，并区分队列延迟与实际写入失败。
        /// @param store 当前验证实例的诊断存储。
        /// @return 无；超时、写入失败或丢弃时失败。
        async fn wait_cache_diagnostics(store: &DiagnosticsStore) {
            let mut retries = 0;
            timeout(Duration::from_secs(30), async {
                while store.flush().await.is_err() {
                    retries += 1;
                    tokio_sleep(Duration::from_millis(20)).await;
                }
            })
            .await
            .expect("诊断队列须在验证预算内完成");
            let page = store.list(DiagnosticQuery::default()).await.unwrap();
            assert_eq!(page.health.write_failures, 0, "诊断写入失败须显式暴露");
            assert_eq!(page.health.dropped_records, 0, "全部验证请求须进入诊断");
            if retries > 0 {
                println!("NATIVE_CACHE_DIAGNOSTIC_WAIT retries={retries}");
            }
        }
        service
            .settings_store
            .ensure_native_message_cache_defaults()
            .await
            .unwrap();
        let diagnostics = service.diagnostics_store().unwrap();
        for version in ["2.1.280", "2.1.293"] {
            let mut pid = None;
            for native in [false, true] {
                for (index, (mode, ttl)) in [("off", "off"), ("sub2api", "1h"), ("off", "5m")]
                    .into_iter()
                    .enumerate()
                {
                    service
                        .settings_store
                        .upsert_many(&HashMap::from([
                            ("message_cache_control_rewrite".into(), mode.into()),
                            ("cache_control_ttl_rewrite".into(), ttl.into()),
                        ]))
                        .await
                        .unwrap();
                    service
                        .reload_message_cache_control_rewrite()
                        .await
                        .unwrap();
                    service.reload_cache_control_ttl_rewrite().await.unwrap();
                    let label = format!(
                        "gateway-dual-cache-{}-{native}-{index}",
                        version.replace('.', "")
                    );
                    let mut input = json!({"model":"claude-sonnet-4-6","max_tokens":128,"stream":false,"messages":[
                        {"role":"user","content":[{"type":"text","text":label,"cache_control":{"type":"ephemeral","ttl":"5m"}}]},
                        {"role":"assistant","content":"a1"},{"role":"user","content":"u2"},
                        {"role":"assistant","content":"a2"},{"role":"user","content":"u3"}]});
                    if native {
                        input["system"] = json!([{"type":"text","text":format!("x-anthropic-billing-header: cc_version={version}.abc; cc_entrypoint=cli; cch=12345;")}]);
                        input["metadata"] = json!({"user_id":json!({"device_id":"c".repeat(64),"account_uuid":"","session_id":Uuid::new_v4().to_string()}).to_string()});
                    }
                    let mut value = request(input);
                    value.headers_mut().insert(
                        "user-agent",
                        HeaderValue::from_str(&format!("claude-cli/{version} (external, cli)"))
                            .unwrap(),
                    );
                    let response = service.handle_request(value, None).await;
                    if native && version == "2.1.280" {
                        assert_eq!(response.status(), StatusCode::UNPROCESSABLE_ENTITY);
                        body::to_bytes(response.into_body(), 8192).await.unwrap();
                        continue;
                    }
                    let status = response.status();
                    let id = response
                        .headers()
                        .get("x-cc2api-request-id")
                        .and_then(|value| value.to_str().ok())
                        .unwrap_or_default()
                        .to_string();
                    let bytes = body::to_bytes(response.into_body(), 1024 * 1024)
                        .await
                        .unwrap();
                    assert_eq!(
                        status,
                        StatusCode::OK,
                        "缓存场景{label}：{}",
                        String::from_utf8_lossy(&bytes)
                    );
                    wait_cache_diagnostics(diagnostics).await;
                    let detail = diagnostics.detail(&id).await.unwrap();
                    assert_eq!(detail.request.attempt_count, 1);
                    assert_eq!(detail.attempts[0].profile_version, "2.1.293");
                    let runtime = detail.attempts[0].runtime.as_ref().unwrap();
                    assert_eq!(
                        *pid.get_or_insert(runtime.worker_pid),
                        runtime.worker_pid,
                        "策略切换继续复用同版暖进程"
                    );
                    let path =
                        format!("{capture_directory}/{}.json", detail.attempts[0].attempt_id);
                    let snapshot: Value = timeout(Duration::from_secs(4), async {
                        loop {
                            if let Ok(bytes) = fs::read(&path) {
                                if let Ok(value) = serde_json::from_slice::<Value>(&bytes) {
                                    break value;
                                }
                            }
                            tokio_sleep(Duration::from_millis(10)).await;
                        }
                    })
                    .await
                    .unwrap();
                    assert_eq!(
                        snapshot["cache_policy"]["mode"],
                        if mode == "off" { "preserve" } else { "sub2api" }
                    );
                    let observed: Value = client
                        .get(&control)
                        .send()
                        .await
                        .unwrap()
                        .json()
                        .await
                        .unwrap();
                    let actual = observed["messages"].as_array().unwrap().last().unwrap();
                    assert_eq!(actual["label"], label);
                    if mode == "sub2api" {
                        let prepared: Value =
                            serde_json::from_str(snapshot["body"].as_str().unwrap()).unwrap();
                        let tail = prepared["messages"][4]["content"].as_array().unwrap();
                        assert_eq!(tail.last().unwrap()["type"], "text");
                        let expected = json!([[2, 0], [4, tail.len() - 1]]);
                        assert_eq!(actual["cache_message_positions"], expected);
                        let selected: Vec<Value> = snapshot["cache_policy"]["selected"]
                            .as_array()
                            .unwrap()
                            .iter()
                            .map(|position| json!([position["message"], position["block"]]))
                            .collect();
                        assert_eq!(json!(selected), expected);
                        assert_eq!(snapshot["cache_policy"]["ttl"], "1h");
                    } else if native {
                        assert_eq!(actual["cache_message_positions"], json!([[0, 0]]));
                    }
                    if ttl != "off" {
                        assert!(
                            actual["cache_ttls"]
                                .as_array()
                                .unwrap()
                                .iter()
                                .all(|value| value == ttl)
                        );
                    }
                }
            }
        }
        let make_cache_request = |label: &str| {
            request(
                json!({"model":"claude-sonnet-4-6","max_tokens":128,"stream":false,
            "system":[{"type":"text","text":"x-anthropic-billing-header: cc_version=2.1.293.abc; cc_entrypoint=cli; cch=12345;"}],
            "metadata":{"user_id":json!({"device_id":"c".repeat(64),"account_uuid":"","session_id":Uuid::new_v4().to_string()}).to_string()},
            "messages":[{"role":"user","content":[{"type":"text","text":label,"cache_control":{"type":"ephemeral","ttl":"5m"}}]},
                {"role":"assistant","content":"a1"},{"role":"user","content":"u2"},
                {"role":"assistant","content":"a2"},{"role":"user","content":"u3"}]}),
            )
        };
        // 首次429之后切换设置，已冻结请求的退避重试继续使用off；下一请求使用新值。
        let (response, ()) = tokio::join!(
            service.handle_request(make_cache_request("gateway-dual-cache-freeze"), None),
            async {
                timeout(Duration::from_secs(5), async {
                    loop {
                        let observed: Value = client
                            .get(&control)
                            .send()
                            .await
                            .unwrap()
                            .json()
                            .await
                            .unwrap();
                        if observed["messages"]
                            .as_array()
                            .unwrap()
                            .iter()
                            .any(|value| value["label"] == "gateway-dual-cache-freeze")
                        {
                            break;
                        }
                        tokio_sleep(Duration::from_millis(10)).await;
                    }
                })
                .await
                .unwrap();
                service
                    .settings_store
                    .upsert_many(&HashMap::from([(
                        "message_cache_control_rewrite".into(),
                        "sub2api".into(),
                    )]))
                    .await
                    .unwrap();
                service
                    .reload_message_cache_control_rewrite()
                    .await
                    .unwrap();
            }
        );
        assert_eq!(response.status(), StatusCode::OK);
        let id = response.headers()["x-cc2api-request-id"]
            .to_str()
            .unwrap()
            .to_string();
        body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        wait_cache_diagnostics(diagnostics).await;
        assert_eq!(
            diagnostics.detail(&id).await.unwrap().request.attempt_count,
            2
        );
        let observed: Value = client
            .get(&control)
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        let frozen: Vec<&Value> = observed["messages"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|value| value["label"] == "gateway-dual-cache-freeze")
            .collect();
        assert_eq!(frozen.len(), 2);
        assert!(
            frozen
                .iter()
                .all(|value| value["cache_message_positions"] == json!([[0, 0]]))
        );
        let response = service
            .handle_request(make_cache_request("gateway-dual-cache-after-freeze"), None)
            .await;
        assert_eq!(response.status(), StatusCode::OK);
        body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        let observed: Value = client
            .get(&control)
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(
            observed["messages"].as_array().unwrap().last().unwrap()["cache_message_positions"],
            json!([[2, 0], [4, 0]])
        );
        account.native_system_prompt_as_user_reminder = true;
        store
            .update_options(&account, &["native_system_prompt_as_user_reminder"])
            .await
            .unwrap();
        for mode in ["off", "sub2api"] {
            service
                .settings_store
                .upsert_many(&HashMap::from([
                    ("message_cache_control_rewrite".into(), mode.into()),
                    ("cache_control_ttl_rewrite".into(), "off".into()),
                ]))
                .await
                .unwrap();
            service
                .reload_message_cache_control_rewrite()
                .await
                .unwrap();
            service.reload_cache_control_ttl_rewrite().await.unwrap();
            let label = format!("gateway-dual-reminder-cache-{mode}");
            let input = json!({
                "model":"claude-opus-4-8","max_tokens":128,"stream":false,
                "system":[{"type":"text","text":"合成系统指令一","cache_control":{"type":"ephemeral","ttl":"1h"}},
                    {"type":"text","text":"合成系统指令二"}],
                "messages":[
                    {"role":"user","content":[{"type":"text","text":label,"cache_control":{"type":"ephemeral","ttl":"1h"}}]},
                    {"role":"assistant","content":"原回答"},
                    {"role":"system","content":"本轮指令","clear_at":"next_user_message"},
                    {"role":"user","content":"本轮用户消息"}
                ]
            });
            let response = service.handle_request(request(input), None).await;
            let status = response.status();
            let bytes = body::to_bytes(response.into_body(), 1024 * 1024)
                .await
                .unwrap();
            assert_eq!(
                status,
                StatusCode::OK,
                "{mode}: {}",
                String::from_utf8_lossy(&bytes)
            );
        }
        sender.abort();
        let _ = fs::remove_dir_all(root);
        return;
    }
    if var("CCRB_TEST_RATE_LIMIT_ONLY").as_deref() == Ok("1") {
        for version in ["2.1.280", "2.1.293"] {
            for native in [false, true] {
                let label = format!(
                    "gateway-dual-business-{}-{native}",
                    version.replace('.', "")
                );
                let mut body = json!({"model":"claude-sonnet-4-6","max_tokens":128,"stream":false,
                    "messages":[{"role":"user","content":label}]});
                if native {
                    body["system"] = json!([{"type":"text","text":format!("x-anthropic-billing-header: cc_version={version}.abc; cc_entrypoint=cli; cch=12345;")}]);
                    body["metadata"] = json!({"user_id":json!({"device_id":"c".repeat(64),"account_uuid":"",
                        "session_id":Uuid::new_v4().to_string()}).to_string()});
                }
                let mut value = request(body);
                value.headers_mut().insert(
                    "user-agent",
                    HeaderValue::from_str(&format!("claude-cli/{version} (external, cli)"))
                        .unwrap(),
                );
                let response = service.handle_request(value, None).await;
                if native && version == "2.1.280" {
                    assert_eq!(response.status(), StatusCode::UNPROCESSABLE_ENTITY);
                    body::to_bytes(response.into_body(), 8192).await.unwrap();
                    continue;
                }
                assert_eq!(response.status(), StatusCode::TOO_MANY_REQUESTS);
                assert_eq!(response.headers()["request-id"], "req_real_rate_limit");
                let id = response.headers()["x-cc2api-request-id"]
                    .to_str()
                    .unwrap()
                    .to_string();
                let bytes = body::to_bytes(response.into_body(), 8192).await.unwrap();
                let body: Value = serde_json::from_slice(&bytes).unwrap();
                assert_eq!(
                    body["error"]["message"],
                    "long context requires usage credits"
                );
                let diagnostics = service.diagnostics_store().unwrap();
                diagnostics.flush().await.unwrap();
                let detail = diagnostics.detail(&id).await.unwrap();
                assert_eq!(detail.request.attempt_count, 1);
                assert_eq!(detail.attempts[0].profile_version, "2.1.293");
                assert_eq!(detail.attempts[0].status_code, Some(429));
                assert!(
                    store
                        .get_by_id(account.id)
                        .await
                        .unwrap()
                        .rate_limit_reset_at
                        .is_none()
                );
                assert_eq!(
                    service
                        .account_svc
                        .get_account_capacity_info(&account)
                        .await
                        .current_concurrency_units,
                    0
                );
            }
        }
        sender.abort();
        let _ = fs::remove_dir_all(root);
        return;
    }
    if var("CCRB_TEST_SINGLE_RUNTIME").as_deref() == Ok("1") {
        use futures_util::future::join_all;
        let make = |version: &str, label: &str, native: bool, haiku: bool| {
            let mut body = json!({"model":if haiku {"claude-haiku-4-5"} else {"claude-sonnet-4-6"},
                "max_tokens":64,"stream":false,"messages":[{"role":"user","content":label}]});
            if native {
                body["system"] = json!([{"type":"text","text":format!("x-anthropic-billing-header: cc_version={version}.abc; cc_entrypoint=cli; cch=12345;")}]);
                body["metadata"] = json!({"user_id":json!({"device_id":"c".repeat(64),"account_uuid":"",
                    "session_id":"22222222-2222-4222-8222-222222222222"}).to_string()});
            }
            let mut value = request(body);
            value.headers_mut().insert(
                "user-agent",
                HeaderValue::from_str(&format!("claude-cli/{version} (external, cli)"))
                    .unwrap(),
            );
            value
        };
        for (version, label) in [
            ("2.1.280", "gateway-dual-280-a"),
            ("2.1.293", "gateway-dual-293-a"),
            ("2.1.280", "gateway-dual-280-b"),
            ("2.1.293", "gateway-dual-293-b"),
        ] {
            let response = service
                .handle_request(make(version, label, false, false), None)
                .await;
            assert_eq!(response.status(), StatusCode::OK);
            axum::body::to_bytes(response.into_body(), 1024 * 1024)
                .await
                .unwrap();
        }
        let parallel = (0..6).map(|index| {
            let version = if index % 2 == 0 { "2.1.280" } else { "2.1.293" };
            let request = make(
                version,
                &format!("gateway-dual-parallel-{index}"),
                false,
                true,
            );
            let service = &service;
            async move {
                let response = service.handle_request(request, None).await;
                let status = response.status();
                let bytes = axum::body::to_bytes(response.into_body(), 1024 * 1024)
                    .await
                    .unwrap();
                assert_eq!(
                    status,
                    StatusCode::OK,
                    "客户端并发索引{index}：{}",
                    String::from_utf8_lossy(&bytes)
                );
            }
        });
        timeout(Duration::from_secs(90), join_all(parallel))
            .await
            .expect("多客户端并发必须完整收口");
        let physical = fs::read_dir(root.join("workers")).unwrap().count();
        assert_eq!(physical, 6, "所有客户端共用 293 的物理进程上限");
        assert!(!root.join("workers/280").exists());
        let diagnostics = service.diagnostics_store().unwrap();
        diagnostics.flush().await.unwrap();
        let page = diagnostics
            .list(DiagnosticQuery {
                account_id: Some(account.id),
                ..Default::default()
            })
            .await
            .unwrap();
        let mut initial_pids = HashSet::new();
        let mut warm_hits = 0;
        for item in page.items {
            let detail = diagnostics.detail(&item.request_id).await.unwrap();
            assert!(
                item.original_session_id.is_none(),
                "普通 API 缺省会话保持未知"
            );
            assert_eq!(detail.request.original_session_id, item.original_session_id);
            let attempt = &detail.attempts[0];
            assert_eq!(attempt.profile_version, "2.1.293");
            let runtime = attempt.runtime.as_ref().unwrap();
            initial_pids.insert(runtime.worker_pid);
            if runtime.warm_hit {
                warm_hits += 1;
            }
        }
        assert_eq!(initial_pids.len(), 6);
        assert!(warm_hits > 0);
        account.setup_token = "synthetic-bearer-b".into();
        service.account_svc.update_account(&account).await.unwrap();
        for (version, label) in [
            ("2.1.280", "gateway-dual-280-rotated"),
            ("2.1.293", "gateway-dual-293-rotated"),
        ] {
            let response = service
                .handle_request(make(version, label, false, false), None)
                .await;
            assert_eq!(response.status(), StatusCode::OK);
            axum::body::to_bytes(response.into_body(), 1024 * 1024)
                .await
                .unwrap();
        }
        for pid in initial_pids {
            assert!(
                fs::metadata(format!("/proc/{pid}/exe")).is_err(),
                "凭据轮换时退役旧身份的空闲进程"
            );
        }
        for (default, label) in [
            ("2.1.280", "gateway-dual-default-280"),
            ("2.1.293", "gateway-dual-default-293"),
        ] {
            service
                .settings_store
                .upsert_many(&HashMap::from([(
                    "claude_code_version_profile".into(),
                    default.into(),
                )]))
                .await
                .unwrap();
            service.reload_access_profile_config().await.unwrap();
            let mut value = make(default, label, false, false);
            value.headers_mut().insert(
                "user-agent",
                HeaderValue::from_static("claude-cli/2.1.281 (external, cli)"),
            );
            let response = service.handle_request(value, None).await;
            assert_eq!(response.status(), StatusCode::OK);
            axum::body::to_bytes(response.into_body(), 1024 * 1024)
                .await
                .unwrap();
        }
        account =
            account_for_request_profile(&account, Some(profile_for_key("2.1.280").unwrap()));
        service.account_svc.update_account(&account).await.unwrap();
        store
            .update_all_canonical_env_identity(&profile_for_key("2.1.280").unwrap().identity)
            .await
            .unwrap();
        for (mode, label) in [
            ("account", "gateway-dual-account-280"),
            ("client_version", "gateway-dual-client-293"),
        ] {
            service
                .settings_store
                .upsert_many(&HashMap::from([(
                    "claude_code_profile_selection_mode".into(),
                    mode.into(),
                )]))
                .await
                .unwrap();
            service.reload_access_profile_config().await.unwrap();
            let response = service
                .handle_request(make("2.1.293", label, false, false), None)
                .await;
            assert_eq!(response.status(), StatusCode::OK);
            axum::body::to_bytes(response.into_body(), 1024 * 1024)
                .await
                .unwrap();
        }
        let response = service
            .handle_request(
                make("2.1.280", "gateway-dual-native-280", true, false),
                None,
            )
            .await;
        assert_eq!(response.status(), StatusCode::UNPROCESSABLE_ENTITY);
        body::to_bytes(response.into_body(), 8192).await.unwrap();
        let response = service
            .handle_request(
                make("2.1.293", "gateway-dual-native-293", true, false),
                None,
            )
            .await;
        assert_eq!(response.status(), StatusCode::OK);
        let native_id = response.headers()["x-cc2api-request-id"]
            .to_str()
            .unwrap()
            .to_owned();
        axum::body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        diagnostics.flush().await.unwrap();
        let native_detail = diagnostics.detail(&native_id).await.unwrap();
        assert_eq!(
            native_detail.request.original_session_id.as_deref(),
            Some("22222222-2222-4222-8222-222222222222")
        );
        assert_eq!(native_detail.attempts[0].profile_version, "2.1.293");
        let mut conflict = make("2.1.280", "gateway-dual-conflict", true, false);
        conflict.headers_mut().insert(
            "user-agent",
            HeaderValue::from_static("claude-cli/2.1.293 (external, cli)"),
        );
        let response = service.handle_request(conflict, None).await;
        assert_eq!(response.status(), StatusCode::UNPROCESSABLE_ENTITY);
        axum::body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        let mut legacy = serde_json::to_value(&config).unwrap();
        legacy["native"]["runtimes"] = json!({"2.1.280":{"binary_path":"/retired-worker"}});
        fs::write(&sender_path, serde_json::to_vec(&legacy).unwrap()).unwrap();
        let response = service
            .handle_request(make("2.1.280", "gateway-dual-missing", false, false), None)
            .await;
        assert_eq!(response.status(), StatusCode::OK);
        axum::body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        let mut partial = config.clone();
        partial.native.as_mut().unwrap().binary_path = "/missing-293".into();
        fs::write(&sender_path, serde_json::to_vec(&partial).unwrap()).unwrap();
        let response = service
            .handle_request(
                make("2.1.280", "gateway-dual-partial-280", false, false),
                None,
            )
            .await;
        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
        axum::body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        let response = service
            .handle_request(
                make("2.1.293", "gateway-dual-partial-293", false, false),
                None,
            )
            .await;
        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
        axum::body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        fs::write(&sender_path, serde_json::to_vec(&config).unwrap()).unwrap();
        let observed: Value = client
            .get(&control)
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        let messages = observed["messages"].as_array().unwrap();
        assert_eq!(messages.len(), 18, "拒绝路径保持零模型发送");
        for message in messages {
            assert_eq!(message["source_version"], "2.1.293");
        }
        assert_eq!(observed["parallel_peak"], 6);
        sender.abort();
        let _ = sender.await;
        let _ = fs::remove_dir_all(&root);
        return;
    }
    let before: Value = client
        .get(&control)
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    service.native_prewarmer.start_with_retries([5, 3600, 7200]);
    if var("CCRB_TEST_EXPLICIT_WAKE").as_deref() == Ok("1") {
        let deadline = TokioInstant::now() + Duration::from_secs(10);
        while service.native_preparation_status(account.id)["state"] != "sleeping" {
            assert!(TokioInstant::now() < deadline, "普通检查应保持环境停止");
            tokio_sleep(Duration::from_millis(10)).await;
        }
        service.account_svc.request_native_wake(account.id);
    }
    let deadline = TokioInstant::now() + Duration::from_secs(45);
    let prepared_pid = loop {
        let status = service.native_preparation_status(account.id);
        if status["state"] == "ready" {
            break status["pid"].as_u64().unwrap();
        }
        assert!(TokioInstant::now() < deadline, "准备状态: {status}");
        tokio_sleep(Duration::from_millis(20)).await;
    };
    let after: Value = client
        .get(&control)
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(
        before["messages"], after["messages"],
        "完整网关预热保持零模型调用"
    );
    // 真实终止热进程后，状态查询保持零启动；周期巡检独立恢复就绪。
    use tokio::process::Command;
    let killed = Command::new("/bin/kill")
        .args(["-KILL", &prepared_pid.to_string()])
        .status()
        .await
        .unwrap();
    assert!(killed.success());
    let check_deadline = TokioInstant::now() + Duration::from_secs(5);
    loop {
        let checked = service.inspect_native_preparation(account.id).await;
        if checked["state"] != "ready" || checked["pid"].as_u64() != Some(prepared_pid) {
            break;
        }
        // kill 返回只表示信号已送出，等待实际进程退出后再检查就绪失效。
        assert!(
            TokioInstant::now() < check_deadline,
            "退出检查状态: {checked}"
        );
        tokio_sleep(Duration::from_millis(20)).await;
    }
    let old_pid = prepared_pid;
    let deadline = TokioInstant::now() + Duration::from_secs(45);
    let prepared_pid = loop {
        let state = service.native_preparation_status(account.id);
        if state["state"] == "ready" && state["pid"].as_u64().is_some_and(|pid| pid != old_pid)
        {
            break state["pid"].as_u64().unwrap();
        }
        assert!(TokioInstant::now() < deadline, "周期恢复状态: {state}");
        tokio_sleep(Duration::from_millis(20)).await;
    };
    let recovered: Value = client
        .get(&control)
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(
        before["messages"], recovered["messages"],
        "周期故障恢复零模型调用"
    );
    // 阻塞一次在途绑定读取，合并的新环境提示必须在原任务失败后继续处理。
    for (skip, mode) in [(0, "fail"), (1, "generation")] {
        client
            .post(format!("{}/binding/arm", control.trim_end_matches('/')))
            .json(&json!({"skip":skip,"mode":mode}))
            .send()
            .await
            .unwrap()
            .error_for_status()
            .unwrap();
        let previous_id =
            service.native_preparation_status(account.id)["preparation_id"].clone();
        service.account_svc.notify_native_change(account.id, false);
        let deadline = TokioInstant::now() + Duration::from_secs(10);
        loop {
            let state: Value = client
                .get(&control)
                .send()
                .await
                .unwrap()
                .json()
                .await
                .unwrap();
            if state["binding_waiting"] == true {
                break;
            }
            assert!(TokioInstant::now() < deadline, "绑定故障夹具未进入等待");
            tokio_sleep(Duration::from_millis(10)).await;
        }
        if mode == "fail" {
            service.account_svc.notify_native_change(account.id, false);
            service.account_svc.notify_native_change(account.id, false);
            tokio_sleep(Duration::from_millis(30)).await;
        }
        client
            .post(format!("{}/binding/release", control.trim_end_matches('/')))
            .send()
            .await
            .unwrap()
            .error_for_status()
            .unwrap();
        let deadline = TokioInstant::now() + Duration::from_secs(10);
        loop {
            let state = service.native_preparation_status(account.id);
            if mode == "fail"
                && state["state"] == "ready"
                && state["preparation_id"] != previous_id
            {
                assert_eq!(state["pid"].as_u64(), Some(prepared_pid));
                break;
            }
            if mode == "generation" && state["state"] == "failed" {
                break;
            }
            assert!(TokioInstant::now() < deadline, "通知/迟到代次回归: {state}");
            tokio_sleep(Duration::from_millis(10)).await;
        }
    }
    // 复现生产首条业务补写额度观察身份，已准备的物理进程必须继续复用。
    let mut business_config = config.clone();
    business_config.quota_identity = "synthetic-first-business-quota".into();
    let temporary = root.join("sender-next.json");
    fs::write(&temporary, serde_json::to_vec(&business_config).unwrap()).unwrap();
    fs::rename(temporary, root.join("sender.json")).unwrap();
    account.native_system_prompt_as_user_reminder = true;
    store
        .update_options(&account, &["native_system_prompt_as_user_reminder"])
        .await
        .unwrap();
    for (label, expected) in [("gateway-normal", 200), ("gateway-error", 401)] {
        let mut input = json!({"model":"claude-sonnet-4-6","max_tokens":64,"stream":false,
            "messages":[{"role":"user","content":[{"type":"text","text":label},{"type":"text","text":"synthetic-client-gateway"}]}]});
        if label == "gateway-normal" {
            input["system"] = json!([{"type":"text","text":"合成客户端指令一"},
                {"type":"text","text":"合成客户端指令二"}]);
        }
        let response = service.handle_request(request(input), None).await;
        assert!(response.headers().get("x-v3-native-observation").is_none());
        let status = response.status().as_u16();
        let bytes = axum::body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        assert_eq!(status, expected, "{}", String::from_utf8_lossy(&bytes));
    }
    let response = service.handle_request(request(serde_json::json!({"model":"claude-sonnet-4-6","max_tokens":64,"stream":false,
        "messages":[{"role":"user","content":"gateway-native"}],
        "settings":{"env":{"API_KEY":"synthetic-settings-secret"}},
        "system":[{"type":"text","text":"x-anthropic-billing-header: cc_version=2.1.293.abc; cc_entrypoint=cli; cch=12345; cc_prompt_id=11111111-1111-4111-8111-111111111111; cc_turn_origin=human;"}],
        "metadata":{"user_id":"{\"device_id\":\"cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc\",\"account_uuid\":\"44444444-4444-4444-8444-444444444444\",\"session_id\":\"22222222-2222-4222-8222-222222222222\"}"}})), None).await;
    assert_eq!(response.status(), StatusCode::OK);
    axum::body::to_bytes(response.into_body(), 1024 * 1024)
        .await
        .unwrap();
    let response = service.handle_request(request(serde_json::json!({"model":"claude-sonnet-4-6","max_tokens":64,"stream":false,
        "messages":[{"role":"user","content":"gateway-mapped-main"}],
        "system":[{"type":"text","text":"x-anthropic-billing-header: cc_version=2.1.293.abc; cc_entrypoint=cli; cch=12345; cc_prompt_id=55555555-5555-4555-8555-555555555555; cc_turn_origin=human;"}],
        "metadata":{"user_id":serde_json::json!({"device_id":"c".repeat(64),"account_uuid":"44444444-4444-4444-8444-444444444444","session_id":"33333333-3333-4333-8333-333333333333"}).to_string()}})), None).await;
    assert_eq!(response.status(), StatusCode::OK);
    let mapped_id = response.headers()["x-cc2api-request-id"]
        .to_str()
        .unwrap()
        .to_owned();
    axum::body::to_bytes(response.into_body(), 1024 * 1024)
        .await
        .unwrap();
    let native_diagnostics = service.diagnostics_store().unwrap();
    native_diagnostics.flush().await.unwrap();
    let mapped_detail = native_diagnostics.detail(&mapped_id).await.unwrap();
    assert_eq!(
        mapped_detail.request.original_session_id.as_deref(),
        Some("33333333-3333-4333-8333-333333333333")
    );
    assert_eq!(mapped_detail.attempts[0].profile_version, "2.1.293");
    let mut agent = request(
        serde_json::json!({"model":"claude-sonnet-4-6","stream":true,"max_tokens":64,
        "messages":[{"role":"user","content":"gateway-agent"},
            {"role":"assistant","content":[{"type":"thinking","thinking":"准备调用工具","signature":"synthetic-history-signature"},
                {"type":"tool_use","id":"toolu_history","name":"lookup_status","input":{"project":"alpha"}}]},
            {"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_history","content":"ready"}]}],
        "tools":[{"name":"lookup_status","description":"查询状态","input_schema":{"type":"object","properties":{"project":{"type":"string"}}}}]}),
    );
    for (name, value) in [
        ("x-claude-code-request-class", "subagent"),
        ("x-claude-code-agent-id", "child-fixture"),
        (
            "x-claude-code-parent-agent-id",
            "33333333-3333-4333-8333-333333333333",
        ),
        ("x-claude-code-agent-type", "Explore"),
        (
            "x-claude-code-session-id",
            "33333333-3333-4333-8333-333333333333",
        ),
        (
            "x-claude-code-prompt-id",
            "44444444-4444-4444-8444-444444444444",
        ),
    ] {
        agent.headers_mut().insert(
            HeaderName::from_bytes(name.as_bytes()).unwrap(),
            HeaderValue::from_static(value),
        );
    }
    let response = service.handle_request(agent, None).await;
    assert_eq!(response.status(), StatusCode::OK);
    let bytes = axum::body::to_bytes(response.into_body(), 1024 * 1024)
        .await
        .unwrap();
    assert!(String::from_utf8_lossy(&bytes).contains("toolu_returned"));
    assert!(String::from_utf8_lossy(&bytes).contains("message_stop"));
    let queue = service.account_svc.get_or_create_queue(account.id, 3).await;
    assert!(
        fs::metadata(format!("/proc/{prepared_pid}/exe")).is_ok(),
        "业务复用准备好的物理进程"
    );
    assert_eq!(fs::read_dir(root.join("workers")).unwrap().count(), 1);
    assert_eq!(queue.runtime_gate.snapshot()["active"], 0);
    assert_eq!(
        fs::read_to_string(root.join("evidence.jsonl"))
            .unwrap()
            .lines()
            .count(),
        5
    );
    let diagnostics = service.diagnostics_store().unwrap();
    diagnostics.flush().await.unwrap();
    let page = diagnostics
        .list(DiagnosticQuery {
            account_id: Some(account.id),
            ..Default::default()
        })
        .await
        .unwrap();
    assert_eq!(page.total, 5);
    let records: Vec<serde_json::Value> = fs::read_to_string(root.join("evidence.jsonl"))
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    for request in page.items {
        assert_eq!(request.attempt_count, 1);
        let detail = diagnostics.detail(&request.request_id).await.unwrap();
        let runtime = detail.attempts[0].runtime.as_ref().expect("实际进程观察");
        assert!(runtime.warm_hit);
        assert_eq!(runtime.worker_pid as u64, prepared_pid);
        assert!(runtime.worker_start_ms.is_none());
        assert!(runtime.prepared_ms >= runtime.preparation_wait_ms);
        if detail.attempts[0].sessions.mapping_action.as_deref() == Some("mapped") {
            assert_ne!(
                detail.attempts[0].sessions.real_session_hash,
                detail.attempts[0].sessions.upstream_session_hash
            );
        }
        assert!(
            records
                .iter()
                .any(|record| record["request_id"] == detail.attempts[0].attempt_id)
        );
        assert_eq!(detail.attempts[0].capture_status.as_deref(), Some("queued"));
        let snapshot_path =
            format!("{capture_directory}/{}.json", detail.attempts[0].attempt_id);
        let snapshot: Value = tokio::time::timeout(Duration::from_secs(4), async {
            loop {
                if let Ok(bytes) = fs::read(&snapshot_path) {
                    if let Ok(value) = serde_json::from_slice::<Value>(&bytes) {
                        if value["wire_final"]["reason"] != "CAPTURE_PENDING" {
                            break value;
                        }
                    }
                }
                tokio_sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap();
        assert_eq!(snapshot["stage"], "cc_prepared");
        assert_eq!(snapshot["account_id"], account.id);
        assert_eq!(snapshot["ingress"]["status"], "complete");
        assert_eq!(snapshot["header_policy"]["status"], "complete");
        if var_os("CCRB_TLS_OBSERVER").is_some() && snapshot["wire_final"]["complete"] == true {
            assert_eq!(
                snapshot["stages"][3]["status"], "complete",
                "{}",
                snapshot["wire_final"]
            );
            assert_eq!(snapshot["wire_final"]["source"], "native_tls_uprobe");
            assert_eq!(
                snapshot["wire_final"]["request_id"],
                detail.attempts[0].attempt_id
            );
            assert_eq!(snapshot["wire_final"]["worker_pid"], prepared_pid);
            assert!(snapshot["wire_final"]["flushed"].is_null());
            assert!(
                snapshot["wire_final"]["headers"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .any(|pair| pair[0] == "Host")
            );
            assert!(!snapshot.to_string().contains("synthetic-bearer-"));
        } else {
            assert_eq!(snapshot["stages"][3]["status"], "unavailable");
            assert!(matches!(
                snapshot["wire_final"]["reason"].as_str(),
                Some("OBSERVER_NOT_CONFIGURED" | "CAPTURE_PREPARING")
            ));
        }

        assert!(
            snapshot["header_policy"]["decisions"]
                .as_array()
                .unwrap()
                .iter()
                .any(|item| item["name"] == "cf-ray" && item["action"] == "drop")
        );
        let prepared_body: Value =
            serde_json::from_str(snapshot["body"].as_str().unwrap()).unwrap();
        let ingress_body: Value =
            serde_json::from_str(snapshot["ingress"]["body"].as_str().unwrap()).unwrap();
        assert!(!snapshot.to_string().contains("synthetic-settings-secret"));
        if ingress_body.get("settings").is_some() {
            assert!(prepared_body.get("settings").is_none());
            assert!(
                snapshot["body_changes"]["items"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .any(|item| item["path"] == "/settings" && item["action"] == "removed")
            );
        }

        let viewed = runtime_bridge::native_capture(account.id, &detail.attempts[0].attempt_id)
            .await
            .unwrap();
        assert_eq!(viewed["state"], "saved");
        assert_eq!(viewed["snapshot"]["headers"], snapshot["headers"]);
        assert!(
            snapshot["headers"]
                .as_array()
                .unwrap()
                .iter()
                .any(|header| header[0] == "authorization" && header[1] == "[REDACTED]")
        );
        assert!(!snapshot.to_string().contains("synthetic-bearer-a"));
        assert!(!snapshot.to_string().contains("synthetic-client-gateway"));
        assert_eq!(detail.attempts[0].profile_version, "2.1.293");
        assert_eq!(
            detail.attempts[0].profile_selection,
            "native293_cc_prepared"
        );
        assert_eq!(
            detail.attempts[0].parameters.model.as_deref(),
            Some("claude-sonnet-4-6")
        );
    }
    account.setup_token = "synthetic-bearer-b".into();
    service.account_svc.update_account(&account).await.unwrap();
    let deadline = TokioInstant::now() + Duration::from_secs(45);
    let rotated_pid = loop {
        let status = service.native_preparation_status(account.id);
        if status["state"] == "ready"
            && status["pid"]
                .as_u64()
                .is_some_and(|pid| pid != prepared_pid)
        {
            break status["pid"].as_u64().unwrap();
        }
        assert!(TokioInstant::now() < deadline, "凭据轮换准备状态: {status}");
        tokio_sleep(Duration::from_millis(20)).await;
    };
    assert!(fs::metadata(format!("/proc/{prepared_pid}/exe")).is_err());
    let environment = fs::read(format!("/proc/{rotated_pid}/environ")).unwrap();
    assert!(
        environment
            .split(|byte| *byte == 0)
            .any(|entry| entry == b"CLAUDE_CODE_OAUTH_TOKEN=synthetic-bearer-b")
    );
    let observed: Value = client
        .get(&control)
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(
        observed["messages"].as_array().unwrap().len()
            - before["messages"].as_array().unwrap().len(),
        5,
        "凭据更新后重新准备保持零额外模型调用"
    );
    service
        .settings_store
        .upsert_many(&HashMap::from([(
            "request_diagnostics_log_mode".into(),
            "info".into(),
        )]))
        .await
        .unwrap();
    service.reload_request_log_mode().await.unwrap();
    let captures_before = fs::read_dir(&capture_directory).unwrap().count();
    let queue = service
        .account_svc
        .get_or_create_queue(account.id, account.concurrency)
        .await;
    let held = queue.acquire(Duration::from_secs(1), 6).await.unwrap();
    let queued_request = request(
        json!({"model":"claude-sonnet-4-6","max_tokens":64,"stream":false,"messages":[{"role":"user","content":"gateway-info"}]}),
    );
    let (response, ()) = tokio::join!(service.handle_request(queued_request, None), async {
        tokio::time::timeout(Duration::from_secs(5), async {
            while queue.waiting_count() == 0 {
                tokio_sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap();
        service
            .settings_store
            .upsert_many(&HashMap::from([(
                "request_diagnostics_log_mode".into(),
                "debug".into(),
            )]))
            .await
            .unwrap();
        service.reload_request_log_mode().await.unwrap();
        drop(held);
    });
    assert_eq!(response.status(), StatusCode::OK);
    let request_id = response.headers()["x-cc2api-request-id"]
        .to_str()
        .unwrap()
        .to_owned();
    axum::body::to_bytes(response.into_body(), 1024 * 1024)
        .await
        .unwrap();
    let diagnostics = service.diagnostics_store().unwrap();
    diagnostics.flush().await.unwrap();
    let detail = diagnostics.detail(&request_id).await.unwrap();
    assert_eq!(detail.request.log_mode, Some(RequestLogMode::Info));
    assert_eq!(detail.attempts[0].log_mode, Some(RequestLogMode::Info));
    assert_eq!(
        detail.attempts[0].capture_status.as_deref(),
        Some("disabled")
    );
    assert_eq!(
        fs::read_dir(&capture_directory).unwrap().count(),
        captures_before,
        "排队时切换模式仍保持 info 完整内容零落盘"
    );
    assert!(
        fs::metadata(format!("/proc/{rotated_pid}/exe")).is_ok(),
        "日志模式切换复用当前暖进程"
    );
    sender.abort();
    let _ = sender.await;
    fs::remove_dir_all(root).unwrap();
}
