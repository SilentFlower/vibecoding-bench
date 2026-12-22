"""验证 V2 合成探针失败证据的隐私、边界、真实归档解压与首错清理。"""
import io
import json
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from source_layout import source_path

# sudo宿主验证会清除外部PYTHONPATH，先沿统一布局解析编排源码与 V2 候选监督器校验器。
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(source_path(ROOT, 'orchestrator')))
from agy_artifact import REPO, prepare_registration
from agy_auth import CANDIDATE_161_SHA256
import verify_agy_runtime as probe

# 直接导入现役 V2 候选内核的提交校验函数，与离线探针真实运行的 V2 监督器保持一致。
sys.path.insert(0, str(ROOT / 'agy-candidates/tui-1.5.20/services/orchestrator'))
from agy_runtime.supervisor import validate_submission


class ProbeFailureTests(unittest.TestCase):
    """失败诊断仅公开白名单分类与计数，并核对 V2 离线探针全流程。"""

    def test_projects_private_fields_to_bounded_classifications(self) -> None:
        """未知字段及任意错误正文均被排除。@return 无。"""
        secret = 'synthetic-private-credential'
        container = Mock()
        container.attrs = {'State': {'Running': True, 'OOMKilled': False, 'ExitCode': 0, 'Error': secret}}
        container.logs.return_value = b'not-json\n' + json.dumps({'type': 'rejected',
            'code': 'agy_tui_input_unsupported', 'access_token': secret}).encode() + b'\n' + json.dumps(
                {'type': secret, 'code': secret, 'body': secret}).encode()
        container.exec_run.return_value = SimpleNamespace(exit_code=0, output=json.dumps({
            'processes': {'tui_supervisor': 1, 'native': 1, secret: 1, 'other': True},
            'stages': {'stopped_json': 1, 'extra': 2, 'bad': -1},
            'memory_events': {'oom_kill': 2, secret: secret},
            'private': secret}).encode())
        value = probe._failure_evidence(container, 'spawn_native', 1)
        self.assertNotIn(secret, json.dumps(value))
        self.assertEqual({'rejected': 1, 'other': 1}, value['event_counts'])
        self.assertEqual({'agy_tui_input_unsupported': 1}, value['error_codes'])
        self.assertEqual({'tui_supervisor': 1, 'native': 1}, value['runtime']['processes'])
        self.assertEqual({'stopped_json': 1}, value['runtime']['stages'])
        self.assertLess(len(json.dumps(value)), 2048)
        arguments = container.exec_run.call_args.args[0]
        compile(arguments[-1], '<固定诊断子进程>', 'exec')
        self.assertEqual('1001:1001', container.exec_run.call_args.kwargs['user'])

    def test_capture_failures_are_separate_and_do_not_export_exception_text(self) -> None:
        """采集失败分类有界且保持脱敏。@return 无。"""
        container = Mock()
        container.reload.side_effect = OSError('synthetic-private-path')
        container.logs.side_effect = OSError('synthetic-private-token')
        container.exec_run.return_value = SimpleNamespace(exit_code=0, output=b'x' * 8193)
        value = probe._failure_evidence(container, 'spawn_native', 1)
        self.assertEqual(['state', 'events', 'runtime'], value['capture_failed'])
        self.assertNotIn('synthetic-private', json.dumps(value))

    def test_original_failure_and_container_cleanup_survive_diagnostic_failure(self) -> None:
        """诊断故障不能覆盖原始异常或跳过容器清理。@return 无。"""
        import docker
        client, container = Mock(), Mock()
        client.containers.run.return_value = container
        original = ValueError('合成原始验证错误')
        container.attach_socket.side_effect = original
        with patch.object(docker, 'from_env', return_value=client), \
                patch.object(probe, '_failure_evidence', side_effect=OSError('合成采集失败')), \
                patch.object(probe.os, 'chown'), patch('sys.stderr', new_callable=io.StringIO):
            with self.assertRaises(ValueError) as caught:
                probe.native_probe('synthetic-image', image_package=True)
        self.assertIs(original, caught.exception)
        container.remove.assert_called_once_with(force=True)

    def test_logs_and_runtime_output_have_independent_budgets(self) -> None:
        """超量日志和损坏子进程输出保持有界摘要。@return 无。"""
        container = Mock()
        container.attrs = {'State': {}}
        container.logs.return_value = b'x' * 65536 + b'\n{"type":"supervisor_ready"}\n'
        container.exec_run.return_value = SimpleNamespace(exit_code=1, output=b'private-output')
        value = probe._failure_evidence(container, 'spawn_native', 1)
        self.assertEqual({'supervisor_ready': 1}, value['event_counts'])
        self.assertEqual(['runtime'], value['capture_failed'])
        self.assertLess(len(json.dumps(value)), 2048)

    def test_cleanup_failures_preserve_original_and_attempt_remaining_resources(self) -> None:
        """连接及容器清理异常后，临时状态和客户端仍收口。@return 无。"""
        import docker
        client, container, connection = Mock(), Mock(), Mock()
        client.containers.run.return_value = container
        container.attach_socket.return_value = connection
        original = ValueError('合成首错')
        connection._sock.settimeout.side_effect = original
        connection.close.side_effect = OSError('合成关闭失败')
        container.remove.side_effect = OSError('合成回收失败')
        with patch.object(docker, 'from_env', return_value=client), \
                patch.object(probe, '_failure_evidence', return_value={'event': 'agy-probe-failure'}), \
                patch.object(probe.os, 'chown'), \
                patch.object(probe.shutil, 'rmtree', wraps=probe.shutil.rmtree) as cleanup, \
                patch('sys.stderr', new_callable=io.StringIO) as output:
            with self.assertRaises(ValueError) as caught:
                probe.native_probe('synthetic-image', image_package=True)
        self.assertIs(original, caught.exception)
        cleanup.assert_called_once()
        client.close.assert_called_once()
        self.assertFalse(cleanup.call_args.args[0].exists())
        last = json.loads(output.getvalue().splitlines()[-1])
        self.assertEqual(['connection', 'container'], last['steps'])

    def test_client_connection_failure_still_removes_temporary_state(self) -> None:
        """Docker客户端建立失败时也回收已创建状态目录。@return 无。"""
        import docker
        original = OSError('合成客户端失败')
        with patch.object(docker, 'from_env', side_effect=original), \
                patch.object(probe.shutil, 'rmtree', wraps=probe.shutil.rmtree) as cleanup:
            with self.assertRaises(OSError) as caught:
                probe.native_probe('synthetic-image', image_package=True)
        self.assertIs(original, caught.exception)
        cleanup.assert_called_once()
        self.assertFalse(cleanup.call_args.args[0].exists())

    def test_image_wrapper_extracts_kernel_json_and_runtime_from_real_archive(self) -> None:
        """镜像入口脚本语法有效，且按单 V2 归档同时提取 kernel.json 与 agy_runtime。@return 无。"""
        wrapper = probe._image_wrapper()
        compile(wrapper, '<v2-image-wrapper>', 'exec')
        self.assertIn(f"kernel = {probe.V2_KERNEL!r}", wrapper)
        self.assertIn("prefix = kernel + '/'", wrapper)
        with tempfile.TemporaryDirectory() as temporary:
            archive = prepare_registration(REPO, Path(temporary))
            extracted = Path(temporary) / 'extracted'
            extracted.mkdir()
            prefix = probe.V2_KERNEL + '/'
            with tarfile.open(archive, 'r:gz') as packed:
                entries = [item for item in packed if item.name == probe.V2_KERNEL or item.name.startswith(prefix)]
                packed.extractall(extracted, members=entries, filter='data')
            self.assertTrue((extracted / probe.V2_KERNEL / 'kernel.json').is_file())
            self.assertTrue((extracted / probe.V2_KERNEL / 'agy_runtime/tui_supervisor.py').is_file())

    def test_probe_covers_v2_handshake_spawn_and_physical_shutdown_budgets(self) -> None:
        """核对 V2 能力握手、写前拒绝、真实原生子进程观测与慢退出收口。@return 无。"""
        import docker
        for crash in (False, True):
            with self.subTest(crash=crash):
                client, container, connection = Mock(), Mock(), Mock()
                client.containers.run.return_value = container
                container.attach_socket.return_value = connection
                ready_event = {
                    'type': 'supervisor_ready', 'backend': 'agy_tui', 'protocol_version': 2,
                    'source_sha256': CANDIDATE_161_SHA256, 'adapter_revision': probe.V2_KERNEL,
                    'agy_subagent_prompt_protocol': 1,
                    **{cap: True for cap in probe.REQUIRED_V2_CAPABILITIES},
                }
                events = [ready_event]
                submissions = []
                state_dir = {}

                def run_container(*args, **kwargs):
                    state_dir['root'] = Path(next(iter(kwargs['volumes'])))
                    return container

                client.containers.run.side_effect = run_container

                def transmit(raw):
                    value = json.loads(raw)
                    if value['type'] == 'status':
                        events.append({'type': 'status', 'request_id': value['request_id'], 'status': {
                            'state': 'ready', 'active': 0, 'workers': 0, 'retirable': True,
                            'max_workers': 1, 'source_sha256': CANDIDATE_161_SHA256, 'adapter_revision': probe.V2_KERNEL,
                        }})
                    elif value['type'] == 'submit':
                        validate_submission(value, {'account_id': 17, 'environment_id': 'synthetic-env', 'environment_generation': 2})
                        remaining = value['deadline_unix_ms'] / 1000 - time.time()
                        self.assertGreater(remaining, 90)
                        self.assertLessEqual(remaining, 120)
                        submissions.append(value)
                        if not value['body']:
                            events.append({'type': 'rejected', 'request_id': value['request_id'],
                                'code': 'agy_tui_input_unsupported', 'before_send': True})
                    elif value['type'] == 'shutdown':
                        stopped = state_dir['root'] / 'root/stopped.json'
                        stopped.parent.mkdir(parents=True, exist_ok=True)
                        stopped.write_text(json.dumps({
                            'schema_version': 1, 'account_id': 17,
                            'environment_id': 'synthetic-env', 'environment_generation': 2,
                        }))

                connection._sock.sendall.side_effect = transmit
                container.logs.side_effect = lambda **kwargs: b'\n'.join(json.dumps(event).encode() for event in events)
                observed = {'seconds': 0, 'kills': []}

                def exec_run(arguments, **kwargs):
                    if arguments[0] == 'kill':
                        observed['kills'].append(arguments)
                        return SimpleNamespace(exit_code=0, output=b'')
                    script = arguments[-1]
                    if 'any_agy_alive' not in script:
                        return SimpleNamespace(exit_code=0, output=json.dumps({'supervisor': [8], 'native': [26]}).encode())

                    def advance(seconds):
                        observed['seconds'] += seconds

                    def stat(self):
                        if observed['seconds'] >= 25:
                            raise FileNotFoundError
                        return '1 (synthetic) S 0'

                    output = io.StringIO()
                    with patch.object(probe.time, 'monotonic', side_effect=lambda: observed['seconds']), \
                            patch.object(probe.time, 'sleep', side_effect=advance), \
                            patch.object(Path, 'read_text', stat), \
                            patch.object(Path, 'iterdir', return_value=[]), \
                            patch('sys.stdout', output):
                        exec(compile(script, '<真实物理退出观察>', 'exec'), {})
                    return SimpleNamespace(exit_code=0, output=output.getvalue().encode())

                container.exec_run.side_effect = exec_run
                with patch.object(docker, 'from_env', return_value=client), patch.object(probe.os, 'chown'):
                    result = probe.native_probe('synthetic-image', crash=crash, image_package=True)
                self.assertEqual(2, len(submissions))
                self.assertEqual({}, submissions[0]['body'])
                self.assertIn('contents', submissions[1]['body'])
                self.assertTrue(result['passed'])
                self.assertEqual('v2_offline', result['evidence'])
                self.assertEqual(1, result['native_children_observed'])
                self.assertEqual(not crash, result['stopped_receipt'])
                self.assertTrue(result['terminated'])
                self.assertGreaterEqual(observed['seconds'], 25)
                if crash:
                    self.assertEqual([['kill', '-KILL', '8']], observed['kills'])
                else:
                    self.assertEqual([], observed['kills'])

    def test_probe_rejects_missing_or_false_credential_relay_and_prompt_write_events(self) -> None:
        """镜像缺失 tui_credential_relay=true 或出现 prompt_write 写入事件时，离线探针必须失败。@return 无。"""
        import docker
        base_ready = {
            'type': 'supervisor_ready', 'backend': 'agy_tui', 'protocol_version': 2,
            'source_sha256': CANDIDATE_161_SHA256, 'adapter_revision': probe.V2_KERNEL,
            'agy_subagent_prompt_protocol': 1,
            **{cap: True for cap in probe.REQUIRED_V2_CAPABILITIES},
        }
        for bad_relay in (False, None):
            with self.subTest(tui_credential_relay=bad_relay):
                client, container, connection = Mock(), Mock(), Mock()
                client.containers.run.return_value = container
                container.attach_socket.return_value = connection
                ready = dict(base_ready)
                if bad_relay is None:
                    ready.pop('tui_credential_relay')
                else:
                    ready['tui_credential_relay'] = False
                container.logs.return_value = (json.dumps(ready) + '\n').encode()
                with patch.object(docker, 'from_env', return_value=client), \
                        patch.object(probe, '_failure_evidence', return_value={'event': 'agy-probe-failure'}), \
                        patch.object(probe.os, 'chown'), patch('sys.stderr', new_callable=io.StringIO):
                    with self.assertRaisesRegex(ValueError, '就绪身份或能力声明失配'):
                        probe.native_probe('synthetic-image', image_package=True)
                container.remove.assert_called_once_with(force=True)

        # 观测到 V2 prompt_write 事件时，零模型提交门禁必须失败。
        client, container, connection = Mock(), Mock(), Mock()
        state_dir = {}

        def run_container(*args, **kwargs):
            state_dir['root'] = Path(next(iter(kwargs['volumes'])))
            return container

        client.containers.run.side_effect = run_container
        container.attach_socket.return_value = connection
        events = [base_ready]

        def transmit(raw):
            value = json.loads(raw)
            if value['type'] == 'status':
                events.append({'type': 'status', 'request_id': value['request_id'], 'status': {
                    'state': 'ready', 'active': 0, 'workers': 0, 'retirable': True,
                    'max_workers': 1, 'source_sha256': CANDIDATE_161_SHA256, 'adapter_revision': probe.V2_KERNEL,
                }})
            elif value['type'] == 'submit':
                if not value['body']:
                    events.append({'type': 'rejected', 'request_id': value['request_id'],
                        'code': 'agy_tui_input_unsupported', 'before_send': True})
                else:
                    events.append({'type': 'native_event', 'request_id': value['request_id'],
                        'event': {'type': 'prompt_write'}})
            elif value['type'] == 'shutdown':
                stopped = state_dir['root'] / 'root/stopped.json'
                stopped.parent.mkdir(parents=True, exist_ok=True)
                stopped.write_text(json.dumps({
                    'schema_version': 1, 'account_id': 17,
                    'environment_id': 'synthetic-env', 'environment_generation': 2,
                }))

        connection._sock.sendall.side_effect = transmit
        container.logs.side_effect = lambda **kwargs: b'\n'.join(json.dumps(event).encode() for event in events)

        def exec_run(arguments, **kwargs):
            if 'any_agy_alive' not in arguments[-1]:
                return SimpleNamespace(exit_code=0, output=json.dumps({'supervisor': [8], 'native': [26]}).encode())
            return SimpleNamespace(exit_code=0, output=json.dumps({'terminated': True}).encode())

        container.exec_run.side_effect = exec_run
        with patch.object(docker, 'from_env', return_value=client), \
                patch.object(probe, '_failure_evidence', return_value={'event': 'agy-probe-failure'}), \
                patch.object(probe.os, 'chown'), patch('sys.stderr', new_callable=io.StringIO):
            with self.assertRaisesRegex(ValueError, '零模型准备出现模型入口'):
                probe.native_probe('synthetic-image', image_package=True)
        container.remove.assert_called_once_with(force=True)
