//! AGY 工具批次回执，状态更新只接受当前请求所有者。
use std::array::from_fn;
use std::iter::once;

use hex::{decode_to_slice, encode};
use serde::Serialize;
use serde_json::Value;
use sha2::{Digest, Sha256};
use sqlx::{AnyConnection, AnyPool, Row, any::AnyRow};

use crate::error::AppError;
use crate::model::account::AgyClientExtensions;
use crate::model::request_diagnostics::HistoryForkDiagnostic;
use crate::service::runtime_transport::now_ms;

use super::replay::SortedJson;
use super::{AGY_REQUEST_SECONDS, AGY_TOOL_WAIT_LIMIT, SubmittedToolInput};

/// 同一追问在 V2 三种输入范围下的身份，以及升级前的原文身份。
#[derive(Clone)]
pub(super) struct FollowupKeys {
    pub(super) applied: String,
    pub(super) ignored: String,
    // 每项由首次派发的四个开关选择。身份包含选择本身，避免拿关闭项的投影匹配已开启的原响应。
    extensions: Box<[String; 16]>,
    pub(super) legacy: String,
}

impl FollowupKeys {
    /// 供重读和发送前竞争查询的同一组候选。@return 原三档、扩展各组合及旧键。
    pub(super) fn ids(&self) -> impl Iterator<Item = &String> {
        [&self.applied, &self.ignored]
            .into_iter()
            .chain(self.extensions.iter())
            .chain(once(&self.legacy))
    }

    /// 取本次提交实际选择的扩展身份。@param options 冻结选项。@return 派发键。
    pub(super) fn extension(&self, options: AgyClientExtensions) -> &String {
        &self.extensions[options.mask() as usize]
    }

    /// 恢复发送可能只改变正文身份，原批次键仍由旧尝试持有。@param body 已落盘的身份。@return 匹配结果。
    pub(super) fn matches_body(&self, body: &str) -> bool {
        self.ignored == body || self.extensions.iter().any(|id| id == body)
    }

    /// 反查已落盘正文身份对应的扩展选择。@param body 已登记的正文身份。@return 命中扩展键时返回原选项。
    pub(super) fn extension_options(&self, body: &str) -> Option<AgyClientExtensions> {
        self.extensions
            .iter()
            .position(|id| id == body)
            .map(|mask| AgyClientExtensions::from_mask(mask as i32))
    }
}

/// 原始批次及允许查找的别名。
#[derive(Clone)]
pub(super) struct BatchKey {
    pub(super) exact: String,
    token: i64,
    calls: String,
    prefix: String,
    legacy_prefix: Option<String>,
    pub(super) shape: String,
    pub(super) followup: Option<FollowupKeys>,
    pub(super) text_history: bool,
    pub(super) history_fork: Option<AppError>,
    pub(super) history_fork_detail: Option<HistoryForkDiagnostic>,
    legacy: Option<(String, String)>,
}

/// 规范化工具批次前缀行供持久化 `prefix_key` 哈希：补齐 Gemini 缺省 `role: "user"`、
/// 剥离中转注入的绕过占位 `thoughtSignature` 及历史轮中被剥离的调用/结果 `id`，
/// 确保热轮释放后、跨网关或重启场景下无 ID 重试稳定命中原持久化回执而不二次生成。
/// @param row 单条 Gemini 历史记录。@return 规范化后的历史副本。
fn canonical_prefix_row(row: &Value) -> Value {
    let Some(fields) = row.as_object() else {
        return row.clone();
    };
    let mut normalized = fields.clone();
    let role = normalized
        .get("role")
        .and_then(Value::as_str)
        .unwrap_or("user")
        .to_owned();
    normalized
        .entry("role".to_owned())
        .or_insert_with(|| Value::String("user".into()));
    if let Some(parts) = normalized.get_mut("parts").and_then(Value::as_array_mut) {
        for part in parts {
            let Some(part_obj) = part.as_object_mut() else {
                continue;
            };
            if role == "model"
                && part_obj
                    .get("thoughtSignature")
                    .and_then(Value::as_str)
                    .is_some_and(super::is_gemini_bypass_signature)
            {
                part_obj.shift_remove("thoughtSignature");
            }
            for field in ["functionCall", "functionResponse"] {
                if let Some(call_obj) = part_obj.get_mut(field).and_then(Value::as_object_mut) {
                    call_obj.shift_remove("id");
                }
            }
        }
    }
    Value::Object(normalized)
}

impl BatchKey {
    /// 基于同一调用范围记录严格身份、稳定 ID 及缺 ID 的历史别名。参数只进入缺 ID 时的前缀别名，
    /// 按 ID 命中时由形状核对工具名称。
    /// @param token 调用方。@param model 公开型号。@param prefix 原历史。@param calls 按序调用。@return 已规范化的键。
    pub(super) fn new(token: i64, model: &str, prefix: &[Value], calls: &[Value]) -> Self {
        let raw_prefix: Vec<_> = prefix.iter().map(SortedJson).collect();
        let canonical_rows: Vec<_> = prefix.iter().map(canonical_prefix_row).collect();
        let canonical_prefix: Vec<_> = canonical_rows.iter().map(SortedJson).collect();
        let empty = Value::Object(Default::default());
        let arguments: Vec<_> = calls
            .iter()
            .map(|call| {
                (
                    &call["name"],
                    SortedJson(call.get("args").unwrap_or(&empty)),
                )
            })
            .collect();
        let ids: Option<Vec<_>> = calls
            .iter()
            .map(|call| call["id"].as_str().filter(|id| !id.is_empty()))
            .collect();
        let names: Vec<_> = calls.iter().map(|call| &call["name"]).collect();
        // 别名也要能发现其他令牌持有的旧批次，严格主键才按调用人隔离。
        let by_prefix = digest((model, &canonical_prefix, &arguments));
        let raw_by_prefix = digest((model, &raw_prefix, &arguments));
        let legacy_prefix = (raw_by_prefix != by_prefix).then_some(raw_by_prefix.clone());
        // 完整调用 ID 已唯一确定原批次。客户端回写历史时会补全工具声明的默认参数（如 Edit 的
        // replace_all=false），严格身份只核对名称和 ID；缺少 ID 的旧中转仍由前缀与参数区分。
        let identity = if ids.is_some() {
            digest((model, &raw_prefix, &names))
        } else {
            by_prefix.clone()
        };
        // 升级前登记的严格身份及形状含参数，只用于接续这些尚未过期的旧回执。
        let legacy = ids
            .is_some()
            .then(|| (digest((token, &raw_by_prefix, &ids)), digest(&arguments)));
        Self {
            exact: digest((token, &identity, &ids)),
            token,
            calls: ids.map_or_else(String::new, |ids| digest((model, ids))),
            prefix: by_prefix,
            legacy_prefix,
            shape: digest(&names),
            followup: None,
            text_history: false,
            history_fork: None,
            history_fork_detail: None,
            legacy,
        }
    }

    /// 查到升级前登记的回执时改用其原身份，后续核对、分支和后继键与原记录一致。
    /// @param receipt 本次按入站批次查到的回执。@return 已改用旧身份时为真。
    pub(super) fn adopt_legacy(&mut self, receipt: Option<&Receipt>) -> bool {
        let Some((exact, shape)) = &self.legacy else {
            return false;
        };
        if receipt.is_none_or(|receipt| receipt.key != *exact) || self.exact == *exact {
            return false;
        }
        self.exact = exact.clone();
        self.shape = shape.clone();
        true
    }

    /// 返回升级前派生的同一批次身份，供兼容测试登记旧回执。@return 旧严格身份及形状。
    #[cfg(test)]
    pub(super) fn legacy_identity(&self) -> Self {
        let (exact, shape) = self.legacy.clone().expect("带 ID 的批次有旧身份");
        Self {
            exact,
            shape,
            ..self.clone()
        }
    }

    /// 当前身份是否能凭完整公开历史独立执行。@return 可按普通账号准入时为真。
    pub(super) fn is_portable_history(&self) -> bool {
        self.followup.is_some() || self.history_fork.is_some()
    }

    /// 在选号前派生全部可能的追问身份。@param parent 原回执。@param raw 完整正文摘要。
    /// @param input 实际用户输入。@param options 生效选项。@param system 客户端系统词。
    /// @param extensions 按生效范围计算的扩展及用户提醒摘要。@return 追问的派发键和重读别名。
    pub(super) fn followup<T: Serialize>(
        parent: &Receipt,
        raw: &str,
        input: &SubmittedToolInput,
        options: impl Serialize,
        system: impl Serialize,
        extensions: impl Fn(AgyClientExtensions) -> T,
    ) -> Self {
        let prefix = digest(("tui_followup_input", &parent.key, input.digest));
        let ignored = digest(("tui_followup_default", &prefix, options));
        let applied = digest(("tui_followup_system", &ignored, system));
        let extensions: Box<[String; 16]> = Box::new(from_fn(|mask| {
            let options = AgyClientExtensions::from_mask(mask as i32);
            digest((
                "tui_followup_extensions",
                &prefix,
                mask,
                extensions(options),
            ))
        }));
        // 同一入站请求在不同策略间仍只有一个赢家。旧系统词键会省略动态令牌、内置技能及用户提醒，
        // 以四项全开的投影补齐这些差异。实际忽略的条目仍由选中的批次主键去重。
        let request = digest((&applied, &extensions[15]));
        Self {
            prefix,
            legacy_prefix: None,
            exact: applied.clone(),
            token: parent.token,
            calls: format!("tui:{request}"),
            shape: parent.shape.clone(),
            followup: Some(FollowupKeys {
                applied,
                ignored,
                extensions,
                legacy: digest(("tui_tool_followup", &parent.key, raw)),
            }),
            text_history: false,
            history_fork: None,
            history_fork_detail: None,
            legacy: None,
        }
    }

    /// 以完整正文登记同会话中的文字或图片续问。@param token 入口令牌。@param model 公开模型。
    /// @param session 显式会话。@param body 正文摘要。@return 独立于工具组的重读身份。
    pub(super) fn text_history(token: i64, model: &str, session: &str, body: &str) -> Self {
        let exact = digest(("tui_text_history", token, model, session, body));
        Self {
            prefix: exact.clone(),
            legacy_prefix: None,
            exact,
            token,
            calls: String::new(),
            shape: String::new(),
            followup: None,
            text_history: true,
            history_fork: None,
            history_fork_detail: None,
            legacy: None,
        }
    }

    /// 已核对原批次归属的分支按实际投递内容定位，避免原始前缀再次带入已省略的提醒。
    /// @param model 公开型号。@param session 调用方会话。@param body 包含工具身份的有效正文摘要。
    /// @return 保留旧工具分支权限和回退条件的新身份。
    pub(super) fn extension_fork(&self, model: &str, session: Option<&str>, body: &str) -> Self {
        let prefix = digest(("tui_extension_fork", self.token, model, session, body));
        Self {
            exact: digest((&prefix, None::<&str>)),
            prefix,
            legacy_prefix: None,
            ..self.clone()
        }
    }

    /// 同一续问的前一次执行不可重读后，生成同一前缀上的下一次身份。
    /// @param previous 前一次执行的尝试。@return 与首次身份共用前缀的后继键。
    pub(super) fn history_after(&self, previous: &str) -> Self {
        Self {
            exact: digest((&self.prefix, previous)),
            ..self.clone()
        }
    }

    /// 生成同一显式会话中新一笔历史执行的身份。
    /// @param session 已鉴权的公开会话。@param body 本次正文摘要。
    /// @param fallback 原协议错误。@param previous 上一分支失败的尝试。@return 独立且可重读的身份。
    pub(super) fn history_fork(
        &self,
        session: &str,
        body: &str,
        fallback: AppError,
        previous: Option<&str>,
    ) -> Self {
        let prefix = digest(("tui_history_fork", &self.exact, session, body));
        Self {
            exact: digest((&prefix, previous)),
            prefix,
            legacy_prefix: None,
            token: self.token,
            calls: String::new(),
            shape: self.shape.clone(),
            followup: None,
            text_history: false,
            history_fork: Some(fallback),
            history_fork_detail: None,
            legacy: None,
        }
    }

    /// 为历史分叉键附加脱敏结构化触发诊断，不参与任何哈希主键计算。
    /// @param detail 受控分叉诊断元数据。@return 携带诊断信息的键副本。
    pub(super) fn with_history_fork_detail(mut self, detail: HistoryForkDiagnostic) -> Self {
        self.history_fork_detail = Some(detail);
        self
    }
}

/// 计算已经规范化的记录摘要。@param value 可序列化值。@return SHA-256 的十六进制值。
pub(super) fn digest(value: impl Serialize) -> String {
    let mut hash = Sha256::new();
    serde_json::to_writer(&mut hash, &value).expect("已验证的 JSON 可序列化");
    format!("{:x}", hash.finalize())
}

/// 单条受信回执的快照。
#[derive(Clone)]
pub(super) struct Receipt {
    pub(super) key: String,
    /// 由原工具轮发布时冻结，跨停放和重启保留。
    pub(super) client_extensions: Option<AgyClientExtensions>,
    /// 非扩展回执恢复切入扩展账号时暂存本次锁定的选项，未发送撤回时可回滚。
    pub(super) recovery_extensions: Option<AgyClientExtensions>,
    pub(super) token: i64,
    pub(super) account: i64,
    pub(super) recovery_account: Option<i64>,
    pub(super) scope: String,
    pub(super) shape: String,
    pub(super) source: String,
    pub(super) source_closed: bool,
    pub(super) attempt: String,
    pub(super) body: String,
    pub(super) phase: String,
    pub(super) recovered: bool,
    pub(super) signatures: Vec<Option<String>>,
}

impl Receipt {
    /// 已收口追问转交给别的账号时保留原归属，支持未发送撤回。@return 本次派发账号。
    pub(super) fn delivery_account(&self) -> i64 {
        self.recovery_account.unwrap_or(self.account)
    }

    /// 返回本次实际派发生效的扩展选择，兼顾首次冻结和恢复切入。@return 生效扩展选项。
    pub(super) fn delivery_extensions(&self) -> Option<AgyClientExtensions> {
        self.client_extensions.or(self.recovery_extensions)
    }

    /// 判断回填是否尚未提交且来源作业已确认收口。@return 已关闭的 V2 工具回执为真。
    pub(super) fn closed_tui_tool_source(&self) -> bool {
        self.source_closed
            && self.phase == "ready"
            && self.scope.starts_with("tui:")
            && !self.source.is_empty()
            && self.attempt.is_empty()
    }

    /// 构造已交付工具轮或待发送的首次历史标记。
    /// @param key 批次。@param account 账号。@param scope 会话。@param source 原轮。@param signatures 签名摘要。@return 回执初值。
    pub(super) fn new(
        key: &BatchKey,
        account: i64,
        scope: String,
        source: Option<&str>,
        signatures: Vec<Option<String>>,
    ) -> Self {
        Self {
            key: key.exact.clone(),
            client_extensions: None,
            recovery_extensions: None,
            token: key.token,
            account,
            recovery_account: None,
            scope,
            shape: key.shape.clone(),
            source: source.unwrap_or_default().into(),
            source_closed: source.is_none(),
            attempt: String::new(),
            body: String::new(),
            phase: if source.is_some() { "waiting" } else { "ready" }.into(),
            recovered: false,
            signatures,
        }
    }
}

/// 保管持久发送边界。所有写入按原批次和当前尝试比较更新。
#[derive(Clone)]
pub(super) struct ReceiptStore(pub(super) AnyPool);

fn storage_error(error: sqlx::Error) -> AppError {
    tracing::error!(error = %error, "AGY工具回执存储失败");
    AppError::ServiceUnavailable("AGY工具回执暂时不可用".into())
}

fn expires() -> i64 {
    (now_ms() + (AGY_TOOL_WAIT_LIMIT.as_secs() + AGY_REQUEST_SECONDS as u64) * 1000) as i64
}

/// 投影可持久化的会话作用域。@param session 已核对会话。@return 会话摘要，缺失时为空字符串。
pub(super) fn session_scope(session: Option<&str>) -> String {
    session.map_or_else(String::new, digest)
}

impl ReceiptStore {
    /// 登记实际发布的批次或已取得发送权的首笔历史。@param key 批次。@param receipt 可信初值。@return 此次成功新增。
    pub(super) async fn insert(&self, key: &BatchKey, receipt: &Receipt) -> Result<bool, AppError> {
        if receipt.client_extensions.is_some() {
            // 其他网关一旦看到工具回执，必须同时能按原范围核对它的实际输入。
            let mut transaction = self.0.begin().await.map_err(storage_error)?;
            let inserted = Self::insert_on(&mut transaction, key, receipt).await?;
            transaction.commit().await.map_err(storage_error)?;
            return Ok(inserted);
        }
        let mut connection = self.0.acquire().await.map_err(storage_error)?;
        Self::insert_on(&mut connection, key, receipt).await
    }

    async fn insert_on(
        connection: &mut AnyConnection,
        key: &BatchKey,
        receipt: &Receipt,
    ) -> Result<bool, AppError> {
        sqlx::query("DELETE FROM agy_tool_receipts WHERE expires_ms <= $1")
            .bind(now_ms() as i64)
            .execute(&mut *connection)
            .await
            .map_err(storage_error)?;
        let new = sqlx::query(
            "INSERT INTO agy_tool_receipts VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15)
             ON CONFLICT DO NOTHING",
        )
        .bind(&key.exact)
        .bind(&key.calls)
        .bind(&key.prefix)
        .bind(&key.shape)
        .bind(key.token)
        .bind(receipt.account)
        .bind(&receipt.scope)
        .bind(&receipt.source)
        .bind(&receipt.attempt)
        .bind(&receipt.body)
        .bind(&receipt.phase)
        .bind(i64::from(receipt.recovered))
        .bind(i64::from(receipt.source_closed))
        .bind(expires())
        .bind(serde_json::to_string(&receipt.signatures).expect("固定的签名摘要可序列化"))
        .execute(&mut *connection)
        .await
        .map_err(storage_error)?;
        if new.rows_affected() != 1 {
            return Ok(false);
        }
        // 工具发布和独立追问首次发送都经过此处。只有主键的赢家能在同一事务写入选项。
        if let Some(options) = receipt.client_extensions {
            sqlx::query(
                "INSERT INTO agy_tool_client_extensions(batch_key,options,builtin_claude_skills) VALUES ($1,$2,$3)",
            )
            .bind(&key.exact)
            .bind(options.legacy_mask())
            .bind(i32::from(options.builtin_claude_skills))
            .execute(&mut *connection)
            .await
            .map_err(storage_error)?;
        }
        Ok(true)
    }

    /// 严格身份（含升级前的旧身份）优先，省略 ID 时用同前缀且唯一的批次。
    /// @param key 入站批次身份。@return 严格或唯一别名，多个别名属冲突。
    pub(super) async fn find(&self, key: &BatchKey) -> Result<Option<Receipt>, AppError> {
        if let Some(keys) = &key.followup {
            // 同时查找原请求、全部忽略、仅保留扩展以及升级前的全文键。无可接回的未决追问
            // 即使元数据改变，仍需按原输入核对；已成功的其它有效选项则保留独立身份。
            let mut query = sqlx::query(
                "WITH variants(id) AS (VALUES ($6),($7),($8),($9),($10),($11),($12),($13),($14),($15),($16),($17),($18),($19),($20),($21))
                 SELECT batch_key,call_shape,token_id,account_id,session_scope,source_id,source_closed,attempt_id,body_key,phase,recovered,signature_keys,
                 COALESCE((SELECT options + builtin_claude_skills * 8 FROM agy_tool_client_extensions e WHERE e.batch_key=r.batch_key), -1) AS extension_options
                 FROM agy_tool_receipts r
                 WHERE expires_ms > $5 AND (batch_key IN ($1,$2,$3) OR batch_key IN (SELECT id FROM variants)
                     OR (prefix_key=$4 AND (body_key=$2 OR body_key IN (SELECT id FROM variants) OR phase IN ('sending','failed'))))
                 ORDER BY CASE WHEN batch_key=$1 THEN 0 WHEN batch_key=$2 THEN 1
                     WHEN batch_key IN (SELECT id FROM variants) THEN 2 WHEN batch_key=$3 THEN 3
                     WHEN body_key=$2 OR body_key IN (SELECT id FROM variants) THEN 4
                     WHEN phase='failed' THEN 5 ELSE 6 END,
                     expires_ms DESC,batch_key LIMIT 1",
            )
            .bind(&keys.applied).bind(&keys.ignored).bind(&keys.legacy)
            .bind(&key.prefix).bind(now_ms() as i64);
            for id in keys.extensions.iter() {
                query = query.bind(id);
            }
            let row = query.fetch_optional(&self.0).await.map_err(storage_error)?;
            return row.as_ref().map(Self::decode).transpose();
        }
        // 升级前登记的回执同样是严格命中，不与别名一起判定冲突。
        let legacy = key
            .legacy
            .as_ref()
            .map_or(key.exact.as_str(), |(exact, _)| exact);
        let legacy_prefix = key.legacy_prefix.as_deref().unwrap_or("");
        let rows = sqlx::query(
            "SELECT batch_key,call_shape,token_id,account_id,session_scope,source_id,source_closed,attempt_id,body_key,phase,recovered,signature_keys,
                 COALESCE((SELECT options + builtin_claude_skills * 8 FROM agy_tool_client_extensions e WHERE e.batch_key=r.batch_key), -1) AS extension_options
             FROM agy_tool_receipts r
             WHERE expires_ms > $4 AND (batch_key IN ($1,$5) OR (call_key=$2 AND $2<>'')
                 OR ((prefix_key=$3 OR (prefix_key=$6 AND $6<>'')) AND ($2='' OR call_key='')))
             ORDER BY CASE WHEN batch_key IN ($1,$5) THEN 0 ELSE 1 END LIMIT 2",
        )
        .bind(&key.exact).bind(&key.calls).bind(&key.prefix).bind(now_ms() as i64).bind(legacy).bind(legacy_prefix)
        .fetch_all(&self.0).await.map_err(storage_error)?;
        let Some(row) = rows.first() else {
            return Ok(None);
        };
        let found: String = row.try_get("batch_key").map_err(storage_error)?;
        if found != key.exact && found != legacy && rows.len() > 1 {
            return Err(AppError::Conflict("AGY 工具批次的原回执有歧义".into()));
        }
        Self::decode(row).map(Some)
    }

    /// 读取同一独立历史的最新执行。仍可接回的分支优先，最早的尝试过期也能找到后续分支。
    /// @param key 本次独立历史的作用域及正文身份。@return 当前有效记录。
    pub(super) async fn find_history_fork(
        &self,
        key: &BatchKey,
    ) -> Result<Option<Receipt>, AppError> {
        let row = sqlx::query(
            "SELECT batch_key,call_shape,token_id,account_id,session_scope,source_id,source_closed,attempt_id,body_key,phase,recovered,signature_keys,
             COALESCE((SELECT options + builtin_claude_skills * 8 FROM agy_tool_client_extensions e WHERE e.batch_key=receipt.batch_key), -1) AS extension_options
             FROM agy_tool_receipts receipt
             WHERE prefix_key=$1 AND token_id=$2 AND call_key='' AND expires_ms>$3
               AND NOT EXISTS (SELECT 1 FROM agy_tool_receipts successor WHERE successor.prefix_key=$1
                   AND successor.source_id=receipt.attempt_id AND successor.attempt_id<>receipt.attempt_id
                   AND successor.expires_ms>$3)
             LIMIT 1",
        )
        .bind(&key.prefix).bind(key.token).bind(now_ms() as i64)
        .fetch_optional(&self.0).await.map_err(storage_error)?;
        row.as_ref().map(Self::decode).transpose()
    }

    fn decode(row: &AnyRow) -> Result<Receipt, AppError> {
        let signatures: String = row.try_get("signature_keys").map_err(storage_error)?;
        let signatures = serde_json::from_str(&signatures)
            .map_err(|_| AppError::ServiceUnavailable("AGY工具签名回执无效".into()))?;
        // SQLite 的 Any 驱动对空表达式缺少类型信息。-1 表示旧策略，0 表示已启用扩展且三项均关闭。
        let options: i32 = row.try_get("extension_options").map_err(storage_error)?;
        Ok(Receipt {
            key: row.try_get("batch_key").map_err(storage_error)?,
            client_extensions: (options >= 0).then(|| AgyClientExtensions::from_mask(options)),
            recovery_extensions: None,
            token: row.try_get("token_id").map_err(storage_error)?,
            account: row.try_get("account_id").map_err(storage_error)?,
            recovery_account: None,
            scope: row.try_get("session_scope").map_err(storage_error)?,
            shape: row.try_get("call_shape").map_err(storage_error)?,
            source: row.try_get("source_id").map_err(storage_error)?,
            source_closed: row
                .try_get::<i64, _>("source_closed")
                .map_err(storage_error)?
                != 0,
            attempt: row.try_get("attempt_id").map_err(storage_error)?,
            body: row.try_get("body_key").map_err(storage_error)?,
            phase: row.try_get("phase").map_err(storage_error)?,
            recovered: row.try_get::<i64, _>("recovered").map_err(storage_error)? != 0,
            signatures,
        })
    }

    /// 按本次回执的实际尝试读取原输入，避免归还发送权后误用后继证明。
    /// @param receipt 当前回执。@return 已提交的输入边界，旧版记录为空。
    pub(super) async fn submitted_input(
        &self,
        receipt: &Receipt,
    ) -> Result<Option<SubmittedToolInput>, AppError> {
        let row: Option<(i64, String)> = sqlx::query_as(
            "SELECT part_count,input_digest FROM agy_tool_input_proofs WHERE batch_key=$1 AND attempt_id=$2",
        )
        .bind(&receipt.key)
        .bind(&receipt.attempt)
        .fetch_optional(&self.0)
        .await
        .map_err(storage_error)?;
        Ok(row.and_then(|(count, encoded)| {
            let mut digest = [0; 32];
            decode_to_slice(encoded, &mut digest).ok()?;
            Some(SubmittedToolInput {
                count: usize::try_from(count).ok()?,
                digest,
            })
        }))
    }

    /// 原子取得实际发送权，同时登记已核验的用户输入边界。
    /// @param previous 原快照。@param fresh 首次历史的批次。@param attempt 本次请求。
    /// @param body 完整正文摘要。@param scope 会话。@param close_source 原热轮已缺失或确认收口。
    /// @param input 工具结果和旧输入的摘要。@return 是否取得发送权。
    pub(super) async fn start_sending(
        &self,
        previous: &Receipt,
        fresh: Option<&BatchKey>,
        attempt: &str,
        body: &str,
        scope: &str,
        close_source: bool,
        input: Option<&SubmittedToolInput>,
    ) -> Result<bool, AppError> {
        // 另一网关读到 sending 时必须能一起读到输入证明和扩展标记。普通续问仍沿单条写入路径。
        let record_recovery_extensions = fresh.is_none()
            && previous.client_extensions.is_none()
            && previous.recovery_extensions.is_some();
        let mut transaction = if input.is_some()
            || fresh.is_some() && previous.client_extensions.is_some()
            || record_recovery_extensions
        {
            Some(self.0.begin().await.map_err(storage_error)?)
        } else {
            None
        };
        let mut connection;
        let db = if let Some(tx) = transaction.as_deref_mut() {
            tx
        } else {
            connection = self.0.acquire().await.map_err(storage_error)?;
            &mut *connection
        };
        let claimed = if let Some(key) = fresh {
            let mut next = previous.clone();
            next.phase = "sending".into();
            next.attempt = attempt.into();
            next.body = body.into();
            next.source_closed |= close_source;
            Self::insert_on(db, key, &next).await?
        } else {
            // 原热轮随重启消失并切入独立历史时，须与发送权 CAS 原子落盘 source_closed=1，
            // 避免后续失败或回退保留陈旧的 source_closed=0 阻断历史恢复。
            let row = sqlx::query(
                "UPDATE agy_tool_receipts SET phase='sending',attempt_id=$1,body_key=$2,
                    recovered=$3,expires_ms=$4,account_id=$11,
                    session_scope=CASE WHEN session_scope='' THEN $9 ELSE session_scope END,
                    source_closed=CASE WHEN $10=1 THEN 1 ELSE source_closed END
                 WHERE batch_key=$5 AND (phase=$6 OR ($6='waiting' AND phase='ready'))
                     AND attempt_id=$7 AND expires_ms>$8
                     AND (session_scope='' OR session_scope=$9)",
            )
            .bind(attempt)
            .bind(body)
            .bind(i64::from(previous.recovered || previous.phase == "retry"))
            .bind(expires())
            .bind(&previous.key)
            .bind(&previous.phase)
            .bind(&previous.attempt)
            .bind(now_ms() as i64)
            .bind(scope)
            .bind(i64::from(close_source))
            .bind(previous.delivery_account())
            .execute(&mut *db)
            .await
            .map_err(storage_error)?;
            row.rows_affected() == 1
        };
        if claimed
            && record_recovery_extensions
            && let Some(options) = previous.recovery_extensions
        {
            // 非扩展尝试恢复切入扩展账号时，与发送权 CAS 原子落盘本次锁定的扩展选择。
            sqlx::query(
                "INSERT INTO agy_tool_client_extensions(batch_key,options,builtin_claude_skills) VALUES ($1,$2,$3)
                 ON CONFLICT(batch_key) DO NOTHING",
            )
            .bind(&previous.key)
            .bind(options.legacy_mask())
            .bind(i32::from(options.builtin_claude_skills))
            .execute(&mut *db)
            .await
            .map_err(storage_error)?;
        }
        if claimed && let Some(input) = input {
            // 发送前撤回后可在同一 HTTP 请求内重新选线，重领时以新的提交边界为准。
            sqlx::query(
                "INSERT INTO agy_tool_input_proofs(batch_key,attempt_id,part_count,input_digest)
                 VALUES ($1,$2,$3,$4) ON CONFLICT(batch_key,attempt_id) DO UPDATE
                 SET part_count=excluded.part_count,input_digest=excluded.input_digest",
            )
            .bind(&previous.key)
            .bind(attempt)
            .bind(input.count as i64)
            .bind(encode(input.digest))
            .execute(db)
            .await
            .map_err(storage_error)?;
        }
        if let Some(tx) = transaction {
            tx.commit().await.map_err(storage_error)?;
        }
        Ok(claimed)
    }

    /// 还原已明确未发送的尝试。@param previous 原快照。@param attempt 本次请求。@param fresh 是否首次历史。@return 更新结果。
    pub(super) async fn restore_unsent(
        &self,
        previous: &Receipt,
        attempt: &str,
        fresh: bool,
    ) -> Result<(), AppError> {
        if fresh {
            sqlx::query("DELETE FROM agy_tool_receipts WHERE batch_key=$1 AND attempt_id=$2 AND phase='sending'")
                .bind(&previous.key).bind(attempt).execute(&self.0).await.map_err(storage_error)?;
            return Ok(());
        }
        let revert_extensions =
            previous.client_extensions.is_none() && previous.recovery_extensions.is_some();
        let mut transaction = if revert_extensions {
            Some(self.0.begin().await.map_err(storage_error)?)
        } else {
            None
        };
        let mut connection;
        let db = if let Some(tx) = transaction.as_deref_mut() {
            tx
        } else {
            connection = self.0.acquire().await.map_err(storage_error)?;
            &mut *connection
        };
        // 发送前撤回只归还本次发送权。原轮并发落盘的停放证明和作用域仍然有效。
        let updated = sqlx::query(
            "UPDATE agy_tool_receipts SET phase=CASE WHEN $1='waiting' AND source_closed=1 THEN 'ready' ELSE $1 END,
                attempt_id=$2,body_key=$3,recovered=$4,account_id=$8,
                session_scope=CASE WHEN source_closed=1 AND session_scope LIKE 'tui:parked:%' THEN session_scope ELSE $5 END
             WHERE batch_key=$6 AND attempt_id=$7 AND phase='sending'",
        )
        .bind(&previous.phase).bind(&previous.attempt).bind(&previous.body)
        .bind(i64::from(previous.recovered)).bind(&previous.scope)
        .bind(&previous.key).bind(attempt)
        .bind(previous.account)
        .execute(&mut *db).await.map_err(storage_error)?;
        if revert_extensions && updated.rows_affected() == 1 {
            // 本次恢复尚未发送即撤回，清理本次补写的扩展标记，恢复回执原策略。
            sqlx::query("DELETE FROM agy_tool_client_extensions WHERE batch_key=$1")
                .bind(&previous.key)
                .execute(&mut *db)
                .await
                .map_err(storage_error)?;
        }
        if let Some(tx) = transaction {
            tx.commit().await.map_err(storage_error)?;
        }
        Ok(())
    }

    /// 以原尝试身份交接发送边界或终态。@param key 批次。@param attempt 请求。@param from 旧阶段。@param to 新阶段。@return 交接成功。
    pub(super) async fn transition(
        &self,
        key: &str,
        attempt: &str,
        from: &str,
        to: &str,
    ) -> Result<bool, AppError> {
        // orphaned 仅在 V2 尝试确认物理收口后落盘，此时原热轮已不再存活，同步置位 source_closed=1。
        let row = sqlx::query(
            "UPDATE agy_tool_receipts
             SET phase=$1,
                 source_closed=CASE WHEN $1='orphaned' THEN 1 ELSE source_closed END,
                 expires_ms=$2
             WHERE batch_key=$3 AND attempt_id=$4 AND phase=$5",
        )
        .bind(to)
        .bind(expires())
        .bind(key)
        .bind(attempt)
        .bind(from)
        .execute(&self.0)
        .await
        .map_err(storage_error)?;
        Ok(row.rows_affected() == 1)
    }

    /// 只有同一原生源轮结束才能解除等待状态。
    /// @param key 批次。@param source 原 HTTP 根。@return 状态更新。
    pub(super) async fn source_closed(&self, key: &str, source: &str) -> Result<(), AppError> {
        sqlx::query(
            "UPDATE agy_tool_receipts SET source_closed=1,phase=CASE WHEN phase='waiting' THEN 'ready' ELSE phase END
             WHERE batch_key=$1 AND source_id=$2",
        )
        .bind(key).bind(source).execute(&self.0).await.map_err(storage_error)?;
        Ok(())
    }

    /// 核对已确认停放的原生轮是否还有待消费的回填。
    /// @param key 原批次。@param source 原 HTTP 根。@return 回执有效且尚未取得实际发送权。
    pub(super) async fn parked_waiting(&self, key: &str, source: &str) -> Result<bool, AppError> {
        let row = sqlx::query(
            "SELECT 1 FROM agy_tool_receipts WHERE batch_key=$1 AND source_id=$2
                AND attempt_id='' AND phase IN ('waiting','ready') AND expires_ms>$3",
        )
        .bind(key)
        .bind(source)
        .bind(now_ms() as i64)
        .fetch_optional(&self.0)
        .await
        .map_err(storage_error)?;
        Ok(row.is_some())
    }

    /// 持久化原作业的停放证明。@param key 批次。@param source 原 HTTP 根。
    /// @param active 原会话作用域。@param parked 停放后作用域。@return 同批次已可用历史续轮。
    pub(super) async fn source_parked(
        &self,
        key: &str,
        source: &str,
        active: &str,
        parked: &str,
    ) -> Result<bool, AppError> {
        // 暂存结果和绑定跟随轮之间可能已取得发送权。此时只交接原轮的停放证明，
        // 保留 sending、请求编号和正文摘要，避免并发重试抢到第二份发送权。
        let row = sqlx::query(
            "UPDATE agy_tool_receipts SET source_closed=1,
                phase=CASE WHEN phase='sending' THEN phase ELSE 'ready' END,session_scope=$4
             WHERE batch_key=$1 AND source_id=$2 AND session_scope IN ($3,$4)
                AND (phase IN ('waiting','ready') OR
                    (phase='sending' AND session_scope=$3 AND source_closed=0 AND attempt_id<>''))",
        )
        .bind(key)
        .bind(source)
        .bind(active)
        .bind(parked)
        .execute(&self.0)
        .await
        .map_err(storage_error)?;
        Ok(row.rows_affected() == 1)
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;
    use sqlx::any::{AnyPoolOptions, install_default_drivers};

    use super::{AgyClientExtensions, BatchKey, Receipt, ReceiptStore, SubmittedToolInput};

    async fn exercise(dsn: &str, driver: &str) {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(if driver == "sqlite" { 1 } else { 4 })
            .connect(dsn)
            .await
            .unwrap();
        crate::store::db::migrate(&pool, driver).await.unwrap();
        let store = ReceiptStore(pool.clone());
        let source = uuid::Uuid::new_v4().to_string();
        let calls = [json!({"id":source,"name":"Read","args":{"n":1}})];
        let prefix = [json!({"role":"user","parts":[{"text":"Fixture"}]})];
        let key = BatchKey::new(7, "fixture", &prefix, &calls);
        let published = Receipt::new(&key, 18, "session".into(), Some(&source), vec![None]);
        assert!(store.insert(&key, &published).await.unwrap());
        let waiting = store.find(&key).await.unwrap().unwrap();
        assert_eq!(waiting.phase, "waiting");
        assert!(waiting.client_extensions.is_none());
        assert!(
            !store
                .start_sending(
                    &waiting,
                    None,
                    "wrong-session",
                    "same-body",
                    "other",
                    false,
                    None
                )
                .await
                .unwrap()
        );
        store
            .source_closed(&key.exact, "different-source")
            .await
            .unwrap();
        assert_eq!(store.find(&key).await.unwrap().unwrap().phase, "waiting");
        assert!(!store.source_parked(&key.exact, &source, "other", "parked").await.unwrap());
        assert!(!store.source_parked(&key.exact, "different-source", "session", "parked").await.unwrap());
        assert!(store.source_parked(&key.exact, &source, "session", "parked").await.unwrap());
        let ready = store.find(&key).await.unwrap().unwrap();
        assert_eq!(ready.phase, "ready");
        assert_eq!(ready.scope, "parked");
        assert!(
            !store
                .start_sending(&waiting, None, "stale", "same-body", "session", false, None)
                .await
                .unwrap()
        );
        let first_input = SubmittedToolInput {
            count: 2,
            digest: [1; 32],
        };
        let parallel_input = SubmittedToolInput {
            count: 3,
            digest: [2; 32],
        };
        let (left, right) = tokio::join!(
            store.start_sending(
                &ready,
                None,
                "first",
                "same-body",
                "parked",
                false,
                Some(&first_input)
            ),
            store.start_sending(
                &ready,
                None,
                "parallel",
                "same-body",
                "parked",
                false,
                Some(&parallel_input)
            ),
        );
        let winner = if left.unwrap() {
            assert!(!right.unwrap());
            "first"
        } else {
            assert!(right.unwrap());
            "parallel"
        };
        store
            .restore_unsent(&ready, "different-attempt", false)
            .await
            .unwrap();
        assert_eq!(store.find(&key).await.unwrap().unwrap().phase, "sending");
        assert!(
            store
                .transition(&key.exact, winner, "sending", "retry")
                .await
                .unwrap()
        );

        // 新服务只持有同一数据库的记录，旧尝试的帧及内存许可已丢失。
        let restarted = ReceiptStore(pool.clone());
        let retry = restarted.find(&key).await.unwrap().unwrap();
        let expected = if winner == "first" {
            first_input
        } else {
            parallel_input
        };
        assert_eq!(
            restarted.submitted_input(&retry).await.unwrap(),
            Some(expected)
        );
        assert_eq!(retry.body, "same-body");
        // 两个网关分别选中保留和忽略系统词的账号。不同生效键共享同一入站别名，
        // 数据库只给一个请求发送权。恢复发送前取消后，另一个策略可重新领取。
        let applied =
            BatchKey::followup(&retry, "raw", &expected, "tools", "system", |_| "extension");
        let mut ignored = applied.clone();
        ignored.exact = applied.followup.as_ref().unwrap().ignored.clone();
        assert_ne!(applied.exact, ignored.exact);
        let one = Receipt::new(&applied, 18, "parked".into(), None, vec![None]);
        let two = Receipt::new(&ignored, 19, "parked".into(), None, vec![None]);
        let (left, right) = tokio::join!(
            store.start_sending(
                &one,
                Some(&applied),
                "one",
                &applied.exact,
                "parked",
                true,
                None
            ),
            restarted.start_sending(
                &two,
                Some(&ignored),
                "two",
                &ignored.exact,
                "parked",
                true,
                None
            )
        );
        let won = left.unwrap();
        assert_ne!(won, right.unwrap());
        let submitted = store.find(&applied).await.unwrap().unwrap();
        assert_eq!(
            submitted.key,
            restarted.find(&ignored).await.unwrap().unwrap().key
        );
        assert_eq!(submitted.account, if won { 18 } else { 19 });
        assert!(store.submitted_input(&submitted).await.unwrap().is_none());
        store
            .restore_unsent(&submitted, &submitted.attempt, true)
            .await
            .unwrap();
        assert!(restarted.find(&applied).await.unwrap().is_none());
        // 以全关、部分保留、第四位开关和全开分别认领。别的策略不得并发发送相同来文，撤回后选择随父行删除。
        for mask in [0, 4, 7, 8, 13, 15] {
            let selection = AgyClientExtensions::from_mask(mask);
            let mut extension = applied.clone();
            extension.exact = applied
                .followup
                .as_ref()
                .unwrap()
                .extension(selection)
                .clone();
            let mut owner = Receipt::new(&extension, 20, "parked".into(), None, vec![None]);
            owner.client_extensions = Some(selection);
            assert!(
                store
                    .start_sending(
                        &owner,
                        Some(&extension),
                        "new",
                        &extension.exact,
                        "parked",
                        true,
                        None
                    )
                    .await
                    .unwrap()
            );
            assert!(
                !restarted
                    .start_sending(
                        &one,
                        Some(&applied),
                        "other",
                        &applied.exact,
                        "parked",
                        true,
                        None
                    )
                    .await
                    .unwrap()
            );
            let saved = restarted.find(&ignored).await.unwrap().unwrap();
            assert_eq!(saved.client_extensions, Some(selection));
            assert_eq!(saved.key, extension.exact);
            assert_eq!(saved.account, 20);
            restarted.restore_unsent(&saved, "new", true).await.unwrap();
            assert!(store.find(&applied).await.unwrap().is_none());
        }
        assert!(
            store
                .start_sending(
                    &two,
                    Some(&ignored),
                    "again",
                    &ignored.exact,
                    "parked",
                    true,
                    None
                )
                .await
                .unwrap()
        );
        assert!(
            store
                .transition(&ignored.exact, "again", "sending", "success")
                .await
                .unwrap()
        );
        let changed = BatchKey::followup(
            &retry,
            "next",
            &expected,
            "tools",
            "updated",
            |_| "extension",
        );
        assert_eq!(
            store.find(&changed).await.unwrap().unwrap().key,
            ignored.exact
        );
        let other = BatchKey::followup(
            &retry,
            "next",
            &expected,
            "other-tools",
            "updated",
            |_| "extension",
        );
        assert!(store.find(&other).await.unwrap().is_none());
        // 曾经成功的兄弟请求各自保留输出。新一笔已确认收口的追问可交给备用账号，
        // 发送前撤回须把原有状态和账号共同还给上次所有者。
        let origin = Receipt::new(&other, 18, "parked".into(), None, vec![None]);
        assert!(
            store
                .start_sending(
                    &origin,
                    Some(&other),
                    "interrupt",
                    &other.exact,
                    "parked",
                    true,
                    None
                )
                .await
                .unwrap()
        );
        assert!(
            store
                .transition(&other.exact, "interrupt", "sending", "orphaned")
                .await
                .unwrap()
        );
        let mut portable = restarted.find(&other).await.unwrap().unwrap();
        portable.recovery_account = Some(19);
        let actual = &other.followup.as_ref().unwrap().ignored;
        assert!(
            store
                .start_sending(&portable, None, "recover", actual, "parked", true, None)
                .await
                .unwrap()
        );
        let new_system = BatchKey::followup(
            &retry,
            "next",
            &expected,
            "other-tools",
            "another-system",
            |_| "extension",
        );
        let recovered = restarted.find(&new_system).await.unwrap().unwrap();
        assert_eq!(recovered.account, 19);
        assert_eq!(recovered.body, *actual);
        store
            .restore_unsent(&portable, "recover", false)
            .await
            .unwrap();
        let before = restarted.find(&other).await.unwrap().unwrap();
        assert_eq!(before.account, 18);
        assert_eq!(before.attempt, "interrupt");
        assert_eq!(before.phase, "orphaned");
        assert_eq!(before.body, other.exact);
        assert!(
            restarted
                .start_sending(
                    &retry,
                    None,
                    "recovery-unsent",
                    "same-body",
                    "parked",
                    false,
                    Some(&first_input)
                )
                .await
                .unwrap()
        );
        assert!(
            !restarted
                .start_sending(
                    &retry,
                    None,
                    "duplicate",
                    "same-body",
                    "parked",
                    false,
                    None
                )
                .await
                .unwrap()
        );
        restarted
            .restore_unsent(&retry, "recovery-unsent", false)
            .await
            .unwrap();
        let restored = restarted.find(&key).await.unwrap().unwrap();
        assert_eq!(restored.phase, "retry");
        assert_eq!(restored.attempt, winner);
        assert_eq!(
            restarted.submitted_input(&restored).await.unwrap(),
            Some(expected)
        );
        assert!(!restored.recovered);
        assert!(
            restarted
                .start_sending(
                    &restored,
                    None,
                    "recovery",
                    "same-body",
                    "parked",
                    false,
                    None
                )
                .await
                .unwrap()
        );
        assert!(
            restarted
                .transition(&key.exact, "recovery", "sending", "failed")
                .await
                .unwrap()
        );
        let final_entry = restarted.find(&key).await.unwrap().unwrap();
        assert_eq!(final_entry.phase, "failed");
        assert!(final_entry.recovered);
        let other_token = BatchKey::new(8, "fixture", &prefix, &calls);
        assert_eq!(
            restarted.find(&other_token).await.unwrap().unwrap().token,
            7
        );
        let omitted = [json!({"name":"Read","args":{"n":1}})];
        let other_token = BatchKey::new(8, "fixture", &prefix, &omitted);
        assert_eq!(
            restarted.find(&other_token).await.unwrap().unwrap().token,
            7
        );
        let fresh_calls = [json!({"id":uuid::Uuid::new_v4().to_string(),"name":"Read","args":{}})];
        let fresh_key = BatchKey::new(7, "fixture", &prefix, &fresh_calls);
        let mut first = Receipt::new(&fresh_key, 18, "session".into(), None, vec![None]);
        first.client_extensions = Some(AgyClientExtensions::from_mask(5));
        let second = Receipt::new(&fresh_key, 19, "session".into(), None, vec![None]);
        assert!(
            restarted
                .start_sending(
                    &first,
                    Some(&fresh_key),
                    "fresh",
                    "same-body",
                    "session",
                    false,
                    Some(&first_input)
                )
                .await
                .unwrap()
        );
        assert!(
            !restarted
                .start_sending(
                    &second,
                    Some(&fresh_key),
                    "parallel",
                    "same-body",
                    "session",
                    false,
                    None,
                )
                .await
                .unwrap()
        );
        let fresh = restarted.find(&fresh_key).await.unwrap().unwrap();
        assert_eq!(fresh.client_extensions, first.client_extensions);
        assert_eq!(
            restarted.submitted_input(&fresh).await.unwrap(),
            Some(first_input)
        );
        restarted
            .restore_unsent(&second, "parallel", true)
            .await
            .unwrap();
        assert_eq!(
            restarted.find(&fresh_key).await.unwrap().unwrap().account,
            18
        );
        restarted
            .restore_unsent(&first, "fresh", true)
            .await
            .unwrap();
        assert!(restarted.find(&fresh_key).await.unwrap().is_none());
        assert!(store.insert(&fresh_key, &second).await.unwrap());
        assert!(
            restarted
                .find(&fresh_key)
                .await
                .unwrap()
                .unwrap()
                .client_extensions
                .is_none()
        );
        store.restore_unsent(&second, "", true).await.unwrap();

        // 核对重启后缺失原热轮的 waiting 回执在 close_source=true 与 orphaned 收口时均同步闭源。
        let orphan_calls = [json!({"id":uuid::Uuid::new_v4().to_string(),"name":"Read","args":{}})];
        let orphan_key = BatchKey::new(7, "fixture", &prefix, &orphan_calls);
        let orphan_waiting = Receipt::new(&orphan_key, 18, "tui:session".into(), Some("old-source"), vec![None]);
        assert!(restarted.insert(&orphan_key, &orphan_waiting).await.unwrap());
        let snapshot = restarted.find(&orphan_key).await.unwrap().unwrap();
        assert!(!snapshot.source_closed);
        assert!(
            restarted
                .start_sending(
                    &snapshot,
                    None,
                    "cold-unsent",
                    "same-body",
                    "tui:session",
                    true,
                    None
                )
                .await
                .unwrap()
        );
        let sending = restarted.find(&orphan_key).await.unwrap().unwrap();
        assert!(sending.source_closed);
        restarted
            .restore_unsent(&snapshot, "cold-unsent", false)
            .await
            .unwrap();
        let ready_after_restore = restarted.find(&orphan_key).await.unwrap().unwrap();
        assert_eq!(ready_after_restore.phase, "ready");
        assert!(ready_after_restore.source_closed);

        let direct_orphan_calls = [json!({"id":uuid::Uuid::new_v4().to_string(),"name":"Read","args":{}})];
        let direct_orphan_key = BatchKey::new(7, "fixture", &prefix, &direct_orphan_calls);
        let direct_waiting = Receipt::new(&direct_orphan_key, 18, "tui:session".into(), Some("hot-source"), vec![None]);
        assert!(restarted.insert(&direct_orphan_key, &direct_waiting).await.unwrap());
        let direct_snapshot = restarted.find(&direct_orphan_key).await.unwrap().unwrap();
        assert!(
            restarted
                .start_sending(
                    &direct_snapshot,
                    None,
                    "hot-attempt",
                    "same-body",
                    "tui:session",
                    false,
                    None
                )
                .await
                .unwrap()
        );
        assert!(
            !restarted
                .find(&direct_orphan_key)
                .await
                .unwrap()
                .unwrap()
                .source_closed
        );
        assert!(
            restarted
                .transition(&direct_orphan_key.exact, "hot-attempt", "sending", "orphaned")
                .await
                .unwrap()
        );
        let orphaned_entry = restarted.find(&direct_orphan_key).await.unwrap().unwrap();
        assert_eq!(orphaned_entry.phase, "orphaned");
        assert!(orphaned_entry.source_closed);

        // 暂存成功后，原轮证明和发送权可能交错到达。停放不重开在途请求，撤回也不覆盖停放证明。
        let late_calls = [json!({"id":"late-park","name":"Read","args":{}})];
        let late_key = BatchKey::new(7, "fixture", &prefix, &late_calls);
        let active = "tui:session";
        let parked = "tui:parked:session";
        let mut late = Receipt::new(&late_key, 18, active.into(), Some("late"), vec![None]);
        late.client_extensions = Some(AgyClientExtensions::from_mask(5));
        assert!(store.insert(&late_key, &late).await.unwrap());
        assert!(!store.insert(&late_key, &late).await.unwrap());
        assert!(
            store
                .start_sending(&late, None, "owner", "result", active, false, None)
                .await
                .unwrap()
        );
        assert!(
            !store
                .source_parked(&late.key, "other", active, parked)
                .await
                .unwrap()
        );
        assert!(
            store
                .source_parked(&late.key, "late", active, parked)
                .await
                .unwrap()
        );
        let held = restarted.find(&late_key).await.unwrap().unwrap();
        assert_eq!(held.phase, "sending");
        assert_eq!(held.attempt, "owner");
        assert_eq!(held.body, "result");
        assert_eq!(held.scope, parked);
        assert!(held.source_closed);
        assert!(
            !store
                .start_sending(&late, None, "racer", "result", parked, true, None)
                .await
                .unwrap()
        );
        store.restore_unsent(&late, "owner", false).await.unwrap();
        let restored = restarted.find(&late_key).await.unwrap().unwrap();
        assert!(restored.closed_tui_tool_source());
        assert_eq!(restored.client_extensions, late.client_extensions);
        assert_eq!(restored.scope, parked);
        assert!(
            store
                .start_sending(&restored, None, "next", "result", parked, true, None)
                .await
                .unwrap()
        );
        assert!(
            store
                .transition(&late.key, "next", "sending", "success")
                .await
                .unwrap()
        );
        assert!(
            !store
                .source_parked(&late.key, "late", active, parked)
                .await
                .unwrap()
        );
        // 回执清理必须连同扩展标记一起完成，防止同键重新登记时继承旧策略。
        sqlx::query("DELETE FROM agy_tool_receipts WHERE batch_key=$1")
            .bind(&late.key)
            .execute(&pool)
            .await
            .unwrap();
        late.client_extensions = None;
        assert!(store.insert(&late_key, &late).await.unwrap());
        // 非扩展回执在恢复时切入扩展账号：发送权 CAS 原子补写扩展选项，未发送撤回时原子清理。
        let mut upgraded = restarted.find(&late_key).await.unwrap().unwrap();
        assert!(upgraded.client_extensions.is_none());
        upgraded.recovery_extensions = Some(AgyClientExtensions::from_mask(5));
        assert!(
            store
                .start_sending(&upgraded, None, "ext-recover-1", "ext-body", active, true, None)
                .await
                .unwrap()
        );
        assert_eq!(
            restarted
                .find(&late_key)
                .await
                .unwrap()
                .unwrap()
                .client_extensions,
            Some(AgyClientExtensions::from_mask(5))
        );
        store
            .restore_unsent(&upgraded, "ext-recover-1", false)
            .await
            .unwrap();
        assert!(
            restarted
                .find(&late_key)
                .await
                .unwrap()
                .unwrap()
                .client_extensions
                .is_none()
        );
        let mut upgraded = restarted.find(&late_key).await.unwrap().unwrap();
        upgraded.recovery_extensions = Some(AgyClientExtensions::from_mask(5));
        assert!(
            store
                .start_sending(&upgraded, None, "ext-recover-2", "ext-body", active, true, None)
                .await
                .unwrap()
        );
        assert!(
            store
                .transition(&late.key, "ext-recover-2", "sending", "orphaned")
                .await
                .unwrap()
        );
        assert_eq!(
            restarted
                .find(&late_key)
                .await
                .unwrap()
                .unwrap()
                .client_extensions,
            Some(AgyClientExtensions::from_mask(5))
        );
        // 清理测试记录。
        sqlx::query("DELETE FROM agy_tool_receipts WHERE batch_key=$1")
            .bind(&late.key)
            .execute(&pool)
            .await
            .unwrap();
        assert!(store.insert(&late_key, &late).await.unwrap());
        assert!(
            restarted
                .find(&late_key)
                .await
                .unwrap()
                .unwrap()
                .client_extensions
                .is_none()
        );
        pool.close().await;
    }

    #[tokio::test]
    async fn sqlite_receipt_claim_and_recovery_are_atomic() {
        exercise("sqlite::memory:", "sqlite").await;
    }

    #[tokio::test]
    #[ignore = "需要独立 PostgreSQL 测试库"]
    async fn postgres_receipt_claim_and_recovery_are_atomic() {
        exercise(
            &std::env::var("AGY_RECEIPT_TEST_POSTGRES").unwrap(),
            "postgres",
        )
        .await;
    }
}
