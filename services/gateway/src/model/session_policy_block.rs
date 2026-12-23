//! 会话策略封禁的安全管理摘要，不包含原始会话或业务正文。

use serde::Serialize;
use serde_json::Value;

/// 一轮持久封禁及管理查询投影。
#[derive(Debug, Clone, Serialize)]
pub struct SessionPolicyBlock {
    pub id: String,
    pub session_key: String,
    pub api_token_id: i64,
    pub token_name: Option<String>,
    pub account_id: i64,
    pub account_name: Option<String>,
    pub model: String,
    pub reason: String,
    pub source_request_id: Option<String>,
    pub blocked_at_ms: i64,
    pub expires_at_ms: i64,
    pub released_at_ms: Option<i64>,
    pub blocked_request_count: i64,
    pub last_blocked_at_ms: Option<i64>,
    pub state: String,
}

/// 封禁分页结果，时间以服务端同一快照为准。
#[derive(Serialize)]
pub struct SessionPolicyBlockPage {
    pub items: Vec<SessionPolicyBlock>,
    pub total: i64,
    pub page: i64,
    pub page_size: i64,
    pub observed_at_ms: i64,
    pub counts: SessionPolicyBlockCounts,
}

/// 各状态计数：与列表同一时刻、同一会话前缀，不随当前状态筛选变化。
#[derive(Debug, Default, Clone, PartialEq, Eq, Serialize)]
pub struct SessionPolicyBlockCounts {
    pub active: i64,
    pub expired: i64,
    pub released: i64,
    pub all: i64,
}

/// 原始请求冻结的匿名身份与安全参数。
#[derive(Clone)]
pub(crate) struct SessionPolicyIdentity {
    pub session_key: String,
    pub api_token_id: i64,
    pub model: String,
    pub source_request_id: Option<String>,
}

pub(crate) use sender_protocol::model::classify_policy_refusal;
