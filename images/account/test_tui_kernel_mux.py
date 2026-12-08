"""核对账号内热换的临时归属、持久归属与旧进程回收竞争。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
from socket import socketpair
import sys
from tempfile import TemporaryDirectory
import sqlite3
from threading import Barrier, Event, Lock
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "services/orchestrator"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy/flower2api"))
from build_tui_kernel import build
import tui_kernel_mux as mux
from tui_kernel_worker import _allow_private_mod_refresh, _retirable
from tui_source import _Disconnected


class KernelLifecycleTests(unittest.TestCase):
    """覆盖首次发送前后的版本选择及正在换手的旧进程。"""

    def setUp(self):
        """使用私有目录和独立测试进程表。@return 无。"""
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(mux, "OWNERS", directory / "owners.sqlite"))
        self.enterContext(patch.object(mux, "REAP_INTERVAL", 3600))
        self.kernel = self.enterContext(closing(mux.KernelMux(directory / "config")))
        self.kernel.config.write_text("{}")
        self.scope = dict(account_id=1, environment_id="node", generation=1, principal_id=2, session_id="original")

    @unittest.skipUnless(os.geteuid() == 0, "节点与镜像制品需要真实 root 属主")
    def test_platform_hook_change_uses_image_until_a_compatible_hot_selection(self):
        """升级时节点仍选旧核，新请求恢复、在途归属保留，后续兼容热切立即生效。"""
        root = self.kernel.config.parent
        source = root / "images/account"
        hook = source / mux.DIRECT_HOOK
        hook.parent.mkdir(parents=True)
        for name in ("tui_source.py", "tui_session.py", "tui_direct.py", "passthrough.py"):
            (source / name).write_text("# 隔离运行件")
        hook.write_bytes(b"old")
        library = root / "library"
        old = build(root, library / "bundles")
        hook.write_bytes(b"current")
        paired = build(root, root / "image")
        (source / "tui_session.py").write_text("# 管理员的兼容热修")
        hot = build(root, library / "bundles")
        (library / "catalog.json").write_bytes(mux.catalog.canonical(
            {"versions": [old, hot], "default": old, "abi": mux.catalog.ABI}))
        self.enterContext(patch.object(mux.catalog, "ROOT", library))
        self.enterContext(patch.object(mux.catalog, "RELEASE_KERNEL", root / "image" / paired))
        self.addCleanup(mux._compatible_kernel.cache_clear)
        policy = {"release_bundle": "release", "direct_hook_sha256": sha256(b"current").hexdigest()}
        self.kernel.config.write_text(json.dumps({"tui_direct": True, "tui_managed_policy": policy}))
        self.assertEqual(self.kernel._active(), paired)
        self.assertEqual(mux.catalog.selection()["active"], old)
        self.assertEqual(mux.catalog.verify(paired, allow_image=True)[0], root / "image" / paired)
        with self.assertRaises(ValueError):
            mux.catalog.verify(paired)
        mux.record_owner(self.scope, old)
        with self.kernel._route({**self.scope, "continuation_only": True}, paired) as version:
            self.assertEqual(version, old)
        with self.kernel._route({**self.scope, "session_id": "new"}, paired) as version:
            self.assertEqual(version, paired)
        mux.catalog.change("activate", old, hot)
        self.assertEqual(self.kernel._active(), hot)
        mux.catalog.change("rollback", hot, old)
        self.assertEqual(self.kernel._active(), paired)
        self.assertEqual(self.kernel._active({"tui_direct": True, "tui_managed_policy":
            {"direct_hook_sha256": policy["direct_hook_sha256"]}}), old)
        self.assertEqual(self.kernel._active({"tui_direct": True, "tui_managed_policy":
            {**policy, "direct_hook_sha256": sha256(b"other").hexdigest()}}), old)
        (root / "image" / paired / "tui_direct.py").chmod(0o644)
        (root / "image" / paired / "tui_direct.py").write_text("# 内容损坏")
        with self.assertRaisesRegex(ValueError, "摘要不匹配"):
            mux.catalog.verify(paired, allow_image=True)

    def test_overlapping_preparations_then_cancel_and_retry(self):
        """切换前后的并发准备同属一版；全部取消后再试跟随活动版。@return 无。"""
        barrier = Barrier(2, timeout=5)

        def preparing():
            with self.kernel._route(self.scope, "old") as version:
                barrier.wait()
                barrier.wait()
                return version

        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(preparing)
            barrier.wait()
            with self.kernel._route(self.scope, "new") as overlapping:
                self.assertEqual(overlapping, "old")
                barrier.wait()
                self.assertEqual(first.result(), "old")
        with self.kernel._route(self.scope, "new") as retry:
            self.assertEqual(retry, "new")

    def test_only_one_version_can_send_and_cold_connection_reuses_it(self):
        """两份并发写入只有一个版本可投递，宿主重开后仍能找到原版。@return 无。"""
        barrier = Barrier(2, timeout=5)

        def claim(version):
            barrier.wait()
            try:
                mux.record_owner(self.scope, version)
            except ValueError:
                return None
            return version

        with ThreadPoolExecutor(max_workers=2) as pool:
            actual = list(pool.map(claim, ("old", "new")))
        self.assertEqual(actual.count(None), 1)
        owner, = filter(None, actual)
        mux.record_owner(self.scope, owner)
        with closing(mux.KernelMux(self.kernel.config)) as reopened:
            with reopened._route(self.scope, "other") as version:
                self.assertEqual(version, owner)
            with reopened._route({**self.scope, "principal_id": 3}, "other") as version:
                self.assertEqual(version, "other")

    def test_idle_session_moves_without_moving_an_outstanding_tool(self):
        """活动工具、后台派工和同轮准备保留原核，回执真正结束后原 ID 的新问跟随选择。@return 无。"""
        fresh = {**self.scope, "continuation_only": False}
        scope = tuple(self.scope[k] for k in mux.FIELDS)
        actor = mux.record_owner(fresh, "old", scope)
        receipts = mux.OWNERS.parent / "tui-reconnect/receipts.db"
        receipts.parent.mkdir()
        with closing(sqlite3.connect(receipts)) as db, db:
            db.execute("CREATE TABLE receipts(actor TEXT, expires REAL, revision TEXT)")
            db.execute("INSERT INTO receipts VALUES(?, 9e10, 'revision')", (actor,))
        self.enterContext(patch.object(mux.catalog, "selection", return_value={"active": "new"}))
        old = self.kernel.workers["old"] = Mock(users=0, serial=0)
        old.process.poll.return_value = None
        old.scope_busy.return_value = False
        with self.kernel._route(fresh, "new") as result:
            self.assertEqual(result, "old")
        mux.record_completion(actor, "revision")
        old.scope_busy.return_value = True
        with self.kernel._route(fresh, "new") as result:
            self.assertEqual(result, "old")
        old.scope_busy.return_value = False
        with self.kernel._route({**fresh, "continuation_only": True}, "new") as result:
            self.assertEqual(result, "old")
            with self.kernel._route(fresh, "new") as concurrent:
                self.assertEqual(concurrent, "old")
        with self.kernel._route({**fresh, "agent_hint": "agentA"}, "new") as result:
            self.assertEqual(result, "old")
        with self.kernel._route(fresh, "new") as result:
            self.assertEqual(result, "new")
            mux.record_owner(fresh, "new", scope)
        with self.assertRaises(ValueError):
            mux.record_owner(fresh, "old", scope)

    def test_stale_idle_probe_cannot_close_reused_worker(self):
        """空闲采样与新连接交错时保留旧进程，最后一次稳定采样才回收。@return 无。"""
        old = Mock(version="old", users=0, serial=0)
        old.process.poll.return_value = None
        self.kernel.workers["old"] = old
        self.enterContext(patch.object(mux.catalog, "selection", return_value={"active": "new"}))
        with self.kernel._lease("old", None):
            self.kernel._reap()
        old.retirable.assert_not_called()

        def reused_while_probing():
            with self.kernel._lease("old", None):
                return True

        old.retirable.side_effect = reused_while_probing
        self.kernel._reap()
        old.close.assert_not_called()
        old.retirable.side_effect = None
        old.retirable.return_value = True
        self.kernel._reap()
        old.close.assert_called_once()
        self.assertNotIn("old", self.kernel.workers)

    def test_interrupted_receipt_can_move_after_its_worker_exits(self):
        """同会话的多条回执均已退场且可供核对时，允许新核接续。@return 无。"""
        request = {**self.scope, "continuation_only": True}
        scope = tuple(self.scope[key] for key in mux.FIELDS)
        mux.record_owner(request, "old", scope)
        checkpoints = self.kernel.checkpoints
        tool = {"type": "tool_use", "id": "bash_fixture", "name": "Bash", "input": {"command": "true"}}
        revision = checkpoints.offer(scope, "storage", "history", [tool], 60)
        self.assertTrue(checkpoints.submit(scope, revision, "original-request", False))
        self.enterContext(patch.object(mux.catalog, "selection", return_value={"active": "new"}))
        old = self.kernel.workers["old"] = Mock(users=0, serial=0)
        old.process.poll.return_value = None
        old.scope_busy.return_value = False
        candidate = Mock()
        candidate.supports_interrupted_receipt_handoff.return_value = True

        with self.kernel._route(request, "new", history_worker=candidate) as version:
            self.assertEqual(version, "old")
        checkpoints.new_tool(scope, revision)
        old.scope_busy.return_value = True
        with self.kernel._route(request, "new", history_worker=candidate) as version:
            self.assertEqual(version, "old")
        old.scope_busy.return_value = False
        candidate.supports_interrupted_receipt_handoff.return_value = False
        with self.kernel._route(request, "new", history_worker=candidate) as version:
            self.assertEqual(version, "old")
        candidate.supports_interrupted_receipt_handoff.return_value = True
        for ineligible in ({**request, "agent_hint": "child"}, {**request, "receipt_generation": 1}):
            with self.kernel._route(ineligible, "new", history_worker=candidate) as version:
                self.assertEqual(version, "old")

        other = (*scope, "other-actor")
        mux.record_owner(request, "old", other)
        other_tool = {**tool, "id": "earlier_bash"}
        other_revision = checkpoints.offer(other, "other-storage", "earlier-history", [other_tool], 60)
        with self.kernel._route(request, "new", history_worker=candidate) as version:
            self.assertEqual(version, "old")
        self.assertTrue(checkpoints.submit(other, other_revision, "earlier-request", False))
        checkpoints.new_tool(other, other_revision)
        original = checkpoints.find(scope, for_fork=True)
        earlier = checkpoints.find(other, for_fork=True)
        with self.kernel._route(request, "new", history_worker=candidate) as version:
            self.assertEqual(version, "new")
            with self.kernel._route(request, "new") as concurrent:
                self.assertEqual(concurrent, "new")
        self.assertEqual(checkpoints.find(scope, for_fork=True), original)
        self.assertEqual(checkpoints.find(other, for_fork=True), earlier)
        with self.kernel._route(request, "new") as version:
            self.assertEqual(version, "new")

    def test_driver_requires_no_connections_sessions_or_background_grants(self):
        """等待工具和未过期的后台启动授权都保持归属进程。@return 无。"""
        driver = SimpleNamespace(lock=Lock(), idle=Mock(return_value=False), background_agents={})
        source = SimpleNamespace(lock=Lock(), connections=1, driver=driver)
        self.assertFalse(_retirable(source))
        driver.idle.assert_not_called()
        source.connections = 0
        self.assertFalse(_retirable(source))
        driver.idle.return_value = True
        grant = SimpleNamespace(until=monotonic() + 60)
        driver.background_agents["child"] = grant
        self.assertFalse(_retirable(source))
        grant.until = monotonic() - 1
        self.assertTrue(_retirable(source))

    def _watch_active(self, resident=mux._ACTIVE_WORKER_RSS + 1):
        worker = Mock(version="active", users=0, serial=0, idle_since=None)
        worker.process.poll.return_value = None
        worker.retirable.return_value = True
        self.kernel.workers["active"] = worker
        self.enterContext(patch.object(mux.catalog, "selection", return_value={"active": "active"}))
        rss = self.enterContext(patch.object(mux, "_resident_bytes", return_value=resident))
        clock = self.enterContext(patch.object(mux, "monotonic", return_value=10))
        return worker, rss, clock

    def test_sender_pressure_releases_idle_worker_before_business_lease(self):
        """实际内存压力保留普通准入，完整空闲的高 RSS 进程先退出。@return 无。"""
        worker, _, _ = self._watch_active(300 * 1024**2)
        self.kernel._reap()
        self.assertEqual(worker.idle_since, 10)
        worker.close.assert_not_called()
        fresh = Mock(version="active", users=0, serial=0, idle_since=None)
        fresh.process.poll.return_value = None

        with patch.object(mux, "tui_sender_memory_pressure", return_value=True) as pressure:
            self.assertTrue(self.kernel._recover_sender_pressure("active", None, Event()))
        self.assertEqual(pressure.call_count, 2)
        with patch.object(mux, "Worker", return_value=fresh):
            with self.kernel._lease("active", None) as obtained:
                self.assertIs(obtained, fresh)
                worker.close.assert_called_once()

    def test_sender_pressure_skips_unknown_or_recovered_resources(self):
        """低驻留、未知样本、压力消退和探测超时保持原 worker。@return 无。"""
        worker, rss, _ = self._watch_active(300 * 1024**2)
        for resident, samples, probe, checks in (
            (None, [True], True, 0),
            (mux.TUI_PROCESS_MEMORY, [True], True, 0),
            (300 * 1024**2, [False], True, 0),
            (300 * 1024**2, [PermissionError()], True, 0),
            (300 * 1024**2, [True], TimeoutError(), 1),
            (300 * 1024**2, [True, False], True, 1),
        ):
            with self.subTest(resident=resident, samples=samples, probe=probe):
                rss.return_value = resident
                worker.retirable.reset_mock()
                worker.retirable.side_effect = [probe]
                with patch.object(mux, "tui_sender_memory_pressure", side_effect=samples):
                    self.assertFalse(self.kernel._recover_sender_pressure("active", None, Event()))
                self.assertEqual(worker.retirable.call_count, checks)
                worker.close.assert_not_called()
                self.assertIs(self.kernel.workers["active"], worker)

    def test_sender_pressure_keeps_active_connections_tool_and_agent(self):
        """压力回收仍需宿主无租约和 worker 的完整空闲证明。@return 无。"""
        worker, _, _ = self._watch_active(300 * 1024**2)
        driver = SimpleNamespace(lock=Lock(), idle=Mock(return_value=False), background_agents={})
        source = SimpleNamespace(lock=Lock(), connections=0, driver=driver)
        worker.retirable.side_effect = lambda: _retirable(source)
        with patch.object(mux, "tui_sender_memory_pressure", return_value=True):
            with self.kernel._lease("active", None, business=False):
                self.assertFalse(self.kernel._recover_sender_pressure("active", None, Event()))
                worker.retirable.assert_not_called()
            self.assertFalse(self.kernel._recover_sender_pressure("active", None, Event()))
            driver.idle.return_value = True
            driver.background_agents["child"] = SimpleNamespace(until=monotonic() + 60)
            self.assertFalse(self.kernel._recover_sender_pressure("active", None, Event()))
        worker.close.assert_not_called()

    def test_sender_pressure_revalidates_epoch_leases_and_disconnect(self):
        """在探测期间换代、新租约或发送端断开都会撤销旧证明。@return 无。"""
        worker, _, _ = self._watch_active(300 * 1024**2)
        for action in ("换代", "新租约", "断开"):
            with self.subTest(action=action), patch.object(mux, "tui_sender_memory_pressure", return_value=True):
                peer, source = socketpair()
                with peer, source:
                    cancel = _Disconnected(source)
                    def changed():
                        if action == "换代":
                            with self.kernel.lock:
                                self.kernel.epoch = ("new",)
                        elif action == "新租约":
                            with self.kernel._lease("active", None):
                                pass
                        else:
                            peer.close()
                        return True

                    worker.retirable.side_effect = changed
                    self.assertFalse(self.kernel._recover_sender_pressure("active", None, cancel))
                    if action != "新租约":
                        with self.assertRaises(EOFError):
                            with self.kernel._lease("active", None, cancel=cancel):
                                self.fail("失效的绑定不能取得租约")
                self.kernel.epoch = None
                worker.close.assert_not_called()

    def test_concurrent_sender_pressure_shares_actual_retirement(self):
        """并发都能看见内存压力，实际只关闭一次并等清理后才创建。@return 无。"""
        worker, _, _ = self._watch_active(300 * 1024**2)
        barrier = Barrier(2, timeout=5)
        close_started, allow_exit = Event(), Event()
        fresh = Mock(version="active", users=0, serial=0, idle_since=None)
        fresh.process.poll.return_value = None

        def probe():
            barrier.wait()
            return True

        def finish():
            close_started.set()
            self.assertTrue(allow_exit.wait(5))

        def prepare():
            recovered = self.kernel._recover_sender_pressure("active", None, Event())
            with self.kernel._lease("active", None) as obtained:
                return recovered, obtained

        def wait_status(cancel):
            with self.kernel._lease("active", None, business=False, cancel=cancel):
                self.fail("已经断开的状态查询不能建立替代进程")

        worker.retirable.side_effect = probe
        worker.close.side_effect = finish
        with (patch.object(mux, "tui_sender_memory_pressure", return_value=True),
              patch.object(mux, "Worker", return_value=fresh) as launch,
              ThreadPoolExecutor(max_workers=3) as pool):
            requests = [pool.submit(prepare) for _ in range(2)]
            try:
                self.assertTrue(close_started.wait(5))
                cancel = Event()
                observing = Event()

                def disconnected():
                    observing.set()
                    return cancel.is_set()

                status = pool.submit(wait_status, SimpleNamespace(is_set=disconnected))
                self.assertTrue(observing.wait(2))
                cancel.set()
                with self.assertRaises(EOFError):
                    status.result(timeout=2)
                launch.assert_not_called()
            finally:
                allow_exit.set()
            actual = [request.result(timeout=5) for request in requests]
            self.assertCountEqual(actual, [(False, fresh), (True, fresh)])
            launch.assert_called_once()
        worker.close.assert_called_once()

    def test_oversized_idle_active_worker_is_rebuilt_on_next_lease(self):
        """活动版本满 120 秒才退出，随后租约按原版本建立新进程。@return 无。"""
        worker, _, clock = self._watch_active()
        self.kernel._reap()
        self.assertEqual(worker.idle_since, 10)
        clock.return_value = 129.999
        self.kernel._reap()
        worker.close.assert_not_called()
        clock.return_value = 130
        self.kernel._reap()
        worker.close.assert_called_once()
        self.assertNotIn("active", self.kernel.workers)

        fresh = Mock(version="active", users=0, serial=0, idle_since=None)
        fresh.process.poll.return_value = None
        with patch.object(mux, "Worker", return_value=fresh) as launch:
            with self.kernel._lease("active", None) as obtained:
                self.assertIs(obtained, fresh)
                self.assertEqual(fresh.users, 1)
            launch.assert_called_once_with("active", self.kernel.config, self.kernel.budget)
        self.assertEqual(fresh.users, 0)

    def test_rss_must_exceed_one_gib_and_idle_age_is_independent(self):
        """低 RSS 和正好 1 GiB 均保留，空闲足够久时跨过阈值即可回收。@return 无。"""
        worker, rss, clock = self._watch_active(1024**3 - 1)
        self.kernel._reap()
        rss.return_value = 1024**3
        clock.return_value = 135
        self.kernel._reap()
        worker.close.assert_not_called()
        self.assertEqual(worker.idle_since, 10)
        rss.return_value += 1
        self.kernel._reap()
        worker.close.assert_called_once()

    def test_tool_and_background_grant_prevent_idle_age_until_both_end(self):
        """工具等待和有效后台授权均跨过 120 秒，完整空闲从授权过期后起算。@return 无。"""
        worker, _, clock = self._watch_active()
        self.enterContext(patch("tui_kernel_worker.monotonic", clock))
        driver = SimpleNamespace(lock=Lock(), idle=Mock(return_value=False),
                                 background_agents={"child": SimpleNamespace(until=260)})
        source = SimpleNamespace(lock=Lock(), connections=0, driver=driver)
        worker.retirable.side_effect = lambda: _retirable(source)

        for now in (10, 130):
            clock.return_value = now
            self.kernel._reap()
            self.assertIsNone(worker.idle_since)
        driver.idle.return_value = True
        for now in (135, 255):
            clock.return_value = now
            self.kernel._reap()
            self.assertIsNone(worker.idle_since)
        clock.return_value = 260
        self.kernel._reap()
        self.assertEqual(worker.idle_since, 260)
        clock.return_value = 379.999
        self.kernel._reap()
        worker.close.assert_not_called()
        clock.return_value = 380
        self.kernel._reap()
        worker.close.assert_called_once()

    def test_unknown_rss_busy_or_failed_idle_proofs_restart_the_clock(self):
        """RSS 未知、仍有业务或探测失败分别清除连续空闲证明。@return 无。"""
        for failure in ("rss", "busy", "probe"):
            with self.subTest(failure=failure):
                worker, rss, clock = self._watch_active()
                self.kernel._reap()
                clock.return_value = 130
                if failure == "rss":
                    rss.return_value = None
                elif failure == "busy":
                    worker.retirable.return_value = False
                else:
                    worker.retirable.side_effect = TimeoutError()
                self.kernel._reap()
                worker.close.assert_not_called()
                self.assertIsNone(worker.idle_since)
                rss.return_value = mux._ACTIVE_WORKER_RSS + 1
                worker.retirable.return_value = True
                worker.retirable.side_effect = None
                self.kernel._reap()
                self.assertEqual(worker.idle_since, 130)
                clock.return_value = 249.999
                self.kernel._reap()
                worker.close.assert_not_called()
                clock.return_value = 250
                self.kernel._reap()
                worker.close.assert_called_once()

    def test_read_only_leases_postpone_reap_and_keep_business_idle_age(self):
        """状态和归属观察在途或交错时推迟当次回收，已取得的空闲年龄继续有效。@return 无。"""
        worker, _, clock = self._watch_active()
        self.kernel._reap()
        for now in (20, 60, 95, 130):
            clock.return_value = now
            with self.kernel._lease("active", None, business=False):
                self.kernel._reap()
            self.assertEqual(worker.idle_since, 10)
        worker.close.assert_not_called()

        def observed_during_probe():
            with self.kernel._lease("active", None, existing_only=True, business=False):
                return True

        worker.retirable.side_effect = observed_during_probe
        clock.return_value = 135
        self.kernel._reap()
        worker.close.assert_not_called()
        self.assertEqual(worker.idle_since, 10)
        worker.retirable.side_effect = None
        clock.return_value = 140
        self.kernel._reap()
        worker.close.assert_called_once()

    def test_active_worker_idle_probe_is_invalidated_by_new_request(self):
        """新请求即使已结束也使旧空闲证明失效，防止丢失刚建立的工具状态。@return 无。"""
        worker, _, clock = self._watch_active()
        self.kernel._reap()
        clock.return_value = 125
        with self.kernel._lease("active", None):
            self.kernel._reap()
        self.assertIsNone(worker.idle_since)
        clock.return_value = 130
        self.kernel._reap()

        def reused():
            with self.kernel._lease("active", None):
                return True

        worker.retirable.side_effect = reused
        clock.return_value = 250
        self.kernel._reap()
        worker.close.assert_not_called()
        self.assertIs(self.kernel.workers["active"], worker)
        self.assertIsNone(worker.idle_since)
        worker.retirable.side_effect = None
        clock.return_value = 255
        self.kernel._reap()
        clock.return_value = 370
        self.kernel._reap()
        worker.close.assert_not_called()
        clock.return_value = 375
        self.kernel._reap()
        worker.close.assert_called_once()


    def test_refreshes_only_single_owned_private_mod_files(self):
        """冷起可重装旧 0444 副本；链接和未登记文件不能成为写入目标。@return 无。"""
        root = self.kernel.config.parent
        private = root / "mod"
        hooks = private / "hooks"
        hooks.mkdir(parents=True)
        installed = hooks / "session.js"
        installed.write_bytes(b"old")
        untouched = hooks / "binding.js"
        untouched.write_bytes(b"private")
        for path in (installed, untouched):
            path.chmod(0o444)
        _allow_private_mod_refresh(private, ("hooks/session.js", "hooks/missing.js", ".claude-plugin/plugin.json"))
        self.assertEqual(installed.stat().st_mode & 0o777, 0o600)
        self.assertEqual(untouched.stat().st_mode & 0o777, 0o444)
        os.link(untouched, hooks / "hardlink")
        with self.assertRaises(ValueError):
            _allow_private_mod_refresh(private, ("hooks/hardlink",))
        (hooks / "symlink").symlink_to(untouched)
        with self.assertRaises(OSError):
            _allow_private_mod_refresh(private, ("hooks/symlink",))
        self.assertEqual(untouched.stat().st_mode & 0o777, 0o444)
