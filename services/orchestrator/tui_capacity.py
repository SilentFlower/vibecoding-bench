"""单账号的交互式 TUI 进程准入与生命周期名额。"""

from collections import deque
from dataclasses import dataclass
from fcntl import LOCK_EX, LOCK_NB, flock
import os
from pathlib import Path
import stat
from threading import Condition, Event, Lock, TIMEOUT_MAX
from time import monotonic


_CANCEL_POLL_SECONDS = 0.05
_SENDER_CGROUP = Path("/sys/fs/cgroup")
TUI_PROCESS_MEMORY = 256 * 1024**2
# 官方 CLI 隔离连续启动曾增加 41 个 cgroup 任务，留出首帧前的回调余量。
TUI_START_TASKS = 48
TUI_ROOM_PATH = Path("/run/flower/v2-cli-room")
TUI_ROOM_DIRECTORY = "v2-cli-room"


def tui_process_override(values=None):
    """解析节点管理员提供的账号驻留上限。@param values 受信环境。@return 正整数或自动估算。"""
    value = (os.environ if values is None else values).get("V3_TUI_MAX_CLI_PROCESSES", "")
    if not value:
        return None
    if not value.isascii() or not value.isdecimal() or int(value) < 1:
        raise ValueError("V3_TUI_MAX_CLI_PROCESSES 必须为正整数")
    return int(value)


def tui_configured_processes(concurrency, override):
    """计算账号驻留进程总数。@param concurrency 账号请求并发。@param override 管理员上限。@return CLI 进程上限。"""
    return override if override is not None else (concurrency + 1) * 2


def tui_process_limit(node_memory, sender_memory, configured):
    """按节点和发送器的已知硬预算估算驻留数。@param node_memory 节点 RAM。@param sender_memory 角色 RAM。
    @param configured 可选显式上限。@return 允许驻留的进程数。
    """
    limits = [max(0, value // TUI_PROCESS_MEMORY - 1)
              for value in (node_memory, sender_memory) if type(value) is int and value > 0]
    if configured is not None:
        limits.append(configured)
    return min(limits, default=0)


def provision_tui_room(directory, ceiling):
    """给同一节点的账号角色准备可只读挂载的内核锁。@param directory 控制面目录。@param ceiling 节点上限。@return 无。"""
    directory.mkdir(mode=0o755, exist_ok=True)
    options = os.O_NOFOLLOW | os.O_CLOEXEC
    root = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | options)
    try:
        owner = os.fstat(root)
        if owner.st_uid != os.geteuid() or owner.st_mode & 0o022:
            raise ValueError("节点 V2 容量目录归属不符")
        for index in range(ceiling):
            for name in (str(index), f"start-{index}"):
                fd = os.open(name, os.O_RDONLY | os.O_CREAT | os.O_NONBLOCK | options, 0o444, dir_fd=root)
                try:
                    entry = os.fstat(fd)
                    if (not stat.S_ISREG(entry.st_mode) or entry.st_uid != owner.st_uid
                            or entry.st_nlink != 1 or entry.st_size != 0 or entry.st_mode & 0o222):
                        raise ValueError("节点 V2 容量槽归属不符")
                    if stat.S_IMODE(entry.st_mode) != 0o444:
                        os.fchmod(fd, 0o444)
                finally:
                    os.close(fd)
        # SSH 节点代理的 umask 为 077。只有空锁文件对各 sender 可读，其他节点文件沿用私有权限。
        if stat.S_IMODE(owner.st_mode) != 0o755:
            os.fchmod(root, 0o755)
    finally:
        os.close(root)


def _cgroup_number(path):
    try:
        value = path.read_text().strip()
        return int(value) if value.isdecimal() else None
    except FileNotFoundError:
        return None


def _sender_memory_limit(cgroup):
    limits = [value for name in ("memory.max", "memory.high")
              if (value := _cgroup_number(cgroup / name)) is not None]
    return min(limits) if limits else None


def _insufficient_headroom(current, ceiling, reserve):
    return current is not None and ceiling is not None and current + reserve > ceiling


def tui_sender_memory_pressure(cgroup=_SENDER_CGROUP):
    """观测当前 sender 能否容纳下一原生进程的启动份额。
    @param cgroup sender 角色资源目录。@return 已知有限额且单次启动份额不足时为真。
    """
    limit = _sender_memory_limit(cgroup)
    return limit is not None and _insufficient_headroom(
        _cgroup_number(cgroup / "memory.current"), limit, TUI_PROCESS_MEMORY)


class TuiProcessRoom:
    """依据本地资源提供账号上限，并在同一节点的账号之间核对启动余量。"""

    def __init__(self, *, meminfo=Path("/proc/meminfo"), cgroup=_SENDER_CGROUP,
                 directory=TUI_ROOM_PATH, configured=None):
        """读取容量来源。@param meminfo 节点内存。@param cgroup sender 角色资源。@param directory 节点锁。
        @param configured 显式账号上限。@return 无。
        """
        self.meminfo, self.cgroup, self.directory = meminfo, cgroup, directory
        self.node_slots = tui_process_limit(self._memory("MemTotal"), None, None)
        self.sender_memory = _sender_memory_limit(cgroup)
        self.limit = tui_process_limit(self._memory("MemTotal"), self.sender_memory, configured)
        self.shared = directory.is_dir()
        self._start_lock = Lock()
        self._starting = 0

    def _memory(self, key):
        try:
            for line in self.meminfo.read_text().splitlines():
                if line.startswith(key + ":"):
                    return int(line.split()[1]) * 1024
        except FileNotFoundError:
            pass
        return None

    def take(self, other_starts=0):
        """给原 CLI 一次启动保留余量。@param other_starts 同一 sender 中其它内核尚在启动的数量。
        @return 节点租约和等待原因。
        """
        with self._start_lock:
            starting = self._starting + other_starts
            resources = (
                (_cgroup_number(self.cgroup / "memory.current"), self.sender_memory,
                 TUI_PROCESS_MEMORY, "sender_memory"),
                (_cgroup_number(self.cgroup / "pids.current"), _cgroup_number(self.cgroup / "pids.max"),
                 TUI_START_TASKS, "sender_pids"),
            )
            for current, ceiling, reserve, reason in resources:
                if _insufficient_headroom(current, ceiling, reserve):
                    return None, reason
                # 即将启动的 CLI 尚未把瞬时线程或子进程全部计入 cgroup。
                if _insufficient_headroom(current, ceiling, (1 + starting) * reserve):
                    return None, "sender_starting"
            if self.shared:
                locks, reason = self._take_shared()
                if locks is None:
                    return None, reason
            else:
                available = self._memory("MemAvailable")
                if available is not None and available < 2 * TUI_PROCESS_MEMORY:
                    return None, "node_memory"
                if available is not None and available < (2 + starting) * TUI_PROCESS_MEMORY:
                    return None, "node_starting"
                locks = (-1, -1)
            self._starting += 1
            return TuiNodeLease(*locks, self), None

    def _startup_finished(self):
        with self._start_lock:
            self._starting -= 1

    def _take_shared(self):
        available = self._memory("MemAvailable")
        if available is not None and available < 2 * TUI_PROCESS_MEMORY:
            return None, "node_memory"
        options = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
        root = os.open(self.directory, options | os.O_DIRECTORY)
        chosen = ()
        try:
            try:
                flock(root, LOCK_EX | LOCK_NB)
            except BlockingIOError:
                return None, "node_lock_busy"
            starting = 0
            for index in range(self.node_slots):
                try:
                    current = os.open(str(index), options, dir_fd=root)
                except FileNotFoundError:
                    break
                start = None
                try:
                    start = os.open(f"start-{index}", options, dir_fd=root)
                    try:
                        flock(start, LOCK_EX | LOCK_NB)
                    except BlockingIOError:
                        starting += 1
                        continue
                    if not chosen:
                        try:
                            flock(current, LOCK_EX | LOCK_NB)
                        except BlockingIOError:
                            continue
                        chosen, current, start = (current, start), None, None
                except FileNotFoundError:
                    return None, "node_lock_unavailable"
                finally:
                    if start is not None:
                        os.close(start)
                    if current is not None:
                        os.close(current)
            if not chosen:
                return None, "node_slots"
            # 运行中的 CLI 已反映在 MemAvailable。只为尚未进入模型阶段的启动保留额外空间。
            if available is not None and available < (2 + starting) * TUI_PROCESS_MEMORY:
                return None, "node_starting"
            result, chosen = chosen, ()
            return result, None
        finally:
            for fd in chosen:
                os.close(fd)
            os.close(root)


class TuiNodeLease:
    """保留一个仅在本节点生效的物理名额。@param fd 已独占的描述符。"""

    def __init__(self, fd, start_fd, room):
        """记录节点锁和启动份额。@param fd 驻留锁。@param start_fd 启动锁。@param room 原发送器容量。@return 无。"""
        self.fd = fd
        self.start_fd = start_fd
        self.room = room
        self.finish_shared_start = None

    def startup_finished(self):
        """收到首个原生模型请求或启动失败后归还启动余量。@return 无。"""
        room, self.room = self.room, None
        if room is None:
            return
        try:
            if self.finish_shared_start is not None:
                self.finish_shared_start()
        finally:
            try:
                if self.start_fd >= 0:
                    fd, self.start_fd = self.start_fd, -1
                    os.close(fd)
            finally:
                room._startup_finished()

    def release_after_close(self):
        """进程退出后归还节点锁。@return 无。"""
        try:
            self.startup_finished()
        finally:
            if self.fd >= 0:
                fd, self.fd = self.fd, -1
                os.close(fd)


class TuiCapacityError(RuntimeError):
    """携带执行器可映射的准入错误码。

    @param code 稳定的失败原因。
    """

    def __init__(self, code: str) -> None:
        """保存错误码。@param code 稳定的失败原因。@return 无。"""
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class TuiCapacitySnapshot:
    """同一时点的名额上限、进程占用和排队数。"""

    limit: int
    in_use: int
    waiting: int
    ordinary: int | None = None


@dataclass(frozen=True, eq=False, slots=True)
class TuiProcessSlot:
    """执行器持有的单进程名额，使用对象身份匹配所属容量。"""

    _capacity: "TuiCapacity"

    def release_after_close(self) -> None:
        """进程确认关闭或确认启动未发生后归还名额。@return 无；重复归还无副作用。"""
        self._capacity._release(self)


class TuiCapacity:
    """在同一账号的发送器内共享，按进程而非按 HTTP 请求管理名额。

    @param configured_concurrency 账号配置的进程并发数，可为零。
    @param budget_bytes 显式分给本组件的 RAM 总预算（字节，含固定保留）。
    @param fixed_reserve_bytes 共享开销的固定保留（字节）。
    @param per_process_reserve_bytes 每个进程的规划预留（正整数字节）。
    @param max_waiters 满额时的等待队列上限，零表示立即拒绝。
    单进程预留是规划值。实际 RAM 上限由执行环境负责。
    """

    def __init__(
        self,
        configured_concurrency: int,
        *,
        budget_bytes: int,
        fixed_reserve_bytes: int,
        per_process_reserve_bytes: int,
        max_waiters: int,
    ) -> None:
        """冻结显式预算，初始化队列和占用状态。

        @param configured_concurrency 配置并发。
        @param budget_bytes 可分配预算（字节）。
        @param fixed_reserve_bytes 固定保留（字节）。
        @param per_process_reserve_bytes 单进程预留（字节）。
        @param max_waiters 等待队列上限。
        @return 无。
        """
        for name, value, minimum in (
            ("configured_concurrency", configured_concurrency, 0),
            ("budget_bytes", budget_bytes, 0),
            ("fixed_reserve_bytes", fixed_reserve_bytes, 0),
            ("per_process_reserve_bytes", per_process_reserve_bytes, 1),
            ("max_waiters", max_waiters, 0),
        ):
            if type(value) is not int or value < minimum:
                raise ValueError(f"{name} 必须是大于等于 {minimum} 的整数")

        # 已占用进程由名额计算；这里以总预算减固定保留，避免再次扣除运行中进程的实测内存。
        usable = max(0, budget_bytes - fixed_reserve_bytes)
        self._limit = min(configured_concurrency, usable // per_process_reserve_bytes)
        self._max_waiters = max_waiters
        self._condition = Condition()
        self._active: set[TuiProcessSlot] = set()
        self._waiters: deque[object] = deque()

    def acquire(self, *, timeout: float, cancel_event: Event | None = None) -> TuiProcessSlot:
        """为即将启动的进程保留一个名额，满额时按入队顺序等候。

        @param timeout 等候秒数，零表示仅尝试立即取得。
        @param cancel_event 请求取消信号；取消时移出等待队列。
        @return 独立的进程名额，由执行器保存到进程关闭。
        """
        if type(timeout) not in (int, float) or not 0 <= timeout <= TIMEOUT_MAX:
            raise ValueError(f"timeout 必须是 0 到 {TIMEOUT_MAX} 之间的秒数")
        deadline = monotonic() + timeout
        with self._condition:
            self._check_cancelled(cancel_event)
            if self._limit == 0:
                raise TuiCapacityError("capacity_unavailable")
            if timeout and monotonic() >= deadline:
                raise TuiCapacityError("capacity_timeout")
            if not self._waiters and len(self._active) < self._limit:
                return self._reserve()
            if timeout == 0 or len(self._waiters) >= self._max_waiters:
                raise TuiCapacityError("capacity_busy")

            waiter = object()
            self._waiters.append(waiter)
            try:
                while True:
                    self._check_cancelled(cancel_event)
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise TuiCapacityError("capacity_timeout")
                    # 只由队首领取名额，避免新进入的请求绕过已有等待者。
                    if self._waiters[0] is waiter and len(self._active) < self._limit:
                        return self._reserve()
                    # 外部 Event 无法唤醒此 Condition，分段等候可及时兑现取消。
                    delay = min(remaining, _CANCEL_POLL_SECONDS) if cancel_event is not None else remaining
                    self._condition.wait(delay)
            finally:
                self._waiters.remove(waiter)
                self._condition.notify_all()

    def reuse(self, slot: TuiProcessSlot) -> TuiProcessSlot:
        """验证并返回原进程名额。进程或会话归属及关闭互斥由执行器管理。

        @param slot 原进程持有的名额。
        @return 同一名额；已释放或属于另一账号实例时拒绝。
        """
        with self._condition:
            if slot not in self._active:
                raise TuiCapacityError("capacity_slot_inactive")
            return slot

    def snapshot(self) -> TuiCapacitySnapshot:
        """读取线程安全的占用快照。@return 上限、占用及排队数。"""
        with self._condition:
            return TuiCapacitySnapshot(self._limit, len(self._active), len(self._waiters))

    @staticmethod
    def _check_cancelled(cancel_event: Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise TuiCapacityError("capacity_cancelled")

    def _reserve(self) -> TuiProcessSlot:
        slot = TuiProcessSlot(self)
        self._active.add(slot)
        return slot

    def _release(self, slot: TuiProcessSlot) -> None:
        with self._condition:
            if slot in self._active:
                self._active.remove(slot)
                self._condition.notify_all()
