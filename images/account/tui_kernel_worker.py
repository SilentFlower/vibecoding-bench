"""在独立解释器中加载一个不可变 V2 会话内核，仅接收宿主传入的请求连接。"""
import array
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import socket
import sys
from threading import Thread

HOST = Path(__file__).resolve().parent
sys.path.insert(0, str(HOST))
from tui_kernel_catalog import verify


def main():
    """核验运行件，服务宿主传入的已认证连接。@return 父进程关闭通道时退出。"""
    version, config, fd = sys.argv[1:]
    folder, files = verify(version)
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(folder))
    from tui_source import AccountSource, IO_TIMEOUT
    from tui_session import SessionDriver

    class VersionSource(AccountSource):
        """在实际会话驱动开始投递时留下逐预留运行证据。"""
        def _send_handle(self, writer, connection, handle, command):
            origin = Path(sys.modules[handle.__class__.__module__].__file__).resolve()
            relative = origin.relative_to(folder.resolve()).as_posix()
            digest = sha256(origin.read_bytes()).hexdigest()
            if files.get(relative) != digest:
                raise ValueError("会话驱动与已加载内核不一致")
            print(json.dumps({"event":"v2_kernel_execution","kernel":version,"pid":os.getpid(),
                              "module":relative,"module_sha256":digest,
                              "reservation_id":handle.reservation["reservation_id"]}), file=sys.stderr, flush=True)
            return super()._send_handle(writer, connection, handle, command)

    source = VersionSource(Path(config), SessionDriver)
    def serve(conn_fd):
        try:
            with socket.socket(fileno=conn_fd) as conn:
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
                        Thread(target=serve, args=(descriptor,), daemon=True).start()


if __name__ == "__main__":
    main()
