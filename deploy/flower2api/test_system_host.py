"""实际 SQLite 元数据与软件字段恢复的边界验证。"""
import copy
import base64
import json
import sqlite3
import subprocess
import tempfile
import unittest
import uuid
import gc
import gzip
import errno
import hashlib
import io
import os
import platform
import tarfile
from http.client import RemoteDisconnected
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import UnixStreamServer
from threading import Barrier, Event, Thread
from types import SimpleNamespace
from contextlib import closing
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from pathlib import Path
from unittest.mock import Mock, patch

from system_update_contract import PROJECT_LIBRARY_FINGERPRINT, project_library_receipt_name
from system_update_host import (ControlHealthTimeout, DockerImageNotFound, HostDeployment, _database_schema_sha256,
    _docker_read_json, pull_image)
from runtime_files import atomic_json, atomic_text
from system_update_gate import STARTUP_DATABASE_RECORD, read_gate
from system_update_database import assert_quiescent, create_snapshot, restore_snapshot
from system_update_image_records import ContainerInventoryUnavailable
from runtime_names import account_container_prefix
from tui_kernel_catalog import ABI, DIRECTORY as TUI_KERNEL_DIRECTORY, SENDER_MOUNT as TUI_KERNEL_MOUNT
from tui_kernel_update import KERNEL_LABEL, KERNEL_ROLLOUT_LABEL


class DownloadProgressTests(unittest.TestCase):
    """从实际本地 HTTP 流读取镜像和签名包字节。"""

    def test_registry_tracks_parallel_layers_cache_retries_and_extraction(self) -> None:
        """本机 Engine 流分批送达，验证实际字节、未知分母与解包隔离。@return 无。"""
        received = Event()
        resume = Event()
        results, errors = [], []
        lines = [
            {'id': 'layer1', 'status': 'Pulling fs layer'},
            {'id': 'shared', 'status': 'Waiting'},
            {'id': 'layer2', 'status': 'Waiting'},
            {'id': 'shared', 'status': 'Already exists'},
            {'id': 'layer1', 'status': 'Downloading', 'progressDetail': {'current': 10, 'total': 50}},
            {'id': 'layer2', 'status': 'Downloading', 'progressDetail': {'current': 20, 'total': 100}},
            {'id': 'layer2', 'status': 'Downloading', 'progressDetail': {'current': 5, 'total': 100}},
            {'id': 'layer1', 'status': 'Download complete'},
            {'id': 'layer2', 'status': 'Download complete'},
            {'id': 'layer2', 'status': 'Extracting', 'progressDetail': {'current': 950, 'total': 1000}},
            {'status': 'Status: Downloaded newer image for synthetic'},
        ]
        encoded = [json.dumps(item).encode() + b'\n' for item in lines]
        reference = 'registry.fixture/library/test@sha256:' + 'a' * 64

        class Engine(BaseHTTPRequestHandler):
            """受控 Docker 端点，第一批数据后等待读者确认。"""

            def log_message(self, *_):
                """隐藏本地请求日志。@return 无。"""

            def do_HEAD(self):
                """返回合成的 Engine API 版本。@return 无。"""
                self.send_response(200)
                self.send_header('Api-Version', '1.52')
                self.end_headers()

            def do_POST(self):
                """写入分段 JSON 响应。@return 无。"""
                try:
                    auth = json.loads(base64.urlsafe_b64decode(self.headers['X-Registry-Auth']))
                    if auth.get('username') != 'fixture' or 'fromImage=registry.fixture%2Flibrary%2Ftest%40sha256%3A' not in self.path:
                        raise AssertionError('镜像未按冻结摘要和本地仓库鉴权拉取')
                    self.send_response(200)
                    self.send_header('Content-Length', str(sum(map(len, encoded))))
                    self.end_headers()
                    self.wfile.write(b''.join(encoded[:5]))
                    if not resume.wait(5):
                        raise AssertionError('首批字节没有实时送达')
                    self.wfile.write(b''.join(encoded[5:]))
                except Exception as error:
                    errors.append(error)

        def report(value):
            results.append(value)
            if value['downloaded_bytes'] == 10:
                received.set()
                resume.set()

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            (path / 'config.json').write_text(json.dumps({'auths': {'registry.fixture': {
                'auth': base64.b64encode(b'fixture:fixture-password').decode()}}}))
            with UnixStreamServer(str(path / 'socket'), Engine) as server, patch.dict(
                    'os.environ', {'DOCKER_CONFIG': folder, 'DOCKER_AUTH_CONFIG': '', 'DOCKER_API_VERSION': ''}):
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    pull_image('unix://' + str(path / 'socket'), reference, 'control', report, timeout=10)
                finally:
                    server.shutdown()
                    thread.join(5)
        self.assertEqual([], errors)
        self.assertTrue(received.is_set())
        readings = [(item['downloaded_bytes'], item['total_bytes']) for item in results]
        self.assertIn((10, None), readings)
        self.assertIn((30, 150), readings)
        self.assertIn((15, 150), readings)
        self.assertEqual((150, 150), readings[-1])
        self.assertIn('loading', [item['state'] for item in results])
        self.assertEqual('verifying', results[-1]['state'])

    def test_signed_bundle_streams_bytes_and_reports_cache(self) -> None:
        """压缩包按实际读取进度与签名大小发布，命中本地包时无网络字节。@return 无。"""
        first = b'a' * 32768
        content = first + b'b' * 65536
        resume = Event()
        results = []

        class Bundle(BaseHTTPRequestHandler):
            """分段提供合成镜像包。"""

            def log_message(self, *_):
                """隐藏本地请求日志。@return 无。"""

            def do_GET(self):
                """写入两批包字节。@return 无。"""
                self.send_response(200)
                self.send_header('Content-Length', str(len(content)))
                self.end_headers()
                self.wfile.write(first)
                if resume.wait(5):
                    self.wfile.write(content[len(first):])

        def report(value):
            results.append(value)
            if value['downloaded_bytes'] == len(first):
                resume.set()

        with tempfile.TemporaryDirectory() as folder, ThreadingHTTPServer(('127.0.0.1', 0), Bundle) as server:
            root = Path(folder)
            host = HostDeployment({'state_root': folder, 'data_root': folder, 'env_file': str(root / 'v3.env'),
                'deployment': 'synthetic'})
            release = {'release': 'fixture', 'build_manifests': {role: {'name': 'build.json'} for role in ('control', 'account')},
                'bundle': {'name': 'images.tar.gz', 'size': len(content), 'sha256': hashlib.sha256(content).hexdigest()}}
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with patch('system_update_host.DOWNLOAD_ROOT', 'http://127.0.0.1:' + str(server.server_port)), \
                        patch('system_update_host.load_bundle') as load:
                    host._load_release_bundle(release, root, report)
                    self.assertEqual(content, (root / 'images.tar.gz').read_bytes())
                    with patch('system_update_host.shutil.disk_usage', side_effect=AssertionError('缓存命中无需新增空间')):
                        host._load_release_bundle(release, root, report)
                    self.assertEqual(2, load.call_count)
            finally:
                server.shutdown()
                thread.join(5)
        self.assertIn(('downloading', len(first), len(content)),
            [(item['state'], item['downloaded_bytes'], item['total_bytes']) for item in results])
        self.assertEqual(('loading', len(content)), (results[-2]['state'], results[-2]['downloaded_bytes']))
        self.assertEqual(('cached', 0, None),
            (results[-1]['state'], results[-1]['downloaded_bytes'], results[-1]['total_bytes']))

    def test_bundle_checks_cache_filesystem_after_partial_cleanup(self) -> None:
        """新包按缓存目录实际空间拒绝下载，先清理旧 partial 释放占用。@return 无。"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cache = root / 'cache'
            cache.mkdir()
            partial = cache / 'images.tar.gz.partial'
            partial.write_bytes('旧下载'.encode())
            host = HostDeployment({'state_root': folder, 'data_root': folder,
                'env_file': str(root / 'v3.env'), 'deployment': 'synthetic'})
            release = {'build_manifests': {role: {'name': 'build.json'} for role in ('control', 'account')},
                'bundle': {'name': 'images.tar.gz', 'size': 30}}

            def available(path):
                self.assertEqual(path, cache)
                self.assertFalse(partial.exists())
                return SimpleNamespace(free=29)

            with patch('system_update_host.shutil.disk_usage', side_effect=available), \
                    patch('system_update_host.build_opener') as network, patch('system_update_host.load_bundle') as load:
                with self.assertRaisesRegex(ValueError, '离线镜像包缓存空间不足：需要 30 字节，可用 29 字节'):
                    host._load_release_bundle(release, cache, lambda _: None)
                network.assert_not_called()
                load.assert_not_called()

    def test_bundle_write_failure_cleans_partial_and_preserves_error(self) -> None:
        """预检后写满仍传播实际容量错误，并清理本次下载。@return 无。"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            host = HostDeployment({'state_root': folder, 'data_root': folder,
                'env_file': str(root / 'v3.env'), 'deployment': 'synthetic'})
            content = '合成包'.encode()
            release = {'release': 'fixture', 'build_manifests': {role: {'name': 'build.json'} for role in ('control', 'account')},
                'bundle': {'name': 'images.tar.gz', 'size': len(content), 'sha256': hashlib.sha256(content).hexdigest()}}
            response = io.BytesIO(content)
            with patch('system_update_host.build_opener') as opener, patch('system_update_host.load_bundle') as load, \
                    patch('system_update_host.os.fsync', side_effect=OSError(errno.ENOSPC, '合成磁盘写满')):
                opener.return_value.open.return_value = response
                with self.assertRaises(OSError) as failure:
                    host._load_release_bundle(release, root, lambda _: None)
                self.assertEqual(failure.exception.errno, errno.ENOSPC)
                load.assert_not_called()
            self.assertFalse((root / 'images.tar.gz.partial').exists())
            self.assertFalse((root / 'images.tar.gz').exists())

    def test_preparation_reuses_local_images_and_pulls_only_missing_role(self) -> None:
        """完整缓存及部分缓存都按实际缺失处理，签名全量体积不阻断准备。@return 无。"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            host = HostDeployment({'state_root': folder, 'data_root': folder,
                'env_file': str(root / 'v3.env'), 'deployment': 'synthetic'})
            selection = {role: {'reference': 'fixture/' + role + ':v2', 'registry_digest': 'sha256:' + 'a' * 64,
                'config_digest': 'sha256:' + 'b' * 64, 'unpacked_bytes': 10 ** 15} for role in ('control', 'account')}
            images = {role: {'Id': 'synthetic-' + role} for role in ('control', 'account')}
            for cached in (images, {'control': images['control']}):
                with self.subTest(cached=list(cached)), \
                        patch.object(host, '_verify_build_manifests', return_value=None), \
                        patch.object(host, 'verify_images', side_effect=[cached, images]), \
                        patch.object(host, '_project_library_binding', return_value=None), \
                        patch.object(host, '_load_release_bundle') as fallback, \
                        patch('system_update_host._check_local_reference'), \
                        patch('system_update_host._local_image_matches', return_value=True), \
                        patch('system_update_host.shutil.disk_usage', side_effect=AssertionError('镜像容量交由 Docker')), \
                        patch('system_update_host.pull_image') as pull, \
                        patch('system_update_host.docker', return_value=json.dumps([images['account']])) as engine, \
                        patch.dict(os.environ, {'DOCKER_CONTEXT': '', 'DOCKER_HOST': 'unix:///fixture.sock'}):
                    result = host.prepare({'bundle': {'size': 10 ** 15}, 'account': selection['account']}, selection, root)
                    self.assertEqual(result, {role: image['Id'] for role, image in images.items()})
                    fallback.assert_not_called()
                    if len(cached) == 2:
                        pull.assert_not_called()
                        engine.assert_not_called()
                    else:
                        self.assertEqual(pull.call_count, 1)
                        self.assertEqual(pull.call_args.args[2], 'account')

    def test_registry_failure_starts_bundle_with_its_own_byte_count(self) -> None:
        """两路并行拉取都收口后，一次性回退签名包。@return 无。"""
        readings = []
        pulling = Barrier(2, timeout=5)
        tagged = Event()

        def registry(_endpoint, image, role, report, **_options):
            self.assertTrue(image.startswith('fixture/' + role + '@sha256:'))
            pulling.wait()
            report({'source': 'registry', 'component': role, 'state': 'downloading',
                'downloaded_bytes': 7, 'total_bytes': 20})
            if role == 'control':
                raise RuntimeError('合成仓库断流')

        def docker(*args):
            if args[:2] == ('image', 'inspect'):
                return json.dumps([{'Id': 'synthetic-account'}])
            self.assertEqual(args, ('tag', 'fixture/account@sha256:' + 'a' * 64, 'fixture/account:v2'))
            tagged.set()
            return ''

        def bundle(_release, _folder, report):
            self.assertTrue(tagged.is_set())
            report({'source': 'bundle', 'component': 'bundle', 'state': 'downloading',
                'downloaded_bytes': 0, 'total_bytes': 30})
            report({'source': 'bundle', 'component': 'bundle', 'state': 'loading',
                'downloaded_bytes': 30, 'total_bytes': 30})

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            host = HostDeployment({'state_root': folder, 'data_root': folder, 'env_file': str(root / 'v3.env'),
                'deployment': 'synthetic'})
            selection = {role: {'reference': 'fixture/' + role + ':v2', 'registry_digest': 'sha256:' + 'a' * 64,
                'config_digest': 'sha256:' + 'b' * 64, 'unpacked_bytes': 30} for role in ('control', 'account')}
            with patch.object(host, '_verify_build_manifests', return_value=None), patch.object(host, '_load_release_bundle', side_effect=bundle) as fallback, \
                    patch.object(host, 'verify_images', side_effect=[{}, {
                        'control': {'Id': 'synthetic-control'}, 'account': {'Id': 'synthetic-account'}}]), \
                    patch.object(host, '_project_library_binding', return_value=None), \
                    patch('system_update_host._check_local_reference'), patch('system_update_host.pull_image', side_effect=registry), \
                    patch('system_update_host.docker', side_effect=docker), patch('system_update_host._local_image_matches', return_value=True), \
                    patch.dict(os.environ, {'DOCKER_CONTEXT': '', 'DOCKER_HOST': 'unix:///fixture.sock'}):
                images = host.prepare({'bundle': {'size': 30}, 'account': selection['account']}, selection, root, readings.append)
                fallback.assert_called_once()
        self.assertEqual(images, {'control': 'synthetic-control', 'account': 'synthetic-account'})
        self.assertCountEqual([item['component'] for item in readings[:2]], ['control', 'account'])
        self.assertEqual([('registry', 7, 20), ('registry', 7, 20), ('bundle', 0, 30), ('bundle', 30, 30), ('bundle', 30, 30)],
            [(item['source'], item['downloaded_bytes'], item['total_bytes']) for item in readings])
        self.assertEqual('verifying', readings[-1]['state'])

    def test_verify_uses_actual_selected_account_and_rejects_build_manifest_disagreement(self) -> None:
        """联合签名绑定配套制品，控制独立更新读取复用账号镜像本身。@return 无。"""
        identity = {'abi': ABI, 'manifest_sha256': 'a' * 64, 'sha256': 'b' * 64, 'size': 1024}
        target = {'config_digest': 'sha256:' + 'c' * 64}
        actual = {'Id': 'sha256:' + 'd' * 64, 'Config': {'Labels': {KERNEL_LABEL: json.dumps(identity),
            'vibebench.tui-kernel-abi': ABI}}}
        with tempfile.TemporaryDirectory() as folder:
            host = HostDeployment({'state_root': folder, 'data_root': folder, 'env_file': folder + '/v3.env',
                'deployment': 'synthetic'})
            with patch.object(host, '_run_tui_kernel') as verify:
                with self.assertRaisesRegex(ValueError, '签名构建清单'):
                    host._verify_tui_kernel({'account': target}, {'account': target}, actual, None)
                verify.assert_not_called()
                host._verify_tui_kernel({'account': target}, {'account': target}, actual, identity)
                verify.assert_called_once_with(actual['Id'], 'verify', {'kernel': identity})
                verify.reset_mock()
                host._verify_tui_kernel({'account': target}, {'account': {'config_digest': actual['Id']}}, actual, None)
                verify.assert_called_once_with(actual['Id'], 'verify', {'kernel': identity})

    def test_legacy_control_rollback_fences_nodes_before_switching(self) -> None:
        """旧控制端缺少内核维护能力时沿全量节点排空路径回退。@return 无。"""
        identity = {'abi': ABI, 'manifest_sha256': 'a' * 64, 'sha256': 'b' * 64, 'size': 1024}
        fast = {'vibebench.fast-system-update': '1', 'vibebench.local-account-rollout': '1'}
        before = {'account': {'Id': 'before', 'Config': {'Labels': {**fast,
            KERNEL_LABEL: json.dumps(identity), 'vibebench.tui-kernel-abi': ABI}}},
            'control': {'Config': {'Labels': fast}}}
        after = {'account': {'Id': 'after', 'Config': {'Labels': fast}},
            'control': {'Config': {'Labels': dict(fast)}}}
        selection = {'selection': {}}
        with tempfile.TemporaryDirectory() as folder:
            host = HostDeployment({'state_root': folder, 'data_root': folder, 'env_file': folder + '/v3.env',
                'deployment': 'synthetic'})
            with patch.object(host, 'verify_images', side_effect=[before, after] * 4), \
                    patch.object(host, 'request', return_value={'inference_cutover': True}) as status:
                self.assertFalse(host.fast_transition(selection, selection))
                self.assertFalse(host.supports_local_rollout(selection, selection))
                status.assert_not_called()
                after['control']['Config']['Labels'][KERNEL_ROLLOUT_LABEL] = '1'
                self.assertTrue(host.fast_transition(selection, selection))
                after['control']['Config']['Labels']['vibebench.fast-system-update'] = '0'
                self.assertTrue(host.supports_local_rollout(selection, selection))

    def test_prepared_images_reuse_verification_and_reject_mismatch(self) -> None:
        """同一镜像沿准备证明安装，旧回执补做制品验证。@return 无。"""
        host = HostDeployment.__new__(HostDeployment)
        release = {'control': {}, 'account': {}}
        folder = Path('/synthetic-release')
        proof = {'control': 'sha256:' + 'a' * 64, 'account': 'sha256:' + 'b' * 64}
        host.verify_images = Mock(return_value={role: {'Id': image} for role, image in proof.items()})
        host._verify_build_manifests = Mock(return_value=None)
        host._verify_tui_kernel = Mock()
        host._project_library_binding = Mock(return_value=None)
        host.verify_prepared(release, release, folder, prepared_images=proof)
        host._verify_build_manifests.assert_not_called()
        host._verify_tui_kernel.assert_not_called()
        with self.assertRaisesRegex(ValueError, '重新下载更新'):
            host.verify_prepared(release, release, folder, prepared_images={**proof, 'account': 'other'})
        host._verify_build_manifests.assert_not_called()
        host.verify_prepared(release, release, folder)
        host._verify_build_manifests.assert_called_once_with(release, folder, download=False)
        host._verify_tui_kernel.assert_called_once()

    def test_candidate_restores_frozen_node_kernels_before_legacy_restore(self) -> None:
        """首次升级的节点内核恢复只等待原节点的精确回执。@return 无。"""
        with tempfile.TemporaryDirectory() as folder:
            host = HostDeployment({'state_root': folder, 'data_root': folder, 'env_file': folder + '/v3.env',
                'deployment': 'synthetic'})
            operation = {'operation_id': 'a' * 32, 'epoch': 'b' * 32, 'before': {'nodes': [{'id': 2}]}}
            status = {'nodes': [{'node_id': 2, 'phase': 'platform_restoring', 'running': False,
                'tui_kernel_restored': True}, {'node_id': 3, 'phase': 'preparing', 'running': True}]}
            with patch.object(host, 'request', side_effect=[{}, status]) as request:
                host.restore_nodes(operation, lambda: None, tui_kernel_only=True)
            sent = request.call_args_list[0].args[2]
            self.assertEqual(sent, {'operation_id': operation['operation_id'], 'epoch': operation['epoch'],
                'action': 'restore', 'preserve_data': False, 'tui_kernel_only': True})
            self.assertEqual(operation['cluster_nodes'], {'phase': 'restored', 'nodes': status['nodes'][:1]})

    @unittest.skipUnless(os.environ.get('FLOWER_TEST_LOCAL_DOCKER') == '1', '需要可访问本机回环仓库的 Docker Engine')
    def test_real_docker_pulls_from_loopback_registry(self) -> None:
        """实际 Docker 拉取分段放行的镜像，下载字节与仓库实际发送量一致。@return 无。"""
        architecture = {'x86_64': 'amd64', 'aarch64': 'arm64'}[platform.machine()]

        def sha(content):
            return 'sha256:' + hashlib.sha256(content).hexdigest()

        def descriptor(media, content):
            return {'mediaType': 'application/vnd.docker.' + media, 'size': len(content), 'digest': sha(content)}

        data = os.urandom(2 * 1024 * 1024)
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode='w') as archive:
            member = tarfile.TarInfo('transfer-fixture')
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
        layer = gzip.compress(raw.getvalue(), mtime=0)
        config = json.dumps({'architecture': architecture, 'os': 'linux', 'config': {},
            'rootfs': {'type': 'layers', 'diff_ids': [sha(raw.getvalue())]},
            'history': [{'created_by': 'system-update-transfer-test'}]}).encode()
        manifest_type = 'application/vnd.docker.distribution.manifest.v2+json'
        manifest = json.dumps({'schemaVersion': 2, 'mediaType': manifest_type,
            'config': descriptor('container.image.v1+json', config),
            'layers': [descriptor('image.rootfs.diff.tar.gzip', layer)]}).encode()
        responses = {'/v2/': (b'{}', 'application/json'),
            '/v2/transfer-fixture/manifests/' + sha(manifest): (manifest, manifest_type),
            '/v2/transfer-fixture/blobs/' + sha(config): (config, 'application/octet-stream'),
            '/v2/transfer-fixture/blobs/' + sha(layer): (layer, 'application/octet-stream')}
        release = Event()
        sent, progress = [], []

        class Registry(BaseHTTPRequestHandler):
            """回环上游只提供本例唯一镜像。"""

            def handle_one_request(self):
                """让 Engine 对回环仓库从 TLS 探测回落到 HTTP。@return 无。"""
                if self.rfile.peek(1).startswith(b'\x16'):
                    self.wfile.write(b'HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                    self.close_connection = True
                    return
                super().handle_one_request()

            def log_message(self, *_):
                """隐藏本地请求日志。@return 无。"""

            def do_HEAD(self):
                """报告同摘要内容的固定大小。@return 无。"""
                self._send(False)

            def do_GET(self):
                """提供制品及分段层。@return 无。"""
                self._send(True)

            def _send(self, include_body):
                value = responses.get(urlsplit(self.path).path)
                if value is None:
                    self.send_error(404)
                    return
                content, media = value
                self.send_response(200)
                self.send_header('Content-Type', media)
                self.send_header('Content-Length', str(len(content)))
                self.send_header('Docker-Content-Digest', sha(content))
                self.send_header('Docker-Distribution-Api-Version', 'registry/2.0')
                self.end_headers()
                if include_body:
                    if content is layer:
                        self.wfile.write(layer[:len(layer) // 2])
                        release.wait(8)
                        self.wfile.write(layer[len(layer) // 2:])
                        sent.append(len(layer))
                    else:
                        self.wfile.write(content)

        def report(value):
            progress.append(value)
            current = value['downloaded_bytes']
            if current is not None and 0 < current < len(layer):
                release.set()

        with tempfile.TemporaryDirectory() as folder, ThreadingHTTPServer(('127.0.0.1', 0), Registry) as registry:
            thread = Thread(target=registry.serve_forever, daemon=True)
            thread.start()
            reference = f'127.0.0.1:{registry.server_port}/transfer-fixture@{sha(manifest)}'
            with patch.dict(os.environ, {'DOCKER_CONFIG': folder, 'DOCKER_AUTH_CONFIG': '', 'DOCKER_API_VERSION': ''}):
                try:
                    pull_image('unix:///var/run/docker.sock', reference, 'control', report, timeout=30)
                    self.assertTrue(release.is_set(), progress)
                    self.assertEqual([len(layer)], sent)
                    self.assertEqual((len(layer), len(layer)),
                        (progress[-1]['downloaded_bytes'], progress[-1]['total_bytes']))
                    cached = []
                    pull_image('unix:///var/run/docker.sock', reference, 'account', cached.append, timeout=30)
                    self.assertEqual(('cached', 0), (cached[-1]['state'], cached[-1]['downloaded_bytes']))
                    self.assertEqual([len(layer)], sent)
                finally:
                    subprocess.run(['docker', '-H', 'unix:///var/run/docker.sock', 'image', 'rm', reference],
                        check=False, capture_output=True, timeout=20)
                    registry.shutdown()
                    thread.join(5)


class HostNetworkNamesTests(unittest.TestCase):
    """宿主控制连接在单部署迁移前后使用真实受控网络。"""

    def test_health_accepts_only_original_inactive_stopped_remote_cc_roles(self) -> None:
        """完整升级允许原绑定停机保留旧镜像；外来角色或运行中的旧镜像仍拒绝。@return 无。"""
        host = object.__new__(HostDeployment)
        host.verify_images = Mock(return_value={})
        host.controls = Mock(return_value={})
        metadata = {'identity_sha256': 'same', 'software': {}, 'database_schema': {'bench': 'b', 'gateway': 'g'}}
        host.metadata = Mock(return_value=metadata)
        release = {'schema_version': 1, 'data_compatibility': {'bench': {'contract': 1}, 'gateway': {'contract': 1}}}
        origin = {'release': 'old', 'reference': 'account:old', 'image_id': 'sha256:' + '1' * 64, 'verified': True}
        original = {'release': release, 'selection': {'account': {**origin, 'content_sha256': 'old'}}}
        selected = {'release': release, 'selection': {'account': {
            'release': 'new', 'reference': 'account:new', 'content_sha256': 'new'}}}
        roles = {role: {'id': str(i) * 64, 'state': 'running', 'image_id': origin['image_id']}
            for i, role in enumerate(('network', 'cli', 'sender'), 1)}
        source = {'environment_id': 'a' * 32, 'node_kind': 'ssh', 'node_id': 2, 'assignment_revision': 2, 'account_id': 21,
            'gateway_account_id': 23, 'generation': 9, 'origin': origin, 'roles': roles, 'state': 'ready'}
        operation = {'original': original, 'selected': selected,
            'before': {'metadata': metadata, 'environments': [source]}}
        current = {**source, 'state': 'stopped', 'inactive_stopped': True,
            'roles': {role: {**info, 'state': 'exited'} for role, info in roles.items()}}
        host._settled = Mock(return_value={'ready': True, 'environments': [current]})
        host.stage_local_rollout = Mock()
        host.health(operation, selected)
        # 仅控制组件换版时仍允许同一组三角色从运行变为退出。
        with patch.dict(selected['selection'], {'account': original['selection']['account']}):
            host.health(operation, selected)
        for change in ({'node_id': 3}, {'assignment_revision': 3}, {'account_id': 22}, {'gateway_account_id': 25}, {'generation': 10},
                       {'state': 'ready'}, {'inactive_stopped': False}, {'origin': {**origin, 'verified': False}},
                       {'roles': {k: v for k, v in current['roles'].items() if k != 'sender'}}):
            with self.subTest(change=change), patch.dict(current, change), self.assertRaisesRegex(ValueError, '同批验收'):
                host.health(operation, selected)
        for change in ({'state': 'running'}, {'id': 'f' * 64}, {'image_id': 'sha256:' + '7' * 64}):
            with self.subTest(change=change), patch.dict(current['roles']['cli'], change), self.assertRaisesRegex(ValueError, '同批验收'):
                host.health(operation, selected)

    def test_account_image_observation_is_reused_only_for_identical_selection(self) -> None:
        """控制独立换版复用同次账号观察，账号来源变化仍分别核对并生成内核切换。@return 无。"""
        kernel = {'abi': 'flower-v2-source/1', 'manifest_sha256': 'c' * 64, 'size': 1, 'sha256': 'd' * 64}
        before_image = {'Id': 'sha256:' + 'a' * 64, 'Config': {'Labels': {}}}
        after_image = {'Id': 'sha256:' + 'b' * 64, 'Config': {'Labels': {
            KERNEL_LABEL: json.dumps(kernel), 'vibebench.tui-kernel-abi': kernel['abi']}}}
        for changed in (False, True):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                host = HostDeployment({'state_root': str(root), 'data_root': str(root / 'data'),
                    'env_file': str(root / 'v3.env'), 'deployment': 'test'})
                host.gate.mkdir()
                original = {'control': {'release': 'ci-123-1'},
                    'account': {'release': 'ci-123-1', 'reference': 'account:original', 'config_digest': 'a' * 64}}
                target = {'control': {'release': 'ci-124-1'}, 'account': copy.deepcopy(original['account'])}
                if changed:
                    target['account'].update(release='ci-124-1', reference='account:target', config_digest='b' * 64)
                operation = {'operation_id': str(uuid.uuid4()), 'epoch': str(uuid.uuid4()),
                    'original': {'selection': original}, 'selected': {'selection': target}, 'before': {'environments': []}}
                replies = [{'account': before_image}, {'account': after_image}] if changed else [{'account': before_image}]
                with patch.object(host, 'verify_images', side_effect=replies) as verify:
                    plan = host.plan_tui_kernel(operation)
                self.assertEqual(verify.call_count, 2 if changed else 1)
                if changed:
                    self.assertEqual(plan['request']['kernel'], kernel)
                    self.assertEqual(plan['request']['target_image'], after_image['Id'])
                else:
                    self.assertIsNone(plan)
                with patch.object(host, 'verify_images', side_effect=replies) as verify:
                    self.assertEqual(host.stage_local_rollout(operation, operation['selected']), {})
                self.assertEqual(verify.call_count, 2 if changed else 1)
                record = json.loads((host.gate / 'account-rollout-ci-124-1.json').read_bytes())
                self.assertEqual(record['target_image_id'], (after_image if changed else before_image)['Id'])

    def test_node_prefetch_keeps_independent_failures_and_rejects_invalid_target(self) -> None:
        """单节点准备失败保留原独立同步，目标来源错误仍在维护容器启动前拒绝。@return 无。"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            host = HostDeployment({'state_root': str(root), 'data_root': str(root / 'data'),
                'env_file': str(root / 'env'), 'deployment': 'test'})
            operation = {'operation_id': str(uuid.uuid4()), 'epoch': str(uuid.uuid4()),
                'target_release': 'system-ci-124-1', 'phase': 'preparing'}
            receipt = {key: operation[key] for key in ('operation_id', 'epoch', 'target_release')}
            receipt['nodes'] = [{'node_id': 1, 'phase': 'prepared', 'preparation': {'state': 'prepared'}},
                {'node_id': 2, 'phase': 'failed', 'preparation': {'state': 'failed', 'reason_code': 'host_key_mismatch'}}]
            process = Mock(returncode=0)
            process.__enter__ = Mock(return_value=process)
            process.__exit__ = Mock(return_value=False)
            process.communicate.return_value = (json.dumps(receipt).encode(), b'')
            with patch.object(host, 'verify_images', return_value={'control': {'Id': 'verified-id',
                    'Config': {'Labels': {'vibebench.node-image-prefetch': '1'}}}}), \
                    patch('system_update_host.subprocess.Popen', return_value=process):
                host.prefetch_nodes(operation, {'selection': {}}, lambda: None, lambda: False)
            self.assertEqual(operation['cluster_nodes'], {'phase': 'partial', 'nodes': receipt['nodes']})
            with patch.object(host, 'verify_images', side_effect=ValueError('目标来源不符')), \
                    patch('system_update_host.subprocess.Popen') as spawn, self.assertRaises(ValueError):
                host.prefetch_nodes(operation, {'selection': {}}, lambda: None, lambda: False)
            spawn.assert_not_called()

    def test_node_prefetch_cancel_collects_late_creation_and_running_transfer(self) -> None:
        """撤销早于create或传输中到达时，先保存撤销并持续收齐原CLI。@return 无。"""
        for late_creation in (True, False):
            with self.subTest(late_creation=late_creation), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                host = HostDeployment({'state_root': str(root), 'data_root': str(root / 'data'),
                    'env_file': str(root / 'env'), 'deployment': 'test'})
                operation = {'operation_id': str(uuid.uuid4()), 'epoch': str(uuid.uuid4()),
                    'target_release': 'system-ci-124-1', 'phase': 'preparing'}
                journal = root / 'operations' / operation['operation_id'] / 'operation.json'
                process = Mock(returncode=137)
                process.__enter__ = Mock(return_value=process)
                process.__exit__ = Mock(return_value=False)
                process.communicate.side_effect = [subprocess.TimeoutExpired('docker', 0.2),
                    subprocess.TimeoutExpired('docker', 0.2), (b'', b'')]
                cancelled = iter((False, True, True))
                observed = []
                inspections = 0

                def engine(*args, **_):
                    """在原入口第一次撤销后延迟创建合成容器。@param args Docker参数。@return 实际形状。"""
                    nonlocal inspections
                    self.assertTrue(json.loads(journal.read_text())['node_prefetch_cancelled'])
                    observed.append(args)
                    if args[0] == 'ps':
                        inspections += 1
                        return '' if late_creation and inspections == 1 else 'owned-id'
                    if args[0] == 'inspect':
                        return json.dumps([{'Name': '/flower-node-prefetch-' + operation['operation_id'],
                            'Image': 'verified-id', 'Id': 'owned-id', 'Config': {'Labels': {
                                'vibebench.node-prefetch-owner': operation['operation_id']}}}])
                    self.assertEqual(args, ('rm', '-f', 'owned-id'))
                    return ''

                with patch.object(host, 'verify_images', return_value={'control': {'Id': 'verified-id',
                        'Config': {'Labels': {'vibebench.node-image-prefetch': '1'}}}}), \
                        patch('system_update_host.subprocess.Popen', return_value=process) as spawn, \
                        patch('system_update_host.docker', side_effect=engine):
                    host.prefetch_nodes(operation, {'selection': {}}, lambda: atomic_json(journal, operation),
                        lambda: next(cancelled, True))
                self.assertEqual(operation['cluster_nodes']['phase'], 'cancelled')
                self.assertTrue(any(args[0] == 'rm' for args in observed))
                self.assertTrue(all(call.kwargs.get('timeout') == 0.2 for call in process.communicate.call_args_list))
                self.assertIn(f'type=bind,src={journal.parent},dst=/operation,readonly', spawn.call_args.args[0])

    def test_node_prefetch_self_exit_between_listing_inspection_and_removal(self) -> None:
        """维护容器自动退出的正常竞态在原ID消失后按已清理收口。@return 无。"""
        for boundary in ('inspect', 'remove'):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                host = HostDeployment({'state_root': str(root), 'data_root': str(root / 'data'),
                    'env_file': str(root / 'env'), 'deployment': 'test'})
                operation = {'operation_id': str(uuid.uuid4()), 'node_prefetch_image': 'verified-id'}
                item = {'Name': '/flower-node-prefetch-' + operation['operation_id'], 'Image': 'verified-id',
                    'Id': 'owned-id', 'Config': {'Labels': {'vibebench.node-prefetch-owner': operation['operation_id']}}}
                replies = ['owned-id', RuntimeError('Docker动作失败'), ''] if boundary == 'inspect' else [
                    'owned-id', json.dumps([item]), RuntimeError('Docker动作失败'), '']
                with patch('system_update_host.docker', side_effect=replies):
                    host.cancel_node_prefetch(operation, lambda: None)
                self.assertTrue(operation['node_prefetch_cancelled'])


    def test_cutover_negotiates_generation_cancel_without_discarding_old_tools(self) -> None:
        """首升只取消旧非保护轮，新协议同时收口当前生成，回执始终保全。@return 无。"""
        for upgraded in (False, True):
            with self.subTest(upgraded=upgraded):
                host = object.__new__(HostDeployment)
                operation = {'operation_id': 'synthetic-operation', 'epoch': 'synthetic-epoch',
                             'fast_transition': upgraded, 'rolling_accounts': True}
                status = {'phase': 'blocked', 'operation_id': operation['operation_id'], 'epoch': operation['epoch'],
                          'inference_cutover': True, 'tui_receipt_cutover': True, 'tui_tool_pending': True}
                if upgraded:
                    status['tui_inference_cutover'] = True
                calls = []

                def request(service, path, body=None, **kwargs):
                    calls.append((path, body))
                    return status if path.endswith('/status') else {**body, 'accepted': True}

                host.request = request
                self.assertEqual(host.cancel_inference(operation), upgraded)
                self.assertEqual(len(calls), 2)
                self.assertTrue(calls[1][1]['preserve_tui'])
                self.assertEqual(calls[1][1].get('cancel_tui_inference', False), upgraded)

    def test_cutover_rejects_changed_generation_cancel_acknowledgment(self) -> None:
        """原操作的取消回执语义发生变化时，保留维护门禁并明确失败。@return 无。"""
        host = object.__new__(HostDeployment)
        operation = {'operation_id': 'synthetic-operation', 'epoch': 'synthetic-epoch',
                     'fast_transition': True, 'rolling_accounts': True}
        status = {'phase': 'blocked', 'operation_id': operation['operation_id'], 'epoch': operation['epoch'],
                  'inference_cutover': True, 'tui_receipt_cutover': True, 'tui_inference_cutover': True}
        host.request = lambda service, path, body=None, **kwargs: (status if path.endswith('/status') else
            {**body, 'accepted': True, 'cancel_tui_inference': False})
        with self.assertRaisesRegex(ValueError, '取消回执归属'):
            host.cancel_inference(operation)

    def test_kernel_rollout_uses_physical_sender_state_and_central_mount(self) -> None:
        """环境快照缺角色时仍按本机容器判断。@return 无。"""
        host = HostDeployment({'state_root': '/fixture/update', 'data_root': '/fixture/data',
            'env_file': '/fixture/v3.env', 'deployment': 'test'})
        central = host.data / 'bench' / TUI_KERNEL_DIRECTORY
        original_image, target_image = ('sha256:' + value * 64 for value in ('1', '2'))
        plan = {'request': {'target_image': target_image}}

        def sender(key, image, source):
            labels = {'vibebench.product': 'v3', 'vibebench.deployment': 'test',
                'vibebench.role': 'account-sender', 'vibebench.environment': key * 32}
            return {'Id': key * 64, 'Image': image, 'Config': {'Labels': labels},
                'State': {'Running': True, 'Restarting': False, 'Pid': 100},
                'Mounts': [{'Source': str(source), 'Destination': TUI_KERNEL_MOUNT}] if source else []}

        original = sender('a', original_image, central)
        roles = [original, sender('b', target_image, central),
            sender('c', original_image, Path('/remote/data') / TUI_KERNEL_DIRECTORY),
            sender('d', original_image, None)]
        ids = '\n'.join(role['Id'] for role in roles)
        with patch.object(host, '_runtime_snapshot', return_value={'blockers': ['环境仍在维护'], 'environments': []}), \
                patch('system_update_host.docker', side_effect=[ids, json.dumps(roles)]) as docker:
            self.assertEqual(host.tui_kernel_rollout_blockers(plan), ['a' * 32])
            self.assertIn('--filter=label=vibebench.role=account-sender', docker.call_args_list[0].args)
        original['State'].update(Running=False, Restarting=True, Pid=0)
        with patch('system_update_host.docker', side_effect=[ids, json.dumps(roles)]):
            self.assertEqual(host.tui_kernel_rollout_blockers(plan), ['a' * 32])
        original['State']['Restarting'] = False
        with patch('system_update_host.docker', side_effect=[ids, json.dumps(roles)]):
            self.assertEqual(host.tui_kernel_rollout_blockers(plan), [])
        with patch('system_update_host.docker', side_effect=[ids, json.dumps(roles[1:])]):
            with self.assertRaisesRegex(ValueError, '容器状态待核对'):
                host.tui_kernel_rollout_blockers(plan)

    def test_legacy_retry_archives_only_a_restored_node_job(self) -> None:
        """旧编排服务重试前归档原终态，未恢复的记录留给原操作。@return 无。"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            host = HostDeployment({'state_root': str(root), 'data_root': str(root / 'data'),
                'env_file': str(root / 'v3.env'), 'deployment': 'test'})
            old_id, epoch, new_id = (str(uuid.uuid4()) for _ in range(3))
            node_key, job_id = 'a' * 32, 'b' * 32
            previous = root / 'operations' / old_id / 'operation.json'
            journal = host.data / 'bench/cluster-private' / node_key / 'maintenance/current.json'
            job = {'node_id': 2, 'node_key': node_key, 'job_id': job_id, 'old_release': 'ci-1-1',
                'platform_operation': old_id, 'platform_epoch': epoch, 'phase': 'platform_restored'}
            prior = {'operation_id': old_id, 'phase': 'restored', 'epoch': epoch,
                'cluster_nodes': {'nodes': [{'node_id': 2, 'node_key': node_key,
                    'job_id': job_id, 'phase': 'platform_restored'}]}}
            operation = {'operation_id': new_id, 'before': {'nodes': [{'id': 2, 'node_key': node_key,
                'kind': 'ssh', 'preparation': {'state': 'prepared', 'release': 'ci-1-1'}}]}}
            atomic_json(journal, job)
            atomic_json(previous, {**prior, 'phase': 'reconcile'})
            with self.assertRaisesRegex(ValueError, '恢复归属需要核对'):
                host._archive_restored_node_jobs(operation)
            raw = journal.read_bytes()
            atomic_json(previous, prior)
            host._archive_restored_node_jobs(operation)
            self.assertFalse(journal.exists())
            self.assertEqual(journal.with_name(job_id + '.json').read_bytes(), raw)
            host._archive_restored_node_jobs(operation)

    def test_control_probe_retains_independent_http_and_connection_failures(self) -> None:
        """网关错误不能遮住调度器超时，原始响应正文保持私有。@return 无。"""
        host = HostDeployment({'state_root': '/test', 'data_root': '/test/data',
            'env_file': '/test/v3.env', 'deployment': 'test'})
        failure = HTTPError('http://127.0.0.1', 503, 'private-body', {}, io.BytesIO(b'private-body'))
        with patch.object(host, 'request', side_effect=[failure, URLError(TimeoutError())]) as request, \
                patch('system_update_host.time.monotonic', side_effect=[0.0, 0.1, 0.2, 0.3, 0.9, 1.0, 1.0]), \
                patch('system_update_host.time.sleep'):
            with self.assertRaises(ControlHealthTimeout) as failure:
                host.wait_controls(1.0)
            recorded = failure.exception.probes
            self.assertEqual(recorded['gateway']['state'], 'http_error')
            self.assertEqual(recorded['gateway']['http_status'], 503)
            self.assertEqual(recorded['orchestrator']['state'], 'timeout')
            self.assertNotIn('private-body', str(recorded))
            self.assertEqual([call.args[0] for call in request.call_args_list], ['gateway', 'orchestrator'])
            self.assertAlmostEqual(request.call_args.kwargs['timeout'], 0.7)

    def test_interrupted_project_preparation_stops_only_its_worker(self) -> None:
        """准备超时仅停止本候选容器，保留原版且没有发布回执。@return 无。"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            host = HostDeployment({'state_root': str(root), 'data_root': str(root / 'data'),
                'env_file': str(root / 'v3.env'), 'deployment': 'test'})
            binding = {'deployment': 'test', 'release': 'ci-12-1', 'source': '/repo/project_library'}
            name = 'test-project-library-ci-12-1'
            containers = [{'Name': '/' + name, 'Image': 'candidate-image', 'Id': 'owned',
                'Config': {'Labels': {'vibebench.project-library-owner': name}}},
                {'Name': '/foreign', 'Image': 'candidate-image', 'Id': 'foreign',
                    'Config': {'Labels': {'vibebench.project-library-owner': name}}}]
            with patch.object(host, 'values'), patch('system_update_host.docker', side_effect=[
                    '', subprocess.TimeoutExpired(['docker', 'run'], 1800), 'owned foreign', json.dumps(containers), '']) as docker:
                with self.assertRaisesRegex(TimeoutError, '候选项目库准备超时'):
                    host._prepare_project_library(binding, 'candidate-image')
            self.assertEqual(docker.call_args.args, ('stop', 'owned'))
            self.assertFalse((host.root / 'socket/project-library-ci-12-1.json').exists())

    def test_preparation_rebinds_only_matching_installed_project_library_evidence(self) -> None:
        """候选经实际准备入口承接已冻结内容。原回执或校验身份变化时走完整准备。"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            host = HostDeployment({'state_root': str(root), 'data_root': str(root / 'data'),
                'env_file': str(root / 'v3.env'), 'deployment': 'test'})
            source = '/repo/project_library'
            previous = {'release': 'ci-11-1', 'reference': 'previous', 'config_digest': 'sha256:' + 'a' * 64}
            candidate = {'release': 'ci-12-1', 'reference': 'candidate', 'config_digest': 'sha256:' + 'b' * 64,
                'unpacked_bytes': 1}
            fingerprint = 'c' * 64
            digest = 'd' * 64
            library = host.data / 'bench/project-library/releases' / digest
            catalog = library / 'catalog.json'
            atomic_json(catalog, {'schema': 3, 'projects': []})
            identity = library.stat()
            entry = {'source': source, 'digest': digest, 'device': identity.st_dev, 'inode': identity.st_ino,
                'catalog': hashlib.sha256(catalog.read_bytes()).hexdigest(), 'projects': {}, 'environments': {}}
            binding = {'deployment': 'test', 'release': previous['release'], 'source': source,
                'image_digest': previous['config_digest'], 'reference': previous['reference']}
            old = host.root / 'socket' / project_library_receipt_name(previous['release'])
            new = host.root / 'socket' / project_library_receipt_name(candidate['release'])
            old_receipt = {'binding': binding, 'fingerprint': fingerprint, 'entry': entry}
            atomic_json(old, old_receipt)
            before = old.read_bytes()
            images = {'control': {'Id': 'new-image', 'Config': {'Labels': {
                'vibebench.project-library-prepare': '1', PROJECT_LIBRARY_FINGERPRINT: fingerprint}}},
                'account': {'Id': 'account-image'}}
            selection = {'control': candidate, 'account': {'unpacked_bytes': 1}}
            with (patch.object(host, 'values'), patch.object(host, 'verify_images', return_value=images),
                    patch.object(host, '_verify_build_manifests'), patch.object(host, '_verify_tui_kernel'),
                    patch('system_update_host.docker') as docker):
                host.prepare({'bundle': {'size': 1}}, selection, root, original_control=previous)
                docker.assert_not_called()
            actual = json.loads(new.read_bytes())
            self.assertEqual(actual['binding']['image_digest'], candidate['config_digest'])
            self.assertEqual(actual['binding']['release'], candidate['release'])
            self.assertEqual(actual['entry'], entry)
            self.assertEqual(old.read_bytes(), before)
            for changed in ({**old_receipt, 'fingerprint': 'e' * 64},
                    {**old_receipt, 'binding': {**binding, 'image_digest': 'other-image'}},
                    {**old_receipt, 'entry': {**entry, 'inode': identity.st_ino + 1}}):
                new.unlink()
                atomic_json(old, changed)
                with patch.object(host, 'values'), patch('system_update_host.docker', side_effect=['', json.dumps(entry)]) as docker:
                    host._prepare_project_library(actual['binding'], 'new-image', fingerprint=fingerprint,
                        original_control=previous)
                    self.assertEqual(docker.call_args.args[0], 'run')
                    self.assertEqual(json.loads(new.read_bytes()), actual)

    def test_identical_verified_database_plan_completes_without_migration_containers(self) -> None:
        """回退目录轮换时复用已验收迁移，同计划的实库变化仍调用原入口。"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = HostDeployment({'state_root': str(root), 'data_root': str(root / 'data'),
                'env_file': str(root / 'v3.env'), 'deployment': 'test'})
            identifier, epoch = str(uuid.uuid4()), str(uuid.uuid4())
            folder = root / 'operations' / identifier / 'database-snapshot'
            folder.mkdir(parents=True)
            plan = {'databases': {}}
            schemas, contracts = {}, {}
            for name in ('bench', 'gateway'):
                row = (name + '.baseline.1', 1, 'a' * 64)
                contracts[name] = 'b' * 64
                plan['databases'][name] = {'version': 1, 'contract': contracts[name],
                    'steps': [dict(zip(('id', 'version', 'checksum'), row))]}
                with closing(sqlite3.connect(folder / (name + '.sqlite'))) as database, database:
                    database.execute('CREATE TABLE system_schema_migrations(migration_id TEXT, version INTEGER, checksum TEXT)')
                    database.execute('INSERT INTO system_schema_migrations VALUES(?,?,?)', row)
                    schemas[name] = _database_schema_sha256(database)
            release = {'migrations': {'plan': {'sha256': 'c' * 64}},
                'data_compatibility': {name: {'contract': value, 'rollback_compatible': [value]} for name, value in contracts.items()}}
            evidence = {'database_schema': schemas, 'data_contracts': contracts}
            operation = {'action': 'install', 'operation_id': identifier, 'epoch': epoch,
                'database_snapshot': {'state': 'verified'}, 'target_release': 'system-ci-2-1',
                'original': {'release': copy.deepcopy(release), 'data_versions': evidence},
                'selected': {'release': copy.deepcopy(release), 'selection': {'control': {'release': 'ci-2-1'}}},
                'database_frozen_sources': {'bench': {'device': 1, 'inode': 2, 'size': 3, 'modified_ns': 4, 'changed_ns': 5}}}
            operation['original']['release']['data_compatibility']['gateway']['rollback_compatible'].append('f' * 64)
            gate = {'phase': 'blocked', 'operation_id': identifier, 'epoch': epoch}
            save = Mock()
            with (patch('system_update_host.read_gate', return_value=gate),
                    patch.object(host, 'verify_images', side_effect=AssertionError('同计划不应启动离线迁移')) as verify,
                    patch('system_update_host.docker') as docker):
                host.migrate_databases(operation, plan, save)
                verify.assert_not_called()
                docker.assert_not_called()
            self.assertEqual(operation['database_migrations'], {
                name: {'state': 'completed', 'target_version': 1} for name in plan['databases']})
            self.assertEqual(json.loads((host.gate / STARTUP_DATABASE_RECORD).read_bytes()), {
                'binding': {'operation_id': identifier, 'epoch': epoch, 'target_release': 'system-ci-2-1',
                    'control_release': 'ci-2-1'},
                'databases': operation['database_frozen_sources']})
            save.assert_called_once()

            for changed in ('old installation', 'different plan', 'different contract', 'different ledger', 'schema drift'):
                candidate = copy.deepcopy(operation)
                with self.subTest(changed=changed), patch.object(host, 'verify_images', side_effect=RuntimeError('离线迁移路径')) as verify:
                    if changed == 'old installation':
                        candidate['original'].pop('data_versions')
                    elif changed == 'different plan':
                        candidate['selected']['release']['migrations']['plan']['sha256'] = 'd' * 64
                    elif changed == 'different contract':
                        candidate['selected']['release']['data_compatibility']['gateway']['contract'] = 'e' * 64
                    else:
                        with closing(sqlite3.connect(folder / 'gateway.sqlite')) as database, database:
                            if changed == 'different ledger':
                                database.execute("UPDATE system_schema_migrations SET checksum='different'")
                            else:
                                database.execute('UPDATE system_schema_migrations SET checksum=?', ('a' * 64,))
                                database.execute('CREATE TABLE unexpected(value TEXT)')
                    with self.assertRaisesRegex(RuntimeError, '离线迁移路径'):
                        host.migrate_databases(candidate, plan, save)
                    verify.assert_called_once()

    def test_candidate_configuration_is_prepared_once_before_stop(self) -> None:
        """先保存候选再固化原版，随后复用完整配置并拒绝外部变化。@return 无。"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = HostDeployment({'state_root': temporary, 'data_root': str(root / 'data'),
                'env_file': str(root / 'original.env'), 'deployment': 'test'})
            original, candidate = 'V3_RELEASE=ci-1-1\n', 'V3_RELEASE=ci-2-1\n'
            atomic_text(host.env, original)
            identifier = str(uuid.uuid4())
            operation = {'operation_id': identifier, 'before': {
                'env_sha256': hashlib.sha256(original.encode()).hexdigest(), 'controls': {}}}
            selected = {'selection': {'control': {'reference': 'synthetic-control'}}}
            folder = root / 'operations' / identifier
            folder.mkdir(mode=0o700, parents=True)
            with (patch.object(host, '_candidate_configuration', return_value=candidate) as render,
                    patch.object(host, 'controls', return_value={})):
                host.prepare_switch(operation, selected)
                self.assertEqual((folder / 'candidate.env').read_text(), candidate)
                self.assertFalse((folder / 'before.env').exists())
                self.assertEqual(host._stage_selection(operation, selected), candidate)
                self.assertEqual((folder / 'before.env').read_text(), original)
                render.assert_called_once()
                atomic_text(folder / 'candidate.env', 'changed')
                with self.assertRaisesRegex(ValueError, '候选部署配置已变化'):
                    host._stage_selection(operation, selected)

    def test_install_reuses_prepared_configuration_or_renders_current_environment(self) -> None:
        """准备回执只在原配置和候选文件摘要相符时复用。@return 无。"""
        for change in ('unchanged', 'environment', 'candidate', 'missing'):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                host = HostDeployment({'state_root': temporary, 'data_root': str(root / 'data'),
                    'env_file': str(root / 'original.env'), 'deployment': 'test'})
                original, candidate = 'V3_RELEASE=ci-1-1\n', 'V3_RELEASE=ci-2-1\n'
                atomic_text(host.env, original)
                (root / 'operations').mkdir()
                prepared_id = str(uuid.uuid4())
                prepare = {'operation_id': prepared_id}
                install = {'operation_id': str(uuid.uuid4()), 'request': {'prepared_operation_id': prepared_id}}
                selected = {'selection': {'control': {'reference': 'synthetic-control'}}}
                with (patch.object(host, '_candidate_configuration', return_value=candidate) as render,
                        patch.object(host, 'controls', return_value={})):
                    host.prepare_switch(prepare, selected)
                    install['prepared_configuration'] = prepare['candidate_configuration']
                    prepared = root / 'operations' / prepared_id / 'candidate.env'
                    if change == 'environment':
                        original += 'UNRELATED_SETTING=present\n'
                        candidate += 'UNRELATED_SETTING=present\n'
                        atomic_text(host.env, original)
                        render.return_value = candidate
                    elif change == 'candidate':
                        atomic_text(prepared, 'changed')
                    elif change == 'missing':
                        prepared.unlink()
                    install['before'] = {'env_sha256': hashlib.sha256(original.encode()).hexdigest(), 'controls': {}}
                    host.prepare_switch(install, selected)
                    self.assertEqual(render.call_count, 1 if change == 'unchanged' else 2)
                    if prepared.exists():
                        prepared.unlink()
                    self.assertEqual(host._stage_selection(install, selected), candidate)
                    self.assertEqual((root / 'operations' / install['operation_id'] / 'before.env').read_text(), original)
                    self.assertEqual(host.env.read_text(), original)

    def test_candidate_gateway_dependency_requires_verified_image_capability(self) -> None:
        """新旧候选配置分别保留正确的网关启动依赖。@return 无。"""
        host = HostDeployment({'state_root': '/test', 'data_root': '/test/data',
            'env_file': '/test/v3.env', 'deployment': 'test'})
        selection = {'selection': {role: {'reference': 'fixture/' + role + ':ci-2-1',
            'release': 'ci-2-1', 'config_digest': 'sha256:' + 'a' * 64} for role in ('control', 'account')},
            'release': {'release': 'system-ci-2-1', 'build_manifests': {'control': {'name': 'v3.json'}}}}
        for labels, expected in (({}, 'service_healthy'),
                ({'vibebench.orchestrator-gateway-wait': '1'}, 'service_started')):
            with self.subTest(labels=labels), patch('system_update_host._local_image_matches', return_value=True):
                candidate = host._candidate_configuration(b'V3_ORCHESTRATOR_GATEWAY_DEPENDENCY=other\n',
                    selection, {'Config': {'Labels': labels}})
                self.assertEqual([line for line in candidate.splitlines()
                    if line.startswith('V3_ORCHESTRATOR_GATEWAY_DEPENDENCY=')],
                    ['V3_ORCHESTRATOR_GATEWAY_DEPENDENCY=' + expected])

    def test_control_discovery_only_inspects_control_containers(self) -> None:
        """中央就绪轮询与切换只检查两个控制实例的详细信息。@return 无。"""
        host = HostDeployment({'state_root': '/test', 'data_root': '/test/data',
            'env_file': '/test/v3.env', 'deployment': 'test'})
        objects = [{'Id': identifier, 'Config': {'Labels': {'vibebench.role': role}},
            'Mounts': [{'Source': '/test/data/' + folder, 'Destination': '/data'}]}
            for identifier, role, folder in [('a', 'gateway', 'gateway'), ('b', 'orchestrator', 'bench')]]
        accounts = '\n'.join(f'account-{index} account-sender' for index in range(20))
        with patch('system_update_host.docker',
                side_effect=[f'a gateway\nb orchestrator\n{accounts}', json.dumps(objects)]) as docker:
            self.assertEqual(set(host.controls()), {'gateway', 'orchestrator'})
            self.assertEqual(docker.call_args.args, ('inspect', 'a', 'b'))

    def test_control_probe_retains_http_status_for_invalid_json(self) -> None:
        """无效响应仍显示真实 HTTP 状态，下一次探测可成功。@return 无。"""
        host = HostDeployment({'state_root': '/test', 'data_root': '/test/data',
            'env_file': '/test/v3.env', 'deployment': 'test'})

        def reply(role, path, body=None, *, timeout, on_status):
            on_status(200)
            if role == 'orchestrator' and host.request.call_count == 2:
                raise ValueError('无效 JSON')
            return {'scope': 'control' if body and body.get('control_only') else 'central'}

        with patch.object(host, 'request', side_effect=reply), \
                patch('system_update_host.time.monotonic', side_effect=[0.0, 0.1, 0.2, 0.3, 0.9, 1.0, 1.0]), \
                patch('system_update_host.time.sleep'):
            with self.assertRaises(ControlHealthTimeout) as failure:
                host.wait_controls(1.0, central_only=True)
            self.assertEqual(failure.exception.probes['orchestrator']['state'], 'invalid_response')
            self.assertEqual(failure.exception.probes['orchestrator']['http_status'], 200)
        with patch.object(host, 'request', side_effect=reply) as request, patch('system_update_host.time.sleep'), \
                patch('system_update_host.time.monotonic', return_value=0.0):
            result = host.wait_controls(1.0, central_only=True)
            self.assertEqual(result['orchestrator']['state'], 'ready')
            self.assertEqual(result['orchestrator']['attempts'], 2)
            self.assertEqual(request.call_args.args[2], {'central_only': True})
            self.assertEqual(host.wait_controls(1.0, central_only=True, control_only=True)['orchestrator']['attempts'], 1)
            self.assertEqual(request.call_args.args[2], {'central_only': True, 'control_only': True})

    def test_lost_node_freeze_reply_leaves_recoverable_intent(self) -> None:
        """节点已受理冻结后断开 HTTP；换宿主实例能按磁盘意图释放同一节点。@return 无。"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            policy = {'state_root': str(root), 'data_root': str(root / 'data'),
                'env_file': str(root / 'env'), 'deployment': 'test'}
            host = HostDeployment(policy)
            host.gate.mkdir()
            peer = {'id': 2, 'node_key': 'b' * 32, 'config_sha256': 'c' * 64}
            op = {'operation_id': str(uuid.uuid4()), 'epoch': str(uuid.uuid4()), 'revision': str(uuid.uuid4()),
                'created_at': '2026-11-28T00:00:00Z', 'target': {'release': 'system-ci-2-1'},
                'before': {'stopped_gate_nodes': [peer]}}
            atomic_json(host.gate / 'admission.json', {'schema_version': 1, 'deployment': 'test',
                'phase': 'idle', 'operation_id': None, 'target_release': None, 'epoch': str(uuid.uuid4()),
                'revision': str(uuid.uuid4()), 'created_at': op['created_at']})
            host.block(op)
            gate = {**read_gate(host.gate, 'test'), 'active': 0}
            journal = root / 'operation.json'
            observed = []

            class PeerHandler(BaseHTTPRequestHandler):
                """模拟已执行远端动作、尚未返回确认时连接断开。"""

                def do_POST(self):
                    """按真实 HTTP 接收原操作并只在释放时回复。@return 无。"""
                    body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    observed.append((body, json.loads(journal.read_text())['stopped_gate_intents']))
                    if body['action'] == 'freeze':
                        self.close_connection = True
                        return
                    payload = json.dumps({'operation_id': body['operation_id'], 'epoch': body['epoch'],
                        'node_key': body['peer']['node_key'], 'done': True}).encode()
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(payload)

                def log_message(self, *args):
                    """省略本地夹具访问日志。@param args 请求摘要。@return 无。"""

            server = ThreadingHTTPServer(('127.0.0.1', 0), PeerHandler)
            server.timeout = 5

            def request(service, path, body):
                self.assertEqual((service, path), ('orchestrator', '/internal/v3/system-updates/stopped-node-gate'))
                worker = Thread(target=server.handle_request)
                worker.start()
                try:
                    with urlopen(Request(f'http://127.0.0.1:{server.server_port}{path}',
                            data=json.dumps(body).encode()), timeout=5) as response:
                        return json.load(response)
                finally:
                    worker.join(5)

            with server, patch.object(host, '_cutover_status', return_value={**gate, 'tui_tool_pending': False}), \
                    patch.object(host, '_runtime_snapshot', return_value=gate), patch.object(host, 'request', request):
                with self.assertRaises(RemoteDisconnected):
                    host.freeze_stopped_nodes(op, lambda: atomic_json(journal, op))
                self.assertEqual(read_gate(host.gate, 'test')['phase'], 'blocked')
                restarted = HostDeployment(policy)
                with patch.object(restarted, 'request', request):
                    restarted.release(json.loads(journal.read_text()))
            self.assertEqual([(body['action'], body['epoch'], peers) for body, peers in observed],
                [('freeze', op['epoch'], [peer]), ('release', op['epoch'], [peer])])
            self.assertEqual(read_gate(host.gate, 'test')['phase'], 'idle')

    def test_fast_abandon_reopens_gate_without_rolling_back_independent_node(self) -> None:
        """节点预取中，快速取消恢复中央门禁，旧版仍按原账本回退。@return 无。"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            host = HostDeployment({'state_root': str(root), 'data_root': str(root / 'data'),
                'env_file': str(root / 'v3.env'), 'deployment': 'test'})
            host.gate.mkdir()
            atomic_text(host.env, 'synthetic=1\n')
            controls = {'gateway': {'Id': 'original', 'Image': 'trusted', 'State': {'Status': 'running'}}}
            operation = {'operation_id': str(uuid.uuid4()), 'epoch': str(uuid.uuid4()),
                'revision': str(uuid.uuid4()), 'created_at': '2026-11-20T00:00:00Z',
                'target': {'release': 'system-ci-125-1'}, 'before': {
                    'env_sha256': hashlib.sha256(host.env.read_bytes()).hexdigest(),
                    'controls': {'gateway': {'id': 'original', 'image_id': 'trusted'}}, 'nodes': [{'id': 1}]}}
            atomic_json(host.gate / 'admission.json', {'schema_version': 1, 'deployment': 'test',
                'phase': 'idle', 'epoch': operation['epoch'], 'operation_id': None, 'target_release': None,
                'revision': operation['revision'], 'created_at': operation['created_at']})
            with patch.object(host, 'controls', return_value=controls), patch.object(host, 'request') as request:
                host.block(operation)
                host.abandon({**operation, 'fast_transition': True})
                self.assertEqual(read_gate(host.gate, 'test')['phase'], 'idle')
                request.assert_not_called()
                host.block(operation)
                host.abandon(operation)
                self.assertEqual(read_gate(host.gate, 'test')['phase'], 'idle')
                self.assertEqual(request.call_args.args[2]['action'], 'rollback')

    def test_capture_retries_blocked_partial_snapshot_before_freezing_role_sources(self) -> None:
        """只读竞争后的完整证明才进入冻结记录，持续未知时拒绝冻结。@return None。"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            host = HostDeployment({'state_root': str(root), 'data_root': str(root / 'data'),
                'env_file': str(root / 'v3.env'), 'deployment': 'test'})
            atomic_text(host.env, 'synthetic=1\n')
            controls = {role: {'Id': role, 'Image': 'trusted-image'} for role in ('gateway', 'orchestrator')}
            partial = {'phase': 'blocked', 'ready': False, 'environments': [{'environment_id': 'synthetic'}]}
            complete = {'phase': 'blocked', 'ready': True, 'environments': [{'environment_id': 'synthetic',
                'roles': {'network': {'image_id': 'original-image'}}}]}
            current = {'selection': {'control': {'config_digest': 'trusted-image'}}}
            with patch.object(host, 'values'), patch.object(host, 'controls', return_value=controls), \
                    patch.object(host, 'verify_images', return_value={'control': {'Id': 'trusted-image'}}), \
                    patch('system_update_host._container_image_matches', return_value=True), \
                    patch.object(host, 'metadata', return_value={'protected': True}) as metadata, \
                    patch.object(host, 'request', side_effect=[partial, complete]) as request, \
                    patch('system_update_host.time.sleep'):
                frozen = host.capture(current)
                self.assertEqual(frozen['environments'][0]['roles']['network']['image_id'], 'original-image')
                self.assertEqual(request.call_count, 2)
                metadata.assert_called_once()
            with patch.object(host, 'values'), patch.object(host, 'controls', return_value=controls), \
                    patch.object(host, 'verify_images', return_value={'control': {'Id': 'trusted-image'}}), \
                    patch('system_update_host._container_image_matches', return_value=True), \
                    patch.object(host, 'metadata') as metadata, patch.object(host, 'request', return_value=partial), \
                    patch('system_update_host.time.monotonic', side_effect=[0, 6]):
                with self.assertRaisesRegex(ValueError, '冻结快照'):
                    host.capture(current)
                metadata.assert_not_called()

    def test_stop_controls_stops_both_containers_in_parallel(self) -> None:
        """用双人 Barrier 证明双控制容器真并发停止，且单边失败时另一路正常收口后透出异常。@return None。"""
        from threading import Barrier
        host = HostDeployment({'state_root': '/test', 'data_root': '/test/data',
            'env_file': '/test/v3.env', 'deployment': 'test'})
        controls = {
            'orchestrator': {'Id': 'orch-1', 'State': {'Running': True}},
            'gateway': {'Id': 'gw-1', 'State': {'Running': True}},
        }
        barrier = Barrier(2, timeout=1.0)
        entered = []

        def fake_docker(*args, **kwargs):
            entered.append(args)
            # 若退化为串行执行，此处将在 1 秒后直接抛出 BrokenBarrierError。
            barrier.wait()
            return ''

        with patch.object(host, 'controls', return_value=controls), \
                patch('system_update_host.docker', side_effect=fake_docker):
            host._stop_controls()
        self.assertEqual({args[3] for args in entered}, {'orch-1', 'gw-1'})

        # 单边失败时另一路仍完成停止，最后统一透出异常。
        completed = []
        fail_barrier = Barrier(2, timeout=1.0)

        def half_fail(*args, **kwargs):
            fail_barrier.wait()
            if args[3] == 'orch-1':
                raise RuntimeError('orch stop failed')
            completed.append(args[3])
            return ''

        with patch.object(host, 'controls', return_value=controls), \
                patch('system_update_host.docker', side_effect=half_fail), \
                self.assertRaisesRegex(RuntimeError, 'orch stop failed'):
            host._stop_controls()
        self.assertEqual(completed, ['gw-1'])

    def test_prefetch_nodes_parses_ndjson_stderr_and_emits_progress(self) -> None:
        """通过真实只读管道验证进程结束前即可实时解析 stderr NDJSON 进度并回调 emit。@return None。"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'data/bench').mkdir(parents=True)
            host = HostDeployment({'state_root': str(root), 'data_root': str(root / 'data'),
                'env_file': str(root / 'env'), 'deployment': 'test'})
            operation = {'operation_id': str(uuid.uuid4()), 'epoch': str(uuid.uuid4()),
                'target_release': 'system-ci-124-1', 'phase': 'prepared'}
            receipt = {'operation_id': operation['operation_id'], 'epoch': operation['epoch'],
                'target_release': operation['target_release'], 'nodes': [
                    {'node_id': 2, 'name': '德国', 'phase': 'prepared', 'running': False,
                     'preparation': {'state': 'prepared', 'phase': 'prefetched'}}]}
            r_fd, w_fd = os.pipe()
            emitted = []
            live_received = Event()

            def on_emit(step, level, msg):
                emitted.append((step, level, msg))
                if 'GHCR 增量拉取' in msg:
                    live_received.set()

            def fake_communicate(payload=None, timeout=None):
                with os.fdopen(w_fd, 'wb') as writer:
                    writer.write((json.dumps({'type': 'node_progress', 'node_id': 2, 'name': '德国', 'phase': 'starting'}) + '\n').encode())
                    writer.write((json.dumps({'type': 'node_progress', 'node_id': 2, 'name': '德国', 'role': 'control',
                        'phase': 'pulling', 'strategy': 'registry'}) + '\n').encode())
                    writer.flush()
                    # 断言在进程退出（communicate 返回）之前，实时读线程已经消费并派发进度事件。
                    self.assertTrue(live_received.wait(2.0), '进程结束前未实时收到 stderr 进度')
                    writer.write((json.dumps({'type': 'node_progress', 'node_id': 2, 'name': '德国', 'role': 'control',
                        'phase': 'ready', 'strategy': 'registry', 'duration_ms': 1250}) + '\n').encode())
                    writer.write((json.dumps({'type': 'node_progress', 'node_id': 2, 'name': '德国', 'phase': 'ready'}) + '\n').encode())
                    writer.flush()
                return json.dumps(receipt).encode(), None

            process = Mock(returncode=0)
            process.stderr = os.fdopen(r_fd, 'rb')
            process.__enter__ = Mock(return_value=process)
            process.__exit__ = Mock(return_value=False)
            process.communicate.side_effect = fake_communicate
            with patch.object(host, 'verify_images', return_value={'control': {'Id': 'verified-id',
                    'Config': {'Labels': {'vibebench.node-image-prefetch': '1'}}}}), \
                    patch('system_update_host.subprocess.Popen', return_value=process):
                host.prefetch_nodes(operation, {'selection': {}}, lambda: None, lambda: False, emit=on_emit)
            self.assertEqual(operation['cluster_nodes']['phase'], 'prefetched')
            self.assertEqual(len(emitted), 4)
            self.assertIn('GHCR 增量拉取', emitted[1][2])
            self.assertIn('1.2s', emitted[2][2])

    def test_prefetch_nodes_snapshots_wal_db_for_readonly_container_and_detects_drift(self) -> None:
        """WAL 模式 bench 库在预取前生成 DELETE 模式独立副本供只读容器读取，私钥目录仍直挂只读且能检出活库配置漂移。@return None。"""
        import sqlite3
        from contextlib import closing

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bench = root / 'data/bench'
            private_root = bench / 'cluster-private'
            private_root.mkdir(parents=True)
            (private_root / 'secret.key').write_text('synthetic-private-key', encoding='utf-8')
            db_path = bench / 'db.sqlite'
            with closing(sqlite3.connect(db_path)) as db:
                db.execute('PRAGMA journal_mode=WAL')
                db.execute(
                    'CREATE TABLE cluster_nodes('
                    'id INTEGER PRIMARY KEY, node_key TEXT, name TEXT, kind TEXT, enabled INTEGER, '
                    'revision INTEGER, config_json TEXT, preparation_json TEXT, deleted_at REAL)'
                )
                db.execute(
                    "INSERT INTO cluster_nodes VALUES(2, ?, 'main', 'ssh', 1, 5, '{\"host\":\"a\"}', '{}', NULL)",
                    ('a' * 32,),
                )
                db.execute(
                    "INSERT INTO cluster_nodes VALUES(4, ?, '德国', 'ssh', 1, 1, '{\"host\":\"b\"}', '{}', NULL)",
                    ('b' * 32,),
                )
                db.commit()

            host = HostDeployment({'state_root': str(root), 'data_root': str(root / 'data'),
                'env_file': str(root / 'env'), 'deployment': 'test'})
            operation = {'operation_id': str(uuid.uuid4()), 'epoch': str(uuid.uuid4()),
                'target_release': 'system-ci-124-1', 'phase': 'prepared'}
            receipt = {
                'operation_id': operation['operation_id'],
                'epoch': operation['epoch'],
                'target_release': operation['target_release'],
                'nodes': [
                    {'node_id': 2, 'name': 'main', 'phase': 'prepared', 'running': False,
                     'images': {'control': 'c1', 'account': 'a1'},
                     'preparation': {'state': 'prepared', 'phase': 'prefetched'}},
                    {'node_id': 4, 'name': '德国', 'phase': 'prepared', 'running': False,
                     'images': {'control': 'c1', 'account': 'a1'},
                     'preparation': {'state': 'prepared', 'phase': 'prefetched'}},
                ],
            }
            observed_staging: list[Path] = []
            observed_mounts: list[str] = []

            def fake_popen(command, **_kwargs):
                for idx, token in enumerate(command):
                    if token == '--mount' and idx + 1 < len(command):
                        observed_mounts.append(command[idx + 1])
                data_mount = next(m for m in observed_mounts if m.endswith(',dst=/data,readonly'))
                src = Path(data_mount.split('src=', 1)[1].split(',', 1)[0])
                observed_staging.append(src)
                self.assertNotEqual(src, bench)
                snap_db = src / 'db.sqlite'
                self.assertTrue(snap_db.is_file())
                # 确认副本已脱离 WAL 且不产生 -wal/-shm 伴生文件，纯只读挂载下可正常查询。
                self.assertFalse((src / 'db.sqlite-wal').exists())
                self.assertFalse((src / 'db.sqlite-shm').exists())
                # 确认私钥目录仅作挂载点存在，未向临时快照目录复制任何私钥文件。
                self.assertEqual(list((src / 'cluster-private').iterdir()), [])
                self.assertIn(f'type=bind,src={private_root},dst=/data/cluster-private,readonly', observed_mounts)
                with closing(sqlite3.connect(snap_db.as_uri() + '?mode=ro', uri=True)) as ro:
                    self.assertEqual(ro.execute('PRAGMA journal_mode').fetchone()[0].lower(), 'delete')
                    self.assertEqual(len(ro.execute('SELECT id FROM cluster_nodes').fetchall()), 2)

                # 模拟预取运行期间活库中节点 #2 的配置发生变更，验证宿主收口能检出漂移。
                with closing(sqlite3.connect(db_path)) as live:
                    live.execute('UPDATE cluster_nodes SET revision=6 WHERE id=2')
                    live.commit()

                proc = Mock(returncode=0)
                proc.stderr = None
                proc.__enter__ = Mock(return_value=proc)
                proc.__exit__ = Mock(return_value=False)
                proc.communicate.return_value = (json.dumps(receipt).encode(), b'')
                return proc

            with patch.object(host, 'verify_images', return_value={'control': {'Id': 'verified-id',
                    'Config': {'Labels': {'vibebench.node-image-prefetch': '1'}}}}), \
                    patch('system_update_host.subprocess.Popen', side_effect=fake_popen):
                host.prefetch_nodes(operation, {'selection': {}}, lambda: None, lambda: False)

            self.assertEqual(len(observed_staging), 1)
            self.assertFalse(observed_staging[0].exists(), '临时预取快照目录必须在收口后自动清理')
            self.assertEqual(operation['cluster_nodes']['phase'], 'partial')
            by_id = {item['node_id']: item for item in operation['cluster_nodes']['nodes']}
            self.assertEqual(by_id[2]['phase'], 'waiting')
            self.assertNotIn('images', by_id[2])
            self.assertEqual(by_id[2]['preparation']['reason'], '节点配置已变化，安装时重新准备')
            self.assertEqual(by_id[4]['phase'], 'prepared')
            self.assertEqual(by_id[4]['images'], {'control': 'c1', 'account': 'a1'})

    def test_control_capture_retries_local_lock_unknown_before_freezing(self) -> None:
        """控制快照全局就绪时仍等原账号维护锁收口，角色来源沿原预算冻结。@return 无。"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            host = HostDeployment({'state_root': str(root), 'data_root': str(root / 'data'),
                'env_file': str(root / 'v3.env'), 'deployment': 'test'})
            atomic_text(host.env, 'synthetic=1\n')
            controls = {role: {'Id': role, 'Image': 'trusted-image',
                'NetworkSettings': {'Networks': {}}} for role in ('gateway', 'orchestrator')}
            partial = {'scope': 'control', 'phase': 'blocked', 'ready': True, 'epoch': 'same', 'operation_id': 'same',
                'environments': [{'environment_id': 'synthetic', 'roles': {}, 'origin': None,
                    'blockers': ['环境正在维护，镜像归属待核对']}]}
            complete = {**partial, 'environments': [{'environment_id': 'synthetic', 'blockers': [],
                'roles': {'network': {'image_id': 'original-image'}}}]}
            gateway = {'phase': 'blocked', 'epoch': 'same', 'operation_id': 'same', 'active': 0}
            current = {'selection': {'control': {'config_digest': 'trusted-image'}}}
            with patch.object(host, 'values'), patch.object(host, 'controls', return_value=controls), \
                    patch.object(host, 'verify_images', return_value={'control': {'Id': 'trusted-image'}}), \
                    patch('system_update_host._container_image_matches', return_value=True), \
                    patch.object(host, 'metadata', return_value={}), \
                    patch.object(host, 'request', side_effect=[partial, complete, gateway]) as request, \
                    patch('system_update_host.time.sleep'):
                frozen = host.capture(current, True, control_only=True)
                self.assertEqual(frozen['environments'][0]['roles']['network']['image_id'], 'original-image')
                self.assertEqual(request.call_count, 3)
            with patch.object(host, 'values'), patch.object(host, 'controls', return_value=controls), \
                    patch.object(host, 'verify_images', return_value={'control': {'Id': 'trusted-image'}}), \
                    patch('system_update_host._container_image_matches', return_value=True), \
                    patch.object(host, 'metadata') as metadata, patch.object(host, 'request', return_value=partial), \
                    patch('system_update_host.time.monotonic', side_effect=[0, 6]):
                with self.assertRaisesRegex(ValueError, '冻结快照'):
                    host.capture(current, True, control_only=True)
                metadata.assert_not_called()

    def test_remote_agy_ownership_stops_platform_capture_and_cutover(self) -> None:
        """普通和快速更新沿原快照退出，保留原节点执行组件。@return 无。"""
        host = HostDeployment({'state_root': '/unused', 'data_root': '/unused-data',
            'env_file': '/unused-env', 'deployment': 'test'})
        controls = {'gateway': {'Image': 'trusted-image'}}
        current = {'selection': {'control': {'config_digest': 'trusted-image'}}}
        message = 'AGY 账号 #7 仍归属远程节点，请迁回本机后更新或回退平台'
        snapshot = {'agy_update_blockers': [message], 'environments': []}
        with patch.object(host, 'values'), patch.object(host, 'controls', return_value=controls), \
                patch.object(host, 'verify_images', return_value={'control': {'Id': 'trusted-image'}}), \
                patch('system_update_host._container_image_matches', return_value=True), \
                patch.object(host, 'metadata') as metadata, patch.object(host, '_runtime_snapshot', return_value=snapshot), \
                patch.object(host, 'request') as request:
            with self.assertRaisesRegex(ValueError, '迁回本机后更新或回退平台'):
                host.capture(current)
            with self.assertRaisesRegex(ValueError, '迁回本机后更新或回退平台'):
                host.drained({'rolling_accounts': True})
            metadata.assert_not_called()
            request.assert_not_called()

    def test_rollback_to_legacy_control_without_agy_node_sync_is_blocked(self) -> None:
        """存在活跃远程 AGY 账号时，回退到不支持远程原地同步的旧版控制镜像在切换前被拦截。@return 无。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bench = root / 'data/bench'
            bench.mkdir(parents=True)
            database = sqlite3.connect(bench / 'db.sqlite')
            try:
                database.executescript("""
                    CREATE TABLE cluster_nodes(id INTEGER PRIMARY KEY, kind TEXT NOT NULL);
                    CREATE TABLE agy_node_assignments(account_id INTEGER PRIMARY KEY, node_id INTEGER NOT NULL, phase TEXT NOT NULL);
                    INSERT INTO cluster_nodes(id, kind) VALUES (1, 'local'), (2, 'ssh');
                    INSERT INTO agy_node_assignments(account_id, node_id, phase) VALUES (26, 2, 'ready'), (27, 2, 'ready');
                """)
                database.commit()
            finally:
                database.close()
            host = HostDeployment({'state_root': str(root / 'state'), 'data_root': str(root / 'data'),
                'env_file': str(root / 'v3.env'), 'deployment': 'test'})
            selected = {'selection': {'control': {'reference': 'old:control'}}}
            legacy_image = {'control': {'Config': {'Labels': {}}}}
            supported_image = {'control': {'Config': {'Labels': {'vibebench.agy-node-sync': '1'}}}}
            with patch.object(host, 'verify_images', return_value=legacy_image), \
                    patch.object(host, '_stage_selection') as stage:
                with self.assertRaisesRegex(ValueError, 'AGY 账号 #26.*AGY 账号 #27.*不支持远程节点 AGY 原地同步'):
                    host.prepare_switch({'action': 'rollback'}, selected)
                stage.assert_not_called()
                host.prepare_switch({'action': 'prepare'}, selected)
                stage.assert_called_once()
            with patch.object(host, 'verify_images', return_value=supported_image), \
                    patch.object(host, '_stage_selection') as stage:
                host.prepare_switch({'action': 'rollback'}, selected)
                stage.assert_called_once()

    def test_environment_retry_only_replays_pre_action_quiescence_conflicts(self) -> None:
        """仅两种前置排空冲突可沿原请求重试，代次冲突与提交未知直接上抛。@return None。"""
        host = HostDeployment({'state_root': '/unused', 'data_root': '/unused-data',
            'env_file': '/unused-env', 'deployment': 'test'})
        body = {'generation': 7, 'operation_id': 'synthetic-operation'}
        for message in ('平台在途工作尚未排空', '其他环境仍有在途工作或未知证据', '环境身份或代次已经变化'):
            error = HTTPError('http://synthetic.invalid', 409, 'conflict', {},
                io.BytesIO(json.dumps({'detail': message}).encode()))
            with self.subTest(message=message), patch.object(host, 'request', side_effect=[error, {'state': 'ready'}]) as request, \
                    patch('system_update_host.time.sleep'):
                if message == '环境身份或代次已经变化':
                    with self.assertRaises(HTTPError):
                        host._environment_request(body)
                    self.assertEqual(request.call_count, 1)
                else:
                    self.assertEqual(host._environment_request(body), {'state': 'ready'})
                    self.assertEqual(request.call_count, 2)
                    self.assertTrue(all(call.args[2] is body for call in request.call_args_list))
        with patch.object(host, 'request', side_effect=TimeoutError('合成提交未知')) as request:
            with self.assertRaises(TimeoutError):
                host._environment_request(body)
            self.assertEqual(request.call_count, 1)

    def test_settled_requires_fresh_ready_proof_and_preserves_persistent_blocker(self) -> None:
        """短暂读取竞争后重验，持续阻塞到期限仍返回原阻塞证明。@return None。"""
        host = HostDeployment({'state_root': '/unused', 'data_root': '/unused-data',
            'env_file': '/unused-env', 'deployment': 'test'})
        blocked, ready = {'ready': False, 'blockers': ['合成占锁']}, {'ready': True, 'blockers': []}
        with patch.object(host, 'drained', side_effect=[blocked, ready]), patch('system_update_host.time.sleep'):
            self.assertIs(host._settled({}), ready)
        with patch.object(host, 'drained', return_value=blocked), patch('system_update_host.time.monotonic', side_effect=[0, 6]):
            self.assertIs(host._settled({}), blocked)

    def test_environment_update_preserves_blockers_before_any_rebuild(self) -> None:
        """账号重建前持久保存具体阻塞，错误详情可定位且角色操作保持关闭。:return: None。"""
        host = HostDeployment({'state_root': '/unused', 'data_root': '/unused-data',
            'env_file': '/unused-env', 'deployment': 'test'})
        current = {'environment_id': 'synthetic', 'origin': {'release': 'ci-old-1'},
            'roles': {'cli': {'state': 'running'}}}
        operation = {'original': {'selection': {'account': {}}}, 'before': {'environments': [current]}}
        selected = {'selection': {'account': {'release': 'ci-new-1'}}}
        evidence = {'ready': False, 'blockers': ['synthetic：持久执行登记尚未收口'], 'environments': [current]}
        saved = []
        with patch('system_update_host.account_rebuild_required', return_value=True), \
                patch.object(host, '_settled', return_value=evidence), \
                patch.object(host, '_environment_request') as request, patch.object(host, 'environment_cpu') as cpu:
            with self.assertRaisesRegex(ValueError, 'synthetic：持久执行登记尚未收口'):
                host.update_environments(operation, selected, lambda: saved.append(list(operation['blockers'])))
        self.assertEqual([evidence['blockers']], saved)
        self.assertEqual(evidence['blockers'], operation['blockers'])
        request.assert_not_called()
        cpu.assert_not_called()

    def test_failed_new_package_recovery_retires_only_persisted_environment_intents(self) -> None:
        """失败恢复先由候选程序收口已登记环境，完成回执阻止重复重建。@return None。"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            host = HostDeployment({'state_root': str(root), 'data_root': str(root / 'data'),
                'env_file': str(root / 'v3.env'), 'deployment': 'test'})
            operation = {'operation_id': 'synthetic-operation', 'epoch': 'synthetic-epoch',
                'original': {'selection': {'account': {'release': 'ci-1-1',
                    'reference': 'ghcr.io/silentflower/vibebench-v3-account:v3-ci-1-1'}}},
                'selected': {'selection': {'account': {'release': 'ci-2-1',
                    'reference': 'ghcr.io/silentflower/flower2api-account:v3-ci-2-1'}}},
                'environment_intents': {'synthetic': {'generation': 7, 'allowed_image_ids': ['old-image', 'new-image']}}}
            atomic_text(root / 'operations/synthetic-operation/candidate.env', 'synthetic=1\n')
            evidence = {'environments': [{'environment_id': 'synthetic', 'generation': 8},
                {'environment_id': 'unrelated', 'generation': 10}]}
            with patch.object(host, '_stop_controls'), patch.object(host, '_retire_legacy_controls'), \
                    patch.object(host, '_compose'), patch.object(host, '_connect_legacy_environments'), \
                    patch.object(host, 'wait_controls'), patch.object(host, 'request',
                        side_effect=[evidence, {'state': 'stopped'}]) as request:
                save = Mock()
                host._retire_restore_environments(operation, save)
                self.assertEqual(request.call_count, 2)
                body = request.call_args.args[2]
                self.assertEqual(body['action'], 'retire')
                self.assertEqual(body['environment_id'], 'synthetic')
                self.assertEqual(body['allowed_image_ids'], ['old-image', 'new-image'])
                self.assertIn('synthetic', operation['environment_restore_retired'])
                save.assert_called_once()
                host._retire_restore_environments(operation, save)
                self.assertEqual(request.call_count, 2)
                self.assertEqual(host.env.read_text(), 'synthetic=1\n')

    def test_historical_retirement_persists_proof_before_owner_removes_roles(self) -> None:
        """新到旧回退先持久意图，再由原所有者收口；重复及在途分别受控。@return None。"""
        host = HostDeployment({'state_root': '/unused', 'data_root': '/unused-data',
            'env_file': '/unused-env', 'deployment': 'test'})
        selected = {'selection': {'account': {'release': 'ci-1-1',
            'reference': 'ghcr.io/silentflower/vibebench-v3-account:v3-ci-1-1'}}}
        environment = {'environment_id': 'synthetic', 'generation': 7,
            'roles': {role: {'state': 'running', 'image_id': 'new-image'} for role in ('cli', 'sender', 'network')}}
        operation = {'operation_id': 'synthetic-operation', 'epoch': 'synthetic-epoch',
            'original': {'selection': {'account': {'release': 'ci-2-1',
                'reference': 'ghcr.io/silentflower/flower2api-account:v3-ci-2-1'}}},
            'before': {'environments': [environment]}}
        evidence = {'ready': True, 'environments': [environment]}
        saved = []

        def save():
            """记录每次持久意图。@return None。"""
            saved.append(copy.deepcopy(operation))

        def retire(service, path, body, timeout):
            """验证副作用之前已经登记来源及资源。:param service: 服务。:param path: 路径。:param body: 维护请求。:param timeout: 秒。@return 收口回执。"""
            self.assertEqual(body['action'], 'retire')
            self.assertEqual(saved[-1]['environment_intents']['synthetic']['generation'], 7)
            self.assertEqual(set(saved[-1]['environment_intents']['synthetic']['allowed_image_ids']), {'old-image', 'new-image'})
            self.assertEqual(saved[-1]['environment_cpu_before']['synthetic']['cli'], 1500000000)
            return {'state': 'stopped', 'generation': 7}

        with patch.object(host, 'drained', return_value=evidence), \
                patch.object(host, 'environment_cpu', return_value={'cli': 1500000000, 'sender': 1000000000, 'network': 500000000}), \
                patch.object(host, 'verify_images', return_value={'account': {'Id': 'old-image'}}), \
                patch.object(host, 'request', side_effect=retire) as request:
            host._retire_rollback_environments(operation, selected, save)
            self.assertEqual(len(saved), 2)
            self.assertIn('synthetic', operation['environment_retired'])
            host._retire_rollback_environments(operation, selected, save)
            self.assertEqual(request.call_count, 1)
            operation.pop('environment_retired')
            evidence['ready'] = False
            with self.assertRaisesRegex(ValueError, '在途'):
                host._retire_rollback_environments(operation, selected, save)
            self.assertEqual(request.call_count, 1)

    def test_old_and_new_networks_and_ambiguous_rejection(self) -> None:
        """分别接纳新旧网络，缺失或同时存在时拒绝发送。@return None。"""
        host = HostDeployment({'state_root': '/unused', 'data_root': '/unused-data',
            'env_file': '/unused-env', 'deployment': 'test'})
        for names in [('vibebench-v3-test',), ('flower2api-test',), (), ('vibebench-v3-test', 'flower2api-test')]:
            controls = {'orchestrator': {'NetworkSettings': {'Networks': {name: {'IPAddress': '10.0.0.2'} for name in names}}}}
            host.opener = Mock()
            host.opener.open.return_value = io.BytesIO(b'{}')
            with self.subTest(networks=names), patch.object(host, 'values', return_value={'V3_INTERNAL_TOKEN': 'synthetic'}), \
                    patch.object(host, 'controls', return_value=controls), patch('system_update_host.safe_read', return_value=b'synthetic'):
                if len(names) == 1:
                    self.assertEqual(host.request('orchestrator', '/health'), {})
                    self.assertEqual(host.opener.open.call_args.args[0].full_url, 'http://10.0.0.2:8000/health')
                else:
                    with self.assertRaisesRegex(ValueError, '网络'):
                        host.request('orchestrator', '/health')
                    host.opener.open.assert_not_called()

    def test_project_retirement_requires_frozen_stopped_controls(self) -> None:
        """改名只移除本操作的原控制角色；外来来源和运行状态拒绝删除。@return None。"""
        host = HostDeployment({'state_root': '/unused', 'data_root': '/unused-data',
            'env_file': '/unused-env', 'deployment': 'test'})
        gate = {'phase': 'blocked', 'epoch': 'synthetic-epoch', 'operation_id': 'synthetic-operation'}
        operation = {'epoch': gate['epoch'], 'operation_id': gate['operation_id'],
            'before': {'controls': {'gateway': {'id': 'original', 'image_id': 'old-image'}}}}
        original = {'Id': 'original', 'Image': 'old-image', 'State': {'Running': False},
            'Config': {'Labels': {'com.docker.compose.project': 'vibebench-v3-test'}}}
        for item, valid in [(original, True), ({**original, 'Id': 'foreign'}, False),
                ({**original, 'State': {'Running': True}}, False),
                ({**original, 'Config': {'Labels': {'com.docker.compose.project': 'other'}}}, False)]:
            with self.subTest(item=item), patch.object(host, 'controls', return_value={'gateway': item}), \
                    patch('system_update_host.read_gate', return_value=gate), patch('system_update_host.docker') as docker:
                if valid:
                    host._retire_legacy_controls(operation)
                    docker.assert_called_once_with('rm', 'original')
                else:
                    with self.assertRaises(ValueError):
                        host._retire_legacy_controls(operation)
                    docker.assert_not_called()

    def test_network_handoff_requires_registered_owned_role(self) -> None:
        """真实数据库登记绑定原网络角色，保留旧别名并拒绝未知来源。@return None。"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'bench').mkdir()
            environment = 'a' * 32
            with sqlite3.connect(root / 'bench/db.sqlite') as db:
                db.execute('CREATE TABLE account_environments(environment_id TEXT,network_container_id TEXT)')
                db.execute('INSERT INTO account_environments VALUES(?,?)', (environment, 'original-network'))
            host = HostDeployment({'state_root': str(root / 'updates'), 'data_root': str(root),
                'env_file': str(root / 'v3.env'), 'deployment': 'test'})
            labels = {'vibebench.product': 'v3', 'vibebench.deployment': 'test',
                'vibebench.environment': environment, 'vibebench.role': 'account-network'}
            item = {'Id': 'original-network', 'Image': 'old-image', 'Config': {'Labels': labels},
                'State': {'Running': True},
                'Name': '/' + account_container_prefix('test', legacy=True) + environment,
                'NetworkSettings': {'Networks': {'vibebench-v3-test': {'IPAddress': '10.0.0.2'}}}}
            operation = {'before': {'environments': [{'environment_id': environment,
                'roles': {'network': {'image_id': 'old-image'}}}]}, 'selected': {'selection': {}}}
            controls = {role: {'State': {'Running': True}, 'NetworkSettings': {'Networks': {
                'flower2api-test': {'IPAddress': address}}}} for role, address in
                (('gateway', '10.1.0.2'), ('orchestrator', '10.1.0.3'))}
            for mode in ('running', 'foreign', 'stopped', 'connected'):
                observed = copy.deepcopy(item)
                if mode == 'foreign':
                    observed['Config']['Labels']['vibebench.environment'] = 'b' * 32
                elif mode == 'stopped':
                    observed['State']['Running'] = False
                elif mode == 'connected':
                    observed['NetworkSettings']['Networks']['flower2api-test'] = {'IPAddress': '10.1.0.2'}
                with self.subTest(mode=mode), patch.object(host, 'verify_images', return_value={'account': {'Id': 'new-image'}}), \
                        patch.object(host, 'controls', return_value=controls), \
                        patch('system_update_host.docker', side_effect=[json.dumps([{'Labels': labels,
                            'IPAM': {'Config': [{'Gateway': '10.1.0.1'}]}}]),
                            'original-network', json.dumps([observed]), '', '']) as docker:
                    if mode == 'foreign':
                        with self.assertRaisesRegex(ValueError, '来源或名称'):
                            host._connect_legacy_environments(operation)
                        self.assertEqual(docker.call_count, 3)
                    elif mode == 'stopped':
                        host._connect_legacy_environments(operation)
                        self.assertEqual(docker.call_count, 3)
                    else:
                        host._connect_legacy_environments(operation)
                        if mode == 'running':
                            self.assertEqual(docker.call_args_list[-2].args, ('network', 'connect', '--gw-priority=-1', '--alias',
                                item['Name'].lstrip('/'), 'flower2api-test', 'original-network'))
                        else:
                            self.assertEqual(docker.call_count, 4)
                        self.assertEqual(docker.call_args.args, ('exec', '--env',
                            'V3_MANAGEMENT_ADDRESSES=["10.1.0.1", "10.1.0.2", "10.1.0.3"]',
                            'original-network', 'python3', '/usr/local/bin/v3-network-guard'))


class HostMetadataTests(unittest.TestCase):
    """核对软件字段、账号身份及结构证据的真实持久效果。"""

    def setUp(self) -> None:
        """建立独立双库和合成画像。@return None。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name in ('bench', 'gateway'):
            (self.root / name).mkdir()
        with sqlite3.connect(self.root / 'bench/db.sqlite') as database:
            database.execute('CREATE TABLE account_environments(environment_id TEXT,name TEXT,account_id INTEGER,fingerprint_json TEXT)')
            database.execute('INSERT INTO account_environments VALUES(?,?,?,?)', ('synthetic', 'synthetic', 1, '{"memory":"1536m","device":"synthetic"}'))
            database.execute('CREATE TABLE accounts(id INTEGER,name TEXT,profile_path TEXT,cc2api_account_id INTEGER)')
            database.execute('INSERT INTO accounts VALUES(1,"synthetic","profiles/synthetic",1)')
            for name in ('account_credential_ownerships', 'local_credential_authorizations'):
                database.execute('CREATE TABLE ' + name + '(account_id INTEGER,record_json TEXT)')
        self.environment = {'version': 'old', 'node_version': 'old-node', 'device_id': 'synthetic-private-device',
            'unknown': {'keep': True}, 'timezone': 'Asia/Tokyo'}
        with sqlite3.connect(self.root / 'gateway/gateway.sqlite') as database:
            database.execute('CREATE TABLE accounts(id INTEGER PRIMARY KEY,canonical_env TEXT,email TEXT,device_id TEXT,account_uuid TEXT,organization_uuid TEXT)')
            database.execute('CREATE TABLE oauth_account_ownerships(account_id INTEGER,record_json TEXT)')
            database.execute('INSERT INTO accounts(id,canonical_env) VALUES(?,?)', (1, json.dumps(self.environment)))
        self.host = HostDeployment({'state_root': str(self.root / 'updates'), 'data_root': str(self.root),
            'env_file': str(self.root / 'v3.env')})

    def change(self, value: dict) -> None:
        """更新合成画像。:param value: 新值。@return None。"""
        with sqlite3.connect(self.root / 'gateway/gateway.sqlite') as database:
            database.execute('UPDATE accounts SET canonical_env=? WHERE id=1', (json.dumps(value),))

    def test_software_compensation_preserves_identity_unknown_and_absent_fields(self) -> None:
        """仅补偿声明的四个字段，缺失和存在 null 保持区别。@return None。"""
        before = self.host.metadata()
        value = {**self.environment, 'version': 'new', 'version_base': None, 'build_time': 'new-time'}
        self.change(value)
        after = self.host.metadata()
        self.assertEqual(before['identity_sha256'], after['identity_sha256'])
        self.host.restore_software(before['software'], after['software'])
        with sqlite3.connect(self.root / 'gateway/gateway.sqlite') as database:
            restored = json.loads(database.execute('SELECT canonical_env FROM accounts').fetchone()[0])
        self.assertEqual(restored, self.environment)
        self.assertEqual(self.host.metadata(), before)

    def test_software_conflict_rolls_back_transaction(self) -> None:
        """迟到的软件恢复遇到并发变化时事务保持原数据。@return None。"""
        before = self.host.metadata()
        self.change({**self.environment, 'version': 'observed'})
        observed = self.host.metadata()
        self.change({**self.environment, 'version': 'concurrent'})
        with self.assertRaisesRegex(ValueError, '并发变化'):
            self.host.restore_software(before['software'], observed['software'])
        with sqlite3.connect(self.root / 'gateway/gateway.sqlite') as database:
            self.assertEqual(json.loads(database.execute('SELECT canonical_env FROM accounts').fetchone()[0])['version'], 'concurrent')

    def test_identity_and_schema_changes_are_visible(self) -> None:
        """设备、资源和数据库结构变化均能被独立证据识别。@return None。"""
        before = self.host.metadata()
        changed = copy.deepcopy(self.environment)
        changed['device_id'] = 'different'
        self.change(changed)
        self.assertNotEqual(self.host.metadata()['identity_sha256'], before['identity_sha256'])
        self.change(self.environment)
        with sqlite3.connect(self.root / 'bench/db.sqlite') as database:
            database.execute('ALTER TABLE account_environments ADD COLUMN changed TEXT')
        after = self.host.metadata()
        self.assertEqual(after['identity_sha256'], before['identity_sha256'])
        self.assertNotEqual(after['database_schema']['bench'], before['database_schema']['bench'])

    def test_metadata_closes_database_descriptors_before_snapshot(self) -> None:
        """元数据读取结束后释放持库句柄，明确识别仍在运行的读取者。@return None。"""
        gc.collect()
        self.host.metadata()
        assert_quiescent(self.root)
        with closing(sqlite3.connect(self.root / 'bench/db.sqlite')) as database:
            database.execute('SELECT * FROM accounts').fetchall()
            with self.assertRaisesRegex(ValueError, '仍有本机进程'):
                assert_quiescent(self.root)
        assert_quiescent(self.root)

    def test_snapshot_restore_retains_registered_role_recovery_and_generation(self) -> None:
        """双库恢复后保留候选角色收口登记，事务回执中断可幂等续接。@return None。"""
        gc.collect()
        with closing(sqlite3.connect(self.root / 'bench/db.sqlite')) as database, database:
            for name, kind in [('generation', 'INTEGER DEFAULT 4'), ('container_id', 'TEXT'),
                    ('network_container_id', 'TEXT'), ('sender_container_id', 'TEXT'),
                    ('state', "TEXT DEFAULT 'ready'"), ('isolation_version', 'INTEGER DEFAULT 2')]:
                database.execute('ALTER TABLE account_environments ADD COLUMN ' + name + ' ' + kind)
        operation = {'operation_id': str(uuid.uuid4()), 'epoch': str(uuid.uuid4()),
            'original': {'release': {'release': 'system-ci-1-1'}}, 'environment_intents': {'synthetic': {'generation': 4}}}
        folder = self.root / 'snapshot'
        create_snapshot(self.root, folder, 'test', operation)
        with closing(sqlite3.connect(self.root / 'bench/db.sqlite')) as database, database:
            database.execute("UPDATE account_environments SET generation=5,container_id='candidate-cli',network_container_id='candidate-network',sender_container_id='candidate-sender'")
        self.host.capture_restore_bindings(operation, folder, lambda: None)
        restore_snapshot(self.root, folder, 'test', operation, lambda: None)
        before_receipt = copy.deepcopy(operation)
        with self.assertRaisesRegex(RuntimeError, '合成回执中断'):
            self.host.restore_environment_bindings(operation, Mock(side_effect=RuntimeError('合成回执中断')))
        operation = before_receipt
        self.host.restore_environment_bindings(operation, lambda: None)
        with closing(sqlite3.connect(self.root / 'bench/db.sqlite')) as database:
            self.assertEqual(database.execute('SELECT generation,container_id FROM account_environments').fetchone(), (5, 'candidate-cli'))
        operation['environment_restore_bindings_applied'] = False
        with closing(sqlite3.connect(self.root / 'bench/db.sqlite')) as database, database:
            database.execute('UPDATE account_environments SET generation=6')
        with self.assertRaisesRegex(ValueError, '后来或外来'):
            self.host.restore_environment_bindings(operation, lambda: None)

    def test_binding_and_credential_ownership_changes_are_visible(self) -> None:
        """账号绑定和单一凭据所有权属于受保护身份。@return None。"""
        before = self.host.metadata()
        with sqlite3.connect(self.root / 'bench/db.sqlite') as database:
            database.execute('UPDATE accounts SET cc2api_account_id=2 WHERE id=1')
        self.assertNotEqual(self.host.metadata()['identity_sha256'], before['identity_sha256'])
        with sqlite3.connect(self.root / 'bench/db.sqlite') as database:
            database.execute('UPDATE accounts SET cc2api_account_id=1 WHERE id=1')
        self.assertEqual(self.host.metadata()['identity_sha256'], before['identity_sha256'])
        with sqlite3.connect(self.root / 'gateway/gateway.sqlite') as database:
            database.execute('INSERT INTO oauth_account_ownerships VALUES(1,?)', ('{"owner":"changed"}',))
        self.assertNotEqual(self.host.metadata()['identity_sha256'], before['identity_sha256'])

    def test_restore_reacquires_released_gate_before_observing_new_work(self) -> None:
        """提交后恢复先重新关门，后来活动保持且切换尚未开始。@return None。"""
        operation = self.prepare_restore_gate('idle')
        self.host.request = Mock(side_effect=[{'active': 0, 'environments': []}, {'active': 1}])
        self.host.verify_images = Mock()
        with self.assertRaisesRegex(ValueError, '恢复前仍有在途'):
            self.host.restore(operation, lambda: None)
        self.assertEqual(read_gate(self.host.gate, 'test')['phase'], 'blocked')
        self.host.verify_images.assert_not_called()

    def test_fenced_restore_can_reach_images_when_candidate_api_is_down(self) -> None:
        """原门禁持续关闭时，可恢复尚未启动的候选控制服务。@return None。"""
        operation = self.prepare_restore_gate('blocked')
        self.host.request = Mock(side_effect=RuntimeError('候选 API 尚未启动'))
        self.host.verify_images = Mock(side_effect=ValueError('到达原版镜像核验'))
        with self.assertRaisesRegex(ValueError, '到达原版镜像核验'):
            self.host.restore(operation, lambda: None)
        self.host.request.assert_not_called()

    def prepare_restore_gate(self, phase: str) -> dict:
        """建立同操作的实际持久门禁。:param phase: 原阶段。@return 恢复输入。"""
        self.host.policy['deployment'] = 'test'
        self.host.gate.mkdir(parents=True)
        operation = {'operation_id': str(uuid.uuid4()), 'epoch': str(uuid.uuid4()), 'revision': str(uuid.uuid4()),
            'target': {'release': 'system-ci-1-1'}, 'created_at': '2026-11-11T00:00:00Z', 'original': {'selection': {}}}
        atomic_json(self.host.gate / 'admission.json', {'schema_version': 1, 'deployment': 'test',
            'operation_id': operation['operation_id'] if phase == 'blocked' else None, 'epoch': operation['epoch'],
            'revision': operation['revision'], 'phase': phase, 'target_release': 'system-ci-1-1' if phase == 'blocked' else None,
            'created_at': operation['created_at']})
        return operation


if __name__ == '__main__':
    unittest.main()


class CandidateImageCleanupTests(unittest.TestCase):
    """校验精确删除、其它受管部署和全部容器引用。"""

    def setUp(self):
        """建立有精确来源的旧候选镜像。@return 无。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.host = HostDeployment({'deployment': 'synthetic', 'state_root': str(root / 'state'),
            'data_root': str(root), 'env_file': str(root / 'env')})
        self.reference = 'ghcr.io/silentflower/vibebench-v3-control:v3-ci-124-1'
        self.entry = {'role': 'control', 'reference': self.reference, 'release': 'ci-124-1', 'revision': 'a' * 40,
            'config_digest': 'sha256:' + 'b' * 64, 'registry_digest': 'sha256:' + 'c' * 64}
        self.digest = self.reference.rsplit(':', 1)[0] + '@' + self.entry['registry_digest']
        self.image = {'Id': self.entry['config_digest'], 'Os': 'linux', 'Architecture': 'amd64',
            'Config': {'Labels': {'vibebench.product': 'v3', 'vibebench.role': 'control', 'vibebench.release': 'ci-124-1',
                'vibebench.parent-revision': self.entry['revision']}}, 'RepoTags': [self.reference], 'RepoDigests': [self.digest]}
        self.inspect_control = Mock(return_value=None)

    def _exercise(self, containers=(), *, digest_only=False, networks=()):
        if digest_only:
            self.image['RepoTags'] = []
        remaining = set(self.image['RepoTags'] + self.image['RepoDigests'])
        removal = []

        def read_json(path, *, missing_ok=False):
            if path == '/containers/json?all=1':
                return containers() if callable(containers) else list(containers)
            if path.startswith('/networks?'):
                self.assertFalse(missing_ok)
                return list(networks)
            self.assertTrue(missing_ok)
            self.assertTrue(path.startswith('/containers/') and path.endswith('/json'), path)
            return self.inspect_control(path.split('/')[2])

        def docker(*args):
            match args:
                case ('image', 'inspect', ref):
                    if ref not in remaining:
                        raise DockerImageNotFound('合成镜像不存在')
                    return json.dumps([self.image])
                case ('ps', '-aq', '--filter', _):
                    return ''
                case ('image', 'rm', ref):
                    removal.append(args)
                    remaining.clear()
                    return ''
            raise AssertionError(args)

        with patch('system_update_host.docker', side_effect=docker), \
                patch('system_update_host._docker_read_json', side_effect=read_json):
            result = self.host.cleanup({'selection': {}}, [], [], candidates=[self.entry])
        return result, removal

    def test_unrelated_containers_do_not_block_own_legacy_cleanup(self):
        """第三方和无部署标签的容器只保护其自身引用。@return 无。"""
        unrelated = {'Id': 'dead-third-party', 'ImageID': 'sha256:' + '9' * 64, 'Image': 'example/gost:test',
            'Labels': {'vibebench.deployment': 'different'}, 'State': 'dead', 'Names': []}
        ephemeral = {'Id': 'ephemeral', 'ImageID': 'sha256:' + '8' * 64, 'Image': 'example/short:test',
            'Labels': {'vibebench.product': 'v3', 'vibebench.role': 'account'}, 'State': 'running'}
        result, calls = self._exercise(Mock(side_effect=[[unrelated, ephemeral], [unrelated]]))
        self.assertEqual([self.reference], result['removed'])
        self.assertEqual([('image', 'rm', self.reference)], calls)
        self.inspect_control.assert_not_called()

    def test_other_managed_owner_and_stopped_container_protect_the_cache(self):
        """外部署证据和任何仍存在的容器镜像分别保护候选。@return 无。"""
        for item in ({'Id': 'other', 'ImageID': 'sha256:' + '9' * 64,
                'Labels': {'vibebench.product': 'v3', 'vibebench.deployment': 'other'}},
                {'Id': 'stopped', 'ImageID': self.image['Id'], 'State': 'exited', 'Labels': {}}):
            with self.subTest(container=item), patch('system_update_host._local_image_matches') as verify:
                result, calls = self._exercise([item])
                self.assertEqual([self.reference], result['retained'])
                self.assertEqual([], calls)
                verify.assert_not_called()

    def test_dead_container_retains_each_summary_image_identity(self):
        """dead 容器不需 inspect 就能按标签、实际 ID 或清单摘要保护镜像。@return 无。"""
        for identity in ({'Image': self.reference}, {'ImageID': self.image['Id']},
                {'ImageManifestDescriptor': {'digest': self.entry['registry_digest']}}):
            dead = {'Id': 'dead-reference', 'Image': 'example/untagged:old', 'ImageID': 'sha256:' + '9' * 64,
                'State': 'dead', 'Names': [], 'Labels': {}, **identity}
            with self.subTest(identity=identity), patch('system_update_host._local_image_matches') as verify:
                result, calls = self._exercise([dead])
                self.assertEqual([self.reference], result['retained'])
                self.assertEqual([], calls)
                verify.assert_not_called()
        self.inspect_control.assert_not_called()

    def _managed(self, state):
        return {'Id': 'control', 'State': state, 'ImageID': 'sha256:' + '9' * 64,
            'Labels': {'vibebench.product': 'v3', 'vibebench.deployment': 'synthetic', 'vibebench.role': 'gateway'}}

    def test_managed_control_missing_from_inspect_and_summary_can_be_skipped(self):
        """受管控制端在 inspect 404 后亦从摘要消失，剩余候选照常回收。@return 无。"""
        summaries = Mock(side_effect=[[self._managed('running')], [], []])
        result, calls = self._exercise(summaries)
        self.assertEqual([self.reference], result['removed'])
        self.assertEqual([('image', 'rm', self.reference)], calls)
        self.inspect_control.assert_called_once_with('control')
        self.assertEqual(3, summaries.call_count)

    def test_managed_control_needs_readable_environment_while_present(self):
        """摘要仍列出的受管控制端若无法核对 Env，候选延期并保留。@return 无。"""
        for failure in (None, ContainerInventoryUnavailable('读取失败'), {'Id': 'control', 'Config': {}}):
            with self.subTest(failure=failure):
                self.inspect_control.side_effect = failure if isinstance(failure, RuntimeError) else None
                self.inspect_control.return_value = failure
                summaries = Mock(return_value=[self._managed('dead')])
                result, calls = self._exercise(summaries)
                self.assertEqual([self.reference], result['retained'])
                self.assertEqual([], calls)
                self.assertEqual(2 if failure is None else 1, summaries.call_count)

    def test_managed_control_environment_still_protects_the_frozen_reference(self):
        """补查受管控制端的 Env 继续保护未运行的镜像。@return 无。"""
        self.inspect_control.return_value = {'Id': 'control', 'Config': {'Env': ['V3_CONTROL_IMAGE=' + self.reference]}}
        result, calls = self._exercise([self._managed('exited')])
        self.assertEqual([self.reference], result['retained'])
        self.assertEqual([], calls)
        self.inspect_control.assert_called_once_with('control')

    def test_network_ownership_uses_summary_without_follow_up_inspect(self):
        """直接按网络摘要标签判断共享 daemon，无需依赖随后仍可 inspect。@return 无。"""
        networks = [{'Id': 'transient-network',
            'Labels': {'vibebench.product': 'v3', 'vibebench.deployment': 'other'}}]
        result, calls = self._exercise(networks=networks)
        self.assertEqual([self.reference], result['retained'])
        self.assertEqual([], calls)
        result, calls = self._exercise()
        self.assertEqual([self.reference], result['removed'])
        self.assertEqual([('image', 'rm', self.reference)], calls)

    def test_docker_transport_distinguishes_not_found_from_other_failures(self):
        """仅明确的 HTTP 404 可进入控制端消失确认。@return 无。"""
        with patch('system_update_host.subprocess.run') as command:
            command.return_value = SimpleNamespace(stdout=b'HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n')
            self.assertIsNone(_docker_read_json('/containers/control/json', missing_ok=True))
            self.assertEqual(['docker', 'system', 'dial-stdio'], command.call_args.args[0])
            self.assertIn(b'GET /containers/control/json HTTP/1.1', command.call_args.kwargs['input'])
            with self.assertRaises(ContainerInventoryUnavailable):
                _docker_read_json('/containers/json?all=1')
            command.return_value = SimpleNamespace(stdout=b'HTTP/1.1 500 Error\r\nContent-Length: 0\r\n\r\n')
            with self.assertRaises(ContainerInventoryUnavailable):
                _docker_read_json('/containers/control/json', missing_ok=True)

    def test_classic_cleanup_protection_keys_exclude_missing_descriptor(self):
        """经典存储缺少 descriptor 摘要时，前检与最终复核只使用实际保护键。@return 无。"""
        with patch.object(self.host, '_image_protected_by_daemon', wraps=self.host._image_protected_by_daemon) as protect:
            result, _ = self._exercise()
        self.assertEqual([self.reference], result['removed'])
        self.assertEqual(2, protect.call_count)
        for call in protect.call_args_list:
            self.assertNotIn(None, call.args[1])

    def test_fresh_container_use_after_config_verification_retains_the_image(self):
        """镜像内容核对期间出现停止容器时，最终引用复核保留原镜像。@return 无。"""
        stopped = {'Image': self.image['Id'], 'State': {'Status': 'exited'}, 'Config': {}}
        with patch.object(self.host, '_container_inventory', side_effect=[[], [stopped]]), \
                patch('system_update_host._local_image_matches', return_value=True) as verify:
            result, removed = self._exercise()
        verify.assert_called_once()
        self.assertEqual([self.reference], result['retained'])
        self.assertEqual([], removed)

    def test_digest_only_matches_exact_source_and_foreign_aliases_are_preserved(self):
        """拉取中断只留仓库摘要仍可回收，外来别名保留。@return 无。"""
        result, calls = self._exercise(digest_only=True)
        self.assertEqual([self.reference], result['removed'])
        self.assertEqual([('image', 'rm', self.digest)], calls)
        self.image['RepoTags'] = [self.reference, 'another/same:foreign']
        result, calls = self._exercise()
        self.assertEqual([self.reference], result['retained'])
        self.assertEqual([], calls)

    def test_containerd_pinned_repotag_is_cleaned_and_foreign_digest_retained(self):
        """containerd 存储将自身仓库摘要写入 RepoTags 时正常逐项回收，异摘要继续保护。@return 无。"""
        image = copy.deepcopy(self.image)
        image['RepoTags'] = [self.reference, self.digest]
        image['RepoDigests'] = [self.digest]
        removal = []

        def read_json(path, *, missing_ok=False):
            return []

        def docker(*args):
            match args:
                case ('image', 'inspect', ref):
                    if ref not in image['RepoTags'] and ref not in image['RepoDigests']:
                        raise DockerImageNotFound('合成镜像不存在')
                    return json.dumps([copy.deepcopy(image)])
                case ('ps', '-aq', '--filter', _):
                    return ''
                case ('image', 'rm', ref):
                    removal.append(args)
                    if ref in image['RepoTags']:
                        image['RepoTags'].remove(ref)
                    if ref in image['RepoDigests']:
                        image['RepoDigests'].remove(ref)
                    return ''
            raise AssertionError(args)

        with patch('system_update_host.docker', side_effect=docker), \
                patch('system_update_host._docker_read_json', side_effect=read_json):
            result = self.host.cleanup({'selection': {}}, [], [], candidates=[self.entry])
        self.assertEqual([self.reference], result['removed'])
        self.assertEqual([('image', 'rm', self.reference), ('image', 'rm', self.digest)], removal)

        # 仅剩 containerd 摘要引用（RepoTags 与 RepoDigests 均为同摘要）也可回收。
        self.image['RepoTags'] = [self.digest]
        self.image['RepoDigests'] = [self.digest]
        result, calls = self._exercise()
        self.assertEqual([self.reference], result['removed'])
        self.assertEqual([('image', 'rm', self.digest)], calls)

        # RepoTags 中出现不匹配的摘要引用时继续保护不删除。
        other_digest = self.reference.rsplit(':', 1)[0] + '@sha256:' + 'f' * 64
        self.image['RepoTags'] = [self.reference, other_digest]
        self.image['RepoDigests'] = [self.digest]
        result, calls = self._exercise()
        self.assertEqual([self.reference], result['retained'])
        self.assertEqual([], calls)
