"""在独立解释器中加载一个不可变 V2 会话内核，仅接收宿主传入的请求连接。"""
import array
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import sys
from threading import Thread
from time import monotonic

HOST = Path(__file__).resolve().parent
sys.path.insert(0, str(HOST))
from tui_kernel_catalog import verify
from tui_kernel_mux import record_owner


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


def main():
    """核验运行件，服务宿主传入的已认证连接。@return 父进程关闭通道时退出。"""
    version, config, fd = sys.argv[1:]
    folder, files = verify(version)
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(folder))
    from tui_source import AccountSource, IO_TIMEOUT
    from tui_session import SessionDriver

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
            record_owner(handle.reservation, version)
            print(json.dumps(event), file=sys.stderr, flush=True)
            return super()._send_handle(writer, connection, handle, command)

    source = VersionSource(Path(config), SessionDriver)
    def serve(conn_fd, operation):
        try:
            with socket.socket(fileno=conn_fd) as conn:
                if operation == b"I":
                    conn.sendall(b"1" if _retirable(source) else b"0")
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
