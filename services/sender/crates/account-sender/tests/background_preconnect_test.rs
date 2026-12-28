//! 后台 OAuth 刷新建连前失败（before-send）与保守未知（uncertain）边界集成测试。

use std::fs;
use std::net::Ipv4Addr;
use std::path::PathBuf;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use account_sender::server::sender_router;
use axum::body::Body;
use axum::http::{HeaderValue, Request, StatusCode};
use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use sender_protocol::background::{BACKGROUND_HEADER, BackgroundPurpose};
use sender_protocol::tlsfp::TlsProfileId;
use sender_protocol::wire::{
    ERROR_HEADER, META_HEADER, PreparedRequest, SenderConfig, TransportBinding, now_ms,
};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;
use tower::ServiceExt;

const OAUTH_TOKEN_URL: &str = "https://platform.claude.com/v1/oauth/token";
const MESSAGES_URL: &str = "https://api.anthropic.com/v1/messages";
const TEST_SECRET: &str = "0123456789abcdef0123456789abcdef";
const TEST_ENV_ID: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";

struct TempConfigFile(PathBuf);

impl TempConfigFile {
    fn create(proxy_url: &str) -> Self {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let path = std::env::temp_dir().join(format!(
            "account-sender-preconnect-{}-{}.json",
            std::process::id(),
            nanos
        ));
        let config = SenderConfig {
            agy: None,
            native: None,
            native_capture_dir: None,
            native_adaptive_prewarm: false,
            binding: TransportBinding {
                account_id: 30,
                environment_id: TEST_ENV_ID.to_string(),
                generation: 1,
                endpoint: "http://127.0.0.1:0".to_string(),
                secret: TEST_SECRET.to_string(),
                release_id: "test-release".to_string(),
            },
            proxy_url: proxy_url.to_string(),
            allowed_origin: "https://api.anthropic.com".to_string(),
            evidence_file: None,
            quota_identity: String::new(),
        };
        fs::write(&path, serde_json::to_vec(&config).unwrap()).unwrap();
        Self(path)
    }

    fn path_string(&self) -> String {
        self.0.to_string_lossy().into_owned()
    }
}

impl Drop for TempConfigFile {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

fn build_forward_request(
    target_url: &str,
    purpose: Option<BackgroundPurpose>,
    budget_ms: u64,
) -> Request<Body> {
    let prepared = PreparedRequest {
        account_id: 30,
        environment_id: TEST_ENV_ID.to_string(),
        generation: 1,
        request_id: uuid::Uuid::new_v4().to_string(),
        deadline_unix_ms: now_ms() + budget_ms,
        method: "POST".to_string(),
        target_url: target_url.to_string(),
        headers: vec![("content-type".to_string(), "application/json".to_string())],
        preserve_header_casing: false,
        tls_profile: TlsProfileId::ClaudeCode293,
    };
    let encoded_meta = STANDARD.encode(serde_json::to_vec(&prepared).unwrap());
    let mut builder = Request::builder()
        .method("POST")
        .uri("/internal/send")
        .header("authorization", format!("Bearer {TEST_SECRET}"))
        .header(META_HEADER, encoded_meta);
    if let Some(purpose) = purpose {
        builder = builder.header(
            BACKGROUND_HEADER,
            HeaderValue::from_static(purpose.as_str()),
        );
    }
    builder
        .body(Body::from(r#"{"grant_type":"refresh_token"}"#))
        .unwrap()
}

/// 分配一个当前未监听的回环端口，用于真实模拟代理拒绝 TCP 建连。
async fn unused_loopback_port() -> u16 {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).await.unwrap();
    let port = listener.local_addr().unwrap().port();
    drop(listener);
    port
}

async fn spawn_http_connect_proxy(response_bytes: &'static [u8], close_after_tls_bytes: bool) -> u16 {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).await.unwrap();
    let port = listener.local_addr().unwrap().port();
    tokio::spawn(async move {
        if let Ok((mut stream, _)) = listener.accept().await {
            let mut buf = Vec::new();
            let mut chunk = [0u8; 256];
            while !buf.windows(4).any(|w| w == b"\r\n\r\n") {
                match stream.read(&mut chunk).await {
                    Ok(0) | Err(_) => return,
                    Ok(n) => buf.extend_from_slice(&chunk[..n]),
                }
            }
            let _ = stream.write_all(response_bytes).await;
            let _ = stream.flush().await;
            if close_after_tls_bytes {
                // 等待客户端发出 TLS ClientHello 后立即断开，模拟握手阶段断连（零 HTTP 字节写出）。
                let mut tls_chunk = [0u8; 512];
                let _ = stream.read(&mut tls_chunk).await;
            }
        }
    });
    port
}

#[tokio::test]
async fn oauth_refresh_returns_before_send_when_proxy_unreachable() {
    let port = unused_loopback_port().await;
    for proxy_url in [
        format!("http://127.0.0.1:{port}"),
        format!("socks5h://127.0.0.1:{port}"),
    ] {
        let config = TempConfigFile::create(&proxy_url);
        let router = sender_router(config.path_string());
        let resp = router
            .oneshot(build_forward_request(
                OAUTH_TOKEN_URL,
                Some(BackgroundPurpose::OAuthRefresh),
                15_000,
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::SERVICE_UNAVAILABLE, "proxy={proxy_url}");
        assert_eq!(
            resp.headers()
                .get(ERROR_HEADER)
                .and_then(|v| v.to_str().ok()),
            Some("before-send"),
            "proxy={proxy_url}"
        );
    }
}

#[tokio::test]
async fn oauth_refresh_returns_before_send_when_proxy_rejects_connect_or_breaks_tls() {
    for (label, raw_resp, close_after_tls) in [
        (
            "connect-502",
            b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".as_slice(),
            false,
        ),
        (
            "connect-407",
            b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".as_slice(),
            false,
        ),
        (
            "tls-handshake-eof",
            b"HTTP/1.1 200 Connection Established\r\n\r\n".as_slice(),
            true,
        ),
    ] {
        let port = spawn_http_connect_proxy(raw_resp, close_after_tls).await;
        let config = TempConfigFile::create(&format!("http://127.0.0.1:{port}"));
        let router = sender_router(config.path_string());
        let resp = router
            .oneshot(build_forward_request(
                OAUTH_TOKEN_URL,
                Some(BackgroundPurpose::OAuthRefresh),
                15_000,
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::SERVICE_UNAVAILABLE, "case={label}");
        assert_eq!(
            resp.headers()
                .get(ERROR_HEADER)
                .and_then(|v| v.to_str().ok()),
            Some("before-send"),
            "case={label}"
        );
    }
}

#[tokio::test]
async fn oauth_refresh_returns_before_send_when_proxy_url_malformed() {
    let config = TempConfigFile::create("://malformed-proxy");
    let router = sender_router(config.path_string());
    let resp = router
        .oneshot(build_forward_request(
            OAUTH_TOKEN_URL,
            Some(BackgroundPurpose::OAuthRefresh),
            15_000,
        ))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(
        resp.headers()
            .get(ERROR_HEADER)
            .and_then(|v| v.to_str().ok()),
        Some("before-send")
    );
}

#[tokio::test]
async fn oauth_refresh_returns_uncertain_when_outer_deadline_expires_first() {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let hold = tokio::spawn(async move {
        if let Ok((_stream, _)) = listener.accept().await {
            // 接收 TCP 后不返回 CONNECT 响应，让外层短 deadline 先到期，验证保守签发 uncertain。
            tokio::time::sleep(Duration::from_secs(3)).await;
        }
    });
    let config = TempConfigFile::create(&format!("http://127.0.0.1:{port}"));
    let router = sender_router(config.path_string());
    let resp = router
        .oneshot(build_forward_request(
            OAUTH_TOKEN_URL,
            Some(BackgroundPurpose::OAuthRefresh),
            250,
        ))
        .await
        .unwrap();
    hold.abort();
    assert_eq!(resp.status(), StatusCode::BAD_GATEWAY);
    assert_eq!(
        resp.headers()
            .get(ERROR_HEADER)
            .and_then(|v| v.to_str().ok()),
        Some("uncertain")
    );
}

#[tokio::test]
async fn normal_forward_without_background_purpose_keeps_uncertain_on_connect_error() {
    let port = unused_loopback_port().await;
    let config = TempConfigFile::create(&format!("http://127.0.0.1:{port}"));
    let router = sender_router(config.path_string());
    let resp = router
        .oneshot(build_forward_request(MESSAGES_URL, None, 15_000))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::BAD_GATEWAY);
    assert_eq!(
        resp.headers()
            .get(ERROR_HEADER)
            .and_then(|v| v.to_str().ok()),
        Some("uncertain")
    );
}
