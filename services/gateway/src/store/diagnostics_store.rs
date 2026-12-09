use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use chrono::{DateTime, Duration as ChronoDuration, SecondsFormat, Utc};
use serde::de::DeserializeOwned;
use sqlx::any::AnyRow;
use sqlx::{AnyPool, Row};
use tokio::sync::{mpsc, oneshot};
use tracing::warn;

use crate::error::AppError;
use crate::model::request_diagnostics::{
    AgyRequestUsage, AgyTuiDiagnostic, AgyUsageWindow, AttemptDiagnostic, DiagnosticCounts,
    DiagnosticDetail, DiagnosticHealth, DiagnosticPage, DiagnosticQuery, RequestDiagnostic,
    ToolTurnDiagnostic, normalize_correlation_id,
};
use super::request_diagnostics_admin_outcome_schema::resolve_admin_outcome;
use crate::service::native_capture;

const QUEUE_CAPACITY: usize = 1024;
const MAX_RECORD_BYTES: usize = 16 * 1024;
const ERROR_OUTCOMES: &str = "('incomplete','upstream_error','upstream_rejected','local_rejected','transport_error','body_error')";

#[derive(Clone)]
enum SqlArg {
    Text(String),
    Int(i64),
}

/// 按实际传入筛选条件动态组装 WHERE 与顺序参数，避免静态 OR 破坏索引。
#[derive(Clone, Default)]
struct WhereBuilder {
    clauses: Vec<String>,
    args: Vec<SqlArg>,
}

impl WhereBuilder {
    fn push_text(&mut self, value: impl Into<String>) -> String {
        self.args.push(SqlArg::Text(value.into()));
        format!("${}", self.args.len())
    }

    fn push_int(&mut self, value: i64) -> String {
        self.args.push(SqlArg::Int(value));
        format!("${}", self.args.len())
    }

    fn push_clause(&mut self, clause: impl Into<String>) {
        self.clauses.push(clause.into());
    }

    fn where_sql(&self) -> String {
        format!("WHERE {}", self.clauses.join(" AND "))
    }

    fn bind_all<'q>(
        &'q self,
        mut query: sqlx::query::Query<'q, sqlx::Any, sqlx::any::AnyArguments<'q>>,
    ) -> sqlx::query::Query<'q, sqlx::Any, sqlx::any::AnyArguments<'q>> {
        for arg in &self.args {
            query = match arg {
                SqlArg::Text(value) => query.bind(value.as_str()),
                SqlArg::Int(value) => query.bind(*value),
            };
        }
        query
    }
}

/// 当前进程真实请求的保留许可，终结与异常 Drop 均释放。
pub(crate) struct ActiveDiagnostic {
    active: Arc<Mutex<HashSet<String>>>,
    id: String,
}

impl Drop for ActiveDiagnostic {
    fn drop(&mut self) {
        self.active
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .remove(&self.id);
    }
}

/// 一次无正文的诊断写入；尝试完成时同时保证父请求存在。
pub(crate) struct DiagnosticEvent {
    pub request: RequestDiagnostic,
    pub attempt: Option<AttemptDiagnostic>,
}

enum WriteCommand {
    Record(DiagnosticEvent),
    ToolTurn {
        attempt_id: String,
        account_id: i64,
        turn: ToolTurnDiagnostic,
    },
    CaptureStatus {
        attempt_id: String,
        account_id: i64,
        status: String,
    },
    ControlState {
        attempt_id: String,
        account_id: i64,
        status: String,
        observed_at: String,
        tui_turn_verified: bool,
    },
    AgyTuiDiagnostic {
        attempt_id: String,
        account_id: i64,
        diagnostic: AgyTuiDiagnostic,
    },
    Flush(oneshot::Sender<()>),
}

/// 独立诊断持久化与有界后台写入，不参与费用统计。
pub struct DiagnosticsStore {
    pool: AnyPool,
    sender: mpsc::Sender<WriteCommand>,
    dropped: Arc<AtomicU64>,
    failures: Arc<AtomicU64>,
    observation_failures: AtomicU64,
    active: Arc<Mutex<HashSet<String>>>,
    rejected_ingress_dir: Option<PathBuf>,
}

impl DiagnosticsStore {
    /// 创建后台写入器，须在 Tokio 运行时内调用。
    /// @param pool 已迁移的共享数据库连接池。
    /// @return 可供网关与管理查询共享的存储。
    pub fn new(pool: AnyPool) -> Self {
        Self::with_rejected_ingress_dir(pool, None)
    }

    /// 创建诊断写入器并装配本地拒绝归档。@param pool 已迁移的连接池。@param directory 与摘要分离的私有目录。@return 可用的诊断存储。
    pub fn with_rejected_ingress_dir(pool: AnyPool, directory: Option<PathBuf>) -> Self {
        let (sender, mut receiver) = mpsc::channel(QUEUE_CAPACITY);
        let dropped = Arc::new(AtomicU64::new(0));
        let failures = Arc::new(AtomicU64::new(0));
        let writer_pool = pool.clone();
        let writer_failures = failures.clone();
        let active = Arc::new(Mutex::new(HashSet::new()));
        let writer_active = active.clone();
        let writer_directory = directory.clone();
        tokio::spawn(async move {
            let mut interval = tokio::time::interval(Duration::from_secs(3600));
            loop {
                tokio::select! {
                    command = receiver.recv() => match command {
                        Some(WriteCommand::Record(event)) => {
                            if write_event(&writer_pool, &event).await.is_err() {
                                writer_failures.fetch_add(1, Ordering::Relaxed);
                                warn!(request_id = %event.request.request_id, "请求诊断写入失败");
                            }
                        }
                        Some(WriteCommand::ToolTurn {attempt_id, account_id, turn}) => {
                            if update_attempt_fact(&writer_pool, &attempt_id, account_id, Some(&turn),None,None,None).await.is_err() {
                                writer_failures.fetch_add(1, Ordering::Relaxed);
                                warn!("原生工具诊断更新失败");
                            }
                        }
                        Some(WriteCommand::CaptureStatus {attempt_id,account_id,status}) => {
                            if update_attempt_fact(&writer_pool,&attempt_id,account_id,None,Some(&status),None,None).await.is_err() {writer_failures.fetch_add(1,Ordering::Relaxed);}
                        }
                        Some(WriteCommand::ControlState {attempt_id,account_id,status,observed_at,tui_turn_verified}) => {
                            if update_attempt_fact(&writer_pool,&attempt_id,account_id,None,None,Some((&status,&observed_at,tui_turn_verified)),None).await.is_err() {writer_failures.fetch_add(1,Ordering::Relaxed);}
                        }
                        Some(WriteCommand::AgyTuiDiagnostic {attempt_id,account_id,diagnostic}) => {
                            if update_attempt_fact(&writer_pool,&attempt_id,account_id,None,None,None,Some(&diagnostic)).await.is_err() {
                                writer_failures.fetch_add(1, Ordering::Relaxed);
                                warn!("AGY 交互尝试诊断补写失败");
                            }
                        }
                        Some(WriteCommand::Flush(done)) => { let _ = done.send(()); }
                        None => break,
                    },
                    _ = interval.tick() => {
                        if prune(&writer_pool, Utc::now(), &writer_active).await.is_err() {
                            writer_failures.fetch_add(1, Ordering::Relaxed);
                            warn!("请求诊断历史清理失败");
                        }
                        if let Some(directory) = &writer_directory {
                            native_capture::prune_gateway_rejections(directory.clone());
                        }
                    }
                }
            }
        });
        Self {
            pool,
            sender,
            dropped,
            failures,
            observation_failures: AtomicU64::new(0),
            active,
            rejected_ingress_dir: directory,
        }
    }

    /// 返回可写入或读取的本地拒绝目录。@return 缺省未装配。
    pub(crate) fn rejected_ingress_dir(&self) -> Option<&Path> {
        self.rejected_ingress_dir.as_deref()
    }

    /// 在首条记录入队前登记真实请求，历史 unfinished 记录不产生许可。
    /// @param id 当前网关生成的内部请求 UUID。
    /// @return 随请求终结释放的许可。
    pub(crate) fn track_request(&self, id: &str) -> ActiveDiagnostic {
        self.active
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .insert(id.to_owned());
        ActiveDiagnostic {
            active: self.active.clone(),
            id: id.to_owned(),
        }
    }

    /// 幂等创建 SQLite/PostgreSQL 共用的诊断表与索引。
    /// @param pool 数据库连接池。
    /// @return 迁移结果。
    pub async fn migrate(pool: &AnyPool) -> Result<(), sqlx::Error> {
        super::database_schema::migrate_diagnostics(pool).await?;
        let mut tx = pool.begin().await?;
        let driver = if pool.connect_options().database_url.scheme() == "sqlite" {
            "sqlite"
        } else {
            "postgres"
        };
        super::request_records_schema::apply(&mut tx, driver).await?;
        super::request_diagnostics_admin_outcome_schema::apply(&mut tx, driver).await?;
        tx.commit().await
    }

    /// 汇总反重力账号已落库的用量。@param accounts 当前页反重力账号。@param now 固定查询时刻。@return 以账号 ID 为键的滚动窗口。
    pub async fn agy_request_usage(
        &self,
        accounts: &[i64],
        now: DateTime<Utc>,
    ) -> Result<HashMap<i64, AgyRequestUsage>, AppError> {
        let mut result = accounts
            .iter()
            .map(|&id| (id, AgyRequestUsage::default()))
            .collect::<HashMap<_, _>>();
        if accounts.is_empty() {
            return Ok(result);
        }
        let (source, tokens, partial) = if self.pool.connect_options().database_url.scheme()
            == "sqlite"
        {
            (
                "json_extract(a.summary_json,'$.context.usage.source')",
                "CASE WHEN json_type(a.summary_json,'$.context.usage.total_tokens')='integer'
                  AND typeof(json_extract(a.summary_json,'$.context.usage.total_tokens'))='integer'
                  AND json_extract(a.summary_json,'$.context.usage.total_tokens')>=0
                  THEN json_extract(a.summary_json,'$.context.usage.total_tokens') END",
                "COALESCE(json_extract(a.summary_json,'$.partial'),1)<>0
                  OR COALESCE(json_extract(a.summary_json,'$.context.usage.complete'),0)<>1",
            )
        } else {
            (
                "a.summary_json::jsonb #>> '{context,usage,source}'",
                "CASE WHEN jsonb_typeof(a.summary_json::jsonb #> '{context,usage,total_tokens}')='number'
                  AND (a.summary_json::jsonb #>> '{context,usage,total_tokens}') ~ '^[0-9]{1,20}$'
                  THEN (a.summary_json::jsonb #>> '{context,usage,total_tokens}')::numeric END",
                "(a.summary_json::jsonb -> 'partial') IS DISTINCT FROM 'false'::jsonb
                  OR (a.summary_json::jsonb #> '{context,usage,complete}') IS DISTINCT FROM 'true'::jsonb",
            )
        };
        let ids = (4..4 + accounts.len())
            .map(|index| format!("${index}"))
            .collect::<Vec<_>>()
            .join(",");
        // 同账号的 HTTP 请求合并为一行，每次已终结尝试的源总量各计一次。
        let sql = format!(
            "WITH attempts AS (
               SELECT a.account_id,r.request_id,r.started_at,
                 CASE WHEN ({source})='gemini_usage_metadata' THEN ({tokens}) END AS tokens,
                 CASE WHEN ({partial}) THEN 1 ELSE 0 END AS partial
               FROM request_diagnostics r JOIN request_diagnostic_attempts a ON a.request_id=r.request_id
               WHERE r.platform='antigravity' AND r.entry_protocol='gemini' AND r.finished_at IS NOT NULL
                 AND r.started_at >= $1 AND r.started_at < $2 AND a.platform='antigravity'
                 AND a.finished_at IS NOT NULL AND a.account_id IN ({ids})
             ), requests AS (
               SELECT account_id,request_id,started_at,SUM(tokens) AS tokens,
                 MAX(CASE WHEN tokens IS NULL THEN 1 ELSE partial END) AS partial
               FROM attempts GROUP BY account_id,request_id,started_at
             )
             SELECT CAST(account_id AS BIGINT) AS account_id,
               CAST(SUM(CASE WHEN started_at >= $3 THEN 1 ELSE 0 END) AS TEXT) AS short_requests,
               COALESCE(CAST(SUM(CASE WHEN started_at >= $3 THEN tokens END) AS TEXT),'') AS short_tokens,
               CAST(SUM(CASE WHEN started_at >= $3 THEN partial ELSE 0 END) AS TEXT) AS short_partial,
               CAST(COUNT(*) AS TEXT) AS long_requests,COALESCE(CAST(SUM(tokens) AS TEXT),'') AS long_tokens,
               CAST(SUM(partial) AS TEXT) AS long_partial
             FROM requests GROUP BY account_id"
        );
        let mut query = sqlx::query(&sql)
            .bind(retention_cutoff(now))
            .bind(now.to_rfc3339_opts(SecondsFormat::Millis, true))
            .bind((now - ChronoDuration::hours(5)).to_rfc3339_opts(SecondsFormat::Millis, true));
        for id in accounts {
            query = query.bind(*id);
        }
        for row in query.fetch_all(&self.pool).await? {
            let window = |requests, tokens, partial| {
                Ok::<_, AppError>(AgyUsageWindow {
                    requests: usage_count(&row, requests)?.unwrap_or(0),
                    tokens: usage_count(&row, tokens)?,
                    partial_requests: usage_count(&row, partial)?.unwrap_or(0),
                })
            };
            result.insert(
                row.try_get("account_id")?,
                AgyRequestUsage {
                    five_hour: window("short_requests", "short_tokens", "short_partial")?,
                    seven_day: window("long_requests", "long_tokens", "long_partial")?,
                },
            );
        }
        Ok(result)
    }

    /// 尝试入队，队列饱和时只记录失败计数，不阻塞转发。
    /// @param event 已完成白名单提取的诊断事件。
    /// @return 无返回值。
    pub(crate) fn submit(&self, event: DiagnosticEvent) {
        if self.sender.try_send(WriteCommand::Record(event)).is_err() {
            let count = self.dropped.fetch_add(1, Ordering::Relaxed) + 1;
            if count == 1 || count % 100 == 0 {
                warn!(dropped_records = count, "请求诊断队列不可用或已满");
            }
        }
    }

    /// 按原attempt和账号更新工具最近观测，保留HTTP终态。@param attempt_id 原尝试。@param account_id 原账号。@param turn 受控工具事实。@return 无。
    pub(crate) fn tool_turn(&self, attempt_id: &str, account_id: i64, turn: ToolTurnDiagnostic) {
        if self
            .sender
            .try_send(WriteCommand::ToolTurn {
                attempt_id: attempt_id.into(),
                account_id,
                turn,
            })
            .is_err()
        {
            self.dropped.fetch_add(1, Ordering::Relaxed);
        }
    }

    /// 仅补同次采集结果，保留原业务终态。@param attempt_id 尝试。@param account_id 账号。@param status 受控采集状态。@return 无。
    pub(crate) fn capture_status(&self, attempt_id: &str, account_id: i64, status: &str) {
        if self
            .sender
            .try_send(WriteCommand::CaptureStatus {
                attempt_id: attempt_id.into(),
                account_id,
                status: status.into(),
            })
            .is_err()
        {
            self.dropped.fetch_add(1, Ordering::Relaxed);
        }
    }

    /// 独立记录原生物理控制收口，保留HTTP与模型结果。@param attempt_id 尝试。@param account_id 账号。@param status 控制终态。@param observed_at 实际观测时刻。@param tui_turn_verified TUI 交付与收口核验结果。@return 无。
    pub(crate) fn control_state(
        &self,
        attempt_id: &str,
        account_id: i64,
        status: &str,
        observed_at: &str,
        tui_turn_verified: bool,
    ) {
        if self
            .sender
            .try_send(WriteCommand::ControlState {
                attempt_id: attempt_id.into(),
                account_id,
                status: status.into(),
                observed_at: observed_at.into(),
                tui_turn_verified,
            })
            .is_err()
        {
            self.dropped.fetch_add(1, Ordering::Relaxed);
        }
    }

    /// 按原尝试补写原生诊断，保留公开状态与实际收口。
    /// @param attempt_id 原尝试。@param account_id 原账号。@param diagnostic 已验证摘要。@return 无。
    pub(crate) fn agy_tui_diagnostic(
        &self,
        attempt_id: &str,
        account_id: i64,
        diagnostic: AgyTuiDiagnostic,
    ) {
        if self
            .sender
            .try_send(WriteCommand::AgyTuiDiagnostic {
                attempt_id: attempt_id.into(),
                account_id,
                diagnostic,
            })
            .is_err()
        {
            self.dropped.fetch_add(1, Ordering::Relaxed);
        }
    }

    /// 计数有界采样或解码失败，只输出固定诊断文案。
    /// @return 无返回值。
    pub(crate) fn observation_failed(&self) {
        let count = self.observation_failures.fetch_add(1, Ordering::Relaxed) + 1;
        if count == 1 || count % 100 == 0 {
            warn!(observation_failures = count, "请求诊断响应采样不完整");
        }
    }

    /// 等待此前队列中的写入结束，用于受控收尾和验证。
    /// @return 写入器可用且队列已消费，或明确的存储不可用错误。
    pub async fn flush(&self) -> Result<(), AppError> {
        let (done, wait) = oneshot::channel();
        tokio::time::timeout(Duration::from_secs(5), async {
            self.sender
                .send(WriteCommand::Flush(done))
                .await
                .map_err(|_| unavailable())?;
            wait.await.map_err(|_| unavailable())
        })
        .await
        .map_err(|_| unavailable())?
    }

    /// 分页读取诊断，不触发清理或上游请求。
    /// @param query 管理员提供的过滤条件。
    /// @return 请求列表、总数与采集失败计数。
    pub async fn list(&self, query: DiagnosticQuery) -> Result<DiagnosticPage, AppError> {
        let page = query.page.unwrap_or(1);
        let page_size = query.page_size.unwrap_or(50);
        if page == 0 || !(1..=200).contains(&page_size) || query.account_id.is_some_and(|v| v <= 0)
        {
            return Err(AppError::BadRequest("无效的诊断分页或账号参数".into()));
        }
        let platform = query_filter(
            query.platform,
            &["claude_code", "antigravity", "history_unknown"],
        )?;
        let protocol = query_filter(
            query.entry_protocol,
            &["anthropic_messages", "gemini", "history_unknown"],
        )?;
        let kernel = query_filter(query.kernel_version, &[])?;
        let requested_model = query_filter(query.requested_model, &[])?;
        let actual_model = query_filter(query.actual_model, &[])?;
        let id = query.correlation_id.unwrap_or_default();
        if id.len() > 128 {
            return Err(AppError::BadRequest("关联标识过长".into()));
        }
        let id = if id.is_empty() {
            id
        } else {
            normalize_correlation_id(&id)
        };
        let outcome = query.outcome.unwrap_or_default();
        if !outcome.is_empty()
            && ![
                "errors",
                "in_progress",
                "success",
                "completed",
                "local_rejected",
                "local_response",
                "mock",
                "cache_hit",
                "upstream_rejected",
                "upstream_error",
                "transport_error",
                "body_error",
                "cancelled",
                "incomplete",
            ]
            .contains(&outcome.as_str())
        {
            return Err(AppError::BadRequest("未知的诊断结果".into()));
        }
        let since = query_time(query.since)?;
        let until = query_time(query.until)?;
        if !since.is_empty() && !until.is_empty() && since >= until {
            return Err(AppError::BadRequest("诊断时间范围无效".into()));
        }
        let cutoff = retention_cutoff(Utc::now());
        let expired_active = expired_active_ids(&self.pool, &cutoff, &self.active)
            .await
            .map_err(|_| unavailable())?;
        let mut base = WhereBuilder::default();
        if expired_active.is_empty() {
            let lower = if !since.is_empty() && since > cutoff {
                since.clone()
            } else {
                cutoff.clone()
            };
            let p = base.push_text(lower);
            base.push_clause(format!("r.started_at >= {p}"));
        } else {
            let p_cut = base.push_text(cutoff.clone());
            let in_list = expired_active
                .iter()
                .map(|item| base.push_text(item.clone()))
                .collect::<Vec<_>>()
                .join(",");
            base.push_clause(format!("(r.started_at >= {p_cut} OR r.request_id IN ({in_list}))"));
            if !since.is_empty() {
                let p = base.push_text(since.clone());
                base.push_clause(format!("r.started_at >= {p}"));
            }
        }
        if !until.is_empty() {
            let p = base.push_text(until);
            base.push_clause(format!("r.started_at < {p}"));
        }
        if let Some(account) = query.account_id.filter(|&value| value != 0) {
            let p = base.push_int(account);
            base.push_clause(format!(
                "(r.account_id={p} OR EXISTS(SELECT 1 FROM request_diagnostic_attempts a WHERE a.request_id=r.request_id AND a.account_id={p}))"
            ));
        }
        if !id.is_empty() {
            let p = base.push_text(id);
            base.push_clause(format!(
                "(r.request_id={p} OR r.response_request_id={p} OR EXISTS(SELECT 1 FROM request_diagnostic_attempts a WHERE a.request_id=r.request_id AND a.upstream_request_id={p}))"
            ));
        }
        if !platform.is_empty() {
            if platform == "history_unknown" {
                base.push_clause("r.platform IS NULL");
            } else {
                let p = base.push_text(platform);
                base.push_clause(format!("r.platform={p}"));
            }
        }
        if !protocol.is_empty() {
            if protocol == "history_unknown" {
                base.push_clause("r.entry_protocol IS NULL");
            } else {
                let p = base.push_text(protocol);
                base.push_clause(format!("r.entry_protocol={p}"));
            }
        }
        if !requested_model.is_empty() {
            if requested_model == "history_unknown" {
                base.push_clause("r.requested_model IS NULL");
            } else {
                let p = base.push_text(requested_model);
                base.push_clause(format!("r.requested_model={p}"));
            }
        }
        if !kernel.is_empty() {
            if kernel == "history_unknown" {
                base.push_clause("(EXISTS(SELECT 1 FROM request_diagnostic_attempts k WHERE k.request_id=r.request_id AND k.kernel_version IS NULL) OR NOT EXISTS(SELECT 1 FROM request_diagnostic_attempts k WHERE k.request_id=r.request_id))");
            } else {
                let p = base.push_text(kernel);
                base.push_clause(format!(
                    "EXISTS(SELECT 1 FROM request_diagnostic_attempts k WHERE k.request_id=r.request_id AND k.kernel_version={p})"
                ));
            }
        }
        if !actual_model.is_empty() {
            if actual_model == "history_unknown" {
                base.push_clause("(EXISTS(SELECT 1 FROM request_diagnostic_attempts m WHERE m.request_id=r.request_id AND m.actual_model IS NULL) OR NOT EXISTS(SELECT 1 FROM request_diagnostic_attempts m WHERE m.request_id=r.request_id))");
            } else {
                let p = base.push_text(actual_model);
                base.push_clause(format!(
                    "EXISTS(SELECT 1 FROM request_diagnostic_attempts m WHERE m.request_id=r.request_id AND m.actual_model={p})"
                ));
            }
        }

        // 单次聚合同时给出快捷计数与当前结果筛选的 total，默认视图只扫覆盖索引。
        let custom_outcome = !outcome.is_empty() && outcome != "errors" && outcome != "in_progress";
        let mut counts_builder = base.clone();
        let counts_where = counts_builder.where_sql();
        let counts_sql = if custom_outcome {
            let p_out = counts_builder.push_text(outcome.clone());
            format!(
                "SELECT CAST(COUNT(*) AS BIGINT) AS all_count,
                        CAST(COALESCE(SUM(CASE WHEN r.admin_outcome IN {ERROR_OUTCOMES} THEN 1 ELSE 0 END),0) AS BIGINT) AS errors,
                        CAST(COALESCE(SUM(CASE WHEN r.admin_outcome='in_progress' THEN 1 ELSE 0 END),0) AS BIGINT) AS processing,
                        CAST(COALESCE(SUM(CASE WHEN r.admin_outcome={p_out} THEN 1 ELSE 0 END),0) AS BIGINT) AS matched
                 FROM request_diagnostics r {counts_where}"
            )
        } else {
            format!(
                "SELECT CAST(COUNT(*) AS BIGINT) AS all_count,
                        CAST(COALESCE(SUM(CASE WHEN r.admin_outcome IN {ERROR_OUTCOMES} THEN 1 ELSE 0 END),0) AS BIGINT) AS errors,
                        CAST(COALESCE(SUM(CASE WHEN r.admin_outcome='in_progress' THEN 1 ELSE 0 END),0) AS BIGINT) AS processing
                 FROM request_diagnostics r {counts_where}"
            )
        };
        let counts = counts_builder
            .bind_all(sqlx::query(&counts_sql))
            .fetch_one(&self.pool)
            .await
            .map_err(|_| unavailable())?;
        let all: i64 = counts.try_get("all_count").map_err(|_| unavailable())?;
        let errors: i64 = counts.try_get("errors").map_err(|_| unavailable())?;
        let processing: i64 = counts.try_get("processing").map_err(|_| unavailable())?;
        let total = match outcome.as_str() {
            "" => all,
            "errors" => errors,
            "in_progress" => processing,
            _ => counts.try_get("matched").map_err(|_| unavailable())?,
        };

        let offset = i64::from(page - 1) * i64::from(page_size);
        let items = if total == 0 || offset >= total {
            Vec::new()
        } else {
            if outcome == "errors" {
                base.push_clause(format!("r.admin_outcome IN {ERROR_OUTCOMES}"));
            } else if !outcome.is_empty() {
                let p = base.push_text(outcome);
                base.push_clause(format!("r.admin_outcome={p}"));
            }
            let page_where = base.where_sql();
            let p_limit = base.push_int(i64::from(page_size));
            let p_offset = base.push_int(offset);
            let rows_sql = format!(
                "WITH page AS (
                    SELECT r.request_id,r.started_at,r.account_id,r.admin_outcome,r.summary_json
                    FROM request_diagnostics r {page_where}
                    ORDER BY r.started_at DESC,r.request_id DESC LIMIT {p_limit} OFFSET {p_offset}
                 )
                 SELECT p.summary_json,p.admin_outcome AS display_outcome,
                        COALESCE(d.summary_json,'') AS last_attempt,
                        COALESCE(a.name,'') AS account_name,COALESCE(a.email,'') AS account_email
                 FROM page p LEFT JOIN accounts a ON a.id=p.account_id
                 LEFT JOIN request_diagnostic_attempts d ON d.attempt_id=(
                     SELECT latest.attempt_id FROM request_diagnostic_attempts latest
                     WHERE latest.request_id=p.request_id ORDER BY latest.ordinal DESC,latest.attempt_id DESC LIMIT 1)
                 ORDER BY p.started_at DESC,p.request_id DESC"
            );
            let rows = base
                .bind_all(sqlx::query(&rows_sql))
                .fetch_all(&self.pool)
                .await
                .map_err(|_| unavailable())?;
            rows.iter()
                .map(|row| {
                    let mut item: RequestDiagnostic =
                        decode(row.try_get("summary_json").map_err(|_| unavailable())?)?;
                    (item.account_name, item.account_email) =
                        account_display(row, "account_name", "account_email")?;
                    let attempt: String =
                        row.try_get("last_attempt").map_err(|_| unavailable())?;
                    let mut last = if attempt.is_empty() {
                        None
                    } else {
                        Some(Box::new(decode(attempt)?))
                    };
                    apply_admin_outcome(row, &mut item, last.as_deref_mut())?;
                    item.last_attempt = last;
                    Ok(item)
                })
                .collect::<Result<Vec<_>, AppError>>()?
        };
        Ok(DiagnosticPage {
            items,
            total,
            page,
            page_size,
            counts: DiagnosticCounts {
                all,
                errors,
                processing,
            },
            health: DiagnosticHealth {
                dropped_records: self.dropped.load(Ordering::Relaxed),
                write_failures: self.failures.load(Ordering::Relaxed),
                observation_failures: self.observation_failures.load(Ordering::Relaxed),
            },
        })
    }

    /// 读取单个请求及其所有尝试详情，已过保留窗口的非在途记录返回 NotFound。
    /// @param request_id 列表或响应返回的内部请求 UUID。
    /// @return 请求详情；不存在时返回 NotFound。
    pub async fn detail(&self, request_id: &str) -> Result<DiagnosticDetail, AppError> {
        let is_active = self
            .active
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .contains(request_id);
        let rows = if is_active {
            sqlx::query(
                "SELECT r.summary_json,r.admin_outcome AS display_outcome,COALESCE(a.name,'') AS account_name,COALESCE(a.email,'') AS account_email,
                        COALESCE(d.summary_json,'') AS attempt_json,COALESCE(da.name,'') AS attempt_name,COALESCE(da.email,'') AS attempt_email
                 FROM request_diagnostics r LEFT JOIN accounts a ON a.id=r.account_id
                 LEFT JOIN request_diagnostic_attempts d ON d.request_id=r.request_id LEFT JOIN accounts da ON da.id=d.account_id
                 WHERE r.request_id=$1
                 ORDER BY d.ordinal,d.attempt_id",
            )
            .bind(request_id)
            .fetch_all(&self.pool)
            .await
            .map_err(|_| unavailable())?
        } else {
            sqlx::query(
                "SELECT r.summary_json,r.admin_outcome AS display_outcome,COALESCE(a.name,'') AS account_name,COALESCE(a.email,'') AS account_email,
                        COALESCE(d.summary_json,'') AS attempt_json,COALESCE(da.name,'') AS attempt_name,COALESCE(da.email,'') AS attempt_email
                 FROM request_diagnostics r LEFT JOIN accounts a ON a.id=r.account_id
                 LEFT JOIN request_diagnostic_attempts d ON d.request_id=r.request_id LEFT JOIN accounts da ON da.id=d.account_id
                 WHERE r.request_id=$1 AND r.started_at >= $2
                 ORDER BY d.ordinal,d.attempt_id",
            )
            .bind(request_id)
            .bind(retention_cutoff(Utc::now()))
            .fetch_all(&self.pool)
            .await
            .map_err(|_| unavailable())?
        };
        let row = rows.first().ok_or(AppError::NotFound)?;
        let mut request: RequestDiagnostic =
            decode(row.try_get("summary_json").map_err(|_| unavailable())?)?;
        (request.account_name, request.account_email) =
            account_display(row, "account_name", "account_email")?;
        let mut attempts = Vec::new();
        for row in &rows {
            let raw: String = row.try_get("attempt_json").map_err(|_| unavailable())?;
            if !raw.is_empty() {
                let mut item: AttemptDiagnostic = decode(raw)?;
                (item.account_name, item.account_email) =
                    account_display(row, "attempt_name", "attempt_email")?;
                attempts.push(item);
            }
        }
        apply_admin_outcome(row, &mut request, attempts.last_mut())?;
        Ok(DiagnosticDetail { request, attempts })
    }
}

/// 将数据库核验的完成状态用于本次管理响应。原始模型与用量观察继续沿各自字段返回。
/// @param row 同一读取快照中的分类。@param request 根请求。@param last 末次尝试。@return 投影结果。
fn apply_admin_outcome(
    row: &AnyRow,
    request: &mut RequestDiagnostic,
    last: Option<&mut AttemptDiagnostic>,
) -> Result<(), AppError> {
    let display: String = row.try_get("display_outcome").map_err(|_| unavailable())?;
    if display == "completed"
        && let Some(last) = last
    {
        request.outcome = display;
        request.error_stage = None;
        last.outcome = "completed".into();
        last.error_stage = None;
    }
    Ok(())
}

fn account_display(
    row: &AnyRow,
    name_col: &str,
    email_col: &str,
) -> Result<(Option<String>, Option<String>), AppError> {
    // 只投影读取时的安全资料；持久摘要及业务热路径继续保持原来的匿名边界。
    let name: String = row.try_get(name_col).map_err(|_| unavailable())?;
    let email: String = row.try_get(email_col).map_err(|_| unavailable())?;
    Ok((
        (!name.trim().is_empty()).then_some(name),
        (!email.trim().is_empty()).then_some(email),
    ))
}

fn unavailable() -> AppError {
    AppError::ServiceUnavailable("请求诊断存储不可用".into())
}

fn decode<T: DeserializeOwned>(value: String) -> Result<T, AppError> {
    serde_json::from_str(&value).map_err(|_| unavailable())
}

fn query_time(value: Option<String>) -> Result<String, AppError> {
    value
        .map(|value| {
            DateTime::parse_from_rfc3339(&value)
                .map(|value| {
                    value
                        .with_timezone(&Utc)
                        .to_rfc3339_opts(SecondsFormat::Millis, true)
                })
                .map_err(|_| AppError::BadRequest("诊断时间须为 RFC3339".into()))
        })
        .transpose()
        .map(|v| v.unwrap_or_default())
}

fn query_filter(value: Option<String>, choices: &[&str]) -> Result<String, AppError> {
    let value = value.unwrap_or_default();
    if value.is_empty() {
        return Ok(value);
    }
    if value.len() > 128
        || !value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))
        || (!choices.is_empty() && !choices.contains(&value.as_str()))
    {
        return Err(AppError::BadRequest("诊断筛选值无效".into()));
    }
    Ok(value)
}

async fn update_attempt_fact(
    pool: &AnyPool,
    attempt_id: &str,
    account_id: i64,
    turn: Option<&ToolTurnDiagnostic>,
    capture: Option<&str>,
    control: Option<(&str, &str, bool)>,
    tui_diagnostic: Option<&AgyTuiDiagnostic>,
) -> Result<(), sqlx::Error> {
    let mut tx = pool.begin().await?;
    if pool.connect_options().database_url.scheme() == "sqlite" {
        // 与凭据提交共享SQLite写权限，防止限定字段补写使用过期读快照。
        sqlx::query("UPDATE request_diagnostic_attempts SET ordinal=ordinal WHERE 1=0")
            .execute(&mut *tx)
            .await?;
    }
    let row = sqlx::query("SELECT summary_json FROM request_diagnostic_attempts WHERE attempt_id=$1 AND account_id=$2")
        .bind(attempt_id).bind(account_id).fetch_optional(&mut *tx).await?;
    if let Some(row) = row {
        let raw: String = row.try_get("summary_json")?;
        let mut attempt: AttemptDiagnostic = serde_json::from_str(&raw)
            .map_err(|_| sqlx::Error::Protocol("工具诊断摘要损坏".into()))?;
        let mut changed = false;
        if let Some(status) = capture {
            attempt.capture_status = Some(status.into());
            changed = true;
        }
        if let (Some(context), Some(turn)) = (attempt.context.as_mut(), turn) {
            let previous = context.tool_turn.as_ref();
            // 终态不可被晚到的waiting覆盖，重复收口保持原观测时刻。
            if previous.is_none_or(|old| old.state == "waiting" || old.state == "continuation") {
                context.tool_turn = Some(turn.clone());
                changed = true;
            }
        }
        if let (Some(context), Some((status, observed_at, tui_turn_verified))) =
            (attempt.context.as_mut(), control)
        {
            if context.control_state.is_none() {
                if status == "completed" && context.kernel.as_deref() == Some("agy_tui") {
                    context.tui_completed_without_stop = Some(tui_turn_verified);
                }
                context.control_state = Some(status.into());
                context.control_observed_at = Some(observed_at.into());
                changed = true;
            }
        }
        if let (Some(context), Some(diagnostic)) = (attempt.context.as_mut(), tui_diagnostic)
            && context.agy_tui_diagnostic.is_none()
        {
            context.agy_tui_diagnostic = Some(diagnostic.clone());
            changed = true;
        }
        if changed {
            let raw = serde_json::to_string(&attempt)
                .map_err(|_| sqlx::Error::Protocol("原生尝试诊断编码失败".into()))?;
            if raw.len() > MAX_RECORD_BYTES {
                return Err(sqlx::Error::Protocol("工具诊断超限".into()));
            }
            sqlx::query("UPDATE request_diagnostic_attempts SET summary_json=$1 WHERE attempt_id=$2 AND account_id=$3")
                    .bind(raw).bind(attempt_id).bind(account_id).execute(&mut *tx).await?;
            if attempt.outcome == "incomplete"
                && attempt
                    .context
                    .as_ref()
                    .and_then(|c| c.platform.as_deref())
                    == Some("antigravity")
            {
                sync_admin_outcome(&mut tx, &attempt.request_id).await?;
            }
        }
    }
    tx.commit().await
}

async fn write_event(pool: &AnyPool, event: &DiagnosticEvent) -> Result<(), sqlx::Error> {
    let request = &event.request;
    let json = serde_json::to_string(request)
        .map_err(|_| sqlx::Error::Protocol("诊断序列化失败".into()))?;
    let attempt_json = event
        .attempt
        .as_ref()
        .map(serde_json::to_string)
        .transpose()
        .map_err(|_| sqlx::Error::Protocol("诊断序列化失败".into()))?;
    if json.len() > MAX_RECORD_BYTES
        || attempt_json
            .as_ref()
            .is_some_and(|json| json.len() > MAX_RECORD_BYTES)
    {
        return Err(sqlx::Error::Protocol("诊断摘要超出上限".into()));
    }
    let mut tx = pool.begin().await?;
    // 迟到的尝试不能把已经终结的请求重新写成进行中。
    sqlx::query("INSERT INTO request_diagnostics(request_id,started_at,finished_at,response_request_id,outcome,admin_outcome,summary_json,account_id,platform,entry_protocol,requested_model)
        VALUES($1,$2,NULLIF($3,''),NULLIF($4,''),$5,$5,$6,NULLIF($7,0),NULLIF($8,''),NULLIF($9,''),NULLIF($10,'')) ON CONFLICT(request_id) DO UPDATE SET
        finished_at=COALESCE(excluded.finished_at,request_diagnostics.finished_at),
        response_request_id=COALESCE(excluded.response_request_id,request_diagnostics.response_request_id),
        account_id=COALESCE(excluded.account_id,request_diagnostics.account_id),
        platform=COALESCE(request_diagnostics.platform,excluded.platform),entry_protocol=COALESCE(request_diagnostics.entry_protocol,excluded.entry_protocol),requested_model=COALESCE(request_diagnostics.requested_model,excluded.requested_model),
        outcome=CASE WHEN excluded.finished_at IS NOT NULL THEN excluded.outcome ELSE request_diagnostics.outcome END,
        admin_outcome=CASE WHEN excluded.finished_at IS NOT NULL THEN excluded.admin_outcome ELSE request_diagnostics.admin_outcome END,
        summary_json=CASE WHEN excluded.finished_at IS NOT NULL OR request_diagnostics.finished_at IS NULL THEN excluded.summary_json ELSE request_diagnostics.summary_json END")
        // SQLx Any 的空值使用 i32 编码；绑定类型固定，再用 NULLIF 还原未知值，避免 PG 缓存参数类型漂移。
        .bind(&request.request_id).bind(&request.started_at).bind(request.finished_at.as_deref().unwrap_or_default()).bind(request.response_request_id.as_deref().unwrap_or_default())
        .bind(&request.outcome).bind(json).bind(request.account_id.unwrap_or(0))
        .bind(request.context.as_ref().and_then(|c|c.platform.as_deref()).unwrap_or_default())
        .bind(request.context.as_ref().and_then(|c|c.entry_protocol.as_deref()).unwrap_or_default())
        .bind(request.context.as_ref().and_then(|c|c.requested_model.as_deref()).unwrap_or_default()).execute(&mut *tx).await?;
    if let Some(attempt) = &event.attempt {
        sqlx::query("INSERT INTO request_diagnostic_attempts(attempt_id,request_id,ordinal,account_id,started_at,upstream_request_id,summary_json,finished_at,platform,kernel_version,actual_model)
            VALUES($1,$2,$3,$4,$5,NULLIF($6,''),$7,NULLIF($8,''),NULLIF($9,''),NULLIF($10,''),NULLIF($11,'')) ON CONFLICT(attempt_id) DO UPDATE SET
            finished_at=COALESCE(excluded.finished_at,request_diagnostic_attempts.finished_at),
            platform=COALESCE(request_diagnostic_attempts.platform,excluded.platform),kernel_version=COALESCE(request_diagnostic_attempts.kernel_version,excluded.kernel_version),actual_model=COALESCE(request_diagnostic_attempts.actual_model,excluded.actual_model),
            upstream_request_id=COALESCE(excluded.upstream_request_id,request_diagnostic_attempts.upstream_request_id),
            summary_json=CASE WHEN excluded.finished_at IS NOT NULL OR request_diagnostic_attempts.finished_at IS NULL THEN excluded.summary_json ELSE request_diagnostic_attempts.summary_json END")
            .bind(&attempt.attempt_id).bind(&attempt.request_id).bind(i64::from(attempt.ordinal)).bind(attempt.account_id)
            .bind(&attempt.started_at).bind(attempt.upstream_request_id.as_deref().unwrap_or_default()).bind(attempt_json.unwrap_or_default()).bind(attempt.finished_at.as_deref().unwrap_or_default())
            .bind(attempt.context.as_ref().and_then(|c|c.platform.as_deref()).unwrap_or_default())
            .bind(attempt.context.as_ref().and_then(|c|c.kernel_version.as_deref()).unwrap_or_default())
            .bind(attempt.context.as_ref().and_then(|c|c.submitted_model.as_deref()).unwrap_or_default())
            .execute(&mut *tx).await?;
    }
    if request.outcome == "incomplete"
        || event
            .attempt
            .as_ref()
            .is_some_and(|attempt| attempt.outcome == "incomplete")
    {
        sync_admin_outcome(&mut tx, &request.request_id).await?;
    }
    tx.commit().await
}

async fn sync_admin_outcome(
    connection: &mut sqlx::AnyConnection,
    request_id: &str,
) -> Result<(), sqlx::Error> {
    let row = sqlx::query(
        "SELECT r.outcome,COALESCE(r.platform,'') AS platform,COALESCE(r.finished_at,'') AS finished_at,
                r.summary_json,r.admin_outcome,
                COALESCE(d.ordinal,0) AS last_ordinal,COALESCE(d.finished_at,'') AS last_finished_at,
                COALESCE(d.summary_json,'') AS last_attempt
         FROM request_diagnostics r LEFT JOIN request_diagnostic_attempts d ON d.attempt_id=(
             SELECT latest.attempt_id FROM request_diagnostic_attempts latest
             WHERE latest.request_id=r.request_id ORDER BY latest.ordinal DESC,latest.attempt_id DESC LIMIT 1)
         WHERE r.request_id=$1",
    )
    .bind(request_id)
    .fetch_optional(&mut *connection)
    .await?;
    let Some(row) = row else {
        return Ok(());
    };
    let outcome: String = row.try_get("outcome")?;
    let platform: String = row.try_get("platform")?;
    let finished_at: String = row.try_get("finished_at")?;
    let root_json: String = row.try_get("summary_json")?;
    let current: String = row.try_get("admin_outcome")?;
    let last_ordinal: i64 = row.try_get("last_ordinal")?;
    let last_finished_at: String = row.try_get("last_finished_at")?;
    let last_attempt: String = row.try_get("last_attempt")?;
    let resolved = resolve_admin_outcome(
        &outcome,
        (!platform.is_empty()).then_some(platform.as_str()),
        (!finished_at.is_empty()).then_some(finished_at.as_str()),
        &root_json,
        (!last_attempt.is_empty()).then_some((
            last_ordinal,
            (!last_finished_at.is_empty()).then_some(last_finished_at.as_str()),
            last_attempt.as_str(),
        )),
    );
    if resolved != current {
        sqlx::query("UPDATE request_diagnostics SET admin_outcome=$1 WHERE request_id=$2")
            .bind(resolved)
            .bind(request_id)
            .execute(&mut *connection)
            .await?;
    }
    Ok(())
}

fn retention_cutoff(now: DateTime<Utc>) -> String {
    (now - ChronoDuration::days(7)).to_rfc3339_opts(SecondsFormat::Millis, true)
}

fn usage_count(row: &AnyRow, key: &str) -> Result<Option<u64>, AppError> {
    // 空聚合用空字符串跨过 SQLx Any 的 SQLite NULL 类型边界，真实零仍有值。
    let value: &str = row.try_get(key)?;
    if value.is_empty() {
        return Ok(None);
    }
    value
        .parse()
        .map(Some)
        .map_err(|_| AppError::Internal("反重力用量统计数值超出范围".into()))
}

fn active_ids(active: &Mutex<HashSet<String>>) -> Vec<String> {
    active
        .lock()
        .unwrap_or_else(|error| error.into_inner())
        .iter()
        .cloned()
        .collect()
}

async fn expired_active_ids(
    pool: &AnyPool,
    cutoff: &str,
    active: &Mutex<HashSet<String>>,
) -> Result<Vec<String>, sqlx::Error> {
    let ids = active_ids(active);
    if ids.is_empty() {
        return Ok(Vec::new());
    }
    let mut expired = Vec::new();
    for chunk in ids.chunks(500) {
        let placeholders = (2..=chunk.len() + 1)
            .map(|index| format!("${index}"))
            .collect::<Vec<_>>()
            .join(",");
        let sql = format!(
            "SELECT request_id FROM request_diagnostics WHERE started_at < $1 AND request_id IN ({placeholders})"
        );
        let mut query = sqlx::query_scalar::<_, String>(&sql).bind(cutoff);
        for id in chunk {
            query = query.bind(id);
        }
        expired.extend(query.fetch_all(pool).await?);
    }
    Ok(expired)
}

async fn prune(
    pool: &AnyPool,
    now: DateTime<Utc>,
    active: &Mutex<HashSet<String>>,
) -> Result<(), sqlx::Error> {
    let cutoff = retention_cutoff(now);
    let protected = expired_active_ids(pool, &cutoff, active).await?;
    let mut tx = pool.begin().await?;
    if protected.is_empty() {
        sqlx::query("DELETE FROM request_diagnostic_attempts WHERE request_id IN (SELECT request_id FROM request_diagnostics WHERE started_at < $1)")
            .bind(&cutoff)
            .execute(&mut *tx)
            .await?;
        sqlx::query("DELETE FROM request_diagnostics WHERE started_at < $1")
            .bind(&cutoff)
            .execute(&mut *tx)
            .await?;
    } else {
        let placeholders = (2..=protected.len() + 1)
            .map(|index| format!("${index}"))
            .collect::<Vec<_>>()
            .join(",");
        let attempts_sql = format!(
            "DELETE FROM request_diagnostic_attempts WHERE request_id IN (SELECT request_id FROM request_diagnostics WHERE started_at < $1 AND request_id NOT IN ({placeholders}))"
        );
        let mut q1 = sqlx::query(&attempts_sql).bind(&cutoff);
        for id in &protected {
            q1 = q1.bind(id);
        }
        q1.execute(&mut *tx).await?;
        let roots_sql = format!(
            "DELETE FROM request_diagnostics WHERE started_at < $1 AND request_id NOT IN ({placeholders})"
        );
        let mut q2 = sqlx::query(&roots_sql).bind(&cutoff);
        for id in &protected {
            q2 = q2.bind(id);
        }
        q2.execute(&mut *tx).await?;
    }
    tx.commit().await
}

#[cfg(test)]
mod tests {
    use super::{
        DiagnosticEvent, DiagnosticsStore, QUEUE_CAPACITY, prune, update_attempt_fact, write_event,
    };
    use crate::error::AppError;
    use crate::model::request_diagnostics::{
        AgyTuiDiagnostic, AttemptDiagnostic, DiagnosticContext, DiagnosticParameters,
        DiagnosticQuery, DiagnosticSessions, DiagnosticTokens, ExecutionLocation,
        GeminiDiagnosticUsage, RequestDiagnostic, ToolTurnDiagnostic,
    };
    use crate::store::db::migrate;
    use chrono::{DateTime, Duration as ChronoDuration, SecondsFormat, Utc};
    use sqlx::any::AnyPoolOptions;
    use std::sync::atomic::Ordering;
    use uuid::Uuid;

    fn request(at: DateTime<Utc>) -> RequestDiagnostic {
        let request_id = Uuid::new_v4().to_string();
        RequestDiagnostic {
            context: None,
            native_rejection: None,
            original_session_id: None,
            derived_session_id: None,
            last_attempt: None,
            log_mode: None,
            request_id: request_id.clone(),
            started_at: at.to_rfc3339_opts(SecondsFormat::Millis, true),
            finished_at: Some(at.to_rfc3339_opts(SecondsFormat::Millis, true)),
            status_code: Some(200),
            account_id: Some(7),
            account_name: None,
            account_email: None,
            response_request_id: Some(request_id),
            outcome: "success".into(),
            error_stage: None,
            attempt_count: 1,
        }
    }

    fn attempt(request: &RequestDiagnostic) -> AttemptDiagnostic {
        AttemptDiagnostic {
            context: None,
            execution_location: None,
            runtime: None,
            log_mode: None,
            capture_status: None,
            attempt_id: Uuid::new_v4().to_string(),
            request_id: request.request_id.clone(),
            ordinal: 1,
            account_id: 7,
            account_name: None,
            account_email: None,
            profile_version: "2.1.293".into(),
            profile_selection: "client_version".into(),
            parameters: DiagnosticParameters::default(),
            sessions: DiagnosticSessions::default(),
            started_at: request.started_at.clone(),
            finished_at: request.finished_at.clone(),
            ttft_ms: Some(10),
            first_output_ms: Some(15),
            duration_ms: Some(20),
            status_code: Some(200),
            upstream_request_id: Some("req_synthetic0".into()),
            response_model: None,
            response_message_hash: None,
            stop_reason: Some("end_turn".into()),
            tokens: DiagnosticTokens::default(),
            partial: false,
            outcome: "success".into(),
            error_stage: None,
            error_type: None,
            retry_reason: None,
        }
    }

    async fn storage_contract(dsn: &str) {
        sqlx::any::install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(2)
            .connect(dsn)
            .await
            .unwrap();
        migrate(
            &pool,
            if dsn.starts_with("sqlite:") {
                "sqlite"
            } else {
                "postgres"
            },
        )
        .await
        .unwrap();
        DiagnosticsStore::migrate(&pool).await.unwrap();
        // 用未来一天作为裁剪参考，使后台真实时钟不会影响精确边界断言。
        let now = Utc::now() + ChronoDuration::days(1);
        let old = request(now - ChronoDuration::days(7) - ChronoDuration::seconds(1));
        let mut boundary = request(now - ChronoDuration::days(7));
        boundary.account_id = None;
        boundary.attempt_count = 0;
        let mut current = request(now);
        current.original_session_id = Some("synthetic-original-session".into());
        let attempted = attempt(&current);
        let event = DiagnosticEvent {
            request: current.clone(),
            attempt: Some(attempted.clone()),
        };
        // 真实入口先写全部可空字段为空的开始记录，再在同连接的缓存语句中写终态。
        let mut started = boundary.clone();
        started.finished_at = None;
        started.response_request_id = None;
        started.outcome = "in_progress".into();
        let mut started_attempt = attempted.clone();
        started_attempt.finished_at = None;
        started_attempt.upstream_request_id = None;
        started_attempt.outcome = "in_progress".into();
        started_attempt.partial = true;
        write_event(
            &pool,
            &DiagnosticEvent {
                request: started,
                attempt: None,
            },
        )
        .await
        .unwrap();
        let mut started_current = current.clone();
        started_current.finished_at = None;
        started_current.response_request_id = None;
        started_current.outcome = "in_progress".into();
        write_event(
            &pool,
            &DiagnosticEvent {
                request: started_current,
                attempt: Some(started_attempt),
            },
        )
        .await
        .unwrap();
        write_event(
            &pool,
            &DiagnosticEvent {
                request: old.clone(),
                attempt: Some(attempt(&old)),
            },
        )
        .await
        .unwrap();
        write_event(
            &pool,
            &DiagnosticEvent {
                request: boundary.clone(),
                attempt: None,
            },
        )
        .await
        .unwrap();
        write_event(&pool, &event).await.unwrap();
        write_event(&pool, &event).await.unwrap();
        let mut late = current.clone();
        late.finished_at = None;
        late.outcome = "in_progress".into();
        write_event(
            &pool,
            &DiagnosticEvent {
                request: late,
                attempt: None,
            },
        )
        .await
        .unwrap();
        prune(&pool, now, &Default::default()).await.unwrap();
        let store = DiagnosticsStore::new(pool.clone());
        store.flush().await.unwrap();
        let by_id = store
            .list(DiagnosticQuery {
                correlation_id: Some("req_synthetic0".into()),
                ..Default::default()
            })
            .await
            .unwrap();
        assert_eq!(by_id.total, 1);
        assert_eq!(by_id.items[0].request_id, current.request_id);
        assert_eq!(by_id.items[0].outcome, "success");
        assert_eq!(
            store
                .list(DiagnosticQuery {
                    account_id: Some(7),
                    ..Default::default()
                })
                .await
                .unwrap()
                .total,
            1
        );
        assert_eq!(
            store
                .list(DiagnosticQuery {
                    since: Some(boundary.started_at.clone()),
                    ..Default::default()
                })
                .await
                .unwrap()
                .total,
            2
        );
        let page = store
            .list(DiagnosticQuery {
                page: Some(2),
                page_size: Some(1),
                ..Default::default()
            })
            .await
            .unwrap();
        assert_eq!(page.total, 2);
        assert_eq!(page.items[0].request_id, boundary.request_id);
        assert!(matches!(
            store.detail(&old.request_id).await,
            Err(AppError::NotFound)
        ));
        for query in [
            DiagnosticQuery {
                page: Some(0),
                ..Default::default()
            },
            DiagnosticQuery {
                page_size: Some(201),
                ..Default::default()
            },
            DiagnosticQuery {
                since: Some("错误时间".into()),
                ..Default::default()
            },
            DiagnosticQuery {
                outcome: Some("未知结果".into()),
                ..Default::default()
            },
        ] {
            assert!(matches!(
                store.list(query).await,
                Err(AppError::BadRequest(_))
            ));
        }
        drop(store);
        pool.close().await;
        let reader = AnyPoolOptions::new()
            .max_connections(1)
            .connect(dsn)
            .await
            .unwrap();
        let reopened = DiagnosticsStore::new(reader.clone());
        let detail = reopened.detail(&current.request_id).await.unwrap();
        assert_eq!(
            detail.request.original_session_id,
            current.original_session_id
        );
        assert_eq!(detail.attempts.len(), 1);
        assert_eq!(detail.attempts[0].attempt_id, attempted.attempt_id);
        assert!(detail.request.account_name.is_none());
        assert!(detail.attempts[0].account_email.is_none());

        // 名称邮箱只在读取时关联；同一根请求的各次重试保留各自实际账号。
        for (id, name, email) in [
            (7_i64, "演示账号甲", "first@example.test"),
            (8, "演示账号乙", "second@example.test"),
        ] {
            sqlx::query("INSERT INTO accounts(id,name,email,token,device_id) VALUES($1,$2,$3,'synthetic-private-account-token','synthetic-device')")
                .bind(id).bind(name).bind(email).execute(&reader).await.unwrap();
        }
        let mut retried = current.clone();
        retried.account_id = Some(8);
        retried.attempt_count = 2;
        let mut second = attempt(&retried);
        second.account_id = 8;
        second.ordinal = 2;
        write_event(
            &reader,
            &DiagnosticEvent {
                request: retried,
                attempt: Some(second),
            },
        )
        .await
        .unwrap();
        let detail = reopened.detail(&current.request_id).await.unwrap();
        assert_eq!(detail.request.account_name.as_deref(), Some("演示账号乙"));
        assert_eq!(
            detail.request.account_email.as_deref(),
            Some("second@example.test")
        );
        assert_eq!(
            detail.attempts[0].account_name.as_deref(),
            Some("演示账号甲")
        );
        assert_eq!(
            detail.attempts[0].account_email.as_deref(),
            Some("first@example.test")
        );
        assert_eq!(detail.attempts[1].account_name, detail.request.account_name);
        assert!(
            !serde_json::to_string(&detail)
                .unwrap()
                .contains("synthetic-private-account-token")
        );
        let page = reopened
            .list(DiagnosticQuery {
                account_id: Some(7),
                ..Default::default()
            })
            .await
            .unwrap();
        assert_eq!(page.total, 1);
        assert_eq!(page.items[0].account_id, Some(8));
        assert_eq!(
            page.items[0].original_session_id,
            current.original_session_id
        );
        assert_eq!(page.items[0].account_name, detail.request.account_name);
        assert_eq!(page.counts.all, 1);
        assert_eq!(page.counts.errors, 0);
        assert_eq!(page.items[0].last_attempt.as_ref().unwrap().ordinal, 2);
        let errors = reopened
            .list(DiagnosticQuery {
                account_id: Some(7),
                outcome: Some("errors".into()),
                ..Default::default()
            })
            .await
            .unwrap();
        assert_eq!(errors.total, 0);
        // 快捷计数保留账号条件，并独立于当前结果筛选。
        assert_eq!(errors.counts.all, 1);
        assert_eq!(errors.counts.errors, 0);
        let mut failed = current.clone();
        failed.request_id = uuid::Uuid::new_v4().to_string();
        failed.account_id = Some(7);
        failed.outcome = "transport_error".into();
        let failed_id = failed.request_id.clone();
        write_event(
            &reader,
            &DiagnosticEvent {
                request: failed,
                attempt: None,
            },
        )
        .await
        .unwrap();
        let errors = reopened
            .list(DiagnosticQuery {
                account_id: Some(7),
                outcome: Some("errors".into()),
                ..Default::default()
            })
            .await
            .unwrap();
        assert_eq!(errors.total, 1);
        assert_eq!(errors.counts.all, 2);
        assert_eq!(errors.counts.errors, 1);
        assert_eq!(errors.items[0].request_id, failed_id);
        sqlx::query("DELETE FROM request_diagnostics WHERE request_id=$1")
            .bind(failed_id)
            .execute(&reader)
            .await
            .unwrap();

        sqlx::query("UPDATE accounts SET name=$1,email='' WHERE id=$2")
            .bind("已改名账号")
            .bind(8_i64)
            .execute(&reader)
            .await
            .unwrap();
        sqlx::query("UPDATE accounts SET name='' WHERE id=$1")
            .bind(7_i64)
            .execute(&reader)
            .await
            .unwrap();
        let renamed = reopened.detail(&current.request_id).await.unwrap();
        assert_eq!(renamed.request.account_name.as_deref(), Some("已改名账号"));
        assert!(renamed.request.account_email.is_none());
        assert!(renamed.attempts[0].account_name.is_none());
        assert_eq!(
            renamed.attempts[0].account_email.as_deref(),
            Some("first@example.test")
        );
        let raw: String =
            sqlx::query_scalar("SELECT summary_json FROM request_diagnostics WHERE request_id=$1")
                .bind(&current.request_id)
                .fetch_one(&reader)
                .await
                .unwrap();
        assert!(
            !raw.contains("account_name")
                && !raw.contains("account_email")
                && !raw.contains("@example.test")
        );
        let raw_attempts: Vec<String> = sqlx::query_scalar(
            "SELECT summary_json FROM request_diagnostic_attempts WHERE request_id=$1",
        )
        .bind(&current.request_id)
        .fetch_all(&reader)
        .await
        .unwrap();
        assert!(
            raw_attempts
                .iter()
                .all(|raw| !raw.contains("account_email") && !raw.contains("@example.test"))
        );

        sqlx::query("DELETE FROM accounts WHERE id=$1 OR id=$2")
            .bind(7_i64)
            .bind(8_i64)
            .execute(&reader)
            .await
            .unwrap();
        let deleted = reopened.detail(&current.request_id).await.unwrap();
        assert_eq!(deleted.request.account_id, Some(8));
        assert!(deleted.request.account_name.is_none() && deleted.request.account_email.is_none());
        assert_eq!(deleted.attempts.len(), 2);
        assert!(
            deleted
                .attempts
                .iter()
                .all(|item| item.account_name.is_none() && item.account_email.is_none())
        );
        let unknown = reopened.detail(&boundary.request_id).await.unwrap();
        let mut agy = request(Utc::now());
        agy.context = Some(DiagnosticContext {
            platform: Some("antigravity".into()),
            entry_protocol: Some("gemini".into()),
            requested_model: Some("claude-synthetic".into()),
            ..Default::default()
        });
        let mut sent = attempt(&agy);
        sent.context = Some(DiagnosticContext {
            platform: Some("antigravity".into()),
            kernel: Some("agy_tui".into()),
            kernel_version: Some("1.5.20".into()),
            submitted_model: Some("MODEL_SYNTHETIC".into()),
            tool_turn: Some(ToolTurnDiagnostic {
                state: "waiting".into(),
                observed_at: agy.started_at.clone(),
                ..Default::default()
            }),
            ..Default::default()
        });
        write_event(
            &reader,
            &DiagnosticEvent {
                request: agy.clone(),
                attempt: Some(sent.clone()),
            },
        )
        .await
        .unwrap();
        let filtered = reopened
            .list(DiagnosticQuery {
                platform: Some("antigravity".into()),
                entry_protocol: Some("gemini".into()),
                kernel_version: Some("1.5.20".into()),
                requested_model: Some("claude-synthetic".into()),
                actual_model: Some("MODEL_SYNTHETIC".into()),
                ..Default::default()
            })
            .await
            .unwrap();
        assert_eq!(filtered.total, 1);
        assert_eq!(filtered.counts.all, 1);
        assert_eq!(filtered.items[0].request_id, agy.request_id);
        let hidden = reopened
            .list(DiagnosticQuery {
                platform: Some("antigravity".into()),
                actual_model: Some("wrong-model".into()),
                ..Default::default()
            })
            .await
            .unwrap();
        assert_eq!(hidden.total, 0);
        let turn = ToolTurnDiagnostic {
            state: "completed".into(),
            observed_at: agy.finished_at.clone().unwrap(),
            ..Default::default()
        };
        update_attempt_fact(&reader, &sent.attempt_id, 7, Some(&turn), None, None, None)
            .await
            .unwrap();
        update_attempt_fact(
            &reader,
            &sent.attempt_id,
            7,
            None,
            Some("saved"),
            None,
            None,
        )
        .await
        .unwrap();
        update_attempt_fact(
            &reader,
            &sent.attempt_id,
            7,
            None,
            None,
            Some(("completed", &turn.observed_at, false)),
            None,
        )
        .await
        .unwrap();
        update_attempt_fact(
            &reader,
            &sent.attempt_id,
            7,
            None,
            None,
            Some(("error", &turn.observed_at, false)),
            None,
        )
        .await
        .unwrap();
        let late = ToolTurnDiagnostic {
            state: "waiting".into(),
            ..turn.clone()
        };
        update_attempt_fact(&reader, &sent.attempt_id, 7, Some(&late), None, None, None)
            .await
            .unwrap();
        let diagnostic = AgyTuiDiagnostic {
            prompt_written_ms: Some(0),
            cli_input_ms: Some(23),
            error_code: Some("provider_rate_limit".into()),
            provider_http_status: Some(429),
            ..Default::default()
        };
        reopened.agy_tui_diagnostic(&sent.attempt_id, 8, diagnostic.clone());
        reopened.flush().await.unwrap();
        let original = reopened.detail(&agy.request_id).await.unwrap();
        assert!(
            original.attempts[0]
                .context
                .as_ref()
                .unwrap()
                .agy_tui_diagnostic
                .is_none()
        );
        reopened.agy_tui_diagnostic(&sent.attempt_id, 7, diagnostic.clone());
        reopened.agy_tui_diagnostic(
            &sent.attempt_id,
            7,
            AgyTuiDiagnostic {
                cli_input_ms: Some(24),
                ..Default::default()
            },
        );
        reopened.flush().await.unwrap();
        let finalized = reopened.detail(&agy.request_id).await.unwrap();
        let context = finalized.attempts[0].context.as_ref().unwrap();
        assert_eq!(context.agy_tui_diagnostic.as_ref(), Some(&diagnostic));
        assert_eq!(finalized.request.finished_at, agy.finished_at);
        assert_eq!(finalized.request.outcome, "success");
        assert_eq!(finalized.request.attempt_count, 1);
        assert_eq!(
            finalized.attempts[0]
                .context
                .as_ref()
                .unwrap()
                .control_state
                .as_deref(),
            Some("completed")
        );
        assert_eq!(
            finalized.attempts[0]
                .context
                .as_ref()
                .unwrap()
                .control_observed_at
                .as_deref(),
            Some(turn.observed_at.as_str())
        );
        assert_eq!(
            finalized.attempts[0]
                .context
                .as_ref()
                .unwrap()
                .tool_turn
                .as_ref()
                .unwrap()
                .state,
            "completed"
        );
        assert_eq!(finalized.attempts[0].duration_ms, sent.duration_ms);
        assert_eq!(
            finalized.attempts[0].capture_status.as_deref(),
            Some("saved")
        );
        assert!(unknown.request.original_session_id.is_none());
        assert!(unknown.request.account_id.is_none() && unknown.request.account_name.is_none());
        agy_usage_contract(&reopened, &reader, now).await;
        tui_outcome_contract(&reopened, &reader, now).await;
        drop(reopened);
        reader.close().await;
    }

    /// 核对两种数据库上的旧摘要、明确的新回执、拒绝条件及分页前分类。
    /// @param store 管理读取入口。@param pool 临时库。@param now 测试时间。@return 无。
    async fn tui_outcome_contract(
        store: &DiagnosticsStore,
        pool: &sqlx::AnyPool,
        now: DateTime<Utc>,
    ) {
        let mut completed_ids = Vec::new();
        let cases = [
            "历史正文",
            "历史续轮",
            "已交付工具",
            "新版双回执",
            "新版未核验",
            "旧版无完成事件",
            "旧版只有先行文本",
            "只有用量",
            "缺收口",
            "缺观察时间",
            "模型错误帧",
            "控制错误",
            "失败状态码",
            "客户端断流",
            "工具等待",
            "非末次尝试",
            "较新尝试丢失",
            "旧版环境串线",
            "旧版代次错配",
            "非TUI内核",
        ];
        for (index, case) in cases.iter().enumerate() {
            let mut root = request(now + ChronoDuration::milliseconds(index as i64));
            root.account_id = Some(40404);
            root.context = Some(DiagnosticContext {
                platform: Some("antigravity".into()),
                ..Default::default()
            });
            root.outcome = "incomplete".into();
            root.error_stage = Some("native_control".into());
            let mut last = attempt(&root);
            last.account_id = 40404;
            last.outcome = root.outcome.clone();
            last.error_stage = root.error_stage.clone();
            last.stop_reason = None;
            last.partial = true;
            last.first_output_ms = Some(8780);
            last.tokens.output_tokens = Some(641);
            let environment = Uuid::new_v4();
            last.execution_location = Some(ExecutionLocation {
                node_key: "local".into(),
                environment_id: environment.simple().to_string(),
                generation: 3,
                assignment_revision: None,
            });
            let mut ctx = DiagnosticContext {
                platform: Some("antigravity".into()),
                kernel: Some("agy_tui".into()),
                kernel_version: Some("1.5.20".into()),
                agy_protocol_version: Some(2),
                environment_id: Some(environment.to_string()),
                environment_generation: Some(3),
                submitted_model: Some("synthetic".into()),
                control_state: Some("completed".into()),
                control_observed_at: root.finished_at.clone(),
                usage: Some(GeminiDiagnosticUsage {
                    source: "gemini_usage_metadata".into(),
                    ..Default::default()
                }),
                ..Default::default()
            };
            match *case {
                "历史正文" => {}
                "历史续轮" | "已交付工具" | "工具等待" => {
                    let state = match *case {
                        "历史续轮" => "continuation",
                        "已交付工具" => "completed",
                        _ => "waiting",
                    };
                    ctx.tool_turn = Some(ToolTurnDiagnostic {
                        state: state.into(),
                        ..Default::default()
                    });
                }
                "新版双回执" => {
                    ctx.tui_completed_without_stop = Some(true);
                    ctx.usage = None;
                }
                "新版未核验" => ctx.tui_completed_without_stop = Some(false),
                "旧版无完成事件" => ctx.submitted_model = None,
                "旧版只有先行文本" => ctx.usage = None,
                "只有用量" => last.first_output_ms = None,
                "缺收口" => ctx.control_state = None,
                "缺观察时间" => ctx.control_observed_at = None,
                "模型错误帧" => last.error_type = Some("gemini_source_error".into()),
                "控制错误" => ctx.control_error_detail = Some("unexpected_eof".into()),
                "失败状态码" => last.status_code = Some(400),
                "客户端断流" => root.outcome = "cancelled".into(),
                "非末次尝试" => {
                    root.attempt_count = 2;
                    let mut earlier = last.clone();
                    earlier.context = Some(ctx.clone());
                    write_event(
                        pool,
                        &DiagnosticEvent {
                            request: root.clone(),
                            attempt: Some(earlier),
                        },
                    )
                    .await
                    .unwrap();
                    last.attempt_id = Uuid::new_v4().to_string();
                    last.ordinal = 2;
                    ctx.control_state = Some("error".into());
                }
                "较新尝试丢失" => root.attempt_count = 2,
                "旧版环境串线" => ctx.environment_id = Some(Uuid::new_v4().to_string()),
                "旧版代次错配" => ctx.environment_generation = Some(4),
                "非TUI内核" => ctx.kernel = Some("agy".into()),
                _ => unreachable!(),
            }
            last.context = Some(ctx);
            write_event(
                pool,
                &DiagnosticEvent {
                    request: root.clone(),
                    attempt: Some(last.clone()),
                },
            )
            .await
            .unwrap();
            let detail = store.detail(&root.request_id).await.unwrap();
            let projected = detail.attempts.last().unwrap();
            let complete = matches!(*case, "历史正文" | "历史续轮" | "已交付工具" | "新版双回执");
            if complete {
                completed_ids.push(root.request_id.clone());
                assert_eq!(detail.request.outcome, "completed", "{case}");
                assert_eq!(projected.outcome, "completed", "{case}");
                assert!(detail.request.error_stage.is_none() && projected.error_stage.is_none());
                assert_eq!(projected.tokens.output_tokens, Some(641));
                assert!(projected.stop_reason.is_none() && projected.partial);
                let raw: String = sqlx::query_scalar(
                    "SELECT summary_json FROM request_diagnostic_attempts WHERE attempt_id=$1",
                )
                .bind(&last.attempt_id)
                .fetch_one(pool)
                .await
                .unwrap();
                assert_eq!(raw, serde_json::to_string(&last).unwrap());
                let raw: String = sqlx::query_scalar(
                    "SELECT summary_json FROM request_diagnostics WHERE request_id=$1",
                )
                .bind(&root.request_id)
                .fetch_one(pool)
                .await
                .unwrap();
                assert_eq!(raw, serde_json::to_string(&root).unwrap());
            } else {
                assert_eq!(detail.request.outcome, root.outcome, "{case}");
                assert!(
                    detail
                        .attempts
                        .iter()
                        .all(|item| item.outcome == "incomplete"),
                    "{case}"
                );
            }
        }
        let filter = |outcome: &str, page| DiagnosticQuery {
            account_id: Some(40404),
            outcome: Some(outcome.into()),
            page: Some(page),
            page_size: Some(1),
            ..Default::default()
        };
        let errors = cases.len() - completed_ids.len() - 1; // 下游取消单列，不计入异常。
        for (index, id) in completed_ids.iter().rev().enumerate() {
            let page = store
                .list(filter("completed", index as u32 + 1))
                .await
                .unwrap();
            assert_eq!(page.total, completed_ids.len() as i64);
            assert_eq!(page.counts.all, cases.len() as i64);
            assert_eq!(page.counts.errors, errors as i64);
            assert_eq!(&page.items[0].request_id, id);
            assert_eq!(page.items[0].outcome, "completed");
            assert_eq!(
                page.items[0].last_attempt.as_ref().unwrap().outcome,
                "completed"
            );
        }
        for outcome in ["incomplete", "errors"] {
            let page = store.list(filter(outcome, 1)).await.unwrap();
            assert_eq!(page.total, errors as i64);
            assert_eq!(page.items[0].outcome, "incomplete");
        }
    }

    async fn agy_usage_contract(
        store: &DiagnosticsStore,
        pool: &sqlx::AnyPool,
        now: DateTime<Utc>,
    ) {
        let agy_request = |at| {
            let mut root = request(at);
            root.context = Some(DiagnosticContext {
                platform: Some("antigravity".into()),
                entry_protocol: Some("gemini".into()),
                ..Default::default()
            });
            root
        };
        let recent = agy_request(now - ChronoDuration::hours(5));
        let older = agy_request(now - ChronoDuration::days(7));
        let future = agy_request(now);
        let empty = agy_request(now - ChronoDuration::hours(1));
        for (root, account_id, total) in [
            (&recent, 71, Some(3_000_000_000)),
            (&recent, 71, None),
            (&recent, 72, Some(0)),
            (&older, 71, Some(11)),
            (&older, 74, Some(20)),
            (&recent, 75, None),
            (&future, 71, Some(500)),
        ] {
            let mut a = attempt(root);
            a.account_id = account_id;
            a.context = Some(DiagnosticContext {
                platform: Some("antigravity".into()),
                usage: Some(GeminiDiagnosticUsage {
                    source: "gemini_usage_metadata".into(),
                    total_tokens: total,
                    thoughts_tokens: Some(700),
                    complete: total.is_some(),
                    ..Default::default()
                }),
                ..Default::default()
            });
            let event = DiagnosticEvent {
                request: root.clone(),
                attempt: Some(a),
            };
            write_event(pool, &event).await.unwrap();
            write_event(pool, &event).await.unwrap();
        }
        write_event(
            pool,
            &DiagnosticEvent {
                request: empty,
                attempt: None,
            },
        )
        .await
        .unwrap();
        let stats = store
            .agy_request_usage(&[71, 72, 73, 74, 75], now)
            .await
            .unwrap();
        assert_eq!(stats[&71].five_hour.requests, 1);
        assert_eq!(stats[&71].five_hour.tokens, Some(3_000_000_000));
        assert_eq!(stats[&71].five_hour.partial_requests, 1);
        assert_eq!(stats[&71].seven_day.requests, 2);
        assert_eq!(stats[&71].seven_day.tokens, Some(3_000_000_011));
        assert_eq!(stats[&72].five_hour.requests, 1);
        assert_eq!(stats[&72].five_hour.tokens, Some(0));
        assert_eq!(stats[&73].seven_day.requests, 0);
        assert_eq!(stats[&73].seven_day.tokens, None);
        assert_eq!(stats[&74].five_hour.requests, 0);
        assert_eq!(stats[&74].five_hour.tokens, None);
        assert_eq!(stats[&74].seven_day.tokens, Some(20));
        assert_eq!(stats[&75].five_hour.requests, 1);
        assert_eq!(stats[&75].five_hour.partial_requests, 1);
        assert_eq!(stats[&75].five_hour.tokens, None);
        assert_eq!(stats[&75].seven_day.tokens, None);
    }

    /// 验证 SQLite 独立连接、重启、重复终结、查询和七天保留。
    #[tokio::test]
    async fn sqlite_diagnostics_storage_contract() {
        let path = std::env::temp_dir().join(format!("cc2api-diagnostics-{}.db", Uuid::new_v4()));
        storage_contract(&format!("sqlite:{}?mode=rwc", path.display())).await;
        let _ = std::fs::remove_file(path);
    }

    /// 真实许可保护在途请求，结束后隐藏并回收，重启遗留 unfinished 按时间处理。
    #[tokio::test]
    async fn retention_protects_live_requests_and_expires_stale_unfinished_records() {
        sqlx::any::install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        let store = DiagnosticsStore::new(pool.clone());
        store.flush().await.unwrap();
        let now = Utc::now();
        let mut live = request(now - ChronoDuration::days(8));
        live.finished_at = None;
        live.outcome = "in_progress".into();
        let stale = request(now - ChronoDuration::days(8));
        let guard = store.track_request(&live.request_id);
        for item in [&live, &stale] {
            write_event(
                &pool,
                &DiagnosticEvent {
                    request: item.clone(),
                    attempt: Some(attempt(item)),
                },
            )
            .await
            .unwrap();
        }
        assert_eq!(
            store.list(DiagnosticQuery::default()).await.unwrap().total,
            1
        );
        assert!(matches!(
            store.detail(&stale.request_id).await,
            Err(AppError::NotFound)
        ));
        prune(&pool, now, &store.active).await.unwrap();
        assert_eq!(
            store.detail(&live.request_id).await.unwrap().attempts.len(),
            1
        );
        drop(guard);
        assert!(matches!(
            store.detail(&live.request_id).await,
            Err(AppError::NotFound)
        ));
        prune(&pool, now, &store.active).await.unwrap();
        assert_eq!(
            sqlx::query_scalar::<_, i64>(
                "SELECT CAST(COUNT(*) AS BIGINT) FROM request_diagnostic_attempts"
            )
            .fetch_one(&pool)
            .await
            .unwrap(),
            0
        );
        drop(store);
        pool.close().await;
    }

    /// 在独立临时 PostgreSQL 上执行完全相同的存储契约。
    #[tokio::test]
    #[ignore = "须提供 CC2API_DIAGNOSTICS_TEST_POSTGRES_DSN 指向独立临时数据库"]
    async fn postgres_diagnostics_storage_contract() {
        let dsn = std::env::var("CC2API_DIAGNOSTICS_TEST_POSTGRES_DSN").unwrap();
        storage_contract(&dsn).await;
    }

    /// 队列饱和必须立即返回，并显式报告丢弃和数据库故障。
    #[tokio::test]
    async fn diagnostics_overload_and_write_failures_are_observable() {
        sqlx::any::install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        let store = DiagnosticsStore::new(pool.clone());
        let root = request(Utc::now());
        for _ in 0..QUEUE_CAPACITY + 5 {
            store.submit(DiagnosticEvent {
                request: root.clone(),
                attempt: None,
            });
        }
        assert!(store.dropped.load(Ordering::Relaxed) >= 5);
        store.flush().await.unwrap();
        let page = store.list(DiagnosticQuery::default()).await.unwrap();
        assert!(page.health.dropped_records >= 5);
        sqlx::query("DROP TABLE request_diagnostic_attempts")
            .execute(&pool)
            .await
            .unwrap();
        sqlx::query("DROP TABLE request_diagnostics")
            .execute(&pool)
            .await
            .unwrap();
        store.submit(DiagnosticEvent {
            request: root,
            attempt: None,
        });
        store.flush().await.unwrap();
        assert!(store.failures.load(Ordering::Relaxed) > 0);
        assert!(store.list(DiagnosticQuery::default()).await.is_err());
    }

    /// 异步补写 control_state 后，父表 admin_outcome 同步更新且保留原始 summary_json。
    #[tokio::test]
    async fn control_state_update_materializes_admin_outcome() {
        sqlx::any::install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        let store = DiagnosticsStore::new(pool.clone());
        let now = Utc::now();
        let mut root = request(now);
        root.account_id = Some(27);
        root.outcome = "incomplete".into();
        root.error_stage = Some("native_control".into());
        root.context = Some(DiagnosticContext {
            platform: Some("antigravity".into()),
            ..Default::default()
        });
        let mut att = attempt(&root);
        att.account_id = 27;
        att.outcome = "incomplete".into();
        att.error_stage = Some("native_control".into());
        att.stop_reason = None;
        att.partial = true;
        att.first_output_ms = Some(120);
        att.context = Some(DiagnosticContext {
            platform: Some("antigravity".into()),
            kernel: Some("agy_tui".into()),
            agy_protocol_version: Some(2),
            ..Default::default()
        });
        store.submit(DiagnosticEvent {
            request: root.clone(),
            attempt: Some(att.clone()),
        });
        store.flush().await.unwrap();

        let before = store.list(DiagnosticQuery::default()).await.unwrap();
        assert_eq!(before.counts.all, 1);
        assert_eq!(before.counts.errors, 1);
        assert_eq!(before.items[0].outcome, "incomplete");

        let observed = now.to_rfc3339_opts(SecondsFormat::Millis, true);
        store.control_state(&att.attempt_id, 27, "completed", &observed, true);
        store.flush().await.unwrap();

        let after = store
            .list(DiagnosticQuery {
                outcome: Some("completed".into()),
                ..Default::default()
            })
            .await
            .unwrap();
        assert_eq!(after.total, 1);
        assert_eq!(after.counts.all, 1);
        assert_eq!(after.counts.errors, 0);
        assert_eq!(after.items[0].outcome, "completed");
        assert_eq!(
            after.items[0].last_attempt.as_ref().unwrap().outcome,
            "completed"
        );
        let raw_root: String = sqlx::query_scalar(
            "SELECT summary_json FROM request_diagnostics WHERE request_id=$1",
        )
        .bind(&root.request_id)
        .fetch_one(&pool)
        .await
        .unwrap();
        assert_eq!(raw_root, serde_json::to_string(&root).unwrap());
    }
}
