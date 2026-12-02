"""核对账号内热换的临时归属、持久归属与旧进程回收竞争。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import json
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
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy/flower2api"))
from build_tui_kernel import build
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
        self.kernel.config.write_text("{}")
        self.scope = dict(account_id=1, environment_id="node", generation=1, principal_id=2, session_id="original")

    @unittest.skipUnless(os.geteuid() == 0, "节点与镜像制品需要真实 root 属主")
    def test_platform_hook_change_uses_image_until_a_compatible_hot_selection(self):
        """升级时节点仍选旧核，新请求恢复、在途归属保留，后续兼容热切立即生效。"""
        root = self.kernel.config.parent
        source = root / "images/account"
        hook = source / mux.DIRECT_HOOK
        hook.parent.mkdir(parents=True)
        for name in ("tui_source.py", "tui_session.py", "tui_direct.py"):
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

    def test_oversized_idle_active_worker_is_rebuilt_on_next_lease(self):
        """活动版本在完整空闲后归还超额驻留，下一租约仍按原版本建立新进程。@return 无。"""
        worker = Mock(version="active", users=0, serial=0)
        worker.process.poll.return_value = None
        worker.retirable.return_value = True
        self.kernel.workers["active"] = worker
        fresh = Mock(version="active", users=0, serial=0)
        fresh.process.poll.return_value = None
        with patch.object(mux.catalog, "selection", return_value={"active": "active"}), \
                patch.object(mux, "_resident_bytes", return_value=mux.TUI_PROCESS_MEMORY + 1):
            self.kernel._reap()
        worker.close.assert_called_once()
        self.assertNotIn("active", self.kernel.workers)
        with patch.object(mux, "Worker", return_value=fresh) as launch:
            with self.kernel._lease("active", None) as obtained:
                self.assertIs(obtained, fresh)
                self.assertEqual(fresh.users, 1)
            launch.assert_called_once_with("active", self.kernel.config, self.kernel.budget)
        self.assertEqual(fresh.users, 0)

    def test_active_worker_keeps_small_unknown_or_busy_residency(self):
        """正常驻留、观察失败及仍有工具／后台授权的活动进程继续服务。@return 无。"""
        for resident, idle in ((mux.TUI_PROCESS_MEMORY, True), (None, True),
                               (mux.TUI_PROCESS_MEMORY + 1, False)):
            worker = Mock(version="active", users=0, serial=0)
            worker.process.poll.return_value = None
            worker.retirable.return_value = idle
            self.kernel.workers["active"] = worker
            with self.subTest(resident=resident, idle=idle), \
                    patch.object(mux.catalog, "selection", return_value={"active": "active"}), \
                    patch.object(mux, "_resident_bytes", return_value=resident):
                self.kernel._reap()
            worker.close.assert_not_called()
            self.assertIs(self.kernel.workers["active"], worker)

    def test_active_worker_idle_probe_is_invalidated_by_new_request(self):
        """新请求即使已结束也使旧空闲证明失效，防止丢失刚建立的工具状态。@return 无。"""
        worker = Mock(version="active", users=0, serial=0)
        worker.process.poll.return_value = None
        self.kernel.workers["active"] = worker

        def reused():
            with self.kernel._lease("active", None):
                return True

        worker.retirable.side_effect = reused
        with patch.object(mux.catalog, "selection", return_value={"active": "active"}), \
                patch.object(mux, "_resident_bytes", return_value=mux.TUI_PROCESS_MEMORY + 1):
            self.kernel._reap()
        worker.close.assert_not_called()
        self.assertIs(self.kernel.workers["active"], worker)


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
