use chrono::{DateTime, Utc};
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::Value;

/// 账号为 V2 新会话选择的原版 Claude Code。
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum TuiCliVersion {
    #[serde(rename = "2.1.293")]
    #[default]
    V293,
    #[serde(rename = "2.1.321")]
    V321,
    #[serde(rename = "2.1.354")]
    V354,
}

impl TuiCliVersion {
    /// 供账号存储及私有预留协议使用的完整版本。@return 固定版本。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::V293 => "2.1.293",
            Self::V321 => "2.1.321",
            Self::V354 => "2.1.354",
        }
    }

    /// 供冻结列 `tui_cli_version` 落盘的兼容基础值，确保回滚旧网关时不触犯迁移 #19 CHECK 约束。
    /// @return `'2.1.293'` 或 `'2.1.321'`。
    pub fn legacy_column(self) -> &'static str {
        match self {
            Self::V293 => "2.1.293",
            Self::V321 | Self::V354 => "2.1.321",
        }
    }

    /// 供覆盖列 `tui_cli_version_override` 落盘的值（空串经 SQL `NULLIF` 存为 `NULL`）。
    /// @return `V354` 返回 `"2.1.354"`，其余返回空串。
    pub fn override_column(self) -> &'static str {
        match self {
            Self::V354 => "2.1.354",
            Self::V293 | Self::V321 => "",
        }
    }

    /// 从基础列与覆盖列共同还原有效版本；旧网关将基础列改回 `'2.1.293'` 时，残留覆盖值自动失效。
    /// @param base 基础列 `tui_cli_version` 值。
    /// @param override_value 覆盖列 `tui_cli_version_override` 值。
    /// @return 还原后的有效 V2 CLI 版本。
    pub fn from_columns(base: Option<&str>, override_value: Option<&str>) -> Self {
        match (base, override_value) {
            (Some("2.1.321"), Some("2.1.354")) => Self::V354,
            (Some("2.1.321"), _) => Self::V321,
            _ => Self::V293,
        }
    }
}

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

/// 上游 session 池默认容量；只有账号显式开启时生效。
pub const DEFAULT_UPSTREAM_SESSION_POOL_SIZE: i32 = 3;
/// 上游 session 池容量上限。
pub const MAX_UPSTREAM_SESSION_POOL_SIZE: i32 = 20;
/// 上游 session 池默认活跃 TTL（分钟）。
pub const DEFAULT_UPSTREAM_SESSION_TTL_MINUTES: i32 = 60;
/// 上游 session 池最小活跃 TTL（分钟）。
pub const MIN_UPSTREAM_SESSION_TTL_MINUTES: i32 = 5;
/// 上游 session 池最大活跃 TTL（分钟）。
pub const MAX_UPSTREAM_SESSION_TTL_MINUTES: i32 = 1440;
/// 上游 session 池默认 TTL 刷新策略。
pub const DEFAULT_UPSTREAM_SESSION_REFRESH_POLICY: &str = "mapped_request";

mod optional_timestamp_millis {
    use chrono::{DateTime, TimeZone, Utc};
    use serde::{Deserialize, Deserializer, Serializer};

    pub fn serialize<S>(value: &Option<DateTime<Utc>>, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        match value {
            Some(dt) => serializer.serialize_i64(dt.timestamp_millis()),
            None => serializer.serialize_none(),
        }
    }

    pub fn deserialize<'de, D>(deserializer: D) -> Result<Option<DateTime<Utc>>, D::Error>
    where
        D: Deserializer<'de>,
    {
        let value = Option::<i64>::deserialize(deserializer)?;
        value
            .map(|ms| {
                Utc.timestamp_millis_opt(ms)
                    .single()
                    .ok_or_else(|| serde::de::Error::custom("invalid timestamp millis"))
            })
            .transpose()
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "lowercase")]
pub enum AccountStatus {
    Active,
    Error,
    Disabled,
}

impl Default for AccountStatus {
    fn default() -> Self {
        Self::Active
    }
}

impl std::fmt::Display for AccountStatus {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Active => write!(f, "active"),
            Self::Error => write!(f, "error"),
            Self::Disabled => write!(f, "disabled"),
        }
    }
}

impl From<String> for AccountStatus {
    fn from(s: String) -> Self {
        match s.as_str() {
            "active" => Self::Active,
            "error" => Self::Error,
            "disabled" => Self::Disabled,
            _ => Self::Active,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum AccountAuthType {
    SetupToken,
    Oauth,
}

/// 真实 CLI 重授权产生的受控凭据导入；不允许顺便修改账号环境。
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct OAuthCredentialImport {
    pub operation_id: String,
    pub owner: String,
    pub generation: String,
    pub email: String,
    pub account_uuid: Option<String>,
    pub organization_uuid: Option<String>,
    pub access_token: String,
    pub refresh_token: String,
    pub expires_at: i64,
    /// 真实登录产物中的套餐类型；缺失时保留原元数据及旧回执摘要。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub subscription_type: Option<String>,
    /// 真实登录产物中的分级，不能从商业套餐名称推断。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub rate_limit_tier: Option<String>,
}

impl Default for AccountAuthType {
    fn default() -> Self {
        Self::SetupToken
    }
}

impl std::fmt::Display for AccountAuthType {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::SetupToken => write!(f, "setup_token"),
            Self::Oauth => write!(f, "oauth"),
        }
    }
}

impl From<String> for AccountAuthType {
    fn from(s: String) -> Self {
        match s.as_str() {
            "oauth" => Self::Oauth,
            _ => Self::SetupToken,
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
    pub(crate) fn parse(value: &str) -> Option<Self> {
        match value {
            "off" => Some(Self::Off),
            "system" => Some(Self::System),
            "user_reminder" => Some(Self::UserReminder),
            _ => None,
        }
    }

    /// 返回持久层和私有回执共用的线协议值。@return 固定位置。
    pub(crate) fn as_str(self) -> &'static str {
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
pub(crate) const AGY_AUTO_COMPACT_INVALID: &str =
    "自动压缩阈值须为正整数 token 数、K/M 简写（如 800K、0.5M）或 1%～100%";

/// AGY 账号默认自动压缩阈值；默认压到 100% 避免原厂在 256K/512K 提前压缩击穿客户端 1M 前缀缓存。
/// 空串仍表示显式沿用 AGY 原厂默认阈值。
pub(crate) const DEFAULT_AGY_AUTO_COMPACT_OVERRIDE: &str = "100%";

/// 规范化 AGY CLI 自动压缩阈值，规则与账号内 V2 监督器一致。
/// 原厂 1.5.20 接受 token 数、`K`/`M` 简写和 `1%～100%`；空串表示沿用原厂默认阈值。
/// @param value 管理端提交的阈值。@return 去除首尾空白、简写单位大写后的值；格式无效时为空。
pub(crate) fn normalize_agy_auto_compact(value: &str) -> Option<String> {
    let value = value.trim().to_ascii_uppercase();
    if value.is_empty() {
        return Some(value);
    }
    let valid = Regex::new(
        r"^(?:[1-9][0-9]{0,7}|(?:0|[1-9][0-9]{0,4})(?:\.[0-9]{1,3})?[KM]|(?:[1-9][0-9]?|100)%)$",
    )
    .unwrap()
    .is_match(&value);
    // 简写数值须为正；`0K` 不是关闭压缩，只会被原厂当作无效设置。
    let positive = value
        .strip_suffix(['K', 'M'])
        .is_none_or(|number| number.parse::<f64>().is_ok_and(|number| number > 0.0));
    (valid && positive).then_some(value)
}

/// Claude 账号开启减少子代理调用时使用的固定提示。
pub(crate) const CLAUDE_SUBAGENT_INSTRUCTION: &str =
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
    pub(crate) fn mask(self) -> i32 {
        i32::from(self.model_identity)
            | (i32::from(self.git_attribution) << 1)
            | (i32::from(self.token_budget) << 2)
            | (i32::from(self.builtin_claude_skills) << 3)
    }

    /// 兼容第 29 版 `options` 列的低三位掩码（0..=7）。@return 模型、署名、令牌三位值。
    pub(crate) fn legacy_mask(self) -> i32 {
        self.mask() & 7
    }

    /// 解码已由数据库约束的工具轮选择。@param mask 原始四位值。@return 当时的四个开关。
    pub(crate) fn from_mask(mask: i32) -> Self {
        Self {
            model_identity: mask & 1 != 0,
            git_attribution: mask & 2 != 0,
            token_budget: mask & 4 != 0,
            builtin_claude_skills: mask & 8 != 0,
        }
    }
}

/// 网关账号的身份、运行配置、凭据和最近观测用量。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Account {
    pub id: i64,
    /// 账号平台；旧账号缺省归属 Claude Code。
    #[serde(default = "default_account_platform")]
    pub platform: String,
    /// AGY 账号的系统文本同形体策略，缺省关闭。
    #[serde(default)]
    pub agy_system_prompt_homoglyph_enabled: bool,
    /// AGY Messages 提示词位置试验，缺省关闭。
    #[serde(default)]
    pub agy_system_prompt_as_user_reminder: bool,
    /// AGY V2 独立保留消息级扩展。旧版继续使用原来的两项系统词设置。
    #[serde(default)]
    pub agy_v2_preserve_client_context: bool,
    /// 各条目独立保存，其他系统词策略下保持休眠。
    #[serde(flatten)]
    pub agy_client_extensions: AgyClientExtensions,
    /// 账号的进度提示位置，缺省关闭。
    #[serde(default)]
    pub agy_progress_prompt: AgyProgressPrompt,
    /// AGY 账号减少子代理调用的提示位置，缺省关闭。
    #[serde(default)]
    pub agy_subagent_prompt: AccountPromptPlacement,
    /// AGY V2 进程的自动压缩阈值，空串沿用原厂默认。
    #[serde(default)]
    pub agy_auto_compact_override: String,
    /// Claude 账号减少子代理调用的提示位置，缺省关闭。
    #[serde(default)]
    pub claude_subagent_prompt: AccountPromptPlacement,
    /// 账号级覆盖：让当前内核生成默认系统提示词。
    #[serde(default, skip_serializing)]
    pub ignore_client_system_prompt: bool,
    /// 原生 V1 选用用户提醒，独立于 V2 的提示词位置。
    #[serde(default, skip_serializing)]
    pub native_system_prompt_as_user_reminder: bool,
    /// 账号 V2 新进程的期望版本，实际运行版本由各次尝试报告。
    #[serde(default)]
    pub tui_cli_version: TuiCliVersion,
    /// V2 专用设置由管理响应按已核验能力展示。
    #[serde(default, skip_serializing)]
    pub tui_system_prompt_policy: TuiSystemPromptPolicy,
    /// AGY 账号的 GIF 抽帧策略，缺省关闭。
    #[serde(default)]
    pub agy_gif_frames_enabled: bool,
    /// 交给 AGY 原生 `disableSafetyFiltering` 处理，缺省关闭。
    #[serde(default)]
    pub agy_disable_safety_filtering: bool,
    pub name: String,
    pub email: String,
    pub status: AccountStatus,
    #[serde(default)]
    pub auth_type: AccountAuthType,
    #[serde(default)]
    pub setup_token: String,
    #[serde(default)]
    pub access_token: String,
    #[serde(default)]
    pub refresh_token: String,
    #[serde(default, with = "optional_timestamp_millis")]
    pub expires_at: Option<DateTime<Utc>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub oauth_refreshed_at: Option<DateTime<Utc>>,
    #[serde(default)]
    pub auth_error: String,
    #[serde(default)]
    pub proxy_url: String,
    pub device_id: String,
    pub canonical_env: Value,
    #[serde(rename = "canonical_prompt_env")]
    pub canonical_prompt: Value,
    pub canonical_process: Value,
    /// 账号请求构造后端；历史默认沿用原有 Rust 转发。
    #[serde(default = "default_request_backend")]
    pub request_backend: String,
    /// OAuth account UUID（强烈推荐填写，用于遥测改写）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub account_uuid: Option<String>,
    /// OAuth organization UUID（强烈推荐填写，用于遥测改写）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub organization_uuid: Option<String>,
    /// 官方原始订阅类型：ultra / max / pro / team / enterprise。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub subscription_type: Option<String>,
    /// 官方登录产物明确提供的分级；缺失时不能把协议兼容值当成套餐事实。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub rate_limit_tier: Option<String>,
    #[serde(default = "default_concurrency")]
    pub concurrency: i32,
    #[serde(default = "default_priority")]
    pub priority: i32,
    /// 账号级每分钟请求数上限，0 表示不限制。
    #[serde(default)]
    pub rpm_limit: i32,
    /// 账号 5 小时用量百分比上限，0 表示不限制，启用时为 1～100。
    #[serde(default)]
    pub five_hour_usage_limit_percent: i32,
    /// 账号 7 天用量百分比上限，0 表示不限制，启用时为 1～100。
    #[serde(default)]
    pub seven_day_usage_limit_percent: i32,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub rate_limited_at: Option<DateTime<Utc>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub rate_limit_reset_at: Option<DateTime<Utc>>,
    #[serde(default)]
    pub disable_reason: String,
    /// 是否启用后台自动轮询用量数据（仅 OAuth 账号有效）。
    #[serde(default)]
    pub auto_poll_usage: bool,
    /// 是否允许客户端申请 Fast；默认禁止，同时移除根级 `speed: "fast"` 和 Fast beta，回落普通模式。
    #[serde(default)]
    pub allow_fast_mode: bool,
    /// 是否启用账号级上游 session 池；默认关闭，保持旧协议行为。
    #[serde(default)]
    pub upstream_session_pool_enabled: bool,
    /// 上游 session 池容量；`0` 等价关闭，启用时有效范围为 `1..=20`。
    #[serde(default = "default_upstream_session_pool_size")]
    pub upstream_session_pool_size: i32,
    /// 上游 session 池活跃 TTL（分钟），有效范围为 `5..=1440`。
    #[serde(default = "default_upstream_session_ttl_minutes")]
    pub upstream_session_ttl_minutes: i32,
    /// 上游 session 池 TTL 刷新策略：`mapped_request` 或 `owner_only`。
    #[serde(default = "default_upstream_session_refresh_policy")]
    pub upstream_session_refresh_policy: String,
    #[serde(default)]
    pub usage_data: Value,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub usage_fetched_at: Option<DateTime<Utc>>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

fn default_request_backend() -> String {
    "legacy".into()
}

fn default_concurrency() -> i32 {
    3
}
fn default_priority() -> i32 {
    50
}
fn default_upstream_session_pool_size() -> i32 {
    DEFAULT_UPSTREAM_SESSION_POOL_SIZE
}
fn default_upstream_session_ttl_minutes() -> i32 {
    DEFAULT_UPSTREAM_SESSION_TTL_MINUTES
}
fn default_upstream_session_refresh_policy() -> String {
    DEFAULT_UPSTREAM_SESSION_REFRESH_POLICY.to_string()
}

/// 调度额度的观测状态，区分未知资料与已结束的旧周期。
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum UsageQuotaState {
    Unknown,
    ResetPending,
    Observed,
}

/// 普通额度窗口的共享投影，供调度评分和重置刷新使用。
pub struct UsageQuota {
    pub remaining: f64,
    pub state: UsageQuotaState,
}

/// 反重力共享额度所属的模型组。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum AgyQuotaGroup {
    Gemini,
    ClaudeGpt,
}

impl AgyQuotaGroup {
    /// 取得实际目录型号的额度归属。@param model 已解析的型号。@return 已知模型组。
    pub fn for_model(model: &str) -> Option<Self> {
        let model = model.to_ascii_lowercase();
        if model.starts_with("gemini-") {
            Some(Self::Gemini)
        } else if model.starts_with("claude-") || model.starts_with("gpt-") {
            Some(Self::ClaudeGpt)
        } else {
            None
        }
    }

    /// 取得统计与管理接口使用的模型组键。@return 固定组键。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Gemini => "gemini",
            Self::ClaudeGpt => "claude_gpt",
        }
    }

    /// 取得原生额度和管理摘要共用的组名。@return 固定的公开组名。
    pub fn label(self) -> &'static str {
        match self {
            Self::Gemini => "Gemini Models",
            Self::ClaudeGpt => "Claude and GPT models",
        }
    }
}

/// 一次反重力共享额度窗口的有效字段。
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct AgyGroupWindowReading {
    pub remaining_fraction: Option<f64>,
    pub remaining_amount: Option<u64>,
    pub reset_at: Option<DateTime<Utc>>,
    reset_at_missing: bool,
}

impl AgyGroupWindowReading {
    /// 读取有效剩余额度。@return 仅有明确零余量时也返回 0。
    pub fn effective_remaining_fraction(&self) -> Option<f64> {
        self.remaining_fraction
            .or_else(|| (self.remaining_amount == Some(0)).then_some(0.0))
    }

    fn from_value(window: &Value) -> Self {
        let parsed_reset = window["reset_at"]
            .as_str()
            .and_then(|value| DateTime::parse_from_rfc3339(value).ok())
            .map(|value| value.with_timezone(&Utc));
        // proto3/Go 零值时间戳（<= 1970-01-01T00:00:00Z）表示桶尚未开始计时，等同无重置时间。
        let is_epoch_sentinel = parsed_reset.is_some_and(|dt| dt.timestamp_millis() <= 0);
        Self {
            remaining_fraction: window["remaining_fraction"]
                .as_f64()
                .filter(|fraction| fraction.is_finite() && (0.0..=1.0).contains(fraction)),
            remaining_amount: window["remaining_amount"].as_u64(),
            reset_at: parsed_reset.filter(|dt| dt.timestamp_millis() > 0),
            reset_at_missing: window.get("reset_at").is_none_or(Value::is_null)
                || is_epoch_sentinel,
        }
    }
}

/// 同一反重力模型组的两个独立额度窗口。
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct AgyGroupWindows {
    pub five_hour: Option<AgyGroupWindowReading>,
    pub weekly: Option<AgyGroupWindowReading>,
}

/// 兼容缺少平台字段的旧管理载荷。@return Claude Code 平台标识。
fn default_account_platform() -> String {
    "claude_code".into()
}

impl Account {
    /// 读取原生 V1 的生效动作。@return 显式忽略优先，其余沿本 V1 选择。
    pub(crate) fn effective_native_system_prompt_policy(&self) -> TuiSystemPromptPolicy {
        if self.ignore_client_system_prompt {
            TuiSystemPromptPolicy::Ignore
        } else if self.native_system_prompt_as_user_reminder {
            TuiSystemPromptPolicy::UserReminder
        } else {
            TuiSystemPromptPolicy::Replace
        }
    }

    /// 读取 V2 本轮的生效动作。@return 账号覆盖项优先于原有 V2 动作。
    pub(crate) fn effective_tui_system_prompt_policy(&self) -> TuiSystemPromptPolicy {
        if self.ignore_client_system_prompt {
            TuiSystemPromptPolicy::Ignore
        } else {
            self.tui_system_prompt_policy
        }
    }

    /// 判断是否属于现有 Claude Code 平台。@return 精确匹配已知平台时为真。
    pub fn is_claude_code(&self) -> bool {
        self.platform == "claude_code"
    }

    /// 判断是否属于 Antigravity 平台。@return 精确匹配已知平台时为真。
    pub fn is_antigravity(&self) -> bool {
        self.platform == "antigravity"
    }

    /// 读取反重力原生观测的两个模型组窗口。
    /// @param group 要读取的额度组。
    /// @param now_ms 查询时刻的 UTC 毫秒。
    /// @return 经桶 ID 或组名匹配的窗口，缺少有效观测时为空。
    pub fn agy_group_windows(&self, group: AgyQuotaGroup, now_ms: i64) -> AgyGroupWindows {
        let groups = &self.usage_data["platform_quota"]["groups"];
        if !self.is_antigravity()
            || !groups["observed_at_ms"]
                .as_i64()
                .is_some_and(|observed| observed > 0 && observed <= now_ms)
        {
            return AgyGroupWindows::default();
        }
        let name = group.label();
        let find_window = |period| {
            let mut fallback = None;
            for item in groups["items"].as_array().into_iter().flatten() {
                for window in item["windows"].as_array().into_iter().flatten() {
                    if window["period"].as_str() != Some(period) {
                        continue;
                    }
                    let bucket_group = match (window["id"].as_str(), period) {
                        (Some("gemini-5h"), "5h") | (Some("gemini-weekly"), "weekly") => {
                            Some(AgyQuotaGroup::Gemini)
                        }
                        (Some("3p-5h"), "5h") | (Some("3p-weekly"), "weekly") => {
                            Some(AgyQuotaGroup::ClaudeGpt)
                        }
                        _ => None,
                    };
                    if bucket_group == Some(group) {
                        return Some(AgyGroupWindowReading::from_value(window));
                    }
                    // 历史组名可补全缺失的桶 ID。有效的其它组桶 ID 始终拥有自己的额度归属。
                    if bucket_group.is_none() && item["name"] == name && fallback.is_none() {
                        fallback = Some(AgyGroupWindowReading::from_value(window));
                    }
                }
            }
            fallback
        };
        AgyGroupWindows {
            five_hour: find_window("5h"),
            weekly: find_window("weekly"),
        }
    }

    /// 投影请求所属组的可用额度，供实际选号和管理摘要共用。
    /// @param group 请求所属的反重力模型组。
    /// @param now_ms 当前 UTC 毫秒。
    /// @return 当前剩余额度以及观测状态。
    pub fn usage_quota_for_group(&self, group: Option<AgyQuotaGroup>, now_ms: i64) -> UsageQuota {
        if self.is_claude_code() {
            return self.usage_quota(now_ms);
        }
        let windows = group
            .map(|group| self.agy_group_windows(group, now_ms))
            .unwrap_or_default();
        let mut remaining: Option<f64> = None;
        let mut reset_pending = false;
        for window in [windows.five_hour, windows.weekly].into_iter().flatten() {
            let Some(fraction) = window.effective_remaining_fraction() else {
                continue;
            };
            match window.reset_at {
                Some(reset) if reset.timestamp_millis() <= now_ms => {
                    reset_pending = true;
                    continue;
                }
                None if fraction != 1.0 || !window.reset_at_missing => continue,
                _ => {}
            }
            remaining = Some(remaining.map_or(fraction, |previous| previous.min(fraction)));
        }
        UsageQuota {
            remaining: remaining.unwrap_or(0.5),
            state: if reset_pending {
                UsageQuotaState::ResetPending
            } else if remaining.is_some() {
                UsageQuotaState::Observed
            } else {
                UsageQuotaState::Unknown
            },
        }
    }

    /// 判断任一反重力模型组是否等待刷新。@param now_ms 当前 UTC 毫秒。@return 到期状态。
    pub fn agy_has_reset_pending(&self, now_ms: i64) -> bool {
        self.is_antigravity()
            && [AgyQuotaGroup::Gemini, AgyQuotaGroup::ClaudeGpt]
                .into_iter()
                .any(|group| {
                    self.usage_quota_for_group(Some(group), now_ms).state
                        == UsageQuotaState::ResetPending
                })
    }

    /// 读取反重力共享额度最近一次成功观测的 UTC 毫秒值。
    pub fn agy_groups_observed_at_ms(&self) -> Option<i64> {
        self.is_antigravity()
            .then(|| {
                self.usage_data["platform_quota"]["groups"]["observed_at_ms"]
                    .as_i64()
                    .filter(|value| *value > 0)
            })
            .flatten()
    }

    /// 计算该账号当前周期的低频活跃刷新间隔（60 分钟基准 + 0～15 分钟确定性抖动，避免机械整点节拍）。
    pub fn agy_active_refresh_interval_ms(account_id: i64, observed_at_ms: i64) -> i64 {
        const BASE_MS: i64 = 60 * 60 * 1000;
        const JITTER_SPAN_MS: u64 = 15 * 60 * 1000;
        let mut z = (account_id as u64)
            .wrapping_mul(0x9E37_79B9_7F4A_7C15)
            ^ (observed_at_ms as u64).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^= z >> 31;
        BASE_MS + (z % JITTER_SPAN_MS) as i64
    }

    /// 判断反重力共享额度是否缺失或已达到 60～75 分钟低频活跃刷新窗口（不含真实消费门控）。
    /// @param now_ms 当前 UTC 毫秒。
    /// @return 达到低频活跃刷新时间窗时为真。
    pub fn agy_active_refresh_due(&self, now_ms: i64) -> bool {
        if !self.is_antigravity() {
            return false;
        }
        let Some(observed) = self.agy_groups_observed_at_ms() else {
            return true;
        };
        if observed > now_ms {
            return false;
        }
        now_ms.saturating_sub(observed) >= Self::agy_active_refresh_interval_ms(self.id, observed)
    }

    /// 读取同模型组仍有效的上游耗尽截止。
    /// @param group 请求所属组。
    /// @param now 当前 UTC 时刻。
    /// @return 同组耗尽窗口中最晚的重置时刻。
    pub fn agy_group_exhausted_until(
        &self,
        group: AgyQuotaGroup,
        now: DateTime<Utc>,
    ) -> Option<DateTime<Utc>> {
        let windows = self.agy_group_windows(group, now.timestamp_millis());
        [windows.five_hour, windows.weekly]
            .into_iter()
            .flatten()
            .filter(|window| window.effective_remaining_fraction() == Some(0.0))
            .filter_map(|window| window.reset_at.filter(|reset| *reset > now))
            .max()
    }

    /// 判断指定组的有效窗口是否达到已配置的用量控制线。
    /// @param group 请求所属的反重力模型组。
    /// @param now 当前 UTC 时刻。
    /// @return 任一窗口达线时为真。
    pub fn agy_group_usage_limit_reached(&self, group: AgyQuotaGroup, now: DateTime<Utc>) -> bool {
        let windows = self.agy_group_windows(group, now.timestamp_millis());
        [
            (windows.five_hour, self.five_hour_usage_limit_percent),
            (windows.weekly, self.seven_day_usage_limit_percent),
        ]
        .into_iter()
        .any(|(window, limit)| {
            (1..=100).contains(&limit)
                && window.is_some_and(|window| {
                    window.reset_at.is_some_and(|reset| reset > now)
                        && window
                            .effective_remaining_fraction()
                            .is_some_and(|fraction| {
                                (1.0 - fraction) * 100.0 + 1e-9 >= f64::from(limit)
                            })
                })
        })
    }

    /// 投影已观测的普通额度；过期窗口等待刷新，明确零用量允许缺少重置时间。
    /// @param now 当前 UTC 毫秒，用于判断旧周期是否结束。
    /// @return 剩余额度与观测状态；没有有效观测时剩余值保持中性。
    pub fn usage_quota(&self, now: i64) -> UsageQuota {
        let mut remaining: Option<f64> = None;
        let mut reset_pending = false;
        for name in ["five_hour", "seven_day"] {
            let Some(window) = self.usage_data.get(name) else {
                continue;
            };
            let Some(usage) = window
                .get("utilization")
                .and_then(Value::as_f64)
                .filter(|value| value.is_finite() && *value >= 0.0)
            else {
                continue;
            };
            match window.get("resets_at") {
                None | Some(Value::Null) if usage == 0.0 => {}
                Some(Value::String(value)) => {
                    let Ok(reset) = DateTime::parse_from_rfc3339(value) else {
                        continue;
                    };
                    if reset.timestamp_millis() <= now {
                        reset_pending = true;
                        continue;
                    }
                }
                _ => continue,
            }
            let value = 1.0 - (usage / 100.0).clamp(0.0, 1.0);
            remaining = Some(remaining.map_or(value, |previous| previous.min(value)));
        }
        UsageQuota {
            remaining: remaining.unwrap_or(0.5),
            state: if reset_pending {
                UsageQuotaState::ResetPending
            } else if remaining.is_some() {
                UsageQuotaState::Observed
            } else {
                UsageQuotaState::Unknown
            },
        }
    }

    pub fn is_schedulable(&self) -> bool {
        if !self.is_claude_code() || self.status != AccountStatus::Active {
            return false;
        }
        if let Some(reset) = self.rate_limit_reset_at {
            if Utc::now() < reset {
                return false;
            }
        }
        true
    }

    pub fn has_valid_oauth_access_token(&self, buffer_seconds: i64) -> bool {
        if self.auth_type != AccountAuthType::Oauth || self.access_token.is_empty() {
            return false;
        }
        self.expires_at
            .map(|expires_at| expires_at > Utc::now() + chrono::Duration::seconds(buffer_seconds))
            .unwrap_or(false)
    }
}

fn default_true() -> bool {
    true
}

/// 存储 20+ 维度的环境指纹数据。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CanonicalEnvData {
    pub platform: String,
    pub platform_raw: String,
    pub arch: String,
    pub node_version: String,
    pub terminal: String,
    pub package_managers: String,
    pub runtimes: String,
    #[serde(default = "default_true")]
    pub is_running_with_bun: bool,
    #[serde(default)]
    pub is_ci: bool,
    #[serde(default)]
    pub is_claubbit: bool,
    #[serde(default)]
    pub is_claude_code_remote: bool,
    #[serde(default)]
    pub is_local_agent_mode: bool,
    #[serde(default)]
    pub is_conductor: bool,
    #[serde(default)]
    pub is_github_action: bool,
    #[serde(default)]
    pub is_claude_code_action: bool,
    #[serde(default)]
    pub is_claude_ai_auth: bool,
    pub version: String,
    pub version_base: String,
    pub build_time: String,
    pub deployment_environment: String,
    pub vcs: String,
    #[serde(default)]
    pub linux_distro_id: String,
    #[serde(default)]
    pub linux_distro_version: String,
    #[serde(default)]
    pub linux_kernel: String,
}

impl Default for CanonicalEnvData {
    fn default() -> Self {
        Self {
            platform: String::new(),
            platform_raw: String::new(),
            arch: String::new(),
            node_version: String::new(),
            terminal: String::new(),
            package_managers: String::new(),
            runtimes: String::new(),
            is_running_with_bun: true,
            is_ci: false,
            is_claubbit: false,
            is_claude_code_remote: false,
            is_local_agent_mode: false,
            is_conductor: false,
            is_github_action: false,
            is_claude_code_action: false,
            is_claude_ai_auth: false,
            version: String::new(),
            version_base: String::new(),
            build_time: String::new(),
            deployment_environment: String::new(),
            vcs: String::new(),
            linux_distro_id: String::new(),
            linux_distro_version: String::new(),
            linux_kernel: String::new(),
        }
    }
}

/// 系统提示词中的环境改写数据。
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct CanonicalPromptEnvData {
    pub platform: String,
    pub shell: String,
    pub os_version: String,
    pub working_dir: String,
}

/// 硬件指纹配置。
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct CanonicalProcessData {
    pub constrained_memory: i64,
    pub rss_range: [i64; 2],
    pub heap_total_range: [i64; 2],
    pub heap_used_range: [i64; 2],
    #[serde(default)]
    pub external_range: [i64; 2],
    #[serde(default)]
    pub array_buffers_range: [i64; 2],
    #[serde(skip_serializing_if = "Option::is_none")]
    pub observation: Option<CliProcessObservation>,
}

/// v3 官方 CLI 的只读实测来源；空 RSS 明确表示尚未采到进程。
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CliProcessObservation {
    pub source: String,
    pub environment_id: String,
    pub cli_version: String,
    pub observed_at: f64,
    pub sampled_at: Option<f64>,
    pub sample_count: u64,
    pub rss_bytes: Option<i64>,
    pub rss_min_bytes: Option<i64>,
    pub rss_max_bytes: Option<i64>,
}

impl CanonicalProcessData {
    /// 验证实测数据的环境、版本、时间和值域，不为未知字段生成默认值。
    /// @param environment_id 当前固定环境。
    /// @param version 当前官方 CLI 版本。
    /// @return 实测来源及样本完整性均通过时返回 true。
    pub fn has_valid_cli_observation(&self, environment_id: &str, version: &str) -> bool {
        let Some(observed) = &self.observation else {
            return false;
        };
        let now = Utc::now().timestamp_millis() as f64 / 1000.0;
        if observed.source != "v3:procfs:cli"
            || observed.environment_id != environment_id
            || environment_id.len() != 32
            || !environment_id
                .bytes()
                .all(|byte| byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase())
            || observed.cli_version != version
            || !Regex::new(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9._-]+)?$")
                .unwrap()
                .is_match(version)
            || self.constrained_memory < 0
            || self.constrained_memory >= 1_i64 << 53
            || observed.sample_count >= 1_u64 << 53
            || !observed.observed_at.is_finite()
            || observed.observed_at <= 0.0
            || observed.observed_at > now + 60.0
        {
            return false;
        }
        match (
            observed.sampled_at,
            observed.rss_bytes,
            observed.rss_min_bytes,
            observed.rss_max_bytes,
        ) {
            (None, None, None, None) => observed.sample_count == 0,
            (Some(at), Some(rss), Some(min), Some(max)) => {
                observed.sample_count > 0
                    && at.is_finite()
                    && at > 0.0
                    && at <= observed.observed_at
                    && min > 0
                    && min <= rss
                    && rss <= max
                    && max < 1_i64 << 53
            }
            _ => false,
        }
    }
}

/// 内部服务用于更新原账号进程指标的独立载荷，不接受凭据或策略字段。
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CliProcessImport {
    pub device_id: String,
    pub email: String,
    pub account_uuid: String,
    pub environment_id: String,
    pub cli_version: String,
    pub canonical_process: CanonicalProcessData,
}
