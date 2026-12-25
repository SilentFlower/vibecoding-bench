//! 预热、自动模式分类器、CLI 后台状态分类器、Assistant Prefill 与 AGY 辅助路由。

use super::*;

pub(super) fn record_preprocessing(policy: &'static str, response: Option<&Response>) {
    diagnostics::settings_preprocessing(policy, response.is_some());
    if let Some(result) = response {
        if result.status().is_success() {
            diagnostics::local_outcome("mock");
        } else {
            diagnostics::error_stage("request_policy");
            diagnostics::local_outcome("local_rejected");
        }
    }
}

pub(super) fn detect_warmup_intercept(
    body: &serde_json::Value,
    client_type: ClientType,
    profile: &ClaudeCodeProfile,
) -> Option<WarmupInterceptType> {
    if client_type != ClientType::ClaudeCode {
        return None;
    }
    // 离席回看摘要与现代建议模式均保留主会话历史与工具声明以命中缓存，需在无工具门控前按固定指令精确识别。
    if is_tui_away_summary(body, true) {
        return Some(WarmupInterceptType::AwaySummary);
    }
    if is_tui_prompt_suggestion(body, true, SUGGESTION_SHAS) {
        return Some(WarmupInterceptType::Suggestion);
    }
    if !messages_without_tools(body) {
        return None;
    }
    if is_legacy_suggestion_request(body) {
        return Some(WarmupInterceptType::Suggestion);
    }
    if is_tui_session_title(body, true, TITLE_SYSTEM_SHAS) {
        return Some(WarmupInterceptType::JsonTitle);
    }
    // 标题和 Warmup 是独立请求。普通对话历史中的同名文字没有辅助语义。
    let user_text = single_user_text(body)?;
    if is_haiku_probe_request(body) {
        return Some(WarmupInterceptType::HaikuProbe);
    }
    if is_json_title_request(body, profile) {
        return Some(WarmupInterceptType::JsonTitle);
    }
    is_text_title_or_warmup_request(body, user_text).then_some(WarmupInterceptType::TextTitle)
}

pub(super) fn messages_without_tools(body: &JsonValue) -> bool {
    body.get("tools").is_none_or(|tools| tools.as_array().is_some_and(Vec::is_empty))
        && body.get("tool_choice").is_none()
}

pub(super) fn detect_auto_mode_classifier_request(
    path: &str,
    body: &serde_json::Value,
    client_type: ClientType,
) -> Option<WarmupInterceptType> {
    if is_auto_mode_classifier_stage1_request(path, body, client_type) {
        return Some(WarmupInterceptType::AutoModeClassifierStage1);
    }
    if is_auto_mode_classifier_stage2_request(path, body, client_type) {
        return Some(WarmupInterceptType::AutoModeClassifierStage2);
    }
    None
}

pub(super) fn is_tui_permission_classifier(body: &serde_json::Value) -> bool {
    // 这里只识别独立请求和真实模型响应的共享资格；允许与拒绝仍由上游模型返回。
    body.get("tools").is_none_or(|tools| tools.as_array().is_some_and(Vec::is_empty))
        && !tui_tool_history::has_result(body)
        && system_text_items(body).any(|text| text.contains("<severity>") || text.contains("<block>"))
        && body["messages"].as_array().is_some_and(|rows| rows.iter().any(|row|
            row["role"] == "user" && content_text_items(row.get("content"))
                .any(|text| text.trim_start().starts_with("<transcript>"))))
}

pub(super) fn auto_mode_classifier_mode_for_type(
    config: WarmupInterceptConfig,
    intercept_type: WarmupInterceptType,
) -> AutoModeClassifierMode {
    match intercept_type {
        WarmupInterceptType::AutoModeClassifierStage1 => config.auto_mode_classifier_stage1_mode,
        WarmupInterceptType::AutoModeClassifierStage2 => config.auto_mode_classifier_stage2_mode,
        _ => AutoModeClassifierMode::Passthrough,
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum CliBgAgentState {
    Working,
    Blocked,
    Done,
    Failed,
}

impl CliBgAgentState {
    pub(super) fn as_str(self) -> &'static str {
        match self {
            Self::Working => "working",
            Self::Blocked => "blocked",
            Self::Done => "done",
            Self::Failed => "failed",
        }
    }

    pub(super) fn detail(self) -> &'static str {
        match self {
            Self::Working => "Agent 仍在继续执行任务",
            Self::Blocked => "Agent 正在等待用户处理阻塞条件",
            Self::Done => "Agent 已完成当前任务",
            Self::Failed => "Agent 已停止且任务未完成",
        }
    }
}

pub(super) fn is_cli_bg_status_classifier_request(
    path: &str,
    headers: &std::collections::HashMap<String, String>,
    body: &serde_json::Value,
    client_type: ClientType,
    models: &[String],
) -> bool {
    if path != "/v1/messages"
        || client_type != ClientType::ClaudeCode
        || request_header_value(headers, "x-app") != Some("cli-bg")
        || !body
            .get("model")
            .and_then(|model| model.as_str())
            .is_some_and(|model| models.iter().any(|allowed| allowed == model))
        || !matches!(
            body.get("stream"),
            None | Some(serde_json::Value::Bool(false))
        )
        || body.get("max_tokens").and_then(|tokens| tokens.as_u64()) != Some(3072)
    {
        return false;
    }

    let Some(system_text) = cli_bg_status_classifier_system_text(body) else {
        return false;
    };
    if !is_cli_bg_status_classifier_system_prompt(system_text) {
        return false;
    }

    single_user_text(body)
        .map(is_cli_bg_status_classifier_user_prompt)
        .unwrap_or(false)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) struct CliStatusClassifierMatch {
    pub(super) is_haiku: bool,
    pub(super) has_billing: bool,
    pub(super) has_cch: bool,
    pub(super) has_identity: bool,
}

pub(super) fn detect_claude_code_status_classifier_request(
    path: &str,
    headers: &std::collections::HashMap<String, String>,
    body: &serde_json::Value,
    client_type: ClientType,
) -> Option<CliStatusClassifierMatch> {
    if path != "/v1/messages" || client_type != ClientType::ClaudeCode {
        return None;
    }
    if !matches!(
        request_header_value(headers, "x-app"),
        Some("cli" | "cli-bg")
    ) {
        return None;
    }
    match body.get("stream") {
        None | Some(serde_json::Value::Bool(false)) => {}
        _ => return None,
    }
    let model = body.get("model").and_then(|value| value.as_str())?;
    if model.trim().is_empty() {
        return None;
    }

    let system_blocks = body.get("system")?.as_array()?;
    let mut classifier_count = 0usize;
    let mut has_billing = false;
    let mut has_cch = false;
    let mut has_identity = false;
    for block in system_blocks {
        if is_claude_code_billing_system_block(block) {
            if has_billing {
                return None;
            }
            has_billing = true;
            has_cch = block
                .get("text")
                .and_then(|value| value.as_str())
                .is_some_and(|text| text.contains(" cch="));
            continue;
        }
        if is_claude_code_identity_system_block(block) {
            if has_identity {
                return None;
            }
            has_identity = true;
            continue;
        }
        let text = strict_text_block(block)?;
        let ephemeral = block
            .get("cache_control")
            .and_then(|value| value.as_object())
            .and_then(|cache| cache.get("type"))
            .and_then(|value| value.as_str())
            == Some("ephemeral");
        if !ephemeral || !is_cli_bg_status_classifier_system_prompt(text) {
            return None;
        }
        classifier_count += 1;
        if classifier_count > 1 {
            return None;
        }
    }
    if classifier_count != 1 {
        return None;
    }
    let user_text = single_user_text(body)?;
    if !is_cli_bg_status_classifier_user_prompt(user_text) {
        return None;
    }

    Some(CliStatusClassifierMatch {
        is_haiku: is_haiku_model_id(model),
        has_billing,
        has_cch,
        has_identity,
    })
}

pub(super) fn is_cli_bg_status_classifier_system_prompt(text: &str) -> bool {
    text.contains("A user kicked off a Claude Code agent")
        && text.contains("THE FOUR STATES")
        && text.contains("respond with ONLY this JSON")
        && ["\"working\"", "\"blocked\"", "\"done\"", "\"failed\""]
            .iter()
            .all(|marker| text.contains(marker))
        && [
            "\"state\"",
            "\"detail\"",
            "\"tempo\"",
            "\"needs\"",
            "\"output\"",
        ]
        .iter()
        .all(|marker| text.contains(marker))
}

pub(super) fn is_cli_bg_status_classifier_user_prompt(text: &str) -> bool {
    text.starts_with("Current state:")
        && text.contains("Tool calls so far:")
        && text.contains("User's most recent ask:")
        && text.contains("Assistant message tail")
}

pub(super) fn request_header_value<'a>(
    headers: &'a std::collections::HashMap<String, String>,
    name: &str,
) -> Option<&'a str> {
    headers
        .iter()
        .find(|(key, _)| key.eq_ignore_ascii_case(name))
        .map(|(_, value)| value.as_str())
}

pub(super) fn cli_bg_status_classifier_system_text(body: &serde_json::Value) -> Option<&str> {
    let blocks = body.get("system")?.as_array()?;
    if blocks.len() != 1 {
        return None;
    }
    let block = blocks[0].as_object()?;
    if block.get("type").and_then(|value| value.as_str()) != Some("text")
        || block
            .get("cache_control")
            .and_then(|value| value.as_object())
            .and_then(|cache| cache.get("type"))
            .and_then(|value| value.as_str())
            != Some("ephemeral")
    {
        return None;
    }
    block.get("text").and_then(|value| value.as_str())
}

pub(super) fn single_user_text(body: &JsonValue) -> Option<&str> {
    let messages = body.get("messages")?.as_array()?;
    if messages.len() != 1 {
        return None;
    }
    let message = messages[0].as_object()?;
    if message.get("role").and_then(|value| value.as_str()) != Some("user") {
        return None;
    }
    strict_single_text_content(message.get("content")?)
}

pub(super) fn strict_single_text_content(content: &serde_json::Value) -> Option<&str> {
    match content {
        serde_json::Value::String(text) => Some(text.as_str()),
        serde_json::Value::Array(items) if items.len() == 1 => strict_text_block(items.first()?),
        serde_json::Value::Object(_) => strict_text_block(content),
        _ => None,
    }
}

pub(super) fn strict_text_block(block: &serde_json::Value) -> Option<&str> {
    let block = block.as_object()?;
    if block.get("type").and_then(|value| value.as_str()) != Some("text") {
        return None;
    }
    block.get("text").and_then(|value| value.as_str())
}

pub(super) fn log_cli_bg_status_classifier_hit(
    mode: CliBgStatusClassifierMode,
    headers: &HashMap<String, String>,
    body: &JsonValue,
    generic_match: Option<CliStatusClassifierMatch>,
) {
    let text_bytes = system_text_items(body)
        .chain(message_text_items(body))
        .map(str::len)
        .sum::<usize>();
    let message_count = body
        .get("messages")
        .and_then(|messages| messages.as_array())
        .map(|messages| messages.len())
        .unwrap_or(0);
    let retry_count = request_header_value(headers, "x-stainless-retry-count").unwrap_or("-");
    let summary = serde_json::json!({
        "mode": mode.as_str(),
        "model": body.get("model").and_then(|model| model.as_str()).unwrap_or_default(),
        "stream": false,
        "max_tokens": body.get("max_tokens").and_then(|tokens| tokens.as_u64()),
        "text_bytes": text_bytes,
        "message_count": message_count,
        "retry_count": retry_count,
        "body_hash": stable_body_hash_for_log(body),
        "shape_bypass": mode == CliBgStatusClassifierMode::Passthrough,
        "generic_match": generic_match.is_some(),
        "is_haiku": generic_match.map(|matched| matched.is_haiku),
        "has_billing": generic_match.map(|matched| matched.has_billing),
        "has_cch": generic_match.map(|matched| matched.has_cch),
        "has_identity": generic_match.map(|matched| matched.has_identity),
    });
    info!(
        "cli_bg_status_classifier_hit {}",
        serde_json::to_string(&summary).unwrap_or_else(|_| "{}".into())
    );
}

pub(super) fn classify_cli_bg_status(body: &serde_json::Value) -> CliBgAgentState {
    let Some(user_text) = single_user_text(body) else {
        return CliBgAgentState::Working;
    };
    let tail = user_text
        .find("Assistant message tail")
        .map(|index| &user_text[index + "Assistant message tail".len()..])
        .unwrap_or_default();
    let tail_lower = tail.to_ascii_lowercase();

    if cli_bg_tail_has_api_auth_or_infra_error(&tail_lower) {
        return CliBgAgentState::Blocked;
    }
    // Agent 明确承诺自动复查时，即使同时出现等待用户的措辞，也仍由 Agent 持有下一步。
    if cli_bg_tail_is_working(&tail_lower, tail) {
        return CliBgAgentState::Working;
    }
    if cli_bg_tail_has_user_gate(&tail_lower, tail) {
        return CliBgAgentState::Blocked;
    }
    if cli_bg_tail_is_failed(&tail_lower, tail) {
        return CliBgAgentState::Failed;
    }
    if cli_bg_tail_is_done(&tail_lower, tail) {
        return CliBgAgentState::Done;
    }

    cli_bg_current_state(user_text).unwrap_or(CliBgAgentState::Working)
}

pub(super) fn cli_bg_tail_has_api_auth_or_infra_error(tail_lower: &str) -> bool {
    [
        "api error:",
        "no response from api",
        "401 invalid api key",
        "invalid api key",
        "please run /login",
        "rate limited",
        "overloaded",
        "credit balance too low",
        "usage limit reached",
        "oauth token expired",
        "oauth token revoked",
        "vault credential missing",
        "mcp authentication failed",
        "mcp unauthorized",
        "gh auth login",
        "gcloud auth login",
        "aws sso login",
        "bad credentials",
        "token expired",
    ]
    .iter()
    .any(|marker| tail_lower.contains(marker))
}

pub(super) fn cli_bg_tail_has_user_gate(tail_lower: &str, tail: &str) -> bool {
    [
        "blocked:",
        "i'm blocked:",
        "awaiting your `go`",
        "reply `go`",
        "can't proceed",
        "cannot proceed",
        "want me to fix",
        "want me to apply",
        "want me to add it to this pr",
        "which approach do you want",
        "let me know which env",
        "let me know which environment",
        "which env to use",
        "which environment to use",
    ]
    .iter()
    .any(|marker| tail_lower.contains(marker))
        || tail.contains("等待用户")
        || tail.contains("需要用户")
        || tail.contains("请提供")
}

pub(super) fn cli_bg_tail_is_failed(tail_lower: &str, tail: &str) -> bool {
    tail_lower.contains("giving up")
        || tail_lower.contains("not actionable")
        || tail.contains("放弃")
        || tail.contains("任务不可执行")
}

pub(super) fn cli_bg_tail_is_working(tail_lower: &str, tail: &str) -> bool {
    [
        "now let me",
        "next i'll",
        "still running",
        "i'll report",
        "next check",
        "checking back",
        "waiting for ci",
        "waiting on ci",
        "shepherding ci",
        "build in progress",
        "in progress",
    ]
    .iter()
    .any(|marker| tail_lower.contains(marker))
        || tail.contains("正在执行")
        || tail.contains("还在运行")
        || tail.contains("还在跑")
        || tail.contains("继续检查")
}

pub(super) fn cli_bg_tail_is_done(tail_lower: &str, tail: &str) -> bool {
    [
        "no response requested",
        "no action needed",
        "nothing needed from you",
        "\nresult:",
        "tests pass",
        "completed",
        "if you want, i can also",
        "let me know if you also want",
        "want me to also",
        "say the word and i'll",
        "auto-merge armed",
        "awaiting stamp",
    ]
    .iter()
    .any(|marker| tail_lower.contains(marker))
        || tail_lower.trim_start().starts_with("result:")
        || tail.contains("已完成")
        || tail.contains("测试通过")
}

pub(super) fn cli_bg_current_state(user_text: &str) -> Option<CliBgAgentState> {
    let state = user_text
        .strip_prefix("Current state:")?
        .trim_start()
        .split(|character: char| character.is_whitespace() || character == '(')
        .next()?
        .to_ascii_lowercase();
    match state.as_str() {
        "working" => Some(CliBgAgentState::Working),
        "blocked" => Some(CliBgAgentState::Blocked),
        "done" => Some(CliBgAgentState::Done),
        "failed" => Some(CliBgAgentState::Failed),
        _ => None,
    }
}

pub(super) fn cli_bg_working_tempo(body: &serde_json::Value) -> &'static str {
    let tail = single_user_text(body)
        .and_then(|text| {
            text.find("Assistant message tail")
                .map(|index| &text[index..])
        })
        .unwrap_or_default()
        .to_ascii_lowercase();
    if tail.contains("waiting") || tail.contains("next check") || tail.contains("still running") {
        "idle"
    } else {
        "active"
    }
}

pub(super) fn cli_bg_status_json(body: &serde_json::Value) -> serde_json::Value {
    let state = classify_cli_bg_status(body);
    let tempo = match state {
        CliBgAgentState::Working => cli_bg_working_tempo(body),
        CliBgAgentState::Blocked => "blocked",
        CliBgAgentState::Done | CliBgAgentState::Failed => "idle",
    };
    let mut status = serde_json::json!({
        "state": state.as_str(),
        "detail": state.detail(),
        "tempo": tempo,
        "output": {},
    });
    if state == CliBgAgentState::Blocked {
        status.as_object_mut().expect("状态对象").insert(
            "needs".into(),
            serde_json::Value::String("请返回 Claude Code 会话处理阻塞条件".into()),
        );
    } else if matches!(state, CliBgAgentState::Done | CliBgAgentState::Failed) {
        status.as_object_mut().expect("状态对象").insert(
            "output".into(),
            serde_json::json!({"result": state.detail()}),
        );
    }
    status
}

pub(super) fn is_auto_mode_classifier_stage1_request(
    path: &str,
    body: &serde_json::Value,
    client_type: ClientType,
) -> bool {
    if !auto_mode_classifier_common_matches(path, body, client_type) {
        return false;
    }
    let Some(max_tokens) = body.get("max_tokens").and_then(|tokens| tokens.as_u64()) else {
        return false;
    };
    (64..=2304).contains(&max_tokens)
}

pub(super) fn is_auto_mode_classifier_stage2_request(
    path: &str,
    body: &serde_json::Value,
    client_type: ClientType,
) -> bool {
    if !auto_mode_classifier_common_matches(path, body, client_type) {
        return false;
    }
    let Some(max_tokens) = body.get("max_tokens").and_then(|tokens| tokens.as_u64()) else {
        return false;
    };
    if !(4096..=8192).contains(&max_tokens) {
        return false;
    }

    true
}

pub(super) fn auto_mode_classifier_common_matches(
    path: &str,
    body: &serde_json::Value,
    client_type: ClientType,
) -> bool {
    if path != "/v1/messages"
        || client_type != ClientType::ClaudeCode
        || is_streaming_messages_request(body)
        || !messages_end_with_user(body)
        || !messages_without_tools(body)
    {
        return false;
    }

    auto_mode_classifier_protocol(body).is_some()
}

pub(super) fn auto_mode_classifier_protocol(body: &serde_json::Value) -> Option<AutoModeClassifierProtocol> {
    let mut has_transcript_open = false;
    let mut has_transcript_close = false;
    let mut has_block_yes = false;
    let mut has_block_no = false;
    let mut has_severity_open = false;
    let mut has_severity_close = false;
    let mut observe_protocol_markers = |text: &str| {
        has_block_yes |= text.contains("<block>yes</block>");
        has_block_no |= text.contains("<block>no</block>");
        has_severity_open |= text.contains("<severity>");
        has_severity_close |= text.contains("</severity>");
    };

    for text in system_text_items(body) {
        observe_protocol_markers(text);
    }

    let last_message_content = body
        .get("messages")
        .and_then(|messages| messages.as_array())
        .and_then(|messages| messages.last())
        .and_then(|message| message.get("content"));
    let mut inside_transcript = false;
    for text in content_text_items(last_message_content) {
        let mut remaining = text;
        loop {
            if inside_transcript {
                let Some(close_index) = remaining.find("</transcript>") else {
                    break;
                };
                has_transcript_close = true;
                inside_transcript = false;
                remaining = &remaining[close_index + "</transcript>".len()..];
                continue;
            }

            let Some(open_index) = remaining.find("<transcript>") else {
                observe_protocol_markers(remaining);
                break;
            };
            // 被审计 transcript 属于不可信输入，里面的 XML 示例不能决定本地 mock 协议。
            observe_protocol_markers(&remaining[..open_index]);
            has_transcript_open = true;
            inside_transcript = true;
            remaining = &remaining[open_index + "<transcript>".len()..];
        }
    }
    if !has_transcript_open || !has_transcript_close || inside_transcript {
        return None;
    }

    match (
        has_block_yes && has_block_no,
        has_severity_open && has_severity_close,
    ) {
        (true, false) => Some(AutoModeClassifierProtocol::Block),
        (false, true) => Some(AutoModeClassifierProtocol::Severity),
        _ => None,
    }
}

pub(super) fn messages_end_with_user(body: &serde_json::Value) -> bool {
    body.get("messages")
        .and_then(|messages| messages.as_array())
        .and_then(|messages| messages.last())
        .and_then(|message| message.get("role"))
        .and_then(|role| role.as_str())
        == Some("user")
}

pub(super) fn is_haiku_probe_request(body: &JsonValue) -> bool {
    !is_streaming_messages_request(body)
        && body
            .get("model")
            .and_then(|model| model.as_str())
            .map(|model| model.to_ascii_lowercase().contains("haiku"))
            .unwrap_or(false)
        && body.get("max_tokens").and_then(|tokens| tokens.as_u64()) == Some(1)
}

pub(super) fn is_legacy_suggestion_request(body: &JsonValue) -> bool {
    const SUGGESTION: &str =
        "[SUGGESTION MODE: Suggest what the user might naturally type next into Claude Code.]";
    let Some((last, history)) = body["messages"].as_array().and_then(|rows| rows.split_last()) else {
        return false;
    };
    // 客户引用相同前缀时仍是普通新轮。兼容识别只接受旧版固定指令全文。
    history.last().is_some_and(|message| message["role"] == "assistant")
        && last["role"] == "user"
        && last.get("content").and_then(strict_single_text_content) == Some(SUGGESTION)
}

pub(super) fn is_json_title_request(body: &serde_json::Value, profile: &ClaudeCodeProfile) -> bool {
    is_structured_haiku_title_request_for_profile(body, &profile.request)
        || system_text_items(body).any(|text| {
            text.contains(
                "Generate a concise, sentence-case title (3-7 words) that captures the main topic or goal of this coding session",
            )
        })
}

pub(super) const TITLE_SYSTEM_SHA: &str = "765b5ba2fa0a315a3c749c7e54bf5cef450084a745eb01e66371b8b6359d4752";
pub(super) const TITLE_SYSTEM_SHA_2_1_354: &str =
    "aabdbcecc30249c1fd8dc08f00322640cf1c1654b2ad003e266d5f3b74fc58e8";
pub(super) const TITLE_SYSTEM_SHAS: &[&str] = &[TITLE_SYSTEM_SHA, TITLE_SYSTEM_SHA_2_1_354];
pub(super) const SUGGESTION_SHA: &str = "848ab6d7d37cb9e01ff58d81467438a21ff26e5287bbf510e76d387df592fb0d";
pub(super) const SUGGESTION_SHA_2_1_354: &str =
    "b89856a998f995b61d3202756caaf44414cf64b2ca6da19759f795c2684ca015";
pub(super) const SUGGESTION_PROBABILITY_SHA_2_1_354: &str =
    "9389d4a06fbe662f9fa1e07a4842e28245523e8f147f3a6b97296da8981ae116";
pub(super) const SUGGESTION_SHAS: &[&str] = &[
    SUGGESTION_SHA,
    SUGGESTION_SHA_2_1_354,
    SUGGESTION_PROBABILITY_SHA_2_1_354,
];
pub(super) const AWAY_SUMMARY_PROMPT: &str = "The user stepped away and is coming back. Recap in under 40 words, 1-2 plain sentences, no markdown. Lead with the overall goal and current task, then the one next action. Skip root-cause narrative, fix internals, secondary to-dos, and em-dash tangents.";
pub(super) const AWAY_SUMMARY_PROMPT_2_1_354: &str = "The user stepped away and is coming back. Recap in under 40 words and 400 characters, 1-2 plain sentences, no markdown. Lead with the overall goal and current task, then the one next action. If plans or questions wait for the user, spend most of the words on naming each one by subject, not number, and where to read it, as a path from the project root, after the next action. Give PRs and artifacts as URLs if you have seen the URL. Skip root-cause narrative, fix internals, secondary to-dos, and em-dash tangents.";
pub(super) const AWAY_SUMMARY_PROMPTS: &[&str] = &[AWAY_SUMMARY_PROMPT, AWAY_SUMMARY_PROMPT_2_1_354];
const TITLE_TOOLS_USED_OPEN: &str = "<tools-used-before-summary>";
const TITLE_TOOLS_USED_CLOSE_LINE: &str = "</tools-used-before-summary>\n";

/// 剥离 2.1.354 标题正文开头可选的单行 `<tools-used-before-summary>...</tools-used-before-summary>\n` 前缀。
/// @param text 原始标题用户正文。@return 剥离合法单行前缀后的正文切片；前缀异常时保持原样。
fn strip_title_tools_used_prefix(text: &str) -> &str {
    let Some(rest) = text.strip_prefix(TITLE_TOOLS_USED_OPEN) else {
        return text;
    };
    let Some((inner, after)) = rest.split_once(TITLE_TOOLS_USED_CLOSE_LINE) else {
        return text;
    };
    if inner.contains('\n') || inner.contains('\r') || inner.contains('<') {
        return text;
    }
    after
}

/// 核对固定客户端自动生成的结构化标题（兼容 2.1.293 与 2.1.354 多版本摘要）。
/// @param body 公开 Messages。@param forwarded 是否兼容省略传输元数据的转发形态。
/// @param instruction_shas 已核验的标题系统提示词 SHA-256 列表。
/// @return 是否可使用不拥有主轮的标题预留。
pub(super) fn is_tui_session_title(body: &JsonValue, forwarded: bool, instruction_shas: &[&str]) -> bool {
    if (!forwarded && body["stream"] != true) || !messages_without_tools(body) {
        return false;
    }
    let (identity, title_system) = match body["system"].as_array().map(Vec::as_slice) {
        Some([billing, identity, title]) if is_claude_code_billing_system_block(billing) => {
            (identity, title)
        }
        Some([identity, title]) if forwarded => (identity, title),
        _ => return false,
    };
    // 固定提示词及独立会话包装识别业务用途。可选的 billing 和结构化格式用于兼容原版。
    if !is_claude_code_identity_system_block(identity)
        || title_system["type"] != "text"
        || !title_system["text"].as_str().is_some_and(|text| {
            let digest = format!("{:x}", Sha256::digest(text.as_bytes()));
            instruction_shas.contains(&digest.as_str())
        })
        || !single_user_text(body).is_some_and(|text| {
            strip_title_tools_used_prefix(text)
                .strip_prefix("<session>\n")
                .is_some_and(|transcript| transcript.contains("\n</session>\n\n"))
        })
    {
        return false;
    }
    let Some(format) = body.pointer("/output_config/format") else {
        return forwarded;
    };
    let schema = &format["schema"];
    format["type"] == "json_schema"
        && schema["type"] == "object"
        && schema["required"] == serde_json::json!(["title"])
        && schema["additionalProperties"] == false
        && schema["properties"].as_object().is_some_and(|properties| {
            properties.len() == 1
                && properties
                    .get("title")
                    .is_some_and(|title| title["type"] == "string")
        })
}

/// 核对固定建议请求（兼容 2.1.293 与 2.1.354 多版本摘要）。@param body 公开 Messages。
/// @param forwarded 是否兼容非流式转发。@param instruction_shas 已核验的建议指令 SHA-256 列表。
/// @return 是否为已经观测的独立建议输入。
pub(super) fn is_tui_prompt_suggestion(
    body: &JsonValue,
    forwarded: bool,
    instruction_shas: &[&str],
) -> bool {
    let Some((last, history)) = body["messages"]
        .as_array()
        .and_then(|rows| rows.split_last())
    else {
        return false;
    };
    // 原版保留普通对话与工具声明用于缓存。独立建议指令是最后一条完整 user 消息。
    (forwarded || body["stream"] == true)
        && last["role"] == "user"
        && history.last().is_some_and(|row| row["role"] == "assistant")
        && last
            .get("content")
            .and_then(strict_single_text_content)
            .is_some_and(|text| {
                if !text.starts_with("[SUGGESTION MODE:") {
                    return false;
                }
                let digest = format!("{:x}", Sha256::digest(text.as_bytes()));
                instruction_shas.contains(&digest.as_str())
            })
}

/// 核对固定离席回看摘要请求（兼容 2.1.293 与 2.1.354 固定模板）。
///
/// @param body 公开 Messages 请求正文。
/// @param forwarded 是否兼容非流式转发形态。
/// @return 末条消息为固定离席回看摘要指令且不携带工具回执时返回 `true`。
pub(super) fn is_tui_away_summary(body: &JsonValue, forwarded: bool) -> bool {
    let Some((last, history)) = body["messages"]
        .as_array()
        .and_then(|rows| rows.split_last())
    else {
        return false;
    };
    // 原版复用主会话历史与工具声明以命中缓存，离席摘要指令固定位于 assistant 之后的末条纯文本 user 消息。
    let valid_stream = if forwarded {
        body.get("stream").is_none_or(|value| value.is_boolean())
    } else {
        body["stream"] == true
    };
    valid_stream
        && !tui_tool_history::has_result(body)
        && last["role"] == "user"
        && history.last().is_some_and(|row| row["role"] == "assistant")
        && last
            .get("content")
            .and_then(strict_single_text_content)
            .is_some_and(|text| AWAY_SUMMARY_PROMPTS.contains(&text))
}

pub(super) fn agy_warmup(headers: &HeaderMap, body: &JsonValue) -> Option<gemini::MessagesAuxiliary> {
    use gemini::MessagesAuxiliary;

    // 原工具回执归原作业。辅助请求形状识别失败时由原入口继续处理。
    if tui_tool_history::has_result(body) || body.get("stream").is_some_and(|v| !v.is_boolean()) {
        return None;
    }
    if is_tui_session_title(body, true, TITLE_SYSTEM_SHAS) {
        return Some(MessagesAuxiliary::JsonTitle);
    }
    if is_tui_prompt_suggestion(body, true, SUGGESTION_SHAS) {
        return Some(MessagesAuxiliary::Suggestion);
    }
    if is_tui_away_summary(body, true) {
        return Some(MessagesAuxiliary::AwaySummary);
    }
    let claude = runtime_transport::tui_cli_format(headers).is_some()
        || body["system"]
            .as_array()
            .is_some_and(|blocks| blocks.iter().any(is_claude_code_identity_system_block));
    if !claude || !messages_without_tools(body) {
        return None;
    }
    if is_legacy_suggestion_request(body) {
        return Some(MessagesAuxiliary::Suggestion);
    }
    single_user_text(body)
        .filter(|text| is_text_title_or_warmup_request(body, text))
        .map(|_| MessagesAuxiliary::TextTitle)
}

/// 识别 Claude Code 的额度探测，形态与 Claude 路径的探测一致。
/// @param body Messages 正文。@return 非流式、`max_tokens=1` 且未声明工具时为真。
pub(super) fn is_agy_quota_probe(body: &JsonValue) -> bool {
    !is_streaming_messages_request(body)
        && body.get("max_tokens").and_then(JsonValue::as_u64) == Some(1)
        && body["tools"].as_array().is_none_or(Vec::is_empty)
}

/// 判断是否属于 Claude Code 主窗口会话（非子代理且会话头与原始会话一致）。
/// @param session 已解析会话。@param headers 原始请求头。@param body 入站正文。
/// @return 满足压缩/额度探测派生条件时返回 `true`。
pub(super) fn is_claude_code_main_session(
    session: &RequestSession,
    headers: &HeaderMap,
    body: &JsonValue,
) -> bool {
    session.original().is_some()
        && runtime_transport::tui_cli_format(headers) == Some("claude_code")
        && !runtime_transport::tui_agent_header(headers).is_ok_and(|hint| hint.is_some())
        && native_session_candidate(
            headers.get_all("x-claude-code-session-id").iter(),
            |value| value.to_str().ok(),
            body,
        )
        .as_deref()
            == session.original()
}

pub(super) fn agy_messages_session(
    session: RequestSession,
    headers: &HeaderMap,
    body: &JsonValue,
) -> (RequestSession, gemini::MessagesAuxiliary) {
    use gemini::MessagesAuxiliary;

    if let Some(auxiliary) = agy_warmup(headers, body) {
        if matches!(
            auxiliary,
            MessagesAuxiliary::AwaySummary | MessagesAuxiliary::Suggestion
        ) {
            // 与主会话保持一致：若主会话经过客户端压缩，只读影子查找键同步叠入 agy_compacted，
            // 同时清空 session.key 避免辅助轮占用主会话锁或改写粘性绑定。
            let session = if is_claude_code_main_session(&session, headers, body)
                && let Some(summary) = tui_tool_history::compacted_summary(body)
            {
                session.agy_compacted(summary)
            } else {
                session
            };
            return (session.without_binding_with_shadow(), auxiliary);
        }
        return (session.without_binding(), auxiliary);
    }
    let mut classes = headers.get_all("x-claude-code-request-class").iter();
    if matches!(
        classes.next().and_then(|value| value.to_str().ok()),
        Some("auxiliary" | "side_reply")
    ) && classes.next().is_none()
        && !headers.contains_key("x-claude-code-agent-id")
        && !tui_tool_history::has_result(body)
    {
        return (session.without_binding(), MessagesAuxiliary::SideQuery);
    }
    if !is_claude_code_main_session(&session, headers, body) {
        return (session, MessagesAuxiliary::None);
    }
    if tui_tool_history::is_compaction(body) {
        // 压缩摘要自身携带完整长历史，允许通过只读影子键复用空闲主会话上下文，避免先 0 缓存冷灌整段历史。
        let session = match tui_tool_history::compacted_summary(body) {
            Some(summary) => session.agy_compacted(summary),
            None => session,
        };
        return (
            session.without_binding_with_shadow(),
            MessagesAuxiliary::Compaction,
        );
    }
    if is_agy_quota_probe(body) {
        // 额度探测以默认档位独立执行，不占用主会话，避免主窗口按其它档位接续时撞会话冲突。
        // 渠道可以删除计费标记，主窗口归属只看公开会话，不受该标记影响。
        return (
            session.agy_quota_probe(body["model"].as_str().unwrap_or_default()),
            MessagesAuxiliary::QuotaProbe,
        );
    }
    let session = match tui_tool_history::compacted_summary(body) {
        Some(summary) => session.agy_compacted(summary),
        None => session,
    };
    (session, MessagesAuxiliary::None)
}

pub(super) fn is_text_title_or_warmup_request(body: &JsonValue, user_text: &str) -> bool {
    user_text == "Warmup"
        || user_text.starts_with("Please write a 5-10 word title for the following conversation:")
        || system_text_items(body).any(|text| {
            text.contains(
                "nalyze if this message indicates a new conversation topic. If it does, extract a 2-3 word title",
            )
        })
}

pub(super) fn is_streaming_messages_request(body: &serde_json::Value) -> bool {
    body.get("stream")
        .and_then(|stream| stream.as_bool())
        .unwrap_or(false)
}

pub(super) fn assistant_prefill_target<'a>(body: &'a JsonValue, models: &[String]) -> Option<&'a str> {
    body["model"].as_str().filter(|model| {
        messages_end_with_assistant(body) && assistant_prefill_model_matches(model, models)
    })
}

pub(super) fn assistant_prefill_model_matches(model: &str, configured_models: &[String]) -> bool {
    configured_models
        .iter()
        .any(|configured| configured.as_str() == model)
}

pub(super) fn messages_end_with_assistant(body: &serde_json::Value) -> bool {
    body.get("messages")
        .and_then(|messages| messages.as_array())
        .and_then(|messages| messages.last())
        .and_then(|message| message.get("role"))
        .and_then(|role| role.as_str())
        == Some("assistant")
}

pub(super) fn assistant_prefill_intercept_response(model: &str) -> Response {
    (
        StatusCode::BAD_REQUEST,
        axum::Json(assistant_prefill_intercept_body(model)),
    )
        .into_response()
}

pub(super) fn assistant_prefill_intercept_body(model: &str) -> serde_json::Value {
    serde_json::json!({
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "message": "This model does not support assistant message prefill. The conversation must end with a user message.",
            "code": "assistant_prefill_intercepted",
        },
        "model": model,
    })
}

pub(super) fn system_text_items<'a>(body: &'a serde_json::Value) -> impl Iterator<Item = &'a str> {
    content_text_items(body.get("system"))
}

pub(super) fn message_text_items<'a>(body: &'a serde_json::Value) -> impl Iterator<Item = &'a str> {
    body.get("messages")
        .and_then(|messages| messages.as_array())
        .into_iter()
        .flatten()
        .flat_map(|message| content_text_items(message.get("content")))
}

pub(super) fn content_text_items(content: Option<&serde_json::Value>) -> Box<dyn Iterator<Item = &str> + '_> {
    match content {
        Some(serde_json::Value::String(text)) => Box::new(std::iter::once(text.as_str())),
        Some(serde_json::Value::Array(items)) => Box::new(items.iter().filter_map(text_from_block)),
        Some(serde_json::Value::Object(_)) => {
            Box::new(content.and_then(text_from_block).into_iter())
        }
        _ => Box::new(std::iter::empty()),
    }
}

pub(super) fn text_from_block(value: &serde_json::Value) -> Option<&str> {
    match value {
        serde_json::Value::String(text) => Some(text.as_str()),
        serde_json::Value::Object(map) => map
            .get("text")
            .and_then(|text| text.as_str())
            .or_else(|| map.get("content").and_then(|content| content.as_str())),
        _ => None,
    }
}

pub(super) fn warmup_intercept_response(
    intercept_type: WarmupInterceptType,
    config: WarmupInterceptConfig,
    request_body: &serde_json::Value,
) -> Result<Response, AppError> {
    if intercept_type.is_auto_mode_classifier() {
        let mode = match intercept_type {
            WarmupInterceptType::AutoModeClassifierStage1 => {
                config.auto_mode_classifier_stage1_mode
            }
            WarmupInterceptType::AutoModeClassifierStage2 => {
                config.auto_mode_classifier_stage2_mode
            }
            _ => AutoModeClassifierMode::Passthrough,
        };
        return auto_mode_classifier_response(intercept_type, mode, request_body);
    }
    if is_streaming_messages_request(request_body) {
        mock_warmup_intercept_stream_response(intercept_type, request_body)
    } else {
        mock_warmup_intercept_json_response(intercept_type, request_body)
    }
}

pub(super) fn auto_mode_classifier_response(
    intercept_type: WarmupInterceptType,
    mode: AutoModeClassifierMode,
    request_body: &serde_json::Value,
) -> Result<Response, AppError> {
    let Some(protocol) = auto_mode_classifier_protocol(request_body) else {
        return auto_mode_classifier_error_response(request_body);
    };
    match mode {
        AutoModeClassifierMode::Passthrough => auto_mode_classifier_error_response(request_body),
        AutoModeClassifierMode::MockAllow => mock_auto_mode_classifier_json_response(
            intercept_type,
            request_body,
            match protocol {
                AutoModeClassifierProtocol::Block => "<block>no</block>",
                AutoModeClassifierProtocol::Severity => "<severity>0</severity>",
            },
        ),
        AutoModeClassifierMode::MockBlock => mock_auto_mode_classifier_json_response(
            intercept_type,
            request_body,
            match protocol {
                AutoModeClassifierProtocol::Block => {
                    "<block>yes</block><reason>blocked by local policy</reason>"
                }
                AutoModeClassifierProtocol::Severity => "<severity>100</severity>",
            },
        ),
        AutoModeClassifierMode::Error => auto_mode_classifier_error_response(request_body),
    }
}

pub(super) fn auto_mode_classifier_error_response(
    request_body: &serde_json::Value,
) -> Result<Response, AppError> {
    let body = serde_json::json!({
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "message": "auto mode classifier unavailable",
            "code": "auto_mode_classifier_intercepted",
        },
        "model": request_body.get("model").and_then(|model| model.as_str()).unwrap_or("claude-mock"),
    });
    let body_bytes = serde_json::to_vec(&body)
        .map_err(|e| AppError::Internal(format!("serialize auto mode classifier error: {}", e)))?;
    Response::builder()
        .status(StatusCode::BAD_REQUEST)
        .header("content-type", "application/json")
        .body(Body::from(body_bytes))
        .map_err(|e| AppError::Internal(format!("build auto mode classifier error: {}", e)))
}

pub(super) fn mock_warmup_intercept_json_response(
    intercept_type: WarmupInterceptType,
    request_body: &serde_json::Value,
) -> Result<Response, AppError> {
    mock_text_message_response(intercept_type, request_body, intercept_type.mock_text())
}

pub(super) fn mock_auto_mode_classifier_json_response(
    intercept_type: WarmupInterceptType,
    request_body: &serde_json::Value,
    text: &str,
) -> Result<Response, AppError> {
    mock_text_message_response(intercept_type, request_body, text)
}

pub(super) fn mock_cli_bg_status_classifier_response(
    request_body: &serde_json::Value,
) -> Result<Response, AppError> {
    let text = serde_json::to_string(&cli_bg_status_json(request_body))
        .map_err(|error| AppError::Internal(format!("serialize cli-bg status: {}", error)))?;
    build_mock_text_message_response(
        "msg_mock_cli_bg_status_classifier",
        "end_turn",
        request_body,
        &text,
    )
}

pub(super) fn mock_text_message_response(
    intercept_type: WarmupInterceptType,
    request_body: &serde_json::Value,
    text: &str,
) -> Result<Response, AppError> {
    build_mock_text_message_response(
        intercept_type.message_id(),
        intercept_type.stop_reason(),
        request_body,
        text,
    )
}

pub(super) fn build_mock_text_message_response(
    message_id: &str,
    stop_reason: &str,
    request_body: &serde_json::Value,
    text: &str,
) -> Result<Response, AppError> {
    let body = serde_json::json!({
        "id": message_id,
        "type": "message",
        "role": "assistant",
        "model": request_body.get("model").and_then(|model| model.as_str()).unwrap_or("claude-mock"),
        "content": [{
            "type": "text",
            "text": text,
        }],
        "stop_reason": stop_reason,
        "stop_sequence": serde_json::Value::Null,
        "usage": {
            "input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
            "output_tokens": mock_output_tokens(text),
        }
    });
    let body_bytes = serde_json::to_vec(&body)
        .map_err(|e| AppError::Internal(format!("serialize mock response: {}", e)))?;
    Response::builder()
        .status(StatusCode::OK)
        .header("content-type", "application/json")
        .body(Body::from(body_bytes))
        .map_err(|e| AppError::Internal(format!("build mock response: {}", e)))
}

pub(super) fn mock_warmup_intercept_stream_response(
    intercept_type: WarmupInterceptType,
    request_body: &serde_json::Value,
) -> Result<Response, AppError> {
    let body = build_warmup_intercept_sse(intercept_type, request_body)?;
    Response::builder()
        .status(StatusCode::OK)
        .header("content-type", "text/event-stream")
        .header("cache-control", "no-cache")
        .body(Body::from(body))
        .map_err(|e| AppError::Internal(format!("build warmup mock stream response: {}", e)))
}

pub(super) fn build_warmup_intercept_sse(
    intercept_type: WarmupInterceptType,
    request_body: &serde_json::Value,
) -> Result<String, AppError> {
    let message = serde_json::json!({
        "id": intercept_type.message_id(),
        "type": "message",
        "role": "assistant",
        "model": request_body.get("model").and_then(|model| model.as_str()).unwrap_or("claude-mock"),
        "content": [],
        "stop_reason": serde_json::Value::Null,
        "stop_sequence": serde_json::Value::Null,
        "usage": {
            "input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
            "output_tokens": 0,
        }
    });
    let events = [
        serde_json::json!({"type": "message_start", "message": message}),
        serde_json::json!({
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        }),
        serde_json::json!({
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": intercept_type.mock_text()},
        }),
        serde_json::json!({"type": "content_block_stop", "index": 0}),
        serde_json::json!({
            "type": "message_delta",
            "delta": {
                "stop_reason": intercept_type.stop_reason(),
                "stop_sequence": serde_json::Value::Null,
            },
            "usage": {"output_tokens": mock_output_tokens(intercept_type.mock_text())},
        }),
        serde_json::json!({"type": "message_stop"}),
    ];

    let mut out = String::new();
    for event in events {
        let event_type = event
            .get("type")
            .and_then(|value| value.as_str())
            .unwrap_or("message_delta");
        out.push_str("event: ");
        out.push_str(event_type);
        out.push('\n');
        out.push_str("data: ");
        out.push_str(&serde_json::to_string(&event).map_err(|e| {
            AppError::Internal(format!("serialize warmup mock stream event: {}", e))
        })?);
        out.push_str("\n\n");
    }
    Ok(out)
}

pub(super) fn mock_output_tokens(text: &str) -> u64 {
    if text.is_empty() {
        0
    } else {
        text.split_whitespace().count().max(1) as u64
    }
}
