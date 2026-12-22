"""节点统一同步的真实中央SQLite与固定Docker归属恢复验证。"""
from __future__ import annotations

import hashlib
import json
import shlex
import subprocess
import sys
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from docker.errors import NotFound

from cluster_deployment import NodeImagePreparationError, node_container_name
from cluster_nodes import NodeCreate
from cluster_synchronization import NodeSynchronization, NodeSynchronizationWait
from runtime_files import atomic_json, atomic_text, private_directory
from runtime_names import image_reference
from tui_kernel_catalog import ABI
from tui_kernel_update import KERNEL_LABEL
import test_cluster_nodes


class NodeSynchronizationTests(unittest.TestCase):
    """核对同批幂等、真实旧组件换批和失败时的原容器恢复。"""

    def setUp(self) -> None:
        """建立真实节点记录和可观察的容器生命周期。:return: None。"""
        self.fixture = test_cluster_nodes.ClusterNodeTests(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.service = self.fixture.service
        self.row = self.service.register(NodeCreate(**self.fixture.config, private_key=self.fixture.key.read_text()))
        self.node = self.service.connection(self.row['id'])
        self.runtime = SimpleNamespace(release_id='new', deployment='synthetic', data=self.fixture.root, credential_ownership=None)
        self.sync = NodeSynchronization(self.service, self.runtime, Mock(), lambda account: 'synthetic')
        self.addCleanup(self.sync.close)
        self.name = node_container_name('synthetic', self.row['node_key'])
        labels = {'vibebench.product':'v3','vibebench.deployment':'synthetic','vibebench.cluster-node':self.row['node_key'],
            'vibebench.role':'node-control','vibebench.release':'old'}
        self.old = Mock(id='old-container', labels=labels, status='running')
        self.old.name = self.name
        self.old.attrs = {'Image':'old-image','Mounts':[{'Destination':'/data','Source':self.fixture.config['data_root'],'RW':True}],
            'State':{'Running':True,'Pid':100}}
        self.events = []
        def stop(**kwargs):
            self.events.append('stop')
            self.old.status='exited';self.old.attrs['State']={'Running':False,'Pid':0}
        def start():
            self.events.append('start')
            self.old.status='running';self.old.attrs['State']={'Running':True,'Pid':100}
        def rename(name):
            self.events.append('rename');self.old.name=name
        self.old.stop.side_effect=stop;self.old.start.side_effect=start;self.old.rename.side_effect=rename
        self.remote=Mock()
        def lookup(name):
            if name==self.old.id or name==self.old.name:
                return self.old
            raise NotFound('synthetic')
        self.remote.containers.get.side_effect=lookup
        self.remote.containers.list.side_effect=lambda **options: [self.old] if options.get('all') else []
        helper=Mock()
        helper.wait.return_value={'StatusCode':0}
        self.remote.containers.run.side_effect=lambda *args,**kwargs:self.events.append('backup') or helper
        self.service.docker=Mock(return_value=self.remote)
        self.installer=Mock(release='new')
        self.account_image = Mock(attrs={'Id': 'sha256:' + 'b' * 64, 'Config': {'Labels': {}}})
        self.installer.prefetch_images.return_value = ('new-account', Mock(), self.account_image)
        self.installer.prepare.side_effect=lambda *args,**kwargs: self.events.append('install') or {'state':'prepared','release':'new','account_release':'new-account','protocol':1}
        context=patch('cluster_synchronization.DockerClient',return_value=self.remote)
        context.start();self.addCleanup(context.stop)
        self.node.docker_socket=Mock(return_value=self.fixture.root/'docker.sock')
        self.node.agent_health=Mock(return_value={'release':'old','node_key':self.row['node_key']})

    def test_old_running_control_is_stopped_and_replaced_in_place(self) -> None:
        """旧控制原地停止并换批，保留数据与接单偏好。:return: None。"""
        images = self.installer.prefetch_images.return_value

        def prefetch(node, *, record=None):
            """镜像预取时验证原组件尚未停止。:param node: 原节点。:return: 已核对镜像。"""
            self.assertEqual(self.old.status, 'running')
            return images

        self.installer.prefetch_images.side_effect = prefetch
        result=self.sync.install(self.installer,self.row['id'],1)
        self.assertEqual('prepared',result['state'])
        self.assertEqual(['stop','rename','install'],self.events)
        self.installer.prepare.assert_called_once_with(self.row['id'], 1, prefetched=images)
        self.old.remove.assert_called_once()
        job=json.loads((self.node.private/'maintenance/current.json').read_text())
        self.assertEqual('completed',job['phase'])
        self.assertEqual('old',job['old_release'])
        self.assertEqual('new',job['target_release'])
        self.assertEqual(result['account_release'], job['target_account_release'])
        self.assertEqual('in_place', job['data_policy'])
        self.assertNotIn('backup', job)
        self.remote.containers.run.assert_not_called()
        self.assertTrue(self.service.store.get(self.row['id'])['enabled'])

    def test_old_node_install_gate_freezes_actual_agent_before_source_stop(self) -> None:
        """老代理登记一次冻结意图，真实活动或外来门禁保留原客户端。@return 无。"""
        operation = str(uuid.uuid4())
        job = {'job_id': uuid.uuid4().hex, 'node_key': self.row['node_key'], 'target_release': 'ci-42-1',
            'journal': str(self.node.private / 'installation-gate.json'),
            'tui_install': {'operation_id': operation, 'epoch': str(uuid.uuid4())}}
        original = {'protocol': 1, 'node_key': self.row['node_key'], 'deployment': self.runtime.deployment,
            'active': 0, 'phase': 'idle', 'revision': str(uuid.uuid4())}
        installed = {**original, 'phase': 'blocked', 'operation_id': operation,
            'epoch': str(uuid.UUID(job['job_id']))}
        old = 'a' * 64
        self.node.execution_environment = Mock(side_effect=[{**original, 'active': 1},
            original, installed, {**installed, 'phase': 'idle', 'operation_id': None}])
        with self.assertRaisesRegex(NodeSynchronizationWait, '工作或维护'):
            self.sync._install_gate(self.node, old, job, 'freeze')
        scope = self.sync._install_gate(self.node, old, job, 'freeze')
        self.assertEqual({'operation_id': operation, 'epoch': installed['epoch']}, scope)
        stored = json.loads((self.node.private / 'installation-gate.json').read_text())
        self.assertEqual({'revision': original['revision'], 'released': False}, stored['tui_install_gate'])
        self.sync._install_gate(self.node, 'b' * 64, job, 'release')
        self.assertTrue(job['tui_install_gate']['released'])
        self.assertEqual(['read', 'read', 'freeze', 'release'], [call.args[1]['action']
            for call in self.node.execution_environment.call_args_list])

    def test_paired_kernel_is_verified_before_stop_and_restored_on_failure(self) -> None:
        """配套账号内容在原节点预取，换版失败先恢复活动内核再启动原组件。@return 无。"""
        old_id, old_kernel, new_kernel = 'sha256:' + 'a' * 64, 'c' * 64, 'd' * 64
        identity = {'abi': ABI, 'manifest_sha256': new_kernel, 'sha256': 'e' * 64, 'size': 1024}
        self.old.attrs['Config'] = {'Env': ['V3_ACCOUNT_IMAGE=old:account', 'V3_ACCOUNT_RELEASE=old-account']}
        self.remote.images.get.return_value.attrs = {'Id': old_id, 'Config': {'Labels': {
            'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': 'old-account'}}}
        self.account_image.attrs['Config']['Labels'].update({KERNEL_LABEL: json.dumps(identity),
            'vibebench.tui-kernel-abi': ABI})

        def kernel(command, *, data, **options):
            action = shlex.split(command)[-1]
            self.events.append(action)
            request = json.loads(data)
            self.assertIn(self.account_image.attrs['Id'], shlex.split(command))
            if action == 'verify':
                self.assertEqual(request, {'kernel': identity})
                self.assertNotIn('--volume', command)
                return b'{"verified":true}'
            self.assertIn(self.fixture.config['data_root'] + '/v2-kernels:/run/flower/v2-kernels:rw', command)
            self.assertEqual(request['original_image'], old_id)
            self.assertEqual(self.old.attrs['State']['Running'], False)
            selected = new_kernel if action == 'apply' else old_kernel
            return json.dumps({'selection': {'active': selected, 'previous': None, 'revision': 1}}).encode()

        self.node._command = Mock(side_effect=kernel)
        self.installer.prepare.side_effect = ValueError('合成控制启动故障')
        with self.assertRaisesRegex(ValueError, '合成控制启动故障'):
            self.sync.install(self.installer, self.row['id'], 1)
        self.assertEqual(['verify', 'stop', 'rename', 'apply', 'restore', 'rename', 'start'], self.events)
        saved = json.loads((self.node.private / 'maintenance/current.json').read_text())
        self.assertEqual(saved['phase'], 'rolled_back')
        self.assertEqual(saved['tui_kernel']['restored']['active'], old_kernel)

    def test_platform_prepare_restores_legacy_kernel_before_old_control_takes_over(self) -> None:
        """原控制端完成节点内核回退后才确认排空回执。@return 无。"""
        carrier = 'sha256:' + 'a' * 64
        identity = {'abi': ABI, 'manifest_sha256': 'b' * 64, 'sha256': 'c' * 64, 'size': 1024}
        old_kernel = 'd' * 64
        self.old.attrs['Config'] = {'Env': ['V3_ACCOUNT_IMAGE=old:account', 'V3_ACCOUNT_RELEASE=old-account']}
        self.remote.images.get.return_value.attrs = {'Id': carrier, 'Config': {'Labels': {
            'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': 'old-account',
            KERNEL_LABEL: json.dumps(identity), 'vibebench.tui-kernel-abi': ABI}}}
        journal = self.node.private / 'maintenance/current.json'
        maintenance = {'operation_id': 'a' * 32, 'epoch': 'b' * 32}
        gate = {**maintenance, 'phase': 'blocked', 'active': 0}
        self.sync.gateway._request.return_value = gate

        def apply(command, *, data, **options):
            self.events.append('apply')
            self.assertIn(carrier, shlex.split(command))
            self.assertIsNone(json.loads(data)['kernel'])
            current = json.loads(journal.read_text())
            self.assertEqual(current['phase'], 'fenced')
            self.assertTrue(current['tui_kernel']['started'])
            self.assertFalse(self.old.attrs['State']['Running'])
            return json.dumps({'selection': {'active': old_kernel, 'previous': identity['manifest_sha256'], 'revision': 2}}).encode()

        self.node._command = Mock(side_effect=apply)
        with patch('cluster_synchronization.UPDATE_GATE.state', return_value=gate):
            result = self.sync.install(self.installer, self.row['id'], 1, maintenance=maintenance, stage_only=True)
        self.assertEqual(result['phase'], 'waiting_for_platform')
        self.assertEqual(self.events, ['stop', 'apply'])
        recorded = json.loads(journal.read_text())
        self.assertEqual(recorded['phase'], 'backed_up')
        self.assertEqual(recorded['tui_kernel']['applied']['active'], old_kernel)
        self.installer.prepare.assert_not_called()

    def test_failed_first_upgrade_restores_kernel_before_legacy_control(self) -> None:
        """首轮升级失败时，候选控制程序先恢复内核并留下可续接的节点回执。@return 无。"""
        self.sync.install(self.installer, self.row['id'], 1)
        journal = self.node.private / 'maintenance/current.json'
        job = json.loads(journal.read_text())
        job.update(platform_operation='a' * 32, platform_epoch='b' * 32,
            tui_kernel={'started': True, 'image': 'fixture'})
        atomic_json(journal, job)
        gate = {'operation_id': job['platform_operation'], 'epoch': job['platform_epoch'], 'phase': 'blocked', 'active': 0}
        self.sync.gateway._request.return_value = gate
        self.node.observe = Mock()
        before = {'active': 'a' * 64, 'previous': 'b' * 64, 'revision': 2}

        def restore(node, plan, action):
            self.assertFalse(self.old.attrs['State']['Running'])
            self.assertEqual(action, 'restore')
            return {'selection': before}

        with patch('cluster_synchronization.UPDATE_GATE.state', return_value=gate), \
                patch.object(self.sync, '_node_tui_kernel', side_effect=restore) as kernel:
            result = self.sync.restore_platform_snapshot(self.row['id'], tui_kernel_only=True)
            self.assertEqual(result['phase'], 'restoring')
            self.old.start.assert_not_called()
            self.assertEqual(json.loads(journal.read_text())['tui_kernel']['restored'], before)
            self.sync.restore_platform_snapshot(self.row['id'], tui_kernel_only=True)
            kernel.assert_called_once()
            status = self.sync.platform_status(job['platform_operation'], job['platform_epoch'])
            self.assertTrue(status['nodes'][0]['tui_kernel_restored'])

    def test_in_place_platform_restore_keeps_later_data_and_uses_no_copy_helper(self) -> None:
        """原地恢复旧组件时保留后来文件及同一目录，不建立复制或恢复进程。:return: None。"""
        self.sync.install(self.installer, self.row['id'], 1)
        journal = self.node.private / 'maintenance/current.json'
        job = json.loads(journal.read_text())
        job.update(platform_operation='a' * 32, platform_epoch='b' * 32)
        atomic_json(journal, job)
        project = self.fixture.root / 'data/projects/current.txt'
        project.parent.mkdir(parents=True)
        project.write_text('当前工程资料')
        inode = project.stat().st_ino
        self.node.observe = Mock()
        gate = {'operation_id': job['platform_operation'], 'epoch': job['platform_epoch'], 'phase': 'blocked', 'active': 0}
        self.sync.gateway._request.return_value = gate
        with patch('cluster_synchronization.UPDATE_GATE.state', return_value=gate), \
                patch('cluster_synchronization.DockerClient') as client:
            result = self.sync.restore_platform_snapshot(self.row['id'])
        self.assertEqual('old', result['release'])
        self.assertEqual('当前工程资料', project.read_text())
        self.assertEqual(inode, project.stat().st_ino)
        self.assertEqual(self.name, self.old.name)
        self.assertEqual('running', self.old.status)
        self.assertEqual('platform_restored', json.loads(journal.read_text())['phase'])
        client.assert_not_called()
        self.remote.containers.run.assert_not_called()

        restored = json.loads(journal.read_text())
        result = self.sync.install(self.installer, self.row['id'], 1)
        self.assertEqual('prepared', result['state'])
        self.assertNotEqual(restored['job_id'], json.loads(journal.read_text())['job_id'])
        self.assertEqual(restored, json.loads(journal.with_name(restored['job_id'] + '.json').read_text()))
        self.assertEqual(inode, project.stat().st_ino)

    def test_legacy_backup_worker_is_stopped_before_in_place_switch(self) -> None:
        """历史在途复制仅在原作业和镜像匹配后停止，沿同一日志切换。:return: None。"""
        maintenance = {'operation_id': 'a' * 32, 'epoch': 'b' * 32}
        gate = {**maintenance, 'phase': 'blocked', 'active': 0}
        self.sync.gateway._request.return_value = gate
        with patch('cluster_synchronization.UPDATE_GATE.state', return_value=gate):
            self.sync.install(self.installer, self.row['id'], 1, maintenance=maintenance, stage_only=True)
            journal = self.node.private / 'maintenance/current.json'
            job = json.loads(journal.read_text())
            job['phase'] = 'fenced'
            job.pop('data_policy')
            atomic_json(journal, job)
            helper = Mock(labels={'flower.maintenance.job': job['job_id']})
            helper.attrs = {'Image': job['old_image'], 'State': {'Running': True, 'Pid': 1}}
            helper.stop.side_effect = lambda **options: helper.attrs.update(State={'Running': False, 'Pid': 0})
            lookup = self.remote.containers.get.side_effect
            self.remote.containers.get.side_effect = lambda name: helper if name.startswith('flower-node-backup-') else lookup(name)
            self.sync.install(self.installer, self.row['id'], 1, maintenance=maintenance)
        helper.stop.assert_called_once_with(timeout=5)
        helper.remove.assert_called_once()
        self.assertEqual('in_place', json.loads(journal.read_text())['data_policy'])
        self.remote.containers.run.assert_not_called()

    def test_failed_new_control_returns_original_named_running_control(self) -> None:
        """新控制启动失败时原地恢复原容器名和原运行状态。:return: None。"""
        self.installer.prepare.side_effect=RuntimeError('PRIVATE_SYNC_CANARY')
        with self.assertRaises(RuntimeError):
            self.sync.install(self.installer,self.row['id'],1)
        self.assertEqual(self.name,self.old.name)
        self.assertEqual('running',self.old.status)
        self.old.remove.assert_not_called()
        job=json.loads((self.node.private/'maintenance/current.json').read_text())
        self.assertEqual('rolled_back',job['phase'])
        self.assertEqual('in_place',job['data_policy'])
        self.assertNotIn('backup',job)
        self.remote.containers.run.assert_not_called()
        self.assertNotIn('PRIVATE_SYNC_CANARY',str(self.service.store.list()))

    def test_same_batch_uses_original_idempotent_installer(self) -> None:
        """同批只复核原组件，避免无意义停机和备份。:return: None。"""
        self.old.labels['vibebench.release']='new'
        self.sync.install(self.installer,self.row['id'],1)
        self.assertEqual(['install'],self.events)
        self.old.stop.assert_not_called()
        self.old.rename.assert_not_called()

    def test_deleted_saved_draft_is_verified_before_node_update(self):
        """旧版本删除后的三角色按完整 ID 回收，其他停止角色保持保护。@return 无。"""
        eid, op = 'd'*32, 'e'*32
        scope = {'environment_id':eid,'node_key':self.row['node_key'],'operation_id':op,'name':'draft'}
        record = {'activation':{'phase':'activated','request':{'scope':scope,'account_id':18}}}
        with self.fixture.database() as connection:
            connection.execute("INSERT INTO accounts(id,name,profile_path,enabled,deleted_at) VALUES(18,'draft','profiles/draft',0,10)")
            connection.execute("UPDATE account_node_assignments SET node_id=? WHERE account_id=18",(self.row['id'],))
            connection.execute("INSERT INTO account_environments(environment_id,account_id,name,fingerprint_json,generation,state,"
                "container_id,sender_container_id,network_container_id) VALUES(?,18,'draft','{}',4,'stopped','cli','sender','network')",(eid,))
            connection.execute("INSERT INTO node_login_drafts(environment_id,node_id,operation_id,sid,generation,phase,"
                "saved_account_id,record_json,created_at,updated_at) VALUES(?,?,?,? ,?,'closed',18,?,1,1)",
                (eid,self.row['id'],op,'1'*12,'2'*32,json.dumps(record)))
        roles = [Mock(id=identifier,labels={**self.old.labels,'vibebench.environment':eid,'vibebench.role':role},
            attrs={'State':{'Running':False,'Pid':0}}) for identifier,role in
            [('cli','account'),('sender','account-sender'),('network','account-network')]]
        roles[1].id = 'replacement'
        with self.assertRaises(NodeSynchronizationWait):
            self.sync._cleanup_deleted_draft_roles(self.row['id'],self.row['node_key'],eid,roles)
        for obj in roles:
            obj.remove.assert_not_called()
        roles[1].id = 'sender'
        self.remote.containers.list.side_effect = lambda **opts: [self.old,*roles] if opts.get('all') else []
        result = self.sync.install(self.installer,self.row['id'],1)
        self.assertEqual(result['phase'],'ready')
        for obj in roles:
            obj.remove.assert_called_once_with()
        with self.fixture.database() as connection:
            self.assertEqual(tuple(connection.execute("SELECT state,account_id FROM account_environments WHERE environment_id=?",(eid,)).fetchone()),('retired',None))

    def test_unknown_role_is_blocked_before_stopping_control(self) -> None:
        """中央零账号不代表真实Node空闲，未知角色保持现场。:return: None。"""
        unknown=Mock(id='unknown',labels={'vibebench.environment':'unregistered'})
        self.remote.containers.list.side_effect=lambda **options: [self.old,unknown] if options.get('all') else []
        with self.assertRaises(NodeSynchronizationWait):
            self.sync.install(self.installer,self.row['id'],1)
        self.old.stop.assert_not_called()
        self.installer.prepare.assert_not_called()

    def _cancelled_target(self) -> dict:
        """建立与线上取消现场相同的停止目标及撤销收据。:return: 测试标记路径与角色。"""
        operation, environment = 'e' * 32, 'f' * 32
        receipt = {'operation_id': operation, 'account_id': 1, 'environment_id': environment,
            'revision': 2, 'phase': 'revoked'}
        record = {'environment_id': environment, 'source_revision': 1, 'source_generation': 61,
            'last_confirmed_phase': 'cancelled', 'receipts': {'target_revoked': {**receipt, 'node_id': self.row['id']}}}
        with self.fixture.database() as connection:
            connection.execute("INSERT INTO accounts(id,name,profile_path) VALUES(1,'synthetic','profiles/synthetic')")
            connection.execute("INSERT INTO node_migrations(operation_id,account_id,source_node_id,target_node_id,phase,record_json,created_at,updated_at) "
                "VALUES(?,1,1,?,'cancelled',?,0,0)", (operation, self.row['id'], json.dumps(record)))
        data = self.fixture.root / 'cancelled-target'
        root = data / 'environments' / environment
        expected = {**receipt, 'protocol': 1, 'node_key': self.row['node_key']}
        target = root / 'runtime/node-migration-target.json'
        revoked = data / 'node-migrations' / operation / 'revoked.json'
        fence = root / 'runtime/node-fence.json'
        atomic_json(target, {**expected, 'source_generation': 61})
        atomic_json(revoked, expected)
        atomic_json(fence, {'protocol': 1, 'operation_id': operation, 'node_key': self.row['node_key'],
            'account_id': 1, 'environment_id': environment, 'assignment_revision': 2, 'generation': 62,
            'phase': 'fenced', 'stopped_containers': ['cancelled-network']})
        atomic_json(root / 'home/project.json', {'data': '保留原资料'})
        role = Mock(id='cancelled-network', labels={'vibebench.environment': environment, 'vibebench.role': 'account-network'})
        role.attrs = {'State': {'Running': False, 'Pid': 0}}
        self.remote.containers.list.side_effect = lambda **options: (
            [role] if 'vibebench.environment=' + environment in options.get('filters', {}).get('label', [])
            else [self.old, role]) if options.get('all') else []

        def read(command, *, data, **options):
            value = json.loads(data)
            value['root'] = str(root.parent.parent)
            result = subprocess.run([sys.executable, '-c', shlex.split(command)[-1]],
                input=json.dumps(value).encode(), capture_output=True)
            if result.returncode:
                raise ValueError('节点只读标记核对失败')
            return result.stdout

        self.node._command = Mock(side_effect=read)
        return {'environment': environment, 'operation': operation, 'root': root,
            'target': target, 'revoked': revoked, 'fence': fence, 'role': role}

    def test_cancelled_target_is_preserved_and_component_upgrade_resumes(self) -> None:
        """取消目标残留网络角色时，自动核对后原地完成同步并保留全部资料。:return: None。"""
        target = self._cancelled_target()
        original = {path: path.read_bytes() for path in target['root'].rglob('*') if path.is_file()}
        revoked = target['revoked'].read_bytes()
        target['revoked'].unlink()
        with self.assertRaises(NodeSynchronizationWait):
            self.sync.install(self.installer, self.row['id'], 1)
        pending = json.loads((self.node.private / 'maintenance/current.json').read_text())
        target['revoked'].write_bytes(revoked)
        result = self.sync.install(self.installer, self.row['id'], 1)
        self.assertEqual('prepared', result['state'])
        self.assertEqual(['stop', 'rename', 'install'], self.events)
        job = json.loads((self.node.private / 'maintenance/current.json').read_text())
        self.assertEqual(pending['job_id'], job['job_id'])
        self.assertEqual('completed', job['phase'])
        self.assertEqual([target['environment']], job['historical_environments'])
        self.assertEqual(original, {path: path.read_bytes() for path in original})
        target['role'].remove.assert_not_called()
        with self.fixture.database() as connection:
            self.assertEqual('cancelled', connection.execute('SELECT phase FROM node_migrations').fetchone()[0])
            self.assertEqual(1, connection.execute('SELECT node_id FROM account_node_assignments').fetchone()[0])

    def test_cancelled_target_requires_matching_terminal_receipts_and_markers(self) -> None:
        """外来操作、节点、代次或缺失撤销证明保持原控制运行。:return: None。"""
        target = self._cancelled_target()
        for name, key, value in (
                ('target', 'operation_id', 'a' * 32), ('target', 'source_generation', 99),
                ('target', 'phase', 'published'), ('revoked', 'node_key', 'b' * 32),
                ('fence', 'assignment_revision', 3), ('fence', 'account_id', 2)):
            with self.subTest(file=name, key=key):
                path = target[name]
                original = path.read_bytes()
                atomic_json(path, {**json.loads(original), key: value})
                try:
                    with self.assertRaises(NodeSynchronizationWait):
                        self.sync.install(self.installer, self.row['id'], 1)
                finally:
                    path.write_bytes(original)
        target['revoked'].unlink()
        with self.assertRaises(NodeSynchronizationWait):
            self.sync.install(self.installer, self.row['id'], 1)
        self.old.stop.assert_not_called()

    def test_completed_source_keeps_original_generation_proof(self) -> None:
        """已完成迁移的旧源继续按原代次识别，与取消目标分别核对。:return: None。"""
        target = self._cancelled_target()
        with self.fixture.database() as connection:
            record = json.loads(connection.execute('SELECT record_json FROM node_migrations').fetchone()[0])
            record.update(source_generation=62, source_revision=2, last_confirmed_phase='completed')
            connection.execute("UPDATE node_migrations SET phase='completed',source_node_id=?,target_node_id=1,record_json=?",
                (self.row['id'], json.dumps(record)))
        self.assertTrue(self.sync._historical_environment(self.node, self.name, self.row['id'], target['environment']))
        marker = json.loads(target['fence'].read_text())
        atomic_json(target['fence'], {**marker, 'generation': 99})
        self.assertFalse(self.sync._historical_environment(self.node, self.name, self.row['id'], target['environment']))
        self.installer.prepare.assert_not_called()

    def test_cancelled_target_requires_actual_stopped_registered_roles(self) -> None:
        """撤销证明齐全时仍逐个核对实际角色、PID及停止登记。:return: None。"""
        target = self._cancelled_target()
        role = target['role']
        for state in ({'Running': True, 'Pid': 99}, {'Running': False, 'Pid': 99}):
            with self.subTest(state=state):
                role.attrs['State'] = state
                with self.assertRaises(NodeSynchronizationWait):
                    self.sync.install(self.installer, self.row['id'], 1)
        role.attrs['State'] = {'Running': False, 'Pid': 0}
        role.id = 'foreign-network'
        with self.assertRaises(NodeSynchronizationWait):
            self.sync.install(self.installer, self.row['id'], 1)
        role.id = 'cancelled-network'
        role.labels['vibebench.role'] = 'unknown'
        with self.assertRaises(NodeSynchronizationWait):
            self.sync.install(self.installer, self.row['id'], 1)
        self.old.stop.assert_not_called()
        self.installer.prepare.assert_not_called()

    def test_cancelled_target_requires_central_cancellation_receipt(self) -> None:
        """节点自报撤销不能代替中央原操作完成收据。:return: None。"""
        self._cancelled_target()
        with self.fixture.database() as connection:
            record = json.loads(connection.execute('SELECT record_json FROM node_migrations').fetchone()[0])
            record['receipts']['target_revoked']['node_id'] = 1
            connection.execute('UPDATE node_migrations SET record_json=?', (json.dumps(record),))
        with self.assertRaises(NodeSynchronizationWait):
            self.sync.install(self.installer, self.row['id'], 1)
        self.old.stop.assert_not_called()

    def test_source_or_target_pending_migration_blocks_empty_node(self) -> None:
        """目标尚无归属账号时，未完成迁移仍阻止组件切换。:return: None。"""
        with self.fixture.database() as connection:
            connection.execute("INSERT INTO accounts(id,name,profile_path) VALUES(1,'synthetic','profiles/synthetic')")
            connection.execute("INSERT INTO node_migrations(operation_id,account_id,source_node_id,target_node_id,phase,record_json,created_at,updated_at) VALUES(?,1,1,?,'reconcile','{}',0,0)",('a'*32,self.row['id']))
        with self.assertRaisesRegex(NodeSynchronizationWait,'迁移'):
            self.sync.install(self.installer,self.row['id'],1)
        self.old.stop.assert_not_called()
        self.installer.prepare.assert_not_called()

    def test_automatic_sync_only_enrolls_managed_outdated_nodes(self) -> None:
        """自动扫描保留首次登记确认，显式统一同步可提交首次节点。:return: None。"""
        self.service.prepare_node=Mock()
        self.sync.synchronize()
        self.service.prepare_node.assert_not_called()
        self.service.store.save_preparation(self.row['id'],1,{'state':'prepared','release':'old'})
        self.sync.synchronize()
        self.service.prepare_node.assert_called_once_with(self.row['id'],1,automatic=True)

    def test_initially_assigned_node_is_prepared_without_an_extra_button_click(self) -> None:
        """已保存首次归属的节点自动纳管，空白未使用节点保持按需准备。:return: None。"""
        with self.fixture.database() as connection:
            connection.execute("INSERT INTO accounts(id,name,profile_path) VALUES(1,'synthetic','profiles/synthetic')")
            connection.execute('UPDATE account_node_assignments SET node_id=? WHERE account_id=1', (self.row['id'],))
        self.service.prepare_node = Mock()
        self.sync.synchronize()
        self.service.prepare_node.assert_called_once_with(self.row['id'], 1, automatic=True)

    def test_platform_preparation_only_stops_then_resumes_original_journal(self) -> None:
        """平台切换前仅冻结停止，新中央沿同一操作原地恢复。:return: None。"""
        maintenance = {'operation_id': 'a' * 32, 'epoch': 'b' * 32}
        gate = {**maintenance, 'phase': 'blocked', 'active': 0}
        self.sync.gateway._request.return_value = gate
        with patch('cluster_synchronization.UPDATE_GATE.state', return_value=gate):
            prepared = self.sync.install(self.installer, self.row['id'], 1, maintenance=maintenance, stage_only=True)
            self.assertEqual('waiting_for_platform', prepared['phase'])
            self.installer.prepare.assert_not_called()
            job = json.loads((self.node.private / 'maintenance/current.json').read_text())
            self.assertEqual('backed_up', job['phase'])
            self.assertEqual('b' * 32, job['backup_epoch'])
            self.sync.install(self.installer, self.row['id'], 1, maintenance=maintenance)
        self.assertEqual(0, self.events.count('backup'))
        self.remote.containers.run.assert_not_called()
        self.assertEqual(1, self.events.count('install'))

    def test_prefetch_failure_preserves_running_node_in_both_upgrade_entries(self) -> None:
        """镜像准备失败保留旧节点，后续正常预取可继续原地换版。:return: None。"""
        maintenance = {'operation_id': 'a' * 32, 'epoch': 'b' * 32}
        gate = {**maintenance, 'phase': 'blocked', 'active': 0}
        self.sync.gateway._request.return_value = gate
        self.installer.prefetch_images.side_effect = NodeImagePreparationError('节点control镜像内容不完整')
        with self.assertRaises(NodeImagePreparationError):
            self.sync.install(self.installer, self.row['id'], 1)
        with patch('cluster_synchronization.UPDATE_GATE.state', return_value=gate):
            with self.assertRaises(NodeImagePreparationError):
                self.sync.install(self.installer, self.row['id'], 1, maintenance=maintenance, stage_only=True)
        self.sync.recover_original(self.row['id'])
        self.assertEqual([], self.events)
        journal = self.node.private / 'maintenance/current.json'
        self.assertFalse(journal.exists())

        self.installer.prefetch_images.side_effect = None
        self.installer.prefetch_images.return_value = ('new', Mock(), self.account_image)
        with patch('cluster_synchronization.UPDATE_GATE.state', return_value=gate):
            result = self.sync.install(self.installer, self.row['id'], 1, maintenance=maintenance, stage_only=True)
            self.assertEqual('waiting_for_platform', result['phase'])
            result = self.sync.install(self.installer, self.row['id'], 1, maintenance=maintenance)
        self.assertEqual('prepared', result['state'])
        self.assertEqual(['stop', 'rename', 'install'], self.events)

    def test_platform_restart_requires_original_host_resume_for_current_boot(self) -> None:
        """重启核对保留已冻结备份，宿主明确恢复后才换批。:return: None。"""
        self.service.store.save_preparation(self.row['id'], 1, {'state': 'preparing', 'target_release': 'new'})
        directory = self.node.private / 'maintenance'
        directory.mkdir(parents=True)
        job = {'phase': 'backed_up', 'platform_operation': 'original', 'platform_epoch': 'epoch',
            'target_release': 'new', 'resume_boot_id': 'previous-boot'}
        (directory / 'current.json').write_text(json.dumps(job))
        self.service.prepare_node = Mock()
        gate = {'phase': 'blocked', 'operation_id': 'original', 'epoch': 'epoch'}
        with patch('cluster_synchronization.UPDATE_GATE.state', return_value=gate):
            self.sync.synchronize()
            self.service.prepare_node.assert_not_called()
            job['resume_boot_id'] = self.sync.boot_id
            (directory / 'current.json').write_text(json.dumps(job))
            self.sync.synchronize()
            self.service.prepare_node.assert_called_once_with(self.row['id'], 1, automatic=True,
                maintenance={'operation_id': 'original', 'epoch': 'epoch'})

    def test_paused_export_can_update_pristine_target_and_keep_original_migration(self) -> None:
        """源已隔离且目标尚无副本时，先更新空目标以恢复原迁移。:return: None。"""
        operation = 'c' * 32
        record = {'last_confirmed_phase': 'source_fenced', 'receipts': {'source_fenced': {}}, 'checkpoints': {}}
        with self.fixture.database() as connection:
            connection.execute("INSERT INTO accounts(id,name,profile_path) VALUES(1,'synthetic','profiles/synthetic')")
            connection.execute("INSERT INTO node_migrations(operation_id,account_id,source_node_id,target_node_id,phase,record_json,created_at,updated_at) VALUES(?,1,1,?,'reconcile',?,0,0)",
                (operation, self.row['id'], json.dumps(record)))
        self.node._command = Mock(return_value=b'{"pristine":true}')
        self.assertEqual('prepared', self.sync.install(self.installer, self.row['id'], 1)['state'])
        with self.fixture.database() as connection:
            migration = connection.execute('SELECT phase,record_json FROM node_migrations WHERE operation_id=?', (operation,)).fetchone()
        self.assertEqual('reconcile', migration['phase'])
        self.assertEqual(record, json.loads(migration['record_json']))

    def test_component_lock_and_migration_lock_exclude_each_other(self) -> None:
        """两端迁移实际占锁时，组件安装复用原状态并等待；释放后可继续。:return: None。"""
        migration = {'source_node_id': 1, 'target_node_id': self.row['id']}
        with self.service.migration_nodes(migration):
            self.assertTrue(self.service.operation_locks[self.row['id']].locked())
            with self.assertRaisesRegex(ValueError, '同步'):
                with self.service.migration_nodes(migration):
                    self.fail('相同节点的第二项操作必须等待')
        self.assertFalse(self.service.operation_locks[self.row['id']].locked())

    def test_bound_restore_uses_actual_account_release_for_transport_receipt(self) -> None:
        """控制镜像独立更新时，发送绑定仍按实际账号镜像批次核验。:return: None。"""
        self.old.attrs['Config'] = {'Env': ['V3_RELEASE=new-control', 'V3_ACCOUNT_RELEASE=original-account']}
        account, environment, _ = self._seed_remote_cc(1, gateway_id=7, generation=3)
        self._cc_gateway_mock([7])
        job = {'job_id': 'd' * 32, 'node_id': self.row['id'], 'node_key': self.row['node_key'], 'fences': {},
            'accounts': [{'account': account, 'environment': environment}], 'target_release': 'new-control', 'phase': 'restoring'}
        self.service.build_preparation = Mock(return_value=SimpleNamespace(gateway_config={
            'account_id': 7, 'platform': 'claude_code', 'auth_type': 'oauth', 'status': 'active'}))
        self.service.deliver_preparation = Mock(return_value={'binding': {'release_id': 'original-account'}})
        self.service._adopt_remote = Mock()
        assignment = {'node_id': self.row['id'], 'revision': 2}
        with patch.object(self.service.store, 'assignment', return_value=assignment):
            self.sync._restore_accounts(self.node, self.name, job, preserve=False)
        self.assertEqual('original-account', self.service._adopt_remote.call_args.kwargs['expected_release'])
        projected = self.service.build_preparation.call_args.args[0]
        self.assertNotIn('assignment_phase', projected)
        self.assertNotIn('assignment_revision', projected)

    def _seed_remote_agy(self, account_id: int = 26, *, state: str = 'ready', generation: int = 4) -> str:
        """在当前 SSH 节点登记一个合成 AGY 账号及三角色容器。@param account_id 网关账号。@param state 环境状态。@param generation 代次。@return 环境 ID。"""
        eid = f'{account_id:032x}'
        fingerprint = json.dumps({'hostname': f'agy-{account_id}', 'machine_id': '1' * 32,
            'mac': '02:00:00:00:00:26', 'tz': 'UTC', 'lang': 'en_US.UTF-8'})
        with self.fixture.database() as connection:
            connection.execute(
                "INSERT INTO account_environments(environment_id,name,fingerprint_json,generation,isolation_version,state,"
                "container_id,network_container_id,sender_container_id) VALUES(?,?,?, ?,2,?, ?,?,?)",
                (eid, f'agy:{account_id}', fingerprint, generation, state,
                 f'old-cli-{account_id}', f'old-net-{account_id}', f'old-snd-{account_id}'))
            connection.execute(
                "INSERT INTO platform_api_environments(gateway_account_id,environment_id,platform) VALUES(?,?,'antigravity')",
                (account_id, eid))
            connection.execute(
                "UPDATE agy_node_assignments SET node_id=?,revision=2,phase='ready' WHERE account_id=?",
                (self.row['id'], account_id))
        return eid

    def _agy_gateway_mock(self, account_id: int, *, status: str = 'active') -> list[tuple[str, str, dict | None]]:
        """模拟网关 AGY 租约与配置读取并记录调用序列。@param account_id 网关账号。@param status 账号状态。@return 调用记录。"""
        calls = []
        state = {'holders': [], 'active': 0, 'importing': 0, 'waiting': 0}

        def request(method, path, body=None, **kwargs):
            calls.append((method, path, body))
            if path == f'/admin/runtime/accounts/{account_id}/config':
                return {'account_id': account_id, 'platform': 'antigravity', 'auth_type': 'oauth',
                    'status': status, 'concurrency': 2, 'proxy_url': 'http://127.0.0.1:8080',
                    'credential_state': {'phase': 'ready'}}
            if path == f'/admin/runtime/accounts/{account_id}/lease':
                if method == 'GET':
                    return dict(state)
                action = body['operation']
                if action == 'prepare':
                    state['holders'] = [{'owner': body['owner'], 'generation': 'lease-gen-1'}]
                elif action == 'release':
                    state['holders'] = []
                return dict(state)
            raise AssertionError(f'意外网关请求 {method} {path}')

        self.sync.gateway._request.side_effect = request
        return calls

    def test_agy_remote_account_upgrades_in_place_without_migrating_to_local(self) -> None:
        """SSH 节点承载活跃 AGY 账号时原地排空、停机、换批并重建恢复，不要求迁回本机。:return: None。"""
        self._assert_remote_agy_upgrade()

    def test_inactive_cc_install_completes_and_restores_agy_on_the_same_node(self) -> None:
        """整次节点升级按原租约停用 CC、继续恢复同节点 AGY，原作业完整结束。@return 无。"""
        _, roles = self._inactive_cc_job()
        cc_request = self.sync.gateway._request.side_effect
        self.sync.version = lambda _: '2.1.293'
        self.node.fence_environment = Mock(side_effect=lambda name, payload: {
            'protocol': 1, **payload, 'phase': 'fenced', 'stopped_containers': [role.id for role in roles]})

        def read_identity(command, **kwargs):
            if 'node-fence.json' in command:
                return json.dumps({'protocol': 1, **self.node.fence_environment.call_args.args[1], 'phase': 'cancelled'}).encode()
            return b'{"device_id":"dev","account_uuid":"uuid","source":"home"}'

        self.node._command.side_effect = read_identity
        self._assert_remote_agy_upgrade(roles, cc_request)
        finished = json.loads((self.node.private / 'maintenance/current.json').read_text())
        self.assertEqual('completed', finished['phase'])
        self.assertEqual(['21'], finished['source_restored'])
        self.assertEqual(['26'], finished['agy_restored'])
        self.assertEqual(['restore-source'], [call.args[2] for call in self.node.migration_environment.call_args_list])
        self.service.deliver_preparation.assert_not_called()
        for role in roles:
            role.start.assert_not_called()
        self.assertTrue(any(call.args[0] == 'POST' and call.args[1] == '/admin/runtime/accounts/23/lease'
            and call.args[2]['operation'] == 'release' for call in self.sync.gateway._request.call_args_list))

    def _assert_remote_agy_upgrade(self, cc_roles=(), cc_request=None) -> None:
        """通过实际安装入口核对 AGY 复原。@param cc_roles 同节点的 CC 角色。@param cc_request 原网关请求。@return 无。"""
        eid = self._seed_remote_agy(26, state='ready', generation=4)
        gw_calls = self._agy_gateway_mock(26)
        if cc_request:
            agy_request = self.sync.gateway._request.side_effect
            self.sync.gateway._request.side_effect = lambda method, path, *args: (
                agy_request if '/accounts/26/' in path else cc_request)(method, path, *args)
        self.old.attrs['Config'] = {'Env': ['V3_ACCOUNT_IMAGE=old:account', 'V3_ACCOUNT_RELEASE=old-account']}
        self.remote.images.get.return_value.attrs = {'Id': 'sha256:' + 'a' * 64, 'Config': {'Labels': {
            'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': 'old-account'}}}
        new_control = Mock(id='new-control', attrs={'Config': {'Env': ['V3_ACCOUNT_IMAGE=new:account', 'V3_ACCOUNT_RELEASE=new-account']}})
        agy_roles = [Mock(id=cid, labels={**self.old.labels, 'vibebench.environment': eid, 'vibebench.role': role},
            attrs={'State': {'Running': False, 'Pid': 0}})
            for cid, role in [('old-cli-26', 'account'), ('old-net-26', 'account-network'), ('old-snd-26', 'account-sender')]]
        switched = {'done': False}

        def prepare_control(*args, **kwargs):
            switched['done'] = True
            self.events.append('install')
            return {'state': 'prepared', 'release': 'new', 'account_release': 'new-account', 'protocol': 1}

        self.installer.prepare.side_effect = prepare_control
        self.remote.containers.get.side_effect = lambda key: new_control if switched['done'] and key == self.name else (
            self.old if key in (self.old.id, self.old.name) else (_ for _ in ()).throw(NotFound('missing')))
        self.remote.containers.list.side_effect = lambda **opts: [self.old, *cc_roles, *agy_roles] if opts.get('all') else []
        self.node.sender_socket = Mock(return_value=self.fixture.root / 'agy-26.sock')
        agy_ops = []

        def agy_rpc(container, payload, operation):
            agy_ops.append((operation, payload))
            if operation == 'agy-capacity-state':
                return {'protocol': 1, **payload, 'receipt': None}
            if operation == 'agy-fence':
                return {'protocol': 1, **payload, 'phase': 'fenced', 'stopped_containers': [c.id for c in agy_roles]}
            if operation == 'agy-restore-source':
                return {'protocol': 1, **payload, 'phase': 'restored'}
            if operation == 'agy-prepare':
                updated = {**payload['environment'], 'generation': 5, 'state': 'ready',
                    'container_id': 'new-cli-26', 'network_container_id': 'new-net-26', 'sender_container_id': 'new-snd-26'}
                return {'protocol': 1, 'node_key': self.row['node_key'], 'assignment_revision': 2,
                    'environment': updated, 'sender_address': '172.18.0.26',
                    'binding': {'account_id': 26, 'environment_id': eid, 'generation': 5,
                        'release_id': 'new-account', 'secret': 's' * 40}}
            raise AssertionError(f'意外 AGY 操作 {operation}')

        self.node.agy_environment = Mock(side_effect=agy_rpc)
        result = self.sync.install(self.installer, self.row['id'], 1)
        self.assertEqual('prepared', result['state'])
        self.assertEqual(['agy-capacity-state', 'agy-fence', 'agy-restore-source', 'agy-prepare'],
            [op for op, _ in agy_ops])
        prepare_call = next(body for m, p, body in gw_calls if m == 'POST' and body and body.get('operation') == 'prepare')
        self.assertTrue(prepare_call['owner'].startswith('maintenance:node-sync:'))
        self.assertIn(':agy:26', prepare_call['owner'])
        self.assertTrue(any(m == 'POST' and body and body.get('operation') == 'release' for m, _, body in gw_calls))
        with self.fixture.database() as connection:
            row = connection.execute('SELECT generation,state,container_id,network_container_id,sender_container_id '
                'FROM account_environments WHERE environment_id=?', (eid,)).fetchone()
            self.assertEqual(tuple(row), (5, 'ready', 'new-cli-26', 'new-net-26', 'new-snd-26'))
        entry = self.service.transports.entries.get((self.row['node_key'], eid, 2))
        self.assertIsNotNone(entry)
        self.assertTrue(entry.agy)
        self.assertEqual((entry.generation, entry.release_id), (5, 'new-account'))

    def test_agy_remote_sync_rolls_back_and_restores_original_on_control_failure(self) -> None:
        """新控制启动失败时回滚原节点控制容器并按原批次恢复 AGY 账号。:return: None。"""
        eid = self._seed_remote_agy(27, state='ready', generation=4)
        self._agy_gateway_mock(27)
        self.old.attrs['Config'] = {'Env': ['V3_ACCOUNT_IMAGE=old:account', 'V3_ACCOUNT_RELEASE=old-account']}
        self.remote.images.get.return_value.attrs = {'Id': 'sha256:' + 'a' * 64, 'Config': {'Labels': {
            'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': 'old-account'}}}
        agy_roles = [Mock(id=cid, labels={**self.old.labels, 'vibebench.environment': eid, 'vibebench.role': role},
            attrs={'State': {'Running': False, 'Pid': 0}})
            for cid, role in [('old-cli-27', 'account'), ('old-net-27', 'account-network'), ('old-snd-27', 'account-sender')]]
        self.remote.containers.list.side_effect = lambda **opts: [self.old, *agy_roles] if opts.get('all') else []
        self.installer.prepare.side_effect = RuntimeError('合成控制启动失败')
        self.node.sender_socket = Mock(return_value=self.fixture.root / 'agy-27.sock')
        agy_ops = []

        def agy_rpc(container, payload, operation):
            agy_ops.append(operation)
            if operation == 'agy-capacity-state':
                return {'protocol': 1, **payload, 'receipt': None}
            if operation == 'agy-fence':
                return {'protocol': 1, **payload, 'phase': 'fenced', 'stopped_containers': [c.id for c in agy_roles]}
            if operation == 'agy-restore-source':
                return {'protocol': 1, **payload, 'phase': 'restored'}
            if operation == 'agy-prepare':
                return {'protocol': 1, 'node_key': self.row['node_key'], 'assignment_revision': 2,
                    'environment': payload['environment'], 'sender_address': '172.18.0.27',
                    'binding': {'account_id': 27, 'environment_id': eid, 'generation': 4,
                        'release_id': 'old-account', 'secret': 'r' * 40}}
            raise AssertionError(operation)

        self.node.agy_environment = Mock(side_effect=agy_rpc)
        with self.assertRaisesRegex(RuntimeError, '合成控制启动失败'):
            self.sync.install(self.installer, self.row['id'], 1)
        self.assertEqual(['agy-capacity-state', 'agy-fence', 'agy-restore-source', 'agy-prepare'], agy_ops)
        self.assertEqual('running', self.old.status)
        self.assertEqual('rolled_back', json.loads((self.node.private / 'maintenance/current.json').read_text())['phase'])
        entry = self.service.transports.entries.get((self.row['node_key'], eid, 2))
        self.assertIsNotNone(entry)
        self.assertEqual((entry.generation, entry.release_id), (4, 'old-account'))

    def test_agy_remote_stopped_account_clears_stale_containers_on_image_change(self) -> None:
        """停机中的远程 AGY 账号在账号镜像换批时原地摘除旧容器，保持停机不强制唤醒。:return: None。"""
        eid = self._seed_remote_agy(28, state='stopped', generation=3)
        self._agy_gateway_mock(28)
        self.old.attrs['Config'] = {'Env': ['V3_ACCOUNT_IMAGE=old:account', 'V3_ACCOUNT_RELEASE=old-account']}
        self.remote.images.get.return_value.attrs = {'Id': 'sha256:' + 'a' * 64, 'Config': {'Labels': {
            'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': 'old-account'}}}
        new_control = Mock(id='new-control', attrs={'Config': {'Env': ['V3_ACCOUNT_IMAGE=new:account', 'V3_ACCOUNT_RELEASE=new-account']}})
        agy_roles = [Mock(id=cid, labels={**self.old.labels, 'vibebench.environment': eid, 'vibebench.role': role},
            attrs={'State': {'Running': False, 'Pid': 0}})
            for cid, role in [('old-cli-28', 'account'), ('old-net-28', 'account-network'), ('old-snd-28', 'account-sender')]]
        switched = {'done': False}

        def prepare_control(*args, **kwargs):
            switched['done'] = True
            return {'state': 'prepared', 'release': 'new', 'account_release': 'new-account', 'protocol': 1}

        self.installer.prepare.side_effect = prepare_control
        self.remote.containers.get.side_effect = lambda key: new_control if switched['done'] and key == self.name else (
            self.old if key in (self.old.id, self.old.name) else (_ for _ in ()).throw(NotFound('missing')))
        self.remote.containers.list.side_effect = lambda **opts: [self.old, *agy_roles] if opts.get('all') else []
        agy_ops = []

        def agy_rpc(container, payload, operation):
            agy_ops.append((operation, payload))
            if operation == 'agy-capacity-state':
                return {'protocol': 1, **payload, 'receipt': None}
            if operation == 'agy-fence':
                return {'protocol': 1, **payload, 'phase': 'fenced', 'stopped_containers': [c.id for c in agy_roles]}
            if operation == 'agy-restore-source':
                return {'protocol': 1, **payload, 'phase': 'restored'}
            if operation == 'agy-control':
                self.assertEqual(payload['action'], 'rebuild')
                with self.fixture.database() as connection:
                    stored = dict(connection.execute('SELECT * FROM account_environments WHERE environment_id=?', (eid,)).fetchone())
                return {'protocol': 1, 'node_key': self.row['node_key'], 'account_id': 28,
                    'environment_id': eid, 'assignment_revision': 2, 'generation': 3,
                    'value': {'ok': True},
                    'environment': {**stored, 'gateway_account_id': 28, 'platform': 'antigravity',
                        'state': 'stopped', 'container_id': None, 'network_container_id': None, 'sender_container_id': None}}
            raise AssertionError(operation)

        self.node.agy_environment = Mock(side_effect=agy_rpc)
        result = self.sync.install(self.installer, self.row['id'], 1)
        self.assertEqual('prepared', result['state'])
        self.assertEqual(['agy-capacity-state', 'agy-fence', 'agy-restore-source', 'agy-control'], [op for op, _ in agy_ops])
        with self.fixture.database() as connection:
            row = connection.execute('SELECT generation,state,container_id,network_container_id,sender_container_id '
                'FROM account_environments WHERE environment_id=?', (eid,)).fetchone()
            self.assertEqual(tuple(row), (3, 'stopped', None, None, None))

    def test_agy_remote_sync_guards_pending_migration_streams_and_uses_install_gate(self) -> None:
        """活跃 AGY 迁移与在途流顺延换批；滚动安装门禁冻结时沿容器内专用入口隔离 AGY。:return: None。"""
        eid = self._seed_remote_agy(29, state='ready', generation=2)
        self._agy_gateway_mock(29)
        self.old.id = 'a' * 64
        self.old.attrs['Config'] = {'Env': ['V3_ACCOUNT_IMAGE=old:account', 'V3_ACCOUNT_RELEASE=old-account']}
        self.remote.images.get.return_value.attrs = {'Id': 'sha256:' + 'a' * 64, 'Config': {'Labels': {
            'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': 'old-account'}}}
        self.service.transports.account_active[(True, 29)] = 1
        with self.assertRaisesRegex(NodeSynchronizationWait, '在途连接'):
            self.sync.install(self.installer, self.row['id'], 1)
        self.service.transports.account_active.clear()
        with self.fixture.database() as connection:
            connection.execute("INSERT INTO agy_node_migrations(operation_id,account_id,source_node_id,target_node_id,phase,"
                "record_json,created_at,updated_at) VALUES(?,29,?,1,'draining','{}',0,0)", ('a' * 32, self.row['id']))
        with self.assertRaisesRegex(NodeSynchronizationWait, '未结束的 AGY 迁移'):
            self.sync.install(self.installer, self.row['id'], 1)
        with self.fixture.database() as connection:
            connection.execute('DELETE FROM agy_node_migrations')

        new_control = Mock(id='b' * 64, attrs={'Config': {'Env': ['V3_ACCOUNT_IMAGE=new:account', 'V3_ACCOUNT_RELEASE=new-account']}})
        agy_roles = [Mock(id=cid, labels={**self.old.labels, 'vibebench.environment': eid, 'vibebench.role': role},
            attrs={'State': {'Running': False, 'Pid': 0}})
            for cid, role in [('old-cli-29', 'account'), ('old-net-29', 'account-network'), ('old-snd-29', 'account-sender')]]
        switched = {'done': False}
        self.installer.prepare.side_effect = lambda *a, **kw: switched.update(done=True) or {
            'state': 'prepared', 'release': 'new', 'account_release': 'new-account',
            'container_id': new_control.id, 'protocol': 1}
        self.remote.containers.get.side_effect = lambda key: new_control if switched['done'] and key == self.name else (
            self.old if key in (self.old.id, self.old.name) else (_ for _ in ()).throw(NotFound('missing')))
        self.remote.containers.list.side_effect = lambda **opts: [self.old, *agy_roles] if opts.get('all') else []
        gate_op = str(uuid.uuid4())
        gate_rev = str(uuid.uuid4())

        def gate_exec(container, payload, operation):
            self.assertEqual(operation, 'platform-gate')
            if payload['action'] == 'read':
                return {'protocol': 1, 'node_key': self.row['node_key'], 'deployment': 'synthetic',
                    'active': 0, 'phase': 'idle', 'revision': gate_rev}
            if payload['action'] == 'freeze':
                return {'protocol': 1, 'node_key': self.row['node_key'], 'deployment': 'synthetic',
                    'active': 0, 'phase': 'blocked', 'operation_id': payload['operation_id'],
                    'epoch': payload['epoch'], 'revision': str(uuid.uuid4())}
            return {'protocol': 1, 'node_key': self.row['node_key'], 'deployment': 'synthetic',
                'active': 0, 'phase': 'idle', 'operation_id': None, 'epoch': payload['epoch'], 'revision': str(uuid.uuid4())}

        self.node.execution_environment = Mock(side_effect=gate_exec)
        self.node.fence_agy_environment_for_install = Mock(side_effect=lambda cid, payload, gate: {
            'protocol': 1, **payload, 'phase': 'fenced', 'stopped_containers': [c.id for c in agy_roles]})
        self.node.sender_socket = Mock(return_value=self.fixture.root / 'agy-29.sock')
        self.node.agy_environment = Mock(side_effect=lambda container, payload, op: (
            {'protocol': 1, **payload, 'receipt': None} if op == 'agy-capacity-state'
            else {'protocol': 1, **payload, 'phase': 'restored'} if op == 'agy-restore-source'
            else {'protocol': 1, 'node_key': self.row['node_key'], 'assignment_revision': 2,
                'environment': {**payload['environment'], 'generation': 3, 'state': 'ready',
                    'container_id': 'new-cli-29', 'network_container_id': 'new-net-29', 'sender_container_id': 'new-snd-29'},
                'sender_address': '172.18.0.29',
                'binding': {'account_id': 29, 'environment_id': eid, 'generation': 3,
                    'release_id': 'new-account', 'secret': 't' * 40}}))
        record = {'operation_id': gate_op, 'epoch': str(uuid.uuid4()), 'control_release': 'new',
            'account_release': 'new-account', 'tui_install_nodes': {
                str(self.row['id']): {'node_key': self.row['node_key'], 'revision': 1, 'release': 'old', 'environments': {}}}}
        with patch('cluster_synchronization.tui_install_record', return_value=record):
            result = self.sync.install(self.installer, self.row['id'], 1)
        self.assertEqual('prepared', result['state'])
        self.node.fence_agy_environment_for_install.assert_called_once()

    def test_agy_environment_snapshot_verifies_remote_roles_and_origin(self) -> None:
        """全量平台维护与更新页读取远程 AGY 环境时，核对实际三角色标签、镜像与空闲态。:return: None。"""
        eid = self._seed_remote_agy(30, state='ready', generation=4)
        self._agy_gateway_mock(30)
        image_id = 'sha256:' + 'f' * 64
        self.service.store.save_preparation(self.row['id'], 1, {'state': 'prepared', 'release': 'new',
            'account_reference': 'new:account', 'account_image_id': image_id})
        containers = {cid: Mock(id=cid, status='running',
            labels={'vibebench.product': 'v3', 'vibebench.deployment': 'synthetic', 'vibebench.environment': eid,
                'vibebench.cluster-node': self.row['node_key'], 'vibebench.role': role, 'vibebench.release': 'new-account'},
            attrs={'Image': image_id, 'State': {'Running': True, 'Pid': 42}})
            for cid, role in [('old-cli-30', 'account'), ('old-net-30', 'account-network'), ('old-snd-30', 'account-sender')]}
        self.remote.containers.get.side_effect = lambda cid: containers[cid]
        self.node.agy_environment = Mock(side_effect=lambda container, payload, op: (
            {'protocol': 1, **payload, 'environment': {'environment_id': eid, 'gateway_account_id': 30,
                'generation': 4, 'busy': False, 'role_status': {'cli': 'running', 'network': 'running', 'sender': 'running'}}}
            if op == 'agy-inspect' else {'protocol': 1, **payload, 'receipt': None}))
        with self.fixture.database() as connection:
            row = dict(connection.execute('SELECT * FROM account_environments WHERE environment_id=?', (eid,)).fetchone())
        assignment = {'account_id': 30, 'node_id': self.row['id'], 'revision': 2, 'phase': 'ready',
            'kind': 'ssh', 'node_key': self.row['node_key']}
        with patch.dict('os.environ', {'V3_ACCOUNT_IMAGE': 'new:account'}):
            snapshot = self.sync.agy_environment_snapshot(row, assignment, quiescent=True)
        self.assertEqual((snapshot['node_kind'], snapshot['platform'], snapshot['gateway_account_id']), ('ssh', 'antigravity', 30))
        self.assertEqual(snapshot['origin']['release'], 'new-account')
        self.assertTrue(snapshot['origin']['verified'])
        self.assertEqual(set(snapshot['roles']), {'cli', 'network', 'sender'})

    def test_manually_disabled_agy_does_not_wake_when_healthy(self) -> None:
        """反重力账号整体停用时，即便凭据正常也保持停止。@return 无。"""
        self._seed_remote_agy(26, state='ready', generation=4)
        self.old.attrs['Config'] = {'Env': ['V3_ACCOUNT_RELEASE=old-account']}
        self.sync.gateway._request.return_value = {'account_id': 26, 'platform': 'antigravity',
            'auth_type': 'oauth', 'credential_state': {'phase': 'ready'}, 'status': 'active', 'work_enabled': False}
        self.node.agy_environment = Mock()
        job = {'node_id': self.row['id'], 'node_key': self.row['node_key'], 'old_account_release': 'old-account',
            'agy_accounts': self.sync._agy_rows(self.row['id'])}
        self.sync._restore_agy_accounts(self.node, self.name, job)
        self.node.agy_environment.assert_not_called()
        with self.fixture.database() as connection:
            self.assertEqual('stopped', connection.execute(
                'SELECT state FROM account_environments WHERE account_id IS NULL').fetchone()[0])

    def test_agy_restore_retry_skips_already_cleared_or_restored_when_inactive(self) -> None:
        """恢复中断重试时，已清理或已恢复的 AGY 账号即使随后停用也不回写旧容器或重复重建。:return: None。"""
        eid_cleared = self._seed_remote_agy(31, state='ready', generation=4)
        eid_restored = self._seed_remote_agy(32, state='ready', generation=5)
        with self.fixture.database() as connection:
            env_cleared = dict(connection.execute('SELECT * FROM account_environments WHERE environment_id=?', (eid_cleared,)).fetchone())
            env_restored = dict(connection.execute('SELECT * FROM account_environments WHERE environment_id=?', (eid_restored,)).fetchone())
            # 模拟上一轮已清理 #31（容器清空）且已将 #32 升到新代次 6。
            connection.execute("UPDATE account_environments SET state='stopped',container_id=NULL,network_container_id=NULL,"
                "sender_container_id=NULL WHERE environment_id=?", (eid_cleared,))
            connection.execute("UPDATE account_environments SET generation=6,container_id='new-cli-32',network_container_id='new-net-32',"
                "sender_container_id='new-snd-32' WHERE environment_id=?", (eid_restored,))
        env_cleared.update(account_id=None, gateway_account_id=31, platform='antigravity')
        env_restored.update(account_id=None, gateway_account_id=32, platform='antigravity')
        new_control = Mock(id='new-control', attrs={'Config': {'Env': ['V3_ACCOUNT_IMAGE=new:account', 'V3_ACCOUNT_RELEASE=new-account']}})
        self.remote.containers.get.side_effect = lambda key: new_control if key == self.name else (_ for _ in ()).throw(NotFound('missing'))
        self.sync.gateway._request.side_effect = lambda method, path, body=None, **kw: {
            'account_id': 31 if '/31/' in path else 32, 'platform': 'antigravity', 'auth_type': 'oauth',
            'status': 'disabled', 'concurrency': 2, 'proxy_url': 'http://127.0.0.1:8080',
            'credential_state': {'phase': 'ready'}}
        self.node.agy_environment = Mock(side_effect=AssertionError('不应重复调用节点 AGY 操作'))
        job = {'job_id': uuid.uuid4().hex, 'node_id': self.row['id'], 'node_key': self.row['node_key'],
            'old_account_release': 'old-account', 'journal': str(self.node.private / 'maintenance/current.json'),
            'agy_fences': {}, 'agy_source_restored': ['31', '32'], 'agy_cleared': ['31'], 'agy_restored': ['32'],
            'agy_accounts': [
                {'account_id': 31, 'assignment_revision': 2, 'assignment_phase': 'ready', 'environment': env_cleared},
                {'account_id': 32, 'assignment_revision': 2, 'assignment_phase': 'ready', 'environment': env_restored}]}
        self.sync._restore_agy_accounts(self.node, self.name, job, preserve=True)
        with self.fixture.database() as connection:
            row31 = connection.execute('SELECT state,container_id FROM account_environments WHERE environment_id=?', (eid_cleared,)).fetchone()
            row32 = connection.execute('SELECT generation,container_id FROM account_environments WHERE environment_id=?', (eid_restored,)).fetchone()
            self.assertEqual(tuple(row31), ('stopped', None))
            self.assertEqual(tuple(row32), (6, 'new-cli-32'))

    def test_restore_platform_snapshot_restores_remote_agy_via_prepare(self) -> None:
        """平台快照原地恢复时，不绕过容量与状态提前拉起 AGY 容器，而是经 agy-restore-source 与 agy-prepare 恢复。:return: None。"""
        eid = self._seed_remote_agy(33, state='ready', generation=4)
        self._agy_gateway_mock(33, status='disabled')
        with self.fixture.database() as connection:
            env = dict(connection.execute('SELECT * FROM account_environments WHERE environment_id=?', (eid,)).fetchone())
        env.update(account_id=None, gateway_account_id=33, platform='antigravity')
        self.old.attrs['Config'] = {'Env': ['V3_ACCOUNT_IMAGE=old:account', 'V3_ACCOUNT_RELEASE=old-account']}
        agy_roles = [Mock(id=cid, labels={**self.old.labels, 'vibebench.environment': eid, 'vibebench.role': role},
            attrs={'State': {'Running': False, 'Pid': 0}})
            for cid, role in [('old-cli-33', 'account'), ('old-net-33', 'account-network'), ('old-snd-33', 'account-sender')]]
        role_map = {c.id: c for c in agy_roles}
        self.remote.containers.get.side_effect = lambda key: (
            self.old if key in (self.old.id, self.old.name)
            else role_map[key] if key in role_map else (_ for _ in ()).throw(NotFound('missing')))
        self.remote.containers.list.side_effect = lambda **opts: [self.old, *agy_roles] if opts.get('all') else []
        self.node.observe = Mock()
        agy_ops = []
        self.node.agy_environment = Mock(side_effect=lambda container, payload, op: agy_ops.append(op) or {
            'protocol': 1, **payload, 'phase': 'restored'})
        op_id, epoch = str(uuid.uuid4()), str(uuid.uuid4())
        import hashlib
        job = {'job_id': uuid.uuid4().hex, 'node_id': self.row['id'], 'node_key': self.row['node_key'],
            'config_sha256': hashlib.sha256(self.service.store.get(self.row['id'])['config_json'].encode()).hexdigest(),
            'old_release': 'old', 'old_account_release': 'old-account', 'old_container': self.old.id,
            'old_image': 'old-image', 'old_running': True, 'data_policy': 'in_place', 'phase': 'backed_up',
            'platform_operation': op_id, 'platform_epoch': epoch, 'accounts': [], 'fences': {},
            'agy_fences': {'33': {'operation_id': 'b' * 32, 'node_key': self.row['node_key'], 'account_id': 33,
                'environment_id': eid, 'assignment_revision': 2, 'generation': 4}},
            'agy_accounts': [{'account_id': 33, 'assignment_revision': 2, 'assignment_phase': 'ready', 'environment': env}],
            'journal': str(self.node.private / 'maintenance/current.json')}
        atomic_json(self.node.private / 'maintenance/current.json', job)
        with patch('cluster_synchronization.UPDATE_GATE.state', return_value={
                'phase': 'blocked', 'operation_id': op_id, 'epoch': epoch, 'active': 0}):
            orig_request = self.sync.gateway._request.side_effect
            self.sync.gateway._request.side_effect = lambda m, p, b=None, **kw: (
                {'phase': 'blocked', 'operation_id': op_id, 'epoch': epoch, 'active': 0}
                if p == '/admin/runtime/system-update/status' else orig_request(m, p, b, **kw))
            restored = self.sync.restore_platform_snapshot(self.row['id'])
        self.assertEqual(restored['state'], 'prepared')
        self.assertEqual(agy_ops, ['agy-restore-source'])
        for role in agy_roles:
            role.start.assert_not_called()
        with self.fixture.database() as connection:
            state = connection.execute('SELECT state FROM account_environments WHERE environment_id=?', (eid,)).fetchone()[0]
            self.assertEqual(state, 'stopped')

    def test_agy_lease_treats_post_404_as_wait(self) -> None:
        """AGY 账号在 GET 与 POST prepare 之间并发删除时，_agy_lease 转为退役等待。:return: None。"""
        calls = []

        def gateway_request(method, path, body=None, **kw):
            calls.append((method, path, body))
            if method == 'GET':
                return {'holders': [], 'active': 0, 'importing': 0}
            raise HTTPError(path, 404, 'Not Found', {}, None)

        self.sync.gateway._request.side_effect = gateway_request
        job = {'job_id': uuid.uuid4().hex, 'node_id': self.row['id'], 'node_key': self.row['node_key'],
            'journal': str(self.node.private / 'maintenance/current.json')}
        with self.assertRaisesRegex(NodeSynchronizationWait, '退役清理'):
            with self.sync._agy_lease({'account_id': 36}, job):
                pass
        self.assertEqual([method for method, _, _ in calls], ['GET', 'POST'])

    def test_agy_restore_retry_recovers_missing_journal_marks_and_detects_image_ref_change(self) -> None:
        """日志写盘前中断重试时，按中央库代次与角色补记状态；同批次镜像引用变更时也摘除旧停机容器。:return: None。"""
        eid_cleared = self._seed_remote_agy(34, state='ready', generation=4)
        eid_restored = self._seed_remote_agy(35, state='ready', generation=5)
        eid_same_rel = self._seed_remote_agy(36, state='stopped', generation=2)
        with self.fixture.database() as connection:
            env_cleared = dict(connection.execute('SELECT * FROM account_environments WHERE environment_id=?', (eid_cleared,)).fetchone())
            env_restored = dict(connection.execute('SELECT * FROM account_environments WHERE environment_id=?', (eid_restored,)).fetchone())
            env_same_rel = dict(connection.execute('SELECT * FROM account_environments WHERE environment_id=?', (eid_same_rel,)).fetchone())
            # 模拟上一轮已将 #34 清空容器、已将 #35 升至代次 6，但在写入维护日志前中断。
            connection.execute("UPDATE account_environments SET state='stopped',container_id=NULL,network_container_id=NULL,"
                "sender_container_id=NULL WHERE environment_id=?", (eid_cleared,))
            connection.execute("UPDATE account_environments SET generation=6,container_id='new-cli-35',network_container_id='new-net-35',"
                "sender_container_id='new-snd-35' WHERE environment_id=?", (eid_restored,))
        for env, account_id in ((env_cleared, 34), (env_restored, 35), (env_same_rel, 36)):
            env.update(account_id=None, gateway_account_id=account_id, platform='antigravity')
        new_control = Mock(id='new-control', attrs={'Config': {'Env': ['V3_ACCOUNT_IMAGE=new:account', 'V3_ACCOUNT_RELEASE=same-account']}})
        self.remote.containers.get.side_effect = lambda key: new_control if key == self.name else (_ for _ in ()).throw(NotFound('missing'))
        self.sync.gateway._request.side_effect = lambda method, path, body=None, **kw: {
            'account_id': 34 if '/34/' in path else 35 if '/35/' in path else 36, 'platform': 'antigravity',
            'auth_type': 'oauth', 'status': 'disabled', 'concurrency': 2, 'proxy_url': 'http://127.0.0.1:8080',
            'credential_state': {'phase': 'ready'}}
        agy_calls = []

        def agy_rpc(container, payload, operation):
            agy_calls.append((operation, payload['account_id'], payload.get('action')))
            self.assertEqual((operation, payload['account_id'], payload.get('action')), ('agy-control', 36, 'rebuild'))
            return {'protocol': 1, 'node_key': self.row['node_key'], 'account_id': 36,
                'environment_id': eid_same_rel, 'assignment_revision': 2, 'generation': 2, 'value': {'ok': True},
                'environment': {**env_same_rel, 'state': 'stopped', 'container_id': None,
                    'network_container_id': None, 'sender_container_id': None}}

        self.node.agy_environment = Mock(side_effect=agy_rpc)
        job = {'job_id': uuid.uuid4().hex, 'node_id': self.row['id'], 'node_key': self.row['node_key'],
            'old_account_release': 'same-account', 'old_account_reference': 'old:account',
            'journal': str(self.node.private / 'maintenance/current.json'),
            'agy_fences': {}, 'agy_source_restored': ['34', '35', '36'],
            'agy_accounts': [
                {'account_id': 34, 'assignment_revision': 2, 'assignment_phase': 'ready', 'environment': env_cleared},
                {'account_id': 35, 'assignment_revision': 2, 'assignment_phase': 'ready', 'environment': env_restored},
                {'account_id': 36, 'assignment_revision': 2, 'assignment_phase': 'ready', 'environment': env_same_rel}]}
        self.sync._restore_agy_accounts(self.node, self.name, job, preserve=True)
        self.assertEqual(agy_calls, [('agy-control', 36, 'rebuild')])
        self.assertEqual(set(job['agy_cleared']), {'34', '36'})
        self.assertEqual(job['agy_restored'], ['35'])
        with self.fixture.database() as connection:
            row34 = connection.execute('SELECT state,container_id FROM account_environments WHERE environment_id=?', (eid_cleared,)).fetchone()
            row35 = connection.execute('SELECT generation,container_id FROM account_environments WHERE environment_id=?', (eid_restored,)).fetchone()
            row36 = connection.execute('SELECT state,container_id FROM account_environments WHERE environment_id=?', (eid_same_rel,)).fetchone()
            self.assertEqual(tuple(row34), ('stopped', None))
            self.assertEqual(tuple(row35), (6, 'new-cli-35'))
            self.assertEqual(tuple(row36), ('stopped', None))

    def _seed_remote_cc(self, account_id: int, *, gateway_id: int, generation: int, revision: int = 2,
                        state: str = 'ready', release: str = 'new-account', image_id: str | None = None) -> tuple[dict, dict, list]:
        """在当前 SSH 节点登记合成 CC 账号及三角色容器，供 restoring 重试测试使用。

        :param account_id: 中央账号 ID。
        :param gateway_id: 绑定网关账号 ID。
        :param generation: 中央当前代次。
        :param revision: 节点分配版本。
        :param state: 当前环境状态。
        :param release: 容器实际账号发行标签。
        :param image_id: 容器实际镜像 ID。
        :return: (账号行, 环境行, 三角色容器替身列表)。
        """
        eid = f'{account_id:032x}'
        name = f'acc-{account_id}'
        image_id = image_id or self.account_image.attrs['Id']
        fingerprint = json.dumps({'hostname': name, 'machine_id': '1' * 32,
            'mac': '02:00:00:00:00:16', 'tz': 'UTC', 'lang': 'en_US.UTF-8'})
        cids = (f'cli-{account_id}-{generation}', f'net-{account_id}-{generation}', f'snd-{account_id}-{generation}')
        with self.fixture.database() as connection:
            connection.execute(
                'INSERT INTO accounts(id,name,profile_path,cc2api_account_id) VALUES(?,?,?,?)',
                (account_id, name, f'profiles/{name}', gateway_id))
            connection.execute(
                'UPDATE account_node_assignments SET node_id=?,revision=?,phase=? WHERE account_id=?',
                (self.row['id'], revision, 'ready', account_id))
            connection.execute(
                'INSERT INTO account_environments(environment_id,account_id,name,fingerprint_json,generation,'
                'isolation_version,state,container_id,network_container_id,sender_container_id) '
                'VALUES(?,?,?,?,?,2,?,?,?,?)',
                (eid, account_id, name, fingerprint, generation, state, *cids))
            account_row = dict(connection.execute('SELECT * FROM accounts WHERE id=?', (account_id,)).fetchone())
            env_row = dict(connection.execute('SELECT * FROM account_environments WHERE environment_id=?', (eid,)).fetchone())
        account_row.update(assignment_revision=revision, assignment_phase='ready')
        roles = []
        for cid, role in zip(cids, ('account', 'account-network', 'account-sender')):
            container = Mock(id=cid, status='running', labels={
                'vibebench.product': 'v3', 'vibebench.deployment': 'synthetic',
                'vibebench.cluster-node': self.row['node_key'], 'vibebench.environment': eid,
                'vibebench.role': role, 'vibebench.release': release,
            })
            container.attrs = {'Image': image_id, 'State': {'Running': True, 'Pid': 200}}
            roles.append(container)
        return account_row, env_row, roles

    def _cc_gateway_mock(self, gateway_ids: list[int], *, statuses: dict | None = None,
                         work: dict | None = None) -> list[tuple[str, str, dict | None]]:
        """模拟网关 CC 账号租约及配置，记录所有请求供断言。

        :param gateway_ids: 绑定网关账号 ID 列表。
        :param statuses: 当前网关状态，默认启用。
        :param work: 独立的整体启停目标，默认启用。
        :return: 请求记录列表。
        """
        calls = []
        leases = {gid: {'holders': [], 'active': 0, 'importing': 0, 'tui_pending': False} for gid in gateway_ids}

        def request(method, path, body=None, **kwargs):
            calls.append((method, path, body))
            for gid in gateway_ids:
                if path == f'/admin/runtime/accounts/{gid}/lease':
                    state = leases[gid]
                    if method == 'GET':
                        return dict(state)
                    action = body['operation']
                    if action == 'prepare':
                        state['holders'] = [{'owner': body['owner'], 'generation': f'lease-{gid}'}]
                    elif action == 'release':
                        state['holders'] = []
                    return dict(state)
                if path == f'/admin/runtime/accounts/{gid}/config':
                    return {'account_id': gid, 'platform': 'claude_code', 'auth_type': 'oauth',
                        'status': (statuses or {}).get(gid, 'active'), 'proxy_url': ''}
                if method == 'GET' and path == f'/admin/accounts/{gid}/work-control':
                    return {'work_enabled': (work or {}).get(gid, True), 'api_accepting': False}
            raise AssertionError(f'意外网关请求 {method} {path}')

        self.sync.gateway._request.side_effect = request
        return calls

    def test_restoring_retry_recovers_rebuilt_accounts_and_backfills_missing_tui_install_target(self) -> None:
        """存量 restoring 作业中账号已升至 gen+1 且缺部分 tui_install_targets 时，重试跳过旧代次复用并干净收口。:return: None。"""
        specs = [(16, 116, 223, 224), (20, 120, 49, 50), (21, 121, 48, 49)]
        new_image = self.account_image.attrs['Id']
        job_id = '7' * 32
        install_op, install_epoch = str(uuid.uuid4()), str(uuid.uuid4())
        frozen_accounts, fences, tui_envs, role_map = [], {}, {}, {}
        live_rows = {}
        for acc_id, gw_id, old_gen, new_gen in specs:
            acc, live_env, roles = self._seed_remote_cc(acc_id, gateway_id=gw_id, generation=new_gen, release='new-account')
            live_rows[acc_id] = (acc, live_env)
            for container in roles:
                role_map[container.id] = container
            frozen_env = {**live_env, 'generation': old_gen}
            frozen_accounts.append({'account': acc, 'environment': frozen_env})
            fences[str(acc_id)] = {
                'operation_id': job_id, 'node_key': self.row['node_key'], 'account_id': acc_id,
                'environment_id': live_env['environment_id'], 'assignment_revision': 2, 'generation': old_gen,
            }
            tui_envs[live_env['environment_id']] = {
                'account_id': acc_id, 'gateway_account_id': gw_id, 'generation': old_gen,
            }
        self._cc_gateway_mock([gw_id for _, gw_id, _, _ in specs])

        new_control = Mock(id='new-control', status='running', labels={**self.old.labels, 'vibebench.release': 'new'})
        new_control.name = self.name
        new_control.attrs = {
            'Image': 'new-control-image',
            'Config': {'Env': ['V3_RELEASE=new', 'V3_ACCOUNT_RELEASE=new-account', 'V3_ACCOUNT_IMAGE=repo/account:new']},
            'Mounts': [{'Destination': '/data', 'Source': self.fixture.config['data_root'], 'RW': True}],
            'State': {'Running': True, 'Pid': 300},
        }
        self.remote.images.get.return_value = Mock(id=new_image)

        def lookup(key):
            if key == self.name or key == new_control.id:
                return new_control
            if key == self.old.id:
                return self.old
            if key in role_map:
                return role_map[key]
            raise NotFound(key)

        self.remote.containers.get.side_effect = lookup
        journal = self.node.private / 'maintenance/current.json'
        private_directory(journal.parent)
        stored_node = self.service.store.get(self.row['id'])
        # 复现 main 线上现场：16/20 已落盘 tui_install_targets，21 在更新 DB 后中断漏记。
        job = {
            'job_id': job_id, 'node_id': self.row['id'], 'node_key': self.row['node_key'],
            'config_sha256': hashlib.sha256(stored_node['config_json'].encode()).hexdigest(),
            'revision': 1, 'target_release': 'new', 'old_release': 'old',
            'old_account_release': 'old-account', 'target_account_release': 'new-account',
            'old_container': self.old.id, 'old_image': 'old-image', 'old_running': True,
            'phase': 'restoring', 'journal': str(journal), 'data_policy': 'in_place',
            'accounts': frozen_accounts, 'agy_accounts': [], 'fences': fences, 'agy_fences': {},
            'source_restored': ['16', '20', '21'],
            'cli_identities': {str(acc_id): {'version': '2.1.293',
                'identity': {'device_id': f'dev-{acc_id}', 'account_uuid': f'uuid-{acc_id}', 'source': 'home'}}
                for acc_id, _, _, _ in specs},
            'tui_install': {'operation_id': install_op, 'epoch': install_epoch},
            'tui_install_environments': tui_envs,
            'tui_install_targets': {
                '16': {'account_id': 116, 'environment_id': live_rows[16][1]['environment_id'], 'generation': 224, 'release_id': 'new-account'},
                '20': {'account_id': 120, 'environment_id': live_rows[20][1]['environment_id'], 'generation': 50, 'release_id': 'new-account'},
            },
        }
        atomic_json(journal, job)
        rollout_record = {
            'operation_id': install_op, 'epoch': install_epoch,
            'control_release': 'new', 'account_release': 'new-account',
            'tui_install_nodes': {str(self.row['id']): {
                'node_key': self.row['node_key'], 'revision': 1, 'release': 'old', 'environments': tui_envs}},
        }

        def command_handler(cmd, *, data=None, **kwargs):
            payload = json.loads(data.decode())
            if 'node-fence.json' in cmd:
                scope = next(item for item in fences.values() if item['environment_id'] == payload['environment_id'])
                return json.dumps({'protocol': 1, **scope, 'phase': 'cancelled'}).encode()
            if 'read_cli_identity_at' in cmd:
                acc_id = int(payload['name'].split('-')[1])
                return json.dumps({'device_id': f'dev-{acc_id}', 'account_uuid': f'uuid-{acc_id}', 'source': 'home'}).encode()
            raise AssertionError(cmd)

        self.node._command = Mock(side_effect=command_handler)
        self.node.migration_environment = Mock(side_effect=AssertionError('已重建账号不应再触发旧代次 restart-preserved'))
        self.node.sender_socket = Mock(side_effect=lambda eid, addr: self.fixture.root / f'{eid}.sock')
        self.service.preparation_capabilities = Mock(return_value={'files': True, 'restart': True})

        def deliver(node_id, container, request, *, operation_id=None):
            acc_id = request.account['id']
            acc, live_env = live_rows[acc_id]
            self.assertEqual(job_id, operation_id)
            return {
                'protocol': 1, 'node_key': self.row['node_key'], 'assignment_revision': 2,
                'environment': live_env, 'sender_address': '172.18.0.10',
                'binding': {'account_id': acc['cc2api_account_id'], 'environment_id': live_env['environment_id'],
                    'generation': live_env['generation'], 'release_id': 'new-account', 'secret': 's' * 40},
            }

        self.service.deliver_preparation = Mock(side_effect=deliver)
        with patch('cluster_synchronization.tui_install_record', return_value=rollout_record):
            result = self.sync.install(self.installer, self.row['id'], 1)
        self.assertEqual('ready', result['phase'])
        self.assertEqual('new', result['current_release'])
        self.node.migration_environment.assert_not_called()
        finished = json.loads(journal.read_text())
        self.assertEqual('completed', finished['phase'])
        self.assertEqual({'16', '20', '21'}, set(finished['tui_install_targets']))
        self.assertEqual(49, finished['tui_install_targets']['21']['generation'])
        self.assertEqual(3, self.service.deliver_preparation.call_count)
        for acc_id, _, _, new_gen in specs:
            entry = self.service.transports.entries.get((self.row['node_key'], live_rows[acc_id][1]['environment_id'], 2))
            self.assertIsNotNone(entry)
            self.assertEqual(new_gen, entry.generation)

    def test_restoring_retry_rejects_illegal_drift_wrong_fence_and_identity_mismatch(self) -> None:
        """restoring 重试遇到非 +1 代次漂移、错误操作隔离证明、镜像不符或 CLI 身份篡改时仍严格拒绝。:return: None。"""
        acc, live_env, roles = self._seed_remote_cc(16, gateway_id=116, generation=225, release='new-account')
        self._cc_gateway_mock([116])
        new_image = self.account_image.attrs['Id']
        role_map = {container.id: container for container in roles}
        new_control = Mock(id='new-control', attrs={
            'Config': {'Env': ['V3_RELEASE=new', 'V3_ACCOUNT_RELEASE=new-account', 'V3_ACCOUNT_IMAGE=repo/account:new']},
        })
        self.remote.images.get.return_value = Mock(id=new_image)
        self.remote.containers.get.side_effect = lambda key: new_control if key == self.name else role_map[key]
        self.service.preparation_capabilities = Mock(return_value={'files': True, 'restart': True})
        job_id = '7' * 32
        scope = {'operation_id': job_id, 'node_key': self.row['node_key'], 'account_id': 16,
            'environment_id': live_env['environment_id'], 'assignment_revision': 2, 'generation': 223}
        frozen_env = {**live_env, 'generation': 223}
        job = {
            'job_id': job_id, 'node_id': self.row['id'], 'node_key': self.row['node_key'],
            'accounts': [{'account': acc, 'environment': frozen_env}], 'agy_accounts': [],
            'fences': {'16': scope}, 'source_restored': ['16'],
            'cli_identities': {'16': {'version': '2.1.293',
                'identity': {'device_id': 'dev-16', 'account_uuid': 'uuid-16', 'source': 'home'}}},
        }
        self.node._command = Mock(return_value=json.dumps(
            {'device_id': 'dev-16', 'account_uuid': 'uuid-16', 'source': 'home'}).encode())

        # 1. 代次推进 +2 严格拒绝
        with self.assertRaisesRegex(ValueError, '代次已变化'):
            self.sync._restore_accounts(self.node, self.name, job, preserve=True)

        # 2. 改为 gen+1 但 node-fence.json 为其他 operation_id 时严格拒绝
        with self.fixture.database() as connection:
            connection.execute('UPDATE account_environments SET generation=224 WHERE environment_id=?', (live_env['environment_id'],))
        self.node._command.side_effect = lambda cmd, *, data=None, **kw: (
            json.dumps({'protocol': 1, **scope, 'operation_id': '8' * 32, 'phase': 'cancelled'}).encode()
            if 'node-fence.json' in cmd
            else json.dumps({'device_id': 'dev-16', 'account_uuid': 'uuid-16', 'source': 'home'}).encode())
        with self.assertRaisesRegex(ValueError, '停止及撤销证明'):
            self.sync._restore_accounts(self.node, self.name, job, preserve=True)

        # 3. 容器镜像不匹配目标镜像时严格拒绝
        roles[0].attrs['Image'] = 'sha256:' + '9' * 64
        with self.assertRaisesRegex(ValueError, '代次已变化'):
            self.sync._restore_accounts(self.node, self.name, job, preserve=True)
        roles[0].attrs['Image'] = new_image

        # 4. CLI 身份篡改时严格拒绝
        self.node._command.side_effect = lambda cmd, *, data=None, **kw: (
            json.dumps({'device_id': 'tampered', 'account_uuid': 'uuid-16', 'source': 'home'}).encode())
        with self.assertRaisesRegex(ValueError, '身份不一致'):
            self.sync._restore_accounts(self.node, self.name, job, preserve=True)

    def test_restoring_retry_keeps_new_control_when_prepare_transiently_fails(self) -> None:
        """restoring 重试若控制核验遇瞬态故障，不触发 _rollback_control，保留新现场供下次重试。:return: None。"""
        stored_node = self.service.store.get(self.row['id'])
        journal = self.node.private / 'maintenance/current.json'
        private_directory(journal.parent)
        atomic_json(journal, {
            'job_id': '6' * 32, 'node_id': self.row['id'], 'node_key': self.row['node_key'],
            'config_sha256': hashlib.sha256(stored_node['config_json'].encode()).hexdigest(),
            'revision': 1, 'target_release': 'new', 'old_release': 'old',
            'old_account_release': 'old-account', 'old_container': self.old.id,
            'old_image': 'old-image', 'old_running': True, 'phase': 'restoring',
            'journal': str(journal), 'accounts': [], 'agy_accounts': [], 'fences': {}, 'agy_fences': {},
        })
        self.installer.prepare.side_effect = RuntimeError('合成瞬态通信失败')
        with patch.object(self.sync, '_rollback_control') as rollback:
            with self.assertRaisesRegex(RuntimeError, '合成瞬态通信失败'):
                self.sync.install(self.installer, self.row['id'], 1)
        rollback.assert_not_called()
        self.assertEqual('restoring', json.loads(journal.read_text())['phase'])

    def test_cross_release_install_finalizes_prior_restoring_job_then_upgrades(self) -> None:
        """中央升至新批次后，自动先核验收口上一批次 restoring 作业并归档，再无缝推进新批次升级。:return: None。"""
        acc, live_env, roles = self._seed_remote_cc(21, gateway_id=121, generation=49, release='v1601-account')
        old_job_id = '5' * 32
        v1601_image = 'sha256:' + 'c' * 64
        for container in roles:
            container.attrs['Image'] = v1601_image
        role_map = {container.id: container for container in roles}
        gw_calls = self._cc_gateway_mock([121])

        v1601_control = Mock(id='v1601-control', status='running', labels={
            'vibebench.product': 'v3', 'vibebench.deployment': 'synthetic',
            'vibebench.cluster-node': self.row['node_key'], 'vibebench.role': 'node-control',
            'vibebench.release': 'v1601',
        })
        v1601_control.name = self.name
        v1601_control.attrs = {
            'Image': 'v1601-control-image',
            'Config': {'Env': ['V3_RELEASE=v1601', 'V3_ACCOUNT_RELEASE=v1601-account', 'V3_ACCOUNT_IMAGE=repo/account:v1601']},
            'Mounts': [{'Destination': '/data', 'Source': self.fixture.config['data_root'], 'RW': True}],
            'State': {'Running': True, 'Pid': 301},
        }
        v1601_control.stop.side_effect = lambda **kw: (
            setattr(v1601_control, 'status', 'exited'), v1601_control.attrs.update(State={'Running': False, 'Pid': 0}))
        v1601_control.rename.side_effect = lambda renamed: setattr(v1601_control, 'name', renamed)

        v1602_control = Mock(id='v1602-control', status='running', labels={
            **v1601_control.labels, 'vibebench.release': 'v1602',
        })
        v1602_control.name = self.name
        v1602_control.attrs = {
            'Image': 'v1602-control-image',
            'Config': {'Env': ['V3_RELEASE=v1602', 'V3_ACCOUNT_RELEASE=v1601-account', 'V3_ACCOUNT_IMAGE=repo/account:v1601']},
            'Mounts': [{'Destination': '/data', 'Source': self.fixture.config['data_root'], 'RW': True}],
            'State': {'Running': True, 'Pid': 302},
        }
        switched = {'done': False}

        def lookup(key):
            if key == self.name:
                return v1602_control if switched['done'] else v1601_control
            if key == v1601_control.id:
                return v1601_control
            if key == v1602_control.id:
                return v1602_control
            if key == self.old.id:
                return self.old
            if key in role_map:
                return role_map[key]
            raise NotFound(key)

        self.remote.containers.get.side_effect = lookup
        self.remote.containers.list.side_effect = lambda **opts: [v1601_control, *roles] if opts.get('all') else []
        self.remote.images.get.side_effect = lambda ref: Mock(id=v1601_image, attrs={
            'Id': v1601_image, 'Config': {'Labels': {
                'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': 'v1601-account'}}})
        self.node.agent_health.return_value = {'release': 'v1601', 'node_key': self.row['node_key']}
        for container in roles:
            container.stop.side_effect = lambda c=container, **kw: (
                setattr(c, 'status', 'exited'), c.attrs.update(State={'Running': False, 'Pid': 0}))

        scope = {'operation_id': old_job_id, 'node_key': self.row['node_key'], 'account_id': 21,
            'environment_id': live_env['environment_id'], 'assignment_revision': 2, 'generation': 48}
        tui_envs = {live_env['environment_id']: {'account_id': 21, 'gateway_account_id': 121, 'generation': 48}}
        stored_node = self.service.store.get(self.row['id'])
        journal = self.node.private / 'maintenance/current.json'
        private_directory(journal.parent)
        atomic_json(journal, {
            'job_id': old_job_id, 'node_id': self.row['id'], 'node_key': self.row['node_key'],
            'config_sha256': hashlib.sha256(stored_node['config_json'].encode()).hexdigest(),
            'revision': 1, 'target_release': 'v1601', 'old_release': 'v1600',
            'old_account_release': 'v1600-account', 'target_account_release': 'v1601-account',
            'old_container': self.old.id, 'old_image': 'v1600-image', 'old_running': True,
            'phase': 'restoring', 'journal': str(journal), 'data_policy': 'in_place',
            'accounts': [{'account': acc, 'environment': {**live_env, 'generation': 48}}],
            'agy_accounts': [], 'fences': {'21': scope}, 'agy_fences': {},
            'source_restored': ['21'],
            'tui_install': {'operation_id': str(uuid.uuid4()), 'epoch': str(uuid.uuid4())},
            'tui_install_environments': tui_envs,
            'tui_install_targets': {},
        })

        self.node._command = Mock(side_effect=lambda cmd, *, data=None, **kw: (
            json.dumps({'protocol': 1, **scope, 'phase': 'cancelled'}).encode()
            if 'node-fence.json' in cmd
            else json.dumps({'device_id': 'dev-21', 'account_uuid': 'uuid-21', 'source': 'home'}).encode()))
        self.node.fence_environment = Mock(side_effect=lambda container, payload: {'protocol': 1, **payload, 'phase': 'fenced'})
        migration_ops = []

        def migration_rpc(container, payload, op):
            migration_ops.append((op, payload['generation']))
            if op == 'restore-source':
                return {'protocol': 1, **payload, 'phase': 'restored'}
            if op == 'restart-preserved':
                return {'protocol': 1, 'node_key': self.row['node_key'], 'reused': True}
            raise AssertionError(op)

        self.node.migration_environment = Mock(side_effect=migration_rpc)
        self.node.sender_socket = Mock(return_value=self.fixture.root / '21.sock')
        self.service.preparation_capabilities = Mock(return_value={'files': True, 'restart': True})
        self.service.deliver_preparation = Mock(return_value={
            'protocol': 1, 'node_key': self.row['node_key'], 'assignment_revision': 2,
            'environment': live_env, 'sender_address': '172.18.0.21',
            'binding': {'account_id': 121, 'environment_id': live_env['environment_id'],
                'generation': 49, 'release_id': 'v1601-account', 'secret': 's' * 40},
        })
        self.sync.version = lambda account: '2.1.293'
        self.runtime.release_id = 'v1602'
        self.installer.release = 'v1602'
        self.installer.prefetch_images.return_value = ('v1601-account', Mock(), Mock(attrs={'Id': v1601_image, 'Config': {'Labels': {}}}))
        self.installer.prepare.side_effect = lambda *a, **kw: switched.update(done=True) or {
            'state': 'prepared', 'release': 'v1602', 'account_release': 'v1601-account', 'protocol': 1}

        with patch('cluster_synchronization.tui_install_record', return_value=None):
            result = self.sync.install(self.installer, self.row['id'], 1)
        self.assertEqual('ready', result['phase'])
        self.assertEqual('v1602', result['current_release'])
        # 旧作业已完成并归档，补齐了漏记的 21 目标绑定；且旧作业收口未向新版网关传递旧 system_install。
        archived = json.loads((self.node.private / 'maintenance' / f'{old_job_id}.json').read_text())
        self.assertEqual('completed', archived['phase'])
        self.assertEqual(49, archived['tui_install_targets']['21']['generation'])
        claims = [body for _, _, body in gw_calls if isinstance(body, dict) and body.get('operation') == 'claim']
        self.assertTrue(claims)
        self.assertTrue(all('system_install' not in body for body in claims))
        # 新批次 v1602 升级阶段正常走代次 49 的 restore-source 与 restart-preserved，旧作业未触发代次 48 的 restart-preserved。
        self.assertEqual([('restore-source', 49), ('restart-preserved', 49)], migration_ops)

        # 若节点控制容器与旧 restoring 作业目标批次不符，必须拒绝覆盖旧作业。
        atomic_json(journal, {
            'job_id': '4' * 32, 'node_id': self.row['id'], 'node_key': self.row['node_key'],
            'config_sha256': hashlib.sha256(stored_node['config_json'].encode()).hexdigest(),
            'revision': 1, 'target_release': 'other-release', 'old_release': 'v1600',
            'phase': 'restoring', 'journal': str(journal), 'accounts': [], 'agy_accounts': [], 'fences': {}, 'agy_fences': {},
        })
        with self.assertRaisesRegex(ValueError, '原节点维护目标或配置已变化'):
            self.sync.install(self.installer, self.row['id'], 1)

    @staticmethod
    def _static_reconcile_record(account_id: int, gateway_id: int, environment_id: str) -> dict:
        """构造静态等待人工重授权的网关持有对账记录。

        :param account_id: 中央账号 ID。
        :param gateway_id: 绑定网关账号 ID。
        :param environment_id: 固定环境 ID。
        :return: 完整静态待重授权归属记录。
        """
        return {
            'schema': 1,
            'account_id': account_id,
            'remote_id': gateway_id,
            'owner': 'gateway',
            'phase': 'reconcile',
            'stage': 'ready',
            'generation': 'a' * 32,
            'gateway_refresh_pending': True,
            'refresh_pending': False,
            'retired': False,
            'input': {
                'protocol': 1,
                'operation_id': 'b' * 32,
                'action': 'prepare',
                'direction': 'attach',
                'identity': {
                    'deployment_id': 'synthetic',
                    'environment_id': environment_id,
                    'bench_account_id': account_id,
                    'device_id': 'c' * 64,
                    'email': f'acc-{account_id}@example.test',
                    'account_uuid': f'uuid-{account_id}',
                    'organization_uuid': f'org-{account_id}',
                },
                'expected_generation': None,
                'source_refresh_sha256': 'd' * 64,
                'lease_owner': None,
            },
            'original_binding': None,
            'original_action': 'bind',
            'created': False,
        }

    def test_rows_and_paused_environment_allow_only_static_gateway_reconcile(self) -> None:
        """节点同步 _rows 与 _paused_environment 仅放行静态网关待重授权态，严格阻断其他危险归属态。:return: None。"""
        acc, env, roles = self._seed_remote_cc(16, gateway_id=13, generation=5, state='stopped')
        base = self._static_reconcile_record(16, 13, env['environment_id'])
        current = {'record': dict(base)}
        self.runtime.credential_ownership = SimpleNamespace(
            state=lambda account_id: dict(current['record']) if account_id == 16 else None,
        )

        # 静态等待人工重授权态可安全通过 _rows。
        rows = self.sync._rows(self.row['id'])
        self.assertEqual([16], [item['account']['id'] for item in rows])

        # _paused_environment 同样对静态网关待重授权态放行（后续仍核验暂停迁移租约与节点标记）。
        migration = {
            'operation_id': 'e' * 32,
            'account_id': 16,
            'source_node_id': self.row['id'],
            'target_node_id': 99,
            'phase': 'reconcile',
            'record_json': json.dumps({
                'environment_id': env['environment_id'],
                'source_generation': 5,
                'source_revision': 2,
            }),
        }
        for container in roles:
            container.attrs['State'] = {'Running': False, 'Pid': 0}
        self.remote.containers.list.side_effect = lambda **options: roles
        self.sync.gateway._request.return_value = {'active': 0, 'waiting': 0, 'importing': 0, 'holders': []}
        self.node._command = Mock(return_value=json.dumps({'paused': True, 'environment': True}).encode())
        with patch('cluster_synchronization.paused_migration_record', return_value=json.loads(migration['record_json'])), \
                patch('cluster_synchronization.paused_migration_lease', return_value={'owner': 'node-migration:paused'}):
            self.assertTrue(self.sync._paused_environment(migration, self.row['id']))

            # 所有非静态危险态在 _rows 与 _paused_environment 均必须严格阻塞。
            blocked_states = [
                ('refresh_pending', {**base, 'refresh_pending': True}),
                ('phase_handoff', {**base, 'phase': 'handoff'}),
                ('phase_reauth', {**base, 'phase': 'reauth'}),
                ('local_reconcile', {**base, 'owner': 'local'}),
                ('stage_prepared', {**base, 'stage': 'prepared'}),
                ('stage_importing', {**base, 'stage': 'importing'}),
                ('stage_mirrored', {**base, 'stage': 'mirrored'}),
                ('stage_missing', {k: v for k, v in base.items() if k != 'stage'}),
                ('gateway_refresh_pending_false', {**base, 'gateway_refresh_pending': False}),
                ('retired', {**base, 'retired': True}),
            ]
            for label, bad_state in blocked_states:
                with self.subTest(case=label):
                    current['record'] = bad_state
                    with self.assertRaisesRegex(NodeSynchronizationWait, '凭据交接或刷新待确认'):
                        self.sync._rows(self.row['id'])
                    self.assertFalse(self.sync._paused_environment(migration, self.row['id']))

    def test_install_completes_for_static_gateway_reconcile_under_gateway_503_and_preserves_state(self) -> None:
        """节点同步遇到静态网关待重授权账号且网关拒绝 node-sync 租约(503)时，复核双端静态对账与空闲后完成换批且不破坏对账态。:return: None。"""
        acc, live_env, roles = self._seed_remote_cc(16, gateway_id=13, generation=12, state='ready', release='old-account')
        reconcile_record = self._static_reconcile_record(16, 13, live_env['environment_id'])
        record_snapshot = json.dumps(reconcile_record, sort_keys=True)
        current_state = {'record': dict(reconcile_record)}
        self.runtime.credential_ownership = SimpleNamespace(
            state=lambda account_id: dict(current_state['record']) if account_id == 16 else None,
        )
        lease_snapshot = {'holders': [], 'active': 0, 'waiting': 0, 'importing': 0, 'lease': None, 'tui_pending': False}
        remote_ownership = {
            'protocol': 1,
            'ownership': {
                'owner': 'gateway',
                'phase': 'reconcile',
                'generation': reconcile_record['generation'],
                'identity': reconcile_record['input']['identity'],
            },
        }
        gw_calls = []

        def gateway_request(method, path, body=None, **kwargs):
            gw_calls.append((method, path, body))
            if path == '/admin/runtime/accounts/13/lease':
                if method == 'GET':
                    return dict(lease_snapshot)
                if method == 'POST' and body and body.get('operation') == 'prepare':
                    cause = HTTPError(f'http://gateway{path}', 503, 'Service Unavailable', {}, None)
                    error = ConnectionError('cc2api 请求失败：账号凭据正在交接或需要核对，不能启动普通 CLI 作业')
                    error.__cause__ = cause
                    raise error
            if method == 'GET' and path == '/admin/accounts/13/oauth-ownership':
                return dict(remote_ownership)
            if method == 'GET' and path == '/admin/accounts/13/work-control':
                return {'work_enabled': True}
            if method == 'GET' and path == '/admin/runtime/accounts/13/config':
                return {'account_id': 13, 'platform': 'claude_code', 'auth_type': 'oauth', 'status': 'active', 'proxy_url': ''}
            raise AssertionError(f'意外网关请求 {method} {path} {body}')

        self.sync.gateway._request.side_effect = gateway_request
        switched = {'done': False}
        new_image = self.account_image.attrs['Id']
        new_control = Mock(id='new-control', status='running', labels={**self.old.labels, 'vibebench.release': 'new'})
        new_control.name = self.name
        new_control.attrs = {
            'Image': 'new-control-image',
            'Config': {'Env': ['V3_RELEASE=new', 'V3_ACCOUNT_RELEASE=new-account', 'V3_ACCOUNT_IMAGE=repo/account:new']},
            'Mounts': [{'Destination': '/data', 'Source': self.fixture.config['data_root'], 'RW': True}],
            'State': {'Running': True, 'Pid': 300},
        }
        self.remote.images.get.return_value = Mock(id=new_image)

        def lookup(key):
            if key == self.old.id or (key == self.name and not switched['done']):
                return self.old
            if key in (new_control.id, self.name) and switched['done']:
                return new_control
            for container in roles:
                if key == container.id:
                    return container
            raise NotFound(key)

        self.remote.containers.get.side_effect = lookup
        self.remote.containers.list.side_effect = lambda **options: [self.old, *roles] if options.get('all') else []
        for container in roles:
            def _stop(c=container, **kw):
                c.status = 'exited'
                c.attrs['State'] = {'Running': False, 'Pid': 0}
            container.stop.side_effect = _stop

        self.node._command = Mock(return_value=json.dumps({'device_id': 'dev-16', 'account_uuid': 'uuid-16', 'source': 'home'}).encode())
        self.node.fence_environment = Mock(side_effect=lambda container, payload: {'protocol': 1, **payload, 'phase': 'fenced'})
        migration_ops = []

        def migration_rpc(container, payload, op):
            migration_ops.append(op)
            if op == 'restore-source':
                return {'protocol': 1, **payload, 'phase': 'restored'}
            if op == 'restart-preserved':
                return {'protocol': 1, 'node_key': self.row['node_key'], 'reused': True}
            raise AssertionError(op)

        self.node.migration_environment = Mock(side_effect=migration_rpc)
        self.node.sender_socket = Mock(return_value=self.fixture.root / '16.sock')
        self.service.preparation_capabilities = Mock(return_value={'files': True, 'restart': True})
        self.service.deliver_preparation = Mock(return_value={
            'protocol': 1, 'node_key': self.row['node_key'], 'assignment_revision': 2,
            'environment': live_env, 'sender_address': '172.18.0.16',
            'binding': {'account_id': 13, 'environment_id': live_env['environment_id'],
                'generation': 12, 'release_id': 'new-account', 'secret': 's' * 40},
        })
        self.sync.version = lambda account: '2.1.293'
        self.installer.prepare.side_effect = lambda *a, **kw: switched.update(done=True) or {
            'state': 'prepared', 'release': 'new', 'account_release': 'new-account', 'protocol': 1,
        }

        with patch('cluster_synchronization.tui_install_record', return_value=None):
            result = self.sync.install(self.installer, self.row['id'], 1)
        self.assertEqual('ready', result['phase'])
        self.assertEqual(['restore-source', 'restart-preserved'], migration_ops)
        self.service.deliver_preparation.assert_called_once()
        # 节点同步完成后，本地凭据归属记录保持原静态对账态不被改写。
        self.assertEqual(record_snapshot, json.dumps(current_state['record'], sort_keys=True))
        self.assertIn(('GET', '/admin/accounts/13/oauth-ownership', None), gw_calls)

        # 若网关租约快照存在任何活跃/等待/租约，503 回退路径必须严格阻塞，不得绕过。
        job = {'job_id': '9' * 32, 'accounts': [{'account': acc, 'environment': live_env}]}
        for label, busy in [
            ('active', {'active': 1}),
            ('waiting', {'waiting': 1}),
            ('importing', {'importing': 1}),
            ('lease', {'lease': {'owner': 'login:sid', 'generation': 'g'}}),
            ('tui_pending', {'tui_pending': True}),
        ]:
            with self.subTest(busy=label):
                lease_snapshot.clear()
                lease_snapshot.update({'holders': [], 'active': 0, 'waiting': 0, 'importing': 0, 'lease': None, 'tui_pending': False, **busy})
                with self.assertRaises(NodeSynchronizationWait):
                    with self.sync._lease(acc, job):
                        self.fail('网关存在活动或租约时不应放行同步')

        # 若远端 oauth-ownership 与本地静态对账记录不匹配（如已切入 reauth），必须透传 503 拒绝放行。
        lease_snapshot.update({'holders': [], 'active': 0, 'waiting': 0, 'importing': 0, 'lease': None, 'tui_pending': False})
        remote_ownership['ownership'] = {**remote_ownership['ownership'], 'phase': 'reauth'}
        with self.assertRaises(ConnectionError):
            with self.sync._lease(acc, job):
                self.fail('远端归属已非 reconcile 时不应放行')

        # 若同步期间本地归属状态切出静态待重授权，check 回调必须在下一步操作前立即阻断。
        remote_ownership['ownership'] = {**remote_ownership['ownership'], 'phase': 'reconcile'}
        with self.sync._lease(acc, job) as check:
            check()
            current_state['record'] = {**reconcile_record, 'phase': 'reauth'}
            with self.assertRaisesRegex(NodeSynchronizationWait, '凭据状态已变化'):
                check()

    def _inactive_cc_job(self, status: str = 'disabled') -> tuple[dict, list]:
        """还原升级前快照仍为 ready、节点已停机且网关停用的现场。@param status 网关状态。@return 作业和原角色。"""
        acc, live_env, roles = self._seed_remote_cc(21, gateway_id=23, generation=9, release='old-account')
        self._cc_gateway_mock([23], statuses={23: status})
        self.old.attrs['Config'] = {'Env': ['V3_ACCOUNT_RELEASE=old-account', 'V3_ACCOUNT_IMAGE=repo/account:old']}
        for role in roles:
            role.status = 'exited'
            role.attrs['State'] = {'Running': False, 'Pid': 0}
        by_id = {role.id: role for role in roles}
        self.remote.containers.get.side_effect = lambda key: self.old if key in (self.name, self.old.id) else by_id[key]
        self.remote.containers.list.side_effect = lambda **opts: [self.old, *roles] if opts.get('all') else []
        self.service.preparation_capabilities = Mock(return_value={'files': True, 'restart': True})
        self.remote.images.get.return_value.id = self.account_image.attrs['Id']
        scope = {
            'operation_id': '8' * 32, 'node_key': self.row['node_key'], 'account_id': 21,
            'environment_id': live_env['environment_id'], 'assignment_revision': 2, 'generation': 9,
        }
        job = {
            'job_id': '8' * 32, 'node_id': self.row['id'], 'node_key': self.row['node_key'],
            'journal': str(self.node.private / 'maintenance/current.json'),
            'accounts': [{'account': acc, 'environment': live_env}], 'phase': 'restoring',
            'agy_accounts': [], 'fences': {'21': scope}, 'agy_fences': {},
        }
        self.node.migration_environment = Mock(side_effect=lambda name, payload, op: {
            'protocol': 1, **payload, 'phase': 'restored'})
        self.node._command = Mock(return_value=json.dumps({'protocol': 1, **scope, 'phase': 'cancelled'}).encode())
        self.node.prepare_environment = Mock(return_value={
            'protocol': 1, 'node_key': job['node_key'], 'assignment_revision': 2, 'binding': None,
            'stopped': {'account_id': 23, 'environment_id': live_env['environment_id'],
                'generation': 9, 'release_id': 'old-account'}})
        self.service.deliver_preparation = Mock(side_effect=AssertionError('停用账号不应唤醒'))
        return job, roles

    def test_restore_accounts_keeps_non_active_static_reconcile_stopped_without_failing(self) -> None:
        """静态网关待重授权账号在网关已停用时保留停机现场。@return 无。"""
        job, _ = self._inactive_cc_job()
        scope = job['fences']['21']
        reconcile_record = self._static_reconcile_record(21, 23, scope['environment_id'])
        self.runtime.credential_ownership = SimpleNamespace(state=lambda _: dict(reconcile_record))
        self.sync._restore_accounts(self.node, self.name, job, preserve=True)
        self.node.migration_environment.assert_called_once_with(self.name, scope, 'restore-source')
        self.service.deliver_preparation.assert_not_called()
        with self.fixture.database() as connection:
            state = connection.execute(
                'SELECT state FROM account_environments WHERE environment_id=?', (scope['environment_id'],),
            ).fetchone()['state']
        self.assertEqual('stopped', state)

    def test_disabled_bound_cc_skips_restart_and_continues_to_other_accounts(self) -> None:
        """普通网关归属的停用账号不启动，后续可用 CC 和 AGY 继续恢复。@return 无。"""
        job, roles = self._inactive_cc_job()
        active, env, _ = self._seed_remote_cc(22, gateway_id=24, generation=6)
        job['accounts'].append({'account': active, 'environment': env})
        job['fences']['22'] = {**job['fences']['21'], 'account_id': 22, 'environment_id': env['environment_id'],
            'generation': 6}
        calls = self._cc_gateway_mock([23, 24], statuses={23: 'disabled'})
        self.runtime.credential_ownership = SimpleNamespace(state=lambda _: {'owner': 'gateway', 'phase': 'ready'})
        self.service.deliver_preparation = Mock(return_value={'binding': {}})
        self.service._adopt_remote = Mock()
        self.sync._restore_agy_accounts = Mock()
        self.sync._restore_accounts(self.node, self.name, job)
        self.assertEqual([(21, 'restore-source'), (22, 'restore-source'), (22, 'restart-preserved')],
            [(call.args[1]['account_id'], call.args[2]) for call in self.node.migration_environment.call_args_list])
        self.node.prepare_environment.assert_called_once()
        self.assertEqual({'inspect': True}, self.node.prepare_environment.call_args.kwargs)
        self.assertTrue(self.node.prepare_environment.call_args.args[1]['verify_stopped'])
        self.assertEqual([23, 24], [int(path.split('/')[-2]) for _, path, _ in calls if path.endswith('/config')])
        self.service.deliver_preparation.assert_called_once()
        self.assertEqual(24, self.service.deliver_preparation.call_args.args[2].gateway_config['account_id'])
        self.service._adopt_remote.assert_called_once()
        self.sync._restore_agy_accounts.assert_called_once_with(self.node, self.name, job, preserve=True)
        with self.fixture.database() as connection:
            row = connection.execute('SELECT state,generation,container_id FROM account_environments WHERE account_id=21').fetchone()
        self.assertEqual(('stopped', 9, roles[0].id), tuple(row))
        self.assertEqual('ready', job['accounts'][0]['environment']['state'])
        self.assertNotIn('21', job.get('tui_install_targets', {}))

    def test_manual_disable_overrides_active_health_and_frozen_preference(self) -> None:
        """手动停用与网关健康资格独立，重试必须重读实际开关。@return 无。"""
        job, _ = self._inactive_cc_job('active')
        work = {23: False}
        self._cc_gateway_mock([23], work=work)
        self.sync._restore_accounts(self.node, self.name, job)
        self.service.deliver_preparation.assert_not_called()
        work[23] = True
        with self.fixture.database() as connection:
            connection.execute('UPDATE accounts SET enabled=0 WHERE id=21')
        self.sync._restore_accounts(self.node, self.name, job)
        self.service.deliver_preparation.assert_not_called()
        with self.fixture.database() as connection:
            connection.execute('UPDATE accounts SET enabled=1 WHERE id=21')
        self.service.deliver_preparation = Mock(return_value={'binding': {}})
        self.service._adopt_remote = Mock()
        self.sync._restore_accounts(self.node, self.name, job)
        self.service.deliver_preparation.assert_called_once()
        self.assertEqual(1, job['accounts'][0]['account']['enabled'])

    def test_inactive_cc_retry_rechecks_stopped_scope_and_assignment(self) -> None:
        """原隔离已撤销的重试仍要核验停机、原归属和代次，成功后重复执行保持幂等。@return 无。"""
        job, _ = self._inactive_cc_job('error')
        job['source_restored'] = ['21']
        reply = self.node.prepare_environment.return_value
        proof = reply['stopped']
        for change in ({'stopped': None}, {'stopped': {**proof, 'generation': 10}},
                       {'stopped': {**proof, 'account_id': 24}}, {'binding': {'generation': 9}}):
            self.node.prepare_environment.return_value = {**reply, **change}
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, '停机'):
                self.sync._restore_accounts(self.node, self.name, job)
        self.node.prepare_environment.return_value = reply
        self.runtime.credential_ownership = SimpleNamespace(state=lambda _: {'phase': 'reauth'})
        with self.assertRaisesRegex(NodeSynchronizationWait, '凭据交接'):
            self.sync._restore_accounts(self.node, self.name, job)
        self.runtime.credential_ownership = None
        with self.fixture.database() as connection:
            connection.execute('UPDATE account_node_assignments SET revision=3 WHERE account_id=21')
        with self.assertRaisesRegex(ValueError, '归属'):
            self.sync._restore_accounts(self.node, self.name, job)
        with self.fixture.database() as connection:
            self.assertEqual('ready', connection.execute('SELECT state FROM account_environments WHERE account_id=21').fetchone()[0])
            connection.execute('UPDATE account_node_assignments SET revision=2 WHERE account_id=21')
        for _ in range(2):
            self.sync._restore_accounts(self.node, self.name, job)
        self.node.migration_environment.assert_not_called()
        self.service.deliver_preparation.assert_not_called()

    def _interrupted_cc_restore(self, *, rebuilt: bool = False) -> SimpleNamespace:
        """让首个账号完成真实绑定，随后在第二个账号交付时断连。@param rebuilt 首个账号是否重建。@return 原作业和节点现场。"""
        job, roles = self._inactive_cc_job('active')
        original = job['accounts'][0]['environment']
        account, other, _ = self._seed_remote_cc(22, gateway_id=24, generation=6)
        job['accounts'].append({'account': account, 'environment': other})
        job['fences']['22'] = {**job['fences']['21'], 'account_id': 22, 'environment_id': other['environment_id'],
            'generation': 6}
        release = 'new-account' if rebuilt else 'old-account'
        job.update(target_account_release=release, old_account_release='old-account', target_release='new')
        self.old.attrs['Config']['Env'] = [f'V3_ACCOUNT_RELEASE={release}', 'V3_ACCOUNT_IMAGE=repo/account:selected']
        actual = dict(original)
        if rebuilt:
            actual['generation'] += 1
            for column, role in zip(('container_id', 'network_container_id', 'sender_container_id'), roles):
                actual[column] = role.id = 'new-' + role.id
                role.labels['vibebench.release'] = release
        by_id = {role.id: role for role in roles}
        self.remote.containers.get.side_effect = lambda key: self.old if key == self.name else by_id[key]
        statuses = {23: 'active', 24: 'active'}
        self._cc_gateway_mock([23, 24], statuses=statuses)
        self.node.sender_socket = Mock(return_value=self.fixture.root / 'test.sock')
        self.sync._restore_agy_accounts = Mock()
        marker = {'protocol': 1, **job['fences']['21'], 'phase': 'cancelled'}
        self.node._command.side_effect = lambda *args, **kwargs: json.dumps(marker).encode()
        delivered = []

        def deliver(node_id, container, request, *, operation_id):
            gid = request.gateway_config['account_id']
            delivered.append(gid)
            if delivered == [23, 24]:
                raise ConnectionError('模拟第二个账号连接中断')
            row = actual if gid == 23 else other
            return {'protocol': 1, 'node_key': job['node_key'], 'assignment_revision': 2, 'environment': row,
                'sender_address': '172.18.0.2', 'binding': {'account_id': gid, 'generation': row['generation'],
                    'environment_id': row['environment_id'], 'release_id': release, 'secret': 's' * 40}}

        self.service.deliver_preparation = Mock(side_effect=deliver)
        with self.assertRaisesRegex(ConnectionError, '第二个账号'):
            self.sync._restore_accounts(self.node, self.name, job)
        # 正向恢复优先执行 AGY 恢复，确保后续 Claude 账号失败不阻塞 AGY。
        self.sync._restore_agy_accounts.assert_called_once_with(self.node, self.name, job, preserve=True)
        self.sync._restore_agy_accounts.reset_mock()
        # 模拟首账号在写完中央绑定后、落盘 restored_accounts 前中断（或旧版维护日志），供后续用例核验 _settle_cc_restore 防线。
        job['restored_accounts'] = []
        self.sync._save(job)
        for role in roles:
            role.status = 'running'
            role.attrs['State'] = {'Running': True, 'Pid': 200}
        statuses[23] = 'error' if rebuilt else 'disabled'
        binding = {'account_id': 23, 'environment_id': actual['environment_id'], 'generation': actual['generation'],
            'release_id': release}
        observed = {'protocol': 1, 'node_key': job['node_key'], 'assignment_revision': 2,
            'binding': {**binding, 'secret': 's' * 40}, 'sender_address': '172.18.0.2'}
        self.node.prepare_environment.side_effect = lambda *args, **kwargs: dict(observed)

        def fence(name, scope):
            self.assertEqual(21, scope['account_id'])
            self.assertEqual(actual['generation'], scope['generation'])
            self.assertNotEqual(job['job_id'], scope['operation_id'])
            for role in roles:
                role.status = 'exited'
                role.attrs['State'] = {'Running': False, 'Restarting': False, 'Pid': 0}
            marker.update(**scope, phase='fenced', stopped_containers=sorted(by_id))
            return dict(marker)

        def restore(name, scope, operation):
            if scope['account_id'] == 21:
                self.assertEqual('restore-source', operation)
                self.assertEqual(marker['operation_id'], scope['operation_id'])
                marker.clear()
                marker.update(protocol=1, **scope, phase='cancelled')
                observed.update(binding=None, stopped=binding)
            return {'protocol': 1, **scope, 'phase': 'restored'}

        self.node.fence_environment = Mock(side_effect=fence)
        self.node.migration_environment = Mock(side_effect=restore)
        journal = self.node.private / 'maintenance/current.json'
        return SimpleNamespace(job=job, roles=roles, actual=actual, observed=observed, marker=marker,
            delivered=delivered, statuses=statuses, read=lambda: json.loads(journal.read_text()))

    def test_restoring_retry_stops_disabled_reused_cc_and_continues(self) -> None:
        """复用原角色的账号中途停用时只停止已恢复的首个账号，继续后续 CC 与 AGY。@return 无。"""
        case = self._interrupted_cc_restore()
        self.sync._restore_accounts(self.node, self.name, case.read())
        self.node.fence_environment.assert_called_once()
        self.assertEqual([23, 24, 24], case.delivered)
        self.sync._restore_agy_accounts.assert_called_once()
        self.assertEqual('cancelled', case.marker['phase'])
        self.assertEqual([24], [entry.gateway_account_id for entry in self.service.transports.entries.values()])
        with self.fixture.database() as connection:
            rows = connection.execute('SELECT account_id,generation,state FROM account_environments ORDER BY account_id')
            self.assertEqual([(21, 9, 'stopped'), (22, 6, 'ready')], [tuple(row) for row in rows])

    def test_restoring_retry_stops_rebuilt_cc_after_gateway_error(self) -> None:
        """重建后的账号进入 error，按真实新代次停机，重复续跑保留原快照。@return 无。"""
        case = self._interrupted_cc_restore(rebuilt=True)
        for _ in range(2):
            self.sync._restore_accounts(self.node, self.name, case.read())
        self.node.fence_environment.assert_called_once()
        # 账号 22（gid=24）在首轮重试成功后记入 restored_accounts，二次续跑不再重复投递。
        self.assertEqual([23, 24, 24], case.delivered)
        self.assertEqual(2, self.sync._restore_agy_accounts.call_count)
        self.assertEqual(9, case.read()['accounts'][0]['environment']['generation'])
        self.assertEqual(case.job['fences'], case.read()['fences'])
        self.assertNotIn('s' * 40, json.dumps(case.read()))
        with self.fixture.database() as connection:
            row = connection.execute('SELECT generation,state,container_id FROM account_environments WHERE account_id=21').fetchone()
        self.assertEqual((10, 'stopped', case.actual['container_id']), tuple(row))

    def test_recovered_cc_stop_reuses_intent_across_lost_receipts(self) -> None:
        """发出隔离前、停止后和撤销后分别断流，重读原作业只产生一次实际停机。@return 无。"""
        case = self._interrupted_cc_restore(rebuilt=True)
        fence = self.node.fence_environment.side_effect
        restore = self.node.migration_environment.side_effect
        self.node.fence_environment.side_effect = ConnectionError('发送前断流')
        with self.assertRaisesRegex(ConnectionError, '发送前'):
            self.sync._restore_accounts(self.node, self.name, case.read())
        first = self.node.fence_environment.call_args.args[1]

        def lost_fence(name, scope):
            self.assertEqual(first, scope)
            fence(name, scope)
            raise ConnectionError('停止后断流')

        def lost_restore(name, scope, operation):
            self.assertEqual(first, scope)
            restore(name, scope, operation)
            raise ConnectionError('撤销后断流')

        self.node.fence_environment.side_effect = lost_fence
        self.node.migration_environment.side_effect = lost_restore
        for failure in ('停止后', '撤销后'):
            with self.assertRaisesRegex(ConnectionError, failure):
                self.sync._restore_accounts(self.node, self.name, case.read())
        self.assertEqual([23, 24], case.delivered)
        with self.fixture.database() as connection:
            self.assertEqual('ready', connection.execute('SELECT state FROM account_environments WHERE account_id=21').fetchone()[0])
        self.node.migration_environment.side_effect = restore
        self.sync._restore_agy_accounts.reset_mock()
        self.sync._restore_accounts(self.node, self.name, case.read())
        self.assertEqual(2, self.node.fence_environment.call_count)
        self.assertEqual([23, 24, 24], case.delivered)
        self.sync._restore_agy_accounts.assert_called_once()

    def test_reenabled_cc_withdraws_undelivered_stop_before_retry(self) -> None:
        """停机发送前断流，恢复资格后撤销原停机，禁止重新隔离。@return 无。"""
        case = self._interrupted_cc_restore(rebuilt=True)
        self.node.fence_environment.side_effect = ConnectionError('发送前断流')
        with self.assertRaisesRegex(ConnectionError, '发送前'):
            self.sync._restore_accounts(self.node, self.name, case.read())
        stop = case.read()['cc_stop_fences']['21']
        case.statuses[23] = 'active'

        def restart(name, request, action):
            if request['account_id'] == 21:
                self.assertEqual('restart-preserved', action)
                self.assertEqual(stop['previous'], request['previous_fence'])
                self.assertEqual(stop['scope']['operation_id'], request['operation_id'])
                case.marker.update(stop['scope'])
            return {'protocol': 1, 'node_key': self.row['node_key'], 'reused': True}

        self.node.migration_environment.side_effect = restart
        self.sync._restore_agy_accounts.reset_mock()
        self.sync._restore_accounts(self.node, self.name, case.read())
        self.node.fence_environment.assert_called_once()
        self.assertEqual([23, 24, 23, 24], case.delivered)
        self.sync._restore_agy_accounts.assert_called_once()

    def test_cc_stop_rechecks_intent_after_lease_check(self) -> None:
        """核对租约期间临时恢复资格，过期停机不能落到节点。@return 无。"""
        case = self._interrupted_cc_restore()
        with self.assertRaises(NodeSynchronizationWait):
            self.sync._restore_accounts(self.node, self.name, case.read(),
                checks=[lambda: case.statuses.update({23: 'active'}), Mock()])
        self.node.fence_environment.assert_not_called()
        self.assertNotIn('cc_stop_fences', case.read())

    def test_reenable_waiting_for_node_prepares_before_gateway_opens(self) -> None:
        """启用意图已保存但接单仍关闭，升级直接准备环境，继续原工作且不再次停机。@return 无。"""
        case = self._interrupted_cc_restore(rebuilt=True)
        self._cc_gateway_mock([23, 24], work={23: False})
        with self.fixture.database() as connection:
            connection.execute('UPDATE accounts SET enabled=0 WHERE id=21')
            connection.execute("INSERT INTO app_settings(key,value,updated_at) VALUES('account_work_control:21',?,0)",
                (json.dumps({'id': uuid.uuid4().hex, 'phase': 'pending', 'enabled': True,
                    'retry': True, 'gateway_account_id': 23}),))
        self.sync._restore_accounts(self.node, self.name, case.read())
        self.node.fence_environment.assert_not_called()
        self.assertEqual([23, 24, 23, 24], case.delivered)
        with self.fixture.database() as connection:
            self.assertEqual(0, connection.execute('SELECT enabled FROM accounts WHERE id=21').fetchone()[0])

    def test_inactive_cc_finishes_partial_stop_and_resumes_peers(self) -> None:
        """发送器先退出时用节点的同代空闲观察，停机完成后恢复其它账号。@return 无。"""
        case = self._interrupted_cc_restore(rebuilt=True)
        case.roles[2].status = 'exited'
        case.roles[2].attrs['State'] = {'Running': False, 'Restarting': False, 'Pid': 0}
        case.observed.update(binding=None)
        case.observed.pop('sender_address')
        peer = {'protocol': 1, 'node_key': self.row['node_key'], 'assignment_revision': 2,
            'account_id': 21, 'gateway_account_id': 23, 'generation': 10, 'runtime_release': 'new-account',
            'environment_id': case.actual['environment_id'], 'state': 'ready', 'busy': False,
            'role_status': {'cli': 'running', 'network': 'running', 'sender': 'exited'}}
        self.node.prepare_environment.side_effect = lambda name, request, **kwargs: (
            dict(case.observed) if request.get('verify_stopped') else dict(peer))
        for change in ({'busy': True}, {'generation': 11}, {'gateway_account_id': 24}, {'state': 'reconcile'},
                       {'runtime_release': 'other'}, {'role_status': {'cli': 'running'}}):
            with self.subTest(change=change), patch.dict(peer, change), self.assertRaises(ValueError):
                self.sync._restore_accounts(self.node, self.name, case.read())
        self.node.fence_environment.assert_not_called()
        self.sync._restore_agy_accounts.reset_mock()
        self.sync._restore_accounts(self.node, self.name, case.read())
        self.node.fence_environment.assert_called_once()
        self.assertEqual([23, 24, 24], case.delivered)
        self.sync._restore_agy_accounts.assert_called_once()

    def test_inactive_cc_with_exited_cli_does_not_require_full_running_state(self) -> None:
        """仍有有效发送器时允许 CLI 已安全退出，拒绝重启中、活动 PID 或外来镜像。@return 无。"""
        case = self._interrupted_cc_restore()
        cli = case.roles[0]
        cli.status = 'exited'
        cli.attrs['State'] = {'Running': False, 'Restarting': False, 'Pid': 0}
        for change in ({'Restarting': True}, {'Pid': 12}, {'Running': True}):
            with self.subTest(change=change), patch.dict(cli.attrs['State'], change), self.assertRaises(ValueError):
                self.sync._restore_accounts(self.node, self.name, case.read())
        self.node.fence_environment.assert_not_called()
        self.sync._restore_agy_accounts.reset_mock()
        self.sync._restore_accounts(self.node, self.name, case.read())
        self.node.fence_environment.assert_called_once()
        self.sync._restore_agy_accounts.assert_called_once()

    def test_recovered_cc_stop_rejects_unknown_or_conflicting_state(self) -> None:
        """原隔离、当前绑定、代次、角色或在途证据失配时不发停止。@return 无。"""
        case = self._interrupted_cc_restore(rebuilt=True)
        binding = case.observed['binding']
        for change in ({'account_id': 24}, {'environment_id': 'e' * 32}, {'release_id': 'other'},
                       {'generation': 9}, {'secret': ''}):
            with self.subTest(change=change), patch.dict(binding, change), self.assertRaises(ValueError):
                self.sync._restore_accounts(self.node, self.name, case.read())
        with patch.dict(case.marker, operation_id='7' * 32), self.assertRaisesRegex(ValueError, '撤销证明'):
            self.sync._restore_accounts(self.node, self.name, case.read())
        with patch.dict(case.roles[1].attrs, Image='sha256:' + 'f' * 64), self.assertRaises(ValueError):
            self.sync._restore_accounts(self.node, self.name, case.read())
        with patch.object(self.service.transports, 'account_streams', return_value=1), self.assertRaises(NodeSynchronizationWait):
            self.sync._restore_accounts(self.node, self.name, case.read())
        with self.assertRaisesRegex(NodeSynchronizationWait, '租约中断'):
            self.sync._restore_accounts(self.node, self.name, case.read(),
                checks=[Mock(side_effect=NodeSynchronizationWait('租约中断')), Mock()])
        self.assertNotIn('cc_stop_fences', case.read())
        with self.fixture.database() as connection:
            connection.execute('UPDATE account_node_assignments SET revision=3 WHERE account_id=21')
        with self.assertRaisesRegex(ValueError, '归属'):
            self.sync._restore_accounts(self.node, self.name, case.read())
        self.node.fence_environment.assert_not_called()
        # 异常的账号 21 绝不发停机或迁移，且健康兄弟账号 22 仅在首次隔离恢复后保持不再重复投递。
        self.assertTrue(all(call.args[1]['account_id'] != 21 for call in self.node.migration_environment.call_args_list))
        self.assertEqual([23, 24, 24], case.delivered)

    def test_recovered_cc_stop_requires_fresh_stopped_receipt(self) -> None:
        """隔离已撤销时仍要检查实际停机回执，不能凭本地日志把运行账号写成停机。@return 无。"""
        case = self._interrupted_cc_restore()
        restore = self.node.migration_environment.side_effect

        def inconsistent(name, scope, operation):
            result = restore(name, scope, operation)
            case.observed['stopped'] = {**case.observed['stopped'], 'release_id': 'foreign'}
            return result

        self.node.migration_environment.side_effect = inconsistent
        with self.assertRaisesRegex(ValueError, '停机回执'):
            self.sync._restore_accounts(self.node, self.name, case.read())
        with self.fixture.database() as connection:
            self.assertEqual('ready', connection.execute('SELECT state FROM account_environments WHERE account_id=21').fetchone()[0])
        self.sync._restore_agy_accounts.assert_called_once()

    def test_recovered_cc_stop_can_resume_enabled_account_with_latest_fence(self) -> None:
        """后续账号再次失败，停用账号重新启用时沿最新隔离收据恢复，保留原安装范围。@return 无。"""
        case = self._interrupted_cc_restore(rebuilt=True)
        original_deliver = self.service.deliver_preparation.side_effect
        fail_peer = [True]

        def fail_peer_once(node_id, container, request, *, operation_id):
            if request.gateway_config['account_id'] == 24 and fail_peer[0]:
                fail_peer[0] = False
                raise ConnectionError('模拟兄弟账号断流')
            return original_deliver(node_id, container, request, operation_id=operation_id)

        self.service.deliver_preparation.side_effect = fail_peer_once
        with self.assertRaisesRegex(ConnectionError, '兄弟账号'):
            self.sync._restore_accounts(self.node, self.name, case.read())
        case.statuses[23] = 'active'
        self.service.deliver_preparation.side_effect = original_deliver
        self.node.migration_environment.side_effect = None
        self.node.migration_environment.reset_mock()
        self.sync._restore_accounts(self.node, self.name, case.read())
        first = self.node.migration_environment.call_args_list[0]
        self.assertEqual('restart-preserved', first.args[2])
        self.assertEqual(case.marker['operation_id'], first.args[1]['operation_id'])
        self.assertEqual(10, first.args[1]['generation'])
        self.assertEqual([23, 24, 23, 24], case.delivered)
        self.assertEqual(case.job['fences'], case.read()['fences'])
        self.assertEqual({23, 24}, {entry.gateway_account_id for entry in self.service.transports.entries.values()})

    def test_recovered_cc_stop_rechecks_role_and_scope_after_partial_shutdown(self) -> None:
        """停止中断后先复核角色和隔离范围，再接续同一停机。@return 无。"""
        case = self._interrupted_cc_restore()

        def interrupted(name, scope):
            case.marker.update(**scope, phase='fencing')
            raise ConnectionError('模拟中途断流')

        self.node.fence_environment.side_effect = interrupted
        with self.assertRaisesRegex(ConnectionError, '中途断流'):
            self.sync._restore_accounts(self.node, self.name, case.read())
        with patch.dict(case.marker, operation_id='3' * 32), self.assertRaisesRegex(ValueError, '隔离记录'):
            self.sync._restore_accounts(self.node, self.name, case.read())
        with patch.object(self.remote.images.get.return_value, 'id', 'sha256:' + 'd' * 64), self.assertRaisesRegex(ValueError, '镜像'):
            self.sync._restore_accounts(self.node, self.name, case.read())
        with patch.dict(case.roles[2].attrs, Image='sha256:' + 'a' * 64), self.assertRaisesRegex(ValueError, '代次'):
            self.sync._restore_accounts(self.node, self.name, case.read())
        self.assertTrue(all(call.args[1]['account_id'] != 21 for call in self.node.migration_environment.call_args_list))
        restore = self.node.migration_environment.side_effect

        def finish(name, scope, operation):
            for role in case.roles:
                role.status = 'exited'
                role.attrs['State'] = {'Running': False, 'Restarting': False, 'Pid': 0}
            return restore(name, scope, operation)

        self.node.migration_environment.side_effect = finish
        self.sync._restore_accounts(self.node, self.name, case.read())
        self.node.fence_environment.assert_called_once()
        self.assertEqual([23, 24, 24], case.delivered)

    def test_inactive_cc_rejects_unconfirmed_status_or_wrong_maintenance(self) -> None:
        """网关故障、身份漂移及其他作业的隔离记录均不得冒充正常停机。@return 无。"""
        job, _ = self._inactive_cc_job()
        job['source_restored'] = ['21']
        config = {'account_id': 23, 'platform': 'claude_code', 'auth_type': 'oauth', 'status': 'disabled'}
        for change in ({'account_id': 24}, {'platform': 'antigravity'}, {'auth_type': 'setup_token'},
                       {'status': None}, {'status': 'unknown'}):
            self.sync.gateway._request.side_effect = [{**config, **change}]
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, '网关账号身份或状态'):
                self.sync._restore_accounts(self.node, self.name, job)
        self.sync.gateway._request.side_effect = ConnectionError('网关暂时不可达')
        with self.assertRaises(ConnectionError):
            self.sync._restore_accounts(self.node, self.name, job)
        self.sync.gateway._request.side_effect = [config, config]
        self.node._command.return_value = json.dumps({'protocol': 1, **job['fences']['21'],
            'operation_id': 'a' * 32, 'phase': 'cancelled'}).encode()
        with self.assertRaisesRegex(ValueError, '停止及撤销证明'):
            self.sync._restore_accounts(self.node, self.name, job)
        job['fences'].clear()
        with self.assertRaisesRegex(ValueError, '隔离范围'):
            self.sync._restore_accounts(self.node, self.name, job)
        self.node.prepare_environment.assert_not_called()
        self.node.migration_environment.assert_not_called()
        self.service.deliver_preparation.assert_not_called()
        with self.fixture.database() as connection:
            self.assertEqual('ready', connection.execute('SELECT state FROM account_environments WHERE account_id=21').fetchone()[0])

    def test_draining_failure_rolls_back_without_touching_unfenced_cc(self) -> None:
        """首个账号隔离前失败时，回退保留后续停用账号，既不启动也不伪造停机。@return 无。"""
        self._inactive_cc_job()
        self._seed_remote_cc(20, gateway_id=22, generation=7, release='old-account')
        self._cc_gateway_mock([22, 23], statuses={22: 'disabled', 23: 'disabled'})
        self.remote.images.get.return_value.attrs = {'Id': 'sha256:' + 'a' * 64, 'Config': {'Labels': {
            'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': 'old-account'}}}
        self.remote.containers.get.side_effect = lambda key: self.old if key in (self.name, self.old.id) else (
            _ for _ in ()).throw(NotFound(key))
        self.sync.version = Mock(side_effect=ValueError('模拟原 CLI 版本读取失败'))
        self.node.fence_environment = Mock()
        with self.assertRaisesRegex(ValueError, '模拟原 CLI'):
            self.sync.install(self.installer, self.row['id'], 1)
        journal = self.node.private / 'maintenance/current.json'
        before = json.loads(journal.read_text())
        self.assertEqual('draining', before['phase'])
        self.assertEqual(2, len(before['accounts']))
        self.assertEqual({}, before['fences'])
        self.sync.recover_original(self.row['id'])
        self.assertEqual('rolled_back', json.loads(journal.read_text())['phase'])
        self.node.fence_environment.assert_not_called()
        self.node.migration_environment.assert_not_called()
        self.service.deliver_preparation.assert_not_called()
        with self.fixture.database() as connection:
            self.assertEqual(2, connection.execute("SELECT count(*) FROM account_environments WHERE state='ready'").fetchone()[0])

    def test_draining_rollback_skips_identity_only_but_keeps_later_phases_strict(self) -> None:
        """首个账号仅保存身份时回退应跳过，已完成隔离的阶段仍须提供完整证明。@return 无。"""
        job, _ = self._inactive_cc_job()
        job.update(phase='rolling_back_control', rollback_from='draining', fences={},
            cli_identities={'21': {'version': '2.1.293', 'identity': {}}})
        self.node._command.return_value = b'null'
        self.sync._restore_accounts(self.node, self.name, job, preserve=False)
        self.node.prepare_environment.assert_not_called()
        self.node.migration_environment.assert_not_called()
        self.sync._cli_identity = Mock(return_value={})
        job['rollback_from'] = 'switching'
        with self.assertRaisesRegex(ValueError, '缺少原作业的隔离范围'):
            self.sync._restore_accounts(self.node, self.name, job, preserve=False)

    def test_draining_rollback_recovers_lost_fence_without_touching_next_cc(self) -> None:
        """旧回退日志缺少停止回执时，只接续节点实测的同作业隔离，其余账号保持原状。@return 无。"""
        job, _ = self._inactive_cc_job()
        other, env, _ = self._seed_remote_cc(22, gateway_id=24, generation=6)
        job['accounts'].append({'account': other, 'environment': env})
        scope = job['fences'].pop('21')
        job.update(phase='rolling_back_control', old_release='old', old_image='old-image',
            old_running=True, old_container=self.old.id, cli_identities={'21': {'version': '2.1.293', 'identity': {}}},
            config_sha256=hashlib.sha256(self.service.store.get(self.row['id'])['config_json'].encode()).hexdigest())
        self.sync._save(job)
        self.sync._cli_identity = Mock(return_value={})
        self.remote.containers.get.side_effect = lambda key: self.old if key in (self.name, self.old.id) else (
            _ for _ in ()).throw(NotFound(key))
        receipt = {'protocol': 1, **scope, 'phase': 'fenced'}
        self.node._command.side_effect = lambda *args, **kwargs: json.dumps(receipt).encode()
        with patch.dict(receipt, operation_id='e' * 32), self.assertRaisesRegex(ValueError, '隔离记录'):
            self.sync.recover_original(self.row['id'])
        self.node.migration_environment.assert_not_called()

        def restore(name, payload, operation):
            receipt.update(phase='cancelled')
            return {'protocol': 1, **payload, 'phase': 'restored'}

        self.node.migration_environment.side_effect = restore
        self.sync.recover_original(self.row['id'])
        self.node.migration_environment.assert_called_once_with(self.name, scope, 'restore-source')
        finished = json.loads((self.node.private / 'maintenance/current.json').read_text())
        self.assertEqual('rolled_back', finished['phase'])
        self.assertEqual({'21': scope}, finished['fences'])
        with self.fixture.database() as connection:
            self.assertEqual([(21, 'stopped'), (22, 'ready')], [tuple(row) for row in connection.execute(
                'SELECT account_id,state FROM account_environments ORDER BY account_id')])

    def test_platform_restore_does_not_prestart_disabled_cc(self) -> None:
        """平台回退时同样先核对网关状态，防止原镜像的停用账号被提前拉起。@return 无。"""
        job, roles = self._inactive_cc_job()
        job.update(old_release='old', old_container=self.old.id, old_image='old-image', old_running=True,
            config_sha256=hashlib.sha256(self.service.store.get(self.row['id'])['config_json'].encode()).hexdigest(),
            data_policy='in_place', platform_operation=str(uuid.uuid4()), platform_epoch=str(uuid.uuid4()))
        self.sync._save(job)
        self.node.observe = Mock()
        gate = {'phase': 'blocked', 'operation_id': job['platform_operation'], 'epoch': job['platform_epoch'], 'active': 0}
        original = self.sync.gateway._request.side_effect
        self.sync.gateway._request.side_effect = lambda method, path: (
            gate if path == '/admin/runtime/system-update/status' else original(method, path))
        with patch('cluster_synchronization.UPDATE_GATE.state', return_value=gate):
            result = self.sync.restore_platform_snapshot(self.row['id'])
        self.assertEqual('ready', result['phase'])
        for role in roles:
            role.start.assert_not_called()
        self.service.deliver_preparation.assert_not_called()

    def test_platform_restore_starts_permitted_roles_in_order(self) -> None:
        """获准恢复的账号仍按网络、CLI 和发送器顺序复用旧容器。@return 无。"""
        job, roles = self._inactive_cc_job('active')
        job['phase'] = 'platform_restoring'
        starts = []
        for role in roles:
            role.start.side_effect = lambda current=role: starts.append(current.id)
        self.service.deliver_preparation = Mock(return_value={'binding': {}})
        self.service._adopt_remote = Mock()
        self.sync._restore_accounts(self.node, self.name, job, preserve=False)
        self.assertEqual([roles[1].id, roles[0].id, roles[2].id], starts)
        self.node.prepare_environment.assert_not_called()
        self.service.deliver_preparation.assert_called_once()
        self.service._adopt_remote.assert_called_once()

    def test_stopped_cc_snapshot_requires_same_roles_and_verified_historical_image(self) -> None:
        """后续升级仍能核对停用账号的旧镜像，拒绝活进程、异代回执与不匹配的历史镜像。@return 无。"""
        job, roles = self._inactive_cc_job()
        account, environment = job['accounts'][0]['account'], job['accounts'][0]['environment']
        self.sync._restore_accounts(self.node, self.name, job)
        with self.fixture.database() as connection:
            row = dict(connection.execute('SELECT * FROM account_environments WHERE account_id=21').fetchone())
        release = 'old-account'
        reference = image_reference('account', release, namespace='ghcr.io/silentflower')
        for role in roles:
            role.attrs['Config'] = {'Image': reference}
            role.attrs['State']['Restarting'] = False
        job.update(phase='completed', old_container=self.old.id, old_release='old',
            old_image='sha256:' + '1' * 64, old_account_release=release,
            config_sha256=hashlib.sha256(self.service.store.get(self.row['id'])['config_json'].encode()).hexdigest(),
            preparation_before={'account_reference': reference, 'account_image_id': roles[0].attrs['Image'],
                'account_release': release})
        directory = self.node.private / 'maintenance'
        atomic_json(directory / (job['job_id'] + '-container.json'), {'Id': self.old.id, 'Image': job['old_image'],
            'Config': {'Image': image_reference('control', 'old', namespace='ghcr.io/silentflower'),
                'Labels': self.old.labels, 'Env': [f'V3_ACCOUNT_IMAGE={reference}', f'V3_ACCOUNT_RELEASE={release}']}})
        self.sync._save(job)
        self.service.store.save_preparation(self.row['id'], 1, {'state': 'prepared', 'release': 'new',
            'account_reference': 'new:account', 'account_release': 'new', 'account_image_id': 'sha256:' + '3' * 64})
        self.service.local_client.images.get.return_value = Mock(attrs={'Id': 'sha256:' + '3' * 64})
        self.sync.version = lambda _: '2.1.293'
        self.node.prepare_environment.return_value = {
            'protocol': 1, 'node_key': self.row['node_key'],
            'account_id': 21, 'environment_id': environment['environment_id'], 'gateway_account_id': 23,
            'assignment_revision': 2, 'generation': 9, 'busy': False, 'state': 'stopped', 'runtime_release': release,
            'role_status': {'cli': 'exited', 'network': 'exited', 'sender': 'exited'}}
        with patch.dict('os.environ', {'V3_ACCOUNT_IMAGE': 'new:account'}), \
                patch('cluster_synchronization.image_config_digest', side_effect=lambda engine, ref: ref):
            result = self.sync.environment_snapshot(row, account)
            self.assertEqual({'verified': True, 'image_id': roles[0].attrs['Image'], 'release': release,
                'reference': reference}, result['origin'])
            self.assertTrue(result['inactive_stopped'])
            self.assertEqual(23, result['gateway_account_id'])
            # 归档完成、下一份作业尚未写入时，完整归档仍是同一份证明。
            (directory / 'current.json').rename(directory / (job['job_id'] + '.json'))
            self.assertEqual(result['origin'], self.sync.environment_snapshot(row, account, quiescent=False)['origin'])
            archive = directory / (job['job_id'] + '.json')
            mismatched = json.loads(archive.read_text())
            mismatched['accounts'][0]['environment']['generation'] += 1
            atomic_json(archive, mismatched)
            with self.assertRaisesRegex(ValueError, '历史镜像'):
                self.sync.environment_snapshot(row, account, quiescent=False)
            atomic_json(archive, job)
            atomic_text(directory / 'current.json', '{')
            with self.assertRaises(json.JSONDecodeError):
                self.sync.environment_snapshot(row, account, quiescent=False)
            atomic_json(directory / 'current.json', {'phase': 'restoring'})
            self.assertEqual(result['origin'], self.sync.environment_snapshot(row, account, quiescent=False)['origin'])
            for change in ({'Pid': 12}, {'Running': True}, {'Restarting': True}):
                with self.subTest(change=change), patch.dict(roles[1].attrs['State'], change), self.assertRaises(ValueError):
                    self.sync.environment_snapshot(row, account)
            with patch.dict(self.node.prepare_environment.return_value, {'generation': 10}), self.assertRaises(NodeSynchronizationWait):
                self.sync.environment_snapshot(row, account)
            job['preparation_before']['account_image_id'] = 'sha256:' + '4' * 64
            atomic_json(directory / (job['job_id'] + '.json'), job)
            with self.assertRaisesRegex(ValueError, '镜像'):
                self.sync.environment_snapshot(row, account)

    def test_cli_predownload_runs_before_draining_and_aborts_without_stopping_on_failure(self) -> None:
        """升级前 CLI 预下载必须在 draining/fencing 之前完成；预下载失败时零账号停机且暴露版本与原因。@return 无。"""
        from cli_preload import CliVersionPrepareError
        from cluster_synchronization import NodeCliPreparationError

        self._seed_remote_cc(41, gateway_id=410, generation=2)
        self.account_image.attrs['Config']['Labels'] = {
            'vibebench.cli-install-version': '2',
            'vibebench.tui-direct-protocol': '1',
        }
        self.old.attrs['Config'] = {'Env': ['V3_ACCOUNT_IMAGE=old:account', 'V3_ACCOUNT_RELEASE=old-account']}
        self.remote.images.get.return_value = Mock(attrs={'Id': 'sha256:' + 'a' * 64, 'Config': {'Labels': {
            'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': 'old-account',
        }}})
        self.sync.version = lambda _: '2.1.354'
        self.node.fence_environment = Mock()
        self.node.agy_environment = Mock()

        # 1. 预下载失败：在 draining/fencing 之前中止，原组件零停机。
        with patch('cluster_synchronization.preload_cli_on_docker',
                   side_effect=CliVersionPrepareError('timeout', '2.1.354')) as preload_mock:
            with self.assertRaises(NodeCliPreparationError) as ctx:
                self.sync.install(self.installer, self.row['id'], 1)
        preload_mock.assert_called_once()
        self.assertIn('2.1.354', preload_mock.call_args.args[3])
        self.assertEqual((ctx.exception.cli_version, ctx.exception.reason_code), ('2.1.354', 'timeout'))
        self.old.stop.assert_not_called()
        self.node.fence_environment.assert_not_called()
        self.node.agy_environment.assert_not_called()
        self.assertEqual(self.old.status, 'running')
        self.assertFalse((self.node.private / 'maintenance/current.json').exists())

        # 2. 通过 _install_node 核实结构化失败投影（phase='prefetching_cli' + cli_version）。
        self.service.synchronization = self.sync
        lock = self.service.operation_locks.setdefault(self.row['id'], __import__('threading').Lock())
        lock.acquire()
        with patch('cluster_synchronization.preload_cli_on_docker',
                   side_effect=CliVersionPrepareError('timeout', '2.1.354')):
            self.service._install_node(self.installer, self.row['id'], 1, lock, None)
        projected = next(item for item in self.service.store.list() if item['id'] == self.row['id'])
        self.assertEqual(projected['preparation']['state'], 'failed')
        self.assertEqual(projected['preparation']['phase'], 'prefetching_cli')
        self.assertEqual(projected['preparation']['cli_version'], '2.1.354')
        self.assertEqual(projected['preparation']['reason_code'], 'timeout')
        self.assertIn('2.1.354', projected['preparation']['reason'])

    def test_account_recovery_isolates_failed_claude_admits_peers_and_retries_only_failed(self) -> None:
        """Claude A 恢复超时失败时，AGY C 优先恢复且与 Claude B 即刻释放租约并开放接单；重试仅恢复 A 不打扰 B、C。@return 无。"""
        from cli_preload import CliVersionPrepareError
        from cluster_synchronization import NodeAccountRestorePartialError

        acc_a, env_a, _ = self._seed_remote_cc(41, gateway_id=410, generation=2, release='old-account')
        acc_b, env_b, _ = self._seed_remote_cc(42, gateway_id=420, generation=3, release='old-account')
        eid_c = self._seed_remote_agy(43, state='ready', generation=4)
        with self.fixture.database() as conn:
            env_c = dict(conn.execute('SELECT * FROM account_environments WHERE environment_id=?', (eid_c,)).fetchone())
        env_c.update(account_id=None, gateway_account_id=43, platform='antigravity')

        # 跟踪网关租约：区分 prepare / claim / release 顺序。
        lease_events: list[tuple[int, str]] = []
        lease_state: dict[int, list[dict]] = {410: [], 420: [], 43: []}

        def gateway_request(method, path, body=None, **kwargs):
            gid = int(path.split('/')[-2])
            if path.endswith('/config'):
                if gid == 43:
                    return {'account_id': 43, 'platform': 'antigravity', 'auth_type': 'oauth', 'status': 'active',
                            'work_enabled': True, 'concurrency': 2, 'proxy_url': 'http://127.0.0.1:8080',
                            'credential_state': {'phase': 'ready'}}
                return {'account_id': gid, 'platform': 'claude_code', 'auth_type': 'oauth', 'status': 'active'}
            if path.endswith('/work-control'):
                return {'work_enabled': True}
            if path.endswith('/lease'):
                if method == 'GET':
                    return {'holders': list(lease_state[gid]), 'active': 0, 'importing': 0, 'waiting': 0}
                op = body['operation']
                lease_events.append((gid, op))
                if op == 'prepare':
                    lease_state[gid] = [{'owner': body['owner'], 'generation': f'gen-{gid}-{len(lease_events)}'}]
                elif op == 'release':
                    lease_state[gid] = []
                return {'holders': list(lease_state[gid]), 'active': 0, 'importing': 0, 'waiting': 0}
            raise AssertionError(f'意外网关请求 {method} {path}')

        self.sync.gateway._request.side_effect = gateway_request
        self.old.attrs['Config'] = {'Env': ['V3_ACCOUNT_IMAGE=old:account', 'V3_ACCOUNT_RELEASE=old-account']}
        new_control = Mock(id='new-control', labels={**self.old.labels, 'vibebench.release': 'new'}, status='running')
        new_control.attrs = {'Image': 'new-image', 'Config': {'Env': ['V3_ACCOUNT_IMAGE=new:account', 'V3_ACCOUNT_RELEASE=new-account']},
                             'State': {'Running': True, 'Pid': 200}}
        self.remote.containers.get.side_effect = lambda key: new_control if key == self.name else self.old
        self.remote.images.get.return_value = Mock(id='sha256:' + 'b' * 64)
        self.service.preparation_capabilities = Mock(return_value={'files': True, 'restart': False})
        self.node.sender_socket = Mock(return_value=self.fixture.root / 'sender.sock')
        self.node.migration_environment = Mock(return_value={'protocol': 1, 'phase': 'restored'})

        order: list[str] = []
        fail_a = [True]

        def agy_env(container, payload, operation):
            if operation == 'agy-restore-source':
                return {'protocol': 1, 'phase': 'restored'}
            if operation == 'agy-prepare':
                order.append('agy:43')
                actual = {**env_c, 'generation': 5, 'state': 'ready',
                          'container_id': 'c43', 'network_container_id': 'n43', 'sender_container_id': 's43'}
                return {'protocol': 1, 'node_key': self.row['node_key'], 'assignment_revision': 2,
                        'environment': actual, 'sender_address': '172.18.0.43',
                        'binding': {'account_id': 43, 'environment_id': eid_c, 'generation': 5,
                                    'release_id': 'new-account', 'secret': 'k' * 40}}
            return {'protocol': 1}

        def deliver_cc(node_id, container, request, *, operation_id):
            gid = request.gateway_config['account_id']
            order.append(f'cc:{gid}')
            if gid == 410 and fail_a[0]:
                raise CliVersionPrepareError('timeout', '2.1.354')
            base_env = env_a if gid == 410 else env_b
            actual = {**base_env, 'generation': base_env['generation'] + 1, 'state': 'ready',
                      'container_id': f'c{gid}', 'network_container_id': f'n{gid}', 'sender_container_id': f's{gid}'}
            return {'protocol': 1, 'node_key': self.row['node_key'], 'assignment_revision': 2,
                    'environment': actual, 'sender_address': f'172.18.0.{10 if gid == 410 else 20}',
                    'binding': {'account_id': gid, 'environment_id': base_env['environment_id'],
                                'generation': actual['generation'], 'release_id': 'new-account', 'secret': 's' * 40}}

        self.node.agy_environment = Mock(side_effect=agy_env)
        self.service.deliver_preparation = Mock(side_effect=deliver_cc)

        # 构造已切换到新控制容器并进入 restoring 的持久作业。
        directory = self.node.private / 'maintenance'
        private_directory(directory)
        journal = directory / 'current.json'
        job = {
            'job_id': 'a' * 32, 'node_id': self.row['id'], 'node_key': self.row['node_key'],
            'config_sha256': hashlib.sha256(self.service.store.get(self.row['id'])['config_json'].encode()).hexdigest(),
            'revision': 1, 'target_release': 'new', 'old_release': 'old',
            'old_account_release': 'old-account', 'old_account_reference': 'old:account',
            'target_account_release': 'new-account', 'old_container': self.old.id, 'old_image': 'old-image',
            'old_running': True, 'phase': 'restoring', 'journal': str(journal), 'data_policy': 'in_place',
            'fences': {
                '41': {'operation_id': 'a' * 32, 'node_key': self.row['node_key'], 'account_id': 41,
                       'environment_id': env_a['environment_id'], 'assignment_revision': 2, 'generation': 2},
                '42': {'operation_id': 'a' * 32, 'node_key': self.row['node_key'], 'account_id': 42,
                       'environment_id': env_b['environment_id'], 'assignment_revision': 2, 'generation': 3},
            },
            'agy_fences': {
                '43': {'operation_id': 'a' * 32, 'node_key': self.row['node_key'], 'account_id': 43,
                       'environment_id': eid_c, 'assignment_revision': 2, 'generation': 4},
            },
            'accounts': [{'account': acc_a, 'environment': env_a}, {'account': acc_b, 'environment': env_b}],
            'agy_accounts': [{'account_id': 43, 'assignment_revision': 2, 'assignment_phase': 'ready', 'environment': env_c}],
            'leases': {}, 'agy_leases': {},
        }
        atomic_json(journal, job)

        # Pass 1：通过 _install_node 执行恢复，Claude A 超时失败，但 AGY C 与 Claude B 均立即恢复并释放租约！
        self.service.synchronization = self.sync
        lock = self.service.operation_locks.setdefault(self.row['id'], __import__('threading').Lock())
        lock.acquire()
        self.service._install_node(self.installer, self.row['id'], 1, lock, None)

        # AGY C 必须排在首位恢复，且 Claude B 同样完成恢复。
        self.assertEqual(order[0], 'agy:43')
        self.assertIn('cc:420', order)
        self.assertIn('cc:410', order)
        saved_job = json.loads(journal.read_text())
        self.assertEqual(saved_job['phase'], 'restoring')
        self.assertEqual(saved_job['agy_restored'], ['43'])
        self.assertEqual(saved_job['restored_accounts'], ['42'])
        self.assertEqual(saved_job.get('leases', {}), {})
        self.assertEqual(saved_job.get('agy_leases', {}), {})
        self.assertIn('claude:41', saved_job['account_failures'])
        self.assertEqual(saved_job['account_failures']['claude:41']['cli_version'], '2.1.354')

        # 公开节点投影清晰展示 restoring_partial 与失败账号清单。
        projected = next(item for item in self.service.store.list() if item['id'] == self.row['id'])
        self.assertEqual(projected['preparation']['phase'], 'restoring_partial')
        self.assertEqual(projected['preparation']['restored_accounts_count'], 2)
        self.assertEqual(projected['preparation']['total_accounts_count'], 3)
        self.assertEqual(len(projected['preparation']['failed_accounts']), 1)
        self.assertEqual(projected['preparation']['failed_accounts'][0]['cli_version'], '2.1.354')

        # 准入核验（P1-1）：全局门禁空闲时 B 和 C 立即允许接单、A 保持拦截；且 cluster_transport.acquire 放行 Claude B！
        gate_dir = self.fixture.root / 'update-gate'
        private_directory(gate_dir)
        atomic_json(gate_dir / 'admission.json', {
            'schema_version': 1, 'deployment': 'synthetic', 'operation_id': None,
            'epoch': str(uuid.uuid4()), 'phase': 'idle', 'target_release': None,
            'revision': str(uuid.uuid4()), 'created_at': '2026-12-22T00:00:00Z',
        })
        (gate_dir / 'admission.json').chmod(0o600)
        node_row = self.service.store.get(self.row['id'])
        with patch.dict('os.environ', {'V3_UPDATE_GATE_DIR': str(gate_dir), 'V3_DEPLOYMENT_ID': 'synthetic',
                                       'V3_RELEASE': 'new', 'V3_ACCOUNT_RELEASE': 'new-account'}):
            self.assertTrue(self.service.node_account_admitted(node_row, kind='agy', account_id=43,
                environment_id=eid_c, target_release='new'))
            self.assertTrue(self.service.node_account_admitted(node_row, kind='claude', account_id=42,
                environment_id=env_b['environment_id'], target_release='new'))
            self.assertFalse(self.service.node_account_admitted(node_row, kind='claude', account_id=41,
                environment_id=env_a['environment_id'], target_release='new'))
            with patch('cluster_transport.tui_install_record', return_value={'control_release': 'new', 'account_release': 'new-account'}), \
                    patch('cluster_transport.tui_install_node', return_value={'release': 'old', 'environments': {}}):
                acquired = self.service.transports.acquire(self.row['node_key'], env_b['environment_id'], 2,
                    'Bearer ' + 's' * 40, path='internal/tui-v2/send')
                self.service.transports.end(acquired)

        # Pass 2：修复 Claude A 后重试，验证仅对 A 申请租约并投递，零打扰 B 与 AGY C！
        lease_events.clear()
        order.clear()
        fail_a[0] = False
        lock.acquire()
        self.service._install_node(self.installer, self.row['id'], 1, lock, None)
        self.assertEqual(order, ['cc:410'])
        self.assertEqual({gid for gid, _ in lease_events}, {410})
        self.assertEqual(json.loads(journal.read_text())['phase'], 'completed')
        final_node = next(item for item in self.service.store.list() if item['id'] == self.row['id'])
        self.assertEqual(final_node['preparation']['state'], 'prepared')
        self.assertNotIn('failed_accounts', final_node['preparation'])

    def test_residual_lease_reconciled_on_retry_without_rebuilding_recovered_account(self) -> None:
        """P0-1：账号成功落盘但租约释放失败/进程重启后，重试仅补归还残留租约，不重申租约也不重建容器。@return 无。"""
        acc_b, env_b, _ = self._seed_remote_cc(42, gateway_id=420, generation=3, release='old-account')
        proof = {'owner': 'node-sync:' + 'b' * 32 + ':42', 'generation': 'gen-residual-1'}
        holders = [dict(proof)]
        lease_ops: list[str] = []

        def gateway_request(method, path, body=None, **kwargs):
            if method == 'GET' and path.endswith('/lease'):
                return {'holders': list(holders), 'active': 0, 'importing': 0, 'waiting': 0}
            if method == 'POST' and path.endswith('/lease'):
                lease_ops.append(body['operation'])
                if body['operation'] == 'release':
                    holders.clear()
                return {'holders': list(holders), 'active': 0, 'importing': 0, 'waiting': 0}
            raise AssertionError(f'不应触发其它网关请求 {method} {path}')

        self.sync.gateway._request.side_effect = gateway_request
        self.service.deliver_preparation = Mock(side_effect=AssertionError('已恢复账号不得重复重建'))
        directory = self.node.private / 'maintenance'
        private_directory(directory)
        journal = directory / 'current.json'
        job = {
            'job_id': 'b' * 32, 'node_id': self.row['id'], 'node_key': self.row['node_key'],
            'config_sha256': hashlib.sha256(self.service.store.get(self.row['id'])['config_json'].encode()).hexdigest(),
            'revision': 1, 'target_release': 'new', 'old_release': 'old',
            'old_account_release': 'old-account', 'target_account_release': 'new-account',
            'old_container': self.old.id, 'old_image': 'old-image', 'old_running': True,
            'phase': 'restoring', 'journal': str(journal), 'data_policy': 'in_place',
            'fences': {}, 'agy_fences': {}, 'agy_accounts': [],
            'accounts': [{'account': acc_b, 'environment': env_b}],
            'restored_accounts': ['42'],
            'leases': {'42': dict(proof)},
            'account_failures': {'claude:42': {'account_id': 42, 'kind': 'claude', 'name': 'acc-42',
                'environment_id': env_b['environment_id'], 'stage': 'restoring', 'code': 'lease_release_failed',
                'reason': '租约释放未确认'}},
        }
        atomic_json(journal, job)
        self.service.store.save_preparation(self.row['id'], 1, {'state': 'failed', 'phase': 'restoring_partial',
            'current_release': 'new', 'target_release': 'new'})

        # 租约尚未补归还前不得提前放行该账号。
        self.assertFalse(self.service.node_account_admitted(
            self.service.store.get(self.row['id']), kind='claude', account_id=42,
            environment_id=env_b['environment_id'], target_release='new'))

        result = self.sync.install(self.installer, self.row['id'], 1)
        self.assertEqual(result['state'], 'prepared')
        self.assertEqual(lease_ops, ['release'])
        self.assertEqual(holders, [])
        self.service.deliver_preparation.assert_not_called()
        self.assertEqual(json.loads(journal.read_text())['phase'], 'completed')

    def test_agy_waiting_capacity_not_marked_restored_and_retries_independently(self) -> None:
        """P1-4：AGY 恢复返回 waiting_capacity 时不得记入 agy_restored，容量恢复后单独重试该账号。@return 无。"""
        from cluster_synchronization import NodeAccountRestorePartialError

        eid = self._seed_remote_agy(44, state='ready', generation=4)
        self._agy_gateway_mock(44, status='active')
        with self.fixture.database() as conn:
            env = dict(conn.execute('SELECT * FROM account_environments WHERE environment_id=?', (eid,)).fetchone())
        env.update(account_id=None, gateway_account_id=44, platform='antigravity')
        new_control = Mock(id='new-control', attrs={'Config': {'Env': ['V3_ACCOUNT_IMAGE=new:account', 'V3_ACCOUNT_RELEASE=new-account']}})
        self.remote.containers.get.side_effect = lambda key: new_control if key == self.name else self.old
        self.node.sender_socket = Mock(return_value=self.fixture.root / 'agy44.sock')

        directory = self.node.private / 'maintenance'
        private_directory(directory)
        journal = directory / 'current.json'
        job = {
            'job_id': 'c' * 32, 'node_id': self.row['id'], 'node_key': self.row['node_key'],
            'old_account_release': 'old-account', 'journal': str(journal),
            'phase': 'restoring', 'fences': {}, 'agy_fences': {}, 'accounts': [],
            'agy_accounts': [{'account_id': 44, 'assignment_revision': 2, 'assignment_phase': 'ready', 'environment': env}],
        }
        atomic_json(journal, job)

        # 首轮返回 waiting_capacity（binding=None）：必须留在待恢复集合，不记入 agy_restored！
        self.node.agy_environment = Mock(return_value={
            'protocol': 1, 'node_key': self.row['node_key'], 'assignment_revision': 2,
            'preparation_reason': 'waiting_capacity', 'binding': None,
            'environment': {**env, 'state': 'stopped', 'container_id': None, 'network_container_id': None, 'sender_container_id': None},
        })
        with self.assertRaises(NodeAccountRestorePartialError) as ctx:
            self.sync._restore_accounts(self.node, self.name, job, preserve=True)
        self.assertEqual(ctx.exception.failed_accounts[0]['code'], 'waiting_capacity')
        saved = json.loads(journal.read_text())
        self.assertNotIn('44', saved.get('agy_restored', []))

        # 二轮容量恢复返回有效绑定：成功登记 agy_restored 与中继。
        self.node.agy_environment = Mock(return_value={
            'protocol': 1, 'node_key': self.row['node_key'], 'assignment_revision': 2,
            'sender_address': '172.18.0.44',
            'environment': {**env, 'generation': 5, 'state': 'ready',
                            'container_id': 'c44', 'network_container_id': 'n44', 'sender_container_id': 's44'},
            'binding': {'account_id': 44, 'environment_id': eid, 'generation': 5,
                        'release_id': 'new-account', 'secret': 'r' * 40},
        })
        self.sync._restore_accounts(self.node, self.name, saved, preserve=True)
        self.assertIn('44', json.loads(journal.read_text())['agy_restored'])

    def test_platform_rollback_resets_forward_restored_sets_and_isolates_restore_source(self) -> None:
        """P1-5：正向部分恢复后进入原地平台回滚，不沿用正向成功集跳过账号，且首个账号撤销失败不阻止回滚其余账号。@return 无。"""
        from cluster_synchronization import NodeAccountRestorePartialError
        from system_update_gate import UPDATE_GATE

        acc_a, env_a, _ = self._seed_remote_cc(51, gateway_id=510, generation=2, release='old-account')
        eid_agy = self._seed_remote_agy(52, state='ready', generation=4)
        with self.fixture.database() as conn:
            env_agy = dict(conn.execute('SELECT * FROM account_environments WHERE environment_id=?', (eid_agy,)).fetchone())
        env_agy.update(account_id=None, gateway_account_id=52, platform='antigravity')

        def gw(method, path, body=None, **kwargs):
            if path == '/admin/runtime/system-update/status':
                return {'phase': 'blocked', 'operation_id': 'op-rb', 'epoch': 'ep-rb', 'active': 0}
            if path.endswith('/work-control'):
                return {'work_enabled': True}
            if path.endswith('/52/config'):
                return {'account_id': 52, 'platform': 'antigravity', 'auth_type': 'oauth', 'status': 'active',
                        'work_enabled': True, 'concurrency': 2, 'proxy_url': 'http://127.0.0.1:8080',
                        'credential_state': {'phase': 'ready'}}
            return {'account_id': 510, 'platform': 'claude_code', 'auth_type': 'oauth', 'status': 'active'}

        self.sync.gateway._request.side_effect = gw
        self.old.attrs['Config'] = {'Env': ['V3_ACCOUNT_IMAGE=old:account', 'V3_ACCOUNT_RELEASE=old-account']}
        self.node.observe = Mock()
        self.node.sender_socket = Mock(return_value=self.fixture.root / 'agy52.sock')
        self.node.migration_environment = Mock(side_effect=ValueError('模拟首个账号回滚撤销失败'))
        agy_restored_calls: list[str] = []

        def agy_env(container, payload, operation):
            agy_restored_calls.append(operation)
            if operation == 'agy-prepare':
                return {'protocol': 1, 'node_key': self.row['node_key'], 'assignment_revision': 2,
                        'sender_address': '172.18.0.52',
                        'environment': {**env_agy, 'generation': 5, 'state': 'ready',
                                        'container_id': 'old-c52', 'network_container_id': 'old-n52', 'sender_container_id': 'old-s52'},
                        'binding': {'account_id': 52, 'environment_id': eid_agy, 'generation': 5,
                                    'release_id': 'old-account', 'secret': 'm' * 40}}
            return {'protocol': 1, 'phase': 'restored'}

        self.node.agy_environment = Mock(side_effect=agy_env)
        directory = self.node.private / 'maintenance'
        private_directory(directory)
        journal = directory / 'current.json'
        # 模拟正向恢复已把 51、52 都记入正向成功集后触发平台回滚。
        job = {
            'job_id': 'd' * 32, 'node_id': self.row['id'], 'node_key': self.row['node_key'],
            'config_sha256': hashlib.sha256(self.service.store.get(self.row['id'])['config_json'].encode()).hexdigest(),
            'platform_operation': 'op-rb', 'platform_epoch': 'ep-rb',
            'target_release': 'new', 'old_release': 'old', 'old_image': 'old-image',
            'old_account_release': 'old-account', 'old_container': self.old.id, 'old_running': True,
            'phase': 'restoring', 'journal': str(journal), 'data_policy': 'in_place',
            'restored_accounts': ['51'], 'agy_restored': ['52'],
            'fences': {'51': {'operation_id': 'd' * 32, 'node_key': self.row['node_key'], 'account_id': 51,
                              'environment_id': env_a['environment_id'], 'assignment_revision': 2, 'generation': 2}},
            'agy_fences': {'52': {'operation_id': 'd' * 32, 'node_key': self.row['node_key'], 'account_id': 52,
                                  'environment_id': eid_agy, 'assignment_revision': 2, 'generation': 4}},
            'accounts': [{'account': acc_a, 'environment': env_a}],
            'agy_accounts': [{'account_id': 52, 'assignment_revision': 2, 'assignment_phase': 'ready', 'environment': env_agy}],
        }
        atomic_json(journal, job)
        with patch.object(UPDATE_GATE, 'state', return_value={'phase': 'blocked', 'operation_id': 'op-rb', 'epoch': 'ep-rb'}):
            with self.assertRaises(NodeAccountRestorePartialError):
                self.sync.restore_platform_snapshot(self.row['id'])
        # 尽管 52 在正向成功集里且 51 回滚失败，52 依然在回滚方向完成 agy-restore-source 与 agy-prepare，且作业绝不虚报 platform_restored！
        self.assertEqual(agy_restored_calls, ['agy-restore-source', 'agy-prepare'])
        saved = json.loads(journal.read_text())
        self.assertEqual(saved['phase'], 'platform_restoring')
        self.assertEqual(saved['rollback_agy_restored'], ['52'])
        self.assertIn('claude:51', saved['account_failures'])

        # P1-5 回归：二次进入 restore_platform_snapshot 会再次全停所有容器，必须无条件重置 rollback_* 并把 51 与 52 全部恢复。
        agy_restored_calls.clear()
        self.node.migration_environment = Mock(return_value={'protocol': 1, 'phase': 'restored'})
        self.service.deliver_preparation = Mock(return_value={
            'protocol': 1, 'node_key': self.row['node_key'], 'assignment_revision': 2,
            'sender_address': '172.18.0.51',
            'environment': {**env_a, 'generation': 3, 'state': 'ready',
                            'container_id': 'old-c51', 'network_container_id': 'old-n51', 'sender_container_id': 'old-s51'},
            'binding': {'account_id': 510, 'environment_id': env_a['environment_id'], 'generation': 3,
                        'release_id': 'old-account', 'secret': 'k' * 40},
        })
        self.node.sender_socket = Mock(return_value=self.fixture.root / 'rb.sock')
        with patch.object(UPDATE_GATE, 'state', return_value={'phase': 'blocked', 'operation_id': 'op-rb', 'epoch': 'ep-rb'}):
            restored = self.sync.restore_platform_snapshot(self.row['id'])
        self.assertEqual(restored['state'], 'prepared')
        self.assertEqual(agy_restored_calls, ['agy-prepare'])
        final_saved = json.loads(journal.read_text())
        self.assertEqual(final_saved['phase'], 'platform_restored')
        self.assertIn('51', final_saved['rollback_restored_accounts'])
        self.assertIn('52', final_saved['rollback_agy_restored'])

    def test_heartbeat_failure_blocks_completed_and_retry_releases_residual_lease(self) -> None:
        """P0-3：租约心跳失联时退出上下文不得静默成功，必须拒绝写 completed 并于下轮重试补归还。@return 无。"""
        from cluster_synchronization import NodeAccountRestorePartialError, NodeSynchronizationWait
        import time

        acc, env, _ = self._seed_remote_cc(61, gateway_id=610, generation=2, release='old-account')
        proof = {'owner': 'node-sync:' + 'e' * 32 + ':61', 'generation': 'gen-hb-1'}
        holders: list[dict] = []
        heartbeat_seen = __import__('threading').Event()
        release_fail = [True]

        def gw(method, path, body=None, **kwargs):
            if method == 'GET' and path.endswith('/lease'):
                return {'holders': list(holders), 'active': 0, 'importing': 0, 'waiting': 0}
            if method == 'POST' and path.endswith('/lease'):
                op = body['operation']
                if op == 'prepare':
                    holders[:] = [dict(proof)]
                    return {'holders': list(holders), 'active': 0, 'importing': 0, 'waiting': 0}
                if op == 'claim':
                    return {'holders': list(holders), 'active': 0, 'importing': 0, 'waiting': 0}
                if op == 'heartbeat':
                    heartbeat_seen.set()
                    return {'holders': []}  # 触发心跳失联 failed.set()
                if op == 'release':
                    if release_fail[0]:
                        raise RuntimeError('gateway release unavailable')
                    holders.clear()
                    return {'holders': []}
            raise AssertionError(f'unexpected gateway call {method} {path}')

        self.sync.gateway._request.side_effect = gw
        directory = self.node.private / 'maintenance'
        private_directory(directory)
        journal = directory / 'current.json'
        job = {
            'job_id': 'e' * 32, 'node_id': self.row['id'], 'node_key': self.row['node_key'],
            'phase': 'restoring', 'journal': str(journal),
            'accounts': [{'account': acc, 'environment': env}], 'agy_accounts': [],
            'restored_accounts': ['61'], 'leases': {}, 'agy_leases': {},
        }
        atomic_json(journal, job)

        # 1. 心跳线程真实失败时离开 _lease 必须显式抛出 NodeSynchronizationWait，且保留持久化 proof。
        orig_wait = __import__('threading').Event.wait

        def fast_wait(ev, timeout=None):
            return orig_wait(ev, 0.01 if timeout == 5 else timeout)

        with patch.object(__import__('threading').Event, 'wait', fast_wait):
            with self.assertRaises(NodeSynchronizationWait):
                with self.sync._lease(acc, job):
                    self.assertTrue(heartbeat_seen.wait(2), '心跳线程必须真实触发失联')
                    time.sleep(0.05)
        self.assertIn('61', job['leases'])

        # 2. completed 前核对在 release 仍不可达时必须抛出 NodeAccountRestorePartialError 并保持 restoring。
        with self.assertRaises(NodeAccountRestorePartialError) as ctx:
            self.sync._verify_leases_released_before_complete(job)
        self.assertEqual(ctx.exception.failed_accounts[0]['code'], 'lease_release_failed')
        self.assertEqual(json.loads(journal.read_text())['phase'], 'restoring')
        self.assertIn('61', json.loads(journal.read_text())['leases'])

        # 3. 网关恢复后再次核对通过 _release_residual_lease 补归还并清空残留租约。
        release_fail[0] = False
        self.sync._verify_leases_released_before_complete(job)
        self.assertEqual(holders, [])
        self.assertEqual(job.get('leases', {}), {})
        self.assertEqual(job.get('account_failures', {}), {})

    def test_cli_preload_failure_preserves_original_release_and_admission(self) -> None:
        """P1-3：停机前 CLI 预下载失败保留原已验证运行发行且不阻断原服务业务准入。@return 无。"""
        from cluster_synchronization import NodeCliPreparationError

        acc, env, _ = self._seed_remote_cc(62, gateway_id=620, generation=2, release='cur-account')
        self.service.store.save_preparation(self.row['id'], 1, {
            'state': 'prepared', 'release': 'cur', 'account_release': 'cur-account',
            'account_image_id': 'sha256:' + '3' * 64, 'account_reference': 'acc:cur',
        })
        self.service.synchronization = Mock()
        self.service.synchronization.install.side_effect = NodeCliPreparationError('2.1.354', 'timeout', 'CLI 2.1.354 预下载超时')
        self.service.synchronization.recover_original = Mock()
        # 模拟 prepare_node 进入 checking 并由 _install_node 遇到预下载失败。
        self.service.store.save_preparation(self.row['id'], 1, {
            'state': 'preparing', 'phase': 'prefetching_cli', 'target_release': 'cur',
            'current_release': 'cur', 'release': 'cur', 'account_release': 'cur-account',
            'original_preparation': {'state': 'prepared', 'release': 'cur', 'account_release': 'cur-account'},
        })
        lock = self.service.operation_locks.setdefault(self.row['id'], __import__('threading').Lock())
        lock.acquire()
        self.service._install_node(self.installer, self.row['id'], 1, lock, None)

        node_row = self.service.store.get(self.row['id'])
        saved = json.loads(node_row['preparation_json'])
        self.assertEqual(saved['state'], 'failed')
        self.assertEqual(saved['phase'], 'prefetching_cli')
        self.assertEqual(saved['release'], 'cur')
        self.assertEqual(saved['cli_version'], '2.1.354')

        gate_dir = self.fixture.root / 'gate-p13'
        private_directory(gate_dir)
        atomic_json(gate_dir / 'admission.json', {
            'schema_version': 1, 'deployment': 'synthetic', 'operation_id': None,
            'epoch': str(uuid.uuid4()), 'phase': 'idle', 'target_release': None,
            'revision': str(uuid.uuid4()), 'created_at': '2026-12-22T00:00:00Z',
        })
        (gate_dir / 'admission.json').chmod(0o600)
        with patch.dict('os.environ', {'V3_UPDATE_GATE_DIR': str(gate_dir), 'V3_DEPLOYMENT_ID': 'synthetic'}):
            self.assertTrue(self.service.node_account_admitted(
                node_row, kind='claude', account_id=62, environment_id=env['environment_id'],
                target_release='cur', account_release='cur-account',
            ))
            self.assertTrue(self.service.node_account_admitted(
                node_row, kind='agy', account_id=63, environment_id=None, target_release='cur',
            ))

        # 真实跨版本 old → new 预下载失败（不 mock install()）：零停机、不写 current.json、保留 release='old'，且既有隧道照常放行。
        from cli_preload import CliVersionPrepareError
        from cluster_transport import NodeTransport
        self.service.store.save_preparation(self.row['id'], 1, {
            'state': 'prepared', 'release': 'old', 'account_release': 'old-account',
        })
        self.service.synchronization = self.sync
        self.sync.gateway._request.reset_mock()
        self.old.stop.reset_mock()
        self.service.transports.register(NodeTransport(
            self.row['id'], self.row['node_key'], 62, env['environment_id'], 2, 2,
            self.fixture.root / 'old62.sock', 'z' * 40, gateway_account_id=620, release_id='old-account',
        ))
        fake_acc_img = SimpleNamespace(attrs={'Id': 'sha256:' + 'a' * 64, 'Config': {'Labels': {'vibebench.cli-install-version': '2'}}})
        fake_ctrl_img = SimpleNamespace(id='sha256:' + 'b' * 64, attrs={'Id': 'sha256:' + 'b' * 64})
        self.installer.prefetch_images = Mock(return_value=('new-account', fake_ctrl_img, fake_acc_img))
        with patch('cluster_synchronization.preload_cli_on_docker',
                   side_effect=CliVersionPrepareError('timeout', '2.1.354')):
            lock.acquire()
            self.service._install_node(self.installer, self.row['id'], 1, lock, None)
        self.old.stop.assert_not_called()
        self.sync.gateway._request.assert_not_called()
        self.assertFalse((self.node.private / 'maintenance/current.json').exists())
        saved_cross = json.loads(self.service.store.get(self.row['id'])['preparation_json'])
        self.assertEqual(saved_cross['phase'], 'prefetching_cli')
        self.assertEqual(saved_cross['release'], 'old')
        # 既有旧版传输隧道在预下载失败后仍可正常转发业务流量（零停服）。
        acquired = self.service.transports.acquire(self.row['node_key'], env['environment_id'], 2,
            'Bearer ' + 'z' * 40, path='internal/status')
        self.service.transports.end(acquired)

    def test_rollback_control_lease_release_failure_keeps_rolling_back_and_retries_cleanly(self) -> None:
        """P0-1：控制切换失败回滚叠加租约释放失败时禁止写 rolled_back，下轮重试补归还后才收口。@return 无。"""
        from cluster_synchronization import NodeAccountRestorePartialError, NodeSynchronizationWait

        acc, env, _ = self._seed_remote_cc(81, gateway_id=810, generation=2, release='old-account')
        self.old.attrs['Config'] = {'Env': ['V3_ACCOUNT_IMAGE=old:account', 'V3_ACCOUNT_RELEASE=old-account']}
        self.old.status = 'running'
        self.remote.images.get.return_value = SimpleNamespace(
            id='sha256:' + '1' * 64,
            attrs={'Id': 'sha256:' + '1' * 64, 'Config': {'Labels': {'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': 'old-account'}}},
        )
        holders: list[dict] = []
        release_fail = [True]

        def gw(method, path, body=None, **kwargs):
            if path.endswith('/config'):
                return {'account_id': 810, 'platform': 'claude_code', 'auth_type': 'oauth', 'status': 'active'}
            if path.endswith('/work-control'):
                return {'work_enabled': True}
            if method == 'GET' and path.endswith('/lease'):
                return {'holders': list(holders), 'active': 0, 'importing': 0, 'waiting': 0}
            if method == 'POST' and path.endswith('/lease'):
                op = body['operation']
                if op == 'prepare':
                    holders[:] = [{'owner': body['owner'], 'generation': 'g-rb-1'}]
                    return {'holders': list(holders), 'active': 0, 'importing': 0, 'waiting': 0}
                if op == 'claim':
                    return {'holders': list(holders), 'active': 0, 'importing': 0, 'waiting': 0}
                if op == 'heartbeat':
                    return {'holders': list(holders)}
                if op == 'release':
                    if release_fail[0]:
                        raise RuntimeError('gateway release timeout during rollback')
                    holders.clear()
                    return {'holders': []}
            raise AssertionError(f'unexpected gateway call {method} {path}')

        self.sync.gateway._request.side_effect = gw
        self.sync.version = lambda account: '2.1.293'
        self.node.fence_environment = Mock(side_effect=lambda container, payload: {'phase': 'fenced', **payload})
        self.node.migration_environment = Mock(return_value={'protocol': 1, 'phase': 'restored'})
        self.node.sender_socket = Mock(return_value=self.fixture.root / 'rb81.sock')
        self.service.deliver_preparation = Mock(return_value={
            'protocol': 1, 'node_key': self.row['node_key'], 'assignment_revision': 2,
            'sender_address': '172.18.0.81',
            'environment': {**env, 'generation': 3, 'state': 'ready',
                            'container_id': 'c81', 'network_container_id': 'n81', 'sender_container_id': 's81'},
            'binding': {'account_id': 810, 'environment_id': env['environment_id'], 'generation': 3,
                        'release_id': 'old-account', 'secret': 'q' * 40},
        })
        self.installer.prepare = Mock(side_effect=RuntimeError('candidate control failed to start'))

        # Pass 1：控制切换失败进入 _rollback_control，但网关 release 不可达 → 禁止写入 rolled_back，保留 leases 证明。
        with patch.object(self.sync, '_preload_node_cli', return_value=[]), \
                patch.object(self.sync, '_cli_identity', return_value={'device_id': 'd', 'account_uuid': 'u', 'source': 's'}), \
                patch.object(self.sync, '_prepare_tui_kernel'):
            with self.assertRaises(NodeAccountRestorePartialError):
                self.sync.install(self.installer, self.row['id'], 1)
        journal = self.node.private / 'maintenance/current.json'
        saved = json.loads(journal.read_text())
        self.assertEqual(saved['phase'], 'rolling_back_control')
        self.assertIn('81', saved['leases'])
        self.assertEqual(len(holders), 1)

        # Pass 2：网关恢复后下轮 install() 自动重入 rolling_back_control，幂等补归还残留租约后收口为 rolled_back。
        release_fail[0] = False
        self.service.deliver_preparation.reset_mock()
        with self.assertRaises(NodeSynchronizationWait):
            self.sync.install(self.installer, self.row['id'], 1)
        self.assertEqual(holders, [])
        self.service.deliver_preparation.assert_not_called()
        final_saved = json.loads(journal.read_text())
        self.assertEqual(final_saved['phase'], 'rolled_back')
        self.assertEqual(final_saved.get('leases', {}), {})

    def test_restoring_retry_via_prepare_node_keeps_new_release_and_admits_healthy_account(self) -> None:
        """P1-4：通过真实 prepare_node() 重试部分恢复且失败账号租约持续等待时，已恢复健康账号全程持续放行。@return 无。"""
        acc_ok, env_ok, _ = self._seed_remote_cc(82, gateway_id=820, generation=4, release='new-account')
        acc_wait, env_wait, _ = self._seed_remote_cc(83, gateway_id=830, generation=3, release='old-account')
        node_row = self.service.store.get(self.row['id'])
        digest = hashlib.sha256(node_row['config_json'].encode()).hexdigest()
        directory = self.node.private / 'maintenance'
        private_directory(directory)
        journal = directory / 'current.json'
        job = {
            'job_id': 'a' * 32, 'node_id': self.row['id'], 'node_key': self.row['node_key'],
            'config_sha256': digest, 'revision': 1,
            'target_release': 'new', 'old_release': 'old',
            'old_account_release': 'old-account', 'target_account_release': 'new-account',
            'old_container': self.old.id, 'old_image': 'old-image', 'old_running': True,
            'phase': 'restoring', 'journal': str(journal), 'data_policy': 'in_place',
            'fences': {}, 'agy_fences': {}, 'agy_accounts': [],
            'accounts': [{'account': acc_ok, 'environment': env_ok}, {'account': acc_wait, 'environment': env_wait}],
            'restored_accounts': ['82'], 'leases': {}, 'agy_leases': {},
            'account_failures': {'claude:83': {'account_id': 83, 'kind': 'claude', 'code': 'cli_timeout', 'reason': '超时'}},
        }
        atomic_json(journal, job)
        self.service.store.save_preparation(self.row['id'], 1, {
            'state': 'failed', 'phase': 'restoring_partial', 'current_release': 'new', 'target_release': 'new',
            'original_preparation': {'state': 'prepared', 'release': 'old', 'account_release': 'old-account'},
        })
        gate_dir = self.fixture.root / 'gate-p14-retry'
        private_directory(gate_dir)
        atomic_json(gate_dir / 'admission.json', {
            'schema_version': 1, 'deployment': 'synthetic', 'operation_id': None,
            'epoch': str(uuid.uuid4()), 'phase': 'idle', 'target_release': None,
            'revision': str(uuid.uuid4()), 'created_at': '2026-12-22T00:00:00Z',
        })
        (gate_dir / 'admission.json').chmod(0o600)

        # 模拟失败账号 83 在重试租约阶段仍被其它工作占用（持续返回 active=1 触发等待）。
        self.sync.gateway._request.side_effect = lambda method, path, body=None, **kw: (
            {'holders': [{'owner': 'other-worker', 'generation': 'g9'}], 'active': 1, 'importing': 0, 'waiting': 0}
        )
        self.service.synchronization = self.sync
        with patch.dict('os.environ', {'V3_UPDATE_GATE_DIR': str(gate_dir), 'V3_DEPLOYMENT_ID': 'synthetic',
                                       'V3_RELEASE': 'new', 'V3_ACCOUNT_RELEASE': 'new-account'}), \
                patch('cluster_synchronization.tui_install_record', return_value=None):
            self.service.prepare_node(self.row['id'], 1, automatic=True, installer_override=self.installer)
            worker = self.service.install_workers.get(self.row['id'])
            if worker is not None:
                worker.join(10)
            after_row = self.service.store.get(self.row['id'])
            after_prep = json.loads(after_row['preparation_json'])
            self.assertEqual(after_prep['phase'], 'waiting')
            self.assertEqual(after_prep['current_release'], 'new')
            self.assertNotIn('release', after_prep)
            self.assertTrue(self.service.node_account_admitted(
                after_row, kind='claude', account_id=82, environment_id=env_ok['environment_id'], target_release='new',
            ))
            self.assertFalse(self.service.node_account_admitted(
                after_row, kind='claude', account_id=83, environment_id=env_wait['environment_id'], target_release='new',
            ))

    def test_tui_node_predecessors_admits_restored_account_during_partial_restore(self) -> None:
        """P1-4：节点处于部分恢复 restoring 时，已恢复且释放租约的账号可获得跨发行前驱证明，失败账号保持拦截。@return 无。"""
        acc_ok, env_ok, _ = self._seed_remote_cc(71, gateway_id=710, generation=4, release='new-account')
        acc_fail, env_fail, _ = self._seed_remote_cc(72, gateway_id=720, generation=3, release='old-account')
        node_row = self.service.store.get(self.row['id'])
        digest = hashlib.sha256(node_row['config_json'].encode()).hexdigest()
        directory = self.node.private / 'maintenance'
        private_directory(directory)
        journal = directory / 'current.json'
        job_id = 'f' * 32
        job = {
            'job_id': job_id, 'node_id': self.row['id'], 'node_key': self.row['node_key'],
            'config_sha256': digest, 'revision': 1,
            'target_release': 'new', 'old_release': 'old',
            'old_account_release': 'old-account', 'target_account_release': 'new-account',
            'phase': 'restoring', 'journal': str(journal),
            'tui_install': {'operation_id': 'op-tui', 'epoch': 'ep-tui'},
            'tui_install_environments': {
                env_ok['environment_id']: {'account_id': 71, 'gateway_account_id': 710, 'generation': 3},
                env_fail['environment_id']: {'account_id': 72, 'gateway_account_id': 720, 'generation': 3},
            },
            'tui_install_targets': {
                '71': {'account_id': 710, 'environment_id': env_ok['environment_id'], 'generation': 4, 'release_id': 'new-account'},
            },
            'fences': {
                '71': {'operation_id': job_id, 'node_key': self.row['node_key'], 'account_id': 71,
                       'environment_id': env_ok['environment_id'], 'assignment_revision': 2, 'generation': 3},
                '72': {'operation_id': job_id, 'node_key': self.row['node_key'], 'account_id': 72,
                       'environment_id': env_fail['environment_id'], 'assignment_revision': 2, 'generation': 3},
            },
            'accounts': [{'account': acc_ok, 'environment': env_ok}, {'account': acc_fail, 'environment': env_fail}],
            'restored_accounts': ['71'],
            'leases': {},
            'account_failures': {'claude:72': {'account_id': 72, 'kind': 'claude', 'code': 'cli_timeout', 'reason': '超时'}},
        }
        atomic_json(journal, job)
        self.service.store.save_preparation(self.row['id'], 1, {
            'state': 'failed', 'phase': 'restoring_partial', 'current_release': 'new', 'target_release': 'new',
        })
        gate_dir = self.fixture.root / 'gate-p14'
        private_directory(gate_dir)
        atomic_json(gate_dir / 'admission.json', {
            'schema_version': 1, 'deployment': 'synthetic', 'operation_id': None,
            'epoch': str(uuid.uuid4()), 'phase': 'idle', 'target_release': None,
            'revision': str(uuid.uuid4()), 'created_at': '2026-12-22T00:00:00Z',
        })
        (gate_dir / 'admission.json').chmod(0o600)
        runtime_stub = SimpleNamespace(
            deployment='synthetic', release_id='new', account_release_id='new-account', data=self.fixture.root,
        )
        with patch.dict('os.environ', {'V3_UPDATE_GATE_DIR': str(gate_dir), 'V3_DEPLOYMENT_ID': 'synthetic',
                                       'V3_RELEASE': 'new', 'V3_ACCOUNT_RELEASE': 'new-account'}):
            preds_ok = self.service.tui_transport_predecessors(
                acc_ok, runtime_stub,
                {'account_id': 710, 'environment_id': env_ok['environment_id'], 'generation': 4, 'release_id': 'new-account'},
            )
            preds_fail = self.service.tui_transport_predecessors(
                acc_fail, runtime_stub,
                {'account_id': 720, 'environment_id': env_fail['environment_id'], 'generation': 4, 'release_id': 'new-account'},
            )
        self.assertEqual(len(preds_ok), 1)
        self.assertEqual(preds_ok[0]['generation'], 3)
        self.assertEqual(preds_ok[0]['release_id'], 'old-account')
        self.assertTrue(preds_ok[0].get('system_install'))
        self.assertEqual(preds_fail, [])



