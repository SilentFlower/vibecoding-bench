//! 用原发送器的只读状态收口已退出的 V2 工具轮。

use futures_util::{StreamExt, stream};
use serde::Serialize;
use std::collections::HashMap;
use std::sync::Arc;
use std::sync::atomic::Ordering;
use std::time::Duration;
use tokio::sync::broadcast;
use tokio::time::{Instant, MissedTickBehavior, interval};
use tracing::warn;

use crate::error::AppError;
use crate::service::account::AccountService;
use crate::service::request_session::valid_id;
use crate::service::runtime_transport::{
    TuiReceiptLookups, TuiReceiptProbe, tui_receipt_status, tui_same_binding,
};
use crate::service::system_update;
use crate::service::tui_native_drain::{
    ReceiptRow, is_turn_live, receipt_page, receipt_row, retire_orphan,
};

const PAGE_SIZE: usize = 24;
const PROBE_CONCURRENCY: usize = 8;
const SCAN_INTERVAL: Duration = Duration::from_secs(5);
// 已停放的工具组已持久化，复核放宽到现有发送器绑定的 15 秒补偿周期。
const PARKED_RECHECK_INTERVAL: Duration = Duration::from_secs(15);

/// 单条回执核对的公开状态。
#[derive(Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ReceiptState {
    Waiting,
    Parked,
    Recoverable,
    Deferred,
    BindingChanged,
    Recovered,
    RecoveredDeliveryUnknown,
}

/// 系统更新页使用的脱敏单条回执。
#[derive(Serialize)]
pub(crate) struct ReceiptView {
    id: String,
    account_id: i64,
    account_name: String,
    revision: String,
    state: ReceiptState,
}

impl ReceiptView {
    fn new(row: &ReceiptRow, account_name: String, state: ReceiptState) -> Self {
        Self {
            id: row.id.clone(),
            account_id: row.account_id,
            account_name,
            revision: row.revision(),
            state,
        }
    }
}

/// 待核对回执分页。游标仅包括上一页已公开的记录标识。
#[derive(Serialize)]
pub(crate) struct ReceiptPage {
    items: Vec<ReceiptView>,
    next: Option<String>,
}

struct ParkedCheck {
    account_id: i64,
    revision: String,
    interval: Duration,
    next_check: Instant,
}

#[derive(Default)]
struct ParkedChecks(HashMap<String, ParkedCheck>);

impl ParkedChecks {
    fn deferred(&self, row: &ReceiptRow, now: Instant) -> bool {
        self.0
            .get(&row.id)
            .is_some_and(|check| now < check.next_check && check.revision == row.revision())
    }

    fn observe(&mut self, row: &ReceiptRow, view: ReceiptView, started: Instant) {
        let previous = self.0.remove(&view.id);
        if view.state == ReceiptState::Parked && row.waiting_group().is_some() {
            let interval = previous
                .filter(|check| check.revision == view.revision)
                .map_or(SCAN_INTERVAL, |check| {
                    (check.interval + SCAN_INTERVAL).min(PARKED_RECHECK_INTERVAL)
                });
            self.0.insert(
                view.id,
                ParkedCheck {
                    account_id: view.account_id,
                    revision: view.revision,
                    interval,
                    next_check: started + interval,
                },
            );
        }
    }

    fn wake(&mut self, account: i64, now: Instant) -> Vec<String> {
        let mut ids = Vec::new();
        self.0.retain(|id, check| {
            if check.account_id != account || check.interval <= SCAN_INTERVAL {
                return true;
            }
            // 通知可以取消延后，相邻探测仍至少间隔一个正常周期。
            let earliest = check.next_check - (check.interval - SCAN_INTERVAL);
            if now < earliest {
                check.next_check = earliest;
                check.interval = SCAN_INTERVAL;
                return true;
            }
            ids.push(id.clone());
            false
        });
        ids
    }
}

/// 只读核对当前发送器。@param service 网关账号服务。@param row 原记录。
/// @param recover 是否尝试自动收口。@param lookups 同批后台绑定查询。
/// @return 公开核对结果及账号名称。
async fn inspect(
    service: &AccountService,
    row: &ReceiptRow,
    recover: bool,
    lookups: Option<&TuiReceiptLookups>,
) -> Result<ReceiptView, AppError> {
    let account = match service.get_account(row.account_id).await {
        Ok(account) => account,
        Err(AppError::NotFound) => {
            return Ok(ReceiptView::new(
                row,
                format!("账号 #{}", row.account_id),
                ReceiptState::BindingChanged,
            ));
        }
        Err(error) => return Err(error),
    };
    let view = |state| ReceiptView::new(row, account.name.clone(), state);
    if let Some(unknown) = row.recovered() {
        return Ok(view(if unknown {
            ReceiptState::RecoveredDeliveryUnknown
        } else {
            ReceiptState::Recovered
        }));
    }
    let queue = service
        .get_or_create_queue(account.id, account.concurrency)
        .await;
    let (principal_id, session_id) = row.sender_identity();
    let probe = (principal_id > 0 && valid_id(&session_id)).then_some(TuiReceiptProbe {
        tool_group: row.waiting_group(),
        previous_generation: None,
        principal_id,
        session_id,
    });
    let generation = if probe.is_some() {
        if is_turn_live(&row.id) {
            return Ok(view(ReceiptState::Waiting));
        }
        None
    } else {
        let generation = queue.tui_route.try_write().ok().and_then(|_route| {
            (queue.active_request_count() == 0)
                .then(|| queue.tui_turn_generation.load(Ordering::Relaxed))
        });
        if recover && generation.is_none() {
            return Ok(view(ReceiptState::Waiting));
        }
        generation
    };
    let state = service.tui_backend(account.id).await?;
    if state.active != "tui_v2" || state.binding.is_empty() {
        return Ok(view(ReceiptState::BindingChanged));
    }
    // 原节点可能失联，远程只读请求期间不占用网关的账号或维护写入许可。
    let Ok(sender) = tui_receipt_status(
        &account,
        &row.binding,
        probe.as_ref(),
        lookups.map(|lookups| (lookups, state.revision)),
    )
    .await
    else {
        return Ok(view(ReceiptState::Deferred));
    };
    let install = sender.install_generation(&row.binding).is_some();
    if !(state.binding == row.binding && tui_same_binding(&row.binding, &sender.key)
        || install && (state.binding == row.binding || tui_same_binding(&state.binding, &sender.key)))
    {
        return Ok(view(ReceiptState::BindingChanged));
    }
    if sender.receipt_parked {
        return Ok(view(ReceiptState::Parked));
    }
    if !sender.idle || (probe.is_none() && generation.is_none()) {
        return Ok(view(ReceiptState::Waiting));
    }
    if !recover {
        return Ok(view(ReceiptState::Recoverable));
    }
    let _route = if generation.is_some() {
        let Ok(route) = queue.tui_route.try_write() else {
            return Ok(view(ReceiptState::Waiting));
        };
        Some(route)
    } else {
        None
    };
    let Ok(_config) = queue.tui_config.try_lock() else {
        return Ok(view(ReceiptState::Waiting));
    };
    // 配置锁与新认领互斥，逐轮探测只在落盘前复核目标轮的存活状态。
    let busy = if let Some(generation) = generation {
        queue.active_request_count() != 0
            || queue.tui_turn_generation.load(Ordering::Relaxed) != generation
    } else {
        is_turn_live(&row.id)
    };
    if busy {
        return Ok(view(ReceiptState::Waiting));
    }
    let Some(_admission) = system_update::background_admission()? else {
        return Ok(view(ReceiptState::Recoverable));
    };
    let current = service.tui_backend(account.id).await?;
    if current.active != state.active
        || current.revision != state.revision
        || current.binding != state.binding
    {
        return Ok(view(ReceiptState::BindingChanged));
    }
    let pool = service.tui_database();
    if retire_orphan(&pool, row).await? {
        return Ok(view(if row.delivery_unknown() {
            ReceiptState::RecoveredDeliveryUnknown
        } else {
            ReceiptState::Recovered
        }));
    }
    match receipt_row(&pool, row.account_id, &row.id)
        .await?
        .filter(|current| current.revision() == row.revision())
        .and_then(|current| current.recovered())
    {
        Some(true) => Ok(view(ReceiptState::RecoveredDeliveryUnknown)),
        Some(false) => Ok(view(ReceiptState::Recovered)),
        None => Err(stale_receipt()),
    }
}

fn stale_receipt() -> AppError {
    AppError::Conflict("工具回执已经变化，请刷新更新页".into())
}

/// 读取管理页上的待核对回执。@param service 网关账号服务。@param after 页游标。@return 脱敏分页。
pub(crate) async fn list(service: &AccountService, after: &str) -> Result<ReceiptPage, AppError> {
    if !after.is_empty() && !valid_id(after) {
        return Err(AppError::BadRequest("工具回执页游标无效".into()));
    }
    let mut rows = receipt_page(&service.tui_database(), after, (PAGE_SIZE + 1) as i64).await?;
    let next = if rows.len() > PAGE_SIZE {
        rows.pop();
        rows.last().map(|row| row.id.clone())
    } else {
        None
    };
    let mut items = Vec::with_capacity(rows.len());
    let mut results = stream::iter(
        rows.into_iter()
            .map(|row| async move { inspect(service, &row, false, None).await }),
    )
    .buffered(PROBE_CONCURRENCY);
    while let Some(result) = results.next().await {
        items.push(result?);
    }
    Ok(ReceiptPage { items, next })
}

/// 立即核对并尝试恢复一条原回执。@param service 网关账号服务。@param account 原账号。
/// @param id 原记录。@param revision 管理视图看到的原阶段。@return 最终核对结果。
pub(crate) async fn recover(
    service: &AccountService,
    account: i64,
    id: &str,
    revision: &str,
) -> Result<ReceiptView, AppError> {
    if account <= 0
        || !valid_id(id)
        || revision.len() != 64
        || !revision.bytes().all(|byte| byte.is_ascii_hexdigit())
    {
        return Err(AppError::BadRequest("工具回执恢复参数无效".into()));
    }
    let row = receipt_row(&service.tui_database(), account, id)
        .await?
        .ok_or_else(stale_receipt)?;
    if row.revision() != revision || (!row.is_open() && row.recovered().is_none()) {
        return Err(stale_receipt());
    }
    inspect(service, &row, true, None).await
}

/// 定期分批核对持久回执，并在原环境就绪或响应退场时提前检查已降频的记录。
/// @param service 网关账号服务。@param ready 发送器就绪通知。@param retired 账号响应退场通知。
/// @return 持续运行至进程退出。
pub(super) async fn reconcile(
    service: Arc<AccountService>,
    mut ready: broadcast::Receiver<i64>,
    mut retired: broadcast::Receiver<i64>,
) {
    let mut timer = interval(SCAN_INTERVAL);
    timer.set_missed_tick_behavior(MissedTickBehavior::Skip);
    let mut cursor = String::new();
    let mut parked = ParkedChecks::default();
    loop {
        let notification = tokio::select! {
            _ = timer.tick() => None,
            ready = ready.recv() => Some(ready),
            retired = retired.recv() => Some(retired),
        };
        let started = Instant::now();
        let database = service.tui_database();
        let mut rows = match notification {
            None => {
                // 已离开持久分页的旧记录过一个复核周期便可回收。
                parked
                    .0
                    .retain(|_, check| started < check.next_check + PARKED_RECHECK_INTERVAL);
                let rows = match receipt_page(&database, &cursor, PAGE_SIZE as i64).await {
                    Ok(rows) => rows,
                    Err(error) => {
                        warn!(%error, "V2 待恢复回执暂时无法读取");
                        continue;
                    }
                };
                if rows.len() == PAGE_SIZE {
                    cursor.clone_from(&rows.last().expect("完整回执页含末条").id);
                } else {
                    cursor.clear();
                }
                rows
            }
            Some(Ok(account)) => {
                let mut rows = Vec::new();
                for id in parked.wake(account, started) {
                    match receipt_row(&database, account, &id).await {
                        Ok(Some(row)) if row.is_open() => rows.push(row),
                        Ok(_) => {}
                        Err(error) => warn!(account_id = account, %error, "V2 回执暂待核对"),
                    }
                }
                rows
            }
            Some(Err(broadcast::error::RecvError::Lagged(_))) => {
                // 丢失通知时回到普通分页巡检，让原有恢复逻辑重新建立观察。
                parked.0.clear();
                continue;
            }
            Some(Err(broadcast::error::RecvError::Closed)) => return,
        };
        rows.retain(|row| !parked.deferred(row, started));
        if rows.is_empty() {
            continue;
        }
        let lookups = TuiReceiptLookups::default();
        // 同一账号的业务锁隔离回执收口。并行探测避免失联账号拖住其他账号。
        let mut results = stream::iter(rows.into_iter().map(|row| {
            let service = &service;
            let lookups = &lookups;
            async move {
                let result = inspect(service, &row, true, Some(lookups)).await;
                (row, result)
            }
        }))
        .buffer_unordered(PROBE_CONCURRENCY);
        while let Some((row, result)) = results.next().await {
            match result {
                Ok(view) => parked.observe(&row, view, started),
                Err(error) => {
                    parked.0.remove(&row.id);
                    if !matches!(error, AppError::Conflict(_)) {
                        warn!(account_id = row.account_id, %error, "V2 回执暂待核对");
                    }
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{ParkedChecks, ReceiptRow, ReceiptState, ReceiptView, inspect, receipt_row};
    use crate::service::account::{AccountService, DEFAULT_REQUEST_SLOT_UNITS};
    use crate::service::runtime_transport::tui_account_status;
    use crate::service::tui_native_drain::{TUI_V2_RECEIPT_VERSION, claim, is_turn_live};
    use crate::store::account_store::AccountStore;
    use crate::store::db::migrate;
    use crate::store::memory::MemoryStore;
    use crate::store::settings_store::SettingsStore;
    use serde_json::json;
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use std::process::Command;
    use std::sync::Arc;
    use std::time::Duration;
    use tokio::time::Instant;

    /// 用回环 sender 报告单会话已退出，同时保持账号内有其他在途请求。@return 无。
    #[test]
    fn orphan_receipt_recovers_while_another_session_is_active() {
        let fixture = r#"
import base64
import json
import os
import subprocess
import sys
import threading
from http.server import ThreadingHTTPServer
from native_rate_limit_fixture import TuiQuotaHandler

class ReceiptHandler(TuiQuotaHandler):
    """按单会话返回回执证据，账号整体保持繁忙。"""

    def do_GET(self):
        """返回原会话的独立空闲证明。@return 无。"""
        probe = self.headers.get('x-v3-tui-receipt-probe')
        if not self.path.endswith('/internal/status') or probe is None:
            return super().do_GET()
        assert json.loads(base64.b64decode(probe)) == {'principal_id': 7, 'session_id': 'original'}
        self.reply(200, {'environment_id': f'{1:032x}', 'generation': 1, 'active': 1, 'evidence_ok': True,
                         'tui_v2': {'account_id': 1, 'release_id': 'native-repair-fixture',
                                    'protocol': 1, 'ready': True, 'event_source': 'local_unix',
                                    'idle': False, 'receipt_idle': True}})

with ThreadingHTTPServer(('127.0.0.1', 0), ReceiptHandler) as server:
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = dict(os.environ, V3_RUNTIME_URL=f'http://127.0.0.1:{server.server_port}',
               V3_INTERNAL_TOKEN='synthetic-control-token' * 2, V3_DEPLOYMENT_ID='native-repair-fixture',
               V3_RELEASE='native-repair-fixture', V3_UPDATE_GATE_DIR='')
    raise SystemExit(subprocess.call([sys.argv[1],
        'orphan_receipt_recovers_while_another_session_is_active_roundtrip', '--ignored', '--nocapture'], env=env))
"#;
        let status = Command::new("python3")
            .current_dir(concat!(env!("CARGO_MANIFEST_DIR"), "/tests"))
            .args(["-B", "-c", fixture])
            .arg(std::env::current_exe().unwrap())
            .status()
            .unwrap();
        assert!(status.success());
    }

    /// 同一行在本进程存活时保持等待，释放后立即按逐轮证明收口。@return 无。
    #[tokio::test]
    #[ignore = "由 orphan_receipt_recovers_while_another_session_is_active 启动回环发送器"]
    async fn orphan_receipt_recovers_while_another_session_is_active_roundtrip() {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,name,email,token,device_id,request_backend)
             VALUES(1,'原账号','first@example.invalid','synthetic','fixture','tui_v2')",
        )
        .execute(&pool)
        .await
        .unwrap();
        let service = AccountService::new(
            Arc::new(AccountStore::new(pool.clone(), "sqlite".into())),
            Arc::new(MemoryStore::new()),
            Arc::new(SettingsStore::new(pool.clone())),
        );
        let account = service.get_account(1).await.unwrap();
        let (binding, _) = tui_account_status(&account).await.unwrap();
        sqlx::query(
            "INSERT INTO tui_backend_intents(account_id,target,binding,revision) VALUES(1,'',$1,1)",
        )
        .bind(&binding)
        .execute(&pool)
        .await
        .unwrap();
        sqlx::query(
            "INSERT INTO tui_native_turns VALUES('isolated-claim',1,7,'original',$1,$2,$3)",
        )
        .bind(&binding)
        .bind(TUI_V2_RECEIPT_VERSION)
        .bind(r#"["toolu_original"]"#)
        .execute(&pool)
        .await
        .unwrap();
        let queue = service.get_or_create_queue(1, account.concurrency).await;
        let _other_route = queue.tui_route.read().await;
        let _other_request = queue
            .acquire_tui(Duration::from_secs(1), DEFAULT_REQUEST_SLOT_UNITS, false)
            .await
            .unwrap();
        assert_eq!(queue.active_request_count(), 1);
        let body = json!({"messages":[{"role":"user","content":[
            {"type":"tool_result","tool_use_id":"toolu_original","content":"完成"}]}]});
        let owner = (7, Some("original"));
        let live = claim(pool.clone(), 1, owner, &body, binding, false)
            .await
            .unwrap();
        live.mark_submitted();
        let row = receipt_row(&pool, 1, live.pool_turn_id())
            .await
            .unwrap()
            .unwrap();
        assert!(is_turn_live(&row.id));
        assert!(inspect(&service, &row, true, None).await.unwrap().state == ReceiptState::Waiting);
        drop(live);
        assert!(!is_turn_live(&row.id));
        let view = inspect(&service, &row, true, None).await.unwrap();
        assert!(view.state == ReceiptState::RecoveredDeliveryUnknown);
        let retired = receipt_row(&pool, 1, &row.id).await.unwrap().unwrap();
        assert_eq!(retired.recovered(), Some(true));
        assert_eq!(queue.active_request_count(), 1);
    }

    /// 停放后才允许降频。修订变化、已领用或同账号通知立即取消延后。
    /// @return 无。
    #[tokio::test]
    async fn stable_parked_receipts_use_bounded_rechecks_and_account_scoped_wakeup() {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        let query = "SELECT 'original-receipt' AS id, 7 AS account_id, 1 AS principal_id,
                     'original-session' AS session_id, 'original-binding' AS binding,
                     $1 AS version, $2 AS tools, 0 AS stateless";
        let row: ReceiptRow = sqlx::query_as(query)
            .bind(TUI_V2_RECEIPT_VERSION)
            .bind(r#"["tool-original"]"#)
            .fetch_one(&pool)
            .await
            .unwrap();
        let claimed: ReceiptRow = sqlx::query_as(query)
            .bind(TUI_V2_RECEIPT_VERSION)
            .bind(r#"!["tool-original"]"#)
            .fetch_one(&pool)
            .await
            .unwrap();
        let mut parked = ParkedChecks::default();
        let mut now = Instant::now();
        for after in [5, 10, 15, 15] {
            let state = ReceiptView::new(&row, "测试账号".into(), ReceiptState::Parked);
            parked.observe(&row, state, now);
            assert!(parked.deferred(&row, now + Duration::from_secs(after - 1)));
            assert!(!parked.deferred(&claimed, now));
            now += Duration::from_secs(after);
            assert!(!parked.deferred(&row, now));
        }
        assert!(parked.wake(8, now).is_empty());
        assert_eq!(parked.wake(row.account_id, now), vec![row.id.clone()]);
        assert!(parked.wake(row.account_id, now).is_empty());
        let state = ReceiptView::new(&claimed, "测试账号".into(), ReceiptState::Parked);
        parked.observe(&claimed, state, now);
        assert!(!parked.deferred(&claimed, now));
        let state = ReceiptView::new(&row, "测试账号".into(), ReceiptState::Parked);
        parked.observe(&row, state, now);
        assert!(parked.wake(row.account_id, now).is_empty());
        now += Duration::from_secs(5);
        let state = ReceiptView::new(&row, "测试账号".into(), ReceiptState::Parked);
        parked.observe(&row, state, now);
        assert!(
            parked
                .wake(row.account_id, now + Duration::from_secs(1))
                .is_empty()
        );
        assert!(parked.deferred(&row, now + Duration::from_secs(4)));
        assert!(!parked.deferred(&row, now + Duration::from_secs(5)));
        let state = ReceiptView::new(&row, "测试账号".into(), ReceiptState::Waiting);
        parked.observe(&row, state, now);
        assert!(!parked.deferred(&row, now));
    }
}
