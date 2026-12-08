"""在长期运行的账号事件源内，按原会话将请求交给对应的不可变内核工作进程。"""

import array
from contextlib import closing, contextmanager, ExitStack, suppress
from functools import lru_cache
import json
import logging
from hashlib import sha256
from os import sysconf
from pathlib import Path
import select
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Condition, Event, Lock, Thread
from time import monotonic, time
from uuid import UUID, uuid4

import tui_kernel_catalog as catalog
import tui_kernel_admission as admission
from tui_capacity import TUI_PROCESS_MEMORY, tui_sender_memory_pressure
from tui_reconnect import TOOL_STARTED_FOR_HISTORY, ReceiptCheckpoints

LIMIT = 4096
TIMEOUT = 120
REAP_INTERVAL = 5
_ACTIVE_WORKER_RSS = 1024 * 1024**2
_ACTIVE_WORKER_IDLE_SECONDS = 120
OWNERS = Path("/native/tui-kernel-owners.sqlite")
FIELDS = ("account_id", "environment_id", "generation", "principal_id", "session_id")
DIRECT_HOOK = "tui-direct-mod/hooks/engine.js"


def _resident_bytes(process):
    if process.poll() is not None:
        return None
    try:
        pages = int(Path(f"/proc/{process.pid}/statm").read_text().split()[1])
        resident = pages * sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        return None
    # 只采本对象仍拥有的子进程，读后再次核对，退出及 PID 复用不触发错误回收。
    return resident if process.poll() is None else None


@lru_cache(maxsize=16)
def _compatible_kernel(selected, required_hook):
    # 两份内容寻址制品只在选择或策略变化时比对；每次启动 worker 仍会独立验整包。
    _, selected_files = catalog.verify(selected)
    if selected_files.get(DIRECT_HOOK) == required_hook:
        return selected
    paired, paired_files = catalog.image_kernel()
    if paired_files.get(DIRECT_HOOK) == required_hook:
        logging.getLogger(__name__).warning("节点热核 %s 的直发插件与账号发行策略不匹配，本账号使用镜像内核 %s", selected, paired)
        return paired
    return selected


def _scope(reservation):
    return json.dumps([reservation[key] for key in FIELDS], separators=(",", ":"))


def record_owner(reservation, version, actor_key=None):
    """在首次发送前原子确认会话归属。@param reservation 预留身份。@param version 实际版本。@param actor_key 原进程的完整工具归属。@return 已登记的工具归属摘要或空。"""
    scope = _scope(reservation)
    with closing(sqlite3.connect(OWNERS, timeout=10)) as db, db:
        db.execute("INSERT OR IGNORE INTO owners(scope,version) VALUES(?,?)", (scope, version))
        if db.execute("SELECT version FROM owners WHERE scope=?", (scope,)).fetchone()[0] != version:
            raise ValueError("原会话已交给另一内核")
        if actor_key is not None:
            encoded = json.dumps(actor_key, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            actor = sha256(encoded.encode()).hexdigest()
            db.execute("INSERT OR IGNORE INTO actor_scopes(actor,scope) VALUES(?,?)", (actor, scope))
            return actor


def record_completion(actor, revision):
    """登记已正常交付的工具续轮。@param actor 归属摘要。@param revision 原回执修订。@return 无。"""
    with closing(sqlite3.connect(OWNERS, timeout=1)) as db, db:
        db.execute("UPDATE actor_scopes SET closed_revision=? WHERE actor=?", (revision, actor))


def _line(sock):
    data = bytearray()
    while len(data) <= LIMIT:
        byte = sock.recv(1)
        if not byte:
            raise EOFError
        data += byte
        if byte == b"\n":
            value = json.loads(data)
            if not isinstance(value, dict):
                raise ValueError("内核返回的控制帧无效")
            return value
    raise ValueError("内核控制帧过长")


def _send(sock, value):
    sock.sendall(json.dumps(value, separators=(",", ":")).encode() + b"\n")


def _pipe(left, right):
    peers = {left:right, right:left}
    while peers:
        readable, _, _ = select.select(list(peers), [], [], TIMEOUT)
        if not readable:
            return
        for source in readable:
            data = source.recv(65536)
            if not data:
                with suppress(OSError):
                    peers.pop(source).shutdown(socket.SHUT_WR)
            else:
                peers[source].sendall(data)


class Worker:
    """只运行给定版本的内核进程。@param version 版本摘要。@param config 账号配置路径。"""
    def __init__(self, version, config, budget):
        """启动受管子进程并建立只在父子间共享的连接通道。"""
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.channel = parent
        self.lock = Lock()
        worker_id = uuid4().hex
        self.version = version
        self.users = 0
        self.serial = 0
        self.idle_since = None
        try:
            with child:
                self.process = subprocess.Popen(
                    [sys.executable, "-I", str(Path(__file__).with_name("tui_kernel_worker.py")),
                     version, str(config), str(child.fileno()), str(budget), worker_id], pass_fds=(child.fileno(),))
        except BaseException:
            parent.close()
            raise

        def reclaim():
            self.process.wait()
            admission.forget_worker(budget, worker_id)

        self.watcher = Thread(target=reclaim, daemon=True)
        self.watcher.start()

    def _connection(self, operation, timeout):
        caller, worker = socket.socketpair()
        caller.settimeout(timeout)
        try:
            with worker, self.lock:
                self.channel.sendmsg([operation], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [worker.fileno()]))])
            return caller
        except BaseException:
            caller.close()
            raise

    def retirable(self):
        """询问内核是否已释放会话和等待授权。@return 可安全退出时为真。"""
        with self._connection(b"I", 1) as caller:
            return caller.recv(1) == b"1"

    def scope_busy(self, scope):
        """检查这个会话的活动进程、等待者和后台派工。@param scope 完整绑定。@return 是否须留在原核。"""
        with self._connection(b"S", 4) as caller:
            _send(caller, {"scope": json.loads(scope)})
            return caller.recv(1) != b"0"

    def supports_interrupted_receipt_handoff(self):
        """核对已加载内核是否支持退场续轮交接。@return 是否支持。"""
        try:
            with self._connection(b"H", 1) as caller:
                return caller.recv(1) == b"1"
        except OSError:
            return False

    def connect(self, hello):
        """打开一次实际内核握手。@param hello 原握手。@return 新连接和握手结果。"""
        caller = self._connection(b"C", TIMEOUT)
        try:
            _send(caller, hello)
            reply = _line(caller)
            if reply.get("nonce") != hello.get("nonce"):
                raise ValueError("内核握手归属不一致")
            # 状态回复先于内核归还 source 连接。等到 EOF 再归还宿主观察租约，避免空闲探测误读为业务繁忙。
            if hello.get("action") == "status" and caller.recv(1):
                raise ValueError("内核状态查询返回了额外数据")
            return caller, reply
        except BaseException:
            caller.close()
            raise

    def close(self):
        """释放子进程及它拥有的会话。"""
        self.channel.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.watcher.join()


class KernelMux:
    """按受信源绑定及会话归属分配内核。@param config 当前账号运行配置。"""
    def __init__(self, config):
        self.config = config
        self.lock = Lock()
        self.workers = {}
        self.epoch = None
        self.pending = {}
        self.retiring = set()
        self.routed = Condition(self.lock)
        self.stopping = Event()
        self.checkpoints = ReceiptCheckpoints(OWNERS.parent)
        with closing(sqlite3.connect(OWNERS)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS owners (scope TEXT PRIMARY KEY, version TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS actor_scopes (actor TEXT PRIMARY KEY, scope TEXT NOT NULL, closed_revision TEXT)")
        self.arena = TemporaryDirectory(prefix="flower-v2-kernel-")
        self.budget = Path(self.arena.name) / "admission.sqlite"
        admission.initialize(self.budget)
        self.reaper = Thread(target=self._monitor, daemon=True)
        self.reaper.start()

    def _active(self, config=None):
        selected = catalog.selection()["active"]
        if config is None:
            config = json.loads(self.config.read_bytes())
        policy = config.get("tui_managed_policy") or {}
        if config.get("tui_direct") is True and policy.get("release_bundle") and policy.get("direct_hook_sha256"):
            return _compatible_kernel(selected, policy["direct_hook_sha256"])
        return selected

    def _lease_expired(self, epoch, cancel):
        return self.stopping.is_set() or self.epoch != epoch or (cancel is not None and cancel.is_set())

    @contextmanager
    def _lease(self, version, epoch, *, existing_only=False, business=True, cancel=None):
        with self.routed:
            # 实际退出归还内存和准入行之前，所有连接都等待同一版本的退场结束。
            while version in self.retiring and not self._lease_expired(epoch, cancel):
                self.routed.wait(0.05 if cancel is not None else None)
            if self._lease_expired(epoch, cancel):
                raise EOFError
            worker = self.workers.get(version)
            if worker is not None and worker.process.poll() is not None:
                self.workers.pop(version)
                worker.close()
                worker = None
            if worker is None and not existing_only:
                worker = self.workers[version] = Worker(version, self.config, self.budget)
            if worker is not None:
                worker.users += 1
                worker.serial += 1
                if business:
                    worker.idle_since = None
        try:
            yield worker
        finally:
            if worker is not None:
                with self.lock:
                    worker.users -= 1

    def _finish_retirement(self, worker):
        try:
            worker.close()
        finally:
            with self.routed:
                self.retiring.remove(worker.version)
                self.routed.notify_all()

    def _recover_sender_pressure(self, version, epoch, cancel):
        with self.lock:
            worker = self.workers.get(version)
            if worker is None or worker.users or self._lease_expired(epoch, cancel):
                return False
            serial = worker.serial
        try:
            resident = _resident_bytes(worker.process)
            if resident is None or resident <= TUI_PROCESS_MEMORY or not tui_sender_memory_pressure():
                return False
            if not worker.retirable() or not tui_sender_memory_pressure():
                return False
            resident = _resident_bytes(worker.process)
            if resident is None or resident <= TUI_PROCESS_MEMORY:
                return False
        except (EOFError, OSError):
            return False
        with self.lock:
            # 探测期间的任意租约都会使旧证明失效。压力退场仍须有未取消的原始请求。
            if (self.workers.get(version) is not worker or worker.serial != serial
                    or worker.users or self._lease_expired(epoch, cancel)):
                return False
            del self.workers[version]
            self.retiring.add(version)
        logging.getLogger(__name__).info("启动内存不足，回收完全空闲的 V2 worker pid=%s rss=%s",
                                         worker.process.pid, resident)
        self._finish_retirement(worker)
        return True

    def _idle_for_transfer(self, db, scope, version, *, interrupted=False):
        # 此 scope 正在单独选择版本。其它会话可继续准入；旧工作进程在查询期间保有租约。
        try:
            with self._lease(version, self.epoch, existing_only=True, business=False) as worker:
                if worker is not None and worker.scope_busy(scope):
                    return False
            receipts = OWNERS.parent / "tui-reconnect/receipts.db"
            if not receipts.exists():
                return not interrupted
            db.execute("ATTACH DATABASE ? AS saved", (receipts.as_uri() + "?mode=ro",))
            # 进程退出后仍可能有未交付的工具。老库无归属索引的待回执先留给原核。
            unmatched = """FROM saved.receipts r LEFT JOIN actor_scopes a ON a.actor=r.actor
                           WHERE r.expires>? AND (a.scope=? OR a.scope IS NULL)
                           AND (a.closed_revision IS NULL OR a.closed_revision != r.revision)"""
            now = time()
            if not interrupted:
                return db.execute(f"SELECT 1 {unmatched} LIMIT 1", (now, scope)).fetchone() is None
            # 同一公开会话的多条已退场记录可以共用新核。实际接续只查本次完整原工具组。
            eligible = TOOL_STARTED_FOR_HISTORY.format(schema="saved")
            pending = db.execute(f"SELECT MIN(a.scope IS NOT NULL AND ({eligible})) {unmatched}",
                                 (now, scope)).fetchone()
            return pending == (1,)
        except (OSError, EOFError, sqlite3.Error):
            return False

    @contextmanager
    def _route(self, reservation, fallback, *, history_worker=None):
        scope = _scope(reservation)
        with self.routed:
            self.routed.wait_for(lambda: scope not in self.pending or self.pending[scope] is not None)
            choose = scope not in self.pending
            if choose:
                self.pending[scope] = None
            else:
                version, count = self.pending[scope]
                self.pending[scope] = version, count + 1
        if choose:
            try:
                with closing(sqlite3.connect(OWNERS, timeout=10, uri=True)) as db, db:
                    row = db.execute("SELECT version FROM owners WHERE scope=?", (scope,)).fetchone()
                    version = row[0] if row else fallback
                    continuation = reservation.get("continuation_only")
                    interrupted = (continuation is True and history_worker is not None
                                   and "receipt_generation" not in reservation)
                    if (version != fallback and (continuation is False or interrupted)
                            and reservation.get("agent_hint") is None
                            and self._idle_for_transfer(db, scope, version, interrupted=interrupted)
                            and (not interrupted or history_worker.supports_interrupted_receipt_handoff())
                            and self._active() == fallback):
                        changed = db.execute("UPDATE owners SET version=? WHERE scope=? AND version=?",
                                             (fallback, scope, version)).rowcount
                        if changed == 1:
                            version = fallback
            except BaseException:
                with self.routed:
                    del self.pending[scope]
                    self.routed.notify_all()
                raise
            with self.routed:
                self.pending[scope] = version, 1
                self.routed.notify_all()
        try:
            yield version
        finally:
            with self.lock:
                _, count = self.pending[scope]
                if count == 1:
                    del self.pending[scope]
                else:
                    self.pending[scope] = version, count - 1

    def _monitor(self):
        while not self.stopping.wait(REAP_INTERVAL):
            try:
                self._reap()
            except (EOFError, OSError, ValueError, KeyError):
                # 选择文件暂不可读或探测期间进程已退出，下一次重新读取受信状态。
                continue

    def _reap(self):
        active = self._active()
        with self.lock:
            epoch = self.epoch
            for worker in self.workers.values():
                if worker.version != active:
                    worker.idle_since = None
            candidates = [(w, w.serial) for w in self.workers.values() if not w.users]
        for worker, serial in candidates:
            if self.stopping.is_set():
                return
            active_candidate = worker.version == active
            resident = None
            try:
                exited = worker.process.poll() is not None
                if active_candidate and not exited:
                    resident = _resident_bytes(worker.process)
                idle = exited or ((not active_candidate or resident is not None) and worker.retirable())
            except (EOFError, OSError):
                idle = False
            observed = monotonic()
            with self.lock:
                # 所有在途连接都会使旧采样失效。只读租约结束后仍保留此前证明的空闲起点。
                if (self.workers.get(worker.version) is not worker or worker.serial != serial
                        or worker.users or self.epoch != epoch):
                    continue
                if not idle:
                    worker.idle_since = None
                    continue
                if active_candidate and not exited:
                    if worker.idle_since is None:
                        worker.idle_since = observed
                    # RSS 与空闲年龄独立。较小的 RSS 同样可以累计已经证明的空闲时间。
                    if resident <= _ACTIVE_WORKER_RSS or observed - worker.idle_since < _ACTIVE_WORKER_IDLE_SECONDS:
                        continue
                elif not active_candidate and self._active() == worker.version:
                    continue
                del self.workers[worker.version]
                self.retiring.add(worker.version)
            if active_candidate and not exited:
                logging.getLogger(__name__).info("回收完全空闲的 V2 worker pid=%s rss=%s budget=%s",
                                                 worker.process.pid, resident, _ACTIVE_WORKER_RSS)
            self._finish_retirement(worker)

    def exchange(self, reader, writer, connection):
        """在原有账号父进程握手下路由一次请求。@param reader 原请求。@param writer 回复。@param connection 父 sender 连接。"""
        from tui_source import _Disconnected, _control, _reply
        hello = _control(reader)
        if hello.get("action") not in ("bind", "status") or hello.get("protocol") != 1:
            return
        if str(UUID(hello["nonce"])) != hello["nonce"]:
            return
        with self.routed:
            # 配置按代次原子替换。读取和更新进程表一起排序，迟到的旧握手不能关闭新进程。
            config = json.loads(self.config.read_bytes())
            binding = config["binding"]
            if any(hello.get(k) != binding.get(k) for k in ("account_id", "environment_id", "generation", "release_id")):
                return
            epoch = tuple(binding[k] for k in ("account_id", "environment_id", "generation", "release_id", "secret"))
            if self.epoch is not None and epoch != self.epoch:
                for worker in self.workers.values():
                    worker.close()
                self.workers.clear()
                self.routed.notify_all()
            self.epoch = epoch
        current = self._active(config)
        status = hello["action"] == "status"
        cancel = _Disconnected(connection)
        recovered = not status and self._recover_sender_pressure(current, epoch, cancel)
        with ExitStack() as opened:
            active = opened.enter_context(self._lease(current, epoch, business=not status, cancel=cancel))
            peer, ready = active.connect(hello)
            opened.enter_context(peer)
            if status:
                # 空闲状态必须包含仍持旧工具回执的工作进程。
                with self.lock:
                    others = [v for v in self.workers if v != current]
                for version in others:
                    with self._lease(version, epoch, existing_only=True, business=False, cancel=cancel) as other:
                        if other is None:
                            continue
                        old_sock, old = other.connect(hello)
                        old_sock.close()
                        if "receipt_idle" in ready:
                            proved_exit = (ready.get("receipt_idle") or ready.get("receipt_parked")) and (
                                old.get("receipt_idle") or old.get("receipt_parked"))
                            ready["receipt_parked"] = bool(proved_exit and (
                                ready.get("receipt_parked") or old.get("receipt_parked")))
                            ready["receipt_idle"] = bool(proved_exit and not ready["receipt_parked"])
                        ready["idle"] = bool(ready["idle"] and old.get("idle"))
                if ready.get("receipt_idle") and isinstance((receipt := hello.get("receipt")), dict):
                    principal, session, group = (receipt.get(key) for key in ("principal_id", "session_id", "tool_group"))
                    if type(principal) is int and isinstance(session, str) and isinstance(group, str):
                        scope = (binding["account_id"], binding["environment_id"], binding["generation"], principal, session)
                        previous = receipt.get("previous_generation")
                        waiting_for_install = (type(previous) is int and 0 < previous < scope[2]
                            and self.checkpoints.install_waiting((*scope[:2], previous, *scope[3:]), group))
                        if waiting_for_install or self.checkpoints.parked(scope, group):
                            ready.update(receipt_idle=False, receipt_parked=True)
                _reply(writer, ready)
                return
            _reply(writer, ready)
            if not ready.get("ready"):
                return
            prep = _control(reader)
            if prep.get("action")!="prepare" or any(prep.get(k)!=hello.get(k) for k in ("account_id","environment_id","generation","nonce","protocol","release_id")):
                return
            reservation = prep["reservation"]
            if any(reservation.get(k)!=binding.get(k) for k in ("account_id","environment_id","generation")):
                return
            if not isinstance(reservation.get("session_id"),str) or not reservation["session_id"] or type(reservation.get("principal_id")) is not int:
                return
            # 本机账号可先于节点级内核激活完成换代。镜像配套内核已支持读取旧代次。
            fallback = catalog.image_kernel()[0] if "receipt_generation" in reservation else current
            history_worker = (active if prep.get("input_format") == "claude_code"
                              and prep.get("receipt_fork_session_protocol") == 1
                              and ready.get("direct_https_protocol") == 1 else None)
            with self._route(reservation, fallback, history_worker=history_worker) as owner:
                if owner != current:
                    opened.close()
                    if not recovered:
                        self._recover_sender_pressure(owner, epoch, cancel)
                    worker = opened.enter_context(self._lease(owner, epoch, cancel=cancel))
                    peer, state = worker.connect(hello)
                    opened.enter_context(peer)
                    if not state.get("ready"):
                        return
                _send(peer, prep)
                _pipe(connection, peer)

    def close(self):
        """退出前回收各已加载版本的进程。"""
        with self.routed:
            self.stopping.set()
            self.routed.notify_all()
        self.reaper.join()
        with self.routed:
            self.routed.wait_for(lambda: not self.retiring)
            for worker in self.workers.values():
                worker.close()
            self.workers.clear()
        self.arena.cleanup()
        self.checkpoints.close()
