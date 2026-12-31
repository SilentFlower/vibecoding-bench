//! 工具批配对、后缀检查、扩展键与前驱匹配。

use super::*;
use crate::service::tui_tool_history::is_transport_field;

pub(super) fn has_tool_result(body: &Value) -> bool {
    body["contents"].as_array().is_some_and(|contents| {
        contents.iter().any(|content| {
            content["parts"].as_array().is_some_and(|parts| {
                parts
                    .iter()
                    .any(|part| part.get("functionResponse").is_some())
            })
        })
    })
}

/// 检查最后一个模型轮之后（或无模型轮时的整段输入）是否包含工具结果。
/// @param body Gemini 形态请求体。
/// @return 当前尾轮存在工具结果（含无前置模型轮的孤立结果）时为真。
pub(super) fn has_trailing_tool_result(body: &Value) -> bool {
    let Some(contents) = body["contents"].as_array() else {
        return false;
    };
    let start = contents
        .iter()
        .rposition(|content| content["role"] == "model")
        .map_or(0, |index| index + 1);
    contents[start..].iter().any(|content| {
        content["parts"].as_array().is_some_and(|parts| {
            parts
                .iter()
                .any(|part| part.get("functionResponse").is_some())
        })
    })
}

pub(super) fn paired_tool_history(body: &Value) -> bool {
    ToolBatch::read(body)
        .ok()
        .flatten()
        .is_some_and(|batch| batch.pair(&batch.calls).is_some())
}

pub(super) fn requested_media(body: &Value, messages_protocol: bool) -> Result<BTreeSet<&str>, AppError> {
    let supported_non_images = [
        "audio/wav",
        "audio/x-wav",
        "audio/mpeg",
        "audio/ogg",
        "audio/flac",
        "application/pdf",
    ];
    let mut media = BTreeSet::new();
    for (index, content) in body["contents"]
        .as_array()
        .into_iter()
        .flatten()
        .enumerate()
    {
        for (part_index, part) in content["parts"]
            .as_array()
            .into_iter()
            .flatten()
            .enumerate()
        {
            if messages_protocol
                && let Some(blocks) = part
                    .pointer("/functionResponse/response/result")
                    .and_then(Value::as_array)
            {
                // Messages 工具回包中的标准 base64 媒体块保留原始投影，按 media_type 统一补采以便模型能力准入、GIF 策略与 PDF 渲染门禁。
                for (block_index, block) in blocks.iter().enumerate() {
                    if block["source"]["type"] != "base64" {
                        continue;
                    }
                    let field = || {
                        Some(format!(
                            "contents[{index}].parts[{part_index}].functionResponse.response.result[{block_index}].source"
                        ))
                    };
                    match block["type"].as_str() {
                        Some("document") => {
                            if let Some(mime) = block["source"]["media_type"].as_str()
                                && (mime == "application/pdf"
                                    || AGY_IMAGE_MIME_TYPES.contains(&mime)
                                    || AGY_VIDEO_MIME_TYPES.contains(&mime))
                            {
                                media.insert(mime);
                            }
                        }
                        Some("image" | "video") => {
                            let Some(mime) = block["source"]["media_type"].as_str() else {
                                return Err(AppError::AgyInput {
                                    reason: "AGY_INVALID_MEDIA",
                                    message: "内嵌媒体缺少 MIME 类型",
                                    field: field(),
                                });
                            };
                            if !AGY_IMAGE_MIME_TYPES.contains(&mime)
                                && !AGY_VIDEO_MIME_TYPES.contains(&mime)
                            {
                                return Err(AppError::AgyInput {
                                    reason: "AGY_UNSUPPORTED_MEDIA_TYPE",
                                    message: "AGY 入口不支持该媒体类型",
                                    field: field(),
                                });
                            }
                            media.insert(mime);
                        }
                        _ => {}
                    }
                }
            }
            let nested = part.pointer("/functionResponse/parts").and_then(Value::as_array)
                .into_iter().flatten().enumerate().map(|(n, item)| (Some(n), item));
            // Gemini 只在这些标准位置声明附件。业务结果中的同名 JSON 字段保持普通数据。
            for (attachment, part) in std::iter::once((None, part)).chain(nested) {
                for name in ["inlineData", "inline_data"] {
                    if let Some(value) = part.get(name) {
                        let mime = value
                            .get("mimeType")
                            .or_else(|| value.get("mime_type"))
                            .and_then(Value::as_str);
                        let field = Some(match attachment {
                            None => format!("contents[{index}].parts[{part_index}].{name}"),
                            Some(n) => format!("contents[{index}].parts[{part_index}].functionResponse.parts[{n}].{name}"),
                        });
                        let Some(mime) = mime else {
                            return Err(AppError::AgyInput {
                                reason: "AGY_INVALID_MEDIA",
                                message: "内嵌媒体缺少 MIME 类型",
                                field,
                            });
                        };
                        if !AGY_IMAGE_MIME_TYPES.contains(&mime)
                            && !AGY_VIDEO_MIME_TYPES.contains(&mime)
                            && !supported_non_images.contains(&mime)
                        {
                            return Err(AppError::AgyInput {
                                reason: "AGY_UNSUPPORTED_MEDIA_TYPE",
                                message: "AGY 入口不支持该媒体类型",
                                field,
                            });
                        }
                        media.insert(mime);
                    }
                }
            }
        }
    }
    Ok(media)
}

pub(super) fn pair_tool_responses(calls: &[Value], responses: &[&Value]) -> Option<Vec<usize>> {
    if calls.len() != responses.len() {
        return None;
    }
    let mut claimed = vec![false; calls.len()];
    let mut indices = vec![None; responses.len()];
    // 先保留可由 ID 唯一核对的位置，避免较早到达的无 ID 结果占用它。
    for (response, index) in responses.iter().zip(&mut indices) {
        let name = response["name"].as_str().filter(|name| !name.is_empty())?;
        if !response["response"].is_object() {
            return None;
        }
        let has_name = calls.iter().any(|call| call["name"] == name);
        let identifier = match response.get("id") {
            Some(id) => id.as_str().filter(|id| !id.is_empty())?,
            None if !has_name => name,
            None => continue,
        };
        let mut matches = calls
            .iter()
            .enumerate()
            .filter(|(_, call)| (!has_name || call["name"] == name) && call["id"] == identifier);
        let call_index = matches.next()?.0;
        if matches.next().is_some() || claimed[call_index] {
            return None;
        }
        claimed[call_index] = true;
        *index = Some(call_index);
    }
    // 不同工具可交错完成，无 ID 的结果只跟随同名调用的相对顺序。
    for (response, index) in responses.iter().zip(&mut indices) {
        if index.is_some() {
            continue;
        }
        let call_index = calls
            .iter()
            .zip(&claimed)
            .position(|(call, used)| !used && call["name"] == response["name"])?;
        claimed[call_index] = true;
        *index = Some(call_index);
    }
    indices.into_iter().collect()
}

pub(super) const CUT_OFF_REWRITE: &str = "Your response above was cut off mid-stream and only your next message is delivered. Write the complete response again from the start — no apology, no mention of the cut-off.";

/// 从请求末尾提取的完整函数调用、结果位置与固定重写提示。
pub(super) struct ToolBatch<'a> {
    pub(super) contents: &'a [Value],
    pub(super) model_index: usize,
    pub(super) calls: Vec<Value>,
    pub(super) responses: Vec<(usize, usize, &'a Value)>,
    pub(super) archive_only: bool,
    pub(super) rewrite: Option<(usize, usize)>,
}

/// 本次提交的工具结果及既有用户分片数量和摘要。连续用户消息的分行方式不参与核对。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) struct SubmittedToolInput {
    pub(super) count: usize,
    pub(super) digest: [u8; 32],
}

pub(super) fn tool_mismatch(index: Option<usize>) -> AppError {
    AppError::AgyInput {
        reason: "AGY_TOOL_RESULT_MISMATCH",
        message: "工具结果与原批次或会话不匹配",
        field: index.map(|index| format!("contents[{index}]")),
    }
}

pub(super) fn continuation_terminal(receipt: &Receipt, reason: &'static str) -> AppError {
    AppError::AgyToolContinuationTerminal {
        request_id: if receipt.attempt.is_empty() {
            &receipt.source
        } else {
            &receipt.attempt
        }
        .clone(),
        reason,
    }
}

/// 检查末尾是否另有用户输入。@param contents Gemini 消息。@param system_context 要排除的系统文本区间。
/// @return 最后一项结果之后有新文字或图片时为真。
pub(super) fn has_followup_after_results(
    contents: &[Value],
    system_context: &[messages::TurnSystemContext],
) -> bool {
    has_user_suffix(contents, system_context, followup_part)
}

pub(super) fn has_user_suffix(
    contents: &[Value],
    system_context: &[messages::TurnSystemContext],
    include: fn(&Value) -> bool,
) -> bool {
    for (message, row) in contents.iter().enumerate().rev() {
        if row.get("role").is_some_and(|role| role != "user") {
            break;
        }
        let Some(parts) = row["parts"].as_array() else {
            continue;
        };
        let context = system_context.iter().rfind(|span| span.message == message);
        for (index, part) in parts.iter().enumerate().rev() {
            if context.is_some_and(|span| (span.start..span.end).contains(&index)) {
                continue;
            }
            if part.get("functionResponse").is_some() {
                return false;
            }
            if include(part) {
                return true;
            }
        }
    }
    false
}

pub(super) fn followup_part(part: &Value) -> bool {
    user_text_part(part).is_some_and(|s| {
        !s.trim().is_empty() && s != CUT_OFF_REWRITE && !messages::is_system_reminder_part(part)
    }) || is_user_image_part(part)
}

pub(super) fn user_text_part(part: &Value) -> Option<&str> {
    let fields = part.as_object()?;
    if fields
        .keys()
        .any(|key| !matches!(key.as_str(), "text" | "thought"))
        || fields.get("thought").is_some_and(|value| value != false)
    {
        return None;
    }
    fields.get("text")?.as_str()
}

pub(super) fn is_user_image_part(part: &Value) -> bool {
    part.as_object().is_some_and(|fields| {
        fields.len() == 1
            && fields
                .get("inlineData")
                .or_else(|| fields.get("inline_data"))
                .is_some_and(Value::is_object)
    })
}

/// 识别可用完整历史接续的普通文字或图片追问。@param body 已转换的 Messages 正文。
/// @return 普通末轮包含文字、图片或独立提醒，且没有旧断流提示或工具回填时为真。
pub(super) fn messages_history_followup(body: &Value) -> bool {
    let Some(contents) = body["contents"].as_array() else {
        return false;
    };
    if contents.len() < 2 {
        return false;
    }
    // 客户端可把提醒和空白拆为独立 user 行。检查整个末轮，避免遮住前面的图片或旧工具结果。
    let mut has_input = false;
    for row in contents
        .iter()
        .rev()
        .take_while(|row| row["role"] == "user")
    {
        let Some(parts) = row["parts"].as_array() else {
            return false;
        };
        for part in parts {
            if let Some(text) = user_text_part(part) {
                if text == CUT_OFF_REWRITE {
                    return false;
                }
                has_input |= !text.trim().is_empty();
            } else if is_user_image_part(part) {
                has_input = true;
            } else {
                return false;
            }
        }
    }
    has_input
}

pub(super) fn text_history_conflict() -> AppError {
    agy_tui_session_error("agy_tui_session_uncertain", true)
        .expect("普通文本待核对使用已有会话错误")
}

impl<'a> ToolBatch<'a> {
    pub(super) fn read(body: &'a Value) -> Result<Option<Self>, AppError> {
        let Some(contents) = body["contents"].as_array() else {
            return Ok(None);
        };
        let Some(end) = contents.len().checked_sub(1) else {
            return Ok(None);
        };
        let is_rewrite = |part: &Value| {
            part.as_object().is_some_and(|part| part.len() == 1) && part["text"] == CUT_OFF_REWRITE
        };
        let Some(model_index) = contents
            .iter()
            .rposition(|content| content["role"] == "model")
        else {
            return if has_tool_result(body) && !has_followup_after_results(contents, &[]) {
                Err(tool_mismatch(Some(end)))
            } else {
                Ok(None)
            };
        };
        let calls: Vec<_> = contents[model_index]["parts"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|part| part.get("functionCall").cloned())
            .collect();
        let mut responses = Vec::new();
        let mut rewrite = None;
        let mut text_seen = false;
        let mut interleaved = false;
        for (index, content) in contents.iter().enumerate().skip(model_index + 1) {
            if content.get("role").is_some_and(|role| role != "user") {
                return Err(tool_mismatch(Some(index)));
            }
            let parts = content["parts"]
                .as_array()
                .ok_or_else(|| tool_mismatch(Some(index)))?;
            for (part_index, part) in parts.iter().enumerate() {
                if let Some(response) = part.get("functionResponse") {
                    interleaved |= text_seen;
                    responses.push((index, part_index, response));
                } else if part.get("text").is_some() {
                    text_seen = true;
                    if is_rewrite(part) && !responses.is_empty() && rewrite.is_none() {
                        rewrite = Some((index, part_index));
                    }
                }
            }
        }
        if responses.is_empty() {
            return Ok(None);
        }
        let mut ids = BTreeSet::new();
        let valid_calls = calls.iter().all(|call| {
            call["name"].as_str().is_some_and(|name| !name.is_empty())
                && call.get("args").is_none_or(Value::is_object)
                && call.get("id").is_none_or(|id| {
                    id.as_str().is_some_and(|id| !id.is_empty() && ids.insert(id))
                })
        });
        let archive_only = interleaved || !valid_calls || calls.len() != responses.len();
        if archive_only && !has_followup_after_results(contents, &[]) {
            return Err(tool_mismatch(Some(end)));
        }
        Ok(Some(Self {
            contents,
            model_index,
            calls,
            responses,
            archive_only,
            rewrite,
        }))
    }

    pub(super) fn prefix(&self) -> &[Value] {
        &self.contents[..self.model_index]
    }

    /// 核对最后一项工具回填之后的普通用户文本。@return 原 RPC 能携带这批追加内容时为真。
    pub(super) fn has_plain_text_suffix(&self) -> bool {
        if self.archive_only || self.rewrite.is_some() {
            return false;
        }
        let &(last, part, _) = self.responses.last().expect("工具批次含结果");
        self.contents[last..]
            .iter()
            .enumerate()
            .all(|(offset, row)| {
                row["parts"].as_array().is_some_and(|parts| {
                    let start = if offset == 0 { part + 1 } else { 0 };
                    parts[start..].iter().all(|item| {
                        item.as_object().is_some_and(|fields| {
                            fields
                                .keys()
                                .all(|key| matches!(key.as_str(), "text" | "thought"))
                        }) && item["text"].is_string()
                            && item.get("thought").is_none_or(|value| value == false)
                    })
                })
            })
    }

    pub(super) fn signature_keys(&self) -> impl Iterator<Item = Option<String>> + '_ {
        self.contents[self.model_index]["parts"]
            .as_array()
            .into_iter()
            .flatten()
            .filter(|part| part.get("functionCall").is_some())
            .map(|part| part.get("thoughtSignature").map(receipts::digest))
    }

    pub(super) fn matches_signatures(&self, expected: &[Option<String>]) -> bool {
        self.calls.len() == expected.len()
            && self.contents[self.model_index]["parts"]
                .as_array()
                .into_iter()
                .flatten()
                .filter(|part| part.get("functionCall").is_some())
                .zip(expected)
                .all(|(part, known)| match part.get("thoughtSignature") {
                    None => true,
                    Some(value) => {
                        // 原生调用无签名时，允许 Gemini 中转/客户端（如 new-api、pi）注入的已知绕过占位签名。
                        (known.is_none()
                            && value.as_str().is_some_and(is_gemini_bypass_signature))
                            || Some(receipts::digest(value)) == *known
                    }
                })
    }

    pub(super) fn pair(&self, calls: &[Value]) -> Option<Vec<usize>> {
        if self.archive_only {
            return None;
        }
        let results: Vec<_> = self.responses.iter().map(|(_, _, value)| *value).collect();
        pair_tool_responses(calls, &results)
    }

    pub(super) fn replay_body<'b>(&self, body: &'b Value) -> Cow<'b, Value> {
        let Some((index, part)) = self.rewrite else {
            return Cow::Borrowed(body);
        };
        // 只剥离固定恢复提示以定位原批次。生成时仍保留实际用户指令。
        let mut normalized = body.clone();
        let contents = normalized["contents"].as_array_mut().unwrap();
        let parts = contents[index]["parts"].as_array_mut().unwrap();
        parts.remove(part);
        if parts.is_empty() {
            contents.remove(index);
        }
        Cow::Owned(normalized)
    }

    pub(super) fn body_key(&self, token: i64, model: &str, body: &Value) -> Result<String, AppError> {
        Ok(ReplayKey::new(token, model, &self.replay_body(body))?.digest())
    }

    /// 严格批次键已绑定模型轮之前的历史。这里只核对原调用、回填和先前真实输入。
    /// @param system_context 由转换器追加的系统文本。@param previous 原输入边界，初次提交时为空。
    /// @return 初次提交的摘要，或本次含新增文字或图片时原有分片的摘要。
    pub(super) fn submitted_input(
        &self,
        system_context: &[messages::TurnSystemContext],
        previous: Option<usize>,
    ) -> Option<SubmittedToolInput> {
        // 转换器在下一个模型轮前统一追加补充。末轮最多有一个这样的区间。
        let context = system_context.last();
        let mut parts = Vec::new();
        let mut appended = false;
        for (message, row) in self.contents.iter().enumerate().skip(self.model_index + 1) {
            for (index, part) in row["parts"].as_array()?.iter().enumerate() {
                if context.is_some_and(|span| {
                    span.message == message && (span.start..span.end).contains(&index)
                }) || user_text_part(part).is_some() && !followup_part(part)
                {
                    continue;
                }
                if previous == Some(parts.len()) {
                    appended |= followup_part(part);
                } else {
                    parts.push(SortedJson(part));
                }
            }
        }
        if previous.is_some() && !appended {
            return None;
        }
        // 新系统词、工具目录和生成参数属于本次独立生成。重读仍核对完整正文。
        let mut hash = Sha256::new();
        serde_json::to_writer(
            &mut hash,
            &(SortedJson(&self.contents[self.model_index]), &parts),
        )
        .expect("已验证的 JSON 可序列化");
        Some(SubmittedToolInput {
            count: parts.len(),
            digest: hash.finalize().into(),
        })
    }

    /// 核对升级前的正文摘要。按原顺序逐步延长前缀，避免每多一块追问就重算整段历史和图片。
    /// @param body Messages 投影。@param system_context 当轮补充。@param submitted 原完整摘要。
    /// @return 旧正文可精确还原且其后含新问题时为真。
    pub(super) fn matches_previous_input(
        &self,
        body: &Value,
        system_context: &[messages::TurnSystemContext],
        submitted: &str,
    ) -> bool {
        let mut expected = [0; 32];
        if decode_to_slice(submitted, &mut expected).is_err() {
            return false;
        }
        let &(result_row, result_part, _) = self.responses.last().expect("工具批次含结果");
        let span = system_context
            .last()
            .filter(|span| span.message > self.model_index);
        let parts = |i: usize| {
            self.contents[i]["parts"]
                .as_array()
                .expect("已核对工具回填")
        };
        let context = span.map_or(&[][..], |span| &parts(span.message)[span.start..span.end]);
        let end = |i| {
            span.filter(|span| span.message == i)
                .map_or_else(|| parts(i).len(), |span| span.start)
        };
        let Some(last_input) = (result_row..self.contents.len()).rev().find_map(|i| {
            parts(i)[..end(i)]
                .iter()
                .rposition(followup_part)
                .map(|j| (i, j))
        }) else {
            return false;
        };

        // convert_request 的顶层可选字段按 SortedJson 顺序都位于 contents 之后。
        // 旧请求可能尚未设置任何选项。两种情况都必须逐字命中原 SHA-256。
        let options: BTreeMap<_, _> = body
            .as_object()
            .expect("Messages 投影")
            .iter()
            .filter(|(key, _)| *key != "contents")
            .map(|(key, value)| (key, SortedJson(value)))
            .collect();
        let mut suffix = serde_json::to_vec(&options).expect("投影选项可序列化");
        suffix[0] = b',';
        let matches = |mut hash: Sha256| {
            hash.update(br#"],"role":"user"}]"#);
            hash.clone().chain_update(b"}").finalize().as_slice() == expected
                || !options.is_empty()
                    && hash.chain_update(&suffix).finalize().as_slice() == expected
        };
        let mut prefix = Sha256::new();
        prefix.update(br#"{"contents":["#);
        for (i, row) in self.contents[..result_row].iter().enumerate() {
            if i != 0 {
                prefix.update(b",");
            }
            serde_json::to_writer(&mut prefix, &SortedJson(row)).expect("已核对历史");
        }
        for i in result_row..=last_input.0 {
            let mut first = true;
            for (j, part) in parts(i)[..end(i)].iter().enumerate() {
                if (i, j) == last_input {
                    return false;
                }
                if Some((i, j)) == self.rewrite {
                    continue;
                }
                if first {
                    prefix.update(br#",{"parts":["#);
                    first = false;
                } else {
                    prefix.update(b",");
                }
                serde_json::to_writer(&mut prefix, &SortedJson(part)).expect("已核对分片");
                if (i, j) < (result_row, result_part) {
                    continue;
                }
                if matches(prefix.clone()) {
                    return true;
                }
                if !context.is_empty() {
                    // 旧补充会随新问题移动到最后一行，核对时把它接回候选边界。
                    let mut with_context = prefix.clone();
                    for part in context {
                        with_context.update(b",");
                        serde_json::to_writer(&mut with_context, &SortedJson(part))
                            .expect("已核对补充");
                    }
                    if matches(with_context) {
                        return true;
                    }
                }
            }
            if !first {
                prefix.update(br#"],"role":"user"}"#);
            }
        }
        false
    }
}

/// 用消息级扩展和实际用户输入核对重读。仅借用原图文，避免为大媒体构建第二份投递副本。
/// @param body 原始投影。@param context 消息来源。@param batch 原工具批次，可选。
/// @param options Messages 本轮的条目选择，Gemini 原生入口为空。@return 省略顶层指令后的正文摘要。
pub(super) fn extension_body_key(
    body: &Value,
    context: &[messages::TurnSystemContext],
    batch: Option<&ToolBatch<'_>>,
    options: Option<AgyClientExtensions>,
) -> String {
    let normalized = match (options, batch) {
        (None, Some(batch)) => batch.replay_body(body),
        _ => Cow::Borrowed(body),
    };
    let fields: BTreeMap<_, _> = normalized
        .as_object()
        .expect("已验证的生成请求")
        .iter()
        .filter(|(name, _)| {
            *name != "systemInstruction" && (options.is_none() || *name != "contents")
        })
        .map(|(name, value)| (name, SortedJson(value)))
        .collect();
    let Some(options) = options else {
        return receipts::digest(("native_with_extensions", fields));
    };
    // Messages 只有 role 与 parts。按原下标跳过随轮系统补充和固定重写提示，避免重复计算和复制媒体。
    let rewrite = batch.and_then(|batch| batch.rewrite);
    let mut spans = context.iter().peekable();
    let history: Vec<_> = body["contents"]
        .as_array()
        .expect("Messages 历史")
        .iter()
        .enumerate()
        .filter_map(|(message, row)| {
            let span = spans.next_if(|span| span.message == message);
            let parts: Vec<_> = row["parts"]
                .as_array()
                .expect("Messages 分片")
                .iter()
                .enumerate()
                .filter(|(index, part)| {
                    Some((message, *index)) != rewrite
                        && !span.is_some_and(|span| (span.start..span.end).contains(index))
                        && !(row["role"] == "user" && messages::omit_client_reminder(part, options))
                })
                .map(|(_, part)| SortedJson(part))
                .collect();
            (!parts.is_empty()).then_some((&row["role"], parts))
        })
        .collect();
    receipts::digest((
        "native_with_extensions",
        fields,
        history,
        extension_turns(body, context, options),
    ))
}

/// 以用户轮次和筛选后的分片作为扩展身份。@param body 归一化正文。@param context 消息来源。
/// @param options 本轮的条目选择。@return 有扩展的用户轮次及对应分片。
pub(super) fn extension_turns<'a>(
    body: &'a Value,
    context: &[messages::TurnSystemContext],
    options: AgyClientExtensions,
) -> Vec<(usize, Vec<(bool, Cow<'a, str>)>)> {
    context
        .iter()
        .filter_map(|span| {
            let text = span.extensions(body, options);
            (!text.is_empty()).then_some((span.turn, text))
        })
        .collect()
}

/// 给已核验的工具后追问分别计算完整、忽略和仅保留扩展的身份。原入站与派发正文保留。
/// @param parent 原工具回执。@param prefix 当前前文身份。@param raw 升级前完整正文的摘要。@param batch 已核验的工具组。
/// @param body 当前投影。@param system_context 随轮补充。@return 三种输入范围可共同查询的追问键。
pub(super) fn tui_followup_key(
    parent: &Receipt,
    prefix: &str,
    raw: &str,
    batch: &ToolBatch<'_>,
    body: &Value,
    system_context: &[messages::TurnSystemContext],
) -> BatchKey {
    // 1.5.20 交互内核把这四项报告为 native_default。停止序列、工具目录等仍影响响应。
    const DEFAULTS: [&str; 4] = ["temperature", "topP", "topK", "maxOutputTokens"];
    let generation: BTreeMap<_, _> = body["generationConfig"]
        .as_object()
        .into_iter()
        .flatten()
        .filter(|(name, value)| !DEFAULTS.contains(&name.as_str()) || !value.is_number())
        .map(|(name, value)| (name, SortedJson(value)))
        .collect();
    let options: BTreeMap<_, _> = body
        .as_object()
        .expect("Messages 投影")
        .iter()
        .filter(|(name, _)| {
            !matches!(
                name.as_str(),
                "contents" | "generationConfig" | "systemInstruction"
            )
        })
        .map(|(name, value)| (name, SortedJson(value)))
        .collect();
    // 模型与旧历史已绑定在父批次。复用实际输入证明，免去为两套策略复制或反复散列大图。
    let system: Vec<_> = body["systemInstruction"]["parts"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(messages::followup_system_text)
        .collect();
    let turn: Vec<_> = system_context
        .iter()
        .flat_map(|span| {
            let parts = body["contents"][span.message]["parts"]
                .as_array()
                .expect("Messages 补充");
            parts[span.start..span.end]
                .iter()
                .filter_map(messages::followup_system_text)
        })
        .collect();
    // 原工具输入证明只核对已提交的结果和实质追问。新追问还要区分项目规则及其他可见提醒。
    // 提醒记录相对于普通分片的位置，连续用户行分拆后仍可重读。图片和工具数据只参与一次公共摘要。
    let input = batch
        .submitted_input(system_context, None)
        .expect("已核对的追问");
    let mut history = Vec::new();
    let mut reminders = Vec::new();
    let mut position = 0;
    let mut spans = system_context.iter().peekable();
    for (message, row) in batch.contents.iter().enumerate() {
        let span = spans.next_if(|span| span.message == message);
        let mut parts = Vec::new();
        for (index, part) in row["parts"]
            .as_array()
            .expect("Messages 分片")
            .iter()
            .enumerate()
        {
            if span.is_some_and(|span| (span.start..span.end).contains(&index)) {
                continue;
            }
            if row["role"] == "user" && messages::is_system_reminder_part(part) {
                reminders.push((position, part));
                continue;
            }
            if message < batch.model_index {
                parts.push(SortedJson(part));
            }
            position += 1;
        }
        if !parts.is_empty() {
            history.push((&row["role"], parts));
        }
    }
    let common = receipts::digest((&history, &options, &generation));
    BatchKey::followup(
        parent,
        raw,
        &input,
        (prefix, options, generation),
        (system, turn),
        |selection| {
            let kept: Vec<_> = reminders
                .iter()
                .filter(|(_, part)| !messages::omit_client_reminder(part, selection))
                .map(|(position, part)| (position, SortedJson(part)))
                .collect();
            receipts::digest((
                &common,
                kept,
                extension_turns(body, system_context, selection),
            ))
        },
    )
}

/// 仅在 Messages 投影中按顺序比较连续的普通用户分片。模型行和工具结果行保留原边界。
/// @param rows 用户、模型及工具历史。@return 按实际发送顺序借用的完整行或用户分片。
pub(super) fn messages_prefix_parts(rows: &[Value]) -> impl Iterator<Item = (bool, &Value)> {
    rows.iter().flat_map(|row| {
        let plain = row["parts"].as_array().filter(|parts| {
            row["role"] == "user"
                && !parts.is_empty()
                && parts
                    .iter()
                    .all(|part| user_text_part(part).is_some() || is_user_image_part(part))
        });
        let entries = plain.map_or_else(|| std::slice::from_ref(row), Vec::as_slice);
        entries.iter().map(move |entry| (plain.is_some(), entry))
    })
}

/// 识别 Gemini 中转/客户端（如 `new-api`、`pi`、Go `google-genai-sdk` / AGY CLI）在原调用无签名时注入的占位绕过签名。
/// Go SDK 的 `Part.ThoughtSignature` 为 `[]byte`，序列化后呈 base64 形态，因此同时兼容明文与标准 base64 编码。
/// @param value 入站 `thoughtSignature` 原文。@return 属于已知占位签名时为真。
pub(in crate::service) fn is_gemini_bypass_signature(value: &str) -> bool {
    matches!(
        value,
        "context_engineering_is_the_way_to_go"
            | "skip_thought_signature_validator"
            | "Y29udGV4dF9lbmdpbmVlcmluZ19pc190aGVfd2F5X3RvX2dv"
            | "c2tpcF90aG91Z2h0X3NpZ25hdHVyZV92YWxpZGF0b3I="
    )
}

/// 判断持久化回执是否归属无会话绑定的匿名首轮工具链。
/// @param scope 回执中记录的 `scope` 字段。@return 不含会话后缀时为真。
pub(super) fn is_unbound_receipt_scope(scope: &str) -> bool {
    scope.is_empty() || scope == "tui:" || scope == TUI_PARKED_SCOPE
}

/// 比较 Gemini 入口的历史前缀单行，兼容缺省 `"role":"user"` 以及中转注入的占位签名和被剥离的历史调用 ID。
/// @param actual 本次入站前缀行。@param expected 原工具轮记录的前缀行。@return 语义等价时为真。
pub(super) fn gemini_prefix_turn_matches(actual: &Value, expected: &Value) -> bool {
    if json_matches(actual, expected, false) {
        return true;
    }
    let (Some(actual_obj), Some(expected_obj)) = (actual.as_object(), expected.as_object()) else {
        return false;
    };
    let actual_role = actual_obj
        .get("role")
        .and_then(Value::as_str)
        .unwrap_or("user");
    let expected_role = expected_obj
        .get("role")
        .and_then(Value::as_str)
        .unwrap_or("user");
    if actual_role != expected_role {
        return false;
    }
    if actual_obj
        .keys()
        .any(|key| key != "role" && key != "parts" && expected_obj.get(key) != actual_obj.get(key))
        || expected_obj
            .keys()
            .any(|key| key != "role" && key != "parts" && actual_obj.get(key) != expected_obj.get(key))
    {
        return false;
    }
    let (Some(actual_parts), Some(expected_parts)) = (
        actual_obj.get("parts").and_then(Value::as_array),
        expected_obj.get("parts").and_then(Value::as_array),
    ) else {
        return false;
    };
    if actual_parts.len() != expected_parts.len() {
        return false;
    }
    actual_parts
        .iter()
        .zip(expected_parts)
        .all(|(actual_part, expected_part)| {
            if json_matches(actual_part, expected_part, false) {
                return true;
            }
            let (Some(a_obj), Some(e_obj)) = (actual_part.as_object(), expected_part.as_object())
            else {
                return false;
            };
            // 检查除中转注入或移除的已知占位 thoughtSignature 外，键集合双向一致（P0-1）。
            let is_bypass_sig = |key: &str, val: &Value| {
                actual_role == "model"
                    && key == "thoughtSignature"
                    && val.as_str().is_some_and(is_gemini_bypass_signature)
            };
            let a_keys_ok = a_obj
                .iter()
                .all(|(key, val)| e_obj.contains_key(key) || is_bypass_sig(key, val));
            let e_keys_ok = e_obj
                .iter()
                .all(|(key, val)| a_obj.contains_key(key) || is_bypass_sig(key, val));
            if !a_keys_ok || !e_keys_ok {
                return false;
            }
            e_obj.iter().all(|(key, e_val)| {
                if is_bypass_sig(key, e_val) {
                    return a_obj
                        .get(key)
                        .is_none_or(|a_val| a_val.as_str().is_some_and(is_gemini_bypass_signature));
                }
                let Some(a_val) = a_obj.get(key) else {
                    return false;
                };
                if json_matches(a_val, e_val, false) {
                    return true;
                }
                // 早期历史轮中的 functionCall/functionResponse 可能在后续回传中被中转剥离 id。
                if matches!(key.as_str(), "functionCall" | "functionResponse")
                    && let (Some(a_call), Some(e_call)) = (a_val.as_object(), e_val.as_object())
                    && !a_call.contains_key("id")
                    && e_call.contains_key("id")
                {
                    return a_call.len() + 1 == e_call.len()
                        && a_call.iter().all(|(k, v)| {
                            e_call
                                .get(k)
                                .is_some_and(|ev| json_matches(v, ev, false))
                        });
                }
                false
            })
        })
}

/// 将入站角色值归一化为受控枚举（`user` / `model`），避免将未校验的任意外部字符串写入诊断。
/// @param raw 入站 `role` 原始值。@param default_user 缺省时是否按 Gemini 契约视为 `user`。@return 受控角色名。
fn normalized_role(raw: Option<&str>, default_user: bool) -> Option<&'static str> {
    match raw {
        Some("user") => Some("user"),
        Some("model") => Some("model"),
        None if default_user => Some("user"),
        _ => None,
    }
}

/// 分类单个差异片段或消息行的受控块类型及提醒标记，仅产出固定枚举，绝不保留正文内容。
/// @param actual 本次入站分片或消息行。@param expected 原热轮分片或消息行。
/// @param plain_user 是否为扁平化后的普通用户分片。@param default_user 缺省角色是否按 Gemini 规则视为 `user`。
/// @return (受控差异类型, 角色名, 是否命中系统提醒)。
fn classify_prefix_diff(
    actual: &Value,
    expected: &Value,
    plain_user: bool,
    default_user: bool,
) -> (&'static str, Option<String>, Option<bool>) {
    let classify_part = |part: &Value| -> (&'static str, Option<bool>) {
        if part.get("functionResponse").is_some() {
            ("prefix_tool_result", None)
        } else if part.get("functionCall").is_some() {
            ("prefix_tool_call", None)
        } else if part.get("inlineData").is_some() || part.get("inline_data").is_some() {
            ("prefix_media", None)
        } else if part.get("text").is_some() {
            ("prefix_text", Some(messages::is_system_reminder_part(part)))
        } else {
            ("prefix_other", None)
        }
    };
    if plain_user {
        let (kind_a, rem_a) = classify_part(actual);
        let (kind_e, rem_e) = classify_part(expected);
        let kind = if kind_a == kind_e {
            kind_a
        } else if kind_a == "prefix_text" || kind_e == "prefix_text" {
            "prefix_text"
        } else {
            "prefix_other"
        };
        let is_rem = match (rem_a, rem_e) {
            (Some(a), Some(e)) => Some(a || e),
            (Some(a), None) => Some(a),
            (None, Some(e)) => Some(e),
            (None, None) => None,
        };
        return (kind, Some("user".into()), is_rem);
    }
    let role_a = normalized_role(actual.get("role").and_then(Value::as_str), default_user);
    let role_e = normalized_role(expected.get("role").and_then(Value::as_str), default_user);
    let role = role_a.or(role_e).map(str::to_owned);
    if role_a != role_e {
        return ("prefix_other", role, None);
    }
    if let (Some(parts_a), Some(parts_e)) = (
        actual.get("parts").and_then(Value::as_array),
        expected.get("parts").and_then(Value::as_array),
    ) {
        if let Some((pa, pe)) = parts_a
            .iter()
            .zip(parts_e.iter())
            .find(|(pa, pe)| !json_matches(pa, pe, false))
        {
            let (kind_a, rem_a) = classify_part(pa);
            let (kind_e, rem_e) = classify_part(pe);
            let kind = if kind_a == kind_e { kind_a } else { "prefix_other" };
            let is_rem = match (rem_a, rem_e) {
                (Some(a), Some(e)) => Some(a || e),
                (Some(a), None) => Some(a),
                (None, Some(e)) => Some(e),
                (None, None) => None,
            };
            return (kind, role, is_rem);
        }
        if parts_a.len() != parts_e.len() {
            let extra = if parts_a.len() > parts_e.len() {
                &parts_a[parts_e.len()]
            } else {
                &parts_e[parts_a.len()]
            };
            let (kind, rem) = classify_part(extra);
            return (kind, role, rem);
        }
    }
    ("prefix_other", role, None)
}

/// 统计 JSON 节点的序列化字节长度，仅用于脱敏长度对比。
/// @param value 待测量 JSON 节点。@return 序列化字节数。
fn json_byte_len(value: &Value) -> usize {
    serde_json::to_vec(value).map_or(0, |bytes| bytes.len())
}

/// 统一按行比较前缀并在不匹配时产出脱敏差异诊断（复用 Gemini 与普通历史路径，消除重复遍历）。
/// @param prefix 本次入站前缀行。@param old 原热轮前缀行。@param default_user 是否按 Gemini 规则补齐缺省 `user` 角色。
/// @param matches 单行等价谓词。@return 匹配返回 `Ok(())`，否则返回首差异诊断。
fn compare_prefix_rows(
    prefix: &[Value],
    old: &[Value],
    default_user: bool,
    matches: fn(&Value, &Value) -> bool,
) -> Result<(), HistoryForkDiagnostic> {
    if let Some((index, (actual, expected))) = prefix
        .iter()
        .zip(old)
        .enumerate()
        .find(|(_, (actual, expected))| !matches(actual, expected))
    {
        let (kind, role, is_rem) = classify_prefix_diff(actual, expected, false, default_user);
        return Err(HistoryForkDiagnostic {
            trigger: "edited_history".into(),
            mismatch_kind: Some(kind.into()),
            old_prefix_len: Some(old.len()),
            new_prefix_len: Some(prefix.len()),
            first_diff_index: Some(index),
            first_diff_role: role,
            first_diff_is_reminder: is_rem,
            old_len_bytes: Some(json_byte_len(expected)),
            new_len_bytes: Some(json_byte_len(actual)),
            call_args_diff: None,
        });
    }
    if prefix.len() != old.len() {
        let index = prefix.len().min(old.len());
        return Err(HistoryForkDiagnostic {
            trigger: "edited_history".into(),
            mismatch_kind: Some("prefix_count".into()),
            old_prefix_len: Some(old.len()),
            new_prefix_len: Some(prefix.len()),
            first_diff_index: Some(index),
            first_diff_role: None,
            first_diff_is_reminder: None,
            old_len_bytes: old.get(index).map(json_byte_len),
            new_len_bytes: prefix.get(index).map(json_byte_len),
            call_args_diff: None,
        });
    }
    Ok(())
}

/// 解析原生 V2 工具等待事件随附的冻结工具参数白名单。
/// 结构无效或旧内核缺省该字段时返回 `None`，自动退回既有严格匹配保障滚动兼容。
/// @param native 原生 `completed` 事件载荷。@return 工具名到参数白名单的映射或 `None`。
pub(super) fn parse_tui_call_arg_schemas(native: &Value) -> Option<HashMap<String, ToolArgSchema>> {
    let entries = native.get("native_tui_tool_arg_schemas")?.as_object()?;
    let mut parsed = HashMap::with_capacity(entries.len());
    for (tool_name, entry) in entries {
        let obj = entry.as_object()?;
        let properties = match obj.get("properties")? {
            Value::Null => None,
            Value::Array(items) => {
                let mut set = BTreeSet::new();
                for item in items {
                    set.insert(item.as_str()?.to_owned());
                }
                Some(set)
            }
            _ => return None,
        };
        let req_items = obj.get("required")?.as_array()?;
        let mut required = BTreeSet::new();
        for item in req_items {
            required.insert(item.as_str()?.to_owned());
        }
        parsed.insert(tool_name.clone(), ToolArgSchema { properties, required });
    }
    Some(parsed)
}

/// 核对被剥离的 Bash `cd` 目标仅限当前目录标识（`.` / `./`）或不含 `..` 穿越段的规范绝对路径
/// （POSIX `/...` 或 Windows 盘符 `X:/...` / `X:\...`），严格拒绝相对子目录、父目录、`~` 展开与控制字符。
/// @param dir 从 `cd <dir> && ` 提取出的目录字符串。@return 是否允许作为等价剥离目标。
fn is_valid_bash_cd_dir(dir: &str) -> bool {
    if dir.is_empty()
        || dir.starts_with("//")
        || dir.bytes().any(|b| b < 0x20 || b == 0x7f)
    {
        return false;
    }
    if dir == "." || dir == "./" {
        return true;
    }
    let b = dir.as_bytes();
    let is_windows_drive =
        b.len() >= 3 && b[0].is_ascii_alphabetic() && b[1] == b':' && matches!(b[2], b'/' | b'\\');
    if !dir.starts_with('/') && !is_windows_drive {
        return false;
    }
    !dir.split(['/', '\\']).any(|seg| seg == "..")
}

/// 核对客户端是否仅从 Bash 命令头部剥离了单段无注入风险的 `cd <dir> && ` 前缀。
/// Claude Code 在当前工作目录执行 Bash 工具时会自动把前导 `cd <cwd> && ` 从回写历史中剥除；
/// 此处要求 `<dir>` 仅为 `.` / `./` 或无 `..` 穿越段的规范绝对路径且不含 shell 元字符与控制字符，
/// 剩余命令逐字节完全一致。
/// @param actual_cmd 客户端回传的 command 字符串。@param expected_cmd 原工具轮下发的 command 字符串。
/// @return 仅剥离单段合法 `cd <dir> && ` 前缀时返回 `true`。
fn bash_cd_prefix_stripped(actual_cmd: &str, expected_cmd: &str) -> bool {
    if actual_cmd.is_empty() {
        return false;
    }
    let Some(after_cd) = expected_cmd.strip_prefix("cd") else {
        return false;
    };
    // `cd` 后必须紧跟至少一个水平空白，禁止换行拆分命令。
    let after_ws = after_cd.trim_start_matches([' ', '\t']);
    if after_ws.len() == after_cd.len() || after_ws.is_empty() {
        return false;
    }
    let (directory, after_dir) = if let Some(rest) = after_ws.strip_prefix('\'') {
        let Some(end) = rest.find('\'') else {
            return false;
        };
        let dir = &rest[..end];
        if !is_valid_bash_cd_dir(dir) {
            return false;
        }
        (dir, &rest[end + 1..])
    } else if let Some(rest) = after_ws.strip_prefix('"') {
        let Some(end) = rest.find('"') else {
            return false;
        };
        let dir = &rest[..end];
        if dir
            .bytes()
            .any(|b| matches!(b, b'$' | b'`' | b'\\'))
            || !is_valid_bash_cd_dir(dir)
        {
            return false;
        }
        (dir, &rest[end + 1..])
    } else {
        let end = after_ws
            .find([' ', '\t', '\n', '\r'])
            .unwrap_or(after_ws.len());
        let dir = &after_ws[..end];
        if dir.bytes().any(|b| {
            matches!(
                b,
                b';' | b'|'
                    | b'&'
                    | b'<'
                    | b'>'
                    | b'$'
                    | b'`'
                    | b'('
                    | b')'
                    | b'\''
                    | b'"'
                    | b'\\'
                    | b'*'
                    | b'?'
                    | b'['
                    | b']'
                    | b'{'
                    | b'}'
                    | 0
            )
        }) || !is_valid_bash_cd_dir(dir)
        {
            return false;
        }
        (dir, &after_ws[end..])
    };
    debug_assert!(!directory.is_empty());
    // 目录与 `&&` 之间及 `&&` 之后必须有水平空白，且剩余子串与客户端回传逐字节相等。
    let before_and = after_dir.trim_start_matches([' ', '\t']);
    if before_and.len() == after_dir.len() {
        return false;
    }
    let Some(after_and) = before_and.strip_prefix("&&") else {
        return false;
    };
    let rest = after_and.trim_start_matches([' ', '\t']);
    if rest.len() == after_and.len() || rest.is_empty() {
        return false;
    }
    rest == actual_cmd
}

/// 核对新 V2 内核在精确调用 ID 下收到的客户端工具参数：允许补齐默认键、剥离非必填的 `null` 键、
/// 未在原工具轮 `properties` 中声明的额外键，以及在内核声明 `bash_cd_strip` 且存在冻结工具 schema 时
/// 放行 Bash 仅剥离单段规范 `cd <dir> && ` 前缀，但严格拒绝任何共有业务键值篡改、必填键删除（含可空必填键）及已声明非空键删除。
/// @param actual 客户端回填的工具实参。@param expected 原工具轮交付的原始实参。
/// @param schema 原工具轮冻结的该工具参数白名单。@param tool_name 原工具轮调用的工具名。
/// @param bash_cd_strip 监督器是否已声明支持 Bash `cd <dir> && ` 剥离等价核对。
/// @return 匹配返回 `Ok(())`，否则返回脱敏受控差异枚举。
fn match_tui_client_call_args(
    actual: &Value,
    expected: &Value,
    schema: Option<&ToolArgSchema>,
    tool_name: Option<&str>,
    bash_cd_strip: bool,
) -> Result<(), &'static str> {
    let (Some(actual_map), Some(expected_map)) = (actual.as_object(), expected.as_object()) else {
        return if json_matches(actual, expected, true) {
            Ok(())
        } else {
            Err("type_mismatch")
        };
    };
    let mut missing_reason: Option<&'static str> = None;
    for (key, orig_val) in expected_map {
        if is_transport_field(key, orig_val) {
            continue;
        }
        match actual_map.get(key) {
            Some(act_val) => {
                if is_transport_field(key, act_val)
                    || (!json_matches(act_val, orig_val, true)
                        && !(bash_cd_strip
                            && schema.is_some()
                            && tool_name == Some("Bash")
                            && key == "command"
                            && act_val
                                .as_str()
                                .zip(orig_val.as_str())
                                .is_some_and(|(act_cmd, orig_cmd)| {
                                    bash_cd_prefix_stripped(act_cmd, orig_cmd)
                                })))
                {
                    return Err("value_changed");
                }
            }
            None => {
                // 必填键必须优先于空值放行校验：即使模型为必填可空字段输出 null，客户端删除该键也须拒绝。
                let reason = match schema {
                    Some(s) if s.required.contains(key) => Some("required_key_removed"),
                    Some(_) if orig_val.is_null() => None,
                    Some(s) if s.properties.as_ref().is_some_and(|props| !props.contains(key)) => {
                        None
                    }
                    Some(_) => Some("declared_key_removed"),
                    None => Some("key_removed"),
                };
                if let Some(code) = reason
                    && missing_reason != Some("required_key_removed")
                {
                    missing_reason = Some(code);
                }
            }
        }
    }
    if let Some(code) = missing_reason {
        return Err(code);
    }
    Ok(())
}

/// 为严格 `json_matches` 失配（旧内核或无调用 ID 批次）产出受控脱敏差异分类，严禁暴露键名或实参值。
/// @param actual 客户端实参。@param expected 原始实参。@param allow_added 是否允许新增默认键。
/// @return 固定受控差异枚举字符串。
fn classify_strict_call_args_diff(
    actual: &Value,
    expected: &Value,
    allow_added: bool,
) -> &'static str {
    let (Some(actual_map), Some(expected_map)) = (actual.as_object(), expected.as_object()) else {
        return "type_mismatch";
    };
    let mut has_removed = false;
    for (key, orig_val) in expected_map {
        if is_transport_field(key, orig_val) {
            continue;
        }
        match actual_map.get(key) {
            Some(act_val) => {
                if is_transport_field(key, act_val) || !json_matches(act_val, orig_val, allow_added)
                {
                    return "value_changed";
                }
            }
            None => has_removed = true,
        }
    }
    if has_removed {
        "key_removed"
    } else if !allow_added {
        "key_added"
    } else {
        "value_changed"
    }
}

/// 复用同一套热轮前缀、签名与调用参数规则执行匹配；不匹配时同步产出脱敏首差异诊断，避免维护双套比较器。
/// @param turn 原内存工具轮。@param model 本次公开模型。@param batch 本次入站工具批次。@param protocol 入口协议。
/// @return 匹配成功返回结果配对下标；不匹配返回 `HistoryForkDiagnostic`。
pub(super) fn inspect_tool_turn_match(
    turn: &ToolTurn,
    model: &str,
    batch: &ToolBatch<'_>,
    protocol: ResponseProtocol,
) -> Result<Vec<usize>, HistoryForkDiagnostic> {
    let Some(old) = turn.contents.as_array() else {
        return Err(HistoryForkDiagnostic::with_kind("edited_history", "prefix_other"));
    };
    let calls = &batch.calls;
    if turn.model.requested != model || calls.len() != turn.calls.len() {
        return Err(HistoryForkDiagnostic::with_kind("edited_history", "call_shape"));
    }
    if turn.tui_revision.is_some() && matches!(protocol, ResponseProtocol::Messages) {
        let mut expected = messages_prefix_parts(old).enumerate();
        let mut actual_iter = messages_prefix_parts(batch.prefix()).enumerate();
        loop {
            match (actual_iter.next(), expected.next()) {
                (Some((index, (plain_a, actual))), Some((_, (plain_e, entry)))) => {
                    if plain_a != plain_e || !json_matches(actual, entry, false) {
                        let (kind, role, is_rem) =
                            classify_prefix_diff(actual, entry, plain_a && plain_e, false);
                        let old_len = index + 1 + expected.count();
                        let new_len = index + 1 + actual_iter.count();
                        return Err(HistoryForkDiagnostic {
                            trigger: "edited_history".into(),
                            mismatch_kind: Some(kind.into()),
                            old_prefix_len: Some(old_len),
                            new_prefix_len: Some(new_len),
                            first_diff_index: Some(index),
                            first_diff_role: role,
                            first_diff_is_reminder: is_rem,
                            old_len_bytes: Some(json_byte_len(entry)),
                            new_len_bytes: Some(json_byte_len(actual)),
                            call_args_diff: None,
                        });
                    }
                }
                (None, None) => break,
                (actual_next, expected_next) => {
                    let index = actual_next
                        .as_ref()
                        .map(|(i, _)| *i)
                        .or_else(|| expected_next.as_ref().map(|(i, _)| *i))
                        .unwrap_or(0);
                    let new_len = if actual_next.is_some() {
                        index + 1 + actual_iter.count()
                    } else {
                        index
                    };
                    let old_len = if expected_next.is_some() {
                        index + 1 + expected.count()
                    } else {
                        index
                    };
                    return Err(HistoryForkDiagnostic {
                        trigger: "edited_history".into(),
                        mismatch_kind: Some("prefix_count".into()),
                        old_prefix_len: Some(old_len),
                        new_prefix_len: Some(new_len),
                        first_diff_index: Some(index),
                        first_diff_role: None,
                        first_diff_is_reminder: None,
                        old_len_bytes: expected_next.map(|(_, (_, e))| json_byte_len(e)),
                        new_len_bytes: actual_next.map(|(_, (_, a))| json_byte_len(a)),
                        call_args_diff: None,
                    });
                }
            }
        }
    } else if turn.tui_revision.is_some() && matches!(protocol, ResponseProtocol::Gemini) {
        compare_prefix_rows(batch.prefix(), old, true, gemini_prefix_turn_matches)?;
    } else {
        compare_prefix_rows(batch.prefix(), old, false, |actual, expected| {
            json_matches(actual, expected, false)
        })?;
    }
    if (turn.strict_signatures || matches!(protocol, ResponseProtocol::Messages))
        && batch.contents[batch.model_index]["parts"]
            .as_array()
            .is_none_or(|parts| {
                parts
                    .iter()
                    .filter(|part| part.get("functionCall").is_some())
                    .zip(&turn.call_signatures)
                    .any(|(part, original)| {
                        part.get("thoughtSignature").is_some()
                            && part["thoughtSignature"].as_str() != original.as_deref()
                            && !(matches!(protocol, ResponseProtocol::Gemini)
                                && original.is_none()
                                && part["thoughtSignature"]
                                    .as_str()
                                    .is_some_and(is_gemini_bypass_signature))
                    })
            })
    {
        return Err(HistoryForkDiagnostic::with_kind("edited_history", "call_signature"));
    }
    let empty = json!({});
    for (index, (call, expected)) in calls.iter().zip(&turn.calls).enumerate() {
        let args = call.get("args").unwrap_or(&empty);
        let original = expected.get("args").unwrap_or(&empty);
        if call["name"] != expected["name"] {
            return Err(HistoryForkDiagnostic {
                trigger: "edited_history".into(),
                mismatch_kind: Some("call_shape".into()),
                first_diff_index: Some(index),
                ..HistoryForkDiagnostic::default()
            });
        }
        let args_diff = match call.get("id") {
            // ID 已确定原调用。新 V2 内核冻结下发原轮工具白名单时放行未声明键与可选 null 键剥离，旧内核保持既有严格匹配。
            Some(id) => {
                if Some(id) != expected.get("id") {
                    return Err(HistoryForkDiagnostic {
                        trigger: "edited_history".into(),
                        mismatch_kind: Some("call_shape".into()),
                        first_diff_index: Some(index),
                        ..HistoryForkDiagnostic::default()
                    });
                }
                if turn.tui_revision.is_none() {
                    Ok(())
                } else if id.as_str().is_some_and(|text| !text.is_empty())
                    && let Some(schemas) = turn.call_arg_schemas.as_ref()
                {
                    let tool_name = expected["name"].as_str();
                    let schema = tool_name.and_then(|name| schemas.get(name));
                    match_tui_client_call_args(
                        args,
                        original,
                        schema,
                        tool_name,
                        turn.bash_cd_strip,
                    )
                } else if json_matches(args, original, true) {
                    Ok(())
                } else {
                    Err(classify_strict_call_args_diff(args, original, true))
                }
            }
            None => {
                let allow_added = turn.tui_revision.is_some();
                if json_matches(args, original, allow_added) {
                    Ok(())
                } else {
                    Err(classify_strict_call_args_diff(args, original, allow_added))
                }
            }
        };
        if let Err(diff_kind) = args_diff {
            return Err(HistoryForkDiagnostic {
                trigger: "edited_history".into(),
                mismatch_kind: Some("call_args".into()),
                first_diff_index: Some(index),
                old_len_bytes: Some(json_byte_len(original)),
                new_len_bytes: Some(json_byte_len(args)),
                call_args_diff: Some(diff_kind.into()),
                ..HistoryForkDiagnostic::default()
            });
        }
    }
    batch
        .pair(&turn.calls)
        .ok_or_else(|| HistoryForkDiagnostic::with_kind("edited_history", "call_shape"))
}

pub(super) fn match_tool_turn(
    turn: &ToolTurn,
    model: &str,
    batch: &ToolBatch<'_>,
    protocol: ResponseProtocol,
) -> Option<Vec<usize>> {
    inspect_tool_turn_match(turn, model, batch, protocol).ok()
}

/// 将已验证的原生 ID 和签名补入历史。@param turn 原归属。@param batch 客户端批次。
/// @param indices 按结果顺序给出的调用槽。@param protocol 当前入口协议。@return 需要修正时返回原生历史。
pub(super) fn runtime_tool_contents(
    turn: &ToolTurn,
    batch: &ToolBatch<'_>,
    indices: &[usize],
    protocol: ResponseProtocol,
) -> Option<Value> {
    let start = batch.model_index;
    let empty = json!({});
    // 声明接受客户端参数的 V2 内核保留客户端表示，后续历史核对与客户端一致；其余内核需要原参数。
    let args_changed = |call_index: usize| {
        !turn.client_args
            && batch.calls[call_index].get("args").unwrap_or(&empty)
                != turn.calls[call_index].get("args").unwrap_or(&empty)
    };
    let corrections: Vec<_> = batch
        .responses
        .iter()
        .zip(indices.iter().copied())
        .filter_map(|(&(content_index, part_index, response), call_index)| {
            let call = &turn.calls[call_index];
            // new-api 等中转会同时剥离 functionCall.id 与 functionResponse.id；
            // 只要原调用带原生 id 且入站任一侧缺失 id，就必须补齐双侧以满足监督器 _tool_results 校验。
            let missing_id = call.get("id").is_some()
                && (batch.calls[call_index].get("id").is_none() || response.get("id").is_none());
            (turn.history_closed.is_some()
                || missing_id
                || args_changed(call_index)
                || response["name"] != call["name"])
                .then_some((content_index - start - 1, part_index, call_index))
        })
        .collect();
    let strip_bypass_signature = matches!(protocol, ResponseProtocol::Gemini)
        && batch.contents[start]["parts"].as_array().is_some_and(|parts| {
            parts
                .iter()
                .filter(|part| part.get("functionCall").is_some())
                .zip(&turn.call_signatures)
                .any(|(part, original)| {
                    original.is_none()
                        && part
                            .get("thoughtSignature")
                            .and_then(Value::as_str)
                            .is_some_and(is_gemini_bypass_signature)
                })
        });
    let prefix_changed = matches!(protocol, ResponseProtocol::Gemini)
        && turn
            .contents
            .as_array()
            .is_some_and(|old| old != batch.prefix());
    if corrections.is_empty()
        && turn.runtime_contents.is_none()
        && !turn.call_signatures.iter().any(Option::is_some)
        && !strip_bypass_signature
        && !prefix_changed
    {
        return None;
    }
    // Messages 入口可能合并相邻用户行，保留本次分行以便后续下标对齐；
    // Gemini 入口不合并用户行，沿用原轮实际提交给监督器的前缀，避免中转补全缺省 role 或占位签名触发前缀失配。
    let mut runtime = turn.runtime_contents.clone().unwrap_or_else(|| {
        if turn.tui_revision.is_some() && matches!(protocol, ResponseProtocol::Messages) {
            Value::Array(batch.prefix().to_vec())
        } else {
            turn.contents.clone()
        }
    });
    let mut model = batch.contents[start].clone();
    let mut users = batch.contents[start + 1..].to_vec();
    let mut calls: Vec<_> = model["parts"]
        .as_array_mut()?
        .iter_mut()
        .filter(|part| part.get("functionCall").is_some())
        .collect();
    for (part, signature) in calls.iter_mut().zip(&turn.call_signatures) {
        if let Some(signature) = signature {
            part["thoughtSignature"] = json!(signature);
        } else if matches!(protocol, ResponseProtocol::Gemini)
            && part
                .get("thoughtSignature")
                .and_then(Value::as_str)
                .is_some_and(is_gemini_bypass_signature)
            && let Some(fields) = part.as_object_mut()
        {
            // 原调用无签名时剥离客户端/中转注入的占位签名，保证监督器 _history_key([model]) 精确命中。
            fields.shift_remove("thoughtSignature");
        }
    }
    for (user_index, part_index, call_index) in corrections {
        let expected = &turn.calls[call_index];
        if args_changed(call_index) {
            // 原生侧按实际交付的模型消息核对回填，客户端补全的参数不能进入原轮。
            calls[call_index]["functionCall"]["args"] =
                expected.get("args").cloned().unwrap_or_else(|| json!({}));
        }
        calls[call_index]["functionCall"]["id"] = expected["id"].clone();
        let result = &mut users[user_index]["parts"][part_index]["functionResponse"];
        result["id"] = expected["id"].clone();
        result["name"] = expected["name"].clone();
    }
    let entries = runtime.as_array_mut()?;
    entries.push(model);
    entries.extend(users);
    Some(runtime)
}
