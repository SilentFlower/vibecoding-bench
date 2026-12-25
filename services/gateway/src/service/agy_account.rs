//! 在既有账号服务中按平台适配原生凭据，CC 调用保持原路径。
use std::collections::{BTreeSet, HashMap, hash_map::Entry};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use chrono::{DateTime, Utc};
use futures_util::{StreamExt, stream};
use reqwest::Url;
use serde::Serialize;
use serde_json::{Map, Value, json};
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
use crate::model::window_anchor::{WINDOW_ANCHORS_KEY, sync_agy_window_anchors};
use crate::service::agy_contract::{AGY_ACCESS_VALIDITY_SECONDS, AgyAccessSnapshot, AgyModelId};
use crate::service::runtime_bridge::{
    AGY_MANAGEMENT_TIMEOUT, agy_capacity, agy_request, config as runtime_bridge_config,
};
use crate::service::v3_scheduling::{
    SchedulingCandidate, SchedulingRequest, now_ms, send_interval_ms,
};
use crate::service::{diagnostics, system_update};
use crate::store::account_store::AgyCredentialState;
use crate::store::cache::CacheStore;
use tokio::sync::{OwnedSemaphorePermit, Semaphore};
use tokio::time::{Instant as TokioInstant, sleep, timeout_at};

/// 活跃消费期间 AGY 共享额度的最短后台刷新冷却（60 分钟）。
pub(crate) const AGY_ACTIVE_REFRESH_COOLDOWN_SECS: u64 = 60 * 60;
/// AGY 账号 Google 资格验证失败的固定安全中文文案。
pub(crate) const AGY_ELIGIBILITY_ERROR_MESSAGE: &str = "AGY 账号需要完成 Google 资格验证";
/// AGY 账号无 Antigravity 使用资格的固定安全中文文案。
pub(crate) const AGY_INELIGIBLE_ERROR_MESSAGE: &str = "AGY 账号无 Antigravity 使用资格";
/// AGY 账号违反 Google 服务条款被停用的固定安全中文文案。
pub(crate) const AGY_TOS_DISABLED_ERROR_MESSAGE: &str = "AGY 账号违反 Google 服务条款已被停用";
const AGY_ELIGIBILITY_ERROR_CODE: &str = "eligibility_check_failed";
const AGY_VALIDATION_URL_PREFIX: &str = "https://accounts.google.com/";
const AGY_VALIDATION_URL_MAX_BYTES: usize = 2048;
const AGY_VERIFY_MAX_RESPONSE_BYTES: usize = 2 * 1024 * 1024;
const AGY_VERIFY_ERROR_MAX_BYTES: usize = 64 * 1024;
/// 已退役 1.5.9 内核生成的历史能力来源标识；刷新用量时遇到该旧快照自动补跑完整核验升级。
const AGY_RETIRED_CAPABILITY_SOURCE: &str = "agy:1.5.9:native";

/// 判断账号的能力快照是否仍停留在已退役的 1.5.9 来源。
/// @param usage_data 账号当前持久化的 `usage_data`。
/// @return 来源为已退役 `agy:1.5.9:native` 时返回 `true`。
fn agy_capability_source_retired(usage_data: &Value) -> bool {
    usage_data["capabilities"]["source"].as_str() == Some(AGY_RETIRED_CAPABILITY_SOURCE)
}

/// 提取 `capabilities.source` 中的原生 CLI 版本号（`agy:<ver>:native`）。
/// @param usage_data 账号当前持久化的 `usage_data`。
/// @return 版本号切片；格式不匹配时返回 `None`。
fn agy_capability_source_version(usage_data: &Value) -> Option<&str> {
    usage_data["capabilities"]["source"]
        .as_str()?
        .strip_prefix("agy:")?
        .strip_suffix(":native")
        .filter(|value| !value.is_empty())
}

/// 判断账号当前能力目录来源是否与编排器回执的原生内核版本一致。
/// @param usage_data 账号当前持久化的 `usage_data`。
/// @param source_version 编排器本次管理探测实际执行的原生 CLI 版本（如 `1.5.20` / `1.6.1`）。
/// @return 一致时返回 `true`。
fn agy_capability_source_matches(usage_data: &Value, source_version: &str) -> bool {
    agy_capability_source_version(usage_data) == Some(source_version)
}

/// 读取最近一次已确认的原生内核版本观测及其时间戳（用于并发切核/回滚时拦截迟到旧版本目录覆盖）。
/// @param usage_data 账号的 `usage_data` 视图。
/// @return `(版本号, 观测毫秒时间戳)`；未记录时返回 `None`。
fn agy_observed_source_version(usage_data: &Value) -> Option<(&str, i64)> {
    let quota = &usage_data["platform_quota"];
    if let Some(version) = quota["source_version"]
        .as_str()
        .filter(|value| !value.is_empty())
    {
        let observed = quota["source_observed_at_ms"]
            .as_i64()
            .or_else(|| quota["checked_at_ms"].as_i64())
            .unwrap_or(0);
        return Some((version, observed));
    }
    let version = agy_capability_source_version(usage_data)?;
    let observed = usage_data["capabilities"]["observed_at_ms"]
        .as_i64()
        .unwrap_or(0);
    Some((version, observed))
}

/// `/internal/v3/agy-auth/verify` 的结构化回执分类。
enum AgyVerifyResponse {
    /// 探测成功，返回编排器载荷。
    Ok(Value),
    /// 上游触发 Google 账号资格验证拦截，仅保留固定安全文案与经白名单校验的验证链接。
    EligibilityRequired {
        message: String,
        validation_url: Option<String>,
    },
}

/// AGY 账号原生探测结果。
enum AgyProbeOutcome {
    /// 探测成功，已更新内存对象中的平台能力与额度快照。
    Ok {
        /// 本次编排器回执是否包含共享额度（`groups`）读数。
        has_shared_quota: bool,
        /// 本次编排器实际执行的原生 CLI 版本（兼容旧编排器缺省）。
        source_version: Option<String>,
    },
    /// 探测触发 Google 账号资格验证拦截。
    EligibilityRequired {
        message: String,
        validation_url: Option<String>,
    },
}

/// 校验并归一化 Google 账号验证链接，仅允许 accounts.google.com HTTPS 白名单。
/// @param raw 待校验的原始链接。
/// @return 合规验证链接；不合规或为空时返回 None。
fn sanitize_agy_validation_url(raw: Option<&str>) -> Option<String> {
    let candidate = raw?.trim().trim_end_matches(['.', ',', ';', ')']);
    if !candidate.starts_with(AGY_VALIDATION_URL_PREFIX)
        || candidate.len() <= AGY_VALIDATION_URL_PREFIX.len()
        || candidate.len() > AGY_VALIDATION_URL_MAX_BYTES
        || candidate.chars().any(|ch| {
            ch.is_whitespace() || ch.is_control() || matches!(ch, '"' | '\'' | '<' | '>' | '\\')
        })
    {
        return None;
    }
    // 使用标准 URL 解析再次核对协议、精确域名与无端口/账密，防止畸形输入绕过前缀判断。
    let parsed = Url::parse(candidate).ok()?;
    if parsed.scheme() != "https"
        || parsed.host_str() != Some("accounts.google.com")
        || parsed.port().is_some()
        || !parsed.username().is_empty()
        || parsed.password().is_some()
    {
        return None;
    }
    Some(candidate.to_owned())
}

/// 将资格验证失败提示与可选白名单验证链接写入 `usage_data.platform_quota`，保留历史额度读数。
/// @param usage_data 账号用量 JSON。
/// @param message 固定安全错误文案。
/// @param validation_url 可选的原始验证链接（内部重新执行白名单校验）。
/// @param checked_at_ms 本次资格验证失败的观测时刻（UTC 毫秒）。
/// @return 无。
fn apply_agy_eligibility_failure(
    usage_data: &mut Value,
    message: &str,
    validation_url: Option<&str>,
    checked_at_ms: i64,
) {
    if !usage_data.is_object() {
        *usage_data = json!({"platform": "antigravity"});
    }
    let mut snapshot = usage_data
        .get("platform_quota")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    // 首次探测即遇资格验证失败时补齐最小额度结构，避免前端把空快照误显示为「未提供额度」。
    snapshot
        .entry("status".to_owned())
        .or_insert_with(|| json!("unavailable"));
    snapshot
        .entry("checked_at_ms".to_owned())
        .or_insert_with(|| json!(0));
    snapshot.insert("eligibility_error".to_owned(), json!(message));
    snapshot.insert("eligibility_checked_at_ms".to_owned(), json!(checked_at_ms));
    if let Some(url) = sanitize_agy_validation_url(validation_url) {
        snapshot.insert("validation_url".to_owned(), json!(url));
    } else {
        snapshot.remove("validation_url");
    }
    usage_data["platform_quota"] = Value::Object(snapshot);
}

/// 清除平台额度快照中持久化的资格验证失败状态与验证链接。
/// @param snapshot `platform_quota` 可变对象。
/// @return 无。
fn clear_agy_eligibility_failure(snapshot: &mut Map<String, Value>) {
    snapshot.remove("eligibility_error");
    snapshot.remove("validation_url");
    snapshot.remove("eligibility_checked_at_ms");
}

/// 调用受信编排器 `/internal/v3/agy-auth/verify`，解析正常回执或结构化资格验证拦截。
/// @param input 私有核验载荷。
/// @return 正常载荷或经白名单过滤的资格验证拦截信息。
async fn agy_verify_request(input: &Value) -> Result<AgyVerifyResponse, AppError> {
    let (base, token, client) = runtime_bridge_config()?;
    let mut response = client
        .post(format!("{base}/internal/v3/agy-auth/verify"))
        .bearer_auth(token)
        .json(input)
        .timeout(AGY_MANAGEMENT_TIMEOUT)
        .send()
        .await
        .map_err(|_| AppError::ServiceUnavailable("AGY 管理结果待核对".into()))?;
    let status = response.status();
    let max_bytes = if status.is_success() {
        AGY_VERIFY_MAX_RESPONSE_BYTES
    } else {
        AGY_VERIFY_ERROR_MAX_BYTES
    };
    if response
        .content_length()
        .is_some_and(|length| length > max_bytes as u64)
    {
        return Err(if status.is_success() {
            AppError::ServiceUnavailable("AGY 管理响应超限".into())
        } else {
            AppError::ServiceUnavailable("AGY 原生授权或凭据操作未完成，请查询原会话".into())
        });
    }
    let mut bytes = Vec::new();
    while let Some(chunk) = response.chunk().await.map_err(|_| {
        if status.is_success() {
            AppError::ServiceUnavailable("AGY 管理响应未完整接收".into())
        } else {
            AppError::ServiceUnavailable("AGY 原生授权或凭据操作未完成，请查询原会话".into())
        }
    })? {
        if bytes.len() + chunk.len() > max_bytes {
            return Err(if status.is_success() {
                AppError::ServiceUnavailable("AGY 管理响应超限".into())
            } else {
                AppError::ServiceUnavailable("AGY 原生授权或凭据操作未完成，请查询原会话".into())
            });
        }
        bytes.extend_from_slice(&chunk);
    }
    if !status.is_success() {
        // 仅当编排器返回精确错误码 eligibility_check_failed 或固定白名单额度错误时透传对应安全文案。
        if let Ok(body) = serde_json::from_slice::<Value>(&bytes) {
            if body["error_code"].as_str() == Some(AGY_ELIGIBILITY_ERROR_CODE) {
                return Ok(AgyVerifyResponse::EligibilityRequired {
                    message: AGY_ELIGIBILITY_ERROR_MESSAGE.to_owned(),
                    validation_url: sanitize_agy_validation_url(body["validation_url"].as_str()),
                });
            }
            if let Some(detail) = body["detail"]
                .as_str()
                .filter(|value| matches!(*value, "AGY 平台额度读取失败" | "AGY 访问凭据有效期不足"))
            {
                return Err(AppError::ServiceUnavailable(detail.to_owned()));
            }
        }
        return Err(AppError::ServiceUnavailable(
            "AGY 原生授权或凭据操作未完成，请查询原会话".into(),
        ));
    }
    serde_json::from_slice(&bytes)
        .map(AgyVerifyResponse::Ok)
        .map_err(|_| AppError::ServiceUnavailable("AGY 管理响应格式无效".into()))
}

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
    /// 仅用于不持主会话锁的辅助轮（如 `away_summary` / `suggestion`）按主会话绑定做只读软亲和选号，
    /// 命中时优先落到持有本地检查点的账号，但不写入、续租或占用 `gateway_session_bindings`。
    pub preferred_session_key: Option<&'a str>,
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
    let mut document = json!({"auth_method":"consumer","id_token_email":account.email,"token":{
        "access_token":account.access_token,"refresh_token":account.refresh_token,"token_type":"Bearer",
        "expiry":expiry.to_rfc3339(),"expires_in":(expiry-Utc::now()).num_seconds().max(0)}});
    if account.usage_data["oauth_unified"] == true {
        document["unified"] = json!(true);
    }
    Ok(document)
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
    if let Some(unified) = value.get("unified").and_then(Value::as_bool) {
        if unified {
            if !account.usage_data.is_object() {
                account.usage_data = json!({"platform": "antigravity"});
            }
            account.usage_data["oauth_unified"] = json!(true);
        } else if let Some(obj) = account.usage_data.as_object_mut() {
            obj.remove("oauth_unified");
        }
    }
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
    // 原生凭据续期不查询平台额度，保留最近一次管理侧读数、周期重锚状态以及 Unified OAuth / 初始内核预设标记。
    let mut usage = json!({"platform":"antigravity","capabilities":capabilities});
    for key in [
        "platform_quota",
        "oauth_unified",
        "initial_kernel_preset",
        WINDOW_ANCHORS_KEY,
    ] {
        if let Some(value) = account.usage_data.get(key) {
            usage[key] = value.clone();
        }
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

    /// 排除刚进入滚动排空租约的账号后重选健康同组 AGY 账号。
    /// @param request 本次请求的令牌、模型、归属和截止时间。@param excluded 已知排空中的账号 ID 列表。
    /// @return 实际档位、账号和调度租约。
    pub(crate) async fn select_agy_smart_excluding_draining(
        &self,
        request: AgySelectionRequest<'_>,
        excluded: &[i64],
    ) -> Result<(usize, Account, SchedulingRequest), AppError> {
        self.select_agy_smart_excluding(request, excluded, true).await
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
            preferred_session_key,
            models,
            streaming,
            ..
        } = *request;
        // 主会话查找会替活跃请求续租。辅助轮只读有效行，避免复活过期绑定。
        let binding = match (session_key, preferred_session_key) {
            (None, Some(key)) => {
                self.selection_scheduler
                    .store
                    .binding(key, now_ms())
                    .await?
            }
            _ => self.selection_scheduler.lookup_binding(session_key).await?,
        };
        let mut tier = None;
        let mut candidates = Vec::new();
        let mut refreshing = None;
        let mut leased_fallbacks: Vec<(usize, Account, Option<AgyCredentialState>, bool)> =
            Vec::new();
        let now = Utc::now();
        let mut quota_depleted = false;
        let mut usage_limit_reached = false;
        let mut bound_paused = false;
        let mut eligible_normal = Vec::new();
        for AgyCandidate {
            model_index: index,
            account,
            refresh,
        } in accounts
        {
            let bound = binding
                .as_ref()
                .is_some_and(|bound| bound.account_id == account.id);
            let control = self.work_controls.snapshot(account.id).await?;
            if !control.api_accepting || !control.work_enabled {
                // 与 Claude 粘性策略保持一致：原绑定账号暂停接单时优先切往其他健康候选，仅无备选时拒绝；
                // 软亲和辅助轮（session_key=None）不将主账号暂停记为硬绑定拒绝。
                if bound && session_key.is_some() {
                    bound_paused = true;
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
            // 非固定回执归属的请求优先避开正持有排他维护/滚动租约的账号（含打破粘性），仅无健康备选时回退。
            if request.receipt_account.is_none()
                && self.account_has_exclusive_lease(account.id).await
            {
                leased_fallbacks.push((index, account, refresh, bound));
            } else {
                eligible_normal.push((index, account, refresh, bound));
            }
        }
        // 第一轮评估无排他租约的健康候选，仅当全池候选均持有排他租约时复用同一构造逻辑回退。
        for pass in [eligible_normal, leased_fallbacks] {
            if tier.is_some() || refreshing.is_some() {
                break;
            }
            for (index, account, refresh, bound) in pass {
                if tier.is_some_and(|first| first != index) {
                    break;
                }
                if bound {
                    if let Some(state) = refresh {
                        if session_key.is_some() {
                            return Ok(AgySelection::Refreshing(account.id, state));
                        }
                        // 软亲和辅助轮不因主账号刷新中而阻塞，继续考察其他就绪账号，无就绪账号时再等待刷新。
                        refreshing.get_or_insert(AgySelection::Refreshing(account.id, state));
                        continue;
                    }
                    // 既有会话在绑定账号等并发和 RPM，临时负载不应造成换号；
                    // 软亲和（session_key=None）仅借用只读绑定优先同账号落地，不写入/持有持久会话绑定。
                    let req = self.begin_agy_scheduling(session_key, &models[index], streaming);
                    req.selected(&account, binding.filter(|_| session_key.is_some()));
                    return Ok(AgySelection::Ready(index, account, req));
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
            if bound_paused {
                return Err(AppError::ServiceUnavailable("原会话账号暂停接单".into()));
            }
            return Err(AppError::ServiceUnavailable(
                "没有支持该模型的AGY账号".into(),
            ));
        };
        let request = self.begin_agy_scheduling(session_key, &models[index], streaming);
        let account =
            self.selection_scheduler
                .choose(candidates, &request, DEFAULT_REQUEST_SLOT_UNITS)?;
        request.selected(&account, binding.filter(|_| session_key.is_some()));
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
            // PDF 在 V2 内核内统一渲染为 PNG 走视觉附件通道，故按模型的 image/png 视觉能力准入。
            let mime = if input == "application/pdf" || (input == "image/gif" && gif_frames) {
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
        match self.probe_agy_account(account, false).await? {
            AgyProbeOutcome::Ok { .. } => Ok(()),
            AgyProbeOutcome::EligibilityRequired { message, .. } => {
                Err(AppError::ServiceUnavailable(message))
            }
        }
    }

    async fn probe_agy_account(
        &self,
        account: &mut Account,
        quota_only: bool,
    ) -> Result<AgyProbeOutcome, AppError> {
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
        } else if !quota_only {
            // 1.5.20 退役后，新建 AGY 账号首验统一走 1.6.1。
            payload["source_version"] = json!("1.6.1");
        }
        if quota_only {
            payload["quota_only"] = json!(true);
        }
        let result = match agy_verify_request(&payload).await? {
            AgyVerifyResponse::Ok(value) => value,
            AgyVerifyResponse::EligibilityRequired {
                message,
                validation_url,
            } => {
                return Ok(AgyProbeOutcome::EligibilityRequired {
                    message,
                    validation_url,
                });
            }
        };
        if !quota_only || result.get("email_address").is_some() {
            verify_identity(account, &result)?;
        }
        if let Some(capabilities) = result.get("capabilities").filter(|value| value.is_object()) {
            apply_capabilities(account, capabilities);
        }
        let source_version = result
            .get("source_version")
            .and_then(Value::as_str)
            .filter(|value| !value.is_empty())
            .or_else(|| {
                result
                    .get("capabilities")
                    .and_then(|value| value["source"].as_str())
                    .and_then(|source| source.strip_prefix("agy:")?.strip_suffix(":native"))
                    .filter(|value| !value.is_empty())
            })
            .map(str::to_owned);
        let mut has_shared_quota = false;
        if let Some(reading) = result["platform_quota"].as_object() {
            has_shared_quota = reading.get("groups").is_some_and(Value::is_object);
            let mut snapshot = account.usage_data["platform_quota"]
                .as_object()
                .cloned()
                .unwrap_or_default();
            // 共享额度和单模型额度独立刷新，缺失的部分继续保留上次观测。
            snapshot.extend(reading.clone());
            if let Some(version) = source_version.as_deref() {
                let source_observed_at_ms = result
                    .get("source_observed_at_ms")
                    .and_then(Value::as_i64)
                    .or_else(|| reading.get("checked_at_ms").and_then(Value::as_i64))
                    .or_else(|| result["capabilities"]["observed_at_ms"].as_i64())
                    .unwrap_or_else(|| Utc::now().timestamp_millis());
                snapshot.insert("source_version".into(), json!(version));
                snapshot.insert("source_observed_at_ms".into(), json!(source_observed_at_ms));
            }
            // 仅在实际读到共享额度（groups）且状态非不可用时自动清除历史资格验证错误与旧验证链接，
            // 避免仅含单模型额度的 partial 回执误清资格提示；Google 服务条款停用仅阻断推理，保留至人工启用。
            if has_shared_quota
                && reading.get("status").and_then(Value::as_str) != Some("unavailable")
                && snapshot.get("eligibility_error").and_then(Value::as_str)
                    != Some(AGY_TOS_DISABLED_ERROR_MESSAGE)
            {
                clear_agy_eligibility_failure(&mut snapshot);
            }
            account.usage_data["platform_quota"] = Value::Object(snapshot);
        }
        Ok(AgyProbeOutcome::Ok {
            has_shared_quota,
            source_version,
        })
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
            let Ok(Some(_update_activity)) = system_update::background_admission() else {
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

    /// 校验并归一化 AGY Google 账号验证链接，供在线请求诊断与刷新路径共用同一白名单。
    /// @param raw 待校验的原始链接。
    /// @return 合规验证链接；不合规或为空时返回 None。
    pub(crate) fn sanitize_agy_validation_url(raw: Option<&str>) -> Option<String> {
        sanitize_agy_validation_url(raw)
    }

    /// 仅当 AGY 账号当前凭据代次未变化时，将资格或条款停用提示与可选白名单验证链接持久化到 `usage_data.platform_quota`。
    /// @param id 目标 AGY 账号 ID。
    /// @param generation 触发失败事件对应的凭据代次。
    /// @param message 固定安全中文提示文案。
    /// @param validation_url 可选的原始 Google 验证链接（内部重新执行白名单校验）。
    /// @return 本次是否实际落盘。
    pub(crate) async fn record_agy_eligibility_if_current_generation(
        &self,
        id: i64,
        generation: i64,
        message: &str,
        validation_url: Option<&str>,
    ) -> Result<bool, AppError> {
        let (key, owner) = self.acquire_oauth_credential_lock(id).await?;
        let result = async {
            let state_now = self.store.agy_credential_state(id).await?;
            let current = self.store.get_by_id(id).await?;
            if !current.is_antigravity() || state_now.generation != generation {
                return Ok(false);
            }
            let mut usage = current.usage_data.clone();
            apply_agy_eligibility_failure(
                &mut usage,
                message,
                validation_url,
                Utc::now().timestamp_millis(),
            );
            self.store.update_usage(id, &usage.to_string()).await?;
            Ok(true)
        }
        .await;
        self.cache.release_lock(&key, &owner).await;
        result
    }

    /// 在已持有账号凭据锁的前提下清理 `usage_data.platform_quota` 中的历史资格/条款停用提示。
    /// @param id 目标账号 ID。
    /// @return 清理完成。
    async fn clear_agy_eligibility_locked(&self, id: i64) -> Result<(), AppError> {
        let current = self.store.get_by_id(id).await?;
        let has_notice = current.is_antigravity()
            && current.usage_data["platform_quota"]
                .as_object()
                .is_some_and(|snapshot| {
                    snapshot.contains_key("eligibility_error")
                        || snapshot.contains_key("validation_url")
                        || snapshot.contains_key("eligibility_checked_at_ms")
                });
        if !has_notice {
            return Ok(());
        }
        let mut usage = current.usage_data.clone();
        if let Some(snapshot) = usage
            .get_mut("platform_quota")
            .and_then(Value::as_object_mut)
        {
            clear_agy_eligibility_failure(snapshot);
            self.store.update_usage(id, &usage.to_string()).await?;
        }
        Ok(())
    }

    /// 人工重新启用 AGY 账号时清理 `usage_data.platform_quota` 中的历史资格/条款停用提示。
    /// @param id 目标账号 ID。
    /// @return 清理完成。
    pub(super) async fn clear_agy_eligibility_if_present(&self, id: i64) -> Result<(), AppError> {
        let initial = self.store.get_by_id(id).await?;
        let has_notice = initial.is_antigravity()
            && initial.usage_data["platform_quota"]
                .as_object()
                .is_some_and(|snapshot| {
                    snapshot.contains_key("eligibility_error")
                        || snapshot.contains_key("validation_url")
                        || snapshot.contains_key("eligibility_checked_at_ms")
                });
        if !has_notice {
            return Ok(());
        }
        let (key, owner) = self.acquire_oauth_credential_lock(id).await?;
        let result = self.clear_agy_eligibility_locked(id).await;
        self.cache.release_lock(&key, &owner).await;
        result
    }

    /// 按需刷新 AGY 账号平台额度或完整能力目录；常规刷新在已有模型映射且来源非已退役 1.5.9 时走轻量 `/usage`。
    /// @param id 原账号。
    /// @param force_full_verify 为 `true` 时强制执行完整核验，刷新模型目录、能力来源与额度。
    /// @return 同次持久化的用量与能力视图。
    pub(super) async fn refresh_agy_usage(
        &self,
        id: i64,
        force_full_verify: bool,
    ) -> Result<Value, AppError> {
        let state = self.store.agy_credential_state(id).await?;
        let mut account = self.store.get_by_id(id).await?;
        let original_proxy = account.proxy_url.clone();
        let has_catalog = account.usage_data["capabilities"]["model_mappings"]
            .as_object()
            .is_some_and(|mapped| !mapped.is_empty());
        // 「测试连接」、缺失模型映射，或能力快照仍停留在已退役的 1.5.9 来源时补跑完整核验，
        // 避免历史账号一直停在 1.5.9 快照或无法手动拉取新模型目录。
        let quota_only = !force_full_verify
            && has_catalog
            && !agy_capability_source_retired(&account.usage_data);
        let probe_started_at_ms = Utc::now().timestamp_millis();
        let outcome = match self.probe_agy_account(&mut account, quota_only).await? {
            AgyProbeOutcome::Ok {
                has_shared_quota: false,
                ..
            } if !quota_only => {
                // 完整核验经 LS RPC 读取额度，不走轻量 CLI `/usage` 的资格验证错误解析；
                // 未取得共享额度（含 unavailable 或仅含 models 的 partial）时补跑一次 `quota_only=true`，
                // 既保留结构化资格验证拦截与验证链接提取路径，也可补读共享额度。
                self.probe_agy_account(&mut account, true).await?
            }
            AgyProbeOutcome::Ok {
                has_shared_quota: first_has_shared,
                source_version: Some(ref version),
            } if quota_only && !agy_capability_source_matches(&account.usage_data, version) => {
                // 账号内核已切换（如 1.5.20 <-> 1.6.1），轻量 `/usage` 已带回最新共享额度；
                // 自动补跑一次完整核验同步新内核的模型目录、媒体能力与能力来源标识。
                let follow_up = self.probe_agy_account(&mut account, false).await?;
                if first_has_shared
                    && let Some(snapshot) = account.usage_data["platform_quota"].as_object_mut()
                    && snapshot.get("groups").is_some_and(Value::is_object)
                    && matches!(
                        snapshot.get("status").and_then(Value::as_str),
                        Some("partial" | "unavailable")
                    )
                {
                    snapshot.insert("status".into(), json!("ok"));
                }
                follow_up
            }
            other => other,
        };
        let (key, owner) = self.acquire_oauth_credential_lock(id).await?;
        let result = async {
            // 网络等待留在锁外，提交前在单次查询内同时获取权威账号与原始 usage_data 文本，
            // 避免两次读取间隙被其他网关写入手动重锚后发生误覆盖。
            let state_now = self.store.agy_credential_state(id).await?;
            let (current, current_raw_usage) = self.store.get_by_id_with_raw_usage(id).await?;
            if state_now.phase != "ready"
                || state_now.generation != state.generation
                || current.access_token != account.access_token
                || current.proxy_url != original_proxy
            {
                return Err(AppError::ServiceUnavailable(
                    "账号凭据或出口已更新，请重新刷新".into(),
                ));
            }
            if let AgyProbeOutcome::EligibilityRequired {
                message,
                validation_url,
            } = outcome
            {
                // 若在本次探测开始之后已有并发成功刷新写入更新的额度读数，则不以迟到失败覆盖；
                // 使用带 ready 代次校验的 CAS 写入，避免双网关并发手动重锚被全量写回抹除。
                let mut cur_account = current;
                let mut cur_raw = current_raw_usage;
                let mut cur_gen = state_now.generation;
                for attempt in 0..3 {
                    let current_checked = cur_account.usage_data["platform_quota"]["checked_at_ms"]
                        .as_i64()
                        .unwrap_or(0);
                    if current_checked > probe_started_at_ms {
                        break;
                    }
                    let mut updated_usage = cur_account.usage_data.clone();
                    apply_agy_eligibility_failure(
                        &mut updated_usage,
                        &message,
                        validation_url.as_deref(),
                        Utc::now().timestamp_millis(),
                    );
                    if self
                        .store
                        .compare_and_swap_usage(
                            id,
                            &cur_raw,
                            &updated_usage.to_string(),
                            Some(Utc::now()),
                            Some(cur_gen),
                        )
                        .await?
                    {
                        break;
                    }
                    if attempt == 2 {
                        break;
                    }
                    let refreshed_state = self.store.agy_credential_state(id).await?;
                    let (reloaded, reloaded_raw) = self.store.get_by_id_with_raw_usage(id).await?;
                    if refreshed_state.phase != "ready"
                        || refreshed_state.generation != state.generation
                        || reloaded.access_token != account.access_token
                        || reloaded.proxy_url != original_proxy
                    {
                        break;
                    }
                    cur_account = reloaded;
                    cur_raw = reloaded_raw;
                    cur_gen = refreshed_state.generation;
                }
                return Err(AppError::ServiceUnavailable(message));
            }
            let current_cap_observed = current.usage_data["capabilities"]["observed_at_ms"]
                .as_i64()
                .unwrap_or(0);
            let next_cap_observed = account.usage_data["capabilities"]["observed_at_ms"]
                .as_i64()
                .unwrap_or(0);
            let current_source = agy_observed_source_version(&current.usage_data)
                .map(|(ver, ts)| (ver.to_owned(), ts));
            let next_source = agy_observed_source_version(&account.usage_data)
                .map(|(ver, ts)| (ver.to_owned(), ts));
            let latest_source = match (&current_source, &next_source) {
                (Some((cur_ver, cur_ts)), Some((next_ver, next_ts))) => {
                    if *cur_ts >= *next_ts {
                        Some((cur_ver.clone(), *cur_ts))
                    } else {
                        Some((next_ver.clone(), *next_ts))
                    }
                }
                (Some(cur), None) => Some(cur.clone()),
                (None, Some(next)) => Some(next.clone()),
                (None, None) => None,
            };
            // 并发切核/回滚时，以选核时刻最新的版本观测为准；凡能力目录版本与最新选核版本冲突即视为过期，
            // 即使迟到完整核验在 LS 就绪后生成的 capabilities.observed_at_ms 更晚，也不得反向覆盖。
            let current_cap_conflicts = latest_source
                .as_ref()
                .is_some_and(|(ver, _)| !agy_capability_source_matches(&current.usage_data, ver));
            let next_cap_conflicts = latest_source
                .as_ref()
                .is_some_and(|(ver, _)| !agy_capability_source_matches(&account.usage_data, ver));
            if (next_cap_conflicts && !current_cap_conflicts)
                || (!(current_cap_conflicts && !next_cap_conflicts)
                    && current_cap_observed > next_cap_observed)
            {
                account.usage_data["capabilities"] = current.usage_data["capabilities"].clone();
            }
            // 能力快照、额度元数据以及 groups/models 两个独立额度源分别按各自观测时间择新合并，
            // 即使目录探测暂时不可用或并发轻量刷新推进了共享额度，也不会丢弃较新的单模型额度读数。
            let current_quota = &current.usage_data["platform_quota"];
            let next_quota = &account.usage_data["platform_quota"];
            let mut merged_quota = if current_quota["checked_at_ms"].as_i64()
                > next_quota["checked_at_ms"].as_i64()
            {
                current_quota.clone()
            } else {
                next_quota.clone()
            };
            if let Some((ver, ts)) = latest_source.as_ref()
                && let Some(obj) = merged_quota.as_object_mut()
                && (current_quota.get("source_version").is_some()
                    || next_quota.get("source_version").is_some())
            {
                obj.insert("source_version".into(), json!(ver));
                obj.insert("source_observed_at_ms".into(), json!(*ts));
            }
            for source in ["groups", "models"] {
                let current_source_val = &current_quota[source];
                let next_source_val = &next_quota[source];
                let latest = if source == "models" && next_cap_conflicts && !current_cap_conflicts {
                    current_source_val
                } else if source == "models" && current_cap_conflicts && !next_cap_conflicts {
                    next_source_val
                } else if current_source_val["observed_at_ms"].as_i64()
                    >= next_source_val["observed_at_ms"].as_i64()
                {
                    current_source_val
                } else {
                    next_source_val
                };
                if !latest.is_null() {
                    merged_quota[source] = latest.clone();
                } else if source == "models"
                    && (next_cap_conflicts != current_cap_conflicts)
                    && let Some(obj) = merged_quota.as_object_mut()
                {
                    obj.remove("models");
                }
            }
            let groups_advanced = next_quota["groups"]["observed_at_ms"]
                .as_i64()
                .is_some_and(|next_ms| {
                    next_ms > 0
                        && next_ms
                            > current_quota["groups"]["observed_at_ms"]
                                .as_i64()
                                .unwrap_or(0)
                });
            account.usage_data["platform_quota"] = merged_quota;
            // 保留最新权威账号上的凭据标记与周期重锚状态，避免并发重授、清标或手动重锚被旧快照回写覆盖。
            if let Some(obj) = account.usage_data.as_object_mut() {
                for key in ["oauth_unified", "initial_kernel_preset", WINDOW_ANCHORS_KEY] {
                    match current.usage_data.get(key) {
                        Some(val) => {
                            obj.insert(key.to_owned(), val.clone());
                        }
                        None => {
                            obj.remove(key);
                        }
                    }
                }
            }
            if groups_advanced {
                let merged_groups = account.usage_data["platform_quota"]["groups"].clone();
                sync_agy_window_anchors(
                    &mut account.usage_data,
                    &current.usage_data,
                    &merged_groups,
                );
            }
            if account.usage_data == current.usage_data {
                return Ok(current.usage_data);
            }
            let updated = self
                .store
                .compare_and_swap_usage(
                    id,
                    &current_raw_usage,
                    &account.usage_data.to_string(),
                    Some(Utc::now()),
                    Some(state_now.generation),
                )
                .await?;
            if !updated {
                return Err(AppError::ServiceUnavailable(
                    "账号凭据或出口已更新，请重新刷新".into(),
                ));
            }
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
            "agy_v2_preserve_client_context",
            "agy_keep_model_identity",
            "agy_keep_git_attribution",
            "agy_keep_token_budget",
            "agy_keep_builtin_claude_skills",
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
            // 手工替换 refresh_token 视为引入非 Unified 凭据：清除本地标记并向 prepare 显式传入 unified=false，
            // 确保正常提交与网关重启后按回执对账两条路径均一致清标；仅改代理保留原标记。
            let refresh_token_replaced = fields.contains_key("refresh_token")
                && candidate.refresh_token != current.refresh_token;
            if refresh_token_replaced
                && let Some(obj) = candidate.usage_data.as_object_mut()
            {
                obj.remove("oauth_unified");
            }
            let mut document = native_document(&candidate)?;
            if refresh_token_replaced {
                document["unified"] = json!(false);
            }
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
            if candidate.status == AccountStatus::Active {
                // 编辑界面切换为 active 时与独立启用按钮保持一致：清空 disable_reason、限流时间与历史资格停用提示。
                self.store.enable_account(id).await?;
                if let Err(error) = self.clear_agy_eligibility_locked(id).await {
                    tracing::warn!(
                        account_id = id,
                        %error,
                        "AGY 账号编辑启用后清理历史资格或条款停用提示失败"
                    );
                }
            } else {
                self.store.update_status(id, candidate.status).await?;
            }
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
        .await
        .map_err(|_| AppError::AgyCredentialRefreshFailed);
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

#[cfg(test)]
mod eligibility_tests {
    use std::env::{current_exe, set_var, var_os};
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::{Arc, Mutex};
    use std::time::Duration;

    use axum::Json;
    use axum::Router;
    use axum::http::StatusCode;
    use axum::response::IntoResponse;
    use axum::routing::post;
    use axum::serve;
    use chrono::{TimeDelta, Utc};
    use serde_json::{Value, from_value, json};
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use tokio::net::TcpListener;
    use tokio::process::Command;
    use tokio::sync::Notify;
    use tokio::time::timeout;

    use super::{
        AGY_ELIGIBILITY_ERROR_MESSAGE, AGY_TOS_DISABLED_ERROR_MESSAGE,
        apply_agy_eligibility_failure, clear_agy_eligibility_failure, sanitize_agy_validation_url,
    };
    use crate::error::AppError;
    use crate::model::account::Account;
    use crate::service::account::AccountService;
    use crate::store::account_store::AccountStore;
    use crate::store::db::migrate;
    use crate::store::memory::MemoryStore;
    use crate::store::settings_store::SettingsStore;

    /// 验证链接白名单工具与快照读写：仅放行 accounts.google.com HTTPS 链接并保留历史额度读数。
    #[test]
    fn agy_account_validation_url_sanitizer_and_snapshot_helpers() {
        assert_eq!(
            sanitize_agy_validation_url(Some(
                " https://accounts.google.com/v3/signin/continue?plt=TEST_123. "
            )),
            Some("https://accounts.google.com/v3/signin/continue?plt=TEST_123".into())
        );
        for invalid in [
            None,
            Some(""),
            Some("https://accounts.google.com/"),
            Some("https://accounts.google.com/."),
            Some("javascript:alert(1)"),
            Some("http://accounts.google.com/v3/signin/continue?plt=PLAIN"),
            Some("https://accounts.google.com.evil.test/v3/signin/continue?plt=SPOOF"),
            Some("https://evil.example.test/verify"),
            Some("https://accounts.google.com/v3/signin?plt=A\nB"),
            Some("https://accounts.google.com/v3/signin?plt=A\u{0000}B"),
            Some("https://accounts.google.com/v3/signin?plt=A\"B"),
        ] {
            assert!(
                sanitize_agy_validation_url(invalid).is_none(),
                "应拒绝不合规链接: {invalid:?}"
            );
        }
        let oversized = format!("https://accounts.google.com/{}", "a".repeat(2048));
        assert!(sanitize_agy_validation_url(Some(&oversized)).is_none());

        // 首次空快照写入资格错误：自动补齐基础元数据且按白名单过滤链接。
        let mut empty = json!({});
        apply_agy_eligibility_failure(
            &mut empty,
            AGY_ELIGIBILITY_ERROR_MESSAGE,
            Some("https://accounts.google.com/v3/signin/continue?plt=FIRST"),
            1797000001000,
        );
        assert_eq!(
            empty["platform_quota"]["eligibility_error"],
            AGY_ELIGIBILITY_ERROR_MESSAGE
        );
        assert_eq!(
            empty["platform_quota"]["validation_url"],
            "https://accounts.google.com/v3/signin/continue?plt=FIRST"
        );
        assert_eq!(
            empty["platform_quota"]["eligibility_checked_at_ms"],
            1797000001000_i64
        );
        assert_eq!(empty["platform_quota"]["status"], "unavailable");
        assert_eq!(empty["platform_quota"]["checked_at_ms"], 0);

        // 保留已有 groups/models 读数，并在非法链接输入时清除旧 validation_url。
        let mut with_quota = json!({
            "platform": "antigravity",
            "platform_quota": {
                "status": "ok",
                "checked_at_ms": 1797000000000_i64,
                "groups": {"observed_at_ms": 1797000000000_i64, "items": [{"name": "Gemini Models", "windows": []}]},
                "models": {"observed_at_ms": 1797000000000_i64, "items": [{"model": "gemini-3-pro", "remaining_fraction": 0.5, "reset_at": null}]},
                "validation_url": "https://accounts.google.com/old"
            }
        });
        apply_agy_eligibility_failure(
            &mut with_quota,
            AGY_ELIGIBILITY_ERROR_MESSAGE,
            Some("javascript:alert(1)"),
            1797000002000,
        );
        assert_eq!(
            with_quota["platform_quota"]["groups"]["items"][0]["name"],
            "Gemini Models"
        );
        assert_eq!(
            with_quota["platform_quota"]["models"]["items"][0]["model"],
            "gemini-3-pro"
        );
        assert!(with_quota["platform_quota"].get("validation_url").is_none());

        clear_agy_eligibility_failure(
            with_quota["platform_quota"].as_object_mut().unwrap(),
        );
        assert!(with_quota["platform_quota"].get("eligibility_error").is_none());
        assert!(with_quota["platform_quota"].get("validation_url").is_none());
        assert!(
            with_quota["platform_quota"]
                .get("eligibility_checked_at_ms")
                .is_none()
        );
        assert_eq!(
            with_quota["platform_quota"]["groups"]["items"][0]["name"],
            "Gemini Models"
        );
    }

    /// 端到端验证 refresh_agy_usage 持久化资格验证错误与链接、拦截非法链接、及成功刷新后自动清除。
    #[tokio::test]
    async fn agy_account_refresh_persists_eligibility_and_clears_on_recovery() {
        if var_os("CCGW_AGY_ELIGIBILITY_TEST").is_none() {
            let output = timeout(
                Duration::from_secs(20),
                Command::new(current_exe().unwrap())
                    .args([
                        "--exact",
                        "service::account::agy_account::eligibility_tests::agy_account_refresh_persists_eligibility_and_clears_on_recovery",
                        "--nocapture",
                    ])
                    .env("CCGW_AGY_ELIGIBILITY_TEST", "1")
                    .output(),
            )
            .await
            .expect("子进程测试超时")
            .expect("启动子进程失败");
            assert!(
                output.status.success(),
                "子进程失败:\nstdout={}\nstderr={}",
                String::from_utf8_lossy(&output.stdout),
                String::from_utf8_lossy(&output.stderr)
            );
            return;
        }

        let responses: Arc<Mutex<Vec<(StatusCode, Value)>>> = Arc::new(Mutex::new(vec![
            (
                StatusCode::BAD_GATEWAY,
                json!({
                    "detail": "AGY 账号需要完成 Google 资格验证",
                    "error_code": "eligibility_check_failed",
                    "validation_url": "https://accounts.google.com/v3/signin/continue?plt=SYNTHETIC_OK"
                }),
            ),
            (
                StatusCode::BAD_GATEWAY,
                json!({
                    "detail": "raw leaked detail",
                    "error_code": "eligibility_check_failed",
                    "validation_url": "javascript:alert(1)"
                }),
            ),
            (
                StatusCode::OK,
                json!({
                    "platform_quota": {
                        "status": "ok",
                        "checked_at_ms": Utc::now().timestamp_millis() + 60_000,
                        "groups": {
                            "observed_at_ms": Utc::now().timestamp_millis() + 60_000,
                            "items": [{
                                "name": "Gemini Models",
                                "windows": [{
                                    "id": "gemini-5h",
                                    "period": "5h",
                                    "remaining_fraction": 0.9,
                                    "reset_at": null
                                }]
                            }]
                        }
                    }
                }),
            ),
            (
                StatusCode::OK,
                json!({
                    "platform_quota": {
                        "status": "ok",
                        "checked_at_ms": Utc::now().timestamp_millis() + 120_000,
                        "groups": {
                            "observed_at_ms": Utc::now().timestamp_millis() + 120_000,
                            "items": [{
                                "name": "Gemini Models",
                                "windows": [{
                                    "id": "gemini-5h",
                                    "period": "5h",
                                    "remaining_fraction": 0.95,
                                    "reset_at": null
                                }]
                            }]
                        }
                    }
                }),
            ),
        ]));
        let state_responses = responses.clone();
        let app = Router::new().route(
            "/internal/v3/agy-auth/verify",
            post(move || {
                let queue = state_responses.clone();
                async move {
                    let (status, body) = queue.lock().unwrap().remove(0);
                    (status, Json(body)).into_response()
                }
            }),
        );
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            let _ = serve(listener, app).await;
        });

        // 仅在独立隔离的子进程中设置编排器连接环境变量。
        unsafe {
            set_var("V3_RUNTIME_URL", format!("http://{addr}"));
            set_var("V3_INTERNAL_TOKEN", "synthetic-agy-internal-token-1234567890");
        }

        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        let store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
        let cache = Arc::new(MemoryStore::new());
        let settings_store = Arc::new(SettingsStore::new(pool));
        let svc = Arc::new(AccountService::new(store.clone(), cache, settings_store));

        let old_observed = Utc::now().timestamp_millis() - 120_000;
        let mut account: Account = from_value(json!({
            "id": 0,
            "name": "agy-elig",
            "email": "elig@example.test",
            "platform": "antigravity",
            "auth_type": "oauth",
            "status": "active",
            "access_token": "synthetic-at",
            "refresh_token": "synthetic-rt",
            "device_id": "synthetic-device",
            "canonical_env": {},
            "canonical_prompt_env": {},
            "canonical_process": {},
            "billing_mode": "strip",
            "created_at": "2026-11-21T00:00:00Z",
            "updated_at": "2026-11-21T00:00:00Z"
        }))
        .unwrap();
        account.expires_at = Some(Utc::now() + TimeDelta::hours(1));
        account.usage_data = json!({
            "platform": "antigravity",
            "capabilities": {
                "observed_at_ms": old_observed,
                "model_mappings": {"gemini-3-pro": "MODEL_PLACEHOLDER_M1"}
            },
            "platform_quota": {
                "status": "ok",
                "checked_at_ms": old_observed,
                "groups": {
                    "observed_at_ms": old_observed,
                    "items": [{
                        "name": "Gemini Models",
                        "windows": [{
                            "id": "gemini-5h",
                            "period": "5h",
                            "remaining_fraction": 0.4,
                            "reset_at": null
                        }]
                    }]
                }
            }
        });
        store.create(&mut account).await.unwrap();

        // 1. 首次刷新触发资格验证失败（含合规链接）：返回固定安全错误，且将提示与链接落盘并保留历史读数。
        let first_err = svc.refresh_agy_usage(account.id, false).await.unwrap_err();
        assert!(matches!(
            first_err,
            AppError::ServiceUnavailable(ref msg) if msg == AGY_ELIGIBILITY_ERROR_MESSAGE
        ));
        let after_first = store.get_by_id(account.id).await.unwrap();
        let pq1 = &after_first.usage_data["platform_quota"];
        assert_eq!(pq1["eligibility_error"], AGY_ELIGIBILITY_ERROR_MESSAGE);
        assert_eq!(
            pq1["validation_url"],
            "https://accounts.google.com/v3/signin/continue?plt=SYNTHETIC_OK"
        );
        assert!(pq1["eligibility_checked_at_ms"].as_i64().unwrap_or(0) > 0);
        assert_eq!(
            pq1["groups"]["items"][0]["windows"][0]["remaining_fraction"],
            0.4
        );

        // 2. 再次失败且返回非法 javascript: 链接：文案仍固定安全，非法链接被过滤不落盘。
        let second_err = svc.refresh_agy_usage(account.id, false).await.unwrap_err();
        assert!(matches!(
            second_err,
            AppError::ServiceUnavailable(ref msg) if msg == AGY_ELIGIBILITY_ERROR_MESSAGE
        ));
        let after_second = store.get_by_id(account.id).await.unwrap();
        let pq2 = &after_second.usage_data["platform_quota"];
        assert_eq!(pq2["eligibility_error"], AGY_ELIGIBILITY_ERROR_MESSAGE);
        assert!(pq2.get("validation_url").is_none());

        // 3. 验证通过后刷新成功：自动清除资格验证错误、验证链接与检查时间，并写入最新读数。
        let recovered = svc.refresh_agy_usage(account.id, false).await.unwrap();
        let pq3 = &recovered["platform_quota"];
        assert!(pq3.get("eligibility_error").is_none());
        assert!(pq3.get("validation_url").is_none());
        assert!(pq3.get("eligibility_checked_at_ms").is_none());
        assert_eq!(
            pq3["groups"]["items"][0]["windows"][0]["remaining_fraction"],
            0.9
        );
        let stored_recovered = store.get_by_id(account.id).await.unwrap();
        assert!(
            stored_recovered.usage_data["platform_quota"]
                .get("eligibility_error")
                .is_none()
        );

        // 4. 按代次写入资格验证链接：旧代次被忽略，当前代次成功持久化。
        let state = store.agy_credential_state(account.id).await.unwrap();
        assert!(
            !svc.record_agy_eligibility_if_current_generation(
                account.id,
                state.generation + 99,
                AGY_ELIGIBILITY_ERROR_MESSAGE,
                Some("https://accounts.google.com/v3/signin/continue?plt=STALE"),
            )
            .await
            .unwrap()
        );
        assert!(
            svc.record_agy_eligibility_if_current_generation(
                account.id,
                state.generation,
                AGY_ELIGIBILITY_ERROR_MESSAGE,
                Some("https://accounts.google.com/v3/signin/continue?plt=CURRENT"),
            )
            .await
            .unwrap()
        );
        let after_record = store.get_by_id(account.id).await.unwrap();
        assert_eq!(
            after_record.usage_data["platform_quota"]["validation_url"],
            "https://accounts.google.com/v3/signin/continue?plt=CURRENT"
        );

        // 5. 写入 Google 服务条款停用提示后，常规额度刷新成功不误清该提示，人工启用账号后才清除。
        assert!(
            svc.record_agy_eligibility_if_current_generation(
                account.id,
                state.generation,
                AGY_TOS_DISABLED_ERROR_MESSAGE,
                None,
            )
            .await
            .unwrap()
        );
        let refreshed_with_tos = svc.refresh_agy_usage(account.id, false).await.unwrap();
        assert_eq!(
            refreshed_with_tos["platform_quota"]["eligibility_error"],
            AGY_TOS_DISABLED_ERROR_MESSAGE
        );
        svc.enable_account(account.id).await.unwrap();
        let after_enable = store.get_by_id(account.id).await.unwrap();
        assert!(
            after_enable.usage_data["platform_quota"]
                .get("eligibility_error")
                .is_none()
        );
    }

    /// 核对通过编辑接口将 AGY 账号状态切回 `active` 时，一并清空残留的 `disable_reason`、限流时间与历史资格停用提示。@return 无。
    #[tokio::test]
    async fn update_agy_fields_activating_account_clears_disable_reason_and_eligibility() {
        use crate::model::account::AccountStatus;

        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        let store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
        let settings = Arc::new(SettingsStore::new(pool));
        let svc = AccountService::new(store.clone(), Arc::new(MemoryStore::new()), settings);

        let mut account: Account = from_value(json!({
            "id": 0,
            "name": "agy-edit-enable",
            "email": "agy-edit-enable@example.com",
            "platform": "antigravity",
            "auth_type": "oauth",
            "status": "active",
            "access_token": "synthetic-at",
            "refresh_token": "synthetic-rt",
            "device_id": "synthetic-device",
            "canonical_env": {},
            "canonical_prompt_env": {},
            "canonical_process": {},
            "billing_mode": "strip",
            "concurrency": 2,
            "priority": 100,
            "created_at": "2026-11-21T00:00:00Z",
            "updated_at": "2026-11-21T00:00:00Z"
        }))
        .unwrap();
        account.usage_data = json!({
            "platform": "antigravity",
            "platform_quota": {
                "status": "ok",
                "eligibility_error": AGY_ELIGIBILITY_ERROR_MESSAGE,
                "validation_url": "https://accounts.google.com/v3/signin/continue?plt=EDIT",
                "eligibility_checked_at_ms": 1_700_000_000_000_i64
            }
        });
        store.create(&mut account).await.unwrap();
        store
            .disable_account(
                account.id,
                AccountStatus::Disabled,
                "账号无 Antigravity 使用资格",
                Some(Utc::now() + TimeDelta::hours(1)),
            )
            .await
            .unwrap();

        let updated = svc
            .update_agy_fields(account.id, &json!({"status": "active"}))
            .await
            .unwrap();
        assert_eq!(updated.status, AccountStatus::Active);
        assert!(updated.disable_reason.is_empty());
        assert!(updated.rate_limited_at.is_none());
        assert!(updated.rate_limit_reset_at.is_none());
        assert!(
            updated.usage_data["platform_quota"]
                .get("eligibility_error")
                .is_none()
        );
        assert!(
            updated.usage_data["platform_quota"]
                .get("validation_url")
                .is_none()
        );
    }

    /// 粘性绑定的 AGY 账号暂停接单或停用工作时，若存在其他健康候选应自动切换，无备选时再报原会话账号暂停接单。@return 无。
    #[tokio::test]
    async fn agy_sticky_session_fails_over_when_bound_account_pauses_work() {
        use std::collections::BTreeSet;
        use std::time::Duration;

        use tokio::time::Instant as TokioInstant;

        use crate::model::api_token::{ApiToken, ApiTokenStatus};
        use crate::service::account::AgySelectionRequest;
        use crate::service::account_work::AccountWorkUpdate;

        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        let store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
        let settings = Arc::new(SettingsStore::new(pool));
        let svc = AccountService::new(store.clone(), Arc::new(MemoryStore::new()), settings);

        let make_agy = |name: &str, email: &str| {
            let mut account: Account = from_value(json!({
                "id": 0,
                "name": name,
                "email": email,
                "platform": "antigravity",
                "status": "active",
                "device_id": "synthetic-device",
                "canonical_env": {},
                "canonical_prompt_env": {},
                "canonical_process": {},
                "concurrency": 1,
                "priority": 50,
                "created_at": Utc::now(),
                "updated_at": Utc::now(),
            }))
            .unwrap();
            account.expires_at = Some(Utc::now() + TimeDelta::hours(1));
            account.usage_data = json!({
                "platform": "antigravity",
                "capabilities": {
                    "observed_at_ms": Utc::now().timestamp_millis(),
                    "model_mappings": {"gemini-4-neon": "MODEL_PLACEHOLDER_M1"}
                }
            });
            account
        };

        let mut first = make_agy("agy-paused", "paused@example.test");
        let mut second = make_agy("agy-healthy", "healthy@example.test");
        store.create(&mut first).await.unwrap();
        store.create(&mut second).await.unwrap();
        let token = ApiToken {
            id: 21,
            name: "all".into(),
            token: "all".into(),
            allowed_accounts: String::new(),
            blocked_accounts: String::new(),
            status: ApiTokenStatus::Active,
            created_at: Utc::now(),
            updated_at: Utc::now(),
        };
        let models = vec!["gemini-4-neon".to_owned()];
        let media = BTreeSet::new();
        let session_key = "sticky-paused-agy-session";

        // 先为会话写入指向 first 的持久粘性绑定。
        let claimed = svc
            .selection_scheduler
            .store
            .claim_binding(first.id, session_key, None)
            .await
            .unwrap();
        assert!(claimed.is_some());

        // 关闭 first 的 api_accepting 后，应自动切往 second。
        svc.work_controls
            .update(
                first.id,
                AccountWorkUpdate {
                    api_accepting: Some(false),
                    work_enabled: None,
                    expected_revision: None,
                },
            )
            .await
            .unwrap();
        let (_, selected, _) = svc
            .select_agy_smart(AgySelectionRequest {
                token: &token,
                models: &models,
                media: &media,
                session_key: Some(session_key),
                preferred_session_key: None,
                receipt_account: None,
                streaming: true,
                deadline: TokioInstant::now() + Duration::from_secs(5),
            })
            .await
            .unwrap();
        assert_eq!(selected.id, second.id);

        // 若所有备选也暂停接单，保留明确的「原会话账号暂停接单」错误。
        svc.work_controls
            .update(
                second.id,
                AccountWorkUpdate {
                    api_accepting: Some(false),
                    work_enabled: None,
                    expected_revision: None,
                },
            )
            .await
            .unwrap();
        let err = match svc
            .select_agy_smart(AgySelectionRequest {
                token: &token,
                models: &models,
                media: &media,
                session_key: Some(session_key),
                preferred_session_key: None,
                receipt_account: None,
                streaming: true,
                deadline: TokioInstant::now() + Duration::from_secs(5),
            })
            .await
        {
            Err(error) => error,
            Ok(_) => panic!("无其他可用账号时应拒绝"),
        };
        assert!(matches!(
            err,
            AppError::ServiceUnavailable(ref msg) if msg == "原会话账号暂停接单"
        ));
    }

    /// 软亲和选号（`session_key=None` + `preferred_session_key=Some(...)`）优先落到主会话已绑定账号以命中 Shadow Fork，
    /// 但不写入或改写 `gateway_session_bindings`；主账号刷新中或暂停接单时直接切往其他健康账号而不阻塞或误报硬绑定拒绝。
    #[tokio::test]
    async fn agy_shadow_soft_affinity_prefers_bound_account_without_writing_or_blocking_binding() {
        use std::collections::BTreeSet;
        use std::time::Duration;

        use tokio::time::Instant as TokioInstant;

        use crate::model::api_token::{ApiToken, ApiTokenStatus};
        use crate::service::account::AgySelectionRequest;
        use crate::service::account_work::AccountWorkUpdate;

        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        let store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
        let settings = Arc::new(SettingsStore::new(pool.clone()));
        let svc = AccountService::new(store.clone(), Arc::new(MemoryStore::new()), settings);

        let make_agy = |name: &str, email: &str| {
            let mut account: Account = from_value(json!({
                "id": 0,
                "name": name,
                "email": email,
                "platform": "antigravity",
                "status": "active",
                "device_id": "synthetic-device",
                "canonical_env": {},
                "canonical_prompt_env": {},
                "canonical_process": {},
                "concurrency": 4,
                "priority": 50,
                "created_at": Utc::now(),
                "updated_at": Utc::now(),
            }))
            .unwrap();
            account.access_token = "fixture-access".into();
            account.refresh_token = "fixture-refresh".into();
            account.expires_at = Some(Utc::now() + TimeDelta::hours(1));
            account.usage_data = json!({
                "platform": "antigravity",
                "capabilities": {
                    "observed_at_ms": Utc::now().timestamp_millis(),
                    "model_mappings": {"gemini-4-neon-xhigh": "MODEL_PLACEHOLDER_M37"}
                }
            });
            account
        };

        let mut first = make_agy("agy-shadow-1", "shadow1@example.test");
        let mut second = make_agy("agy-shadow-2", "shadow2@example.test");
        store.create(&mut first).await.unwrap();
        store.create(&mut second).await.unwrap();
        let token = ApiToken {
            id: 12,
            name: "test".into(),
            token: "tok".into(),
            allowed_accounts: String::new(),
            blocked_accounts: String::new(),
            status: ApiTokenStatus::Active,
            created_at: Utc::now(),
            updated_at: Utc::now(),
        };
        let models = [String::from("gemini-4-neon-xhigh")];
        let media = BTreeSet::new();
        let main_key = "shadow-affinity-main-session";

        let select = |preferred_session_key| AgySelectionRequest {
            token: &token,
            models: &models,
            media: &media,
            session_key: None,
            preferred_session_key: Some(preferred_session_key),
            receipt_account: None,
            streaming: true,
            deadline: TokioInstant::now() + Duration::from_secs(5),
        };

        // 1. 主会话绑定到 first
        let bound = svc.begin_agy_scheduling(Some(main_key), &models[0], true);
        bound.selected(&first, None);
        bound.admit(&first).await.unwrap().submitted();
        drop(bound);
        let original_binding = svc
            .selection_scheduler
            .lookup_binding(Some(main_key))
            .await
            .unwrap()
            .expect("主会话应已落库绑定");
        assert_eq!(original_binding.account_id, first.id);

        // 2. 软亲和优先命中 first，且不创建 live_bindings、不改写主会话绑定 revision
        let (_, selected, req) = svc.select_agy_smart(select(main_key)).await.unwrap();
        assert_eq!(selected.id, first.id);
        assert!(svc.selection_scheduler.live_bindings(main_key).is_empty());
        req.admit(&selected).await.unwrap().submitted();
        drop(req);
        let after_hit = svc
            .selection_scheduler
            .lookup_binding(Some(main_key))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(after_hit.account_id, first.id);
        assert_eq!(after_hit.revision, original_binding.revision);
        assert_eq!(after_hit.last_seen_at_ms, original_binding.last_seen_at_ms);
        assert_eq!(after_hit.expires_at_ms, original_binding.expires_at_ms);

        // 模拟主轮仍持有过期的绑定。只读选号不得触发主轮的续租路径。
        let active = svc.begin_agy_scheduling(Some(main_key), &models[0], true);
        active.selected(&first, Some(original_binding.clone()));
        sqlx::query("UPDATE gateway_session_bindings SET expires_at_ms=1 WHERE session_key=$1")
            .bind(main_key)
            .execute(&pool)
            .await
            .unwrap();
        let (_, _, auxiliary) = svc.select_agy_smart(select(main_key)).await.unwrap();
        drop(auxiliary);
        assert!(
            svc.selection_scheduler
                .store
                .binding(main_key, 1)
                .await
                .unwrap()
                .is_none()
        );
        let renewed = svc
            .selection_scheduler
            .lookup_binding(Some(main_key))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(renewed.revision, original_binding.revision);
        assert!(renewed.expires_at_ms > 1);
        drop(active);

        // 3. 未绑定会话做软亲和不会新建持久绑定记录
        let unbound_key = "shadow-affinity-unbound-session";
        let (_, picked, unbound_req) = svc.select_agy_smart(select(unbound_key)).await.unwrap();
        unbound_req.admit(&picked).await.unwrap().submitted();
        drop(unbound_req);
        assert!(
            svc.selection_scheduler
                .lookup_binding(Some(unbound_key))
                .await
                .unwrap()
                .is_none()
        );

        // 4. 主账号处于 refresh_pending 时，软亲和立即转投健康账号 second 而不阻塞等待刷新
        let generation = store
            .begin_agy_credentials(&first, "refresh-op", "refresh_pending")
            .await
            .unwrap();
        let (_, fallback_refresh, refresh_req) =
            svc.select_agy_smart(select(main_key)).await.unwrap();
        assert_eq!(fallback_refresh.id, second.id);
        refresh_req
            .admit(&fallback_refresh)
            .await
            .unwrap()
            .submitted();
        drop(refresh_req);
        store
            .complete_agy_observation(&first, "refresh-op", generation, &first)
            .await
            .unwrap();
        assert_eq!(
            svc.selection_scheduler
                .lookup_binding(Some(main_key))
                .await
                .unwrap()
                .unwrap()
                .account_id,
            first.id
        );

        // 5. 主账号暂停接单时软亲和切往 second 且不覆写主绑定；全部暂停时不误报「原会话账号暂停接单」
        svc.work_controls
            .update(
                first.id,
                AccountWorkUpdate {
                    api_accepting: Some(false),
                    work_enabled: None,
                    expected_revision: None,
                },
            )
            .await
            .unwrap();
        let (_, fallback_paused, paused_req) =
            svc.select_agy_smart(select(main_key)).await.unwrap();
        assert_eq!(fallback_paused.id, second.id);
        paused_req
            .admit(&fallback_paused)
            .await
            .unwrap()
            .submitted();
        drop(paused_req);
        assert_eq!(
            svc.selection_scheduler
                .lookup_binding(Some(main_key))
                .await
                .unwrap()
                .unwrap()
                .account_id,
            first.id
        );

        svc.work_controls
            .update(
                second.id,
                AccountWorkUpdate {
                    api_accepting: Some(false),
                    work_enabled: None,
                    expected_revision: None,
                },
            )
            .await
            .unwrap();
        let all_paused_err = match svc.select_agy_smart(select(main_key)).await {
            Err(error) => error,
            Ok(_) => panic!("全部暂停时应拒绝"),
        };
        assert!(matches!(
            all_paused_err,
            AppError::ServiceUnavailable(ref msg) if msg == "没有支持该模型的AGY账号"
        ));
    }

    /// 验证已退役 1.5.9 能力快照在常规刷新时自动补跑完整核验升至 1.5.20、升级后回归轻量 `/usage`、
    /// 真实并发交错下保留较新共享额度与完整核验单模型额度，以及完整核验额度不可用时补跑轻量探针提取资格拦截。@return 无。
    #[tokio::test]
    async fn agy_refresh_upgrades_retired_159_snapshot_and_test_forces_full_verify() {
        if var_os("CCGW_AGY_CAPABILITY_REFRESH_TEST").is_none() {
            let output = timeout(
                Duration::from_secs(20),
                Command::new(current_exe().unwrap())
                    .args([
                        "--exact",
                        "service::account::agy_account::eligibility_tests::agy_refresh_upgrades_retired_159_snapshot_and_test_forces_full_verify",
                        "--nocapture",
                    ])
                    .env("CCGW_AGY_CAPABILITY_REFRESH_TEST", "1")
                    .output(),
            )
            .await
            .expect("子进程测试超时")
            .expect("启动子进程失败");
            assert!(
                output.status.success(),
                "子进程失败:\nstdout={}\nstderr={}",
                String::from_utf8_lossy(&output.stdout),
                String::from_utf8_lossy(&output.stderr)
            );
            return;
        }

        let now = Utc::now().timestamp_millis();
        let old_observed = now - 700_000;
        let t1_upgrade = now - 600_000;
        let t2_light = now - 500_000;
        let t3_full_concurrent = now - 400_000;
        let t4_light_concurrent = now - 300_000;
        let t5_models_only_cap_unavail = now - 200_000;
        let t6_light_after_unavail = now - 150_000;
        let t7_partial_no_groups = now - 100_000;

        let full_arrived = Arc::new(Notify::new());
        let release_full = Arc::new(Notify::new());
        let captured_payloads: Arc<Mutex<Vec<Value>>> = Arc::new(Mutex::new(Vec::new()));
        let full_responses: Arc<Mutex<Vec<(StatusCode, Value, bool)>>> = Arc::new(Mutex::new(vec![
            // 完整核验 1：老 1.5.9 快照常规刷新触发升级，能力与两类额度共用同一观测时刻 t1。
            (
                StatusCode::OK,
                json!({
                    "email_address": "cap@example.test",
                    "capabilities": {
                        "source": "agy:1.5.20:native",
                        "observed_at_ms": t1_upgrade,
                        "models": ["gemini-3-pro", "gemini-4-neon"],
                        "model_mappings": {
                            "gemini-3-pro": "MODEL_PLACEHOLDER_M1",
                            "gemini-4-neon": "MODEL_PLACEHOLDER_M2"
                        },
                        "model_mapping_status": "observed"
                    },
                    "platform_quota": {
                        "status": "ok",
                        "checked_at_ms": t1_upgrade,
                        "groups": {
                            "observed_at_ms": t1_upgrade,
                            "items": [{
                                "name": "Gemini Models",
                                "windows": [{
                                    "id": "gemini-5h",
                                    "period": "5h",
                                    "remaining_fraction": 0.8,
                                    "reset_at": null
                                }]
                            }]
                        },
                        "models": {
                            "observed_at_ms": t1_upgrade,
                            "items": [{
                                "model": "gemini-3-pro",
                                "remaining_fraction": 0.8
                            }]
                        }
                    }
                }),
                false,
            ),
            // 完整核验 2：测试连接在 t3 取得新能力、共享额度与单模型额度，先阻塞等待并发轻量刷新 t4 抢先落库。
            (
                StatusCode::OK,
                json!({
                    "email_address": "cap@example.test",
                    "capabilities": {
                        "source": "agy:1.5.20:native",
                        "observed_at_ms": t3_full_concurrent,
                        "models": ["gemini-3-pro", "gemini-4-neon", "gemini-5-next"],
                        "model_mappings": {
                            "gemini-3-pro": "MODEL_PLACEHOLDER_M1",
                            "gemini-4-neon": "MODEL_PLACEHOLDER_M2",
                            "gemini-5-next": "MODEL_PLACEHOLDER_M3"
                        },
                        "model_mapping_status": "observed"
                    },
                    "platform_quota": {
                        "status": "ok",
                        "checked_at_ms": t3_full_concurrent,
                        "groups": {
                            "observed_at_ms": t3_full_concurrent,
                            "items": [{
                                "name": "Gemini Models",
                                "windows": [{
                                    "id": "gemini-5h",
                                    "period": "5h",
                                    "remaining_fraction": 0.5,
                                    "reset_at": null
                                }]
                            }]
                        },
                        "models": {
                            "observed_at_ms": t3_full_concurrent,
                            "items": [{
                                "model": "gemini-5-next",
                                "remaining_fraction": 0.66
                            }]
                        }
                    }
                }),
                true,
            ),
            // 完整核验 3：目录探测暂时 unavailable（保留原 t3 能力）但拿回 t5 单模型额度，同时并发轻量刷新落库 t6。
            (
                StatusCode::OK,
                json!({
                    "email_address": "cap@example.test",
                    "capabilities": {
                        "source": "agy:1.5.20:native",
                        "observed_at_ms": t5_models_only_cap_unavail,
                        "models": [],
                        "model_mappings": {},
                        "model_mapping_status": "unavailable"
                    },
                    "platform_quota": {
                        "status": "ok",
                        "checked_at_ms": t5_models_only_cap_unavail,
                        "groups": {
                            "observed_at_ms": t5_models_only_cap_unavail,
                            "items": [{
                                "name": "Gemini Models",
                                "windows": [{
                                    "id": "gemini-5h",
                                    "period": "5h",
                                    "remaining_fraction": 0.4,
                                    "reset_at": null
                                }]
                            }]
                        },
                        "models": {
                            "observed_at_ms": t5_models_only_cap_unavail,
                            "items": [{
                                "model": "gemini-5-next",
                                "remaining_fraction": 0.55
                            }]
                        }
                    }
                }),
                true,
            ),
            // 完整核验 4：仅取得单模型额度（partial、缺 groups），不得误清资格提示并应自动补跑 quota_only=true。
            (
                StatusCode::OK,
                json!({
                    "email_address": "cap@example.test",
                    "capabilities": {
                        "source": "agy:1.5.20:native",
                        "observed_at_ms": t7_partial_no_groups,
                        "models": ["gemini-3-pro", "gemini-4-neon", "gemini-5-next"],
                        "model_mappings": {
                            "gemini-3-pro": "MODEL_PLACEHOLDER_M1",
                            "gemini-4-neon": "MODEL_PLACEHOLDER_M2",
                            "gemini-5-next": "MODEL_PLACEHOLDER_M3"
                        },
                        "model_mapping_status": "observed"
                    },
                    "platform_quota": {
                        "status": "partial",
                        "checked_at_ms": t7_partial_no_groups,
                        "models": {
                            "observed_at_ms": t7_partial_no_groups,
                            "items": [{
                                "model": "gemini-5-next",
                                "remaining_fraction": 0.55
                            }]
                        }
                    }
                }),
                false,
            ),
        ]));
        let quota_responses: Arc<Mutex<Vec<(StatusCode, Value)>>> = Arc::new(Mutex::new(vec![
            // 轻量刷新 1：升级后常规刷新走 quota_only=true（仅返回 groups）。
            (
                StatusCode::OK,
                json!({
                    "platform_quota": {
                        "status": "ok",
                        "checked_at_ms": t2_light,
                        "groups": {
                            "observed_at_ms": t2_light,
                            "items": [{
                                "name": "Gemini Models",
                                "windows": [{
                                    "id": "gemini-5h",
                                    "period": "5h",
                                    "remaining_fraction": 0.75,
                                    "reset_at": null
                                }]
                            }]
                        }
                    }
                }),
            ),
            // 轻量刷新 2：第 3 步并发期间抢先落库较新共享额度 t4（不含 models）。
            (
                StatusCode::OK,
                json!({
                    "platform_quota": {
                        "status": "ok",
                        "checked_at_ms": t4_light_concurrent,
                        "groups": {
                            "observed_at_ms": t4_light_concurrent,
                            "items": [{
                                "name": "Gemini Models",
                                "windows": [{
                                    "id": "gemini-5h",
                                    "period": "5h",
                                    "remaining_fraction": 0.92,
                                    "reset_at": null
                                }]
                            }]
                        }
                    }
                }),
            ),
            // 轻量刷新 3：第 4 步并发期间抢先落库较新共享额度 t6（不含 models）。
            (
                StatusCode::OK,
                json!({
                    "platform_quota": {
                        "status": "ok",
                        "checked_at_ms": t6_light_after_unavail,
                        "groups": {
                            "observed_at_ms": t6_light_after_unavail,
                            "items": [{
                                "name": "Gemini Models",
                                "windows": [{
                                    "id": "gemini-5h",
                                    "period": "5h",
                                    "remaining_fraction": 0.88,
                                    "reset_at": null
                                }]
                            }]
                        }
                    }
                }),
            ),
            // 轻量补测 4：第 5 步 partial 回执缺共享额度后自动补跑 quota_only=true 返回结构化资格验证拦截。
            (
                StatusCode::BAD_GATEWAY,
                json!({
                    "detail": "AGY 账号需要完成 Google 资格验证",
                    "error_code": "eligibility_check_failed",
                    "validation_url": "https://accounts.google.com/v3/signin/continue?plt=TEST_VERIFY"
                }),
            ),
        ]));

        let state_payloads = captured_payloads.clone();
        let state_full = full_responses.clone();
        let state_quota = quota_responses.clone();
        let state_arrived = full_arrived.clone();
        let state_release = release_full.clone();
        let app = Router::new().route(
            "/internal/v3/agy-auth/verify",
            post(move |Json(payload): Json<Value>| {
                let payloads = state_payloads.clone();
                let full_q = state_full.clone();
                let quota_q = state_quota.clone();
                let arrived = state_arrived.clone();
                let release = state_release.clone();
                async move {
                    let is_quota_only = payload.get("quota_only") == Some(&json!(true));
                    payloads.lock().unwrap().push(payload);
                    if is_quota_only {
                        let (status, body) = quota_q.lock().unwrap().remove(0);
                        return (status, Json(body)).into_response();
                    }
                    let (status, body, wait_release) = full_q.lock().unwrap().remove(0);
                    if wait_release {
                        arrived.notify_one();
                        release.notified().await;
                    }
                    (status, Json(body)).into_response()
                }
            }),
        );
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            let _ = serve(listener, app).await;
        });

        unsafe {
            set_var("V3_RUNTIME_URL", format!("http://{addr}"));
            set_var("V3_INTERNAL_TOKEN", "synthetic-agy-internal-token-1234567890");
        }

        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        let store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
        let cache = Arc::new(MemoryStore::new());
        let settings_store = Arc::new(SettingsStore::new(pool));
        let svc = Arc::new(AccountService::new(store.clone(), cache, settings_store));

        let mut account: Account = from_value(json!({
            "id": 0,
            "name": "agy-cap-upgrade",
            "email": "cap@example.test",
            "platform": "antigravity",
            "auth_type": "oauth",
            "status": "active",
            "access_token": "synthetic-at",
            "refresh_token": "synthetic-rt",
            "device_id": "synthetic-device",
            "canonical_env": {},
            "canonical_prompt_env": {},
            "canonical_process": {},
            "billing_mode": "strip",
            "created_at": "2026-11-21T00:00:00Z",
            "updated_at": "2026-11-21T00:00:00Z"
        }))
        .unwrap();
        account.expires_at = Some(Utc::now() + TimeDelta::hours(1));
        account.usage_data = json!({
            "platform": "antigravity",
            "capabilities": {
                "source": "agy:1.5.9:native",
                "observed_at_ms": old_observed,
                "models": ["gemini-3-pro"],
                "model_mappings": {"gemini-3-pro": "MODEL_PLACEHOLDER_M1"},
                "model_mapping_status": "observed"
            },
            "platform_quota": {
                "status": "ok",
                "checked_at_ms": old_observed
            }
        });
        store.create(&mut account).await.unwrap();

        // 1. 常规刷新遇到 1.5.9 历史快照：不传 quota_only，升级落盘 1.5.20 能力与两类额度。
        let upgraded = svc.refresh_usage(account.id).await.unwrap();
        assert_eq!(upgraded["capabilities"]["source"], "agy:1.5.20:native");
        assert_eq!(upgraded["capabilities"]["models"].as_array().unwrap().len(), 2);

        // 2. 升到 1.5.20 后再调常规刷新：回归轻量 quota_only=true。
        let light = svc.refresh_usage(account.id).await.unwrap();
        assert_eq!(light["capabilities"]["source"], "agy:1.5.20:native");
        assert_eq!(
            light["platform_quota"]["groups"]["items"][0]["windows"][0]["remaining_fraction"],
            0.75
        );

        // 3. 真实并发交错：测试连接（t3 完整核验）在途期间，并发轻量刷新（t4）抢先提交；
        //    最终落库同时保留 t3 新能力、t4 较新共享额度与 t3 较新单模型额度。
        let full_svc = svc.clone();
        let full_task = tokio::spawn(async move {
            full_svc
                .refresh_usage_with_agy_capabilities(account.id)
                .await
        });
        full_arrived.notified().await;
        let concurrent_light = svc.refresh_usage(account.id).await.unwrap();
        assert_eq!(
            concurrent_light["platform_quota"]["groups"]["items"][0]["windows"][0]
                ["remaining_fraction"],
            0.92
        );
        release_full.notify_one();
        let merged = full_task.await.unwrap().unwrap();
        let persisted = store.get_by_id(account.id).await.unwrap();
        for view in [&merged, &persisted.usage_data] {
            assert_eq!(view["capabilities"]["source"], "agy:1.5.20:native");
            assert_eq!(view["capabilities"]["observed_at_ms"], t3_full_concurrent);
            assert_eq!(view["capabilities"]["models"].as_array().unwrap().len(), 3);
            assert_eq!(view["platform_quota"]["checked_at_ms"], t4_light_concurrent);
            assert_eq!(
                view["platform_quota"]["groups"]["observed_at_ms"],
                t4_light_concurrent
            );
            assert_eq!(
                view["platform_quota"]["groups"]["items"][0]["windows"][0]["remaining_fraction"],
                0.92
            );
            assert_eq!(
                view["platform_quota"]["models"]["observed_at_ms"],
                t3_full_concurrent
            );
            assert_eq!(
                view["platform_quota"]["models"]["items"][0]["model"],
                "gemini-5-next"
            );
            assert_eq!(
                view["platform_quota"]["models"]["items"][0]["remaining_fraction"],
                0.66
            );
        }

        // 4. 目录探测暂时 unavailable（保留原 t3 能力）但带回更新的 t5 单模型额度，并发轻量刷新先落库 t6：
        //    不应因能力时间未变化而提前返回，须合并保留 t6 共享额度与 t5 单模型额度。
        let full_svc2 = svc.clone();
        let full_task2 = tokio::spawn(async move {
            full_svc2
                .refresh_usage_with_agy_capabilities(account.id)
                .await
        });
        full_arrived.notified().await;
        let concurrent_light2 = svc.refresh_usage(account.id).await.unwrap();
        assert_eq!(
            concurrent_light2["platform_quota"]["groups"]["items"][0]["windows"][0]
                ["remaining_fraction"],
            0.88
        );
        release_full.notify_one();
        let merged2 = full_task2.await.unwrap().unwrap();
        let persisted2 = store.get_by_id(account.id).await.unwrap();
        for view in [&merged2, &persisted2.usage_data] {
            assert_eq!(view["capabilities"]["observed_at_ms"], t3_full_concurrent);
            assert_eq!(view["platform_quota"]["checked_at_ms"], t6_light_after_unavail);
            assert_eq!(
                view["platform_quota"]["groups"]["items"][0]["windows"][0]["remaining_fraction"],
                0.88
            );
            assert_eq!(
                view["platform_quota"]["models"]["observed_at_ms"],
                t5_models_only_cap_unavail
            );
            assert_eq!(
                view["platform_quota"]["models"]["items"][0]["remaining_fraction"],
                0.55
            );
        }

        // 5. 完整核验返回仅含 models 的 partial 回执（缺共享额度 groups）时，自动补跑 quota_only=true，
        //    保留原有结构化资格验证错误与链接落盘，不误报连接成功或误清资格提示。
        let elig_err = svc
            .refresh_usage_with_agy_capabilities(account.id)
            .await
            .unwrap_err();
        assert!(matches!(
            elig_err,
            AppError::ServiceUnavailable(ref msg) if msg == AGY_ELIGIBILITY_ERROR_MESSAGE
        ));
        let after_elig = store.get_by_id(account.id).await.unwrap();
        assert_eq!(
            after_elig.usage_data["platform_quota"]["eligibility_error"],
            AGY_ELIGIBILITY_ERROR_MESSAGE
        );
        assert_eq!(
            after_elig.usage_data["platform_quota"]["validation_url"],
            "https://accounts.google.com/v3/signin/continue?plt=TEST_VERIFY"
        );

        let payloads = captured_payloads.lock().unwrap();
        assert_eq!(payloads.len(), 8);
        assert!(payloads[0].get("quota_only").is_none());
        assert_eq!(payloads[1]["quota_only"], json!(true));
        assert!(payloads[2].get("quota_only").is_none());
        assert_eq!(payloads[3]["quota_only"], json!(true));
        assert!(payloads[4].get("quota_only").is_none());
        assert_eq!(payloads[5]["quota_only"], json!(true));
        assert!(payloads[6].get("quota_only").is_none());
        assert_eq!(payloads[7]["quota_only"], json!(true));
    }

    /// 验证账号切换内核（1.5.20 <-> 1.6.1）后，常规刷新检测到 `source_version` 变化即自动补跑一次完整核验同步模型目录与来源标识。
    #[tokio::test]
    async fn refresh_agy_usage_auto_syncs_capabilities_when_kernel_source_version_changes() {
        if var_os("CCGW_AGY_KERNEL_SWITCH_SYNC_TEST").is_none() {
            let output = timeout(
                Duration::from_secs(20),
                Command::new(current_exe().unwrap())
                    .args([
                        "--exact",
                        "service::account::agy_account::eligibility_tests::refresh_agy_usage_auto_syncs_capabilities_when_kernel_source_version_changes",
                        "--nocapture",
                    ])
                    .env("CCGW_AGY_KERNEL_SWITCH_SYNC_TEST", "1")
                    .output(),
            )
            .await
            .expect("子进程测试超时")
            .expect("启动子进程失败");
            assert!(
                output.status.success(),
                "子进程失败:\nstdout={}\nstderr={}",
                String::from_utf8_lossy(&output.stdout),
                String::from_utf8_lossy(&output.stderr)
            );
            return;
        }
        let step = Arc::new(AtomicUsize::new(0));
        let captured_payloads = Arc::new(Mutex::new(Vec::<Value>::new()));
        let now = Utc::now().timestamp_millis();
        let t0_old = now - 600_000;
        let t1_quota_161 = now - 40_000;
        let t2_full_161 = now - 30_000;
        let t3_quota_161_steady = now - 20_000;
        let t4_quota_1520 = now - 10_000;
        let t5_full_1520 = now - 5_000;

        let step_route = Arc::clone(&step);
        let payloads_route = Arc::clone(&captured_payloads);
        let app = Router::new().route(
            "/internal/v3/agy-auth/verify",
            post(move |Json(payload): Json<Value>| {
                let step = Arc::clone(&step_route);
                let payloads = Arc::clone(&payloads_route);
                async move {
                    payloads.lock().unwrap().push(payload);
                    match step.fetch_add(1, Ordering::SeqCst) {
                        // 1. 首次常规刷新：账号已切至 1.6.1，轻量 /usage 返回 source_version=1.6.1 + 最新 groups。
                        0 => Json(json!({
                            "source_version": "1.6.1",
                            "platform_quota": {
                                "status": "ok",
                                "checked_at_ms": t1_quota_161,
                                "groups": {
                                    "observed_at_ms": t1_quota_161,
                                    "items": [{"name": "Gemini Models", "windows": [
                                        {"id": "g-5h", "period": "5h", "remaining_fraction": 0.91}
                                    ]}]
                                }
                            }
                        })),
                        // 2. 自动补跑完整核验：同步 agy:1.6.1:native 模型目录；即便 LS RPC 仅返回 models (partial)，仍保留第 1 步 groups 且 status=ok。
                        1 => Json(json!({
                            "email_address": "switch@example.test",
                            "capabilities": {
                                "source": "agy:1.6.1:native",
                                "observed_at_ms": t2_full_161,
                                "models": ["gemini-4-neon", "claude-opus-5-5"],
                                "model_mappings": {
                                    "gemini-4-neon": "MODEL_PLACEHOLDER_M1",
                                    "claude-opus-5-5": "MODEL_PLACEHOLDER_M2"
                                },
                                "model_mapping_status": "observed"
                            },
                            "platform_quota": {
                                "status": "partial",
                                "checked_at_ms": t2_full_161,
                                "models": {
                                    "observed_at_ms": t2_full_161,
                                    "items": [{"model": "gemini-4-neon", "remaining_fraction": 0.8}]
                                }
                            }
                        })),
                        // 3. 稳态再次常规刷新：来源已为 agy:1.6.1:native，仅走单次轻量 /usage。
                        2 => Json(json!({
                            "source_version": "1.6.1",
                            "platform_quota": {
                                "status": "ok",
                                "checked_at_ms": t3_quota_161_steady,
                                "groups": {
                                    "observed_at_ms": t3_quota_161_steady,
                                    "items": [{"name": "Gemini Models", "windows": [
                                        {"id": "g-5h", "period": "5h", "remaining_fraction": 0.85}
                                    ]}]
                                }
                            }
                        })),
                        // 4. 账号回切 1.5.20 后常规刷新：轻量 /usage 返回 source_version=1.5.20 -> 自动同步回 agy:1.5.20:native。
                        3 => Json(json!({
                            "source_version": "1.5.20",
                            "platform_quota": {
                                "status": "ok",
                                "checked_at_ms": t4_quota_1520,
                                "groups": {
                                    "observed_at_ms": t4_quota_1520,
                                    "items": [{"name": "Gemini Models", "windows": [
                                        {"id": "g-5h", "period": "5h", "remaining_fraction": 0.77}
                                    ]}]
                                }
                            }
                        })),
                        _ => Json(json!({
                            "email_address": "switch@example.test",
                            "capabilities": {
                                "source": "agy:1.5.20:native",
                                "observed_at_ms": t5_full_1520,
                                "models": ["gemini-4-neon"],
                                "model_mappings": {"gemini-4-neon": "MODEL_PLACEHOLDER_M1"},
                                "model_mapping_status": "observed"
                            },
                            "platform_quota": {
                                "status": "ok",
                                "checked_at_ms": t5_full_1520,
                                "groups": {
                                    "observed_at_ms": t5_full_1520,
                                    "items": [{"name": "Gemini Models", "windows": [
                                        {"id": "g-5h", "period": "5h", "remaining_fraction": 0.77}
                                    ]}]
                                },
                                "models": {
                                    "observed_at_ms": t5_full_1520,
                                    "items": [{"model": "gemini-4-neon", "remaining_fraction": 0.7}]
                                }
                            }
                        })),
                    }
                }
            }),
        );

        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server_task = tokio::spawn(async move {
            let _ = serve(listener, app).await;
        });
        unsafe {
            set_var("V3_RUNTIME_URL", format!("http://{addr}"));
            set_var("V3_INTERNAL_TOKEN", "synthetic-agy-internal-token-1234567890");
        }

        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        let store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
        let cache = Arc::new(MemoryStore::new());
        let settings_store = Arc::new(SettingsStore::new(pool));
        let svc = Arc::new(AccountService::new(store.clone(), cache, settings_store));

        let mut account: Account = from_value(json!({
            "id": 0,
            "name": "agy-kernel-switch-sync",
            "email": "switch@example.test",
            "platform": "antigravity",
            "auth_type": "oauth",
            "status": "active",
            "access_token": "synthetic-access",
            "refresh_token": "synthetic-refresh",
            "device_id": "synthetic-device",
            "canonical_env": {},
            "canonical_prompt_env": {},
            "canonical_process": {},
            "billing_mode": "strip",
            "proxy_url": "",
            "created_at": "2026-11-21T00:00:00Z",
            "updated_at": "2026-11-21T00:00:00Z"
        }))
        .unwrap();
        account.expires_at = Some(Utc::now() + TimeDelta::hours(1));
        account.usage_data = json!({
            "platform": "antigravity",
            "capabilities": {
                "source": "agy:1.5.20:native",
                "observed_at_ms": t0_old,
                "models": ["gemini-4-neon"],
                "model_mappings": {"gemini-4-neon": "MODEL_PLACEHOLDER_M1"},
                "model_mapping_status": "observed"
            },
            "platform_quota": {
                "status": "ok",
                "checked_at_ms": t0_old
            }
        });
        store.create(&mut account).await.unwrap();

        let synced_161 = svc.refresh_usage(account.id).await.unwrap();
        assert_eq!(synced_161["capabilities"]["source"], "agy:1.6.1:native");
        assert_eq!(synced_161["capabilities"]["models"].as_array().unwrap().len(), 2);
        assert_eq!(synced_161["platform_quota"]["status"], "ok");
        assert_eq!(
            synced_161["platform_quota"]["groups"]["items"][0]["windows"][0]["remaining_fraction"],
            0.91
        );
        assert_eq!(
            synced_161["platform_quota"]["models"]["items"][0]["remaining_fraction"],
            0.8
        );

        let steady_161 = svc.refresh_usage(account.id).await.unwrap();
        assert_eq!(steady_161["capabilities"]["source"], "agy:1.6.1:native");
        assert_eq!(
            steady_161["platform_quota"]["groups"]["items"][0]["windows"][0]["remaining_fraction"],
            0.85
        );

        let rolled_back_1520 = svc.refresh_usage(account.id).await.unwrap();
        assert_eq!(rolled_back_1520["capabilities"]["source"], "agy:1.5.20:native");
        assert_eq!(rolled_back_1520["capabilities"]["models"].as_array().unwrap().len(), 1);

        let payloads = captured_payloads.lock().unwrap();
        assert_eq!(payloads.len(), 5);
        assert_eq!(payloads[0]["quota_only"], json!(true));
        assert!(payloads[1].get("quota_only").is_none());
        assert_eq!(payloads[2]["quota_only"], json!(true));
        assert_eq!(payloads[3]["quota_only"], json!(true));
        assert!(payloads[4].get("quota_only").is_none());

        server_task.abort();
    }

    /// 验证内核升版后又迅速回滚的并发交错下，迟到的旧内核完整核验不会反向覆盖当前内核的模型目录与单模型额度（覆盖 B 先提交与 A 先提交两种到达顺序）。
    #[tokio::test]
    async fn refresh_agy_usage_concurrent_rollback_rejects_stale_kernel_catalog_in_both_orders() {
        if var_os("CCGW_AGY_CONCURRENT_ROLLBACK_TEST").is_none() {
            let output = timeout(
                Duration::from_secs(20),
                Command::new(current_exe().unwrap())
                    .args([
                        "--exact",
                        "service::account::agy_account::eligibility_tests::refresh_agy_usage_concurrent_rollback_rejects_stale_kernel_catalog_in_both_orders",
                        "--nocapture",
                    ])
                    .env("CCGW_AGY_CONCURRENT_ROLLBACK_TEST", "1")
                    .output(),
            )
            .await
            .expect("子进程测试超时")
            .expect("启动子进程失败");
            assert!(
                output.status.success(),
                "子进程失败:\nstdout={}\nstderr={}",
                String::from_utf8_lossy(&output.stdout),
                String::from_utf8_lossy(&output.stderr)
            );
            return;
        }

        let now = Utc::now().timestamp_millis();
        let t0_base = now - 600_000;
        let t1_q161 = now - 40_000;
        // 模拟 P1-3R 启动窗口：A 在 t2_select161 选定 1.6.1 启动容器，但 LS 晚至 t2_ls_ready161（晚于 B 的 t3_q1520）才就绪。
        let t2_select161 = now - 35_000;
        let t3_q1520 = now - 25_000;
        let t2_ls_ready161 = now - 20_000;
        let t4_q161_b = now - 15_000;
        let t5_select161_b = now - 14_000;
        let t6_q1520_b = now - 10_000;
        let t5_ls_ready161_b = now - 6_000;

        let full_arrived = Arc::new(Notify::new());
        let release_full = Arc::new(Notify::new());
        let light_arrived = Arc::new(Notify::new());
        let release_light = Arc::new(Notify::new());
        let step = Arc::new(AtomicUsize::new(0));

        let step_r = Arc::clone(&step);
        let fa_r = Arc::clone(&full_arrived);
        let rf_r = Arc::clone(&release_full);
        let la_r = Arc::clone(&light_arrived);
        let rl_r = Arc::clone(&release_light);
        let app = Router::new().route(
            "/internal/v3/agy-auth/verify",
            post(move |Json(payload): Json<Value>| {
                let step = Arc::clone(&step_r);
                let fa = Arc::clone(&fa_r);
                let rf = Arc::clone(&rf_r);
                let la = Arc::clone(&la_r);
                let rl = Arc::clone(&rl_r);
                async move {
                    let is_quota_only = payload.get("quota_only") == Some(&json!(true));
                    match (step.fetch_add(1, Ordering::SeqCst), is_quota_only) {
                        // 场景 1（B 先提交，A 迟到，且 A 的 LS 就绪时间晚于 B）：
                        // A 在 t2_select161 选定 1.6.1 启动容器 -> 回切 1.5.20 -> B 在 t3_q1520 落库 -> A 在 t2_ls_ready161(>t3) 完成。
                        (0, true) => Json(json!({
                            "source_version": "1.6.1",
                            "source_observed_at_ms": t1_q161,
                            "platform_quota": {
                                "status": "ok",
                                "checked_at_ms": t1_q161,
                                "groups": {"observed_at_ms": t1_q161, "items": [{"name": "Gemini", "windows": [{"id": "g-5h", "period": "5h", "remaining_fraction": 0.9}]}]}
                            }
                        })),
                        (1, false) => {
                            fa.notify_one();
                            rf.notified().await;
                            Json(json!({
                                "email_address": "race@example.test",
                                "source_version": "1.6.1",
                                "source_observed_at_ms": t2_select161,
                                "capabilities": {
                                    "source": "agy:1.6.1:native",
                                    "observed_at_ms": t2_ls_ready161,
                                    "models": ["gemini-161-only"],
                                    "model_mappings": {"gemini-161-only": "MODEL_PLACEHOLDER_M99"},
                                    "model_mapping_status": "observed"
                                },
                                "platform_quota": {
                                    "status": "partial",
                                    "checked_at_ms": t2_ls_ready161,
                                    "models": {"observed_at_ms": t2_ls_ready161, "items": [{"model": "gemini-161-only", "remaining_fraction": 0.4}]}
                                }
                            }))
                        }
                        (2, true) => Json(json!({
                            "source_version": "1.5.20",
                            "source_observed_at_ms": t3_q1520,
                            "platform_quota": {
                                "status": "ok",
                                "checked_at_ms": t3_q1520,
                                "groups": {"observed_at_ms": t3_q1520, "items": [{"name": "Gemini", "windows": [{"id": "g-5h", "period": "5h", "remaining_fraction": 0.82}]}]}
                            }
                        })),
                        // 场景 2（A 先提交，B 后提交，且 A 的 LS 就绪时间晚于 B）：
                        // A 在 t5_select161_b 选定 1.6.1 并抢先落库（capabilities.observed_at_ms=t5_ls_ready161_b > t6_q1520_b），
                        // B 在 t6_q1520_b(>t5_select161_b) 读到回切后的 1.5.20 后提交，仍须按选核时刻裁定 1.5.20 胜出。
                        (3, true) => {
                            la.notify_one();
                            rl.notified().await;
                            Json(json!({
                                "source_version": "1.5.20",
                                "source_observed_at_ms": t6_q1520_b,
                                "platform_quota": {
                                    "status": "ok",
                                    "checked_at_ms": t6_q1520_b,
                                    "groups": {"observed_at_ms": t6_q1520_b, "items": [{"name": "Gemini", "windows": [{"id": "g-5h", "period": "5h", "remaining_fraction": 0.71}]}]}
                                }
                            }))
                        }
                        (4, true) => Json(json!({
                            "source_version": "1.6.1",
                            "source_observed_at_ms": t4_q161_b,
                            "platform_quota": {
                                "status": "ok",
                                "checked_at_ms": t4_q161_b,
                                "groups": {"observed_at_ms": t4_q161_b, "items": [{"name": "Gemini", "windows": [{"id": "g-5h", "period": "5h", "remaining_fraction": 0.8}]}]}
                            }
                        })),
                        _ => Json(json!({
                            "email_address": "race@example.test",
                            "source_version": "1.6.1",
                            "source_observed_at_ms": t5_select161_b,
                            "capabilities": {
                                "source": "agy:1.6.1:native",
                                "observed_at_ms": t5_ls_ready161_b,
                                "models": ["gemini-161-only"],
                                "model_mappings": {"gemini-161-only": "MODEL_PLACEHOLDER_M99"},
                                "model_mapping_status": "observed"
                            },
                            "platform_quota": {
                                "status": "partial",
                                "checked_at_ms": t5_ls_ready161_b,
                                "models": {"observed_at_ms": t5_ls_ready161_b, "items": [{"model": "gemini-161-only", "remaining_fraction": 0.3}]}
                            }
                        })),
                    }
                }
            }),
        );

        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server_task = tokio::spawn(async move {
            let _ = serve(listener, app).await;
        });
        unsafe {
            set_var("V3_RUNTIME_URL", format!("http://{addr}"));
            set_var("V3_INTERNAL_TOKEN", "synthetic-agy-internal-token-1234567890");
        }

        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        let store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
        let cache = Arc::new(MemoryStore::new());
        let settings_store = Arc::new(SettingsStore::new(pool));
        let svc = Arc::new(AccountService::new(store.clone(), cache, settings_store));

        let mut account: Account = from_value(json!({
            "id": 0,
            "name": "agy-concurrent-rollback",
            "email": "race@example.test",
            "platform": "antigravity",
            "auth_type": "oauth",
            "status": "active",
            "access_token": "synthetic-access",
            "refresh_token": "synthetic-refresh",
            "device_id": "synthetic-device",
            "canonical_env": {},
            "canonical_prompt_env": {},
            "canonical_process": {},
            "billing_mode": "strip",
            "proxy_url": "",
            "created_at": "2026-11-21T00:00:00Z",
            "updated_at": "2026-11-21T00:00:00Z"
        }))
        .unwrap();
        account.expires_at = Some(Utc::now() + TimeDelta::hours(1));
        account.usage_data = json!({
            "platform": "antigravity",
            "capabilities": {
                "source": "agy:1.5.20:native",
                "observed_at_ms": t0_base,
                "models": ["gemini-1520"],
                "model_mappings": {"gemini-1520": "MODEL_PLACEHOLDER_M1"},
                "model_mapping_status": "observed"
            },
            "platform_quota": {
                "status": "ok",
                "checked_at_ms": t0_base,
                "models": {"observed_at_ms": t0_base, "items": [{"model": "gemini-1520", "remaining_fraction": 0.95}]}
            }
        });
        store.create(&mut account).await.unwrap();

        // 场景 1：B（1.5.20 @ t3）抢先提交，迟到 A（1.6.1 @ t2）不得覆盖 1.5.20 目录与 1.5.20 单模型额度。
        let svc_a = svc.clone();
        let task_a = tokio::spawn(async move { svc_a.refresh_usage(account.id).await });
        full_arrived.notified().await;
        let b_view = svc.refresh_usage(account.id).await.unwrap();
        assert_eq!(b_view["capabilities"]["source"], "agy:1.5.20:native");
        release_full.notify_one();
        let a_view = task_a.await.unwrap().unwrap();
        let persisted_1 = store.get_by_id(account.id).await.unwrap();
        for view in [&a_view, &persisted_1.usage_data] {
            assert_eq!(view["capabilities"]["source"], "agy:1.5.20:native");
            assert_eq!(view["capabilities"]["models"], json!(["gemini-1520"]));
            assert_eq!(view["platform_quota"]["source_version"], "1.5.20");
            assert_eq!(view["platform_quota"]["models"]["items"][0]["model"], "gemini-1520");
            assert_eq!(
                view["platform_quota"]["groups"]["items"][0]["windows"][0]["remaining_fraction"],
                0.82
            );
        }

        // 场景 2：B（1.5.20 @ t6）先起飞，A（1.6.1 @ t5）先落库，B 后提交仍按较新版本观测恢复 1.5.20 目录且剔除 1.6.1 单模型额度。
        let svc_b = svc.clone();
        let task_b = tokio::spawn(async move { svc_b.refresh_usage(account.id).await });
        light_arrived.notified().await;
        let a2_view = svc.refresh_usage(account.id).await.unwrap();
        assert_eq!(a2_view["capabilities"]["source"], "agy:1.6.1:native");
        release_light.notify_one();
        let b2_view = task_b.await.unwrap().unwrap();
        let persisted_2 = store.get_by_id(account.id).await.unwrap();
        for view in [&b2_view, &persisted_2.usage_data] {
            assert_eq!(view["capabilities"]["source"], "agy:1.5.20:native");
            assert_eq!(view["capabilities"]["models"], json!(["gemini-1520"]));
            assert_eq!(view["platform_quota"]["source_version"], "1.5.20");
            assert_eq!(view["platform_quota"]["models"]["items"][0]["model"], "gemini-1520");
            assert_eq!(
                view["platform_quota"]["groups"]["items"][0]["windows"][0]["remaining_fraction"],
                0.71
            );
        }

        server_task.abort();
    }

    /// 端到端验证 1.6.1 Unified OAuth 网关契约：kernel_preset 校验透传、exchange 400 白名单映射、
    /// native_document/apply_document/apply_capabilities 标记往返、新建首验 source_version、
    /// 以及手工换 RT 清标与仅换代理保留 oauth_unified。@return 无。
    #[tokio::test]
    async fn agy_unified_oauth_roundtrip_exchange_errors_and_manual_rt_clear() {
        use crate::service::oauth_flow::{
            ExchangeCodeRequest, GenerateAuthUrlRequest, OAuthFlowService,
        };
        use crate::service::runtime_bridge::agy_request;
        use crate::store::db;
        use crate::store::settings_store::SettingsStore;
        use super::native_document;
        use axum::extract::Path as AxumPath;
        use axum::{Json, Router, http::StatusCode, routing::post, serve};
        use sqlx::any::{AnyPoolOptions, install_default_drivers};
        use std::env::{current_exe, set_var, var};
        use std::sync::{Arc, Mutex};
        use tokio::net::TcpListener;
        use tokio::process::Command;

        if var("CCGW_AGY_UNIFIED_OAUTH_TEST").ok().as_deref() != Some("1") {
            let exe = current_exe().expect("读取测试可执行文件路径");
            let output = tokio::time::timeout(
                Duration::from_secs(60),
                Command::new(exe)
                    .args([
                        "--exact",
                        "service::account::agy_account::eligibility_tests::agy_unified_oauth_roundtrip_exchange_errors_and_manual_rt_clear",
                        "--nocapture",
                    ])
                    .env("CCGW_AGY_UNIFIED_OAUTH_TEST", "1")
                    .output(),
            )
            .await
            .expect("子进程测试超时")
            .expect("启动子进程失败");
            assert!(
                output.status.success(),
                "子进程失败:\nstdout={}\nstderr={}",
                String::from_utf8_lossy(&output.stdout),
                String::from_utf8_lossy(&output.stderr)
            );
            return;
        }

        let captured: Arc<Mutex<Vec<(String, Value)>>> = Arc::new(Mutex::new(Vec::new()));
        let exchange_queue: Arc<Mutex<Vec<(StatusCode, Value)>>> = Arc::new(Mutex::new(vec![
            (
                StatusCode::BAD_REQUEST,
                json!({"detail": "AGY 账号关联多个套餐，暂不支持自动选择"}),
            ),
            (
                StatusCode::BAD_REQUEST,
                json!({"detail": "raw secret should not leak"}),
            ),
            (
                StatusCode::OK,
                json!({
                    "proxy_url": "",
                    "email_address": "unified@example.test",
                    "document": {
                        "auth_method": "consumer",
                        "unified": true,
                        "token": {
                            "access_token": "at-unified-1",
                            "refresh_token": "rt-unified-1",
                            "expiry": (Utc::now() + TimeDelta::hours(1)).to_rfc3339()
                        }
                    }
                }),
            ),
        ]));
        let start_status: Arc<Mutex<StatusCode>> = Arc::new(Mutex::new(StatusCode::OK));

        let cap_clone = Arc::clone(&captured);
        let ex_clone = Arc::clone(&exchange_queue);
        let st_clone = Arc::clone(&start_status);
        let app = Router::new().route(
            "/internal/v3/agy-auth/:action",
            post(move |AxumPath(action): AxumPath<String>, Json(body): Json<Value>| {
                let cap = Arc::clone(&cap_clone);
                let ex = Arc::clone(&ex_clone);
                let st = Arc::clone(&st_clone);
                async move {
                    cap.lock().unwrap().push((action.clone(), body.clone()));
                    match action.as_str() {
                        "start" => {
                            let code = *st.lock().unwrap();
                            if code != StatusCode::OK {
                                return (
                                    code,
                                    Json(json!({"detail": "AGY 账号关联多个套餐，暂不支持自动选择"})),
                                );
                            }
                            (
                                StatusCode::OK,
                                Json(json!({
                                    "session_id": "a".repeat(32),
                                    "auth_url": "https://accounts.google.com/o/oauth2/auth?synthetic=1"
                                })),
                            )
                        }
                        "exchange" => {
                            let (code, val) = ex.lock().unwrap().remove(0);
                            (code, Json(val))
                        }
                        "verify" => (
                            StatusCode::OK,
                            Json(json!({
                                "email_address": "unified@example.test",
                                "source_version": "1.6.1",
                                "source_observed_at_ms": 1_700_000_000_000i64,
                                "capabilities": {
                                    "source": "agy:1.6.1:native",
                                    "observed_at_ms": 1_700_000_000_000i64,
                                    "models": ["gemini-3-pro"],
                                    "model_mappings": {"gemini-3-pro": 36},
                                    "model_mapping_status": "observed"
                                }
                            })),
                        ),
                        "prepare" => {
                            let doc = body["document"].clone();
                            (
                                StatusCode::OK,
                                Json(json!({
                                    "email_address": "unified@example.test",
                                    "proxy_url": body["proxy_url"],
                                    "document": doc,
                                    "capabilities": {
                                        "source": "agy:1.6.1:native",
                                        "observed_at_ms": 1_700_000_001_000i64,
                                        "models": ["gemini-3-pro"],
                                        "model_mappings": {"gemini-3-pro": 36},
                                        "model_mapping_status": "observed"
                                    }
                                })),
                            )
                        }
                        "recover" => {
                            let last_prep = cap
                                .lock()
                                .unwrap()
                                .iter()
                                .rev()
                                .find(|(act, _)| act == "prepare")
                                .unwrap()
                                .1
                                .clone();
                            (
                                StatusCode::OK,
                                Json(json!({
                                    "operation_id": body["operation_id"],
                                    "account_id": body["account_id"],
                                    "generation": body["generation"],
                                    "email_address": "unified@example.test",
                                    "proxy_url": last_prep["proxy_url"],
                                    "document": last_prep["document"],
                                    "capabilities": {
                                        "source": "agy:1.6.1:native",
                                        "observed_at_ms": 1_700_000_002_000i64,
                                        "models": ["gemini-3-pro"],
                                        "model_mappings": {"gemini-3-pro": 36},
                                        "model_mapping_status": "observed"
                                    }
                                })),
                            )
                        }
                        _ => (StatusCode::OK, Json(json!({"ok": true}))),
                    }
                }
            }),
        );

        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server_task = tokio::spawn(async move {
            let _ = serve(listener, app).await;
        });
        unsafe {
            set_var("V3_RUNTIME_URL", format!("http://{addr}"));
            set_var("V3_INTERNAL_TOKEN", "synthetic-agy-internal-token-1234567890");
        }

        // 1. OAuthFlowService: kernel_preset 校验与 source_version 透传 + exchange 400 白名单映射。
        let oauth = OAuthFlowService::new();
        for bad_req in [
            GenerateAuthUrlRequest {
                platform: Some("claude_code".into()),
                account_id: None,
                proxy_url: None,
                proxy_id: None,
                proxy_revision: None,
                replace_proxy: false,
                kernel_preset: Some("1.6.1-v2".into()),
            },
            GenerateAuthUrlRequest {
                platform: Some("antigravity".into()),
                account_id: Some(1),
                proxy_url: None,
                proxy_id: None,
                proxy_revision: None,
                replace_proxy: false,
                kernel_preset: Some("1.6.1-v2".into()),
            },
            GenerateAuthUrlRequest {
                platform: Some("antigravity".into()),
                account_id: None,
                proxy_url: None,
                proxy_id: None,
                proxy_revision: None,
                replace_proxy: false,
                kernel_preset: Some("1.5.20-v2".into()),
            },
            GenerateAuthUrlRequest {
                platform: Some("antigravity".into()),
                account_id: None,
                proxy_url: None,
                proxy_id: None,
                proxy_revision: None,
                replace_proxy: false,
                kernel_preset: Some("1.5.9".into()),
            },
        ] {
            let err = oauth
                .generate_platform_auth_url(&bad_req, None)
                .await
                .err()
                .expect("非法 kernel_preset 须拒绝");
            assert!(matches!(err, AppError::BadRequest(_)));
        }

        // 非 exchange 动作即使返回 400 + 白名单文案，也不得映射为 BadRequest（必须保持通用 ServiceUnavailable）。
        *start_status.lock().unwrap() = StatusCode::BAD_REQUEST;
        let start_err = agy_request("start", &json!({"proxy_url": "", "account_id": null, "generation": null}))
            .await
            .err()
            .unwrap();
        assert!(matches!(start_err, AppError::ServiceUnavailable(_)));
        *start_status.lock().unwrap() = StatusCode::OK;

        let ok_start = oauth
            .generate_platform_auth_url(
                &GenerateAuthUrlRequest {
                    platform: Some("antigravity".into()),
                    account_id: None,
                    proxy_url: Some(String::new()),
                    proxy_id: None,
                    proxy_revision: None,
                    replace_proxy: false,
                    kernel_preset: Some("1.6.1-v2".into()),
                },
                None,
            )
            .await
            .unwrap();
        assert_eq!(ok_start.session_id, "a".repeat(32));
        assert_eq!(captured.lock().unwrap().last().unwrap().1["source_version"], "1.6.1");

        // 1a. exchange 白名单 400 → BadRequest 原文透传。
        let ex_bad = oauth
            .exchange_code(&ExchangeCodeRequest {
                session_id: ok_start.session_id.clone(),
                code: "c1".into(),
            })
            .await
            .err()
            .unwrap();
        assert!(matches!(
            ex_bad,
            AppError::BadRequest(ref msg) if msg == "AGY 账号关联多个套餐，暂不支持自动选择"
        ));

        // 1b. exchange 非白名单 400 → 通用 ServiceUnavailable，不泄正文。
        let ex_secret = oauth
            .exchange_code(&ExchangeCodeRequest {
                session_id: ok_start.session_id.clone(),
                code: "c2".into(),
            })
            .await
            .err()
            .unwrap();
        assert!(matches!(
            ex_secret,
            AppError::ServiceUnavailable(ref msg) if !msg.contains("raw secret")
        ));

        // 1c. exchange 成功 → oauth_unified == Some(true)。
        let ex_ok = oauth
            .exchange_code(&ExchangeCodeRequest {
                session_id: ok_start.session_id.clone(),
                code: "c3".into(),
            })
            .await
            .unwrap();
        assert_eq!(ex_ok.oauth_unified, Some(true));

        // 2. 新建账号首验（account.id == 0）带 initial_kernel_preset='1.6.1-v2' → 传 source_version='1.6.1' 且保留标记；
        //    手工替换 RT 清标、仅换代理保留 oauth_unified。
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        db::migrate(&pool, "sqlite").await.unwrap();
        let store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
        let settings = Arc::new(SettingsStore::new(pool));
        let cache = Arc::new(MemoryStore::new());
        let svc = Arc::new(AccountService::new(store.clone(), cache, settings));

        let mut account: Account = serde_json::from_value(json!({
            "id": 0,
            "name": "unified-acc",
            "email": "unified@example.test",
            "platform": "antigravity",
            "status": "active",
            "auth_type": "oauth",
            "setup_token": "",
            "access_token": "at-unified-1",
            "refresh_token": "rt-unified-1",
            "proxy_url": "",
            "device_id": "",
            "canonical_env": {},
            "canonical_prompt_env": {},
            "canonical_process": {},
            "request_backend": "legacy",
            "concurrency": 2,
            "priority": 50,
            "rpm_limit": 0,
            "auto_poll_usage": false,
            "allow_fast_mode": false,
            "usage_data": {
                "platform": "antigravity",
                "oauth_unified": true,
                "initial_kernel_preset": "1.6.1-v2"
            },
            "created_at": "2026-12-20T00:00:00Z",
            "updated_at": "2026-12-20T00:00:00Z"
        }))
        .unwrap();
        account.expires_at = Some(Utc::now() + TimeDelta::hours(1));

        // native_document 保留 unified=true；首验透传 source_version="1.6.1" 且 apply_capabilities 保留双标记。
        assert_eq!(native_document(&account).unwrap()["unified"], json!(true));
        svc.verify_agy_account(&mut account).await.unwrap();
        let verify_req = captured
            .lock()
            .unwrap()
            .iter()
            .rev()
            .find(|(act, _)| act == "verify")
            .unwrap()
            .1
            .clone();
        assert_eq!(verify_req["source_version"], "1.6.1");
        assert_eq!(account.usage_data["oauth_unified"], json!(true));
        assert_eq!(account.usage_data["initial_kernel_preset"], "1.6.1-v2");

        store.create(&mut account).await.unwrap();

        // 2a. 仅修改代理：保留 oauth_unified=true 且传给 prepare 的 document 含 unified=true。
        let updated_proxy = svc
            .update_agy_fields(account.id, &json!({"proxy_url": "socks5://127.0.0.1:1080"}))
            .await
            .unwrap();
        let prep_proxy = captured
            .lock()
            .unwrap()
            .iter()
            .rev()
            .find(|(act, _)| act == "prepare")
            .unwrap()
            .1
            .clone();
        assert_eq!(prep_proxy["document"]["unified"], json!(true));
        assert_eq!(updated_proxy.usage_data["oauth_unified"], json!(true));

        // 2b. 手工替换 refresh_token：向 prepare 显式传 unified=false，正常提交与重启对账均一致清标。
        let updated_rt = svc
            .update_agy_fields(
                account.id,
                &json!({"refresh_token": "manual-consumer-rt"}),
            )
            .await
            .unwrap();
        let prep_rt = captured
            .lock()
            .unwrap()
            .iter()
            .rev()
            .find(|(act, _)| act == "prepare")
            .unwrap()
            .1
            .clone();
        assert_eq!(prep_rt["document"]["unified"], json!(false));
        assert!(updated_rt.usage_data.get("oauth_unified").is_none());
        assert!(
            store
                .get_by_id(account.id)
                .await
                .unwrap()
                .usage_data
                .get("oauth_unified")
                .is_none()
        );

        // 2c. P1-1：模拟网关在手工替换 RT 后提交前重启（数据库仍残留 oauth_unified=true 且阶段为 reconcile），
        //     经 recover_agy_operation 拉回含 unified=false 的导入回执后必须彻底清标。
        let mut stale = store.get_by_id(account.id).await.unwrap();
        stale.usage_data["oauth_unified"] = json!(true);
        store
            .update_usage(account.id, &stale.usage_data.to_string())
            .await
            .unwrap();
        let stale = store.get_by_id(account.id).await.unwrap();
        assert_eq!(stale.usage_data["oauth_unified"], json!(true));
        let rec_op = "b".repeat(32);
        let _rec_gen = store
            .begin_agy_credentials(&stale, &rec_op, "reauth")
            .await
            .unwrap();
        store.reconcile_agy_credentials(account.id, &rec_op).await.unwrap();
        svc.recover_agy_operation(account.id).await.unwrap();
        assert!(
            store
                .get_by_id(account.id)
                .await
                .unwrap()
                .usage_data
                .get("oauth_unified")
                .is_none()
        );

        server_task.abort();
    }

    /// PDF 统一按模型 image/png 视觉能力准入（兼容旧 png_inputs，Claude/GPT 视觉模型同样可用）。@return 无。
    #[test]
    fn agy_media_support_maps_pdf_to_png_visual_capability() {
        use std::collections::BTreeSet;

        let make_account = |capabilities: Value| -> Account {
            let mut account: Account = from_value(json!({
                "id": 1,
                "name": "agy-pdf-cap",
                "email": "pdf@example.invalid",
                "platform": "antigravity",
                "status": "active",
                "device_id": "dev-pdf",
                "canonical_env": {},
                "canonical_prompt_env": {},
                "canonical_process": {},
                "concurrency": 4,
                "priority": 50,
                "created_at": Utc::now(),
                "updated_at": Utc::now(),
            }))
            .unwrap();
            account.usage_data = json!({"capabilities": capabilities});
            account
        };
        let pdf: BTreeSet<&str> = ["application/pdf"].into_iter().collect();

        // 1. Claude 等模型仅声明 image/png: true（且显式 application/pdf: false）时，仍应放行 PDF。
        let claude_vision = make_account(json!({
            "media_inputs": {
                "claude-sonnet-4-6": {"image/png": true, "application/pdf": false},
                "text-only-model": {"image/png": false}
            }
        }));
        assert_eq!(
            AccountService::agy_media_support(&claude_vision, "claude-sonnet-4-6", &pdf, false),
            Some(true)
        );
        assert_eq!(
            AccountService::agy_media_support(&claude_vision, "text-only-model", &pdf, false),
            Some(false)
        );
        assert!(matches!(
            AccountService::agy_media_error(&pdf, false),
            AppError::AgyInput { reason: "AGY_MEDIA_UNSUPPORTED", .. }
        ));

        // 2. 兼容仅含 png_inputs 的历史能力快照。
        let legacy_png = make_account(json!({
            "png_inputs": {"gemini-3-pro": true}
        }));
        assert_eq!(
            AccountService::agy_media_support(&legacy_png, "gemini-3-pro", &pdf, false),
            Some(true)
        );
        assert_eq!(
            AccountService::agy_media_support(&legacy_png, "unknown-model", &pdf, false),
            None
        );
    }
}
