//! 在单候选的可见文本上识别调用方停止词。原始模型用量和作业终态由原通道提供。
use serde_json::{Value, json};

use super::{AppError, invalid};

struct Pattern {
    text: String,
    failure: Vec<usize>,
    prefix: usize,
}

impl Pattern {
    fn new(text: &str) -> Self {
        let bytes = text.as_bytes();
        let mut failure = vec![0; bytes.len()];
        for i in 1..bytes.len() {
            let mut k = failure[i - 1];
            while k > 0 && bytes[k] != bytes[i] {
                k = failure[k - 1];
            }
            failure[i] = k + usize::from(bytes[k] == bytes[i]);
        }
        Self {
            text: text.into(),
            failure,
            prefix: 0,
        }
    }

    fn advance(&mut self, byte: u8) -> bool {
        let bytes = self.text.as_bytes();
        while self.prefix > 0 && bytes[self.prefix] != byte {
            self.prefix = self.failure[self.prefix - 1];
        }
        self.prefix += usize::from(bytes[self.prefix] == byte);
        self.prefix == bytes.len()
    }
}

/// 保存当前连续正文末尾尚可能命中停止词的字节。
pub(super) struct VisibleStops {
    patterns: Vec<Pattern>,
    tail: String,
    matched: Option<usize>,
    source_blocked: bool,
    pub(super) discarded_call: bool,
}

impl VisibleStops {
    /// 从原始请求读取可见停止条件。@param body Gemini 输入。@return 本轮独立匹配状态。
    pub(super) fn new(body: &Value) -> Result<Self, AppError> {
        let mut patterns = Vec::new();
        if let Some(value) = body.pointer("/generationConfig/stopSequences") {
            for word in value
                .as_array()
                .ok_or_else(|| invalid("generationConfig.stopSequences 需要字符串数组"))?
            {
                let word = word
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .ok_or_else(|| invalid("generationConfig.stopSequences 需要非空字符串"))?;
                patterns.push(Pattern::new(word));
            }
        }
        Ok(Self {
            patterns,
            tail: String::new(),
            matched: None,
            source_blocked: false,
            discarded_call: false,
        })
    }

    fn consume(&mut self, text: &str) -> String {
        let before = self.tail.len();
        self.tail.push_str(text);
        for (i, byte) in text.bytes().enumerate() {
            for (index, p) in self.patterns.iter_mut().enumerate() {
                if p.advance(byte) {
                    self.matched = Some(index);
                    self.tail.truncate(before + i + 1 - p.text.len());
                    return std::mem::take(&mut self.tail);
                }
            }
        }
        let keep = self.patterns.iter().map(|p| p.prefix).max().unwrap_or(0);
        let pending = self.tail.split_off(self.tail.len() - keep);
        std::mem::replace(&mut self.tail, pending)
    }

    /// 筛选当前源帧。@param frame 已经核对归属的源帧。@return 无。
    pub(super) fn project(&mut self, frame: &mut Value) {
        if let Some(object) = frame.as_object_mut() {
            object.remove("flowerStopSequence");
        }
        if self.patterns.is_empty() {
            return;
        }
        self.source_blocked |= super::prompt_blocked(frame)
            || frame
                .pointer("/candidates/0/finishReason")
                .and_then(Value::as_str)
                .is_some_and(|reason| {
                    !matches!(
                        reason,
                        "" | "STOP" | "MAX_TOKENS" | "FINISH_REASON_UNSPECIFIED"
                    )
                });
        let Some(candidate) = frame.pointer_mut("/candidates/0") else {
            return;
        };
        if let Some(parts) = candidate
            .pointer_mut("/content/parts")
            .and_then(Value::as_array_mut)
        {
            let mut kept = Vec::new();
            for mut part in std::mem::take(parts) {
                if self.matched.is_some() {
                    self.discarded_call |= part.get("functionCall").is_some();
                    continue;
                }
                if part["thought"] != true
                    && let Some(text) = part["text"].as_str()
                {
                    let visible = self.consume(text);
                    if !visible.is_empty() {
                        part["text"] = visible.into();
                        kept.push(part);
                    }
                } else {
                    // 思考、签名、附件和工具有独立的顺序及归属，正文前缀不能跨这些块匹配。
                    if !self.tail.is_empty() {
                        kept.push(json!({"text":std::mem::take(&mut self.tail)}));
                    }
                    for pattern in &mut self.patterns {
                        pattern.prefix = 0;
                    }
                    if part.get("functionCall").is_some() {
                        // 已先到达的真实工具批次按整批绑定，后续说明不能截掉同批的另一笔调用。
                        self.patterns.clear();
                    }
                    kept.push(part);
                }
            }
            *parts = kept;
        }
        if self.matched.is_none() && candidate["finishReason"].is_string() && !self.tail.is_empty()
        {
            let text = json!({"text":std::mem::take(&mut self.tail)});
            if let Some(parts) = candidate
                .pointer_mut("/content/parts")
                .and_then(Value::as_array_mut)
            {
                parts.push(text);
            } else {
                candidate["content"] = json!({"role":"model","parts":[text]});
            }
        }
        if self.matched.is_some()
            && !self.source_blocked
            && let Some(object) = candidate.as_object_mut()
        {
            object.remove("finishReason");
        }
    }

    /// 确认本轮实际由公开停止词结束。@return 是否需要等待原作业物理收口。
    pub(super) fn matched(&self) -> bool {
        self.matched.is_some() && !self.source_blocked
    }

    /// 在所属作业完成时发送剩余前缀或精确的停止原因。@param messages 是否需要 Messages 元数据。@return 可选结束帧。
    pub(super) fn finish(&mut self, messages: bool) -> Option<Value> {
        if self.source_blocked {
            return None;
        }
        if let Some(index) = self.matched {
            let mut frame = json!({"candidates":[{"index":0,"content":{"role":"model","parts":[]},"finishReason":"STOP"}]});
            if messages {
                frame["flowerStopSequence"] = self.patterns[index].text.clone().into();
            }
            Some(frame)
        } else if !self.tail.is_empty() {
            Some(
                json!({"candidates":[{"index":0,"content":{"role":"model","parts":[{"text":std::mem::take(&mut self.tail)}]}}]}),
            )
        } else {
            None
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn matches_unicode_across_frames_and_keeps_tool_arguments_outside_text() {
        let mut stops =
            VisibleStops::new(&json!({"generationConfig":{"stopSequences":["结束","结束了"]}}))
                .unwrap();
        let mut first = json!({"candidates":[{"content":{"parts":[{"thought":true,"text":"结束"},{"text":"正文结"}]}}]});
        stops.project(&mut first);
        assert_eq!(
            first["candidates"][0]["content"]["parts"][1]["text"],
            "正文"
        );
        let mut next = json!({"candidates":[{"content":{"parts":[{"text":"束了，隐藏"},{"functionCall":{"name":"late"}}]}}],"usageMetadata":{"totalTokenCount":42}});
        stops.project(&mut next);
        assert_eq!(next["usageMetadata"]["totalTokenCount"], 42);
        assert!(
            next["candidates"][0]["content"]["parts"]
                .as_array()
                .unwrap()
                .is_empty()
        );
        assert!(stops.discarded_call);
        assert_eq!(stops.finish(true).unwrap()["flowerStopSequence"], "结束");
    }
}
