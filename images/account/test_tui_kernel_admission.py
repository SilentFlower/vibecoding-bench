"""在两个内核的原版会话驱动之间验证账号队列、占位及取消。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "services/orchestrator"))
from tui_capacity import TuiCapacity
from tui_kernel_admission import coordinated_driver, initialize
from tui_session import SessionDriver


class SharedAdmissionTests(unittest.TestCase):
    """同账号旧版、新版使用同一份宿主准入表。"""

    def setUp(self):
        """创建两个内容版本各自的驱动。@return 无。"""
        folder = self.enterContext(TemporaryDirectory())
        path = Path(folder) / "budget"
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
