//! GatewayService 配置结构、解析默认值与热重载实现。

use super::*;

impl GatewayService {

    /// 保存成功后使下一次准备读取新阈值。@return 设置已读回或读取失败。
    pub async fn reload_tui_pressure_reclaim_secs(&self) -> Result<(), AppError> {
        let mut current = self.tui_pressure_reclaim_secs.write().await;
        *current = self.settings_store.tui_pressure_reclaim_secs().await?;
        Ok(())
    }
    /// 补齐历史默认值并热更新原生账号的空闲回收配置。
    /// @return 后续后台巡检采用新值，持久化或读取失败返回错误。
    pub async fn reload_native_idle_timeout(&self) -> Result<(), AppError> {
        self.settings_store.ensure_native_idle_timeout().await?;
        let raw = self
            .settings_store
            .get_value("native_idle_timeout_secs", DEFAULT_NATIVE_IDLE_TIMEOUT_SECS)
            .await?;
        let seconds = raw
            .parse::<u64>()
            .ok()
            .and_then(|value| validate_idle_timeout(value).ok())
            .unwrap_or_else(|| {
                DEFAULT_NATIVE_IDLE_TIMEOUT_SECS
                    .parse()
                    .expect("默认空闲秒数合法")
            });
        self.native_prewarmer.set_idle_timeout(seconds);
        Ok(())
    }

    /// 重新载入会话封禁配置。
    /// @return 已验证配置的刷新结果。
    pub async fn reload_session_policy_block_config(&self) -> Result<(), AppError> {
        self.session_policy_block_svc
            .reload(&self.settings_store)
            .await
    }

    /// 从全局设置刷新允许 `messages[].role=system` 的模型白名单。
    ///
    /// @return 刷新成功返回 `Ok(())`,读取 settings 失败时返回业务错误。
    pub async fn reload_system_role_models(&self) -> Result<(), AppError> {
        let raw_allowed = self
            .settings_store
            .get_value("allow_system_role_models", DEFAULT_ALLOW_SYSTEM_ROLE_MODELS)
            .await?;
        let allowed_models = parse_system_role_model_list(&raw_allowed);
        *self.system_role_models.write().await = allowed_models;
        Ok(())
    }

    /// 从同一个已提交的设置快照刷新主会话和子代理 TTL。
    ///
    /// 缓存到内存，避免每次 `/v1/messages` 转发都查询 settings 表。
    ///
    /// @return 刷新成功返回 `Ok(())`,读取 settings 或解析枚举失败时返回业务错误。
    pub async fn reload_cache_control_ttl_rewrite(&self) -> Result<(), AppError> {
        let mut current = self.cache_control_ttls.write().await;
        let settings = self.settings_store.get_all().await?;
        let parse = |key| {
            let raw = settings
                .get(key)
                .map_or(DEFAULT_CACHE_CONTROL_TTL_REWRITE, String::as_str);
            CacheControlTtlRewrite::parse_setting(key, raw)
        };
        *current = CacheControlTtls {
            main: parse(CACHE_CONTROL_TTL_REWRITE_KEY)?,
            subagent: parse(SUBAGENT_CACHE_CONTROL_TTL_REWRITE_KEY)?,
        };
        Ok(())
    }

    /// 从全局设置刷新 Claude Code messages 缓存断点改写模式。
    ///
    /// 与 TTL 改写一样缓存到内存,避免每次 `/v1/messages` 转发都查询 settings 表。
    ///
    /// @return 刷新成功返回 `Ok(())`,读取 settings 或解析枚举失败时返回业务错误。
    pub async fn reload_message_cache_control_rewrite(&self) -> Result<(), AppError> {
        let raw = self
            .settings_store
            .get_value(
                "message_cache_control_rewrite",
                DEFAULT_MESSAGE_CACHE_CONTROL_REWRITE,
            )
            .await?;
        *self.message_cache_control_rewrite.write().await =
            MessageCacheControlRewrite::parse_setting(&raw)
                .unwrap_or(MessageCacheControlRewrite::Off);
        Ok(())
    }

    /// 从全局设置刷新 Fable sticky 配额切换开关。
    ///
    /// 配置缓存到内存,避免 `/v1/messages` 热路径每次查询 settings 表。
    ///
    /// @return 刷新成功返回 `Ok(())`,读取 settings 失败时返回业务错误。
    pub async fn reload_fable_sticky_quota_fallback_enabled(&self) -> Result<(), AppError> {
        let raw = self
            .settings_store
            .get_value(
                "fable_sticky_quota_fallback_enabled",
                DEFAULT_FABLE_STICKY_QUOTA_FALLBACK_ENABLED,
            )
            .await?;
        *self.fable_sticky_quota_fallback_enabled.write().await = parse_setting_flag(&raw);
        Ok(())
    }

    /// 从全局设置刷新 Fable 周用量百分比上限。
    ///
    /// 非法存量值回退到默认值,避免旧数据库脏配置让 `/v1/messages` 热路径失败。
    ///
    /// @return 刷新成功返回 `Ok(())`,读取 settings 失败时返回业务错误。
    pub async fn reload_fable_weekly_usage_limit_percent(&self) -> Result<(), AppError> {
        let raw = self
            .settings_store
            .get_value(
                "fable_weekly_usage_limit_percent",
                DEFAULT_FABLE_WEEKLY_USAGE_LIMIT_PERCENT,
            )
            .await?;
        *self.fable_weekly_usage_limit_percent.write().await =
            parse_fable_weekly_usage_limit_percent(&raw);
        Ok(())
    }

    /// 从全局设置刷新预热与 Auto Mode classifier 本地处理配置。
    ///
    /// 配置缓存到内存,让 `/v1/messages` 热路径只读 `RwLock`,不在每次请求时查库。
    ///
    /// @return 刷新成功返回 `Ok(())`,读取 settings 失败时返回业务错误。
    pub async fn reload_warmup_intercept_config(&self) -> Result<(), AppError> {
        let title = self
            .settings_store
            .get_value(
                "intercept_warmup_title_enabled",
                DEFAULT_INTERCEPT_WARMUP_TITLE_ENABLED,
            )
            .await?;
        let suggestion = self
            .settings_store
            .get_value(
                "intercept_warmup_suggestion_enabled",
                DEFAULT_INTERCEPT_WARMUP_SUGGESTION_ENABLED,
            )
            .await?;
        let away_summary = self
            .settings_store
            .get_value(
                "intercept_warmup_away_summary_enabled",
                DEFAULT_INTERCEPT_WARMUP_AWAY_SUMMARY_ENABLED,
            )
            .await?;
        let haiku_probe = self
            .settings_store
            .get_value(
                "intercept_warmup_haiku_probe_enabled",
                DEFAULT_INTERCEPT_WARMUP_HAIKU_PROBE_ENABLED,
            )
            .await?;
        let auto_mode_classifier_stage1_mode = self
            .settings_store
            .get_value(
                "intercept_auto_mode_classifier_stage1_mode",
                DEFAULT_INTERCEPT_AUTO_MODE_CLASSIFIER_STAGE1_MODE,
            )
            .await?;
        let auto_mode_classifier_stage2_mode = self
            .settings_store
            .get_value(
                "intercept_auto_mode_classifier_stage2_mode",
                DEFAULT_INTERCEPT_AUTO_MODE_CLASSIFIER_STAGE2_MODE,
            )
            .await?;
        let auto_mode_safeguard_mode = self
            .settings_store
            .get_value(
                "intercept_auto_mode_safeguard_mode",
                DEFAULT_INTERCEPT_AUTO_MODE_SAFEGUARD_MODE,
            )
            .await?;
        *self.warmup_intercept_config.write().await = WarmupInterceptConfig {
            title_enabled: parse_setting_flag(&title),
            suggestion_enabled: parse_setting_flag(&suggestion),
            away_summary_enabled: parse_setting_flag(&away_summary),
            haiku_probe_enabled: parse_setting_flag(&haiku_probe),
            auto_mode_classifier_stage1_mode: AutoModeClassifierMode::parse(
                &auto_mode_classifier_stage1_mode,
            )?,
            auto_mode_classifier_stage2_mode: AutoModeClassifierMode::parse(
                &auto_mode_classifier_stage2_mode,
            )?,
            auto_mode_safeguard_mode: AutoModeSafeguardMode::parse(&auto_mode_safeguard_mode)?,
        };
        Ok(())
    }

    /// 从全局设置刷新 Claude Code 后台状态分类请求处理配置。
    ///
    /// 处理模式和模型列表以同一快照写入内存,命中请求时不查询数据库。
    ///
    /// @return 刷新成功返回 `Ok(())`,读取 settings 或解析模式失败时返回业务错误。
    pub async fn reload_cli_bg_status_classifier_config(&self) -> Result<(), AppError> {
        let mode = self
            .settings_store
            .get_value(
                "intercept_cli_bg_status_classifier_mode",
                DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODE,
            )
            .await?;
        let models = self
            .settings_store
            .get_value(
                "intercept_cli_bg_status_classifier_models",
                DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODELS,
            )
            .await?;
        *self.cli_bg_status_classifier_config.write().await = CliBgStatusClassifierConfig {
            mode: CliBgStatusClassifierMode::parse(&mode)?,
            models: parse_system_role_model_list(&models),
        };
        Ok(())
    }

    /// 从全局设置刷新 `thinking.type=disabled` 兼容改写配置。
    ///
    /// 配置缓存到内存,并在 body 序列化和 CCH attestation 之前参与改写。
    ///
    /// @return 刷新成功返回 `Ok(())`,读取 settings 失败时返回业务错误。
    pub async fn reload_disabled_thinking_rewrite(&self) -> Result<(), AppError> {
        let enabled = self
            .settings_store
            .get_value(
                "rewrite_disabled_thinking_enabled",
                DEFAULT_REWRITE_DISABLED_THINKING_ENABLED,
            )
            .await?;
        let models = self
            .settings_store
            .get_value(
                "rewrite_disabled_thinking_models",
                DEFAULT_REWRITE_DISABLED_THINKING_MODELS,
            )
            .await?;
        *self.disabled_thinking_rewrite.write().await = DisabledThinkingRewrite {
            enabled: parse_setting_flag(&enabled),
            models: parse_system_role_model_list(&models),
        };
        Ok(())
    }

    /// 从全局设置刷新 assistant prefill 本地拦截配置。
    ///
    /// 配置缓存到内存,用于在账号选择/RPM/并发槽之前拦截已知不被上游支持的请求形态。
    ///
    /// @return 刷新成功返回 `Ok(())`,读取 settings 失败时返回业务错误。
    pub async fn reload_assistant_prefill_intercept_config(&self) -> Result<(), AppError> {
        let enabled = self
            .settings_store
            .get_value(
                "intercept_assistant_prefill_enabled",
                DEFAULT_INTERCEPT_ASSISTANT_PREFILL_ENABLED,
            )
            .await?;
        let models = self
            .settings_store
            .get_value(
                "intercept_assistant_prefill_models",
                DEFAULT_INTERCEPT_ASSISTANT_PREFILL_MODELS,
            )
            .await?;
        *self.assistant_prefill_intercept_config.write().await = AssistantPrefillInterceptConfig {
            enabled: parse_setting_flag(&enabled),
            models: parse_system_role_model_list(&models),
        };
        Ok(())
    }

    /// 从全局设置刷新入口过滤的客户端工具名。
    /// @return 刷新成功返回 `Ok(())`，读取 settings 失败时保留已生效缓存并返回业务错误。
    pub async fn reload_blocked_client_tools(&self) -> Result<(), AppError> {
        let names = self
            .settings_store
            .get_value(BLOCKED_CLIENT_TOOLS_KEY, DEFAULT_BLOCKED_CLIENT_TOOLS)
            .await?;
        *self.blocked_client_tools.write().await = parse_client_tool_names(&names);
        Ok(())
    }

    /// 读取当前生效的禁用工具名，仅供测试核对热加载。
    /// @return 当前缓存的工具名。
    #[cfg(test)]
    pub(crate) async fn blocked_client_tools_for_test(&self) -> Vec<String> {
        self.blocked_client_tools.read().await.clone()
    }

    /// 热加载后续请求的日志模式，读取错误保留已生效缓存。
    /// @return 成功刷新或设置读取错误。
    pub async fn reload_request_log_mode(&self) -> Result<(), AppError> {
        let mut config = self.request_diagnostics_config.write().await;
        let values = self.settings_store.get_all().await?;
        let mode = values
            .get("request_diagnostics_log_mode")
            .map_or(DEFAULT_REQUEST_DIAGNOSTICS_LOG_MODE, String::as_str);
        let body = values
            .get("request_diagnostics_rejected_body")
            .map_or(DEFAULT_REQUEST_DIAGNOSTICS_REJECTED_BODY, String::as_str);
        *config = RequestDiagnosticsConfig {
            mode: RequestLogMode::parse(mode).unwrap_or_default(),
            full_rejected_ingress: body == "full",
        };
        Ok(())
    }

    /// 从全局设置刷新流式稳定性配置。
    ///
    /// keep-alive 只会在上游首个流式 chunk 到达后向下游插入 SSE comment,
    /// 用于降低 Claude Code 字节级 watchdog 触发 non-stream fallback 的概率。
    ///
    /// @return 刷新成功返回 `Ok(())`,读取 settings 失败时返回业务错误。
    pub async fn reload_stream_stability_config(&self) -> Result<(), AppError> {
        let keepalive_enabled = self
            .settings_store
            .get_value("stream_keepalive_enabled", DEFAULT_STREAM_KEEPALIVE_ENABLED)
            .await?;
        let keepalive_interval = self
            .settings_store
            .get_value(
                "stream_keepalive_interval_secs",
                DEFAULT_STREAM_KEEPALIVE_INTERVAL_SECS,
            )
            .await?;
        let upstream_idle_timeout = self
            .settings_store
            .get_value(
                "stream_upstream_idle_timeout_secs",
                DEFAULT_STREAM_UPSTREAM_IDLE_TIMEOUT_SECS,
            )
            .await?;
        *self.stream_stability_config.write().await = StreamStabilityConfig {
            keepalive_enabled: parse_setting_flag(&keepalive_enabled),
            keepalive_interval: parse_secs_setting(
                &keepalive_interval,
                DEFAULT_STREAM_KEEPALIVE_INTERVAL_SECS,
            ),
            upstream_idle_timeout: parse_secs_setting(
                &upstream_idle_timeout,
                DEFAULT_STREAM_UPSTREAM_IDLE_TIMEOUT_SECS,
            ),
        };
        Ok(())
    }


    /// 返回测试使用的 Fable 周用量百分比上限。
    ///
    /// @return 当前热加载的百分比上限。
    #[cfg(test)]
    pub(crate) async fn fable_weekly_usage_limit_percent_for_test(&self) -> u32 {
        *self.fable_weekly_usage_limit_percent.read().await
    }

    /// 读取测试使用的消息断点设置快照。
    /// @return 当前热加载模式。
    #[cfg(test)]
    pub(crate) async fn message_cache_mode_for_test(&self) -> MessageCacheControlRewrite {
        *self.message_cache_control_rewrite.read().await
    }

    /// 读取测试使用的主会话与子代理生效时长。
    /// @return 同一热加载快照的两个设置字符串。
    #[cfg(test)]
    pub(crate) async fn cache_control_ttls_for_test(&self) -> (&'static str, &'static str) {
        let current = self.cache_control_ttls.read().await;
        (current.main.as_str(), current.subagent.as_str())
    }

    /// 返回测试使用的后台状态分类请求处理模式。
    ///
    /// @return 当前热加载模式。
    #[cfg(test)]
    pub(crate) async fn cli_bg_status_classifier_mode_for_test(&self) -> CliBgStatusClassifierMode {
        self.cli_bg_status_classifier_config.read().await.mode
    }

    /// 返回测试使用的后台状态分类模型列表。
    ///
    /// @return 当前热加载的完整模型 ID 列表。
    #[cfg(test)]
    pub(crate) async fn cli_bg_status_classifier_models_for_test(&self) -> Vec<String> {
        self.cli_bg_status_classifier_config
            .read()
            .await
            .models
            .clone()
    }

    /// 原子刷新准入和画像选择，不影响已冻结的进行中请求。
    ///
    /// @return 读取及解析成功返回 Ok，失败时保留原快照。
    pub async fn reload_access_profile_config(&self) -> Result<(), AppError> {
        // 写锁同时串行化读取和替换，避免并发管理保存的较旧读取覆盖较新快照。
        let mut snapshot = self.access_profile_config.write().await;
        let settings = self.settings_store.get_all().await?;
        let value = |key, fallback| settings.get(key).map(String::as_str).unwrap_or(fallback);
        let policy = AccessPolicy::parse(
            value(
                "allowed_claude_code_versions",
                DEFAULT_ALLOWED_CLAUDE_CODE_VERSIONS,
            ),
            value(
                "blocked_claude_code_versions",
                DEFAULT_BLOCKED_CLAUDE_CODE_VERSIONS,
            ),
            value("allowed_user_agents", DEFAULT_ALLOWED_USER_AGENTS),
        )?;
        let mode = ClaudeCodeProfileSelectionMode::parse(value(
            "claude_code_profile_selection_mode",
            DEFAULT_CLAUDE_CODE_PROFILE_SELECTION_MODE_SETTING,
        ))
        .unwrap_or(ClaudeCodeProfileSelectionMode::ClientVersion);
        let default_profile = profile_for_key(value(
            "claude_code_version_profile",
            DEFAULT_CLAUDE_CODE_VERSION_PROFILE_SETTING,
        ))
        .unwrap_or_else(|_| default_profile());
        let selection = ClaudeCodeProfileSelectionConfig {
            mode,
            default_profile,
        };
        set_configured_default_tls_profile(selection.default_tls_profile());
        *snapshot = AccessProfileConfig { policy, selection };
        Ok(())
    }

    /// 沿用现有画像配置刷新入口，整组刷新准入和选择。
    ///
    /// @return 刷新结果。
    pub async fn reload_profile_selection_config(&self) -> Result<(), AppError> {
        self.reload_access_profile_config().await
    }

    /// 沿用现有准入刷新入口，整组刷新准入和选择。
    ///
    /// @return 刷新结果。
    pub async fn reload_access_policy(&self) -> Result<(), AppError> {
        self.reload_access_profile_config().await
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) struct WarmupInterceptConfig {
    pub(super) title_enabled: bool,
    pub(super) suggestion_enabled: bool,
    pub(super) away_summary_enabled: bool,
    pub(super) haiku_probe_enabled: bool,
    pub(super) auto_mode_classifier_stage1_mode: AutoModeClassifierMode,
    pub(super) auto_mode_classifier_stage2_mode: AutoModeClassifierMode,
    pub(super) auto_mode_safeguard_mode: AutoModeSafeguardMode,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(super) struct AssistantPrefillInterceptConfig {
    pub(super) enabled: bool,
    pub(super) models: Vec<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) struct StreamStabilityConfig {
    pub(super) keepalive_enabled: bool,
    pub(super) keepalive_interval: std::time::Duration,
    pub(super) upstream_idle_timeout: std::time::Duration,
}

/// Auto Mode classifier 本地处理模式。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AutoModeClassifierMode {
    Passthrough,
    MockAllow,
    MockBlock,
    Error,
}

/// Auto Mode 集成式 `safeguard_results` 缺失兜底模式。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum AutoModeSafeguardMode {
    /// 完全透传上游响应，不补齐本地结果。
    #[default]
    Passthrough,
    /// 上游 200 响应缺少 `safeguard_results` 时，按本轮 `tool_use.id` 补齐 `not_flagged`。
    MockAllow,
    /// 上游 200 响应缺少 `safeguard_results` 时，按本轮 `tool_use.id` 补齐 `flagged`。
    MockBlock,
}

impl AutoModeSafeguardMode {
    /// 从 settings 字符串解析集成式 `safeguard_results` 缺失兜底模式。
    ///
    /// @param raw settings 中保存的原始字符串。
    /// @return 解析成功返回对应模式，非法值返回 `AppError::BadRequest`。
    pub fn parse(raw: &str) -> Result<Self, AppError> {
        match raw.trim() {
            "passthrough" => Ok(Self::Passthrough),
            "mock_allow" => Ok(Self::MockAllow),
            "mock_block" => Ok(Self::MockBlock),
            other => Err(AppError::BadRequest(format!(
                "'intercept_auto_mode_safeguard_mode' 不支持的值: {}",
                other
            ))),
        }
    }

    /// 返回当前模式对应的设置持久化字符串。
    ///
    /// @return `passthrough` / `mock_allow` / `mock_block`。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Passthrough => "passthrough",
            Self::MockAllow => "mock_allow",
            Self::MockBlock => "mock_block",
        }
    }

    /// 判断是否需要在上游缺少 `safeguard_results` 时执行本地兜底补齐。
    ///
    /// @return 非 `Passthrough` 时返回 `true`。
    pub(crate) fn is_active(self) -> bool {
        !matches!(self, Self::Passthrough)
    }
}

/// Claude Code 后台状态分类请求的处理模式。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CliBgStatusClassifierMode {
    Passthrough,
    Mock,
}

impl CliBgStatusClassifierMode {
    /// 从 settings 字符串解析后台状态分类请求处理模式。
    ///
    /// @param raw settings 中保存的原始字符串。
    /// @return 解析成功返回模式,非法值返回业务错误。
    pub fn parse(raw: &str) -> Result<Self, AppError> {
        match raw.trim() {
            "passthrough" => Ok(Self::Passthrough),
            "mock" => Ok(Self::Mock),
            other => Err(AppError::BadRequest(format!(
                "'intercept_cli_bg_status_classifier_mode' 不支持的值: {}",
                other
            ))),
        }
    }

    pub(super) fn as_str(self) -> &'static str {
        match self {
            Self::Passthrough => "passthrough",
            Self::Mock => "mock",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(super) struct CliBgStatusClassifierConfig {
    pub(super) mode: CliBgStatusClassifierMode,
    pub(super) models: Vec<String>,
}

impl AutoModeClassifierMode {
    /// 从 settings 字符串解析 Auto Mode classifier 处理模式。
    ///
    /// @param raw settings 中保存的原始字符串。
    /// @return 解析成功返回模式,非法值返回业务错误。
    pub fn parse(raw: &str) -> Result<Self, AppError> {
        match raw.trim() {
            "passthrough" => Ok(Self::Passthrough),
            "mock_allow" => Ok(Self::MockAllow),
            "mock_block" => Ok(Self::MockBlock),
            "error" => Ok(Self::Error),
            other => Err(AppError::BadRequest(format!(
                "'intercept_auto_mode_classifier_*_mode' 不支持的值: {}",
                other
            ))),
        }
    }

    pub(super) fn intercepts_upstream(self) -> bool {
        !matches!(self, Self::Passthrough)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum AutoModeClassifierProtocol {
    Block,
    Severity,
}


#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum WarmupInterceptType {
    TextTitle,
    JsonTitle,
    Suggestion,
    AwaySummary,
    HaikuProbe,
    AutoModeClassifierStage1,
    AutoModeClassifierStage2,
}

impl WarmupInterceptType {
    pub(super) fn as_str(self) -> &'static str {
        match self {
            Self::TextTitle => "text_title",
            Self::JsonTitle => "json_title",
            Self::Suggestion => "suggestion",
            Self::AwaySummary => "away_summary",
            Self::HaikuProbe => "haiku_probe",
            Self::AutoModeClassifierStage1 => "auto_mode_classifier_stage1",
            Self::AutoModeClassifierStage2 => "auto_mode_classifier_stage2",
        }
    }

    pub(super) fn message_id(self) -> &'static str {
        match self {
            Self::TextTitle => "msg_mock_warmup",
            Self::JsonTitle => "msg_mock_title",
            Self::Suggestion => "msg_mock_suggestion",
            Self::AwaySummary => "msg_mock_away_summary",
            Self::HaikuProbe => "msg_mock_haiku_probe",
            Self::AutoModeClassifierStage1 => "msg_mock_auto_mode_classifier_stage1",
            Self::AutoModeClassifierStage2 => "msg_mock_auto_mode_classifier_stage2",
        }
    }

    pub(super) fn mock_text(self) -> &'static str {
        match self {
            Self::TextTitle => "New Conversation",
            Self::JsonTitle => "{\"title\":\"New Conversation\"}",
            Self::Suggestion | Self::AwaySummary => "",
            Self::HaikuProbe => "#",
            Self::AutoModeClassifierStage1 | Self::AutoModeClassifierStage2 => {
                unreachable!("权限判定响应按已配置动作构造")
            }
        }
    }

    pub(super) fn stop_reason(self) -> &'static str {
        match self {
            Self::HaikuProbe => "max_tokens",
            Self::TextTitle
            | Self::JsonTitle
            | Self::Suggestion
            | Self::AwaySummary
            | Self::AutoModeClassifierStage1
            | Self::AutoModeClassifierStage2 => "end_turn",
        }
    }

    pub(super) fn is_auto_mode_classifier(self) -> bool {
        matches!(
            self,
            Self::AutoModeClassifierStage1 | Self::AutoModeClassifierStage2
        )
    }
}

/// 同一次配置快照中包含准入与画像选择，禁止热刷新拆分两者。
pub(super) struct AccessProfileConfig {
    pub(super) policy: AccessPolicy,
    pub(super) selection: ClaudeCodeProfileSelectionConfig,
}

/// 批量保存的主会话与子代理缓存时长从同一快照发布。
pub(super) struct CacheControlTtls {
    pub(super) main: CacheControlTtlRewrite,
    pub(super) subagent: CacheControlTtlRewrite,
}

pub(super) fn parse_system_role_model_list(raw: &str) -> Vec<String> {
    raw.split(',')
        .map(str::trim)
        .filter(|item| !item.is_empty())
        .map(ToString::to_string)
        .collect()
}

/// 将设置项字符串解析为开关布尔值,仅 "true" 视为开启。
pub(super) fn parse_setting_flag(raw: &str) -> bool {
    raw == "true"
}

/// 将系统提示词环境透传设置解析为布尔值。
pub(super) fn parse_passthrough_flag(raw: &str) -> bool {
    parse_setting_flag(raw)
}

/// 构造主会话及子代理的缓存时长初始值。
pub(super) fn default_cache_control_ttls() -> CacheControlTtls {
    let default = CacheControlTtlRewrite::parse(DEFAULT_CACHE_CONTROL_TTL_REWRITE)
        .expect("默认 cache_control TTL 改写模式必须合法");
    CacheControlTtls {
        main: default,
        subagent: default,
    }
}

/// 构造 messages cache_control 改写模式初始值(reload 之前的兜底,与设置默认值保持一致)。
pub(super) fn default_message_cache_control_rewrite() -> MessageCacheControlRewrite {
    MessageCacheControlRewrite::parse_setting(DEFAULT_MESSAGE_CACHE_CONTROL_REWRITE)
        .expect("默认 message cache_control 改写模式必须合法")
}

/// 构造 Fable sticky 配额切换开关初始值。
pub(super) fn default_fable_sticky_quota_fallback_enabled() -> bool {
    parse_setting_flag(DEFAULT_FABLE_STICKY_QUOTA_FALLBACK_ENABLED)
}

/// 解析 Fable 周用量百分比上限,非法值回退默认配置。
pub(in crate::service) fn parse_fable_weekly_usage_limit_percent(raw: &str) -> u32 {
    raw.trim()
        .parse::<u32>()
        .ok()
        .filter(|value| (1..=100).contains(value))
        .unwrap_or_else(default_fable_weekly_usage_limit_percent)
}

/// 构造 Fable 周用量百分比上限初始值。
pub(super) fn default_fable_weekly_usage_limit_percent() -> u32 {
    DEFAULT_FABLE_WEEKLY_USAGE_LIMIT_PERCENT
        .parse::<u32>()
        .expect("默认 Fable 周用量百分比上限必须是整数")
}

/// 构造预热请求拦截配置初始值(reload 之前的兜底,与设置默认值保持一致)。
pub(super) fn default_warmup_intercept_config() -> WarmupInterceptConfig {
    WarmupInterceptConfig {
        title_enabled: parse_setting_flag(DEFAULT_INTERCEPT_WARMUP_TITLE_ENABLED),
        suggestion_enabled: parse_setting_flag(DEFAULT_INTERCEPT_WARMUP_SUGGESTION_ENABLED),
        away_summary_enabled: parse_setting_flag(DEFAULT_INTERCEPT_WARMUP_AWAY_SUMMARY_ENABLED),
        haiku_probe_enabled: parse_setting_flag(DEFAULT_INTERCEPT_WARMUP_HAIKU_PROBE_ENABLED),
        auto_mode_classifier_stage1_mode: AutoModeClassifierMode::parse(
            DEFAULT_INTERCEPT_AUTO_MODE_CLASSIFIER_STAGE1_MODE,
        )
        .expect("默认 Auto Mode classifier Stage 1 模式必须合法"),
        auto_mode_classifier_stage2_mode: AutoModeClassifierMode::parse(
            DEFAULT_INTERCEPT_AUTO_MODE_CLASSIFIER_STAGE2_MODE,
        )
        .expect("默认 Auto Mode classifier Stage 2 模式必须合法"),
        auto_mode_safeguard_mode: AutoModeSafeguardMode::parse(
            DEFAULT_INTERCEPT_AUTO_MODE_SAFEGUARD_MODE,
        )
        .expect("默认 Auto Mode safeguard 兜底模式必须合法"),
    }
}

/// 构造后台状态分类请求处理配置初始值。
pub(super) fn default_cli_bg_status_classifier_config() -> CliBgStatusClassifierConfig {
    CliBgStatusClassifierConfig {
        mode: CliBgStatusClassifierMode::parse(DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODE)
            .expect("默认后台状态分类请求处理模式必须合法"),
        models: parse_system_role_model_list(DEFAULT_INTERCEPT_CLI_BG_STATUS_CLASSIFIER_MODELS),
    }
}

/// 构造 `thinking.type=disabled` 兼容改写的内存初始值。
pub(super) fn default_disabled_thinking_rewrite() -> DisabledThinkingRewrite {
    DisabledThinkingRewrite {
        enabled: parse_setting_flag(DEFAULT_REWRITE_DISABLED_THINKING_ENABLED),
        models: parse_system_role_model_list(DEFAULT_REWRITE_DISABLED_THINKING_MODELS),
    }
}

/// 构造 assistant prefill 拦截配置初始值。
/// 解析禁用的客户端工具名列表。
/// @param raw 逗号或换行分隔的设置值。@return 去空、去重后的工具名。
pub(super) fn parse_client_tool_names(raw: &str) -> Vec<String> {
    let mut names = Vec::new();
    for name in raw
        .split([',', '\n'])
        .map(str::trim)
        .filter(|name| !name.is_empty())
    {
        if !names.iter().any(|known| known == name) {
            names.push(name.to_owned());
        }
    }
    names
}

pub(super) fn default_assistant_prefill_intercept_config() -> AssistantPrefillInterceptConfig {
    AssistantPrefillInterceptConfig {
        enabled: parse_setting_flag(DEFAULT_INTERCEPT_ASSISTANT_PREFILL_ENABLED),
        models: parse_system_role_model_list(DEFAULT_INTERCEPT_ASSISTANT_PREFILL_MODELS),
    }
}

/// 构造流式稳定性配置初始值。
pub(super) fn default_stream_stability_config() -> StreamStabilityConfig {
    StreamStabilityConfig {
        keepalive_enabled: parse_setting_flag(DEFAULT_STREAM_KEEPALIVE_ENABLED),
        keepalive_interval: parse_secs_setting(
            DEFAULT_STREAM_KEEPALIVE_INTERVAL_SECS,
            DEFAULT_STREAM_KEEPALIVE_INTERVAL_SECS,
        ),
        upstream_idle_timeout: parse_secs_setting(
            DEFAULT_STREAM_UPSTREAM_IDLE_TIMEOUT_SECS,
            DEFAULT_STREAM_UPSTREAM_IDLE_TIMEOUT_SECS,
        ),
    }
}


pub(super) fn parse_secs_setting(raw: &str, default_raw: &str) -> std::time::Duration {
    let secs = raw
        .trim()
        .parse::<u64>()
        .ok()
        .or_else(|| default_raw.trim().parse::<u64>().ok())
        .unwrap_or(120);
    std::time::Duration::from_secs(secs)
}
