"""节点镜像流式交付与同名制品冲突的离线合同验证。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

from docker.auth import encode_header
from docker.errors import NotFound
from docker.models.images import Image
from requests.exceptions import RequestException

from cluster_deployment import NodeDeployment, NodeImagePreparationError, image_config_digest, track_node_image_writes
from cluster_nodes import NodeConfiguration
from runtime_files import atomic_json
from runtime_names import image_reference
from system_update_image_records import image_record
import test_cluster_nodes as node_fixture


class ClusterDeploymentTests(unittest.TestCase):
    """核对原始镜像配置身份，避免信任可变标签和导入进度。"""

    def archive(self, reference: str, *, ambiguous: bool = False):
        """构建含大层和小配置的分块tar来源。:param reference: 标签。:param ambiguous: 是否包含两个候选。:return: SDK替身及预期摘要。"""
        configuration = json.dumps({'architecture': 'amd64', 'rootfs': {'type': 'layers',
            'diff_ids': ['sha256:' + 'a' * 64]}, 'config': {'Env': ['ROLE=synthetic']}}).encode()
        digest = hashlib.sha256(configuration).hexdigest()
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode='w') as archive:
            manifests = [{'Config': 'blobs/sha256/' + digest, 'RepoTags': [reference], 'Layers': ['layer.tar']}]
            if ambiguous:
                manifests.append(manifests[0])
            for name, data in [('layer.tar', b'x' * (5 * 1024 * 1024)),
                    ('blobs/sha256/' + digest, configuration), ('manifest.json', json.dumps(manifests).encode())]:
                member = tarfile.TarInfo(name)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
        raw = buffer.getvalue()
        closed = []

        def chunks():
            try:
                for offset in range(0, len(raw), 1703):
                    yield raw[offset:offset + 1703]
            finally:
                closed.append(True)

        client = Mock()
        client.api.api_version = '1.44'
        client.api.get_image.side_effect = lambda value: chunks()
        return client, 'sha256:' + digest, closed

    def image(self, identifier: str) -> Image:
        """创建完整的合成检查记录。:param identifier: Docker观察ID。:return: 含实际平台与配置的镜像。"""
        return Image(attrs={'Id': identifier, 'Os': 'linux', 'Architecture': 'amd64',
            'RootFS': {'Type': 'layers', 'Layers': ['layer']}, 'Config': {'Labels': {
                'vibebench.product': 'v3', 'vibebench.role': 'control', 'vibebench.release': 'synthetic'}}})

    def registry_image(self, available: bool) -> tuple[Image, str, str]:
        """构造实际 OCI 摘要与可导出状态。:param available: 当前内容是否完整。:return: 镜像、批次标签与固定仓库摘要。"""
        reference = 'registry.example.test/flower2api-control:synthetic'
        digest = 'sha256:' + 'a' * 64
        pinned = 'registry.example.test/flower2api-control@' + digest
        image = self.image(digest)
        image.attrs.update(Descriptor={'digest': digest}, RepoDigests=[pinned],
            Manifests=[{'Kind': 'image', 'Available': available,
                        'ImageData': {'Platform': {'os': 'linux', 'architecture': 'amd64'}}}])
        return image, reference, pinned

    def test_complete_node_image_is_reused_even_when_central_cannot_export(self) -> None:
        """已有同源镜像时，中央无需下载或导出。:return: 无。"""
        original, reference, _ = self.registry_image(False)
        ready, _, _ = self.registry_image(True)
        local, remote = Mock(), Mock()
        for client, image in ((local, original), (remote, ready)):
            client.api.api_version = '1.44'
            client.images.get.return_value = image
        deployment = NodeDeployment(SimpleNamespace(local_client=local), 'synthetic', 'synthetic', reference, 'account')
        self.assertIs(ready, deployment._ensure_image(remote, reference, 'control', 'synthetic'))
        local.api._post.assert_not_called()
        local.api.get_image.assert_not_called()
        remote.api._post.assert_not_called()

    def test_pull_first_uses_node_registry_and_signed_digest_without_ssh_export(self) -> None:
        """存在受信仓库摘要（含经典存储的签名摘要回退）时，节点优先按摘要增量拉取，零 SSH 导出。:return: 无。"""
        for classic_storage in (False, True):
            with self.subTest(classic_storage=classic_storage):
                original, reference, pinned = self.registry_image(True)
                ready, _, _ = self.registry_image(True)
                signed = None
                if classic_storage:
                    repository, digest = pinned.split('@')
                    original.attrs.pop('Descriptor', None)
                    original.attrs['RepoDigests'] = []
                    signed = {'reference': reference, 'release': 'synthetic', 'revision': 'b' * 40,
                        'registry_digest': digest, 'config_digest': original.id}
                local, remote = Mock(), Mock()
                local.api.api_version = remote.api.api_version = '1.44'
                local.images.get.return_value = original
                remote.api._post.return_value = MagicMock()
                remote.api._stream_helper.return_value = iter([{'status': '合成节点增量拉取完成'}])
                remote.images.get.side_effect = (NotFound('节点缺少标签'), ready, NotFound('尚未绑定'), ready)
                events = []
                deployment = NodeDeployment(SimpleNamespace(local_client=local), 'synthetic', 'synthetic', reference, 'account')
                with patch.object(ready, 'tag', return_value=True) as tag:
                    self.assertIs(ready, deployment._ensure_image(remote, reference, 'control', 'synthetic',
                        signed=signed, progress=events.append))
                repository, digest = pinned.split('@')
                remote.api._post.assert_called_once_with(remote.api._url.return_value, stream=True,
                    headers={'X-Registry-Auth': encode_header({})},
                    params={'fromImage': repository, 'tag': digest, 'platform': 'linux/amd64'})
                tag.assert_called_once_with(repository, 'synthetic')
                local.api.get_image.assert_not_called()
                remote.api.load_image.assert_not_called()
                self.assertEqual([('pulling', 'registry'), ('ready', 'registry')],
                    [(item['phase'], item['strategy']) for item in events])

    def test_central_missing_content_rehydrates_the_pinned_image_before_export(self) -> None:
        """节点按摘要拉取失败且中央缺内容时，中央补齐后降级通过既有 SSH 镜像流传输。:return: 无。"""
        original, reference, pinned = self.registry_image(False)
        ready, _, _ = self.registry_image(True)
        local, remote = Mock(), Mock()
        local.api.api_version = remote.api.api_version = '1.44'
        local.images.get.side_effect = (original, ready)
        local.api._post.return_value = MagicMock()
        local.api._stream_helper.return_value = iter([{'status': '合成拉取完成'}])
        local.api.get_image.return_value = (item for item in [b'archive'])
        remote.api._post.side_effect = RequestException('合成节点仓库不可达')
        remote.images.get.side_effect = (NotFound('合成节点缺少镜像'), ready)
        remote.api.load_image.return_value = iter([{'stream': '合成镜像已导入'}])
        deployment = NodeDeployment(SimpleNamespace(local_client=local), 'synthetic', 'synthetic', reference, 'account')
        with patch('cluster_deployment.get_config_header', return_value='synthetic-central-auth'), \
                self.assertLogs('cluster_deployment', 'WARNING'):
            self.assertIs(ready, deployment._ensure_image(remote, reference, 'control', 'synthetic'))
        repository, digest = pinned.split('@')
        local.api._post.assert_called_once_with(local.api._url.return_value, stream=True,
            headers={'X-Registry-Auth': 'synthetic-central-auth'},
            params={'fromImage': repository, 'tag': digest, 'platform': 'linux/amd64'})
        remote.api.load_image.assert_called_once()
        remote.api._post.assert_called_once()

    def test_node_pulls_same_digest_when_central_still_cannot_export(self) -> None:
        """节点按摘要拉取且验证后才绑定批次标签，无需中央导出或补齐。:return: 无。"""
        original, reference, pinned = self.registry_image(False)
        ready, _, _ = self.registry_image(True)
        local, remote = Mock(), Mock()
        local.api.api_version = remote.api.api_version = '1.44'
        local.images.get.return_value = original
        remote.api._post.return_value = MagicMock()
        remote.api._stream_helper.return_value = iter([{'status': '合成节点拉取完成'}])
        remote.images.get.side_effect = (NotFound('节点缺少标签'), ready, NotFound('尚未绑定'), ready)
        deployment = NodeDeployment(SimpleNamespace(local_client=local), 'synthetic', 'synthetic', reference, 'account')
        with patch.object(ready, 'tag', return_value=True) as tag, \
                patch('cluster_deployment.get_config_header', return_value='synthetic-central-auth'):
            self.assertIs(ready, deployment._ensure_image(remote, reference, 'control', 'synthetic'))
        repository, digest = pinned.split('@')
        remote.api._post.assert_called_once_with(remote.api._url.return_value, stream=True,
            headers={'X-Registry-Auth': encode_header({})},
            params={'fromImage': repository, 'tag': digest, 'platform': 'linux/amd64'})
        tag.assert_called_once_with('registry.example.test/flower2api-control', 'synthetic')
        local.api._post.assert_not_called()
        remote.api.load_image.assert_not_called()

    def test_pull_failure_reconnects_and_falls_back_to_ssh_export(self) -> None:
        """节点仓库拉取遇网络异常时重建隧道并降级 SSH 流式导入，保留脱敏日志与凭证写入。:return: 无。"""
        original, _, _ = self.registry_image(True)
        reference = image_reference('control', 'synthetic', namespace='ghcr.io/silentflower')
        repository, _ = reference.rsplit(':', 1)
        pinned = f'{repository}@{original.id}'
        original.attrs['RepoDigests'] = [pinned]
        original.attrs['Config']['Labels']['vibebench.parent-revision'] = 'b' * 40
        proof = image_record('control', {'reference': reference, 'release': 'synthetic', 'revision': 'b' * 40,
            'registry_digest': original.id, 'config_digest': 'sha256:' + 'c' * 64})
        account = self.image('account-image')
        account.attrs['Config']['Labels']['vibebench.role'] = 'account'

        source = MagicMock()
        source.__iter__.return_value = iter([b'archive'])
        node = Mock()
        node.docker_socket.return_value = Path('/synthetic/docker.sock')
        node.tunnel_pid.side_effect = (701, 702)
        local, transfer, rebuilt, record = Mock(), Mock(), Mock(), Mock()
        for client in (local, transfer, rebuilt):
            client.api.api_version = '1.44'
        local.images.get.side_effect = (original, account)
        local.api.get_image.return_value = source
        transfer.images.get.side_effect = NotFound('合成节点缺少镜像')
        transfer.api._post.side_effect = RequestException('PRIVATE_PULL_CANARY')
        rebuilt.images.get.side_effect = (original, account)

        def load(data, *, quiet):
            self.assertTrue(quiet)
            self.assertEqual(b'archive', next(data))
            return iter([{'stream': '合成降级导入完成'}])

        rebuilt.api.load_image.side_effect = load
        events = []

        def invalidate(*args, **kwargs):
            transfer.close.assert_called_once_with()

        node.invalidate_tunnel.side_effect = invalidate
        deployment = NodeDeployment(SimpleNamespace(local_client=local), 'synthetic', 'synthetic', reference, 'account',
            account_release='synthetic')
        with patch('cluster_deployment.DockerClient', side_effect=(transfer, rebuilt)) as constructor, \
                self.assertLogs('cluster_deployment', 'WARNING') as logs:
            self.assertEqual(('synthetic', original, account), deployment.prefetch_images(node,
                record=record, selection={'control': proof}, progress=events.append))

        self.assertEqual([call.docker_socket(), call.tunnel_pid('docker'), call.invalidate_tunnel('docker', pid=701),
            call.docker_socket(), call.tunnel_pid('docker')], node.mock_calls)
        client_call = call(base_url='unix:///synthetic/docker.sock', version='auto', timeout=600)
        self.assertEqual([client_call, client_call], constructor.call_args_list)
        rebuilt.close.assert_called_once_with()
        source.close.assert_called_once_with()
        rebuilt.api.load_image.assert_called_once()
        self.assertEqual([call(proof, False), call({**proof, 'image_id': original.id}, False)], record.call_args_list)
        self.assertIn('component=控制 role=control can_export=True error_type=_NodeRegistryPullError cause_type=RequestException', logs.output[0])
        self.assertNotIn('PRIVATE_PULL_CANARY', logs.output[0])
        self.assertIn(('fallback_ssh', 'ssh_fallback'), [(e['phase'], e['strategy']) for e in events])

    def test_pull_verification_mismatch_fails_closed_without_ssh_fallback(self) -> None:
        """节点拉取后内容或标签归属校验失配时直接拒绝，绝不降级 SSH 绕过。:return: 无。"""
        original, reference, _ = self.registry_image(True)
        tampered, _, _ = self.registry_image(True)
        tampered.attrs['Config']['Labels']['vibebench.release'] = 'other-release'
        local, remote = Mock(), Mock()
        local.api.api_version = remote.api.api_version = '1.44'
        local.images.get.return_value = original
        remote.api._post.return_value = MagicMock()
        remote.api._stream_helper.return_value = iter([{'status': '拉取完成'}])
        remote.images.get.side_effect = (NotFound('节点缺标签'), tampered)
        deployment = NodeDeployment(SimpleNamespace(local_client=local), 'synthetic', 'synthetic', reference, 'account')
        with self.assertRaisesRegex(NodeImagePreparationError, '未通过核验'):
            deployment._ensure_image(remote, reference, 'control', 'synthetic')
        local.api.get_image.assert_not_called()
        remote.api.load_image.assert_not_called()

    def test_fallback_failure_reports_transfer_specific_reason(self) -> None:
        """按摘要拉取失败后，重建通道失败和降级传输失败各自保留对应的公开原因。:return: 无。"""
        original, reference, _ = self.registry_image(True)
        local, transfer, rebuilt = Mock(), Mock(), Mock()
        for client in (local, transfer, rebuilt):
            client.api.api_version = '1.44'
        local.images.get.return_value = original
        transfer.images.get.side_effect = NotFound('合成节点缺少镜像')
        transfer.api._post.side_effect = RequestException('合成节点拉取失败')
        deployment = NodeDeployment(SimpleNamespace(local_client=local), 'synthetic', 'synthetic', reference, 'account')
        reconnect_error = OSError('合成隧道重建失败')
        rebuilt.api.load_image.return_value = iter([{'errorDetail': {'message': '合成导入失败'}}])
        for reconnect, expected_cause, reason in (
                (Mock(return_value=rebuilt), None, '节点控制镜像按摘要拉取失败，降级传输也失败'),
                (Mock(side_effect=reconnect_error), reconnect_error, '节点控制镜像按摘要拉取失败，重建通道后无法降级传输')):
            with self.subTest(reason=reason):
                local.api.get_image.return_value = iter([b'archive'])
                with self.assertLogs('cluster_deployment', 'WARNING'), self.assertRaisesRegex(NodeImagePreparationError, reason) as failure:
                    deployment._ensure_image(transfer, reference, 'control', 'synthetic', reconnect=reconnect)
                if expected_cause is not None:
                    self.assertIs(expected_cause, failure.exception.__cause__)
                reconnect.assert_called_once_with()

    def test_retries_reuse_only_unfinished_image_acquisitions(self) -> None:
        """重复预取沿用未完成凭证，保留首次不存在证明和后续回收身份。:return: 无。"""
        with TemporaryDirectory() as directory:
            node = SimpleNamespace(private=Path(directory))
            row = {'id': 3, 'node_key': 'a' * 32, 'revision': 2, 'config_json': '{}'}
            base = node.private / 'maintenance' / 'image-acquisitions'
            image = image_record('control', {
                'reference': image_reference('control', 'synthetic', namespace='ghcr.io/silentflower'),
                'release': 'synthetic', 'revision': 'b' * 40,
                'registry_digest': 'sha256:' + 'c' * 64, 'config_digest': 'sha256:' + 'd' * 64})
            track_node_image_writes(node, row)(image, False)
            receipt, = base.glob('*/control.json')
            pending = json.loads(receipt.read_text())

            retry = track_node_image_writes(node, row)
            retry(image, True)
            self.assertEqual([receipt], list(base.glob('*/control.json')))
            self.assertEqual(pending, json.loads(receipt.read_text()))
            completed = {**image, 'image_id': 'sha256:' + 'e' * 64}
            retry(completed, True)
            self.assertEqual({**pending, 'existed': False, 'image': completed}, json.loads(receipt.read_text()))

            track_node_image_writes(node, row)(image, False)
            second, = set(base.glob('*/control.json')) - {receipt}
            self.assertIsNone(json.loads(second.read_text())['image']['image_id'])
            atomic_json(base.parent / 'image-candidate-cleanup.json', {'config_sha256': pending['config_sha256'],
                'outcomes': {second.parent.name + ':control': 'absent'}})
            track_node_image_writes(node, row)(image, False)
            self.assertEqual(3, len(list(base.iterdir())))

    def test_unverified_repository_digest_does_not_trigger_any_pull(self) -> None:
        """摘要与中央实际镜像不符时不从仓库补齐。:return: 无。"""
        original, reference, _ = self.registry_image(False)
        original.attrs['RepoDigests'] = ['registry.example.test/flower2api-control@sha256:' + 'b' * 64]
        local, remote = Mock(), Mock()
        local.api.api_version = remote.api.api_version = '1.44'
        local.images.get.return_value = original
        remote.images.get.side_effect = NotFound('合成节点缺少镜像')
        deployment = NodeDeployment(SimpleNamespace(local_client=local), 'synthetic', 'synthetic', reference, 'account')
        with self.assertRaisesRegex(ValueError, '缺少可导出内容与受信仓库摘要'):
            deployment._ensure_image(remote, reference, 'control', 'synthetic')
        local.api._post.assert_not_called()
        remote.api._post.assert_not_called()

    def test_node_rejects_mismatched_digest_before_the_target_tag_is_written(self) -> None:
        """按摘要返回的节点镜像也须证明制品身份。:return: 无。"""
        original, reference, _ = self.registry_image(False)
        foreign, _, _ = self.registry_image(True)
        foreign.attrs['RepoDigests'] = []
        local, remote = Mock(), Mock()
        local.api.api_version = remote.api.api_version = '1.44'
        local.images.get.return_value = original
        local.api._post.return_value = MagicMock()
        local.api._stream_helper.return_value = iter([{'error': '合成中央拉取失败'}])
        remote.api._post.return_value = MagicMock()
        remote.api._stream_helper.return_value = iter([{'status': '合成节点拉取完成'}])
        remote.images.get.side_effect = (NotFound('节点缺少标签'), foreign)
        deployment = NodeDeployment(SimpleNamespace(local_client=local), 'synthetic', 'synthetic', reference, 'account')
        with patch.object(foreign, 'tag') as tag, patch('cluster_deployment.get_config_header', return_value=None), \
                self.assertRaisesRegex(ValueError, '按摘要拉取后未通过核验'):
            deployment._ensure_image(remote, reference, 'control', 'synthetic')
        tag.assert_not_called()

    def test_streaming_archive_uses_original_config_and_closes_response(self) -> None:
        """跨任意块边界读取原始配置，跳过大型镜像层并释放来源。:return: None。"""
        client, digest, closed = self.archive('synthetic:current')
        self.assertEqual(digest, image_config_digest(client, 'synthetic:current'))
        self.assertEqual([True], closed)

    def test_ambiguous_image_archive_is_rejected(self) -> None:
        """相同标签命中多个归档配置时保守拒绝。:return: None。"""
        client, _, closed = self.archive('synthetic:current', ambiguous=True)
        with self.assertRaisesRegex(ValueError, '唯一'):
            image_config_digest(client, 'synthetic:current')
        self.assertEqual([True], closed)

    def test_same_tag_with_different_image_content_is_not_overwritten(self) -> None:
        """同名不同原始配置拒绝安装，既有镜像保持原内容。:return: None。"""
        local, _, _ = self.archive('synthetic:current')
        local.images.get.return_value = self.image('local-image')
        remote, _, _ = self.archive('synthetic:current')
        remote.images.get.return_value = self.image('remote-image')
        installer = NodeDeployment(SimpleNamespace(local_client=local), 'synthetic', 'synthetic', 'synthetic:current', 'synthetic:account')
        self.assertIs(remote.images.get.return_value, installer._ensure_image(remote, 'synthetic:current', 'control', 'synthetic'))
        foreign, _, _ = self.archive('foreign:tag')
        remote.api.get_image.side_effect = foreign.api.get_image.side_effect
        with self.assertRaisesRegex(ValueError, '无法核对原始配置'):
            installer._ensure_image(remote, 'synthetic:current', 'control', 'synthetic')
        remote.api.load_image.assert_not_called()

    def test_same_id_reloads_missing_content_and_requires_actual_configuration(self) -> None:
        """同ID残缺镜像导入后重读状态，仍不完整时拒绝。:return: None。"""
        local, _, _ = self.archive('synthetic:current')
        local.images.get.return_value = repaired = self.image('matching-image')
        remote = Mock()
        remote.api.api_version = '1.44'
        incomplete = Image(attrs={'Id': repaired.id, 'Os': '', 'Architecture': '', 'RootFS': {}})
        remote.api.load_image.return_value = iter([{'stream': '已导入'}])
        remote.images.get.side_effect = (incomplete, repaired)
        installer = NodeDeployment(SimpleNamespace(local_client=local), 'synthetic', 'synthetic', 'synthetic:current', 'synthetic:account')
        self.assertIs(repaired, installer._ensure_image(remote, 'synthetic:current', 'control', 'synthetic'))
        remote.api.load_image.assert_called_once()
        remote.images.get.side_effect = (incomplete, incomplete)
        remote.api.load_image.return_value = iter([{'stream': '已导入'}])
        with self.assertRaisesRegex(ValueError, '导入后内容仍不完整'):
            installer._ensure_image(remote, 'synthetic:current', 'control', 'synthetic')

    def test_incomplete_foreign_id_is_not_overwritten(self) -> None:
        """残缺引用无法证明来自当前目标时保留原归属。:return: None。"""
        local, _, _ = self.archive('synthetic:current')
        local.images.get.return_value = self.image('matching-image')
        remote = Mock()
        remote.api.api_version = '1.44'
        remote.images.get.return_value = Image(attrs={'Id': 'foreign-image'})
        installer = NodeDeployment(SimpleNamespace(local_client=local), 'synthetic', 'synthetic', 'synthetic:current', 'synthetic:account')
        with self.assertRaisesRegex(ValueError, '同名引用归属待核对'):
            installer._ensure_image(remote, 'synthetic:current', 'control', 'synthetic')
        remote.api.load_image.assert_not_called()

    def test_docker_import_error_is_not_a_success_receipt(self) -> None:
        """Docker以成功HTTP返回错误进度时拒绝安装，并关闭镜像来源。:return: None。"""
        source = MagicMock()
        source.__iter__.return_value = iter([b'archive'])
        local = Mock()
        local.api.api_version = '1.44'
        local.images.get.return_value = self.image('local')
        local.api.get_image.return_value = source
        remote = Mock()
        remote.api.api_version = '1.44'
        remote.images.get.side_effect = NotFound('synthetic')
        def load(data, *, quiet):
            """读取部分归档后返回Docker导入失败。:param data: 归档。:param quiet: 是否省略进度。:return: 错误迭代器。"""
            self.assertTrue(quiet)
            self.assertEqual(b'archive', next(data))
            return iter([{'error': 'synthetic import failure'}])
        remote.api.load_image.side_effect = load
        installer = NodeDeployment(SimpleNamespace(local_client=local), 'synthetic', 'synthetic', 'control', 'account')
        reconnect = Mock()
        with self.assertLogs('cluster_deployment', 'WARNING'), self.assertRaisesRegex(NodeImagePreparationError, '节点控制镜像导入失败'):
            installer._ensure_image(remote, 'control', 'control', 'synthetic', reconnect=reconnect)
        remote.api.load_image.assert_called_once()
        source.close.assert_called_once()
        reconnect.assert_not_called()
        remote.api._post.assert_not_called()

    def test_installation_uses_separate_bounded_clients_and_closes_both_after_unknown_create(self) -> None:
        """安装创建未知时关闭独立客户端，日常控制客户端继续保持原期限。:return: None。"""
        fixture = node_fixture.ClusterNodeTests(methodName='runTest'); fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        service = Mock()
        service.store.get.return_value = {'id': 3, 'kind': 'ssh', 'revision': 2, 'enabled': True,
            'node_key': 'a' * 32, 'config_json': json.dumps(fixture.config)}
        service.connection.return_value.docker_socket.return_value = fixture.root / 'docker.sock'
        transfer, install = Mock(), Mock()
        deployment = NodeDeployment(service, 'synthetic', 'synthetic', 'control', 'account')
        control, account = Mock(), Mock(id='sha256:' + 'a' * 64)
        install.images.get.return_value = account
        with patch('cluster_deployment.DockerClient', side_effect=[transfer, install]) as constructor:
            with patch.object(deployment, '_ensure_image', side_effect=[control, account]), \
                    patch.object(deployment, '_prepare_control', side_effect=TimeoutError('合成创建结果未知')):
                with self.assertRaises(TimeoutError):
                    deployment.prepare(3, 2)
        self.assertEqual([600, 120], [call.kwargs['timeout'] for call in constructor.call_args_list])
        transfer.close.assert_called_once(); install.close.assert_called_once()
        service.docker.assert_not_called()

    def test_installation_rejects_link_fifo_or_nonprivate_service_token_before_container_creation(self) -> None:
        """服务认证只接受私有普通文件，恢复后的错误对象在Docker创建前拒绝。:return: None。"""
        fixture = node_fixture.ClusterNodeTests(methodName='runTest'); fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        private = fixture.root / 'node-private'; private.mkdir(mode=0o700)
        token = private / 'execution-token'
        row = {'id': 3, 'revision': 2, 'node_key': 'a' * 32}
        labels = {'vibebench.product': 'v3', 'vibebench.deployment': 'synthetic', 'vibebench.cluster-node': row['node_key']}
        remote = Mock()
        remote.networks.get.return_value = SimpleNamespace(name='original-network', attrs={'Labels': labels})
        remote.containers.get.side_effect = NotFound('合成固定控制容器尚未创建')
        deployment = NodeDeployment(Mock(), 'synthetic', 'synthetic', 'control', 'account')
        for kind in ('link', 'fifo', 'public'):
            if kind == 'link': token.symlink_to(fixture.key)
            elif kind == 'fifo': os.mkfifo(token)
            else: token.write_text('a' * 64); token.chmod(0o644)
            try:
                with self.subTest(kind=kind), self.assertRaises((ValueError, OSError)):
                    deployment._prepare_control(remote, SimpleNamespace(private=private), row,
                        NodeConfiguration.model_validate(fixture.config), 'synthetic', Mock())
                remote.containers.run.assert_not_called()
            finally:
                token.unlink()

    def test_new_batch_replaces_only_stopped_owned_node_control(self) -> None:
        """同批准备可替换已停止旧控制实例，保留认证、HOME与原账号角色。:return: None。"""
        fixture = node_fixture.ClusterNodeTests(methodName='runTest'); fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        private=fixture.root/'node-private'; private.mkdir(mode=0o700)
        token=private/'execution-token'; token.write_text('b'*64); token.chmod(0o600)
        labels={'vibebench.product':'v3','vibebench.deployment':'synthetic','vibebench.cluster-node':'a'*32}
        old=Mock(labels={**labels,'vibebench.role':'node-control','vibebench.release':'previous'},status='exited')
        old.attrs={'Mounts':[{'Destination':'/data','Source':fixture.config['data_root'],'RW':True}]}
        remote=Mock()
        remote.networks.get.return_value=SimpleNamespace(name='original-network',attrs={'Labels':labels})
        remote.containers.get.return_value=old
        remote.containers.list.return_value=[]
        remote.containers.run.side_effect=TimeoutError('synthetic create response unknown')
        deployment=NodeDeployment(Mock(),'synthetic','candidate','control','account')
        with self.assertRaises(TimeoutError):
            deployment._prepare_control(remote,SimpleNamespace(private=private),{'id':3,'revision':2,'node_key':'a'*32},
                NodeConfiguration.model_validate(fixture.config),'candidate',Mock())
        old.remove.assert_called_once_with()
        self.assertEqual('b'*64,token.read_text())
        self.assertEqual('candidate',remote.containers.run.call_args.kwargs['environment']['V3_RELEASE'])
        self.assertEqual(2,remote.containers.list.call_count)

    def test_new_batch_keeps_old_control_when_any_node_role_is_running(self) -> None:
        """节点仍有实际角色运行时，原控制实例和数据归属保持。:return: None。"""
        fixture = node_fixture.ClusterNodeTests(methodName='runTest'); fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        labels={'vibebench.product':'v3','vibebench.deployment':'synthetic','vibebench.cluster-node':'a'*32}
        old=Mock(labels={**labels,'vibebench.role':'node-control','vibebench.release':'previous'},status='exited')
        old.attrs={'Mounts':[{'Destination':'/data','Source':fixture.config['data_root'],'RW':True}]}
        remote=Mock()
        remote.networks.get.return_value=SimpleNamespace(name='original-network',attrs={'Labels':labels})
        remote.containers.get.return_value=old
        remote.containers.list.return_value=[Mock()]
        deployment=NodeDeployment(Mock(),'synthetic','candidate','control','account')
        with self.assertRaisesRegex(ValueError,'先排空并停止'):
            deployment._prepare_control(remote,Mock(),{'id':3,'revision':2,'node_key':'a'*32},
                NodeConfiguration.model_validate(fixture.config),'candidate',Mock())
        old.remove.assert_not_called()
        remote.containers.run.assert_not_called()
