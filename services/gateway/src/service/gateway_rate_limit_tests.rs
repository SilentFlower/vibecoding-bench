use super::NativeTurn;
use std::cell::RefCell;
use tokio::sync::Notify;

/// 固定工具回执收口的时点。测试通过实际响应观察器更新父轮账本。
#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum ReceiptRace {
    BeforeOwnerLookup,
    BeforeClaim,
}

tokio::task_local! {
    static RECEIPT_RACE: (ReceiptRace, RefCell<Option<NativeTurn>>, Arc<Notify>);
}

impl ReceiptRace {
    /// 在当前请求指定的位置交付父轮响应。@return 无。
    pub(super) async fn finish_parent(self) {
        let completion = RECEIPT_RACE
            .try_with(|(phase, parent, finished)| {
                if *phase == self {
                    parent
                        .borrow_mut()
                        .take()
                        .map(|turn| (turn, finished.clone()))
                } else {
                    None
                }
            })
            .ok()
            .flatten();
        if let Some((turn, finished)) = completion {
            let response = Response::new(Body::from(
                json!({
                    "type": "message", "role": "assistant", "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "合成父轮响应"}],
                    "usage": {"input_tokens": 2, "output_tokens": 1}
                })
                .to_string(),
            ));
            body::to_bytes(
                turn.observe_v2_response(response, &[], None).into_body(),
                8192,
            )
            .await
            .unwrap();
            finished.notify_one();
        }
    }
}

/// 隔离sender夹具驱动真实网关，核对分类、身份、绑定与资源生命周期。
mod rate_limit_tests {
    use super::{create_setup_gateway_account, test_gateway_service_with_scheduling};
    use crate::model::account::AccountAuthType;
    use crate::model::api_token::{ApiToken, ApiTokenStatus};
    use crate::store::memory::MemoryStore;
    use axum::body::{self, Body};
    use axum::extract::Request;
    use axum::http::StatusCode;
    use chrono::{Duration as ChronoDuration, Utc};
    use reqwest::Client;
    use serde_json::{Value, json};
    use std::collections::HashMap;
    use std::sync::Arc;
    use std::time::{Duration, Instant};
    use tokio::spawn;
    use tokio::time::{sleep, timeout};
    use uuid::Uuid;

    /// 以两个原生账号覆盖明确429、业务透传及原请求截止。
    /// @return 无；实际提交、诊断、身份、槽位或会话绑定错误时失败。
    #[tokio::test]
    #[ignore = "由 tests/native_rate_limit_fixture.py 提供独立回环sender"]
    async fn native_rate_limit_gateway_roundtrip() {
        assert_eq!(std::env::var("FLOWER_RATE_LIMIT_FIXTURE").unwrap(), "1");
        let client = Client::builder().no_proxy().build().unwrap();
        let observations = format!("{}/observations", std::env::var("V3_RUNTIME_URL").unwrap());
        for version in ["2.1.280", "2.1.293"] {
            let mut cases = vec![
                ("capacity", 200, 2),
                ("fable", 200, 2),
                ("business", 429, 1),
                ("exhausted", 429, 2),
                ("restricted", 429, 1),
                ("fablequota", 200, 1),
                ("signature-capacity", 200, 4),
                ("unknown", 502, 1),
                ("deadline", 429, 1),
                ("cancel", 429, 1),
            ];
            if version == "2.1.293" {
                cases.push(("transient", 200, 2));
            }
            for (scenario, expected_status, expected_attempts) in cases {
                let (service, store) = test_gateway_service_with_scheduling(
                    Arc::new(MemoryStore::new()),
                    "https://api.anthropic.com".into(),
                    "http://127.0.0.1:1".into(),
                    true,
                )
                .await;
                let service = Arc::new(service);
                let session = Uuid::new_v4().to_string();
                let label = format!("{scenario}-{version}-{session}");
                let mut primary = create_setup_gateway_account(
                    &service,
                    "rate-primary@example.invalid",
                    &format!("synthetic-primary-{label}"),
                    10,
                )
                .await;
                let mut backup = create_setup_gateway_account(
                    &service,
                    "rate-backup@example.invalid",
                    &format!("synthetic-backup-{label}"),
                    20,
                )
                .await;
                let primary_id = primary.id;
                for account in [&mut primary, &mut backup] {
                    account.request_backend = "native293".into();
                    if scenario.starts_with("fable") {
                        account.auth_type = AccountAuthType::Oauth;
                        account.access_token = account.setup_token.clone();
                        account.setup_token.clear();
                        account.refresh_token = format!("synthetic-refresh-{}-{label}", account.id);
                        account.expires_at = Some(Utc::now() + ChronoDuration::hours(1));
                    }
                    if scenario == "fablequota" && account.id == primary_id {
                        account.usage_data = json!({"seven_day_fable":{"utilization":60,
                            "resets_at":(Utc::now()+ChronoDuration::days(1)).to_rfc3339()}});
                    }
                    store.update(account).await.unwrap();
                    if scenario == "fablequota" {
                        store
                            .update_usage(account.id, &account.usage_data.to_string())
                            .await
                            .unwrap();
                    }
                }
                if scenario == "deadline" {
                    service
                        .settings_store
                        .upsert_many(&HashMap::from([(
                            "v3_admission_wait_seconds".into(),
                            "1".into(),
                        )]))
                        .await
                        .unwrap();
                    service
                        .account_svc
                        .scheduler()
                        .unwrap()
                        .reload(&service.settings_store)
                        .await
                        .unwrap();
                }
                let token = ApiToken {
                    id: 123,
                    name: "合成账号范围".into(),
                    token: "synthetic-token".into(),
                    allowed_accounts: if scenario == "restricted" {
                        primary.id.to_string()
                    } else {
                        String::new()
                    },
                    blocked_accounts: String::new(),
                    status: ApiTokenStatus::Active,
                    created_at: Utc::now(),
                    updated_at: Utc::now(),
                };
                let mut payload = json!({"model":if scenario.starts_with("fable") {"claude-fable-5-1"} else {"claude-sonnet-4-6"},
                    "max_tokens":128,"stream":false,"metadata":{"user_id":json!({"session_id":session}).to_string()},
                    "messages":[{"role":"user","content":label}]});
                if scenario == "signature-capacity" {
                    payload["messages"].as_array_mut().unwrap().push(json!({"role":"assistant",
                        "content":[{"type":"thinking","thinking":"合成历史","signature":"synthetic-invalid"},{"type":"text","text":"合成回答"}]}));
                    payload["messages"]
                        .as_array_mut()
                        .unwrap()
                        .push(json!({"role":"user","content":"继续"}));
                }
                let make_request = || {
                    Request::builder()
                        .method("POST")
                        .uri("/v1/messages")
                        .header(
                            "user-agent",
                            format!("claude-cli/{version} (external, cli)"),
                        )
                        .header("content-type", "application/json")
                        .body(Body::from(payload.to_string()))
                        .unwrap()
                };
                let started = Instant::now();
                let response = if matches!(scenario, "transient" | "cancel") {
                    let running = service.clone();
                    let request = make_request();
                    let sending_token = token.clone();
                    let pending = spawn(async move {
                        running.handle_request(request, Some(&sending_token)).await
                    });
                    timeout(Duration::from_secs(3), async {
                        loop {
                            let capacity = service
                                .account_svc
                                .get_account_capacity_info(&primary)
                                .await;
                            if capacity.transient_backoff_waiting > 0 {
                                assert_eq!(capacity.current_concurrency_units, 0);
                                break;
                            }
                            sleep(Duration::from_millis(10)).await;
                        }
                    })
                    .await
                    .unwrap();
                    if scenario == "cancel" {
                        pending.abort();
                        assert!(pending.await.unwrap_err().is_cancelled());
                        let capacity = service
                            .account_svc
                            .get_account_capacity_info(&primary)
                            .await;
                        assert_eq!(capacity.current_concurrency_units, 0);
                        assert_eq!(capacity.transient_backoff_waiting, 0);
                        let all: Vec<Value> = client
                            .get(&observations)
                            .send()
                            .await
                            .unwrap()
                            .json()
                            .await
                            .unwrap();
                        assert_eq!(
                            all.iter().filter(|record| record["label"] == label).count(),
                            1
                        );
                        continue;
                    }
                    timeout(Duration::from_secs(15), pending)
                        .await
                        .unwrap()
                        .unwrap()
                } else {
                    service.handle_request(make_request(), Some(&token)).await
                };
                assert_eq!(response.status().as_u16(), expected_status, "{label}");
                let request_id = response.headers()["x-cc2api-request-id"]
                    .to_str()
                    .unwrap()
                    .to_string();
                if scenario == "transient" {
                    assert!(started.elapsed() >= Duration::from_secs(10));
                }
                if scenario == "deadline" {
                    assert!(started.elapsed() < Duration::from_secs(3));
                }
                let response_body = body::to_bytes(response.into_body(), 8192).await.unwrap();
                if scenario == "business" {
                    let value: Value = serde_json::from_slice(&response_body).unwrap();
                    assert_eq!(
                        value["error"]["message"],
                        "long context requires usage credits"
                    );
                }
                let all: Vec<Value> = client
                    .get(&observations)
                    .send()
                    .await
                    .unwrap()
                    .json()
                    .await
                    .unwrap();
                let sent: Vec<_> = all
                    .iter()
                    .filter(|record| record["label"] == label)
                    .collect();
                assert_eq!(sent.len(), expected_attempts, "{label}");
                let expected_accounts = match scenario {
                    "capacity" | "fable" | "exhausted" => vec![primary.id, backup.id],
                    "fablequota" => vec![backup.id],
                    "signature-capacity" => vec![primary.id, primary.id, backup.id, backup.id],
                    "transient" => vec![primary.id, primary.id],
                    _ => vec![primary.id],
                };
                for (record, account_id) in sent.iter().zip(expected_accounts) {
                    assert_eq!(record["account_id"], account_id, "{label}");
                    // 两种入口画像都由当前 V1 固定的 2.1.293 发送器承载。
                    assert_eq!(record["version"], "2.1.293", "{label}");
                    assert_eq!(record["body"]["model"], payload["model"]);
                    assert_eq!(record["body"]["messages"][0], payload["messages"][0]);
                    let expected = if account_id == primary.id {
                        &primary
                    } else {
                        &backup
                    };
                    assert_eq!(record["device_id"], expected.device_id);
                }
                for account in [&primary, &backup] {
                    assert_eq!(
                        service
                            .account_svc
                            .get_account_capacity_info(account)
                            .await
                            .current_concurrency_units,
                        0,
                        "{label}"
                    );
                }
                let current = service.account_svc.get_account(primary.id).await.unwrap();
                assert_eq!(
                    current.rate_limit_reset_at.is_some(),
                    matches!(
                        scenario,
                        "capacity" | "exhausted" | "restricted" | "signature-capacity"
                    ),
                    "{label}"
                );
                let diagnostics = service.diagnostics_store().unwrap();
                diagnostics.flush().await.unwrap();
                let detail = diagnostics.detail(&request_id).await.unwrap();
                let observed_attempts = if scenario == "unknown" {
                    0
                } else {
                    expected_attempts
                };
                assert_eq!(
                    detail.request.attempt_count as usize, observed_attempts,
                    "{label}"
                );
                if matches!(scenario, "capacity" | "fable") {
                    assert_eq!(detail.attempts[0].status_code, Some(429));
                    assert_eq!(
                        detail.attempts[1].retry_reason.as_deref(),
                        Some("account_rate_limit")
                    );
                    // 再次使用同一会话，通过真实发送账号验证绑定已迁移到替代账号。
                    let next = service.handle_request(make_request(), Some(&token)).await;
                    assert_eq!(next.status(), StatusCode::OK);
                    body::to_bytes(next.into_body(), 8192).await.unwrap();
                    let all: Vec<Value> = client
                        .get(&observations)
                        .send()
                        .await
                        .unwrap()
                        .json()
                        .await
                        .unwrap();
                    assert_eq!(all.last().unwrap()["account_id"], backup.id);
                }
            }
        }
    }
}

/// 通过已鉴权的回环 sender 覆盖 V2 额度拒绝与暂停接收。
#[cfg(test)]
mod tui_quota_tests {
    use super::{
        GatewayService, RECEIPT_RACE, ReceiptRace, create_oauth_gateway_account_with_credentials,
        test_gateway_service_with_scheduling,
    };
    use crate::model::account::Account;
    #[cfg(unix)]
    use crate::model::account::TuiSystemPromptPolicy;
    use crate::model::api_token::{ApiToken, ApiTokenStatus};
    use crate::service::account::DEFAULT_REQUEST_SLOT_UNITS;
    use crate::service::account_work::AccountWorkUpdate;
    use crate::service::agent_summary::{
        AGENT_SUMMARY_EXAMPLES, AGENT_SUMMARY_HEADER, messages_summary,
    };
    use crate::service::request_session::claude_explicit_key;
    use crate::service::rewriter::CLAUDE_CODE_SYSTEM_PROMPT;
    use crate::service::runtime_transport::tui_account_status;
    use crate::service::tui_backend::TUI_V2;
    #[cfg(unix)]
    use crate::service::tui_backend::append_view;
    use crate::service::tui_native_drain::{TUI_V2_RECEIPT_VERSION, claim};
    use crate::service::tui_tool_history::{COMPACT_SESSION_PREFIX, SERVER_SESSION_PREFIX};
    use crate::service::v3_scheduling::RequestPhase;
    use crate::store::memory::MemoryStore;
    use axum::body::{Body, to_bytes};
    use axum::extract::Request;
    use axum::http::StatusCode;
    use axum::response::Response;
    use chrono::{Duration, Utc};
    use reqwest::Client;
    use serde_json::{Value, json};
    use sha2::{Digest, Sha256};
    use std::cell::RefCell;
    use std::collections::HashMap;
    use std::process::Command;
    use std::sync::Arc;
    use tokio::sync::Notify;
    use tokio::time::{Duration as TestDuration, sleep, timeout};
    use uuid::Uuid;

    async fn configure_v2(
        service: &GatewayService,
        index: i64,
        priority: i32,
    ) -> (Account, String) {
        let mut account = create_oauth_gateway_account_with_credentials(
            service,
            &format!("tui-quota-{index}@example.invalid"),
            &format!("synthetic-v2-access-{index}"),
            &format!("synthetic-v2-refresh-{index}"),
            Utc::now() + Duration::hours(1),
            priority,
        )
        .await;
        account.proxy_url = "http://127.0.0.1:1".into();
        service.account_svc.update_account(&account).await.unwrap();
        let (binding, idle) = tui_account_status(&account).await.unwrap();
        assert!(idle);
        let state = service.account_svc.tui_backend(account.id).await.unwrap();
        service
            .account_svc
            .update_tui_backend(account.id, &state, TUI_V2, "", &binding)
            .await
            .unwrap();
        assert_eq!(account.id, index);
        (account, binding)
    }

    /// 用 V2 回环发送器覆盖局部准入拒绝和辅助轮绑定竞争。
    /// @return 子进程通过全部选号与准入回归。
    #[test]
    fn tui_selection_admission_failover() {
        let fixture = r#"
import base64
import json
import os
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer

from native_rate_limit_fixture import TuiQuotaHandler

class AdmissionHandler(TuiQuotaHandler):
    """复用正式 V2 协议，控制主账号准备阶段的拒绝。"""

    def do_POST(self):
        """记录准备身份并按场景返回。@return 无。"""
        if self.path.endswith('/internal/tui-v2/prepare'):
            identity = json.loads(base64.b64decode(self.headers['x-v3-tui-reservation']))
            session = identity['session_id']
            account = identity['account_id']
            with self.lock:
                self.receipt_prepares.append([session, account, identity['continuation_only']])
            if account == 1 and session.startswith('prepare-'):
                self.rfile.read(int(self.headers['content-length']))
                if session.startswith('prepare-deadline-'):
                    time.sleep(2)
                else:
                    self.reply(429, {})
                return
        super().do_POST()

with ThreadingHTTPServer(('127.0.0.1', 0), AdmissionHandler) as server:
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = dict(os.environ, V3_RUNTIME_URL=f'http://127.0.0.1:{server.server_port}',
               V3_INTERNAL_TOKEN='synthetic-control-token' * 2, V3_DEPLOYMENT_ID='native-repair-fixture',
               V3_RELEASE='native-repair-fixture', V3_UPDATE_GATE_DIR='')
    raise SystemExit(subprocess.call(
        [sys.argv[1], 'tui_selection_admission_failover_roundtrip', 'tui_auxiliary_scheduling_conflict_roundtrip',
         '--ignored', '--nocapture', '--test-threads=1'], env=env))
"#;
        let status = Command::new("python3")
            .current_dir(concat!(env!("CARGO_MANIFEST_DIR"), "/tests"))
            .args(["-B", "-c", fixture])
            .arg(std::env::current_exe().unwrap())
            .status()
            .unwrap();
        assert!(status.success());
    }

    /// 检查换号前归还原工具回执，并通过发送器记录核对实际准备及提交的账号。
    /// @return 无，失败显示产生差异的场景。
    #[tokio::test]
    #[ignore = "由 tui_selection_admission_failover 启动局部拒绝的回环发送器"]
    async fn tui_selection_admission_failover_roundtrip() {
        let client = Client::builder().no_proxy().build().unwrap();
        let runtime = std::env::var("V3_RUNTIME_URL").unwrap();
        for (scenario, has_tools, expected_prepares) in [
            ("usage-5h", true, &[(2, false)][..]),
            ("usage-7d-alone", true, &[][..]),
            ("queue-sticky", false, &[(1, false), (2, false)][..]),
            ("queue-tool", true, &[(1, true), (2, false)][..]),
            ("queue-tool-alone", true, &[(1, true)][..]),
            ("prepare-sticky", false, &[(1, false), (2, false)][..]),
            ("prepare-tool", true, &[(1, true), (2, false)][..]),
            ("prepare-tool-alone", true, &[(1, true)][..]),
            ("prepare-deadline", true, &[(1, true)][..]),
        ] {
            let (service, store) = test_gateway_service_with_scheduling(
                Arc::new(MemoryStore::new()),
                "http://127.0.0.1:1".into(),
                "http://127.0.0.1:1".into(),
                true,
            )
            .await;
            let (mut primary, binding) = configure_v2(&service, 1, 10).await;
            let (backup, _) = configure_v2(&service, 2, 20).await;
            if scenario.ends_with("-alone") {
                service
                    .account_svc
                    .work_controls
                    .update(
                        backup.id,
                        AccountWorkUpdate {
                            api_accepting: Some(false),
                            ..Default::default()
                        },
                    )
                    .await
                    .unwrap();
            }
            let scheduler = service.account_svc.scheduler().unwrap();
            if scenario == "prepare-deadline" {
                service
                    .settings_store
                    .upsert_many(&HashMap::from([(
                        "v3_admission_wait_seconds".into(),
                        "1".into(),
                    )]))
                    .await
                    .unwrap();
                scheduler.reload(&service.settings_store).await.unwrap();
            }
            if scenario.starts_with("usage-") {
                primary.five_hour_usage_limit_percent = 80;
                primary.seven_day_usage_limit_percent = 80;
                store.update_usage_limits(&primary).await.unwrap();
                let window = if scenario == "usage-5h" {
                    "five_hour"
                } else {
                    "seven_day"
                };
                store
                    .update_usage(
                        primary.id,
                        &json!({(window): {"utilization": 80,
                            "resets_at": (Utc::now() + Duration::hours(2)).to_rfc3339()}})
                        .to_string(),
                    )
                    .await
                    .unwrap();
            }
            let token = ApiToken {
                id: 123,
                name: "合成令牌".into(),
                token: "synthetic-secret".into(),
                allowed_accounts: "1,2".into(),
                blocked_accounts: String::new(),
                status: ApiTokenStatus::Active,
                created_at: Utc::now(),
                updated_at: Utc::now(),
            };
            let session = format!("{scenario}-{}", Uuid::new_v4());
            let key = claude_explicit_key(token.id, &session);
            assert!(
                scheduler
                    .store
                    .claim_binding(primary.id, &key, None)
                    .await
                    .unwrap()
                    .is_some()
            );
            // 沿用回环发送器识别原工具续轮的标签。
            let label = format!("receipt-closed-{session}");
            let mut payload = json!({
                "model": "claude-sonnet-4-6", "max_tokens": 128, "stream": false,
                "messages": [{"role": "user", "content": label}]
            });
            let pool = service.account_svc.tui_database();
            let group = r#"["tool_admission_case"]"#;
            if has_tools {
                sqlx::query("INSERT INTO tui_native_turns VALUES('parent',1,$1,$2,$3,$4,$5)")
                    .bind(token.id)
                    .bind(&session)
                    .bind(&binding)
                    .bind(TUI_V2_RECEIPT_VERSION)
                    .bind(group)
                    .execute(&pool)
                    .await
                    .unwrap();
                payload["tools"] = json!([{"name": "Read", "input_schema": {"type": "object"}}]);
                payload["messages"].as_array_mut().unwrap().extend([
                    json!({"role": "assistant", "content": [{"type": "tool_use", "id": "tool_admission_case", "name": "Read", "input": {}}]}),
                    json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool_admission_case", "content": "合成工具结果"}]}),
                ]);
            }
            let queue = service
                .account_svc
                .get_or_create_queue(primary.id, primary.concurrency)
                .await;
            let wait = TestDuration::from_secs(30);
            let active = if scenario.starts_with("queue-") {
                Some(
                    queue
                        .acquire_tui(wait, DEFAULT_REQUEST_SLOT_UNITS, false)
                        .await
                        .unwrap(),
                )
            } else {
                None
            };
            let first = queue.acquire_tui(wait, DEFAULT_REQUEST_SLOT_UNITS, false);
            let second = queue.acquire_tui(wait, DEFAULT_REQUEST_SLOT_UNITS, false);
            tokio::pin!(first, second);
            if active.is_some() {
                // 明确占满两个等待位，让网关在真实准入点立即遇到 QueueFull。
                assert!(futures_util::poll!(&mut first).is_pending());
                assert!(futures_util::poll!(&mut second).is_pending());
                assert_eq!(queue.waiting_count(), 2);
            }
            let request = Request::builder()
                .method("POST")
                .uri("/v1/messages")
                .header("user-agent", "AI-Hub-Monitor/1.0")
                .header("content-type", "application/json")
                .header("x-claude-code-session-id", &session)
                .body(Body::from(payload.to_string()))
                .unwrap();
            let response = service.handle_request(request, Some(&token)).await;
            let status = response.status();
            let retry_after = response.headers().get("retry-after").cloned();
            let body = to_bytes(response.into_body(), 8192).await.unwrap();
            let switched = expected_prepares.last() == Some(&(2, false));
            let expected_status = if switched {
                StatusCode::OK
            } else {
                StatusCode::TOO_MANY_REQUESTS
            };
            assert_eq!(
                status,
                expected_status,
                "{scenario}: {}",
                String::from_utf8_lossy(&body)
            );
            if !switched {
                let error: Value = serde_json::from_slice(&body).unwrap();
                if scenario.starts_with("usage-") {
                    assert_eq!(
                        error["error"]["message"],
                        "账号已达到配置的 5 小时或 7 天用量上限，暂无可切换账号"
                    );
                } else {
                    assert_eq!(retry_after.unwrap(), "1", "{scenario}");
                    assert_eq!(
                        error["error"]["message"],
                        "本地准入容量不足或等待超时，请稍后重试"
                    );
                }
            }
            if has_tools {
                let parent: String =
                    sqlx::query_scalar("SELECT tools FROM tui_native_turns WHERE id='parent'")
                        .fetch_one(&pool)
                        .await
                        .unwrap();
                assert_eq!(parent, group, "{scenario}");
            }
            let prepares: Vec<(String, i64, bool)> = client
                .get(format!("{runtime}/receipt-prepares"))
                .send()
                .await
                .unwrap()
                .json()
                .await
                .unwrap();
            let prepared: Vec<_> = prepares
                .into_iter()
                .filter(|(id, _, _)| id == &session)
                .map(|(_, account, continuation)| (account, continuation))
                .collect();
            assert_eq!(prepared, expected_prepares, "{scenario}");
            let sends: Vec<Value> = client
                .get(format!("{runtime}/observations"))
                .send()
                .await
                .unwrap()
                .json()
                .await
                .unwrap();
            let submitted: Vec<_> = sends
                .iter()
                .filter(|record| record["label"] == label)
                .map(|record| record["account_id"].as_i64().unwrap())
                .collect();
            let expected_account = switched.then_some(backup.id);
            assert_eq!(submitted, expected_account.as_slice(), "{scenario}");
        }
    }

    /// 验证压缩辅助轮跟随并发主轮的会话绑定，以及重试次数和原期限的限制。
    /// @return 无，失败显示产生差异的场景。
    #[tokio::test]
    #[ignore = "由 tui_selection_admission_failover 启动回环发送器"]
    async fn tui_auxiliary_scheduling_conflict_roundtrip() {
        let client = Client::builder().no_proxy().build().unwrap();
        let runtime = std::env::var("V3_RUNTIME_URL").unwrap();
        for (scenario, expected_status, expected_prepares, expected_sends) in [
            ("绑定竞争", StatusCode::OK, &[1, 2][..], 2),
            ("重试上限", StatusCode::SERVICE_UNAVAILABLE, &[1; 5][..], 0),
            ("准入超时", StatusCode::TOO_MANY_REQUESTS, &[1, 2][..], 1),
        ] {
            let (service, _) = test_gateway_service_with_scheduling(
                Arc::new(MemoryStore::new()),
                "http://127.0.0.1:1".into(),
                "http://127.0.0.1:1".into(),
                true,
            )
            .await;
            let (primary, _) = configure_v2(&service, 1, 10).await;
            let (backup, _) = configure_v2(&service, 2, 20).await;
            let scheduler = service.account_svc.scheduler().unwrap();
            if expected_status == StatusCode::TOO_MANY_REQUESTS {
                service
                    .settings_store
                    .upsert_many(&HashMap::from([(
                        "v3_admission_wait_seconds".into(),
                        "2".into(),
                    )]))
                    .await
                    .unwrap();
                scheduler.reload(&service.settings_store).await.unwrap();
            }
            let token = ApiToken {
                id: 123,
                name: "合成令牌".into(),
                token: "synthetic-secret".into(),
                allowed_accounts: "1,2".into(),
                blocked_accounts: String::new(),
                status: ApiTokenStatus::Active,
                created_at: Utc::now(),
                updated_at: Utc::now(),
            };
            let session = Uuid::new_v4().to_string();
            let key = claude_explicit_key(token.id, &session);
            let make_request = |text: &str| {
                let payload = json!({
                    "model": "claude-sonnet-4-6", "max_tokens": 128, "stream": false,
                    "messages": [{"role": "user", "content": text}]
                });
                Request::builder()
                    .method("POST")
                    .uri("/v1/messages")
                    .header("user-agent", "claude-cli/2.1.293 (external, cli)")
                    .header("content-type", "application/json")
                    .header("x-claude-code-session-id", &session)
                    .body(Body::from(payload.to_string()))
                    .unwrap()
            };
            let auxiliary = service.handle_request(
                make_request("CRITICAL: Respond with TEXT ONLY. Your task is to create a detailed summary of the conversation so far"),
                Some(&token),
            );
            let (response, main_binding) = timeout(TestDuration::from_secs(5), async {
                if expected_status == StatusCode::SERVICE_UNAVAILABLE {
                    // 让隔离数据库的绑定写入持续返回零行，走真实的绑定竞争分支。
                    sqlx::query(
                        "CREATE TRIGGER auxiliary_binding_conflict
                        BEFORE INSERT ON gateway_session_bindings BEGIN SELECT RAISE(IGNORE); END",
                    )
                    .execute(&service.account_svc.tui_database())
                    .await
                    .unwrap();
                    return (auxiliary.await, None);
                }
                // 占住账号 1 的发送队首，等辅助轮准备完成后让主轮先提交绑定。
                let primary_permit = scheduler
                    .begin(token.id, None)
                    .admit(&primary)
                    .await
                    .unwrap();
                let bind_main = async {
                    while !scheduler
                        .snapshot(primary.id)
                        .requests
                        .iter()
                        .any(|request| request.phase == RequestPhase::WaitingSend)
                    {
                        sleep(TestDuration::from_millis(5)).await;
                    }
                    let main_token = ApiToken {
                        allowed_accounts: backup.id.to_string(),
                        ..token.clone()
                    };
                    let response = service
                        .handle_request(make_request("合成主会话"), Some(&main_token))
                        .await;
                    assert_eq!(response.status(), StatusCode::OK);
                    to_bytes(response.into_body(), 8192).await.unwrap();
                    let binding = scheduler
                        .store
                        .binding(&key, Utc::now().timestamp_millis())
                        .await
                        .unwrap()
                        .unwrap();
                    // 超时场景让备用账号占用发送队首，直到辅助轮耗尽原准入期限。
                    let backup_permit = if expected_status == StatusCode::TOO_MANY_REQUESTS {
                        Some(
                            scheduler
                                .begin(token.id, None)
                                .admit(&backup)
                                .await
                                .unwrap(),
                        )
                    } else {
                        None
                    };
                    drop(primary_permit);
                    (binding, backup_permit)
                };
                let (response, (binding, _backup_permit)) = tokio::join!(auxiliary, bind_main);
                (response, Some(binding))
            })
            .await
            .unwrap();
            let status = response.status();
            let body = to_bytes(response.into_body(), 8192).await.unwrap();
            assert_eq!(
                status,
                expected_status,
                "{scenario}: {}",
                String::from_utf8_lossy(&body)
            );
            if status == StatusCode::SERVICE_UNAVAILABLE {
                let error: Value = serde_json::from_slice(&body).unwrap();
                assert_eq!(error["error"]["message"], "会话绑定已更新，请重试");
            }
            if let Some(main_binding) = main_binding {
                let saved = scheduler
                    .store
                    .binding(&key, Utc::now().timestamp_millis())
                    .await
                    .unwrap()
                    .unwrap();
                assert_eq!(saved.account_id, backup.id, "{scenario}");
                assert_eq!(saved.revision, main_binding.revision, "{scenario}");
            }
            let prepared: Vec<(String, i64, bool)> = client
                .get(format!("{runtime}/receipt-prepares"))
                .send()
                .await
                .unwrap()
                .json()
                .await
                .unwrap();
            let auxiliary_session = format!("{COMPACT_SESSION_PREFIX}{session}");
            let prepared_accounts: Vec<_> = prepared
                .into_iter()
                .filter(|(id, _, _)| id == &auxiliary_session)
                .map(|(_, account, _)| account)
                .collect();
            assert_eq!(prepared_accounts, expected_prepares, "{scenario}");
            assert!(
                scheduler.snapshot(primary.id).events.is_empty(),
                "{scenario}"
            );
            assert_eq!(
                scheduler.snapshot(backup.id).events.len(),
                expected_sends,
                "{scenario}"
            );
        }
    }

    /// 覆盖首次 HTTP 响应、同请求重读及原回执归属。@return 无。
    #[tokio::test]
    #[ignore = "由 tests/native_rate_limit_fixture.py --v2-receipt-race 提供回环 sender"]
    async fn tui_completed_receipt_race() {
        assert_eq!(std::env::var("FLOWER_RATE_LIMIT_FIXTURE").unwrap(), "v2");
        let client = Client::builder().no_proxy().build().unwrap();
        let runtime = std::env::var("V3_RUNTIME_URL").unwrap();
        let observations = format!("{runtime}/observations");
        for (scenario, phase, new_text) in [
            ("owner", Some(ReceiptRace::BeforeOwnerLookup), true),
            ("claim", Some(ReceiptRace::BeforeClaim), true),
            ("only-result", Some(ReceiptRace::BeforeClaim), false),
            ("stateless", Some(ReceiptRace::BeforeClaim), false),
            ("occupied", None, true),
            ("active", None, false),
        ] {
            let (service, _) = test_gateway_service_with_scheduling(
                Arc::new(MemoryStore::new()),
                "http://127.0.0.1:1".into(),
                "http://127.0.0.1:1".into(),
                true,
            )
            .await;
            let (mut account, binding) = configure_v2(&service, 1, 10).await;
            if scenario == "active" {
                account.concurrency = 2;
                service
                    .account_svc
                    .update_account_options(&account, &["concurrency"])
                    .await
                    .unwrap();
            }
            let stateless = scenario == "stateless";
            let mut session = Uuid::new_v4().to_string();
            let token = ApiToken {
                id: 123,
                name: "合成令牌".into(),
                token: "synthetic-secret".into(),
                allowed_accounts: account.id.to_string(),
                blocked_accounts: String::new(),
                status: ApiTokenStatus::Active,
                created_at: Utc::now(),
                updated_at: Utc::now(),
            };
            let label = format!("receipt-race-{scenario}-{session}");
            let mut payload = json!({
                "model": "claude-sonnet-4-6", "max_tokens": 128, "stream": false,
                "metadata": {"user_id": json!({"session_id":session}).to_string()},
                "system": [{"type":"text",
                    "text":"x-anthropic-billing-header: cc_version=2.1.293.abc; cc_entrypoint=cli; cch=00000;"}],
                "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
                "messages": [
                    {"role": "user", "content": label},
                    {"role": "assistant", "content": [{"type":"tool_use","id":"tool_race","name":"Read","input":{}}]},
                    {"role": "user", "content": [{"type":"tool_result","tool_use_id":"tool_race","content":"合成工具结果"}]},
                ]
            });
            let pool = service.account_svc.tui_database();
            let group = r#"["tool_race"]"#;
            if stateless {
                let fields = payload.as_object_mut().unwrap();
                fields.remove("metadata");
                fields.remove("system");
                let mut original = payload.clone();
                original["messages"].as_array_mut().unwrap().truncate(1);
                let parent = claim(
                    pool.clone(),
                    account.id,
                    (token.id, None),
                    &original,
                    binding.clone(),
                    false,
                )
                .await
                .unwrap();
                session = parent.stateless_session().unwrap().to_owned();
                parent.mark_submitted();
                let tool_response = Response::new(Body::from(json!({
                    "id":"msg_fixture_tool_race","type":"message","role":"assistant","stop_reason":"tool_use",
                    "content":payload["messages"][1]["content"],
                    "usage":{"input_tokens":2,"output_tokens":1}
                }).to_string()));
                to_bytes(
                    parent
                        .observe_v2_response(tool_response, &[], None)
                        .into_body(),
                    8192,
                )
                .await
                .unwrap();
            } else {
                sqlx::query("INSERT INTO tui_native_turns VALUES('parent',1,$1,$2,$3,$4,$5)")
                    .bind(token.id)
                    .bind(&session)
                    .bind(&binding)
                    .bind(TUI_V2_RECEIPT_VERSION)
                    .bind(group)
                    .execute(&pool)
                    .await
                    .unwrap();
            }
            let finish_parent = if let Some(phase) = phase {
                let parent = claim(
                    pool.clone(),
                    account.id,
                    (token.id, (!stateless).then_some(session.as_str())),
                    &payload,
                    binding,
                    false,
                )
                .await
                .unwrap();
                assert!(parent.owns_continuation());
                parent.mark_submitted();
                Some((phase, parent))
            } else if scenario == "occupied" {
                // 在 B 读取等待记录后，用触发器模拟另一网关在条件写入前领用父轮。
                sqlx::query(
                    "CREATE TRIGGER receipt_race_occupied BEFORE UPDATE OF tools ON tui_native_turns
                     WHEN OLD.id='parent' AND substr(NEW.tools,1,1)='!'
                     BEGIN
                         UPDATE tui_native_turns SET tools=NEW.tools WHERE id=OLD.id;
                         SELECT RAISE(IGNORE);
                     END",
                )
                .execute(&pool)
                .await
                .unwrap();
                None
            } else {
                None
            };
            if new_text {
                payload["messages"][2]["content"]
                    .as_array_mut()
                    .unwrap()
                    .push(json!({"type": "text", "text": "根据这个结果回答下一个问题"}));
            }
            let send = |payload: &Value, session_id: &str| {
                let request = Request::builder()
                    .method("POST")
                    .uri("/v1/messages")
                    .header("content-type", "application/json");
                let request = if stateless {
                    request.header("user-agent", "AI-Hub-Monitor/1.0")
                } else {
                    request
                        .header("user-agent", "claude-cli/2.1.293 (external, cli)")
                        .header("x-claude-code-session-id", session_id)
                        .header("x-claude-code-agent-id", "synthetic-agent")
                }
                .body(Body::from(payload.to_string()))
                .unwrap();
                let service = &service;
                let token = &token;
                async move {
                    let response = service.handle_request(request, Some(token)).await;
                    let status = response.status();
                    let body = to_bytes(response.into_body(), 8192).await.unwrap();
                    (status, serde_json::from_slice::<Value>(&body).unwrap())
                }
            };
            let finished = Arc::new(Notify::new());
            let first = async {
                if let Some((phase, parent)) = finish_parent {
                    RECEIPT_RACE
                        .scope(
                            (phase, RefCell::new(Some(parent)), finished.clone()),
                            send(&payload, &session),
                        )
                        .await
                } else if scenario == "active" {
                    let mut original = payload.clone();
                    original["messages"][2]["content"][0]["content"] = json!("原结果");
                    let (original_reply, (fork_reply, original_retry)) =
                        tokio::join!(send(&original, &session), async {
                            client
                                .get(format!("{runtime}/receipt-started/{label}"))
                                .send()
                                .await
                                .unwrap()
                                .error_for_status()
                                .unwrap();
                            finished.notify_one();
                            tokio::join!(
                                async {
                                    let branch = send(&payload, &session).await;
                                    let held: String = sqlx::query_scalar(
                                        "SELECT tools FROM tui_native_turns WHERE id='parent'",
                                    )
                                    .fetch_one(&pool)
                                    .await
                                    .unwrap();
                                    assert_eq!(held, format!("!{group}"));
                                    client
                                        .post(format!("{runtime}/receipt-release/{label}"))
                                        .send()
                                        .await
                                        .unwrap()
                                        .error_for_status()
                                        .unwrap();
                                    branch
                                },
                                send(&original, &session)
                            )
                        },);
                    assert_eq!(original_reply.0, StatusCode::OK, "{}", original_reply.1);
                    assert_eq!(original_retry.0, StatusCode::OK, "{}", original_retry.1);
                    assert_eq!(original_reply.1["id"], original_retry.1["id"]);
                    fork_reply
                } else {
                    finished.notify_one();
                    send(&payload, &session).await
                }
            };
            // 让相同请求在父轮交接时到达，核对两位读者只触发一次模型投递。
            let (first, second) = timeout(TestDuration::from_secs(10), async {
                tokio::join!(first, async {
                    finished.notified().await;
                    send(&payload, &session).await
                })
            })
            .await
            .unwrap_or_else(|error| panic!("{scenario}: 回执竞争测试超时 {error}"));
            assert_eq!(first.0, StatusCode::OK, "{scenario}: {}", first.1);
            assert_eq!(second.0, StatusCode::OK, "{scenario}: {}", second.1);
            assert_eq!(first.1["id"], second.1["id"], "{scenario}");

            let other_session = Uuid::new_v4().to_string();
            let mut other = payload.clone();
            if stateless {
                other["messages"][0]["content"] = json!("合成的另一个历史");
            } else {
                other["metadata"]["user_id"] =
                    json!(json!({"session_id":other_session}).to_string());
            }
            let (status, body) = send(&other, &other_session).await;
            let expected = if stateless {
                StatusCode::OK
            } else {
                StatusCode::BAD_REQUEST
            };
            assert_eq!(status, expected, "{scenario}: {body}");

            let settled: i64 = sqlx::query_scalar(
                "SELECT COUNT(*) FROM tui_native_turns WHERE principal_id=$1 AND session_id=$2
                 AND account_id=$3 AND substr(tools,22,1)=$4 AND substr(tools,23)=$5",
            )
            .bind(token.id)
            .bind(&session)
            .bind(account.id)
            .bind(if stateless { ":" } else { "E" })
            .bind(format!("{:x}", Sha256::digest(group)))
            .fetch_one(&pool)
            .await
            .unwrap();
            assert_eq!(
                settled,
                i64::from(phase.is_some() || scenario == "active"),
                "{scenario}"
            );
            if scenario == "occupied" {
                let held: String =
                    sqlx::query_scalar("SELECT tools FROM tui_native_turns WHERE id='parent'")
                        .fetch_one(&pool)
                        .await
                        .unwrap();
                assert_eq!(held, format!("!{group}"));
            }
            let all: Vec<Value> = client
                .get(&observations)
                .send()
                .await
                .unwrap()
                .json()
                .await
                .unwrap();
            let sent: Vec<_> = all
                .iter()
                .filter(|record| record["label"] == label)
                .collect();
            assert_eq!(
                sent.len(),
                if scenario == "active" { 2 } else { 1 },
                "{scenario}"
            );
            let record = sent
                .into_iter()
                .find(|record| record["handoff"] == "new")
                .unwrap();
            assert_eq!(record["account_id"], account.id, "{scenario}");
            let sender_session = if stateless {
                format!("{SERVER_SESSION_PREFIX}{session}")
            } else {
                session
            };
            assert_eq!(record["session_id"], sender_session, "{scenario}");
            assert_eq!(record["continuation_only"], false, "{scenario}");
            assert_eq!(record["handoff"], "new", "{scenario}");
            assert_eq!(
                record["last_content"], payload["messages"][2]["content"],
                "{scenario}"
            );
        }
    }

    /// 用真实网关核对无 billing 的分流准入、首次拒绝原因与单次投递。@return 无。
    #[tokio::test]
    #[ignore = "由 tests/native_rate_limit_fixture.py --v2-receipt-race 提供回环 sender"]
    async fn tui_completed_receipt_without_billing() {
        assert_eq!(std::env::var("FLOWER_RATE_LIMIT_FIXTURE").unwrap(), "v2");
        let client = Client::builder().no_proxy().build().unwrap();
        let runtime = std::env::var("V3_RUNTIME_URL").unwrap();
        let sdk = "You are a Claude agent, built on Anthropic's Claude Agent SDK.";
        let group = r#"["tool_native_a","tool_native_b"]"#;
        for (case, version, entry, identity, expected) in [
            (
                "cli",
                "2.1.293",
                "cli",
                CLAUDE_CODE_SYSTEM_PROMPT,
                StatusCode::OK,
            ),
            ("sdk", "2.1.293", "sdk-cli", sdk, StatusCode::OK),
            ("vscode", "2.1.293", "claude-vscode", sdk, StatusCode::OK),
            (
                "spoofed",
                "2.1.293",
                "cli",
                "合成非官方身份",
                StatusCode::OK,
            ),
            (
                "legacy",
                "2.1.280",
                "cli",
                CLAUDE_CODE_SYSTEM_PROMPT,
                StatusCode::OK,
            ),
            ("metadata-missing", "2.1.293", "cli", sdk, StatusCode::OK),
            ("metadata-invalid", "2.1.293", "cli", sdk, StatusCode::OK),
            (
                "session-conflict",
                "2.1.293",
                "cli",
                sdk,
                StatusCode::BAD_REQUEST,
            ),
        ] {
            let (service, _) = test_gateway_service_with_scheduling(
                Arc::new(MemoryStore::new()),
                "http://127.0.0.1:1".into(),
                "http://127.0.0.1:1".into(),
                true,
            )
            .await;
            let (account, binding) = configure_v2(&service, 1, 10).await;
            let pool = service.account_svc.tui_database();
            let session = Uuid::new_v4().to_string();
            let label = format!("receipt-native-{case}-{session}");
            let token = ApiToken {
                id: 123,
                name: "合成令牌".into(),
                token: "synthetic-secret".into(),
                allowed_accounts: account.id.to_string(),
                blocked_accounts: String::new(),
                status: ApiTokenStatus::Active,
                created_at: Utc::now(),
                updated_at: Utc::now(),
            };
            sqlx::query("INSERT INTO tui_native_turns VALUES('parent',1,$1,$2,$3,$4,$5)")
                .bind(token.id)
                .bind(&session)
                .bind(&binding)
                .bind(TUI_V2_RECEIPT_VERSION)
                .bind(group)
                .execute(&pool)
                .await
                .unwrap();
            let mut user = json!({
                "device_id": "A0".repeat(32),
                "session_id": session,
                "account_uuid": if case == "sdk" { Uuid::new_v4().to_string() } else { String::new() },
            });
            if case == "metadata-invalid" {
                user["device_id"] = json!("合成畸形设备 ID");
            }
            let mut payload = json!({
                "model": "claude-sonnet-4-6", "max_tokens": 128, "stream": false,
                "system": [{"type":"text", "text":identity}],
                "tools": [{"name":"Read", "input_schema":{"type":"object"}}],
                "messages": [
                    {"role":"user", "content":label},
                    {"role":"assistant", "content":[
                        {"type":"tool_use", "id":"tool_native_a", "name":"Read", "input":{}},
                        {"type":"tool_use", "id":"tool_native_b", "name":"Read", "input":{}}
                    ]},
                    {"role":"user", "content":[
                        {"type":"tool_result", "tool_use_id":"tool_native_a", "content":"合成结果甲"},
                        {"type":"tool_result", "tool_use_id":"tool_native_b", "content":"合成结果乙"}
                    ]}
                ]
            });
            if case != "metadata-missing" {
                payload["metadata"] = json!({"user_id": user.to_string()});
            }
            if matches!(case, "sdk" | "vscode") {
                payload["system"][0]["cache_control"] = json!({"type":"ephemeral"});
            }
            if case == "vscode" {
                // 这个模板也符合进度查询的形状，原生子代理仍需先走工具回执分支。
                payload["messages"][2]["content"]
                    .as_array_mut()
                    .unwrap()
                    .push(json!({"type":"text", "text":format!("{AGENT_SUMMARY_HEADER}{AGENT_SUMMARY_EXAMPLES}")}));
                assert!(messages_summary(&payload).is_some());
            }
            let header_session = if case == "session-conflict" {
                Uuid::new_v4().to_string()
            } else {
                session.clone()
            };
            let send = || async {
                let mut request = Request::builder()
                    .method("POST")
                    .uri("/v1/messages")
                    .header("content-type", "application/json")
                    .header(
                        "user-agent",
                        format!("claude-cli/{version} (external, {entry})"),
                    )
                    .header("x-claude-code-session-id", &header_session);
                if case == "vscode" {
                    request = request.header("x-claude-code-agent-id", "synthetic-agent");
                }
                let response = service
                    .handle_request(
                        request.body(Body::from(payload.to_string())).unwrap(),
                        Some(&token),
                    )
                    .await;
                let status = response.status();
                assert!(!response.headers().contains_key("x-v3-tui-prepare-detail"));
                let request_id = response.headers()["x-cc2api-request-id"]
                    .to_str()
                    .unwrap()
                    .to_owned();
                let body = to_bytes(response.into_body(), 8192).await.unwrap();
                (
                    status,
                    serde_json::from_slice::<Value>(&body).unwrap(),
                    request_id,
                )
            };
            let parent_tools = || {
                sqlx::query_scalar::<_, String>(
                    "SELECT tools FROM tui_native_turns WHERE id='parent'",
                )
                .fetch_one(&pool)
            };
            let first = if expected == StatusCode::OK {
                let (first, concurrent) = timeout(TestDuration::from_secs(10), async {
                    tokio::join!(send(), async {
                        client
                            .get(format!("{runtime}/receipt-started/{label}"))
                            .send()
                            .await
                            .unwrap()
                            .error_for_status()
                            .unwrap();
                        // 独立分支已经发送，此时原回执应恢复为可认领状态。
                        assert_eq!(parent_tools().await.unwrap(), group, "{case}");
                        let duplicate = send();
                        tokio::pin!(duplicate);
                        assert!(futures_util::poll!(&mut duplicate).is_pending());
                        client
                            .post(format!("{runtime}/receipt-release/{label}"))
                            .send()
                            .await
                            .unwrap()
                            .error_for_status()
                            .unwrap();
                        duplicate.await
                    })
                })
                .await
                .unwrap_or_else(|error| panic!("{case}: 等待分流投递超时 {error}"));
                let repeated = send().await;
                for (status, body, _) in [concurrent, repeated] {
                    assert_eq!(status, expected, "{case}: {body}");
                    assert_eq!(body["id"], first.1["id"], "{case}");
                }
                first
            } else {
                send().await
            };
            assert_eq!(first.0, expected, "{case}: {}", first.1);
            assert_eq!(parent_tools().await.unwrap(), group, "{case}");
            let diagnostics = service.diagnostics_store().unwrap();
            diagnostics.flush().await.unwrap();
            let detail = diagnostics.detail(&first.2).await.unwrap();
            let observed = detail
                .request
                .context
                .unwrap()
                .tui_tool_history_change_detail;
            if expected == StatusCode::OK {
                let expected_detail = (case != "spoofed").then_some("actor_missing");
                assert_eq!(observed.as_deref(), expected_detail, "{case}");
            } else {
                assert!(observed.is_none(), "{case}");
            }

            let prepares: Vec<Value> = client
                .get(format!("{runtime}/receipt-prepares"))
                .send()
                .await
                .unwrap()
                .json()
                .await
                .unwrap();
            let prepares: Vec<_> = prepares
                .iter()
                .filter(|event| event["label"] == label)
                .collect();
            let original: Vec<_> = prepares
                .iter()
                .map(|event| event["continuation_only"].as_bool().unwrap())
                .collect();
            let expected_prepares: &[bool] = if expected == StatusCode::OK {
                &[true, false]
            } else {
                &[]
            };
            assert_eq!(original, expected_prepares, "{case}");
            let submissions: Vec<Value> = client
                .get(format!("{runtime}/observations"))
                .send()
                .await
                .unwrap()
                .json()
                .await
                .unwrap();
            let submissions: Vec<_> = submissions
                .iter()
                .filter(|event| event["label"] == label)
                .collect();
            assert_eq!(
                submissions.len(),
                usize::from(expected == StatusCode::OK),
                "{case}"
            );
            if let [submitted] = submissions.as_slice() {
                assert_eq!(submitted["handoff"], "new", "{case}");
                assert_eq!(
                    submitted["reservation"], prepares[1]["reservation"],
                    "{case}"
                );
                assert_ne!(
                    submitted["reservation"], prepares[0]["reservation"],
                    "{case}"
                );
            }
        }
    }

    /// 核对安装后同一公开会话的多条旧回执、受信准备证明与并发单次提交。@return 无。
    #[tokio::test]
    #[ignore = "由 tests/native_rate_limit_fixture.py --v2-install-interrupted 提供换代后的回环发送器"]
    async fn tui_interrupted_receipt_after_account_install() {
        assert_eq!(std::env::var("FLOWER_RATE_LIMIT_FIXTURE").unwrap(), "v2");
        let client = Client::builder().no_proxy().build().unwrap();
        let runtime = std::env::var("V3_RUNTIME_URL").unwrap();
        let (service, _) = test_gateway_service_with_scheduling(
            Arc::new(MemoryStore::new()),
            "http://127.0.0.1:1".into(),
            "http://127.0.0.1:1".into(),
            true,
        )
        .await;
        let (account, binding) = configure_v2(&service, 1, 10).await;
        let pool = service.account_svc.tui_database();
        let token = ApiToken {
            id: 123,
            name: "合成令牌".into(),
            token: "synthetic-secret".into(),
            allowed_accounts: account.id.to_string(),
            blocked_accounts: String::new(),
            status: ApiTokenStatus::Active,
            created_at: Utc::now(),
            updated_at: Utc::now(),
        };
        client
            .post(format!("{runtime}/binding-update/{}", account.id))
            .json(&json!({"confirmed": true, "system_install": true}))
            .send()
            .await
            .unwrap()
            .error_for_status()
            .unwrap();

        for case in ["unproved", "accepted"] {
            let session = Uuid::new_v4().to_string();
            let label = format!("receipt-install-{case}-{session}");
            let old_tools = [r#"["tool_earlier"]"#, r#"["tool_latest"]"#];
            for tools in old_tools {
                sqlx::query("INSERT INTO tui_native_turns VALUES($1,1,$2,$3,$4,$5,$6)")
                    .bind(Uuid::new_v4().to_string())
                    .bind(token.id)
                    .bind(&session)
                    .bind(&binding)
                    .bind(TUI_V2_RECEIPT_VERSION)
                    .bind(tools)
                    .execute(&pool)
                    .await
                    .unwrap();
            }
            let payload = json!({
                "model":"claude-sonnet-4-6", "max_tokens":128, "stream":false,
                "system":[{"type":"text", "text":CLAUDE_CODE_SYSTEM_PROMPT}],
                "metadata":{"user_id":json!({"device_id":"a".repeat(64), "account_uuid":"", "session_id":session}).to_string()},
                "tools":[{"name":"Read", "input_schema":{"type":"object"}}],
                "messages":[
                    {"role":"user", "content":label},
                    {"role":"assistant", "content":[{"type":"tool_use", "id":"tool_latest", "name":"Read", "input":{"file_path":"test.txt"}}]},
                    {"role":"user", "content":[
                        {"type":"tool_result", "tool_use_id":"tool_latest", "content":"本机已经读取的结果"},
                        {"type":"text", "text":"继续"}
                    ]}
                ]
            });
            let send = || async {
                let request = Request::builder()
                    .method("POST")
                    .uri("/v1/messages")
                    .header("content-type", "application/json")
                    .header("user-agent", "claude-cli/2.1.293 (external, cli)")
                    .header("x-claude-code-session-id", &session)
                    .body(Body::from(payload.to_string()))
                    .unwrap();
                let response = service.handle_request(request, Some(&token)).await;
                assert!(!response.headers().contains_key("x-v3-tui-prepare-detail"));
                let status = response.status();
                let bytes = to_bytes(response.into_body(), 8192).await.unwrap();
                (status, serde_json::from_slice::<Value>(&bytes).unwrap())
            };
            let result = {
                let (result, duplicate) = timeout(TestDuration::from_secs(10), async {
                    tokio::join!(send(), async {
                        client
                            .get(format!("{runtime}/receipt-started/{label}"))
                            .send()
                            .await
                            .unwrap()
                            .error_for_status()
                            .unwrap();
                        let duplicate = send();
                        tokio::pin!(duplicate);
                        assert!(futures_util::poll!(&mut duplicate).is_pending());
                        client
                            .post(format!("{runtime}/receipt-release/{label}"))
                            .send()
                            .await
                            .unwrap()
                            .error_for_status()
                            .unwrap();
                        duplicate.await
                    })
                })
                .await
                .unwrap_or_else(|error| panic!("{case}: 等待独立历史投递超时 {error}"));
                assert_eq!(result, duplicate);
                result
            };
            assert_eq!(result.0, StatusCode::OK, "{case}: {}", result.1);
            let preserved: Vec<String> = sqlx::query_scalar(
                "SELECT tools FROM tui_native_turns WHERE session_id=$1 AND binding=$2 ORDER BY tools",
            ).bind(&session).bind(&binding).fetch_all(&pool).await.unwrap();
            assert_eq!(preserved, old_tools);

            let prepared: Vec<Value> = client
                .get(format!("{runtime}/receipt-prepares"))
                .send()
                .await
                .unwrap()
                .json()
                .await
                .unwrap();
            let prepared: Vec<_> = prepared
                .iter()
                .filter(|entry| entry["label"] == label)
                .collect();
            assert_eq!(prepared.len(), 2);
            assert_eq!(prepared[0]["receipt_generation"], 1);
            assert_eq!(prepared[0]["continuation_only"], true);
            let submissions: Vec<Value> = client
                .get(format!("{runtime}/observations"))
                .send()
                .await
                .unwrap()
                .json()
                .await
                .unwrap();
            let submissions: Vec<_> = submissions
                .iter()
                .filter(|entry| entry["label"] == label)
                .collect();
            assert_eq!(submissions.len(), 1);
            let sent = submissions[0];
            assert!(prepared[1]["receipt_generation"].is_null());
            assert_eq!(sent["reservation"], prepared[1]["reservation"]);
            assert_eq!(sent["continuation_only"], false);
            assert_eq!(sent["session_id"], session);
            assert_eq!(sent["last_content"], payload["messages"][2]["content"]);
        }
    }

    /// 验证启动补偿、环境就绪、原工具轮和无前驱账号的绑定交接。@return 无。
    #[cfg(unix)]
    #[tokio::test]
    #[ignore = "由 tests/native_rate_limit_fixture.py --v2-binding 提供可换代的账号 sender"]
    async fn tui_binding_advances_before_model_requests() {
        assert_eq!(std::env::var("FLOWER_RATE_LIMIT_FIXTURE").unwrap(), "v2");
        let (service, _) = test_gateway_service_with_scheduling(
            Arc::new(MemoryStore::new()),
            "http://127.0.0.1:1".into(),
            "http://127.0.0.1:1".into(),
            true,
        )
        .await;
        let accounts = &service.account_svc;
        let (mut primary, old_binding) = configure_v2(&service, 1, 10).await;
        let (backup, _) = configure_v2(&service, 2, 20).await;
        let (unverified, _) = configure_v2(&service, 3, 30).await;
        primary.tui_system_prompt_policy = TuiSystemPromptPolicy::UserReminder;
        accounts
            .update_account_options(&primary, &["tui_system_prompt_policy"])
            .await
            .unwrap();
        let old_primary = accounts.tui_backend(primary.id).await.unwrap();
        let old_backup = accounts.tui_backend(backup.id).await.unwrap();
        let old_unverified = accounts.tui_backend(unverified.id).await.unwrap();
        let pool = accounts.tui_database();
        sqlx::query("INSERT INTO tui_native_turns VALUES('parent',1,123,'session',$1,$2,$3)")
            .bind(&old_binding)
            .bind(TUI_V2_RECEIPT_VERSION)
            .bind(r#"["tool_prior_round"]"#)
            .execute(&pool)
            .await
            .unwrap();
        let client = Client::builder().no_proxy().build().unwrap();
        let base = std::env::var("V3_RUNTIME_URL").unwrap();
        for (id, confirmed) in [
            (primary.id, true),
            (backup.id, true),
            (unverified.id, false),
        ] {
            client
                .post(format!("{base}/binding-update/{id}"))
                .json(&json!({"confirmed": confirmed}))
                .send()
                .await
                .unwrap()
                .error_for_status()
                .unwrap();
        }
        let wait_binding = |id, revision| async move {
            loop {
                let saved = accounts.tui_backend(id).await.unwrap();
                if saved.revision != revision {
                    assert_eq!(saved.revision, revision + 1);
                    return saved.binding;
                }
                sleep(TestDuration::from_millis(10)).await;
            }
        };
        let set_admission = async |blocked| {
            client
                .post(format!("{base}/admission"))
                .json(&json!({"blocked": blocked}))
                .send()
                .await
                .unwrap()
                .error_for_status()
                .unwrap();
        };
        accounts.start_tui_backend_reconciliation();
        assert_eq!(
            timeout(
                TestDuration::from_secs(3),
                wait_binding(backup.id, old_backup.revision)
            )
            .await
            .expect("启动时账号后台交接超时"),
            tui_account_status(&backup).await.unwrap().0
        );
        assert_eq!(
            accounts.tui_backend(primary.id).await.unwrap().binding,
            old_binding
        );
        let mut view = json!({});
        append_view(accounts, &unverified, &mut view).await.unwrap();
        assert_eq!(view["tui_v2_unavailable_reason"], "binding_unverified");
        assert_eq!(
            accounts.tui_backend(unverified.id).await.unwrap().revision,
            old_unverified.revision
        );

        // 原工具轮退场后仍须等中央开放，开放后的就绪通知无需等待下一次扫描。
        set_admission(true).await;
        sqlx::query("DELETE FROM tui_native_turns WHERE id='parent'")
            .execute(&pool)
            .await
            .unwrap();
        accounts.notify_tui_sender_ready(primary.id);
        assert!(
            timeout(
                TestDuration::from_millis(200),
                wait_binding(primary.id, old_primary.revision)
            )
            .await
            .is_err()
        );
        set_admission(false).await;
        accounts.notify_tui_sender_ready(primary.id);
        accounts.notify_tui_sender_ready(primary.id);
        assert_eq!(
            timeout(
                TestDuration::from_secs(3),
                wait_binding(primary.id, old_primary.revision)
            )
            .await
            .expect("开放接单后账号交接超时"),
            tui_account_status(&primary).await.unwrap().0
        );
        let persisted = accounts.get_account(primary.id).await.unwrap();
        append_view(accounts, &persisted, &mut view).await.unwrap();
        assert_eq!(view["request_backend"], TUI_V2);
        assert_eq!(view["client_system_prompt_policy"], "user_reminder");
        assert_eq!(view["tui_system_prompt_policy_available"], true);
        let observations: Vec<Value> = client
            .get(format!("{base}/observations"))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert!(observations.is_empty());
    }

    /// 验证停接和撞墙都能释放粘性，正式 sender 的实际提交次数与轮次归属可回读。
    /// @return 无，失败显示产生差异的用例名。
    #[tokio::test]
    #[ignore = "由 tests/native_rate_limit_fixture.py --v2 提供独立回环 sender"]
    async fn tui_quota_and_account_failover() {
        assert_eq!(std::env::var("FLOWER_RATE_LIMIT_FIXTURE").unwrap(), "v2");
        let client = Client::builder().no_proxy().build().unwrap();
        let runtime = std::env::var("V3_RUNTIME_URL").unwrap();
        let observations = format!("{runtime}/observations");
        for (scenario, expected_status, expected_accounts, expect_cooldown) in [
            ("quota-5h", 200, &[1, 2][..], true),
            ("quota-7d", 200, &[1, 2][..], true),
            ("exhausted", 429, &[1][..], true),
            ("restricted", 429, &[1][..], true),
            ("unconfirmed", 429, &[1][..], false),
            ("local", 429, &[1][..], false),
            ("prepare-limited", 429, &[][..], false),
            ("closed", 200, &[2][..], false),
            ("both-closed", 503, &[][..], false),
            ("fork-closed", 200, &[2][..], false),
            ("fork-blocked", 503, &[][..], false),
            ("fork-forbidden-owner", 400, &[][..], false),
            ("fork-bad-history", 400, &[][..], false),
            ("fork-sender-dead", 200, &[2][..], false),
            ("fork-sender-alone", 503, &[][..], false),
            ("fork-workspace-missing", 200, &[1][..], false),
            ("fork-no-ledger", 200, &[1][..], false),
            ("fork-no-session", 200, &[1][..], false),
            ("fork-draining", 200, &[2][..], false),
            ("fork-exited", 200, &[1][..], false),
            ("fork-quota", 200, &[1, 2][..], true),
            ("fork-quota-v1", 200, &[1, 2][..], true),
            ("fork-closed-v1", 200, &[2][..], false),
            ("fork-sealed-closed-v1", 200, &[2][..], false),
            ("fork-unknown-v1", 502, &[1, 2][..], false),
            ("fork-unknown", 502, &[1, 2][..], false),
            ("receipt-closed", 200, &[2][..], false),
            ("receipt-pool-protocol", 200, &[1][..], false),
            ("receipt-prepare-unavailable", 503, &[][..], false),
            ("receipt-quota", 429, &[1][..], true),
        ] {
            let (service, store) = test_gateway_service_with_scheduling(
                Arc::new(MemoryStore::new()),
                "http://127.0.0.1:1".into(),
                "http://127.0.0.1:1".into(),
                true,
            )
            .await;
            let (primary, binding) = configure_v2(&service, 1, 10).await;
            let (backup, _) = configure_v2(&service, 2, 20).await;
            let set_sender_offline = |offline| {
                client
                    .post(format!("{runtime}/sender-offline/{}", primary.id))
                    .json(&json!({"offline": offline}))
                    .send()
            };
            let sender_offline = matches!(scenario, "fork-sender-dead" | "fork-sender-alone");
            if sender_offline {
                set_sender_offline(true)
                    .await
                    .unwrap()
                    .error_for_status()
                    .unwrap();
            }
            if scenario.ends_with("-v1") {
                let current = service.account_svc.tui_backend(backup.id).await.unwrap();
                service
                    .account_svc
                    .update_tui_backend(backup.id, &current, "native293", "", "")
                    .await
                    .unwrap();
            }
            let session = Uuid::new_v4().to_string();
            let label = format!("{scenario}-{session}");
            let token = ApiToken {
                id: 123,
                name: "合成令牌".into(),
                token: "synthetic-secret".into(),
                allowed_accounts: if matches!(
                    scenario,
                    "restricted"
                        | "fork-sender-alone"
                        | "receipt-pool-protocol"
                        | "receipt-prepare-unavailable"
                        | "fork-no-session"
                ) {
                    "1".into()
                } else {
                    "1,2".into()
                },
                blocked_accounts: match scenario {
                    "fork-blocked" => "2".into(),
                    "fork-forbidden-owner" => "1".into(),
                    _ => String::new(),
                },
                status: ApiTokenStatus::Active,
                created_at: Utc::now(),
                updated_at: Utc::now(),
            };
            let key = claude_explicit_key(token.id, &session);
            let scheduler = service.account_svc.scheduler().unwrap();
            assert!(
                scheduler
                    .store
                    .claim_binding(primary.id, &key, None)
                    .await
                    .unwrap()
                    .is_some()
            );
            let set_accepting = |id, api_accepting| {
                service.account_svc.work_controls.update(
                    id,
                    AccountWorkUpdate {
                        api_accepting: Some(api_accepting),
                        ..Default::default()
                    },
                )
            };
            if scenario.contains("closed")
                || scenario == "fork-blocked"
                || scenario == "fork-bad-history"
            {
                set_accepting(primary.id, false).await.unwrap();
            }
            if matches!(scenario, "both-closed" | "exhausted") {
                set_accepting(backup.id, false).await.unwrap();
            }
            if scenario == "unconfirmed" {
                store
                    .update_usage(
                        primary.id,
                        &json!({"five_hour": {"utilization": 100,
                            "resets_at": (Utc::now() + Duration::hours(2)).to_rfc3339()}})
                        .to_string(),
                    )
                    .await
                    .unwrap();
            }
            let mut payload = json!({
                "model": "claude-sonnet-4-6", "max_tokens": 128, "stream": false,
                "metadata": {"user_id": json!({"session_id":session}).to_string()},
                "messages": [{"role": "user", "content": label}]
            });
            let pool = service.account_svc.tui_database();
            let sealed = scenario == "fork-sealed-closed-v1";
            let exited = scenario == "fork-exited";
            let group = r#"["tool_quota_case"]"#;
            let parent_tools = if sealed || exited {
                let until = (Utc::now() + Duration::hours(1)).timestamp_millis();
                format!("#{until:020}E{:x}", Sha256::digest(group))
            } else {
                group.into()
            };
            if scenario.starts_with("fork-") || scenario.starts_with("receipt-") {
                if !matches!(scenario, "fork-no-ledger" | "fork-no-session") {
                    sqlx::query("INSERT INTO tui_native_turns VALUES('parent',1,$1,$2,$3,$4,$5)")
                    .bind(token.id)
                    .bind(&session)
                    .bind(&binding)
                    .bind(if exited {
                        "tui-v2:orphan:waiting"
                    } else {
                        TUI_V2_RECEIPT_VERSION
                    })
                    .bind(&parent_tools)
                    .execute(&pool)
                    .await
                    .unwrap();
                }
                payload["tools"] = json!([{"name": "Read", "input_schema": {"type": "object"}}]);
                let mut results = vec![json!({
                    "type": "tool_result",
                    "tool_use_id": if scenario == "fork-bad-history" { "tool_wrong" } else { "tool_quota_case" },
                    "content": "合成工具结果"
                })];
                if scenario.starts_with("fork-") {
                    let text = if sealed {
                        "<system-reminder>合成提醒</system-reminder>"
                    } else {
                        "继续回答一个独立问题"
                    };
                    results.push(json!({"type": "text", "text": text}));
                }
                payload["messages"].as_array_mut().unwrap().extend([
                    json!({"role": "assistant", "content": [{"type": "tool_use", "id": "tool_quota_case", "name": "Read", "input": {}}]}),
                    json!({"role": "user", "content": results}),
                ]);
            }
            if sealed {
                payload["system"] = json!([{"type":"text",
                    "text":"x-anthropic-billing-header: cc_version=2.1.293; cc_entrypoint=cli; cch=00000;"}]);
            }
            if scenario == "fork-no-session" {
                payload.as_object_mut().unwrap().remove("metadata");
            }
            if scenario == "fork-draining" {
                let current = service.account_svc.tui_backend(primary.id).await.unwrap();
                service
                    .account_svc
                    .update_tui_backend(primary.id, &current, TUI_V2, "native293", &binding)
                    .await
                    .unwrap();
            }
            let send = |payload: &Value| {
                let request = Request::builder()
                    .method("POST")
                    .uri("/v1/messages")
                    .header(
                        "user-agent",
                        if sealed
                            || matches!(
                                scenario,
                                "fork-no-ledger" | "fork-no-session" | "fork-draining"
                            )
                        {
                            "claude-cli/2.1.293 (external, cli)"
                        } else {
                            "AI-Hub-Monitor/1.0"
                        },
                    )
                    .header("content-type", "application/json");
                let request = if scenario == "fork-no-session" {
                    request
                } else {
                    request.header("x-claude-code-session-id", &session)
                }
                    .body(Body::from(payload.to_string()))
                    .unwrap();
                service.handle_request(request, Some(&token))
            };
            let response = if matches!(
                scenario,
                "fork-closed" | "fork-closed-v1" | "fork-sender-dead"
            ) {
                let (first, second) = tokio::join!(send(&payload), send(&payload));
                assert_eq!(second.status().as_u16(), expected_status, "{scenario}");
                to_bytes(second.into_body(), 8192).await.unwrap();
                first
            } else {
                send(&payload).await
            };
            let status = response.status().as_u16();
            let root_id = response.headers()["x-cc2api-request-id"]
                .to_str()
                .unwrap()
                .to_owned();
            let body = to_bytes(response.into_body(), 8192).await.unwrap();
            if status != expected_status {
                let diag = service.diagnostics_store().unwrap();
                diag.flush().await.unwrap();
                let observed = diag.detail(&root_id).await.unwrap();
                panic!(
                    "{scenario}: {status} != {expected_status}, {}\n{}",
                    String::from_utf8_lossy(&body),
                    serde_json::to_string(&observed).unwrap()
                );
            }
            if matches!(scenario, "exhausted" | "restricted" | "receipt-quota") {
                let error: Value = serde_json::from_slice(&body).unwrap();
                assert_eq!(error["error"]["message"], "合成模型 429");
            }
            if scenario.starts_with("fork-unknown") {
                let sealed: i64 = sqlx::query_scalar(
                    "SELECT COUNT(*) FROM tui_native_turns WHERE principal_id=$1 AND session_id=$2
                     AND version='tui-v2:orphan:delivery_unknown'",
                )
                .bind(token.id)
                .bind(&session)
                .fetch_one(&pool)
                .await
                .unwrap();
                assert_eq!(sealed, 1, "{scenario}");
                let all: Vec<Value> = client
                    .get(&observations)
                    .send()
                    .await
                    .unwrap()
                    .json()
                    .await
                    .unwrap();
                assert_eq!(
                    all.iter().filter(|record| record["label"] == label).count(),
                    1,
                    "{scenario}"
                );
                set_accepting(primary.id, false).await.unwrap();
                let (second, duplicate) = tokio::join!(send(&payload), send(&payload));
                assert_eq!(second.status(), StatusCode::OK, "{scenario}");
                assert_eq!(duplicate.status(), StatusCode::OK, "{scenario}");
                let result = to_bytes(second.into_body(), 8192).await.unwrap();
                let shared = to_bytes(duplicate.into_body(), 8192).await.unwrap();
                assert_eq!(result, shared, "{scenario}");
            }
            if sender_offline {
                set_sender_offline(false)
                    .await
                    .unwrap()
                    .error_for_status()
                    .unwrap();
            }
            let all: Vec<Value> = client
                .get(&observations)
                .send()
                .await
                .unwrap()
                .json()
                .await
                .unwrap();
            let sent: Vec<_> = all
                .iter()
                .filter(|record| record["label"] == label)
                .collect();
            let account_ids: Vec<i64> = sent
                .iter()
                .map(|record| record["account_id"].as_i64().unwrap())
                .collect();
            assert_eq!(account_ids, expected_accounts, "{scenario}");
            if scenario == "receipt-pool-protocol" {
                assert_eq!(sent[0]["handoff"], "new");
            }
            if let [first, second] = sent.as_slice() {
                assert_ne!(
                    &first["reservation"],
                    second.get("reservation").unwrap_or(&second["id"]),
                    "{scenario}"
                );
            }
            let current = store.get_by_id(primary.id).await.unwrap();
            assert_eq!(
                current.rate_limit_reset_at.is_some(),
                expect_cooldown,
                "{scenario}"
            );
            if let Some(reset) = current.rate_limit_reset_at {
                assert_eq!(
                    Some(reset.timestamp()),
                    sent[0]["reset"].as_i64(),
                    "{scenario}"
                );
            }
            for account in [&primary, &backup] {
                assert_eq!(
                    service
                        .account_svc
                        .get_account_capacity_info(account)
                        .await
                        .current_concurrency_units,
                    0,
                    "{scenario}",
                );
            }
            if expected_accounts.last() == Some(&2) {
                let bound = scheduler.lookup_binding(Some(&key)).await.unwrap().unwrap();
                assert_eq!(bound.account_id, backup.id, "{scenario}");
            }
            if scenario.starts_with("fork-")
                && !matches!(scenario, "fork-no-ledger" | "fork-no-session")
                || matches!(
                    scenario,
                    "receipt-closed" | "receipt-pool-protocol" | "receipt-prepare-unavailable"
                )
            {
                let parent: String =
                    sqlx::query_scalar("SELECT tools FROM tui_native_turns WHERE id='parent'")
                        .fetch_one(&pool)
                        .await
                        .unwrap();
                assert_eq!(parent, parent_tools, "{scenario}");
            }
            if scenario.starts_with("quota-") || scenario == "both-closed" {
                let diagnostics = service.diagnostics_store().unwrap();
                diagnostics.flush().await.unwrap();
                let result = diagnostics.detail(&root_id).await.unwrap();
                assert_eq!(
                    result.request.attempt_count as usize,
                    sent.len(),
                    "{scenario}"
                );
                if scenario.starts_with("quota-") {
                    assert_eq!(result.attempts[0].status_code, Some(429));
                    assert_eq!(
                        result.attempts[1].retry_reason.as_deref(),
                        Some("account_rate_limit")
                    );
                    assert!(
                        !store
                            .list_schedulable()
                            .await
                            .unwrap()
                            .iter()
                            .any(|a| a.id == primary.id)
                    );
                    store
                        .set_rate_limit(primary.id, Utc::now() - Duration::seconds(1))
                        .await
                        .unwrap();
                    assert!(
                        store
                            .list_schedulable()
                            .await
                            .unwrap()
                            .iter()
                            .any(|a| a.id == primary.id)
                    );
                }
            }
        }
    }
}
