"""验证 V2 的显式 RAM 预算、并发队列与进程名额生命周期。"""

from concurrent.futures import ThreadPoolExecutor
from fcntl import LOCK_EX, flock
from pathlib import Path
from os import O_DIRECTORY, O_RDONLY, close, open as open_fd, umask
from stat import S_IMODE
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from time import monotonic, sleep
import unittest

from tui_capacity import (
    TUI_PROCESS_MEMORY, TuiCapacity, TuiCapacityError, TuiCapacitySnapshot,
    TuiProcessRoom, provision_tui_room, tui_configured_processes, tui_process_override, tui_sender_memory_pressure,
)


class TuiCapacityTests(unittest.TestCase):
    """在多个真实线程中覆盖名额占用和等待清理。"""

    def _capacity(self, *, concurrency=1, budget=1100, reserve=100, process=250, waiters=2):
        return TuiCapacity(
            concurrency,
            budget_bytes=budget,
            fixed_reserve_bytes=reserve,
            per_process_reserve_bytes=process,
            max_waiters=waiters,
        )

    def _wait_for_queue(self, capacity, size):
        deadline = monotonic() + 2
        while capacity.snapshot().waiting != size and monotonic() < deadline:
            sleep(0.001)
        self.assertEqual(capacity.snapshot().waiting, size)

    def _expect(self, code, fn, *args, **kwargs):
        with self.assertRaises(TuiCapacityError) as raised:
            fn(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)

    def test_limit_uses_both_concurrency_and_whole_memory_slots(self):
        """验证取小值、按字节向下取整和固定保留。@return 无。"""
        for concurrency, budget, limit in ((3, 1500, 3), (9, 1099, 3), (9, 1100, 4), (9, 350, 1)):
            with self.subTest(concurrency=concurrency, budget=budget):
                capacity = self._capacity(concurrency=concurrency, budget=budget)
                slots = [capacity.acquire(timeout=0) for _ in range(limit)]
                self.assertEqual(capacity.snapshot(), TuiCapacitySnapshot(limit, limit, 0))
                self._expect("capacity_busy", capacity.acquire, timeout=0)
                for slot in slots:
                    slot.release_after_close()
                self.assertEqual(capacity.snapshot(), TuiCapacitySnapshot(limit, 0, 0))

    def test_process_formula_override_and_node_pressure(self):
        """以原始并发算默认值，两个账号共享真实节点锁与启动余量。@return 无。"""
        self.assertEqual(tui_configured_processes(4, None), 10)
        self.assertEqual(tui_configured_processes(40, None), 82)
        override = tui_process_override({"V3_TUI_MAX_CLI_PROCESSES": "7"})
        self.assertEqual(tui_configured_processes(4, override), 7)
        with TemporaryDirectory() as folder:
            root = Path(folder)
            meminfo, directory = root / "meminfo", root / "room"
            meminfo.write_text("MemTotal: 8388608 kB\nMemAvailable: 1048576 kB\n")
            provision_tui_room(directory, 31)
            first = TuiProcessRoom(meminfo=meminfo, cgroup=root, directory=directory, configured=10)
            second = TuiProcessRoom(meminfo=meminfo, cgroup=root, directory=directory, configured=7)
            self.assertEqual((first.limit, second.limit), (10, 7))
            leases = [actor.take()[0] for actor in (first, first, second)]
            try:
                self.assertTrue(all(leases))
                self.assertEqual(second.take(), (None, "node_starting"))
                for lease in leases:
                    lease.startup_finished()
                # 三个旧进程仍占驻留位，已归还的启动份额不再扣减 1 GiB 内存。
                replacement, reason = second.take()
                self.assertIsNone(reason)
                self.assertIsNotNone(replacement)
                replacement.release_after_close()
                descriptor = open_fd(directory, O_RDONLY | O_DIRECTORY)
                try:
                    flock(descriptor, LOCK_EX)
                    self.assertEqual(second.take(), (None, "node_lock_busy"))
                finally:
                    close(descriptor)
                replacement, reason = second.take()
                self.assertIsNone(reason)
                replacement.release_after_close()
                (root / "memory.high").write_text(str(4 * TUI_PROCESS_MEMORY))
                (root / "memory.current").write_text(str(4 * TUI_PROCESS_MEMORY))
                bounded = TuiProcessRoom(meminfo=meminfo, cgroup=root, directory=directory, configured=10)
                self.assertEqual(bounded.limit, 3)
                self.assertEqual(bounded.take(), (None, "sender_memory"))
            finally:
                for lease in leases:
                    if lease is not None:
                        lease.release_after_close()

    def test_sender_memory_pressure_matches_the_single_start_gate(self):
        """两类 cgroup 上限、启动份额等值边界和未知占用均与准入一致。@return 无。"""
        with TemporaryDirectory() as folder:
            root = Path(folder)
            meminfo = root / "meminfo"
            meminfo.write_text("MemTotal: 8388608 kB\nMemAvailable: 8388608 kB\n")
            maximum, high, current = (root / name for name in ("memory.max", "memory.high", "memory.current"))
            units = TUI_PROCESS_MEMORY
            for hard, soft in ((str(2 * units), "max"), (str(4 * units), str(2 * units)), ("max", str(2 * units))):
                maximum.write_text(hard)
                high.write_text(soft)
                room = TuiProcessRoom(meminfo=meminfo, cgroup=root, directory=root / "room", configured=4)
                for value, shortage in ((str(units), False), (str(units + 1), True), ("未知", False)):
                    with self.subTest(hard=hard, soft=soft, value=value):
                        current.write_text(value)
                        self.assertIs(tui_sender_memory_pressure(root), shortage)
                        self.assertEqual(room.limit, 1)
                        lease, reason = room.take()
                        self.assertEqual(reason, "sender_memory" if shortage else None)
                        if lease is not None:
                            lease.release_after_close()
            for ceiling in maximum, high:
                ceiling.write_text("max")
            current.write_text(str(3 * units))
            self.assertFalse(tui_sender_memory_pressure(root))

    def test_provision_tui_room_keeps_locks_readable_under_ssh_umask(self):
        """核对 SSH 节点限制掩码下新建和修复共享空锁。@return 无。"""
        with TemporaryDirectory() as folder:
            directory = Path(folder) / "room"
            expected = {"0": 0o444, "start-0": 0o444, "1": 0o444, "start-1": 0o444}
            previous = umask(0o077)
            try:
                for existing in (False, True):
                    with self.subTest(existing=existing):
                        if existing:
                            directory.chmod(0o700)
                            for name in expected:
                                (directory / name).chmod(0o400)
                        provision_tui_room(directory, 2)
                        self.assertEqual(S_IMODE(directory.stat().st_mode), 0o755)
                        self.assertEqual({path.name: S_IMODE(path.stat().st_mode)
                                          for path in directory.iterdir()}, expected)
            finally:
                umask(previous)

    def test_provision_tui_room_preserves_private_nonempty_file(self):
        """避免把共享目录内的异常非空文件设为公开锁。@return 无。"""
        with TemporaryDirectory() as folder:
            directory = Path(folder) / "room"
            directory.mkdir(mode=0o700)
            path = directory / "0"
            path.write_text("local configuration")
            path.chmod(0o400)
            with self.assertRaisesRegex(ValueError, "容量槽归属不符"):
                provision_tui_room(directory, 1)
            self.assertEqual(S_IMODE(directory.stat().st_mode), 0o700)
            self.assertEqual(S_IMODE(path.stat().st_mode), 0o400)
            self.assertEqual(path.read_text(), "local configuration")

    def test_process_room_uses_current_pid_headroom(self):
        """有限 PID 的现存发送器随实际线程占用准入。@return 无。"""
        with TemporaryDirectory() as folder:
            root = Path(folder)
            meminfo = root / "meminfo"
            meminfo.write_text("MemTotal: 8388608 kB\nMemAvailable: 8388608 kB\n")
            (root / "pids.max").write_text("256")
            current = root / "pids.current"
            current.write_text("209")
            room = TuiProcessRoom(meminfo=meminfo, cgroup=root, directory=root / "room", configured=10)
            self.assertEqual(room.limit, 10)
            self.assertEqual(room.take(), (None, "sender_pids"))
            current.write_text("208")
            lease, reason = room.take()
            self.assertIsNone(reason)
            self.assertIsNotNone(lease)
            self.assertEqual(room.take(), (None, "sender_starting"))
            lease.startup_finished()
            replacement, reason = room.take()
            self.assertIsNone(reason)
            self.assertIsNotNone(replacement)
            replacement.release_after_close()
            lease.release_after_close()

    def test_zero_capacity_rejects_without_queuing(self):
        """显式零并发、预算低于固定保留及不足一个名额均立即拒绝。@return 无。"""
        for values in ({"concurrency": 0}, {"budget": 1}, {"budget": 349}):
            with self.subTest(**values):
                capacity = self._capacity(**values)
                self._expect("capacity_unavailable", capacity.acquire, timeout=1)
                self.assertEqual(capacity.snapshot(), TuiCapacitySnapshot(0, 0, 0))

    def test_invalid_input_does_not_implicitly_choose_a_budget_or_deadline(self):
        """非法预算或时间输入不会隐式变为无限额。@return 无。"""
        for values in (
            {"concurrency": True}, {"budget": -1}, {"budget": float("inf")},
            {"reserve": -1}, {"process": 0}, {"process": 1.5}, {"waiters": -1},
        ):
            with self.subTest(**values), self.assertRaises(ValueError):
                self._capacity(**values)
        capacity = self._capacity()
        for timeout in (-1, float("nan"), float("inf"), True):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                capacity.acquire(timeout=timeout)
        self.assertEqual(capacity.snapshot(), TuiCapacitySnapshot(1, 0, 0))

    def test_reuse_keeps_the_slot_until_process_close(self):
        """已启动进程续轮复用，旧名额和另一账号名额无法归还新占用。@return 无。"""
        capacity, other = self._capacity(), self._capacity()
        slot = capacity.acquire(timeout=0)
        foreign = other.acquire(timeout=0)
        self.assertIs(capacity.reuse(slot), slot)
        self.assertIs(capacity.reuse(slot), slot)
        self._expect("capacity_slot_inactive", capacity.reuse, foreign)
        self._expect("capacity_busy", capacity.acquire, timeout=0)
        slot.release_after_close()
        next_slot = capacity.acquire(timeout=0)
        slot.release_after_close()
        self._expect("capacity_slot_inactive", capacity.reuse, slot)
        self.assertIs(capacity.reuse(next_slot), next_slot)
        self.assertEqual(capacity.snapshot().in_use, 1)
        next_slot.release_after_close()
        foreign.release_after_close()

    def test_queue_is_bounded_and_fifo_while_continuations_reuse(self):
        """满队列立即拒绝，已有进程续轮和两名排队者按各自归属执行。@return 无。"""
        capacity = self._capacity()
        running = capacity.acquire(timeout=0)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(capacity.acquire, timeout=3)
            self._wait_for_queue(capacity, 1)
            second = pool.submit(capacity.acquire, timeout=3)
            self._wait_for_queue(capacity, 2)
            self._expect("capacity_busy", capacity.acquire, timeout=3)
            self.assertIs(capacity.reuse(running), running)
            self.assertEqual(capacity.snapshot(), TuiCapacitySnapshot(1, 1, 2))
            running.release_after_close()
            first_slot = first.result(timeout=2)
            self.assertFalse(second.done())
            first_slot.release_after_close()
            second.result(timeout=2).release_after_close()
        self.assertEqual(capacity.snapshot(), TuiCapacitySnapshot(1, 0, 0))

    def test_parallel_launches_wait_at_the_ram_limit(self):
        """计算出的 RAM 上限覆盖实际并发争抢。@return 无。"""
        capacity = self._capacity(concurrency=8, budget=850, waiters=5)
        starting = Barrier(9)
        close_processes = Event()

        def run_process():
            starting.wait(timeout=2)
            slot = capacity.acquire(timeout=3)
            try:
                self.assertTrue(close_processes.wait(timeout=2))
            finally:
                slot.release_after_close()

        with ThreadPoolExecutor(max_workers=8) as pool:
            workers = [pool.submit(run_process) for _ in range(8)]
            try:
                starting.wait(timeout=2)
                self._wait_for_queue(capacity, 5)
                self.assertEqual(capacity.snapshot(), TuiCapacitySnapshot(3, 3, 5))
            finally:
                close_processes.set()
            for worker in workers:
                worker.result(timeout=2)
        self.assertEqual(capacity.snapshot(), TuiCapacitySnapshot(3, 0, 0))

    def test_zero_queue_rejects_full_account_immediately(self):
        """零队列配置只接纳能立即获得名额的进程。@return 无。"""
        capacity = self._capacity(waiters=0)
        slot = capacity.acquire(timeout=5)
        self._expect("capacity_busy", capacity.acquire, timeout=5)
        self.assertEqual(capacity.snapshot().waiting, 0)
        slot.release_after_close()

    def test_timeout_removes_waiter_and_keeps_next_request_eligible(self):
        """超时队首不会占据队列或吞掉后续可用名额。@return 无。"""
        capacity = self._capacity()
        running = capacity.acquire(timeout=0)
        with ThreadPoolExecutor(max_workers=2) as pool:
            expires = pool.submit(capacity.acquire, timeout=0.25)
            self._wait_for_queue(capacity, 1)
            following = pool.submit(capacity.acquire, timeout=3)
            self._wait_for_queue(capacity, 2)
            self._expect("capacity_timeout", expires.result, timeout=2)
            self.assertEqual(capacity.snapshot(), TuiCapacitySnapshot(1, 1, 1))
            running.release_after_close()
            following.result(timeout=2).release_after_close()
        self.assertEqual(capacity.snapshot(), TuiCapacitySnapshot(1, 0, 0))

    def test_cancellation_removes_waiter_without_closing_running_process(self):
        """取消预检及排队清理均不改变其他进程占用。@return 无。"""
        capacity = self._capacity(waiters=1)
        cancelled = Event()
        cancelled.set()
        self._expect("capacity_cancelled", capacity.acquire, timeout=0, cancel_event=cancelled)
        cancelled.clear()
        running = capacity.acquire(timeout=0)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(capacity.acquire, timeout=3, cancel_event=cancelled)
            self._wait_for_queue(capacity, 1)
            cancelled.set()
            self._expect("capacity_cancelled", pending.result, timeout=1)
            self.assertEqual(capacity.snapshot(), TuiCapacitySnapshot(1, 1, 0))
            next_waiter = pool.submit(capacity.acquire, timeout=3)
            self._wait_for_queue(capacity, 1)
            running.release_after_close()
            next_waiter.result(timeout=2).release_after_close()
        self.assertEqual(capacity.snapshot(), TuiCapacitySnapshot(1, 0, 0))
