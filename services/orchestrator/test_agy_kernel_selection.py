"""用隔离账号、真实发行归档和公开路由核对反重力内核选择。"""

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
from agy_auth import CANDIDATE_LABEL, CANDIDATE_SHA256, SOURCE_SHA256
from agy_environment import lookup_environment, register, transport
from agy_kernel import (
    _read_registration, candidate_receipt, configured_paths, force_switch_lease, kernel_control, selection, stage,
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
            CANDIDATE_LABEL: 'agy,agy_tui', 'vibebench.agy-tool-continuation-protocol': '1',
            'vibebench.agy-progress-prompt-protocol': '1',
            'vibebench.agy-subagent-prompt-protocol': '1',
            'vibebench.agy-runtime-protocol': '1', 'vibebench.agy-runtime-source-sha256': SOURCE_SHA256}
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

    def test_release_first_choice_bidirectional_restore_and_account_isolation(self) -> None:
        """冷环境登记现役预设，独立账号保留各自选择。@return 无。"""
        self.assertEqual([], self.read(17)['candidates'])
        self.assertEqual([], self.read(18)['candidates'])
        self.apply(17, '1.5.20-v1')
        self.assertEqual([PRESET_KERNELS['1.5.20-v1']], self.read(17)['candidates'])
        self.assertEqual([], self.read(18)['candidates'])
        self.apply(18, '1.5.20-v2')
        self.assert_preset(17, '1.5.20-v1')
        self.assert_preset(18, '1.5.20-v2')
        self.attach_configuration(17)
        for preset in ('1.5.20-v2', '1.5.20-v1'):
            self.apply(17, preset)
            self.assert_preset(17, preset)
        self.assertNotIn('adapter_revision', self.runtime.read_sender_configuration(self.rows[17])['agy'])
        self.assert_preset(18, '1.5.20-v2')
        rows = self.client.get('/api/environments', params={'agy_accounts': 18}).json()
        self.assertEqual([18], [row['gateway_account_id'] for row in rows])
        self.assertEqual('1.5.20-v2', rows[0]['agy_kernel']['current']['preset'])
        self.assertEqual({}, self.leases)

    def test_cold_product_choice_enters_first_transport_binding(self) -> None:
        """首次创建角色时复用已保存内核，并返回对应真实配置。@return 无。"""
        self.apply(17, '1.5.20-v2')
        row = self.rows[17]
        configuration = {'account_id':17, 'platform':'antigravity', 'auth_type':'oauth', 'status':'active',
            'credential_state': {'phase':'ready'}, 'proxy_url':'http://127.0.0.1:9', 'concurrency':1}

        def create(runtime, environment, account, _name, _write):
            options = account['agy_sender']
            self.assertEqual(PRESET_KERNELS['1.5.20-v2'], options['adapter_revision'])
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
        self.assert_preset(17, '1.5.20-v2')

    def test_tui_stream_binding_requires_image_label_and_registered_kernel(self) -> None:
        """V2 长流预算由镜像标签与已登记内核的能力文件共同开启。@return 无。"""
        if self.image_name:
            self.skipTest('真实镜像标签固定，本用例使用合成标签切换')
        for account, label in ((17, None), (18, '1800')):
            if label:
                self.labels['vibebench.agy-tui-stream-seconds'] = label
            self.apply(account, '1.5.20-v2')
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

    def test_auto_compact_binding_requires_image_label_and_registered_kernel(self) -> None:
        """核对 V2 专用阈值和 V1、V2 共有子代理提示的独立能力协商。@return 无。"""
        if self.image_name:
            self.skipTest('真实镜像标签固定，本用例使用合成标签切换')
        prompt_label = 'vibebench.agy-subagent-prompt-protocol'
        self.labels.pop(prompt_label)
        for account, label, preset in ((17, None, '1.5.20-v2'), (18, '1', '1.5.20-v2'), (17, '1', '1.5.20-v1')):
            if preset == '1.5.20-v1':
                self.labels[prompt_label] = '1'
            if label:
                self.labels['vibebench.agy-auto-compact-protocol'] = label
            self.apply(account, preset)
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
            if label and preset == '1.5.20-v2':
                self.assertEqual(1, binding['agy_auto_compact_protocol'])
            else:
                # 旧镜像缺少标签或内核不是 V2 时省略能力位，网关不下发阈值。
                self.assertNotIn('agy_auto_compact_protocol', binding)
            if preset == '1.5.20-v1':
                self.assertEqual(1, binding['agy_subagent_prompt_protocol'])
            else:
                self.assertNotIn('agy_subagent_prompt_protocol', binding)


    def test_credential_relay_binding_requires_image_label_and_registered_kernel(self) -> None:
        """受管刷新能力由镜像标签与 V2 内核的刷新代理模块共同开启，V1 内核不开启。@return 无。"""
        if self.image_name:
            self.skipTest('真实镜像标签固定，本用例使用合成标签切换')
        for account, label, preset in ((17, None, '1.5.20-v2'), (18, '1', '1.5.20-v2'), (17, '1', '1.5.20-v1')):
            if label:
                self.labels['vibebench.agy-credential-relay-protocol'] = label
            self.apply(account, preset)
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
            if label and preset == '1.5.20-v2':
                self.assertEqual(1, binding['agy_credential_relay_protocol'])
            else:
                # 旧镜像缺少标签或内核不是 V2 时省略能力位，网关不为热续轮解析新代次。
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
            self.apply(account, '1.5.20-v2')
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

    def test_new_release_first_wake_preserves_existing_and_cold_choices(self) -> None:
        """跨批次首次启动沿用已有发送器和未首启账号的各自选择。@return 无。"""
        self.apply(17, '1.5.20-v2')
        self.attach_configuration(17)
        self.apply(18, '1.5.20-v1')
        register(self.runtime, 19)
        legacy = register(self.runtime, 20)
        self.runtime._write_sender_config(legacy, {'binding': {'account_id': 20,
            'environment_id': legacy['environment_id'], 'generation': legacy['generation'],
            'release_id': self.labels['vibebench.release']},
            'agy': {'module_root': '/opt/v3/python', 'source_sha256': SOURCE_SHA256}})
        target_release = 'synthetic-agy-next'
        target_image = SimpleNamespace(id='synthetic-target', attrs={'Config': {'Labels': {
            **self.labels, 'vibebench.release': target_release}}})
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
            for account, preset, backend in ((17, '1.5.20-v2', 'agy_tui'), (18, '1.5.20-v1', None),
                                             (19, '1.5.20-v2', 'agy_tui'), (20, '1.5.20-v2', 'agy_tui')):
                with self.subTest(account=account, preset=preset):
                    binding = transport(self.runtime, account)
                    self.assertEqual(target_release, binding['release_id'])
                    self.assertEqual(backend, binding.get('agy_request_backend'))
                    row = self.client.get('/api/environments', params={'agy_accounts': account}).json()[0]
                    self.assertEqual(PRESET_KERNELS[preset], row['agy_kernel']['current']['kernel'])
                    self.assertEqual(preset, row['agy_kernel']['current']['preset'])

    def test_retired_preset_releases_pending_lease_and_rejects_resubmission(self) -> None:
        """旧待切记录可对账，原预设及空目标均不可再次提交。@return 无。"""
        row = self.rows[17]
        revision = 'c' * 32
        path = self.runtime.data / 'agy-kernel-selections' / (row['environment_id'] + '.json')
        path.parent.mkdir()
        record = {'account_id': 17, 'generation': row['generation'], 'assignment_revision': 0,
            'release': self.labels['vibebench.release'], 'expected_kernel': None,
            'preset': '1.5.9', 'revision': revision, 'error': None}
        atomic_json(path, record)
        self.leases[17] = {'owner': 'maintenance:agy-kernel:' + revision, 'generation': 'lease-fixture',
            'phase': 'draining', 'expires_at': int(time.time()) - 1, 'exclusive': True}
        dispatch = Mock()
        reconcile(self.runtime, None, dispatch)
        dispatch.assert_not_called()
        self.assertEqual({}, self.leases)
        self.assertEqual(RETIRED_KERNEL_ERROR, json.loads(path.read_text())['error'])
        view = self.read(17)['selection']
        self.assertEqual((None, RETIRED_KERNEL_ERROR), (view['pending'], view['error']))
        self.assertEqual(422, self.submit(17, '1.5.9').status_code)
        response = self.client.post(self.path(17), json={'expected_generation': row['generation'],
            'expected_kernel': None, 'kernel': None})
        self.assertEqual(409, response.status_code)
        self.assertEqual(RETIRED_KERNEL_ERROR, response.json()['detail'])
        self.apply(17, '1.5.20-v2')
        self.assert_preset(17, '1.5.20-v2')

    def test_insufficient_target_image_leaves_the_original_sender_running(self) -> None:
        """缺少已选 V2 能力的镜像在旧角色拆除前退出。@return 无。"""
        self.apply(17, '1.5.20-v2')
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
            **self.labels, CANDIDATE_LABEL: 'agy'}}})
        configuration = {'work_enabled': True, 'status': 'active', 'credential_state': {'phase': 'ready'}}
        with patch.object(self.runtime, 'client', target_docker), \
                patch.object(self.runtime.gateway, '_request', return_value=configuration), \
                patch('system_updates._rollout_lease', return_value=nullcontext()), \
                patch('system_updates.image_origin', return_value=origin), \
                patch('system_updates.sender_install_busy', return_value=False), \
                patch('system_updates.partial_restore_ready'), patch.object(self.runtime, '_stop_environment') as stop:
            with self.assertRaisesRegex(ValueError, '未声明所选 1.5.20 内核能力'):
                rollout_account(self.runtime, body, record)
        stop.assert_not_called()
        current = lookup_environment(self.runtime, row['environment_id'])
        self.assertEqual(('old-sender', 'ready', row['generation']),
            (current['sender_container_id'], current['state'], current['generation']))
        self.assertEqual(PRESET_KERNELS['1.5.20-v2'], selection(self.runtime, current))

    def test_configured_v2_is_distinct_from_an_unobserved_running_version(self) -> None:
        """发送器还未报告时，保留已选 V2 并显示运行版本待观测。@return 无。"""
        self.apply(17, '1.5.20-v2')
        self.attach_configuration(17)
        row = self.client.get('/api/environments', params={'agy_accounts': 17}).json()[0]
        self.assertEqual('1.5.20-v2', row['agy_kernel']['current']['preset'])
        self.assertIsNone(row['agy_runtime'].get('version'))
        self.assertIsNone(row['agy_runtime'].get('source_sha256'))
        self.assertNotIn('loaded_kernel', row['agy_runtime'])
        stored = self.runtime.read_sender_configuration(self.rows[17])
        stored['binding'].update(endpoint='http://127.0.0.1:9', secret='synthetic')
        self.runtime._write_sender_config(self.rows[17], stored)
        status = {'environment_id': row['environment_id'], 'generation': row['generation'], 'active': 0,
            'agy': {'state': 'ready', 'module_root': stored['agy']['module_root'], 'source_sha256': CANDIDATE_SHA256}}
        with patch.object(self.runtime, 'role_status', return_value={'sender': 'running'}), \
                patch('agy_environment.build_opener') as opener:
            opener.return_value.open.return_value.__enter__.return_value.read.return_value = json.dumps(status).encode()
            row = self.client.get('/api/environments', params={'agy_accounts': 17}).json()[0]
        self.assertEqual('1.5.20', row['agy_runtime']['version'])
        self.assertEqual(PRESET_KERNELS['1.5.20-v2'], row['agy_runtime']['loaded_kernel'])

    def test_active_generation_and_sender_tool_wait_reconcile(self) -> None:
        """原请求和工具等待分别阻止切换，后台排空后自动提交。@return 无。"""
        self.apply(17, '1.5.20-v1')
        self.attach_configuration(17)
        original = self.runtime.read_sender_configuration(self.rows[17])
        self.active[17] = 1
        physical = Mock(return_value=0)
        self.runtime._running_sender_active = physical
        saved = self.apply(17, '1.5.20-v2')
        self.assertEqual('1.5.20-v2', saved['pending'])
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
        self.assert_preset(17, '1.5.20-v2')
        self.assertEqual({}, self.leases)

    def test_reconcile_forces_switch_after_bounded_drain(self) -> None:
        """后台切换先挡住新请求并限时等待，超时后中断原发送器再提交，不再无限等账号空闲。@return 无。"""
        self.apply(17, '1.5.20-v1')
        self.attach_configuration(17)
        self.active[17] = 1
        self.runtime._running_sender_active = Mock(return_value=0)
        saved = self.apply(17, '1.5.20-v2')
        # 改选请求只试一次空闲切换，忙时立即返回待切。
        self.assertEqual('1.5.20-v2', saved['pending'])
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
        self.assert_preset(17, '1.5.20-v2')
        self.assertEqual({}, self.leases)

    def test_forced_switch_interrupts_sender_held_tool_wait_inside_the_lease(self) -> None:
        """网关已无活动但发送器仍持有工具等待时，在同一排他许可内中断并重新提交。@return 无。"""
        self.apply(17, '1.5.20-v1')
        self.attach_configuration(17)
        self.active[17] = 1
        physical = Mock(return_value=1)
        self.runtime._running_sender_active = physical
        self.apply(17, '1.5.20-v2')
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
        self.assert_preset(17, '1.5.20-v2')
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
        self.apply(17, '1.5.20-v1')
        self.attach_configuration(17)
        original = self.runtime.read_sender_configuration(self.rows[17])
        self.active[17] = 1
        self.runtime._running_sender_active = Mock(return_value=0)
        saved = self.apply(17, '1.5.20-v2')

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
        self.assertEqual(409, self.submit(17, '1.5.20-v1', expected_account_id=18).status_code)
        self.assertEqual(409, self.submit(17, '1.5.20-v1', expected_generation=99).status_code)
        self.active[17] = 1
        self.apply(17, '1.5.20-v1')
        self.assertEqual(409, self.submit(17, '1.5.20-v2', expected_revision=None).status_code)
        self.assertEqual('1.5.20-v1', self.read(17)['selection']['pending'])
        self.assertIsNone(self.read(18)['selection']['current']['preset'])

    def test_missing_or_changed_archive_fails_without_fictitious_selection(self) -> None:
        """缺档与同长度篡改均保留实际选择，恢复配套后可重试。@return 无。"""
        if self.image_name:
            self.skipTest('归档注入故障使用合成 Docker 响应')
        image = self.docker.containers.create.return_value
        image.get_archive.side_effect = NotFound('synthetic missing')
        response = self.submit(17, '1.5.20-v1')
        self.assertEqual(409, response.status_code)
        self.assertIn('缺少', response.json()['detail'])
        self.assertIsNone(self.read(17)['selection']['current']['preset'])
        original = self.archive
        self.archive = original[:-1] + bytes([original[-1] ^ 1])
        image.get_archive.side_effect = self.docker_archive
        self.assertEqual(409, self.submit(17, '1.5.20-v1').status_code)
        self.assertIn('摘要失配', self.read(17)['selection']['error'])
        self.assertEqual([], self.read(17)['candidates'])
        self.archive = original
        self.apply(17, '1.5.20-v1')
        self.assert_preset(17, '1.5.20-v1')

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
        """基线手工登记的同版摘要保持真实身份。@return 无。"""
        self.apply(17, '1.5.20-v1')
        self.attach_configuration(17)
        row = self.rows[17]
        folder = self.runtime._root(row) / 'runtime/sender'
        package = self.root / 'history'
        source = folder / 'agy-kernels' / PRESET_KERNELS['1.5.20-v1'] / 'agy_runtime'
        copytree(source, package)
        with (package / 'kernel.py').open('a') as stream:
            stream.write('\n# 历史登记版本标记\n')
        historical = stage(package, folder)
        response = self.client.post(self.path(17), json={'expected_generation': row['generation'],
            'expected_kernel': PRESET_KERNELS['1.5.20-v1'], 'kernel': historical})
        self.assertEqual(200, response.status_code, response.text)
        current = self.read(17)['selection']['current']
        self.assertEqual({'kernel':historical, 'preset':None, 'source_version':'1.5.20', 'backend':'agy'}, current)
        (folder / 'agy-kernels' / historical / 'kernel.json').unlink()
        self.assertEqual({'kernel':historical, 'preset':None}, self.read(17)['selection']['current'])
        self.apply(17, '1.5.20-v1')
        self.assert_preset(17, '1.5.20-v1')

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
            self.apply(17, '1.5.20-v1')
            self.assertIn(17, self.leases)
            self.assertEqual('1.5.20-v1', self.read(17)['selection']['current']['preset'])
            self.assertFalse(self.runtime._root(self.rows[17]).exists())
            self.assertEqual(PRESET_KERNELS['1.5.20-v1'], selection(remote, self.rows[17]))
            self.leases[17]['expires_at'] = int(time.time()) - 1
            reconcile(self.runtime, placement, main._agy_kernel_control)
            self.assertEqual({}, self.leases)
            self.assertIsNone(self.read(17)['selection']['revision'])

    def test_remote_exact_digest_selection_uses_central_lease_and_handles_busy_and_lost_receipt(self) -> None:
        """远端节点按精确摘要热切由中央持租并派发 kernel-apply，忙时释放租约、失联回执保留租约。@return 无。"""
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
            # 在远端先初始化 V1 发送配置，再登记一份非预设的自定义候选摘要。
            kernel_control(remote, row, 'kernel-stage', {'preset': '1.5.20-v1'})
            initial = PRESET_KERNELS['1.5.20-v1']
            metadata = candidate_receipt(remote._root(row), initial, verify=True)
            options = configured_paths({'max_workers': 1, 'memory_mib': 768}, initial, metadata, self.labels)
            remote._write_sender_config(row, {'binding': {'account_id': 17, 'environment_id': row['environment_id'],
                'generation': row['generation'], 'release_id': self.labels['vibebench.release']}, 'agy': options})
            folder = remote._root(row) / 'runtime/sender'
            package = self.root / 'remote-custom'
            copytree(folder / 'agy-kernels' / initial / 'agy_runtime', package)
            with (package / 'kernel.py').open('a') as stream:
                stream.write('\n# 远端自定义候选标记\n')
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

    @unittest.skipUnless(os.environ.get('AGY_KERNEL_TEST_IMAGE'), '需要带同批归档与两个内核依赖的本地镜像')
    def test_running_image_probes_both_official_kernels(self) -> None:
        """在禁止联网的 Docker 发送器内执行两份启动探针和官方二进制核验。@return 无。"""
        self.apply(17, '1.5.20-v1')
        self.attach_configuration(17)
        row = self.rows[17]
        self.runtime._running_sender_active = Mock(return_value=0)
        sender_root = self.runtime._root(row) / 'runtime/sender'
        container = self.docker.containers.run(self.image_name, detach=True, network_disabled=True,
            entrypoint=['/bin/sleep'], command=['infinity'], labels=role_labels(self.runtime, row, 'sender'),
            volumes={str(sender_root): {'bind':'/run/v3', 'mode':'ro'}})
        self.addCleanup(container.remove, force=True)
        self.runtime._update(row, sender_container_id=container.id)
        for preset in ('1.5.20-v2', '1.5.20-v1'):
            self.apply(17, preset)
            self.assert_preset(17, preset)
            config = self.runtime.read_sender_configuration(row)['agy']
            self.assertEqual(CANDIDATE_SHA256, config['source_sha256'])
        with patch('agy_kernel._probe_running', side_effect=ValueError('合成发送器启动检查失败')):
            response = self.submit(17, '1.5.20-v2')
        self.assertEqual(409, response.status_code, response.text)
        self.assertIn('启动检查失败', self.read(17)['selection']['error'])
        self.assert_preset(17, '1.5.20-v1')
        self.assertEqual({}, self.leases)
