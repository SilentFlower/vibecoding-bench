"""在独立解释器中加载一个不可变 V2 会话内核，仅接收宿主传入的请求连接。"""
import array
from contextlib import closing, ExitStack, suppress
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import sqlite3
from stat import S_ISREG, S_IWUSR
import sys
from threading import Thread
from time import monotonic

HOST = Path(__file__).resolve().parent
sys.path.insert(0, str(HOST))
# -I 会移除脚本目录；先固定宿主路径，再装入不随制品切换的模块。
from runtime_files import directory_fd  # noqa: E402
from tui_kernel_admission import coordinated_driver  # noqa: E402
from tui_kernel_catalog import verify  # noqa: E402
from tui_kernel_mux import FIELDS, _line, record_completion, record_owner  # noqa: E402


def _allow_private_mod_refresh(private_mod, members):
    # 已发布的内核使用 copytree 重装 Mod，它会把制品的 0444 复制到账号 HOME。
    # 冷起前仅打开清单内已有的私有副本，固定目录和文件后才补属主写位。
    for member in members:
        target = private_mod / member
        try:
            with ExitStack() as opened:
                parent = directory_fd(target.parent)
                opened.callback(os.close, parent)
                fd = os.open(target.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                opened.callback(os.close, fd)
                info = os.fstat(fd)
                if not S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
                    raise ValueError("内核 Mod 私有副本归属无效")
                if not info.st_mode & S_IWUSR:
                    os.fchmod(fd, 0o600)
        except FileNotFoundError:
            continue


def _retirable(source):
    with source.lock:
        if source.connections:
            return False
        driver = source.driver
        if driver is None:
            return True
        if not driver.idle():
            return False
        # 父会话结束后，后台 Agent 的启动回执仍可能有效。等待现有授权自然过期。
        with driver.lock:
            return not any(offer.until > monotonic() for offer in driver.background_agents.values())


def _scope_busy(source, scope):
    # 原调用方可能在公开末帧之后立刻继续。只等待已结束进程回收私有目录。
    with source.lock:
        driver = source.driver
    if driver is None:
        return False
    deadline = monotonic() + 3
    with driver.lock:
        while True:
            if (any(waiter.actor_key[:5] == scope for waiter in driver.waiters)
                    or any(key[:5] == scope and grant.until > monotonic()
                           for key, grant in driver.background_agents.items())):
                return True
            actors = [actor for key, actor in driver.sessions.items() if key[:5] == scope]
            if not actors:
                return False
            for actor in actors:
                with actor.changed:
                    if not actor.dead.is_set() and not (actor.finished and not actor.expected):
                        return True
            left = deadline - monotonic()
            if left <= 0:
                return True
            driver.lock.wait(left)


def main():
    """核验运行件，服务宿主传入的已认证连接。@return 父进程关闭通道时退出。"""
    version, config, fd, budget, worker_id = sys.argv[1:]
    folder, files = verify(version, allow_image=True)
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(folder))
    from tui_source import AccountSource, IO_TIMEOUT
    from tui_session import SessionDriver

    mod_members = [name.removeprefix("tui-mod/") for name in files if name.startswith("tui-mod/")]

    def module_evidence(instance):
        origin = Path(sys.modules[type(instance).__module__].__file__).resolve()
        relative = origin.relative_to(folder.resolve()).as_posix()
        digest = sha256(origin.read_bytes()).hexdigest()
        if files.get(relative) != digest:
            raise ValueError("会话驱动与已加载内核不一致")
        return relative, digest

    class VersionSource(AccountSource):
        """在实际会话驱动开始投递时留下逐预留运行证据。"""
        def _send_handle(self, writer, connection, handle, command):
            relative, digest = module_evidence(handle)
            event = {"event": "v2_kernel_execution", "kernel": version, "pid": os.getpid(),
                     "module": relative, "module_sha256": digest,
                     "reservation_id": handle.reservation["reservation_id"]}
            direct = getattr(getattr(handle, "actor", None), "direct", None)
            if direct is not None:
                event["direct_module"], event["direct_module_sha256"] = module_evidence(direct)
            if handle.kind != "continuation":
                _, private_mod = handle.actor.driver.launcher.session_paths(command)
                _allow_private_mod_refresh(private_mod, mod_members)
            actor = record_owner(handle.reservation, version, handle.actor.identity)
            revision = handle.actor.receipt_revision
            print(json.dumps(event), file=sys.stderr, flush=True)
            result = super()._send_handle(writer, connection, handle, command)
            if revision and handle.completed and handle.actor.expected is None:
                # 恢复档仍供合法分叉读取；完成标志只表示下一个普通新问可以跟随活动内核。
                with suppress(sqlite3.Error):
                    record_completion(actor, revision)
            return result

    source = VersionSource(Path(config), coordinated_driver(SessionDriver, budget, worker_id))
    def serve(conn_fd, operation):
        try:
            with socket.socket(fileno=conn_fd) as conn:
                if operation == b"I":
                    conn.sendall(b"1" if _retirable(source) else b"0")
                    return
                if operation == b"H":
                    supported = getattr(SessionDriver, "interrupted_receipt_handoff", 0) == 1
                    conn.sendall(b"1" if supported else b"0")
                    return
                if operation == b"S":
                    conn.settimeout(1)
                    scope = tuple(_line(conn)["scope"])
                    if len(scope) != len(FIELDS):
                        return
                    busy = _scope_busy(source, scope)
                    conn.sendall(b"1" if busy else b"0")
                    return
                if operation != b"C":
                    return
                conn.settimeout(IO_TIMEOUT)
                with conn.makefile("rb") as reader, conn.makefile("wb", buffering=0) as writer:
                    source.exchange(reader, writer, conn)
        except (OSError, EOFError, ValueError):
            return
    channel = socket.socket(fileno=int(fd))
    with closing(source), channel:
        while True:
            data, ancillary, _, _ = channel.recvmsg(1, socket.CMSG_SPACE(array.array("i").itemsize))
            if not data:
                break
            for level, typ, raw in ancillary:
                if level == socket.SOL_SOCKET and typ == socket.SCM_RIGHTS:
                    descriptors = array.array("i")
                    descriptors.frombytes(raw)
                    for descriptor in descriptors:
                        Thread(target=serve, args=(descriptor, data), daemon=True).start()


if __name__ == "__main__":
    main()
