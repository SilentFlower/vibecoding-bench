"""核对账号内热换的临时归属、持久归属与旧进程回收竞争。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import sqlite3
from threading import Barrier, Lock
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "services/orchestrator"))
import tui_kernel_mux as mux
from tui_kernel_worker import _allow_private_mod_refresh, _retirable


class KernelLifecycleTests(unittest.TestCase):
    """覆盖首次发送前后的版本选择及正在换手的旧进程。"""

    def setUp(self):
        """使用私有目录和独立测试进程表。@return 无。"""
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(mux, "OWNERS", directory / "owners.sqlite"))
        self.enterContext(patch.object(mux, "REAP_INTERVAL", 3600))
        self.kernel = self.enterContext(closing(mux.KernelMux(directory / "config")))
        self.scope = dict(account_id=1, environment_id="node", generation=1, principal_id=2, session_id="original")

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
