//! 一个真实 V2 工具续轮只读一次发送器响应，重连从相同的公开响应开头读取。

use std::collections::HashMap;
use std::future::{Future, pending};
use std::io;
use std::mem::size_of;
use std::pin::Pin;
use std::sync::atomic::Ordering;
use std::sync::{Arc, Mutex, Weak};
use std::time::Duration;

use axum::body::{Body, Bytes};
use axum::http::{HeaderMap, StatusCode};
use axum::response::Response;
use futures_util::{StreamExt, stream};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use tokio::sync::{OwnedSemaphorePermit, Semaphore, mpsc, watch};
use tokio::time::{Instant, sleep_until};

use super::diagnostics;
use super::request_session::{hash_json, hash_json_object};
use super::runtime_transport::{
    TuiBodyPolicy, has_tui_billing_marker, tui_agent_header, tui_cli_format, tui_model_headers,
};
use super::system_update::{InferenceCutover, UpdateActivity};
use super::tui_backend::TUI_V2;
use super::tui_native_drain::{Delivery, NATIVE_FORK_BINDING};
use super::usage::ReconnectUsage;
use crate::error::AppError;

// 现场首次重试约 6 秒，同包后续重试在 8 秒内。此期限从最后一位有效读者离开时起算。
const GRACE: Duration = Duration::from_secs(10);
// 与 AGY 续轮缓存相同的进程级预算。预算不足时正常连接仍逐块传输。
const CACHE_BYTES: usize = 64 * 1024 * 1024;
type Key = [u8; 32];
type Chunk = Result<Bytes, &'static str>;

/// 计算一次工具结果生成的完整比较身份。@param principal 入口令牌。@param session 原会话。
/// @param body 原消息。@param headers 入站头。@param native 原生格式。@param policy 正文策略。
/// @param query 公开查询参数。@return 只用于本服务的索引摘要。
pub(super) fn key(
    principal: i64,
    session: Option<&str>,
    body: &Value,
    headers: &HeaderMap,
    native: bool,
    policy: TuiBodyPolicy,
    query: &str,
) -> Result<Key, AppError> {
    let mut hash = Sha256::new();
    let formats: Vec<_> = headers
        .get_all("accept-encoding")
        .iter()
        .map(|v| v.as_bytes())
        .collect();
    let agent = if native {
        tui_agent_header(headers)?
    } else {
        None
    };
    hash_json(
        &mut hash,
        &json!([
            principal,
            session,
            native,
            policy,
            query,
            formats,
            if native {
                tui_cli_format(headers)
            } else {
                None
            },
            agent,
            tui_model_headers(headers, true)?
        ]),
        false,
    );
    if !native
        && !has_tui_billing_marker(body)
        && let Some(fields) = body.as_object()
        && let Some(tools) = fields.get("tools").and_then(Value::as_array)
    {
        let default_choice = !tools.is_empty()
            && fields.get("tool_choice").is_some_and(|choice| {
                *choice == json!({"type": "auto"})
                    || *choice == json!({"type": "auto", "disable_parallel_tool_use": false})
            });
        // 普通工具的默认选择与类型只在响应索引归一，保持发往发送器的原正文。
        hash_json_object(
            &mut hash,
            fields
                .iter()
                .filter(|(key, _)| *key != "tools" && !(default_choice && *key == "tool_choice")),
            false,
        );
        hash.update(b"[");
        for tool in tools {
            hash_receipt_tool(&mut hash, tool);
        }
        hash.update(b"]");
    } else {
        hash_json(&mut hash, body, false);
    }
    Ok(hash.finalize().into())
}

fn hash_receipt_tool(hash: &mut Sha256, tool: &Value) {
    if let Some(fields) = tool.as_object()
        && tool["type"] == "custom"
        && fields.keys().all(|key| {
            matches!(
                key.as_str(),
                "type" | "name" | "input_schema" | "description"
            )
        })
        && tool["name"].as_str().is_some_and(|name| {
            !name.is_empty()
                && name
                    .bytes()
                    .all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, b'_' | b'-'))
        })
        && tool["input_schema"].is_object()
        && fields.get("description").is_none_or(Value::is_string)
    {
        hash_json_object(hash, fields.iter().filter(|(key, _)| *key != "type"), false);
    } else {
        hash_json(hash, tool, false);
    }
}

#[derive(Clone)]
pub(super) struct Reconnects {
    entries: Arc<Mutex<HashMap<Key, Arc<Reply>>>>,
    budget: Arc<Semaphore>,
}

impl Default for Reconnects {
    fn default() -> Self {
        Self {
            entries: Default::default(),
            budget: Arc::new(Semaphore::new(CACHE_BYTES)),
        }
    }
}

struct Saved {
    bytes: Bytes,
    _permit: OwnedSemaphorePermit,
}

#[derive(Default)]
struct Output {
    original: Option<Interest>,
    status: Option<StatusCode>,
    headers: Option<HeaderMap>,
    prefix: Vec<Saved>,
    delivery: Option<Arc<Delivery>>,
    failed: bool,
    prepare_error: Option<AppError>,
    readers: Vec<mpsc::Sender<Chunk>>,
    overflow: bool,
    complete: bool,
    disconnected: bool,
}

struct ReplyRoute {
    account: i64,
    binding: String,
    handoff: bool,
}

pub(super) struct Reply {
    route: Mutex<ReplyRoute>,
    live_only: bool,
    output: Mutex<Output>,
    changed: watch::Sender<()>,
    readers: watch::Sender<Readers>,
}

pub(super) enum Reservation {
    First(Writer),
    Existing(Arc<Reply>),
}

pub(super) struct Writer {
    index: Reconnects,
    key: Key,
    reply: Arc<Reply>,
}

impl Reconnects {
    /// 在调度前定位原账号和后端，随后仍须经过本次访问过滤及绑定核对。
    /// @param key 请求摘要。@return 原账号和生效后端。
    pub(super) fn route(&self, key: &Key) -> Option<(i64, &'static str)> {
        self.entries.lock().unwrap().get(key).map(|reply| {
            let route = reply.route.lock().unwrap();
            let backend = if route.binding == NATIVE_FORK_BINDING {
                NATIVE_FORK_BINDING
            } else {
                TUI_V2
            };
            (route.account, backend)
        })
    }

    /// 查询同请求的已有交付。@param key 已认证请求摘要。@return 本次重读目标。
    pub(super) fn existing(&self, key: &Key) -> Option<Arc<Reply>> {
        self.entries.lock().unwrap().get(key).cloned()
    }

    /// 只撤下已经交付工具调用的这一代回复，现有读者继续持有原回复。
    /// @param key 原请求摘要。@param reply 本次读取的回复。@return 无。
    pub(super) fn forget(&self, key: &Key, reply: &Arc<Reply>) {
        let mut entries = self.entries.lock().unwrap();
        if entries
            .get(key)
            .is_some_and(|entry| Arc::ptr_eq(entry, reply))
        {
            entries.remove(key);
        }
    }

    /// 注册唯一读模型方。@param key 请求摘要。@param account 已授权账号。@param binding 当前绑定。
    /// @return 新的写者或已存在的同轮响应。
    pub(super) fn reserve(
        &self,
        key: Key,
        account: i64,
        binding: &str,
    ) -> Result<Reservation, AppError> {
        self.reserve_reply(key, account, binding, false)
    }

    /// 为 V1 接手的 V2 独立生成共用重连索引。
    /// @param key 请求摘要。@param account 已授权的 V1 账号。@return 第一个写者或原响应。
    pub(super) fn reserve_native_fork(
        &self,
        key: Key,
        account: i64,
    ) -> Result<Reservation, AppError> {
        self.reserve_reply(key, account, NATIVE_FORK_BINDING, false)
    }

    /// 只共享进行中的真实权限判定。@param identity 已核验请求摘要。@param account 账号。@param binding 发送器绑定。
    /// @param raw 入站原文。@param policy 本账号系统指令策略。@return 本次判定的写者或已登记订阅。
    pub(super) fn reserve_classifier(
        &self,
        identity: Key,
        account: i64,
        binding: &str,
        raw: &[u8],
        policy: &str,
    ) -> Result<Reservation, AppError> {
        let mut hash = Sha256::new();
        hash_json(&mut hash, &json!(["tui-permission", identity, account, binding, policy]), false);
        hash.update(raw);
        self.reserve_reply(hash.finalize().into(), account, binding, true)
    }

    fn reserve_reply(
        &self,
        key: Key,
        account: i64,
        binding: &str,
        live_only: bool,
    ) -> Result<Reservation, AppError> {
        let mut entries = self.entries.lock().unwrap();
        if let Some(entry) = entries.get(&key) {
            let route = entry.route.lock().unwrap();
            if !route.handoff && (route.account != account || route.binding != binding) {
                return Err(AppError::BadRequest("原工具轮的账号绑定已变化".into()));
            }
            return Ok(Reservation::Existing(entry.clone()));
        }
        // 初次请求在等待响应头时也是有效读者，发布响应时把同一个凭证交给正文。
        let readers = watch::channel(Readers {
            active: 1,
            deadline: None,
        })
        .0;
        let reply = Arc::new(Reply {
            route: Mutex::new(ReplyRoute {
                account,
                binding: binding.to_owned(),
                handoff: false,
            }),
            live_only,
            output: Mutex::new(Output {
                original: Some(Interest(readers.clone(), if live_only { Duration::ZERO } else { GRACE })),
                ..Output::default()
            }),
            changed: watch::channel(()).0,
            readers,
        });
        entries.insert(key, reply.clone());
        Ok(Reservation::First(Writer {
            index: self.clone(),
            key,
            reply,
        }))
    }
}

#[derive(Clone)]
pub(super) struct BeforeHeaders {
    submitted: Arc<Mutex<Option<PendingSubmission>>>,
    state: watch::Sender<HeaderWait>,
}

struct PendingSubmission {
    reply: Weak<Reply>,
    key: Key,
    delivery: Option<Arc<Delivery>>,
    trace: Option<diagnostics::TraceContext>,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum HeaderWait {
    Waiting,
    Expired,
    Detached,
}

impl Default for BeforeHeaders {
    fn default() -> Self {
        Self {
            submitted: Default::default(),
            state: watch::channel(HeaderWait::Waiting).0,
        }
    }
}

struct PendingHeaders {
    operation: Option<Pin<Box<dyn Future<Output = Response> + Send>>>,
    owner: BeforeHeaders,
    cutover: Option<InferenceCutover>,
}

#[derive(Clone, Copy)]
struct Readers {
    active: usize,
    deadline: Option<Instant>,
}

async fn no_readers(mut readers: watch::Receiver<Readers>) {
    loop {
        let deadline = {
            let current = readers.borrow_and_update();
            if current
                .deadline
                .is_some_and(|deadline| Instant::now() >= deadline)
            {
                return;
            }
            current.deadline
        };
        if let Some(deadline) = deadline {
            tokio::select! {
                _ = sleep_until(deadline) => {},
                changed = readers.changed() => if changed.is_err() { return; },
            }
        } else if readers.changed().await.is_err() {
            return;
        }
    }
}

impl BeforeHeaders {
    /// 在实际提交边界登记可接回的唯一生成。@param writer 本轮写者。@param delivery 数据库步骤。
    pub(super) fn submitted(&self, writer: &Writer, delivery: &Arc<Delivery>) {
        *self.submitted.lock().unwrap() = Some(PendingSubmission {
            reply: Arc::downgrade(&writer.reply),
            key: writer.key,
            delivery: Some(delivery.clone()),
            trace: diagnostics::current_trace(),
        });
    }

    /// 原请求断开时由尚在等待的同次判定订阅者继续持有准备和响应。@param writer 判定写者。@return 无。
    pub(super) fn classifier_started(&self, writer: &Writer) {
        *self.submitted.lock().unwrap() = Some(PendingSubmission {
            reply: Arc::downgrade(&writer.reply),
            key: writer.key,
            delivery: None,
            trace: diagnostics::current_trace(),
        });
    }

    /// 公共等待已到期时，等原读者离开，再收取同一个私有响应。@return 无。
    pub(super) async fn public_timeout(&self) {
        let mut state = self.state.subscribe();
        self.state.send_if_modified(|state| {
            if *state != HeaderWait::Waiting {
                return false;
            }
            *state = HeaderWait::Expired;
            true
        });
        let _ = state.wait_for(|state| *state == HeaderWait::Detached).await;
    }

    /// 在公开连接上执行，只有已提交的工具轮才在连接断开时继续等待原回复。
    /// @param future 已鉴权请求。@param cutover 维护取消信号。
    /// @param timeout 已确定的公开超时响应。@return 公开响应。
    pub(super) async fn run(
        self,
        future: impl Future<Output = Response> + Send + 'static,
        cutover: Option<InferenceCutover>,
        timeout: impl FnOnce() -> Response,
    ) -> Response {
        let mut state = self.state.subscribe();
        let mut pending = PendingHeaders {
            operation: Some(Box::pin(future)),
            owner: self,
            cutover,
        };
        tokio::select! {
            response = pending.operation.as_mut().unwrap() => {
                pending.operation.take();
                response
            }
            _ = state.wait_for(|state| *state == HeaderWait::Expired) => {
                let trace = pending.owner.submitted.lock().unwrap().as_ref()
                    .and_then(|submitted| submitted.trace.clone());
                let response = timeout();
                match trace {
                    Some(trace) => trace.finish_tui_header_timeout(response),
                    None => response,
                }
                // PendingHeaders 在返回前把同一个私有请求移交给后台。
            }
        }
    }
}

impl Drop for PendingHeaders {
    fn drop(&mut self) {
        let Some(operation) = self.operation.take() else {
            return;
        };
        let Some(PendingSubmission {
            reply,
            key,
            delivery,
            trace,
        }) = self.owner.submitted.lock().unwrap().take()
        else {
            return;
        };
        let Some(reply) = reply.upgrade() else { return };
        {
            let mut out = reply.output.lock().unwrap();
            out.disconnected = true;
            out.original.take();
        }
        if let Some(trace) = trace {
            trace.finish_cancelled();
        }
        self.owner.state.send_replace(HeaderWait::Detached);
        let mut cutover = self.cutover.take();
        tokio::spawn(async move {
            let cancel = async {
                if let Some(signal) = &mut cutover {
                    if !signal.interrupted() && !signal.is_cancelled() {
                        signal.interrupt().await;
                    }
                } else {
                    pending().await
                }
            };
            let cancelled = tokio::select! {biased; _=cancel=>true,
                _=no_readers(reply.readers.subscribe())=>false,_=operation=>false};
            // 断连和维护可同时唤醒。HTTP 边界已经取消时仍需持久封存本次生成。
            if (cancelled || cutover.as_ref().is_some_and(|s| s.interrupted() || s.is_cancelled()))
                && let Some(delivery) = delivery
                && let Err(error) = delivery.cancel(&key).await
            {
                tracing::warn!(%error,"维护取消的工具回执待核对");
            }
        });
    }
}

struct Interest(watch::Sender<Readers>, Duration);

impl Interest {
    fn join(reply: &Reply) -> Result<Self, AppError> {
        let joined = reply.readers.send_if_modified(|readers| {
            if readers
                .deadline
                .is_some_and(|deadline| Instant::now() >= deadline)
            {
                return false;
            }
            readers.active += 1;
            readers.deadline = None;
            true
        });
        if joined {
            Ok(Self(reply.readers.clone(), if reply.live_only { Duration::ZERO } else { GRACE }))
        } else {
            Err(AppError::ServiceUnavailable(
                "原回复的重连窗口已结束，请重试本轮".into(),
            ))
        }
    }
}

impl Drop for Interest {
    fn drop(&mut self) {
        self.0.send_modify(|readers| {
            readers.active -= 1;
            if readers.active == 0 {
                readers.deadline = Some(Instant::now() + self.1);
            }
        });
    }
}

struct Reader {
    _interest: Interest,
    reply: Arc<Reply>,
    clean: bool,
}

impl Drop for Reader {
    fn drop(&mut self) {
        if !self.clean {
            self.reply.output.lock().unwrap().disconnected = true;
        }
    }
}

impl Reader {
    /// 逐块共享缓存前缀，预算耗尽后沿当前读者的有界通道继续。@return 真实下一块。
    async fn next(
        &mut self,
        position: &mut usize,
        changes: &mut watch::Receiver<()>,
        rx: &mut mpsc::Receiver<Chunk>,
    ) -> Option<Chunk> {
        loop {
            changes.borrow_and_update();
            let (overflow, complete) = {
                let out = self.reply.output.lock().unwrap();
                if let Some(saved) = out.prefix.get(*position) {
                    *position += 1;
                    return Some(Ok(saved.bytes.clone()));
                }
                (out.overflow, out.complete)
            };
            if overflow {
                if let Some(chunk) = rx.recv().await {
                    return Some(chunk);
                }
            } else if !complete {
                if changes.changed().await.is_ok() {
                    continue;
                }
            }
            let (failed, delivery) = {
                let out = self.reply.output.lock().unwrap();
                (out.failed, out.delivery.clone())
            };
            self.clean = true;
            if failed {
                return Some(Err("原模型流中断，请重试本轮"));
            }
            if let Some(delivery) = delivery
                && let Err(error) = delivery.acknowledge().await
            {
                tracing::warn!(%error,"工具回复交付确认待核对");
            }
            return None;
        }
    }
}

impl Output {
    fn check_subscription(&self, already_admitted: bool) -> Result<(), AppError> {
        if let Some(error) = &self.prepare_error {
            return Err(error.clone());
        }
        if self.failed {
            return Err(AppError::ServiceUnavailable(
                "原工具轮已中断，请重试".into(),
            ));
        }
        if self.complete
            && !self.disconnected
            && !already_admitted
            && !self
                .delivery
                .as_ref()
                .is_some_and(|d| d.completed_answer())
        {
            return Err(AppError::BadRequest(
                "该工具组的回执已处理，请从上一条响应继续".into(),
            ));
        }
        if self.overflow {
            return Err(AppError::ServiceUnavailable(
                "本轮回复超过留存预算，请使用仍在读取的原连接".into(),
            ));
        }
        Ok(())
    }
}

impl Reply {
    /// 核对同次交付的实际发送账号。@param allowed 允许账号。@param blocked 拒绝账号。
    /// @return 已获准的交付账号。
    pub(super) fn authorized_account(
        &self,
        allowed: &[i64],
        blocked: &[i64],
    ) -> Result<i64, AppError> {
        // 账号只在成功发布前切换，等待中的重复请求需要核对最终的发送账号。
        let account = self.route.lock().unwrap().account;
        if blocked.contains(&account) || (!allowed.is_empty() && !allowed.contains(&account)) {
            return Err(AppError::BadRequest(
                "工具结果的原账号已超出入口授权范围".into(),
            ));
        }
        Ok(account)
    }

    /// 客户端已经收到后续工具，或后续结果已经提交时，旧工具指令不能再次派发。
    /// @return 是否可从调用方本次携带的历史另开生成。
    pub(super) async fn spent_tool_reply(&self) -> Result<bool, AppError> {
        let (delivery, disconnected) = {
            let output = self.output.lock().unwrap();
            if !output.complete || output.failed {
                return Ok(false);
            }
            (output.delivery.clone(), output.disconnected)
        };
        if let Some(d) = delivery
            && d.verified.load(Ordering::Acquire)
            && !d.completed_answer()
        {
            return Ok(!disconnected || !d.replayable().await?);
        }
        Ok(false)
    }

    /// 从首帧读取。@param first 是否为原订阅者。@return 原头部和字节流。
    pub(super) async fn subscribe(self: &Arc<Self>, first: bool) -> Result<Response, AppError> {
        let mut changes = self.changed.subscribe();
        let mut waiting = None;
        let (headers, status, delivery) = loop {
            changes.borrow_and_update();
            {
                let out = self.output.lock().unwrap();
                out.check_subscription(first || waiting.is_some() || self.live_only)?;
                if let Some(headers) = out.headers.clone() {
                    break (headers, out.status.unwrap_or(StatusCode::OK), out.delivery.clone());
                }
                // 已通过身份和状态核验的请求可在首包前接手等待，尤其是需聚合的 JSON。
                if !first && waiting.is_none() {
                    waiting = Some(Interest::join(self)?);
                }
            }
            changes
                .changed()
                .await
                .map_err(|_| AppError::ServiceUnavailable("原回复已释放".into()))?;
        };
        if !first
            && let Some(delivery) = delivery
            && !delivery.replayable().await?
        {
            return Err(AppError::BadRequest(
                "下一组工具的回执已经推进，请从最新回复继续".into(),
            ));
        }
        let (interest, rx) = {
            let mut out = self.output.lock().unwrap();
            // 数据库核验期间，生产者可能已经耗尽缓存。只给仍可交付的回复登记读者。
            out.check_subscription(true)?;
            let interest = if first {
                let Some(original) = out.original.take() else {
                    // 原连接在首包前已断开，后台仍负责向真正接回的读者发布完整响应。
                    return Ok(Response::new(Body::empty()));
                };
                original
            } else {
                let interest = match waiting {
                    Some(interest) => interest,
                    None => Interest::join(self)?,
                };
                diagnostics::local_outcome(if self.live_only {
                    "tui_classifier_joined"
                } else if out.complete {
                    "tui_reconnect_cached"
                } else {
                    "tui_reconnect_stream"
                });
                interest
            };
            let (tx, rx) = mpsc::channel(1);
            if !out.complete {
                out.readers.retain(|sender| !sender.is_closed());
                out.readers.push(tx);
            }
            (interest, rx)
        };
        let reader = Reader {
            _interest: interest,
            reply: self.clone(),
            clean: false,
        };
        let body = stream::unfold(
            (reader, 0, changes, rx),
            |(mut reader, mut position, mut changes, mut rx)| async move {
                if reader.clean {
                    return None;
                }
                let chunk = reader.next(&mut position, &mut changes, &mut rx).await?;
                Some((
                    chunk.map_err(io::Error::other),
                    (reader, position, changes, rx),
                ))
            },
        );
        let mut response = Response::new(Body::from_stream(body));
        *response.status_mut() = status;
        *response.headers_mut() = headers;
        Ok(response)
    }
}

impl Drop for Writer {
    fn drop(&mut self) {
        self.release_entry();
        let mut out = self.reply.output.lock().unwrap();
        let pending = !out.complete;
        if pending {
            out.failed = true;
            out.complete = true;
        }
        out.readers.clear();
        self.reply.changed.send_replace(());
        drop(out);
        if pending {
            diagnostics::tui_reply_event("gateway_tui_reply_cache", "no_reply");
        }
    }
}

impl Writer {
    /// 旧发送器无法准备时沿原订阅切换独立历史的目标。@param account 获准账号。
    /// @param binding 已核验绑定。@return 无返回值。
    pub(super) fn move_to(&self, account: i64, binding: &str) {
        *self.reply.route.lock().unwrap() = ReplyRoute {
            account,
            binding: binding.to_owned(),
            handoff: true,
        };
    }

    fn release_entry(&self) {
        let mut entries = self.index.entries.lock().unwrap();
        if entries
            .get(&self.key)
            .is_some_and(|entry| Arc::ptr_eq(entry, &self.reply))
        {
            entries.remove(&self.key);
        }
    }

    /// 将同次准备的真实拒绝交给等待响应头的重试。@param error 原发送器的公开错误。
    pub(super) fn rejected(&self, error: &AppError) {
        self.reply.output.lock().unwrap().prepare_error = Some(error.clone());
        self.reply.changed.send_replace(());
    }

    /// 保留真实响应的读取、用量和名额直至终态或最后一个读者离开超过窗口。
    /// @param response 已挂载原生观察器的响应。@param cutover 管理取消信号。@param delivery 原回执。
    /// @param activity 原维护活动名额。@param usage 原推理的累计用量。@return 原客户端响应。
    pub(super) async fn publish(
        self,
        response: Response,
        mut cutover: Option<InferenceCutover>,
        delivery: Option<Arc<Delivery>>,
        activity: Option<Arc<UpdateActivity>>,
        mut usage: Option<ReconnectUsage>,
    ) -> Result<Response, AppError> {
        if let Some(delivery) = &delivery
            && response.status() != StatusCode::OK
        {
            delivery.retire_unreadable_fork().await;
            return Ok(response);
        }
        let (parts, body) = response.into_parts();
        {
            let mut out = self.reply.output.lock().unwrap();
            out.headers = Some(parts.headers);
            out.status = Some(parts.status);
            out.delivery = delivery.clone();
        }
        let first = self.reply.subscribe(true).await?;
        self.reply.changed.send_replace(());
        let readers = self.reply.readers.subscribe();
        let trace = diagnostics::current_trace();
        let drive = async move {
            let copy = async {
                let mut bytes = body.into_data_stream();
                while let Some(frame) = bytes.next().await {
                    let Ok(bytes) = frame else { return false };
                    if bytes.is_empty() {
                        continue;
                    }
                    if let Some(usage) = &mut usage {
                        usage.observe(&bytes).await;
                    }
                    let sinks = {
                        let mut out = self.reply.output.lock().unwrap();
                        if !out.overflow {
                            let permit =
                                u32::try_from(bytes.len().saturating_add(2 * size_of::<Saved>()))
                                    .ok()
                                    .and_then(|n| {
                                        self.index.budget.clone().try_acquire_many_owned(n).ok()
                                    });
                            if let Some(permit) = permit {
                                out.prefix.push(Saved {
                                    bytes: Bytes::copy_from_slice(&bytes),
                                    _permit: permit,
                                });
                                self.reply.changed.send_replace(());
                                continue;
                            }
                            out.overflow = true;
                            self.reply.changed.send_replace(());
                        }
                        out.readers.retain(|s| !s.is_closed());
                        if out.readers.is_empty() {
                            return false;
                        }
                        out.readers.clone()
                    };
                    for sink in sinks {
                        let _ = sink.send(Ok(bytes.clone())).await;
                    }
                }
                delivery.as_ref().is_none_or(|d| d.verified.load(Ordering::Acquire))
            };
            let abandoned = no_readers(readers);
            let cancel = async {
                match &mut cutover {
                    Some(signal) => {
                        if !signal.interrupted() && !signal.is_cancelled() {
                            signal.interrupt().await;
                        }
                    }
                    None => pending().await,
                }
            };
            let (complete, cancelled) = tokio::select! {biased; _=cancel=>(false,true),_=abandoned=>(false,false),complete=copy=>(complete,false)};
            if !complete && let Some(delivery) = &delivery {
                if cancelled
                    || cutover
                        .as_ref()
                        .is_some_and(|s| s.interrupted() || s.is_cancelled())
                {
                    if let Err(error) = delivery.cancel(&self.key).await {
                        tracing::warn!(%error,"维护取消的工具回执待核对");
                    }
                } else {
                    delivery.retire_unreadable_fork().await;
                }
            }
            if self.reply.live_only {
                self.release_entry();
            }
            let cached = {
                let mut out = self.reply.output.lock().unwrap();
                out.complete = true;
                out.failed = !complete;
                out.readers.clear();
                self.reply.changed.send_replace(());
                !self.reply.live_only && complete && out.disconnected && !out.overflow
            };
            if !self.reply.live_only && !complete {
                // 已知残缺的前缀不能交给重试。用量收口可能等待数据库，新的恢复继续走原绑定核验。
                self.release_entry();
            }
            let cache_result = if cached {
                "ready"
            } else if complete {
                "not_replayable"
            } else {
                "incomplete"
            };
            diagnostics::tui_reply_event("gateway_tui_reply_cache", cache_result);
            if let Some(usage) = usage {
                usage.finish(complete).await;
            }
            drop(activity);
            if complete && !self.reply.live_only {
                no_readers(self.reply.readers.subscribe()).await;
            }
            drop(self);
        };
        tokio::spawn(async move {
            match trace {
                Some(trace) => diagnostics::CURRENT_TRACE.scope(trace, drive).await,
                None => drive.await,
            }
        });
        Ok(first)
    }
}

#[cfg(test)]
mod tests {
    use axum::body::{Body, to_bytes};
    use axum::http::{HeaderMap, StatusCode};
    use axum::response::Response;
    use serde_json::json;
    use tokio::sync::oneshot;
    use tokio::time::Instant;

    use super::{BeforeHeaders, GRACE, Reconnects, Reservation, key};

    /// 原连接退出后，同一个进行中的判定仍向已登记读者交付真实拒绝。新动作另行投递。
    #[tokio::test]
    async fn live_permission_flight_follows_the_remaining_reader() {
        let index = Reconnects::default();
        let reserve = |binding, raw: &[u8]| index.reserve_classifier([5; 32], 13, binding, raw, "append").unwrap();
        let Reservation::First(writer) = reserve("old-generation", b"same") else { panic!("原判定需要写者") };
        let Reservation::Existing(reply) = reserve("old-generation", b"same") else { panic!("同判定需要合流") };
        assert!(matches!(reserve("old-generation", b"different"), Reservation::First(_)));
        assert!(matches!(reserve("new-generation", b"same"), Reservation::First(_)));
        let before = BeforeHeaders::default();
        let (start, started) = oneshot::channel();
        let (send, ready) = oneshot::channel();
        let owner = tokio::spawn(before.clone().run(async move {
            before.classifier_started(&writer);
            start.send(()).unwrap();
            ready.await.unwrap();
            let mut response = Response::new(Body::from("真实上游拒绝"));
            *response.status_mut() = StatusCode::FORBIDDEN;
            writer.publish(response, None, None, None, None).await.unwrap()
        }, None, || panic!("用例没有超时")));
        started.await.unwrap();
        let mut subscribed = reply.readers.subscribe();
        let follower = tokio::spawn(async move { reply.subscribe(false).await.unwrap() });
        subscribed.wait_for(|readers| readers.active == 2).await.unwrap();
        owner.abort();
        assert!(owner.await.unwrap_err().is_cancelled());
        send.send(()).unwrap();
        let response = follower.await.unwrap();
        assert_eq!(response.status(), StatusCode::FORBIDDEN);
        assert_eq!(&to_bytes(response.into_body(), 256).await.unwrap()[..], "真实上游拒绝".as_bytes());
        assert!(matches!(reserve("old-generation", b"same"), Reservation::First(_)));
    }

    /// 只合并声明工具的普通回执的三种默认 auto 形状。
    #[test]
    fn ordinary_auto_receipt_reconnect_identity() {
        let headers = HeaderMap::new();
        let reconnect = |principal, session, body: &_, native| {
            key(
                principal,
                Some(session),
                body,
                &headers,
                native,
                Default::default(),
                "",
            )
            .unwrap()
        };
        let bare = json!({"tools": [{"name": "LookupNote"}], "tool_choice": {"type": "auto"}, "stream": true});
        let mut explicit = bare.clone();
        explicit["tool_choice"]["disable_parallel_tool_use"] = json!(false);
        let mut omitted = bare.clone();
        omitted.as_object_mut().unwrap().remove("tool_choice");
        let original = reconnect(1, "same-session", &omitted, false);
        assert_eq!(original, reconnect(1, "same-session", &bare, false));
        assert_eq!(original, reconnect(1, "same-session", &explicit, false));
        assert_ne!(original, reconnect(2, "same-session", &explicit, false));
        assert_ne!(original, reconnect(1, "other-session", &explicit, false));
        let index = Reconnects::default();
        let _writer = index.reserve(original, 1, "binding").unwrap();
        let equivalent = reconnect(1, "same-session", &explicit, false);
        assert!(index.reserve(equivalent, 2, "binding").is_err());
        assert!(index.reserve(equivalent, 1, "different-binding").is_err());
        assert_ne!(
            reconnect(1, "same-session", &omitted, true),
            reconnect(1, "same-session", &explicit, true)
        );
        let mut billed_omitted = omitted.clone();
        let mut billed_explicit = explicit.clone();
        let billing = json!([{"type": "text", "text": "x-anthropic-billing-header: cc_version=2.1.293.abc; cc_entrypoint=cli;"}]);
        billed_omitted["system"] = billing.clone();
        billed_explicit["system"] = billing;
        assert_ne!(
            reconnect(1, "same-session", &billed_omitted, false),
            reconnect(1, "same-session", &billed_explicit, false)
        );
        for changed in [json!(true), json!(0), json!(null)] {
            explicit["tool_choice"]["disable_parallel_tool_use"] = changed;
            assert_ne!(original, reconnect(1, "same-session", &explicit, false));
        }
        explicit["tool_choice"] = json!(null);
        assert_ne!(original, reconnect(1, "same-session", &explicit, false));
        explicit["tool_choice"] = json!({"type": "auto", "disable_parallel_tool_use": false});
        explicit["stream"] = json!(false);
        assert_ne!(original, reconnect(1, "same-session", &explicit, false));
        let no_tools = json!({"tools": [], "stream": true});
        let mut no_tools_auto = no_tools.clone();
        no_tools_auto["tool_choice"] = json!({"type": "auto"});
        assert_ne!(
            reconnect(1, "same-session", &no_tools, false),
            reconnect(1, "same-session", &no_tools_auto, false)
        );
    }

    /// 原样和等价类型共用响应索引，真实类型、schema 和归属差异保持独立。
    #[test]
    fn ordinary_custom_tool_receipt_reconnect_identity() {
        let headers = HeaderMap::new();
        let reconnect = |principal, session, body: &_, native| {
            key(
                principal,
                Some(session),
                body,
                &headers,
                native,
                Default::default(),
                "",
            )
            .unwrap()
        };
        let tool = json!({"name": "LookupNote", "input_schema": {"type": "object", "additionalProperties": false}});
        let mut second = tool.clone();
        second["name"] = json!("SetTag");
        let mut first_custom = tool.clone();
        first_custom["type"] = json!("custom");
        let mut second_custom = second.clone();
        second_custom["type"] = json!("custom");
        let original = json!({"tools": [first_custom, second], "stream": true});
        let equivalent = json!({
            "tools": [tool, second_custom], "tool_choice": {"type": "auto"}, "stream": true
        });
        let original_key = reconnect(1, "original", &original, false);
        assert_eq!(original_key, reconnect(1, "original", &equivalent, false));
        assert_ne!(original_key, reconnect(2, "original", &equivalent, false));
        assert_ne!(original_key, reconnect(1, "other", &equivalent, false));
        assert_ne!(
            reconnect(1, "original", &original, true),
            reconnect(1, "original", &equivalent, true)
        );
        let mut changed = equivalent.clone();
        changed["tools"].as_array_mut().unwrap().swap(0, 1);
        assert_ne!(original_key, reconnect(1, "original", &changed, false));
        changed = equivalent.clone();
        changed["tools"][0]["input_schema"]["additionalProperties"] = json!(0);
        assert_ne!(original_key, reconnect(1, "original", &changed, false));
        for kind in [json!(null), json!("text_editor_20250728")] {
            changed = equivalent.clone();
            changed["tools"][0]["type"] = kind;
            assert_ne!(original_key, reconnect(1, "original", &changed, false));
        }
    }

    /// 拒绝超预算的重连后，原空闲截止时间和观察通知均保持一致。
    #[tokio::test]
    async fn rejected_reconnect_preserves_idle_deadline() {
        let index = Reconnects::default();
        let Reservation::First(writer) = index.reserve([0; 32], 1, "binding").unwrap() else {
            panic!("首请求应取得写者");
        };
        let reply = &writer.reply;
        {
            let mut out = reply.output.lock().unwrap();
            out.overflow = true;
            out.original.take();
        }
        let mut changes = reply.readers.subscribe();
        let before = changes.borrow_and_update().deadline.unwrap();
        assert!(before <= Instant::now() + GRACE);
        assert!(reply.subscribe(false).await.is_err());
        assert!(!changes.has_changed().unwrap());
        assert_eq!(changes.borrow().deadline, Some(before));
        assert_eq!(changes.borrow().active, 0);
    }
}
