"""原管理HTTP经真实Node Actor、双SQLite和原快照读取器的路由回归。"""
import hashlib
import json
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi import HTTPException

import main
import test_cluster_owner_runner as owner_fixture
from cluster_environment_control import RemoteEnvironmentControl
from cluster_environment_management import EnvironmentReference, _ConfigurationLease, environment_management
from cluster_execution_grants import ExecutionLeaseProof
from cluster_ssh import SshNode
from cluster_synchronization import NodeSynchronization
from runtime_files import atomic_json


class RemoteEnvironmentTests(unittest.TestCase):
    """中央仅登记归属，实际资源与文件操作留在所属Node。"""

    def setUp(self) -> None:
        """复用已归属账号、真实Actor及原Gateway门禁夹具。:return: None。"""
        self.fixture = owner_fixture.RemoteOwnerTests(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.node = self.fixture.root, self.fixture.node
        with self.node.executor.database() as connection:
            connection.execute('UPDATE account_environments SET isolation_version=2 WHERE account_id=1')
        original = self.root.gateway._request.side_effect
        def gateway(method, path, payload=None):
            """原所有权夹具补齐停止预热的管理响应。:return: 原管理结果。"""
            if path.endswith('/native-preparation?cancel=true'):
                return {'ok': True}
            value = original(method, path, payload)
            if path.endswith('/lease') and method == 'POST' and payload['operation'] in ('prepare', 'claim'):
                self.fixture.gateway_lease['phase'] = 'claimed' if payload['operation'] == 'claim' else 'prepared'
                if payload['operation'] == 'claim':
                    self.fixture.gateway_lease['expires_at'] += 1
            return value
        self.root.gateway._request.side_effect = gateway
        self.control = RemoteEnvironmentControl(self.fixture.sessions.service, self.root.runtime,
            self.root.gateway, main._quota_identity)

    def test_original_http_cpu_uses_node_and_paused_admin_remains_available(self) -> None:
        """原HTTP读取和修改送到暂停Node，中央HOME保持独立。:return: None。"""
        with main.get_db() as connection:
            connection.execute('UPDATE cluster_nodes SET enabled=0 WHERE id=?', (self.fixture.node_id,))
        expected = {'generation': self.node.row['generation'], 'revision': 'a' * 64, 'roles': []}
        with patch.object(self.root.runtime, '_root', side_effect=AssertionError('禁止中央HOME')), \
                patch('cluster_environment_management.read_resources', return_value=expected) as reader, \
                patch('cluster_environment_management.set_resources', return_value=expected) as setter:
            self.assertEqual(expected, main.v3_cpu_resources(self.node.row['environment_id']))
            self.assertIs(self.node.runtime, reader.call_args.args[0])
            body = main.CpuResourceOperation(expected_generation=self.node.row['generation'],
                expected_revision='a' * 64, cpus={'cli': 1.5})
            self.assertEqual(expected, main.v3_set_cpu_resources(self.node.row['environment_id'], body))
            self.assertIs(self.node.runtime, setter.call_args.args[0])
        self.assertIn('environment-cpu-read', self.fixture.calls)
        self.assertIn('environment-cpu-set', self.fixture.calls)

    def test_original_private_capture_preserves_large_snapshot_and_missing_state(self) -> None:
        """原文件读取器返回超过旧256KiB预算的同账号快照。:return: None。"""
        attempt = str(uuid4())
        value = {'schema_version': 1, 'stage': 'cc_prepared', 'account_id': 7, 'attempt_id': attempt,
            'captured_at_ms': int(time.time() * 1000), 'headers': [], 'body': 'x' * (300 * 1024)}
        path = self.node.runtime._root(self.node.row) / 'flows/api/cc-prepared' / (attempt + '.json')
        atomic_json(path, value)
        with patch.object(self.root.runtime, '_root', side_effect=AssertionError('禁止中央HOME')):
            result = self.control.call(self.root.row, 'environment-capture-read', {'attempt_id': attempt})
            self.assertEqual(value, result['snapshot'])
            result = self.control.call(self.root.row, 'environment-capture-read', {'attempt_id': str(uuid4())})
            self.assertEqual({'state': 'missing'}, result)

    def test_original_settings_receive_node_runtime_and_owned_lease(self) -> None:
        """实际配置动作使用同一中央真实门禁，回执镜像Node指纹。:return: None。"""
        original_gateway = self.node.runtime.gateway
        def apply(runtime, row, account, enabled, generation, revision, **keywords):
            self.assertIs(self.node.runtime, runtime)
            self.assertEqual(7, account['cc2api_account_id'])
            facade = keywords['lease_gateway']
            self.assertIsInstance(facade, _ConfigurationLease)
            path = '/admin/runtime/accounts/7/lease'
            prepared = facade._request('POST', path, {'operation': 'prepare', 'owner': keywords['lease_owner']})
            self.assertEqual({key: value for key, value in self.fixture.gateway_lease.items() if key != 'phase'}, prepared['lease'])
            fingerprint = json.loads(row['fingerprint_json'])
            runtime._update(row, fingerprint_json=json.dumps({**fingerprint, 'native_capture_enabled': enabled}))
            return {'enabled': enabled}
        with patch('cluster_environment_management.set_capture_settings', side_effect=apply):
            result = self.control.call(self.root.row, 'environment-capture-set',
                {'expected_generation': self.node.row['generation'], 'expected_revision': 'a' * 64, 'enabled': False})
        self.assertEqual({'enabled': False}, result)
        self.assertIs(original_gateway, self.node.runtime.gateway)
        self.assertIsNone(self.fixture.gateway_lease)
        with main.get_db() as connection:
            row = connection.execute('SELECT fingerprint_json FROM account_environments WHERE account_id=1').fetchone()
        self.assertFalse(json.loads(row[0])['native_capture_enabled'])

    def test_unknown_response_preserves_gate_until_actual_stop_reconciliation(self) -> None:
        """Node停止后响应丢失，实际重读及显式停止对账后才释放原门禁。:return: None。"""
        self.fixture.loss = 'environment-maintenance'
        with self.assertRaises(ConnectionError):
            self.control.call(self.root.row, 'environment-maintenance', {'operation': 'stop'})
        self.assertIsNotNone(self.fixture.gateway_lease)
        with patch('cluster_environment_management.read_resources', return_value={'ok': True}):
            self.control.call(self.root.row, 'environment-cpu-read')
        with main.get_db() as connection:
            self.assertEqual('stopped', connection.execute('SELECT state FROM account_environments WHERE account_id=1').fetchone()[0])
        self.fixture.gateway_lease['expires_at'] = int(time.time()) - 1
        self.control.call(self.root.row, 'environment-maintenance', {'operation': 'reconcile'})
        self.assertIsNone(self.fixture.gateway_lease)

    def test_work_stop_recovers_its_lost_receipt_without_stopping_twice(self) -> None:
        """整体停机回执丢失后按同一许可重读，保留角色并允许重新启用。@return 无。"""
        with self.node.executor.database() as connection:
            connection.execute("UPDATE account_environments SET state='ready' WHERE account_id=1")
        operation = uuid4().hex
        self.fixture.loss = 'environment-maintenance'
        with self.assertRaises(ConnectionError):
            self.control.call(self.root.row, 'environment-maintenance', {'operation': 'stop'}, work_stop=operation)
        lease = self.fixture.gateway_lease
        self.assertIsNotNone(lease)
        with self.assertRaises(main.RuntimeBusy):
            self.control.call(self.root.row, 'environment-maintenance', {'operation': 'stop'},
                work_stop=uuid4().hex, recover_only=True)
        self.assertEqual(lease, self.fixture.gateway_lease)
        self.control.call(self.root.row, 'environment-maintenance', {'operation': 'stop'},
            work_stop=operation, recover_only=True)
        self.assertIsNone(self.fixture.gateway_lease)
        self.node.runtime._stop_environment.assert_called_once()
        self.assertFalse(self.node.runtime._stop_environment.call_args.kwargs['remove'])
        self.control.call(self.root.row, 'environment-maintenance', {'operation': 'stop'}, work_stop=operation)
        self.node.runtime._stop_environment.assert_called_once()

    def test_work_stop_rechecks_expired_lease_without_removing_roles(self) -> None:
        """中断后节点重试只对账原许可，过期时保留账号角色。@return 无。"""
        with self.node.executor.database() as connection:
            connection.execute("UPDATE account_environments SET state='ready' WHERE account_id=1")
        operation = uuid4().hex
        with patch.object(self.node.runtime, '_stop_environment', side_effect=ValueError('模拟停机中断')):
            with self.assertRaises(ValueError):
                self.control.call(self.root.row, 'environment-maintenance', {'operation': 'stop'}, work_stop=operation)
        self.fixture.gateway_lease['expires_at'] = int(time.time()) - 1
        self.control.call(self.root.row, 'environment-maintenance', {'operation': 'stop'}, work_stop=operation)
        self.assertIsNone(self.fixture.gateway_lease)
        self.node.runtime._stop_environment.assert_called_once()
        self.assertFalse(self.node.runtime._stop_environment.call_args.kwargs['remove'])

    def test_reenabled_before_stop_never_acquires_a_new_stop_lease(self) -> None:
        """若停止尚未到达，重新启用核对完绑定即退出。@return 无。"""
        with self.node.executor.database() as connection:
            connection.execute("UPDATE account_environments SET state='ready' WHERE account_id=1")
        self.control.call(self.root.row, 'environment-maintenance', {'operation': 'stop'},
            work_stop=uuid4().hex, recover_only=True)
        self.assertIsNone(self.fixture.gateway_lease)
        self.assertNotIn('environment-maintenance', self.fixture.calls)
        self.node.runtime._stop_environment.assert_not_called()

    def test_reenabled_after_lost_dispatch_rejects_old_command_without_restarting(self) -> None:
        """许可已领但停机发送前断流，过期后节点保留仍在运行的原角色，拒绝迟到命令。@return 无。"""
        with self.node.executor.database() as connection:
            connection.execute("UPDATE account_environments SET state='ready' WHERE account_id=1")
        stop_id = uuid4().hex
        delayed = []
        rpc = self.control._rpc

        def disconnect(context, request, operation):
            if operation == 'environment-maintenance':
                delayed.append(request)
                raise ConnectionError('发送前断流')
            return rpc(context, request, operation)

        with patch.object(self.control, '_rpc', side_effect=disconnect), self.assertRaises(ConnectionError):
            self.control.call(self.root.row, 'environment-maintenance', {'operation': 'stop'}, work_stop=stop_id)
        with self.assertRaises(main.RuntimeBusy):
            self.control.call(self.root.row, 'environment-maintenance', {'operation': 'stop'},
                work_stop=stop_id, recover_only=True)
        with patch('time.time', return_value=delayed[0].lease.expires_at + 1), \
                patch.object(self.node.runtime, 'role_status', return_value={
                    'network': 'running', 'sender': 'running', 'cli': 'running'}):
            result = self.control.call(self.root.row, 'environment-maintenance', {'operation': 'stop'},
                work_stop=stop_id, recover_only=True)
            self.assertEqual({'ok': True, 'running': True}, result)
            with self.assertRaisesRegex(ValueError, '已到期'):
                environment_management(self.node.executor, delayed[0], 'environment-maintenance')
        self.assertIsNone(self.fixture.gateway_lease)
        self.node.runtime._stop_environment.assert_not_called()

    def test_remote_stop_preserves_busy_without_accepting_other_errors(self) -> None:
        """只把节点明确返回的临时占用交给后台等待，普通拒绝仍要求核对。@return 无。"""
        node = Mock()
        for kind, expected in (('RuntimeBusy', main.RuntimeBusy), ('ValueError', ValueError)):
            node._command.return_value = json.dumps({'ok': False, 'error_type': kind}).encode()
            with self.assertRaises(ValueError) as caught:
                SshNode._execute_environment(node, 'flower2api-node-' + 'a' * 24, {}, 'environment-maintenance')
            self.assertIs(expected, type(caught.exception))

    def test_draining_finishes_only_matching_interrupted_work_stop(self) -> None:
        """停机回执丢失时紧接着升级，排空方可继续核对原许可，避免两边互等。@return 无。"""
        with self.node.executor.database() as connection:
            connection.execute("UPDATE account_environments SET state='ready' WHERE account_id=1")
        stop_id = uuid4().hex
        self.fixture.loss = 'environment-maintenance'
        with self.assertRaises(ConnectionError):
            self.control.call(self.root.row, 'environment-maintenance', {'operation': 'stop'}, work_stop=stop_id)
        service = self.fixture.sessions.service
        sync = NodeSynchronization(service, self.root.runtime, self.root.gateway, main._quota_identity)
        self.addCleanup(sync.close)
        node = service.store.get(self.fixture.node_id)
        with main.get_db() as connection:
            connection.execute("INSERT INTO app_settings(key,value,updated_at) VALUES('account_work_control:1',?,0)",
                (json.dumps({'id': stop_id, 'stop_id': stop_id, 'enabled': False,
                    'phase': 'reconcile', 'gateway_account_id': 7}),))
        sync.status(node['id'], node['revision'], 'draining', current_release='synthetic')
        account = {**self.root.account(), 'assignment_revision': service.store.assignment(1)['revision']}
        job = {'node_id': node['id'], 'node_key': node['node_key'], 'revision': node['revision'], 'phase': 'draining',
            'config_sha256': hashlib.sha256(node['config_json'].encode()).hexdigest(), 'old_release': 'synthetic',
            'accounts': [{'account': account, 'environment': self.root.row}]}
        holder = self.fixture.gateway_lease
        self.assertFalse(sync._finish_work_stop(account, job, {**holder, 'owner': 'maintenance:' + 'a' * 32}))
        self.assertEqual(holder, self.fixture.gateway_lease)
        with self.assertRaisesRegex(ValueError, '排空操作'):
            sync._finish_work_stop(account, {**job, 'revision': job['revision'] + 1}, holder)
        self.assertEqual(holder, self.fixture.gateway_lease)
        self.assertTrue(sync._finish_work_stop(account, job, holder))
        self.assertIsNone(self.fixture.gateway_lease)
        self.node.runtime._stop_environment.assert_called_once()

    def test_stale_generation_rejected_before_node_mutation(self) -> None:
        """实际代次变化后旧页面修改保持冲突。:return: None。"""
        with patch('cluster_environment_management.set_resources') as setter:
            with self.assertRaisesRegex(ValueError, '代次已变化'):
                self.control.call(self.root.row, 'environment-cpu-set',
                    {'expected_generation': self.node.row['generation'] - 1, 'expected_revision': 'a' * 64, 'cpus': {'cli': 1}})
            setter.assert_not_called()

    def test_original_maintenance_rejects_stale_generation_before_node_stop(self) -> None:
        """原公共入口透传页面代次，过期请求在租约与实际停止前被拒绝。@return 无。"""
        with patch.object(self.node.runtime, '_stop_environment') as stop:
            with self.assertRaises(HTTPException) as error:
                main.v3_environment_maintenance(self.node.row['environment_id'],
                    {'operation': 'stop', 'expected_generation': self.node.row['generation'] - 1})
            self.assertEqual(409, error.exception.status_code)
            stop.assert_not_called()
        self.assertNotIn('environment-maintenance', self.fixture.calls)
        self.assertIsNone(self.fixture.gateway_lease)

    def test_wrong_binding_rejected_before_node_read(self) -> None:
        """实际Node的绑定变化使原位置请求失效。:return: None。"""
        context = self.control._context(1, self.node.row['environment_id'])
        request = EnvironmentReference(**context[0].model_dump(), generation=self.node.row['generation'])
        with self.node.executor.database() as connection:
            connection.execute('UPDATE accounts SET cc2api_account_id=NULL WHERE id=1')
        with patch('cluster_environment_management.read_resources') as reader:
            with self.assertRaisesRegex(ValueError, '绑定已变化'):
                environment_management(self.node.executor, request, 'environment-cpu-read')
            reader.assert_not_called()

    def test_malformed_result_does_not_advance_central_generation(self) -> None:
        """Node回执正文损坏时，较新代次也不能先写进中央镜像。:return: None。"""
        context = self.control._context(1, self.node.row['environment_id'])
        with self.node.executor.database() as connection:
            actual = dict(connection.execute('SELECT * FROM account_environments WHERE account_id=1').fetchone())
        actual['generation'] += 1
        value = {'protocol': 1, 'node_key': context[0].node_key,
            'location': context[0].model_dump(exclude={'gateway_account_id'}), 'environment': actual, 'result': []}
        remote = Mock()
        remote.execution_environment.return_value = value
        with patch.object(self.fixture.sessions.service, 'connection', return_value=remote):
            with self.assertRaisesRegex(ValueError, '结果需要核对'):
                self.control._rpc(context, context[0], 'environment-state')
        with main.get_db() as connection:
            generation = connection.execute('SELECT generation FROM account_environments WHERE account_id=1').fetchone()[0]
        self.assertEqual(context[2]['generation'], generation)

    def test_expired_recovery_keeps_lease_until_real_stop_confirmed(self) -> None:
        """过期门禁只在实际停止确认之后收口，Node失败仍保持原门禁。:return: None。"""
        proof = {'owner': 'maintenance:' + 'a' * 32, 'generation': 'original-expired',
            'expires_at': int(time.time()) - 1, 'exclusive': True, 'shared_cli': False}
        self.fixture.gateway_lease = proof
        with patch.object(self.node.runtime, '_stop_environment', side_effect=ValueError('合成停止失败')):
            with self.assertRaises(ValueError):
                self.control.call(self.root.row, 'environment-maintenance', {'operation': 'reconcile'})
        self.assertEqual(proof, self.fixture.gateway_lease)
        self.control.call(self.root.row, 'environment-maintenance', {'operation': 'reconcile'})
        self.assertIsNone(self.fixture.gateway_lease)

    def test_prepare_response_loss_recovers_exact_owner(self) -> None:
        """中央门禁准备成功后响应丢失，按本次来源回查并释放。:return: None。"""
        original = self.root.gateway._request.side_effect
        def gateway(method, path, payload=None):
            value = original(method, path, payload)
            if path.endswith('/lease') and method == 'POST' and payload['operation'] == 'prepare':
                raise ConnectionError('合成准备响应丢失')
            return value
        self.root.gateway._request.side_effect = gateway
        with self.assertRaises(ConnectionError):
            self.control.call(self.root.row, 'environment-maintenance', {'operation': 'rebuild'})
        self.assertIsNone(self.fixture.gateway_lease)

    def test_expired_configuration_claim_rejected_and_cleanup_remains_available(self) -> None:
        """到期许可拒绝开始配置，原来源仍能释放本次借用。:return: None。"""
        proof = ExecutionLeaseProof(owner='capture:' + 'a' * 32, generation='original',
            expires_at=int(time.time()) - 1, exclusive=True, shared_cli=False)
        facade = _ConfigurationLease(7, proof)
        with self.assertRaisesRegex(ValueError, '到期'):
            facade._request('POST', '/admin/runtime/accounts/7/lease', {'operation': 'prepare', 'owner': proof.owner})
        self.assertEqual({'ok': True}, facade._request('POST', '/admin/runtime/accounts/7/lease',
            {'operation': 'release', 'owner': proof.owner, 'generation': proof.generation}))

    def test_permit_clock_skew_and_expiry_boundary_raise_busy_for_retry(self) -> None:
        """节点与中央时钟偏差或跨越到期临界时返回 RuntimeBusy，非法门禁范围仍按 ValueError 拒绝。@return 无。"""
        from cluster_environment_management import _permit

        now = int(time.time())
        # recovering=True 但节点时钟落后于中央（按节点时钟尚未过期）应返回 RuntimeBusy。
        skewed = ExecutionLeaseProof(owner='maintenance:' + 'b' * 32, generation='g1',
            expires_at=now + 2, exclusive=True, shared_cli=False)
        with self.assertRaises(main.RuntimeBusy):
            _permit(skewed, recovering=True)
        # recovering=False 在传输途中刚越过到期边界也应返回 RuntimeBusy，继续拒绝旧停机但允许重试。
        expired = ExecutionLeaseProof(owner='maintenance:' + 'c' * 32, generation='g2',
            expires_at=now - 1, exclusive=True, shared_cli=False)
        with self.assertRaises(main.RuntimeBusy):
            _permit(expired, recovering=False)
        # 范围非法或超长有效期仍抛出普通 ValueError（不可重试）。
        for invalid in (
            ExecutionLeaseProof(owner='maintenance:' + 'd' * 32, generation='g3',
                expires_at=now + 10, exclusive=False, shared_cli=False),
            ExecutionLeaseProof(owner='maintenance:' + 'e' * 32, generation='g4',
                expires_at=now + 120, exclusive=True, shared_cli=False),
        ):
            with self.assertRaises(ValueError) as caught:
                _permit(invalid, recovering=False)
            self.assertIs(ValueError, type(caught.exception))

