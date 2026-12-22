"""验证 CC V2 升级 Claude Code 2.1.354（无 BUN_OPTIONS preload）的完整行为与边界。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Condition, Event, Thread
from time import time_ns
from types import MethodType, SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import tui_direct
from tui_direct import DirectModel, DirectRejected, MODEL_PATHS, _normalize_turn_usage
from tui_message_json import MessageJSON
from tui_messages import ModelResponseError, WireStep, encode, wire_events
import tui_sender_launch as launch
from tui_session import SessionDriver, _Actor
import tui_source
from tui_reconnect import ReceiptCheckpoints
from tui_websearch import WebSearch, search_events


def _otlp_log_payload(event_name: str, attrs: dict) -> dict:
    encoded = [{"key": "event.name", "value": {"stringValue": event_name}}]
    for key, val in attrs.items():
        if isinstance(val, bool):
            encoded.append({"key": key, "value": {"boolValue": val}})
        elif isinstance(val, int):
            encoded.append({"key": key, "value": {"intValue": val}})
        elif isinstance(val, str):
            encoded.append({"key": key, "value": {"stringValue": val}})
    return {"resourceLogs": [{"scopeLogs": [{"logRecords": [{"attributes": encoded}]}]}]}


class Direct354LaunchTests(TestCase):
    """核对 2.1.354 启动器环境变量、三版本安装解析与动态能力门控。"""

    def _make_install(self, root: Path, version: str, body: bytes) -> str:
        install = root / "cli" / version
        program = install / "node_modules/.bin/claude"
        program.parent.mkdir(parents=True, exist_ok=True)
        program.write_bytes(body)
        program.chmod(0o755)
        (install / ".ready").touch()
        digest = sha256(body).hexdigest()
        receipt = install / ".v3-cli-install.json"
        receipt.write_text(json.dumps({
            "schema": 1, "protocol": 2, "version": version, "program_sha256": digest,
        }))
        receipt.chmod(0o644)
        return digest

    def test_launch_session_skips_bun_preload_and_enables_local_otlp_for_354(self):
        """2.1.354 不注入 BUN_OPTIONS，启用回环 OTLP 日志；293/321 继续保留 BUN_OPTIONS。"""
        binding = {"account_id": 42, "environment_id": "a" * 32, "generation": 3}
        command = {"workspace": {"native_session_id": "e9067436-4d42-4582-bd00-e864bfc29d66"}}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "sender.json"
            hook_sha = launch._current_direct_hook_sha256()
            policy = {
                "account_id": 42, "environment_id": "a" * 32,
                "managed_order": True, "direct_hook_sha256": hook_sha,
            }
            config.write_text(json.dumps({
                "binding": binding, "allowed_origin": launch.ACCOUNT_ORIGIN,
                "tui_managed_policy": policy, "tui_direct": True,
            }))
            with (patch.object(launch, "STORAGE", root / "native"),
                  patch.dict(os.environ, {
                      "V3_TUI_MANAGED_POLICY": "1", "V3_TUI_MANAGED_OAUTH": "1",
                      "V3_TUI_DIRECT": "1", "V3_SENDER_CONFIG": str(config),
                  }),
                  patch.object(launch, "launch_workspace_cli") as workspace,
                  patch.object(launch, "_open_program", side_effect=lambda version=None: nullcontext((None, 9))),
                  patch.object(launch, "_loopback_channel", side_effect=lambda port: nullcontext(
                      (["--oauth-loopback", str(port), "8"], (8,))))):
                home, mod = launch.session_paths(command)
                base_opts = {
                    "arguments": [], "config_dir": home / ".claude", "environment": {},
                    "resume": False, "terminal_fd": 7, "mod_dir": mod,
                    "model_endpoint": ("http://127.0.0.1:8476/model/current", ""),
                }
                # 2.1.354：无 BUN_OPTIONS，启用本地回环 OTLP 日志出口。
                launch.launch_session({**binding, "cli_version": "2.1.354"}, command,
                                      oauth_file=True, otlp_bearer="tok_354_abc", **base_opts)
                env_354 = workspace.call_args.kwargs["environment"]
                self.assertNotIn("BUN_OPTIONS", env_354)
                self.assertEqual(env_354["CLAUDE_CODE_ENABLE_TELEMETRY"], "1")
                self.assertEqual(env_354["OTEL_LOGS_EXPORTER"], "otlp")
                self.assertEqual(env_354["OTEL_METRICS_EXPORTER"], "none")
                self.assertEqual(env_354["OTEL_EXPORTER_OTLP_PROTOCOL"], "http/json")
                self.assertEqual(env_354["OTEL_EXPORTER_OTLP_ENDPOINT"], "http://127.0.0.1:8476")
                self.assertEqual(env_354["OTEL_EXPORTER_OTLP_HEADERS"], "Authorization=Bearer tok_354_abc")
                self.assertEqual(env_354["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1")

                # 2.1.321 与 2.1.293：保持 BUN_OPTIONS，不启用遥测出口。
                for ver in ("2.1.293", "2.1.321"):
                    launch.launch_session({**binding, "cli_version": ver}, command, oauth_file=True, **base_opts)
                    env_old = workspace.call_args.kwargs["environment"]
                    self.assertIn("BUN_OPTIONS", env_old)
                    self.assertNotIn("CLAUDE_CODE_ENABLE_TELEMETRY", env_old)

    def test_supported_cli_versions_gates_354_on_current_hook_and_host_catalog(self):
        """旧管理员 engine.js 摘要或旧宿主镜像不得宣告 2.1.354。"""
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self._make_install(root, "2.1.293", b"#!/bin/sh\necho 293\n")
            self._make_install(root, "2.1.321", b"#!/bin/sh\necho 321\n")
            self._make_install(root, "2.1.354", b"#!/bin/sh\necho 354\n")
            binding = {"account_id": 1, "environment_id": "b" * 32, "generation": 1}
            config = root / "sender.json"
            old_hook = "23dd5b6f87a69fe8786a0e7e140bae35288dd0d733e9679fe33bec27f3f96280"
            new_hook = launch._current_direct_hook_sha256()

            with (patch.object(launch, "INSTALL", root / "cli/2.1.293"),
                  patch.object(launch, "_verified_program", None),
                  patch.dict(os.environ, {
                      "V3_TUI_DIRECT": "1", "V3_TUI_MANAGED_POLICY": "1",
                      "V3_SENDER_CONFIG": str(config),
                  })):
                # 旧管理员手工策略（非 release_bundle）：允许 293/321，但禁止宣告 354。
                config.write_text(json.dumps({
                    "binding": binding, "tui_direct": True,
                    "tui_managed_policy": {
                        "account_id": 1, "environment_id": "b" * 32,
                        "managed_order": True, "direct_hook_sha256": old_hook,
                    },
                }))
                self.assertEqual(launch.supported_cli_versions(), ("2.1.293", "2.1.321"))

                # 新托管 engine.js 策略：三版本全部就绪，且连续两次探测命中按版本 inode 缓存不再重复计算 SHA256。
                config.write_text(json.dumps({
                    "binding": binding, "tui_direct": True,
                    "tui_managed_policy": {
                        "account_id": 1, "environment_id": "b" * 32,
                        "managed_order": True, "direct_hook_sha256": new_hook,
                        "release_bundle": "current",
                    },
                }))
                with (patch.object(launch, "_verified_program", None),
                      patch.object(launch, "file_digest", wraps=launch.file_digest) as digest_mock):
                    self.assertEqual(launch.supported_cli_versions(), ("2.1.293", "2.1.321", "2.1.354"))
                    self.assertEqual(digest_mock.call_count, 3)
                    self.assertEqual(launch.supported_cli_versions(), ("2.1.293", "2.1.321", "2.1.354"))
                    self.assertEqual(digest_mock.call_count, 3)

                # 旧宿主缺少 DIRECT_CLI_VERSIONS（仅暴露 2.1.321）：不得宣告 2.1.354。
                legacy_host = SimpleNamespace(DIRECT_CLI_VERSION="2.1.321", DIRECT_CLI_SHA256="0" * 64)
                with (patch.object(launch, "tui_direct_version", legacy_host),
                      patch.object(launch, "DIRECT_CLI_VERSION", "2.1.321"),
                      patch.object(launch, "DIRECT_CLI_SHA256", "0" * 64)):
                    self.assertEqual(launch.supported_cli_versions(), ("2.1.293", "2.1.321"))


class Direct354BehaviorTests(TestCase):
    """核对 2.1.354 无 preload 下的启动隧道屏障、400/签名修复、OTLP、空思考分片与断流恢复。"""

    def setUp(self):
        future = time_ns() // 1_000_000 + 90_000
        self.events = []
        self.claim = SimpleNamespace(
            account_token="tok-354", expires_at=future, kind="new", stream=True,
            direct_options={}, quota_headers={}, opening_usage_placeholder=False,
            reservation={
                "account_id": 12, "environment_id": "a" * 32, "generation": 2,
                "reservation_id": "res-354", "deadline_unix_ms": future,
            },
        )
        self.step = WireStep([])
        self.step.native = ("turn-354", 1)
        self.step.native_model = "claude-sonnet-4-6"
        self.launcher = SimpleNamespace(
            direct_proxy=Mock(return_value="socks5h://192.0.2.8:1090"),
        )
        self.launcher.startup_proxy = Mock(
            side_effect=lambda reservation: (self.launcher.direct_proxy(reservation), lambda: True)
        )
        process = SimpleNamespace(pid=354, poll=Mock(return_value=None))
        self.actor = SimpleNamespace(
            cli_version="2.1.354",
            claim=self.claim, step=self.step, oauth_file=True,
            dead=Event(), startup_complete=Event(),
            changed=Condition(),
            driver=SimpleNamespace(lock=Condition(), launcher=self.launcher),
            agent_offer=None, cold_history=None, web_search=None,
            process=process,
            _main_request=Mock(return_value=True),
            _advance_tool_receipts=Mock(),
            room_lease=Mock(),
            _publish=self._publish,
            _observe=lambda step, frame: step.observe(frame),
            abort=Mock(),
        )
        self.actor._claim_model_step = MethodType(_Actor._claim_model_step, self.actor)
        self.direct = DirectModel(self.actor)
        self.direct.started.set()

    def _publish(self, batch):
        self.events.extend(batch)

    def _connect_http(self, path="api.anthropic.com:443"):
        return SimpleNamespace(
            path=path, headers={}, close_connection=False,
            send_error=Mock(), send_response_only=Mock(), end_headers=Mock(),
            client_address=("127.0.0.1", 51234),
            server=SimpleNamespace(server_port=8476),
        )

    def test_startup_connect_window_and_completion_barrier(self):
        """启动前已建 WireStep 时放行无鉴权 CONNECT，完成屏障等待保活隧道退出后再关窗。"""
        # 复现 _Actor.events() 真实顺序：拉起 CLI 前已存在未认领的 WireStep。
        self.actor.step = WireStep([])
        self.assertIsNone(self.actor.step.native)
        self.assertFalse(self.actor.step.claimed)

        relay_entered = Event()
        relay_cancelled = Event()

        async def blocking_relay(_http, _proxy):
            relay_entered.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                relay_cancelled.set()
                raise

        http = self._connect_http()
        # 模拟代理配置首次读取即过时，验证 current_config() 复核循环生效。
        stale_checks = iter([False, True])
        self.launcher.startup_proxy = Mock(
            side_effect=lambda _: ("socks5h://192.0.2.8:1090", lambda: next(stale_checks))
        )
        with (patch("tui_direct._cli_peer", return_value=True),
              patch("tui_direct._relay", side_effect=blocking_relay)):
            t = Thread(target=self.direct.connect, args=(http,), daemon=True)
            t.start()
            self.assertTrue(relay_entered.wait(2))
            self.assertEqual(self.launcher.startup_proxy.call_count, 2)
            self.assertEqual(len(self.direct.startup_tasks), 1)
            # 关窗完成屏障必须取消保活隧道并等其清空。
            self.direct.close_startup_tunnels(timeout=2.0)
            t.join(timeout=2.0)
            self.assertTrue(relay_cancelled.is_set())
            self.assertEqual(len(self.direct.startup_tasks), 0)
            self.assertTrue(self.direct.startup_closing)

            # 关窗后未许可的 CONNECT 必须 403 拒绝。
            late = self._connect_http()
            self.direct.connect(late)
            late.send_error.assert_called_once_with(403)

    def test_trailing_slash_model_urls_accepted_and_subpaths_rejected(self):
        """/v1/messages/ 与 /v1/messages/?beta=true 放行，非模型子路径仍严格拒绝。"""
        self.actor.startup_complete.set()
        for url in MODEL_PATHS:
            self.step = self.actor.step = WireStep([])
            self.step.native = ("turn-url", 1)
            self.step.native_model = "claude-sonnet-4-6"
            reply = self.direct.permit({"url": url, "body": '{"stream":true}'})
            self.assertIn("ticket", reply)
        for bad in (
            "https://api.anthropic.com/v1/messages/count_tokens",
            "https://api.anthropic.com/v1/messages/batches",
            "https://api.anthropic.com/v1/messages/evaluate_safeguards",
        ):
            with self.assertRaises(DirectRejected):
                self.direct.permit({"url": bad, "body": '{"stream":true}'})

    def test_deferred_400_signature_repair_and_otlp_prompt_too_long(self):
        """完整 thinking 签名 400 触发锁外修复与 5 字段原子重试；Prompt is too long 经 OTLP 精准脱敏。"""
        self.actor.startup_complete.set()
        repaired_body = encode({"model": "claude-sonnet-4-6", "stream": True, "messages": [{"role": "user", "content": "ok"}]})
        exchange = Mock(return_value=(repaired_body, "repair-attempt-1"))
        self.claim.signature_exchange = exchange

        body_with_thinking = json.dumps({
            "model": "claude-sonnet-4-6", "stream": True,
            "messages": [{"role": "assistant", "content": [{"type": "thinking", "thinking": "t", "signature": "bad"}]}],
        })
        reply = self.direct.permit({"url": MODEL_PATHS[0], "body": body_with_thinking})
        self.direct.response({
            "ticket": reply["ticket"], "status": 400, "streaming": False,
            "requestId": "req_01SIG354", "quotaHeaders": [],
        })
        self.actor.abort.assert_not_called()
        self.assertIsNotNone(self.direct.pending_error)

        # /end 携带完整未截断签名错，锁外交换后返回 repair=True 且原子维护 5 项重试字段。
        res = self.direct.resolve_pending_error({
            "turn": "turn-354", "step": 1,
            "errorText": "API Error: 400 messages.0.content.0: Invalid `signature` in `thinking` block",
            "errorTextTruncated": False,
        })
        self.assertEqual(res, {"repair": True})
        self.assertEqual(self.direct.retry_attempt, "repair-attempt-1")
        self.assertIsNotNone(self.direct.original_rejection)
        self.assertEqual(self.direct.retry_history, [{"role": "user", "content": "ok"}])
        self.assertIsNone(self.direct.request_id)
        self.assertIsNone(self.direct.pending_error)

        # 二次 permit 使用修复后历史放行。
        retry_reply = self.direct.permit({"url": MODEL_PATHS[0], "body": repaired_body.decode()})
        self.assertIn("ticket", retry_reply)

        # 显式截断负例（errorTextTruncated=True）：即使含完整关键词也绝不触发 signature_exchange。
        exchange.reset_mock()
        self.actor.abort.reset_mock()
        self.step = self.actor.step = WireStep([])
        self.step.native = ("turn-trunc", 1)
        self.step.native_model = "claude-sonnet-4-6"
        r_trunc = self.direct.permit({"url": MODEL_PATHS[0], "body": body_with_thinking})
        self.direct.response({
            "ticket": r_trunc["ticket"], "status": 400, "streaming": False,
            "requestId": "req_01TRUNC354", "quotaHeaders": [],
        })
        with self.assertRaises(DirectRejected):
            self.direct.resolve_pending_error({
                "turn": "turn-trunc", "step": 1,
                "errorText": "API Error: 400 messages.0.content.0: Invalid `signature` in `thinking` block",
                "errorTextTruncated": True,
            })
        exchange.assert_not_called()
        (trunc_err,) = self.actor.abort.call_args.args
        self.assertEqual(trunc_err.status, 400)

        # Prompt is too long 经异步 OTLP 精准归类 context_length，零原文泄露。
        self.actor.abort.reset_mock()
        self.step = self.actor.step = WireStep([])
        self.step.native = ("turn-ptl", 1)
        self.step.native_model = "claude-sonnet-4-6"
        r2 = self.direct.permit({"url": MODEL_PATHS[0], "body": '{"model":"claude-sonnet-4-6","stream":true}'})
        self.direct.response({
            "ticket": r2["ticket"], "status": 400, "streaming": False,
            "requestId": "req_01PTL354", "quotaHeaders": [],
        })

        def deliver_otlp():
            self.direct.observe_otlp_logs(_otlp_log_payload("api_error", {
                "request_id": "req_01PTL354", "status_code": 400, "attempt": 1,
                "error": "prompt is too long: 210000 tokens > 200000 maximum",
            }))

        Thread(target=deliver_otlp, daemon=True).start()
        with self.assertRaises(DirectRejected):
            self.direct.resolve_pending_error({"turn": "turn-ptl", "step": 1})
        (err,) = self.actor.abort.call_args.args
        self.assertIsInstance(err, ModelResponseError)
        self.assertEqual(err.status, 400)
        parsed = json.loads(err.body)
        self.assertEqual(parsed["error"]["type"], "invalid_request_error")
        self.assertIn("上下文长度", parsed["error"]["message"])
        # 绝不回显原始自由文本中的数字细节。
        self.assertNotIn("210000", parsed["error"]["message"])

    def test_signature_exchange_window_preserves_first_400_and_403_preserves_policy_evidence(self):
        """锁外签名交换期间并发失败或凭据过期保留首个 400；403 cyber_policy 产生策略封禁证据。"""
        self.actor.startup_complete.set()
        repaired_body = encode({"model": "claude-sonnet-4-6", "stream": True, "messages": [{"role": "user", "content": "ok"}]})
        body_with_thinking = json.dumps({
            "model": "claude-sonnet-4-6", "stream": True,
            "messages": [{"role": "assistant", "content": [{"type": "thinking", "thinking": "t", "signature": "bad"}]}],
        })

        # 场景 A：锁外交换阻塞期间凭据刚好过期 -> 必须交回首个 400（不退化为 502）。
        entered = Event()
        release = Event()

        def blocking_exchange(_orig, _rej):
            entered.set()
            release.wait(2)
            # 模拟交换返回时冻结凭据刚好过期。
            self.claim.expires_at = time_ns() // 1_000_000 - 1000
            return repaired_body, "repair-expired-1"

        self.claim.signature_exchange = blocking_exchange
        r1 = self.direct.permit({"url": MODEL_PATHS[0], "body": body_with_thinking})
        self.direct.response({
            "ticket": r1["ticket"], "status": 400, "streaming": False,
            "requestId": "req_01EXPIRE", "quotaHeaders": [],
        })
        err_holder = []

        def run_resolve():
            try:
                self.direct.resolve_pending_error({
                    "turn": "turn-354", "step": 1,
                    "errorText": "API Error: 400 messages.0.content.0: Invalid `signature` in `thinking` block",
                    "errorTextTruncated": False,
                })
            except DirectRejected as exc:
                err_holder.append(exc)

        worker = Thread(target=run_resolve, daemon=True)
        worker.start()
        self.assertTrue(entered.wait(2))
        # 锁外交换期间 original_rejection 已经就位，若此时进程意外退出也可消费到首个 400。
        self.assertIsNotNone(self.direct.original_rejection)
        self.assertEqual(self.direct.original_rejection.status, 400)
        release.set()
        worker.join(timeout=2)
        self.assertEqual(len(err_holder), 1)
        (aborted_err,) = self.actor.abort.call_args.args
        self.assertIsInstance(aborted_err, ModelResponseError)
        self.assertEqual(aborted_err.status, 400)

        # 场景 A2：绑定真实 _Actor.abort，在阻塞交换期间触发并发进程终止，断言保留首个 400 且迟到交换结果无法开放重试。
        self.claim.expires_at = time_ns() // 1_000_000 + 60_000
        self.step = self.actor.step = WireStep([])
        self.step.native = ("turn-race", 1)
        self.step.native_model = "claude-sonnet-4-6"
        self.actor.failure = None
        self.actor.dead = Event()
        self.actor.stream_timed_out = False
        self.actor.control_path = None
        self.actor.reservation = self.claim.reservation
        self.actor.direct = self.direct
        self.actor._publish_control = lambda: None
        self.actor.abort = MethodType(_Actor.abort, self.actor)
        entered2, release2 = Event(), Event()

        def blocking_exchange_race(_orig, _rej):
            entered2.set()
            release2.wait(2)
            return repaired_body, "repair-late-2"

        self.claim.signature_exchange = blocking_exchange_race
        r_race = self.direct.permit({"url": MODEL_PATHS[0], "body": body_with_thinking})
        self.direct.response({
            "ticket": r_race["ticket"], "status": 400, "streaming": False,
            "requestId": "req_01RACE", "quotaHeaders": [],
        })
        race_errs = []

        def run_race():
            try:
                self.direct.resolve_pending_error({
                    "turn": "turn-race", "step": 1,
                    "errorText": "API Error: 400 messages.0.content.0: Invalid `signature` in `thinking` block",
                    "errorTextTruncated": False,
                })
            except DirectRejected as exc:
                race_errs.append(exc)

        race_thread = Thread(target=run_race, daemon=True)
        race_thread.start()
        self.assertTrue(entered2.wait(2))
        # 交换仍阻塞时并发进程退出 -> 真实 _Actor.abort 必须消费已登记的首个 400，而非生成 502。
        self.actor.abort(RuntimeError("进程并发退出"), stage="process_exit")
        self.assertIsInstance(self.actor.failure, ModelResponseError)
        self.assertEqual(self.actor.failure.status, 400)
        self.assertIsNone(self.direct.original_rejection)
        release2.set()
        race_thread.join(timeout=2)
        self.assertEqual(len(race_errs), 1)
        self.assertIsNone(self.direct.retry_history)
        self.assertIsNone(self.direct.retry_attempt)
        with self.assertRaises(DirectRejected):
            self.direct.permit({"url": MODEL_PATHS[0], "body": repaired_body.decode()})

        # 恢复 mock abort 以测试 403 策略拒绝。
        self.actor.dead = Event()
        self.actor.abort = Mock()

        # 场景 B：403 cyber_policy 走无 preload 延迟交接，产出策略封禁证据且绝不触发签名修复。
        self.claim.expires_at = time_ns() // 1_000_000 + 60_000
        sig_mock = Mock()
        self.claim.signature_exchange = sig_mock
        self.actor.abort.reset_mock()
        self.step = self.actor.step = WireStep([])
        self.step.native = ("turn-403", 1)
        self.step.native_model = "claude-sonnet-4-6"
        r403 = self.direct.permit({"url": MODEL_PATHS[0], "body": body_with_thinking})
        self.direct.response({
            "ticket": r403["ticket"], "status": 403, "streaming": False,
            "requestId": "req_01CYB403", "quotaHeaders": [],
        })
        self.actor.abort.assert_not_called()
        with self.assertRaises(DirectRejected):
            self.direct.resolve_pending_error({
                "turn": "turn-403", "step": 1,
                "errorText": "API Error: 403 Request blocked by cyber_policy safeguard",
                "errorTextTruncated": False,
            })
        sig_mock.assert_not_called()
        (err403,) = self.actor.abort.call_args.args
        self.assertEqual(err403.status, 403)
        priv403 = json.loads(err403.private_body)
        self.assertEqual(priv403["error"].get("code"), "cyber_policy")

    def test_non_streaming_354_keeps_real_usage_without_placeholder(self):
        """普通非流式 2.1.354 响应不得置位 opening_usage_placeholder，须完整交付真实 6 项用量。"""
        self.actor.startup_complete.set()
        self.claim.stream = False
        reply = self.direct.permit({"url": MODEL_PATHS[0], "body": '{"stream":true}'})
        self.direct.response({
            "ticket": reply["ticket"], "status": 200, "streaming": True,
            "requestId": "req_01JSON354", "quotaHeaders": [],
        })
        self.assertFalse(self.claim.opening_usage_placeholder)
        self.direct.observe({"turn": "turn-354", "step": 1, "chunk": {"kind": "text", "index": 0, "text": "hello json"}})
        flat_usage = {
            "input_tokens": 210, "output_tokens": 45,
            "cache_creation_input_tokens": 30, "cache_read_input_tokens": 90,
            "ephemeral_5m_input_tokens": 10, "ephemeral_1h_input_tokens": 20,
        }
        self.direct.observe({"turn": "turn-354", "step": 1, "chunk": {
            "kind": "stop", "stopReason": "end_turn", "usage": flat_usage,
        }})
        self.direct.close_response({
            "turn": "turn-354", "step": 1, "reason": "end_turn",
            "answer": "hello json", "usage": flat_usage, "serverTools": 0,
        })
        self.assertFalse(self.claim.opening_usage_placeholder)
        head = tui_source._model_head(SimpleNamespace(
            cli_version="2.1.354", body_source="interactive_cli", session_origin="fresh",
            opening_usage_placeholder=self.claim.opening_usage_placeholder,
        ), 200, "application/json")
        self.assertNotIn("opening_usage_placeholder", head)
        agg = MessageJSON(1024 * 1024)
        for frame in self.events + self.step.final:
            for _, ev in wire_events(BytesIO(frame)):
                if ev is not None:
                    agg.add(ev)
        doc = json.loads(agg.finish())
        self.assertEqual(doc["usage"]["input_tokens"], 210)
        self.assertEqual(doc["usage"]["output_tokens"], 45)
        self.assertEqual(doc["usage"]["cache_creation"], {
            "ephemeral_5m_input_tokens": 10, "ephemeral_1h_input_tokens": 20,
        })

    def test_opening_placeholder_empty_thinking_delta_5m1h_and_empty_context_otlp(self):
        """验证首包占位前置、空 thinking 分片保活、5m/1h 规范化及 OTLP 零块上下文超限 200 交付。"""
        self.actor.startup_complete.set()
        reply = self.direct.permit({"url": MODEL_PATHS[0], "body": '{"stream":true}'})
        self.assertFalse(self.direct.read_opening)
        self.direct.response({
            "ticket": reply["ticket"], "status": 200, "streaming": True,
            "requestId": "req_01OK354", "quotaHeaders": [],
        })
        # 首次 _publish 前即已置位 opening_usage_placeholder=True。
        self.assertTrue(self.claim.opening_usage_placeholder)

        # omitted 空思考分片不被吞掉，立即产出 message_start + content_block_start(thinking) + 空 thinking_delta。
        self.direct.observe({"turn": "turn-354", "step": 1, "chunk": {"kind": "thinking", "index": 0, "text": ""}})
        decoded = [data for frame in self.events for _, data in wire_events(BytesIO(frame)) if data]
        types = [ev["type"] for ev in decoded]
        self.assertEqual(types, ["message_start", "content_block_start", "content_block_delta"])
        self.assertEqual(decoded[2]["delta"], {"type": "thinking_delta", "thinking": ""})

        # 随后收到真实签名块与文本及 2.1.354 原生平铺 5m/1h TurnUsage，免 transcript 轮询。
        self.direct.observe({"turn": "turn-354", "step": 1, "blocks": [
            {"type": "thinking", "thinking": "", "signature": "sig_omitted_1"},
        ]}, signed=True)
        self.direct.observe({"turn": "turn-354", "step": 1, "chunk": {"kind": "text", "index": 1, "text": "ok"}})
        flat_usage = {
            "input_tokens": 100, "output_tokens": 20,
            "cache_creation_input_tokens": 50, "cache_read_input_tokens": 10,
            "ephemeral_5m_input_tokens": 15, "ephemeral_1h_input_tokens": 35,
            "model": "claude-sonnet-4-6",
        }
        self.direct.observe({"turn": "turn-354", "step": 1, "chunk": {
            "kind": "stop", "stopReason": "end_turn", "usage": flat_usage,
        }})
        self.direct.close_response({
            "turn": "turn-354", "step": 1, "reason": "end_turn",
            "answer": "ok", "usage": flat_usage, "serverTools": 0,
        })
        self.assertIsNone(self.direct.projection.usage_event)
        all_events = [data for frame in self.events + self.step.final
                      for _, data in wire_events(BytesIO(frame)) if data]
        delta_ev = [e for e in all_events if e["type"] == "message_delta"][-1]
        self.assertEqual(delta_ev["usage"]["cache_creation"], {
            "ephemeral_5m_input_tokens": 15, "ephemeral_1h_input_tokens": 35,
        })
        self.assertNotIn("ephemeral_5m_input_tokens", delta_ev["usage"])
        self.assertNotIn("model", delta_ev["usage"])

        # 零块 model_context_window_exceeded 通过 OTLP api_request 补齐 6 项精确 token 并完整交付。
        self.events.clear()
        self.step = self.actor.step = WireStep([])
        self.step.native = ("turn-ec", 1)
        self.step.native_model = "claude-sonnet-4-6"
        r_ec = self.direct.permit({"url": MODEL_PATHS[0], "body": '{"stream":true}'})
        self.direct.response({
            "ticket": r_ec["ticket"], "status": 200, "streaming": True,
            "requestId": "req_01EC354", "quotaHeaders": [],
        })
        self.direct.observe({"turn": "turn-ec", "step": 1, "chunk": {
            "kind": "stop", "stopReason": "model_context_window_exceeded", "usage": None,
        }})
        self.direct.observe_otlp_logs(_otlp_log_payload("api_request", {
            "request_id": "req_01EC354", "input_tokens": 123, "output_tokens": 0,
            "cache_read_tokens": 500, "cache_creation_tokens": 40,
            "cache_creation_5m_tokens": 10, "cache_creation_1h_tokens": 30,
        }))
        closed = self.direct.close_response({
            "turn": "turn-ec", "step": 1, "reason": None,
            "answer": "", "usage": None, "serverTools": 0,
        })
        self.assertEqual(closed["reason"], "model_context_window_exceeded")
        self.assertEqual(closed["usage"]["cache_creation"], {
            "ephemeral_5m_input_tokens": 10, "ephemeral_1h_input_tokens": 30,
        })

    def test_empty_refusal_delivers_policy_evidence(self):
        """2.1.354 零块 refusal（done reason=None）仍携带 _tui_policy_evidence 触发封禁。"""
        self.actor.startup_complete.set()
        reply = self.direct.permit({"url": MODEL_PATHS[0], "body": '{"stream":true}'})
        self.direct.response({
            "ticket": reply["ticket"], "status": 200, "streaming": True,
            "requestId": "req_01REF354", "quotaHeaders": [],
        })
        self.direct.observe({"turn": "turn-354", "step": 1, "chunk": {
            "kind": "stop", "stopReason": "refusal", "usage": None,
        }})
        with self.assertRaises(ModelResponseError) as ctx:
            self.direct.close_response({
                "turn": "turn-354", "step": 1, "reason": None,
                "answer": "", "usage": None, "serverTools": 0,
            })
        self.assertEqual(ctx.exception.status, 502)
        private = json.loads(ctx.exception.private_body)
        self.assertEqual(private["_tui_policy_evidence"], {"stop_reason": "refusal"})
        self.assertEqual(private["_tui_upstream_http_status"], 200)


class Direct354RecoveryAndWebSearchTests(TestCase):
    """验证 2.1.354 工具续轮断流冷恢复闭环、独立 WebSearch 与 tui_source 能力协商。"""

    def test_354_continuation_tool_cut_recovers_once_and_blocks_after_delivery(self):
        """续轮断流触发二次 permit 拦截 -> 退场登记检查点 -> 冷恢复成功一次 -> 二次重放拒绝。"""
        import test_tui_session
        group = [{"type": "tool_use", "id": "first", "name": "Bash", "input": {}}]
        fixture = test_tui_session.SessionTests()
        for delivered in (False, True):
            with self.subTest(delivered=delivered), TemporaryDirectory() as folder:
                identity = fixture._identity("cut354-" + str(delivered))
                identity = {**identity, "cli_version": "2.1.354", "reservation_id": f"res-cut-{delivered}"}
                body = {**fixture._body(), "stream": True,
                        "tools": [{"name": "Bash", "input_schema": {"type": "object"}}]}
                returned = fixture._returning(body, group, "first")
                with closing(fixture._driver()) as driver, ThreadPoolExecutor(max_workers=1) as pool:
                    driver.checkpoints = ReceiptCheckpoints(folder)
                    actor = fixture._offered(driver.prepare(identity, encode(body)), *group)
                    actor.cli_version = "2.1.354"
                    previous = actor.step
                    with closing(driver.prepare(identity, returned)) as live:
                        output = pool.submit(list, live.send({}))
                        with actor.changed:
                            self.assertTrue(actor.changed.wait_for(lambda: actor.step is not previous, 2))
                            step = actor.step
                            step.native, step.native_model = ("turn-c", 1), "claude-sonnet-4-6"
                            actor.oauth_file = True
                            actor.claim.account_token = "tok-354"
                            actor.claim.expires_at = time_ns() // 1_000_000 + 60_000
                            actor.startup_complete.set()
                            actor.process = SimpleNamespace(pid=354, poll=lambda: 0)
                            driver.launcher = SimpleNamespace(direct_proxy=Mock(return_value="socks5h://192.0.2.8:1090"))
                            direct = actor.direct = DirectModel(actor)
                            direct.started.set()
                        # 首次 permit + 200 SSE + 开始客户端工具块。
                        with patch.object(actor, "_main_request", return_value=True):
                            p1 = direct.permit({"url": MODEL_PATHS[0], "body": '{"stream":true}'})
                            direct.response({
                                "ticket": p1["ticket"], "status": 200, "streaming": True,
                                "requestId": "req_01CUTTOOL", "quotaHeaders": [],
                            })
                            direct.observe({"turn": "turn-c", "step": 1, "chunk": {
                                "kind": "tool", "index": 0, "id": "second", "name": "Bash",
                            }})
                            direct.observe({"turn": "turn-c", "step": 1, "chunk": {
                                "kind": "input", "index": 0, "json": "{}",
                            }})
                            if delivered:
                                direct.projection._emit({"type": "content_block_stop", "index": 0})
                                actor.abort(RuntimeError("交付后中断"), stage="tool_stream")
                            else:
                                # 模拟 2.1.354 捕获 StreamTruncatedError 后立即发起第二次 permit。
                                with self.assertRaises(DirectRejected):
                                    direct.permit({"url": MODEL_PATHS[0], "body": '{"stream":true}'})
                        with self.assertRaises(ModelResponseError):
                            output.result(2)
                    self.assertTrue(actor.retired.is_set())

                with closing(fixture._driver()) as restarted:
                    restarted.checkpoints = ReceiptCheckpoints(folder)
                    if not delivered:
                        with closing(restarted.prepare(identity, returned)) as recovered:
                            self.assertEqual(recovered.kind, "recovered")
                            self.assertEqual(recovered.answers["first"]["content"], "合成回执")
                            recovered.send({})
                            with recovered.actor.changed:
                                recovered.actor._claim_model_step(WireStep([]))
                        with self.assertRaisesRegex(ValueError, "recovery_used"):
                            restarted.prepare(identity, returned)
                    else:
                        with self.assertRaisesRegex(ValueError, "outstanding_tool"):
                            restarted.prepare(identity, returned)

    def test_354_web_search_otlp_exact_usage_and_placeholder_fallback_and_missing_id_502(self):
        """无 preload WebSearch：有 OTLP 精确 6 项计量，无 OTLP 占位未知计量，缺 ID 报错 502。"""
        ws = WebSearch.from_request({
            "messages": [{"role": "user", "content": "rust async"}],
            "tools": [{"type": "web_search_20250305", "name": "web_search"}],
        })
        receipt_ok = {
            "query": "rust async", "searchCount": 1,
            "results": [
                {"tool_use_id": "srvtoolu_01OK", "content": [{"title": "Rust", "url": "https://example.org/r"}]},
                "Found it.",
            ],
        }
        blocks, count = ws.blocks(receipt_ok, observed=None)
        self.assertEqual(count, 1)
        self.assertEqual(blocks[0]["id"], "srvtoolu_01OK")

        # 精确 OTLP 用量
        usage = {
            "input_tokens": 81, "output_tokens": 12,
            "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10,
            "cache_creation": {"ephemeral_5m_input_tokens": 4, "ephemeral_1h_input_tokens": 6},
        }
        evs_exact = list(search_events("claude-sonnet-4-6", blocks, count, usage))
        self.assertEqual(evs_exact[-2]["usage"]["input_tokens"], 81)
        self.assertEqual(evs_exact[-2]["usage"]["cache_creation"]["ephemeral_1h_input_tokens"], 6)

        # OTLP 缺席时的诚实未知占位：message_delta 仅回报 server_tool_use，且可被 MessageJSON 正常聚合。
        evs_unknown = list(search_events("claude-sonnet-4-6", blocks, count, None))
        self.assertEqual(evs_unknown[-2]["usage"], {"server_tool_use": {"web_search_requests": 1}})
        agg = MessageJSON(1024 * 1024)
        for ev in evs_unknown:
            agg.add(ev)
        doc = json.loads(agg.finish())
        self.assertEqual(doc["usage"]["server_tool_use"], {"web_search_requests": 1})

        # 缺 srvtoolu_* ID 的扁平错误字符串必须 fail-closed 抛 ValueError（由 _finish_web_search 转 502）。
        receipt_err = {
            "query": "rust async", "searchCount": 1,
            "results": ["Web search error: too_many_requests", "Rate limited."],
        }
        with self.assertRaises(ValueError):
            ws.blocks(receipt_err, observed=None)

        # 独立 WebSearch 遇 403 cyber_policy：延迟至 /web-search-result 短等 OTLP 后交付 403 策略封禁证据且禁签名修复。
        future = time_ns() // 1_000_000 + 60_000
        reservation = {"account_id": 1, "environment_id": "a" * 32, "generation": 1,
                       "reservation_id": "res-ws403", "session_id": "s1",
                       "deadline_unix_ms": future, "cli_version": "2.1.354"}
        launcher = SimpleNamespace(direct_proxy=Mock(return_value="socks5h://192.0.2.8:1090"))
        driver = SimpleNamespace(lock=Condition(), launcher=launcher, managed_oauth=True, direct_mode=True)
        actor = _Actor(driver, (1, "a" * 32, 1, 1, "s1"), reservation, {"model": "claude-sonnet-4-6"}, "rust async", Mock())
        actor.oauth_file = True
        actor.web_search = ws
        actor.startup_complete.set()
        sig_mock = Mock()
        actor.claim = SimpleNamespace(
            account_token="tok", expires_at=future, kind="new", stream=True,
            direct_options={}, model_betas=[], quota_headers={}, opening_usage_placeholder=False,
            reservation=reservation, sent=True, body_source=None, tools=[], signature_exchange=sig_mock,
        )
        actor.step = WireStep([])
        actor.control_id = "ctrl-ws403"
        actor.direct.started.set()
        actor.direct.begin_web_search()
        p = actor.direct.permit({"url": MODEL_PATHS[0], "body": json.dumps({
            "model": "claude-sonnet-4-6", "stream": True,
            "tools": [ws.tool], "messages": [{"role": "user", "content": "rust async"}],
        })})
        actor.direct.response({
            "ticket": p["ticket"], "status": 403, "streaming": False,
            "requestId": "req_01WS403", "quotaHeaders": [],
        })
        self.assertIsNone(actor.failure)
        self.assertIsNotNone(actor.direct.pending_error)

        def deliver_ws_otlp():
            actor.direct.observe_otlp_logs(_otlp_log_payload("api_error", {
                "request_id": "req_01WS403", "status_code": 403, "attempt": 1,
                "error": "Request blocked by cyber_policy safeguard",
            }))

        Thread(target=deliver_ws_otlp, daemon=True).start()
        with actor.changed:
            actor._finish_web_search({"failed": True, "receipt": None})
        sig_mock.assert_not_called()
        self.assertIsInstance(actor.failure, ModelResponseError)
        self.assertEqual(actor.failure.status, 403)
        self.assertEqual(json.loads(actor.failure.private_body)["error"].get("code"), "cyber_policy")

    def test_tui_source_model_head_forwards_json_placeholder_and_supported_versions(self):
        """tui_source 为 JSON 占位响应发出 opening_usage_placeholder，旧无偏好预留固定落回 2.1.321。"""
        import socket
        from uuid import uuid4

        handle = SimpleNamespace(
            cli_version="2.1.354", body_source="interactive_cli",
            session_origin="fresh", opening_usage_placeholder=True,
        )
        head = tui_source._model_head(handle, 200, "application/json")
        self.assertTrue(head["opening_usage_placeholder"])
        self.assertEqual(head["cli_version"], "2.1.354")

        # 经真实 AccountSource 协议验证：缺少 preferred_cli_version 的旧预留固定使用 2.1.321 而非隐式进 2.1.354。
        with TemporaryDirectory() as folder:
            cfg = Path(folder) / "sender.json"
            binding = {"account_id": 1, "environment_id": "a" * 32, "generation": 1, "release_id": "rel-1", "secret": "s"}
            cfg.write_text(json.dumps({"binding": binding, "tui_v2": {"max_reservations": 2}}))
            seen_reservations = []

            class FakeDriver:
                managed_oauth = True
                oauth_file_available = True
                direct_mode = True
                def ready(self): return True
                def idle(self): return True
                def close(self): pass
                def supported_cli_versions(self): return ("2.1.293", "2.1.321", "2.1.354")
                def prepare(self, reservation, _body, cancel_event=None):
                    seen_reservations.append(dict(reservation))
                    return SimpleNamespace(kind="new", actor=SimpleNamespace(oauth_file=True, cli_version=reservation["cli_version"]), close=lambda: None)

            source = tui_source.AccountSource(cfg, lambda _c: FakeDriver())
            for preferred, expected in ((None, "2.1.321"), ("2.1.354", "2.1.354")):
                client, server = socket.socketpair()
                with client, server:
                    nonce = str(uuid4())
                    t = Thread(target=lambda: source.exchange(server.makefile("rb", buffering=0), server.makefile("wb", buffering=0), server), daemon=True)
                    t.start()
                    cw = client.makefile("wb")
                    cr = client.makefile("rb")
                    proof = {"protocol": 1, "account_id": 1, "environment_id": "a" * 32, "generation": 1, "release_id": "rel-1", "nonce": nonce}
                    cw.write((json.dumps({**proof, "action": "bind"}) + "\n").encode()); cw.flush()
                    state = json.loads(cr.readline())
                    self.assertEqual(state["supported_cli_versions"], ["2.1.293", "2.1.321", "2.1.354"])
                    body = b"{}"
                    prep = {
                        **proof, "action": "prepare", "oauth_file_protocol": 1, "direct_https_protocol": 1,
                        "reservation": {
                            "account_id": 1, "environment_id": "a" * 32, "generation": 1,
                            "reservation_id": "res-" + str(preferred), "continuation_only": False,
                            "deadline_unix_ms": time_ns() // 1_000_000 + 60_000,
                        },
                        "body_len": len(body), "body_sha256": sha256(body).hexdigest(),
                    }
                    if preferred is not None:
                        prep["preferred_cli_version"] = preferred
                    cw.write((json.dumps(prep) + "\n").encode() + body); cw.flush()
                    reply = json.loads(cr.readline())
                    self.assertEqual(reply["kind"], "new")
                    cw.close(); cr.close()
                    client.shutdown(socket.SHUT_RDWR)
                    t.join(timeout=2)
                self.assertEqual(seen_reservations[-1]["cli_version"], expected)

    def test_real_http_callback_otlp_auth_peer_and_malformed_isolation(self):
        """真实 _Callback HTTP 回环核验 /v1/logs 令牌、peer 归属、畸形隔离与正常 6 项用量入账。"""
        from http.client import HTTPConnection
        from http.server import ThreadingHTTPServer
        from tui_session import _Callback

        future = time_ns() // 1_000_000 + 60_000
        reservation = {"account_id": 1, "environment_id": "a" * 32, "generation": 1, "reservation_id": "r-otlp", "session_id": "s1", "deadline_unix_ms": future, "cli_version": "2.1.354"}
        driver = SimpleNamespace(lock=Condition(), launcher=SimpleNamespace(), managed_oauth=True, direct_mode=True)
        actor = _Actor(driver, (1, "a" * 32, 1, 1, "s1"), reservation, {"model": "claude-sonnet-4-6"}, "hi", Mock())
        actor.process = SimpleNamespace(pid=os.getpid(), poll=lambda: None)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Callback)
        srv.actor = actor
        port = srv.server_address[1]
        t = Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        try:
            def post_logs(token, body: bytes):
                with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
                    conn.request("POST", "/v1/logs", body=body, headers={
                        "Content-Type": "application/json",
                        "Authorization": "Bearer " + token,
                    })
                    resp = conn.getresponse()
                    resp.read()
                    return resp.status

            # 1. 错误令牌 -> 403。
            self.assertEqual(post_logs("wrong-token", b"{}"), 403)
            # 2. 非 CLI peer -> 403。
            with patch("tui_session._cli_peer", return_value=False):
                self.assertEqual(post_logs(actor.direct.otlp_bearer, b"{}"), 403)
            # 3. 合法令牌 + CLI peer + 畸形 JSON -> 400 且绝不中止业务会话。
            with patch("tui_session._cli_peer", return_value=True):
                self.assertEqual(post_logs(actor.direct.otlp_bearer, b"{not-json"), 400)
                self.assertFalse(actor.dead.is_set())
                self.assertIsNone(actor.failure)
                # 4. 合法 OTLP api_request -> 200 并按 request_id 入账精确 6 项 token。
                payload = encode(_otlp_log_payload("api_request", {
                    "request_id": "req_01HTTPOTLP", "input_tokens": 99, "output_tokens": 11,
                    "cache_read_tokens": 50, "cache_creation_tokens": 15,
                    "cache_creation_5m_tokens": 5, "cache_creation_1h_tokens": 10,
                }))
                self.assertEqual(post_logs(actor.direct.otlp_bearer, payload), 200)
                self.assertEqual(actor.direct.otlp_usage("req_01HTTPOTLP"), {
                    "input_tokens": 99, "output_tokens": 11,
                    "cache_read_input_tokens": 50, "cache_creation_input_tokens": 15,
                    "cache_creation": {"ephemeral_5m_input_tokens": 5, "ephemeral_1h_input_tokens": 10},
                })
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)
