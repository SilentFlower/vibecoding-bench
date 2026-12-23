//! 真实账号发送器路由的AGY权限与代次拒绝验证，模型提交为零。
use std::fs;
use std::path::PathBuf;

use axum::body::Body;
use axum::http::{Request, StatusCode};
use account_sender::sender_router;
use sender_protocol::agy_contract::{
    AGY_SOURCE_SHA256, AGY_SYSTEM_PROMPT_RULE, AgyAccessSnapshot, AgySenderConfig, AgySubmission,
};
use sender_protocol::model::AccountPromptPlacement;
use serde_json::{Value, json};
use tower::ServiceExt;
use uuid::Uuid;

/// 核对 1.5.20 只能使用成对的内核登记和工作目录。@return 无。
#[test]
fn candidate_requires_the_same_registered_kernel_in_both_paths() {
    let id = "a".repeat(64);
    let candidate = AgySenderConfig {
        protocol_version: 1,
        source_sha256: "f4fd2a6b777d25a19f08a48c6959908fd1fbb3bd63d918d4937ae8f925e59b48".into(),
        binary_path: "/usr/local/bin/agy-1.5.20".into(),
        module_root: format!("/run/v3/agy-kernels/{id}"),
        work_root: format!("/native/agy/kernels/{id}"),
        max_workers: 1,
        memory_mib: 768,
        tui_catalog: None,
        adapter_revision: None,
        backend: None,
    };
    assert!(candidate.validate().is_ok());
    for (module_root, work_root, binary_path) in [
        ("/opt/v3/python", candidate.work_root.as_str(), candidate.binary_path.as_str()),
        (candidate.module_root.as_str(), "/native/agy", candidate.binary_path.as_str()),
        (candidate.module_root.as_str(), candidate.work_root.as_str(), "/usr/local/bin/agy-1.5.9"),
    ] {
        let mismatch = AgySenderConfig {
            module_root: module_root.into(),
            work_root: work_root.into(),
            binary_path: binary_path.into(),
            ..candidate.clone()
        };
        assert!(mismatch.validate().is_err());
    }
    let mut tui = AgySenderConfig {
        protocol_version: 2,
        backend: Some("agy_tui".into()),
        adapter_revision: Some(id),
        ..candidate
    };
    assert!(tui.validate().is_ok());
    tui.adapter_revision = Some("b".repeat(64));
    assert!(tui.validate().is_err());
}

/// 创建单账号配置和受信提交。@return 配置路径、独立工作根与原请求。
fn fixture() -> (PathBuf, PathBuf, Value) {
    let root = std::env::temp_dir().join(format!("agy-sender-{}", Uuid::new_v4()));
    fs::create_dir(&root).unwrap();
    let work = root.join("native");
    let path = root.join("sender.json");
    let binding = json!({"account_id":17,"environment_id":"synthetic-env","generation":2,
        "endpoint":"http://localhost:8091","secret":"synthetic-service-secret-at-least-32-bytes","release_id":"synthetic"});
    fs::write(&path, serde_json::to_vec(&json!({"binding":binding,"proxy_url":"", "allowed_origin":"https://cloudcode-pa.googleapis.com",
        "agy":{"protocol_version":1,"source_sha256":AGY_SOURCE_SHA256,"module_root":"/synthetic/agy/modules",
        "binary_path":"/synthetic/agy/binary","work_root":work,"max_workers":1,"memory_mib":0}})).unwrap()).unwrap();
    let request = json!({"request":{"account_id":17,"environment_id":"synthetic-env","generation":2,
        "request_id":Uuid::new_v4().to_string(),"deadline_unix_ms":sender_protocol::wire::now_ms()+60000,
        "method":"POST","target_url":"https://cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
        "headers":[],"preserve_header_casing":false},"api_token_id":4,
        "credential_snapshot":{"account_id":17,"credential_generation":3,"access_token":"synthetic-at",
        "expires_at":4070908800000_i64,"email":"synthetic@example.test"},
        "model":"gemini-synthetic","native_model":"MODEL_PLACEHOLDER_M36","body":{"contents":[{"parts":[{"text":"合成问题"}]}]}});
    (path, root, request)
}

/// 校验受信证明和环境代次，拒绝路径走真实 generate 入口且不创建原生工作目录。@return 无。
#[tokio::test]
async fn authentication_binding_and_snapshot_fail_before_native_preparation() {
    let (path, root, original) = fixture();
    let router = sender_router(path.to_string_lossy().into_owned());
    let response = router
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/internal/agy/generate")
                .header("content-type", "application/json")
                .body(Body::from(original.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
    for changes in ["environment", "generation", "snapshot", "model"] {
        let mut request = original.clone();
        match changes {
            "environment" => request["request"]["environment_id"] = json!("wrong-env"),
            "generation" => request["request"]["generation"] = json!(1),
            "snapshot" => request["credential_snapshot"]["account_id"] = json!(18),
            "model" => request["native_model"] = json!("guessed-model"),
            _ => unreachable!(),
        }
        let response = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/internal/agy/generate")
                    .header(
                        "authorization",
                        "Bearer synthetic-service-secret-at-least-32-bytes",
                    )
                    .header("content-type", "application/json")
                    .body(Body::from(request.to_string()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::BAD_REQUEST, "{changes}");
    }
    // 已退役的 V1 prepare/warm 路由在鉴权后直接返回明确拒绝状态，不触碰原生工作目录。
    for (uri, expected) in [
        ("/internal/agy/prepare", StatusCode::BAD_REQUEST),
        ("/internal/agy/warm", StatusCode::CONFLICT),
    ] {
        let response = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri(uri)
                    .header(
                        "authorization",
                        "Bearer synthetic-service-secret-at-least-32-bytes",
                    )
                    .header("content-type", "application/json")
                    .body(Body::from("{}"))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), expected, "{uri}");
    }
    assert!(!root.join("native").exists());
    fs::remove_dir_all(root).unwrap();
}

/// 已鉴权的旧布局仍可读取状态，新生成在启动监督器前返回退役。@return 无。
#[tokio::test]
async fn retired_request_kernel_rejects_new_generation_before_dispatch() {
    let (path, root, original) = fixture();
    let router = sender_router(path.to_string_lossy().into_owned());
    let secret = "Bearer synthetic-service-secret-at-least-32-bytes";
    let status = router
        .clone()
        .oneshot(
            Request::builder()
                .uri("/internal/status")
                .header("authorization", secret)
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(status.status(), StatusCode::OK);
    let response = router
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/internal/agy/generate")
                .header("authorization", secret)
                .header("content-type", "application/json")
                .body(Body::from(original.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(response.headers()["x-v3-transport-error"], "before-send");
    assert!(!root.join("native").exists());
    fs::remove_dir_all(root).unwrap();
}

/// 容量应用只接收服务鉴权和磁盘当前配置。@return 无。
#[tokio::test]
async fn capacity_requires_authenticated_current_layout() {
    let (path, root, _) = fixture();
    let router = sender_router(path.to_string_lossy().into_owned());
    for (secret, generation, max_workers, status) in [
        ("missing", 2, 1, StatusCode::UNAUTHORIZED),
        (
            "synthetic-service-secret-at-least-32-bytes",
            1,
            1,
            StatusCode::BAD_REQUEST,
        ),
        (
            "synthetic-service-secret-at-least-32-bytes",
            2,
            2,
            StatusCode::BAD_REQUEST,
        ),
    ] {
        let input = json!({"account_id":17,"environment_id":"synthetic-env","generation":generation,
            "max_workers":max_workers});
        let response = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/internal/agy/capacity")
                    .header("authorization", format!("Bearer {secret}"))
                    .header("content-type", "application/json")
                    .body(Body::from(input.to_string()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), status);
    }
    assert!(!root.join("native").exists());
    fs::remove_dir_all(root).unwrap();
}

/// AGY配置拒绝普通透传，避免跨平台绕过原生业务。@return 无。
#[tokio::test]
async fn agy_configuration_cannot_use_legacy_transport() {
    let (path, root, _) = fixture();
    let response = sender_router(path.to_string_lossy().into_owned())
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/internal/send")
                .header(
                    "authorization",
                    "Bearer synthetic-service-secret-at-least-32-bytes",
                )
                .body(Body::from("synthetic-body"))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::BAD_REQUEST);
    assert!(!root.join("native").exists());
    fs::remove_dir_all(root).unwrap();
}

/// 运行快照的反序列化拒绝RT和无效代次，保护唯一刷新所有者。@return 无。
#[test]
fn runtime_snapshot_never_accepts_refresh_tokens() {
    let (_, root, original) = fixture();
    let mut value = original["credential_snapshot"].clone();
    value["refresh_token"] = json!("synthetic-rt");
    assert!(serde_json::from_value::<AgyAccessSnapshot>(value).is_err());
    let mut snapshot: AgyAccessSnapshot =
        serde_json::from_value(original["credential_snapshot"].clone()).unwrap();
    snapshot.credential_generation = 0;
    assert!(snapshot.validate(1).is_err());
    fs::remove_dir_all(root).unwrap();
}

/// 历史默认信封保持关闭，未知规则在创建原生目录之前拒绝。@return 无。
#[tokio::test]
async fn system_prompt_extension_defaults_off_and_rejects_unknown_rules() {
    let (path, root, original) = fixture();
    let mut submission: AgySubmission = serde_json::from_value(original.clone()).unwrap();
    assert!(!submission.system_prompt_policy.enabled);
    assert!(
        serde_json::to_value(&submission)
            .unwrap()
            .get("system_prompt_policy")
            .is_none()
    );
    submission.system_prompt_policy.subagent_prompt = Some(AccountPromptPlacement::UserReminder);
    assert_eq!(
        serde_json::to_value(&submission).unwrap()["system_prompt_policy"],
        json!({"schema_version":1,"enabled":false,"rule_version":AGY_SYSTEM_PROMPT_RULE,"subagent_prompt":"user_reminder"})
    );
    let mut report = json!({"schema_version":1,"enabled":false,"rule_version":AGY_SYSTEM_PROMPT_RULE,
        "source":"cortex_custom_system","changed":false,"replaced_codepoints":0,"system_codepoints":0,
        "rule_sha256":"a".repeat(64),"subagent_prompt":"user_reminder","subagent_prompt_applied":"off"});
    assert!(submission.system_prompt_policy.matches_report(&report));
    report["subagent_prompt_applied"] = json!("unknown");
    assert!(!submission.system_prompt_policy.matches_report(&report));
    let mut invalid = original;
    invalid["system_prompt_policy"] =
        json!({"schema_version":1,"enabled":true,"rule_version":"unknown"});
    let response = sender_router(path.to_string_lossy().into_owned())
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/internal/agy/generate")
                .header(
                    "authorization",
                    "Bearer synthetic-service-secret-at-least-32-bytes",
                )
                .header("content-type", "application/json")
                .body(Body::from(invalid.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::BAD_REQUEST);
    assert!(!root.join("native").exists());
    fs::remove_dir_all(root).unwrap();
}

/// 核对 GET /internal/status 广播热切协议字段，以及 POST /internal/agy/reload 的鉴权、格式与修订冲突契约。@return 无。
#[tokio::test]
async fn agy_reload_route_validates_auth_format_and_revision_and_status_declares_protocol() {
    use axum::body::to_bytes;
    use sender_protocol::agy_contract::AGY_161_SHA256;

    let root = std::env::temp_dir().join(format!("agy-reload-http-{}", Uuid::new_v4()));
    fs::create_dir(&root).unwrap();
    let rev_a = "a".repeat(64);
    let rev_b = "b".repeat(64);
    let path = root.join("sender.json");
    let binding = json!({
        "account_id": 17, "environment_id": "synthetic-env", "generation": 2,
        "endpoint": "http://localhost:8091", "secret": "synthetic-service-secret-at-least-32-bytes",
        "release_id": "synthetic"
    });
    fs::write(
        &path,
        serde_json::to_vec(&json!({
            "binding": binding,
            "proxy_url": "",
            "allowed_origin": "https://cloudcode-pa.googleapis.com",
            "agy": {
                "protocol_version": 2,
                "backend": "agy_tui",
                "adapter_revision": rev_a,
                "source_sha256": AGY_161_SHA256,
                "module_root": format!("/run/v3/agy-kernels/{rev_a}"),
                "binary_path": "/usr/local/bin/agy-1.6.1",
                "work_root": format!("/native/agy/kernels/{rev_a}"),
                "max_workers": 1,
                "memory_mib": 0
            }
        }))
        .unwrap(),
    )
    .unwrap();
    let router = sender_router(path.to_string_lossy().into_owned());

    // 1. GET /internal/status 声明 agy_hot_switch_protocol == 1 与排空上限。
    let st_resp = router
        .clone()
        .oneshot(
            Request::builder()
                .method("GET")
                .uri("/internal/status")
                .header(
                    "authorization",
                    "Bearer synthetic-service-secret-at-least-32-bytes",
                )
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(st_resp.status(), StatusCode::OK);
    let st_json: Value =
        serde_json::from_slice(&to_bytes(st_resp.into_body(), usize::MAX).await.unwrap()).unwrap();
    assert_eq!(st_json["agy"]["agy_hot_switch_protocol"], 1);
    assert_eq!(st_json["agy"]["selected_adapter_revision"], rev_a);
    assert_eq!(st_json["agy"]["draining_controllers"], 0);
    assert_eq!(st_json["agy"]["max_draining_controllers"], 2);

    // 2. 未鉴权 POST /internal/agy/reload 返 401。
    let unauth = router
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/internal/agy/reload")
                .header("content-type", "application/json")
                .body(Body::from(
                    json!({"expected_adapter_revision": rev_a}).to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(unauth.status(), StatusCode::UNAUTHORIZED);

    // 3. 非法修订格式返 400。
    let bad_rev = router
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/internal/agy/reload")
                .header(
                    "authorization",
                    "Bearer synthetic-service-secret-at-least-32-bytes",
                )
                .header("content-type", "application/json")
                .body(Body::from(
                    json!({"expected_adapter_revision": "not-a-sha"}).to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(bad_rev.status(), StatusCode::BAD_REQUEST);

    // 4. 目标修订与 sender.json 不符返 409 Conflict。
    let mismatch = router
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/internal/agy/reload")
                .header(
                    "authorization",
                    "Bearer synthetic-service-secret-at-least-32-bytes",
                )
                .header("content-type", "application/json")
                .body(Body::from(
                    json!({"expected_adapter_revision": rev_b, "timeout_ms": 2000}).to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(mismatch.status(), StatusCode::CONFLICT);

    // 5. 匹配修订但模块目录不存在时安全返回 503 且不碰宿主机 /native。
    let missing_dir = router
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/internal/agy/reload")
                .header(
                    "authorization",
                    "Bearer synthetic-service-secret-at-least-32-bytes",
                )
                .header("content-type", "application/json")
                .body(Body::from(
                    json!({"expected_adapter_revision": rev_a, "timeout_ms": 2000}).to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(missing_dir.status(), StatusCode::SERVICE_UNAVAILABLE);
    fs::remove_dir_all(root).unwrap();
}
