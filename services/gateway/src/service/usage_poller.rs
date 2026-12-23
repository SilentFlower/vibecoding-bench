use chrono::Utc;
use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;
use tokio::time::{Instant, sleep};
use tracing::{debug, info, warn};

use crate::model::account::{Account, AccountAuthType, AccountStatus, UsageQuotaState};
use crate::model::credential_ownership::CredentialOwnershipSummary;
use crate::service::account::{AccountService, AgyRefreshReason};
use crate::service::system_update;

/// 账户间隔,避免瞬间打爆 Anthropic usage 端点。
const PER_ACCOUNT_GAP: Duration = Duration::from_millis(500);
/// 重置扫描与失败重试分开，避免旧窗口未更新时频繁查询上游。
const RESET_SCAN_INTERVAL: Duration = Duration::from_secs(15);
const RESET_RETRY_INTERVAL: Duration = Duration::from_secs(300);

/// 旧实例按账号开关轮询，v3 仅补充已结束周期的观测。
#[derive(Clone, Copy, PartialEq, Eq)]
enum PollMode {
    Disabled,
    ConfiguredAccounts,
    ResetWindows,
}

impl PollMode {
    fn polls_cc_account(
        self,
        account: &Account,
        ownership: Option<&CredentialOwnershipSummary>,
        now: i64,
        attempts: &HashMap<i64, Instant>,
    ) -> bool {
        account.is_claude_code()
            && account.auth_type == AccountAuthType::Oauth
            && account.status == AccountStatus::Active
            // 仅轮询无归属记录的旧账号或已由网关持有且就绪的受管账号，避免本地/交接/待核对状态刷屏 WARN。
            && ownership.is_none_or(CredentialOwnershipSummary::gateway_ready)
            && match self {
                Self::ConfiguredAccounts => account.auto_poll_usage,
                Self::ResetWindows => {
                    account.usage_quota(now).state == UsageQuotaState::ResetPending
                        && attempts
                            .get(&account.id)
                            .is_none_or(|at| at.elapsed() >= RESET_RETRY_INTERVAL)
                }
                Self::Disabled => false,
            }
    }
}

/// 后台按账号配置或旧周期结束状态补充 OAuth 用量观测。
pub struct UsagePollerService {
    account_svc: Arc<AccountService>,
    interval: Duration,
    mode: PollMode,
}

impl UsagePollerService {
    /// 构造可由部署模式关闭的后台用量服务。
    /// @param account_svc 既有账号服务。
    /// @param interval 旧实例轮询间隔。
    /// @param enabled 是否允许按账号开关进行全量轮询。
    /// @return 后台服务实例，不修改账号的历史轮询开关。
    pub fn new(account_svc: Arc<AccountService>, interval: Duration, enabled: bool) -> Self {
        Self {
            account_svc,
            interval,
            mode: if enabled {
                PollMode::ConfiguredAccounts
            } else {
                PollMode::Disabled
            },
        }
    }

    /// 创建仅刷新旧周期已结束账号的 v3 后台服务。
    /// @param account_svc 复用手动刷新与凭据归属规则的账号服务。
    /// @return 每 15 秒扫描、同账号至少间隔 5 分钟的刷新服务。
    pub fn for_resets(account_svc: Arc<AccountService>) -> Self {
        Self {
            account_svc,
            interval: RESET_SCAN_INTERVAL,
            mode: PollMode::ResetWindows,
        }
    }

    /// 启动后台循环；显式禁用时直接返回。
    /// @return 无返回值，启用时持续轮询。
    pub async fn run(self: Arc<Self>) {
        if self.mode == PollMode::Disabled {
            return;
        }
        info!("usage poller: started, interval = {:?}", self.interval);
        // 启动后先等一个 interval,避免和应用冷启动抢资源
        sleep(self.interval).await;
        let mut attempts = HashMap::new();
        loop {
            self.tick(&mut attempts).await;
            sleep(self.interval).await;
        }
    }

    async fn tick(&self, attempts: &mut HashMap<i64, Instant>) {
        let Ok(Some(_update_activity)) = system_update::background_admission() else {
            return;
        };
        let accounts = match if self.mode == PollMode::ResetWindows {
            self.account_svc.list_platform_accounts().await
        } else {
            self.account_svc.list_accounts().await
        } {
            Ok(list) => list,
            Err(e) => {
                warn!("usage poller: list accounts failed: {}", e);
                return;
            }
        };

        attempts.retain(|id, _| accounts.iter().any(|account| account.id == *id));
        let now = Utc::now().timestamp_millis();
        if self.mode == PollMode::ResetWindows {
            for account in &accounts {
                if account.status != AccountStatus::Active || !account.is_antigravity() {
                    continue;
                }
                if account.agy_has_reset_pending(now) {
                    self.account_svc
                        .trigger_agy_quota_refresh(account.id, AgyRefreshReason::ResetExpired);
                } else if account.has_valid_oauth_access_token(120)
                    && account.agy_active_refresh_due(now)
                {
                    let since = account
                        .agy_groups_observed_at_ms()
                        .and_then(chrono::DateTime::<Utc>::from_timestamp_millis)
                        .unwrap_or_else(|| Utc::now() - chrono::Duration::hours(24));
                    if self
                        .account_svc
                        .has_account_usage_since(account.id, since)
                        .await
                        .unwrap_or(false)
                    {
                        self.account_svc.trigger_agy_quota_refresh(
                            account.id,
                            AgyRefreshReason::ActiveUsageStale,
                        );
                    }
                }
            }
        }
        // 批量读取受管账号凭据归属，避免逐账号查询数据库或对非 gateway/ready 账号发起无效刷新。
        let ownerships = match self.account_svc.credential_ownerships().await {
            Ok(map) => map,
            Err(e) => {
                warn!("usage poller: list credential ownerships failed: {}", e);
                return;
            }
        };
        let targets: Vec<i64> = accounts
            .iter()
            .filter(|account| {
                self.mode
                    .polls_cc_account(account, ownerships.get(&account.id), now, attempts)
            })
            .map(|a| a.id)
            .collect();

        debug!("usage poller: polling {} oauth accounts", targets.len());

        for id in targets {
            if !self
                .account_svc
                .work_controls
                .snapshot(id)
                .await
                .is_ok_and(|state| state.work_enabled)
            {
                continue;
            }
            if self.mode == PollMode::ResetWindows {
                attempts.insert(id, Instant::now());
                // 手动刷新或业务被动观测可能已推进周期，发送前重新读取以避免重复查询。
                let Ok(account) = self.account_svc.get_account(id).await else {
                    continue;
                };
                if account.status != AccountStatus::Active
                    || account.usage_quota(Utc::now().timestamp_millis()).state
                        != UsageQuotaState::ResetPending
                {
                    continue;
                }
            }
            match self.account_svc.refresh_usage(id).await {
                Ok(_) => debug!("usage poller: refreshed account {}", id),
                Err(e) => warn!("usage poller: account {} failed: {}", id, e),
            }
            sleep(PER_ACCOUNT_GAP).await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{PollMode, RESET_RETRY_INTERVAL, UsagePollerService};
    use crate::model::credential_ownership::{
        CredentialIdentity, CredentialOwnership, CredentialOwnershipSummary,
    };
    use crate::service::account::AccountService;
    use crate::store::account_store::AccountStore;
    use crate::store::db;
    use crate::store::memory::MemoryStore;
    use crate::store::settings_store::SettingsStore;
    use chrono::{Duration as ChronoDuration, Utc};
    use serde_json::json;
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use std::collections::HashMap;
    use std::sync::Arc;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::time::Duration;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;
    use tokio::time::{Instant, timeout};

    /// 重置扫描只请求到期的活动 OAuth 账号，失败冷却后重试，新观测到来后停止。
    #[tokio::test]
    async fn reset_refresh_targets_expired_windows_and_throttles_retries() {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        db::migrate(&pool, "sqlite").await.unwrap();
        let proxy = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let proxy_url = format!("http://{}", proxy.local_addr().unwrap());
        let expired = json!({"five_hour":{"utilization":90,"resets_at":Utc::now()-ChronoDuration::seconds(1)}});
        let fresh =
            json!({"five_hour":{"utilization":20,"resets_at":Utc::now()+ChronoDuration::hours(1)}});
        for (id, status, auth_type, poll, usage) in [
            (1, "active", "oauth", 0, expired.clone()),
            (2, "active", "oauth", 1, fresh.clone()),
            (3, "active", "oauth", 1, json!({})),
            (4, "disabled", "oauth", 1, expired.clone()),
            (5, "active", "setup_token", 1, expired.clone()),
            (
                6,
                "active",
                "oauth",
                1,
                json!({"five_hour":{"utilization":0,"resets_at":null}}),
            ),
        ] {
            sqlx::query("INSERT INTO accounts(id,name,email,token,device_id,status,auth_type,access_token,refresh_token,oauth_expires_at,proxy_url,auto_poll_usage,usage_data) VALUES($1,$2,$3,'synthetic','synthetic-device',$4,$5,'synthetic','synthetic-refresh','2050-01-01T00:00:00Z',$6,$7,$8)")
                .bind(id).bind(format!("合成账号-{id}")).bind(format!("reset-{id}@example.invalid"))
                .bind(status).bind(auth_type).bind(&proxy_url).bind(poll).bind(usage.to_string())
                .execute(&pool).await.unwrap();
        }
        let service = Arc::new(AccountService::new(
            Arc::new(AccountStore::new(pool.clone(), "sqlite".into())),
            Arc::new(MemoryStore::new()),
            Arc::new(SettingsStore::new(pool.clone())),
        ));
        let poller = UsagePollerService::for_resets(service);
        let connections = Arc::new(AtomicUsize::new(0));
        let observed = connections.clone();
        let responder = tokio::spawn(async move {
            loop {
                let (mut stream, _) = proxy.accept().await.unwrap();
                let mut headers = [0; 4096];
                stream.read(&mut headers).await.unwrap();
                observed.fetch_add(1, Ordering::SeqCst);
                stream.write_all(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n").await.unwrap();
            }
        });
        let mut attempts = HashMap::new();
        timeout(Duration::from_secs(5), poller.tick(&mut attempts))
            .await
            .unwrap();
        assert_eq!(connections.load(Ordering::SeqCst), 1);
        assert_eq!(attempts.len(), 1);
        poller.tick(&mut attempts).await;
        assert_eq!(connections.load(Ordering::SeqCst), 1);
        attempts.insert(1, Instant::now() - RESET_RETRY_INTERVAL);
        timeout(Duration::from_secs(5), poller.tick(&mut attempts))
            .await
            .unwrap();
        assert_eq!(connections.load(Ordering::SeqCst), 2);
        sqlx::query("UPDATE accounts SET usage_data=$1 WHERE id=1")
            .bind(fresh.to_string())
            .execute(&pool)
            .await
            .unwrap();
        attempts.insert(1, Instant::now() - RESET_RETRY_INTERVAL);
        poller.tick(&mut attempts).await;
        assert_eq!(connections.load(Ordering::SeqCst), 2);
        responder.abort();
        let _ = responder.await;
    }

    /// 同一真实轮询账号在 v3 禁用时零连接，在旧模式仍能请求所配置代理。
    /// @return 测试成功无返回值。
    #[tokio::test]
    async fn disabled_mode_does_not_poll_account_but_legacy_mode_does() {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .expect("pool");
        db::migrate(&pool, "sqlite").await.expect("schema");
        let proxy = TcpListener::bind("127.0.0.1:0").await.expect("proxy");
        let url = format!("http://{}", proxy.local_addr().expect("address"));
        sqlx::query("INSERT INTO accounts(name,email,token,device_id,auth_type,access_token,refresh_token,oauth_expires_at,proxy_url,auto_poll_usage) VALUES('fixture','fixture@example.invalid','synthetic','synthetic-device','oauth','synthetic','synthetic-refresh','2050-01-01T00:00:00Z',$1,1)")
            .bind(url)
            .execute(&pool)
            .await
            .expect("account");
        let account_svc = Arc::new(AccountService::new(
            Arc::new(AccountStore::new(pool.clone(), "sqlite".into())),
            Arc::new(MemoryStore::new()),
            Arc::new(SettingsStore::new(pool)),
        ));
        let account = account_svc
            .list_accounts()
            .await
            .expect("accounts")
            .remove(0);
        assert!(account.auto_poll_usage, "fixture must enable polling");
        assert!(
            account.expires_at.is_some(),
            "fixture token must have expiry"
        );
        let now = Utc::now().timestamp_millis();
        let attempts = HashMap::new();
        assert!(PollMode::ConfiguredAccounts.polls_cc_account(&account, None, now, &attempts));
        let mut agy = account.clone();
        agy.platform = "antigravity".into();
        assert!(!PollMode::ConfiguredAccounts.polls_cc_account(&agy, None, now, &attempts));
        let disabled = Arc::new(UsagePollerService::new(
            account_svc.clone(),
            Duration::from_millis(1),
            false,
        ));
        timeout(Duration::from_millis(100), disabled.run())
            .await
            .expect("disabled service must return");
        assert!(
            timeout(Duration::from_millis(25), proxy.accept())
                .await
                .is_err()
        );
        let enabled = Arc::new(UsagePollerService::new(
            account_svc.clone(),
            Duration::from_millis(1),
            true,
        ));
        let task = tokio::spawn(enabled.run());
        let connection = timeout(Duration::from_secs(3), proxy.accept()).await;
        task.abort();
        let _ = task.await;
        assert!(
            connection.is_ok(),
            "legacy polling must still use its proxy"
        );
    }

    /// 构造符合持久校验规则的受管凭据归属 JSON，确保测试覆盖真实解码后的归属分支。
    /// @param account_id 账号 ID。
    /// @param owner 归属端（gateway 或 local）。
    /// @param phase 归属阶段（ready/handoff/reauth/reconcile）。
    /// @return 序列化后的归属 JSON 字符串。
    fn ownership_record_json(account_id: i64, owner: &str, phase: &str) -> String {
        let operation_id = format!("{account_id:032x}");
        let record = CredentialOwnership {
            protocol: 1,
            account_id,
            identity: CredentialIdentity {
                deployment_id: "poller-ownership-fixture".into(),
                environment_id: "0123456789abcdef0123456789abcdef".into(),
                bench_account_id: account_id,
                device_id: "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
                    .into(),
                email: format!("ownership-{account_id}@example.invalid"),
                account_uuid: format!("synthetic-uuid-{account_id}"),
                organization_uuid: None,
            },
            owner: owner.into(),
            phase: phase.into(),
            generation: operation_id.clone(),
            operation_id,
            direction: "attach".into(),
            lease_owner: None,
        };
        serde_json::to_string(&record).expect("ownership json")
    }

    /// 非 gateway/ready 受管账号被跳过不轮询，gateway/ready 与无归属记录账号仍进入轮询候选。
    /// @return 测试成功无返回值。
    #[tokio::test]
    async fn skips_non_gateway_ready_ownership_accounts_and_polls_ready_or_unmanaged() {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        db::migrate(&pool, "sqlite").await.unwrap();
        let proxy = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let proxy_url = format!("http://{}", proxy.local_addr().unwrap());
        let expired = json!({
            "five_hour": {
                "utilization": 90,
                "resets_at": Utc::now() - ChronoDuration::seconds(1)
            }
        });

        for (id, ownership) in [
            (1, Some(("gateway", "reconcile"))),
            (2, Some(("local", "ready"))),
            (3, Some(("gateway", "handoff"))),
            (4, Some(("gateway", "reauth"))),
            (5, Some(("gateway", "ready"))),
            (6, None),
        ] {
            sqlx::query("INSERT INTO accounts(id,name,email,token,device_id,status,auth_type,access_token,refresh_token,oauth_expires_at,proxy_url,auto_poll_usage,usage_data) VALUES($1,$2,$3,'synthetic','synthetic-device','active','oauth','synthetic','synthetic-refresh','2050-01-01T00:00:00Z',$4,1,$5)")
                .bind(id)
                .bind(format!("归属测试账号-{id}"))
                .bind(format!("ownership-{id}@example.invalid"))
                .bind(&proxy_url)
                .bind(expired.to_string())
                .execute(&pool)
                .await
                .unwrap();
            if let Some((owner, phase)) = ownership {
                sqlx::query(
                    "INSERT INTO oauth_account_ownerships(account_id,record_json) VALUES($1,$2)",
                )
                .bind(id)
                .bind(ownership_record_json(id, owner, phase))
                .execute(&pool)
                .await
                .unwrap();
            }
        }

        let service = Arc::new(AccountService::new(
            Arc::new(AccountStore::new(pool.clone(), "sqlite".into())),
            Arc::new(MemoryStore::new()),
            Arc::new(SettingsStore::new(pool)),
        ));

        // 先核对单账号候选判定覆盖全部归属组合。
        let accounts = service.list_accounts().await.unwrap();
        let now = Utc::now().timestamp_millis();
        let empty_attempts = HashMap::new();
        let sample = &accounts[0];
        for mode in [PollMode::ResetWindows, PollMode::ConfiguredAccounts] {
            for (owner, phase, expected) in [
                ("gateway", "reconcile", false),
                ("local", "ready", false),
                ("gateway", "handoff", false),
                ("gateway", "reauth", false),
                ("gateway", "ready", true),
            ] {
                let summary = CredentialOwnershipSummary {
                    protocol: 1,
                    owner: owner.into(),
                    phase: phase.into(),
                };
                assert_eq!(
                    mode.polls_cc_account(sample, Some(&summary), now, &empty_attempts),
                    expected,
                    "owner={owner} phase={phase}"
                );
            }
            assert!(mode.polls_cc_account(sample, None, now, &empty_attempts));
        }

        let connections = Arc::new(AtomicUsize::new(0));
        let observed = connections.clone();
        let responder = tokio::spawn(async move {
            loop {
                let (mut stream, _) = proxy.accept().await.unwrap();
                let mut headers = [0; 4096];
                stream.read(&mut headers).await.unwrap();
                observed.fetch_add(1, Ordering::SeqCst);
                stream
                    .write_all(
                        b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
                    )
                    .await
                    .unwrap();
            }
        });

        // ResetWindows 模式下仅 gateway/ready(5) 与无归属记录(6) 发起刷新，其余 4 个账号均跳过。
        let reset_poller = UsagePollerService::for_resets(service.clone());
        let mut attempts = HashMap::new();
        timeout(Duration::from_secs(5), reset_poller.tick(&mut attempts))
            .await
            .unwrap();
        assert_eq!(connections.load(Ordering::SeqCst), 2);
        let mut polled_ids: Vec<i64> = attempts.keys().copied().collect();
        polled_ids.sort_unstable();
        assert_eq!(polled_ids, vec![5, 6]);

        // ConfiguredAccounts 模式下同样仅轮询 5 与 6。
        let configured_poller = UsagePollerService::new(service, Duration::from_secs(60), true);
        let mut configured_attempts = HashMap::new();
        timeout(
            Duration::from_secs(5),
            configured_poller.tick(&mut configured_attempts),
        )
        .await
        .unwrap();
        assert_eq!(connections.load(Ordering::SeqCst), 4);

        responder.abort();
        let _ = responder.await;
    }
}
