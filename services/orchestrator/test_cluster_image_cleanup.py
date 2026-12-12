"""用真实节点维护文件验证镜像回收、引用保护和重试。"""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from docker.errors import APIError, NotFound
from httpx import MockTransport, Response

import cluster_image_cleanup
from cluster_deployment import node_container_name
from cluster_image_cleanup import cleanup_node_candidates
from cluster_synchronization import NodeSynchronization
from runtime_files import atomic_json, atomic_text
from runtime_names import image_reference
from system_update_image_records import IMAGE_CACHE_DIRECTORY, IMAGE_WRITE_GRACE_SECONDS, image_retention_lock


class NodeImageCleanupTests(unittest.TestCase):
    """验证已就绪远程节点的后台回收，以及换版记录代表的安全边界。"""

    def setUp(self) -> None:
        """建立节点和六批发布镜像，模拟旧版留存回执。"""
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        private = Path(storage.name)
        self.directory = private / 'maintenance'
        self.node_key = 'a' * 32
        self.labels = {'vibebench.product': 'v3', 'vibebench.deployment': 'synthetic',
                       'vibebench.cluster-node': self.node_key, 'vibebench.role': 'node-control'}
        self.images = {}
        self.names = {}
        for number in range(1, 7):
            for role in ('control', 'account'):
                release = f'ci-{number}-1'
                ref = image_reference(role, release, namespace='ghcr.io/silentflower')
                image_id = 'sha256:' + hashlib.sha256(ref.encode()).hexdigest()
                attrs = {'Id': image_id, 'Config': {'Labels': {'vibebench.product': 'v3',
                    'vibebench.release': release, 'vibebench.role': role}}, 'RepoTags': [ref], 'RepoDigests': []}
                self.images[image_id] = self.names[ref] = SimpleNamespace(id=image_id, attrs=attrs)
        self.preparation = {'state': 'prepared', 'phase': 'ready', 'release': 'ci-6-1',
            'account_release': 'ci-6-1', 'account_reference': self.reference('account', 6),
            'account_image_id': self.names[self.reference('account', 6)].id, 'container_id': 'running-control'}
        self.row = {'id': 2, 'kind': 'ssh', 'node_key': self.node_key, 'revision': 1,
            'config_json': '{"data_root":"/srv/synthetic"}', 'preparation_json': json.dumps(self.preparation)}
        self.store = Mock()
        self.store.get.return_value = self.row
        self.store.list.return_value = [{**self.row, 'preparation': self.preparation, 'account_count': 0}]
        self.control = SimpleNamespace(id='running-control', status='running',
            attrs=self.control_record(6, 6, 'running-control'))
        self.node = Mock(private=private)
        self.node.docker_socket.return_value = private / 'docker.sock'
        self.node.agent_health.return_value = {'protocol': 1, 'node_key': self.node_key, 'deployment': 'synthetic',
                                             'release': 'ci-6-1', 'state': 'ready'}
        self.node.observe.return_value = {'disk_available_bytes': 4096}
        self.remote = Mock()
        self.remote.api._version = '1.45'
        self.remote.images.get.side_effect = self.inspect_image
        self.remote.api.images.side_effect = lambda **kwargs: list(self.images)
        self.remote.api.remove_image.side_effect = self.delete_reference
        self.remote.containers.get.return_value = self.control
        self.remote.api.networks.return_value = []
        self.containers = [self.control]
        self.remote.api.containers.side_effect = self._container_summaries
        self.remote.api.inspect_container.side_effect = self._inspect_control
        self.remote.containers.list.side_effect = NotFound('cannot inspect all containers')
        self.http_handler = self._docker_http
        self.enterContext(patch('cluster_image_cleanup.AsyncHTTPTransport',
            side_effect=lambda **_: MockTransport(self.http_handler)))
        self.service = SimpleNamespace(data=private, lock=threading.Lock(), operation_locks={}, store=self.store,
            connection=Mock(return_value=self.node), docker=Mock(return_value=self.remote), closing=False)
        runtime = SimpleNamespace(release_id='ci-6-1', deployment='synthetic')
        self.sync = NodeSynchronization(self.service, runtime, Mock(), Mock())
        self.addCleanup(self.sync.close)
        self.gate = {'phase': 'idle'}
        gate = patch('cluster_synchronization.UPDATE_GATE.state', side_effect=lambda: self.gate)
        gate.start()
        self.addCleanup(gate.stop)
        for number, account in ((1, 1), (2, 2), (3, 4), (4, 4), (5, 4)):
            self.save_job(number, account, legacy=number == 4)

    def _container_summaries(self, *, all):
        self.assertTrue(all)
        rows = []
        for index, container in enumerate(self.containers):
            attrs = container.attrs
            config = attrs.get('Config') or {}
            rows.append({'Id': attrs.get('Id', f'fixture-{index}'),
                'Image': config.get('Image', attrs['Image']), 'ImageID': attrs['Image'],
                'Labels': config.get('Labels')})
        return rows

    def _inspect_control(self, identifier):
        for index, container in enumerate(self.containers):
            if container.attrs.get('Id', f'fixture-{index}') == identifier:
                return {**container.attrs, 'Id': identifier}
        raise NotFound('synthetic')

    def _docker_http(self, request):
        path = request.url.path.removeprefix('/v1.45')
        if path == '/containers/json':
            ancestor, = json.loads(request.url.params['filters'])['ancestor']
            self.assertEqual('1', request.url.params['all'])
            return Response(200, json=[item.attrs for item in self.containers if item.attrs['Image'] == ancestor])
        self.assertTrue(path.startswith('/images/'), path)
        reference = path.removeprefix('/images/')
        if request.method == 'DELETE':
            self.assertEqual({'force': 'false', 'noprune': 'true'}, dict(request.url.params))
            self.remote.api.remove_image(reference, force=False, noprune=True)
            return Response(200, json=[])
        try:
            return Response(200, json=self.inspect_image(reference.removesuffix('/json')).attrs)
        except NotFound:
            return Response(404, json={'message': '合成镜像不存在'})

    def reference(self, role: str, number: int) -> str:
        """返回合成发布标签。:param role: 角色。:param number: 批号。:return: 标签。"""
        return image_reference(role, f'ci-{number}-1', namespace='ghcr.io/silentflower')

    def control_record(self, number: int, account: int, container_id: str) -> dict:
        """保存同一控制容器的实际镜像和账号组合。"""
        ref = self.reference('control', number)
        return {'Id': container_id, 'Image': self.names[ref].id, 'Config': {'Image': ref,
            'Labels': {**self.labels, 'vibebench.release': f'ci-{number}-1'},
            'Env': [f'V3_ACCOUNT_IMAGE={self.reference("account", account)}', f'V3_ACCOUNT_RELEASE=ci-{account}-1']}}

    def save_job(self, number: int, account: int, *, legacy: bool = False) -> None:
        """写入原维护检查点和冻结控制收据。"""
        job_id = f'{number:032x}'
        original = self.control_record(number, account, f'old-control-{number}')
        atomic_json(self.directory / (job_id + '-container.json'), original)
        ref = self.reference('account', account)
        prior = {} if legacy else {'account_reference': ref, 'account_release': f'ci-{account}-1',
                                   'account_image_id': self.names[ref].id}
        path = self.directory / ('current.json' if number == 5 else job_id + '.json')
        atomic_json(path, {'phase': 'completed', 'node_key': self.node_key, 'node_id': 2, 'job_id': job_id,
            'config_sha256': hashlib.sha256(self.row['config_json'].encode()).hexdigest(),
            'target_release': f'ci-{number+1}-1', 'old_release': f'ci-{number}-1',
            'old_container': original['Id'], 'old_image': original['Image'], 'preparation_before': prior})
        os.utime(path, (number, number))

    def inspect_image(self, value: str):
        """返回合成 Docker 镜像。:param value: 引用或 ID。:return: 镜像。"""
        image = self.names.get(value) or self.images.get(value)
        if image is None:
            raise NotFound('synthetic')
        return image

    def delete_reference(self, ref: str, *, force: bool, noprune: bool) -> None:
        """删除精确引用并模拟所有引用消失后回收内容。"""
        self.assertFalse(force)
        self.assertTrue(noprune)
        image = self.names.pop(ref)
        for key in ('RepoTags', 'RepoDigests'):
            if ref in image.attrs[key]:
                image.attrs[key].remove(ref)
        if not image.attrs['RepoTags'] and not image.attrs['RepoDigests']:
            del self.images[image.id]

    def receipt(self) -> dict:
        """返回持久回收结果。:return: 原节点审计记录。"""
        return json.loads((self.directory / 'image-cleanup.json').read_text())

    def test_cleanup_old_releases_after_health_check(self) -> None:
        """保护最近两套组合、停止容器、其它控制端配置以及附加别名。"""
        ref, alias_ref = self.reference('control', 2), 'other/image:kept'
        self.names[alias_ref] = self.names[ref]
        self.names[ref].attrs['RepoTags'].append(alias_ref)
        stopped = self.reference('account', 2)
        self.containers.append(SimpleNamespace(status='exited', attrs={'Image': self.names[stopped].id,
            'Config': {'Image': stopped, 'Env': None, 'Labels': {'vibebench.deployment': 'another'}}}))
        protected_account = self.reference('account', 1)
        self.containers.append(SimpleNamespace(attrs={'Image': 'other-image', 'Config': {
            'Image': 'other-control', 'Labels': {'vibebench.product': 'v3', 'vibebench.deployment': 'synthetic',
                'vibebench.role': 'node-control'},
            'Env': ['V3_ACCOUNT_IMAGE=' + protected_account]}}))
        original = self.reference('control', 1)
        digest = original.rsplit(':', 1)[0] + '@sha256:' + 'b' * 64
        self.names[digest] = self.names[original]
        self.names[original].attrs['RepoDigests'] = [digest]

        self.sync._cleanup_ready_nodes()
        result = self.receipt()
        self.assertEqual('completed', result['state'])
        self.assertEqual('removed', result['outcomes'][original])
        self.assertEqual('removed', result['outcomes'][self.reference('control', 3)])
        self.assertEqual('identity_or_alias_changed', result['outcomes'][ref])
        self.assertEqual('referenced', result['outcomes'][stopped])
        self.assertEqual('referenced', result['outcomes'][protected_account])
        self.assertNotIn(digest, self.names)
        for role, number in (('control', 6), ('control', 5), ('control', 4), ('account', 6), ('account', 4)):
            self.assertIn(self.reference(role, number), self.names)
        self.node.agent_health.assert_called_once_with(node_container_name('synthetic', self.node_key))
        self.store.save_preparation.assert_not_called()
        self.remote.api.remove_image.reset_mock()
        self.sync._cleanup_ready_nodes()
        self.remote.api.remove_image.assert_not_called()

    def test_partial_cleanup_retries_without_reopening_node_installation(self) -> None:
        """删除中断时保存已完成项，恢复后只处理仍存在的旧引用。"""
        original_delete = self.delete_reference
        fail = self.reference('control', 2)

        def remove(ref: str, **options):
            if ref == fail:
                raise APIError('synthetic')
            original_delete(ref, **options)

        self.remote.api.remove_image.side_effect = remove
        self.sync._cleanup_ready_nodes()
        removed = self.reference('control', 3)
        self.assertEqual('pending', self.receipt()['state'])
        self.assertEqual('removed', self.receipt()['outcomes'][removed])
        self.store.save_preparation.assert_not_called()
        self.remote.api.remove_image.side_effect = original_delete
        self.remote.api.remove_image.reset_mock()
        self.sync._cleanup_ready_nodes()
        self.assertEqual('completed', self.receipt()['state'])
        self.assertEqual('removed', self.receipt()['outcomes'][fail])
        self.assertNotIn(removed, [call.args[0] for call in self.remote.api.remove_image.call_args_list])

    def test_cleanup_waits_for_platform_and_the_original_node_lock(self) -> None:
        """平台维护及原节点占用期间继续保护镜像。"""
        self.gate['phase'] = 'blocked'
        self.sync._cleanup_ready_nodes()
        self.service.docker.assert_not_called()
        self.gate['phase'] = 'idle'
        lock = self.service.operation_locks[2] = threading.Lock()
        with lock:
            self.sync._cleanup_ready_nodes()
        self.service.docker.assert_not_called()

    def test_replaced_historical_tag_is_not_deleted(self) -> None:
        """旧标签已被重绑时保留两份制品，防止删除非原版本。"""
        old = self.reference('control', 2)
        replacement = self.names[self.reference('control', 1)]
        self.names[old] = replacement
        self.sync._cleanup_ready_nodes()
        self.assertEqual('identity_or_alias_changed', self.receipt()['outcomes'][old])
        self.assertIs(self.names[old], replacement)

    def test_missing_part_of_history_keeps_two_available_rollback_pairs(self) -> None:
        """最近历史共享的账号镜像已被清走时，保留更早的完整组合。"""
        self.delete_reference(self.reference('account', 4), force=False, noprune=True)
        self.sync._cleanup_ready_nodes()
        self.assertEqual('completed', self.receipt()['state'])
        self.remote.api.remove_image.assert_not_called()
        for number in (1, 2, 3, 4, 5, 6):
            self.assertIn(self.reference('control', number), self.names)

    def test_platform_change_during_reference_scan_retries_without_deleting(self) -> None:
        """平台在扫描期间关闭准入时，先退出本轮，待新门禁空闲再重试。"""
        def scan(**options):
            self.gate['phase'] = 'blocked'
            return self._container_summaries(**options)

        self.remote.api.containers.side_effect = scan
        self.sync._cleanup_ready_nodes()
        self.remote.api.remove_image.assert_not_called()
        self.assertEqual('pending', self.receipt()['state'])
        self.assertEqual('prepared', self.preparation['state'])

    def test_unconfirmed_switch_does_not_start_cleanup(self) -> None:
        """切换、回退中的原节点日志尚无已完成回执，继续保留所有镜像。"""
        journal = self.directory / 'current.json'
        job = json.loads(journal.read_text())
        job['phase'] = 'restoring'
        atomic_json(journal, job)
        self.sync._cleanup_ready_nodes()
        self.service.docker.assert_not_called()

    def _prefetch_candidate(self, *, pending=False, oci=False):
        (self.directory / 'current.json').unlink()
        self.control.attrs['Mounts'] = [{'Destination': '/data', 'Source': '/srv/synthetic', 'RW': True}]
        self.node.execution_environment.return_value = {'phase': 'idle', 'deployment': 'synthetic'}
        reference = self.reference('account', 1)
        image = self.names[reference]
        image.attrs.update(Os='linux', Architecture='amd64')
        image.attrs['Config']['Labels']['vibebench.parent-revision'] = 'a' * 40
        candidate = {'role': 'account', 'reference': reference, 'release': 'ci-1-1', 'revision': 'a' * 40,
            'image_id': None if pending else image.id, 'config_digest': 'sha256:' + 'c' * 64 if oci else image.id,
            'registry_digest': 'sha256:' + 'b' * 64, 'operation_id': str(uuid.uuid4()), 'write_pending': pending}
        return candidate, image

    def _prefetch_cleanup(self, candidate, *, protected=(), cooldowns=None, host_scope=None):
        cleanup_node_candidates(self.service, self.row, 'synthetic', 'ci-6-1', host_scope=host_scope,
            view={'candidates': [candidate], 'protected': protected}, cooldowns=cooldowns)

    def test_abandoned_prefetch_without_successful_switch_is_reclaimed(self):
        """旧组件继续运行时，清理已放弃的预取并保留其它容器引用。@return 无。"""
        candidate, _ = self._prefetch_candidate()
        reference = candidate['reference']
        self.containers.append(SimpleNamespace(attrs={'Image': 'unrelated', 'Config': {
            'Image': 'example/gost:test', 'Labels': {'vibebench.deployment': 'third-party'}}}))
        self.containers.append(SimpleNamespace(attrs={'Image': 'foreign', 'Config': {
            'Labels': {'vibebench.product': 'v3', 'vibebench.deployment': 'another'}}}))
        self._prefetch_cleanup(candidate)
        self.remote.api.remove_image.assert_not_called()
        self.containers.pop()
        self._prefetch_cleanup(candidate, protected=[candidate])
        self.remote.api.remove_image.assert_not_called()
        self._prefetch_cleanup(candidate)
        self.remote.api.remove_image.assert_called_once_with(reference, force=False, noprune=True)
        self.assertNotIn(reference, self.names)
        self.assertIn(self.reference('control', 6), self.names)

    def test_interrupted_prefetch_is_rechecked_when_docker_publishes_late(self):
        """无完成回执且镜像暂缺时，巡检仍继续认领原预取来源。@return 无。"""
        candidate, image = self._prefetch_candidate(pending=True)
        reference = candidate['reference']
        self.names.pop(reference)
        now = 1000
        clock = SimpleNamespace(time=lambda: now, monotonic=lambda: now)
        cooldowns = {}
        with patch('cluster_image_cleanup.time', clock):
            self._prefetch_cleanup(candidate, cooldowns=cooldowns)
            self.remote.api.remove_image.assert_not_called()
            self.names[reference] = image
            now += 15
            self._prefetch_cleanup(candidate, cooldowns=cooldowns)
            self.service.docker.assert_called_once()
            now += 105
            self._prefetch_cleanup(candidate, cooldowns=cooldowns)
        self.remote.api.remove_image.assert_called_once_with(reference, force=False, noprune=True)

    def test_finished_candidate_outcomes_skip_all_remote_queries(self):
        """原回执已表示收口时，镜像巡检只读本地记录。@return 无。"""
        candidate, _ = self._prefetch_candidate()
        other = {**candidate, 'operation_id': str(uuid.uuid4())}
        outcomes = {candidate['operation_id'] + ':account': 'removed', other['operation_id'] + ':account': 'absent'}
        atomic_json(self.directory / 'image-candidate-cleanup.json', {'config_sha256': hashlib.sha256(self.row['config_json'].encode()).hexdigest(),
            'outcomes': outcomes})
        cleanup_node_candidates(self.service, self.row, 'synthetic', 'ci-6-1', host_scope=None,
            view={'candidates': [candidate, other], 'protected': []})
        self.service.docker.assert_not_called()
        self.node.agent_health.assert_not_called()
        self.node.docker_socket.assert_not_called()

    def test_dead_and_short_lived_third_party_containers_do_not_block_candidates(self):
        """第三方摘要无需 inspect，容器消失时也能继续回收。@return 无。"""
        candidate, _ = self._prefetch_candidate()
        base = self._container_summaries(all=True)
        dead = {'Id': 'dead', 'State': 'dead', 'Names': [], 'Image': 'rabbitmq:3.13-alpine',
            'ImageID': 'sha256:' + 'd' * 64, 'Labels': {'vibebench.deployment': 'foreign'}}
        gone = {'Id': 'gone', 'State': 'running', 'Image': 'example/short:test',
            'ImageID': 'sha256:' + 'e' * 64, 'Labels': {}}
        self.remote.api.containers.side_effect = [[*base, dead, gone], [*base, dead]]
        self._prefetch_cleanup(candidate)
        self.remote.api.remove_image.assert_called_once_with(candidate['reference'], force=False, noprune=True)
        self.assertEqual(2, self.remote.api.containers.call_count)
        self.assertEqual([('running-control',), ('running-control',)],
            [call.args for call in self.remote.api.inspect_container.call_args_list])
        self.remote.containers.list.assert_not_called()

    def test_dead_container_retains_candidate_by_any_summary_identity(self):
        """摘要的标签、实际 OCI ID 和清单摘要在导出镜像前保护候选。@return 无。"""
        candidate, image = self._prefetch_candidate(pending=True, oci=True)
        base = self._container_summaries(all=True)
        for identity in ({'Image': candidate['reference']}, {'ImageID': image.id},
                {'ImageManifestDescriptor': {'digest': candidate['registry_digest']}}):
            dead = {'Id': 'dead', 'State': 'dead', 'Names': [], 'Image': 'example/renamed:old',
                'ImageID': 'sha256:' + 'd' * 64, 'Labels': {}, **identity}
            self.remote.api.containers.side_effect = None
            self.remote.api.containers.return_value = [*base, dead]
            with self.subTest(identity=identity), patch('cluster_image_cleanup.image_config_digest') as stream:
                self._prefetch_cleanup(candidate)
                stream.assert_not_called()
                receipt = json.loads((self.directory / 'image-candidate-cleanup.json').read_text())
                self.assertEqual('referenced', receipt['outcomes'][candidate['operation_id'] + ':account'])
        self.remote.api.remove_image.assert_not_called()
        self.assertEqual([('running-control',)] * 3,
            [call.args for call in self.remote.api.inspect_container.call_args_list])

    def test_historical_cleanup_preserves_a_dead_reference_and_reclaims_other_images(self):
        """成功换版后的历史回收同样依赖原子摘要。@return 无。"""
        protected = self.reference('control', 1)
        dead = {'Id': 'dead', 'State': 'dead', 'Names': [], 'Image': 'example/renamed:old',
            'ImageID': self.names[protected].id, 'Labels': {}}
        self.remote.api.containers.side_effect = None
        self.remote.api.containers.return_value = [*self._container_summaries(all=True), dead]
        self.sync._cleanup_ready_nodes()
        outcomes = self.receipt()['outcomes']
        self.assertEqual('referenced', outcomes[protected])
        self.assertEqual('removed', outcomes[self.reference('control', 2)])
        self.assertIn(protected, self.names)
        self.remote.containers.list.assert_not_called()

    def test_vanished_managed_control_is_skipped_after_refreshing_summary(self):
        """404 后确认已消失的受管端不会阻塞候选回收。@return 无。"""
        candidate, _ = self._prefetch_candidate()
        base = self._container_summaries(all=True)
        gone = {'Id': 'transient-gateway', 'State': 'running', 'Image': 'example/short:test',
            'Labels': {'vibebench.product': 'v3', 'vibebench.role': 'gateway', 'vibebench.deployment': 'synthetic'}}
        self.remote.api.containers.side_effect = [[*base, gone], base, base]
        self._prefetch_cleanup(candidate)
        self.remote.api.remove_image.assert_called_once_with(candidate['reference'], force=False, noprune=True)
        self.assertEqual(3, self.remote.api.containers.call_count)
        self.assertEqual([('running-control',), ('transient-gateway',), ('running-control',)],
            [call.args for call in self.remote.api.inspect_container.call_args_list])

    def test_unreadable_managed_control_defers_remote_cleanup(self):
        """摘要仍可见或 inspect 返回非 404 错误时，保留候选并设置冷却。@return 无。"""
        candidate, image = self._prefetch_candidate()
        dead = {'Id': 'dead-gateway', 'State': 'dead', 'Names': [], 'Image': 'example/short:test',
            'Labels': {'vibebench.product': 'v3', 'vibebench.role': 'gateway', 'vibebench.deployment': 'synthetic'}}
        self.remote.api.containers.side_effect = None
        self.remote.api.containers.return_value = [*self._container_summaries(all=True), dead]
        for error in (NotFound('synthetic missing'), APIError('synthetic failure')):
            with self.subTest(error=error):
                self.remote.api.containers.reset_mock()
                self.remote.api.inspect_container.side_effect = [self.control.attrs, error]
                cooldowns = {}
                self._prefetch_cleanup(candidate, cooldowns=cooldowns)
                self.assertIn(candidate['operation_id'] + ':account', cooldowns)
                self.assertEqual(2 if isinstance(error, NotFound) else 1, self.remote.api.containers.call_count)
        self.remote.api.remove_image.assert_not_called()
        self.assertIn(image.id, self.images)

    def test_actual_oci_id_referenced_by_stopped_container_skips_export_and_cools(self):
        """只凭实际 OCI ID 也能识别停止容器，节点修订改变后重新检查。@return 无。"""
        candidate, image = self._prefetch_candidate(pending=True, oci=True)
        identifier = candidate['operation_id']
        receipt = self.directory / 'image-acquisitions' / identifier / 'account.json'
        entry = {key: value for key, value in candidate.items() if key not in ('operation_id', 'write_pending')}
        atomic_json(receipt, {'operation_id': identifier, 'node_id': self.row['id'], 'node_key': self.node_key,
            'config_sha256': hashlib.sha256(self.row['config_json'].encode()).hexdigest(), 'existed': False, 'image': entry})
        self.containers.append(SimpleNamespace(status='exited', attrs={'Image': image.id, 'Config': {'Image': 'other:retained'}}))
        with patch('cluster_image_cleanup.image_config_digest', return_value=candidate['config_digest']) as stream:
            self.sync._cleanup_ready_nodes()
            result = json.loads((self.directory / 'image-candidate-cleanup.json').read_text())
            self.assertEqual('referenced', result['outcomes'][identifier + ':account'])
            stream.assert_not_called()
            self.containers.pop()
            self.sync._cleanup_ready_nodes()
            self.service.docker.assert_called_once()
            stream.assert_not_called()
            self.row['revision'] += 1
            self.store.list.return_value[0]['revision'] = self.row['revision']
            self.sync._cleanup_ready_nodes()
            stream.assert_called_once()
        self.remote.api.remove_image.assert_called_once_with(candidate['reference'], force=False, noprune=True)

    def test_pending_prefetch_absence_converges_after_the_grace_period(self):
        """长期没有实际镜像时，宽限到期后复核并永久跳过。@return 无。"""
        candidate, _ = self._prefetch_candidate(pending=True)
        self.names.pop(candidate['reference'])
        now = 1000
        clock = SimpleNamespace(time=lambda: now, monotonic=lambda: now)
        key = candidate['operation_id'] + ':account'
        receipt = self.directory / 'image-candidate-cleanup.json'
        cooldowns = {}
        with patch('cluster_image_cleanup.time', clock):
            self._prefetch_cleanup(candidate, cooldowns=cooldowns)
            first = json.loads(receipt.read_text())
            self.assertEqual({key: now}, first['absent_since'])
            self.assertEqual({}, first['outcomes'])
            now += IMAGE_WRITE_GRACE_SECONDS - 1
            self._prefetch_cleanup(candidate, cooldowns=cooldowns)
            self.assertEqual({}, json.loads(receipt.read_text())['outcomes'])
            now += 1
            self._prefetch_cleanup(candidate, cooldowns=cooldowns)
            self.assertEqual({key: 'absent'}, json.loads(receipt.read_text())['outcomes'])
            self._prefetch_cleanup(candidate, cooldowns=cooldowns)
        self.assertEqual(3, self.service.docker.call_count)
        self.remote.api.remove_image.assert_not_called()

    def test_remote_prechecks_precede_the_shared_lock_and_timeout_releases_it(self):
        """平台门禁与部署核对在锁外，卡住的删除按总预算释放锁并唤醒写者。@return 无。"""
        candidate, _ = self._prefetch_candidate()
        bench = self.service.data
        config_sha = hashlib.sha256(self.row['config_json'].encode()).hexdigest()
        scope = {**self.row, 'config_sha256': config_sha}
        updates = bench / 'update-socket'
        atomic_text(updates / 'token', 'a' * 64)
        with image_retention_lock(bench, exclusive=True, create=True):
            pass
        lock_path = bench / IMAGE_CACHE_DIRECTORY / 'retention.lock'

        def shared_held():
            with lock_path.open('rb') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
            return False

        def check_gate(*args):
            self.assertEqual('platform-gate', args[2])
            self.assertFalse(shared_held())
            return {'phase': 'idle', 'deployment': 'synthetic'}

        def check_row(node_id, *, wait_for_writer=True):
            self.assertEqual(self.row['id'], node_id)
            self.assertEqual(not shared_held(), wait_for_writer)
            return self.row

        foreign = cluster_image_cleanup._foreign_deployment
        def check_foreign(*args):
            self.assertFalse(shared_held())
            return foreign(*args)

        acquired, removing = threading.Event(), threading.Event()

        def writer():
            with image_retention_lock(bench, exclusive=True):
                acquired.set()

        worker = threading.Thread(target=writer, daemon=True)
        async def respond(request):
            self.assertTrue(shared_held())
            if request.url.host == 'updater':
                self.assertTrue(json.loads(request.content)['protection_only'])
                return Response(200, json={'protocol': 1, 'deployment': 'synthetic', 'node_key': self.node_key,
                    'revision': candidate['operation_id'], 'protected': [], 'candidates': [], 'next': None})
            if request.method == 'DELETE':
                removing.set()
                worker.start()
                await asyncio.sleep(10)
            return self._docker_http(request)

        self.http_handler = respond
        self.node.execution_environment.side_effect = check_gate
        self.store.get.side_effect = check_row
        with patch.dict(os.environ, {'V3_UPDATE_SOCKET_DIR': str(updates)}), \
                patch('cluster_image_cleanup._foreign_deployment', side_effect=check_foreign) as foreign_check, \
                patch('cluster_image_cleanup._DELETE_BUDGET_SECONDS', 0.25):
            start = time.monotonic()
            self._prefetch_cleanup(candidate, host_scope=scope)
            elapsed = time.monotonic() - start
        self.assertTrue(removing.is_set())
        self.assertLess(elapsed, 2)
        self.assertTrue(acquired.wait(1))
        worker.join(1)
        self.assertFalse(shared_held())
        self.node.execution_environment.assert_called_once()
        self.assertGreaterEqual(foreign_check.call_count, 2)
        self.remote.api.remove_image.assert_not_called()

    def test_final_docker_query_protects_a_new_container_reference(self):
        """初次盘点之后新增的引用仍会阻止非强制删除。@return 无。"""
        candidate, _ = self._prefetch_candidate()

        def respond(request):
            if request.url.path.endswith('/containers/json'):
                return Response(200, json=[{'Id': 'new-stopped'}])
            return self._docker_http(request)

        self.http_handler = respond
        self._prefetch_cleanup(candidate)
        receipt = json.loads((self.directory / 'image-candidate-cleanup.json').read_text())
        self.assertEqual('referenced', receipt['outcomes'][candidate['operation_id'] + ':account'])
        self.remote.api.remove_image.assert_not_called()

    def test_peer_node_rollback_source_protects_only_its_images_on_the_shared_daemon(self):
        """同部署同 daemon 的另一个真实节点保留其换批来源，其它原候选继续回收。@return 无。"""
        peer = 'b' * 32
        archive = self.service.data / 'cluster-private' / peer / 'maintenance'
        original = self.control_record(1, 1, 'old-peer')
        original['Config']['Labels']['vibebench.cluster-node'] = peer
        atomic_json(archive / 'current.json', {'node_key': peer, 'job_id': peer,
            'old_image': original['Image'], 'old_container': original['Id']})
        atomic_json(archive / (peer + '-container.json'), original)
        current = self.control_record(6, 6, 'new-peer')
        current['Config']['Labels']['vibebench.cluster-node'] = peer
        self.containers.append(SimpleNamespace(attrs=current))
        self.sync._cleanup_ready_nodes()
        self.assertEqual('protected', self.receipt()['outcomes'][self.reference('control', 1)])
        self.assertEqual('protected', self.receipt()['outcomes'][self.reference('account', 1)])
        self.assertEqual('removed', self.receipt()['outcomes'][self.reference('control', 2)])

    def test_containerd_pinned_repotag_removed_and_conflicting_digest_retained(self):
        """containerd 在 RepoTags 中携带自身同摘要引用时可正常逐项清理，冲突摘要继续保护。@return 无。"""
        original = self.reference('control', 1)
        digest = original.rsplit(':', 1)[0] + '@sha256:' + 'd' * 64
        self.names[digest] = self.names[original]
        self.names[original].attrs['RepoTags'] = [original, digest]
        self.names[original].attrs['RepoDigests'] = [digest]

        conflicted = self.reference('control', 2)
        digest_a = conflicted.rsplit(':', 1)[0] + '@sha256:' + 'a' * 64
        digest_b = conflicted.rsplit(':', 1)[0] + '@sha256:' + 'e' * 64
        self.names[conflicted].attrs['RepoTags'] = [conflicted, digest_a]
        self.names[conflicted].attrs['RepoDigests'] = [digest_b]

        self.sync._cleanup_ready_nodes()
        outcomes = self.receipt()['outcomes']
        self.assertEqual('removed', outcomes[original])
        self.assertNotIn(original, self.names)
        self.assertNotIn(digest, self.names)
        self.assertEqual('identity_or_alias_changed', outcomes[conflicted])
        self.assertIn(conflicted, self.names)

    def test_containerd_pinned_repotag_candidate_is_reclaimed_without_duplicate_delete(self):
        """候选路径（经 image_aliases 核验）兼容 containerd 同摘要 RepoTags 并去重逐项删除。@return 无。"""
        candidate, image = self._prefetch_candidate()
        cand_ref = candidate['reference']
        cand_digest = cand_ref.rsplit(':', 1)[0] + '@' + candidate['registry_digest']
        self.names[cand_digest] = image
        image.attrs['RepoTags'] = [cand_ref, cand_digest]
        image.attrs['RepoDigests'] = [cand_digest]
        self._prefetch_cleanup(candidate)
        removed_refs = [call.args[0] for call in self.remote.api.remove_image.call_args_list]
        self.assertEqual([cand_ref, cand_digest], removed_refs)
        self.assertNotIn(cand_ref, self.names)
        self.assertNotIn(cand_digest, self.names)
