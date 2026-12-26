//! 无显式会话时，只用原请求历史及真实响应登记的工具组核验续轮。

use serde::de::IgnoredAny;
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use std::mem::size_of;

use crate::helpers::{canonical_json_integer, hash_json};
use crate::zstd_codec::REQUEST_BODY_LIMIT;

pub const SERVER_SESSION_PREFIX: &str = "gateway-tools-";
pub const COMPACT_SESSION_PREFIX: &str = "gateway-tools-compact-";
pub const TITLE_SESSION_PREFIX: &str = "gateway-tools-title-";
pub const SUGGESTION_SESSION_PREFIX: &str = "gateway-tools-suggestion-";

/// 从辅助轮的执行键取出公开会话。@param session 私有执行键。@return 原公开会话。
pub fn auxiliary_original_session(session: &str) -> Option<&str> {
    session
        .strip_prefix(TITLE_SESSION_PREFIX)
        .or_else(|| session.strip_prefix(SUGGESTION_SESSION_PREFIX))
        .or_else(|| session.strip_prefix(COMPACT_SESSION_PREFIX))
}

/// 按最近一轮区分历史与回传。CLI 会在 user 工具回执后追加 system 上下文。
/// @param body 原始 Messages 正文。@return 末轮前的消息及末轮切片，均借用原文。
fn split_last_turn(body: &Value) -> Option<(&[Value], &[Value])> {
    let messages = body["messages"].as_array()?;
    let (last, before_last) = messages.split_last()?;
    let is_reply = |message: &Value| matches!(message["role"].as_str(), Some("user" | "system"));
    // 对非法末条保留原有的结果检测，以免把错误的工具回传认作普通新轮。
    let start = if is_reply(last) {
        before_last
            .iter()
            .rposition(|message| !is_reply(message))
            .map_or(0, |index| index + 1)
    } else {
        before_last.len()
    };
    Some(messages.split_at(start))
}

fn result_blocks(message: &Value) -> impl Iterator<Item = &Value> {
    message["content"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|block| block["type"] == "tool_result")
}

/// 取完整工具结果组。@param body 公开请求。@return 已排序的 ID 集合；无结果返回空值。
pub fn result_ids(body: &Value) -> Option<BTreeSet<&str>> {
    let (_, replies) = split_last_turn(body)?;
    let mut ids = BTreeSet::new();
    for message in replies {
        for block in result_blocks(message) {
            if message["role"] != "user" || !ids.insert(nonempty(&block["tool_use_id"])?) {
                return None;
            }
        }
    }
    (!ids.is_empty()).then_some(ids)
}

/// 区分普通新轮和含非法结果的提交。@param body 公开请求。@return 末轮是否声明工具结果。
pub fn has_result(body: &Value) -> bool {
    split_last_turn(body).is_some_and(|(_, replies)| {
        replies
            .iter()
            .any(|message| result_blocks(message).next().is_some())
    })
}

fn is_system_reminder(text: &str) -> bool {
    let text = text.trim();
    text.starts_with("<system-reminder>") && text.ends_with("</system-reminder>")
}

/// 完整 CC 子轮的追问可与回执同块、另起 user 行，末尾可带系统上下文。
/// @param body 原始正文。@return 末轮是否在工具回执之后另有用户指令。
pub fn agent_receipt_question(body: &Value) -> bool {
    let Some((_, replies)) = split_last_turn(body) else {
        return false;
    };
    let mut results = false;
    let mut question = false;
    for row in replies.iter().filter(|row| row["role"] == "user") {
        let words = |text: &str| !text.trim().is_empty() && !is_system_reminder(text);
        if let Some(text) = row["content"].as_str() {
            question |= results && words(text);
        } else if let Some(blocks) = row["content"].as_array() {
            for block in blocks {
                if block["type"] == "tool_result" {
                    results = true;
                } else if results && block["type"] == "text" {
                    question |= block["text"].as_str().is_some_and(words);
                }
            }
        }
    }
    question
}

/// 全量 `/compact` 与 `/rewind` 局部压缩共用的禁用工具声明。
const COMPACTION_TEXT_ONLY_MARKER: &str = "CRITICAL: Respond with TEXT ONLY";
/// 三类官方压缩任务句：全量 `/compact`、`Summarize from here`（压缩近期）、`Summarize up to here`（压缩早期）。
const COMPACTION_TASK_MARKERS: [&str; 3] = [
    "Your task is to create a detailed summary of the conversation so far",
    "Your task is to create a detailed summary of the RECENT portion of the conversation",
    "Your task is to create a detailed summary of this conversation. This summary will be placed at the start of a continuing session",
];

/// 压缩使用当前公开历史生成摘要；历史中的工具回执并非本次操作的执行目标。
/// @param body 已识别为官方客户端的正文。@return 最后一个用户指令是否为压缩（含 2.1.354 局部压缩）。
pub fn is_compaction(body: &Value) -> bool {
    let Some(row) = body["messages"].as_array().and_then(|rows| {
        rows.iter().rev().find(|row| row["role"] != "system")
    }) else {
        return false;
    };
    let is_instruction = |text: &str| {
        text.contains(COMPACTION_TEXT_ONLY_MARKER)
            && COMPACTION_TASK_MARKERS
                .iter()
                .any(|marker| text.contains(marker))
    };
    row["role"] == "user"
        && (row["content"].as_str().is_some_and(is_instruction)
            || row["content"].as_array().is_some_and(|blocks| blocks.iter().any(|block| {
                block["type"] == "text" && block["text"].as_str().is_some_and(is_instruction)
            })))
}

/// 读取原版 Claude Code 压缩后的首条历史。@param body 已核对客户端会话的正文。
/// @return 用于派生执行键的完整摘要文本。
pub fn compacted_summary(body: &Value) -> Option<&str> {
    const ARTIFACT_AUTHOR_PREFIX: &str = "<artifact-content-authored-by-others/>\n";
    const INTRO: &str = concat!(
        "This session is being continued from a previous conversation that ran out of context. ",
        "The summary below covers the earlier portion of the conversation.\n\n",
    );
    let first = body["messages"]
        .as_array()?
        .iter()
        .find(|row| row["role"] != "system")?;
    if first["role"] != "user" {
        return None;
    }
    let content = &first["content"];
    let text = content.as_str().or_else(|| {
        // 自动压缩后，客户端可以在摘要之前附上项目规则和 Git 状态。
        let block = content.as_array()?.iter().find(|block| {
            !(block["type"] == "text" && block["text"].as_str().is_some_and(is_system_reminder))
        })?;
        if block["type"] == "text" {
            block["text"].as_str()
        } else {
            None
        }
    })?;
    // 2.1.354 跨作者共享产物场景可在摘要导语前附带一行来源声明，剥离该单行后再核对固定导语。
    let candidate = text
        .strip_prefix(ARTIFACT_AUTHOR_PREFIX)
        .and_then(|rest| rest.split_once('\n').map(|(_, after)| after))
        .unwrap_or(text);
    (!candidate.strip_prefix(INTRO)?.trim().is_empty()).then_some(text)
}

fn nonempty(value: &Value) -> Option<&str> {
    value.as_str().filter(|text| !text.is_empty())
}

/// 判定 JSON 字段是否属于客户端/代理附加的传输层控制字段（不参与业务参数等价核对）。
/// @param key JSON 对象键名。@param value 对应字段值。@return 为传输层控制字段时返回真。
pub fn is_transport_field(key: &str, value: &Value) -> bool {
    match key {
        "cache_control" => value["type"] == "ephemeral",
        "caller" => {
            value["type"] == "direct" && value.as_object().is_some_and(|map| map.len() == 1)
        }
        _ => false,
    }
}

fn strip_transport_fields(value: &mut Value) {
    match value {
        Value::Object(fields) => fields.retain(|key, item| {
            if is_transport_field(key, item) {
                return false;
            }
            strip_transport_fields(item);
            true
        }),
        Value::Array(items) => items.iter_mut().for_each(strip_transport_fields),
        _ => {}
    }
}

/// 比较工具历史的 JSON 值。@param actual 本次值。@param expected 原值。
/// @param allow_added 是否允许本次参数只补齐额外字段。@return 核对是否通过。
pub fn json_matches(actual: &Value, expected: &Value, allow_added: bool) -> bool {
    match (actual, expected) {
        (Value::Object(actual), Value::Object(expected)) => {
            let original = expected
                .iter()
                .filter(|(key, item)| !is_transport_field(key, item));
            (allow_added
                || actual
                    .iter()
                    .filter(|(key, item)| !is_transport_field(key, item))
                    .count()
                    == original.clone().count())
                && original.into_iter().all(|(key, item)| {
                    actual.get(key).is_some_and(|value| {
                        !is_transport_field(key, value) && json_matches(value, item, allow_added)
                    })
                })
        }
        (Value::Array(actual), Value::Array(expected)) => {
            actual.len() == expected.len()
                && actual
                    .iter()
                    .zip(expected)
                    .all(|(a, b)| json_matches(a, b, allow_added))
        }
        (Value::Number(actual), Value::Number(expected)) => {
            actual == expected
                || canonical_json_integer(actual)
                    .or_else(|| actual.as_i64())
                    .zip(canonical_json_integer(expected).or_else(|| expected.as_i64()))
                    .is_some_and(|(a, b)| a == b)
        }
        _ => actual == expected,
    }
}

fn digest(domain: &[u8], value: &Value) -> String {
    let mut hash = Sha256::new();
    hash.update(domain);
    hash_json(&mut hash, value, false);
    hex::encode(hash.finalize())
}

/// 提取原始 Messages 历史摘要，兼容字符串文本与同形文本块。@param history 原请求消息。@return 结构摘要。
pub fn history_key(history: &[Value]) -> String {
    let mut hash = Sha256::new();
    hash.update(b"candidate-tool-history-v1");
    for source in history {
        let mut message = source.clone();
        if let Some(content) = message
            .as_object_mut()
            .and_then(|fields| fields.get_mut("content"))
        {
            if let Some(text) = source["content"].as_str() {
                *content = json!([{"type":"text","text":text}]);
            }
            if let Some(blocks) = content.as_array_mut() {
                for block in blocks {
                    let tool_use = block["type"] == "tool_use";
                    if let Some(fields) = block.as_object_mut() {
                        fields.remove("cache_control");
                    }
                    if tool_use {
                        strip_transport_fields(block);
                    }
                }
            }
        }
        hash_json(&mut hash, &message, false);
    }
    hex::encode(hash.finalize())
}

fn canonical_tools(tools: BTreeMap<String, Value>) -> String {
    let mut tools = json!(tools);
    strip_transport_fields(&mut tools);
    digest(b"candidate-tool-declarations-v1", &tools)
}

fn register(tools: &mut BTreeMap<String, Value>, block: &Value) -> Option<()> {
    let id = nonempty(&block["id"])?;
    let name = nonempty(&block["name"])?;
    let input = block["input"].as_object()?;
    tools
        .insert(id.into(), json!({"name":name,"input":input}))
        .is_none()
        .then_some(())
}

/// 读取末次工具结果前声明的工具组。@param body 公开 Messages。@return 紧邻的工具 ID 集合。
pub fn preceding_tool_ids(body: &Value) -> Option<BTreeSet<&str>> {
    let (before, _) = split_last_turn(body)?;
    let assistant = before.last()?;
    if assistant["role"] != "assistant" {
        return None;
    }
    let ids = assistant["content"]
        .as_array()?
        .iter()
        .filter(|block| block["type"] == "tool_use")
        .map(|block| nonempty(&block["id"]))
        .collect::<Option<BTreeSet<_>>>()?;
    (!ids.is_empty()).then_some(ids)
}

/// 核对结果前一条 assistant 的工具声明与原历史前缀。@param body 公开请求。
/// @param ids 必须匹配的原工具结果组。@return 历史和工具声明摘要。
pub fn continuation_proof(body: &Value, ids: &BTreeSet<&str>) -> Option<(String, String)> {
    let (before, _) = split_last_turn(body)?;
    let (assistant, history) = before.split_last()?;
    if assistant["role"] != "assistant" {
        return None;
    }
    let mut tools = BTreeMap::new();
    for block in assistant["content"]
        .as_array()?
        .iter()
        .filter(|block| block["type"] == "tool_use")
    {
        register(&mut tools, block)?;
    }
    if tools.keys().map(String::as_str).collect::<BTreeSet<_>>() != *ids {
        return None;
    }
    Some((history_key(history), canonical_tools(tools)))
}

struct Declaration {
    name: Box<str>,
    input: String,
    has_deltas: bool,
}

impl Declaration {
    fn from_block(block: &Value) -> Option<Self> {
        let name = nonempty(&block["name"])?;
        let input = match block["input"].as_object() {
            Some(input) => serde_json::to_string(input).ok()?,
            None => String::new(),
        };
        Some(Self {
            name: name.into(),
            input,
            has_deltas: false,
        })
    }

    fn retained_bytes(&self) -> usize {
        self.name.len() + self.input.capacity()
    }
}

// 每项固定记账覆盖映射节点、键和值。参数、名称和 ID 的缓冲另行记账。
const TOOL_ENTRY_BYTES: usize =
    2 * (size_of::<(u64, Box<str>, Declaration)>() + size_of::<(Box<str>, Option<Declaration>)>());

/// 单个响应共享候选工具观察预算。普通正文继续由原解码器按事件处理。
pub struct ResponseTools {
    with_declarations: bool,
    retained_bytes: usize,
    pending: BTreeMap<u64, (Box<str>, Declaration)>,
    tools: BTreeMap<Box<str>, Option<Declaration>>,
}

impl ResponseTools {
    /// 建立一次工具观察。@param with_declarations 是否需要完整声明校验。@return 单响应观察器。
    pub fn new(with_declarations: bool) -> Self {
        Self {
            with_declarations,
            retained_bytes: 0,
            pending: BTreeMap::new(),
            tools: BTreeMap::new(),
        }
    }

    /// 记录一个解码事件。@param event 上游响应事件或 JSON 消息。@return 观察有效性，失效时调用方释放整组。
    pub fn observe(&mut self, event: &Value) -> Option<()> {
        match event["type"].as_str() {
            Some("message") => {
                for block in event["content"]
                    .as_array()?
                    .iter()
                    .filter(|block| block["type"] == "tool_use")
                {
                    self.record_whole(block)?;
                }
            }
            Some("content_block_start") if event["content_block"]["type"] == "tool_use" => {
                let block = &event["content_block"];
                if self.with_declarations {
                    let index = event["index"].as_u64()?;
                    let id = nonempty(&block["id"])?;
                    let declaration = Declaration::from_block(block)?;
                    self.charge(id, Some(&declaration))?;
                    if self
                        .pending
                        .insert(index, (id.into(), declaration))
                        .is_some()
                    {
                        return None;
                    }
                } else {
                    self.record_whole(block)?;
                }
            }
            Some("content_block_delta")
                if self.with_declarations && event["delta"]["type"] == "input_json_delta" =>
            {
                if let Some((_, declaration)) = self.pending.get_mut(&event["index"].as_u64()?) {
                    let piece = event["delta"]["partial_json"].as_str()?;
                    if !piece.is_empty() {
                        if !declaration.has_deltas {
                            // 增量参数是完整参数的来源，首段到达就释放起始占位。
                            self.retained_bytes -= declaration.input.capacity();
                            declaration.input = String::new();
                            declaration.has_deltas = true;
                        }
                        let input = &mut declaration.input;
                        let old_capacity = input.capacity();
                        let needed = input.len().checked_add(piece.len())?;
                        if needed > old_capacity {
                            let max_capacity =
                                old_capacity + REQUEST_BODY_LIMIT - self.retained_bytes;
                            if needed > max_capacity {
                                return None;
                            }
                            let capacity = needed.max(old_capacity * 2).min(max_capacity);
                            input.try_reserve_exact(capacity - input.len()).ok()?;
                            self.retained_bytes += input.capacity() - old_capacity;
                            if self.retained_bytes > REQUEST_BODY_LIMIT {
                                return None;
                            }
                        }
                        input.push_str(piece);
                    }
                }
            }
            Some("content_block_stop") if self.with_declarations => {
                if let Some((id, declaration)) = self.pending.remove(&event["index"].as_u64()?) {
                    // 只验证参数的 JSON 结构。完整参数保持为紧凑字符串，完成时逐项计算旧格式摘要。
                    if !declaration.input.trim_start().starts_with('{')
                        || serde_json::from_str::<IgnoredAny>(&declaration.input).is_err()
                        || self.tools.insert(id, Some(declaration)).is_some()
                    {
                        return None;
                    }
                }
            }
            _ => {}
        }
        Some(())
    }

    fn record_whole(&mut self, block: &Value) -> Option<()> {
        let id = nonempty(&block["id"])?;
        if self.tools.contains_key(id) {
            return (!self.with_declarations).then_some(());
        }
        let declaration = if self.with_declarations {
            block["input"].as_object()?;
            Some(Declaration::from_block(block)?)
        } else {
            None
        };
        self.charge(id, declaration.as_ref())?;
        self.tools.insert(id.into(), declaration);
        Some(())
    }

    fn charge(&mut self, id: &str, declaration: Option<&Declaration>) -> Option<()> {
        let bytes =
            TOOL_ENTRY_BYTES + id.len() + declaration.map_or(0, Declaration::retained_bytes);
        let total = self.retained_bytes.checked_add(bytes)?;
        if total > REQUEST_BODY_LIMIT {
            return None;
        }
        self.retained_bytes = total;
        Some(())
    }

    /// 判断公开响应已经开始交付工具。@return 有已观察的工具事件时为真。
    pub fn started(&self) -> bool {
        !self.pending.is_empty() || !self.tools.is_empty()
    }

    /// 完成后释放工具参数并返回原格式摘要。@return 可信 ID 与可选声明摘要。
    pub fn complete(self) -> Option<(Vec<String>, Option<String>)> {
        if !self.pending.is_empty() {
            return None;
        }
        let mut ids = Vec::with_capacity(self.tools.len());
        let mut hash = Sha256::new();
        hash.update(b"candidate-tool-declarations-v1{");
        for (id, declaration) in self.tools {
            if let Some(Declaration { name, input, .. }) = declaration {
                let mut arguments = serde_json::from_str(&input).ok()?;
                strip_transport_fields(&mut arguments);
                drop(input);
                let mut block = Map::new();
                block.insert("name".into(), Value::String(name.into()));
                block.insert("input".into(), arguments);
                // 与 hash_json 的对象键编码相同，保留此前已登记的声明摘要。
                hash.update(b"k");
                hash.update((id.len() as u64).to_be_bytes());
                hash.update(id.as_bytes());
                hash_json(&mut hash, &Value::Object(block), false);
            }
            ids.push(id.into());
        }
        hash.update(b"}");
        Some((
            ids,
            self.with_declarations.then(|| hex::encode(hash.finalize())),
        ))
    }
}

#[cfg(test)]
mod followup_shape_tests {
    use super::{
        ResponseTools, compacted_summary, continuation_proof, has_result, history_key,
        json_matches, preceding_tool_ids, result_ids,
    };
    use serde_json::json;
    use std::collections::BTreeSet;

    /// 核对声明登记和回填摘要对等价 JSON 采用同一规则。@return 无。
    #[test]
    fn tool_declarations_normalize_only_equivalent_json() {
        let make = |input| json!({"type":"tool_use","id":"t","name":"Read","input":input});
        let original = make(json!({"nested":{"n":10,"zero":0,"flag":false},"text":"  甲\n乙 "}));
        let equivalent = make(json!({
            "text":"  甲\n乙 ", "nested":{"flag":false,"zero":-0.0,"n":10.0},
            "cache_control":{"type":"ephemeral"},"caller":{"type":"direct"}
        }));
        let proof = |tool| {
            let body = json!({"messages":[{"role":"user","content":"初始问题"},
                {"role":"assistant","content":[tool]},
                {"role":"user","content":[{"type":"tool_result","tool_use_id":"t","content":"完成"}]}]});
            continuation_proof(&body, &result_ids(&body).unwrap())
                .unwrap()
                .1
        };
        assert_eq!(proof(original.clone()), proof(equivalent.clone()));
        assert!(json_matches(
            &equivalent["input"],
            &original["input"],
            false
        ));
        assert!(!json_matches(&json!(true), &json!(1), false));
        assert!(!json_matches(
            &json!(9007199254740992.0),
            &json!(9007199254740992_i64),
            false
        ));
        for (key, value) in [
            ("nested", json!({"n":10,"zero":0,"flag":0})),
            ("text", json!("甲\n乙")),
        ] {
            let mut edited = original.clone();
            edited["input"][key] = value;
            assert_ne!(proof(edited), proof(original.clone()));
        }
        let mut observed = ResponseTools::new(true);
        observed.record_whole(&equivalent).unwrap();
        assert_eq!(observed.complete().unwrap().1.unwrap(), proof(original));
        assert!(equivalent["input"]["nested"]["n"].is_f64());
    }

    /// 真实 CC 可以在工具结果后追加 system 文本，同时保留首轮历史中的 system，并覆盖 2.1.354 局部压缩指令。
    #[test]
    fn compaction_is_a_user_instruction_even_after_an_old_result() {
        let make = |blocks| json!({"messages":[{"role":"user","content":blocks},{"role":"system","content":"context"}]});
        for instruction in [
            "CRITICAL: Respond with TEXT ONLY. Your task is to create a detailed summary of the conversation so far",
            "CRITICAL: Respond with TEXT ONLY. Do NOT call any tools.\n\nYour task is to create a detailed summary of the RECENT portion of the conversation — the messages that follow earlier retained context.",
            "CRITICAL: Respond with TEXT ONLY. Do NOT call any tools.\n\nYour task is to create a detailed summary of this conversation. This summary will be placed at the start of a continuing session; newer messages that build on this context will follow after your summary.",
        ] {
            let result = json!({"type":"tool_result","tool_use_id":"old","content":instruction});
            assert!(!super::is_compaction(&make(json!([result]))));
            assert!(super::is_compaction(&make(json!([result,{"type":"text","text":instruction}]))));
        }
        // 缺少 TEXT ONLY 声明或非官方任务句不得误判为压缩。
        for negative in [
            "Your task is to create a detailed summary of the RECENT portion of the conversation",
            "CRITICAL: Respond with TEXT ONLY. Your task is to create a detailed summary of this conversation.",
            "CRITICAL: Respond with TEXT ONLY. Summarize the bug fix.",
        ] {
            assert!(!super::is_compaction(&make(json!(negative))));
        }
    }

    /// 自动压缩摘要可以跟在多个前导提醒或跨作者产物单行声明之后。@return 无。
    #[test]
    fn compacted_summary_skips_only_leading_system_reminders() {
        let intro = concat!(
            "This session is being continued from a previous conversation that ran out of context. ",
            "The summary below covers the earlier portion of the conversation.\n\n",
        );
        let summary = format!("{intro}已经完成第一步。\n");
        let mut body = json!({"messages":[{"role":"user","content":[
            {"type":"text","text":"<system-reminder>\nCLAUDE.md\n</system-reminder>\n"},
            {"type":"text","text":"\n<system-reminder>\ngitStatus\n</system-reminder>\n"},
            {"type":"text","text":summary},
        ]}]});
        assert_eq!(compacted_summary(&body), Some(summary.as_str()));
        let authored = format!("<artifact-content-authored-by-others/>\nAuthored by Bob.\n{summary}");
        body["messages"][0]["content"][2]["text"] = json!(authored);
        assert_eq!(compacted_summary(&body), Some(authored.as_str()));
        // 跨作者声明超过一行或摘要正文为空时必须拒绝。
        body["messages"][0]["content"][2]["text"] =
            json!(format!("<artifact-content-authored-by-others/>\nline1\nline2\n{summary}"));
        assert_eq!(compacted_summary(&body), None);
        body["messages"][0]["content"][2]["text"] =
            json!(format!("<artifact-content-authored-by-others/>\nAuthored by Bob.\n{intro} \n"));
        assert_eq!(compacted_summary(&body), None);
        body["messages"][0]["content"][2]["text"] = json!(format!("{intro} \n"));
        assert_eq!(compacted_summary(&body), None);
        let blocks = body["messages"][0]["content"].as_array_mut().unwrap();
        blocks[2]["text"] = json!(summary);
        blocks.insert(2, json!({"type":"text","text":"普通用户消息"}));
        assert_eq!(compacted_summary(&body), None);
    }

    #[test]
    fn agent_questions_keep_user_words_separate_from_tool_and_system_text() {
        let result = json!({"type":"tool_result","tool_use_id":"id","content":"再问一句"});
        let question =
            json!({"type":"text","text":"任意业务追问","cache_control":{"type":"ephemeral"}});
        let system = json!({"role":"system","content":[question.clone()]});
        let with =
            |rows: serde_json::Value| super::agent_receipt_question(&json!({"messages":rows}));
        assert!(with(
            json!([{"role":"user","content":[result,question]},system])
        ));
        assert!(with(
            json!([{"role":"user","content":[result]},system,{"role":"user","content":"换一个问法"}])
        ));
        assert!(!with(json!([{"role":"user","content":[result]},system])));
        assert!(!with(
            json!([{"role":"user","content":[result,{"type":"text","text":"<system-reminder>通知</system-reminder>"}]}])
        ));
    }

    #[test]
    fn trailing_context_preserves_original_tool_turn() {
        let initial = vec![
            json!({"role":"user","content":"读取文件"}),
            json!({"role":"system","content":[{"type":"text","text":"原始上下文"}]}),
        ];
        let assistant = json!({"role":"assistant","content":[
            {"type":"thinking","thinking":"思考","signature":"已签名"},
            {"type":"tool_use","id":"tool_1","name":"Read","input":{"file_path":"sample"}},
            {"type":"tool_use","id":"tool_2","name":"Read","input":{"file_path":"sample2"}}]});
        let first = json!({"role":"user","content":[{"type":"tool_result","tool_use_id":"tool_1","content":"一"}]});
        let second = json!({"role":"user","content":[{"type":"tool_result","tool_use_id":"tool_2","content":"二"}]});
        let system = json!({"role":"system","content":[{"type":"text","text":"本轮上下文"}]});
        let mut messages = initial.clone();
        messages.extend([assistant, first.clone(), second, system.clone()]);
        let body = json!({"messages":messages});
        let ids = BTreeSet::from(["tool_1", "tool_2"]);
        assert!(has_result(&body));
        assert_eq!(result_ids(&body), Some(ids.clone()));
        assert_eq!(preceding_tool_ids(&body), Some(ids.clone()));
        assert_eq!(
            continuation_proof(&body, &ids).unwrap().0,
            history_key(&initial)
        );

        let mut duplicate = messages.clone();
        duplicate.extend([first, system.clone()]);
        assert!(result_ids(&json!({"messages":duplicate})).is_none());
        messages.extend([
            json!({"role":"assistant","content":"已完成"}),
            json!({"role":"user","content":"新问题"}),
            system,
        ]);
        assert!(!has_result(&json!({"messages":messages})));
    }
}
