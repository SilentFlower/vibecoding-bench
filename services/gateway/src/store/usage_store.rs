use std::collections::HashMap;
use std::sync::atomic::{AtomicI64, Ordering};

use chrono::{DateTime, Duration, SecondsFormat, Utc};
use sqlx::{AnyPool, Row};

use crate::error::AppError;
use crate::model::account::{Account, AgyGroupWindowReading, AgyQuotaGroup};
use crate::model::request_usage::{
    AgyGroupRequestUsage, AgyGroupWindowSet, RequestUsage, WindowUsage,
};
use crate::model::window_anchor::{
    MIN_ANCHOR_DELTA_PCT, PCT_EPSILON, UsageAnchorWindow, WindowCycleTrack, ZERO_PCT_TOLERANCE,
    active_anchor, read_window_track,
};
use crate::service::usage::MessageUsage;
use crate::service::usage_pricing::{cache_write_tokens, price_version};

/// 一次真实上游调用的数值摘要，不保存正文或凭据。
#[derive(Clone)]
pub struct UsageRecord {
    pub record_id: String,
    pub account_id: i64,
    pub started_at: DateTime<Utc>,
    pub model: String,
    pub usage: MessageUsage,
    pub cost_usd: Option<f64>,
    pub partial: bool,
}

/// 本地用量持久化与分页批量汇总。
pub struct UsageStore {
    pool: AnyPool,
    coverage_started_at: DateTime<Utc>,
    last_gap_ms: AtomicI64,
    last_prune_ms: AtomicI64,
}

impl UsageStore {
    /// 构造统计存储；保守地将本进程开始前视为可能存在采集间断。
    /// @param pool 已迁移的 SQLite／PostgreSQL 连接池。
    /// @return 共享统计存储。
    pub fn new(pool: AnyPool) -> Self {
        Self {
            pool,
            coverage_started_at: Utc::now(),
            last_gap_ms: AtomicI64::new(0),
            last_prune_ms: AtomicI64::new(0),
        }
    }

    /// 幂等创建双数据库通用的统计表和首次启用时间。
    /// @param pool 应用数据库连接池。
    /// @return 迁移成功或数据库错误。
    pub async fn migrate(pool: &AnyPool) -> Result<(), sqlx::Error> {
        super::database_schema::migrate_usage(pool).await
    }

    /// 记录一次调用，唯一键保证重复 finalize 不会重复计数。
    /// @param record 已解析的安全摘要。
    /// @return 写入成功或数据库／数值范围错误。
    pub async fn record(&self, record: &UsageRecord) -> Result<(), AppError> {
        self.save(record, false).await
    }

    /// 以同一真实调用的唯一键补全正在观察的用量。@param record 已观测累计值。@return 写入结果。
    pub(crate) async fn record_progress(&self, record: &UsageRecord) -> Result<(), AppError> {
        self.save(record, true).await
    }

    async fn save(&self, record: &UsageRecord, progress: bool) -> Result<(), AppError> {
        let result = self.insert(record, progress).await;
        if result.is_err() {
            self.last_gap_ms
                .store(Utc::now().timestamp_millis(), Ordering::Relaxed);
        }
        result
    }

    async fn insert(&self, record: &UsageRecord, progress: bool) -> Result<(), AppError> {
        let values = [
            record.usage.input_tokens,
            record.usage.output_tokens,
            record.usage.cache_read_input_tokens,
            cache_write_tokens(record.usage),
            record.usage.cache_creation_ephemeral_5m_input_tokens,
            record.usage.cache_creation_ephemeral_1h_input_tokens,
        ]
        .map(i64::try_from);
        let mut tokens = Vec::with_capacity(values.len());
        for value in values {
            tokens.push(value.map_err(|_| AppError::Internal("用量数值超出存储范围".into()))?);
        }
        if record
            .cost_usd
            .is_some_and(|cost| !cost.is_finite() || cost < 0.0)
        {
            return Err(AppError::Internal("无效的用量费用".into()));
        }
        sqlx::query("INSERT INTO usage_records
            (record_id,account_id,started_at,finished_at,model,input_tokens,output_tokens,cache_read_tokens,
             cache_write_tokens,cache_write_5m_tokens,cache_write_1h_tokens,cost_usd,partial,price_version)
            VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14)
            ON CONFLICT(record_id) DO UPDATE SET finished_at=excluded.finished_at,model=excluded.model,
             input_tokens=excluded.input_tokens,output_tokens=excluded.output_tokens,
             cache_read_tokens=excluded.cache_read_tokens,cache_write_tokens=excluded.cache_write_tokens,
             cache_write_5m_tokens=excluded.cache_write_5m_tokens,cache_write_1h_tokens=excluded.cache_write_1h_tokens,
             cost_usd=excluded.cost_usd,partial=excluded.partial,price_version=excluded.price_version
             WHERE $15=1 AND usage_records.partial=1")
            .bind(&record.record_id).bind(record.account_id).bind(timestamp(record.started_at))
            .bind(timestamp(Utc::now())).bind(&record.model)
            .bind(tokens[0]).bind(tokens[1]).bind(tokens[2]).bind(tokens[3]).bind(tokens[4]).bind(tokens[5])
            .bind(record.cost_usd).bind(i64::from(record.partial)).bind(price_version()).bind(i64::from(progress))
            .execute(&self.pool).await.map_err(storage_error)?;

        // 按时间保留八天，不能按条数截断，否则高流量会破坏当前周统计。
        let now = Utc::now();
        let previous = self.last_prune_ms.load(Ordering::Relaxed);
        if now.timestamp_millis() - previous > 3_600_000
            && self
                .last_prune_ms
                .compare_exchange(
                    previous,
                    now.timestamp_millis(),
                    Ordering::Relaxed,
                    Ordering::Relaxed,
                )
                .is_ok()
        {
            let _ = sqlx::query("DELETE FROM usage_records WHERE started_at < $1")
                .bind(timestamp(now - Duration::days(8)))
                .execute(&self.pool)
                .await;
        }
        Ok(())
    }

    /// 为当前账号页批量查询两个窗口；读取本身不清除记录。
    /// @param accounts 当前页账号及其官方额度观察。
    /// @param now 本次查询统一使用的 UTC 时间。
    /// @return 按账号 ID 索引的统计快照。
    pub async fn summaries(
        &self,
        accounts: &[Account],
        now: DateTime<Utc>,
    ) -> Result<HashMap<i64, RequestUsage>, AppError> {
        let cc_accounts = accounts.iter().filter(|account| account.is_claude_code());
        let bounds: Vec<_> = cc_accounts
            .clone()
            .map(|account| AccountWindowBounds {
                account_id: account.id,
                group: None,
                five_hour: cc_window_bounds(
                    account,
                    UsageAnchorWindow::FiveHour,
                    now,
                ),
                seven_day: cc_window_bounds(
                    account,
                    UsageAnchorWindow::SevenDay,
                    now,
                ),
            })
            .collect();
        if bounds.is_empty() {
            return Ok(HashMap::new());
        }
        let (recorded_since, windows) = self.aggregate_windows(&bounds, now).await?;
        Ok(cc_accounts
            .zip(windows)
            .map(|(account, [five_hour, seven_day])| {
                (
                    account.id,
                    RequestUsage {
                        recorded_since,
                        five_hour,
                        seven_day,
                    },
                )
            })
            .collect())
    }

    /// 批量汇总反重力账号各模型组的网关用量。
    /// @param accounts 当前页账号及其原生额度观察。
    /// @param now 本次查询统一使用的 UTC 时间。
    /// @return 按反重力账号 ID 索引的双组统计。
    pub async fn agy_summaries(
        &self,
        accounts: &[Account],
        now: DateTime<Utc>,
    ) -> Result<HashMap<i64, AgyGroupRequestUsage>, AppError> {
        let agy_accounts = accounts.iter().filter(|account| account.is_antigravity());
        let bounds: Vec<_> = agy_accounts
            .clone()
            .flat_map(|account| {
                [AgyQuotaGroup::Gemini, AgyQuotaGroup::ClaudeGpt].map(|group| {
                    let windows = account.agy_group_windows(group, now.timestamp_millis());
                    AccountWindowBounds {
                        account_id: account.id,
                        group: Some(group),
                        five_hour: agy_window_bounds(
                            account,
                            windows.five_hour,
                            UsageAnchorWindow::for_agy(group, false),
                            now,
                        ),
                        seven_day: agy_window_bounds(
                            account,
                            windows.weekly,
                            UsageAnchorWindow::for_agy(group, true),
                            now,
                        ),
                    }
                })
            })
            .collect();
        if bounds.is_empty() {
            return Ok(HashMap::new());
        }
        let (recorded_since, windows) = self.aggregate_windows(&bounds, now).await?;
        let recorded_since = timestamp(recorded_since);
        let mut groups = windows
            .into_iter()
            .map(|[five_hour, seven_day]| AgyGroupWindowSet {
                five_hour,
                seven_day,
            });
        let mut result = HashMap::with_capacity(bounds.len() / 2);
        for account in agy_accounts {
            let gemini = groups.next().ok_or_else(missing_window)?;
            let claude_gpt = groups.next().ok_or_else(missing_window)?;
            result.insert(
                account.id,
                AgyGroupRequestUsage {
                    recorded_since: Some(recorded_since.clone()),
                    gemini,
                    claude_gpt,
                },
            );
        }
        Ok(result)
    }

    async fn aggregate_windows(
        &self,
        bounds: &[AccountWindowBounds],
        now: DateTime<Utc>,
    ) -> Result<(DateTime<Utc>, Vec<[WindowUsage; 2]>), AppError> {
        let recorded_since: String =
            sqlx::query_scalar("SELECT recorded_since FROM usage_stats_meta WHERE id=1")
                .fetch_one(&self.pool)
                .await
                .map_err(storage_error)?;
        let recorded_since = DateTime::parse_from_rfc3339(&recorded_since)
            .map_err(|_| AppError::Internal("统计启用时间无效".into()))?
            .with_timezone(&Utc);
        let coverage_since = recorded_since.max(self.coverage_started_at);
        let gap_ms = self.last_gap_ms.load(Ordering::Relaxed);
        let placeholders: Vec<_> = (0..bounds.len() * 2)
            .map(|index| {
                let n = index * 5;
                format!(
                    "({index},CAST(${} AS BIGINT),CAST(${} AS TEXT),${},${},${})",
                    n + 1,
                    n + 2,
                    n + 3,
                    n + 4,
                    n + 5
                )
            })
            .collect();
        // 在数据库内聚合，分页轮询不把整周原始记录拉回进程，也不逐账号查询。
        // SQLite 的 SQLx Any 会按 32 位解码整数聚合结果，改用文本传回完整精度。
        // 组键为空时为 CC 的账号整体窗口。反重力只汇总同组目录型号。
        // estimate_cost 将预计总费用分子严格对齐到官方快照观测时刻，消除刷新滞后期间的虚高漂移。
        let sql = format!("WITH windows(window_index,account_id,model_group,starts_at,ends_at,estimate_ends_at) AS (VALUES {})
            SELECT w.window_index,COUNT(r.record_id) AS requests,
                CAST(COALESCE(SUM(r.input_tokens+r.output_tokens+r.cache_read_tokens+r.cache_write_tokens),0) AS TEXT) AS tokens,
                COALESCE(SUM(r.cost_usd),CAST(0 AS DOUBLE PRECISION)) AS cost,
                COALESCE(SUM(CASE WHEN r.started_at<=w.estimate_ends_at THEN r.cost_usd ELSE NULL END),CAST(0 AS DOUBLE PRECISION)) AS estimate_cost,
                CAST(SUM(CASE WHEN r.record_id IS NOT NULL AND r.cost_usd IS NULL THEN 1 ELSE 0 END) AS BIGINT) AS unpriced,
                CAST(COALESCE(SUM(r.partial),0) AS BIGINT) AS partial
            FROM windows w LEFT JOIN usage_records r ON r.account_id=w.account_id
                AND r.started_at>=w.starts_at AND r.started_at<w.ends_at
                AND (w.model_group='' OR w.model_group=CASE
                    WHEN LOWER(r.model) LIKE 'gemini-%' THEN 'gemini'
                    WHEN LOWER(r.model) LIKE 'claude-%' OR LOWER(r.model) LIKE 'gpt-%' THEN 'claude_gpt'
                    ELSE '' END)
            GROUP BY w.window_index ORDER BY w.window_index", placeholders.join(","));
        let mut query = sqlx::query(&sql);
        for entry in bounds {
            for bound in [&entry.five_hour, &entry.seven_day] {
                let effective_end = bound.ends_at.min(now);
                let effective_estimate_end = bound.estimate_ends_at.min(effective_end);
                query = query
                    .bind(entry.account_id)
                    .bind(entry.group.map_or("", AgyQuotaGroup::as_str))
                    .bind(timestamp(bound.starts_at))
                    .bind(timestamp(effective_end))
                    .bind(timestamp(effective_estimate_end));
            }
        }
        let mut rows = query
            .fetch_all(&self.pool)
            .await
            .map_err(storage_error)?
            .into_iter();
        let mut next_window = |bound: &WindowBounds| {
            let row = rows.next().ok_or_else(missing_window)?;
            let requests: i64 = row.try_get("requests").map_err(storage_error)?;
            let tokens: i64 = row
                .try_get::<String, _>("tokens")
                .map_err(storage_error)?
                .parse()
                .map_err(|_| AppError::Internal("窗口 Token 总数超出范围".into()))?;
            let cost_usd: f64 = row.try_get("cost").map_err(storage_error)?;
            let estimate_cost_usd: f64 = row.try_get("estimate_cost").map_err(storage_error)?;
            let unpriced_requests: i64 = row.try_get("unpriced").map_err(storage_error)?;
            let partial_requests: i64 = row.try_get("partial").map_err(storage_error)?;
            if !cost_usd.is_finite() || !estimate_cost_usd.is_finite() {
                return Err(AppError::Internal("窗口费用超出范围".into()));
            }
            let has_nonzero_anchor_base = bound
                .anchor_base_used_pct
                .is_some_and(|base| base > ZERO_PCT_TOLERANCE);
            let coverage_complete = coverage_since <= bound.starts_at
                && gap_ms < bound.starts_at.timestamp_millis()
                && unpriced_requests == 0
                && partial_requests == 0
                && !has_nonzero_anchor_base;
            let estimated_total_cost_usd = bound
                .utilization
                .and_then(|pct| {
                    if has_nonzero_anchor_base {
                        let base = bound.anchor_base_used_pct.unwrap_or(0.0);
                        let delta = pct - base;
                        // 带非零基线重锚后须等待官方占比增长至少 1 个百分点再外推，防止小分母噪声放大。
                        (delta + PCT_EPSILON >= MIN_ANCHOR_DELTA_PCT && estimate_cost_usd > 0.0)
                            .then(|| estimate_cost_usd * 100.0 / delta)
                    } else {
                        // 常规周期或 0% 锚点按官方快照观测时刻对齐的费用与官方比例估算。
                        (pct > 0.0 && estimate_cost_usd > 0.0)
                            .then(|| estimate_cost_usd * 100.0 / pct)
                    }
                })
                .filter(|cost| cost.is_finite());
            Ok(WindowUsage {
                requests,
                tokens,
                cost_usd,
                unpriced_requests,
                partial_requests,
                starts_at: bound.starts_at,
                ends_at: bound.ends_at,
                basis: bound.basis,
                coverage_complete,
                estimated_total_cost_usd,
                anchor_started_at: bound.anchor_started_at,
                anchor_base_used_pct: bound.anchor_base_used_pct,
                anchor_reason: bound.anchor_reason.clone(),
            })
        };
        let windows = bounds
            .iter()
            .map(|entry| {
                Ok([
                    next_window(&entry.five_hour)?,
                    next_window(&entry.seven_day)?,
                ])
            })
            .collect::<Result<Vec<_>, AppError>>()?;
        Ok((recorded_since, windows))
    }
}

/// 同一账号及模型范围下的两个查询窗口。
struct AccountWindowBounds {
    account_id: i64,
    group: Option<AgyQuotaGroup>,
    five_hour: WindowBounds,
    seven_day: WindowBounds,
}

/// 后端选定的窗口范围、观测截止时刻及可用于外推的官方占用率与锚点信息。
struct WindowBounds {
    starts_at: DateTime<Utc>,
    ends_at: DateTime<Utc>,
    estimate_ends_at: DateTime<Utc>,
    basis: &'static str,
    utilization: Option<f64>,
    anchor_started_at: Option<DateTime<Utc>>,
    anchor_base_used_pct: Option<f64>,
    anchor_reason: Option<String>,
}

fn cc_window_bounds(
    account: &Account,
    window_kind: UsageAnchorWindow,
    now: DateTime<Utc>,
) -> WindowBounds {
    let key = window_kind.as_str();
    let window = &account.usage_data[key];
    let reset = window["resets_at"]
        .as_str()
        .and_then(|value| DateTime::parse_from_rfc3339(value).ok())
        .map(|value| value.with_timezone(&Utc));
    let utilization = window["utilization"]
        .as_f64()
        .filter(|pct| pct.is_finite() && *pct >= 0.0);
    let track = read_window_track(&account.usage_data, key);
    let observed_at = track
        .as_ref()
        .map(|t| t.last_observed_at)
        .filter(|ts| *ts <= now)
        .or_else(|| account.usage_fetched_at.filter(|ts| *ts <= now));
    window_bounds(
        reset,
        utilization,
        observed_at,
        track.as_ref(),
        window_kind.duration(),
        now,
    )
}

fn agy_window_bounds(
    account: &Account,
    window: Option<AgyGroupWindowReading>,
    window_kind: UsageAnchorWindow,
    now: DateTime<Utc>,
) -> WindowBounds {
    let reset = window.and_then(|value| value.reset_at);
    let utilization = window
        .and_then(|value| value.effective_remaining_fraction())
        .map(|remaining| (1.0 - remaining) * 100.0);
    let track = read_window_track(&account.usage_data, window_kind.as_str());
    let observed_at = account
        .agy_groups_observed_at_ms()
        .and_then(DateTime::from_timestamp_millis)
        .filter(|ts| *ts <= now);
    window_bounds(
        reset,
        utilization,
        observed_at,
        track.as_ref(),
        window_kind.duration(),
        now,
    )
}

fn window_bounds(
    reset: Option<DateTime<Utc>>,
    utilization: Option<f64>,
    observed_at: Option<DateTime<Utc>>,
    track: Option<&WindowCycleTrack>,
    duration: Duration,
    now: DateTime<Utc>,
) -> WindowBounds {
    if let Some(reset) = reset.filter(|reset| *reset > now && *reset <= now + duration) {
        let natural_start = reset - duration;
        let anchor = active_anchor(track, natural_start, now);
        let starts_at = anchor.map_or(natural_start, |a| a.started_at);
        WindowBounds {
            starts_at,
            ends_at: reset,
            estimate_ends_at: observed_at.unwrap_or(now),
            basis: "quota",
            utilization,
            anchor_started_at: anchor.map(|a| a.started_at),
            anchor_base_used_pct: anchor.map(|a| a.base_used_pct),
            anchor_reason: anchor.map(|a| a.reason.clone()),
        }
    } else {
        WindowBounds {
            starts_at: now - duration,
            ends_at: now,
            estimate_ends_at: now,
            basis: "rolling",
            utilization: None,
            anchor_started_at: None,
            anchor_base_used_pct: None,
            anchor_reason: None,
        }
    }
}

fn missing_window() -> AppError {
    AppError::Internal("窗口统计结果缺失".into())
}

fn timestamp(value: DateTime<Utc>) -> String {
    value.to_rfc3339_opts(SecondsFormat::Millis, true)
}

fn storage_error(error: sqlx::Error) -> AppError {
    AppError::Internal(format!("用量统计数据库操作失败: {error}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::store::account_store::AccountStore;
    use crate::store::db;
    use serde_json::{Value, json};
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use uuid::Uuid;

    async fn fixture() -> (AnyPool, UsageStore, Account) {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        db::migrate(&pool, "sqlite").await.unwrap();
        sqlx::query("INSERT INTO accounts(email,token,device_id) VALUES('usage@example.invalid','synthetic','synthetic')")
            .execute(&pool).await.unwrap();
        let account = AccountStore::new(pool.clone(), "sqlite".into())
            .list()
            .await
            .unwrap()
            .remove(0);
        let mut store = UsageStore::new(pool.clone());
        store.coverage_started_at = Utc::now() - Duration::days(10);
        sqlx::query("UPDATE usage_stats_meta SET recorded_since=$1 WHERE id=1")
            .bind(timestamp(store.coverage_started_at))
            .execute(&pool)
            .await
            .unwrap();
        (pool, store, account)
    }

    fn record(
        account_id: i64,
        started_at: DateTime<Utc>,
        cost_usd: Option<f64>,
        partial: bool,
    ) -> UsageRecord {
        UsageRecord {
            record_id: Uuid::new_v4().to_string(),
            account_id,
            started_at,
            model: "claude-sonnet-5".into(),
            usage: MessageUsage {
                input_tokens: 100,
                output_tokens: 10,
                cache_read_input_tokens: 20,
                cache_creation_input_tokens: 30,
                ..Default::default()
            },
            cost_usd,
            partial,
        }
    }

    #[tokio::test]
    async fn refresh_keeps_records_and_each_reset_selects_its_own_cycle() {
        let (pool, store, mut account) = fixture().await;
        let now = Utc::now();
        account.usage_data = json!({
            "five_hour":{"utilization":10,"resets_at":timestamp(now+Duration::hours(1))},
            "seven_day":{"utilization":25,"resets_at":timestamp(now+Duration::days(1))}
        });
        for (age, cost) in [
            (Duration::days(7), 1.0),
            (Duration::hours(5), 2.0),
            (Duration::hours(4), 3.0),
            (Duration::hours(1), 4.0),
        ] {
            let item = record(account.id, now - age, Some(cost), false);
            store.record(&item).await.unwrap();
            store.record(&item).await.unwrap();
        }
        for _ in 0..2 {
            let stats = store
                .summaries(&[account.clone()], now)
                .await
                .unwrap()
                .remove(&account.id)
                .unwrap();
            assert_eq!(stats.five_hour.requests, 2);
            assert_eq!(stats.seven_day.requests, 3);
            assert_eq!(stats.five_hour.tokens, 320);
            assert_eq!(stats.five_hour.cost_usd, 7.0);
            assert_eq!(stats.five_hour.estimated_total_cost_usd, Some(70.0));
            assert_eq!(stats.seven_day.estimated_total_cost_usd, Some(36.0));
        }
        store
            .record(&record(
                account.id,
                now + Duration::minutes(70),
                Some(5.0),
                false,
            ))
            .await
            .unwrap();
        account.usage_data["five_hour"]["resets_at"] = json!(timestamp(now + Duration::hours(6)));
        let stats = store
            .summaries(&[account.clone()], now + Duration::minutes(90))
            .await
            .unwrap()
            .remove(&account.id)
            .unwrap();
        assert_eq!(stats.five_hour.requests, 1);
        assert_eq!(stats.five_hour.cost_usd, 5.0);
        assert_eq!(stats.seven_day.requests, 4);
        account.usage_data["seven_day"]["resets_at"] = json!(timestamp(now + Duration::days(8)));
        store
            .record(&record(
                account.id,
                now + Duration::days(1) + Duration::minutes(30),
                Some(6.0),
                false,
            ))
            .await
            .unwrap();
        let stats = store
            .summaries(
                &[account.clone()],
                now + Duration::days(1) + Duration::hours(1),
            )
            .await
            .unwrap()
            .remove(&account.id)
            .unwrap();
        assert_eq!(stats.seven_day.requests, 1);
        assert_eq!(stats.seven_day.cost_usd, 6.0);
        assert_eq!(stats.five_hour.basis, "rolling");
        assert_eq!(
            sqlx::query_scalar::<_, i64>("SELECT COUNT(*) FROM usage_records")
                .fetch_one(&pool)
                .await
                .unwrap(),
            6
        );
    }

    #[tokio::test]
    async fn weekly_tokens_keep_precision_above_i32_max() {
        let (_, store, account) = fixture().await;
        let now = Utc::now();
        for age in [Duration::hours(1), Duration::days(1)] {
            let mut item = record(account.id, now - age, Some(1.0), false);
            item.usage.cache_read_input_tokens = 1_200_000_000;
            store.record(&item).await.unwrap();
        }
        let stats = store
            .summaries(std::slice::from_ref(&account), now)
            .await
            .unwrap()
            .remove(&account.id)
            .unwrap();
        assert_eq!(stats.five_hour.tokens, 1_200_000_140);
        assert_eq!(stats.seven_day.tokens, 2_400_000_280);
    }

    #[tokio::test]
    async fn agy_summaries_keep_independent_model_group_windows_after_restart() {
        let (pool, store, mut account) = fixture().await;
        let now = Utc::now();
        let mut cc = account.clone();
        cc.id += 1;
        account.platform = "antigravity".into();
        account.usage_data = json!({"platform_quota":{"groups":{
            "observed_at_ms": now.timestamp_millis(),
            "items": [
                {"name":"Gemini Models","windows":[
                    {"id":"gemini-5h","period":"5h","remaining_fraction":0.5,
                     "reset_at":timestamp(now+Duration::hours(1))},
                    {"id":"gemini-weekly","period":"weekly","remaining_fraction":0.75,
                     "reset_at":timestamp(now+Duration::days(1))}
                ]},
                {"name":"Claude and GPT models","windows":[
                    {"id":"3p-5h","period":"5h","remaining_fraction":0.25,
                     "reset_at":timestamp(now+Duration::hours(4))},
                    {"id":"3p-weekly","period":"weekly","remaining_fraction":0.25,
                     "reset_at":timestamp(now-Duration::seconds(1))}
                ]}
            ]
        }}});
        for (model, elapsed, cost, tokens) in [
            (
                "gemini-4-neon",
                Duration::hours(2),
                Some(2.0),
                1_200_000_000,
            ),
            (
                "GEMINI-4-NEON-XHIGH",
                Duration::days(3),
                Some(1.0),
                1_200_000_000,
            ),
            ("gemini-5-unknown", Duration::hours(5), None, 17),
            ("claude-sonnet-5-5", Duration::hours(2), Some(3.0), 29),
            ("gpt-future", Duration::minutes(30), None, 31),
            ("gemini-4-argon", -Duration::minutes(10), Some(9.0), 53),
            ("another-model", Duration::minutes(30), Some(100.0), 61),
        ] {
            let mut item = record(account.id, now - elapsed, cost, cost.is_none());
            item.model = model.into();
            item.usage = MessageUsage {
                input_tokens: tokens,
                ..Default::default()
            };
            store.record(&item).await.unwrap();
        }
        let mut stats = store
            .agy_summaries(&[account.clone(), cc], now)
            .await
            .unwrap();
        assert_eq!(stats.len(), 1);
        let summary = stats.remove(&account.id).unwrap();
        assert!(summary.recorded_since.is_some());
        assert_eq!(summary.gemini.five_hour.requests, 1);
        assert_eq!(summary.gemini.five_hour.tokens, 1_200_000_000);
        assert_eq!(summary.gemini.five_hour.estimated_total_cost_usd, Some(4.0));
        assert_eq!(summary.gemini.seven_day.requests, 3);
        assert_eq!(summary.gemini.seven_day.tokens, 2_400_000_017);
        assert_eq!(summary.gemini.seven_day.unpriced_requests, 1);
        assert_eq!(
            summary.gemini.seven_day.estimated_total_cost_usd,
            Some(12.0)
        );
        assert_eq!(summary.claude_gpt.five_hour.requests, 1);
        assert_eq!(summary.claude_gpt.five_hour.unpriced_requests, 1);
        assert_eq!(summary.claude_gpt.five_hour.partial_requests, 1);
        assert_eq!(summary.claude_gpt.five_hour.estimated_total_cost_usd, None);
        assert_eq!(summary.claude_gpt.seven_day.basis, "rolling");
        assert_eq!(summary.claude_gpt.seven_day.requests, 2);
        assert_eq!(summary.claude_gpt.seven_day.cost_usd, 3.0);
        assert_eq!(summary.claude_gpt.seven_day.estimated_total_cost_usd, None);

        let groups = &mut account.usage_data["platform_quota"]["groups"];
        let new_now = now + Duration::hours(1) + Duration::minutes(15);
        groups["observed_at_ms"] = json!(new_now.timestamp_millis());
        groups["items"][0]["windows"][0]["reset_at"] = json!(timestamp(now + Duration::hours(6)));
        groups["items"][1]["windows"][1]["reset_at"] = Value::Null;
        drop(store);
        let restarted = UsageStore::new(pool);
        let stats = restarted
            .agy_summaries(&[account.clone()], new_now)
            .await
            .unwrap()
            .remove(&account.id)
            .unwrap();
        assert_eq!(stats.recorded_since, summary.recorded_since);
        assert_eq!(stats.gemini.five_hour.basis, "quota");
        assert_eq!(stats.gemini.five_hour.requests, 0);
        assert_eq!(stats.gemini.seven_day.requests, 4);
        assert_eq!(stats.claude_gpt.five_hour.requests, 1);
        assert_eq!(stats.claude_gpt.seven_day.basis, "rolling");
        assert_eq!(stats.claude_gpt.seven_day.tokens, 60);
        assert_eq!(stats.claude_gpt.seven_day.estimated_total_cost_usd, None);
    }

    #[tokio::test]
    async fn agy_windows_prefer_bucket_ids_and_validate_legacy_group_observations() {
        let (_, _, mut account) = fixture().await;
        let now_ms = Utc::now().timestamp_millis();
        account.platform = "antigravity".into();
        account.usage_data = json!({"platform_quota":{"groups":{
            "observed_at_ms":now_ms,
            "items":[
                {"name":"Gemini Models","windows":[
                    {"id":"legacy-5h","period":"5h","remaining_fraction":0.4},
                    {"id":"legacy-week","period":"weekly","remaining_fraction":1.2,
                     "remaining_amount":0,"reset_at":"invalid"},
                    {"id":"3p-5h","period":"5h","remaining_fraction":0.25}
                ]},
                {"name":"重命名的组","windows":[
                    {"id":"gemini-5h","period":"5h","remaining_fraction":0.75}
                ]}
            ]
        }}});
        assert_eq!(
            AgyQuotaGroup::for_model("Gemini-4-neon"),
            Some(AgyQuotaGroup::Gemini)
        );
        assert_eq!(
            AgyQuotaGroup::for_model("GPT-6.2-sol"),
            Some(AgyQuotaGroup::ClaudeGpt)
        );
        assert_eq!(
            AgyQuotaGroup::for_model("claude-fable-5-2"),
            Some(AgyQuotaGroup::ClaudeGpt)
        );
        assert_eq!(AgyQuotaGroup::for_model("unknown"), None);
        let gemini = account.agy_group_windows(AgyQuotaGroup::Gemini, now_ms);
        assert_eq!(gemini.five_hour.unwrap().remaining_fraction, Some(0.75));
        let weekly = gemini.weekly.unwrap();
        assert_eq!(weekly.remaining_fraction, None);
        assert_eq!(weekly.remaining_amount, Some(0));
        assert_eq!(weekly.reset_at, None);
        let claude = account.agy_group_windows(AgyQuotaGroup::ClaudeGpt, now_ms);
        assert_eq!(claude.five_hour.unwrap().remaining_fraction, Some(0.25));
        assert!(claude.weekly.is_none());
        for invalid in [Value::Null, json!(0), json!(now_ms + 1)] {
            account.usage_data["platform_quota"]["groups"]["observed_at_ms"] = invalid;
            let window = account.agy_group_windows(AgyQuotaGroup::Gemini, now_ms);
            assert!(window.five_hour.is_none() && window.weekly.is_none());
        }
    }

    #[tokio::test]
    async fn agy_epoch_zero_reset_sentinel_never_triggers_reset_pending_loop() {
        use crate::model::account::UsageQuotaState;
        let (_, _, mut account) = fixture().await;
        let now_ms = Utc::now().timestamp_millis();
        account.platform = "antigravity".into();
        account.usage_data = json!({"platform_quota":{"groups":{
            "observed_at_ms": now_ms,
            "items":[
                {"name":"Gemini Models","windows":[
                    {"id":"gemini-5h","period":"5h","remaining_fraction":0.85,"reset_at":"2099-01-01T05:00:00+00:00"},
                    {"id":"gemini-weekly","period":"weekly","remaining_fraction":0.25,"reset_at":"2099-01-07T00:00:00+00:00"}
                ]},
                {"name":"Claude and GPT models","windows":[
                    {"id":"3p-5h","period":"5h","remaining_fraction":1,"reset_at":"1970-01-01T00:00:00+00:00"},
                    {"id":"3p-weekly","period":"weekly","remaining_fraction":1,"reset_at":"0001-01-01T00:00:00+00:00"}
                ]}
            ]
        }}});
        let claude = account.agy_group_windows(AgyQuotaGroup::ClaudeGpt, now_ms);
        assert_eq!(claude.five_hour.unwrap().reset_at, None);
        assert_eq!(claude.weekly.unwrap().reset_at, None);
        let q = account.usage_quota_for_group(Some(AgyQuotaGroup::ClaudeGpt), now_ms);
        assert_eq!(q.state, UsageQuotaState::Observed);
        assert_eq!(q.remaining, 1.0);
        assert!(!account.agy_has_reset_pending(now_ms));
    }

    #[tokio::test]
    async fn unpriced_data_without_positive_cost_never_produces_total_estimate() {
        let (_, store, mut account) = fixture().await;
        let now = Utc::now();
        store
            .record(&record(account.id, now - Duration::minutes(1), None, true))
            .await
            .unwrap();
        for window in [
            json!({}),
            json!({"utilization":10,"resets_at":"bad"}),
            json!({"utilization":10,"resets_at":timestamp(now-Duration::seconds(1))}),
            json!({"utilization":0,"resets_at":timestamp(now+Duration::hours(1))}),
            json!({"utilization":10,"resets_at":timestamp(now+Duration::hours(1))}),
        ] {
            account.usage_data = json!({"five_hour":window});
            let stats = store
                .summaries(&[account.clone()], now)
                .await
                .unwrap()
                .remove(&account.id)
                .unwrap();
            assert_eq!(stats.five_hour.requests, 1);
            assert_eq!(stats.five_hour.unpriced_requests, 1);
            assert_eq!(stats.five_hour.partial_requests, 1);
            assert!(!stats.five_hour.coverage_complete);
            assert!(stats.five_hour.estimated_total_cost_usd.is_none());
        }
    }

    #[tokio::test]
    async fn partial_window_estimates_use_known_cost_like_sub2api() {
        let (pool, store, mut account) = fixture().await;
        let now = Utc::now();
        account.usage_data = json!({
            "five_hour":{"utilization":10,"resets_at":timestamp(now+Duration::hours(1))},
            "seven_day":{"utilization":25,"resets_at":timestamp(now+Duration::days(1))}
        });
        store
            .record(&record(
                account.id,
                now - Duration::minutes(1),
                Some(12.5),
                true,
            ))
            .await
            .unwrap();
        store
            .record(&record(account.id, now - Duration::minutes(1), None, true))
            .await
            .unwrap();
        let restarted = UsageStore::new(pool);
        let stats = restarted
            .summaries(&[account.clone()], now)
            .await
            .unwrap()
            .remove(&account.id)
            .unwrap();
        assert!(!stats.five_hour.coverage_complete);
        assert!(!stats.seven_day.coverage_complete);
        assert_eq!(stats.five_hour.unpriced_requests, 1);
        assert_eq!(stats.five_hour.partial_requests, 2);
        assert_eq!(stats.five_hour.estimated_total_cost_usd, Some(125.0));
        assert_eq!(stats.seven_day.estimated_total_cost_usd, Some(50.0));
    }

    #[tokio::test]
    async fn committed_records_survive_independent_connection_and_reopening() {
        install_default_drivers();
        let file = std::env::temp_dir().join(format!("cc2api-usage-{}.db", Uuid::new_v4()));
        let dsn = format!("sqlite:{}?mode=rwc", file.display());
        let pool = AnyPool::connect(&dsn).await.unwrap();
        db::migrate(&pool, "sqlite").await.unwrap();
        db::migrate(&pool, "sqlite").await.unwrap();
        sqlx::query("INSERT INTO accounts(email,token,device_id) VALUES('usage@example.invalid','synthetic','synthetic')").execute(&pool).await.unwrap();
        let mut account = AccountStore::new(pool.clone(), "sqlite".into())
            .list()
            .await
            .unwrap()
            .remove(0);
        let now = Utc::now();
        account.usage_data =
            json!({"five_hour":{"utilization":10,"resets_at":timestamp(now+Duration::hours(1))}});
        let store = UsageStore::new(pool.clone());
        let item = record(account.id, now - Duration::minutes(1), Some(12.5), false);
        store.record(&item).await.unwrap();
        let reader = AnyPool::connect(&dsn).await.unwrap();
        assert_eq!(
            sqlx::query_scalar::<_, i64>("SELECT COUNT(*) FROM usage_records")
                .fetch_one(&reader)
                .await
                .unwrap(),
            1
        );
        reader.close().await;
        drop(store);
        pool.close().await;
        let reopened = AnyPool::connect(&dsn).await.unwrap();
        let store = UsageStore::new(reopened.clone());
        let stats = store
            .summaries(&[account.clone()], now)
            .await
            .unwrap()
            .remove(&account.id)
            .unwrap();
        assert_eq!(stats.five_hour.cost_usd, 12.5);
        assert_eq!(stats.five_hour.requests, 1);
        assert!(!stats.five_hour.coverage_complete);
        assert_eq!(stats.five_hour.estimated_total_cost_usd, Some(125.0));
        drop(store);
        reopened.close().await;
        let _ = std::fs::remove_file(file);
    }

    #[tokio::test]
    async fn agy_mid_cycle_reset_excludes_prior_cost_and_estimates_from_delta() {
        use crate::model::window_anchor::sync_agy_window_anchors;

        let (_, store, mut account) = fixture().await;
        let now = Utc::now();
        let week_reset = now + Duration::days(4);
        account.platform = "antigravity".into();
        // 还原截图场景：重置前 3 天累积 $1538.52（周窗口原水位 92%），随后官方中途重置到已用 8.4%。
        for (elapsed, cost) in [
            (Duration::days(2), 600.0),
            (Duration::days(1), 500.0),
            (Duration::hours(3), 438.52),
        ] {
            let mut item = record(account.id, now - elapsed, Some(cost), false);
            item.model = "gemini-4-neon".into();
            store.record(&item).await.unwrap();
        }
        let t_before = now - Duration::hours(2);
        let t_reset_obs = now - Duration::hours(1);
        let prev_usage = json!({"platform_quota": {"groups": {
            "observed_at_ms": t_before.timestamp_millis(),
            "items": [{
                "name": "Gemini Models",
                "windows": [{
                    "id": "gemini-weekly",
                    "period": "weekly",
                    "remaining_fraction": 0.08,
                    "reset_at": timestamp(week_reset)
                }]
            }]
        }}});
        account.usage_data = json!({"platform_quota": {"groups": {
            "observed_at_ms": t_reset_obs.timestamp_millis(),
            "items": [{
                "name": "Gemini Models",
                "windows": [{
                    "id": "gemini-weekly",
                    "period": "weekly",
                    "remaining_fraction": 0.916,
                    "reset_at": timestamp(week_reset)
                }]
            }]
        }}});
        let next_groups = account.usage_data["platform_quota"]["groups"].clone();
        // 升级首拍尚无 window_anchors，直接从 prev_usage 引导并检出 92% -> 8.4% 中途重置。
        sync_agy_window_anchors(&mut account.usage_data, &prev_usage, &next_groups);

        let stats = store
            .agy_summaries(std::slice::from_ref(&account), now)
            .await
            .unwrap()
            .remove(&account.id)
            .unwrap();
        let weekly = &stats.gemini.seven_day;
        assert_eq!(weekly.basis, "quota");
        assert_eq!(weekly.requests, 0, "重置前历史请求必须被立即排除");
        assert_eq!(weekly.cost_usd, 0.0, "重置前 $1538.52 必须被立即排除");
        assert_eq!(weekly.estimated_total_cost_usd, None, "刚重锚 delta=0 不得输出离谱预估");
        assert!(!weekly.coverage_complete);
        assert_eq!(weekly.anchor_reason.as_deref(), Some("mid_cycle_reset"));
        assert!((weekly.anchor_base_used_pct.unwrap() - 8.4).abs() < 1e-6);

        // 锚点后花费 $25，但官方占比仅增长 0.5%（< 1%）：仍暂不输出预估。
        let mut small = record(account.id, now - Duration::minutes(40), Some(25.0), false);
        small.model = "gemini-4-neon".into();
        store.record(&small).await.unwrap();
        let prev_after_reset = account.usage_data.clone();
        account.usage_data["platform_quota"]["groups"]["observed_at_ms"] =
            json!((now - Duration::minutes(30)).timestamp_millis());
        account.usage_data["platform_quota"]["groups"]["items"][0]["windows"][0]
            ["remaining_fraction"] = json!(0.911);
        let groups_small = account.usage_data["platform_quota"]["groups"].clone();
        sync_agy_window_anchors(&mut account.usage_data, &prev_after_reset, &groups_small);
        let stats_small = store
            .agy_summaries(std::slice::from_ref(&account), now)
            .await
            .unwrap()
            .remove(&account.id)
            .unwrap();
        assert_eq!(stats_small.gemini.seven_day.requests, 1);
        assert_eq!(stats_small.gemini.seven_day.cost_usd, 25.0);
        assert_eq!(stats_small.gemini.seven_day.estimated_total_cost_usd, None);

        // 官方占比恰好增长 1.0%（原始 remaining_fraction 0.916 -> 0.906）：在浮点容差下立即恢复估算。
        let prev_before_one = account.usage_data.clone();
        account.usage_data["platform_quota"]["groups"]["observed_at_ms"] =
            json!((now - Duration::minutes(20)).timestamp_millis());
        account.usage_data["platform_quota"]["groups"]["items"][0]["windows"][0]
            ["remaining_fraction"] = json!(0.906);
        let groups_one = account.usage_data["platform_quota"]["groups"].clone();
        sync_agy_window_anchors(&mut account.usage_data, &prev_before_one, &groups_one);
        let stats_one = store
            .agy_summaries(std::slice::from_ref(&account), now)
            .await
            .unwrap()
            .remove(&account.id)
            .unwrap();
        assert!(
            (stats_one.gemini.seven_day.estimated_total_cost_usd.unwrap() - 2500.0).abs() < 1e-6,
            "恰好增长 1.0% 时应恢复无偏估算"
        );

        // 再花费 $155（总计 $180），占比推进至 18.4%（Δu = 10.0%）-> 精准外推 $1800.0。
        let mut more = record(account.id, now - Duration::minutes(15), Some(155.0), false);
        more.model = "gemini-4-neon".into();
        store.record(&more).await.unwrap();
        let prev_before_ten = account.usage_data.clone();
        account.usage_data["platform_quota"]["groups"]["observed_at_ms"] =
            json!((now - Duration::minutes(5)).timestamp_millis());
        account.usage_data["platform_quota"]["groups"]["items"][0]["windows"][0]
            ["remaining_fraction"] = json!(0.816);
        let groups_ten = account.usage_data["platform_quota"]["groups"].clone();
        sync_agy_window_anchors(&mut account.usage_data, &prev_before_ten, &groups_ten);
        let stats_ten = store
            .agy_summaries(std::slice::from_ref(&account), now)
            .await
            .unwrap()
            .remove(&account.id)
            .unwrap();
        assert_eq!(stats_ten.gemini.seven_day.requests, 2);
        assert_eq!(stats_ten.gemini.seven_day.cost_usd, 180.0);
        assert!(
            (stats_ten.gemini.seven_day.estimated_total_cost_usd.unwrap() - 1800.0).abs() < 1e-6
        );

        // 自然到期进入下一周周期后自动清空旧锚点。
        let next_now = week_reset + Duration::hours(1);
        let next_reset = week_reset + Duration::days(7);
        let prev_before_roll = account.usage_data.clone();
        account.usage_data["platform_quota"]["groups"]["observed_at_ms"] =
            json!(next_now.timestamp_millis());
        account.usage_data["platform_quota"]["groups"]["items"][0]["windows"][0]["reset_at"] =
            json!(timestamp(next_reset));
        account.usage_data["platform_quota"]["groups"]["items"][0]["windows"][0]
            ["remaining_fraction"] = json!(0.95);
        let groups_roll = account.usage_data["platform_quota"]["groups"].clone();
        sync_agy_window_anchors(&mut account.usage_data, &prev_before_roll, &groups_roll);
        let stats_roll = store
            .agy_summaries(std::slice::from_ref(&account), next_now)
            .await
            .unwrap()
            .remove(&account.id)
            .unwrap();
        assert!(stats_roll.gemini.seven_day.anchor_started_at.is_none());
        assert!(stats_roll.gemini.seven_day.anchor_reason.is_none());
    }

    #[tokio::test]
    async fn agy_and_cc_estimates_align_numerator_to_observed_at_while_display_stays_live() {
        let (_, store, mut agy) = fixture().await;
        let now = Utc::now();
        let agy_obs = now - Duration::minutes(40);
        agy.platform = "antigravity".into();
        agy.usage_data = json!({"platform_quota": {"groups": {
            "observed_at_ms": agy_obs.timestamp_millis(),
            "items": [{
                "name": "Gemini Models",
                "windows": [{
                    "id": "gemini-5h",
                    "period": "5h",
                    "remaining_fraction": 0.9,
                    "reset_at": timestamp(now + Duration::hours(3))
                }]
            }]
        }}});
        for (at, cost) in [
            (now - Duration::minutes(50), 10.0),
            (now - Duration::minutes(10), 20.0),
        ] {
            let mut item = record(agy.id, at, Some(cost), false);
            item.model = "gemini-4-neon".into();
            store.record(&item).await.unwrap();
        }
        let agy_stats = store
            .agy_summaries(std::slice::from_ref(&agy), now)
            .await
            .unwrap()
            .remove(&agy.id)
            .unwrap();
        assert_eq!(agy_stats.gemini.five_hour.requests, 2);
        assert_eq!(agy_stats.gemini.five_hour.cost_usd, 30.0);
        assert!(
            (agy_stats.gemini.five_hour.estimated_total_cost_usd.unwrap() - 100.0).abs() < 1e-6,
            "AGY 刷新滞后期间新进 $20 不得抬高预计总费用"
        );

        // CC 账号同样按窗口观测时刻对齐预估分子。
        let (_, cc_store, mut cc) = fixture().await;
        let cc_obs = now - Duration::minutes(20);
        cc.usage_data = json!({
            "five_hour": {
                "utilization": 20.0,
                "resets_at": timestamp(now + Duration::hours(3))
            },
            "window_anchors": {
                "five_hour": {
                    "last_observed_at": timestamp(cc_obs),
                    "last_used_pct": 20.0,
                    "last_reset_at": timestamp(now + Duration::hours(3))
                }
            }
        });
        cc_store
            .record(&record(cc.id, now - Duration::minutes(30), Some(10.0), false))
            .await
            .unwrap();
        cc_store
            .record(&record(cc.id, now - Duration::minutes(5), Some(30.0), false))
            .await
            .unwrap();
        let cc_stats = cc_store
            .summaries(std::slice::from_ref(&cc), now)
            .await
            .unwrap()
            .remove(&cc.id)
            .unwrap();
        assert_eq!(cc_stats.five_hour.cost_usd, 40.0);
        assert!((cc_stats.five_hour.estimated_total_cost_usd.unwrap() - 50.0).abs() < 1e-6);
    }

    #[tokio::test]
    async fn zero_base_mid_cycle_reset_estimates_immediately_on_first_spend() {
        let (_, store, mut cc) = fixture().await;
        let now = Utc::now();
        let anchor_at = now - Duration::minutes(30);
        let reset = now + Duration::hours(3);
        cc.usage_data = json!({
            "five_hour": {
                "utilization": 2.0,
                "resets_at": timestamp(reset)
            },
            "window_anchors": {
                "five_hour": {
                    "last_observed_at": timestamp(now),
                    "last_used_pct": 2.0,
                    "last_reset_at": timestamp(reset),
                    "anchor": {
                        "started_at": timestamp(anchor_at),
                        "base_used_pct": 0.0,
                        "reason": "mid_cycle_reset"
                    }
                }
            }
        });
        // 重置前 $500 必须被排除，重置后 $10 对应 2.0% 立即按 $500 估算。
        store
            .record(&record(cc.id, now - Duration::hours(1), Some(500.0), false))
            .await
            .unwrap();
        store
            .record(&record(cc.id, now - Duration::minutes(10), Some(10.0), false))
            .await
            .unwrap();
        let stats = store
            .summaries(std::slice::from_ref(&cc), now)
            .await
            .unwrap()
            .remove(&cc.id)
            .unwrap();
        assert_eq!(stats.five_hour.requests, 1);
        assert_eq!(stats.five_hour.cost_usd, 10.0);
        assert!(stats.five_hour.coverage_complete);
        assert!((stats.five_hour.estimated_total_cost_usd.unwrap() - 500.0).abs() < 1e-6);
    }
}
