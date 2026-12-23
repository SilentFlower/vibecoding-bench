use std::collections::{HashMap, HashSet, VecDeque};
use std::sync::{Arc, Mutex, MutexGuard, RwLock};
use std::time::Duration;

use chrono::{DateTime, Utc};
use serde::Serialize;
use serde_json::Value;
use tokio::sync::{Mutex as AsyncMutex, Notify, OwnedMutexGuard};
use tokio::time::{Instant, sleep, timeout, timeout_at};
use uuid::Uuid;

use crate::error::AppError;
use crate::model::account::{Account, AgyQuotaGroup, UsageQuotaState};
use crate::model::request_diagnostics::DiagnosticParameters;
use crate::service::account::DEFAULT_REQUEST_SLOT_UNITS;
use crate::service::diagnostics;
use crate::service::request_session::claude_explicit_key;
pub use crate::store::scheduling_store::send_interval_ms;
use crate::store::scheduling_store::{SchedulingStore, SendClaim, SessionBinding};
use crate::store::settings_store::{
    DEFAULT_V3_SCHEDULING_MODE, SettingsStore, V3_SCHEDULING_DEFAULTS,
};

const HISTORY_MS: i64 = 5 * 60 * 1000;
const PER_ACCOUNT_EVENTS: usize = 500;
const GLOBAL_EVENTS: usize = 10000;
const MAX_OBSERVED_ACCOUNTS: usize = 10000;
const MAX_LATENCY_CLASSES: usize = 64;

/// 一次请求冻结的 v3 调度设置，不包含账号或凭据。
#[derive(Clone, Debug, Serialize)]
pub struct SchedulingConfig {
    pub mode: String,
    pub wait_seconds: u64,
    pub weights: [f64; 4],
    pub reset_weight: f64,
    pub queue_weight: f64,
    pub reset_window_weights: [f64; 2],
}

impl SchedulingConfig {
    /// 从完整字符串设置解析一个原子快照。
    /// @param values 已合并本次更新的完整设置。
    /// @return 合法配置；非法值在持久化前拒绝。
    pub fn parse(values: &HashMap<String, String>) -> Result<Self, AppError> {
        let value = |key: &str| {
            values.get(key).map(String::as_str).unwrap_or_else(|| {
                V3_SCHEDULING_DEFAULTS
                    .iter()
                    .find(|(k, _)| *k == key)
                    .map(|(_, v)| *v)
                    .unwrap_or("")
            })
        };
        let wait_seconds = value("v3_admission_wait_seconds")
            .parse::<u64>()
            .ok()
            .filter(|n| (1..=120).contains(n))
            .ok_or_else(|| AppError::BadRequest("v3 准入等待必须为 1–120 秒整数".into()))?;
        let mut parsed_weights = [0.0; 8];
        for (i, key) in [
            "v3_smart_weight_load",
            "v3_smart_weight_quota",
            "v3_smart_weight_health",
            "v3_smart_weight_latency",
            "v3_smart_weight_reset",
            "v3_smart_weight_queue",
            "v3_smart_reset_weight_5h",
            "v3_smart_reset_weight_7d",
        ]
        .iter()
        .enumerate()
        {
            let parsed = value(key).parse::<f64>().ok().filter(|n| {
                n.is_finite()
                    && (0.0..=10.0).contains(n)
                    && (n * 10.0 - (n * 10.0).round()).abs() < 1e-8
            });
            parsed_weights[i] = parsed
                .ok_or_else(|| AppError::BadRequest(format!("{key} 必须为 0–10、最多一位小数")))?;
        }
        let [
            load,
            quota,
            health,
            latency,
            reset_weight,
            queue_weight,
            five_hour,
            weekly,
        ] = parsed_weights;
        let weights = [load, quota, health, latency];
        let effective_reset_weight = if five_hour + weekly > 0.0 {
            reset_weight
        } else {
            0.0
        };
        if weights.iter().sum::<f64>() + effective_reset_weight + queue_weight == 0.0 {
            return Err(AppError::BadRequest("智能调度权重不能全部为零".into()));
        }
        Ok(Self {
            mode: DEFAULT_V3_SCHEDULING_MODE.into(),
            wait_seconds,
            weights,
            reset_weight,
            queue_weight,
            reset_window_weights: [five_hour, weekly],
        })
    }

    fn effective_reset_weight(&self) -> f64 {
        if self.reset_window_weights.iter().sum::<f64>() > 0.0 {
            self.reset_weight
        } else {
            0.0
        }
    }

    fn reset_factor_for_group(
        &self,
        account: &Account,
        group: Option<AgyQuotaGroup>,
        now: i64,
    ) -> f64 {
        if self.effective_reset_weight() == 0.0 {
            return 0.0;
        }
        let resets = if account.is_antigravity() {
            let Some(group) = group else { return 0.0 };
            let windows = account.agy_group_windows(group, now);
            [windows.five_hour, windows.weekly].map(|window| {
                let reading = window?;
                reading.effective_remaining_fraction()?;
                reading.reset_at.map(|reset| reset.timestamp_millis())
            })
        } else {
            ["five_hour", "seven_day"].map(|name| {
                let window = account.usage_data.get(name)?;
                window
                    .get("utilization")
                    .and_then(Value::as_f64)
                    .filter(|value| value.is_finite() && *value >= 0.0)?;
                window
                    .get("resets_at")
                    .and_then(Value::as_str)
                    .and_then(|value| DateTime::parse_from_rfc3339(value).ok())
                    .map(|reset| reset.timestamp_millis())
            })
        };
        let mut score = 0.0;
        for ((reset, period), weight) in resets
            .into_iter()
            .zip([18_000.0, 604_800.0])
            .zip(self.reset_window_weights)
        {
            if let Some(remaining) = reset.map(|at| at.saturating_sub(now)).filter(|ms| *ms > 0) {
                let half = period / 7.0;
                score += weight * half / (half + remaining as f64 / 1000.0);
            }
        }
        score / self.reset_window_weights.iter().sum::<f64>()
    }
}

impl Default for SchedulingConfig {
    /// 从同一默认设置表构造有效配置。
    /// @return 默认配置。
    fn default() -> Self {
        Self::parse(&HashMap::new()).expect("内置 v3 配置必须有效")
    }
}

/// 新会话候选的硬资格和瞬时容量快照。
#[derive(Clone)]
pub struct SchedulingCandidate {
    pub account: Account,
    pub active_units: i64,
    pub max_units: i64,
    pub queued: i64,
    pub queued_units: i64,
    pub next_send_ms: i64,
}

/// 智能选择的归一化因素；高分优先，与旧评分独立。
#[derive(Clone, Debug, Serialize)]
pub struct SmartFactors {
    pub load: f64,
    pub quota: f64,
    pub quota_state: UsageQuotaState,
    pub health: f64,
    pub latency: f64,
    pub score: f64,
    pub reset: f64,
    pub queue: f64,
    pub wait_score: f64,
    pub estimated_wait_ms: Option<u64>,
    pub wait_basis: &'static str,
}

/// 常规请求的容量快照；不代表通过任意 Token／模型的权限判断。
#[derive(Clone, Serialize)]
pub struct CapacityView {
    pub immediate: bool,
    pub can_queue: bool,
    pub reason: String,
    pub earliest_submit_at_ms: i64,
}

/// 反重力模型组的共享额度、调度因素与准入状态。
#[derive(Serialize)]
pub struct SchedulingGroupSummary {
    pub label: &'static str,
    pub factors: SmartFactors,
    pub capacity: CapacityView,
    pub quota_exhausted: bool,
    pub usage_limit_reached: bool,
}

/// 反重力账号的两个独立调度摘要。
#[derive(Serialize)]
pub struct SchedulingGroupSummaries {
    pub gemini: SchedulingGroupSummary,
    pub claude_gpt: SchedulingGroupSummary,
}

/// 单个账号的管理摘要；旧评分字段保持独立。
#[derive(Serialize)]
pub struct SchedulingAccountSummary {
    pub config: SchedulingConfig,
    pub factors: SmartFactors,
    pub capacity: CapacityView,
    pub observed_at_ms: i64,
    pub bound_sessions: i64,
    pub active_sessions: usize,
    pub unbound_requests: usize,
    pub phases: PhaseCounts,
    pub next_send_at_ms: Option<i64>,
    pub submissions_last_60s: u64,
    pub history_available_from_ms: i64,
    pub history_truncated: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub groups: Option<SchedulingGroupSummaries>,
}

/// 请求阶段的独立计数；不能当作会话数或已占槽位数。
#[derive(Default, Clone, Serialize)]
pub struct PhaseCounts {
    pub waiting_concurrency: usize,
    pub preparing: usize,
    pub waiting_send: usize,
    pub running: usize,
    pub backoff: usize,
}

impl PhaseCounts {
    /// 统计一组处于唯一阶段的请求。
    /// @param requests 当前状态快照。
    /// @return 各阶段请求数。
    pub fn of<'a>(requests: impl Iterator<Item = &'a ActiveRequest>) -> Self {
        let mut counts = Self::default();
        for request in requests {
            match request.phase {
                RequestPhase::WaitingConcurrency => counts.waiting_concurrency += 1,
                RequestPhase::Preparing => counts.preparing += 1,
                RequestPhase::WaitingSend => counts.waiting_send += 1,
                RequestPhase::Running => counts.running += 1,
                RequestPhase::Backoff => counts.backoff += 1,
                RequestPhase::Selecting => {}
            }
        }
        counts
    }
}

/// 当前请求所处阶段，一次请求只在一个阶段计数。
#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum RequestPhase {
    Selecting,
    WaitingConcurrency,
    Preparing,
    WaitingSend,
    Running,
    Backoff,
}

/// 无正文、无凭据的当前请求状态。
#[derive(Clone, Serialize)]
pub struct ActiveRequest {
    pub request_id: String,
    pub session_key: Option<String>,
    pub account_id: i64,
    pub bound: bool,
    pub phase: RequestPhase,
    pub started_at_ms: i64,
    pub phase_since_ms: i64,
    #[serde(skip)]
    binding: Option<SessionBinding>,
}

/// 真实 Gateway → sender 提交点；不含未来预订。
#[derive(Clone, Serialize)]
pub struct SubmissionEvent {
    pub request_id: String,
    pub account_id: i64,
    pub submitted_at_ms: i64,
}

/// 只读运行快照；历史不足和丢失显式标记。
#[derive(Serialize)]
pub struct SchedulingSnapshot {
    pub observed_at_ms: i64,
    pub history_available_from_ms: i64,
    pub history_truncated: bool,
    pub dropped_events: u64,
    pub submissions_last_60s: u64,
    pub requests: Vec<ActiveRequest>,
    pub events: Vec<SubmissionEvent>,
}

/// 同模型、思考配置和流式方式才能比较首输出，不保存任意请求内容。
#[derive(Clone, Debug, Default, Hash, PartialEq, Eq)]
struct LatencyClass {
    model: Option<String>,
    thinking_type: Option<String>,
    thinking_budget: Option<u64>,
    effort: Option<String>,
    stream: Option<bool>,
}

impl From<&DiagnosticParameters> for LatencyClass {
    /// 冻结已经过白名单过滤的请求事实，缺失参数不猜默认值。
    /// @param parameters 既有诊断参数摘要。
    /// @return 本请求使用的延迟分组。
    fn from(parameters: &DiagnosticParameters) -> Self {
        Self {
            model: parameters.model.clone(),
            thinking_type: parameters.thinking_type.clone(),
            thinking_budget: parameters.thinking_budget,
            effort: parameters.effort.clone(),
            stream: parameters.stream,
        }
    }
}

/// 一个分组的首输出平滑值和最近成功采样时间。
struct LatencySample {
    ewma_ms: f64,
    service_ms: Option<f64>,
    sampled_at_ms: i64,
}

/// 单个健康维度的指数衰减失败率状态。
#[derive(Clone, Copy, Default)]
struct HealthState {
    failure: f64,
    sampled_at_ms: i64,
    observed: bool,
}

impl HealthState {
    /// 计算按十五分钟半衰期衰减后的当前健康分，无样本时从满分起步。
    /// @param now_ms 当前 UTC 毫秒。
    /// @return 范围 `[0.0, 1.0]` 的健康分。
    fn score(&self, now_ms: i64) -> f64 {
        if self.observed {
            let decay = 0.5_f64.powf((now_ms - self.sampled_at_ms).max(0) as f64 / 900000.0);
            1.0 - self.failure * decay
        } else {
            1.0
        }
    }

    /// 合并一次真实反馈并更新指数滑动失败率。
    /// @param failure 本次是否失败。
    /// @param capacity 是否为上游容量拒绝（使用更高权重 0.4）。
    /// @param now_ms 当前 UTC 毫秒。
    /// @return 无。
    fn record(&mut self, failure: bool, capacity: bool, now_ms: i64) {
        if !self.observed {
            self.sampled_at_ms = now_ms;
        }
        let alpha = if capacity { 0.4 } else { 0.2 };
        let decayed =
            self.failure * 0.5_f64.powf((now_ms - self.sampled_at_ms).max(0) as f64 / 900000.0);
        self.failure = decayed * (1.0 - alpha) + if failure { alpha } else { 0.0 };
        self.sampled_at_ms = now_ms;
        self.observed = true;
    }
}

fn agy_group_index(group: AgyQuotaGroup) -> usize {
    match group {
        AgyQuotaGroup::Gemini => 0,
        AgyQuotaGroup::ClaudeGpt => 1,
    }
}

/// 进程内软反馈；账号级健康按账号共享，反重力容量拒绝按模型组隔离，首输出按请求参数隔离。
#[derive(Default)]
struct Feedback {
    account_health: HealthState,
    /// 反重力双模型组各自的容量拒绝（RESOURCE_EXHAUSTED）健康状态，防止跨组污染。
    group_capacity_health: [HealthState; 2],
    sampled_at_ms: i64,
    latency_ms: Option<f64>,
    service_ms: Option<f64>,
    latencies: HashMap<LatencyClass, LatencySample>,
}

/// 有界观测索引和轮转游标，不承担持久绑定的权威。
#[derive(Default)]
struct RuntimeState {
    active: HashMap<String, ActiveRequest>,
    events: VecDeque<SubmissionEvent>,
    buckets: HashMap<i64, VecDeque<(i64, u64)>>,
    dropped: HashMap<i64, u64>,
    feedback: HashMap<i64, Feedback>,
    rotations: HashMap<(bool, i32), i64>,
}

/// 发送队首独占的单调时钟，释放后继续保留一个最大间隔。
#[derive(Default)]
struct SendClock {
    last_released_at: Option<Instant>,
}

/// 每账号的公平提交队列及配置变更唤醒信号。
#[derive(Default)]
struct SendQueue {
    clock: Arc<AsyncMutex<SendClock>>,
    changed: Notify,
}

/// 已认领的当前发送许可，持有 FIFO 到提交记点；丢弃时保守消耗本次名额。
#[must_use = "发送许可须持有到 submitted，取消时显式 drop 释放"]
pub struct SendPermit {
    request: SchedulingRequest,
    account_id: i64,
    clock: OwnedMutexGuard<SendClock>,
    // 许可在途时保留队列，旁路清理不能创建第二条同账号 FIFO。
    _queue: Arc<SendQueue>,
}

impl SendPermit {
    /// 在 Gateway 发起实际提交时记录事件并释放队首，不等待上游响应。
    /// @return 无；本次提交后的间隔从许可释放时开始。
    pub fn submitted(self) {
        self.request.submitted(self.account_id);
    }
}

impl Drop for SendPermit {
    fn drop(&mut self) {
        // 提交前的事务或准备耗时不能抵扣后一个请求的发送间隔。
        self.clock.last_released_at = Some(Instant::now());
    }
}

/// v3 专用调度器；持久化强约束与进程内软反馈分别管理。
pub struct V3Scheduler {
    pub store: Arc<SchedulingStore>,
    config: RwLock<SchedulingConfig>,
    runtime: Mutex<RuntimeState>,
    send_queues: Mutex<HashMap<i64, Arc<SendQueue>>>,
    started_at_ms: i64,
}

/// 请求级准入期限与状态租约，最后一个持有者释放时收尾。
#[derive(Clone)]
pub struct SchedulingRequest(Arc<RequestLease>);

/// HTTP 请求及响应流共享的租约，Drop 移除活动登记。
struct RequestLease {
    scheduler: Arc<V3Scheduler>,
    id: String,
    key: Option<String>,
    config: SchedulingConfig,
    latency_class: LatencyClass,
    quota_group: Option<AgyQuotaGroup>,
    deadline: Instant,
    binding: Mutex<Option<SessionBinding>>,
    attempt_started: Mutex<Option<Instant>>,
}

impl Drop for RequestLease {
    fn drop(&mut self) {
        self.scheduler.runtime().active.remove(&self.id);
    }
}

impl V3Scheduler {
    /// 观测锁不跨 await；异常展开不能把旁路状态变成新的业务故障。
    /// @return 短期状态锁。
    fn runtime(&self) -> MutexGuard<'_, RuntimeState> {
        self.runtime
            .lock()
            .unwrap_or_else(|error| error.into_inner())
    }

    /// 创建调度器，持久状态复用当前业务数据库。
    /// @param store 调度状态存储。
    /// @return 尚未装配的调度器。
    pub fn new(store: Arc<SchedulingStore>) -> Self {
        Self {
            store,
            config: RwLock::new(SchedulingConfig::default()),
            runtime: Mutex::new(RuntimeState::default()),
            send_queues: Mutex::new(HashMap::new()),
            started_at_ms: now_ms(),
        }
    }

    /// 一次读取并替换完整配置，失败保留旧快照。
    /// @param settings 全局字符串设置存储。
    /// @return 成功或设置错误。
    pub async fn reload(&self, settings: &SettingsStore) -> Result<(), AppError> {
        let values = settings.get_all().await?;
        let parsed = SchedulingConfig::parse(&values)?;
        *self
            .config
            .write()
            .unwrap_or_else(|error| error.into_inner()) = parsed;
        Ok(())
    }

    /// 保存成功后原子替换已校验配置，不再二次读库引入并发旧快照。
    /// @param config 本次在设置锁内解析并成功持久化的配置。
    /// @return 无。
    pub(crate) fn apply_config(&self, config: SchedulingConfig) {
        *self
            .config
            .write()
            .unwrap_or_else(|error| error.into_inner()) = config;
    }

    /// 取得用于管理展示的生效配置。
    /// @return 配置快照。
    pub fn config(&self) -> SchedulingConfig {
        self.config
            .read()
            .unwrap_or_else(|error| error.into_inner())
            .clone()
    }

    /// 为请求创建 Token 隔离标识和唯一准入期限。
    /// @param token_id 现有已鉴权 Token ID，无显式 Token 为零命名空间。
    /// @param session_id 改写前解析的显式会话 ID。
    /// @return 会随流结束释放的租约。
    pub fn begin(self: &Arc<Self>, token_id: i64, session_id: Option<&str>) -> SchedulingRequest {
        self.begin_with_parameters(token_id, session_id, &DiagnosticParameters::default())
    }

    /// 创建请求租约并冻结延迟比较分组，不改变绑定键或准入期限。
    /// @param token_id 已鉴权的 Token 命名空间。
    /// @param session_id 改写前显式会话 ID。
    /// @param parameters 已通过白名单过滤的模型和思考参数。
    /// @return 流结束时释放的请求租约。
    pub fn begin_with_parameters(
        self: &Arc<Self>,
        token_id: i64,
        session_id: Option<&str>,
        parameters: &DiagnosticParameters,
    ) -> SchedulingRequest {
        let key = session_id
            .filter(|sid| !sid.is_empty())
            .map(|sid| claude_explicit_key(token_id, sid));
        self.begin_with_key(key.as_deref(), parameters)
    }

    /// 从入口解析的匿名会话键建立调度租约。
    /// @param key 已按平台和令牌隔离的会话键。@param parameters 延迟比较参数。
    /// @return 与实际请求流同生命周期的租约。
    pub(super) fn begin_with_key(
        self: &Arc<Self>,
        key: Option<&str>,
        parameters: &DiagnosticParameters,
    ) -> SchedulingRequest {
        self.begin_with_quota_group(key, parameters, None)
    }

    /// 为已解析目录模型冻结额度组。
    /// @param key 已隔离的会话键。@param parameters 实际模型参数。@param quota_group 模型组。
    /// @return 本轮使用的请求租约。
    pub(super) fn begin_with_quota_group(
        self: &Arc<Self>,
        key: Option<&str>,
        parameters: &DiagnosticParameters,
        quota_group: Option<AgyQuotaGroup>,
    ) -> SchedulingRequest {
        let config = self.config();
        let key = key.map(str::to_owned);
        let id = diagnostics::current_request_id().unwrap_or_else(|| Uuid::new_v4().to_string());
        let time = now_ms();
        self.runtime().active.insert(
            id.clone(),
            ActiveRequest {
                request_id: id.clone(),
                session_key: key.clone(),
                account_id: 0,
                bound: false,
                phase: RequestPhase::Selecting,
                started_at_ms: time,
                phase_since_ms: time,
                binding: None,
            },
        );
        SchedulingRequest(Arc::new(RequestLease {
            scheduler: self.clone(),
            id,
            key,
            deadline: Instant::now() + Duration::from_secs(config.wait_seconds),
            config,
            latency_class: LatencyClass::from(parameters),
            quota_group,
            binding: Mutex::new(None),
            attempt_started: Mutex::new(None),
        }))
    }

    /// 启动独立于管理读取的活动续租和有界清理。
    /// @return 无；仅持有调度器弱引用。
    pub fn start_cleanup(self: &Arc<Self>) {
        let weak = Arc::downgrade(self);
        tokio::spawn(async move {
            loop {
                sleep(Duration::from_secs(60)).await;
                let Some(scheduler) = weak.upgrade() else {
                    break;
                };
                if crate::service::slot_lifecycle::is_slot_draining() {
                    continue;
                }
                let _ = timeout(Duration::from_secs(2), scheduler.cleanup_expired()).await;
                scheduler.prune(now_ms());
            }
        });
    }

    /// 账号成功删除后回收短期观测，保留原请求资源由各自 Drop 收尾。
    /// @param account_id 已删除的账号。
    /// @return 无。
    pub fn forget_account(&self, account_id: i64) {
        let mut state = self.runtime();
        state.events.retain(|event| event.account_id != account_id);
        state.buckets.remove(&account_id);
        state.dropped.remove(&account_id);
        state.feedback.remove(&account_id);
        self.send_queues
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .remove(&account_id);
    }

    /// 账号配置持久化后唤醒发送队首，重新读取 RPM，不重置原请求期限。
    /// @param account_id 已保存的账号 ID。
    /// @return 无；没有等待者时只保留一次通知。
    pub fn account_updated(&self, account_id: i64) {
        let queues = self
            .send_queues
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        if let Some(queue) = queues.get(&account_id) {
            queue.changed.notify_one();
        }
    }

    /// 返回活动租约携带的版本提示；仍须经数据库 CAS 续租和重读确认。
    /// @param key 匿名会话 key。
    /// @return 不同版本的活动绑定提示。
    pub fn live_bindings(&self, key: &str) -> Vec<SessionBinding> {
        let state = self.runtime();
        let mut seen = HashSet::new();
        state
            .active
            .values()
            .filter_map(|r| r.binding.as_ref())
            .filter(|b| b.session_key == key && seen.insert(b.revision.clone()))
            .cloned()
            .collect()
    }

    /// 读取持久绑定，短暂不可用期间仍持有的版本须先在数据库续租。
    /// @param key 匿名会话键。@return 当前权威绑定或存储错误。
    pub(super) async fn lookup_binding(
        &self,
        key: Option<&str>,
    ) -> Result<Option<SessionBinding>, AppError> {
        let Some(key) = key else {
            return Ok(None);
        };
        let binding = self.store.binding(key, now_ms()).await?;
        if binding.is_some() {
            return Ok(binding);
        }
        for hint in self.live_bindings(key) {
            if self.store.renew(&hint, now_ms(), true).await? {
                break;
            }
        }
        self.store.binding(key, now_ms()).await
    }

    /// 有界清理闲置绑定，保护仍有请求持有的版本。
    /// @return 清理结果。
    pub async fn cleanup_expired(&self) -> Result<(), AppError> {
        let mut seen = HashSet::new();
        let bindings = self
            .runtime()
            .active
            .values()
            .filter(|r| r.bound)
            .filter_map(|r| r.binding.as_ref())
            .filter(|b| seen.insert(b.revision.clone()))
            .cloned()
            .collect::<Vec<_>>();
        let protected = bindings
            .iter()
            .map(|b| b.session_key.clone())
            .collect::<Vec<_>>();
        // 先对当前版本批量续租，避免存储恢复后的活动行挡在过期清理队首。
        self.store.renew_active(&bindings, now_ms()).await?;
        for _ in 0..50 {
            if self.store.cleanup_batch(now_ms(), &protected).await? == 0 {
                break;
            }
            tokio::task::yield_now().await;
        }
        Ok(())
    }

    /// 计算管理汇总智能因素，实际选号复用同一公式并限定请求分组。
    /// @param candidate 已经过硬资格过滤的容量快照。
    /// @param config 本请求冻结的设置。
    /// @param now_ms 当前 UTC 毫秒。
    /// @return 归一化因素与综合分。
    pub fn factors(
        &self,
        candidate: &SchedulingCandidate,
        config: &SchedulingConfig,
        now_ms: i64,
    ) -> SmartFactors {
        self.factors_for_class(candidate, config, now_ms, None)
    }

    /// 计算管理摘要指定模型组的因素，沿用真实选号的额度及重置公式。
    /// @param candidate 账号容量快照。@param config 当前设置。@param now_ms 当前 UTC 毫秒。
    /// @param group 反重力额度组。@return 使用账号级延迟汇总的评分。
    pub fn factors_for_group(
        &self,
        candidate: &SchedulingCandidate,
        config: &SchedulingConfig,
        now_ms: i64,
        group: AgyQuotaGroup,
    ) -> SmartFactors {
        self.factors_for_units(
            candidate,
            config,
            now_ms,
            None,
            DEFAULT_REQUEST_SLOT_UNITS,
            Some(group),
        )
    }

    fn factors_for_class(
        &self,
        candidate: &SchedulingCandidate,
        config: &SchedulingConfig,
        now_ms: i64,
        class: Option<&LatencyClass>,
    ) -> SmartFactors {
        self.factors_for_units(
            candidate,
            config,
            now_ms,
            class,
            DEFAULT_REQUEST_SLOT_UNITS,
            None,
        )
    }

    fn factors_for_units(
        &self,
        candidate: &SchedulingCandidate,
        config: &SchedulingConfig,
        now_ms: i64,
        class: Option<&LatencyClass>,
        slot_units: u32,
        quota_group: Option<AgyQuotaGroup>,
    ) -> SmartFactors {
        let pressure = (candidate.active_units + candidate.queued_units).max(0) as f64
            / candidate.max_units.max(1) as f64;
        let wait = (candidate.next_send_ms - now_ms).max(0) as f64;
        let load = 1.0 / (1.0 + pressure + wait / 1000.0);
        let quota_observation = candidate.account.usage_quota_for_group(quota_group, now_ms);
        let quota = quota_observation.remaining;
        let state = self.runtime();
        let feedback = state.feedback.get(&candidate.account.id);
        let health = feedback
            .map(|f| {
                let base = f.account_health.score(now_ms);
                match quota_group {
                    Some(group) => {
                        base * f.group_capacity_health[agy_group_index(group)].score(now_ms)
                    }
                    None => base,
                }
            })
            .unwrap_or(1.0);
        // 未知健康和延迟从满分起步，让缺少样本的账号获得采集真实反馈的机会。
        // 只有管理页使用账号汇总；实际选号缺少同类样本时沿用满分基线，不能借用其它模型。
        let sample = feedback.and_then(|f| class.and_then(|class| f.latencies.get(class)));
        let latency_ms = if class.is_some() {
            sample.map(|sample| sample.ewma_ms)
        } else {
            feedback.and_then(|f| f.latency_ms)
        };
        let service_ms = if class.is_some() {
            sample.and_then(|sample| sample.service_ms)
        } else {
            feedback.and_then(|f| f.service_ms)
        };
        drop(state);
        let latency = latency_ms
            .map(|ms| 1.0 / (1.0 + ms / 10000.0))
            .unwrap_or(1.0);
        let values = [load, quota, health, latency];
        let reset = config.reset_factor_for_group(&candidate.account, quota_group, now_ms);
        let base_weight = config.weights.iter().sum::<f64>() + config.effective_reset_weight();
        let weighted = values
            .iter()
            .zip(config.weights)
            .map(|(v, w)| v * w)
            .sum::<f64>()
            + reset * config.effective_reset_weight();
        let score = if base_weight > 0.0 {
            weighted / base_weight
        } else {
            0.5
        };
        let capacity = self.capacity(candidate, slot_units, i64::MAX, now_ms);
        let pacing_ms = capacity.earliest_submit_at_ms.saturating_sub(now_ms).max(0) as f64;
        let excess = (candidate.active_units + candidate.queued_units + i64::from(slot_units)
            - candidate.max_units)
            .max(0) as f64;
        let concurrency_wait = excess / candidate.max_units.max(1) as f64;
        let estimated_wait = if concurrency_wait == 0.0 {
            Some(pacing_ms)
        } else {
            service_ms.map(|ms| (concurrency_wait * ms).max(pacing_ms))
        };
        let queue = estimated_wait
            .map(|ms| 1.0 / (1.0 + ms / 10000.0))
            .unwrap_or_else(|| 1.0 / (1.0 + pressure + pacing_ms / 10000.0));
        // 独立排队偏好启用后，队列和发送等待只在等待因素中计一次。
        let running_load =
            1.0 / (1.0 + candidate.active_units.max(0) as f64 / candidate.max_units.max(1) as f64);
        let wait_weight = base_weight + config.queue_weight;
        let wait_score = if config.queue_weight > 0.0 {
            (weighted + (running_load - load) * config.weights[0] + queue * config.queue_weight)
                / wait_weight
        } else {
            score
        };
        SmartFactors {
            load,
            quota,
            quota_state: quota_observation.state,
            health,
            latency,
            score,
            reset,
            queue,
            wait_score,
            estimated_wait_ms: estimated_wait.map(|ms| ms.round().min(u64::MAX as f64) as u64),
            wait_basis: if estimated_wait.is_some() {
                if concurrency_wait == 0.0 {
                    "pacing"
                } else {
                    "sampled"
                }
            } else {
                "pressure"
            },
        }
    }

    /// 共享容量判断，避免管理展示与实际选择使用不同算法。
    /// @param candidate 账号的实时容量。
    /// @param slot_units 当前请求单位。
    /// @param budget_ms 剩余等待预算。
    /// @param now 当前 UTC 毫秒。
    /// @return 即时／有界等待资格及可解释原因。
    pub fn capacity(
        &self,
        candidate: &SchedulingCandidate,
        slot_units: u32,
        budget_ms: i64,
        now: i64,
    ) -> CapacityView {
        let pending = self
            .runtime()
            .active
            .values()
            .filter(|r| {
                r.account_id == candidate.account.id
                    && matches!(r.phase, RequestPhase::Preparing | RequestPhase::WaitingSend)
            })
            .count() as i64;
        let earliest = candidate.next_send_ms.max(now).saturating_add(
            (candidate.queued + pending)
                .saturating_mul(send_interval_ms(candidate.account.rpm_limit)),
        );
        let full = candidate.queued >= i64::from(candidate.account.concurrency.max(1)) * 2;
        let slots = candidate.active_units + i64::from(slot_units) <= candidate.max_units;
        let immediate = !full
            && candidate.queued == 0
            && pending == 0
            && slots
            && candidate.next_send_ms <= now;
        let can_queue = !full && earliest.saturating_sub(now) <= budget_ms;
        let reason = if full {
            "queue_full"
        } else if !can_queue {
            "wait_budget"
        } else if !slots || candidate.queued > 0 {
            "concurrency"
        } else if pending > 0 {
            "pending_submissions"
        } else if candidate.next_send_ms > now {
            "pacing"
        } else {
            "ready"
        };
        CapacityView {
            immediate,
            can_queue,
            reason: reason.into(),
            earliest_submit_at_ms: earliest,
        }
    }

    /// 在容量许可范围内选择新会话；近优候选稳定轮转。
    /// @param candidates 资格合格的账号及实时容量。
    /// @param request 当前请求租约。
    /// @param slot_units 当前请求的加权单位。
    /// @return 选择结果；没有有界容量则返回本地限流。
    pub fn choose(
        &self,
        mut candidates: Vec<SchedulingCandidate>,
        request: &SchedulingRequest,
        slot_units: u32,
    ) -> Result<Account, AppError> {
        request.check_deadline()?;
        if candidates.is_empty() {
            return Err(AppError::ServiceUnavailable("无合格账号".into()));
        }
        let now = now_ms();
        let remaining = request.remaining()?.as_millis() as i64;
        candidates.retain(|c| self.capacity(c, slot_units, remaining, now).can_queue);
        if candidates.is_empty() {
            return Err(limited());
        }
        // 彻底没有等待容量的账号不阻挡低优先组；可接纳时仍遵守人工优先级。
        let priority = candidates.iter().map(|c| c.account.priority).min().unwrap();
        candidates.retain(|c| c.account.priority == priority);
        let rotation = (candidates[0].account.is_antigravity(), priority);
        let immediate = candidates
            .iter()
            .any(|c| self.capacity(c, slot_units, remaining, now).immediate);
        if immediate {
            candidates.retain(|c| self.capacity(c, slot_units, remaining, now).immediate);
        }
        let mut scored: Vec<(Account, f64)> = candidates
            .into_iter()
            .map(|c| {
                let factors = self.factors_for_units(
                    &c,
                    &request.0.config,
                    now,
                    Some(&request.0.latency_class),
                    slot_units,
                    request.0.quota_group,
                );
                let score = if immediate {
                    factors.score
                } else {
                    factors.wait_score
                };
                (c.account, score)
            })
            .collect();
        let best = scored
            .iter()
            .map(|(_, s)| *s)
            .fold(f64::NEG_INFINITY, f64::max);
        scored.retain(|(_, score)| best - score <= 0.05);
        scored.sort_by_key(|(a, _)| a.id);
        let mut state = self.runtime();
        let previous = state.rotations.get(&rotation).copied().unwrap_or(0);
        let index = scored
            .iter()
            .position(|(a, _)| a.id > previous)
            .unwrap_or(0);
        let account = scored.swap_remove(index).0;
        if state.rotations.len() >= MAX_OBSERVED_ACCOUNTS
            && !state.rotations.contains_key(&rotation)
        {
            if let Some(oldest) = state.rotations.keys().next().copied() {
                state.rotations.remove(&oldest);
            }
        }
        state.rotations.insert(rotation, account.id);
        Ok(account)
    }

    /// 只读取得当前账号的阶段与真实提交历史。
    /// @param account_id 目标账号。
    /// @return 有采集完整性信息的快照。
    pub fn snapshot(&self, account_id: i64) -> SchedulingSnapshot {
        let now = now_ms();
        let state = self.runtime();
        SchedulingSnapshot {
            observed_at_ms: now,
            history_available_from_ms: self.started_at_ms.max(now - HISTORY_MS),
            history_truncated: state.dropped.get(&account_id).copied().unwrap_or(0) > 0,
            dropped_events: state.dropped.get(&account_id).copied().unwrap_or(0),
            submissions_last_60s: state
                .buckets
                .get(&account_id)
                .map(|b| {
                    b.iter()
                        .filter(|(s, _)| *s * 1000 > now - 60000)
                        .map(|(_, n)| *n)
                        .sum()
                })
                .unwrap_or(0),
            requests: state
                .active
                .values()
                .filter(|r| r.account_id == account_id)
                .cloned()
                .collect(),
            events: state
                .events
                .iter()
                .filter(|e| e.account_id == account_id && e.submitted_at_ms >= now - HISTORY_MS)
                .cloned()
                .collect(),
        }
    }

    /// 从真实提交计点构成旧管理接口的自然分钟计数。
    /// @param account_id 目标账号。@param minute UTC 时间戳整除 60。
    /// @return 本分钟提交数，仅用于展示。
    pub(super) fn submissions_in_minute(&self, account_id: i64, minute: i64) -> i64 {
        let state = self.runtime();
        state
            .buckets
            .get(&account_id)
            .into_iter()
            .flatten()
            .filter(|(second, _)| *second / 60 == minute)
            .map(|(_, count)| *count as i64)
            .sum()
    }

    /// 返回当前账号中有活动请求的已绑定会话 key。
    /// @param account_id 目标账号。
    /// @return 去重后的匿名 key。
    pub fn active_keys(&self, account_id: i64) -> Vec<String> {
        self.snapshot(account_id)
            .requests
            .into_iter()
            .filter(|r| r.bound)
            .filter_map(|r| r.session_key)
            .collect::<HashSet<_>>()
            .into_iter()
            .collect()
    }

    fn prune(&self, now: i64) {
        let mut state = self.runtime();
        while state
            .events
            .front()
            .is_some_and(|e| e.submitted_at_ms < now - HISTORY_MS)
        {
            state.events.pop_front();
        }
        state.buckets.retain(|_, b| {
            while b.front().is_some_and(|(s, _)| *s * 1000 < now - HISTORY_MS) {
                b.pop_front();
            }
            !b.is_empty()
        });
        let live_accounts = state
            .buckets
            .keys()
            .copied()
            .chain(state.active.values().map(|r| r.account_id))
            .collect::<HashSet<_>>();
        state.dropped.retain(|id, _| live_accounts.contains(id));
        state.feedback.retain(|id, feedback| {
            live_accounts.contains(id) || feedback.sampled_at_ms > now - 24 * 60 * 60 * 1000
        });
        self.send_queues
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .retain(|_, queue| {
                Arc::strong_count(queue) > 1
                    || queue
                        .clock
                        .try_lock()
                        .map(|clock| {
                            clock
                                .last_released_at
                                .is_some_and(|at| at.elapsed() < Duration::from_secs(60))
                        })
                        .unwrap_or(true)
            });
    }

    fn feedback(
        &self,
        account_id: i64,
        failure: bool,
        capacity: bool,
        latency_ms: Option<f64>,
        service_ms: Option<f64>,
        class: &LatencyClass,
        quota_group: Option<AgyQuotaGroup>,
    ) {
        let now = now_ms();
        let mut state = self.runtime();
        let f = state.feedback.entry(account_id).or_default();
        match (capacity, quota_group) {
            (true, Some(group)) => {
                // 反重力上游 429 RESOURCE_EXHAUSTED 属于单模型组配额受限，仅惩罚当前组避免跨组污染。
                f.group_capacity_health[agy_group_index(group)].record(failure, true, now);
            }
            _ => {
                f.account_health.record(failure, capacity, now);
                if !failure
                    && let Some(group) = quota_group
                {
                    let group_health = &mut f.group_capacity_health[agy_group_index(group)];
                    if group_health.observed {
                        // 仅同模型组的真实成功逐步恢复该组容量拒绝惩罚，另一组成功不冲淡本组惩罚。
                        group_health.record(false, false, now);
                    }
                }
            }
        }
        f.sampled_at_ms = now;
        if let Some(ms) = latency_ms.filter(|ms| ms.is_finite() && *ms >= 0.0) {
            f.latency_ms = Some(f.latency_ms.map(|old| old * 0.8 + ms * 0.2).unwrap_or(ms));
            // 参数组合可能持续增长；淘汰最旧统计只使该组恢复未知基线，不限制业务准入。
            if !f.latencies.contains_key(class) && f.latencies.len() >= MAX_LATENCY_CLASSES {
                if let Some(oldest) = f
                    .latencies
                    .iter()
                    .min_by_key(|(_, sample)| sample.sampled_at_ms)
                    .map(|(key, _)| key.clone())
                {
                    f.latencies.remove(&oldest);
                }
            }
            let sample = f.latencies.entry(class.clone()).or_insert(LatencySample {
                ewma_ms: ms,
                service_ms: None,
                sampled_at_ms: now,
            });
            sample.ewma_ms = sample.ewma_ms * 0.8 + ms * 0.2;
            sample.sampled_at_ms = now;
            if let Some(duration) =
                service_ms.filter(|duration| duration.is_finite() && *duration >= ms)
            {
                sample.service_ms = Some(
                    sample
                        .service_ms
                        .map_or(duration, |old| old * 0.8 + duration * 0.2),
                );
                f.service_ms = Some(
                    f.service_ms
                        .map_or(duration, |old| old * 0.8 + duration * 0.2),
                );
            }
        }
        if state.feedback.len() > MAX_OBSERVED_ACCOUNTS {
            if let Some(oldest) = state
                .feedback
                .iter()
                .min_by_key(|(_, f)| f.sampled_at_ms)
                .map(|(id, _)| *id)
            {
                state.feedback.remove(&oldest);
            }
        }
    }
}

impl SchedulingRequest {
    /// 获取与现有上游 session 改写分离的匿名绑定 key。
    /// @return Token 隔离的可选 key。
    pub fn key(&self) -> Option<&str> {
        self.0.key.as_deref()
    }

    /// 获取本请求的唯一准入截止时刻。
    /// @return 单调时钟截止时刻。
    pub fn deadline(&self) -> Instant {
        self.0.deadline
    }

    /// 返回尚可使用的等待预算。
    /// @return 剩余预算或本地 429。
    pub fn remaining(&self) -> Result<Duration, AppError> {
        self.0
            .deadline
            .checked_duration_since(Instant::now())
            .filter(|d| !d.is_zero())
            .ok_or_else(limited)
    }

    /// 检查准入期限，不中断已经提交的响应流。
    /// @return 期限内成功，否则本地 429。
    pub fn check_deadline(&self) -> Result<(), AppError> {
        self.remaining().map(|_| ())
    }

    /// 设置本轮候选及所读绑定，供发送前 CAS 使用。
    /// @param account 通过硬门禁的账号。
    /// @param binding 当前权威绑定；迁移时仍保留旧版本。
    /// @return 无。
    pub fn selected(&self, account: &Account, binding: Option<SessionBinding>) {
        let bound = binding.as_ref().is_some_and(|b| b.account_id == account.id);
        *self
            .0
            .binding
            .lock()
            .unwrap_or_else(|error| error.into_inner()) = binding.clone();
        if let Some(state) = self.0.scheduler.runtime().active.get_mut(&self.0.id) {
            state.account_id = account.id;
            state.bound = bound;
            state.binding = binding;
        }
        self.phase(RequestPhase::WaitingConcurrency);
    }

    /// 更新当前唯一阶段；不修改持久绑定。
    /// @param phase 当前阶段。
    /// @return 无。
    pub fn phase(&self, phase: RequestPhase) {
        if let Some(state) = self.0.scheduler.runtime().active.get_mut(&self.0.id) {
            state.phase = phase;
            state.phase_since_ms = now_ms();
        }
    }

    fn expected_binding(&self) -> Option<SessionBinding> {
        self.0
            .binding
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .clone()
    }

    fn record_binding(&self, account_id: i64, binding: Option<SessionBinding>) {
        *self
            .0
            .binding
            .lock()
            .unwrap_or_else(|error| error.into_inner()) = binding.clone();
        let Some(key) = self.key() else {
            return;
        };
        let mut runtime = self.0.scheduler.runtime();
        for state in runtime
            .active
            .values_mut()
            .filter(|state| state.session_key.as_deref() == Some(key))
        {
            state.bound = state.account_id == account_id;
            if state.bound {
                state.binding = binding.clone();
            }
        }
    }

    /// 环境就绪后以 FIFO 获取当前一个发送许可。
    /// @param account 已验证身份的账号快照。
    /// @return 必须持有到真实提交记点的许可，或期限、存储、绑定竞争错误。
    pub async fn admit(&self, account: &Account) -> Result<SendPermit, AppError> {
        self.admit_inner(account, self.deadline(), true).await
    }

    /// 在同一账号的执行期重试路径上以 FIFO 重新获取发送许可，使用本次重试截止时间且不重新竞争会话绑定。
    /// @param account 已完成首轮准入的原账号快照。
    /// @param deadline 本次重试允许等待的截止时刻。
    /// @return 必须持有到真实提交记点的许可，或期限、存储错误。
    pub async fn admit_retry(
        &self,
        account: &Account,
        deadline: Instant,
    ) -> Result<SendPermit, AppError> {
        // 执行期重试沿用同一账号的 FIFO 节拍，不再受首轮选号固化的 v3_admission_wait_seconds 约束；
        // 同时跳过会话绑定 CAS，避免并发请求已迁移会话时误报 SchedulingConflict 或覆盖新绑定。
        self.admit_inner(account, deadline, false).await
    }

    async fn admit_inner(
        &self,
        account: &Account,
        deadline: Instant,
        claim_binding: bool,
    ) -> Result<SendPermit, AppError> {
        if Instant::now() >= deadline {
            return Err(limited());
        }
        self.phase(RequestPhase::WaitingSend);
        let queue = {
            let mut queues = self
                .0
                .scheduler
                .send_queues
                .lock()
                .unwrap_or_else(|error| error.into_inner());
            queues.entry(account.id).or_default().clone()
        };
        let clock = timeout_at(deadline, queue.clock.clone().lock_owned())
            .await
            .map_err(|_| limited())?;
        loop {
            if Instant::now() >= deadline {
                return Err(limited());
            }
            let (key, expected) = if claim_binding {
                (self.key(), self.expected_binding())
            } else {
                (None, None)
            };
            let claim = timeout_at(
                deadline,
                self.0.scheduler.store.claim_current(
                    account.id,
                    key,
                    expected.as_ref(),
                    clock.last_released_at,
                ),
            )
            .await
            .map_err(|_| limited())??;
            match claim {
                SendClaim::Acquired(binding) => {
                    if claim_binding {
                        self.record_binding(account.id, binding);
                    }
                    return Ok(SendPermit {
                        request: self.clone(),
                        account_id: account.id,
                        clock,
                        _queue: queue,
                    });
                }
                SendClaim::BindingConflict => return Err(AppError::SchedulingConflict),
                SendClaim::WaitUntil(at) => {
                    let wait = Duration::from_millis((at - now_ms()).max(1) as u64);
                    timeout_at(deadline, async {
                        tokio::select! {
                            _ = sleep(wait) => {},
                            _ = queue.changed.notified() => {},
                        }
                    })
                    .await
                    .map_err(|_| limited())?;
                }
            }
        }
    }

    /// 在实际内部 POST 被发起时记点，不把许可时间伪造为发送。
    /// @param account_id 当前账号。
    /// @return 无。
    pub fn submitted(&self, account_id: i64) {
        let now = now_ms();
        self.phase(RequestPhase::Running);
        *self
            .0
            .attempt_started
            .lock()
            .unwrap_or_else(|error| error.into_inner()) = Some(Instant::now());
        self.0.scheduler.prune(now);
        let mut state = self.0.scheduler.runtime();
        let buckets = state.buckets.entry(account_id).or_default();
        let second = now / 1000;
        if let Some((last, count)) = buckets.back_mut().filter(|(s, _)| *s == second) {
            *last = second;
            *count += 1;
        } else {
            buckets.push_back((second, 1));
        }
        if state
            .events
            .iter()
            .filter(|e| e.account_id == account_id)
            .count()
            >= PER_ACCOUNT_EVENTS
        {
            if let Some(index) = state.events.iter().position(|e| e.account_id == account_id) {
                state.events.remove(index);
                *state.dropped.entry(account_id).or_default() += 1;
            }
        }
        if state.events.len() >= GLOBAL_EVENTS {
            if let Some(event) = state.events.pop_front() {
                *state.dropped.entry(event.account_id).or_default() += 1;
            }
        }
        state.events.push_back(SubmissionEvent {
            request_id: self.0.id.clone(),
            account_id,
            submitted_at_ms: now,
        });
    }

    /// 无诊断观察器时仅按响应头分类健康，不能把头部耗时当作有效输出。
    /// @param account_id 当前账号。
    /// @param status 实际上游 HTTP 状态。
    /// @return 无。
    pub fn response_headers(&self, account_id: i64, status: u16) {
        let started = self
            .0
            .attempt_started
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .take();
        if started.is_some() {
            if (200..300).contains(&status) || status >= 500 {
                self.0.scheduler.feedback(
                    account_id,
                    status >= 500,
                    false,
                    None,
                    None,
                    &self.0.latency_class,
                    self.0.quota_group,
                );
            }
        }
    }

    /// 复用已有观察器的终态，HTTP 200 错误事件不能被当作成功。
    /// @param account_id 实际账号。
    /// @param status 实际上游状态，未知不造状态码。
    /// @param outcome 已有观察器判定的终态。
    /// @param error_type 白名单错误类型。
    /// @param latency_ms 已观察到的首个有效输出耗时；未采到时为空。
    /// @param duration_ms 完整尝试的总耗时，用于估算并发等待。
    /// @return 无；本地取消、采样失败和用户输入错误不惩罚账号。
    pub(crate) fn finish_observed_attempt(
        &self,
        account_id: i64,
        status: Option<u16>,
        outcome: &str,
        error_type: Option<&str>,
        latency_ms: Option<u64>,
        duration_ms: Option<u64>,
    ) {
        if outcome == "success" {
            self.0.scheduler.feedback(
                account_id,
                false,
                false,
                latency_ms.map(|ms| ms as f64),
                duration_ms.map(|ms| ms as f64),
                &self.0.latency_class,
                self.0.quota_group,
            );
        } else if error_type != Some("session_policy_refusal")
            && !matches!(outcome, "cancelled" | "transport_error")
            && (status.is_some_and(|s| s >= 500)
                || (matches!(outcome, "upstream_error" | "body_error")
                    && !error_type.is_some_and(|kind| {
                        matches!(
                            kind,
                            "invalid_request_error"
                                | "authentication_error"
                                | "permission_error"
                                | "not_found_error"
                        )
                    })))
        {
            self.0.scheduler.feedback(
                account_id,
                true,
                false,
                None,
                None,
                &self.0.latency_class,
                self.0.quota_group,
            );
        }
    }

    /// 已发起提交但传输结果未知时记录失败；确定的发送前拒绝不调用。
    /// @param account_id 当前账号。
    /// @return 无。
    pub fn submission_failed(&self, account_id: i64) {
        if self
            .0
            .attempt_started
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .take()
            .is_some()
        {
            self.0.scheduler.feedback(
                account_id,
                true,
                false,
                None,
                None,
                &self.0.latency_class,
                self.0.quota_group,
            );
        }
    }

    /// 仅在已经确认上游容量拒绝后反馈，不用于本地 429。
    /// @param account_id 当前账号。
    /// @return 无。
    pub fn capacity_rejected(&self, account_id: i64) {
        self.0.scheduler.feedback(
            account_id,
            true,
            true,
            None,
            None,
            &self.0.latency_class,
            self.0.quota_group,
        );
    }
}

/// 当前绝对时间，仅用于持久化和展示；等待使用单调时钟。
/// @return UTC 毫秒。
pub fn now_ms() -> i64 {
    Utc::now().timestamp_millis()
}

fn limited() -> AppError {
    AppError::AdmissionLimited { retry_after: 1 }
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::Duration as ChronoDuration;
    use serde_json::json;
    use sqlx::any::AnyPoolOptions;
    use std::hint::black_box;

    fn scheduler() -> Arc<V3Scheduler> {
        sqlx::any::install_default_drivers();
        let pool = AnyPoolOptions::new()
            .connect_lazy("sqlite::memory:")
            .unwrap();
        let scheduler = Arc::new(V3Scheduler::new(Arc::new(SchedulingStore::new(pool))));
        scheduler.apply_config(SchedulingConfig {
            weights: [0.0, 0.0, 0.0, 1.0],
            ..Default::default()
        });
        scheduler
    }

    fn candidate(id: i64) -> SchedulingCandidate {
        let account = serde_json::from_value(json!({
            "id":id,"name":"合成延迟样本","email":format!("latency-{id}@example.invalid"),"status":"active",
            "device_id":"synthetic-device","canonical_env":{},"canonical_prompt_env":{},"canonical_process":{},
            "billing_mode":"strip","concurrency":4,"priority":50,"created_at":Utc::now(),"updated_at":Utc::now()
        })).unwrap();
        SchedulingCandidate {
            account,
            active_units: 0,
            max_units: 8,
            queued: 0,
            queued_units: 0,

            next_send_ms: 0,
        }
    }

    /// 反重力保留人工优先级，聚合评分忽略 CC 顶层窗口。@return 无。
    #[tokio::test]
    async fn antigravity_priority_and_neutral_summary_ignore_cc_windows() {
        let scheduler = scheduler();
        let config = SchedulingConfig {
            weights: [1.0, 100.0, 1.0, 1.0],
            reset_weight: 100.0,
            ..Default::default()
        };
        scheduler.apply_config(config.clone());
        let mut first = candidate(1);
        let mut second = candidate(2);
        first.account.platform = "antigravity".into();
        second.account.platform = "antigravity".into();
        first.account.usage_data = json!({"five_hour":{"utilization":99,"resets_at":Utc::now()+ChronoDuration::minutes(1)}});
        second.account.usage_data =
            json!({"five_hour":{"utilization":1,"resets_at":Utc::now()+ChronoDuration::hours(4)}});
        let now = now_ms();
        let first_score = scheduler.factors(&first, &config, now).score;
        let second_score = scheduler.factors(&second, &config, now).score;
        assert!((first_score - second_score).abs() < f64::EPSILON);
        let request = scheduler.begin(4, None);
        request.finish_observed_attempt(
            first.account.id,
            Some(200),
            "success",
            None,
            Some(10_000),
            Some(11_000),
        );
        request.finish_observed_attempt(
            second.account.id,
            Some(200),
            "success",
            None,
            Some(200),
            Some(300),
        );
        assert!(
            scheduler.factors(&first, &config, now).score
                < scheduler.factors(&second, &config, now).score
        );
        first.account.priority = 20;
        assert_eq!(
            scheduler
                .choose(vec![second, first], &request, DEFAULT_REQUEST_SLOT_UNITS)
                .unwrap()
                .id,
            1
        );
    }

    /// 同组评分与实际选号共用额度和重置权重，两个模型组可以选中不同账号。
    #[tokio::test]
    async fn antigravity_group_quota_and_reset_change_selection_independently() {
        let scheduler = scheduler();
        let now = Utc::now();
        let mut first = candidate(21);
        let mut second = candidate(22);
        for (candidate, gemini, third_party, gemini_reset, third_party_reset) in [
            (&mut first, 0.80, 0.20, 14_400, 300),
            (&mut second, 0.20, 0.80, 300, 14_400),
        ] {
            candidate.account.platform = "antigravity".into();
            candidate.account.usage_data = json!({"platform_quota":{"groups":{
                "observed_at_ms": now.timestamp_millis(),
                "items": [{"windows":[
                    {"id":"gemini-5h","period":"5h","remaining_fraction":gemini,
                     "reset_at":now + ChronoDuration::seconds(gemini_reset)},
                    {"id":"3p-5h","period":"5h","remaining_fraction":third_party,
                     "reset_at":now + ChronoDuration::seconds(third_party_reset)}
                ]}]
            }}});
        }
        let mut config = SchedulingConfig {
            weights: [0.0, 1.0, 0.0, 0.0],
            reset_window_weights: [1.0, 0.0],
            ..Default::default()
        };
        for (reset_weight, gemini_id, claude_id) in [(0.0, 21, 22), (5.0, 22, 21)] {
            config.reset_weight = reset_weight;
            scheduler.apply_config(config.clone());
            for (group, model, expected) in [
                (AgyQuotaGroup::Gemini, "gemini-synthetic", gemini_id),
                (AgyQuotaGroup::ClaudeGpt, "gpt-synthetic", claude_id),
            ] {
                let parameters = DiagnosticParameters::from_request(&json!({"model":model}));
                let request = scheduler.begin_with_quota_group(None, &parameters, Some(group));
                assert_eq!(
                    scheduler
                        .choose(vec![first.clone(), second.clone()], &request, 2)
                        .unwrap()
                        .id,
                    expected,
                );
                let a = scheduler.factors_for_group(&first, &config, now.timestamp_millis(), group);
                let b =
                    scheduler.factors_for_group(&second, &config, now.timestamp_millis(), group);
                assert_eq!(a.quota_state, UsageQuotaState::Observed);
                assert_eq!(if a.score > b.score { 21 } else { 22 }, expected);
                if reset_weight > 0.0 {
                    let shorter = if a.reset > b.reset { a.reset } else { b.reset };
                    let half = 18_000.0 / 7.0;
                    assert!((shorter - half / (half + 300.0)).abs() < 1e-9);
                }
            }
        }
    }

    /// 新权重兼容历史配置，非法值拒绝；仅排队权重也形成有效策略。
    #[test]
    fn scheduling_preferences_validate_and_ignore_retired_mode() {
        let defaults = SchedulingConfig::default();
        assert_eq!(defaults.reset_weight, 0.0);
        assert_eq!(defaults.queue_weight, 0.0);
        assert_eq!(defaults.reset_window_weights, [1.0, 1.0]);
        for key in [
            "v3_smart_weight_reset",
            "v3_smart_weight_queue",
            "v3_smart_reset_weight_5h",
            "v3_smart_reset_weight_7d",
        ] {
            for value in ["", "NaN", "-1", "11", "0.01"] {
                assert!(
                    SchedulingConfig::parse(&HashMap::from([(key.into(), value.into())])).is_err()
                );
            }
        }
        let mut values = HashMap::from([
            ("v3_smart_weight_load".into(), "0".into()),
            ("v3_smart_weight_quota".into(), "0".into()),
            ("v3_smart_weight_health".into(), "0".into()),
            ("v3_smart_weight_latency".into(), "0".into()),
        ]);
        assert!(SchedulingConfig::parse(&values).is_err());
        values.insert("v3_smart_weight_queue".into(), "0.5".into());
        values.insert("v3_scheduling_mode".into(), "legacy_score".into());
        assert_eq!(SchedulingConfig::parse(&values).unwrap().mode, "smart");
    }

    /// 重置奖励仅使用未来真实窗口，实际选择服从更近的重置时间。
    #[tokio::test]
    async fn scheduling_preferences_reset_changes_selection_and_excludes_expired_windows() {
        let scheduler = scheduler();
        let config = SchedulingConfig {
            weights: [0.0; 4],
            reset_weight: 1.0,
            reset_window_weights: [1.0, 0.0],
            ..Default::default()
        };
        scheduler.apply_config(config.clone());
        let mut near = candidate(10);
        near.account.usage_data =
            json!({"five_hour":{"utilization":40,"resets_at":Utc::now()+ChronoDuration::hours(1)}});
        let mut far = candidate(12);
        far.account.usage_data =
            json!({"five_hour":{"utilization":40,"resets_at":Utc::now()+ChronoDuration::hours(3)}});
        let request = scheduler.begin(0, None);
        assert_eq!(
            scheduler.choose(vec![near, far], &request, 2).unwrap().id,
            10
        );
        let mut expired = candidate(10);
        for window in [
            json!({"utilization":40,"resets_at":Utc::now()-ChronoDuration::seconds(1)}),
            json!({"utilization":40,"resets_at":null}),
            json!({"utilization":-1,"resets_at":Utc::now()+ChronoDuration::hours(1)}),
        ] {
            expired.account.usage_data = json!({"five_hour":window});
            assert_eq!(scheduler.factors(&expired, &config, now_ms()).reset, 0.0);
        }
        expired.account.usage_data =
            json!({"five_hour":{"utilization":0,"resets_at":Utc::now()+ChronoDuration::hours(1)}});
        let mut disabled = config.clone();
        disabled.reset_window_weights = [0.0; 2];
        assert_eq!(scheduler.factors(&expired, &disabled, now_ms()).reset, 0.0);
        let mut mixed = config.clone();
        mixed.reset_window_weights = [1.0; 2];
        assert!(
            (scheduler.factors(&expired, &mixed, now_ms()).reset * 2.0
                - scheduler.factors(&expired, &config, now_ms()).reset)
                .abs()
                < 1e-6
        );
    }

    /// 排队采用完整请求耗时；即时容量优先，缺少同组样本时明确回退。
    #[tokio::test]
    async fn scheduling_preferences_queue_uses_service_duration_and_preserves_immediate_selection()
    {
        let scheduler = scheduler();
        scheduler.apply_config(SchedulingConfig {
            weights: [0.0; 4],
            queue_weight: 1.0,
            ..Default::default()
        });
        let parameters =
            DiagnosticParameters::from_request(&json!({"model":"claude-sonnet-5","stream":true}));
        let request = scheduler.begin_with_parameters(0, None, &parameters);
        request.finish_observed_attempt(10, Some(200), "success", None, Some(100), Some(120000));
        request.finish_observed_attempt(12, Some(200), "success", None, Some(200), Some(2000));
        let mut slow = candidate(10);
        slow.active_units = 8;
        let mut fast = candidate(12);
        fast.active_units = 8;
        fast.queued = 2;
        fast.queued_units = 4;
        let factors = scheduler.factors_for_units(
            &slow,
            &scheduler.config(),
            now_ms(),
            Some(&request.0.latency_class),
            2,
            None,
        );
        assert_eq!(factors.estimated_wait_ms, Some(30000));
        assert_eq!(factors.wait_basis, "sampled");
        assert_eq!(
            scheduler.choose(vec![slow, fast], &request, 2).unwrap().id,
            12
        );
        assert_eq!(
            scheduler
                .choose(vec![candidate(10), candidate(12)], &request, 2)
                .unwrap()
                .id,
            10
        );
        let other = scheduler.begin_with_parameters(
            0,
            None,
            &DiagnosticParameters::from_request(&json!({"model":"claude-opus-5"})),
        );
        let mut busy = candidate(10);
        busy.active_units = 8;
        let unknown = scheduler.factors_for_units(
            &busy,
            &scheduler.config(),
            now_ms(),
            Some(&other.0.latency_class),
            2,
            None,
        );
        assert_eq!(unknown.estimated_wait_ms, None);
        assert_eq!(unknown.wait_basis, "pressure");
        request.finish_observed_attempt(10, Some(500), "upstream_error", None, Some(1), Some(1));
        assert_eq!(
            scheduler
                .factors_for_units(
                    &busy,
                    &scheduler.config(),
                    now_ms(),
                    Some(&request.0.latency_class),
                    2,
                    None,
                )
                .estimated_wait_ms,
            Some(30000)
        );
        let mut ordinary = SchedulingConfig::default();
        ordinary.queue_weight = 0.0;
        ordinary.reset_weight = 0.0;
        let original = scheduler.factors(&busy, &ordinary, now_ms());
        let expected = (original.load * ordinary.weights[0]
            + original.quota * ordinary.weights[1]
            + original.health * ordinary.weights[2]
            + original.latency * ordinary.weights[3])
            / ordinary.weights.iter().sum::<f64>();
        assert!((original.score - expected).abs() < 1e-9);
        assert_eq!(original.wait_score, original.score);
    }

    /// 离线测量分组数量与候选数量的评分开销，计时结果仅作本机观测。
    #[tokio::test]
    #[ignore = "本地分组性能观测，按需显式执行"]
    async fn scheduling_group_lookup_benchmark() {
        for groups in [1, 8, 32, 64] {
            for count in [1, 10, 100] {
                let scheduler = scheduler();
                let config = SchedulingConfig {
                    reset_weight: 0.5,
                    queue_weight: 0.5,
                    ..Default::default()
                };
                let class = LatencyClass::from(&DiagnosticParameters::from_request(
                    &json!({"model":"benchmark-0"}),
                ));
                let candidates = (1..=count).map(candidate).collect::<Vec<_>>();
                for candidate in &candidates {
                    for group in 0..groups {
                        let sample = LatencyClass::from(&DiagnosticParameters::from_request(
                            &json!({"model":format!("benchmark-{group}")}),
                        ));
                        scheduler.feedback(
                            candidate.account.id,
                            false,
                            false,
                            Some(2000.0),
                            Some(3000.0),
                            &sample,
                            None,
                        );
                    }
                }
                let started = Instant::now();
                for _ in 0..1000 {
                    for candidate in &candidates {
                        black_box(scheduler.factors_for_class(
                            candidate,
                            &config,
                            now_ms(),
                            Some(&class),
                        ));
                    }
                }
                println!(
                    "分组性能 groups={groups} candidates={count} 每轮微秒={:.3}",
                    started.elapsed().as_secs_f64() * 1000.0
                );
            }
        }
    }

    /// 到期窗口、缺失观察和真实零占用保持不同状态，评分继续使用有效窗口。
    #[tokio::test]
    async fn quota_observation_distinguishes_reset_unknown_and_zero_usage() {
        let scheduler = scheduler();
        let now = now_ms();
        let past = Utc::now() - ChronoDuration::seconds(1);
        let future = Utc::now() + ChronoDuration::hours(1);
        let mut candidate = candidate(10);
        let config = SchedulingConfig {
            weights: [0.0, 1.0, 0.0, 0.0],
            ..Default::default()
        };
        for (usage, state, remaining) in [
            (json!({}), UsageQuotaState::Unknown, 0.5),
            (
                json!({"five_hour":{"utilization":99,"resets_at":past}}),
                UsageQuotaState::ResetPending,
                0.5,
            ),
            (
                json!({"five_hour":{"utilization":0,"resets_at":null}}),
                UsageQuotaState::Observed,
                1.0,
            ),
            (
                json!({"five_hour":{"utilization":0}}),
                UsageQuotaState::Observed,
                1.0,
            ),
            (
                json!({"five_hour":{"utilization":20,"resets_at":null}}),
                UsageQuotaState::Unknown,
                0.5,
            ),
            (
                json!({"five_hour":{"utilization":0,"resets_at":"invalid"}}),
                UsageQuotaState::Unknown,
                0.5,
            ),
            (
                json!({"five_hour":{"utilization":-1,"resets_at":future}}),
                UsageQuotaState::Unknown,
                0.5,
            ),
            (
                json!({"five_hour":{"utilization":80,"resets_at":past},"seven_day":{"utilization":4,"resets_at":future}}),
                UsageQuotaState::ResetPending,
                0.96,
            ),
            (
                json!({"five_hour":{"utilization":0,"resets_at":null},"seven_day":{"utilization":4,"resets_at":future}}),
                UsageQuotaState::Observed,
                0.96,
            ),
        ] {
            candidate.account.usage_data = usage;
            let factors = scheduler.factors(&candidate, &config, now);
            assert_eq!(factors.quota_state, state);
            assert!((factors.quota - remaining).abs() < 1e-9);
            assert!((factors.score - remaining).abs() < 1e-9);
        }
    }

    /// 刷新后的真实零用量进入实际选号，避免无重置时间时继续停留在中性分。
    #[tokio::test]
    async fn refreshed_quota_changes_actual_selection() {
        let scheduler = scheduler();
        scheduler.apply_config(SchedulingConfig {
            weights: [0.0, 1.0, 0.0, 0.0],
            ..Default::default()
        });
        let mut reset = candidate(10);
        reset.account.usage_data = json!({"five_hour":{"utilization":99,"resets_at":Utc::now()-ChronoDuration::seconds(1)}});
        let mut current = candidate(12);
        current.account.usage_data =
            json!({"seven_day":{"utilization":35,"resets_at":Utc::now()+ChronoDuration::hours(1)}});
        let request = scheduler.begin(0, None);
        assert_eq!(
            scheduler
                .choose(vec![reset, current], &request, 2)
                .unwrap()
                .id,
            12
        );
        let mut refreshed = candidate(10);
        refreshed.account.usage_data = json!({"five_hour":{"utilization":0,"resets_at":null}});
        let mut current = candidate(12);
        current.account.usage_data =
            json!({"seven_day":{"utilization":35,"resets_at":Utc::now()+ChronoDuration::hours(1)}});
        assert_eq!(
            scheduler
                .choose(vec![refreshed, current], &request, 2)
                .unwrap()
                .id,
            10
        );
    }

    /// 未知反馈从满分起步，冷启动账号参与近优轮换以获得真实样本。
    #[tokio::test]
    async fn unknown_feedback_baseline_allows_near_best_rotation() {
        let scheduler = scheduler();
        scheduler.apply_config(SchedulingConfig::default());
        let request = scheduler.begin(0, None);
        let fresh = scheduler.factors(&candidate(8), &scheduler.config(), now_ms());
        assert_eq!(fresh.health, 1.0);
        assert_eq!(fresh.latency, 1.0);
        assert_eq!(fresh.quota, 0.5);
        request.finish_observed_attempt(7, Some(200), "success", None, Some(1000), None);
        assert_eq!(
            scheduler
                .factors(&candidate(7), &scheduler.config(), now_ms())
                .health,
            1.0
        );
        for expected in [7, 8] {
            assert_eq!(
                scheduler
                    .choose(vec![candidate(7), candidate(8)], &request, 2)
                    .unwrap()
                    .id,
                expected
            );
        }
    }

    /// 首次真实反馈从零失败率平滑更新，失败影响按十五分钟半衰期恢复。
    #[tokio::test]
    async fn health_feedback_starts_from_healthy_baseline_and_decays() {
        let scheduler = scheduler();
        let request = scheduler.begin(0, None);
        for (id, expected) in [(7, 1.0), (8, 0.8), (9, 0.6)] {
            match id {
                7 => request.finish_observed_attempt(id, Some(200), "success", None, None, None),
                8 => request.finish_observed_attempt(
                    id,
                    Some(500),
                    "upstream_rejected",
                    None,
                    None,
                    None,
                ),
                _ => request.capacity_rejected(id),
            }
            let sampled_at = scheduler.runtime().feedback.get(&id).unwrap().sampled_at_ms;
            let factors = scheduler.factors(&candidate(id), &scheduler.config(), sampled_at);
            assert!((factors.health - expected).abs() < 1e-9);
            assert_eq!(factors.latency, 1.0);
            let recovered =
                scheduler.factors(&candidate(id), &scheduler.config(), sampled_at + 900000);
            assert!((recovered.health - (1.0 - (1.0 - expected) / 2.0)).abs() < 1e-9);
        }
        request.finish_observed_attempt(8, Some(200), "success", None, None, None);
        let recovered = scheduler.factors(&candidate(8), &scheduler.config(), now_ms());
        assert!((recovered.health - 0.84).abs() < 0.001);
    }

    /// 同类成功样本更新 EWMA，其他模型、思考与流式分组保持未知，健康仍按账号共享。
    #[tokio::test]
    async fn first_output_latency_is_scoped_and_only_successful_output_updates_ewma() {
        let scheduler = scheduler();
        let params = json!({"model":"claude-sonnet-5","thinking":{"type":"enabled","budget_tokens":1024},"output_config":{"effort":"high"},"stream":true});
        let request =
            scheduler.begin_with_parameters(0, None, &DiagnosticParameters::from_request(&params));
        let candidate = candidate(7);
        request.finish_observed_attempt(7, Some(200), "success", None, Some(2000), None);
        let factors = || {
            scheduler.factors_for_class(
                &candidate,
                &scheduler.config(),
                now_ms(),
                Some(&request.0.latency_class),
            )
        };
        assert!((factors().latency - 1.0 / 1.2).abs() < 1e-9);
        for (outcome, status, error) in [
            ("cancelled", Some(200), None),
            ("incomplete", Some(200), Some("sampling_limit")),
            ("body_error", Some(200), Some("decode_error")),
            ("upstream_error", Some(200), Some("overloaded_error")),
            ("upstream_rejected", Some(500), None),
        ] {
            request.finish_observed_attempt(7, status, outcome, error, Some(1), None);
            assert!((factors().latency - 1.0 / 1.2).abs() < 1e-9);
        }
        request.finish_observed_attempt(7, Some(200), "success", None, None, None);
        request.submitted(7);
        request.response_headers(7, 200);
        assert!((factors().latency - 1.0 / 1.2).abs() < 1e-9);
        for (pointer, value) in [
            ("/model", json!("claude-opus-5")),
            ("/thinking/type", json!("adaptive")),
            ("/thinking/budget_tokens", json!(2048)),
            ("/output_config/effort", json!("low")),
            ("/stream", json!(false)),
        ] {
            let mut different = params.clone();
            *different.pointer_mut(pointer).unwrap() = value;
            let class = LatencyClass::from(&DiagnosticParameters::from_request(&different));
            let other = scheduler.factors_for_class(
                &candidate,
                &scheduler.config(),
                now_ms(),
                Some(&class),
            );
            assert_eq!(other.latency, 1.0);
            assert!(other.health > 0.0);
        }
        request.finish_observed_attempt(7, Some(200), "success", None, Some(4000), None);
        assert!((factors().latency - 1.0 / 1.24).abs() < 1e-9);
        assert!(
            (scheduler
                .factors(&candidate, &scheduler.config(), now_ms())
                .latency
                - factors().latency)
                .abs()
                < 1e-9
        );
    }

    /// 不同模型的快慢顺序相反时，实际选号必须跟随该请求的分组。
    #[tokio::test]
    async fn first_output_scoped_latency_changes_actual_selection_without_header_fallback() {
        let scheduler = scheduler();
        let fast_sonnet = scheduler.begin_with_parameters(
            0,
            None,
            &DiagnosticParameters::from_request(&json!({"model":"claude-sonnet-5"})),
        );
        let fast_opus = scheduler.begin_with_parameters(
            0,
            None,
            &DiagnosticParameters::from_request(&json!({"model":"claude-opus-5"})),
        );
        fast_sonnet.finish_observed_attempt(7, Some(200), "success", None, Some(100), None);
        fast_sonnet.finish_observed_attempt(8, Some(200), "success", None, Some(30000), None);
        fast_opus.finish_observed_attempt(7, Some(200), "success", None, Some(30000), None);
        fast_opus.finish_observed_attempt(8, Some(200), "success", None, Some(100), None);
        assert_eq!(
            scheduler
                .choose(vec![candidate(7), candidate(8)], &fast_sonnet, 2)
                .unwrap()
                .id,
            7
        );
        assert_eq!(
            scheduler
                .choose(vec![candidate(7), candidate(8)], &fast_opus, 2)
                .unwrap()
                .id,
            8
        );
        let unknown = scheduler.begin(0, None);
        unknown.submitted(9);
        unknown.response_headers(9, 200);
        assert_eq!(
            scheduler
                .factors(&candidate(9), &scheduler.config(), now_ms())
                .latency,
            1.0
        );
    }

    /// 分组数量有界，淘汰只恢复未知，不改变业务可用性。
    #[tokio::test]
    async fn first_output_latency_classes_are_bounded() {
        let scheduler = scheduler();
        for budget in 1..=65 {
            let request = scheduler.begin_with_parameters(
                0,
                None,
                &DiagnosticParameters::from_request(&json!({
                    "model":"claude-sonnet-5","thinking":{"type":"enabled","budget_tokens":budget}
                })),
            );
            request.finish_observed_attempt(7, Some(200), "success", None, Some(20000), None);
        }
        let state = scheduler.runtime();
        let feedback = state.feedback.get(&7).unwrap();
        assert_eq!(feedback.latencies.len(), MAX_LATENCY_CLASSES);
        assert!(feedback.latencies.contains_key(&LatencyClass::from(
            &DiagnosticParameters::from_request(&json!({
                "model":"claude-sonnet-5","thinking":{"type":"enabled","budget_tokens":65}
            }))
        )));
    }

    /// 反重力模型组容量拒绝只惩罚当前模型组健康分，不污染另一模型组，且仅同组成功或半衰期恢复。@return 无。
    #[tokio::test]
    async fn antigravity_capacity_rejection_isolates_model_group_health() {
        let scheduler = scheduler();
        let config = SchedulingConfig {
            weights: [0.0, 0.0, 1.0, 0.0],
            ..Default::default()
        };
        scheduler.apply_config(config.clone());
        let mut first = candidate(21);
        let mut second = candidate(22);
        first.account.platform = "antigravity".into();
        second.account.platform = "antigravity".into();
        let gemini_req = scheduler.begin_with_quota_group(
            None,
            &DiagnosticParameters::from_request(&json!({"model":"gemini-synthetic"})),
            Some(AgyQuotaGroup::Gemini),
        );
        let claude_req = scheduler.begin_with_quota_group(
            None,
            &DiagnosticParameters::from_request(&json!({"model":"claude-synthetic"})),
            Some(AgyQuotaGroup::ClaudeGpt),
        );

        gemini_req.capacity_rejected(first.account.id);
        let sampled_at = scheduler
            .runtime()
            .feedback
            .get(&first.account.id)
            .unwrap()
            .sampled_at_ms;
        let gemini_factors =
            scheduler.factors_for_group(&first, &config, sampled_at, AgyQuotaGroup::Gemini);
        let claude_factors =
            scheduler.factors_for_group(&first, &config, sampled_at, AgyQuotaGroup::ClaudeGpt);
        assert!((gemini_factors.health - 0.6).abs() < 1e-9);
        assert!((claude_factors.health - 1.0).abs() < 1e-9);
        assert_eq!(
            scheduler
                .choose(vec![first.clone(), second.clone()], &gemini_req, 2)
                .unwrap()
                .id,
            second.account.id
        );
        // 另一模型组健康分不受污染，仍保持最高分可正常轮转选中账号 21。
        assert_eq!(
            scheduler
                .choose(vec![first.clone(), second.clone()], &claude_req, 2)
                .unwrap()
                .id,
            first.account.id
        );

        // Claude/GPT 成功不能冲淡 Gemini 的容量拒绝惩罚。
        claude_req.finish_observed_attempt(first.account.id, Some(200), "success", None, None, None);
        let after_other_success = scheduler.factors_for_group(
            &first,
            &config,
            sampled_at,
            AgyQuotaGroup::Gemini,
        );
        assert!((after_other_success.health - 0.6).abs() < 1e-9);

        // 十五分钟半衰期后 Gemini 容量拒绝恢复一半；同组真实成功进一步恢复。
        let decayed = scheduler.factors_for_group(
            &first,
            &config,
            sampled_at + 900_000,
            AgyQuotaGroup::Gemini,
        );
        assert!((decayed.health - 0.8).abs() < 1e-9);

        gemini_req.finish_observed_attempt(first.account.id, Some(200), "success", None, None, None);
        let recovered =
            scheduler.factors_for_group(&first, &config, now_ms(), AgyQuotaGroup::Gemini);
        assert!((recovered.health - 0.68).abs() < 0.01);

        // 非容量 500 错误按账号级健康生效，两组同时受影响；叠加 Gemini 容量拒绝时各自保持准确乘积。
        claude_req.finish_observed_attempt(
            second.account.id,
            Some(500),
            "upstream_error",
            None,
            None,
            None,
        );
        gemini_req.capacity_rejected(second.account.id);
        let second_sampled = scheduler
            .runtime()
            .feedback
            .get(&second.account.id)
            .unwrap()
            .sampled_at_ms;
        let second_claude = scheduler.factors_for_group(
            &second,
            &config,
            second_sampled,
            AgyQuotaGroup::ClaudeGpt,
        );
        let second_gemini = scheduler.factors_for_group(
            &second,
            &config,
            second_sampled,
            AgyQuotaGroup::Gemini,
        );
        assert!((second_claude.health - 0.8).abs() < 0.001);
        assert!((second_gemini.health - 0.48).abs() < 0.001);
    }

    /// 执行期重试准入在首轮准入窗口过期后及并发迁移会话绑定后仍可沿 FIFO 节拍放行，并保留迁移后的绑定。@return 无。
    #[tokio::test]
    async fn admit_retry_honors_retry_deadline_pacing_and_preserves_migrated_binding() {
        sqlx::any::install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        crate::store::db::migrate(&pool, "sqlite").await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,name,email,platform,token,device_id,rpm_limit) VALUES \
             (31,'retry-a','retry-a@example.invalid','antigravity','','',600),\
             (32,'retry-b','retry-b@example.invalid','antigravity','','',600)",
        )
        .execute(&pool)
        .await
        .unwrap();
        let store = Arc::new(SchedulingStore::new(pool));
        let scheduler = Arc::new(V3Scheduler::new(store.clone()));
        scheduler.apply_config(SchedulingConfig {
            wait_seconds: 1,
            ..Default::default()
        });
        let mut account_a = candidate(31).account;
        account_a.platform = "antigravity".into();
        account_a.rpm_limit = 600;
        let mut account_b = candidate(32).account;
        account_b.platform = "antigravity".into();
        account_b.rpm_limit = 600;
        let session_key = "retry-migrated-session";

        let request = scheduler.begin_with_quota_group(
            Some(session_key),
            &DiagnosticParameters::from_request(&json!({"model":"gemini-synthetic"})),
            Some(AgyQuotaGroup::Gemini),
        );
        request.selected(&account_a, None);
        let initial = request.admit(&account_a).await.unwrap();
        initial.submitted();

        // 并发请求将同一会话绑定迁移到账号 32，同时首轮准入截止时间已过期。
        let existing = store.binding(session_key, now_ms()).await.unwrap();
        let migrated = store
            .claim_binding(account_b.id, session_key, existing.as_ref())
            .await
            .unwrap()
            .expect("会话绑定已迁移至账号 32");
        assert_eq!(migrated.account_id, account_b.id);
        sleep(Duration::from_millis(1050)).await;
        assert!(matches!(
            request.admit(&account_a).await,
            Err(AppError::AdmissionLimited { .. })
        ));

        // 执行期重试沿用重试截止时间成功放行，不触发 SchedulingConflict 也不覆写迁移后的绑定。
        let retry_deadline = Instant::now() + Duration::from_secs(2);
        let retry_permit = request.admit_retry(&account_a, retry_deadline).await.unwrap();
        retry_permit.submitted();
        let current_binding = store
            .binding(session_key, now_ms())
            .await
            .unwrap()
            .expect("绑定应保留");
        assert_eq!(current_binding.account_id, account_b.id);
        assert_eq!(current_binding.revision, migrated.revision);

        // 若重试自身截止时间不足以等过 RPM 间隔（600 RPM = 100ms），仍严格按 FIFO 节拍限流。
        let tight = Instant::now() + Duration::from_millis(20);
        assert!(matches!(
            request.admit_retry(&account_a, tight).await,
            Err(AppError::AdmissionLimited { .. })
        ));
    }
}
