"""核对候选预取只处理材料，保留节点运行和原准备记录。"""

import io
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from cluster_deployment import NodeImagePreparationError
from cluster_nodes import NodeConfiguration
from cluster_ssh import NodeSshError
from runtime_files import atomic_json
from system_update_prefetch import PrefetchCancelled, prefetch
import test_cluster_nodes


class PrefetchTests(unittest.TestCase):
    """使用真实登记库和SSH身份形状核对准备的写入边界。"""

    def setUp(self):
        """复用原节点库和合成主机密钥。@return 无。"""
        self.fixture = test_cluster_nodes.ClusterNodeTests(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.node = self.fixture.store.create('a' * 32, NodeConfiguration(**self.fixture.config))
        self.fixture.store.save_preparation(self.node['id'], self.node['revision'],
            {'state': 'prepared', 'release': 'original'})
        self.request = {'deployment': 'synthetic', 'operation_id': 'original-operation', 'epoch': 'original-epoch',
            'target_release': 'system-target', 'selection': {
                'control': {'release': 'target', 'reference': 'synthetic-control:target'},
                'account': {'release': 'target', 'reference': 'synthetic-account:target'}}}
        self.operation_path = self.fixture.root / 'operation/operation.json'
        self.operation = {key: self.request[key] for key in ('operation_id', 'epoch', 'target_release')}
        self.operation.update(phase='preparing')
        atomic_json(self.operation_path, self.operation)

    def test_cached_images_keep_original_node_release_and_never_prepare_roles(self):
        """预取回执记录目标材料，数据库继续表示原节点版本。@return 无。"""
        client = Mock()
        with patch('system_update_prefetch.from_env', return_value=client), \
                patch('system_update_prefetch.NodeDeployment.prefetch_images', return_value=(
                    'target', SimpleNamespace(id='control-id'), SimpleNamespace(id='account-id'))) as prepare:
            result = prefetch(self.request, self.fixture.root, self.fixture.root / 'prefetch', self.operation_path)
        self.assertEqual(prepare.call_count, 1)
        self.assertEqual(result['nodes'][0]['phase'], 'prepared')
        self.assertEqual(result['nodes'][0]['images'], {'control': 'control-id', 'account': 'account-id'})
        self.assertEqual(self.fixture.store.list()[1]['preparation']['release'], 'original')
        self.assertFalse(client.containers.method_calls)
        self.assertEqual(result['operation_id'], self.request['operation_id'])

    def test_unreachable_node_keeps_original_service_and_returns_retryable_material_state(self):
        """SSH失联只返回该节点等待，原运行版本和角色保持可核对。@return 无。"""
        with patch('system_update_prefetch.from_env', return_value=Mock()), \
                patch('system_update_prefetch.NodeDeployment.prefetch_images', side_effect=NodeSshError('connection_failed')):
            result = prefetch(self.request, self.fixture.root, self.fixture.root / 'prefetch', self.operation_path)
        self.assertEqual(result['nodes'][0]['phase'], 'waiting')
        self.assertNotIn('images', result['nodes'][0])
        self.assertEqual(self.fixture.store.list()[1]['preparation']['release'], 'original')

    def test_authentication_and_host_identity_errors_remain_failed(self):
        """认证及主机身份错误独立展示，保留原版本且明确准备失败。@return 无。"""
        for reason in ('host_key_mismatch', 'authentication_failed'):
            with self.subTest(reason=reason), patch('system_update_prefetch.from_env', return_value=Mock()), \
                    patch('system_update_prefetch.NodeDeployment.prefetch_images', side_effect=NodeSshError(reason)):
                result = prefetch(self.request, self.fixture.root, self.fixture.root / 'prefetch', self.operation_path)
            self.assertEqual(result['nodes'][0]['phase'], 'failed')
            self.assertEqual(result['nodes'][0]['preparation']['reason_code'], reason)

    def test_atomic_revocation_prevents_late_start_and_new_node_io(self):
        """宿主替换较大操作记录后，迟到入口及后续节点均读取新撤销事实。@return 无。"""
        self.operation['environment_results'] = {'synthetic': 'x' * (256 * 1024)}
        atomic_json(self.operation_path, self.operation)
        with patch('system_update_prefetch.from_env', return_value=Mock()), \
                patch('system_update_prefetch.NodeDeployment.prefetch_images') as prepare:
            def revoke(_node, **_kwargs):
                """模拟第一路材料完成期间由宿主原子撤销。@param _node 节点。@return 合成材料。"""
                atomic_json(self.operation_path, {**self.operation, 'node_prefetch_cancelled': True})
                return 'target', SimpleNamespace(id='control-id'), SimpleNamespace(id='account-id')

            prepare.side_effect = revoke
            with self.assertRaises(PrefetchCancelled):
                prefetch(self.request, self.fixture.root, self.fixture.root / 'prefetch', self.operation_path)
            prepare.reset_mock()
            with self.assertRaises(PrefetchCancelled):
                prefetch(self.request, self.fixture.root, self.fixture.root / 'prefetch', self.operation_path)
            prepare.assert_not_called()

    def test_operation_epoch_change_rejects_material_before_connection(self):
        """原维护代次改变时拒绝沿旧请求连接节点。@return 无。"""
        atomic_json(self.operation_path, {**self.operation, 'epoch': 'different-epoch'})
        with patch('system_update_prefetch.from_env') as client, self.assertRaises(ValueError):
            prefetch(self.request, self.fixture.root, self.fixture.root / 'prefetch', self.operation_path)
        client.assert_not_called()

    def test_partial_prefetch_keeps_first_role_evidence(self):
        """第二角色失败时，第一角色的写前记录和实际镜像已独立落盘。@return 无。"""
        from system_update_image_records import image_record
        records = self.fixture.root / 'prefetch-records'
        records.mkdir(mode=0o700)
        image = image_record('control', {'release': 'ci-123-1', 'revision': 'a' * 40,
            'reference': 'ghcr.io/silentflower/vibebench-v3-control:v3-ci-123-1',
            'config_digest': 'sha256:' + 'b' * 64, 'registry_digest': 'sha256:' + 'c' * 64})

        def prepare(_node, *, record, selection, progress=None):
            record(image, False)
            data = json.loads((records / self.node['node_key'] / 'control.json').read_text())
            self.assertIsNone(data['image']['image_id'])
            self.assertEqual(self.request['operation_id'], data['operation_id'])
            self.assertEqual(self.node['revision'], data['node_revision'])
            record({**image, 'image_id': image['config_digest']}, False)
            raise NodeImagePreparationError('合成的第二角色失败')
        with patch('system_update_prefetch.from_env', return_value=Mock()), \
                patch('system_update_prefetch.NodeDeployment.prefetch_images', side_effect=prepare):
            result = prefetch(self.request, self.fixture.root, self.fixture.root / 'prefetch', self.operation_path, records=records)
        self.assertEqual('failed', result['nodes'][0]['phase'])
        receipt = json.loads((records / self.node['node_key'] / 'control.json').read_text())
        self.assertEqual(image['config_digest'], receipt['image']['image_id'])
        self.assertFalse((records / self.node['node_key'] / 'account.json').exists())

    def test_prepared_phase_runs_background_prefetch_and_emits_sanitized_ndjson(self):
        """中央进入 prepared 后仍允许后台预取，并在 stderr 输出脱敏 NDJSON 进度。@return 无。"""
        atomic_json(self.operation_path, {**self.operation, 'phase': 'prepared'})
        stderr = io.StringIO()

        def fake_prefetch(_node, *, progress=None, **_kwargs):
            if progress is not None:
                progress({'role': 'control', 'phase': 'pulling', 'strategy': 'registry'})
                progress({'role': 'control', 'phase': 'ready', 'strategy': 'registry', 'duration_ms': 420})
            return 'target', SimpleNamespace(id='control-id'), SimpleNamespace(id='account-id')

        with patch('system_update_prefetch.from_env', return_value=Mock()), \
                patch('system_update_prefetch.sys.stderr', stderr), \
                patch('system_update_prefetch.NodeDeployment.prefetch_images', side_effect=fake_prefetch):
            result = prefetch(self.request, self.fixture.root, self.fixture.root / 'prefetch', self.operation_path)
        self.assertEqual(result['nodes'][0]['phase'], 'prepared')
        lines = [json.loads(line) for line in stderr.getvalue().splitlines() if line.strip()]
        self.assertEqual([item['phase'] for item in lines], ['starting', 'pulling', 'ready', 'ready'])
        self.assertEqual(lines[2]['strategy'], 'registry')
        self.assertEqual(lines[2]['duration_ms'], 420)
        self.assertNotIn(self.fixture.config['host'], stderr.getvalue())
