"""在 AGY 刷新容器内确认 OAuth 代理隧道是否建立，原生 CLI 独占 TLS 和刷新凭据。"""
import os
import sys
from select import select
from socket import SHUT_WR, create_connection, socket
from socketserver import StreamRequestHandler, ThreadingTCPServer
from subprocess import run
from threading import Event, Thread
from urllib.parse import urlsplit


class _RefreshConnection(StreamRequestHandler):
    """按原线路转发连接，只在向 CLI 交付 OAuth 隧道之前重试代理握手。"""

    # 请求行读完后直接转发同一套接字，避免缓冲区吞掉首段数据。
    rbufsize = 0

    def _forward(self, remote: socket) -> None:
        """双向透传后续字节，两端分别半关闭。@param remote 上游连接。@return 无。"""
        peers = {self.connection: remote, remote: self.connection}
        while peers:
            for source in select(list(peers), [], [])[0]:
                block = source.recv(65536)
                if block:
                    peers[source].sendall(block)
                else:
                    peers.pop(source).shutdown(SHUT_WR)

    def handle(self) -> None:
        """只复制 CONNECT 头，隧道内的密文始终单次传递。@return 无。"""
        try:
            line = self.rfile.readline()
            if line.lower().split()[:2] != [b'connect', b'oauth2.googleapis.com:443']:
                with create_connection(self.server.upstream) as remote:
                    remote.sendall(line)
                    self._forward(remote)
                return
            head = bytearray(line)
            while True:
                part = self.rfile.readline()
                if not part:
                    return
                head.extend(part)
                if part == b'\r\n':
                    break
            # 沿用受管代理的 10 秒握手预算，两次建连均在原生 models 的 45 秒窗口内。
            for _ in range(2):
                try:
                    with create_connection(self.server.upstream, timeout=10) as remote:
                        remote.sendall(head)
                        # 只需 HTTP 版本和三位状态码。原因短语和剩余响应直接透传。
                        with remote.makefile('rb', buffering=0) as response:
                            status = response.readline(len(b'HTTP/1.1 503 '))
                        if not status or status.split()[1:2] in ([b'502'], [b'503'], [b'504']):
                            continue
                        # 必须先记账再交付响应。即使交付后立刻断线，也按可能已消费令牌处理。
                        self.server.released.set()
                        self.connection.sendall(status)
                        remote.settimeout(None)
                        self._forward(remote)
                        return
                except OSError:
                    if self.server.released.is_set():
                        return
            self.server.unavailable.set()
            self.connection.sendall(b'HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
        except OSError:
            # 容器退出或对端断开时只关闭连接，避免把私有代理信息写入日志。
            return


def _run(arguments: list[str]) -> int:
    """在私有回环内运行一次原厂刷新。@param arguments 已核对的原厂命令。@return 受控进程退出码。"""
    proxy = urlsplit(os.environ['HTTPS_PROXY'])
    with ThreadingTCPServer(('127.0.0.1', 0), _RefreshConnection) as server:
        server.daemon_threads = True
        server.upstream = (proxy.hostname, proxy.port or 80)
        server.released = Event()
        server.unavailable = Event()
        # 原厂仍按原代理配置生成认证头。父进程不解析或记录认证值。
        userinfo, separator, _ = proxy.netloc.rpartition('@')
        local = f'http://{userinfo}{separator}127.0.0.1:{server.server_address[1]}'
        env = dict(os.environ, HTTP_PROXY=local, HTTPS_PROXY=local, ALL_PROXY=local)
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            status = run(arguments, env=env).returncode
        finally:
            server.shutdown()
        # 此退出码只由本次连接观测产生。原厂退出码和日志文本均不能充当未发送证明。
        if server.unavailable.is_set() and not server.released.is_set():
            return os.EX_TEMPFAIL
        return int(status != 0)


if __name__ == '__main__':
    sys.exit(_run([sys.argv[1], *sys.argv[3:]]))
