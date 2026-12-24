"""使用隔离回环 sshd 验证真实认证、主机指纹和 Unix socket 隧道。"""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from base64 import b64encode
from pathlib import Path
from unittest.mock import patch

from docker import DockerClient

from cluster_nodes import NodeAddress, NodeConfiguration
from cluster_ssh import NodeSshError, SshNode, _run, probe_host_keys
from system_update_gate import read_gate


class _Echo(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        while data := self.request.recv(65536):
            self.request.sendall(data)


class _DockerEndpoint(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        method, path, _ = self.rfile.readline().decode().split()
        while line := self.rfile.readline():
            if line in (b'\r\n', b'\n'):
                break
        if path == '/version':
            value = {'ApiVersion': '1.45', 'MinAPIVersion': '1.24', 'Version': 'synthetic'}
        else:
            value = {'Name': 'ssh-loopback-docker', 'ServerVersion': 'synthetic', 'NCPU': 2}
        body = json.dumps(value).encode()
        self.wfile.write(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: '
            + str(len(body)).encode() + b'\r\n\r\n' + body)


@unittest.skipUnless(os.geteuid() == 0 and shutil.which('sshd') and shutil.which('ssh-keygen'),
    '真实 SSH 集成验证需要隔离开发环境的 sshd 和 root')
class ClusterSshTests(unittest.TestCase):
    """不读取用户密钥、不连接外部节点的本地真实 SSH 验证。"""

    def setUp(self) -> None:
        """启动使用临时密钥和配置的本地 sshd。:return: None。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.host = self.root / 'host'
        self.identity = self.root / 'identity'
        for key in (self.host, self.identity):
            subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)],
                check=True, capture_output=True)
        self.authorized = self.root / 'authorized_keys'
        self.authorized.write_text(self.identity.with_suffix('.pub').read_text())
        self.authorized.chmod(0o600)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            self.port = listener.getsockname()[1]
        privilege = Path('/run/sshd')
        if not privilege.exists():
            privilege.mkdir(mode=0o755)
            self.addCleanup(privilege.rmdir)
        configuration = self.root / 'sshd_config'
        configuration.write_text(f'''Port {self.port}
ListenAddress 127.0.0.1
HostKey {self.host}
PidFile {self.root / 'sshd.pid'}
AuthorizedKeysFile {self.authorized}
StrictModes no
PermitRootLogin yes
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
UsePAM yes
AllowUsers root
AllowTcpForwarding yes
AllowStreamLocalForwarding yes
LogLevel QUIET
''')
        self.server = subprocess.Popen([shutil.which('sshd'), '-D', '-e', '-f', str(configuration)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self._stop_server)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.server.poll() is not None:
                self.fail('隔离 sshd 提前退出')
            try:
                with socket.create_connection(('127.0.0.1', self.port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.025)
        else:
            self.fail('隔离 sshd 未监听')
        self.config = NodeConfiguration(name='回环测试节点', host='127.0.0.1', port=self.port,
            username='root', host_key=' '.join(self.host.with_suffix('.pub').read_text().split()[:2]),
            data_root='/srv/synthetic-node')
        self.node = SshNode('a' * 32, self.config, self.root / 'private', self.root / 'transport')
        self.node.save_identity(self.identity.read_text())
        self.addCleanup(self.node.close)

    def _stop_server(self) -> None:
        self.server.terminate()
        try:
            self.server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.server.kill()
            self.server.wait(timeout=5)

    def test_probe_and_key_authentication_use_the_expected_host(self) -> None:
        """候选主机公钥匹配，专用密钥能够完成真实命令执行。:return: None。"""
        keys = probe_host_keys(NodeAddress(host='127.0.0.1', port=self.port))
        self.assertIn(self.config.host_key, [key['key'] for key in keys])
        result = _run(self.node._arguments() + ['--', '127.0.0.1', 'printf ssh-verified'])
        self.assertEqual(b'ssh-verified', result)

    def test_mismatched_host_key_is_rejected_before_command_execution(self) -> None:
        """实际主机与已确认公钥不一致时拒绝远程命令。:return: None。"""
        wrong = NodeConfiguration(**{**self.config.model_dump(),
            'host_key': ' '.join(self.identity.with_suffix('.pub').read_text().split()[:2])})
        node = SshNode('b' * 32, wrong, self.root / 'private', self.root / 'transport')
        self.addCleanup(node.close)
        node.save_identity(self.identity.read_text())
        with self.assertRaises(NodeSshError) as failure:
            _run(node._arguments() + ['--', '127.0.0.1', 'printf should-not-run'])
        self.assertEqual('host_key_mismatch', failure.exception.reason)

    def test_unix_forwarding_preserves_bytes_and_closes_owned_processes(self) -> None:
        """跨真实 SSH 的Unix隧道双向逐字传输并按归属释放。:return: None。"""
        remote = self.root / 'remote.sock'
        server = socketserver.ThreadingUnixStreamServer(str(remote), _Echo)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        local = self.node._forward('docker', str(remote))
        self.assertEqual(0o600, local.stat().st_mode & 0o777)
        self.assertEqual(local, self.node._forward('docker', str(remote)))
        with socket.socket(socket.AF_UNIX) as stream:
            stream.settimeout(5)
            stream.connect(str(local))
            payload = ('跨节点\x00SSE\n' * 3000).encode()
            stream.sendall(payload)
            received = bytearray()
            while len(received) < len(payload):
                received.extend(stream.recv(len(payload) - len(received)))
            self.assertEqual(payload, received)
        process = self.node.processes['docker']
        self.node.close()
        self.assertIsNotNone(process.poll())
        self.assertFalse(local.exists())

    def test_exited_tunnel_recovers_and_invalidation_respects_pid(self) -> None:
        """残留套接字可以重建，旧请求的清理仅作用于匹配的进程。:return: None。"""
        name = 'e' * 32
        remote = self.root / 'remote.sock'
        server = socketserver.ThreadingUnixStreamServer(str(remote), _Echo)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        local = self.node._forward(name, str(remote))
        original = self.node.processes[name]
        original.kill()
        original.wait(timeout=5)
        self.assertTrue(local.exists())
        self.assertFalse(self.node.tunnel_alive(name))
        self.assertIsNone(self.node.tunnel_pid(name))

        with patch.object(self.node, '_stop', wraps=self.node._stop) as stop:
            self.assertEqual(local, self.node.ensure_tunnel(name))
        stop.assert_called_once_with(name)
        replacement = self.node.tunnel_pid(name)
        self.assertIsNotNone(replacement)
        self.assertNotEqual(original.pid, replacement)
        self.node.invalidate_tunnel(name, pid=original.pid)
        self.assertEqual(replacement, self.node.tunnel_pid(name))
        with socket.socket(socket.AF_UNIX) as stream:
            stream.settimeout(5)
            stream.connect(str(local))
            payload = b'recovered'
            stream.sendall(payload)
            with stream.makefile('rb') as reader:
                self.assertEqual(payload, reader.read(len(payload)))

        self.node.invalidate_tunnel(name, pid=replacement)
        self.assertFalse(local.exists())
        self.assertIsNone(self.node.tunnel_pid(name))
        self.assertEqual(str(remote), self.node.targets[name])
        with patch.object(self.node, '_arguments', return_value=[sys.executable, '-c', 'raise SystemExit(1)']):
            with self.assertRaisesRegex(ValueError, 'SSH 隧道建立失败'):
                self.node.ensure_tunnel(name)
        self.assertEqual(local, self.node.ensure_tunnel(name))
        self.assertTrue(self.node.tunnel_alive(name))

    def test_real_docker_sdk_reads_remote_api_through_ssh(self) -> None:
        """真实 Docker SDK 经 SSH 隧道协商版本并读取独立模拟守护进程。:return: None。"""
        remote = self.root / 'docker-api.sock'
        server = socketserver.ThreadingUnixStreamServer(str(remote), _DockerEndpoint)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        local = self.node._forward('docker', str(remote))
        client = DockerClient(base_url='unix://' + str(local), version='auto', timeout=5)
        self.addCleanup(client.close)
        self.assertEqual('ssh-loopback-docker', client.info()['Name'])

    def test_bootstrap_is_idempotent_and_rejects_other_node_ownership(self) -> None:
        """真实 SSH 初始化仅接受空目录和同一持久节点身份。:return: None。"""
        data = self.root / 'node-data'
        config = NodeConfiguration(**{**self.config.model_dump(), 'data_root': str(data)})
        node = SshNode('a' * 32, config, self.root / 'private', self.root / 'transport')
        self.addCleanup(node.close)
        node.bootstrap('synthetic')
        node.bootstrap('synthetic')
        record = json.loads((data / 'cluster-node.json').read_text())
        self.assertEqual('a' * 32, record['node_key'])
        gate = read_gate(data / 'system-update-gate', 'synthetic')
        self.assertEqual('idle', gate['phase'])
        gate.update(phase='blocked', operation_id=gate['epoch'], target_release='synthetic-next')
        (data / 'system-update-gate' / 'admission.json').write_text(json.dumps(gate))
        node.bootstrap('synthetic')
        self.assertEqual('blocked', read_gate(data / 'system-update-gate', 'synthetic')['phase'])
        wrong = SshNode('c' * 32, config, self.root / 'private', self.root / 'transport')
        self.addCleanup(wrong.close)
        wrong.save_identity(self.identity.read_text())
        with self.assertRaises(NodeSshError):
            wrong.bootstrap('synthetic')
        self.assertEqual(record, json.loads((data / 'cluster-node.json').read_text()))

    def test_old_slot_close_never_unlinks_new_slot_live_tunnel_socket(self) -> None:
        """即使双槽误共享同一隧道目录，旧实例退场也不得删除新实例活隧道的 socket 或触发新槽自杀在途流。:return: None。"""
        name = 'f' * 32
        remote = self.root / 'remote-shared.sock'
        server = socketserver.ThreadingUnixStreamServer(str(remote), _Echo)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def connect_unix(path: Path) -> socket.socket:
            deadline = time.monotonic() + 0.5
            while True:
                stream = socket.socket(socket.AF_UNIX)
                stream.settimeout(5)
                try:
                    stream.connect(str(path))
                    return stream
                except ConnectionRefusedError:
                    stream.close()
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)

        # 旧槽实例先建立同路径隧道并开启旧在途连接，随后新槽实例接管同路径并开启新在途连接。
        old_slot = self.node
        old_local = old_slot._forward(name, str(remote))
        old_inode = old_local.lstat().st_ino
        old_pid = old_slot.tunnel_pid(name)
        self.assertIsNotNone(old_pid)

        with connect_unix(old_local) as old_in_flight:
            old_in_flight.sendall(b'old-before')
            self.assertEqual(b'old-before', old_in_flight.recv(10))

            new_slot = SshNode('a' * 32, self.config, self.root / 'private', self.root / 'transport')
            self.addCleanup(new_slot.close)
            new_local = new_slot._forward(name, str(remote))
            self.assertEqual(old_local, new_local)
            new_inode = new_local.lstat().st_ino
            self.assertNotEqual(old_inode, new_inode)
            new_pid = new_slot.tunnel_pid(name)
            self.assertIsNotNone(new_pid)

            with connect_unix(new_local) as in_flight:
                in_flight.sendall(b'before-old-exit')
                self.assertEqual(b'before-old-exit', in_flight.recv(15))

                # P1-01 回归：新槽接管后、旧槽关闭前，旧槽已准入请求再次调用 ensure_tunnel()
                # 不得触发重建、不得强杀旧槽在途连接，也不得删除新槽活套接字。
                self.assertEqual(new_local, old_slot.ensure_tunnel(name))
                self.assertEqual(old_pid, old_slot.tunnel_pid(name))
                self.assertEqual(new_inode, new_local.lstat().st_ino)
                old_in_flight.sendall(b'old-still-live')
                self.assertEqual(b'old-still-live', old_in_flight.recv(14))
                in_flight.sendall(b'new-still-live')
                self.assertEqual(b'new-still-live', in_flight.recv(14))

                # 模拟旧槽收到 SIGTERM 优雅退场及迟到 invalidate_tunnel：仅停旧槽进程，严禁 unlink 新槽 inode 的 .sock。
                old_slot.close()
                old_slot.invalidate_tunnel(name)
                self.assertTrue(new_local.exists())
                self.assertEqual(new_inode, new_local.lstat().st_ino)
                self.assertTrue(new_slot.tunnel_alive(name))
                # 后续新请求调用 ensure_tunnel() 必须原样复用活隧道，不得误杀承载在途流的 SSH 进程。
                self.assertEqual(new_local, new_slot.ensure_tunnel(name))
                self.assertEqual(new_pid, new_slot.tunnel_pid(name))

                in_flight.sendall(b'after-old-exit')
                self.assertEqual(b'after-old-exit', in_flight.recv(14))

        # 同步验证 docker 隧道的 control.sock 同样按 inode 归属隔离。
        old_docker = old_slot._forward('docker', str(remote))
        old_ctrl = old_slot.sockets / 'control.sock'
        self.assertTrue(old_ctrl.exists())
        old_ctrl.unlink()
        new_docker = new_slot._forward('docker', str(remote))
        new_ctrl_ino = old_ctrl.lstat().st_ino
        old_slot.close()
        self.assertTrue(new_docker.exists())
        self.assertTrue(old_ctrl.exists())
        self.assertEqual(new_ctrl_ino, old_ctrl.lstat().st_ino)

        # 确认新槽自身正常退场仍会清理自己归属的 socket 与 control.sock 文件。
        new_slot.close()
        self.assertFalse(new_local.exists())
        self.assertFalse(new_docker.exists())
        self.assertFalse(old_ctrl.exists())

    def test_stale_control_socket_recovers_after_sigkill_and_cleans_on_close(self) -> None:
        """P2-01 回归：容器遭 SIGKILL 异常退出遗留死 control.sock 后，重启实例自动清理重建 ControlMaster 并在正常退出时回收。:return: None。"""
        remote = self.root / 'remote-crash.sock'
        server = socketserver.ThreadingUnixStreamServer(str(remote), _Echo)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        crashed = self.node
        docker_sock = crashed._forward('docker', str(remote))
        ctrl_sock = crashed.sockets / 'control.sock'
        self.assertTrue(ctrl_sock.exists())
        self.assertTrue(SshNode._socket_listening(ctrl_sock))
        self.assertEqual(b'before-crash', crashed._command('printf before-crash'))

        # 模拟进程被 SIGKILL 强杀（未经过 close()），磁盘残留失去监听者的 docker.sock 与 control.sock。
        proc = crashed.processes['docker']
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)
        self.assertTrue(docker_sock.exists())
        self.assertTrue(ctrl_sock.exists())
        self.assertFalse(SshNode._socket_listening(ctrl_sock))

        # 重启后的新实例在同目录重建 docker 隧道：必须清理死 control.sock、重建活 ControlMaster 并记录新归属。
        restarted = SshNode('a' * 32, self.config, self.root / 'private', self.root / 'transport')
        self.addCleanup(restarted.close)
        rebuilt_sock = restarted._forward('docker', str(remote))
        self.assertEqual(docker_sock, rebuilt_sock)
        self.assertTrue(ctrl_sock.exists())
        self.assertTrue(SshNode._socket_listening(ctrl_sock))
        self.assertIsNotNone(restarted._control_identity)
        self.assertEqual(SshNode._socket_identity(ctrl_sock), restarted._control_identity)
        self.assertEqual(b'after-crash', restarted._command('printf after-crash'))

        restarted.close()
        self.assertFalse(rebuilt_sock.exists())
        self.assertFalse(ctrl_sock.exists())


class BoundedNodeCommandTests(unittest.TestCase):
    """直接验证控制命令的总输出上限、双向管道及真实超时。"""

    def test_output_limit_stops_stdout_and_stderr_before_child_completion(self) -> None:
        """输出过大时立即收口，子进程长等待不会延迟中央拒绝。:return: None。"""
        for descriptor in (1, 2):
            script = f'import os,time; os.write({descriptor},b"x"*1048576); time.sleep(20)'
            started = time.monotonic()
            with self.subTest(descriptor=descriptor), self.assertRaises(NodeSshError) as failure:
                _run([sys.executable, '-c', script], timeout=10)
            self.assertEqual('response_too_large', failure.exception.reason)
            self.assertLess(time.monotonic() - started, 3)

    def test_large_input_and_stderr_do_not_block_each_other(self) -> None:
        """输入和stderr并行消费，完整JSON长度可由远端确认。:return: None。"""
        script = 'import os,sys; os.write(2,b"x"*100000); data=sys.stdin.buffer.read(); print(len(data))'
        self.assertEqual(b'2097152\n', _run([sys.executable, '-c', script], data=b'x' * 2097152, timeout=5))

    def test_deadline_and_error_mapping_keep_remote_output_private(self) -> None:
        """无输出超时与SSH错误分别映射，公开错误保持固定文本。:return: None。"""
        with self.assertRaises(NodeSshError) as timeout:
            _run([sys.executable, '-c', 'import time; time.sleep(20)'], timeout=0.1)
        self.assertEqual('timeout', timeout.exception.reason)
        with self.assertRaises(NodeSshError) as failure:
            _run([sys.executable, '-c', 'import sys; print("Permission denied secret-synthetic",file=sys.stderr);sys.exit(255)'])
        self.assertEqual('authentication_failed', failure.exception.reason)
        self.assertNotIn('secret-synthetic', str(failure.exception))

    def test_ssh_arguments_tighten_keepalive_for_private_key_and_password(self) -> None:
        """私钥与密码模式生成的 SSH 参数均收紧保活为 ServerAliveInterval=5、ServerAliveCountMax=2。:return: None。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        node_key = 'd' * 32
        private = root / 'private' / node_key
        private.mkdir(parents=True, mode=0o700)
        for filename in ('identity', 'known_hosts'):
            target = private / filename
            target.write_text('synthetic\n')
            target.chmod(0o600)
        wire_key = b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00 ' + b'\x01' * 32
        host_key = 'ssh-ed25519 ' + b64encode(wire_key).decode('ascii')
        for auth_method, descriptor in (('private_key', None), ('password', 9)):
            config = NodeConfiguration(name='参数核对节点', host='192.0.2.10', port=22,
                username='root', host_key=host_key, data_root='/srv/synthetic-node', auth_method=auth_method)
            node = SshNode(node_key, config, root / 'private', root / 'transport')
            arguments = node._arguments(reuse_control=False, password_descriptor=descriptor)
            with self.subTest(auth_method=auth_method):
                self.assertIn('ServerAliveInterval=5', arguments)
                self.assertIn('ServerAliveCountMax=2', arguments)
                self.assertNotIn('ServerAliveInterval=10', arguments)
                self.assertNotIn('ServerAliveCountMax=3', arguments)
                self.assertIn('ProxyCommand=none', arguments)

    def test_ssh_node_proxy_file_lifecycle_arguments_and_permission_checks(self) -> None:
        """SshNode 正确读写/删除 proxy 文件，生成不含凭据的 ProxyCommand 并拒绝不安全权限或符号链接。:return: None。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        node_key = 'e' * 32
        wire_key = b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00 ' + b'\x02' * 32
        host_key = 'ssh-ed25519 ' + b64encode(wire_key).decode('ascii')
        config = NodeConfiguration(name='代理参数节点', host='192.0.2.20', port=2222,
            username='root', host_key=host_key, data_root='/srv/synthetic-node')
        node = SshNode(node_key, config, root / 'private', root / 'transport')
        node.private.mkdir(parents=True, mode=0o700)
        for filename in ('identity', 'known_hosts'):
            target = node.private / filename
            target.write_text('synthetic\n')
            target.chmod(0o600)

        self.assertIsNone(node.read_proxy())
        self.assertIn('ProxyCommand=none', node._arguments(reuse_control=False))

        secret = 'very-secret-ssh-proxy-pass'
        proxy_url = f'socks5h://ops:{secret}@10.0.0.1:1080'
        node.save_proxy(proxy_url)
        proxy_path = node.private / 'proxy'
        self.assertEqual(0o600, proxy_path.stat().st_mode & 0o777)
        self.assertEqual(proxy_url, node.read_proxy())

        args = node._arguments(reuse_control=False)
        joined = ' '.join(args)
        self.assertNotIn(secret, joined)
        self.assertNotIn(proxy_url, joined)
        self.assertIn('ProxyJump=none', args)
        self.assertIn('ForwardAgent=no', args)
        proxy_opt = next(item for item in args if item.startswith('ProxyCommand='))
        self.assertIn('--proxy-file', proxy_opt)
        self.assertIn(str(proxy_path), proxy_opt)
        self.assertIn('--host %h --port %p', proxy_opt)

        # 权限过宽和符号链接均被 fail-closed 拒绝。
        proxy_path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, '权限'):
            node.read_proxy()
        with self.assertRaisesRegex(ValueError, '权限'):
            node._arguments(reuse_control=False)
        proxy_path.chmod(0o600)
        moved = node.private / 'saved-proxy'
        proxy_path.rename(moved)
        proxy_path.symlink_to(moved)
        with self.assertRaises(OSError):
            node.read_proxy()
        proxy_path.unlink()
        moved.unlink()

        node.save_proxy(proxy_url)
        node.remove_identity()
        self.assertFalse(node.private.exists())


if __name__ == '__main__':
    unittest.main()
