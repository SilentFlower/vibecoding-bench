"""节点级 CLI 预下载完整性校验、账号锁硬链复用、跨层超时与错误透传及本机滚动预下载测试。"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

import account_runtime
import cli_preload
import cluster_agent
import cluster_agent_client
import cluster_ssh
import system_update_prefetch
import system_updates
from cluster_nodes import NodeConfiguration
from system_updates import EnvironmentUpdate, rollout_account


def _build_valid_cli_tree(root: Path, version: str, *, content: bytes = b'#!/bin/sh\necho 2.1.354\n') -> tuple[Path, str]:
    """在临时目录构造可通过 ``cli_recovery_recipe`` 完整校验的受管 CLI 树。

    :param root: 上级目录（例如 ``cli-preload``）。
    :param version: 目标 CLI 版本号。
    :param content: ``claude`` 可执行脚本字节。
    :return: ``(version_dir, program_sha256)``。
    """
    install_dir = root / version
    pkg_dir = install_dir / 'node_modules/@anthropic-ai/claude-code'
    bin_dir = install_dir / 'node_modules/.bin'
    pkg_dir.mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)
    program = pkg_dir / 'cli.js'
    program.write_bytes(content)
    program.chmod(0o755)
    os.symlink('../@anthropic-ai/claude-code/cli.js', bin_dir / 'claude')
    (pkg_dir / 'package.json').write_text(json.dumps({'name': '@anthropic-ai/claude-code', 'version': version}), encoding='utf-8')
    package_json = install_dir / 'package.json'
    package_json.write_text(json.dumps({'dependencies': {'@anthropic-ai/claude-code': version}}), encoding='utf-8')
    lock_json = install_dir / 'package-lock.json'
    lock_json.write_text(json.dumps({
        'lockfileVersion': 3,
        'packages': {
            '': {'dependencies': {'@anthropic-ai/claude-code': version}},
            'node_modules/@anthropic-ai/claude-code': {
                'version': version,
                'resolved': f'https://registry.npmjs.org/@anthropic-ai/claude-code/-/claude-code-{version}.tgz',
                'integrity': 'sha512-' + 'A' * 86 + '==',
            },
        },
    }), encoding='utf-8')
    program_sha = hashlib.sha256(content).hexdigest()
    receipt = install_dir / '.v3-cli-install.json'
    receipt.write_text(json.dumps({
        'schema': 1,
        'protocol': 2,
        'version': version,
        'program_sha256': program_sha,
        'lock_sha256': hashlib.sha256(lock_json.read_bytes()).hexdigest(),
        'package_sha256': hashlib.sha256(package_json.read_bytes()).hexdigest(),
    }), encoding='utf-8')
    receipt.chmod(0o644)
    (install_dir / '.ready').write_text('', encoding='utf-8')
    for current, _, files in os.walk(install_dir):
        Path(current).chmod(0o755)
        for name in files:
            path = Path(current) / name
            if not path.is_symlink():
                mode = path.stat().st_mode
                path.chmod((mode & 0o777 | 0o444) & ~0o022)
    return install_dir, program_sha


class CliPreloadTests(unittest.TestCase):
    """覆盖 cli_preload 完整性核验、共享锁、残缺目录替换、跨层超时与本机停机前预下载。"""

    def test_verify_and_seed_hardlinks_replace_broken_dir_and_respects_lock(self) -> None:
        """校验回执完整性、拒绝篡改与越界摘要、在同把安装锁内原子替换残缺目录并共享 inode。@return 无。"""
        with TemporaryDirectory() as td:
            root = Path(td)
            preload_root = root / 'cli-preload'
            target_cli = root / 'env/cli'
            lock_path = root / 'env/runtime/network/cli-install.lock'
            source_dir, prog_sha = _build_valid_cli_tree(preload_root, '2.1.900')

            # 1. 摘要失配必须拒绝（走唯一生产 cli_recovery_recipe() 路径）。
            with self.assertRaises(cli_preload.CliVersionPrepareError) as ctx:
                cli_preload.verify_cli_installation(source_dir, '2.1.900', expected_program_sha256='0' * 64)
            self.assertEqual(ctx.exception.code, 'sha256_mismatch')

            # 2. 预先制造残缺目标目录（无有效回执），验证原子替换且清理 .previous/.install。
            broken = target_cli / '2.1.900'
            broken.mkdir(parents=True)
            (broken / 'stale.txt').write_text('broken', encoding='utf-8')

            # 3. 并发持锁线程验证 seed_cli_from_preload 严格与 runtime/network/cli-install.lock 互斥。
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            held = threading.Event()
            release = threading.Event()
            seeded_at: list[float] = []

            def hold_lock() -> None:
                fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    held.set()
                    release.wait(5)
                finally:
                    os.close(fd)

            holder = threading.Thread(target=hold_lock, daemon=True)
            holder.start()
            self.assertTrue(held.wait(2))
            started = time.monotonic()

            def run_seed() -> None:
                ok = cli_preload.seed_cli_from_preload(
                    preload_root, target_cli, '2.1.900', lock_path=lock_path,
                    expected_program_sha256=prog_sha,
                )
                self.assertTrue(ok)
                seeded_at.append(time.monotonic())

            worker = threading.Thread(target=run_seed, daemon=True)
            worker.start()
            time.sleep(0.15)
            self.assertEqual(seeded_at, [], '持锁期间不得并发发布目标版本目录')
            release.set()
            worker.join(5)
            holder.join(5)
            self.assertEqual(len(seeded_at), 1)
            self.assertGreaterEqual(seeded_at[0] - started, 0.14)

            # 4. 核实硬链共享 inode、残缺文件已移除且无残留暂存目录。
            dst_prog = target_cli / '2.1.900/node_modules/@anthropic-ai/claude-code/cli.js'
            src_prog = source_dir / 'node_modules/@anthropic-ai/claude-code/cli.js'
            self.assertEqual(dst_prog.stat().st_ino, src_prog.stat().st_ino)
            self.assertFalse((target_cli / '2.1.900/stale.txt').exists())
            self.assertEqual([], list(target_cli.glob('.install-*')))
            self.assertEqual([], list(target_cli.glob('.previous-*')))

            # 5. 篡改预下载文件字节后 seed 返回 False（不发布损坏文件）。
            src_prog.write_bytes(b'tampered')
            self.assertFalse(cli_preload.seed_cli_from_preload(
                preload_root, root / 'env2/cli', '2.1.900', lock_path=root / 'env2/lock',
                expected_program_sha256=prog_sha,
            ))

    def test_seed_enforces_0755_under_umask_077_and_times_out_when_lock_busy(self) -> None:
        """P0-1/P1-6：umask 077 下发布的每级目录均显式 chmod 0755 供非 root 遍历，且持锁超时抛出 lock_busy。@return 无。"""
        with TemporaryDirectory() as td:
            root = Path(td)
            os.chmod(root, 0o755)
            preload_root = root / 'cli-preload'
            env_dir = root / 'env'
            env_dir.mkdir(mode=0o755)
            os.chmod(env_dir, 0o755)
            target_cli = env_dir / 'cli'
            lock_path = env_dir / 'runtime/network/cli-install.lock'
            _, prog_sha = _build_valid_cli_tree(preload_root, '2.1.901')
            # 模拟历史遗留 0700 目录并在 umask 077（cluster_agent 真实运行掩码）下发布。
            target_cli.mkdir(mode=0o700)
            os.chmod(target_cli, 0o700)
            old_umask = os.umask(0o077)
            try:
                ok = cli_preload.seed_cli_from_preload(
                    preload_root, target_cli, '2.1.901', lock_path=lock_path,
                    expected_program_sha256=prog_sha,
                )
            finally:
                os.umask(old_umask)
            self.assertTrue(ok)
            # 核实根目录与每一级子目录均具备 0755，拒绝 umask 077 留下 0700 锁死 UID 1000/1001。
            self.assertEqual(stat.S_IMODE(target_cli.stat().st_mode), 0o755)
            published = target_cli / '2.1.901'
            for current, _, _ in os.walk(published):
                self.assertEqual(stat.S_IMODE(Path(current).stat().st_mode), 0o755,
                    f'目录 {current} 在 umask 077 下权限未显式开放 0755')
            if os.geteuid() == 0:
                probe = subprocess.run(
                    [sys.executable, '-I', '-c',
                     'import os, sys; os.setgid(1001); os.setuid(1001); '
                     'data = open(sys.argv[1], "rb").read(); '
                     'assert b"2.1.354" in data',
                     str(published / 'node_modules/.bin/claude')],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(probe.returncode, 0, probe.stderr)

            # 持续占锁时有界等待必须按 lock_timeout 快速抛出 lock_busy，杜绝在节点锁内无限阻塞。
            lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                started = time.monotonic()
                with self.assertRaises(cli_preload.CliVersionPrepareError) as ctx:
                    cli_preload.seed_cli_from_preload(
                        preload_root, target_cli, '2.1.901', lock_path=lock_path,
                        expected_program_sha256=prog_sha, lock_timeout=0.15,
                    )
                elapsed = time.monotonic() - started
            finally:
                os.close(lock_fd)
            self.assertEqual((ctx.exception.code, ctx.exception.version), ('lock_busy', '2.1.901'))
            self.assertLess(elapsed, 2.0)

    def test_direct_versions_probe_script_under_python_I_and_fail_closed(self) -> None:
        """P1-1：python3 -I 下按绝对路径准确读取 DIRECT_CLI_VERSIONS；缺失文件返回空、故障或畸形输出 fail-closed。@return 无。"""
        script = cli_preload.build_direct_versions_probe_script()
        self.assertIn('/app/tui_direct_version.py', script)
        self.assertIn('spec_from_file_location', script)

        # 用真实 python3 -I 子进程把绝对路径替换为本仓 tui_direct_version.py，验证完全不受 -I 隔离 cwd 影响。
        real_path = Path(__file__).resolve().with_name('tui_direct_version.py')
        adapted = script.replace('/app/tui_direct_version.py', str(real_path))
        proc = subprocess.run([sys.executable, '-I', '-c', adapted], capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        loaded = cli_preload.parse_direct_versions_probe_output(proc.stdout)
        from tui_direct_version import DIRECT_CLI_VERSIONS

        self.assertEqual(loaded, dict(DIRECT_CLI_VERSIONS))

        # 兼容历史 v1.67.4 单版本常量对（DIRECT_CLI_VERSION / DIRECT_CLI_SHA256）。
        with TemporaryDirectory() as legacy_td:
            legacy_mod = Path(legacy_td) / 'tui_direct_version.py'
            legacy_sha = '426c33815ca6645a772f722fbff10dbf2cbdb124a8aeab733c1365dbf8bbf61f'
            legacy_mod.write_text(
                f"DIRECT_CLI_VERSION = '2.1.321'\nDIRECT_CLI_SHA256 = '{legacy_sha}'\n",
                encoding='utf-8',
            )
            legacy_script = script.replace('/app/tui_direct_version.py', str(legacy_mod))
            legacy_proc = subprocess.run([sys.executable, '-I', '-c', legacy_script], capture_output=True, text=True, timeout=10)
            self.assertEqual(legacy_proc.returncode, 0, legacy_proc.stderr)
            self.assertEqual(
                cli_preload.parse_direct_versions_probe_output(legacy_proc.stdout),
                {'2.1.321': legacy_sha},
            )

        # 缺失文件（历史旧控制镜像）返回 {}。
        missing_script = script.replace('/app/tui_direct_version.py', '/nonexistent/tui_direct_version.py')
        missing_proc = subprocess.run([sys.executable, '-I', '-c', missing_script], capture_output=True, text=True, timeout=10)
        self.assertEqual(missing_proc.returncode, 0)
        self.assertEqual(cli_preload.parse_direct_versions_probe_output(missing_proc.stdout), {})

        # 畸形输出与容器非零退出均必须 fail-closed 抛出 CliVersionPrepareError，绝不静默返回 {}。
        with self.assertRaises(cli_preload.CliVersionPrepareError):
            cli_preload.parse_direct_versions_probe_output('not-json')
        with self.assertRaises(cli_preload.CliVersionPrepareError):
            cli_preload.parse_direct_versions_probe_output(json.dumps({'2.1.354': 'bad-sha'}))
        fake_container = Mock()
        fake_container.wait.return_value = {'StatusCode': 2}
        fake_client = Mock()
        fake_client.containers.run.return_value = fake_container
        with self.assertRaises(cli_preload.CliVersionPrepareError):
            cli_preload.inspect_control_direct_versions(fake_client, 'sha256:' + 'a' * 64, label_owner='op-test')

    def test_ensure_version_uses_preload_without_exec_and_maps_timeout_ladder(self) -> None:
        """_ensure_version 命中 cli-preload 时零调 network.exec_run；未命中走 150s/--kill-after=10 并返回结构化错误。@return 无。"""
        with TemporaryDirectory() as td:
            root = Path(td)
            runtime = account_runtime.AccountRuntime.__new__(account_runtime.AccountRuntime)
            runtime.data = root
            runtime._cli_artifact_protocol = 1
            row = {'environment_id': 'e' * 32, 'isolation_version': account_runtime.ISOLATION_VERSION}
            container = SimpleNamespace(labels={'vibebench.isolation-version': str(account_runtime.ISOLATION_VERSION)})
            network = Mock()
            runtime._row_for_container = Mock(return_value=row)
            runtime._network_container = Mock(return_value=network)
            runtime._root = Mock(return_value=root / 'environments' / ('e' * 32))
            runtime._network_runtime = Mock(return_value=root / 'environments' / ('e' * 32) / 'runtime/network')

            # 命中预下载：直接返回且零调 exec_run。
            with patch('account_runtime.seed_cli_from_preload', return_value=True) as seed_mock:
                runtime._ensure_version(container, '2.1.354')
            seed_mock.assert_called_once()
            network.exec_run.assert_not_called()

            # 未命中预下载：携带 150s / --kill-after=10，并精准映射 124/5/6/3。
            for code, expected in ((124, 'timeout'), (5, 'lock_busy'), (6, 'npm_failed'), (3, 'version_mismatch')):
                network.exec_run.reset_mock()
                network.exec_run.return_value = SimpleNamespace(exit_code=code, output=b'')
                with patch('account_runtime.seed_cli_from_preload', return_value=False):
                    with self.assertRaises(cli_preload.CliVersionPrepareError) as ctx:
                        runtime._ensure_version(container, '2.1.354')
                self.assertEqual(ctx.exception.code, expected)
                self.assertEqual(ctx.exception.version, '2.1.354')
                self.assertEqual(
                    network.exec_run.call_args.args[0],
                    ['timeout', '--kill-after=10', '150', '/usr/local/bin/v3-cli-version', '2.1.354'],
                )

    def test_cross_layer_prepare_timeouts_and_cli_failure_forwarding(self) -> None:
        """核对 UDS 360s、SSH 380s 超时阶梯，以及 cluster_agent → cluster_ssh 白名单 cli_failure 零泄漏透传。@return 无。"""
        # 1. cluster_agent_client prepare UDS 超时必须为 360s。
        captured_timeouts: list[float | None] = []

        class FakeConn:
            def __init__(self, path, timeout):
                captured_timeouts.append(timeout)

            def request(self, *args, **kwargs):
                pass

            def getresponse(self):
                resp = Mock()
                resp.status = 200
                resp.read.return_value = json.dumps({'ok': True, 'result': {'protocol': 1}}).encode()
                return resp

            def close(self):
                pass

        with patch.object(cluster_agent_client, '_NodeConnection', FakeConn):
            res = cluster_agent_client.node_agent_request(Path('/tmp'), 'a' * 64, 'prepare', b'{}')
        self.assertTrue(res['ok'])
        self.assertEqual(captured_timeouts, [cli_preload.NODE_AGENT_PREPARE_TIMEOUT_SECONDS])
        self.assertEqual(captured_timeouts[0], 360)

        # 2. cluster_agent 仅序列化白名单 cli_failure，不含原始秘密。
        with TemporaryDirectory() as agent_td:
            agent_root = Path(agent_td)
            (agent_root / 'cluster-node.json').write_text(json.dumps({
                'protocol': 1, 'node_key': 'a' * 32, 'deployment_id': 'dep',
            }), encoding='utf-8')
            executor = SimpleNamespace(
                data=agent_root, host_data=agent_root, node_key='a' * 32, deployment='dep',
                client=Mock(), database=Mock(),
            )
            host = SimpleNamespace(
                executor=executor, attach_grants=Mock(), close=Mock(),
                runtime_factory=Mock(),
                gateway=SimpleNamespace(lease_mirror=SimpleNamespace(lock=threading.Lock(), draft_authorizer=None)),
            )
            with patch.object(cluster_agent, 'execute_operation',
                              side_effect=cli_preload.CliVersionPrepareError('timeout', '2.1.354', detail='SECRET_SHOULD_NOT_LEAK')), \
                    patch.object(cluster_agent, 'node_admission'):
                app = cluster_agent.create_node_app(executor, host, 'b' * 64, 'v-test')
                with TestClient(app) as client:
                    reply = client.post('/operations/prepare', content=b'{}', headers={'x-v3-node-token': 'b' * 64})
            body = reply.json()
            self.assertFalse(body['ok'])
            self.assertEqual(body['cli_failure'], {'code': 'timeout', 'version': '2.1.354'})
            self.assertNotIn('SECRET_SHOULD_NOT_LEAK', json.dumps(body))

        # 3. cluster_ssh prepare 使用 380s 超时并还原 CliVersionPrepareError。
        import base64
        valid_ed25519 = 'ssh-ed25519 ' + base64.b64encode(b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00 ' + b'\x01' * 32).decode('ascii')
        with TemporaryDirectory() as td:
            root = Path(td)
            cfg = NodeConfiguration(
                name='n1', host='127.0.0.1', port=22, username='u', data_root='/data/node',
                host_key=valid_ed25519,
            )
            node = cluster_ssh.SshNode('c' * 32, cfg, root, root)
            ssh_timeouts: list[float | None] = []

            def fake_cmd(command, *, data=None, timeout=15, maximum_output=256 * 1024):
                ssh_timeouts.append(timeout)
                return json.dumps({
                    'ok': False, 'reason': 'node_preparation_failed',
                    'error_type': 'CliVersionPrepareError',
                    'cli_failure': {'code': 'lock_busy', 'version': '2.1.354'},
                }).encode()

            node._command = fake_cmd  # type: ignore[method-assign]
            with self.assertRaises(cli_preload.CliVersionPrepareError) as ctx:
                node._execute_environment('flower2api-node-' + '1' * 24, {}, 'prepare')
            self.assertEqual(ssh_timeouts, [cli_preload.NODE_SSH_PREPARE_TIMEOUT_SECONDS])
            self.assertEqual(ssh_timeouts[0], 380)
            self.assertEqual((ctx.exception.code, ctx.exception.version), ('lock_busy', '2.1.354'))

    def test_rollout_account_preloads_cli_before_stop_and_keeps_running_on_failure(self) -> None:
        """本机滚动更新在 _stop_environment 之前预下载缺失 CLI；失败时零停机且返回具体版本与原因。@return 无。"""
        with TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / 'bench.sqlite'
            env_id = 'a' * 32
            conn = sqlite3.connect(db_path)
            conn.execute('CREATE TABLE accounts(id INTEGER PRIMARY KEY, name TEXT, enabled INTEGER, cc2api_account_id INTEGER, claude_code_version TEXT)')
            conn.execute('CREATE TABLE account_environments(environment_id TEXT PRIMARY KEY, account_id INTEGER, name TEXT, generation INTEGER, state TEXT, container_id TEXT, network_container_id TEXT, sender_container_id TEXT)')
            conn.execute("INSERT INTO accounts VALUES(1, 'cc-local', 1, 10, '2.1.354')")
            conn.execute("INSERT INTO account_environments VALUES(?, 1, 'cc-local', 3, 'ready', 'c1', 'n1', 's1')", (env_id,))
            conn.commit()
            conn.close()

            def open_db():
                c = sqlite3.connect(db_path)
                c.row_factory = sqlite3.Row
                return c

            env_root = root / 'environments' / env_id
            (env_root / 'runtime').mkdir(parents=True)
            runtime = Mock()
            runtime.database = open_db
            runtime.environment_lock.return_value = threading.Lock()
            runtime.owns_environment.return_value = True
            runtime.credential_ownership = None
            runtime._root.return_value = env_root
            runtime.environment_jobs.return_value = []
            runtime.rollout_capacity.return_value = Mock(__enter__=Mock(), __exit__=Mock(return_value=False))
            runtime.client.images.get.return_value = SimpleNamespace(attrs={'Config': {'Labels': {
                'vibebench.cli-install-version': '2', 'vibebench.tui-direct-protocol': '1',
            }}})
            runtime.gateway._request.side_effect = lambda method, path, body=None: (
                {'work_enabled': True} if path.endswith('/work-control')
                else {'status': 'active'} if path.endswith('/config')
                else {'active': 0, 'waiting': 0, 'importing': 0, 'holders': [], 'lease': {'owner': f'maintenance:system-update:op-1:{env_id}', 'generation': 'g1', 'exclusive': True, 'phase': 'claimed'}}
            )
            runtime.ensure_cli_preloaded.side_effect = cli_preload.CliVersionPrepareError('timeout', '2.1.354')

            body = EnvironmentUpdate(operation_id='op-1', epoch='ep-1', environment_id=env_id, generation=3, action='rollout')
            record = {
                'operation_id': 'op-1',
                'epoch': 'ep-1',
                'target_image_id': 'sha256:' + '9' * 64,
                'account_release': 'v-new',
                'environments': {env_id: {
                    'account_id': 1, 'gateway_account_id': 10, 'generation': 3,
                    'origin': {'image_id': 'sha256:' + '1' * 64, 'release': 'v-old'},
                    'roles': {'cli': 'c1', 'network': 'n1', 'sender': 's1'},
                }},
            }
            with patch('system_updates.image_origin', return_value={'image_id': 'sha256:' + '1' * 64, 'release': 'v-old'}), \
                    patch('system_updates.sender_install_busy', return_value=False), \
                    patch('system_updates.partial_restore_ready'), \
                    patch('system_updates.validate_records'), \
                    patch('system_updates.read_resources', return_value={'cpus': {}, 'persisted_cpus': False}), \
                    patch('agy_environment.lookup_environment', return_value=None):
                with self.assertRaises(cli_preload.CliVersionPrepareError) as ctx:
                    rollout_account(runtime, body, record)
            self.assertEqual((ctx.exception.code, ctx.exception.version), ('timeout', '2.1.354'))
            # 停机前预下载失败绝不停止原运行容器，也不把 ready 状态改成 reconcile。
            runtime._stop_environment.assert_not_called()
            runtime._update.assert_not_called()

    def test_prefetch_preloads_node_cli_and_reports_structured_failure(self) -> None:
        """system_update_prefetch 在镜像预取后预下载节点活跃 Claude CLI，失败时回报 prefetching_cli 与 cli_version。@return 无。"""
        with TemporaryDirectory() as td:
            root = Path(td)
            data = root / 'data'
            data.mkdir()
            op_path = root / 'op.json'
            op_path.write_text(json.dumps({
                'operation_id': 'op-prefetch', 'epoch': 'ep-1', 'target_release': 'v-new', 'phase': 'preparing',
            }), encoding='utf-8')
            op_path.chmod(0o600)
            db = sqlite3.connect(data / 'db.sqlite')
            db.execute('CREATE TABLE cluster_nodes(id INTEGER PRIMARY KEY, node_key TEXT, name TEXT, kind TEXT, enabled INTEGER, deleted_at REAL, revision INTEGER, config_json TEXT, preparation_json TEXT)')
            db.execute('CREATE TABLE accounts(id INTEGER PRIMARY KEY, name TEXT, deleted_at REAL, claude_code_version TEXT)')
            db.execute('CREATE TABLE account_node_assignments(account_id INTEGER PRIMARY KEY, node_id INTEGER)')
            db.execute('CREATE TABLE account_environments(environment_id TEXT PRIMARY KEY, account_id INTEGER, state TEXT)')
            db.execute('CREATE TABLE app_settings(key TEXT PRIMARY KEY, value TEXT)')
            import base64
            valid_ed25519 = 'ssh-ed25519 ' + base64.b64encode(b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00 ' + b'\x02' * 32).decode('ascii')
            cfg = {'name': 'de-node', 'host': '127.0.0.1', 'port': 22, 'username': 'u', 'data_root': '/data/de',
                   'host_key': valid_ed25519}
            db.execute("INSERT INTO cluster_nodes VALUES(2, ?, 'de-node', 'ssh', 1, NULL, 1, ?, ?)",
                       ('d' * 32, json.dumps(cfg), json.dumps({'release': 'v-old'})))
            db.execute("INSERT INTO cluster_nodes VALUES(3, ?, 'paused-node', 'ssh', 0, NULL, 1, ?, ?)",
                       ('e' * 32, json.dumps({**cfg, 'name': 'paused-node', 'data_root': '/data/paused'}),
                        json.dumps({'release': 'v-old'})))
            db.execute("INSERT INTO accounts VALUES(12, 'claude-12', NULL, '2.1.354')")
            db.execute("INSERT INTO account_node_assignments VALUES(12, 2)")
            db.execute("INSERT INTO account_environments VALUES(?, 12, 'ready')", ('f' * 32,))
            db.commit()
            db.close()

            fake_account_img = SimpleNamespace(
                id='sha256:' + 'e' * 64,
                attrs={'Config': {'Labels': {'vibebench.cli-install-version': '2', 'vibebench.tui-direct-protocol': '1'}}},
            )
            fake_control_img = SimpleNamespace(id='sha256:' + 'c' * 64)
            fake_node = Mock()
            fake_node.docker_socket.return_value = root / 'docker.sock'
            request = {
                'operation_id': 'op-prefetch', 'epoch': 'ep-1', 'target_release': 'v-new', 'deployment': 'dep',
                'selection': {
                    'control': {'release': 'v-new', 'reference': 'ctrl:new'},
                    'account': {'release': 'v-new', 'reference': 'acc:new'},
                },
            }
            with patch.object(system_update_prefetch, 'from_env', return_value=Mock()), \
                    patch.object(system_update_prefetch, 'SshNode', return_value=fake_node), \
                    patch.object(system_update_prefetch.NodeDeployment, 'prefetch_images',
                                 return_value=('v-new', fake_control_img, fake_account_img)), \
                    patch.object(system_update_prefetch, 'DockerClient', return_value=Mock()), \
                    patch.object(system_update_prefetch, 'preload_cli_on_docker',
                                 side_effect=cli_preload.CliVersionPrepareError('timeout', '2.1.354')) as preload_mock:
                receipt = system_update_prefetch.prefetch(request, data, root / 'sock', op_path)
            preload_mock.assert_called_once()
            self.assertIn('2.1.354', preload_mock.call_args.args[3])
            self.assertEqual([item['node_id'] for item in receipt['nodes']], [2])
            node_res = receipt['nodes'][0]
            self.assertEqual(node_res['phase'], 'failed')
            self.assertEqual(node_res['preparation']['phase'], 'prefetching_cli')
            self.assertEqual(node_res['preparation']['cli_version'], '2.1.354')
            self.assertEqual(node_res['preparation']['reason_code'], 'timeout')

            # 兼容全停传 include_disabled=True 时必须同时覆盖已暂停接单的已安装受管节点。
            with patch.object(system_update_prefetch, 'from_env', return_value=Mock()), \
                    patch.object(system_update_prefetch, 'SshNode', return_value=fake_node), \
                    patch.object(system_update_prefetch.NodeDeployment, 'prefetch_images',
                                 return_value=('v-new', fake_control_img, fake_account_img)), \
                    patch.object(system_update_prefetch, 'DockerClient', return_value=Mock()), \
                    patch.object(system_update_prefetch, 'preload_cli_on_docker', return_value=[]):
                full_receipt = system_update_prefetch.prefetch(
                    {**request, 'include_disabled': True}, data, root / 'sock', op_path,
                )
            self.assertEqual([item['node_id'] for item in full_receipt['nodes']], [2, 3])
            self.assertTrue(all(item['phase'] == 'prepared' for item in full_receipt['nodes']))


if __name__ == '__main__':
    unittest.main()
