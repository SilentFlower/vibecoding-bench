//! Gemini入口的账号许可、原生帧保真与跨HTTP工具轮归属。
mod keepalive;
mod messages;
use messages::agent_summary_response;
mod receipts;
mod replay;
mod stops;
mod usage;
mod websearch;
mod client_context;
mod continuation;
mod driver;
mod errors_and_disable;
mod execute;
mod planning;
mod tool_matching;

use client_context::*;
use continuation::*;
use driver::*;
use errors_and_disable::*;
use execute::*;
use tool_matching::*;

pub(super) use client_context::{MessagesAuxiliary, MessagesIngress};
pub(super) use driver::tui_history_conflict;
pub(crate) use errors_and_disable::agy_input_rejection;
pub use errors_and_disable::{aggregate, api_key, models, verified_auth_failure};
pub use execute::generate;
pub(super) use execute::generate_messages;
pub(super) use tool_matching::is_gemini_bypass_signature;


use std::borrow::Cow;
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::future::ready;
use std::io::Error as IoError;
use std::mem::replace;
use std::pin::Pin;
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Duration;

use axum::Json;
use axum::body::{Body, Bytes};
use axum::extract::{Path, Request, State};
use axum::http::{HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use chrono::{DateTime, Utc};
use futures_util::{Stream, StreamExt};
use hex::decode_to_slice;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use tokio::sync::{OwnedSemaphorePermit, Semaphore, mpsc, watch};
use tokio::time::{Instant, sleep_until, timeout_at};
use tokio_stream::wrappers::ReceiverStream;
use uuid::Uuid;

use crate::error::AppError;
use crate::handler::router::AppState;
use crate::model::account::{
    Account, AccountPromptPlacement, AccountStatus, AgyClientExtensions, AgyProgressPrompt,
};
use crate::model::api_token::{ApiToken, ApiTokenStatus};
use crate::model::request_diagnostics::{ExecutionLocation, HistoryForkDiagnostic, RequestLogMode};
use crate::service::account::{
    AGY_ELIGIBILITY_ERROR_MESSAGE, AGY_INELIGIBLE_ERROR_MESSAGE, AGY_TOS_DISABLED_ERROR_MESSAGE,
    AccountService, AccountSlotPermit, AgyRefreshReason, AgySelectionRequest, CredentialActivity,
    DEFAULT_REQUEST_SLOT_UNITS,
};
use crate::service::agy_contract::{
    AGY_REQUEST_SECONDS, AGY_REQUEST_VERSION, AgyAccessSnapshot, AgyModelId,
    AgyOperation, AgySession, AgySystemPromptPolicy, AgyToolContinuationMode,
    is_recognized_tui_source,
};
use crate::service::diagnostics::agy::{AgyAttemptTrace, tui_error_code};
use crate::service::diagnostics::{
    self, CURRENT_LOG_MODE, CURRENT_TRACE, RequestTraceGuard, TraceContext,
};
use crate::service::gateway::{AutoModeSafeguardMode, safeguard_fallback};
use crate::service::request_session::RequestSession;
use crate::service::runtime_transport::{
    self, PreparedTransport, absolute_client_path, cwd_from_cwd_tag,
};
use crate::service::system_update::{self, InferenceCutover, UpdateActivity};
use crate::service::tui_tool_history::json_matches;
use crate::service::v3_scheduling::{RequestPhase, SchedulingRequest, SendPermit};
use crate::service::{native_capture, runtime_bridge};
use crate::store::usage_store::UsageStore;
use receipts::{BatchKey, Receipt, ReceiptStore, session_scope};
use replay::{ReplayHandle, ReplayKey, SortedJson, ToolReplay};
use sqlx::AnyPool;
use usage::AgyUsageRecorder;
use websearch::{SearchRequest, SearchTurn};

pub(crate) const BODY_LIMIT: usize = 64 * 1024 * 1024;
const FRAME_LIMIT: usize = 64 * 1024 * 1024;
/// 停放工具轮历史记忆池默认上限（256 MiB），支持通过 `AGY_HISTORY_BUDGET_MIB` 在 16–1024 MiB 范围内覆盖。
const DEFAULT_HISTORY_BUDGET_MIB: usize = 256;
const MIN_HISTORY_BUDGET_MIB: usize = 16;
const MAX_HISTORY_BUDGET_MIB: usize = 1024;
const AGY_TUI_FIRST_OUTPUT_TIMEOUT: Duration = Duration::from_secs(120);
/// 工具结果确认送达后等待首个真实输出（有效正文/思考/`tool_start`）的上限，防止长流预算下静默挂死。
const AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT: Duration = Duration::from_secs(240);
const AGY_TUI_PROGRESS_INTERVAL: Duration = Duration::from_secs(45);
const AGY_TOOL_WAIT_LIMIT: Duration = Duration::from_secs(3600);
const AGY_JOB_CLOSE_LIMIT: Duration = Duration::from_secs(25);
const AGY_IMAGE_MIME_TYPES: [&str; 8] = [
    "image/png",
    "image/jpeg",
    "image/jpg",
    "image/gif",
    "image/webp",
    "image/bmp",
    "image/tiff",
    "image/avif",
];
/// AGY 1.6.1 原生 TUI 附件通道支持的视频 MIME 白名单。
const AGY_VIDEO_MIME_TYPES: [&str; 4] = [
    "video/mp4",
    "video/webm",
    "video/quicktime",
    "video/x-msvideo",
];

/// 随原生工具轮保留的许可，下一HTTP请求共享同一份所有权。
struct Admission {
    _slot: AccountSlotPermit,
    credentials: CredentialActivity,
    _maintenance: UpdateActivity,
}

/// 区分客户端名称和发送器实际执行的目录型号。
#[derive(Clone)]
struct RoutedModel {
    requested: String,
    resolved: String,
}

#[derive(Clone, Copy)]
enum ResponseProtocol {
    Gemini,
    Messages,
}

/// 每个应用独立持有工具归属和已受理的响应。
pub struct GeminiService {
    registry: Mutex<ToolRegistry>,
    replay_budget: Arc<Semaphore>,
    receipt_budget: Arc<Semaphore>,
    history_budget: Arc<Semaphore>,
    recovery_budget: Arc<Semaphore>,
    receipts: ReceiptStore,
    usage_store: Arc<UsageStore>,
}

/// 解析 AGY 历史停放内存预算（字节）；非法值或越界值回退至默认 256 MiB，避免异常配置引发 OOM。
/// @return `history_budget` 信号量初始许可字节数。
fn history_budget_bytes() -> usize {
    parse_history_budget_mib(std::env::var("AGY_HISTORY_BUDGET_MIB").ok().as_deref()) * 1024 * 1024
}

/// 校验并归一化 `AGY_HISTORY_BUDGET_MIB` 数值配置。
/// @param raw 环境变量原始字符串（可选）。
/// @return 合法范围内的 MiB 预算；缺失、无法解析或越界时返回 `DEFAULT_HISTORY_BUDGET_MIB`。
fn parse_history_budget_mib(raw: Option<&str>) -> usize {
    raw.and_then(|value| value.trim().parse::<usize>().ok())
        .filter(|&mib| (MIN_HISTORY_BUDGET_MIB..=MAX_HISTORY_BUDGET_MIB).contains(&mib))
        .unwrap_or(DEFAULT_HISTORY_BUDGET_MIB)
}

impl GeminiService {
    /// 初始化网关负责的工具状态。@param pool 当前数据库连接池。@return 独立服务。
    pub fn new(pool: AnyPool) -> Self {
        let usage_store = Arc::new(UsageStore::new(pool.clone()));
        Self::with_usage_store(pool, usage_store)
    }

    /// 接入网关进程内统一的用量账本。
    /// @param pool 工具回执所用的数据库连接池。
    /// @param usage_store 与 Claude 入口共享的用量存储。
    /// @return 支持工具状态和用量记录的 Gemini 服务。
    pub fn with_usage_store(pool: AnyPool, usage_store: Arc<UsageStore>) -> Self {
        Self {
            registry: Mutex::default(),
            replay_budget: Arc::new(Semaphore::new(FRAME_LIMIT)),
            receipt_budget: Arc::new(Semaphore::new(FRAME_LIMIT)),
            history_budget: Arc::new(Semaphore::new(history_budget_bytes())),
            recovery_budget: Arc::new(Semaphore::new(FRAME_LIMIT)),
            receipts: ReceiptStore(pool),
            usage_store,
        }
    }
}

impl GeminiService {
    fn registry(&self) -> MutexGuard<'_, ToolRegistry> {
        self.registry
            .lock()
            .unwrap_or_else(|error| error.into_inner())
    }

    /// 只读核验本网关进程内存中是否仍活跃持有指定 AGY 回执重放，供绿组防跨网关双发。
    /// @param key 回执 `batch_key`。@return `"active"`、`"closing"` 或 `"absent"`。
    pub fn live_replay_state(&self, key: &str) -> &'static str {
        let now = Instant::now();
        let reg = self.registry();
        let Some(replay) = reg.replays.get(key) else {
            return "absent";
        };
        if !replay.retained(now) {
            return "absent";
        }
        if replay.is_closing(now) {
            "closing"
        } else {
            "active"
        }
    }

    /// 蓝绿切流期间（`draining_gateway_url` 非空）遇到 DB `phase="sending"` 且本地无重放时，
    /// 向排空中蓝组核验该 `batch_key` 归属：蓝组仍活跃时严禁生成新键双发，等待蓝组结算落库。
    /// @param batch_key 当前回执主键。@param deadline 请求单调截止时间。
    /// @return `Ok(true)` 表示蓝组仍在处理且已短等（调用方应重读 DB）；`Ok(false)` 表示无排空对端或蓝组明确无此重放。
    pub(super) async fn wait_draining_gateway_sending(
        &self,
        batch_key: &str,
        deadline: Instant,
    ) -> Result<bool, AppError> {
        let Some(blue_url) = crate::service::slot_lifecycle::draining_gateway_url() else {
            return Ok(false);
        };
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err(AppError::ServiceUnavailable(
                "原控制槽仍在执行该请求，请稍后重试".into(),
            ));
        }
        let encoded_key = percent_encoding::utf8_percent_encode(
            batch_key,
            percent_encoding::NON_ALPHANUMERIC,
        );
        let probe_url = format!(
            "{blue_url}/admin/runtime/system-update/live-replay?key={encoded_key}"
        );
        static PEER_CLIENT: std::sync::LazyLock<reqwest::Client> =
            std::sync::LazyLock::new(|| {
                reqwest::Client::builder()
                    .no_proxy()
                    .connect_timeout(Duration::from_secs(2))
                    .timeout(Duration::from_secs(2))
                    .build()
                    .expect("build peer gateway probe client")
            });
        let mut req = PEER_CLIENT.get(&probe_url);
        if let Ok(token) = std::env::var("V3_INTERNAL_TOKEN")
            && !token.is_empty()
        {
            req = req.header("x-v3-service-token", token);
        }
        let peer_state = match tokio::time::timeout(
            remaining.min(Duration::from_secs(2)),
            req.send(),
        )
        .await
        {
            Ok(Ok(resp)) if resp.status().is_success() => resp
                .json::<Value>()
                .await
                .ok()
                .and_then(|v| v["state"].as_str().map(str::to_owned)),
            _ => None,
        };
        if peer_state.as_deref() == Some("absent") {
            return Ok(false);
        }
        // 蓝组回报 active/closing 或探测瞬时抖动但 draining_gateway_url 仍存在：
        // 严格 fail-closed 等待蓝组落库，绝不派生后继键导致物理双发。
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err(AppError::ServiceUnavailable(
                "原控制槽仍在执行该请求，请稍后重试".into(),
            ));
        }
        tokio::time::sleep(Duration::from_millis(150).min(remaining)).await;
        Ok(true)
    }

    /// 将工具等待期间的独立单轮从主会话解绑。
    /// @param token_id 入口令牌。@param body 转换后的正文。@param protocol 入口协议。
    /// @param session 当前会话。@param auxiliary 已识别的用途。@return 实际调度会话和用途。
    async fn unbind_messages_side_query(
        &self,
        token_id: i64,
        body: &Value,
        protocol: ResponseProtocol,
        session: RequestSession,
        auxiliary: MessagesAuxiliary,
    ) -> (RequestSession, MessagesAuxiliary) {
        if matches!(protocol, ResponseProtocol::Messages)
            && auxiliary == MessagesAuxiliary::None
            && let Some(scope) = session.original().and(session.key())
            && body["contents"]
                .as_array()
                .is_some_and(|items| items.len() == 1)
            && body
                .get("tools")
                .and_then(Value::as_array)
                .is_none_or(Vec::is_empty)
            && !has_tool_result(body)
            && self.has_waiting_tool_turn(token_id, scope).await
        {
            // 侧路可以选择其他空闲账号，原工具轮继续持有自己的归属和回执。
            return (session.without_binding(), MessagesAuxiliary::SideQuery);
        }
        (session, auxiliary)
    }

    fn waiting_tool_turn_matches(
        turn: &ToolTurn,
        token_id: i64,
        scope: &str,
        now: Instant,
    ) -> bool {
        // 用请求的执行键比较。新子代理的派生键不会命中主轮登记的基础键。
        turn.token_id == token_id
            && (turn.session_scope.as_deref() == Some(scope)
                || turn.base_session_scope.as_deref() == Some(scope))
            && !turn.claimed
            && turn.deadline > now
    }

    fn waiting_parked_side_query_matches(
        entry: &ParkedSideQuery,
        token_id: i64,
        scope: &str,
        now: Instant,
    ) -> bool {
        entry.token_id == token_id
            && (entry.session_scope.as_deref() == Some(scope)
                || entry.base_session_scope.as_deref() == Some(scope))
            && !entry.claimed
            && entry.deadline > now
    }

    async fn has_waiting_tool_turn(&self, token_id: i64, scope: &str) -> bool {
        let parked = {
            let now = Instant::now();
            let registry = self.registry();
            let mut parked = Vec::new();
            for (source, turn) in &registry.turns {
                if Self::waiting_tool_turn_matches(turn, token_id, scope, now) {
                    if !turn.physical_closed {
                        return true;
                    }
                    if let Some(batch) = &turn.parked_batch {
                        parked.push((source.clone(), batch.clone()));
                    }
                }
            }
            for (source, entry) in &registry.parked_side_queries {
                if Self::waiting_parked_side_query_matches(entry, token_id, scope, now) {
                    parked.push((source.clone(), entry.parked_batch.clone()));
                }
            }
            parked
        };
        for (source, batch) in parked {
            // 其它网关也能通过持久回执领用停放轮。本机释放锁后读账本，再复核并发认领和到期。
            if self
                .receipts
                .parked_waiting(&batch, &source)
                .await
                .unwrap_or(false)
            {
                let now = Instant::now();
                let registry = self.registry();
                if registry.turns.get(&source).is_some_and(|turn| {
                    Self::waiting_tool_turn_matches(turn, token_id, scope, now)
                        && turn.parked_batch.as_deref() == Some(batch.as_str())
                }) || registry.parked_side_queries.get(&source).is_some_and(|entry| {
                    Self::waiting_parked_side_query_matches(entry, token_id, scope, now)
                        && entry.parked_batch == batch
                }) {
                    return true;
                }
            }
        }
        false
    }

    fn reserve_history(
        &self,
        contents: &Value,
        client_contents: Option<&Value>,
        tool_bytes: usize,
    ) -> Result<OwnedSemaphorePermit, AppError> {
        let mut bytes = tool_bytes;
        for contents in [Some(contents), client_contents].into_iter().flatten() {
            bytes += serde_json::to_vec(contents)
                .map_err(|_| invalid("AGY历史无效"))?
                .len();
        }
        let bytes = u32::try_from(bytes).map_err(|_| AppError::AgyToolReplayUnavailable)?;
        self.history_budget
            .clone()
            .try_acquire_many_owned(bytes)
            .map_err(|_| AppError::ServiceUnavailable("AGY历史续轮记录容量不足".into()))
    }

    fn keep_recovery_history(&self, replay: &ToolReplay, contents: Arc<Value>) {
        // 恢复快照是可选缓存，已经获准的生成和待发布工具轮各有自己的预算。
        if let Ok(encoded) = serde_json::to_vec(contents.as_ref())
            && let Ok(bytes) = u32::try_from(encoded.len())
            && let Ok(permit) = self.recovery_budget.clone().try_acquire_many_owned(bytes)
        {
            replay.keep_runtime_contents(contents, permit);
        }
    }

    /// 清理切换时仍保留在网关的工具归属。私有流的取消信号独立释放发送端作业。
    /// @return 已登记的工具归属在当前进程中释放。
    pub(crate) fn release_tools_for_cutover(&self) {
        let mut registry = self.registry();
        registry.turns.retain(|_, turn| {
            !turn
                .cutover
                .as_ref()
                .is_some_and(InferenceCutover::is_cancelled)
        });
        registry.parked_side_queries.retain(|_, entry| {
            !entry
                .cutover
                .as_ref()
                .is_some_and(InferenceCutover::is_cancelled)
        });
        registry.replays.retain(|_, replay| {
            if replay
                .cutover
                .as_ref()
                .is_some_and(InferenceCutover::is_cancelled)
            {
                replay.expire_frames();
                return replay.attempt().is_some();
            }
            true
        });
    }
}

#[cfg(test)]
mod tests;
