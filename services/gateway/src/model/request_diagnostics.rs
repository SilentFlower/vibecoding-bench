use crate::service::native_contract::NativeSourceVersion;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use uuid::Uuid;

/// 请求入口冻结的内容记录级别；历史私有作业默认只保存摘要。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum RequestLogMode {
    #[default]
    Info,
    Debug,
}

impl RequestLogMode {
    /// 返回管理设置使用的稳定字符串。
    /// @return info 或 debug。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Info => "info",
            Self::Debug => "debug",
        }
    }

    /// 解析管理端字符串，未知值由调用边界明确处理。
    /// @param value 设置中的原始字符串。
    /// @return 已知模式或 None。
    pub fn parse(value: &str) -> Option<Self> {
        match value {
            "info" => Some(Self::Info),
            "debug" => Some(Self::Debug),
            _ => None,
        }
    }
}

/// 一次已鉴权 messages 请求的诊断摘要；不包含请求或响应正文。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RequestDiagnostic {
    /// 入口冻结的跨平台事实，旧记录保持未知。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub context: Option<DiagnosticContext>,
    /// 发送前本地拒绝的原因与入站采集归属；不增加上游尝试数。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub native_rejection: Option<NativeRejection>,
    /// 本次实际模式；旧记录保持未知。
    #[serde(default)]
    pub log_mode: Option<RequestLogMode>,
    pub request_id: String,
    /// 客户端入站、映射前的完整会话；历史记录保持未知。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub original_session_id: Option<String>,
    /// 缺少客户端会话时用于选号的匿名派生键。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub derived_session_id: Option<String>,
    pub started_at: String,
    pub finished_at: Option<String>,
    pub status_code: Option<u16>,
    pub account_id: Option<i64>,
    /// 管理查询时读取的当前资料；记录入口保持为空，邮箱不进入持久摘要。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub account_name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub account_email: Option<String>,
    pub response_request_id: Option<String>,
    pub outcome: String,
    pub error_stage: Option<String>,
    pub attempt_count: u32,
    /// 管理列表投影的末次尝试；记录入口保持为空。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_attempt: Option<Box<AttemptDiagnostic>>,
}

/// 本地拒绝的受控摘要，正文存于独立的私有采集文件。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct NativeRejection {
    pub reason: Option<String>,
    pub capture_id: String,
    pub capture_status: String,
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

/// 受信任 sender 从原生组装快照提取的白名单观察；不包含业务正文或凭据。
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct NativeRequestObservation {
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
    pub(crate) fn is_valid(&self) -> bool {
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

/// 仅在网关与 sender 之间传递的原生观察头，消费后移除。
pub(crate) const NATIVE_OBSERVATION_HEADER: &str = "x-v3-native-observation";

impl DiagnosticParameters {
    /// 从请求中提取可用于诊断和延迟分组的既有白名单参数。
    /// @param body 已解析的请求，不保留正文或任意扩展字段。
    /// @return 缺失或非法字段保持未知的参数摘要。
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

/// 只保留安全模型标识，不能把请求正文或凭据片段带入诊断和统计键。
/// @param value 外部模型值。
/// @return 符合既有白名单时的模型名。
pub(crate) fn safe_model(value: &str) -> Option<String> {
    (value.len() <= 128
        && value.starts_with("claude-")
        && !value.contains("sk-ant-")
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"-_.".contains(&byte)))
    .then(|| value.to_owned())
}

/// 同一账号内可关联的会话和线程摘要，所有身份均为散列。
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct DiagnosticSessions {
    pub real_session_hash: Option<String>,
    pub upstream_session_hash: Option<String>,
    pub mapping_action: Option<String>,
    pub previous_message_hash: Option<String>,
}

/// 响应实际出现的各类 token；未观察到的值不伪装为零。
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct DiagnosticTokens {
    pub input_tokens: Option<u64>,
    pub output_tokens: Option<u64>,
    pub cache_read_tokens: Option<u64>,
    pub cache_write_tokens: Option<u64>,
    pub cache_write_5m_tokens: Option<u64>,
    pub cache_write_1h_tokens: Option<u64>,
}

impl From<[Option<u64>; 6]> for DiagnosticTokens {
    /// 将共享观察器的六类累计值转换为具名查询字段。
    /// @param values 输入、输出、缓存读、缓存写及两种缓存写 TTL 明细。
    /// @return 保留未知值的 token 摘要。
    fn from(values: [Option<u64>; 6]) -> Self {
        let [
            input_tokens,
            output_tokens,
            cache_read_tokens,
            cache_write_tokens,
            cache_write_5m_tokens,
            cache_write_1h_tokens,
        ] = values;
        Self {
            input_tokens,
            output_tokens,
            cache_read_tokens,
            cache_write_tokens,
            cache_write_5m_tokens,
            cache_write_1h_tokens,
        }
    }
}

/// 实际发送时已核验的节点与环境定位；沿原诊断 JSON 保存。
/// @param node_key 原节点稳定身份，本机为 local。
/// @param environment_id 原账号环境。
/// @param generation 原发送器实际代次。
/// @param assignment_revision 远程分配版本，本机为空。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ExecutionLocation {
    pub node_key: String,
    pub environment_id: String,
    pub generation: u64,
    pub assignment_revision: Option<u64>,
}

/// 一次真实发送尝试，包括重试和未完整返回的流。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AttemptDiagnostic {
    /// 本次真实提交及源事件的跨平台事实。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub context: Option<DiagnosticContext>,
    /// 历史缺失保持未知，不能按账号当前归属回填。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub execution_location: Option<ExecutionLocation>,
    /// 历史缺失表示未观测，不能使用当前运行时状态补写。
    #[serde(default)]
    pub runtime: Option<NativeRuntimeObservation>,
    /// 与根请求同次冻结的模式；历史缺失保持未知。
    #[serde(default)]
    pub log_mode: Option<RequestLogMode>,
    /// 私有正文采集状态；旧记录为空。
    #[serde(default)]
    pub capture_status: Option<String>,
    pub attempt_id: String,
    pub request_id: String,
    pub ordinal: u32,
    pub account_id: i64,
    /// 各次尝试独立关联当前账号资料，兼容旧持久 JSON 缺字段。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub account_name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub account_email: Option<String>,
    pub profile_version: String,
    pub profile_selection: String,
    pub parameters: DiagnosticParameters,
    pub sessions: DiagnosticSessions,
    pub started_at: String,
    pub finished_at: Option<String>,
    /// 历史字段保留响应头耗时语义，不作为首输出延迟回填。
    pub ttft_ms: Option<u64>,
    /// 首次有效内容被观察到的耗时；旧记录和未观察到内容时为空。
    #[serde(default)]
    pub first_output_ms: Option<u64>,
    pub duration_ms: Option<u64>,
    pub status_code: Option<u16>,
    pub upstream_request_id: Option<String>,
    pub response_model: Option<String>,
    pub response_message_hash: Option<String>,
    pub stop_reason: Option<String>,
    pub tokens: DiagnosticTokens,
    pub partial: bool,
    pub outcome: String,
    pub error_stage: Option<String>,
    pub error_type: Option<String>,
    pub retry_reason: Option<String>,
}

/// 管理员列表查询；原始时间在入口规范化为 UTC 毫秒。
#[derive(Debug, Clone, Default, Deserialize)]
pub struct DiagnosticQuery {
    pub platform: Option<String>,
    pub entry_protocol: Option<String>,
    pub kernel_version: Option<String>,
    pub requested_model: Option<String>,
    pub actual_model: Option<String>,
    pub page: Option<u32>,
    pub page_size: Option<u32>,
    pub account_id: Option<i64>,
    pub correlation_id: Option<String>,
    pub outcome: Option<String>,
    pub since: Option<String>,
    pub until: Option<String>,
}

/// 已取得同轮模型响应的 V2 正文来源。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TuiBodySource {
    InteractiveCli,
    AccountSender,
}

impl TuiBodySource {
    /// 识别私有协议的已知正文来源。@param value 发送器回执值。@return 匹配的来源。
    pub(crate) fn from_wire(value: &str) -> Option<Self> {
        match value {
            "interactive_cli" => Some(Self::InteractiveCli),
            "account_sender" => Some(Self::AccountSender),
            _ => None,
        }
    }

    /// 返回私有响应头所用的值。@return 对应的协议字符串。
    pub(crate) fn as_str(self) -> &'static str {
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
    pub(crate) fn from_wire(value: &str) -> Option<Self> {
        match value {
            "new_session" => Some(Self::NewSession),
            "live_process" => Some(Self::LiveProcess),
            "disk_resume" => Some(Self::DiskResume),
            "external_import" => Some(Self::ExternalImport),
            _ => None,
        }
    }

    /// 返回私有响应头所用的值。@return 对应的协议字符串。
    pub(crate) fn as_str(self) -> &'static str {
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
    pub(crate) fn from_wire(value: &str) -> Option<Self> {
        match value {
            "system" => Some(Self::System),
            "user_reminder" => Some(Self::UserReminder),
            _ => None,
        }
    }

    /// 返回私有响应头所用的值。@return 对应的协议字符串。
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            Self::System => "system",
            Self::UserReminder => "user_reminder",
        }
    }
}

/// Claude 公共设置对本次请求采取的处理动作。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DiagnosticPreprocessingAction {
    LocalPolicy,
    Passthrough,
}

/// 入站设置判定的白名单摘要，实际模型响应沿发送尝试记录。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DiagnosticPreprocessing {
    pub policy: String,
    pub action: DiagnosticPreprocessingAction,
}

/// 已认证的 AGY V2 阶段耗时，从本次发送尝试开始计时。
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct AgyTuiTiming {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub worker_acquired_ms: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub prompt_write_ms: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tool_results_delivered_ms: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub public_output_ms: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub late_output_ms: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub recovery_attempts: Option<u8>,
}

/// 原生作业在清理前取得的同次诊断。耗时从原生作业开始计量。
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
pub struct AgyTuiDiagnostic {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub prompt_written_ms: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pty_output_after_write_ms: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pty_pending_input_bytes: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cli_process_state: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cli_input_ms: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub native_model_step_ms: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub native_output_ms: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error_code: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub provider_http_status: Option<u16>,
    /// 本轮原厂 CLI 日志中触发失败的原始错误记录（按 8192 字节截断，供管理员直接排查）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cli_error_log: Option<String>,
    /// 原厂错误日志中附带的完整账号验证链接（如 Google VALIDATION_REQUIRED）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub validation_url: Option<String>,
    /// 本轮实际应答进程启动时的自动压缩阈值，空串表示原厂默认；旧内核未报告时缺省。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub auto_compact_override: Option<String>,
    /// 本轮因阈值变化关闭旧热进程并以 `--resume` 接续时为真。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub compact_restart: Option<bool>,
    /// 原生工具批次比较时使用了元数据剥离或默认字段补齐。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub native_tool_arguments_aligned: Option<bool>,
    /// 写前卡死或异常发生时所处的固定前置阶段枚举。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pre_write_stage: Option<String>,
    /// 写前各前置就绪阶段到达毫秒数（从原作业开始计量）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ready_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mcp_listed_ms: Option<u64>,
    /// 新启动带工具进程完成登录后实验标志刷新的到达毫秒数。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub experiments_ready_ms: Option<u64>,
    /// 登录后实验标志刷新等待达到 8 秒上限后放行时为真。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub experiments_wait_timeout: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub history_seed_ms: Option<u64>,
    /// 同一尝试已写入原生历史时记录的导入原因。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub history_seed_reason: Option<String>,
    /// 本次新观测到的最近已完成压缩步骤，区别于启动阈值变化。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub checkpoint_step: Option<u64>,
    /// 已核对的对话副本恢复来源，独立于上游缓存读取量。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub checkpoint_resume: Option<String>,
    /// 原工具作业完成停放时的触发条件。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_park_reason: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub seed_ready_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub seed_mcp_listed_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub images_attached_ms: Option<u64>,
    /// 最近一次附件停滞时的目标数量。零表示等待清空上一轮。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub attachment_expected: Option<u64>,
    /// 停滞时编辑区实际显示的数量。画面不完整时缺省。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub attachment_observed: Option<u64>,
    /// 离席摘要/建议辅助轮命中主会话只读影子克隆时的对齐模式（`exact` 或 `tail`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub shadow_fork: Option<String>,
    /// 主会话 SQLite 检查点只读备份到影子目录完成的毫秒数。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub shadow_clone_ms: Option<u64>,
    /// 影子克隆遇并发写入或读盘异常回退冷灌时的受控原因（`db_changed` 或 `clone_error`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub shadow_fork_fallback: Option<String>,
    /// 本轮超 10KB 工具回包是否经 TUI `send-immediately` 无损插队送达。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_output_steered: Option<bool>,
    /// 本轮经 TUI `send-immediately` 插队送出的分片条数。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_steer_chunks: Option<u64>,
    /// 写前全部或部分回退普通 MCP 通道的受控原因（`budget_exceeded`、`unnormalizable`、`chunks_rejected`、`ready_timeout` 或 `paste_timeout`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_steer_fallback: Option<String>,
}

/// AGY 工具续轮切入 `tui_history_fork` 时的受控脱敏诊断，仅记录触发子因、位置与字节数元数据，严禁包含任何正文或工具实参。
#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq, Eq)]
#[serde(default)]
pub struct HistoryForkDiagnostic {
    /// 触发历史分叉的固定受控子因。
    pub trigger: String,
    /// `edited_history` 或运行期分叉时的受控差异类别（如 `prefix_tool_result`、`prefix_text`、`receipt_key_only`）。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub mismatch_kind: Option<String>,
    /// 原热轮前缀长度（Messages 为扁平化比较项数，Gemini 为轮次数）。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub old_prefix_len: Option<usize>,
    /// 本次入站前缀长度。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub new_prefix_len: Option<usize>,
    /// 首个差异项的 0 基下标。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub first_diff_index: Option<usize>,
    /// 首个差异项所属角色（`user` 或 `model`）。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub first_diff_role: Option<String>,
    /// 首个文本差异是否命中 `<system-reminder>` 等系统提醒块。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub first_diff_is_reminder: Option<bool>,
    /// 首个差异项原序列化字节长度。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub old_len_bytes: Option<usize>,
    /// 首个差异项新序列化字节长度。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub new_len_bytes: Option<usize>,
}

impl HistoryForkDiagnostic {
    /// 构造仅包含受控触发子因的简要分叉诊断。
    /// @param trigger 受控触发子因枚举值。@return 结构化诊断对象。
    pub fn simple(trigger: impl Into<String>) -> Self {
        Self {
            trigger: trigger.into(),
            ..Self::default()
        }
    }

    /// 构造包含触发子因与受控差异类别的分叉诊断。
    /// @param trigger 受控触发子因。@param mismatch_kind 受控差异类别或拒绝码。@return 结构化诊断对象。
    pub fn with_kind(trigger: impl Into<String>, mismatch_kind: impl Into<String>) -> Self {
        Self {
            trigger: trigger.into(),
            mismatch_kind: Some(mismatch_kind.into()),
            ..Self::default()
        }
    }
}

/// 跨平台入口、执行身份及源事实；不保存正文、凭据或任意原生事件。
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct DiagnosticContext {
    pub platform: Option<String>,
    pub entry_protocol: Option<String>,
    /// 只记录 AGY 会话标识的固定来源，不写入额外头值。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub agy_session_source: Option<String>,
    pub requested_model: Option<String>,
    /// 公共前置处理识别出的设置及其动作。历史记录或未命中保持缺省。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub preprocessing: Option<DiagnosticPreprocessing>,
    pub kernel: Option<String>,
    pub kernel_version: Option<String>,
    pub source_sha256: Option<String>,
    /// 发送器核验的实际 AGY 执行协议。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub agy_protocol_version: Option<u8>,
    /// 原厂执行体固定时，单轮实际运行的 AGY 交互适配摘要。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub agy_adapter_revision: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub agy_tui_timing: Option<AgyTuiTiming>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub agy_tui_diagnostic: Option<AgyTuiDiagnostic>,
    pub submitted_model: Option<String>,
    pub response_model_version: Option<String>,
    pub credential_generation: Option<i64>,
    pub environment_id: Option<String>,
    pub environment_generation: Option<u64>,
    pub worker_id: Option<String>,
    pub worker_generation: Option<String>,
    pub conversation_id: Option<String>,
    pub trajectory_id: Option<String>,
    pub native_model_calls: Option<u64>,
    /// V2 私有预留的关联 ID，准备失败时也可以存在。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tui_reservation_id: Option<String>,
    /// V2 首次工具历史分流时由私有准备通道确认的固定原因。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tui_tool_history_change_detail: Option<String>,
    /// 仅在同一 V2 尝试收到模型响应时记录的正文来源。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tui_body_source: Option<TuiBodySource>,
    /// 私有发送器确认本次尝试收到模型响应，HTTP 拒绝也可提供此证据。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tui_model_response_received: Option<bool>,
    /// 同一次 V2 尝试实际使用的已确认会话来源。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tui_session_origin: Option<TuiSessionOrigin>,
    /// 实际模型正文中已核对的普通顶层业务指令落点。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tui_instruction_location: Option<TuiInstructionLocation>,
    /// 该 V2 请求经私有发送器确认的模型响应数，可低于实际投递数。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tui_confirmed_model_responses: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub input_rejection_reason: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub input_rejection_field: Option<String>,
    /// AGY TUI 已核对原轮有效输出、同版完成及作业收口，且模型未报告停止原因。旧记录无此字段。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tui_completed_without_stop: Option<bool>,
    pub control_state: Option<String>,
    pub control_observed_at: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub control_error_code: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub control_recovery: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub observed_control_http_status: Option<u16>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub control_error_detail: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub native_receive_ended: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub native_source_terminal: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_continuation_mode: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_continuation_path: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_continuation_reason: Option<String>,
    /// 切入 `tui_history_fork` 时的受控脱敏触发子因与首差异位置/长度元数据。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub history_fork_detail: Option<HistoryForkDiagnostic>,
    pub usage: Option<GeminiDiagnosticUsage>,
    pub system_prompt_policy: Option<SystemPromptDiagnostic>,
    pub tool_turn: Option<ToolTurnDiagnostic>,
    /// 读取原工具续轮响应时关联的 HTTP 根，历史记录默认缺省。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub replay_of_request_id: Option<String>,
    /// 已进入发送边界的原尝试 ID。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub replay_of_attempt_id: Option<String>,
    /// 重读时观察到的回填提交状态。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub replay_submission_state: Option<String>,
    pub response_headers_source: Option<String>,
}

/// Gemini用量来源，计数不转换为价格，原字段受有界白名单保护。
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct GeminiDiagnosticUsage {
    pub source: String,
    pub usage_metadata: Value,
    pub total_tokens: Option<u64>,
    pub thoughts_tokens: Option<u64>,
    pub complete: bool,
}

/// 反重力账号在两个滚动窗口内已记录的网关用量。
#[derive(Debug, Clone, Default, Serialize)]
pub struct AgyRequestUsage {
    pub five_hour: AgyUsageWindow,
    pub seven_day: AgyUsageWindow,
}

/// 请求按 HTTP 根去重，总 Token 采用实际尝试的上游读数。
#[derive(Debug, Clone, Default, Serialize)]
pub struct AgyUsageWindow {
    pub requests: u64,
    pub tokens: Option<u64>,
    pub partial_requests: u64,
}

/// 本次冻结策略与内核处理回执，正文保持在受控内容视图。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SystemPromptDiagnostic {
    pub enabled: bool,
    pub rule_version: String,
    pub rule_sha256: Option<String>,
    pub source: Option<String>,
    pub changed: Option<bool>,
    pub replaced_codepoints: Option<u64>,
    pub system_codepoints: Option<u64>,
    /// 准入时的账号选择。旧记录缺省。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub client_extensions_configured: Option<bool>,
    /// 仅在扩展模式实际生效时记录网关是否组装了消息级提醒。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub client_extensions_present: Option<bool>,
    /// 仅在 V2 监督器确认登记稳定分片时记录，旧版回执保持未知。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub client_extension_checkpoint: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub progress_prompt: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub progress_prompt_applied: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub subagent_prompt: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub subagent_prompt_applied: Option<String>,
}

/// 原生工具最近观测及跨HTTP前驱；与HTTP完成状态独立。
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct ToolTurnDiagnostic {
    pub continuation_of_request_id: Option<String>,
    pub previous_attempt_id: Option<String>,
    pub state: String,
    pub observed_at: String,
    pub call_hashes: Vec<String>,
}

/// 单个请求及按提交顺序排列的尝试。
#[derive(Debug, Serialize)]
pub struct DiagnosticDetail {
    pub request: RequestDiagnostic,
    pub attempts: Vec<AttemptDiagnostic>,
}

/// 进程级采集失败计数，避免把缺失日志误认为没有请求。
#[derive(Debug, Default, Serialize)]
pub struct DiagnosticHealth {
    pub dropped_records: u64,
    pub write_failures: u64,
    pub observation_failures: u64,
}

/// 快捷结果筛选计数，不以当前页推算总量。
#[derive(Debug, Default, Serialize)]
pub struct DiagnosticCounts {
    pub all: i64,
    pub errors: i64,
    pub processing: i64,
}

/// 管理员分页结果与采集健康状态。
#[derive(Debug, Serialize)]
pub struct DiagnosticPage {
    pub items: Vec<RequestDiagnostic>,
    pub total: i64,
    pub page: u32,
    pub page_size: u32,
    pub health: DiagnosticHealth,
    /// 保持账号、时间与关联条件的全量结果分类计数。
    pub counts: DiagnosticCounts,
}

/// 核对 Claude API 的标准请求 ID。@param value 响应标识。@return 是否符合已有公开格式。
pub(crate) fn is_anthropic_request_id(value: &str) -> bool {
    value.len() <= 128
        && value
            .strip_prefix("req_")
            .is_some_and(|rest| !rest.is_empty() && rest.bytes().all(|b| b.is_ascii_alphanumeric()))
}

/// 规范化响应关联 ID，非标准头值只保存散列。
/// @param value 外部响应标识或管理员筛选条件。
/// @return 可持久化、可反查的受控标识。
pub(crate) fn normalize_correlation_id(value: &str) -> String {
    if let Ok(uuid) = Uuid::parse_str(value) {
        return uuid.to_string();
    }
    if is_anthropic_request_id(value) {
        return value.to_owned();
    }
    if value
        .strip_prefix("sha256:")
        .is_some_and(|rest| rest.len() == 64 && rest.bytes().all(|b| b.is_ascii_hexdigit()))
    {
        return value.to_ascii_lowercase();
    }
    format!("sha256:{}", hex::encode(Sha256::digest(value.as_bytes())))
}
