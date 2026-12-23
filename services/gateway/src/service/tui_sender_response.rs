//! 网关侧 V2 响应投影包装，在共享纯投影核心上注入会话策略拒答持久化。

use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;

use axum::body::{Body, Bytes};
use axum::http::StatusCode;
use axum::response::Response;
#[cfg(test)]
use futures_util::StreamExt;
use serde_json::{Value, json};
use uuid::Uuid;

use crate::error::AppError;
use crate::service::session_policy_block;
pub(super) use sender_protocol::tui_sender_response::{
    NORMALIZATION_UNIT_LIMIT, PolicyRefusalObserver, RefusalProjectionFailure, error_body,
    error_frame, normalization_limit_error, project, project_with_observer,
};

#[cfg(test)]
type Object<'a> = std::collections::HashMap<String, &'a serde_json::value::RawValue>;

struct GatewayPolicyRefusalObserver {
    account_id: i64,
    recorder: Option<session_policy_block::PolicyRecorder>,
}

impl PolicyRefusalObserver for GatewayPolicyRefusalObserver {
    fn wrap_success_body(&self, body: Body) -> Body {
        session_policy_block::observe_response(Response::new(body), self.account_id, Vec::new())
            .into_body()
    }

    fn remember(
        &self,
        reason: &'static str,
    ) -> Pin<Box<dyn Future<Output = Result<(), sender_protocol::error::AppError>> + Send + '_>> {
        let account = self.account_id;
        let recorder = self.recorder.clone();
        Box::pin(async move {
            if let Some(recorder) = recorder {
                recorder
                    .remember(account, reason)
                    .await
                    .map_err(sender_protocol::error::AppError::from)
            } else {
                session_policy_block::remember_current(account, reason)
                    .await
                    .map_err(sender_protocol::error::AppError::from)
            }
        })
    }

    fn mark_response(&self, response: &mut Response) {
        response
            .extensions_mut()
            .insert(session_policy_block::PolicyRefusal);
    }
}

/// 在改写模型消息与错误之前按原会话登记拒答。旧式 sender 可省略网关会话。
/// @param status 来源状态。@param content_type 已核验类型。@param body 原来源分片。
/// @param policy_account 已核验来源的实际账号。@return 公开 Messages 响应或持久化错误。
pub(super) async fn project_observed(
    status: StatusCode,
    content_type: &str,
    body: Body,
    policy_account: Option<i64>,
) -> Result<Response, AppError> {
    let observer = policy_account.map(|account_id| {
        Arc::new(GatewayPolicyRefusalObserver {
            account_id,
            recorder: session_policy_block::current_recorder(),
        }) as Arc<dyn PolicyRefusalObserver>
    });
    project_with_observer(status, content_type, body, observer)
        .await
        .map_err(AppError::from)
}

#[cfg(test)]
mod tests {
    use std::io;
    use std::time::Duration;

    use futures_util::{Stream, stream::iter};
    use http_body_util::BodyExt;
    use tokio::sync::oneshot;
    use tokio::time::timeout;

    use super::*;
    use crate::service::usage::UsageCapture;

    fn inspect(body: &[u8]) -> UsageCapture {
        let mut usage = UsageCapture::observer(&Value::Null);
        for part in body.chunks(7) {
            usage.observe(part);
        }
        usage
    }

    // 用本机源实际协议的 64 KiB 分块形状驱动正常化器。
    const TEST_CHUNK_BYTES: usize = 64 * 1024;

    fn padded_payload(prefix: &[u8], suffix: &[u8], size: usize) -> Bytes {
        let mut bytes = Vec::with_capacity(size);
        bytes.extend_from_slice(prefix);
        bytes.resize(size - suffix.len(), b'x');
        bytes.extend_from_slice(suffix);
        Bytes::from(bytes)
    }

    fn uds_chunks(bytes: Bytes) -> impl Stream<Item = io::Result<Bytes>> + Send {
        iter(
            (0..bytes.len())
                .step_by(TEST_CHUNK_BYTES)
                .map(move |start| {
                    Ok(bytes.slice(start..(start + TEST_CHUNK_BYTES).min(bytes.len())))
                }),
        )
    }

    #[tokio::test]
    async fn gateway_id_json_enforces_local_normalization_limit_inclusively() {
        let head = br#"{"type":"message","id":"msg_source","content":[{"type":"text","text":""#;
        let tail = br#""}]}"#;
        let exact = padded_payload(head, tail, NORMALIZATION_UNIT_LIMIT);
        let response = project(
            StatusCode::OK,
            "application/json",
            Body::from_stream(uds_chunks(exact)),
        )
        .await;
        assert_eq!(response.status(), StatusCode::OK);
        let body = response.into_body().collect().await.unwrap().to_bytes();
        // 上限按源字节检查。生成的 ID 可以比来源 ID 长。
        assert!(body.len() > NORMALIZATION_UNIT_LIMIT);
        let payload: Object<'_> = serde_json::from_slice(&body).unwrap();
        let id: String = serde_json::from_str(payload["id"].get()).unwrap();
        assert!(Uuid::parse_str(id.strip_prefix("msg_").unwrap()).is_ok());
        assert!(body.ends_with(tail));

        let oversized = padded_payload(head, tail, NORMALIZATION_UNIT_LIMIT + 1);
        let response = project(
            StatusCode::OK,
            "application/json",
            Body::from_stream(uds_chunks(oversized)),
        )
        .await;
        assert_eq!(response.status(), StatusCode::BAD_GATEWAY);
        let body = response.into_body().collect().await.unwrap().to_bytes();
        let payload: Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(payload["error"]["type"], "api_error");
        assert_eq!(
            payload["error"]["message"],
            "V2 本机事件源的JSON 响应超过正常化缓冲上限 10 MiB"
        );
    }

    const TEST_START: &[u8] =
        b"data: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":3}}}\n\n";
    const TEST_STOP: &[u8] = b"data: {\"type\":\"message_stop\"}\n\n";
    const TEXT_DELTA: &[u8] =
        br#"data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":""#;
    const TEXT_DELTA_END: &[u8] = b"\"}}\n\n";

    #[tokio::test]
    async fn gateway_id_sse_limits_only_the_current_event() {
        for oversize in [false, true] {
            let event = padded_payload(
                TEXT_DELTA,
                TEXT_DELTA_END,
                NORMALIZATION_UNIT_LIMIT + usize::from(oversize),
            );
            let source = uds_chunks(Bytes::from_static(TEST_START))
                .chain(uds_chunks(event.clone()))
                .chain(uds_chunks(Bytes::from_static(TEST_STOP)));
            let response = project(
                StatusCode::OK,
                "text/event-stream",
                Body::from_stream(source),
            )
            .await;
            assert_eq!(response.status(), StatusCode::OK);
            let mut body = response.into_body();
            let start = body.frame().await.unwrap().unwrap().into_data().unwrap();
            assert!(start.windows(4).any(|part| part == b"msg_"));
            let next = body.frame().await.unwrap().unwrap().into_data().unwrap();
            if oversize {
                assert_eq!(
                    next,
                    error_frame(&normalization_limit_error("单条 SSE 事件"))
                );
            } else {
                assert_eq!(next, event);
                assert_eq!(
                    body.frame().await.unwrap().unwrap().into_data().unwrap(),
                    TEST_STOP
                );
            }
            // 超界只交付一个错误事件。来源中即使还有成功终态也不能继续透传。
            assert!(body.frame().await.is_none());
        }
    }

    #[tokio::test]
    async fn gateway_id_sse_cumulative_payload_can_exceed_local_buffer_limit() {
        let delta = padded_payload(TEXT_DELTA, TEXT_DELTA_END, 768 * 1024);
        let event_count = NORMALIZATION_UNIT_LIMIT / delta.len() + 1;
        let end = Bytes::from_static(
            br#"data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":9,"cache_read_input_tokens":4,"cache_creation_input_tokens":7,"cache_creation":{"ephemeral_5m_input_tokens":2,"ephemeral_1h_input_tokens":5}}}

data: {"type":"message_stop"}

"#,
        );
        let source = uds_chunks(Bytes::from_static(TEST_START))
            .chain(
                iter((0..event_count).map({
                    let delta = delta.clone();
                    move |_| uds_chunks(delta.clone())
                }))
                .flatten(),
            )
            .chain(uds_chunks(end));
        let response = project(
            StatusCode::OK,
            "text/event-stream",
            Body::from_stream(source),
        )
        .await;
        let mut body = response.into_body();
        let mut usage = UsageCapture::observer(&Value::Null);
        let first = body.frame().await.unwrap().unwrap().into_data().unwrap();
        usage.observe(&first);
        let mut total = 0;
        for _ in 0..event_count {
            let frame = body.frame().await.unwrap().unwrap().into_data().unwrap();
            assert_eq!(frame, delta);
            total += frame.len();
            usage.observe(&frame);
        }
        assert!(total > NORMALIZATION_UNIT_LIMIT);
        while let Some(frame) = body.frame().await {
            usage.observe(&frame.unwrap().into_data().unwrap());
        }
        let observation = usage.observation(true);
        assert_eq!(
            observation.tokens,
            [Some(3), Some(9), Some(4), Some(7), Some(2), Some(5)]
        );
        assert!(observation.error_type.is_none());
        assert!(!observation.partial);
    }

    #[tokio::test]
    async fn gateway_id_stream_keeps_tools_signatures_cache_and_late_usage() {
        let (release, awaiting) = oneshot::channel();
        let start = b"\xef\xbb\xbf: before\r\nid: transport-id\r\nevent: message_start\r\ndata: {\"type\":\"message_start\",\r\ndata: \"message\":{\"id\": null, \"content\":[],\"usage\":{\"input_tokens\":100,\"cache_read_input_tokens\":25}}}\r\n\r\n";
        let tail = br#"event: content_block_start
data: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"toolu_original","name":"Read","input":{},"cache_control":{"type":"ephemeral","ttl":"1h"}}}

event: content_block_delta
data: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\"id\":\"literal\"}"}}

event: content_block_stop
data: {"type":"content_block_stop","index":0}

event: content_block_start
data: {"type":"content_block_start","index":1,"content_block":{"type":"thinking","thinking":"\u4e2d"}}

event: content_block_delta
data: {"type":"content_block_delta","index":1,"delta":{"type":"signature_delta","signature":"abc/xyz=="}}

event: content_block_stop
data: {"type":"content_block_stop","index":1}

event: message_delta
data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},
data: "usage":{"output_tokens":7,"cache_read_input_tokens":41,"cache_creation_input_tokens":34,"cache_creation":{"ephemeral_5m_input_tokens":13,"ephemeral_1h_input_tokens":21}}}

event: message_stop
data: {"type":"message_stop"}

"#;
        let source = iter(
            start
                .chunks(1)
                .map(|part| Ok::<_, io::Error>(Bytes::copy_from_slice(part))),
        )
        .chain(futures_util::stream::once(async move {
            awaiting.await.unwrap();
            Ok(Bytes::from_static(tail))
        }));
        let mut body = project(
            StatusCode::OK,
            "text/event-stream",
            Body::from_stream(source),
        )
        .await
        .into_body();
        let frame = timeout(Duration::from_secs(2), body.frame())
            .await
            .unwrap()
            .unwrap()
            .unwrap()
            .into_data()
            .unwrap();
        let mut edited = frame.to_vec();
        let start_usage = inspect(&[edited.as_slice(), b"\n"].concat()).observation(false);
        let id = start_usage.message_id.unwrap();
        let independent = id.strip_prefix("msg_").unwrap();
        assert!(Uuid::parse_str(independent).is_ok());
        let exact_prefix = String::from_utf8_lossy(start).replacen("null", &format!("\"{id}\""), 1);
        assert_eq!(edited, &exact_prefix.as_bytes()[..exact_prefix.len() - 1]);
        release.send(()).unwrap();
        edited.extend(body.collect().await.unwrap().to_bytes());
        assert_eq!(edited, [exact_prefix.as_bytes(), tail].concat());
        let observed = inspect(&edited).observation(true);
        assert_eq!(
            observed.tokens,
            [Some(100), Some(7), Some(41), Some(34), Some(13), Some(21)]
        );
        assert_eq!(observed.stop_reason.as_deref(), Some("tool_use"));
        assert!(!observed.partial);
    }

    #[tokio::test]
    async fn gateway_id_json_changes_top_level_id_only_and_uses_fresh_ids() {
        let payload = r#"  { "type":"message", "id":"msg_original", "content":[{"type":"tool_use","id":"toolu_7","input":{"id":"same","x":1.23000e3},"cache_control":{"type":"ephemeral","ttl":"5m"}},{"type":"thinking","thinking":"\u4e2d","signature":"sig=="}], "usage":{"input_tokens":100,"output_tokens":7,"cache_read_input_tokens":41,"cache_creation_input_tokens":34,"cache_creation":{"ephemeral_5m_input_tokens":13,"ephemeral_1h_input_tokens":21}} } "#;
        let mut first_id = None;
        for original in [
            payload.to_owned(),
            payload.replace("\"id\":\"msg_original\", ", ""),
        ] {
            let response = project(
                StatusCode::OK,
                "application/json",
                Body::from(original.clone()),
            )
            .await;
            assert_eq!(response.status(), StatusCode::OK);
            let wire = response.into_body().collect().await.unwrap().to_bytes();
            let usage = inspect(&wire).observation(true);
            let id = usage.message_id.unwrap();
            assert!(Uuid::parse_str(id.strip_prefix("msg_").unwrap()).is_ok());
            assert_ne!(first_id, Some(id.clone()));
            if first_id.is_none() {
                assert_eq!(wire, payload.replace("msg_original", &id));
                first_id = Some(id);
            } else {
                assert_eq!(
                    wire,
                    original.replacen('{', &format!("{{\"id\":\"{id}\","), 1)
                );
            }
            assert_eq!(
                usage.tokens,
                [Some(100), Some(7), Some(41), Some(34), Some(13), Some(21)]
            );
            assert!(!usage.partial);
        }
    }

    #[tokio::test]
    async fn gateway_id_errors_terminate_stream_and_report_partial_usage() {
        let begin = b"data: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":123,\"output_tokens\":7,\"cache_read_input_tokens\":25}}}\n\n";
        for (tail, kind) in [
            (
                b"event: error\ndata: {\"error\":{\"type\":\"overloaded_error\",\"message\":\"fixture busy\"}}\n\ndata: {\"type\":\"message_stop\"}\n\n".as_slice(),
                "overloaded_error",
            ),
            (b"data: {\"type\":\"error\",\"message\":\"fixture failed\"}\n\n", "api_error"),
            (b"data: {\"type\":\"message_delta\"", "api_error"),
            (b"", "api_error"),
        ] {
            let reply = project(StatusCode::OK, "text/event-stream", Body::from([begin.as_slice(), tail].concat())).await;
            let wire = reply.into_body().collect().await.unwrap().to_bytes();
            let text = std::str::from_utf8(&wire).unwrap();
            assert_eq!(text.matches("event: error\n").count(), 1);
            assert!(!text.contains("message_stop"), "{text}");
            let usage = inspect(&wire).observation(true);
            assert_eq!(usage.error_type.as_deref(), Some(kind));
            assert_eq!(usage.tokens[2], Some(25));
            assert!(usage.partial);
        }
    }

    #[tokio::test]
    async fn gateway_id_broken_stream_preserves_late_usage_and_marks_partial() {
        let start = br#"data: {"type":"message_start","message":{"usage":{"input_tokens":3,"cache_read_input_tokens":2}}}

data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},
data: "usage":{"output_tokens":4,"cache_read_input_tokens":5,"cache_creation_input_tokens":7,"cache_creation":{"ephemeral_5m_input_tokens":3,"ephemeral_1h_input_tokens":4}}}

"#;
        let stop = b"data: {\"type\":\"message_stop\"}\r\n\r\n";
        for stopped in [false, true] {
            let prefix = if stopped {
                [start.as_slice(), stop].concat()
            } else {
                start.to_vec()
            };
            let source = iter([
                Ok(Bytes::from(prefix)),
                Err(io::Error::from(io::ErrorKind::UnexpectedEof)),
            ]);
            let response = project(
                StatusCode::OK,
                "text/event-stream",
                Body::from_stream(source),
            )
            .await;
            let wire = response.into_body().collect().await.unwrap().to_bytes();
            let usage = inspect(&wire).observation(true);
            assert_eq!(usage.error_type.as_deref(), Some("api_error"));
            assert_eq!(
                usage.tokens,
                [Some(3), Some(4), Some(5), Some(7), Some(3), Some(4)]
            );
            assert!(usage.partial);
        }
    }

    #[tokio::test]
    async fn gateway_id_normalizes_http_errors_and_never_assigns_an_error_id() {
        for (status, source, expected, kind) in [
            (
                StatusCode::UNAUTHORIZED,
                r#"{"error":"fixture refusal"}"#,
                StatusCode::UNAUTHORIZED,
                "authentication_error",
            ),
            (
                StatusCode::TOO_MANY_REQUESTS,
                "{}",
                StatusCode::TOO_MANY_REQUESTS,
                "rate_limit_error",
            ),
            (
                StatusCode::OK,
                r#"{"type":"error","error":{"type":"overloaded_error","message":"fixture busy"}}"#,
                StatusCode::BAD_GATEWAY,
                "overloaded_error",
            ),
        ] {
            let response = project(status, "application/json", Body::from(source)).await;
            assert_eq!(response.status(), expected);
            let body = response.into_body().collect().await.unwrap().to_bytes();
            let value: Value = serde_json::from_slice(&body).unwrap();
            assert_eq!(value["type"], "error");
            assert_eq!(value["error"]["type"], kind);
            assert!(
                value["error"]["message"]
                    .as_str()
                    .is_some_and(|message| !message.is_empty())
            );
            assert!(value.get("id").is_none());
        }
    }

    /// 公开首帧前的错误只沿已绑定提供方保留标准元数据。@return 无。
    #[tokio::test]
    async fn http_errors_keep_only_standard_provider_metadata() {
        for (account, request_id, code, preserve) in [
            (Some(1), "req_01Synthetic", "synthetic_code", true),
            (None, "req_01Synthetic", "synthetic_code", false),
            (Some(1), "req_非法", "bad code", false),
        ] {
            let provider = json!({
                "type":"error", "request_id":request_id,
                "error":{"type":"invalid_request_error","message":"合成拒绝",
                    "details":{"error_code":code,"internal":"private"}}
            });
            let response = project_observed(
                StatusCode::BAD_REQUEST,
                "application/json",
                Body::from(provider.to_string()),
                account,
            )
            .await
            .unwrap();
            assert_eq!(response.status(), StatusCode::BAD_REQUEST);
            assert_eq!(
                response.headers().get("request-id").and_then(|v| v.to_str().ok()),
                preserve.then_some(request_id)
            );
            let body = response.into_body().collect().await.unwrap().to_bytes();
            let public: Value = serde_json::from_slice(&body).unwrap();
            let mut expected = error_body("invalid_request_error", "合成拒绝");
            if preserve {
                expected["request_id"] = json!(request_id);
                expected["error"]["details"] = json!({"error_code": code});
            }
            assert_eq!(public, expected);
        }
    }

    /// 私有空拒答证据可保留实际 HTTP 状态。缺失或其他类型的值不参与诊断。@return 无。
    #[tokio::test]
    async fn empty_refusal_does_not_publish_private_status_or_evidence() {
        let public = error_body("api_error", "V2 模型响应无效或提前终止");
        for (account, reason, upstream_status, expected) in [
            (Some(1), Some("refusal"), json!(200), Some(Some(200))),
            (Some(1), Some("refusal"), Value::Null, Some(None)),
            (Some(1), Some("refusal"), json!(200.0), Some(None)),
            (Some(1), Some("refusal"), json!("200"), Some(None)),
            (Some(1), Some("refusal"), json!(502), Some(None)),
            (Some(1), Some("end_turn"), json!(200), None),
            (Some(1), None, json!(200), None),
            (None, Some("refusal"), json!(200), None),
        ] {
            let mut private = public.clone();
            if let Some(reason) = reason {
                private["_tui_policy_evidence"] = json!({"stop_reason": reason});
            }
            if !upstream_status.is_null() {
                private["_tui_upstream_http_status"] = upstream_status;
            }
            let response = project_observed(
                StatusCode::BAD_GATEWAY,
                "application/json",
                Body::from(private.to_string()),
                account,
            )
            .await
            .unwrap();
            assert_eq!(response.status(), StatusCode::BAD_GATEWAY);
            assert_eq!(
                response
                    .extensions()
                    .get::<RefusalProjectionFailure>()
                    .map(|failure| failure.upstream_status),
                expected
            );
            let body = response.into_body().collect().await.unwrap().to_bytes();
            assert_eq!(serde_json::from_slice::<Value>(&body).unwrap(), public);
        }
    }
}
