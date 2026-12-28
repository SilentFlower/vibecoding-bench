//! 长期归属与上游活动许可；交接排空不持有同步锁跨网络等待。

use std::collections::{HashMap, HashSet};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use chrono::Utc;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;
use tokio::sync::{Mutex as AsyncMutex, Notify};
use tracing::{info, warn};
use uuid::Uuid;

use super::{
    AccountService, OAUTH_LOCK_TTL, OAUTH_MISSING_REFRESH_TOKEN_REASON, oauth_import_restores_auth,
    oauth_import_snapshot,
};
use crate::error::AppError;
use crate::model::account::{Account, AccountAuthType, AccountStatus, OAuthCredentialImport};
use crate::model::credential_ownership::{
    CredentialHandoffReceipt, CredentialMaterial, CredentialOwnership, CredentialOwnershipChange,
    CredentialOwnershipInput, CredentialOwnershipSummary, OAuthRefreshRecoverRequest,
};
use crate::service::runtime_lease::node_migration_owner;
use crate::store::account_store::TuiOAuthRefreshState;

/// 账号短期活动计数，关闭后只允许既有活动收口。
pub(super) struct CredentialGate {
    state: Mutex<(bool, usize)>,
    changed: Notify,
    operation: AsyncMutex<()>,
}

impl CredentialGate {
    fn new() -> Self {
        Self {
            state: Mutex::new((false, 0)),
            changed: Notify::new(),
            operation: AsyncMutex::new(()),
        }
    }

    fn close(&self, closed: bool) {
        self.state
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .0 = closed;
        self.changed.notify_waiters();
    }

    fn enter(self: &Arc<Self>) -> Result<CredentialActivity, AppError> {
        let mut state = self.state.lock().unwrap_or_else(|error| error.into_inner());
        if state.0 {
            return Err(unavailable());
        }
        state.1 += 1;
        Ok(CredentialActivity { gate: self.clone() })
    }

    async fn drained(&self) -> Result<(), AppError> {
        tokio::time::timeout(Duration::from_secs(8), async {
            loop {
                let notified = self.changed.notified();
                tokio::pin!(notified);
                notified.as_mut().enable();
                if self
                    .state
                    .lock()
                    .unwrap_or_else(|error| error.into_inner())
                    .1
                    == 0
                {
                    break;
                }
                notified.await;
            }
        })
        .await
        .map_err(|_| AppError::ServiceUnavailable("账号上游活动仍在收口，请重试原操作".into()))
    }
}

/// 覆盖到实际发送结束的活动许可；丢弃时自动归还排空计数。
pub struct CredentialActivity {
    gate: Arc<CredentialGate>,
}

impl CredentialActivity {
    /// 等待凭据进入排空，供零模型准备优先收口。
    /// @return 门禁关闭后结束等待。
    pub(crate) async fn closed(&self) {
        loop {
            let changed = self.gate.changed.notified();
            tokio::pin!(changed);
            changed.as_mut().enable();
            if self
                .gate
                .state
                .lock()
                .unwrap_or_else(|error| error.into_inner())
                .0
            {
                return;
            }
            changed.await;
        }
    }
}

impl Drop for CredentialActivity {
    fn drop(&mut self) {
        let mut state = self
            .gate
            .state
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        state.1 = state.1.saturating_sub(1);
        self.gate.changed.notify_waiters();
    }
}

fn unavailable() -> AppError {
    AppError::ServiceUnavailable("账号凭据由本地管理或正在交接/重授权，请先完成核对".into())
}

fn hex_id(value: &str, length: usize) -> bool {
    value.len() == length
        && value
            .bytes()
            .all(|value| value.is_ascii_digit() || (b'a'..=b'f').contains(&value))
}

fn request_hash(input: &CredentialOwnershipInput) -> Result<String, AppError> {
    let encoded = serde_json::to_vec(&json!([
        input.protocol,
        input.operation_id,
        input.direction,
        input.identity,
        input.expected_generation,
        input.source_refresh_sha256,
        input.lease_owner
    ]))
    .map_err(|_| AppError::BadRequest("凭据交接证明无效".into()))?;
    Ok(hex::encode(Sha256::digest(encoded)))
}

fn validate_input(input: &CredentialOwnershipInput, account: &Account) -> Result<(), AppError> {
    if !account.is_claude_code() {
        return Err(AppError::BadRequest(
            "此交接入口仅适用于 Claude Code 账号".into(),
        ));
    }
    let identity = &input.identity;
    let same = |left: &str, right: &str| left.trim().eq_ignore_ascii_case(right.trim());
    if input.protocol != 1
        || !hex_id(&input.operation_id, 32)
        || !matches!(
            input.action.as_str(),
            "prepare" | "commit" | "finish" | "cancel" | "status"
        )
        || !matches!(
            input.direction.as_str(),
            "create" | "attach" | "return" | "authorize" | "detach" | "reauth" | "retire"
        )
        || identity.deployment_id.is_empty()
        || identity.deployment_id.len() > 36
        || !identity
            .deployment_id
            .bytes()
            .all(|value| value.is_ascii_lowercase() || value.is_ascii_digit() || value == b'-')
        || !hex_id(&identity.environment_id, 32)
        || identity.bench_account_id <= 0
        || identity.device_id != account.device_id
        || !hex_id(&identity.device_id, 64)
        || account.auth_type != AccountAuthType::Oauth
        || identity.email.is_empty()
        || identity.email.len() > 320
        || !same(&identity.email, &account.email)
        || identity.account_uuid.is_empty()
        || !account
            .account_uuid
            .as_deref()
            .is_some_and(|value| same(value, &identity.account_uuid))
        || account
            .organization_uuid
            .as_deref()
            .filter(|value| !value.is_empty())
            .is_some_and(|value| {
                !identity
                    .organization_uuid
                    .as_deref()
                    .is_some_and(|actual| same(value, actual))
            })
        || input
            .expected_generation
            .as_ref()
            .is_some_and(|value| !hex_id(value, 32))
        || input
            .source_refresh_sha256
            .as_ref()
            .is_some_and(|value| !hex_id(value, 64))
        || (input.direction == "reauth"
            && !input
                .lease_owner
                .as_deref()
                .is_some_and(|value| value.starts_with("login:") && value.len() <= 160))
    {
        return Err(AppError::BadRequest(
            "凭据交接的协议、账号或环境身份不匹配".into(),
        ));
    }
    Ok(())
}

fn validate_material(material: &CredentialMaterial) -> Result<(), AppError> {
    if material.expires_at <= Utc::now().timestamp_millis() + 60_000
        || [&material.access_token, &material.refresh_token]
            .iter()
            .any(|token| {
                token.is_empty()
                    || token.len() > 16384
                    || token.bytes().any(|value| value <= 32 || value >= 127)
            })
    {
        return Err(AppError::BadRequest(
            "本地回交凭据已过期或格式不合法".into(),
        ));
    }
    Ok(())
}

/// 生成创建事务的初始关闭状态。@param account 新账号。@param input 归属证明。
/// @return 尚未开放网关的新建交接记录。
pub(super) fn creation_change(
    account: &Account,
    input: &CredentialOwnershipInput,
) -> Result<CredentialOwnershipChange, AppError> {
    validate_input(input, account)?;
    if input.action != "prepare"
        || input.direction != "create"
        || input.expected_generation.is_some()
        || input.source_refresh_sha256.as_deref()
            != Some(&hex::encode(Sha256::digest(
                account.refresh_token.as_bytes(),
            )))
    {
        return Err(AppError::BadRequest(
            "新账号缺少完整的本地凭据交接证明".into(),
        ));
    }
    let next = CredentialOwnership {
        protocol: 1,
        account_id: account.id,
        identity: input.identity.clone(),
        owner: "local".into(),
        phase: "handoff".into(),
        generation: input.operation_id.clone(),
        operation_id: input.operation_id.clone(),
        direction: input.direction.clone(),
        lease_owner: None,
    };
    let receipt = CredentialHandoffReceipt {
        operation_id: input.operation_id.clone(),
        account_id: account.id,
        identity: input.identity.clone(),
        direction: input.direction.clone(),
        request_hash: request_hash(input)?,
        source_owner: "local".into(),
        source_phase: "ready".into(),
        generation: input.operation_id.clone(),
        stage: "prepared".into(),
        material_sha256: None,
        import_operation_id: None,
    };
    Ok(CredentialOwnershipChange {
        expected: None,
        next,
        receipt,
    })
}

impl AccountService {
    /// 刷新发送前记录待确认阶段，进程中断后不能自行重用旧 RT。
    /// @param id 原账号。@return 有受管归属时的恢复变更，无记录账号维持旧行为。
    pub(super) async fn begin_owned_refresh(
        &self,
        id: i64,
    ) -> Result<Option<CredentialOwnershipChange>, AppError> {
        let Some(current) = self.store.credential_ownership(id).await? else {
            return Ok(None);
        };
        if !current.gateway_ready() {
            return Err(unavailable());
        }
        let receipt = self
            .store
            .credential_handoff_receipt(&current.operation_id)
            .await?
            .ok_or_else(unavailable)?;
        let mut pending = current.clone();
        pending.phase = "reconcile".into();
        self.store
            .change_credential_ownership(&CredentialOwnershipChange {
                expected: Some(current.clone()),
                next: pending.clone(),
                receipt: receipt.clone(),
            })
            .await?;
        self.credential_gate(id).close(true);
        Ok(Some(CredentialOwnershipChange {
            expected: Some(pending),
            next: current,
            receipt,
        }))
    }

    /// 恢复已经取得确定结果的原刷新，后续交接的 CAS 冲突不能放开门禁。
    /// @param change 原刷新待确认状态。@return 持久恢复结果。
    pub(super) async fn finish_owned_refresh(
        &self,
        change: &CredentialOwnershipChange,
    ) -> Result<(), AppError> {
        self.store.change_credential_ownership(change).await?;
        self.credential_gate(change.next.account_id).close(false);
        self.notify_native_change(change.next.account_id, true);
        Ok(())
    }
    /// 仅在数据库归属事务已提交 `ready` 后开放内存门禁。@param id 账号 ID。@return 无。
    pub(super) fn open_credential_gate(&self, id: i64) {
        self.credential_gate(id).close(false);
    }

    fn credential_gate(&self, id: i64) -> Arc<CredentialGate> {
        self.credential_gates
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .entry(id)
            .or_insert_with(|| Arc::new(CredentialGate::new()))
            .clone()
    }

    /// 核对长期归属及维护门禁并登记上游活动。
    /// @param id 账号。@return 必须持有到发送结束的许可。
    pub async fn upstream_activity(&self, id: i64) -> Result<CredentialActivity, AppError> {
        self.upstream_activity_with_admission(id, None).await
    }

    /// 核对 AGY 已接纳活动的原账号与当前门禁。
    /// @param id 账号。@param admission 本次 API 已持有的凭据许可。@return 当前凭据操作许可。
    pub(super) async fn upstream_activity_with_admission(
        &self,
        id: i64,
        admission: Option<&CredentialActivity>,
    ) -> Result<CredentialActivity, AppError> {
        self.upstream_activity_for(id, admission, false).await
    }

    /// 仅给已持普通槽位的原 V2 工具回执放行节点排空。
    /// @param id 固定账号。@param original_tool 已由 Gateway 与原 sender 核验的工具回执。@return 活动许可。
    pub(in crate::service) async fn upstream_tui_activity(
        &self,
        id: i64,
        original_tool: bool,
    ) -> Result<CredentialActivity, AppError> {
        self.upstream_activity_for(id, None, original_tool).await
    }

    async fn upstream_activity_for(
        &self,
        id: i64,
        admission: Option<&CredentialActivity>,
        original_tui_tool: bool,
    ) -> Result<CredentialActivity, AppError> {
        let gate = self.credential_gate(id);
        if admission.is_some_and(|admission| !Arc::ptr_eq(&gate, &admission.gate)) {
            return Err(unavailable());
        }
        let permit = gate.enter()?;
        if self
            .store
            .credential_ownership(id)
            .await?
            .is_some_and(|value| !value.gateway_ready())
        {
            return Err(unavailable());
        }
        let account = self.store.get_by_id(id).await?;
        let queue = self.get_or_create_queue(id, account.concurrency).await;
        let snapshot = queue.runtime_gate.snapshot();
        if snapshot["lease"].as_object().is_some_and(|lease| {
            let exclusive = lease
                .get("exclusive")
                .and_then(Value::as_bool)
                .unwrap_or(true);
            // 工具回填会再次读取 AT。迁移或节点原地换批排空只允许仍持有原 API 许可的请求经过此处。
            let original_agy = admission.is_some()
                && account.is_antigravity()
                && snapshot["active"].as_i64().is_some_and(|active| active > 0)
                && lease.get("phase").and_then(Value::as_str) == Some("draining")
                && lease.get("owner").and_then(Value::as_str).is_some_and(|owner| {
                    owner.starts_with("node-migration:")
                        || owner.starts_with("maintenance:node-sync:")
                });
            let original_tui = original_tui_tool
                && account.is_claude_code()
                && snapshot["active"].as_i64().is_some_and(|active| active > 0)
                && lease.get("phase").and_then(Value::as_str) == Some("draining")
                && lease
                    .get("expires_at")
                    .and_then(Value::as_i64)
                    .is_some_and(|expiry| expiry > Utc::now().timestamp())
                && lease
                    .get("owner")
                    .and_then(Value::as_str)
                    .is_some_and(node_migration_owner);
            exclusive && !original_agy && !original_tui
        }) {
            return Err(unavailable());
        }
        Ok(permit)
    }

    /// 批量提供不含令牌的凭据归属。@return 管理列表及调度使用的记录。
    pub async fn credential_ownerships(
        &self,
    ) -> Result<HashMap<i64, CredentialOwnershipSummary>, AppError> {
        self.store.credential_ownerships().await
    }

    /// 读取单账号无身份归属摘要，坏记录与列表保持同构降级。@param id 账号。@return 归属摘要或 None。
    pub async fn credential_ownership_summary(
        &self,
        id: i64,
    ) -> Result<Option<CredentialOwnershipSummary>, AppError> {
        self.store.credential_ownership_summary(id).await
    }

    /// 批量提供当前 RT 处于 `tui_oauth_refresh.pending = 1` 的账号集合。@return 账号 ID 集合。
    pub async fn pending_tui_oauth_refresh_ids(&self) -> Result<HashSet<i64>, AppError> {
        self.store.pending_tui_oauth_refresh_ids().await
    }

    /// 判断单账号当前 RT 是否处于待确认刷新状态。@param account 当前账号。@return 待确认时为真。
    pub async fn is_oauth_refresh_pending(&self, account: &Account) -> Result<bool, AppError> {
        if !account.is_claude_code() || account.auth_type != AccountAuthType::Oauth {
            return Ok(false);
        }
        Ok(self.store.tui_oauth_refresh_state(account).await? == TuiOAuthRefreshState::Pending)
    }

    /// 受控「解锁并重试刷新」入口：在保持锁定与门禁关闭前提下发起单次刷新，仅在拿到确定结果时单事务提交解锁。
    ///
    /// @param id 目标网关账号 ID。
    /// @param input 可选的协同期望代次与一次性内存恢复租约。
    /// @return 不含凭据秘密的结构化恢复结果（`recovered`/`already_ready`/`permanent_credential_error`/`before_send`/`uncertain`）。
    pub async fn recover_oauth_refresh(
        &self,
        id: i64,
        input: &OAuthRefreshRecoverRequest,
    ) -> Result<Value, AppError> {
        let coordinated = std::env::var("V3_RUNTIME_URL").is_ok_and(|value| !value.is_empty());
        self.recover_oauth_refresh_for_mode(id, input, coordinated)
            .await
    }

    pub(super) async fn recover_oauth_refresh_for_mode(
        &self,
        id: i64,
        input: &OAuthRefreshRecoverRequest,
        coordinated: bool,
    ) -> Result<Value, AppError> {
        if input
            .expected_generation
            .as_deref()
            .is_some_and(|value| !hex_id(value, 32))
        {
            return Err(AppError::BadRequest("凭据归属代次格式无效".into()));
        }
        if input
            .recovery_lease
            .as_deref()
            .is_some_and(|value| !hex_id(value, 32))
        {
            return Err(AppError::BadRequest("恢复租约格式无效".into()));
        }
        let gate = self.credential_gate(id);
        // 与 credential_handoff 严格保持 `gate.operation -> oauth:refresh:account:{id}` 同序，杜绝死锁；
        // 采用非阻塞 try_lock，避免两个并发人工恢复排队依次重放同一份一次性 RT。
        let Ok(_operation) = gate.operation.try_lock() else {
            return Err(AppError::ServiceUnavailable(
                "账号当前已有凭据交接或解锁恢复正在执行，请等待完成后核对状态".into(),
            ));
        };
        let lock_key = format!("oauth:refresh:account:{id}");
        let lock_owner = Uuid::new_v4().to_string();
        // 单次非阻塞抢锁：若当前已有普通刷新或凭据导入在途，立即拒绝避免并发重放一次性 RT。
        if !self
            .cache
            .acquire_lock(&lock_key, &lock_owner, OAUTH_LOCK_TTL)
            .await?
        {
            return Err(AppError::ServiceUnavailable(
                "账号当前正在执行 OAuth 刷新或凭据导入，请稍后重试".into(),
            ));
        }
        let result = self
            .recover_oauth_refresh_locked(id, input, &gate, coordinated)
            .await;
        self.cache.release_lock(&lock_key, &lock_owner).await;
        result
    }

    async fn recover_oauth_refresh_locked(
        &self,
        id: i64,
        input: &OAuthRefreshRecoverRequest,
        gate: &Arc<CredentialGate>,
        coordinated: bool,
    ) -> Result<Value, AppError> {
        let latest = self.store.get_by_id(id).await?;
        if !latest.is_claude_code() {
            return Err(AppError::BadRequest(
                "此刷新恢复入口仅适用于 Claude Code 账号".into(),
            ));
        }
        if latest.auth_type != AccountAuthType::Oauth {
            return Err(AppError::BadRequest("账号不是 OAuth 类型".into()));
        }
        let ownership = self.store.credential_ownership(id).await?;
        if let Some(expected) = input.expected_generation.as_deref() {
            if ownership.as_ref().map(|item| item.generation.as_str()) != Some(expected) {
                return Err(AppError::ServiceUnavailable(
                    "凭据归属或代次已变化，请刷新状态后核对".into(),
                ));
            }
        } else if coordinated {
            // v3 协同部署下刷新必须走唯一绑定的环境通道，且须带期望代次防止旁路或分裂。
            return Err(AppError::BadRequest(
                "协同部署下必须由已绑定运行环境的归属代次发起解锁恢复".into(),
            ));
        }

        let tui_state = self.store.tui_oauth_refresh_state(&latest).await?;
        // 同代确定终态只读核对置于 Active/work_enabled 之前，解决换票或永久停用后回包丢失导致的编排器卡死。
        if ownership.as_ref().is_none_or(CredentialOwnership::gateway_ready)
            && tui_state != TuiOAuthRefreshState::Pending
        {
            if latest.status == AccountStatus::Disabled && oauth_import_restores_auth(&latest) {
                gate.close(false);
                return Ok(json!({
                    "protocol": 1,
                    "outcome": "permanent_credential_error",
                    "unlocked": true,
                    "refreshed": false,
                    "ownership": ownership,
                    "oauth_refresh_pending": false,
                    "message": "账号已因 OAuth 凭据永久失效停用且归属已就绪，请在任务账号页重新授权"
                }));
            }
            if latest.status == AccountStatus::Active {
                gate.close(false);
                return Ok(json!({
                    "protocol": 1,
                    "outcome": "already_ready",
                    "unlocked": true,
                    "refreshed": false,
                    "ownership": ownership,
                    "oauth_refresh_pending": false,
                    "message": "凭据归属已就绪，无需解锁"
                }));
            }
            return Err(AppError::BadRequest(
                "账号不是 active 状态，请先恢复账号资格或重新授权".into(),
            ));
        }

        if latest.status != AccountStatus::Active {
            return Err(AppError::BadRequest(
                "账号不是 active 状态，请先恢复账号资格或重新授权".into(),
            ));
        }
        if !self.work_controls.snapshot(id).await?.work_enabled {
            return Err(AppError::BadRequest(
                "账号已整体停用，请先启用账号后再解锁重试刷新".into(),
            ));
        }
        let queue = self.get_or_create_queue(id, latest.concurrency).await;
        if queue.runtime_gate.snapshot()["lease"]
            .as_object()
            .is_some_and(|lease| lease.get("exclusive").and_then(Value::as_bool).unwrap_or(true))
        {
            return Err(AppError::ServiceUnavailable(
                "账号正在维护排空，请稍后再试".into(),
            ));
        }

        // 无归属账号不依赖 ownership.phase 封门，退出前必须归还内存门禁，仅靠持久 tui_oauth_refresh.pending=1 防止重放。
        struct UnownedGateGuard<'a>(&'a Arc<CredentialGate>, bool);
        impl Drop for UnownedGateGuard<'_> {
            fn drop(&mut self) {
                if self.1 {
                    self.0.close(false);
                }
            }
        }
        let mut unowned_gate_guard = UnownedGateGuard(gate, false);

        let ownership_restore = match ownership {
            Some(current) if current.gateway_ready() && tui_state == TuiOAuthRefreshState::Pending => {
                // 兼容历史上“先开归属后清 pending”崩溃残留：在锁内重新切入 reconcile 并排空在途活动。
                let restore = self.begin_owned_refresh(id).await?;
                gate.drained().await?;
                restore
            }
            Some(current)
                if current.protocol == 1
                    && current.owner == "gateway"
                    && current.phase == "reconcile" =>
            {
                let receipt = self
                    .store
                    .credential_handoff_receipt(&current.operation_id)
                    .await?
                    .ok_or_else(|| AppError::ServiceUnavailable("缺少凭据归属回执，需要核对".into()))?;
                if receipt.account_id != id
                    || receipt.identity != current.identity
                    || receipt.generation != current.generation
                    || !matches!(receipt.stage.as_str(), "committed" | "cancelled")
                {
                    return Err(AppError::BadRequest(
                        "存在未收口的凭据交接或重授权回执，请先在账号环境页对账".into(),
                    ));
                }
                gate.close(true);
                gate.drained().await?;
                let mut ready = current.clone();
                ready.phase = "ready".into();
                Some(CredentialOwnershipChange {
                    expected: Some(current),
                    next: ready,
                    receipt,
                })
            }
            Some(_) => {
                return Err(AppError::BadRequest(
                    "当前账号处于凭据交接、重授权或本地管理状态，不能通过解锁刷新恢复".into(),
                ));
            }
            None => {
                gate.close(true);
                unowned_gate_guard.1 = true;
                gate.drained().await?;
                None
            }
        };

        // 排空结束后重新读取最新凭据与归属状态，确保排空期间未发生并发换票或归属切换。
        let latest = self.store.get_by_id(id).await?;
        if !latest.is_claude_code() || latest.auth_type != AccountAuthType::Oauth {
            return Err(AppError::BadRequest("账号认证配置已变化，请刷新后核对".into()));
        }
        if latest.status != AccountStatus::Active {
            return Err(AppError::BadRequest(
                "账号状态已变化，请刷新状态后核对".into(),
            ));
        }
        let tui_state = self.store.tui_oauth_refresh_state(&latest).await?;
        if let Some(change) = &ownership_restore {
            let current = self.store.credential_ownership(id).await?;
            if current.as_ref() != change.expected.as_ref() {
                return Err(AppError::ServiceUnavailable(
                    "凭据归属已变化，请刷新状态后核对".into(),
                ));
            }
        } else if tui_state != TuiOAuthRefreshState::Pending {
            unowned_gate_guard.1 = false;
            gate.close(false);
            return Ok(json!({
                "protocol": 1,
                "outcome": "already_ready",
                "unlocked": true,
                "refreshed": false,
                "ownership": Value::Null,
                "oauth_refresh_pending": false,
                "message": "凭据归属已就绪，无需解锁"
            }));
        }

        if latest.refresh_token.is_empty() {
            let updated = self
                .store
                .finish_permanent_oauth_failure_owned(
                    &latest,
                    OAUTH_MISSING_REFRESH_TOKEN_REASON,
                    true,
                    ownership_restore.as_ref(),
                )
                .await?;
            if !updated {
                return Err(AppError::ServiceUnavailable(
                    "账号凭据已变化，请刷新状态后核对".into(),
                ));
            }
            unowned_gate_guard.1 = false;
            gate.close(false);
            self.notify_native_change(id, true);
            let next_ownership = ownership_restore.as_ref().map(|change| &change.next);
            return Ok(json!({
                "protocol": 1,
                "outcome": "permanent_credential_error",
                "unlocked": true,
                "refreshed": false,
                "ownership": next_ownership,
                "oauth_refresh_pending": false,
                "message": "账号缺少 Refresh Token，已停用账号，请在任务账号页重新授权"
            }));
        }

        // 人工恢复统一为当前 RT 登记 pending=1（同时覆盖受管 V1 与 V2），确保再次遇未知结果时具备持久保护。
        if tui_state != TuiOAuthRefreshState::Pending
            && !self.store.begin_tui_oauth_refresh(&latest).await?
        {
            return Err(AppError::ServiceUnavailable(
                "当前凭据已变化或正在刷新，请稍后核对".into(),
            ));
        }

        match crate::service::oauth::refresh_account_oauth_token_with_recovery_lease(
            &latest,
            &self.oauth_token_url,
            Duration::from_secs(30),
            input.recovery_lease.as_deref(),
        )
        .await
        {
            Ok(tokens) => {
                let updated = self
                    .store
                    .update_oauth_tokens_if_current_owned(
                        &latest,
                        &tokens.access_token,
                        &tokens.refresh_token,
                        tokens.expires_at,
                        ownership_restore.as_ref(),
                    )
                    .await?;
                if !updated {
                    return Err(AppError::ServiceUnavailable(
                        "刷新期间账号凭据已变化，请刷新页面核对".into(),
                    ));
                }
                unowned_gate_guard.1 = false;
                gate.close(false);
                self.notify_native_change(id, true);
                info!(account_id = id, "oauth refresh recovery succeeded");
                let next_ownership = ownership_restore.as_ref().map(|change| &change.next);
                Ok(json!({
                    "protocol": 1,
                    "outcome": "recovered",
                    "unlocked": true,
                    "refreshed": true,
                    "ownership": next_ownership,
                    "oauth_refresh_pending": false,
                    "message": "已解锁并刷新出新凭据，账号恢复就绪"
                }))
            }
            Err(AppError::PermanentCredential(reason)) => {
                // 使用原精确 reason 停用，保证后续重授权时 oauth_import_restores_auth() 返回 true 并自动恢复 active。
                let updated = self
                    .store
                    .finish_permanent_oauth_failure_owned(
                        &latest,
                        &reason,
                        true,
                        ownership_restore.as_ref(),
                    )
                    .await?;
                if !updated {
                    return Err(AppError::ServiceUnavailable(
                        "刷新期间账号凭据已变化，请刷新页面核对".into(),
                    ));
                }
                unowned_gate_guard.1 = false;
                gate.close(false);
                self.notify_native_change(id, true);
                warn!(
                    account_id = id,
                    "oauth refresh recovery confirmed permanent credential failure"
                );
                let next_ownership = ownership_restore.as_ref().map(|change| &change.next);
                Ok(json!({
                    "protocol": 1,
                    "outcome": "permanent_credential_error",
                    "unlocked": true,
                    "refreshed": false,
                    "ownership": next_ownership,
                    "oauth_refresh_pending": false,
                    "message": "旧 Refresh Token 已失效（invalid_grant），账号已停用，请在任务账号页重新授权"
                }))
            }
            Err(AppError::ServiceUnavailable(_)) => {
                warn!(
                    account_id = id,
                    "oauth refresh recovery rejected before-send; keeping reconcile lock"
                );
                // 前序未知刷新风险尚未解除，保持 reconcile 与 pending=1 锁定，等待修复代理后再次重试。
                let current_ownership = ownership_restore
                    .as_ref()
                    .and_then(|change| change.expected.as_ref());
                Ok(json!({
                    "protocol": 1,
                    "outcome": "before_send",
                    "unlocked": false,
                    "refreshed": false,
                    "ownership": current_ownership,
                    "oauth_refresh_pending": true,
                    "message": "代理或上游在发送前建连失败，未向 Anthropic 发送刷新请求；已保持待确认锁定，请修复代理后再次重试"
                }))
            }
            Err(_) => {
                warn!(
                    account_id = id,
                    "oauth refresh recovery remained uncertain; keeping reconcile lock"
                );
                let current_ownership = ownership_restore
                    .as_ref()
                    .and_then(|change| change.expected.as_ref());
                Ok(json!({
                    "protocol": 1,
                    "outcome": "uncertain",
                    "unlocked": false,
                    "refreshed": false,
                    "ownership": current_ownership,
                    "oauth_refresh_pending": true,
                    "message": "重试刷新结果仍未确认，已保持待确认锁定，请稍后再试或重新授权"
                }))
            }
        }
    }

    /// 查询受管状态且不解析令牌。@param id 账号。@return 归属或 None。
    pub async fn credential_ownership(
        &self,
        id: i64,
    ) -> Result<Option<CredentialOwnership>, AppError> {
        self.store.get_by_id(id).await?;
        self.store.credential_ownership(id).await
    }

    /// 受信任交接入口；同操作重试查询已提交事实，不重复导入旧凭据。
    /// @param id 原账号。@param input 同代操作证明。@return 回执及受限凭据快照。
    pub async fn credential_handoff(
        &self,
        id: i64,
        input: &CredentialOwnershipInput,
    ) -> Result<Value, AppError> {
        validate_input(input, &self.store.get_by_id(id).await?)?;
        let hash = request_hash(input)?;
        let gate = self.credential_gate(id);
        let _operation = gate.operation.lock().await;
        let mut ownership = self.store.credential_ownership(id).await?;
        let mut receipt = self
            .store
            .credential_handoff_receipt(&input.operation_id)
            .await?;
        if let Some(record) = &receipt {
            if record.account_id != id
                || record.identity != input.identity
                || record.request_hash != hash
            {
                return Err(AppError::BadRequest("凭据交接操作 ID 冲突".into()));
            }
            if input.action == "commit"
                && matches!(input.direction.as_str(), "return" | "authorize")
            {
                if let (Some(material), Some(expected)) =
                    (&input.credentials, &record.material_sha256)
                {
                    let actual = hex::encode(Sha256::digest(
                        serde_json::to_vec(material)
                            .map_err(|_| AppError::BadRequest("回交凭据格式无效".into()))?,
                    ));
                    if !bool::from(actual.as_bytes().ct_eq(expected.as_bytes())) {
                        return Err(AppError::BadRequest("回交操作的凭据摘要冲突".into()));
                    }
                }
            }
        }
        if input.action == "prepare" && receipt.is_none() {
            // reauth 允许从 reconcile 启动；在推进归属代次前按 `gate.operation -> OAuth 锁` 同序确认无在途刷新，
            // 防止普通刷新尚未收到上游回包时被提前改代，导致新签发的 RT 因 CAS 失配回滚丢失。
            let refresh_lock = if input.direction == "reauth" {
                let lock_key = format!("oauth:refresh:account:{id}");
                let lock_owner = Uuid::new_v4().to_string();
                if !self
                    .cache
                    .acquire_lock(&lock_key, &lock_owner, Duration::from_secs(30))
                    .await?
                {
                    return Err(AppError::ServiceUnavailable(
                        "账号当前正在执行 OAuth 刷新，请等待收口后再发起重授权".into(),
                    ));
                }
                ownership = self.store.credential_ownership(id).await?;
                Some((lock_key, lock_owner))
            } else {
                None
            };
            let prepare_result = async {
                let change = self
                    .prepare_credential_handoff(id, input, ownership.clone(), hash)
                    .await?;
                gate.close(true);
                self.store.change_credential_ownership(&change).await?;
                Ok::<_, AppError>(change)
            }
            .await;
            if let Some((lock_key, lock_owner)) = refresh_lock {
                self.cache.release_lock(&lock_key, &lock_owner).await;
            }
            let change = prepare_result?;
            ownership = Some(change.next);
            receipt = Some(change.receipt);
        }
        let Some(mut record) = receipt else {
            return Ok(
                json!({"protocol":1,"ownership":ownership,"receipt":null,"credentials":null}),
            );
        };
        let current = ownership.as_ref().ok_or_else(unavailable)?;
        if current.identity != input.identity {
            return Err(unavailable());
        }
        // 历史回执不能重新开放后续代次；重试只恢复当前操作已提交的最终状态。
        if current.operation_id != input.operation_id
            || matches!(record.stage.as_str(), "committed" | "cancelled")
        {
            if current.operation_id == input.operation_id {
                gate.close(!current.gateway_ready());
                if current.gateway_ready() {
                    self.notify_native_change(id, true);
                }
            }
            let snapshot = if current.operation_id == input.operation_id
                && current.gateway_ready()
                && record.stage == "committed"
            {
                let value = oauth_import_snapshot(self.store.get_by_id(id).await?)?;
                Some(
                    json!({"account_id":value.account_id,"access_token":value.access_token,
                    "refresh_token":value.refresh_token,"expires_at":value.expires_at}),
                )
            } else {
                None
            };
            return Ok(
                json!({"protocol":1,"ownership":ownership,"receipt":record,"credentials":snapshot}),
            );
        }
        gate.close(true);
        gate.drained().await?;
        let mut next = current.clone();
        if input.action == "commit" && record.stage == "prepared" {
            if input.direction == "reauth" {
                return Err(AppError::BadRequest(
                    "重新授权必须使用原登录提交入口".into(),
                ));
            }
            if matches!(input.direction.as_str(), "detach" | "retire") {
                next.owner = "local".into();
                next.phase = "ready".into();
                record.stage = "committed".into();
            } else {
                record.stage = "imported".into();
            }
            let mut change = CredentialOwnershipChange {
                expected: ownership.clone(),
                next: next.clone(),
                receipt: record.clone(),
            };
            if matches!(input.direction.as_str(), "return" | "authorize") {
                self.import_returned_credentials(id, input, &mut change)
                    .await?;
                record = change.receipt;
            } else {
                self.store.change_credential_ownership(&change).await?;
            }
            ownership = Some(next.clone());
        } else if input.action == "finish" && record.stage == "imported" {
            next.owner = "gateway".into();
            next.phase = "ready".into();
            record.stage = "committed".into();
            self.store
                .change_credential_ownership(&CredentialOwnershipChange {
                    expected: ownership.clone(),
                    next: next.clone(),
                    receipt: record.clone(),
                })
                .await?;
            ownership = Some(next.clone());
            gate.close(false);
            self.notify_native_change(id, true);
        } else if input.action == "cancel"
            && record.stage == "prepared"
            && matches!(input.direction.as_str(), "return" | "reauth")
        {
            next.owner = record.source_owner.clone();
            next.phase = record.source_phase.clone();
            record.stage = "cancelled".into();
            self.store
                .change_credential_ownership(&CredentialOwnershipChange {
                    expected: ownership.clone(),
                    next: next.clone(),
                    receipt: record.clone(),
                })
                .await?;
            ownership = Some(next.clone());
            gate.close(!next.gateway_ready());
            if next.gateway_ready() {
                self.notify_native_change(id, true);
            }
        }
        let snapshot = if matches!(record.stage.as_str(), "prepared" | "imported")
            && input.direction != "retire"
            && (input.direction != "reauth" || record.stage == "imported")
            && (!matches!(input.direction.as_str(), "return" | "authorize")
                || record.stage == "imported")
        {
            Some(oauth_import_snapshot(self.store.get_by_id(id).await?)?)
        } else {
            None
        };
        Ok(
            json!({"protocol":1,"ownership":ownership,"receipt":record,"credentials":snapshot.map(|value|
            json!({"account_id":value.account_id,"access_token":value.access_token,
                "refresh_token":value.refresh_token,"expires_at":value.expires_at}))}),
        )
    }

    async fn prepare_credential_handoff(
        &self,
        id: i64,
        input: &CredentialOwnershipInput,
        ownership: Option<CredentialOwnership>,
        hash: String,
    ) -> Result<CredentialOwnershipChange, AppError> {
        if let Some(current) = &ownership {
            if current.identity != input.identity
                || (current.phase != "ready"
                    && !(current.phase == "reconcile" && input.direction == "reauth"))
                || input.expected_generation.as_deref() != Some(current.generation.as_str())
            {
                return Err(AppError::ServiceUnavailable(
                    "原凭据归属或代次不匹配，需要核对".into(),
                ));
            }
        } else if input.expected_generation.is_some()
            || matches!(input.direction.as_str(), "return" | "create")
        {
            return Err(AppError::BadRequest(
                "缺少已确认的原凭据归属，请先核对或重新授权".into(),
            ));
        }
        let source = ownership
            .as_ref()
            .map(|value| value.owner.clone())
            .unwrap_or_else(|| "gateway".into());
        if (input.direction == "return" && source != "local")
            || (input.direction != "return" && source != "gateway")
        {
            return Err(unavailable());
        }
        if input.direction == "attach" {
            let account = self.store.get_by_id(id).await?;
            let expected = hex::encode(Sha256::digest(account.refresh_token.as_bytes()));
            if !input
                .source_refresh_sha256
                .as_deref()
                .is_some_and(|value| bool::from(value.as_bytes().ct_eq(expected.as_bytes())))
            {
                return Err(AppError::BadRequest(
                    "两端刷新凭据来源不能确认，请先核对或重新授权".into(),
                ));
            }
        }
        let next = CredentialOwnership {
            protocol: 1,
            account_id: id,
            identity: input.identity.clone(),
            owner: source.clone(),
            phase: if input.direction == "reauth" {
                "reauth"
            } else {
                "handoff"
            }
            .into(),
            generation: input.operation_id.clone(),
            operation_id: input.operation_id.clone(),
            direction: input.direction.clone(),
            lease_owner: input.lease_owner.clone(),
        };
        let receipt = CredentialHandoffReceipt {
            operation_id: input.operation_id.clone(),
            account_id: id,
            identity: input.identity.clone(),
            direction: input.direction.clone(),
            request_hash: hash,
            source_owner: source,
            source_phase: ownership
                .as_ref()
                .map(|value| value.phase.clone())
                .unwrap_or_else(|| "ready".into()),
            generation: input.operation_id.clone(),
            stage: "prepared".into(),
            material_sha256: None,
            import_operation_id: None,
        };
        Ok(CredentialOwnershipChange {
            expected: ownership,
            next,
            receipt,
        })
    }

    async fn import_returned_credentials(
        &self,
        id: i64,
        input: &CredentialOwnershipInput,
        change: &mut CredentialOwnershipChange,
    ) -> Result<(), AppError> {
        let material = input
            .credentials
            .as_ref()
            .ok_or_else(|| AppError::BadRequest("回交缺少本地当前凭据".into()))?;
        validate_material(material)?;
        if input.direction == "authorize" {
            let hash = hex::encode(Sha256::digest(material.refresh_token.as_bytes()));
            if !input
                .source_refresh_sha256
                .as_deref()
                .is_some_and(|expected| bool::from(expected.as_bytes().ct_eq(hash.as_bytes())))
            {
                return Err(AppError::BadRequest(
                    "新授权凭据与受信任来源证明不匹配".into(),
                ));
            }
        }
        let material_hash = hex::encode(Sha256::digest(
            serde_json::to_vec(material)
                .map_err(|_| AppError::BadRequest("回交凭据格式无效".into()))?,
        ));
        change.receipt.material_sha256 = Some(material_hash.clone());
        let payload = OAuthCredentialImport {
            operation_id: input.operation_id.clone(),
            owner: format!("handoff:{}", input.operation_id),
            generation: change.receipt.generation.clone(),
            email: input.identity.email.clone(),
            account_uuid: Some(input.identity.account_uuid.clone()),
            organization_uuid: input.identity.organization_uuid.clone(),
            access_token: material.access_token.clone(),
            refresh_token: material.refresh_token.clone(),
            expires_at: material.expires_at,
            subscription_type: None,
            rate_limit_tier: None,
        };
        let (key, owner) = self.acquire_oauth_credential_lock(id).await?;
        let result = async {
            let latest = self.store.get_by_id(id).await?;
            let restore_auth = oauth_import_restores_auth(&latest);
            self.store
                .import_oauth_credentials_owned(
                    &latest,
                    &payload,
                    &material_hash,
                    restore_auth,
                    Some(change),
                )
                .await
        }
        .await;
        self.cache.release_lock(&key, &owner).await;
        result
    }

    /// 将原登录维护与凭据导入放入同一事务，未知归属不得走旧导入旁路。
    /// @param id 原账号。@param input 原登录提交。@return 需要原子保存的归属回执。
    pub(super) async fn reauth_ownership_change(
        &self,
        id: i64,
        input: &OAuthCredentialImport,
    ) -> Result<Option<CredentialOwnershipChange>, AppError> {
        let Some(current) = self.store.credential_ownership(id).await? else {
            return Ok(None);
        };
        if current.owner != "gateway"
            || current.phase != "reauth"
            || current.lease_owner.as_deref() != Some(input.owner.as_str())
        {
            return Err(unavailable());
        }
        let mut receipt = self
            .store
            .credential_handoff_receipt(&current.operation_id)
            .await?
            .ok_or_else(unavailable)?;
        if receipt.stage != "prepared" {
            return Err(unavailable());
        }
        receipt.stage = "imported".into();
        receipt.import_operation_id = Some(input.operation_id.clone());
        Ok(Some(CredentialOwnershipChange {
            expected: Some(current.clone()),
            next: current,
            receipt,
        }))
    }
}
