//! 网关与发送器共享的纯领域枚举、观测结构与拒答分类（无数据库与时钟库依赖）。

use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

use crate::native_contract::NativeSourceVersion;

/// 让固定版 V2 运行时组装 Messages 客户端的系统指令。
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum TuiSystemPromptPolicy {
    #[default]
    Append,
    Replace,
    UserReminder,
    Ignore,
}

impl TuiSystemPromptPolicy {
    /// 读取持久层或私有预留中的动作。@param value 原始字符串。@return 匹配的动作。
    pub fn parse(value: &str) -> Option<Self> {
        match value {
            "append" => Some(Self::Append),
            "replace" => Some(Self::Replace),
            "user_reminder" => Some(Self::UserReminder),
            "ignore" => Some(Self::Ignore),
            _ => None,
        }
    }

    /// 编码持久层及私有预留的动作。@return 固定协议串。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Append => "append",
            Self::Replace => "replace",
            Self::UserReminder => "user_reminder",
            Self::Ignore => "ignore",
        }
    }
}

/// 账号附加提示的启用状态及落点。
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum AccountPromptPlacement {
    #[default]
    Off,
    System,
    UserReminder,
}

impl AccountPromptPlacement {
    /// 读取账号持久层的提示位置。@param value 已保存的值。@return 位置枚举。
    pub fn parse(value: &str) -> Option<Self> {
        match value {
            "off" => Some(Self::Off),
            "system" => Some(Self::System),
            "user_reminder" => Some(Self::UserReminder),
            _ => None,
        }
    }

    /// 返回持久层和私有回执共用的线协议值。@return 固定位置。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Off => "off",
            Self::System => "system",
            Self::UserReminder => "user_reminder",
        }
    }
}

/// AGY 账号独立的进度提示落点。
pub type AgyProgressPrompt = AccountPromptPlacement;

/// 管理端与 AGY 账号服务共用的阈值格式提示。
pub const AGY_AUTO_COMPACT_INVALID: &str =
    "自动压缩阈值须为正整数 token 数、K/M 简写（如 800K、0.5M）或 1%～100%";

/// AGY 账号默认自动压缩阈值；默认压到 100% 避免原厂在 256K/512K 提前压缩击穿客户端 1M 前缀缓存。
pub const DEFAULT_AGY_AUTO_COMPACT_OVERRIDE: &str = "100%";

/// 规范化 AGY CLI 自动压缩阈值，规则与账号内 V2 监督器一致。
/// @param value 管理端提交的阈值。@return 去除首尾空白、简写单位大写后的值；格式无效时为空。
pub fn normalize_agy_auto_compact(value: &str) -> Option<String> {
    let value = value.trim().to_ascii_uppercase();
    if value.is_empty() {
        return Some(value);
    }
    let valid = Regex::new(
        r"^(?:[1-9][0-9]{0,7}|(?:0|[1-9][0-9]{0,4})(?:\.[0-9]{1,3})?[KM]|(?:[1-9][0-9]?|100)%)$",
    )
    .unwrap()
    .is_match(&value);
    let positive = value
        .strip_suffix(['K', 'M'])
        .is_none_or(|number| number.parse::<f64>().is_ok_and(|number| number > 0.0));
    (valid && positive).then_some(value)
}

/// Claude 账号开启减少子代理调用时使用的固定提示。
pub const CLAUDE_SUBAGENT_INSTRUCTION: &str =
    "When the user explicitly asks to use subagents, use them as requested. Otherwise, work directly in the current conversation and delegate only when necessary to complete the task.";

/// AGY V2「保留客户端扩展上下文」下独立选择的客户端提示。账号接口沿用扁平字段。
#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(default)]
pub struct AgyClientExtensions {
    /// 保留客户端的模型身份、型号与知识截止时间。
    #[serde(rename = "agy_keep_model_identity")]
    pub model_identity: bool,
    /// 保留客户端的提交和拉取请求署名提示。
    #[serde(rename = "agy_keep_git_attribution")]
    pub git_attribution: bool,
    /// 保留客户端报告的剩余令牌提示。
    #[serde(rename = "agy_keep_token_budget")]
    pub token_budget: bool,
    /// 保留客户端内置的 Claude Code 辅助技能提示（update-config、keybindings-help、claude-api）。
    #[serde(rename = "agy_keep_builtin_claude_skills")]
    pub builtin_claude_skills: bool,
}

impl AgyClientExtensions {
    /// 以固定位序存放原工具轮的选择。@return 模型、署名、令牌、内置技能依次占最低四位（0..=15）。
    pub fn mask(self) -> i32 {
        i32::from(self.model_identity)
            | (i32::from(self.git_attribution) << 1)
            | (i32::from(self.token_budget) << 2)
            | (i32::from(self.builtin_claude_skills) << 3)
    }

    /// 兼容第 29 版 `options` 列的低三位掩码（0..=7）。@return 模型、署名、令牌三位值。
    pub fn legacy_mask(self) -> i32 {
        self.mask() & 7
    }

    /// 解码已由数据库约束的工具轮选择。@param mask 原始四位值。@return 当时的四个开关。
    pub fn from_mask(mask: i32) -> Self {
        Self {
            model_identity: mask & 1 != 0,
            git_attribution: mask & 2 != 0,
            token_budget: mask & 4 != 0,
            builtin_claude_skills: mask & 8 != 0,
        }
    }
}

/// 请求入口冻结的内容记录级别；历史私有作业默认只保存摘要。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum RequestLogMode {
    #[default]
    Info,
    Debug,
}

impl RequestLogMode {
    /// 返回管理设置使用的稳定字符串。@return info 或 debug。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Info => "info",
            Self::Debug => "debug",
        }
    }

    /// 解析管理端字符串，未知值由调用边界明确处理。@param value 设置中的原始字符串。@return 已知模式或 None。
    pub fn parse(value: &str) -> Option<Self> {
        match value {
            "info" => Some(Self::Info),
            "debug" => Some(Self::Debug),
            _ => None,
        }
    }
}

/// 实际提交给上游的白名单参数，未知字段保留为空。
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct DiagnosticParameters {
    pub model: Option<String>,
    pub max_tokens: Option<u64>,
    pub thinking_type: Option<String>,
    pub thinking_budget: Option<u64>,
    pub effort: Option<String>,
    pub stream: Option<bool>,
    pub tools_count: Option<usize>,
}

/// 只保留安全模型标识，不能把请求正文或凭据片段带入诊断和统计键。
/// @param value 外部模型值。@return 符合既有白名单时的模型名。
pub fn safe_model(value: &str) -> Option<String> {
    (value.len() <= 128
        && value.starts_with("claude-")
        && !value.contains("sk-ant-")
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"-_.".contains(&byte)))
    .then(|| value.to_owned())
}

impl DiagnosticParameters {
    /// 从请求中提取可用于诊断和延迟分组的既有白名单参数。
    /// @param body 已解析的请求，不保留正文或任意扩展字段。@return 参数摘要。
    pub fn from_request(body: &Value) -> Self {
        Self {
            model: body
                .get("model")
                .and_then(Value::as_str)
                .and_then(safe_model),
            max_tokens: body.get("max_tokens").and_then(Value::as_u64),
            thinking_type: body
                .pointer("/thinking/type")
                .and_then(Value::as_str)
                .filter(|value| ["enabled", "disabled", "adaptive"].contains(value))
                .map(str::to_owned),
            thinking_budget: body
                .pointer("/thinking/budget_tokens")
                .and_then(Value::as_u64),
            effort: body
                .pointer("/output_config/effort")
                .and_then(Value::as_str)
                .filter(|value| {
                    ["low", "medium", "high", "xhigh", "max", "default", "none"].contains(value)
                })
                .map(str::to_owned),
            stream: body.get("stream").and_then(Value::as_bool),
            tools_count: body.get("tools").and_then(Value::as_array).map(Vec::len),
        }
    }
}

/// 原生工作进程的实际启动来源。
#[derive(Debug, Clone, Copy, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum NativeStartSource {
    Exec,
    CriuRestore,
}

/// 原生请求实际使用的进程与本地阶段计时，所有耗时来自单调时钟。
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct NativeRuntimeObservation {
    pub worker_id: String,
    pub worker_pid: u32,
    pub kernel_generation: Option<String>,
    pub warm_hit: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub start_source: Option<NativeStartSource>,
    pub preparation_wait_ms: u64,
    pub checkout_ms: u64,
    pub worker_start_ms: Option<u64>,
    pub prepared_ms: u64,
}

impl NativeRuntimeObservation {
    /// 校验发送器报告的进程身份和阶段包含关系。@return 是否可进入持久诊断。
    pub fn is_valid(&self) -> bool {
        Uuid::parse_str(&self.worker_id).is_ok()
            && self.worker_pid != 0
            && self
                .kernel_generation
                .as_ref()
                .is_none_or(|id| Uuid::parse_str(id).is_ok())
            && self.preparation_wait_ms.saturating_add(self.checkout_ms)
                <= self.prepared_ms.saturating_add(2)
            && self
                .worker_start_ms
                .is_none_or(|elapsed| elapsed <= self.checkout_ms.saturating_add(2))
    }
}

/// 受信任 sender 从原生组装快照提取的白名单观察；不包含业务正文或凭据。
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct NativeRequestObservation {
    #[serde(default, skip_serializing_if = "NativeSourceVersion::is_default")]
    pub source_version: NativeSourceVersion,
    pub schema_version: u8,
    pub parameters: DiagnosticParameters,
    pub session_id: Option<String>,
    pub previous_message_id: Option<String>,
    pub body_sha256: String,
    #[serde(default)]
    pub capture_status: Option<String>,
    #[serde(default)]
    pub runtime: Option<NativeRuntimeObservation>,
}

/// 仅在网关与 sender 之间传递的原生观察头，消费后移除。
pub const NATIVE_OBSERVATION_HEADER: &str = "x-v3-native-observation";

/// 已取得同轮模型响应的 V2 正文来源。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TuiBodySource {
    InteractiveCli,
    AccountSender,
}

impl TuiBodySource {
    /// 识别私有协议的已知正文来源。@param value 发送器回执值。@return 匹配的来源。
    pub fn from_wire(value: &str) -> Option<Self> {
        match value {
            "interactive_cli" => Some(Self::InteractiveCli),
            "account_sender" => Some(Self::AccountSender),
            _ => None,
        }
    }

    /// 返回私有响应头所用的值。@return 对应的协议字符串。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::InteractiveCli => "interactive_cli",
            Self::AccountSender => "account_sender",
        }
    }
}

/// 已取得同轮模型响应的 V2 会话启动或复用来源。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TuiSessionOrigin {
    NewSession,
    LiveProcess,
    DiskResume,
    ExternalImport,
}

impl TuiSessionOrigin {
    /// 识别私有协议的已知会话来源。@param value 发送器回执值。@return 匹配的来源。
    pub fn from_wire(value: &str) -> Option<Self> {
        match value {
            "new_session" => Some(Self::NewSession),
            "live_process" => Some(Self::LiveProcess),
            "disk_resume" => Some(Self::DiskResume),
            "external_import" => Some(Self::ExternalImport),
            _ => None,
        }
    }

    /// 返回私有响应头所用的值。@return 对应的协议字符串。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::NewSession => "new_session",
            Self::LiveProcess => "live_process",
            Self::DiskResume => "disk_resume",
            Self::ExternalImport => "external_import",
        }
    }
}

/// 普通 Messages 显式顶层业务指令在实际模型请求中的落点。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TuiInstructionLocation {
    System,
    UserReminder,
}

impl TuiInstructionLocation {
    /// 识别已知业务指令落点。@param value 发送器回执值。@return 匹配的落点。
    pub fn from_wire(value: &str) -> Option<Self> {
        match value {
            "system" => Some(Self::System),
            "user_reminder" => Some(Self::UserReminder),
            _ => None,
        }
    }

    /// 返回私有响应头所用的值。@return 对应的协议字符串。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::System => "system",
            Self::UserReminder => "user_reminder",
        }
    }
}

/// 核对 Claude API 的标准请求 ID。@param value 响应标识。@return 是否符合已有公开格式。
pub fn is_anthropic_request_id(value: &str) -> bool {
    value.len() <= 128
        && value
            .strip_prefix("req_")
            .is_some_and(|rest| !rest.is_empty() && rest.bytes().all(|b| b.is_ascii_alphanumeric()))
}

/// 从实际响应的结构化字段识别策略拒答，普通回答文本不参与。
/// @param value 已完整解析的 JSON 或 SSE data 事件。@return 有限的安全原因分类。
pub fn classify_policy_refusal(value: &Value) -> Option<&'static str> {
    if value
        .get("stop_reason")
        .or_else(|| value.pointer("/delta/stop_reason"))
        .and_then(Value::as_str)
        == Some("refusal")
        || value["type"].as_str() == Some("refusal")
        || value["content"]
            .as_array()
            .is_some_and(|blocks| blocks.iter().any(|b| b["type"] == "refusal"))
        || value.pointer("/content_block/type").and_then(Value::as_str) == Some("refusal")
    {
        return Some("refusal");
    }
    let error = value
        .get("error")
        .filter(|v| v.is_object())
        .or_else(|| (value["type"] == "error").then_some(value))?;
    let codes = [
        error["code"].as_str(),
        error["upstream_code"].as_str(),
        error["type"].as_str(),
    ];
    if codes.contains(&Some("authentication_error")) {
        return None;
    }
    if codes.contains(&Some("reasoning_extraction")) {
        return Some("reasoning_extraction");
    }
    if codes.iter().flatten().any(|c| {
        matches!(
            *c,
            "content_policy"
                | "content_filter"
                | "content_filter_refusal"
                | "cyber_policy"
                | "moderation_blocked"
                | "safety_violation"
                | "usage_policy"
        )
    }) {
        return Some("content_policy");
    }
    let message = error["message"]
        .as_str()
        .unwrap_or_default()
        .to_ascii_lowercase();
    if message.contains("reasoning_extraction") {
        return Some("reasoning_extraction");
    }
    if message.contains("safeguards flagged") {
        return Some("safeguard");
    }
    if message.contains("legal/aup")
        || message.contains("usage policy")
        || message.contains("violate our usage")
    {
        return Some("usage_policy");
    }
    None
}
