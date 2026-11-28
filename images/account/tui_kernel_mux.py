"""在长期运行的账号事件源内，按原会话将请求交给对应的不可变内核工作进程。"""

import array
from contextlib import closing, suppress
import json
import os
from pathlib import Path
import select
import socket
import sqlite3
import subprocess
import sys
from threading import Lock
from uuid import UUID

import tui_kernel_catalog as catalog

LIMIT = 4096
TIMEOUT = 120
FIELDS = ("account_id", "environment_id", "generation", "principal_id", "session_id")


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
    def __init__(self, version, config):
        """启动受管子进程并建立只在父子间共享的连接通道。"""
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.channel = parent
        self.lock = Lock()
        self.version = version
        try:
            with child:
                self.process = subprocess.Popen(
                    [sys.executable, "-I", str(Path(__file__).with_name("tui_kernel_worker.py")),
                     version, str(config), str(child.fileno())], pass_fds=(child.fileno(),))
        except BaseException:
            parent.close()
            raise

    def connect(self, hello):
        """打开一次实际内核握手。@param hello 原握手。@return 新连接和握手结果。"""
        caller, worker = socket.socketpair()
        caller.settimeout(TIMEOUT)
        try:
            with worker, self.lock:
                self.channel.sendmsg([b"C"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [worker.fileno()]))])
            _send(caller, hello)
            reply = _line(caller)
            if reply.get("nonce") != hello.get("nonce"):
                raise ValueError("内核握手归属不一致")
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


class KernelMux:
    """按受信源绑定及会话归属分配内核。@param config 当前账号运行配置。"""
    def __init__(self, config):
        self.config = config
        self.lock = Lock()
        self.workers = {}
        self.epoch = None
        self.owners = Path("/native/tui-kernel-owners.sqlite")
        with closing(sqlite3.connect(self.owners)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS owners (scope TEXT PRIMARY KEY, version TEXT NOT NULL)")

    def _worker(self, version):
        with self.lock:
            existing = self.workers.get(version)
            if existing and existing.process.poll() is None:
                return existing
            if existing:
                existing.close()
            worker = Worker(version, self.config)
            self.workers[version] = worker
            return worker

    def _owner(self, reservation, fallback):
        scope = json.dumps([reservation[key] for key in FIELDS],separators=(",",":"))
        with closing(sqlite3.connect(self.owners, timeout=10)) as db, db:
            # 先固定新会话的归属，同一份回执和同时提交的请求始终只能读到一个版本。
            db.execute("INSERT OR IGNORE INTO owners(scope,version) VALUES(?,?)", (scope,fallback))
            return db.execute("SELECT version FROM owners WHERE scope=?", (scope,)).fetchone()[0]

    def exchange(self, reader, writer, connection):
        """在原有账号父进程握手下路由一次请求。@param reader 原请求。@param writer 回复。@param connection 父 sender 连接。"""
        from tui_source import _control, _reply
        hello = _control(reader)
        binding = json.loads(self.config.read_bytes())["binding"]
        if hello.get("action") not in ("bind","status") or hello.get("protocol") != 1:
            return
        if str(UUID(hello["nonce"])) != hello["nonce"] or any(hello.get(k)!=binding.get(k) for k in ("account_id","environment_id","generation","release_id")):
            return
        epoch = tuple(binding[k] for k in ("account_id","environment_id","generation","release_id","secret"))
        with self.lock:
            if self.epoch is not None and epoch != self.epoch:
                for worker in self.workers.values():
                    worker.close()
                self.workers.clear()
            self.epoch = epoch
        current = catalog.selection()["active"]
        active = self._worker(current)
        peer, ready = active.connect(hello)
        try:
            if hello["action"] == "status":
                # 空闲状态必须包含仍持旧工具回执的工作进程。
                with self.lock:
                    others=[w for w in self.workers.values() if w is not active and w.process.poll() is None]
                for other in others:
                    old_sock, old = other.connect(hello)
                    old_sock.close()
                    for k in ("idle","receipt_idle"):
                        if k in ready:
                            ready[k] = bool(ready[k] and old.get(k))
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
            owner = self._owner(reservation, current)
            if owner != current:
                peer.close()
                peer, state = self._worker(owner).connect(hello)
                if not state.get("ready"):
                    return
            _send(peer, prep)
            _pipe(connection,peer)
        finally:
            peer.close()

    def close(self):
        """退出前回收各已加载版本的进程。"""
        with self.lock:
            for worker in self.workers.values():
                worker.close()
            self.workers.clear()
