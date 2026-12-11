"""纯标准库 SSH 代理隧道与本地回环桥接，严禁在日志、报错或参数中暴露代理凭据。"""
from __future__ import annotations

import argparse
import base64
import errno
import ipaddress
import os
import selectors
import signal
import socket
import struct
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from stat import S_ISREG, S_ISSOCK
from typing import Iterator
from urllib.parse import unquote, urlsplit


_ALLOWED_SCHEMES = frozenset(('http', 'socks5', 'socks5h'))
_HEADER_LIMIT = 16 * 1024
_PROXY_FILE_LIMIT = 8 * 1024
_RELAY_BUFFER_LIMIT = 64 * 1024
_RELAY_CHUNK_SIZE = 32 * 1024


class ProxyTunnelError(OSError):
    """代理握手或隧道转发失败的脱敏异常，不包含代理地址或凭据。"""


class ProxyTunnelSocket:
    """封装已通过代理握手的 TCP 套接字，并无损回吐握手阶段多读的粘包字节。

    :param sock: 已建立隧道的底层 TCP 套接字。
    :param buffered: 代理响应头后已提前读入用户态的剩余字节。
    """

    def __init__(self, sock: socket.socket, buffered: bytes = b'') -> None:
        """保存底层套接字与预读缓冲区。

        :param sock: 底层 TCP 套接字。
        :param buffered: 预读剩余字节。
        :return: None。
        """
        self._sock = sock
        self._buffer = bytearray(buffered)

    def drain_buffered(self) -> bytes:
        """一次性取出并清空握手阶段多读的缓冲字节，供 selectors 事件循环首轮发送。

        :return: 预读字节串；无剩余字节时返回空字节串。
        """
        if not self._buffer:
            return b''
        data = bytes(self._buffer)
        self._buffer.clear()
        return data

    def recv(self, bufsize: int, flags: int = 0) -> bytes:
        """优先回吐预读缓冲，避免丢失紧随 HTTP 200 响应头的 SSH 横幅字节。

        :param bufsize: 单次最多读取的字节数。
        :param flags: 透传给底层套接字的读取标志。
        :return: 读取到的字节串。
        """
        if self._buffer:
            if flags & getattr(socket, 'MSG_PEEK', 0):
                return bytes(self._buffer[:bufsize])
            if flags == 0:
                chunk = bytes(self._buffer[:bufsize])
                del self._buffer[:bufsize]
                return chunk
        return self._sock.recv(bufsize, flags)

    def recv_into(self, buffer, nbytes: int = 0, flags: int = 0) -> int:
        """将预读缓冲或底层套接字数据写入调用方缓冲区。

        :param buffer: 可写字节缓冲区。
        :param nbytes: 最多写入字节数，0 表示使用缓冲区长度。
        :param flags: 套接字标志。
        :return: 实际写入字节数。
        """
        view = memoryview(buffer)
        limit = len(view) if nbytes == 0 else min(len(view), nbytes)
        if self._buffer and flags == 0:
            count = min(limit, len(self._buffer))
            view[:count] = self._buffer[:count]
            del self._buffer[:count]
            return count
        return self._sock.recv_into(buffer, nbytes, flags)

    def send(self, data: bytes | bytearray | memoryview, flags: int = 0) -> int:
        """向隧道对端发送数据。

        :param data: 待发送字节。
        :param flags: 套接字发送标志。
        :return: 实际发送字节数。
        """
        return self._sock.send(data, flags)

    def sendall(self, data: bytes | bytearray | memoryview, flags: int = 0) -> None:
        """完整发送所有字节。

        :param data: 待发送字节。
        :param flags: 套接字发送标志。
        :return: None。
        """
        self._sock.sendall(data, flags)

    def shutdown(self, how: int) -> None:
        """关闭底层套接字读或写方向。

        :param how: socket.SHUT_RD / SHUT_WR / SHUT_RDWR。
        :return: None。
        """
        self._sock.shutdown(how)

    def close(self) -> None:
        """关闭底层套接字并清空缓冲。

        :return: None。
        """
        self._buffer.clear()
        self._sock.close()

    def fileno(self) -> int:
        """返回底层文件描述符以支持 selectors 注册。

        :return: 文件描述符编号。
        """
        return self._sock.fileno()

    def setblocking(self, flag: bool) -> None:
        """设置底层套接字阻塞模式。

        :param flag: True 为阻塞，False 为非阻塞。
        :return: None。
        """
        self._sock.setblocking(flag)

    def settimeout(self, value: float | None) -> None:
        """设置底层套接字超时。

        :param value: 秒数或 None。
        :return: None。
        """
        self._sock.settimeout(value)

    def gettimeout(self) -> float | None:
        """读取底层套接字超时设置。

        :return: 超时秒数或 None。
        """
        return self._sock.gettimeout()

    def getsockopt(self, level: int, optname: int, buflen: int | None = None):
        """读取底层套接字选项。

        :param level: 协议层。
        :param optname: 选项名。
        :param buflen: 可选缓冲区长度。
        :return: 选项值。
        """
        if buflen is None:
            return self._sock.getsockopt(level, optname)
        return self._sock.getsockopt(level, optname, buflen)

    def setsockopt(self, level: int, optname: int, value) -> None:
        """设置底层套接字选项。

        :param level: 协议层。
        :param optname: 选项名。
        :param value: 选项值。
        :return: None。
        """
        self._sock.setsockopt(level, optname, value)

    def __enter__(self) -> ProxyTunnelSocket:
        """进入上下文返回自身。:return: 当前封装套接字。"""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        """退出上下文时关闭套接字。:return: None。"""
        self.close()

    def __getattr__(self, name: str):
        """透传其余只读套接字属性。

        :param name: 属性名。
        :return: 底层套接字对应属性。
        """
        return getattr(self._sock, name)


def validate_proxy_url(raw: str) -> str:
    """严格校验节点 SSH 代理连接 URL，仅允许 http、socks5、socks5h。

    :param raw: 待校验的代理 URL 原文。
    :return: 通过校验的原始代理 URL。
    """
    if not isinstance(raw, str) or not raw or len(raw) > 4096:
        raise ValueError('代理连接格式无效')
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in raw):
        raise ValueError('代理连接不能包含空白或控制字符')
    if '?' in raw or '#' in raw:
        raise ValueError('代理连接不允许包含查询参数或片段')
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        raise ValueError('代理连接格式无效') from None
    if parsed.scheme not in _ALLOWED_SCHEMES or not raw.startswith(parsed.scheme + '://'):
        raise ValueError('代理协议仅支持 http、socks5 或 socks5h')
    if parsed.path not in ('', '/') or parsed.query or parsed.fragment:
        raise ValueError('代理连接不允许包含路径、查询或片段')
    host = parsed.hostname
    # Rust url::Url 序列化 http://host:80 时会省略默认 80 端口，需与网关规范 URL 保持一致。
    if port is None and parsed.scheme == 'http':
        port = 80
    if not host or port is None or not 1 <= port <= 65535:
        raise ValueError('代理连接必须包含有效主机和端口')
    if '%' in host:
        raise ValueError('代理主机格式无效')
    try:
        ipaddress.ip_address(host)
    except ValueError:
        try:
            ascii_host = host.encode('idna').decode('ascii')
        except UnicodeError:
            raise ValueError('代理主机名无效') from None
        if (not ascii_host or len(ascii_host) > 253 or ascii_host.startswith('.')
                or '..' in ascii_host or any(ch in ascii_host for ch in ('/', '\\', '@', ':'))):
            raise ValueError('代理主机名无效')
    if parsed.scheme in ('socks5', 'socks5h'):
        user_bytes = unquote(parsed.username or '').encode('utf-8')
        pass_bytes = unquote(parsed.password or '').encode('utf-8')
        if len(user_bytes) > 255 or len(pass_bytes) > 255:
            raise ValueError('SOCKS5 代理用户名或密码超出协议长度限制')
    return raw


def _open_directory_fd(path: Path) -> int:
    """逐级以 O_NOFOLLOW 打开目录，防止路径组件在检查后被符号链接替换。

    :param path: 目标目录路径。
    :return: 目录文件描述符，由调用方负责关闭。
    """
    absolute = path.absolute()
    if '..' in absolute.parts:
        raise ValueError('代理文件路径不能包含上级目录')
    directory = os.open(absolute.anchor, os.O_DIRECTORY)
    try:
        for part in absolute.parts[1:]:
            following = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = following
        return directory
    except Exception:
        os.close(directory)
        raise


def read_proxy_file(path: Path, *, missing_ok: bool = False, require_private_parent: bool = False) -> str | None:
    """严格核验权限、归属与非符号链接后读取代理配置文件。

    :param path: 代理文件路径。
    :param missing_ok: 文件或目录不存在时是否返回 None。
    :param require_private_parent: 文件存在时是否同时要求父目录仅当前 UID 可访问（0700）。
    :return: 已校验的代理 URL；missing_ok 为 True 且文件不存在时返回 None。
    """
    try:
        directory = _open_directory_fd(path.parent)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise ValueError('代理配置文件不存在') from None
    descriptor = None
    try:
        try:
            descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            if missing_ok:
                return None
            raise ValueError('代理配置文件不存在') from None
        if require_private_parent:
            dir_meta = os.fstat(directory)
            if dir_meta.st_uid != os.geteuid() or dir_meta.st_mode & 0o077:
                raise ValueError('SSH 代理目录权限或归属无效')
        file_meta = os.fstat(descriptor)
        if not S_ISREG(file_meta.st_mode) or file_meta.st_mode & 0o077 or file_meta.st_uid != os.geteuid():
            raise ValueError('SSH 代理文件权限或归属无效')
        if file_meta.st_size > _PROXY_FILE_LIMIT:
            raise ValueError('SSH 代理配置文件超出大小限制')
        with os.fdopen(descriptor, 'rb') as source:
            descriptor = None
            raw_bytes = source.read(_PROXY_FILE_LIMIT + 1)
        if len(raw_bytes) > _PROXY_FILE_LIMIT:
            raise ValueError('SSH 代理配置文件超出大小限制')
        try:
            text = raw_bytes.decode('utf-8')
        except UnicodeDecodeError:
            raise ValueError('SSH 代理配置编码无效') from None
        if text.endswith('\n'):
            text = text[:-1]
        return validate_proxy_url(text)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        os.close(directory)


def _normalize_target(target_host: str, target_port: int) -> tuple[str, int]:
    """核验目标主机与端口，避免代理握手请求头注入。

    :param target_host: 目标 IP 或主机名。
    :param target_port: 目标 TCP 端口。
    :return: 去除 IPv6 外层方括号后的规范主机与端口。
    """
    if not isinstance(target_host, str) or not target_host:
        raise ValueError('目标主机无效')
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in target_host):
        raise ValueError('目标主机不能包含空白或控制字符')
    if isinstance(target_port, bool) or not isinstance(target_port, int) or not 1 <= target_port <= 65535:
        raise ValueError('目标端口无效')
    clean = target_host[1:-1] if target_host.startswith('[') and target_host.endswith(']') else target_host
    if not clean or '%' in clean:
        raise ValueError('目标主机无效')
    try:
        ipaddress.ip_address(clean)
    except ValueError:
        try:
            clean = clean.encode('idna').decode('ascii')
        except UnicodeError:
            raise ValueError('目标主机名无效') from None
        if not clean or len(clean) > 253 or any(ch in clean for ch in ('/', '\\', '@', ':')):
            raise ValueError('目标主机名无效')
    return clean, target_port


def _recv_exact(sock: socket.socket, count: int, deadline: float) -> bytes:
    """在总超时截止前从套接字精确读取固定字节数。

    :param sock: 底层 TCP 套接字。
    :param count: 目标字节数。
    :param deadline: 单调时钟截止时间戳。
    :return: 长度恰好为 count 的字节串。
    """
    result = bytearray()
    while len(result) < count:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProxyTunnelError('代理握手超时')
        sock.settimeout(remaining)
        try:
            chunk = sock.recv(count - len(result))
        except TimeoutError:
            raise ProxyTunnelError('代理握手超时') from None
        except OSError:
            raise ProxyTunnelError('代理连接在握手阶段中断') from None
        if not chunk:
            raise ProxyTunnelError('代理服务器提前关闭连接')
        result.extend(chunk)
    return bytes(result)


def _sendall_with_deadline(sock: socket.socket, payload: bytes, deadline: float) -> None:
    """在截止时间前发送完整握手报文。

    :param sock: 底层 TCP 套接字。
    :param payload: 待发送报文。
    :param deadline: 单调时钟截止时间戳。
    :return: None。
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ProxyTunnelError('代理握手超时')
    sock.settimeout(remaining)
    try:
        sock.sendall(payload)
    except TimeoutError:
        raise ProxyTunnelError('代理握手超时') from None
    except OSError:
        raise ProxyTunnelError('代理连接发送握手失败') from None


def _handshake_http_connect(sock: socket.socket, parsed, target_host: str, target_port: int, deadline: float) -> bytes:
    """执行 HTTP CONNECT 隧道握手并返回紧随响应头多读的粘包字节。

    :param sock: 已连接至 HTTP 代理的套接字。
    :param parsed: urlsplit 解析结果。
    :param target_host: 已规范化的目标主机。
    :param target_port: 目标端口。
    :param deadline: 单调时钟截止时间戳。
    :return: 响应头结束符 \\r\\n\\r\\n 之后已提前读到的多余字节。
    """
    authority = f'[{target_host}]:{target_port}' if ':' in target_host else f'{target_host}:{target_port}'
    lines = [
        f'CONNECT {authority} HTTP/1.1',
        f'Host: {authority}',
        'Proxy-Connection: Keep-Alive',
    ]
    if parsed.username is not None or parsed.password is not None:
        user = unquote(parsed.username or '')
        password = unquote(parsed.password or '')
        token = base64.b64encode(f'{user}:{password}'.encode('utf-8')).decode('ascii')
        lines.append(f'Proxy-Authorization: Basic {token}')
    request = ('\r\n'.join(lines) + '\r\n\r\n').encode('ascii')
    _sendall_with_deadline(sock, request, deadline)

    buffer = bytearray()
    while True:
        separator = buffer.find(b'\r\n\r\n')
        if separator != -1:
            header_bytes = bytes(buffer[:separator])
            extra = bytes(buffer[separator + 4:])
            break
        if len(buffer) >= _HEADER_LIMIT:
            raise ProxyTunnelError('HTTP 代理响应头超过 16 KiB 限制')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProxyTunnelError('HTTP 代理握手超时')
        sock.settimeout(remaining)
        try:
            chunk = sock.recv(min(4096, _HEADER_LIMIT - len(buffer)))
        except TimeoutError:
            raise ProxyTunnelError('HTTP 代理握手超时') from None
        except OSError:
            raise ProxyTunnelError('HTTP 代理连接在握手阶段中断') from None
        if not chunk:
            raise ProxyTunnelError('HTTP 代理提前关闭连接')
        buffer.extend(chunk)

    status_line = header_bytes.split(b'\r\n', 1)[0].decode('latin-1', errors='replace')
    parts = status_line.split(' ', 2)
    if len(parts) < 2 or parts[0].upper() not in ('HTTP/1.0', 'HTTP/1.1') or parts[1] != '200':
        code = parts[1] if len(parts) >= 2 and parts[1].isdigit() else 'invalid'
        raise ProxyTunnelError(f'HTTP 代理 CONNECT 拒绝（状态码 {code}）')
    return extra


def _handshake_socks5(sock: socket.socket, parsed, target_host: str, target_port: int, deadline: float) -> None:
    """执行 RFC 1928 / RFC 1929 SOCKS5 握手并完整消费响应边界字段。

    :param sock: 已连接至 SOCKS5 代理的套接字。
    :param parsed: urlsplit 解析结果。
    :param target_host: 已规范化的目标主机。
    :param target_port: 目标端口。
    :param deadline: 单调时钟截止时间戳。
    :return: None。
    """
    has_auth = parsed.username is not None or parsed.password is not None
    greeting = b'\x05\x02\x00\x02' if has_auth else b'\x05\x01\x00'
    _sendall_with_deadline(sock, greeting, deadline)

    version, method = _recv_exact(sock, 2, deadline)
    if version != 0x05:
        raise ProxyTunnelError('SOCKS5 代理响应版本无效')
    if method == 0x02 and has_auth:
        user_bytes = unquote(parsed.username or '').encode('utf-8')
        pass_bytes = unquote(parsed.password or '').encode('utf-8')
        if len(user_bytes) > 255 or len(pass_bytes) > 255:
            raise ProxyTunnelError('SOCKS5 认证凭据超出长度限制')
        auth_packet = bytes((0x01, len(user_bytes))) + user_bytes + bytes((len(pass_bytes),)) + pass_bytes
        _sendall_with_deadline(sock, auth_packet, deadline)
        auth_ver, status = _recv_exact(sock, 2, deadline)
        if auth_ver != 0x01 or status != 0x00:
            raise ProxyTunnelError('SOCKS5 代理认证失败')
    elif method != 0x00:
        raise ProxyTunnelError('SOCKS5 代理不支持所选认证方式')

    try:
        address = ipaddress.ip_address(target_host)
    except ValueError:
        host_bytes = target_host.encode('ascii')
        if not 1 <= len(host_bytes) <= 255:
            raise ValueError('SOCKS5 目标域名长度无效') from None
        addr_part = b'\x03' + bytes((len(host_bytes),)) + host_bytes
    else:
        addr_part = (b'\x01' if address.version == 4 else b'\x04') + address.packed

    request = b'\x05\x01\x00' + addr_part + struct.pack('!H', target_port)
    _sendall_with_deadline(sock, request, deadline)

    rep_ver, rep_code, _rsv, atyp = _recv_exact(sock, 4, deadline)
    if rep_ver != 0x05:
        raise ProxyTunnelError('SOCKS5 代理响应版本无效')
    if rep_code != 0x00:
        raise ProxyTunnelError(f'SOCKS5 代理 CONNECT 拒绝（代码 {rep_code}）')
    # 无论实际是否使用绑定地址，都必须按 ATYP 完整读完 BND.ADDR + BND.PORT，避免残留字节污染后续 SSH 流。
    if atyp == 0x01:
        _recv_exact(sock, 4, deadline)
    elif atyp == 0x04:
        _recv_exact(sock, 16, deadline)
    elif atyp == 0x03:
        domain_len = _recv_exact(sock, 1, deadline)[0]
        _recv_exact(sock, domain_len, deadline)
    else:
        raise ProxyTunnelError('SOCKS5 代理响应地址类型无效')
    _recv_exact(sock, 2, deadline)


def open_proxy_tunnel(proxy_url: str, target_host: str, target_port: int, timeout: float = 15.0) -> ProxyTunnelSocket:
    """通过 HTTP CONNECT 或 SOCKS5/SOCKS5h 代理建立到目标主机的 TCP 隧道。

    :param proxy_url: 代理连接 URL（仅支持 http / socks5 / socks5h）。
    :param target_host: 目标 SSH 主机或 IP。
    :param target_port: 目标 SSH 端口。
    :param timeout: 建连与握手总超时秒数。
    :return: 已开启 TCP_NODELAY / SO_KEEPALIVE 且保留粘包字节的封装套接字。
    """
    validate_proxy_url(proxy_url)
    clean_target, port = _normalize_target(target_host, target_port)
    if timeout <= 0:
        raise ValueError('隧道超时必须为正数')
    parsed = urlsplit(proxy_url)
    proxy_port = parsed.port if parsed.port is not None else 80
    deadline = time.monotonic() + timeout
    try:
        raw_sock = socket.create_connection((parsed.hostname, proxy_port), timeout=timeout)
    except TimeoutError:
        raise ProxyTunnelError('代理服务器连接超时') from None
    except OSError:
        raise ProxyTunnelError('代理服务器连接失败') from None

    try:
        raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        raw_sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        if parsed.scheme == 'http':
            extra = _handshake_http_connect(raw_sock, parsed, clean_target, port, deadline)
        else:
            _handshake_socks5(raw_sock, parsed, clean_target, port, deadline)
            extra = b''
        raw_sock.settimeout(timeout)
        return ProxyTunnelSocket(raw_sock, extra)
    except Exception:
        raw_sock.close()
        raise


def _relay_sockets(local_sock: socket.socket, upstream: ProxyTunnelSocket, stop_event: threading.Event) -> None:
    """使用 selectors 在本地套接字与代理隧道间全双工转发并处理半关闭。

    :param local_sock: 本地回环接入套接字。
    :param upstream: 已完成代理握手的封装隧道套接字。
    :param stop_event: 桥接退出信号。
    :return: None。
    """
    to_local = bytearray(upstream.drain_buffered())
    to_upstream = bytearray()
    local_eof = False
    upstream_eof = False
    local_wr_closed = False
    upstream_wr_closed = False

    local_sock.setblocking(False)
    upstream.setblocking(False)

    try:
        with selectors.DefaultSelector() as selector:
            while not stop_event.is_set():
                if local_eof and not to_upstream and not upstream_wr_closed:
                    try:
                        upstream.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    upstream_wr_closed = True
                if upstream_eof and not to_local and not local_wr_closed:
                    try:
                        local_sock.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    local_wr_closed = True
                if local_eof and upstream_eof and not to_local and not to_upstream:
                    break

                local_events = 0
                if not local_eof and len(to_upstream) < _RELAY_BUFFER_LIMIT:
                    local_events |= selectors.EVENT_READ
                if to_local and not local_wr_closed:
                    local_events |= selectors.EVENT_WRITE

                upstream_events = 0
                if not upstream_eof and len(to_local) < _RELAY_BUFFER_LIMIT:
                    upstream_events |= selectors.EVENT_READ
                if to_upstream and not upstream_wr_closed:
                    upstream_events |= selectors.EVENT_WRITE

                for target_sock, events, tag in (
                    (local_sock, local_events, 'local'),
                    (upstream, upstream_events, 'upstream'),
                ):
                    registered = target_sock in selector.get_map()
                    if events:
                        if registered:
                            selector.modify(target_sock, events, tag)
                        else:
                            selector.register(target_sock, events, tag)
                    elif registered:
                        selector.unregister(target_sock)

                if not selector.get_map():
                    break

                ready = selector.select(timeout=0.5)
                for key, mask in ready:
                    if key.data == 'local':
                        if mask & selectors.EVENT_READ:
                            try:
                                chunk = local_sock.recv(_RELAY_CHUNK_SIZE)
                            except BlockingIOError:
                                chunk = None
                            except OSError:
                                chunk = b''
                            if chunk == b'':
                                local_eof = True
                            elif chunk:
                                to_upstream.extend(chunk)
                        if mask & selectors.EVENT_WRITE and to_local:
                            try:
                                written = local_sock.send(to_local)
                                del to_local[:written]
                            except BlockingIOError:
                                pass
                            except OSError:
                                to_local.clear()
                                local_wr_closed = True
                                upstream_eof = True
                    else:
                        if mask & selectors.EVENT_READ:
                            try:
                                chunk = upstream.recv(_RELAY_CHUNK_SIZE)
                            except BlockingIOError:
                                chunk = None
                            except OSError:
                                chunk = b''
                            if chunk == b'':
                                upstream_eof = True
                            elif chunk:
                                to_local.extend(chunk)
                        if mask & selectors.EVENT_WRITE and to_upstream:
                            try:
                                written = upstream.send(to_upstream)
                                del to_upstream[:written]
                            except BlockingIOError:
                                pass
                            except OSError:
                                to_upstream.clear()
                                upstream_wr_closed = True
                                local_eof = True
    finally:
        try:
            local_sock.close()
        except OSError:
            pass
        try:
            upstream.close()
        except OSError:
            pass


@contextmanager
def loopback_proxy_bridge(proxy_url: str, target_host: str, target_port: int, timeout: float = 10.0) -> Iterator[tuple[str, int]]:
    """在 127.0.0.1 临时端口起本地代理转发桥，供 ssh-keyscan 等不支持代理的工具复用。

    :param proxy_url: 代理连接 URL。
    :param target_host: 远端 SSH 目标主机。
    :param target_port: 远端 SSH 目标端口。
    :param timeout: 上游隧道建连超时秒数。
    :return: 上下文内产出临时监听地址 ('127.0.0.1', local_port)。
    """
    validate_proxy_url(proxy_url)
    _normalize_target(target_host, target_port)

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(('127.0.0.1', 0))
    listener.listen(16)
    listener.settimeout(0.2)
    local_port = listener.getsockname()[1]

    stop_event = threading.Event()
    state_lock = threading.Lock()
    workers: list[threading.Thread] = []
    active_sockets: set[socket.socket] = set()

    def handle_client(client_sock: socket.socket) -> None:
        tunnel = None
        try:
            client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            tunnel = open_proxy_tunnel(proxy_url, target_host, target_port, timeout=timeout)
            with state_lock:
                if stop_event.is_set():
                    return
                active_sockets.add(tunnel)
            _relay_sockets(client_sock, tunnel, stop_event)
        except Exception:
            try:
                client_sock.close()
            except OSError:
                pass
            if tunnel is not None:
                try:
                    tunnel.close()
                except OSError:
                    pass
        finally:
            with state_lock:
                active_sockets.discard(client_sock)
                if tunnel is not None:
                    active_sockets.discard(tunnel)

    def accept_loop() -> None:
        while not stop_event.is_set():
            try:
                client_sock, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with state_lock:
                if stop_event.is_set():
                    client_sock.close()
                    break
                active_sockets.add(client_sock)
                worker = threading.Thread(target=handle_client, args=(client_sock,), daemon=True)
                workers.append(worker)
                worker.start()

    acceptor = threading.Thread(target=accept_loop, daemon=True)
    acceptor.start()
    try:
        yield ('127.0.0.1', local_port)
    finally:
        stop_event.set()
        try:
            listener.close()
        except OSError:
            pass
        with state_lock:
            snapshot_sockets = list(active_sockets)
            snapshot_workers = list(workers)
        for sock in snapshot_sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        acceptor.join(timeout=2.0)
        for worker in snapshot_workers:
            worker.join(timeout=2.0)


def _shutdown_stdout_fd(stdout_fd: int) -> bool:
    """正确向 OpenSSH 发送 stdout 半关闭：socketpair 使用 shutdown(SHUT_WR)，管道直接关闭写端。

    :param stdout_fd: 标准输出文件描述符。
    :return: True 表示已关闭 fd 本体（不可再操作），False 表示仅半关闭写方向。
    """
    try:
        mode = os.fstat(stdout_fd).st_mode
    except OSError:
        return True
    if S_ISSOCK(mode):
        # OpenSSH 在 Linux 上通过 socketpair 将同一套接字 dup 到 fd 0 与 fd 1；
        # 若仅 close(1) 仍由 fd 0 持有引用不会发送 EOF，必须经由 dup 后的 socket 对象执行 shutdown(SHUT_WR)。
        dup_fd = None
        try:
            dup_fd = os.dup(stdout_fd)
            temp_sock = socket.socket(fileno=dup_fd)
            dup_fd = None
            try:
                temp_sock.shutdown(socket.SHUT_WR)
            finally:
                temp_sock.close()
        except OSError:
            if dup_fd is not None:
                os.close(dup_fd)
        return False
    try:
        os.close(stdout_fd)
    except OSError:
        pass
    return True


def _relay_stdio(upstream: ProxyTunnelSocket, stdin_fd: int = 0, stdout_fd: int = 1) -> None:
    """在 stdin(fd 0)/stdout(fd 1) 与上游代理隧道之间全双工转发并处理半关闭。

    :param upstream: 已完成握手的封装代理隧道套接字。
    :param stdin_fd: 标准输入文件描述符。
    :param stdout_fd: 标准输出文件描述符。
    :return: None。
    """
    to_stdout = bytearray(upstream.drain_buffered())
    to_upstream = bytearray()
    stdin_eof = False
    upstream_eof = False
    stdout_wr_closed = False
    upstream_wr_closed = False

    os.set_blocking(stdin_fd, False)
    os.set_blocking(stdout_fd, False)
    upstream.setblocking(False)

    with selectors.DefaultSelector() as selector:
        while True:
            if stdin_eof and not to_upstream and not upstream_wr_closed:
                try:
                    upstream.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                upstream_wr_closed = True
            if upstream_eof and not to_stdout and not stdout_wr_closed:
                if stdout_fd in selector.get_map():
                    selector.unregister(stdout_fd)
                _shutdown_stdout_fd(stdout_fd)
                stdout_wr_closed = True
            if stdin_eof and upstream_eof and not to_upstream and not to_stdout:
                break

            stdin_events = selectors.EVENT_READ if (not stdin_eof and len(to_upstream) < _RELAY_BUFFER_LIMIT) else 0
            stdout_events = selectors.EVENT_WRITE if (to_stdout and not stdout_wr_closed) else 0
            upstream_events = 0
            if not upstream_eof and len(to_stdout) < _RELAY_BUFFER_LIMIT:
                upstream_events |= selectors.EVENT_READ
            if to_upstream and not upstream_wr_closed:
                upstream_events |= selectors.EVENT_WRITE

            for target_fd, events, tag in (
                (stdin_fd, stdin_events, 'stdin'),
                (stdout_fd, stdout_events, 'stdout'),
                (upstream, upstream_events, 'upstream'),
            ):
                registered = target_fd in selector.get_map()
                if events:
                    if registered:
                        selector.modify(target_fd, events, tag)
                    else:
                        selector.register(target_fd, events, tag)
                elif registered:
                    selector.unregister(target_fd)

            if not selector.get_map():
                break

            try:
                ready = selector.select()
            except InterruptedError:
                continue

            for key, mask in ready:
                if key.data == 'stdin':
                    try:
                        chunk = os.read(stdin_fd, _RELAY_CHUNK_SIZE)
                    except BlockingIOError:
                        continue
                    except OSError as error:
                        if error.errno == errno.EINTR:
                            continue
                        chunk = b''
                    if not chunk:
                        stdin_eof = True
                    else:
                        to_upstream.extend(chunk)
                elif key.data == 'stdout':
                    if to_stdout:
                        try:
                            written = os.write(stdout_fd, to_stdout)
                            del to_stdout[:written]
                        except BlockingIOError:
                            pass
                        except OSError as error:
                            if error.errno == errno.EINTR:
                                continue
                            to_stdout.clear()
                            if stdout_fd in selector.get_map():
                                selector.unregister(stdout_fd)
                            stdout_wr_closed = True
                            upstream_eof = True
                else:
                    if mask & selectors.EVENT_READ:
                        try:
                            chunk = upstream.recv(_RELAY_CHUNK_SIZE)
                        except BlockingIOError:
                            chunk = None
                        except OSError:
                            chunk = b''
                        if chunk == b'':
                            upstream_eof = True
                        elif chunk:
                            to_stdout.extend(chunk)
                    if mask & selectors.EVENT_WRITE and to_upstream:
                        try:
                            written = upstream.send(to_upstream)
                            del to_upstream[:written]
                        except BlockingIOError:
                            pass
                        except OSError:
                            to_upstream.clear()
                            upstream_wr_closed = True
                            stdin_eof = True


def _build_parser() -> argparse.ArgumentParser:
    """构造 OpenSSH ProxyCommand 子进程命令行解析器。

    :return: ArgumentParser 实例。
    """
    parser = argparse.ArgumentParser(description='SSH 代理隧道转发器')
    parser.add_argument('--proxy-file', required=True, help='0600 权限私有代理配置文件路径')
    parser.add_argument('--host', required=True, help='目标 SSH 主机')
    parser.add_argument('--port', required=True, type=int, help='目标 SSH 端口')
    return parser


def main(argv: list[str] | None = None) -> int:
    """ProxyCommand CLI 入口：校验代理文件、建立隧道并转发标准输入输出。

    :param argv: 可选命令行参数列表。
    :return: 进程退出码（0 为成功，非 0 为失败）。
    """
    if hasattr(signal, 'SIGPIPE'):
        signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    try:
        args = _build_parser().parse_args(argv)
        proxy_url = read_proxy_file(Path(args.proxy_file), missing_ok=False, require_private_parent=False)
        if not proxy_url:
            raise ValueError('代理配置为空')
        with open_proxy_tunnel(proxy_url, args.host, args.port, timeout=15.0) as upstream:
            _relay_stdio(upstream, stdin_fd=0, stdout_fd=1)
        return 0
    except SystemExit as exit_error:
        return int(exit_error.code) if isinstance(exit_error.code, int) else 2
    except Exception:
        # 严禁在 stderr 泄露代理 URL、用户名、密码或文件路径细节。
        try:
            sys.stderr.write('SSH 代理隧道建立或转发失败\n')
            sys.stderr.flush()
        except OSError:
            pass
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
