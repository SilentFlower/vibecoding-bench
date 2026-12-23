//! V2 交互会话的公开工具轮凭证由实际转发的响应登记。

use axum::body::Body;
use axum::response::Response;
use futures_util::stream::unfold;
use http_body::Body as HttpBody;
use http_body_util::{BodyExt, StreamBody};
use serde_json::Value;
use sha2::{Digest, Sha256};
use sqlx::{AnyPool, Error as SqlxError, Row};
use std::collections::{BTreeSet, HashMap};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, LazyLock, Mutex, OnceLock};
use tokio::runtime::Handle;
use tracing::warn;
use uuid::{Builder, Uuid};

use crate::error::AppError;
use crate::service::request_session::{claude_explicit_key, valid_id};
use crate::service::system_update::InferenceCutover;
use crate::service::tui_backend::TUI_V2;
use crate::service::tui_tool_history::{
    SERVER_SESSION_PREFIX, continuation_proof, has_result, history_key, preceding_tool_ids,
    result_ids,
};
use crate::service::usage::UsageCapture;
use crate::service::v3_scheduling::now_ms;
use crate::store::scheduling_store::BINDING_TTL_MS;
use crate::store::tui_session_pool::{self, ACTOR_PARK_MS};

pub(crate) const TUI_V2_RECEIPT_VERSION: &str = "tui-v2:2.1.293:1";
const BACKGROUND_AGENT_LIMIT: usize = 1024;
const RECEIPT_MISMATCH: &str = "工具回执与登记轮次不符，请使用原入口令牌、原会话和完整工具组继续";
const RECEIPT_COMPLETE: &str = "该工具组的回执已处理，请从上一条响应继续";
const RECEIPT_ORPHANED: &str = "原 V2 工具会话已退出，无法继续本组回执，请开启新会话";
const ORPHANED_WAITING: &str = "tui-v2:orphan:waiting";
const ORPHANED_UNKNOWN: &str = "tui-v2:orphan:delivery_unknown";

const UNDELIVERED: &str = "tui-v2:reply:unacknowledged";
pub(super) const NATIVE_FORK_BINDING: &str = "native293";
const NATIVE_FORK_VERSION: &str = "tui-v2:fork:native293";

// 后续请求可能在上一轮写回工具组后立即认领同一行，每次认领独立持有存活凭证。
static LIVE_TURNS: LazyLock<Mutex<HashMap<String, usize>>> = LazyLock::new(Mutex::default);

/// 查询网关进程内是否仍有该账本行的活跃持有者。@param id 原轮 ID。@return 是否仍存活。
pub(super) fn is_turn_live(id: &str) -> bool {
    LIVE_TURNS.lock().unwrap().contains_key(id)
}

/// 持有一次原轮登记，归还后释放该次存活计数。
struct LiveTurn(String);

impl LiveTurn {
    fn register(id: &str) -> Self {
        *LIVE_TURNS.lock().unwrap().entry(id.to_owned()).or_default() += 1;
        Self(id.to_owned())
    }
}

impl Drop for LiveTurn {
    fn drop(&mut self) {
        let mut turns = LIVE_TURNS.lock().unwrap();
        let count = turns.get_mut(&self.0).unwrap();
        *count -= 1;
        if *count == 0 {
            turns.remove(&self.0);
        }
    }
}

/// 真实模型已结束和客户端已读取终帧是两个独立边界。
pub(super) struct Delivery {
    pool: AnyPool,
    id: String,
    marker: String,
    open: String,
    next_tools: OnceLock<String>,
    pub(super) verified: AtomicBool,
    retired: AtomicBool,
}

impl Delivery {
    /// 撤销本次共享交付凭证对数据库的后续修改权限（用于明确拒绝释放占位前防复用 ID 误覆写）。@return 无。
    pub(super) fn revoke_mutation(&self) {
        self.retired.store(true, Ordering::Release);
    }

    /// 相同请求的完整纯回复可以直接重读。@return 是否已确认结束且未产生下一组工具。
    pub(super) fn completed_answer(&self) -> bool {
        self.verified.load(Ordering::Acquire) && self.next_tools.get().is_none()
    }

    /// 续轮已经产生下一组工具时核对它仍在等待客户端。@return 是否仍可重交此次回复。
    pub(super) async fn replayable(&self) -> Result<bool, AppError> {
        let Some(group) = self.next_tools.get() else {
            return Ok(true);
        };
        let waiting = sqlx::query_scalar::<_, i64>(
            "SELECT COUNT(*) FROM tui_native_turns WHERE id=$1 AND tools=$2 AND version=$3",
        )
        .bind(&self.id)
        .bind(group)
        .bind(TUI_V2_RECEIPT_VERSION)
        .fetch_one(&self.pool)
        .await?;
        Ok(waiting == 1)
    }

    /// 按原步骤 ID 核销仅等待交付的终态。@return 对账结果。
    pub(super) async fn acknowledge(&self) -> Result<(), AppError> {
        if self.retired.load(Ordering::Acquire) || self.next_tools.get().is_some() {
            return Ok(());
        }
        sqlx::query(
            "UPDATE tui_native_turns SET version=$1 WHERE id=$2 AND version=$3 AND tools=$4",
        )
        .bind(TUI_V2_RECEIPT_VERSION)
        .bind(&self.id)
        .bind(UNDELIVERED)
        .bind(&self.marker)
        .execute(&self.pool)
        .await?;
        Ok(())
    }

    /// 封存已结束但缺少可读回复的独立生成。@return 无。
    pub(super) async fn retire_unreadable_fork(&self) {
        if self.retired.load(Ordering::Acquire) {
            return;
        }
        if self.open.starts_with("!fork:")
            // 保留旧行和提交事实。只有下一条公开请求能领用新的分支生成。
            && let Err(error) = sqlx::query(
                "UPDATE tui_native_turns SET version=$1,tools=$2 WHERE id=$3 AND tools=$4
                 AND version IN ($5,$6)",
            )
            .bind(ORPHANED_UNKNOWN)
            .bind(&self.marker)
            .bind(&self.id)
            .bind(&self.open)
            .bind(TUI_V2_RECEIPT_VERSION)
            .bind(NATIVE_FORK_VERSION)
            .execute(&self.pool)
            .await
        {
            warn!(%error, "未取得回复的独立工具轮待对账");
        }
    }

    /// 管理取消后封存原回执和本次生成身份。@param key 原请求摘要。@return 持久收口结果。
    pub(super) async fn cancel(&self, key: &[u8; 32]) -> Result<(), AppError> {
        if self.retired.load(Ordering::Acquire) {
            return Ok(());
        }
        let mut tx = self.pool.begin().await?;
        let changed = sqlx::query("UPDATE tui_native_turns SET version=$1,tools=$2 WHERE id=$3 AND (tools=$4 OR (version=$5 AND tools=$2))")
            .bind(TUI_V2_RECEIPT_VERSION).bind(&self.marker).bind(&self.id).bind(&self.open).bind(UNDELIVERED)
            .execute(&mut *tx).await?;
        if changed.rows_affected() != 0 && self.marker.as_bytes().get(21) == Some(&b'E') {
            // 原工具摘要仍可作为不同新问题的历史。另存相同请求的未知终态，阻止它改走历史分叉重投。
            // 沿用既有版本和摘要格式，旧网关回退后也会拒绝同一 fork 意图。
            let intent = format!("fork:{}", hex::encode(key));
            let marker = format!("#{:020}E{}", now_ms().saturating_add(BINDING_TTL_MS), tool_digest(&intent));
            sqlx::query(
                "INSERT INTO tui_native_turns(id,account_id,principal_id,session_id,binding,version,tools)
                 SELECT $1,account_id,principal_id,session_id,binding,$2,$3 FROM tui_native_turns WHERE id=$4",
            )
            .bind(Uuid::new_v4().to_string()).bind(ORPHANED_UNKNOWN).bind(marker).bind(&self.id)
            .execute(&mut *tx).await?;
        }
        tx.commit().await?;
        Ok(())
    }
}

enum TurnPool {
    None,
    Pooled,
    Unpooled {
        account: i64,
        principal: i64,
        started_ms: i64,
    },
}

/// 一次已登记的公开请求。提交未知时保留原记录供对账。
pub(super) struct NativeTurn {
    pool: AnyPool,
    id: String,
    previous_tools: Option<String>,
    fork: bool,
    background_agents: Vec<String>,
    stateless_history: Option<String>,
    session_id: String,
    submitted: AtomicBool,
    upstream_pool: TurnPool,
    live: Option<LiveTurn>,
    recovery: Option<ReceiptRow>,
    recovery_request_key: Option<[u8; 32]>,
    delivery: Option<Arc<Delivery>>,
    install_handoff: Option<(u64, String)>,
}

/// 构造原轮认领/恢复与独立历史分叉之间的双向互斥查询参数。
/// @param request_key 可选请求摘要。@param explicit 是否有显式客户端会话。
/// @return `(fork_claim, fork_digest, fork_separator, now_marker)` 元组。
fn fork_mutex_params(
    request_key: Option<&[u8; 32]>,
    explicit: Option<&str>,
) -> (String, String, &'static str, String) {
    let (fork_claim, fork_digest) = match request_key {
        Some(key) => {
            let intent = format!("fork:{}", hex::encode(key));
            let digest = tool_digest(&intent);
            (format!("!{intent}"), digest)
        }
        None => (String::new(), String::new()),
    };
    let separator = if explicit.is_some() { "E" } else { ":" };
    (fork_claim, fork_digest, separator, format!("{:020}", now_ms()))
}

/// 检查事务内是否存在同请求摘要的活跃分叉或在途/已交付终态分叉，用于区分 409 互斥与普通并发失配。
/// @param conn 当前数据库事务连接。@param principal 入口令牌主体。@param explicit 显式会话过滤。
/// @param fork_claim `!fork:<hex>` 占位串。@param fork_digest 分叉意图摘要。
/// @param fork_separator 终态分隔符（`E` 或 `:`）。@param now_marker 当前时间戳字符串。
/// @return 是否命中同请求分叉冲突。
async fn has_conflicting_fork(
    conn: &mut sqlx::AnyConnection,
    principal: i64,
    explicit: Option<&str>,
    fork_claim: &str,
    fork_digest: &str,
    fork_separator: &str,
    now_marker: &str,
) -> Result<bool, AppError> {
    if fork_claim.is_empty() {
        return Ok(false);
    }
    let count: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM tui_native_turns f
         WHERE f.principal_id=$1
           AND ($2='' OR f.session_id=$2)
           AND (f.tools=$3
                OR (f.version IN ($4,$5,$6,$7)
                    AND f.tools LIKE '#%'
                    AND substr(f.tools,2,20)>$8
                    AND substr(f.tools,22,1)=$9
                    AND substr(f.tools,23)=$10))",
    )
    .bind(principal)
    .bind(explicit.unwrap_or(""))
    .bind(fork_claim)
    .bind(TUI_V2_RECEIPT_VERSION)
    .bind(NATIVE_FORK_VERSION)
    .bind(UNDELIVERED)
    .bind(ORPHANED_UNKNOWN)
    .bind(now_marker)
    .bind(fork_separator)
    .bind(fork_digest)
    .fetch_one(conn)
    .await?;
    Ok(count != 0)
}

/// 判断账号的 V2 进程是否仍有在途轮次。@param pool 数据库。@param account 账号。@return 有待回执或未知提交。
pub(super) async fn occupied_v2(pool: AnyPool, account: i64) -> Result<bool, AppError> {
    let open = sqlx::query_scalar::<_, i64>(
        "SELECT COUNT(*) FROM tui_native_turns WHERE account_id=$1 AND version=$2 AND tools NOT LIKE '#%'",
    )
    .bind(account)
    .bind(TUI_V2_RECEIPT_VERSION)
    .fetch_one(&pool)
    .await?;
    Ok(open != 0)
}

/// 查询已交付工具或正在接收工具结果的 V2 轮。@param pool 网关数据库。@return 是否仍需保留原连接。
pub(super) async fn awaiting_v2_tools(pool: AnyPool) -> Result<bool, AppError> {
    let found = sqlx::query_scalar::<_, i64>(
        "SELECT CAST(1 AS BIGINT) FROM tui_native_turns WHERE version=$1 AND tools<>'' AND tools NOT LIKE '#%' LIMIT 1",
    )
    .bind(TUI_V2_RECEIPT_VERSION)
    .fetch_optional(&pool)
    .await?;
    Ok(found.is_some())
}

/// 逐条冻结原回执身份，原工具组只在服务内参与对账。
#[derive(sqlx::FromRow)]
pub(super) struct ReceiptRow {
    pub(super) id: String,
    pub(super) account_id: i64,
    principal_id: i64,
    session_id: String,
    pub(super) binding: String,
    version: String,
    tools: String,
    stateless: i64,
}

const RECEIPT_COLUMNS: &str =
    "t.id,t.account_id,t.principal_id,t.session_id,t.binding,t.version,t.tools,
    CAST(CASE WHEN p.turn_id IS NULL THEN 0 ELSE 1 END AS BIGINT) AS stateless";

impl ReceiptRow {
    /// 对已交付、尚未认领的普通工具组生成对账摘要。@return 工具组摘要或空。
    pub(super) fn waiting_group(&self) -> Option<String> {
        self.tools
            .starts_with('[')
            .then(|| tool_digest(&self.tools))
    }

    /// 生成原记录的比较凭据。@return 当前阶段与归属的摘要。
    pub(super) fn revision(&self) -> String {
        let (group, claimed) = if let Some(unknown) = self.recovered() {
            let digest = self.tools.get(22..).unwrap_or("").to_owned();
            let claimed = unknown && digest != tool_digest("");
            (digest, claimed)
        } else {
            (
                tool_digest(self.tools.strip_prefix('!').unwrap_or(&self.tools)),
                self.tools.starts_with('!'),
            )
        };
        let mut hash = Sha256::new();
        for field in [&self.id, &self.binding, &self.session_id, &group] {
            hash.update((field.len() as u64).to_be_bytes());
            hash.update(field);
        }
        hash.update(self.account_id.to_be_bytes());
        hash.update(self.principal_id.to_be_bytes());
        hash.update(self.stateless.to_be_bytes());
        hash.update([u8::from(claimed)]);
        format!("{:x}", hash.finalize())
    }

    /// 读取已恢复结果。@return 确认退出时是否存在未知投递。
    pub(super) fn recovered(&self) -> Option<bool> {
        match self.version.as_str() {
            ORPHANED_WAITING => Some(false),
            ORPHANED_UNKNOWN => Some(true),
            _ => None,
        }
    }

    /// 读取 sender 中使用的账号内会话身份。@return 原主体和精确的传输会话。
    pub(super) fn sender_identity(&self) -> (i64, String) {
        let session = if self.stateless == 0 {
            self.session_id.clone()
        } else {
            format!("{SERVER_SESSION_PREFIX}{}", self.session_id)
        };
        (self.principal_id, session)
    }

    /// 核对当前回执可进入恢复过程。@return 是否仍登记在 V2 原轮。
    pub(super) fn is_open(&self) -> bool {
        self.version == TUI_V2_RECEIPT_VERSION && !self.tools.starts_with('#')
    }

    /// 原领用已开始或未知提交，终态需保留相应结论。@return 是否可能有过派发。
    pub(super) fn delivery_unknown(&self) -> bool {
        self.tools.is_empty() || self.tools.starts_with('!')
    }
}

/// 分页读取待核对的 V2 轮。@param pool 数据库。@param after 上页的末条标识。
/// @param limit 读取条数。@return 原记录。
pub(super) async fn receipt_page(
    pool: &AnyPool,
    after: &str,
    limit: i64,
) -> Result<Vec<ReceiptRow>, AppError> {
    Ok(sqlx::query_as(&format!(
        "SELECT {RECEIPT_COLUMNS} FROM tui_native_turns t
         LEFT JOIN tui_stateless_turn_proofs p ON p.turn_id=t.id
         WHERE t.version=$1 AND t.tools NOT LIKE '#%' AND t.id>$2 ORDER BY t.id LIMIT $3"
    ))
    .bind(TUI_V2_RECEIPT_VERSION)
    .bind(after)
    .bind(limit)
    .fetch_all(pool)
    .await?)
}

/// 读取指定账号的精确记录。@param pool 数据库。@param account 账号。@param id 原记录。
/// @return 原轮或保留的恢复结果。
pub(super) async fn receipt_row(
    pool: &AnyPool,
    account: i64,
    id: &str,
) -> Result<Option<ReceiptRow>, AppError> {
    Ok(sqlx::query_as(&format!(
        "SELECT {RECEIPT_COLUMNS} FROM tui_native_turns t
         LEFT JOIN tui_stateless_turn_proofs p ON p.turn_id=t.id
         WHERE t.account_id=$1 AND t.id=$2"
    ))
    .bind(account)
    .bind(id)
    .fetch_optional(pool)
    .await?)
}

/// 在原 sender 已证实退出后收口原回执。@param pool 数据库。@param row 核对过的原记录。
/// @return 是否成功保留防重放终态。
pub(super) async fn retire_orphan(pool: &AnyPool, row: &ReceiptRow) -> Result<bool, AppError> {
    let group = row.tools.strip_prefix('!').unwrap_or(&row.tools);
    let until = now_ms().saturating_add(BINDING_TTL_MS);
    let separator = if row.stateless == 0 { 'E' } else { ':' };
    let marker = format!("#{until:020}{separator}{}", tool_digest(group));
    let version = if row.delivery_unknown() {
        ORPHANED_UNKNOWN
    } else {
        ORPHANED_WAITING
    };
    // 旧网关继续按固定位置识别期限和工具组摘要。条件写入与正常认领共用同一阶段字段。
    let changed = sqlx::query(
        "UPDATE tui_native_turns SET tools=$1,version=$2 WHERE id=$3 AND account_id=$4 AND principal_id=$5
         AND session_id=$6 AND binding=$7 AND version=$8 AND tools=$9",
    )
    .bind(marker).bind(version).bind(&row.id).bind(row.account_id).bind(row.principal_id)
    .bind(&row.session_id).bind(&row.binding).bind(TUI_V2_RECEIPT_VERSION).bind(&row.tools)
    .execute(pool).await?;
    Ok(changed.rows_affected() == 1)
}

/// 回收已过会话闲置时限的终态摘要。@param pool 账号数据库。@return 清理结果。
pub(super) async fn prune_terminal(pool: AnyPool) -> Result<(), AppError> {
    sqlx::query("DELETE FROM tui_native_turns WHERE tools LIKE '#%' AND substr(tools,2,20)<=$1")
        .bind(format!("{:020}", now_ms()))
        .execute(&pool)
        .await?;
    Ok(())
}

/// 将候选 Agent 留在同主体、同会话已登记的 V2 账号，源端仍须证明具体工具。
/// @param pool 账号数据库。@param principal 已认证主体。@param session 显式客户端会话。
/// @param hint 官方 Agent 线索，仅用于查找已经收口的后台回执。
/// @return 活动 V2 账号，多个不同账号时拒绝歧义。
pub(super) async fn active_agent_account(
    pool: AnyPool,
    principal: i64,
    session: &str,
    hint: &str,
) -> Result<Option<i64>, AppError> {
    let recorded = sqlx::query_scalar::<_, i64>(
        "SELECT DISTINCT t.account_id FROM tui_native_turns t JOIN accounts a ON a.id=t.account_id
         WHERE t.principal_id=$1 AND t.session_id=$2 AND t.version=$3
         AND t.tools LIKE '#%' AND substr(t.tools,2,20)>$4 AND substr(t.tools,22)=$5
         AND a.request_backend=$6 LIMIT 2",
    )
    .bind(principal)
    .bind(session)
    .bind(TUI_V2_RECEIPT_VERSION)
    .bind(format!("{:020}", now_ms()))
    .bind(format!("A{}", tool_digest(hint)))
    .bind(TUI_V2)
    .fetch_all(&pool)
    .await?;
    let accounts = if recorded.is_empty() {
        active_session_accounts(&pool, principal, session).await?
    } else {
        recorded
    };
    match accounts.as_slice() {
        [] => Ok(None),
        [account] => Ok(Some(*account)),
        _ => Err(AppError::ServiceUnavailable(
            "V2 子代理的原会话账号归属有歧义".into(),
        )),
    }
}

/// 查询同一入口主体和显式会话的活动 V2 账号。
/// @param pool 账号数据库。
/// @param principal 已认证主体。
/// @param session 公开会话。
/// @return 已登记的账号，多个不同账号时拒绝歧义。
pub(super) async fn active_session_account(
    pool: &AnyPool,
    principal: i64,
    session: &str,
) -> Result<Option<i64>, AppError> {
    match active_session_accounts(pool, principal, session)
        .await?
        .as_slice()
    {
        [] => Ok(None),
        [account] => Ok(Some(*account)),
        _ => Err(AppError::ServiceUnavailable(
            "V2 原会话账号归属有歧义".into(),
        )),
    }
}

async fn active_session_accounts(
    pool: &AnyPool,
    principal: i64,
    session: &str,
) -> Result<Vec<i64>, SqlxError> {
    let accounts = sqlx::query_scalar::<_, i64>(
        "SELECT DISTINCT t.account_id FROM tui_native_turns t JOIN accounts a ON a.id=t.account_id
         WHERE t.principal_id=$1 AND t.session_id=$2 AND t.version=$3 AND t.tools NOT LIKE '#%'
         AND a.request_backend=$4 LIMIT 2",
    )
    .bind(principal)
    .bind(session)
    .bind(TUI_V2_RECEIPT_VERSION)
    .bind(TUI_V2)
    .fetch_all(pool)
    .await?;
    if accounts.len() > 1 {
        // 切号后父轮仍保留。直接核对当前绑定账号的开放轮，避免被原查询的上限截掉。
        // 文本投影保留 SQLx Any 下 SQLite 的完整账号 ID。
        let bound = sqlx::query_scalar::<_, String>(
            "SELECT CAST(b.account_id AS TEXT) FROM gateway_session_bindings b
             JOIN tui_native_turns t ON t.account_id=b.account_id JOIN accounts a ON a.id=t.account_id
             WHERE b.session_key=$1 AND b.expires_at_ms>$2 AND t.principal_id=$3 AND t.session_id=$4
             AND t.version=$5 AND t.tools NOT LIKE '#%' AND a.request_backend=$6 LIMIT 1",
        )
        .bind(claude_explicit_key(principal, session))
        .bind(now_ms())
        .bind(principal)
        .bind(session)
        .bind(TUI_V2_RECEIPT_VERSION)
        .bind(TUI_V2)
        .fetch_optional(pool)
        .await?;
        if let Some(account) = bound {
            let account = account
                .parse()
                .map_err(|error| SqlxError::Decode(Box::new(error)))?;
            return Ok(vec![account]);
        }
    }
    Ok(accounts)
}

fn tool_digest(tools: &str) -> String {
    format!("{:x}", Sha256::digest(tools.as_bytes()))
}

fn background_agent_hashes(body: &Value) -> Vec<String> {
    let Some(rows) = body["messages"].as_array() else {
        return Vec::new();
    };
    let tail = rows
        .iter()
        .rev()
        .take_while(|row| matches!(row["role"].as_str(), Some("user" | "system")))
        .count();
    let Some(assistant_index) = rows.len().checked_sub(tail + 1) else {
        return Vec::new();
    };
    let assistant = &rows[assistant_index];
    if assistant["role"] != "assistant" {
        return Vec::new();
    }
    let tool_ids: BTreeSet<_> = assistant["content"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|block| {
            block["type"] == "tool_use" && matches!(block["name"].as_str(), Some("Agent" | "Task"))
        })
        .filter_map(|block| block["id"].as_str())
        .collect();
    let mut agents = BTreeSet::new();
    for receipt in rows[rows.len() - tail..]
        .iter()
        .filter(|row| row["role"] == "user")
        .filter_map(|row| row["content"].as_array())
        .flatten()
        .filter(|block| {
            block["type"] == "tool_result"
                && matches!(block.get("is_error"), None | Some(Value::Bool(false)))
        })
    {
        if !receipt["tool_use_id"]
            .as_str()
            .is_some_and(|id| tool_ids.contains(id))
        {
            continue;
        }
        let prefix = "Async agent launched successfully.";
        let content = &receipt["content"];
        let text = match content.as_array().map(Vec::as_slice) {
            Some([first, rest @ ..])
                if first["type"] == "text"
                    && rest.iter().all(|block| {
                        block["type"] == "text"
                            && block["text"]
                                .as_str()
                                .is_some_and(|text| !text.starts_with(prefix))
                    }) =>
            {
                first["text"].as_str()
            }
            _ => content.as_str(),
        };
        let Some((heading, tail)) = text.and_then(|text| text.split_once('\n')) else {
            continue;
        };
        if heading.split(" (").next() != Some(prefix) {
            continue;
        }
        let id = tail.split('\n').next().and_then(|line| {
            line.strip_prefix("agentId: ")?
                .split_once(" (internal ID")
                .map(|(id, _)| id)
        });
        if let Some(id) =
            id.filter(|id| valid_id(id) && id.bytes().all(|byte| byte.is_ascii_alphanumeric()))
        {
            agents.insert(tool_digest(id));
            if agents.len() > BACKGROUND_AGENT_LIMIT {
                break;
            }
        }
    }
    agents.into_iter().take(BACKGROUND_AGENT_LIMIT).collect()
}

/// 查询原回执终态。@param pool 网关数据库。@param tools 规范工具组。
/// @param owner 已验证的候选归属。@return 对应完成或进程退出状态的公开错误。
async fn terminal_receipt(
    pool: &AnyPool,
    tools: &str,
    owner: Option<(i64, Option<&str>)>,
) -> Result<Option<AppError>, AppError> {
    let found = sqlx::query_scalar::<_, i64>(
        "SELECT CAST(CASE WHEN t.version IN ($6,$7) THEN 1 ELSE 0 END AS BIGINT)
         FROM tui_native_turns t JOIN accounts a ON a.id=t.account_id
         WHERE a.request_backend=$8 AND t.version IN ($6,$7,$9,$10) AND t.tools LIKE '#%'
         AND substr(t.tools,2,20)>$1 AND substr(t.tools,23)=$2
         AND substr(t.tools,22,1)<>'A'
         AND t.principal_id=COALESCE($3,t.principal_id) AND t.session_id=COALESCE($4,t.session_id)
         AND ($5=0 OR substr(t.tools,22,1)<>'E')
         AND ($4 IS NULL OR substr(t.tools,22,1)<>':') ORDER BY 1 DESC LIMIT 1",
    )
    .bind(format!("{:020}", now_ms()))
    .bind(tool_digest(tools))
    .bind(owner.map(|(principal, _)| principal))
    .bind(owner.and_then(|(_, session)| session))
    // 已核验的无头候选只排除明确属于显式会话的终态。旧记录和无头重放仍保守拒绝。
    .bind(i64::from(matches!(owner, Some((_, None)))))
    .bind(ORPHANED_WAITING)
    .bind(ORPHANED_UNKNOWN)
    .bind(TUI_V2)
    .bind(TUI_V2_RECEIPT_VERSION)
    .bind(UNDELIVERED)
    .fetch_optional(pool)
    .await?;
    Ok(found.map(|orphaned| {
        if orphaned == 1 {
            AppError::TuiReceiptChanged(RECEIPT_ORPHANED.into())
        } else {
            AppError::TuiReceiptCompleted(RECEIPT_COMPLETE.into())
        }
    }))
}

async fn has_registered_group(pool: &AnyPool, tools: &str) -> Result<bool, AppError> {
    let known = sqlx::query_scalar::<_, i64>(
        "SELECT COUNT(*) FROM tui_native_turns t JOIN accounts a ON a.id=t.account_id
         WHERE a.request_backend=$3 AND t.version IN ($4,$5,$6,$7)
         AND t.tools IN ($1,$2)",
    )
    .bind(tools)
    .bind(format!("!{tools}"))
    .bind(TUI_V2)
    .bind(TUI_V2_RECEIPT_VERSION)
    .bind(ORPHANED_WAITING)
    .bind(ORPHANED_UNKNOWN)
    .bind(UNDELIVERED)
    .fetch_one(pool)
    .await?;
    Ok(known != 0)
}

/// 只读定位进度摘要所属的原 V2 工具组。@param pool 数据库。@param principal 主体。
/// @param session 显式会话。@param ids 排序后的完整工具组。@return 唯一原账号。
pub(super) async fn summary_account(
    pool: &AnyPool,
    principal: i64,
    session: &str,
    ids: &[&str],
) -> Result<Option<i64>, AppError> {
    let tools = serde_json::to_string(ids).expect("纯字符串集合可编码");
    // 消费中的组保留 ! 前缀，完成后转为有期限的摘要。三个阶段都只读。
    let rows = sqlx::query_scalar::<_, i64>(
        "SELECT DISTINCT t.account_id FROM tui_native_turns t JOIN accounts a ON a.id=t.account_id
         WHERE t.principal_id=$1 AND t.session_id=$2 AND t.version=$3 AND a.request_backend=$4
         AND a.platform='claude_code' AND a.status='active'
         AND NOT EXISTS (SELECT 1 FROM tui_stateless_turn_proofs p WHERE p.turn_id=t.id)
         AND (t.tools=$5 OR t.tools=$6 OR (t.tools LIKE '#%' AND substr(t.tools,22,1)='E'
              AND substr(t.tools,2,20)>$7 AND substr(t.tools,23)=$8)) LIMIT 2",
    )
    .bind(principal)
    .bind(session)
    .bind(TUI_V2_RECEIPT_VERSION)
    .bind(super::tui_backend::TUI_V2)
    .bind(&tools)
    .bind(format!("!{tools}"))
    .bind(format!("{:020}", now_ms()))
    .bind(tool_digest(&tools))
    .fetch_all(pool)
    .await?;
    Ok(match rows.as_slice() {
        [account] => Some(*account),
        _ => None,
    })
}

/// 同主体原工具组可授权一份独立的分叉输入。
#[derive(Clone)]
pub(super) struct ReceiptFork {
    pub(super) account: i64,
    binding: String,
    principal: i64,
    session: String,
    stateless_history: Option<String>,
    intent: String,
    source_claim: String,
    retry_unknown: bool,
}

/// 只读定位有显式会话或历史证明的原 V2 工具组。@param pool 归属库。@param principal 入口主体。
/// @param session 原客户端会话。@param body 分支输入。@param key 本次请求摘要。
/// @param include_open 是否同时查在途及可尝试恢复的原轮。@return 唯一原归属。
pub(super) async fn receipt_fork(
    pool: &AnyPool,
    principal: i64,
    session: Option<&str>,
    body: &Value,
    key: &[u8; 32],
    include_open: bool,
) -> Result<Option<ReceiptFork>, AppError> {
    let Some(ids) = result_ids(body) else {
        return Ok(None);
    };
    if continuation_proof(body, &ids).is_none() {
        return Ok(None);
    }
    let tools = serde_json::to_string(&ids).expect("纯字符串集合可编码");
    let scopes: Vec<(i64, String, String, String)> = sqlx::query_as(
        "SELECT t.account_id,t.session_id,COALESCE(MIN(CASE WHEN t.tools NOT LIKE '#%' THEN t.binding END),''),
                COALESCE(MAX(CASE WHEN t.tools NOT LIKE '#%' THEN t.binding END),'') FROM tui_native_turns t
         JOIN accounts a ON a.id=t.account_id
         LEFT JOIN tui_stateless_turn_proofs p ON p.turn_id=t.id
         WHERE t.principal_id=$1 AND a.request_backend=$3
         AND (($2<>'' AND p.turn_id IS NULL AND t.session_id=$2)
             OR ($2='' AND p.turn_id IS NOT NULL))
         AND ((t.version=$4 AND $10=1 AND t.tools IN ($5,$6))
             OR ((t.version=$4 OR ($10=1 AND t.version IN ($7,$11,$12)))
             AND t.tools LIKE '#%' AND substr(t.tools,22,1)=CASE WHEN p.turn_id IS NULL THEN 'E' ELSE ':' END
             AND substr(t.tools,2,20)>$8 AND substr(t.tools,23)=$9))
         AND ($10=1 OR NOT EXISTS (SELECT 1 FROM tui_native_turns live WHERE live.account_id=t.account_id
             AND live.principal_id=t.principal_id AND live.session_id=t.session_id AND live.version=$4
             AND live.tools IN ($5,$6)))
         GROUP BY t.account_id,t.session_id LIMIT 2",
    )
    .bind(principal)
    .bind(session.unwrap_or(""))
    .bind(super::tui_backend::TUI_V2)
    .bind(TUI_V2_RECEIPT_VERSION)
    .bind(&tools)
    .bind(format!("!{tools}"))
    .bind(UNDELIVERED)
    .bind(format!("{:020}", now_ms()))
    .bind(tool_digest(&tools))
    .bind(i64::from(include_open))
    .bind(ORPHANED_WAITING)
    .bind(ORPHANED_UNKNOWN)
    .fetch_all(pool)
    .await?;
    match scopes.as_slice() {
        [] => Ok(None),
        [(account, stored_session, binding, last)] if binding == last => Ok(Some(ReceiptFork {
            account: *account,
            binding: binding.clone(),
            principal,
            session: stored_session.clone(),
            stateless_history: session
                .is_none()
                .then(|| history_key(body["messages"].as_array().expect("历史证明来自消息数组"))),
            intent: format!("fork:{}", hex::encode(key)),
            source_claim: format!("!{tools}"),
            retry_unknown: false,
        })),
        _ => Err(AppError::ServiceUnavailable("工具组归属有歧义".into())),
    }
}

impl ReceiptFork {
    /// 从本次请求自带的完整历史新建执行。@param account 本次已获准的账号。
    /// @param principal 本次令牌。@param session 可选的公开会话。@param key 请求摘要。
    /// @param body 已核验的完整历史。@return 独立生成身份。
    pub(super) fn from_history(
        account: i64,
        principal: i64,
        session: Option<&str>,
        key: &[u8; 32],
        body: &Value,
    ) -> Self {
        let group = result_ids(body).expect("完整历史含已核对的工具组");
        let tools = serde_json::to_string(&group).expect("纯字符串集合可编码");
        Self {
            account,
            binding: String::new(),
            principal,
            session: session.map_or_else(
                || {
                    Builder::from_random_bytes(key[..16].try_into().expect("摘要含 16 字节"))
                        .into_uuid()
                        .to_string()
                },
                str::to_owned,
            ),
            stateless_history: session
                .is_none()
                .then(|| history_key(body["messages"].as_array().expect("已核验的历史数组"))),
            intent: format!("fork:{}", hex::encode(key)),
            source_claim: format!("!{tools}"),
            retry_unknown: false,
        }
    }

    /// 允许新客户端请求使用完整历史接过已封存的未知生成。@return 独立分支凭证。
    pub(super) fn retry_unreadable(mut self) -> Self {
        self.retry_unknown = true;
        self
    }

    /// 消费原发送器的发送前分流证明。
    /// @param source_distinct 原进程已缺失、明确执行另一输入，或无在途认领且期望回执已推进。
    /// @return 保留本次独立提交防重的分支凭证。
    pub(super) fn after_source_rejection(mut self, source_distinct: bool) -> Self {
        if source_distinct {
            self.source_claim.clear();
        }
        self
    }

    /// 将已核验的历史用于本次获准的账号。@param account 本次执行账号。@return 独立分支凭证。
    pub(super) fn on_account(&self, account: i64) -> Self {
        let mut fork = self.clone();
        fork.account = account;
        fork.binding.clear();
        fork
    }

    /// 登记独立生成，保留父回执当前状态。@param pool 归属库。@param account 已授权账号。
    /// @param binding 当前绑定。@param owner 入口主体及会话。@return 分支生成的生命周期凭证。
    pub(super) async fn claim(
        &self,
        pool: AnyPool,
        account: i64,
        binding: &str,
        owner: (i64, Option<&str>),
    ) -> Result<NativeTurn, AppError> {
        let (principal, explicit) = owner;
        let session = &self.session;
        let stateless = self.stateless_history.is_some();
        if self.principal != principal || explicit != (!stateless).then_some(session.as_str()) {
            return Err(AppError::BadRequest(RECEIPT_MISMATCH.into()));
        }
        if self.account != account || !self.binding.is_empty() && self.binding != binding {
            return Err(AppError::TuiSenderUnavailable(
                "V2 独立历史绑定已更新".into(),
            ));
        }
        let intent_digest = tool_digest(&self.intent);
        let claimed_tools = format!("!{}", self.intent);
        let separator = if stateless { ":" } else { "E" };
        // 认领键跨账号保持一致。换号时也须在同一写入中核对原热轮是否仍持有提交权。
        let (latest, count): (String, i64) = sqlx::query_as(
            "SELECT COALESCE(MAX(tools || id),''),COUNT(*) FROM tui_native_turns
             WHERE principal_id=$1 AND session_id=$2 AND version IN ($3,$4,$5,$7)
               AND substr(tools,22,1)=$8 AND substr(tools,23)=$6",
        )
        .bind(principal)
        .bind(session)
        .bind(TUI_V2_RECEIPT_VERSION)
        .bind(UNDELIVERED)
        .bind(NATIVE_FORK_VERSION)
        .bind(&intent_digest)
        .bind(ORPHANED_UNKNOWN)
        .bind(separator)
        .fetch_one(&pool)
        .await?;
        let mut digest = Sha256::new();
        digest.update(self.intent.as_bytes());
        digest.update(principal.to_be_bytes());
        digest.update((session.len() as u64).to_be_bytes());
        digest.update(session.as_bytes());
        digest.update(latest.as_bytes());
        digest.update(count.to_be_bytes());
        let hash = digest.finalize();
        let id = Builder::from_random_bytes(hash[..16].try_into().expect("摘要含 16 字节"))
            .into_uuid()
            .to_string();
        let mut tx = pool.begin().await?;
        if let Some(source_tools) = self.source_claim.strip_prefix('!') {
            // 与原账号热续/恢复事务共同锁定同一原工具行，确保 PostgreSQL READ COMMITTED 与 SQLite WAL 下
            // 下一语句均在对方提交后的最新快照上判定互斥，消除并发双投窗口。
            sqlx::query(
                "UPDATE tui_native_turns SET version=version
                 WHERE principal_id=$1
                   AND (($2<>'' AND session_id=$2)
                        OR ($2='' AND EXISTS (SELECT 1 FROM tui_stateless_turn_proofs p WHERE p.turn_id=tui_native_turns.id)))
                   AND (tools IN ($3,$4)
                        OR (version IN ($5,$6,$7) AND tools LIKE '#%'
                            AND substr(tools,22,1) IN ('E',':') AND substr(tools,23)=$8))",
            )
            .bind(principal)
            .bind(if stateless { "" } else { session.as_str() })
            .bind(source_tools)
            .bind(&self.source_claim)
            .bind(ORPHANED_WAITING)
            .bind(ORPHANED_UNKNOWN)
            .bind(UNDELIVERED)
            .bind(tool_digest(source_tools))
            .execute(&mut *tx)
            .await?;
        }
        let inserted = sqlx::query(
            "INSERT INTO tui_native_turns (id,account_id,principal_id,session_id,binding,version,tools)
             SELECT $1,$2,$3,$4,$5,$6,$7 WHERE NOT EXISTS (SELECT 1 FROM tui_native_turns
                 WHERE principal_id=$3 AND (($15<>'' AND version=$16 AND tools=$15
                     AND (session_id=$4 OR ($14=':' AND EXISTS (SELECT 1 FROM tui_stateless_turn_proofs p WHERE p.turn_id=tui_native_turns.id))))
                     OR (session_id=$4 AND (tools=$7 OR (((version=$8 AND $13=0)
                             OR (version=$9 AND (account_id<>$2 OR binding=$12)))
                         AND substr(tools,2,20)>$10
                         AND substr(tools,22,1)=$14 AND substr(tools,23)=$11)))))
             ON CONFLICT(id) DO NOTHING",
        )
        .bind(&id)
        .bind(account)
        .bind(principal)
        .bind(session)
        .bind(binding)
        // V1 接手的是独立生成，待定状态不能被当成原生 V2 工具轮对账。
        .bind(if binding == NATIVE_FORK_BINDING {
            NATIVE_FORK_VERSION
        } else {
            TUI_V2_RECEIPT_VERSION
        })
        .bind(claimed_tools)
        .bind(ORPHANED_UNKNOWN)
        .bind(UNDELIVERED)
        .bind(format!("{:020}", now_ms()))
        .bind(intent_digest)
        .bind(NATIVE_FORK_BINDING)
        .bind(i64::from(self.retry_unknown))
        .bind(separator)
        .bind(&self.source_claim)
        .bind(TUI_V2_RECEIPT_VERSION)
        .execute(&mut *tx)
        .await?;
        if inserted.rows_affected() != 1 {
            return Err(AppError::Conflict(
                "原工具轮或本次历史分支仍待收口，请稍后重试".into(),
            ));
        }
        if let Some(history) = &self.stateless_history {
            sqlx::query("INSERT INTO tui_stateless_turn_proofs (turn_id,history,declarations) VALUES ($1,$2,'')")
                .bind(&id).bind(history).execute(&mut *tx).await?;
        }
        let live = LiveTurn::register(&id);
        tx.commit().await?;
        Ok(NativeTurn {
            pool,
            live: Some(live),
            id,
            previous_tools: Some(self.intent.clone()),
            fork: true,
            background_agents: Vec::new(),
            stateless_history: self.stateless_history.clone(),
            session_id: session.clone(),
            submitted: AtomicBool::new(false),
            upstream_pool: TurnPool::None,
            recovery: None,
            recovery_request_key: None,
            delivery: None,
            install_handoff: None,
        })
    }
}

/// 从登记定位原账号，供调度过滤。@param pool 数据库。@param owner 已认证主体与可选会话。
/// @param body 公开 Messages。@return 原账号；发送前仍需核对权限、版本、代次并认领。
pub(super) async fn continuation_account(
    pool: AnyPool,
    owner: (i64, Option<&str>),
    body: &Value,
) -> Result<Option<i64>, AppError> {
    if !has_result(body) {
        return Ok(None);
    }
    let returned = result_ids(body);
    let rejected = || AppError::BadRequest(RECEIPT_MISMATCH.into());
    if let Some(declared) = preceding_tool_ids(body)
        && returned.as_ref() != Some(&declared)
    {
        // 部分或重复回传也不能使已登记的整组工具走普通 V1 历史导入。
        for group in [Some(&declared), returned.as_ref()].into_iter().flatten() {
            let tools = serde_json::to_string(group).expect("纯字符串集合可编码");
            if terminal_receipt(&pool, &tools, None).await?.is_some()
                || has_registered_group(&pool, &tools).await?
            {
                return Err(rejected());
            }
        }
    }
    let Some(ids) = returned else {
        return Ok(None);
    };
    let (principal, explicit) = owner;
    let tools = serde_json::to_string(&ids).expect("纯字符串集合可编码");
    let claimed = format!("!{tools}");
    let candidates = sqlx::query_scalar::<_, i64>(
        "SELECT DISTINCT t.account_id
         FROM tui_native_turns t JOIN accounts a ON a.id=t.account_id
         LEFT JOIN tui_stateless_turn_proofs p ON p.turn_id=t.id
         WHERE a.request_backend=$5 AND t.version=$6
         AND t.principal_id=$1 AND t.tools IN ($2,$3)
         AND (($4='' AND p.turn_id IS NOT NULL) OR ($4<>'' AND t.session_id=$4 AND p.turn_id IS NULL))
         LIMIT 2",
    )
    .bind(principal)
    .bind(&tools)
    .bind(&claimed)
    .bind(explicit.unwrap_or(""))
    .bind(TUI_V2)
    .bind(TUI_V2_RECEIPT_VERSION)
    .fetch_all(&pool)
    .await?;
    if let Some(error) = terminal_receipt(&pool, &tools, Some(owner)).await? {
        return Err(error);
    }
    match candidates.as_slice() {
        [] => {
            // 已有归属的工具不能因为换头或换令牌而落回普通选号。
            if has_registered_group(&pool, &tools).await?
                || terminal_receipt(&pool, &tools, None).await?.is_some()
            {
                return Err(rejected());
            }
            Ok(None)
        }
        [account] => Ok(Some(*account)),
        _ => Err(AppError::ServiceUnavailable("工具组归属有歧义".into())),
    }
}

/// 仅定位提交未决或有退出记录的 V2 步骤。@param pool 归属库。@param principal 原令牌。
/// @param session 外部会话。@param body 完整回执。@return 仍须由原发送器出具证明的候选。
pub(super) async fn recovery_row(
    pool: &AnyPool,
    principal: i64,
    session: Option<&str>,
    body: &Value,
) -> Result<Option<ReceiptRow>, AppError> {
    let Some(ids) = result_ids(body) else {
        return Ok(None);
    };
    if preceding_tool_ids(body).as_ref() != Some(&ids) {
        return Ok(None);
    }
    let tools = serde_json::to_string(&ids).expect("纯字符串集合可编码");
    let query = format!(
        "SELECT {RECEIPT_COLUMNS} FROM tui_native_turns t JOIN accounts a ON a.id=t.account_id
         LEFT JOIN tui_stateless_turn_proofs p ON p.turn_id=t.id
         WHERE a.request_backend=$12 AND t.principal_id=$1
         AND ((t.version=$2 AND t.tools=$3) OR (t.version IN ($4,$5,$11) AND t.tools LIKE '#%'
             AND substr(t.tools,2,20)>$6 AND substr(t.tools,23)=$7))
         AND ((p.turn_id IS NULL AND $8<>'' AND t.session_id=$8)
             OR (p.turn_id IS NOT NULL AND $8='' AND p.history=$9 AND p.declarations=$10)) LIMIT 2"
    );
    let candidates = sqlx::query_as::<_, ReceiptRow>(&query)
        .bind(principal)
        .bind(TUI_V2_RECEIPT_VERSION)
        .bind(format!("!{tools}"))
        .bind(ORPHANED_WAITING)
        .bind(ORPHANED_UNKNOWN)
        .bind(format!("{:020}", now_ms()))
        .bind(tool_digest(&tools))
        .bind(session.unwrap_or(""));
    let (history, declarations) = continuation_proof(body, &ids).unwrap_or_default();
    let mut rows = candidates
        .bind(history)
        .bind(declarations)
        .bind(UNDELIVERED)
        .bind(TUI_V2)
        .fetch_all(pool)
        .await?;
    if rows.len() > 1 {
        return Err(AppError::ServiceUnavailable(
            "原工具轮的恢复记录有歧义".into(),
        ));
    }
    Ok(rows.pop())
}

impl ReceiptRow {
    /// 在原路由锁内生成只读预留。@param pool 数据库。@param account 原账号。@param binding 当前绑定。
    /// @param owner 当前主体与会话。@param body 已匹配的数据。@param request_key 可选请求重连摘要。
    /// @return 等待源端证明的预留。
    pub(super) fn pending(
        self,
        pool: AnyPool,
        account: i64,
        binding: &str,
        owner: (i64, Option<&str>),
        body: &Value,
        request_key: Option<&[u8; 32]>,
    ) -> Result<NativeTurn, AppError> {
        if self.principal_id != owner.0
            || (self.stateless == 0 && owner.1 != Some(self.session_id.as_str()))
        {
            return Err(AppError::BadRequest(RECEIPT_MISMATCH.into()));
        }
        if self.account_id != account || self.binding != binding {
            return Err(AppError::TuiSenderUnavailable(
                "V2 原轮环境代次待核对".into(),
            ));
        }
        let ids = result_ids(body).ok_or_else(|| AppError::BadRequest(RECEIPT_MISMATCH.into()))?;
        Ok(NativeTurn {
            pool,
            id: Uuid::new_v4().to_string(),
            previous_tools: Some(serde_json::to_string(&ids).unwrap()),
            fork: false,
            background_agents: if self.stateless == 0 {
                background_agent_hashes(body)
            } else {
                Vec::new()
            },
            stateless_history: if self.stateless != 0 {
                body["messages"].as_array().map(|m| history_key(m))
            } else {
                None
            },
            session_id: self.session_id.clone(),
            submitted: AtomicBool::new(false),
            upstream_pool: TurnPool::None,
            live: None,
            recovery: Some(self),
            recovery_request_key: request_key.copied(),
            delivery: None,
            install_handoff: None,
        })
    }
}

/// 只定位本次系统安装可交接的未认领工具组。@param pool 归属库。@param account 原账号。
/// @param owner 原主体与会话。@param body 完整回传。@param source_generation 目标接受的原绑定查询。@return 原绑定和源代次。
pub(super) async fn install_waiting_binding(
    pool: &AnyPool,
    account: i64,
    owner: (i64, Option<&str>),
    body: &Value,
    source_generation: impl FnOnce(&str) -> Option<u64>,
) -> Result<Option<(String, u64)>, AppError> {
    let Some(ids) = result_ids(body) else {
        return Ok(None);
    };
    let (principal, session) = owner;
    let tools = serde_json::to_string(&ids).expect("纯字符串集合可编码");
    let candidates = sqlx::query_scalar::<_, String>(
        "SELECT t.binding FROM tui_native_turns t
         LEFT JOIN tui_stateless_turn_proofs p ON p.turn_id=t.id
         WHERE t.account_id=$1 AND t.principal_id=$2 AND t.version=$3 AND t.tools=$4
         AND (($5='' AND p.turn_id IS NOT NULL) OR ($5<>'' AND t.session_id=$5 AND p.turn_id IS NULL))
         LIMIT 2",
    ).bind(account).bind(principal).bind(TUI_V2_RECEIPT_VERSION).bind(tools)
        .bind(session.unwrap_or("")).fetch_all(pool).await?;
    let [binding] = candidates.as_slice() else {
        return Ok(None);
    };
    Ok(source_generation(binding).map(|generation| (binding.clone(), generation)))
}

/// 认领受信的 V2 工具组或登记新 V2 请求（仅单元测试兼容包装）。
/// @param pool 数据库。@param account 账号。@param owner 真实主体与可选的客户端会话。
/// @param body 公开 Messages。@param binding 已核验代次。@param draining 是否只允许旧轮。
/// @return 生命周期凭证。
#[cfg(test)]
pub(super) async fn claim(
    pool: AnyPool,
    account: i64,
    owner: (i64, Option<&str>),
    body: &Value,
    binding: String,
    draining: bool,
) -> Result<NativeTurn, AppError> {
    claim_with_request_key(pool, account, owner, body, binding, draining, None).await
}

/// 认领受信的 V2 工具组或登记新 V2 请求，并按可选请求摘要与独立历史分叉建立双向原子互斥。
/// @param pool 数据库。@param account 账号。@param owner 真实主体与可选的客户端会话。
/// @param body 公开 Messages。@param binding 已核验代次。@param draining 是否只允许旧轮。
/// @param request_key 可选请求重连摘要，用于跨网关拦住“先分叉切号、后原账号热续”的双投竞争。
/// @return 生命周期凭证。
pub(super) async fn claim_with_request_key(
    pool: AnyPool,
    account: i64,
    owner: (i64, Option<&str>),
    body: &Value,
    binding: String,
    draining: bool,
    request_key: Option<&[u8; 32]>,
) -> Result<NativeTurn, AppError> {
    let (principal, explicit) = owner;
    let rejected = || AppError::BadRequest(RECEIPT_MISMATCH.into());
    let ids = result_ids(body);
    let returning_result = has_result(body);
    if draining && !returning_result {
        return Err(AppError::AdmissionLimited { retry_after: 1 });
    }
    if returning_result && ids.is_none() {
        return Err(rejected());
    }
    if let Some(explicit) = explicit {
        // 服务端登记的无头会话不能通过公开会话标识取得。
        let private = sqlx::query_scalar::<_, i64>(
            "SELECT COUNT(*) FROM tui_native_turns t
             JOIN tui_stateless_turn_proofs p ON p.turn_id=t.id
             WHERE t.account_id=$1 AND t.session_id=$2 AND t.version IN ($3,$4,$5,$6)",
        )
        .bind(account)
        .bind(explicit)
        .bind(TUI_V2_RECEIPT_VERSION)
        .bind(ORPHANED_WAITING)
        .bind(ORPHANED_UNKNOWN)
        .bind(UNDELIVERED)
        .fetch_one(&pool)
        .await?;
        if private != 0 {
            return Err(rejected());
        }
    }
    let next_history = if explicit.is_none() {
        let history = body["messages"].as_array().ok_or_else(rejected)?;
        Some(history_key(history))
    } else {
        None
    };
    if let Some(ids) = ids {
        let tools = serde_json::to_string(&ids).expect("纯字符串集合可编码");
        // 先拒绝同一归属内的工具组碰撞，再校验历史。正文或自报会话都不能独立取得归属。
        let candidates = sqlx::query(
            "SELECT t.id, t.session_id, p.history, p.declarations
             FROM tui_native_turns t LEFT JOIN tui_stateless_turn_proofs p ON p.turn_id=t.id
             WHERE t.account_id=$1 AND t.principal_id=$2 AND t.binding=$3 AND t.version=$4 AND t.tools=$5
             AND (($6='' AND p.turn_id IS NOT NULL) OR ($6<>'' AND t.session_id=$6 AND p.turn_id IS NULL))
             LIMIT 2",
        ).bind(account).bind(principal).bind(&binding).bind(TUI_V2_RECEIPT_VERSION).bind(&tools).bind(explicit.unwrap_or(""))
            .fetch_all(&pool).await?;
        if let Some(error) = terminal_receipt(&pool, &tools, Some(owner)).await? {
            return Err(error);
        }
        if let [row] = candidates.as_slice() {
            if explicit.is_none() {
                let (history, declarations) =
                    continuation_proof(body, &ids).ok_or_else(rejected)?;
                if row.try_get::<String, _>("history")? != history
                    || row.try_get::<String, _>("declarations")? != declarations
                {
                    return Err(AppError::TuiReceiptChanged(RECEIPT_MISMATCH.into()));
                }
            }
            let id: String = row.try_get("id")?;
            let session_id: String = row.try_get("session_id")?;
            // CAS 生效时，对账需要识别本轮的活跃持有者。
            let live = LiveTurn::register(&id);
            let (fork_claim, fork_digest, fork_separator, now_marker) =
                fork_mutex_params(request_key, explicit);
            let mut tx = pool.begin().await?;
            // 先在事务内锁定原工具行，再在独立语句的 post-lock 快照上执行互斥检查与 CAS，
            // 确保 PostgreSQL READ COMMITTED 下与 ReceiptFork::claim 严格串行，零并发双投。
            sqlx::query("UPDATE tui_native_turns SET version=version WHERE id=$1")
                .bind(&id)
                .execute(&mut *tx)
                .await?;
            let claimed = sqlx::query(
                "UPDATE tui_native_turns SET tools=$1
                 WHERE id=$2 AND tools=$3
                   AND ($4='' OR NOT EXISTS (
                       SELECT 1 FROM tui_native_turns f
                       WHERE f.principal_id=$5
                         AND ($6='' OR f.session_id=$6)
                         AND (f.tools=$4
                              OR (f.version IN ($7,$8,$9,$10)
                                  AND f.tools LIKE '#%'
                                  AND substr(f.tools,2,20)>$11
                                  AND substr(f.tools,22,1)=$12
                                  AND substr(f.tools,23)=$13))
                   ))",
            )
            .bind(format!("!{tools}"))
            .bind(&id)
            .bind(&tools)
            .bind(&fork_claim)
            .bind(principal)
            .bind(explicit.unwrap_or(""))
            .bind(TUI_V2_RECEIPT_VERSION)
            .bind(NATIVE_FORK_VERSION)
            .bind(UNDELIVERED)
            .bind(ORPHANED_UNKNOWN)
            .bind(&now_marker)
            .bind(fork_separator)
            .bind(&fork_digest)
            .execute(&mut *tx)
            .await?;
            if claimed.rows_affected() != 1 {
                let conflict = has_conflicting_fork(
                    &mut tx,
                    principal,
                    explicit,
                    &fork_claim,
                    &fork_digest,
                    fork_separator,
                    &now_marker,
                )
                .await?;
                // 本次 CAS 影响 0 行、无业务写入；显式提交空锁事务以保持与单句提交一致的触发器可见性。
                tx.commit().await?;
                if conflict {
                    return Err(AppError::Conflict(
                        "原工具轮或本次历史分支仍待收口，请稍后重试".into(),
                    ));
                }
                // 抢占中的原回执仍由原请求持有，由调用方复查本归属的恢复或终态。
                return Err(AppError::TuiReceiptChanged(RECEIPT_MISMATCH.into()));
            }
            tx.commit().await?;
            return Ok(NativeTurn {
                pool,
                live: Some(live),
                id,
                previous_tools: Some(tools),
                fork: false,
                background_agents: if explicit.is_some() {
                    background_agent_hashes(body)
                } else {
                    Vec::new()
                },
                stateless_history: next_history,
                session_id,
                submitted: AtomicBool::new(false),
                upstream_pool: TurnPool::None,
                recovery: None,
                recovery_request_key: None,
                delivery: None,
                install_handoff: None,
            });
        }
        if !candidates.is_empty() {
            return Err(AppError::ServiceUnavailable("候选工具组归属有歧义".into()));
        }
        return Err(AppError::TuiReceiptChanged(RECEIPT_MISMATCH.into()));
    }
    let id = Uuid::new_v4().to_string();
    let session_id = explicit.unwrap_or(&id).to_owned();
    let mut tx = pool.begin().await?;
    sqlx::query(
        "INSERT INTO tui_native_turns (id,account_id,principal_id,session_id,binding,version,tools)
        VALUES ($1,$2,$3,$4,$5,$6,'')",
    )
    .bind(&id)
    .bind(account)
    .bind(principal)
    .bind(&session_id)
    .bind(&binding)
    .bind(TUI_V2_RECEIPT_VERSION)
    .execute(&mut *tx)
    .await?;
    if let Some(history) = &next_history {
        sqlx::query("INSERT INTO tui_stateless_turn_proofs (turn_id,history,declarations) VALUES ($1,$2,'')")
            .bind(&id).bind(history).execute(&mut *tx).await?;
    }
    let live = LiveTurn::register(&id);
    tx.commit().await?;
    Ok(NativeTurn {
        pool,
        live: Some(live),
        id,
        previous_tools: None,
        fork: false,
        background_agents: Vec::new(),
        stateless_history: next_history,
        session_id,
        submitted: AtomicBool::new(false),
        upstream_pool: TurnPool::None,
        recovery: None,
        recovery_request_key: None,
        delivery: None,
        install_handoff: None,
    })
}

impl Drop for NativeTurn {
    fn drop(&mut self) {
        let Some(live) = self.live.take() else {
            return;
        };
        if !self.submitted.load(Ordering::Acquire)
            && let Ok(runtime) = Handle::try_current()
        {
            if let Some(delivery) = self.delivery.take() {
                delivery.revoke_mutation();
            }
            let (pool, id, previous) = (
                self.pool.clone(),
                self.id.clone(),
                self.previous_tools.take(),
            );
            let fork = self.fork;
            runtime.spawn(async move {
                // 归还完成前保留存活凭证，避免对账把未提交的认领标记为未知投递。
                let _live = live;
                if let Err(error) = release_open_turn(&pool, &id, previous.as_deref(), fork).await {
                    warn!(%error,"未提交的候选工具轮待对账");
                }
            });
        }
    }
}

async fn release_open_turn(
    pool: &AnyPool,
    id: &str,
    previous: Option<&str>,
    fork: bool,
) -> Result<(), AppError> {
    if let (Some(tools), false) = (previous, fork) {
        sqlx::query("UPDATE tui_native_turns SET tools=$1 WHERE id=$2 AND tools=$3")
            .bind(tools)
            .bind(id)
            .bind(format!("!{tools}"))
            .execute(pool)
            .await?;
    } else {
        sqlx::query("DELETE FROM tui_native_turns WHERE id=$1 AND tools=$2")
            .bind(id)
            .bind(previous.map_or_else(String::new, |intent| format!("!{intent}")))
            .execute(pool)
            .await?;
    }
    Ok(())
}

impl NativeTurn {
    /// 读取池保护关联的原轮。@return 当前唯一原轮 ID。
    pub(super) fn pool_turn_id(&self) -> &str {
        &self.id
    }

    /// 标记原轮已经绑定持久上游池。@return 无。
    pub(super) fn mark_pool_bound(&mut self) {
        self.upstream_pool = TurnPool::Pooled;
    }

    /// 记录新轮采用普通身份，成功交付后才清理旧遥测映射。
    /// @param account 发送账号。@param principal 入口主体。@return 无。
    pub(super) fn mark_unpooled(&mut self, account: i64, principal: i64) {
        self.upstream_pool = TurnPool::Unpooled {
            account,
            principal,
            started_ms: now_ms(),
        };
    }

    /// 固定被认领的安装前驱。@param generation 原代次。@param target 目标绑定。@return 带交接范围的原轮。
    pub(super) fn with_install_handoff(mut self, generation: u64, target: String) -> Self {
        self.install_handoff = Some((generation, target));
        self
    }

    /// 给受信 sender 提供旧检查点代次。@return 仅安装交接轮具有的代次。
    pub(super) fn receipt_generation(&self) -> Option<u64> {
        self.install_handoff.as_ref().map(|(generation, _)| *generation)
    }

    /// 将已获准的 V2 工具续轮关联到真实响应读者。@return 持久交付状态。
    pub(super) fn track_delivery(&mut self) -> Arc<Delivery> {
        let until = now_ms().saturating_add(BINDING_TTL_MS);
        let separator = if self.stateless_history.is_none() {
            'E'
        } else {
            ':'
        };
        let marker = format!(
            "#{until:020}{separator}{}",
            tool_digest(self.previous_tools.as_ref().expect("已认领的工具组"))
        );
        let delivery = Arc::new(Delivery {
            pool: self.pool.clone(),
            id: self.id.clone(),
            marker,
            open: self.open_tools(),
            verified: AtomicBool::new(false),
            retired: AtomicBool::new(false),
            next_tools: OnceLock::new(),
        });
        self.delivery = Some(delivery.clone());
        delivery
    }

    /// 判断当前预留是否待核验旧轮恢复。@return 是否持有待替换的恢复行。
    pub(super) fn has_pending_recovery(&self) -> bool {
        self.recovery.is_some()
    }

    /// 凭原发送器的冷恢复预留，或已结束旧轮在同绑定存活进程上的热续轮预留替换原步骤。
    /// @param recovered 原绑定发送器的冷恢复独立证明。
    /// @param live_continuation 原绑定发送器确认原进程存活且未消费该工具回执时的热续轮证明。
    /// @return 唯一替代轮凭证。旧响应观察器即使迟到也只持旧行 ID。
    pub(super) async fn confirm_recovery(
        &mut self,
        recovered: bool,
        live_continuation: bool,
    ) -> Result<(), AppError> {
        let Some(row) = self.recovery.as_ref() else {
            return Ok(());
        };
        // 原请求仍在当前进程存活，或已生成未送达终态回复（UNDELIVERED）时，仍必须依赖冷恢复证明。
        // 仅当旧网关请求已退出（例如 send 阶段隧道 502 断链未送达远端）且同绑定发送器确认原存活进程
        // 仍在等待该组工具回执（kind=continuation）时，才允许通过下方原子 CAS 接管热续轮，
        // 避免 204(continuation)->503->cancel 永久死锁并保留原热会话缓存。
        let can_reclaim_live =
            live_continuation && !is_turn_live(&row.id) && row.version != UNDELIVERED;
        if !recovered && !can_reclaim_live {
            warn!(
                account_id = row.account_id,
                previous_turn_id = %row.id,
                previous_version = %row.version,
                live = is_turn_live(&row.id),
                live_continuation,
                "拒绝替换待恢复 V2 工具轮：缺少冷恢复证明且不满足已退场旧轮活体热续条件"
            );
            return Err(AppError::ServiceUnavailable(
                "原步骤仍在交付，请稍后接回".into(),
            ));
        }
        let explicit = (row.stateless == 0).then_some(row.session_id.as_str());
        let (fork_claim, fork_digest, fork_separator, now_marker) =
            fork_mutex_params(self.recovery_request_key.as_ref(), explicit);
        let mut tx = self.pool.begin().await?;
        // 与 ReceiptFork::claim 共同锁定原待恢复行，保证冷恢复与旧轮热接管均受同一跨网关双向分叉互斥保护。
        sqlx::query("UPDATE tui_native_turns SET version=version WHERE id=$1")
            .bind(&row.id)
            .execute(&mut *tx)
            .await?;
        let inserted = sqlx::query(
            "INSERT INTO tui_native_turns(id,account_id,principal_id,session_id,binding,version,tools)
             SELECT $1,account_id,principal_id,session_id,binding,$2,$3 FROM tui_native_turns
             WHERE id=$4 AND binding=$5 AND tools=$6 AND version=$7
               AND ($8='' OR NOT EXISTS (
                   SELECT 1 FROM tui_native_turns f
                   WHERE f.principal_id=$9
                     AND ($10='' OR f.session_id=$10)
                     AND (f.tools=$8
                          OR (f.version IN ($11,$12,$13,$14)
                              AND f.tools LIKE '#%'
                              AND substr(f.tools,2,20)>$15
                              AND substr(f.tools,22,1)=$16
                              AND substr(f.tools,23)=$17))
               ))",
        )
        .bind(&self.id)
        .bind(TUI_V2_RECEIPT_VERSION)
        .bind(self.open_tools())
        .bind(&row.id)
        .bind(&row.binding)
        .bind(&row.tools)
        .bind(&row.version)
        .bind(&fork_claim)
        .bind(row.principal_id)
        .bind(explicit.unwrap_or(""))
        .bind(TUI_V2_RECEIPT_VERSION)
        .bind(NATIVE_FORK_VERSION)
        .bind(UNDELIVERED)
        .bind(ORPHANED_UNKNOWN)
        .bind(&now_marker)
        .bind(fork_separator)
        .bind(&fork_digest)
        .execute(&mut *tx)
        .await?;
        if inserted.rows_affected() != 1 {
            if has_conflicting_fork(
                &mut tx,
                row.principal_id,
                explicit,
                &fork_claim,
                &fork_digest,
                fork_separator,
                &now_marker,
            )
            .await?
            {
                return Err(AppError::Conflict(
                    "原工具轮或本次历史分支仍待收口，请稍后重试".into(),
                ));
            }
            return Err(AppError::AdmissionLimited { retry_after: 1 });
        }
        sqlx::query("UPDATE tui_stateless_turn_proofs SET turn_id=$1 WHERE turn_id=$2")
            .bind(&self.id)
            .bind(&row.id)
            .execute(&mut *tx)
            .await?;
        let removed =
            sqlx::query("DELETE FROM tui_native_turns WHERE id=$1 AND tools=$2 AND version=$3")
                .bind(&row.id)
                .bind(&row.tools)
                .bind(&row.version)
                .execute(&mut *tx)
                .await?;
        if removed.rows_affected() != 1 {
            return Err(AppError::AdmissionLimited { retry_after: 1 });
        }
        // 冷续替换发生在准备之后，先登记新 ID，确保提交可见时对账能识别本进程的持有者。
        let live = LiveTurn::register(&self.id);
        tx.commit().await?;
        self.live = Some(live);
        self.recovery = None;
        self.recovery_request_key = None;
        Ok(())
    }

    /// 准备失败时，在返回公开错误前归还仍未提交的工具轮。@return 持久归还结果。
    pub(super) async fn release_rejected_prepare(mut self) -> Result<(), AppError> {
        if self.recovery.is_none() {
            self.release_tui_before_model().await?;
            // 后续合法认领可能重用同一行和工具组，归还后析构不能再修改它。
            self.live = None;
        }
        Ok(())
    }

    /// 在 Sender 确认工具尚未交付时归还原回执。@return 已条件恢复原可领状态。
    pub(super) async fn release_tui_before_model(&self) -> Result<(), AppError> {
        if let Some(delivery) = &self.delivery {
            // 在删除 !fork 或归还原轮占位前先撤销共享 Delivery 的写库权，避免并发复领同 ID 后被迟到回调误覆写。
            delivery.revoke_mutation();
        }
        release_open_turn(&self.pool, &self.id, self.previous_tools.as_deref(), self.fork).await
    }

    /// 标记本次是否认领了旧工具组。@return 是否必须保留原账号。
    pub(super) fn owns_continuation(&self) -> bool {
        !self.fork && self.previous_tools.is_some()
    }

    /// 返回无客户端会话时冻结的服务端会话。@return 已登记的 UUID 或空值。
    pub(super) fn stateless_session(&self) -> Option<&str> {
        self.stateless_history
            .as_ref()
            .map(|_| self.session_id.as_str())
    }

    /// 进入上游提交边界，原轮由响应收口。@return 无。
    pub(super) fn mark_submitted(&self) {
        self.submitted.store(true, Ordering::Release);
    }

    /// 核对当前生成是否进入提交边界。@return 是否已发起提交。
    pub(super) fn submitted(&self) -> bool {
        self.submitted.load(Ordering::Acquire)
    }

    fn open_tools(&self) -> String {
        self.previous_tools
            .as_ref()
            .map_or_else(String::new, |tools| format!("!{tools}"))
    }

    /// 收口已返回的明确 HTTP 拒绝。@return 记录后的结果。
    pub(super) async fn retire_rejection(&mut self) -> Result<(), AppError> {
        self.background_agents.clear();
        if matches!(self.upstream_pool, TurnPool::Unpooled { .. }) {
            self.upstream_pool = TurnPool::None;
        }
        if self.fork {
            // 独立分叉收到明确 HTTP 4xx（如 429/403）时模型未执行任何生成，先撤销已共享 Delivery 的封存权
            // 再释放本次 !fork 占位而不落 1 小时终态摘要，避免原账号恢复重试误报 409 或旧回调覆写新认领。
            self.release_tui_before_model().await?;
            self.delivery = None;
            self.live = None;
            return Ok(());
        }
        self.delivery = None;
        self.finish(Some((Vec::new(), None))).await
    }

    async fn finish(
        &mut self,
        observed: Option<(Vec<String>, Option<String>)>,
    ) -> Result<(), AppError> {
        let Some((tools, declarations)) = observed else {
            return Ok(());
        };
        if !tools.is_empty() && self.stateless_history.is_some() && declarations.is_none() {
            return Ok(());
        }
        let open = self.open_tools();
        let mut tx = self.pool.begin().await?;
        if matches!(self.upstream_pool, TurnPool::Pooled) {
            let lifetime = if tools.is_empty() && self.background_agents.is_empty() {
                ACTOR_PARK_MS
            } else {
                BINDING_TTL_MS
            };
            tui_session_pool::protect(&mut tx, &self.id, &open, now_ms().saturating_add(lifetime))
                .await?;
        }
        if let Some(previous) = &self.previous_tools {
            // 已交付 V2 回执保留持久摘要，防止重启后再次认领。
            let until = now_ms().saturating_add(BINDING_TTL_MS);
            // 使用既有分隔位标记显式会话，旧版本仍可按同一偏移读取期限和摘要。
            let separator = if self.stateless_history.is_none() {
                'E'
            } else {
                ':'
            };
            let marker = format!("#{until:020}{separator}{}", tool_digest(previous));
            if self.delivery.is_none() || !tools.is_empty() {
                let terminal_id = Uuid::new_v4().to_string();
                let marked = sqlx::query(
                    "INSERT INTO tui_native_turns (id,account_id,principal_id,session_id,binding,version,tools)
                     SELECT $1,account_id,principal_id,session_id,binding,version,$2 FROM tui_native_turns
                     WHERE id=$3 AND tools=$4",
                )
                .bind(&terminal_id)
                .bind(marker)
                .bind(&self.id)
                .bind(&open)
                .execute(&mut *tx)
                .await?;
                if marked.rows_affected() == 1 && self.stateless_history.is_some() {
                    // 后续工具需要更新原行的历史。终态保留先前的历史证明供同一客户端核对。
                    sqlx::query(
                        "INSERT INTO tui_stateless_turn_proofs (turn_id,history,declarations)
                         SELECT $1,history,declarations FROM tui_stateless_turn_proofs WHERE turn_id=$2",
                    )
                    .bind(terminal_id).bind(&self.id).execute(&mut *tx).await?;
                }
            }
            for hint in &self.background_agents {
                // 只给已收口的原工具回执保留路由线索，不改变源端的代次或工具授权。
                let agent_turn = Uuid::new_v4().to_string();
                sqlx::query(
                    "INSERT INTO tui_native_turns (id,account_id,principal_id,session_id,binding,version,tools)
                     SELECT $1,t.account_id,t.principal_id,t.session_id,t.binding,t.version,$2
                     FROM tui_native_turns t WHERE t.id=$3 AND t.tools=$4
                     AND (SELECT COUNT(*) FROM tui_native_turns a
                          WHERE a.account_id=t.account_id AND a.tools LIKE '#%'
                          AND substr(a.tools,22,1)='A' AND substr(a.tools,2,20)>$5)<$6",
                )
                .bind(&agent_turn)
                .bind(format!("#{until:020}A{hint}"))
                .bind(&self.id)
                .bind(&open)
                .bind(format!("{:020}", now_ms()))
                .bind(BACKGROUND_AGENT_LIMIT as i64)
                .execute(&mut *tx)
                .await?;
                if matches!(self.upstream_pool, TurnPool::Pooled) {
                    tui_session_pool::retain_agent(&mut tx, &self.id, &agent_turn, until).await?;
                }
            }
        }
        if tools.is_empty()
            && let Some(delivery) = &self.delivery
        {
            // 原响应已经结束，外部读者仍可能只拿到了一部分。沿用原行保留无头会话的依据。
            sqlx::query("UPDATE tui_native_turns SET tools=$1,version=$2 WHERE id=$3 AND tools=$4")
                .bind(&delivery.marker)
                .bind(UNDELIVERED)
                .bind(&self.id)
                .bind(&open)
                .execute(&mut *tx)
                .await?;
        } else if tools.is_empty() {
            sqlx::query("DELETE FROM tui_native_turns WHERE id=$1 AND tools=$2")
                .bind(&self.id)
                .bind(&open)
                .execute(&mut *tx)
                .await?;
        } else {
            if let (Some(history), Some(declarations)) = (&self.stateless_history, declarations) {
                sqlx::query("UPDATE tui_stateless_turn_proofs SET history=$1,declarations=$2 WHERE turn_id=$3")
                    .bind(history).bind(declarations).bind(&self.id).execute(&mut *tx).await?;
            }
            sqlx::query("UPDATE tui_native_turns SET tools=$1,binding=COALESCE($2,binding) WHERE id=$3 AND tools=$4")
                .bind(serde_json::to_string(&tools).expect("纯字符串集合可编码"))
                .bind(self.install_handoff.as_ref().map(|(_, binding)| binding.as_str()))
                .bind(&self.id)
                .bind(&open)
                .execute(&mut *tx)
                .await?;
        }
        tx.commit().await?;
        if let TurnPool::Unpooled {
            account,
            principal,
            started_ms,
        } = self.upstream_pool
            && let Err(error) = tui_session_pool::retire_before_unpooled_turn(
                &self.pool,
                account,
                principal,
                &self.session_id,
                started_ms,
            )
            .await
        {
            // 映射清理失败时已经保存本轮的交付事实，客户端继续收到原响应。
            tracing::warn!(account_id = account, %error, "V2 旧遥测映射清理失败");
        }
        if let Some(delivery) = &self.delivery {
            if !tools.is_empty() {
                let _ = delivery
                    .next_tools
                    .set(serde_json::to_string(&tools).expect("已排序的工具 ID"));
            }
            delivery.verified.store(true, Ordering::Release);
        }
        self.live = None;
        Ok(())
    }

    /// 在已开始交付 V2 工具的流上登记切换保护。@param response 原响应。@param codings 原编码。
    /// @param cutover 本次公开请求的切换信号。@return 原样输出的受观察响应。
    pub(super) fn observe_v2_response(
        self,
        response: Response,
        codings: &[String],
        cutover: Option<InferenceCutover>,
    ) -> Response {
        self.observe_response(response, codings, cutover, true)
    }

    /// 核销切到 V1 的独立生成。V1 自己处理后续工具历史。
    /// @param response V1 的实际响应。@param codings 响应编码。@return 保持字节的受观察响应。
    pub(super) fn observe_native_fork_response(
        self,
        response: Response,
        codings: &[String],
    ) -> Response {
        self.observe_response(response, codings, None, false)
    }

    fn observe_response(
        self,
        response: Response,
        codings: &[String],
        cutover: Option<InferenceCutover>,
        retain_tools: bool,
    ) -> Response {
        if !self.submitted.load(Ordering::Acquire) || !response.status().is_success() {
            return response;
        }
        let (parts, body) = response.into_parts();
        let mut capture = UsageCapture::native_turn(self.stateless_history.is_some());
        capture.configure_codings(codings);
        let stream = unfold(
            (body, Some((self, capture)), cutover),
            move |(mut body, mut info, cutover)| async move {
                let frame = body.frame().await;
                if let Some((_, capture)) = info.as_mut()
                    && let Some(Ok(frame)) = frame.as_ref()
                    && let Some(data) = frame.data_ref()
                    && !capture.observe_native(data)
                {
                    // 观察已不可恢复，释放解码状态和计量缓冲，原响应帧继续交付。
                    info = None;
                }
                if let Some(signal) = cutover.as_ref()
                    && info
                        .as_mut()
                        .is_some_and(|(_, capture)| capture.native_tools_started())
                {
                    // 先登记保护再转发首个工具事件，避免维护只交付半个工具组。
                    signal.protect_tui();
                }
                let finished = match &frame {
                    Some(Ok(_)) => {
                        body.is_end_stream()
                            || info
                                .as_mut()
                                .is_some_and(|(_, capture)| capture.native_stopped())
                    }
                    None => true,
                    Some(Err(_)) => {
                        // 原流报错时立即释放旁路，并保留未知轮次供对账。
                        info = None;
                        false
                    }
                };
                if finished && let Some((mut turn, capture)) = info.take() {
                    let terminal = capture.native_terminal().map(|terminal| {
                        if retain_tools {
                            terminal
                        } else {
                            (Vec::new(), None)
                        }
                    });
                    if let Err(error) = turn.finish(terminal).await {
                        return Some((Err(axum::Error::new(error)), (body, None, cutover)));
                    }
                }
                frame.map(|frame| (frame, (body, info, cutover)))
            },
        );
        Response::from_parts(parts, Body::new(StreamBody::new(stream)))
    }
}

#[cfg(test)]
mod tests {
    use axum::body::Bytes;
    use futures_util::stream::iter;
    use serde_json::json;
    use sha2::{Digest, Sha256};
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use std::io::Error;

    use super::{
        Body, BodyExt, Ordering, Response, TUI_V2_RECEIPT_VERSION, Value, active_agent_account,
        active_session_account, active_session_accounts, awaiting_v2_tools, claim,
        continuation_account, install_waiting_binding, is_turn_live, occupied_v2, prune_terminal,
    };
    use crate::error::AppError;
    use crate::service::request_body_codec::REQUEST_BODY_LIMIT;
    use crate::service::request_session::claude_explicit_key;
    use crate::service::v3_scheduling::now_ms;
    use crate::store::db::migrate;

    fn sse(value: Value) -> Bytes {
        Bytes::from(format!("data: {value}\n\n"))
    }

    /// 原回执提交后，池空或池状态查询失败时终帧继续交付。@return 无。
    #[tokio::test]
    async fn v2_unpooled_terminal_survives_empty_pool_write_lock_and_lookup_error() {
        use std::sync::Arc;
        use std::sync::atomic::AtomicBool;
        use std::time::Duration;
        use tokio::sync::Notify;
        use tokio::time::timeout;
        use uuid::Uuid;

        #[derive(Default)]
        struct ReceiptCommit {
            armed: AtomicBool,
            observed: Notify,
            resume: Notify,
        }

        install_default_drivers();
        let path = std::env::temp_dir().join(format!("v2-unpooled-{}.sqlite", Uuid::new_v4()));
        let url = format!("sqlite://{}?mode=rwc", path.display());
        let gate = Arc::new(ReceiptCommit::default());
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .after_release({
                let gate = gate.clone();
                move |connection, _| {
                    let gate = gate.clone();
                    Box::pin(async move {
                        if gate.armed.load(Ordering::Acquire)
                            && sqlx::query_scalar::<_, i64>("SELECT COUNT(*) FROM tui_native_turns")
                                .fetch_one(connection)
                                .await?
                                == 0
                            && gate.armed.swap(false, Ordering::AcqRel)
                        {
                            // 单一连接归还前，确认真正的回执事务已写完。
                            gate.observed.notify_one();
                            gate.resume.notified().await;
                        }
                        Ok(true)
                    })
                }
            })
            .connect(&url)
            .await
            .unwrap();
        sqlx::query("PRAGMA journal_mode=WAL")
            .execute(&pool)
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        sqlx::query("INSERT INTO accounts(id,email,token,device_id,request_backend) VALUES(1,'pool@example.invalid','synthetic','fixture','tui_v2')")
            .execute(&pool).await.unwrap();
        let separate = AnyPoolOptions::new()
            .max_connections(1)
            .connect(&url)
            .await
            .unwrap();
        let mut writer = separate.acquire().await.unwrap();
        let input = json!({"messages":[{"role":"user","content":"合成普通请求"}]});
        let session = Uuid::new_v4().to_string();
        for lookup_fails in [false, true] {
            let mut turn = claim(
                pool.clone(),
                1,
                (1, Some(&session)),
                &input,
                "fixture:1".into(),
                false,
            )
            .await
            .unwrap();
            turn.mark_unpooled(1, 1);
            turn.mark_submitted();
            let stop = sse(json!({"type":"message_stop"}));
            let frames = [
                sse(
                    json!({"type":"message_start","message":{"usage":{"input_tokens":1,"output_tokens":0}}}),
                ),
                sse(
                    json!({"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}),
                ),
                stop.clone(),
            ];
            let response = Response::new(Body::from_stream(iter(
                frames.into_iter().map(Ok::<_, Error>),
            )));
            let mut body = turn.observe_v2_response(response, &[], None).into_body();
            for _ in 0..2 {
                assert!(body.frame().await.unwrap().unwrap().is_data());
            }
            gate.armed.store(true, Ordering::Release);
            let mut terminal = tokio::spawn(async move {
                let bytes = body.frame().await.unwrap().unwrap().into_data().unwrap();
                assert!(body.frame().await.is_none());
                bytes
            });
            timeout(Duration::from_secs(5), gate.observed.notified())
                .await
                .unwrap();
            if lookup_fails {
                sqlx::query(
                    "ALTER TABLE tui_upstream_pool_bindings RENAME TO unavailable_test_bindings",
                )
                .execute(&mut *writer)
                .await
                .unwrap();
            } else {
                sqlx::query("BEGIN IMMEDIATE")
                    .execute(&mut *writer)
                    .await
                    .unwrap();
                let rows: i64 =
                    sqlx::query_scalar("SELECT COUNT(*) FROM tui_upstream_pool_bindings")
                        .fetch_one(&mut *writer)
                        .await
                        .unwrap();
                assert_eq!(rows, 0);
            }
            gate.resume.notify_one();
            let delivered = timeout(Duration::from_secs(2), &mut terminal).await;
            if !lookup_fails {
                sqlx::query("ROLLBACK").execute(&mut *writer).await.unwrap();
            }
            assert_eq!(delivered.unwrap().unwrap(), stop);
        }
        drop(writer);
        separate.close().await;
        pool.close().await;
        std::fs::remove_file(path).unwrap();
    }

    /// 并发或完成后的分叉只核销自己的输入，父原组仍可领用。
    #[tokio::test]
    async fn receipt_fork_keeps_the_parent_claim_and_deduplicates_its_own_intent() {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        sqlx::query("INSERT INTO accounts(id,name,email,token,device_id,request_backend)
                     VALUES(1,'one','one@test.invalid','fixture','one','tui_v2'),
                           (2,'two','two@test.invalid','fixture','two','native293')",
        )
        .execute(&pool)
        .await
        .unwrap();
        let group = r#"["tool_a"]"#;
        let parent = json!({"messages":[{"role":"user","content":"原问题"},
            {"role":"assistant","content":[{"type":"tool_use","id":"tool_a","name":"Read","input":{}}]},
            {"role":"user","content":[{"type":"tool_result","tool_use_id":"tool_a","content":"完成"}]}]});
        let mut child = parent.clone();
        child["messages"][2]["content"]
            .as_array_mut()
            .unwrap()
            .push(json!({"type":"text","text":"子问题"}));
        sqlx::query("INSERT INTO tui_native_turns VALUES('original',1,7,'scope','binding',$1,$2)")
            .bind(TUI_V2_RECEIPT_VERSION)
            .bind(group)
            .execute(&pool)
            .await
            .unwrap();
        for (principal, session) in [(8, "scope"), (7, "sibling")] {
            assert!(
                super::receipt_fork(&pool, principal, Some(session), &child, &[1; 32], true)
                    .await
                    .unwrap()
                    .is_none()
            );
        }
        let owner = (7, Some("scope"));
        assert!(
            super::receipt_fork(&pool, 7, Some("scope"), &child, &[2; 32], false)
                .await
                .unwrap()
                .is_none()
        );
        assert_eq!(
            continuation_account(pool.clone(), owner, &child)
                .await
                .unwrap(),
            Some(1)
        );
        let fork = super::receipt_fork(&pool, 7, Some("scope"), &child, &[1; 32], true)
            .await.unwrap().unwrap();
        for (account, binding, owner) in [
            (2, "binding", owner), (1, "changed", owner), (1, "binding", (8, Some("scope"))),
        ] {
            assert!(fork.claim(pool.clone(), account, binding, owner).await.is_err());
        }
        let first = fork.claim(pool.clone(), 1, "binding", owner).await.unwrap();
        let first_id = first.pool_turn_id().to_owned();
        assert!(is_turn_live(&first_id));
        assert!(!first.owns_continuation());
        assert!(matches!(
            fork.claim(pool.clone(), 1, "binding", owner).await,
            Err(AppError::Conflict(_))
        ));
        let backup = super::ReceiptFork::from_history(2, 7, Some("scope"), &[1; 32], &child);
        assert!(
            backup
                .claim(pool.clone(), 2, super::NATIVE_FORK_BINDING, owner)
                .await
                .is_err()
        );
        first.release_rejected_prepare().await.unwrap();
        assert!(!is_turn_live(&first_id));
        let mut rejected = backup
            .claim(pool.clone(), 2, super::NATIVE_FORK_BINDING, owner)
            .await
            .unwrap();
        rejected.mark_submitted();
        rejected.retire_rejection().await.unwrap();
        let mut first = fork.claim(pool.clone(), 1, "binding", owner).await.unwrap();
        let delivery = first.track_delivery();
        first.mark_submitted();
        first.finish(Some((Vec::new(), None))).await.unwrap();
        delivery.acknowledge().await.unwrap();
        let repeated = fork.claim(pool.clone(), 1, "binding", owner).await.unwrap();
        assert_ne!(repeated.id, first.id);
        assert!(fork.claim(pool.clone(), 1, "binding", owner).await.is_err());
        repeated.release_rejected_prepare().await.unwrap();
        let mut original = claim(pool.clone(), 1, owner, &parent, "binding".into(), false)
            .await.unwrap();
        assert!(original.owns_continuation());
        original.mark_submitted();
        original.finish(Some((Vec::new(), None))).await.unwrap();
        assert!(matches!(
            continuation_account(pool.clone(), owner, &child).await,
            Err(AppError::TuiReceiptCompleted(message)) if message == super::RECEIPT_COMPLETE
        ));
        assert!(matches!(
            claim(pool.clone(), 1, owner, &child, "binding".into(), false).await,
            Err(AppError::TuiReceiptCompleted(message)) if message == super::RECEIPT_COMPLETE
        ));
        let next = super::receipt_fork(&pool, 7, Some("scope"), &child, &[2; 32], false)
            .await
            .unwrap()
            .unwrap();
        assert!(next.claim(pool.clone(), 1, "binding", owner).await.is_ok());
    }

    /// 维护取消只封存当前生成，同历史的不同新问题继续拥有独立意图。
    #[tokio::test]
    async fn maintenance_cancel_blocks_only_the_cancelled_request_intent() {
        install_default_drivers();
        let pool = AnyPoolOptions::new().max_connections(1).connect("sqlite::memory:").await.unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        sqlx::query("INSERT INTO accounts(id,name,email,token,device_id,request_backend) VALUES(1,'first','first@test.invalid','fixture','one',$1)")
            .bind(super::TUI_V2).execute(&pool).await.unwrap();
        let body = json!({"messages":[{"role":"user","content":"原问题"},
            {"role":"assistant","content":[{"type":"tool_use","id":"tool_a","name":"Read","input":{}}]},
            {"role":"user","content":[{"type":"tool_result","tool_use_id":"tool_a","content":"完成"}]}]});
        sqlx::query("INSERT INTO tui_native_turns VALUES('original',1,7,'scope','binding',$1,$2)")
            .bind(TUI_V2_RECEIPT_VERSION).bind(r#"["tool_a"]"#).execute(&pool).await.unwrap();
        let owner = (7, Some("scope"));
        let mut original = claim(pool.clone(), 1, owner, &body, "binding".into(), false).await.unwrap();
        let delivery = original.track_delivery();
        original.mark_submitted();
        delivery.cancel(&[1; 32]).await.unwrap();
        delivery.cancel(&[1; 32]).await.unwrap();
        assert_eq!(sqlx::query_scalar::<_, i64>("SELECT COUNT(*) FROM tui_native_turns")
            .fetch_one(&pool).await.unwrap(), 2);
        let repeated = super::receipt_fork(&pool, 7, Some("scope"), &body, &[1; 32], false)
            .await
            .unwrap()
            .unwrap();
        assert!(
            repeated
                .claim(pool.clone(), 1, "binding", owner)
                .await
                .is_err()
        );
        assert!(
            super::ReceiptFork::from_history(1, 7, Some("scope"), &[1; 32], &body)
                .claim(pool.clone(), 1, super::NATIVE_FORK_BINDING, owner)
                .await
                .is_err()
        );
        assert!(
            continuation_account(pool.clone(), owner, &body)
                .await
                .is_err()
        );
        let mut question = body.clone();
        question["messages"][2]["content"].as_array_mut().unwrap()
            .push(json!({"type":"text","text":"新的问题"}));
        let next = super::receipt_fork(&pool, 7, Some("scope"), &question, &[2; 32], true)
            .await.unwrap().unwrap();
        next.claim(pool, 1, "binding", owner).await.unwrap().release_rejected_prepare().await.unwrap();
    }

    /// 原进程已退出时仅原发送器能替代认领，迟到观察器和并发竞争者均保留原修订。
    #[tokio::test]
    async fn reconnect_replaces_only_the_verified_turn_and_acknowledges_delivery() {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        sqlx::query("INSERT INTO accounts(id,name,email,token,device_id,request_backend) VALUES(1,'first','first@test.invalid','fixture','one',$1)")
            .bind(super::TUI_V2).execute(&pool).await.unwrap();
        let group = r#"["tool_a"]"#;
        let body = json!({"model":"chosen","messages":[{"role":"user","content":"question"},
            {"role":"assistant","content":[{"type":"tool_use","id":"tool_a","name":"Bash","input":{}}]},
            {"role":"user","content":[{"type":"tool_result","tool_use_id":"tool_a","content":"done"}]}]});
        sqlx::query("INSERT INTO tui_native_turns VALUES('original',1,7,'scope','binding',$1,$2)")
            .bind(TUI_V2_RECEIPT_VERSION)
            .bind(group)
            .execute(&pool)
            .await
            .unwrap();
        let owner = (7, Some("scope"));
        let mut original = claim(pool.clone(), 1, owner, &body, "binding".into(), false)
            .await
            .unwrap();
        original.mark_submitted();
        for (principal, session) in [(8, Some("scope")), (7, Some("sibling")), (7, None)] {
            assert!(
                super::recovery_row(&pool, principal, session, &body)
                    .await
                    .unwrap()
                    .is_none()
            );
        }
        let candidate = || super::recovery_row(&pool, 7, Some("scope"), &body);
        let pending = |r: super::ReceiptRow| {
            r.pending(pool.clone(), 1, "binding", owner, &body, None)
                .unwrap()
        };
        let mut first = pending(candidate().await.unwrap().unwrap());
        let mut other = pending(candidate().await.unwrap().unwrap());
        assert!(!is_turn_live(first.pool_turn_id()));
        assert!(first.confirm_recovery(false, false).await.is_err());
        // 原网关轮仍在本进程存活时，即使远端报告 continuation 也绝不允许提前接管。
        assert!(first.confirm_recovery(false, true).await.is_err());
        first.confirm_recovery(true, true).await.unwrap();
        assert!(is_turn_live(first.pool_turn_id()));
        assert!(other.confirm_recovery(true, true).await.is_err());
        original.finish(Some((Vec::new(), None))).await.unwrap();
        let delivery = first.track_delivery();
        first.mark_submitted();
        first.finish(Some((Vec::new(), None))).await.unwrap();
        assert!(!is_turn_live(first.pool_turn_id()));
        let row = candidate().await.unwrap().unwrap();
        assert_eq!(row.version, super::UNDELIVERED);
        // UNDELIVERED 说明原轮已在远端生成完成，禁止凭 live_continuation 覆盖，仍须冷恢复证明。
        let mut undelivered_pending = pending(row);
        assert!(undelivered_pending.confirm_recovery(false, true).await.is_err());
        sqlx::query("UPDATE accounts SET request_backend='native293' WHERE id=1")
            .execute(&pool)
            .await
            .unwrap();
        assert!(candidate().await.unwrap().is_none());
        assert_eq!(
            continuation_account(pool.clone(), owner, &body)
                .await
                .unwrap(),
            None
        );
        sqlx::query("UPDATE accounts SET request_backend=$1 WHERE id=1")
            .bind(super::TUI_V2)
            .execute(&pool)
            .await
            .unwrap();
        assert!(candidate().await.unwrap().is_some());
        delivery.acknowledge().await.unwrap();
        assert!(candidate().await.unwrap().is_none());
        assert!(continuation_account(pool, owner, &body).await.is_err());
    }

    /// send 阶段隧道 502 断链导致原网关轮已退场但远端活体进程仍等待原回执时，
    /// 必须允许经原子 CAS 以 live_continuation 接管（覆盖未收口 !T 行与 ORPHANED_UNKNOWN 行），
    /// 并拒绝无续轮证明或并发竞争者。@return 无。
    #[tokio::test]
    async fn confirm_recovery_reclaims_dropped_turn_on_live_continuation_and_blocks_concurrent_loser()
    {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        sqlx::query("INSERT INTO accounts(id,name,email,token,device_id,request_backend) VALUES(1,'first','first@test.invalid','fixture','one',$1)")
            .bind(super::TUI_V2).execute(&pool).await.unwrap();
        let group = r#"["tool_a"]"#;
        let body = json!({"model":"chosen","messages":[{"role":"user","content":"question"},
            {"role":"assistant","content":[{"type":"tool_use","id":"tool_a","name":"Bash","input":{}}]},
            {"role":"user","content":[{"type":"tool_result","tool_use_id":"tool_a","content":"done"}]}]});
        let owner = (7, Some("scope"));
        let candidate = || super::recovery_row(&pool, 7, Some("scope"), &body);
        let pending = |r: super::ReceiptRow| {
            r.pending(pool.clone(), 1, "binding", owner, &body, None)
                .unwrap()
        };

        // 场景 1：原轮 mark_submitted 后因 send 502 直接 drop，库内保留 !["tool_a"] 但已不再存活。
        sqlx::query("INSERT INTO tui_native_turns VALUES('dropped-502',1,7,'scope','binding',$1,$2)")
            .bind(TUI_V2_RECEIPT_VERSION)
            .bind(group)
            .execute(&pool)
            .await
            .unwrap();
        let original = claim(pool.clone(), 1, owner, &body, "binding".into(), false)
            .await
            .unwrap();
        original.mark_submitted();
        assert!(is_turn_live(original.pool_turn_id()));
        drop(original);
        assert!(!is_turn_live("dropped-502"));

        let mut retry_a = pending(candidate().await.unwrap().unwrap());
        let mut retry_b = pending(candidate().await.unwrap().unwrap());
        // 既非冷恢复也非热续轮时仍须拒绝
        assert!(retry_a.confirm_recovery(false, false).await.is_err());
        // 远端返回 continuation 时，已退场旧轮由首个竞争者原子接管，并发第二竞争者命中 AdmissionLimited
        retry_a.confirm_recovery(false, true).await.unwrap();
        assert!(is_turn_live(retry_a.pool_turn_id()));
        assert!(!retry_a.has_pending_recovery());
        assert!(matches!(
            retry_b.confirm_recovery(false, true).await,
            Err(AppError::AdmissionLimited { .. })
        ));

        // 场景 2：旧行已落盘为 ORPHANED_UNKNOWN 时，远端活体热续同样可原子接管。
        let dropped_id = retry_a.pool_turn_id().to_owned();
        retry_a.mark_submitted();
        drop(retry_a);
        assert!(!is_turn_live(&dropped_id));
        let row = candidate().await.unwrap().unwrap();
        assert!(super::retire_orphan(&pool, &row).await.unwrap());
        let orphaned = candidate().await.unwrap().unwrap();
        assert_eq!(orphaned.version, super::ORPHANED_UNKNOWN);
        let mut retry_c = pending(orphaned);
        assert!(retry_c.confirm_recovery(false, false).await.is_err());
        retry_c.confirm_recovery(false, true).await.unwrap();
        assert!(is_turn_live(retry_c.pool_turn_id()));
        assert!(!retry_c.has_pending_recovery());
    }

    /// 生成结束后仍在慢读的连接持有原回复，直到断开后才开始重连窗口。
    #[tokio::test]
    async fn reconnect_preserves_completed_reply_for_slow_reader() {
        use crate::service::tui_reconnect::{Reconnects, Reservation};
        use std::sync::Arc;
        use std::time::Duration;

        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        let index = Reconnects::default();
        let key = [2; 32];
        let Reservation::First(writer) = index.reserve(key, 1, "original").unwrap() else {
            panic!("应取得原写者")
        };
        let delivery = Arc::new(super::Delivery {
            pool,
            id: "slow".into(),
            marker: "marker".into(),
            open: "!tools".into(),
            next_tools: Default::default(),
            verified: true.into(),
            retired: false.into(),
        });
        let source = Response::new(Body::from("原回复"));
        let mut slow = writer
            .publish(source, None, Some(delivery), None, None)
            .await
            .unwrap()
            .into_body();
        assert!(slow.frame().await.unwrap().is_ok());
        tokio::time::sleep(Duration::from_secs(11)).await;
        drop(slow);
        let Reservation::Existing(reply) = index.reserve(key, 1, "original").unwrap() else {
            panic!("慢读结束时原回复应仍可接回")
        };
        let bytes = reply
            .subscribe(false)
            .await
            .unwrap()
            .into_body()
            .collect()
            .await
            .unwrap()
            .to_bytes();
        assert_eq!(bytes.as_ref(), "原回复".as_bytes());
    }

    /// 超过缓存预算仍须向在线端逐字节交付，维护取消及时释放停滞的模型读取。
    #[tokio::test]
    async fn reconnect_keeps_large_live_response_and_observes_admin_cancel() {
        use crate::service::system_update::{CutoverScope, InferenceCutover};
        use crate::service::tui_reconnect::{Reconnects, Reservation};
        use futures_util::StreamExt;
        use std::sync::Arc;
        use tokio::sync::{mpsc, watch};
        use tokio_stream::wrappers::ReceiverStream;
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        let index = Reconnects::default();
        for cancel in [false, true] {
            let key = [u8::from(cancel); 32];
            let Reservation::First(writer) = index.reserve(key, 1, "original").unwrap() else {
                panic!("应获得初次提交权")
            };
            assert!(index.reserve(key, 2, "original").is_err());
            assert!(index.reserve(key, 1, "other").is_err());
            let (epoch, watch) = watch::channel(None);
            let (send, recv) = mpsc::channel::<Bytes>(1);
            let source = Body::from_stream(ReceiverStream::new(recv).map(Ok::<_, Error>));
            let delivery = Arc::new(super::Delivery {
                pool: pool.clone(),
                id: "turn".into(),
                marker: "marker".into(),
                open: "!tools".into(),
                next_tools: Default::default(),
                verified: (!cancel).into(),
                retired: false.into(),
            });
            let mut response = writer
                .publish(
                    Response::new(source),
                    Some(InferenceCutover::new(watch)),
                    Some(delivery),
                    None,
                    None,
                )
                .await
                .unwrap()
                .into_body();
            if cancel {
                epoch.send_replace(Some(CutoverScope {
                    epoch: uuid::Uuid::new_v4(),
                    preserve_tui: false,
                    cancel_tui_inference: false,
                }));
                assert!(
                    tokio::time::timeout(std::time::Duration::from_secs(2), response.frame())
                        .await
                        .unwrap()
                        .unwrap()
                        .is_err()
                );
                send.closed().await;
            } else {
                let first = Bytes::from_static(b"first");
                send.send(first.clone()).await.unwrap();
                assert_eq!(
                    response
                        .frame()
                        .await
                        .unwrap()
                        .unwrap()
                        .into_data()
                        .unwrap(),
                    first
                );
                drop(response);
                let Reservation::Existing(reply) = index.reserve(key, 1, "original").unwrap()
                else {
                    panic!("已有响应")
                };
                response = reply.subscribe(false).await.unwrap().into_body();
                assert_eq!(
                    response
                        .frame()
                        .await
                        .unwrap()
                        .unwrap()
                        .into_data()
                        .unwrap(),
                    first
                );
                let large = Bytes::from(vec![7; 64 * 1024 * 1024 + 1]);
                send.send(large.clone()).await.unwrap();
                assert_eq!(
                    response
                        .frame()
                        .await
                        .unwrap()
                        .unwrap()
                        .into_data()
                        .unwrap(),
                    large
                );
                let Reservation::Existing(reply) = index.reserve(key, 1, "original").unwrap()
                else {
                    panic!("已有响应")
                };
                assert!(reply.subscribe(false).await.is_err());
                drop(send);
                assert!(response.frame().await.is_none());
            }
        }
    }

    #[tokio::test]
    async fn platform_update_waits_for_offered_and_claimed_v2_tools() {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,name,email,token,device_id,request_backend)
             VALUES(1,'synthetic','v2@example.invalid','synthetic','fixture','tui_v2')",
        )
        .execute(&pool)
        .await
        .unwrap();
        sqlx::query(
            "INSERT INTO tui_native_turns(id,account_id,principal_id,session_id,binding,version,tools)
             VALUES('synthetic',1,20,'session','binding',$1,'')",
        )
        .bind(TUI_V2_RECEIPT_VERSION)
        .execute(&pool)
        .await
        .unwrap();
        for (tools, pending) in [
            ("", false),
            (r#"["toolu_synthetic"]"#, true),
            (r#"!["toolu_synthetic"]"#, true),
            ("#terminal", false),
        ] {
            sqlx::query("UPDATE tui_native_turns SET tools=$1 WHERE id='synthetic'")
                .bind(tools)
                .execute(&pool)
                .await
                .unwrap();
            assert_eq!(pending, awaiting_v2_tools(pool.clone()).await.unwrap());
        }
    }

    /// 后台进度只读本主体及会话的完整 V2 工具组，覆盖认领前、认领中和终态。
    #[tokio::test]
    async fn summary_account_checks_live_claimed_and_consumed_groups() {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,name,email,token,device_id,request_backend)
            VALUES(1,'test','receipt@test.invalid','synthetic','one','tui_v2')",
        )
        .execute(&pool)
        .await
        .unwrap();
        let tools = r#"["one","two"]"#;
        let digest = super::tool_digest(tools);
        sqlx::query("INSERT INTO tui_native_turns VALUES('first',1,20,'session','binding',$1,$2)")
            .bind(TUI_V2_RECEIPT_VERSION)
            .bind(tools)
            .execute(&pool)
            .await
            .unwrap();
        for (value, owner) in [
            (tools.into(), Some(1)),
            (format!("!{tools}"), Some(1)),
            (
                format!("#{:020}E{digest}", super::now_ms() + 60000),
                Some(1),
            ),
            (format!("#{:020}E{digest}", 0), None),
        ] {
            sqlx::query("UPDATE tui_native_turns SET tools=$1 WHERE id='first'")
                .bind(&value)
                .execute(&pool)
                .await
                .unwrap();
            for (principal, session, ids, expected) in [
                (20, "session", &["one", "two"][..], owner),
                (21, "session", &["one", "two"][..], None),
                (20, "other", &["one", "two"][..], None),
                (20, "session", &["one"][..], None),
            ] {
                assert_eq!(
                    super::summary_account(&pool, principal, session, ids)
                        .await
                        .unwrap(),
                    expected
                );
            }
            assert_eq!(
                sqlx::query_scalar::<_, String>(
                    "SELECT tools FROM tui_native_turns WHERE id='first'"
                )
                .fetch_one(&pool)
                .await
                .unwrap(),
                value
            );
        }
    }

    /// 过期回执只收口一条，原状态变化会拒绝旧证明。@return 无。
    #[tokio::test]
    async fn recovered_receipt_preserves_original_identity_and_blocks_replay() {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,name,email,token,device_id,request_backend) VALUES
            (1,'first','first@test.invalid','synthetic','one','tui_v2'),
            (2,'other','other@test.invalid','synthetic','two','tui_v2')",
        )
        .execute(&pool)
        .await
        .unwrap();
        let tools = r#"["toolu_orphaned"]"#;
        for (id, account, session, tools) in [
            ("first", 1, "original", tools),
            ("peer", 1, "still-running", r#"["toolu_waiting"]"#),
            ("remote", 2, "other", r#"["toolu_remote"]"#),
        ] {
            sqlx::query("INSERT INTO tui_native_turns VALUES ($1,$2,20,$3,'same-binding',$4,$5)")
                .bind(id)
                .bind(account)
                .bind(session)
                .bind(TUI_V2_RECEIPT_VERSION)
                .bind(tools)
                .execute(&pool)
                .await
                .unwrap();
        }
        let page = super::receipt_page(&pool, "first", 1).await.unwrap();
        assert_eq!(page[0].id, "peer");
        let original = super::receipt_row(&pool, 1, "first")
            .await
            .unwrap()
            .unwrap();
        assert!(
            super::receipt_row(&pool, 2, "first")
                .await
                .unwrap()
                .is_none()
        );
        sqlx::query("UPDATE tui_native_turns SET tools=$1 WHERE id='first'")
            .bind(format!("!{tools}"))
            .execute(&pool)
            .await
            .unwrap();
        assert!(!super::retire_orphan(&pool, &original).await.unwrap());
        let claimed = super::receipt_row(&pool, 1, "first")
            .await
            .unwrap()
            .unwrap();
        assert_ne!(claimed.revision(), original.revision());
        assert!(super::retire_orphan(&pool, &claimed).await.unwrap());
        assert!(!super::retire_orphan(&pool, &claimed).await.unwrap());
        let recovered = super::receipt_row(&pool, 1, "first")
            .await
            .unwrap()
            .unwrap();
        assert_eq!(recovered.revision(), claimed.revision());
        assert_eq!(recovered.recovered(), Some(true));
        assert!(matches!(
            super::terminal_receipt(&pool, tools, Some((20, Some("original"))))
                .await
                .unwrap(),
            Some(AppError::TuiReceiptChanged(message)) if message == super::RECEIPT_ORPHANED
        ));
        assert!(
            super::terminal_receipt(&pool, tools, Some((20, Some("still-running"))))
                .await
                .unwrap()
                .is_none()
        );
        assert_eq!(
            super::receipt_page(&pool, "", 5)
                .await
                .unwrap()
                .into_iter()
                .map(|record| record.id)
                .collect::<Vec<_>>(),
            ["peer", "remote"]
        );
        let late = json!({"messages":[{"role":"user","content":[
            {"type":"tool_result", "tool_use_id":"toolu_orphaned", "content":"late"}]}]});
        let error = continuation_account(pool.clone(), (20, Some("original")), &late)
            .await
            .unwrap_err();
        assert!(error.to_string().contains(super::RECEIPT_ORPHANED));

        let waiting = super::receipt_row(&pool, 1, "peer").await.unwrap().unwrap();
        assert!(super::retire_orphan(&pool, &waiting).await.unwrap());
        let waiting = super::receipt_row(&pool, 1, "peer").await.unwrap().unwrap();
        assert_eq!(waiting.recovered(), Some(false));
        assert_eq!(
            waiting.tools.split_at(21).1,
            format!("E{}", super::tool_digest(r#"["toolu_waiting"]"#))
        );
        let body = json!({"messages":[{"role":"user","content":"合成"},
            {"role":"assistant","content":[{"type":"tool_use","id":"toolu_waiting","name":"Read","input":{}}]},
            {"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_waiting","content":"已执行"}]}]});
        let owner = (20, Some("still-running"));
        let candidate = super::recovery_row(&pool, owner.0, owner.1, &body)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(candidate.id, waiting.id);
        let fork = super::receipt_fork(&pool, owner.0, owner.1, &body, &[7; 32], true)
            .await
            .unwrap()
            .unwrap();
        let branch = fork
            .claim(pool.clone(), 1, "same-binding", owner)
            .await
            .unwrap();
        let parent = super::receipt_row(&pool, 1, "peer").await.unwrap().unwrap();
        assert_eq!(parent.tools, waiting.tools);
        branch.release_rejected_prepare().await.unwrap();

        sqlx::query("UPDATE tui_native_turns SET tools='#00000000000000000001' || substr(tools,22) WHERE id='peer'")
            .execute(&pool)
            .await
            .unwrap();
        prune_terminal(pool.clone()).await.unwrap();
        let expired = super::receipt_row(&pool, 1, "peer").await.unwrap();
        assert!(expired.is_none());
    }

    /// 活动子轮沿当前有效绑定定位原账号，无绑定时保留同一主体的歧义错误。@return 无。
    #[tokio::test]
    async fn tui_agent_account_is_bound_to_the_authenticated_active_session() {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,name,email,token,device_id,request_backend)
                    VALUES(1,'one','one@example.invalid','synthetic','fixture','tui_v2'),
                          (2,'two','two@example.invalid','synthetic','fixture','tui_v2'),
                          (3,'three','three@example.invalid','synthetic','fixture','tui_v2')",
        )
        .execute(&pool)
        .await
        .unwrap();
        let messages = json!({"messages":[{"role":"user","content":"合成"}]});
        let open = |account| {
            claim(
                pool.clone(),
                account,
                (9, Some("session")),
                &messages,
                "local".into(),
                false,
            )
        };
        let parent = open(1).await.unwrap();
        let sibling = open(1).await.unwrap();
        assert_eq!(
            super::active_session_account(&pool, 9, "session")
                .await
                .unwrap(),
            Some(1)
        );
        assert_eq!(
            super::active_session_account(&pool, 10, "session")
                .await
                .unwrap(),
            None
        );
        assert_eq!(
            active_agent_account(pool.clone(), 9, "session", "agent")
                .await
                .unwrap(),
            Some(1)
        );
        assert_eq!(
            active_agent_account(pool.clone(), 10, "session", "agent")
                .await
                .unwrap(),
            None
        );
        assert_eq!(
            active_agent_account(pool.clone(), 9, "other", "agent")
                .await
                .unwrap(),
            None
        );
        let other = open(2).await.unwrap();
        assert!(
            super::active_session_account(&pool, 9, "session")
                .await
                .is_err()
        );
        assert!(
            active_agent_account(pool.clone(), 9, "session", "agent")
                .await
                .is_err()
        );
        let key = claude_explicit_key(9, "session");
        let now = now_ms();
        let bind = |account: i64, expires: i64| {
            sqlx::query(
                "INSERT INTO gateway_session_bindings VALUES ($1,$2,'fixture',$3,$3,$4)
                 ON CONFLICT(session_key) DO UPDATE SET account_id=$2,expires_at_ms=$4",
            )
            .bind(&key)
            .bind(account)
            .bind(now)
            .bind(expires)
            .execute(&pool)
        };
        for (account, expires, expected) in [
            (2, now - 1, None),
            (3, now + 60_000, None),
            (2, now + 60_000, Some(2)),
        ] {
            bind(account, expires).await.unwrap();
            let session = active_session_account(&pool, 9, "session").await;
            let agent = active_agent_account(pool.clone(), 9, "session", "agent").await;
            if let Some(account) = expected {
                assert_eq!(session.unwrap(), Some(account));
                assert_eq!(agent.unwrap(), Some(account));
            } else {
                assert!(matches!(session, Err(AppError::ServiceUnavailable(_))));
                assert!(matches!(agent, Err(AppError::ServiceUnavailable(_))));
            }
        }
        let third = open(3).await.unwrap();
        bind(2, now - 1).await.unwrap();
        let accounts = active_session_accounts(&pool, 9, "session").await.unwrap();
        let outside_limit = (1..=3).find(|id| !accounts.contains(id)).unwrap();
        bind(outside_limit, now + 60_000).await.unwrap();
        assert_eq!(
            active_session_account(&pool, 9, "session").await.unwrap(),
            Some(outside_limit)
        );
        assert_eq!(
            active_agent_account(pool.clone(), 9, "session", "agent")
                .await
                .unwrap(),
            Some(outside_limit)
        );
        drop((parent, sibling, other, third));
    }

    /// 后台父轮退场后，只有已确认的特定线索能保持原账号。
    #[tokio::test]
    async fn tui_background_agent_routing_survives_the_parent_terminal() {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,name,email,token,device_id,request_backend)
                 VALUES(1,'one','one@example.invalid','synthetic','fixture','tui_v2'),
                       (2,'two','two@example.invalid','synthetic','fixture','tui_v2')",
        )
        .execute(&pool)
        .await
        .unwrap();
        let body = json!({"messages":[{"role":"user","content":"合成"}]});
        let mut open = claim(
            pool.clone(),
            1,
            (9, Some("session")),
            &body,
            "local".into(),
            false,
        )
        .await
        .unwrap();
        open.mark_submitted();
        open.finish(Some((vec!["first".into(), "second".into()], None)))
            .await
            .unwrap();
        let body = json!({"messages":[
            {"role":"user","content":"合成"},
            {"role":"assistant","content":[
                {"type":"tool_use","name":"Agent","id":"first","input":{"prompt":"相同合成输入"}},
                {"type":"tool_use","name":"Agent","id":"second","input":{"prompt":"相同合成输入"}}
            ]},
            {"role":"user","content":[
                {"type":"tool_result","tool_use_id":"first","content":[{
                    "type":"text","text":"Async agent launched successfully. (internal)\nagentId: agentA (internal ID)"
                }, {"type":"text","text":"客户端附加说明"}]},
                {"type":"tool_result","tool_use_id":"second","is_error":true,"content":
                    "Async agent launched successfully. (internal)\nagentId: agentB (internal ID)"
                }
            ]},
            {"role":"system","content":"上下文"}
        ]});
        let mut continued = claim(
            pool.clone(),
            1,
            (9, Some("session")),
            &body,
            "local".into(),
            false,
        )
        .await
        .unwrap();
        continued.mark_submitted();
        continued.finish(Some((vec![], None))).await.unwrap();
        assert!(!super::occupied_v2(pool.clone(), 1).await.unwrap());
        for (principal, session, hint, account) in [
            (9, "session", "agentA", Some(1)),
            (9, "session", "agentB", None),
            (10, "session", "agentA", None),
            (9, "other", "agentA", None),
        ] {
            assert_eq!(
                active_agent_account(pool.clone(), principal, session, hint)
                    .await
                    .unwrap(),
                account
            );
        }
        let competing = claim(
            pool.clone(),
            2,
            (9, Some("session")),
            &json!({"messages":[{"role":"user","content":"另一个独立合成轮"}]}),
            "other-environment".into(),
            false,
        )
        .await
        .unwrap();
        assert!(
            super::occupied_v2(pool.clone(), 2).await.unwrap(),
            "第二账号在同一会话已有活动轮"
        );
        assert_eq!(
            active_agent_account(pool.clone(), 9, "session", "agentA")
                .await
                .unwrap(),
            Some(1)
        );
        assert_eq!(
            active_agent_account(pool.clone(), 9, "session", "unknown")
                .await
                .unwrap(),
            Some(2)
        );
        drop(competing);
    }

    /// 查询只读取当前 V2 账号的 V2 回执。@return 无；旧版本或已切出的账本参与调度时失败。
    #[tokio::test]
    async fn old_receipts_do_not_route_to_the_retired_backend() {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,name,email,token,device_id,request_backend)
             VALUES(1,'one','one@example.invalid','synthetic','fixture','native293')",
        )
        .execute(&pool)
        .await
        .unwrap();
        let owner = (7, Some("session"));
        let live = r#"["toolu_old"]"#;
        let terminal = format!(
            "#{:020}E{}",
            super::now_ms() + 60_000,
            super::tool_digest(live)
        );
        let follow = json!({"messages":[
            {"role":"user","content":"合成请求"},
            {"role":"assistant","content":[{"type":"tool_use","id":"toolu_old","name":"Read","input":{}}]},
            {"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_old","content":"合成结果"}]}
        ]});
        sqlx::query(
            "INSERT INTO tui_native_turns VALUES('old',1,7,'session','binding','2.1.293',$1)",
        )
        .bind(live)
        .execute(&pool)
        .await
        .unwrap();
        assert!(!occupied_v2(pool.clone(), 1).await.unwrap());
        for backend in ["native293", "tui_v2"] {
            sqlx::query("UPDATE accounts SET request_backend=$1 WHERE id=1")
                .bind(backend)
                .execute(&pool)
                .await
                .unwrap();
            for tools in [live, &format!("!{live}"), terminal.as_str()] {
                sqlx::query("UPDATE tui_native_turns SET tools=$1 WHERE id='old'")
                    .bind(tools)
                    .execute(&pool)
                    .await
                    .unwrap();
                assert_eq!(
                    continuation_account(pool.clone(), owner, &follow)
                        .await
                        .unwrap(),
                    None
                );
            }
        }
        sqlx::query("UPDATE tui_native_turns SET version=$1 WHERE id='old'")
            .bind(TUI_V2_RECEIPT_VERSION)
            .execute(&pool)
            .await
            .unwrap();
        assert!(
            continuation_account(pool.clone(), owner, &follow)
                .await
                .is_err()
        );
        sqlx::query("UPDATE accounts SET request_backend='native293' WHERE id=1")
            .execute(&pool)
            .await
            .unwrap();
        assert_eq!(
            continuation_account(pool, owner, &follow).await.unwrap(),
            None
        );
    }

    /// 续轮在提交中及终态均受原账号、会话、主体和代次的登记约束。
    #[tokio::test]
    async fn tui_receipts_bind_actor_session_generation_and_terminal() {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,name,email,token,device_id,request_backend)
             VALUES(1,'one','one@example.invalid','synthetic','fixture','tui_v2'),
                   (2,'two','two@example.invalid','synthetic','fixture','tui_v2')",
        )
        .execute(&pool)
        .await
        .unwrap();
        let initial = json!({"messages":[{"role":"user","content":"初始请求"}]});
        for (index, explicit) in [None, Some("original-session")].into_iter().enumerate() {
            let tool_id = format!("toolu_{index}_{}", "very-long-id".repeat(40));
            let follow = json!({"messages":[initial["messages"][0].clone(),
                {"role":"assistant","content":[{"type":"tool_use","id":tool_id,"name":"Read","input":{"path":"fixture"}}]},
                {"role":"user","content":[{"type":"tool_result","tool_use_id":tool_id,"content":"合成结果"}]}]});
            let mut created = claim(
                pool.clone(),
                1,
                (7, explicit),
                &initial,
                "binding-1".into(),
                false,
            )
            .await
            .unwrap();
            let server_session = created.session_id.clone();
            created.mark_submitted();
            let ids = super::result_ids(&follow).unwrap();
            let (_, declarations) = super::continuation_proof(&follow, &ids).unwrap();
            created
                .finish(Some((vec![tool_id], Some(declarations))))
                .await
                .unwrap();
            let original = |binding: &str| (binding == "binding-1").then_some(3);
            assert_eq!(
                install_waiting_binding(&pool, 1, (7, explicit), &follow, original).await.unwrap(),
                Some(("binding-1".into(), 3))
            );
            for (account, owner) in [(2, (7, explicit)), (1, (8, explicit)), (1, (7, Some("other-session")))] {
                assert_eq!(
                    install_waiting_binding(&pool, account, owner, &follow, original).await.unwrap(), None
                );
            }
            assert_eq!(
                install_waiting_binding(&pool, 1, (7, explicit), &follow, |_| None).await.unwrap(), None
            );
            assert!(occupied_v2(pool.clone(), 1).await.unwrap());
            assert_eq!(
                continuation_account(pool.clone(), (7, explicit), &follow)
                    .await
                    .unwrap(),
                Some(1)
            );
            // 真实 CC 会把补充上下文放在工具结果之后。路由仍须核对原账号和主体。
            let mut with_context = follow.clone();
            with_context["messages"]
                .as_array_mut()
                .unwrap()
                .push(json!({"role":"system","content":[{"type":"text","text":"本轮附加上下文"}]}));
            assert_eq!(
                continuation_account(pool.clone(), (7, explicit), &with_context)
                    .await
                    .unwrap(),
                Some(1)
            );
            assert!(
                continuation_account(pool.clone(), (8, explicit), &with_context)
                    .await
                    .is_err()
            );
            assert!(
                continuation_account(pool.clone(), (8, explicit), &follow)
                    .await
                    .is_err()
            );
            assert!(
                continuation_account(pool.clone(), (7, Some("other-session")), &follow)
                    .await
                    .is_err()
            );
            if explicit.is_none() {
                let mut different = follow.clone();
                different["messages"][0]["content"] = json!("另一个历史");
                assert_eq!(
                    continuation_account(pool.clone(), (7, None), &different)
                        .await
                        .unwrap(),
                    Some(1)
                );
                assert!(matches!(
                    claim(
                        pool.clone(),
                        1,
                        (7, None),
                        &different,
                        "binding-1".into(),
                        false
                    )
                    .await,
                    Err(AppError::TuiReceiptChanged(_))
                ));
            }
            for (account, binding) in [(2, "binding-1"), (1, "binding-2")] {
                assert!(
                    claim(
                        pool.clone(),
                        account,
                        (7, explicit),
                        &follow,
                        binding.into(),
                        false,
                    )
                    .await
                    .is_err()
                );
            }
            let mut continuation = claim(
                pool.clone(),
                1,
                (7, explicit),
                &with_context,
                "binding-1".into(),
                true,
            )
            .await
            .unwrap();
            assert!(continuation.owns_continuation());
            assert_eq!(continuation.session_id, server_session);
            assert_eq!(
                install_waiting_binding(&pool, 1, (7, explicit), &follow, original).await.unwrap(), None
            );
            assert_eq!(
                continuation_account(pool.clone(), (7, explicit), &follow)
                    .await
                    .unwrap(),
                Some(1)
            );
            assert!(
                claim(
                    pool.clone(),
                    1,
                    (7, explicit),
                    &follow,
                    "binding-1".into(),
                    false,
                )
                .await
                .is_err()
            );
            continuation.mark_submitted();
            continuation.finish(Some((vec![], None))).await.unwrap();
            assert!(!occupied_v2(pool.clone(), 1).await.unwrap());
            assert!(
                continuation_account(pool.clone(), (7, explicit), &follow)
                    .await
                    .is_err()
            );
            assert!(
                claim(
                    pool.clone(),
                    2,
                    (7, explicit),
                    &follow,
                    "legacy:gateway".into(),
                    false,
                )
                .await
                .is_err()
            );
            let wrong = sqlx::query_scalar::<_, i64>(
                "SELECT COUNT(*) FROM tui_native_turns WHERE tools LIKE '#%' AND (tools LIKE '%toolu_%' OR length(tools)<>86)",
            ).fetch_one(&pool).await.unwrap();
            assert_eq!(wrong, 0);
            let deleted = sqlx::query("UPDATE tui_native_turns SET tools='#00000000000000000001:' || substr(tools,23) WHERE tools LIKE '#%'")
                .execute(&pool).await.unwrap();
            assert_eq!(deleted.rows_affected(), 1);
            prune_terminal(pool.clone()).await.unwrap();
            let remaining = sqlx::query_scalar::<_, i64>("SELECT COUNT(*) FROM tui_native_turns")
                .fetch_one(&pool)
                .await
                .unwrap();
            assert_eq!(remaining, 0);
        }
    }

    /// 同名工具可由各自的调用方交错完成，每次完成后仍拒绝本人的重复回执。
    #[tokio::test]
    async fn same_tool_id_is_independent_across_owners() {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        sqlx::query("INSERT INTO accounts(id,name,email,token,device_id,request_backend) VALUES(1,'one','one@example.invalid','synthetic','fixture','tui_v2')")
            .execute(&pool).await.unwrap();
        let initial = json!({"messages":[{"role":"user","content":"读取同名文件"}]});
        for (tool, owners) in [
            (
                "tool_shared_session",
                [(7, Some("same")), (8, Some("same"))],
            ),
            (
                "tool_distinct_sessions",
                [(7, Some("one")), (7, Some("two"))],
            ),
            ("tool_stateless", [(7, None), (8, None)]),
            ("tool_explicit_first", [(7, None), (7, Some("same"))]),
            ("tool_stateless_first", [(7, Some("same")), (7, None)]),
        ] {
            let follow = json!({"messages":[initial["messages"][0].clone(),
                {"role":"assistant","content":[{"type":"tool_use","id":tool,"name":"Read","input":{}}]},
                {"role":"user","content":[{"type":"tool_result","tool_use_id":tool,"content":"文件内容"}]}]});
            let ids = super::result_ids(&follow).unwrap();
            let (_, declarations) = super::continuation_proof(&follow, &ids).unwrap();
            let take = |owner, body| claim(pool.clone(), 1, owner, body, "binding".into(), false);
            for owner in owners {
                let mut turn = take(owner, &initial).await.unwrap();
                turn.mark_submitted();
                turn.finish(Some((vec![tool.to_owned()], Some(declarations.clone()))))
                    .await
                    .unwrap();
            }
            for owner in owners.into_iter().rev() {
                assert_eq!(
                    continuation_account(pool.clone(), owner, &follow)
                        .await
                        .unwrap(),
                    Some(1)
                );
                let mut turn = take(owner, &follow).await.unwrap();
                turn.mark_submitted();
                turn.finish(Some((vec![], None))).await.unwrap();
                assert!(
                    continuation_account(pool.clone(), owner, &follow)
                        .await
                        .is_err()
                );
                assert!(take(owner, &follow).await.is_err());
            }
        }
        // 新的无头候选即使拥有同样的历史，也不能重新认领旧无头回执。
        // ':' 也是旧发行版唯一的终态分隔符，存量显式会话同样保留这项保护。
        let history = initial["messages"][0].clone();
        for tool in ["tool_stateless", "tool_distinct_sessions"] {
            if tool == "tool_distinct_sessions" {
                sqlx::query("UPDATE tui_native_turns SET tools=substr(tools,1,21) || ':' || substr(tools,23) WHERE substr(tools,22,1)='E' AND substr(tools,23)=$1")
                    .bind(super::tool_digest(&json!([tool]).to_string())).execute(&pool).await.unwrap();
            }
            let body = json!({"messages":[history.clone(),
                {"role":"assistant","content":[{"type":"tool_use","id":tool,"name":"Read","input":{}}]},
                {"role":"user","content":[{"type":"tool_result","tool_use_id":tool,"content":"文件内容"}]}]});
            let owner = (7, None);
            let mut turn = claim(pool.clone(), 1, owner, &initial, "binding".into(), false)
                .await
                .unwrap();
            let ids = super::result_ids(&body).unwrap();
            let (_, declarations) = super::continuation_proof(&body, &ids).unwrap();
            turn.mark_submitted();
            turn.finish(Some((vec![tool.to_owned()], Some(declarations))))
                .await
                .unwrap();
            assert!(
                continuation_account(pool.clone(), owner, &body)
                    .await
                    .is_err()
            );
            assert!(
                claim(pool.clone(), 1, owner, &body, "binding".into(), false,)
                    .await
                    .is_err()
            );
        }
    }

    /// 实际响应 Body 逐帧透传。长文本正常关轮，工具观察超限则保留原轮供对账。
    #[tokio::test]
    async fn native_tool_body_preserves_large_responses_and_only_retires_verified_turns() {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        sqlx::query("INSERT INTO accounts(id,name,email,token,device_id,request_backend) VALUES(1,'synthetic','one@example.invalid','synthetic','fixture','tui_v2')")
            .execute(&pool).await.unwrap();
        let input = json!({"messages":[{"role":"user","content":"fixture"}]});
        let piece = "x".repeat(REQUEST_BODY_LIMIT / 32);
        for (tool_overflow, transport_error) in [(false, false), (true, false), (false, true)] {
            let turn = claim(
                pool.clone(),
                1,
                (1, None),
                &input,
                "fixture:1".into(),
                false,
            )
            .await
            .unwrap();
            turn.submitted.store(true, Ordering::Release);
            let id = turn.id.clone();
            let mut frames = vec![sse(
                json!({"type":"message_start","message":{"usage":{"input_tokens":1,"output_tokens":0}}}),
            )];
            if tool_overflow {
                for index in 0..2 {
                    frames.push(sse(json!({"type":"content_block_start","index":index,"content_block":
                        {"type":"tool_use","id":format!("toolu_{index}"),"name":"Read","input":{}}})));
                    frames.push(sse(
                        json!({"type":"content_block_delta","index":index,"delta":
                        {"type":"input_json_delta","partial_json":"{\"path\":\""}}),
                    ));
                }
                for index in 0..2 {
                    let delta = sse(json!({"type":"content_block_delta","index":index,"delta":
                        {"type":"input_json_delta","partial_json":piece}}));
                    frames.extend(std::iter::repeat_n(delta, 18));
                    frames.push(sse(
                        json!({"type":"content_block_delta","index":index,"delta":
                        {"type":"input_json_delta","partial_json":"\"}"}}),
                    ));
                    frames.push(sse(json!({"type":"content_block_stop","index":index})));
                }
            } else {
                frames.push(sse(json!({"type":"content_block_start","index":0,
                    "content_block":{"type":"text","text":""}})));
                let delta = sse(json!({"type":"content_block_delta","index":0,
                    "delta":{"type":"text_delta","text":piece}}));
                frames.extend(std::iter::repeat_n(delta, 36));
                frames.push(sse(json!({"type":"content_block_stop","index":0})));
            }
            let reason = if tool_overflow {
                "tool_use"
            } else {
                "end_turn"
            };
            frames.push(sse(json!({"type":"message_delta","delta":{"stop_reason":reason},"usage":{"output_tokens":10}})));
            frames.push(sse(json!({"type":"message_stop"})));
            let original_len = frames.iter().map(Bytes::len).sum::<usize>();
            assert!(original_len > REQUEST_BODY_LIMIT);
            let mut wire: Vec<_> = frames.iter().cloned().map(Ok::<_, Error>).collect();
            if transport_error {
                wire.insert(2, Err(Error::other("fixture interrupted stream")));
            }
            let stream = iter(wire);
            let response = Response::new(Body::from_stream(stream));
            let mut body = turn.observe_v2_response(response, &[], None).into_body();
            let mut delivered_len = 0;
            let mut delivered_hash = Sha256::new();
            for (index, sent) in frames.into_iter().enumerate() {
                if transport_error && index == 2 {
                    let error = body.frame().await.unwrap().unwrap_err();
                    assert!(error.to_string().contains("fixture interrupted stream"));
                }
                let received = body.frame().await.unwrap().unwrap().into_data().unwrap();
                assert_eq!(sent, received);
                delivered_len += received.len();
                delivered_hash.update(&received);
            }
            assert!(body.frame().await.is_none());
            assert_eq!(delivered_len, original_len);
            let retained: Option<String> =
                sqlx::query_scalar("SELECT tools FROM tui_native_turns WHERE id=$1")
                    .bind(id)
                    .fetch_optional(&pool)
                    .await
                    .unwrap();
            assert_eq!(
                retained.as_deref(),
                (tool_overflow || transport_error).then_some("")
            );
            println!(
                "工具超限={tool_overflow} 传输错误={transport_error} 响应={delivered_len} 字节 SHA256={:x} 待核对={}",
                delivered_hash.finalize(),
                retained.is_some()
            );
        }
    }

    /// 已提交并遗留活跃 !T 占位行时，仅在原发送器证明无在途同认领（如 receipt_mismatch）后放行分叉，
    /// 未获该证明（如真并发 actor_dead_or_claimed）仍严格返回 409 冲突。@return 无。
    #[tokio::test]
    async fn submitted_active_claim_allows_source_distinct_fork_but_blocks_unproved_conflict() {
        use super::{ReceiptFork, continuation_proof, receipt_fork, recovery_row, result_ids};

        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,name,email,token,device_id,request_backend)
             VALUES(1,'one','one@test.invalid','fixture','one','tui_v2')",
        )
        .execute(&pool)
        .await
        .unwrap();

        let group = r#"["tool_a"]"#;
        let active_claim = format!("!{group}");
        let body = json!({
            "messages": [
                {"role": "user", "content": "原问题"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "tool_a", "name": "Read", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool_a", "content": "完成"}]}
            ]
        });

        // 1. 显式会话：已提交认领在流中断后 Drop 保留活跃 !T 占位行。
        sqlx::query(
            "INSERT INTO tui_native_turns VALUES('explicit_parent',1,7,'scope','binding',$1,$2)",
        )
        .bind(TUI_V2_RECEIPT_VERSION)
        .bind(group)
        .execute(&pool)
        .await
        .unwrap();
        let owner = (7, Some("scope"));
        let original = claim(pool.clone(), 1, owner, &body, "binding".into(), false)
            .await
            .unwrap();
        original.mark_submitted();
        drop(original);

        let retained: String =
            sqlx::query_scalar("SELECT tools FROM tui_native_turns WHERE id='explicit_parent'")
                .fetch_one(&pool)
                .await
                .unwrap();
        assert_eq!(retained, active_claim);
        assert_eq!(
            recovery_row(&pool, 7, Some("scope"), &body)
                .await
                .unwrap()
                .unwrap()
                .id,
            "explicit_parent"
        );

        // 真并发或未获分流证明（source_distinct = false）必须严格命中 409 冲突。
        let blocked = ReceiptFork::from_history(1, 7, Some("scope"), &[1; 32], &body)
            .retry_unreadable()
            .after_source_rejection(false);
        assert!(matches!(
            blocked.claim(pool.clone(), 1, "binding", owner).await,
            Err(AppError::Conflict(_))
        ));

        // 远端发送器返回 receipt_mismatch（actor.claim is None 且期望回执已推进）后放行分叉。
        let allowed = ReceiptFork::from_history(1, 7, Some("scope"), &[1; 32], &body)
            .retry_unreadable()
            .after_source_rejection(true);
        let branch = allowed
            .claim(pool.clone(), 1, "binding", owner)
            .await
            .unwrap();
        assert!(is_turn_live(branch.pool_turn_id()));
        assert!(!branch.owns_continuation());
        // 放行分叉后仍严格去重同一 fork 意图的并发提交，且原 !T 行保持完整等待对账。
        assert!(matches!(
            allowed.claim(pool.clone(), 1, "binding", owner).await,
            Err(AppError::Conflict(_))
        ));
        let still_active: String =
            sqlx::query_scalar("SELECT tools FROM tui_native_turns WHERE id='explicit_parent'")
                .fetch_one(&pool)
                .await
                .unwrap();
        assert_eq!(still_active, active_claim);
        branch.release_rejected_prepare().await.unwrap();

        // 2. 无头会话同样遵循相同边界：未获分流证明拦 409，获证后放行独立分叉。
        let initial = json!({"messages": [{"role": "user", "content": "原问题"}]});
        let stateless_owner = (7, None);
        let mut parent = claim(
            pool.clone(),
            1,
            stateless_owner,
            &initial,
            "binding".into(),
            false,
        )
        .await
        .unwrap();
        let ids = result_ids(&body).unwrap();
        let (_, declarations) = continuation_proof(&body, &ids).unwrap();
        parent.mark_submitted();
        parent
            .finish(Some((vec!["tool_a".to_owned()], Some(declarations))))
            .await
            .unwrap();
        let claimed = claim(
            pool.clone(),
            1,
            stateless_owner,
            &body,
            "binding".into(),
            false,
        )
        .await
        .unwrap();
        claimed.mark_submitted();
        drop(claimed);

        let stateless_fork = receipt_fork(&pool, 7, None, &body, &[2; 32], true)
            .await
            .unwrap()
            .unwrap()
            .on_account(1)
            .retry_unreadable();
        assert!(matches!(
            stateless_fork
                .clone()
                .after_source_rejection(false)
                .claim(pool.clone(), 1, "binding", stateless_owner)
                .await,
            Err(AppError::Conflict(_))
        ));
        let stateless_branch = stateless_fork
            .after_source_rejection(true)
            .claim(pool.clone(), 1, "binding", stateless_owner)
            .await
            .unwrap();
        assert!(!stateless_branch.owns_continuation());
        stateless_branch.release_rejected_prepare().await.unwrap();
    }

    /// 跨网关双向原子互斥：B 先分叉认领/完成后，另一网关 G2 携同请求摘要尝试热续 A 必被 409 拦截；
    /// B 若在投递前撤回准备或 G2 为不同请求摘要，则不误伤原账号认领。@return 无。
    #[tokio::test]
    async fn cross_gateway_fork_then_original_claim_is_mutually_exclusive() {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        migrate(&pool, "sqlite").await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,name,email,token,device_id,request_backend)
             VALUES(1,'acct-a','a@test.invalid','fixture','dev-a',$1),
                   (2,'acct-b','b@test.invalid','fixture','dev-b',$1)",
        )
        .bind(super::TUI_V2)
        .execute(&pool)
        .await
        .unwrap();

        let body = json!({
            "messages": [
                {"role": "user", "content": "子代理跨网关互斥"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "tool_race", "name": "Read", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool_race", "content": "已读取"}]}
            ]
        });
        let owner = (7, Some("session-race"));
        let key_same = [0x11u8; 32];
        let key_other = [0x22u8; 32];

        sqlx::query("INSERT INTO tui_native_turns VALUES('orig-1',1,7,'session-race','binding-a',$1,$2)")
            .bind(TUI_V2_RECEIPT_VERSION)
            .bind(r#"["tool_race"]"#)
            .execute(&pool)
            .await
            .unwrap();

        // 1. G1 先因 A 不可用分叉至 B 认领（!fork:<key_same> 在途）；A 恢复后 G2 同摘要热续 A 必报 409 Conflict。
        let mut fork_b = super::ReceiptFork::from_history(2, 7, Some("session-race"), &key_same, &body)
            .claim(pool.clone(), 2, "binding-b", owner)
            .await
            .unwrap();
        assert!(matches!(
            super::claim_with_request_key(
                pool.clone(),
                1,
                owner,
                &body,
                "binding-a".into(),
                false,
                Some(&key_same),
            )
            .await,
            Err(AppError::Conflict(_))
        ));

        // 2. B 完成提交后写入终态 #E<fork_digest>，G2 同摘要再次热续 A 仍被 409 Conflict 拦截（零双投）。
        fork_b.mark_submitted();
        fork_b.finish(Some((vec![], None))).await.unwrap();
        assert!(matches!(
            super::claim_with_request_key(
                pool.clone(),
                1,
                owner,
                &body,
                "binding-a".into(),
                false,
                Some(&key_same),
            )
            .await,
            Err(AppError::Conflict(_))
        ));

        // 3. B 若在投递前撤回准备或收到明确 HTTP 4xx 拒绝（retire_rejection），均不得残留终态摘要；
        //    A 恢复后用同请求摘要热续可正常成功，且一旦 A 持有 !["tool_race"]，反向 B 再分叉同样被 409 拦截。
        let aborted_fork =
            super::ReceiptFork::from_history(2, 7, Some("session-race"), &key_other, &body)
                .claim(pool.clone(), 2, "binding-b", owner)
                .await
                .unwrap();
        aborted_fork.release_rejected_prepare().await.unwrap();

        let mut rejected_fork =
            super::ReceiptFork::from_history(2, 7, Some("session-race"), &key_other, &body)
                .claim(pool.clone(), 2, "binding-b", owner)
                .await
                .unwrap();
        let rejected_id = rejected_fork.pool_turn_id().to_owned();
        let stale_delivery = rejected_fork.track_delivery();
        rejected_fork.mark_submitted();
        rejected_fork.retire_rejection().await.unwrap();
        let leaked_terminal: i64 = sqlx::query_scalar(
            "SELECT COUNT(*) FROM tui_native_turns WHERE principal_id=7 AND session_id='session-race' AND tools LIKE '#%' AND substr(tools,23)=$1",
        )
        .bind(super::tool_digest(&format!("fork:{}", hex::encode(key_other))))
        .fetch_one(&pool)
        .await
        .unwrap();
        assert_eq!(leaked_terminal, 0, "分叉收到明确 4xx 拒绝后不得残留 1 小时终态摘要");

        // 3b. 明确拒绝释放占位后，跨网关重试 G2 复用同一确定性行 ID；旧 Delivery 的迟到封存或维护取消
        //     均不得覆写 G2 活跃分叉，第三次并发认领须命中 409，且 G2 产生的下一组工具可正常登记。
        let mut reclaimed_g2 =
            super::ReceiptFork::from_history(2, 7, Some("session-race"), &key_other, &body)
                .claim(pool.clone(), 2, "binding-b", owner)
                .await
                .unwrap();
        assert_eq!(reclaimed_g2.pool_turn_id(), rejected_id);
        stale_delivery.retire_unreadable_fork().await;
        stale_delivery.cancel(&key_other).await.unwrap();
        let (active_version, active_tools): (String, String) = sqlx::query_as(
            "SELECT version, tools FROM tui_native_turns WHERE id=$1",
        )
        .bind(&rejected_id)
        .fetch_one(&pool)
        .await
        .unwrap();
        assert_eq!(active_version, TUI_V2_RECEIPT_VERSION);
        assert_eq!(active_tools, format!("!fork:{}", hex::encode(key_other)));
        assert!(matches!(
            super::ReceiptFork::from_history(2, 7, Some("session-race"), &key_other, &body)
                .claim(pool.clone(), 2, "binding-b", owner)
                .await,
            Err(AppError::Conflict(_))
        ));
        reclaimed_g2.mark_submitted();
        reclaimed_g2
            .finish(Some((vec!["tool_next_after_4xx".into()], None)))
            .await
            .unwrap();
        let next_tools: String = sqlx::query_scalar(
            "SELECT tools FROM tui_native_turns WHERE id=$1",
        )
        .bind(&rejected_id)
        .fetch_one(&pool)
        .await
        .unwrap();
        assert_eq!(next_tools, r#"["tool_next_after_4xx"]"#);
        // 清理 G2 测试分支行，继续验证原账号 A 在无分叉占位时恢复认领与反向互斥。
        sqlx::query("DELETE FROM tui_native_turns WHERE principal_id=7 AND session_id='session-race' AND id<>'orig-1'")
            .execute(&pool)
            .await
            .unwrap();

        let claimed_a = super::claim_with_request_key(
            pool.clone(),
            1,
            owner,
            &body,
            "binding-a".into(),
            false,
            Some(&key_other),
        )
        .await
        .unwrap();
        assert!(claimed_a.owns_continuation());
        assert!(matches!(
            super::ReceiptFork::from_history(2, 7, Some("session-race"), &key_other, &body)
                .claim(pool.clone(), 2, "binding-b", owner)
                .await,
            Err(AppError::Conflict(_))
        ));
        claimed_a.release_rejected_prepare().await.unwrap();
    }

    /// 在指定数据库驱动上验证 confirm_recovery（冷恢复与热接管）及多连接真并发下的跨网关双向互斥。
    /// @param driver 数据库驱动（`sqlite` 或 `postgres`）。@param dsn 隔离测试数据库连接串。@return 无。
    async fn verify_confirm_recovery_and_concurrent_fork_claim_mutex(driver: &str, dsn: &str) {
        use crate::store::db::init_db;

        install_default_drivers();
        let pool = init_db(driver, dsn).await.unwrap();
        migrate(&pool, driver).await.unwrap();
        let run_tag = uuid::Uuid::new_v4().simple().to_string();
        let mut account_ids = Vec::new();
        for suffix in ["a", "b"] {
            let name = format!("drain-mutex-{run_tag}-{suffix}");
            let account_id: i64 = sqlx::query_scalar(
                "INSERT INTO accounts(name,email,token,device_id,request_backend)
                 VALUES($1,$2,'fixture',$3,$4) RETURNING id",
            )
            .bind(&name)
            .bind(format!("{name}@test.invalid"))
            .bind(format!("dev-{name}"))
            .bind(super::TUI_V2)
            .fetch_one(&pool)
            .await
            .unwrap();
            account_ids.push(account_id);
        }
        let (acct_a, acct_b) = (account_ids[0], account_ids[1]);

        let body = json!({
            "messages": [
                {"role": "user", "content": "恢复路径互斥"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "tool_rec", "name": "Read", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool_rec", "content": "ok"}]}
            ]
        });
        let rec_session = format!("session-rec-{run_tag}");
        let owner = (7, Some(rec_session.as_str()));
        let key_same = [0x33u8; 32];
        let key_clean = [0x44u8; 32];

        // 1. 原轮落盘为 ORPHANED_WAITING 时，B 先活跃分叉或终态完成 -> A 冷恢复与热接管均须返回 409 Conflict。
        let orphan_marker = format!(
            "#{:020}E{}",
            super::now_ms() + 60_000,
            super::tool_digest(r#"["tool_rec"]"#)
        );
        sqlx::query("INSERT INTO tui_native_turns VALUES($1,$2,7,$3,'binding-a',$4,$5)")
            .bind(format!("rec-1-{run_tag}"))
            .bind(acct_a)
            .bind(&rec_session)
            .bind(super::ORPHANED_WAITING)
            .bind(&orphan_marker)
            .execute(&pool)
            .await
            .unwrap();
        let mut fork_b =
            super::ReceiptFork::from_history(acct_b, 7, Some(rec_session.as_str()), &key_same, &body)
                .claim(pool.clone(), acct_b, "binding-b", owner)
                .await
                .unwrap();
        let fetch_row = || async {
            super::recovery_row(&pool, 7, Some(rec_session.as_str()), &body)
                .await
                .unwrap()
                .unwrap()
        };
        let mut cold_pending = fetch_row()
            .await
            .pending(pool.clone(), acct_a, "binding-a", owner, &body, Some(&key_same))
            .unwrap();
        assert!(matches!(
            cold_pending.confirm_recovery(true, false).await,
            Err(AppError::Conflict(_))
        ));
        let mut live_pending = fetch_row()
            .await
            .pending(pool.clone(), acct_a, "binding-a", owner, &body, Some(&key_same))
            .unwrap();
        assert!(matches!(
            live_pending.confirm_recovery(false, true).await,
            Err(AppError::Conflict(_))
        ));

        // B 完成后写入终态标记 -> confirm_recovery 仍拦截 409 Conflict。
        fork_b.mark_submitted();
        fork_b.finish(Some((vec![], None))).await.unwrap();
        let mut after_finish = fetch_row()
            .await
            .pending(pool.clone(), acct_a, "binding-a", owner, &body, Some(&key_same))
            .unwrap();
        assert!(matches!(
            after_finish.confirm_recovery(true, false).await,
            Err(AppError::Conflict(_))
        ));

        // B 收到 4xx 拒绝并调用 retire_rejection() 后，A 使用同一摘要恢复可正常成功。
        let mut rejected_b =
            super::ReceiptFork::from_history(acct_b, 7, Some(rec_session.as_str()), &key_clean, &body)
                .claim(pool.clone(), acct_b, "binding-b", owner)
                .await
                .unwrap();
        rejected_b.mark_submitted();
        rejected_b.retire_rejection().await.unwrap();
        let mut clean_pending = fetch_row()
            .await
            .pending(pool.clone(), acct_a, "binding-a", owner, &body, Some(&key_clean))
            .unwrap();
        clean_pending.confirm_recovery(true, false).await.unwrap();
        clean_pending.release_rejected_prepare().await.unwrap();

        // 2. 多连接真并发竞态：ReceiptFork::claim 与 claim_with_request_key / confirm_recovery 同毫秒竞争，
        //    每轮必须且仅有一方胜出，败方命中 Conflict。
        for round in 0..8u8 {
            let tool_id = format!("tool_par_{run_tag}_{round}");
            let session_id = format!("session-par-{run_tag}-{round}");
            let row_id = format!("par-{run_tag}-{round}");
            let par_body = json!({
                "messages": [
                    {"role": "user", "content": format!("并发轮次 {round}")},
                    {"role": "assistant", "content": [{"type": "tool_use", "id": &tool_id, "name": "Read", "input": {}}]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": &tool_id, "content": "done"}]}
                ]
            });
            let par_owner = (7, Some(session_id.as_str()));
            let key = [0x80u8.wrapping_add(round); 32];
            let tools_json = serde_json::to_string(&[&tool_id]).unwrap();
            let fork = super::ReceiptFork::from_history(acct_b, 7, Some(session_id.as_str()), &key, &par_body);
            if round % 2 == 0 {
                sqlx::query("INSERT INTO tui_native_turns VALUES($1,$2,7,$3,'binding-a',$4,$5)")
                    .bind(&row_id)
                    .bind(acct_a)
                    .bind(&session_id)
                    .bind(TUI_V2_RECEIPT_VERSION)
                    .bind(&tools_json)
                    .execute(&pool)
                    .await
                    .unwrap();
                let (fork_res, orig_res) = tokio::join!(
                    fork.claim(pool.clone(), acct_b, "binding-b", par_owner),
                    super::claim_with_request_key(
                        pool.clone(),
                        acct_a,
                        par_owner,
                        &par_body,
                        "binding-a".into(),
                        false,
                        Some(&key),
                    )
                );
                let wins = usize::from(fork_res.is_ok()) + usize::from(orig_res.is_ok());
                assert_eq!(wins, 1, "并发热续与分叉 round={round} 必须严格仅有一方胜出");
                match (fork_res, orig_res) {
                    (Ok(turn), Err(AppError::Conflict(_))) | (Err(AppError::Conflict(_)), Ok(turn)) => {
                        turn.release_rejected_prepare().await.unwrap();
                    }
                    (f, o) => panic!("round={round} 出现非预期竞争结果: fork={:?}, orig={:?}", f.err(), o.err()),
                }
            } else {
                let marker = format!(
                    "#{:020}E{}",
                    super::now_ms() + 60_000,
                    super::tool_digest(&tools_json)
                );
                sqlx::query("INSERT INTO tui_native_turns VALUES($1,$2,7,$3,'binding-a',$4,$5)")
                    .bind(&row_id)
                    .bind(acct_a)
                    .bind(&session_id)
                    .bind(super::ORPHANED_WAITING)
                    .bind(&marker)
                    .execute(&pool)
                    .await
                    .unwrap();
                let rec = super::recovery_row(&pool, 7, Some(session_id.as_str()), &par_body)
                    .await
                    .unwrap()
                    .unwrap();
                let mut pending = rec
                    .pending(pool.clone(), acct_a, "binding-a", par_owner, &par_body, Some(&key))
                    .unwrap();
                let (fork_res, rec_res) = tokio::join!(
                    fork.claim(pool.clone(), acct_b, "binding-b", par_owner),
                    pending.confirm_recovery(true, false),
                );
                let wins = usize::from(fork_res.is_ok()) + usize::from(rec_res.is_ok());
                assert_eq!(wins, 1, "并发恢复与分叉 round={round} 必须严格仅有一方胜出");
                match (fork_res, rec_res) {
                    (Ok(turn), Err(AppError::Conflict(_))) => {
                        turn.release_rejected_prepare().await.unwrap();
                    }
                    (Err(AppError::Conflict(_)), Ok(())) => {
                        pending.release_rejected_prepare().await.unwrap();
                    }
                    (f, r) => panic!("round={round} 出现非预期恢复竞争结果: fork={:?}, rec={:?}", f.err(), r.err()),
                }
            }
        }
        pool.close().await;
    }

    /// 跨网关恢复与分叉互斥（SQLite WAL 多连接真并发）。@return 无。
    #[tokio::test]
    async fn confirm_recovery_and_concurrent_fork_claim_are_mutually_exclusive() {
        let db_path = std::env::temp_dir().join(format!(
            "tui-native-drain-mutex-{}.sqlite",
            uuid::Uuid::new_v4()
        ));
        let dsn = format!("sqlite://{}?mode=rwc", db_path.display());
        verify_confirm_recovery_and_concurrent_fork_claim_mutex("sqlite", &dsn).await;
        let _ = std::fs::remove_file(&db_path);
        let _ = std::fs::remove_file(format!("{}-wal", db_path.display()));
        let _ = std::fs::remove_file(format!("{}-shm", db_path.display()));
    }

    /// 跨网关恢复与分叉互斥（PostgreSQL 多连接行锁与 READ COMMITTED 快照验证）。@return 无。
    #[tokio::test]
    #[ignore = "需要 FLOWER_TUI_DRAIN_MUTEX_TEST_PG_DSN 指向独立临时 PostgreSQL 数据库"]
    async fn confirm_recovery_and_concurrent_fork_claim_are_mutually_exclusive_postgres() {
        let dsn = std::env::var("FLOWER_TUI_DRAIN_MUTEX_TEST_PG_DSN")
            .expect("须指定一次性 PostgreSQL 测试库");
        verify_confirm_recovery_and_concurrent_fork_claim_mutex("postgres", &dsn).await;
    }
}
