//! 已绑定 Unix 事件源显式选择的 Messages 响应转换。

use std::borrow::Cow;
use std::collections::HashMap;
use std::error::Error;
use std::future::Future;
use std::mem::take;
use std::ops::Range;
use std::pin::Pin;
use std::sync::Arc;

use axum::body::{Body, Bytes, to_bytes};
use axum::http::{HeaderValue, StatusCode, header::CONTENT_TYPE};
use axum::response::{IntoResponse, Response};
use bytes::Buf;
use futures_util::{StreamExt, stream::unfold};
use http_body_util::LengthLimitError;
use serde_json::value::RawValue;
use serde_json::{Value, json};
use uuid::Uuid;

use crate::error::AppError;
use crate::model::{classify_policy_refusal, is_anthropic_request_id};

// opt-in 改写按单个完整 JSON 或一个 SSE 事件聚合原始字节。这是本地缓冲输入预算。
// SSE 每派发一条事件就归零。CRLF 的收尾 LF 若单独透传，不占事件缓冲。
// 账户并发内存仍由运行环境的资源策略管理。
pub const NORMALIZATION_UNIT_LIMIT: usize = 10 * 1024 * 1024;

type Object<'a> = HashMap<String, &'a RawValue>;
const INVALID_RESPONSE: &str = "V2 本机事件源响应无效或提前终止";

/// 可选的策略拒答落盘钩子；网关侧注入持久化封禁，发送器侧传空保持零数据库依赖。
pub trait PolicyRefusalObserver: Send + Sync + 'static {
    /// 成功响应进入投影前按需包裹拒答观察流。
    fn wrap_success_body(&self, body: Body) -> Body {
        body
    }

    /// 持久化记录一次已分类的策略拒答。
    fn remember(
        &self,
        reason: &'static str,
    ) -> Pin<Box<dyn Future<Output = Result<(), AppError>> + Send + '_>>;

    /// 在最终 HTTP 响应扩展中标记本次为策略拒答。
    fn mark_response(&self, _response: &mut Response) {}
}

/// 私有拒答证据随公开错误返回到网关诊断，HTTP 状态由同次受管回包独立确认。
#[derive(Clone)]
pub struct RefusalProjectionFailure {
    pub upstream_status: Option<u16>,
}

/// 按来源的响应信封生成独立消息 ID，并将确定的错误收口成 Messages 格式。
/// @param status 来源 HTTP 状态。@param content_type 已核验类型。@param body 原来源分片。
/// @return 可直接交付的 HTTP 响应。
pub async fn project(status: StatusCode, content_type: &str, body: Body) -> Response {
    project_with_observer(status, content_type, body, None)
        .await
        .unwrap_or_else(IntoResponse::into_response)
}

/// 在改写模型消息与错误之前按原会话登记拒答。旧式 sender 可省略观察器。
/// @param status 来源状态。@param content_type 已核验类型。@param body 原来源分片。
/// @param observer 可选的网关策略拒答落盘钩子。@return 公开 Messages 响应或持久化错误。
pub async fn project_with_observer(
    status: StatusCode,
    content_type: &str,
    body: Body,
    observer: Option<Arc<dyn PolicyRefusalObserver>>,
) -> Result<Response, AppError> {
    let body = match observer.as_ref() {
        Some(obs) if status.is_success() => obs.wrap_success_body(body),
        _ => body,
    };
    if status == StatusCode::OK && content_type == "text/event-stream" {
        let stream = unfold(
            Some((Sse::default(), body.into_data_stream(), observer)),
            |state| async move {
                let (mut sse, mut source, observer) = state?;
                let output = loop {
                    match sse.next() {
                        Ok(Some(bytes)) => {
                            return Some((Ok(bytes), Some((sse, source, observer))));
                        }
                        Ok(None) => match source.next().await {
                            Some(Ok(bytes)) => sse.pending = bytes,
                            None if sse.stopped && sse.record.is_empty() => return None,
                            _ => break messages_error(None, StatusCode::BAD_GATEWAY),
                        },
                        Err(SseFailure::Invalid(error)) => break error,
                        Err(SseFailure::ErrorEvent(error)) => {
                            if let Some(obs) = observer.as_ref()
                                && let Some(reason) = error
                                    .as_ref()
                                    .and_then(|value| value.get("_tui_policy_evidence"))
                                    .and_then(classify_policy_refusal)
                                && let Err(failure) = obs.remember(reason).await
                            {
                                return Some((Err(failure), None));
                            }
                            break messages_error(error.as_ref(), StatusCode::BAD_GATEWAY);
                        }
                    }
                };
                Some((Ok(error_frame(&output)), None))
            },
        );
        return Ok((
            status,
            [(CONTENT_TYPE, "text/event-stream")],
            Body::from_stream(stream),
        )
            .into_response());
    }

    let error_status = if status == StatusCode::OK {
        StatusCode::BAD_GATEWAY
    } else {
        status
    };
    let bytes = match to_bytes(body, NORMALIZATION_UNIT_LIMIT).await {
        Err(error)
            if error
                .source()
                .is_some_and(|cause| cause.is::<LengthLimitError>()) =>
        {
            return Ok((
                error_status,
                axum::Json(normalization_limit_error("JSON 响应")),
            )
                .into_response());
        }
        result => result.ok(),
    };
    if status == StatusCode::OK
        && let Some(body) = bytes.as_ref()
        && let Ok(fields) = serde_json::from_slice::<Object<'_>>(body)
        && event_type(&fields).as_deref() == Some("message")
    {
        let edit = message_id(body, body, &fields);
        return Ok((
            status,
            [(CONTENT_TYPE, "application/json")],
            edit.apply(body),
        )
            .into_response());
    }

    let error = bytes.and_then(|body| serde_json::from_slice::<Value>(&body).ok());
    let has_observer = observer.is_some();
    let private_evidence = has_observer
        .then(|| error.as_ref()?.get("_tui_policy_evidence"))
        .flatten();
    let evidence = private_evidence.or_else(|| error.as_ref().filter(|_| !status.is_success()));
    let reason = has_observer
        .then(|| (!matches!(status.as_u16(), 401 | 429)).then(|| evidence.and_then(classify_policy_refusal)))
        .flatten()
        .flatten();
    let mut public = messages_error(error.as_ref(), error_status);
    let mut provider_request_id = None;
    if !status.is_success()
        && has_observer
        && let Some(source) = error.as_ref().filter(|value| value["type"] == "error")
    {
        if let Some(request_id) = source["request_id"]
            .as_str()
            .filter(|id| is_anthropic_request_id(id))
        {
            public["request_id"] = json!(request_id);
            provider_request_id = HeaderValue::from_str(request_id).ok();
        }
        if let Some(code) = source
            .pointer("/error/details/error_code")
            .and_then(Value::as_str)
            .filter(|code| {
                !code.is_empty() && code.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
            })
        {
            public["error"]["details"] = json!({"error_code": code});
        }
    }
    let mut response = (error_status, axum::Json(public)).into_response();
    if let Some(request_id) = provider_request_id {
        response.headers_mut().insert("request-id", request_id);
    }
    if status == StatusCode::BAD_GATEWAY
        && private_evidence.and_then(|value| value["stop_reason"].as_str()) == Some("refusal")
    {
        let upstream_status = (error
            .as_ref()
            .and_then(|value| value["_tui_upstream_http_status"].as_u64())
            == Some(200))
        .then_some(200);
        response
            .extensions_mut()
            .insert(RefusalProjectionFailure { upstream_status });
    }
    if let (Some(obs), Some(reason)) = (observer.as_ref(), reason) {
        obs.remember(reason).await?;
        obs.mark_response(&mut response);
    }
    Ok(response)
}

fn event_type(fields: &Object<'_>) -> Option<String> {
    serde_json::from_str(fields.get("type")?.get()).ok()
}

fn messages_error(source: Option<&Value>, status: StatusCode) -> Value {
    let error = source.and_then(|value| value.get("error"));
    let fallback = match status.as_u16() {
        400 | 422 => "invalid_request_error",
        413 => "request_too_large",
        401 => "authentication_error",
        403 => "permission_error",
        404 => "not_found_error",
        429 => "rate_limit_error",
        529 => "overloaded_error",
        _ => "api_error",
    };
    let kind = error
        .and_then(|error| error.get("type"))
        .and_then(Value::as_str)
        .filter(|kind| {
            matches!(
                *kind,
                "invalid_request_error"
                    | "authentication_error"
                    | "permission_error"
                    | "not_found_error"
                    | "request_too_large"
                    | "rate_limit_error"
                    | "api_error"
                    | "overloaded_error"
                    | "billing_error"
                    | "timeout_error"
            )
        })
        .unwrap_or(fallback);
    let message = error
        .and_then(|error| error.get("message").unwrap_or(error).as_str())
        .or_else(|| {
            source
                .and_then(|value| value.get("message"))
                .and_then(Value::as_str)
        })
        .filter(|message| !message.is_empty())
        .unwrap_or(INVALID_RESPONSE);
    error_body(kind, message)
}

pub fn normalization_limit_error(unit: &str) -> Value {
    let limit_mib = NORMALIZATION_UNIT_LIMIT / (1024 * 1024);
    let message = format!("V2 本机事件源的{unit}超过正常化缓冲上限 {limit_mib} MiB");
    error_body("api_error", &message)
}

pub fn error_body(kind: &str, message: &str) -> Value {
    json!({"type":"error","error":{"type":kind,"message":message}})
}

pub fn error_frame(error: &Value) -> Bytes {
    Bytes::from(format!("event: error\ndata: {error}\n\n"))
}

struct JsonEdit {
    range: Range<usize>,
    replacement: String,
}

impl JsonEdit {
    fn apply(self, bytes: &[u8]) -> Bytes {
        let mut out = Vec::with_capacity(bytes.len() - self.range.len() + self.replacement.len());
        out.extend_from_slice(&bytes[..self.range.start]);
        out.extend_from_slice(self.replacement.as_bytes());
        out.extend_from_slice(&bytes[self.range.end..]);
        Bytes::from(out)
    }
}

fn message_id(payload: &[u8], object: &[u8], fields: &Object<'_>) -> JsonEdit {
    let id = format!("\"msg_{}\"", Uuid::new_v4().simple());
    // RawValue 借用已解析的原始 JSON。只替换 ID 的字节区间，避免重编码其他字段。
    if let Some(previous) = fields.get("id") {
        let start = previous.get().as_ptr().addr() - payload.as_ptr().addr();
        return JsonEdit {
            range: start..start + previous.get().len(),
            replacement: id,
        };
    }
    let brace = object
        .iter()
        .position(|byte| *byte == b'{')
        .expect("已验证 JSON 对象");
    let start = object.as_ptr().addr() - payload.as_ptr().addr() + brace + 1;
    let comma = if fields.is_empty() { "" } else { "," };
    JsonEdit {
        range: start..start,
        replacement: format!("\"id\":{id}{comma}"),
    }
}

fn sse_fields(record: &[u8]) -> impl Iterator<Item = (&[u8], &[u8])> {
    record
        .strip_prefix(b"\xef\xbb\xbf")
        .unwrap_or(record)
        .split(|byte| matches!(*byte, b'\r' | b'\n'))
        .map(|line| {
            let Some(colon) = line.iter().position(|byte| *byte == b':') else {
                return (line, &b""[..]);
            };
            let value = &line[colon + 1..];
            (&line[..colon], value.strip_prefix(b" ").unwrap_or(value))
        })
}

fn data_lines(record: &[u8]) -> impl Iterator<Item = &[u8]> {
    sse_fields(record).filter_map(|(field, value)| (field == b"data").then_some(value))
}

fn patch_event(record: &[u8], mut edit: JsonEdit) -> Option<Bytes> {
    let mut start = 0;
    for line in data_lines(record) {
        let end = start + line.len();
        if edit.range.start >= start && edit.range.end <= end {
            let offset = line.as_ptr().addr() - record.as_ptr().addr();
            edit.range = (offset + edit.range.start - start)..(offset + edit.range.end - start);
            return Some(edit.apply(record));
        }
        // SSE 多个 data 行在逻辑 JSON 中以单个 LF 相连。
        start = end + 1;
    }
    None
}

#[derive(Default)]
struct Sse {
    pending: Bytes,
    record: Vec<u8>,
    line_len: usize,
    after_cr: bool,
    started: bool,
    stopped: bool,
}

enum SseFailure {
    Invalid(Value),
    ErrorEvent(Option<Value>),
}

impl Sse {
    fn next(&mut self) -> Result<Option<Bytes>, SseFailure> {
        while let Some(&byte) = self.pending.first() {
            if take(&mut self.after_cr) && byte == b'\n' {
                // CR 已经结束上一行。即使上一帧已交付，也要保留紧随其后的 LF。
                if self.record.is_empty() {
                    return Ok(Some(self.pending.split_to(1)));
                }
                self.append(byte)?;
                continue;
            }
            self.append(byte)?;
            if matches!(byte, b'\r' | b'\n') {
                self.after_cr = byte == b'\r';
                if take(&mut self.line_len) == 0 {
                    let frame = take(&mut self.record);
                    return self.project_frame(frame).map(Some);
                }
            } else {
                self.line_len += 1;
            }
        }
        Ok(None)
    }

    fn append(&mut self, byte: u8) -> Result<(), SseFailure> {
        if self.record.len() == NORMALIZATION_UNIT_LIMIT {
            return Err(SseFailure::Invalid(normalization_limit_error(
                "单条 SSE 事件",
            )));
        }
        if self.record.len() == self.record.capacity() {
            let capacity = (self.record.capacity() * 2).clamp(8, NORMALIZATION_UNIT_LIMIT);
            self.record.reserve_exact(capacity - self.record.len());
        }
        self.record.push(byte);
        self.pending.advance(1);
        Ok(())
    }

    fn project_frame(&mut self, record: Vec<u8>) -> Result<Bytes, SseFailure> {
        let invalid = || SseFailure::Invalid(messages_error(None, StatusCode::BAD_GATEWAY));
        let event_name = sse_fields(&record)
            .filter_map(|(name, value)| (name == b"event").then_some(value))
            .last();
        let mut lines = data_lines(&record);
        // 常见的单 data 行直接借用事件缓冲。多行按 SSE 规则拼接。
        let mut payload = Cow::Borrowed(lines.next().unwrap_or_default());
        for line in lines {
            let payload = payload.to_mut();
            payload.push(b'\n');
            payload.extend_from_slice(line);
        }
        if event_name == Some(b"error") {
            return Err(SseFailure::ErrorEvent(
                serde_json::from_slice(&payload).ok(),
            ));
        }
        if payload.is_empty() || self.stopped && payload.trim_ascii() == b"[DONE]" {
            return Ok(Bytes::from(record));
        }
        let fields = serde_json::from_slice::<Object<'_>>(&payload).map_err(|_| invalid())?;
        match event_type(&fields).as_deref() {
            Some("error") => Err(SseFailure::ErrorEvent(
                serde_json::from_slice(&payload).ok(),
            )),
            Some("message_start") if !self.started => {
                let message = fields.get("message").ok_or_else(invalid)?.get().as_bytes();
                let message_fields =
                    serde_json::from_slice::<Object<'_>>(message).map_err(|_| invalid())?;
                let edit = message_id(&payload, message, &message_fields);
                self.started = true;
                patch_event(&record, edit).ok_or_else(invalid)
            }
            Some("message_start") => Err(invalid()),
            Some("message_stop") if self.started => {
                self.stopped = true;
                Ok(Bytes::from(record))
            }
            Some("message_stop") => Err(invalid()),
            _ => Ok(Bytes::from(record)),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use http_body_util::BodyExt;

    #[tokio::test]
    async fn project_assigns_fresh_message_id_without_gateway_store() {
        let raw = br#"{"type":"message","id":"msg_source","content":[{"type":"text","text":"ok"}]}"#;
        let response = project(StatusCode::OK, "application/json", Body::from(raw.as_slice())).await;
        assert_eq!(response.status(), StatusCode::OK);
        let body = response.into_body().collect().await.unwrap().to_bytes();
        let parsed: Value = serde_json::from_slice(&body).unwrap();
        let id = parsed["id"].as_str().unwrap();
        assert_ne!(id, "msg_source");
        assert!(Uuid::parse_str(id.strip_prefix("msg_").unwrap()).is_ok());
    }
}
