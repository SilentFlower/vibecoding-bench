//! 在既有账号服务中按平台适配原生凭据，CC 调用保持原路径。
use std::collections::{BTreeSet, HashMap, hash_map::Entry};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use chrono::{DateTime, Utc};
use futures_util::{StreamExt, stream};
use serde::Serialize;
use serde_json::{Value, json};
use uuid::Uuid;

use super::{
    AccountService, CredentialActivity, DEFAULT_REQUEST_SLOT_UNITS, OAUTH_LOCK_TTL,
    OAUTH_WAIT_ATTEMPTS, OAUTH_WAIT_RETRY, build_oauth_credential_snapshot,
    validate_account_usage_limits,
};
use crate::error::AppError;
use crate::model::account::{
    AGY_AUTO_COMPACT_INVALID, Account, AccountAuthType, AccountStatus, AgyQuotaGroup,
    normalize_agy_auto_compact,
};
use crate::model::api_token::ApiToken;
use crate::model::proxy::ProxyConnection;
use crate::model::request_diagnostics::DiagnosticParameters;
use crate::service::agy_contract::{AGY_ACCESS_VALIDITY_SECONDS, AgyAccessSnapshot, AgyModelId};
use crate::service::runtime_bridge::{AGY_MANAGEMENT_TIMEOUT, agy_capacity, agy_request};
use crate::service::v3_scheduling::{SchedulingCandidate, SchedulingRequest, send_interval_ms};
use crate::service::{diagnostics, system_update};
use crate::store::account_store::AgyCredentialState;
use crate::store::cache::CacheStore;
use tokio::sync::{OwnedSemaphorePermit, Semaphore};
use tokio::time::{Instant as TokioInstant, sleep, timeout_at};

/// 活跃消费期间 AGY 共享额度的最短后台刷新冷却（60 分钟）。
pub(crate) const AGY_ACTIVE_REFRESH_COOLDOWN_SECS: u64 = 60 * 60;

/// 限制临时原生探测容器的后台触发来源。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum AgyRefreshReason {
    ResetExpired,
    ResourceExhausted,
    ActiveUsageStale,
}

impl AgyRefreshReason {
    fn cooldown(self) -> Duration {
        match self {
            Self::ResetExpired => Duration::from_secs(300),
            Self::ResourceExhausted => Duration::from_secs(180),
            Self::ActiveUsageStale => Duration::from_secs(AGY_ACTIVE_REFRESH_COOLDOWN_SECS),
        }
    }
}

/// 账号最近一次后台刷新，以及刷新任务是否仍在运行。
struct AgyRefreshTrack {
    in_flight: bool,
    last_started_at: Instant,
}

/// 避免到期扫描和请求错误同时启动同一账号的后台刷新。
pub(super) struct AgyQuotaRefreshCoordinator {
    slots: Arc<Semaphore>,
    tracks: Mutex<HashMap<i64, AgyRefreshTrack>>,
}

impl Default for AgyQuotaRefreshCoordinator {
    fn default() -> Self {
        Self {
            slots: Arc::new(Semaphore::new(2)),
            tracks: Mutex::default(),
        }
    }
}

/// 任务取消、返回或异常退出时归还账号和全局刷新名额。
struct AgyQuotaRefreshLease {
    coordinator: Arc<AgyQuotaRefreshCoordinator>,
    account_id: i64,
    _slot: OwnedSemaphorePermit,
}

#[cfg(test)]
mod quota_refresh_tests {
    use super::{AgyQuotaRefreshCoordinator, AgyRefreshReason};
    use std::sync::Arc;
    use std::time::{Duration, Instant};

    /// 同账号不能重入，满载不留下冷却，两个触发来源分别遵循自己的最短间隔。
    #[test]
    fn refresh_deduplicates_and_limits_concurrency_and_retries() {
        let coordinator = Arc::new(AgyQuotaRefreshCoordinator::default());
        let start = Instant::now();
        let reset = AgyRefreshReason::ResetExpired;
        let exhausted = AgyRefreshReason::ResourceExhausted;
        let first = coordinator.try_start(1, reset, start).unwrap();
        let second = coordinator.try_start(2, exhausted, start).unwrap();
        assert!(
            coordinator
                .try_start(1, exhausted, start + Duration::from_secs(400))
                .is_none()
        );
        assert!(coordinator.try_start(3, exhausted, start).is_none());
        drop(second);
        drop(coordinator.try_start(3, exhausted, start).unwrap());
        drop(first);
        assert!(
            coordinator
                .try_start(1, reset, start + Duration::from_secs(299))
                .is_none()
        );
        assert!(
            coordinator
                .try_start(1, reset, start + Duration::from_secs(300))
                .is_some()
        );
        assert!(
            coordinator
                .try_start(2, exhausted, start + Duration::from_secs(179))
                .is_none()
        );
        assert!(
            coordinator
                .try_start(2, exhausted, start + Duration::from_secs(180))
                .is_some()
        );
        let periodic = AgyRefreshReason::ActiveUsageStale;
        assert!(
            coordinator
                .try_start(2, periodic, start + Duration::from_secs(180 + 3599))
                .is_none()
        );
        drop(
            coordinator
                .try_start(2, periodic, start + Duration::from_secs(180 + 3600))
                .unwrap(),
        );
        assert!(
            coordinator
                .try_start(2, periodic, start + Duration::from_secs(180 + 3600 + 300))
                .is_none()
        );
        // 活跃低频刷新冷却中仍不阻塞较短冷却的耗尽或重置触发。
        assert!(
            coordinator
                .try_start(2, exhausted, start + Duration::from_secs(180 + 3600 + 180))
                .is_some()
        );

        let _busy = coordinator.tracks.lock().unwrap();
        assert!(coordinator.try_start(4, reset, start).is_none());
    }
}

impl AgyQuotaRefreshCoordinator {
    fn try_start(
        self: &Arc<Self>,
        account_id: i64,
        reason: AgyRefreshReason,
        now: Instant,
    ) -> Option<AgyQuotaRefreshLease> {
        let mut tracks = self.tracks.try_lock().ok()?;
        if tracks.get(&account_id).is_some_and(|track| {
            track.in_flight || now.duration_since(track.last_started_at) < reason.cooldown()
        }) {
            return None;
        }
        // 取得全局名额后才更新时间，满载的账号可在下次触发时立即参加。
        let slot = self.slots.clone().try_acquire_owned().ok()?;
        tracks.insert(
            account_id,
            AgyRefreshTrack {
                in_flight: true,
                last_started_at: now,
            },
        );
        Some(AgyQuotaRefreshLease {
            coordinator: self.clone(),
            account_id,
            _slot: slot,
        })
    }

    /// 移除已删除账号的刷新轨迹。@param id 原账号。@return 无。
    pub(super) fn forget(&self, id: i64) {
        self.tracks
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .remove(&id);
    }
}

impl Drop for AgyQuotaRefreshLease {
    fn drop(&mut self) {
        let mut tracks = self
            .coordinator
            .tracks
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        if let Some(track) = tracks.get_mut(&self.account_id) {
            track.in_flight = false;
        }
    }
}

/// 重授权等待被取消时也归还本次缓存租约。
struct AgyReauthLease {
    cache: Arc<dyn CacheStore>,
    identity: Option<(String, String)>,
}

impl AgyReauthLease {
    async fn release(mut self) {
        if let Some((key, owner)) = &self.identity {
            self.cache.release_lock(key, owner).await;
        }
        self.identity = None;
    }
}

impl Drop for AgyReauthLease {
    fn drop(&mut self) {
        if let Some((key, owner)) = self.identity.take() {
            let cache = Arc::clone(&self.cache);
            tokio::spawn(async move { cache.release_lock(&key, &owner).await });
        }
    }
}

enum AgyRecoveryAttempt {
    InFlight,
    Observed(Option<i64>),
}

/// 同一模型请求的选号条件和剩余时间。
#[derive(Clone, Copy)]
pub(crate) struct AgySelectionRequest<'a> {
    pub token: &'a ApiToken,
    pub models: &'a [String],
    pub media: &'a BTreeSet<&'a str>,
    pub session_key: Option<&'a str>,
    pub receipt_account: Option<i64>,
    pub streaming: bool,
    pub deadline: TokioInstant,
}

struct AgyCandidate {
    model_index: usize,
    account: Account,
    refresh: Option<AgyCredentialState>,
}

/// 供应商共享额度已耗尽的模型组及其生效截止。
#[derive(Serialize)]
pub(crate) struct AgyQuotaExhaustion {
    #[serde(skip_serializing_if = "Option::is_none")]
    gemini_until: Option<DateTime<Utc>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    claude_gpt_until: Option<DateTime<Utc>>,
}

enum AgySelection {
    Ready(usize, Account, SchedulingRequest),
    Refreshing(i64, AgyCredentialState),
}

/// 在网关提交期间持有本账号操作，丢失调用方或进程重启后可按已保存值收口。
struct AgyCapacityEdit<'a> {
    edits: &'a Mutex<HashMap<i64, String>>,
    account_id: i64,
    operation_id: String,
}

impl Drop for AgyCapacityEdit<'_> {
    fn drop(&mut self) {
        let mut edits = self.edits.lock().unwrap_or_else(|error| error.into_inner());
        edits.remove(&self.account_id);
    }
}

/// 将权威账号转换为原生私有输入。@param account 原账号。@return 严格原生凭据对象。
pub(super) fn native_document(account: &Account) -> Result<Value, AppError> {
    if !account.is_antigravity()
        || account.auth_type != AccountAuthType::Oauth
        || account.access_token.is_empty()
        || account.refresh_token.is_empty()
    {
        return Err(AppError::BadRequest("AGY 账号需要完整 OAuth 凭据".into()));
    }
    let expiry = account
        .expires_at
        .ok_or_else(|| AppError::BadRequest("AGY 凭据缺少有效期".into()))?;
    Ok(
        json!({"auth_method":"consumer","id_token_email":account.email,"token":{
        "access_token":account.access_token,"refresh_token":account.refresh_token,"token_type":"Bearer",
        "expiry":expiry.to_rfc3339(),"expires_in":(expiry-Utc::now()).num_seconds().max(0)}}),
    )
}

fn apply_document(account: &mut Account, value: &Value) -> Result<(), AppError> {
    let token = &value["token"];
    let access = token["access_token"]
        .as_str()
        .filter(|value| !value.is_empty() && value.len() <= 16384)
        .ok_or_else(|| AppError::ServiceUnavailable("AGY 原生访问凭据无效".into()))?;
    let refresh = token["refresh_token"]
        .as_str()
        .filter(|value| !value.is_empty() && value.len() <= 16384)
        .unwrap_or(&account.refresh_token);
    let expiry = token["expiry"]
        .as_str()
        .and_then(|value| DateTime::parse_from_rfc3339(value).ok())
        .map(|value| value.with_timezone(&Utc))
        .filter(|value| *value > Utc::now())
        .ok_or_else(|| AppError::ServiceUnavailable("AGY 原生有效期无效".into()))?;
    account.access_token = access.to_owned();
    account.refresh_token = refresh.to_owned();
    account.expires_at = Some(expiry);
    Ok(())
}

fn verify_identity(account: &Account, result: &Value) -> Result<(), AppError> {
    let email = result["email_address"]
        .as_str()
        .filter(|value| !value.trim().is_empty())
        .ok_or_else(|| AppError::ServiceUnavailable("AGY 原生身份缺失".into()))?;
    if !email.trim().eq_ignore_ascii_case(account.email.trim()) {
        return Err(AppError::BadRequest("AGY 已认证账号与目标账号不符".into()));
    }
    Ok(())
}

fn apply_capabilities(account: &mut Account, capabilities: &Value) {
    // 同一已核验身份的目录探测暂时失败时，继续使用最后一次可用映射。
    if capabilities["model_mapping_status"].as_str() == Some("unavailable")
        && account.usage_data["capabilities"]["model_mappings"]
            .as_object()
            .is_some_and(|mapped| !mapped.is_empty())
    {
        return;
    }
    // 原生凭据续期不查询平台额度，保留最近一次管理侧读数。
    let mut usage = json!({"platform":"antigravity","capabilities":capabilities});
    if let Some(quota) = account.usage_data.get("platform_quota") {
        usage["platform_quota"] = quota.clone();
    }
    account.usage_data = usage;
}

/// 采用同一次原生观测的身份、凭据、线路及能力。
fn apply_observation(account: &mut Account, result: &Value) -> Result<(), AppError> {
    verify_identity(account, result)?;
    apply_document(account, &result["document"])?;
    if let Some(proxy) = result.get("proxy_url").and_then(Value::as_str) {
        account.proxy_url = if proxy.is_empty() {
            String::new()
        } else {
            ProxyConnection::parse(proxy)?.private_url
        };
    }
    if let Some(capabilities) = result.get("capabilities").filter(|value| !value.is_null()) {
        apply_capabilities(account, capabilities);
    }
    Ok(())
}

fn verify_retirement(
    id: i64,
    operation: &str,
    generation: i64,
    result: &Value,
) -> Result<(), AppError> {
    if result["retired"] != true
        || result["account_id"].as_i64() != Some(id)
        || result["generation"].as_i64() != Some(generation)
        || result["operation_id"].as_str() != Some(operation)
        || !matches!(result["phase"].as_str(), Some("not_started" | "retired"))
    {
        return Err(AppError::ServiceUnavailable(
            "AGY 原操作终止证明无效".into(),
        ));
    }
    Ok(())
}

fn agy_failure_stage(result: &Value) -> &str {
    match result["first_failure"].as_str() {
        Some(
            stage @ ("start_refresh" | "refresh" | "stop_refresh" | "credential_file"
            | "credential_expiry" | "identity_check" | "receipt"),
        ) => stage,
        _ => "",
    }
}

fn verify_recovery_scope(
    id: i64,
    operation: &str,
    generation: i64,
    result: &Value,
) -> Result<(), AppError> {
    if result["account_id"].as_i64() != Some(id)
        || result["generation"].as_i64() != Some(generation)
        || result["operation_id"].as_str() != Some(operation)
    {
        return Err(AppError::ServiceUnavailable("AGY 对账回执归属不符".into()));
    }
    Ok(())
}

impl AccountService {
    /// 在原刷新锁内读取同代 AT 与代次。@param id 原账号。@param force 是否请求一次认证恢复。@return AT 快照。
    pub async fn resolve_agy_access(
        &self,
        id: i64,
        force: bool,
    ) -> Result<AgyAccessSnapshot, AppError> {
        self.resolve_agy_access_with_admission(id, force, None)
            .await
    }

    /// 读取 AGY 凭据并核对原请求的准入许可。@param id 原账号。@param force 是否请求一次认证恢复。@param admission 原 API 凭据许可。@return AT 快照。
    pub(crate) async fn resolve_agy_access_with_admission(
        &self,
        id: i64,
        force: bool,
        admission: Option<&CredentialActivity>,
    ) -> Result<AgyAccessSnapshot, AppError> {
        let _activity = self.upstream_activity_with_admission(id, admission).await?;
        let initial = self.store.agy_credential_state(id).await?;
        let key = format!("oauth:refresh:account:{id}");
        let owner = Uuid::new_v4().to_string();
        for attempt in 0..=OAUTH_WAIT_ATTEMPTS {
            if self
                .cache
                .acquire_lock(&key, &owner, OAUTH_LOCK_TTL)
                .await?
            {
                let result = async {
                    let account = self.store.get_by_id(id).await?;
                    if !account.is_antigravity() || account.status != AccountStatus::Active {
                        return Err(AppError::ServiceUnavailable("AGY账号当前不可用".into()));
                    }
                    let current = self.store.agy_credential_state(id).await?;
                    self.resolve_agy_credentials(
                        &account,
                        AGY_ACCESS_VALIDITY_SECONDS,
                        force && initial.generation == current.generation,
                    )
                    .await?;
                    let state = self.store.agy_credential_state(id).await?;
                    let resolved = self.store.get_by_id(id).await?;
                    if state.phase != "ready" {
                        return Err(AppError::ServiceUnavailable("AGY凭据待对账".into()));
                    }
                    let snapshot = AgyAccessSnapshot {
                        account_id: id,
                        credential_generation: state.generation,
                        access_token: resolved.access_token,
                        expires_at: resolved
                            .expires_at
                            .map(|expiry| expiry.timestamp_millis())
                            .unwrap_or(0),
                        email: resolved.email,
                    };
                    snapshot.validate(Utc::now().timestamp_millis() as u64)?;
                    Ok(snapshot)
                }
                .await;
                self.cache.release_lock(&key, &owner).await;
                return result;
            }
            if attempt < OAUTH_WAIT_ATTEMPTS {
                sleep(OAUTH_WAIT_RETRY).await;
            }
        }
        Err(AppError::ServiceUnavailable("AGY凭据解析等待超时".into()))
    }

    /// 按令牌权限和真实模型映射读取候选。@param token 当前令牌。@param models 按优先级排列的公开名，空列表用于读取目录。@param media 请求包含的内嵌媒体类型。@return 合资格账号及命中的模型位置。
    pub async fn agy_candidates(
        &self,
        token: &ApiToken,
        models: &[String],
        media: &BTreeSet<&str>,
    ) -> Result<Vec<(usize, Account)>, AppError> {
        Ok(self
            .agy_model_candidates(token, models, media, false)
            .await?
            .into_iter()
            .map(|candidate| (candidate.model_index, candidate.account))
            .collect())
    }

    /// 从当前原生共享额度判定各模型组的耗尽窗口。
    /// @param account 待判断账号。@param now 观测比较时刻。@return 仍生效的各组重置时间。
    pub(crate) fn agy_quota_exhaustion(
        account: &Account,
        now: DateTime<Utc>,
    ) -> AgyQuotaExhaustion {
        AgyQuotaExhaustion {
            gemini_until: account.agy_group_exhausted_until(AgyQuotaGroup::Gemini, now),
            claude_gpt_until: account.agy_group_exhausted_until(AgyQuotaGroup::ClaudeGpt, now),
        }
    }

    async fn agy_model_candidates(
        &self,
        token: &ApiToken,
        models: &[String],
        media: &BTreeSet<&str>,
        include_refreshing: bool,
    ) -> Result<Vec<AgyCandidate>, AppError> {
        let allowed = token.allowed_account_ids();
        let blocked = token.blocked_account_ids();
        let mut result = Vec::new();
        let mut has_catalog = false;
        let mut has_model = false;
        let mut media_rejected = false;
        let mut media_unknown = false;
        for account in self.store.list_all_platforms().await? {
            if !account.is_antigravity()
                || blocked.contains(&account.id)
                || (!allowed.is_empty() && !allowed.contains(&account.id))
            {
                continue;
            }
            let model_index = if models.is_empty() {
                0
            } else {
                // 先核对令牌可见目录，停用或冷却中的已知模型仍走原可用性判断。
                let Some(index) = models
                    .iter()
                    .position(|name| Self::agy_model(&account, name).is_some())
                else {
                    has_catalog |= account.usage_data["capabilities"]["model_mappings"]
                        .as_object()
                        .is_some_and(|mapping| !mapping.is_empty());
                    continue;
                };
                has_model = true;
                index
            };
            if account.status != AccountStatus::Active
                || account
                    .rate_limit_reset_at
                    .is_some_and(|until| until > Utc::now())
            {
                continue;
            }
            let credentials = self.store.agy_credential_state(account.id).await?;
            let refresh = match credentials.phase.as_str() {
                "ready" => None,
                "refresh_pending" if include_refreshing && credentials.operation_id.is_some() => {
                    Some(credentials)
                }
                _ => continue,
            };
            let model_index = if !media.is_empty() {
                let supported =
                    models
                        .iter()
                        .enumerate()
                        .skip(model_index)
                        .find_map(|(index, name)| {
                            Self::agy_model(&account, name)?;
                            match Self::agy_media_support(
                                &account,
                                name,
                                media,
                                account.agy_gif_frames_enabled,
                            ) {
                                Some(true) => Some(index),
                                Some(false) => None,
                                None => {
                                    media_unknown = true;
                                    None
                                }
                            }
                        });
                let Some(index) = supported else {
                    media_rejected = true;
                    continue;
                };
                index
            } else {
                model_index
            };
            result.push(AgyCandidate {
                model_index,
                account,
                refresh,
            });
        }
        if has_catalog && !has_model {
            return Err(AppError::NotFound);
        }
        if result.is_empty() && media_rejected {
            return Err(Self::agy_media_error(media, media_unknown));
        }
        result.sort_by_key(|candidate| candidate.model_index);
        Ok(result)
    }

    /// 为反重力实际选定的模型冻结同类延迟分组。@param session_key 匿名会话。@param model 实际公开档位。@param streaming 是否流式。@return 请求调度租约。
    pub(crate) fn begin_agy_scheduling(
        &self,
        session_key: Option<&str>,
        model: &str,
        streaming: bool,
    ) -> SchedulingRequest {
        self.selection_scheduler.begin_with_quota_group(
            session_key,
            &DiagnosticParameters {
                model: Some(model.into()),
                stream: Some(streaming),
                ..Default::default()
            },
            AgyQuotaGroup::for_model(model),
        )
    }

    /// 在可接单的模型档位内选择账号，必要时等待已存在的凭据刷新。
    /// @param request 本次请求的令牌、模型、归属和截止时间。@return 实际档位、账号和调度租约。
    pub(crate) async fn select_agy_smart(
        &self,
        request: AgySelectionRequest<'_>,
    ) -> Result<(usize, Account, SchedulingRequest), AppError> {
        self.select_agy_smart_excluding(request, &[], true).await
    }

    /// 对独立历史按正常额度准入，排除已确认不可用的账号。
    /// @param request 入口令牌与模型能力条件。@param unavailable 本次提交前已排除的账号。
    /// @return 实际档位、账号和调度租约。
    pub(crate) async fn select_agy_history_account(
        &self,
        request: AgySelectionRequest<'_>,
        unavailable: &[i64],
    ) -> Result<(usize, Account, SchedulingRequest), AppError> {
        self.select_agy_smart_excluding(request, unavailable, false)
            .await
    }

    async fn select_agy_smart_excluding(
        &self,
        request: AgySelectionRequest<'_>,
        unavailable: &[i64],
        original_receipt: bool,
    ) -> Result<(usize, Account, SchedulingRequest), AppError> {
        let mut account_scope = request.receipt_account;
        let mut include_refreshing = true;
        loop {
            let selection = timeout_at(request.deadline, async {
                let mut candidates = self
                    .agy_model_candidates(
                        request.token,
                        request.models,
                        request.media,
                        include_refreshing,
                    )
                    .await?;
                candidates.retain(|candidate| {
                    account_scope.is_none_or(|id| candidate.account.id == id)
                        && !unavailable.contains(&candidate.account.id)
                });
                self.rank_agy_candidates(
                    &request,
                    candidates,
                    !original_receipt || account_scope.is_none(),
                )
                .await
            })
            .await
            .map_err(|_| AppError::AdmissionLimited { retry_after: 1 })??;
            match selection {
                AgySelection::Ready(index, account, scheduling) => {
                    return Ok((index, account, scheduling));
                }
                AgySelection::Refreshing(id, state) => {
                    diagnostics::error_stage("credentials");
                    self.wait_for_agy_refresh(id, &state, request.deadline)
                        .await?;
                    diagnostics::error_stage("account_selection");
                    // 提交后重读账号和模型能力。限定原账号可防止等待后迁移会话。
                    account_scope = Some(id);
                    include_refreshing = false;
                }
            }
        }
    }

    async fn rank_agy_candidates(
        &self,
        request: &AgySelectionRequest<'_>,
        accounts: Vec<AgyCandidate>,
        check_quota: bool,
    ) -> Result<AgySelection, AppError> {
        let AgySelectionRequest {
            session_key,
            models,
            streaming,
            ..
        } = *request;
        let binding = self.selection_scheduler.lookup_binding(session_key).await?;
        let mut tier = None;
        let mut candidates = Vec::new();
        let mut refreshing = None;
        let now = Utc::now();
        let mut quota_depleted = false;
        let mut usage_limit_reached = false;
        for AgyCandidate {
            model_index: index,
            account,
            refresh,
        } in accounts
        {
            if tier.is_some_and(|first| first != index) {
                break;
            }
            let bound = binding
                .as_ref()
                .is_some_and(|bound| bound.account_id == account.id);
            let control = self.work_controls.snapshot(account.id).await?;
            if !control.api_accepting || !control.work_enabled {
                if bound {
                    return Err(AppError::ServiceUnavailable("原会话账号暂停接单".into()));
                }
                continue;
            }
            // 原工具回执绑定了原生续轮，常规请求与独立历史续轮才按额度观测和控制线过滤。
            if let Some(group) =
                AgyQuotaGroup::for_model(&models[index]).filter(|_| check_quota)
            {
                if account.agy_group_exhausted_until(group, now).is_some() {
                    quota_depleted = true;
                    continue;
                }
                if account.agy_group_usage_limit_reached(group, now) {
                    usage_limit_reached = true;
                    continue;
                }
            }
            if bound {
                if let Some(state) = refresh {
                    return Ok(AgySelection::Refreshing(account.id, state));
                }
                // 既有会话在绑定账号等并发和 RPM，临时负载不应造成换号。
                let request = self.begin_agy_scheduling(session_key, &models[index], streaming);
                request.selected(&account, binding);
                return Ok(AgySelection::Ready(index, account, request));
            }
            if let Some(state) = refresh {
                refreshing.get_or_insert(AgySelection::Refreshing(account.id, state));
                continue;
            }
            tier = Some(index);
            let capacity = self.get_account_capacity_info(&account).await;
            let next_send_ms = self
                .selection_scheduler
                .store
                .next_send(account.id, send_interval_ms(account.rpm_limit))
                .await?;
            candidates.push(SchedulingCandidate {
                account,
                active_units: capacity.current_concurrency_units,
                max_units: capacity.max_concurrency_units,
                queued: capacity.queued,
                queued_units: capacity.queued_request_units,
                next_send_ms,
            });
        }
        let Some(index) = tier else {
            if let Some(refreshing) = refreshing {
                return Ok(refreshing);
            }
            if usage_limit_reached && quota_depleted {
                return Err(AppError::TooManyRequests(
                    "可用 AGY 账号对应模型组额度已耗尽或达到配置的用量上限".into(),
                ));
            }
            if usage_limit_reached {
                return Err(AppError::TooManyRequests(
                    "所有可用 AGY 账号对应模型组均已达到配置的用量上限".into(),
                ));
            }
            if quota_depleted {
                return Err(AppError::TooManyRequests("AGY 对应模型组额度已用尽".into()));
            }
            return Err(AppError::ServiceUnavailable(
                "没有支持该模型的AGY账号".into(),
            ));
        };
        let request = self.begin_agy_scheduling(session_key, &models[index], streaming);
        let account =
            self.selection_scheduler
                .choose(candidates, &request, DEFAULT_REQUEST_SLOT_UNITS)?;
        request.selected(&account, binding);
        Ok(AgySelection::Ready(index, account, request))
    }

    async fn wait_for_agy_refresh(
        &self,
        id: i64,
        expected: &AgyCredentialState,
        deadline: TokioInstant,
    ) -> Result<(), AppError> {
        // 权威操作状态跨网关进程可见。等待方只读状态，由原刷新者独占凭据操作。
        timeout_at(deadline, async {
            loop {
                let current = self.store.agy_credential_state(id).await?;
                if current.operation_id != expected.operation_id {
                    return Err(AppError::AgyCredentialRefreshFailed);
                }
                match current.phase.as_str() {
                    "ready" if current.generation > expected.generation => return Ok(()),
                    "refresh_pending" if current.generation == expected.generation => {
                        sleep(OAUTH_WAIT_RETRY).await;
                    }
                    _ => return Err(AppError::AgyCredentialRefreshFailed),
                }
            }
        })
        .await
        .map_err(|_| AppError::AgyCredentialRefreshTimeout)?
    }

    /// 读取已观测的公开模型和原生枚举对应。@param account 原账号。@param model 公开名。@return 经结构校验的原生ID。
    pub fn agy_model(account: &Account, model: &str) -> Option<AgyModelId> {
        let value = account
            .usage_data
            .get("capabilities")?
            .get("model_mappings")?
            .get(model)?;
        let identifier: AgyModelId = serde_json::from_value(value.clone()).ok()?;
        identifier.is_valid().then_some(identifier)
    }

    /// 核对同一实际型号是否识别所有将发送的附件。@param account 已绑定账号。@param model 实际型号。@param media 输入 MIME。@param gif_frames 是否转换 GIF。@return 支持、拒绝或未知。
    pub(crate) fn agy_media_support(
        account: &Account,
        model: &str,
        media: &BTreeSet<&str>,
        gif_frames: bool,
    ) -> Option<bool> {
        let capabilities = &account.usage_data["capabilities"];
        let mut known = true;
        for &input in media {
            let mime = if input == "image/gif" && gif_frames {
                "image/png"
            } else {
                input
            };
            let mut support = capabilities["media_inputs"][model][mime].as_bool();
            if support.is_none() && mime == "image/png" {
                support = capabilities["png_inputs"][model].as_bool();
            }
            match support {
                Some(false) => return Some(false),
                None => known = false,
                Some(true) => {}
            }
        }
        known.then_some(true)
    }

    /// 构造型号媒体能力错误。@param media 原始请求 MIME。@param unknown 能力缺少观测。@return 允许公开的拒绝分类。
    pub(crate) fn agy_media_error(media: &BTreeSet<&str>, unknown: bool) -> AppError {
        if unknown {
            return AppError::ServiceUnavailable("AGY 模型的媒体能力尚未观测".into());
        }
        let (reason, message) = if media.len() == 1 && media.contains("image/png") {
            ("AGY_PNG_UNSUPPORTED", "AGY 模型不支持内嵌 PNG")
        } else {
            ("AGY_MEDIA_UNSUPPORTED", "AGY 模型不支持请求中的媒体类型")
        };
        AppError::AgyInput {
            reason,
            message,
            field: Some("contents".into()),
        }
    }
    /// 查询不含令牌的 AGY 管理状态。@param id 账号。@return 持久代次与阶段。
    pub async fn agy_state(&self, id: i64) -> Result<Value, AppError> {
        if !self.store.get_by_id(id).await?.is_antigravity() {
            return Err(AppError::BadRequest("该账号属于其他平台".into()));
        }
        serde_json::to_value(self.store.agy_credential_state(id).await?)
            .map_err(|_| AppError::ServiceUnavailable("AGY 状态读取失败".into()))
    }

    /// 等待原凭据操作收口后预占当前代次。@param id 原账号。@param operation 新预占 ID。@return 冻结代次。
    pub async fn begin_agy_reauth(&self, id: i64, operation: &str) -> Result<i64, AppError> {
        let deadline = Instant::now() + AGY_MANAGEMENT_TIMEOUT;
        let key = format!("oauth:refresh:account:{id}");
        let owner = Uuid::new_v4().to_string();
        loop {
            {
                let _update = system_update::admission()?;
                let _account = self.upstream_activity(id).await?;
                if self
                    .cache
                    .acquire_lock(&key, &owner, OAUTH_LOCK_TTL)
                    .await?
                {
                    let lease = AgyReauthLease {
                        cache: Arc::clone(&self.cache),
                        identity: Some((key.clone(), owner.clone())),
                    };
                    match self.try_begin_agy_reauth(id, operation, deadline).await {
                        Ok(Some(generation)) => {
                            drop(lease);
                            self.notify_native_change(id, true);
                            return Ok(generation);
                        }
                        outcome => {
                            lease.release().await;
                            outcome?;
                        }
                    }
                }
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return Err(AppError::ServiceUnavailable(
                    "AGY 原凭据操作仍在进行，请稍后核对".into(),
                ));
            }
            sleep(OAUTH_WAIT_RETRY.min(remaining)).await;
        }
    }

    async fn try_begin_agy_reauth(
        &self,
        id: i64,
        operation: &str,
        deadline: Instant,
    ) -> Result<Option<i64>, AppError> {
        let mut account = self.store.get_by_id(id).await?;
        self.require_agy_configuration_open(&account).await?;
        if !account.is_antigravity() {
            return Err(AppError::BadRequest("该账号属于其他平台".into()));
        }
        let state = self.store.agy_credential_state(id).await?;
        if matches!(state.phase.as_str(), "refresh_pending" | "reconcile") {
            // 缓存租约可能早于原生请求到期。实际写者持锁时只等待同一操作。
            let reconciliation = self.recover_agy_locked(&account, &state, true).await;
            if matches!(reconciliation, Ok(AgyRecoveryAttempt::InFlight)) {
                return Ok(None);
            }
            let current = self.store.agy_credential_state(id).await?;
            let _update = system_update::admission()?;
            if current.operation_id == state.operation_id
                && current.generation == state.generation
                && matches!(
                    current.recovery_status.as_str(),
                    "needs_check" | "reauthorization_required"
                )
            {
                self.retire_agy_locked(id, &current).await?;
            } else if current.phase != "ready" {
                reconciliation?;
                return Err(AppError::ServiceUnavailable("AGY 原凭据仍待核对".into()));
            }
            account = self.store.get_by_id(id).await?;
        }
        if Instant::now() >= deadline {
            return Ok(None);
        }
        let _update = system_update::admission()?;
        self.require_agy_configuration_open(&account).await?;
        self.store
            .reserve_agy_authorization(&account, operation)
            .await
            .map(Some)
    }

    /// 核对原链接仍对应本次预占，再对调用方交付。@param id 原账号。@param operation 预占 ID。@param generation 原代次。@return 链接确认结果。
    pub async fn confirm_agy_authorization(
        &self,
        id: i64,
        operation: &str,
        generation: i64,
    ) -> Result<(), AppError> {
        self.store
            .agy_authorization_phase(id, operation, generation, "starting", "authorizing")
            .await
    }

    /// 只补偿本次起链预占。@param id 原账号。@param operation 预占 ID。@param generation 预占代次。@param start_attempted 是否已调用驱动。@return 补偿结果。
    pub async fn abort_agy_reauth(
        &self,
        id: i64,
        operation: &str,
        generation: i64,
        start_attempted: bool,
    ) -> Result<(), AppError> {
        let (key, owner) = self.acquire_oauth_credential_lock(id).await?;
        let result = async {
            let state = self.store.agy_credential_state(id).await?;
            if state.phase == "reauth"
                && state.operation_id.as_deref() == Some(operation)
                && state.generation == generation
            {
                if start_attempted {
                    self.retire_agy_locked(id, &state).await?;
                } else {
                    // 尚未发送起链，维护门禁关闭时也能归还本地预占。
                    self.store.cancel_agy_reauth(id, operation).await?;
                    self.notify_native_change(id, true);
                }
            }
            Ok(())
        }
        .await;
        self.cache.release_lock(&key, &owner).await;
        result
    }

    /// 核对重启后仍活动的授权线路。@return 原操作和私有线路，仅用于内部目录引用。
    pub async fn pending_agy_authorization_proxies(
        &self,
    ) -> Result<Vec<(String, String)>, AppError> {
        let operations = self.store.pending_agy_credential_operations().await?;
        if operations.is_empty() {
            return Ok(Vec::new());
        }
        let result = agy_request("proxy-references", &json!({"operations": operations})).await?;
        serde_json::from_value(result["references"].clone())
            .map_err(|_| AppError::ServiceUnavailable("AGY 授权线路引用暂不可核对".into()))
    }

    /// 原生结果写回原账号，保留配置与绑定。@param id 账号。@param operation 原会话。@param result 已核验原生结果。@return 提交结果。
    pub async fn finish_agy_operation(
        &self,
        id: i64,
        operation: &str,
        result: &Value,
    ) -> Result<(), AppError> {
        let (key, owner) = self.acquire_oauth_credential_lock(id).await?;
        let outcome = async {
            let current = self.store.get_by_id(id).await?;
            let state = self.store.agy_credential_state(id).await?;
            if !current.is_antigravity() || state.operation_id.as_deref() != Some(operation) {
                return Err(AppError::BadRequest("AGY 授权会话已被替代".into()));
            }
            let mut updated = current.clone();
            apply_observation(&mut updated, result)?;
            let generation = if state.phase == "ready" {
                state.generation - 1
            } else {
                state.generation
            };
            self.store
                .complete_agy_observation(&current, operation, generation, &updated)
                .await
        }
        .await;
        self.cache.release_lock(&key, &owner).await;
        if outcome.is_ok() {
            self.notify_native_change(id, true);
        }
        outcome
    }

    /// 根据持久归属撤销原授权。@param operation 原会话。@param phase 驱动取消终态。@return 状态保存结果。
    pub async fn cancel_agy_operation(&self, operation: &str, phase: &str) -> Result<(), AppError> {
        if let Some(id) = self.store.agy_operation_account(operation).await? {
            if phase == "cancelled" {
                self.store.cancel_agy_reauth(id, operation).await?;
            } else {
                self.store.reconcile_agy_credentials(id, operation).await?;
            }
            self.notify_native_change(id, true);
        }
        Ok(())
    }

    async fn retire_agy_locked(&self, id: i64, state: &AgyCredentialState) -> Result<(), AppError> {
        let operation = state
            .operation_id
            .as_deref()
            .ok_or_else(|| AppError::ServiceUnavailable("AGY 原操作缺失".into()))?;
        let result = agy_request(
            "retire",
            &json!({"operation_id":operation,"account_id":id,"generation":state.generation}),
        )
        .await?;
        verify_retirement(id, operation, state.generation, &result)?;
        self.store
            .retire_agy_credentials(id, operation, state.generation)
            .await?;
        self.notify_native_change(id, true);
        Ok(())
    }

    /// 按原操作恢复已有私有结果。@param id 账号。@return 当前脱敏状态。
    pub async fn recover_agy_operation(&self, id: i64) -> Result<Value, AppError> {
        self.recover_agy(id, None).await?;
        self.agy_state(id).await
    }

    async fn recover_agy(
        &self,
        id: i64,
        expected_operation: Option<&str>,
    ) -> Result<Option<i64>, AppError> {
        let _activity = self.upstream_activity(id).await?;
        let (key, owner) = self.acquire_oauth_credential_lock(id).await?;
        let result = async {
            let state = self.store.agy_credential_state(id).await?;
            if state.phase == "ready"
                || expected_operation
                    .is_some_and(|operation| state.operation_id.as_deref() != Some(operation))
            {
                return Ok(None);
            }
            if state.phase == "reauth" && state.recovery_status == "starting" {
                if expected_operation.is_none() {
                    return Err(AppError::ServiceUnavailable("AGY 授权链接正在启动".into()));
                }
                // 巡检只会选中已经超过启动请求预算的预占，未确认的链接可以按原操作回收。
                self.retire_agy_locked(id, &state).await?;
                return Ok(None);
            }
            let account = self.store.get_by_id(id).await?;
            let result = self
                .recover_agy_locked(&account, &state, expected_operation.is_some())
                .await?;
            Ok(match result {
                AgyRecoveryAttempt::Observed(expiry) => expiry,
                AgyRecoveryAttempt::InFlight => None,
            })
        }
        .await;
        self.cache.release_lock(&key, &owner).await;
        result
    }

    async fn recover_agy_locked(
        &self,
        account: &Account,
        state: &AgyCredentialState,
        automatic: bool,
    ) -> Result<AgyRecoveryAttempt, AppError> {
        let id = account.id;
        if !account.is_antigravity() {
            return Err(AppError::BadRequest("该账号属于其他平台".into()));
        }
        let operation = state
            .operation_id
            .as_deref()
            .ok_or_else(|| AppError::ServiceUnavailable("AGY 对账操作缺失".into()))?;
        let result = agy_request(
            if automatic {
                "recover-status"
            } else {
                "recover"
            },
            &json!({"operation_id":operation,"account_id":id,"generation":state.generation}),
        )
        .await?;
        verify_recovery_scope(id, operation, state.generation, &result)?;
        if result["recovery_status"] == "in_flight" {
            return Ok(AgyRecoveryAttempt::InFlight);
        }
        if result["retired"] == true {
            verify_retirement(id, operation, state.generation, &result)?;
            self.store
                .retire_agy_credentials(id, operation, state.generation)
                .await?;
            self.notify_native_change(id, true);
            return Ok(AgyRecoveryAttempt::Observed(None));
        }
        if let Some(
            status @ ("retrying" | "needs_check" | "reauthorization_required" | "authorizing"),
        ) = result["recovery_status"].as_str()
        {
            self.store
                .record_agy_recovery(
                    id,
                    operation,
                    state.generation,
                    agy_failure_stage(&result),
                    status,
                )
                .await?;
            return Ok(AgyRecoveryAttempt::Observed(result["expires_at"].as_i64()));
        }
        let mut updated = account.clone();
        if let Err(error) = apply_observation(&mut updated, &result) {
            let stage = agy_failure_stage(&result);
            self.store
                .record_agy_recovery(
                    id,
                    operation,
                    state.generation,
                    if stage.is_empty() {
                        "receipt_validation"
                    } else {
                        stage
                    },
                    "needs_check",
                )
                .await?;
            return Err(error);
        }
        let stage = agy_failure_stage(&result);
        self.store
            .record_agy_recovery(
                id,
                operation,
                state.generation,
                if stage.is_empty() && state.recovery_status == "retrying" {
                    "receive_receipt"
                } else {
                    stage
                },
                "retrying",
            )
            .await?;
        self.store
            .complete_agy_observation(account, operation, state.generation, &updated)
            .await?;
        self.notify_native_change(id, true);
        Ok(AgyRecoveryAttempt::Observed(None))
    }

    /// 启动后立即巡检持久原操作，后续按有效期约束逐账号退避。@param self 网关账号服务。@return 无。
    pub fn start_agy_reconciliation(self: &Arc<Self>) {
        let service = Arc::clone(self);
        tokio::spawn(async move {
            let mut retry = HashMap::<String, (Instant, u64)>::new();
            loop {
                if let Ok(pending) = service.store.agy_recovery_candidates().await {
                    let live: BTreeSet<&str> = pending
                        .iter()
                        .map(|(_, operation)| operation.as_str())
                        .collect();
                    retry.retain(|operation, _| live.contains(operation.as_str()));
                    let due: Vec<_> = pending
                        .into_iter()
                        .filter(|(_, operation)| {
                            !retry
                                .get(operation)
                                .is_some_and(|(at, _)| *at > Instant::now())
                        })
                        .collect();
                    let completed = stream::iter(due)
                        .map(|(id, operation)| {
                            let service = Arc::clone(&service);
                            async move {
                                let expiry = match system_update::background_admission() {
                                    Ok(Some(_activity)) => service
                                        .recover_agy(id, Some(&operation))
                                        .await
                                        .ok()
                                        .flatten(),
                                    _ => None,
                                };
                                (operation, expiry)
                            }
                        })
                        .buffer_unordered(4)
                        .collect::<Vec<_>>()
                        .await;
                    for (operation, expiry) in completed {
                        let delay = retry
                            .get(&operation)
                            .map_or(2, |(_, last)| (last * 2).min(30));
                        let remaining = expiry.map_or(delay, |expiry| {
                            (expiry - Utc::now().timestamp() - 60).max(1) as u64
                        });
                        retry.insert(
                            operation,
                            (
                                Instant::now() + Duration::from_secs(delay.min(remaining)),
                                delay,
                            ),
                        );
                    }
                }
                sleep(Duration::from_secs(2)).await;
            }
        });
    }
    /// 使用原生状态核验 AGY 账号及平台能力。@param account 创建或编辑候选。@return 核验结果。
    pub async fn verify_agy_account(&self, account: &mut Account) -> Result<(), AppError> {
        self.probe_agy_account(account, false).await
    }

    async fn probe_agy_account(&self, account: &mut Account, quota_only: bool) -> Result<(), AppError> {
        if !account.proxy_url.is_empty() {
            account.proxy_url = ProxyConnection::parse(&account.proxy_url)?.private_url;
        }
        if account.auth_type != AccountAuthType::Oauth || !account.has_valid_oauth_access_token(60)
        {
            return Err(AppError::BadRequest(
                "AGY 账号需要有效 OAuth 凭据及到期时间".into(),
            ));
        }
        let document = native_document(account)?;
        validate_account_usage_limits(account)?;
        let mut payload = json!({"document": document, "proxy_url": account.proxy_url});
        if account.id > 0 {
            payload["account_id"] = json!(account.id);
        }
        if quota_only {
            payload["quota_only"] = json!(true);
        }
        let result = agy_request("verify", &payload).await?;
        if !quota_only || result.get("email_address").is_some() {
            verify_identity(account, &result)?;
        }
        if let Some(capabilities) = result.get("capabilities").filter(|value| value.is_object()) {
            apply_capabilities(account, capabilities);
        }
        if let Some(reading) = result["platform_quota"].as_object() {
            let mut snapshot = account.usage_data["platform_quota"]
                .as_object()
                .cloned()
                .unwrap_or_default();
            // 共享额度和单模型额度独立刷新，缺失的部分继续保留上次观测。
            snapshot.extend(reading.clone());
            account.usage_data["platform_quota"] = Value::Object(snapshot);
        }
        Ok(())
    }

    /// 尝试异步刷新账号共享额度，调用方无需等待。
    /// @param account_id 原账号 ID。@param reason 到期或上游耗尽。
    /// @return 成功领取后台名额时为真。
    pub(crate) fn trigger_agy_quota_refresh(
        self: &Arc<Self>,
        account_id: i64,
        reason: AgyRefreshReason,
    ) -> bool {
        let Some(lease) = self
            .agy_quota_refresh
            .try_start(account_id, reason, Instant::now())
        else {
            return false;
        };
        let service = self.clone();
        tokio::spawn(async move {
            let _lease = lease;
            let Ok(_update_activity) = system_update::admission() else {
                return;
            };
            let refresh = async {
                if service
                    .agy_quota_refresh_allowed(account_id, reason)
                    .await?
                {
                    service.refresh_usage(account_id).await?;
                }
                Ok::<_, AppError>(())
            };
            if let Err(error) = refresh.await {
                tracing::debug!(account_id, ?reason, %error, "AGY 后台额度刷新失败");
            }
        });
        true
    }

    /// 检查指定账号在给定时刻之后是否产生过真实推理用量记录。
    pub(crate) async fn has_account_usage_since(
        &self,
        account_id: i64,
        since: DateTime<Utc>,
    ) -> Result<bool, AppError> {
        self.store.has_usage_since(account_id, since).await
    }

    /// 读取触发后最新的账号和额度状态。@param account_id 原账号。
    /// @param reason 触发来源。@return 是否仍可进行后台刷新。
    pub(super) async fn agy_quota_refresh_allowed(
        &self,
        account_id: i64,
        reason: AgyRefreshReason,
    ) -> Result<bool, AppError> {
        let account = self.store.get_by_id(account_id).await?;
        let now = Utc::now().timestamp_millis();
        if !(account.is_antigravity()
            && account.status == AccountStatus::Active
            && self.work_controls.snapshot(account_id).await?.work_enabled
            && self.store.agy_credential_state(account_id).await?.phase == "ready")
        {
            return Ok(false);
        }
        Ok(match reason {
            AgyRefreshReason::ResetExpired => account.agy_has_reset_pending(now),
            AgyRefreshReason::ActiveUsageStale => {
                if !account.has_valid_oauth_access_token(120)
                    || !account.agy_active_refresh_due(now)
                {
                    false
                } else {
                    let since = account
                        .agy_groups_observed_at_ms()
                        .and_then(DateTime::<Utc>::from_timestamp_millis)
                        .unwrap_or_else(|| Utc::now() - chrono::Duration::hours(24));
                    self.store.has_usage_since(account_id, since).await?
                }
            }
            AgyRefreshReason::ResourceExhausted => true,
        })
    }

    /// 收到经核验的 AGY 账号验证或资格拦截错误后，按当前凭据代次自动暂停账号以停止派发流量。
    /// @param id 目标 AGY 账号 ID。
    /// @param generation 失败事件对应的凭据代次。
    /// @param reason 停用原因说明。
    /// @return 本次调用是否实际触发了停用。
    pub(crate) async fn disable_agy_account_if_current_generation(
        &self,
        id: i64,
        generation: i64,
        reason: &str,
    ) -> Result<bool, AppError> {
        let disabled = self
            .store
            .disable_agy_account_if_current_generation(id, generation, reason)
            .await?;
        if disabled {
            self.notify_native_change(id, true);
            tracing::warn!(
                account_id = id,
                credential_generation = generation,
                reason,
                "AGY 账号因验证或资格拦截已自动暂停"
            );
        }
        Ok(disabled)
    }

    /// 刷新账号平台额度；已有可用模型映射时走轻量 CLI `/usage` 路径，缺失目录时补跑完整核验。@param id 原账号。@return 同次持久化的用量视图。
    pub(super) async fn refresh_agy_usage(&self, id: i64) -> Result<Value, AppError> {
        let state = self.store.agy_credential_state(id).await?;
        let mut account = self.store.get_by_id(id).await?;
        let original_proxy = account.proxy_url.clone();
        let has_catalog = account.usage_data["capabilities"]["model_mappings"]
            .as_object()
            .is_some_and(|mapped| !mapped.is_empty());
        self.probe_agy_account(&mut account, has_catalog).await?;
        let (key, owner) = self.acquire_oauth_credential_lock(id).await?;
        let result = async {
            // 网络等待留在锁外，提交前复核原代次和出口，避免迟到观测覆盖后来的刷新。
            let state_now = self.store.agy_credential_state(id).await?;
            let current = self.store.get_by_id(id).await?;
            if state_now.phase != "ready"
                || state_now.generation != state.generation
                || current.access_token != account.access_token
                || current.proxy_url != original_proxy
            {
                return Err(AppError::ServiceUnavailable(
                    "账号凭据或出口已更新，请重新刷新".into(),
                ));
            }
            if current.usage_data["capabilities"]["observed_at_ms"].as_i64()
                > account.usage_data["capabilities"]["observed_at_ms"].as_i64()
            {
                if !has_catalog {
                    return Ok(current.usage_data);
                }
                // 轻量刷新期间并发完成了完整核验，保留更新后的 capabilities 视图。
                account.usage_data["capabilities"] = current.usage_data["capabilities"].clone();
            }
            if current.usage_data["platform_quota"]["checked_at_ms"].as_i64()
                > account.usage_data["platform_quota"]["checked_at_ms"].as_i64()
            {
                return Ok(current.usage_data);
            }
            // 较晚发起的局部失败仍须保留前一次并发刷新成功的独立读数。
            for source in ["groups", "models"] {
                let latest = &current.usage_data["platform_quota"][source];
                if latest["observed_at_ms"].as_i64()
                    > account.usage_data["platform_quota"][source]["observed_at_ms"].as_i64()
                {
                    account.usage_data["platform_quota"][source] = latest.clone();
                }
            }
            self.store
                .update_usage(id, &account.usage_data.to_string())
                .await?;
            Ok(account.usage_data)
        }
        .await;
        self.cache.release_lock(&key, &owner).await;
        result
    }

    /// 按提交差异修改 AGY 账号，当前凭据在锁内重读。@param id 账号。@param updates 已解析代理的字段差异。@return 当前账号。
    pub async fn update_agy_fields(&self, id: i64, updates: &Value) -> Result<Account, AppError> {
        let (key, owner) = self.acquire_oauth_credential_lock(id).await?;
        let mut preparation_changed = false;
        let result = self
            .update_agy_fields_locked(id, updates, &mut preparation_changed)
            .await;
        self.cache.release_lock(&key, &owner).await;
        if preparation_changed {
            self.notify_native_change(id, true);
        }
        result
    }

    /// 在与账号配置相同的锁内关闭新准入。@param id 网关账号。@param migration 原迁移。@return 持久门禁已登记。
    pub(crate) async fn prepare_agy_migration(
        &self,
        id: i64,
        migration: &str,
    ) -> Result<(), AppError> {
        let (key, owner) = self.acquire_oauth_credential_lock(id).await?;
        let result = async {
            let account = self.store.get_by_id(id).await?;
            if !account.is_antigravity()
                || self.store.agy_credential_state(id).await?.phase != "ready"
            {
                return Err(AppError::BadRequest("原反重力账号凭据需要核对".into()));
            }
            self.get_or_create_queue(id, account.concurrency)
                .await
                .runtime_gate
                .prepare(migration)?;
            Ok(())
        }
        .await;
        self.cache.release_lock(&key, &owner).await;
        result
    }

    /// 在与账号配置相同的锁内登记节点原地同步的排他门禁。@param id 网关账号。@param sync_owner 节点同步租约来源。@return 持久门禁已登记。
    pub(crate) async fn prepare_agy_node_sync(
        &self,
        id: i64,
        sync_owner: &str,
    ) -> Result<(), AppError> {
        let (key, owner) = self.acquire_oauth_credential_lock(id).await?;
        let result = async {
            let account = self.store.get_by_id(id).await?;
            if !account.is_antigravity() {
                return Err(AppError::BadRequest("该账号属于其他平台".into()));
            }
            self.get_or_create_queue(id, account.concurrency)
                .await
                .runtime_gate
                .prepare(sync_owner)?;
            Ok(())
        }
        .await;
        self.cache.release_lock(&key, &owner).await;
        result
    }

    /// 核对原账号可安全保存配置。@param account 正式账号。@return 当前迁移或节点同步没有持有门禁。
    pub(super) async fn require_agy_configuration_open(
        &self,
        account: &Account,
    ) -> Result<(), AppError> {
        let snapshot = self
            .get_or_create_queue(account.id, account.concurrency)
            .await
            .runtime_gate
            .snapshot();
        if let Some(owner) = snapshot["lease"]["owner"].as_str() {
            if owner.starts_with("node-migration:") {
                return Err(AppError::BadRequest(
                    "反重力账号正在迁移，请在原操作收口后保存配置".into(),
                ));
            }
            if owner.starts_with("maintenance:node-sync:") {
                return Err(AppError::BadRequest(
                    "反重力账号所属节点正在同步组件，请在原操作收口后保存配置".into(),
                ));
            }
        }
        Ok(())
    }

    /// 保存账号差异。@param id 账号。@param updates 配置差异。@param preparation_changed 是否已写入影响准备的状态。@return 当前账号。
    async fn update_agy_fields_locked(
        &self,
        id: i64,
        updates: &Value,
        preparation_changed: &mut bool,
    ) -> Result<Account, AppError> {
        let current = self.store.get_by_id(id).await?;
        let fields = updates
            .as_object()
            .ok_or_else(|| AppError::BadRequest("账号更新必须为对象".into()))?;
        let allowed = [
            "platform",
            "name",
            "email",
            "auth_type",
            "access_token",
            "refresh_token",
            "expires_at",
            "proxy_url",
            "status",
            "concurrency",
            "priority",
            "rpm_limit",
            "five_hour_usage_limit_percent",
            "seven_day_usage_limit_percent",
            "agy_system_prompt_homoglyph_enabled",
            "agy_system_prompt_as_user_reminder",
            "agy_progress_prompt",
            "agy_subagent_prompt",
            "agy_auto_compact_override",
            "ignore_client_system_prompt",
            "agy_gif_frames_enabled",
            "agy_disable_safety_filtering",
        ];
        if !current.is_antigravity() || fields.keys().any(|key| !allowed.contains(&key.as_str())) {
            return Err(AppError::BadRequest("该字段不属于 AGY 账号配置".into()));
        }
        self.require_agy_configuration_open(&current).await?;
        if fields
            .get("platform")
            .is_some_and(|value| value.as_str() != Some("antigravity"))
            || fields
                .get("email")
                .is_some_and(|value| value.as_str() != Some(current.email.as_str()))
            || fields
                .get("auth_type")
                .is_some_and(|value| value.as_str() != Some("oauth"))
        {
            return Err(AppError::BadRequest(
                "AGY 平台、认证方式和已核验账号身份保持固定".into(),
            ));
        }
        let mut value = serde_json::to_value(&current)
            .map_err(|_| AppError::ServiceUnavailable("AGY 账号配置读取失败".into()))?;
        for (key, field) in fields {
            value[key] = field.clone();
        }
        let mut candidate: Account = serde_json::from_value(value)
            .map_err(|_| AppError::BadRequest("AGY 账号配置类型无效".into()))?;
        if !candidate.proxy_url.is_empty() {
            candidate.proxy_url = ProxyConnection::parse(&candidate.proxy_url)?.private_url;
        }
        candidate.agy_auto_compact_override =
            normalize_agy_auto_compact(&candidate.agy_auto_compact_override)
                .ok_or_else(|| AppError::BadRequest(AGY_AUTO_COMPACT_INVALID.into()))?;
        if !(1..=64).contains(&candidate.concurrency)
            || candidate.rpm_limit < 0
            || candidate.priority < 0
        {
            return Err(AppError::BadRequest("AGY 账号容量配置无效".into()));
        }
        validate_account_usage_limits(&candidate)?;
        let state = self.store.agy_credential_state(id).await?;
        if state.phase != "ready" {
            return Err(AppError::ServiceUnavailable("AGY 原凭据操作待核对".into()));
        }
        let credentials_changed = ["access_token", "refresh_token", "expires_at"]
            .iter()
            .any(|key| fields.contains_key(*key))
            || current.proxy_url != candidate.proxy_url;
        let options: Vec<&str> = fields
            .keys()
            .map(String::as_str)
            .filter(|key| {
                ![
                    "platform",
                    "email",
                    "auth_type",
                    "access_token",
                    "refresh_token",
                    "expires_at",
                    "status",
                    "proxy_url",
                ]
                .contains(key)
            })
            .collect();
        if credentials_changed {
            let document = native_document(&candidate)?;
            // 先在同操作中关闭刷新，再核验候选；普通字段只写本次差异，保留并发编辑。
            let operation = Uuid::new_v4().simple().to_string();
            let generation = self
                .store
                .begin_agy_credentials(&current, &operation, "reauth")
                .await?;
            // 即便随后进入对账，已提交的凭据阶段也使旧准备失效。
            *preparation_changed = true;
            let prepared = agy_request(
                "prepare",
                &json!({"operation_id":operation,"account_id":id,
                "generation":generation,"document":document,"proxy_url":candidate.proxy_url}),
            )
            .await;
            let prepared = match prepared {
                Ok(value) => value,
                Err(error) => {
                    self.store.reconcile_agy_credentials(id, &operation).await?;
                    return Err(error);
                }
            };
            if let Err(error) = apply_observation(&mut candidate, &prepared) {
                self.store.reconcile_agy_credentials(id, &operation).await?;
                return Err(error);
            }
            let commit = async {
                self.store.update_options(&candidate, &options).await?;
                self.store
                    .complete_agy_observation(&current, &operation, generation, &candidate)
                    .await
            }
            .await;
            if let Err(error) = commit {
                self.store.reconcile_agy_credentials(id, &operation).await?;
                return Err(error);
            }
        } else if candidate.concurrency != current.concurrency {
            self.update_agy_capacity(&current, &candidate, &options)
                .await?;
        } else {
            if fields.contains_key("concurrency")
                && !std::env::var("V3_RUNTIME_URL")
                    .unwrap_or_default()
                    .is_empty()
            {
                agy_capacity(
                    id,
                    &Uuid::new_v4().simple().to_string(),
                    current.concurrency,
                    current.concurrency,
                    "reconcile",
                )
                .await?;
            }
            self.store.update_options(&candidate, &options).await?;
        }
        if current.rpm_limit != candidate.rpm_limit {
            self.selection_scheduler.account_updated(id);
        }
        if fields.contains_key("status") {
            let status_changed = current.status != candidate.status;
            self.store.update_status(id, candidate.status).await?;
            *preparation_changed |= status_changed;
        }
        self.store.get_by_id(id).await
    }

    /// 判断编排侧的原操作是否仍有网关持有者。@param id 账号 ID。@param operation_id 冻结操作。@return 是否仍在提交。
    pub(crate) fn agy_capacity_edit_active(&self, id: i64, operation_id: &str) -> bool {
        self.agy_capacity_edits
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .get(&id)
            .is_some_and(|operation| operation == operation_id)
    }

    async fn update_agy_capacity(
        &self,
        current: &Account,
        candidate: &Account,
        fields: &[&str],
    ) -> Result<(), AppError> {
        if std::env::var("V3_RUNTIME_URL")
            .unwrap_or_default()
            .is_empty()
        {
            return self.update_account_options(candidate, fields).await;
        }
        let operation_id = Uuid::new_v4().simple().to_string();
        {
            let mut edits = self
                .agy_capacity_edits
                .lock()
                .unwrap_or_else(|error| error.into_inner());
            match edits.entry(current.id) {
                Entry::Vacant(entry) => {
                    entry.insert(operation_id.clone());
                }
                Entry::Occupied(_) => {
                    return Err(AppError::BadRequest(
                        "反重力并发调整仍在进行，请稍后重读".into(),
                    ));
                }
            }
        }
        let edit = AgyCapacityEdit {
            edits: &self.agy_capacity_edits,
            account_id: current.id,
            operation_id,
        };
        let prepare = agy_capacity(
            current.id,
            &edit.operation_id,
            current.concurrency,
            candidate.concurrency,
            "prepare",
        )
        .await;
        // 扩容先确认实际容量。缩容先保存网关上限，再收回发送器容量。
        let saved = match prepare {
            Ok(()) => self.update_account_options(candidate, fields).await,
            Err(error) => Err(error),
        };
        let settled = agy_capacity(
            current.id,
            &edit.operation_id,
            current.concurrency,
            candidate.concurrency,
            "settle",
        )
        .await;
        saved?;
        settled
    }

    /// 在已持有的账号刷新锁内解析 AGY 凭据。@param account 当前账号。@param validity 最小有效期。@param force 是否强制刷新。@return 最终权威快照。
    pub(super) async fn resolve_agy_credentials(
        &self,
        account: &Account,
        validity: i64,
        force: bool,
    ) -> Result<super::OAuthCredentialSnapshot, AppError> {
        let state = self.store.agy_credential_state(account.id).await?;
        if state.phase != "ready" {
            return Err(AppError::ServiceUnavailable(
                "AGY 凭据结果待对账或重新授权".into(),
            ));
        }
        if !force && account.has_valid_oauth_access_token(validity) {
            return build_oauth_credential_snapshot(account, validity);
        }
        let document = native_document(account)?;
        let operation = Uuid::new_v4().simple().to_string();
        let generation = self
            .store
            .begin_agy_credentials(account, &operation, "refresh_pending")
            .await?;
        let result = agy_request(
            "refresh",
            &json!({"operation_id":operation,"account_id":account.id,
            "generation":generation,"document":document,"proxy_url":account.proxy_url}),
        )
        .await;
        let mut stage = "";
        let commit = async {
            let result = result?;
            let mut updated = account.clone();
            stage = "receipt_validation";
            self.store
                .record_agy_recovery(
                    account.id,
                    &operation,
                    generation,
                    agy_failure_stage(&result),
                    "retrying",
                )
                .await?;
            apply_observation(&mut updated, &result)?;
            stage = "gateway_commit";
            self.store
                .complete_agy_observation(account, &operation, generation, &updated)
                .await?;
            build_oauth_credential_snapshot(&self.store.get_by_id(account.id).await?, validity)
        }
        .await;
        if commit.is_err() {
            self.store
                .record_agy_recovery(account.id, &operation, generation, stage, "retrying")
                .await?;
            self.store
                .reconcile_agy_credentials(account.id, &operation)
                .await?;
        }
        commit
    }
}
