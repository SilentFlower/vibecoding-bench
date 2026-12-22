"""真实签名及持久文件下的更新、回退、中断恢复与 socket 边界验证。"""
import copy
import hashlib
import json
import os
import shutil
import threading
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import system_updater
from system_release import create_index, create_release, sign_file
from system_update_host import ControlHealthTimeout
from system_updater import SystemUpdater, UpdateConflict, UpdateHTTPHandler, UpdateServer
from system_updates import UnixUpdateConnection
from runtime_files import atomic_json, atomic_text
import test_system_release as release_tests


class FakeDeployment:
    """只模拟宿主边界，实际签名、持久状态及幂等逻辑均执行生产实现。"""

    def __init__(self) -> None:
        """初始化可注入故障。

        :return: None。
        """
        self.calls = []
        self.fail = None
        self.blocked = False
        self.ready = True
        self.prepared_images = None
        self.verified_prepared_images = None

    def prepare(self, *args, **kwargs):
        """记录准备。:param args: 生产参数。@return 合成镜像证明。"""
        self.calls.append('prepare')
        if self.fail == 'prepare':
            raise ValueError('合成下载失败')
        return self.prepared_images

    def verify_prepared(self, *args, prepared_images=None):
        """记录本地材料的只读校验。@param args 冻结来源。@param prepared_images 原下载证明。@return 校验完成。"""
        self.calls.append('verify_prepared')
        self.verified_prepared_images = prepared_images
        if self.fail == 'verify_prepared':
            raise ValueError('本地准备材料已失效，请重新下载更新')

    def capture(self, *args):
        """冻结合成现场。:param args: 原版。@return 现场。"""
        return {'controls': {}, 'environments': [], 'metadata': {}, 'env_sha256': 'a' * 64}

    def prepare_switch(self, *args):
        """确认候选配置在原版接单期间准备。@param args 原操作及目标。@return 无。"""
        assert not self.blocked

    def block(self, *args):
        """模拟持久关闭。:param args: 原操作。@return None。"""
        self.calls.append('block')
        self.blocked = True

    def drained(self, *args):
        """读取实际模拟活动。:param args: 原操作。@return 快照。"""
        self.calls.append('drained')
        return {'ready': self.ready, 'blockers': [] if self.ready else ['合成长流未结束'], 'environments': []}

    def switch(self, *args):
        """记录切换。:param args: 原操作及目标。@return None。"""
        self.calls.append('switch')
        if self.fail == 'switch':
            raise ValueError('合成切换失败')

    def wait_controls(self, *args, **kwargs):
        """模拟控制启动。:param args: 截止。@return None。"""

    def update_environments(self, *args):
        """模拟环境收口。:param args: 原操作和回调。@return None。"""
        self.calls.append('environments')

    def plan_tui_kernel(self, *args):
        """模拟历史账号镜像。@param args 原作业。@return 无配套内核变更。"""
        return None

    def health(self, *args):
        """模拟验收失败。:param args: 原操作及目标。@return None。"""
        self.calls.append('health')
        if self.fail == 'health':
            raise ValueError('合成验收失败')

    def release(self, *args):
        """模拟本操作释放。:param args: 原操作。@return None。"""
        self.calls.append('release')
        self.blocked = False

    def abandon(self, *args):
        """取消保持原任务继续。:param args: 原操作。@return None。"""
        self.calls.append('abandon')
        self.blocked = False

    def restore(self, *args):
        """模拟恢复。:param args: 原操作及回调。@return None。"""
        self.calls.append('restore')
        if self.fail == 'restore':
            raise ValueError('合成恢复待对账')
        self.blocked = False

    def committed(self, *args):
        """核对已提交现场。:param args: 原操作。@return 当前已提交。"""
        self.calls.append('committed')
        self.blocked = False
        return True

    def cleanup(self, *args, **kwargs):
        """模拟定向清理。:param args: 安装及保留记录。@return 结果。"""
        self.calls.append('cleanup')
        if self.fail == 'cleanup':
            raise ValueError('合成回收失败')
        return {'status': 'passed', 'removed': []}


class SystemUpdaterTests(unittest.TestCase):
    """验证状态机、幂等和故障恢复的实际持久合同。"""

    def setUp(self) -> None:
        """建立包含两个真实签名版本的首次安装。

        :return: None。
        """
        fixture = release_tests.SystemReleaseTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.root = fixture.root / 'updater'
        (self.root / 'releases').mkdir(parents=True)
        (self.root / 'operations').mkdir()
        (self.root / 'socket').mkdir()
        data = fixture.root / 'business'
        data.mkdir()
        self.old = fixture.release
        shutil.copytree(fixture.output, self.root / 'releases' / self.old['release'])
        fixture.build['release'] = 'ci-124-1'
        for role, entry in fixture.build['images'].items():
            entry['reference'] = f'ghcr.io/silentflower/vibebench-v3-{role}:v3-ci-124-1'
        fixture.manifest.write_text(json.dumps(fixture.build))
        self.target = create_release(fixture.manifest, fixture.policy, self.root / 'releases/system-ci-124-1', fixture.key, [11, 1], '新版')
        catalog = create_index(self.root / 'releases/system-ci-124-1/system-release.json', None, fixture.root / 'catalog.json', fixture.key)
        compose = fixture.root / 'compose.yml'
        override = fixture.root / 'override.yml'
        env = fixture.root / 'v3.env'
        compose.write_text('services: {}')
        override.write_text('services: {}')
        atomic_text(env, 'V3_DEPLOYMENT_ID=test\n')
        self.policy = {'schema_version': 1, 'deployment': 'test', 'data_root': str(data),
            'env_file': str(env), 'state_root': str(self.root), 'public_key': fixture.public,
            'compose_file': str(compose), 'compose_file_sha256': hashlib.sha256(compose.read_bytes()).hexdigest(),
            'override_file': str(override), 'override_file_sha256': hashlib.sha256(override.read_bytes()).hexdigest()}
        installed = {'release': self.old, 'selection': {role: self.old[role] for role in ('control', 'account')}, 'installed_at': '2026-11-11T00:00:00Z'}
        atomic_json(self.root / 'state.json', {'schema_version': 1, 'deployment': 'test',
            'revision': str(uuid.uuid4()), 'current': installed, 'history': [], 'active_operation': None, 'catalog': catalog})
        self.backend = FakeDeployment()
        self.engines = []
        self.addCleanup(self.close_engines)
        self.engine = self.new_engine(self.policy, self.backend)

    def new_engine(self, policy: dict, backend: FakeDeployment) -> SystemUpdater:
        """登记测试执行器供临时目录删除前收口。@param policy 测试策略。@param backend 合成边界。@return 执行器。"""
        engine = SystemUpdater(policy, backend)
        self.engines.append(engine)
        return engine

    def close_engines(self) -> None:
        """先停止重排并收齐本测试线程，再交由原fixture删除临时目录。@return 无。"""
        for engine in self.engines:
            with patch.object(engine, '_start_rollout'):
                timer = engine.rollout_retry
                if timer is not None:
                    timer.cancel()
                for worker in (engine.worker, engine.prefetch_worker, engine.cleanup_worker, engine.rollout_worker, timer):
                    if isinstance(worker, threading.Thread) and worker.ident is not None:
                        worker.join(10)
                        self.assertFalse(worker.is_alive(), '测试后台线程尚未收口')

    def request(self, release: dict | None = None) -> dict:
        """冻结当前实际版本。

        :param release: 目标，默认新版。
        :return: 合法请求。
        """
        target = release or self.target
        return {'operation_id': str(uuid.uuid4()), 'expected_revision': self.engine.status()['revision'],
            'target_release': target['release'],
            'target_manifest_sha256': hashlib.sha256((self.root / 'releases' / target['release'] / 'system-release.json').read_bytes()).hexdigest(),
            'drain_timeout_seconds': 900}

    def join(self) -> dict:
        """等候本地有限工作完成。

        :return: 公开状态。
        """
        self.engine.worker.join(10)
        self.assertFalse(self.engine.worker.is_alive())
        return self.engine.status()

    def test_install_idempotence_and_compatible_account_reuse(self) -> None:
        """一次切换且旧账号来源继续保留，迟到的更旧现场请求拒绝。

        :return: None。
        """
        body = self.request()
        self.engine.submit('install', body)
        state = self.join()
        self.assertEqual(state['operation']['phase'], 'succeeded')
        self.assertEqual(state['current_release'], self.target['release'])
        self.assertEqual(state['components']['account']['release'], 'ci-123-1')
        self.assertEqual(self.backend.calls.count('switch'), 1)
        self.assertEqual(self.engine.submit('install', body)['operation_id'], body['operation_id'])
        with self.assertRaises(UpdateConflict):
            self.engine.submit('install', {**body, 'drain_timeout_seconds': 60})
        rollback = self.request(self.old)
        self.engine.submit('rollback', rollback)
        self.assertEqual(self.join()['current_release'], self.old['release'])
        with self.assertRaises(UpdateConflict):
            self.engine.submit('install', body)

    def test_fast_switch_cancels_inference_and_finishes_with_pending_node(self) -> None:
        """长流由切换动作取消，远程节点等待后台换版。@return 无。"""
        self.backend.ready = False
        self.backend.fast_transition = lambda original, selected: True
        original_capture = self.backend.capture

        def cancel(operation):
            self.assertTrue(self.backend.blocked)
            self.backend.calls.append('cancel_inference')
            self.backend.ready = True

        def unsupported(*args):
            self.fail('中央快速换版不得等待远程节点')

        def capture(current, central_only):
            self.assertTrue(central_only)
            return {**original_capture(current), 'nodes': [{'id': 2, 'name': 'main'}]}

        self.backend.capture = capture
        self.backend.cancel_inference = cancel
        self.backend.prepare_nodes = self.backend.resume_nodes = unsupported
        self.engine.submit('install', self.request())
        state = self.join()
        operation = state['operation']
        self.assertEqual(operation['phase'], 'succeeded')
        self.assertEqual(operation['cluster_nodes']['phase'], 'background')
        self.assertEqual(operation['cluster_nodes']['nodes'][0]['name'], 'main')
        self.assertIsNotNone(operation['admission_reopened_at'])
        self.assertTrue(operation['fast_transition'])
        self.assertLess(self.backend.calls.index('cancel_inference'), self.backend.calls.index('switch'))
        self.assertFalse(self.backend.blocked)

    def test_first_rolling_update_requests_original_scoped_cancel(self) -> None:
        """原镜像快切标签关闭时，滚动安装仍请求已协商的原范围取消。@return 无。"""
        self.backend.ready = False
        self.backend.fast_transition = lambda *_: False
        self.backend.supports_local_rollout = lambda *_: True
        original_capture = self.backend.capture
        self.backend.capture = lambda current, central_only, **kwargs: original_capture(current)
        self.backend.stage_local_rollout = lambda *_: {}

        def cancel(operation):
            self.assertTrue(self.backend.blocked)
            self.backend.calls.append('cancel_inference')
            self.backend.ready = True
            return False

        self.backend.cancel_inference = cancel
        self.engine.submit('install', self.request())
        operation = self.join()['operation']
        self.assertEqual(operation['phase'], 'succeeded')
        self.assertFalse(operation['fast_transition'])
        self.assertLess(self.backend.calls.index('block'), self.backend.calls.index('cancel_inference'))
        self.assertLess(self.backend.calls.index('cancel_inference'), self.backend.calls.index('switch'))
        self.assertFalse(self.backend.blocked)

    def test_prepared_install_reuses_candidate_after_updater_restart(self) -> None:
        """下载结果在执行器重启后仍可消费，切换无第二次下载。@return 无。"""
        self.backend.prepared_images = {'control': 'sha256:' + 'a' * 64, 'account': 'sha256:' + 'b' * 64}
        configuration = {'original_sha256': 'c' * 64, 'candidate_sha256': 'd' * 64}
        original_prepare_switch = self.backend.prepare_switch

        def prepare_switch(operation, selected):
            original_prepare_switch(operation, selected)
            if operation['action'] == 'prepare':
                operation['candidate_configuration'] = configuration
            else:
                self.assertEqual(operation['prepared_configuration'], configuration)

        self.backend.prepare_switch = prepare_switch
        download = self.request()
        self.engine.submit('prepare', download)
        prepared = self.join()['prepared_candidate']
        self.assertEqual(prepared['operation_id'], download['operation_id'])
        self.assertNotIn('block', self.backend.calls)
        self.engine = self.new_engine(self.engine.policy, self.backend)
        self.assertEqual(self.engine.status()['prepared_candidate'], prepared)
        with self.assertRaises(UpdateConflict):
            self.engine.submit('install', {**self.request(), 'prepared_operation_id': str(uuid.uuid4())})
        self.engine.submit('install', {**self.request(), 'prepared_operation_id': prepared['operation_id']})
        self.assertEqual(self.join()['current_release'], self.target['release'])
        self.assertEqual(self.backend.calls.count('prepare'), 1)
        self.assertEqual(self.backend.verified_prepared_images, self.backend.prepared_images)
        self.assertLess(self.backend.calls.index('verify_prepared'), self.backend.calls.index('block'))

    def _historical_image_operation(self, phase, *, current=False):
        number = 200 + len(list((self.root / 'operations').iterdir()))
        build = copy.deepcopy(self.fixture.build)
        build['release'] = f'ci-{number}-1'
        for role, entry in build['images'].items():
            entry['reference'] = f'ghcr.io/silentflower/vibebench-v3-{role}:v3-ci-{number}-1'
            entry['registry_digest'] = 'sha256:' + hashlib.sha256(f'{number}-{role}-registry'.encode()).hexdigest()
            entry['config_digest'] = 'sha256:' + hashlib.sha256(f'{number}-{role}-config'.encode()).hexdigest()
        manifest = self.fixture.root / f'build-{number}.json'
        manifest.write_text(json.dumps(build))
        folder = self.root / 'releases' / f'system-ci-{number}-1'
        release = create_release(manifest, self.fixture.policy, folder, self.fixture.key, [number, 1], '历史候选')
        identifier = str(uuid.uuid4())
        body = {**self.request(), 'operation_id': identifier, 'target_release': release['release'],
            'target_manifest_sha256': hashlib.sha256((folder / 'system-release.json').read_bytes()).hexdigest()}
        operation = {'operation_id': identifier, 'schema_version': 1, 'phase': phase,
            'revision': self.engine.state['revision'], 'epoch': str(uuid.uuid4()),
            'action': 'prepare' if phase == 'prepared' else 'install', 'target': release, 'target_release': release['release'],
            'request': body, 'original': self.engine.state['current'],
            'selected': {'release': release, 'selection': {role: release[role] for role in ('control', 'account')}}}
        with self.engine._retention_change():
            if current:
                self.engine.state['last_operation'] = identifier
                if phase != 'prepared':
                    self.engine.state['active_operation'] = identifier
            self.engine._record(operation)
        return operation

    def test_existing_operation_files_replay_and_keep_live_prepared(self) -> None:
        """旧版四种终态直接回补，最新有效 prepared 保留到被取代。@return 无。"""
        retired = [self._historical_image_operation(phase) for phase in ('prepared', 'failed', 'cancelled', 'restored')]
        latest = self._historical_image_operation('prepared', current=True)
        observed = []
        def remove(current, history, active, *, candidates, live_protection, prune_history):
            with live_protection() as live:
                self.assertIn(latest['target']['control']['reference'], live)
                observed.extend(candidates)
            return {'removed': [entry['reference'] for entry in candidates]}
        with patch.object(self.backend, 'cleanup', side_effect=remove):
            self.engine.cleanup_idle_images()
            self.engine.cleanup_idle_images()
        self.assertEqual({item['operation_id'] for item in retired}, {item['operation_id'] for item in observed})
        self.assertEqual(8, len(observed))
        self.assertEqual(latest['operation_id'], self.engine.status()['prepared_candidate']['operation_id'])

    def test_interrupted_image_write_is_rechecked_after_an_absent_scan(self) -> None:
        """Docker 迟到发布的角色仍由原终态记录回收。@return 无。"""
        from system_update_image_records import image_record
        operation = self._historical_image_operation('failed')
        entry = image_record('control', operation['target']['control'])
        operation['image_acquisitions'] = {'registry:control': {'source': 'registry', 'existed': False, 'image': entry}}
        self.engine._record(operation)
        receipt = self.root / 'operations' / operation['operation_id'] / 'image-cleanup.json'
        observed = []

        def cleanup(current, history, active, *, candidates, **options):
            observed.append(candidates)
            return {'absent' if len(observed) == 1 else 'removed': [entry['reference']]}

        with patch.object(self.backend, 'cleanup', side_effect=cleanup):
            self.engine.cleanup_idle_images()
            first = json.loads(receipt.read_text())
            self.assertEqual([], first['references'])
            self.assertIn(entry['reference'], first['absent_since'])
            self.engine.cleanup_idle_images()
            self.assertEqual(1, len(observed))
            self.engine.cleanup_idle_images(preferred=operation['operation_id'])
        self.assertEqual([[{**entry, 'operation_id': operation['operation_id'], 'write_pending': True}]] * 2, observed)
        self.assertEqual([entry['reference']], json.loads(receipt.read_text())['references'])

    def test_pending_failed_image_closes_after_a_fresh_absent_check(self) -> None:
        """持续缺席达到宽限后收口，重启继承原缺席时间。@return 无。"""
        from system_update_image_records import IMAGE_WRITE_GRACE_SECONDS, image_record
        operation = self._historical_image_operation('failed')
        identifier = operation['operation_id']
        entry = image_record('control', operation['target']['control'])
        reference = entry['reference']
        operation['image_acquisitions'] = {'registry:control': {'source': 'registry', 'existed': False, 'image': entry}}
        self.engine._record(operation)
        receipt = self.root / 'operations' / identifier / 'image-cleanup.json'
        now = 1000
        clock = SimpleNamespace(time=lambda: now, monotonic=lambda: now)
        with patch('system_updater.time', clock), patch.object(self.backend, 'cleanup', return_value={'absent': [reference]}) as remove:
            self.engine.cleanup_idle_images()
            now += IMAGE_WRITE_GRACE_SECONDS - 1
            restored = self.new_engine(self.policy, self.backend)
            restored.cleanup_idle_images()
            self.assertEqual({reference: 1000}, json.loads(receipt.read_text())['absent_since'])
            self.assertEqual([], json.loads(receipt.read_text())['references'])
            now += 1
            restored.cleanup_idle_images()
            restored.cleanup_idle_images()
        self.assertEqual(3, remove.call_count)
        self.assertEqual([reference], json.loads(receipt.read_text())['references'])

    def test_idle_cleanup_skips_storage_lock_when_no_candidate_is_due(self) -> None:
        """空闲无到期候选时避免存储锁，生命周期事件可立即再次核对。@return 无。"""
        with patch('system_updater.acquire_storage_lock') as storage, patch.object(self.backend, 'cleanup') as remove:
            self.engine.cleanup_idle_images()
            storage.assert_not_called()
            remove.assert_not_called()

        operation = self._historical_image_operation('failed')
        retained = [operation['target'][role]['reference'] for role in ('control', 'account')]
        with patch.object(self.backend, 'cleanup', return_value={'retained': retained}) as remove:
            self.engine.cleanup_idle_images()
            with patch('system_updater.acquire_storage_lock') as storage:
                self.engine.cleanup_idle_images()
                storage.assert_not_called()
            remove.assert_called_once()
            self.engine.cleanup_idle_images(preferred=operation['operation_id'])
        self.assertEqual(2, remove.call_count)

    def test_install_waits_for_its_own_cleanup_storage_lock(self) -> None:
        """空闲回收与安装并发时，安装等待本进程释放存储锁。@return 无。"""
        self._historical_image_operation('failed')
        cleaning, release, switching = threading.Event(), threading.Event(), threading.Event()
        acquire = self.engine._acquire_update_storage

        def cleanup(*args, **options):
            cleaning.set()
            if not release.wait(5):
                self.fail('合成回收等待超时')
            return {'removed': []}

        def transition_storage():
            switching.set()
            return acquire()

        with patch.object(self.backend, 'cleanup', side_effect=cleanup), \
                patch.object(self.engine, '_acquire_update_storage', side_effect=transition_storage):
            worker = threading.Thread(target=self.engine.cleanup_idle_images)
            worker.start()
            try:
                self.assertTrue(cleaning.wait(2))
                self.engine.submit('install', self.request())
                self.assertTrue(switching.wait(3))
                self.assertEqual('preparing', self.engine.status()['operation']['phase'])
            finally:
                release.set()
                worker.join(5)
            self.assertEqual('succeeded', self.join()['operation']['phase'])

    def test_node_retention_uses_partial_role_and_original_scope(self) -> None:
        """旧回执与新逐角色记录来自同一节点，备选视图回读保护最新准备。@return 无。"""
        from system_update_image_records import image_record
        old = self._historical_image_operation('cancelled')
        new = self._historical_image_operation('failed')
        current = self._historical_image_operation('prepared', current=True)
        node_key = 'a' * 32
        operation_id = new['operation_id']
        source_id = old['operation_id']
        old['node_prefetch_image'] = 'fixture'
        old['cluster_nodes'] = {'nodes': [{'node_id': 2, 'node_key': node_key, 'revision': 3,
            'phase': 'prepared', 'images': {'control': 'sha256:' + '1' * 64}}]}
        new.update(node_prefetch_image='fixture', node_prefetch_records=True)
        self.engine._record(old)
        self.engine._record(new)
        entry = image_record('account', new['target']['account'])
        atomic_json(self.root / 'operations' / operation_id / 'prefetch-records' / node_key / 'account.json',
            {'operation_id': operation_id, 'deployment': 'test', 'node_id': 2, 'node_key': node_key, 'node_revision': 2,
             'config_sha256': 'b' * 64, 'epoch': new['epoch'], 'image': entry, 'existed': False})
        body = {'deployment': 'test', 'node_id': 2, 'node_key': node_key, 'node_revision': 3,
            'config_sha256': 'b' * 64, 'after': None, 'protection_only': False}
        result = self.engine.node_image_retention(body)
        self.assertEqual({(source_id, 'control'), (operation_id, 'account')},
            {(item['operation_id'], item['role']) for item in result['candidates']})
        pending = [item['operation_id'] for item in result['candidates'] if item.get('write_pending')]
        self.assertEqual([operation_id], pending)
        self.assertIn(current['target']['control']['reference'], {item['reference'] for item in result['protected']})
        self.assertEqual([], self.engine.node_image_retention({**body, 'node_key': 'c' * 32})['candidates'])

    def test_missing_prepared_material_keeps_original_in_service(self) -> None:
        """候选失效在关闭准入前返回重下载入口。@return 无。"""
        download = self.request()
        self.engine.submit('prepare', download)
        self.join()
        self.backend.fail = 'verify_prepared'
        self.engine.submit('install', {**self.request(), 'prepared_operation_id': download['operation_id']})
        status = self.join()
        self.assertEqual(status['current_release'], self.old['release'])
        self.assertIsNone(status['prepared_candidate'])
        self.assertIn('重新下载', status['operation']['error'])
        self.assertNotIn('block', self.backend.calls)

    def test_local_rollout_starts_after_release_and_retries_only_selected_account(self) -> None:
        """中央接单与后台账号耗时无关，等待和故障独立记录。@return 无。"""
        accounts = {'a': '慢账号', 'b': '故障账号', 'c': '正常账号'}
        entered, release_slow, other_done = threading.Event(), threading.Event(), threading.Event()
        attempts = []
        self.backend.fast_transition = lambda *_: True
        self.backend.supports_local_rollout = lambda *_: True
        self.backend.cancel_inference = lambda *_: None
        original_capture = self.backend.capture

        def capture(current, central_only, *, control_only):
            self.assertTrue(central_only and control_only)
            return original_capture(current)

        self.backend.capture = capture
        self.backend.stage_local_rollout = lambda *_: {key: {
            'environment_id': key, 'name': name, 'generation': 1, 'state': 'queued'} for key, name in accounts.items()}

        def rollout(operation, item):
            key = item['environment_id']
            attempts.append(key)
            if key == 'a' and attempts.count(key) == 1:
                entered.set()
                release_slow.wait(10)
                return {'environment_id': key, 'state': 'waiting'}
            if key == 'b':
                raise TimeoutError('合成账号超时')
            other_done.set()
            return {'environment_id': key, 'state': 'updated'}

        self.backend.rollout_environment = rollout
        self.engine.submit('prepare', self.request())
        candidate = self.join()['prepared_candidate']
        self.assertTrue(candidate['fast_transition'])
        install = self.request()
        self.engine.submit('install', {**install, 'prepared_operation_id': candidate['operation_id']})
        try:
            self.assertTrue(entered.wait(10))
            status = self.engine.status()
            self.assertEqual(status['current_release'], self.target['release'])
            self.assertFalse(status['busy'])
            self.assertFalse(self.backend.blocked)
            self.assertIsNotNone(status['operation']['admission_reopened_at'])
            self.assertEqual(status['account_rollout']['accounts'][0]['state'], 'updating')
        finally:
            release_slow.set()
        self.assertTrue(other_done.wait(10))
        worker = self.engine.rollout_worker
        if worker:
            worker.join(10)
        status = self.engine.status()
        self.assertEqual([item['state'] for item in status['account_rollout']['accounts']], ['waiting', 'needs_check', 'updated'])
        self.engine = self.new_engine(self.engine.policy, self.backend)
        self.engine.resume()
        self.engine.retry_account(install['operation_id'], {'expected_revision': status['revision'], 'environment_id': 'a'})
        worker = self.engine.rollout_worker
        if worker:
            worker.join(10)
        self.assertEqual([item['state'] for item in self.engine.status()['account_rollout']['accounts']], ['updated', 'needs_check', 'updated'])
        self.assertEqual(attempts, ['a', 'b', 'c', 'a'])

    def test_paired_kernel_waits_for_last_sender_and_resumes_through_account_retry(self) -> None:
        """通过原入口先登记制品，再等实际 sender 完成换版并按原操作续办。@return 无。"""
        self.backend.fast_transition = self.backend.supports_local_rollout = lambda *_: True
        self.backend.cancel_inference = lambda *_: False
        self.backend.capture = lambda *_, **__: {'controls': {}, 'environments': [], 'metadata': {}}
        self.backend.stage_local_rollout = lambda *_: {'original': {
            'environment_id': 'original', 'name': '原账号', 'generation': 1, 'state': 'queued'}}
        self.backend.plan_tui_kernel = lambda operation: {'image': 'image', 'request': {
            'operation': operation['operation_id'], 'kernel': {'manifest_sha256': 'b' * 64}}}
        old_active = True
        probe_failed = True
        self.backend.rollout_environment = lambda _, item: {'environment_id': item['environment_id'],
            'state': 'stopped' if old_active else 'updated'}

        def probe(_):
            if probe_failed:
                raise ValueError('中央 sender 容器状态待核对')
            return ['original'] if old_active else []

        self.backend.tui_kernel_rollout_blockers = probe

        def update(plan, action):
            self.backend.calls.append(action)
            self.assertEqual(plan['request']['operation'], request['operation_id'])
            self.assertEqual(self.backend.blocked, action == 'stage')
            return {'selection': {'active': ('a' if action == 'stage' else 'b') * 64}}

        self.backend.update_tui_kernel = update
        request = self.request()
        self.engine.submit('install', request)
        self.join()
        worker = self.engine.rollout_worker
        if worker:
            worker.join(10)
        status = self.engine.status()
        self.assertEqual(status['account_rollout']['tui_kernel'], 'needs_check')
        self.assertEqual(status['account_rollout']['accounts'][0]['state'], 'needs_check')
        self.assertIn('容器状态待核对', status['account_rollout']['accounts'][0]['error'])
        self.assertLess(self.backend.calls.index('stage'), self.backend.calls.index('release'))
        self.assertNotIn('apply', self.backend.calls)
        self.engine = self.new_engine(self.policy, self.backend)
        self.engine.resume()
        probe_failed = False
        self.engine.retry_account(request['operation_id'],
            {'expected_revision': status['revision'], 'environment_id': 'original'})
        worker = self.engine.rollout_worker
        if worker:
            worker.join(10)
        status = self.engine.status()
        self.assertEqual(status['account_rollout']['tui_kernel'], 'needs_check')
        self.assertIn('原账号 sender 仍在运行', status['account_rollout']['accounts'][0]['error'])
        self.assertNotIn('apply', self.backend.calls)
        old_active = False
        self.engine.retry_account(request['operation_id'],
            {'expected_revision': status['revision'], 'environment_id': 'original'})
        worker = self.engine.rollout_worker
        if worker:
            worker.join(10)
        self.assertEqual(self.engine.status()['account_rollout']['tui_kernel'], 'active')
        self.assertEqual(self.backend.calls.count('apply'), 1)

    def test_rolling_kernel_checks_sender_even_with_empty_account_plan(self) -> None:
        """未登记的运行容器仍阻止激活，退场后可重新更新。@return 无。"""
        self.backend.fast_transition = self.backend.supports_local_rollout = lambda *_: True
        self.backend.cancel_inference = lambda *_: False
        self.backend.capture = lambda *_, **__: {'controls': {}, 'environments': [], 'metadata': {}}
        self.backend.stage_local_rollout = lambda *_: {}
        self.backend.plan_tui_kernel = lambda operation: {'image': 'account', 'request': {
            'operation': operation['operation_id'], 'kernel': {'manifest_sha256': 'b' * 64}}}
        self.backend.tui_kernel_rollout_blockers = lambda _: ['unregistered']

        def update(_, action):
            self.backend.calls.append(action)
            return {'selection': {'active': ('a' if action == 'stage' else 'b') * 64}}

        self.backend.update_tui_kernel = update
        self.engine.submit('install', self.request())
        state = self.join()
        self.assertEqual(state['operation']['phase'], 'restored')
        self.assertIn('仍有原 sender 运行', state['operation']['error'])
        self.assertEqual(state['current_release'], self.old['release'])
        self.assertNotIn('apply', self.backend.calls)

        self.backend.tui_kernel_rollout_blockers = lambda _: []
        self.engine.submit('install', self.request())
        self.assertEqual(self.join()['operation']['phase'], 'succeeded')
        self.assertEqual(self.backend.calls.count('apply'), 1)

    def test_control_only_rollout_continues_pending_kernel_for_the_same_account_image(self) -> None:
        """控制再次换版后沿用同一账号镜像及尚未完成的内核作业。@return 无。"""
        self._continue_pending_kernel_with_new_control(fast=True)

    def test_full_control_switch_waits_for_old_sender_and_keeps_pending_kernel(self) -> None:
        """全量换版等原发送器退场，随后沿原内核操作激活。@return 无。"""
        self._continue_pending_kernel_with_new_control(fast=False)

    def _continue_pending_kernel_with_new_control(self, *, fast: bool) -> None:
        self.backend.fast_transition = self.backend.supports_local_rollout = lambda *_: True
        self.backend.cancel_inference = lambda *_: False
        self.backend.capture = lambda *_, **__: {'controls': {}, 'environments': [], 'metadata': {}}
        self.backend.stage_local_rollout = lambda *_: {'original': {
            'environment_id': 'original', 'name': '原账号', 'generation': 1, 'state': 'queued'}}
        self.backend.plan_tui_kernel = lambda operation: {'image': 'account', 'request': {
            'operation': operation['operation_id'], 'kernel': {'manifest_sha256': 'a' * 64}}}
        self.backend.rollout_environment = lambda *_: {'environment_id': 'original', 'state': 'waiting'}
        self.backend.tui_kernel_rollout_blockers = lambda _: []
        actions = []

        def update(plan, action):
            actions.append((plan['request']['operation'], action))
            return {'selection': {'active': 'a' * 64}}

        self.backend.update_tui_kernel = update
        first = self.request()
        with patch('system_updater.account_rebuild_required', return_value=True):
            self.engine.submit('install', first)
        self.join()
        worker = self.engine.rollout_worker
        if worker:
            worker.join(10)
        self.assertEqual(self.engine.status()['account_rollout']['tui_kernel'], 'waiting')

        self.fixture.build['release'] = 'ci-125-1'
        for role, entry in self.fixture.build['images'].items():
            entry['reference'] = f'ghcr.io/silentflower/vibebench-v3-{role}:v3-ci-125-1'
        self.fixture.manifest.write_text(json.dumps(self.fixture.build))
        folder = self.root / 'releases/system-ci-125-1'
        next_release = create_release(self.fixture.manifest, self.fixture.policy, folder, self.fixture.key, [12, 1], '控制换版')
        self.engine.state['catalog'] = create_index(folder / 'system-release.json', None,
            self.fixture.root / 'next-catalog.json', self.fixture.key)
        self.backend.plan_tui_kernel = lambda _: None
        if not fast:
            self.backend.fast_transition = self.backend.supports_local_rollout = lambda *_: False
            self.backend.tui_kernel_rollout_blockers = lambda _: ['original']
            self.engine.submit('install', self.request(next_release))
            blocked = self.join()
            self.assertEqual(blocked['operation']['phase'], 'failed')
            self.assertIn('仍有原 sender 运行', blocked['operation']['error'])
            self.assertEqual(blocked['account_rollout']['tui_kernel'], 'waiting')
            self.assertEqual(blocked['current_release'], self.target['release'])
            self.backend.tui_kernel_rollout_blockers = lambda _: []
        self.backend.rollout_environment = lambda *_: {'environment_id': 'original', 'state': 'updated'}
        self.engine.submit('install', self.request(next_release))
        self.join()
        worker = self.engine.rollout_worker
        if worker:
            worker.join(10)
        status = self.engine.status()
        self.assertEqual(status['operation']['phase'], 'succeeded')
        self.assertEqual(status['components']['account']['release'], self.target['account']['release'])
        self.assertEqual(status['account_rollout'] and status['account_rollout']['tui_kernel'], 'active' if fast else None)
        self.assertEqual(actions, [(first['operation_id'], 'stage'), (first['operation_id'], 'apply')])

    def test_waiting_accounts_retry_after_restart_without_queueing_other_failures(self) -> None:
        """工具回执与维护占用在底座重启后续办，已完成和待人工核对的账号保留状态。@return 无。"""
        self.backend.fast_transition = lambda *_: False
        self.backend.supports_local_rollout = lambda *_: True
        self.backend.cancel_inference = lambda *_: False
        self.backend.prepare_nodes = lambda *_: self.fail('后台节点不参加中央排空')
        self.backend.resume_nodes = lambda *_: self.fail('后台节点不阻塞中央恢复接单')

        def capture(current, central_only, *, control_only):
            self.assertTrue(central_only and control_only)
            return {'controls': {}, 'environments': [], 'metadata': {},
                'nodes': [{'id': 2, 'name': '原工具轮节点'}]}

        self.backend.capture = capture
        self.backend.stage_local_rollout = lambda *_: {key: {
            'environment_id': key, 'name': key, 'generation': 2, 'state': 'queued'}
            for key in ('original', 'healthy', 'maintenance', 'unknown')}
        attempts = []
        original_online = False
        maintenance_online = False
        temporarily_active = True
        retried = threading.Event()

        def rollout(_, item):
            key = item['environment_id']
            attempts.append(key)
            if key == 'original' and not original_online:
                return {'environment_id': key, 'state': 'waiting', 'wait_reason': 'tui_receipt'}
            if key == 'unknown':
                return {'environment_id': key, 'state': 'needs_check'}
            if key == 'maintenance' and not maintenance_online:
                return {'environment_id': key, 'state': 'waiting'}
            if key == 'original' and temporarily_active:
                return {'environment_id': key, 'state': 'waiting'}
            if key == 'original':
                retried.set()
            return {'environment_id': key, 'state': 'updated'}

        self.backend.rollout_environment = rollout
        operation = self.request()
        with patch('system_updater.threading.Timer') as timer:
            self.engine.submit('install', operation)
            status = self.join()
            if self.engine.rollout_worker:
                self.engine.rollout_worker.join(10)
            self.assertFalse(status['busy'])
            self.assertFalse(status['operation']['fast_transition'])
            self.assertEqual(status['operation']['cluster_nodes']['phase'], 'background')
            self.assertEqual(status['current_release'], self.target['release'])
            self.assertEqual([row['state'] for row in self.engine.status()['account_rollout']['accounts']],
                ['waiting', 'updated', 'waiting', 'needs_check'])
            self.engine = self.new_engine(self.engine.policy, self.backend)
            self.engine.resume()
            delay, retry = timer.call_args.args
            self.assertEqual(delay, system_updater.ACCOUNT_ROLLOUT_RETRY_SECONDS)
            self.assertEqual(timer.call_args.kwargs['args'], (operation['operation_id'],))
            original_online = True
            maintenance_online = True
            retry(operation['operation_id'])
            if self.engine.rollout_worker:
                self.engine.rollout_worker.join(10)
            waiting = self.engine.status()['account_rollout']['accounts'][0]
            self.assertEqual((waiting['state'], waiting['wait_reason']), ('waiting', 'tui_receipt'))
            temporarily_active = False
            retry(operation['operation_id'])
            self.assertTrue(retried.wait(10))
            if self.engine.rollout_worker:
                self.engine.rollout_worker.join(10)
        self.assertEqual(attempts, ['original', 'healthy', 'maintenance', 'unknown', 'original', 'maintenance', 'original'])
        self.assertEqual([row['state'] for row in self.engine.status()['account_rollout']['accounts']],
            ['updated', 'updated', 'updated', 'needs_check'])

    def test_retains_candidate_probe_results_after_restoring_original(self) -> None:
        """原版恢复后按操作保留候选和恢复的独立证据。@return 无。"""
        candidate = {'gateway': {'state': 'ready', 'http_status': 200, 'attempts': 3},
            'orchestrator': {'state': 'http_error', 'http_status': 503, 'attempts': 3}}
        original = {role: {'state': 'ready', 'http_status': 200, 'attempts': 1} for role in candidate}

        def restore(operation, save):
            operation['control_health']['restore'] = original
            save()
            self.backend.blocked = False

        with patch.object(self.backend, 'wait_controls', side_effect=ControlHealthTimeout(candidate)), \
                patch.object(self.backend, 'restore', side_effect=restore):
            self.engine.submit('install', self.request())
            state = self.join()
        self.assertEqual(state['current_release'], self.old['release'])
        self.assertEqual(state['operation']['phase'], 'restored')
        self.assertEqual(state['operation']['control_health'], {'candidate': candidate, 'restore': original})
        self.assertEqual(state['operation']['error'], '候选控制服务健康验收超时')
        self.assertFalse(self.backend.blocked)

    def test_compatible_full_stop_aborts_before_block_when_node_cli_prefetch_fails(self) -> None:
        """P1-3：兼容全停升级在 block() 之前预取节点材料，若节点 CLI 预下载失败则零停服直接中止。@return 无。"""
        def fail_cli_prefetch(operation, selected, save, cancelled, *, emit=None):
            operation['cluster_nodes'] = {
                'phase': 'partial',
                'nodes': [{
                    'node_id': 2, 'name': '德国节点', 'phase': 'failed', 'running': False,
                    'preparation': {
                        'state': 'failed', 'phase': 'prefetching_cli', 'cli_version': '2.1.354',
                        'reason': '固定环境 CLI 版本 2.1.354 准备失败（安装超时）',
                    },
                }],
            }
            save()

        self.backend.prefetch_nodes = fail_cli_prefetch
        self.engine.submit('install', self.request())
        state = self.join()
        self.assertEqual(state['operation']['phase'], 'failed')
        self.assertIn('德国节点', state['operation']['error'])
        self.assertIn('2.1.354', state['operation']['error'])
        # 严格验证从未进入 block() 停服门禁！
        self.assertNotIn('block', self.backend.calls)
        self.assertFalse(self.backend.blocked)

    def test_local_rollout_surfaces_structured_cli_failure_reason(self) -> None:
        """本机账号滚动更新遇到 CLI 预下载失败时，将具体 CLI 版本与原因透传至 account_rollout。@return 无。"""
        self.backend.fast_transition = self.backend.supports_local_rollout = lambda *_: True
        self.backend.cancel_inference = lambda *_: False
        self.backend.capture = lambda *_, **__: {'controls': {}, 'environments': [], 'metadata': {}}
        self.backend.stage_local_rollout = lambda *_: {
            'env-a': {'environment_id': 'env-a', 'name': 'Claude-A', 'generation': 2, 'state': 'queued'},
            'env-b': {'environment_id': 'env-b', 'name': 'Claude-B', 'generation': 3, 'state': 'queued'},
        }
        self.backend.rollout_environment = lambda _, item: (
            {'environment_id': 'env-a', 'state': 'needs_check', 'error_code': 'cli_timeout',
             'cli_version': '2.1.354', 'error': '固定环境 CLI 版本 2.1.354 准备失败（安装超时）'}
            if item['environment_id'] == 'env-a'
            else {'environment_id': 'env-b', 'state': 'updated'}
        )
        self.engine.submit('install', self.request())
        self.join()
        if self.engine.rollout_worker:
            self.engine.rollout_worker.join(10)
        accounts = {row['environment_id']: row for row in self.engine.status()['account_rollout']['accounts']}
        self.assertEqual(accounts['env-a']['state'], 'needs_check')
        self.assertIn('2.1.354', accounts['env-a']['error'])
        self.assertIn('安装超时', accounts['env-a']['error'])
        self.assertEqual(accounts['env-b']['state'], 'updated')


    def test_equal_content_repository_migration_selects_new_account_source(self) -> None:
        """同内容跨仓库也展示重建，并选择新签名来源。@return None。"""
        self.fixture.build['release'] = 'ci-125-1'
        for role, entry in self.fixture.build['images'].items():
            entry['reference'] = f'ghcr.io/silentflower/flower2api-{role}:v3-ci-125-1'
        self.fixture.manifest.write_text(json.dumps(self.fixture.build))
        folder = self.root / 'releases/system-ci-125-1'
        target = create_release(self.fixture.manifest, self.fixture.policy, folder,
            self.fixture.key, [12, 1], '同内容仓库迁移')
        self.assertEqual(target['account']['content_sha256'], self.old['account']['content_sha256'])
        self.engine.state['catalog'] = create_index(folder / 'system-release.json', self.fixture.root / 'catalog.json',
            self.fixture.root / 'new-catalog.json', self.fixture.key)
        row = next(item for item in self.engine.releases()['releases'] if item['release'] == target['release'])
        self.assertTrue(row['account_changed'])
        self.engine.submit('install', self.request(target))
        state = self.join()
        self.assertEqual(state['operation']['phase'], 'succeeded')
        self.assertEqual(state['components']['account']['reference'], target['account']['reference'])
        self.assertEqual(state['components']['account']['release'], 'ci-125-1')

    def test_download_progress_is_visible_and_cannot_undo_cancel(self) -> None:
        """实时读数沿同一操作公开，后到读数保留先发取消。@return 无。"""
        visible = threading.Event()
        release = threading.Event()
        reading = {'source': 'registry', 'component': 'control', 'state': 'downloading',
            'downloaded_bytes': 5, 'total_bytes': 10}

        def prepare(_release, _selection, _folder, report, *, original_control, record_image):
            report(reading)
            visible.set()
            if release.wait(10):
                report({**reading, 'state': 'verifying', 'downloaded_bytes': 10})

        self.backend.prepare = prepare
        body = self.request()
        operation = body['operation_id']
        self.engine.submit('prepare', body)
        try:
            self.assertTrue(visible.wait(10))
            self.assertEqual(reading, self.engine.status()['operation']['download_progress'])
            self.assertEqual(reading, self.engine.operation(operation)['download_progress'])
            self.engine.control(operation, 'cancel', {'expected_revision': self.engine.status()['revision']})
        finally:
            release.set()
        final = self.join()
        self.assertEqual('cancelled', final['operation']['phase'])
        self.assertTrue(final['operation']['cancel_requested'])
        self.assertIsNone(final['prepared_candidate'])
        self.assertFalse(self.backend.blocked)

    def test_prepare_failure_keeps_current_and_gate_open(self) -> None:
        """准备失败保持原安装，维护副作用为零。

        :return: None。
        """
        self.backend.fail = 'prepare'
        self.engine.submit('install', self.request())
        state = self.join()
        self.assertEqual(state['operation']['phase'], 'failed')
        self.assertEqual(state['current_release'], self.old['release'])
        self.assertFalse(self.backend.blocked)
        self.assertNotIn('switch', self.backend.calls)

    def test_expired_catalog_does_not_authorize_installation(self) -> None:
        """已验签缓存过期后提示仍可读，安装必须重新检查。@return None。"""
        self.engine.state['catalog']['expires_at'] = '2000-01-01T00:00:00Z'
        self.assertFalse(self.engine.releases()['fresh'])
        with self.assertRaises(ValueError):
            self.engine.submit('install', self.request())
        self.assertFalse(self.backend.calls)

    def test_long_multibyte_release_history_survives_restart(self) -> None:
        """合法中文说明及完整保留窗口在重启读取时保持可用。@return None。"""
        old = copy.deepcopy(self.old)
        old['changes'] = '更' * 8000
        folder = self.root / 'releases' / old['release']
        atomic_json(folder / 'system-release.json', old)
        (folder / 'system-release.sig').unlink()
        sign_file(folder / 'system-release.json', self.fixture.key)
        state = copy.deepcopy(self.engine.state)
        state['current']['release'] = old
        state['history'] = [copy.deepcopy(state['current']) for _ in range(64)]
        atomic_json(self.root / 'state.json', state)
        self.assertGreater((self.root / 'state.json').stat().st_size, 1024 * 1024)
        restored = self.new_engine(self.policy, self.backend)
        self.assertEqual(restored.status()['current_release'], old['release'])

    def test_committed_install_recovers_partial_remote_gate_release(self) -> None:
        """已提交版本释放部分节点后断连，重启只续办本次开放。@return 无。"""
        body = self.request()
        peer = {'id': 2, 'node_key': 'e' * 32, 'config_sha256': 'f' * 64}
        snapshot = {**self.backend.capture(), 'stopped_gate_nodes': [peer]}

        def freeze(operation, save):
            operation['stopped_gate_intents'] = [peer]
            save()
            return True

        with patch.object(self.backend, 'capture', return_value=snapshot), \
                patch.object(self.backend, 'freeze_stopped_nodes', freeze, create=True), \
                patch.object(self.backend, 'release', side_effect=TimeoutError('节点开放回执丢失')):
            self.engine.submit('install', body)
            state = self.join()
        self.assertEqual(state['operation']['phase'], 'reconcile')
        self.assertEqual(state['current_release'], self.target['release'])
        self.assertEqual(self.engine._operation(body['operation_id'])['stopped_gate_intents'], [peer])
        self.engine = self.new_engine(self.policy, self.backend)
        self.engine.control(body['operation_id'], 'recover', {'expected_revision': state['revision']})
        self.assertEqual(self.join()['operation']['phase'], 'succeeded')
        self.assertEqual(self.backend.calls.count('switch'), 1)
        self.assertIn('committed', self.backend.calls)
        self.assertNotIn('restore', self.backend.calls)

    def test_changed_node_between_drain_and_final_capture_keeps_original(self) -> None:
        """最后冻结时发现节点改配，禁止切换并向原节点收口。@return 无。"""
        peers = [{'id': 2, 'node_key': 'a' * 32, 'config_sha256': 'b' * 64}]
        first = {**self.backend.capture(), 'stopped_gate_nodes': peers}
        changed = {**first, 'stopped_gate_nodes': [{**peers[0], 'config_sha256': 'c' * 64}]}
        with patch.object(self.backend, 'capture', side_effect=[first, changed]), \
                patch.object(self.backend, 'freeze_stopped_nodes', return_value=True, create=True):
            self.engine.submit('install', self.request())
            state = self.join()
        self.assertEqual(state['operation']['phase'], 'failed')
        self.assertEqual(state['current_release'], self.old['release'])
        self.assertIn('abandon', self.backend.calls)
        self.assertNotIn('switch', self.backend.calls)

    def test_failed_health_restores_original(self) -> None:
        """候选验收失败后完成原版恢复。

        :return: None。
        """
        self.backend.fail = 'health'
        self.engine.submit('install', self.request())
        state = self.join()
        self.assertEqual(state['operation']['phase'], 'restored')
        self.assertEqual(state['current_release'], self.old['release'])
        self.assertIn('restore', self.backend.calls)
        self.assertFalse(self.backend.blocked)

    def test_steps_record_each_phase_once(self) -> None:
        """每次进入新阶段追加一条带时间的步骤，排空等待的重复写入不重复记录。

        :return: None。
        """
        pending = iter([False, False])
        drained = self.backend.drained

        def slow_drain(*args):
            self.backend.ready = next(pending, True)
            return drained(*args)
        self.backend.drained = slow_drain
        self.engine.submit('install', self.request())
        state = self.join()
        steps = state['operation']['steps']
        self.assertEqual([step['phase'] for step in steps],
            ['preparing', 'draining', 'switching', 'verifying', 'committing', 'succeeded'])
        self.assertTrue(all(isinstance(step['at'], str) and step['at'] for step in steps))
        self.assertEqual(self.backend.calls.count('drained'), 3)
        self.assertEqual(self.engine.operation(state['operation']['operation_id'])['steps'], steps)

    def test_steps_include_host_restore_path(self) -> None:
        """宿主恢复回调直接改写的数据库恢复阶段同样进入步骤记录。

        :return: None。
        """
        self.backend.fail = 'health'
        restore = self.backend.restore

        def host_restore(operation, save):
            # 与 system_update_host.restore 相同：直接写 phase 后经回调落盘。
            operation['phase'] = 'restoring_data'
            save()
            operation['phase'] = 'restoring'
            save()
            restore(operation, save)
        self.backend.restore = host_restore
        self.engine.submit('install', self.request())
        state = self.join()
        self.assertEqual([step['phase'] for step in state['operation']['steps']],
            ['preparing', 'draining', 'switching', 'verifying', 'restoring', 'restoring_data', 'restoring', 'restored'])

    def test_legacy_operation_without_steps(self) -> None:
        """没有步骤记录的旧操作照常公开，steps 为空。

        :return: None。
        """
        body = self.request()
        with patch.object(self.engine, '_execute'):
            self.engine.submit('install', body)
            self.engine.worker.join(1)
        legacy = self.engine._operation(body['operation_id'])
        del legacy['steps']
        atomic_json(self.root / 'operations' / body['operation_id'] / 'operation.json', legacy)
        self.assertIsNone(self.engine.status()['operation']['steps'])
        self.assertIsNone(self.engine.operation(body['operation_id'])['steps'])

    def test_steps_keep_latest_limit(self) -> None:
        """反复进入阶段时只保留最近的固定条数。

        :return: None。
        """
        body = self.request()
        with patch.object(self.engine, '_execute'):
            self.engine.submit('install', body)
            self.engine.worker.join(1)
        operation = self.engine._operation(body['operation_id'])
        for index in range(70):
            self.engine._phase(operation, 'restoring' if index % 2 else 'restoring_data')
        steps = self.engine.operation(body['operation_id'])['steps']
        self.assertEqual(len(steps), system_updater.STEP_LIMIT)
        self.assertEqual(steps[-1]['phase'], 'restoring')
        self.assertEqual(steps[0]['phase'], 'restoring_data')

    def test_cleanup_failure_keeps_verified_target(self) -> None:
        """异步回收失败不影响已恢复接单的成功态，待回收标记保留并由空闲巡检安全补清且支持历史 pending 恢复。

        :return: None。
        """
        self.backend.fail = 'cleanup'
        self.engine.submit('install', self.request())
        state = self.join()
        if self.engine.cleanup_worker is not None:
            self.engine.cleanup_worker.join(5)
        op_id = state['operation']['operation_id']
        self.assertEqual(state['operation']['phase'], 'succeeded')
        self.assertEqual(state['current_release'], self.target['release'])
        self.assertFalse(self.backend.blocked)
        self.assertEqual(self.engine.state.get('pending_cleanup_operation'), op_id)
        self.assertIsNone(self.engine.operation(op_id).get('cleanup'))
        # 并发写回的账号滚动进度不会被后续异步回收回执覆盖。
        self.engine._merge_operation_fields(op_id, {'account_rollout': {'env-1': {'state': 'updated'}}})
        self.backend.fail = None
        self.engine.cleanup_idle_images(include_pending=True)
        self.assertIsNone(self.engine.state.get('pending_cleanup_operation'))
        merged = self.engine._operation(op_id)
        self.assertEqual(merged['cleanup']['status'], 'passed')
        self.assertEqual(merged['account_rollout']['env-1']['state'], 'updated')
        self.assertEqual(self.backend.calls.count('switch'), 1)
        # 兼容历史遗留 succeeded_cleanup_pending 仍可通过 recover 收口。
        self.engine._merge_operation_fields(op_id, {'phase': 'succeeded_cleanup_pending'})
        self.engine.control(op_id, 'recover', {'expected_revision': self.engine.status()['revision']})
        self.assertEqual(self.join()['operation']['phase'], 'succeeded')
        self.assertEqual(self.backend.calls.count('switch'), 1)

    def test_drain_timeout_releases_only_original_operation(self) -> None:
        """排空截止后原工作可继续，控制切换为零。

        :return: None。
        """
        self.backend.ready = False
        times = iter([0, 1000])
        with patch.object(system_updater, 'time', SimpleNamespace(monotonic=lambda: next(times), sleep=lambda _: None)):
            self.engine.submit('install', self.request())
            state = self.join()
        self.assertEqual(state['operation']['phase'], 'failed')
        self.assertIn('abandon', self.backend.calls)
        self.assertNotIn('switch', self.backend.calls)
        self.assertFalse(self.backend.blocked)

    def test_cancel_survives_worker_stale_phase_snapshot(self) -> None:
        """已接受的取消意图不会被执行线程的旧阶段快照覆盖。@return None。"""
        body = self.request()
        with patch.object(self.engine, '_execute'):
            self.engine.submit('install', body)
            self.engine.worker.join(1)
        stale = self.engine._operation(body['operation_id'])
        self.engine._phase(stale, 'draining')
        accepted = self.engine.control(body['operation_id'], 'cancel', {'expected_revision': self.engine.state['revision']})
        self.assertTrue(accepted['cancel_requested'])
        self.engine._phase(stale, 'draining', blockers=['合成在途工作'])
        self.assertTrue(self.engine._cancelled(stale))
        self.assertTrue(self.engine.operation(body['operation_id'])['cancel_requested'])

    def test_cancel_during_final_capture_prevents_switch(self) -> None:
        """排空后最后一次现场采集期间接受的取消必须保持原版。@return None。"""
        body = self.request()
        capture = self.backend.capture
        calls = 0

        def cancel_during_capture(*args):
            """在最后一次采集精确插入已接受的取消。:param args: 原现场。@return 合成快照。"""
            nonlocal calls
            calls += 1
            if calls == 2:
                self.engine.control(body['operation_id'], 'cancel', {'expected_revision': self.engine.state['revision']})
            return capture(*args)

        with patch.object(self.backend, 'capture', side_effect=cancel_during_capture):
            self.engine.submit('install', body)
            state = self.join()
        self.assertEqual(state['operation']['phase'], 'cancelled')
        self.assertEqual(state['current_release'], self.old['release'])
        self.assertNotIn('switch', self.backend.calls)
        self.assertFalse(self.backend.blocked)

    def test_cancel_after_switch_boundary_is_rejected(self) -> None:
        """进入已持久化的切换阶段后取消请求明确冲突。@return None。"""
        body = self.request()
        with patch.object(self.engine, '_execute'):
            self.engine.submit('install', body)
            self.engine.worker.join(1)
        operation = self.engine._operation(body['operation_id'])
        self.engine._phase(operation, 'switching')
        with self.assertRaises(UpdateConflict):
            self.engine.control(body['operation_id'], 'cancel', {'expected_revision': self.engine.state['revision']})

    def test_restart_before_switch_recovers_without_repeating_install(self) -> None:
        """切换前持久中断在重启后收口，原版保持。

        :return: None。
        """
        body = self.request()
        with patch.object(self.engine, '_execute'):
            self.engine.submit('install', body)
            self.engine.worker.join(1)
        operation = self.engine._operation(body['operation_id'])
        operation['before'] = self.backend.capture(self.engine.state['current'])
        self.engine._phase(operation, 'draining')
        self.backend.block(operation)
        restored = self.new_engine(self.policy, self.backend)
        restored.resume()
        restored.worker.join(3)
        self.assertEqual(restored.status()['operation']['phase'], 'failed')
        self.assertFalse(self.backend.blocked)
        self.assertNotIn('switch', self.backend.calls)

    def test_restart_during_node_prefetch_revokes_before_finishing_preparation(self) -> None:
        """准备期中断后先保存专用撤销，迟到维护容器可读到原子替换记录。@return 无。"""
        body = self.request()
        with patch.object(self.engine, '_execute'):
            self.engine.submit('prepare', body)
            self.engine.worker.join(1)
        operation = self.engine._operation(body['operation_id'])
        operation['node_prefetch_image'] = 'verified-image'
        self.engine._record(operation)

        def revoke(saved, save):
            """按恢复入口持久化撤销。@param saved 原操作。@param save 原回调。@return 无。"""
            saved['node_prefetch_cancelled'] = True
            save()
            self.assertTrue(self.engine._operation(body['operation_id'])['node_prefetch_cancelled'])
            self.assertEqual(saved['phase'], 'preparing')

        with patch.object(self.backend, 'cancel_node_prefetch', side_effect=revoke, create=True) as cancel:
            restored = self.new_engine(self.policy, self.backend)
            restored.resume()
            restored.worker.join(3)
        self.assertFalse(restored.worker.is_alive())
        cancel.assert_called_once()
        self.assertEqual(restored.status()['operation']['phase'], 'failed')

    def test_socket_auth_and_frozen_contract(self) -> None:
        """真实私有 HTTP 拒绝无令牌及未知字段，并读取同一持久状态。

        :return: None。
        """
        path = self.root / 'socket/updater.sock'
        server = UpdateServer(str(path), UpdateHTTPHandler)
        server.token, server.engine = 'a' * 64, self.engine
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            connection = UnixUpdateConnection(path)
            connection.request('GET', '/status')
            self.assertEqual(connection.getresponse().status, 403)
            connection.close()
            connection = UnixUpdateConnection(path)
            connection.request('GET', '/status', headers={'Authorization': 'Bearer ' + server.token})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read())['current_release'], self.old['release'])
            connection.close()
            connection = UnixUpdateConnection(path)
            connection.request('POST', '/install', body=json.dumps({**self.request(), 'command': 'forbidden'}),
                headers={'Authorization': 'Bearer ' + server.token})
            self.assertEqual(connection.getresponse().status, 400)
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            worker.join(2)

    def test_prepare_releases_immediately_and_install_preempts_background_prefetch(self) -> None:
        """本机准备完成立即进入 prepared，远程节点后台预取被后续 install 抢占取消且不再重复同步预取。"""
        started = threading.Event()
        release = threading.Event()
        prefetch_calls = []
        cancelled_ops = []

        def fake_prefetch(op, selected, save, cancelled, *, emit=None):
            prefetch_calls.append(op['operation_id'])
            op['node_prefetch_image'] = 'img-control'
            save()
            started.set()
            while not cancelled() and not release.is_set():
                release.wait(0.02)
            op['cluster_nodes'] = {'phase': 'cancelled' if cancelled() else 'prefetched', 'nodes': []}
            save()

        def fake_cancel(op, save):
            cancelled_ops.append(op['operation_id'])
            op['node_prefetch_cancelled'] = True
            save()

        with patch.object(self.backend, 'fast_transition', return_value=True, create=True), \
                patch.object(self.backend, 'cancel_inference', return_value=False, create=True), \
                patch.object(self.backend, 'prefetch_nodes', side_effect=fake_prefetch, create=True), \
                patch.object(self.backend, 'cancel_node_prefetch', side_effect=fake_cancel, create=True):
            prep_req = self.request()
            self.engine.submit('prepare', prep_req)
            prep_state = self.join()
            self.assertEqual(prep_state['operation']['phase'], 'prepared')
            self.assertFalse(prep_state['busy'])
            self.assertTrue(started.wait(3), '后台节点预取未启动')
            self.assertEqual(self.engine.state.get('active_prefetch_operation'), prep_req['operation_id'])
            # 保护集应覆盖正在后台预取的候选操作。
            _, ignored = self.engine._image_protections()
            self.assertIn(prep_req['operation_id'], ignored)

            # 立刻触发消费该 prepared_operation_id 的 install：应抢占取消后台预取且不再同步调 prefetch_nodes。
            inst_req = {**self.request(), 'prepared_operation_id': prep_req['operation_id']}
            self.engine.submit('install', inst_req)
            inst_state = self.join()
            self.assertEqual(inst_state['operation']['phase'], 'succeeded')
            self.assertEqual(prefetch_calls, [prep_req['operation_id']])
            self.assertIn(prep_req['operation_id'], cancelled_ops)
            self.assertIsNone(self.engine.state.get('active_prefetch_operation'))
            self.assertTrue(self.engine._operation(prep_req['operation_id']).get('node_prefetch_cancelled'))

    def test_resume_cleans_orphaned_background_prefetch_operation(self) -> None:
        """宿主机重启时若存在 active_prefetch_operation，resume 收口遗留容器并将残留 prefetching 合并为 cancelled。"""
        body = self.request()
        with patch.object(self.engine, '_execute'):
            self.engine.submit('prepare', body)
            self.engine.worker.join(1)
        op = self.engine._operation(body['operation_id'])
        op['node_prefetch_image'] = 'verified-image'
        op['cluster_nodes'] = {'phase': 'prefetching', 'nodes': [{'node_id': 2, 'name': '德国', 'phase': 'prefetching', 'running': False}]}
        self.engine._finish(op, 'prepared')
        self.engine.state['active_prefetch_operation'] = body['operation_id']
        self.engine._persist()

        cancelled = []

        def revoke(saved, save):
            cancelled.append(saved['operation_id'])
            saved['node_prefetch_cancelled'] = True
            save()

        with patch.object(self.backend, 'cancel_node_prefetch', side_effect=revoke, create=True):
            restarted = self.new_engine(self.policy, self.backend)
            restarted.resume()
        self.assertEqual(cancelled, [body['operation_id']])
        self.assertIsNone(restarted.state.get('active_prefetch_operation'))
        final_op = restarted._operation(body['operation_id'])
        self.assertEqual(final_op['phase'], 'prepared')
        self.assertTrue(final_op.get('node_prefetch_cancelled'))
        self.assertEqual(final_op['cluster_nodes']['phase'], 'cancelled')

    def test_resume_preserves_prefetch_ownership_when_docker_cleanup_fails(self) -> None:
        """启动清理孤儿预取容器失败时，resume 记告警且保留归属与节点状态，供后续安装复查清理。"""
        body = self.request()
        with patch.object(self.engine, '_execute'):
            self.engine.submit('prepare', body)
            self.engine.worker.join(1)
        op = self.engine._operation(body['operation_id'])
        op['node_prefetch_image'] = 'verified-image'
        op['cluster_nodes'] = {'phase': 'prefetching', 'nodes': [{'node_id': 2, 'name': '德国', 'phase': 'prefetching', 'running': False}]}
        self.engine._finish(op, 'prepared')
        self.engine.state['active_prefetch_operation'] = body['operation_id']
        self.engine._persist()

        calls = []

        def flaky_revoke(saved, save):
            calls.append(saved['operation_id'])
            if len(calls) == 1:
                raise RuntimeError('Docker 守护进程尚未就绪')
            saved['node_prefetch_cancelled'] = True
            save()

        with patch.object(self.backend, 'cancel_node_prefetch', side_effect=flaky_revoke, create=True):
            restarted = self.new_engine(self.policy, self.backend)
            restarted.resume()
            # 启动清理失败后必须保留 active_prefetch_operation 与原 prefetching 状态。
            self.assertEqual(restarted.state.get('active_prefetch_operation'), body['operation_id'])
            self.assertEqual(restarted._operation(body['operation_id'])['cluster_nodes']['phase'], 'prefetching')
            # 后续新操作进入 _execute 时复查并成功清理后，才释放归属与更新节点阶段。
            restarted.submit('install', self.request())
            state = restarted.worker.join(10)
            self.assertIsNone(state)
            self.assertFalse(restarted.worker.is_alive())
            self.assertEqual(restarted.status()['operation']['phase'], 'succeeded')
            self.assertEqual(calls, [body['operation_id'], body['operation_id']])
            self.assertIsNone(restarted.state.get('active_prefetch_operation'))
            self.assertEqual(restarted._operation(body['operation_id'])['cluster_nodes']['phase'], 'cancelled')

    def test_post_release_persistence_failure_reconciles_without_rollback(self) -> None:
        """恢复接单后单次或连续两次写盘异常绝不误入 restore()，磁盘恢复后可直接经恢复入口续办成功。"""
        for target_file, fail_count in (('operation.json', 1), ('state.json', 1), ('operation.json', 2)):
            with self.subTest(target_file=target_file, fail_count=fail_count):
                self.setUp()
                real_atomic = system_updater.atomic_json
                armed = {'remaining': 0}
                orig_release = self.backend.release

                def release_then_arm(operation):
                    orig_release(operation)
                    armed['remaining'] = fail_count

                def flaky_atomic(path, payload):
                    if armed['remaining'] > 0 and Path(path).name == target_file:
                        armed['remaining'] -= 1
                        raise OSError('合成磁盘写盘失败')
                    return real_atomic(path, payload)

                with patch.object(self.backend, 'release', side_effect=release_then_arm), \
                        patch.object(system_updater, 'atomic_json', side_effect=flaky_atomic):
                    self.engine.submit('install', self.request())
                    state = self.join()
                self.assertNotIn('restore', self.backend.calls)
                self.assertEqual(state['current_release'], self.target['release'])
                self.assertEqual(state['operation']['phase'], 'reconcile')
                self.assertEqual(self.engine.state.get('active_operation'), state['operation']['operation_id'])
                if fail_count == 2:
                    # 连续两次写盘失败时磁盘仍为 committing + release_started=True，无需重启更新器即可调用恢复入口。
                    persisted = self.engine._operation(state['operation']['operation_id'])
                    self.assertEqual(persisted['phase'], 'committing')
                    self.assertTrue(persisted.get('release_started'))
                self.engine.control(state['operation']['operation_id'], 'recover', {'expected_revision': state['revision']})
                recovered = self.join()
                self.assertEqual(recovered['operation']['phase'], 'succeeded')
                self.assertNotIn('restore', self.backend.calls)

    def test_kernel_activation_does_not_clobber_concurrent_async_cleanup(self) -> None:
        """异步回收先于内核激活写回时，内核激活只合并自身字段，不反向抹除 cleanup 回执。"""
        body = self.request()
        with patch.object(self.engine, '_execute'):
            self.engine.submit('install', body)
            self.engine.worker.join(1)
        op = self.engine._operation(body['operation_id'])
        op['phase'] = 'succeeded'
        op['admission_reopened_at'] = '2026-12-19T10:00:00Z'
        op['account_rollout'] = {'env-1': {'environment_id': 'env-1', 'name': 'agy:14', 'state': 'updated'}}
        op['tui_kernel'] = {'image': 'sha256:' + '2' * 64, 'request': {'operation': 'a' * 32,
            'original_image': 'sha256:' + '1' * 64, 'target_image': 'sha256:' + '2' * 64, 'kernel': None}}
        self.engine.state['active_operation'] = None
        self.engine.state['current'] = op['selected']
        self.engine.state['account_rollout_operation'] = op['operation_id']
        self.engine.state['pending_cleanup_operation'] = op['operation_id']
        self.engine._record(op)

        entered_apply = threading.Event()
        cleanup_done = threading.Event()

        def slow_apply(plan, action):
            entered_apply.set()
            self.assertTrue(cleanup_done.wait(3), '并发异步回收未完成')
            return {'selection': {'active': 'b' * 64, 'previous': None, 'revision': 2}}

        with patch.object(self.backend, 'tui_kernel_rollout_blockers', return_value=[], create=True), \
                patch.object(self.backend, 'update_tui_kernel', side_effect=slow_apply, create=True):
            kernel_thread = threading.Thread(target=self.engine._activate_rolled_out_kernel, args=(copy.deepcopy(op),))
            kernel_thread.start()
            self.assertTrue(entered_apply.wait(3))
            self.engine.cleanup_idle_images(include_pending=True)
            cleanup_done.set()
            kernel_thread.join(5)
            self.assertFalse(kernel_thread.is_alive())
        final_op = self.engine._operation(op['operation_id'])
        self.assertEqual(final_op['cleanup']['status'], 'passed')
        self.assertEqual(final_op['tui_kernel']['applied']['active'], 'b' * 64)

    def test_non_fast_install_prefetches_nodes_before_blocking_admission(self) -> None:
        """非快速兼容安装（central_only=False）在关门停服前仍同步完成节点预取，不把节点拉取拖入停服期。"""
        order = []

        def fake_prefetch(op, selected, save, cancelled, *, emit=None):
            self.assertFalse(self.backend.blocked, '兼容安装节点预取应在关门前执行')
            order.append('prefetch_nodes')

        orig_block = self.backend.block

        def track_block(op):
            order.append('block')
            orig_block(op)

        with patch.object(self.backend, 'prefetch_nodes', side_effect=fake_prefetch, create=True), \
                patch.object(self.backend, 'block', side_effect=track_block):
            self.engine.submit('install', self.request())
            state = self.join()
        self.assertEqual(state['operation']['phase'], 'succeeded')
        self.assertEqual(order, ['prefetch_nodes', 'block'])

    def test_verifying_overlaps_tui_kernel_stage_with_wait_controls_and_rolls_back_on_error(self) -> None:
        """滚动更新在 verifying 中并发执行内核入库与控制服务探活，任一失败先汇合再统一回滚。"""
        stage_entered = threading.Event()
        wait_entered = threading.Event()
        both_concurrent = threading.Event()
        kernel_plan = {'image': 'sha256:' + '2' * 64, 'request': {'operation': 'a' * 32,
            'original_image': 'sha256:' + '1' * 64, 'target_image': 'sha256:' + '2' * 64, 'kernel': None}}

        def fake_stage(plan, action):
            if action == 'stage':
                stage_entered.set()
                if wait_entered.wait(2):
                    both_concurrent.set()
                raise ValueError('合成内核入库失败')
            return {'selection': {'active': 'a' * 64, 'previous': None, 'revision': 1}}

        def fake_wait(*args, **kwargs):
            wait_entered.set()
            stage_entered.wait(2)
            return {'gateway': {'state': 'ready', 'attempts': 1, 'http_status': 200, 'duration_ms': 1}}

        with patch.object(self.backend, 'supports_local_rollout', return_value=True, create=True), \
                patch.object(self.backend, 'capture', side_effect=lambda *args, **kwargs: {
                    'controls': {}, 'environments': [], 'metadata': {}, 'env_sha256': 'a' * 64}), \
                patch.object(self.backend, 'cancel_inference', return_value=False, create=True), \
                patch.object(self.backend, 'plan_tui_kernel', return_value=kernel_plan, create=True), \
                patch.object(self.backend, 'update_tui_kernel', side_effect=fake_stage, create=True), \
                patch.object(self.backend, 'wait_controls', side_effect=fake_wait, create=True):
            self.engine.submit('install', self.request())
            state = self.join()
        self.assertTrue(both_concurrent.is_set(), '内核入库未与控制服务探活并发重叠')
        self.assertEqual(state['operation']['phase'], 'restored')
        self.assertIn('restore', self.backend.calls)

    def test_sse_events_replay_cursor_ring_buffer_and_subscriber_limit(self) -> None:
        """真实 Unix socket /events 支持 Last-Event-ID 与 after 续传、200 条环缓冲截断及并发上限 429。"""
        path = self.root / 'socket/updater.sock'
        server = UpdateServer(str(path), UpdateHTTPHandler)
        server.token, server.engine = 'b' * 64, self.engine
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        connections = []
        try:
            for index in range(205):
                self.engine.emit_event('download', 'info', f'事件-{index}', progress_percent=index % 101)
            # 环形缓冲上限为 200，after=202 只返回 id 203/204/205。
            conn = UnixUpdateConnection(path, timeout=5)
            conn.request('GET', '/events?after=202', headers={'Authorization': 'Bearer ' + server.token})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertIn('text/event-stream', resp.getheader('Content-Type', ''))
            self.assertEqual(resp.getheader('X-V3-Event-Stream-Id'), self.engine._event_stream_id)
            received = []
            while len(received) < 3:
                line = resp.fp.readline(4096).decode('utf-8')
                if line.startswith('data: '):
                    received.append(json.loads(line[6:]))
            resp.close()
            conn.close()
            self.assertEqual([item['id'] for item in received], [203, 204, 205])

            # 模拟宿主重启后客户端携带更大旧游标（9999 > 当前序号 205）：应自动归零并重放当前缓冲。
            conn_reset = UnixUpdateConnection(path, timeout=5)
            conn_reset.request('GET', '/events', headers={'Authorization': 'Bearer ' + server.token, 'Last-Event-ID': '9999'})
            resp_reset = conn_reset.getresponse()
            self.assertEqual(resp_reset.status, 200)
            first_after_reset = None
            while first_after_reset is None:
                line = resp_reset.fp.readline(4096).decode('utf-8')
                if line.startswith('data: '):
                    first_after_reset = json.loads(line[6:])
            self.assertEqual(first_after_reset['id'], 6)
            resp_reset.close()
            conn_reset.close()

            # Last-Event-ID 续传测试。
            conn2 = UnixUpdateConnection(path, timeout=5)
            conn2.request('GET', '/events', headers={'Authorization': 'Bearer ' + server.token, 'Last-Event-ID': '204'})
            resp2 = conn2.getresponse()
            self.assertEqual(resp2.status, 200)
            replayed = None
            while replayed is None:
                line = resp2.fp.readline(4096).decode('utf-8')
                if line.startswith('data: '):
                    replayed = json.loads(line[6:])
            self.assertEqual(replayed['id'], 205)
            resp2.close()
            conn2.close()
            # 唤醒前两条短测连接使服务端立即归还并发名额。
            self.engine.emit_event('test', 'info', 'flush')
            deadline = system_updater.time.monotonic() + 2.0
            while self.engine._sse_subscribers > 0 and system_updater.time.monotonic() < deadline:
                system_updater.time.sleep(0.02)

            # 超过 MAX_SSE_SUBSCRIBERS 返回 429。
            for _ in range(system_updater.MAX_SSE_SUBSCRIBERS):
                c = UnixUpdateConnection(path, timeout=5)
                c.request('GET', '/events?after=206', headers={'Authorization': 'Bearer ' + server.token})
                r = c.getresponse()
                self.assertEqual(r.status, 200)
                r.fp.readline(4096)
                connections.append((r, c))
            extra = UnixUpdateConnection(path, timeout=5)
            extra.request('GET', '/events?after=206', headers={'Authorization': 'Bearer ' + server.token})
            extra_resp = extra.getresponse()
            self.assertEqual(extra_resp.status, 429)
            extra_resp.close()
            extra.close()
        finally:
            for r, c in connections:
                r.close()
                c.close()
            # 唤醒处于等待中的 SSE 订阅线程立即感知对端关闭并归还名额。
            self.engine.emit_event('test', 'info', 'close')
            server.shutdown()
            server.server_close()
            worker.join(2)

    def test_install_system_updater_bundles_cli_preload_and_imports_isolated(self) -> None:
        """P0-2：SOURCE_FILES 必须完整包含 cli_preload 与 tui_direct_version，独立安装目录可纯净隔离导入。@return 无。"""
        import install_system_updater
        import subprocess
        import sys
        from tempfile import TemporaryDirectory
        from source_layout import source_path

        self.assertIn('orchestrator/cli_preload.py', install_system_updater.SOURCE_FILES)
        self.assertIn('orchestrator/tui_direct_version.py', install_system_updater.SOURCE_FILES)
        with TemporaryDirectory() as isolated:
            source_root = Path(isolated) / 'source'
            for relative in install_system_updater.SOURCE_FILES:
                target = source_root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(source_path(install_system_updater.REPO, relative).read_text(encoding='utf-8'),
                    encoding='utf-8')
            deploy_dir = str(source_root / 'deploy/v3')
            orch_dir = str(source_root / 'orchestrator')
            probe = (
                f'import sys; sys.path[:0] = [{deploy_dir!r}, {orch_dir!r}]; '
                'import cli_preload, tui_direct_version, system_update_host, system_updater; '
                'assert callable(cli_preload.build_direct_versions_probe_script)'
            )
            proc = subprocess.run([sys.executable, '-I', '-c', probe], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_full_stop_aborts_before_block_when_any_managed_node_not_prepared(self) -> None:
        """P1-2：兼容全停升级透传 include_disabled=True，任一受管节点非 prepared（含镜像失败/不可达）均在 block() 前中止零停服。@return 无。"""
        for node_case in (
            {'node_id': 2, 'name': 'us-node', 'phase': 'failed',
             'preparation': {'state': 'failed', 'phase': 'failed', 'reason': '节点目标镜像准备未完成'}},
            {'node_id': 3, 'name': 'jp-node', 'phase': 'waiting',
             'preparation': {'state': 'preparing', 'phase': 'waiting', 'reason': 'SSH 连接超时'}},
        ):
            self.backend.calls.clear()
            captured_kwargs: dict = {}

            def fake_prefetch(operation, selected, save, cancelled, *, emit=None, include_disabled=False):
                captured_kwargs['include_disabled'] = include_disabled
                operation['cluster_nodes'] = {
                    'nodes': [
                        {'node_id': 1, 'name': 'empty-node', 'phase': 'waiting',
                         'preparation': {'state': 'preparing', 'phase': 'waiting', 'reason': '节点尚未安装原组件'}},
                        node_case,
                    ]
                }
                save()

            with patch.object(self.backend, 'prefetch_nodes', side_effect=fake_prefetch, create=True):
                self.engine.submit('install', self.request())
                state = self.join()
            self.assertTrue(captured_kwargs.get('include_disabled'))
            self.assertNotIn('block', self.backend.calls, f'节点状态 {node_case["phase"]} 不得进入停机 block()')
            self.assertEqual(state['operation']['phase'], 'failed')
            self.assertIn('已中止停机切换', state['operation']['error'])

    def test_host_prefetch_nodes_detects_missing_paused_managed_node_on_full_stop(self) -> None:
        """P1-2：兼容全停若使用历史候选镜像漏报已暂停受管节点，宿主按只读中央库补齐失败项阻断停机。@return 无。"""
        import sqlite3
        import system_update_host
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as td:
            root = Path(td)
            data = root / 'data'
            bench = data / 'bench'
            bench.mkdir(parents=True)
            state_root = root / 'state'
            (state_root / 'operations/op-legacy').mkdir(parents=True)
            db = sqlite3.connect(bench / 'db.sqlite')
            db.execute('CREATE TABLE cluster_nodes(id INTEGER PRIMARY KEY, name TEXT, kind TEXT, enabled INTEGER, deleted_at REAL, preparation_json TEXT)')
            db.execute("INSERT INTO cluster_nodes VALUES(1, 'en-node', 'ssh', 1, NULL, '{\"release\":\"v1\"}')")
            db.execute("INSERT INTO cluster_nodes VALUES(2, 'paused-node', 'ssh', 0, NULL, '{\"release\":\"v1\"}')")
            db.commit()
            db.close()

            host = system_update_host.HostDeployment.__new__(system_update_host.HostDeployment)
            host.data = data
            host.root = state_root
            host.policy = {'deployment': 'dep'}
            fake_image = {'Id': 'sha256:' + 'a' * 64, 'Config': {'Labels': {'vibebench.node-image-prefetch': '1'}}}
            host.verify_images = lambda sel: {'control': fake_image}
            operation = {'operation_id': 'op-legacy', 'epoch': 'ep-1', 'target_release': 'v2'}
            selected = {'selection': {'control': {'release': 'v2', 'reference': 'c:v2'}, 'account': {'release': 'v2', 'reference': 'a:v2'}}}
            # 模拟历史候选镜像忽略 include_disabled，只返回启用的 node 1。
            legacy_receipt = json.dumps({
                'operation_id': 'op-legacy', 'epoch': 'ep-1', 'target_release': 'v2',
                'nodes': [{'node_id': 1, 'name': 'en-node', 'phase': 'prepared', 'running': False, 'preparation': {'state': 'prepared'}}],
            }).encode()

            class FakeProc:
                returncode = 0
                stderr = None

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def communicate(self, input=None, timeout=None):
                    return legacy_receipt, b''

            with patch.object(system_update_host.subprocess, 'Popen', return_value=FakeProc()):
                host.prefetch_nodes(operation, selected, lambda: None, lambda: False, include_disabled=True)

            nodes_by_id = {item['node_id']: item for item in operation['cluster_nodes']['nodes']}
            self.assertEqual(set(nodes_by_id), {1, 2})
            self.assertEqual(nodes_by_id[1]['phase'], 'prepared')
            self.assertEqual(nodes_by_id[2]['phase'], 'failed')
            self.assertEqual(operation['cluster_nodes']['phase'], 'partial')
            self.assertIn('未覆盖', nodes_by_id[2]['preparation']['reason'])


if __name__ == '__main__':
    unittest.main()
