"""验证停止失败后的原代次重试、并发单执行和环境对账边界。"""
import threading
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch
from uuid import uuid4

import main
import test_account_runtime as runtime_fixtures
import test_quota as quota_fixtures
from account_work_control import AccountWorkCoordinator


class AccountRunStopRecoveryTests(unittest.TestCase):
    """使用真实数据库和原停止入口验证整体收口。"""

    setUp = quota_fixtures.QuotaGuardTests.setUp
    _run = quota_fixtures.QuotaGuardTests._run

    def prepare(self, status='running', *, environment=False):
        """保存原运行身份。:param status: 原状态。:param environment: 是否保存环境。:return: None。"""
        self._run('recoverable', status=status)
        connection = main.get_db()
        try:
            with connection:
                connection.execute('UPDATE accounts SET enabled=0 WHERE id=1')
                connection.execute("UPDATE runs SET worker_container='original-worker',sidecar_container='original-sidecar' WHERE id='recoverable'")
                if environment:
                    connection.execute("INSERT INTO account_environments(environment_id,name,account_id,fingerprint_json,generation,state) VALUES('original-env','fixture',1,'{}',7,'cli_reconcile')")
                    connection.execute("UPDATE runs SET environment_id='original-env',environment_generation=7 WHERE id='recoverable'")
        finally:
            connection.close()

    def test_failed_cleanup_retries_original_operation_and_preserves_stop_intent(self):
        """首次清理失败后，整体重试实际清理并释放原占用。:return: None。"""
        self.prepare()
        self.runner.cleanup.side_effect = [RuntimeError('synthetic-unavailable'), None]
        with patch.multiple(main, projects_service=None, warmup_pi_service=None, project_iterations=None,
                cluster_runner=None, cluster_terminal_sessions=None, account_runtime=None):
            control = AccountWorkCoordinator(main.get_db, main._db_lock, main._oauth_owner_lock,
                Mock(), main._stop_account_work, main._account_work_activity)
            with self.assertRaises(main.RuntimeBusy):
                control.change(1, False)
            first = control.snapshot(1)
            stopped_at = main.get_run('recoverable')['stop_requested_at']
            self.assertEqual(first['phase'], 'reconcile')
            self.assertEqual(main.get_run('recoverable')['status'], 'stopping')
            second = control.change(1, False)
            self.assertEqual(second['operation_id'], first['operation_id'])
            self.assertEqual(second['phase'], 'disabled')
            self.assertEqual(main.get_run('recoverable')['status'], 'stopped')
            self.assertEqual(main.get_run('recoverable')['stop_requested_at'], stopped_at)
            self.assertEqual(self.runner.cleanup.call_count, 2)

    def test_concurrent_stops_only_cleanup_one_frozen_run(self):
        """同一运行的重复停止串行核对，实际清理只执行一次。:return: None。"""
        self.prepare()
        entered, release, second_entered = threading.Event(), threading.Event(), threading.Event()
        errors = []

        def cleanup(*_):
            entered.set()
            self.assertTrue(release.wait(2))

        def stop(second=False):
            if second:
                second_entered.set()
            try:
                main._stop_project_run('recoverable', recover_stopping=True)
            except Exception as error:
                errors.append(error)

        self.runner.cleanup.side_effect = cleanup
        with patch.multiple(main, account_runtime=None, cluster_runner=None):
            first = threading.Thread(target=stop)
            second = threading.Thread(target=stop, args=(True,))
            first.start()
            self.assertTrue(entered.wait(1))
            second.start()
            self.assertTrue(second_entered.wait(1))
            self.assertEqual(self.runner.cleanup.call_count, 1)
            release.set()
            first.join(2)
            second.join(2)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.runner.cleanup.call_count, 1)

    def test_stale_quota_attempt_never_cleans_new_execution(self):
        """停止等待期间换代时，原回执不能清理新执行。:return: None。"""
        self.prepare('stopping')

        def change_attempt(*_):
            connection = main.get_db()
            try:
                with connection:
                    connection.execute("UPDATE runs SET quota_attempt=1,status='running',worker_container='new-worker' WHERE id='recoverable'")
            finally:
                connection.close()

        self.runner.persist_worker_profile.side_effect = change_attempt
        with self.assertRaises(main.HTTPException) as error:
            main._stop_project_run('recoverable', recover_stopping=True)
        self.assertEqual(error.exception.status_code, 409)
        self.runner.cleanup.assert_not_called()
        self.assertEqual(main.get_run('recoverable')['worker_container'], 'new-worker')

    def test_isolated_local_execution_requires_original_environment_reconciliation(self):
        """空内存作业不作为停止证明，实际环境对账失败保持原停止阶段。:return: None。"""
        self.prepare('stopping', environment=True)
        runtime = Mock()
        runtime.environment_lock.return_value = threading.RLock()
        runtime.maintenance.side_effect = [ValueError('API still active'), None]
        with patch.multiple(main, account_runtime=runtime, cluster_runner=None):
            with self.assertRaises(ValueError):
                main._stop_project_run('recoverable', recover_stopping=True)
            self.assertEqual(main.get_run('recoverable')['status'], 'stopping')
            main._stop_project_run('recoverable', recover_stopping=True)
            self.assertEqual(main.get_run('recoverable')['status'], 'stopped')
        self.assertEqual(runtime.maintenance.call_count, 2)
        runtime.maintenance.assert_called_with('original-env', 'reconcile')

    def test_changed_environment_generation_keeps_original_stop_unconfirmed(self):
        """环境换代后拒绝对新代次执行原运行的维护收口。:return: None。"""
        self.prepare('stopping', environment=True)
        connection = main.get_db()
        try:
            with connection:
                connection.execute("UPDATE account_environments SET generation=8 WHERE account_id=1")
        finally:
            connection.close()
        runtime = Mock()
        runtime.environment_lock.return_value = threading.RLock()
        with patch.multiple(main, account_runtime=runtime, cluster_runner=None):
            with self.assertRaises(main.RuntimeBusy):
                main._stop_project_run('recoverable', recover_stopping=True)
        runtime.maintenance.assert_not_called()
        self.assertEqual(main.get_run('recoverable')['status'], 'stopping')


class AccountEnvironmentSwitchTests(unittest.TestCase):
    """在隔离数据库上核对本机启停和原工作租约续办。"""

    setUp = runtime_fixtures.AccountRuntimeTests.setUp

    def test_interrupted_local_stop_reuses_original_lease_without_waiting_on_itself(self):
        """首次停止断流后撤下内存占用，原工作登记排斥其它请求，续办完成后释放原门禁。@return 无。"""
        row = self.runtime._row('synthetic', 1)
        self.runtime._update(row, state='ready')
        leases = []
        stop_id = uuid4().hex

        def gateway(method, path, body=None):
            if path.endswith('/native-preparation?cancel=true'):
                return {}
            if method == 'POST' and body['operation'] == 'prepare':
                leases.append({'owner': body['owner'], 'generation': 'formal', 'exclusive': True})
            if method == 'POST' and body['operation'] == 'release':
                self.assertEqual(leases[0]['owner'], body['owner'])
                leases.clear()
            return {'active': 0, 'waiting': 0, 'lease': leases[0] if leases else None}

        self.gateway._request.side_effect = gateway
        with patch.object(self.runtime, '_stop_environment', side_effect=[ConnectionError('模拟停机断流'), None]) as stop:
            with self.assertRaises(ConnectionError):
                self.runtime.maintenance(row['environment_id'], 'stop', row['generation'], work_stop=stop_id)
            self.assertFalse(self.runtime.jobs)
            self.assertEqual('maintenance:' + stop_id, leases[0]['owner'])
            with self.assertRaisesRegex(ValueError, '停机登记'):
                self.runtime.maintenance(row['environment_id'], 'stop', row['generation'], work_stop=uuid4().hex)
            self.runtime.maintenance(row['environment_id'], 'stop', row['generation'], work_stop=stop_id)
            self.assertEqual(2, stop.call_count)
        self.assertFalse(leases)
        self.assertEqual('stopped', self.runtime._row('synthetic', 1)['state'])
        self.assertFalse((self.runtime._root(row) / 'runtime/execution.json').exists())

    def test_work_switch_waits_for_node_and_prepares_only_eligible_original_account(self):
        """升级窗口不抢占节点，恢复后按原绑定准备；失效资格不触发唤醒。@return 无。"""
        row = self.runtime._row('synthetic', 1)
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7}
        service = Mock()
        service.store.assignment.return_value = {'kind': 'ssh', 'phase': 'ready', 'node_id': 8}
        service.migration_nodes.return_value = nullcontext()
        service.store.get.return_value = {'preparation_json': '{"state":"preparing"}'}
        config = {'account_id': 7, 'platform': 'claude_code', 'request_backend': 'tui_v2', 'status': 'active'}
        self.gateway._request.return_value = config
        binding = {'account_id': 7, 'environment_id': row['environment_id']}
        with patch.multiple(main, account_runtime=self.runtime, cluster_service=service,
                get_db=self.database, cc2api_client=self.gateway), \
                patch.object(main, '_transport_install_blocked', return_value=False), \
                patch.object(main, 'v3_transport', return_value=binding) as wake:
            with self.assertRaises(main.RuntimeBusy):
                main._settle_account_environment(account, True, None)
            wake.assert_not_called()
            self.runtime.release_id = 'synthetic'
            service.store.get.return_value = {'preparation_json': '{"state":"prepared","release":"synthetic"}'}
            with patch.dict(config, status='error'):
                main._settle_account_environment(account, True, None)
            with patch.dict(config, credential_ownership={'owner': 'gateway', 'phase': 'reauth'}):
                main._settle_account_environment(account, True, None)
            wake.assert_not_called()
            main._settle_account_environment(account, True, None)
            wake.assert_called_once_with(7, wake=True, prepare_tui=True)
            with patch.dict(binding, account_id=8), self.assertRaisesRegex(ValueError, '原绑定'):
                main._settle_account_environment(account, True, None)

    def test_gateway_only_account_waits_for_tool_round_and_wakes_after_eligibility(self):
        """仅网关持有的反重力账号等待工具轮结束，凭据就绪后恢复原环境。@return 无。"""
        row = {'environment_id': 'f' * 32, 'state': 'ready', 'generation': 7}
        account = {'id': None, 'cc2api_account_id': 26}
        config = {'account_id': 26, 'platform': 'antigravity', 'status': 'active', 'credential_state': {'phase': 'ready'}}
        self.gateway._request.side_effect = [{'tui_pending': True}, {'active': 0, 'holders': []},
            {**config, 'credential_state': {'phase': 'reauth'}}, config]
        with patch.multiple(main, account_runtime=self.runtime, cluster_service=None, cc2api_client=self.gateway), \
                patch('agy_environment.lookup', return_value=row), patch.object(main, 'v3_environment_maintenance') as stop, \
                patch.object(main, 'v3_transport', return_value={'environment_id': row['environment_id'], 'account_id': 26}) as wake:
            with self.assertRaises(main.RuntimeBusy):
                main._settle_account_environment(account, False, 'a' * 32)
            stop.assert_not_called()
            main._settle_account_environment(account, False, 'a' * 32)
            stop.assert_called_once_with(row['environment_id'], {'operation': 'stop', 'expected_generation': 7})
            main._settle_account_environment(account, True, None)
            wake.assert_not_called()
            main._settle_account_environment(account, True, None)
            wake.assert_called_once_with(26, wake=True, prepare_tui=False)

    def test_reenable_stabilizes_partial_roles_and_leaves_running_roles_alone(self):
        """手动启用只收尾明确的部分停机，正常运行时只核对旧许可。@return 无。"""
        row = self.runtime._row('synthetic', 1)
        self.runtime._update(row, generation=8, state='ready', isolation_version=2)
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7}
        self.gateway._request.return_value = {'account_id': 7, 'status': 'active', 'platform': 'claude_code'}
        roles = {'cli': 'running', 'network': 'running', 'sender': 'exited'}
        events = []
        switch_id = uuid4().hex
        binding = {'account_id': 7, 'environment_id': row['environment_id']}
        with patch.multiple(main, account_runtime=self.runtime, cluster_service=None,
                get_db=self.database, cc2api_client=self.gateway), \
                patch.object(main, '_transport_install_blocked', return_value=False), \
                patch.object(self.runtime, 'role_status', return_value=roles), \
                patch.object(self.runtime, 'maintenance', side_effect=lambda *args, **kw: events.append(kw['recover_only'])), \
                patch.object(main, 'v3_transport', side_effect=lambda *args, **kw: events.append('准备') or binding):
            main._settle_account_environment(account, True, switch_id)
            roles['sender'] = 'running'
            main._settle_account_environment(account, True, switch_id)
        self.assertEqual([False, '准备', True, '准备'], events)

    def test_agy_disable_reuses_maintenance_admission_and_keeps_active_sender_retryable(self):
        """AGY 停用沿用既有维护准入，且本机发送器尚未收尾时保留 RuntimeBusy 可重试语义。@return 无。"""
        row = {'environment_id': 'e' * 32, 'state': 'ready', 'generation': 7, 'gateway_account_id': 26}
        with self.database() as connection:
            connection.execute(
                "INSERT INTO account_environments(environment_id,name,account_id,fingerprint_json,generation,state) "
                "VALUES(?,'agy:26',NULL,'{}',7,'ready')",
                (row['environment_id'],),
            )
        account = {'id': None, 'cc2api_account_id': 26}
        leases = []

        def gateway(method, path, body=None):
            if path.endswith('/lease'):
                if method == 'POST' and body['operation'] == 'prepare':
                    leases.append({'owner': body['owner'], 'generation': 'agy-g1', 'exclusive': True})
                    return {'active': 0, 'waiting': 0, 'lease': leases[0]}
                if method == 'POST' and body['operation'] == 'release':
                    leases.clear()
                    return {'ok': True}
                return {'active': 0, 'waiting': 0, 'holders': [], 'lease': None}
            return {}

        self.gateway._request.side_effect = gateway
        with patch.multiple(main, account_runtime=self.runtime, cluster_service=None,
                agy_placement=None, cc2api_client=self.gateway), \
                patch('agy_environment.lookup', return_value=row), \
                patch('agy_environment.lookup_environment', return_value=row):
            # 维护切入时沿用外层后台恢复准入，不再因嵌套申请 UPDATE_GATE 失败而进入人工核对。
            with main.UPDATE_GATE.admission('account-work-recovery'), \
                    patch.object(main.UPDATE_GATE, 'state', return_value={'phase': 'blocked'}), \
                    patch('agy_environment.maintenance') as stop_agy:
                main._settle_account_environment(account, False, None)
                stop_agy.assert_called_once_with(self.runtime, row, 'stop')
            # 网关已空闲但本机发送器连接仍在收尾时，必须抛出 RuntimeBusy 供后台重试并释放门禁。
            with patch.object(self.runtime, '_running_sender_active', return_value=1):
                with self.assertRaises(main.RuntimeBusy):
                    main._settle_account_environment(account, False, None)
            self.assertFalse(leases)

