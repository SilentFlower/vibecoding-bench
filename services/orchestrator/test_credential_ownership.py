"""真实 SQLite、HOME 和运行时的交接恢复测试；远端回执为可注入故障的合成替身。"""
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import main
from account_runtime import AccountRuntime, atomic_json
from credential_ownership import CredentialOwnership


class CredentialOwnershipTests(unittest.TestCase):
    """验证本地持久化边界，实际网关 HTTP 另由容器场景验证。"""

    def setUp(self) -> None:
        """准备原 ID、完整镜像、AT-only HOME 与可恢复回执。@return None。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name, value in [('DB_PATH', self.root / 'db.sqlite'), ('BENCH_DATA', self.root),
                ('PROFILES_DIR', self.root / 'profiles'), ('TOPICS_FILE', self.root / 'missing'),
                ('login_manager', None), ('continue_manager', None), ('warmup_scheduler', None)]:
            guard = patch.object(main, name, value)
            guard.start()
            self.addCleanup(guard.stop)
        guard = patch.dict(os.environ, {'V3_DEPLOYMENT_ID': 'ownership-unit', 'V3_ACCOUNT_IMAGE': 'synthetic',
            'V3_NETWORK': 'synthetic', 'V3_RELEASE': 'synthetic'})
        guard.start()
        self.addCleanup(guard.stop)
        main.init_db()
        with closing(main.get_db()) as database, database:
            database.execute("INSERT INTO accounts(id,name,profile_path,cc2api_account_id) VALUES(1,'fixture','profiles/fixture',7)")
        self.remote = {'id': 7, 'auth_type': 'oauth', 'status': 'active', 'device_id': 'd' * 64,
            'email': 'fixture@example.invalid', 'account_uuid': 'fixture-uuid', 'organization_uuid': 'fixture-org'}
        self.tokens = {'account_id': 7, 'access_token': 'original-at', 'refresh_token': 'original-rt',
            'expires_at': int(time.time() * 1000) + 3600000}
        self.remote_owner, self.receipt, self.fail = None, None, None
        self.calls = []
        self.gateway = Mock()
        self.gateway._request.side_effect = self._request
        self.gateway.list_accounts.side_effect = lambda **kwargs: [dict(self.remote)]
        self.runtime = AccountRuntime(Mock(), self.root, self.root, main.get_db,
            lambda timezone: {'profile_version': 2, 'mem': '4g', 'swap': '0'}, self.gateway)
        self.addCleanup(self.runtime.heartbeat_pool.shutdown)
        self.row = self.runtime._row('fixture', 1)
        self.runtime._stop_environment = Mock()
        self.runtime._running_sender_active = Mock(return_value=0)
        self.home = self.runtime._root(self.row) / 'home'
        profile = self.root / 'profiles/fixture'
        top = {'userID': self.remote['device_id'], 'oauthAccount': {'emailAddress': self.remote['email'],
            'accountUuid': self.remote['account_uuid'], 'organizationUuid': self.remote['organization_uuid']}}
        for path in (profile / '.claude.json', self.home / '.claude.json'):
            atomic_json(path, top)
        atomic_json(profile / '.credentials.json', {'claudeAiOauth': {'accessToken': self.tokens['access_token'],
            'refreshToken': self.tokens['refresh_token'], 'expiresAt': self.tokens['expires_at']}})
        self.runtime.sync_credentials(self.row, self.account())
        self.ownership = self.coordinator()
        self.runtime.credential_ownership = self.ownership

    def account(self) -> dict:
        """读取真实当前绑定。@return 账号行。"""
        with closing(main.get_db()) as database:
            return dict(database.execute('SELECT * FROM accounts WHERE id=1').fetchone())

    def test_tui_transport_only_projects_native_metadata_for_the_bound_account(self) -> None:
        """核对绑定、权限范围与凭据字段脱敏。@return 无。"""
        profile = self.root / 'profiles/fixture/.credentials.json'
        oauth = json.loads(profile.read_bytes())['claudeAiOauth']
        metadata = {'scopes': ['user:inference', 'user:profile'], 'futureProfileField': {'value': 7}}
        atomic_json(profile, {'claudeAiOauth': {**oauth, **metadata}, 'other': 'sensitive'})
        self.remote['request_backend'] = 'tui_v2'
        binding = {'account_id': 7, 'environment_id': self.row['environment_id'], 'generation': 1}
        with (patch.object(main, 'account_runtime', self.runtime),
              patch.object(main, 'cluster_service', None),
              patch.object(self.runtime, 'existing_transport', return_value=binding)):
            self.assertEqual(main.v3_transport(7, wake=False), binding)
            offered = main.v3_transport(7, wake=False, tui_oauth_profile=True)
            self.assertEqual(offered, {**binding, 'tui_oauth_profile': metadata})
            self.assertEqual(json.loads(profile.read_bytes())['claudeAiOauth'], {**oauth, **metadata})
            atomic_json(profile, {'claudeAiOauth': {**oauth, 'scopes': 'invalid'}})
            with self.assertRaises(main.HTTPException) as result:
                main.v3_transport(7, wake=False, tui_oauth_profile=True)
            self.assertEqual(result.exception.status_code, 503)
        with self.assertRaisesRegex(ValueError, '路径无效'):
            self.runtime.tui_oauth_profile({**self.account(), 'profile_path': 'profiles/other'})

    def coordinator(self) -> CredentialOwnership:
        """重建协调器，模拟进程恢复。@return 使用同一数据库的新实例。"""
        identity = lambda account, version=None: {**self.runtime.read_cli_identity(self.row, version or '2.1.293'),
            'environment_id': self.row['environment_id']}
        return CredentialOwnership(self.runtime, self.gateway, main.get_db, threading.Lock(),
            read_profile=main._read_bench_profile_identity, mirror=main._sync_cc2api_credentials_to_profile,
            mirror_locked=main._sync_cc2api_credentials_to_profile_locked, profile_lock=main._profile_lock,
            identity=identity, read_identity=identity, validate=main._validate_cc2api_identity,
            find=main._find_cc2api_account_for_profile, idle=lambda account: None,
            available=lambda account, remote: None, creation_payload=Mock(), refresh=Mock())

    def _request(self, method, path, payload=None, *, timeout=None):
        self.calls.append((method, path, (payload or {}).get('action')))
        if path.endswith('/oauth-credentials/recover-refresh'):
            handler = getattr(self, 'recover_handler', None)
            if handler is not None:
                return handler(payload, timeout)
            raise AssertionError('unexpected recover-refresh request')
        if path.endswith('/config'):
            return dict(self.remote)
        if path.endswith('/lease'):
            return {'active': 0, 'waiting': 0, 'lease': {'owner': 'binding:fixture', 'generation': 'fixture'}
                if method == 'POST' and payload['operation'] == 'prepare' else None}
        if method == 'GET':
            return {'protocol': 1, 'ownership': self.remote_owner}
        action = payload['action']
        if action == 'prepare' and self.receipt is None:
            if payload['direction'] == 'attach' and payload['source_refresh_sha256'] != hashlib.sha256(self.tokens['refresh_token'].encode()).hexdigest():
                raise ValueError('来源不能确认，请先核对或重新授权')
            self.remote_owner = {'identity': payload['identity'], 'operation_id': payload['operation_id'],
                'generation': payload['operation_id'], 'owner': 'local' if payload['direction'] == 'return' else 'gateway', 'phase': 'handoff'}
            self.receipt = {'operation_id': payload['operation_id'], 'identity': payload['identity'],
                'account_id': 7, 'generation': payload['operation_id'], 'stage': 'prepared'}
        if action == 'commit':
            if payload['direction'] in ('detach', 'retire'):
                self.receipt['stage'] = 'committed'
                self.remote_owner.update(owner='local', phase='ready')
            else:
                self.receipt['stage'] = 'imported'
                if payload.get('credentials'):
                    self.tokens = {'account_id': 7, **payload['credentials']}
        if action == 'finish':
            self.receipt['stage'] = 'committed'
            self.remote_owner.update(owner='gateway', phase='ready')
        if action == 'cancel':
            self.receipt['stage'] = 'cancelled'
            self.remote_owner.update(owner='local', phase='ready')
        if self.fail == action:
            self.fail = None
            raise ConnectionError('合成响应丢失')
        return json.loads(json.dumps({'protocol': 1, 'ownership': self.remote_owner, 'receipt': self.receipt,
            'credentials': self.tokens if self.receipt and self.receipt['stage'] in ('prepared', 'imported') else None}))

    def test_remote_reauth_finishes_only_after_node_idle_and_authoritative_at_publication(self) -> None:
        """原重授权收口通过远程实际停止及AT发布钩子后才finish长期暂停。:return: None。"""
        sid='a'*12
        self.ownership.begin_reauth(self.account(),sid)
        self.receipt['stage']='imported'
        self.ownership.reauth_idle=Mock(return_value=True)
        self.ownership.reauth_publish=Mock(return_value=True)
        with patch.object(self.runtime,'_row',side_effect=AssertionError('远程收口不能读取中央HOME')):
            self.ownership.close_reauth(1,sid)
        self.ownership.reauth_idle.assert_called_once()
        self.ownership.reauth_publish.assert_called_once()
        self.assertEqual('imported',self.ownership.reauth_publish.call_args.args[3]['receipt']['stage'])
        self.assertEqual('ready',self.ownership.state(1)['phase'])
        self.assertEqual('committed',self.receipt['stage'])

    def test_remote_reauth_unknown_idle_or_publication_keeps_long_lived_gate(self) -> None:
        """Node停止或发布未知时保留原重授权，失败不会回退中央HOME或finish。:return: None。"""
        sid='a'*12
        self.ownership.begin_reauth(self.account(),sid)
        self.receipt['stage']='imported'
        calls=list(self.calls)
        self.ownership.reauth_idle=Mock(return_value=False)
        self.ownership.reauth_publish=Mock(return_value=True)
        with self.assertRaisesRegex(ValueError,'实际停止'):
            self.ownership.close_reauth(1,sid)
        self.assertEqual(calls,self.calls)
        self.ownership.reauth_publish.assert_not_called()
        self.ownership.reauth_idle.return_value=True
        self.ownership.reauth_publish.side_effect=ConnectionError('合成节点发布响应未知')
        with patch.object(self.runtime,'_row',side_effect=AssertionError('远程失败不能回退中央HOME')):
            with self.assertRaises(ConnectionError):
                self.ownership.close_reauth(1,sid)
        self.assertEqual('reauth',self.ownership.state(1)['phase'])
        self.assertEqual('imported',self.receipt['stage'])

    def test_detach_rotate_and_return_original_id(self) -> None:
        """本地连续轮换后回交当前 HOME，保留 ID 并恢复 AT-only。@return None。"""
        self.ownership.detach(self.account())
        self.assertIsNone(self.account()['cc2api_account_id'])
        self.assertEqual('local', self.ownership.state(1)['owner'])
        self.assertEqual('本地管理，网关已暂停', self.ownership.summaries()[1]['message'])
        for number in range(3):
            atomic_json(self.home / '.claude/.credentials.json', {'claudeAiOauth': {
                'accessToken': f'local-at-{number}', 'refreshToken': f'local-rt-{number}', 'expiresAt': self.tokens['expires_at']}})
        self.receipt = None
        result = self.ownership.associate(self.account(), 'bind', 7)
        self.assertEqual(7, result['cc2api_account']['id'])
        self.assertEqual('local-rt-2', self.tokens['refresh_token'])
        self.assertNotIn('refreshToken', json.loads((self.home / '.claude/.credentials.json').read_text())['claudeAiOauth'])
        self.assertEqual('gateway', self.ownership.state(1)['owner'])
        self.assertEqual('网关管理凭据', self.ownership.summaries()[1]['message'])

    def test_lost_detach_reply_and_restart_do_not_publish_stale_remote_credentials(self) -> None:
        """远端提交回包丢失时本地保持关闭，重启查询回执完成。@return None。"""
        self.fail = 'commit'
        with self.assertRaises(ConnectionError):
            self.ownership.detach(self.account())
        with self.assertRaisesRegex(ValueError, '交接'):
            self.ownership.guard(self.account())
        recovered = self.coordinator()
        recovered.resume(self.account())
        self.assertEqual('ready', recovered.state(1)['phase'])
        self.assertEqual('local', recovered.state(1)['owner'])
        self.assertEqual(1, sum(action == 'commit' for _, _, action in self.calls))
        stored = json.dumps(recovered.state(1))
        self.assertNotIn('original-rt', stored)
        self.assertNotIn('original-at', stored)

    def test_lost_return_import_reply_resumes_without_second_import(self) -> None:
        """导入已提交时使用权威快照，重试不覆盖或重复导入旧 RT。@return None。"""
        self.ownership.detach(self.account())
        self.receipt = None
        self.fail = 'commit'
        with self.assertRaises(ConnectionError):
            self.ownership.associate(self.account(), 'bind', 7)
        count = sum(action == 'commit' for _, _, action in self.calls)
        self.ownership.resume(self.account())
        self.assertEqual(count, sum(action == 'commit' for _, _, action in self.calls))
        self.assertEqual(7, self.account()['cc2api_account_id'])
        self.assertEqual('gateway', self.ownership.state(1)['owner'])

    def test_retire_does_not_require_refresh_token_and_blocks_local_execution(self) -> None:
        """删除停用不依赖失效凭据，恢复需明确重新授权。@return None。"""
        (self.root / 'profiles/fixture/.credentials.json').unlink()
        self.ownership.retire(self.account())
        self.assertIsNone(self.account()['cc2api_account_id'])
        self.assertTrue(self.ownership.state(1)['retired'])
        with self.assertRaisesRegex(ValueError, '重新授权'):
            self.ownership.guard(self.account())
        self.ownership.guard(self.account(), 'login:fixture')

    def test_unknown_legacy_profile_requires_explicit_new_authorization(self) -> None:
        """来源冲突先拒绝；只有成功授权证明才能选择 authorize 交接。@return None。"""
        self.ownership.detach(self.account())
        self.remote_owner, self.receipt = None, None
        with closing(main.get_db()) as database, database:
            database.execute('DELETE FROM account_credential_ownerships')
        self.tokens['refresh_token'] = 'unrelated-remote-rt'
        with self.assertRaisesRegex(ValueError, '来源不能确认'):
            self.ownership.associate(self.account(), 'bind', 7)
        self.ownership.cancel_return(self.account())
        self.ownership.record_local_authorization(1)
        self.ownership.associate(self.account(), 'bind', 7)
        self.assertEqual('authorize', self.ownership.state(1)['input']['direction'])
        self.assertEqual('original-rt', self.tokens['refresh_token'])

    def test_unknown_local_refresh_survives_restart_and_requires_new_authorization(self) -> None:
        """刷新发送前的意图跨重启保持关闭，不能靠旧交接回执解除。@return None。"""
        self.ownership.detach(self.account())
        self.assertTrue(self.ownership.begin_local_refresh(1, 'oauth-refresh:fixture'))
        recovered = self.coordinator()
        with self.assertRaisesRegex(ValueError, '交接'):
            recovered.guard(self.account())
        with self.assertRaises(ValueError):
            recovered.finish_local_refresh(1, 'oauth-refresh:other')
        recovered.guard(self.account(), 'login:reauth')
        recovered.record_local_authorization(1)
        recovered.guard(self.account())
        self.assertFalse(recovered.state(1)['refresh_pending'])

    def test_authorization_uses_actual_node_material_instead_of_stale_local_home(self) -> None:
        """原授权证明核对当前Node RT，中央旧HOME保持原副本也能严格确认。:return: None。"""
        self.ownership.detach(self.account())
        self.ownership.begin_local_refresh(1,'original-node-refresh')
        fresh={**self.tokens,'access_token':'new-node-at','refresh_token':'new-node-rt'}
        self.ownership.mirror('fixture',fresh)
        self.ownership.read_material=Mock(return_value={key:fresh[key] for key in ('access_token','refresh_token','expires_at')})
        with patch.object(self.runtime,'_local_credentials',side_effect=AssertionError('不能读取中央旧HOME')):
            self.ownership.record_local_authorization(1,'2.1.293')
        self.assertFalse(self.ownership.state(1)['refresh_pending'])
        with closing(main.get_db()) as connection:
            proof=json.loads(connection.execute('SELECT record_json FROM local_credential_authorizations WHERE account_id=1').fetchone()[0])
        self.assertEqual(hashlib.sha256(b'new-node-rt').hexdigest(),proof['refresh_sha256'])
        self.assertNotIn('new-node-rt',json.dumps(proof))

    def test_node_material_failure_keeps_unknown_refresh_owner_isolated(self) -> None:
        """Node读取失败时原pending保持，授权证明不会退回中央旧RT。:return: None。"""
        self.ownership.detach(self.account())
        self.ownership.begin_local_refresh(1,'original-node-refresh')
        self.ownership.read_material=Mock(side_effect=ConnectionError('合成Node失联'))
        with patch.object(self.runtime,'_local_credentials',side_effect=AssertionError('不能降级中央副本')):
            with self.assertRaises(ConnectionError):
                self.ownership.record_local_authorization(1,'2.1.293')
        self.assertTrue(self.ownership.state(1)['refresh_pending'])

    def test_independent_login_with_unknown_cli_clears_proof_without_blocking_save(self) -> None:
        """独立登录无需同步设备证明，旧证明不能用于后续关联。@return None。"""
        self.ownership.detach(self.account())
        with closing(main.get_db()) as database, database:
            database.execute('DELETE FROM account_credential_ownerships')
        self.ownership.record_local_authorization(1, '2.1.293')
        self.ownership.record_local_authorization(1, '9.9.9')
        profile = main._read_bench_profile_identity('fixture')
        self.assertIsNone(self.ownership._authorized_profile(self.account(), profile))
        self.assertEqual(set(), self.ownership.authorized_targets([self.remote]))
        self.ownership.guard(self.account())

    def test_unknown_cli_does_not_clear_managed_refresh_pending(self) -> None:
        """受管恢复仍需核验身份，不能用独立登录兼容分支解除维护。@return None。"""
        self.ownership.detach(self.account())
        self.ownership.begin_local_refresh(1, 'oauth-refresh:fixture')
        with self.assertRaisesRegex(ValueError, '尚未验证'):
            self.ownership.record_local_authorization(1, '9.9.9')
        self.assertTrue(self.ownership.state(1)['refresh_pending'])
        with self.assertRaises(ValueError):
            self.ownership.guard(self.account())

    def test_local_authorization_and_binding_use_frozen_login_version(self) -> None:
        """默认版本变化后仍按本次登录版本验证原设备和授权。@return None。"""
        self.ownership.detach(self.account())
        self.remote_owner, self.receipt = None, None
        with closing(main.get_db()) as database, database:
            database.execute('DELETE FROM account_credential_ownerships')
        self.tokens['refresh_token'] = 'unrelated-remote-rt'
        identity = self.ownership.read_identity
        self.ownership.read_identity = Mock(side_effect=lambda account, version=None: identity(account, version or '9.9.9'))
        self.ownership.record_local_authorization(1, '2.1.293')
        self.ownership.identity = Mock(side_effect=AssertionError('不能重新读取默认版本'))
        self.ownership.associate(self.account(), 'bind', 7)
        self.assertEqual('authorize', self.ownership.state(1)['input']['direction'])
        self.assertTrue(all(call.args[1] == '2.1.293' for call in self.ownership.read_identity.call_args_list))

    def test_detach_persistence_boundaries_resume_without_rollback(self) -> None:
        """各持久化边界写后失败均按实际回执恢复，不回滚 RT。@return None。"""
        for boundary in ('prepare', 'mirror', 'binding', 'publish', 'commit', 'ready'):
            with self.subTest(boundary=boundary):
                fixture = CredentialOwnershipTests()
                fixture.setUp()
                try:
                    owner, runtime = fixture.ownership, fixture.runtime
                    if boundary in ('prepare', 'commit'):
                        fixture.fail = boundary
                    else:
                        target = runtime if boundary == 'publish' else owner
                        method = {'mirror': 'mirror', 'binding': '_save_binding', 'publish': 'sync_credentials', 'ready': '_save'}[boundary]
                        original = getattr(target, method)
                        fired = False

                        def fail_after(*args, **kwargs):
                            nonlocal fired
                            result = original(*args, **kwargs)
                            if not fired and (boundary != 'ready' or args[0].get('phase') == 'ready'):
                                fired = True
                                raise OSError('合成写后失败')
                            return result

                        setattr(target, method, fail_after)
                    with self.assertRaises((OSError, ConnectionError)):
                        owner.detach(fixture.account())
                    if owner.state(1)['phase'] != 'ready':
                        with self.assertRaises(ValueError):
                            owner.guard(fixture.account())
                        fixture.coordinator().resume(fixture.account())
                    self.assertIsNone(fixture.account()['cc2api_account_id'])
                    self.assertEqual('local', owner.state(1)['owner'])
                    self.assertEqual('original-rt', json.loads((fixture.home / '.claude/.credentials.json').read_text())['claudeAiOauth']['refreshToken'])
                finally:
                    fixture.doCleanups()

    def test_corrupt_ownership_is_visible_and_blocks_only_its_account(self) -> None:
        """坏归属不能降级为本地管理，列表仍可显示其他账号。@return None。"""
        self.ownership.detach(self.account())
        with closing(main.get_db()) as database, database:
            database.execute("UPDATE account_credential_ownerships SET record_json='{}' WHERE account_id=1")
        with self.assertRaisesRegex(ValueError, '记录损坏'):
            self.ownership.guard(self.account())
        self.assertEqual('unknown', self.ownership.summaries()[1]['owner'])
        self.ownership.guard({'id': 2, 'cc2api_account_id': None})

    def test_legacy_attach_never_uses_stale_profile_as_source_proof(self) -> None:
        """HOME 已轮换而 profile 尚旧时，不能拿旧 RT 与远端匹配并回滚 HOME。@return None。"""
        self.ownership.detach(self.account())
        with closing(main.get_db()) as database, database:
            database.execute('DELETE FROM account_credential_ownerships')
        self.remote_owner, self.receipt = None, None
        atomic_json(self.home / '.claude/.credentials.json', {'claudeAiOauth': {
            'accessToken': 'home-current-at', 'refreshToken': 'home-current-rt', 'expiresAt': self.tokens['expires_at']}})
        with self.assertRaisesRegex(ValueError, '来源不能确认'):
            self.ownership.associate(self.account(), 'bind', 7)
        self.assertEqual('original-rt', self.tokens['refresh_token'])
        self.assertEqual('home-current-rt', json.loads((self.home / '.claude/.credentials.json').read_text())['claudeAiOauth']['refreshToken'])
        self.assertIsNone(self.account()['cc2api_account_id'])

    def test_committed_return_followed_by_unknown_gateway_refresh_keeps_reauthorization_reachable(self) -> None:
        """确认迟到时保留已提交绑定，将新刷新未知转成可重新授权的维护。@return None。"""
        self.ownership.detach(self.account())
        self.receipt = None
        self.ownership.associate(self.account(), 'bind', 7)
        record = self.ownership.state(1)
        record.update(phase='handoff', stage='mirrored')
        self.ownership._save(record)
        self.remote_owner['phase'] = 'reconcile'
        self.ownership.resume(self.account())
        self.assertEqual(7, self.account()['cc2api_account_id'])
        self.assertTrue(self.ownership.state(1)['gateway_refresh_pending'])
        with self.assertRaises(ValueError):
            self.ownership.guard(self.account())
        self.receipt = None
        self.ownership.begin_reauth(self.account(), 'recovery')
        self.assertEqual('reauth', self.ownership.state(1)['phase'])

    def test_close_reauth_recovers_after_prepare_503_during_inflight_refresh(self) -> None:
        """begin_reauth 撞上在途刷新被网关 503 拒绝（无回执）后，刷新结束经环境对账可幂等收口回原归属。"""
        from unittest.mock import patch

        self._enter_static_gateway_reconcile()
        for final_remote_phase, expect_pending in (('ready', False), ('reconcile', True)):
            if self.ownership.state(1)['phase'] == 'ready':
                self.remote_owner['phase'] = 'reconcile'
                self.ownership.observe_gateway_failure(self.account())
            self.receipt = None
            original_request = self._request
            reject_prepare = {'active': True}

            def busy_then_ready(method, path, payload=None, *, timeout=None):
                if path.endswith('/oauth-ownership') and method == 'POST':
                    action = (payload or {}).get('action')
                    if action == 'prepare' and reject_prepare['active']:
                        raise ConnectionError('cc2api 请求失败：账号当前正在执行 OAuth 刷新，请等待收口后再发起重授权')
                    if action == 'status' and self.receipt is None:
                        return {'protocol': 1, 'ownership': dict(self.remote_owner), 'receipt': None, 'credentials': None}
                    if action == 'prepare' and self.receipt is None:
                        self.remote_owner = {
                            **self.remote_owner,
                            'operation_id': payload['operation_id'],
                            'generation': payload['operation_id'],
                            'phase': 'reauth',
                        }
                        self.receipt = {
                            'operation_id': payload['operation_id'],
                            'identity': payload['identity'],
                            'account_id': 7,
                            'generation': payload['operation_id'],
                            'source_owner': 'gateway',
                            'source_phase': final_remote_phase,
                            'stage': 'prepared',
                        }
                        return {'protocol': 1, 'ownership': dict(self.remote_owner), 'receipt': dict(self.receipt), 'credentials': None}
                    if action == 'cancel' and self.receipt and self.receipt['stage'] == 'prepared':
                        self.receipt['stage'] = 'cancelled'
                        self.remote_owner['phase'] = self.receipt['source_phase']
                        return {'protocol': 1, 'ownership': dict(self.remote_owner), 'receipt': dict(self.receipt), 'credentials': None}
                return original_request(method, path, payload, timeout=timeout)

            with patch.object(self.gateway, '_request', side_effect=busy_then_ready):
                # 1. begin_reauth 本地已落库 reauth，但网关因刷新锁忙返 503，网关尚无回执。
                with self.assertRaises(ConnectionError):
                    self.ownership.begin_reauth(self.account(), 'sid-busy-' + final_remote_phase)
                self.assertEqual('reauth', self.ownership.state(1)['phase'])
                self.assertIsNone(self.receipt)

                # 2. 刷新仍在途时环境对账仍受锁忙保护，保留 reauth 待办。
                with self.assertRaises(ConnectionError):
                    self.ownership.close_reauth(1)
                self.assertEqual('reauth', self.ownership.state(1)['phase'])

                # 3. 模拟普通刷新收口（恢复 ready 或留 reconcile）后再次执行 close_reauth，幂等 prepare->cancel 收口。
                reject_prepare['active'] = False
                self.remote_owner['phase'] = final_remote_phase
                self.ownership.close_reauth(1)
                settled = self.ownership.state(1)
                self.assertEqual(final_remote_phase, settled['phase'])
                self.assertEqual(expect_pending, bool(settled.get('gateway_refresh_pending')))
                self.assertEqual('ready', settled['stage'])
                self.assertEqual('cancelled', self.receipt['stage'])

    def _enter_static_gateway_reconcile(self) -> dict:
        """把测试账号置为标准的静态网关刷新待确认 reconcile 态。@return 归属记录。"""
        self.ownership.detach(self.account())
        self.receipt = None
        self.ownership.associate(self.account(), 'bind', 7)
        self.remote_owner['phase'] = 'reconcile'
        self.ownership.observe_gateway_failure(self.account())
        state = self.ownership.state(1)
        self.assertEqual('reconcile', state['phase'])
        self.assertTrue(state['gateway_refresh_pending'])
        return state

    def test_recover_gateway_refresh_outcomes_idempotency_and_no_implicit_refresh(self) -> None:
        """覆盖 recovered/already_ready/permanent/before_send/uncertain 与 summaries 暴露，严禁隐式刷票或触发远端交接。"""
        self.gateway.resolve_credentials.reset_mock()
        sync_bound = Mock()
        self.ownership.sync_bound = sync_bound

        # 1. summaries() 暴露 gateway_refresh_pending，recovered 正常收敛至 ready 且不调用 resolve_credentials/sync_bound。
        state = self._enter_static_gateway_reconcile()
        self.assertTrue(self.ownership.summaries()[1]['gateway_refresh_pending'])
        seen_leases: list[str] = []

        def on_recovered(payload, timeout):
            self.assertEqual(90.0, timeout)
            self.assertEqual(state['generation'], payload['expected_generation'])
            lease = payload['recovery_lease']
            seen_leases.append(lease)
            # 恢复进行中，正确 lease 可通过 active_refresh_recovery_source 与 guard，错误/跨账号 lease 均拒绝。
            source = self.ownership.active_refresh_recovery_source(1, 7, lease)
            self.assertIsNotNone(source)
            self.ownership.guard(self.account(), source)
            self.assertIsNone(self.ownership.active_refresh_recovery_source(1, 99, lease))
            self.assertIsNone(self.ownership.active_refresh_recovery_source(2, 7, lease))
            self.assertIsNone(self.ownership.active_refresh_recovery_source(1, 7, '0' * 32))
            with self.assertRaises(ValueError):
                self.ownership.guard(self.account(), 'gateway-refresh-recover:7:' + '0' * 32)
            with self.assertRaises(ValueError):
                self.ownership.guard(self.account())
            self.remote_owner['phase'] = 'ready'
            return {
                'protocol': 1,
                'outcome': 'recovered',
                'unlocked': True,
                'refreshed': True,
                'ownership': dict(self.remote_owner),
                'oauth_refresh_pending': False,
                'message': '已解锁并刷新出新凭据',
            }

        self.recover_handler = on_recovered
        result = self.ownership.recover_gateway_refresh(self.account())
        self.assertTrue(result['ok'])
        self.assertEqual('recovered', result['outcome'])
        self.assertEqual('ready', self.ownership.state(1)['phase'])
        self.assertFalse(self.ownership.state(1)['gateway_refresh_pending'])
        self.assertFalse(self.ownership.summaries()[1]['gateway_refresh_pending'])
        # 退出后内存 lease 立即失效。
        self.assertIsNone(self.ownership.active_refresh_recovery_source(1, 7, seen_leases[0]))
        self.gateway.resolve_credentials.assert_not_called()
        sync_bound.assert_not_called()

        # 2. already_ready 幂等自愈（即使 AT 已过期也不得调 resolve_credentials 或 sync_bound）。
        self.tokens['expires_at'] = int(time.time() * 1000) - 60_000
        self.remote_owner['phase'] = 'reconcile'
        self.ownership.observe_gateway_failure(self.account())
        self.assertTrue(self.ownership.state(1)['gateway_refresh_pending'])
        self.remote_owner['phase'] = 'ready'
        self.recover_handler = lambda payload, timeout: {
            'protocol': 1,
            'outcome': 'already_ready',
            'unlocked': True,
            'refreshed': False,
            'ownership': dict(self.remote_owner),
            'oauth_refresh_pending': False,
            'message': '凭据归属已就绪',
        }
        already = self.ownership.recover_gateway_refresh(self.account())
        self.assertTrue(already['ok'])
        self.assertEqual('already_ready', already['outcome'])
        self.assertEqual('ready', self.ownership.state(1)['phase'])
        self.assertFalse(self.ownership.state(1)['gateway_refresh_pending'])
        self.gateway.resolve_credentials.assert_not_called()
        sync_bound.assert_not_called()

        # 3. 本地原为 gateway/ready，但网关返回 before_send / uncertain -> 本地同步切为 reconcile + gateway_refresh_pending=True。
        for outcome in ('before_send', 'uncertain'):
            self.remote_owner['phase'] = 'reconcile'
            self.recover_handler = lambda payload, timeout, o=outcome: {
                'protocol': 1,
                'outcome': o,
                'unlocked': False,
                'refreshed': False,
                'ownership': dict(self.remote_owner),
                'oauth_refresh_pending': True,
                'message': '仍保持锁定',
            }
            resp = self.ownership.recover_gateway_refresh(self.account())
            self.assertFalse(resp['ok'])
            self.assertEqual(outcome, resp['outcome'])
            self.assertEqual('reconcile', self.ownership.state(1)['phase'])
            self.assertTrue(self.ownership.state(1)['gateway_refresh_pending'])

        # 4. permanent_credential_error 清除 gateway_refresh_pending 使双端状态一致便于重授。
        self.remote_owner['phase'] = 'ready'
        self.recover_handler = lambda payload, timeout: {
            'protocol': 1,
            'outcome': 'permanent_credential_error',
            'unlocked': True,
            'refreshed': False,
            'ownership': dict(self.remote_owner),
            'oauth_refresh_pending': False,
            'message': '旧 RT 已失效',
        }
        perm = self.ownership.recover_gateway_refresh(self.account())
        self.assertFalse(perm['ok'])
        self.assertEqual('permanent_credential_error', perm['outcome'])
        self.assertEqual('ready', self.ownership.state(1)['phase'])
        self.assertFalse(self.ownership.state(1)['gateway_refresh_pending'])

    def test_recover_gateway_refresh_rejects_ineligible_states_and_route_guards(self) -> None:
        """严格拒绝 local/handoff/reauth/refresh_pending/retired/坏记录/未绑定，并验证路由与服务令牌正则。"""
        from fastapi import HTTPException
        from unittest.mock import patch

        # 1. local 归属拒绝。
        self.ownership.detach(self.account())
        with self.assertRaises(ValueError):
            self.ownership.recover_gateway_refresh(self.account())

        # 2. 活跃 handoff / reauth / refresh_pending / retired 均拒绝。
        self.receipt = None
        self.ownership.associate(self.account(), 'bind', 7)
        for patch_fields in (
            {'phase': 'handoff', 'stage': 'prepared'},
            {'phase': 'reauth', 'stage': 'prepared'},
            {'phase': 'reconcile', 'stage': 'ready', 'refresh_pending': True, 'gateway_refresh_pending': False},
            {'phase': 'reconcile', 'stage': 'ready', 'gateway_refresh_pending': True, 'retired': True},
        ):
            record = self.ownership.state(1)
            backup = dict(record)
            record.update(patch_fields)
            self.ownership._save(record)
            with self.assertRaises(ValueError, msg=str(patch_fields)):
                self.ownership.recover_gateway_refresh(self.account())
            self.ownership._save(backup)

        # 3. 路由测试：无效 gateway_id -> 400；未绑定账号 -> 409；复用 UPDATE_GATE.continuing() 放行已受理请求。
        with patch.object(main, 'credential_ownership', self.ownership):
            with self.assertRaises(HTTPException) as bad_id:
                main.gateway_account_recover_refresh(0)
            self.assertEqual(400, bad_id.exception.status_code)

            with self.assertRaises(HTTPException) as unbound:
                main.gateway_account_recover_refresh(999)
            self.assertEqual(409, unbound.exception.status_code)

            self.remote_owner['phase'] = 'ready'
            self.recover_handler = lambda payload, timeout: {
                'protocol': 1,
                'outcome': 'already_ready',
                'unlocked': True,
                'refreshed': False,
                'ownership': dict(self.remote_owner),
                'oauth_refresh_pending': False,
                'message': 'ok',
            }
            with patch.object(main.UPDATE_GATE, 'continuing', return_value=True), \
                    patch.object(main.UPDATE_GATE, 'admission', side_effect=AssertionError('不应重复申请准入')):
                routed = main.gateway_account_recover_refresh(7)
            self.assertEqual('already_ready', routed['outcome'])

            # 并发双击非阻塞拒绝：持有 _oauth_owner_lock 时立即返 409，绝不排队重放 RT。
            owner_lock = main._oauth_owner_lock(self.account()['name'])
            self.assertTrue(owner_lock.acquire(blocking=False))
            try:
                with patch.object(main.UPDATE_GATE, 'continuing', return_value=True):
                    with self.assertRaises(HTTPException) as busy:
                        main.gateway_account_recover_refresh(7)
                self.assertEqual(409, busy.exception.status_code)
            finally:
                owner_lock.release()

        # 4. 校验 Cc2ApiClient._request 携带 x-v3-service-token 覆盖 recover-refresh。
        captured_headers = {}

        class _FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _limit=None):
                return b'{"protocol":1,"outcome":"already_ready"}'

        def fake_urlopen(req, timeout=None):
            captured_headers.update({k.lower(): v for k, v in req.header_items()})
            return _FakeResponse()

        client = main.Cc2ApiClient('http://127.0.0.1:5674', 'admin-secret', 15.0)
        with patch.dict(os.environ, {'V3_INTERNAL_TOKEN': 'v3-internal-secret-token-value'}), \
                patch.object(main.urllib.request, 'urlopen', side_effect=fake_urlopen):
            client._request('POST', '/admin/accounts/30/oauth-credentials/recover-refresh', {}, timeout=90.0)
        self.assertEqual('v3-internal-secret-token-value', captured_headers.get('x-v3-service-token'))

    def test_v3_transport_passes_recovery_lease_to_local_and_ssh_guards(self) -> None:
        """经真实 FastAPI 请求头入口与真实 AccountRuntime.existing_transport/guard 验证 x-v3-recovery-lease 隔离。"""
        from fastapi import HTTPException
        from fastapi.testclient import TestClient
        from unittest.mock import patch

        self._enter_static_gateway_reconcile()
        lease = 'a' * 32
        with self.ownership._refresh_recovery_lock:
            self.ownership._active_refresh_recoveries[1] = (7, lease)
        try:
            # 1. 真实 AccountRuntime.existing_transport 走真实 CredentialOwnership.guard：
            #    先将环境置为 ready + ISOLATION_VERSION 确保真正到达 guard()；无租约/错租约抛 ValueError，匹配活跃租约放行。
            with closing(main.get_db()) as database, database:
                database.execute(
                    "UPDATE account_environments SET state='ready', isolation_version=? WHERE account_id=1",
                    (main.account_runtime_mod.ISOLATION_VERSION if hasattr(main, 'account_runtime_mod') else 2,),
                )
            self.runtime.credential_ownership = self.ownership
            with self.assertRaisesRegex(ValueError, '交接、重授权或需要对账'):
                self.runtime.existing_transport(self.account())
            with self.assertRaisesRegex(ValueError, '交接、重授权或需要对账'):
                self.runtime.existing_transport(
                    self.account(), ownership_source='gateway-refresh-recover:7:' + 'b' * 32
                )
            # 合法活跃租约越过 guard()，继续推进到后续容器角色查询。
            with self.assertRaisesRegex(ValueError, '账号隔离角色尚未登记'):
                self.runtime.existing_transport(
                    self.account(), ownership_source=f'gateway-refresh-recover:7:{lease}'
                )

            # 2. 真实 FastAPI HTTP 路由解析 x-v3-recovery-lease 请求头（本地 wake=true 路径与 SSH 路径）。
            mock_runtime = Mock()
            mock_runtime.gateway = self.gateway
            mock_runtime.transport.return_value = {'endpoint': 'http://127.0.0.1:9000', 'account_id': 7}
            mock_cluster = Mock()
            mock_cluster.store.assignment.return_value = {'kind': 'local'}

            with patch.dict(os.environ, {'V3_INTERNAL_TOKEN': 'test-v3-internal-token-1234567890'}), \
                    patch.object(main, 'account_runtime', mock_runtime), \
                    patch.object(main, 'credential_ownership', self.ownership), \
                    patch.object(main, 'cluster_service', mock_cluster), \
                    patch.object(main, '_transport_install_blocked', return_value=False), \
                    patch.object(main, 'effective_claude_code_version', return_value='2.1.354'):
                client = TestClient(main.app)
                resp = client.get(
                    '/internal/v3/transport/7?wake=true',
                    headers={
                        'Authorization': 'Bearer test-v3-internal-token-1234567890',
                        'x-v3-recovery-lease': lease,
                    },
                )
                self.assertEqual(200, resp.status_code, resp.text)
                _, kwargs = mock_runtime.transport.call_args
                self.assertEqual(f'gateway-refresh-recover:7:{lease}', kwargs['ownership_source'])

                # SSH 路径经真实 HTTP 请求头：正确 lease 放行 guard，错误 lease 返回 503。
                mock_cluster.store.assignment.return_value = {'kind': 'ssh'}
                mock_cluster.prepare_remote.return_value = {'endpoint': 'http://127.0.0.1:9001', 'account_id': 7}
                with patch.object(main, 'cc2api_client', self.gateway), \
                        patch.object(main, '_quota_identity', return_value='q'):
                    ok_ssh = client.get(
                        '/internal/v3/transport/7?wake=true',
                        headers={
                            'Authorization': 'Bearer test-v3-internal-token-1234567890',
                            'x-v3-recovery-lease': lease,
                        },
                    )
                    self.assertEqual(200, ok_ssh.status_code, ok_ssh.text)
                    bad_ssh = client.get(
                        '/internal/v3/transport/7?wake=true',
                        headers={
                            'Authorization': 'Bearer test-v3-internal-token-1234567890',
                            'x-v3-recovery-lease': 'b' * 32,
                        },
                    )
                    self.assertEqual(503, bad_ssh.status_code)
                    with self.assertRaises(HTTPException) as rejected:
                        main.v3_transport(7, wake=True, recovery_lease='b' * 32)
                    self.assertEqual(503, rejected.exception.status_code)
        finally:
            with self.ownership._refresh_recovery_lock:
                self.ownership._active_refresh_recoveries.pop(1, None)


if __name__ == '__main__':
    unittest.main()
