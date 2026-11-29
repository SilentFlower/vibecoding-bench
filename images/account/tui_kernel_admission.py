"""同一账号内所有版本共享的进程名额和准备队列。业务资格由各版本的会话驱动核验。"""

from collections import deque
from contextlib import closing
from functools import partial
import json
import sqlite3
from threading import Condition, Event, Lock, Thread, local
from time import time
from types import SimpleNamespace
from uuid import uuid4

from tui_capacity import TuiCapacityError, TuiCapacitySnapshot


def initialize(path):
    """建立此账号事件源私有的准入表。@param path 宿主临时数据库。@return 无。"""
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE workers (id TEXT PRIMARY KEY, physical INTEGER, ordinary INTEGER, waiters INTEGER)")
        db.execute("CREATE TABLE leases (ticket TEXT UNIQUE, worker TEXT, active INTEGER, tier INTEGER, child INTEGER, "
                   "reclaiming INTEGER NOT NULL DEFAULT 0)")
        db.execute("CREATE TABLE starts (ticket TEXT PRIMARY KEY, worker TEXT NOT NULL)")
        db.execute("CREATE TABLE pressure (ticket TEXT PRIMARY KEY, request TEXT, expires REAL, resource INTEGER)")


def forget_worker(path, worker):
    """进程确认退出后归还它的所有名额和排队位置。@param path 准入表。@param worker 进程标识。@return 无。"""
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM starts WHERE worker=?", (worker,))
        db.execute("DELETE FROM pressure WHERE ticket IN (SELECT ticket FROM leases WHERE worker=?)", (worker,))
        db.execute("DELETE FROM leases WHERE worker=?", (worker,))
        db.execute("DELETE FROM workers WHERE id=?", (worker,))


class _Race(Exception):
    """其它版本在资格核验后抢先完成了原子准入，本次须重新检查本地 actor。"""


class _Slot:
    """将全账号物理名额绑定到单个 actor 的实际退场。"""

    def __init__(self, budget, ticket):
        self.budget = budget
        self.ticket = ticket

    def release_after_close(self):
        """进程确认关闭后归还名额，可重复调用。@return 无。"""
        self.budget.drop(self.ticket, active=True)


class _Budget:
    """负责跨版本原子准入，保留各版本自身对普通位和借用位的资格判定。"""

    def __init__(self, path, worker, physical, ordinary, waiters):
        self.db = sqlite3.connect(path, timeout=5, check_same_thread=False)
        self.lock = Lock()
        self.worker = worker
        self.call = local()
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO workers VALUES (?,?,?,?)", (worker, physical, ordinary, waiters))

    def _limits(self):
        # 正在缩容时仍有活动 actor 的版本参与限额；已空闲的旧配置不抑制新账号额度。
        return self.db.execute(
            "SELECT min(physical), min(ordinary), min(waiters) FROM workers "
            "WHERE id=? OR id IN (SELECT worker FROM leases)", (self.worker,)
        ).fetchone()

    def snapshot(self):
        """读取实际全账号的容量和占用。@return 进程名额快照。"""
        with self.lock:
            limit, ordinary, _ = self._limits()
            used, waiting = self.db.execute(
                "SELECT count(*) FILTER (WHERE active=1), count(*) FILTER (WHERE active=0) FROM leases"
            ).fetchone()
            return TuiCapacitySnapshot(limit, used, waiting, ordinary)

    def _can_run(self, ticket, tier):
        physical, ordinary, _ = self._limits()
        used = self.db.execute("SELECT count(*) FROM leases WHERE active=1").fetchone()[0]
        required = 1 if used < ordinary else 2
        if used >= physical or tier < required:
            return False
        # 只有当前条件下能启动的等待者参与排序。受阻的普通轮不能挡住有资格借位的子轮。
        first = self.db.execute(
            "SELECT ticket FROM leases WHERE active=0 AND tier>=? ORDER BY rowid LIMIT 1", (required,)
        ).fetchone()
        return first is None or first[0] == ticket

    def eligible(self, ticket, tier):
        """核对跨版本等待顺序和剩余物理名额。@param ticket 准备标识。@param tier 本地资格。@return 是否可尝试。"""
        with self.lock:
            return self._can_run(ticket, tier)

    def enqueue(self, ticket, tier, child):
        """登记账号级准备队列。@param ticket 准备标识。@param tier 物理资格。@param child 依赖类别，零为普通。@return 无。"""
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("SELECT 1 FROM leases WHERE ticket=?", (ticket,)).fetchone():
                self.db.execute("UPDATE leases SET tier=? WHERE ticket=?", (tier, ticket))
                return
            size, reserved, same = self.db.execute(
                "SELECT count(*), count(DISTINCT child) FILTER (WHERE child>0), coalesce(max(child=?),0) "
                "FROM leases WHERE active=0", (child,)
            ).fetchone()
            if size - reserved >= self._limits()[2] and (same or not child):
                raise TimeoutError("账号交互等待队列已满")
            self.db.execute("INSERT INTO leases(ticket,worker,active,tier,child) VALUES (?,?,0,?,?)",
                            (ticket, self.worker, tier, child))

    def retier(self, ticket, tier):
        """更新等待者在当前 actor 状态下的资格。@param ticket 准备标识。@param tier 资格。@return 无。"""
        with self.lock, self.db:
            self.db.execute("UPDATE leases SET tier=? WHERE ticket=? AND active=0", (tier, ticket))

    def acquire(self, *, timeout, cancel_event):
        """提交已经由原版驱动核对的一次即时准入。@param timeout 即时申请。@param cancel_event 取消。@return 物理名额。"""
        if timeout != 0:
            raise ValueError("内核进程须在原会话准备队列内等待")
        ticket, tier = self.call.ticket, self.call.tier
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if cancel_event is not None and cancel_event.is_set():
                raise TuiCapacityError("capacity_cancelled")
            if not self._can_run(ticket, tier):
                raise _Race
            self.db.execute(
                "INSERT INTO leases(ticket,worker,active,tier,child) VALUES (?,?,1,?,0) "
                "ON CONFLICT(ticket) DO UPDATE SET active=1",
                (ticket, self.worker, tier),
            )
            self.db.execute("DELETE FROM pressure WHERE ticket=?", (ticket,))
        return _Slot(self, ticket)

    def drop(self, ticket, *, active):
        """释放取消的准备或已退出的 actor。@param ticket 准备标识。@param active 是否物理名额。@return 无。"""
        with self.lock, self.db:
            self.db.execute("DELETE FROM leases WHERE ticket=? AND active=?", (ticket, active))
            if not active:
                self.db.execute("DELETE FROM pressure WHERE ticket=?", (ticket,))

    def request_reclaim(self, ticket, deadline, *, blocked, resource):
        """登记仍在等待且已到额度的请求。@param ticket 本地等待身份。@param deadline 原到期时间。
        @param blocked 额度已用尽。@param resource 实际资源不足。@return 无。
        """
        token = self.call.ticket
        if blocked or resource:
            request = json.dumps((ticket.actor_key, ticket.fork_origin, ticket.pressure_reclaim_secs), separators=(",", ":"))
            expires = min(deadline, time() + .25) if resource else deadline
            with self.lock, self.db:
                self.db.execute("INSERT INTO pressure VALUES (?,?,?,?) ON CONFLICT(ticket) DO UPDATE SET "
                                "request=excluded.request, expires=excluded.expires, resource=excluded.resource "
                                "WHERE request<>excluded.request OR expires<>excluded.expires OR resource<>excluded.resource",
                                (token, request, expires, resource))
        elif self.call.pressure:
            with self.lock, self.db:
                self.db.execute("DELETE FROM pressure WHERE ticket=?", (token,))
        self.call.pressure = blocked or resource

    def reclaim(self, relieve):
        """让任一兼容内核替最早仍受阻的等待者回收一个旧 CLI。@param relieve 本地候选校验。@return 无。"""
        with self.lock, self.db:
            if not self.db.execute("SELECT 1 FROM pressure WHERE expires>? LIMIT 1", (time(),)).fetchone():
                return
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("SELECT 1 FROM leases WHERE reclaiming=1 LIMIT 1").fetchone():
                return
            physical, ordinary, _ = self._limits()
            used = self.db.execute("SELECT count(*) FROM leases WHERE active=1").fetchone()[0]
            target = self.db.execute(
                "SELECT p.ticket,p.request FROM pressure p JOIN leases l ON l.ticket=p.ticket "
                "WHERE p.expires>? AND l.active=0 AND l.tier>0 AND (p.resource=1 OR "
                "? >= CASE WHEN l.tier=2 THEN ? ELSE ? END) ORDER BY l.rowid LIMIT 1",
                (time(), used, physical, ordinary),
            ).fetchone()
            if target is None:
                return
            token, raw = target
            actor_key, fork_origin, seconds = json.loads(raw)
            if fork_origin is not None:
                fork_origin = (tuple(fork_origin[0]), fork_origin[1])
            actor = relieve(SimpleNamespace(actor_key=tuple(actor_key), fork_origin=fork_origin,
                                            pressure_reclaim_secs=seconds))
            if actor is not None:
                # 旧 CLI 退场前全账号只能有一个压力回收。正常退出释放原物理行。
                self.db.execute("UPDATE leases SET reclaiming=1 WHERE ticket=?", (actor.slot.ticket,))
                self.db.execute("DELETE FROM pressure WHERE ticket=?", (token,))

    def take_process_room(self, room):
        """在跨内核核对期间记录启动余量。@param room 物理资源门。@return 名额及等待原因。"""
        ticket = self.call.ticket
        lease = None
        try:
            with self.lock, self.db:
                self.db.execute("BEGIN IMMEDIATE")
                others = self.db.execute("SELECT count(*) FROM starts WHERE worker<>?", (self.worker,)).fetchone()[0]
                lease, reason = room.take(others)
                if lease is None:
                    return None, reason
                self.db.execute("INSERT INTO starts VALUES (?,?)", (ticket, self.worker))
        except BaseException:
            if lease is not None:
                lease.release_after_close()
            raise
        lease.finish_shared_start = partial(self._finish_start, ticket)
        return lease, None

    def _finish_start(self, ticket):
        with self.lock, self.db:
            self.db.execute("DELETE FROM starts WHERE ticket=?", (ticket,))


class _Queue(deque):
    """在原版驱动实际开始排队时登记账号级等待位置。"""

    def __init__(self, driver):
        super().__init__()
        self.driver = driver
        self.entries = {}

    def append(self, item):
        """登记一份等待 actor。@param item 原驱动的等待对象。@return 无。"""
        budget = self.driver.capacity
        token = budget.call.ticket
        tier = self.driver.admission_tier(item)
        dependency = getattr(self.driver, "_waiter_dependency", None)
        child = dependency(item) if dependency is not None else int(len(item.actor_key) == 6 and not item.agent_summary)
        budget.enqueue(token, tier, child)
        self.entries[id(item)] = (token, tier)
        super().append(item)

    def remove(self, item):
        """撤销该本地等待位置。@param item 原驱动的等待对象。@return 无。"""
        super().remove(item)
        del self.entries[id(item)]


def coordinated_driver(base, path, worker):
    """为既有制品接入同账号准入。@param base 实际制品的驱动类。@param path 准入表。@param worker 进程标识。@return 驱动工厂。"""
    class SharedDriver(base):
        """保持原版会话、分叉和工具判断，在进程启动位置共享容量。"""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.capacity = _Budget(path, worker, self.capacity.snapshot().limit, self.ordinary_limit, self.max_waiters)
            self.waiters = _Queue(self)
            self.prepares = Condition()
            self.preparing = 0
            self.stop_reclaim = Event()
            self.reclaimer = None
            if hasattr(self, "_relieve_pressure"):
                self.reclaimer = Thread(target=self._reclaim_queued, daemon=True)
                self.reclaimer.start()

        def _reclaim_queued(self):
            while not self.stop_reclaim.wait(.1):
                with self.lock:
                    if self.sessions:
                        self.capacity.reclaim(self._relieve_pressure)

        def _schedule_reclaim(self, ticket, capacity, resource_shortage, deadline):
            tier = self.admission_tier(ticket)
            limit = capacity.limit if tier == 2 else capacity.ordinary
            blocked = bool(tier and capacity.in_use >= limit)
            self.capacity.request_reclaim(ticket, deadline, blocked=blocked, resource=resource_shortage)
            if blocked or resource_shortage:
                self.capacity.reclaim(self._relieve_pressure)

        def admission_tier(self, ticket):
            """核对原版普通位及额外物理位资格。@param ticket 本地等待对象。@return 0、普通或可借位。"""
            if super()._eligible(ticket, False):
                return 2
            return int(super()._eligible(ticket, True))

        def _eligible(self, ticket, ordinary_room):
            tier = self.admission_tier(ticket)
            budget = self.capacity
            entry = self.waiters.entries.get(id(ticket))
            token = entry[0] if entry else budget.call.ticket
            if entry and entry[1] != tier:
                budget.retier(token, tier)
                self.waiters.entries[id(ticket)] = token, tier
            if token == budget.call.ticket:
                budget.call.tier = tier
            return tier >= (1 if ordinary_room else 2) and budget.eligible(token, tier)

        def _blocked_dependency(self, ticket):
            # 其它版本的占位可以独立退出，不能算作本地同步子轮所依赖的父链。
            return self.capacity.snapshot().in_use == len(self.sessions) and super()._blocked_dependency(ticket)

        def prepare(self, reservation, raw, *, cancel_event=None):
            """按原版本准备，竞争时重核本地状态。@param reservation 预留。@param raw 正文。@param cancel_event 取消。@return 句柄。"""
            with self.prepares:
                if self.closed:
                    raise RuntimeError("当前账号事件源已关闭")
                self.preparing += 1
            budget = self.capacity
            token = budget.call.ticket = uuid4().hex
            budget.call.pressure = False
            cancel = cancel_event if cancel_event is not None else Event()
            try:
                while True:
                    try:
                        return super().prepare(reservation, raw, cancel_event=cancel)
                    except _Race:
                        # 等待序号属于整份准备。跨版竞争后依原始截止时间和取消信号重核。
                        continue
            finally:
                try:
                    budget.drop(token, active=False)
                finally:
                    del budget.call.ticket
                    with self.prepares:
                        self.preparing -= 1
                        self.prepares.notify_all()

        def close(self):
            """取消并等待原版所有 actor 退出后关闭准入连接。@return 无。"""
            self.stop_reclaim.set()
            try:
                super().close()
            finally:
                if self.reclaimer is not None:
                    self.reclaimer.join()
                with self.prepares:
                    self.prepares.wait_for(lambda: self.preparing == 0)
                with self.capacity.lock:
                    self.capacity.db.close()

    return SharedDriver
