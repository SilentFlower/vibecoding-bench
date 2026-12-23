//! 控制面内置零缓冲流式入口代理（`v3-ingress`）：
//! - 公网端口（默认 `:5674`，宿主机映射 `:18080`）：原生 `hyper 1.9` + `tokio` 流式转发 HTTP/1.1、长 SSE 与 WebSocket Upgrade，
//!   原样保留 `Host`/`Origin`/`Cookie`/`Last-Event-ID`/`X-V3-Event-Stream-Id` 与大请求体，不缓冲全量正文。
//! - 内部管理端口（默认 `:5675`，仅网桥内可达）：提供 `/_ingress/{status,hold,switch,abort-hold}`，
//!   在 `hold` 期间保持既有蓝组 SSE/WS 不断流并有界暂存新到达请求，切流后毫秒级唤醒转发至绿组。

use std::collections::HashMap;
use std::convert::Infallible;
use std::net::SocketAddr;
use std::path::Path;
use std::pin::Pin;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, RwLock};
use std::task::{Context, Poll};
use std::time::Duration;

use axum::body::Bytes;
use http_body::{Body as HttpBody, Frame, SizeHint};
use http_body_util::combinators::BoxBody;
use http_body_util::{BodyExt, Empty, Full};
use hyper::body::Incoming;
use hyper::header::{CONNECTION, CONTENT_TYPE, HOST, UPGRADE};
use hyper::server::conn::http1 as server_http1;
use hyper::service::service_fn;
use hyper::upgrade::Upgraded;
use hyper::{Method, Request, Response, StatusCode, Uri};
use hyper_util::rt::TokioIo;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use subtle::ConstantTimeEq;
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{Notify, Semaphore};
use tokio::time::{Instant, sleep, timeout};
use tracing::{info, warn};

const MAX_HELD_REQUESTS: usize = 512;
const DEFAULT_HOLD_TIMEOUT_MS: u64 = 5_000;
const MIN_HOLD_TIMEOUT_MS: u64 = 200;
const MAX_HOLD_TIMEOUT_MS: u64 = 30_000;
const MAX_ADMIN_BODY_BYTES: usize = 16 * 1024;
const UPSTREAM_CONNECT_TIMEOUT: Duration = Duration::from_secs(5);

type ProxyBody = BoxBody<Bytes, hyper::Error>;

/// 每个上游槽位的实时连接分桶计数。
#[derive(Default)]
struct UpstreamCounter {
    http_active: AtomicU64,
    sse_active: AtomicU64,
    ws_active: AtomicU64,
}

impl UpstreamCounter {
    fn snapshot(&self) -> UpstreamCounterSnapshot {
        UpstreamCounterSnapshot {
            http_active: self.http_active.load(Ordering::SeqCst),
            sse_active: self.sse_active.load(Ordering::SeqCst),
            ws_active: self.ws_active.load(Ordering::SeqCst),
        }
    }
}

/// 公开给管理接口的按上游分桶快照。
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub struct UpstreamCounterSnapshot {
    pub http_active: u64,
    pub sse_active: u64,
    pub ws_active: u64,
}

#[derive(Clone, Copy)]
enum CounterKind {
    Http,
    Sse,
    Ws,
}

struct ConnectionGuard {
    counter: Arc<UpstreamCounter>,
    kind: CounterKind,
}

impl ConnectionGuard {
    fn new(counter: Arc<UpstreamCounter>, kind: CounterKind) -> Self {
        match kind {
            CounterKind::Http => counter.http_active.fetch_add(1, Ordering::SeqCst),
            CounterKind::Sse => counter.sse_active.fetch_add(1, Ordering::SeqCst),
            CounterKind::Ws => counter.ws_active.fetch_add(1, Ordering::SeqCst),
        };
        Self { counter, kind }
    }
}

impl Drop for ConnectionGuard {
    fn drop(&mut self) {
        match self.kind {
            CounterKind::Http => self.counter.http_active.fetch_sub(1, Ordering::SeqCst),
            CounterKind::Sse => self.counter.sse_active.fetch_sub(1, Ordering::SeqCst),
            CounterKind::Ws => self.counter.ws_active.fetch_sub(1, Ordering::SeqCst),
        };
    }
}

/// 在流式响应体 EOF 或断连丢弃前持有对应上游连接计数。
struct GuardedIncomingBody {
    inner: Incoming,
    _guard: ConnectionGuard,
}

impl HttpBody for GuardedIncomingBody {
    type Data = Bytes;
    type Error = hyper::Error;

    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Self::Data>, Self::Error>>> {
        Pin::new(&mut self.inner).poll_frame(cx)
    }

    fn is_end_stream(&self) -> bool {
        self.inner.is_end_stream()
    }

    fn size_hint(&self) -> SizeHint {
        self.inner.size_hint()
    }
}

#[derive(Default)]
struct HoldState {
    active: bool,
    epoch: u64,
    deadline: Option<Instant>,
}

/// 入口代理共享状态：当前活跃上游、有界暂存门禁、上游连接计数与管理鉴权凭证。
pub struct IngressState {
    active_upstream: RwLock<String>,
    hold: Mutex<HoldState>,
    hold_notify: Notify,
    hold_semaphore: Arc<Semaphore>,
    hold_queued: AtomicU64,
    counters: Mutex<HashMap<String, Arc<UpstreamCounter>>>,
    internal_token: String,
    update_token: Option<String>,
}

impl IngressState {
    /// 创建入口代理状态。
    /// @param initial_upstream 初始上游 URL（如 `http://gateway-blue:5674`）。
    /// @param internal_token 管理口 Bearer 鉴权密钥（至少 32 字节）。
    /// @param update_token 可选额外 `X-V3-Update-Token` 校验值。
    /// @return 共享入口状态。
    pub fn new(
        initial_upstream: String,
        internal_token: String,
        update_token: Option<String>,
    ) -> Result<Arc<Self>, String> {
        let normalized = validate_upstream_url(&initial_upstream)?;
        let mut counters = HashMap::new();
        counters.insert(normalized.clone(), Arc::new(UpstreamCounter::default()));
        Ok(Arc::new(Self {
            active_upstream: RwLock::new(normalized),
            hold: Mutex::new(HoldState::default()),
            hold_notify: Notify::new(),
            hold_semaphore: Arc::new(Semaphore::new(MAX_HELD_REQUESTS)),
            hold_queued: AtomicU64::new(0),
            counters: Mutex::new(counters),
            internal_token,
            update_token,
        }))
    }

    /// 读取持久化的 `ingress-upstream.json`（若存在）确定启动初始活跃上游；缺失时回落默认上游。
    /// @param path 门禁目录中的 `ingress-upstream.json` 路径。@param default_upstream 默认上游 URL。
    /// @return 经校验的上游 URL。
    pub fn load_initial_upstream(path: &Path, default_upstream: &str) -> String {
        if let Ok(raw) = std::fs::read(path)
            && let Ok(doc) = serde_json::from_slice::<Value>(&raw)
            && let Some(url) = doc["active_gateway_url"].as_str()
            && let Ok(valid) = validate_upstream_url(url)
        {
            return valid;
        }
        validate_upstream_url(default_upstream).unwrap_or_else(|_| default_upstream.to_string())
    }

    /// 读取当前活跃上游 URL。@return 当前上游地址。
    pub fn active_upstream(&self) -> String {
        self.active_upstream.read().unwrap().clone()
    }

    fn counter_for(&self, upstream: &str) -> Arc<UpstreamCounter> {
        let mut map = self.counters.lock().unwrap();
        map.entry(upstream.to_owned())
            .or_insert_with(|| Arc::new(UpstreamCounter::default()))
            .clone()
    }

    /// 启动有界暂存：既有连接持续流动，新到达请求进入有界队列等待 `switch` / `abort-hold` 或自动超时放行。
    /// @param hold_timeout_ms 最长暂存毫秒数。@return 暂存状态摘要。
    pub fn start_hold(self: &Arc<Self>, hold_timeout_ms: u64) -> Value {
        let clamped = hold_timeout_ms.clamp(MIN_HOLD_TIMEOUT_MS, MAX_HOLD_TIMEOUT_MS);
        let deadline = Instant::now() + Duration::from_millis(clamped);
        let epoch = {
            let mut hold = self.hold.lock().unwrap();
            hold.active = true;
            hold.epoch = hold.epoch.wrapping_add(1);
            hold.deadline = Some(deadline);
            hold.epoch
        };
        let state = self.clone();
        tokio::spawn(async move {
            sleep(Duration::from_millis(clamped)).await;
            let mut hold = state.hold.lock().unwrap();
            if hold.active && hold.epoch == epoch {
                warn!(
                    hold_timeout_ms = clamped,
                    "v3-ingress 暂存窗口到期自动释放，新请求回归原上游"
                );
                hold.active = false;
                hold.deadline = None;
                drop(hold);
                state.hold_notify.notify_waiters();
            }
        });
        json!({
            "holding": true,
            "hold_timeout_ms": clamped,
            "active_upstream": self.active_upstream(),
        })
    }

    /// 原子切换活跃上游并立即唤醒全部暂存请求转发至新上游。
    /// @param upstream 新上游 URL。@return 切换回执。
    pub fn switch_upstream(&self, upstream: &str) -> Result<Value, String> {
        let normalized = validate_upstream_url(upstream)?;
        let _ = self.counter_for(&normalized);
        let previous = {
            let mut active = self.active_upstream.write().unwrap();
            std::mem::replace(&mut *active, normalized.clone())
        };
        {
            let mut hold = self.hold.lock().unwrap();
            hold.active = false;
            hold.epoch = hold.epoch.wrapping_add(1);
            hold.deadline = None;
        }
        self.hold_notify.notify_waiters();
        info!(previous = %previous, active = %normalized, "v3-ingress 已完成无损切流");
        Ok(json!({
            "switched": true,
            "previous_upstream": previous,
            "active_upstream": normalized,
        }))
    }

    /// 取消暂存门禁但不改变活跃上游，立即唤醒全部暂存请求回归原蓝组。
    /// @return 取消回执。
    pub fn abort_hold(&self) -> Value {
        {
            let mut hold = self.hold.lock().unwrap();
            hold.active = false;
            hold.epoch = hold.epoch.wrapping_add(1);
            hold.deadline = None;
        }
        self.hold_notify.notify_waiters();
        json!({
            "holding": false,
            "active_upstream": self.active_upstream(),
        })
    }

    /// 查询入口代理实时状态（当前上游、是否暂存、暂存队列数、按上游分桶活跃连接数）。
    /// @return JSON 状态对象。
    pub fn status(&self) -> Value {
        let holding = self.hold.lock().unwrap().active;
        let upstreams: HashMap<String, UpstreamCounterSnapshot> = self
            .counters
            .lock()
            .unwrap()
            .iter()
            .map(|(k, v)| (k.clone(), v.snapshot()))
            .collect();
        json!({
            "active_upstream": self.active_upstream(),
            "holding": holding,
            "hold_queued": self.hold_queued.load(Ordering::SeqCst),
            "upstreams": upstreams,
        })
    }

    async fn wait_if_holding(&self) -> Result<(), StatusCode> {
        // 先检查再获取有界等待许可，常态（非暂存）零异步开销、零信号量争用。
        if !self.hold.lock().unwrap().active {
            return Ok(());
        }
        let Ok(_permit) = self.hold_semaphore.clone().try_acquire_owned() else {
            return Err(StatusCode::SERVICE_UNAVAILABLE);
        };
        self.hold_queued.fetch_add(1, Ordering::SeqCst);
        let _dec = scopeguard::guard((), |_| {
            self.hold_queued.fetch_sub(1, Ordering::SeqCst);
        });
        loop {
            let notified = self.hold_notify.notified();
            tokio::pin!(notified);
            notified.as_mut().enable();
            let deadline = {
                let hold = self.hold.lock().unwrap();
                if !hold.active {
                    return Ok(());
                }
                hold.deadline
            };
            if let Some(until) = deadline {
                let remaining = until.saturating_duration_since(Instant::now());
                if remaining.is_zero() {
                    return Ok(());
                }
                let _ = timeout(remaining, notified).await;
            } else {
                notified.await;
            }
        }
    }

    fn authenticate_admin(&self, headers: &hyper::HeaderMap) -> bool {
        if self.internal_token.len() < 32 {
            return false;
        }
        let supplied = headers
            .get(hyper::header::AUTHORIZATION)
            .and_then(|v| v.to_str().ok())
            .and_then(|v| v.strip_prefix("Bearer "))
            .unwrap_or_default();
        if !bool::from(supplied.as_bytes().ct_eq(self.internal_token.as_bytes())) {
            return false;
        }
        if let Some(expected_update) = &self.update_token {
            let got = headers
                .get("x-v3-update-token")
                .and_then(|v| v.to_str().ok())
                .unwrap_or_default();
            if !bool::from(got.as_bytes().ct_eq(expected_update.as_bytes())) {
                return false;
            }
        }
        true
    }
}

/// 校验上游 URL 格式（仅允许明确主机与端口的 `http://host:port`）。
/// @param raw 原始上游 URL。@return 规范化无尾斜杠 URL。
pub fn validate_upstream_url(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim().trim_end_matches('/');
    let uri: Uri = trimmed
        .parse()
        .map_err(|_| "上游地址格式无效".to_string())?;
    if uri.scheme_str() != Some("http") {
        return Err("内部上游仅支持 http 协议".into());
    }
    let Some(host) = uri.host() else {
        return Err("上游缺少主机名".into());
    };
    let port = uri.port_u16().ok_or_else(|| "上游缺少端口号".to_string())?;
    if uri.path() != "/" && !uri.path().is_empty() || uri.query().is_some() {
        return Err("上游地址不能包含路径或查询参数".into());
    }
    Ok(format!("http://{host}:{port}"))
}

fn upstream_authority(upstream: &str) -> Result<String, String> {
    let uri: Uri = upstream
        .parse()
        .map_err(|_| "无效上游地址".to_string())?;
    let host = uri.host().ok_or_else(|| "无效上游主机".to_string())?;
    let port = uri.port_u16().ok_or_else(|| "无效上游端口".to_string())?;
    Ok(format!("{host}:{port}"))
}

fn is_websocket_upgrade(headers: &hyper::HeaderMap) -> bool {
    headers
        .get(UPGRADE)
        .and_then(|v| v.to_str().ok())
        .is_some_and(|v| v.eq_ignore_ascii_case("websocket"))
}

fn is_sse_response(headers: &hyper::HeaderMap) -> bool {
    headers
        .get(CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .is_some_and(|v| v.to_ascii_lowercase().starts_with("text/event-stream"))
}

fn json_response(status: StatusCode, body: Value) -> Response<ProxyBody> {
    let raw = serde_json::to_vec(&body).unwrap_or_else(|_| b"{}".to_vec());
    Response::builder()
        .status(status)
        .header(CONTENT_TYPE, "application/json")
        .body(Full::new(Bytes::from(raw)).map_err(|e| match e {}).boxed())
        .unwrap()
}

fn empty_response(status: StatusCode) -> Response<ProxyBody> {
    Response::builder()
        .status(status)
        .body(Empty::<Bytes>::new().map_err(|e| match e {}).boxed())
        .unwrap()
}

/// 公网端口代理处理器：支持零缓冲流式透传、SSE 持续计数及 WebSocket 双向隧道升级。
async fn handle_public(
    state: Arc<IngressState>,
    mut req: Request<Incoming>,
) -> Result<Response<ProxyBody>, Infallible> {
    if let Err(status) = state.wait_if_holding().await {
        return Ok(json_response(
            status,
            json!({"error": "ingress hold queue full"}),
        ));
    }

    let upstream = state.active_upstream();
    let Ok(addr) = upstream_authority(&upstream) else {
        return Ok(json_response(
            StatusCode::BAD_GATEWAY,
            json!({"error": "invalid upstream configuration"}),
        ));
    };
    let counter = state.counter_for(&upstream);
    let wants_upgrade = is_websocket_upgrade(req.headers());

    // 若缺少 Host 头则补齐上游 authority；存在时原样保留调用方 Host/Origin/Cookie/Last-Event-ID。
    if !req.headers().contains_key(HOST)
        && let Ok(val) = hyper::header::HeaderValue::from_str(&addr)
    {
        req.headers_mut().insert(HOST, val);
    }

    let stream = match timeout(UPSTREAM_CONNECT_TIMEOUT, TcpStream::connect(&addr)).await {
        Ok(Ok(stream)) => {
            let _ = stream.set_nodelay(true);
            stream
        }
        _ => {
            return Ok(json_response(
                StatusCode::BAD_GATEWAY,
                json!({"error": "upstream unavailable"}),
            ));
        }
    };

    let (mut sender, conn) = match hyper::client::conn::http1::Builder::new()
        .preserve_header_case(true)
        .title_case_headers(false)
        .handshake(TokioIo::new(stream))
        .await
    {
        Ok(pair) => pair,
        Err(_) => {
            return Ok(json_response(
                StatusCode::BAD_GATEWAY,
                json!({"error": "upstream handshake failed"}),
            ));
        }
    };
    tokio::spawn(async move {
        if let Err(err) = conn.with_upgrades().await {
            tracing::debug!(error = %err, "v3-ingress upstream connection closed");
        }
    });

    if wants_upgrade {
        // WebSocket 升级：剥离 client_upgrade 供 101 响应后建立双向零拷贝隧道，持 ws_active 守卫至断开。
        let client_upgrade = hyper::upgrade::on(&mut req);
        let (parts, body) = req.into_parts();
        let mut up_req = Request::from_parts(parts, body);
        // 确保请求 URI 仅保留相对 path+query，避免部分 HTTP/1.1 服务端拒绝绝对 URI。
        if let Some(pq) = up_req.uri().path_and_query().cloned() {
            *up_req.uri_mut() = Uri::from(pq);
        }
        let mut up_resp = match sender.send_request(up_req).await {
            Ok(resp) => resp,
            Err(_) => {
                return Ok(json_response(
                    StatusCode::BAD_GATEWAY,
                    json!({"error": "upstream websocket request failed"}),
                ));
            }
        };
        if up_resp.status() == StatusCode::SWITCHING_PROTOCOLS {
            let ws_guard = ConnectionGuard::new(counter, CounterKind::Ws);
            let upstream_upgrade = hyper::upgrade::on(&mut up_resp);
            tokio::spawn(async move {
                let _guard = ws_guard;
                let Ok((client_io, upstream_io)) =
                    tokio::try_join!(client_upgrade, upstream_upgrade)
                else {
                    return;
                };
                let mut c = TokioIo::new(client_io);
                let mut u = TokioIo::new(upstream_io);
                let _ = tokio::io::copy_bidirectional(&mut c, &mut u).await;
            });
            let (parts, _body) = up_resp.into_parts();
            let mut resp = Response::from_parts(parts, Empty::<Bytes>::new().map_err(|e| match e {}).boxed());
            if !resp.headers().contains_key(CONNECTION) {
                resp.headers_mut()
                    .insert(CONNECTION, hyper::header::HeaderValue::from_static("upgrade"));
            }
            return Ok(resp);
        }
        let guard = ConnectionGuard::new(counter, CounterKind::Http);
        let (parts, body) = up_resp.into_parts();
        let wrapped = GuardedIncomingBody {
            inner: body,
            _guard: guard,
        };
        return Ok(Response::from_parts(parts, wrapped.boxed()));
    }

    // 普通 HTTP 与长 SSE 零缓冲流式转发。
    if let Some(pq) = req.uri().path_and_query().cloned() {
        *req.uri_mut() = Uri::from(pq);
    }
    let up_resp = match sender.send_request(req).await {
        Ok(resp) => resp,
        Err(_) => {
            return Ok(json_response(
                StatusCode::BAD_GATEWAY,
                json!({"error": "upstream request failed"}),
            ));
        }
    };
    let kind = if is_sse_response(up_resp.headers()) {
        CounterKind::Sse
    } else {
        CounterKind::Http
    };
    let guard = ConnectionGuard::new(counter, kind);
    let (parts, body) = up_resp.into_parts();
    let wrapped = GuardedIncomingBody {
        inner: body,
        _guard: guard,
    };
    Ok(Response::from_parts(parts, wrapped.boxed()))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct HoldRequest {
    #[serde(default)]
    hold_timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SwitchRequest {
    upstream: String,
}

async fn read_admin_json<T: for<'de> Deserialize<'de>>(
    body: Incoming,
) -> Result<T, (StatusCode, Value)> {
    let mut collected = Vec::new();
    let mut stream = body;
    while let Some(frame) = stream.frame().await {
        let frame = frame.map_err(|_| {
            (
                StatusCode::BAD_REQUEST,
                json!({"error": "failed to read admin request body"}),
            )
        })?;
        if let Ok(data) = frame.into_data() {
            if collected.len() + data.len() > MAX_ADMIN_BODY_BYTES {
                return Err((
                    StatusCode::PAYLOAD_TOO_LARGE,
                    json!({"error": "admin body too large"}),
                ));
            }
            collected.extend_from_slice(&data);
        }
    }
    if collected.is_empty() {
        collected.extend_from_slice(b"{}");
    }
    serde_json::from_slice(&collected).map_err(|_| {
        (
            StatusCode::BAD_REQUEST,
            json!({"error": "invalid admin json payload"}),
        )
    })
}

/// 内部管理端口处理器：提供 `/_ingress/{status,hold,switch,abort-hold}`。
async fn handle_admin(
    state: Arc<IngressState>,
    req: Request<Incoming>,
) -> Result<Response<ProxyBody>, Infallible> {
    if !state.authenticate_admin(req.headers()) {
        return Ok(json_response(
            StatusCode::UNAUTHORIZED,
            json!({"error": "unauthorized"}),
        ));
    }
    let method = req.method().clone();
    let path = req.uri().path().to_owned();
    let response = match (method, path.as_str()) {
        (Method::GET, "/_ingress/status") => json_response(StatusCode::OK, state.status()),
        (Method::POST, "/_ingress/hold") => match read_admin_json::<HoldRequest>(req.into_body()).await {
            Ok(input) => json_response(
                StatusCode::OK,
                state.start_hold(input.hold_timeout_ms.unwrap_or(DEFAULT_HOLD_TIMEOUT_MS)),
            ),
            Err((code, val)) => json_response(code, val),
        },
        (Method::POST, "/_ingress/switch") => match read_admin_json::<SwitchRequest>(req.into_body()).await {
            Ok(input) => match state.switch_upstream(&input.upstream) {
                Ok(val) => json_response(StatusCode::OK, val),
                Err(msg) => json_response(StatusCode::BAD_REQUEST, json!({"error": msg})),
            },
            Err((code, val)) => json_response(code, val),
        },
        (Method::POST, "/_ingress/abort-hold") => json_response(StatusCode::OK, state.abort_hold()),
        _ => empty_response(StatusCode::NOT_FOUND),
    };
    Ok(response)
}

/// 启动单个 `hyper 1.9` HTTP/1.1 接受循环（支持连接升级）。
async fn serve_listener(
    listener: TcpListener,
    state: Arc<IngressState>,
    is_admin: bool,
    mut shutdown: tokio::sync::watch::Receiver<bool>,
) {
    loop {
        tokio::select! {
            biased;
            _ = shutdown.changed() => {
                if *shutdown.borrow() {
                    break;
                }
            }
            accepted = listener.accept() => {
                let Ok((stream, _peer)) = accepted else {
                    continue;
                };
                let _ = stream.set_nodelay(true);
                let state = state.clone();
                tokio::spawn(async move {
                    let io = TokioIo::new(stream);
                    let service = service_fn(move |req| {
                        let st = state.clone();
                        async move {
                            if is_admin {
                                handle_admin(st, req).await
                            } else {
                                handle_public(st, req).await
                            }
                        }
                    });
                    let conn = server_http1::Builder::new()
                        .preserve_header_case(true)
                        .title_case_headers(false)
                        .serve_connection(io, service)
                        .with_upgrades();
                    let _ = conn.await;
                });
            }
        }
    }
}

/// 同时启动公网代理监听与内部管理监听，返回实际绑定地址与关停信号发送端。
/// @param public_listener 公网端口监听器。@param admin_listener 内部管理端口监听器。
/// @param state 共享入口状态。@return `(公网地址, 管理地址, 关停触发器)`。
pub fn spawn_ingress_servers(
    public_listener: TcpListener,
    admin_listener: TcpListener,
    state: Arc<IngressState>,
) -> (SocketAddr, SocketAddr, tokio::sync::watch::Sender<bool>) {
    let public_addr = public_listener.local_addr().unwrap();
    let admin_addr = admin_listener.local_addr().unwrap();
    let (tx, rx_pub) = tokio::sync::watch::channel(false);
    let rx_adm = tx.subscribe();
    tokio::spawn(serve_listener(public_listener, state.clone(), false, rx_pub));
    tokio::spawn(serve_listener(admin_listener, state, true, rx_adm));
    (public_addr, admin_addr, tx)
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::Router;
    use axum::extract::ws::{Message, WebSocketUpgrade};
    use axum::http::HeaderMap;
    use axum::response::IntoResponse;
    use axum::routing::{get, post};
    use futures_util::{SinkExt, StreamExt};
    use tokio_stream::wrappers::UnboundedReceiverStream;
    use tokio_tungstenite::connect_async;

    /// 实测 `v3-ingress` 真实 loopback 全场景：
    /// 1) 长 SSE 与 WebSocket 跨 `hold -> switch` 不断流；
    /// 2) `hold` 期间新请求进入暂存队列，`switch` 后 0 个 503 落地绿组；
    /// 3) `hold_timeout` 到期自动释放回蓝组防死锁；
    /// 4) 原样透传 `Host`/`Origin`/`Last-Event-ID` 与 16 MiB+ 大请求体。@return 无。
    #[tokio::test]
    async fn ingress_preserves_sse_ws_holds_and_switches_zero_503_and_streams_16mib() {
        let (sse_tx, sse_rx) = tokio::sync::mpsc::unbounded_channel::<Result<Bytes, std::io::Error>>();
        let sse_rx = Arc::new(tokio::sync::Mutex::new(Some(sse_rx)));

        // 蓝组上游：支持长 SSE、WebSocket 回显、标头回显与大载荷计长。
        let blue_sse_rx = sse_rx.clone();
        let blue_app = Router::new()
            .route(
                "/echo",
                post(|headers: HeaderMap, body: Bytes| async move {
                    axum::Json(json!({
                        "slot": "blue",
                        "host": headers.get("host").and_then(|v| v.to_str().ok()),
                        "origin": headers.get("origin").and_then(|v| v.to_str().ok()),
                        "last_event_id": headers.get("last-event-id").and_then(|v| v.to_str().ok()),
                        "body_len": body.len(),
                    }))
                }),
            )
            .route(
                "/sse",
                get(move || {
                    let rx_holder = blue_sse_rx.clone();
                    async move {
                        let rx = rx_holder.lock().await.take().unwrap();
                        let stream = UnboundedReceiverStream::new(rx);
                        axum::response::Response::builder()
                            .status(200)
                            .header("content-type", "text/event-stream")
                            .body(axum::body::Body::from_stream(stream))
                            .unwrap()
                    }
                }),
            )
            .route(
                "/ws",
                get(|ws: WebSocketUpgrade| async move {
                    ws.on_upgrade(|mut socket| async move {
                        while let Some(Ok(msg)) = socket.next().await {
                            if let Message::Text(text) = msg {
                                let _ = socket.send(Message::Text(format!("blue:{text}"))).await;
                            }
                        }
                    })
                    .into_response()
                }),
            )
            .layer(axum::extract::DefaultBodyLimit::max(32 * 1024 * 1024));

        // 绿组上游：标识 slot="green"。
        let green_app = Router::new().route(
            "/echo",
            post(|headers: HeaderMap, body: Bytes| async move {
                axum::Json(json!({
                    "slot": "green",
                    "host": headers.get("host").and_then(|v| v.to_str().ok()),
                    "origin": headers.get("origin").and_then(|v| v.to_str().ok()),
                    "last_event_id": headers.get("last-event-id").and_then(|v| v.to_str().ok()),
                    "body_len": body.len(),
                }))
            }),
        );

        let blue_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let blue_addr = blue_listener.local_addr().unwrap();
        let blue_srv = tokio::spawn(async move { axum::serve(blue_listener, blue_app).await.unwrap() });

        let green_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let green_addr = green_listener.local_addr().unwrap();
        let green_srv = tokio::spawn(async move { axum::serve(green_listener, green_app).await.unwrap() });

        let token = "t".repeat(40);
        let state = IngressState::new(
            format!("http://{blue_addr}"),
            token.clone(),
            None,
        )
        .unwrap();
        let pub_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let adm_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let (pub_addr, adm_addr, shutdown) =
            spawn_ingress_servers(pub_listener, adm_listener, state.clone());

        let client = reqwest::Client::builder().no_proxy().build().unwrap();

        // 1. 核对标头原样透传与 16 MiB+ 大请求体零截断流式转发。
        let payload_16m = vec![b'A'; 16 * 1024 * 1024 + 1024];
        let echo_resp = client
            .post(format!("http://{pub_addr}/echo"))
            .header("host", "custom.flower.local:18080")
            .header("origin", "https://console.flower.local")
            .header("last-event-id", "evt-42")
            .body(payload_16m.clone())
            .send()
            .await
            .unwrap();
        assert_eq!(echo_resp.status(), 200);
        let echo_json: Value = echo_resp.json().await.unwrap();
        assert_eq!(echo_json["slot"], "blue");
        assert_eq!(echo_json["host"], "custom.flower.local:18080");
        assert_eq!(echo_json["origin"], "https://console.flower.local");
        assert_eq!(echo_json["last_event_id"], "evt-42");
        assert_eq!(echo_json["body_len"], payload_16m.len());

        // 2. 开启长 SSE 与 WebSocket 连接落在蓝组。
        sse_tx.send(Ok(Bytes::from_static(b"data: before-switch\n\n"))).unwrap();
        let mut sse_resp = client
            .get(format!("http://{pub_addr}/sse"))
            .send()
            .await
            .unwrap();
        assert_eq!(sse_resp.status(), 200);
        let first_sse = sse_resp.chunk().await.unwrap().unwrap();
        assert_eq!(&first_sse[..], b"data: before-switch\n\n");

        let (mut ws_stream, _) = connect_async(format!("ws://{pub_addr}/ws")).await.unwrap();
        ws_stream.send(tokio_tungstenite::tungstenite::Message::Text("ping1".into())).await.unwrap();
        let ws_reply1 = ws_stream.next().await.unwrap().unwrap().into_text().unwrap();
        assert_eq!(ws_reply1, "blue:ping1");

        // 核对 /_ingress/status 准确报告蓝组 sse_active=1, ws_active=1。
        let status_resp: Value = client
            .get(format!("http://{adm_addr}/_ingress/status"))
            .header("authorization", format!("Bearer {token}"))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(status_resp["upstreams"][format!("http://{blue_addr}")]["sse_active"], 1);
        assert_eq!(status_resp["upstreams"][format!("http://{blue_addr}")]["ws_active"], 1);

        // 3. 发起 /_ingress/hold，并发打入新请求进入暂存，随后 /_ingress/switch 切流绿组：新请求 0 报错落地绿组！
        let hold_resp = client
            .post(format!("http://{adm_addr}/_ingress/hold"))
            .header("authorization", format!("Bearer {token}"))
            .json(&json!({"hold_timeout_ms": 5000}))
            .send()
            .await
            .unwrap();
        assert_eq!(hold_resp.status(), 200);

        let held_client = client.clone();
        let held_req = tokio::spawn(async move {
            held_client
                .post(format!("http://{pub_addr}/echo"))
                .body("during-hold")
                .send()
                .await
                .unwrap()
                .json::<Value>()
                .await
                .unwrap()
        });
        sleep(Duration::from_millis(60)).await;
        assert!(!held_req.is_finished(), "暂存期间新请求应排队等待而非提前失败");

        let switch_resp = client
            .post(format!("http://{adm_addr}/_ingress/switch"))
            .header("authorization", format!("Bearer {token}"))
            .json(&json!({"upstream": format!("http://{green_addr}")}))
            .send()
            .await
            .unwrap();
        assert_eq!(switch_resp.status(), 200);

        let held_json = timeout(Duration::from_secs(3), held_req).await.unwrap().unwrap();
        assert_eq!(held_json["slot"], "green", "切流唤醒后暂存请求必须 0 报错命中绿组");

        // 4. 验证切流后原蓝组长 SSE 与 WebSocket 均保持不断流！
        sse_tx.send(Ok(Bytes::from_static(b"data: after-switch\n\n"))).unwrap();
        drop(sse_tx);
        let second_sse = sse_resp.chunk().await.unwrap().unwrap();
        assert_eq!(&second_sse[..], b"data: after-switch\n\n");

        ws_stream.send(tokio_tungstenite::tungstenite::Message::Text("ping2".into())).await.unwrap();
        let ws_reply2 = ws_stream.next().await.unwrap().unwrap().into_text().unwrap();
        assert_eq!(ws_reply2, "blue:ping2");
        let _ = ws_stream.close(None).await;

        // 5. 验证 hold_timeout 到期后自动释放防死锁。
        let _ = client
            .post(format!("http://{adm_addr}/_ingress/hold"))
            .header("authorization", format!("Bearer {token}"))
            .json(&json!({"hold_timeout_ms": 250}))
            .send()
            .await
            .unwrap();
        let auto_resp: Value = client
            .post(format!("http://{pub_addr}/echo"))
            .body("after-timeout")
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(auto_resp["slot"], "green");

        let _ = shutdown.send(true);
        blue_srv.abort();
        green_srv.abort();
    }
}
