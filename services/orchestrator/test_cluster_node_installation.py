"""验证后台节点安装的真实HTTP、SQLite状态与更新活动生命周期。"""
import threading
import time
import unittest
import uuid
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from cluster_api import cluster_router
from cluster_nodes import NodeCreate
from cluster_service import ClusterService
from cluster_ssh import NodeSshError
from runtime_files import atomic_json
from system_update_gate import DeploymentGate
import test_cluster_nodes


class NodeInstallationTests(unittest.TestCase):
    """使用合成安装器阻塞长IO，核对HTTP立即返回和门禁持续保护。"""

    def setUp(self) -> None:
        """建立隔离节点、安装器和真实维护门禁。:return: None。"""
        self.fixture = test_cluster_nodes.ClusterNodeTests(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.service = self.fixture.service
        self.node = self.service.register(NodeCreate(**self.fixture.config, private_key=self.fixture.key.read_text()))
        self.installer = Mock()
        self.installer.release = 'synthetic'
        self.installer.prepare.return_value = {'state': 'prepared', 'release': 'synthetic', 'protocol': 1}
        self.gate = DeploymentGate(self.fixture.root / 'gate', 'synthetic')
        self.gate_path = self.fixture.root / 'gate' / 'admission.json'
        self.gate_record = {'schema_version': 1, 'deployment': 'synthetic', 'operation_id': None,
            'epoch': str(uuid.uuid4()), 'phase': 'idle', 'target_release': None,
            'revision': str(uuid.uuid4()), 'created_at': time.time()}
        atomic_json(self.gate_path, self.gate_record)
        for context in [patch('cluster_service.NodeDeployment', return_value=self.installer),
                patch('cluster_service.UPDATE_GATE', self.gate)]:
            context.start()
            self.addCleanup(context.stop)
        app = FastAPI()
        app.include_router(cluster_router(lambda: self.service))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.path = f"/api/nodes/{self.node['id']}/prepare"

    def settled(self) -> dict:
        """等待合成作业收口，再读取实际公开状态。:return: 节点投影。"""
        deadline = time.monotonic() + 3
        while True:
            with self.service.lock:
                running = bool(self.service.install_workers)
            if not running:
                return next(row for row in self.client.get('/api/nodes').json()['items'] if row['id'] == self.node['id'])
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

    def test_returns_202_deduplicates_and_keeps_gate_until_finished(self) -> None:
        """浏览器离开后后台仍有门禁，重复提交复用原安装，维护期拒绝新安装。:return: None。"""
        entered, released = threading.Event(), threading.Event()
        self.addCleanup(released.set)
        def install(*args):
            entered.set()
            if not released.wait(3):
                raise RuntimeError('合成安装未释放')
            return {'state': 'prepared', 'release': 'synthetic', 'protocol': 1}
        self.installer.prepare.side_effect = install
        response = self.client.post(self.path, json={'revision': 1})
        self.assertEqual(202, response.status_code)
        self.assertEqual('preparing', response.json()['preparation']['state'])
        self.assertTrue(entered.wait(1))
        self.assertGreater(self.gate.state()['active'], 0)
        repeated = self.client.post(self.path, json={'revision': 1})
        self.assertEqual(202, repeated.status_code)
        self.assertEqual(1, self.installer.prepare.call_count)
        self.assertEqual(409, self.client.request('DELETE', f"/api/nodes/{self.node['id']}", json={'revision': 1}).status_code)
        self.assertEqual(409, self.client.post(self.path, json={'revision': 2}).status_code)
        self.gate_record.update(phase='blocked', operation_id=str(uuid.uuid4()))
        atomic_json(self.gate_path, self.gate_record)
        released.set()
        self.assertEqual('prepared', self.settled()['preparation']['state'])
        self.assertEqual(0, self.gate.state()['active'])
        self.assertEqual(409, self.client.post(self.path, json={'revision': 1}).status_code)
        self.assertEqual(1, self.installer.prepare.call_count)

    def test_failure_is_public_and_releases_for_retry(self) -> None:
        """安装失败写入脱敏状态，原锁与门禁释放后可明确重试。:return: None。"""
        self.installer.prepare.side_effect = ValueError('PRIVATE_INSTALL_CANARY')
        with self.assertLogs('cluster_service', 'WARNING') as logs:
            self.assertEqual(202, self.client.post(self.path, json={'revision': 1}).status_code)
            failed = self.settled()
        self.assertEqual('failed', failed['preparation']['state'])
        self.assertNotIn('PRIVATE_INSTALL_CANARY', str(failed))
        self.assertIn(f"节点 {self.node['id']} 安装版本 1 失败 error_type=ValueError cause_type=None failures=1 retry_in=60s "
            f"reason={failed['preparation']['reason']}", logs.output[0])
        self.assertNotIn('PRIVATE_INSTALL_CANARY', '\n'.join(logs.output))
        self.assertEqual(0, self.gate.state()['active'])
        self.installer.prepare.side_effect = None
        self.assertEqual(202, self.client.post(self.path, json={'revision': 1}).status_code)
        self.assertEqual('prepared', self.settled()['preparation']['state'])

    def test_automatic_install_backoff_resets_after_success_and_manual_retry(self) -> None:
        """自动失败指数退避，安装成功和显式重试都开始新一轮计数。:return: 无。"""
        failure = ValueError('合成安装失败')
        self.installer.prepare.side_effect = failure

        def attempt(*, automatic=True):
            self.service.prepare_node(self.node['id'], 1, automatic=automatic)
            return self.settled()['preparation']

        with patch('cluster_service.time') as clock, self.assertLogs('cluster_service', 'WARNING'):
            now = clock.time.return_value = 1000
            for delay in (60, 120, 240, 300, 300):
                with self.subTest(delay=delay):
                    self.assertEqual(now + delay, attempt()['retry_at'])
            self.installer.prepare.side_effect = None
            self.assertEqual('prepared', attempt()['state'])
            self.installer.prepare.side_effect = failure
            self.assertEqual(now + 60, attempt()['retry_at'])
            self.assertEqual(now + 120, attempt()['retry_at'])
            self.assertEqual(now + 60, attempt(automatic=False)['retry_at'])
            self.assertEqual(now + 120, attempt()['retry_at'])

    def test_install_failure_resets_original_docker_tunnel_before_recovery(self) -> None:
        """先关闭旧连接池并失效原进程，再尝试恢复且只记录异常类型。:return: 无。"""
        node_id = self.node['id']
        node = self.service.nodes[node_id]
        client = self.service.docker_clients[node_id] = Mock()
        self.service.synchronization = synchronization = Mock()

        def install(*args, **kwargs):
            raise ValueError('PRIVATE_INSTALL_CANARY') from RuntimeError('PRIVATE_CAUSE_CANARY')

        def recover(target):
            self.assertEqual(node_id, target)
            self.assertNotIn(node_id, self.service.docker_clients)
            client.close.assert_called_once_with()
            invalidate.assert_called_once_with('docker', pid=701)
            raise TimeoutError('PRIVATE_RECOVERY_CANARY')

        synchronization.install.side_effect = install
        synchronization.recover_original.side_effect = recover
        with patch.object(node, 'tunnel_pid', return_value=701) as pid, patch.object(node, 'invalidate_tunnel') as invalidate, \
                self.assertLogs('cluster_service', 'WARNING') as logs:
            self.service.prepare_node(node_id, 1, automatic=True)
            self.assertEqual('failed', self.settled()['preparation']['state'])

        pid.assert_called_once_with('docker')
        self.assertIn(f'节点 {node_id} 安装失败后恢复原组件未完成 revision=1 error_type=TimeoutError', logs.output[0])
        self.assertIn('frames=', logs.output[0])
        self.assertIn('test_cluster_node_installation.py:', logs.output[0])
        self.assertIn('error_type=ValueError cause_type=RuntimeError failures=1 retry_in=60s', logs.output[1])
        self.assertIn('frames=', logs.output[1])
        self.assertIn('cause_frames=', logs.output[1])
        self.assertIn('test_cluster_node_installation.py:', logs.output[1])
        self.assertNotIn('PRIVATE_', '\n'.join(logs.output))

    def test_ssh_failure_logs_reason_and_resets_started_tunnel(self) -> None:
        """SSH 暂不可达沿固定时间重试，并清理安装期间建立的隧道。:return: 无。"""
        node_id = self.node['id']
        node = self.service.nodes[node_id]
        client = self.service.docker_clients[node_id] = Mock()
        self.installer.prepare.side_effect = NodeSshError('timeout')
        with patch.object(node, 'tunnel_pid', side_effect=(None, 702)), patch.object(node, 'invalidate_tunnel') as invalidate, \
                patch('cluster_service.time') as clock, self.assertLogs('cluster_service', 'WARNING') as logs:
            clock.time.return_value = 1000
            self.service.prepare_node(node_id, 1, automatic=True)
            preparation = self.settled()['preparation']

        self.assertEqual('waiting', preparation['phase'])
        self.assertEqual('timeout', preparation['reason_code'])
        self.assertEqual(1030, preparation['retry_at'])
        self.assertIn(f'节点 {node_id} 安装版本 1 SSH 暂不可达 reason_code=timeout retry_in=30s', logs.output[0])
        self.assertNotIn(preparation['reason'], logs.output[0])
        self.assertNotIn(node_id, self.service.docker_clients)
        client.close.assert_called_once_with()
        invalidate.assert_called_once_with('docker', pid=702)

    def test_docker_replaces_cached_client_after_tunnel_rebuild(self) -> None:
        """Docker 隧道重建后丢弃旧连接池，新隧道存活时继续复用。:return: 无。"""
        node_id = self.node['id']
        node = self.service.nodes[node_id]
        old = self.service.docker_clients[node_id] = Mock()
        rebuilt = Mock()
        alive = True
        path = self.fixture.root / 'docker.sock'

        def docker_socket():
            nonlocal alive
            alive = True
            return path

        with patch.object(node, 'tunnel_alive', side_effect=lambda name: alive), patch.object(node, 'docker_socket', side_effect=docker_socket), \
                patch('cluster_service.DockerClient', return_value=rebuilt) as constructor:
            self.assertIs(old, self.service.docker(node_id))
            old.close.assert_not_called()
            alive = False
            self.assertIs(rebuilt, self.service.docker(node_id))
            self.assertIs(rebuilt, self.service.docker(node_id))

        old.close.assert_called_once_with()
        constructor.assert_called_once_with(base_url='unix://' + str(path), version='auto', timeout=15)

    def test_thread_start_failure_releases_gate_and_lock(self) -> None:
        """线程创建失败时保存失败并释放原活动，后续安装可正常提交。:return: None。"""
        with patch('cluster_service.threading.Thread.start', side_effect=RuntimeError('合成线程启动失败')):
            with self.assertRaises(RuntimeError):
                self.service.prepare_node(self.node['id'], 1)
        self.assertEqual(0, self.gate.state()['active'])
        self.assertEqual('failed', self.settled()['preparation']['state'])
        self.assertEqual(202, self.client.post(self.path, json={'revision': 1}).status_code)
        self.assertEqual('prepared', self.settled()['preparation']['state'])

    def test_restart_marks_interrupted_installation_for_check(self) -> None:
        """重启后的旧安装保持待核对状态，保留节点版本并拒绝关闭后新作业。:return: None。"""
        self.service.store.save_preparation(self.node['id'], 1, {'state': 'preparing'})
        recovered = ClusterService(self.fixture.store, self.fixture.root, Mock(), self.fixture.root / 'recovered')
        self.addCleanup(recovered.close)
        value = next(row for row in recovered.store.list() if row['id'] == self.node['id'])
        self.assertEqual('needs_check', value['preparation']['state'])
        self.assertEqual(1, value['revision'])
        recovered.close()
        with self.assertRaisesRegex(ValueError, '关闭'):
            recovered.prepare_node(self.node['id'], 1)

    def test_pending_migration_keeps_original_component_ready_until_completion(self) -> None:
        """原迁移先登记时保留旧组件可用，迁移收口后同一目标自动进入安装。:return: None。"""
        self.service.store.save_preparation(self.node['id'], 1, {'state': 'prepared', 'release': 'old'})
        with self.fixture.database() as connection:
            connection.execute("INSERT INTO accounts(id,name,profile_path) VALUES(1,'synthetic','profiles/synthetic')")
            connection.execute("INSERT INTO node_migrations(operation_id,account_id,source_node_id,target_node_id,phase,record_json,created_at,updated_at) VALUES(?,1,1,?,'reconcile','{}',0,0)", ('a' * 32, self.node['id']))
        response = self.client.post(self.path, json={'revision': 1})
        self.assertEqual(202, response.status_code)
        self.assertEqual('prepared', response.json()['preparation']['state'])
        self.assertEqual('waiting', response.json()['preparation']['phase'])
        self.installer.prepare.assert_not_called()
        self.assertEqual(0, self.gate.state()['active'])
        with self.fixture.database() as connection:
            connection.execute("UPDATE node_migrations SET phase='completed'")
        self.assertEqual(202, self.client.post(self.path, json={'revision': 1}).status_code)
        self.assertEqual('synthetic', self.settled()['preparation']['release'])

    def test_unified_node_sync_returns_202_and_uses_server_selected_target(self) -> None:
        """浏览器只提交同步意图，当前可信目标由服务端选择。:return: None。"""
        synchronization = Mock()
        synchronization.synchronize.return_value = self.service.store.list()
        self.service.synchronization = synchronization
        response = self.client.post('/api/nodes/synchronize', json={})
        self.assertEqual(202, response.status_code)
        self.assertEqual(self.node['id'], response.json()['items'][1]['id'])
        synchronization.synchronize.assert_called_once_with(explicit=True)
