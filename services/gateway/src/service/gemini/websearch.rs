//! Claude WebSearch 子请求与原生工具等候许可的归属。

use std::collections::HashMap;
use std::future::{Future, pending};
use std::sync::{Arc, Weak};

use axum::Json;
use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use reqwest::Url;
use serde::Deserialize;
use serde_json::{Map, Value, json};
use tokio::runtime::Handle;
use tokio::sync::Mutex;
use tokio::time::Instant;
use uuid::Uuid;

use super::{
    AGY_JOB_CLOSE_LIMIT, Admission, EventReader, GeminiService, PreparedTransport,
    agy_input_rejection, job_close_matches, messages,
};
use crate::error::AppError;
use crate::model::account::Account;
use crate::model::api_token::ApiToken;
use crate::model::request_diagnostics::ExecutionLocation;
use crate::service::diagnostics;
use crate::service::system_update::InferenceCutover;

pub(super) const SEARCH_TOOL: &str = "web_search_20250305";
const CLAUDE_QUERY_PREFIX: &str = "Perform a web search for the query: ";
const GOOGLE_GROUNDING_REDIRECT_HOST: &str = "vertexaisearch.cloud.google.com";

/// 客户端中途断开后用于无锁终态对账并释放搜索占位的受控上下文。
pub(super) struct SearchCancelContext {
    pub receipts: Weak<Mutex<Receipts>>,
    pub transport: Arc<PreparedTransport>,
    pub token_id: i64,
    pub account_id: i64,
    pub location: Option<ExecutionLocation>,
}

/// 守卫单次搜索提交的防重占位：一旦进入实际发送阶段（即使尚未收到 HTTP 响应头，发送器也可能已写入监督器），
/// Drop 绝不直接同步清占位；仅在未观察到 `search_result` 时异步复用发送器终态对账，
/// 确认非成功终态且未发出 `search_result` 后才清除占位，杜绝已成功搜索被重复执行。
struct SearchDropGuard<'a> {
    receipts: Option<&'a mut Receipts>,
    query: String,
    request_id: String,
    deadline: Instant,
    cancel_context: Option<SearchCancelContext>,
    inserted: bool,
    accepted: bool,
    result_observed: bool,
    armed: bool,
}

impl Drop for SearchDropGuard<'_> {
    fn drop(&mut self) {
        if !self.armed || !self.inserted {
            return;
        }
        if self.result_observed {
            // 已观察到 search_result 但尚未收到 job_finalized 时，保留防重占位杜绝重复执行。
            return;
        }
        let Some(ctx) = self.cancel_context.take() else {
            return;
        };
        let Ok(handle) = Handle::try_current() else {
            return;
        };
        let close_deadline = self.deadline.min(Instant::now() + AGY_JOB_CLOSE_LIMIT);
        let request_id = self.request_id.clone();
        let query = self.query.clone();
        handle.spawn(async move {
            let Some(proof) = ctx
                .transport
                .reconcile_agy_closure(&request_id, ctx.token_id, close_deadline, false)
                .await
            else {
                return;
            };
            // 仅在发送器确认非成功终态且从未发出 search_result、且请求/账号/环境归属严格匹配时才清除占位。
            let confirmed_non_completed = !proof.search_result_emitted
                && job_close_matches(
                    &proof.event,
                    &request_id,
                    ctx.account_id,
                    ctx.location.as_ref(),
                )
                && matches!(
                    proof.event["status"].as_str(),
                    Some("error" | "failed" | "cancelled")
                );
            if !confirmed_non_completed {
                return;
            }
            if let Some(receipts) = ctx.receipts.upgrade() {
                let mut guard = receipts.lock().await;
                if matches!(guard.get(&query), Some(None)) {
                    guard.remove(&query);
                }
            }
        });
    }
}

/// 从单工具 Messages 请求取得搜索参数。
pub(super) struct SearchRequest {
    pub query: String,
    allowed: Vec<String>,
    blocked: Vec<String>,
}

impl SearchRequest {
    /// 识别独立搜索请求。@param body 原始 Messages。@return 搜索参数或普通请求标记。
    pub(super) fn from_messages(body: &Value) -> Result<Option<Self>, AppError> {
        let Some(tools) = body["tools"].as_array() else {
            return Ok(None);
        };
        let Some(tool) = tools.iter().find(|tool| tool["type"] == SEARCH_TOOL) else {
            return Ok(None);
        };
        if tools.len() != 1 || body["tool_choice"]["type"] == "none" {
            return Ok(None);
        }
        let choice = &body["tool_choice"];
        let selected = choice["type"] == "tool" && choice["name"] == "web_search";
        let has_history = body["messages"].as_array().is_some_and(|items| {
            items
                .iter()
                .filter(|message| message["role"] != "system")
                .take(2)
                .count()
                == 2
        });
        let user = body["messages"]
            .as_array()
            .and_then(|items| {
                items
                    .iter()
                    .rev()
                    .find(|message| message["role"] != "system")
            })
            .filter(|message| message["role"] == "user")
            .ok_or_else(|| super::invalid("WebSearch 缺少用户查询"))?;
        let content = &user["content"];
        let explicit_query = content
            .as_str()
            .or_else(|| content.as_array()?.first()?["text"].as_str())
            .is_some_and(|value| value.trim_start().starts_with(CLAUDE_QUERY_PREFIX));
        // 会话附带的可选声明仍由普通生成承接。显式搜索查询保留原有子请求入口。
        if has_history && !selected && !explicit_query {
            return Ok(None);
        }
        if tool["name"] != "web_search" || choice["type"] == "tool" && !selected {
            return Err(super::invalid(
                "反重力 WebSearch 需要独立的 web_search 声明",
            ));
        }
        if tool
            .get("max_uses")
            .is_some_and(|max| max.as_u64().is_none_or(|max| max == 0))
        {
            return Err(super::invalid("WebSearch max_uses 必须为正整数"));
        }
        let query = match content.as_str() {
            Some(text) => text.to_owned(),
            None => content
                .as_array()
                .and_then(|blocks| {
                    blocks
                        .iter()
                        .map(|block| {
                            (block["type"] == "text")
                                .then(|| block["text"].as_str())
                                .flatten()
                        })
                        .collect::<Option<Vec<_>>>()
                        .map(|texts| texts.join("\n"))
                })
                .ok_or_else(|| super::invalid("WebSearch 需要文本查询"))?,
        };
        let query = query.trim();
        let query = query
            .strip_prefix(CLAUDE_QUERY_PREFIX)
            .unwrap_or(query)
            .trim();
        if query.is_empty() {
            return Err(super::invalid("WebSearch 查询为空"));
        }
        if tool.get("allowed_domains").is_some() && tool.get("blocked_domains").is_some() {
            return Err(super::invalid("WebSearch 域名只能声明一种过滤方式"));
        }
        Ok(Some(Self {
            query: query.to_owned(),
            allowed: domains(tool.get("allowed_domains"))?,
            blocked: domains(tool.get("blocked_domains"))?,
        }))
    }

    /// 提交一次搜索并收口同原工具查询的重读状态。
    /// @param receipts 已串行锁定的原工具轮回执。@param cancel_context 客户端中途取消后的终态对账上下文。
    /// @param closing 推理切流订阅。@param request_id 私有提交 ID。@param account_id 冻结账号。
    /// @param deadline 原截止。@param send 取得发送器响应的提交。@return 已核验回执或公开错误。
    pub(super) async fn submit(
        &self,
        receipts: Option<&mut Receipts>,
        cancel_context: Option<SearchCancelContext>,
        mut closing: Option<InferenceCutover>,
        request_id: &str,
        account_id: i64,
        deadline: Instant,
        send: impl Future<Output = Result<reqwest::Response, AppError>>,
    ) -> Result<SearchReceipt, AppError> {
        let mut guard = SearchDropGuard {
            receipts,
            query: self.query.clone(),
            request_id: request_id.to_owned(),
            deadline,
            cancel_context,
            inserted: false,
            accepted: false,
            result_observed: false,
            armed: true,
        };
        let result = tokio::select! {
            biased;
            _ = async {
                match closing.as_mut() {
                    Some(signal) => signal.cancelled().await,
                    None => pending().await,
                }
            } => {
                let error = cutover_error();
                // 发送器已受理时保留防重占位，防止切流后重复执行原查询。
                Err(if guard.accepted {
                    SearchFailure::KeepReceipt(error)
                } else {
                    SearchFailure::ClearReceipt(error)
                })
            },
            result = async {
                if let Some(receipts) = guard.receipts.as_deref_mut() {
                    // 调用方断开时先登记占位；Drop 守卫依据受理状态与对账结果决定是否释放。
                    receipts.insert(self.query.clone(), None);
                    guard.inserted = true;
                }
                let response = send.await.map_err(|error| {
                    diagnostics::error_stage("agy_search_transport");
                    SearchFailure::ClearReceipt(error)
                })?;
                guard.accepted = response.status().is_success();
                read_receipt(
                    response,
                    request_id,
                    account_id,
                    deadline,
                    &mut guard.result_observed,
                )
                .await
            } => result,
        };
        guard.armed = false;
        match result {
            Ok(receipt) => {
                if let Some(receipts) = guard.receipts.as_deref_mut() {
                    receipts.insert(self.query.clone(), Some(receipt.clone()));
                }
                diagnostics::error_stage("agy_web_search");
                diagnostics::local_outcome("agy_search_completed");
                Ok(receipt)
            }
            Err(SearchFailure::ClearReceipt(error)) => {
                if let Some(receipts) = guard.receipts.as_deref_mut() {
                    receipts.remove(&self.query);
                }
                Err(error)
            }
            Err(SearchFailure::KeepReceipt(error)) => Err(error),
        }
    }

    /// 将同一次工具回执封装成 Claude 支持的响应。@param model 公开模型。
    /// @param receipt 已完成的搜索。@param streaming 是否使用 SSE。@return Claude Messages 响应。
    pub(super) fn response(
        &self,
        model: &str,
        receipt: &SearchReceipt,
        streaming: bool,
    ) -> Response {
        let id = format!("srvtoolu_{}", Uuid::new_v4().simple());
        let call = json!({"type":"server_tool_use","id":id,"name":"web_search","input":{"query":self.query}});
        let has_domain_filters = !self.allowed.is_empty() || !self.blocked.is_empty();
        let content: Vec<_> = receipt
            .sources
            .iter()
            .filter_map(|source| {
                let url = Url::parse(&source.url).ok()?;
                let host = url.host_str()?.trim_end_matches('.');
                // 原版轨迹中的 Google 跳转只提供跳转域，无法满足针对来源域的过滤规则。
                if !matches!(url.scheme(), "http" | "https")
                    || !url.username().is_empty()
                    || url.password().is_some()
                    || (has_domain_filters && host == GOOGLE_GROUNDING_REDIRECT_HOST)
                    || (!self.allowed.is_empty() && !includes(&self.allowed, host))
                    || includes(&self.blocked, host)
                {
                    return None;
                }
                Some(
                    json!({"type":"web_search_result","url":source.url,"title":source.title,
                    "encrypted_content":"","page_age":null}),
                )
            })
            .collect();
        let result = json!({"type":"web_search_tool_result","tool_use_id":id,"content":content});
        let mut blocks = vec![call, result];
        // 仅在无域名过滤或全部原始来源均通过过滤时附带摘要正文，避免泄露被域名规则拦截的来源内容。
        let summary_allowed =
            !has_domain_filters || (!content.is_empty() && content.len() == receipt.sources.len());
        if summary_allowed
            && let Some(summary) = receipt
                .summary
                .as_deref()
                .map(str::trim)
                .filter(|text| !text.is_empty())
        {
            blocks.push(json!({"type":"text","text":summary}));
        }
        let mut usage = receipt.usage.clone();
        usage.insert("server_tool_use".into(), json!({"web_search_requests":1}));
        let message = json!({"type":"message","id":messages::message_id(),"model":model,
            "role":"assistant","stop_reason":"end_turn","stop_sequence":null,
            "content":blocks,"usage":usage});
        if streaming {
            messages::tool_stream(message)
        } else {
            Json(message).into_response()
        }
    }
}

fn domains(value: Option<&Value>) -> Result<Vec<String>, AppError> {
    let Some(value) = value else {
        return Ok(Vec::new());
    };
    let invalid = || super::invalid("WebSearch 域名格式无效");
    value
        .as_array()
        .ok_or_else(invalid)?
        .iter()
        .map(|value| {
            let text = value
                .as_str()
                .filter(|text| {
                    !text.is_empty()
                        && !text.contains(['/', '\\', ':', '@', '?', '#', '%', '*'])
                        && !text.chars().any(char::is_whitespace)
                })
                .ok_or_else(invalid)?;
            let url = Url::parse(&format!("https://{text}/")).map_err(|_| invalid())?;
            url.domain()
                .map(|domain| domain.trim_end_matches('.').to_owned())
                .filter(|domain| !domain.is_empty())
                .ok_or_else(invalid)
        })
        .collect()
}

fn includes(domains: &[String], host: &str) -> bool {
    domains.iter().any(|domain| {
        host == domain
            || host
                .strip_suffix(domain)
                .is_some_and(|part| part.ends_with('.'))
    })
}

/// 发送器对同一次原版搜索提供的已核验来源、摘要与 Usage。
#[derive(Clone, Deserialize)]
pub(super) struct SearchReceipt {
    sources: Vec<SearchSource>,
    #[serde(default)]
    summary: Option<String>,
    usage: Map<String, Value>,
    #[serde(skip)]
    pub(super) safeguard_mode: crate::service::gateway::AutoModeSafeguardMode,
}

#[derive(Clone, Deserialize)]
struct SearchSource {
    url: String,
    title: String,
}

/// 记录失败后原工具查询能否交给新的搜索请求。
enum SearchFailure {
    ClearReceipt(AppError),
    KeepReceipt(AppError),
}

/// 用 503 通知调用方推理进入维护切流。@return 已记录诊断阶段的公开错误。
pub(super) fn cutover_error() -> AppError {
    diagnostics::error_stage("agy_search_cutover");
    AppError::ServiceUnavailable("AGY WebSearch 因维护切流中止，请稍后重试".into())
}

/// 仅在发送器回收搜索作业后使用结果。@param response 受信私有流。@param request_id 本次提交 ID。
/// @param account_id 选中的账号。@param deadline 原截止。@param result_observed 是否已观察到搜索结果事件。
/// @return 已核验的回执或含重读状态的失败。
async fn read_receipt(
    response: reqwest::Response,
    request_id: &str,
    account_id: i64,
    deadline: Instant,
    result_observed: &mut bool,
) -> Result<SearchReceipt, SearchFailure> {
    let status = response.status();
    if !status.is_success() {
        diagnostics::error_stage("agy_search_sender_http");
        tracing::warn!(
            request_id,
            account_id,
            upstream_status = status.as_u16(),
            "AGY WebSearch 私有 HTTP 请求失败"
        );
        // 私有路由不存在或发送器鉴权失败属于通道故障，公开 404/401/403 会误报客户端归属。
        let error = match status {
            StatusCode::CONFLICT
            | StatusCode::TOO_MANY_REQUESTS
            | StatusCode::SERVICE_UNAVAILABLE
            | StatusCode::GATEWAY_TIMEOUT => AppError::AgyControl(status),
            _ => AppError::BadGateway("AGY WebSearch 发送器请求失败".into()),
        };
        return Err(SearchFailure::ClearReceipt(error));
    }
    diagnostics::error_stage("agy_search_stream");
    let mut reader = EventReader {
        stream: Box::pin(response.bytes_stream()),
        pending: Vec::new(),
        deadline,
    };
    let unverified =
        |message: &str| SearchFailure::KeepReceipt(AppError::BadGateway(message.into()));
    let mut result = None;
    while let Some(mut event) = reader.next().await.map_err(SearchFailure::KeepReceipt)? {
        if event["request_id"] != request_id || event["account_id"].as_i64() != Some(account_id) {
            return Err(unverified("AGY WebSearch 回执归属不符"));
        }
        match event["type"].as_str() {
            Some("search_result") if result.is_none() => {
                *result_observed = true;
                result = Some(event["result"].take());
            }
            Some("search_result") => return Err(unverified("AGY WebSearch 收到重复结果")),
            Some("job_finalized") => {
                diagnostics::error_stage("agy_search_finalized");
                return match event["status"].as_str() {
                    Some("completed") => result
                        .and_then(|value| serde_json::from_value::<SearchReceipt>(value).ok())
                        .ok_or_else(|| unverified("AGY WebSearch 缺少可核验的成功回执")),
                    // 监督器明确确认非成功终态且未产出任何结果时，释放原轮占位允许同查询重试（仍返回 502）。
                    Some("error" | "failed" | "cancelled") if result.is_none() => {
                        Err(SearchFailure::ClearReceipt(AppError::BadGateway(
                            "AGY WebSearch 原作业未成功完成".into(),
                        )))
                    }
                    _ => Err(unverified("AGY WebSearch 原作业未成功完成")),
                };
            }
            Some("rejected") => {
                diagnostics::error_stage("agy_search_rejected");
                let error = match event["code"].as_str().unwrap_or_default() {
                    "search_parent_mismatch" => {
                        AppError::Conflict("AGY WebSearch 原工具轮暂不可用".into())
                    }
                    code => match agy_input_rejection(code) {
                        AppError::AgyInput { .. } => {
                            AppError::BadGateway("AGY WebSearch 私有提交被拒绝".into())
                        }
                        error => error,
                    },
                };
                return Err(SearchFailure::ClearReceipt(error));
            }
            _ => {}
        }
    }
    Err(unverified("AGY WebSearch 未收到作业终态"))
}

type Receipts = HashMap<String, Option<SearchReceipt>>;

/// 原工具轮等待期间的搜索队列和按查询去重的结果。
pub(super) struct SearchTurn {
    pub active: usize,
    receipts: Arc<Mutex<Receipts>>,
}

impl SearchTurn {
    /// 为包含 Claude 搜索回调的工具轮创建队列。@param calls 原 AGY 工具调用。@return 待回填的搜索状态。
    pub(super) fn new(calls: &[Value]) -> Option<Self> {
        calls
            .iter()
            .any(|call| web_query(call).is_some())
            .then(|| Self {
                active: 0,
                receipts: Arc::default(),
            })
    }
}

fn web_query(call: &Value) -> Option<&str> {
    matches!(call["name"].as_str(), Some("WebSearch" | "web_search"))
        .then(|| call["args"]["query"].as_str().map(str::trim))
        .flatten()
}

/// 在原工具轮持有的账号和发送器上执行搜索。
pub(super) struct SearchClaim {
    service: Arc<GeminiService>,
    turn_id: String,
    pub account: Account,
    pub admission: Arc<Admission>,
    pub resolved_model: String,
    pub transport: Arc<PreparedTransport>,
    pub previous_request_id: String,
    pub deadline: Instant,
    pub cutover: Option<InferenceCutover>,
    pub receipts: Arc<Mutex<Receipts>>,
}

impl Drop for SearchClaim {
    fn drop(&mut self) {
        if let Some(search) = self
            .service
            .registry()
            .turns
            .get_mut(&self.turn_id)
            .and_then(|turn| turn.search.as_mut())
        {
            search.active -= 1;
        }
    }
}

impl GeminiService {
    /// 以令牌、显式会话和查询冻结唯一原账号。@param token 当前令牌。@param model 公开模型。
    /// @param session 已解析会话键。@param query 本次查询。@return 关联搜索许可或独立请求。
    pub(super) fn claim_search(
        self: &Arc<Self>,
        token: &ApiToken,
        model: &str,
        session: Option<&str>,
        query: &str,
    ) -> Result<Option<SearchClaim>, AppError> {
        let Some(session) = session else {
            return Ok(None);
        };
        let mut registry = self.registry();
        let now = Instant::now();
        let scoped = registry.turns.iter_mut().filter(|(_, turn)| {
            // 只比较入站执行键。带独立 agent-id 的新请求不会命中主轮的基础键。
            turn.token_id == token.id
                && turn.model.requested == model
                && turn.deadline > now
                && !turn.physical_closed
                && turn.search.is_some()
                && (turn.session_scope.as_deref() == Some(session)
                    || turn.base_session_scope.as_deref() == Some(session))
        });
        let mismatch = || super::invalid("WebSearch 查询缺少唯一的原工具关联");
        let mut found = None;
        let mut has_pending_search = false;
        for (id, turn) in scoped {
            has_pending_search = true;
            if turn.calls.iter().any(|call| web_query(call) == Some(query)) {
                if found.is_some() {
                    return Err(AppError::Conflict(
                        "AGY WebSearch 有多个等待中的原工具".into(),
                    ));
                }
                found = Some((id, turn));
            }
        }
        let Some((id, turn)) = found else {
            return if has_pending_search {
                Err(mismatch())
            } else {
                Ok(None)
            };
        };
        if token.blocked_account_ids().contains(&turn.account.id) || {
            let allowed = token.allowed_account_ids();
            !allowed.is_empty() && !allowed.contains(&turn.account.id)
        } {
            return Err(AppError::AgyControl(StatusCode::FORBIDDEN));
        }
        if turn.claimed {
            return Err(AppError::AgyControl(StatusCode::CONFLICT));
        }
        if turn
            .cutover
            .as_ref()
            .is_some_and(InferenceCutover::is_cancelled)
        {
            return Err(cutover_error());
        }
        let admission = turn.admission.clone().ok_or(AppError::AgyToolTurnFailed)?;
        let search = turn.search.as_mut().expect("已按搜索会话匹配");
        search.active += 1;
        Ok(Some(SearchClaim {
            service: self.clone(),
            turn_id: id.clone(),
            account: turn.account.clone(),
            admission,
            resolved_model: turn.model.resolved.clone(),
            transport: turn.transport.clone(),
            previous_request_id: turn.previous_request_id.clone(),
            deadline: turn.deadline,
            cutover: turn.cutover.clone(),
            receipts: search.receipts.clone(),
        }))
    }
}

#[cfg(test)]
mod tests {
    use std::future::{pending, ready};
    use std::io::Error as IoError;
    use std::time::Duration;

    use axum::body::{Bytes, to_bytes};
    use axum::http::{Response as HttpResponse, StatusCode};
    use futures_util::{poll, stream};
    use serde_json::{Value, json};
    use tokio::sync::watch;
    use tokio::time::Instant;
    use uuid::Uuid;

    use super::{Receipts, SearchRequest, messages};
    use crate::service::system_update::{CutoverScope, InferenceCutover};

    const REQUEST_ID: &str = "synthetic-search";
    const ACCOUNT_ID: i64 = 7;
    const MODEL: &str = "gemini-synthetic";
    const SOURCE: &str = "https://www.example.org/docs";

    fn request() -> SearchRequest {
        SearchRequest {
            query: "合成查询".into(),
            allowed: Vec::new(),
            blocked: Vec::new(),
        }
    }

    fn upstream(status: StatusCode, body: impl Into<reqwest::Body>) -> reqwest::Response {
        HttpResponse::builder()
            .status(status)
            .header("content-type", "application/x-ndjson")
            .body(body)
            .unwrap()
            .into()
    }

    fn event(kind: &str, fields: Value) -> Value {
        let mut event = fields;
        event["type"] = json!(kind);
        event["request_id"] = json!(REQUEST_ID);
        event["account_id"] = json!(ACCOUNT_ID);
        event
    }

    fn ndjson(events: &[Value]) -> reqwest::Response {
        let mut lines = String::new();
        for event in events {
            lines.push_str(&event.to_string());
            lines.push('\n');
        }
        upstream(StatusCode::OK, lines)
    }

    fn search_result(sources: Value) -> Value {
        event(
            "search_result",
            json!({"result":{
                "sources":sources,"usage":{"input_tokens":11,"output_tokens":3}
            }}),
        )
    }

    /// 私有 HTTP 拒绝和监督器登记前拒绝交付公开错误，并退回同一查询的搜索权。@return 无。
    #[tokio::test]
    async fn sender_and_supervisor_rejections_release_the_query() {
        let search = request();
        let mut receipts = Receipts::new();
        let http_cases = [
            (400, StatusCode::BAD_GATEWAY),
            (401, StatusCode::BAD_GATEWAY),
            (403, StatusCode::BAD_GATEWAY),
            (404, StatusCode::BAD_GATEWAY),
            (409, StatusCode::CONFLICT),
            (429, StatusCode::TOO_MANY_REQUESTS),
            (500, StatusCode::BAD_GATEWAY),
            (502, StatusCode::BAD_GATEWAY),
            (503, StatusCode::SERVICE_UNAVAILABLE),
        ];
        let http_cases = http_cases.into_iter().map(|(status, expected)| {
            (
                upstream(StatusCode::from_u16(status).unwrap(), ""),
                expected,
            )
        });
        let supervisor_cases = [
            ("search_parent_mismatch", StatusCode::CONFLICT),
            ("agy_tui_session_busy", StatusCode::CONFLICT),
            (
                "stale_credential_generation",
                StatusCode::SERVICE_UNAVAILABLE,
            ),
            (
                "agy_tui_operation_unsupported",
                StatusCode::SERVICE_UNAVAILABLE,
            ),
        ];
        let supervisor_cases = supervisor_cases.into_iter().map(|(code, expected)| {
            let response = ndjson(&[event("rejected", json!({"code":code}))]);
            (response, expected)
        });
        for (upstream, expected) in http_cases.chain(supervisor_cases) {
            let error = search
                .submit(
                    Some(&mut receipts),
                    None,
                    None,
                    REQUEST_ID,
                    ACCOUNT_ID,
                    Instant::now() + Duration::from_secs(1),
                    ready(Ok(upstream)),
                )
                .await
                .err()
                .expect("拒绝事件应返回 HTTP 错误");
            let response = messages::error_response(error);
            assert_eq!(response.status(), expected);
            assert!(receipts.is_empty());
        }

        let successful = ndjson(&[
            search_result(json!([{"url":SOURCE,"title":"合成来源"}])),
            event("job_finalized", json!({"status":"completed"})),
        ]);
        let receipt = search
            .submit(
                Some(&mut receipts),
                None,
                None,
                REQUEST_ID,
                ACCOUNT_ID,
                Instant::now() + Duration::from_secs(1),
                ready(Ok(successful)),
            )
            .await
            .unwrap();
        let response = search.response(MODEL, &receipt, false);
        assert_eq!(response.status(), StatusCode::OK);
        let body: Value =
            serde_json::from_slice(&to_bytes(response.into_body(), 8192).await.unwrap()).unwrap();
        assert_eq!(body["content"][0]["id"], body["content"][1]["tool_use_id"]);
        assert_eq!(body["content"][1]["content"][0]["url"], SOURCE);
        assert_eq!(body["content"][1]["content"][0]["title"], "合成来源");
        assert_eq!(body["usage"]["input_tokens"], 11);
        assert_eq!(body["usage"]["server_tool_use"]["web_search_requests"], 1);

        let cached = receipts[&search.query].as_ref().unwrap();
        let mut filtered = request();
        filtered.blocked = vec!["example.org".into()];
        let response = filtered.response(MODEL, cached, true);
        assert_eq!(response.status(), StatusCode::OK);
        let raw = to_bytes(response.into_body(), 8192).await.unwrap();
        let events: Vec<Value> = std::str::from_utf8(&raw)
            .unwrap()
            .lines()
            .filter_map(|line| line.strip_prefix("data: "))
            .map(|line| serde_json::from_str(line).unwrap())
            .collect();
        let result = events
            .iter()
            .find(|event| event["content_block"]["type"] == "web_search_tool_result")
            .unwrap();
        let delta = events
            .iter()
            .find(|event| event["type"] == "message_delta")
            .unwrap();
        assert_eq!(result["content_block"]["content"], json!([]));
        assert_eq!(delta["usage"]["server_tool_use"]["web_search_requests"], 1);
    }

    /// 核对确认非成功终态释放占位、未知或异常终态保留防重占位，以及成功回执投影为空时的用量。@return 无。
    #[tokio::test]
    async fn only_verified_completed_jobs_produce_a_billable_response() {
        let search = request();
        let completed = event("job_finalized", json!({"status":"completed"}));
        for sources in [json!([]), json!([{"url":"非网址","title":"无效来源"}])] {
            let upstream = ndjson(&[search_result(sources), completed.clone()]);
            let receipt = search
                .submit(
                    None,
                    None,
                    None,
                    REQUEST_ID,
                    ACCOUNT_ID,
                    Instant::now() + Duration::from_secs(1),
                    ready(Ok(upstream)),
                )
                .await
                .unwrap();
            let response = search.response(MODEL, &receipt, false);
            assert_eq!(response.status(), StatusCode::OK);
            let body: Value =
                serde_json::from_slice(&to_bytes(response.into_body(), 8192).await.unwrap())
                    .unwrap();
            assert_eq!(body["content"][1]["content"], json!([]));
            assert_eq!(body["usage"]["server_tool_use"]["web_search_requests"], 1);
        }

        // 监督器明确确认非成功终态且未产出任何 search_result：仍返回 502（绝不按 200 计费），同时释放占位允许同轮重试。
        let clearable_cases = [
            ndjson(&[event("job_finalized", json!({"status":"failed"}))]),
            ndjson(&[
                event("error", json!({"code":"search_result_unavailable"})),
                event("job_finalized", json!({"status":"error"})),
            ]),
            ndjson(&[event("job_finalized", json!({"status":"cancelled"}))]),
        ];
        for upstream in clearable_cases {
            let mut receipts = Receipts::new();
            let error = search
                .submit(
                    Some(&mut receipts),
                    None,
                    None,
                    REQUEST_ID,
                    ACCOUNT_ID,
                    Instant::now() + Duration::from_millis(50),
                    ready(Ok(upstream)),
                )
                .await
                .err()
                .expect("确认非成功终态仍应返回 HTTP 错误");
            assert_eq!(
                messages::error_response(error).status(),
                StatusCode::BAD_GATEWAY
            );
            assert!(receipts.is_empty(), "确认无结果非成功终态应释放 None 占位");
            let retried = search
                .submit(
                    Some(&mut receipts),
                    None,
                    None,
                    REQUEST_ID,
                    ACCOUNT_ID,
                    Instant::now() + Duration::from_secs(1),
                    ready(Ok(ndjson(&[
                        search_result(json!([{"url":SOURCE,"title":"重试成功"}])),
                        completed.clone(),
                    ]))),
                )
                .await
                .expect("释放占位后同查询重试应成功");
            assert_eq!(retried.sources.len(), 1);
        }

        // 未知终态、协议异常或已产出结果却未正常收口：返回 502 且严格保留 None 防重占位。
        let disconnect =
            reqwest::Body::wrap_stream(stream::iter([Err::<Bytes, _>(IoError::other("合成断流"))]));
        let stalled = reqwest::Body::wrap_stream(stream::pending::<Result<Bytes, IoError>>());
        let mut wrong_account = search_result(json!([]));
        wrong_account["account_id"] = json!(ACCOUNT_ID + 1);
        let keep_cases = [
            ndjson(&[completed.clone()]),
            ndjson(&[search_result(json!(null)), completed.clone()]),
            ndjson(&[
                search_result(json!([])),
                event("job_finalized", json!({"status":"error"})),
            ]),
            ndjson(&[wrong_account, completed]),
            ndjson(&[search_result(json!([]))]),
            upstream(StatusCode::OK, "无效事件\n"),
            upstream(StatusCode::OK, disconnect),
            upstream(StatusCode::OK, stalled),
        ];
        for upstream in keep_cases {
            let mut receipts = Receipts::new();
            let error = search
                .submit(
                    Some(&mut receipts),
                    None,
                    None,
                    REQUEST_ID,
                    ACCOUNT_ID,
                    Instant::now() + Duration::from_millis(10),
                    ready(Ok(upstream)),
                )
                .await
                .err()
                .expect("没有成功终态时应返回 HTTP 错误");
            assert_eq!(
                messages::error_response(error).status(),
                StatusCode::BAD_GATEWAY
            );
            assert!(matches!(receipts.get(&search.query), Some(None)));
        }
    }

    /// 核对切流返回 503，并在发送器已受理时保留防重占位。@return 无。
    #[tokio::test]
    async fn cutover_keeps_the_query_after_sender_acceptance() {
        let search = request();
        for accepted in [false, true] {
            let mut receipts = Receipts::new();
            let (sender, signal) = watch::channel(None);
            let mut submitted = Box::pin(search.submit(
                Some(&mut receipts),
                None,
                Some(InferenceCutover::new(signal)),
                REQUEST_ID,
                ACCOUNT_ID,
                Instant::now() + Duration::from_secs(1),
                async {
                    if accepted {
                        let stalled = stream::pending::<Result<Bytes, IoError>>();
                        Ok(upstream(
                            StatusCode::OK,
                            reqwest::Body::wrap_stream(stalled),
                        ))
                    } else {
                        pending().await
                    }
                },
            ));
            assert!(poll!(&mut submitted).is_pending());
            sender.send_replace(Some(CutoverScope {
                epoch: Uuid::new_v4(),
                preserve_tui: false,
                cancel_tui_inference: false,
            }));
            let error = submitted.await.err().expect("切流应返回 HTTP 错误");
            assert_eq!(
                messages::error_response(error).status(),
                StatusCode::SERVICE_UNAVAILABLE
            );
            if accepted {
                assert!(matches!(receipts.get(&search.query), Some(None)));
            } else {
                assert!(receipts.is_empty());
            }
        }
    }

    /// 核对搜索摘要正文在 JSON 与 SSE 下的交付，以及域名过滤拦截时的防泄露边界。@return 无。
    #[tokio::test]
    async fn search_summary_appends_text_block_and_respects_domain_filters() {
        let with_summary = |sources: Value, summary: Option<&str>| {
            let mut body = json!({
                "sources": sources,
                "usage": {"input_tokens": 11, "output_tokens": 3}
            });
            if let Some(text) = summary {
                body["summary"] = json!(text);
            }
            event("search_result", json!({"result": body}))
        };
        let completed = event("job_finalized", json!({"status": "completed"}));
        let redirect = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/fixture";
        let summary_text = "makecindy/cindy 是开源代理编排项目。";
        let search = request();

        // 1. 无域名过滤时：即便来源是 Google 重定向链接，JSON 与 SSE 均在结果后附带 text 摘要块。
        let upstream = ndjson(&[
            with_summary(
                json!([{"url": redirect, "title": "github.com"}]),
                Some(summary_text),
            ),
            completed.clone(),
        ]);
        let receipt = search
            .submit(
                None,
                None,
                None,
                REQUEST_ID,
                ACCOUNT_ID,
                Instant::now() + Duration::from_secs(1),
                ready(Ok(upstream)),
            )
            .await
            .unwrap();
        let json_response = search.response(MODEL, &receipt, false);
        let body: Value =
            serde_json::from_slice(&to_bytes(json_response.into_body(), 8192).await.unwrap())
                .unwrap();
        assert_eq!(body["content"].as_array().unwrap().len(), 3);
        assert_eq!(
            body["content"][2],
            json!({"type": "text", "text": summary_text})
        );

        let sse_response = search.response(MODEL, &receipt, true);
        let raw = to_bytes(sse_response.into_body(), 8192).await.unwrap();
        let events: Vec<Value> = std::str::from_utf8(&raw)
            .unwrap()
            .lines()
            .filter_map(|line| line.strip_prefix("data: "))
            .map(|line| serde_json::from_str(line).unwrap())
            .collect();
        let text_start = events
            .iter()
            .find(|event| {
                event["type"] == "content_block_start" && event["content_block"]["type"] == "text"
            })
            .expect("SSE 应包含 text 内容块起点");
        assert_eq!(text_start["index"], 2);
        assert_eq!(text_start["content_block"]["text"], "");
        let text_delta = events
            .iter()
            .find(|event| {
                event["type"] == "content_block_delta" && event["delta"]["type"] == "text_delta"
            })
            .expect("SSE 应通过 text_delta 发送摘要正文");
        assert_eq!(text_delta["index"], 2);
        assert_eq!(text_delta["delta"]["text"], summary_text);

        // 2. 域名过滤排除了重定向/禁域来源时，省略未按域核验的摘要，避免泄露被拦来源内容。
        let mut allowed_miss = request();
        allowed_miss.allowed = vec!["github.com".into()];
        let filtered_body: Value = serde_json::from_slice(
            &to_bytes(
                allowed_miss.response(MODEL, &receipt, false).into_body(),
                8192,
            )
            .await
            .unwrap(),
        )
        .unwrap();
        assert_eq!(filtered_body["content"].as_array().unwrap().len(), 2);
        assert_eq!(filtered_body["content"][1]["content"], json!([]));

        // 3. 域名过滤且全部原始来源均命中允许域时，允许保留摘要正文。
        let direct_receipt = search
            .submit(
                None,
                None,
                None,
                REQUEST_ID,
                ACCOUNT_ID,
                Instant::now() + Duration::from_secs(1),
                ready(Ok(ndjson(&[
                    with_summary(
                        json!([{"url": SOURCE, "title": "Example Docs"}]),
                        Some(summary_text),
                    ),
                    completed.clone(),
                ]))),
            )
            .await
            .unwrap();
        let mut allowed_hit = request();
        allowed_hit.allowed = vec!["example.org".into()];
        let allowed_body: Value = serde_json::from_slice(
            &to_bytes(
                allowed_hit
                    .response(MODEL, &direct_receipt, false)
                    .into_body(),
                8192,
            )
            .await
            .unwrap(),
        )
        .unwrap();
        assert_eq!(allowed_body["content"].as_array().unwrap().len(), 3);
        assert_eq!(allowed_body["content"][2]["text"], summary_text);

        // 4. 空白或缺失 summary 保持旧格式（仅 2 个内容块），兼容旧版内核。
        for blank in [None, Some("   \n\t ")] {
            let blank_receipt = search
                .submit(
                    None,
                    None,
                    None,
                    REQUEST_ID,
                    ACCOUNT_ID,
                    Instant::now() + Duration::from_secs(1),
                    ready(Ok(ndjson(&[
                        with_summary(json!([{"url": SOURCE, "title": "Example"}]), blank),
                        completed.clone(),
                    ]))),
                )
                .await
                .unwrap();
            let blank_body: Value = serde_json::from_slice(
                &to_bytes(
                    search.response(MODEL, &blank_receipt, false).into_body(),
                    8192,
                )
                .await
                .unwrap(),
            )
            .unwrap();
            assert_eq!(blank_body["content"].as_array().unwrap().len(), 2);
        }
    }

    /// 核对客户端断开（Drop）三态防重：未受理立即清占位；已受理未见结果经终态对账确认非成功且未出结果后清占位；
    /// 已观察到 search_result 或对账确认已出结果/已完成/旧发送器 204 时严格保留占位防重复执行。@return 无。
    #[tokio::test]
    async fn client_drop_three_state_reconciliation_protects_emitted_results_and_clears_confirmed_cancel() {
        use std::sync::Arc;
        use std::sync::atomic::{AtomicUsize, Ordering};
        use axum::Router;
        use axum::http::HeaderMap;
        use axum::response::IntoResponse;
        use axum::routing::post;
        use futures_util::StreamExt;
        use tokio::net::TcpListener;
        use tokio::sync::Mutex;
        use tokio::time::sleep;

        use super::SearchCancelContext;
        use crate::model::request_diagnostics::ExecutionLocation;
        use crate::service::runtime_transport::PreparedTransport;

        let search = request();

        // 1. P0-3：服务端已收到搜索请求但延迟返回 HTTP 响应头期间客户端 Drop -> 绝不直接同步清占位；
        //    对账确认 completed/search_result_emitted=true 时严守占位防重投，确认 cancelled 且未出结果时才释放占位。
        async fn start_delayed_header_server(
            reconcile_status: StatusCode,
            reconcile_body: Value,
        ) -> (String, Arc<AtomicUsize>, Arc<tokio::sync::Notify>) {
            let calls = Arc::new(AtomicUsize::new(0));
            let received = Arc::new(tokio::sync::Notify::new());
            let app = Router::new()
                .route(
                    "/internal/agy/search",
                    post({
                        let received = received.clone();
                        move || {
                            let received = received.clone();
                            async move {
                                received.notify_waiters();
                                pending::<StatusCode>().await
                            }
                        }
                    }),
                )
                .route(
                    "/internal/agy/cancel",
                    post({
                        let calls = calls.clone();
                        let reconcile_body = reconcile_body.clone();
                        move || {
                            calls.fetch_add(1, Ordering::SeqCst);
                            let reconcile_body = reconcile_body.clone();
                            async move {
                                if reconcile_status == StatusCode::NO_CONTENT {
                                    reconcile_status.into_response()
                                } else {
                                    (reconcile_status, axum::Json(reconcile_body)).into_response()
                                }
                            }
                        }
                    }),
                );
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let addr = listener.local_addr().unwrap();
            tokio::spawn(async move {
                let _ = axum::serve(listener, app).await;
            });
            (format!("http://{addr}"), calls, received)
        }

        let env_id = "env-search-drop".to_owned();
        let location = ExecutionLocation {
            node_key: "synthetic".into(),
            environment_id: env_id.clone(),
            generation: 3,
            assignment_revision: None,
        };

        for (expect_cleared, reconcile_body) in [
            (
                false,
                json!({
                    "state": "finalized",
                    "event": {
                        "type": "job_finalized",
                        "request_id": REQUEST_ID,
                        "account_id": ACCOUNT_ID,
                        "environment_id": env_id,
                        "environment_generation": 3,
                        "status": "completed"
                    },
                    "search_result_emitted": true
                }),
            ),
            (
                true,
                json!({
                    "state": "finalized",
                    "event": {
                        "type": "job_finalized",
                        "request_id": REQUEST_ID,
                        "account_id": ACCOUNT_ID,
                        "environment_id": env_id,
                        "environment_generation": 3,
                        "status": "cancelled"
                    },
                    "search_result_emitted": false
                }),
            ),
        ] {
            let (endpoint, calls, received) =
                start_delayed_header_server(StatusCode::OK, reconcile_body).await;
            let transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
                ACCOUNT_ID,
                endpoint.clone(),
                env_id.clone(),
                3,
                false,
            ));
            let shared = Arc::new(Mutex::new(Receipts::new()));
            let client = reqwest::Client::new();
            let send_fut = async {
                client
                    .post(format!("{endpoint}/internal/agy/search"))
                    .send()
                    .await
                    .map_err(|_| crate::error::AppError::BadGateway("连接失败".into()))
            };
            {
                let mut guard = shared.lock().await;
                let ctx = SearchCancelContext {
                    receipts: Arc::downgrade(&shared),
                    transport: transport.clone(),
                    token_id: 5,
                    account_id: ACCOUNT_ID,
                    location: Some(location.clone()),
                };
                let mut submitted = Box::pin(search.submit(
                    Some(&mut guard),
                    Some(ctx),
                    None,
                    REQUEST_ID,
                    ACCOUNT_ID,
                    Instant::now() + Duration::from_secs(3),
                    send_fut,
                ));
                let arrived = received.notified();
                tokio::pin!(arrived);
                tokio::select! {
                    _ = &mut submitted => panic!("延迟响应头服务端不应提前完成"),
                    _ = &mut arrived => {}
                }
                drop(submitted);
                assert!(
                    matches!(guard.get(&search.query), Some(None)),
                    "响应头前 Drop 绝不可同步直接删除占位"
                );
            }
            tokio::time::timeout(Duration::from_secs(2), async {
                while calls.load(Ordering::SeqCst) == 0 {
                    sleep(Duration::from_millis(15)).await;
                }
            })
            .await
            .unwrap();
            if expect_cleared {
                tokio::time::timeout(Duration::from_secs(2), async {
                    while !shared.lock().await.is_empty() {
                        sleep(Duration::from_millis(15)).await;
                    }
                })
                .await
                .expect("响应头前 Drop 经对账确认取消且未出结果后应释放占位");
            } else {
                sleep(Duration::from_millis(60)).await;
                assert!(
                    matches!(shared.lock().await.get(&search.query), Some(None)),
                    "响应头前 Drop 对账确认已完成时必须保留占位防重复执行"
                );
            }
        }

        // 2. 已受理且未见 search_result 时 Drop：后台经 /internal/agy/cancel 对账（先 202 后 200 cancelled + search_result_emitted=false）清除占位。
        async fn start_cancel_server(
            handler: impl Fn(usize, HeaderMap) -> (StatusCode, Value) + Send + Sync + 'static,
        ) -> (String, Arc<AtomicUsize>) {
            let calls = Arc::new(AtomicUsize::new(0));
            let handler = Arc::new(handler);
            let app = Router::new().route(
                "/internal/agy/cancel",
                post({
                    let calls = calls.clone();
                    let handler = handler.clone();
                    move |headers: HeaderMap| {
                        let count = calls.fetch_add(1, Ordering::SeqCst) + 1;
                        let handler = handler.clone();
                        async move {
                            let (status, body) = handler(count, headers);
                            if status == StatusCode::NO_CONTENT {
                                status.into_response()
                            } else {
                                (status, axum::Json(body)).into_response()
                            }
                        }
                    }
                }),
            );
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let addr = listener.local_addr().unwrap();
            tokio::spawn(async move {
                let _ = axum::serve(listener, app).await;
            });
            (format!("http://{addr}"), calls)
        }

        // 2a. 对账确认 cancelled 且 search_result_emitted=false -> 清除占位。
        {
            let env_for_srv = env_id.clone();
            let (endpoint, calls) = start_cancel_server(move |attempt, headers| {
                assert_eq!(
                    headers
                        .get("x-v3-agy-await-finalized")
                        .and_then(|v| v.to_str().ok()),
                    Some("1")
                );
                if attempt == 1 {
                    (StatusCode::ACCEPTED, json!({"state": "closing"}))
                } else {
                    (
                        StatusCode::OK,
                        json!({
                            "state": "finalized",
                            "event": {
                                "type": "job_finalized",
                                "request_id": REQUEST_ID,
                                "account_id": ACCOUNT_ID,
                                "environment_id": env_for_srv,
                                "environment_generation": 3,
                                "status": "cancelled"
                            },
                            "tool_delivery_event": null,
                            "search_result_emitted": false
                        }),
                    )
                }
            })
            .await;
            let transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
                ACCOUNT_ID,
                endpoint,
                env_id.clone(),
                3,
                false,
            ));
            let shared = Arc::new(Mutex::new(Receipts::new()));
            {
                let mut guard = shared.lock().await;
                let ctx = SearchCancelContext {
                    receipts: Arc::downgrade(&shared),
                    transport: transport.clone(),
                    token_id: 5,
                    account_id: ACCOUNT_ID,
                    location: Some(location.clone()),
                };
                let stalled = stream::pending::<Result<Bytes, IoError>>();
                let mut submitted = Box::pin(search.submit(
                    Some(&mut guard),
                    Some(ctx),
                    None,
                    REQUEST_ID,
                    ACCOUNT_ID,
                    Instant::now() + Duration::from_secs(3),
                    ready(Ok(upstream(
                        StatusCode::OK,
                        reqwest::Body::wrap_stream(stalled),
                    ))),
                ));
                assert!(poll!(&mut submitted).is_pending());
                drop(submitted);
                // 同步 Drop 瞬间仍保留占位，待后台对账确认后再释放。
                assert!(matches!(guard.get(&search.query), Some(None)));
            }
            tokio::time::timeout(Duration::from_secs(3), async {
                while !shared.lock().await.is_empty() {
                    sleep(Duration::from_millis(20)).await;
                }
            })
            .await
            .expect("对账确认非成功且未出结果后应自动释放占位");
            assert!(calls.load(Ordering::SeqCst) >= 2);
        }

        // 2b. 已观察到 search_result 但尚未收到 job_finalized 时 Drop -> 严禁清除占位（也不发无意义清理）。
        {
            let (endpoint, calls) = start_cancel_server(|_, _| {
                (
                    StatusCode::OK,
                    json!({
                        "state": "finalized",
                        "event": {"type": "job_finalized", "request_id": REQUEST_ID, "account_id": ACCOUNT_ID,
                                  "environment_id": "env-search-drop", "environment_generation": 3, "status": "cancelled"},
                        "search_result_emitted": false
                    }),
                )
            })
            .await;
            let transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
                ACCOUNT_ID,
                endpoint,
                env_id.clone(),
                3,
                false,
            ));
            let shared = Arc::new(Mutex::new(Receipts::new()));
            {
                let mut guard = shared.lock().await;
                let ctx = SearchCancelContext {
                    receipts: Arc::downgrade(&shared),
                    transport: transport.clone(),
                    token_id: 5,
                    account_id: ACCOUNT_ID,
                    location: Some(location.clone()),
                };
                let first_chunk = format!(
                    "{}\n",
                    search_result(json!([{"url": SOURCE, "title": "已出结果"}]))
                );
                let partial_then_stall = stream::iter([Ok::<Bytes, IoError>(Bytes::from(first_chunk))])
                    .chain(stream::pending());
                let mut submitted = Box::pin(search.submit(
                    Some(&mut guard),
                    Some(ctx),
                    None,
                    REQUEST_ID,
                    ACCOUNT_ID,
                    Instant::now() + Duration::from_secs(3),
                    ready(Ok(upstream(
                        StatusCode::OK,
                        reqwest::Body::wrap_stream(partial_then_stall),
                    ))),
                ));
                assert!(poll!(&mut submitted).is_pending());
                drop(submitted);
            }
            sleep(Duration::from_millis(80)).await;
            assert!(
                matches!(shared.lock().await.get(&search.query), Some(None)),
                "已收到 search_result 的 Drop 必须保留 None 防重占位"
            );
            assert_eq!(calls.load(Ordering::SeqCst), 0);
        }

        // 2c. 远端对账回报 search_result_emitted=true 或旧发送器返回 204 -> 严格保留占位。
        for (status, body) in [
            (
                StatusCode::OK,
                json!({
                    "state": "finalized",
                    "event": {
                        "type": "job_finalized",
                        "request_id": REQUEST_ID,
                        "account_id": ACCOUNT_ID,
                        "environment_id": env_id,
                        "environment_generation": 3,
                        "status": "cancelled"
                    },
                    "search_result_emitted": true
                }),
            ),
            (StatusCode::NO_CONTENT, Value::Null),
        ] {
            let (endpoint, calls) = start_cancel_server(move |_, _| (status, body.clone())).await;
            let transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
                ACCOUNT_ID,
                endpoint,
                env_id.clone(),
                3,
                false,
            ));
            let shared = Arc::new(Mutex::new(Receipts::new()));
            {
                let mut guard = shared.lock().await;
                let ctx = SearchCancelContext {
                    receipts: Arc::downgrade(&shared),
                    transport: transport.clone(),
                    token_id: 5,
                    account_id: ACCOUNT_ID,
                    location: Some(location.clone()),
                };
                let stalled = stream::pending::<Result<Bytes, IoError>>();
                let mut submitted = Box::pin(search.submit(
                    Some(&mut guard),
                    Some(ctx),
                    None,
                    REQUEST_ID,
                    ACCOUNT_ID,
                    Instant::now() + Duration::from_secs(3),
                    ready(Ok(upstream(
                        StatusCode::OK,
                        reqwest::Body::wrap_stream(stalled),
                    ))),
                ));
                assert!(poll!(&mut submitted).is_pending());
                drop(submitted);
            }
            tokio::time::timeout(Duration::from_secs(2), async {
                while calls.load(Ordering::SeqCst) == 0 {
                    sleep(Duration::from_millis(15)).await;
                }
            })
            .await
            .unwrap();
            sleep(Duration::from_millis(60)).await;
            assert!(
                matches!(shared.lock().await.get(&search.query), Some(None)),
                "对账确认已出结果或旧发送器 204 必须保留 None 占位"
            );
        }
    }
}
