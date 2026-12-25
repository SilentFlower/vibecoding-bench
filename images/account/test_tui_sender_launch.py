"""用部署者拥有的合成配置检查本机提供方的地址和文件归属边界。"""

from contextlib import nullcontext
from hashlib import sha256
from http.client import HTTPResponse
import json
import os
import shutil
from subprocess import run
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from email.utils import formatdate
from pathlib import Path
from socket import SHUT_WR, socketpair
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

import tui_sender_launch as launch
from tui_workspace_launch import bound_upstream_session


class NativeWorkspaceTests(TestCase):
    """核对权限判定的临时存储与原生池身份。"""

    def test_pooled_classifiers_use_distinct_storage_and_same_runtime_identity(self):
        """两个判定共用池 ID，实际启动和清理分别归属自己的临时目录。@return 无。"""
        target = str(uuid4()).upper()
        reservation = {"account_id": 3, "environment_id": "合成环境", "principal_id": 8,
                       "session_id": str(uuid4()), "reservation_id": str(uuid4())}
        commands = [{"action": "send", "reservation_id": reservation["reservation_id"],
                     "upstream_session_id": target} for _ in range(2)]
        with TemporaryDirectory() as directory, patch.object(launch, "STORAGE", Path(directory)):
            with launch.transient_workspace(reservation, commands[0]) as first, \
                    launch.transient_workspace(reservation, commands[1]) as second, \
                    patch("tui_workspace_launch.Popen") as spawn:
                self.assertNotEqual(first, second)
                self.assertNotEqual(commands[0]["workspace"]["native_session_id"],
                                    commands[1]["workspace"]["native_session_id"])
                for command in commands:
                    storage = command["_classifier_storage"]
                    home, _ = launch.session_paths(command)
                    self.assertEqual(bound_upstream_session(reservation, storage), target)
                    self.assertNotEqual(command["workspace"]["native_session_id"], target)
                    launch.launch_workspace_cli(reservation, command, program=Path("/fixture/official"),
                        arguments=[], config_dir=home / ".claude", environment={}, resume=False,
                        terminal_fd=0, storage=storage)
                    self.assertEqual(spawn.call_args.args[0][-2:], ["--session-id", target])
            self.assertFalse(Path(first).exists())
            self.assertFalse(Path(second).exists())


@skipUnless(os.geteuid() == 0, "需要核对安装程序与回执的 root 归属")
class ManagedProgramTests(TestCase):
    """沿固定安装入口核对实际回执、文件缓存及 sender 可读权限。"""

    def setUp(self):
        """准备独立的固定版本安装目录。@return 无。"""
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.install = self.root / 'cli/2.1.293'
        self.program = self.install / 'node_modules/.bin/claude'
        self.program.parent.mkdir(parents=True)
        (self.install / '.ready').touch()
        for item in (patch.object(launch, 'INSTALL', self.install), patch.object(launch, '_verified_program', None),
                     patch.object(launch, 'direct_model_enabled', return_value=False)):
            item.start()
            self.addCleanup(item.stop)

    def _register(self, content):
        self.program.write_bytes(content)
        self.program.chmod(0o755)
        receipt = self.install / '.v3-cli-install.json'
        receipt.write_text(json.dumps({'schema': 1, 'protocol': 2, 'version': self.install.name,
            'program_sha256': sha256(content).hexdigest(), 'extra': {'kept': True}}))
        receipt.chmod(0o644)
        return receipt

    def _installer(self):
        lock = self.root / 'run/cli-install.lock'
        lock.parent.mkdir(exist_ok=True)
        script = self.root / 'install.sh'
        script.write_text(Path(__file__).with_name('cli-version.sh').read_text()
            .replace('/run/v3/cli-install.lock', '__INSTALL_LOCK__')
            .replace('/cli', str(self.root / 'cli')).replace('__INSTALL_LOCK__', str(lock)))
        return script

    def _sender(self, direct=False):
        self.root.chmod(0o755)
        library = self.root / 'library'
        library.mkdir(mode=0o755, exist_ok=True)
        for source in Path(__file__).parent.glob('*.py'):
            shutil.copyfile(source, library / source.name)
        orchestrator = Path(__file__).resolve().parents[2] / 'services/orchestrator'
        for name in ('runtime_files.py', 'tui_workspace_launch.py', 'tui_direct_version.py'):
            shutil.copyfile(orchestrator / name, library / name)
        code = ('from pathlib import Path\nimport sys,subprocess\nimport tui_sender_launch as launch\n'
                'launch.INSTALL=Path(sys.argv[1])\n'
                'launch.direct_model_enabled=lambda: sys.argv[2]=="1"\n'
                'with launch._open_program() as (path,fd):\n'
                ' subprocess.run([f"/proc/self/fd/{fd}","--version"],pass_fds=(fd,),check=True)\n')
        return run(['/usr/bin/python3', '-c', code, str(self.root / 'cli/2.1.293'), '1' if direct else '0'], cwd=self.root,
            user=1001, group=1001, extra_groups=(), capture_output=True, text=True,
            env={'PATH': os.defpath, 'PYTHONPATH': str(library), 'PYTHONDONTWRITEBYTECODE': '1'})

    def test_different_programs_follow_existing_receipts_and_sender_identity(self):
        """两份不同摘要程序沿同一固定入口执行，扩展元数据保持兼容。@return 无。"""
        for name in ('first', 'second'):
            self._register(f"#!/bin/sh\nprintf '2.1.293 {name}\\n'\n".encode())
            self.assertEqual(launch.official_program(), self.program)
            result = self._sender()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), f'2.1.293 {name}')

    def test_changed_receipt_and_corrupted_program_invalidate_original_cache(self):
        """登记变化和实际字节损坏都由原启动缓存重新核验。@return 无。"""
        receipt = self._register(b'original registered program')
        launch.official_program()
        original = receipt.read_bytes()
        value = json.loads(original)
        value['program_sha256'] = 'a' * 64
        receipt.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, '安装回执不符'):
            launch.official_program()
        receipt.write_bytes(original)
        launch.official_program()
        self.program.write_bytes(b'corrupted program')
        with self.assertRaisesRegex(ValueError, '安装回执不符'):
            launch.official_program()

    def test_private_install_migrates_once_and_actual_sender_executes(self):
        """原私有安装完成目录及回执迁移，受限 UID 实际打开并执行。@return 无。"""
        receipt = self._register(b"#!/bin/sh\nprintf '2.1.293 migrated\\n'\n")
        original = receipt.read_bytes()
        receipt.chmod(0o600)
        for directory in (self.install, self.program.parents[1], self.program.parent):
            directory.chmod(0o700)
        script = self._installer()
        result = run(['bash', str(script), '2.1.293'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(receipt.read_bytes(), original)
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o644)
        result = self._sender()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), '2.1.293 migrated')

    def test_original_npm_install_publishes_readable_receipt_under_private_umask(self):
        """原 npm 安装入口在私有 umask 下仍可由 sender 读取并执行。@return 无。"""
        shutil.rmtree(self.install)
        script = self._installer()
        tools = self.root / 'tools'
        tools.mkdir()
        npm = tools / 'npm'
        npm.write_text('''#!/bin/sh
set -eu
prefix="$3"
mkdir -p "$prefix/node_modules/.bin"
printf '#!/bin/sh\\nprintf "2.1.293 installed\\\\n"\\n' > "$prefix/node_modules/.bin/claude"
chmod 700 "$prefix/node_modules/.bin/claude"
printf '{}' > "$prefix/package.json"
printf '{}' > "$prefix/package-lock.json"
''')
        npm.chmod(0o755)
        result = run(['bash', '-c', 'umask 077; exec bash "$@"', 'isolated-install', str(script), '2.1.293'],
            env={**os.environ, 'PATH': str(tools) + os.pathsep + os.defpath}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self._sender()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), '2.1.293 installed')

    def test_bad_receipt_permissions_and_legacy_missing_receipt_keep_protection(self):
        """坏登记和可写回执拒绝，历史缺回执仍只接纳原交付字节。@return 无。"""
        content = b'known legacy bytes'
        receipt = self._register(content)
        receipt.chmod(0o666)
        with self.assertRaisesRegex(ValueError, '归属或权限'):
            launch.official_program()
        receipt.chmod(0o644)
        value = json.loads(receipt.read_text())
        value['version'] = '2.1.303'
        receipt.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, '所选版本'):
            launch.official_program()
        receipt.unlink()
        with patch.object(launch, 'PROGRAM_SHA256', sha256(content).hexdigest()):
            self.assertEqual(launch.official_program(), self.program)
            self.program.write_bytes(b'changed legacy bytes')
            with self.assertRaisesRegex(ValueError, '安装回执不符'):
                launch.official_program()


    def test_release_selected_direct_and_legacy_paths_use_their_own_receipts(self):
        """已发布的直发与旧版选择分别读取原安装回执，真实 UID 执行对应程序。@return 无。"""
        legacy = self.program
        self._register(b"#!/bin/sh\nprintf '2.1.293 legacy\\n'\n")
        self.install = self.root / 'cli' / launch.DIRECT_CLI_VERSION
        self.program = self.install / 'node_modules/.bin/claude'
        self.program.parent.mkdir(parents=True)
        (self.install / '.ready').touch()
        content = f"#!/bin/sh\nprintf '{launch.DIRECT_CLI_VERSION} direct\\n'\n".encode()
        receipt = self._register(content)
        with patch.object(launch, 'direct_model_enabled', return_value=True):
            with launch._open_program() as (path, _):
                self.assertEqual(path, self.program)
            with launch._open_program(launch.VERSION) as (path, _):
                self.assertEqual(path, legacy)
            result = self._sender(direct=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), f'{launch.DIRECT_CLI_VERSION} direct')
            receipt.unlink()
            with patch.object(launch, 'DIRECT_CLI_SHA256', sha256(content).hexdigest()):
                with launch._open_program() as (path, _):
                    self.assertEqual(path, self.program)
                self.program.write_bytes(b'changed direct program')
                with self.assertRaisesRegex(ValueError, '安装回执不符'):
                    with launch._open_program():
                        self.fail('损坏程序不能沿历史摘要恢复')

    def test_cli_version_timeout_kills_npm_process_tree_and_releases_lock(self):
        """真实执行 timeout + cli-version.sh：超时后终止捕获 SIGTERM 的孙进程、立刻释放锁并清理暂存目录。@return 无。"""
        import fcntl
        import time

        script = self._installer()
        fake_bin = self.root / 'fake-bin'
        fake_bin.mkdir()
        pid_file = self.root / 'grandchild.pid'
        log_file = self.root / 'cli-install.log'
        # 将日志路径替换为临时路径，避免非 root 单测写入 /var/log。
        script.write_text(script.read_text()
            .replace('/var/log/v3-cli-install.log', str(log_file))
            .replace('mkdir -p /cli /run/v3', f'mkdir -p {self.root / "cli"} {self.root / "run"}'))
        # 构造伪 npm：派生屏蔽 SIGTERM 的孙进程并故意挂起，验证 setsid 进程组清理与 9>&- 零锁继承。
        fake_npm = fake_bin / 'npm'
        fake_npm.write_text(
            '#!/usr/bin/env bash\n'
            'bash -c \'trap "" TERM; sleep 60\' &\n'
            f'echo "$!" > "{pid_file}"\n'
            'sleep 60\n'
        )
        fake_npm.chmod(0o755)
        env = {**os.environ, 'PATH': f'{fake_bin}:{os.environ.get("PATH", os.defpath)}',
               'V3_CLI_LOCK_TIMEOUT': '2'}
        result = run(['timeout', '--kill-after=5', '2', 'bash', str(script), '2.1.354'],
                     capture_output=True, text=True, env=env, timeout=15)
        self.assertEqual(result.returncode, 124, result.stderr)
        # 确认孙进程已真实退出（先等待最多 1 秒防止内核收尸延迟）。
        self.assertTrue(pid_file.exists(), '伪 npm 未启动孙进程')
        grandchild_pid = int(pid_file.read_text().strip())
        dead = False
        for _ in range(20):
            try:
                os.kill(grandchild_pid, 0)
            except ProcessLookupError:
                dead = True
                break
            time.sleep(0.05)
        self.assertTrue(dead, f'孙进程 {grandchild_pid} 超时后仍残留')
        # 锁必须可被立即非阻塞获取，无残留 fd 9 占锁。
        lock_path = self.root / 'run/cli-install.lock'
        with lock_path.open('rb+') as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        # 无 .install-* 暂存目录残留。
        self.assertEqual([], list((self.root / 'cli').glob('.install-*')))

    def test_cli_version_distinct_exit_codes_for_lock_npm_and_mismatch(self):
        """核验 cli-version.sh 针对锁占用超时(5)、npm 失败(6)与版本不匹配(3)返回受控退出码。@return 无。"""
        import fcntl

        script = self._installer()
        fake_bin = self.root / 'fake-bin-codes'
        fake_bin.mkdir()
        log_file = self.root / 'cli-install-codes.log'
        script.write_text(script.read_text()
            .replace('/var/log/v3-cli-install.log', str(log_file))
            .replace('mkdir -p /cli /run/v3', f'mkdir -p {self.root / "cli"} {self.root / "run"}'))
        env = {**os.environ, 'PATH': f'{fake_bin}:{os.environ.get("PATH", os.defpath)}',
               'V3_CLI_LOCK_TIMEOUT': '1'}
        # 1. 锁占用超时返回 5。
        lock_path = self.root / 'run/cli-install.lock'
        lock_path.touch()
        with lock_path.open('rb+') as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = run(['bash', str(script), '2.1.354'], capture_output=True, text=True, env=env, timeout=10)
            fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
        self.assertEqual(locked.returncode, 5)
        # 2. npm 返回非零返回 6 并清理暂存。
        fake_npm = fake_bin / 'npm'
        fake_npm.write_text('#!/usr/bin/env bash\nexit 17\n')
        fake_npm.chmod(0o755)
        npm_fail = run(['bash', str(script), '2.1.354'], capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(npm_fail.returncode, 6)
        self.assertEqual([], list((self.root / 'cli').glob('.install-*')))
        # 3. claude --version 与目标版本不匹配返回 3 并清理暂存。
        fake_npm.write_text(
            '#!/usr/bin/env bash\n'
            'prefix=""\n'
            'while [[ $# -gt 0 ]]; do\n'
            '  if [[ "$1" == "--prefix" ]]; then prefix="$2"; shift 2; else shift; fi\n'
            'done\n'
            'mkdir -p "$prefix/node_modules/.bin"\n'
            'printf "#!/usr/bin/env bash\\necho 9.9.9\\n" > "$prefix/node_modules/.bin/claude"\n'
            'chmod 755 "$prefix/node_modules/.bin/claude"\n'
        )
        fake_npm.chmod(0o755)
        mismatch = run(['bash', str(script), '2.1.354'], capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(mismatch.returncode, 3)
        self.assertEqual([], list((self.root / 'cli').glob('.install-*')))



class ManagedOAuthTests(TestCase):
    """受管凭据只随匹配的账号模型请求走原 sender。"""

    def test_direct_proxy_uses_each_current_sender_and_node(self):
        """每个 sender 按原托管身份、代次及对应代理授权，不需要节点选择文件。"""
        engine = Path(launch.__file__).with_name('tui-direct-mod') / 'hooks/engine.js'
        hook = sha256(engine.read_bytes()).hexdigest()
        with TemporaryDirectory() as directory, patch.dict(os.environ, {
                'V3_TUI_DIRECT': '1', 'V3_TUI_MANAGED_POLICY': '1'}):
            root = Path(directory)
            for account, environment, generation in ((12, 'a' * 32, 3), (21, 'b' * 32, 7), (13, 'c' * 32, 9)):
                identity = {'account_id': account, 'environment_id': environment}
                binding = {**identity, 'generation': generation}
                proxy = f'socks5://192.0.2.{account}:1080'
                policy = {**identity, 'managed_order': True, 'direct_hook_sha256': hook}
                config = {'binding': binding, 'proxy_url': proxy, 'allowed_origin': launch.ACCOUNT_ORIGIN,
                          'tui_direct': True, 'tui_managed_policy': policy}
                config_path = root / f'{account}.json'
                config_path.write_text(json.dumps(config))
                with patch.dict(os.environ, {'V3_SENDER_CONFIG': str(config_path)}):
                    self.assertEqual(launch.direct_proxy(binding), proxy)
                    for mismatch in ({'account_id': 22}, {'environment_id': 'd' * 32}, {'generation': generation + 1}):
                        with self.assertRaisesRegex(ValueError, '账号绑定已变化'):
                            launch.direct_proxy({**binding, **mismatch})
                        with self.assertRaisesRegex(ValueError, '账号绑定已变化'):
                            launch.startup_proxy({**binding, **mismatch})
                    observed, current = launch.startup_proxy(binding)
                    self.assertEqual(observed, proxy)
                    self.assertTrue(current())
                    replacement = root / 'replacement.json'
                    replacement.write_text(json.dumps({**config, 'proxy_url': 'socks5://192.0.2.99:1080'}))
                    replacement.replace(config_path)
                    self.assertFalse(current())
                    observed, current = launch.startup_proxy(binding)
                    self.assertEqual(observed, 'socks5://192.0.2.99:1080')
                    self.assertTrue(current())
                    config_path.write_text(json.dumps({**config, 'tui_managed_policy': {**policy, 'account_id': 23}}))
                    with self.assertRaisesRegex(ValueError, '管理员 Mod'):
                        launch.direct_proxy(binding)
                    with self.assertRaisesRegex(ValueError, '管理员 Mod'):
                        launch.startup_proxy(binding)

    def test_managed_policy_guard_requires_same_account_and_generation(self):
        """策略守卫只在真实账号模式和本代预留同时成立时启用。@return 无。"""
        binding = {'account_id': 42, 'environment_id': 'account-environment', 'generation': 3}
        command = {'workspace': {'native_session_id': 'e9067436-4d42-4582-bd00-e864bfc29d66'}}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / 'sender.json'
            hook = Path(launch.__file__).with_name("tui-direct-mod") / "hooks/engine.js"
            policy = {'account_id': 42, 'environment_id': 'account-environment', 'managed_order': True,
                      'direct_hook_sha256': sha256(hook.read_bytes()).hexdigest()}
            config.write_text(json.dumps({'binding': binding, 'allowed_origin': launch.ACCOUNT_ORIGIN,
                'tui_managed_policy': policy, 'tui_direct': True, 'tui_direct_from_release': True}))
            with (patch.object(launch, 'STORAGE', root / 'native'), patch.dict(os.environ, {
                    'V3_TUI_MANAGED_POLICY': '1', 'V3_TUI_MANAGED_OAUTH': '1', 'V3_TUI_DIRECT': '1',
                    'V3_SENDER_CONFIG': str(config)}),
                  patch.object(launch, 'launch_workspace_cli') as workspace,
                  patch.object(launch, '_open_program', side_effect=lambda version=None: nullcontext((None, 9))),
                  patch.object(launch, '_loopback_channel', side_effect=lambda port: nullcontext((
                      ['--oauth-loopback', str(port), '8'], (8,))))):
                home, mod = launch.session_paths(command)
                options = {'arguments': [], 'config_dir': home / '.claude', 'environment': {}, 'resume': False, 'terminal_fd': 7,
                    'mod_dir': mod, 'model_endpoint': ('http://127.0.0.1:8476/model/current', '')}
                for mismatch in ({'account_id': 41}, {'environment_id': 'other'}, {'generation': 2}):
                    with self.assertRaisesRegex(ValueError, '账号绑定已变化'):
                        launch.launch_session({**binding, **mismatch}, command, oauth_file=True, **options)
                with self.assertRaisesRegex(ValueError, '完整账号凭据'):
                    launch.launch_session(binding, command, **options)
                workspace.assert_not_called()
                launch.launch_session(binding, command, oauth_file=True, **options)
                self.assertEqual(workspace.call_args.kwargs['arguments'][:4],
                                 ['--oauth-loopback', '8476', '8', '--managed-policy'])
                self.assertEqual(workspace.call_args.kwargs['inherited_fds'], (8,))
                environment = workspace.call_args.kwargs['environment']
                self.assertEqual(environment['HTTPS_PROXY'], 'http://127.0.0.1:8476')
                self.assertEqual(environment['ANTHROPIC_BASE_URL'], launch.ACCOUNT_ORIGIN)
                self.assertEqual(environment['FLOWER_TUI_DIRECT_REQUIRED'], '1')
                self.assertEqual(environment['DISABLE_AUTO_COMPACT'], '1')
                self.assertEqual(environment['CLAUDE_CODE_BLOCKING_LIMIT_OVERRIDE'], '10000000')
                self.assertNotIn('CLAUDE_CODE_OAUTH_TOKEN', environment)
                self.assertNotIn('CLAUDE_CODE_PROMPT_CACHE_TTL', environment)
                self.assertNotIn('DISABLE_PROMPT_CACHING', environment)
                for ttl in ('5m', '1h'):
                    sent = {**options, 'environment': {'CLAUDE_CODE_PROMPT_CACHE_TTL': ttl,
                                                       'FORCE_PROMPT_CACHING_5M': '1'}}
                    launch.launch_session(binding, command, oauth_file=True, **sent)
                    environment = workspace.call_args.kwargs['environment']
                    self.assertEqual(environment['CLAUDE_CODE_PROMPT_CACHE_TTL'], ttl)
                    self.assertNotIn('FORCE_PROMPT_CACHING_5M', environment)
                    self.assertNotIn('DISABLE_PROMPT_CACHING', environment)
                workspace.reset_mock()
                with patch.dict(os.environ, {'V3_TUI_DIRECT': '0'}):
                    self.assertFalse(launch.account_ready())
                    with self.assertRaisesRegex(ValueError, "需要已授权的 CLI 直发"):
                        launch.launch_session(binding, command, oauth_file=True, **options)
                workspace.assert_not_called()
                with patch.dict(os.environ, {'V3_TUI_MANAGED_POLICY': ''}):
                    self.assertFalse(launch.account_ready())
                    with self.assertRaisesRegex(ValueError, "缺少同发行的管理员 Mod"):
                        launch.launch_session(binding, command, oauth_file=True, **options)
                workspace.assert_not_called()

    def test_model_error_completeness_follows_http_framing(self):
        """同一签名 400 的修复资格取决于完整 HTTP 正文。@return 无。"""
        body = b'{"error":{"type":"invalid_request_error","message":"Invalid signature in thinking block"}}'
        chunk = f"{len(body):x}\r\n".encode() + body + b"\r\n"
        for framing, payload, complete in (
            (b"Connection: close", body, True),
            (b"Connection: close", body + b" ", False),
            (f"Content-Length: {len(body)}".encode(), body, True),
            (f"Content-Length: {len(body) + 1}".encode(), body, False),
            (b"Content-Length: invalid", body, False),
            (b"Transfer-Encoding: chunked", chunk + b"0\r\n\r\n", True),
            (b"Transfer-Encoding: chunked", chunk, False),
        ):
            with self.subTest(framing=framing, size=len(payload)):
                client, server = socketpair()
                with client, server, HTTPResponse(client) as response, patch.object(launch, "BODY_LIMIT", len(body)):
                    server.sendall(b"HTTP/1.1 400 Bad Request\r\n" + framing + b"\r\n\r\n" + payload)
                    server.shutdown(SHUT_WR)
                    response.begin()
                    raw, finished = launch._read_model_error(response)
                    self.assertEqual(finished, complete)
                    error = launch.ModelResponseError(400, raw, source="local_provider_http", complete=finished)
                    self.assertEqual(error.signature_evidence is not None, complete)

    def test_complete_oauth_file_is_atomic_rotatable_and_idempotent(self):
        """完整凭据同版替换，原快照重复发放复用文件。@return 无。"""
        with TemporaryDirectory() as folder:
            config = Path(folder)
            path = config / ".credentials.json"
            initial = {"access_token": "synthetic-a1", "refresh_token": "synthetic-r1",
                       "expires_at": time.time_ns() // 1_000_000 + 60_000,
                       "subscription_type": "gateway-tier", "rate_limit_tier": "recorded-tier",
                       "profile": {"scopes": ["user:profile", "user:inference"], "subscriptionType": "max",
                                   "futureProfileField": {"label": "fixture"}}}
            self.assertTrue(launch.publish_oauth_file(config, initial))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            inode = path.stat().st_ino
            self.assertFalse(launch.publish_oauth_file(config, initial))
            self.assertEqual(path.stat().st_ino, inode)
            self.assertTrue(launch.publish_oauth_file(config, {
                **initial, "access_token": "synthetic-a2", "refresh_token": "synthetic-r2",
            }))
            oauth = json.loads(path.read_bytes())["claudeAiOauth"]
            self.assertEqual((oauth["accessToken"], oauth["refreshToken"], oauth["expiresAt"]),
                             ("synthetic-a2", "synthetic-r2", initial["expires_at"]))
            self.assertEqual((oauth["subscriptionType"], oauth["rateLimitTier"]), ("max", "recorded-tier"))
            self.assertEqual(oauth["scopes"], ["user:profile", "user:inference"])
            self.assertEqual(oauth["futureProfileField"], {"label": "fixture"})
            self.assertNotEqual(path.stat().st_ino, inode)
            with self.assertRaisesRegex(ValueError, "已过期"):
                launch.publish_oauth_file(config, {**initial, "expires_at": 1})
            self.assertEqual(json.loads(path.read_bytes())["claudeAiOauth"], oauth)
            staged = config / (".credentials.json." + "a" * 32)
            staged.write_text("synthetic fixture")
            retained = config / ".claude.json"
            retained.write_text("{}")
            launch.clear_oauth_file(config)
            self.assertEqual(set(config.iterdir()), {retained})

@skipUnless(os.geteuid() == 0, "需要与生产配置发布相同的文件所有者")
class LocalProviderTests(TestCase):
    """只允许当前账号只读配置中显式登记的本机开发服务。"""

    def setUp(self):
        """准备临时控制端配置。@return 无。"""
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "provider.json"
        self.enterContext(patch.object(launch, "STORAGE", Path(temp.name) / "native"))
        self.enterContext(patch.object(launch, "LOCAL_PROVIDER", self.path))
        self.enterContext(patch.dict(os.environ, {"V3_TUI_LOCAL_PROVIDER_CONFIG": str(self.path)}))

    def write(self, url):
        """写入合成地址。@param url 受测配置值。@return 无。"""
        self.path.write_text(json.dumps({"base_url": url, "local_bearer": "test-local-user"}))
        self.path.chmod(0o640)

    def test_numeric_loopback_only(self):
        """显式 IPv4 和 IPv6 回环可用，公网、命名地址、子路径与内嵌认证均拒绝。@return 无。"""
        for address in ("http://127.0.0.1:8900", "http://[::1]:8900/"):
            self.write(address)
            url, _, _, port = launch._loopback_provider()
            self.assertEqual((url, port), (address.rstrip("/"), 8900))
        for address in ("http://127.0.0.1", "http://example.test:8900", "https://127.0.0.1:8900",
                        "http://192.0.2.1:8900", "http://user@127.0.0.1:8900", "http://127.0.0.1:8900/x"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                self.write(address)
                launch._loopback_provider()

    def test_configuration_requires_explicit_opt_in_and_private_nonlinked_file(self):
        """无授权、宽权限及指向其他文件的链接不提供就绪。@return 无。"""
        self.write("http://127.0.0.1:8900")
        with patch.dict(os.environ, {"V3_TUI_LOCAL_PROVIDER_CONFIG": ""}):
            self.assertFalse(launch.account_ready())
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):
            launch._loopback_provider()
        self.path.chmod(0o640)
        copy = self.path.with_name("other")
        os.link(self.path, copy)
        with self.assertRaises(ValueError):
            launch._loopback_provider()
        self.path.unlink()
        self.path.symlink_to(copy)
        with self.assertRaises(OSError):
            launch._loopback_provider()

    def test_model_submission_preserves_body_headers_and_arrival_order(self):
        """以真实 HTTP 核对原始字节、功能声明和上游暂停时的流交付。@return 无。"""
        calls, release, capture = [], Event(), []

        class Provider(BaseHTTPRequestHandler):
            """本机可暂停的独立模型。"""

            def do_POST(self):
                """记录请求后先发一个事件，等消费者读到再结束。@return 无。"""
                calls.append((self.path, self.rfile.read(int(self.headers["Content-Length"])), self.headers))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b"data: first\n\n")
                self.wfile.flush()
                release.wait(3)
                self.wfile.write(b"data: last\n\n")

            def log_message(self, *args):
                """省略测试 HTTP 访问日志。@return 无。"""

        with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
            self.write(f"http://127.0.0.1:{server.server_port}")
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            thread.start()
            body = '{"model":"local", "system":[{"type":"text","text":"真实字节 🌸"}]}'.encode()
            try:
                with launch.local_model_response(body, headers={"anthropic-beta": "feature-a,feature-b"}, capture=capture) as response:
                    self.assertEqual(response.readline(), b"data: first\n")
                    release.set()
                    self.assertEqual(response.read(), b"\ndata: last\n\n")
                for header in ("Authorization", "x-api-key", "Host", "Proxy-Authorization"):
                    with self.assertRaises(ValueError):
                        with launch.local_model_response(body, headers={header: "client"}):
                            pass
            finally:
                release.set()
                server.shutdown()
                thread.join()
        self.assertEqual(len(calls), 1)
        path, sent, headers = calls[0]
        self.assertEqual((path, sent), ("/v1/messages", body))
        self.assertEqual(capture, [(list(headers.raw_items()), sent)])
        self.assertEqual(headers["Authorization"], "Bearer test-local-user")
        self.assertEqual(headers["anthropic-beta"], "feature-a,feature-b")
        self.assertEqual(headers["anthropic-version"], "2023-06-01")

    def test_provider_http_errors_and_owner_scoped_wait(self):
        """真实回环 401/403 一次交付，429 的等待期跨调用保留，过期后恢复。@return 无。"""
        calls = []
        now = 1_800_000_000
        clock = self.enterContext(patch.object(launch.time, "time_ns", return_value=now * 10**9))

        class Provider(BaseHTTPRequestHandler):
            """按测试顺序给出明确的 HTTP 状态与响应头。"""

            def do_POST(self):
                """记录每次实际投递。@return 无。"""
                status = [401, 403, 429, 200][len(calls)]
                calls.append(status)
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(status)
                self.send_header("Retry-After", formatdate(now + 65, usegmt=True))
                self.end_headers()
                self.wfile.write(b'{"error":{"type":"api_error","message":"provider","secret":"private"}}')

            def log_message(self, *args):
                """省略测试访问日志。@return 无。"""

        with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
            self.write(f"http://127.0.0.1:{server.server_port}")
            worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            worker.start()
            try:
                for status in (401, 403, 429):
                    with self.assertRaises(launch.ModelResponseError) as caught, launch.local_model_response(b"{}"):
                        self.fail("错误状态应在源端认定")
                    error = caught.exception
                    self.assertEqual((error.source, error.status), ("local_provider_http", status))
                    self.assertEqual(error.retry_after, 65 if status == 429 else None)
                    self.assertNotIn(b"private", error.body)
                clock.return_value += 1_500_000_000
                with self.assertRaises(launch.ModelResponseError) as blocked:
                    launch.check_provider_backoff()
                self.assertEqual((blocked.exception.source, blocked.exception.retry_after), ("local_provider_backoff", 64))
                with self.assertRaises(launch.ModelResponseError), launch.local_model_response(b"{}"):
                    self.fail("等待期内不能投递")
                self.assertEqual(calls, [401, 403, 429])
                url, _, host, port = launch._loopback_provider()
                self.assertEqual(launch._provider_wait((url, "other-local-owner", host, port)), 0)
                self.assertEqual(launch._provider_wait(launch._loopback_provider(), seconds=2), 64)
                clock.return_value = (now + 65) * 10**9
                with launch.local_model_response(b"{}") as response:
                    self.assertEqual(response.status, 200)
                self.assertEqual(calls, [401, 403, 429, 200])
            finally:
                server.shutdown()
                worker.join()

    def test_retry_after_bounds_and_malformed_values(self):
        """重复、过期、零、超大数和不完整值不能截短已经存在的等待期。@return 无。"""
        with patch.object(launch.time, "time_ns", return_value=1_800_000_000 * 10**9):
            for values, expected in [
                ([], None), (["1", "5"], None), (["-1"], None), (["+3"], None),
                (["1, 2"], None), (["1.5"], None), (["七"], None),
                (["0"], 0), (["00002"], 2), (["9" * 6000], 2**64 - 1),
                ([formatdate(1_700_000_000, usegmt=True)], 0),
            ]:
                with self.subTest(values=str(values)[:30]):
                    self.assertEqual(launch._retry_seconds(values), expected)

    def test_new_process_observes_saved_provider_deadline(self):
        """新的 sender 进程读取同账号卷中的退避，无需重新投递模型。@return 无。"""
        self.write("http://127.0.0.1:8900")
        self.assertEqual(launch._provider_wait(launch._loopback_provider(), seconds=120), 120)
        account_dir = Path(launch.__file__).resolve().parent
        check = """from pathlib import Path
import sys
sys.path[:0] = sys.argv[1:3]
import tui_sender_launch as launch
launch.STORAGE, launch.LOCAL_PROVIDER = map(Path, sys.argv[3:])
try:
    launch.check_provider_backoff()
except launch.ModelResponseError as error:
    print(error.source, error.retry_after)
"""
        result = run([sys.executable, "-I", "-c", check, str(account_dir),
                      str(account_dir.parents[1] / "services/orchestrator"), str(launch.STORAGE), str(self.path)],
                     capture_output=True, check=True, text=True, timeout=5)
        source, seconds = result.stdout.split()
        self.assertEqual(source, "local_provider_backoff")
        self.assertTrue(0 < int(seconds) <= 120)
