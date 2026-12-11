"""验证纯标准库 SSH 代理隧道、回环桥、CLI 子进程转发及真实回环 sshd 代理贯通。"""
from __future__ import annotations

import base64
import ipaddress
import os
import selectors
import shutil
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from cluster_nodes import NodeConfiguration, NodeHostKeyProbe
from cluster_ssh import PROXY_HELPER, SshNode, probe_host_keys
from cluster_ssh_proxy import (
    ProxyTunnelError,
    loopback_proxy_bridge,
    open_proxy_tunnel,
    read_proxy_file,
    validate_proxy_url,
)


def _pipe_pair(left: socket.socket, right: socket.socket) -> None:
    """在测试 mock 代理内双向转发两个阻塞套接字并正确透传半关闭。

    :param left: 客户端侧套接字。
    :param right: 目标服务侧套接字。
    :return: None。
    """
    left.setblocking(False)
    right.setblocking(False)
    to_left = bytearray()
    to_right = bytearray()
    left_eof = right_eof = False
    left_wr_closed = right_wr_closed = False
    try:
        with selectors.DefaultSelector() as selector:
            while True:
                if left_eof and not to_right and not right_wr_closed:
                    try:
                        right.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    right_wr_closed = True
                if right_eof and not to_left and not left_wr_closed:
                    try:
                        left.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    left_wr_closed = True
                if left_eof and right_eof and not to_left and not to_right:
                    break
                for sock, read_ok, write_ok, tag in (
                    (left, not left_eof, bool(to_left) and not left_wr_closed, 'left'),
                    (right, not right_eof, bool(to_right) and not right_wr_closed, 'right'),
                ):
                    ev = (selectors.EVENT_READ if read_ok else 0) | (selectors.EVENT_WRITE if write_ok else 0)
                    if ev:
                        if sock in selector.get_map():
                            selector.modify(sock, ev, tag)
                        else:
                            selector.register(sock, ev, tag)
                    elif sock in selector.get_map():
                        selector.unregister(sock)
                if not selector.get_map():
                    break
                for key, mask in selector.select(timeout=2.0):
                    if key.data == 'left':
                        if mask & selectors.EVENT_READ:
                            try:
                                chunk = left.recv(32768)
                            except OSError:
                                chunk = b''
                            if not chunk:
                                left_eof = True
                            else:
                                to_right.extend(chunk)
                        if mask & selectors.EVENT_WRITE and to_left:
                            try:
                                n = left.send(to_left)
                                del to_left[:n]
                            except OSError:
                                to_left.clear()
                                left_wr_closed = right_eof = True
                    else:
                        if mask & selectors.EVENT_READ:
                            try:
                                chunk = right.recv(32768)
                            except OSError:
                                chunk = b''
                            if not chunk:
                                right_eof = True
                            else:
                                to_left.extend(chunk)
                        if mask & selectors.EVENT_WRITE and to_right:
                            try:
                                n = right.send(to_right)
                                del to_right[:n]
                            except OSError:
                                to_right.clear()
                                right_wr_closed = left_eof = True
    finally:
        for sock in (left, right):
            try:
                sock.close()
            except OSError:
                pass


class _MockHttpProxyServer(socketserver.ThreadingTCPServer):
    """本地回环 mock HTTP CONNECT 代理，支持认证、响应头粘包与超大头注入。"""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        *,
        expected_auth: tuple[str, str] | None = None,
        sticky_prefix: bytes = b'',
        oversized_header: bool = False,
        target_override: tuple[str, int] | None = None,
    ) -> None:
        self.expected_auth = expected_auth
        self.sticky_prefix = sticky_prefix
        self.oversized_header = oversized_header
        self.target_override = target_override
        self.requests: list[str] = []
        super().__init__(('127.0.0.1', 0), _MockHttpProxyHandler)

    @property
    def port(self) -> int:
        return self.server_address[1]


class _MockHttpProxyHandler(socketserver.BaseRequestHandler):
    """处理单次 HTTP CONNECT 隧道握手并双向转发流量。"""

    def handle(self) -> None:
        server: _MockHttpProxyServer = self.server
        self.request.settimeout(5.0)
        buf = bytearray()
        while b'\r\n\r\n' not in buf:
            chunk = self.request.recv(4096)
            if not chunk:
                return
            buf.extend(chunk)
        head_bytes = bytes(buf.split(b'\r\n\r\n', 1)[0])
        lines = head_bytes.decode('latin-1').split('\r\n')
        request_line = lines[0]
        server.requests.append(request_line)
        headers = {}
        for line in lines[1:]:
            if ':' in line:
                k, v = line.split(':', 1)
                headers[k.strip().lower()] = v.strip()

        if server.oversized_header:
            self.request.sendall(b'HTTP/1.1 200 OK\r\n' + b'X-Pad: ' + b'A' * (17 * 1024) + b'\r\n\r\n')
            return

        if server.expected_auth is not None:
            user, password = server.expected_auth
            expected = 'Basic ' + base64.b64encode(f'{user}:{password}'.encode('utf-8')).decode('ascii')
            if headers.get('proxy-authorization') != expected:
                self.request.sendall(b'HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n')
                return

        parts = request_line.split()
        if len(parts) < 2 or parts[0] != 'CONNECT':
            self.request.sendall(b'HTTP/1.1 400 Bad Request\r\n\r\n')
            return
        authority = parts[1]
        if server.target_override is not None:
            target_host, target_port = server.target_override
        elif authority.startswith('['):
            host_part, port_part = authority[1:].rsplit(']:', 1)
            target_host, target_port = host_part, int(port_part)
        else:
            host_part, port_part = authority.rsplit(':', 1)
            target_host, target_port = host_part, int(port_part)

        try:
            upstream = socket.create_connection((target_host, target_port), timeout=5.0)
        except OSError:
            self.request.sendall(b'HTTP/1.1 502 Bad Gateway\r\n\r\n')
            return

        # 若配置 sticky_prefix，则在同一个 TCP 包内把响应头与后续载荷一起发送，验证粘包不丢字节。
        response = b'HTTP/1.1 200 Connection Established\r\n\r\n' + server.sticky_prefix
        self.request.sendall(response)
        _pipe_pair(self.request, upstream)


class _MockSocks5ProxyServer(socketserver.ThreadingTCPServer):
    """本地回环 mock SOCKS5 代理，支持无认证、RFC 1929 认证及任意 BND.ADDR 类型。"""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        *,
        expected_auth: tuple[str, str] | None = None,
        bnd_atyp: int = 0x01,
        reject_rep: int | None = None,
        target_override: tuple[str, int] | None = None,
    ) -> None:
        self.expected_auth = expected_auth
        self.bnd_atyp = bnd_atyp
        self.reject_rep = reject_rep
        self.target_override = target_override
        self.targets: list[tuple[int, str, int]] = []
        super().__init__(('127.0.0.1', 0), _MockSocks5ProxyHandler)

    @property
    def port(self) -> int:
        return self.server_address[1]


class _MockSocks5ProxyHandler(socketserver.BaseRequestHandler):
    """处理 RFC 1928/1929 握手与 CONNECT 转发。"""

    def _recv_exact(self, count: int) -> bytes:
        buf = bytearray()
        while len(buf) < count:
            chunk = self.request.recv(count - len(buf))
            if not chunk:
                raise EOFError
            buf.extend(chunk)
        return bytes(buf)

    def handle(self) -> None:
        server: _MockSocks5ProxyServer = self.server
        self.request.settimeout(5.0)
        try:
            ver, nmethods = self._recv_exact(2)
            if ver != 0x05:
                return
            methods = self._recv_exact(nmethods)
            if server.expected_auth is not None:
                if 0x02 not in methods:
                    self.request.sendall(b'\x05\xff')
                    return
                self.request.sendall(b'\x05\x02')
                auth_ver = self._recv_exact(1)[0]
                ulen = self._recv_exact(1)[0]
                uname = self._recv_exact(ulen).decode('utf-8')
                plen = self._recv_exact(1)[0]
                passwd = self._recv_exact(plen).decode('utf-8')
                if auth_ver != 0x01 or (uname, passwd) != server.expected_auth:
                    self.request.sendall(b'\x01\x01')
                    return
                self.request.sendall(b'\x01\x00')
            else:
                if 0x00 not in methods:
                    self.request.sendall(b'\x05\xff')
                    return
                self.request.sendall(b'\x05\x00')

            ver, cmd, _rsv, atyp = self._recv_exact(4)
            if ver != 0x05 or cmd != 0x01:
                self.request.sendall(b'\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00')
                return
            if atyp == 0x01:
                host = str(ipaddress.IPv4Address(self._recv_exact(4)))
            elif atyp == 0x04:
                host = str(ipaddress.IPv6Address(self._recv_exact(16)))
            elif atyp == 0x03:
                dlen = self._recv_exact(1)[0]
                host = self._recv_exact(dlen).decode('ascii')
            else:
                self.request.sendall(b'\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00')
                return
            port = struct.unpack('!H', self._recv_exact(2))[0]
            server.targets.append((atyp, host, port))

            if server.reject_rep is not None:
                self.request.sendall(bytes((0x05, server.reject_rep, 0x00, 0x01)) + b'\x00' * 6)
                return

            dial_host, dial_port = server.target_override or (host, port)
            try:
                upstream = socket.create_connection((dial_host, dial_port), timeout=5.0)
            except OSError:
                self.request.sendall(b'\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00')
                return

            if server.bnd_atyp == 0x01:
                bnd = b'\x01' + socket.inet_aton('127.0.0.1')
            elif server.bnd_atyp == 0x04:
                bnd = b'\x04' + ipaddress.IPv6Address('::1').packed
            else:
                domain = b'proxy.internal.test'
                bnd = b'\x03' + bytes((len(domain),)) + domain
            self.request.sendall(b'\x05\x00\x00' + bnd + struct.pack('!H', server.port))
            _pipe_pair(self.request, upstream)
        except EOFError:
            return


class _EchoServer(socketserver.ThreadingTCPServer):
    """简单回显与可选首包横幅的本地目标服务。"""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, *, banner: bytes = b'', close_after_eof_reply: bytes = b'') -> None:
        self.banner = banner
        self.close_after_eof_reply = close_after_eof_reply
        super().__init__(('127.0.0.1', 0), _EchoHandler)

    @property
    def port(self) -> int:
        return self.server_address[1]


class _EchoHandler(socketserver.BaseRequestHandler):
    """收到连接先发横幅，持续回显直到对端半关闭，并可追加收尾回复。"""

    def handle(self) -> None:
        server: _EchoServer = self.server
        if server.banner:
            self.request.sendall(server.banner)
        while True:
            data = self.request.recv(65536)
            if not data:
                break
            self.request.sendall(data)
        if server.close_after_eof_reply:
            self.request.sendall(server.close_after_eof_reply)


class ClusterSshProxyTests(unittest.TestCase):
    """覆盖 URL 校验、HTTP CONNECT、SOCKS5/5h、回环桥、CLI 子进程与凭据脱敏。"""

    def _start_server(self, server: socketserver.TCPServer) -> socketserver.TCPServer:
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def test_validate_proxy_url_accepts_valid_and_rejects_invalid(self) -> None:
        """校验仅放行 http/socks5/socks5h，拒绝空白、控制符、缺端口及路径/查询/片段。:return: None。"""
        valid = [
            'http://127.0.0.1',
            'http://127.0.0.1:8080',
            'http://user:pass@proxy.example.com:3128',
            'http://u%401:p%3As@[::1]:8080/',
            'socks5://127.0.0.1:1080',
            'socks5h://alice:s3cr3t@proxy.internal:1080',
            'socks5://user@127.0.0.1:1080',
        ]
        for url in valid:
            with self.subTest(valid=url):
                self.assertEqual(url, validate_proxy_url(url))

        invalid = [
            '',
            '   ',
            ' http://127.0.0.1:8080',
            'http://127.0.0.1:8080\n',
            'http://u:p\x00@127.0.0.1:8080',
            'https://127.0.0.1:8443',
            'ftp://127.0.0.1:21',
            'socks4://127.0.0.1:1080',
            'socks5://127.0.0.1',
            'http://:8080',
            'http://127.0.0.1:0',
            'http://127.0.0.1:70000',
            'http://127.0.0.1:8080/path',
            'http://127.0.0.1:8080?a=1',
            'http://127.0.0.1:8080?',
            'http://127.0.0.1:8080#frag',
            'http://127.0.0.1:8080#',
            'socks5://' + ('u' * 256) + ':p@127.0.0.1:1080',
            'HTTP://127.0.0.1:8080',
        ]
        for url in invalid:
            with self.subTest(invalid=url), self.assertRaises(ValueError):
                validate_proxy_url(url)

    def test_http_connect_no_auth_basic_auth_sticky_bytes_and_ipv6_target(self) -> None:
        """HTTP CONNECT 支持无认证、Basic 认证、粘包 SSH 横幅回吐、IPv6 方括号及套接字保活选项。:return: None。"""
        echo = self._start_server(_EchoServer())
        proxy_no_auth = self._start_server(_MockHttpProxyServer())
        with open_proxy_tunnel(f'http://127.0.0.1:{proxy_no_auth.port}', '127.0.0.1', echo.port, timeout=5.0) as sock:
            self.assertEqual(1, sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))
            self.assertNotEqual(0, sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE))
            sock.sendall(b'hello-http-noauth')
            self.assertEqual(b'hello-http-noauth', sock.recv(1024))

        sticky_banner = b'SSH-2.0-OpenSSH_9.6\r\n'
        secret_user = 'user@corp'
        secret_pass = 'p:ss/word#99'
        proxy_auth = self._start_server(
            _MockHttpProxyServer(
                expected_auth=(secret_user, secret_pass),
                sticky_prefix=sticky_banner,
                target_override=('127.0.0.1', echo.port),
            )
        )
        proxy_url = f'http://user%40corp:p%3Ass%2Fword%2399@127.0.0.1:{proxy_auth.port}'
        with open_proxy_tunnel(proxy_url, '2001:db8::1', 2222, timeout=5.0) as sock:
            # 验证粘包字节首先被无损回吐，且后续正常流量继续透传。
            self.assertEqual(sticky_banner[:10], sock.recv(10))
            self.assertEqual(sticky_banner[10:], sock.recv(64))
            sock.sendall(b'after-sticky')
            self.assertEqual(b'after-sticky', sock.recv(64))
        self.assertEqual('CONNECT [2001:db8::1]:2222 HTTP/1.1', proxy_auth.requests[-1])

        bad_url = f'http://wronguser:wrong-secret-token@127.0.0.1:{proxy_auth.port}'
        with self.assertRaises(ProxyTunnelError) as failure:
            open_proxy_tunnel(bad_url, '127.0.0.1', echo.port, timeout=5.0)
        self.assertIn('407', str(failure.exception))
        for sensitive in ('wronguser', 'wrong-secret-token', bad_url):
            self.assertNotIn(sensitive, str(failure.exception))

        oversized = self._start_server(_MockHttpProxyServer(oversized_header=True))
        with self.assertRaises(ProxyTunnelError):
            open_proxy_tunnel(f'http://127.0.0.1:{oversized.port}', '127.0.0.1', echo.port, timeout=5.0)

    def test_socks5_no_auth_rfc1929_auth_atyp_and_bnd_addr_variants(self) -> None:
        """SOCKS5/5h 支持无认证与 RFC 1929 认证、IPv4/IPv6/域名目标及三类 BND.ADDR 完整读取。:return: None。"""
        echo = self._start_server(_EchoServer(banner=b'BANNER-OK\n'))

        for bnd_atyp, scheme, target_host, expected_atyp in (
            (0x01, 'socks5', '127.0.0.1', 0x01),
            (0x04, 'socks5', '2001:db8::5', 0x04),
            (0x03, 'socks5h', 'node.internal.test', 0x03),
        ):
            proxy = self._start_server(
                _MockSocks5ProxyServer(bnd_atyp=bnd_atyp, target_override=('127.0.0.1', echo.port))
            )
            with self.subTest(bnd_atyp=bnd_atyp, target_host=target_host):
                with open_proxy_tunnel(f'{scheme}://127.0.0.1:{proxy.port}', target_host, 2200, timeout=5.0) as sock:
                    self.assertEqual(b'BANNER-OK\n', sock.recv(64))
                    sock.sendall(b'ping-socks5')
                    self.assertEqual(b'ping-socks5', sock.recv(64))
                self.assertEqual((expected_atyp, target_host, 2200), proxy.targets[-1])

        proxy_auth = self._start_server(
            _MockSocks5ProxyServer(
                expected_auth=('ops@node', 's3cr3t:pw'),
                bnd_atyp=0x03,
                target_override=('127.0.0.1', echo.port),
            )
        )
        ok_url = f'socks5h://ops%40node:s3cr3t%3Apw@127.0.0.1:{proxy_auth.port}'
        with open_proxy_tunnel(ok_url, 'remote.example.test', 22, timeout=5.0) as sock:
            self.assertEqual(b'BANNER-OK\n', sock.recv(64))
            sock.sendall(b'auth-ok')
            self.assertEqual(b'auth-ok', sock.recv(64))

        bad_url = f'socks5://ops%40node:leaked-socks-secret@127.0.0.1:{proxy_auth.port}'
        with self.assertRaises(ProxyTunnelError) as failure:
            open_proxy_tunnel(bad_url, '127.0.0.1', echo.port, timeout=5.0)
        for sensitive in ('ops@node', 'leaked-socks-secret', bad_url):
            self.assertNotIn(sensitive, str(failure.exception))

        rejected = self._start_server(_MockSocks5ProxyServer(reject_rep=0x05))
        with self.assertRaises(ProxyTunnelError) as failure:
            open_proxy_tunnel(f'socks5://127.0.0.1:{rejected.port}', '127.0.0.1', echo.port, timeout=5.0)
        self.assertIn('5', str(failure.exception))

    def test_loopback_proxy_bridge_forwards_sticky_http_and_socks5_and_cleans_up(self) -> None:
        """loopback_proxy_bridge 正确透传粘包字节与 SOCKS5 流量，退出后立即释放本地监听。:return: None。"""
        echo = self._start_server(_EchoServer())
        http_proxy = self._start_server(
            _MockHttpProxyServer(expected_auth=('u', 'p'), sticky_prefix=b'SSH-2.0-STICKY\r\n')
        )
        socks_proxy = self._start_server(_MockSocks5ProxyServer(expected_auth=('su', 'sp')))

        for proxy_url, expected_prefix in (
            (f'http://u:p@127.0.0.1:{http_proxy.port}', b'SSH-2.0-STICKY\r\n'),
            (f'socks5://su:sp@127.0.0.1:{socks_proxy.port}', b''),
        ):
            with self.subTest(proxy=proxy_url):
                with loopback_proxy_bridge(proxy_url, '127.0.0.1', echo.port, timeout=5.0) as (host, port):
                    self.assertEqual('127.0.0.1', host)
                    with socket.create_connection((host, port), timeout=5.0) as client:
                        if expected_prefix:
                            self.assertEqual(expected_prefix, client.recv(len(expected_prefix)))
                        client.sendall(b'bridge-payload')
                        self.assertEqual(b'bridge-payload', client.recv(64))
                with self.assertRaises(OSError):
                    socket.create_connection((host, port), timeout=0.5)

    def test_cli_stdio_full_duplex_half_close_and_permission_guards(self) -> None:
        """CLI 子进程在 HTTP 粘包和 SOCKS5 下全双工转发并处理半关闭，权限违规与失败不泄露凭据。:return: None。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)

        echo = self._start_server(_EchoServer(close_after_eof_reply=b'::EOF-ACK'))
        http_proxy = self._start_server(
            _MockHttpProxyServer(expected_auth=('cli-u', 'cli-secret-http'), sticky_prefix=b'PRE:')
        )
        socks_proxy = self._start_server(_MockSocks5ProxyServer(expected_auth=('cli-s', 'cli-secret-socks')))

        for name, url, prefix in (
            ('http.proxy', f'http://cli-u:cli-secret-http@127.0.0.1:{http_proxy.port}', b'PRE:'),
            ('socks.proxy', f'socks5h://cli-s:cli-secret-socks@127.0.0.1:{socks_proxy.port}', b''),
        ):
            proxy_file = root / name
            proxy_file.write_text(url + '\n')
            proxy_file.chmod(0o600)
            with self.subTest(name=name):
                proc = subprocess.Popen(
                    [sys.executable, str(PROXY_HELPER), '--proxy-file', str(proxy_file),
                     '--host', '127.0.0.1', '--port', str(echo.port)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                stdout, stderr = proc.communicate(b'hello-cli-halfclose', timeout=5)
                self.assertEqual(0, proc.returncode, stderr.decode(errors='replace'))
                self.assertEqual(prefix + b'hello-cli-halfclose::EOF-ACK', stdout)
                self.assertEqual(b'', stderr)

        # 权限过宽（0644）、符号链接与认证失败均拒绝且 stderr 不得包含凭据。
        bad_perm = root / 'bad-perm.proxy'
        bad_secret = 'top-secret-password-999'
        bad_url = f'http://admin:{bad_secret}@127.0.0.1:{http_proxy.port}'
        bad_perm.write_text(bad_url + '\n')
        bad_perm.chmod(0o644)
        with self.assertRaisesRegex(ValueError, '权限'):
            read_proxy_file(bad_perm)
        result = subprocess.run(
            [sys.executable, str(PROXY_HELPER), '--proxy-file', str(bad_perm),
             '--host', '127.0.0.1', '--port', str(echo.port)],
            input=b'', capture_output=True, timeout=5, check=False,
        )
        self.assertNotEqual(0, result.returncode)
        self.assertNotIn(bad_secret.encode(), result.stderr)
        self.assertNotIn(b'admin', result.stderr)

        bad_perm.chmod(0o600)
        symlink_file = root / 'link.proxy'
        symlink_file.symlink_to(bad_perm)
        with self.assertRaises(OSError):
            read_proxy_file(symlink_file)
        result_link = subprocess.run(
            [sys.executable, str(PROXY_HELPER), '--proxy-file', str(symlink_file),
             '--host', '127.0.0.1', '--port', str(echo.port)],
            input=b'', capture_output=True, timeout=5, check=False,
        )
        self.assertNotEqual(0, result_link.returncode)
        self.assertNotIn(bad_secret.encode(), result_link.stderr)

        # 合法 0600 文件但认证被代理拒绝：stderr 不得泄露 URL 或密码。
        result_auth = subprocess.run(
            [sys.executable, str(PROXY_HELPER), '--proxy-file', str(bad_perm),
             '--host', '127.0.0.1', '--port', str(echo.port)],
            input=b'', capture_output=True, timeout=5, check=False,
        )
        self.assertNotEqual(0, result_auth.returncode)
        self.assertNotIn(bad_secret.encode(), result_auth.stderr)
        self.assertNotIn(b'127.0.0.1', result_auth.stderr)


@unittest.skipUnless(
    os.geteuid() == 0 and shutil.which('sshd') and shutil.which('ssh-keygen'),
    '真实代理贯通 sshd 验证需要隔离开发环境的 sshd 和 root',
)
class RealSshThroughProxyTests(unittest.TestCase):
    """使用隔离本地 sshd 验证 probe_host_keys 与 SshNode 经 HTTP/SOCKS5 代理真实建连与隧道转发。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.host_key_path = self.root / 'host'
        self.identity_path = self.root / 'identity'
        for path in (self.host_key_path, self.identity_path):
            subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(path)],
                           check=True, capture_output=True)
        authorized = self.root / 'authorized_keys'
        authorized.write_text(self.identity_path.with_suffix('.pub').read_text())
        authorized.chmod(0o600)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            self.sshd_port = listener.getsockname()[1]
        privilege = Path('/run/sshd')
        privilege.mkdir(mode=0o755, exist_ok=True)
        sshd_cfg = self.root / 'sshd_config'
        sshd_cfg.write_text(
            f'Port {self.sshd_port}\n'
            'ListenAddress 127.0.0.1\n'
            f'HostKey {self.host_key_path}\n'
            f'PidFile {self.root / "sshd.pid"}\n'
            f'AuthorizedKeysFile {authorized}\n'
            'StrictModes no\n'
            'PermitRootLogin yes\n'
            'PasswordAuthentication no\n'
            'KbdInteractiveAuthentication no\n'
            'PubkeyAuthentication yes\n'
            'UsePAM yes\n'
            'AllowUsers root\n'
            'AllowTcpForwarding yes\n'
            'AllowStreamLocalForwarding yes\n'
            'LogLevel QUIET\n'
        )
        self.sshd = subprocess.Popen(
            [shutil.which('sshd'), '-D', '-e', '-f', str(sshd_cfg)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(self._stop_sshd)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.sshd.poll() is not None:
                self.fail('隔离 sshd 提前退出')
            try:
                with socket.create_connection(('127.0.0.1', self.sshd_port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.025)
        else:
            self.fail('隔离 sshd 未监听')
        self.host_key = ' '.join(self.host_key_path.with_suffix('.pub').read_text().split()[:2])

    def _stop_sshd(self) -> None:
        self.sshd.terminate()
        try:
            self.sshd.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.sshd.kill()
            self.sshd.wait(timeout=3)

    def _start_server(self, server: socketserver.TCPServer) -> socketserver.TCPServer:
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def test_probe_host_keys_and_ssh_node_command_and_tunnel_via_http_and_socks5(self) -> None:
        """经真实 HTTP CONNECT 和 SOCKS5 代理探测公钥、执行命令、建立隧道，且进程参数零凭据暴露。:return: None。"""
        http_secret = 'http-ssh-proxy-secret'
        socks_secret = 'socks-ssh-proxy-secret'
        http_proxy = self._start_server(_MockHttpProxyServer(expected_auth=('hu', http_secret)))
        socks_proxy = self._start_server(_MockSocks5ProxyServer(expected_auth=('su', socks_secret)))

        config = NodeConfiguration(
            name='代理回环节点', host='127.0.0.1', port=self.sshd_port,
            username='root', host_key=self.host_key, data_root='/srv/synthetic-proxy-node',
        )
        node = SshNode('f' * 32, config, self.root / 'private', self.root / 'transport')
        node.save_identity(self.identity_path.read_text())
        self.addCleanup(node.close)

        for label, proxy_url, secret, server in (
            ('http', f'http://hu:{http_secret}@127.0.0.1:{http_proxy.port}', http_secret, http_proxy),
            ('socks5', f'socks5://su:{socks_secret}@127.0.0.1:{socks_proxy.port}', socks_secret, socks_proxy),
        ):
            with self.subTest(label=label):
                probe = NodeHostKeyProbe(host='127.0.0.1', port=self.sshd_port, proxy_connection=proxy_url)
                keys = probe_host_keys(probe, proxy_connection=probe.proxy_connection)
                self.assertTrue(any(item['key'] == self.host_key for item in keys))

                node.save_proxy(proxy_url)
                arguments = node._arguments(reuse_control=False)
                self.assertNotIn(secret, ' '.join(arguments))
                self.assertNotIn(proxy_url, ' '.join(arguments))
                self.assertIn('ProxyJump=none', arguments)
                self.assertIn('ForwardAgent=no', arguments)
                self.assertEqual(b'ok-' + label.encode(), node._command(f'printf ok-{label}'))

                # 验证隧道经代理建立且 /proc/<pid>/cmdline 与 environ 不含代理密码。
                echo_srv = self._start_server(_EchoServer())
                sock_path = node._forward('proxy-echo', f'127.0.0.1:{echo_srv.port}')
                proc = node.processes['proxy-echo']
                self.assertNotIn(secret.encode(), Path(f'/proc/{proc.pid}/cmdline').read_bytes())
                self.assertNotIn(secret.encode(), Path(f'/proc/{proc.pid}/environ').read_bytes())
                # ssh -L 在 bind() 创建本地 socket 文件与 listen() 之间存在微秒级窗口，短暂等待监听就绪。
                connect_deadline = time.monotonic() + 2.0
                while True:
                    client = socket.socket(socket.AF_UNIX)
                    client.settimeout(5)
                    try:
                        client.connect(str(sock_path))
                        break
                    except ConnectionRefusedError:
                        client.close()
                        if time.monotonic() >= connect_deadline or proc.poll() is not None:
                            raise
                        time.sleep(0.02)
                with client:
                    client.sendall(b'tunnel-via-' + label.encode())
                    self.assertEqual(b'tunnel-via-' + label.encode(), client.recv(64))
                node.close()

        self.assertGreaterEqual(len(http_proxy.requests), 3)
        self.assertGreaterEqual(len(socks_proxy.targets), 3)

        node.remove_proxy()
        self.assertIsNone(node.read_proxy())
        self.assertIn('ProxyCommand=none', node._arguments(reuse_control=False))


if __name__ == '__main__':
    unittest.main()
