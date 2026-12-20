"""使用临时私有文件和原生驱动替身验证 AGY 管理操作，不提交模型请求。"""
import ast
import copy
import hashlib
import inspect
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from socketserver import StreamRequestHandler, ThreadingTCPServer
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from requests.exceptions import ReadTimeout

from agy_auth import (AgyAuthManager, AgyEligibilityError, AgyOperationBusy, CANDIDATE_161_BINARY,
    CANDIDATE_161_LABEL, CANDIDATE_161_SHA256, CANDIDATE_161_VERSION, CANDIDATE_BINARY, CANDIDATE_BYTES,
    CANDIDATE_LABEL, CANDIDATE_SHA256, CANDIDATE_VERSION, EXCHANGE_INVALID_GRANT_ERROR,
    EXCHANGE_MULTI_PLAN_ERROR, EXCHANGE_NO_PLAN_ERROR, LEGACY_SOURCE_SHA256, SAFE_ERROR_MESSAGES,
    TOKEN_PATH, UNIFIED_SESSION_MARKER, UNIFIED_TOKEN_PATH, authorization_url, extract_validation_url,
    native_document, safe_error_summary, sanitize_validation_url, stage_native_candidate)
from agy_runtime.models import decode_cli_usage_quota, decode_quota
from runtime_files import atomic_json


def document(refresh='synthetic-rt1'):
    """生成合成有效凭据。@param refresh 合成RT。@return 原生结构。"""
    return {'auth_method': 'consumer', 'token': {'access_token': 'synthetic-at1',
        'refresh_token': refresh, 'expiry': '2099-01-01T00:00:00Z'}}


class AgyAuthTests(unittest.TestCase):
    """覆盖授权归属、私有文件、唯一刷新及恢复。"""

    def setUp(self):
        """建立每例独立目录。@return 无。"""
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.data = Path(self.temporary.name)
        self.client = Mock()
        self.manager = AgyAuthManager(self.client, self.data, self.data, 'synthetic-image', 'bridge')
        self.manager._stop = Mock()
        self.manager.verify = Mock(return_value={'email_address': 'synthetic@example.test', 'capabilities': {}})

    def token_file(self, folder, value, *, unified=False):
        """模拟原生用户的原子保存。@param folder 操作目录。@param value 原生对象。@param unified 是否写入 Unified 槽位。@return 无。"""
        path = folder / 'home' / (UNIFIED_TOKEN_PATH if unified else TOKEN_PATH)
        atomic_json(path, value)
        os.chown(path, 1001, 1001)

    def test_management_verify_reads_quota_on_native_loopback(self):
        """目录独立限内存读取，保留已验证身份及额度，区分已知零和缺失。@return 无。"""
        driver = Mock()
        model_driver = Mock()
        model_driver.logs.return_value = b'gemini-synthetic\nclaude-without-verified-enum'
        rpc_results = [
            SimpleNamespace(exit_code=0, output=json.dumps({'GetUserStatus': {'userStatus': {
                'email': 'synthetic@example.test', 'planStatus': {'planInfo': {'planName': 'Pro'}}}}})),
            SimpleNamespace(exit_code=0, output=json.dumps({
                'GetAvailableModels': {'response': json.dumps({'models': {
                    'gemini-synthetic': {'model': 36, 'quotaInfo': {'remainingFraction': 0.25}}}})},
                'RetrieveUserQuotaSummary': {'response': {'groups': [{'displayName': 'Gemini', 'buckets': [
                    {'bucketId': 'synthetic-5h', 'window': '5h', 'remainingFraction': 0,
                        'resetTime': '2030-01-01T00:00:00Z'},
                    {'bucketId': 'synthetic-week', 'window': 'weekly'},
                ]}]}}
            })),
        ]

        folders = []

        def launch(folder, state, *, interactive, document, native_args=None):
            """模拟先读状态再启动目录探测。@param folder 当前私有目录。@return 驱动替身。"""
            self.assertEqual('socks5h://synthetic.test:1080', state['proxy_url'])
            self.assertNotIn('refresh_token', document['token'])
            if native_args is not None:
                self.assertEqual(['models'], native_args)
                self.manager._stop.assert_called_once()
                self.assertFalse(folders[-1].exists())
                self.assertNotEqual(folders[-1], folder)
                return model_driver
            folders.append(folder)
            logs = folder / 'home/.gemini/antigravity-cli/log'
            logs.mkdir(parents=True)
            (logs / 'synthetic.log').write_text('Language server listening on random port at 12345 for HTTP')
            return driver

        with patch.object(self.manager, '_launch', side_effect=launch), patch.object(
                self.manager, 'verify', wraps=AgyAuthManager.verify.__get__(self.manager)):
            for outcome in ({'StatusCode': 0}, {'StatusCode': 137}, ReadTimeout()):
                with self.subTest(outcome=outcome):
                    self.manager._stop.reset_mock()
                    driver.exec_run.side_effect = rpc_results
                    model_driver.wait.side_effect = [outcome]
                    result = self.manager.handle('verify', {'document': document(),
                        'proxy_url': 'socks5h://synthetic.test:1080'})
                    self.assertEqual('synthetic@example.test', result['email_address'])
                    self.assertEqual(['12345', '{"forceRefresh":true}', 'GetAvailableModels',
                        'RetrieveUserQuotaSummary'], driver.exec_run.call_args.args[0][-4:])
                    success = outcome == {'StatusCode': 0}
                    capabilities = result['capabilities']
                    self.assertEqual({'gemini-synthetic': 36} if success else {}, capabilities['model_mappings'])
                    self.assertEqual('observed' if success else 'unavailable', capabilities['model_mapping_status'])
                    snapshot = result['platform_quota']
                    self.assertEqual(('ok', 'Pro'), (snapshot['status'], snapshot['plan']))
                    self.assertEqual(0.25, snapshot['models']['items'][0]['remaining_fraction'])
                    windows = snapshot['groups']['items'][0]['windows']
                    self.assertEqual(0, windows[0]['remaining_fraction'])
                    self.assertIsNone(windows[1]['remaining_fraction'])
                    self.assertEqual(2, self.manager._stop.call_count)

    def test_identity_only_verification_uses_at_without_model_catalog(self):
        """续期收尾只核验来源身份，避免再等待目录。@return 无。"""
        driver = Mock()
        driver.exec_run.return_value = SimpleNamespace(exit_code=0, output=json.dumps({
            'GetUserStatus': {'userStatus': {'email': 'synthetic@example.test'}}}))

        def launch(folder, state, *, interactive, document):
            self.assertNotIn('refresh_token', document['token'])
            logs = folder / 'home/.gemini/antigravity-cli/log'
            logs.mkdir(parents=True)
            (logs / 'synthetic.log').write_text('Language server listening on random port at 12345 for HTTP')
            return driver

        with patch.object(self.manager, '_launch', side_effect=launch):
            result = AgyAuthManager.verify(self.manager, document(), '', identity_only=True)
        self.assertEqual(result, {'email_address': 'synthetic@example.test'})
        driver.exec_run.assert_called_once()
        self.assertEqual(driver.exec_run.call_args.args[0][-1], 'GetUserStatus')

    def test_pkce_url_rejects_origin_callback_duplicates_and_fragment(self):
        """只接纳固定 Google PKCE 合同。@return 无。"""
        query = dict(client_id='synthetic', response_type='code', redirect_uri='https://antigravity.google/oauth-callback',
            scope='synthetic', code_challenge='A'*43, code_challenge_method='S256', state='synthetic')
        url = 'https://accounts.google.com/o/oauth2/v2/auth?' + urlencode(query)
        self.assertEqual(authorization_url('\x1b]8;;'+url+'\x07授权\x1b]8;;\x07'), url)
        for invalid in [url+'&state=other', url+'#fragment', url.replace('accounts.google.com', 'accounts.google.com.evil.test'),
                url.replace('S256', 'plain'), url.replace('antigravity.google', 'evil.test')]:
            self.assertIsNone(authorization_url(invalid))

    def test_native_document_requires_timezone_and_retains_copy(self):
        """有效期严格解析且独立复制。@return 无。"""
        value = document()
        duplicate = native_document(value)
        duplicate['token']['refresh_token'] = 'synthetic-new'
        self.assertEqual(value['token']['refresh_token'], 'synthetic-rt1')
        for expiry in ['2099-01-01T00:00:00', None, 1, 'invalid']:
            value['token']['expiry'] = expiry
            with self.assertRaises(ValueError):
                native_document(value)

    def test_private_read_rejects_shared_link_and_wrong_owner(self):
        """私有材料只接受正确所有者的普通文件。@return 无。"""
        path = self.manager.root / 'result.json'
        atomic_json(path, document())
        path.chmod(0o644)
        with self.assertRaises(ValueError): self.manager._read(path)
        path.chmod(0o600)
        link = self.manager.root / 'link.json'
        link.symlink_to(path)
        with self.assertRaises(OSError): self.manager._read(link)
        os.chown(path, 1001, 1001)
        with self.assertRaises(ValueError): self.manager._read(path)

    def test_file_lock_excludes_another_process_and_releases(self):
        """原生刷新跨进程互斥。@return 无。"""
        code = 'import fcntl,sys; f=open(sys.argv[1],"r+"); fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)'
        with self.manager._locked('account-1'):
            result = subprocess.run([sys.executable, '-c', code, str(self.manager.root/'account-1.lock')], capture_output=True)
            self.assertNotEqual(result.returncode, 0)
        result = subprocess.run([sys.executable, '-c', code, str(self.manager.root/'account-1.lock')], capture_output=True)
        self.assertEqual(result.returncode, 0)
        (self.manager.root/'account-1.lock').chmod(0o644)
        with self.assertRaises(ValueError):
            with self.manager._locked('account-1'): pass

    def test_refresh_is_once_and_recover_preserves_rotated_material(self):
        """响应丢失只读取同操作回执；未知确认保留新RT。@return 无。"""
        identity = 'a'*32
        updated = document('synthetic-rt2')
        updated['token']['access_token'] = 'synthetic-at2'
        def launch(folder, state, **kwargs):
            self.assertEqual(kwargs['native_args'], ['models'])
            self.assertEqual(kwargs['document']['token']['expiry'], '1970-01-01T00:00:00Z')
            self.token_file(folder, updated)
            return SimpleNamespace(wait=lambda timeout: {'StatusCode': 0})
        self.manager._launch = Mock(side_effect=launch)
        first = self.manager.refresh(identity, 1, 1, document(), '')
        self.assertEqual(self.manager.refresh(identity, 1, 1, document(), ''), first)
        self.assertEqual(self.manager._launch.call_count, 1)
        folder = self.manager._folder(identity)
        state = self.manager._read(folder/'state.json')
        state['phase'] = 'reconcile'
        atomic_json(folder/'state.json', state)
        (folder/'result.json').unlink()
        self.assertEqual(self.manager.recover(identity, 1, 1)['document']['token']['refresh_token'], 'synthetic-rt2')
        for account, generation in [(2, 1), (1, 2)]:
            with self.assertRaises(ValueError): self.manager.recover(identity, account, generation)
        self.assertEqual(self.manager._launch.call_count, 1)

    def test_recover_status_reports_the_existing_writer_without_retiring(self):
        """原生账号文件锁仍由刷新持有时只返回原操作范围。@return 无。"""
        scope = {'operation_id': 'd'*32, 'account_id': 1, 'generation': 3}
        with self.manager._locked('account-1'):
            self.assertEqual({**scope, 'recovery_status': 'in_flight'},
                self.manager.handle('recover-status', scope))
            with self.assertRaises(ValueError):
                self.manager.handle('recover', scope)
            self.assertFalse(self.manager._folder(scope['operation_id']).exists())
        result = self.manager.handle('recover-status', scope)
        self.assertEqual('not_started', result['phase'])

    def test_refresh_wait_timeout_completes_with_saved_token(self):
        """等待超时后核验已落盘的新 AT，省略 RT 时保留原值。@return 无。"""
        identity = 'b'*32
        updated = document()
        del updated['token']['refresh_token']
        updated['token']['access_token'] = 'synthetic-at2'
        def launch(folder, state, **kwargs):
            self.token_file(folder, updated)
            return SimpleNamespace(wait=Mock(side_effect=ReadTimeout))

        def verify(candidate, proxy_url, *, identity_only, account_id=None):
            self.manager._stop.assert_called_once()
            self.assertEqual(candidate['token']['access_token'], 'synthetic-at2')
            self.assertTrue(identity_only)
            self.assertEqual(1, account_id)
            return {'email_address': 'synthetic@example.test'}

        self.manager.verify.side_effect = verify
        self.manager._launch = Mock(side_effect=launch)
        result = self.manager.refresh(identity, 1, 1, document(), '')
        self.assertEqual(result['document']['token']['refresh_token'], 'synthetic-rt1')
        self.assertNotIn('capabilities', result)
        self.assertEqual(self.manager.refresh(identity, 1, 1, document(), ''), result)
        self.assertEqual(self.manager.recover(identity, 1, 1), result)
        self.manager._launch.assert_called_once()
        self.manager.verify.assert_called_once()

    def test_refresh_nonzero_native_exit_recovers_rotated_rt(self):
        """原生命令异常退出后，保留同操作已经保存的新 RT。@return 无。"""
        updated = document('synthetic-rt2')
        updated['token']['access_token'] = 'synthetic-at2'

        def launch(folder, state, **kwargs):
            self.token_file(folder, updated)
            return SimpleNamespace(wait=lambda timeout: {'StatusCode': 1})

        self.manager._launch = Mock(side_effect=launch)
        result = self.manager.refresh('b'*32, 1, 1, document(), '')
        self.assertEqual(result['document'], updated)
        self.manager.verify.assert_called_once_with(updated, '', identity_only=True, account_id=1)

    def test_refresh_without_valid_output_stays_in_reconcile(self):
        """临时副本仍处于强制到期状态时保留原操作。@return 无。"""
        identity = 'b'*32

        def launch(folder, state, **kwargs):
            self.token_file(folder, kwargs['document'])
            return SimpleNamespace(wait=Mock(side_effect=ReadTimeout))

        self.manager._launch = Mock(side_effect=launch)
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, '待对账'):
                self.manager.refresh(identity, 1, 1, document(), '')
        self.assertEqual(self.manager._read(self.manager._folder(identity) / 'state.json')['phase'], 'reconcile')
        self.manager.verify.assert_not_called()
        self.manager._launch.assert_called_once()

    def test_refresh_rechecks_identity_in_same_operation_without_replaying_rt(self):
        """首个身份回执为空时复用落盘结果，后台同时对账只观察到在途操作。@return 无。"""
        scope = {'operation_id': 'e'*32, 'account_id': 27, 'generation': 136}
        proxy = 'socks5h://synthetic.test:1080'
        updated = document('synthetic-rt2')
        updated['token']['access_token'] = 'synthetic-at2'
        observations = []
        driver = Mock()
        driver.exec_run.side_effect = [
            SimpleNamespace(exit_code=0, output=b'{"GetUserStatus":null}'),
            SimpleNamespace(exit_code=0, output=b'{"GetUserStatus":{"userStatus":{"email":"synthetic@example.test"}}}'),
        ]

        def launch(folder, state, **kwargs):
            """仅允许刷新容器读取 RT。@param folder,state,kwargs 合成容器参数。@return 进程替身。"""
            self.assertEqual(state['proxy_url'], proxy)
            observations.append(state['kind'])
            if state['kind'] == 'refresh':
                self.token_file(folder, updated)
                return SimpleNamespace(wait=lambda timeout: {'StatusCode': 0})
            self.assertEqual(self.manager.handle('recover-status', scope), {**scope, 'recovery_status': 'in_flight'})
            self.assertEqual(kwargs['document']['token']['access_token'], 'synthetic-at2')
            self.assertNotIn('refresh_token', kwargs['document']['token'])
            logs = folder / 'home/.gemini/antigravity-cli/log'
            logs.mkdir(parents=True)
            (logs / 'cli.log').write_text('Language server listening on random port at 12345 for HTTP')
            return driver

        with patch.object(self.manager, '_launch', side_effect=launch), patch.object(
                self.manager, 'verify', wraps=AgyAuthManager.verify.__get__(self.manager)):
            payload = {**scope, 'document': document(), 'proxy_url': proxy}
            result = self.manager.handle('refresh', payload)
            self.assertEqual(self.manager.handle('refresh', payload), result)
            self.assertEqual(self.manager.handle('recover-status', scope), result)
        self.assertEqual(observations, ['refresh', 'verification', 'verification'])
        self.assertEqual(result, {**scope, 'document': updated, 'proxy_url': proxy,
            'email_address': 'synthetic@example.test', 'first_failure': 'identity_check'})

    def test_refresh_without_verified_identity_keeps_saved_credential_for_recovery(self):
        """身份核验失败时保留同操作的新凭据，供后续对账。@return 无。"""
        identity = 'b'*32
        updated = document('synthetic-rt2')
        updated['token']['access_token'] = 'synthetic-at2'

        def launch(folder, state, **kwargs):
            self.token_file(folder, updated)
            return SimpleNamespace(wait=Mock(side_effect=ReadTimeout))

        self.manager._launch = Mock(side_effect=launch)
        self.manager.verify.side_effect = ValueError('synthetic-unverified-identity')
        with self.assertRaisesRegex(ValueError, '待对账'):
            self.manager.refresh(identity, 1, 1, document(), '')
        folder = self.manager._folder(identity)
        self.assertEqual(self.manager._read(folder / 'state.json')['phase'], 'reconcile')
        self.assertFalse((folder / 'result.json').exists())
        self.manager.verify.side_effect = None
        self.assertEqual(self.manager.recover(identity, 1, 1)['document'], updated)
        self.manager._launch.assert_called_once()

    def test_refresh_recovers_after_manager_restart_with_first_failure_and_identity_only(self):
        """两次核验失败后沿原落盘材料恢复，重启保留首因且仅消费一次 RT。@return 无。"""
        identity = 'c'*32
        updated = document('synthetic-rt2')
        updated['token']['access_token'] = 'synthetic-at2'

        def launch(folder, state, **kwargs):
            self.token_file(folder, updated)
            return SimpleNamespace(wait=lambda timeout: {'StatusCode': 0})

        self.manager._launch = Mock(side_effect=launch)
        self.manager.verify.side_effect = ValueError('synthetic-identity-rpc-unavailable')
        with self.assertRaisesRegex(ValueError, '待对账'):
            self.manager.refresh(identity, 1, 1, document(), '')
        restarted = AgyAuthManager(self.client, self.data, self.data, 'synthetic-image', 'bridge')
        restarted._launch = Mock(side_effect=AssertionError('旧 RT 不应重放'))
        restarted.verify = Mock(side_effect=[OSError('synthetic-private'), {'email_address': 'synthetic@example.test'}])
        pending = restarted.recover(identity, 1, 1, report_status=True)
        self.assertEqual(('retrying', 'identity_check'), (pending['recovery_status'], pending['first_failure']))
        self.assertNotIn('synthetic-private', json.dumps(pending))
        final = restarted.recover(identity, 1, 1, report_status=True)
        self.assertEqual((updated, 'identity_check'), (final['document'], final['first_failure']))
        self.assertEqual(final, restarted.recover(identity, 1, 1, report_status=True))
        self.assertTrue(all(call.kwargs == {'identity_only': True, 'account_id': 1} for call in restarted.verify.call_args_list))
        self.manager._launch.assert_called_once()
        restarted._launch.assert_not_called()

    def test_invalid_grant_and_expired_material_remain_scoped(self):
        """有明确 OAuth 拒绝的原操作单独分类，未知到期材料保留人工核对。@return 无。"""
        for number, output, expected in [(1, b'{"error":"invalid_grant","secret":"synthetic"}', 'reauthorization_required'),
                                         (2, b'temporarily unavailable', 'needs_check')]:
            identity = str(number)*32

            def launch(folder, state, **kwargs):
                self.token_file(folder, kwargs['document'])
                return SimpleNamespace(wait=lambda timeout: {'StatusCode': 1}, logs=lambda **_: output)

            self.manager._launch = Mock(side_effect=launch)
            with self.assertRaisesRegex(ValueError, '待对账'):
                self.manager.refresh(identity, number, 1, document(), '')
            result = self.manager.recover(identity, number, 1, report_status=True)
            self.assertEqual(expected, result['recovery_status'])
            self.assertNotIn('synthetic', json.dumps(result))
            self.manager._launch.assert_called_once()
        self.manager.verify.assert_not_called()

    def test_refresh_proxy_only_retries_tunnel_before_release(self):
        """实际执行容器入口，检查握手重试、透传及交付后的断线保护。@return 无。"""
        self.client.images.get.return_value = SimpleNamespace(labels={
            'vibebench.agy-auth-source-sha256': CANDIDATE_SHA256, CANDIDATE_LABEL: 'agy_tui'})
        calls, deliveries = [], []

        class Proxy(StreamRequestHandler):
            """仅模拟 HTTP 代理在建立隧道前后的结果。"""

            def handle(self):
                """记录请求行、合成鉴权和隧道内的模拟载荷。@return 无。"""
                line = self.rfile.readline()
                headers = []
                while (header := self.rfile.readline()) not in (b'\r\n', b''):
                    headers.append(header)
                calls.append((line, headers))
                status = responses.pop(0)
                if status != 200:
                    self.wfile.write(f'HTTP/1.1 {status} Unavailable\r\nContent-Length: 0\r\n\r\n'.encode())
                    return
                self.wfile.write(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                deliveries.append(self.rfile.readline())
                if not interrupt:
                    self.wfile.write(b'completed\n')

        # 合成客户端只连本机代理；以一行占位字节代替隧道内的 TLS 流量。
        client = r"""
import os
from socket import create_connection
from urllib.parse import urlsplit
proxy = urlsplit(os.environ['HTTPS_PROXY'])
with create_connection((proxy.hostname, proxy.port), timeout=5) as conn:
    conn.sendall(b'CONNECT oauth2.googleapis.com:443 HTTP/1.1\r\nProxy-Authorization: Basic fixture\r\n\r\n')
    f = conn.makefile('rb')
    if not f.readline().startswith(b'HTTP/1.1 200 '):
        raise SystemExit(1)
    while f.readline() not in (b'\r\n', b''):
        pass
    conn.sendall(b'fixture\n')
    if f.readline() != b'completed\n':
        raise SystemExit(os.EX_TEMPFAIL)
"""
        with ThreadingTCPServer(('127.0.0.1', 0), Proxy) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                for index, (statuses, interrupt, expected, sent) in enumerate((
                        ([200], False, 0, 1), ([503, 200], False, 0, 1),
                        ([503, 503], False, os.EX_TEMPFAIL, 0), ([407], False, 1, 0),
                        ([200], True, 1, 1))):
                    with self.subTest(statuses=statuses, interrupt=interrupt):
                        calls.clear()
                        deliveries.clear()
                        responses = list(statuses)
                        identity = f'{index:032x}'
                        folder = self.manager._folder(identity)
                        folder.mkdir(mode=0o700)
                        state = {'kind': 'refresh', 'operation_id': identity,
                            'proxy_url': f'http://127.0.0.1:{server.server_address[1]}'}
                        self.manager._launch(folder, state, interactive=False, document=document(), native_args=['models'])
                        args = self.client.containers.run.call_args.kwargs
                        command = args['entrypoint'][:-2]
                        with open(sys.executable, 'rb') as binary:
                            command += [sys.executable, hashlib.file_digest(binary, 'sha256').hexdigest(), '-c', client]
                        proc = subprocess.run(command, env={**os.environ, **args['environment']},
                            timeout=12, capture_output=True)
                        self.assertEqual(expected, proc.returncode, proc.stderr)
                        self.assertEqual(calls, [(b'CONNECT oauth2.googleapis.com:443 HTTP/1.1\r\n',
                            [b'Proxy-Authorization: Basic fixture\r\n'])] * len(statuses))
                        self.assertEqual(deliveries, [b'fixture\n'] * sent)
            finally:
                server.shutdown()

    def test_refresh_proxy_failure_releases_only_unchanged_unsent_operation(self):
        """建连前失败只结束原操作，未确认、明确撤销和已落盘轮换分别沿原流程处理。@return 无。"""
        proxy = 'http://example.invalid:8080'
        for number, choice, expected in (
                (1, 'unsent', 'retired'), (2, 'direct', 'needs_check'), (3, 'denied', 'reauthorization_required'),
                (4, 'changed', 'needs_check'), (5, 'saved', 'completed'), (6, 'unknown', 'needs_check'),
                (7, 'native_denied', 'reauthorization_required'), (8, 'other_log', 'needs_check')):
            with self.subTest(choice=choice):
                operation = str(number) * 32

                def launch(folder, state, **kwargs):
                    """模拟原生容器退出时的私有凭据和受控状态。@return 合成容器。"""
                    token = copy.deepcopy(kwargs['document'])
                    if choice == 'changed':
                        token['token']['refresh_token'] = 'synthetic-rotated'
                    if choice == 'saved':
                        token = document('synthetic-rotated')
                    self.token_file(folder, token)
                    if choice in ('native_denied', 'other_log'):
                        logs = folder / 'home' / TOKEN_PATH.parent / 'log'
                        logs.mkdir()
                        source = 'browser' if choice == 'native_denied' else 'unrelated'
                        (logs / 'cli-current.log').write_text(
                            f'W1216 17:04:50.143143 55 {source}.go:258] token refresh failed: oauth2: "invalid_grant"\n')
                    code = 1 if choice in ('unknown', 'native_denied', 'other_log') else os.EX_TEMPFAIL
                    return SimpleNamespace(wait=lambda timeout: {'StatusCode': code},
                        logs=lambda **_: b'{"error":"invalid_grant"}' if choice == 'denied' else b'Service Unavailable')

                self.manager._launch = Mock(side_effect=launch)
                original = document()
                target = '' if choice == 'direct' else proxy
                if expected == 'completed':
                    result = self.manager.refresh(operation, number, 1, original, target)
                    self.assertEqual(result['document'], document('synthetic-rotated'))
                else:
                    with self.assertRaisesRegex(ValueError, '待对账'):
                        self.manager.refresh(operation, number, 1, original, target)
                    result = self.manager.recover(operation, number, 1, report_status=True)
                    if expected == 'retired':
                        self.assertEqual(result, {'retired': True, 'phase': 'retired', 'operation_id': operation,
                            'account_id': number, 'generation': 1})
                        restarted = AgyAuthManager(self.client, self.data, self.data, 'synthetic-image', 'bridge')
                        self.assertEqual(restarted.recover(operation, number, 1, report_status=True), result)
                        with self.assertRaisesRegex(ValueError, '归属不符'):
                            restarted.recover(operation, number, 2, report_status=True)
                        with self.assertRaises(ValueError):
                            self.manager.refresh(operation, number, 1, original, target)
                    else:
                        self.assertEqual(expected, result['recovery_status'])
                self.manager._launch.assert_called_once()

    def test_reserved_authorization_does_not_restart_or_revive_retired_id(self):
        """预占会话首开、重试与终止使用同一身份。@return 无。"""
        identity = 'c'*32
        self.manager._launch = Mock(return_value=SimpleNamespace(logs=lambda **_: b'synthetic'))
        with patch('agy_auth.authorization_url', return_value='https://accounts.google.com/synthetic'):
            first = self.manager.start('', 1, 1, identity)
            self.assertEqual(identity, first['session_id'])
            self.assertEqual(first, self.manager.start('', 1, 1, identity))
            with self.assertRaises(ValueError):
                self.manager.start('', 2, 1, identity)
            self.assertEqual('authorizing', self.manager.recover(identity, 1, 1, report_status=True)['recovery_status'])
            self.manager.retire(identity, 1, 1)
            with self.assertRaises(ValueError):
                self.manager.start('', 1, 1, identity)
        self.manager._launch.assert_called_once()

    def test_refresh_without_writer_shutdown_stays_in_reconcile(self):
        """原容器收口失败时不得核验或发布其凭据。@return 无。"""
        identity = 'b'*32

        def launch(folder, state, **kwargs):
            self.token_file(folder, document('synthetic-rt2'))
            return SimpleNamespace(wait=lambda timeout: {'StatusCode': 0})

        self.manager._launch = Mock(side_effect=launch)
        self.manager._stop.side_effect = ValueError('synthetic-stop-unconfirmed')
        with self.assertRaises(ValueError):
            self.manager.refresh(identity, 1, 1, document(), '')
        self.assertEqual(self.manager._read(self.manager._folder(identity) / 'state.json')['phase'], 'reconcile')
        self.manager.verify.assert_not_called()
        self.assertFalse((self.manager._folder(identity) / 'result.json').exists())

    def test_code_submission_is_once_and_wrong_replay_is_rejected(self):
        """重复码复用回执，其他码和取消后的回包隔离。@return 无。"""
        identity = 'c'*32
        folder = self.manager._folder(identity)
        folder.mkdir(mode=0o700)
        state = dict(kind='authorization', operation_id=identity, created_at=time.time(), phase='authorizing',
            proxy_url='socks5h://candidate.example.test:1080', container='synthetic', account_id=1, generation=1)
        atomic_json(folder/'state.json', state)
        self.assertEqual(self.manager.handle('proxy-references', {'operations': [identity]}),
                         {'references': [[identity, state['proxy_url']]]})
        self.manager._send = Mock(side_effect=lambda *_: self.token_file(folder, document()))
        result = self.manager.exchange(identity, 'synthetic-code')
        self.assertEqual(result['proxy_url'], state['proxy_url'])
        expected_doc = {**document(), 'unified': False}
        self.manager.verify.assert_called_once_with(
            expected_doc, state['proxy_url'], identity_only=True, account_id=1, source_version=CANDIDATE_VERSION)
        self.assertEqual(self.manager.exchange(identity, 'synthetic-code'), result)
        self.assertEqual(self.manager._send.call_count, 1)
        with self.assertRaises(ValueError): self.manager.exchange(identity, 'other-code')
        self.manager.cancel(identity)
        with self.assertRaises(ValueError): self.manager.exchange(identity, 'synthetic-code')
        recovered = self.manager.recover(identity, 1, 1)
        self.assertEqual(recovered['document'], expected_doc)
        self.assertEqual(recovered['proxy_url'], state['proxy_url'])
        with self.assertRaises(ValueError):
            self.manager.recover(identity, 1, 2)

    def test_container_ownership_is_checked_before_stop(self):
        """错误归属容器保持原状态。@return 无。"""
        self.client.containers.get.return_value.labels = {'vibebench.agy-operation': 'other'}
        manager = AgyAuthManager(self.client, self.data, self.data, 'synthetic', 'bridge')
        with self.assertRaises(ValueError): manager._stop({'container': 'synthetic', 'operation_id': 'original'})
        self.client.containers.get.return_value.remove.assert_not_called()

    def test_staging_is_optional_and_rejects_wrong_binary(self):
        """CC构建可省略AGY制品；单次暂存拒绝错误 1.5.20 制品并清理残留。@return 无。"""
        with patch.dict(os.environ, {}, clear=True):
            auth, candidate = stage_native_candidate(self.data/'staging')
            self.assertFalse(auth['available'])
            self.assertEqual(CANDIDATE_VERSION, auth['source_version'])
            self.assertIsNone(candidate)
            with self.assertRaisesRegex(ValueError, 'V3_AGY_NATIVE_CANDIDATE_ASSET'):
                stage_native_candidate(self.data/'required-staging', CANDIDATE_VERSION)
        source = self.data/'synthetic-binary'
        source.write_bytes(b'synthetic')
        with self.assertRaises(ValueError):
            stage_native_candidate(self.data/'bad-staging', CANDIDATE_VERSION, source=str(source))
        self.assertFalse((self.data/'bad-staging/agy-1.5.20').exists())

    def test_expired_authorization_cleanup_keeps_bound_unknown_material(self):
        """到期新建会话回收；关联未知结果保留对账材料。@return 无。"""
        for identity, target in [('d'*32,None),('e'*32,1)]:
            folder=self.manager._folder(identity)
            folder.mkdir(mode=0o700)
            atomic_json(folder/'state.json',dict(kind='authorization',operation_id=identity,
                account_id=target,created_at=time.time()-1900,phase='code_pending',code_digest='synthetic'))
            self.token_file(folder,document())
        self.manager.cleanup()
        self.assertFalse(self.manager._folder('d'*32).exists())
        folder=self.manager._folder('e'*32)
        self.assertEqual(self.manager._read(folder/'state.json')['phase'],'reconcile')
        self.assertTrue((folder/'home'/TOKEN_PATH).exists())

    def test_pending_code_survives_retry_without_second_delivery(self):
        """超时保存pending，后续只读取原终端结果。@return 无。"""
        identity='f'*32
        folder=self.manager._folder(identity)
        folder.mkdir(mode=0o700)
        atomic_json(folder/'state.json',dict(kind='authorization',operation_id=identity,
            created_at=time.time(),phase='authorizing',proxy_url='',container='synthetic'))
        self.manager._send=Mock()
        with patch('agy_auth.time.monotonic',side_effect=[0,46]):
            with self.assertRaises(ValueError): self.manager.exchange(identity,'synthetic-code')
        self.assertEqual(self.manager._read(folder/'state.json')['phase'],'code_pending')
        self.token_file(folder,document())
        self.manager.exchange(identity,'synthetic-code')
        self.assertEqual(self.manager._send.call_count,1)

    def test_recover_authorization_verifies_the_saved_identity_only(self):
        """已落盘的原授权同线路核验，恢复过程无需模型目录或再次提交授权码。@return 无。"""
        identity = '2' * 32
        proxy = 'http://original.example.test:8080'
        folder = self.manager._folder(identity)
        folder.mkdir(mode=0o700)
        atomic_json(folder / 'state.json', dict(kind='authorization', operation_id=identity,
            created_at=time.time(), phase='reconcile', code_digest='synthetic-digest',
            proxy_url=proxy, container='synthetic', account_id=1, generation=1))
        self.token_file(folder, document())
        self.manager._send = Mock()
        self.manager.verify.return_value = {'email_address': 'synthetic@example.test'}
        result = self.manager.recover(identity, 1, 1)
        self.assertEqual('synthetic@example.test', result['email_address'])
        self.assertEqual(proxy, result['proxy_url'])
        self.manager.verify.assert_called_once_with(
            {**document(), 'unified': False}, proxy, identity_only=True, account_id=1, source_version=CANDIDATE_VERSION)
        self.manager._send.assert_not_called()
        self.assertEqual(result, self.manager.recover(identity, 1, 1))

    def test_import_survives_lost_ack_without_refreshing_or_replaying_rt(self):
        """手工候选在确认丢失后可按原代次恢复。@return 无。"""
        identity='1'*32
        candidate=document('synthetic-manual-rt')
        result=self.manager.prepare_import(identity,1,2,candidate,'')
        self.assertEqual(self.manager.prepare_import(identity,1,2,candidate,''),result)
        folder=self.manager._folder(identity)
        state=self.manager._read(folder/'state.json')
        state['phase']='reconcile'
        atomic_json(folder/'state.json',state)
        recovered=self.manager.recover(identity,1,2)
        self.assertEqual(recovered['document'],candidate)
        self.assertEqual(self.manager.verify.call_count,2)
        with self.assertRaises(ValueError): self.manager.recover(identity,2,2)

    def test_launch_failure_releases_authorization_capacity(self):
        """镜像能力缺失后会话进入失败终态。@return 无。"""
        self.manager._launch=Mock(side_effect=ValueError('synthetic-failure'))
        with self.assertRaises(ValueError): self.manager.start('',None,None)
        records=list(self.manager.root.glob('*/state.json'))
        self.assertEqual(len(records),1)
        self.assertEqual(self.manager._read(records[0])['phase'],'failed')

    def test_missing_operation_recovery_records_tombstone_and_rejects_late_rt(self):
        """未开始证明跨重启保留，迟到刷新与导入均拒绝消费RT。@return 无。"""
        identity='2'*32
        result=self.manager.recover(identity,1,1)
        self.assertEqual(result,dict(operation_id=identity,account_id=1,generation=1,phase='not_started',retired=True))
        self.manager._launch=Mock()
        with self.assertRaises(ValueError): self.manager.refresh(identity,1,1,document(),'')
        with self.assertRaises(ValueError): self.manager.prepare_import(identity,1,1,document(),'')
        self.manager._launch.assert_not_called()
        restarted=AgyAuthManager(self.client,self.data,self.data,'synthetic-image','bridge')
        self.assertEqual(restarted.recover(identity,1,1),result)
        with self.assertRaises(ValueError): restarted.retire(identity,2,1)
        with self.assertRaises(ValueError): restarted.retire(identity,1,2)

    def test_retire_completed_operation_keeps_material_and_blocks_old_result(self):
        """终止回执阻止旧操作发布，私有已轮换材料保留。@return 无。"""
        identity='3'*32
        value=document('synthetic-new-rt')
        self.manager.prepare_import(identity,1,1,value,'')
        result=self.manager.retire(identity,1,1)
        self.assertEqual(result['phase'],'retired')
        self.assertEqual(self.manager.recover(identity,1,1),result)
        self.assertEqual(self.manager._read(self.manager._folder(identity)/'input.json'),value)
        with self.assertRaises(ValueError): self.manager.prepare_import(identity,1,1,value,'')

    def test_expired_candidate_proxy_refresh_is_once_and_rotation_survives_failure(self):
        """到期候选按新线路刷新；身份读取失败后恢复已落盘新RT。@return 无。"""
        identity='4'*32
        original=document()
        original['token']['expiry']='2000-01-01T00:00:00Z'
        updated=document('synthetic-proxy-rotated-rt')
        updated['token']['access_token']='synthetic-proxy-at'
        proxy='http://new-proxy.example.test:8080'
        def launch(folder,state,**kwargs):
            self.assertEqual(state['proxy_url'],proxy)
            self.assertEqual(kwargs['native_args'],['models'])
            self.token_file(folder,updated)
            return SimpleNamespace(wait=lambda timeout:{'StatusCode':0})
        self.manager._launch=Mock(side_effect=launch)
        self.manager.verify.side_effect=ValueError('synthetic-lost-observation')
        with self.assertRaises(ValueError): self.manager.prepare_import(identity,1,1,original,proxy)
        self.assertEqual(self.manager._read(self.manager._folder(identity)/'state.json')['phase'],'reconcile')
        with self.assertRaises(ValueError): self.manager.prepare_import(identity,1,1,original,proxy)
        self.manager.verify.side_effect=None
        recovered=self.manager.recover(identity,1,1)
        self.assertEqual(recovered['document'],updated)
        self.assertEqual(recovered['proxy_url'],proxy)
        self.manager.verify.assert_called_with(updated, proxy, identity_only=False, account_id=1)
        self.assertEqual(self.manager._launch.call_count,1)

    def test_launch_enables_tcp_mtu_probing_sysctl(self):
        """临时认证容器启动时开启 net.ipv4.tcp_mtu_probing=2 并关闭 tcp_slow_start_after_idle。@return 无。"""
        self.client.images.get.return_value = SimpleNamespace(
            labels={'vibebench.agy-auth-source-sha256': CANDIDATE_SHA256, CANDIDATE_LABEL: 'agy_tui'})
        for interactive, native_args in ((True, None), (False, ['models'])):
            with self.subTest(interactive=interactive, native_args=native_args):
                self.client.containers.run.reset_mock()
                identity = ('a' if interactive else 'b') * 32
                folder = self.manager._folder(identity)
                folder.mkdir(mode=0o700)
                state = {'kind': 'authorization' if interactive else 'verification',
                    'operation_id': identity, 'created_at': time.time(),
                    'proxy_url': 'socks5h://synthetic.test:1080'}
                self.manager._launch(folder, state, interactive=interactive,
                    document=None if interactive else document(), native_args=native_args)
                self.client.containers.run.assert_called_once()
                kwargs = self.client.containers.run.call_args.kwargs
                self.assertEqual(
                    {'net.ipv4.tcp_mtu_probing': '2', 'net.ipv4.tcp_slow_start_after_idle': '0'},
                    kwargs.get('sysctls'),
                )
                self.assertEqual('bridge', kwargs.get('network'))
                self.assertEqual(['ALL'], kwargs.get('cap_drop'))
                self.assertTrue(kwargs.get('read_only'))

    def test_launch_uses_1520_candidate_for_all_operations_when_available(self):
        """新 1.5.20 镜像与过渡期双内核镜像均统一走 1.5.20 执行体，缺失 agy_tui 标签的旧 1.5.9 镜像直接拒绝。@return 无。"""
        for label_set in (
            {'vibebench.agy-auth-source-sha256': CANDIDATE_SHA256, CANDIDATE_LABEL: 'agy_tui'},
            {'vibebench.agy-auth-source-sha256': LEGACY_SOURCE_SHA256, CANDIDATE_LABEL: 'agy,agy_tui'},
        ):
            self.client.images.get.return_value = SimpleNamespace(labels=label_set)
            cases = [
                ('verification', False, None),
                ('verification', False, ['models']),
                ('authorization', True, None),
                ('refresh', False, ['models']),
                ('import', False, ['models']),
            ]
            for idx, (kind, interactive, native_args) in enumerate(cases):
                with self.subTest(labels=label_set, kind=kind, native_args=native_args):
                    self.client.containers.run.reset_mock()
                    prefix = 'a' if label_set[CANDIDATE_LABEL] == 'agy_tui' else 'b'
                    identity = f'{prefix}{idx:x}' * 16
                    folder = self.manager._folder(identity)
                    folder.mkdir(mode=0o700, exist_ok=True)
                    state = {'kind': kind, 'operation_id': identity, 'created_at': time.time(), 'proxy_url': ''}
                    self.manager._launch(folder, state, interactive=interactive,
                        document=None if interactive else document(), native_args=native_args)
                    entrypoint = self.client.containers.run.call_args.kwargs['entrypoint']
                    self.assertEqual((CANDIDATE_BINARY, CANDIDATE_SHA256), (entrypoint[-2], entrypoint[-1]))
                    self.assertEqual(CANDIDATE_VERSION, state['source_version'])

        # 仅含已退役 1.5.9 标签、缺少 agy_tui 能力的旧镜像不再回退 1.5.9，直接拒绝启动。
        self.client.images.get.return_value = SimpleNamespace(
            labels={'vibebench.agy-auth-source-sha256': LEGACY_SOURCE_SHA256})
        for idx, (kind, interactive) in enumerate((('verification', False), ('authorization', True)), start=8):
            with self.subTest(rejected_kind=kind):
                self.client.containers.run.reset_mock()
                identity = f'{idx:x}' * 32
                folder = self.manager._folder(identity)
                folder.mkdir(mode=0o700)
                state = {'kind': kind, 'operation_id': identity, 'created_at': time.time(), 'proxy_url': ''}
                with self.assertRaisesRegex(ValueError, '尚未提供固定 AGY 授权能力'):
                    self.manager._launch(folder, state, interactive=interactive,
                        document=None if interactive else document())
                self.client.containers.run.assert_not_called()

    def test_decode_quota_restores_proto3_zero_omission_for_model_quota_info(self):
        """单模型 QuotaInfo 的 proto3 省略零值应还原为 0.0，共享桶 oneof 缺失仍保持 None。@return 无。"""
        summary = {'response': {'groups': [{'displayName': 'Gemini Models', 'buckets': [
            {'bucketId': 'gemini-5h', 'window': '5h', 'remainingFraction': 0, 'resetTime': '2030-01-01T00:00:00Z'},
            {'bucketId': 'gemini-weekly', 'window': 'weekly', 'resetTime': '2030-01-07T00:00:00Z'},
        ]}]}}
        catalog = {'response': json.dumps({'models': {
            'gemini-4-neon': {'model': 36, 'quotaInfo': {'resetTime': '2030-01-07T00:00:00Z'}},
            'claude-opus-5-5-high': {'model': 42, 'quotaInfo': {'remainingFraction': 0.5, 'resetTime': '2030-01-01T05:00:00Z'}},
        }})}
        snapshot = decode_quota(summary, catalog, {'planStatus': {'planInfo': {'planName': 'Pro'}}}, 1797000000000)
        self.assertEqual('ok', snapshot['status'])
        by_model = {item['model']: item for item in snapshot['models']['items']}
        self.assertEqual(0.0, by_model['gemini-4-neon']['remaining_fraction'])
        self.assertEqual('2030-01-07T00:00:00+00:00', by_model['gemini-4-neon']['reset_at'])
        self.assertEqual(0.5, by_model['claude-opus-5-5-high']['remaining_fraction'])
        windows = {item['id']: item for item in snapshot['groups']['items'][0]['windows']}
        self.assertEqual(0, windows['gemini-5h']['remaining_fraction'])
        self.assertIsNone(windows['gemini-weekly']['remaining_fraction'])

    def test_quota_only_uses_single_cli_usage_container_and_reuses_persistent_device_profile(self):
        """quota_only 仅起单容器跑 -p /usage --output-format json，并跨次复用持久 installation_id/hostname 且零凭据落盘。@return 无。"""
        self.manager = AgyAuthManager(
            self.client, self.data, self.data, 'synthetic-image', 'bridge',
            hostname_lookup=lambda aid: 'agy-env-fixed-host' if aid == 14 else None,
        )
        self.manager._stop = Mock()
        self.client.images.get.return_value = SimpleNamespace(labels={
            'vibebench.agy-auth-source-sha256': CANDIDATE_SHA256,
            CANDIDATE_LABEL: 'agy_tui',
        })
        cli_output = json.dumps({
            'conversation_id': '',
            'status': 'SUCCESS',
            'response': 'Quota summary text',
            'duration_seconds': 0.42,
            'num_turns': 0,
            'command': {
                'name': 'usage',
                'data': {
                    'description': 'Account quota',
                    'groups': [
                        {'name': 'Gemini Models', 'buckets': [
                            {'id': 'gemini-5h', 'name': '5h', 'window': '5h', 'remaining_fraction': 0.85, 'reset_time': '2030-01-01T05:00:00Z'},
                            {'id': 'gemini-weekly', 'name': 'weekly', 'window': 'weekly', 'remaining_fraction': 0.0, 'reset_time': '2030-01-07T00:00:00Z'},
                            {'id': 'disabled-bucket', 'name': 'off', 'window': '5h', 'disabled': True, 'remaining_fraction': 0.5},
                        ]},
                        {'name': 'Claude and GPT models', 'buckets': [
                            {'id': '3p-5h', 'name': '5h', 'window': '5h', 'remaining_fraction': 1.0},
                        ]},
                    ],
                },
            },
        }).encode()
        seen_homes = []

        def fake_run(image, command, **kwargs):
            seen_homes.append((command, kwargs))
            # 找到挂载的 home 目录并在首次运行时模拟原厂写入 installation_id / jetski_state.pbtxt
            home_host = Path(next(iter(kwargs['volumes'])))
            iid_file = home_host / '.gemini/antigravity-cli/installation_id'
            state_file = home_host / '.gemini/antigravity-cli/jetski_state.pbtxt'
            if len(seen_homes) == 1:
                self.assertFalse(iid_file.exists())
                iid_file.parent.mkdir(parents=True, exist_ok=True)
                iid_file.write_text('fixed-inst-uuid-14')
                state_file.write_text('installation_uuid: "fixed-jet-uuid-14"\n')
            else:
                # 第二次运行必须自动预置了上次落盘的持久设备身份，且不含旧 token 泄露
                self.assertEqual('fixed-inst-uuid-14', iid_file.read_text())
                self.assertEqual('installation_uuid: "fixed-jet-uuid-14"\n', state_file.read_text())
            # 确认注入容器的凭据已剥离 refresh_token
            tok = json.loads((home_host / TOKEN_PATH).read_text())
            self.assertNotIn('refresh_token', tok['token'])
            driver = Mock()
            driver.wait.return_value = {'StatusCode': 0}
            driver.logs.return_value = cli_output
            return driver

        self.client.containers.run.side_effect = fake_run
        res1 = self.manager.handle('verify', {
            'document': document(), 'proxy_url': 'socks5h://synthetic.test:1080',
            'account_id': 14, 'quota_only': True,
        })
        res2 = self.manager.handle('verify', {
            'document': document(), 'proxy_url': 'socks5h://synthetic.test:1080',
            'account_id': 14, 'quota_only': True,
        })
        # 每次仅起 1 个容器（无 models 二次容器），命令为原厂只读 /usage，无 CSRF 注入，主机名与环境一致
        self.assertEqual(2, len(seen_homes))
        for cmd, kwargs in seen_homes:
            self.assertEqual(['-p', '/usage', '--output-format', 'json', '--print-timeout', '25s'], cmd)
            self.assertEqual('agy-env-fixed-host', kwargs.get('hostname'))
            self.assertNotIn('ANTIGRAVITY_SERVER_CSRF_TOKEN', kwargs['environment'])
        # 持久骨架仅包含非敏感身份文件，绝不保存凭据 token
        state_root = self.manager.profiles / 'account-14' / 'state'
        self.assertTrue((state_root / '.gemini/antigravity-cli/installation_id').is_file())
        self.assertTrue((state_root / '.gemini/antigravity-cli/jetski_state.pbtxt').is_file())
        self.assertFalse((state_root / TOKEN_PATH).exists())
        # 解析出的共享额度快照保留 0.0 零值且过滤 disabled 桶
        for res in (res1, res2):
            pq = res['platform_quota']
            self.assertEqual('ok', pq['status'])
            gemini = {w['id']: w for w in pq['groups']['items'][0]['windows']}
            self.assertEqual(0.85, gemini['gemini-5h']['remaining_fraction'])
            self.assertEqual(0.0, gemini['gemini-weekly']['remaining_fraction'])
            self.assertNotIn('disabled-bucket', gemini)

    def test_decode_cli_usage_quota_rejects_error_payload(self):
        """CLI 返回非 SUCCESS、非 usage 命令或缺失 groups 列表时拒绝覆盖现有额度。@return 无。"""
        for bad in (
            {'status': 'ERROR', 'error': 'failed'},
            {'status': 'OK', 'command': {'name': 'usage', 'data': {'groups': []}}},
            {'status': 'SUCCESS', 'command': {'name': 'help', 'data': {'commands': []}}},
            {'status': 'SUCCESS', 'command': {'name': 'usage', 'data': {}}},
            {'status': 'SUCCESS', 'structured_output': {'groups': []}},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                decode_cli_usage_quota(bad, 1797000000000)

    def test_quota_transport_failure_does_not_require_account_verification(self):
        """额度查询中的网络失败保留普通读取错误，避免持久化错误的验证提示。@return 无。"""
        self.client.images.get.return_value = SimpleNamespace(labels={CANDIDATE_LABEL: 'agy,agy_tui'})
        for code in (0, 1):
            for cause in ('Get "https://www.googleapis.com/oauth2/v2/userinfo": Service Unavailable',
                          'Get "https://www.googleapis.com/oauth2/v2/userinfo": dial tcp: i/o timeout',
                          'transport error (Unavailable, HTTP 503): service unavailable'):
                with self.subTest(code=code, cause=cause):
                    driver = Mock()
                    driver.wait.return_value = {'StatusCode': code}
                    driver.logs.return_value = json.dumps({
                        'status': 'ERROR', 'error': 'Eligibility check failed: ' + cause}).encode()
                    self.manager._launch = Mock(return_value=driver)
                    with self.assertRaisesRegex(ValueError, 'AGY 平台额度读取失败') as ctx:
                        self.manager.quota(document(), '', account_id=1)
                    self.assertNotIsInstance(ctx.exception, AgyEligibilityError)

    def test_epoch_zero_reset_sentinel_normalized_to_none_and_eligibility_error_mapped(self):
        """Go/proto3 零值时间戳（1970-01-01/0001-01-01）应归一化为 None；资格校验失败映射为固定安全文案。@return 无。"""
        payload = {
            'status': 'SUCCESS',
            'command': {
                'name': 'usage',
                'data': {
                    'groups': [
                        {'name': 'Gemini Models', 'buckets': [
                            {'id': 'gemini-5h', 'window': '5h', 'remaining_fraction': 0.9, 'reset_time': '2030-01-01T05:00:00Z'},
                        ]},
                        {'name': 'Claude and GPT models', 'buckets': [
                            {'id': '3p-5h', 'window': '5h', 'remaining_fraction': 1.0, 'reset_time': '1970-01-01T00:00:00Z'},
                            {'id': '3p-weekly', 'window': 'weekly', 'remaining_fraction': 1.0, 'reset_time': '0001-01-01T00:00:00Z'},
                        ]},
                    ],
                },
            },
        }
        snapshot = decode_cli_usage_quota(payload, 1797000000000)
        by_group = {g['name']: {w['id']: w for w in g['windows']} for g in snapshot['groups']['items']}
        self.assertEqual('2030-01-01T05:00:00+00:00', by_group['Gemini Models']['gemini-5h']['reset_at'])
        self.assertIsNone(by_group['Claude and GPT models']['3p-5h']['reset_at'])
        self.assertIsNone(by_group['Claude and GPT models']['3p-weekly']['reset_at'])

        rpc_summary = {'response': {'groups': [{'displayName': 'Claude and GPT models', 'buckets': [
            {'bucketId': '3p-5h', 'window': '5h', 'remainingFraction': 1, 'resetTime': '1970-01-01T00:00:00Z'},
        ]}]}}
        rpc_snapshot = decode_quota(rpc_summary, None, {}, 1797000000000)
        self.assertIsNone(rpc_snapshot['groups']['items'][0]['windows'][0]['reset_at'])

        # 资格验证失败时 CLI 退出码为 1 且 stdout 含 Google 验证链接；固定安全文案不透出原始正文，合规链接仅经专用只读属性透传。
        self.manager = AgyAuthManager(self.client, self.data, self.data, 'synthetic-image', 'bridge')
        self.manager._stop = Mock()
        self.client.images.get.return_value = SimpleNamespace(labels={
            'vibebench.agy-auth-source-sha256': CANDIDATE_SHA256,
            CANDIDATE_LABEL: 'agy_tui',
        })
        expected_url = 'https://accounts.google.com/v3/signin/continue?plt=SECRET'
        elig_out = json.dumps({
            'status': 'ERROR',
            'error': f'Eligibility check failed: Verify your account at ({expected_url}). bearer=ya29.raw-token',
        }).encode()
        self.client.containers.run.return_value = SimpleNamespace(
            wait=lambda timeout: {'StatusCode': 1},
            logs=lambda **kw: elig_out,
        )
        with self.assertRaises(AgyEligibilityError) as ctx:
            self.manager.quota(document(), '', account_id=26)
        self.assertIsInstance(ctx.exception, ValueError)
        self.assertEqual('AGY 账号需要完成 Google 资格验证', str(ctx.exception))
        self.assertEqual('AGY 账号需要完成 Google 资格验证', safe_error_summary(ctx.exception))
        self.assertEqual(expected_url, ctx.exception.validation_url)
        self.assertNotIn('SECRET', str(ctx.exception))
        self.assertNotIn('ya29.raw-token', str(ctx.exception))
        with self.assertRaises(AttributeError):
            ctx.exception.validation_url = 'https://accounts.google.com/tampered'

        # 非白名单 URL、危险协议、超长/含控制符链接及含敏感凭据正文均须被拦截丢弃，不得透出。
        unsafe_errors = (
            'Eligibility check failed: javascript:alert(1) token=ya29.secret',
            'Eligibility check failed: http://accounts.google.com/v3/signin/continue?plt=PLAIN',
            'Eligibility check failed: https://accounts.google.com.evil.test/v3/signin/continue?plt=SPOOF',
            'Eligibility check failed: https://evil.example.test/verify?next=https://evil.example.test/',
            'Eligibility check failed: https://accounts.google.com/.',
            'Eligibility check failed: https://accounts.google.com/' + 'a' * 2048,
        )
        for raw_error in unsafe_errors:
            with self.subTest(raw_error=raw_error[:64]):
                self.client.containers.run.return_value = SimpleNamespace(
                    wait=lambda timeout: {'StatusCode': 1},
                    logs=lambda **kw: json.dumps({'status': 'ERROR', 'error': raw_error}).encode(),
                )
                with self.assertRaises(AgyEligibilityError) as unsafe_ctx:
                    self.manager.quota(document(), '', account_id=26)
                self.assertEqual('AGY 账号需要完成 Google 资格验证', str(unsafe_ctx.exception))
                self.assertEqual('AGY 账号需要完成 Google 资格验证', safe_error_summary(unsafe_ctx.exception))
                self.assertIsNone(unsafe_ctx.exception.validation_url)
                self.assertNotIn('ya29.secret', str(unsafe_ctx.exception))

        # 直接校验 sanitize_validation_url / extract_validation_url 对空白、控制字符和尾部标点的边界处理。
        for bad_url in (
            None,
            '',
            'javascript:alert(1)',
            'http://accounts.google.com/signin',
            'https://accounts.google.com.evil.test/signin',
            'https://accounts.google.com/signin\nnext=1',
            'https://accounts.google.com/signin\x00bad',
            'https://accounts.google.com/signin"onclick=1',
            'https://accounts.google.com/' + 'x' * 2048,
        ):
            with self.subTest(bad_url=repr(bad_url)[:64]):
                self.assertIsNone(sanitize_validation_url(bad_url))
        self.assertEqual(
            'https://accounts.google.com/v3/signin/continue?plt=SECOND',
            extract_validation_url(
                'first https://accounts.google.com/first; second https://accounts.google.com/v3/signin/continue?plt=SECOND),'
            ),
        )

    def test_v3_agy_auth_verify_returns_structured_eligibility_error_without_logging_url(self):
        """verify 路由遇到资格验证失败返回 HTTP 502 结构化响应，且告警日志绝不记录验证链接参数。@return 无。"""
        import asyncio
        import httpx
        import main

        secret = 'synthetic-agy-service-token-' * 2
        headers = {'Authorization': 'Bearer ' + secret}
        valid_url = 'https://accounts.google.com/v3/signin/continue?plt=SYNTHETIC_PLT_TOKEN'
        manager = Mock()
        manager.handle.side_effect = AgyEligibilityError(valid_url)

        async def run():
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url='http://synthetic.test') as client:
                with self.assertLogs('main', level='WARNING') as logs:
                    response = await client.post(
                        '/internal/v3/agy-auth/verify',
                        headers=headers,
                        json={'account_id': 26, 'quota_only': True},
                    )
                self.assertEqual(502, response.status_code)
                self.assertEqual(
                    {
                        'detail': 'AGY 账号需要完成 Google 资格验证',
                        'error_code': 'eligibility_check_failed',
                        'validation_url': valid_url,
                    },
                    response.json(),
                )
                messages = [record.getMessage() for record in logs.records]
                self.assertEqual(
                    ['AGY 原生操作失败 action=verify account_id=26 error_type=AgyEligibilityError reason=AGY 账号需要完成 Google 资格验证'],
                    messages,
                )
                self.assertNotIn('SYNTHETIC_PLT_TOKEN', messages[0])

                # 非 verify 动作仍按固定 503 脱敏契约返回，不透传验证链接。
                manager.handle.side_effect = AgyEligibilityError(valid_url)
                with self.assertLogs('main', level='WARNING'):
                    refresh_resp = await client.post(
                        '/internal/v3/agy-auth/refresh',
                        headers=headers,
                        json={'account_id': 26},
                    )
                self.assertEqual(503, refresh_resp.status_code)
                self.assertNotIn('SYNTHETIC_PLT_TOKEN', refresh_resp.text)

        with patch.dict(os.environ, {'V3_INTERNAL_TOKEN': secret}), patch.multiple(
                main, V3_ENABLED=True, account_runtime=SimpleNamespace(), _agy_auth_manager=manager):
            asyncio.run(run())

    def test_safe_error_summary_allows_only_fixed_messages_and_covers_manager_raises(self):
        """安全错误摘要仅放行固定中文业务错误并覆盖管理器全部分支。@return 无。"""
        self.assertEqual('AGY 账号状态服务未就绪',
            safe_error_summary(ValueError('AGY 账号状态服务未就绪')))
        self.assertEqual('AGY 原操作仍在进行，请读取原会话',
            safe_error_summary(AgyOperationBusy('AGY 原操作仍在进行，请读取原会话')))
        self.assertEqual('平台正在维护，等待本次更新完成',
            safe_error_summary(RuntimeError('平台正在维护，等待本次更新完成'),
                extra_messages=frozenset({'平台正在维护，等待本次更新完成'})))
        for sensitive in (
            ValueError('synthetic-private-code'),
            ValueError('AGY 账号状态服务未就绪', 'ya29.secret'),
            ValueError('AGY 账号状态服务未就绪 http://user:pass@proxy:8080'),
            RuntimeError('Authorization: Bearer secret-token refresh_token=1//rt'),
            json.JSONDecodeError('Expecting value', '{"code":"secret"}', 0),
            ReadTimeout('proxy_url=http://u:p@127.0.0.1:8080'),
            OSError('Permission denied: /data/agy-auth/secret'),
        ):
            with self.subTest(error=repr(sensitive)):
                self.assertIsNone(safe_error_summary(sensitive))
        # 核验 AgyAuthManager 与 native_document 中抛出的固定中文错误均已纳入白名单。
        for target in (AgyAuthManager, native_document):
            tree = ast.parse(inspect.getsource(target))
            for node in ast.walk(tree):
                if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                    if (isinstance(node.exc.func, ast.Name)
                            and node.exc.func.id in ('ValueError', 'AgyOperationBusy')
                            and len(node.exc.args) == 1
                            and isinstance(node.exc.args[0], ast.Constant)
                            and isinstance(node.exc.args[0].value, str)):
                        self.assertIn(node.exc.args[0].value, SAFE_ERROR_MESSAGES)

    def test_management_operations_follow_account_kernel_while_oauth_stays_on_1520(self):
        """1.6.1 账号的查用量、查模型/核验、令牌刷新、导入与已有账号 OAuth 重授均自动切至 agy-1.6.1，新建账号缺省 1.5.20。@return 无。"""
        current_version = {'ver': CANDIDATE_161_VERSION}
        manager = AgyAuthManager(
            self.client, self.data, self.data, 'synthetic-image', 'bridge',
            source_version_lookup=lambda account_id: current_version['ver'] if account_id == 7 else CANDIDATE_VERSION,
        )
        manager._stop = Mock()
        dual_labels = {
            'vibebench.agy-auth-source-sha256': CANDIDATE_SHA256,
            CANDIDATE_LABEL: 'agy_tui',
            CANDIDATE_161_LABEL: 'agy_tui',
        }
        self.client.images.get.return_value = SimpleNamespace(labels=dual_labels)

        # 1. 1.6.1 账号的非 OAuth 操作（quota/verification/refresh/import）全部切至 agy-1.6.1 + --no-server。
        for idx, (kind, interactive, native_args, expect_cmd) in enumerate((
            ('quota', False, ['-p', '/usage', '--output-format', 'json', '--print-timeout', '25s'],
             ['--no-server', '-p', '/usage', '--output-format', 'json', '--print-timeout', '25s']),
            ('verification', False, None, ['--no-server', '--input-format', 'stream-json', '--output-format', 'stream-json']),
            ('verification', False, ['models'], ['--no-server', 'models']),
            ('refresh', False, ['models'], ['--no-server', 'models']),
            ('import', False, ['models'], ['--no-server', 'models']),
        )):
            with self.subTest(kind=kind, native_args=native_args):
                self.client.containers.run.reset_mock()
                identity = f'c{idx:x}' * 16
                folder = manager._folder(identity)
                folder.mkdir(mode=0o700, exist_ok=True)
                state = {'kind': kind, 'operation_id': identity, 'account_id': 7,
                         'created_at': time.time(), 'proxy_url': ''}
                manager._launch(folder, state, interactive=interactive, document=document(), native_args=native_args)
                cmd = self.client.containers.run.call_args.args[1]
                kwargs = self.client.containers.run.call_args.kwargs
                self.assertEqual(expect_cmd, cmd)
                self.assertEqual((CANDIDATE_161_BINARY, CANDIDATE_161_SHA256),
                                 (kwargs['entrypoint'][-2], kwargs['entrypoint'][-1]))
                self.assertEqual('off', kwargs['environment']['AGY_CLI_OSC94'])
                self.assertEqual('off', kwargs['environment']['AGY_CLI_GRAPHICS'])
                self.assertEqual(CANDIDATE_161_VERSION, state['source_version'])

        # 2. 1.6.1 账号的 OAuth 重授也跟随切至 agy-1.6.1，以非 TTY login --no-browser 启动；
        #    新建账号（account_id=None）未指定版本时仍默认 1.5.20。
        self.client.containers.run.reset_mock()
        auth_id = 'd' * 32
        auth_folder = manager._folder(auth_id)
        auth_folder.mkdir(mode=0o700)
        auth_state = {'kind': 'authorization', 'operation_id': auth_id, 'account_id': 7,
                      'created_at': time.time(), 'proxy_url': ''}
        manager._launch(auth_folder, auth_state, interactive=False, native_args=['login', '--no-browser'])
        self.assertEqual(['--no-server', 'login', '--no-browser'], self.client.containers.run.call_args.args[1])
        auth_ep = self.client.containers.run.call_args.kwargs['entrypoint']
        self.assertEqual((CANDIDATE_161_BINARY, CANDIDATE_161_SHA256), (auth_ep[-2], auth_ep[-1]))
        self.assertFalse(self.client.containers.run.call_args.kwargs['tty'])
        self.assertEqual(CANDIDATE_161_VERSION, auth_state['source_version'])

        self.client.containers.run.reset_mock()
        new_auth_id = 'b' * 32
        new_auth_folder = manager._folder(new_auth_id)
        new_auth_folder.mkdir(mode=0o700)
        new_auth_state = {'kind': 'authorization', 'operation_id': new_auth_id, 'account_id': None,
                          'created_at': time.time(), 'proxy_url': ''}
        manager._launch(new_auth_folder, new_auth_state, interactive=True)
        self.assertEqual([], self.client.containers.run.call_args.args[1])
        new_auth_ep = self.client.containers.run.call_args.kwargs['entrypoint']
        self.assertEqual((CANDIDATE_BINARY, CANDIDATE_SHA256), (new_auth_ep[-2], new_auth_ep[-1]))
        self.assertEqual(CANDIDATE_VERSION, new_auth_state['source_version'])

        # 3. 镜像缺少 1.6.1 标签时对 1.6.1 账号直接 fail-closed 拒绝，绝不静默降级执行 1.5.20。
        self.client.images.get.return_value = SimpleNamespace(labels={
            'vibebench.agy-auth-source-sha256': CANDIDATE_SHA256,
            CANDIDATE_LABEL: 'agy_tui',
        })
        self.client.containers.run.reset_mock()
        miss_id = 'e' * 32
        miss_folder = manager._folder(miss_id)
        miss_folder.mkdir(mode=0o700)
        with self.assertRaisesRegex(ValueError, '尚未提供固定 AGY 授权能力'):
            manager._launch(miss_folder, {'kind': 'quota', 'operation_id': miss_id, 'account_id': 7,
                                          'created_at': time.time(), 'proxy_url': ''},
                            interactive=False, document=document(), native_args=['-p', '/usage'])
        self.client.containers.run.assert_not_called()

        # 4. quota 返回当前执行的 source_version；verify 固定同版本拉取 models 并返回 agy:1.6.1:native。
        self.client.images.get.return_value = SimpleNamespace(labels=dual_labels)
        quota_driver = Mock()
        quota_driver.wait.return_value = {'StatusCode': 0}
        quota_driver.logs.return_value = json.dumps({
            'status': 'SUCCESS',
            'command': {'name': 'usage', 'data': {'groups': [{'name': 'Gemini', 'buckets': [
                {'id': 'g-5h', 'window': '5h', 'remaining_fraction': 0.9},
            ]}]}},
        }).encode()
        self.client.containers.run.return_value = quota_driver
        quota_res = manager.quota(document(), '', account_id=7)
        self.assertEqual(CANDIDATE_161_VERSION, quota_res['source_version'])
        self.assertEqual('ok', quota_res['platform_quota']['status'])

        # 5. verify 执行期间即使回调切回 1.5.20，_model_names 仍锁定同一次 LS RPC 的 1.6.1 版本。
        launched_versions = []
        ls_driver = Mock()
        ls_driver.exec_run.side_effect = [
            SimpleNamespace(exit_code=0, output=json.dumps({'GetUserStatus': {'userStatus': {
                'email': 'u161@example.test'}}})),
            SimpleNamespace(exit_code=0, output=json.dumps({
                'GetAvailableModels': {'response': json.dumps({'models': {
                    'gemini-4-neon': {'model': 36, 'quotaInfo': {'remainingFraction': 0.8}}}})},
            })),
        ]
        models_driver = Mock()
        models_driver.wait.return_value = {'StatusCode': 0}
        models_driver.logs.return_value = b'gemini-4-neon\n'

        def fake_run(image, command, **kwargs):
            ep = kwargs['entrypoint']
            launched_versions.append((ep[-2], command))
            if 'models' in command:
                return models_driver
            # 模拟 LS 启动耗时晚于选核时刻，且在 verify 进入 _model_names 前内核回调被切换。
            time.sleep(0.02)
            home_host = Path(next(iter(kwargs['volumes'])))
            logs = home_host / '.gemini/antigravity-cli/log'
            logs.mkdir(parents=True, exist_ok=True)
            (logs / 'cli.log').write_text('Language server listening on random port at 23456 for HTTP\n')
            current_version['ver'] = CANDIDATE_VERSION
            return ls_driver

        self.client.containers.run.side_effect = fake_run
        verified = manager.verify(document(), '', include_quota=False, account_id=7)
        self.assertEqual('agy:1.6.1:native', verified['capabilities']['source'])
        self.assertEqual(CANDIDATE_161_VERSION, verified['source_version'])
        self.assertLess(verified['source_observed_at_ms'], verified['capabilities']['observed_at_ms'])
        self.assertEqual({'gemini-4-neon': 36}, verified['capabilities']['model_mappings'])
        self.assertEqual([
            (CANDIDATE_161_BINARY, ['--no-server', '--input-format', 'stream-json', '--output-format', 'stream-json']),
            (CANDIDATE_161_BINARY, ['--no-server', 'models']),
        ], launched_versions)

    def test_verify_get_user_status_helper_retries_until_silent_auth_populates_email(self):
        """验证 verify 内嵌 RPC 辅助脚本在 GetUserStatus 首次返回空 email 时短暂重试直至就绪。@return 无。"""
        from http.server import BaseHTTPRequestHandler, HTTPServer

        calls = {'count': 0}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                calls['count'] += 1
                if calls['count'] == 1:
                    body = json.dumps({'userStatus': {'cascadeModelConfigData': {}}}).encode()
                else:
                    body = json.dumps({'userStatus': {'email': 'ready-161@example.test'}}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = HTTPServer(('127.0.0.1', 0), Handler)
        port = server.server_address[1]
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        captured_code = {}

        def fake_launch(folder, state, *, interactive, document, native_args=None):
            logs = folder / 'home/.gemini/antigravity-cli/log'
            logs.mkdir(parents=True, exist_ok=True)
            (logs / 'cli.log').write_text(f'Language server listening on random port at {port} for HTTP\n')
            driver = Mock()

            def exec_run(cmd, **kwargs):
                captured_code['script'] = cmd[2]
                res = subprocess.run(
                    [sys.executable, '-c', cmd[2], *cmd[3:]],
                    capture_output=True, text=True, check=False,
                    env={**os.environ, 'ANTIGRAVITY_SERVER_CSRF_TOKEN': 'probe-csrf'},
                )
                return SimpleNamespace(exit_code=res.returncode, output=res.stdout)

            driver.exec_run.side_effect = exec_run
            return driver

        try:
            with patch.object(self.manager, '_launch', side_effect=fake_launch):
                res = AgyAuthManager.verify(self.manager, document(), '', identity_only=True)
            self.assertEqual({'email_address': 'ready-161@example.test'}, res)
            self.assertEqual(2, calls['count'])
        finally:
            server.shutdown()
            server.server_close()

        # 2. 内核版本解析回调抛出异常时必须 fail-closed 上抛，且 refresh / prepare_import 尚未启动原厂写者时
        #    不落盘 reconcile 残局，后续 recover-status 直接返回 not_started/retired 解除网关门禁。
        broken_manager = AgyAuthManager(
            self.client, self.data, self.data, 'synthetic-image', 'bridge',
            source_version_lookup=Mock(side_effect=ValueError('AGY 账号内核版本待核对')),
        )
        broken_manager._stop = Mock()
        with self.assertRaisesRegex(ValueError, 'AGY 账号内核版本待核对'):
            broken_manager._resolve_source_version({'kind': 'quota', 'account_id': 7})
        refresh_op = 'f' * 32
        with self.assertRaisesRegex(ValueError, 'AGY 账号内核版本待核对'):
            broken_manager.refresh(refresh_op, 7, 1, document(), '')
        self.assertFalse(broken_manager._folder(refresh_op).exists())
        recovered_refresh = broken_manager.handle('recover-status', {
            'operation_id': refresh_op, 'account_id': 7, 'generation': 1,
        })
        self.assertEqual({'operation_id': refresh_op, 'account_id': 7, 'generation': 1,
                          'phase': 'not_started', 'retired': True}, recovered_refresh)
        import_op = '1' * 32
        with self.assertRaisesRegex(ValueError, 'AGY 账号内核版本待核对'):
            broken_manager.prepare_import(import_op, 7, 2, document(), '')
        self.assertFalse(broken_manager._folder(import_op).exists())
        recovered_import = broken_manager.handle('recover-status', {
            'operation_id': import_op, 'account_id': 7, 'generation': 2,
        })
        self.assertEqual({'operation_id': import_op, 'account_id': 7, 'generation': 2,
                          'phase': 'not_started', 'retired': True}, recovered_import)

        # 3. GetUserStatus 卡顿超时必须受共享总预算封顶，避免 5×20s 突破网关 90s 管理超时。
        slow_calls = {'count': 0}

        class SlowHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                slow_calls['count'] += 1
                time.sleep(1.2)
                try:
                    body = json.dumps({'userStatus': {'email': 'too-late@example.test'}}).encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

        slow_server = HTTPServer(('127.0.0.1', 0), SlowHandler)
        slow_port = slow_server.server_address[1]
        Thread(target=slow_server.serve_forever, daemon=True).start()

        def fake_slow_launch(folder, state, *, interactive, document, native_args=None):
            logs = folder / 'home/.gemini/antigravity-cli/log'
            logs.mkdir(parents=True, exist_ok=True)
            (logs / 'cli.log').write_text(f'Language server listening on random port at {slow_port} for HTTP\n')
            driver = Mock()

            def exec_run(cmd, **kwargs):
                res = subprocess.run(
                    [sys.executable, '-c', cmd[2], *cmd[3:]],
                    capture_output=True, text=True, check=False,
                    env={**os.environ, 'ANTIGRAVITY_SERVER_CSRF_TOKEN': 'probe-csrf'},
                )
                return SimpleNamespace(exit_code=res.returncode, output=res.stdout)

            driver.exec_run.side_effect = exec_run
            return driver

        try:
            import agy_auth as agy_auth_mod
            started = time.monotonic()
            with (patch.object(agy_auth_mod, 'USER_STATUS_RPC_BUDGET_SECONDS', 0.4),
                  patch.object(self.manager, '_launch', side_effect=fake_slow_launch)):
                with self.assertRaisesRegex(ValueError, 'AGY 已认证状态读取失败'):
                    AgyAuthManager.verify(self.manager, document(), '', identity_only=True)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 1.2)
            self.assertEqual(1, slow_calls['count'])
        finally:
            slow_server.shutdown()
            slow_server.server_close()

    def test_161_unified_oauth_plan_selection_errors_and_reconcile_unlock(self):
        """验证 1.6.1 Unified OAuth 单套餐自动确认、0/多套餐/无效码确定性拒收、缺凭据对账退役解封与降级清标。@return 无。"""
        dual_labels = {
            'vibebench.agy-auth-source-sha256': CANDIDATE_SHA256,
            CANDIDATE_LABEL: 'agy_tui',
            CANDIDATE_161_LABEL: 'agy_tui',
        }
        self.client.images.get.return_value = SimpleNamespace(labels=dual_labels)
        current_version = {'ver': CANDIDATE_161_VERSION}
        manager = AgyAuthManager(
            self.client, self.data, self.data, 'synthetic-image', 'bridge',
            source_version_lookup=lambda account_id: current_version['ver'] if account_id == 9 else CANDIDATE_VERSION,
        )
        manager._stop = Mock()
        manager.verify = Mock(return_value={'email_address': 'unified@example.test'})

        pkce_url = 'https://accounts.google.com/o/oauth2/auth?' + urlencode({
            'client_id': 'synthetic-client', 'response_type': 'code',
            'redirect_uri': 'https://antigravity.google/oauth-callback',
            'scope': 'https://www.googleapis.com/auth/flexible-api',
            'code_challenge': 'A' * 43, 'code_challenge_method': 'S256', 'state': 'st-161',
        })

        # 1. 新建账号指定 source_version='1.6.1' + 单套餐自动发 1\n 落盘 antigravity-oauth-token-unified 并输出 unified=True。
        sent_inputs: list[bytes] = []
        driver = Mock()
        driver.status = 'running'
        log_buf = {'text': f'{pkce_url}\nPaste the authorization code (or full callback URL) and press Enter:\n'}
        driver.logs.side_effect = lambda **kw: log_buf['text'].encode()
        self.client.containers.run.return_value = driver
        self.client.containers.get.return_value = driver

        started = manager.handle('start', {'proxy_url': '', 'account_id': None, 'generation': None, 'source_version': '1.6.1'})
        self.assertEqual(pkce_url, started['auth_url'])
        self.assertEqual(['--no-server', 'login', '--no-browser'], self.client.containers.run.call_args.args[1])
        self.assertFalse(self.client.containers.run.call_args.kwargs['tty'])
        op_folder = manager._folder(started['session_id'])

        def send_single_plan(_container, payload: bytes):
            sent_inputs.append(payload)
            if payload == b'auth-code-161\n':
                log_buf['text'] += 'Select a plan for unified@example.test:\n  1. g1-pro-tier\nEnter plan number (1-1, or q to cancel):\n'
            elif payload == b'1\n':
                self.token_file(op_folder, {**document('unified-rt-1'), 'unified': True}, unified=True)
                driver.status = 'exited'

        manager._send = Mock(side_effect=send_single_plan)
        exchanged = manager.exchange(started['session_id'], 'auth-code-161')
        self.assertEqual([b'auth-code-161\n', b'1\n'], sent_inputs)
        self.assertIs(True, exchanged['document']['unified'])
        manager.verify.assert_called_once_with(
            {**document('unified-rt-1'), 'unified': True}, '', identity_only=True,
            account_id=None, source_version=CANDIDATE_161_VERSION,
        )

        # 2. 多套餐 (1-2) 必须发送 q\n、停容器、写 failed 且抛出确定性错误；cancel 与 recover-status 均能解封。
        for case_idx, (case_name, expected_err, log_after_code, expect_quit) in enumerate((
            ('multi_plan', EXCHANGE_MULTI_PLAN_ERROR,
             'Select a plan for unified@example.test:\n  1. g1-pro\n  2. corp-ent\nEnter plan number (1-2, or q to cancel):\n', True),
            ('no_plan', EXCHANGE_NO_PLAN_ERROR,
             "Error: no plan found for this account; launch 'antigravity' for other billing options\n", False),
            ('invalid_grant', EXCHANGE_INVALID_GRANT_ERROR,
             'Error: token exchange failed: oauth2: "invalid_grant" Bad Request\n', False),
        )):
            with self.subTest(case=case_name):
                op_id = f'a{case_idx}' * 16
                case_driver = Mock()
                case_driver.status = 'running'
                case_buf = {'text': f'{pkce_url}\nPaste the authorization code (or full callback URL) and press Enter:\n'}
                case_driver.logs.side_effect = lambda **kw: case_buf['text'].encode()
                self.client.containers.run.return_value = case_driver
                self.client.containers.get.return_value = case_driver
                manager.start('', 9, case_idx + 1, op_id)
                case_sent: list[bytes] = []

                def on_send(_c, payload: bytes):
                    case_sent.append(payload)
                    if payload == b'bad-code\n':
                        case_buf['text'] += log_after_code
                        if not expect_quit:
                            case_driver.status = 'exited'

                manager._send = Mock(side_effect=on_send)
                with self.assertRaises(ValueError) as ctx:
                    manager.exchange(op_id, 'bad-code')
                self.assertEqual(expected_err, str(ctx.exception))
                if expect_quit:
                    self.assertEqual([b'bad-code\n', b'q\n'], case_sent)
                self.assertEqual('failed', manager._read(manager._folder(op_id) / 'state.json')['phase'])
                # cancel 确认未落盘凭据后应直接解锁为 cancelled；即使先走 recover-status 也会退役解封。
                cancelled = manager.cancel(op_id)
                self.assertEqual({'cancelled': True, 'phase': 'cancelled'}, cancelled)
                retired = manager.recover(op_id, 9, case_idx + 1, report_status=True)
                self.assertIs(True, retired.get('retired'))

        # 3. 授权码提交后容器异常退出且未落盘凭据：recover / recover-status 停容器确认无文件后直接 retire，避免永久卡在 reconcile。
        crash_op = '9' * 32
        crash_driver = Mock()
        crash_driver.status = 'running'
        crash_buf = {'text': f'{pkce_url}\nPaste the authorization code (or full callback URL) and press Enter:\n'}
        crash_driver.logs.side_effect = lambda **kw: crash_buf['text'].encode()
        self.client.containers.run.return_value = crash_driver
        self.client.containers.get.return_value = crash_driver
        manager.start('', 9, 10, crash_op)
        manager._send = Mock(side_effect=lambda *_: setattr(crash_driver, 'status', 'exited'))
        with self.assertRaisesRegex(ValueError, 'AGY 原生认证仍待完成'):
            manager.exchange(crash_op, 'transient-code')
        self.assertEqual('code_pending', manager._read(manager._folder(crash_op) / 'state.json')['phase'])
        retired_crash = manager.recover(crash_op, 9, 10, report_status=True)
        self.assertIs(True, retired_crash.get('retired'))
        self.assertEqual('retired', retired_crash.get('phase'))

        # 4. 降级重授（账号切回 1.5.20）：正常 exchange 与重启后 recover 均显式输出 unified=False 以清标。
        current_version['ver'] = CANDIDATE_VERSION
        down_op = '8' * 32
        down_folder = manager._folder(down_op)
        down_folder.mkdir(mode=0o700)
        atomic_json(down_folder / 'state.json', {
            'kind': 'authorization', 'operation_id': down_op, 'created_at': time.time(),
            'phase': 'reconcile', 'code_digest': 'digest-down', 'proxy_url': '',
            'container': 'synthetic', 'account_id': 9, 'generation': 11,
            'source_version': CANDIDATE_VERSION,
        })
        self.token_file(down_folder, document('consumer-rt-down'), unified=False)
        manager.verify.reset_mock()
        recovered_down = manager.recover(down_op, 9, 11)
        self.assertIs(False, recovered_down['document']['unified'])

        # 5. handle 校验：已有账号禁传 source_version；verify 仅新建且非 quota_only 允许 source_version；
        #    start 版本解析失败时不创建操作目录。
        with self.assertRaisesRegex(ValueError, 'AGY 管理输入无效'):
            manager.handle('start', {'proxy_url': '', 'account_id': 9, 'generation': 12, 'source_version': '1.6.1'})
        with self.assertRaisesRegex(ValueError, 'AGY 管理输入无效'):
            manager.handle('verify', {'document': document(), 'proxy_url': '', 'account_id': 9, 'source_version': '1.6.1'})
        with self.assertRaisesRegex(ValueError, 'AGY 管理输入无效'):
            manager.handle('verify', {'document': document(), 'proxy_url': '', 'quota_only': True, 'source_version': '1.6.1'})
        broken = AgyAuthManager(
            self.client, self.data, self.data, 'synthetic-image', 'bridge',
            source_version_lookup=Mock(side_effect=ValueError('AGY 账号内核版本待核对')),
        )
        broken_op = '7' * 32
        with self.assertRaisesRegex(ValueError, 'AGY 账号内核版本待核对'):
            broken.start('', 9, 12, broken_op)
        self.assertFalse(broken._folder(broken_op).exists())

    def test_unified_rt_refresh_and_import_route_via_161_slot_even_on_1520_account(self):
        """Unified RT 在 1.5.20 账号上刷新与导入仍固定走 agy-1.6.1 + -unified/-unified-session 槽位并保留 unified=True；标准 RT 在 1.6.1 账号走常规槽位。@return 无。"""
        dual_labels = {
            'vibebench.agy-auth-source-sha256': CANDIDATE_SHA256,
            CANDIDATE_LABEL: 'agy_tui',
            CANDIDATE_161_LABEL: 'agy_tui',
        }
        self.client.images.get.return_value = SimpleNamespace(labels=dual_labels)
        manager = AgyAuthManager(
            self.client, self.data, self.data, 'synthetic-image', 'bridge',
            source_version_lookup=lambda account_id: CANDIDATE_VERSION if account_id == 15 else CANDIDATE_161_VERSION,
        )
        manager._stop = Mock()
        manager.verify = Mock(return_value={'email_address': 'u15@example.test'})

        unified_doc = {**document('rt-unified-15'), 'unified': True}
        refresh_op = '6' * 32
        ref_folder = manager._folder(refresh_op)

        def fake_refresh_run(_image, cmd, **kwargs):
            # 确认落盘到 -unified 与 -unified-session 且路由到 agy-1.6.1。
            self.assertEqual(['--no-server', 'models'], cmd)
            self.assertEqual((CANDIDATE_161_BINARY, CANDIDATE_161_SHA256),
                             (kwargs['entrypoint'][-2], kwargs['entrypoint'][-1]))
            self.assertTrue((ref_folder / 'home' / UNIFIED_TOKEN_PATH).is_file())
            self.assertTrue((ref_folder / 'home' / UNIFIED_SESSION_MARKER).is_file())
            self.assertFalse((ref_folder / 'home' / TOKEN_PATH).exists())
            # 模拟 1.6.1 刷新后更新 AT 且省略 RT，验证原 RT 与 unified=True 均保留。
            self.token_file(ref_folder, {
                'auth_method': 'consumer',
                'token': {'access_token': 'new-at-unified', 'expiry': '2099-02-01T00:00:00Z'},
            }, unified=True)
            d = Mock()
            d.wait.return_value = {'StatusCode': 0}
            return d

        self.client.containers.run.side_effect = fake_refresh_run
        refreshed = manager.refresh(refresh_op, 15, 1, unified_doc, '')
        self.assertEqual('new-at-unified', refreshed['document']['token']['access_token'])
        self.assertEqual('rt-unified-15', refreshed['document']['token']['refresh_token'])
        self.assertIs(True, refreshed['document']['unified'])

        # 2. 标准 consumer RT（无 unified）在 1.6.1 账号上刷新写常规 TOKEN_PATH，不建 -unified 槽位。
        std_op = '5' * 32
        std_folder = manager._folder(std_op)

        def fake_std_run(_image, cmd, **kwargs):
            self.assertEqual(['--no-server', 'models'], cmd)
            self.assertTrue((std_folder / 'home' / TOKEN_PATH).is_file())
            self.assertFalse((std_folder / 'home' / UNIFIED_TOKEN_PATH).exists())
            self.assertFalse((std_folder / 'home' / UNIFIED_SESSION_MARKER).exists())
            self.token_file(std_folder, document('rt-std-16'), unified=False)
            d = Mock()
            d.wait.return_value = {'StatusCode': 0}
            return d

        self.client.containers.run.side_effect = fake_std_run
        std_refreshed = manager.refresh(std_op, 16, 1, document('rt-std-16'), '')
        self.assertNotIn('unified', std_refreshed['document'])

        # 3. P1-1：手工替换标准 RT（显式传 unified=False）导入到期刷新及中断后恢复，回执均须保留 unified=False 以确保网关重启对账清标。
        imp_op = '4' * 32
        imp_folder = manager._folder(imp_op)
        expired_manual = {
            'auth_method': 'consumer',
            'unified': False,
            'token': {'access_token': 'old-at', 'refresh_token': 'manual-rt-16', 'expiry': '2020-01-01T00:00:00Z'},
        }

        def fake_imp_run(_image, cmd, **kwargs):
            self.assertTrue((imp_folder / 'home' / TOKEN_PATH).is_file())
            self.assertFalse((imp_folder / 'home' / UNIFIED_TOKEN_PATH).exists())
            self.token_file(imp_folder, document('manual-rt-16'), unified=False)
            d = Mock()
            d.wait.return_value = {'StatusCode': 0}
            return d

        self.client.containers.run.side_effect = fake_imp_run
        imported = manager.prepare_import(imp_op, 16, 2, expired_manual, '')
        self.assertIs(False, imported['document']['unified'])
        # 模拟导入完成前中断并走 recover() 路径：同样保留 unified=False。
        rec_state = manager._read(imp_folder / 'state.json')
        rec_state['phase'] = 'reconcile'
        atomic_json(imp_folder / 'state.json', rec_state)
        recovered_imp = manager.recover(imp_op, 16, 2)
        self.assertIs(False, recovered_imp['document']['unified'])

    def test_161_non_tty_subprocess_two_step_stdin_roundtrip(self):
        """在真实非 TTY 子进程 stdin/stdout 管道上验证 1.6.1 login --no-browser 的授权码 + 套餐号双次输入闭环。@return 无。"""
        pkce_url = 'https://accounts.google.com/o/oauth2/auth?' + urlencode({
            'client_id': 'synthetic-client', 'response_type': 'code',
            'redirect_uri': 'https://antigravity.google/oauth-callback',
            'scope': 'https://www.googleapis.com/auth/flexible-api',
            'code_challenge': 'B' * 43, 'code_challenge_method': 'S256', 'state': 'st-subproc',
        })
        script = (
            'import json, os, pathlib, sys\n'
            f'url = {pkce_url!r}\n'
            'print("Open this URL:", flush=True)\n'
            'print(url, flush=True)\n'
            'print("Paste the authorization code (or full callback URL) and press Enter:", flush=True)\n'
            'code = sys.stdin.readline().strip()\n'
            'assert code == "real-pipe-code", code\n'
            'print("Select a plan for pipe@example.test:", flush=True)\n'
            'print("  1. g1-pro-tier", flush=True)\n'
            'print("Enter plan number (1-1, or q to cancel):", flush=True)\n'
            'plan = sys.stdin.readline().strip()\n'
            'assert plan == "1", plan\n'
            'home = pathlib.Path(os.environ["FAKE_HOME"])\n'
            'tok = home / ".gemini/antigravity-cli/antigravity-oauth-token-unified"\n'
            'tok.parent.mkdir(parents=True, exist_ok=True)\n'
            'tok.write_text(json.dumps({"auth_method":"consumer","unified":True,"token":{'
            '"access_token":"pipe-at","refresh_token":"pipe-rt","expiry":"2099-03-01T00:00:00Z"}}))\n'
            'tok.chmod(0o600)\n'
            'os.chown(tok, 1001, 1001)\n'
        )
        captured_out = bytearray()
        proc_holder: dict = {}

        class PipeContainer:
            status = 'running'

            def __init__(self, p):
                self.proc = p

                def reader():
                    fd = p.stdout.fileno()
                    while True:
                        chunk = os.read(fd, 4096)
                        if not chunk:
                            break
                        captured_out.extend(chunk)

                Thread(target=reader, daemon=True).start()

            def logs(self, **_kw):
                return bytes(captured_out)

            def reload(self):
                if self.proc.poll() is not None:
                    self.status = 'exited'

        manager = AgyAuthManager(self.client, self.data, self.data, 'synthetic-image', 'bridge')
        manager._stop = Mock()
        manager.verify = Mock(return_value={'email_address': 'pipe@example.test'})

        def launch_pipe(folder, state, *, interactive, document=None, native_args=None):
            self.assertFalse(interactive)
            self.assertEqual(['login', '--no-browser'], native_args)
            home = folder / 'home'
            home.mkdir(mode=0o700, exist_ok=True)
            p = subprocess.Popen(
                [sys.executable, '-c', script],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                env={**os.environ, 'FAKE_HOME': str(home)},
            )
            c = PipeContainer(p)
            proc_holder['container'] = c
            state['container'] = 'pipe-container'
            atomic_json(folder / 'state.json', state)
            self.client.containers.get.return_value = c
            return c

        def send_pipe(container, payload: bytes):
            container.proc.stdin.write(payload)
            container.proc.stdin.flush()

        manager._launch = launch_pipe
        manager._send = send_pipe
        try:
            started = manager.handle('start', {'proxy_url': '', 'account_id': None, 'generation': None, 'source_version': '1.6.1'})
            self.assertEqual(pkce_url, started['auth_url'])
            res = manager.exchange(started['session_id'], 'real-pipe-code')
            self.assertEqual('pipe-at', res['document']['token']['access_token'])
            self.assertEqual('pipe-rt', res['document']['token']['refresh_token'])
            self.assertIs(True, res['document']['unified'])
            self.assertEqual(0, proc_holder['container'].proc.wait(timeout=5))
        finally:
            c = proc_holder.get('container')
            if c:
                if c.proc.poll() is None:
                    c.proc.kill()
                    c.proc.wait(timeout=5)
                if c.proc.stdin:
                    c.proc.stdin.close()
                if c.proc.stdout:
                    c.proc.stdout.close()



if __name__ == '__main__':
    unittest.main()
