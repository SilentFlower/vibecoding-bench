"""验证启动首错、分层等待与启动后的事件预算。"""

from concurrent.futures import ThreadPoolExecutor
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from tui_messages import ModelResponseError
from tui_session import _Actor


class StartupTests(TestCase):
    """使用真实监护循环和 PTY，所有子进程行为均由本机夹具提供。"""

    def actor(self, folder, launch):
        """创建可在本机观察启动的会话。@param folder 私有目录。@param launch 启动动作。
        @return 原会话和发送句柄。
        """
        home, mod = Path(folder) / "home", Path(folder) / "mod"
        for path in (home, home / ".claude", mod):
            path.mkdir(mode=0o700)
        stopped = Event()
        terminals = []
        def stop():
            stopped.set()
            while terminals:
                os.close(terminals.pop())
        process = SimpleNamespace(pid=12345, poll=lambda: 0 if stopped.is_set() else None,
                                  terminate=stop, kill=stop, wait=Mock(return_value=0))
        reservation = {"session_id": "startup-fixture", "reservation_id": "fixture",
                       "deadline_unix_ms": int((time.time() + 300) * 1000)}
        launcher = SimpleNamespace(session_paths=lambda command: (home, mod))
        driver = SimpleNamespace(managed_oauth=False, direct_mode=False, launcher=launcher)
        actor = _Actor(driver, (1, "env", 1, 1, "startup-fixture"), reservation,
                       {"model": "fixture"}, "合成问题", Mock())
        driver._retire = lambda current: current.retired.set()
        def start(*args, **kwargs):
            terminals.append(os.dup(kwargs["terminal_fd"]))
            launch(actor, home / ".claude", kwargs["terminal_fd"])
            return process
        launcher.launch_session = start
        handle = SimpleNamespace(tools=[], kind="new", account_token=None, history="history", answers={}, disconnected=None)
        actor.claim = handle
        self.addCleanup(actor.abort)
        return actor, handle

    def test_hook_failure_returns_before_model_and_cleans_private_notifications(self):
        """原 HTTP 首错通过文件及时返回，双钩子的第一处原因稳定。@return 无。"""
        def launch(actor, config, terminal):
            for name, at, error in (("direct", 1, "ECONNRESET private-token-fixture"),
                                    ("session", 2, "later failure")):
                path = config / f"flower-{name}-start-error.json"
                path.write_text(json.dumps({"at": at, "error": error}))
                path.chmod(0o600)
        with TemporaryDirectory() as folder, patch("sys.stderr", new_callable=StringIO) as logs:
            actor, handle = self.actor(folder, launch)
            with self.assertRaises(ModelResponseError) as failed:
                list(actor.events(handle, {}))
            self.assertTrue(actor.retired.wait(2))
            self.assertTrue(failed.exception.before_send)
            self.assertEqual(failed.exception.status, 503)
            self.assertEqual(failed.exception.source, "tui_session_before_model")
            self.assertIn('"reason":"connection_reset"', logs.getvalue())
            self.assertIn('"stage":"startup_direct"', logs.getvalue())
            self.assertNotIn("private-token-fixture", logs.getvalue())
            self.assertFalse(list((Path(folder) / "home/.claude").glob("flower-*-start-error.json")))

    def test_stale_failure_is_removed_before_launch_and_ready_ends_startup_budget(self):
        """旧通知清理后可正常启动，长模型等待继续使用正常预算。@return 无。"""
        def launch(actor, config, terminal):
            self.assertFalse((config / "flower-direct-start-error.json").exists())
            actor.ready.set()
            os.write(terminal, "❯".encode())
        with TemporaryDirectory() as folder, ThreadPoolExecutor(max_workers=1) as pool:
            actor, handle = self.actor(folder, launch)
            path = Path(folder) / "home/.claude/flower-direct-start-error.json"
            path.write_text('{"at":0,"error":"stale"}')
            path.chmod(0o600)
            with patch("tui_session._STARTUP_INITIALIZATION_SECONDS", .2):
                output = pool.submit(list, actor.events(handle, {}))
                self.assertTrue(actor.startup_complete.wait(2))
                time.sleep(.25)
                self.assertFalse(output.done())
                with actor.changed:
                    actor.frame_batch = [b"model-result"]
                    actor.finished = True
                    actor.changed.notify_all()
                self.assertEqual(output.result(2), [b"model-result"])

    def test_native_policy_denial_keeps_actionable_public_reason(self):
        """原 CLI 策略拒绝仍及时结束，并保留组织权限原因。@return 无。"""
        def launch(actor, config, terminal):
            (config / "flower-direct-start-error.json").write_text(json.dumps({
                "at": 1, "error": "Arbitrary-URL egress is disabled by your organization's policy.",
            }))
            (config / "flower-direct-start-error.json").chmod(0o600)

        with TemporaryDirectory() as folder, patch("sys.stderr", new_callable=StringIO) as logs:
            actor, handle = self.actor(folder, launch)
            with self.assertRaises(ModelResponseError) as failed:
                list(actor.events(handle, {}))
            self.assertTrue(actor.retired.wait(2))
            self.assertTrue(failed.exception.before_send)
            self.assertIn("组织策略禁止", json.loads(failed.exception.body)["error"]["message"])
            self.assertIn('"reason":"policy_denied"', logs.getvalue())
            actor.abort()
            self.assertTrue(actor.retired.wait(2))

    def test_missing_ready_uses_native_startup_deadline(self):
        """原生进程存活且缺少 ready 时，由就绪层收口。@return 无。"""
        with TemporaryDirectory() as folder, patch("sys.stderr", new_callable=StringIO) as logs:
            actor, handle = self.actor(folder, lambda *args: None)
            with patch("tui_session._STARTUP_READY_SECONDS", .02), self.assertRaises(ModelResponseError) as failed:
                list(actor.events(handle, {}))
            self.assertTrue(actor.retired.wait(2))
            self.assertTrue(failed.exception.before_send)
            self.assertIn('"stage":"startup_ready"', logs.getvalue())

    def test_running_callback_failure_wakes_current_request_and_ignores_old_notice(self):
        """运行期文件能唤醒已就绪请求，旧预留通知保持原归属。@return 无。"""
        def launch(actor, config, terminal):
            actor.ready.set()
            os.write(terminal, "❯".encode())
        with TemporaryDirectory() as folder, ThreadPoolExecutor(1) as pool:
            with patch("sys.stderr", new_callable=StringIO) as logs:
                actor, handle = self.actor(folder, launch)
                handle.reservation = {**actor.reservation, "reservation_id":"current-reservation"}
                output = pool.submit(list, actor.events(handle, {}))
                self.assertTrue(actor.startup_complete.wait(2))
                path = Path(folder) / 'home/.claude/flower-session-error.json'
                path.write_text(json.dumps({'id':'old-reservation', 'error':'old failure'}))
                path.chmod(0o600)
                actor._observe_control_failure()
                self.assertFalse(actor.dead.is_set())
                path.write_text(json.dumps({'id':actor.control_id,
                    'error':"Couldn't verify your organization's policy for network access from plugins"}))
                with self.assertRaises(ModelResponseError) as failed:
                    output.result(2)
                self.assertTrue(actor.retired.wait(2))
                self.assertTrue(failed.exception.before_send)
                self.assertIn('"stage":"control_session"', logs.getvalue())
                self.assertIn('"reservation_id":"current-reservation"', logs.getvalue())
                self.assertFalse(path.exists())

    def test_stalled_launcher_uses_initialization_consumer_deadline(self):
        """监护线程尚未进入原生就绪循环时，外层初始化消费仍有期限。@return 无。"""
        def launch(actor, config, terminal):
            self.assertTrue(actor.dead.wait(2))
        with TemporaryDirectory() as folder, patch("sys.stderr", new_callable=StringIO) as logs:
            actor, handle = self.actor(folder, launch)
            with patch("tui_session._STARTUP_INITIALIZATION_SECONDS", .02), self.assertRaises(ModelResponseError) as failed:
                list(actor.events(handle, {}))
            self.assertTrue(actor.retired.wait(2))
            self.assertTrue(failed.exception.before_send)
            self.assertIn('"stage":"startup_initialization"', logs.getvalue())

    def test_initialized_event_wait_keeps_120_seconds_and_records_timeout_before_cleanup(self):
        """消费层保留正常事件期限，到期时先记录流错误供退场恢复使用。@return 无。"""
        with TemporaryDirectory() as folder, patch("sys.stderr", new_callable=StringIO) as logs:
            actor, handle = self.actor(folder, lambda *args: None)
            def initialized(command):
                actor.startup_complete.set()
                actor.step.claimed = True
            actor.start = initialized
            with patch.object(actor.changed, "wait_for", return_value=False) as wait_for:
                with self.assertRaises(ModelResponseError) as failed:
                    list(actor.events(handle, {}))
            self.assertEqual(wait_for.call_args.args[1], 120)
            self.assertFalse(failed.exception.before_send)
            self.assertEqual(failed.exception.status, 502)
            self.assertIn('"stage":"stream_wait"', logs.getvalue())
