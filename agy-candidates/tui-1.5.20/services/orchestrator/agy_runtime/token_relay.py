"""在原生进程与账号代理之间代答 OAuth 刷新，其余连接原样转发。"""
import base64
import json
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from contextlib import suppress
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from .credentials import MANAGED_REFRESH_TOKEN

TOKEN_HOST = 'oauth2.googleapis.com'
HEAD_LIMIT = 16384
BODY_LIMIT = 8192
# 剩余不足一分钟的令牌不再交给原生进程，避免刚换到就过期。
MIN_REMAINING_MS = 60_000
SYSTEM_TRUST = '/etc/ssl/certs/ca-certificates.crt'
UPSTREAM_SCHEMES = ('http', 'socks5', 'socks5h')


class _TokenRequest(BaseHTTPRequestHandler):
    """处理原生进程经本机隧道发往刷新端点的请求。"""

    protocol_version = 'HTTP/1.1'

    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def log_message(self, *_args):
        # 回包含访问令牌，不写访问日志。
        return

    def _reply(self, status, value):
        raw = json.dumps(value).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        """用监督器持有的网关快照答复刷新。@return 无。"""
        length = self.headers.get('Content-Length', '')
        if urlsplit(self.path).path != '/token' or not length.isdigit() or int(length) > BODY_LIMIT:
            self._reply(404, {'error': 'invalid_request'})
            return
        fields = parse_qs(self.rfile.read(int(length)).decode('ascii', 'replace'), keep_blank_values=True)
        if fields.get('grant_type') != ['refresh_token'] or fields.get('refresh_token') != [MANAGED_REFRESH_TOKEN]:
            self._reply(400, {'error': 'invalid_grant'})
            return
        snapshot = self.server.supply()
        remaining = snapshot['expires_at'] - time.time_ns() // 1_000_000 if snapshot else 0
        if remaining < MIN_REMAINING_MS:
            # 网关尚未送来可用的新代次。明确拒绝让原厂报错收口，不能放行到真实端点。
            self.server.refused_at = time.monotonic()
            self._reply(400, {'error': 'invalid_grant', 'error_description': 'managed credential unavailable'})
            return
        self.server.served += 1
        self._reply(200, {'access_token': snapshot['access_token'], 'expires_in': remaining // 1000,
                          'token_type': 'Bearer'})


def _receive(connection, size):
    data = b''
    while len(data) < size:
        chunk = connection.recv(size - len(data))
        if not chunk:
            raise OSError('账号代理提前关闭连接')
        data += chunk
    return data


def _pump(source, target):
    try:
        while data := source.recv(65536):
            target.sendall(data)
    except OSError:
        pass
    finally:
        with suppress(OSError):
            target.shutdown(socket.SHUT_WR)


class TokenRelay:
    """原生进程的本机代理。刷新端点由监督器代答，其余目标经账号代理透传。"""

    def __init__(self, upstream, supply):
        """生成仅本进程持有私钥的端点证书并开始监听。
        @param upstream 账号代理地址（http、socks5 或 socks5h，可带认证），空值时直连目标。
        @param supply 返回最新网关快照或空的回调。@return 无。
        """
        target = urlsplit(upstream) if upstream else None
        if target is not None and (target.scheme not in UPSTREAM_SCHEMES or not target.hostname):
            raise ValueError('AGY账号代理地址无效')
        self.upstream = target
        self.address = ((target.hostname, target.port or (80 if target.scheme == 'http' else 1080))
                        if target is not None else None)
        # 原生进程只认识本机代理，账号代理的认证改由这里补上。
        self.credentials = ((unquote(target.username), unquote(target.password or ''))
                            if target is not None and target.username is not None else None)
        self.supply = supply
        self.served = 0
        # 最近一次拒绝刷新的单调时刻。监督器只服务一个账号，拒绝原因对其全部原生进程成立。
        self.refused_at = None
        self.folder = Path(tempfile.mkdtemp(prefix='agy-refresh-'))
        try:
            key, certificate = self.folder / 'key.pem', self.folder / 'cert.pem'
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1',
                            '-nodes', '-days', '3650', '-subj', '/CN=' + TOKEN_HOST,
                            '-addext', 'subjectAltName=DNS:' + TOKEN_HOST,
                            '-addext', 'basicConstraints=critical,CA:FALSE',
                            '-addext', 'extendedKeyUsage=serverAuth',
                            '-keyout', str(key), '-out', str(certificate)],
                           check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30)
            self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.context.load_cert_chain(certificate, key)
            # 私钥只留在内存。原生进程只能信任这张仅含刷新端点名称的叶证书。
            key.unlink()
            system = ssl.get_default_verify_paths().cafile or SYSTEM_TRUST
            self.ca_file = self.folder / 'trust.pem'
            self.ca_file.write_bytes(Path(system).read_bytes().rstrip(b'\n') + b'\n' + certificate.read_bytes())
            self.socket = socket.create_server(('127.0.0.1', 0))
        except Exception:
            shutil.rmtree(self.folder, ignore_errors=True)
            raise
        self.url = 'http://127.0.0.1:%d' % self.socket.getsockname()[1]
        self.closed = False
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while not self.closed:
            try:
                connection, _ = self.socket.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(connection,), daemon=True).start()

    def _handle(self, connection):
        remote = None
        try:
            connection.settimeout(10)
            head = b''
            while b'\r\n\r\n' not in head:
                chunk = connection.recv(4096)
                if not chunk or len(head) + len(chunk) > HEAD_LIMIT:
                    return
                head += chunk
            parts = head.split(b'\r\n', 1)[0].decode('latin1').split(' ')
            if len(parts) == 3 and parts[0] == 'CONNECT' and parts[1] == TOKEN_HOST + ':443':
                # 刷新请求只在本机收口，即使带着真实刷新令牌也到不了原厂端点。
                connection.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                with self.context.wrap_socket(connection, server_side=True) as secured:
                    _TokenRequest(secured, ('127.0.0.1', 0), self)
                return
            if self.upstream is not None and self.upstream.scheme == 'http':
                request = self._authorized(head)
                if parts[:2] == ['CONNECT', 'www.googleapis.com:443'] and head.find(b'\r\n\r\n') == len(head) - 4:
                    # 用户信息检查只在尚无隧道数据时补一次握手。模型端点和已交付的 TLS 流走原路径。
                    try:
                        remote = socket.create_connection(self.address, timeout=10)
                        remote.sendall(request)
                        with remote.makefile('rb', buffering=0) as response:
                            status = response.readline(len(b'HTTP/1.1 503 '))
                    except OSError:
                        status = b''
                    if status and status.split()[1:2] not in ([b'502'], [b'503'], [b'504']):
                        connection.sendall(status)
                    elif remote is not None:
                        remote.close()
                        remote = None
                if remote is None:
                    remote = socket.create_connection(self.address, timeout=10)
                    remote.sendall(request)
            elif self.upstream is not None and len(parts) == 3 and parts[0] == 'CONNECT':
                host, _, port = parts[1].rpartition(':')
                try:
                    remote = self._socks(host.strip('[]'), int(port))
                except (OSError, ValueError):
                    connection.sendall(b'HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                    return
                connection.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                remote.sendall(head.split(b'\r\n\r\n', 1)[1])
            elif self.upstream is None and len(parts) == 3 and parts[0] == 'CONNECT':
                host, _, port = parts[1].rpartition(':')
                remote = socket.create_connection((host.strip('[]'), int(port)), timeout=10)
                connection.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                remote.sendall(head.split(b'\r\n\r\n', 1)[1])
            else:
                connection.sendall(b'HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                return
            # 隧道内是原厂自己的 TLS，长流可以静默很久，转发阶段不设读取时限。
            connection.settimeout(None)
            remote.settimeout(None)
            reverse = threading.Thread(target=_pump, args=(remote, connection), daemon=True)
            reverse.start()
            _pump(connection, remote)
            reverse.join()
        except (OSError, ValueError, ssl.SSLError):
            return
        finally:
            for item in (remote, connection):
                if item is not None:
                    with suppress(OSError):
                        item.close()

    def _authorized(self, head):
        """把账号代理凭据写入转发的请求头。@param head 原生进程的完整请求头。@return 实际发给账号代理的字节。"""
        if self.credentials is None:
            return head
        lines, _, rest = head.partition(b'\r\n\r\n')
        lines = [line for line in lines.split(b'\r\n') if not line.lower().startswith(b'proxy-authorization:')]
        token = base64.b64encode(':'.join(self.credentials).encode()).decode('ascii')
        lines.insert(1, ('Proxy-Authorization: Basic ' + token).encode('ascii'))
        return b'\r\n'.join(lines) + b'\r\n\r\n' + rest

    def _socks(self, host, port):
        """经 SOCKS5 账号代理按域名连接目标。@param host 目标主机。@param port 目标端口。@return 已建立的隧道。"""
        remote = socket.create_connection(self.address, timeout=10)
        try:
            methods = b'\x00\x02' if self.credentials is not None else b'\x00'
            remote.sendall(b'\x05' + bytes([len(methods)]) + methods)
            version, method = _receive(remote, 2)
            if version != 5 or method not in methods:
                raise OSError('账号代理拒绝认证方式')
            if method == 2:
                user, password = (item.encode() for item in self.credentials)
                remote.sendall(b'\x01' + bytes([len(user)]) + user + bytes([len(password)]) + password)
                if _receive(remote, 2)[1] != 0:
                    raise OSError('账号代理认证失败')
            # 原厂对 socks5 和 socks5h 都交出域名，这里保持同样的远端解析。
            name = host.encode('idna')
            remote.sendall(b'\x05\x01\x00\x03' + bytes([len(name)]) + name + port.to_bytes(2, 'big'))
            reply = _receive(remote, 4)
            if reply[1] != 0:
                raise OSError('账号代理拒绝目标')
            _receive(remote, {1: 4, 4: 16}.get(reply[3]) or _receive(remote, 1)[0])
            _receive(remote, 2)
            return remote
        except Exception:
            remote.close()
            raise

    def refused_since(self, moment):
        """判断给定时刻之后是否拒绝过刷新。@param moment 单调时钟起点。@return 期间是否因缺少可用凭据拒绝。"""
        refused = self.refused_at
        return refused is not None and refused >= moment

    def close(self):
        """停止监听并删除证书目录。@return 无。"""
        self.closed = True
        with suppress(OSError):
            self.socket.close()
        shutil.rmtree(self.folder, ignore_errors=True)
