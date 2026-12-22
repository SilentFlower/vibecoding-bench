"""AGY 分配、归档边界和原发送器排空回归。"""
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from account_runtime import RuntimeCapacityUnavailable
from agy_auth import CANDIDATE_LABEL
from agy_environment import BackgroundPreparationDeferred, INITIAL_PREPARATION, lookup
from agy_node import AgyNode
from agy_placement import AgyPlacement
from cluster_archive import AgyArchiveIdentity, restore_environment_archive
from cluster_migration_files import MigrationFiles
from cluster_migrations import NodeMigrations
from cluster_store import ClusterStore
from cluster_transport import NodeTransport, NodeTransports
from database_migrations import apply_migrations
from system_updates import environment_sources, runtime_snapshot


class AgyMigrationTests(unittest.TestCase):
    """使用同号正式账号和 AGY 网关账号落实独立归属。"""

    def setUp(self) -> None:
        """建立隔离的共享账本。@return 无。"""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = ClusterStore(self.database, threading.Lock())
        self.ledger = NodeMigrations(self.store, agy=True)
        connection = self.database()
        try:
            apply_migrations(connection)
            with connection:
                connection.execute("INSERT INTO accounts(id,name,profile_path) VALUES(7,'cc-fixture','profiles/cc-fixture')")
                connection.execute("INSERT INTO account_environments(environment_id,name,account_id,fingerprint_json) "
                    "VALUES(?,'cc-fixture',7,'{}')", ('c' * 32,))
                connection.execute("INSERT INTO account_environments(environment_id,name,fingerprint_json,generation,isolation_version,state) "
                    "VALUES(?,'agy:7','{}',4,2,'ready')", ('a' * 32,))
                connection.execute("INSERT INTO platform_api_environments(gateway_account_id,environment_id,platform) "
                    "VALUES(7,?,'antigravity')", ('a' * 32,))
                connection.execute("INSERT INTO cluster_nodes(id,node_key,name,kind,config_json,created_at,preparation_json) "
                    "VALUES(2,?,'合成 SSH 节点','ssh','{}',0,?)", ('b' * 32, json.dumps({'state': 'prepared'})))
        finally:
            connection.close()

    def database(self):
        """读取本次隔离数据库。@return 调用方关闭的连接。"""
        connection = sqlite3.connect(self.root / 'bench.sqlite')
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA foreign_keys=ON')
        return connection

    def test_platform_and_generation_cas_keep_cc_assignment(self):
        """分配和环境更新都核对独立平台及冻结代次。@return 无。"""
        operation = 'e' * 32
        self.ledger.begin(operation, 7, 2, 1)
        with self.assertRaisesRegex(ValueError, '其他平台'):
            NodeMigrations(self.store).begin(operation, 7, 2, 1)
        with self.database() as connection:
            connection.execute("UPDATE account_environments SET generation=5 WHERE name='agy:7'")
        result = self.ledger.advance(operation, 'draining', {})
        self.assertEqual(result['record']['source_generation'], 5)
        for phase in ('source_fenced', 'exporting', 'importing', 'verified'):
            self.ledger.advance(operation, phase, {})
        actual = {**lookup(self.store, 7), 'generation': 6, 'state': 'ready',
            'container_id': 'cli', 'network_container_id': 'network', 'sender_container_id': 'sender'}
        with self.assertRaises(ValueError):
            self.ledger.commit(operation, {**actual, 'gateway_account_id': 8})
        committed = self.ledger.commit(operation, actual)
        self.assertEqual(committed['phase'], 'committed')
        self.assertEqual(self.store.agy_assignment(7)['phase'], 'maintenance')
        self.assertEqual(self.store.assignment(7)['node_id'], 1)
        self.ledger.isolate(operation, 'migration_step_unconfirmed')
        self.assertEqual(self.ledger.resume(operation)['phase'], 'committed')
        self.ledger.finish(operation, {'operation_id': operation, 'node_id': 2, 'account_id': 7,
            'environment_id': 'a' * 32, 'revision': 2, 'generation': 6, 'phase': 'activated'})
        self.assertEqual(self.store.agy_assignment(7)['phase'], 'ready')
        self.assertEqual(self.store.agy_assignment(7)['node_id'], 2)

    def test_drain_cancel_preserves_running_source(self):
        """取消尚未隔离的迁移保留原进程代次与运行状态。@return 无。"""
        operation = 'd' * 32
        self.ledger.begin(operation, 7, 2, 1)
        self.ledger.request_drain_cancel(operation)
        self.assertEqual(self.ledger.advance(operation, 'draining', {})['phase'], 'requested')
        self.assertEqual(self.ledger.finish_drain_cancel(operation)['phase'], 'cancelled')
        self.assertEqual(self.store.agy_assignment(7)['revision'], 1)
        row = lookup(self.store, 7)
        self.assertEqual((row['generation'], row['state']), (4, 'ready'))

    def test_original_node_binding_is_accepted_through_drain_only(self):
        """相同数字的 CC 流与 AGY 流分别计数，隔离前冻结原路径。@return 无。"""
        with self.database() as connection:
            for table in ('agy_node_assignments', 'account_node_assignments'):
                connection.execute(f'UPDATE {table} SET node_id=2 WHERE account_id=7')
        transports = NodeTransports(self.store)
        agy = NodeTransport(2, 'b' * 32, 7, 'a' * 32, 1, 4, self.root / 'agy.sock', 'd' * 64, agy=True)
        cc = NodeTransport(2, 'b' * 32, 7, 'c' * 32, 1, 0, self.root / 'cc.sock', 'e' * 64)
        transports.register(agy)
        transports.register(cc)
        operation = 'd' * 32
        self.ledger.begin(operation, 7, 1, 1)
        entry = transports.acquire(agy.node_key, agy.environment_id, 1, 'Bearer ' + agy.secret)
        self.assertEqual(transports.account_streams(7, agy=True), 1)
        self.assertEqual(transports.account_streams(7), 0)
        transports.end(entry)
        self.ledger.advance(operation, 'draining', {})
        with self.assertRaises(ValueError):
            transports.authorize(agy.node_key, agy.environment_id, 1, 'Bearer ' + agy.secret)
        self.assertIs(transports.authorize(cc.node_key, cc.environment_id, 1, 'Bearer ' + cc.secret), cc)

    def test_remote_quiesce_uses_exact_drained_gateway_configuration_lease(self):
        """配置许可覆盖零活动排空期，原代次和活动检查继续生效。@return 无。"""
        placement = AgyPlacement.__new__(AgyPlacement)
        lease = {'owner': 'gateway-config:' + 'e' * 32, 'generation': 'f' * 32, 'exclusive': True, 'phase': 'draining'}
        snapshot = {'lease': lease, 'active': 0}
        placement.runtime = SimpleNamespace(gateway=Mock())
        placement.runtime.gateway._request.return_value = snapshot
        proof = {key: lease[key] for key in ('owner', 'generation')}
        with placement._maintenance(7, proof):
            pass
        with self.assertRaisesRegex(ValueError, '配置许可已变化'), placement._maintenance(7, {**proof, 'generation': '1'}):
            self.fail('过期配置许可不应获准')
        snapshot['active'] = 1
        with self.assertRaisesRegex(ValueError, '配置许可已变化'), placement._maintenance(7, proof):
            self.fail('有原请求时不应静默')

    def test_background_prepare_uses_assigned_node_and_preserves_capacity_wait(self):
        """远程后台首启复用精确节点证明，容量满和节点暂停各自等待。@return 无。"""
        placement = AgyPlacement.__new__(AgyPlacement)
        placement.store = self.store
        lock = threading.RLock()
        placement.runtime = SimpleNamespace(database=self.database, environment_lock=lambda _: lock, release_id='synthetic')
        placement.configuration = Mock(return_value={'status': 'active', 'api_accepting': True, 'work_enabled': True,
            'credential_state': {'phase': 'ready'}})
        with self.database() as connection:
            connection.execute("UPDATE agy_node_assignments SET node_id=2 WHERE account_id=7")
            connection.execute("UPDATE cluster_nodes SET preparation_json=? WHERE id=2", (json.dumps(
                {'state': 'prepared', 'release': 'synthetic'}),))
            connection.execute("UPDATE account_environments SET generation=0,state='stopped',fingerprint_json=? "
                "WHERE name='agy:7'", (json.dumps({INITIAL_PREPARATION: True}),))
        placement.command = Mock(return_value={'protocol': 1, 'node_key': 'b' * 32, 'assignment_revision': 1,
            'environment': lookup(self.store, 7), 'binding': None, 'preparation_reason': 'waiting_capacity'})
        with self.assertRaises(RuntimeCapacityUnavailable):
            placement.transport(7, wake=False, background=True)
        node_id, operation, payload = placement.command.call_args.args
        self.assertEqual((node_id, operation, payload['generation'], payload['wake']), (2, 'agy-prepare', 0, True))
        self.assertTrue(json.loads(lookup(self.store, 7)['fingerprint_json'])[INITIAL_PREPARATION])
        with self.database() as connection:
            connection.execute("UPDATE cluster_nodes SET enabled=0 WHERE id=2")
        with self.assertRaisesRegex(BackgroundPreparationDeferred, 'node_paused'):
            placement.transport(7, wake=False, background=True)
        placement.command.assert_called_once()

    def test_local_deleted_account_retires_its_environment(self):
        """本机 AGY 实际收口后也归档，同号的工程环境仍可用。@return 无。"""
        with self.database() as connection:
            connection.execute("UPDATE account_environments SET state='stopped' WHERE name='agy:7'")
        placement = AgyPlacement.__new__(AgyPlacement)
        placement.store = self.store
        placement.runtime = SimpleNamespace(database=self.database, environment_lock=lambda _: threading.RLock(), gateway=Mock())
        placement.runtime.gateway.list_accounts.return_value = []
        missing = ValueError('原账号已删除')
        missing.__cause__ = HTTPError('http://fixture.invalid', 404, 'not found', None, None)
        placement.runtime.gateway._request.side_effect = missing
        placement._remove_deletion_roles = Mock()
        placement.reconcile_retired()
        self.assertEqual(self.store.agy_assignment(7)['phase'], 'retired')
        with self.database() as connection:
            env = connection.execute("SELECT state FROM account_environments WHERE name='cc-fixture'").fetchone()
            self.assertNotEqual(env['state'], 'retired')

    def test_remote_archive_requires_gateway_deletion_and_same_stopped_generation(self):
        """只有网关确认删除且最新投影已静默时，原分配才从节点工作中归档。@return 无。"""
        with self.database() as connection:
            connection.execute('UPDATE agy_node_assignments SET node_id=2 WHERE account_id=7')
            connection.execute("UPDATE account_environments SET state='stopped' WHERE name='agy:7'")
        placement = AgyPlacement.__new__(AgyPlacement)
        placement.store = self.store
        gateway = Mock()
        placement.runtime = SimpleNamespace(database=self.database, environment_lock=lambda _: threading.RLock(), gateway=gateway)
        placement._remove_deletion_roles = Mock()
        gateway.list_accounts.return_value = []
        gateway._request.return_value = {'account_id': 7, 'platform': 'antigravity', 'auth_type': 'oauth'}
        placement.reconcile_retired()
        self.assertEqual(self.store.agy_assignment(7)['phase'], 'ready')

        original, = self.store.agy_retirement_candidates()
        self.store.retire_agy_assignment({**original, 'generation': original['generation'] - 1})
        self.assertEqual(self.store.agy_assignment(7)['phase'], 'ready')

        failure = ValueError('原账号已删除')
        failure.__cause__ = HTTPError('http://fixture.invalid', 404, 'not found', None, None)
        gateway._request.side_effect = failure
        placement.reconcile_retired()
        archived = self.store.agy_assignment(7)
        self.assertEqual((archived['phase'], archived['revision'], archived['node_id']), ('retired', 1, 2))
        self.assertEqual(self.store.agy_assignments(), [])
        with self.database() as connection:
            self.store._require_removable(connection, 2)
        self.assertEqual(lookup(self.store, 7)['generation'], original['generation'])

    def test_platform_snapshot_allows_remote_agy_in_place_and_guards_migrations(self):
        """活跃远程 AGY 允许平台快切与节点原地同步，维护中归属、未结束迁移和异常退役仍阻断。@return 无。"""
        def unexpected_local_access(row):
            if row['environment_id'] == 'a' * 32:
                raise AssertionError('远程 AGY 环境不应打开本机资料')
            return True

        synchronization = Mock()
        synchronization.agy_environment_snapshot.return_value = {
            'environment_id': 'a' * 32, 'generation': 4, 'state': 'stopped', 'name': 'agy:7',
            'account_id': None, 'platform': 'antigravity', 'gateway_account_id': 7,
            'node_kind': 'ssh', 'node_id': 2, 'roles': {}, 'origin': None, 'blockers': []}
        cluster_service = SimpleNamespace(store=self.store, synchronization=synchronization)
        runtime = SimpleNamespace(database=self.database, locality=unexpected_local_access,
            cluster_service=cluster_service,
            environment_lock=lambda _: threading.RLock(), environment_jobs=lambda _: [],
            _execution_records=lambda _: [], _root=lambda _: self.root, gateway=Mock())
        with self.database() as connection:
            connection.execute('UPDATE agy_node_assignments SET node_id=2 WHERE account_id=7')
            connection.execute("UPDATE account_environments SET state='stopped' WHERE name='agy:7'")
        with patch('system_updates.UPDATE_GATE.state', return_value={'phase': 'blocked', 'active': 0}):
            for central, control in ((True, False), (True, True)):
                snapshot = runtime_snapshot(runtime, central, control)
                self.assertTrue(snapshot['ready'])
                self.assertEqual(snapshot['agy_update_blockers'], [])
                self.assertNotIn('a' * 32, [env['environment_id'] for env in snapshot['environments']])

            full = runtime_snapshot(runtime, False, False)
            self.assertTrue(full['ready'])
            self.assertEqual(full['agy_update_blockers'], [])
            synchronization.agy_environment_snapshot.assert_called_once()
            item = next(row for row in full['environments'] if row['environment_id'] == 'a' * 32)
            self.assertEqual((item['node_kind'], item['gateway_account_id']), ('ssh', 7))

            synchronization.agy_environment_snapshot.return_value = {
                'environment_id': 'a' * 32, 'generation': 4, 'state': 'ready', 'name': 'agy:7',
                'account_id': None, 'platform': 'antigravity', 'gateway_account_id': 7,
                'node_kind': 'ssh', 'node_id': 2,
                'roles': {'sender': {'id': 's', 'state': 'running', 'image_id': 'img'}},
                'origin': {'release': 'ci-56-1', 'verified': True}, 'blockers': []}
            runtime.locality = lambda row: row['environment_id'] != 'a' * 32
            sources = environment_sources(runtime, observe_remote=True)
            agy_source = next(entry for entry in sources if entry['environment_id'] == 'a' * 32)
            self.assertEqual((agy_source['verified'], agy_source['release'], agy_source['running']), (True, 'ci-56-1', True))

            runtime.locality = unexpected_local_access
            with self.database() as connection:
                connection.execute("UPDATE agy_node_assignments SET phase='maintenance' WHERE account_id=7")
            maint = runtime_snapshot(runtime, True, True)
            self.assertFalse(maint['ready'])
            self.assertIn('远程节点归属正在维护', maint['agy_update_blockers'][0])

            with self.database() as connection:
                connection.execute("UPDATE agy_node_assignments SET phase='ready' WHERE account_id=7")
            candidate, = self.store.agy_retirement_candidates()
            self.store.retire_agy_assignment(candidate)
            snapshot = runtime_snapshot(runtime, True, True)
            self.assertEqual(snapshot['agy_update_blockers'], [])
            self.assertEqual(next(row for row in snapshot['environments'] if row['environment_id'] == 'a' * 32)['blockers'], [])

            with self.database() as connection:
                connection.execute("UPDATE agy_node_assignments SET node_id=1 WHERE account_id=7")
            snapshot = runtime_snapshot(runtime)
            self.assertTrue(snapshot['ready'])
            self.assertNotIn('a' * 32, [env['environment_id'] for env in snapshot['environments']])
            with self.database() as connection:
                connection.execute("UPDATE agy_node_assignments SET phase='ready' WHERE account_id=7")
            self.ledger.begin('e' * 32, 7, 2, 1)
            runtime.locality = None
            self.assertIn('请先完成或取消原 AGY 节点迁移', runtime_snapshot(runtime)['agy_update_blockers'][0])

    def test_archive_transfers_eligible_data_and_rebuilds_host_state(self):
        """归档与解包共同校验 AGY 白名单。@return 无。"""
        source = self.root / 'environment'
        allowed = ['projects/work.txt', 'runtime/cpu-resources.json',
            'flows/api/agy-prepared/ingress/snapshots/11111111-1111-4111-8111-111111111111.json']
        blocked = ['home/.agy/user_settings.json', 'runtime/sender/sender.json', 'runtime/native/agy/session',
            'runtime/native-criu/image', 'runtime/agy-capacity.json',
            'flows/api/agy-prepared/' + '1' * 32 + '/config.json']
        for path in allowed + blocked:
            target = source / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(path)
        identity = AgyArchiveIdentity(platform='antigravity', operation_id='d' * 32, deployment_id='agy-test',
            source_node_key='local', account_id=7, environment_id='a' * 32, assignment_revision=1)
        files = MigrationFiles(self.root, 'local', 'agy-test')
        archive = files.export(source, identity, 'f' * 32, environment_generation=4)
        bundle = self.root / 'node-migrations' / identity.operation_id / 'exports' / (archive.attempt_id + '.tar')
        target = self.root / 'restored'
        restore_environment_archive(bundle, target, identity, archive.sha256, archive.data_bytes)
        self.assertEqual({path.relative_to(target).as_posix() for path in target.rglob('*') if path.is_file()}, set(allowed))

    def test_preflight_keeps_an_empty_target_projection_uninitialized(self):
        """目标预检只读制品和容量，首次导入初始化完整账本。@return 无。"""
        from agy_auth import CANDIDATE_161_LABEL
        client = Mock()
        client.containers.list.return_value = []
        labels = {
            'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': 'fixture',
            'vibebench.isolation-version': '2', 'vibebench.agy-runtime-protocol': '1',
            CANDIDATE_161_LABEL: 'agy_tui'}
        client.images.get.return_value.attrs = {'Config': {'Labels': labels}}
        executor = SimpleNamespace(node_key='b' * 32, deployment='agy-test', data=self.root,
            local_runtime=None, client=client, _runtime=Mock(side_effect=AssertionError('预检提前创建投影')))
        row = lookup(self.store, 7)
        row['fingerprint_json'] = json.dumps({'mem': 'unlimited', 'swap': '0'})
        scope = {'node_key': executor.node_key, 'account_id': 7, 'environment_id': row['environment_id'],
            'assignment_revision': 2, 'generation': row['generation'], 'environment': row,
            'configuration': {'account_id': 7, 'platform': 'antigravity', 'auth_type': 'oauth',
                'status': 'active', 'credential_state': {'phase': 'ready'}, 'concurrency': 3,
                'proxy_url': 'socks5://proxy.example.test:1080'}}
        with patch.dict(os.environ, {'V3_ACCOUNT_IMAGE': 'fixture', 'V3_ACCOUNT_RELEASE': 'fixture',
                'V3_RELEASE': 'fixture', 'V3_MAX_ACTIVE_ACCOUNTS': '1'}):
            node = AgyNode(executor)
            self.assertEqual(node.call('agy-preflight', scope)['phase'], 'compatible')
            labels['vibebench.release'] = 'other-release'
            with self.assertRaisesRegex(ValueError, '镜像批次或能力不一致'):
                node.call('agy-preflight', scope)
            labels['vibebench.release'] = 'fixture'
            client.containers.list.return_value = [SimpleNamespace(labels={
                'vibebench.environment': 'c' * 32, 'vibebench.role': 'account',
                'vibebench.cluster-node': executor.node_key})]
            with self.assertRaisesRegex(ValueError, '无空余环境容量'):
                node.call('agy-preflight', scope)
        executor._runtime.assert_not_called()
        self.assertEqual(self.store.agy_assignment(7)['phase'], 'ready')

    def test_migration_start_schema_and_http_route_accept_1520_and_legacy_159(self):
        """真实 AGY 迁移 HTTP 路由首次建单接受 1.5.20 与兼容旧前端 1.5.9，并将冻结版本落盘账本；拒绝非法或 CC 版本。@return 无。"""
        from contextlib import contextmanager
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from agy_migration import AgyMigrationCoordinator
        from cluster_migration_api import migration_router

        row = lookup(self.store, 7)
        assignment = self.ledger.assignment(7)

        @contextmanager
        def noop_lock(*_args, **_kwargs):
            yield

        @contextmanager
        def current_env(_account_id):
            yield row, assignment

        placement = SimpleNamespace(
            store=self.store,
            service=SimpleNamespace(store=self.store, migration_nodes=noop_lock),
            runtime=SimpleNamespace(gateway=Mock(), database=self.database),
            current=current_env,
            configuration=lambda _aid: {
                'account_id': 7, 'platform': 'antigravity', 'auth_type': 'oauth',
                'email': 'agy@example.test', 'proxy_url': 'socks5://proxy.example.test:1080',
            },
            exact=lambda _row, _assignment, _op: {'fingerprint_json': row['fingerprint_json'], 'kernel': None},
        )
        coordinator = AgyMigrationCoordinator(placement)
        coordinator._ready = Mock()
        coordinator._preflight = Mock()
        coordinator._execution = Mock(side_effect=lambda _acc, version, _src, _dst: {'version': version})
        # 仅核验首次建单落盘与 HTTP 路由，避免在测试里拉起后台迁移线程。
        coordinator.start = lambda account_id, request: coordinator.begin(account_id, request)

        app = FastAPI()
        app.include_router(migration_router(lambda: coordinator, agy=True))
        client = TestClient(app)

        # 未匹配共享 Schema 正则的非法版本在 FastAPI 入口直接返回 422。
        for rejected in ('1.5.19', '1.6.0', '2.1.293-bad'):
            resp = client.post('/api/agy-accounts/7/node-migrations',
                json={'operation_id': 'a' * 32, 'node_id': 2, 'revision': 1, 'version': rejected})
            self.assertEqual(resp.status_code, 422, rejected)

        # 合法 CC 版本在 AGY 协调器入口返回 409。
        resp = client.post('/api/agy-accounts/7/node-migrations',
            json={'operation_id': 'a' * 32, 'node_id': 2, 'revision': 1, 'version': '2.1.293'})
        self.assertEqual(resp.status_code, 409)

        # P1-1：分别使用独立全新 operation_id 通过真实 HTTP 路由首次提交现役 1.6.1 及兼容过渡 1.5.20 / 1.5.9，断言 202 且账本冻结对应版本。
        for op_id, version in (('b' * 32, '1.6.1'), ('c' * 32, '1.5.20'), ('d' * 32, '1.5.9')):
            with self.subTest(version=version):
                resp = client.post('/api/agy-accounts/7/node-migrations',
                    json={'operation_id': op_id, 'node_id': 2, 'revision': 1, 'version': version})
                self.assertEqual(resp.status_code, 202, resp.text)
                saved = self.ledger.get(op_id)
                self.assertEqual(saved['record']['checkpoints']['execution']['version'], version)
                # 清理单条迁移记录，使下一次 subTest 以干净的 ready 归属执行全新首次提交。
                connection = self.database()
                try:
                    with connection:
                        connection.execute('DELETE FROM agy_node_migrations WHERE operation_id=?', (op_id,))
                        connection.execute("UPDATE agy_node_assignments SET phase='ready' WHERE account_id=7")
                finally:
                    connection.close()

    def test_161_migration_preflight_rejects_target_without_161_label_before_fence(self) -> None:
        """源环境已选 1.6.1 时，预检阶段即校验目标节点 1.6.1 标签并在隔离前拒绝。@return 无。"""
        from contextlib import nullcontext
        from agy_auth import CANDIDATE_161_LABEL, CANDIDATE_LABEL
        from agy_node import AgyNode
        from agy_node_contract import AgyPreparation
        from account_isolation import ISOLATION_VERSION

        # 直接验证目标节点 _preflight 在缺少 1.6.1 标签时拒绝，带 1.6.1 标签时放行。
        base_labels = {
            'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': 'rel-1',
            'vibebench.isolation-version': str(ISOLATION_VERSION),
            'vibebench.agy-runtime-protocol': '1', 'vibebench.agy-tool-continuation-protocol': '1',
            'vibebench.agy-progress-prompt-protocol': '1', 'vibebench.agy-subagent-prompt-protocol': '1',
            'vibebench.agy-auto-compact-protocol': '1', 'vibebench.agy-credential-relay-protocol': '1',
            'vibebench.agy-runtime-source-sha256': 'f4fd2a6b777d25a19f08a48c6959908fd1fbb3bd63d918d4937ae8f925e59b48',
            CANDIDATE_LABEL: 'agy_tui',
        }
        client = Mock()
        client.images.get.return_value = SimpleNamespace(attrs={'Config': {'Labels': dict(base_labels)}})
        local_rt = SimpleNamespace(image='target-img', network='net-1', capacity_lock=nullcontext(),
                                   _make_room=Mock(), deployment='dep')
        executor = SimpleNamespace(client=client, local_runtime=local_rt, deployment='dep')
        node_svc = object.__new__(AgyNode)
        node_svc.executor = executor
        node_svc.key = 'local'
        env_row = {'environment_id': 'a' * 32, 'name': 'agy:7', 'account_id': None, 'generation': 2,
                   'fingerprint_json': json.dumps({'platform': 'antigravity'})}
        cfg = {'account_id': 7, 'platform': 'antigravity', 'auth_type': 'oauth', 'status': 'active',
               'credential_state': {'phase': 'ready'}}
        req_161 = AgyPreparation(node_key='local', account_id=7, environment_id='a' * 32,
                                 assignment_revision=2, generation=2, environment=env_row,
                                 configuration=cfg, kernel_source_version='1.6.1')
        with patch('agy_node.configured_release', return_value='rel-1'), \
                patch('agy_node.account_input'), patch('agy_node.sender_config'):
            with self.assertRaisesRegex(ValueError, '1.6.1 内核能力'):
                node_svc._preflight(req_161)
            client.images.get.return_value = SimpleNamespace(
                attrs={'Config': {'Labels': {**base_labels, CANDIDATE_161_LABEL: 'agy_tui'}}})
            receipt = node_svc._preflight(req_161)
            self.assertEqual(receipt['phase'], 'compatible')
        # 普通 agy-prepare / 节点恢复未传 kernel_source_version 时，exclude_none=True 必须省略该字段以兼容旧节点。
        req_default = AgyPreparation(node_key='local', account_id=7, environment_id='a' * 32,
                                     assignment_revision=2, generation=2, environment=env_row,
                                     configuration=cfg)
        self.assertNotIn('kernel_source_version', req_default.model_dump(exclude_none=True))

    def test_remote_kernel_control_and_summary_record_central_source_version_cache(self) -> None:
        """远端 SSH 节点按真实回执结构执行 kernel-read / kernel-apply / summary 后，中央缓存立即切换且不改写 fingerprint_json。@return 无。"""
        from contextlib import contextmanager
        from agy_kernel_selection import observed_source_version
        from agy_placement import AgyPlacement

        row = {
            'environment_id': 'c' * 32,
            'gateway_account_id': 7,
            'account_id': None,
            'platform': 'antigravity',
            'generation': 2,
            'fingerprint_json': json.dumps({'hostname': 'agy-7', 'machine_id': 'm', 'mac': '02:00:00:00:00:01', 'tz': 'UTC', 'lang': 'C.UTF-8'}),
        }
        assignment = {'node_id': 2, 'node_key': 'ssh-1', 'kind': 'ssh', 'phase': 'ready', 'revision': 3}
        with tempfile.TemporaryDirectory() as folder:
            placement = object.__new__(AgyPlacement)
            placement.runtime = SimpleNamespace(data=Path(folder), release_id='rel-1')
            placement.store = SimpleNamespace(agy_assignment=Mock(return_value=assignment))
            placement._mirror = Mock()

            @contextmanager
            def fake_current(account_id):
                yield row, assignment

            placement.current = fake_current

            # 1. 切换前 kernel-read 返回扁平目录对象并缓存旧版本 1.5.20。
            placement.exact = Mock(return_value={
                'environment': dict(row),
                'value': {'current': {'source_version': '1.5.20', 'preset': '1.5.20-v2'}},
            })
            handled, value = placement.control(row, 'kernel-read', {})
            self.assertTrue(handled)
            self.assertEqual('1.5.20', value['current']['source_version'])
            self.assertEqual('1.5.20', observed_source_version(placement.runtime, row))

            # 2. 真实 kernel-apply 回执将生效目录嵌在 value['catalog']['current']，必须立刻把中央缓存更新为 1.6.1。
            placement.exact = Mock(return_value={
                'environment': dict(row),
                'value': {'catalog': {'current': {'source_version': '1.6.1', 'preset': '1.6.1-v2'}}},
            })
            handled, value = placement.control(row, 'kernel-apply', {'preset': '1.6.1-v2'})
            self.assertTrue(handled)
            self.assertEqual('1.6.1', value['catalog']['current']['source_version'])
            self.assertEqual('1.6.1', observed_source_version(placement.runtime, row))

            # 3. kernel-apply 返回 busy 时保留原 1.6.1 缓存；kernel-set 扁平返回生效目录亦更新缓存。
            placement.exact = Mock(return_value={'environment': dict(row), 'value': {'busy': True}})
            placement.control(row, 'kernel-apply', {'preset': '1.5.20-v2'})
            self.assertEqual('1.6.1', observed_source_version(placement.runtime, row))

            placement.exact = Mock(return_value={
                'environment': dict(row),
                'value': {'current': {'source_version': '1.5.20', 'preset': '1.5.20-v2'}},
            })
            placement.control(row, 'kernel-set', {'kernel': 'a' * 64})
            self.assertEqual('1.5.20', observed_source_version(placement.runtime, row))

            # 4. 远端 summary 观测到 1.6.1 时同步刷新中央缓存。
            placement.exact = Mock(return_value={
                'environment': {'agy_effective_kernel': {'source_version': '1.6.1', 'preset': '1.6.1-v2'}},
            })
            placement.summary(row)
            self.assertEqual('1.6.1', observed_source_version(placement.runtime, row))

    def test_coordinator_preflight_always_requires_161_even_for_1520_source(self) -> None:
        """无论迁移源账号当前观测为 1.5.20 还是缺省，协调器 _preflight 均固定携带 kernel_source_version='1.6.1'。@return 无。"""
        from agy_migration import AgyMigrationCoordinator

        row = lookup(self.store, 7)
        target = self.store.get(2)
        config = {
            'account_id': 7, 'platform': 'antigravity', 'auth_type': 'oauth',
            'email': 'agy@example.test', 'proxy_url': 'socks5://proxy.example.test:1080',
        }
        coordinator = object.__new__(AgyMigrationCoordinator)
        coordinator.runtime = SimpleNamespace(release_id='rel-1')
        captured = []

        def fake_command(target_id, action, payload):
            captured.append((target_id, action, payload))
            return {
                'protocol': 1, 'node_key': target['node_key'], 'assignment_revision': 2,
                'environment_id': row['environment_id'], 'generation': row['generation'],
                'account_id': row['gateway_account_id'], 'phase': 'compatible', 'release': 'rel-1',
            }

        coordinator.io = SimpleNamespace(command=fake_command)
        with patch('agy_migration.configured_release', return_value='rel-1'):
            coordinator._preflight(target, row, 2, config)
        self.assertEqual(1, len(captured))
        self.assertEqual((2, 'preflight'), captured[0][:2])
        self.assertEqual('1.6.1', captured[0][2]['kernel_source_version'])
