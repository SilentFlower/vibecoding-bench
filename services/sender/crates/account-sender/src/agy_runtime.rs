//! 现有账号发送器内的AGY监督协议，支持双代次蓝绿并存排空热切核，HTTP结束与原工具轮结束分别计数。
use std::collections::{HashMap, HashSet};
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
use tracing::{info, warn};
use uuid::Uuid;

use sender_protocol::error::AppError;
use sender_protocol::agy_contract::{
    AgyOperation, AgySession, AgySubmission, AgyToolCompletion, is_active_tui_source,
};
use crate::server::read_config;
use sender_protocol::wire::{SenderConfig, now_ms};

const SUPERVISOR_RSS_BUDGET: u64 = 256 * 1024 * 1024;
const SUPERVISOR_REAP_INTERVAL: Duration = Duration::from_secs(15);
const FINALIZED_CACHE_LIMIT: usize = 512;
const FINALIZED_CACHE_TTL: Duration = Duration::from_secs(300);
/// 账号发送器支持的 AGY 双监督器免重启热切核协议版本。
pub(crate) const AGY_HOT_SWITCH_PROTOCOL: u8 = 1;
/// 排空中旧监督器的并发数量上限，防止连续切核引发容器 OOM。
pub(crate) const MAX_DRAINING_CONTROLLERS: usize = 2;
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

/// 单账号监督进程池，支持不同内核修订的双监督器蓝绿并存排空热切核。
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
    draining: Vec<Arc<Controller>>,
    retiring_work_roots: HashSet<PathBuf>,
    starting_work_roots: HashSet<PathBuf>,
    retired_finalized: HashMap<String, FinalizedJob>,
    epoch: u64,
}

impl PoolState {
    fn live_generation_roots(&self) -> HashSet<PathBuf> {
        let mut roots = HashSet::new();
        if let Some(ctrl) = self.controller.as_ref()
            && !ctrl.closed.load(Ordering::Acquire)
        {
            roots.insert(ctrl.generation_root.clone());
        }
        for ctrl in &self.draining {
            if !ctrl.closed.load(Ordering::Acquire) {
                roots.insert(ctrl.generation_root.clone());
            }
        }
        roots
    }

    fn all_controllers(&self) -> Vec<Arc<Controller>> {
        let mut out = Vec::with_capacity(1 + self.draining.len());
        if let Some(ctrl) = self.controller.as_ref() {
            out.push(ctrl.clone());
        }
        out.extend(self.draining.iter().cloned());
        out
    }

    fn is_work_root_busy(&self, work_root: &Path) -> bool {
        self.retiring_work_roots.contains(work_root) || self.starting_work_roots.contains(work_root)
    }

    fn merge_finalized(&mut self, entries: HashMap<String, FinalizedJob>) {
        let now = Instant::now();
        for (id, job) in entries {
            if now.saturating_duration_since(job.recorded_at) <= FINALIZED_CACHE_TTL {
                self.retired_finalized.insert(id, job);
            }
        }
        prune_finalized_cache(&mut self.retired_finalized, now);
    }
}

struct Subscriber {
    sender: mpsc::Sender<(Value, OwnedSemaphorePermit)>,
    api_token_id: i64,
}

struct Controller {
    identity: String,
    module_root: String,
    adapter_revision: Option<String>,
    source_sha256: String,
    work_root: PathBuf,
    generation_root: PathBuf,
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

fn requires_reconciliation(root: &Path, live_gen_roots: &HashSet<PathBuf>) -> Result<bool, AppError> {
    if !root.exists() {
        return Ok(false);
    }
    for entry in fs::read_dir(root).map_err(|_| unavailable())? {
        let entry = entry.map_err(|_| unavailable())?;
        if entry.file_type().map_err(|_| unavailable())?.is_symlink() {
            return Err(unavailable());
        }
        let path = entry.path();
        if live_gen_roots.contains(&path) {
            continue;
        }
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
                    pool.reconcile_detached_jobs().await;
                    pool.reap_draining_controllers().await;
                    pool.reap_idle_supervisor(SUPERVISOR_RSS_BUDGET).await;
                }
            });
        });
    }

    /// 用同一监督器的有序状态回执核销已失联的登记。@return 无。
    async fn reconcile_detached_jobs(&self) {
        let (controllers, epoch, current) = {
            let state = self.state.lock().await;
            (state.all_controllers(), state.epoch, state.controller.clone())
        };
        for controller in controllers {
            // 写入中断时无法确定监督器是否收到了完整指令。调用方断开本身也不能排除工具等待。
            if controller.closed.load(Ordering::Acquire)
                || controller.ledger.lock().await.active.is_empty()
                || controller.requests.lock().await.values().any(|s| !s.sender.is_closed())
            {
                continue;
            }
            let Ok(event) = controller
                .query(json!({"schema_version":1,"type":"status"}))
                .await
            else {
                continue;
            };
            let status = &event["status"];
            if event["type"] != "status"
                || status["retirable"] != true
                || ["active", "jobs", "controls", "workers", "allocated_workers", "idle_workers", "tool_waiting"]
                    .iter()
                    .any(|key| status[*key].as_u64() != Some(0))
            {
                continue;
            }
            let Ok(_capacity) = self.capacity_lock.try_lock() else {
                continue;
            };
            let state = self.state.lock().await;
            // 每次准入（含回填和切回）都在池锁内推进 epoch，复核到清账之间保持相同锁序。
            let same_slot = if current.as_ref().is_some_and(|c| Arc::ptr_eq(c, &controller)) {
                state.controller.as_ref().is_some_and(|c| Arc::ptr_eq(c, &controller))
            } else {
                state.draining.iter().any(|c| Arc::ptr_eq(c, &controller))
            };
            if !same_slot || state.epoch != epoch || controller.closed.load(Ordering::Acquire) {
                continue;
            }
            let mut requests = controller.requests.lock().await;
            if requests.values().any(|s| !s.sender.is_closed()) {
                continue;
            }
            let mut ledger = controller.ledger.lock().await;
            if !ledger.active.is_empty() {
                // 物理空闲仅允许解除占用。缺少终态的请求继续返回未知，保留已经核验的终态缓存。
                warn!(count = ledger.active.len(), "AGY 监督器确认空闲，回收已失联的请求登记");
                requests.retain(|id, _| !ledger.active.contains_key(id));
                ledger.active.clear();
                controller.job_done.notify_waiters();
            }
        }
    }

    /// 回收已退出的排空控制器，并对所有已完全空闲且 `retirable == true` 的排空监督器忽略 RSS 阈值立即优雅退场。
    async fn reap_draining_controllers(&self) {
        let candidates: Vec<Arc<Controller>> = {
            let mut state = self.state.lock().await;
            let mut closed_controllers = Vec::new();
            let mut remaining = Vec::with_capacity(state.draining.len());
            for ctrl in state.draining.drain(..) {
                if ctrl.closed.load(Ordering::Acquire) {
                    closed_controllers.push(ctrl);
                } else {
                    remaining.push(ctrl);
                }
            }
            state.draining = remaining;
            let snapshot = state.draining.clone();
            drop(state);
            for ctrl in closed_controllers {
                let entries = std::mem::take(&mut ctrl.ledger.lock().await.finalized);
                if !entries.is_empty() {
                    self.state.lock().await.merge_finalized(entries);
                }
            }
            snapshot
        };
        for controller in candidates {
            if controller.closed.load(Ordering::Acquire) || !controller.idle().await {
                continue;
            }
            let Ok(event) = controller
                .query(json!({"schema_version":1,"type":"status"}))
                .await
            else {
                continue;
            };
            let status = &event["status"];
            if event["type"] != "status"
                || status["retirable"] != true
                || ["active", "jobs", "controls", "idle_workers", "tool_waiting"]
                    .iter()
                    .any(|key| status[*key].as_u64() != Some(0))
            {
                continue;
            }
            let work_root = {
                let Ok(_capacity) = self.capacity_lock.try_lock() else {
                    continue;
                };
                let mut state = self.state.lock().await;
                let Some(pos) = state
                    .draining
                    .iter()
                    .position(|current| Arc::ptr_eq(current, &controller))
                else {
                    continue;
                };
                if controller.closed.load(Ordering::Acquire) || !controller.idle().await {
                    continue;
                }
                state.draining.remove(pos);
                state.retiring_work_roots.insert(controller.work_root.clone());
                controller.work_root.clone()
            };
            info!(
                revision = controller.adapter_revision.as_deref().unwrap_or(""),
                "回收已完成排空的旧代次 AGY 监督器"
            );
            controller.stop().await;
            let finalized = std::mem::take(&mut controller.ledger.lock().await.finalized);
            let mut state = self.state.lock().await;
            state.merge_finalized(finalized);
            state.retiring_work_roots.remove(&work_root);
            drop(state);
            self.retired.notify_waiters();
        }
    }

    /// 将已脱离活动槽的空闲监督器交给后台任务优雅停止、保存未过期终态证明并释放同目录退休门禁。
    fn spawn_retire_controller(self: &Arc<Self>, controller: Arc<Controller>) {
        let pool = self.clone();
        let work_root = controller.work_root.clone();
        tokio::spawn(async move {
            controller.stop().await;
            let finalized = std::mem::take(&mut controller.ledger.lock().await.finalized);
            let mut state = pool.state.lock().await;
            state.merge_finalized(finalized);
            state.retiring_work_roots.remove(&work_root);
            drop(state);
            pool.retired.notify_waiters();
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
        let work_root = {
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
            state.retiring_work_roots.insert(controller.work_root.clone());
            controller.work_root.clone()
        };
        info!(pid, rss, budget, "回收完全空闲的 AGY 监督器");
        controller.stop().await;
        let finalized = std::mem::take(&mut controller.ledger.lock().await.finalized);
        let mut state = self.state.lock().await;
        state.merge_finalized(finalized);
        state.retiring_work_roots.remove(&work_root);
        drop(state);
        self.retired.notify_waiters();
    }

    async fn admission_for_work_root(&self, work_root: &Path) -> MutexGuard<'_, PoolState> {
        loop {
            let mut state = self.state.lock().await;
            if !state.is_work_root_busy(work_root) {
                state.epoch = state.epoch.wrapping_add(1);
                return state;
            }
            // 仅阻塞同一 work_root 的退休/冷启动等待；不同内核修订互不阻塞。
            let retired = self.retired.notified();
            tokio::pin!(retired);
            retired.as_mut().enable();
            drop(state);
            retired.await;
        }
    }

    /// 发送器停止接单后关闭所有空闲监督器（包含活跃与排空代次）。@return 实际进程退出，活动业务保留原对账保护。
    pub(super) async fn shutdown_idle(&self) {
        let controllers = {
            let mut state = self.state.lock().await;
            state.epoch = state.epoch.wrapping_add(1);
            state.all_controllers()
        };
        for controller in controllers {
            let idle = controller.ledger.lock().await.active.is_empty();
            if idle {
                controller.stop().await;
            }
        }
    }

    /// 请求监督器取消原私有请求（遍历活跃与排空中的全部代次）。@param request_id 原尝试身份。
    /// @param api_token_id 原调用方。@param first_output_timeout 首输出超时来源。@return 取消指令是否已登记。
    pub(crate) async fn cancel(
        &self,
        request_id: &str,
        api_token_id: i64,
        first_output_timeout: bool,
    ) -> Result<(), AppError> {
        let op_deadline = Instant::now() + CANCEL_AWAIT_BUDGET;
        let controllers = {
            let state = timeout_at(op_deadline, self.state.lock())
                .await
                .map_err(|_| unavailable())?;
            state.all_controllers()
        };
        let mut owner = None;
        for controller in controllers {
            let ledger = timeout_at(op_deadline, controller.ledger.lock())
                .await
                .map_err(|_| unavailable())?;
            if let Some(job) = ledger.active.get(request_id) {
                if job.api_token_id != api_token_id {
                    return Err(AppError::Unauthorized);
                }
                owner = Some(controller.clone());
                break;
            }
        }
        let Some(controller) = owner else {
            return Ok(());
        };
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

    /// 登记取消并在统一绝对截止预算内短等监督器真实终态，覆盖活跃、排空代次及已退休终态证明缓存。
    /// @param request_id 原尝试身份。@param api_token_id 原调用方。
    /// @param first_output_timeout 是否由首输出超时触发。@param budget 单次控制请求总预算。
    /// @return 已核验终态、收口中、监督器关闭或未知状态。
    pub(crate) async fn cancel_await_finalized(
        &self,
        request_id: &str,
        api_token_id: i64,
        first_output_timeout: bool,
        budget: Duration,
    ) -> Result<AgyCancelOutcome, AppError> {
        let op_deadline = Instant::now() + budget;
        let (controllers, any_retiring) = {
            let Ok(mut state) = timeout_at(op_deadline, self.state.lock()).await else {
                return Ok(AgyCancelOutcome::Closing);
            };
            prune_finalized_cache(&mut state.retired_finalized, Instant::now());
            if let Some(entry) = state.retired_finalized.get(request_id) {
                if entry.api_token_id != api_token_id {
                    return Err(AppError::Unauthorized);
                }
                return Ok(AgyCancelOutcome::Finalized {
                    event: entry.event.clone(),
                    tool_delivery_event: entry.tool_delivery_event.clone(),
                    search_result_emitted: entry.search_result_emitted,
                });
            }
            (state.all_controllers(), !state.retiring_work_roots.is_empty())
        };
        if controllers.is_empty() {
            return Ok(if any_retiring {
                AgyCancelOutcome::Closing
            } else {
                AgyCancelOutcome::Unknown
            });
        }

        // 先在所有存活/排空监督器中定位该 request_id 归属（先查 finalized 再查 active）。
        let mut target: Option<Arc<Controller>> = None;
        for controller in &controllers {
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
                target = Some(controller.clone());
                break;
            }
        }
        let Some(controller) = target else {
            // 若在所有控制器账本均未找到，再复核 retired_finalized（防止刚好并发退休移交）。
            if let Ok(mut state) = timeout_at(op_deadline, self.state.lock()).await {
                prune_finalized_cache(&mut state.retired_finalized, Instant::now());
                if let Some(entry) = state.retired_finalized.get(request_id) {
                    if entry.api_token_id != api_token_id {
                        return Err(AppError::Unauthorized);
                    }
                    return Ok(AgyCancelOutcome::Finalized {
                        event: entry.event.clone(),
                        tool_delivery_event: entry.tool_delivery_event.clone(),
                        search_result_emitted: entry.search_result_emitted,
                    });
                }
            }
            return Ok(if controllers.iter().all(|c| c.closed.load(Ordering::Acquire)) {
                AgyCancelOutcome::Closed
            } else {
                AgyCancelOutcome::Unknown
            });
        };

        let mut cancel_sent = false;
        while Instant::now() < op_deadline {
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

    /// 沿持有原工具轮的监督器（活跃或排空代次）完成工具回填，保持零模型发送。
    /// @param input 原归属和真实结果。@param deadline 原单调截止。@return 已核验的收口回执。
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
        let live_controllers: Vec<Arc<Controller>> = state
            .all_controllers()
            .into_iter()
            .filter(|controller| !controller.closed.load(Ordering::Acquire))
            .collect();
        if live_controllers.is_empty() {
            return Err(AppError::AgyToolTurnMissing);
        }
        let mut selected: Option<Arc<Controller>> = None;
        for ctrl in &live_controllers {
            if ctrl.ledger.lock().await.active.contains_key(&input.previous_request_id) {
                selected = Some(ctrl.clone());
                break;
            }
        }
        if selected.is_none() {
            for ctrl in &live_controllers {
                if ctrl.ledger.lock().await.finalized.contains_key(&input.previous_request_id) {
                    selected = Some(ctrl.clone());
                    break;
                }
            }
        }
        let controller = selected
            .or_else(|| {
                state
                    .controller
                    .as_ref()
                    .filter(|c| !c.closed.load(Ordering::Acquire))
                    .cloned()
            })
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
                        | "gif_conversion_limit" | "pdf_conversion_limit" | "media_too_large"
                        | "agy_pdf_renderer_unavailable" | "agy_tui_session_busy" => {
                            return Ok(json!({"input_rejection":code}));
                        }
                        kind if sender_protocol::agy_contract::tui_history_conflict(kind) => {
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

    /// 预解析请求目标监督器所对应的 `module_root`，确保热工具续轮按原排空监督器的能力模块校验。
    /// @param config 当前 `sender.json` 配置。@param previous_tool_attempt 可选的原工具轮尝试与修订。
    /// @return 命中的监督器 `module_root`，未命中时回落当前配置的 `module_root`。
    pub(crate) async fn route_module_root(
        &self,
        config: &SenderConfig,
        previous_tool_attempt: Option<(&str, Option<&str>)>,
    ) -> String {
        let fallback = config
            .agy
            .as_ref()
            .map(|agy| agy.module_root.clone())
            .unwrap_or_default();
        let Some((prev_id, prev_rev)) = previous_tool_attempt else {
            return fallback;
        };
        let state = self.state.lock().await;
        let live: Vec<Arc<Controller>> = state
            .all_controllers()
            .into_iter()
            .filter(|c| !c.closed.load(Ordering::Acquire))
            .collect();
        drop(state);
        for ctrl in &live {
            if prev_rev.is_none_or(|rev| ctrl.adapter_revision.as_deref() == Some(rev))
                && ctrl.ledger.lock().await.active.contains_key(prev_id)
            {
                return ctrl.module_root.clone();
            }
        }
        if let Some(rev) = prev_rev {
            for ctrl in &live {
                if ctrl.adapter_revision.as_deref() == Some(rev) {
                    return ctrl.module_root.clone();
                }
            }
        }
        fallback
    }

    /// 显式热加载目标内核修订：先完成目标监督器 `supervisor_ready` 握手（或直接提升存活排空实例），
    /// 失败时保持原活跃控制器完好不动，杜绝“仅写配置成功、实际拉起失败”的假阳性切核。
    /// @param config_path 私有配置文件路径。@param expected_revision 期望激活的 64 位内核修订。
    /// @param timeout_budget 握手总超时。@return 真实就绪后的加载摘要。
    pub(crate) async fn reload(
        self: &Arc<Self>,
        config_path: &str,
        expected_revision: &str,
        timeout_budget: Duration,
    ) -> Result<Value, AppError> {
        self.reload_with(
            || read_config(config_path),
            controller_identity,
            expected_revision,
            timeout_budget,
        )
        .await
    }

    async fn reload_with<F, I>(
        self: &Arc<Self>,
        load_config: F,
        identity_fn: I,
        expected_revision: &str,
        timeout_budget: Duration,
    ) -> Result<Value, AppError>
    where
        F: Fn() -> Result<SenderConfig, AppError>,
        I: Fn(&SenderConfig) -> Result<String, AppError>,
    {
        let config = load_config()?;
        let native = config.agy.as_ref().ok_or_else(unavailable)?;
        if native.adapter_revision.as_deref() != Some(expected_revision) {
            return Err(AppError::Conflict(
                "当前发送器配置的目标内核修订与热加载请求不符".into(),
            ));
        }
        let deadline = Instant::now() + timeout_budget;
        let (state, controller) = self
            .ensure_controller_with(&config, &load_config, &identity_fn, deadline)
            .await?;
        let draining_controllers = state
            .draining
            .iter()
            .filter(|c| !c.closed.load(Ordering::Acquire))
            .count();
        let draining_snapshot = state.draining.clone();
        let active_gen = controller.generation_root.to_string_lossy().into_owned();
        let loaded_rev = controller.adapter_revision.clone();
        drop(state);
        let mut draining_active = 0usize;
        for ctrl in draining_snapshot {
            draining_active += ctrl.ledger.lock().await.active.len();
        }
        Ok(json!({
            "reloaded": true,
            "agy_hot_switch_protocol": AGY_HOT_SWITCH_PROTOCOL,
            "loaded_adapter_revision": loaded_rev,
            "active_generation_root": active_gen,
            "draining_controllers": draining_controllers,
            "draining_active": draining_active,
        }))
    }

    /// 获取匹配当前身份的活跃控制器；不同 `adapter_revision`/`work_root` 时支持蓝绿并存排空热切：
    /// 先拉起新监督器完成 `supervisor_ready` 再将旧活跃迁入 `draining`（空闲则后台异步停机），
    /// 往返切回（A→B→A）时直接提升存活的 `draining` 实例避免误触 `requires_reconciliation`。
    /// 同 `work_root`/`adapter_revision` 变更仍严禁双进程共享同一 `session_root`。
    async fn ensure_controller<'a>(
        self: &'a Arc<Self>,
        config: &SenderConfig,
        config_path: &str,
        wait_deadline: Instant,
    ) -> Result<(MutexGuard<'a, PoolState>, Arc<Controller>), AppError> {
        self.ensure_controller_with(
            config,
            || read_config(config_path),
            controller_identity,
            wait_deadline,
        )
        .await
    }

    async fn ensure_controller_with<'a, F, I>(
        self: &'a Arc<Self>,
        config: &SenderConfig,
        load_fresh: F,
        identity_fn: I,
        wait_deadline: Instant,
    ) -> Result<(MutexGuard<'a, PoolState>, Arc<Controller>), AppError>
    where
        F: Fn() -> Result<SenderConfig, AppError>,
        I: Fn(&SenderConfig) -> Result<String, AppError>,
    {
        let identity = identity_fn(config)?;
        let native = config.agy.as_ref().ok_or_else(unavailable)?;
        let target_work_root = PathBuf::from(&native.work_root);
        let target_revision = native.adapter_revision.clone();
        loop {
            let mut state = timeout_at(wait_deadline, self.admission_for_work_root(&target_work_root))
                .await
                .map_err(|_| unavailable())?;
            // 顺手回收已物理退出的排空监督器，腾出排空容量。
            let mut closed_draining = Vec::new();
            state.draining.retain(|c| {
                if c.closed.load(Ordering::Acquire) {
                    closed_draining.push(c.clone());
                    false
                } else {
                    true
                }
            });
            for c in closed_draining {
                let entries = std::mem::take(&mut c.ledger.lock().await.finalized);
                state.merge_finalized(entries);
            }
            if let Some(controller) = state.controller.clone()
                && controller.identity == identity
                && !controller.closed.load(Ordering::Acquire)
            {
                return Ok((state, controller));
            }
            // A → B → A 往返切回：若目标代次仍在 draining 中存活，直接提升回 active。
            if let Some(pos) = state.draining.iter().position(|c| {
                c.identity == identity && !c.closed.load(Ordering::Acquire)
            }) {
                let promoted = state.draining.remove(pos);
                if let Some(old) = state.controller.take()
                    && !old.closed.load(Ordering::Acquire)
                {
                    if old.idle().await {
                        state.retiring_work_roots.insert(old.work_root.clone());
                        self.spawn_retire_controller(old);
                    } else {
                        state.draining.push(old);
                    }
                }
                state.controller = Some(promoted.clone());
                self.start_reaper();
                return Ok((state, promoted));
            }
            // 等待池锁期间配置可能已经再次变更；新进程须使用最新容量启动。
            let fresh_config = load_fresh()?;
            if identity_fn(&fresh_config)? != identity {
                return Err(unavailable());
            }
            let live_gen_roots = state.live_generation_roots();
            let existing = state
                .controller
                .as_ref()
                .filter(|c| !c.closed.load(Ordering::Acquire))
                .cloned();
            if let Some(old) = existing {
                let same_scope = old.work_root == target_work_root
                    || (old.adapter_revision.is_some() && old.adapter_revision == target_revision);
                if same_scope {
                    if !old.ledger.lock().await.active.is_empty() {
                        return Err(AppError::ServiceUnavailable(
                            "AGY原代次仍有活动，请等待收口".into(),
                        ));
                    }
                    // 同 session_root/work_root 须先停旧再启新，确保 stopped.json 落盘。
                    let old = state.controller.take();
                    state.retiring_work_roots.insert(target_work_root.clone());
                    state.starting_work_roots.insert(target_work_root.clone());
                    drop(state);
                    let (tx, rx) = oneshot::channel();
                    let pool = self.clone();
                    let next_identity = identity.clone();
                    let root_key = target_work_root.clone();
                    tokio::spawn(async move {
                        if let Some(controller) = old {
                            controller.stop().await;
                            let entries =
                                std::mem::take(&mut controller.ledger.lock().await.finalized);
                            pool.state.lock().await.merge_finalized(entries);
                        }
                        let live_roots = pool.state.lock().await.live_generation_roots();
                        let outcome =
                            Self::start_controller(&fresh_config, next_identity, &live_roots).await;
                        let result = match outcome {
                            Ok(controller) => {
                                let mut state = pool.state.lock().await;
                                state.controller = Some(controller);
                                state.retiring_work_roots.remove(&root_key);
                                state.starting_work_roots.remove(&root_key);
                                drop(state);
                                pool.start_reaper();
                                pool.retired.notify_waiters();
                                Ok(())
                            }
                            Err(error) => {
                                let mut state = pool.state.lock().await;
                                state.retiring_work_roots.remove(&root_key);
                                state.starting_work_roots.remove(&root_key);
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
                    continue;
                }
                // 不同内核修订与独立 work_root：检查排空容量与目标对账状态后再拉起绿监督器，
                // 启动期间保留原 active 不受影响；待新监督器 supervisor_ready 后再原子切换。
                let old_busy = !old.idle().await;
                if old_busy && state.draining.len() >= MAX_DRAINING_CONTROLLERS {
                    return Err(AppError::ServiceUnavailable(
                        "AGY排空监督器已达上限，请等待旧代次收口".into(),
                    ));
                }
                if requires_reconciliation(&target_work_root, &live_gen_roots)? {
                    return Err(AppError::ServiceUnavailable(
                        "AGY原监督器异常退出，需要环境对账".into(),
                    ));
                }
                state.starting_work_roots.insert(target_work_root.clone());
                drop(state);
                let (tx, rx) = oneshot::channel();
                let pool = self.clone();
                let next_identity = identity.clone();
                let root_key = target_work_root.clone();
                tokio::spawn(async move {
                    let outcome =
                        Self::start_controller(&fresh_config, next_identity, &live_gen_roots).await;
                    let result = match outcome {
                        Ok(new_ctrl) => {
                            let mut state = pool.state.lock().await;
                            state.starting_work_roots.remove(&root_key);
                            let mut exceed_cap = false;
                            if let Some(prev) = state.controller.take() {
                                if !prev.closed.load(Ordering::Acquire) {
                                    if prev.idle().await {
                                        state.retiring_work_roots.insert(prev.work_root.clone());
                                        pool.spawn_retire_controller(prev);
                                    } else if state.draining.len() < MAX_DRAINING_CONTROLLERS {
                                        state.draining.push(prev);
                                    } else {
                                        // 并发竞态导致排空槽已满：恢复原活跃并停止刚起的新监督器。
                                        state.controller = Some(prev);
                                        exceed_cap = true;
                                    }
                                } else {
                                    let entries =
                                        std::mem::take(&mut prev.ledger.lock().await.finalized);
                                    state.merge_finalized(entries);
                                }
                            }
                            if exceed_cap {
                                drop(state);
                                new_ctrl.stop().await;
                                pool.retired.notify_waiters();
                                Err(AppError::ServiceUnavailable(
                                    "AGY排空监督器已达上限，请等待旧代次收口".into(),
                                ))
                            } else {
                                state.controller = Some(new_ctrl);
                                drop(state);
                                pool.start_reaper();
                                pool.retired.notify_waiters();
                                Ok(())
                            }
                        }
                        Err(error) => {
                            let mut state = pool.state.lock().await;
                            state.starting_work_roots.remove(&root_key);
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
                continue;
            }
            // 无存活活跃控制器：直接冷启动目标监督器。
            if requires_reconciliation(&target_work_root, &live_gen_roots)? {
                return Err(AppError::ServiceUnavailable(
                    "AGY原监督器异常退出，需要环境对账".into(),
                ));
            }
            let dead = state.controller.take();
            state.starting_work_roots.insert(target_work_root.clone());
            drop(state);
            if let Some(dead_ctrl) = dead {
                let entries = std::mem::take(&mut dead_ctrl.ledger.lock().await.finalized);
                self.state.lock().await.merge_finalized(entries);
            }
            let (tx, rx) = oneshot::channel();
            let pool = self.clone();
            let next_identity = identity.clone();
            let root_key = target_work_root.clone();
            tokio::spawn(async move {
                let outcome =
                    Self::start_controller(&fresh_config, next_identity, &live_gen_roots).await;
                let result = match outcome {
                    Ok(controller) => {
                        let mut state = pool.state.lock().await;
                        state.controller = Some(controller);
                        state.starting_work_roots.remove(&root_key);
                        drop(state);
                        pool.start_reaper();
                        pool.retired.notify_waiters();
                        Ok(())
                    }
                    Err(error) => {
                        let mut state = pool.state.lock().await;
                        state.starting_work_roots.remove(&root_key);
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
        live_gen_roots: &HashSet<PathBuf>,
    ) -> Result<Arc<Controller>, AppError> {
        let native = config.agy.as_ref().ok_or_else(unavailable)?;
        let root = PathBuf::from(&native.work_root);
        if requires_reconciliation(&root, live_gen_roots)? {
            return Err(AppError::ServiceUnavailable(
                "AGY原监督器异常退出，需要环境对账".into(),
            ));
        }
        // 在创建 work_root 前先校验模块目录真实存在，防止无效或测试路径在错误位置建目录。
        if !Path::new(&native.module_root).is_dir() {
            return Err(unavailable());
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
            adapter_revision: native.adapter_revision.clone(),
            source_sha256: native.source_sha256.clone(),
            work_root: root,
            generation_root: generation_root.clone(),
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
        let (state, controller) = if let Some(prev_id) =
            value.get("previous_tool_attempt").and_then(Value::as_str)
        {
            // 热工具续轮必须精确路由至持有原工具轮或同修订的存活监督器，不因已热切新内核而报错或重启。
            let prev_rev = value
                .get("previous_tool_revision")
                .and_then(Value::as_str)
                .map(str::to_owned);
            let mut state = timeout_at(wait_deadline, self.state.lock())
                .await
                .map_err(|_| unavailable())?;
            state.epoch = state.epoch.wrapping_add(1);
            let live: Vec<Arc<Controller>> = state
                .all_controllers()
                .into_iter()
                .filter(|c| !c.closed.load(Ordering::Acquire))
                .collect();
            let mut picked: Option<Arc<Controller>> = None;
            for ctrl in &live {
                if prev_rev
                    .as_deref()
                    .is_none_or(|rev| ctrl.adapter_revision.as_deref() == Some(rev))
                    && ctrl.ledger.lock().await.active.contains_key(prev_id)
                {
                    picked = Some(ctrl.clone());
                    break;
                }
            }
            if picked.is_none() {
                for ctrl in &live {
                    if prev_rev
                        .as_deref()
                        .is_some_and(|rev| ctrl.adapter_revision.as_deref() == Some(rev))
                    {
                        picked = Some(ctrl.clone());
                        break;
                    }
                }
            }
            if picked.is_none() && prev_rev.is_none() {
                picked = state
                    .controller
                    .as_ref()
                    .filter(|c| !c.closed.load(Ordering::Acquire))
                    .cloned();
            }
            let controller = picked.ok_or_else(unavailable)?;
            (state, controller)
        } else if value["type"] == "search"
            && let Some(prev_id) = value
                .get("body")
                .and_then(|body| body.get("previous_request_id"))
                .and_then(Value::as_str)
        {
            // 关联搜索优先路由至持有对应原请求的存活控制器（含排空代次），未命中时回退当前活跃控制器。
            let prev_id = prev_id.to_owned();
            let picked = {
                let mut state = timeout_at(wait_deadline, self.state.lock())
                    .await
                    .map_err(|_| unavailable())?;
                state.epoch = state.epoch.wrapping_add(1);
                let live: Vec<Arc<Controller>> = state
                    .all_controllers()
                    .into_iter()
                    .filter(|c| !c.closed.load(Ordering::Acquire))
                    .collect();
                let mut found: Option<Arc<Controller>> = None;
                for ctrl in &live {
                    if ctrl.ledger.lock().await.active.contains_key(&prev_id) {
                        found = Some(ctrl.clone());
                        break;
                    }
                }
                if found.is_none() {
                    for ctrl in &live {
                        if ctrl.ledger.lock().await.finalized.contains_key(&prev_id) {
                            found = Some(ctrl.clone());
                            break;
                        }
                    }
                }
                found.map(|ctrl| (state, ctrl))
            };
            match picked {
                Some(pair) => pair,
                None => {
                    self.ensure_controller(config, config_path, wait_deadline)
                        .await?
                }
            }
        } else {
            self.ensure_controller(config, config_path, wait_deadline)
                .await?
        };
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

    /// 读取活跃与全部排空监督器中实际仍在执行或等待工具的请求总数。@return 当前物理活动总数。
    pub async fn active(&self) -> u64 {
        let controllers = self.state.lock().await.all_controllers();
        let mut total = 0u64;
        for controller in controllers {
            total += controller.ledger.lock().await.active.len() as u64;
        }
        total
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

    /// 查询活跃与全部排空监督器的实际聚合状态，保持休眠环境不冷启动。
    /// @param config 当前绑定配置。@return 只读资源分项、热切协议版本与排空代次摘要。
    pub async fn status(&self, config: &SenderConfig) -> Value {
        let (active_ctrl, draining_ctrls, live_gen_roots, target_busy) = {
            let state = self.state.lock().await;
            let target_busy = config
                .agy
                .as_ref()
                .is_some_and(|agy| state.is_work_root_busy(Path::new(&agy.work_root)));
            (
                state.controller.clone(),
                state.draining.clone(),
                state.live_generation_roots(),
                target_busy,
            )
        };
        let selected_backend = config.agy.as_ref().map(|agy| agy.backend());
        let selected_revision = config
            .agy
            .as_ref()
            .and_then(|agy| agy.adapter_revision.clone());
        let max_workers = config.agy.as_ref().map(|agy| agy.max_workers);

        let mut draining_controllers = 0usize;
        let mut draining_active = 0u64;
        let mut draining_workers = 0u64;
        let mut draining_allocated = 0u64;
        let mut draining_idle = 0u64;
        let mut draining_tool_waiting = 0u64;
        let mut draining_revisions: Vec<String> = Vec::new();
        for ctrl in &draining_ctrls {
            let ledger_active = ctrl.ledger.lock().await.active.len() as u64;
            if ctrl.closed.load(Ordering::Acquire) {
                draining_active += ledger_active;
                continue;
            }
            draining_controllers += 1;
            if let Some(rev) = &ctrl.adapter_revision {
                draining_revisions.push(rev.clone());
            }
            if let Ok(event) = ctrl.query(json!({"schema_version":1,"type":"status"})).await {
                let st = &event["status"];
                draining_active += st["active"].as_u64().unwrap_or(0).max(ledger_active);
                draining_workers += st["workers"].as_u64().unwrap_or(0);
                draining_allocated += st["allocated_workers"].as_u64().unwrap_or(0);
                draining_idle += st["idle_workers"].as_u64().unwrap_or(0);
                draining_tool_waiting += st["tool_waiting"].as_u64().unwrap_or(0);
            } else {
                draining_active += ledger_active;
            }
        }

        let Some(controller) = active_ctrl else {
            let stale = !target_busy
                && config.agy.as_ref().is_some_and(|agy| {
                    requires_reconciliation(Path::new(&agy.work_root), &live_gen_roots)
                        .unwrap_or(true)
                });
            let state_label = if stale {
                "reconcile"
            } else if draining_controllers > 0 {
                "draining"
            } else {
                "unprepared"
            };
            return json!({
                "state": state_label,
                "capacity_protocol": 1,
                "agy_hot_switch_protocol": AGY_HOT_SWITCH_PROTOCOL,
                "workers": draining_workers,
                "allocated_workers": draining_allocated,
                "active": draining_active,
                "idle_workers": draining_idle,
                "tool_waiting": draining_tool_waiting,
                "selected_backend": selected_backend,
                "selected_adapter_revision": selected_revision,
                "loaded_adapter_revision": Value::Null,
                "draining_controllers": draining_controllers,
                "draining_active": draining_active,
                "draining_revisions": draining_revisions,
                "max_draining_controllers": MAX_DRAINING_CONTROLLERS,
                "max_workers": max_workers,
            });
        };
        if controller.closed.load(Ordering::Acquire) {
            let active_total = controller.ledger.lock().await.active.len() as u64 + draining_active;
            return json!({
                "state": "unknown",
                "active": active_total,
                "workers": draining_workers,
                "allocated_workers": draining_allocated,
                "tool_waiting": draining_tool_waiting,
                "agy_hot_switch_protocol": AGY_HOT_SWITCH_PROTOCOL,
                "selected_backend": selected_backend,
                "selected_adapter_revision": selected_revision,
                "loaded_adapter_revision": Value::Null,
                "draining_controllers": draining_controllers,
                "draining_active": draining_active,
                "draining_revisions": draining_revisions,
                "max_draining_controllers": MAX_DRAINING_CONTROLLERS,
            });
        }
        let result = controller
            .query(json!({"schema_version":1,"type":"status"}))
            .await;
        let mut status = result
            .as_ref()
            .map(|event| event["status"].clone())
            .unwrap_or(json!({"state":"unknown"}));
        if let Some(fields) = status.as_object_mut() {
            let active_ledger = controller.ledger.lock().await.active.len() as u64;
            let base_active = fields
                .get("active")
                .and_then(Value::as_u64)
                .unwrap_or(0)
                .max(active_ledger);
            fields.insert("active".into(), json!(base_active + draining_active));
            for (key, extra) in [
                ("workers", draining_workers),
                ("allocated_workers", draining_allocated),
                ("idle_workers", draining_idle),
                ("tool_waiting", draining_tool_waiting),
            ] {
                if extra > 0 || fields.contains_key(key) {
                    let base = fields.get(key).and_then(Value::as_u64).unwrap_or(0);
                    fields.insert(key.into(), json!(base + extra));
                }
            }
            fields.insert("module_root".into(), json!(controller.module_root));
            fields.insert("selected_backend".into(), json!(selected_backend));
            fields.insert("selected_adapter_revision".into(), json!(selected_revision));
            fields.insert(
                "loaded_adapter_revision".into(),
                json!(controller.adapter_revision),
            );
            fields.insert(
                "agy_hot_switch_protocol".into(),
                json!(AGY_HOT_SWITCH_PROTOCOL),
            );
            fields.insert("draining_controllers".into(), json!(draining_controllers));
            fields.insert("draining_active".into(), json!(draining_active));
            fields.insert("draining_revisions".into(), json!(draining_revisions));
            fields.insert(
                "max_draining_controllers".into(),
                json!(MAX_DRAINING_CONTROLLERS),
            );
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

#[cfg(any(test, feature = "test-support"))]
fn test_idle_status() -> Value {
    json!({"retirable":true,"active":0,"jobs":0,"controls":0,"idle_workers":0,"tool_waiting":0})
}

#[cfg(any(test, feature = "test-support"))]
pub(crate) fn test_supervisor_fixture(root: &Path) -> SenderConfig {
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
    fs::write(root.join("status.json"), test_idle_status().to_string()).unwrap();
    serde_json::from_value(json!({
        "binding":{"account_id":17,"environment_id":"synthetic","generation":2,
            "endpoint":"http://localhost:8091","secret":"synthetic-service-secret-32-bytes","release_id":"synthetic"},
        "proxy_url":"","allowed_origin":"https://cloudcode-pa.googleapis.com",
        "agy":{"protocol_version":2,"backend":"agy_tui","adapter_revision":revision,
            "source_sha256":sender_protocol::agy_contract::AGY_161_SHA256,
            "binary_path":"/usr/local/bin/agy-1.6.1","module_root":root,"work_root":root.join("work"),
            "max_workers":1,"memory_mib":0}
    }))
    .unwrap()
}

#[cfg(any(test, feature = "test-support"))]
impl AgyPool {
    /// 供跨模块单测在隔离临时目录预置活跃控制器，避免测试触碰宿主机 `/native` 路径。
    /// @param root 临时测试目录。@param config 对应发送器配置（用于计算或替换控制器身份）。
    /// @param match_identity 为 true 时匹配配置身份（用于测试重复活跃 request_id）；为 false 时模拟旧代次身份（用于测试旧代次未收口 503）。
    /// @param active_request_id 预置的活跃作业 ID。@param api_token_id 预置的令牌 ID。@return 无。
    pub async fn seed_isolated_active_controller_for_test(
        self: &Arc<Self>,
        root: &Path,
        config: &SenderConfig,
        match_identity: bool,
        active_request_id: String,
        api_token_id: i64,
    ) {
        let mut fixture = test_supervisor_fixture(root);
        fixture.binding = config.binding.clone();
        if let (Some(dst), Some(src)) = (fixture.agy.as_mut(), config.agy.as_ref()) {
            dst.adapter_revision = src.adapter_revision.clone();
        }
        let identity = if match_identity {
            controller_identity(config).unwrap()
        } else {
            format!("old-generation-{}", Uuid::new_v4().simple())
        };
        let controller = Self::start_controller(&fixture, identity, &HashSet::new())
            .await
            .unwrap();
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

    /// 供测试清理预置的隔离监督器进程（包含活跃与排空代次）。@return 无。
    pub async fn stop_controller_for_test(&self) {
        let controllers = {
            let mut state = self.state.lock().await;
            let mut list = std::mem::take(&mut state.draining);
            if let Some(controller) = state.controller.take() {
                list.push(controller);
            }
            list
        };
        for controller in controllers {
            controller.ledger.lock().await.active.clear();
            controller.stop().await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use sender_protocol::agy_contract::{AGY_161_SHA256, AGY_CANDIDATE_SHA256, AGY_SOURCE_SHA256};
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
            let controller = AgyPool::start_controller(
                &fixture,
                controller_identity(&config).unwrap(),
                &HashSet::new(),
            )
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
        let old = AgyPool::start_controller(&config, "synthetic".into(), &HashSet::new())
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
        let work_root = PathBuf::from(&config.agy.as_ref().unwrap().work_root);
        let next = {
            let pool = pool.clone();
            let config = config.clone();
            let work_root = work_root.clone();
            tokio::spawn(async move {
                let mut state = pool.admission_for_work_root(&work_root).await;
                let fresh =
                    AgyPool::start_controller(&config, "synthetic".into(), &HashSet::new())
                        .await
                        .unwrap();
                state.controller = Some(fresh.clone());
                fresh
            })
        };
        assert!(
            timeout(
                Duration::from_millis(25),
                pool.admission_for_work_root(&work_root),
            )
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
        let controller = AgyPool::start_controller(&config, "synthetic".into(), &HashSet::new())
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
            let work_root = PathBuf::from(&config.agy.as_ref().unwrap().work_root);
            let _admission = pool.admission_for_work_root(&work_root).await;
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
            adapter_revision: None,
            source_sha256: String::new(),
            work_root: PathBuf::from("/tmp/synthetic-work"),
            generation_root: PathBuf::from("/tmp/synthetic-work/gen"),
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
            adapter_revision: None,
            source_sha256: String::new(),
            work_root: PathBuf::from("/tmp/synthetic-work"),
            generation_root: PathBuf::from("/tmp/synthetic-work/gen"),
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
            adapter_revision: None,
            source_sha256: String::new(),
            work_root: PathBuf::from("/tmp/synthetic-work"),
            generation_root: PathBuf::from("/tmp/synthetic-work/gen"),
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
            "media_too_large:/body/contents/2/parts/0/functionResponse/response/result/1/source/data",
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
            adapter_revision: None,
            source_sha256: String::new(),
            work_root: PathBuf::from("/tmp/synthetic-work"),
            generation_root: PathBuf::from("/tmp/synthetic-work/gen"),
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
        let controller = AgyPool::start_controller(&config, "synthetic".into(), &HashSet::new())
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

    /// 在写入前丢弃请求，核对真实子进程的忙闲证据、并发准入和热切后的残留回收。@return 无。
    #[tokio::test]
    async fn detached_job_requires_fresh_idle_proof_before_draining() {
        let root = guard(
            temp_dir().join(format!("agy-detached-{}", Uuid::new_v4())),
            |path| {
                let _ = fs::remove_dir_all(path);
            },
        );
        let fixture = supervisor_fixture(&root);
        let mut config = fixture.clone();
        let native = config.agy.as_mut().unwrap();
        let revision = "a".repeat(64);
        native.module_root = format!("/run/v3/agy-kernels/{revision}");
        native.work_root = format!("/native/agy/kernels/{revision}");
        let pool = Arc::new(AgyPool::default());
        let controller = AgyPool::start_controller(
            &fixture, controller_identity(&config).unwrap(), &HashSet::new(),
        ).await.unwrap();
        pool.state.lock().await.controller = Some(controller.clone());
        let id = Uuid::new_v4().to_string();
        let mut started = false;
        {
            let _lock = controller.input.lock().await;
            let pending = pool.run_job(
                &config, "", id.clone(), 7,
                json!({"schema_version":1,"type":"submit","request_id":id}),
                Instant::now() + Duration::from_secs(10), &mut started,
            );
            tokio::pin!(pending);
            tokio::select! {
                _ = &mut pending => panic!("写锁仍在占用"),
                _ = async {
                    while pool.active().await == 0 {
                        tokio::task::yield_now().await;
                    }
                } => {}
            }
        }
        assert!(!started);
        assert_eq!(pool.active().await, 1);
        let mut idle = idle_status();
        idle["workers"] = json!(0);
        idle["allocated_workers"] = json!(0);
        fs::write(root.join("status.json"), idle.to_string()).unwrap();
        // 输入锁已经释放，单独验证仍有订阅者时，空闲的监督器也不会触发清账。
        let (sender, receiver) = mpsc::channel(1);
        controller.requests.lock().await.insert(id.clone(), Subscriber { sender, api_token_id: 7 });
        pool.reconcile_detached_jobs().await;
        assert!(!root.join("probed").exists());
        assert_eq!(pool.active().await, 1);
        drop(receiver);
        for key in ["jobs", "active", "workers", "allocated_workers", "controls", "tool_waiting", "idle_workers", "retirable"] {
            let mut busy = idle.clone();
            busy[key] = if key == "retirable" { Value::Null } else { json!(1) };
            fs::write(root.join("status.json"), busy.to_string()).unwrap();
            pool.reconcile_detached_jobs().await;
            assert_eq!(pool.active().await, 1, "{key}");
        }

        fs::write(root.join("status.json"), idle.to_string()).unwrap();
        for move_to_draining in [false, true] {
            fs::remove_file(root.join("probed")).unwrap();
            fs::write(root.join("hold-status"), []).unwrap();
            let probe = {
                let pool = pool.clone();
                tokio::spawn(async move { pool.reconcile_detached_jobs().await })
            };
            wait_for_marker(&root.join("probed")).await;
            if move_to_draining {
                let mut state = pool.state.lock().await;
                let old = state.controller.take().unwrap();
                state.draining.push(old);
            } else {
                drop(pool.admission_for_work_root(&controller.work_root).await);
            }
            fs::remove_file(root.join("hold-status")).unwrap();
            probe.await.unwrap();
            assert_eq!(pool.active().await, 1);
        }
        {
            let _capacity = pool.capacity_lock.lock().await;
            pool.reconcile_detached_jobs().await;
            assert_eq!(pool.active().await, 1);
        }
        pool.reconcile_detached_jobs().await;
        assert_eq!(pool.active().await, 0);
        assert!(controller.idle().await);
        assert!(controller.ledger.lock().await.finalized.is_empty());
        assert!(matches!(
            pool.cancel_await_finalized(&id, 7, false, Duration::from_millis(200)).await.unwrap(),
            AgyCancelOutcome::Unknown
        ));
        pool.reap_draining_controllers().await;
        assert!(pool.state.lock().await.draining.is_empty());
        assert!(root.join("closing").is_file());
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
        let controller = AgyPool::start_controller(&config, identity, &HashSet::new())
            .await
            .unwrap();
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
        let err_reconcile =
            AgyPool::start_controller(&dirty_cfg, "id-dirty".into(), &HashSet::new())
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
        let controller = AgyPool::start_controller(&config, old_identity, &HashSet::new())
            .await
            .unwrap();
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
        let ctrl_dup = AgyPool::start_controller(&config, identity, &HashSet::new())
            .await
            .unwrap();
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
        let ctrl_broken = AgyPool::start_controller(&broken_cfg, broken_identity, &HashSet::new())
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
        let err_unready =
            AgyPool::start_controller(&unready_cfg, "id-unready".into(), &HashSet::new())
                .await
                .err()
                .expect("未发出 supervisor_ready 即退出必须启动失败");
        assert!(matches!(err_unready, AppError::ServiceUnavailable(_)));
        assert!(
            !requires_reconciliation(&unready_work, &HashSet::new()).unwrap(),
            "未就绪启动失败清理 generation_root 后，不应误触发 requires_reconciliation 永久 503"
        );
    }

    /// 构造支持多修订并行、长任务、热工具续轮、关联搜索、工具回填、取消与崩溃注入的真实子进程夹具。
    fn build_hot_switch_fixture(
        base: &Path,
        rev_char: char,
        fail_before_ready: bool,
    ) -> (SenderConfig, PathBuf) {
        let revision = rev_char.to_string().repeat(64);
        let root = base.join(format!("rev-{rev_char}"));
        let package = root.join("agy_runtime");
        fs::create_dir_all(&package).unwrap();
        let script = if fail_before_ready {
            "import sys\nsys.exit(2)\n"
        } else {
            r#"
from pathlib import Path
import json
import sys
import threading
import time

root = Path(__file__).resolve().parents[1]
config = json.loads(Path(sys.argv[-1]).read_text())
state = Path(config['work_root'])
state.mkdir(parents=True, exist_ok=True)
binding = {k: config[k] for k in ('account_id', 'environment_id', 'environment_generation',
                                  'source_sha256', 'adapter_revision')}
lock = threading.Lock()
held = {}

def emit(kind, **fields):
    with lock:
        print(json.dumps({'type': kind, 'protocol': 'agy-account-supervisor', 'backend': 'agy_tui',
                          'protocol_version': 2, 'schema_version': 1, **binding, **fields}), flush=True)

emit('supervisor_ready', tui_tool_handoff=True, tui_text_timeout_recovery=True,
     tui_history_fork=True, tui_shadow_session=True)

for line in sys.stdin:
    req = json.loads(line)
    kind = req['type']
    if kind == 'status':
        active_n = len(held)
        emit('status', request_id=req['request_id'], status={
            'state': 'ready',
            'retirable': active_n == 0,
            'active': active_n,
            'jobs': active_n,
            'controls': 0,
            'workers': 1,
            'allocated_workers': 1,
            'idle_workers': 0 if active_n else 0,
            'tool_waiting': active_n,
        })
    elif kind == 'submit':
        req_id = req['request_id']
        body = req.get('body') or {}
        if body.get('hold'):
            held[req_id] = req
            emit('native_event', request_id=req_id, event={'type': 'held', 'revision': binding['adapter_revision']})
        elif body.get('crash'):
            sys.exit(9)
        else:
            emit('job_finalized', request_id=req_id, status='completed',
                 served_by=binding['adapter_revision'], received=req)
    elif kind == 'search':
        req_id = req['request_id']
        emit('job_finalized', request_id=req_id, status='completed',
             served_by=binding['adapter_revision'], received=req)
    elif kind == 'finish_tools':
        prev = req['previous_request_id']
        if prev in held:
            held.pop(prev, None)
            emit('job_finalized', request_id=prev, status='completed', served_by=binding['adapter_revision'])
            emit('tools_finished', request_id=req['request_id'])
        else:
            emit('control_error', request_id=req['request_id'], code='previous_tool_turn_missing')
    elif kind == 'cancel':
        req_id = req['request_id']
        if req_id in held:
            held.pop(req_id, None)
            emit('job_finalized', request_id=req_id, status='cancelled',
                 served_by=binding['adapter_revision'])
    elif kind == 'shutdown':
        (state / 'stopped.json').write_text('{}')
        break
"#
        };
        fs::write(package.join("tui_supervisor.py"), script).unwrap();
        let work_root = root.join("work");
        let cfg: SenderConfig = serde_json::from_value(json!({
            "binding": {"account_id": 17, "environment_id": "synthetic", "generation": 2,
                "endpoint": "http://localhost:8091", "secret": "synthetic-service-secret-32-bytes", "release_id": "synthetic"},
            "proxy_url": "", "allowed_origin": "https://cloudcode-pa.googleapis.com",
            "agy": {"protocol_version": 2, "backend": "agy_tui", "adapter_revision": revision,
                "source_sha256": AGY_161_SHA256,
                "binary_path": "/usr/local/bin/agy-1.6.1", "module_root": root, "work_root": work_root,
                "max_workers": 2, "memory_mib": 0}
        }))
        .unwrap();
        (cfg, work_root)
    }

    /// 按规范登记路径构造用于 run_job 校验的配置，同时计算与 controller_identity 一致的身份。
    fn canonical_hot_cfg(cfg: &SenderConfig) -> SenderConfig {
        let mut out = cfg.clone();
        if let Some(agy) = out.agy.as_mut() {
            let rev = agy.adapter_revision.as_ref().unwrap().clone();
            agy.module_root = format!("/run/v3/agy-kernels/{rev}");
            agy.work_root = format!("/native/agy/kernels/{rev}");
        }
        out
    }

    fn canonical_identity(cfg: &SenderConfig) -> Result<String, AppError> {
        controller_identity(&canonical_hot_cfg(cfg))
    }

    /// 实测双监督器蓝绿热切核全链路：热加载等待新监督器就绪、新旧并存路由（新请求→B，热续轮/关联搜索/tools/cancel→排空 A）、
    /// 聚合状态汇报、排空 A 空闲即退场写 stopped.json 且退休后仍保留 retired_finalized 终态证明。@return 无。
    #[tokio::test]
    async fn dual_supervisor_hot_switch_routes_in_flight_tools_search_cancel_and_reaps_draining() {
        let base = guard(
            temp_dir().join(format!("agy-hot-switch-{}", Uuid::new_v4().simple())),
            |path| {
                let _ = fs::remove_dir_all(path);
            },
        );
        fs::create_dir_all(&*base).unwrap();
        let (cfg_a, work_a) = build_hot_switch_fixture(&base, 'a', false);
        let (cfg_b, _work_b) = build_hot_switch_fixture(&base, 'b', false);
        let canon_a = canonical_hot_cfg(&cfg_a);
        let canon_b = canonical_hot_cfg(&cfg_b);
        let rev_a = "a".repeat(64);
        let rev_b = "b".repeat(64);

        let current_cfg = Arc::new(std::sync::Mutex::new(cfg_a.clone()));
        let loader = {
            let current_cfg = current_cfg.clone();
            move || Ok(current_cfg.lock().unwrap().clone())
        };
        let pool = Arc::new(AgyPool::default());

        // 1. 预加载 A，并投递两个在途长任务（一个用于工具续轮/回填与关联搜索，一个用于取消对账）。
        let r1 = pool
            .reload_with(&loader, canonical_identity, &rev_a, Duration::from_secs(10))
            .await
            .unwrap();
        assert_eq!(r1["loaded_adapter_revision"], rev_a);
        assert_eq!(r1["draining_controllers"], 0);

        let held_tool_id = Uuid::new_v4().to_string();
        let held_cancel_id = Uuid::new_v4().to_string();
        let mut ws1 = false;
        let resp_hold1 = pool
            .run_job(
                &canon_a,
                "",
                held_tool_id.clone(),
                7,
                json!({"schema_version":1,"type":"submit","request_id":held_tool_id,"body":{"hold":true}}),
                Instant::now() + Duration::from_secs(15),
                &mut ws1,
            )
            .await
            .unwrap();
        assert!(ws1);
        let mut stream_hold1 = resp_hold1.into_body().into_data_stream();
        let first_chunk = timeout(Duration::from_secs(3), stream_hold1.next())
            .await
            .unwrap()
            .unwrap()
            .unwrap();
        let first_event: Value = serde_json::from_slice(&first_chunk).unwrap();
        assert_eq!(first_event["event"]["revision"], rev_a);

        let mut ws2 = false;
        let resp_hold2 = pool
            .run_job(
                &canon_a,
                "",
                held_cancel_id.clone(),
                7,
                json!({"schema_version":1,"type":"submit","request_id":held_cancel_id,"body":{"hold":true}}),
                Instant::now() + Duration::from_secs(15),
                &mut ws2,
            )
            .await
            .unwrap();
        assert!(ws2);
        let mut stream_hold2 = resp_hold2.into_body().into_data_stream();
        let _ = timeout(Duration::from_secs(3), stream_hold2.next())
            .await
            .unwrap()
            .unwrap()
            .unwrap();

        // 2. 将当前配置切为 B 并显式热加载：必须完成 B 的 supervisor_ready 且不中断 A 的两个在途任务。
        *current_cfg.lock().unwrap() = cfg_b.clone();
        let r2 = pool
            .reload_with(&loader, canonical_identity, &rev_b, Duration::from_secs(10))
            .await
            .unwrap();
        assert_eq!(r2["reloaded"], true);
        assert_eq!(r2["agy_hot_switch_protocol"], AGY_HOT_SWITCH_PROTOCOL);
        assert_eq!(r2["loaded_adapter_revision"], rev_b);
        assert_eq!(r2["draining_controllers"], 1);
        assert_eq!(r2["draining_active"], 2);

        // 核对 status 聚合 active + draining。
        let st = pool.status(&cfg_b).await;
        assert_eq!(st["agy_hot_switch_protocol"], AGY_HOT_SWITCH_PROTOCOL);
        assert_eq!(st["selected_adapter_revision"], rev_b);
        assert_eq!(st["loaded_adapter_revision"], rev_b);
        assert_eq!(st["draining_controllers"], 1);
        assert_eq!(st["draining_active"], 2);
        assert_eq!(st["max_draining_controllers"], MAX_DRAINING_CONTROLLERS);
        assert_eq!(st["active"], 2);
        assert_eq!(st["workers"], 2);
        assert_eq!(pool.active().await, 2);

        // 3. 新会话请求必须路由到 B。
        let new_req_id = Uuid::new_v4().to_string();
        let mut ws_new = false;
        let resp_new = pool
            .run_job(
                &canon_b,
                "",
                new_req_id.clone(),
                7,
                json!({"schema_version":1,"type":"submit","request_id":new_req_id,"body":{}}),
                Instant::now() + Duration::from_secs(5),
                &mut ws_new,
            )
            .await
            .unwrap();
        let new_event: Value =
            serde_json::from_slice(&to_bytes(resp_new.into_body(), usize::MAX).await.unwrap())
                .unwrap();
        assert_eq!(new_event["served_by"], rev_b);

        // 4. 热工具续轮（previous_tool_attempt + previous_tool_revision=A）必须精确路由到排空中的 A，
        //    且 route_module_root 返回 A 自身的 module_root 而非 B 的。
        let routed_root = pool
            .route_module_root(&cfg_b, Some((held_tool_id.as_str(), Some(rev_a.as_str()))))
            .await;
        assert_eq!(routed_root, cfg_a.agy.as_ref().unwrap().module_root);

        let cont_id = Uuid::new_v4().to_string();
        let mut ws_cont = false;
        let resp_cont = pool
            .run_job(
                &canon_b,
                "",
                cont_id.clone(),
                7,
                json!({
                    "schema_version":1,"type":"submit","request_id":cont_id,
                    "previous_tool_attempt":held_tool_id,"previous_tool_revision":rev_a,"body":{}
                }),
                Instant::now() + Duration::from_secs(5),
                &mut ws_cont,
            )
            .await
            .unwrap();
        let cont_event: Value =
            serde_json::from_slice(&to_bytes(resp_cont.into_body(), usize::MAX).await.unwrap())
                .unwrap();
        assert_eq!(cont_event["served_by"], rev_a);

        // 5. 关联搜索路由至排空 A，独立搜索路由至新活跃 B。
        let corr_search_id = Uuid::new_v4().to_string();
        let mut ws_cs = false;
        let resp_cs = pool
            .run_job(
                &canon_b,
                "",
                corr_search_id.clone(),
                7,
                json!({
                    "schema_version":1,"type":"search","request_id":corr_search_id,
                    "body":{"query":"q","previous_request_id":held_tool_id}
                }),
                Instant::now() + Duration::from_secs(5),
                &mut ws_cs,
            )
            .await
            .unwrap();
        let cs_event: Value =
            serde_json::from_slice(&to_bytes(resp_cs.into_body(), usize::MAX).await.unwrap())
                .unwrap();
        assert_eq!(cs_event["served_by"], rev_a);

        let indep_search_id = Uuid::new_v4().to_string();
        let mut ws_is = false;
        let resp_is = pool
            .run_job(
                &canon_b,
                "",
                indep_search_id.clone(),
                7,
                json!({
                    "schema_version":1,"type":"search","request_id":indep_search_id,
                    "body":{"query":"independent"}
                }),
                Instant::now() + Duration::from_secs(5),
                &mut ws_is,
            )
            .await
            .unwrap();
        let is_event: Value =
            serde_json::from_slice(&to_bytes(resp_is.into_body(), usize::MAX).await.unwrap())
                .unwrap();
        assert_eq!(is_event["served_by"], rev_b);

        // 6. finish_tools 路由至排空 A 并完成 held_tool_id 收口。
        let finish_req_id = Uuid::new_v4().to_string();
        let completion: AgyToolCompletion = serde_json::from_value(json!({
            "request": {"account_id": 17, "environment_id": "synthetic", "generation": 2,
                "request_id": finish_req_id, "deadline_unix_ms": now_ms() + 10_000, "method": "POST",
                "target_url": "https://cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
                "headers": [], "preserve_header_casing": false},
            "api_token_id": 7, "previous_request_id": held_tool_id, "body": {"contents": []}
        }))
        .unwrap();
        let finished = pool
            .finish_tools(completion, Instant::now() + Duration::from_secs(5))
            .await
            .unwrap();
        assert_eq!(finished["finished"], true);
        // 消费完 hold1 尾事件使流释放。
        while timeout(Duration::from_secs(2), stream_hold1.next())
            .await
            .ok()
            .flatten()
            .is_some()
        {}

        // 7. cancel_await_finalized 路由至排空 A 并拿到 cancelled 终态。
        let outcome = pool
            .cancel_await_finalized(&held_cancel_id, 7, false, Duration::from_secs(3))
            .await
            .unwrap();
        assert!(matches!(
            outcome,
            AgyCancelOutcome::Finalized { ref event, .. } if event["status"] == "cancelled"
        ));
        while timeout(Duration::from_secs(2), stream_hold2.next())
            .await
            .ok()
            .flatten()
            .is_some()
        {}

        // 8. 排空 A 已完全空闲：reap_draining_controllers 忽略 RSS 立即优雅退场并落盘 stopped.json。
        pool.reap_draining_controllers().await;
        let st_after = pool.status(&cfg_b).await;
        assert_eq!(st_after["draining_controllers"], 0);
        assert_eq!(st_after["draining_active"], 0);
        assert_eq!(st_after["loaded_adapter_revision"], rev_b);
        assert!(
            !requires_reconciliation(&work_a, &HashSet::new()).unwrap(),
            "优雅退场的排空监督器必须落盘 stopped.json，不误触 requires_reconciliation"
        );

        // 9. 即使排空 A 已退场，池级 retired_finalized 仍可查回刚结束作业的终态证明。
        let retired_outcome = pool
            .cancel_await_finalized(&held_cancel_id, 7, false, Duration::from_secs(2))
            .await
            .unwrap();
        assert!(matches!(
            retired_outcome,
            AgyCancelOutcome::Finalized { ref event, .. } if event["status"] == "cancelled"
        ));

        pool.shutdown_idle().await;
    }

    /// 实测热切失败保活、目标目录对账门禁、A→B→A 往返无重启提升、排空容量上限与旧监督器崩溃隔离。@return 无。
    #[tokio::test]
    async fn dual_supervisor_roundtrip_capacity_reconcile_and_crash_isolation() {
        let base = guard(
            temp_dir().join(format!("agy-hot-edge-{}", Uuid::new_v4().simple())),
            |path| {
                let _ = fs::remove_dir_all(path);
            },
        );
        fs::create_dir_all(&*base).unwrap();
        let (cfg_a, _work_a) = build_hot_switch_fixture(&base, 'a', false);
        let (cfg_b, _work_b) = build_hot_switch_fixture(&base, 'b', false);
        let (cfg_c, _work_c) = build_hot_switch_fixture(&base, 'c', false);
        let (cfg_d, _work_d) = build_hot_switch_fixture(&base, 'd', false);
        let (cfg_bad, _work_bad) = build_hot_switch_fixture(&base, 'e', true);
        let (cfg_dirty, work_dirty) = build_hot_switch_fixture(&base, 'f', false);
        let dirty_gen = work_dirty.join("deadbeefdeadbeefdeadbeefdeadbeef");
        fs::create_dir_all(&dirty_gen).unwrap();
        fs::write(dirty_gen.join("supervisor.json"), b"{}").unwrap();

        let canon_a = canonical_hot_cfg(&cfg_a);
        let canon_b = canonical_hot_cfg(&cfg_b);
        let canon_c = canonical_hot_cfg(&cfg_c);

        let rev_a = "a".repeat(64);
        let rev_b = "b".repeat(64);
        let rev_c = "c".repeat(64);
        let rev_d = "d".repeat(64);
        let rev_bad = "e".repeat(64);
        let rev_dirty = "f".repeat(64);

        let current_cfg = Arc::new(std::sync::Mutex::new(cfg_a.clone()));
        let loader = {
            let current_cfg = current_cfg.clone();
            move || Ok(current_cfg.lock().unwrap().clone())
        };
        let pool = Arc::new(AgyPool::default());

        // 启动 A 并占住一个活跃作业，记录 A 的 PID。
        pool.reload_with(&loader, canonical_identity, &rev_a, Duration::from_secs(10))
            .await
            .unwrap();
        let pid_a = pool
            .state
            .lock()
            .await
            .controller
            .as_ref()
            .unwrap()
            .resident_bytes()
            .await
            .unwrap()
            .0;
        let hold_a = Uuid::new_v4().to_string();
        let mut ws_a = false;
        let resp_a = pool
            .run_job(
                &canon_a,
                "",
                hold_a.clone(),
                7,
                json!({"schema_version":1,"type":"submit","request_id":hold_a,"body":{"hold":true}}),
                Instant::now() + Duration::from_secs(20),
                &mut ws_a,
            )
            .await
            .unwrap();
        let mut stream_a = resp_a.into_body().into_data_stream();
        let _ = timeout(Duration::from_secs(3), stream_a.next())
            .await
            .unwrap()
            .unwrap()
            .unwrap();

        // 1. 目标监督器启动失败（未发 supervisor_ready）时 reload 失败，且原活跃 A 毫发无损。
        *current_cfg.lock().unwrap() = cfg_bad.clone();
        assert!(
            pool.reload_with(&loader, canonical_identity, &rev_bad, Duration::from_secs(5))
                .await
                .is_err()
        );
        assert_eq!(
            pool.state
                .lock()
                .await
                .controller
                .as_ref()
                .unwrap()
                .adapter_revision
                .as_deref(),
            Some(rev_a.as_str())
        );

        // 2. 目标 work_root 缺 stopped.json 时 reload 返回对账拒绝，且原活跃 A 毫发无损。
        *current_cfg.lock().unwrap() = cfg_dirty.clone();
        let err_dirty = pool
            .reload_with(&loader, canonical_identity, &rev_dirty, Duration::from_secs(5))
            .await
            .unwrap_err();
        assert!(matches!(
            err_dirty,
            AppError::ServiceUnavailable(ref msg) if msg.contains("需要环境对账")
        ));
        assert_eq!(
            pool.state
                .lock()
                .await
                .controller
                .as_ref()
                .unwrap()
                .adapter_revision
                .as_deref(),
            Some(rev_a.as_str())
        );

        // 3. A → B 切核，再在 B 上起一个活跃任务，随后往返 B → A：必须直接提升原 PID 的 A，绝不重建也不触发对账错误。
        *current_cfg.lock().unwrap() = cfg_b.clone();
        pool.reload_with(&loader, canonical_identity, &rev_b, Duration::from_secs(10))
            .await
            .unwrap();
        let hold_b = Uuid::new_v4().to_string();
        let mut ws_b = false;
        let resp_b = pool
            .run_job(
                &canon_b,
                "",
                hold_b.clone(),
                7,
                json!({"schema_version":1,"type":"submit","request_id":hold_b,"body":{"hold":true}}),
                Instant::now() + Duration::from_secs(20),
                &mut ws_b,
            )
            .await
            .unwrap();
        let mut stream_b = resp_b.into_body().into_data_stream();
        let _ = timeout(Duration::from_secs(3), stream_b.next())
            .await
            .unwrap()
            .unwrap()
            .unwrap();

        *current_cfg.lock().unwrap() = cfg_a.clone();
        pool.reload_with(&loader, canonical_identity, &rev_a, Duration::from_secs(10))
            .await
            .unwrap();
        let promoted_pid_a = pool
            .state
            .lock()
            .await
            .controller
            .as_ref()
            .unwrap()
            .resident_bytes()
            .await
            .unwrap()
            .0;
        assert_eq!(promoted_pid_a, pid_a, "A→B→A 往返应直接提升存活 draining A，复用原进程");

        // 4. 再切到 C 并起活跃任务（此时 draining=[B, A] 已达上限 2，active=C 忙碌），尝试切 D 必须报排空上限 503 并保留 C。
        *current_cfg.lock().unwrap() = cfg_c.clone();
        pool.reload_with(&loader, canonical_identity, &rev_c, Duration::from_secs(10))
            .await
            .unwrap();
        let hold_c = Uuid::new_v4().to_string();
        let mut ws_c = false;
        let resp_c = pool
            .run_job(
                &canon_c,
                "",
                hold_c.clone(),
                7,
                json!({"schema_version":1,"type":"submit","request_id":hold_c,"body":{"hold":true}}),
                Instant::now() + Duration::from_secs(20),
                &mut ws_c,
            )
            .await
            .unwrap();
        let mut stream_c = resp_c.into_body().into_data_stream();
        let _ = timeout(Duration::from_secs(3), stream_c.next())
            .await
            .unwrap()
            .unwrap()
            .unwrap();

        *current_cfg.lock().unwrap() = cfg_d.clone();
        let err_cap = pool
            .reload_with(&loader, canonical_identity, &rev_d, Duration::from_secs(5))
            .await
            .unwrap_err();
        assert!(matches!(
            err_cap,
            AppError::ServiceUnavailable(ref msg) if msg.contains("排空监督器已达上限")
        ));
        assert_eq!(
            pool.state
                .lock()
                .await
                .controller
                .as_ref()
                .unwrap()
                .adapter_revision
                .as_deref(),
            Some(rev_c.as_str())
        );

        // 5. 注入排空 A 异常崩溃，确认活跃 C 仍能正常处理新请求且毫不受影响。
        let crash_id = Uuid::new_v4().to_string();
        let mut ws_crash = false;
        let _ = pool
            .run_job(
                &canon_c,
                "",
                crash_id.clone(),
                7,
                json!({
                    "schema_version":1,"type":"submit","request_id":crash_id,
                    "previous_tool_attempt":hold_a,"previous_tool_revision":rev_a,
                    "body":{"crash":true}
                }),
                Instant::now() + Duration::from_secs(5),
                &mut ws_crash,
            )
            .await;
        // 等待排空 A 异常退出并被 reader 标记 closed。
        timeout(Duration::from_secs(3), async {
            loop {
                let a_closed = pool.state.lock().await.draining.iter().any(|c| {
                    c.adapter_revision.as_deref() == Some(rev_a.as_str())
                        && c.closed.load(Ordering::Acquire)
                });
                if a_closed {
                    break;
                }
                sleep(Duration::from_millis(15)).await;
            }
        })
        .await
        .unwrap();

        *current_cfg.lock().unwrap() = cfg_c.clone();
        let probe_c = Uuid::new_v4().to_string();
        let mut ws_pc = false;
        let resp_pc = pool
            .run_job(
                &canon_c,
                "",
                probe_c.clone(),
                7,
                json!({"schema_version":1,"type":"submit","request_id":probe_c,"body":{}}),
                Instant::now() + Duration::from_secs(5),
                &mut ws_pc,
            )
            .await
            .unwrap();
        let pc_event: Value =
            serde_json::from_slice(&to_bytes(resp_pc.into_body(), usize::MAX).await.unwrap())
                .unwrap();
        assert_eq!(pc_event["served_by"], rev_c);

        // 清理全部剩余子进程。
        pool.stop_controller_for_test().await;
    }
}
