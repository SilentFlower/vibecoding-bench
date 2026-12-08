"""核对旧迁移终态、两侧证明及物理目录边界。"""
from contextlib import closing, nullcontext
import json
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from cluster_environment_operations import TRANSFER_CLEANUP, TRANSFER_CLEANUP_LABEL
from cluster_execution import NodeExecution, execute_operation
from cluster_migration_cleanup import TransferCleanupScope, cleanup_transfer_files
from cluster_removal_files import _mount_id
from cluster_synchronization import NodeSynchronization
from runtime_files import atomic_json, private_directory
import test_agy_node_migration as agy_fixtures
import test_cluster_migrations as fixtures


class MigrationCleanupTests(unittest.TestCase):
    """结合原 SQLite 记录和私有目录测试迁移传输的自动回收。"""

    def setUp(self):
        """建立独立的原节点和中央数据根。@return 无。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name) / 'data'
        self.data.mkdir()
        self.operation = 'a' * 32
        self.environment = 'e' * 32
        self.scope = TransferCleanupScope(operation_id=self.operation, deployment_id='fixture', node_key='local',
            source_node_key='local', account_id=1, environment_id=self.environment, assignment_revision=1,
            direction='export', phase='completed', platform='claude')
        self.identity = self.scope.model_dump(exclude={'node_key', 'direction', 'phase', 'platform', 'protocol'})

    def _export(self, data):
        path = data / 'node-migrations' / self.operation
        private_directory(path)
        atomic_json(path / 'operation.json', {'node_key': 'local', 'direction': 'export', 'identity': self.identity,
            'historic_metadata': '保留'})
        private_directory(path / 'exports')
        target = path / 'exports' / ('b' * 32 + '.tar')
        target.write_bytes(b'export')
        atomic_json(path / 'receipts' / ('b' * 32 + '.json'), {'bytes': 6})
        return target

    def _staging(self, data, scope, transfer):
        operation = data / 'node-migrations' / self.operation
        private_directory(operation)
        atomic_json(operation / 'operation.json', {'node_key': scope.node_key, 'direction': 'import', 'identity': self.identity})
        staging = operation / 'imports' / transfer
        private_directory(staging)
        atomic_json(staging / 'stage.json', {'node_key': scope.node_key, 'target_revision': 2,
            'transfer_id': transfer, 'archive': {'identity': self.identity, 'sha256': '0' * 64}})
        return staging

    def test_path_allowlist_preserves_evidence_and_unsafe_objects(self):
        """只回收传输对象及索引，保留回执、链接、额外挂载与未知临时名。@return 无。"""
        original = self._export(self.data)
        private = original.parent
        outside = self.data / 'outside'
        outside.write_bytes(b'other')
        symbolic, hard, fifo, mounted = (private / (key * 32 + '.tar') for key in '3456')
        symbolic.symlink_to(outside)
        os.link(outside, hard)
        os.mkfifo(fifo)
        mounted.write_bytes(b'mount')
        index = private / '.migration-index-a2345678'
        private_directory(index)
        (index / 'index.sqlite').write_bytes(b'index')
        (index / 'index.sqlite-journal').write_bytes(b'journal')
        atomic_json(index / 'manifest.json', {'type': 'proof'})
        temporary = private / ('b' * 32 + '.tar.partial')
        temporary.write_bytes(b'unknown')
        def mount(fd):
            return 'other' if Path(os.readlink(f'/proc/self/fd/{fd}')) == mounted else _mount_id(fd)
        with patch('cluster_migration_cleanup._mount_id', side_effect=mount):
            outcome = cleanup_transfer_files(self.data, self.operation, lambda: None, scope=self.scope)
        self.assertEqual({'files': 3, 'bytes': 18, 'retained': 4}, outcome)
        self.assertFalse(original.exists())
        self.assertTrue(symbolic.is_symlink())
        self.assertTrue(fifo.exists())
        self.assertEqual(b'other', hard.read_bytes())
        self.assertEqual(b'mount', mounted.read_bytes())
        self.assertTrue(temporary.exists())
        self.assertTrue((private.parent / 'operation.json').is_file())
        self.assertTrue((private.parent / 'receipts' / ('b' * 32 + '.json')).is_file())
        self.assertTrue((index / 'manifest.json').is_file())

    def test_historical_terminal_replays_with_old_then_upgraded_node(self):
        """巡检自动发现旧终态与历次上传，节点能力升级后补清。@return 无。"""
        fixture = fixtures.NodeMigrationTests(methodName='runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        peer_data = self.data / 'peer'
        with closing(fixture.database()) as connection, connection:
            source_id = connection.execute("SELECT id FROM cluster_nodes WHERE node_key='local'").fetchone()[0]
            connection.execute('UPDATE cluster_nodes SET config_json=? WHERE id=?',
                (json.dumps({'data_root': str(peer_data)}), fixture.target))
            for operation, phase in ((self.operation, 'completed'), ('c' * 32, 'reconcile')):
                record = {'operation_id': operation, 'account_id': 1, 'environment_id': self.environment,
                    'source_revision': 1, 'last_confirmed_phase': phase}
                connection.execute('INSERT INTO node_migrations VALUES(?,?,?,?,?,?,?,?)',
                    (operation, 1, source_id, fixture.target, phase, json.dumps(record), 1, 2))
        node = fixture.store.get(fixture.target)
        archive = self._export(self.data)
        central = self.data / 'cluster-migrations' / self.operation
        private_directory(central)
        (central / 'environment.tar').write_bytes(b'transfer')
        (central / ('b' * 32 + '.download')).write_bytes(b'partial')
        pending = central.with_name('c' * 32)
        private_directory(pending)
        (pending / 'environment.tar').write_bytes(b'pending')
        atomic_json(peer_data / 'cluster-node.json', {'protocol': 1, 'node_key': node['node_key'], 'deployment_id': 'fixture'})
        scope = self.scope.model_copy(update={'node_key': node['node_key'], 'direction': 'import'})
        stages = [self._staging(peer_data, scope, key * 32) for key in 'def']
        for stage in stages:
            (stage / 'environment.tar').write_bytes(b'partial target')
            atomic_json(stage / 'activated.json', {'phase': 'preserved'})
            private_directory(stage / 'previous-environment')
            (stage / 'previous-environment' / 'environment.tar').write_bytes(b'protected')
        atomic_json(stages[2] / 'stage.json', {'transfer_id': stages[2].name})
        labels = {'vibebench.product': 'v3', 'vibebench.role': 'node-control', 'vibebench.deployment': 'fixture',
            'vibebench.cluster-node': node['node_key']}
        control = SimpleNamespace(status='running', attrs={'Config': {'Labels': labels}, 'Image': 'synthetic',
            'Mounts': [{'Destination': '/data', 'Source': json.loads(node['config_json'])['data_root'], 'RW': True}]})
        image_labels = {}
        remote = SimpleNamespace(containers=Mock(), images=Mock())
        remote.containers.get.return_value = control
        remote.images.get.return_value = SimpleNamespace(attrs={'Config': {'Labels': image_labels}})
        executor = NodeExecution(peer_data, peer_data, node['node_key'], 'fixture', Mock())
        ssh = SimpleNamespace(migration_environment=Mock(side_effect=lambda _, body, command:
            execute_operation(executor, command, json.dumps(body).encode())))
        service = SimpleNamespace(store=fixture.store, data=self.data, closing=False,
            migration_nodes=lambda _: nullcontext(), docker=Mock(return_value=remote), connection=lambda _: ssh)
        runtime = SimpleNamespace(deployment='fixture', environment_lock=lambda _: threading.RLock())
        sync = NodeSynchronization(service, runtime, None, None)
        now = 1000
        self.enterContext(patch('cluster_migration_cleanup.time', SimpleNamespace(monotonic=lambda: now)))
        sync._cleanup_migrations()
        self.assertFalse(archive.exists())
        self.assertFalse(central.exists())
        self.assertTrue((pending / 'environment.tar').exists())
        self.assertTrue((stages[0] / 'environment.tar').exists())
        ssh.migration_environment.assert_not_called()
        now += 15
        sync._cleanup_migrations()
        service.docker.assert_called_once_with(fixture.target)
        ssh.migration_environment.assert_not_called()

        image_labels[TRANSFER_CLEANUP_LABEL] = '1'
        fixture.store.save_preparation(fixture.target, node['revision'], {'state': 'prepared',
            'release': 'ci-2-1', 'container_id': 'new-control'})
        sync._cleanup_migrations()
        self.assertEqual(TRANSFER_CLEANUP, ssh.migration_environment.call_args.args[2])
        for stage in stages[:2]:
            self.assertFalse((stage / 'environment.tar').exists())
            self.assertTrue((stage / 'activated.json').exists())
            self.assertTrue((stage / 'previous-environment' / 'environment.tar').exists())
        self.assertTrue((stages[2] / 'environment.tar').exists())

        # 目标修复原有证明后，只在延期到期时重检本侧。
        self._staging(peer_data, scope, stages[2].name)
        now += 15
        sync._cleanup_migrations()
        self.assertEqual(2, service.docker.call_count)
        self.assertEqual(1, ssh.migration_environment.call_count)
        now += 105
        sync._cleanup_migrations()
        self.assertFalse((stages[2] / 'environment.tar').exists())
        self.assertEqual(3, service.docker.call_count)
        self.assertEqual(2, ssh.migration_environment.call_count)

        # 已收口的目录可能在离线恢复后重新带回原 tar。
        tar = stages[0] / 'environment.tar'
        tar.write_bytes(b'restored')
        now += 15
        sync._cleanup_migrations()
        self.assertEqual(3, service.docker.call_count)
        self.assertTrue(tar.exists())
        now += 6 * 3600 - 15
        sync._cleanup_migrations()
        self.assertEqual(4, service.docker.call_count)
        self.assertEqual(3, ssh.migration_environment.call_count)
        self.assertFalse(tar.exists())


    def test_agy_cancelled_terminal_is_replayed_from_existing_ledger(self):
        """旧 AGY 取消可从原 SQLite 发现，保留其平台归属和证明。@return 无。"""
        fixture = agy_fixtures.AgyMigrationTests(methodName='runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.ledger.begin(self.operation, 7, 2, 1)
        fixture.ledger.request_drain_cancel(self.operation)
        fixture.ledger.finish_drain_cancel(self.operation)
        scope = self.scope.model_copy(update={'phase': 'cancelled', 'account_id': 7,
            'environment_id': 'a' * 32, 'platform': 'antigravity'})
        archive = self._export(self.data)
        identity = scope.model_dump(exclude={'node_key', 'direction', 'phase'})
        atomic_json(archive.parent.parent / 'operation.json',
            {'protocol': 1, 'node_key': 'local', 'direction': 'export', 'identity': identity})
        service = SimpleNamespace(store=fixture.store, data=self.data, closing=False,
            migration_nodes=lambda _: nullcontext(), docker=Mock(side_effect=ConnectionError('合成失联')))
        runtime = SimpleNamespace(deployment='fixture', environment_lock=lambda _: threading.RLock())
        sync = NodeSynchronization(service, runtime, None, None)
        sync._cleanup_migrations()
        self.assertFalse(archive.exists())
        self.assertTrue((archive.parent.parent / 'operation.json').exists())
        self.assertEqual('cancelled', fixture.ledger.get(self.operation)['phase'])
