//! V2 原生运行 ID 在工具生命周期内固定，池清理只回收已解除保护的成员。
use sqlx::{AnyConnection, AnyPool, FromRow, Row};
use std::time::Duration;
use uuid::Uuid;

use crate::error::AppError;
use crate::service::TUI_V2_RECEIPT_VERSION;
use crate::service::v3_scheduling::now_ms;
use crate::store::cache::{
    UpstreamSessionPoolAction, UpstreamSessionPoolResolve, UpstreamSessionPoolStatus,
    UpstreamSessionRefreshPolicy, stable_upstream_session_hash,
};

// 与原生 actor 的 _PARK_SECONDS 相同。工具的保护按已有回执有效期延长。
pub(crate) const ACTOR_PARK_MS: i64 = 300_000;

/// 已鉴权的真实会话及当前原轮。@param principal 主体。@param scope 发送器执行键。
/// @param real_session 入站原生 UUID。@param turn 当前登记原轮。@param bound 热进程已确定的上游 UUID。
pub(crate) struct PoolSession<'a> {
    pub principal: i64,
    pub scope: &'a str,
    pub real_session: &'a str,
    pub turn: Option<&'a str>,
    pub bound: Option<&'a str>,
}

struct Member {
    session_id: String,
    last_seen_ms: i64,
    protected: i64,
}

#[derive(FromRow)]
struct Binding {
    id: String,
    upstream_session_id: String,
}

async fn lock(connection: &mut AnyConnection, account: i64) -> Result<(), sqlx::Error> {
    // 先写后读，SQLite 不会因并发延迟事务升级而读取旧分配快照；PostgreSQL 锁住同一账号行。
    sqlx::query("INSERT INTO tui_upstream_pool_accounts(account_id,revision) VALUES($1,0) ON CONFLICT(account_id) DO NOTHING")
        .bind(account).execute(&mut *connection).await?;
    sqlx::query("UPDATE tui_upstream_pool_accounts SET revision=revision+1 WHERE account_id=$1")
        .bind(account)
        .execute(connection)
        .await?;
    Ok(())
}

// 事件查询与分配共用成员保护定义，等待中的回执和子代理跨 TTL 仍有效。
const MEMBER_ROWS: &str = "SELECT m.session_id,CAST(m.last_seen_ms AS TEXT) AS last_seen_ms,
         CAST(CASE WHEN EXISTS (
             SELECT 1 FROM tui_upstream_pool_bindings b
             WHERE b.account_id=m.account_id AND b.upstream_session_id=m.session_id
             AND (b.protected_until_ms>$2 OR EXISTS (
                 SELECT 1 FROM tui_upstream_pool_turns r JOIN tui_native_turns t ON t.id=r.turn_id
                 WHERE r.binding_id=b.id AND t.version=$3
                 AND (t.tools='' OR t.tools LIKE '!%' OR (r.protected_until_ms>$2
                     AND (t.tools NOT LIKE '#%' OR substr(t.tools,22,1)='A')))
             ))) THEN 1 ELSE 0 END AS BIGINT) AS protected
         FROM tui_upstream_pool_members m WHERE m.account_id=$1 ORDER BY m.last_seen_ms,m.session_id";

async fn members(
    connection: &mut AnyConnection,
    account: i64,
    now: i64,
) -> Result<Vec<Member>, sqlx::Error> {
    let rows = sqlx::query(MEMBER_ROWS)
        .bind(account)
        .bind(now)
        .bind(TUI_V2_RECEIPT_VERSION)
        .fetch_all(connection)
        .await?;
    // Any/SQLite 的 INTEGER 结果可能按 32 位解码。毫秒时间使用文本读取以保留完整精度。
    rows.into_iter()
        .map(|row| {
            Ok(Member {
                session_id: row.try_get("session_id")?,
                last_seen_ms: row
                    .try_get::<String, _>("last_seen_ms")?
                    .parse()
                    .map_err(|_| sqlx::Error::Protocol("V2 池时间戳无效".into()))?,
                protected: row.try_get("protected")?,
            })
        })
        .collect()
}

async fn clean(
    connection: &mut AnyConnection,
    account: i64,
    size: i32,
    ttl: Duration,
    now: i64,
) -> Result<Vec<Member>, sqlx::Error> {
    let cutoff = now.saturating_sub(ttl.as_millis().min(i64::MAX as u128) as i64);
    // 成员持续活跃时也要回收已经结束的真实聊天映射，防止长期运行的账号累积历史绑定。
    sqlx::query("DELETE FROM tui_upstream_pool_bindings WHERE account_id=$1 AND last_seen_ms<=$2 AND protected_until_ms<=$3
        AND NOT EXISTS (SELECT 1 FROM tui_upstream_pool_turns r JOIN tui_native_turns t ON t.id=r.turn_id
            WHERE r.binding_id=tui_upstream_pool_bindings.id AND t.version=$4
            AND (t.tools='' OR t.tools LIKE '!%' OR (r.protected_until_ms>$3
                AND (t.tools NOT LIKE '#%' OR substr(t.tools,22,1)='A'))))")
        .bind(account).bind(cutoff).bind(now).bind(TUI_V2_RECEIPT_VERSION).execute(&mut *connection).await?;
    let mut live = members(connection, account, now).await?;
    let mut remaining = live.len();
    let mut retained = Vec::new();
    for member in live.drain(..) {
        if member.protected == 0
            && (member.last_seen_ms <= cutoff || remaining > size.max(0) as usize)
        {
            sqlx::query(
                "DELETE FROM tui_upstream_pool_members WHERE account_id=$1 AND session_id=$2",
            )
            .bind(account)
            .bind(&member.session_id)
            .execute(&mut *connection)
            .await?;
            remaining -= 1;
        } else {
            retained.push(member);
        }
    }
    Ok(retained)
}

fn status(live: &[Member]) -> UpstreamSessionPoolStatus {
    UpstreamSessionPoolStatus {
        active_count: live.len() as i64,
        oldest_last_seen_ms: live.iter().map(|m| m.last_seen_ms).min(),
        newest_last_seen_ms: live.iter().map(|m| m.last_seen_ms).max(),
    }
}

fn resolved(
    real: &str,
    target: Option<String>,
    action: UpstreamSessionPoolAction,
    live: &[Member],
) -> UpstreamSessionPoolResolve {
    let state = status(live);
    UpstreamSessionPoolResolve {
        real_session_id: real.to_owned(),
        upstream_session_id: target,
        action,
        active_count: state.active_count,
        oldest_last_seen_ms: state.oldest_last_seen_ms,
        newest_last_seen_ms: state.newest_last_seen_ms,
    }
}

/// 分配并固定原生运行 ID。@param pool 账号数据库。@param account 账号。
/// @param session 已鉴权身份。@param size 容量，零表示关闭新分配。@param ttl 策略有效期。
/// @param policy 刷新策略。@return 实际绑定或关闭状态。
pub(crate) async fn resolve(
    pool: &AnyPool,
    account: i64,
    session: PoolSession<'_>,
    size: i32,
    ttl: Duration,
    policy: UpstreamSessionRefreshPolicy,
) -> Result<Option<UpstreamSessionPoolResolve>, AppError> {
    resolve_at(pool, account, session, size, ttl, policy, now_ms()).await
}

async fn resolve_at(
    pool: &AnyPool,
    account: i64,
    session: PoolSession<'_>,
    size: i32,
    ttl: Duration,
    policy: UpstreamSessionRefreshPolicy,
    now: i64,
) -> Result<Option<UpstreamSessionPoolResolve>, AppError> {
    if size <= 0 && session.bound.is_none() {
        // 关闭池的新普通会话不依赖池存储；固定原绑定继续走下方的保护排空事务。
        return Ok(None);
    }
    let mut tx = pool.begin().await?;
    lock(&mut tx, account).await?;
    // 热进程的已确认身份先保护再清理，状态查询与本次分配争用也不会改掉它。
    if let Some(bound) = session.bound {
        sqlx::query("UPDATE tui_upstream_pool_bindings SET protected_until_ms=CASE WHEN protected_until_ms>$1 THEN protected_until_ms ELSE $1 END WHERE account_id=$2 AND upstream_session_id=$3 AND principal_id=$4 AND scope=$5")
            .bind(now.saturating_add(ACTOR_PARK_MS)).bind(account).bind(bound)
            .bind(session.principal).bind(session.scope).execute(&mut *tx).await?;
    }
    let mut live = clean(&mut tx, account, size, ttl, now).await?;
    let old: Option<Binding> = sqlx::query_as(
        "SELECT id,upstream_session_id FROM tui_upstream_pool_bindings WHERE account_id=$1 AND principal_id=$2 AND scope=$3",
    ).bind(account).bind(session.principal).bind(session.scope).fetch_optional(&mut *tx).await?;
    let target = if let Some(bound) = session.bound {
        bound.to_owned()
    } else if let Some(binding) = &old {
        binding.upstream_session_id.clone()
    } else if live.iter().any(|m| m.session_id == session.real_session)
        || live.len() < size as usize
    {
        session.real_session.to_owned()
    } else {
        live.sort_by(|a, b| a.session_id.cmp(&b.session_id));
        live[stable_upstream_session_hash(session.real_session) as usize % live.len()]
            .session_id
            .clone()
    };
    let admitted = !live.iter().any(|m| m.session_id == target);
    if admitted {
        // 只有已核验的热绑定恢复可以超出缩容后的容量；新聊天始终复用现有成员。
        sqlx::query("INSERT INTO tui_upstream_pool_members(account_id,session_id,last_seen_ms) VALUES($1,$2,$3)
                     ON CONFLICT(account_id,session_id) DO NOTHING")
            .bind(account).bind(&target).bind(now).execute(&mut *tx).await?;
    }
    if session.real_session == target || policy == UpstreamSessionRefreshPolicy::MappedRequest {
        sqlx::query("UPDATE tui_upstream_pool_members SET last_seen_ms=$1 WHERE account_id=$2 AND session_id=$3")
            .bind(now).bind(account).bind(&target).execute(&mut *tx).await?;
    }
    let binding_id = old.map_or_else(|| Uuid::new_v4().to_string(), |b| b.id);
    sqlx::query("INSERT INTO tui_upstream_pool_bindings(id,account_id,principal_id,scope,real_session_id,upstream_session_id,last_seen_ms,protected_until_ms)
                VALUES($1,$2,$3,$4,$5,$6,$7,$8)
                ON CONFLICT(account_id,principal_id,scope) DO UPDATE SET upstream_session_id=$6,last_seen_ms=$7,protected_until_ms=CASE WHEN tui_upstream_pool_bindings.protected_until_ms>$8 THEN tui_upstream_pool_bindings.protected_until_ms ELSE $8 END")
        .bind(&binding_id).bind(account).bind(session.principal).bind(session.scope).bind(session.real_session)
        .bind(&target).bind(now).bind(now.saturating_add(ACTOR_PARK_MS)).execute(&mut *tx).await?;
    if let Some(turn) = session.turn {
        sqlx::query("INSERT INTO tui_upstream_pool_turns(turn_id,binding_id) VALUES($1,$2) ON CONFLICT(turn_id) DO UPDATE SET binding_id=$2")
            .bind(turn).bind(&binding_id).execute(&mut *tx).await?;
    }
    live = members(&mut tx, account, now).await?;
    tx.commit().await?;
    let action = if admitted {
        UpstreamSessionPoolAction::Admitted
    } else if target == session.real_session {
        UpstreamSessionPoolAction::OwnerHit
    } else {
        UpstreamSessionPoolAction::Mapped
    };
    Ok(Some(resolved(
        session.real_session,
        Some(target),
        action,
        &live,
    )))
}

/// 收回普通无池轮之前的事件映射。@param pool 账号数据库。@param account 账号。
/// @param principal 入口主体。@param real 真实会话。@param started_ms 新轮准备时刻。
/// @return 清理结果。
pub(crate) async fn retire_before_unpooled_turn(
    pool: &AnyPool,
    account: i64,
    principal: i64,
    real: &str,
    started_ms: i64,
) -> Result<(), sqlx::Error> {
    let previous: Option<i64> = sqlx::query_scalar(
        "SELECT CAST(1 AS BIGINT) FROM tui_upstream_pool_bindings
         WHERE account_id=$1 AND principal_id=$2 AND real_session_id=$3 AND last_seen_ms<$4 LIMIT 1",
    )
    .bind(account)
    .bind(principal)
    .bind(real)
    .bind(started_ms)
    .fetch_optional(pool)
    .await?;
    if previous.is_none() {
        // 从未入池的普通轮可在其他连接持写锁时完成响应。
        return Ok(());
    }
    let mut tx = pool.begin().await?;
    // 普通轮已经以自己的身份完成。并发重开的入池轮、仍在执行的轮次和有效回执继续保留。
    sqlx::query("DELETE FROM tui_upstream_pool_bindings
        WHERE account_id=$1 AND principal_id=$2 AND real_session_id=$3 AND last_seen_ms<$4
        AND NOT EXISTS (SELECT 1 FROM tui_upstream_pool_turns r JOIN tui_native_turns t ON t.id=r.turn_id
            WHERE r.binding_id=tui_upstream_pool_bindings.id AND t.version=$5
            AND (t.tools='' OR t.tools LIKE '!%' OR (r.protected_until_ms>$6
                AND (t.tools NOT LIKE '#%' OR substr(t.tools,22,1)='A'))))")
        .bind(account)
        .bind(principal)
        .bind(real)
        .bind(started_ms)
        .bind(TUI_V2_RECEIPT_VERSION)
        .bind(now_ms())
        .execute(&mut *tx)
        .await?;
    // 原工具继续保留绑定。比较原活动时间，旧网关回退期间更新的绑定也可恢复事件映射。
    sqlx::query(
        "UPDATE tui_upstream_pool_bindings SET telemetry_retired_before_ms=$4
         WHERE account_id=$1 AND principal_id=$2 AND real_session_id=$3
           AND last_seen_ms<$4 AND telemetry_retired_before_ms<$4",
    )
    .bind(account)
    .bind(principal)
    .bind(real)
    .bind(started_ms)
    .execute(&mut *tx)
    .await?;
    tx.commit().await?;
    Ok(())
}

/// 只读查询同一主体的有效事件映射。@param pool 数据库。@param account 账号。
/// @param principal 已鉴权入口主体。@param real 入站会话。@param ttl 策略有效期。
/// @return 仅返回仍有效且无歧义的上游会话。
pub(crate) async fn lookup(
    pool: &AnyPool,
    account: i64,
    principal: i64,
    real: &str,
    ttl: Duration,
) -> Result<Option<String>, AppError> {
    let now = now_ms();
    let cutoff = now.saturating_sub(ttl.as_millis().min(i64::MAX as u128) as i64);
    // 同一读快照判定身份和成员有效期，避免并发退场或重绑时拼接不同版本的读结果。
    let targets: Vec<(String, i64)> = sqlx::query_as(&format!(
        "WITH members AS ({MEMBER_ROWS})
         SELECT DISTINCT b.upstream_session_id,
           CAST(CASE WHEN b.last_seen_ms<b.telemetry_retired_before_ms THEN 1 ELSE 0 END AS BIGINT)
         FROM tui_upstream_pool_bindings b JOIN members m ON m.session_id=b.upstream_session_id
         WHERE b.account_id=$1 AND b.principal_id=$4 AND b.real_session_id=$5
           AND (m.protected<>0 OR CAST(m.last_seen_ms AS BIGINT)>$6)
         LIMIT 2",
    ))
    .bind(account)
    .bind(now)
    .bind(TUI_V2_RECEIPT_VERSION)
    .bind(principal)
    .bind(real)
    .bind(cutoff)
    .fetch_all(pool)
    .await?;
    Ok(match targets.as_slice() {
        [(target, 0)] => Some(target.clone()),
        _ => None,
    })
}

/// 清理并返回实际 V2 池状态。@param pool 数据库。@param account 账号。@param size 当前容量。
/// @param ttl 策略有效期。@return 包括受保护排空成员的状态。
pub(crate) async fn inspect(
    pool: &AnyPool,
    account: i64,
    size: i32,
    ttl: Duration,
) -> Result<UpstreamSessionPoolStatus, AppError> {
    let mut tx = pool.begin().await?;
    lock(&mut tx, account).await?;
    let live = clean(&mut tx, account, size, ttl, now_ms()).await?;
    tx.commit().await?;
    Ok(status(&live))
}

/// 在原轮收口事务中延长同一绑定的实际生命周期。@param connection 原轮事务。
/// @param turn 原轮 ID。@param open 该观察器认领的工具阶段。@param until 实际停车或回执到期时间。
/// @return 写入结果，迟到的旧阶段保持当前绑定。
pub(crate) async fn protect(
    connection: &mut AnyConnection,
    turn: &str,
    open: &str,
    until: i64,
) -> Result<(), sqlx::Error> {
    // 回执期限属于原轮，消费或撤销原轮后通过级联及终态查询即时解除；停车期限属于仍存活的 actor。
    let changed = sqlx::query("UPDATE tui_upstream_pool_turns SET protected_until_ms=$1 WHERE turn_id=$2
        AND EXISTS (SELECT 1 FROM tui_native_turns t WHERE t.id=$2 AND t.tools=$3 AND t.version=$4)")
        .bind(until).bind(turn).bind(open).bind(TUI_V2_RECEIPT_VERSION).execute(&mut *connection).await?;
    if changed.rows_affected() == 0 {
        return Ok(());
    }
    sqlx::query(
        "UPDATE tui_upstream_pool_bindings SET protected_until_ms=$1
                 WHERE id IN (SELECT binding_id FROM tui_upstream_pool_turns WHERE turn_id=$2)",
    )
    .bind(now_ms().saturating_add(ACTOR_PARK_MS))
    .bind(turn)
    .execute(connection)
    .await?;
    Ok(())
}

/// 原父轮结束后保留已有后台代理路由对应的池绑定。@param connection 原收口事务。
/// @param parent 原父轮。@param agent 已登记的代理路由行。@param until 原路由的到期时间。@return 关联结果。
pub(crate) async fn retain_agent(
    connection: &mut AnyConnection,
    parent: &str,
    agent: &str,
    until: i64,
) -> Result<(), sqlx::Error> {
    sqlx::query(
        "INSERT INTO tui_upstream_pool_turns(turn_id,binding_id,protected_until_ms)
        SELECT $1,r.binding_id,$2 FROM tui_upstream_pool_turns r
        WHERE r.turn_id=$3 AND EXISTS (SELECT 1 FROM tui_native_turns t WHERE t.id=$1)
        ON CONFLICT(turn_id) DO NOTHING",
    )
    .bind(agent)
    .bind(until)
    .bind(parent)
    .execute(connection)
    .await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::store::{tui_backend_schema, tui_pool_telemetry_schema, tui_session_pool_schema};
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use std::collections::BTreeSet;

    async fn database(url: &str) -> AnyPool {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect(url)
            .await
            .unwrap();
        sqlx::query("PRAGMA foreign_keys=ON")
            .execute(&pool)
            .await
            .unwrap();
        sqlx::query("CREATE TABLE IF NOT EXISTS accounts(id BIGINT PRIMARY KEY)")
            .execute(&pool)
            .await
            .unwrap();
        sqlx::query("INSERT INTO accounts VALUES(1) ON CONFLICT(id) DO NOTHING")
            .execute(&pool)
            .await
            .unwrap();
        let mut tx = pool.begin().await.unwrap();
        tui_backend_schema::apply(&mut tx).await.unwrap();
        tui_session_pool_schema::apply(&mut tx).await.unwrap();
        tui_pool_telemetry_schema::apply(&mut tx, "sqlite")
            .await
            .unwrap();
        tx.commit().await.unwrap();
        pool
    }

    async fn allocate(
        pool: &AnyPool,
        real: &str,
        size: i32,
        now: i64,
        turn: Option<&str>,
    ) -> UpstreamSessionPoolResolve {
        resolve_at(
            pool,
            1,
            PoolSession {
                principal: 1,
                scope: real,
                real_session: real,
                turn,
                bound: None,
            },
            size,
            Duration::from_secs(300),
            UpstreamSessionRefreshPolicy::OwnerOnly,
            now,
        )
        .await
        .unwrap()
        .unwrap()
    }

    async fn turn(pool: &AnyPool, id: &str, session: &str, tools: &str) {
        sqlx::query("INSERT INTO tui_native_turns(id,account_id,principal_id,session_id,binding,version,tools) VALUES($1,1,1,$2,'sender',$3,$4)")
            .bind(id).bind(session).bind(TUI_V2_RECEIPT_VERSION).bind(tools).execute(pool).await.unwrap();
    }

    /// 关闭的新会话在连接被占用或池已关闭时仍直接返回，状态表保持为空。@return 无。
    #[tokio::test]
    async fn v2_pool_disabled_new_session_avoids_storage_and_lock() {
        let pool = database("sqlite::memory:").await;
        let real = Uuid::new_v4().to_string();
        let held = pool.begin().await.unwrap();
        let resolve_disabled = || {
            resolve(
                &pool,
                1,
                PoolSession {
                    principal: 1,
                    scope: &real,
                    real_session: &real,
                    turn: None,
                    bound: None,
                },
                0,
                Duration::from_secs(300),
                UpstreamSessionRefreshPolicy::OwnerOnly,
            )
        };
        assert!(
            tokio::time::timeout(Duration::from_millis(100), resolve_disabled())
                .await
                .unwrap()
                .unwrap()
                .is_none()
        );
        drop(held);
        let accounts: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM tui_upstream_pool_accounts")
            .fetch_one(&pool)
            .await
            .unwrap();
        assert_eq!(accounts, 0);
        pool.close().await;
        assert!(resolve_disabled().await.unwrap().is_none());
    }

    /// 无池轮收回旧事件身份，保留有效工具和准备后产生的新映射。@return 无。
    #[tokio::test]
    async fn v2_pool_unpooled_completion_retires_only_idle_older_bindings() {
        let pool = database("sqlite::memory:").await;
        let [owner, idle, active, renewed] = [(); 4].map(|_| Uuid::new_v4().to_string());
        let base = now_ms() - 5_000;
        let started = base + 1_000;
        allocate(&pool, &owner, 1, base, None).await;
        allocate(&pool, &idle, 1, base, None).await;
        allocate(&pool, &renewed, 1, started + 1, None).await;
        turn(&pool, "waiting", &active, "").await;
        allocate(&pool, &active, 1, base, Some("waiting")).await;
        let mut tx = pool.begin().await.unwrap();
        protect(&mut tx, "waiting", "", now_ms() + 60_000)
            .await
            .unwrap();
        sqlx::query("UPDATE tui_native_turns SET tools='[\"tool_wait\"]' WHERE id='waiting'")
            .execute(&mut *tx)
            .await
            .unwrap();
        tx.commit().await.unwrap();
        retire_before_unpooled_turn(&pool, 1, 2, &idle, started)
            .await
            .unwrap();
        assert_eq!(
            lookup(&pool, 1, 1, &idle, Duration::from_secs(300))
                .await
                .unwrap()
                .as_deref(),
            Some(owner.as_str())
        );
        for session in [&idle, &active, &renewed] {
            retire_before_unpooled_turn(&pool, 1, 1, session, started)
                .await
                .unwrap();
            let found = lookup(&pool, 1, 1, session, Duration::from_secs(300))
                .await
                .unwrap();
            let expected = (session == &renewed).then_some(owner.as_str());
            assert_eq!(found.as_deref(), expected);
        }
        let preserved: (String, String, String) = sqlx::query_as(
            "SELECT b.upstream_session_id,t.tools,CAST(b.telemetry_retired_before_ms AS TEXT)
             FROM tui_upstream_pool_bindings b JOIN tui_upstream_pool_turns r ON r.binding_id=b.id
             JOIN tui_native_turns t ON t.id=r.turn_id WHERE t.id='waiting'",
        )
        .fetch_one(&pool)
        .await
        .unwrap();
        assert_eq!(
            preserved,
            (owner.clone(), "[\"tool_wait\"]".into(), started.to_string())
        );
        allocate(&pool, &active, 1, started + 1, Some("waiting")).await;
        assert_eq!(
            lookup(&pool, 1, 1, &active, Duration::from_secs(300))
                .await
                .unwrap()
                .as_deref(),
            Some(owner.as_str())
        );
    }

    /// 相同 UUID 的事件只读核对本主体，歧义时沿客户端身份。@return 无。
    #[tokio::test]
    async fn v2_pool_event_lookup_isolates_principals_and_requires_one_target() {
        let pool = database("sqlite::memory:").await;
        let [real, first, second] = [(); 3].map(|_| Uuid::new_v4().to_string());
        let base = now_ms();
        let ttl = Duration::from_secs(300);
        let bind = |principal, scope, target, seen| {
            resolve_at(
                &pool,
                1,
                PoolSession {
                    principal,
                    scope,
                    real_session: &real,
                    turn: None,
                    bound: Some(target),
                },
                4,
                ttl,
                UpstreamSessionRefreshPolicy::MappedRequest,
                seen,
            )
        };
        bind(1, "第一环境", &first, base).await.unwrap();
        assert_eq!(lookup(&pool, 1, 2, &real, ttl).await.unwrap(), None);

        bind(2, "第一环境", &second, base + 1).await.unwrap();
        assert_eq!(
            lookup(&pool, 1, 1, &real, ttl).await.unwrap().as_deref(),
            Some(first.as_str())
        );
        assert_eq!(
            lookup(&pool, 1, 2, &real, ttl).await.unwrap().as_deref(),
            Some(second.as_str())
        );
        bind(1, "第二环境", &second, base + 2).await.unwrap();
        assert_eq!(lookup(&pool, 1, 1, &real, ttl).await.unwrap(), None);
        bind(1, "第二环境", &first, base + 3).await.unwrap();
        assert_eq!(
            lookup(&pool, 1, 1, &real, ttl).await.unwrap().as_deref(),
            Some(first.as_str())
        );
    }

    /// 兼容数据库已有的大写 UUID，关闭后有效工具/子代理仍恢复原写法。@return 无。
    #[tokio::test]
    async fn v2_pool_uppercase_persistent_binding_drains_when_disabled() {
        let pool = database("sqlite::memory:").await;
        let base = now_ms();
        let owner = "AB12CD34-EF56-4789-8ABC-0123DEF45678";
        allocate(&pool, owner, 1, base, None).await;
        for name in ["tool", "agent"] {
            let real = Uuid::new_v4().to_string().to_ascii_uppercase();
            turn(&pool, name, &real, "").await;
            let initial = allocate(&pool, &real, 1, base, Some(name)).await;
            assert_eq!(initial.upstream_session_id.as_deref(), Some(owner));
            let restored = resolve_at(
                &pool,
                1,
                PoolSession {
                    principal: 1,
                    scope: &real,
                    real_session: &real,
                    turn: Some(name),
                    bound: Some(owner),
                },
                0,
                Duration::from_secs(300),
                UpstreamSessionRefreshPolicy::OwnerOnly,
                base + 600_001,
            )
            .await
            .unwrap()
            .unwrap();
            assert_eq!(restored.upstream_session_id.as_deref(), Some(owner));
            let read = lookup(&pool, 1, 1, &real, Duration::from_secs(300))
                .await
                .unwrap();
            assert_eq!(read.as_deref(), Some(owner));
        }
    }

    #[tokio::test]
    async fn v2_pool_capacity_and_explicit_mapping_survive_member_changes() {
        let pool = database("sqlite::memory:").await;
        let base = now_ms();
        let sessions: Vec<_> = (0..12).map(|_| Uuid::new_v4().to_string()).collect();
        let mut ids = BTreeSet::new();
        let mut selected = Vec::new();
        for real in &sessions {
            let value = allocate(&pool, real, 4, base, None).await;
            assert!(value.active_count <= 4);
            ids.insert(value.upstream_session_id.clone().unwrap());
            selected.push(value.upstream_session_id.unwrap());
        }
        assert_eq!(ids.len(), 4);
        for (real, expected) in sessions.iter().zip(selected) {
            assert_eq!(
                allocate(&pool, real, 4, base + 1, None)
                    .await
                    .upstream_session_id
                    .as_deref(),
                Some(expected.as_str())
            );
        }
        let before: i64 = sqlx::query_scalar(
            "SELECT revision FROM tui_upstream_pool_accounts WHERE account_id=1",
        )
        .fetch_one(&pool)
        .await
        .unwrap();
        let mapped = lookup(&pool, 1, 1, &sessions[8], Duration::from_secs(300))
            .await
            .unwrap();
        assert!(mapped.is_some_and(|target| target != sessions[8]));
        let after: i64 = sqlx::query_scalar(
            "SELECT revision FROM tui_upstream_pool_accounts WHERE account_id=1",
        )
        .fetch_one(&pool)
        .await
        .unwrap();
        assert_eq!(before, after);
    }

    #[tokio::test]
    async fn v2_pool_running_turn_and_receipt_cross_ttl_then_release() {
        let pool = database("sqlite::memory:").await;
        let base = now_ms();
        let owner = Uuid::new_v4().to_string();
        let real = Uuid::new_v4().to_string();
        allocate(&pool, &owner, 1, base, None).await;
        turn(&pool, "original", &real, "").await;
        assert_eq!(
            allocate(&pool, &real, 1, base, Some("original"))
                .await
                .upstream_session_id
                .as_deref(),
            Some(owner.as_str())
        );
        let later = base + 600_001;
        let next = Uuid::new_v4().to_string();
        assert_eq!(
            allocate(&pool, &next, 1, later, None)
                .await
                .upstream_session_id
                .as_deref(),
            Some(owner.as_str())
        );
        let mut tx = pool.begin().await.unwrap();
        protect(&mut tx, "original", "", later + 3_600_000)
            .await
            .unwrap();
        sqlx::query("UPDATE tui_native_turns SET tools='[\"read\"]' WHERE id='original'")
            .execute(&mut *tx)
            .await
            .unwrap();
        tx.commit().await.unwrap();
        let next = Uuid::new_v4().to_string();
        assert_eq!(
            allocate(&pool, &next, 1, later + 3_599_999, None)
                .await
                .upstream_session_id
                .as_deref(),
            Some(owner.as_str())
        );
        let next = Uuid::new_v4().to_string();
        let final_time = later + 3_600_000 + ACTOR_PARK_MS;
        assert_eq!(
            allocate(&pool, &next, 1, final_time, None)
                .await
                .upstream_session_id
                .as_deref(),
            Some(next.as_str())
        );
    }

    #[tokio::test]
    async fn v2_pool_shrink_and_disable_drain_protected_ids() {
        let pool = database("sqlite::memory:").await;
        let base = now_ms();
        let sessions: Vec<_> = (0..4).map(|_| Uuid::new_v4().to_string()).collect();
        for real in &sessions {
            allocate(&pool, real, 4, base, None).await;
        }
        let next = Uuid::new_v4().to_string();
        let shrinking = allocate(&pool, &next, 2, base + 1, None).await;
        assert_eq!(shrinking.active_count, 4);
        assert!(sessions.contains(shrinking.upstream_session_id.as_ref().unwrap()));
        let disabled = resolve_at(
            &pool,
            1,
            PoolSession {
                principal: 1,
                scope: &next,
                real_session: &next,
                turn: None,
                bound: shrinking.upstream_session_id.as_deref(),
            },
            0,
            Duration::from_secs(300),
            UpstreamSessionRefreshPolicy::OwnerOnly,
            base + 2,
        )
        .await
        .unwrap()
        .unwrap();
        assert_eq!(disabled.upstream_session_id, shrinking.upstream_session_id);
        assert!(
            resolve_at(
                &pool,
                1,
                PoolSession {
                    principal: 1,
                    scope: &next,
                    real_session: &next,
                    turn: None,
                    bound: None
                },
                0,
                Duration::from_secs(300),
                UpstreamSessionRefreshPolicy::OwnerOnly,
                base + 3,
            )
            .await
            .unwrap()
            .is_none()
        );
        let fresh = Uuid::new_v4().to_string();
        assert!(
            resolve_at(
                &pool,
                1,
                PoolSession {
                    principal: 1,
                    scope: &fresh,
                    real_session: &fresh,
                    turn: None,
                    bound: None
                },
                0,
                Duration::from_secs(300),
                UpstreamSessionRefreshPolicy::OwnerOnly,
                base + 3
            )
            .await
            .unwrap()
            .is_none()
        );
        let next = Uuid::new_v4().to_string();
        let converged = allocate(&pool, &next, 2, base + 600_010, None).await;
        assert!(converged.active_count <= 2);
    }

    #[tokio::test]
    async fn v2_pool_consumed_receipt_releases_long_protection_and_old_mappings() {
        let pool = database("sqlite::memory:").await;
        let base = now_ms();
        let owner = Uuid::new_v4().to_string();
        allocate(&pool, &owner, 1, base, None).await;
        let real = Uuid::new_v4().to_string();
        turn(&pool, "tool", &real, "[]").await;
        allocate(&pool, &real, 1, base, Some("tool")).await;
        let mut tx = pool.begin().await.unwrap();
        protect(&mut tx, "tool", "[]", base + 3_600_000)
            .await
            .unwrap();
        tx.commit().await.unwrap();
        sqlx::query("DELETE FROM tui_native_turns WHERE id='tool'")
            .execute(&pool)
            .await
            .unwrap();
        let next = Uuid::new_v4().to_string();
        let result = allocate(&pool, &next, 1, base + 300_100, None).await;
        assert_eq!(result.upstream_session_id.as_deref(), Some(next.as_str()));
        let old: i64 = sqlx::query_scalar(
            "SELECT COUNT(*) FROM tui_upstream_pool_bindings WHERE real_session_id=$1",
        )
        .bind(real)
        .fetch_one(&pool)
        .await
        .unwrap();
        assert_eq!(old, 0);
    }

    #[tokio::test]
    async fn v2_pool_refresh_policy_keeps_owner_clock_separate_from_protection() {
        for policy in [
            UpstreamSessionRefreshPolicy::OwnerOnly,
            UpstreamSessionRefreshPolicy::MappedRequest,
        ] {
            let pool = database("sqlite::memory:").await;
            let base = now_ms();
            let owner = Uuid::new_v4().to_string();
            allocate(&pool, &owner, 1, base, None).await;
            let real = Uuid::new_v4().to_string();
            resolve_at(
                &pool,
                1,
                PoolSession {
                    principal: 1,
                    scope: &real,
                    real_session: &real,
                    turn: None,
                    bound: None,
                },
                1,
                Duration::from_secs(300),
                policy,
                base + 120_000,
            )
            .await
            .unwrap();
            let seen: String = sqlx::query_scalar(
                "SELECT CAST(last_seen_ms AS TEXT) FROM tui_upstream_pool_members",
            )
            .fetch_one(&pool)
            .await
            .unwrap();
            let seen: i64 = seen.parse().unwrap();
            assert_eq!(
                seen,
                if policy == UpstreamSessionRefreshPolicy::OwnerOnly {
                    base
                } else {
                    base + 120_000
                }
            );
        }
    }

    #[tokio::test]
    async fn v2_pool_background_agent_retains_parent_binding_and_stale_phase_cannot_shorten_receipt()
     {
        let pool = database("sqlite::memory:").await;
        let base = now_ms();
        let owner = Uuid::new_v4().to_string();
        allocate(&pool, &owner, 1, base, None).await;
        let real = Uuid::new_v4().to_string();
        turn(&pool, "parent", &real, "![]").await;
        allocate(&pool, &real, 1, base, Some("parent")).await;
        let until = base + 3_600_000;
        turn(&pool, "agent", &real, &format!("#{until:020}Aagent-proof")).await;
        let mut tx = pool.begin().await.unwrap();
        protect(&mut tx, "parent", "![]", until).await.unwrap();
        // 原观察器的空工具阶段已经结束，迟到的收口不得覆盖新阶段的保护。
        protect(&mut tx, "parent", "", base + 300_000)
            .await
            .unwrap();
        retain_agent(&mut tx, "parent", "agent", until)
            .await
            .unwrap();
        tx.commit().await.unwrap();
        let protected: String = sqlx::query_scalar("SELECT CAST(protected_until_ms AS TEXT) FROM tui_upstream_pool_turns WHERE turn_id='parent'")
            .fetch_one(&pool).await.unwrap();
        assert_eq!(protected, until.to_string());
        sqlx::query("DELETE FROM tui_native_turns WHERE id='parent'")
            .execute(&pool)
            .await
            .unwrap();
        let next = Uuid::new_v4().to_string();
        assert_eq!(
            allocate(&pool, &next, 1, base + 600_000, None)
                .await
                .upstream_session_id
                .as_deref(),
            Some(owner.as_str())
        );
        sqlx::query(
            "UPDATE tui_native_turns SET tools='#00000000000000000000Eclosed' WHERE id='agent'",
        )
        .execute(&pool)
        .await
        .unwrap();
        let next = Uuid::new_v4().to_string();
        assert_eq!(
            allocate(&pool, &next, 1, base + 1_500_000, None)
                .await
                .upstream_session_id
                .as_deref(),
            Some(next.as_str())
        );
    }

    #[tokio::test]
    async fn v2_pool_cross_connection_atomic_capacity_and_restart() {
        let file = std::env::temp_dir().join(format!("v2-pool-{}.sqlite", Uuid::new_v4()));
        let url = format!("sqlite://{}?mode=rwc", file.display());
        let first = database(&url).await;
        let second = database(&url).await;
        let base = now_ms();
        let mut pending = Vec::new();
        for index in 0..24 {
            let pool = if index % 2 == 0 {
                first.clone()
            } else {
                second.clone()
            };
            pending.push(tokio::spawn(async move {
                let real = Uuid::new_v4().to_string();
                let result = allocate(&pool, &real, 4, base, None).await;
                (real, result.upstream_session_id.unwrap())
            }));
        }
        let mut ids = BTreeSet::new();
        let mut bindings = Vec::new();
        for task in pending {
            let (real, target) = task.await.unwrap();
            ids.insert(target.clone());
            bindings.push((real, target));
        }
        assert_eq!(ids.len(), 4);
        let (real, target) = bindings.last().unwrap();
        let started = base + 10;
        let (retired, restored) = tokio::join!(
            retire_before_unpooled_turn(&first, 1, 1, real, started),
            resolve_at(
                &second,
                1,
                PoolSession {
                    principal: 1,
                    scope: real,
                    real_session: real,
                    turn: None,
                    bound: Some(target),
                },
                4,
                Duration::from_secs(300),
                UpstreamSessionRefreshPolicy::MappedRequest,
                started + 1,
            ),
        );
        retired.unwrap();
        assert_eq!(
            restored.unwrap().unwrap().upstream_session_id.as_deref(),
            Some(target.as_str())
        );
        first.close().await;
        second.close().await;
        let reopened = database(&url).await;
        for (real, target) in bindings {
            assert_eq!(
                lookup(&reopened, 1, 1, &real, Duration::from_secs(300))
                    .await
                    .unwrap()
                    .as_deref(),
                Some(target.as_str())
            );
        }
        tui_session_pool_schema::verify(&reopened).await.unwrap();
        sqlx::query("DELETE FROM accounts WHERE id=1")
            .execute(&reopened)
            .await
            .unwrap();
        for table in [
            "tui_upstream_pool_accounts",
            "tui_upstream_pool_members",
            "tui_upstream_pool_bindings",
            "tui_upstream_pool_turns",
        ] {
            let count: i64 = sqlx::query_scalar(&format!("SELECT COUNT(*) FROM {table}"))
                .fetch_one(&reopened)
                .await
                .unwrap();
            assert_eq!(count, 0);
        }
        reopened.close().await;
        std::fs::remove_file(file).unwrap();
    }

    /// 在独立 PostgreSQL schema 中核对双连接分配和跨 TTL 原轮保护。@return 无。
    #[tokio::test]
    #[ignore = "需要 FLOWER_POOL_TEST_POSTGRES_URL 指向隔离 PostgreSQL"]
    async fn v2_pool_postgres_atomic_capacity_and_tool_ttl() {
        install_default_drivers();
        let url = std::env::var("FLOWER_POOL_TEST_POSTGRES_URL").unwrap();
        let first = AnyPoolOptions::new()
            .max_connections(1)
            .connect(&url)
            .await
            .unwrap();
        // schema 名只由本测试生成，所有表和账号均处于这个独立命名空间。
        let schema = format!("v2_pool_{}", Uuid::new_v4().simple());
        sqlx::query(&format!("CREATE SCHEMA {schema}"))
            .execute(&first)
            .await
            .unwrap();
        sqlx::query(&format!("SET search_path TO {schema}"))
            .execute(&first)
            .await
            .unwrap();
        sqlx::query("CREATE TABLE accounts(id BIGINT PRIMARY KEY)")
            .execute(&first)
            .await
            .unwrap();
        sqlx::query("INSERT INTO accounts VALUES(1)")
            .execute(&first)
            .await
            .unwrap();
        let mut tx = first.begin().await.unwrap();
        tui_backend_schema::apply(&mut tx).await.unwrap();
        tui_session_pool_schema::apply(&mut tx).await.unwrap();
        tui_pool_telemetry_schema::apply(&mut tx, "postgres")
            .await
            .unwrap();
        tx.commit().await.unwrap();
        let second = AnyPoolOptions::new()
            .max_connections(1)
            .connect(&url)
            .await
            .unwrap();
        sqlx::query(&format!("SET search_path TO {schema}"))
            .execute(&second)
            .await
            .unwrap();
        let base = now_ms();
        let mut pending = Vec::new();
        for index in 0..20 {
            let pool = if index % 2 == 0 {
                first.clone()
            } else {
                second.clone()
            };
            pending.push(tokio::spawn(async move {
                let real = Uuid::new_v4().to_string();
                (
                    real.clone(),
                    allocate(&pool, &real, 4, base, None)
                        .await
                        .upstream_session_id
                        .unwrap(),
                )
            }));
        }
        let mut ids = BTreeSet::new();
        let mut bindings = Vec::new();
        for task in pending {
            let binding = task.await.unwrap();
            ids.insert(binding.1.clone());
            bindings.push(binding);
        }
        assert_eq!(ids.len(), 4);
        for (real, target) in &bindings {
            assert_eq!(
                lookup(&first, 1, 1, real, Duration::from_secs(300))
                    .await
                    .unwrap()
                    .as_deref(),
                Some(target.as_str())
            );
        }
        let (real, target) = &bindings[0];
        turn(&first, "active", real, "").await;
        allocate(&first, real, 4, base, Some("active")).await;
        let next = Uuid::new_v4().to_string();
        let result = allocate(&second, &next, 1, base + 600_000, None).await;
        assert_eq!(result.upstream_session_id.as_deref(), Some(target.as_str()));
        let mut tx = first.begin().await.unwrap();
        protect(&mut tx, "active", "", base + 3_600_000)
            .await
            .unwrap();
        tx.commit().await.unwrap();
        sqlx::query("UPDATE tui_native_turns SET tools='[]' WHERE id='active'")
            .execute(&first)
            .await
            .unwrap();
        let next = Uuid::new_v4().to_string();
        assert_eq!(
            allocate(&second, &next, 1, base + 1_200_000, None)
                .await
                .upstream_session_id
                .as_deref(),
            Some(target.as_str())
        );
        sqlx::query("DELETE FROM accounts WHERE id=1")
            .execute(&first)
            .await
            .unwrap();
        let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM tui_upstream_pool_members")
            .fetch_one(&first)
            .await
            .unwrap();
        assert_eq!(count, 0);
        sqlx::query(&format!("DROP SCHEMA {schema} CASCADE"))
            .execute(&first)
            .await
            .unwrap();
        first.close().await;
        second.close().await;
    }
}
