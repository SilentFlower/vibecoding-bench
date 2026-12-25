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
        """2.1.354 不注入 BUN_OPTIONS，启用回环 OTLP 日志；2.1.293 继续保留 BUN_OPTIONS。"""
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
                self.assertEqual(env_354["DISABLE_AUTO_COMPACT"], "1")
                self.assertEqual(env_354["CLAUDE_CODE_BLOCKING_LIMIT_OVERRIDE"], "10000000")

                # 2.1.293：保持 BUN_OPTIONS，不启用遥测出口；已退役的 2.1.321 拒绝启动。
                launch.launch_session({**binding, "cli_version": "2.1.293"}, command, oauth_file=True, **base_opts)
                env_old = workspace.call_args.kwargs["environment"]
                self.assertIn("BUN_OPTIONS", env_old)
                self.assertNotIn("CLAUDE_CODE_ENABLE_TELEMETRY", env_old)
                self.assertEqual(env_old["DISABLE_AUTO_COMPACT"], "1")
                self.assertEqual(env_old["CLAUDE_CODE_BLOCKING_LIMIT_OVERRIDE"], "10000000")

    def test_supported_cli_versions_gates_354_on_current_hook_and_host_catalog(self):
        """旧管理员 engine.js 摘要或旧宿主镜像不得宣告 2.1.354，且已退役的 2.1.321 不再暴露。"""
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
                # 旧管理员手工策略（含上一版 354 初稿摘要，非 release_bundle）：允许 293，禁止宣告或启动 354，且不再暴露 321。
                for legacy_hook in (
                    old_hook,
                    "cc5ee680d8adedde1b1a459c93784feed7686b0d3fbf10d3fda684ba34939228",
                ):
                    cfg_doc = {
                        "binding": binding, "tui_direct": True,
                        "tui_managed_policy": {
                            "account_id": 1, "environment_id": "b" * 32,
                            "managed_order": True, "direct_hook_sha256": legacy_hook,
                        },
                    }
                    config.write_text(json.dumps(cfg_doc))
                    launch._check_direct_policy(cfg_doc)
                    with self.assertRaises(ValueError):
                        launch._check_direct_policy(cfg_doc, require_current_hook=True)
                    self.assertEqual(launch.supported_cli_versions(), ("2.1.293",))

                # 新托管 engine.js 策略：293 与 354 就绪，且连续两次探测命中按版本 inode 缓存不再重复计算 SHA256。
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
                    self.assertEqual(launch.supported_cli_versions(), ("2.1.293", "2.1.354"))
                    self.assertEqual(digest_mock.call_count, 2)
                    self.assertEqual(launch.supported_cli_versions(), ("2.1.293", "2.1.354"))
                    self.assertEqual(digest_mock.call_count, 2)

                # 已退役的 2.1.321 直接打开安装应失败。
                with self.assertRaises(ValueError):
                    with launch._open_program("2.1.321"):
                        pass

                # 旧宿主缺少 DIRECT_CLI_VERSIONS（仅暴露 2.1.321）且盘上仅有 2.1.293：
                # 无参 official_program() 须回落 2.1.293 就绪，supported_cli_versions 只宣告 2.1.293，显式 321 拒绝。
                import shutil
                shutil.rmtree(root / "cli/2.1.321")
                legacy_host = SimpleNamespace(DIRECT_CLI_VERSION="2.1.321", DIRECT_CLI_SHA256="0" * 64)
                with (patch.object(launch, "tui_direct_version", legacy_host),
                      patch.object(launch, "DIRECT_CLI_VERSION", "2.1.321"),
                      patch.object(launch, "DIRECT_CLI_SHA256", "0" * 64)):
                    self.assertEqual(launch.official_program(), (root / "cli/2.1.293/node_modules/.bin/claude").resolve())
                    self.assertEqual(launch.supported_cli_versions(), ("2.1.293",))
                    with self.assertRaisesRegex(ValueError, "已退役"):
                        launch._program_install("2.1.321")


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

    def test_legacy_321_checkpoint_recovers_and_forks_as_293_while_354_preserved(self):
        """显式记录 2.1.321 的持久化工具回执在重启冷恢复与历史分叉时均归一化回落 2.1.293，2.1.354 原样保留。"""
        import test_tui_session
        group = [{"type": "tool_use", "id": "legacy_tool", "name": "Bash", "input": {}}]
        fixture = test_tui_session.SessionTests()
        for stored_ver, expected_ver in (("2.1.321", "2.1.293"), ("2.1.354", "2.1.354")):
            with self.subTest(stored=stored_ver), TemporaryDirectory() as folder:
                origin_identity = {
                    **fixture._identity("ckpt-" + stored_ver),
                    "cli_version": stored_ver,
                    "native_cold_history": True,
                    "reservation_id": f"res-orig-{stored_ver}",
                }
                recover_identity = {
                    **origin_identity,
                    "cli_version": "2.1.354",
                    "reservation_id": f"res-ckpt-{stored_ver}",
                }
                body = {
                    **fixture._body(), "stream": True,
                    "tools": [{"name": "Bash", "description": "run", "input_schema": {"type": "object"}}],
                }
                returned = fixture._returning(body, group, "legacy_tool")
                # 1. 经真实 _offered 写入带显式 cli_version 的持久化回执检查点（模拟旧进程退场后重启）。
                with closing(fixture._driver()) as driver:
                    driver.checkpoints = ReceiptCheckpoints(folder)
                    driver.managed_oauth = driver.direct_mode = True
                    actor = fixture._offered(driver.prepare(origin_identity, encode(body)), *group)
                    self.assertEqual(driver.checkpoints.cli_version(actor.identity, actor.receipt_revision), stored_ver)

                # 2. 冷恢复：显式 2.1.321 必须归一化为 2.1.293 并消费单次恢复；2.1.354 保持 2.1.354。
                with closing(fixture._driver()) as restarted:
                    restarted.checkpoints = ReceiptCheckpoints(folder)
                    restarted.managed_oauth = restarted.direct_mode = True
                    with closing(restarted.prepare(recover_identity, returned)) as recovered:
                        self.assertEqual(recovered.kind, "recovered")
                        self.assertEqual(recovered.actor.cli_version, expected_ver)
                        recovered.send({})
                        with recovered.actor.changed:
                            recovered.actor._claim_model_step(WireStep([]))
                    with self.assertRaisesRegex(ValueError, "recovery_used"):
                        restarted.prepare(recover_identity, returned)

                    # 3. 历史导入分叉（网关重启后以 continuation_only=False 沿公开历史重导同一工具回执）：同样归一化继承版本。
                    fork_id = {
                        **recover_identity,
                        "continuation_only": False,
                        "reservation_id": f"res-fork-{stored_ver}",
                        "receipt_fork_session_protocol": True,
                    }
                    with closing(restarted.prepare(fork_id, returned)) as forked:
                        self.assertEqual(forked.actor.cli_version, expected_ver)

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
        """tui_source 为 JSON 占位响应发出 opening_usage_placeholder，旧无偏好预留固定落回 2.1.293。"""
        import socket
        from uuid import uuid4

        handle = SimpleNamespace(
            cli_version="2.1.354", body_source="interactive_cli",
            session_origin="fresh", opening_usage_placeholder=True,
        )
        head = tui_source._model_head(handle, 200, "application/json")
        self.assertTrue(head["opening_usage_placeholder"])
        self.assertEqual(head["cli_version"], "2.1.354")

        # 经真实 AccountSource 协议验证：缺少 preferred_cli_version 的旧预留固定使用 2.1.293 而非隐式进 2.1.354。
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
                def supported_cli_versions(self): return ("2.1.293", "2.1.354")
                def prepare(self, reservation, _body, cancel_event=None):
                    seen_reservations.append(dict(reservation))
                    return SimpleNamespace(kind="new", actor=SimpleNamespace(oauth_file=True, cli_version=reservation["cli_version"]), close=lambda: None)

            source = tui_source.AccountSource(cfg, lambda _c: FakeDriver())
            for preferred, expected in ((None, "2.1.293"), ("2.1.354", "2.1.354")):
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
                    self.assertEqual(state["supported_cli_versions"], ["2.1.293", "2.1.354"])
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

    def test_managed_extra_body_turn_retry_web_search_chunking_and_preload_isolation(self):
        """核验 2.1.354 的 /direct/extra-body、/direct/reply 分片、签名修复、WebSearch 与旧版隔离。"""
        future = time_ns() // 1_000_000 + 60_000
        # 1. 基线 2.1.293（uses_preload=True）：拒绝受管层回调，/begin 与 WebSearch 保持旧语义。
        res_293 = {"account_id": 1, "environment_id": "a" * 32, "generation": 1,
                   "reservation_id": "r-293", "session_id": "s1", "deadline_unix_ms": future, "cli_version": "2.1.293"}
        driver = SimpleNamespace(lock=Condition(), launcher=SimpleNamespace(
            direct_proxy=Mock(return_value="socks5h://192.0.2.8:1090"),
        ), managed_oauth=True, direct_mode=True)
        actor_293 = _Actor(driver, (1, "a" * 32, 1, 1, "s1"), res_293, {"model": "claude-sonnet-4-6", "max_tokens": 1024}, "hi", Mock())
        actor_293.oauth_file = True
        actor_293.direct.started.set()
        actor_293.step = WireStep([])
        actor_293.claim = SimpleNamespace(
            account_token="tok", expires_at=future, kind="new", stream=True,
            direct_options={"temperature": 0.2}, model_betas=["effort-2025-11-24"],
            quota_headers={}, opening_usage_placeholder=False, reservation=res_293, sent=True,
        )
        begin_293 = actor_293.callback("/begin", {"turn": "t293", "step": 0, "model": "claude-sonnet-4-6"})
        self.assertEqual(begin_293, {"modelOptions": {"temperature": 0.2}, "modelBetas": ["effort-2025-11-24"]})
        with self.assertRaises(DirectRejected):
            actor_293.direct.extra_body({"kind": "turn", "turn": "t293", "step": 0})
        with self.assertRaises(DirectRejected):
            actor_293.direct.reply({"reply": "any", "offset": 0})

        # 2. 2.1.354 主对话：/begin 不下发 modelOptions，/direct/extra-body 支持超 256KB Unicode 分片与重试覆盖。
        res_354 = {**res_293, "reservation_id": "r-354", "cli_version": "2.1.354"}
        actor = _Actor(driver, (1, "a" * 32, 1, 1, "s1"), res_354, {"model": "claude-sonnet-4-6", "max_tokens": 1024}, "hi", Mock())
        actor.oauth_file = True
        actor.startup_complete.set()
        actor.direct.started.set()
        actor.step = WireStep([])
        large_desc = "工具说明🪷" * 60_000
        large_options = {
            "tools": [{"name": "BigTool", "description": large_desc, "input_schema": {"type": "object"}}],
            "temperature": 0.3,
        }
        actor.claim = SimpleNamespace(
            account_token="tok", expires_at=future, kind="new", stream=True,
            direct_options=large_options, model_betas=["effort-2025-11-24"],
            quota_headers={}, opening_usage_placeholder=False, reservation=res_354, sent=True,
            body_source=None, tools=[],
        )
        # /begin 不返回 modelOptions/modelBetas，避免 user 层 session.js 触碰受管环境变量。
        self.assertEqual(actor.callback("/begin", {"turn": "t354", "step": 0, "model": "claude-sonnet-4-6"}), {})

        # 首次读取：超 256KB 自动分片，拼装后与原选项及 betas 完全一致，末段消费后自动删除票据。
        first = actor.direct.extra_body({"kind": "turn", "turn": "t354", "step": 0})
        self.assertIn("reply", first)
        ticket = first["reply"]
        parts = [first["part"]]
        offset = first["next"]
        while offset is not None:
            chunk = actor.direct.reply({"reply": ticket, "offset": offset})
            parts.append(chunk["part"])
            offset = chunk["next"]
        assembled = json.loads("".join(parts))
        self.assertEqual(assembled["extraBody"], large_options)
        self.assertEqual(assembled["betas"], ["effort-2025-11-24"])
        self.assertEqual(actor.direct.outgoing_replies, {})
        with self.assertRaises(DirectRejected):
            actor.direct.reply({"reply": ticket, "offset": 0})

        # 错误步骤或未知 kind 拒绝。
        with self.assertRaises(DirectRejected):
            actor.direct.extra_body({"kind": "turn", "turn": "wrong", "step": 0})
        with self.assertRaises(DirectRejected):
            actor.direct.extra_body({"kind": "unknown"})

        # 已认领且无签名修复重试时，严禁重读 extra-body。
        actor.step.claimed = True
        actor.direct.step = actor.step
        with self.assertRaises(DirectRejected):
            actor.direct.extra_body({"kind": "turn", "turn": "t354", "step": 0})

        # 获准签名修复重试后：/repair-history 仅返回 managed=True，/direct/extra-body 下发 override.messages。
        repaired_messages = [{"role": "user", "content": "修复历史🪷" * 20}]
        actor.direct.retry_history = repaired_messages
        actor.direct.retry_attempt = "repair-354-1"
        self.assertEqual(actor.direct.recovery({"turn": "t354", "step": 0}), {"managed": True})
        retry_first = actor.direct.extra_body({"kind": "turn", "turn": "t354", "step": 0})
        retry_parts = [retry_first["part"]]
        retry_offset = retry_first["next"]
        while retry_offset is not None:
            chunk = actor.direct.reply({"reply": retry_first["reply"], "offset": retry_offset})
            retry_parts.append(chunk["part"])
            retry_offset = chunk["next"]
        retry_assembled = json.loads("".join(retry_parts))
        self.assertEqual(retry_assembled["extraBody"], large_options)
        self.assertEqual(retry_assembled["override"], {"messages": repaired_messages})
        self.assertEqual(retry_assembled["betas"], ["effort-2025-11-24"])

        # 中途未读完的分片在 abort 时立即回收，防止内存滞留。
        leaked = actor.direct.extra_body({"kind": "turn", "turn": "t354", "step": 0})
        self.assertIn(leaked["reply"], actor.direct.outgoing_replies)
        actor.abort(RuntimeError("测试中止"))
        self.assertEqual(actor.direct.outgoing_replies, {})

        # 3. 2.1.354 独立 WebSearch：begin_web_search 不向 session.js 下发 options/betas，extra_body 校验 query 并带 tools。
        ws = WebSearch.from_request({
            "messages": [{"role": "user", "content": "Perform a web search for the query: rust tls"}],
            "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}],
        })
        actor_ws = _Actor(driver, (1, "a" * 32, 1, 1, "s2"), res_354, {"model": "claude-sonnet-4-6", "max_tokens": 2048}, "rust tls", Mock())
        actor_ws.oauth_file = True
        actor_ws.web_search = ws
        actor_ws.control_id = "ctrl-ws"
        actor_ws.direct.started.set()
        actor_ws.step = WireStep([])
        actor_ws.claim = SimpleNamespace(
            account_token="tok", expires_at=future, kind="new", stream=True,
            direct_options={"temperature": 0.1}, model_betas=["effort-2025-11-24"],
            quota_headers={}, opening_usage_placeholder=False, reservation=res_354, sent=True,
        )
        inv = actor_ws.direct.begin_web_search()
        self.assertEqual(inv["arguments"]["query"], "rust tls")
        self.assertEqual(inv["options"], {})
        self.assertEqual(inv["betas"], [])
        with self.assertRaises(DirectRejected):
            actor_ws.direct.extra_body({"kind": "turn", "turn": "ctrl-ws", "step": 0})
        with self.assertRaises(DirectRejected):
            actor_ws.direct.extra_body({"kind": "web_search", "query": "other"})
        ws_env = actor_ws.direct.extra_body({"kind": "web_search", "query": "rust tls"})
        self.assertEqual(ws_env["extraBody"], {"temperature": 0.1, "max_tokens": 2048, "tools": [ws.tool]})
        self.assertEqual(ws_env["betas"], ["effort-2025-11-24"])
        actor_ws.step.claimed = True
        with self.assertRaises(DirectRejected):
            actor_ws.direct.extra_body({"kind": "web_search", "query": "rust tls"})

    def test_real_engine_and_session_js_under_sec_default_policy(self):
        """用 Node 真实执行 engine.js + session.js，模拟 sec-default 禁止 user 层写 CLAUDE_CODE_EXTRA_BODY。"""
        from http.server import ThreadingHTTPServer
        from shutil import which
        from subprocess import run
        from tui_session import _Callback

        node = which("node")
        if node is None:
            self.skipTest("本机没有 Node")

        future = time_ns() // 1_000_000 + 60_000
        res = {"account_id": 1, "environment_id": "a" * 32, "generation": 1,
               "reservation_id": "r-js", "session_id": "s-js", "deadline_unix_ms": future, "cli_version": "2.1.354"}
        driver = SimpleNamespace(lock=Condition(), launcher=SimpleNamespace(
            direct_proxy=Mock(return_value="socks5h://192.0.2.8:1090"),
        ), managed_oauth=True, direct_mode=True)
        actor = _Actor(driver, (1, "a" * 32, 1, 1, "s-js"), res, {"model": "claude-sonnet-4-6", "max_tokens": 1024}, "hi", Mock())
        actor.oauth_file = True
        actor.startup_complete.set()
        actor.process = SimpleNamespace(pid=os.getpid(), poll=lambda: None)
        actor._main_request = Mock(return_value=True)
        actor._claim_model_step = MethodType(_Actor._claim_model_step, actor)
        actor._publish = lambda _batch: None
        actor._observe = lambda step, frame: step.observe(frame)

        large_tool_desc = "参数🪷" * 95_000
        large_options = {
            "tools": [{"name": "Read", "description": large_tool_desc, "input_schema": {"type": "object"}}],
            "temperature": 0.4,
        }
        repaired_text = "修复历史🪷" * 60_000
        repaired_messages = [{"role": "user", "content": repaired_text}]

        def fake_sig_exchange(_orig, _rej):
            return encode({"model": "claude-sonnet-4-6", "stream": True, "messages": repaired_messages}), "rep-js-1"

        actor.step = WireStep([])
        actor.claim = SimpleNamespace(
            account_token="tok", expires_at=future, kind="new", stream=True,
            direct_options=large_options, model_betas=["effort-2025-11-24"],
            quota_headers={}, opening_usage_placeholder=False, reservation=res, sent=True,
            body_source=None, tools=[], signature_exchange=fake_sig_exchange,
        )
        # 第二台 HTTP 服务专用于独立 WebSearch 场景验证。
        ws = WebSearch.from_request({
            "messages": [{"role": "user", "content": "Perform a web search for the query: flower test"}],
            "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 2}],
        })
        actor_ws = _Actor(driver, (1, "a" * 32, 1, 1, "s-ws"), res, {"model": "claude-sonnet-4-6", "max_tokens": 512}, "flower test", Mock())
        actor_ws.oauth_file = True
        actor_ws.web_search = ws
        actor_ws.control_id = "ctrl-ws-js"
        actor_ws.marker = "MARKER_WS"
        actor_ws.prompt = "flower test"
        actor_ws.step = WireStep([])
        actor_ws.claim = SimpleNamespace(
            account_token="tok", expires_at=future, kind="new", stream=True,
            direct_options={"temperature": 0.2}, model_betas=["effort-2025-11-24"],
            quota_headers={}, opening_usage_placeholder=False, reservation=res, sent=True,
            body_source=None, tools=[],
        )
        actor_ws._finish_web_search = Mock()

        srv_main = ThreadingHTTPServer(("127.0.0.1", 0), _Callback)
        srv_main.actor = actor
        srv_ws = ThreadingHTTPServer(("127.0.0.1", 0), _Callback)
        srv_ws.actor = actor_ws
        t1 = Thread(target=srv_main.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t2 = Thread(target=srv_ws.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t1.start()
        t2.start()

        try:
            with TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                src_base = Path(__file__).parent
                session_src = (src_base / "tui-mod/hooks/session.js").read_text()
                mod_main = tmp_path / "tui-mod-main/hooks"
                mod_ws = tmp_path / "tui-mod-ws/hooks"
                mod_main.mkdir(parents=True)
                mod_ws.mkdir(parents=True)
                (mod_main / "session.js").write_text(session_src)
                (mod_ws / "session.js").write_text(session_src)

                def write_case_files(prefix, srv, target_actor):
                    ep = f"http://127.0.0.1:{srv.server_address[1]}"
                    ctrl = tmp_path / f"{prefix}-control.json"
                    fail_s = tmp_path / f"{prefix}-session-fail.json"
                    fail_d = tmp_path / f"{prefix}-direct-fail.json"
                    start_s = tmp_path / f"{prefix}-start-fail.json"
                    trace = tmp_path / f"{prefix}-trace.json"
                    direct_bind = tmp_path / f"{prefix}-direct.json"
                    ctrl.write_text(json.dumps({"id": prefix, "cancelled": False, "deadline_unix_ms": future}))
                    trace.write_text("{}")
                    direct_bind.write_text(json.dumps({
                        "endpoint": ep, "bearer": target_actor.direct.bearer,
                        "authorize_turn": False, "manage_env": True,
                        "controlPath": str(ctrl), "failurePath": str(fail_d), "startupTracePath": str(trace),
                    }))
                    return {
                        "endpoint": ep, "bearer": target_actor.bearer, "direct": True,
                        "startupFailurePath": str(start_s), "controlPath": str(ctrl),
                        "failurePath": str(fail_s), "startupTracePath": str(trace),
                        "directBinding": str(direct_bind), "directFailPath": str(fail_d),
                    }

                main_meta = write_case_files("main", srv_main, actor)
                ws_meta = write_case_files("ws", srv_ws, actor_ws)

                script = r"""
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [enginePath, modMainDir, modWsDir, mainJson, wsJson] = process.argv.slice(2)
const mainMeta = JSON.parse(mainJson)
const wsMeta = JSON.parse(wsJson)

async function loadPlugin(jsPath) {
  const mod = await import(pathToFileURL(jsPath).href + '?t=' + Math.random())
  const handlers = new Map()
  const on = (name, a, b) => {
    const fn = typeof a === 'function' ? a : b
    const filter = typeof a === 'function' ? null : a
    const list = handlers.get(name) ?? []
    const entry = { filter, fn, catchFn: null }
    list.push(entry)
    handlers.set(name, list)
    return { catch(c) { entry.catchFn = c } }
  }
  mod.register(on)
  return handlers
}

function makeCtx(tier, envMap, extra = {}) {
  return {
    env: {
      get: async k => envMap.get(k),
      set: async (k, v) => {
        if (tier === 'user' && k === 'CLAUDE_CODE_EXTRA_BODY') {
          throw new Error('HooksError: flower-tui-session: $.env.set: env (managed): CLAUDE_CODE_EXTRA_BODY is not for plugins outside policy to change')
        }
        if (extra.denyKey === k) return { deny: 'policy denied ' + k }
        if (v === undefined) envMap.delete(k)
        else envMap.set(k, v)
        return {}
      },
    },
    fs: {
      read: p => fs.readFile(p, 'utf8'),
      write: (p, t) => fs.writeFile(p, t, 'utf8'),
    },
    http: {
      fetch: async (url, init) => {
        if (extra.onFetch) extra.onFetch(url)
        const res = await globalThis.fetch(url, init)
        return { ok: res.ok, status: res.status, text: await res.text() }
      },
    },
    tool: extra.tool ?? { call: async () => ({ result: null }) },
  }
}

// === 场景 1：主对话大工具表分片 + 管理员覆盖优先 + 400 签名修复重试 ===
await fs.writeFile(path.join(modMainDir, 'binding.js'), [
  `export const endpoint = ${JSON.stringify(mainMeta.endpoint)}`,
  `export const bearer = ${JSON.stringify(mainMeta.bearer)}`,
  `export const direct = true`,
  `export const startupFailurePath = ${JSON.stringify(mainMeta.startupFailurePath)}`,
  `export const controlPath = ${JSON.stringify(mainMeta.controlPath)}`,
  `export const failurePath = ${JSON.stringify(mainMeta.failurePath)}`,
  `export const startupTracePath = ${JSON.stringify(mainMeta.startupTracePath)}`,
].join('\n'))

const env1 = new Map([
  ['FLOWER_TUI_DIRECT_BINDING', mainMeta.directBinding],
  ['CLAUDE_CODE_EXTRA_BODY', JSON.stringify({ admin_flag: 'from_admin', messages: [{ role: 'user', content: 'admin_msg' }] })],
  ['ANTHROPIC_BETAS', 'existing-beta'],
])
const replyCalls = []
const userCtx = makeCtx('user', env1)
const appendCtx = makeCtx('append', env1, {
  onFetch: url => {
    if (url.endsWith('/direct/reply')) replyCalls.push(attempt)
  },
})
const engineH = await loadPlugin(enginePath)
const sessionH = await loadPlugin(path.join(modMainDir, 'session.js'))

await engineH.get('session.start')[0].fn(appendCtx, {}, async () => ({}))
await sessionH.get('session.start')[0].fn(userCtx, {}, async () => ({}))

const observedEnvs = []
let attempt = 0
const coreNext = async function* () {
  attempt++
  const rawExtra = env1.get('CLAUDE_CODE_EXTRA_BODY')
  const parsed = JSON.parse(rawExtra)
  observedEnvs.push({
    attempt,
    admin_flag: parsed.admin_flag,
    temperature: parsed.temperature,
    toolsLen: parsed.tools.length,
    descLen: parsed.tools[0].description.length,
    messages: parsed.messages,
    betas: env1.get('ANTHROPIC_BETAS'),
  })
  // 通过真实 engine.js http.fetch 模拟第 1 次 400 签名错误 -> 第 2 次 200 成功。
  const fetchHook = engineH.get('http.fetch')[0].fn
  const fakeModelBody = JSON.stringify({
    model: 'claude-sonnet-4-6', stream: true,
    tools: parsed.tools, temperature: parsed.temperature,
    messages: attempt === 1
      ? [{ role: 'assistant', content: [{ type: 'thinking', thinking: 't', signature: 'bad' }] }]
      : parsed.messages,
  })
  const fetchNext = async () => attempt === 1
    ? { value: { status: 400, isStreaming: false, headers: [['request-id', 'req_01JS400']] } }
    : { value: { status: 200, isStreaming: true, headers: [['request-id', 'req_01JS200']] } }
  fetchNext.origin = { plugin: 'engine', tier: 'core' }
  const httpRes = await fetchHook(appendCtx, {
    url: 'https://api.anthropic.com/v1/messages/',
    init: { method: 'POST', body: fakeModelBody },
  }, fetchNext)
  assert.equal(httpRes.deny, undefined)
  if (attempt === 1) {
    // 2.1.354 经 session.append 交付 400 渲染文本。
    const appendResp = sessionH.get('session.append').find(h => h.filter?.door === 'response').fn
    await appendResp(userCtx, {
      message: { role: 'assistant', content: [{ type: 'text', text: 'API Error: 400 messages.0.content.0: Invalid `signature` in `thinking` block' }] },
    }, async () => ({}))
    return { stopReason: null, answer: '', usage: null, serverToolUses: [] }
  }
  const usage = { input_tokens: 10, output_tokens: 5 }
  yield { kind: 'text', index: 0, text: 'repaired' }
  yield { kind: 'stop', stopReason: 'end_turn', usage }
  return { stopReason: 'end_turn', answer: 'repaired', usage, serverToolUses: [] }
}
coreNext.origin = { plugin: 'engine', tier: 'core' }

const appendTurnNext = (e) => engineH.get('turn.step')[0].fn(appendCtx, e, coreNext)
const stepGen = sessionH.get('turn.step')[0].fn(userCtx, { turnId: 'turn-js-1', index: 0, model: 'claude-sonnet-4-6' }, appendTurnNext)
for await (const _ of stepGen) {}

assert.equal(observedEnvs.length, 2)
// 第 1 次：保留管理员已有键，大工具表真实经由 /direct/reply 分片拼装无损到达。
assert.equal(observedEnvs[0].admin_flag, 'from_admin')
assert.equal(observedEnvs[0].temperature, 0.4)
assert.equal(observedEnvs[0].descLen, '参数🪷'.length * 95000)
assert.equal(observedEnvs[0].betas, 'existing-beta,effort-2025-11-24')
// 第 2 次（签名修复重试）：超 256KB 修复历史与工具表经 /direct/reply 分片拼装，override.messages 覆盖 admin 与 extraBody。
assert.equal(observedEnvs[1].messages.length, 1)
assert.equal(observedEnvs[1].messages[0].content, '修复历史🪷'.repeat(60000))
assert.equal(observedEnvs[1].admin_flag, 'from_admin')
assert.equal(observedEnvs[1].temperature, 0.4)
// 确认首轮（attempt===0 进 core 前）与重试（attempt===1 进 core 前）均真实触发了 /direct/reply 分片拉取。
assert.ok(replyCalls.filter(a => a === 0).length >= 1, '首轮未触发 /direct/reply 分片')
assert.ok(replyCalls.filter(a => a === 1).length >= 2, '签名修复重试未触发 /direct/reply 多段分片')
// 结束后两个环境变量均严格还原为原始管理员值。
assert.equal(env1.get('CLAUDE_CODE_EXTRA_BODY'), JSON.stringify({ admin_flag: 'from_admin', messages: [{ role: 'user', content: 'admin_msg' }] }))
assert.equal(env1.get('ANTHROPIC_BETAS'), 'existing-beta')

// === 场景 2：独立 WebSearch（user 层绝不写 CLAUDE_CODE_EXTRA_BODY，append 层 tool.call 注入并还原）===
await fs.writeFile(path.join(modWsDir, 'binding.js'), [
  `export const endpoint = ${JSON.stringify(wsMeta.endpoint)}`,
  `export const bearer = ${JSON.stringify(wsMeta.bearer)}`,
  `export const direct = true`,
  `export const startupFailurePath = ${JSON.stringify(wsMeta.startupFailurePath)}`,
  `export const controlPath = ${JSON.stringify(wsMeta.controlPath)}`,
  `export const failurePath = ${JSON.stringify(wsMeta.failurePath)}`,
  `export const startupTracePath = ${JSON.stringify(wsMeta.startupTracePath)}`,
].join('\n'))

const env2 = new Map([['FLOWER_TUI_DIRECT_BINDING', wsMeta.directBinding]])
const engineWs = await loadPlugin(enginePath)
const sessionWs = await loadPlugin(path.join(modWsDir, 'session.js'))
const appendWsCtx = makeCtx('append', env2)
let wsSeenEnv = null
let foreignToolCalled = false
const userWsCtx = makeCtx('user', env2, {
  tool: {
    call: async (args) => {
      const toolNext = async () => {
        wsSeenEnv = {
          extra: JSON.parse(env2.get('CLAUDE_CODE_EXTRA_BODY')),
          betas: env2.get('ANTHROPIC_BETAS'),
        }
        return { result: { query: args.query, searchCount: 1, results: [] } }
      }
      toolNext.origin = { plugin: 'flower-tui-session', tier: 'user' }
      return engineWs.get('tool.call')[0].fn(appendWsCtx, args, toolNext)
    },
  },
})

await engineWs.get('session.start')[0].fn(appendWsCtx, {}, async () => ({}))
await sessionWs.get('session.start')[0].fn(userWsCtx, {}, async () => ({}))
const promptRes = await sessionWs.get('prompt.submit')[0].fn(userWsCtx, { text: 'MARKER_WS' }, async () => ({}))
assert.equal(promptRes.drop, 'WebSearch 已接收')
assert.equal(wsSeenEnv.extra.max_tokens, 512)
assert.equal(wsSeenEnv.extra.temperature, 0.2)
assert.equal(wsSeenEnv.extra.tools[0].max_uses, 2)
assert.equal(wsSeenEnv.betas, 'effort-2025-11-24')
assert.equal(env2.has('CLAUDE_CODE_EXTRA_BODY'), false)
assert.equal(env2.has('ANTHROPIC_BETAS'), false)

// 非 flower-tui-session 来源的 tool.call 绝不触发 /direct/extra-body。
const foreignNext = async () => { foreignToolCalled = true; return { ok: true } }
foreignNext.origin = { plugin: 'other-plugin', tier: 'user' }
await engineWs.get('tool.call')[0].fn(appendWsCtx, { tool: 'WebSearch', query: 'flower test' }, foreignNext)
assert.equal(foreignToolCalled, true)
assert.equal(env2.has('CLAUDE_CODE_EXTRA_BODY'), false)

// === 场景 3：ANTHROPIC_BETAS 被策略拒绝时回滚已写入的 CLAUDE_CODE_EXTRA_BODY 并落盘 failurePath ===
const denyEnv = new Map([
  ['FLOWER_TUI_DIRECT_BINDING', wsMeta.directBinding],
  ['CLAUDE_CODE_EXTRA_BODY', '{"keep":1}'],
])
const denyAppendCtx = makeCtx('append', denyEnv, { denyKey: 'ANTHROPIC_BETAS' })
const denyNext = async () => ({ result: 'should_not_run' })
denyNext.origin = { plugin: 'flower-tui-session', tier: 'user' }
const entry = engineWs.get('tool.call')[0]
let denyResult
try {
  denyResult = await entry.fn(denyAppendCtx, { tool: 'WebSearch', query: 'flower test' }, denyNext)
} catch (err) {
  denyResult = entry.catchFn ? entry.catchFn(err) : null
}
assert.ok(denyResult?.deny)
assert.equal(denyEnv.get('CLAUDE_CODE_EXTRA_BODY'), '{"keep":1}')
const recordedFail = JSON.parse(await fs.readFile(wsMeta.directFailPath, 'utf8'))
assert.equal(recordedFail.action, 'extra-body')
"""
                runner = tmp_path / "run_check.mjs"
                runner.write_text(script)
                proc = run(
                    [node, str(runner), str(src_base / "tui-direct-mod/hooks/engine.js"),
                     str(mod_main), str(mod_ws), json.dumps(main_meta), json.dumps(ws_meta)],
                    capture_output=True, text=True, timeout=20,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + "\n" + proc.stdout)
                self.assertEqual(actor.direct.outgoing_replies, {})
                actor_ws._finish_web_search.assert_called_once()
        finally:
            srv_main.shutdown()
            srv_main.server_close()
            srv_ws.shutdown()
            srv_ws.server_close()
            t1.join(timeout=2)
            t2.join(timeout=2)
