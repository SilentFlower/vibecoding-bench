"""验证节点原角色恢复在同镜像复用、已重建重试幂等及异常代次漂移拒绝下的行为。"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from docker.errors import NotFound

from account_isolation import ISOLATION_VERSION, ROLE_COLUMNS, ROLE_LABELS
from cluster_environment import EnvironmentFence, fence_environment
from cluster_restart import PreservedRestart, restart_preserved
from database_migrations import apply_migrations
from runtime_files import atomic_json
from runtime_names import image_reference


class ClusterRestartTests(unittest.TestCase):
    """核对 restart_preserved 对同镜像复用、同作业 gen+1 重试及非法漂移的边界。"""

    def setUp(self) -> None:
        """构建隔离的节点执行 SQLite、证明文件及容器替身。:return: None。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db_path = self.root / 'node-execution.sqlite'
        self.node_key = 'a' * 32
        self.operation_id = '7' * 32
        self.environment_id = 'e' * 32
        self.old_image_id = 'sha256:' + '1' * 64
        self.new_image_id = 'sha256:' + '2' * 64
        self.release = 'ci-48500498184-1'
        self.account_id = 16
        self.revision = 3

        connection = self.database()
        try:
            apply_migrations(connection)
            with connection:
                connection.execute(
                    "INSERT INTO accounts(id,name,profile_path) VALUES(16,'acc16','profiles/acc16')")
                connection.execute(
                    "INSERT INTO account_environments(environment_id,account_id,name,fingerprint_json,generation,"
                    "isolation_version,state,container_id,network_container_id,sender_container_id) "
                    "VALUES(?,16,'acc16','{}',223,2,'stopped','cli-223','net-223','snd-223')",
                    (self.environment_id,))
        finally:
            connection.close()

        self.env_root = self.root / 'environments' / self.environment_id
        self.scope = {
            'operation_id': self.operation_id,
            'node_key': self.node_key,
            'account_id': self.account_id,
            'environment_id': self.environment_id,
            'assignment_revision': self.revision,
            'generation': 223,
        }
        atomic_json(self.env_root / 'runtime/node-fence.json', {'protocol': 1, **self.scope, 'phase': 'cancelled'})
        atomic_json(self.env_root / 'runtime/node-assignment.json', {
            'protocol': 1, 'node_key': self.node_key, 'account_id': self.account_id,
            'environment_id': self.environment_id, 'revision': self.revision, 'phase': 'ready',
        })
        self.containers = {}
        self._install_containers(223, self.new_image_id, status='exited', release=self.release)
        self.client = Mock()
        self.client.images.get.return_value = Mock(id=self.new_image_id)
        self.client.containers.get.side_effect = self._lookup_container
        self.runtime = self._build_runtime()
        self.executor = Mock()
        self.executor.node_key = self.node_key
        self.executor.client = self.client
        self.executor.database = self.database
        self.executor._locked.side_effect = lambda **kwargs: nullcontext()
        self.executor._runtime.return_value = self.runtime
        self.executor._release_runtime.return_value = None
        env_patch = patch.dict(os.environ, {
            'V3_ACCOUNT_IMAGE': image_reference('account', self.release),
            'V3_ACCOUNT_RELEASE': self.release,
            'V3_UPDATE_GATE_DIR': str(self.root / 'gate'),
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def database(self) -> sqlite3.Connection:
        """打开隔离节点 SQLite。:return: SQLite 连接。"""
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        return connection

    def _lookup_container(self, container_id: str):
        if container_id in self.containers:
            return self.containers[container_id]
        raise NotFound('missing')

    def _install_containers(self, generation: int, image_id: str, *, status: str, release: str) -> None:
        """登记三角色容器及其隔离标签与镜像记录。

        :param generation: 当前环境代次。
        :param image_id: 实际镜像 ID。
        :param status: 初始容器状态。
        :param release: 账号镜像发行标签。
        :return: None。
        """
        atomic_json(self.env_root / 'runtime/account-image.json', {
            'schema_version': 1, 'environment_id': self.environment_id, 'release': release,
            'reference': image_reference('account', release), 'image_id': image_id, 'protocol': 1,
        })
        mapping = {'cli': f'cli-{generation}', 'network': f'net-{generation}', 'sender': f'snd-{generation}'}
        self.containers.clear()
        for role, cid in mapping.items():
            container = Mock(id=cid, status=status)
            container.labels = {
                'vibebench.product': 'v3',
                'vibebench.deployment': 'synthetic',
                'vibebench.cluster-node': self.node_key,
                'vibebench.environment': self.environment_id,
                'vibebench.role': ROLE_LABELS[role],
                'vibebench.isolation-version': str(ISOLATION_VERSION),
                'vibebench.release': release,
            }
            container.attrs = {'Image': image_id}
            container.start.side_effect = lambda c=container: setattr(c, 'status', 'running')
            self.containers[cid] = container
        connection = self.database()
        try:
            with connection:
                connection.execute(
                    'UPDATE account_environments SET generation=?,container_id=?,network_container_id=?,'
                    'sender_container_id=? WHERE environment_id=?',
                    (generation, mapping['cli'], mapping['network'], mapping['sender'], self.environment_id))
        finally:
            connection.close()

    def _build_runtime(self):
        runtime = Mock()
        runtime.client = self.client
        runtime.node_key = self.node_key
        runtime.deployment = 'synthetic'
        runtime.release_id = self.release
        runtime._root.side_effect = lambda row: self.root / 'environments' / row['environment_id']
        runtime._labels.side_effect = lambda row: {
            'vibebench.product': 'v3', 'vibebench.deployment': 'synthetic',
            'vibebench.environment': row['environment_id'], 'vibebench.role': 'account',
            'vibebench.cluster-node': self.node_key,
        }
        runtime.environment_jobs.return_value = []
        runtime._execution_records.return_value = []
        runtime._wait_network.return_value = None

        def update(row, **fields):
            connection = self.database()
            try:
                with connection:
                    connection.execute(
                        'UPDATE account_environments SET ' + ','.join(f'{key}=?' for key in fields)
                        + ' WHERE environment_id=?',
                        (*fields.values(), row['environment_id']))
            finally:
                connection.close()

        runtime._update.side_effect = update
        return runtime

    def _request(self, **overrides) -> PreservedRestart:
        return PreservedRestart.model_validate({**self.scope, 'expected_image_id': self.new_image_id, **overrides})

    def test_restart_preserved_reuses_same_image_and_detects_image_change(self) -> None:
        """同镜像停止角色直接启动并保持原代次，镜像不同时返回未复用交由重建。:return: None。"""
        with patch('cluster_restart.restore_cli_scratchpad') as scratchpad:
            reused = restart_preserved(self.executor, self._request())
        self.assertTrue(reused['reused'])
        self.assertEqual(223, reused['environment']['generation'])
        self.assertEqual('ready', reused['environment']['state'])
        scratchpad.assert_called_once()
        self._install_containers(223, self.old_image_id, status='exited', release='ci-old-1')
        changed = restart_preserved(self.executor, self._request())
        self.assertEqual({'protocol': 1, 'node_key': self.node_key, 'reused': False}, changed)

    def test_restart_withdraws_only_unstarted_stop_and_rejects_late_delivery(self) -> None:
        """节点锁内撤销未到达的二次隔离，随后拒绝同号迟到停止。@return 无。"""
        self._install_containers(224, self.new_image_id, status='running', release=self.release)
        self.runtime._update({'environment_id': self.environment_id}, state='ready')
        scope = {**self.scope, 'operation_id': 'e' * 32, 'generation': 224}
        request = self._request(**scope, previous_fence=self.scope)
        marker = self.env_root / 'runtime/node-fence.json'
        for proof in ({**self.scope, 'operation_id': 'c' * 32, 'phase': 'cancelled'}, {**scope, 'phase': 'fencing'}):
            atomic_json(marker, {'protocol': 1, **proof})
            with self.assertRaises(ValueError):
                restart_preserved(self.executor, request)
        atomic_json(marker, {'protocol': 1, **self.scope, 'phase': 'cancelled'})
        with patch('cluster_restart.restore_cli_scratchpad'):
            for _ in range(2):
                restart_preserved(self.executor, request)
        for container in self.containers.values():
            container.start.assert_not_called()
        with self.assertRaisesRegex(ValueError, '迟到隔离'):
            fence_environment(self.runtime, {'environment_id': self.environment_id, 'account_id': self.account_id,
                'generation': 224}, EnvironmentFence.model_validate(scope))
        self.runtime._stop_environment.assert_not_called()

    def test_restart_preserved_is_idempotent_for_same_operation_next_generation_rebuild(self) -> None:
        """同一维护作业重试时，已按目标镜像重建至 gen+1 且运行的账号幂等返回未复用。:return: None。"""
        self._install_containers(224, self.new_image_id, status='running', release=self.release)
        self.runtime._update({'environment_id': self.environment_id}, state='ready')
        result = restart_preserved(self.executor, self._request())
        self.assertEqual({'protocol': 1, 'node_key': self.node_key, 'reused': False}, result)
        for container in self.containers.values():
            container.start.assert_not_called()

        # cli_reconcile 下 network 与 sender 运行也允许幂等继续交由 prepare 核对。
        self.containers['cli-224'].status = 'exited'
        self.runtime._update({'environment_id': self.environment_id}, state='cli_reconcile')
        self.assertEqual({'protocol': 1, 'node_key': self.node_key, 'reused': False},
            restart_preserved(self.executor, self._request()))

    def test_restart_preserved_rejects_illegal_generation_drift_and_tampered_proofs(self) -> None:
        """代次跨度超 1、不同操作隔离证明、归属变化、镜像不符或未运行时严格拒绝。:return: None。"""
        # 代次 +2 或倒退严格拒绝。
        for bad_generation in (222, 225):
            self._install_containers(bad_generation, self.new_image_id, status='running', release=self.release)
            self.runtime._update({'environment_id': self.environment_id}, state='ready')
            with self.subTest(bad_generation=bad_generation), self.assertRaisesRegex(ValueError, '代次已变化'):
                restart_preserved(self.executor, self._request())

        # 恢复到合法 gen+1 后，逐项破坏安全前提均必须拒绝。
        self._install_containers(224, self.new_image_id, status='running', release=self.release)
        self.runtime._update({'environment_id': self.environment_id}, state='ready')

        # 1. 不同 operation_id 的隔离撤销证明
        atomic_json(self.env_root / 'runtime/node-fence.json',
            {'protocol': 1, **self.scope, 'operation_id': '8' * 32, 'phase': 'cancelled'})
        with self.assertRaisesRegex(ValueError, '停止及撤销证明'):
            restart_preserved(self.executor, self._request())
        atomic_json(self.env_root / 'runtime/node-fence.json', {'protocol': 1, **self.scope, 'phase': 'cancelled'})

        # 2. 分配版本变更
        atomic_json(self.env_root / 'runtime/node-assignment.json', {
            'protocol': 1, 'node_key': self.node_key, 'account_id': self.account_id,
            'environment_id': self.environment_id, 'revision': self.revision + 1, 'phase': 'ready',
        })
        with self.assertRaisesRegex(ValueError, '代次已变化'):
            restart_preserved(self.executor, self._request())
        atomic_json(self.env_root / 'runtime/node-assignment.json', {
            'protocol': 1, 'node_key': self.node_key, 'account_id': self.account_id,
            'environment_id': self.environment_id, 'revision': self.revision, 'phase': 'ready',
        })

        # 3. 镜像不是目标镜像
        self._install_containers(224, self.old_image_id, status='running', release='ci-old-1')
        with self.assertRaisesRegex(ValueError, '代次已变化'):
            restart_preserved(self.executor, self._request())

        # 4. 容器已停机或状态非 ready
        self._install_containers(224, self.new_image_id, status='exited', release=self.release)
        with self.assertRaisesRegex(ValueError, '代次已变化'):
            restart_preserved(self.executor, self._request())
        self._install_containers(224, self.new_image_id, status='running', release=self.release)
        self.runtime._update({'environment_id': self.environment_id}, state='stopped')
        with self.assertRaisesRegex(ValueError, '代次已变化'):
            restart_preserved(self.executor, self._request())


if __name__ == '__main__':
    unittest.main()
