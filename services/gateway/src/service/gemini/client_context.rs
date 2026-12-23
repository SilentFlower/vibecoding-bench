//! 客户端上下文、CWD 提取、系统提示词与消息体预处理。

use super::*;

/// 已通过 Messages 鉴权和正文解码的输入。
pub(in crate::service) struct MessagesIngress {
    pub request: Value,
    pub raw: Bytes,
    pub headers: HeaderMap,
    pub session: RequestSession,
    pub auxiliary: MessagesAuxiliary,
    pub started: Instant,
    pub cutover: Option<InferenceCutover>,
    pub full_egress: bool,
    pub safeguard_config_mode: AutoModeSafeguardMode,
    pub request_has_safeguard: bool,
}

/// 已按原客户端协议核对的 AGY Messages 辅助请求。
#[derive(Clone, Copy, PartialEq, Eq)]
pub(in crate::service) enum MessagesAuxiliary {
    None,
    Compaction,
    JsonTitle,
    TextTitle,
    Suggestion,
    AwaySummary,
    QuotaProbe,
    SideQuery,
}

/// 计算仅用于 AGY V2 只读影子克隆与选号软亲和的查找键（限定为 `AwaySummary`/`Suggestion`/`Compaction`）。
/// @param auxiliary 已识别的 Messages 辅助用途。@param session 当前会话。@return 只读影子键或空。
pub(super) fn agy_shadow_session_key(auxiliary: MessagesAuxiliary, session: &RequestSession) -> Option<&str> {
    matches!(
        auxiliary,
        MessagesAuxiliary::AwaySummary
            | MessagesAuxiliary::Suggestion
            | MessagesAuxiliary::Compaction
    )
    .then(|| session.shadow_key())
    .flatten()
}

/// 主会话使用可写身份，独立辅助轮只携带快照查找权限。
/// @param explicit_session 正常主轮身份。@param shadow_session 只读查找键。
/// @return 发往账号发送器的唯一身份。
pub(super) fn agy_tui_client_session<'a>(
    explicit_session: Option<&'a str>,
    shadow_session: Option<&'a str>,
) -> Option<AgySession<'a>> {
    explicit_session
        .map(AgySession::Main)
        .or_else(|| shadow_session.map(AgySession::Shadow))
}

/// 从单行环境字段提取工作目录声明。@param line 单行文本。@return 候选路径。
pub(super) fn cwd_from_env_line(line: &str) -> Option<&str> {
    let trimmed = line.trim();
    let item = trimmed
        .strip_prefix("- ")
        .or_else(|| trimmed.strip_prefix("* "))
        .unwrap_or(trimmed)
        .trim_start();
    let (label, value) = item.split_once(':')?;
    let label = label.trim().trim_matches('*').trim();
    if label.eq_ignore_ascii_case("primary working directory")
        || label.eq_ignore_ascii_case("working directory")
        || label.eq_ignore_ascii_case("current working directory")
    {
        Some(value.trim().trim_matches('`').trim())
    } else {
        None
    }
}

/// 核对一组候选工作目录均为合法绝对路径且互不冲突（允许重复声明同一路径）。
/// @param paths 候选路径迭代器。@return 唯一路径或空。
pub(super) fn unique_abs_cwd<'a>(paths: impl Iterator<Item = &'a str>) -> Option<&'a str> {
    let mut found: Option<&'a str> = None;
    for path in paths {
        if !absolute_client_path(path) {
            return None;
        }
        if let Some(prev) = found {
            if prev != path {
                return None;
            }
        } else {
            found = Some(path);
        }
    }
    found
}

/// 从 `<env>` 块、任意级 `# Environment` 标题段（或受信任文本顶层环境行）提取唯一合法绝对工作目录。
/// @param text 受边界约束的环境文本。@param allow_top_level 是否允许从顶层环境字段兜底提取。@return 路径或空。
pub(super) fn cwd_from_env_block(text: &str, allow_top_level: bool) -> Option<&str> {
    if let Some((start, tag)) = text.match_indices("<env>").next()
        && let Some((inner, tail)) = text[start + tag.len()..].split_once("</env>")
        && text[..start]
            .rsplit('\n')
            .next()
            .is_some_and(|prefix| prefix.trim().is_empty())
        && tail
            .split('\n')
            .next()
            .is_some_and(|suffix| suffix.trim().is_empty())
        && !tail.contains("<env>")
    {
        let mut paths = inner.lines().filter_map(cwd_from_env_line).peekable();
        if paths.peek().is_some() {
            return unique_abs_cwd(paths);
        }
    }
    let mut in_section = false;
    let mut section_paths = Vec::new();
    for line in text.lines() {
        let trimmed = line.trim();
        let heading = trimmed.trim_start_matches('#');
        if heading.len() < trimmed.len()
            && (heading.is_empty() || heading.starts_with(char::is_whitespace))
        {
            in_section = heading.trim().eq_ignore_ascii_case("environment");
            continue;
        }
        if in_section && let Some(path) = cwd_from_env_line(trimmed) {
            section_paths.push(path);
        }
    }
    if !section_paths.is_empty() {
        return unique_abs_cwd(section_paths.into_iter());
    }
    allow_top_level
        .then(|| unique_abs_cwd(text.lines().filter_map(cwd_from_env_line)))
        .flatten()
}

/// 从用户分片的独立环境块提取目录；夹带普通用户正文的分片一律忽略。
/// @param part 用户消息分片。@return 合法绝对路径或空。
pub(super) fn cwd_from_user_part(part: &Value) -> Option<&str> {
    let text = part["text"].as_str()?;
    let trimmed = text.trim();
    if let Some(body) = trimmed.strip_prefix("<environment_context>")
        && let Some((inner, after)) = body.split_once("</environment_context>")
        && after.trim().is_empty()
    {
        return cwd_from_cwd_tag(inner);
    }
    if !messages::is_system_reminder_part(part) {
        return None;
    }
    let mut rest = trimmed;
    let mut found = None;
    while let Some(body) = rest.strip_prefix("<system-reminder>") {
        let (inner, after) = body.split_once("</system-reminder>")?;
        if let Some(path) = cwd_from_env_block(inner, true) {
            found = Some(path);
        }
        rest = after.trim_start();
    }
    found
}

/// 在系统提示词被账号策略剥离之前，从原始 Gemini 正文提取客户端声明的主工作目录。
/// @param body 尚未执行 omit_system_prompt 的原始 Gemini 正文。@return 合法绝对路径或空。
pub(super) fn extract_client_cwd(body: &Value) -> Option<String> {
    if let Some(parts) = body["systemInstruction"]["parts"].as_array() {
        // 与 Python 侧 gemini_contract.system_instruction 一致，按换行拼接后再解析跨分片环境段。
        let system: Vec<&str> = parts
            .iter()
            .filter_map(|part| part["text"].as_str())
            .collect();
        if !system.is_empty() {
            let joined = system.join("\n");
            if let Some(dir) = cwd_from_cwd_tag(&joined)
                .or_else(|| cwd_from_env_block(&joined, true))
                .filter(|dir| dir.len() <= 4096)
            {
                return Some(dir.to_owned());
            }
        }
    }
    // 从最新 user 轮倒序扫描受边界约束的环境声明块，兼容首轮及 Codex 多轮中途切换目录。
    body["contents"]
        .as_array()?
        .iter()
        .rev()
        .filter(|row| row["role"].as_str().unwrap_or("user") == "user")
        .find_map(|row| {
            row["parts"]
                .as_array()?
                .iter()
                .rev()
                .find_map(cwd_from_user_part)
        })
        .filter(|dir| dir.len() <= 4096)
        .map(str::to_owned)
}

/// 仅对 AGY V2 非辅助轮提取客户端真实工作目录。
/// @param is_tui 是否走 AGY V2 后端。@param non_auxiliary 是否非辅助请求。@param body 原始未剥离正文。
/// @return 供 V2 纠偏的客户端工作目录或空。
pub(super) fn agy_tui_client_cwd(is_tui: bool, non_auxiliary: bool, body: &Value) -> Option<String> {
    (is_tui && non_auxiliary)
        .then(|| extract_client_cwd(body))
        .flatten()
}

/// 确定是否向已协商的内核发送账号进度提示。@param supported 传输能力。
/// @param auxiliary 请求用途。@param mode 本次会话的账号选择。
/// @return 私有策略中的可选位置。
pub(super) fn agy_progress_prompt(
    supported: bool,
    auxiliary: MessagesAuxiliary,
    mode: AgyProgressPrompt,
) -> Option<AgyProgressPrompt> {
    supported.then(|| {
        // 账号进度提示只用于主轮，独立辅助请求使用自己的提示。
        if auxiliary != MessagesAuxiliary::None {
            AgyProgressPrompt::Off
        } else {
            mode
        }
    })
}

/// 确定是否向已协商的内核发送账号子代理提示。@param supported 传输能力。
/// @param auxiliary 请求用途。@param headers 入站头。@param mode 本次会话的账号选择。
/// @return 私有策略中的可选位置。
pub(super) fn agy_subagent_prompt(
    supported: bool,
    auxiliary: MessagesAuxiliary,
    headers: &HeaderMap,
    mode: AccountPromptPlacement,
) -> Option<AccountPromptPlacement> {
    supported.then(|| {
        if auxiliary != MessagesAuxiliary::None
            || runtime_transport::tui_agent_header(headers).is_ok_and(|hint| hint.is_some())
        {
            AccountPromptPlacement::Off
        } else {
            mode
        }
    })
}

/// 客户端系统词实际进入模型的范围。独立系统段和用户提醒共用完整输入身份。
#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum ClientSystemInput {
    All,
    Extensions,
    Ignore,
}

impl ClientSystemInput {
    /// 运行绑定决定是否启用 V2 覆盖。@param account 准入账号。@param tui 已绑定 V2。@return 本次输入范围。
    pub(super) fn for_account(account: &Account, tui: bool) -> Self {
        if tui && account.agy_v2_preserve_client_context {
            Self::Extensions
        } else if account.ignore_client_system_prompt {
            Self::Ignore
        } else {
            Self::All
        }
    }

    /// 历史回填使用开出工具时的扩展选择。@param account 准入账号。@param tui 实际运行绑定。
    /// @param claim 本次领取的回执，普通新会话为空。@return 实际生效范围。
    pub(super) fn for_request(account: &Account, tui: bool, claim: Option<&ContinuationClaim>) -> Self {
        if !tui {
            return Self::for_account(account, false);
        }
        if let Some(claim) = claim {
            if let Some(input) = claim.followup_system {
                return input;
            }
            if claim.receipt.delivery_extensions().is_some() {
                return Self::Extensions;
            }
            // 启用新档后，未使用扩展策略的已发布批次继续按保留的原设置收口。
            if !claim.receipt.source.is_empty()
                && claim.receipt.scope.starts_with("tui:")
                && !claim.independent_history
                && !claim.is_text_history()
            {
                return Self::for_account(account, false);
            }
        }
        Self::for_account(account, true)
    }
}

/// 从两种入口共用的正文中定位首条能承载系统词的普通用户消息。
/// @param body 待派发的 Gemini 正文。@return 原内容下标。
pub(super) fn system_reminder_target(body: &Value) -> Option<usize> {
    let has_system = body["systemInstruction"]["parts"]
        .as_array()?
        .iter()
        .any(|part| {
            part["text"]
                .as_str()
                .is_some_and(|text| !text.trim().is_empty())
        });
    if !has_system {
        return None;
    }
    body["contents"].as_array()?.iter().position(|content| {
        content.get("role").is_none_or(|role| role == "user")
            && content["parts"].as_array().is_some_and(|parts| {
                // 工具结果可分段回填，提醒必须放在普通用户消息。
                parts
                    .iter()
                    .all(|part| part.is_object() && part.get("functionResponse").is_none())
                    && parts.iter().any(|part| {
                        part["text"]
                            .as_str()
                            .is_some_and(|text| !text.trim().is_empty())
                            || ["inlineData", "inline_data", "fileData", "file_data"]
                                .iter()
                                .any(|key| part[*key].is_object())
                    })
            })
    })
}

/// 消费仅用于选择公开型号的思考路由字段。
pub(super) fn remove_routed_thinking(body: &mut Value, routed: bool) {
    if routed
        && let Some(config) = body
            .get_mut("generationConfig")
            .and_then(Value::as_object_mut)
    {
        config.remove("thinkingConfig");
    }
}

/// 为 V2 Messages 的生成和回填构造一致的用户分行。@param wire_body 已按策略投影的副本。@return 无。
pub(super) fn merge_messages_user_rows(wire_body: &mut Value) {
    // 原生终端把最后一行当作当前输入，后续又会核对整段历史的角色交替。
    // 在派发副本按序合并相邻普通用户分片，让本轮与下轮回贴的历史保持一致。
    if let Some(rows) = wire_body["contents"].as_array_mut() {
        rows.dedup_by(|next, previous| {
            if next["role"] != "user" || previous["role"] != "user" {
                return false;
            }
            let (Some(tail), Some(parts)) = (
                next["parts"].as_array_mut(),
                previous["parts"].as_array_mut(),
            ) else {
                return false;
            };
            // 工具结果必须保留原先的分组，结果行已有追问时才接纳后置空白或提醒。
            if tail
                .iter()
                .any(|part| part.get("functionResponse").is_some())
                || parts
                    .iter()
                    .any(|part| part.get("functionResponse").is_some())
                    && (!parts.iter().any(followup_part) || tail.iter().any(followup_part))
            {
                return false;
            }
            parts.append(tail);
            true
        });
    }
}

/// 在 V2 第四档（`native_with_extensions`）下保留 Gemini 原生入口的 `systemInstruction`。
/// 将顶层系统文本以 `<system-reminder>` 追加到首条非工具结果用户消息末尾并移除顶层 `systemInstruction`，
/// 既保留 AGY 原生默认系统段与缓存前缀稳定，又避免静默丢失客户端系统提示词。
/// @param body 即将派发的 Gemini 正文副本。@return 实际写入客户端系统词提醒时返回 `true`。
pub(super) fn preserve_gemini_system_instruction(body: &mut Value) -> Result<bool, AppError> {
    let mut present = false;
    if let Some(target_index) = system_reminder_target(body) {
        let system_text = body["systemInstruction"]["parts"]
            .as_array()
            .map(|parts| {
                parts
                    .iter()
                    .filter_map(|part| part["text"].as_str())
                    .collect::<Vec<_>>()
                    .join("\n")
            })
            .unwrap_or_default();
        if !system_text.trim().is_empty()
            && let Some(target) = body["contents"]
                .get_mut(target_index)
                .and_then(Value::as_object_mut)
        {
            // 补齐 Gemini 缺省用户角色，确保后续历史校验与监督器角色规则一致。
            target.entry("role").or_insert_with(|| json!("user"));
            if let Some(parts) = target.get_mut("parts").and_then(Value::as_array_mut) {
                parts.push(json!({
                    "text": format!("\n\n<system-reminder>\n{system_text}\n</system-reminder>")
                }));
                present = true;
            }
        }
    }
    body.as_object_mut()
        .ok_or_else(|| AppError::BadGateway("AGY 待投递正文无效".into()))?
        .shift_remove("systemInstruction");
    Ok(present)
}

/// 修改发送副本，工具匹配继续使用原始归一化历史。
/// @param wire_body 已校验的正文副本。@param policy 本次冻结的系统词策略。
/// @param system_context 转换自 Messages 系统角色的内容范围。
/// @param merge_users 按 V2 Messages 的约定合并相邻用户行。@return 实际发送正文。
pub(super) fn agy_model_body(
    mut wire_body: Value,
    policy: &mut AgySystemPromptPolicy,
    system_context: &[messages::TurnSystemContext],
    merge_users: bool,
) -> Result<Value, AppError> {
    if let Some(options) = policy.client_extensions {
        if merge_users {
            (
                policy.client_extensions_present,
                policy.client_extension_offset,
            ) = messages::preserve_client_extensions(&mut wire_body, system_context, options)?;
        } else {
            policy.client_extensions_present = preserve_gemini_system_instruction(&mut wire_body)?;
            policy.client_extension_offset = None;
        }
    } else if policy.use_native_defaults {
        messages::omit_system_prompt(&mut wire_body, system_context)?;
    } else if let Some(index) = policy.user_reminder_index
        && let Some(target) = wire_body["contents"]
            .get_mut(index)
            .and_then(Value::as_object_mut)
    {
        // V1 在提醒目标要求明确角色，发送副本补齐 Gemini 的默认用户角色。
        target.entry("role").or_insert_with(|| json!("user"));
    }
    if merge_users {
        merge_messages_user_rows(&mut wire_body);
        // 开头的空白 user 也可能已合并，实际提醒位置须跟随发送副本，且保留策略关闭状态。
        if policy.user_reminder_index.is_some() {
            policy.user_reminder_index = system_reminder_target(&wire_body);
        }
    }
    Ok(wire_body)
}
