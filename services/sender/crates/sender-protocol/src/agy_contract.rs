//! AGY专属私有请求合同，完整RT继续由现有管理服务独占。
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::path::Path;

use crate::error::AppError;
use crate::model::{
    AccountPromptPlacement, AgyClientExtensions, AgyProgressPrompt, normalize_agy_auto_compact,
};
use crate::wire::PreparedRequest;

/// 识别发送前可改走独立历史的热状态失配。@param code 监督器短码。@return 是否属于热状态失配。
pub fn tui_history_conflict(code: &str) -> bool {
    matches!(
        code,
        "agy_tui_history_mismatch"
            | "agy_tui_history_unverified"
            | "agy_tui_history_cancelled"
            | "agy_tui_visible_history_required"
            | "agy_tui_session_missing"
            | "agy_tui_session_model_changed"
            | "agy_tui_system_prompt_session_changed"
            | "agy_tui_system_reminder_history_mismatch"
            | "agy_tui_tool_system_prompt_changed"
            | "gemini_pending_history_mismatch"
            | "gemini_pending_turn_mismatch"
            | "gemini_pending_call_mismatch"
            | "gemini_pending_results_mismatch"
    )
}

/// 固定原版执行体身份，适配资源与业务来源分别记录。
pub const AGY_SOURCE_SHA256: &str =
    "39816d49d5ab92229952987225c23ea3fed7580699dcb4a444e0388e0ac1ce43";
pub const AGY_CANDIDATE_SHA256: &str =
    "f4fd2a6b777d25a19f08a48c6959908fd1fbb3bd63d918d4937ae8f925e59b48";
pub const AGY_161_SHA256: &str =
    "93a2c733b736b700109b4efe9455e553fd97727d69f3dd3974cda0229b899a57";
/// 现役默认请求内核的公开版本。历史及过渡期执行身份仍按各自摘要准确映射。
pub const AGY_REQUEST_VERSION: &str = "1.6.1";
pub const AGY_161_VERSION: &str = "1.6.1";

/// 根据已核验发送器摘要读取固定版本。@param digest 执行体摘要。@return 支持的版本。
pub fn source_version(digest: &str) -> Option<&'static str> {
    match digest {
        AGY_SOURCE_SHA256 => Some("1.5.9"),
        AGY_CANDIDATE_SHA256 => Some("1.5.20"),
        AGY_161_SHA256 => Some(AGY_161_VERSION),
        _ => None,
    }
}

/// 判断执行体摘要是否属于现役受管 V2 交互内核（仅 1.6.1）。
/// @param digest 上报或配置的执行体 SHA-256。@return 属于现役 1.6.1 V2 摘要时为真。
pub fn is_active_tui_source(digest: &str) -> bool {
    digest == AGY_161_SHA256
}

/// 判断执行体摘要是否属于中央网关可识别的 V2 交互内核（含滚动过渡期的历史 1.5.20 与现役 1.6.1）。
/// @param digest 发送器或远端节点回执中的执行体 SHA-256。@return 可识别 V2 摘要时为真。
pub fn is_recognized_tui_source(digest: &str) -> bool {
    matches!(digest, AGY_CANDIDATE_SHA256 | AGY_161_SHA256)
}

/// 普通生成及旧版 AGY V2 共用的原生执行预算。
pub const AGY_REQUEST_SECONDS: i64 = 240;

/// 当前账号发送器和已登记内核共同支持的 V2 流式执行预算。
pub const AGY_TUI_STREAM_SECONDS: u64 = 30 * 60;

/// 原版在 AT 剩余 310 秒时可离线启动，另预留一次完整原生请求时长。
pub const AGY_ACCESS_VALIDITY_SECONDS: i64 = 310 + AGY_REQUEST_SECONDS;

/// 区分主会话的可写身份与辅助轮的只读快照查找键，二者不能同时发送。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum AgySession<'a> {
    Main(&'a str),
    Shadow(&'a str),
}

/// 账号发送器中区分生成和原版搜索的操作。
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum AgyOperation {
    Generate,
    Search,
}

impl AgyOperation {
    /// 返回绑定环境内的专用路由。@return 固定私有路径。
    pub fn path(self) -> &'static str {
        match self {
            Self::Generate => "/internal/agy/generate",
            Self::Search => "/internal/agy/search",
        }
    }

    /// 返回监督器分派的操作名。@return 固定 NDJSON 指令。
    pub fn supervisor_command(self) -> &'static str {
        match self {
            Self::Generate => "submit",
            Self::Search => "search",
        }
    }
}

/// 首版固定映射标识，字符表由原生适配的受管理资源持有。
pub const AGY_SYSTEM_PROMPT_RULE: &str = "new-api-homoglyph-v1";

/// 同一HTTP请求及认证恢复共用的账号系统文本策略。
#[derive(Clone, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct AgySystemPromptPolicy {
    pub schema_version: u8,
    pub enabled: bool,
    pub rule_version: String,
    /// 网关已省略自定义系统段时，用于核对空段回执。跨进程只传原有协议字段。
    #[serde(default, skip_serializing)]
    pub use_native_defaults: bool,
    /// 网关按消息来源组装用户侧扩展，随工具轮冻结。私有信封只携带实际投递的内容。
    #[serde(skip)]
    pub client_extensions: Option<AgyClientExtensions>,
    /// 仅记录发送副本是否含有消息级扩展，诊断不保存正文。
    #[serde(skip)]
    pub client_extensions_present: bool,
    /// 首个稳定扩展块之前的用户分片数。仅在支持检查点恢复的 V2 监督器中使用。
    #[serde(skip)]
    pub client_extension_offset: Option<usize>,
    /// 普通用户段的受信位置。未选择时沿独立系统段。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub user_reminder_index: Option<usize>,
    /// 账号的进度提示独立于客户端系统词的处理。缺省保留旧适配器的行为。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub progress_prompt: Option<AgyProgressPrompt>,
    /// 已协商的账号子代理提示位置。旧发送器与旧内核省略此字段。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub subagent_prompt: Option<AccountPromptPlacement>,
}

impl Default for AgySystemPromptPolicy {
    /// 历史信封缺省关闭。@return 首版关闭策略。
    fn default() -> Self {
        Self::new(false)
    }
}

impl AgySystemPromptPolicy {
    /// 从已准入账号冻结开关。@param enabled 当前账号配置。@return 独立策略快照。
    pub fn new(enabled: bool) -> Self {
        Self {
            schema_version: 1,
            enabled,
            rule_version: AGY_SYSTEM_PROMPT_RULE.into(),
            use_native_defaults: false,
            client_extensions: None,
            client_extensions_present: false,
            client_extension_offset: None,
            user_reminder_index: None,
            progress_prompt: None,
            subagent_prompt: None,
        }
    }

    /// 关闭策略省略私有扩展以保持历史默认发送兼容。@return 是否关闭。
    pub fn is_disabled(&self) -> bool {
        !self.enabled
            && !self.use_native_defaults
            && self.user_reminder_index.is_none()
            && self.progress_prompt.is_none()
            && self.subagent_prompt.is_none()
    }

    /// 拒绝未知规则并保持发送前失败。@return 合同校验结果。
    pub fn validate(&self) -> Result<(), AppError> {
        if self.schema_version != 1
            || self.rule_version != AGY_SYSTEM_PROMPT_RULE
            || self.use_native_defaults && self.user_reminder_index.is_some()
            || self.client_extensions.is_some() && !self.use_native_defaults
        {
            return Err(AppError::BadRequest("AGY系统文本策略版本无效".into()));
        }
        Ok(())
    }

    /// 核对内核实际处理回执及计数一致性。@param report 私有原生回执。@return 是否对应冻结策略。
    pub fn matches_report(&self, report: &Value) -> bool {
        let Some(replaced) = report["replaced_codepoints"].as_u64() else {
            return false;
        };
        let Some(system) = report["system_codepoints"].as_u64() else {
            return false;
        };
        let source = report["source"].as_str();
        let source_matches = if self.user_reminder_index.is_some() {
            source == Some("cortex_user_reminder")
        } else {
            // 旧内核把省略的系统段报告为空自定义段，新内核可以直接报告原生默认。
            source == Some("cortex_custom_system")
                || source == Some("cortex_native_default") && system == 0
        };
        report["schema_version"].as_u64() == Some(u64::from(self.schema_version))
            && report["enabled"].as_bool() == Some(self.enabled)
            && report["rule_version"].as_str() == Some(self.rule_version.as_str())
            && source_matches
            && report
                .get("client_extension_checkpoint")
                .is_none_or(|applied| {
                    applied == true
                        && self.client_extension_offset.is_some()
                        && source == Some("cortex_native_default")
                })
            && self.progress_prompt.is_none_or(|mode| {
                report["progress_prompt"].as_str() == Some(mode.as_str())
                    && report["progress_prompt_applied"]
                        .as_str()
                        .and_then(AgyProgressPrompt::parse)
                        .is_some()
            })
            && self.subagent_prompt.is_none_or(|mode| {
                report["subagent_prompt"].as_str() == Some(mode.as_str())
                    && report["subagent_prompt_applied"]
                        .as_str()
                        .and_then(AccountPromptPlacement::parse)
                        .is_some()
            })
            && report["changed"].as_bool() == Some(replaced > 0)
            && (!self.use_native_defaults || system == 0)
            && (self.enabled || replaced == 0)
            && system >= replaced
            && report["rule_sha256"].as_str().is_some_and(|hash| {
                hash.len() == 64
                    && hash
                        .bytes()
                        .all(|byte| byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase())
            })
    }
}

/// 回填原工具轮的私有信封，沿原许可执行并且不发布新凭据。
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct AgyToolCompletion {
    pub request: PreparedRequest,
    pub api_token_id: i64,
    pub previous_request_id: String,
    pub body: Value,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub gif_frames: bool,
}

/// 管理端冻结的账号内AGY执行配置。
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct AgySenderConfig {
    pub protocol_version: u8,
    pub source_sha256: String,
    pub module_root: String,
    pub binary_path: String,
    pub work_root: String,
    pub max_workers: usize,
    /// 显式零沿现有资源策略表示无限，正数为sender实际限额。
    pub memory_mib: u64,
    /// 宿主在账号内配置的只读 TUI 候选目录。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tui_catalog: Option<String>,
    /// V2 实际加载的登记摘要。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub adapter_revision: Option<String>,
    /// 已登记的交互后端。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub backend: Option<String>,
}

impl AgySenderConfig {
    /// 判断是否选择 V2 交互协议。@return V2 时为真。
    pub fn is_tui(&self) -> bool {
        self.protocol_version == 2
    }

    /// 返回已核对的监督器后端。@return 私有后端名。
    pub fn backend(&self) -> &'static str {
        if self.is_tui() { "agy_tui" } else { "agy" }
    }

    /// 核对固定协议与受控绝对路径。@return 配置校验结果。
    pub fn validate(&self) -> Result<(), AppError> {
        let registered = match self.source_sha256.as_str() {
            AGY_SOURCE_SHA256 => self.protocol_version == 1,
            AGY_CANDIDATE_SHA256 => {
                // 新版只沿已登记内核加载，并绑定同一摘要的独立工作根。
                self.binary_path == "/usr/local/bin/agy-1.5.20"
                    && self
                        .module_root
                        .strip_prefix("/run/v3/agy-kernels/")
                        .is_some_and(|id| {
                            id.len() == 64
                                && id.bytes().all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
                                && self.work_root.strip_prefix("/native/agy/kernels/") == Some(id)
                                && match self.protocol_version {
                                    1 => true,
                                    2 => self.backend.as_deref() == Some("agy_tui")
                                        && self.adapter_revision.as_deref() == Some(id),
                                    _ => false,
                                }
                        })
            }
            AGY_161_SHA256 => {
                // 1.6.1 仅支持 V2 交互内核，不允许走已退役 V1 协议。
                self.binary_path == "/usr/local/bin/agy-1.6.1"
                    && self.protocol_version == 2
                    && self.backend.as_deref() == Some("agy_tui")
                    && self
                        .module_root
                        .strip_prefix("/run/v3/agy-kernels/")
                        .is_some_and(|id| {
                            id.len() == 64
                                && id.bytes().all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
                                && self.work_root.strip_prefix("/native/agy/kernels/") == Some(id)
                                && self.adapter_revision.as_deref() == Some(id)
                        })
            }
            _ => false,
        };
        if !registered
            || (!self.is_tui() && (self.backend.is_some() || self.adapter_revision.is_some()))
            || self.tui_catalog.as_deref().is_some_and(|path| !self.is_tui() || !Path::new(path).is_absolute())
            || self.max_workers == 0
            || self.max_workers > 64
            || [&self.module_root, &self.binary_path, &self.work_root]
                .iter()
                .any(|value| !Path::new(value).is_absolute())
        {
            return Err(AppError::ServiceUnavailable("AGY执行配置身份无效".into()));
        }
        Ok(())
    }
}

/// 从原生模型目录冻结的枚举标识。
#[derive(Clone, Deserialize, Serialize, PartialEq, Eq)]
#[serde(untagged)]
pub enum AgyModelId {
    Name(String),
    Number(u32),
}

impl AgyModelId {
    /// 核对原生枚举JSON形状。@return 标识是否可接受。
    pub fn is_valid(&self) -> bool {
        match self {
            Self::Name(value) => {
                value.starts_with("MODEL_")
                    && value.len() > 6
                    && value.len() <= 128
                    && value.bytes().all(|byte| {
                        byte.is_ascii_uppercase() || byte.is_ascii_digit() || byte == b'_'
                    })
            }
            Self::Number(value) => *value > 0 && *value <= i32::MAX as u32,
        }
    }
}

/// 运行环境为新工具批次冻结的续轮策略。
#[derive(Clone, Copy, Debug, Default, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum AgyToolContinuationMode {
    #[default]
    Claim,
    History,
    ClaimWithHistory,
}

impl AgyToolContinuationMode {
    /// 给诊断记录提供固定标识。@return 策略标识。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Claim => "claim",
            Self::History => "history",
            Self::ClaimWithHistory => "claim_with_history",
        }
    }
}

/// 同一账号锁内取得的AT-only运行快照；禁止派生Debug。
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct AgyAccessSnapshot {
    pub account_id: i64,
    pub credential_generation: i64,
    pub access_token: String,
    pub expires_at: i64,
    pub email: String,
}

impl AgyAccessSnapshot {
    /// 核对账号、正代次及令牌格式，不检查过期时刻（供已携受管刷新热续轮核对原身份）。
    /// @return 快照结构校验结果。
    pub fn validate_structure(&self) -> Result<(), AppError> {
        if self.account_id < 1
            || self.credential_generation < 1
            || self.expires_at <= 0
            || self.access_token.is_empty()
            || self.access_token.len() > 16384
            || !self
                .access_token
                .bytes()
                .all(|byte| (33..127).contains(&byte))
        {
            return Err(AppError::ServiceUnavailable("AGY运行凭据快照无效".into()));
        }
        Ok(())
    }

    /// 核对正代次及当前有效AT。@param now 当前UTC毫秒。@return 快照校验结果。
    pub fn validate(&self, now: u64) -> Result<(), AppError> {
        self.validate_structure()?;
        if self.expires_at <= now as i64 {
            return Err(AppError::ServiceUnavailable("AGY运行凭据快照无效".into()));
        }
        Ok(())
    }
}

/// 网关在同次准入内冻结的Gemini请求，秘密仅传入账号发送器。
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct AgySubmission {
    pub request: PreparedRequest,
    pub api_token_id: i64,
    pub credential_snapshot: AgyAccessSnapshot,
    pub model: String,
    pub native_model: AgyModelId,
    pub body: Value,
    #[serde(default, skip_serializing_if = "AgySystemPromptPolicy::is_disabled")]
    pub system_prompt_policy: AgySystemPromptPolicy,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub gif_frames: bool,
    #[serde(default)]
    pub capture_enabled: bool,
    /// 来自受信发送请求头的正文显示策略，对旧发送器保持兼容。
    #[serde(skip)]
    pub full_egress: bool,
    /// 由受信私有请求头标识 Messages 工具图，在支持的内核冷导入时生效。
    #[serde(skip)]
    pub messages_history: bool,
    /// 独立追问引用已回填的结果，V2 必须核对已关闭的同会话检查点。
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub tui_tool_followup: bool,
    /// 从已鉴权的发送请求头取得，表示网关已核对旧工具结果的正文。
    #[serde(skip)]
    pub tui_tool_history_verified: bool,
    /// 从已鉴权的发送请求头取得，说明客户端声明的本机初始主工作目录（仅用于提示纠偏，不用于宿主或容器目录访问）。
    #[serde(skip)]
    pub client_cwd: Option<String>,
    /// 受信网关已登记独立历史生成许可，旧发送器在提交之前拒绝未知字段。
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub tui_history_fork: bool,
    /// 本次模型生成冻结的账号原生安全开关。
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub disable_safety_filtering: bool,
    /// 发送器与 V2 内核均支持时冻结的账号自动压缩阈值；省略时沿用原厂默认，旧发送器不会收到该字段。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub auto_compact_override: Option<String>,
    /// 热续轮交给本机刷新端点的当前代次快照；只在发送器声明受管刷新时发送，旧发送器不会收到该字段。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub credential_relay: Option<AgyAccessSnapshot>,
}

impl AgySubmission {
    /// 核对调用方、模型和同账号快照。@param now 当前UTC毫秒。@return 业务信封校验结果。
    pub fn validate(&self, now: u64) -> Result<(), AppError> {
        // 携带未过期受管刷新代次的热续轮允许原身份快照仅豁免过期校验，仍须通过完整结构与同账号不回退校验。
        if let Some(relay) = &self.credential_relay {
            relay.validate(now)?;
            self.credential_snapshot.validate_structure()?;
        } else {
            self.credential_snapshot.validate(now)?;
        }
        self.system_prompt_policy.validate()?;
        if self.api_token_id < 1
            || self.request.account_id != self.credential_snapshot.account_id
            || self.credential_relay.as_ref().is_some_and(|relay| {
                relay.account_id != self.credential_snapshot.account_id
                    || relay.credential_generation < self.credential_snapshot.credential_generation
            })
            || !self.native_model.is_valid()
            || !["gemini-", "claude-", "gpt-"]
                .iter()
                .any(|prefix| self.model.starts_with(prefix))
            || self.model.is_empty()
            || self.model.len() > 128
            || !self
                .model
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_' | b'.'))
            || !self.body.is_object()
        {
            return Err(AppError::BadRequest("AGY请求归属或模型无效".into()));
        }
        // 空值由省略字段表达；其余只接受管理端保存时已规范的写法。
        if self.auto_compact_override.as_deref().is_some_and(|value| {
            value.is_empty() || normalize_agy_auto_compact(value).as_deref() != Some(value)
        }) {
            return Err(AppError::BadRequest("AGY自动压缩阈值无效".into()));
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use serde_json::{Value, json};

    use super::{AgySubmission, AgySystemPromptPolicy};
    use crate::model::normalize_agy_auto_compact;

    /// 阈值缺省时信封逐字节保持旧形状，携带时只接受规范写法。
    #[test]
    fn agy_auto_compact_override_is_optional_and_normalized() {
        for (input, expected) in [
            ("", Some("")),
            ("700000", Some("700000")),
            ("800k", Some("800K")),
            (" 0.5m ", Some("0.5M")),
            ("1%", Some("1%")),
            ("100%", Some("100%")),
            ("0", None),
            ("0K", None),
            ("0.0M", None),
            ("101%", None),
            ("80 %", None),
            ("abc", None),
            ("123456789", None),
        ] {
            assert_eq!(
                normalize_agy_auto_compact(input).as_deref(),
                expected,
                "{input}"
            );
        }
        let now = 1_000;
        let mut submission: AgySubmission = serde_json::from_value(json!({
            "request": {"account_id": 7, "environment_id": "synthetic", "generation": 1,
                "request_id": "00000000-0000-0000-0000-000000000001", "deadline_unix_ms": 9_000,
                "method": "POST", "target_url": "https://example.invalid", "headers": [],
                "preserve_header_casing": false},
            "api_token_id": 3,
            "credential_snapshot": {"account_id": 7, "credential_generation": 1,
                "access_token": "synthetic", "expires_at": 9_000, "email": "agy@example.invalid"},
            "model": "gemini-3-flash", "native_model": "MODEL_GEMINI_3_FLASH", "body": {}
        }))
        .unwrap();
        let legacy = serde_json::to_vec(&submission).unwrap();
        assert!(!String::from_utf8_lossy(&legacy).contains("auto_compact_override"));
        submission.validate(now).unwrap();
        submission.auto_compact_override = Some("800K".into());
        submission.validate(now).unwrap();
        assert_eq!(
            serde_json::to_value(&submission).unwrap()["auto_compact_override"],
            "800K"
        );
        for invalid in ["", "800k", "120%"] {
            submission.auto_compact_override = Some(invalid.into());
            assert!(submission.validate(now).is_err(), "{invalid}");
        }
    }

    /// 热续轮的新代次快照缺省时不进入信封，携带时必须属于同一账号且未过期。
    #[test]
    fn agy_credential_relay_is_optional_and_bound_to_the_account() {
        let now = 1_000;
        let snapshot = json!({"account_id": 7, "credential_generation": 2,
            "access_token": "relay", "expires_at": 9_000, "email": "agy@example.invalid"});
        let mut submission: AgySubmission = serde_json::from_value(json!({
            "request": {"account_id": 7, "environment_id": "synthetic", "generation": 1,
                "request_id": "00000000-0000-0000-0000-000000000001", "deadline_unix_ms": 9_000,
                "method": "POST", "target_url": "https://example.invalid", "headers": [],
                "preserve_header_casing": false},
            "api_token_id": 3,
            "credential_snapshot": {"account_id": 7, "credential_generation": 1,
                "access_token": "synthetic", "expires_at": 9_000, "email": "agy@example.invalid"},
            "model": "gemini-3-flash", "native_model": "MODEL_GEMINI_3_FLASH", "body": {}
        }))
        .unwrap();
        assert!(
            serde_json::to_value(&submission)
                .unwrap()
                .get("credential_relay")
                .is_none()
        );
        submission.credential_relay = Some(serde_json::from_value(snapshot.clone()).unwrap());
        submission.validate(now).unwrap();
        assert_eq!(
            serde_json::to_value(&submission).unwrap()["credential_relay"],
            snapshot
        );
        for (field, value) in [
            ("account_id", json!(8)),
            ("expires_at", json!(now)),
            ("credential_generation", json!(0)),
        ] {
            let mut invalid = snapshot.clone();
            invalid[field] = value;
            submission.credential_relay = Some(serde_json::from_value(invalid).unwrap());
            assert!(submission.validate(now).is_err(), "{field}");
        }
        // 原快照已过期时：无受管刷新或刷新代次回退必须拒绝，携带未过期新代次放行。
        submission.credential_snapshot.credential_generation = 2;
        submission.credential_snapshot.expires_at = now as i64 - 1;
        submission.credential_relay = None;
        assert!(submission.validate(now).is_err());
        let mut regressed = snapshot.clone();
        regressed["credential_generation"] = json!(1);
        submission.credential_relay = Some(serde_json::from_value(regressed).unwrap());
        assert!(submission.validate(now).is_err());
        let mut valid_relay = snapshot.clone();
        valid_relay["credential_generation"] = json!(3);
        submission.credential_relay = Some(serde_json::from_value(valid_relay).unwrap());
        submission.validate(now).unwrap();
    }

    /// 忽略动作保留旧线协议，并校验新旧空系统段回执。
    #[test]
    fn agy_ignored_policy_serializes_legacy_shape_and_requires_empty_receipt() {
        for enabled in [false, true] {
            let mut policy = AgySystemPromptPolicy::new(enabled);
            policy.use_native_defaults = true;
            let serialized = serde_json::to_value(&policy).unwrap();
            assert_eq!(
                serialized,
                serde_json::to_value(AgySystemPromptPolicy::new(enabled)).unwrap()
            );
            for source in ["cortex_custom_system", "cortex_native_default"] {
                let mut report: Value = serialized.clone();
                report["source"] = json!(source);
                report["system_codepoints"] = json!(0);
                report["replaced_codepoints"] = json!(0);
                report["changed"] = json!(false);
                report["rule_sha256"] = json!("a".repeat(64));
                assert!(policy.matches_report(&report));
                let mut extensions = policy.clone();
                extensions.client_extensions = Some(Default::default());
                extensions.client_extensions_present = true;
                extensions.client_extension_offset = Some(1);
                assert_eq!(serde_json::to_value(&extensions).unwrap(), serialized);
                assert!(extensions.matches_report(&report));
                report["client_extension_checkpoint"] = json!(true);
                assert!(!policy.matches_report(&report));
                assert_eq!(
                    extensions.matches_report(&report),
                    source == "cortex_native_default"
                );
                report
                    .as_object_mut()
                    .unwrap()
                    .remove("client_extension_checkpoint");
                report["system_codepoints"] = json!(1);
                assert!(!policy.matches_report(&report));
            }
        }
    }

    #[test]
    fn agy_161_sender_config_requires_v2_and_matching_binary() {
        let rev = "b".repeat(64);
        let mut cfg = super::AgySenderConfig {
            protocol_version: 2,
            source_sha256: super::AGY_161_SHA256.into(),
            module_root: format!("/run/v3/agy-kernels/{rev}"),
            binary_path: "/usr/local/bin/agy-1.6.1".into(),
            work_root: format!("/native/agy/kernels/{rev}"),
            max_workers: 2,
            memory_mib: 1024,
            tui_catalog: None,
            adapter_revision: Some(rev.clone()),
            backend: Some("agy_tui".into()),
        };
        assert!(cfg.validate().is_ok());
        assert_eq!(super::source_version(super::AGY_161_SHA256), Some("1.6.1"));
        assert_eq!(super::source_version(super::AGY_CANDIDATE_SHA256), Some("1.5.20"));
        assert!(super::is_active_tui_source(super::AGY_161_SHA256));
        assert!(!super::is_active_tui_source(super::AGY_CANDIDATE_SHA256));
        assert!(!super::is_active_tui_source(super::AGY_SOURCE_SHA256));
        assert!(super::is_recognized_tui_source(super::AGY_161_SHA256));
        assert!(super::is_recognized_tui_source(super::AGY_CANDIDATE_SHA256));
        assert!(!super::is_recognized_tui_source(super::AGY_SOURCE_SHA256));

        // 1.6.1 不允许绑定 1.5.20 二进制或退回 V1 协议。
        let mut wrong_bin = cfg.clone();
        wrong_bin.binary_path = "/usr/local/bin/agy-1.5.20".into();
        assert!(wrong_bin.validate().is_err());

        cfg.protocol_version = 1;
        cfg.backend = None;
        cfg.adapter_revision = None;
        assert!(cfg.validate().is_err());
    }
}
