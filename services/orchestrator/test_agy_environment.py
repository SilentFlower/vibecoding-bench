"""使用真实SQLite验证AGY环境归属、预算、采集CAS与维护门禁。"""
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from account_runtime import AccountRuntime, derive_v3_fingerprint
from agy_auth import CANDIDATE_161_LABEL, CANDIDATE_161_SHA256, CANDIDATE_LABEL, CANDIDATE_SHA256, LEGACY_SOURCE_SHA256
from agy_environment import BackgroundPreparationDeferred, background_wake, capture, lookup, lookup_environment, maintenance, quiesce, register, register_ready, sender_config, stop_environment, summary, transport
from agy_kernel import activate, catalog, configured_paths, module_root, selection, stage, work_root
from agy_tool_continuation import configured_binding, read_policy, save_policy
from cluster_service import ClusterService
from cluster_store import ClusterStore
from database_migrations import apply_migrations, migration_plan
from runtime_files import atomic_json
from system_updates import runtime_snapshot


class AgyEnvironmentTests(unittest.TestCase):
    """验证API环境复用现有持久生命周期而独立绑定网关身份。"""

    def setUp(self):
        """建立合成临时库与原运行时。@return 无。"""
        self.temporary=tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root=Path(self.temporary.name)
        def database():
            connection=sqlite3.connect(self.root/'db.sqlite')
            connection.row_factory=sqlite3.Row
            return connection
        self.database=database
        connection=database()
        try:
            apply_migrations(connection)
            connection.execute("INSERT INTO accounts(name,profile_path) VALUES('agy_17','synthetic')")
            connection.commit()
        finally:
            connection.close()
        self.environment=patch.dict(os.environ,{'V3_DEPLOYMENT_ID':'synthetic','V3_ACCOUNT_IMAGE':'synthetic',
            'V3_NETWORK':'synthetic','V3_ACCOUNT_MEMORY':'4g','V3_ACCOUNT_SWAP':'0'})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.runtime=AccountRuntime(Mock(),self.root,self.root,database,derive_v3_fingerprint,Mock())
        self.addCleanup(self.runtime.heartbeat_pool.shutdown)

    def test_platform_mapping_survives_repeat_without_engineering_account(self):
        """同号工程账号和AGY账号保持独立归属，读取零初始化。@return 无。"""
        self.assertIsNone(lookup(self.runtime,17))
        row=register(self.runtime,17)
        self.assertIsNone(row['account_id'])
        self.assertEqual(row['name'],'agy:17')
        self.assertEqual(register(self.runtime,17)['environment_id'],row['environment_id'])
        self.assertEqual(lookup_environment(self.runtime,row['environment_id'])['gateway_account_id'],17)
        connection=self.database()
        try:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM accounts').fetchone()[0],1)
            self.assertEqual(migration_plan(connection)['current_version'],6)
        finally:
            connection.close()

    def test_tool_continuation_is_frozen_per_environment_and_checked_on_save(self):
        """核对默认值、旧版本写入拒绝、历史能力以及已派发的绑定。@return 无。"""
        first=register(self.runtime,17)['environment_id']
        second=register(self.runtime,18)['environment_id']
        binding={'environment_id':first,'agy_tool_continuation_protocol':1}
        original=configured_binding(self.root,binding)
        self.assertEqual(read_policy(self.root,first),{'mode':'claim','revision':0})
        with self.assertRaisesRegex(ValueError,'暂不支持'):
            save_policy(self.root,first,0,'history',supported=False)
        saved=save_policy(self.root,first,0,'history',supported=True)
        self.assertEqual(saved,{'mode':'history','revision':1})
        self.assertNotIn('agy_tool_continuation_mode',original)
        self.assertEqual(configured_binding(self.root,binding)['agy_tool_continuation_mode'],'history')
        self.assertEqual(read_policy(self.root,second),{'mode':'claim','revision':0})
        with self.assertRaisesRegex(ValueError,'已变化'):
            save_policy(self.root,first,0,'claim_with_history',supported=True)
        self.assertEqual(save_policy(self.root,first,1,'claim_with_history',supported=True)['revision'],2)
        self.assertEqual(configured_binding(self.root,binding)['agy_tool_continuation_mode'],'claim_with_history')
        selected_tui = {'environment_id': first, 'agy_request_backend': 'agy_tui'}
        self.assertEqual(configured_binding(self.root, selected_tui), selected_tui)
        self.assertEqual(read_policy(self.root, first)['mode'], 'claim_with_history')

    def test_stopped_environment_shows_configured_local_node(self):
        """停止的环境也显示本机归属，实际进程状态沿原取值。@return 无。"""
        row = register(self.runtime, 17)
        with patch.object(self.runtime, '_stop_environment'):
            stop_environment(self.runtime, row, remove=False)
        connection = self.database()
        try:
            connection.execute("UPDATE cluster_nodes SET name=? WHERE node_key='local'", ('合成中央节点',))
            node_id = connection.execute("SELECT id FROM cluster_nodes WHERE node_key='local'").fetchone()['id']
            connection.commit()
        finally:
            connection.close()
        with patch.object(self.runtime, 'role_status', return_value={'sender': 'stopped'}):
            result = summary(self.runtime, row)
        self.assertEqual(result['node'], {'node_id': node_id, 'node_key': 'local',
            'node_name': '合成中央节点', 'kind': 'local', 'enabled': True})
        self.assertEqual(result['agy_runtime']['state'], 'sleeping')

    def test_managed_stop_keeps_tui_replay_guards_and_removes_derived_copies(self):
        """受管停机保留旧SID的防重记录，并清理原厂工作目录。@return 无。"""
        row = register(self.runtime, 17)
        native = self.runtime._root(row) / 'runtime/native'
        (native / 'agy/worker').mkdir(parents=True)
        scope = native / 'agy-tui-sessions' / ('a' * 64) / ('b' * 64)
        (scope / 'home').mkdir(parents=True)
        (scope / 'home/token').write_text('合成旧凭据')
        (scope / 'workspaces/fixture').mkdir(parents=True)
        (scope / 'session.json').write_text('{"phase":"active"}')
        for name in ('cancelled', 'unresolved'):
            (scope / name).mkdir()
            (scope / name / 'receipt.json').write_text('{}')
        with patch.object(self.runtime, '_stop_environment'):
            stop_environment(self.runtime, row, remove=False)
        self.assertFalse((native / 'agy').exists())
        self.assertEqual((scope / 'session.json').read_text(), '{"phase":"active"}')
        self.assertEqual(sorted(path.name for path in scope.iterdir()), ['cancelled', 'session.json', 'unresolved'])

    def test_ready_gateway_accounts_share_default_binding_and_stop_retires_initial_preparation(self):
        """并发默认登记及业务登记复用唯一环境，显式停止收口首启资格。@return 无。"""
        config = {'account_id': 17, 'platform': 'antigravity', 'auth_type': 'oauth', 'status': 'active',
            'api_accepting': True, 'work_enabled': True, 'credential_state': {'phase': 'ready'}}
        self.runtime.gateway._request.return_value = {**config, 'credential_state': {'phase': 'reauth'}}
        with self.assertRaisesRegex(ValueError, '凭据尚未就绪'):
            register_ready(self.runtime, 17)
        self.assertIsNone(lookup(self.runtime, 17))
        self.runtime.gateway._request.return_value = config
        start = threading.Barrier(2)
        rows = []

        def create(register_account):
            start.wait(2)
            rows.append(register_account(self.runtime, 17))

        threads = [threading.Thread(target=create, args=(entry,)) for entry in (register_ready, register)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(2)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['environment_id'], rows[1]['environment_id'])
        row = rows[0]
        self.assertTrue(background_wake(row, config))
        self.assertEqual(summary(self.runtime, row)['agy_runtime']['state'], 'unprepared')
        with self.assertRaisesRegex(BackgroundPreparationDeferred, 'account_disabled'):
            background_wake(row, {**config, 'work_enabled': False})
        with patch.object(self.runtime, '_stop_environment'):
            stop_environment(self.runtime, row, remove=True, retire_initial=False)
            self.assertTrue(background_wake(row, config))
            stop_environment(self.runtime, row, remove=False)
        with self.assertRaisesRegex(BackgroundPreparationDeferred, 'environment_stopped'):
            background_wake(register_ready(self.runtime, 17), config)

    def test_finite_resources_stay_inside_original_total(self):
        """AGY物理进程上限沿账号并发，有限RAM不足在创建前拒绝。@return 无。"""
        labels={'vibebench.agy-runtime-protocol':'1', CANDIDATE_161_LABEL:'agy_tui'}
        self.assertEqual(sender_config({'concurrency':1},{'mem':'4g'},labels)['max_workers'],1)
        self.assertEqual(sender_config({'concurrency':2},{'mem':'unlimited'},labels)['memory_mib'],0)
        with self.assertRaisesRegex(ValueError, '1.6.1'):
            sender_config({'concurrency':1},{'mem':'4g'},
                          {'vibebench.agy-runtime-protocol':'1', CANDIDATE_LABEL:'agy_tui'})
        with self.assertRaisesRegex(ValueError, '1.6.1'):
            sender_config({'concurrency':1},{'mem':'4g'},
                          {'vibebench.agy-runtime-protocol':'1', 'vibebench.agy-runtime-source-sha256':LEGACY_SOURCE_SHA256})
        with self.assertRaises(ValueError):
            sender_config({'concurrency':2},{'mem':'1g'},labels)
        with self.assertRaises(ValueError):
            sender_config({'concurrency':1},{'mem':'4g'},{})

    def test_capture_cas_binds_original_environment_generation(self):
        """采集配置仅作用于后续请求，过时代次和版本在写入前拒绝。@return 无。"""
        row=register(self.runtime,17)
        folder=self.runtime._root(row)/'runtime/sender'
        folder.mkdir(parents=True)
        atomic_json(folder/'sender.json',{'native_capture_dir':'/flows/api/agy-prepared'})
        before=capture(self.runtime,row)
        after=capture(self.runtime,row,{'enabled':False,'expected_generation':row['generation'],'expected_revision':before['revision']})
        self.assertFalse(after['enabled'])
        self.assertTrue(after['applied'])
        with self.assertRaises(ValueError):
            capture(self.runtime,row,{'enabled':False,'expected_generation':row['generation'],'expected_revision':before['revision']})

    def test_busy_native_tool_turn_blocks_environment_stop(self):
        """实际工具轮计数参与既有维护门禁，许可最终释放。@return 无。"""
        row=register(self.runtime,17)
        self.runtime.gateway._request.side_effect=lambda method,path,body:{'lease':{'owner':body['owner'],'generation':'synthetic'},'active':0}
        self.runtime._running_sender_active=Mock(return_value=1)
        self.runtime._stop_environment=Mock()
        with self.assertRaises(ValueError):
            maintenance(self.runtime,row,'stop')
        self.runtime._stop_environment.assert_not_called()
        self.assertEqual(self.runtime.gateway._request.call_args.args[2]['operation'],'release')

    def test_existing_binding_reuses_current_environment_and_read_does_not_wake(self):
        """重复API请求复用已运行环境，只读查询保持当前代次。@return 无。"""
        row=register(self.runtime,17)
        self.runtime._update(row,state='ready',generation=1,container_id='cli',network_container_id='network',sender_container_id='sender')
        config={'account_id':17,'platform':'antigravity','auth_type':'oauth','status':'active','concurrency':1,
            'proxy_url':'http://127.0.0.1:8888','credential_state':{'phase':'ready'}}
        labels={'vibebench.product':'v3','vibebench.role':'account','vibebench.release':'synthetic-release','vibebench.isolation-version':'2',
            'vibebench.agy-runtime-protocol':'1', CANDIDATE_161_LABEL:'agy_tui'}
        self.runtime.gateway._request.return_value=config
        self.runtime.client.images.get.return_value=SimpleNamespace(attrs={'Id':'synthetic-image','Config':{'Labels':labels}})
        binding={'account_id':17,'environment_id':row['environment_id'],'generation':1,'release_id':'synthetic-release',
            'endpoint':'http://synthetic:8091','secret':'synthetic-secret-at-least-32-bytes'}
        folder=self.runtime._root(row)/'runtime/sender';folder.mkdir(parents=True)
        identifier = 'a' * 64
        metadata = {'backend': 'agy_tui', 'protocol_version': 2, 'source_version': '1.6.1',
            'source_sha256': CANDIDATE_161_SHA256, 'files': {}}
        options = configured_paths(sender_config(config, json.loads(row['fingerprint_json']), labels), identifier, metadata, labels)
        atomic_json(folder/'sender.json',{'binding':binding,'agy':options,'proxy_source':config['proxy_url']})
        self.runtime._make_room=Mock();self.runtime._wait_network=Mock();self.runtime._sender_active=Mock(return_value=0)
        container = SimpleNamespace(status='running', attrs={'Image': 'synthetic-image'}, reload=lambda:None)
        expected = {**binding, 'agy_request_backend': 'agy_tui'}
        with patch('agy_environment.configured_release',return_value='synthetic-release'),patch('agy_environment.role_release',return_value='synthetic-release'), \
                patch('agy_environment.role_container',return_value=container), \
                patch('agy_environment.request_kernel', return_value=(identifier, metadata)):
            self.assertEqual(transport(self.runtime,17),expected)
            self.assertEqual(transport(self.runtime,17),expected)
            self.assertEqual(transport(self.runtime,17,wake=False),expected)
        self.runtime._make_room.assert_not_called()

    def test_kernel_stage_activation_and_retirement_are_bound_to_one_environment(self):
        """验证环境隔离、活动工具、启动失败及退役选择均保护原状态。@return 无。"""
        first = register(self.runtime, 17)
        second = register(self.runtime, 18)
        self.runtime._update(first, generation=3)
        folders = {}
        for row in (first, second):
            folder = self.runtime._root(row) / 'runtime/sender'
            folder.mkdir(parents=True)
            folders[row['environment_id']] = folder
            atomic_json(folder / 'sender.json', {'binding': {
                'account_id': row['gateway_account_id'], 'environment_id': row['environment_id'],
                'generation': row['generation'], 'release_id': 'original'},
                'agy': {'module_root': module_root(None), 'work_root': work_root(None)}})
        source = self.root / 'candidate-v1'
        resources = source / 'resources'
        resources.mkdir(parents=True)
        for name in ('__init__.py', 'kernel.py', 'supervisor.py', 'storage.py'):
            (source / name).write_text('# 合成候选\n')
        hashes = {}
        for name in ('observer-c', 'relocation_reclaim.so'):
            (resources / name).write_bytes(b'synthetic')
            hashes['resources/' + name] = hashlib.sha256(b'synthetic').hexdigest()
        folder = folders[first['environment_id']]
        for retired_sha in (LEGACY_SOURCE_SHA256, CANDIDATE_SHA256):
            atomic_json(resources / 'admission.json', {'source_sha256': retired_sha, 'resource_hashes': hashes})
            with self.assertRaisesRegex(ValueError, '已退役'):
                stage(source, folder)
        self.assertFalse((folder / 'agy-kernels').exists())
        v2_source = self.root / 'candidate-v2'
        v2_source.mkdir(parents=True)
        for name in ('__init__.py', 'adapter.py', 'interactive.py', 'storage.py', 'tui_catalog.py', 'tui_supervisor.py'):
            (v2_source / name).write_text('# 合成 V2 候选\n')
        # 1.5.20 V2 候选同样被 stage 拦截退役；仅 1.6.1 V2 允许登记与激活。
        atomic_json(v2_source / 'adapter.json', {'backend': 'agy_tui'})
        with self.assertRaisesRegex(ValueError, '已退役'):
            stage(v2_source, folder)
        atomic_json(v2_source / 'adapter.json', {'backend': 'agy_tui', 'source_version': '1.6.1'})
        self.runtime.client.images.get.return_value.attrs = {'Config': {'Labels': {CANDIDATE_161_LABEL: 'agy_tui'}}}
        candidate = stage(v2_source, folder)
        self.assertEqual(stage(v2_source, folder), candidate)
        self.assertEqual(catalog(self.runtime, first)['candidates'], [candidate])
        self.assertEqual(catalog(self.runtime, second)['candidates'], [])
        self.assertIsNone(selection(self.runtime, first))
        change = {'expected_generation': 3, 'expected_kernel': None, 'kernel': candidate}
        with self.assertRaisesRegex(ValueError, '代次'):
            activate(self.runtime, first, {**change, 'expected_generation': 2}, None)
        with self.assertRaisesRegex(ValueError, '不存在'):
            activate(self.runtime, second, {**change, 'expected_generation': second['generation']}, None)
        self.runtime.gateway._request.assert_not_called()

        def lease(method, path, body):
            self.assertEqual((method, path), ('POST', '/admin/runtime/accounts/17/lease'))
            return {'lease': {'owner': body['owner'], 'generation': 'lease-3',
                'phase': 'claimed' if body['operation'] == 'claim' else 'preparing'}, 'active': 0, 'waiting': 0}

        self.runtime.gateway._request.side_effect = lease
        self.runtime._running_sender_active = Mock(return_value=1)
        self.runtime._write_sender_config = Mock(side_effect=lambda row, config: atomic_json(
            folders[row['environment_id']] / 'sender.json', config))
        sender = Mock()
        with self.assertRaisesRegex(ValueError, '工具'):
            activate(self.runtime, first, change, sender)
        sender.exec_run.assert_not_called()
        self.assertEqual(self.runtime.gateway._request.call_args.args[2]['operation'], 'release')
        self.runtime._running_sender_active.return_value = 0
        sender.exec_run.return_value.exit_code = 1
        with self.assertRaisesRegex(ValueError, '启动检查'):
            activate(self.runtime, first, change, sender)
        self.runtime._write_sender_config.assert_not_called()
        self.assertEqual(self.runtime.gateway._request.call_args.args[2]['operation'], 'release')

        sender.exec_run.return_value.exit_code = 0
        self.assertEqual(activate(self.runtime, first, change, sender)['kernel'], candidate)
        self.assertEqual(sender.exec_run.call_args.kwargs['user'], '1001:1001')
        self.assertEqual(self.runtime.read_sender_configuration(first)['agy']['work_root'], work_root(candidate))
        self.assertEqual(selection(self.runtime, first), candidate)
        self.assertIsNone(selection(self.runtime, second))
        with self.assertRaisesRegex(ValueError, '内核已变化'):
            activate(self.runtime, first, change, sender)
        with self.assertRaisesRegex(ValueError, '已退役'):
            activate(self.runtime, first, {**change, 'expected_kernel': candidate, 'kernel': None}, sender)
        self.assertEqual(self.runtime.read_sender_configuration(first)['agy']['work_root'], work_root(candidate))

        target = folder / 'agy-kernels' / candidate / 'agy_runtime/tui_supervisor.py'
        target.chmod(0o644)
        target.write_text('# 已变更\n')
        with self.assertRaisesRegex(ValueError, '校验失败'):
            activate(self.runtime, first, {**change, 'expected_kernel': candidate}, sender)
        self.assertEqual(selection(self.runtime, first), candidate)

    def test_configuration_quiesce_checks_native_activity_before_stopping(self):
        """配置事务沿原网关门禁，并用物理活动补充重启后计数。@return 无。"""
        row=register(self.runtime,17)
        proof={'owner':'gateway-config:synthetic','generation':'lease-generation'}
        self.runtime.gateway._request.return_value={'lease':{**proof,'exclusive':True},'active':0}
        self.runtime._running_sender_active=Mock(return_value=1)
        self.runtime._stop_environment=Mock()
        with self.assertRaises(ValueError):quiesce(self.runtime,row,proof)
        self.runtime._stop_environment.assert_not_called()

    def test_late_maintenance_generation_is_rejected_before_docker(self):
        """页面的旧代维护动作在真实生命周期锁内拒绝。@return 无。"""
        row=register(self.runtime,17)
        self.runtime._stop_environment=Mock()
        with self.assertRaisesRegex(ValueError,'代次'):
            self.runtime.maintenance(row['environment_id'],'stop',row['generation']+1)
        self.runtime._stop_environment.assert_not_called()

    def test_cluster_update_snapshot_keeps_agy_local_and_waits_for_activity(self):
        """集群归属判定保留AGY本机路径，更新排空核对实际许可及凭据。@return 无。"""
        row=register(self.runtime,17)
        cluster=ClusterService(ClusterStore(self.database,threading.RLock()),self.root,self.runtime.client,self.root/'transport')
        self.addCleanup(cluster.close)
        self.runtime.locality=cluster.owns_local
        self.runtime.cluster_service=cluster
        self.assertTrue(cluster.owns_local(row))
        lease={'active':0,'waiting':0,'lease':None}
        configuration={'credential_state':{'phase':'ready'}}
        self.runtime.gateway._request.side_effect=lambda method,path:lease if path.endswith('/lease') else configuration
        gate=SimpleNamespace(state=lambda:{'phase':'blocked','active':0})
        with patch('system_updates.UPDATE_GATE',gate):
            snapshot=runtime_snapshot(self.runtime)
            self.assertTrue(snapshot['ready'],snapshot['blockers'])
            self.assertEqual(snapshot['environments'][0]['platform'],'antigravity')
            self.assertEqual(snapshot['environments'][0]['gateway_account_id'],17)
            for busy in [{'active':1},{'waiting':1},{'lease':{'owner':'synthetic'}}]:
                with self.subTest(busy=busy),patch.dict(lease,busy):
                    snapshot=runtime_snapshot(self.runtime)
                    self.assertFalse(snapshot['ready'])
                    self.assertIn('AGY账号许可或凭据操作尚未收口',snapshot['blockers'][0])
            configuration['credential_state']['phase']='reconcile'
            self.assertFalse(runtime_snapshot(self.runtime)['ready'])

    def test_initial_kernel_preset_applied_on_register_ready_and_transport_retry_without_overwriting_selection(self):
        """验证 initial_kernel_preset='1.6.1-v2' 在 register_ready、直接 register+transport 及失败重试时均于 selection 前落盘，且不覆盖后续改选。@return 无。"""
        from agy_kernel_release import PRESET_KERNELS

        k161 = PRESET_KERNELS['1.6.1-v2']
        custom_kernel = 'c' * 64
        cfg_161 = {
            'account_id': 71, 'platform': 'antigravity', 'auth_type': 'oauth',
            'status': 'active', 'proxy_url': 'socks5://synthetic.test:1080',
            'concurrency': 2, 'credential_state': {'phase': 'ready'},
            'initial_kernel_preset': '1.6.1-v2',
        }
        self.runtime.gateway._request.return_value = cfg_161

        def fake_prepare(runtime, row, preset):
            (runtime._root(row) / 'runtime').mkdir(mode=0o700, parents=True, exist_ok=True)

        # 1. register_ready 在 environment_lock 内按 initial_kernel_preset='1.6.1-v2' 落盘 agy-kernel-startup.json。
        with patch('agy_kernel.prepare_preset', side_effect=fake_prepare) as prep, \
                patch('agy_environment.configured_release', return_value='rel-161'):
            row = register_ready(self.runtime, 71)
        prep.assert_called_once()
        self.assertEqual(selection(self.runtime, row), k161)

        # 2. 若已存在显式启动选择，再次调用 _apply_initial_preset 绝不反向覆写。
        from agy_environment import _apply_initial_preset
        from agy_kernel import module_root
        from runtime_files import atomic_json
        atomic_json(self.runtime._root(row) / 'runtime/agy-kernel-startup.json', {
            'account_id': 71, 'generation': 0, 'release': 'rel-161', 'module_root': module_root(custom_kernel),
        })
        with patch('agy_kernel.prepare_preset', side_effect=AssertionError('must not overwrite existing selection')):
            _apply_initial_preset(self.runtime, row, cfg_161)
        self.assertEqual(selection(self.runtime, row), custom_kernel)

        # 3. 直接 register（模拟 agy_placement.py）或上次 register_ready 失败未写启动文件时，transport 在 selection 前补齐预设。
        cfg_72 = {**cfg_161, 'account_id': 72}
        self.runtime.gateway._request.return_value = cfg_72
        with patch('agy_kernel.prepare_preset', side_effect=RuntimeError('transient docker error')):
            with self.assertRaisesRegex(RuntimeError, 'transient docker error'):
                register_ready(self.runtime, 72)
        row72 = lookup(self.runtime, 72)
        self.assertIsNotNone(row72)
        self.assertIsNone(selection(self.runtime, row72))

        observed_selection = {}

        def fake_request_kernel(runtime, current_row, image, saved_kernel, *, verify=False):
            observed_selection['saved'] = saved_kernel
            raise RuntimeError('stop-after-selection-check')

        fake_image = SimpleNamespace(attrs={'Id': 'sha256:img', 'Config': {'Labels': {
            'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': 'rel-161',
            'vibebench.isolation-version': '2', 'vibebench.agy-runtime-protocol': '1',
            CANDIDATE_161_LABEL: 'agy_tui',
        }}})
        self.runtime.client.images.get.return_value = fake_image
        with patch('agy_kernel.prepare_preset', side_effect=fake_prepare) as prep2, \
                patch('agy_environment.configured_release', return_value='rel-161'), \
                patch('agy_environment.request_kernel', side_effect=fake_request_kernel):
            with self.assertRaisesRegex(RuntimeError, 'stop-after-selection-check'):
                transport(self.runtime, 72, wake=True)
        prep2.assert_called_once()
        self.assertEqual(observed_selection['saved'], k161)
        self.assertEqual(selection(self.runtime, row72), k161)

    def test_rolling_upgrade_keeps_transitional_1520_running_container_serving(self):
        """P1-2：中央切至阶段 1 后，滚动升级授权（compatible_account_origin）下的旧 1.5.20 V2 运行容器继续不断流返回绑定；无过渡授权时强制收敛至 1.6.1。@return 无。"""
        row = register(self.runtime, 81)
        self.runtime._update(row, state='ready', generation=2, container_id='cli',
                             network_container_id='network', sender_container_id='sender')
        config = {'account_id': 81, 'platform': 'antigravity', 'auth_type': 'oauth', 'status': 'active',
                  'concurrency': 1, 'proxy_url': 'http://127.0.0.1:8888', 'credential_state': {'phase': 'ready'}}
        old_labels = {'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': 'old-release',
                      'vibebench.isolation-version': '2', 'vibebench.agy-runtime-protocol': '1',
                      CANDIDATE_LABEL: 'agy_tui'}
        old_image = SimpleNamespace(attrs={'Id': 'sha256:old-1520-img', 'Config': {'Labels': old_labels}})
        self.runtime.gateway._request.return_value = config
        self.runtime.client.images.get.return_value = old_image

        # 在盘面构造真实合法的历史 1.5.20-v2 登记目录与 sender.json（无 1.6.1 标签的旧镜像运行中）。
        sender_dir = self.runtime._root(row) / 'runtime/sender'
        kmeta = {'backend': 'agy_tui', 'protocol_version': 2, 'source_version': '1.5.20',
                 'source_sha256': CANDIDATE_SHA256, 'files': {}}
        kid = hashlib.sha256(json.dumps(kmeta, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        kdir = sender_dir / 'agy-kernels' / kid
        kdir.mkdir(parents=True)
        atomic_json(kdir / 'kernel.json', kmeta, 0o444)
        binding = {'account_id': 81, 'environment_id': row['environment_id'], 'generation': 2,
                   'release_id': 'old-release', 'endpoint': 'http://synthetic:8091',
                   'secret': 'synthetic-secret-at-least-32-bytes'}
        options = configured_paths(
            sender_config(config, json.loads(row['fingerprint_json']), old_labels, allow_transitional_1520=True),
            kid, kmeta, old_labels, allow_transitional_1520=True,
        )
        atomic_json(sender_dir / 'sender.json', {'binding': binding, 'agy': options, 'proxy_source': config['proxy_url']})
        self.runtime._wait_network = Mock()
        self.runtime._sender_active = Mock(return_value=0)
        running_container = SimpleNamespace(status='running', attrs={'Image': 'sha256:old-1520-img'}, reload=lambda: None)

        origin = {'release': 'old-release', 'image_id': 'sha256:old-1520-img'}
        with patch('agy_environment.compatible_account_origin', return_value=origin), \
                patch('agy_environment.role_release', return_value='old-release'), \
                patch('agy_environment.role_container', return_value=running_container):
            result = transport(self.runtime, 81, wake=True)
        self.assertEqual(result['endpoint'], binding['endpoint'])
        self.assertEqual(result['agy_request_backend'], 'agy_tui')

        # 撤掉滚动过渡授权后，旧镜像 1.5.20 不再放行，直接按缺 1.6.1 能力拒绝。
        with patch('agy_environment.compatible_account_origin', return_value=None), \
                patch('agy_environment.configured_release', return_value='old-release'):
            with self.assertRaisesRegex(ValueError, '1.6.1'):
                transport(self.runtime, 81, wake=True)

    def test_cross_binary_upgrade_physically_drops_1520_db_while_161_preserves_it(self):
        """P2-2：受管升级交接（clear_work_copies upgrade=True）中 1.5.20 检查点不留旧 upgrade.db，1.6.1 检查点完整保留。@return 无。"""
        import uuid
        from agy_environment import clear_work_copies

        row = register(self.runtime, 82)
        self.runtime._update(row, generation=3)
        row = lookup(self.runtime, 82)
        sessions = self.runtime._root(row) / 'runtime/native/agy-tui-sessions'

        def make_scope(rev_char: str, scope_char: str, source_sha: str | None) -> Path:
            rev = rev_char * 64
            scope = sessions / rev / (scope_char * 64)
            sid = str(uuid.uuid4())
            conv = scope / 'home/.gemini/antigravity-cli/conversations'
            conv.mkdir(parents=True)
            (conv / f'{sid}.db').write_bytes(b'sqlite-db-bytes')
            point = {'generation': 3, 'revision': rev, 'session': sid, 'workspace': None}
            if source_sha is not None:
                point['source_sha256'] = source_sha
            atomic_json(scope / 'session.json', {'phase': 'ready', 'restart': point})
            return scope

        scope_1520 = make_scope('1', 'a', CANDIDATE_SHA256)
        scope_legacy_no_sha = make_scope('2', 'b', None)
        scope_161 = make_scope('3', 'c', CANDIDATE_161_SHA256)

        clear_work_copies(self.runtime, row, upgrade=True)
        self.assertFalse((scope_1520 / 'upgrade.db').exists())
        self.assertFalse((scope_legacy_no_sha / 'upgrade.db').exists())
        self.assertTrue((scope_161 / 'upgrade.db').is_file())
        self.assertEqual((scope_161 / 'upgrade.db').read_bytes(), b'sqlite-db-bytes')



if __name__=='__main__':
    unittest.main()
