"""在两个内核的原版会话驱动之间验证账号队列、占位及取消。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "services/orchestrator"))
from tui_capacity import TuiCapacity, TuiProcessRoom
from tui_kernel_admission import coordinated_driver, initialize
from tui_reconnect import digest
from tui_session import SessionDriver
import test_tui_session as fixture


class SharedAdmissionTests(unittest.TestCase):
    """同账号旧版、新版使用同一份宿主准入表。"""

    def setUp(self):
        """创建两个内容版本各自的驱动。@return 无。"""
        folder = self.enterContext(TemporaryDirectory())
        self.root = Path(folder)
        path = self.root / "budget"
        initialize(path)

        def start(version):
            physical = TuiCapacity(3, budget_bytes=3, fixed_reserve_bytes=0, per_process_reserve_bytes=1, max_waiters=3)
            driver = coordinated_driver(SessionDriver, path, version)
            return self.enterContext(closing(driver({"max_reservations": 4}, object(), capacity=physical)))

        self.old, self.new = start("old"), start("new")
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=3))

    def _prepare(self, driver, session, cancel=None):
        body = {"model": "fixture", "max_tokens": 128, "messages": [{"role": "user", "content": session}]}
        reservation = {"account_id": 1, "environment_id": "node", "generation": 1, "principal_id": 1,
                       "session_id": session, "continuation_only": False, "deadline_unix_ms": (time.time() + 3) * 1000}
        return driver.prepare(reservation, json.dumps(body).encode(), cancel_event=cancel)

    def _queued(self, size):
        deadline = time.monotonic() + 1.5
        while self.new.capacity.snapshot().waiting != size:
            if time.monotonic() >= deadline:
                self.fail("账号队列没有抵达预期位置")
            time.sleep(.01)

    def test_cross_version_fifo_and_reserved_physical_slot(self):
        """两个普通位已满，第三个物理位保留。释放一个时全账号先来的新版先行。@return 无。"""
        one = self.enterContext(closing(self._prepare(self.old, "old-a")))
        two = self.enterContext(closing(self._prepare(self.old, "old-b")))
        first = self.pool.submit(self._prepare, self.new, "new-first")
        self._queued(1)
        second = self.pool.submit(self._prepare, self.old, "old-second")
        self._queued(2)
        self.assertEqual(self.new.capacity.snapshot().in_use, 2)
        one.close()
        self.enterContext(closing(first.result(timeout=1)))
        self.assertFalse(second.done())
        two.close()
        self.enterContext(closing(second.result(timeout=1)))
        self.assertEqual(self.old.capacity.snapshot().waiting, 0)

    def test_cancelling_new_version_waiter_keeps_live_old_slots(self):
        """新版排队断线归还队位；旧版的两个 actor 继续持有物理位。@return 无。"""
        self.enterContext(closing(self._prepare(self.old, "old-a")))
        one = self.enterContext(closing(self._prepare(self.old, "old-b")))
        cancel = Event()
        waiting = self.pool.submit(self._prepare, self.new, "cancelled", cancel)
        self._queued(1)
        cancel.set()
        with self.assertRaises(TimeoutError):
            waiting.result(timeout=1)
        self.assertEqual(self.old.capacity.snapshot().waiting, 0)
        self.assertEqual(self.new.capacity.snapshot().in_use, 2)
        one.close()
        self.enterContext(closing(self._prepare(self.new, "retry")))
        self.assertEqual(self.new.capacity.snapshot().in_use, 2)

    def test_new_worker_reclaims_one_old_ordinary_slot(self):
        """普通位用尽时旧核为新版让位，受认领兄弟与已交付原组保持可用。@return 无。"""
        active = self.enterContext(closing(self._prepare(self.old, "still-executing")))
        old = self._prepare(self.old, "old-read")
        actor = fixture.SessionTests._offered(old, {"id": "original-read", "name": "Read",
                                                    "type": "tool_use", "input": {}})
        actor.cold_history = SimpleNamespace(receipt_boundary=lambda: {})
        actor.parked_at -= 75
        waiting = self.pool.submit(self._prepare, self.new, "new-ordinary")
        self._queued(1)
        self.assertTrue(actor.dead.wait(1))
        capacity = self.new.capacity.snapshot()
        self.assertEqual((capacity.in_use, capacity.ordinary, capacity.limit), (2, 2, 3))
        self.assertFalse(waiting.done())
        self.assertFalse(active.actor.dead.is_set())
        self.old._retire(actor)
        self.enterContext(closing(waiting.result(timeout=1)))
        group = digest(["original-read"])
        self.assertTrue(self.old.checkpoints.parked(actor.identity[:5], group))
        self.assertTrue(self.old.checkpoints.submit(actor.identity, actor.receipt_revision, "late", True))
        self.assertFalse(self.old.checkpoints.submit(actor.identity, actor.receipt_revision, "late", True))

    def test_pending_start_consumes_pid_headroom_across_kernel_versions(self):
        """旧核尚在启动时新版排队，确认启动后旧核仍驻留。@return 无。"""
        meminfo = self.root / "meminfo"
        meminfo.write_text("MemTotal: 8388608 kB\nMemAvailable: 8388608 kB\n")
        (self.root / "pids.max").write_text("256")
        (self.root / "pids.current").write_text("190")
        for driver in (self.old, self.new):
            driver.room = TuiProcessRoom(meminfo=meminfo, cgroup=self.root,
                                         directory=self.root / "no-node-locks", configured=3)
        old = self.enterContext(closing(self._prepare(self.old, "starting-old")))
        waiting = self.pool.submit(self._prepare, self.new, "wait-for-old-start")
        self._queued(1)
        self.assertFalse(waiting.done())
        old.actor.room_lease.startup_finished()
        child = self.enterContext(closing(waiting.result(timeout=1)))
        self.assertEqual(self.old.capacity.snapshot().in_use, 2)
        self.assertFalse(old.actor.dead.is_set())
        self.assertFalse(child.actor.dead.is_set())
        old.close()
        successor = self.pool.submit(self._prepare, self.old, "wait-for-new-start")
        self._queued(1)
        child.close()
        self.enterContext(closing(successor.result(timeout=1)))
        self.assertEqual(self.new.capacity.snapshot().in_use, 1)
