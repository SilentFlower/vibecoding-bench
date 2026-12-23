//! 现有账号发送器内的AGY监督协议，HTTP结束与原工具轮结束分别计数。
use std::collections::HashMap;
use std::fs::{self, OpenOptions};
use std::io::{Error as IoError, Result as IoResult, Write};
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, OnceLock};
use std::time::Duration;

use axum::body::{Body, Bytes};
use axum::http::StatusCode;
use axum::response::Response;
use futures_util::StreamExt;
use libc::{_SC_PAGESIZE, sysconf};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use tokio::io::{AsyncBufRead, AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, ChildStdin, Command};
use tokio::runtime::Handle;
use tokio::sync::{Mutex, MutexGuard, Notify, OwnedSemaphorePermit, Semaphore, mpsc, oneshot};
use tokio::time::{Instant, sleep, timeout, timeout_at};
use tokio_stream::wrappers::ReceiverStream;
use tracing::info;
use uuid::Uuid;

use crate::error::AppError;
use crate::service::agy_contract::{
    AgyOperation, AgySession, AgySubmission, AgyToolCompletion, is_active_tui_source,
};
use crate::service::runtime_transport::{SenderConfig, now_ms, read_config};

const SUPERVISOR_RSS_BUDGET: u64 = 256 * 1024 * 1024;
const SUPERVISOR_REAP_INTERVAL: Duration = Duration::from_secs(15);
const FINALIZED_CACHE_LIMIT: usize = 512;
const FINALIZED_CACHE_TTL: Duration = Duration::from_secs(300);
/// 发送器单次取消对账的硬预算，严格远小于远端隧道控制读超时（15 秒），避免误杀 SSH 隧道。
pub(crate) const CANCEL_AWAIT_BUDGET: Duration = Duration::from_secs(5);
const EXIT_REAP_TIMEOUT: Duration = Duration::from_secs(2);
/// 写前等待（admission/controller/stdin 锁）为 HTTP `before-send` 回包预留的安全余量上限，
/// 避免发送器与网关同一截止到期导致网关收不到 `before-send` 响应头而误将工具回执落为 `failed`。
const PRE_SEND_REPLY_MARGIN: Duration = Duration::from_secs(2);

/// 计算写前等待截止：保留不超过总剩余预算 1/4 且上限 2 秒的私有回包余量。
/// @param now 当前单调时刻。@param deadline 本次请求总截止。@return 写前等待截止时刻。
fn pre_send_deadline(now: Instant, deadline: Instant) -> Instant {
    let remaining = deadline.saturating_duration_since(now);
    let margin = PRE_SEND_REPLY_MARGIN.min(remaining / 4);
    now + remaining.saturating_sub(margin)
}

/// 发送器对携带终态等待头的 `/internal/agy/cancel` 的受控对账结果。
#[derive(Debug)]
pub(crate) enum AgyCancelOutcome {
    Finalized {
        event: Value,
        tool_delivery_event: Option<Value>,
        search_result_emitted: bool,
    },
    Closing,
    Closed,
    Unknown,
}

/// 区分向监督器 stdin 写入前的确定失败与写入开始后的未知故障，避免锁等待超时残留虚假 active。
enum SendError {
    BeforeWrite(AppError),
    WriteFailed(AppError),
}

impl SendError {
    fn into_error(self) -> AppError {
        match self {
            Self::BeforeWrite(error) | Self::WriteFailed(error) => error,
        }
    }
}

/// 统一持锁管理活跃登记与有界终态缓存，确保 `active -> finalized` 原子移交零空窗。
#[derive(Default)]
struct JobLedger {
    active: HashMap<String, ActiveJob>,
    finalized: HashMap<String, FinalizedJob>,
}

/// 活跃作业归属及对账所需的小体量已核验证明。
#[derive(Clone)]
struct ActiveJob {
    api_token_id: i64,
    tool_delivery_event: Option<Value>,
    search_result_emitted: bool,
}

/// 监督器已发出 `job_finalized` 后的有界缓存记录。
#[derive(Clone)]
struct FinalizedJob {
    api_token_id: i64,
    event: Value,
    tool_delivery_event: Option<Value>,
    search_result_emitted: bool,
    recorded_at: Instant,
}

/// 仅保留网关终态核验与诊断所需的小体量标量/结构字段，防止终态缓存占用过多内存。
/// @param event 发送器已验证身份的 `job_finalized` 原始事件。@return 裁剪后的终态事件副本。
fn prune_finalized_event(event: &Value) -> Value {
    const KEEP_KEYS: &[&str] = &[
        "protocol",
        "schema_version",
        "type",
        "request_id",
        "account_id",
        "environment_id",
        "environment_generation",
        "source_sha256",
        "backend",
        "protocol_version",
        "adapter_revision",
        "status",
        "tool_history_ready",
        "credential_generation",
        "history_closed",
        "tui_diagnostic",
        "capture_status",
    ];
    let Some(object) = event.as_object() else {
        return Value::Null;
    };
    let mut kept = serde_json::Map::with_capacity(KEEP_KEYS.len());
    for &key in KEEP_KEYS {
        if let Some(value) = object.get(key) {
            kept.insert(key.to_owned(), value.clone());
        }
    }
    Value::Object(kept)
}

/// 仅保留网关 `tui_tool_delivery_matches` 核验所需的送达事件字段。
/// @param event 发送器已验证身份的 `tool_results_delivered` 事件。@return 裁剪后的送达事件副本。
fn prune_tool_delivery_event(event: &Value) -> Value {
    const KEEP_KEYS: &[&str] = &[
        "protocol",
        "schema_version",
        "type",
        "request_id",
        "account_id",
        "environment_id",
        "environment_generation",
        "source_sha256",
        "backend",
        "protocol_version",
        "adapter_revision",
        "credential_generation",
    ];
    let Some(object) = event.as_object() else {
        return Value::Null;
    };
    let mut kept = serde_json::Map::with_capacity(KEEP_KEYS.len() + 1);
    for &key in KEEP_KEYS {
        if let Some(value) = object.get(key) {
            kept.insert(key.to_owned(), value.clone());
        }
    }
    kept.insert(
        "event".into(),
        json!({
            "type": "tool_results_delivered",
            "previous_request_id": event["event"]["previous_request_id"],
        }),
    );
    Value::Object(kept)
}

/// 清理过期终态并在超限时淘汰最旧记录，保证发送器终态缓存内存严格有界。
/// @param cache 终态缓存映射。@param now 当前单调时钟。@return 无。
fn prune_finalized_cache(cache: &mut HashMap<String, FinalizedJob>, now: Instant) {
    cache.retain(|_, item| now.saturating_duration_since(item.recorded_at) <= FINALIZED_CACHE_TTL);
    while cache.len() >= FINALIZED_CACHE_LIMIT {
        let Some(oldest) = cache
            .iter()
            .min_by_key(|(_, item)| item.recorded_at)
            .map(|(key, _)| key.clone())
        else {
            break;
        };
        cache.remove(&oldest);
    }
}

/// 单账号监督进程池，热配置更换前要求原活动已收口。
#[derive(Default)]
pub struct AgyPool {
    state: Mutex<PoolState>,
    retired: Notify,
    reaper: OnceLock<()>,
    capacity_lock: Mutex<()>,
}

#[derive(Default)]
struct PoolState {
    controller: Option<Arc<Controller>>,
    epoch: u64,
    retiring: bool,
}

struct Subscriber {
    sender: mpsc::Sender<(Value, OwnedSemaphorePermit)>,
    api_token_id: i64,
}

struct Controller {
    identity: String,
    module_root: String,
    input: Mutex<ChildStdin>,
    child: Mutex<Child>,
    requests: Mutex<HashMap<String, Subscriber>>,
    ledger: Mutex<JobLedger>,
    job_done: Arc<Notify>,
    closed: AtomicBool,
    tool_handoff: AtomicBool,
    tool_history_recovery: AtomicBool,
    text_timeout_recovery: AtomicBool,
    history_fork: AtomicBool,
    shadow_session: AtomicBool,
    credential_relay: AtomicBool,
    client_cwd_hint: AtomicBool,
    client_extensions: AtomicBool,
    byte_budget: Arc<Semaphore>,
}

fn unavailable() -> AppError {
    AppError::ServiceUnavailable("AGY账号执行进程暂不可用".into())
}

fn controller_identity(config: &SenderConfig) -> Result<String, AppError> {
    let mut native = config.agy.as_ref().ok_or_else(unavailable)?.clone();
    native.validate()?;
    if !native.is_tui() || !is_active_tui_source(&native.source_sha256) {
        // 配置仍可用于状态核对、取消及原工具收口。validate() 保留历史只读解析，此处统一落实 1.5.20 / V1 / 1.5.9 退役。
        return Err(AppError::TuiSenderUnavailable(
            "AGY 1.5.20 / V1 / 1.5.9 请求内核已退役，请切换或重建为 1.6.1 V2".into(),
        ));
    }
    // 容量通过受信控制指令单独生效。池身份仍核对实际内核、代理和绑定。
    native.max_workers = 0;
    native.memory_mib = 0;
    let identity = json!({"agy":native,"binding":config.binding,"proxy_url":config.proxy_url});
    Ok(format!(
        "{:x}",
        Sha256::digest(serde_json::to_vec(&identity).map_err(|_| unavailable())?)
    ))
}

fn requires_reconciliation(root: &Path) -> Result<bool, AppError> {
    if !root.exists() {
        return Ok(false);
    }
    for entry in fs::read_dir(root).map_err(|_| unavailable())? {
        let entry = entry.map_err(|_| unavailable())?;
        if entry.file_type().map_err(|_| unavailable())?.is_symlink() {
            return Err(unavailable());
        }
        let path = entry.path();
        if path.join("supervisor.json").exists() && !path.join("state/stopped.json").is_file() {
            return Ok(true);
        }
    }
    Ok(false)
}

fn write_private(path: &Path, value: &Value) -> Result<(), AppError> {
    let temporary = path.with_extension(Uuid::new_v4().simple().to_string());
    let mut output = OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(&temporary)
        .map_err(|_| unavailable())?;
    output
        .write_all(&serde_json::to_vec(value).map_err(|_| unavailable())?)
        .and_then(|_| output.sync_all())
        .map_err(|_| unavailable())?;
    fs::rename(&temporary, path).map_err(|_| unavailable())
}

impl Controller {
    async fn idle(&self) -> bool {
        let requests = self.requests.lock().await;
        requests.is_empty() && self.ledger.lock().await.active.is_empty()
    }

    async fn resident_bytes(&self) -> Option<(u32, u64)> {
        let mut child = self.child.lock().await;
        if child.try_wait().ok()?.is_some() {
            return None;
        }
        let pid = child.id()?;
        let statm = fs::read_to_string(format!("/proc/{pid}/statm")).ok()?;
        let pages = statm.split_whitespace().nth(1)?.parse::<u64>().ok()?;
        // 始终核对这个子进程句柄，只用前后均存活的 PID 采样。
        if child.try_wait().ok()?.is_some() {
            return None;
        }
        // sysconf 只读取当前系统页大小。
        let page_size = u64::try_from(unsafe { sysconf(_SC_PAGESIZE) }).ok()?;
        Some((pid, pages.checked_mul(page_size)?))
    }

    async fn send(&self, value: &Value) -> Result<(), AppError> {
        let until = Instant::now() + Duration::from_secs(5);
        self.send_until(value, until, until)
            .await
            .map_err(SendError::into_error)
    }

    async fn send_until(
        &self,
        value: &Value,
        lock_deadline: Instant,
        write_deadline: Instant,
    ) -> Result<(), SendError> {
        if self.closed.load(Ordering::Acquire) {
            return Err(SendError::BeforeWrite(unavailable()));
        }
        let mut raw = serde_json::to_vec(value).map_err(|_| SendError::BeforeWrite(unavailable()))?;
        raw.push(b'\n');
        // 仅写前取锁阶段受回包余量约束；物理 write_all/flush 沿用完整写入预算，避免截短大报文写入引发半写残帧。
        let mut input = timeout_at(lock_deadline, self.input.lock())
            .await
            .map_err(|_| SendError::BeforeWrite(unavailable()))?;
        if self.closed.load(Ordering::Acquire) {
            return Err(SendError::BeforeWrite(unavailable()));
        }
        timeout_at(write_deadline, async {
            input.write_all(&raw).await?;
            input.flush().await
        })
        .await
        .map_err(|_| SendError::WriteFailed(unavailable()))?
        .map_err(|_| SendError::WriteFailed(unavailable()))
    }

    async fn dispatch(&self, event: Value, wire_bytes: usize) -> Result<(), AppError> {
        let Some(request_id) = event.get("request_id").and_then(Value::as_str) else {
            return Ok(());
        };
        let request_id = request_id.to_string();
        let kind = event["type"].as_str();
        let terminal = matches!(
            kind,
            Some(
                "job_finalized"
                    | "rejected"
                    | "tools_finished"
                    | "control_error"
                    | "capacity_applied"
                    | "status"
            )
        );
        // 在单一账本锁内原子记录进展并完成 active -> finalized 移交，彻底消除对账读取空窗。
        if kind == Some("search_result") {
            if let Some(job) = self.ledger.lock().await.active.get_mut(&request_id) {
                job.search_result_emitted = true;
            }
        } else if kind == Some("native_event")
            && event["event"]["type"] == "tool_results_delivered"
        {
            if let Some(job) = self.ledger.lock().await.active.get_mut(&request_id)
                && job.tool_delivery_event.is_none()
            {
                job.tool_delivery_event = Some(prune_tool_delivery_event(&event));
            }
        }
        // 活动覆盖异常收口和工具等待，直到监督层确认物理作业已结束。
        if kind == Some("job_finalized") {
            {
                let mut ledger = self.ledger.lock().await;
                if let Some(job) = ledger.active.remove(&request_id) {
                    let now = Instant::now();
                    prune_finalized_cache(&mut ledger.finalized, now);
                    ledger.finalized.insert(
                        request_id.clone(),
                        FinalizedJob {
                            api_token_id: job.api_token_id,
                            event: prune_finalized_event(&event),
                            tool_delivery_event: job.tool_delivery_event,
                            search_result_emitted: job.search_result_emitted,
                            recorded_at: now,
                        },
                    );
                }
            }
            self.job_done.notify_waiters();
        } else if kind == Some("rejected") {
            self.ledger.lock().await.active.remove(&request_id);
            self.job_done.notify_waiters();
        }
        let mut requests = self.requests.lock().await;
        if let Some(subscriber) = requests.get(&request_id) {
            let sender = subscriber.sender.clone();
            let api_token_id = subscriber.api_token_id;
            if terminal {
                requests.remove(&request_id);
            }
            drop(requests);
            // 慢客户端在原预算内由流取消收口，禁止堵住其它请求的唯一读取器。
            let delivered = if let Ok(permit) = self
                .byte_budget
                .clone()
                .try_acquire_many_owned(wire_bytes.div_ceil(1024).max(1) as u32)
            {
                matches!(
                    timeout(Duration::from_millis(100), sender.send((event, permit))).await,
                    Ok(Ok(()))
                )
            } else {
                false
            };
            if !delivered {
                self.requests.lock().await.remove(&request_id);
                let _ = self.send(&json!({"schema_version":1,"type":"cancel", "request_id":request_id,"api_token_id":api_token_id})).await;
            }
        }
        Ok(())
    }

    async fn query(&self, mut message: Value) -> Result<Value, AppError> {
        let id = Uuid::new_v4().to_string();
        message["request_id"] = json!(id);
        let (sender, mut receiver) = mpsc::channel(1);
        self.requests.lock().await.insert(
            id.clone(),
            Subscriber {
                sender,
                api_token_id: 0,
            },
        );
        let result = async {
            self.send(&message).await?;
            timeout(Duration::from_secs(2), receiver.recv())
                .await
                .map_err(|_| unavailable())?
                .ok_or_else(unavailable)
        }
        .await;
        self.requests.lock().await.remove(&id);
        result.map(|(event, _permit)| event)
    }

    async fn stop(&self) {
        if self.closed.load(Ordering::Acquire) {
            let _ = self.child.lock().await.kill().await;
            return;
        }
        let _ = self
            .send(&json!({"schema_version":1,"type":"shutdown"}))
            .await;
        if timeout(Duration::from_secs(100), self.child.lock().await.wait())
            .await
            .is_err()
        {
            let _ = self.child.lock().await.kill().await;
        }
        self.closed.store(true, Ordering::Release);
    }
}

struct CancelOnDrop {
    controller: Arc<Controller>,
    request_id: String,
    api_token_id: i64,
    complete: Arc<AtomicBool>,
}

impl Drop for CancelOnDrop {
    fn drop(&mut self) {
        if self.complete.load(Ordering::Acquire) {
            return;
        }
        let controller = self.controller.clone();
        let request_id = self.request_id.clone();
        let api_token_id = self.api_token_id;
        let Ok(runtime) = Handle::try_current() else {
            return;
        };
        runtime.spawn(async move {
            let _ = controller
                .send(&json!({"schema_version":1,"type":"cancel", "request_id":request_id,"api_token_id":api_token_id}))
                .await;
        });
    }
}

impl AgyPool {
    fn start_reaper(self: &Arc<Self>) {
        self.reaper.get_or_init(|| {
            let pool = Arc::downgrade(self);
            tokio::spawn(async move {
                loop {
                    sleep(SUPERVISOR_REAP_INTERVAL).await;
                    let Some(pool) = pool.upgrade() else {
                        break;
                    };
                    pool.reap_idle_supervisor(SUPERVISOR_RSS_BUDGET).await;
                }
            });
        });
    }

    async fn reap_idle_supervisor(&self, budget: u64) {
        let (controller, epoch) = {
            let state = self.state.lock().await;
            let Some(controller) = state.controller.as_ref() else {
                return;
            };
            if controller.closed.load(Ordering::Acquire) || !controller.idle().await {
                return;
            }
            (controller.clone(), state.epoch)
        };
        let Some((pid, rss)) = controller.resident_bytes().await else {
            return;
        };
        if rss <= budget {
            return;
        }
        let Ok(event) = controller
            .query(json!({"schema_version":1,"type":"status"}))
            .await
        else {
            return;
        };
        let status = &event["status"];
        // 旧候选没有明确的空闲证明，仍按原生命周期驻留。
        if event["type"] != "status"
            || status["retirable"] != true
            || ["active", "jobs", "controls", "idle_workers", "tool_waiting"]
                .iter()
                .any(|key| status[*key].as_u64() != Some(0))
        {
            return;
        }
        {
            // 容量控制在登记订阅前也可能已取得控制器。
            let Ok(_capacity) = self.capacity_lock.try_lock() else {
                return;
            };
            let mut state = self.state.lock().await;
            // 探测期间的新准入即使已收口，也会使先前的空闲证明失效。
            if state.epoch != epoch
                || !state
                    .controller
                    .as_ref()
                    .is_some_and(|current| Arc::ptr_eq(current, &controller))
                || controller.closed.load(Ordering::Acquire)
                || !controller.idle().await
            {
                return;
            }
            state.controller.take();
            state.retiring = true;
        }
        info!(pid, rss, budget, "回收完全空闲的 AGY 监督器");
        controller.stop().await;
        let mut state = self.state.lock().await;
        state.retiring = false;
        self.retired.notify_waiters();
    }

    async fn admission(&self) -> MutexGuard<'_, PoolState> {
        loop {
            let mut state = self.state.lock().await;
            if !state.retiring {
                state.epoch = state.epoch.wrapping_add(1);
                return state;
            }
            // 原代停止回执落盘后才能经过原对账门重建。等待期间释放池锁。
            let retired = self.retired.notified();
            tokio::pin!(retired);
            retired.as_mut().enable();
            drop(state);
            retired.await;
        }
    }

    /// 发送器停止接单后关闭空闲监督器。@return 实际进程退出，活动业务保留原对账保护。
    pub(super) async fn shutdown_idle(&self) {
        let state = self.admission().await;
        let Some(controller) = state.controller.as_ref() else {
            return;
        };
        let idle = controller.ledger.lock().await.active.is_empty();
        if idle {
            controller.stop().await;
        }
    }

    /// 请求监督器取消原私有请求。@param request_id 原尝试身份。@param api_token_id 原调用方。
    /// @param first_output_timeout 首输出超时来源。@return 取消指令是否已登记。
    pub(crate) async fn cancel(
        &self,
        request_id: &str,
        api_token_id: i64,
        first_output_timeout: bool,
    ) -> Result<(), AppError> {
        let op_deadline = Instant::now() + CANCEL_AWAIT_BUDGET;
        let state = timeout_at(op_deadline, self.state.lock())
            .await
            .map_err(|_| unavailable())?;
        let Some(controller) = state.controller.clone() else {
            return Ok(());
        };
        drop(state);
        {
            let ledger = timeout_at(op_deadline, controller.ledger.lock())
                .await
                .map_err(|_| unavailable())?;
            let Some(job) = ledger.active.get(request_id) else {
                return Ok(());
            };
            if job.api_token_id != api_token_id {
                return Err(AppError::Unauthorized);
            }
        }
        let mut command = json!({"schema_version":1,"type":"cancel",
            "request_id":request_id,"api_token_id":api_token_id});
        if first_output_timeout && controller.text_timeout_recovery.load(Ordering::Acquire) {
            command["first_output_timeout"] = Value::Bool(true);
        }
        controller
            .send_until(&command, op_deadline, op_deadline)
            .await
            .map_err(SendError::into_error)
    }

    /// 登记取消并在统一绝对截止预算内短等监督器真实终态，供私有流提前断开后对账。
    /// @param request_id 原尝试身份。@param api_token_id 原调用方。
    /// @param first_output_timeout 是否由首输出超时触发。@param budget 单次控制请求总预算（严格低于隧道 15 秒读超时）。
    /// @return 已核验终态、收口中、监督器关闭或未知状态。
    pub(crate) async fn cancel_await_finalized(
        &self,
        request_id: &str,
        api_token_id: i64,
        first_output_timeout: bool,
        budget: Duration,
    ) -> Result<AgyCancelOutcome, AppError> {
        let op_deadline = Instant::now() + budget;
        let Ok(state) = timeout_at(op_deadline, self.state.lock()).await else {
            return Ok(AgyCancelOutcome::Closing);
        };
        let Some(controller) = state.controller.clone() else {
            return Ok(if state.retiring {
                AgyCancelOutcome::Closing
            } else {
                AgyCancelOutcome::Unknown
            });
        };
        drop(state);

        let mut cancel_sent = false;
        while Instant::now() < op_deadline {
            // 先登记等待再在同一账本锁内原子核对 finalized 与 active，彻底消除移交空窗与丢唤醒竞态。
            let notified = controller.job_done.notified();
            tokio::pin!(notified);
            notified.as_mut().enable();

            {
                let Ok(mut ledger) = timeout_at(op_deadline, controller.ledger.lock()).await else {
                    return Ok(AgyCancelOutcome::Closing);
                };
                prune_finalized_cache(&mut ledger.finalized, Instant::now());
                if let Some(entry) = ledger.finalized.get(request_id) {
                    if entry.api_token_id != api_token_id {
                        return Err(AppError::Unauthorized);
                    }
                    return Ok(AgyCancelOutcome::Finalized {
                        event: entry.event.clone(),
                        tool_delivery_event: entry.tool_delivery_event.clone(),
                        search_result_emitted: entry.search_result_emitted,
                    });
                }
                if let Some(job) = ledger.active.get(request_id) {
                    if job.api_token_id != api_token_id {
                        return Err(AppError::Unauthorized);
                    }
                    if controller.closed.load(Ordering::Acquire) {
                        return Ok(AgyCancelOutcome::Closed);
                    }
                } else {
                    return Ok(if controller.closed.load(Ordering::Acquire) {
                        AgyCancelOutcome::Closed
                    } else {
                        AgyCancelOutcome::Unknown
                    });
                }
            }

            if !cancel_sent {
                let mut command = json!({"schema_version":1,"type":"cancel",
                    "request_id":request_id,"api_token_id":api_token_id});
                if first_output_timeout && controller.text_timeout_recovery.load(Ordering::Acquire)
                {
                    command["first_output_timeout"] = Value::Bool(true);
                }
                match controller.send_until(&command, op_deadline, op_deadline).await {
                    Ok(()) => cancel_sent = true,
                    Err(_) => {
                        return Ok(if controller.closed.load(Ordering::Acquire) {
                            AgyCancelOutcome::Closed
                        } else {
                            AgyCancelOutcome::Closing
                        });
                    }
                }
            }

            if timeout_at(op_deadline, notified).await.is_err() {
                return Ok(AgyCancelOutcome::Closing);
            }
        }
        Ok(AgyCancelOutcome::Closing)
    }

    /// 沿原监督器完成工具回填，保持零模型发送。@param input 原归属和真实结果。@param deadline 原单调截止。@return 已核验的收口回执。
    pub async fn finish_tools(
        &self,
        input: AgyToolCompletion,
        deadline: Instant,
    ) -> Result<Value, AppError> {
        if input.api_token_id < 1
            || Uuid::parse_str(&input.previous_request_id).is_err()
            || !input.body.is_object()
        {
            return Err(AppError::BadRequest("AGY工具归属无效".into()));
        }
        let mut state = self.state.lock().await;
        state.epoch = state.epoch.wrapping_add(1);
        // 原监督器缺失时，网关可按持久历史恢复已丢失的工具轮。
        let controller = state
            .controller
            .as_ref()
            .filter(|controller| !controller.closed.load(Ordering::Acquire))
            .cloned()
            .ok_or(AppError::AgyToolTurnMissing)?;
        let id = input.request.request_id.clone();
        let (sender, mut receiver) = mpsc::channel(1);
        {
            let mut requests = controller.requests.lock().await;
            if requests.contains_key(&id) {
                return Err(AppError::BadRequest("AGY工具控制请求重复".into()));
            }
            requests.insert(
                id.clone(),
                Subscriber {
                    sender,
                    api_token_id: input.api_token_id,
                },
            );
        }
        drop(state);
        let result=async {
            let mut value = json!({"schema_version":1,"type":"finish_tools","request_id":id,
                "account_id":input.request.account_id,"environment_id":input.request.environment_id,
                "environment_generation":input.request.generation,"api_token_id":input.api_token_id,
                "previous_request_id":input.previous_request_id,"body":input.body});
            if input.gif_frames { value["gif_frames"] = Value::Bool(true); }
            controller.send(&value).await?;
            let (event,_permit)=timeout_at(deadline,receiver.recv()).await.map_err(|_|unavailable())?.ok_or_else(unavailable)?;
            if event["type"] == "control_error" {
                if let Some(code) = event["code"].as_str() {
                    let kind = code.split(':').next().unwrap_or_default();
                    match kind {
                        "invalid_gemini_png" | "invalid_gemini_media"
                        | "unsupported_gemini_media_type" | "unsupported_gemini_image_type"
                        | "gif_conversion_limit" | "pdf_conversion_limit"
                        | "agy_pdf_renderer_unavailable" | "agy_tui_session_busy" => {
                            return Ok(json!({"input_rejection":code}));
                        }
                        kind if super::gemini::tui_history_conflict(kind) => {
                            return Ok(json!({"input_rejection":code}));
                        }
                        "previous_tool_turn_failed" => return Err(AppError::AgyToolTurnFailed),
                        "previous_tool_turn_missing" => return Err(AppError::AgyToolTurnMissing),
                        "tool_completion_failed" | "tool_completion_pending" => {
                            return Err(unavailable());
                        }
                        _ => {}
                    }
                }
            }
            if event["type"]!="tools_finished" {return Err(unavailable());}
            Ok(json!({"finished":true,"request_id":id,"previous_request_id":input.previous_request_id}))
        }.await;
        controller.requests.lock().await.remove(&id);
        result
    }

    /// 获取匹配当前身份的活跃控制器；需要冷启动或换代时借用 `retiring` 门禁将停机与冷启动解耦到后台任务，
    /// 防止调用方写前超时或断线中途 drop 正在拉起的监督器而在 `work_root` 遗留无 `stopped.json` 的目录。
    /// @param config 当前请求冻结配置。@param config_path 私有配置路径。@param wait_deadline 调用方写前等待截止。
    /// @return 持池锁的 `PoolState` 守卫与活跃控制器。
    async fn ensure_controller<'a>(
        self: &'a Arc<Self>,
        config: &SenderConfig,
        config_path: &str,
        wait_deadline: Instant,
    ) -> Result<(MutexGuard<'a, PoolState>, Arc<Controller>), AppError> {
        let identity = controller_identity(config)?;
        loop {
            let mut state = timeout_at(wait_deadline, self.admission())
                .await
                .map_err(|_| unavailable())?;
            let existing = state.controller.clone();
            if let Some(controller) = existing {
                if controller.identity == identity && !controller.closed.load(Ordering::Acquire) {
                    return Ok((state, controller));
                }
                if !controller.ledger.lock().await.active.is_empty() {
                    return Err(AppError::ServiceUnavailable(
                        "AGY原代次仍有活动，请等待收口".into(),
                    ));
                }
            }
            // 等待池锁期间编辑可能已经完成。新进程须使用本代当前容量启动。
            let fresh_config = read_config(config_path)?;
            if controller_identity(&fresh_config)? != identity {
                return Err(unavailable());
            }
            let old = state.controller.take();
            state.retiring = true;
            drop(state);
            let (tx, rx) = oneshot::channel();
            let pool = self.clone();
            let next_identity = identity.clone();
            tokio::spawn(async move {
                if let Some(controller) = old {
                    controller.stop().await;
                }
                let outcome = Self::start_controller(&fresh_config, next_identity).await;
                let result = match outcome {
                    Ok(controller) => {
                        let mut state = pool.state.lock().await;
                        state.controller = Some(controller);
                        state.retiring = false;
                        drop(state);
                        pool.start_reaper();
                        pool.retired.notify_waiters();
                        Ok(())
                    }
                    Err(error) => {
                        let mut state = pool.state.lock().await;
                        state.retiring = false;
                        drop(state);
                        pool.retired.notify_waiters();
                        Err(error)
                    }
                };
                let _ = tx.send(result);
            });
            timeout_at(wait_deadline, rx)
                .await
                .map_err(|_| unavailable())?
                .map_err(|_| unavailable())??;
        }
    }

    async fn start_controller(
        config: &SenderConfig,
        identity: String,
    ) -> Result<Arc<Controller>, AppError> {
        let native = config.agy.as_ref().ok_or_else(unavailable)?;
        let root = PathBuf::from(&native.work_root);
        if requires_reconciliation(&root)? {
            return Err(AppError::ServiceUnavailable(
                "AGY原监督器异常退出，需要环境对账".into(),
            ));
        }
        fs::create_dir_all(&root).map_err(|_| unavailable())?;
        fs::set_permissions(&root, fs::Permissions::from_mode(0o700)).map_err(|_| unavailable())?;
        let generation_root = root.join(Uuid::new_v4().simple().to_string());
        fs::create_dir(&generation_root).map_err(|_| unavailable())?;
        // 仅在子进程尚未拉起前遇到配置/权限错误时清理新建空目录；子进程拉起后交由显式回收分支处理。
        struct UnspawnedDir(Option<PathBuf>);
        impl Drop for UnspawnedDir {
            fn drop(&mut self) {
                if let Some(dir) = self.0.take() {
                    let _ = fs::remove_dir_all(dir);
                }
            }
        }
        let mut unspawned_dir = UnspawnedDir(Some(generation_root.clone()));
        fs::set_permissions(&generation_root, fs::Permissions::from_mode(0o700))
            .map_err(|_| unavailable())?;
        // 管理停机可以清理派生进程，待核对会话仍须保存原作业归属。
        let session_root = Path::new("/native/agy-tui-sessions")
            .join(native.adapter_revision.as_deref().ok_or_else(unavailable)?);
        let path = generation_root.join("supervisor.json");
        write_private(
            &path,
            &json!({"account_id":config.binding.account_id,"environment_id":config.binding.environment_id,
            "environment_generation":config.binding.generation,"binary_path":native.binary_path,
            "source_sha256":native.source_sha256,"session_root":session_root,
            "tui_catalog":native.tui_catalog,"adapter_revision":native.adapter_revision,
            "work_root":generation_root.join("state"),"max_workers":native.max_workers,"memory_mib":native.memory_mib,
            "proxy_url":config.proxy_url,"capture_enabled":false,"capture_root":"/flows/api/agy-prepared"}),
        )?;
        let mut child = Command::new("python3")
            .args([
                "-B",
                "-P",
                "-m",
                "agy_runtime.tui_supervisor",
                "--config",
            ])
            .arg(&path)
            .env_clear()
            .env("PATH", "/usr/local/bin:/usr/bin:/bin")
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .env("TMPDIR", &generation_root)
            .env("AGY_CAPTURE_NATIVE_TLS", "1")
            .env(
                "PYTHONPATH",
                format!("{}:/opt/v3/python:/usr/local/bin", native.module_root),
            )
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()
            .map_err(|_| unavailable())?;
        unspawned_dir.0.take();
        let input = child.stdin.take().ok_or_else(unavailable)?;
        let output = child.stdout.take().ok_or_else(unavailable)?;
        let controller = Arc::new(Controller {
            identity,
            module_root: native.module_root.clone(),
            input: Mutex::new(input),
            child: Mutex::new(child),
            requests: Mutex::new(HashMap::new()),
            ledger: Mutex::new(JobLedger::default()),
            job_done: Arc::new(Notify::new()),
            closed: AtomicBool::new(false),
            tool_handoff: AtomicBool::new(false),
            tool_history_recovery: AtomicBool::new(false),
            text_timeout_recovery: AtomicBool::new(false),
            history_fork: AtomicBool::new(false),
            shadow_session: AtomicBool::new(false),
            credential_relay: AtomicBool::new(false),
            client_cwd_hint: AtomicBool::new(false),
            client_extensions: AtomicBool::new(false),
            byte_budget: Arc::new(Semaphore::new(64 * 1024)),
        });
        let (ready_sender, ready_receiver) = oneshot::channel();
        let weak = Arc::downgrade(&controller);
        let account_id = config.binding.account_id;
        let environment_id = config.binding.environment_id.clone();
        let generation = config.binding.generation;
        let source = native.source_sha256.clone();
        let backend = native.backend();
        let protocol_version = native.protocol_version;
        let expected_revision = native.adapter_revision.clone();
        let tui_catalog = native.tui_catalog.is_some();
        tokio::spawn(async move {
            let mut output = BufReader::new(output);
            let mut ready = Some(ready_sender);
            loop {
                let Ok(Some(line)) = read_bounded_line(&mut output).await else {
                    break;
                };
                let Some(controller) = weak.upgrade() else {
                    break;
                };
                let Ok(mut event) = serde_json::from_slice::<Value>(&line) else {
                    break;
                };
                let observed_source = event["source_sha256"].as_str();
                // 现役发送器仅启动 V2 监督器，每条回执均须自证来源、后端、协议版本及适配修订。
                let identity_matches = observed_source == Some(source.as_str())
                    && event["backend"] == backend
                    && event["protocol_version"] == protocol_version
                    && tui_reply_revision_matches(
                        &event,
                        expected_revision.as_deref(),
                        tui_catalog,
                    );
                if line.len() > 64 * 1024 * 1024
                    || event["protocol"] != "agy-account-supervisor"
                    || event["schema_version"] != 1
                    || event["account_id"].as_i64() != Some(account_id)
                    || event["environment_id"].as_str() != Some(environment_id.as_str())
                    || event["environment_generation"].as_u64() != Some(generation)
                    || !identity_matches
                {
                    break;
                }
                // 只有通过账号、环境和执行体验证的回执才携带发送器确认的身份。
                if observed_source.is_some() {
                    event["backend"] = json!(backend);
                    event["protocol_version"] = json!(protocol_version);
                }
                if event["type"] == "supervisor_ready" {
                    if let Some(sender) = ready.take() {
                        controller.tool_handoff.store(
                            event["tui_tool_handoff"] == true,
                            Ordering::Release,
                        );
                        controller.tool_history_recovery.store(
                            event["tui_tool_history_recovery"] == true,
                            Ordering::Release,
                        );
                        controller.text_timeout_recovery.store(
                            event["tui_text_timeout_recovery"] == true,
                            Ordering::Release,
                        );
                        controller.history_fork.store(
                            event["tui_history_fork"] == true,
                            Ordering::Release,
                        );
                        controller.shadow_session.store(
                            event["tui_shadow_session"] == true,
                            Ordering::Release,
                        );
                        controller.credential_relay.store(
                            event["tui_credential_relay"] == true,
                            Ordering::Release,
                        );
                        controller.client_cwd_hint.store(
                            event["tui_client_cwd_hint"] == true,
                            Ordering::Release,
                        );
                        controller.client_extensions.store(
                            event["tui_client_extensions"] == true,
                            Ordering::Release,
                        );
                        let _ = sender.send(());
                    }
                } else if controller.dispatch(event, line.len()).await.is_err() {
                    break;
                }
            }
            if let Some(controller) = weak.upgrade() {
                controller.closed.store(true, Ordering::Release);
                controller.requests.lock().await.clear();
                controller.job_done.notify_waiters();
                // 确认旧监督器子进程物理退出后再清空活动登记，避免异常关闭后残留 active 永久阻塞新控制器（503）。
                // 若未落盘 stopped.json，后续重建仍由 requires_reconciliation 强制对账。
                let mut child = controller.child.lock().await;
                if child.try_wait().ok().flatten().is_none()
                    && timeout(EXIT_REAP_TIMEOUT, child.wait()).await.is_err()
                {
                    let _ = child.kill().await;
                    let _ = timeout(EXIT_REAP_TIMEOUT, child.wait()).await;
                }
                drop(child);
                controller.ledger.lock().await.active.clear();
                controller.job_done.notify_waiters();
            }
        });
        if timeout(Duration::from_secs(10), ready_receiver)
            .await
            .map_err(|_| ())
            .and_then(|res| res.map_err(|_| ()))
            .is_err()
        {
            // 启动阶段尚未收到 supervisor_ready（零业务作业派发），先确认子进程物理退出再清理本次未就绪目录，
            // 避免冷启动失败遗留无 stopped.json 的目录造成后续持续 503；已就绪后异常退出仍保留对账门禁。
            let mut child = controller.child.lock().await;
            if child.try_wait().ok().flatten().is_none() {
                let _ = child.kill().await;
                let _ = timeout(EXIT_REAP_TIMEOUT, child.wait()).await;
            }
            let exited = child.try_wait().ok().flatten().is_some();
            drop(child);
            if exited {
                let _ = fs::remove_dir_all(&generation_root);
            }
            return Err(unavailable());
        }
        Ok(controller)
    }

    /// 发送独立AGY请求并交付原生私有事件流。@param config 原账号配置。@param config_path 私有配置入口。@param submission 已准入信封。@param deadline 原单调截止。@param operation 冻结的操作。@param session 已按客户隔离的会话键。@param previous_tool_attempt 原工具等待尝试。@param project_text 是否转发已归属的 TUI 正文。@param write_started 物理写入边界输出标记，仅当重复登记或进入 stdin 写出后才置为 true。@return 私有NDJSON响应。
    pub(super) async fn submit(
        self: &Arc<Self>,
        config: &SenderConfig,
        config_path: &str,
        submission: AgySubmission,
        deadline: Instant,
        operation: AgyOperation,
        session: Option<AgySession<'_>>,
        previous_tool_attempt: Option<(&str, Option<&str>)>,
        project_text: bool,
        write_started: &mut bool,
    ) -> Result<Response, AppError> {
        submission.validate(now_ms())?;
        let mut value = json!({"schema_version":1,"type":operation.supervisor_command(),
            "request_id":submission.request.request_id,"account_id":submission.request.account_id,
            "environment_id":submission.request.environment_id,"environment_generation":submission.request.generation,
            "api_token_id":submission.api_token_id,"credential_snapshot":submission.credential_snapshot,
            "model":submission.model,"native_model":submission.native_model,"body":submission.body,
            "deadline_unix_ms":submission.request.deadline_unix_ms,"capture_enabled":submission.capture_enabled});
        match session {
            Some(AgySession::Main(key)) => value["client_session"] = json!(key),
            Some(AgySession::Shadow(key)) if submission.messages_history => {
                value["shadow_session"] = json!(key);
            }
            _ => {}
        }
        if let Some((previous, revision)) = previous_tool_attempt {
            value["previous_tool_attempt"] = json!(previous);
            if let Some(revision) = revision {
                value["previous_tool_revision"] = json!(revision);
            }
        }
        if submission.messages_history {
            value["messages_history"] = Value::Bool(true);
        }
        if submission.tui_tool_followup {
            // 标记是提交信封的一部分，旧内核的严格字段校验会在模型派发前拒绝。
            value["tui_tool_followup"] = Value::Bool(true);
        }
        if submission.tui_tool_history_verified {
            value["tui_tool_history_verified"] = Value::Bool(true);
        }
        if submission.tui_history_fork {
            value["tui_history_fork"] = Value::Bool(true);
        }
        if project_text {
            value["tui_projection"] = Value::Bool(true);
        }
        if !submission.system_prompt_policy.is_disabled() {
            value["system_prompt_policy"] = serde_json::to_value(&submission.system_prompt_policy)
                .map_err(|_| unavailable())?;
        }
        if submission.gif_frames {
            value["gif_frames"] = Value::Bool(true);
        }
        if submission.full_egress {
            value["full_egress"] = Value::Bool(true);
        }
        if submission.disable_safety_filtering {
            value["disable_safety_filtering"] = Value::Bool(true);
        }
        if let Some(compact) = submission.auto_compact_override {
            value["auto_compact_override"] = Value::String(compact);
        }
        if let Some(relay) = submission.credential_relay {
            value["credential_relay"] = serde_json::to_value(relay).map_err(|_| unavailable())?;
        }
        if let Some(cwd) = submission.client_cwd {
            value["client_cwd"] = Value::String(cwd);
        }
        if let Some(offset) = submission.system_prompt_policy.client_extension_offset {
            value["client_extension_offset"] = json!(offset);
        }
        self.run_job(
            config,
            config_path,
            submission.request.request_id,
            submission.api_token_id,
            value,
            deadline,
            write_started,
        )
        .await
    }

    async fn run_job(
        self: &Arc<Self>,
        config: &SenderConfig,
        config_path: &str,
        request_id: String,
        api_token_id: i64,
        mut value: Value,
        deadline: Instant,
        write_started: &mut bool,
    ) -> Result<Response, AppError> {
        let wait_deadline = pre_send_deadline(Instant::now(), deadline);
        let (state, controller) = self
            .ensure_controller(config, config_path, wait_deadline)
            .await?;
        // 只向已声明工具交接能力的原进程传递前一尝试。
        if value.get("previous_tool_attempt").is_some() && !controller.tool_handoff.load(Ordering::Acquire) {
            return Err(unavailable());
        }
        if value.get("tui_tool_history_verified").is_some()
            && !controller.tool_history_recovery.load(Ordering::Acquire)
        {
            // 已部署的旧适配器继续按其本地检查点验证独立追问。
            value
                .as_object_mut()
                .unwrap()
                .remove("tui_tool_history_verified");
        }
        // 旧监督器只认识可写身份，维持辅助轮原有的匿名隔离。
        if value.get("shadow_session").is_some()
            && !controller.shadow_session.load(Ordering::Acquire)
        {
            value.as_object_mut().unwrap().remove("shadow_session");
        }
        if value.get("credential_relay").is_some()
            && !controller.credential_relay.load(Ordering::Acquire)
        {
            // 旧内核仍按原快照运行，新代次只是可选的刷新来源。
            value.as_object_mut().unwrap().remove("credential_relay");
        }
        if value.get("client_cwd").is_some()
            && !controller.client_cwd_hint.load(Ordering::Acquire)
        {
            // 旧内核不支持工作目录纠偏字段，静默剥离以保持滚动升级兼容。
            value.as_object_mut().unwrap().remove("client_cwd");
        }
        if value.get("client_extension_offset").is_some()
            && !controller.client_extensions.load(Ordering::Acquire)
        {
            // 滚动升级期间，旧监督器继续接收已组装的用户消息。
            value
                .as_object_mut()
                .unwrap()
                .remove("client_extension_offset");
        }
        if value.get("tui_history_fork").is_some()
            && !controller.history_fork.load(Ordering::Acquire)
        {
            return Err(AppError::TuiSenderUnavailable(
                "当前 AGY V2 内核未启用独立历史".into(),
            ));
        }
        let (sender, receiver) = mpsc::channel(16);
        {
            let mut requests = controller.requests.lock().await;
            let mut ledger = controller.ledger.lock().await;
            if requests.contains_key(&request_id) || ledger.active.contains_key(&request_id) {
                // 该 request_id 已在途登记，无法证明未发，严格按 uncertain fail-closed。
                *write_started = true;
                return Err(AppError::BadRequest("AGY请求已经登记".into()));
            }
            requests.insert(
                request_id.clone(),
                Subscriber {
                    sender,
                    api_token_id,
                },
            );
            ledger.active.insert(
                request_id.clone(),
                ActiveJob {
                    api_token_id,
                    tool_delivery_event: None,
                    search_result_emitted: false,
                },
            );
        }
        drop(state);
        let guard = CancelOnDrop {
            controller: controller.clone(),
            request_id: request_id.clone(),
            api_token_id,
            complete: Arc::new(AtomicBool::new(false)),
        };
        let now = Instant::now();
        let lock_deadline = pre_send_deadline(now, deadline).min(now + Duration::from_secs(5));
        let write_deadline = deadline.min(now + Duration::from_secs(5));
        match controller
            .send_until(&value, lock_deadline, write_deadline)
            .await
        {
            Ok(()) => {
                // 物理 stdin 写出已完成，后续即便响应构造失败也只能按 uncertain 收口。
                *write_started = true;
            }
            Err(SendError::BeforeWrite(_)) => {
                // 尚未向监督器 stdin 写出任何字节（如取锁超时或已关闭），保持 write_started=false
                // 以便外层发送器写出 `before-send` 响应头，同时同步撤回 active 允许网关安全 restore_unsent()。
                controller.requests.lock().await.remove(&request_id);
                guard.complete.store(true, Ordering::Release);
                controller.ledger.lock().await.active.remove(&request_id);
                controller.job_done.notify_waiters();
                return Err(AppError::TuiSenderUnavailable(
                    "AGY账号执行进程暂不可用".into(),
                ));
            }
            Err(SendError::WriteFailed(error)) => {
                // 已进入 stdin write_all/flush 阶段，监督器可能已收到部分或完整指令，严格按 uncertain fail-closed。
                *write_started = true;
                controller.requests.lock().await.remove(&request_id);
                return Err(error);
            }
        }
        let delivered = guard.complete.clone();
        let stream = ReceiverStream::new(receiver).map(move |(event, _permit)| {
            if event["type"] == "job_finalized" || event["type"] == "rejected" {
                delivered.store(true, Ordering::Release);
            }
            serde_json::to_vec(&event)
                .map(|mut raw| {
                    raw.push(b'\n');
                    Bytes::from(raw)
                })
                .map_err(IoError::other)
        });
        let stream =
            futures_util::stream::unfold((stream, guard), |(mut stream, guard)| async move {
                stream.next().await.map(|item| (item, (stream, guard)))
            });
        Response::builder()
            .status(StatusCode::OK)
            .header("content-type", "application/x-ndjson")
            .body(Body::from_stream(stream))
            .map_err(|_| unavailable())
    }

    /// 读取实际仍在执行或等待工具的请求数。@return 当前物理活动数。
    pub async fn active(&self) -> u64 {
        if let Some(controller) = self.state.lock().await.controller.as_ref() {
            controller.ledger.lock().await.active.len() as u64
        } else {
            0
        }
    }

    /// 按受信配置核对容量控制权限；AGY V2 须停机后调整容量，已退役 V1/1.5.9 内核拒绝在线调容。
    /// @param config_path 私有配置入口。@param authorize 当前请求的绑定校验。@return 固定拒绝结果。
    pub(super) async fn apply_capacity(
        self: &Arc<Self>,
        config_path: &str,
        authorize: impl FnOnce(&SenderConfig) -> Result<(), AppError>,
    ) -> Result<usize, AppError> {
        let _change = self.capacity_lock.lock().await;
        let config = read_config(config_path)?;
        authorize(&config)?;
        let selected = config.agy.as_ref().ok_or_else(unavailable)?;
        if selected.is_tui() && is_active_tui_source(&selected.source_sha256) {
            return Err(AppError::Conflict("AGY V2 环境停止后可调整容量".into()));
        }
        Err(AppError::TuiSenderUnavailable(
            "AGY 1.5.20 / V1 / 1.5.9 请求内核已退役，请切换或重建为 1.6.1 V2".into(),
        ))
    }

    /// 查询已有监督器的实际状态，保持休眠环境。@param config 当前绑定配置。@return 只读资源分项或当前状态。
    pub async fn status(&self, config: &SenderConfig) -> Value {
        let state = self.state.lock().await;
        let Some(controller) = state.controller.as_ref() else {
            let stale = !state.retiring
                && config.agy.as_ref().is_some_and(|agy| {
                    requires_reconciliation(Path::new(&agy.work_root)).unwrap_or(true)
                });
            return json!({"state":if stale {"reconcile"} else {"unprepared"},
                "capacity_protocol":1,"workers":0,"allocated_workers":0,"active":0,"idle_workers":0,
                "selected_backend":config.agy.as_ref().map(|agy| agy.backend()),
                "max_workers":config.agy.as_ref().map(|agy| agy.max_workers)});
        };
        if controller.closed.load(Ordering::Acquire) {
            return json!({"state":"unknown","active":controller.ledger.lock().await.active.len(),
                "selected_backend":config.agy.as_ref().map(|agy| agy.backend())});
        }
        let result = controller
            .query(json!({"schema_version":1,"type":"status"}))
            .await;
        let mut status = result
            .as_ref()
            .map(|event| event["status"].clone())
            .unwrap_or(json!({"state":"unknown"}));
        if let Some(fields) = status.as_object_mut() {
            fields.insert("module_root".into(), json!(controller.module_root));
            fields.insert("selected_backend".into(), json!(config.agy.as_ref().map(|agy| agy.backend())));
            if let Ok(event) = result {
                for field in ["backend", "protocol_version", "source_sha256", "adapter_revision"] {
                    if let Some(value) = event.get(field) {
                        fields.insert(field.into(), value.clone());
                    }
                }
            }
        }
        status
    }
}

/// 核对监督器登记及账号内目录热换后的原轮摘要。
/// @param event 已绑定的监督器回执。@param registered 环境登记摘要。@param catalog 已配置受信目录。@return 摘要是否可接受。
fn tui_reply_revision_matches(event: &Value, registered: Option<&str>, catalog: bool) -> bool {
    let (Some(actual), Some(registered)) = (event["adapter_revision"].as_str(), registered) else {
        return false;
    };
    if actual == registered {
        return true;
    }
    // 有受信目录时，监督器已按账号和清单摘要加载模块。只有归属具体作业的回执可以报告该模块。
    catalog
        && matches!(event["type"].as_str(), Some("native_event" | "job_finalized" | "rejected"))
        && event["request_id"].as_str().is_some_and(|id| Uuid::parse_str(id).is_ok())
        && actual.len() == 64
        && actual.bytes().all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

/// 有界读取私有NDJSON，先限制分配再解析。@param reader 唯一协议读取器。@return 完整行、EOF或协议错误。
async fn read_bounded_line<R: AsyncBufRead + Unpin>(reader: &mut R) -> IoResult<Option<Vec<u8>>> {
    let mut line = Vec::new();
    loop {
        let buffer = reader.fill_buf().await?;
        if buffer.is_empty() {
            return if line.is_empty() {
                Ok(None)
            } else {
                Err(IoError::other("AGY协议提前结束"))
            };
        }
        let end = buffer
            .iter()
            .position(|byte| *byte == b'\n')
            .map(|index| index + 1);
        let count = end.unwrap_or(buffer.len());
        if line.len() + count > 64 * 1024 * 1024 {
            return Err(IoError::other("AGY协议帧超限"));
        }
        line.extend_from_slice(&buffer[..count]);
        reader.consume(count);
        if end.is_some() {
            return Ok(Some(line));
        }
    }
}

#[cfg(test)]
impl AgyPool {
    /// 供跨模块单测在隔离临时目录预置活跃控制器，避免测试触碰宿主机 `/native` 路径。
    /// @param root 临时测试目录。@param config 对应发送器配置（用于计算或替换控制器身份）。
    /// @param match_identity 为 true 时匹配配置身份（用于测试重复活跃 request_id）；为 false 时模拟旧代次身份（用于测试旧代次未收口 503）。
    /// @param active_request_id 预置的活跃作业 ID。@param api_token_id 预置的令牌 ID。@return 无。
    pub(crate) async fn seed_isolated_active_controller_for_test(
        self: &Arc<Self>,
        root: &Path,
        config: &SenderConfig,
        match_identity: bool,
        active_request_id: String,
        api_token_id: i64,
    ) {
        let mut fixture = tests::supervisor_fixture(root);
        fixture.binding = config.binding.clone();
        if let (Some(dst), Some(src)) = (fixture.agy.as_mut(), config.agy.as_ref()) {
            dst.adapter_revision = src.adapter_revision.clone();
        }
        let identity = if match_identity {
            controller_identity(config).unwrap()
        } else {
            format!("old-generation-{}", Uuid::new_v4().simple())
        };
        let controller = Self::start_controller(&fixture, identity).await.unwrap();
        controller.history_fork.store(true, Ordering::Release);
        controller.ledger.lock().await.active.insert(
            active_request_id,
            ActiveJob {
                api_token_id,
                tool_delivery_event: None,
                search_result_emitted: false,
            },
        );
        self.state.lock().await.controller = Some(controller);
    }

    /// 供测试清理预置的隔离监督器进程。@return 无。
    pub(crate) async fn stop_controller_for_test(&self) {
        let controller = self.state.lock().await.controller.take();
        if let Some(controller) = controller {
            controller.ledger.lock().await.active.clear();
            controller.stop().await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::service::agy_contract::{AGY_161_SHA256, AGY_CANDIDATE_SHA256, AGY_SOURCE_SHA256};
    use axum::body::to_bytes;
    use scopeguard::guard;
    use std::env::temp_dir;

    async fn wait_for_marker(path: &Path) {
        timeout(Duration::from_secs(3), async {
            while !path.is_file() {
                sleep(Duration::from_millis(5)).await;
            }
        })
        .await
        .unwrap();
    }

    pub(super) fn supervisor_fixture(root: &Path) -> SenderConfig {
        let package = root.join("agy_runtime");
        fs::create_dir_all(&package).unwrap();
        fs::write(package.join("fixture.py"), "schema = 1").unwrap();
        let revision = "a".repeat(64);
        fs::write(
            package.join("tui_supervisor.py"),
            r#"
from pathlib import Path
import json
import sys
import time
from .fixture import schema

root = Path(__file__).resolve().parents[1]
config = json.loads(Path(sys.argv[-1]).read_text())
state = Path(config['work_root'])
state.mkdir()
binding = {key: config[key] for key in ('account_id', 'environment_id', 'environment_generation',
                                        'source_sha256', 'adapter_revision')}

def emit(kind, **fields):
    print(json.dumps({'type': kind, 'protocol': 'agy-account-supervisor', 'backend': 'agy_tui',
                      'protocol_version': 2, 'schema_version': schema, **binding, **fields}), flush=True)

assert sys.dont_write_bytecode
emit('supervisor_ready')
for line in sys.stdin:
    request = json.loads(line)
    if request['type'] == 'status':
        status = json.loads((root / 'status.json').read_text())
        (root / 'probed').touch()
        while (root / 'hold-status').exists():
            time.sleep(.005)
        emit('status', request_id=request['request_id'], status=status)
    elif request['type'] == 'shutdown':
        (root / 'closing').touch()
        while (root / 'hold-shutdown').exists():
            time.sleep(.005)
        (state / 'stopped.json').write_text('{}')
        break
"#,
        )
        .unwrap();
        fs::write(root.join("status.json"), idle_status().to_string()).unwrap();
        serde_json::from_value(json!({
            "binding":{"account_id":17,"environment_id":"synthetic","generation":2,
                "endpoint":"http://localhost:8091","secret":"synthetic-service-secret-32-bytes","release_id":"synthetic"},
            "proxy_url":"","allowed_origin":"https://cloudcode-pa.googleapis.com",
            "agy":{"protocol_version":2,"backend":"agy_tui","adapter_revision":revision,
                "source_sha256":AGY_161_SHA256,
                "binary_path":"/usr/local/bin/agy-1.6.1","module_root":root,"work_root":root.join("work"),
                "max_workers":1,"memory_mib":0}
        }))
        .unwrap()
    }

    /// 核对发送器在派发前统一拦截 1.5.9、1.5.20-v1 与 1.5.20-v2，同时保留历史配置只读解析能力。@return 无。
    #[test]
    fn controller_identity_rejects_retired_v1_and_159_while_validate_reads_legacy() {
        let revision = "a".repeat(64);
        let module_root = format!("/run/v3/agy-kernels/{revision}");
        let work_root = format!("/native/agy/kernels/{revision}");
        let base = |agy: Value| -> SenderConfig {
            serde_json::from_value(json!({
                "binding":{"account_id":17,"environment_id":"synthetic","generation":2,
                    "endpoint":"http://localhost:8091","secret":"synthetic-service-secret-32-bytes","release_id":"synthetic"},
                "proxy_url":"","allowed_origin":"https://cloudcode-pa.googleapis.com",
                "agy": agy
            }))
            .unwrap()
        };

        let legacy_159 = base(json!({
            "protocol_version": 1, "source_sha256": AGY_SOURCE_SHA256,
            "binary_path": "/usr/local/bin/agy-1.5.9", "module_root": "/opt/v3/python",
            "work_root": "/native/agy", "max_workers": 1, "memory_mib": 0
        }));
        legacy_159.agy.as_ref().unwrap().validate().unwrap();
        let err_159 = controller_identity(&legacy_159).unwrap_err();
        assert!(matches!(err_159, AppError::TuiSenderUnavailable(ref msg) if msg.contains("已退役")));

        let retired_v1 = base(json!({
            "protocol_version": 1, "source_sha256": AGY_CANDIDATE_SHA256,
            "binary_path": "/usr/local/bin/agy-1.5.20", "module_root": module_root,
            "work_root": work_root, "max_workers": 1, "memory_mib": 0
        }));
        retired_v1.agy.as_ref().unwrap().validate().unwrap();
        let err_v1 = controller_identity(&retired_v1).unwrap_err();
        assert!(matches!(err_v1, AppError::TuiSenderUnavailable(ref msg) if msg.contains("已退役")));

        let retired_1520_v2 = base(json!({
            "protocol_version": 2, "backend": "agy_tui", "adapter_revision": revision,
            "source_sha256": AGY_CANDIDATE_SHA256,
            "binary_path": "/usr/local/bin/agy-1.5.20", "module_root": module_root,
            "work_root": work_root, "max_workers": 1, "memory_mib": 0
        }));
        retired_1520_v2.agy.as_ref().unwrap().validate().unwrap();
        let err_1520 = controller_identity(&retired_1520_v2).unwrap_err();
        assert!(matches!(err_1520, AppError::TuiSenderUnavailable(ref msg) if msg.contains("已退役")));

        let active_v2 = base(json!({
            "protocol_version": 2, "backend": "agy_tui", "adapter_revision": revision,
            "source_sha256": AGY_161_SHA256,
            "binary_path": "/usr/local/bin/agy-1.6.1", "module_root": module_root,
            "work_root": work_root, "max_workers": 1, "memory_mib": 0
        }));
        active_v2.agy.as_ref().unwrap().validate().unwrap();
        assert_eq!(controller_identity(&active_v2).unwrap().len(), 64);
    }

    fn idle_status() -> Value {
        json!({"retirable":true,"active":0,"jobs":0,"controls":0,"idle_workers":0,"tool_waiting":0})
    }

    /// 用实际子进程独立核对各监督器能力位协商，旧内核收到的新字段须被静默剥离。@return 无。
    #[tokio::test]
    async fn agy_shadow_key_requires_verified_supervisor_capability() {
        for (shadow_enabled, cwd_enabled, extensions_enabled) in [
            (false, false, false),
            (true, false, false),
            (false, true, false),
            (false, false, true),
            (true, true, true),
        ] {
            let root = guard(
                temp_dir().join(format!("agy-shadow-{}", Uuid::new_v4())),
                |path| {
                    let _ = fs::remove_dir_all(path);
                },
            );
            let mut fixture = supervisor_fixture(&root);
            let native = fixture.agy.as_mut().unwrap();
            let revision = "a".repeat(64);
            native.protocol_version = 2;
            native.backend = Some("agy_tui".into());
            native.adapter_revision = Some(revision.clone());
            native.source_sha256 = AGY_161_SHA256.into();
            native.binary_path = "/usr/local/bin/agy-1.6.1".into();
            fs::write(
                root.join("agy_runtime/tui_supervisor.py"),
                r#"
import json
import sys
from pathlib import Path

config = json.loads(Path(sys.argv[-1]).read_text())
binding = {k: config[k] for k in ('account_id', 'environment_id', 'environment_generation',
                                  'source_sha256', 'adapter_revision')}
binding.update(protocol='agy-account-supervisor', schema_version=1, backend='agy_tui', protocol_version=2)
caps = json.loads(Path(__file__).with_suffix('.caps.json').read_text())
print(json.dumps(dict(binding, type='supervisor_ready', **caps)), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    if request['type'] == 'shutdown':
        break
    print(json.dumps(dict(binding, type='job_finalized', request_id=request['request_id'],
                          received=request)), flush=True)
"#,
            )
            .unwrap();
            let mut caps = serde_json::Map::new();
            if shadow_enabled {
                caps.insert("tui_shadow_session".into(), Value::Bool(true));
            }
            if cwd_enabled {
                caps.insert("tui_client_cwd_hint".into(), Value::Bool(true));
            }
            if extensions_enabled {
                caps.insert("tui_client_extensions".into(), Value::Bool(true));
            }
            fs::write(
                root.join("agy_runtime/tui_supervisor.caps.json"),
                Value::Object(caps).to_string(),
            )
            .unwrap();
            // 池按登记路径核验身份，合成进程只从测试临时目录启动。
            let mut config = fixture.clone();
            let registered = config.agy.as_mut().unwrap();
            registered.module_root = format!("/run/v3/agy-kernels/{revision}");
            registered.work_root = format!("/native/agy/kernels/{revision}");
            let pool = Arc::new(AgyPool::default());
            let controller =
                AgyPool::start_controller(&fixture, controller_identity(&config).unwrap())
                    .await
                    .unwrap();
            pool.state.lock().await.controller = Some(controller);
            let id = Uuid::new_v4().to_string();
            let key = "b".repeat(64);
            let mut write_started = false;
            let response = pool
                .run_job(
                    &config,
                    "",
                    id.clone(),
                    1,
                    json!({"type":"submit","request_id":id,"messages_history":true,"shadow_session":key}),
                    Instant::now() + Duration::from_secs(3),
                    &mut write_started,
                )
                .await
                .unwrap();
            assert!(write_started);
            let body = to_bytes(response.into_body(), usize::MAX).await.unwrap();
            let event: Value = serde_json::from_slice(&body).unwrap();
            let received = &event["received"];
            assert_eq!(received["messages_history"], true);
            assert!(received.get("client_session").is_none());
            assert_eq!(
                received["shadow_session"].as_str(),
                shadow_enabled.then_some(key.as_str())
            );

            // 主会话与 client_cwd 独立核对能力门控，避免与只读影子轮互斥组合混测。
            let cwd_id = Uuid::new_v4().to_string();
            let mut cwd_write_started = false;
            let cwd_response = pool
                .run_job(
                    &config,
                    "",
                    cwd_id.clone(),
                    1,
                    json!({"type":"submit","request_id":cwd_id,"messages_history":true,"client_session":key,
                        "client_cwd":"/root/project/xhgj-ai-workorders","client_extension_offset":2}),
                    Instant::now() + Duration::from_secs(3),
                    &mut cwd_write_started,
                )
                .await
                .unwrap();
            assert!(cwd_write_started);
            let cwd_body = to_bytes(cwd_response.into_body(), usize::MAX)
                .await
                .unwrap();
            let cwd_event: Value = serde_json::from_slice(&cwd_body).unwrap();
            assert_eq!(
                cwd_event["received"]["client_cwd"].as_str(),
                cwd_enabled.then_some("/root/project/xhgj-ai-workorders")
            );
            assert_eq!(
                cwd_event["received"]["client_extension_offset"].as_u64(),
                extensions_enabled.then_some(2)
            );
            pool.shutdown_idle().await;
        }
    }

    /// 实际关闭高 RSS 子进程，新准入等停止回执后复用同一配置。@return 无。
    #[tokio::test]
    async fn fully_idle_supervisor_stops_outside_pool_and_rebuilds() {
        let root = guard(
            temp_dir().join(format!("agy-reap-{}", Uuid::new_v4())),
            |path| {
                let _ = fs::remove_dir_all(path);
            },
        );
        let config = supervisor_fixture(&root);
        let pool = Arc::new(AgyPool::default());
        let old = AgyPool::start_controller(&config, "synthetic".into())
            .await
            .unwrap();
        pool.state.lock().await.controller = Some(old.clone());
        let (pid, rss) = old.resident_bytes().await.unwrap();
        assert!(rss > 0);
        fs::write(root.join("hold-shutdown"), []).unwrap();
        let reaping = {
            let pool = pool.clone();
            tokio::spawn(async move { pool.reap_idle_supervisor(0).await })
        };
        wait_for_marker(&root.join("closing")).await;
        assert_eq!(pool.status(&config).await["state"], "unprepared");
        let next = {
            let pool = pool.clone();
            let config = config.clone();
            tokio::spawn(async move {
                let mut state = pool.admission().await;
                let fresh = AgyPool::start_controller(&config, "synthetic".into())
                    .await
                    .unwrap();
                state.controller = Some(fresh.clone());
                fresh
            })
        };
        assert!(
            timeout(Duration::from_millis(25), pool.admission())
                .await
                .is_err()
        );
        fs::remove_file(root.join("hold-shutdown")).unwrap();
        reaping.await.unwrap();
        let fresh = next.await.unwrap();
        assert!(old.child.lock().await.try_wait().unwrap().is_some());
        assert!(old.resident_bytes().await.is_none());
        assert_ne!(fresh.resident_bytes().await.unwrap().0, pid);
        assert_eq!(old.identity, fresh.identity);
        assert!(!root.join("agy_runtime/__pycache__").exists());
        pool.shutdown_idle().await;
    }

    /// RSS、双侧忙碌状态和探测期间已经结束的请求分别保护原监督器。@return 无。
    #[tokio::test]
    async fn incomplete_or_stale_idle_proof_keeps_supervisor() {
        let root = guard(
            temp_dir().join(format!("agy-reap-{}", Uuid::new_v4())),
            |path| {
                let _ = fs::remove_dir_all(path);
            },
        );
        let config = supervisor_fixture(&root);
        let pool = Arc::new(AgyPool::default());
        let controller = AgyPool::start_controller(&config, "synthetic".into())
            .await
            .unwrap();
        pool.state.lock().await.controller = Some(controller.clone());
        pool.reap_idle_supervisor(u64::MAX).await;
        assert!(!root.join("probed").exists());

        controller.ledger.lock().await.active.insert(
            "active".into(),
            ActiveJob {
                api_token_id: 1,
                tool_delivery_event: None,
                search_result_emitted: false,
            },
        );
        pool.reap_idle_supervisor(0).await;
        assert!(!root.join("probed").exists());
        controller.ledger.lock().await.active.clear();
        let (sender, _receiver) = mpsc::channel(1);
        controller.requests.lock().await.insert(
            "control".into(),
            Subscriber {
                sender,
                api_token_id: 0,
            },
        );
        pool.reap_idle_supervisor(0).await;
        assert!(!root.join("probed").exists());
        controller.requests.lock().await.clear();

        for key in [
            "active",
            "jobs",
            "controls",
            "idle_workers",
            "tool_waiting",
            "retirable",
        ] {
            let mut status = idle_status();
            status[key] = if key == "retirable" {
                Value::Null
            } else {
                json!(1)
            };
            fs::write(root.join("status.json"), status.to_string()).unwrap();
            pool.reap_idle_supervisor(0).await;
            assert!(pool.state.lock().await.controller.is_some(), "{key}");
        }

        fs::write(root.join("status.json"), idle_status().to_string()).unwrap();
        {
            let _capacity = pool.capacity_lock.lock().await;
            pool.reap_idle_supervisor(0).await;
        }
        assert!(pool.state.lock().await.controller.is_some());
        fs::remove_file(root.join("probed")).unwrap();
        fs::write(root.join("hold-status"), []).unwrap();
        let reaping = {
            let pool = pool.clone();
            tokio::spawn(async move { pool.reap_idle_supervisor(0).await })
        };
        wait_for_marker(&root.join("probed")).await;
        {
            let _admission = pool.admission().await;
            controller.ledger.lock().await.active.insert(
                "in-window".into(),
                ActiveJob {
                    api_token_id: 1,
                    tool_delivery_event: None,
                    search_result_emitted: false,
                },
            );
        }
        controller
            .dispatch(json!({"type":"job_finalized","request_id":"in-window"}), 64)
            .await
            .unwrap();
        fs::remove_file(root.join("hold-status")).unwrap();
        reaping.await.unwrap();
        assert!(Arc::ptr_eq(
            pool.state.lock().await.controller.as_ref().unwrap(),
            &controller
        ));
        assert!(!root.join("closing").exists());

        controller.stop().await;
        controller.closed.store(false, Ordering::Release);
        pool.reap_idle_supervisor(0).await;
        assert!(pool.state.lock().await.controller.is_some());
    }

    /// 目录热换只允许原作业报告另一个适配摘要，就绪仍核对环境登记。@return 无。
    #[test]
    fn tui_catalog_revisions_are_scoped_to_owned_jobs() {
        let registered = "a".repeat(64);
        let actual = "b".repeat(64);
        let mut receipt = json!({
            "type": "supervisor_ready", "adapter_revision": actual, "request_id": Uuid::new_v4().to_string()
        });
        assert!(!tui_reply_revision_matches(&receipt, Some(&registered), true));
        receipt["type"] = json!("native_event");
        assert!(!tui_reply_revision_matches(&receipt, Some(&registered), false));
        assert!(tui_reply_revision_matches(&receipt, Some(&registered), true));
        receipt["request_id"] = Value::Null;
        assert!(!tui_reply_revision_matches(&receipt, Some(&registered), true));
        receipt["type"] = json!("supervisor_ready");
        receipt["adapter_revision"] = json!(registered);
        assert!(tui_reply_revision_matches(&receipt, Some(&registered), true));
    }

    /// 原监督器缺失、关闭或不认识前一作业时，报告工具轮丢失。@return 无。
    #[tokio::test]
    async fn finish_tools_reports_a_missing_original_turn() {
        let mut child = Command::new("cat")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .kill_on_drop(true)
            .spawn()
            .unwrap();
        let input = child.stdin.take().unwrap();
        let mut output = BufReader::new(child.stdout.take().unwrap());
        let controller = Arc::new(Controller {
            identity: "synthetic".into(),
            module_root: "synthetic".into(),
            input: Mutex::new(input),
            child: Mutex::new(child),
            requests: Mutex::new(HashMap::new()),
            ledger: Mutex::new(JobLedger::default()),
            job_done: Arc::new(Notify::new()),
            closed: AtomicBool::new(false),
            tool_handoff: AtomicBool::new(false),
            tool_history_recovery: AtomicBool::new(false),
            text_timeout_recovery: AtomicBool::new(false),
            history_fork: AtomicBool::new(false),
            shadow_session: AtomicBool::new(false),
            credential_relay: AtomicBool::new(false),
            client_cwd_hint: AtomicBool::new(false),
            client_extensions: AtomicBool::new(false),
            byte_budget: Arc::new(Semaphore::new(1)),
        });
        let pool = AgyPool {
            state: Mutex::new(PoolState {
                controller: Some(controller.clone()),
                ..PoolState::default()
            }),
            ..AgyPool::default()
        };
        let completion = |request_id: &str| -> AgyToolCompletion {
            serde_json::from_value(json!({
                "request": {"account_id": 7, "environment_id": "synthetic", "generation": 1,
                    "request_id": request_id, "deadline_unix_ms": now_ms() + 5_000, "method": "POST",
                    "target_url": "https://cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
                    "headers": [], "preserve_header_casing": false},
                "api_token_id": 7, "previous_request_id": Uuid::new_v4().to_string(),
                "body": {"contents": []}
            }))
            .unwrap()
        };
        let deadline = || Instant::now() + Duration::from_secs(5);
        for (code, missing) in [
            ("previous_tool_turn_missing", true),
            ("tool_completion_failed", false),
        ] {
            let request_id = Uuid::new_v4().to_string();
            let finishing = pool.finish_tools(completion(&request_id), deadline());
            let reply = async {
                let line = timeout(Duration::from_secs(1), read_bounded_line(&mut output))
                    .await
                    .unwrap()
                    .unwrap()
                    .unwrap();
                assert_eq!(
                    serde_json::from_slice::<Value>(&line).unwrap()["type"],
                    "finish_tools"
                );
                controller
                    .dispatch(
                        json!({"type":"control_error","request_id":request_id,"code":code}),
                        128,
                    )
                    .await
                    .unwrap();
            };
            let (result, ()) = tokio::join!(finishing, reply);
            assert_eq!(
                matches!(result, Err(AppError::AgyToolTurnMissing)),
                missing,
                "{code}"
            );
            assert_eq!(
                matches!(result, Err(AppError::ServiceUnavailable(_))),
                !missing,
                "{code}"
            );
        }
        let request_id = Uuid::new_v4().to_string();
        controller.closed.store(true, Ordering::Release);
        assert!(matches!(
            pool.finish_tools(completion(&request_id), deadline()).await,
            Err(AppError::AgyToolTurnMissing)
        ));
        pool.state.lock().await.controller = None;
        assert!(matches!(
            pool.finish_tools(completion(&request_id), deadline()).await,
            Err(AppError::AgyToolTurnMissing)
        ));
        let mut invalid = completion(&request_id);
        invalid.api_token_id = 0;
        assert!(matches!(
            pool.finish_tools(invalid, deadline()).await,
            Err(AppError::BadRequest(_))
        ));
    }

    /// 取消只交给原监督器，活动直到真实终态才释放。@return 无。
    #[tokio::test]
    async fn cancel_checks_owner_and_keeps_activity_until_supervisor_finalizes() {
        let mut child = Command::new("cat")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .kill_on_drop(true)
            .spawn()
            .unwrap();
        let input = child.stdin.take().unwrap();
        let mut output = BufReader::new(child.stdout.take().unwrap());
        let (sender, mut receiver) = mpsc::channel(1);
        let request_id = Uuid::new_v4().to_string();
        let controller = Arc::new(Controller {
            identity: "synthetic".into(),
            module_root: "synthetic".into(),
            input: Mutex::new(input),
            child: Mutex::new(child),
            requests: Mutex::new(HashMap::from([(
                request_id.clone(),
                Subscriber {
                    sender,
                    api_token_id: 7,
                },
            )])),
            ledger: Mutex::new(JobLedger {
                active: HashMap::from([(
                    request_id.clone(),
                    ActiveJob {
                        api_token_id: 7,
                        tool_delivery_event: None,
                        search_result_emitted: false,
                    },
                )]),
                finalized: HashMap::new(),
            }),
            job_done: Arc::new(Notify::new()),
            closed: AtomicBool::new(false),
            tool_handoff: AtomicBool::new(false),
            tool_history_recovery: AtomicBool::new(false),
            text_timeout_recovery: AtomicBool::new(false),
            history_fork: AtomicBool::new(false),
            shadow_session: AtomicBool::new(false),
            credential_relay: AtomicBool::new(false),
            client_cwd_hint: AtomicBool::new(false),
            client_extensions: AtomicBool::new(false),
            byte_budget: Arc::new(Semaphore::new(1)),
        });
        let pool = AgyPool {
            state: Mutex::new(PoolState {
                controller: Some(controller.clone()),
                ..PoolState::default()
            }),
            ..AgyPool::default()
        };

        assert!(matches!(
            pool.cancel(&request_id, 8, true).await,
            Err(AppError::Unauthorized)
        ));
        pool.cancel(&request_id, 7, true).await.unwrap();
        let line = timeout(Duration::from_secs(1), read_bounded_line(&mut output))
            .await
            .unwrap()
            .unwrap()
            .unwrap();
        assert_eq!(
            serde_json::from_slice::<Value>(&line).unwrap(),
            json!({"schema_version":1,"type":"cancel","request_id":request_id,"api_token_id":7})
        );
        controller
            .text_timeout_recovery
            .store(true, Ordering::Release);
        pool.cancel(&request_id, 7, true).await.unwrap();
        let line = timeout(Duration::from_secs(1), read_bounded_line(&mut output))
            .await
            .unwrap()
            .unwrap()
            .unwrap();
        assert_eq!(
            serde_json::from_slice::<Value>(&line).unwrap(),
            json!({"schema_version":1,"type":"cancel","request_id":request_id,"api_token_id":7,
                "first_output_timeout":true})
        );
        assert_eq!(pool.active().await, 1);

        let finalized =
            json!({"type":"job_finalized","request_id":request_id,"status":"cancelled"});
        controller.dispatch(finalized.clone(), 128).await.unwrap();
        assert_eq!(pool.active().await, 0);
        assert_eq!(receiver.recv().await.unwrap().0, finalized);
    }

    /// finish_tools 遇到 PDF 限额、缺渲染依赖与坏媒体控制错误时，原样通过 input_rejection 透传给网关。@return 无。
    #[tokio::test]
    async fn finish_tools_passes_through_pdf_rejection_and_unavailable_codes() {
        let mut child = Command::new("cat")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .kill_on_drop(true)
            .spawn()
            .unwrap();
        let input = child.stdin.take().unwrap();
        let mut output = BufReader::new(child.stdout.take().unwrap());
        let controller = Arc::new(Controller {
            identity: "synthetic".into(),
            module_root: "synthetic".into(),
            input: Mutex::new(input),
            child: Mutex::new(child),
            requests: Mutex::new(HashMap::new()),
            ledger: Mutex::new(JobLedger::default()),
            job_done: Arc::new(Notify::new()),
            closed: AtomicBool::new(false),
            tool_handoff: AtomicBool::new(false),
            tool_history_recovery: AtomicBool::new(false),
            text_timeout_recovery: AtomicBool::new(false),
            history_fork: AtomicBool::new(false),
            shadow_session: AtomicBool::new(false),
            credential_relay: AtomicBool::new(false),
            client_cwd_hint: AtomicBool::new(false),
            client_extensions: AtomicBool::new(false),
            byte_budget: Arc::new(Semaphore::new(1)),
        });
        let pool = AgyPool {
            state: Mutex::new(PoolState {
                controller: Some(controller.clone()),
                ..PoolState::default()
            }),
            ..AgyPool::default()
        };
        let deadline = || Instant::now() + Duration::from_secs(5);
        for code in [
            "pdf_conversion_limit:/body/contents/2/parts/0/functionResponse/response/result/1/source/data",
            "agy_pdf_renderer_unavailable",
            "invalid_gemini_media",
            "invalid_gemini_png",
        ] {
            let request_id = Uuid::new_v4().to_string();
            let completion: AgyToolCompletion = serde_json::from_value(json!({
                "request": {"account_id": 7, "environment_id": "synthetic", "generation": 1,
                    "request_id": request_id, "deadline_unix_ms": now_ms() + 5_000, "method": "POST",
                    "target_url": "https://cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
                    "headers": [], "preserve_header_casing": false},
                "api_token_id": 7, "previous_request_id": Uuid::new_v4().to_string(),
                "body": {"contents": []}
            }))
            .unwrap();
            let finishing = pool.finish_tools(completion, deadline());
            let reply = async {
                let _ = timeout(Duration::from_secs(1), read_bounded_line(&mut output))
                    .await
                    .unwrap()
                    .unwrap()
                    .unwrap();
                controller
                    .dispatch(
                        json!({"type":"control_error","request_id":request_id,"code":code}),
                        256,
                    )
                    .await
                    .unwrap();
            };
            let (result, ()) = tokio::join!(finishing, reply);
            assert_eq!(result.unwrap(), json!({"input_rejection": code}), "{code}");
        }
    }

    /// 流订阅已摘除后取消仍按 active 归属校验（防误返 401），终态对账同步带回送达证明与搜索状态，且锁竞争/背压严守统一截止。@return 无。
    #[tokio::test]
    async fn cancel_after_subscriber_drop_reconciles_proofs_and_respects_unified_budget() {
        let mut child = Command::new("cat")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .kill_on_drop(true)
            .spawn()
            .unwrap();
        let input = child.stdin.take().unwrap();
        let mut output = BufReader::new(child.stdout.take().unwrap());
        let request_id = Uuid::new_v4().to_string();
        let previous_id = Uuid::new_v4().to_string();
        let controller = Arc::new(Controller {
            identity: "synthetic".into(),
            module_root: "synthetic".into(),
            input: Mutex::new(input),
            child: Mutex::new(child),
            // 刻意不放入 requests，模拟私有流背压摘除或客户端先断开后 active 仍存在。
            requests: Mutex::new(HashMap::new()),
            ledger: Mutex::new(JobLedger {
                active: HashMap::from([(
                    request_id.clone(),
                    ActiveJob {
                        api_token_id: 11,
                        tool_delivery_event: None,
                        search_result_emitted: false,
                    },
                )]),
                finalized: HashMap::new(),
            }),
            job_done: Arc::new(Notify::new()),
            closed: AtomicBool::new(false),
            tool_handoff: AtomicBool::new(false),
            tool_history_recovery: AtomicBool::new(false),
            text_timeout_recovery: AtomicBool::new(false),
            history_fork: AtomicBool::new(false),
            shadow_session: AtomicBool::new(false),
            credential_relay: AtomicBool::new(false),
            client_cwd_hint: AtomicBool::new(false),
            client_extensions: AtomicBool::new(false),
            byte_budget: Arc::new(Semaphore::new(1)),
        });
        let pool = Arc::new(AgyPool {
            state: Mutex::new(PoolState {
                controller: Some(controller.clone()),
                ..PoolState::default()
            }),
            ..AgyPool::default()
        });

        // 1. 错误令牌仍严格 401；原令牌在 requests 已清空时不再误报 401，并成功写出 cancel。
        assert!(matches!(
            pool.cancel(&request_id, 99, false).await,
            Err(AppError::Unauthorized)
        ));
        pool.cancel(&request_id, 11, false).await.unwrap();
        let line = timeout(Duration::from_secs(1), read_bounded_line(&mut output))
            .await
            .unwrap()
            .unwrap()
            .unwrap();
        assert_eq!(serde_json::from_slice::<Value>(&line).unwrap()["type"], "cancel");

        // 2. 锁竞争（stdin 管道被长期占用或池锁占用）时，cancel_await_finalized 严守统一截止并在预算内返回 Closing。
        let started = Instant::now();
        {
            let _hold_input = controller.input.lock().await;
            let outcome = pool
                .cancel_await_finalized(&request_id, 11, false, Duration::from_millis(80))
                .await
                .unwrap();
            assert!(matches!(outcome, AgyCancelOutcome::Closing));
        }
        assert!(started.elapsed() < Duration::from_millis(400));

        // 3. 监督器先后送出 tool_results_delivered、search_result 与 job_finalized 后，对账立即返回全部已裁剪证明并拦住异令牌。
        controller
            .dispatch(
                json!({
                    "protocol": "agy-account-supervisor",
                    "schema_version": 1,
                    "type": "native_event",
                    "request_id": request_id,
                    "account_id": 17,
                    "environment_id": "env-1",
                    "environment_generation": 2,
                    "backend": "agy_tui",
                    "protocol_version": 2,
                    "adapter_revision": "a".repeat(64),
                    "credential_generation": 5,
                    "event": {
                        "type": "tool_results_delivered",
                        "previous_request_id": previous_id,
                    }
                }),
                256,
            )
            .await
            .unwrap();
        controller
            .dispatch(
                json!({
                    "type": "search_result",
                    "request_id": request_id,
                    "result": {"sources": [], "usage": {}}
                }),
                128,
            )
            .await
            .unwrap();
        controller
            .dispatch(
                json!({
                    "protocol": "agy-account-supervisor",
                    "schema_version": 1,
                    "type": "job_finalized",
                    "request_id": request_id,
                    "account_id": 17,
                    "environment_id": "env-1",
                    "environment_generation": 2,
                    "backend": "agy_tui",
                    "protocol_version": 2,
                    "adapter_revision": "a".repeat(64),
                    "credential_generation": 5,
                    "status": "cancelled",
                    "tool_history_ready": true,
                    "extra_bloated_field": "should-be-pruned"
                }),
                256,
            )
            .await
            .unwrap();

        assert!(matches!(
            pool.cancel_await_finalized(&request_id, 99, false, Duration::from_millis(200))
                .await,
            Err(AppError::Unauthorized)
        ));
        let outcome = pool
            .cancel_await_finalized(&request_id, 11, false, Duration::from_millis(200))
            .await
            .unwrap();
        let AgyCancelOutcome::Finalized {
            event,
            tool_delivery_event,
            search_result_emitted,
        } = outcome
        else {
            panic!("已落缓存的终态应立即返回 Finalized");
        };
        assert_eq!(event["status"], "cancelled");
        assert_eq!(event["tool_history_ready"], true);
        assert!(event.get("extra_bloated_field").is_none());
        assert_eq!(
            tool_delivery_event.as_ref().unwrap()["event"]["previous_request_id"],
            previous_id
        );
        assert!(search_result_emitted);
    }

    /// 监督器 stdout 异常退出后确认子进程回收、释放残留 active 并唤醒对账等待者返回 Closed，避免永久 503。@return 无。
    #[tokio::test]
    async fn abnormal_supervisor_exit_reaps_child_clears_active_and_returns_closed() {
        let root = temp_dir().join(format!("agy-abnormal-exit-{}", Uuid::new_v4().simple()));
        let _cleanup = guard(root.clone(), |path| {
            let _ = fs::remove_dir_all(path);
        });
        let config = supervisor_fixture(&root);
        let package = root.join("agy_runtime");
        fs::write(
            package.join("tui_supervisor.py"),
            r#"
from pathlib import Path
import json
import sys
from .fixture import schema

config = json.loads(Path(sys.argv[-1]).read_text())
state = Path(config['work_root'])
state.mkdir()
binding = {key: config[key] for key in ('account_id', 'environment_id', 'environment_generation',
                                        'source_sha256', 'adapter_revision')}
print(json.dumps({'type': 'supervisor_ready', 'protocol': 'agy-account-supervisor', 'backend': 'agy_tui',
                  'protocol_version': 2, 'schema_version': schema, **binding}), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    if req['type'] == 'cancel':
        # 模拟收到取消后不发 job_finalized 直接异常崩溃退出。
        sys.exit(1)
"#,
        )
        .unwrap();

        let pool = Arc::new(AgyPool::default());
        let controller = AgyPool::start_controller(&config, "synthetic".into())
            .await
            .unwrap();
        let request_id = Uuid::new_v4().to_string();
        controller.ledger.lock().await.active.insert(
            request_id.clone(),
            ActiveJob {
                api_token_id: 7,
                tool_delivery_event: None,
                search_result_emitted: false,
            },
        );
        pool.state.lock().await.controller = Some(controller.clone());

        let outcome = pool
            .cancel_await_finalized(&request_id, 7, false, Duration::from_secs(3))
            .await
            .unwrap();
        assert!(matches!(outcome, AgyCancelOutcome::Closed));
        timeout(Duration::from_secs(3), async {
            while pool.active().await != 0 {
                sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .expect("异常退出回收子进程后应释放 active，不再永久卡死 503");
    }

    /// 核对 P1-1 与 P1-2：并发对账与终态写入在统一账本锁下零空窗（绝不误返 Unknown），
    /// 且普通提交在获取 stdin 锁超时（写前失败）时同步清零 active 不泄漏。@return 无。
    #[tokio::test]
    async fn atomic_handoff_never_returns_unknown_and_prewrite_lock_timeout_clears_active() {
        let root = temp_dir().join(format!("agy-p1-atomic-{}", Uuid::new_v4().simple()));
        let _cleanup = guard(root.clone(), |path| {
            let _ = fs::remove_dir_all(path);
        });
        let config = supervisor_fixture(&root);
        let revision = "a".repeat(64);
        let mut valid_config = config.clone();
        if let Some(agy) = valid_config.agy.as_mut() {
            agy.module_root = format!("/run/v3/agy-kernels/{revision}");
            agy.work_root = format!("/native/agy/kernels/{revision}");
        }
        let config_path = root.join("sender.json");
        fs::write(&config_path, serde_json::to_vec(&valid_config).unwrap()).unwrap();
        let pool = Arc::new(AgyPool::default());
        let identity = controller_identity(&valid_config).unwrap();
        let controller = AgyPool::start_controller(&config, identity).await.unwrap();
        pool.state.lock().await.controller = Some(controller.clone());

        // 1. P1-2：持 stdin 锁阻塞 run_job 至截止，触发 SendError::BeforeWrite，确认 active 与 requests 均归零。
        {
            let _hold_stdin = controller.input.lock().await;
            let req_id = Uuid::new_v4().to_string();
            let mut write_started = false;
            let result = pool
                .run_job(
                    &valid_config,
                    config_path.to_str().unwrap(),
                    req_id.clone(),
                    15,
                    json!({"schema_version": 1, "type": "submit", "request_id": req_id}),
                    Instant::now() + Duration::from_millis(60),
                    &mut write_started,
                )
                .await;
            assert!(!write_started, "写前取 stdin 锁超时绝不能置位 write_started");
            assert!(
                matches!(result, Err(AppError::TuiSenderUnavailable(_))),
                "取 stdin 锁超时（确定写前失败）应返回 TuiSenderUnavailable 以触发 before-send 契约"
            );
            assert_eq!(pool.active().await, 0, "写前失败必须同步撤回 active，禁止泄漏");
            assert!(controller.requests.lock().await.is_empty());
        }

        // 2. P1-1：高频并发交错执行 dispatch(job_finalized) 与 cancel_await_finalized，任何一轮都绝不能落入 Unknown 空窗。
        for _ in 0..32 {
            let req_id = Uuid::new_v4().to_string();
            controller.ledger.lock().await.active.insert(
                req_id.clone(),
                ActiveJob {
                    api_token_id: 21,
                    tool_delivery_event: None,
                    search_result_emitted: false,
                },
            );
            let pool_reconcile = pool.clone();
            let ctrl_dispatch = controller.clone();
            let req_for_dispatch = req_id.clone();
            let req_for_reconcile = req_id.clone();
            let dispatch_task = tokio::spawn(async move {
                tokio::task::yield_now().await;
                ctrl_dispatch
                    .dispatch(
                        json!({
                            "type": "job_finalized",
                            "request_id": req_for_dispatch,
                            "status": "cancelled",
                            "tool_history_ready": true
                        }),
                        128,
                    )
                    .await
                    .unwrap();
            });
            let reconcile_task = tokio::spawn(async move {
                pool_reconcile
                    .cancel_await_finalized(&req_for_reconcile, 21, false, Duration::from_secs(2))
                    .await
                    .unwrap()
            });
            let (dispatch_res, reconcile_res) = tokio::join!(dispatch_task, reconcile_task);
            dispatch_res.unwrap();
            let outcome = reconcile_res.unwrap();
            assert!(
                matches!(outcome, AgyCancelOutcome::Finalized { .. }),
                "统一账本锁原子移交下绝不应出现 Unknown 空窗，实际={outcome:?}"
            );
        }
        controller.stop().await;
    }

    /// 核对写前边界标记与写前截止余量：
    /// 1) requires_reconciliation、旧代次仍有活动、启动失败均保持 write_started=false（触发 before-send）；
    /// 2) 重复活跃 request_id 与进入 stdin 写入后的 BrokenPipe（WriteFailed）均严格置位 write_started=true（触发 uncertain）。
    /// @return 无。
    #[tokio::test]
    async fn pre_send_write_boundary_distinguishes_before_write_from_uncertain() {
        // 1. 核对 pre_send_deadline 对长/短/极短预算的回包余量计算。
        let now = Instant::now();
        assert_eq!(
            pre_send_deadline(now, now + Duration::from_secs(120))
                .saturating_duration_since(now),
            Duration::from_secs(118)
        );
        assert_eq!(
            pre_send_deadline(now, now + Duration::from_secs(4)).saturating_duration_since(now),
            Duration::from_secs(3)
        );
        assert_eq!(
            pre_send_deadline(now, now + Duration::from_millis(60)).saturating_duration_since(now),
            Duration::from_millis(45)
        );

        let root = std::env::temp_dir().join(format!("agy-before-send-{}", Uuid::new_v4()));
        fs::create_dir_all(&root).unwrap();
        struct Cleanup(PathBuf);
        impl Drop for Cleanup {
            fn drop(&mut self) {
                let _ = fs::remove_dir_all(&self.0);
            }
        }
        let _cleanup = Cleanup(root.clone());

        let revision = "a".repeat(64);
        let config = supervisor_fixture(&root);
        let mut valid_config = config.clone();
        if let Some(agy) = valid_config.agy.as_mut() {
            agy.module_root = format!("/run/v3/agy-kernels/{revision}");
            agy.work_root = format!("/native/agy/kernels/{revision}");
        }
        let config_path = root.join("sender.json");
        fs::write(&config_path, serde_json::to_vec(&valid_config).unwrap()).unwrap();

        // 2. 复现线上 requires_reconciliation：work_root 存在无 stopped.json 的残留 supervisor.json。
        let dirty_work = root.join("dirty-work");
        let dirty_gen = dirty_work.join("0123456789abcdef0123456789abcdef");
        fs::create_dir_all(&dirty_gen).unwrap();
        fs::write(dirty_gen.join("supervisor.json"), b"{}").unwrap();
        let mut dirty_cfg = config.clone();
        dirty_cfg.agy.as_mut().unwrap().work_root = dirty_work.to_string_lossy().into_owned();
        let err_reconcile = AgyPool::start_controller(&dirty_cfg, "id-dirty".into())
            .await
            .err()
            .expect("缺少 stopped.json 必须触发 requires_reconciliation 拒绝");
        assert!(matches!(
            err_reconcile,
            AppError::ServiceUnavailable(ref msg) if msg.contains("需要环境对账")
        ));

        // 3. 核对旧代次仍有活动（AGY原代次仍有活动）保持 write_started=false。
        let pool = Arc::new(AgyPool::default());
        let old_identity = "old-identity".to_string();
        let controller = AgyPool::start_controller(&config, old_identity).await.unwrap();
        let existing_req = Uuid::new_v4().to_string();
        controller.ledger.lock().await.active.insert(
            existing_req.clone(),
            ActiveJob {
                api_token_id: 9,
                tool_delivery_event: None,
                search_result_emitted: false,
            },
        );
        pool.state.lock().await.controller = Some(controller.clone());
        let mut write_started = false;
        let err_active = pool
            .run_job(
                &valid_config,
                config_path.to_str().unwrap(),
                Uuid::new_v4().to_string(),
                9,
                json!({"schema_version": 1, "type": "submit"}),
                Instant::now() + Duration::from_secs(5),
                &mut write_started,
            )
            .await
            .unwrap_err();
        assert!(matches!(
            err_active,
            AppError::ServiceUnavailable(ref msg) if msg.contains("原代次仍有活动")
        ));
        assert!(!write_started, "旧代次仍有活动属于写前拒绝，绝不能置位 write_started");
        controller.stop().await;

        // 4. 核对重复活跃 request_id 严格置位 write_started=true（fail-closed uncertain）。
        let pool_dup = Arc::new(AgyPool::default());
        let identity = controller_identity(&valid_config).unwrap();
        let ctrl_dup = AgyPool::start_controller(&config, identity).await.unwrap();
        let dup_id = Uuid::new_v4().to_string();
        ctrl_dup.ledger.lock().await.active.insert(
            dup_id.clone(),
            ActiveJob {
                api_token_id: 9,
                tool_delivery_event: None,
                search_result_emitted: false,
            },
        );
        pool_dup.state.lock().await.controller = Some(ctrl_dup.clone());
        let mut dup_started = false;
        let err_dup = pool_dup
            .run_job(
                &valid_config,
                config_path.to_str().unwrap(),
                dup_id.clone(),
                9,
                json!({"schema_version": 1, "type": "submit", "request_id": dup_id}),
                Instant::now() + Duration::from_secs(5),
                &mut dup_started,
            )
            .await
            .unwrap_err();
        assert!(matches!(err_dup, AppError::BadRequest(_)));
        assert!(dup_started, "重复 request_id 必须按 uncertain fail-closed");
        ctrl_dup.ledger.lock().await.active.clear();
        ctrl_dup.stop().await;

        // 5. 核对进入 stdin write_all 后触发 BrokenPipe（SendError::WriteFailed）时严格置位 write_started=true。
        let broken_root = root.join("broken-stdin");
        let broken_pkg = broken_root.join("agy_runtime");
        fs::create_dir_all(&broken_pkg).unwrap();
        fs::write(
            broken_pkg.join("tui_supervisor.py"),
            r#"
from pathlib import Path
import json, os, sys, time
config = json.loads(Path(sys.argv[-1]).read_text())
Path(config['work_root']).mkdir(parents=True, exist_ok=True)
binding = {key: config[key] for key in ('account_id', 'environment_id', 'environment_generation',
                                        'source_sha256', 'adapter_revision')}
print(json.dumps({'type': 'supervisor_ready', 'protocol': 'agy-account-supervisor', 'backend': 'agy_tui',
                  'protocol_version': 2, 'schema_version': 1, **binding}), flush=True)
# 立即关闭 stdin 读端但保持 stdout 打开，使后续 write_all 在 closed=false 时真实触发 BrokenPipe。
os.close(0)
time.sleep(5)
"#,
        )
        .unwrap();
        let mut broken_cfg = config.clone();
        broken_cfg.agy.as_mut().unwrap().module_root = broken_root.to_string_lossy().into_owned();
        broken_cfg.agy.as_mut().unwrap().work_root =
            broken_root.join("work").to_string_lossy().into_owned();
        let pool_broken = Arc::new(AgyPool::default());
        let broken_identity = controller_identity(&valid_config).unwrap();
        let ctrl_broken = AgyPool::start_controller(&broken_cfg, broken_identity)
            .await
            .unwrap();
        // 等待子进程完成 os.close(0)。
        sleep(Duration::from_millis(80)).await;
        pool_broken.state.lock().await.controller = Some(ctrl_broken.clone());
        let mut broken_started = false;
        let big_payload = "x".repeat(256 * 1024);
        let err_broken = pool_broken
            .run_job(
                &valid_config,
                config_path.to_str().unwrap(),
                Uuid::new_v4().to_string(),
                9,
                json!({"schema_version": 1, "type": "submit", "pad": big_payload}),
                Instant::now() + Duration::from_secs(5),
                &mut broken_started,
            )
            .await
            .unwrap_err();
        assert!(matches!(err_broken, AppError::ServiceUnavailable(_)));
        assert!(
            broken_started,
            "进入 stdin write_all 后失败（WriteFailed）必须置位 write_started=true 以维持 uncertain fail-closed"
        );
        ctrl_broken.stop().await;

        // 6. P0-1：冷启动未发出 supervisor_ready 即退出时，start_controller 必须回收子进程并清理未就绪目录，
        // 确保 requires_reconciliation 保持 false，不会将账号拖入永久 503。
        let unready_root = root.join("unready-startup");
        let unready_pkg = unready_root.join("agy_runtime");
        fs::create_dir_all(&unready_pkg).unwrap();
        fs::write(
            unready_pkg.join("tui_supervisor.py"),
            "import sys\nsys.exit(1)\n",
        )
        .unwrap();
        let unready_work = unready_root.join("work");
        let mut unready_cfg = config.clone();
        unready_cfg.agy.as_mut().unwrap().module_root = unready_root.to_string_lossy().into_owned();
        unready_cfg.agy.as_mut().unwrap().work_root = unready_work.to_string_lossy().into_owned();
        let err_unready = AgyPool::start_controller(&unready_cfg, "id-unready".into())
            .await
            .err()
            .expect("未发出 supervisor_ready 即退出必须启动失败");
        assert!(matches!(err_unready, AppError::ServiceUnavailable(_)));
        assert!(
            !requires_reconciliation(&unready_work).unwrap(),
            "未就绪启动失败清理 generation_root 后，不应误触发 requires_reconciliation 永久 503"
        );
    }
}
