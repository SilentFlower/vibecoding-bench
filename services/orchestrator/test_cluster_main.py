"""正式中央入口的远程额度认领、凭据准备及工程准入合同。"""
from __future__ import annotations

import json
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import main
import test_quota as quota_fixture
from cluster_store import ClusterStore


class ClusterMainTests(unittest.TestCase):
    """使用原QuotaGuard和真实中央数据库核对生产回调。"""

    def setUp(self) -> None:
        """创建实际账号、原QuotaGuard及固定受信绑定。:return: None。"""
        fixture = quota_fixture.QuotaGuardTests(methodName='runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        connection = main.get_db()
        try:
            with connection:
                connection.execute('UPDATE accounts SET cc2api_account_id=7 WHERE id=1')
            self.account = dict(connection.execute('SELECT * FROM accounts WHERE id=1').fetchone())
        finally:
            connection.close()
        for key in ('account_runtime', 'credential_ownership', 'cluster_service', 'cluster_terminal_sessions', 'pi_owners'):
            context = patch.object(main, key, None)
            context.start()
            self.addCleanup(context.stop)
        self.source = 'projects:' + 'a' * 32 + ':1'

    def test_account_list_keeps_node_assignment_without_remote_inspection(self) -> None:
        """真实账号列表合并批量节点摘要，工作停用不改变归属。:return: None。"""
        store = ClusterStore(main.get_db, main._db_lock)
        service = Mock(store=store)
        with patch.object(main, 'cluster_service', service), patch.object(main, 'warmup_pi_service', None):
            enabled = next(row for row in main.list_accounts() if row['id'] == 1)
            connection = main.get_db()
            try:
                with connection:
                    connection.execute('UPDATE accounts SET enabled=0 WHERE id=1')
            finally:
                connection.close()
            disabled = next(row for row in main.list_accounts() if row['id'] == 1)
        self.assertEqual(enabled['node'], disabled['node'])
        self.assertEqual(disabled['node']['node_key'], 'local')
        self.assertEqual(disabled['cc2api_account_id'], 7)
        self.assertIsNone(disabled['node_observation'])
        service.connection.assert_not_called()
        service.remote_summary.assert_not_called()

    def test_run_node_uses_frozen_execution_after_account_moves(self) -> None:
        """历史运行按原账本展示位置，公开响应只含固定定位字段。:return: None。"""
        runner=Mock()
        runner.for_run.return_value={'node_id':3,'record':{'scope':{'node_key':'a'*32,
            'environment_id':'e'*32,'assignment_revision':2,'generation':5,'secret':'synthetic-private'}}}
        runner.sessions.service.store.history_identity.return_value={'name':'原执行节点','config_json':'synthetic-private'}
        with patch.object(main,'cluster_runner',runner):
            value=main._public_run_node('original-run')
        self.assertEqual({'id':3,'key':'a'*32,'name':'原执行节点','environment_id':'e'*32,
            'assignment_revision':2,'generation':5},value)
        runner.sessions.service.store.assignment.assert_not_called()
        runner.sessions.service.connection.assert_not_called()

    def test_remote_admission_claims_original_quota_and_disabled_account_cannot_claim_again(self) -> None:
        """正式远程回调使用同一额度身份和来源，停用后拒绝新认领。:return: None。"""
        identity = main._remote_projects_quota_admit(self.account, self.source)
        self.assertEqual(main._quota_identity(self.account), identity)
        self.assertEqual(identity, self.fixture.guard.snapshot(self.account)['identity'])
        connection = main.get_db()
        try:
            with connection:
                connection.execute('UPDATE accounts SET enabled=0 WHERE id=1')
        finally:
            connection.close()
        with self.assertRaisesRegex(ValueError, '账号'):
            main._remote_projects_quota_admit(self.account, self.source)
        with self.assertRaisesRegex(ValueError, '来源'):
            main._remote_projects_quota_admit(self.account, 'other-source')

    def test_remote_credentials_prepare_keeps_profile_mirror_in_original_owner_boundary(self) -> None:
        """远程工程先由唯一所有者解析凭据，实际HOME发布留给所属节点准备。:return: None。"""
        owner, runtime = Mock(), Mock()
        service = SimpleNamespace(store=SimpleNamespace(assignment=lambda _: {'kind': 'ssh'}))
        with patch.object(main, 'credential_ownership', owner), patch.object(main, 'account_runtime', runtime), \
                patch.object(main, 'cluster_service', service), patch.object(main, '_resolve_and_sync_cc2api_credentials') as mirror:
            main._projects_credentials(self.account)
        owner.guard.assert_called_once_with(self.account)
        mirror.assert_called_once_with(self.account['name'], 7, main.OAUTH_REFRESH_BUFFER_SEC, False)
        runtime.sync_credentials.assert_not_called()

    def test_engineering_admission_counts_original_remote_source_and_blocks_reconcile(self) -> None:
        """原节点工作参与CLI容量和原额度来源判定，待核对状态关闭后续输入。:return: None。"""
        row = {'source': self.source, 'phase': 'running', 'record': {'grant': {'not_after': time.time() + 30},
            'lease': {'owner': self.source}}}
        sessions = SimpleNamespace(ledger=SimpleNamespace(active=lambda _: [row]))
        runtime = SimpleNamespace(lock=threading.RLock(), jobs={})
        work = {'id': 'a' * 32, 'account_id': 1, 'runtime_json': json.dumps({'source': self.source})}
        with patch.object(main, 'cluster_terminal_sessions', sessions), patch.object(main, 'account_runtime', runtime), \
                patch.object(main, 'quota_guard', None):
            gate = main._projects_admission(self.account, work)
            self.assertTrue(gate['allowed'])
            self.assertEqual(1, gate['cli_capacity']['active'])
            row['phase'] = 'reconcile'
            gate = main._projects_admission(self.account, work)
            self.assertFalse(gate['allowed'])
            self.assertFalse(gate['retryable'])
            self.assertEqual('environment', gate['reason'])

    def test_v3_node_proxies_and_proxy_references_and_sync_wire_cluster_service(self) -> None:
        """内部 /internal/v3/node-proxies 走令牌鉴权，proxy-references 与 proxy-sync 正确协同 cluster_service。:return: None。"""
        import os
        from contextlib import nullcontext
        from fastapi.testclient import TestClient
        from task_proxy import TaskProxyActivity

        token = 'synthetic-v3-internal-token-0123456789abcdef'
        activity = TaskProxyActivity()
        cluster = Mock()
        cluster.list_node_proxies.return_value = ([
            {'node_id': 2, 'node_key': 'a' * 32, 'name': '远程节点', 'enabled': True,
             'connection': 'http://u:p@127.0.0.1:8080', 'fingerprint': 'b' * 64},
        ], True)
        cluster.synchronize_node_proxy.return_value = {'complete': True}

        cluster.get_proxy_selection.return_value = {
            'node_id': 2, 'name': '远程节点', 'selection_revision': 'c' * 64, 'connection': 'http://u:p@127.0.0.1:8080'}

        with patch.multiple(main, V3_ENABLED=True, account_runtime=Mock(), login_manager=Mock(has_active_name=lambda _: False),
                cluster_service=cluster, task_proxy_activity=activity, _login_drafts=lambda: None), \
                patch.dict(os.environ, {'V3_INTERNAL_TOKEN': token}), \
                patch.object(main.UPDATE_GATE, 'admission', return_value=nullcontext()):
            client = TestClient(main.app)
            self.addCleanup(client.close)
            # 缺少或错误服务令牌均被中间件拒绝 401。
            self.assertEqual(401, client.get('/internal/v3/node-proxies').status_code)
            res = client.get('/internal/v3/node-proxies', headers={'Authorization': f'Bearer {token}'})
            self.assertEqual(200, res.status_code)
            self.assertTrue(res.json()['complete'])
            self.assertEqual(1, len(res.json()['items']))

            # /internal/v3/proxy-references 聚合节点引用。
            refs = client.get('/internal/v3/proxy-references', headers={'Authorization': f'Bearer {token}'})
            self.assertEqual(200, refs.status_code)
            self.assertTrue(refs.json()['complete'])
            self.assertTrue(any(item['kind'] == 'node' and item['id'] == '2' for item in refs.json()['references']))

            # /internal/v3/proxy-sync 路由 kind=node 至 cluster_service。
            synced = client.post('/internal/v3/proxy-sync', headers={'Authorization': f'Bearer {token}'}, json={
                'target': {'kind': 'node', 'id': '2'},
                'source': 'b' * 64,
                'destination': 'socks5://127.0.0.1:1080',
            })
            self.assertEqual(200, synced.status_code)
            self.assertEqual({'complete': True}, synced.json())
            cluster.synchronize_node_proxy.assert_called_once_with(2, 'b' * 64, 'socks5://127.0.0.1:1080')

            # cluster_router 挂载的 proxy-selection 使用同一令牌密钥及 task_proxy_activity。
            def verify_activity_during_put(node_id, rev, conn, sec):
                self.assertTrue(activity.active())
                self.assertEqual(token.encode(), sec)
                self.assertFalse(main.v3_proxy_references()['complete'])
                return {'node_id': node_id, 'name': '远程节点', 'selection_revision': 'd' * 64, 'connection': conn}

            cluster.set_proxy_selection.side_effect = verify_activity_during_put
            got = client.get('/api/nodes/2/proxy-selection', headers={'Authorization': f'Bearer {token}'})
            self.assertEqual(200, got.status_code)
            put = client.put('/api/nodes/2/proxy-selection', headers={'Authorization': f'Bearer {token}'}, json={
                'selection_revision': 'c' * 64, 'connection': ''})
            self.assertEqual(200, put.status_code)
            self.assertFalse(activity.active())

        # V3 启用但 cluster_service 未就绪时 fail-closed 返回 complete=False。
        with patch.multiple(main, V3_ENABLED=True, account_runtime=Mock(), cluster_service=None,
                task_proxy_activity=activity, _login_drafts=lambda: None):
            self.assertFalse(main.v3_proxy_references()['complete'])
            self.assertEqual({'items': [], 'complete': False}, main.v3_node_proxies())
