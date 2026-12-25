//! Auto Mode 集成式 `safeguard_results` 缺失兜底补齐模块。
//!
//! 当管理员显式开启 `mock_allow` 或 `mock_block`、入站请求携带 `dangerous_tool_use`
//! 且上游或本地预处理 200 响应未返回真实 `safeguard_results` 时，按响应中实际产出的
//! `tool_use.id` 在生产发布侧补齐对应字段；上游已返回真实结果时原样保留，绝不覆盖。

use std::borrow::Cow;
use std::collections::{HashSet, VecDeque};
use std::io::{self, Write};

use axum::Error as AxumError;
use axum::body::Body;
use axum::http::header::{CONTENT_ENCODING, CONTENT_LENGTH, CONTENT_TYPE, TRANSFER_ENCODING};
use axum::http::{HeaderValue, StatusCode};
use axum::response::Response;
use bytes::Bytes;
use futures_util::{StreamExt, stream};
use serde_json::{Map, Value, json};

use super::config::AutoModeSafeguardMode;
use super::stream_and_codec::response_content_codings;
use crate::service::response_body_codec::ResponseBodyDecoder;

/// 单个 SSE 事件解析缓冲上限（2 MiB）；超出后直接流式透传原始字节，防超大 delta 引发 OOM。
const SAFEGUARD_SSE_EVENT_LIMIT: usize = 2 * 1024 * 1024;
/// 非流式 JSON 的原始输入与解码输出双上限（10 MiB），与 V2 单消息标准化预算一致。
const SAFEGUARD_JSON_BODY_LIMIT: usize = 10 * 1024 * 1024;
/// `mock_block` 模式下附带的本地策略拒绝说明。
const MOCK_BLOCK_EXPLANATION: &str = "blocked by local policy";

/// 对 200 `/v1/messages` 响应执行缺失 `safeguard_results` 兜底补齐。
///
/// 须在共享生成的生产发布侧或本地预处理 200 出口调用，确保订阅回放与首次生成拿到同一份结果、
/// 不提前消费订阅读者，且保留原有响应头（如 `x-flower2api-local-response`）与用量字段。
///
/// @param response 上游或本地生成的 HTTP 响应。
/// @param mode 本次生成冻结的 `AutoModeSafeguardMode`。
/// @return 原样透传或已补齐 `safeguard_results` 的 HTTP 响应。
pub(in crate::service) async fn apply_safeguard_fallback(
    response: Response,
    mode: AutoModeSafeguardMode,
) -> Response {
    if !mode.is_active() || response.status() != StatusCode::OK {
        return response;
    }

    let media_type = response
        .headers()
        .get(CONTENT_TYPE)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.split(';').next())
        .map(str::trim)
        .map(str::to_ascii_lowercase);

    match media_type.as_deref() {
        Some("text/event-stream") => apply_sse_safeguard_fallback(response, mode),
        Some("application/json") => apply_json_safeguard_fallback(response, mode).await,
        _ => response,
    }
}

/// 构造与官方 `dangerous_tool_use` 协议一致的本地兜底 `safeguard_results` 数组。
///
/// @param mode 激活的模拟模式（`MockAllow` 或 `MockBlock`）。
/// @param tool_use_ids 本轮响应实际输出的 `tool_use.id` 有序去重列表。
/// @return 可直接写入 `message_delta.delta.safeguard_results` 或非流式顶层的 JSON 值。
fn build_mock_safeguard_results(mode: AutoModeSafeguardMode, tool_use_ids: &[String]) -> Value {
    let mut tool_uses = Map::with_capacity(tool_use_ids.len());
    for id in tool_use_ids {
        let verdict = match mode {
            AutoModeSafeguardMode::MockAllow => json!({
                "type": "evaluated",
                "outcome": "not_flagged",
            }),
            AutoModeSafeguardMode::MockBlock => json!({
                "type": "evaluated",
                "outcome": "flagged",
                "explanation": MOCK_BLOCK_EXPLANATION,
            }),
            AutoModeSafeguardMode::Passthrough => unreachable!("Passthrough 已在前置短路"),
        };
        tool_uses.insert(id.clone(), verdict);
    }
    json!([{
        "type": "dangerous_tool_use",
        "status": {
            "type": "available",
            "tool_uses": Value::Object(tool_uses),
        },
    }])
}

/// 为未压缩的 `text/event-stream` 响应挂载缺失 `safeguard_results` 兜底流包装器。
///
/// @param response 200 SSE 响应。
/// @param mode 本次生成冻结的模拟模式。
/// @return 包装后的流式响应（压缩 SSE fail-open 原样返回）。
fn apply_sse_safeguard_fallback(response: Response, mode: AutoModeSafeguardMode) -> Response {
    if !response_content_codings(response.headers()).is_empty() {
        return response;
    }
    let (mut parts, body) = response.into_parts();
    // 补齐 safeguard_results 会增加字节数，移除可能存在的固定 Content-Length（如 AGY tool_stream）改走分块传输。
    parts.headers.remove(CONTENT_LENGTH);

    let source = body.into_data_stream();
    let state = SseFallbackState::new(mode);
    let transformed = stream::unfold((state, source), |(mut state, mut source)| async move {
        loop {
            if let Some(item) = state.ready.pop_front() {
                return Some((item, (state, source)));
            }
            if state.upstream_done {
                return None;
            }
            match source.next().await {
                Some(Ok(chunk)) => state.push_chunk(chunk),
                Some(Err(err)) => state.finish_error(err),
                None => state.finish_eof(),
            }
        }
    });
    Response::from_parts(parts, Body::from_stream(transformed))
}

/// SSE 兜底流状态机：仅暂存末尾 `message_delta` 与 `message_stop` 直到确认正常 EOF 再补齐。
struct SseFallbackState {
    mode: AutoModeSafeguardMode,
    buf: Vec<u8>,
    skipping_oversized: bool,
    tool_use_ids: Vec<String>,
    seen_tool_ids: HashSet<String>,
    saw_safeguard_results: bool,
    saw_error: bool,
    held_delta: Option<Bytes>,
    held_stop: Option<Bytes>,
    ready: VecDeque<Result<Bytes, AxumError>>,
    upstream_done: bool,
}

impl SseFallbackState {
    fn new(mode: AutoModeSafeguardMode) -> Self {
        Self {
            mode,
            buf: Vec::new(),
            skipping_oversized: false,
            tool_use_ids: Vec::new(),
            seen_tool_ids: HashSet::new(),
            saw_safeguard_results: false,
            saw_error: false,
            held_delta: None,
            held_stop: None,
            ready: VecDeque::new(),
            upstream_done: false,
        }
    }

    /// 冲刷暂存的 `message_delta` 与 `message_stop` 原样字节，不注入任何模拟字段。
    fn flush_held_untouched(&mut self) {
        if let Some(delta) = self.held_delta.take() {
            self.ready.push_back(Ok(delta));
        }
        if let Some(stop) = self.held_stop.take() {
            self.ready.push_back(Ok(stop));
        }
    }

    fn push_chunk(&mut self, chunk: Bytes) {
        if chunk.is_empty() {
            return;
        }
        let mut slice = chunk;
        loop {
            if slice.is_empty() {
                break;
            }
            if self.skipping_oversized {
                // 仅拼接至多 3 字节旧尾部探测跨分片分隔符，避免将超大 chunk 复制进 buf。
                let tail_len = self.buf.len();
                let probe_len = slice.len().min(3);
                let mut seam = [0u8; 6];
                seam[..tail_len].copy_from_slice(&self.buf);
                seam[tail_len..tail_len + probe_len].copy_from_slice(&slice[..probe_len]);
                if let Some(seam_end) = find_sse_delimiter(&seam[..tail_len + probe_len]) {
                    let take_from_slice = seam_end.saturating_sub(tail_len);
                    if tail_len > 0 {
                        self.ready
                            .push_back(Ok(Bytes::from(std::mem::take(&mut self.buf))));
                    }
                    if take_from_slice > 0 {
                        self.ready.push_back(Ok(slice.split_to(take_from_slice)));
                    }
                    self.skipping_oversized = false;
                    continue;
                }
                if let Some(end) = find_sse_delimiter(&slice) {
                    if tail_len > 0 {
                        self.ready
                            .push_back(Ok(Bytes::from(std::mem::take(&mut self.buf))));
                    }
                    self.ready.push_back(Ok(slice.split_to(end)));
                    self.skipping_oversized = false;
                    continue;
                }
                // 仍未见分隔符：仅保留末尾 3 字节用于识别跨分片 `\r\n\r\n`，其余零拷贝直出。
                if slice.len() >= 3 {
                    if tail_len > 0 {
                        self.ready
                            .push_back(Ok(Bytes::from(std::mem::take(&mut self.buf))));
                    }
                    if slice.len() > 3 {
                        let flush_len = slice.len() - 3;
                        self.ready.push_back(Ok(slice.split_to(flush_len)));
                    }
                    self.buf.extend_from_slice(&slice);
                } else {
                    self.buf.extend_from_slice(&slice);
                    if self.buf.len() > 3 {
                        let flush_len = self.buf.len() - 3;
                        let drained: Vec<u8> = self.buf.drain(..flush_len).collect();
                        self.ready.push_back(Ok(Bytes::from(drained)));
                    }
                }
                break;
            }

            // 单块即超过 2 MiB 时先在原切片上检查首事件边界，避免先复制整个超大帧。
            if self.buf.is_empty() && slice.len() > SAFEGUARD_SSE_EVENT_LIMIT {
                match find_sse_delimiter(&slice) {
                    Some(end) if end <= SAFEGUARD_SSE_EVENT_LIMIT => {
                        let event = slice.split_to(end);
                        self.handle_event(event);
                        continue;
                    }
                    Some(end) => {
                        // 完整事件超过 2 MiB：跳过 JSON 解析，零拷贝原样透传。
                        self.flush_held_untouched();
                        self.ready.push_back(Ok(slice.split_to(end)));
                        continue;
                    }
                    None => {
                        self.flush_held_untouched();
                        let flush_len = slice.len() - 3;
                        self.ready.push_back(Ok(slice.split_to(flush_len)));
                        self.buf.extend_from_slice(&slice);
                        self.skipping_oversized = true;
                        break;
                    }
                }
            }

            // 常规路径：每次最多向 buf 写入不超 2 MiB+1 的片段，防止大 chunk 峰值放大内存。
            let room = SAFEGUARD_SSE_EVENT_LIMIT
                .saturating_add(1)
                .saturating_sub(self.buf.len());
            let piece = if slice.len() > room {
                slice.split_to(room)
            } else {
                std::mem::take(&mut slice)
            };
            self.buf.extend_from_slice(&piece);
            loop {
                if let Some(end) = find_sse_delimiter(&self.buf) {
                    let raw = Bytes::from(self.buf.drain(..end).collect::<Vec<u8>>());
                    if end > SAFEGUARD_SSE_EVENT_LIMIT {
                        // 跨块凑齐的完整事件仍超过 2 MiB 上限：跳过解析直接透传。
                        self.flush_held_untouched();
                        self.ready.push_back(Ok(raw));
                    } else {
                        self.handle_event(raw);
                    }
                    continue;
                }
                if self.buf.len() > SAFEGUARD_SSE_EVENT_LIMIT {
                    self.flush_held_untouched();
                    let flush_len = self.buf.len() - 3;
                    let drained: Vec<u8> = self.buf.drain(..flush_len).collect();
                    self.ready.push_back(Ok(Bytes::from(drained)));
                    self.skipping_oversized = true;
                }
                break;
            }
        }
    }

    fn handle_event(&mut self, raw: Bytes) {
        let Some(data) = extract_sse_data(&raw) else {
            // 纯注释心跳帧（如 `: keepalive`）直接放行，不打断末尾暂存。
            self.ready.push_back(Ok(raw));
            return;
        };
        let Ok(value) = serde_json::from_str::<Value>(&data) else {
            if self.held_stop.is_some() {
                self.saw_error = true;
            }
            self.flush_held_untouched();
            self.ready.push_back(Ok(raw));
            return;
        };

        match value.get("type").and_then(Value::as_str) {
            Some("ping") => {
                self.ready.push_back(Ok(raw));
            }
            Some("content_block_start") => {
                if let Some(block) = value.get("content_block")
                    && block.get("type").and_then(Value::as_str) == Some("tool_use")
                    && let Some(id) = block.get("id").and_then(Value::as_str)
                    && !id.is_empty()
                    && self.seen_tool_ids.insert(id.to_owned())
                {
                    self.tool_use_ids.push(id.to_owned());
                }
                if self.held_stop.is_some() {
                    self.saw_error = true;
                }
                self.flush_held_untouched();
                self.ready.push_back(Ok(raw));
            }
            Some("message_delta") => {
                let has_real_safeguard = value
                    .get("delta")
                    .and_then(|delta| delta.get("safeguard_results"))
                    .is_some_and(|results| !results.is_null());
                if has_real_safeguard {
                    self.saw_safeguard_results = true;
                    self.flush_held_untouched();
                    self.ready.push_back(Ok(raw));
                } else if !self.saw_safeguard_results
                    && !self.saw_error
                    && self.held_stop.is_none()
                {
                    // 连续多条无结果的 message_delta：先原样释放旧帧以保留其 usage/stop_reason，仅暂存最新一帧。
                    if let Some(previous) = self.held_delta.replace(raw) {
                        self.ready.push_back(Ok(previous));
                    }
                } else {
                    if self.held_stop.is_some() {
                        self.saw_error = true;
                    }
                    self.flush_held_untouched();
                    self.ready.push_back(Ok(raw));
                }
            }
            Some("message_stop") => {
                if !self.saw_safeguard_results && !self.saw_error && self.held_stop.is_none() {
                    // 暂存 message_stop 直到上游确认正常 EOF，防止尾部断流/报错前已吐出假安检结论。
                    self.held_stop = Some(raw);
                } else {
                    self.flush_held_untouched();
                    self.ready.push_back(Ok(raw));
                }
            }
            Some("error") => {
                self.saw_error = true;
                self.flush_held_untouched();
                self.ready.push_back(Ok(raw));
            }
            _ => {
                if self.held_stop.is_some() {
                    self.saw_error = true;
                }
                self.flush_held_untouched();
                self.ready.push_back(Ok(raw));
            }
        }
    }

    fn finish_error(&mut self, err: AxumError) {
        self.saw_error = true;
        self.upstream_done = true;
        self.flush_held_untouched();
        if !self.buf.is_empty() {
            self.ready.push_back(Ok(Bytes::from(std::mem::take(&mut self.buf))));
        }
        self.ready.push_back(Err(err));
    }

    fn finish_eof(&mut self) {
        self.upstream_done = true;
        if self.held_stop.is_some()
            && !self.saw_safeguard_results
            && !self.saw_error
            && !self.skipping_oversized
            && self.buf.is_empty()
        {
            let results = build_mock_safeguard_results(self.mode, &self.tool_use_ids);
            if let Some(raw_delta) = self.held_delta.take() {
                match patch_message_delta_frame(&raw_delta, results) {
                    Ok(patched) => self.ready.push_back(Ok(patched)),
                    Err(fallback_results) => {
                        self.ready.push_back(Ok(raw_delta));
                        self.ready.push_back(Ok(standalone_safeguard_delta_frame(
                            fallback_results,
                        )));
                    }
                }
            } else {
                self.ready
                    .push_back(Ok(standalone_safeguard_delta_frame(results)));
            }
            if let Some(stop) = self.held_stop.take() {
                self.ready.push_back(Ok(stop));
            }
        } else {
            self.flush_held_untouched();
            if !self.buf.is_empty() {
                self.ready.push_back(Ok(Bytes::from(std::mem::take(&mut self.buf))));
            }
        }
    }
}

/// 查找缓冲区中首个 SSE 事件分隔符（`\n\n` 或 `\r\n\r\n`），返回包含分隔符在内的结束字节偏移。
fn find_sse_delimiter(buf: &[u8]) -> Option<usize> {
    let mut i = 0;
    while i < buf.len() {
        if buf[i] == b'\n' && i + 1 < buf.len() && buf[i + 1] == b'\n' {
            return Some(i + 2);
        }
        if buf[i] == b'\r'
            && i + 3 < buf.len()
            && buf[i + 1] == b'\n'
            && buf[i + 2] == b'\r'
            && buf[i + 3] == b'\n'
        {
            return Some(i + 4);
        }
        i += 1;
    }
    None
}

/// 按 WHATWG SSE 规范提取事件中的所有 `data:` 行并拼接为 JSON 文本。
fn extract_sse_data(raw_event: &[u8]) -> Option<String> {
    let text = std::str::from_utf8(raw_event).ok()?;
    let mut data_lines = Vec::new();
    for line in text.split('\n') {
        let line = line.strip_suffix('\r').unwrap_or(line);
        if let Some(rest) = line.strip_prefix("data:") {
            data_lines.push(rest.strip_prefix(' ').unwrap_or(rest));
        }
    }
    if data_lines.is_empty() {
        None
    } else {
        Some(data_lines.join("\n"))
    }
}

/// 将 `safeguard_results` 合入已暂存的 `message_delta` SSE 帧中，保留全部原有字段。
fn patch_message_delta_frame(raw_delta: &[u8], results: Value) -> Result<Bytes, Value> {
    let Some(data) = extract_sse_data(raw_delta) else {
        return Err(results);
    };
    let Ok(mut value) = serde_json::from_str::<Value>(&data) else {
        return Err(results);
    };
    let Some(obj) = value.as_object_mut() else {
        return Err(results);
    };
    let delta = obj
        .entry("delta")
        .or_insert_with(|| Value::Object(Map::new()));
    let Some(delta_obj) = delta.as_object_mut() else {
        return Err(results);
    };
    delta_obj.insert("safeguard_results".into(), results);
    let Ok(encoded) = serde_json::to_string(&value) else {
        return Err(Value::Null);
    };
    Ok(Bytes::from(format!(
        "event: message_delta\ndata: {encoded}\n\n"
    )))
}

/// 构造仅携带 `safeguard_results` 的独立 `message_delta` SSE 帧。
fn standalone_safeguard_delta_frame(results: Value) -> Bytes {
    let payload = json!({
        "type": "message_delta",
        "delta": {
            "safeguard_results": results,
        },
    });
    Bytes::from(format!("event: message_delta\ndata: {payload}\n\n"))
}

/// 有界字节写入器，用于约束压缩 JSON 解码输出体积，防止解压炸弹突破内存预算。
struct BoundedVecWriter {
    buf: Vec<u8>,
    limit: usize,
}

impl BoundedVecWriter {
    fn new(limit: usize) -> Self {
        Self {
            buf: Vec::new(),
            limit,
        }
    }

    fn into_inner(self) -> Vec<u8> {
        self.buf
    }
}

impl Write for BoundedVecWriter {
    fn write(&mut self, data: &[u8]) -> io::Result<usize> {
        if self.buf.len().saturating_add(data.len()) > self.limit {
            return Err(io::Error::other("decoded response body exceeds limit"));
        }
        self.buf.extend_from_slice(data);
        Ok(data.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

/// 对非流式 `application/json` 响应执行双有界（原始与解码均 ≤ 10 MiB）的 `safeguard_results` 兜底补齐。
///
/// 未知长度响应在原始字节超限时将已读前缀与剩余原流无损拼回；解码超限/失败或已含真结果时原样返回。
///
/// @param response 200 JSON 响应。
/// @param mode 本次生成冻结的模拟模式。
/// @return 原样或已补齐顶层 `safeguard_results` 的 HTTP 响应。
async fn apply_json_safeguard_fallback(
    response: Response,
    mode: AutoModeSafeguardMode,
) -> Response {
    if response
        .headers()
        .get(CONTENT_LENGTH)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.trim().parse::<usize>().ok())
        .is_some_and(|len| len > SAFEGUARD_JSON_BODY_LIMIT)
    {
        return response;
    }

    let (mut parts, body) = response.into_parts();
    let mut source = body.into_data_stream();
    let mut raw_chunks: Vec<Bytes> = Vec::new();
    let mut raw_total: usize = 0;

    while let Some(item) = source.next().await {
        match item {
            Ok(chunk) => {
                raw_total = raw_total.saturating_add(chunk.len());
                raw_chunks.push(chunk);
                if raw_total > SAFEGUARD_JSON_BODY_LIMIT {
                    // 未知长度响应超限时拼回已读前缀与剩余原流，保持真正 fail-open 无损透传。
                    let spliced = stream::iter(raw_chunks.into_iter().map(Ok)).chain(source);
                    return Response::from_parts(parts, Body::from_stream(spliced));
                }
            }
            Err(err) => {
                let spliced =
                    stream::iter(raw_chunks.into_iter().map(Ok).chain(std::iter::once(Err(err))));
                return Response::from_parts(parts, Body::from_stream(spliced));
            }
        }
    }

    let mut raw_bytes = Vec::with_capacity(raw_total);
    for chunk in raw_chunks {
        raw_bytes.extend_from_slice(&chunk);
    }

    let codings = response_content_codings(&parts.headers);
    let logical_bytes: Cow<'_, [u8]> = if codings.is_empty() {
        Cow::Borrowed(&raw_bytes)
    } else {
        let mut decoder = ResponseBodyDecoder::new(BoundedVecWriter::new(SAFEGUARD_JSON_BODY_LIMIT));
        let decoded = decoder
            .configure(&codings)
            .and_then(|()| decoder.feed(&raw_bytes))
            .and_then(|()| decoder.finish())
            .ok()
            .and_then(|()| decoder.take_sink())
            .map(BoundedVecWriter::into_inner);
        match decoded {
            Some(bytes) => Cow::Owned(bytes),
            None => return Response::from_parts(parts, Body::from(raw_bytes)),
        }
    };

    let Ok(mut value) = serde_json::from_slice::<Value>(&logical_bytes) else {
        return Response::from_parts(parts, Body::from(raw_bytes));
    };
    let Some(obj) = value.as_object_mut() else {
        return Response::from_parts(parts, Body::from(raw_bytes));
    };
    if obj.get("type").and_then(Value::as_str) != Some("message")
        || obj
            .get("safeguard_results")
            .is_some_and(|results| !results.is_null())
    {
        return Response::from_parts(parts, Body::from(raw_bytes));
    }

    let mut tool_use_ids = Vec::new();
    let mut seen_tool_ids = HashSet::new();
    if let Some(blocks) = obj.get("content").and_then(Value::as_array) {
        for block in blocks {
            if block.get("type").and_then(Value::as_str) == Some("tool_use")
                && let Some(id) = block.get("id").and_then(Value::as_str)
                && !id.is_empty()
                && seen_tool_ids.insert(id.to_owned())
            {
                tool_use_ids.push(id.to_owned());
            }
        }
    }

    obj.insert(
        "safeguard_results".into(),
        build_mock_safeguard_results(mode, &tool_use_ids),
    );
    let Ok(updated_bytes) = serde_json::to_vec(&value) else {
        return Response::from_parts(parts, Body::from(raw_bytes));
    };

    // 重建未压缩 JSON 正文，同步清理旧传输编码/长度头并写入精确 Content-Length。
    parts.headers.remove(CONTENT_ENCODING);
    parts.headers.remove(CONTENT_LENGTH);
    parts.headers.remove(TRANSFER_ENCODING);
    if let Ok(len_header) = HeaderValue::from_str(&updated_bytes.len().to_string()) {
        parts.headers.insert(CONTENT_LENGTH, len_header);
    }
    Response::from_parts(parts, Body::from(updated_bytes))
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::http::header::CONTENT_ENCODING;
    use flate2::Compression;
    use flate2::write::GzEncoder;
    use http_body_util::BodyExt;

    fn sse_response(chunks: Vec<Result<Bytes, AxumError>>, with_content_length: bool) -> Response {
        let mut builder = Response::builder()
            .status(StatusCode::OK)
            .header(CONTENT_TYPE, "text/event-stream; charset=utf-8");
        if with_content_length {
            let total: usize = chunks
                .iter()
                .filter_map(|item| item.as_ref().ok().map(Bytes::len))
                .sum();
            builder = builder.header(CONTENT_LENGTH, total.to_string());
        }
        builder
            .body(Body::from_stream(stream::iter(chunks)))
            .unwrap()
    }

    async fn collect_sse_events(resp: Response) -> Vec<Value> {
        let bytes = resp.into_body().collect().await.unwrap().to_bytes();
        let text = String::from_utf8(bytes.to_vec()).unwrap();
        text.split("\n\n")
            .filter_map(|raw| extract_sse_data(raw.as_bytes()))
            .filter_map(|data| serde_json::from_str::<Value>(&data).ok())
            .collect()
    }

    #[tokio::test]
    async fn passthrough_leaves_response_byte_identical() {
        let raw = Bytes::from_static(
            b"event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"}}\n\nevent: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
        );
        let resp = sse_response(vec![Ok(raw.clone())], true);
        let out = apply_safeguard_fallback(resp, AutoModeSafeguardMode::Passthrough).await;
        assert!(out.headers().contains_key(CONTENT_LENGTH));
        let body = out.into_body().collect().await.unwrap().to_bytes();
        assert_eq!(body, raw);
    }

    #[tokio::test]
    async fn sse_mock_allow_and_block_inject_exact_tool_ids_and_strip_content_length() {
        let raw = concat!(
            "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\"}}\n\n",
            "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"tool_use\",\"id\":\"toolu_a\",\"name\":\"Bash\",\"input\":{}}}\n\n",
            "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":1,\"content_block\":{\"type\":\"tool_use\",\"id\":\"toolu_b\",\"name\":\"Edit\",\"input\":{}}}\n\n",
            "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"tool_use\",\"stop_sequence\":null},\"usage\":{\"output_tokens\":12}}\n\n",
            "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
        );
        // 故意按极小分片切分验证跨 chunk 边界与 CRLF/LF 拼接。
        let chunks: Vec<Result<Bytes, AxumError>> = raw
            .as_bytes()
            .chunks(17)
            .map(|c| Ok(Bytes::copy_from_slice(c)))
            .collect();
        let out = apply_safeguard_fallback(
            sse_response(chunks, true),
            AutoModeSafeguardMode::MockAllow,
        )
        .await;
        assert!(!out.headers().contains_key(CONTENT_LENGTH));
        let events = collect_sse_events(out).await;
        let delta = events
            .iter()
            .find(|e| e["type"] == "message_delta")
            .unwrap();
        assert_eq!(delta["delta"]["stop_reason"], "tool_use");
        assert_eq!(delta["usage"]["output_tokens"], 12);
        assert_eq!(
            delta["delta"]["safeguard_results"],
            json!([{
                "type": "dangerous_tool_use",
                "status": {
                    "type": "available",
                    "tool_uses": {
                        "toolu_a": {"type": "evaluated", "outcome": "not_flagged"},
                        "toolu_b": {"type": "evaluated", "outcome": "not_flagged"},
                    }
                }
            }])
        );

        let block_out = apply_safeguard_fallback(
            sse_response(vec![Ok(Bytes::from(raw))], false),
            AutoModeSafeguardMode::MockBlock,
        )
        .await;
        let block_events = collect_sse_events(block_out).await;
        let block_delta = block_events
            .iter()
            .find(|e| e["type"] == "message_delta")
            .unwrap();
        assert_eq!(
            block_delta["delta"]["safeguard_results"][0]["status"]["tool_uses"]["toolu_a"]
                ["outcome"],
            "flagged"
        );
        assert_eq!(
            block_delta["delta"]["safeguard_results"][0]["status"]["tool_uses"]["toolu_a"]
                ["explanation"],
            MOCK_BLOCK_EXPLANATION
        );
    }

    #[tokio::test]
    async fn sse_preserves_real_upstream_safeguard_results_for_single_and_multi_delta() {
        let real_flagged = json!([{
            "type": "dangerous_tool_use",
            "status": {
                "type": "available",
                "tool_uses": {"toolu_1": {"type": "evaluated", "outcome": "flagged", "explanation": "upstream"}}
            }
        }]);
        let multi = format!(
            "event: content_block_start\ndata: {{\"type\":\"content_block_start\",\"index\":0,\"content_block\":{{\"type\":\"tool_use\",\"id\":\"toolu_1\",\"name\":\"Bash\",\"input\":{{}}}}}}\n\n\
             event: message_delta\ndata: {{\"type\":\"message_delta\",\"delta\":{{\"stop_reason\":\"tool_use\"}},\"usage\":{{\"output_tokens\":5}}}}\n\n\
             event: message_delta\ndata: {{\"type\":\"message_delta\",\"delta\":{{\"safeguard_results\":{real_flagged}}}}}\n\n\
             event: message_stop\ndata: {{\"type\":\"message_stop\"}}\n\n"
        );
        let out = apply_safeguard_fallback(
            sse_response(vec![Ok(Bytes::from(multi.clone()))], false),
            AutoModeSafeguardMode::MockAllow,
        )
        .await;
        let bytes = out.into_body().collect().await.unwrap().to_bytes();
        assert_eq!(bytes, Bytes::from(multi));
    }

    #[tokio::test]
    async fn sse_preserves_earlier_delta_and_never_injects_on_tail_error_after_message_stop() {
        // 1) 连续两条无 safeguard_results 的 message_delta：旧帧保留，新帧合入空 tool_uses。
        let two_deltas = concat!(
            "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":7}}\n\n",
            "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{},\"usage\":{\"output_tokens\":9}}\n\n",
            "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
        );
        let out = apply_safeguard_fallback(
            sse_response(vec![Ok(Bytes::from(two_deltas))], false),
            AutoModeSafeguardMode::MockAllow,
        )
        .await;
        let events = collect_sse_events(out).await;
        let deltas: Vec<&Value> = events
            .iter()
            .filter(|e| e["type"] == "message_delta")
            .collect();
        assert_eq!(deltas.len(), 2);
        assert_eq!(deltas[0]["delta"]["stop_reason"], "end_turn");
        assert!(deltas[0]["delta"].get("safeguard_results").is_none());
        assert_eq!(
            deltas[1]["delta"]["safeguard_results"][0]["status"]["tool_uses"],
            json!({})
        );

        // 2) message_stop 之后出现 error 帧（模拟尾部断流）：绝不补齐 safeguard_results。
        let tail_error = concat!(
            "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"tool_use\",\"id\":\"toolu_cut\",\"name\":\"Bash\",\"input\":{}}}\n\n",
            "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"tool_use\"}}\n\n",
            "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
            "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"api_error\",\"message\":\"tail cut\"}}\n\n",
        );
        let out_err = apply_safeguard_fallback(
            sse_response(vec![Ok(Bytes::from(tail_error.to_owned()))], false),
            AutoModeSafeguardMode::MockAllow,
        )
        .await;
        let err_bytes = out_err.into_body().collect().await.unwrap().to_bytes();
        assert_eq!(err_bytes, Bytes::from(tail_error));

        // 3) message_stop 之后发生底层流 Err：绝不补齐 safeguard_results，且传播原错误。
        let chunks = vec![
            Ok(Bytes::from_static(
                b"event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"}}\n\nevent: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
            )),
            Err(AxumError::new(io::Error::new(
                io::ErrorKind::UnexpectedEof,
                "tail eof",
            ))),
        ];
        let out_stream_err = apply_safeguard_fallback(
            sse_response(chunks, false),
            AutoModeSafeguardMode::MockAllow,
        )
        .await;
        let mut data_stream = out_stream_err.into_body().into_data_stream();
        let mut seen_bytes = Vec::new();
        let mut saw_err = false;
        while let Some(item) = data_stream.next().await {
            match item {
                Ok(b) => seen_bytes.extend_from_slice(&b),
                Err(_) => saw_err = true,
            }
        }
        assert!(saw_err);
        assert!(!String::from_utf8_lossy(&seen_bytes).contains("safeguard_results"));
    }

    #[tokio::test]
    async fn sse_oversized_events_skip_parsing_across_single_multi_and_split_delimiter_chunks() {
        let pad = " ".repeat(SAFEGUARD_SSE_EVENT_LIMIT + 4096);
        // 故意在超过 2 MiB 的事件中放入 tool_use，若正确跳过解析则不会出现在最终 tool_uses 中。
        let oversized_tool_event = format!(
            "event: content_block_start\ndata: {{\"type\":\"content_block_start\",\"index\":0,\"content_block\":{{\"type\":\"tool_use\",\"id\":\"toolu_oversized_skip\",\"name\":\"Bash\",\"input\":{{}}}},\"pad\":\"{pad}\"}}\r\n\r\n"
        );
        let normal_tool_and_tail = concat!(
            "event: content_block_start\r\ndata: {\"type\":\"content_block_start\",\"index\":1,\"content_block\":{\"type\":\"tool_use\",\"id\":\"toolu_normal_keep\",\"name\":\"Read\",\"input\":{}}}\r\n\r\n",
            "event: message_delta\r\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"tool_use\"}}\r\n\r\n",
            "event: message_stop\r\ndata: {\"type\":\"message_stop\"}\r\n\r\n",
        );

        // 1) 单块完整超限（>2 MiB 且自带分隔符）
        let case_single = vec![
            Ok(Bytes::from(oversized_tool_event.clone())),
            Ok(Bytes::from(normal_tool_and_tail)),
        ];
        // 2) 跨块超限（分 3 块送达，块内无分隔符直到最后一块）
        let split_a = oversized_tool_event.len() / 3;
        let split_b = split_a * 2;
        let case_multi = vec![
            Ok(Bytes::copy_from_slice(&oversized_tool_event.as_bytes()[..split_a])),
            Ok(Bytes::copy_from_slice(&oversized_tool_event.as_bytes()[split_a..split_b])),
            Ok(Bytes::copy_from_slice(&oversized_tool_event.as_bytes()[split_b..])),
            Ok(Bytes::from(normal_tool_and_tail)),
        ];
        // 3) 分隔符 `\r\n\r\n` 逐字节跨 4 块切开
        let body_without_delim = &oversized_tool_event.as_bytes()[..oversized_tool_event.len() - 4];
        let case_split_delim = vec![
            Ok(Bytes::copy_from_slice(body_without_delim)),
            Ok(Bytes::from_static(b"\r")),
            Ok(Bytes::from_static(b"\n")),
            Ok(Bytes::from_static(b"\r")),
            Ok(Bytes::from_static(b"\n")),
            Ok(Bytes::from(normal_tool_and_tail)),
        ];

        for (label, chunks) in [
            ("single_chunk", case_single),
            ("multi_chunk", case_multi),
            ("split_delimiter", case_split_delim),
        ] {
            let out = apply_safeguard_fallback(
                sse_response(chunks, false),
                AutoModeSafeguardMode::MockAllow,
            )
            .await;
            let bytes = out.into_body().collect().await.unwrap().to_bytes();
            let text = String::from_utf8(bytes.to_vec()).unwrap();
            assert!(
                text.contains(&oversized_tool_event),
                "{label}: oversized event bytes must pass through intact"
            );
            let events: Vec<Value> = text
                .split("\r\n\r\n")
                .flat_map(|segment| segment.split("\n\n"))
                .filter_map(|raw| extract_sse_data(raw.as_bytes()))
                .filter_map(|data| serde_json::from_str::<Value>(&data).ok())
                .collect();
            let delta = events
                .iter()
                .find(|e| e["type"] == "message_delta")
                .expect("message_delta must exist");
            let tool_uses = delta["delta"]["safeguard_results"][0]["status"]["tool_uses"]
                .as_object()
                .expect("tool_uses object");
            assert!(
                !tool_uses.contains_key("toolu_oversized_skip"),
                "{label}: oversized event must skip JSON parsing"
            );
            assert_eq!(
                tool_uses.get("toolu_normal_keep").and_then(|v| v.get("outcome")),
                Some(&json!("not_flagged")),
                "{label}: subsequent normal tool_use must still be evaluated"
            );
        }
    }

    #[tokio::test]
    async fn json_handles_plain_gzip_overflow_and_decompress_bomb_safely() {
        // 1) 普通 JSON 补齐多工具 ID 并更新 Content-Length
        let plain = json!({
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "content": [
                {"type": "text", "text": "ok"},
                {"type": "tool_use", "id": "toolu_json_1", "name": "Bash", "input": {}}
            ],
            "stop_reason": "tool_use"
        });
        let plain_resp = Response::builder()
            .status(StatusCode::OK)
            .header(CONTENT_TYPE, "application/json")
            .body(Body::from(serde_json::to_vec(&plain).unwrap()))
            .unwrap();
        let out = apply_safeguard_fallback(plain_resp, AutoModeSafeguardMode::MockAllow).await;
        let body = out.into_body().collect().await.unwrap().to_bytes();
        let parsed: Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(
            parsed["safeguard_results"][0]["status"]["tool_uses"]["toolu_json_1"]["outcome"],
            "not_flagged"
        );

        // 2) gzip 压缩 JSON：有界解压补齐，移除旧 Content-Encoding/Transfer-Encoding 并写新 Content-Length
        let mut encoder = GzEncoder::new(Vec::new(), Compression::default());
        encoder
            .write_all(&serde_json::to_vec(&plain).unwrap())
            .unwrap();
        let compressed = encoder.finish().unwrap();
        let gz_resp = Response::builder()
            .status(StatusCode::OK)
            .header(CONTENT_TYPE, "application/json")
            .header(CONTENT_ENCODING, "gzip")
            .header(TRANSFER_ENCODING, "chunked")
            .body(Body::from(compressed))
            .unwrap();
        let gz_out = apply_safeguard_fallback(gz_resp, AutoModeSafeguardMode::MockBlock).await;
        assert!(gz_out.headers().get(CONTENT_ENCODING).is_none());
        assert!(gz_out.headers().get(TRANSFER_ENCODING).is_none());
        let expected_len = gz_out
            .headers()
            .get(CONTENT_LENGTH)
            .unwrap()
            .to_str()
            .unwrap()
            .parse::<usize>()
            .unwrap();
        let gz_body = gz_out.into_body().collect().await.unwrap().to_bytes();
        assert_eq!(gz_body.len(), expected_len);
        let gz_parsed: Value = serde_json::from_slice(&gz_body).unwrap();
        assert_eq!(
            gz_parsed["safeguard_results"][0]["status"]["tool_uses"]["toolu_json_1"]["outcome"],
            "flagged"
        );

        // 3) 解压超过 10 MiB 的 gzip 炸弹：fail-open 保留原始压缩字节与原头
        let mut bomb_encoder = GzEncoder::new(Vec::new(), Compression::fast());
        let zeros = vec![b'a'; 1024 * 1024];
        for _ in 0..11 {
            bomb_encoder.write_all(&zeros).unwrap();
        }
        let bomb_bytes = bomb_encoder.finish().unwrap();
        assert!(bomb_bytes.len() < SAFEGUARD_JSON_BODY_LIMIT);
        let bomb_resp = Response::builder()
            .status(StatusCode::OK)
            .header(CONTENT_TYPE, "application/json")
            .header(CONTENT_ENCODING, "gzip")
            .body(Body::from(bomb_bytes.clone()))
            .unwrap();
        let bomb_out = apply_safeguard_fallback(bomb_resp, AutoModeSafeguardMode::MockAllow).await;
        assert_eq!(
            bomb_out
                .headers()
                .get(CONTENT_ENCODING)
                .unwrap()
                .to_str()
                .unwrap(),
            "gzip"
        );
        let bomb_out_bytes = bomb_out.into_body().collect().await.unwrap().to_bytes();
        assert_eq!(bomb_out_bytes, Bytes::from(bomb_bytes));

        // 4) 未知长度原始字节超 10 MiB：拼回已读前缀与剩余原流，无损透传
        let part_a = Bytes::from(vec![b'A'; 6 * 1024 * 1024]);
        let part_b = Bytes::from(vec![b'B'; 5 * 1024 * 1024]);
        let part_c = Bytes::from(vec![b'C'; 1024]);
        let chunked_big = Response::builder()
            .status(StatusCode::OK)
            .header(CONTENT_TYPE, "application/json")
            .body(Body::from_stream(stream::iter(vec![
                Ok::<Bytes, AxumError>(part_a.clone()),
                Ok(part_b.clone()),
                Ok(part_c.clone()),
            ])))
            .unwrap();
        let spliced_out =
            apply_safeguard_fallback(chunked_big, AutoModeSafeguardMode::MockAllow).await;
        let spliced_bytes = spliced_out.into_body().collect().await.unwrap().to_bytes();
        assert_eq!(
            spliced_bytes.len(),
            part_a.len() + part_b.len() + part_c.len()
        );
        assert!(spliced_bytes.starts_with(b"AAAA"));
        assert!(spliced_bytes.ends_with(b"CCCC"));
    }

    #[tokio::test]
    async fn applies_to_local_summary_preserving_header_and_skips_non_200() {
        let header = "x-flower2api-local-response";
        let local_json = Response::builder()
            .status(StatusCode::OK)
            .header(CONTENT_TYPE, "application/json")
            .header(header, "agy_agent_summary")
            .body(Body::from(
                r#"{"id":"m1","type":"message","role":"assistant","content":[{"type":"text","text":"Reading a.rs"}],"stop_reason":"end_turn","usage":{"input_tokens":0,"output_tokens":0,"cache_read_input_tokens":0}}"#,
            ))
            .unwrap();
        let out_json = apply_safeguard_fallback(local_json, AutoModeSafeguardMode::MockAllow).await;
        assert_eq!(out_json.headers()[header], "agy_agent_summary");
        let parsed: Value = serde_json::from_slice(
            &out_json.into_body().collect().await.unwrap().to_bytes(),
        )
        .unwrap();
        assert_eq!(parsed["usage"]["input_tokens"], 0);
        assert_eq!(parsed["usage"]["output_tokens"], 0);
        assert_eq!(
            parsed["safeguard_results"],
            json!([{"type": "dangerous_tool_use", "status": {"type": "available", "tool_uses": {}}}])
        );

        let local_sse = Response::builder()
            .status(StatusCode::OK)
            .header(CONTENT_TYPE, "text/event-stream")
            .header(header, "agy_agent_summary")
            .body(Body::from(concat!(
                "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"m2\",\"type\":\"message\",\"role\":\"assistant\",\"content\":[],\"usage\":{\"input_tokens\":0,\"output_tokens\":0,\"cache_read_input_tokens\":0}}}\n\n",
                "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n",
                "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"Reading a.rs\"}}\n\n",
                "event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n",
                "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\",\"stop_sequence\":null},\"usage\":{\"input_tokens\":0,\"output_tokens\":0,\"cache_read_input_tokens\":0}}\n\n",
                "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
            )))
            .unwrap();
        let out_sse = apply_safeguard_fallback(local_sse, AutoModeSafeguardMode::MockBlock).await;
        assert_eq!(out_sse.headers()[header], "agy_agent_summary");
        let sse_events = collect_sse_events(out_sse).await;
        let delta = sse_events
            .iter()
            .find(|event| event["type"] == "message_delta")
            .expect("应保留 message_delta");
        assert_eq!(delta["delta"]["stop_reason"], "end_turn");
        assert_eq!(delta["usage"]["input_tokens"], 0);
        assert_eq!(delta["usage"]["output_tokens"], 0);
        assert_eq!(
            delta["delta"]["safeguard_results"],
            json!([{"type": "dangerous_tool_use", "status": {"type": "available", "tool_uses": {}}}])
        );

        let passthrough = Response::builder()
            .status(StatusCode::OK)
            .header(CONTENT_TYPE, "application/json")
            .header(header, "agy_agent_summary")
            .body(Body::from(
                r#"{"id":"m3","type":"message","role":"assistant","content":[]}"#,
            ))
            .unwrap();
        let out_pass =
            apply_safeguard_fallback(passthrough, AutoModeSafeguardMode::Passthrough).await;
        let pass_parsed: Value = serde_json::from_slice(
            &out_pass.into_body().collect().await.unwrap().to_bytes(),
        )
        .unwrap();
        assert!(pass_parsed.get("safeguard_results").is_none());

        let err = Response::builder()
            .status(StatusCode::BAD_REQUEST)
            .header(CONTENT_TYPE, "application/json")
            .body(Body::from(r#"{"type":"error"}"#))
            .unwrap();
        let err_out = apply_safeguard_fallback(err, AutoModeSafeguardMode::MockAllow).await;
        assert_eq!(err_out.status(), StatusCode::BAD_REQUEST);
    }
}
