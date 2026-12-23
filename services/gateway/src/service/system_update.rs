//! 部署级维护准入。流响应持有活动证明直到 EOF 或断连。

#[cfg(unix)]
use std::collections::BTreeMap;
#[cfg(unix)]
use std::fs::{OpenOptions, symlink_metadata};
#[cfg(unix)]
use std::io::{ErrorKind, Read};
#[cfg(unix)]
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::Path;
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, LazyLock, Mutex};
use std::task::{Context, Poll, Waker};

use axum::body::{Body, Bytes};
use axum::extract::Request;
use axum::http::{Method, StatusCode};
use axum::middleware::Next;
use axum::response::{IntoResponse, Response};
use axum::{Error as AxumError, Json};
use http_body::{Body as HttpBody, Frame, SizeHint};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use subtle::ConstantTimeEq;
use tokio::sync::watch;
use uuid::Uuid;

use crate::error::AppError;
use crate::service::runtime_bridge::{update_admitted, update_control_admitted};

static ACTIVITIES: LazyLock<Mutex<usize>> = LazyLock::new(|| Mutex::new(0));
static INFERENCE_CUTOVER: LazyLock<watch::Sender<Option<CutoverScope>>> =
    LazyLock::new(|| watch::channel(None).0);

/// 同代切换的推理范围，原回执保全与当前生成取消分别协商。
#[derive(Clone, Copy, Debug)]
pub(super) struct CutoverScope {
    pub(super) epoch: Uuid,
    pub(super) preserve_tui: bool,
    pub(super) cancel_tui_inference: bool,
}

/// 维护前接纳的推理和预热使用同一代关闭信号。
#[derive(Clone, Debug)]
pub(crate) struct InferenceCutover {
    epoch: watch::Receiver<Option<CutoverScope>>,
    protected_tui: Arc<AtomicBool>,
    interrupted: Arc<AtomicBool>,
}

impl InferenceCutover {
    /// 将同一请求的切换订阅与实际中断标记绑定。@param epoch 切换代次订阅。@return 请求信号。
    pub(super) fn new(epoch: watch::Receiver<Option<CutoverScope>>) -> Self {
        Self {
            epoch,
            protected_tui: Arc::new(AtomicBool::new(false)),
            interrupted: Arc::new(AtomicBool::new(false)),
        }
    }

    /// 在登记活动前订阅，避免错过关闭准入后发布的信号。@return 当前代的订阅。
    pub(crate) fn subscribe() -> Self {
        Self::new(INFERENCE_CUTOVER.subscribe())
    }

    /// 已接续或开始交付工具的 V2 工作在账号滚动时自然完成。@return 无。
    pub(crate) fn protect_tui(&self) {
        self.protected_tui.store(true, Ordering::Release);
    }

    fn should_cancel(&self, scope: Option<CutoverScope>) -> bool {
        scope.is_some_and(|scope| {
            !scope.preserve_tui
                || scope.cancel_tui_inference
                || !self.protected_tui.load(Ordering::Acquire)
        })
    }

    /// 等待原请求之后发布的切换信号。@return 本次推理进入维护取消。
    pub(crate) async fn cancelled(&mut self) {
        while self.epoch.changed().await.is_ok() {
            if self.should_cancel(*self.epoch.borrow()) {
                return;
            }
        }
    }

    /// 核对是否已发布适用于本次请求的切换信号。@return 本次推理应当停止时为真。
    pub(crate) fn is_cancelled(&self) -> bool {
        match self.epoch.has_changed() {
            Ok(true) => self.should_cancel(*self.epoch.borrow()),
            Ok(false) => false,
            Err(_) => true,
        }
    }

    /// HTTP 边界实际选中切换时记录原因，普通断连继续沿原诊断。@return 已进入维护中断。
    pub(super) async fn interrupt(&mut self) {
        self.cancelled().await;
        self.interrupted.store(true, Ordering::Release);
    }

    /// 读取当前请求是否由 HTTP 切换分支中断。@return 已由切换中断时为真。
    pub(crate) fn interrupted(&self) -> bool {
        self.interrupted.load(Ordering::Acquire)
    }
}

/// 由 root 更新服务原子发布的双方共用门禁。
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct DeploymentGate {
    schema_version: u32,
    deployment: String,
    operation_id: Option<String>,
    epoch: String,
    phase: String,
    target_release: Option<String>,
    revision: String,
    created_at: String,
}

#[cfg(unix)]
#[derive(Deserialize, PartialEq)]
struct FrozenDatabaseIdentity {
    device: u64,
    inode: u64,
    size: u64,
    modified_ns: i128,
    changed_ns: i128,
}

#[cfg(unix)]
#[derive(Deserialize)]
struct StartupDatabaseBinding {
    operation_id: String,
    epoch: String,
    target_release: String,
    control_release: String,
}

#[cfg(unix)]
#[derive(Deserialize)]
struct StartupDatabaseRecord {
    binding: StartupDatabaseBinding,
    databases: BTreeMap<String, FrozenDatabaseIdentity>,
}

#[cfg(unix)]
impl StartupDatabaseRecord {
    fn matches(&self, gate: &DeploymentGate, release: &str, path: &Path) -> bool {
        gate.phase == "blocked"
            && gate.operation_id.as_ref() == Some(&self.binding.operation_id)
            && gate.epoch == self.binding.epoch
            && gate.target_release.as_ref() == Some(&self.binding.target_release)
            && release == self.binding.control_release
            && frozen_database_identity(path)
                .is_some_and(|actual| self.databases.get("gateway") == Some(&actual))
    }
}

#[cfg(unix)]
fn frozen_database_identity(path: &Path) -> Option<FrozenDatabaseIdentity> {
    for suffix in ["-wal", "-journal"] {
        let mut sidecar = path.as_os_str().to_owned();
        sidecar.push(suffix);
        match symlink_metadata(sidecar) {
            Ok(info) if info.is_file() && info.len() == 0 => {}
            Err(error) if error.kind() == ErrorKind::NotFound => {}
            _ => return None,
        }
    }
    let info = symlink_metadata(path).ok()?;
    (info.is_file() && info.nlink() == 1).then(|| FrozenDatabaseIdentity {
        device: info.dev(),
        inode: info.ino(),
        size: info.len(),
        modified_ns: i128::from(info.mtime()) * 1_000_000_000 + i128::from(info.mtime_nsec()),
        changed_ns: i128::from(info.ctime()) * 1_000_000_000 + i128::from(info.ctime_nsec()),
    })
}

#[cfg(unix)]
/// 开库前确认宿主已校验本次切换实际使用的网关库。
/// @param path 即将打开的 SQLite 主库。
/// @return 门禁归属、候选控制发行和冻结文件身份一致时为真。
pub(crate) fn startup_database_verified(path: &Path) -> bool {
    let Ok(directory) = std::env::var("V3_UPDATE_GATE_DIR") else {
        return false;
    };
    let Ok(release) = std::env::var("V3_RELEASE") else {
        return false;
    };
    let Ok(Some(gate)) = gate() else {
        return false;
    };
    if gate.phase != "blocked" {
        return false;
    }
    let Ok(record) = read_update_record::<StartupDatabaseRecord>(
        &Path::new(&directory).join("startup-databases.json"),
        8192,
    ) else {
        return false;
    };
    record.matches(&gate, &release, path)
}

#[cfg(not(unix))]
/// 在未接入宿主门禁的系统上使用标准完整性检查。
/// @param _path 即将打开的数据库。
/// @return 始终为假。
pub(crate) fn startup_database_verified(_path: &Path) -> bool {
    false
}

/// 一项真实在途活动的 RAII 证明。
pub struct UpdateActivity;

/// 原响应体的维护归属；客户端断连时同时收口专用监护。
struct TrackedBody {
    state: Arc<Mutex<TrackedBodyState>>,
    cancellation: Option<tokio::task::JoinHandle<()>>,
}

/// 供原HTTP读取与维护取消共同核对的单份响应状态。
struct TrackedBodyState {
    inner: Body,
    activity: Option<Arc<UpdateActivity>>,
    _sse: Option<crate::service::slot_lifecycle::SseGuard>,
    interrupted: bool,
    waker: Option<Waker>,
}

impl TrackedBody {
    /// 让维护监护独立于HTTP写窗口，原工具首帧保护与取消在同一响应锁内核对。
    /// @param inner 原响应体。@param activity 原在途证明。@param cutover 本次维护订阅。@param sse 可选 SSE 活跃计数守卫。
    /// @return 沿原生命周期交付的响应体。
    fn new(
        inner: Body,
        activity: Option<Arc<UpdateActivity>>,
        cutover: Option<InferenceCutover>,
        sse: Option<crate::service::slot_lifecycle::SseGuard>,
    ) -> Self {
        let state = Arc::new(Mutex::new(TrackedBodyState {
            inner,
            activity,
            _sse: sse,
            interrupted: false,
            waker: None,
        }));
        let cancellation = cutover.map(|mut signal| {
            let state = Arc::downgrade(&state);
            tokio::spawn(async move {
                while signal.epoch.changed().await.is_ok() {
                    let Some(state) = state.upgrade() else { return };
                    let (upstream, activity, waker) = {
                        let mut state = state.lock().unwrap_or_else(|error| error.into_inner());
                        if !signal.should_cancel(*signal.epoch.borrow()) {
                            continue;
                        }
                        // poll_frame可能刚登记工具保护；取得同一锁后再解释实际取消范围。
                        signal.interrupted.store(true, Ordering::Release);
                        state.interrupted = true;
                        (
                            std::mem::replace(&mut state.inner, Body::empty()),
                            state.activity.take(),
                            state.waker.take(),
                        )
                    };
                    // V2后台仍持有自己的活动证明，回执与用量收口后才归还最后一个名额。
                    drop(upstream);
                    drop(activity);
                    if let Some(waker) = waker {
                        waker.wake();
                    }
                    return;
                }
            })
        });
        Self {
            state,
            cancellation,
        }
    }
}

impl Drop for TrackedBody {
    fn drop(&mut self) {
        if let Some(cancellation) = self.cancellation.take() {
            cancellation.abort();
        }
    }
}

impl HttpBody for TrackedBody {
    type Data = Bytes;
    type Error = AxumError;

    fn poll_frame(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, Self::Error>>> {
        let mut state = self.state.lock().unwrap_or_else(|error| error.into_inner());
        if state.interrupted {
            state.interrupted = false;
            return Poll::Ready(Some(Err(AxumError::new(std::io::Error::other(
                "平台更新已中断推理流",
            )))));
        }
        state.waker = Some(cx.waker().clone());
        let result = Pin::new(&mut state.inner).poll_frame(cx);
        if matches!(&result, Poll::Ready(None) | Poll::Ready(Some(Err(_)))) {
            state.activity.take();
        }
        result
    }

    fn is_end_stream(&self) -> bool {
        let state = self.state.lock().unwrap_or_else(|error| error.into_inner());
        !state.interrupted && state.inner.is_end_stream()
    }
    fn size_hint(&self) -> SizeHint {
        let state = self.state.lock().unwrap_or_else(|error| error.into_inner());
        if state.interrupted {
            // 取消错误尚待交付，不能让HTTP编码器把空上游解释成成功的零字节响应。
            SizeHint::default()
        } else {
            state.inner.size_hint()
        }
    }
}

impl Drop for UpdateActivity {
    fn drop(&mut self) {
        let mut active = ACTIVITIES.lock().unwrap_or_else(|error| error.into_inner());
        *active = active.saturating_sub(1);
    }
}

#[cfg(unix)]
/// 读取由宿主发布的私有更新记录。@param path 固定路径。@param limit 最大字节数。@return 校验后的记录。
pub(crate) fn read_update_record<T: serde::de::DeserializeOwned>(
    path: &Path,
    limit: u64,
) -> Result<T, AppError> {
    let error = || AppError::ServiceUnavailable("平台维护状态需要对账".into());
    let mut file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
        .map_err(|_| error())?;
    let info = file.metadata().map_err(|_| error())?;
    if !info.is_file()
        || info.len() > limit
        || info.mode() & 0o077 != 0
        || info.nlink() != 1
        || info.uid() != unsafe { libc::geteuid() }
    {
        return Err(error());
    }
    let mut raw = Vec::new();
    file.by_ref()
        .take(limit + 1)
        .read_to_end(&mut raw)
        .map_err(|_| error())?;
    if raw.len() as u64 > limit {
        return Err(error());
    }
    serde_json::from_slice(&raw).map_err(|_| error())
}

#[cfg(unix)]
fn read_gate(path: &Path, deployment: &str) -> Result<DeploymentGate, AppError> {
    let gate: DeploymentGate = read_update_record(path, 8192)?;
    if gate.schema_version != 1
        || deployment.is_empty()
        || gate.deployment != deployment
        || !matches!(gate.phase.as_str(), "idle" | "blocked")
        || Uuid::parse_str(&gate.epoch).is_err()
        || Uuid::parse_str(&gate.revision).is_err()
        || (gate.phase == "blocked"
            && gate
                .operation_id
                .as_ref()
                .is_none_or(|value| Uuid::parse_str(value).is_err()))
        || (gate.phase == "idle" && (gate.operation_id.is_some() || gate.target_release.is_some()))
    {
        return Err(AppError::ServiceUnavailable("平台维护状态需要对账".into()));
    }
    Ok(gate)
}

#[cfg(not(unix))]
fn read_gate(_path: &Path, _deployment: &str) -> Result<DeploymentGate, AppError> {
    Err(AppError::ServiceUnavailable(
        "当前平台未接入 Linux 系统更新底座".into(),
    ))
}

fn gate() -> Result<Option<DeploymentGate>, AppError> {
    let directory = std::env::var("V3_UPDATE_GATE_DIR").unwrap_or_default();
    if directory.is_empty() {
        return Ok(None);
    }
    read_gate(
        &Path::new(&directory).join("admission.json"),
        &std::env::var("V3_DEPLOYMENT_ID").unwrap_or_default(),
    )
    .map(Some)
}

/// 数据库初始化前核对底座维护记录，未知门禁禁止继续启动。
/// @return 已明确识别启用状态或门禁错误。
pub fn validate_startup() -> Result<(), AppError> {
    gate().map(|_| ())
}

/// 在同一锁内核验持久维护门禁并登记活动（供已通过 HTTP 前门准入的在途请求续办，不受 `slot-drain` 误伤）。
/// @return 活动证明；离线维护门禁非空闲时拒绝新工作。
pub fn admission() -> Result<UpdateActivity, AppError> {
    let mut active = ACTIVITIES.lock().unwrap_or_else(|error| error.into_inner());
    if gate()?.is_some_and(|value| value.phase != "idle") {
        return Err(AppError::ServiceUnavailable("平台正在维护，请稍后重试".into()));
    }
    *active += 1;
    Ok(UpdateActivity)
}

/// 在原活动锁内区分合法维护等待、槽位待机/排空与门禁故障，后台轮询等待不占用活动名额。
/// @return 开放时的活动证明、合法维护或槽位排空时的 None，或需要对账的门禁错误。
pub(crate) fn background_admission() -> Result<Option<UpdateActivity>, AppError> {
    if crate::service::slot_lifecycle::current_stage()
        == crate::service::slot_lifecycle::SlotStage::Standby
        || crate::service::slot_lifecycle::is_slot_draining()
    {
        return Ok(None);
    }
    let mut active = ACTIVITIES.lock().unwrap_or_else(|error| error.into_inner());
    if gate()?.is_some_and(|value| value.phase != "idle") {
        return Ok(None);
    }
    *active += 1;
    Ok(Some(UpdateActivity))
}

/// 允许原在途账号任务完成必要凭据解析，和 ACK 共用登记锁。
/// @param admitted 只读复核原账号仍持有活动或运行租约。
/// @return 被跟踪的有限续接活动。
pub fn continuation(admitted: impl FnOnce() -> bool) -> Result<UpdateActivity, AppError> {
    let mut active = ACTIVITIES.lock().unwrap_or_else(|error| error.into_inner());
    if gate()?.is_some_and(|value| value.phase != "idle") && !admitted() {
        return Err(AppError::ServiceUnavailable(
            "平台维护中，账号没有在途工作".into(),
        ));
    }
    *active += 1;
    Ok(UpdateActivity)
}

/// 登记有限内部认领后核对原运行作业，防止暂停时打断原 CLI 准备。
/// @param account_id 原账号。
/// @param owner 原作业来源。
/// @return 已跟踪且有实际登记的续接活动。
pub async fn cli_admission(account_id: i64, owner: &str) -> Result<UpdateActivity, AppError> {
    let (activity, blocked) = {
        let mut active = ACTIVITIES.lock().unwrap_or_else(|error| error.into_inner());
        let blocked = gate()?.is_some_and(|value| value.phase != "idle");
        *active += 1;
        (UpdateActivity, blocked)
    };
    if blocked && !update_admitted(account_id, owner).await? {
        return Err(AppError::ServiceUnavailable(
            "平台维护中，原任务登记已经失效".into(),
        ));
    }
    Ok(activity)
}

/// 在实际准入锁内返回 ACK 和活动计数，未知状态保持明确失败。
/// @return 当前门禁及进程活动。
pub fn snapshot() -> Result<Value, AppError> {
    let active = ACTIVITIES.lock().unwrap_or_else(|error| error.into_inner());
    let Some(gate) = gate()? else {
        return Ok(json!({
            "enabled": false,
            "phase": "idle",
            "epoch": null,
            "active": *active,
            "slot": crate::service::slot_lifecycle::current_slot(),
            "stage": crate::service::slot_lifecycle::current_stage().as_str(),
            "draining": crate::service::slot_lifecycle::is_slot_draining(),
            "sse_active": crate::service::slot_lifecycle::sse_active(),
            "ws_active": crate::service::slot_lifecycle::ws_active(),
        }));
    };
    let mut value =
        serde_json::to_value(gate).map_err(|_| AppError::Internal("维护状态编码失败".into()))?;
    value["active"] = json!(*active);
    value["enabled"] = json!(true);
    value["inference_cutover"] = json!(true);
    value["tui_receipt_cutover"] = json!(true);
    value["tui_inference_cutover"] = json!(true);
    value["slot"] = json!(crate::service::slot_lifecycle::current_slot());
    value["stage"] = json!(crate::service::slot_lifecycle::current_stage().as_str());
    value["draining"] = json!(crate::service::slot_lifecycle::is_slot_draining());
    value["sse_active"] = json!(crate::service::slot_lifecycle::sse_active());
    value["ws_active"] = json!(crate::service::slot_lifecycle::ws_active());
    Ok(value)
}

/// 在宿主已经封闭准入的同一代发布推理关闭信号。
/// @param operation 原维护操作。@param epoch 原维护代次。@param preserve_tui 是否保留原 V2 回执。
/// @param cancel_tui_inference 是否同时取消已进入工具保护的当前生成。@return 同代接管证明。
pub(crate) fn cutover(
    operation: &str,
    epoch: &str,
    preserve_tui: bool,
    cancel_tui_inference: bool,
) -> Result<Value, AppError> {
    let _active = ACTIVITIES.lock().unwrap_or_else(|error| error.into_inner());
    let current = gate()?.ok_or_else(|| AppError::BadRequest("未启用平台更新门禁".into()))?;
    if current.phase != "blocked"
        || current.operation_id.as_deref() != Some(operation)
        || current.epoch != epoch
    {
        return Err(AppError::BadRequest("更新操作或代次已经变化".into()));
    }
    let epoch_id =
        Uuid::parse_str(epoch).map_err(|_| AppError::BadRequest("更新代次无效".into()))?;
    if INFERENCE_CUTOVER.borrow().is_some_and(|scope| {
        scope.epoch == epoch_id
            && (scope.preserve_tui != preserve_tui
                || scope.cancel_tui_inference != cancel_tui_inference)
    }) {
        return Err(AppError::Conflict("本次更新已冻结推理切换范围".into()));
    }
    INFERENCE_CUTOVER.send_if_modified(|current| {
        if current.is_some_and(|scope| scope.epoch == epoch_id) {
            return false;
        }
        *current = Some(CutoverScope {
            epoch: epoch_id,
            preserve_tui,
            cancel_tui_inference,
        });
        true
    });
    Ok(
        json!({"operation_id":operation,"epoch":epoch,"accepted":true,"preserve_tui":preserve_tui,
        "cancel_tui_inference":cancel_tui_inference}),
    )
}

fn exempt(method: &Method, path: &str) -> bool {
    path == "/admin/runtime/system-update/status"
        || path == "/admin/runtime/system-update/ack"
        || path == "/admin/runtime/system-update/cutover"
        || path == "/admin/runtime/system-update/slot-drain"
        || path == "/admin/runtime/system-update/slot-resume"
        || path == "/admin/runtime/system-update/live-replay"
        || path.starts_with("/internal/standby/")
        || (*method == Method::POST
            && path
                .strip_prefix("/admin/runtime/system-update/tui-receipts/")
                .is_some_and(|suffix| {
                    suffix.split_once('/').is_some_and(|(account, id)| {
                        !account.is_empty() && !id.is_empty() && !id.contains('/')
                    })
                }))
        || path.starts_with("/runtime/api/system-updates/")
        || path == "/runtime/logout"
        || path == "/admin/runtime/session"
        || (path.starts_with("/runtime/api/accounts/login/")
            && (path.ends_with("/code") || path.ends_with("/commit") || *method == Method::DELETE))
        || (path.starts_with("/admin/runtime/accounts/") && path.ends_with("/lease"))
        || (path.starts_with("/admin/accounts/") && path.ends_with("/oauth-credentials/resolve"))
        || (matches!(*method, Method::GET | Method::HEAD)
            && (path == "/"
                || path == "/login"
                || path == "/updates"
                || path == "/environments"
                || path.starts_with("/assets/")
                || path.starts_with("/admin/")
                || path.starts_with("/runtime/")))
}

/// 在 HTTP 边界登记完整请求和响应流，管理员观察与受证恢复独立准入。
/// @param request 当前 HTTP 请求。
/// @param next 原处理链。
/// @return 原始响应或维护错误，业务字节保持原样。
pub async fn middleware(mut request: Request, next: Next) -> Response {
    if exempt(request.method(), request.uri().path()) {
        return next.run(request).await;
    }
    if crate::service::slot_lifecycle::current_stage()
        == crate::service::slot_lifecycle::SlotStage::Standby
        || crate::service::slot_lifecycle::is_slot_draining()
    {
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            [("retry-after", "1")],
            Json(json!({
                "type": "error",
                "error": {
                    "type": "overloaded_error",
                    "code": "slot_draining",
                    "message": "控制面槽位正在切换，请重试"
                }
            })),
        )
            .into_response();
    }
    // 先订阅再登记，避免请求跨越关闭准入与发布信号之间的窗口。
    let path = request.uri().path();
    let inference = request.method() == Method::POST
        && (matches!(
            path,
            "/v1/messages"
                | "/v1/messages/"
                | "/v1/messages/count_tokens"
                | "/v1/messages/count_tokens/"
        )
            || path.strip_prefix("/v1beta/models/").is_some_and(|action| {
                action.ends_with(":generateContent") || action.ends_with(":streamGenerateContent")
            }));
    let cutover = inference.then(InferenceCutover::subscribe);
    let activity = match admission() {
        Ok(activity) => activity,
        Err(_) => {
            let closing_inference = inference
                && gate().ok().flatten().is_some_and(|current| {
                    current.phase == "blocked"
                        && Uuid::parse_str(&current.epoch).ok()
                            == INFERENCE_CUTOVER.borrow().map(|scope| scope.epoch)
                });
            let admission_id = request
                .headers()
                .get("x-v3-update-admission")
                .and_then(|value| value.to_str().ok())
                .unwrap_or("");
            let supplied = request
                .headers()
                .get("x-v3-service-token")
                .and_then(|value| value.to_str().ok())
                .unwrap_or("");
            let expected = std::env::var("V3_INTERNAL_TOKEN").unwrap_or_default();
            let valid = !closing_inference
                && admission_id.len() == 32
                && admission_id.bytes().all(|value| value.is_ascii_hexdigit())
                && expected.len() >= 32
                && bool::from(expected.as_bytes().ct_eq(supplied.as_bytes()));
            let continuation = if valid {
                let activity = {
                    let mut active = ACTIVITIES.lock().unwrap_or_else(|error| error.into_inner());
                    if gate().is_ok() {
                        *active += 1;
                        Some(UpdateActivity)
                    } else {
                        None
                    }
                };
                if activity.is_some()
                    && update_control_admitted(admission_id).await.unwrap_or(false)
                {
                    activity
                } else {
                    None
                }
            } else {
                None
            };
            let Some(activity) = continuation else {
                return (
                    StatusCode::SERVICE_UNAVAILABLE,
                    [("retry-after", "5")],
                    Json(json!({
                    "type":"error", "error":{"type":"overloaded_error","code":"system_maintenance",
                    "message":"平台正在维护，请稍后重试"}})),
                )
                    .into_response();
            };
            // 私有续接核验期间也可能发布切换信号，继续使用入口订阅。
            activity
        }
    };
    let activity = Arc::new(activity);
    let body_cutover = cutover.clone();
    let mut wait = cutover.map(|mut signal| {
        request.extensions_mut().insert(activity.clone());
        request.extensions_mut().insert(signal.clone());
        Box::pin(async move { signal.interrupt().await })
            as Pin<Box<dyn Future<Output = ()> + Send>>
    });
    let response = if let Some(stop) = wait.as_mut() {
        tokio::select! {
            biased;
            _ = stop => return AppError::ServiceUnavailable("平台更新已中断推理，请重试".into()).into_response(),
            response = next.run(request) => response,
        }
    } else {
        next.run(request).await
    };
    let (parts, body) = response.into_parts();
    let is_sse = parts
        .headers
        .get(axum::http::header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .is_some_and(|v| v.to_ascii_lowercase().starts_with("text/event-stream"));
    let sse_guard = is_sse.then(crate::service::slot_lifecycle::SseGuard::enter);
    Response::from_parts(
        parts,
        Body::new(TrackedBody::new(body, Some(activity), body_cutover, sse_guard)),
    )
}

#[cfg(all(test, unix))]
mod tests {
    use super::{
        ACTIVITIES, CutoverScope, DeploymentGate, InferenceCutover, StartupDatabaseRecord,
        TrackedBody, UpdateActivity, frozen_database_identity, read_gate,
    };
    use axum::body::{Body, Bytes};
    use futures_util::stream;
    use http_body_util::BodyExt;
    use serde_json::{from_str, from_value, json};
    use std::env::temp_dir;
    use std::fs;
    use std::os::unix::fs::PermissionsExt;
    use std::sync::Arc;
    use std::time::Duration;
    use tokio::sync::{mpsc, watch};
    use tokio_stream::wrappers::ReceiverStream;
    use uuid::Uuid;

    #[tokio::test]
    async fn response_guard_remains_until_body_eof_or_error() {
        let mut body = {
            *ACTIVITIES.lock().unwrap() += 1;
            TrackedBody::new(
                Body::from_stream(stream::iter([
                    Ok::<_, std::io::Error>(Bytes::from_static(b"first")),
                    Ok(Bytes::from_static(b"last")),
                ])),
                Some(Arc::new(UpdateActivity)),
                None,
                None,
            )
        };
        assert_eq!(
            body.frame().await.unwrap().unwrap().into_data().unwrap(),
            "first"
        );
        assert!(body.state.lock().unwrap().activity.is_some());
        assert_eq!(
            body.frame().await.unwrap().unwrap().into_data().unwrap(),
            "last"
        );
        assert!(body.state.lock().unwrap().activity.is_some());
        assert!(body.frame().await.is_none());
        assert!(body.state.lock().unwrap().activity.is_none());
        *ACTIVITIES.lock().unwrap() += 1;
        let mut failed = TrackedBody::new(
            Body::from_stream(stream::iter([Err::<Bytes, _>(std::io::Error::other(
                "合成断流",
            ))])),
            Some(Arc::new(UpdateActivity)),
            None,
            None,
        );
        assert!(failed.frame().await.unwrap().is_err());
        assert!(failed.state.lock().unwrap().activity.is_none());
    }

    /// 真实慢读HTTP窗口停滞后，普通流及V2后台转交仍须中断并归还活动。
    #[tokio::test]
    async fn http_backpressure_cutover_releases_upstream_and_activity() {
        use super::{INFERENCE_CUTOVER, middleware};
        use crate::service::tui_reconnect::{Reconnects, Reservation};
        use axum::Router;
        use axum::extract::Request;
        use axum::middleware::from_fn;
        use axum::response::Response;
        use axum::routing::post;
        use std::sync::Mutex;
        use std::sync::atomic::{AtomicUsize, Ordering};
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        use tokio::net::{TcpListener, TcpStream};
        use tokio::sync::oneshot;

        if std::env::var("FLOWER_VERIFY_HTTP_CUTOVER").as_deref() != Ok("1") {
            let status = std::process::Command::new(std::env::current_exe().unwrap())
                .args(["--exact", "service::system_update::tests::http_backpressure_cutover_releases_upstream_and_activity", "--nocapture"])
                .env("FLOWER_VERIFY_HTTP_CUTOVER", "1")
                .env_remove("V3_UPDATE_GATE_DIR")
                .status().unwrap();
            assert!(status.success());
            return;
        }
        for reconnect in [false, true] {
            INFERENCE_CUTOVER.send_replace(None);
            let observed = Arc::new(Mutex::new(None));
            let sent = Arc::new(AtomicUsize::new(0));
            let (upstream, frames) = mpsc::channel::<Result<Bytes, std::io::Error>>(1);
            let frames = Arc::new(Mutex::new(Some(frames)));
            let handler_activity = observed.clone();
            let app = Router::new()
                .route(
                    "/v1/messages",
                    post(move |request: Request| {
                        let frames = frames.clone();
                        let observed = handler_activity.clone();
                        async move {
                            let activity = request
                                .extensions()
                                .get::<Arc<UpdateActivity>>()
                                .unwrap()
                                .clone();
                            *observed.lock().unwrap() = Some(Arc::downgrade(&activity));
                            let source = Response::new(Body::from_stream(ReceiverStream::new(
                                frames.lock().unwrap().take().unwrap(),
                            )));
                            if !reconnect {
                                return source;
                            }
                            let cutover = request
                                .extensions()
                                .get::<InferenceCutover>()
                                .unwrap()
                                .clone();
                            cutover.protect_tui();
                            let index = Reconnects::default();
                            let Reservation::First(writer) =
                                index.reserve([1; 32], 1, "synthetic").unwrap()
                            else {
                                panic!("应获得初次提交权")
                            };
                            writer
                                .publish(source, Some(cutover), None, Some(activity), None)
                                .await
                                .unwrap()
                        }
                    }),
                )
                .layer(from_fn(middleware));
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let address = listener.local_addr().unwrap();
            let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
            let (closed, closed_result) = oneshot::channel();
            let sent_source = sent.clone();
            tokio::spawn(async move {
                let chunk = Bytes::from(vec![b'x'; 65536]);
                for _ in 0..2048 {
                    if upstream.send(Ok(chunk.clone())).await.is_err() {
                        let _ = closed.send(());
                        return;
                    }
                    sent_source.fetch_add(1, Ordering::Relaxed);
                }
            });
            let mut client = TcpStream::connect(address).await.unwrap();
            client
                .write_all(
                    b"POST /v1/messages HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\n\r\n",
                )
                .await
                .unwrap();
            let mut headers = [0u8; 4096];
            assert!(client.read(&mut headers).await.unwrap() > 0);
            let mut stalled = false;
            for _ in 0..30 {
                let before = sent.load(Ordering::Relaxed);
                tokio::time::sleep(Duration::from_millis(100)).await;
                if before > 0 && sent.load(Ordering::Relaxed) == before {
                    tokio::time::sleep(Duration::from_millis(100)).await;
                    if sent.load(Ordering::Relaxed) == before {
                        stalled = true;
                        break;
                    }
                }
            }
            assert!(stalled, "实际HTTP发送窗口应持续形成背压");
            eprintln!(
                "真实慢读背压已稳定200ms，V2={reconnect}，上游帧数={}",
                sent.load(Ordering::Relaxed)
            );
            INFERENCE_CUTOVER.send_replace(Some(CutoverScope {
                epoch: Uuid::new_v4(),
                preserve_tui: true,
                cancel_tui_inference: true,
            }));
            tokio::time::timeout(Duration::from_millis(500), closed_result)
                .await
                .expect("慢读连接保持打开时，上游应被维护取消")
                .unwrap();
            assert!(
                observed
                    .lock()
                    .unwrap()
                    .as_ref()
                    .unwrap()
                    .upgrade()
                    .is_none(),
                "原活动名额应实际归还"
            );
            assert_eq!(*ACTIVITIES.lock().unwrap(), 0);
            drop(client);
            server.abort();
        }
    }

    #[tokio::test]
    async fn cutover_drops_hung_inference_upstream_and_keeps_new_subscribers_open() {
        let (sender, signal) = watch::channel(None);
        let (tx, rx) = mpsc::channel::<Result<Bytes, std::io::Error>>(1);
        let cutover = InferenceCutover::new(signal);
        let mut body = TrackedBody::new(
            Body::from_stream(ReceiverStream::new(rx)),
            None,
            Some(cutover),
            None,
        );
        assert!(
            tokio::time::timeout(Duration::from_millis(10), body.frame())
                .await
                .is_err()
        );

        sender.send_replace(Some(CutoverScope {
            epoch: uuid::Uuid::new_v4(),
            preserve_tui: false,
            cancel_tui_inference: false,
        }));
        let result = tokio::time::timeout(Duration::from_secs(1), body.frame())
            .await
            .unwrap();
        assert!(result.unwrap().is_err());
        assert!(tx.is_closed());
        assert!(!InferenceCutover::new(sender.subscribe()).is_cancelled());
    }

    /// 账号滚动解除无关长流，原 V2 请求仍保留原响应及活动归还合同。@return 无。
    #[tokio::test]
    async fn scoped_cutover_keeps_v2_and_releases_ordinary_inference() {
        let (sender, receiver) = watch::channel(None);
        let mut ordinary = InferenceCutover::new(receiver.clone());
        let mut v2 = InferenceCutover::new(receiver);
        v2.protect_tui();
        sender.send_replace(Some(CutoverScope {
            epoch: uuid::Uuid::new_v4(),
            preserve_tui: true,
            cancel_tui_inference: false,
        }));
        assert!(ordinary.is_cancelled());
        assert!(!v2.is_cancelled());
        tokio::time::timeout(Duration::from_secs(1), ordinary.cancelled())
            .await
            .unwrap();
        assert!(
            tokio::time::timeout(Duration::from_millis(20), v2.cancelled())
                .await
                .is_err()
        );
    }

    /// 先交付工具首帧的旧协议保留原轮，新协商可以收口同一保护流。
    #[tokio::test]
    async fn first_tool_frame_keeps_original_scoped_protection() {
        use futures_util::StreamExt;
        let (sender, receiver) = watch::channel(None);
        let (upstream, frames) = mpsc::channel::<Result<Bytes, std::io::Error>>(1);
        let signal = InferenceCutover::new(receiver);
        let first = signal.clone();
        let source = stream::once(async move {
            first.protect_tui();
            Ok::<_, std::io::Error>(Bytes::from_static(b"tool_start"))
        })
        .chain(ReceiverStream::new(frames));
        let mut body = TrackedBody::new(Body::from_stream(source), None, Some(signal), None);
        assert_eq!(
            body.frame().await.unwrap().unwrap().into_data().unwrap(),
            "tool_start"
        );
        sender.send_replace(Some(CutoverScope {
            epoch: Uuid::new_v4(),
            preserve_tui: true,
            cancel_tui_inference: false,
        }));
        assert!(
            tokio::time::timeout(Duration::from_millis(20), upstream.closed())
                .await
                .is_err()
        );
        sender.send_replace(Some(CutoverScope {
            epoch: Uuid::new_v4(),
            preserve_tui: true,
            cancel_tui_inference: true,
        }));
        tokio::time::timeout(Duration::from_secs(1), upstream.closed())
            .await
            .unwrap();
        assert!(body.frame().await.unwrap().is_err());
    }

    /// 新语义取消当前工具生成，实际响应体断开并释放上游连接。@return 无。
    #[tokio::test]
    async fn scoped_cutover_cancels_protected_generation_when_negotiated() {
        let (sender, receiver) = watch::channel(None);
        let (upstream, frames) = mpsc::channel::<Result<Bytes, std::io::Error>>(1);
        let signal = InferenceCutover::new(receiver);
        signal.protect_tui();
        let mut body = TrackedBody::new(
            Body::from_stream(ReceiverStream::new(frames)),
            None,
            Some(signal),
            None,
        );
        sender.send_replace(Some(CutoverScope {
            epoch: uuid::Uuid::new_v4(),
            preserve_tui: true,
            cancel_tui_inference: true,
        }));
        assert!(
            tokio::time::timeout(Duration::from_secs(1), body.frame())
                .await
                .unwrap()
                .unwrap()
                .is_err()
        );
        assert!(upstream.is_closed());
    }

    #[test]
    fn gate_contract_rejects_missing_unknown_and_bad_owner() {
        let path = temp_dir().join(format!("v3-update-gate-{}.json", uuid::Uuid::new_v4()));
        assert!(read_gate(&path, "test").is_err());
        let mut value = json!({"schema_version":1,"deployment":"test","operation_id":null,
            "epoch":uuid::Uuid::new_v4().to_string(),"phase":"idle","target_release":null,
            "revision":uuid::Uuid::new_v4().to_string(),"created_at":"2026-11-11T00:00:00Z"});
        fs::write(&path, value.to_string()).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
        assert!(read_gate(&path, "test").is_ok());
        assert!(read_gate(&path, "other").is_err());
        value["phase"] = json!("unknown");
        fs::write(&path, value.to_string()).unwrap();
        assert!(read_gate(&path, "test").is_err());
        value["phase"] = json!("idle");
        value["extra"] = json!(true);
        fs::write(&path, value.to_string()).unwrap();
        assert!(read_gate(&path, "test").is_err());
        fs::remove_file(path).unwrap();
    }

    #[test]
    fn startup_receipt_is_bound_to_gate_and_unchanged_gateway_file() {
        let directory = temp_dir().join(format!("frozen-{}", Uuid::new_v4()));
        fs::create_dir(&directory).unwrap();
        let path = directory.join("gateway.sqlite");
        fs::write(&path, b"snapshot").unwrap();
        let original = frozen_database_identity(&path).unwrap();
        let mut gate: DeploymentGate = from_value(json!({
            "schema_version": 1, "deployment": "test", "operation_id": Uuid::new_v4().to_string(),
            "epoch": Uuid::new_v4().to_string(), "phase": "blocked", "target_release": "system-ci-2-1",
            "revision": Uuid::new_v4().to_string(), "created_at": "2026-11-11T00:00:00Z"
        }))
        .unwrap();
        let record: StartupDatabaseRecord = from_str(
            &json!({
                "binding": {"operation_id": gate.operation_id, "epoch": gate.epoch,
                    "target_release": gate.target_release, "control_release": "ci-2-1"},
                "databases": {"gateway": {"device": original.device, "inode": original.inode,
                    "size": original.size, "modified_ns": original.modified_ns, "changed_ns": original.changed_ns}}
            })
            .to_string(),
        )
        .unwrap();
        assert!(record.matches(&gate, "ci-2-1", &path));
        assert!(!record.matches(&gate, "ci-1-1", &path));
        let wal = directory.join("gateway.sqlite-wal");
        fs::write(&wal, b"new transaction").unwrap();
        assert!(!record.matches(&gate, "ci-2-1", &path));
        fs::remove_file(wal).unwrap();
        let replaced = directory.join("replaced.sqlite");
        fs::write(&replaced, b"snapshot").unwrap();
        fs::rename(replaced, &path).unwrap();
        assert!(!record.matches(&gate, "ci-2-1", &path));
        gate.phase = "idle".to_owned();
        assert!(!record.matches(&gate, "ci-2-1", &path));
        fs::remove_dir_all(directory).unwrap();
    }
}
