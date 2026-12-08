//! 在公开 SSE 写入保活。模型事件、计量和响应重读继续使用原来的帧。

use std::time::Duration;

use axum::body::{Body, Bytes};
use axum::response::Response;
use futures_util::{StreamExt, stream};
use tokio::time::{Instant, sleep_until};

const START_AFTER: Duration = Duration::from_secs(60);
const INTERVAL: Duration = Duration::from_secs(15);
const PING_INTERVAL: Duration = Duration::from_secs(60);
const COMMENT: &[u8] = b": flower2api keepalive\n\n";
const PING: &[u8] = b"event: ping\ndata: {\"type\":\"ping\"}\n\n";

struct Keepalive {
    eligible_at: Instant,
    next_at: Instant,
    next_ping: Instant,
    message_started: bool,
}

impl Keepalive {
    fn new(now: Instant) -> Self {
        let eligible_at = now + START_AFTER;
        Self {
            eligible_at,
            next_at: eligible_at,
            next_ping: eligible_at,
            message_started: false,
        }
    }

    fn observe(&mut self, bytes: &[u8], now: Instant) {
        if bytes.starts_with(b"event: ping\n") {
            // 原工具送达可以先于真实消息起始发出进度帧，也要计入 ping 间隔。
            self.next_ping = now + PING_INTERVAL;
        } else if !bytes.is_empty() {
            self.message_started |= bytes.starts_with(b"event: message_start\n");
            self.next_at = self.eligible_at.max(now + INTERVAL);
        }
    }

    fn tick(&mut self, now: Instant) -> Bytes {
        self.next_at = now + INTERVAL;
        if self.message_started && now >= self.next_ping {
            self.next_ping = now + PING_INTERVAL;
            return Bytes::from_static(PING);
        }
        Bytes::from_static(COMMENT)
    }
}

/// 在已开流的 AGY V2 响应中插入保活。@param response 原 SSE 响应。@return 同头部和终态的响应流。
pub(super) fn wrap(response: Response) -> Response {
    let (parts, body) = response.into_parts();
    let stream = stream::unfold(
        (body.into_data_stream(), Keepalive::new(Instant::now())),
        |(mut body, mut clock)| async move {
            let item = tokio::select! {
                biased;
                item = body.next() => {
                    let item = item?;
                    if let Ok(bytes) = &item {
                        clock.observe(bytes, Instant::now());
                    }
                    item
                }
                _ = sleep_until(clock.next_at) => Ok(clock.tick(Instant::now())),
            };
            Some((item, (body, clock)))
        },
    );
    Response::from_parts(parts, Body::from_stream(stream))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn agy_v2_keepalive_preserves_message_boundaries_and_ping_interval() {
        let now = Instant::now();
        let at = |seconds| now + Duration::from_secs(seconds);
        let mut clock = Keepalive::new(now);
        clock.observe(PING, at(2));
        assert_eq!(clock.next_at, at(60));
        assert_eq!(clock.tick(at(60)), COMMENT);
        assert_eq!(clock.next_at, at(75));
        clock.observe(b"event: message_start\ndata: {}\n\n", at(72));
        assert_eq!(clock.next_at, at(87));
        assert_eq!(clock.tick(at(87)), PING);
        for seconds in [102, 117, 132] {
            assert_eq!(clock.next_at, at(seconds));
            assert_eq!(clock.tick(at(seconds)), COMMENT);
        }
        assert_eq!(clock.tick(at(147)), PING);
    }
}
