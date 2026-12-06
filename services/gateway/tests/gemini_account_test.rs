//! 真实SQLite和Axum下的AGY平台、权限及AT-only快照回归。
use axum::{
    Router,
    body::{Body, to_bytes},
    http::{Request, StatusCode},
    routing::{get, post},
};
use chrono::Utc;
use serde_json::{Value, json};
use sqlx::AnyPool;
use std::sync::Arc;
use std::time::Duration;
use tokio::time::timeout;
use tower::ServiceExt;

use claude_code_gateway::handler::router::AppState;
use claude_code_gateway::service::account::AccountService;
use claude_code_gateway::service::gateway::GatewayService;
use claude_code_gateway::service::gemini::{self, GeminiService};
use claude_code_gateway::service::oauth::TokenTester;
use claude_code_gateway::service::oauth_flow::OAuthFlowService;
use claude_code_gateway::service::proxy::ProxyService;
use claude_code_gateway::service::rewriter::Rewriter;
use claude_code_gateway::store::{
    account_store::AccountStore, db, memory::MemoryStore, prime_log_store::PrimeLogStore,
    settings_store::SettingsStore, token_store::TokenStore, usage_store::UsageStore,
};

/// 建立独立合成库，权限测试使用真实存储。@return 服务状态、连接与路径。
async fn fixture() -> (AppState, AnyPool, std::path::PathBuf) {
    sqlx::any::install_default_drivers();
    let path = std::env::temp_dir().join(format!("agy-gemini-{}.sqlite", uuid::Uuid::new_v4()));
    let pool = AnyPool::connect(&format!("sqlite:{}?mode=rwc", path.display()))
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    let store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
    let cache = Arc::new(MemoryStore::new());
    let settings = Arc::new(SettingsStore::new(pool.clone()));
    let accounts = Arc::new(AccountService::new(
        store.clone(),
        cache.clone(),
        settings.clone(),
    ));
    let gateway = Arc::new(GatewayService::new(
        accounts.clone(),
        Arc::new(Rewriter::new()),
        settings.clone(),
        Arc::new(UsageStore::new(pool.clone())),
    ));
    let state = AppState {
        gemini_svc: Arc::new(GeminiService::new(pool.clone())),
        gateway_svc: gateway,
        account_svc: accounts,
        token_tester: Arc::new(TokenTester::new()),
        token_store: Arc::new(TokenStore::new(pool.clone(), "sqlite".into())),
        settings_store: settings,
        prime_log_store: Arc::new(PrimeLogStore::new(pool.clone())),
        oauth_flow_svc: Arc::new(OAuthFlowService::new()),
        proxy_svc: Arc::new(ProxyService::new(pool.clone())),
        admin_password: "synthetic-admin".into(),
    };
    for (id, platform, model) in [
        (1, "antigravity", "gemini-synthetic"),
        (2, "antigravity", "claude-synthetic"),
        (3, "claude_code", "gemini-cc-only"),
    ] {
        sqlx::query("INSERT INTO accounts(id,name,email,platform,token,device_id,auth_type,access_token,refresh_token,oauth_expires_at,usage_data) VALUES($1,'synthetic',$2,$3,'','', 'oauth','synthetic-at','synthetic-rt',$4,$5)")
            .bind(id as i64).bind(format!("synthetic-{id}@example.test")).bind(platform).bind("2099-01-01T00:00:00Z")
            .bind(json!({"capabilities":{"model_mappings":{model:"MODEL_PLACEHOLDER_M36"}}}).to_string()).execute(&pool).await.unwrap();
    }
    sqlx::query("INSERT INTO account_credential_states(account_id,generation,phase,updated_at_ms) VALUES(1,1,'ready',1),(2,1,'ready',1)").execute(&pool).await.unwrap();
    sqlx::query("INSERT INTO api_tokens(name,token,allowed_accounts,blocked_accounts,status) VALUES('synthetic','synthetic-key','1,2','2','active')").execute(&pool).await.unwrap();
    (state, pool, path)
}

/// Gemini目录沿平台和白黑名单，禁用令牌以及冲突key被拒绝。@return 无。
#[tokio::test]
async fn public_models_use_real_token_and_platform_permissions() {
    let (state, pool, path) = fixture().await;
    let router = Router::new()
        .route("/v1beta/models", get(gemini::models))
        .with_state(state);
    let response = router
        .clone()
        .oneshot(
            Request::builder()
                .uri("/v1beta/models?key=synthetic-key")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    let body: Value = serde_json::from_slice(
        &axum::body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap(),
    )
    .unwrap();
    assert_eq!(body["models"].as_array().unwrap().len(), 1);
    assert_eq!(body["models"][0]["name"], "models/gemini-synthetic");
    for query in ["", "?key=synthetic-key&key=other"] {
        let response = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri(format!("/v1beta/models{query}"))
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
    }
    sqlx::query("UPDATE api_tokens SET status='disabled'")
        .execute(&pool)
        .await
        .unwrap();
    let response = router
        .oneshot(
            Request::builder()
                .uri("/v1beta/models?key=synthetic-key")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
    pool.close().await;
    std::fs::remove_file(path).unwrap();
}

/// 同锁读取的业务快照排除RT，pending代次阻止发布。@return 无。
#[tokio::test]
async fn access_snapshot_is_generation_bound_and_pending_blocks_publication() {
    let (state, pool, path) = fixture().await;
    let snapshot = state
        .account_svc
        .resolve_agy_access(1, false)
        .await
        .unwrap();
    let value = serde_json::to_value(snapshot).unwrap();
    assert_eq!(value["account_id"], 1);
    assert_eq!(value["credential_generation"], 1);
    assert!(value.get("refresh_token").is_none());
    sqlx::query("UPDATE account_credential_states SET generation=2,phase='reconcile',updated_at_ms=$1 WHERE account_id=1")
        .bind(Utc::now().timestamp_millis()).execute(&pool).await.unwrap();
    assert!(
        state
            .account_svc
            .resolve_agy_access(1, false)
            .await
            .is_err()
    );
    pool.close().await;
    std::fs::remove_file(path).unwrap();
}

/// 两种模型入口等待原刷新。原操作进入待对账后都返回凭据阶段错误。@return 无。
#[tokio::test]
async fn refresh_failure_is_reported_by_gemini_and_messages() {
    let (state, pool, path) = fixture().await;
    let store = AccountStore::new(pool.clone(), "sqlite".into());
    let account = store.get_by_id(1).await.unwrap();
    store
        .begin_agy_credentials(&account, "fixture-refresh", "refresh_pending")
        .await
        .unwrap();
    let token = state
        .token_store
        .get_by_token("synthetic-key")
        .await
        .unwrap()
        .unwrap();
    let request = |uri: &str, body: Value| {
        Request::post(uri)
            .header("content-type", "application/json")
            .header("x-api-key", "synthetic-key")
            .header("user-agent", "python-httpx/0.28.1")
            .body(Body::from(body.to_string()))
            .unwrap()
    };
    let mut messages = request(
        "/v1/messages",
        json!({
            "model": "gemini-synthetic", "stream": true, "max_tokens": 32,
            "messages": [{"role": "user", "content": "合成续问"}]
        }),
    );
    messages.extensions_mut().insert(state.gemini_svc.clone());
    let mut messages = Box::pin(
        state
            .gateway_svc
            .clone()
            .handle_authenticated(messages, token),
    );
    let router = Router::new()
        .route("/v1beta/models/:action", post(gemini::generate))
        .with_state(state);
    let mut gemini = Box::pin(router.oneshot(request(
        "/v1beta/models/gemini-synthetic:generateContent",
        json!({"contents":[{"role":"user","parts":[{"text":"合成续问"}]}]}),
    )));
    let until = Duration::from_millis(100);
    let (messages_wait, gemini_wait) = tokio::join!(
        timeout(until, messages.as_mut()),
        timeout(until, gemini.as_mut()),
    );
    for (entry, result) in [
        ("Messages", messages_wait),
        ("Gemini", gemini_wait.map(Result::unwrap)),
    ] {
        if let Ok(response) = result {
            let status = response.status();
            let body = to_bytes(response.into_body(), 8192).await.unwrap();
            panic!(
                "{entry} 入口应等待刷新，实际返回 {status} {}",
                String::from_utf8_lossy(&body)
            );
        }
    }

    store
        .reconcile_agy_credentials(account.id, "fixture-refresh")
        .await
        .unwrap();
    let (messages, gemini) = timeout(Duration::from_secs(3), async {
        tokio::join!(messages, gemini)
    })
    .await
    .unwrap();
    for response in [messages, gemini.unwrap()] {
        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
        let body: Value =
            serde_json::from_slice(&to_bytes(response.into_body(), 8192).await.unwrap()).unwrap();
        assert_eq!(body["error"]["message"], "AGY 账号凭据刷新失败或结果待核对");
    }
    pool.close().await;
    std::fs::remove_file(path).unwrap();
}
