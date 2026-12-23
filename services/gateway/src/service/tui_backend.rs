//! 账号级转发切换。生效值继续由 accounts.request_backend 持有。

use futures_util::{StreamExt, stream};
use serde_json::{Value, json};
use std::sync::Arc;
use std::sync::atomic::Ordering;
use std::time::Duration;
use tokio::sync::{MutexGuard, OwnedRwLockReadGuard, broadcast};
use tokio::time::{Instant, MissedTickBehavior, interval};
use tracing::{debug, warn};

use crate::error::AppError;
use crate::model::account::{Account, AccountStatus};
use crate::service::account::{AccountQueue, AccountService};
use crate::service::diagnostics::tui_admission_rejected;
use crate::service::runtime_bridge::{account_config_permit, account_route_config_permit};
use crate::service::runtime_transport::{
    TuiBindingStatus, TuiReadySender, TuiRollbackReadiness, TuiV2Unavailable, ready_tui_sender,
    tui_direct_prerequisite, tui_fixture, tui_input_rejection, tui_rollback_readiness,
    tui_same_binding, tui_scope, tui_switch_status, tui_transition_status,
};
use crate::service::system_update::background_admission;
use crate::service::tui_native_drain::{self, NativeTurn};
use crate::store::account_store::TuiBackendSnapshot;

pub(crate) const TUI_V2: &str = "tui_v2";

/// 在普通槽位等待期间冻结原账号路由和 sender 代次。
pub(super) struct TuiRequestRoute {
    _route: OwnedRwLockReadGuard<()>,
    queue: Arc<AccountQueue>,
    pub(super) binding: String,
}

impl TuiRequestRoute {
    /// 判断该轮能否通过登记唤醒环境。@param service 账号服务。@param account 当前账号。
    /// @param continuation 是否为原工具回传。@return 是否允许唤醒。
    pub(super) async fn may_wake_v2(
        &self,
        service: &AccountService,
        account: &Account,
        continuation: bool,
    ) -> Result<bool, AppError> {
        if tui_fixture(account) {
            return Ok(true);
        }
        if continuation {
            return Ok(false);
        }
        if self.queue.runtime_gate.node_migration_draining() {
            tui_admission_rejected("tui_wake_node_migration");
            return Err(AppError::AdmissionLimited { retry_after: 1 });
        }
        let _config = self.queue.tui_config.lock().await;
        let state = service.tui_backend(account.id).await?;
        if !state.target.is_empty() {
            tui_admission_rejected("tui_wake_backend_draining");
            return Err(AppError::AdmissionLimited { retry_after: 1 });
        }
        Ok(!tui_native_drain::occupied_v2(service.tui_database(), account.id).await?)
    }

    /// 登记已核验 sender 上的本轮。@param service 账号服务。@param account 当前账号。
    /// @param owner 要登记的入口主体与会话。@param body 公开 Messages。@param sender 已核验 sender。
    /// @param continuation 是否带工具回执。@param recovery 原轮恢复证明。@param fork 分叉的原绑定。
    /// @param request_key 可选请求摘要，用于与独立历史分叉建立跨网关双向原子互斥。
    /// @return 冻结的绑定、轮次和当前排空状态。
    #[allow(clippy::too_many_arguments)]
    pub(super) async fn begin_v2(
        &self,
        service: &AccountService,
        account: &Account,
        owner: Option<(i64, Option<&str>)>,
        body: &Value,
        sender: &TuiReadySender,
        continuation: bool,
        recovery: Option<tui_native_drain::ReceiptRow>,
        fork: Option<&tui_native_drain::ReceiptFork>,
        request_key: Option<&[u8; 32]>,
    ) -> Result<(String, Option<NativeTurn>, bool), AppError> {
        let _config = self.queue.tui_config.lock().await;
        let mut state = service.tui_backend(account.id).await?;
        let unavailable = || sender.binding_unavailable();
        if state.active != TUI_V2 || state.binding.is_empty() {
            tui_admission_rejected("tui_turn_route_changed");
            return Err(unavailable());
        }
        let draining = !state.target.is_empty();
        if draining && (!continuation || fork.is_some()) {
            tui_admission_rejected("tui_turn_backend_draining");
            return Err(AppError::AdmissionLimited { retry_after: 1 });
        }
        let same = tui_same_binding(&state.binding, &sender.key);
        let install = sender.install_generation(&state.binding).is_some();
        if !same
            && ((continuation && !install)
                || state.binding != self.binding
                || !sender.can_advance(&state.binding))
        {
            tui_admission_rejected("tui_turn_sender_binding");
            return Err(unavailable());
        }
        if state.binding != sender.key
            && (!continuation || install)
            && sender.idle
            && let Some(saved) =
                advance_binding(service, account, &state, &sender.key, false).await?
        {
            state = saved;
        }
        if !tui_same_binding(&state.binding, &sender.key) {
            tui_admission_rejected("tui_turn_binding_not_advanced");
            return Err(unavailable());
        }
        // 无显式会话时，原轮登记需要消息数组生成历史摘要。结构错误应保留公开输入分类。
        if !body["messages"].is_array() {
            return Err(tui_input_rejection("invalid_messages").expect("固定 Messages 输入分类"));
        }
        let old_receipt = if continuation && fork.is_none() && recovery.is_none() && let Some(owner) = owner {
            tui_native_drain::install_waiting_binding(
                &service.tui_database(), account.id, owner, body, |binding| sender.install_generation(binding),
            ).await?
        } else {
            None
        };
        let turn = if let (Some((binding, generation)), Some(owner)) = (old_receipt, owner) {
            let turn = tui_native_drain::claim_with_request_key(
                service.tui_database(),
                account.id,
                owner,
                body,
                binding,
                draining,
                request_key,
            )
            .await?;
            Some(turn.with_install_handoff(generation, state.binding.clone()))
        } else if let (Some(fork), Some(owner)) = (fork, owner) {
            Some(fork.claim(service.tui_database(), account.id, &state.binding, owner).await?)
        } else if let (Some(row), Some(owner)) = (recovery, owner) {
            Some(row.pending(
                service.tui_database(),
                account.id,
                &state.binding,
                owner,
                body,
                request_key,
            )?)
        } else if let Some(owner) = owner {
            Some(
                tui_native_drain::claim_with_request_key(
                    service.tui_database(),
                    account.id,
                    owner,
                    body,
                    state.binding.clone(),
                    draining,
                    request_key,
                )
                .await
                .inspect_err(|error| {
                    if matches!(error, AppError::AdmissionLimited { .. } | AppError::ServiceUnavailable(_)) {
                        tui_admission_rejected("tui_turn_claim");
                    }
                })?,
            )
        } else {
            None
        };
        // 与对账共用路由锁；探测期间开始的任何发送都必须使旧空闲证明失效。
        self.queue
            .tui_turn_generation
            .fetch_add(1, Ordering::Relaxed);
        Ok((state.binding, turn, draining))
    }

    /// 取得发送边界的配置锁并重新确认意向。@param service 账号服务。@param id 当前账号。
    /// @param binding 本轮冻结的实际绑定。@param continuation 受信 sender 确认的原轮类别。
    /// @return 持有到发送许可确认的锁。
    pub(super) async fn allow_submit(
        &self,
        service: &AccountService,
        id: i64,
        binding: &str,
        continuation: bool,
    ) -> Result<MutexGuard<'_, ()>, AppError> {
        let config = self.queue.tui_config.lock().await;
        let state = service.tui_backend(id).await?;
        if state.active != TUI_V2 || state.binding != binding {
            return Err(AppError::ServiceUnavailable("V2 原轮环境代次待核对".into()));
        }
        if !state.target.is_empty() && !continuation {
            return Err(AppError::AdmissionLimited { retry_after: 1 });
        }
        Ok(config)
    }
}

async fn reconcile_locked(
    service: &AccountService,
    account: &Account,
    queue: &AccountQueue,
    state: TuiBackendSnapshot,
) -> Result<TuiBackendSnapshot, AppError> {
    if state.target.is_empty()
        || (state.target == TUI_V2 && state.active != TUI_V2 && account.status != AccountStatus::Active)
    {
        return Ok(state);
    }
    // 响应头前由路由读锁保护。HTTP 在途由账号活动门禁保护。V2 等工具的会话由 sender 核对。
    let Ok(_route) = queue.tui_route.try_write() else {
        return Ok(state);
    };
    let fixture = tui_fixture(account);
    let active_v2 = state.active == TUI_V2;
    let unbound_v2 = active_v2 && state.target != TUI_V2 && state.binding.is_empty();
    let leaving_v2 = active_v2 && state.target != TUI_V2;
    let _update_activity = if leaving_v2 {
        let Some(activity) = background_admission()? else {
            return Ok(state);
        };
        Some(activity)
    } else {
        None
    };
    if fixture
        && ((active_v2
            && tui_native_drain::occupied_v2(service.tui_database(), account.id).await?)
            || idle_binding(account, &state.binding, false, false)
                .await
                .is_none())
    {
        return Ok(state);
    }
    let permit = if fixture {
        account_config_permit(service, account, true, None).await
    } else {
        // 转发方式只改 Gateway 路由，继续由编排器管理已有容器生命周期。
        account_route_config_permit(service, account)
            .await
            .map(Some)
    };
    let Ok(permit) = permit else {
        return Ok(state);
    };
    if !fixture
        && active_v2
        && tui_native_drain::occupied_v2(service.tui_database(), account.id).await?
    {
        return Ok(state);
    }
    let (confirmed, stopped) = if fixture || unbound_v2 {
        (state.binding.clone(), false)
    } else if leaving_v2 {
        let Ok(Some(readiness)) = tui_rollback_readiness(account, &state.binding).await else {
            return Ok(state);
        };
        (String::new(), readiness == TuiRollbackReadiness::Stopped)
    } else {
        let require_direct = state.target == TUI_V2 && !fixture;
        let Some(binding) = idle_binding(account, &state.binding, require_direct, false).await
        else {
            return Ok(state);
        };
        (binding, false)
    };
    let next_binding = if state.target == TUI_V2 {
        &confirmed
    } else {
        ""
    };
    let saved = service
        .update_tui_backend(account.id, &state, &state.target, "", next_binding)
        .await?;
    drop(permit);
    if saved.active == "native293" && !stopped {
        service.request_native_wake(account.id);
    }
    Ok(saved)
}

async fn idle_binding(
    account: &Account,
    registered: &str,
    require_direct: bool,
    require_current: bool,
) -> Option<String> {
    idle_binding_status(account, registered, require_direct, require_current).await.map(|status| status.key)
}

async fn idle_binding_status(
    account: &Account, registered: &str, require_direct: bool, require_current: bool,
) -> Option<TuiBindingStatus> {
    let status = tui_transition_status(account).await.ok()?;
    (status.idle
        && (!require_current || status.current_release)
        && status.can_advance(registered)
        && (!require_direct || status.direct_https))
        .then_some(status)
}

/// 在已持有账号配置序列时推进已核验的绑定。后台调用同时持有账号路由写锁。
/// @param service 网关账号服务。@param account 原账号。@param state 原修订。
/// @param candidate 首次观察到的发送器。@param background 是否需要维护准入。
/// @return 已保存的新绑定，仍忙或现场变化时为空。
async fn advance_binding(
    service: &AccountService,
    account: &Account,
    state: &TuiBackendSnapshot,
    candidate: &str,
    background: bool,
) -> Result<Option<TuiBackendSnapshot>, AppError> {
    let Ok(_permit) = account_route_config_permit(service, account).await else {
        return Ok(None);
    };
    let Some(status) = idle_binding_status(account, &state.binding, !tui_fixture(account), background).await else {
        return Ok(None);
    };
    if status.key != candidate
        || (status.install_generation(&state.binding).is_none()
            && tui_native_drain::occupied_v2(service.tui_database(), account.id).await?)
    {
        return Ok(None);
    }
    // 探测在全局维护活动之外进行。只在比较写入期间登记，避免切换等待 SSH。
    let _activity = if background {
        let Some(activity) = background_admission()? else {
            return Ok(None);
        };
        Some(activity)
    } else {
        None
    };
    service
        .update_tui_backend(account.id, state, TUI_V2, "", candidate)
        .await
        .map(Some)
}

/// 登记、取消或尝试提交账号配置。调用方持同账号的配置序列锁。
/// @param service 账号服务。@param account 原账号。@param queue 同账号队列。
/// @param target 转发方式。@param expected 编辑时读取的修订。@return 账号管理视图。
pub(crate) async fn change_locked(
    service: &AccountService,
    account: &Account,
    queue: &AccountQueue,
    target: &str,
    expected: Option<i64>,
) -> Result<Value, AppError> {
    if !tui_scope(account) {
        return Err(AppError::BadRequest("账号没有已配置的 V2 运行环境".into()));
    }
    if expected.is_none() && !tui_fixture(account) {
        return Err(AppError::BadRequest("请提供账号转发方式的当前修订".into()));
    }
    let before = service.tui_backend(account.id).await?;
    if !matches!(target, "native293" | TUI_V2) {
        return Err(AppError::BadRequest("未知转发方式".into()));
    }
    if target == TUI_V2 && before.active != TUI_V2 && account.status != AccountStatus::Active {
        return Err(AppError::BadRequest(
            "当前账号未启用，无法切换到交互 V2".into(),
        ));
    }
    let pending = if target == before.active { "" } else { target };
    // 相同意向的重试不推进配置，也不会重新执行 quiesce。
    if pending == before.target {
        let ready = tui_transition_status(account).await;
        return Ok(view(account, &before, ready.as_ref().map_err(|reason| *reason)));
    }
    if expected.is_some_and(|version| version != before.revision) {
        return Err(AppError::SchedulingConflict);
    }
    let ready = if pending == TUI_V2 {
        Ok(tui_switch_status(account).await?)
    } else {
        tui_transition_status(account).await
    };
    let binding = if pending.is_empty() && before.active != TUI_V2 {
        ""
    } else if before.active == TUI_V2 || !before.binding.is_empty() {
        before.binding.as_str()
    } else {
        ready
            .as_ref()
            .map(|status| status.key.as_str())
            .unwrap_or("")
    };
    let saved = service
        .update_tui_backend(account.id, &before, &before.active, pending, binding)
        .await?;
    let state = reconcile_locked(service, account, queue, saved).await?;
    Ok(view(account, &state, ready.as_ref().map_err(|reason| *reason)))
}

fn view(
    account: &Account,
    state: &TuiBackendSnapshot,
    runtime: Result<&TuiBindingStatus, TuiV2Unavailable>,
) -> Value {
    let mut value = json!(account);
    attach_status(&mut value, account, state, runtime);
    value
}

/// 回报 V1 生效动作。@param value 账号管理视图。@param account 账号配置。
/// @param backend 当前生效的转发方式。@return 无。
pub(crate) fn append_v1_system_prompt(value: &mut Value, account: &Account, backend: &str) {
    if backend == "native293" {
        value["client_system_prompt_policy"] = json!(account.effective_native_system_prompt_policy());
    } else if let Some(fields) = value.as_object_mut() {
        fields.remove("client_system_prompt_policy");
    }
}

fn attach_status(
    value: &mut Value,
    account: &Account,
    state: &TuiBackendSnapshot,
    runtime: Result<&TuiBindingStatus, TuiV2Unavailable>,
) {
    value["request_backend"] = json!(state.active);
    value["request_backend_pending"] = json!((!state.target.is_empty()).then_some(&state.target));
    value["request_backend_revision"] = json!(state.revision);
    let reason = if account.status != AccountStatus::Active {
        Some(TuiV2Unavailable::AccountInactive)
    } else if let Some(reason) = tui_direct_prerequisite(account) {
        Some(reason)
    } else {
        match runtime {
            Err(reason) => Some(reason),
            Ok(status) if !tui_fixture(account) && !status.direct_https => {
                Some(TuiV2Unavailable::DirectUnavailable)
            }
            Ok(status)
                if !(state.active != TUI_V2 && state.binding.is_empty()
                    || tui_same_binding(&state.binding, &status.key)
                    || status.idle && status.can_advance(&state.binding)) =>
            {
                Some(TuiV2Unavailable::BindingUnverified)
            }
            Ok(_) => None,
        }
    };
    let runtime = runtime.ok();
    value["tui_v2_available"] = json!(reason.is_none());
    value["tui_v2_unavailable_reason"] = json!(reason);
    value["tui_direct_available"] =
        json!(reason.is_none() && runtime.is_some_and(|status| status.direct_https));
    if state.active == TUI_V2 {
        let bound_runtime = runtime.filter(|status| tui_same_binding(&state.binding, &status.key));
        value["tui_v2_cli_version"] =
            json!(bound_runtime.and_then(|status| status.cli_version.as_deref()));
        value["client_system_prompt_policy"] = json!(account.effective_tui_system_prompt_policy());
        value["tui_system_prompt_policy_available"] =
            json!(bound_runtime.is_some_and(|status| status.system_prompt_policy));
        value["tui_subagent_prompt_available"] =
            json!(bound_runtime.is_some_and(|status| status.subagent_prompt));
    } else {
        append_v1_system_prompt(value, account, &state.active);
    }
    if !state.target.is_empty() {
        value["request_backend_wait_reason"] = json!(if runtime
            .is_some_and(|status| status.can_advance(&state.binding))
        {
            "draining"
        } else {
            "runtime_unconfirmed"
        });
    }
}

/// 为真实账号管理视图只读查询持久状态和运行能力。
/// @param service 账号服务。@param account 原账号。@param value 原管理视图。@return 读取结果。
pub(crate) async fn append_view(
    service: &AccountService,
    account: &Account,
    value: &mut Value,
) -> Result<(), AppError> {
    if !tui_scope(account) && account.request_backend != TUI_V2 {
        return Ok(());
    }
    let state = service.tui_backend(account.id).await?;
    let runtime = tui_transition_status(account).await;
    attach_status(value, account, &state, runtime.as_ref().map_err(|reason| *reason));
    Ok(())
}

/// 环境就绪通知优先承接。按节点同步的既有周期补偿早到、丢失或重启后的通知。
/// @param service 网关账号服务。@param ready 已运行环境的就绪通知。@return 持续运行至进程退出。
pub(super) async fn reconcile_active_bindings(
    service: Arc<AccountService>,
    mut ready: broadcast::Receiver<i64>,
) {
    let mut timer = interval(Duration::from_secs(15));
    timer.set_missed_tick_behavior(MissedTickBehavior::Skip);
    loop {
        let notified = tokio::select! {
            result = ready.recv() => match result {
                Ok(id) => Some(id),
                Err(broadcast::error::RecvError::Lagged(_)) => None,
                Err(broadcast::error::RecvError::Closed) => return,
            },
            _ = timer.tick() => None,
        };
        // 探测只在中央已开放时安排，实际写入仍要在同一边界重新取得维护活动。
        match background_admission() {
            Ok(Some(_)) => {}
            Ok(None) => continue,
            Err(error) => {
                warn!(%error, "V2 绑定续接暂待维护状态核对");
                continue;
            }
        }
        let accounts = if let Some(id) = notified {
            vec![id]
        } else {
            let accounts = sqlx::query_scalar::<_, i64>(
                "SELECT i.account_id FROM tui_backend_intents i
                 JOIN accounts a ON a.id=i.account_id
                 WHERE a.request_backend=$1 AND a.status='active' AND i.target='' AND i.binding<>''",
            )
            .bind(TUI_V2)
            .fetch_all(&service.tui_database())
            .await;
            let Ok(accounts) = accounts else {
                warn!("V2 绑定续接账号暂时无法读取");
                continue;
            };
            accounts
        };
        let service = &service;
        stream::iter(accounts)
            .for_each_concurrent(2, |id| async move {
                if let Err(error) = reconcile_active_binding(service, id).await {
                    debug!(account_id=id, %error, "V2 绑定续接暂待对账");
                }
            })
            .await;
    }
}

async fn reconcile_active_binding(service: &AccountService, id: i64) -> Result<(), AppError> {
    let account = service.get_account(id).await?;
    if account.status != AccountStatus::Active
        || !tui_scope(&account)
        || tui_direct_prerequisite(&account).is_some()
    {
        return Ok(());
    }
    let before = service.tui_backend(id).await?;
    if before.active != TUI_V2 || !before.target.is_empty() || before.binding.is_empty() {
        return Ok(());
    }
    let Some(candidate) =
        idle_binding(&account, &before.binding, !tui_fixture(&account), true).await
    else {
        return Ok(());
    };
    if tui_same_binding(&before.binding, &candidate) {
        return Ok(());
    }
    let queue = service.get_or_create_queue(id, account.concurrency).await;
    let Ok(_config) = queue.tui_config.try_lock() else {
        return Ok(());
    };
    let Ok(_route) = queue.tui_route.try_write() else {
        return Ok(());
    };
    let account = service.get_account(id).await?;
    let state = service.tui_backend(id).await?;
    if state.revision == before.revision
        && state.active == TUI_V2
        && account.status == AccountStatus::Active
        && tui_scope(&account)
        && tui_direct_prerequisite(&account).is_none()
        && advance_binding(service, &account, &state, &candidate, true)
            .await?
            .is_some()
    {
        debug!(account_id = id, "已承接 V2 发送器绑定");
    }
    Ok(())
}

/// 响应退场优先对账该账号。定期扫描用于补查未明状态及进程恢复后的持久意向。
/// @param service 网关账号服务。@param retirements 已归还槽位的通知。@return 持续运行至进程退出。
pub(super) async fn reconcile_intents(
    service: Arc<AccountService>,
    mut retirements: broadcast::Receiver<i64>,
) {
    let mut timer = interval(Duration::from_secs(1));
    timer.set_missed_tick_behavior(MissedTickBehavior::Skip);
    let mut terminal_cleanup = interval(Duration::from_secs(60));
    terminal_cleanup.set_missed_tick_behavior(MissedTickBehavior::Skip);
    loop {
        let (accounts, trigger) = tokio::select! {
            retired = retirements.recv() => match retired {
                Ok(id) => (vec![id], "response_retired"),
                // 通知有界。落盘意向由下次周期对账继续处理。
                Err(broadcast::error::RecvError::Lagged(_)) => continue,
                Err(broadcast::error::RecvError::Closed) => return,
            },
            _ = terminal_cleanup.tick() => {
                if let Err(error) = tui_native_drain::prune_terminal(service.tui_database()).await {
                    warn!(%error, "V2 过期终态摘要待清理");
                }
                continue;
            }
            _ = timer.tick() => {
                let accounts = sqlx::query_scalar::<_, i64>(
                    "SELECT account_id FROM tui_backend_intents WHERE target<>''",
                )
                .fetch_all(&service.tui_database())
                .await;
                let Ok(accounts) = accounts else {
                    warn!("V2 切换意向暂时无法读取");
                    continue;
                };
                (accounts, "periodic")
            }
        };
        for id in accounts {
            if let Err(error) = reconcile_account(&service, id, trigger).await {
                warn!(account_id=id, %error, "V2 切换暂待对账");
            }
        }
    }
}

async fn reconcile_account(
    service: &AccountService,
    id: i64,
    trigger: &str,
) -> Result<(), AppError> {
    let original = service.get_account(id).await?;
    if !tui_scope(&original) {
        return Ok(());
    }
    if service.tui_backend(id).await?.target.is_empty() {
        return Ok(());
    }
    let queue = service.get_or_create_queue(id, original.concurrency).await;
    let Ok(_config) = queue.tui_config.try_lock() else {
        return Ok(());
    };
    let account = service.get_account(id).await?;
    if tui_scope(&account) {
        let state = service.tui_backend(id).await?;
        if !state.target.is_empty() {
            debug!(
                account_id = id,
                trigger,
                reason = "tui_reconcile_attempt",
                "检查 V2 待切账号"
            );
            let revision = state.revision;
            let result = reconcile_locked(service, &account, &queue, state).await?;
            if result.revision != revision {
                debug!(
                    account_id = id,
                    trigger,
                    reason = "tui_reconcile_applied",
                    "已应用 V2 切换"
                );
            }
        }
    }
    Ok(())
}

async fn bind_selected_v2(
    service: &AccountService,
    account: &Account,
    queue: &AccountQueue,
    state: &TuiBackendSnapshot,
    deadline: Instant,
) -> Result<TuiBackendSnapshot, AppError> {
    let busy = || AppError::AdmissionLimited { retry_after: 1 };
    let _route = queue.tui_route.try_write().map_err(|_| busy())?;
    if queue.runtime_gate.node_migration_draining() {
        return Err(busy());
    }
    let sender = ready_tui_sender(account, deadline, true, None).await?;
    if !sender.idle || tui_native_drain::occupied_v2(service.tui_database(), account.id).await? {
        return Err(busy());
    }
    let _permit = account_route_config_permit(service, account)
        .await
        .map_err(|_| busy())?;
    // 按需启动持有编排自己的许可。启动完成后在账号配置门内重读，防止保存已换批的绑定。
    let current = ready_tui_sender(account, deadline, false, None).await?;
    if !current.idle || current.key != sender.key {
        return Err(current.binding_unavailable());
    }
    service
        .update_tui_backend(account.id, state, TUI_V2, "", &current.key)
        .await
}

/// 冻结请求的生效后端。已登记的原工具续轮沿原会话继续。
/// @param service 账号服务。@param account 已选定账号。@param bootstrap_deadline 首次注册所用的新问截止。
/// @return 生效账号及路由快照。
pub(super) async fn request_route(
    service: &AccountService,
    mut account: Account,
    bootstrap_deadline: Option<Instant>,
) -> Result<(Account, Option<TuiRequestRoute>), AppError> {
    if !tui_scope(&account) {
        if account.request_backend == TUI_V2 {
            tui_admission_rejected("tui_route_scope_unavailable");
            return Err(AppError::ServiceUnavailable("V2 环境不可用".into()));
        }
        return Ok((account, None));
    }
    let queue = service
        .get_or_create_queue(account.id, account.concurrency)
        .await;
    // 登记和冻结在同一序列中。请求读锁不占 HTTP 槽，已有工具续轮可以同时取得读锁。
    let config = queue.tui_config.lock().await;
    account = service.get_account(account.id).await?;
    let mut state = service.tui_backend(account.id).await?;
    if state.active == TUI_V2
        && state.binding.is_empty()
        && state.target.is_empty()
        && account.status == AccountStatus::Active
        && !tui_fixture(&account)
        && let Some(deadline) = bootstrap_deadline
    {
        // 只有持久值已经选定 V2 的账号可以在新轮登记首个绑定。
        state = bind_selected_v2(service, &account, &queue, &state, deadline).await?;
    }
    let route = queue.tui_route.clone().read_owned().await;
    drop(config);
    account.request_backend = state.active;
    if !state.target.is_empty() && account.request_backend != TUI_V2 {
        return Err(AppError::AdmissionLimited { retry_after: 1 });
    }
    Ok((
        account,
        Some(TuiRequestRoute {
            _route: route,
            queue,
            binding: state.binding,
        }),
    ))
}
