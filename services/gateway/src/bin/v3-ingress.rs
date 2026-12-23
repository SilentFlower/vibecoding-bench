//! 控制面内置入口代理二进制（`V3_ROLE=ingress`）：接管固定对外端口并在蓝绿切流时零中断转发。

use std::env;
use std::path::Path;

use claude_code_gateway::ingress::{IngressState, spawn_ingress_servers};
use tokio::net::TcpListener;
#[cfg(unix)]
use tokio::signal::unix::{SignalKind, signal};
use tracing::info;

#[tokio::main]
async fn main() {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "info".into()),
        )
        .init();

    let public_bind = env::var("V3_INGRESS_PUBLIC_BIND").unwrap_or_else(|_| "0.0.0.0:5674".into());
    let admin_bind = env::var("V3_INGRESS_ADMIN_BIND").unwrap_or_else(|_| "0.0.0.0:5675".into());
    let default_upstream = env::var("V3_INGRESS_DEFAULT_UPSTREAM")
        .unwrap_or_else(|_| "http://gateway-blue:5674".into());
    let upstream_file = env::var("V3_INGRESS_UPSTREAM_FILE").unwrap_or_else(|_| {
        let gate_dir =
            env::var("V3_UPDATE_GATE_DIR").unwrap_or_else(|_| "/run/v3-updates/gate".into());
        format!("{gate_dir}/ingress-upstream.json")
    });
    let internal_token = env::var("V3_INTERNAL_TOKEN").unwrap_or_default();
    let update_token = env::var("V3_INGRESS_UPDATE_TOKEN")
        .ok()
        .filter(|v| !v.is_empty())
        .or_else(|| {
            let dir = env::var("V3_UPDATE_SOCKET_DIR").ok()?;
            if dir.is_empty() {
                return None;
            }
            let raw = std::fs::read_to_string(Path::new(&dir).join("token")).ok()?;
            let trimmed = raw.trim().to_owned();
            (!trimmed.is_empty()).then_some(trimmed)
        });

    let initial_upstream =
        IngressState::load_initial_upstream(Path::new(&upstream_file), &default_upstream);
    let state = IngressState::new(initial_upstream.clone(), internal_token, update_token)
        .expect("初始化 v3-ingress 配置失败");

    let public_listener = TcpListener::bind(&public_bind)
        .await
        .expect("绑定 v3-ingress 公网端口失败");
    let admin_listener = TcpListener::bind(&admin_bind)
        .await
        .expect("绑定 v3-ingress 管理端口失败");
    let (pub_addr, adm_addr, shutdown) =
        spawn_ingress_servers(public_listener, admin_listener, state);
    info!(
        public = %pub_addr,
        admin = %adm_addr,
        upstream = %initial_upstream,
        "v3-ingress started"
    );

    #[cfg(unix)]
    {
        let mut sigterm = signal(SignalKind::terminate()).expect("register SIGTERM");
        tokio::select! {
            _ = sigterm.recv() => {}
            _ = tokio::signal::ctrl_c() => {}
        }
    }
    #[cfg(not(unix))]
    {
        let _ = tokio::signal::ctrl_c().await;
    }
    let _ = shutdown.send(true);
    info!("v3-ingress shutting down");
}
