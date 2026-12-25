use sqlx::AnyPool;
use sqlx::Row;
use std::collections::{HashMap, HashSet};

use crate::error::AppError;
use crate::service::access_policy::{
    DEFAULT_ALLOWED_CLAUDE_CODE_VERSIONS, DEFAULT_ALLOWED_USER_AGENTS,
    DEFAULT_BLOCKED_CLAUDE_CODE_VERSIONS,
};
use crate::service::native_contract::{
    DEFAULT_TUI_V2_PRESSURE_RECLAIM_SECS, TUI_V2_PRESSURE_RECLAIM_SETTING, parse_tui_pressure_reclaim_secs,
};
use crate::service::version_profile::{
    ClaudeCodeProfile, ClaudeCodeProfileSelectionMode, DEFAULT_CLAUDE_CODE_PROFILE_SELECTION_MODE,
    DEFAULT_CLAUDE_CODE_VERSION_PROFILE,
};

/// 自动会话策略封禁默认开启。
pub const DEFAULT_SESSION_POLICY_BLOCK_ENABLED: &str = "true";
/// 默认封禁 1440 分钟，即 24 小时。
pub const DEFAULT_SESSION_POLICY_BLOCK_DURATION_MINUTES: &str = "1440";

/// 允许 `messages[].role=system` 的默认模型列表。
pub const DEFAULT_ALLOW_SYSTEM_ROLE_MODELS: &str =
    "claude-opus-5-5,claude-opus-5,claude-fable-5,claude-fable-5-1,claude-opus-4-8";
/// 默认允许的 Claude Code / Claude CLI 版本范围。
pub const DEFAULT_ALLOWED_CLAUDE_CODE_VERSIONS_SETTING: &str = DEFAULT_ALLOWED_CLAUDE_CODE_VERSIONS;
/// 默认禁止的 Claude Code / Claude CLI 版本范围。
pub const DEFAULT_BLOCKED_CLAUDE_CODE_VERSIONS_SETTING: &str = DEFAULT_BLOCKED_CLAUDE_CODE_VERSIONS;
/// 默认 Claude Code 版本画像 key。
pub const DEFAULT_CLAUDE_CODE_VERSION_PROFILE_SETTING: &str = DEFAULT_CLAUDE_CODE_VERSION_PROFILE;
/// 默认画像选择方式，旧数据库只补缺失设置，不覆盖管理员显式值。
pub const DEFAULT_CLAUDE_CODE_PROFILE_SELECTION_MODE_SETTING: &str =
    DEFAULT_CLAUDE_CODE_PROFILE_SELECTION_MODE;
/// 默认允许的非 Claude Code 客户端 User-Agent。
pub const DEFAULT_ALLOWED_USER_AGENTS_SETTING: &str = DEFAULT_ALLOWED_USER_AGENTS;
/// Claude Code 上下文风险控制默认仅观测,不改写请求体。
pub const DEFAULT_CLAUDE_CODE_CONTEXT_SANITIZER_MODE: &str = "report_only";

/// 系统提示词 `Shell:` 行是否默认真值透传。默认关闭(仍改写为账号预设)。
pub const DEFAULT_PASSTHROUGH_SHELL: &str = "false";
/// 系统提示词 `OS Version:` 行是否默认真值透传。默认关闭(仍改写为账号预设)。
pub const DEFAULT_PASSTHROUGH_OS_VERSION: &str = "false";
/// 系统提示词 `Working directory:` 行是否默认真值透传。默认开启:
/// 工作目录改写会直接误导模型对真实 cwd 的判断,故默认透传真实路径。
pub const DEFAULT_PASSTHROUGH_WORKING_DIR: &str = "true";
/// Anthropic ephemeral cache_control TTL 改写默认关闭,保持旧请求体行为。
pub const DEFAULT_CACHE_CONTROL_TTL_REWRITE: &str = "off";
/// 主会话及兼容入口沿用的缓存时长设置。
pub const CACHE_CONTROL_TTL_REWRITE_KEY: &str = "cache_control_ttl_rewrite";
/// V2 原生子代理独立保存的缓存时长设置。
pub const SUBAGENT_CACHE_CONTROL_TTL_REWRITE_KEY: &str = "subagent_cache_control_ttl_rewrite";
/// Claude Code messages 缓存断点稳定化默认关闭,保持旧请求体行为。
pub const DEFAULT_MESSAGE_CACHE_CONTROL_REWRITE: &str = "off";
/// 首次接入原生消息缓存策略的一次性标记，仅供存储内部使用。
const NATIVE_MESSAGE_CACHE_MIGRATION_KEY: &str = "_internal_native_message_cache_v1";
/// 首次向后台状态分类模型白名单补齐 5.6/5.2 系列模型的一次性标记，仅供存储内部使用。
const CLI_BG_STATUS_CLASSIFIER_MODELS_V2_MIGRATION_KEY: &str =
    "_internal_cli_bg_status_classifier_models_v2";
/// 历史冻结基线中的后台状态分类器默认模型列表，用于将未自定义库平滑升级到新默认顺序。
const LEGACY_DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODELS: &str = "claude-fable-5,claude-fable-5-1,claude-opus-5,claude-opus-5-5,claude-opus-4-8,claude-opus-4-7,claude-sonnet-5";
/// 本次一次性补齐到后台状态分类器白名单的新一代模型 ID。
const CLI_BG_STATUS_CLASSIFIER_NEW_MODELS_V2: &[&str] = &[
    "claude-fable-5-2",
    "claude-opus-5-6",
    "claude-sonnet-5-6",
];
/// API mimicry `/v1/messages` 顶层字段顺序指纹对齐默认开启,用于贴近 2.1.195 抓包。
pub const DEFAULT_MESSAGE_BODY_ORDER_FINGERPRINT_ENABLED: &str = "true";
/// Messages 固定 56 个根级附带字段的清理默认开启。
pub const DEFAULT_MESSAGE_TOP_FIELD_FILTER_ENABLED: &str = "true";
/// Fable 周用量明确耗尽时,粘性会话默认允许切换到其他可用账号。
pub const DEFAULT_FABLE_STICKY_QUOTA_FALLBACK_ENABLED: &str = "true";
/// Fable 周用量全局控制线默认保留一半额度。
pub const DEFAULT_FABLE_WEEKLY_USAGE_LIMIT_PERCENT: &str = "50";
/// 代理 HTTP 客户端连接池默认开启,用于复用同一代理下的底层连接。
pub const DEFAULT_PROXY_CLIENT_POOL_ENABLED: &str = "true";
/// 标题/`Warmup` 预热请求本地拦截默认关闭,避免升级后改变请求行为。
pub const DEFAULT_INTERCEPT_WARMUP_TITLE_ENABLED: &str = "false";
/// Suggestion Mode 请求本地拦截默认关闭,由管理员显式开启。
pub const DEFAULT_INTERCEPT_WARMUP_SUGGESTION_ENABLED: &str = "false";
/// Away Summary（离席回看摘要）请求本地拦截默认关闭，由管理员显式开启。
pub const DEFAULT_INTERCEPT_WARMUP_AWAY_SUMMARY_ENABLED: &str = "false";
/// Claude Code Haiku `max_tokens=1` 探测请求本地拦截默认关闭,由管理员显式开启。
pub const DEFAULT_INTERCEPT_WARMUP_HAIKU_PROBE_ENABLED: &str = "false";
/// Auto Mode classifier Stage 1 默认转发上游,避免升级后改变安全判定行为。
pub const DEFAULT_INTERCEPT_AUTO_MODE_CLASSIFIER_STAGE1_MODE: &str = "passthrough";
/// Auto Mode classifier Stage 2 默认转发上游,避免升级后改变安全判定行为。
pub const DEFAULT_INTERCEPT_AUTO_MODE_CLASSIFIER_STAGE2_MODE: &str = "passthrough";
/// Auto Mode 集成式 safeguard_results 缺失兜底默认关闭（透传上游），由管理员显式开启。
pub const DEFAULT_INTERCEPT_AUTO_MODE_SAFEGUARD_MODE: &str = "passthrough";
/// Claude Code 后台状态分类请求默认真实转发,仅绕过会改变正文指纹的通用改写。
pub const DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODE: &str = "passthrough";
/// Claude Code 后台状态分类请求允许本地模拟的默认模型列表。
pub const DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODELS: &str = "claude-fable-5,claude-fable-5-1,claude-fable-5-2,claude-opus-5,claude-opus-5-5,claude-opus-5-6,claude-opus-4-8,claude-opus-4-7,claude-sonnet-5,claude-sonnet-5-6";
/// Claude Code 后台状态分类请求默认不补齐 billing/CCH 与身份块。
pub const DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_IDENTITY_INJECTION_ENABLED: &str = "false";
/// `thinking.type=disabled` 自动改写默认关闭,避免升级后改变请求体语义。
pub const DEFAULT_REWRITE_DISABLED_THINKING_ENABLED: &str = "false";
/// 默认只匹配线上已确认报错的 Fable 5,避免影响 Opus 4.8 / 4.7 的正常请求。
pub const DEFAULT_REWRITE_DISABLED_THINKING_MODELS: &str = "claude-fable-5";
/// assistant prefill 本地拦截默认关闭,避免升级后改变请求行为。
pub const DEFAULT_INTERCEPT_ASSISTANT_PREFILL_ENABLED: &str = "false";
/// 默认只覆盖当前事故相关模型,管理员可在设置页追加。
pub const DEFAULT_INTERCEPT_ASSISTANT_PREFILL_MODELS: &str =
    "claude-fable-5,claude-opus-5,claude-opus-4-8,claude-opus-4-7";
/// 管理员禁用的客户端工具名设置键，逗号或换行分隔，留空表示不过滤。
pub const BLOCKED_CLIENT_TOOLS_KEY: &str = "blocked_client_tools";
/// 默认过滤客户端带来的 claude.ai 发布与设计同步工具；它们只服务 Claude 官方页面，
/// 定义体积大且包含面向 Claude 的自动发布指令，经网关转给模型没有用处。
pub const DEFAULT_BLOCKED_CLIENT_TOOLS: &str =
    "Artifact,ArtifactComments,ArtifactData,ArtifactCheck,DesignSync";
/// 429 请求观测日志默认关闭,避免默认记录用户请求内容。
pub const DEFAULT_LOG_429_REQUEST_ENABLED: &str = "false";
/// 请求诊断默认只保存摘要，完整内容由管理员显式开启。
pub const DEFAULT_REQUEST_DIAGNOSTICS_LOG_MODE: &str = "info";
/// 本地拒绝的 Debug 入站默认保留限长预览。
pub const DEFAULT_REQUEST_DIAGNOSTICS_REJECTED_BODY: &str = "preview";
/// 非流式 `/v1/messages` 请求观测日志默认关闭,避免默认记录用户请求内容。
pub const DEFAULT_LOG_NON_STREAM_REQUEST_ENABLED: &str = "false";
/// 非流式单消息探针缓存默认关闭,避免升级后改变上游请求行为。
pub const DEFAULT_NON_STREAM_PROBE_CACHE_ENABLED: &str = "false";
/// 429 请求观测日志默认请求体字符上限。
pub const DEFAULT_LOG_429_REQUEST_BODY_LIMIT: &str = "8192";
/// 流式 SSE keep-alive 默认关闭,避免升级后改变下游流字节。
pub const DEFAULT_STREAM_KEEPALIVE_ENABLED: &str = "false";
/// 流式 SSE keep-alive 默认间隔秒数,需小于 Claude Code watchdog。
pub const DEFAULT_STREAM_KEEPALIVE_INTERVAL_SECS: &str = "45";
/// 上游流静默超时默认保持历史 120 秒行为。
pub const DEFAULT_STREAM_UPSTREAM_IDLE_TIMEOUT_SECS: &str = "120";
/// 原生账号额外空闲进程默认保留120秒，映像缓存独立保留。
pub const DEFAULT_NATIVE_IDLE_TIMEOUT_SECS: &str = "120";
/// 历史基线测试的 bootstrap 默认值，当前由迁移 17 清除。
#[cfg(test)]
pub const DEFAULT_BOOTSTRAP_ADDITIONAL_MODEL_OPTIONS: &str = r#"[{"model":"claude-fable-5-1[1m]","name":"Fable","description":"Most capable for your hardest and longest-running tasks","disabled_reason":null}]"#;
/// 有效上游 Session 首次 Hello 代理探测默认关闭，保持升级前转发行为。
pub const DEFAULT_SESSION_HELLO_PROBE_ENABLED: &str = "false";
/// 有效上游 Session 首次 Hello 代理探测严格模式默认关闭，失败时继续业务请求。
pub const DEFAULT_SESSION_HELLO_PROBE_STRICT: &str = "false";
/// 有效上游 Session 首次 Hello 代理探测默认总超时秒数。
pub const DEFAULT_SESSION_HELLO_PROBE_TIMEOUT_SECS: &str = "5";
/// 有效上游 Session 首次 Hello 成功状态默认滑动空闲 TTL 秒数。
pub const DEFAULT_SESSION_HELLO_PROBE_SUCCESS_TTL_SECS: &str = "3600";
/// 有效上游 Session 首次 Hello 失败状态默认固定冷却秒数。
pub const DEFAULT_SESSION_HELLO_PROBE_FAILURE_COOLDOWN_SECS: &str = "300";

/// 判断设置键是否属于存储内部一次性迁移标记。
/// @param key 设置键名。
/// @return 属于内部标记时返回 `true`，对外读隐藏且禁止管理接口写入。
fn is_internal_migration_key(key: &str) -> bool {
    matches!(
        key,
        NATIVE_MESSAGE_CACHE_MIGRATION_KEY | CLI_BG_STATUS_CLASSIFIER_MODELS_V2_MIGRATION_KEY
    )
}

/// 将 5.6/5.2 新模型一次性合并进已有后台状态分类器白名单。
/// @param existing 数据库中已有设置原值。
/// @return 需写回的新值；显式空列表或已包含全部新模型时返回 `None` 保持原样。
fn merge_cli_bg_status_classifier_models_v2(existing: &str) -> Option<String> {
    let trimmed = existing.trim();
    if trimmed == LEGACY_DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODELS {
        return Some(DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODELS.to_string());
    }
    let mut items = Vec::new();
    let mut seen = HashSet::new();
    // 与运行时 parse_system_role_model_list / intercept.rs 保持一致：仅按逗号分隔且大小写精确去重。
    for raw in trimmed.split(',') {
        let model = raw.trim();
        if model.is_empty() {
            continue;
        }
        if seen.insert(model.to_string()) {
            items.push(model.to_string());
        }
    }
    // 空列表表示管理员显式关闭所有模型匹配，绝不能在升级时自动重填。
    if items.is_empty() {
        return None;
    }
    let mut changed = false;
    for model in CLI_BG_STATUS_CLASSIFIER_NEW_MODELS_V2 {
        if seen.insert((*model).to_string()) {
            items.push((*model).to_string());
            changed = true;
        }
    }
    changed.then(|| items.join(","))
}

/// 规范 Messages 根字段清理的存量设置，使展示与运行时使用相同默认值。
/// @param raw 已存储的字符串；缺键时由调用方传入默认常量。
/// @return 合法 true/false 原值；历史非法值回退默认 true。
pub(crate) fn normalize_message_top_field_filter_enabled(raw: &str) -> &'static str {
    match raw {
        "true" => "true",
        "false" => "false",
        _ => DEFAULT_MESSAGE_TOP_FIELD_FILTER_ENABLED,
    }
}

/// v3 新会话默认使用智能排序。
pub const DEFAULT_V3_SCHEDULING_MODE: &str = "smart";
/// 所有本地准入阶段共用的默认等待秒数。
pub const DEFAULT_V3_ADMISSION_WAIT_SECONDS: &str = "120";
/// 智能负载权重默认值。
pub const DEFAULT_V3_SMART_WEIGHT_LOAD: &str = "1";
/// 智能额度权重默认值。
pub const DEFAULT_V3_SMART_WEIGHT_QUOTA: &str = "0.8";
/// 智能健康权重默认值。
pub const DEFAULT_V3_SMART_WEIGHT_HEALTH: &str = "1";
/// 智能首输出延迟权重默认值。
pub const DEFAULT_V3_SMART_WEIGHT_LATENCY: &str = "0.5";
/// 默认关闭重置偏好，保持已有账号排序。
pub const DEFAULT_V3_SMART_WEIGHT_RESET: &str = "0";
/// 默认关闭独立排队偏好，保留原负载排序。
pub const DEFAULT_V3_SMART_WEIGHT_QUEUE: &str = "0";
/// 开启重置偏好后，两个普通窗口默认等权。
pub const DEFAULT_V3_SMART_RESET_WINDOW_WEIGHT: &str = "1";
/// 已退役的旧评分设置，读取、保存与启动补齐共用该集合。
pub const OBSOLETE_SCHEDULING_KEYS: &[&str] = &[
    "v3_scheduling_mode",
    "score_weight_7d",
    "score_weight_5h",
    "score_weight_concurrency",
];
/// 迁移、设置展示与解析共用的 v3 默认值。
pub const V3_SCHEDULING_DEFAULTS: &[(&str, &str)] = &[
    (
        "v3_admission_wait_seconds",
        DEFAULT_V3_ADMISSION_WAIT_SECONDS,
    ),
    ("v3_smart_weight_load", DEFAULT_V3_SMART_WEIGHT_LOAD),
    ("v3_smart_weight_quota", DEFAULT_V3_SMART_WEIGHT_QUOTA),
    ("v3_smart_weight_health", DEFAULT_V3_SMART_WEIGHT_HEALTH),
    ("v3_smart_weight_latency", DEFAULT_V3_SMART_WEIGHT_LATENCY),
    ("v3_smart_weight_reset", DEFAULT_V3_SMART_WEIGHT_RESET),
    ("v3_smart_weight_queue", DEFAULT_V3_SMART_WEIGHT_QUEUE),
    (
        "v3_smart_reset_weight_5h",
        DEFAULT_V3_SMART_RESET_WINDOW_WEIGHT,
    ),
    (
        "v3_smart_reset_weight_7d",
        DEFAULT_V3_SMART_RESET_WINDOW_WEIGHT,
    ),
];

/// 全局设置存储，key-value 结构。
pub struct SettingsStore {
    pool: AnyPool,
    driver: String,
}

impl SettingsStore {
    /// 构造默认 SQLite 方言的设置存储。
    ///
    /// @param pool SQLx 连接池。
    /// @return 设置存储实例。
    pub fn new(pool: AnyPool) -> Self {
        Self::new_with_driver(pool, "sqlite".into())
    }

    /// 构造指定数据库方言的设置存储。
    ///
    /// @param pool SQLx 连接池。
    /// @param driver 数据库驱动名，支持 `sqlite` 和 `postgres`。
    /// @return 设置存储实例。
    pub fn new_with_driver(pool: AnyPool, driver: String) -> Self {
        Self { pool, driver }
    }

    /// 复用管理数据库连接池。@return 克隆的连接池句柄。
    pub fn database_pool(&self) -> AnyPool {
        self.pool.clone()
    }

    /// 为历史数据库补齐原生空闲默认值，保留管理员保存的配置。
    /// @return 默认值已存在或成功补齐；写入失败返回数据库错误。
    pub async fn ensure_native_idle_timeout(&self) -> Result<(), AppError> {
        sqlx::query(
            "INSERT INTO settings (key, value) VALUES ($1, $2) ON CONFLICT (key) DO NOTHING",
        )
        .bind("native_idle_timeout_secs")
        .bind(DEFAULT_NATIVE_IDLE_TIMEOUT_SECS)
        .execute(&self.pool)
        .await
        .map_err(|error| AppError::Internal(format!("补齐原生空闲配置失败: {}", error)))?;
        Ok(())
    }

    /// 首次启动时承接旧全局 TTL，已有子代理设置保持独立。
    /// @return 补齐成功，或返回设置存储错误。
    pub async fn ensure_subagent_cache_ttl(&self) -> Result<(), AppError> {
        sqlx::query(
            "INSERT INTO settings (key, value) VALUES ($1, COALESCE((SELECT value FROM settings WHERE key=$2), $3)) \
             ON CONFLICT (key) DO NOTHING",
        )
        .bind(SUBAGENT_CACHE_CONTROL_TTL_REWRITE_KEY)
        .bind(CACHE_CONTROL_TTL_REWRITE_KEY)
        .bind(DEFAULT_CACHE_CONTROL_TTL_REWRITE)
        .execute(&self.pool)
        .await?;
        Ok(())
    }

    /// 首次升级时为后台状态分类模型白名单补齐新一代 5.6/5.2 模型，保留管理员自定义与显式空列表。
    /// @return 标记与补齐在同一事务内成功，或返回数据库错误。
    pub async fn ensure_cli_bg_status_classifier_models_defaults(&self) -> Result<(), AppError> {
        let mut transaction = self.pool.begin().await?;
        // 唯一键竞争与事务共同保证多进程或蓝绿切流只补齐一次，管理员后续手动删除不会被重启覆盖。
        let inserted = sqlx::query(
            "INSERT INTO settings (key, value) VALUES ($1, $2) ON CONFLICT (key) DO NOTHING",
        )
        .bind(CLI_BG_STATUS_CLASSIFIER_MODELS_V2_MIGRATION_KEY)
        .bind("1")
        .execute(&mut *transaction)
        .await?;
        if inserted.rows_affected() == 1 {
            let existing: Option<String> =
                sqlx::query_scalar("SELECT value FROM settings WHERE key=$1")
                    .bind("intercept_cli_bg_status_classifier_models")
                    .fetch_optional(&mut *transaction)
                    .await?;
            let next_value = match existing {
                None => Some(DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODELS.to_string()),
                Some(raw) => merge_cli_bg_status_classifier_models_v2(&raw),
            };
            if let Some(value) = next_value {
                sqlx::query(
                    "INSERT INTO settings (key, value) VALUES ($1, $2) ON CONFLICT (key) DO UPDATE SET value=excluded.value",
                )
                .bind("intercept_cli_bg_status_classifier_models")
                .bind(value)
                .execute(&mut *transaction)
                .await?;
            }
        }
        transaction.commit().await?;
        Ok(())
    }

    /// 首次接入时恢复原生缓存布局，后续保留管理员主动开启的策略。
    /// @return 标记与重置在同一事务内成功，或返回数据库错误。
    pub async fn ensure_native_message_cache_defaults(&self) -> Result<(), AppError> {
        let mut transaction = self.pool.begin().await?;
        // 唯一键竞争与事务共同保证多进程启动只重置一次，失败可整体重试。
        let inserted = sqlx::query(
            "INSERT INTO settings (key, value) VALUES ($1, $2) ON CONFLICT (key) DO NOTHING",
        )
        .bind(NATIVE_MESSAGE_CACHE_MIGRATION_KEY)
        .bind("1")
        .execute(&mut *transaction)
        .await?;
        if inserted.rows_affected() == 1 {
            sqlx::query(
                "INSERT INTO settings (key, value) VALUES ($1, $2) ON CONFLICT (key) DO UPDATE SET value=excluded.value",
            )
            .bind("message_cache_control_rewrite")
            .bind(DEFAULT_MESSAGE_CACHE_CONTROL_REWRITE)
            .execute(&mut *transaction)
            .await?;
        }
        transaction.commit().await?;
        Ok(())
    }

    /// 为历史数据库补齐调度配置，已保存的管理员值保持原状。
    /// @return 同一事务内补齐成功或数据库错误。
    pub async fn ensure_scheduling_defaults(&self) -> Result<(), AppError> {
        let mut transaction = self.pool.begin().await?;
        for (key, value) in V3_SCHEDULING_DEFAULTS {
            sqlx::query(
                "INSERT INTO settings (key, value) VALUES ($1, $2) ON CONFLICT (key) DO NOTHING",
            )
            .bind(*key)
            .bind(*value)
            .execute(&mut *transaction)
            .await?;
        }
        for key in OBSOLETE_SCHEDULING_KEYS {
            sqlx::query("DELETE FROM settings WHERE key=$1")
                .bind(*key)
                .execute(&mut *transaction)
                .await?;
        }
        transaction.commit().await?;
        Ok(())
    }

    /// 读取所有设置项。
    pub async fn get_all(&self) -> Result<HashMap<String, String>, AppError> {
        let rows = sqlx::query("SELECT key, value FROM settings")
            .fetch_all(&self.pool)
            .await
            .map_err(|e| AppError::Internal(format!("query settings: {}", e)))?;

        let mut map = HashMap::new();
        for row in rows {
            let key: String = row.try_get("key").unwrap_or_default();
            let value: String = row.try_get("value").unwrap_or_default();
            if is_internal_migration_key(&key) {
                continue;
            }
            map.insert(key, value);
        }
        Ok(map)
    }

    /// 读取单个设置项。
    ///
    /// @param key 设置项 key。
    /// @param default_value key 不存在时返回的默认值。
    /// @return 设置项字符串值。
    pub async fn get_value(&self, key: &str, default_value: &str) -> Result<String, AppError> {
        let row = sqlx::query("SELECT value FROM settings WHERE key=$1")
            .bind(key)
            .fetch_optional(&self.pool)
            .await
            .map_err(|e| AppError::Internal(format!("query setting '{}': {}", key, e)))?;

        Ok(row
            .and_then(|r| r.try_get::<String, _>("value").ok())
            .unwrap_or_else(|| default_value.to_string()))
    }

    /// 取得下一次 V2 准备的回收阈值。@return 持久秒数或缺省值。
    pub(crate) async fn tui_pressure_reclaim_secs(&self) -> Result<u64, AppError> {
        let value = self.get_value(TUI_V2_PRESSURE_RECLAIM_SETTING, "").await?;
        Ok(parse_tui_pressure_reclaim_secs(&value).unwrap_or(DEFAULT_TUI_V2_PRESSURE_RECLAIM_SECS))
    }

    /// 以同一事务批量更新设置。
    ///
    /// @param items 已验证的设置字符串。
    /// @return 全部提交成功返回 Ok，失败时整体回滚。
    pub async fn upsert_many(&self, items: &HashMap<String, String>) -> Result<(), AppError> {
        self.upsert_many_with_profile(items, None).await
    }

    /// 以事务方式应用 Claude Code 版本画像设置。
    ///
    /// 该操作会把所有账号的 canonical env 版本字段同步到目标画像，并强制覆盖
    /// `allowed_claude_code_versions`。账号 env 与 settings 在同一事务中提交，避免热路径
    /// 看到部分切换后的画像组合。
    ///
    /// @param profile 目标版本画像。
    /// @return 应用成功返回 `Ok(())`，数据库失败时返回业务错误。
    pub async fn apply_claude_code_profile(
        &self,
        profile: &'static ClaudeCodeProfile,
    ) -> Result<(), AppError> {
        let items = HashMap::from([
            ("claude_code_version_profile".into(), profile.key.into()),
            (
                "allowed_claude_code_versions".into(),
                profile.access_policy.allowed_claude_code_versions.into(),
            ),
        ]);
        self.upsert_many_with_profile(&items, Some(profile)).await
    }

    /// 原子保存设置和管理员主动选择画像时的账号软件环境。
    ///
    /// 客户端模式保存显式准入范围；账号模式沿用目标画像范围。仅同步四项软件身份，
    /// 设备、凭据、容量及未知环境字段均保留，任一设置写入失败会回滚整个事务。
    ///
    /// @param items 本次已验证的设置值。
    /// @param profile 管理员主动选择的画像；None 表示仅保存设置。
    /// @return 提交成功返回 Ok，失败返回业务错误。
    pub async fn upsert_many_with_profile(
        &self,
        items: &HashMap<String, String>,
        profile: Option<&'static ClaudeCodeProfile>,
    ) -> Result<(), AppError> {
        if items.keys().any(|key| is_internal_migration_key(key)) {
            return Err(AppError::BadRequest("内部迁移标记由系统维护".into()));
        }
        let mut items = items.clone();
        let mut tx = self
            .pool
            .begin()
            .await
            .map_err(|e| AppError::Internal(format!("begin settings transaction: {}", e)))?;
        if let Some(profile) = profile {
            let identity = &profile.identity;
            let account_sql = if self.driver == "postgres" {
                r#"
            UPDATE accounts
            SET canonical_env = jsonb_set(
                    jsonb_set(
                        jsonb_set(
                            jsonb_set(canonical_env, '{version}', to_jsonb($1::text), true),
                            '{version_base}', to_jsonb($2::text), true
                        ),
                        '{build_time}', to_jsonb($3::text), true
                    ),
                    '{node_version}', to_jsonb($4::text), true
                ),
                updated_at=NOW()
            "#
            } else {
                r#"
            UPDATE accounts
            SET canonical_env = json_set(
                CASE
                    WHEN json_valid(canonical_env) THEN canonical_env
                    ELSE '{}'
                END,
                '$.version', $1,
                '$.version_base', $2,
                '$.build_time', $3,
                '$.node_version', $4
            ),
            updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')
            "#
            };

            sqlx::query(account_sql)
                .bind(identity.version)
                .bind(identity.version_base)
                .bind(identity.build_time)
                .bind(identity.stainless_runtime_version)
                .execute(&mut *tx)
                .await
                .map_err(|e| AppError::Internal(format!("update account profile: {}", e)))?;
            let mode = match items.get("claude_code_profile_selection_mode") {
                Some(value) => value.clone(),
                None => sqlx::query_scalar::<_, String>("SELECT value FROM settings WHERE key=$1")
                    .bind("claude_code_profile_selection_mode")
                    .fetch_optional(&mut *tx)
                    .await
                    .map_err(|e| AppError::Internal(format!("query selection mode: {}", e)))?
                    .unwrap_or_else(|| DEFAULT_CLAUDE_CODE_PROFILE_SELECTION_MODE_SETTING.into()),
            };
            if ClaudeCodeProfileSelectionMode::parse(&mode)
                .unwrap_or(ClaudeCodeProfileSelectionMode::ClientVersion)
                == ClaudeCodeProfileSelectionMode::Account
            {
                items.insert(
                    "allowed_claude_code_versions".into(),
                    profile.access_policy.allowed_claude_code_versions.into(),
                );
            }
            // 客户端模式只切换回退画像时保留存量准入，不把 293 范围缩回 280。
            items.insert("claude_code_version_profile".into(), profile.key.into());
        }
        for (key, value) in &items {
            sqlx::query("INSERT INTO settings (key, value) VALUES ($1, $2) ON CONFLICT (key) DO UPDATE SET value=excluded.value")
                .bind(key).bind(value).execute(&mut *tx).await
                .map_err(|e| AppError::Internal(format!("upsert setting '{}': {}", key, e)))?;
        }
        tx.commit()
            .await
            .map_err(|e| AppError::Internal(format!("commit settings transaction: {}", e)))
    }
}

#[cfg(test)]
mod tests {
    use super::{
        CLI_BG_STATUS_CLASSIFIER_MODELS_V2_MIGRATION_KEY, DEFAULT_ALLOW_SYSTEM_ROLE_MODELS,
        DEFAULT_BLOCKED_CLAUDE_CODE_VERSIONS_SETTING, DEFAULT_CLAUDE_CODE_CONTEXT_SANITIZER_MODE,
        DEFAULT_CLAUDE_CODE_VERSION_PROFILE_SETTING,
        DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODELS,
        DEFAULT_INTERCEPT_WARMUP_AWAY_SUMMARY_ENABLED,
        DEFAULT_MESSAGE_BODY_ORDER_FINGERPRINT_ENABLED, SettingsStore,
    };
    use sqlx::AnyPool;
    use std::collections::HashMap;

    async fn make_store() -> SettingsStore {
        sqlx::any::install_default_drivers();
        let tmp = std::env::temp_dir().join(format!("ccgw_settings_{}.db", rand::random::<u64>()));
        let dsn = format!("sqlite:{}?mode=rwc", tmp.display());
        let pool = AnyPool::connect(&dsn).await.expect("pool");
        crate::store::db::migrate(&pool, "sqlite")
            .await
            .expect("migrate");
        SettingsStore::new(pool)
    }

    async fn make_store_with_pool() -> (SettingsStore, AnyPool) {
        sqlx::any::install_default_drivers();
        let tmp = std::env::temp_dir().join(format!("ccgw_settings_{}.db", rand::random::<u64>()));
        let dsn = format!("sqlite:{}?mode=rwc", tmp.display());
        let pool = AnyPool::connect(&dsn).await.expect("pool");
        crate::store::db::migrate(&pool, "sqlite")
            .await
            .expect("migrate");
        (SettingsStore::new(pool.clone()), pool)
    }

    #[tokio::test]
    async fn get_value_keeps_empty_string_as_configured_value() {
        let store = make_store().await;
        let mut items = std::collections::HashMap::new();
        items.insert("allow_system_role_models".to_string(), String::new());

        store.upsert_many(&items).await.expect("upsert");

        let value = store
            .get_value("allow_system_role_models", DEFAULT_ALLOW_SYSTEM_ROLE_MODELS)
            .await
            .expect("get value");
        assert_eq!(value, "");
    }

    #[tokio::test]
    async fn get_value_returns_default_for_missing_key() {
        let store = make_store().await;

        let value = store
            .get_value("missing_key", DEFAULT_ALLOW_SYSTEM_ROLE_MODELS)
            .await
            .expect("get value");
        assert_eq!(value, DEFAULT_ALLOW_SYSTEM_ROLE_MODELS);
    }

    #[tokio::test]
    async fn default_profile_setting_is_current_profile_key() {
        let store = make_store().await;

        let value = store
            .get_value(
                "claude_code_version_profile",
                DEFAULT_CLAUDE_CODE_VERSION_PROFILE_SETTING,
            )
            .await
            .expect("get value");

        assert_eq!(value, DEFAULT_CLAUDE_CODE_VERSION_PROFILE_SETTING);
    }

    #[tokio::test]
    async fn default_claude_code_context_sanitizer_mode_is_report_only() {
        let store = make_store().await;

        let value = store
            .get_value(
                "claude_code_context_sanitizer_mode",
                DEFAULT_CLAUDE_CODE_CONTEXT_SANITIZER_MODE,
            )
            .await
            .expect("get value");

        assert_eq!(value, DEFAULT_CLAUDE_CODE_CONTEXT_SANITIZER_MODE);
    }

    #[tokio::test]
    async fn apply_profile_updates_accounts_and_allowed_versions() {
        let (settings_store, pool) = make_store_with_pool().await;
        sqlx::query(
            r#"INSERT INTO accounts (
                email, token, device_id, canonical_env, canonical_prompt_env, canonical_process
            ) VALUES ($1, $2, $3, $4, $5, $6)"#,
        )
        .bind("user@example.com")
        .bind("token")
        .bind("device-1")
        .bind(r#"{"version":"2.1.185","custom":"keep"}"#)
        .bind("{}")
        .bind("{}")
        .execute(&pool)
        .await
        .expect("insert account");

        let mut custom = std::collections::HashMap::new();
        custom.insert(
            "allowed_user_agents".to_string(),
            "custom-agent".to_string(),
        );
        custom.insert(
            "blocked_claude_code_versions".to_string(),
            "2.1.187".to_string(),
        );
        settings_store
            .upsert_many(&custom)
            .await
            .expect("upsert custom");

        let profile = crate::service::version_profile::profile_for_key("2.1.173").unwrap();
        settings_store
            .apply_claude_code_profile(profile)
            .await
            .expect("apply profile");

        let settings = settings_store.get_all().await.expect("settings");
        assert_eq!(
            settings.get("claude_code_version_profile").unwrap(),
            "2.1.173"
        );
        assert_eq!(
            settings.get("allowed_claude_code_versions").unwrap(),
            "2.1.89-2.1.173"
        );
        assert_eq!(settings.get("allowed_user_agents").unwrap(), "custom-agent");
        assert_eq!(
            settings.get("blocked_claude_code_versions").unwrap(),
            "2.1.187"
        );

        let raw: String = sqlx::query_scalar("SELECT canonical_env FROM accounts WHERE email=$1")
            .bind("user@example.com")
            .fetch_one(&pool)
            .await
            .expect("canonical_env");
        let env: serde_json::Value = serde_json::from_str(&raw).expect("env json");
        assert_eq!(env["version"], "2.1.173");
        assert_eq!(env["version_base"], "2.1.173");
        assert_eq!(env["build_time"], "2026-06-11T01:23:13Z");
        assert_eq!(
            env["node_version"],
            crate::service::version_profile::profile_for_key("2.1.173")
                .unwrap()
                .identity
                .stainless_runtime_version
        );
        assert_eq!(env["custom"], "keep");
    }

    #[tokio::test]
    async fn default_blocked_versions_setting_is_empty() {
        let store = make_store().await;

        let value = store
            .get_value(
                "blocked_claude_code_versions",
                DEFAULT_BLOCKED_CLAUDE_CODE_VERSIONS_SETTING,
            )
            .await
            .expect("get value");

        assert_eq!(value, DEFAULT_BLOCKED_CLAUDE_CODE_VERSIONS_SETTING);
    }

    #[tokio::test]
    async fn default_message_body_order_fingerprint_setting_is_enabled() {
        let store = make_store().await;

        let value = store
            .get_value(
                "message_body_order_fingerprint_enabled",
                DEFAULT_MESSAGE_BODY_ORDER_FINGERPRINT_ENABLED,
            )
            .await
            .expect("get value");

        assert_eq!(value, DEFAULT_MESSAGE_BODY_ORDER_FINGERPRINT_ENABLED);
    }

    /// 核对离席摘要拦截开关默认关闭，且支持持久化更新与读回。@return 无。
    #[tokio::test]
    async fn away_summary_intercept_setting_defaults_false_and_roundtrips() {
        let store = make_store().await;

        let initial = store
            .get_value(
                "intercept_warmup_away_summary_enabled",
                DEFAULT_INTERCEPT_WARMUP_AWAY_SUMMARY_ENABLED,
            )
            .await
            .expect("读取离席摘要默认开关失败");
        assert_eq!(initial, "false");

        store
            .upsert_many(&HashMap::from([(
                "intercept_warmup_away_summary_enabled".into(),
                "true".into(),
            )]))
            .await
            .expect("更新离席摘要开关失败");
        let updated = store
            .get_value(
                "intercept_warmup_away_summary_enabled",
                DEFAULT_INTERCEPT_WARMUP_AWAY_SUMMARY_ENABLED,
            )
            .await
            .expect("读回离席摘要开关失败");
        assert_eq!(updated, "true");
    }

    /// 核对后台状态分类器模型一次性补齐覆盖默认库、自定义库、显式空列表、幂等性与内部键隐藏。@return 无。
    #[tokio::test]
    async fn ensure_cli_bg_status_classifier_models_merges_once_and_respects_admin_changes() {
        // 1. 冻结基线默认值升级为新默认集合，且内部迁移键对外不可见、不可写。
        let store = make_store().await;
        store
            .ensure_cli_bg_status_classifier_models_defaults()
            .await
            .expect("首次补齐后台状态分类模型失败");
        let all = store.get_all().await.expect("读取设置失败");
        assert_eq!(
            all.get("intercept_cli_bg_status_classifier_models")
                .map(String::as_str),
            Some(DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODELS)
        );
        assert!(!all.contains_key(CLI_BG_STATUS_CLASSIFIER_MODELS_V2_MIGRATION_KEY));
        assert!(
            store
                .upsert_many(&HashMap::from([(
                    CLI_BG_STATUS_CLASSIFIER_MODELS_V2_MIGRATION_KEY.into(),
                    "0".into(),
                )]))
                .await
                .is_err()
        );

        // 管理员后续主动删减后再次执行补齐，不得被重启覆盖。
        store
            .upsert_many(&HashMap::from([(
                "intercept_cli_bg_status_classifier_models".into(),
                "claude-opus-5-5".into(),
            )]))
            .await
            .expect("管理员保存自定义模型列表失败");
        store
            .ensure_cli_bg_status_classifier_models_defaults()
            .await
            .expect("二次幂等补齐失败");
        assert_eq!(
            store
                .get_value(
                    "intercept_cli_bg_status_classifier_models",
                    DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODELS
                )
                .await
                .unwrap(),
            "claude-opus-5-5"
        );

        // 2. 存量已自定义列表（含大写项与已存在的标准小写项）：按运行时精确匹配语义去重并补齐缺失标准 ID。
        let custom_store = make_store().await;
        custom_store
            .upsert_many(&HashMap::from([(
                "intercept_cli_bg_status_classifier_models".into(),
                "claude-fable-5,claude-opus-5-5,claude-sonnet-5-5,claude-haiku-5-5,CLAUDE-OPUS-5-6,claude-sonnet-5-6"
                    .into(),
            )]))
            .await
            .unwrap();
        custom_store
            .ensure_cli_bg_status_classifier_models_defaults()
            .await
            .unwrap();
        assert_eq!(
            custom_store
                .get_value("intercept_cli_bg_status_classifier_models", "")
                .await
                .unwrap(),
            "claude-fable-5,claude-opus-5-5,claude-sonnet-5-5,claude-haiku-5-5,CLAUDE-OPUS-5-6,claude-sonnet-5-6,claude-fable-5-2,claude-opus-5-6"
        );

        // 3. 管理员显式清空列表（关闭全部模型匹配）：升级时必须保持空串不回填。
        let empty_store = make_store().await;
        empty_store
            .upsert_many(&HashMap::from([(
                "intercept_cli_bg_status_classifier_models".into(),
                "".into(),
            )]))
            .await
            .unwrap();
        empty_store
            .ensure_cli_bg_status_classifier_models_defaults()
            .await
            .unwrap();
        assert_eq!(
            empty_store
                .get_value("intercept_cli_bg_status_classifier_models", "fallback")
                .await
                .unwrap(),
            ""
        );

        // 4. 缺键场景（例如历史极旧库未写入该 key）：补齐完整新默认列表。
        let (missing_store, pool) = make_store_with_pool().await;
        sqlx::query("DELETE FROM settings WHERE key=$1")
            .bind("intercept_cli_bg_status_classifier_models")
            .execute(&pool)
            .await
            .unwrap();
        missing_store
            .ensure_cli_bg_status_classifier_models_defaults()
            .await
            .unwrap();
        assert_eq!(
            missing_store
                .get_value("intercept_cli_bg_status_classifier_models", "")
                .await
                .unwrap(),
            DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODELS
        );
    }
}
