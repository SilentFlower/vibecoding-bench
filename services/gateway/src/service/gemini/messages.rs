//! Anthropic Messages 与现有 AGY Gemini 执行边界的双向转换。

use std::borrow::Cow;
use std::collections::HashMap;
use std::fmt::Write;
use std::io::{Error as IoError, copy, sink};
use std::mem::{replace, take};

use axum::Json;
use axum::body::{Body, Bytes};
use axum::http::{HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use base64::alphabet;
use base64::engine::DecodePaddingMode;
use base64::engine::general_purpose::{GeneralPurpose, GeneralPurposeConfig};
use base64::read::DecoderReader;
use futures_util::{Stream, StreamExt, stream};
use serde_json::{Map, Value, json};
use uuid::Uuid;

use crate::error::AppError;
use crate::model::account::AgyClientExtensions;
use crate::service::agent_summary::{describe_action, observer_summary_previous, summary_previous};
use crate::service::tui_tool_history::compacted_summary;

use super::websearch::SEARCH_TOOL;
use super::{
    AGY_IMAGE_MIME_TYPES, AGY_VIDEO_MIME_TYPES, gemini_thinking_budget_tier,
    gemini_thinking_level_tier, prompt_blocked,
};

const IMAGE_BASE64: GeneralPurpose = GeneralPurpose::new(
    &alphabet::STANDARD,
    GeneralPurposeConfig::new().with_decode_padding_mode(DecodePaddingMode::Indifferent),
);
const USER_PROMPT_SUBMIT_CONTEXT_PREFIX: &str = "UserPromptSubmit hook additional context: ";
fn invalid(message: &str) -> AppError {
    AppError::BadRequest(message.into())
}

fn text(value: &Value) -> Result<&str, AppError> {
    value
        .as_str()
        .ok_or_else(|| invalid("Messages 文本字段无效"))
}

fn required_name(value: &Value) -> Result<&str, AppError> {
    text(value).and_then(|name| {
        if name.is_empty() {
            Err(invalid("Messages 工具名或调用 ID 为空"))
        } else {
            Ok(name)
        }
    })
}

fn system_parts(value: &Value) -> Result<Vec<Value>, AppError> {
    if let Some(value) = value.as_str() {
        return Ok(vec![json!({"text": value})]);
    }
    value
        .as_array()
        .ok_or_else(|| invalid("Messages 系统提示无效"))?
        .iter()
        .map(|block| {
            if block["type"] != "text" {
                return Err(invalid("Messages 系统提示只支持文本"));
            }
            Ok(json!({"text": text(&block["text"])?}))
        })
        .collect()
}

/// 消息级系统文本在旧投影中的位置。只记录下标，不从自由文本猜测系统词来源。
enum ExtensionSource {
    System(usize),
    Turn(usize),
}

/// 同一用户轮的消息级系统文本。原三档只使用已合入用户消息的区间。
pub(super) struct TurnSystemContext {
    /// 以模型回复计轮，相邻用户行拆分时仍保持稳定。
    pub(super) turn: usize,
    pub(super) message: usize,
    pub(super) start: usize,
    pub(super) end: usize,
    /// 会话开头的扩展可以随 AGY 检查点恢复，客户端主动压缩后可能排在摘要之后。
    session_start: bool,
    sources: Vec<ExtensionSource>,
}

/// 只承认客户端完整的数字标签，普通正文对标签的引用仍是原文。
fn token_count(value: &str) -> bool {
    let digits = value.strip_suffix(" tokens left").unwrap_or(value).trim();
    !digits.is_empty() && digits.bytes().all(|b| b.is_ascii_digit())
}

fn token_budget_line(line: &str) -> bool {
    line.strip_prefix("<total_tokens>")
        .and_then(|text| text.strip_suffix("</total_tokens>"))
        .is_some_and(token_count)
}

/// 将模型名、精确型号（含 2.1.354 短格式 `You are powered by the model <id>.`）和可选知识截止时间作为一个完整的客户端声明处理。
/// @param line 不含换行符的单行正文。@return 命中客户端模型身份声明行时为真。
fn model_identity_line(line: &str) -> bool {
    let Some(body) = line.strip_suffix('.') else {
        return false;
    };
    if let Some((name, detail)) = body
        .strip_prefix("You are powered by the model named ")
        .and_then(|rest| rest.split_once(". The exact model ID is "))
    {
        let model = detail
            .split_once(". Assistant knowledge cutoff is ")
            .map_or(detail, |(id, _)| id);
        return !name.is_empty() && !model.is_empty() && !model.contains(char::is_whitespace);
    }
    if let Some(detail) = body.strip_prefix("You are powered by the model ") {
        let model = detail
            .split_once(". Assistant knowledge cutoff is ")
            .map_or(detail, |(id, _)| id);
        return !model.is_empty() && !model.contains(char::is_whitespace);
    }
    false
}

/// AGY V2 默认省略的 Claude Code 专属内置辅助技能名称。
const BUILTIN_CLAUDE_SKILLS: [&str; 3] = ["update-config", "keybindings-help", "claude-api"];
const SKILL_LIST_PREFIX: &str = "The following skills are ";
const SKILL_LIST_ALSO_PREFIX: &str = "The following skills are also ";
const SKILL_LIST_DIRECT_BODY: &str = "available for use with the Skill tool";
const SKILL_LIST_CODE_MODE_BODY: &str = "available; a script loads one with `await tools.Skill({skill: \"name\"})`, and its instructions arrive as a message right after the script's result";
const SKILL_LIST_INCREMENTAL_SUFFIX: &str =
    ". This list adds to the skills listed earlier in this conversation and is not the full list:";

/// 识别 Claude Code 2.1.293–2.1.354 的技能清单标题行（含增量补充与 Code Mode 变体）。
/// @param line 不含换行符的单行正文。@return 命中官方技能清单标题时为真。
fn is_skill_list_header(line: &str) -> bool {
    let Some(rest) = line
        .strip_prefix(SKILL_LIST_ALSO_PREFIX)
        .or_else(|| line.strip_prefix(SKILL_LIST_PREFIX))
    else {
        return false;
    };
    let Some(tail) = rest
        .strip_prefix(SKILL_LIST_DIRECT_BODY)
        .or_else(|| rest.strip_prefix(SKILL_LIST_CODE_MODE_BODY))
    else {
        return false;
    };
    tail == ":" || tail == SKILL_LIST_INCREMENTAL_SUFFIX
}

/// 识别技能清单中的指定内置辅助技能条目，仅匹配精确名称前缀。
/// @param line 不含换行符的单行正文。@return 命中默认省略的三项内置技能时为真。
fn builtin_claude_skill_line(line: &str) -> bool {
    let Some(rest) = line.strip_prefix("- ") else {
        return false;
    };
    BUILTIN_CLAUDE_SKILLS.iter().any(|name| {
        rest.strip_prefix(name)
            .is_some_and(|after| after.starts_with(':'))
    })
}

/// 识别技能条目内无空行的多行描述续行（如 Claude Code 2.1.354 `claude-api` 的 `TRIGGER`/`SKIP` 行）。
/// 排除空行、新条目、标题、围栏、标签边界与 Hook 前缀，避免误吞清单之后的独立区块。
/// @param line 不含换行符的单行正文。@return 可归属当前技能条目的续行时为真。
fn is_skill_continuation_line(line: &str) -> bool {
    let trimmed = line.trim_start();
    !trimmed.is_empty()
        && !line.starts_with("- ")
        && !trimmed.starts_with('#')
        && !trimmed.starts_with("```")
        && !trimmed.starts_with("~~~")
        && !line.starts_with(USER_PROMPT_SUBMIT_CONTEXT_PREFIX)
        && !is_skill_list_header(line)
        && !(trimmed.starts_with('<') && trimmed.trim_end().ends_with('>'))
}

/// 预判当前技能清单是否全部命中待省略内置项，避免删光后残留孤立标题行。
/// @param ahead 标题行之后的剩余行迭代器副本。@return 至少有一项且全部待省略时为真。
fn skill_list_all_omitted(mut ahead: std::iter::Peekable<std::str::SplitInclusive<'_, char>>) -> bool {
    let mut saw_item = false;
    let mut allow_blank = true;
    for next in ahead.by_ref() {
        let content = next.trim_end_matches(['\r', '\n']);
        if content.is_empty() {
            if allow_blank {
                allow_blank = false;
                continue;
            }
            break;
        }
        if !content.starts_with("- ") {
            if saw_item && is_skill_continuation_line(content) {
                continue;
            }
            break;
        }
        allow_blank = false;
        saw_item = true;
        if !builtin_claude_skill_line(content) {
            return false;
        }
    }
    saw_item
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum SkillListState {
    None,
    /// 刚看到技能列表标题，允许紧跟一个空白分隔行再出现 `- ` 条目。
    Header,
    /// 标题后已跳过一个空白分隔行，等待首个 `- ` 条目。
    HeaderAfterBlank,
    /// 正在扫描保留的技能条目（含其无空行的多行描述续行）。
    KeepItem,
    /// 正在跳过待省略的内置技能条目（连同无空行的多行描述续行一并跳过）。
    OmitItem,
}

/// 用同一次扫描识别客户端独立段落和检查点边界，避免把 Hook 示例中的标签误当作分隔符。
/// @param text 消息级原文。@param stable 当前分片是否属于会话开头。@param options 账号选择。
/// @param fragments 按实际交付顺序接收稳定部分和当轮部分。
fn append_extension_text<'a>(
    text: &'a str,
    mut stable: bool,
    options: AgyClientExtensions,
    fragments: &mut Vec<(bool, Cow<'a, str>)>,
) {
    let mut filtered: Option<String> = None;
    let mut start = 0;
    let mut offset = 0;
    let mut paragraph = true;
    let mut fence: Option<&str> = None;
    let mut skill_list = SkillListState::None;
    let mut lines = text.split_inclusive('\n').peekable();
    let mut push = |stable, fragment: Cow<'a, str>| {
        if !fragment.trim().is_empty() {
            fragments.push((stable, fragment));
        }
    };
    while let Some(line) = lines.next() {
        let content = line.trim_end_matches(['\r', '\n']);
        let code = content
            .strip_prefix("SessionStart hook additional context: ")
            .unwrap_or(content)
            .trim_start();
        let in_code = fence.is_some();
        if let Some(marker) = fence {
            if code.starts_with(marker)
                && code.trim_end().bytes().all(|b| b == marker.as_bytes()[0])
            {
                fence = None;
            }
        } else if code.starts_with("```") || code.starts_with("~~~") {
            let count = code
                .bytes()
                .take_while(|b| *b == code.as_bytes()[0])
                .count();
            fence = Some(&code[..count]);
        }
        // 2.1.293 的自动提示独占一段。提交 Hook 后面的文本归用户脚本，包括其中的同名段落。
        let isolated = !in_code
            && paragraph
            && lines
                .peek()
                .is_none_or(|next| matches!(*next, "\n" | "\r\n"));
        let budget = isolated && token_budget_line(content);
        let hook = !in_code && content.starts_with(USER_PROMPT_SUBMIT_CONTEXT_PREFIX);
        if stable && (budget || hook) {
            push(
                true,
                filtered
                    .take()
                    .map_or_else(|| Cow::Borrowed(&text[start..offset]), Cow::Owned),
            );
            stable = false;
            start = offset;
        }
        if hook {
            if let Some(value) = &mut filtered {
                value.push_str(&text[offset..]);
            }
            break;
        }
        if in_code || fence.is_some() {
            skill_list = SkillListState::None;
        } else if is_skill_list_header(content) {
            if !options.builtin_claude_skills && skill_list_all_omitted(lines.clone()) {
                // 清单里只有被省略的内置技能时，一并跳过标题、各条目续行及自带分隔空行。
                filtered.get_or_insert_with(|| text[start..offset].to_owned());
                offset += line.len();
                let mut allow_blank = true;
                let mut saw_item = false;
                while let Some(next) = lines.peek() {
                    let next_content = next.trim_end_matches(['\r', '\n']);
                    if next_content.is_empty() {
                        offset += lines.next().unwrap().len();
                        if allow_blank {
                            allow_blank = false;
                            continue;
                        }
                        break;
                    }
                    if !next_content.starts_with("- ") {
                        if saw_item && is_skill_continuation_line(next_content) {
                            offset += lines.next().unwrap().len();
                            continue;
                        }
                        break;
                    }
                    allow_blank = false;
                    saw_item = true;
                    offset += lines.next().unwrap().len();
                }
                paragraph = true;
                skill_list = SkillListState::None;
                continue;
            }
            skill_list = SkillListState::Header;
        } else if skill_list != SkillListState::None {
            if content.starts_with("- ") {
                if !options.builtin_claude_skills && builtin_claude_skill_line(content) {
                    skill_list = SkillListState::OmitItem;
                    filtered.get_or_insert_with(|| text[start..offset].to_owned());
                    offset += line.len();
                    paragraph = false;
                    continue;
                }
                skill_list = SkillListState::KeepItem;
            } else if content.is_empty() && skill_list == SkillListState::Header {
                skill_list = SkillListState::HeaderAfterBlank;
            } else if skill_list == SkillListState::OmitItem
                && is_skill_continuation_line(content)
            {
                // 2.1.354 的 claude-api 描述拆为多行（TRIGGER/SKIP 续行不带 `- `），须随首行一并移除，避免粘到上一条技能。
                offset += line.len();
                paragraph = false;
                continue;
            } else if skill_list == SkillListState::KeepItem
                && is_skill_continuation_line(content)
            {
                // 保留技能的多行描述续行期间保持列表态，避免后续内置技能漏过滤。
            } else {
                skill_list = SkillListState::None;
            }
        }
        paragraph = content.is_empty();
        if budget && !options.token_budget
            || isolated && !options.model_identity && model_identity_line(content)
        {
            filtered.get_or_insert_with(|| text[start..offset].to_owned());
            // 仅带走自动段落自己的空白分隔行，原文中的 CRLF 保持不变。
            if let Some(separator) = lines.next() {
                offset += separator.len();
            }
            paragraph = true;
        } else if let Some(value) = &mut filtered {
            value.push_str(line);
        }
        offset += line.len();
    }
    push(
        stable,
        filtered.map_or_else(|| Cow::Borrowed(&text[start..]), Cow::Owned),
    );
}

/// 客户端把署名提醒作为单独的用户分片发送。仅识别独立的生成模板，避免截断项目规则和用户提问。
/// @param part Messages 用户分片。@param options 原账号选择。@return 需要省略的完整提醒。
pub(super) fn omit_client_reminder(part: &Value, options: AgyClientExtensions) -> bool {
    let Some(body) = part["text"].as_str().and_then(|text| {
        text.trim()
            .strip_prefix("<system-reminder>")?
            .strip_suffix("</system-reminder>")
    }) else {
        return false;
    };
    let body = body.trim();
    if !options.token_budget && token_budget_line(body) {
        return true;
    }
    !options.git_attribution
        && body.starts_with("Attribution for git commits and pull requests you create from here on (this replaces Claude Code's own earlier attribution guidance")
        && !body.contains("</system-reminder>")
        && body.lines().any(|line| matches!(line, "- End git commit messages with:" | "- End pull request descriptions with:"))
}

impl TurnSystemContext {
    /// 按原消息顺序筛选扩展文本。@param body 原始转换结果。@param options 账号选择。
    /// @return 可随检查点恢复的标记和非空分片。
    pub(super) fn extensions<'a>(
        &self,
        body: &'a Value,
        options: AgyClientExtensions,
    ) -> Vec<(bool, Cow<'a, str>)> {
        let mut fragments = Vec::new();
        for source in &self.sources {
            let part = match *source {
                ExtensionSource::System(index) => &body["systemInstruction"]["parts"][index],
                ExtensionSource::Turn(offset) => {
                    &body["contents"][self.message]["parts"][self.start + offset]
                }
            };
            let Some(text) = part["text"].as_str() else {
                continue;
            };
            append_extension_text(
                text,
                self.session_start && matches!(source, ExtensionSource::System(_)),
                options,
                &mut fragments,
            );
        }
        fragments
    }
}

/// Messages 投影及保留系统文本来源所需的信息。
pub(super) struct ConvertedRequest {
    pub body: Value,
    pub summary: Option<String>,
    pub system_context: Vec<TurnSystemContext>,
    pub user_followup: bool,
}

fn append_turn_context(
    contents: &mut [Value],
    turn: usize,
    turn_context: &mut Vec<Value>,
    sources: &mut Vec<ExtensionSource>,
    system_context: &mut Vec<TurnSystemContext>,
) {
    if sources.is_empty() {
        return;
    }
    let message = contents.len().saturating_sub(1);
    if let Some(parts) = contents
        .last_mut()
        .filter(|content| content["role"] == "user")
        .and_then(|content| content["parts"].as_array_mut())
    {
        system_context.push(TurnSystemContext {
            turn,
            message,
            start: parts.len(),
            end: parts.len() + turn_context.len(),
            session_start: turn == 0,
            sources: take(sources),
        });
        parts.append(turn_context);
    }
}

/// 省略顶层系统词，将消息级补充按来源放入各自的用户轮。
/// @param body 实际派发副本。@param system_context 转换时标记的来源和目标。
/// @param options 本轮保留的条目。
/// @return 是否有扩展，以及首个稳定块之前的用户分片数。
pub(super) fn preserve_client_extensions(
    body: &mut Value,
    system_context: &[TurnSystemContext],
    options: AgyClientExtensions,
) -> Result<(bool, Option<usize>), AppError> {
    let mut present = false;
    let mut first_stable = None;
    for span in system_context {
        let extensions = span.extensions(body, options);
        // 合并相邻同类分片，保证首个稳定块之后严格按当轮、稳定交替，供监督器按位置恢复。
        let blocks: Vec<_> = extensions
            .chunk_by(|left, right| left.0 == right.0)
            .map(|group| {
                let text = group
                    .iter()
                    .map(|(_, text)| text.as_ref())
                    .collect::<Vec<_>>()
                    .join("\n\n");
                (
                    group[0].0,
                    json!({"text":format!("\n\n<system-reminder>\n{text}\n</system-reminder>")}),
                )
            })
            .collect();
        let parts = body["contents"]
            .get_mut(span.message)
            .filter(|content| content["role"] == "user")
            .and_then(|content| content["parts"].as_array_mut())
            .filter(|parts| parts.len() >= span.end)
            .ok_or_else(|| AppError::BadGateway("AGY 待投递历史的扩展文本位置已变化".into()))?;
        // 旧投影已将部分 Hook 附在用户末尾，统一替换这个区间，避免重复附加。
        parts.drain(span.start..span.end);
        // 仅筛选客户端原始用户块。新生成的 Hook 提醒不可再当作客户端自动提示解析。
        parts.retain(|part| !omit_client_reminder(part, options));
        for (stable, part) in blocks {
            if stable && first_stable.is_none() && !has_function_response(parts) {
                if parts.is_empty() {
                    // 本行原本只有已关闭的提醒。保留空文本位置让监督器核对行内偏移，
                    // 原生终端拼接分片时它贡献零个字符。
                    parts.push(json!({"text":""}));
                }
                first_stable = Some((span.message, parts.len()));
            }
            present = true;
            parts.push(part);
        }
    }
    // 含扩展的行已在附加前筛选。其余行仍可能带独立署名或预算提醒。
    let mut offset = None;
    if let Some(rows) = body["contents"].as_array_mut() {
        let mut spans = system_context.iter().peekable();
        let mut user_parts = 0;
        for (message, row) in rows.iter_mut().enumerate() {
            if row["role"] == "user"
                && let Some(parts) = row["parts"].as_array_mut()
            {
                if spans.next_if(|span| span.message == message).is_none() {
                    parts.retain(|part| !omit_client_reminder(part, options));
                }
                // 只统计用户分片。合并相邻行或规范化历史模型回复都不会移动这个坐标。
                if let Some((target, local)) = first_stable
                    && target == message
                {
                    offset = Some(user_parts + local);
                }
                user_parts += parts.len();
            }
        }
        rows.retain(|row| !row["parts"].as_array().is_some_and(Vec::is_empty));
    }
    body.as_object_mut()
        .ok_or_else(|| AppError::BadGateway("AGY 待投递正文无效".into()))?
        .shift_remove("systemInstruction");
    Ok((present, offset))
}

/// 只从实际派发副本移除调用方系统文本，保留原工具历史的匹配键。
/// @param body 即将发送的 Gemini 正文。
/// @param system_context Messages 转换时登记的当轮补充文本；Gemini 原生入口为空。
/// @return 移除结果。
pub(super) fn omit_system_prompt(
    body: &mut Value,
    system_context: &[TurnSystemContext],
) -> Result<(), AppError> {
    body.as_object_mut()
        .ok_or_else(|| AppError::BadGateway("AGY 待投递正文无效".into()))?
        .shift_remove("systemInstruction");
    for span in system_context.iter().filter(|span| span.start < span.end) {
        let parts = body["contents"]
            .get_mut(span.message)
            .and_then(|content| content["parts"].as_array_mut())
            .filter(|parts| parts.len() >= span.end)
            .ok_or_else(|| AppError::BadGateway("AGY 待投递历史的系统文本位置已变化".into()))?;
        parts.drain(span.start..span.end);
    }
    Ok(())
}

/// 投影已识别的 Messages 请求。@param request 原始请求。@return Gemini 正文及可选的本地摘要。
pub(super) fn convert_request(request: &Value) -> Result<ConvertedRequest, AppError> {
    let messages = request["messages"]
        .as_array()
        .filter(|items| !items.is_empty())
        .ok_or_else(|| invalid("Messages 历史为空或无效"))?;
    let mut contents = Vec::with_capacity(messages.len());
    let mut call_names = HashMap::new();
    let mut turn_context = Vec::new();
    let mut sources = Vec::new();
    let mut turn = 0;
    let mut system_context = Vec::new();
    let mut turn_has_tool_result = false;
    let mut system = request
        .get("system")
        .filter(|value| !value.is_null())
        .map(system_parts)
        .transpose()?
        .unwrap_or_default();
    let last_assistant = messages.iter().rposition(|row| row["role"] == "assistant");
    for (index, message) in messages.iter().enumerate() {
        let historical = last_assistant.is_some_and(|last| index < last);
        let role = match message["role"].as_str() {
            Some("user") => "user",
            Some("assistant") => {
                append_turn_context(
                    &mut contents,
                    turn,
                    &mut turn_context,
                    &mut sources,
                    &mut system_context,
                );
                turn += 1;
                turn_has_tool_result = false;
                "model"
            }
            Some("system") => {
                let has_user_turn = contents
                    .last()
                    .is_some_and(|content| content["role"] == "user");
                for part in system_parts(&message["content"])? {
                    if has_user_turn
                        && (turn_has_tool_result
                            || part["text"].as_str().is_some_and(|text| {
                                text.starts_with(USER_PROMPT_SUBMIT_CONTEXT_PREFIX)
                            }))
                    {
                        // 补充文本归到这一轮，在分批回填收齐后追加，避免重写此前已发送的前缀。
                        sources.push(ExtensionSource::Turn(turn_context.len()));
                        turn_context.push(part);
                    } else {
                        sources.push(ExtensionSource::System(system.len()));
                        system.push(part);
                    }
                }
                continue;
            }
            _ => return Err(invalid("Messages 消息角色无效")),
        };
        let content = &message["content"];
        let mut parts = Vec::new();
        if let Some(content) = content.as_str() {
            parts.push(json!({"text": content}));
        } else {
            let blocks = content
                .as_array()
                .ok_or_else(|| invalid("Messages 内容块无效"))?;
            for block in blocks {
                let part = match (role, block["type"].as_str()) {
                    (_, Some("text")) => json!({"text": text(&block["text"])?}),
                    ("user", Some("image" | "video")) if block["source"]["type"] == "base64" => json!({
                        "inlineData": {
                            "mimeType": text(&block["source"]["media_type"])?,
                            "data": text(&block["source"]["data"])?,
                        },
                    }),
                    ("user", Some("document")) => {
                        let source = &block["source"];
                        match source["type"].as_str() {
                            Some("base64") => {
                                let media_type = text(&source["media_type"])?;
                                if media_type != "application/pdf"
                                    && !AGY_VIDEO_MIME_TYPES.contains(&media_type)
                                    && !AGY_IMAGE_MIME_TYPES.contains(&media_type)
                                {
                                    return Err(invalid("反重力 Messages 暂不支持此类文档媒体类型"));
                                }
                                let data = text(&source["data"])?;
                                if let Some(context) =
                                    block.get("context").filter(|value| !value.is_null())
                                {
                                    let context = text(context)?;
                                    if !context.is_empty() {
                                        parts.push(json!({"text": context}));
                                    }
                                }
                                let mut inline = json!({
                                    "mimeType": media_type,
                                    "data": data,
                                });
                                if let Some(title) =
                                    block.get("title").filter(|value| !value.is_null())
                                {
                                    let title = text(title)?;
                                    if !title.is_empty() {
                                        inline["displayName"] = json!(title);
                                    }
                                }
                                json!({"inlineData": inline})
                            }
                            Some("text") => {
                                let media_type = text(&source["media_type"])?;
                                if media_type != "text/plain" {
                                    return Err(invalid("反重力 Messages 暂不支持此类文本文档媒体类型"));
                                }
                                let data = text(&source["data"])?;
                                if let Some(context) =
                                    block.get("context").filter(|value| !value.is_null())
                                {
                                    let context = text(context)?;
                                    if !context.is_empty() {
                                        parts.push(json!({"text": context}));
                                    }
                                }
                                if let Some(title) =
                                    block.get("title").filter(|value| !value.is_null())
                                {
                                    let title = text(title)?;
                                    if !title.is_empty() {
                                        json!({"text": format!("[Document: {title}]\n{data}")})
                                    } else {
                                        json!({"text": data})
                                    }
                                } else {
                                    json!({"text": data})
                                }
                            }
                            _ => return Err(invalid("反重力 Messages 暂不支持此类文档来源")),
                        }
                    }
                    ("model", Some("thinking")) => {
                        let mut part = json!({"text": text(&block["thinking"])?, "thought": true});
                        if let Some(signature) =
                            block["signature"].as_str().filter(|s| !s.is_empty())
                        {
                            part["thoughtSignature"] = json!(signature);
                        }
                        part
                    }
                    ("model", Some("redacted_thinking")) => {
                        // 不可见的旧思考只进入历史身份摘要，原样保留签名，模型不会接收到这段数据。
                        json!({"thoughtSignature": text(&block["data"])?})
                    }
                    ("model", Some("tool_use")) => {
                        let id = required_name(&block["id"])?;
                        let name = required_name(&block["name"])?;
                        let previous = call_names.insert(id, (index, Some(name), false));
                        if !block["input"].is_object()
                            || !historical && previous.is_some_and(|(row, _, _)| row == index)
                        {
                            return Err(invalid("Messages 函数参数无效或调用 ID 重复"));
                        }
                        if previous.is_some_and(|(_, _, resolved)| !resolved) {
                            // 历史中重用 ID 时保留原始记录，后续结果不能据此猜测工具名。
                            call_names.insert(id, (index, None, false));
                        }
                        let mut part = json!({"functionCall": {"id": id, "name": name, "args": block["input"]}});
                        if let Some(signature) =
                            block["signature"].as_str().filter(|s| !s.is_empty())
                        {
                            part["thoughtSignature"] = json!(signature);
                        }
                        part
                    }
                    ("user", Some("tool_result")) => {
                        let id = required_name(&block["tool_use_id"])?;
                        let name = call_names.get_mut(id).and_then(|(_, name, resolved)| {
                            *resolved = true;
                            *name
                        });
                        let result = match block.get("content") {
                            None => json!(""),
                            Some(v) if v.is_string() || v.is_array() => v.clone(),
                            _ => return Err(invalid("Messages 工具结果格式无效")),
                        };
                        let mut response = json!({"result": result});
                        if let Some(is_error) = block.get("is_error") {
                            response["is_error"] = json!(
                                is_error
                                    .as_bool()
                                    .ok_or_else(|| invalid("Messages 工具错误标记无效"))?
                            );
                        }
                        turn_has_tool_result = true;
                        // 保持历史及实时回执的原始投影。图片只在 Messages 冷导入时提取。
                        let mut record = json!({"id": id, "response": response});
                        if let Some(name) = name {
                            record["name"] = json!(name);
                        }
                        json!({"functionResponse": record})
                    }
                    _ => return Err(invalid("反重力 Messages 暂不支持此类内容块")),
                };
                parts.push(part);
            }
        }
        if parts.is_empty() {
            return Err(invalid("Messages 内容为空"));
        }
        contents.push(json!({"role": role, "parts": parts}));
    }
    // 当轮系统补充文本会追加到用户消息尾部。先用已校验的客户端消息识别摘要。
    let summary = agent_summary(request, &system, &contents);
    // 非工具会话可以由独立提醒唤醒。工具回填后的提醒属于原轮元数据，不能据此再次生成。
    let user_followup = super::has_followup_after_results(&contents, &[])
        || !turn_has_tool_result && super::has_user_suffix(&contents, &[], is_system_reminder_part);
    append_turn_context(
        &mut contents,
        turn,
        &mut turn_context,
        &mut sources,
        &mut system_context,
    );

    if contents.is_empty() {
        return Err(invalid("Messages 缺少对话消息"));
    }
    let mut body = json!({"contents": contents});
    if !system.is_empty() {
        body["systemInstruction"] = json!({"parts": system});
    }
    // /compact 后第一轮可能只是摘要和占位答复，真正的会话补充仍随客户端原来的用户轮投递。
    if compacted_summary(request).is_some()
        && let Some(session) = system_context.iter_mut().find(|span| {
            span.sources.iter().any(|source| {
                let ExtensionSource::System(index) = *source else { return false; };
                body["systemInstruction"]["parts"][index]["text"].as_str().is_some_and(|text| {
                    text.lines().any(|line| line == "# Environment"
                        || line.starts_with("SessionStart hook additional context: ")
                        || is_skill_list_header(line))
                })
            })
        })
    {
        session.session_start = true;
    }
    if request["tool_choice"]["type"] != "none" && let Some(tools) = request.get("tools") {
        let definitions = tools.as_array().ok_or_else(|| invalid("Messages 工具声明无效"))?
            .iter().filter(|tool| tool["type"] != SEARCH_TOOL).map(|tool| {
                if tool.get("type").is_some_and(|kind| kind != "custom") || !tool["input_schema"].is_object() {
                    return Err(invalid("反重力 Messages 此入口需要普通函数声明"));
                }
                let mut definition = json!({"name": required_name(&tool["name"])?, "parameters": tool["input_schema"]});
                if let Some(description) = tool.get("description") {
                    definition["description"] = json!(text(description)?);
                }
                Ok(definition)
            }).collect::<Result<Vec<_>, AppError>>()?;
        if !definitions.is_empty() {
            body["tools"] = json!([{"functionDeclarations": definitions}]);
        }
    }
    if let Some(choice) = request.get("tool_choice") {
        let config = match choice["type"].as_str() {
            Some("auto") => json!({"mode":"AUTO"}),
            Some("none") => json!({"mode":"NONE"}),
            Some("any") => json!({"mode":"ANY"}),
            Some("tool") => {
                let name = required_name(&choice["name"])?;
                let filtered = request["tools"].as_array().is_some_and(|tools| {
                    tools
                        .iter()
                        .any(|tool| tool["type"] == SEARCH_TOOL && tool["name"] == name)
                });
                if filtered
                    && !body["tools"][0]["functionDeclarations"]
                        .as_array()
                        .is_some_and(|tools| tools.iter().any(|tool| tool["name"] == name))
                {
                    return Err(invalid("Messages 指定的 WebSearch 仅支持独立查询"));
                }
                json!({"mode":"ANY","allowedFunctionNames":[name]})
            }
            _ => return Err(invalid("Messages 工具选择类型无效")),
        };
        body["toolConfig"] = json!({"functionCallingConfig": config});
    }
    let mut config = Map::new();
    for (source, target) in [
        ("max_tokens", "maxOutputTokens"),
        ("temperature", "temperature"),
        ("top_p", "topP"),
        ("top_k", "topK"),
        ("stop_sequences", "stopSequences"),
    ] {
        if let Some(value) = request.get(source) {
            config.insert(target.into(), value.clone());
        }
    }
    if !config.is_empty() {
        body["generationConfig"] = Value::Object(config);
    }
    Ok(ConvertedRequest {
        body,
        summary,
        system_context,
        user_followup,
    })
}

/// 读取供原生目录选号的思考档位。@param request Claude 请求。@return 可映射的档位。
pub(super) fn thinking_tier(request: &Value) -> Option<&'static str> {
    let thinking = &request["thinking"];
    if thinking["type"] == "enabled"
        && let Some(budget) = thinking["budget_tokens"]
            .as_i64()
            .filter(|budget| *budget > 0)
    {
        return gemini_thinking_budget_tier(budget);
    }
    let effort = request.pointer("/output_config/effort")?.as_str()?.trim();
    if effort.eq_ignore_ascii_case("max") {
        Some("xhigh")
    } else if effort.eq_ignore_ascii_case("none") {
        Some("low")
    } else {
        gemini_thinking_level_tier(effort)
    }
}

/// 核对 Messages 的流式选项。@param request 原始请求。@return 是否使用 SSE。
pub(super) fn streaming(request: &Value) -> Result<bool, AppError> {
    request.get("stream").map_or(Ok(false), |v| {
        v.as_bool()
            .ok_or_else(|| invalid("Messages stream 必须为布尔值"))
    })
}

/// 分配本次 Messages 响应标识。@return 兼容 Claude 的公开 ID。
pub(super) fn message_id() -> String {
    format!("msg_{}", Uuid::new_v4().simple())
}

/// 识别独立的 Claude 系统提醒块。@param part 投影分片。@return 仅含系统提醒时为真。
pub(super) fn is_system_reminder_part(part: &Value) -> bool {
    part.as_object().is_some_and(|obj| obj.len() == 1)
        && part["text"].as_str().is_some_and(|text| {
            // 两个提醒之间可能夹着真正的追问。只有整块均由独立提醒构成时才按元数据处理。
            let mut rest = text.trim();
            while let Some(body) = rest.strip_prefix("<system-reminder>") {
                let Some((_, after)) = body.split_once("</system-reminder>") else {
                    return false;
                };
                rest = after.trim_start();
                if rest.is_empty() {
                    return true;
                }
            }
            false
        })
}

fn has_function_response(parts: &[Value]) -> bool {
    parts.iter().any(|part| part.get("functionResponse").is_some())
}

/// 提取系统文本中的有效指令。只在工具追问重读时忽略尾部单独成行的提醒及令牌计数。
/// @param part 已投影的系统角色分片。@return 原指令，整段均为动态信息时为空。
pub(super) fn followup_system_text(part: &Value) -> Option<&str> {
    let mut text = part["text"].as_str()?;
    loop {
        let end = text.trim_end();
        let prefix = if let Some(note) = end.strip_suffix("</system-reminder>") {
            note.rsplit_once("<system-reminder>")
                .map(|(before, _)| before)
        } else if let Some(total) = end.strip_suffix("</total_tokens>") {
            total
                .rsplit_once("<total_tokens>")
                .and_then(|(before, value)| token_count(value).then_some(before))
        } else {
            None
        };
        let Some(before) = prefix else {
            return Some(text);
        };
        let before = before
            .strip_suffix(USER_PROMPT_SUBMIT_CONTEXT_PREFIX)
            .unwrap_or(before)
            .trim_end_matches([' ', '\t']);
        if before.is_empty() {
            return None;
        }
        // 正文中对标签的引用仍属于指令。只移除客户端独立追加的行，保留其它空白及内容。
        let Some(previous) = before.strip_suffix('\n') else {
            return Some(text);
        };
        text = previous.strip_suffix('\r').unwrap_or(previous);
    }
}

fn has_function_call(content: &Value) -> bool {
    content["role"] == "model"
        && content["parts"]
            .as_array()
            .is_some_and(|parts| parts.iter().any(|part| part.get("functionCall").is_some()))
}

fn complete_tool_batch_summary(assistant: &Value, results: &[Value]) -> Option<String> {
    if assistant["role"] != "model" {
        return None;
    }
    let mut calls: HashMap<_, _> = assistant["parts"]
        .as_array()?
        .iter()
        .filter_map(|part| part.get("functionCall"))
        .map(|call| (call["id"].as_str().unwrap_or_default(), call))
        .collect();
    if calls.is_empty() {
        return None;
    }
    let mut latest = None;
    for part in results {
        // 工具结果 user 块常附带 Claude Code 的 <system-reminder> 块，跳过它避免误判为非纯工具批次。
        if is_system_reminder_part(part) {
            continue;
        }
        let response = part.get("functionResponse")?;
        let call = calls.remove(response["id"].as_str()?)?;
        latest = Some((call, response["response"]["is_error"] == true));
    }
    if !calls.is_empty() {
        return None;
    }
    let (call, failed) = latest?;
    Some(describe_action(
        call["name"].as_str()?,
        &call["args"],
        failed,
    ))
}

fn fallback_summary(previous: Option<&str>) -> String {
    const PRIMARY: &str = "Processing current task";
    const ALTERNATE: &str = "Working on current task";
    if previous.is_some_and(|value| value.trim() == PRIMARY) {
        ALTERNATE.into()
    } else {
        PRIMARY.into()
    }
}

/// 识别已校验 Messages 历史中的后台动作摘要（含 2.1.321–2.1.354 独立观察者摘要），并优先描述紧邻的完整工具动作。
/// @param request 原始请求（用于校验独立观察者无工具声明）。@param system 已投影的系统段。
/// @param contents 客户端消息投影。@return 精确匹配官方模板且无未配对半截工具结果时的简短状态。
fn agent_summary(request: &Value, system: &[Value], contents: &[Value]) -> Option<String> {
    let (last, history) = contents.split_last()?;
    let (prompt, parts) = last["parts"].as_array()?.split_last()?;
    if last["role"] != "user" {
        return None;
    }
    let prompt_text = prompt["text"].as_str()?;
    let Some(previous) = summary_previous(prompt_text) else {
        // 2.1.321–2.1.354 独立观察者（zd）以无工具单条用户消息发送带笔记前缀的摘要请求；
        // 命中专用 system 提示词时本地返回保守状态，避免穿透到子代理活跃 AGY 会话触发 busy / 409。
        let no_tools = request
            .get("tools")
            .is_none_or(|tools| tools.as_array().is_some_and(Vec::is_empty))
            && request.get("tool_choice").is_none();
        if history.is_empty() && parts.is_empty() && no_tools {
            let system_texts = system.iter().filter_map(|part| part["text"].as_str());
            if let Some(observer_previous) = observer_summary_previous(system_texts, prompt_text) {
                return Some(fallback_summary(observer_previous));
            }
        }
        return None;
    };
    // SDK 可把摘要追加到工具结果所在的 user 块，也可单独发送一个 user 块。
    // 若紧邻存在工具结果块，则严格要求整批回执完整配对，不把未收齐的半截调用编造为已完成。
    if has_function_response(parts) {
        return history
            .last()
            .and_then(|assistant| complete_tool_batch_summary(assistant, parts));
    }
    if parts.iter().all(is_system_reminder_part) {
        if let Some((prev, earlier)) = history.split_last()
            && prev["role"] == "user"
            && let Some(prev_parts) = prev["parts"].as_array()
            && has_function_response(prev_parts)
        {
            return earlier
                .last()
                .and_then(|assistant| complete_tool_batch_summary(assistant, prev_parts));
        }
        // 首轮、纯文本回复轮或工具执行中尚未收到回执时已命中精确官方模板，
        // 本地返回保守状态，避免摘要穿透到 AGY 主会话触发 busy 或 history_fork。
        return Some(fallback_summary(previous));
    }
    // 摘要合并在纯文本首轮或非工具 user 块末尾时，确认前文无未配对工具调用后本地回退。
    if history.last().is_some_and(has_function_call) {
        return None;
    }
    Some(fallback_summary(previous))
}

pub(super) const ARCHIVE_OUTPUT_TOKENS: &str = "agy_archive_output_tokens";
/// 仅由已鉴权的 TUI 工具开始事件构造的私有帧字段。
pub(super) const TOOL_START: &str = "agy_tool_start";
/// 由网关从可信送达回执生成的 Messages SSE 进度事件。
pub(super) const PROGRESS_PING: &str = "agy_progress_ping";

fn usage(frame: &Value) -> Value {
    let source = &frame["usageMetadata"];
    let count = |field: &str| source[field].as_u64().unwrap_or(0);
    let cached = count("cachedContentTokenCount");
    let output = frame[ARCHIVE_OUTPUT_TOKENS].as_u64().unwrap_or_else(|| {
        count("candidatesTokenCount").saturating_add(count("thoughtsTokenCount"))
    });
    json!({
        "input_tokens": count("promptTokenCount").saturating_sub(cached),
        "cache_read_input_tokens": cached,
        "output_tokens": output,
    })
}

fn stop_reason(reason: Option<&str>, used_tool: bool) -> &'static str {
    match reason {
        Some("MAX_TOKENS") => "max_tokens",
        Some("SAFETY" | "BLOCKLIST" | "PROHIBITED_CONTENT" | "RECITATION" | "SPII") => "refusal",
        _ if used_tool => "tool_use",
        _ => "end_turn",
    }
}

fn response_text(part: &Value) -> Option<Cow<'_, str>> {
    if let Some(text) = part["text"].as_str() {
        return Some(Cow::Borrowed(text));
    }
    let (mime, data) = response_image(part)?;
    Some(Cow::Owned(format!("![image](data:{mime};base64,{data})")))
}

fn response_image(part: &Value) -> Option<(&str, &str)> {
    let image = part.get("inlineData").or_else(|| part.get("inline_data"))?;
    let mime = image
        .get("mimeType")
        .or_else(|| image.get("mime_type"))
        .and_then(Value::as_str)
        .unwrap_or_default();
    if !mime.is_empty() && !mime.starts_with("image/") {
        return None;
    }
    let data = image["data"].as_str().unwrap_or_default();
    // 分块校验编码，避免为图片正文再分配一份解码缓冲区。
    let mut decoder = DecoderReader::new(data.as_bytes(), &IMAGE_BASE64);
    if !AGY_IMAGE_MIME_TYPES.contains(&mime) || !matches!(copy(&mut decoder, &mut sink()), Ok(1..))
    {
        tracing::warn!("AGY Messages 收到格式无效或不支持的内嵌图片");
        return None;
    }
    Some((mime, data))
}

/// 判断首个原生 Part 能否作为有效的 Messages 内容交付。
/// @param part 原生消息部分。@return 有工具、签名、非空文本或有效图片时为真。
pub(super) fn deliverable_part(part: &Value) -> bool {
    part["functionCall"].is_object()
        || (part["thought"] == true
            && part["thoughtSignature"]
                .as_str()
                .is_some_and(|value| !value.is_empty()))
        || part["text"]
            .as_str()
            .is_some_and(|value| !value.trim().is_empty())
        || response_image(part).is_some()
}

fn content_block(part: &Value) -> Option<Value> {
    if let Some(call) = part.get("functionCall") {
        Some(
            json!({"type": "tool_use", "id": call["id"], "name": call["name"], "input": call["args"].as_object().cloned().unwrap_or_default()}),
        )
    } else if part["thought"] == true {
        Some(
            json!({"type": "thinking", "thinking": part["text"].as_str().unwrap_or(""),
            "signature": part["thoughtSignature"].as_str().unwrap_or("")}),
        )
    } else {
        response_text(part).map(|text| json!({"type": "text", "text": text}))
    }
}

/// 用协议自身的终态结束空提醒或返回本地工具进度。@param parts 本地内容。@param model 公开模型。
/// @param streaming 是否使用 SSE。@return 零模型用量的 Messages 响应。
pub(super) fn local_response(parts: Value, model: &str, streaming: bool) -> Response {
    let frame = json!({"candidates":[{"content":{"parts":parts},"finishReason":"STOP"}]});
    if streaming {
        stream_response(stream::once(async { Ok(frame) }), model.into())
    } else {
        json_response(&frame, model)
    }
}

/// 返回本地工具进度及供计费网关识别的回执。
/// @param summary 已生成的标签。@param model 公开模型。@param streaming 是否使用 SSE。@return Messages 响应。
pub(crate) fn agent_summary_response(summary: String, model: &str, streaming: bool) -> Response {
    let mut response = local_response(json!([{"text":summary}]), model, streaming);
    // 历史回执名表示本地生成的进度标签，内核来源单独记在诊断里。
    response.headers_mut().insert(
        "x-flower2api-local-response",
        HeaderValue::from_static("agy_agent_summary"),
    );
    response
}

/// 输出原生结果对应的 Messages JSON。@param output 已聚合的 Gemini 帧。@param model 公开模型。@return Anthropic 响应。
pub(super) fn json_response(output: &Value, model: &str) -> Response {
    let candidate = &output["candidates"][0];
    let reason = candidate["finishReason"]
        .as_str()
        .or_else(|| prompt_blocked(output).then_some("SAFETY"));
    let content: Vec<_> = candidate["content"]["parts"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(content_block)
        .collect();
    let used_tool = content.iter().any(|block| block["type"] == "tool_use");
    Json(json!({
        "id": message_id(), "type": "message", "role": "assistant", "model": model,
        "stop_reason": if output["flowerStopSequence"].is_string() { "stop_sequence" } else { stop_reason(reason, used_tool) },
        "stop_sequence": output["flowerStopSequence"],
        "content": content, "usage": usage(output),
    }))
    .into_response()
}

/// 输出 Messages 入口的协议错误。@param error 已分类错误。@return 错误 JSON。
pub(super) fn error_response(error: AppError) -> Response {
    let (status, body) = error_payload(error);
    (status, Json(body)).into_response()
}

fn error_payload(error: AppError) -> (StatusCode, Value) {
    let (code, field) = match &error {
        AppError::AgyTuiSession { reason, .. } => (Some(*reason), None),
        AppError::AgyInput { reason, field, .. } => (Some(*reason), field.clone()),
        _ => (None, None),
    };
    let (status, body) = super::gemini_error_body(error);
    let message = body["error"]["message"].as_str().unwrap_or("AGY 请求失败");
    let kind = match status {
        StatusCode::BAD_REQUEST => "invalid_request_error",
        StatusCode::UNAUTHORIZED => "authentication_error",
        StatusCode::FORBIDDEN => "permission_error",
        StatusCode::NOT_FOUND => "not_found_error",
        StatusCode::TOO_MANY_REQUESTS => "rate_limit_error",
        StatusCode::SERVICE_UNAVAILABLE => "overloaded_error",
        _ => "api_error",
    };
    let mut payload = json!({"type": "error", "error": {"type": kind, "message": message}});
    if let Some(code) = code {
        payload["error"]["code"] = json!(code);
    }
    if let Some(field) = field {
        payload["error"]["field"] = json!(field);
    }
    (status, payload)
}

fn event(buffer: &mut String, name: &str, value: Value) {
    let _ = write!(buffer, "event: {name}\ndata: {value}\n\n");
}

/// 输出已完成的服务端工具回包。@param message 含调用和结果的完整消息。@return Anthropic SSE。
pub(super) fn tool_stream(mut message: Value) -> Response {
    let blocks = replace(&mut message["content"], json!([]));
    let reason = replace(&mut message["stop_reason"], Value::Null);
    let usage = message["usage"].clone();
    let mut output = String::new();
    event(
        &mut output,
        "message_start",
        json!({"type":"message_start","message":message}),
    );
    for (index, block) in blocks.as_array().into_iter().flatten().enumerate() {
        let mut block = block.clone();
        let delta = if block["type"] == "server_tool_use" {
            let input = replace(&mut block["input"], json!({}));
            Some(json!({"type":"input_json_delta","partial_json":input.to_string()}))
        } else if block["type"] == "text" {
            // 与 Anthropic 官方及 CC V2 对齐：text 块起始置空，正文通过 text_delta 交付。
            let text = replace(&mut block["text"], json!(""));
            text.as_str()
                .filter(|text| !text.is_empty())
                .map(|text| json!({"type":"text_delta","text":text}))
        } else {
            None
        };
        event(
            &mut output,
            "content_block_start",
            json!({"type":"content_block_start","index":index,"content_block":block}),
        );
        if let Some(delta) = delta {
            event(
                &mut output,
                "content_block_delta",
                json!({"type":"content_block_delta","index":index,"delta":delta}),
            );
        }
        event(
            &mut output,
            "content_block_stop",
            json!({"type":"content_block_stop","index":index}),
        );
    }
    event(
        &mut output,
        "message_delta",
        json!({"type":"message_delta","delta":{"stop_reason":reason,"stop_sequence":null},"usage":usage}),
    );
    event(&mut output, "message_stop", json!({"type":"message_stop"}));
    (
        [
            ("content-type", "text/event-stream"),
            ("cache-control", "no-cache"),
        ],
        output,
    )
        .into_response()
}

struct MessageStream {
    model: String,
    id: String,
    index: usize,
    open: Option<&'static str>,
    started: bool,
    failed: bool,
    used_tool: bool,
    finish: Option<String>,
    stop_sequence: Option<String>,
    usage: Value,
}

impl MessageStream {
    fn close_block(&mut self, output: &mut String) {
        if self.open.take().is_some() {
            event(
                output,
                "content_block_stop",
                json!({"type":"content_block_stop", "index":self.index}),
            );
            self.index += 1;
        }
    }

    fn start_block(&mut self, output: &mut String, kind: &'static str, block: Value) {
        self.close_block(output);
        self.open = Some(kind);
        event(
            output,
            "content_block_start",
            json!({"type":"content_block_start", "index":self.index,"content_block":block}),
        );
    }

    fn start_tool(&mut self, output: &mut String, call: &Value) {
        self.start_block(
            output,
            "tool_use",
            json!({"type":"tool_use","id":call["id"],"name":call["name"],"input":{}}),
        );
    }

    fn delta(&self, output: &mut String, delta: Value) {
        event(
            output,
            "content_block_delta",
            json!({"type":"content_block_delta", "index":self.index,"delta":delta}),
        );
    }

    fn push(&mut self, frame: Value, output: &mut String) {
        if frame["usageMetadata"].is_object() || frame[ARCHIVE_OUTPUT_TOKENS].is_u64() {
            self.usage = usage(&frame);
        }
        if frame.get(PROGRESS_PING).is_some() {
            event(output, "ping", json!({"type":"ping"}));
            return;
        }
        if !self.started {
            self.started = true;
            event(
                output,
                "message_start",
                json!({"type":"message_start","message":{
                    "id":self.id,"type":"message","role":"assistant","model":self.model,"content":[],
                    "stop_reason":null,"stop_sequence":null,"usage":self.usage,
                }}),
            );
        }
        if let Some(word) = frame["flowerStopSequence"].as_str() {
            self.stop_sequence = Some(word.to_owned());
        }
        let candidate = &frame["candidates"][0];
        if let Some(reason) = candidate["finishReason"].as_str() {
            self.finish = Some(reason.to_owned());
        } else if prompt_blocked(&frame) {
            self.finish = Some("SAFETY".into());
        }
        for part in candidate["content"]["parts"]
            .as_array()
            .into_iter()
            .flatten()
        {
            if let Some(call) = part.get("functionCall") {
                self.used_tool = true;
                // 如果原生工具开始帧已开块，完整批次继续使用同一索引。
                if self.open != Some("tool_use") {
                    self.start_tool(output, call);
                }
                let arguments = call["args"]
                    .as_object()
                    .map_or_else(|| "{}".into(), |a| json!(a).to_string());
                self.delta(
                    output,
                    json!({"type":"input_json_delta","partial_json":arguments}),
                );
                self.close_block(output);
            } else if part["thought"] == true {
                if self.open != Some("thinking") {
                    self.start_block(
                        output,
                        "thinking",
                        json!({"type":"thinking","thinking":"","signature":""}),
                    );
                }
                if let Some(text) = part["text"].as_str() {
                    self.delta(output, json!({"type":"thinking_delta","thinking":text}));
                }
                if let Some(signature) = part["thoughtSignature"].as_str() {
                    self.delta(
                        output,
                        json!({"type":"signature_delta","signature":signature}),
                    );
                    self.close_block(output);
                }
            } else if let Some(text) = response_text(part) {
                if self.open != Some("text") {
                    self.start_block(output, "text", json!({"type":"text","text":""}));
                }
                self.delta(output, json!({"type":"text_delta","text":text}));
            }
        }
        // 首输出检测可能把前面的空白正文和用量并入这个开始帧。
        if let Some(call) = frame.get(TOOL_START) {
            self.start_tool(output, call);
        }
    }

    fn finish(&mut self, output: &mut String) {
        if self.open == Some("tool_use") {
            let error = AppError::BadGateway("AGY 工具开始后缺少完成批次".into());
            event(output, "error", error_payload(error).1);
            return;
        }
        self.close_block(output);
        event(
            output,
            "message_delta",
            json!({"type":"message_delta","delta":{
            "stop_reason":if self.stop_sequence.is_some() { "stop_sequence" } else { stop_reason(self.finish.as_deref(),self.used_tool) },
            "stop_sequence":self.stop_sequence,
        },"usage":self.usage}),
        );
        event(output, "message_stop", json!({"type":"message_stop"}));
    }
}

/// 在原帧和终态上生成 Claude SSE。@param frames 原生响应。@param model 公开模型。@return 流式 HTTP 响应。
pub(super) fn stream_response(
    frames: impl Stream<Item = Result<Value, AppError>> + Send + 'static,
    model: String,
) -> Response {
    let mut state = MessageStream {
        model,
        id: message_id(),
        index: 0,
        open: None,
        started: false,
        failed: false,
        used_tool: false,
        finish: None,
        stop_sequence: None,
        usage: usage(&Value::Null),
    };
    let stream = frames
        .map(Some)
        .chain(stream::once(async { None }))
        .map(move |item| {
            let mut output = String::new();
            match item {
                Some(Ok(frame)) if !state.failed => state.push(frame, &mut output),
                Some(Err(error)) if !state.failed => {
                    state.failed = true;
                    event(&mut output, "error", error_payload(error).1);
                }
                None if state.started && !state.failed => state.finish(&mut output),
                _ => {}
            }
            Ok::<Bytes, IoError>(Bytes::from(output))
        });
    (
        [
            ("content-type", "text/event-stream"),
            ("cache-control", "no-cache"),
        ],
        Body::from_stream(stream),
    )
        .into_response()
}

#[cfg(test)]
mod tests {
    use super::super::system_reminder_target;
    use super::{
        ARCHIVE_OUTPUT_TOKENS, agent_summary_response, json_response, response_text,
        stream_response, thinking_tier, usage,
    };
    use crate::error::AppError;
    use crate::service::gemini::ToolBatch;
    use crate::service::agent_summary::{AGENT_SUMMARY_EXAMPLES, AGENT_SUMMARY_HEADER};
    use axum::body::to_bytes;
    use axum::http::StatusCode;
    use futures_util::stream;
    use serde_json::{Value, json};

    fn convert_request(request: &Value) -> Result<Value, AppError> {
        super::convert_request(request).map(|converted| converted.body)
    }

    /// 转换两种强制选择，保留调用方实际要求的函数名。@return 无。
    #[test]
    fn forced_tool_choice_keeps_the_original_mode() {
        let mut request = json!({"messages":[{"role":"user","content":"查天气"}],
            "tools":[{"name":"weather","input_schema":{"type":"object"}}], "tool_choice":{"type":"any"}});
        assert_eq!(convert_request(&request).unwrap()["toolConfig"]["functionCallingConfig"],
            json!({"mode":"ANY"}));
        request["tool_choice"] = json!({"type":"tool","name":"weather"});
        assert_eq!(convert_request(&request).unwrap()["toolConfig"]["functionCallingConfig"],
            json!({"mode":"ANY","allowedFunctionNames":["weather"]}));
    }

    /// 核对普通追问的可选搜索声明与独立搜索入口。@return 无。
    #[test]
    fn optional_websearch_keeps_messages_and_caller_tools() {
        let mut request = json!({
            "messages":[{"role":"user","content":"开始"},{"role":"assistant","content":"收到"},
                {"role":"user","content":"继续"}],
            "tools":[{"type":"web_search_20250305","name":"web_search"},
                {"name":"Read","input_schema":{"type":"object"}}]
        });
        let search = super::super::SearchRequest::from_messages(&request).unwrap();
        assert!(search.is_none());
        let converted = convert_request(&request).unwrap();
        assert_eq!(converted["contents"][2]["parts"][0]["text"], "继续");
        assert_eq!(
            converted["tools"][0]["functionDeclarations"],
            json!([{"name":"Read","parameters":{"type":"object"}}])
        );
        request["tool_choice"] = json!({"type":"tool","name":"web_search"});
        assert!(matches!(
            convert_request(&request),
            Err(AppError::BadRequest(_))
        ));
        request.as_object_mut().unwrap().remove("tool_choice");
        request["tools"].as_array_mut().unwrap().pop();
        assert!(
            super::super::SearchRequest::from_messages(&request)
                .unwrap()
                .is_none()
        );
        request["messages"] =
            json!([{"role":"user","content":"Perform a web search for the query: source"}]);
        assert_eq!(
            super::super::SearchRequest::from_messages(&request)
                .unwrap()
                .unwrap()
                .query,
            "source"
        );
    }

    /// 核对旧工具资料、只读附件及实时回填沿用的身份。@return 无。
    #[test]
    fn old_messages_tool_results_remain_read_only_and_keep_images() {
        let result = json!({"role":"user","content":[{"type":"tool_result","tool_use_id":"old-id",
            "content":[{"type":"text","text":"旧结果标记"},{"type":"image",
                "source":{"type":"base64","media_type":"image/png","data":"fixture"}}]}]});
        let mut request = json!({"messages":[
            result.clone(), {"role":"assistant","content":"后来的答复"}, {"role":"user","content":"本轮问题"}
        ]});
        let converted = convert_request(&request).unwrap();
        let first = &converted["contents"][0]["parts"];
        let archived = &first[0]["functionResponse"];
        assert_eq!(archived["id"], "old-id");
        assert!(archived.get("name").is_none());
        assert_eq!(archived["response"]["result"][0]["text"], "旧结果标记");
        assert_eq!(archived["response"]["result"][1]["source"]["data"], "fixture");
        assert!(archived.get("parts").is_none());
        assert_eq!(converted["contents"][2]["parts"][0]["text"], "本轮问题");
        request["messages"] = json!([{"role":"assistant","content":[
            {"type":"tool_use","id":"live","name":"lookup","input":{}}
        ]}, result.clone()]);
        let converted = convert_request(&request).unwrap();
        let batch = ToolBatch::read(&converted).unwrap().unwrap();
        assert!(batch.pair(&batch.calls).is_none());
        request["messages"] = json!([result.clone()]);
        assert!(ToolBatch::read(&convert_request(&request).unwrap()).is_err());
        request["messages"][0]["content"].as_array_mut().unwrap().push(json!({"type":"text","text":"新问题"}));
        assert!(ToolBatch::read(&convert_request(&request).unwrap()).unwrap().is_none());
    }

    /// 已结束的调用可以重用 ID；后续新轮保持同一份原历史，旧思考只保留身份。
    #[test]
    fn closed_messages_call_id_can_be_reused_without_changing_prefix() {
        let call = |name: &str| json!({"role":"assistant","content":[
            {"type":"redacted_thinking","data":"opaque-original"},
            {"type":"tool_use","name":name,"id":"repeat","input":{}}]});
        let result = json!({"role":"user","content":[{"type":"tool_result","tool_use_id":"repeat","content":"完成"}]});
        let mut request = json!({"messages":[call("first"), result.clone(), call("second"), result]});
        let before = convert_request(&request).unwrap();
        assert_eq!(before["contents"][0]["parts"][0], json!({"thoughtSignature":"opaque-original"}));
        assert_eq!(before["contents"][1]["parts"][0]["functionResponse"]["name"], "first");
        assert_eq!(before["contents"][3]["parts"][0]["functionResponse"]["name"], "second");
        request["messages"].as_array_mut().unwrap().extend([
            json!({"role":"assistant","content":"结束"}), json!({"role":"user","content":"下一轮"})
        ]);
        let after = convert_request(&request).unwrap();
        assert_eq!(&after["contents"].as_array().unwrap()[..4], before["contents"].as_array().unwrap());
    }

    /// Messages 可使用档案的合计输出，标准帧仍分别读取正文和思考计数。@return 无。
    #[test]
    fn usage_accepts_verified_archive_output() {
        let projected = json!({
            "usageMetadata":{"promptTokenCount":57,"cachedContentTokenCount":7},
            (ARCHIVE_OUTPUT_TOKENS): 33,
        });
        let source = json!({
            "usageMetadata":{"promptTokenCount":57,"cachedContentTokenCount":7,
                             "candidatesTokenCount":14,"thoughtsTokenCount":19},
        });
        let expected = json!({"input_tokens":50,"cache_read_input_tokens":7,"output_tokens":33});
        assert_eq!(usage(&projected), expected);
        assert_eq!(usage(&source), expected);
    }

    #[tokio::test]
    async fn agent_summary_response_provides_local_receipt_and_zero_usage() {
        let header = "x-flower2api-local-response";
        let label = "Reading sample file";
        let model = "fixture-model";
        let zero = json!({"input_tokens":0,"output_tokens":0,"cache_read_input_tokens":0});
        let response = agent_summary_response(label.into(), model, false);
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(response.headers()[header], "agy_agent_summary");
        let body = to_bytes(response.into_body(), 4096).await.unwrap();
        let json: Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(json["usage"], zero);
        assert_eq!(json["content"][0]["text"], label);
        assert_eq!(json["stop_reason"], "end_turn");

        let response = agent_summary_response(label.into(), model, true);
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(response.headers()[header], "agy_agent_summary");
        let body = to_bytes(response.into_body(), 4096).await.unwrap();
        let events: Vec<Value> = std::str::from_utf8(&body)
            .unwrap()
            .lines()
            .filter_map(|line| line.strip_prefix("data: "))
            .map(|line| serde_json::from_str(line).unwrap())
            .collect();
        assert_eq!(events[0]["message"]["usage"], zero);
        assert!(events.iter().any(|event| event["delta"]["text"] == label));
        assert_eq!(events[events.len() - 2]["usage"], zero);
        assert_eq!(events.last().unwrap()["type"], "message_stop");

        let ordinary = json!({"candidates":[{
            "content":{"parts":[{"text":"普通响应"}]},"finishReason":"STOP"
        }],"usageMetadata":{"promptTokenCount":42,"candidatesTokenCount":7}});
        let ordinary_json = json_response(&ordinary, model);
        assert!(!ordinary_json.headers().contains_key(header));
        let streamed = stream_response(stream::once(async { Ok(ordinary) }), model.into());
        assert!(!streamed.headers().contains_key(header));
    }

    #[test]
    fn system_reminder_target_skips_tool_results_and_blank_system_text() {
        let mut request = json!({
            "system": "样本规则",
            "messages": [
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "sample", "name": "lookup", "input": {}},
                ]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "sample", "content": "结果"},
                ]},
            ],
        });
        assert_eq!(
            system_reminder_target(&convert_request(&request).unwrap()),
            None
        );
        request["messages"].as_array_mut().unwrap().push(json!({
            "role": "user", "content": "查询新样本",
        }));
        assert_eq!(
            system_reminder_target(&convert_request(&request).unwrap()),
            Some(2)
        );
        request["system"] = json!(" \n ");
        assert_eq!(
            system_reminder_target(&convert_request(&request).unwrap()),
            None
        );
    }

    /// 核对用户消息 document 块（base64 PDF 与 text/plain）转换、title/context 映射及非法来源拒绝。@return 无。
    #[test]
    fn user_document_blocks_convert_pdf_and_plain_text_and_reject_unsupported_sources() {
        let req = json!({
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": "请总结以下两份材料"},
                    {
                        "type": "document",
                        "title": "design.pdf",
                        "context": "附加上下文说明",
                        "cache_control": {"type": "ephemeral"},
                        "citations": {"enabled": true},
                        "source": {
                            "type": "base64",
                            "media_type": "application/pdf",
                            "data": "JVBERi0xLjQK"
                        }
                    },
                    {
                        "type": "document",
                        "title": "notes.txt",
                        "context": "纯文背景",
                        "source": {
                            "type": "text",
                            "media_type": "text/plain",
                            "data": "第一行\n第二行"
                        }
                    }
                ]
            }]
        });
        let converted = convert_request(&req).unwrap();
        let parts = converted["contents"][0]["parts"].as_array().unwrap();
        assert_eq!(parts.len(), 5);
        assert_eq!(parts[0], json!({"text": "请总结以下两份材料"}));
        assert_eq!(parts[1], json!({"text": "附加上下文说明"}));
        assert_eq!(
            parts[2],
            json!({"inlineData": {"mimeType": "application/pdf", "data": "JVBERi0xLjQK", "displayName": "design.pdf"}})
        );
        assert_eq!(parts[3], json!({"text": "纯文背景"}));
        assert_eq!(parts[4], json!({"text": "[Document: notes.txt]\n第一行\n第二行"}));

        // 拒绝 url / file 来源、非受支持 base64 文档、非 text/plain 文本与 assistant 角色 document。
        for bad in [
            json!({"messages": [{"role": "user", "content": [{"type": "document", "source": {"type": "url", "url": "https://example.invalid/a.pdf"}}]}]}),
            json!({"messages": [{"role": "user", "content": [{"type": "document", "source": {"type": "file", "file_id": "file_1"}}]}]}),
            json!({"messages": [{"role": "user", "content": [{"type": "document", "source": {"type": "base64", "media_type": "application/msword", "data": "AA=="}}]}]}),
            json!({"messages": [{"role": "user", "content": [{"type": "document", "source": {"type": "text", "media_type": "text/html", "data": "<p>x</p>"}}]}]}),
            json!({"messages": [{"role": "assistant", "content": [{"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0xLjQK"}}]}]}),
        ] {
            assert!(convert_request(&bad).is_err(), "应拒绝非法 document: {bad}");
        }
    }

    /// 核对用户消息 video/document/image 块按 media_type 投影为视频 inlineData，以及 AgyInput 结构化错误码与字段投影。@return 无。
    #[test]
    fn user_video_blocks_and_structured_agy_input_error_payload() {
        let req = json!({
            "messages": [{
                "role": "user",
                "content": [
                    {
                        "type": "video",
                        "source": {"type": "base64", "media_type": "video/mp4", "data": "AAAA"}
                    },
                    {
                        "type": "document",
                        "title": "clip.mov",
                        "context": "录屏说明",
                        "source": {"type": "base64", "media_type": "video/quicktime", "data": "BBBB"}
                    },
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": "video/webm", "data": "CCCC"}
                    },
                    {
                        "type": "document",
                        "source": {"type": "base64", "media_type": "video/x-msvideo", "data": "DDDD"}
                    }
                ]
            }]
        });
        let converted = convert_request(&req).unwrap();
        let parts = converted["contents"][0]["parts"].as_array().unwrap();
        assert_eq!(parts.len(), 5);
        assert_eq!(parts[0], json!({"inlineData": {"mimeType": "video/mp4", "data": "AAAA"}}));
        assert_eq!(parts[1], json!({"text": "录屏说明"}));
        assert_eq!(
            parts[2],
            json!({"inlineData": {"mimeType": "video/quicktime", "data": "BBBB", "displayName": "clip.mov"}})
        );
        assert_eq!(parts[3], json!({"inlineData": {"mimeType": "video/webm", "data": "CCCC"}}));
        assert_eq!(parts[4], json!({"inlineData": {"mimeType": "video/x-msvideo", "data": "DDDD"}}));

        // 拒绝非 base64 来源 video 与 assistant 角色 video。
        for bad in [
            json!({"messages": [{"role": "user", "content": [{"type": "video", "source": {"type": "url", "url": "https://example.invalid/a.mp4"}}]}]}),
            json!({"messages": [{"role": "user", "content": [{"type": "video", "source": {"type": "file", "file_id": "f1"}}]}]}),
            json!({"messages": [{"role": "assistant", "content": [{"type": "video", "source": {"type": "base64", "media_type": "video/mp4", "data": "AAAA"}}]}]}),
        ] {
            assert!(convert_request(&bad).is_err(), "应拒绝非法 video: {bad}");
        }

        // Messages 错误体（JSON 与 SSE error 事件共用 error_payload）对 AgyInput 输出结构化 code 与 field。
        let (status, payload) = super::error_payload(AppError::AgyInput {
            reason: "AGY_MEDIA_TOO_LARGE",
            message: "内嵌媒体体积超过上游单文件上限",
            field: Some("contents[0].parts[1].inlineData".into()),
        });
        assert_eq!(status, StatusCode::BAD_REQUEST);
        assert_eq!(payload["type"], "error");
        assert_eq!(payload["error"]["type"], "invalid_request_error");
        assert_eq!(payload["error"]["code"], "AGY_MEDIA_TOO_LARGE");
        assert_eq!(payload["error"]["field"], "contents[0].parts[1].inlineData");
    }

    #[test]
    fn agent_summary_requires_the_exact_prompt_and_a_complete_latest_tool_batch() {
        let prompt = format!("{AGENT_SUMMARY_HEADER}{AGENT_SUMMARY_EXAMPLES}");
        let previous = format!(
            "{AGENT_SUMMARY_HEADER}\nPrevious: \"Reading project configuration\" — say something NEW.\n{AGENT_SUMMARY_EXAMPLES}"
        );
        let base = json!({"messages":[
            {"role":"user","content":"读取合成文件。"},
            {"role":"assistant","content":[
                {"type":"tool_use","name":"Read","id":"r1","input":{"file_path":"/fixture/main.rs"}},
                {"type":"tool_use","name":"Read","id":"r2","input":{"file_path":"/fixture/lib.rs"}}
            ]},
            {"role":"user","content":[
                {"type":"tool_result","tool_use_id":"r2","content":"示例数据"},
                {"type":"tool_result","tool_use_id":"r1","content":"示例数据"}
            ]}
        ]});
        for (combined, prompt) in [(true, &prompt), (false, &previous)] {
            let mut case = base.clone();
            if combined {
                case["messages"][2]["content"]
                    .as_array_mut()
                    .unwrap()
                    .push(json!({"type":"text","text":prompt}));
            } else {
                case["messages"]
                    .as_array_mut()
                    .unwrap()
                    .push(json!({"role":"user","content":prompt}));
            }
            let truncated =
                "[Truncated: showing lines 1–5 of 8 total. Read with offset=6 limit=3.]";
            let expected = Some("Reading file main.rs");
            assert_eq!(
                super::convert_request(&case).unwrap().summary.as_deref(),
                expected
            );
            let messages = case["messages"].as_array_mut().unwrap();
            messages.insert(3, json!({"role":"system","content":truncated}));
            let super::ConvertedRequest { body, summary, .. } =
                super::convert_request(&case).unwrap();
            assert_eq!(summary.as_deref(), expected);
            assert_eq!(
                body["contents"].as_array().unwrap().last().unwrap()["parts"]
                    .as_array()
                    .unwrap()
                    .last()
                    .unwrap()["text"],
                truncated
            );
        }
        let mut ordinary = base.clone();
        ordinary["messages"][2]["content"]
            .as_array_mut()
            .unwrap()
            .push(json!({"type":"text","text":format!("{prompt}\n继续处理") }));
        assert!(super::convert_request(&ordinary).unwrap().summary.is_none());
        let mut incomplete = base;
        incomplete["messages"][2]["content"]
            .as_array_mut()
            .unwrap()
            .pop();
        incomplete["messages"]
            .as_array_mut()
            .unwrap()
            .push(json!({"role":"user","content":prompt}));
        assert!(
            super::convert_request(&incomplete)
                .unwrap()
                .summary
                .is_none()
        );
    }

    #[test]
    fn agent_summary_handles_system_reminders_multiline_previous_and_non_tool_turns() {
        let prompt = format!("{AGENT_SUMMARY_HEADER}{AGENT_SUMMARY_EXAMPLES}");
        let multiline_previous = format!(
            "{AGENT_SUMMARY_HEADER}\nPrevious: \"Checking configuration\nUpdating gateway.rs\" — say something NEW.\n{AGENT_SUMMARY_EXAMPLES}"
        );
        let repeated_fallback = format!(
            "{AGENT_SUMMARY_HEADER}\nPrevious: \"Processing current task\" — say something NEW.\n{AGENT_SUMMARY_EXAMPLES}"
        );
        let reminder = "<system-reminder>\n文件已更新。\n</system-reminder>\n";

        // 1. 工具结果块内附带 <system-reminder> 且含多行 Previous：仍识别为完整工具批次。
        let combined_reminder = json!({"messages":[
            {"role":"user","content":"读取合成文件。"},
            {"role":"assistant","content":[
                {"type":"tool_use","name":"Read","id":"r1","input":{"file_path":"/fixture/main.rs"}},
                {"type":"tool_use","name":"Read","id":"r2","input":{"file_path":"/fixture/lib.rs"}}
            ]},
            {"role":"user","content":[
                {"type":"tool_result","tool_use_id":"r2","content":"示例数据"},
                {"type":"text","text":reminder},
                {"type":"tool_result","tool_use_id":"r1","content":"示例数据"},
                {"type":"text","text":multiline_previous}
            ]}
        ]});
        assert_eq!(
            super::convert_request(&combined_reminder)
                .unwrap()
                .summary
                .as_deref(),
            Some("Reading file main.rs")
        );

        let separate_reminder = json!({"messages":[
            {"role":"user","content":"读取合成文件。"},
            {"role":"assistant","content":[
                {"type":"tool_use","name":"Read","id":"r1","input":{"file_path":"/fixture/main.rs"}}
            ]},
            {"role":"user","content":[
                {"type":"tool_result","tool_use_id":"r1","content":"示例数据"},
                {"type":"text","text":reminder}
            ]},
            {"role":"user","content":[
                {"type":"text","text":reminder},
                {"type":"text","text":prompt}
            ]}
        ]});
        assert_eq!(
            super::convert_request(&separate_reminder)
                .unwrap()
                .summary
                .as_deref(),
            Some("Reading file main.rs")
        );

        // 2. 工具结果与额外普通业务文本混排在同一 user 块内，不误判为纯工具摘要。
        let mixed_extra_text = json!({"messages":[
            {"role":"user","content":"读取合成文件。"},
            {"role":"assistant","content":[
                {"type":"tool_use","name":"Read","id":"r1","input":{"file_path":"/fixture/main.rs"}}
            ]},
            {"role":"user","content":[
                {"type":"tool_result","tool_use_id":"r1","content":"示例数据"},
                {"type":"text","text":"额外业务输入"},
                {"type":"text","text":prompt}
            ]}
        ]});
        assert!(
            super::convert_request(&mixed_extra_text)
                .unwrap()
                .summary
                .is_none()
        );

        // 3. 首轮、纯文本回复轮与工具执行中尚未收齐回执：命中官方模板后本地回退状态。
        for (case, expected) in [
            (
                json!({"messages":[
                    {"role":"user","content":"请先分析架构"},
                    {"role":"user","content":prompt}
                ]}),
                Some("Processing current task"),
            ),
            (
                json!({"messages":[
                    {"role":"user","content":[
                        {"type":"text","text":"请先分析架构"},
                        {"type":"text","text":prompt}
                    ]}
                ]}),
                Some("Processing current task"),
            ),
            (
                json!({"messages":[
                    {"role":"user","content":"你好"},
                    {"role":"assistant","content":"正在分析你的请求。"},
                    {"role":"user","content":prompt}
                ]}),
                Some("Processing current task"),
            ),
            (
                json!({"messages":[
                    {"role":"user","content":"你好"},
                    {"role":"assistant","content":"正在分析你的请求。"},
                    {"role":"user","content":repeated_fallback}
                ]}),
                Some("Working on current task"),
            ),
            (
                json!({"messages":[
                    {"role":"user","content":"运行测试"},
                    {"role":"assistant","content":[
                        {"type":"tool_use","name":"Bash","id":"b1","input":{"command":"cargo test"}}
                    ]},
                    {"role":"user","content":prompt}
                ]}),
                Some("Processing current task"),
            ),
        ] {
            assert_eq!(
                super::convert_request(&case).unwrap().summary.as_deref(),
                expected
            );
        }
    }

    #[test]
    fn messages_prompt_hook_keeps_system_and_tool_continuation_prefix_stable() {
        let main = json!({
            "system": "固定规则",
            "messages": [
                {"role": "user", "content": "查询项目资料"},
                {"role": "system", "content": "项目环境"}
            ]
        });
        let previous = convert_request(&main).unwrap();
        assert_eq!(
            previous["systemInstruction"]["parts"],
            json!([{"text": "固定规则"}, {"text": "项目环境"}])
        );
        let context = "UserPromptSubmit hook additional context: 当前没有活跃任务。";
        for hook_content in [json!(context), json!([{"type": "text", "text": context}])] {
            let mut continuation = main.clone();
            continuation["messages"].as_array_mut().unwrap().extend([
                json!({"role": "assistant", "content": [
                    {"type": "tool_use", "id": "search", "name": "WebSearch", "input": {}},
                    {"type": "tool_use", "id": "read", "name": "Read", "input": {}}
                ]}),
                json!({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "read", "content": "读取结果"},
                    {"type": "tool_result", "tool_use_id": "search", "content": "搜索结果"}
                ]}),
                json!({"role": "system", "content": hook_content}),
            ]);
            let converted = convert_request(&continuation).unwrap();
            let contents = converted["contents"].as_array().unwrap();
            let prefix = previous["contents"].as_array().unwrap();
            assert_eq!(
                converted["systemInstruction"],
                previous["systemInstruction"]
            );
            assert_eq!(contents.len(), prefix.len() + 2);
            assert_eq!(&contents[..prefix.len()], prefix);
            assert_eq!(
                contents.last().unwrap(),
                &json!({"role": "user", "parts": [
                    {"functionResponse": {"id": "read", "name": "Read", "response": {"result": "读取结果"}}},
                    {"functionResponse": {"id": "search", "name": "WebSearch", "response": {"result": "搜索结果"}}},
                    {"text": context}
                ]})
            );
        }
    }

    #[test]
    fn messages_prompt_hook_follows_split_tool_results_in_history() {
        let context = "UserPromptSubmit hook additional context: 追加任务状态。";
        let notification = "并行工具状态补充。";
        let request = json!({"messages": [
            {"role": "user", "content": "读取两份资料"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "first", "name": "Read", "input": {}},
                {"type": "tool_use", "id": "second", "name": "Read", "input": {}}
            ]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "first"}]},
            {"role": "system", "content": context},
            {"role": "system", "content": notification},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "second"}]},
            {"role": "assistant", "content": "已读取。"},
            {"role": "user", "content": "继续。"}
        ]});
        let converted = convert_request(&request).unwrap();
        assert!(converted.get("systemInstruction").is_none());
        assert_eq!(
            converted["contents"][2]["parts"].as_array().unwrap().len(),
            1
        );
        assert_eq!(
            converted["contents"][3]["parts"][0]["functionResponse"]["id"],
            "second"
        );
        assert_eq!(converted["contents"][3]["parts"][1]["text"], context);
        assert_eq!(converted["contents"][3]["parts"][2]["text"], notification);
        assert_eq!(converted["contents"][4]["role"], "model");
    }

    #[test]
    fn messages_tool_result_system_supplements_keep_the_cached_prefix() {
        let supplemental_context = "本轮工具返回的附加状态。".repeat(500);
        let task_notification = "<task-notification><status>completed</status></task-notification>";
        let messages = json!([
            {"role": "user", "content": "检查项目。"},
            {"role": "system", "content": "项目环境"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "a1", "name": "Bash", "input": {}},
                {"type": "tool_use", "id": "a2", "name": "Bash", "input": {}}
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "a2", "content": "结果二"},
                {"type": "tool_result", "tool_use_id": "a1", "content": "结果一"}
            ]},
            {"role": "system", "content": [{"type": "text", "text": supplemental_context}]},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "b1", "name": "Bash", "input": {}},
                {"type": "tool_use", "id": "b2", "name": "Bash", "input": {}},
                {"type": "tool_use", "id": "b3", "name": "Bash", "input": {}}
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "b1", "content": "结果一"},
                {"type": "tool_result", "tool_use_id": "b3", "content": "结果三"},
                {"type": "tool_result", "tool_use_id": "b2", "content": "结果二"}
            ]},
            {"role": "system", "content": task_notification},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "c1", "name": "Bash", "input": {}}
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "c1", "content": "检查完成"}
            ]}
        ]);
        let messages = messages.as_array().unwrap();
        let mut request = json!({
            "system": "固定系统指令",
            "messages": &messages[..2],
            "tools": [{"name": "Bash", "input_schema": {"type": "object"}}]
        });
        let mut previous = convert_request(&request).unwrap();
        assert_eq!(
            previous["systemInstruction"]["parts"],
            json!([{"text": "固定系统指令"}, {"text": "项目环境"}])
        );
        for (end, tool_ids, expected_context) in [
            (5, &["a2", "a1"][..], Some(supplemental_context.as_str())),
            (8, &["b1", "b3", "b2"][..], Some(task_notification)),
            (10, &["c1"][..], None),
        ] {
            request["messages"] = json!(&messages[..end]);
            let converted = convert_request(&request).unwrap();
            assert_eq!(
                converted["systemInstruction"],
                previous["systemInstruction"]
            );
            assert_eq!(converted["tools"], previous["tools"]);
            let prefix = previous["contents"].as_array().unwrap();
            let contents = converted["contents"].as_array().unwrap();
            assert_eq!(contents.len(), prefix.len() + 2);
            assert_eq!(&contents[..prefix.len()], prefix);
            let parts = contents.last().unwrap()["parts"].as_array().unwrap();
            assert_eq!(
                parts.len(),
                tool_ids.len() + usize::from(expected_context.is_some())
            );
            for (part, id) in parts.iter().zip(tool_ids) {
                assert_eq!(part["functionResponse"]["id"], *id);
                assert_eq!(part["functionResponse"]["name"], "Bash");
            }
            if let Some(context) = expected_context {
                assert_eq!(parts.last().unwrap(), &json!({"text": context}));
            }
            previous = converted;
        }
    }

    #[test]
    fn messages_read_truncation_notice_keeps_its_position_across_tool_turns() {
        let notice = "[Truncated: /fixture/large.txt. Showing lines 1–200 of 420 total (24000 tokens). Read with offset=201 limit=200 for the next portion.]";
        let main = json!({
            "system": "固定规则",
            "messages": [
                {"role": "user", "content": "读取资料"},
                {"role": "system", "content": "项目环境"}
            ],
            "tools": [
                {"name": "Read", "input_schema": {"type": "object"}},
                {"name": "Bash", "input_schema": {"type": "object"}}
            ]
        });
        let previous = convert_request(&main).unwrap();
        let mut continuation = main;
        continuation["messages"].as_array_mut().unwrap().extend([
            json!({"role": "assistant", "content": [
                {"type": "tool_use", "id": "read", "name": "Read", "input": {"file_path": "/fixture/large.txt"}},
                {"type": "tool_use", "id": "check", "name": "Bash", "input": {}}
            ]}),
            json!({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "read", "content": "文件片段"},
                {"type": "tool_result", "tool_use_id": "check", "content": "检查结果"}
            ]}),
            json!({"role": "system", "content": [{"type": "text", "text": notice, "cache_control": {"type": "ephemeral"}}]}),
        ]);

        let converted = convert_request(&continuation).unwrap();
        let contents = converted["contents"].as_array().unwrap();
        assert_eq!(
            converted["systemInstruction"],
            previous["systemInstruction"]
        );
        assert_eq!(converted["tools"], previous["tools"]);
        assert_eq!(contents.len(), 3);
        assert_eq!(contents[0], previous["contents"][0]);
        assert_eq!(
            contents[2]["parts"],
            json!([
                {"functionResponse": {"id": "read", "name": "Read", "response": {"result": "文件片段"}}},
                {"functionResponse": {"id": "check", "name": "Bash", "response": {"result": "检查结果"}}},
                {"text": notice}
            ])
        );

        continuation["messages"][4]["content"] = json!(notice);
        continuation["messages"].as_array_mut().unwrap().extend([
            json!({"role": "assistant", "content": "已读取。"}),
            json!({"role": "user", "content": "继续读取。"}),
        ]);
        let next = convert_request(&continuation).unwrap();
        assert_eq!(next["systemInstruction"], converted["systemInstruction"]);
        assert_eq!(next["tools"], converted["tools"]);
        assert_eq!(
            &next["contents"].as_array().unwrap()[..contents.len()],
            contents
        );
        continuation["messages"]
            .as_array_mut()
            .unwrap()
            .push(json!({"role": "system", "content": notice}));
        let unrelated = convert_request(&continuation).unwrap();
        assert_eq!(unrelated["systemInstruction"]["parts"][2]["text"], notice);
        assert_eq!(unrelated["contents"], next["contents"]);
    }

    #[test]
    fn messages_thinking_tier_prefers_valid_manual_budget() {
        for (budget, expected) in [(1024, "low"), (1025, "medium"), (8193, "high")] {
            let request = json!({
                "thinking": {"type": "enabled", "budget_tokens": budget},
                "output_config": {"effort": "max"},
            });
            assert_eq!(thinking_tier(&request), Some(expected));
        }
        let adaptive = json!({
            "thinking": {"type": "adaptive", "display": "updates"},
            "output_config": {"effort": "max"},
        });
        assert_eq!(thinking_tier(&adaptive), Some("xhigh"));
        assert_eq!(
            thinking_tier(&json!({"output_config": {"effort": "unknown"}})),
            None
        );
        assert_eq!(thinking_tier(&json!({})), None);
    }

    #[test]
    fn image_text_preserves_large_data_and_rejects_malformed_parts() {
        // 让校验跨过解码缓冲区边界，并保留末尾无填充字节。
        let data = "YWJj".repeat(16_384) + "YQ";
        let part = json!({"inlineData": {"mimeType": "image/png", "data": data}});
        let expected = format!("![image](data:image/png;base64,{data})");
        assert_eq!(response_text(&part).as_deref(), Some(expected.as_str()));

        for (mime, data) in [
            ("image/svg+xml", "YQ=="),
            ("image/png", "YQ==)"),
            ("image/png", ""),
        ] {
            let part = json!({"inlineData": {"mimeType": mime, "data": data}});
            assert!(response_text(&part).is_none());
        }
    }

    #[test]
    fn short_model_identity_line_filters_only_valid_declarations() {
        use std::borrow::Cow;
        use crate::model::account::AgyClientExtensions;

        assert!(super::model_identity_line("You are powered by the model gemini-4-neon."));
        assert!(super::model_identity_line(
            "You are powered by the model gemini-4-neon. Assistant knowledge cutoff is March 2026."
        ));
        assert!(super::model_identity_line(
            "You are powered by the model named Claude Sonnet 4.5. The exact model ID is claude-sonnet-4-5. Assistant knowledge cutoff is July 2025."
        ));
        // 普通自然语言句子或缺少尾句号/空模型 ID 不得误滤。
        assert!(!super::model_identity_line("You are powered by the model that the user selected."));
        assert!(!super::model_identity_line("You are powered by the model ."));
        assert!(!super::model_identity_line("You are powered by the model gemini-4-neon"));

        let text = "You are powered by the model gemini-4-neon.\n\n保留的用户扩展上下文。";
        let mut filtered: Vec<(bool, Cow<'_, str>)> = Vec::new();
        super::append_extension_text(
            text,
            true,
            AgyClientExtensions {
                model_identity: false,
                ..Default::default()
            },
            &mut filtered,
        );
        let joined_filtered: String = filtered.iter().map(|(_, s)| s.as_ref()).collect();
        assert_eq!(joined_filtered.trim(), "保留的用户扩展上下文。");

        let mut kept: Vec<(bool, Cow<'_, str>)> = Vec::new();
        super::append_extension_text(
            text,
            true,
            AgyClientExtensions {
                model_identity: true,
                ..Default::default()
            },
            &mut kept,
        );
        let joined_kept: String = kept.iter().map(|(_, s)| s.as_ref()).collect();
        assert!(joined_kept.contains("You are powered by the model gemini-4-neon."));
        assert!(joined_kept.contains("保留的用户扩展上下文。"));
    }
}
