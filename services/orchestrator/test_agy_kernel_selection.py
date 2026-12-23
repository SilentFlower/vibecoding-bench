"""用隔离账号、真实发行归档和公开路由核对反重力内核选择与 V1 退役收敛。"""

import asyncio
import hashlib
import io
import json
import os
import sqlite3
import tarfile
import tempfile
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from shutil import copytree
from threading import Event, current_thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

import docker
from docker.errors import NotFound
from fastapi import FastAPI
from fastapi.testclient import TestClient

import main
from account_isolation import ISOLATION_VERSION, role_labels
from account_runtime import AccountRuntime, derive_v3_fingerprint
from agy_artifact import REPO, prepare_registration
from agy_auth import (
    CANDIDATE_161_BINARY, CANDIDATE_161_LABEL, CANDIDATE_161_SHA256,
    CANDIDATE_BINARY, CANDIDATE_BYTES, CANDIDATE_LABEL, CANDIDATE_SHA256, LEGACY_SOURCE_SHA256,
)
from agy_environment import lookup_environment, register, transport
from agy_kernel import (
    KERNEL_FOLDER, _identity, _read_registration, candidate_receipt, configured_paths, force_switch_lease,
    kernel_control, selection, stage,
)
from agy_kernel_release import (
    PRESET_KERNELS, REGISTRATION_ARCHIVE, REGISTRATION_IMAGE_PATH, REGISTRATION_SHA256, RETIRED_KERNEL_ERROR,
)
from agy_kernel_selection import reconcile
from cluster_ssh import NodeSshError
from database_migrations import apply_migrations
from runtime_files import atomic_json
from system_updates import EnvironmentUpdate, rollout_account


class AgyKernelSelectionTests(unittest.TestCase):
    """从公开读写路由驱动各个账号的实际持久状态。"""

    @classmethod
    def setUpClass(cls) -> None:
        """重建同批登记归档，或者读取已核对的发行制品。@return 无。"""
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        path = (Path(os.environ['AGY_KERNEL_TEST_ARCHIVE']) if 'AGY_KERNEL_TEST_ARCHIVE' in os.environ
            else prepare_registration(REPO, Path(temporary.name)))
        cls.archive = path.read_bytes()
        if hashlib.sha256(cls.archive).hexdigest() != REGISTRATION_SHA256:
            raise ValueError('验收归档与发行摘要不符')

    def setUp(self) -> None:
        """创建临时数据库、两个独立账号和受控准入快照。@return 无。"""
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.active = {17: 0, 18: 0}
        self.leases = {}
        self.gateway = Mock()
        self.gateway._request.side_effect = self.gateway_request
        self.image_name = os.environ.get('AGY_KERNEL_TEST_IMAGE')
        self.labels = {'vibebench.product': 'v3', 'vibebench.role': 'account',
            'vibebench.release': 'synthetic-agy', 'vibebench.isolation-version': str(ISOLATION_VERSION),
            CANDIDATE_LABEL: 'agy_tui', CANDIDATE_161_LABEL: 'agy_tui',
            'vibebench.agy-tool-continuation-protocol': '1',
            'vibebench.agy-progress-prompt-protocol': '1',
            'vibebench.agy-subagent-prompt-protocol': '1',
            'vibebench.agy-runtime-protocol': '1', 'vibebench.agy-runtime-source-sha256': CANDIDATE_SHA256}
        if self.image_name:
            self.docker = docker.DockerClient(base_url='unix:///var/run/docker.sock')
            self.addCleanup(self.docker.close)
            self.labels = self.docker.images.get(self.image_name).attrs['Config']['Labels']
        else:
            self.docker = Mock()
            self.docker.images.get.return_value = SimpleNamespace(id='synthetic-image', attrs={'Config': {'Labels': self.labels}})
            self.docker.containers.create.return_value.get_archive.side_effect = self.docker_archive
        self.enterContext(patch.dict(os.environ, {'V3_DEPLOYMENT_ID':'synthetic-agy-kernels',
            'V3_ACCOUNT_IMAGE': self.image_name or 'synthetic-image', 'V3_RELEASE': self.labels['vibebench.release'],
            'V3_UPDATE_GATE_DIR': '', 'V3_NETWORK': 'synthetic-agy-kernels'}))
        connection = self.database()
        try:
            apply_migrations(connection)
        finally:
            connection.close()
        self.runtime = self.make_runtime(self.root)
        self.rows = {account: register(self.runtime, account) for account in self.active}
        gate = Mock()
        gate.admission.side_effect = lambda _: nullcontext()
        self.enterContext(patch.multiple(main, UPDATE_GATE=gate, V3_ENABLED=True, account_runtime=self.runtime,
            agy_placement=None, get_db=self.database, cc2api_client=None, credential_ownership=None))
        self.runtime.native_preparation_snapshots = Mock(return_value=({}, None))
        self.runtime.role_status = Mock(return_value={'sender': 'stopped'})
        app = FastAPI()
        app.add_api_route('/api/environments', main.v3_environments, methods=['GET'])
        path = '/api/environments/{environment_id}/agy-kernel'
        app.add_api_route(path, main.v3_agy_kernel_catalog, methods=['GET'])
        app.add_api_route(path, main.v3_select_agy_kernel, methods=['POST'])
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def database(self) -> sqlite3.Connection:
        """连接隔离数据库。@return 含命名行的连接。"""
        connection = sqlite3.connect(self.root / 'bench.sqlite')
        connection.row_factory = sqlite3.Row
        return connection

    def make_runtime(self, data: Path) -> AccountRuntime:
        """创建共享测试数据库的一个节点运行时。@param data 节点数据根。@return 实际运行时。"""
        runtime = AccountRuntime(self.docker, data, data, self.database, derive_v3_fingerprint, self.gateway)
        self.addCleanup(runtime.heartbeat_pool.shutdown)
        # 用同样的原子落盘验证配置更新，方便普通用户执行无 Docker 的测试。
        runtime._write_sender_config = lambda row, config: atomic_json(runtime._sender_config(row), config)
        return runtime

    def docker_archive(self, path: str) -> tuple:
        """封装 Docker 的单文件归档协议。@param path 镜像内路径。@return 分块归档及元数据。"""
        self.assertEqual(path, REGISTRATION_IMAGE_PATH)
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode='w') as archive:
            member = tarfile.TarInfo(REGISTRATION_ARCHIVE)
            member.size = len(self.archive)
            archive.addfile(member, io.BytesIO(self.archive))
        return (chunk for chunk in (raw.getvalue(),)), {'size': len(self.archive), 'linkTarget': ''}

    def gateway_request(self, method: str, path: str, body: dict | None = None) -> dict:
        """模拟原网关按账号确认活动、许可及代次。@param method 方法。@param path 账号路由。@param body 许可动作。@return 实际夹具快照。"""
        account = int(path.split('/')[-2])
        self.assertEqual(path, f'/admin/runtime/accounts/{account}/lease')
        if body:
            current = self.leases.get(account)
            operation = body['operation']
            if operation == 'prepare':
                self.assertIsNone(current)
                self.leases[account] = {'owner': body['owner'], 'generation': 'lease-fixture',
                    'phase': 'draining', 'expires_at': int(time.time()) + 30, 'exclusive': True}
            else:
                self.assertEqual(body['owner'], current['owner'])
                self.assertEqual(body['generation'], current['generation'])
                if operation == 'release':
                    self.leases.pop(account)
                elif operation == 'claim':
                    self.assertEqual(0, self.active[account])
                    current['phase'] = 'claimed'
                else:
                    self.assertEqual('heartbeat', operation)
        return {'lease': dict(self.leases[account]) if account in self.leases else None,
            'active': self.active[account], 'waiting': 0}

    def path(self, account: int) -> str:
        """返回账号的环境入口。@param account 网关账号。@return 内核管理路径。"""
        return '/api/environments/' + self.rows[account]['environment_id'] + '/agy-kernel'

    def read(self, account: int) -> dict:
        """核对公开读回。@param account 网关账号。@return 内核目录。"""
        response = self.client.get(self.path(account))
        self.assertEqual(200, response.status_code, response.text)
        return response.json()

    def submit(self, account: int, preset: str, **overrides):
        """保存选择，允许替换一项原读回值以覆盖冲突。@param account 网关账号。@param preset 目标。@param overrides 冻结字段覆盖。@return 实际 HTTP 响应。"""
        saved = self.read(account)
        return self.client.post(self.path(account), json={**{'expected_generation': saved['generation'],
            'expected_kernel': saved['kernel'], 'expected_revision': saved['selection']['revision'],
            'expected_account_id': account, 'preset': preset}, **overrides})

    def apply(self, account: int, preset: str) -> dict:
        """核对已接纳修改。@param account 网关账号。@param preset 目标。@return 公开切换状态。"""
        response = self.submit(account, preset)
        self.assertEqual(200, response.status_code, response.text)
        return response.json()['selection']

    def assert_preset(self, account: int, preset: str) -> None:
        """比较读回状态与持久选择。@param account 网关账号。@param preset 生效目标。@return 无。"""
        self.assertEqual(preset, self.read(account)['selection']['current']['preset'])
        row = lookup_environment(self.runtime, self.rows[account]['environment_id'])
        self.assertEqual(PRESET_KERNELS[preset], selection(self.runtime, row))
        self.assertEqual(None, self.read(account)['selection']['pending'])

    def attach_configuration(self, account: int) -> None:
        """把冷环境选择置入原发送配置合同。@param account 网关账号。@return 无。"""
        row = self.rows[account]
        current = selection(self.runtime, row)
        metadata = candidate_receipt(self.runtime._root(row), current, verify=True)
        options = configured_paths({'max_workers': 1, 'memory_mib': 768}, current, metadata, self.labels)
        self.runtime._write_sender_config(row, {'binding': {'account_id': account,
            'environment_id': row['environment_id'], 'generation': row['generation'],
            'release_id': self.labels['vibebench.release']}, 'agy': options})

    def seed_retired_v1_package(self, destination: Path) -> dict:
        """构造可通过历史只读核验的合成 1.5.20 V1 包目录。@param destination 目标目录。@return 对应清单。"""
        resources = destination / 'resources'
        resources.mkdir(parents=True, exist_ok=True)
        modules = {'__init__.py': b'', 'kernel.py': b'VERSION = 1\n', 'supervisor.py': b'VERSION = 1\n',
            'storage.py': b'VERSION = 1\n'}
        executables = {'observer-c': b'#!/bin/sh\nexit 0\n', 'relocation_reclaim.so': b'ELF-synthetic'}
        files = {}
        for name, data in modules.items():
            path = destination / name
            path.write_bytes(data)
            path.chmod(0o444)
            files[name] = hashlib.sha256(data).hexdigest()
        resource_hashes = {}
        for name, data in executables.items():
            path = resources / name
            path.write_bytes(data)
            path.chmod(0o555)
            digest_hex = hashlib.sha256(data).hexdigest()
            files['resources/' + name] = digest_hex
            resource_hashes['resources/' + name] = digest_hex
        admission = {'source_sha256': CANDIDATE_SHA256, 'source_version': '1.5.20',
            'source_bytes': CANDIDATE_BYTES, 'resource_hashes': resource_hashes}
        raw_admission = json.dumps(admission, sort_keys=True).encode()
        admission_path = resources / 'admission.json'
        admission_path.write_bytes(raw_admission)
        admission_path.chmod(0o444)
        files['resources/admission.json'] = hashlib.sha256(raw_admission).hexdigest()
        return {'protocol_version': 1, 'source_sha256': CANDIDATE_SHA256,
            'source_version': '1.5.20', 'source_bytes': CANDIDATE_BYTES, 'files': files}

    def seed_retired_v1_environment(self, runtime: AccountRuntime, account: int, *,
                                    write_sender: bool = True, release: str | None = None) -> str:
        """在指定运行时落盘存量 1.5.20 V1 登记与发送配置，用于测试升级、热切与收敛。@param runtime 目标运行时。@param account 网关账号。@param write_sender 是否写入 sender.json。@param release 可选批次号。@return 历史 V1 摘要。"""
        row = self.rows[account]
        root = runtime._root(row)
        sender = root / 'runtime/sender'
        parent = sender / KERNEL_FOLDER
        parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        sender.chmod(0o755)
        parent.chmod(0o755)
        with tempfile.TemporaryDirectory(dir=parent) as tmp:
            pkg = Path(tmp) / 'agy_runtime'
            metadata = self.seed_retired_v1_package(pkg)
            identifier = _identity(metadata)
            folder = parent / identifier
            if not folder.exists():
                folder.mkdir(mode=0o755)
                copytree(pkg, folder / 'agy_runtime')
                (folder / 'agy_runtime').chmod(0o755)
                (folder / 'agy_runtime/resources').chmod(0o755)
                atomic_json(folder / 'kernel.json', metadata, 0o444)
        if write_sender:
            runtime._write_sender_config(row, {
                'binding': {'account_id': account, 'environment_id': row['environment_id'],
                    'generation': row['generation'], 'release_id': release or self.labels['vibebench.release'],
                    'endpoint': 'http://127.0.0.1:8091', 'secret': 'synthetic-service-secret-32-bytes'},
                'proxy_url': 'http://127.0.0.1:9',
                'allowed_origin': 'https://cloudcode-pa.googleapis.com',
                'agy': {'protocol_version': 1, 'source_sha256': CANDIDATE_SHA256, 'binary_path': CANDIDATE_BINARY,
                    'module_root': f'/run/v3/agy-kernels/{identifier}', 'work_root': f'/native/agy/kernels/{identifier}',
                    'max_workers': 1, 'memory_mib': 768},
            })
        return identifier

    def seed_retired_1520_v2_environment(self, runtime: AccountRuntime, account: int, *,
                                         write_sender: bool = True, release: str | None = None) -> str:
        """在指定运行时落盘存量 1.5.20 V2 登记与发送配置，用于测试只读解析、退役拦截与自动收敛。
        @param runtime 目标运行时。
        @param account 网关账号。
        @param write_sender 是否写入 sender.json。
        @param release 可选批次号。
        @return 历史 1.5.20 V2 摘要。
        """
        row = self.rows[account]
        root = runtime._root(row)
        sender = root / 'runtime/sender'
        parent = sender / KERNEL_FOLDER
        parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        sender.chmod(0o755)
        parent.chmod(0o755)
        files = {}
        with tempfile.TemporaryDirectory(dir=parent) as tmp:
            pkg = Path(tmp) / 'agy_runtime'
            pkg.mkdir(parents=True, mode=0o755)
            modules = {
                '__init__.py': b'',
                'adapter.py': b'VERSION = 2\n',
                'interactive.py': b'SOURCE_VERSION = "1.5.20"\n',
                'storage.py': b'VERSION = 2\n',
                'tui_catalog.py': b'VERSION = 2\n',
                'tui_supervisor.py': b'VERSION = 2\n',
                'adapter.json': b'{"backend":"agy_tui"}\n',
            }
            for name, data in modules.items():
                path = pkg / name
                path.write_bytes(data)
                path.chmod(0o444)
                files[name] = hashlib.sha256(data).hexdigest()
            metadata = {
                'backend': 'agy_tui', 'protocol_version': 2,
                'source_version': '1.5.20', 'source_sha256': CANDIDATE_SHA256,
                'files': files,
            }
            identifier = _identity(metadata)
            folder = parent / identifier
            if not folder.exists():
                folder.mkdir(mode=0o755)
                copytree(pkg, folder / 'agy_runtime')
                (folder / 'agy_runtime').chmod(0o755)
                atomic_json(folder / 'kernel.json', metadata, 0o444)
        if write_sender:
            runtime._write_sender_config(row, {
                'binding': {'account_id': account, 'environment_id': row['environment_id'],
                    'generation': row['generation'], 'release_id': release or self.labels['vibebench.release'],
                    'endpoint': 'http://127.0.0.1:8091', 'secret': 'synthetic-service-secret-32-bytes'},
                'proxy_url': 'http://127.0.0.1:9',
                'allowed_origin': 'https://cloudcode-pa.googleapis.com',
                'agy': {'protocol_version': 2, 'backend': 'agy_tui', 'adapter_revision': identifier,
                    'source_sha256': CANDIDATE_SHA256, 'binary_path': CANDIDATE_BINARY,
                    'module_root': f'/run/v3/agy-kernels/{identifier}', 'work_root': f'/native/agy/kernels/{identifier}',
                    'max_workers': 1, 'memory_mib': 768},
            })
        return identifier

    def test_release_first_choice_v2_isolation_and_v1_rejection(self) -> None:
        """冷环境登记唯一 1.6.1 V2 预设，独立账号隔离，且拒绝登记或切换到已退役 V1 与 1.5.20 V2。@return 无。"""
        self.assertEqual([], self.read(17)['candidates'])
        self.assertEqual([], self.read(18)['candidates'])
        self.apply(18, '1.6.1-v2')
        self.assertEqual([], self.read(17)['candidates'])
        self.assertEqual([PRESET_KERNELS['1.6.1-v2']], self.read(18)['candidates'])
        self.assert_preset(18, '1.6.1-v2')

        # 拒绝通过 stage() 登记 V1 包。
        v1_source = self.root / 'v1-source'
        self.seed_retired_v1_package(v1_source)
        with self.assertRaisesRegex(ValueError, '已退役'):
            stage(v1_source, self.runtime._root(self.rows[17]) / 'runtime/sender')

        # 存量 V1 账号只读展示历史身份，但不进入可选候选，且无法被再次指定为目标。
        v1_id = self.seed_retired_v1_environment(self.runtime, 17)
        catalog = self.read(17)
        self.assertEqual([], catalog['candidates'])
        self.assertEqual({'kernel': v1_id, 'preset': None, 'source_version': '1.5.20', 'backend': 'agy'},
            catalog['selection']['current'])
        self.assertEqual(422, self.submit(17, '1.5.20-v1').status_code)
        self.assertEqual(422, self.submit(17, '1.5.20-v2').status_code)

        # 存量 1.5.20-v2 盘面也可只读解析，不进可选候选；管理员可热切至 1.6.1-v2，且无法再切回 1.5.20-v2 摘要。
        v1520_id = self.seed_retired_1520_v2_environment(self.runtime, 17)
        catalog_1520 = self.read(17)
        self.assertEqual([], catalog_1520['candidates'])
        self.assertEqual({'kernel': v1520_id, 'preset': None, 'source_version': '1.5.20', 'backend': 'agy_tui'},
            catalog_1520['selection']['current'])

        # 管理员可将存量 1.5.20 账号热切至现役 1.6.1-v2；切换后再向同一账号提交磁盘仍存的 V1 或 1.5.20 V2 摘要，必须返回精确退役错误。
        self.apply(17, '1.6.1-v2')
        self.assert_preset(17, '1.6.1-v2')
        self.assertEqual(PRESET_KERNELS['1.6.1-v2'],
            self.runtime.read_sender_configuration(self.rows[17])['agy']['adapter_revision'])
        for retired_digest in (v1_id, v1520_id):
            rejected = self.client.post(self.path(17), json={'expected_generation': self.rows[17]['generation'],
                'expected_kernel': PRESET_KERNELS['1.6.1-v2'], 'kernel': retired_digest})
            self.assertEqual(409, rejected.status_code)
            self.assertEqual(RETIRED_KERNEL_ERROR, rejected.json()['detail'])
        self.assert_preset(17, '1.6.1-v2')
        rows = self.client.get('/api/environments', params={'agy_accounts': 18}).json()
        self.assertEqual([18], [row['gateway_account_id'] for row in rows])
        self.assertEqual('1.6.1-v2', rows[0]['agy_kernel']['current']['preset'])
        self.assertEqual({}, self.leases)

    def test_cold_product_choice_enters_first_transport_binding(self) -> None:
        """首次创建角色时复用已保存 1.6.1 V2 内核，并返回对应真实配置。@return 无。"""
        self.apply(17, '1.6.1-v2')
        row = self.rows[17]
        configuration = {'account_id':17, 'platform':'antigravity', 'auth_type':'oauth', 'status':'active',
            'credential_state': {'phase':'ready'}, 'proxy_url':'http://127.0.0.1:9', 'concurrency':1}

        def create(runtime, environment, account, _name, _write):
            options = account['agy_sender']
            self.assertEqual(PRESET_KERNELS['1.6.1-v2'], options['adapter_revision'])
            runtime._update(environment, generation=1)
            runtime._write_sender_config(environment, {'binding': {'account_id':17,
                'environment_id':environment['environment_id'], 'generation':1,
                'release_id': self.labels['vibebench.release']}, 'agy':options})

        with patch.object(self.runtime.gateway, '_request', return_value=configuration), \
                patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_wait_network'), \
                patch.object(self.runtime, '_sender_active', return_value=0), \
                patch('agy_environment.create_environment', side_effect=create) as create_roles:
            binding = transport(self.runtime, row['gateway_account_id'], allow_eviction=False)
        create_roles.assert_called_once()
        self.assertEqual('agy_tui', binding['agy_request_backend'])
        if self.labels.get('vibebench.agy-progress-prompt-protocol') == '1':
            self.assertEqual(1, binding['agy_progress_prompt_protocol'])
        else:
            self.assertNotIn('agy_progress_prompt_protocol', binding)
        if self.labels.get('vibebench.agy-subagent-prompt-protocol') == '1':
            self.assertEqual(1, binding['agy_subagent_prompt_protocol'])
        else:
            self.assertNotIn('agy_subagent_prompt_protocol', binding)
        self.assertEqual(1, binding['generation'])
        self.assert_preset(17, '1.6.1-v2')

    def test_tui_stream_binding_requires_image_label_and_registered_kernel(self) -> None:
        """V2 长流预算由镜像标签与已登记内核的能力文件共同开启。@return 无。"""
        if self.image_name:
            self.skipTest('真实镜像标签固定，本用例使用合成标签切换')
        for account, label in ((17, None), (18, '1800')):
            if label:
                self.labels['vibebench.agy-tui-stream-seconds'] = label
            self.apply(account, '1.6.1-v2')
            configuration = {'account_id':account, 'platform':'antigravity', 'auth_type':'oauth', 'status':'active',
                'credential_state': {'phase':'ready'}, 'proxy_url':'http://127.0.0.1:9', 'concurrency':1}

            def create(runtime, environment, sender, _name, _write, account=account):
                runtime._update(environment, generation=1)
                runtime._write_sender_config(environment, {'binding': {'account_id':account,
                    'environment_id':environment['environment_id'], 'generation':1,
                    'release_id': self.labels['vibebench.release']}, 'agy':sender['agy_sender']})

            with patch.object(self.runtime.gateway, '_request', return_value=configuration), \
                    patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_wait_network'), \
                    patch.object(self.runtime, '_sender_active', return_value=0), \
                    patch('agy_environment.create_environment', side_effect=create):
                binding = transport(self.runtime, self.rows[account]['gateway_account_id'], allow_eviction=False)
            if label:
                self.assertEqual(1800, binding['agy_tui_stream_seconds'])
            else:
                # 旧镜像缺少标签时沿原生成预算，网关不开启长流。
                self.assertNotIn('agy_tui_stream_seconds', binding)

    def test_auto_compact_and_subagent_binding_require_image_label_and_registered_kernel(self) -> None:
        """核对 V2 自动压缩阈值与子代理提示能力的独立镜像标签协商。@return 无。"""
        if self.image_name:
            self.skipTest('真实镜像标签固定，本用例使用合成标签切换')
        prompt_label = 'vibebench.agy-subagent-prompt-protocol'
        for account, compact_label, subagent_label in ((17, None, None), (18, '1', '1')):
            if compact_label:
                self.labels['vibebench.agy-auto-compact-protocol'] = compact_label
            else:
                self.labels.pop('vibebench.agy-auto-compact-protocol', None)
            if subagent_label:
                self.labels[prompt_label] = subagent_label
            else:
                self.labels.pop(prompt_label, None)
            self.apply(account, '1.6.1-v2')
            configuration = {'account_id':account, 'platform':'antigravity', 'auth_type':'oauth', 'status':'active',
                'credential_state': {'phase':'ready'}, 'proxy_url':'http://127.0.0.1:9', 'concurrency':1}

            def create(runtime, environment, sender, _name, _write, account=account):
                runtime._update(environment, generation=environment['generation'] + 1)
                runtime._write_sender_config(environment, {'binding': {'account_id':account,
                    'environment_id':environment['environment_id'], 'generation':environment['generation'],
                    'release_id': self.labels['vibebench.release']}, 'agy':sender['agy_sender']})

            with patch.object(self.runtime.gateway, '_request', return_value=configuration), \
                    patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_wait_network'), \
                    patch.object(self.runtime, '_sender_active', return_value=0), \
                    patch('agy_environment.create_environment', side_effect=create):
                binding = transport(self.runtime, self.rows[account]['gateway_account_id'], allow_eviction=False)
            if compact_label:
                self.assertEqual(1, binding['agy_auto_compact_protocol'])
            else:
                self.assertNotIn('agy_auto_compact_protocol', binding)
            if subagent_label:
                self.assertEqual(1, binding['agy_subagent_prompt_protocol'])
            else:
                self.assertNotIn('agy_subagent_prompt_protocol', binding)

    def test_credential_relay_binding_requires_image_label_and_registered_kernel(self) -> None:
        """受管刷新能力由镜像标签与 V2 内核的刷新代理模块共同开启。@return 无。"""
        if self.image_name:
            self.skipTest('真实镜像标签固定，本用例使用合成标签切换')
        for account, label in ((17, None), (18, '1')):
            if label:
                self.labels['vibebench.agy-credential-relay-protocol'] = label
            else:
                self.labels.pop('vibebench.agy-credential-relay-protocol', None)
            self.apply(account, '1.6.1-v2')
            configuration = {'account_id':account, 'platform':'antigravity', 'auth_type':'oauth', 'status':'active',
                'credential_state': {'phase':'ready'}, 'proxy_url':'http://127.0.0.1:9', 'concurrency':1}

            def create(runtime, environment, sender, _name, _write, account=account):
                runtime._update(environment, generation=environment['generation'] + 1)
                runtime._write_sender_config(environment, {'binding': {'account_id':account,
                    'environment_id':environment['environment_id'], 'generation':environment['generation'],
                    'release_id': self.labels['vibebench.release']}, 'agy':sender['agy_sender']})

            with patch.object(self.runtime.gateway, '_request', return_value=configuration), \
                    patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_wait_network'), \
                    patch.object(self.runtime, '_sender_active', return_value=0), \
                    patch('agy_environment.create_environment', side_effect=create):
                binding = transport(self.runtime, self.rows[account]['gateway_account_id'], allow_eviction=False)
            if label:
                self.assertEqual(1, binding['agy_credential_relay_protocol'])
            else:
                self.assertNotIn('agy_credential_relay_protocol', binding)

    def test_sender_body_zstd_binding_follows_account_image_label(self) -> None:
        """镜像携带 sender-body-zstd-protocol=1 时在绑定中声明压缩能力，旧镜像省略该能力位。@return 无。"""
        if self.image_name:
            self.skipTest('真实镜像标签固定，本用例使用合成标签切换')
        for account, label in ((17, None), (18, '1')):
            if label:
                self.labels['vibebench.sender-body-zstd-protocol'] = label
            else:
                self.labels.pop('vibebench.sender-body-zstd-protocol', None)
            self.apply(account, '1.6.1-v2')
            configuration = {'account_id': account, 'platform': 'antigravity', 'auth_type': 'oauth', 'status': 'active',
                'credential_state': {'phase': 'ready'}, 'proxy_url': 'http://127.0.0.1:9', 'concurrency': 1}

            def create(runtime, environment, sender, _name, _write, account=account):
                runtime._update(environment, generation=environment['generation'] + 1)
                runtime._write_sender_config(environment, {'binding': {'account_id': account,
                    'environment_id': environment['environment_id'], 'generation': environment['generation'],
                    'release_id': self.labels['vibebench.release']}, 'agy': sender['agy_sender']})

            with patch.object(self.runtime.gateway, '_request', return_value=configuration), \
                    patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_wait_network'), \
                    patch.object(self.runtime, '_sender_active', return_value=0), \
                    patch('agy_environment.create_environment', side_effect=create):
                binding = transport(self.runtime, self.rows[account]['gateway_account_id'], allow_eviction=False)
            if label:
                self.assertEqual(1, binding['sender_body_zstd_protocol'])
            else:
                self.assertNotIn('sender_body_zstd_protocol', binding)

    def test_pdf_render_binding_requires_image_label_and_registered_kernel(self) -> None:
        """PDF 渲染能力位须同时具备账号镜像标签与已选 V2 内核的 pdf_render.py，防止旧钉选内核放行裸 PDF。@return 无。"""
        if self.image_name:
            self.skipTest('真实镜像标签固定，本用例使用合成标签切换')
        for account, label, include_module in ((17, None, True), (18, '1', True), (18, '1', False)):
            with self.subTest(account=account, label=label, include_module=include_module):
                if label:
                    self.labels['vibebench.agy-pdf-render-protocol'] = label
                else:
                    self.labels.pop('vibebench.agy-pdf-render-protocol', None)
                self.apply(account, '1.6.1-v2')
                configuration = {'account_id': account, 'platform': 'antigravity', 'auth_type': 'oauth', 'status': 'active',
                    'credential_state': {'phase': 'ready'}, 'proxy_url': 'http://127.0.0.1:9', 'concurrency': 1}

                def create(runtime, environment, sender, _name, _write, account=account):
                    runtime._update(environment, generation=environment['generation'] + 1)
                    runtime._write_sender_config(environment, {'binding': {'account_id': account,
                        'environment_id': environment['environment_id'], 'generation': environment['generation'],
                        'release_id': self.labels['vibebench.release']}, 'agy': sender['agy_sender']})

                import agy_environment
                real_request_kernel = agy_environment.request_kernel

                def patched_request_kernel(*args, **kwargs):
                    kernel, meta = real_request_kernel(*args, **kwargs)
                    if not include_module:
                        meta = {**meta, 'files': {k: v for k, v in meta['files'].items() if k != 'pdf_render.py'}}
                    return kernel, meta

                with patch.object(self.runtime.gateway, '_request', return_value=configuration), \
                        patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_wait_network'), \
                        patch.object(self.runtime, '_sender_active', return_value=0), \
                        patch('agy_environment.create_environment', side_effect=create), \
                        patch('agy_environment.request_kernel', side_effect=patched_request_kernel):
                    binding = transport(self.runtime, self.rows[account]['gateway_account_id'], allow_eviction=False)
                if label and include_module:
                    self.assertEqual(1, binding['agy_pdf_render_protocol'])
                else:
                    self.assertNotIn('agy_pdf_render_protocol', binding)

    def test_new_release_first_wake_preserves_v2_and_converges_retired_v1_and_159(self) -> None:
        """跨批次首次启动保留现役 1.6.1 V2，并自动将原 1.5.20 V2、1.5.20 V1 与 1.5.9 账号收敛至 1.6.1 V2。@return 无。"""
        self.apply(17, '1.6.1-v2')
        self.attach_configuration(17)
        self.seed_retired_v1_environment(self.runtime, 18)
        register(self.runtime, 19)
        legacy = register(self.runtime, 20)
        self.runtime._write_sender_config(legacy, {'binding': {'account_id': 20,
            'environment_id': legacy['environment_id'], 'generation': legacy['generation'],
            'release_id': self.labels['vibebench.release']},
            'agy': {'module_root': '/opt/v3/python', 'source_sha256': LEGACY_SOURCE_SHA256}})
        row21 = register(self.runtime, 21)
        self.rows[21] = row21
        self.seed_retired_1520_v2_environment(self.runtime, 21)
        target_release = 'synthetic-agy-next'
        target_image = SimpleNamespace(id='synthetic-target', attrs={'Config': {'Labels': {
            **self.labels, 'vibebench.release': target_release, CANDIDATE_161_LABEL: 'agy_tui'}}})
        target_docker = Mock()
        target_docker.images.get.return_value = target_image
        target_docker.containers.create.return_value.get_archive.side_effect = self.docker_archive

        def configuration(_method, path):
            return {'account_id': int(path.split('/')[-2]), 'platform': 'antigravity', 'auth_type': 'oauth',
                'status': 'active', 'credential_state': {'phase': 'ready'},
                'proxy_url': 'http://127.0.0.1:9', 'concurrency': 1}

        def create(runtime, environment, account, _name, _write):
            runtime._update(environment, generation=environment['generation'] + 1)
            runtime._write_sender_config(environment, {'binding': {
                'account_id': account['cc2api_account_id'], 'environment_id': environment['environment_id'],
                'generation': environment['generation'], 'release_id': target_release},
                'agy': account['agy_sender']})

        with patch.object(self.runtime, 'release_id', target_release), \
                patch.object(self.runtime, 'client', target_docker), \
                patch.object(self.runtime.gateway, '_request', side_effect=configuration), \
                patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_wait_network'), \
                patch.object(self.runtime, '_sender_active', return_value=0), \
                patch('agy_environment.create_environment', side_effect=create):
            for account in (17, 18, 19, 20, 21):
                with self.subTest(account=account):
                    binding = transport(self.runtime, account)
                    self.assertEqual(target_release, binding['release_id'])
                    self.assertEqual('agy_tui', binding.get('agy_request_backend'))
                    row = self.client.get('/api/environments', params={'agy_accounts': account}).json()[0]
                    self.assertEqual(PRESET_KERNELS['1.6.1-v2'], row['agy_kernel']['current']['kernel'])
                    self.assertEqual('1.6.1-v2', row['agy_kernel']['current']['preset'])

    def test_retired_presets_release_pending_lease_and_reject_resubmission(self) -> None:
        """1.5.9、1.5.20-v1 与 1.5.20-v2 旧待切记录均可对账释放租约并收口报错，且原预设及旧摘要不可再提交。@return 无。"""
        row19 = register(self.runtime, 19)
        self.rows[19] = row19
        self.active[19] = 0
        for account, retired_preset, revision in ((17, '1.5.9', 'c' * 32), (18, '1.5.20-v1', 'd' * 32), (19, '1.5.20-v2', 'f' * 32)):
            with self.subTest(preset=retired_preset):
                row = self.rows[account]
                path = self.runtime.data / 'agy-kernel-selections' / (row['environment_id'] + '.json')
                path.parent.mkdir(exist_ok=True)
                record = {'account_id': account, 'generation': row['generation'], 'assignment_revision': 0,
                    'release': self.labels['vibebench.release'], 'expected_kernel': None,
                    'preset': retired_preset, 'revision': revision, 'error': None}
                atomic_json(path, record)
                self.leases[account] = {'owner': 'maintenance:agy-kernel:' + revision, 'generation': 'lease-fixture',
                    'phase': 'draining', 'expires_at': int(time.time()) - 1, 'exclusive': True}
                dispatch = Mock()
                reconcile(self.runtime, None, dispatch)
                dispatch.assert_not_called()
                self.assertNotIn(account, self.leases)
                self.assertEqual(RETIRED_KERNEL_ERROR, json.loads(path.read_text())['error'])
                view = self.read(account)['selection']
                self.assertEqual((None, RETIRED_KERNEL_ERROR), (view['pending'], view['error']))
                self.assertEqual(422, self.submit(account, retired_preset).status_code)
                response = self.client.post(self.path(account), json={'expected_generation': row['generation'],
                    'expected_kernel': None, 'kernel': None})
                self.assertEqual(409, response.status_code)
                self.assertEqual(RETIRED_KERNEL_ERROR, response.json()['detail'])
                self.apply(account, '1.6.1-v2')
                self.assert_preset(account, '1.6.1-v2')

    def test_mixed_version_running_v1_account_hot_switches_to_v2_from_target_image(self) -> None:
        """控制面升级后运行在旧版双内核镜像上的存量 V1 / 1.5.20 账号，首次热切 1.6.1 V2 从目标镜像提取归档并校验旧容器能力。@return 无。"""
        if self.image_name:
            self.skipTest('混合旧镜像热切使用合成新旧镜像对象')
        old_release = 'ci-162-1'
        v1_id = self.seed_retired_v1_environment(self.runtime, 17, release=old_release)
        row = self.rows[17]
        self.runtime._update(row, state='ready', sender_container_id='old-v1-sender')
        self.runtime._running_sender_active = Mock(return_value=0)
        old_image = SimpleNamespace(id='sha256:' + '1' * 64, attrs={'Config': {'Labels': {
            **self.labels, 'vibebench.release': old_release, CANDIDATE_161_LABEL: 'agy_tui'}}})
        new_image = SimpleNamespace(id='sha256:' + '2' * 64, attrs={'Config': {'Labels': {
            **self.labels, 'vibebench.release': self.labels['vibebench.release'], CANDIDATE_161_LABEL: 'agy_tui'}}})
        atomic_json(self.runtime._root(row) / 'runtime/account-image.json', {
            'schema_version': 1, 'environment_id': row['environment_id'], 'release': old_release,
            'reference': f'ghcr.io/silentflower/flower2api-account:v3-{old_release}',
            'image_id': old_image.id, 'protocol': 1,
        })
        old_sender = Mock(status='running', image=old_image, labels={'vibebench.release': old_release})
        old_sender.attrs = {'Config': {'Labels': old_image.attrs['Config']['Labels']}}
        old_sender.exec_run.return_value = SimpleNamespace(exit_code=0, output=b'')

        def create_archive_container(image_id, **kwargs):
            # 确认归档一定从新版目标镜像提取，绝不读取旧镜像的归档。
            self.assertEqual(new_image.id, image_id)
            container = Mock()
            container.get_archive.side_effect = self.docker_archive
            return container

        self.docker.images.get.return_value = new_image
        self.docker.containers.create.side_effect = create_archive_container
        gate_dir = self.root / 'update-gate'
        gate_dir.mkdir(exist_ok=True)
        with patch.dict(os.environ, {'V3_UPDATE_GATE_DIR': str(gate_dir)}), \
                patch('account_isolation.role_container', return_value=old_sender):
            selection_state = self.apply(17, '1.6.1-v2')
            self.assertEqual('1.6.1-v2', selection_state['current']['preset'])
            self.assert_preset(17, '1.6.1-v2')
        old_sender.exec_run.assert_called_once()
        self.assertEqual({}, self.leases)

        # 若旧运行镜像缺少 1.6.1 TUI_BACKEND，则热切在提取前直接拒绝，保留原配置。
        legacy_release = 'ci-160-1'
        v1_id_18 = self.seed_retired_v1_environment(self.runtime, 18, release=legacy_release)
        row_18 = self.rows[18]
        self.runtime._update(row_18, state='ready', sender_container_id='old-v1-only-sender')
        legacy_only_image = SimpleNamespace(id='sha256:' + '3' * 64, attrs={'Config': {'Labels': {
            **{k: v for k, v in self.labels.items() if k != CANDIDATE_161_LABEL},
            'vibebench.release': legacy_release, CANDIDATE_LABEL: 'agy_tui'}}})
        atomic_json(self.runtime._root(row_18) / 'runtime/account-image.json', {
            'schema_version': 1, 'environment_id': row_18['environment_id'], 'release': legacy_release,
            'reference': f'ghcr.io/silentflower/flower2api-account:v3-{legacy_release}',
            'image_id': legacy_only_image.id, 'protocol': 1,
        })
        legacy_sender = Mock(status='running', image=legacy_only_image, labels={'vibebench.release': legacy_release})
        legacy_sender.attrs = {'Config': {'Labels': legacy_only_image.attrs['Config']['Labels']}}
        with patch.dict(os.environ, {'V3_UPDATE_GATE_DIR': str(gate_dir)}), \
                patch('account_isolation.role_container', return_value=legacy_sender):
            rejected = self.submit(18, '1.6.1-v2')
        self.assertEqual(409, rejected.status_code)
        self.assertIn('未声明所选 1.6.1 内核能力', rejected.json()['detail'])
        self.assertEqual(v1_id_18, selection(self.runtime, row_18))

    def test_rollback_roundtrip_preserves_v162_compatible_config_and_selection(self) -> None:
        """旧版 1.5.20 待切收口后，热切至 1.6.1 V2 落盘的完整配置与目录清单保持契约兼容。@return 无。"""
        v1_id = self.seed_retired_v1_environment(self.runtime, 17)
        row = self.rows[17]
        revision = 'e' * 32
        selection_file = self.runtime.data / 'agy-kernel-selections' / (row['environment_id'] + '.json')
        selection_file.parent.mkdir(exist_ok=True)
        atomic_json(selection_file, {
            'account_id': 17, 'generation': row['generation'], 'assignment_revision': 0,
            'release': self.labels['vibebench.release'], 'expected_kernel': v1_id,
            'preset': '1.5.20-v2', 'revision': revision, 'error': None,
        })
        self.leases[17] = {'owner': 'maintenance:agy-kernel:' + revision, 'generation': 'lease-fixture',
            'phase': 'draining', 'expires_at': int(time.time()) - 1, 'exclusive': True}
        reconcile(self.runtime, None, Mock())
        self.assertEqual({}, self.leases)

        settled = json.loads(selection_file.read_text())
        self.assertEqual({'account_id', 'generation', 'assignment_revision', 'release',
            'expected_kernel', 'preset', 'revision', 'error'}, set(settled))
        self.assertEqual('1.5.20-v2', settled['preset'])
        self.assertEqual(RETIRED_KERNEL_ERROR, settled['error'])

        # 随后通过热切收敛为 1.6.1 V2，确认落盘完整 SenderConfig 与目录清单严格对齐 Rust 发送器契约。
        self.apply(17, '1.6.1-v2')
        sender_cfg = self.runtime.read_sender_configuration(row)
        self.assertEqual({'binding', 'proxy_url', 'allowed_origin', 'agy'}, set(sender_cfg))
        self.assertEqual({'account_id', 'environment_id', 'generation', 'release_id', 'endpoint', 'secret'},
            set(sender_cfg['binding']))
        self.assertTrue(sender_cfg['binding']['endpoint'].startswith('http://'))
        self.assertGreaterEqual(len(sender_cfg['binding']['secret']), 32)
        self.assertEqual('http://127.0.0.1:9', sender_cfg['proxy_url'])
        self.assertEqual('https://cloudcode-pa.googleapis.com', sender_cfg['allowed_origin'])
        agy_cfg = sender_cfg['agy']
        v2_id = PRESET_KERNELS['1.6.1-v2']
        self.assertEqual(2, agy_cfg['protocol_version'])
        self.assertEqual('agy_tui', agy_cfg['backend'])
        self.assertEqual(v2_id, agy_cfg['adapter_revision'])
        self.assertEqual(CANDIDATE_161_SHA256, agy_cfg['source_sha256'])
        self.assertEqual(CANDIDATE_161_BINARY, agy_cfg['binary_path'])
        self.assertEqual(f'/run/v3/agy-kernels/{v2_id}', agy_cfg['module_root'])
        self.assertEqual(f'/native/agy/kernels/{v2_id}', agy_cfg['work_root'])
        self.assertFalse(selection_file.exists())
        receipt = candidate_receipt(self.runtime._root(row), v2_id, verify=True)
        self.assertEqual({'backend', 'protocol_version', 'source_version', 'source_sha256', 'files'}, set(receipt))

    def test_legacy_remote_node_v1_candidates_are_filtered_and_rejected_centrally(self) -> None:
        """旧版远端节点返回混合候选目录时，中央 GET 过滤掉 V1 与 1.5.20 V2、POST 精确提交退役摘要在持租前拦截且现役 1.6.1 V2 正常通过。@return 无。"""
        row = self.rows[17]
        v1_id = '3' * 64
        v1520_id = '2' * 64
        v2_id = PRESET_KERNELS['1.6.1-v2']
        v2_alt = '4' * 64
        legacy_catalog = {
            'generation': row['generation'], 'kernel': v2_id,
            'candidates': [v1_id, v1520_id, v2_id, v2_alt],
            'candidate_implementations': {
                v1_id: {'backend': 'agy', 'source_version': '1.5.20'},
                v1520_id: {'backend': 'agy_tui', 'source_version': '1.5.20'},
                v2_id: {'backend': 'agy_tui', 'source_version': '1.6.1'},
                v2_alt: {'backend': 'agy_tui', 'source_version': '1.6.1'},
            },
            'current': {'kernel': v2_id, 'preset': '1.6.1-v2', 'source_version': '1.6.1', 'backend': 'agy_tui'},
            'tool_continuation_supported': True,
        }
        actions = []
        placement = Mock()
        placement.store.agy_assignment.return_value = {'phase': 'ready', 'revision': 3}

        def call(target_row, action, body):
            actions.append(action)
            if action == 'kernel-read':
                return True, dict(legacy_catalog)
            if action == 'kernel-apply':
                applied = body['change']['kernel']
                updated = {**legacy_catalog, 'kernel': applied,
                    'current': {'kernel': applied, 'preset': None, 'source_version': '1.6.1', 'backend': 'agy_tui'}}
                return True, {'catalog': updated}
            raise AssertionError(f'unexpected action {action}')

        placement.control.side_effect = call
        with patch.object(main, 'agy_placement', placement):
            observed = self.read(17)
            self.assertEqual([v2_id, v2_alt], observed['candidates'])
            self.assertNotIn(v1_id, observed['candidate_implementations'])
            self.assertNotIn(v1520_id, observed['candidate_implementations'])
            self.assertFalse(observed['tool_continuation_supported'])

            # 提交旧远端仍持有的 V1 或 1.5.20 V2 摘要：中央在持租和派发 kernel-apply 前直接拒绝。
            for retired_digest in (v1_id, v1520_id):
                actions.clear()
                rejected = self.client.post(self.path(17), json={'expected_generation': row['generation'],
                    'expected_kernel': v2_id, 'kernel': retired_digest})
                self.assertEqual(409, rejected.status_code)
                self.assertEqual(RETIRED_KERNEL_ERROR, rejected.json()['detail'])
                self.assertEqual(['kernel-read'], actions)
                self.assertEqual({}, self.leases)

            # 提交现役 1.6.1 V2 替代摘要：正常持租派发，返回目录也已过滤退役项。
            actions.clear()
            switched = self.client.post(self.path(17), json={'expected_generation': row['generation'],
                'expected_kernel': v2_id, 'kernel': v2_alt})
            self.assertEqual(200, switched.status_code, switched.text)
            self.assertEqual(v2_alt, switched.json()['kernel'])
            self.assertNotIn(v1_id, switched.json()['candidates'])
            self.assertNotIn(v1520_id, switched.json()['candidates'])
            self.assertEqual(['kernel-read', 'kernel-apply'], actions)
            self.assertEqual({}, self.leases)

    def test_insufficient_target_image_leaves_the_original_sender_running(self) -> None:
        """缺少已选 1.6.1 V2 能力的镜像在旧角色拆除前退出，同时核对存量 V1 / 1.5.20 V2 账号滚动升级预检会自动收敛至 1.6.1 V2。@return 无。"""
        self.apply(17, '1.6.1-v2')
        self.attach_configuration(17)
        row = self.rows[17]
        self.runtime._update(row, state='ready', container_id='old-cli',
            network_container_id='old-network', sender_container_id='old-sender')
        body = EnvironmentUpdate(operation_id='update', epoch='update-epoch', environment_id=row['environment_id'],
            generation=row['generation'], action='rollout')
        origin = {'image_id': 'sha256:' + 'a' * 64}
        target = 'sha256:' + 'b' * 64
        record = {'target_image_id': target, 'environments': {row['environment_id']: {
            'generation': row['generation'], 'account_id': None, 'gateway_account_id': 17, 'origin': origin,
            'roles': {'cli': 'old-cli', 'network': 'old-network', 'sender': 'old-sender'}}}}
        target_docker = Mock()
        target_docker.images.get.return_value = SimpleNamespace(attrs={'Config': {'Labels': {
            **{k: v for k, v in self.labels.items() if k != CANDIDATE_161_LABEL}, CANDIDATE_LABEL: 'agy_tui'}}})
        configuration = {'work_enabled': True, 'status': 'active', 'credential_state': {'phase': 'ready'}}
        with patch.object(self.runtime, 'client', target_docker), \
                patch.object(self.runtime.gateway, '_request', return_value=configuration), \
                patch('system_updates._rollout_lease', return_value=nullcontext()), \
                patch('system_updates.image_origin', return_value=origin), \
                patch('system_updates.sender_install_busy', return_value=False), \
                patch('system_updates.partial_restore_ready'), patch.object(self.runtime, '_stop_environment') as stop:
            with self.assertRaisesRegex(ValueError, '未声明所选 1.6.1 内核能力'):
                rollout_account(self.runtime, body, record)
        stop.assert_not_called()
        current = lookup_environment(self.runtime, row['environment_id'])
        self.assertEqual(('old-sender', 'ready', row['generation']),
            (current['sender_container_id'], current['state'], current['generation']))
        self.assertEqual(PRESET_KERNELS['1.6.1-v2'], selection(self.runtime, current))

        # 存量 V1 与 1.5.20 V2 账号执行重建预检时，均从目标镜像自动准备并核验 1.6.1 V2。
        self.seed_retired_v1_environment(self.runtime, 18)
        row_18 = self.rows[18]
        from agy_kernel import verify_rebuild_kernel
        verify_rebuild_kernel(self.runtime, row_18, self.image_name or 'synthetic-image')
        self.assertEqual([PRESET_KERNELS['1.6.1-v2']], self.read(18)['candidates'])
        row_22 = register(self.runtime, 22)
        self.rows[22] = row_22
        self.seed_retired_1520_v2_environment(self.runtime, 22)
        verify_rebuild_kernel(self.runtime, row_22, self.image_name or 'synthetic-image')
        self.assertEqual([PRESET_KERNELS['1.6.1-v2']], self.read(22)['candidates'])

    def test_configured_v2_is_distinct_from_an_unobserved_running_version(self) -> None:
        """发送器还未报告时，保留已选 1.6.1 V2 并显示运行版本待观测。@return 无。"""
        self.apply(17, '1.6.1-v2')
        self.attach_configuration(17)
        row = self.client.get('/api/environments', params={'agy_accounts': 17}).json()[0]
        self.assertEqual('1.6.1-v2', row['agy_kernel']['current']['preset'])
        self.assertIsNone(row['agy_runtime'].get('version'))
        self.assertIsNone(row['agy_runtime'].get('source_sha256'))
        self.assertNotIn('loaded_kernel', row['agy_runtime'])
        stored = self.runtime.read_sender_configuration(self.rows[17])
        stored['binding'].update(endpoint='http://127.0.0.1:9', secret='synthetic')
        self.runtime._write_sender_config(self.rows[17], stored)
        status = {'environment_id': row['environment_id'], 'generation': row['generation'], 'active': 0,
            'agy': {'state': 'ready', 'module_root': stored['agy']['module_root'], 'source_sha256': CANDIDATE_161_SHA256}}
        with patch.object(self.runtime, 'role_status', return_value={'sender': 'running'}), \
                patch('agy_environment.build_opener') as opener:
            opener.return_value.open.return_value.__enter__.return_value.read.return_value = json.dumps(status).encode()
            row = self.client.get('/api/environments', params={'agy_accounts': 17}).json()[0]
        self.assertEqual('1.6.1', row['agy_runtime']['version'])
        self.assertEqual(PRESET_KERNELS['1.6.1-v2'], row['agy_runtime']['loaded_kernel'])

    def test_active_generation_and_sender_tool_wait_reconcile(self) -> None:
        """原请求和工具等待分别阻止存量 V1 切换至 1.6.1 V2，后台排空后自动提交。@return 无。"""
        self.seed_retired_v1_environment(self.runtime, 17)
        original = self.runtime.read_sender_configuration(self.rows[17])
        self.active[17] = 1
        physical = Mock(return_value=0)
        self.runtime._running_sender_active = physical
        saved = self.apply(17, '1.6.1-v2')
        self.assertEqual('1.6.1-v2', saved['pending'])
        self.assertEqual(saved, self.read(17)['selection'])
        self.assertEqual(original, self.runtime.read_sender_configuration(self.rows[17]))
        self.assertEqual({}, self.leases)
        self.active[17] = 0
        physical.return_value = 1
        reconcile(self.runtime, None, main._agy_kernel_control)
        self.assertEqual(saved, self.read(17)['selection'])
        self.assertEqual(original, self.runtime.read_sender_configuration(self.rows[17]))
        physical.return_value = 0

        async def wait_for_reconcile() -> None:
            while self.read(17)['selection']['revision'] is not None:
                await asyncio.sleep(0.05)

        async def run_background() -> None:
            worker = asyncio.create_task(main._agy_kernel_reconcile_loop())
            try:
                await asyncio.wait_for(wait_for_reconcile(), timeout=8)
            finally:
                worker.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await worker

        asyncio.run(run_background())
        self.assert_preset(17, '1.6.1-v2')
        self.assertEqual({}, self.leases)

    def test_reconcile_forces_switch_after_bounded_drain(self) -> None:
        """后台切换先挡住新请求并限时等待，超时后中断原发送器再提交，不再无限等账号空闲。@return 无。"""
        self.seed_retired_v1_environment(self.runtime, 17)
        self.active[17] = 1
        self.runtime._running_sender_active = Mock(return_value=0)
        saved = self.apply(17, '1.6.1-v2')
        # 改选请求只试一次空闲切换，忙时立即返回待切。
        self.assertEqual('1.6.1-v2', saved['pending'])
        self.assertEqual({}, self.leases)
        interrupted = []

        def control(row, action, body):
            if action == 'kernel-interrupt':
                # 中断时排他许可已经挡住新请求，只有已接纳的请求被打断。
                self.assertEqual('draining', self.leases[17]['phase'])
                interrupted.append(row['environment_id'])
                self.active[17] = 0
                return {}
            return main._agy_kernel_control(row, action, body)

        with patch('agy_kernel.FORCE_DRAIN_SECONDS', 1), patch('agy_kernel.FORCE_SETTLE_SECONDS', 1):
            reconcile(self.runtime, None, control)
        self.assertEqual([self.rows[17]['environment_id']], interrupted)
        self.assert_preset(17, '1.6.1-v2')
        self.assertEqual({}, self.leases)

    def test_forced_switch_interrupts_sender_held_tool_wait_inside_the_lease(self) -> None:
        """网关已无活动但发送器仍持有工具等待时，在同一排他许可内中断并重新提交。@return 无。"""
        self.seed_retired_v1_environment(self.runtime, 17)
        self.active[17] = 1
        physical = Mock(return_value=1)
        self.runtime._running_sender_active = physical
        self.apply(17, '1.6.1-v2')
        self.active[17] = 0
        phases = []

        def control(row, action, body):
            if action == 'kernel-interrupt':
                phases.append(self.leases[17]['phase'])
                physical.return_value = 0
                return {}
            return main._agy_kernel_control(row, action, body)

        with patch('agy_kernel.FORCE_DRAIN_SECONDS', 1), patch('agy_kernel.FORCE_SETTLE_SECONDS', 1):
            reconcile(self.runtime, None, control)
        self.assertEqual(['claimed'], phases)
        self.assert_preset(17, '1.6.1-v2')
        self.assertEqual({}, self.leases)

    def test_force_switch_renews_lease_during_interrupt(self) -> None:
        """让中断等到线程续租再返回，核对续租线程退出及认领许可的释放。@return 无。"""
        started, renewed, done = Event(), Event(), Event()
        renewers = []

        def wait(interval):
            self.assertEqual(10, interval)
            # 首次触发由中断开始同步，后续等待真实的退出信号。
            if renewed.is_set():
                return done.wait(2)
            return not started.wait(2) or done.is_set()

        def request(method, path, body=None):
            result = self.gateway_request(method, path, body)
            if body and body['operation'] == 'heartbeat' and started.is_set() and not renewed.is_set():
                renewers.append(current_thread())
                renewed.set()
            return result

        def interrupt():
            started.set()
            self.assertTrue(renewed.wait(2))

        apply = Mock(side_effect=[{'busy': True}, {'busy': False}])
        self.gateway._request.reset_mock()
        with (patch('agy_kernel.Event', return_value=SimpleNamespace(wait=wait, set=done.set)),
              patch.object(self.gateway._request, 'side_effect', request)):
            result = force_switch_lease(self.runtime, self.rows[17], 'synthetic-switch', interrupt, apply)
        operations = [call.args[2]['operation'] for call in self.gateway._request.call_args_list if len(call.args) == 3]
        self.assertEqual(['prepare', 'claim', 'heartbeat', 'heartbeat', 'heartbeat', 'release'], operations)
        self.assertEqual({'busy': False}, result)
        self.assertTrue(done.is_set())
        self.assertFalse(renewers[0].is_alive())
        self.assertEqual({}, self.leases)

    def test_forced_switch_waits_when_the_node_cannot_interrupt(self) -> None:
        """旧节点不认识中断操作时保留待切和原配置，释放许可后等原请求自然收口。@return 无。"""
        self.seed_retired_v1_environment(self.runtime, 17)
        original = self.runtime.read_sender_configuration(self.rows[17])
        self.active[17] = 1
        self.runtime._running_sender_active = Mock(return_value=0)
        saved = self.apply(17, '1.6.1-v2')

        def control(row, action, body):
            if action == 'kernel-interrupt':
                raise ValueError('节点不支持该操作')
            return main._agy_kernel_control(row, action, body)

        with patch('agy_kernel.FORCE_DRAIN_SECONDS', 1), patch('agy_kernel.FORCE_SETTLE_SECONDS', 1):
            reconcile(self.runtime, None, control)
        self.assertEqual(saved, self.read(17)['selection'])
        self.assertIsNone(saved['error'])
        self.assertEqual(original, self.runtime.read_sender_configuration(self.rows[17]))
        self.assertEqual({}, self.leases)

    def test_reject_stale_revision_generation_and_cross_account_scope(self) -> None:
        """两个编辑者、过时代次与其他账号均只能变更当前授权选择。@return 无。"""
        self.assertEqual(409, self.submit(17, '1.6.1-v2', expected_account_id=18).status_code)
        self.assertEqual(409, self.submit(17, '1.6.1-v2', expected_generation=99).status_code)
        self.active[17] = 1
        self.apply(17, '1.6.1-v2')
        self.assertEqual(409, self.submit(17, '1.6.1-v2', expected_revision=None).status_code)
        self.assertEqual('1.6.1-v2', self.read(17)['selection']['pending'])
        self.assertIsNone(self.read(18)['selection']['current']['preset'])

    def test_missing_or_changed_archive_fails_without_fictitious_selection(self) -> None:
        """缺档与同长度篡改均保留实际选择，恢复配套后可重试。@return 无。"""
        if self.image_name:
            self.skipTest('归档注入故障使用合成 Docker 响应')
        image = self.docker.containers.create.return_value
        image.get_archive.side_effect = NotFound('synthetic missing')
        response = self.submit(17, '1.6.1-v2')
        self.assertEqual(409, response.status_code)
        self.assertIn('缺少', response.json()['detail'])
        self.assertIsNone(self.read(17)['selection']['current']['preset'])
        original = self.archive
        self.archive = original[:-1] + bytes([original[-1] ^ 1])
        image.get_archive.side_effect = self.docker_archive
        self.assertEqual(409, self.submit(17, '1.6.1-v2').status_code)
        self.assertIn('摘要失配', self.read(17)['selection']['error'])
        self.assertEqual([], self.read(17)['candidates'])
        self.archive = original
        self.apply(17, '1.6.1-v2')
        self.assert_preset(17, '1.6.1-v2')

    def _seed_running_161_v2(self, account: int, tag: str) -> tuple[str, Mock]:
        """在当前账号落盘一个自定义修订的 1.6.1-v2 候选与运行中发送器配置，供双监督器热切测试。"""
        row = self.rows[account]
        root = self.runtime._root(row)
        sender_dir = root / 'runtime/sender'
        pkg = self.root / f'pkg-161-{account}-{tag}'
        pkg.mkdir(parents=True, exist_ok=True)
        for name, content in {
            '__init__.py': b'',
            'adapter.py': f'TAG = {tag!r}\n'.encode(),
            'interactive.py': b'SOURCE = "1.6.1"\n',
            'storage.py': b'STORAGE = 2\n',
            'tui_catalog.py': b'CATALOG = 2\n',
            'tui_supervisor.py': b'SUPERVISOR = 2\n',
            'adapter.json': b'{"backend":"agy_tui","source_version":"1.6.1"}\n',
        }.items():
            (pkg / name).write_bytes(content)
        sender_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
        identifier = stage(pkg, sender_dir)
        metadata = candidate_receipt(root, identifier, verify=True)
        options = configured_paths({'max_workers': 2, 'memory_mib': 768}, identifier, metadata, self.labels)
        self.runtime._write_sender_config(row, {
            'binding': {
                'account_id': account,
                'environment_id': row['environment_id'],
                'generation': row['generation'],
                'release_id': self.labels['vibebench.release'],
                'endpoint': 'http://127.0.0.1:8091',
                'secret': 'synthetic-service-secret-32-bytes',
            },
            'proxy_url': 'http://127.0.0.1:9',
            'allowed_origin': 'https://cloudcode-pa.googleapis.com',
            'agy': options,
        })
        self.runtime._update(row, sender_container_id=f'sender-cid-{account}')
        self.rows[account] = lookup_environment(self.runtime, row['environment_id'])
        sender_container = Mock()
        sender_container.status = 'running'
        sender_container.image = self.docker.images.get.return_value
        sender_container.exec_run.return_value = SimpleNamespace(exit_code=0, output=b'')
        return identifier, sender_container

    def test_hot_switch_busy_v2_account_skips_lease_and_restart_and_rolls_back_on_reload_failure(self) -> None:
        """双监督器热切核实测：忙碌账号零租约/零重启热切成功；reload 失败时 CAS 还原配置并保留待切；满容保留待切；旧发送器自动回退。@return 无。"""
        if self.image_name:
            self.skipTest('使用合成发送器状态响应验证双监督器热切协议')
        base_rev, sender_container = self._seed_running_161_v2(17, 'old-v2')
        target_rev = PRESET_KERNELS['1.6.1-v2']
        self.active[17] = 2  # 账号处于忙碌态

        # 1. agy_hot_switch_protocol == 1：忙碌态热切零租约、零 sender.restart，显式经 /internal/agy/reload 完成切换。
        live_status = {
            'environment_id': self.rows[17]['environment_id'],
            'generation': self.rows[17]['generation'],
            'active': 2,
            'evidence_ok': True,
            'agy': {
                'state': 'ready',
                'agy_hot_switch_protocol': 1,
                'loaded_adapter_revision': base_rev,
                'selected_adapter_revision': base_rev,
                'draining_controllers': 0,
                'draining_active': 0,
                'draining_revisions': [],
                'max_draining_controllers': 2,
                'active': 2,
            },
        }
        reload_calls: list[str] = []

        def fake_reload(row, rev, *, timeout=20):
            reload_calls.append(rev)
            return {'reloaded': True, 'loaded_adapter_revision': rev, 'draining_controllers': 1, 'draining_active': 2}

        self.gateway._request.reset_mock()
        with (patch('account_isolation.role_container', return_value=sender_container),
              patch.object(self.runtime, '_sender_status', return_value=live_status),
              patch.object(self.runtime, '_sender_agy_reload', side_effect=fake_reload)):
            read_before = self.read(17)
            self.assertTrue(read_before['hot_switch_supported'])
            selected = self.apply(17, '1.6.1-v2')
        self.assertEqual([target_rev], reload_calls)
        self.assertIsNone(selected['pending'])
        self.assertIsNone(selected['error'])
        self.assertEqual('1.6.1-v2', selected['current']['preset'])
        self.assertEqual(target_rev, self.runtime.read_sender_configuration(self.rows[17])['agy']['adapter_revision'])
        # 严格零网关租约、零 sender.restart。
        self.gateway._request.assert_not_called()
        sender_container.restart.assert_not_called()

        # 2. reload 握手失败时必须按原配置 CAS 写回并确认原控制器保活，且绝不删除待切记录。
        rev_c, sender_c = self._seed_running_161_v2(18, 'old-v2-18')
        self.active[18] = 1
        status_18 = {
            'environment_id': self.rows[18]['environment_id'],
            'generation': self.rows[18]['generation'],
            'active': 1,
            'evidence_ok': True,
            'agy': {
                'state': 'ready',
                'agy_hot_switch_protocol': 1,
                'loaded_adapter_revision': rev_c,
                'selected_adapter_revision': rev_c,
                'draining_controllers': 0,
                'draining_active': 0,
                'draining_revisions': [],
                'max_draining_controllers': 2,
                'active': 1,
            },
        }
        reload_18_calls: list[str] = []

        def failing_reload(row, rev, *, timeout=20):
            reload_18_calls.append(rev)
            if rev == target_rev:
                raise ValueError('AGY 内核热加载被拒绝 (503): supervisor_ready 超时')
            return {'reloaded': True, 'loaded_adapter_revision': rev}

        self.gateway._request.reset_mock()
        with (patch('account_isolation.role_container', return_value=sender_c),
              patch.object(self.runtime, '_sender_status', return_value=status_18),
              patch.object(self.runtime, '_sender_agy_reload', side_effect=failing_reload)):
            resp_fail = self.submit(18, '1.6.1-v2')
            res = self.read(18)['selection']
        self.assertEqual(409, resp_fail.status_code)
        self.assertIn('supervisor_ready 超时', resp_fail.json()['detail'])
        # 第一次调用目标修订失败后，立即回滚配置并确认原修订 rev_c 仍在运行。
        self.assertEqual([target_rev, rev_c], reload_18_calls)
        self.assertEqual(rev_c, self.runtime.read_sender_configuration(self.rows[18])['agy']['adapter_revision'])
        self.assertIn('supervisor_ready 超时', res['error'])
        self.assertEqual(rev_c, res['current']['kernel'])
        self.assertIsNotNone(res['revision'], 'reload 失败后绝不能删除待切记录')
        self.gateway._request.assert_not_called()

        # 3. 排空监督器达到上限（draining_controllers == 2 且 active > draining_active）时保留待切不碰 sender.json。
        rev_full, sender_full = self._seed_running_161_v2(18, 'full-drain-18')
        # 清除上一步的错误记录以重新发起干净选择。
        (self.runtime.data / 'agy-kernel-selections' / f"{self.rows[18]['environment_id']}.json").unlink(missing_ok=True)
        full_status = {
            **status_18,
            'active': 3,
            'agy': {
                **status_18['agy'],
                'loaded_adapter_revision': rev_full,
                'selected_adapter_revision': rev_full,
                'draining_controllers': 2,
                'draining_active': 2,
                'draining_revisions': ['1' * 64, '2' * 64],
                'max_draining_controllers': 2,
                'active': 3,
            },
        }
        with (patch('account_isolation.role_container', return_value=sender_full),
              patch.object(self.runtime, '_sender_status', return_value=full_status),
              patch.object(self.runtime, '_sender_agy_reload') as reload_mock):
            res_full = self.apply(18, '1.6.1-v2')
        reload_mock.assert_not_called()
        self.assertEqual('1.6.1-v2', res_full['pending'])
        self.assertIsNone(res_full['error'])
        self.assertEqual(rev_full, self.runtime.read_sender_configuration(self.rows[18])['agy']['adapter_revision'])

        # 4. 旧发送器未声明 agy_hot_switch_protocol == 1 时自动退回既有 switch_lease 路径。
        (self.runtime.data / 'agy-kernel-selections' / f"{self.rows[18]['environment_id']}.json").unlink(missing_ok=True)
        legacy_status = {
            **status_18,
            'active': 0,
            'agy': {'state': 'ready', 'active': 0},
        }
        self.active[18] = 0
        self.gateway._request.reset_mock()
        with (patch('account_isolation.role_container', return_value=sender_full),
              patch.object(self.runtime, '_sender_status', return_value=legacy_status),
              patch.object(self.runtime, '_running_sender_active', return_value=0)):
            self.assertFalse(self.read(18)['hot_switch_supported'])
            res_legacy = self.apply(18, '1.6.1-v2')
        self.assertIsNone(res_legacy['pending'])
        self.assertEqual('1.6.1-v2', res_legacy['current']['preset'])
        # 确认确实走了网关排他租约路径。
        lease_ops = [call.args[2]['operation'] for call in self.gateway._request.call_args_list if len(call.args) == 3]
        self.assertIn('prepare', lease_ops)
        self.assertIn('claim', lease_ops)
        self.assertIn('release', lease_ops)

    def test_registration_outer_tar_keeps_padding_and_bounds_excess(self) -> None:
        """文件靠近 tar 记录末端时接受正常补齐，多余整条记录仍拒绝。@return 无。"""
        raw = b'x' * (tarfile.RECORDSIZE - tarfile.BLOCKSIZE)
        member = tarfile.TarInfo(REGISTRATION_ARCHIVE)
        member.size = len(raw)
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode='w') as writer:
            writer.addfile(member, io.BytesIO(raw))
        frame = archive.getvalue()
        self.assertGreater(len(frame), len(raw) + tarfile.RECORDSIZE)
        runtime = Mock()
        container = runtime.client.containers.create.return_value
        with patch('agy_kernel.REGISTRATION_BYTES', len(raw)), patch('agy_kernel.REGISTRATION_SHA256', hashlib.sha256(raw).hexdigest()):
            for data in (frame, frame + bytes(tarfile.RECORDSIZE)):
                container.get_archive.return_value = ((chunk for chunk in (data,)), {'size': len(raw)})
                if data == frame:
                    self.assertEqual(raw, _read_registration(runtime, SimpleNamespace(id='test')))
                else:
                    with self.assertRaisesRegex(ValueError, '长度失配'):
                        _read_registration(runtime, SimpleNamespace(id='test'))

    def test_historical_digest_remains_distinct_from_product_preset(self) -> None:
        """基线手工登记的同版 1.6.1 V2 摘要保持真实身份。@return 无。"""
        self.apply(17, '1.6.1-v2')
        self.attach_configuration(17)
        row = self.rows[17]
        folder = self.runtime._root(row) / 'runtime/sender'
        package = self.root / 'history'
        source = folder / 'agy-kernels' / PRESET_KERNELS['1.6.1-v2'] / 'agy_runtime'
        copytree(source, package)
        with (package / 'tui_supervisor.py').open('a') as stream:
            stream.write('\n# 历史登记版本标记\n')
        historical = stage(package, folder)
        response = self.client.post(self.path(17), json={'expected_generation': row['generation'],
            'expected_kernel': PRESET_KERNELS['1.6.1-v2'], 'kernel': historical})
        self.assertEqual(200, response.status_code, response.text)
        current = self.read(17)['selection']['current']
        self.assertEqual({'kernel':historical, 'preset':None, 'source_version':'1.6.1', 'backend':'agy_tui'}, current)
        (folder / 'agy-kernels' / historical / 'kernel.json').unlink()
        self.assertEqual({'kernel':historical, 'preset':None}, self.read(17)['selection']['current'])
        self.apply(17, '1.6.1-v2')
        self.assert_preset(17, '1.6.1-v2')

    def test_remote_scope_and_lost_apply_receipt_recover_actual_state(self) -> None:
        """所属节点执行登记及配置写入，中央恢复原租约和实际结果。@return 无。"""
        remote = self.make_runtime(self.root / 'remote')
        remote.gateway = Mock()
        remote.gateway._request.side_effect = AssertionError('节点仅接受中央许可')
        placement = Mock()
        placement.store.agy_assignment.return_value = {'phase':'ready','revision':3}
        def call(row, action, body):
            result = kernel_control(remote, row, action, body)
            if action == 'kernel-apply':
                raise NodeSshError('timeout')
            return True, result
        placement.control.side_effect = call
        with patch.object(main, 'agy_placement', placement):
            self.apply(17, '1.6.1-v2')
            self.assertIn(17, self.leases)
            self.assertEqual('1.6.1-v2', self.read(17)['selection']['current']['preset'])
            self.assertFalse(self.runtime._root(self.rows[17]).exists())
            self.assertEqual(PRESET_KERNELS['1.6.1-v2'], selection(remote, self.rows[17]))
            self.leases[17]['expires_at'] = int(time.time()) - 1
            reconcile(self.runtime, placement, main._agy_kernel_control)
            self.assertEqual({}, self.leases)
            self.assertIsNone(self.read(17)['selection']['revision'])

    def test_remote_exact_digest_selection_uses_central_lease_and_handles_busy_and_lost_receipt(self) -> None:
        """远端节点按精确 1.6.1 V2 摘要热切由中央持租并派发 kernel-apply，忙时释放租约、失联回执保留租约。@return 无。"""
        remote = self.make_runtime(self.root / 'remote-exact')
        remote.gateway = Mock()
        remote.gateway._request.side_effect = AssertionError('节点仅接受中央许可')
        remote._running_sender_active = Mock(return_value=1)
        row = self.rows[17]
        placement = Mock()
        placement.store.agy_assignment.return_value = {'phase': 'ready', 'revision': 3}
        actions = []
        drop_apply = False

        def call(target_row, action, body):
            actions.append(action)
            result = kernel_control(remote, target_row, action, body)
            if drop_apply and action == 'kernel-apply':
                raise NodeSshError('timeout')
            return True, result

        placement.control.side_effect = call
        with patch.object(main, 'agy_placement', placement):
            # 在远端先初始化 1.6.1 V2 发送配置，再登记一份非预设的自定义 1.6.1 V2 候选摘要。
            kernel_control(remote, row, 'kernel-stage', {'preset': '1.6.1-v2'})
            initial = PRESET_KERNELS['1.6.1-v2']
            metadata = candidate_receipt(remote._root(row), initial, verify=True)
            options = configured_paths({'max_workers': 1, 'memory_mib': 768}, initial, metadata, self.labels)
            remote._write_sender_config(row, {'binding': {'account_id': 17, 'environment_id': row['environment_id'],
                'generation': row['generation'], 'release_id': self.labels['vibebench.release']}, 'agy': options})
            folder = remote._root(row) / 'runtime/sender'
            package = self.root / 'remote-custom'
            copytree(folder / 'agy-kernels' / initial / 'agy_runtime', package)
            with (package / 'tui_supervisor.py').open('a') as stream:
                stream.write('\n# 远端自定义 V2 候选标记\n')
            custom = stage(package, folder)

            # 1. 远端发送器忙碌时返回 409，中央排他许可正常释放，配置不变。
            busy = self.client.post(self.path(17), json={'expected_generation': row['generation'],
                'expected_kernel': initial, 'kernel': custom})
            self.assertEqual(409, busy.status_code, busy.text)
            self.assertEqual({}, self.leases)
            self.assertEqual(initial, selection(remote, row))

            # 2. 远端发送器空闲时中央拿租约并派发 kernel-apply，不触碰远端 gateway 桩。
            remote._running_sender_active.return_value = 0
            switched = self.client.post(self.path(17), json={'expected_generation': row['generation'],
                'expected_kernel': initial, 'kernel': custom})
            self.assertEqual(200, switched.status_code, switched.text)
            self.assertEqual(custom, switched.json()['kernel'])
            self.assertEqual(custom, selection(remote, row))
            self.assertEqual({}, self.leases)
            self.assertNotIn('kernel-set', actions)
            self.assertIn('kernel-apply', actions)

            # 3. 远端写入后 SSH 失联返回 503，中央保留排他许可至到期。
            drop_apply = True
            lost = self.client.post(self.path(17), json={'expected_generation': row['generation'],
                'expected_kernel': custom, 'kernel': initial})
            self.assertEqual(503, lost.status_code, lost.text)
            self.assertIn(17, self.leases)
            self.assertEqual(initial, selection(remote, row))

    def test_reconcile_drains_without_environment_lock_and_unblocks_inflight_transport(self) -> None:
        """强制切核在锁内完成 prepare 后立即释放环境锁，在途 transport 可拿锁收口，消除 ABBA 死锁。@return 无。"""
        from threading import Lock, Thread

        self.seed_retired_v1_environment(self.runtime, 17)
        self.active[17] = 1
        self.runtime._running_sender_active = Mock(return_value=0)
        self.apply(17, '1.6.1-v2')

        # 使用不可重入 Lock 同时验证重获环境锁不会自死锁，并追踪每个租约/控制步骤是否持锁。
        raw_lock = Lock()
        held = Event()
        lease_lock_states = []
        control_lock_states = []
        inflight_done = Event()
        prepare_seen = Event()

        class TrackingLock:
            def acquire(self, blocking=True):
                ok = raw_lock.acquire(blocking=blocking)
                if ok:
                    held.set()
                return ok

            def release(self):
                held.clear()
                raw_lock.release()

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *args):
                self.release()

        tracker = TrackingLock()
        self.runtime.environment_lock = lambda _eid: tracker

        # 模拟已在 prepare 前通过网关准入（active=1）的在途请求，必须拿到 environment_lock 完成 transport 后才归零 active。
        def inflight_transport():
            prepare_seen.wait(timeout=5)
            with tracker:
                self.active[17] = 0
            inflight_done.set()

        base_request = self.gateway_request

        def gateway_spy(method, path, body=None):
            if body and body.get('operation') in ('prepare', 'heartbeat', 'claim', 'release'):
                lease_lock_states.append((body['operation'], held.is_set()))
                if body['operation'] == 'prepare':
                    prepare_seen.set()
            return base_request(method, path, body)

        interrupted = []

        def control_spy(row, action, body):
            control_lock_states.append((action, held.is_set()))
            if action == 'kernel-interrupt':
                interrupted.append(row['environment_id'])
            return main._agy_kernel_control(row, action, body)

        worker = Thread(target=inflight_transport, daemon=True)
        worker.start()
        with (patch.object(self.gateway._request, 'side_effect', gateway_spy),
              patch('agy_kernel.FORCE_DRAIN_SECONDS', 5),
              patch('agy_kernel.FORCE_SETTLE_SECONDS', 2)):
            reconcile(self.runtime, None, control_spy)
        worker.join(timeout=5)

        self.assertTrue(inflight_done.is_set(), '在途 transport 必须在排空期间拿到环境锁并完成收口')
        self.assertEqual([], interrupted, '在途请求自然收口后不应误触发 kernel-interrupt')
        self.assert_preset(17, '1.6.1-v2')
        self.assertEqual({}, self.leases)
        self.assertFalse(held.is_set())
        # prepare 必须在环境锁内完成（堵住旧 owner 竞态），heartbeat/claim/release 必须在锁外。
        self.assertIn(('prepare', True), lease_lock_states)
        for op, was_held in lease_lock_states:
            if op in ('heartbeat', 'claim', 'release'):
                self.assertFalse(was_held, f'租约阶段 {op} 不得持有 environment_lock')
        for action, was_held in control_lock_states:
            self.assertTrue(was_held, f'控制动作 {action} 必须持有 environment_lock')

    def test_reconcile_preserves_selection_and_recovers_when_lease_release_fails(self) -> None:
        """apply 成功但 finally 释放租约失败时保留待切记录，下一轮凭原 owner 恢复释放而非永久门禁。@return 无。"""
        from requests.exceptions import ConnectionError as RequestsConnectionError

        self.seed_retired_v1_environment(self.runtime, 17)
        self.active[17] = 1
        self.runtime._running_sender_active = Mock(return_value=0)
        saved = self.apply(17, '1.6.1-v2')
        self.active[17] = 0

        fail_release = True
        base_request = self.gateway_request

        def flaky_release(method, path, body=None):
            nonlocal fail_release
            if fail_release and body and body.get('operation') == 'release':
                fail_release = False
                raise RequestsConnectionError('gateway release timeout')
            return base_request(method, path, body)

        with patch.object(self.gateway._request, 'side_effect', flaky_release):
            reconcile(self.runtime, None, main._agy_kernel_control)

        # 内核虽已切换，但因 release 失败必须保留待切记录和原 revision 以便下一轮按原 owner 对账释放。
        self.assertIn(17, self.leases)
        self.assertEqual(saved['revision'], self.read(17)['selection']['revision'])

        # 租约到期后，下一轮 reconcile 凭保留的 owner 成功释放租约并清理待切记录。
        self.leases[17]['expires_at'] = int(time.time()) - 1
        reconcile(self.runtime, None, main._agy_kernel_control)
        self.assertEqual({}, self.leases)
        self.assertIsNone(self.read(17)['selection']['revision'])
        self.assert_preset(17, '1.6.1-v2')

    def test_reconcile_rechecks_revision_and_does_not_clobber_newer_selection(self) -> None:
        """排空期间若磁盘待切记录已被新 revision 替换，旧 reconcile 不得误中断、误写入或删掉新记录。@return 无。"""
        self.seed_retired_v1_environment(self.runtime, 17)
        self.active[17] = 1
        self.runtime._running_sender_active = Mock(return_value=0)
        old_saved = self.apply(17, '1.6.1-v2')
        selection_file = self.runtime.data / 'agy-kernel-selections' / (self.rows[17]['environment_id'] + '.json')
        new_revision = '9' * 32
        replaced = False
        base_request = self.gateway_request

        def overwrite_during_drain(method, path, body=None):
            nonlocal replaced
            res = base_request(method, path, body)
            if not replaced and body and body.get('operation') == 'heartbeat':
                replaced = True
                current_doc = json.loads(selection_file.read_text())
                atomic_json(selection_file, {**current_doc, 'revision': new_revision})
                self.active[17] = 0
            return res

        actions = []

        def spy_control(row, action, body):
            actions.append(action)
            return main._agy_kernel_control(row, action, body)

        with (patch.object(self.gateway._request, 'side_effect', overwrite_during_drain),
              patch('agy_kernel.FORCE_DRAIN_SECONDS', 2),
              patch('agy_kernel.FORCE_SETTLE_SECONDS', 1)):
            reconcile(self.runtime, None, spy_control)

        self.assertNotIn('kernel-interrupt', actions)
        self.assertNotIn('kernel-apply', actions)
        self.assertEqual({}, self.leases)
        self.assertEqual(new_revision, json.loads(selection_file.read_text())['revision'])
        self.assertNotEqual(old_saved['revision'], new_revision)


    @unittest.skipUnless(os.environ.get('AGY_KERNEL_TEST_IMAGE'), '需要带同批归档与 V2 内核依赖的本地镜像')
    def test_running_image_probes_official_v2_kernel(self) -> None:
        """在禁止联网的 Docker 发送器内执行 1.6.1 V2 启动探针和官方二进制核验。@return 无。"""
        self.seed_retired_v1_environment(self.runtime, 17)
        row = self.rows[17]
        self.runtime._running_sender_active = Mock(return_value=0)
        sender_root = self.runtime._root(row) / 'runtime/sender'
        container = self.docker.containers.run(self.image_name, detach=True, network_disabled=True,
            entrypoint=['/bin/sleep'], command=['infinity'], labels=role_labels(self.runtime, row, 'sender'),
            volumes={str(sender_root): {'bind':'/run/v3', 'mode':'ro'}})
        self.addCleanup(container.remove, force=True)
        self.runtime._update(row, sender_container_id=container.id)
        with patch('agy_kernel._probe_running', side_effect=ValueError('合成发送器启动检查失败')):
            response = self.submit(17, '1.6.1-v2')
        self.assertEqual(409, response.status_code, response.text)
        self.assertIn('启动检查失败', self.read(17)['selection']['error'])
        self.assertEqual({}, self.leases)
        self.apply(17, '1.6.1-v2')
        self.assert_preset(17, '1.6.1-v2')
        config = self.runtime.read_sender_configuration(row)['agy']
        self.assertEqual(CANDIDATE_161_SHA256, config['source_sha256'])
        self.assertEqual('agy_tui', config['backend'])

    def test_sole_161_preset_guards_image_label_and_rejects_retired_1520(self) -> None:
        """唯一现役预设为 1.6.1-v2：缺少 1.6.1 标签时受控拒绝（409），切回已退役 1.5.20-v2 直接 422 拒绝。@return 无。"""
        row = self.rows[17]
        # 1. 目标镜像未声明 vibebench.agy-runtime-161-candidates 时，切换 1.6.1-v2 必须受控失败（409）。
        self.labels.pop(CANDIDATE_161_LABEL, None)
        rejected = self.submit(17, '1.6.1-v2')
        self.assertEqual(409, rejected.status_code, rejected.text)
        self.assertIn('1.6.1', rejected.text)

        # 2. 镜像声明 1.6.1 能力后，正常切换至 1.6.1-v2 并核对执行体身份；再提 1.5.20-v2 返回 422。
        self.labels[CANDIDATE_161_LABEL] = 'agy_tui'
        self.apply(17, '1.6.1-v2')
        self.assert_preset(17, '1.6.1-v2')
        startup = json.loads((self.runtime._root(row) / 'runtime/agy-kernel-startup.json').read_bytes())
        self.assertTrue(startup['module_root'].endswith(PRESET_KERNELS['1.6.1-v2']))
        receipt = candidate_receipt(self.runtime._root(row), PRESET_KERNELS['1.6.1-v2'], verify=True)
        self.assertEqual('1.6.1', receipt['source_version'])
        self.assertEqual(CANDIDATE_161_SHA256, receipt['source_sha256'])
        paths = configured_paths({}, PRESET_KERNELS['1.6.1-v2'], receipt, self.labels)
        self.assertEqual(CANDIDATE_161_BINARY, paths['binary_path'])
        self.assertEqual(CANDIDATE_161_SHA256, paths['source_sha256'])
        self.assertEqual(422, self.submit(17, '1.5.20-v2').status_code)

    def test_hot_switch_rollback_failure_is_not_swallowed_and_keeps_pending_when_loaded_kernel_mismatches(self) -> None:
        """P1-05 回归：热切握手失败且回滚写回失败时严禁静默吞错；若 loaded_kernel != target 绝不能仅凭残留 sender.json 删除待切记录。"""
        row = self.rows[17]
        self.labels[CANDIDATE_161_LABEL] = 'agy_tui'
        # 先确保账号处于 1.6.1-v2 并注册第二组模拟内核候选（模拟 A -> B 失败场景）。
        target_a = PRESET_KERNELS['1.6.1-v2']
        self.apply(17, '1.6.1-v2')
        target_b = 'd' * 64
        container = SimpleNamespace(id='cid-sender-p105', status='running')
        self.runtime._update(row, sender_container_id=container.id)
        self.runtime._write_sender_config(row, {
            'binding': {
                'account_id': row['gateway_account_id'],
                'environment_id': row['environment_id'],
                'generation': row['generation'],
                'release_id': self.labels['vibebench.release'],
            },
            'agy': {
                'backend': 'agy_tui',
                'work_root': '/native/agy/kernels/' + target_a,
                'module_root': '/run/v3/kernels/' + target_a,
                'source_sha256': CANDIDATE_161_SHA256,
                'binary_path': CANDIDATE_161_BINARY,
            },
        })
        write_calls = {'n': 0}
        orig_write = self.runtime._write_sender_config

        def failing_rollback_write(r, cfg):
            write_calls['n'] += 1
            if write_calls['n'] == 2:
                raise OSError('合成回滚写盘失败')
            return orig_write(r, cfg)

        from agy_kernel import activate as agy_activate
        with patch.object(self.runtime, '_sender_status', return_value={
                'agy_hot_switch_protocol': 1,
                'agy': {'agy_hot_switch_protocol': 1, 'loaded_adapter_revision': target_a, 'draining_controllers': 0, 'max_draining_controllers': 2},
            }), \
             patch.object(self.runtime, '_sender_agy_reload', side_effect=RuntimeError('目标监督器握手超时')), \
             patch.object(self.runtime, '_write_sender_config', side_effect=failing_rollback_write), \
             patch('agy_kernel._probe_running', return_value=None), \
             patch('agy_kernel._image_labels', return_value=self.labels), \
             patch('agy_kernel._is_active_kernel', return_value=True), \
             patch('agy_kernel.candidate_receipt', return_value={'backend': 'agy_tui', 'source_sha256': CANDIDATE_161_SHA256}), \
             patch('agy_kernel.configured_paths', return_value={'backend': 'agy_tui', 'work_root': '/native/agy/kernels/' + target_b, 'module_root': '/run/v3/kernels/' + target_b, 'source_sha256': CANDIDATE_161_SHA256, 'binary_path': CANDIDATE_161_BINARY}), \
             patch('agy_kernel.kernel_id', return_value=target_a):
            with self.assertRaisesRegex(RuntimeError, '回滚未确认'):
                agy_activate(
                    self.runtime,
                    row,
                    {'expected_generation': row['generation'], 'expected_kernel': target_a, 'kernel': target_b},
                    container,
                    startup=True,
                    hot=True,
                )

        # 验证 selection.reconcile：即使残留 sender.json 指向 target_161，只要 loaded_kernel != target_161 就绝不删除待切文件。
        from agy_kernel_selection import reconcile as selection_reconcile, _path as pending_path
        from account_update_identity import configured_release
        p = pending_path(self.runtime, row)
        old_kernel = 'c' * 64
        target_161 = PRESET_KERNELS['1.6.1-v2']
        atomic_json(p, {
            'account_id': row['gateway_account_id'],
            'generation': row['generation'],
            'assignment_revision': 0,
            'release': configured_release(self.runtime),
            'expected_kernel': old_kernel,
            'preset': '1.6.1-v2',
            'revision': 'f' * 32,
            'error': None,
        })

        def fake_dispatch(_r, action, payload):
            if action == 'kernel-stage':
                return {'ok': True}
            if action == 'kernel-apply':
                return {'error': 'AGY 内核热切失败且回滚未确认'}
            raise AssertionError(action)

        read_count = {'n': 0}

        def counted_dispatch(_r, action, payload):
            if action == 'kernel-read':
                read_count['n'] += 1
                # 第 2 次 kernel-read 模拟残留的 sender.json 仍指向 target_161，但 sender 实际 loaded_kernel 仍是 old_kernel！
                return {
                    'generation': row['generation'],
                    'kernel': target_161 if read_count['n'] >= 2 else old_kernel,
                    'hot_switch_supported': True,
                    'loaded_kernel': old_kernel,
                    'sender_running': True,
                }
            return fake_dispatch(_r, action, payload)

        selection_reconcile(self.runtime, None, counted_dispatch)
        self.assertTrue(p.exists(), 'loaded_kernel != target 时严禁删除待切记录把失败误判为成功')
        saved = json.loads(p.read_text())
        self.assertIn('回滚未确认', saved.get('error') or '')

        # 第 2 轮后台重入（P1-05 残留回归）：清掉 error 模拟后台续办且残留 sender.json 已为 target_161，
        # 无论 loaded_kernel 仍为 old_kernel 还是状态探测失败（sender_running=None），current==target 提前分支均不得误删待切文件！
        for case_label, obs in (
            ('loaded_mismatch', {'generation': row['generation'], 'kernel': target_161, 'hot_switch_supported': True, 'loaded_kernel': old_kernel, 'sender_running': True}),
            ('probe_failed', {'generation': row['generation'], 'kernel': target_161, 'hot_switch_supported': True, 'loaded_kernel': None, 'sender_running': None}),
        ):
            atomic_json(p, {
                'account_id': row['gateway_account_id'],
                'generation': row['generation'],
                'assignment_revision': 0,
                'release': configured_release(self.runtime),
                'expected_kernel': old_kernel,
                'preset': '1.6.1-v2',
                'revision': 'f' * 32,
                'error': None,
            })
            selection_reconcile(self.runtime, None, lambda _r, act, _p, _obs=obs: _obs if act == 'kernel-read' else {'ok': True})
            self.assertTrue(p.exists(), f'{case_label} 场景下后台重入绝不可误删待切记录')
