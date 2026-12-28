"""固定环境状态及故障收口测试，不使用真实账号或 Docker daemon。"""
import json
import io
import uuid
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from content_capture_settings import read_settings as read_content_capture, set_settings as set_content_capture

from docker import APIClient
from docker.types import Mount

from account_runtime import AccountRuntime, RuntimeBusy, atomic_json, derive_v3_fingerprint, locale_for_timezone
from account_isolation import ROLE_COLUMNS, role_labels, tui_host_memory
from resource_budget import isolated_account_limits
from system_profile import (COMPUTER_PROFILE_LABEL, COMPUTER_PROFILE_PROBE, DMI_DIRECTORIES,
    SYSTEM_PROFILE_LABEL, SYSTEM_PROFILE_PROBE, generate_computer_profile, generate_system_profile)
from physical_features import FEATURE_LABELS, physical_features_summary
from native_sender import NativePreparationBlocked
from native_kernel_upgrade import validate_records
from project_library import digest_json
from tui_direct_admin import update_binding
from tui_direct_selection import DIRECT_ACCOUNT_PATH, DIRECT_DIRECTORY
from tui_managed_policy import (DEFAULT_DIRECT_LABEL, DEFAULT_POLICY_DIRECTORY,
                                MANAGED_MARKETPLACE_PATH, MANAGED_SETTINGS_PATH,
                                POLICY_DIRECTORY, managed_policy)
import main


class AccountRuntimeTests(unittest.TestCase):
    """验证不可变身份、旧代回调和排空失败的安全边界。"""

    def setUp(self) -> None:
        """创建独立数据目录及合成 SQLite。@return None。"""
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

        def database():
            """返回带行对象的独立测试连接。"""
            connection = sqlite3.connect(self.root / "test.sqlite")
            connection.row_factory = sqlite3.Row
            return connection

        self.database = database
        with database() as connection:
            connection.execute("CREATE TABLE accounts(id INTEGER PRIMARY KEY, name TEXT, cc2api_account_id INTEGER, enabled INTEGER DEFAULT 1, deleted_at REAL)")
            connection.execute("CREATE TABLE app_settings(key TEXT PRIMARY KEY, value TEXT)")
            connection.execute("INSERT INTO accounts(id,name,cc2api_account_id) VALUES(1,'synthetic',7)")
        self.client = Mock()
        self.client.images.get.return_value.attrs = {'Config': {'Labels': {}}}
        self.client.containers.list.return_value = []
        self.gateway = Mock()
        self.fingerprint = Mock(return_value={"profile_version": 2, "hostname": "fixed", "machine_id": "a" * 32,
            "mac": "02:00:00:00:00:01", "tz": "UTC", "lang": "en_US.UTF-8"})
        environment = patch.dict(os.environ, {"V3_DEPLOYMENT_ID": "test", "V3_ACCOUNT_IMAGE": "v3-test",
            "V3_NETWORK": "vibebench-v3-test", "V3_MAX_ACTIVE_ACCOUNTS": "1",
            "V3_ACCOUNT_MEMORY": "4g", "V3_ACCOUNT_SWAP": "0"})
        environment.start()
        self.addCleanup(environment.stop)
        self.runtime = AccountRuntime(self.client, self.root, self.root, database, self.fingerprint, self.gateway)
        self.addCleanup(self.runtime.heartbeat_pool.shutdown)

    def test_restore_persistent_execution_keeps_source_process_and_original_lease_without_new_admission(self) -> None:
        """原私有登记可恢复停止定位，过期租约保持原截止，其他租约代次被拒绝。:return: None。"""
        row = self.runtime._row('synthetic', 1)
        row.update(generation=3, container_id='original-container')
        source = 'projects:' + 'a' * 32 + ':1'
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7}
        lease = {'owner': source, 'generation': 'original-lease', 'expires_at': 0, 'exclusive': False, 'shared_cli': True}
        process = {'schema': 1, 'source': source, 'pid': 123, 'started': 456, 'parent': 0, 'uid': 1000}
        original = {'row': row, 'account': account, 'source': source, 'lease': lease, 'shared_cli': True,
            'exclusive': False, 'exec': 'original-exec', 'handle': 'original-handle', 'process': process,
            'settings_override': 'runtime/jobs/original/settings.json'}
        self.runtime._save_execution(original)
        restored = self.runtime.restore_execution(row, account, source, lease, shared_cli=True)
        self.assertEqual(process, restored['process'])
        self.assertEqual(0, restored['lease']['expires_at'])
        self.assertEqual('original-exec', restored['exec'])
        self.assertEqual('runtime/jobs/original/settings.json', restored['settings_override'])
        with self.assertRaisesRegex(ValueError, '停止能力'):
            self.runtime.authorize_input(restored)
        self.assertIs(restored, self.runtime.restore_execution(row, account, source, lease, shared_cli=True))
        self.gateway._request.assert_not_called()
        with self.assertRaises(ValueError):
            self.runtime.restore_execution(row, account, source, {**lease, 'generation': 'other-lease'}, shared_cli=True)
        self.runtime._remove_job(restored)
        with self.assertRaisesRegex(ValueError, '租约'):
            self.runtime.restore_execution(row, account, source, {**lease, 'generation': 'other-lease'}, shared_cli=True)

    def test_restore_independent_execution_keeps_null_lease_and_only_stop_capability(self) -> None:
        """独立原作业按私有登记恢复停止能力，网关租约保持空。:return: None。"""
        row = self.runtime._row('synthetic', 1)
        row.update(generation=3, container_id='original-independent-container')
        source = 'projects:' + 'b' * 32 + ':1'
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': None}
        job = {'row': row, 'account': account, 'source': source, 'lease': None,
            'shared_cli': True, 'exclusive': False, 'exec': 'independent-exec'}
        self.runtime._save_execution(job)
        restored = self.runtime.restore_execution(row, account, source, None, shared_cli=True)
        self.assertIsNone(restored['lease'])
        self.assertEqual('independent-exec', restored['exec'])
        with self.assertRaisesRegex(ValueError, '停止能力'):
            self.runtime.authorize_input(restored)
        with self.assertRaises(ValueError):
            self.runtime.restore_execution(row, account, source, {'owner': source}, shared_cli=True)
        self.gateway._request.assert_not_called()

    def test_restore_private_review_retains_nonshared_identity_and_only_stop_capability(self) -> None:
        """绑定与独立评审恢复原私有定位，错Run登记拒绝恢复。:return: None。"""
        row=self.runtime._row('synthetic',1)
        row.update(generation=3,container_id='original-review-cli')
        run_id='a'*12
        source=f'run:{run_id}:0'
        for gateway_id in (7,None):
            with self.subTest(gateway_id=gateway_id):
                account={'id':1,'name':'synthetic','cc2api_account_id':gateway_id}
                lease=({'owner':source,'generation':'original-review-lease','expires_at':0,
                    'exclusive':False,'shared_cli':False} if gateway_id else None)
                original={'row':row,'account':account,'source':source,'lease':lease,'shared_cli':False,
                    'exclusive':False,'run_id':run_id,'execution_role':'project-review',
                    'private_relative':'project-review-private/original','review_intent':'b'*64,
                    'review_container_id':'original-private-container','resource_mode':'serial-v1'}
                self.runtime._save_execution(original)
                restored=self.runtime.restore_execution(row,account,source,lease,shared_cli=False)
                for key in ('private_relative','review_intent','review_container_id','resource_mode'):
                    self.assertEqual(original[key],restored[key])
                self.assertFalse(restored['shared_cli'])
                self.assertTrue(restored['recovery_only'])
                with self.assertRaisesRegex(ValueError,'停止能力'):
                    self.runtime.authorize_input(restored)
                self.runtime._remove_job(restored)
                self.runtime._save_execution({**original,'run_id':'c'*12})
                with self.assertRaisesRegex(ValueError,'执行登记'):
                    self.runtime.restore_execution(row,account,source,lease,shared_cli=False)
        self.gateway._request.assert_not_called()

    def test_restore_credential_refresh_keeps_original_exclusive_stop_capability(self) -> None:
        """仅具体独立OAuth维护可恢复独占作业，原令牌与进程组保持一致。:return: None。"""
        row=self.runtime._row('synthetic',1)
        row.update(generation=3,container_id='original-refresh-cli')
        account={'id':1,'name':'synthetic','cc2api_account_id':None}
        source='oauth-refresh:'+'d'*32
        original={'row':row,'account':account,'source':source,'lease':None,'shared_cli':False,
            'exclusive':True,'execution_role':'credential-refresh','handle':'original-refresh-handle','exec':'original-refresh-exec'}
        self.runtime._save_execution(original)
        with self.assertRaisesRegex(ValueError,'执行登记'):
            self.runtime.restore_execution(row,account,source,None,shared_cli=False)
        restored=self.runtime.restore_execution(row,account,source,None,shared_cli=False,credential_refresh=True)
        self.assertTrue(restored['exclusive'])
        self.assertTrue(restored['recovery_only'])
        self.assertEqual('original-refresh-exec',restored['exec'])
        self.assertEqual('original-refresh-handle',restored['handle'])
        with self.assertRaisesRegex(ValueError,'停止能力'):
            self.runtime.authorize_input(restored)
        with self.assertRaisesRegex(ValueError,'账号、来源'):
            self.runtime.restore_execution(row,account,'login:'+'d'*32,None,shared_cli=False,credential_refresh=True)
        self.gateway._request.assert_not_called()

    def test_restore_usage_preserves_nonexclusive_stop_only_mode(self) -> None:
        """原usage记录只能恢复停止能力，错用途或独占标记保持拒绝。:return: None。"""
        row=self.runtime._row('synthetic',1)
        row.update(generation=3,container_id='original-usage-cli')
        account={'id':1,'name':'synthetic','cc2api_account_id':None}
        source='quota:'+'d'*32
        original={'row':row,'account':account,'source':source,'lease':None,'shared_cli':False,
            'exclusive':False,'execution_role':'credential-usage','handle':'original-usage-handle','exec':'original-usage-exec'}
        self.runtime._save_execution(original)
        with self.assertRaisesRegex(ValueError,'执行登记'):
            self.runtime.restore_execution(row,account,source,None,shared_cli=False)
        restored=self.runtime.restore_execution(row,account,source,None,shared_cli=False,credential_usage=True)
        self.assertFalse(restored['exclusive'])
        self.assertTrue(restored['recovery_only'])
        self.assertEqual('original-usage-exec',restored['exec'])
        with self.assertRaisesRegex(ValueError,'停止能力'):
            self.runtime.authorize_input(restored)
        self.runtime._remove_job(restored)
        self.runtime._save_execution({**original,'exclusive':True})
        with self.assertRaisesRegex(ValueError,'执行登记'):
            self.runtime.restore_execution(row,account,source,None,shared_cli=False,credential_usage=True)
        with self.assertRaisesRegex(ValueError,'账号、来源'):
            self.runtime.restore_execution(row,account,'oauth-refresh:'+'d'*32,None,shared_cli=False,credential_usage=True)
        self.gateway._request.assert_not_called()

    def test_credential_claim_crash_restores_only_unstarted_original_scope(self) -> None:
        """原维护在claim后崩溃时可停止，已有exec而缺角色的记录继续拒绝。:return: None。"""
        row=self.runtime._row('synthetic',1)
        row.update(generation=3,container_id='original-maintenance-cli')
        account={'id':1,'name':'synthetic','cc2api_account_id':None}
        for kind,exclusive in (('oauth-refresh',True),('quota',False)):
            source=kind+':'+'d'*32
            original={'row':row,'account':account,'source':source,'lease':None,'shared_cli':False,
                'exclusive':exclusive,'exec':None}
            self.runtime._save_execution(original)
            options={'credential_refresh':exclusive,'credential_usage':not exclusive}
            restored=self.runtime.restore_execution(row,account,source,None,shared_cli=False,**options)
            self.assertTrue(restored['recovery_only'])
            self.assertEqual(exclusive,restored['exclusive'])
            with self.assertRaisesRegex(ValueError,'停止能力'):
                self.runtime.authorize_input(restored)
            self.runtime._remove_job(restored)
            self.runtime._save_execution({**original,'exec':'ambiguous-existing-exec'})
            with self.assertRaisesRegex(ValueError,'执行登记'):
                self.runtime.restore_execution(row,account,source,None,shared_cli=False,**options)

    def test_restore_original_account_login_keeps_exact_tmux_and_stop_only_scope(self) -> None:
        """登录只能恢复原SID/socket/版本的独占停止能力，错tmux保持拒绝。:return: None。"""
        row=self.runtime._row('synthetic',1)
        row.update(generation=3,container_id='original-login-cli')
        account={'id':1,'name':'synthetic','cc2api_account_id':None}
        sid='a'*12
        source='login:'+sid
        original={'row':row,'account':account,'source':source,'lease':None,'shared_cli':False,'exclusive':True,
            'tmux':sid,'tmux_socket':'/tmp/v3-login-'+sid+'.sock','version':'2.1.303'}
        for role in (None,'account-login'):
            value={**original,**({'execution_role':role} if role is not None else {})}
            self.runtime._save_execution(value)
            with self.assertRaisesRegex(ValueError,'执行登记'):
                self.runtime.restore_execution(row,account,source,None,shared_cli=False)
            restored=self.runtime.restore_execution(row,account,source,None,shared_cli=False,account_login=True)
            self.assertTrue(restored['exclusive'])
            self.assertTrue(restored['recovery_only'])
            self.assertEqual(original['tmux_socket'],restored['tmux_socket'])
            with self.assertRaisesRegex(ValueError,'停止能力'):
                self.runtime.authorize_input(restored)
            self.runtime._remove_job(restored)
        self.runtime._save_execution({**original,'tmux':'b'*12})
        with self.assertRaisesRegex(ValueError,'执行登记'):
            self.runtime.restore_execution(row,account,source,None,shared_cli=False,account_login=True)
        self.gateway._request.assert_not_called()

    def test_restore_null_draft_auth_check_requires_explicit_recovery_and_preserves_no_tmux(self) -> None:
        """NULL草稿检查保留版本而无tmux，仅原明确恢复模式可取得停止能力。:return: None。"""
        row=self.runtime._row('draft_only')
        row.update(generation=3,container_id='original-null-login-cli')
        account={'id':None,'name':'draft_only','cc2api_account_id':None}
        source='login:'+'c'*12
        original={'row':row,'account':account,'source':source,'lease':None,'shared_cli':False,'exclusive':True,
            'version':'2.1.293','execution_role':'draft-login-recovery'}
        self.runtime._save_execution(original)
        with self.assertRaises(ValueError):
            self.runtime.restore_execution(row,account,source,None,shared_cli=False,account_login=True)
        restored=self.runtime.restore_execution(row,account,source,None,shared_cli=False,account_login=True,draft_login_recovery=True)
        self.assertTrue(restored['recovery_only'])
        self.assertEqual('2.1.293',restored['version'])
        self.assertIsNone(restored.get('tmux'))
        self.assertIsNone(restored.get('tmux_socket'))
        with self.assertRaises(ValueError):
            self.runtime.authorize_input(restored)
        self.runtime._remove_job(restored)
        for changes in ({'tmux':'c'*12},{'tmux_socket':'/tmp/v3-login-'+'c'*12+'.sock'},
                {'exec':'unexpected-exec'},{'version':'invalid'},{'execution_role':'account-login'}):
            self.runtime._save_execution({**original,**changes})
            with self.subTest(changes=changes),self.assertRaises(ValueError):
                self.runtime.restore_execution(row,account,source,None,shared_cli=False,account_login=True,draft_login_recovery=True)
        for changed in ({**account,'id':17},{**account,'cc2api_account_id':7}):
            with self.subTest(changed=changed),self.assertRaises(ValueError):
                self.runtime.restore_execution(row,changed,source,None,shared_cli=False,account_login=True,draft_login_recovery=True)
        self.gateway._request.assert_not_called()

    def test_restore_bound_login_requires_original_exclusive_gateway_lease(self) -> None:
        """绑定登录恢复严格保留原Gateway排他代次，恢复句柄只有停止能力。:return: None。"""
        row=self.runtime._row('synthetic',1)
        row.update(generation=3,container_id='original-bound-login-cli')
        account={'id':1,'name':'synthetic','cc2api_account_id':7}
        sid='a'*12
        source='login:'+sid
        lease={'owner':source,'generation':'original-bound-lease','expires_at':0,'exclusive':True,'shared_cli':False}
        original={'row':row,'account':account,'source':source,'lease':lease,'shared_cli':False,'exclusive':True,
            'tmux':sid,'tmux_socket':'/tmp/v3-login-'+sid+'.sock','version':'2.1.293','execution_role':'account-login'}
        self.runtime._save_execution(original)
        restored=self.runtime.restore_execution(row,account,source,lease,shared_cli=False,account_login=True)
        self.assertTrue(restored['recovery_only'])
        self.assertEqual(lease,restored['lease'])
        with self.assertRaisesRegex(ValueError,'停止能力'):
            self.runtime.authorize_input(restored)
        self.runtime._remove_job(restored)
        for changes in ({'exclusive':False},{'shared_cli':True},{'generation':'other-generation'}):
            with self.subTest(changes=changes),self.assertRaises(ValueError):
                self.runtime.restore_execution(row,account,source,{**lease,**changes},shared_cli=False,account_login=True)
        self.gateway._request.assert_not_called()

    def _scenario_python_fixture(self) -> SimpleNamespace:
        """准备最小冻结制品与容器替身，不访问网络或真实账号。@return 测试夹具。"""
        row = self.runtime._row("synthetic", 1)
        source = self.root / "library/environments/synthetic/wheels/synthetic.whl"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"synthetic-wheel")
        profile = {"python": "3.11.9", "requirements": ["synthetic==1.0"],
            "artifacts": [{"path": "wheels/synthetic.whl", "digest": "synthetic-digest"}]}
        library = SimpleNamespace(root=self.root / "library", environments={"synthetic": profile},
            projects={"synthetic": SimpleNamespace(manifest={"environment": "synthetic"})},
            _artifact_digest=Mock(return_value="synthetic-digest"))
        context = {"catalog_release_id": "frozen", "project_key": "synthetic",
            "scenario_instance_id": 11, "workspace_relative": "projects/synthetic-workspace"}
        self.runtime.project_iterations = SimpleNamespace(
            scenarios=SimpleNamespace(context=Mock(return_value=context)), _release=Mock(return_value=library))
        checksum = digest_json(profile)
        account_root = self.runtime._root(row)
        return SimpleNamespace(row=row, source=source, library=library, checksum=checksum,
            base=account_root / "cli/project-python" / checksum,
            marker=account_root / "runtime/project-python" / (checksum + ".json"),
            packages=account_root / "cli/project-python-sessions/11/lib/python3.11/site-packages",
            virtual_marker=account_root / "runtime/project-python-sessions/11.json",
            cli=Mock(exec_run=Mock(return_value=SimpleNamespace(exit_code=0, output=b"3.11.9\n"))),
            network=Mock())

    def test_remote_environment_is_excluded_from_local_recovery_and_files(self) -> None:
        """远程代次和停止状态不被本机恢复改变，本机文件访问保持拒绝。:return: None。"""
        row = self.runtime._row('synthetic', 1)
        self.runtime._update(row, state='ready', generation=3, container_id='remote-container')
        self.runtime.locality = lambda current: False
        self.runtime.reconcile()
        actual = self.runtime._row('synthetic', 1)
        self.assertEqual(('ready', 3, 'remote-container'),
            (actual['state'], actual['generation'], actual['container_id']))
        with self.assertRaises(RuntimeBusy):
            self.runtime._root(row)
        with self.assertRaises(RuntimeBusy):
            self.runtime._container(row)
        self.client.containers.get.assert_not_called()

    def test_background_binding_query_keeps_absent_and_sleeping_environments(self) -> None:
        """后台解析只读持久绑定，缺失或休眠时不创建角色。@return None。"""
        account = {"id": 1, "name": "synthetic", "cc2api_account_id": 7}
        with patch.object(self.runtime, "ensure", side_effect=AssertionError("禁止唤醒")), \
                patch("main.account_runtime", self.runtime), patch("main.get_db", self.database):
            self.assertIsNone(main.v3_transport(7, wake=False))
            row = self.runtime._row("synthetic", 1)
            self.runtime._update(row, state="stopped", isolation_version=2)
            self.assertIsNone(self.runtime.existing_transport(account))
        self.client.containers.run.assert_not_called()

    def test_capture_cleanup_starts_without_traffic_and_preserves_sleeping_state(self) -> None:
        """独立线程启动回收停止环境的过期日志，保持容器和状态。@return None。"""
        row = self.runtime._row('synthetic', 1)
        directory = self.runtime._root(row) / 'flows/api/cc-prepared'
        directory.mkdir(parents=True)
        attempt = '11111111-1111-4111-8111-111111111111'
        path = directory / (attempt + '.json')
        path.write_text(json.dumps({'schema_version': 1, 'stage': 'cc_prepared', 'account_id': 7,
            'attempt_id': attempt, 'captured_at_ms': int((time.time() - 8 * 86400) * 1000)}))
        with patch.object(self.runtime, 'ensure', side_effect=AssertionError('禁止唤醒')):
            self.runtime.capture_cleanup.start()
            try:
                deadline = time.monotonic() + 3
                while path.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertFalse(path.exists())
            finally:
                self.runtime.stopping.set()
                self.runtime.capture_cleanup.join(timeout=3)
        self.assertFalse(self.runtime.capture_cleanup.is_alive())
        self.assertEqual(self.runtime.capture_cleanup_health['deleted'], 1)
        with self.database() as connection:
            self.assertEqual(connection.execute('SELECT state FROM account_environments').fetchone()['state'], 'stopped')
        self.client.containers.run.assert_not_called()

    def test_capture_cleanup_resumes_bounded_cursor_and_recovers_failures(self) -> None:
        """大目录按批次继续，故障后下一周期恢复且临时文件保留。@return None。"""
        row = self.runtime._row('synthetic', 1)
        directory = self.runtime._root(row) / 'flows/api/cc-prepared'
        directory.mkdir(parents=True)
        for index in range(514):
            (directory / f'{index}.tmp').write_text('在写入或遗留临时文件')
        with patch.object(self.runtime, '_capture_cleanup_steps', side_effect=OSError('合成目录故障')):
            self.runtime._capture_cleanup_cycle()
        self.assertEqual(self.runtime.capture_cleanup_health['failed'], 1)
        self.runtime._capture_cleanup_cycle()
        self.assertEqual(self.runtime.capture_cleanup_health['scanned'], 512)
        self.runtime._capture_cleanup_cycle()
        self.assertEqual(self.runtime.capture_cleanup_health['scanned'], 514)
        self.assertIsNone(self.runtime._capture_cleanup_cursor)
        self.assertEqual(len(list(directory.iterdir())), 514)

    def test_background_binding_validates_running_generation_and_owner(self) -> None:
        """运行绑定必须匹配账号及代次，旧实例明确拒绝。@return None。"""
        account = {"id": 1, "name": "synthetic", "cc2api_account_id": 7}
        row = self.runtime._row("synthetic", 1)
        self.runtime._update(row, state="ready", isolation_version=2, generation=3)
        binding = {"account_id": 7, "environment_id": row["environment_id"], "generation": 3,
            "release_id": self.runtime.release_id, "endpoint": "http://synthetic:8091", "secret": "synthetic-secret"}
        config = {"binding": binding, "proxy_url": ""}
        with patch("account_runtime.role_container", return_value=Mock(status="running")), \
                patch("account_runtime._read_json", return_value=config), \
                patch.object(self.runtime, "ensure", side_effect=AssertionError("禁止唤醒")):
            self.assertEqual(self.runtime.existing_transport(account), binding)
            binding["generation"] = 2
            with self.assertRaisesRegex(ValueError, "归属或配置"):
                self.runtime.existing_transport(account)

    def test_preparation_notifications_deduplicate_and_retry_failed_delivery(self) -> None:
        """按环境代次去重，失败通知保留下一次补偿机会。@return None。"""
        account = {"id": 1, "name": "synthetic", "cc2api_account_id": 7}
        row = {"environment_id": "a" * 32, "generation": 1, "state": "ready"}
        self.gateway._request.side_effect = RuntimeError("合成通知故障")
        self.runtime._notify_native_preparation(account, row)
        self.gateway._request.side_effect = None
        self.runtime._notify_native_preparation(account, row)
        self.runtime._notify_native_preparation(account, row)
        self.assertEqual(self.gateway._request.call_count, 2)
        row["generation"] = 2
        self.runtime._notify_native_preparation(account, row)
        self.assertEqual(self.gateway._request.call_count, 3)

    def test_native_readiness_snapshots_keep_binding_freshness_and_secrets_separate(self) -> None:
        """列表仅发一次批量读取，旧代次、过期值和秘密不会冒充当前热进程。@return None。"""
        row = self.runtime._row('synthetic', 1)
        row.update(state='ready', generation=3)
        account = {'cc2api_account_id': 7}
        checked = int(time.time() * 1000)
        value = {'account_id': 7, 'environment_id': row['environment_id'], 'generation': 3,
            'state': 'ready', 'pid': 123, 'idle_workers': 1, 'live_workers': 1,
            'checked_at_ms': checked, 'bearer': 'synthetic-secret', 'reason': 'arbitrary-secret'}
        self.gateway._request.return_value = [value]
        snapshots, read_error = self.runtime.native_preparation_snapshots()
        self.assertIsNone(read_error)
        self.gateway._request.assert_called_once_with('GET', '/admin/native-preparations', timeout=3)
        with patch('account_runtime._read_json', return_value={'native': {'binary_path': '/usr/local/bin/ccrb-runtime'}}), \
                patch.object(self.runtime, 'ensure', side_effect=AssertionError('禁止唤醒')):
            summary = self.runtime.native_preparation_summary(row, account, snapshots)
            self.assertEqual((summary['state'], summary['pid']), ('ready', 123))
            self.assertNotIn('bearer', summary)
            self.assertIsNone(summary['reason'])
            self.assertFalse(summary['adaptive_prewarm'])
            self.assertEqual(self.runtime.native_preparation_summary(row, account, {}, 'read_failed')['reason'], 'read_failed')
            self.assertEqual(self.runtime.native_preparation_summary(row, account, {})['reason'], 'snapshot_missing')
            value['kernel_generation'] = 'old-kernel-generation'
            self.assertEqual(self.runtime.native_preparation_summary(row, account, snapshots)['state'], 'unknown')
            value.pop('kernel_generation')
            value['generation'] = 2
            self.assertEqual(self.runtime.native_preparation_summary(row, account, snapshots)['state'], 'unknown')
            value.update(generation=3, checked_at_ms=checked - 46000)
            self.assertEqual(self.runtime.native_preparation_summary(row, account, snapshots)['reason'], 'check_expired')
            row['state'] = 'stopped'
            self.assertEqual(self.runtime.native_preparation_summary(row, account, snapshots)['state'], 'sleeping')
        with patch('account_runtime._read_json', return_value={'native': None}):
            self.assertIsNone(self.runtime.native_preparation_summary(row, account, snapshots))
        self.gateway._request.side_effect = OSError('合成故障')
        self.assertEqual(self.runtime.native_preparation_snapshots(), ({}, 'read_failed'))

    def test_native_selection_shows_pending_and_budget_failure_before_layout_exists(self) -> None:
        """旧布局显示真实目标及预算失败，所有读取保持零唤醒。@return None。"""
        row = self.runtime._row('synthetic', 1)
        row.update(state='stopped', generation=3)
        account = {'cc2api_account_id': 7}
        with patch('account_runtime._read_json', return_value={'native': None}), \
                patch.object(self.runtime, 'ensure', side_effect=AssertionError('禁止唤醒')):
            for status, reason in [('preparing', 'backend_pending'),
                    ('failed', 'native_sender_budget_missing'), ('failed', 'account_memory_insufficient')]:
                value = {'request_backend': 'native293', 'state': status, 'reason': reason,
                    'pid': 123, 'idle_workers': 1, 'bearer': 'synthetic-secret'}
                summary = self.runtime.native_preparation_summary(row, account, {7: value})
                self.assertEqual((status, reason), (summary['state'], summary['reason']))
                self.assertTrue(all(key not in summary for key in ('pid', 'idle_workers', 'bearer')))
            value.update(state='ready', reason='synthetic-secret')
            summary = self.runtime.native_preparation_summary(row, account, {7: value})
            self.assertEqual(('unprepared', 'backend_pending'), (summary['state'], summary['reason']))
            value['request_backend'] = 'legacy'
            self.assertIsNone(self.runtime.native_preparation_summary(row, account, {7: value}))

    def test_native_retry_checks_current_backend_and_uses_explicit_wake(self) -> None:
        """管理员重试核对目标并只入队，普通读取不唤醒。@return None。"""
        row = {'state': 'stopped'}
        account = {'cc2api_account_id': 7}
        client = Mock()
        client._request.side_effect = [{'request_backend': 'native293'}, {'queued': True}]
        with patch('main._content_capture_account', return_value=(row, account)), patch('main.cc2api_client', client):
            self.assertEqual({'queued': True}, main.v3_request_native_preparation('a' * 32))
            self.assertEqual(client._request.call_args_list, [call('GET', '/admin/runtime/accounts/7/config'),
                call('POST', '/admin/accounts/7/native-preparation?wake=true', {})])
            client.reset_mock()
            client._request.side_effect = [{'request_backend': 'legacy'}]
            with self.assertRaises(main.HTTPException) as error:
                main.v3_request_native_preparation('a' * 32)
            self.assertEqual(409, error.exception.status_code)
            self.assertEqual(1, client._request.call_count)

    def test_native_readiness_distinguishes_pending_checks_without_trusting_old_workers(self) -> None:
        """检查进度只用于展示，首次、旧代和过期快照均不泄露进程归属。@return None。"""
        row = self.runtime._row('synthetic', 1)
        row.update(state='ready', generation=3)
        account = {'cc2api_account_id': 7}
        current = {'environment_id': row['environment_id'], 'generation': 3, 'kernel_generation': 'current',
            'state': 'ready', 'checking': True, 'checked_at_ms': int(time.time() * 1000),
            'pid': 123, 'idle_workers': 1, 'live_workers': 1}
        cases = [
            ({'state': 'preparing', 'checking': True}, 'snapshot_pending', True),
            ({'state': 'preparing', 'checking': 'true'}, 'snapshot_pending', False),
            ({'state': 'failed', 'reason': 'preparation_failed'}, 'preparation_failed', False),
            ({**current, 'kernel_generation': None}, 'snapshot_pending', True),
            ({**current, 'generation': 2}, 'binding_unverified', True),
            ({**current, 'environment_id': 'other'}, 'binding_unverified', True),
            ({**current, 'kernel_generation': 'old'}, 'binding_unverified', True),
            ({**current, 'checked_at_ms': int(time.time() * 1000) - 46000}, 'check_expired', True),
        ]
        with patch('account_runtime._read_json', return_value={'native': {'binary_path': '/usr/local/bin/ccrb-runtime', 'kernel_generation': 'current'}}), \
                patch.object(self.runtime, 'ensure', side_effect=AssertionError('禁止唤醒')):
            for value, reason, checking in cases:
                with self.subTest(reason=reason, value=value):
                    summary = self.runtime.native_preparation_summary(row, account, {7: value})
                    self.assertEqual((summary['state'], summary['reason'], summary['checking']), ('unknown', reason, checking))
                    self.assertTrue(all(summary.get(key) is None for key in ('pid', 'idle_workers', 'live_workers')))
            summary = self.runtime.native_preparation_summary(row, account, {7: current})
            self.assertEqual((summary['state'], summary['pid'], summary['checking']), ('ready', 123, True))

    def test_native_readiness_ignores_retired_280_observations(self) -> None:
        """旧双版快照只能使用 293 的同代数据，即使 280 有可用 PID。@return None。"""
        row = self.runtime._row('synthetic', 1)
        row.update(state='ready', generation=3)
        current = {'source_version': '2.1.280', 'environment_id': row['environment_id'], 'generation': 3,
            'kernel_generation': '280-current', 'state': 'ready', 'checked_at_ms': int(time.time() * 1000),
            'pid': 280, 'idle_workers': 1, 'live_workers': 1}
        snapshot = {**current, 'source_version': '2.1.293', 'generation': 2, 'versions': {'2.1.280': current}}
        config = {'native': {'binary_path': '/usr/local/bin/ccrb-runtime', 'kernel_generation': '293-current', 'runtimes': {'2.1.280': {
            'binary_path': '/usr/local/bin/ccrb-runtime-280', 'kernel_generation': '280-current'}}}}
        with patch('account_runtime._read_json', return_value=config):
            result = self.runtime.native_preparation_summary(row, {'cc2api_account_id': 7}, {7: snapshot})
            self.assertEqual(result['reason'], 'binding_unverified')
            self.assertNotIn('versions', result)
            self.assertIsNone(result.get('pid'))
            snapshot.update(generation=3, kernel_generation='293-current', pid=293)
            result = self.runtime.native_preparation_summary(row, {'cc2api_account_id': 7}, {7: snapshot})
            self.assertEqual((result['state'], result['pid']), ('ready', 293))
            self.assertNotIn('versions', result)

    def test_native_readiness_preserves_only_known_maintenance_reasons(self) -> None:
        """平台维护与账号维护分别展示，任意原因保持白名单投影。@return None。"""
        row = self.runtime._row('synthetic', 1)
        row.update(state='ready', generation=3)
        account = {'cc2api_account_id': 7}
        with patch('account_runtime._read_json', return_value={'native': {'binary_path': '/usr/local/bin/ccrb-runtime', 'kernel_generation': 'current'}}):
            for reason, expected in [('system_maintenance', 'system_maintenance'),
                    ('maintenance', 'maintenance'), ('arbitrary-secret', 'maintenance'), (None, 'maintenance')]:
                with self.subTest(reason=reason):
                    value = {'state': 'maintenance', 'reason': reason, 'pid': 123, 'bearer': 'synthetic-secret'}
                    summary = self.runtime.native_preparation_summary(row, account, {7: value})
                    self.assertEqual(summary, {'state': 'maintenance', 'reason': expected})

    def test_cli_storage_failure_keeps_verified_private_version_available(self) -> None:
        """去重是可选优化，磁盘缓存故障不能使已验证安装的 CLI 登录失败。@return None。"""
        row = self.runtime._row('synthetic', 1)
        row['isolation_version'] = 2
        container = Mock(labels={'vibebench.isolation-version': '2'})
        network = Mock(exec_run=Mock(return_value=SimpleNamespace(exit_code=0)))
        self.runtime._cli_artifact_protocol = 2
        with patch.object(self.runtime, '_row_for_container', return_value=row), \
                patch.object(self.runtime, '_network_container', return_value=network), \
                patch('account_runtime.deduplicate_immutable_tree', side_effect=OSError('synthetic disk failure')) as share:
            self.runtime._ensure_version(container, '2.1.293')
        share.assert_called_once_with(self.runtime._root(row) / 'cli/2.1.293', minimum_bytes=1024**2,
            owner_uid=0, canonical_root=self.root / 'cli-artifacts')
        self.client.images.get.assert_not_called()

    def test_old_cli_install_protocol_never_shares_programs(self) -> None:
        """没有原子安装协议的旧镜像继续使用账号私有版本路径。@return None。"""
        row = self.runtime._row('synthetic', 1)
        row['isolation_version'] = 2
        container = Mock(labels={'vibebench.isolation-version': '2'})
        network = Mock(exec_run=Mock(return_value=SimpleNamespace(exit_code=0)))
        with patch.object(self.runtime, '_row_for_container', return_value=row), \
                patch.object(self.runtime, '_network_container', return_value=network), \
                patch('account_runtime.deduplicate_immutable_tree') as share:
            self.runtime._ensure_version(container, '2.1.293')
        share.assert_not_called()

    @unittest.skipUnless(os.geteuid() == 0, '共享程序缓存由 root 维护')
    def test_verified_cli_preparation_shares_programs_without_sharing_home(self) -> None:
        """实际准备入口复用两个账号的同字节程序，HOME 身份文件仍独立。@return None。"""
        self.runtime._cli_artifact_protocol = 2
        rows = [self.runtime._row('synthetic', 1), self.runtime._row('second-synthetic', None)]
        containers, programs, identities = [], [], []
        for index, row in enumerate(rows):
            row['isolation_version'] = 2
            root = self.runtime._root(row)
            program = root / 'cli/2.1.293/node_modules/vendor/program'
            program.parent.mkdir(parents=True)
            program.write_bytes(b'static-cli-program' * 65536)
            program.chmod(0o755)
            identity = root / 'home/.credentials.json'
            identity.parent.mkdir(exist_ok=True)
            identity.write_text('synthetic-private-identity-' + str(index))
            identity.chmod(0o600)
            programs.append(program)
            identities.append(identity)
            containers.append(Mock(id=str(index), labels={'vibebench.isolation-version': '2'}))
        network = Mock(exec_run=Mock(return_value=SimpleNamespace(exit_code=0)))
        with patch.object(self.runtime, '_row_for_container', side_effect=lambda container: rows[int(container.id)]), \
                patch.object(self.runtime, '_network_container', return_value=network):
            for container in containers:
                self.runtime._ensure_version(container, '2.1.293')
        self.assertEqual(programs[0].stat().st_ino, programs[1].stat().st_ino)
        self.assertNotEqual(identities[0].stat().st_ino, identities[1].stat().st_ino)
        self.assertEqual('synthetic-private-identity-0', identities[0].read_text())
        self.assertEqual('synthetic-private-identity-1', identities[1].read_text())

    def test_scenario_python_private_install_publishes_then_reuses_cache(self) -> None:
        """安装私有暂存先清理再发布，缓存命中不重复安装或分发制品。@return None。"""
        fixture = self._scenario_python_fixture()
        temporary_paths = []

        def execute(command, **kwargs):
            """模拟安装与 venv，检查真实文件上的发布时序。@return 执行结果。"""
            if command[:4] == ["python3", "-m", "pip", "install"]:
                temporary = fixture.base / Path(kwargs["environment"]["TMPDIR"]).name
                self.assertEqual("/cli/project-python/" + fixture.checksum + "/" + temporary.name,
                    kwargs["environment"]["TMPDIR"])
                self.assertEqual((os.getuid(), 0o700), (temporary.stat().st_uid, temporary.stat().st_mode & 0o777))
                self.assertEqual([temporary], list(fixture.base.glob(".pip-install-*")))
                self.assertFalse(fixture.marker.exists())
                self.assertEqual(b"synthetic-wheel", (fixture.base / "artifacts/synthetic.whl").read_bytes())
                (temporary / "unpacked").write_bytes(b"temporary-wheel-contents")
                temporary_paths.append(temporary)
                (fixture.base / "site-packages").mkdir()
                (fixture.base / "site-packages/installed.py").write_bytes(b"installed")
            else:
                self.assertEqual(["python3", "-m", "venv", "--without-pip",
                    "/cli/project-python-sessions/11"], command)
                self.assertTrue(fixture.marker.exists())
                self.assertTrue(all(not path.exists() for path in temporary_paths))
                self.assertFalse(fixture.virtual_marker.exists())
                fixture.packages.mkdir(parents=True)
            return SimpleNamespace(exit_code=0, output=b"")

        fixture.network.exec_run.side_effect = execute
        with patch("account_runtime.role_container", return_value=fixture.network) as role:
            result = self.runtime.prepare_scenario_python(fixture.row, "run-one", fixture.cli)
            role.assert_called_once_with(self.runtime, fixture.row, "network")
            self.assertTrue(fixture.virtual_marker.exists())
            self.assertEqual("/home/node/projects/synthetic-workspace/library\n"
                "/home/node/projects/synthetic-workspace/app\n" + result["site"] + "\n",
                (fixture.packages / "project-source.pth").read_text())
            self.assertTrue(all(not path.exists() for path in temporary_paths))
            fixture.source.unlink()
            fixture.network.exec_run.reset_mock()
            with patch("account_runtime.shutil.copyfile") as copy:
                self.assertEqual(result,
                    self.runtime.prepare_scenario_python(fixture.row, "run-two", fixture.cli))
            copy.assert_not_called()
            fixture.network.exec_run.assert_not_called()
        fixture.library._artifact_digest.assert_called_once_with(fixture.source)
        self.assertEqual(2, fixture.cli.exec_run.call_count)

    def test_scenario_python_failed_install_cleans_temporary_and_retries_partial_site(self) -> None:
        """失败不发布缓存证明，重试先移除半成品再发布完整环境。@return None。"""
        fixture = self._scenario_python_fixture()
        temporary_paths = []
        attempts = []

        def execute(command, **kwargs):
            """让首次 pip 留下半成品后失败，第二次完整安装。@return 执行结果。"""
            if command[:4] == ["python3", "-m", "pip", "install"]:
                temporary = fixture.base / Path(kwargs["environment"]["TMPDIR"]).name
                self.assertTrue(temporary.is_dir())
                self.assertEqual(0o700, temporary.stat().st_mode & 0o777)
                self.assertFalse(fixture.marker.exists())
                self.assertFalse((fixture.base / "site-packages").exists())
                self.assertTrue(all(not path.exists() for path in temporary_paths))
                temporary_paths.append(temporary)
                (temporary / "unpacked").write_bytes(b"temporary-wheel-contents")
                (fixture.base / "site-packages").mkdir()
                attempts.append(command)
                if len(attempts) == 1:
                    (fixture.base / "site-packages/partial.py").write_bytes(b"partial")
                    return SimpleNamespace(exit_code=1, output=b"synthetic install failure")
                (fixture.base / "site-packages/complete.py").write_bytes(b"complete")
            else:
                self.assertTrue(fixture.marker.exists())
                fixture.packages.mkdir(parents=True)
            return SimpleNamespace(exit_code=0, output=b"")

        fixture.network.exec_run.side_effect = execute
        with patch("account_runtime.role_container", return_value=fixture.network):
            with self.assertRaisesRegex(ValueError, "候选离线Python依赖准备失败"):
                self.runtime.prepare_scenario_python(fixture.row, "run-one", fixture.cli)
            self.assertFalse(fixture.marker.exists())
            self.assertFalse(fixture.virtual_marker.exists())
            self.assertTrue((fixture.base / "site-packages/partial.py").exists())
            self.assertTrue(all(not path.exists() for path in temporary_paths))
            self.runtime.prepare_scenario_python(fixture.row, "run-one", fixture.cli)
        self.assertEqual(2, len(attempts))
        self.assertFalse((fixture.base / "site-packages/partial.py").exists())
        self.assertEqual(b"complete", (fixture.base / "site-packages/complete.py").read_bytes())
        self.assertTrue(fixture.marker.exists())
        self.assertTrue(fixture.virtual_marker.exists())
        self.assertTrue(all(not path.exists() for path in temporary_paths))

    def test_scenario_python_exec_exception_cleans_private_install_directory(self) -> None:
        """Docker 执行异常也清理私有展开目录，不发布任何成功证明。@return None。"""
        fixture = self._scenario_python_fixture()
        temporary_paths = []

        def execute(command, **kwargs):
            """模拟执行通道断开前已写入暂存。@return 不返回，抛出模拟异常。"""
            temporary = fixture.base / Path(kwargs["environment"]["TMPDIR"]).name
            (temporary / "unpacked").write_bytes(b"temporary-wheel-contents")
            temporary_paths.append(temporary)
            raise OSError("synthetic exec failure")

        fixture.network.exec_run.side_effect = execute
        with patch("account_runtime.role_container", return_value=fixture.network):
            with self.assertRaisesRegex(OSError, "synthetic exec failure"):
                self.runtime.prepare_scenario_python(fixture.row, "run-one", fixture.cli)
        self.assertEqual(1, len(temporary_paths))
        self.assertFalse(temporary_paths[0].exists())
        self.assertFalse(fixture.marker.exists())
        self.assertFalse(fixture.virtual_marker.exists())

    def test_physical_refresh_uses_current_cli_without_changing_identity(self) -> None:
        """显式只读采集保留持久身份，并发布当前代的私有快照。@return None。"""
        row = self.runtime._row("synthetic", 1)
        self.runtime._update(row, container_id="cli-current", generation=1, isolation_version=2)
        container = Mock(id="cli-current", status="running", labels=role_labels(self.runtime, row, "cli"))
        container.exec_run.return_value = SimpleNamespace(exit_code=0,
            output=json.dumps({"schema": 1, "values": dict.fromkeys(FEATURE_LABELS)}).encode())
        self.client.containers.get.return_value = container
        before = row["fingerprint_json"]
        self.runtime.refresh_physical_features(row)
        snapshot = self.runtime._root(row) / "runtime/physical-features.json"
        self.assertEqual("cached", physical_features_summary(row, snapshot, time.time())["status"])
        self.assertEqual(0o600, snapshot.stat().st_mode & 0o777)
        self.assertEqual(before, row["fingerprint_json"])
        self.client.containers.run.assert_not_called()
        self.assertEqual("1000:1000", container.exec_run.call_args.kwargs["user"])

    def test_physical_refresh_busy_and_stopped_do_not_exec_or_wake(self) -> None:
        """占用或停止环境只拒绝采集，不唤醒容器。@return None。"""
        row = self.runtime._row("synthetic", 1)
        self.runtime.jobs[row["environment_id"]] = {"synthetic": True}
        with self.assertRaisesRegex(ValueError, "CLI 正在执行"):
            self.runtime.refresh_physical_features(row)
        self.client.containers.get.assert_not_called()
        self.runtime.jobs.clear()
        self.runtime._update(row, container_id="cli-current", generation=1, isolation_version=2)
        container = Mock(id="cli-current", status="exited", labels=role_labels(self.runtime, row, "cli"))
        self.client.containers.get.return_value = container
        with self.assertRaisesRegex(ValueError, "容器未运行"):
            self.runtime.refresh_physical_features(row)
        container.exec_run.assert_not_called()
        self.client.containers.run.assert_not_called()

    def test_physical_refresh_failure_preserves_previous_snapshot(self) -> None:
        """采集超时或输出坏时保留上次合法观察。@return None。"""
        row = self.runtime._row("synthetic", 1)
        self.runtime._update(row, container_id="cli-current", generation=1, isolation_version=2)
        container = Mock(id="cli-current", status="running", labels=role_labels(self.runtime, row, "cli"))
        self.client.containers.get.return_value = container
        snapshot = self.runtime._root(row) / "runtime/physical-features.json"
        atomic_json(snapshot, {"previous": True})
        for result in (SimpleNamespace(exit_code=137, output=b""), SimpleNamespace(exit_code=0, output=b"invalid")):
            container.exec_run.return_value = result
            with self.assertRaises(ValueError):
                self.runtime.refresh_physical_features(row)
            self.assertEqual({"previous": True}, json.loads(snapshot.read_text()))

    def _isolated_docker(self, network=None, *, unique_roles: bool = False) -> dict:
        """提供独立角色替身。@param network 可选网络。@param unique_roles 多环境各自建角色。@return 容器登记。"""
        self.runtime.release_id = "test"
        self.client.images.get.return_value.attrs = {"Config": {"Labels": {
            "vibebench.product": "v3", "vibebench.role": "account", "vibebench.release": "test",
            "vibebench.isolation-version": "2", SYSTEM_PROFILE_LABEL: "1", COMPUTER_PROFILE_LABEL: "1"}}}
        self.client.networks.get.return_value.attrs = {"IPAM": {"Config": [{"Gateway": "192.0.2.1"}]}}
        self.client.api.create_endpoint_config.side_effect = APIClient(version="1.52").create_endpoint_config
        self.client.containers.list.return_value = []
        containers = {}

        def create(image, **options):
            """模拟实际独立容器创建，保留配置供断言。"""
            role = options["labels"]["vibebench.role"]
            container = network if role == "account-network" and network is not None else Mock()
            container.id = uuid.uuid4().hex if unique_roles else role + "-new"
            container.status, container.labels = "running", options["labels"]
            container.attrs = {"Mounts": [{"Type": "bind", "Source": source,
                "Destination": mount["bind"], "RW": mount["mode"] != "ro"}
                for source, mount in options.get("volumes", {}).items()]}
            previous = container.exec_run.side_effect if container is network else None

            def execute(command, **kwargs):
                """提供真实 CPU 入口和覆盖探针的合成响应，其余沿用原场景。"""
                if command == ["python3", "-I", "/usr/local/bin/v3-cli-control", "orphans"]:
                    return SimpleNamespace(exit_code=0, output=b'{"orphans": []}')
                if command == ["cat", "/proc/cpuinfo"]:
                    return SimpleNamespace(exit_code=0, output=self._cpuinfo().encode())
                if command == ["python3", "-I", "-c", SYSTEM_PROFILE_PROBE]:
                    with self.database() as connection:
                        saved = connection.execute("SELECT fingerprint_json FROM account_environments WHERE environment_id=?",
                            (options["labels"]["vibebench.environment"],)).fetchone()
                    profile = json.loads(saved[0])["system_profile"]
                    value = {"release": profile["kernel_release"], "version": profile["kernel_version"],
                        "proc_version": profile["proc_version"], "sys_release": profile["kernel_release"] + "\n",
                        "sys_version": profile["kernel_version"] + "\n", "readonly": True,
                        "cpu_models": [profile["cpu_model_name"]]}
                    return SimpleNamespace(exit_code=0, output=json.dumps(value).encode())
                if command == ["python3", "-I", "-c", COMPUTER_PROFILE_PROBE]:
                    with self.database() as connection:
                        saved = connection.execute("SELECT fingerprint_json FROM account_environments WHERE environment_id=?",
                            (options["labels"]["vibebench.environment"],)).fetchone()
                    dmi = json.loads(saved[0])["computer_profile"]["dmi"]
                    value = {"paths": {directory: {key: {"value": text, "exists": True, "readable": True,
                        "writable": False} for key, text in dmi.items()} for directory in DMI_DIRECTORIES}, "readonly": True}
                    return SimpleNamespace(exit_code=0, output=json.dumps(value).encode())
                return previous(command, **kwargs) if previous else SimpleNamespace(exit_code=0, output=b"")

            container.exec_run.side_effect = execute
            containers[container.id] = container
            return container

        self.client.containers.run.side_effect = create
        self.client.containers.get.side_effect = lambda identifier: containers[identifier]
        return containers

    def _saved_login_draft(self) -> tuple[dict, dict, dict]:
        """创建没有账号额度挂载的真实形状草稿，再绑定正式账号。

        :return: 正式账号配置、已绑定环境及原三角色替身。
        """
        containers = self._isolated_docker()
        with self.database() as connection:
            connection.execute("UPDATE accounts SET cc2api_account_id=NULL WHERE id=1")
        draft = {"name": "synthetic", "upstream_socks5_host": "192.0.2.2", "upstream_socks5_port": 1080}
        with patch.object(self.runtime, "_make_room"), patch.object(self.runtime, "_sender_active", return_value=0):
            row, _ = self.runtime.ensure(draft)
        original = {role: containers[row[column]] for role, column in ROLE_COLUMNS.items()}
        self.assertFalse(any(mount["Destination"].startswith("/quota-accounts/")
            for mount in original["network"].attrs["Mounts"]))
        return {**draft, "id": 1}, self.runtime._row("synthetic", 1), original

    def test_saved_login_draft_repairs_quota_mount_once_and_preserves_data(self) -> None:
        """草稿绑定后的首次准备补齐本账号只读挂载，重复准备保留原资料。@return None。"""
        account, row, original = self._saved_login_draft()
        root = self.runtime._root(row)
        identity = root / "home/.claude.json"
        credentials = root / "home/.claude/.credentials.json"
        project = root / "projects/preserved/main.py"
        atomic_json(identity, {"userID": "synthetic-device"})
        atomic_json(credentials, {"claudeAiOauth": {"accessToken": "synthetic-at", "refreshToken": "synthetic-rt"}})
        project.parent.mkdir(parents=True)
        project.write_text("preserved\n")
        before = {path: path.read_bytes() for path in (identity, credentials, project)}
        fingerprint = row["fingerprint_json"]
        with patch.object(self.runtime, "_make_room"), patch.object(self.runtime, "_sender_active", return_value=0):
            repaired, _ = self.runtime.ensure(account)
            repeated, _ = self.runtime.ensure(account)
        network = self.client.containers.get(repaired["network_container_id"])
        self.assertIn({"Type": "bind", "Source": str(self.root / "quota/1"),
            "Destination": "/quota-accounts/1", "RW": False}, network.attrs["Mounts"])
        self.assertEqual(self.client.containers.run.call_count, 6)
        self.assertEqual(repaired["generation"], row["generation"] + 1)
        self.assertEqual(repeated["generation"], repaired["generation"])
        self.assertEqual(repaired["environment_id"], row["environment_id"])
        self.assertEqual(repaired["fingerprint_json"], fingerprint)
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        for container in original.values():
            container.stop.assert_called_once_with(timeout=5)
            container.remove.assert_called_once_with()
        self.assertFalse(self.runtime.jobs)

    def test_existing_quota_mount_and_login_recovery_do_not_rebuild(self) -> None:
        """原草稿恢复不提前重建，正式账号已有正确挂载时直接复用。@return None。"""
        account, row, original = self._saved_login_draft()
        with patch.object(self.runtime, "_make_room"), patch.object(self.runtime, "_sender_active", return_value=0):
            self.runtime.ensure({key: value for key, value in account.items() if key != "id"}, allow_login_recovery=True)
            original["network"].attrs["Mounts"].append({"Type": "bind", "Source": str(self.root / "quota/1"),
                "Destination": "/quota-accounts/1", "RW": False})
            reused, _ = self.runtime.ensure(account)
        self.assertEqual(self.client.containers.run.call_count, 3)
        self.assertEqual(reused["generation"], row["generation"])
        for container in original.values():
            container.stop.assert_not_called()
            container.remove.assert_not_called()

    def test_invalid_quota_mount_metadata_never_rebuilds_or_starts(self) -> None:
        """其他账号、可写、重复、错来源及坏 Docker 观察均失败关闭。@return None。"""
        account, _, original = self._saved_login_draft()
        mounts = original["network"].attrs["Mounts"]
        expected = {"Type": "bind", "Source": str(self.root / "quota/1"),
            "Destination": "/quota-accounts/1", "RW": False}
        invalid = [None, {}, [{}], [None],
            mounts + [{**expected, "RW": True}], mounts + [{**expected, "RW": 0}],
            mounts + [{**expected, "Source": str(self.root / "quota/2")}],
            mounts + [{**expected, "Destination": "/quota-accounts/2"}],
            mounts + [{**expected, "Destination": "/quota-accounts"}],
            mounts + [{**expected, "Type": "volume"}], mounts + [expected, expected]]
        with patch.object(self.runtime, "_make_room") as make_room:
            for value in invalid:
                with self.subTest(mounts=value):
                    original["network"].attrs["Mounts"] = value
                    with self.assertRaisesRegex(ValueError, "挂载"):
                        self.runtime.ensure(account)
            make_room.assert_not_called()
        self.assertEqual(self.client.containers.run.call_count, 3)
        for container in original.values():
            container.stop.assert_not_called()
            container.remove.assert_not_called()

    def test_missing_quota_mount_keeps_active_cli_and_execution_record(self) -> None:
        """实际认领的兄弟 CLI 阻止自动维护，其租约和登记均保持。@return None。"""
        account, row, original = self._saved_login_draft()
        job = self.runtime.claim(row, account, "run:in-flight", shared_cli=True)
        record = self.runtime._execution_path(job)
        before = record.read_bytes()
        with self.assertRaises(RuntimeBusy):
            self.runtime.ensure(account)
        self.assertEqual(record.read_bytes(), before)
        self.assertIs(self.runtime.job_for_container(job["token"]), job)
        for container in original.values():
            container.stop.assert_not_called()
            container.remove.assert_not_called()

    def test_missing_quota_mount_respects_active_waiting_and_maintenance_api(self) -> None:
        """既有维护认领拒绝活动、排队和排他占用 API，不影响原角色。@return None。"""
        account, row, original = self._saved_login_draft()
        account.update(cc2api_account_id=7, upstream_proxy_scheme="socks5", upstream_socks5_user="", upstream_socks5_pass="")
        with self.database() as connection:
            connection.execute("UPDATE accounts SET cc2api_account_id=7 WHERE id=1")
        snapshot = {}

        def request(method, path, body=None):
            """仅提供原账号配置和已占用的真实形状门禁。@return 管理响应。"""
            if method == "GET" and path.endswith("/config"):
                return {"auth_type": "oauth", "status": "active", "proxy_url": "socks5://192.0.2.2:1080"}
            if method == "GET" and path.endswith("/lease"):
                return snapshot
            self.fail("占用期间不应认领或修改 API 门禁")

        self.gateway._request.side_effect = request
        for active, waiting, lease in ((1, 0, None), (0, 1, None), (0, 0, {"owner": "existing-maintenance"})):
            with self.subTest(active=active, waiting=waiting, lease=lease):
                snapshot.update(active=active, waiting=waiting, lease=lease)
                with self.assertRaises(RuntimeBusy):
                    self.runtime.ensure(account)
                self.assertFalse(self.runtime.jobs)
                self.assertEqual(self.runtime._row("synthetic", 1)["state"], row["state"])
        for container in original.values():
            container.stop.assert_not_called()
            container.remove.assert_not_called()

    def test_missing_quota_mount_preserves_unknown_executions_and_commit(self) -> None:
        """持久单执行、共享执行和未知提交记录不能被自动维护覆盖。@return None。"""
        account, row, original = self._saved_login_draft()
        root = self.runtime._root(row)
        for relative in ("runtime/execution.json", "runtime/executions/unknown.json", "runtime/login-commit.json"):
            path = root / relative
            atomic_json(path, {"source": "synthetic-unknown"})
            before = path.read_bytes()
            with self.subTest(record=relative):
                with self.assertRaisesRegex(ValueError, "未确认"):
                    self.runtime.ensure(account)
                self.assertEqual(path.read_bytes(), before)
                self.assertFalse(self.runtime.jobs)
            path.unlink()
        for container in original.values():
            container.stop.assert_not_called()
            container.remove.assert_not_called()

    def test_api_transport_keeps_missing_cli_quota_mount_without_waiting_on_itself(self) -> None:
        """API 自持并发许可时继续使用健康发送器，CLI 补挂载不反向阻断 API。@return None。"""
        account, row, original = self._saved_login_draft()
        account.update(cc2api_account_id=7, upstream_proxy_scheme="socks5", upstream_socks5_user="", upstream_socks5_pass="")
        with self.database() as connection:
            connection.execute("UPDATE accounts SET cc2api_account_id=7 WHERE id=1")
        configuration = {"proxy_url": "socks5://192.0.2.2:1080", "binding": {"account_id": 7}, "quota_identity": ""}
        atomic_json(self.runtime._sender_config(row), configuration)
        self.gateway._request.return_value = {"auth_type": "oauth", "status": "active", "proxy_url": configuration["proxy_url"]}
        with patch.object(self.runtime, "_sender_active", return_value=1), patch.object(self.runtime, "_ensure_version") as install:
            self.assertEqual(self.runtime.transport(account, "2.1.293"), configuration["binding"])
            install.assert_not_called()
        self.assertEqual(self.gateway._request.call_args_list, [call("GET", "/admin/runtime/accounts/7/config")])
        self.assertEqual(self.client.containers.run.call_count, 3)
        for container in original.values():
            container.stop.assert_not_called()
            container.remove.assert_not_called()

    def test_missing_quota_mount_rejects_orphans_and_unknown_process_proof(self) -> None:
        """未登记进程或坏进程观察不能借补挂载路径被清理。@return None。"""
        account, _, original = self._saved_login_draft()
        for code, output in ((0, b'{"orphans":[123]}'), (0, b'{}'), (0, b'bad-json'), (1, b'')):
            with self.subTest(code=code, output=output), patch.object(original["cli"], "exec_run",
                    return_value=SimpleNamespace(exit_code=code, output=output)):
                with self.assertRaisesRegex(ValueError, "进程"):
                    self.runtime.ensure(account)
        for container in original.values():
            container.stop.assert_not_called()
            container.remove.assert_not_called()

    def test_missing_quota_mount_rebuild_failure_retains_reconciliation(self) -> None:
        """维护中途失败保留执行证明并进入对账，不能继续创建下一代。@return None。"""
        account, row, original = self._saved_login_draft()
        original["sender"].stop.side_effect = OSError("synthetic Docker stop failure")
        with patch.object(self.runtime, "_sender_active", return_value=0):
            with self.assertRaises(OSError):
                self.runtime.ensure(account)
        current = self.runtime._row("synthetic", 1)
        self.assertEqual(current["state"], "reconcile")
        self.assertTrue((self.runtime._root(row) / "runtime/execution.json").is_file())
        self.assertTrue(self.runtime.jobs)
        self.assertEqual(self.client.containers.run.call_count, 3)
        with self.assertRaisesRegex(ValueError, "先对账"):
            self.runtime.ensure(account)
        for container in original.values():
            container.remove.assert_not_called()

    def test_missing_quota_mount_keeps_active_review_handoff(self) -> None:
        """正在交接评审资源时，原发送器保持，下一 CLI 等待。@return None。"""
        account, row, original = self._saved_login_draft()
        with patch.object(self.runtime.reviews, "serial_state", return_value={"phase": "reviewing"}):
            with self.assertRaises(RuntimeBusy):
                self.runtime.ensure(account, "2.1.293")
            available, container = self.runtime.ensure(account)
        self.assertEqual(available["environment_id"], row["environment_id"])
        self.assertIs(container, original["cli"])
        for container in original.values():
            container.stop.assert_not_called()
            container.remove.assert_not_called()

    def test_rebuilt_network_without_quota_mount_requires_reconciliation(self) -> None:
        """创建返回成功也要核对实际挂载，缺失时不能发布 ready 或反复重建。@return None。"""
        account, row, _ = self._saved_login_draft()
        create = self.client.containers.run.side_effect

        def without_quota(image, **options):
            """模拟 Docker 返回没有预期额度挂载的实例。@return 新容器。"""
            container = create(image, **options)
            if options["labels"]["vibebench.role"] == "account-network":
                container.attrs["Mounts"] = [mount for mount in container.attrs["Mounts"]
                    if not mount["Destination"].startswith("/quota-accounts/")]
            return container

        self.client.containers.run.side_effect = without_quota
        with patch.object(self.runtime, "_make_room"), patch.object(self.runtime, "_sender_active", return_value=0):
            with self.assertRaisesRegex(ValueError, "新账号网络"):
                self.runtime.ensure(account)
        self.assertEqual(self.runtime._row("synthetic", 1)["state"], "reconcile")
        self.assertEqual(self.client.containers.run.call_count, 6)
        with self.assertRaisesRegex(ValueError, "先对账"):
            self.runtime.ensure(account)
        self.assertEqual(self.client.containers.run.call_count, 6)

    def test_concurrent_saved_draft_preparation_rebuilds_once(self) -> None:
        """两个首次准备共用生命周期锁，只补齐一次挂载。@return None。"""
        account, row, original = self._saved_login_draft()
        with patch.object(self.runtime, "_make_room"), patch.object(self.runtime, "_sender_active", return_value=0), ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.runtime.ensure, account) for _ in range(2)]
            results = [future.result(timeout=5)[0] for future in futures]
        self.assertEqual(self.client.containers.run.call_count, 6)
        self.assertEqual([item["generation"] for item in results], [row["generation"] + 1] * 2)
        for container in original.values():
            container.stop.assert_called_once_with(timeout=5)
            container.remove.assert_called_once_with()

    @staticmethod
    def _cpuinfo() -> str:
        """返回有真实字段形状的独立合成 CPU 样本。@return CPU 文本。"""
        return ("processor\t: 0\nvendor_id\t: AuthenticAMD\ncpu family\t: 23\nmodel\t\t: 1\n"
            "model name\t: AMD EPYC Processor\nstepping\t: 2\nflags\t\t: sse sse2 avx avx2\n\n")

    def test_rename_keeps_environment_and_frozen_fingerprint(self) -> None:
        """改名和重复读取不能重新派生身份。@return None。"""
        initial = self.runtime._row("synthetic", 1)
        renamed = self.runtime._row("renamed", 1)
        self.assertEqual(initial["environment_id"], renamed["environment_id"])
        self.assertEqual(initial["fingerprint_json"], renamed["fingerprint_json"])
        self.assertEqual(renamed["name"], "renamed")
        self.fingerprint.assert_called_once_with(None)

    def _identity_configuration(self) -> tuple[dict, Path, Path]:
        """准备无任务、无抓包记录的合成官方登录身份。

        :return: 固定环境、HOME 配置与管理 profile 配置路径
        """
        row = self.runtime._row("synthetic", 1)
        home = self.runtime._root(row) / "home" / ".claude.json"
        profile = self.root / "profiles" / row["name"] / ".claude.json"
        top = {"userID": "d" * 64, "machineID": "e" * 64,
            "oauthAccount": {"accountUuid": "synthetic-account", "emailAddress": "synthetic@example.invalid"}}
        atomic_json(home, top)
        atomic_json(profile, top)
        return row, home, profile

    def test_native_cli_identity_import_needs_no_capture_or_model_task(self) -> None:
        """完成登录即可导出同一 userID，不能生成或混用 machineID。@return None。"""
        row, home, profile = self._identity_configuration()
        before = (home.read_bytes(), profile.read_bytes())
        container = Mock()
        container.exec_run.side_effect = [SimpleNamespace(exit_code=0, output=json.dumps({
            "platform_raw": "linux", "arch": "x64", "node_version": "v22", "linux_kernel": "synthetic"}).encode()),
            SimpleNamespace(exit_code=0, output=json.dumps({'constrained_memory': 4 * 1024 ** 3, 'observation': {
                'source': 'v3:procfs:cli', 'environment_id': row['environment_id'], 'cli_version': '2.1.293',
                'observed_at': time.time(), 'sample_count': 0, 'sampled_at': None,
                'rss_bytes': None, 'rss_min_bytes': None, 'rss_max_bytes': None}}).encode())]
        self.runtime.ensure = Mock(return_value=(row, container))
        exported = self.runtime.identity_import({"id": 1, "name": "synthetic"}, "2.1.293")
        self.assertEqual("d" * 64, exported["device_id"])
        self.assertEqual("cli:2.1.293:config.userID", exported["source"])
        self.assertEqual(row["environment_id"], exported["environment_id"])
        self.assertFalse((self.runtime._root(row) / "runtime/identity.json").exists())
        self.assertEqual(before, (home.read_bytes(), profile.read_bytes()))
        self.assertEqual(2, container.exec_run.call_count)
        self.assertEqual(4 * 1024 ** 3, exported['canonical_process']['constrained_memory'])
        self.assertIsNone(exported['canonical_process']['observation']['rss_bytes'])

    def test_cli_identity_rejects_invalid_device_or_different_login(self) -> None:
        """缺失、异常字段与账号归属变化不能使用另一个设备字段兜底。@return None。"""
        for value in (None, [], 123, "D" * 64, "d" * 32):
            with self.subTest(value=value):
                row, home, _ = self._identity_configuration()
                top = json.loads(home.read_text())
                top["userID"] = value
                atomic_json(home, top)
                with self.assertRaisesRegex(ValueError, "缺少有效设备身份"):
                    self.runtime.read_cli_identity(row, "2.1.293")
        row, home, profile = self._identity_configuration()
        atomic_json(profile, {"oauthAccount": {"accountUuid": "another-account"}})
        with self.assertRaisesRegex(ValueError, "账号归属不一致"):
            self.runtime.read_cli_identity(row, "2.1.293")
        home.write_text("{")
        with self.assertRaisesRegex(ValueError, "缺失或损坏"):
            self.runtime.read_cli_identity(row, "2.1.293")

    def test_local_identity_never_overrides_malformed_or_conflicting_observation(self) -> None:
        """已有请求证据的格式、来源、账号与设备冲突均保持拒绝。@return None。"""
        row, _, _ = self._identity_configuration()
        path = self.runtime._root(row) / "runtime/identity.json"
        observed = {"device_id": "d" * 64, "account_uuid": "synthetic-account",
            "source": "cli:/v1/messages:metadata.user_id.device_id"}
        for value in (None, [], {**observed, "conflict": True}, {**observed, "device_id": "e" * 64},
                {**observed, "device_id": []}, {**observed, "source": "unknown"},
                {**observed, "account_uuid": "another-account"}):
            with self.subTest(observation=value):
                path.parent.mkdir(exist_ok=True)
                path.write_text(json.dumps(value))
                before = path.read_bytes()
                with self.assertRaises(ValueError):
                    self.runtime.read_cli_identity(row, "2.1.293")
                self.assertEqual(before, path.read_bytes())
        atomic_json(path, observed)
        self.assertEqual("d" * 64, self.runtime.read_cli_identity(row, "2.1.293")["device_id"])

    def test_unverified_cli_version_requires_real_request_evidence(self) -> None:
        """已验证版本（2.1.293/2.1.354）可直接读取 userID，未知版本须依赖正式请求观察。@return None。"""
        row, _, _ = self._identity_configuration()
        identity_354 = self.runtime.read_cli_identity(row, "2.1.354")
        self.assertEqual("d" * 64, identity_354["device_id"])
        self.assertEqual("cli:2.1.354:config.userID", identity_354["source"])
        with self.assertRaisesRegex(ValueError, "版本.*尚未验证"):
            self.runtime.read_cli_identity(row, "9.9.9")
        observed = {"device_id": "f" * 64, "account_uuid": "synthetic-account",
            "source": "cli:/v1/messages:metadata.user_id.device_id"}
        atomic_json(self.runtime._root(row) / "runtime/identity.json", observed)
        self.assertEqual(observed, self.runtime.read_cli_identity(row, "9.9.9"))

    def test_environment_identity_status_is_readonly_and_does_not_wait_for_maintenance(self) -> None:
        """环境列表不唤醒容器；维护期间返回待核对状态并释放已取得的锁。@return None。"""
        row, _, _ = self._identity_configuration()
        with patch.object(main, "get_db", self.database), patch.object(main, "account_runtime", self.runtime), \
                patch.object(main, "effective_claude_code_version", return_value="2.1.293"):
            self.assertEqual("已确认 CLI 本地设备身份", main.v3_environments()[0]["identity_status"])
            guard = main._profile_lock(row["name"])
            with guard:
                self.assertIn("正在维护", main.v3_environments()[0]["identity_status"])
            self.assertTrue(main._oauth_owner_lock(row["name"]).acquire(blocking=False))
            main._oauth_owner_lock(row["name"]).release()
            atomic_json(self.runtime._root(row) / "runtime/identity.json", {"conflict": True})
            self.assertIn("冲突", main.v3_environments()[0]["identity_status"])
        self.client.containers.run.assert_not_called()
        self.client.containers.get.assert_not_called()

    def test_profile_v2_is_random_and_locale_matches_timezone(self) -> None:
        """新画像字段必须独立随机，美国与伦敦时区使用一致 locale。@return None。"""
        first = derive_v3_fingerprint("America/Los_Angeles")
        default = derive_v3_fingerprint()
        self.assertEqual("America/Los_Angeles", default["tz"])
        self.assertEqual("en_US.UTF-8", default["lang"])
        self.assertEqual("UTC", derive_v3_fingerprint("UTC")["tz"])
        self.assertEqual("ja_JP.UTF-8", derive_v3_fingerprint("Asia/Tokyo")["lang"])
        second = derive_v3_fingerprint("America/Los_Angeles")
        self.assertEqual(2, first["profile_version"])
        self.assertEqual("en_US.UTF-8", first["lang"])
        self.assertEqual("en_GB.UTF-8", locale_for_timezone("Europe/London"))
        self.assertEqual("UTC", main._normalize_account_timezone("UTC"))
        self.assertRegex(first["hostname"], r"^[0-9a-f]{12}$")
        self.assertRegex(first["machine_id"], r"^[0-9a-f]{32}$")
        self.assertRegex(first["mac"], r"^[0-9a-f]{2}(?::[0-9a-f]{2}){5}$")
        self.assertEqual(0x02, int(first["mac"].split(":")[0], 16) & 0x03)
        self.assertNotEqual(
            (first["hostname"], first["machine_id"], first["mac"]),
            (second["hostname"], second["machine_id"], second["mac"]),
        )

    def test_statusline_snapshot_is_persisted_and_original_settings_are_restored(self) -> None:
        """状态栏采集先保存执行证明，收口仅恢复自己的字段。@return None。"""
        account = {"id": 1, "name": "synthetic", "cc2api_account_id": None}
        row = self.runtime._row("synthetic", 1)
        settings = self.runtime._root(row) / "home/.claude/settings.json"
        original = {"model": "original-model", "env": {"CUSTOM": "keep"},
            "statusLine": {"type": "command", "command": "printf original", "padding": 2}}
        atomic_json(settings, original)
        source = "run:synthetic:0"
        job = {"row": row, "account": account, "source": source, "lease": None, "exclusive": False}
        flows = self.runtime.execution_flows(account, source, self.root / "flows/synthetic/1/synthetic")
        self.runtime._install_cli_quota(job, "/home/node/projects/project-synthetic", flows, "synthetic-identity")
        installed = json.loads(settings.read_text())
        record = json.loads((self.runtime._root(row) / "runtime/execution.json").read_text())
        self.assertEqual(original["statusLine"], record["statusline_before"]["value"])
        self.assertIn("v3-cli-quota", installed["statusLine"]["command"])
        self.assertEqual(original["model"], installed["model"])
        self.assertEqual(0o700, (flows / "cli").stat().st_mode & 0o777)
        self.assertEqual(0o710, flows.stat().st_mode & 0o777)
        self.assertEqual("printf original", json.loads((flows / "cli/config.json").read_text())["previous_command"])
        self.runtime._restore_cli_quota({"row": row, **record})
        self.assertEqual(original, json.loads(settings.read_text()))

    def test_effective_timezone_uses_saved_environment_without_allocating(self) -> None:
        """默认展示不创建环境，已有画像优先于改名和临时配置。@return None。"""
        with patch.object(main, "account_runtime", self.runtime):
            self.assertEqual("America/Los_Angeles", main._effective_account_timezone("new"))
            self.assertEqual("Asia/Tokyo", main._effective_account_timezone("new", "Asia/Tokyo"))
            with self.database() as connection:
                self.assertEqual(0, connection.execute("SELECT COUNT(*) FROM account_environments").fetchone()[0])
            row = self.runtime._row("synthetic", 1)
            self.assertEqual("UTC", main._effective_account_timezone({"id": 1, "name": "renamed"}, "Asia/Tokyo"))
            self.assertEqual(row["fingerprint_json"], self.runtime._row("renamed", 1)["fingerprint_json"])

    def test_session_view_removes_only_empty_or_verified_legacy_home(self) -> None:
        """空目录可移除；非空、外部链接及未知 session 链接保留。@return None。"""
        row = self.runtime._row("synthetic", 1)
        cwd = self.runtime._project_view(row, "cleanup-test")
        legacy = self.runtime._root(row) / "workspaces/cleanup-test/.claude-home"
        legacy.mkdir()
        self.runtime._session_view(row, "cleanup-test", cwd)
        self.assertFalse(legacy.exists())
        legacy.mkdir()
        (legacy / "user.txt").write_text("keep")
        self.runtime._session_view(row, "cleanup-test", cwd)
        self.assertEqual("keep", (legacy / "user.txt").read_text())
        (legacy / "user.txt").unlink()
        legacy.rmdir()
        outside = self.root / "outside"
        outside.mkdir()
        legacy.symlink_to(outside, target_is_directory=True)
        self.runtime._session_view(row, "cleanup-test", cwd)
        self.assertTrue(legacy.is_symlink())
        self.assertTrue(outside.is_dir())
        legacy.unlink()
        (legacy / "projects").mkdir(parents=True)
        view = legacy / "projects/-workspace"
        view.symlink_to(outside, target_is_directory=True)
        self.runtime._session_view(row, "cleanup-test", cwd)
        self.assertTrue(view.is_symlink())
        view.unlink()
        session = self.runtime._root(row) / "home/.claude/projects" / cwd.replace("/", "-")
        view.symlink_to(session, target_is_directory=True)
        self.runtime._session_view(row, "cleanup-test", cwd)
        self.assertFalse(legacy.exists())
        self.assertTrue(session.is_dir())

    def test_statusline_restore_preserves_explicit_user_change(self) -> None:
        """运行期间用户替换状态栏时，旧快照不能覆盖用户的新配置。@return None。"""
        row = self.runtime._row("synthetic", 1)
        settings = self.runtime._root(row) / "home/.claude/settings.json"
        current = {"statusLine": {"type": "command", "command": "printf user-change"}}
        atomic_json(settings, current)
        self.runtime._restore_cli_quota({"row": row, "statusline_before": {"present": False, "value": None},
            "statusline_command": "managed-command"})
        self.assertEqual(current, json.loads(settings.read_text()))

    def test_project_view_uses_opaque_physical_directory(self) -> None:
        """CLI 的真实 cwd 不含 run ID，旧路径只保留宿主兼容链接。@return None。"""
        row = self.runtime._row("synthetic", 1)
        configuration = self.runtime._root(row) / "home" / ".claude.json"
        original = {"oauthAccount": {"accountUuid": "synthetic"}, "userID": "fixed-user",
            "projects": {"/other/project": {"allowedTools": ["Read"]}}}
        atomic_json(configuration, original)
        compatibility = self.runtime._root(row) / "workspaces" / "internal-run-id"
        compatibility.mkdir(parents=True)
        (compatibility / "fixture.txt").write_text("synthetic")
        cwd = self.runtime._project_view(row, "internal-run-id")
        alias = Path(cwd).name
        physical = self.runtime._root(row) / "projects" / alias
        self.assertRegex(cwd, r"^/home/node/projects/project-[0-9a-f]{12}$")
        self.assertTrue(compatibility.is_symlink())
        self.assertEqual(physical.resolve(), compatibility.resolve())
        self.assertEqual("synthetic", (physical / "fixture.txt").read_text())
        self.assertNotIn("internal-run-id", cwd)
        self.assertEqual([alias], [path.name for path in physical.parent.iterdir()])
        persisted = json.loads(configuration.read_text())
        self.assertEqual(original["oauthAccount"], persisted["oauthAccount"])
        self.assertEqual(original["userID"], persisted["userID"])
        self.assertEqual(original["projects"]["/other/project"], persisted["projects"]["/other/project"])
        self.assertTrue(persisted["projects"][cwd]["hasTrustDialogAccepted"])
        with self.database() as connection:
            connection.execute("CREATE TABLE runs(id TEXT PRIMARY KEY,environment_id TEXT)")
            connection.execute("INSERT INTO runs VALUES(?,?)", ("internal-run-id", row["environment_id"]))
        self.assertEqual(physical, self.runtime.run_workspace_path("internal-run-id"))
        self.assertEqual(self.root / "missing-run-workspace" / "missing-run", self.runtime.run_workspace_path("missing-run"))
        with self.assertRaises(ValueError):
            self.runtime.run_workspace_path("../outside")
        self.runtime._session_view(row, "internal-run-id", cwd)
        self.assertTrue(self.runtime.run_session_path("internal-run-id").is_dir())
        self.assertFalse((physical / ".claude-home").exists())

    def test_reprofile_requires_empty_unbound_environment_and_preserves_credentials(self) -> None:
        """显式校正保留 HOME 凭据，不人为要求重新授权。@return None。"""
        with self.database() as connection:
            connection.execute("UPDATE accounts SET cc2api_account_id=NULL WHERE id=1")
            connection.execute("CREATE TABLE tasks(id INTEGER PRIMARY KEY,account_id INTEGER)")
            connection.execute("CREATE TABLE runs(id TEXT PRIMARY KEY,account_id INTEGER)")
        row = self.runtime._row("synthetic", 1)
        legacy = json.loads(row["fingerprint_json"])
        legacy.pop("profile_version")
        legacy["mem"] = "unlimited"
        legacy["native_capture_enabled"] = True
        legacy["system_profile"] = generate_system_profile(self._cpuinfo())
        legacy["computer_profile"] = generate_computer_profile(legacy["system_profile"])
        self.runtime._update(row, fingerprint_json=json.dumps(legacy))
        replacement = {"profile_version": 2, "hostname": "b" * 12, "machine_id": "c" * 32,
            "mac": "02:10:20:30:40:50", "tz": "America/Los_Angeles", "lang": "en_US.UTF-8"}
        self.fingerprint.return_value = replacement
        credentials = self.runtime._root(row) / "home" / ".claude" / ".credentials.json"
        credentials.parent.mkdir(parents=True)
        credentials.write_text('{"claudeAiOauth":{"accessToken":"synthetic"}}')
        before = credentials.read_bytes()
        self.runtime.maintenance(row["environment_id"], "reprofile")
        current = self.runtime._row("synthetic", 1)
        self.assertEqual("stopped", current["state"])
        self.assertEqual("b" * 12, json.loads(current["fingerprint_json"])["hostname"])
        self.assertEqual(legacy["system_profile"], json.loads(current["fingerprint_json"])["system_profile"])
        self.assertEqual(legacy["computer_profile"], json.loads(current["fingerprint_json"])["computer_profile"])
        self.assertEqual("unlimited", json.loads(current["fingerprint_json"])["mem"])
        self.assertIs(True, json.loads(current["fingerprint_json"])["native_capture_enabled"])
        self.assertEqual(before, credentials.read_bytes())
        with self.assertRaisesRegex(ValueError, "profile v2"):
            self.runtime.maintenance(row["environment_id"], "reprofile")

    def test_generated_v3_driver_does_not_install_private_stop_hook(self) -> None:
        """实际生成 driver 并执行设置片段，防止 CLI 写私有控制目录而反复触发 Stop。@return None。"""
        row = self.runtime._row("synthetic", 1)
        root = self.runtime._root(row)
        settings = root / "home/.claude/settings.json"
        atomic_json(settings, {"model": "opus[1m]"})
        with self.database() as connection:
            connection.execute("CREATE TABLE runs(id TEXT PRIMARY KEY,environment_id TEXT,environment_generation INTEGER,execution_source TEXT,runtime_release TEXT)")
            connection.execute("INSERT INTO runs(id) VALUES('driver-test')")
        container = Mock(id="synthetic-container")
        job = {"row": row, "token": "synthetic-token", "source": "run:driver-test:0"}
        self.client.api.exec_create.return_value = {"Id": "synthetic-exec"}
        source = Path(__file__).resolve().parents[2] / "images/worker/entrypoint.sh"
        runner = object.__new__(main.Runner)
        runner.client = self.client
        runner._quota_mounts = Mock(return_value=({"QUOTA_IDENTITY": "synthetic-identity"}, {}, {}))
        with patch.object(self.runtime, "_cli_setup") as setup, \
                patch.object(self.runtime, "sync_credentials"), \
                patch.object(self.runtime, "_save_execution"), \
                patch.object(self.runtime, "_configure_network_context"), \
                patch.multiple(main, account_runtime=self.runtime, BENCH_DATA=self.root, HOST_BENCH_DATA=self.root,
                    WORKSPACES_DIR=self.root / "workspaces", FLOWS_DIR=self.root / "flows", CA_DIR=self.root / "ca"), \
                patch.dict(os.environ, {"V3_WORKER_SCRIPT": str(source)}):
            setup.return_value.__enter__.return_value = (row, container, job)
            with patch.object(main, "derive_fingerprint", return_value={"tz": "Asia/Tokyo", "lang": "ja_JP.UTF-8"}):
                runner.start_run("driver-test", {"id": 1, "name": "synthetic"},
                    {"id": 1, "prompt": "Synthetic only", "claude_code_version": "2.1.293", "model_override": "",
                        "followup_plan_json": '["Add a comparison."]',
                        "followup_timing_json": '{"schema":2,"offsets_sec":[3],"timeout_sec":60,"wrapup_sec":20}',
                        "timeout_sec": 60})
        self.assertFalse((root / "workspaces/driver-test/.claude-home").exists())
        executed = self.client.api.exec_create.call_args.kwargs["environment"]
        self.assertEqual("UTC", executed["TZ"])
        self.assertEqual("en_US.UTF-8", executed["LANG"])
        self.assertEqual("en_US.UTF-8", executed["LC_ALL"])
        self.assertEqual("1", executed["DISABLE_TELEMETRY"])
        self.assertEqual("1", executed["DISABLE_ERROR_REPORTING"])
        self.assertEqual({'schema':2,'offsets_sec':[3],'timeout_sec':60,'wrapup_sec':20},
            json.loads(executed['TASK_FOLLOWUP_TIMING_JSON']))
        self.assertEqual('20',executed['TIMEOUT_WRAPUP_SEC'])
        script = (root / "runtime/drivers" / f"job-{job['handle']}.sh").read_text()
        defaults = re.search(r"^write_default_settings\(\) \{.*?^\}$", script, re.M | re.S)
        self.assertIsNotNone(defaults)
        local_defaults = defaults.group(0).replace(f"/run/v3/jobs/{job['handle']}/", str(root / "runtime/jobs" / job["handle"]) + "/")
        subprocess.run(["bash", "-c", local_defaults + "\nwrite_default_settings\n"],
            env={**os.environ, "CLAUDE_DIR": str(settings.parent), "CLAUDE_CODE_EFFORT_LEVEL": "max"},
            capture_output=True, text=True, check=True, timeout=10)
        self.assertEqual(job["statusline_command"], json.loads(settings.read_text())["statusLine"]["command"])
        fragment = re.search(r'node - "\$CLAUDE_DIR/settings.json" <<\x27JS\x27\n(.*?)\nJS', script, re.S)
        self.assertIsNotNone(fragment)
        result = subprocess.run(["node", "-", str(settings)], input=fragment.group(1),
            capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)

        persisted = json.loads(settings.read_text())
        self.assertEqual(job["statusline_command"], persisted["statusLine"]["command"])
        self.assertNotIn("Stop", persisted["hooks"])
        self.assertEqual("opus[1m]", persisted["model"])
        subprocess.run(["bash", "-n"], input=script, text=True, check=True, timeout=10)
        session = root / "home/.claude/projects" / job["cwd"].replace("/", "-") / "complete.jsonl"
        session.parent.mkdir(parents=True, exist_ok=True)
        session.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant",
            "content": [{"type": "text", "text": "Task complete."}], "stop_reason": "end_turn"}}) + "\n")
        classifier = re.search(r"^classify_claude_completion\(\) \{.*?^\}", script, re.M | re.S)
        self.assertIsNotNone(classifier)
        result = subprocess.run(["bash", "-c", classifier.group(0) + "\nclassify_claude_completion 0\n"],
            env={**os.environ, "CLAUDE_DIR": str(root / "home/.claude"), "PYTHONPATH": str(source.parent)},
            capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_cli_setup_disables_autoupdater_and_preserves_other_settings(self) -> None:
        """真实 CLI 准备关闭自动更新，其他模型、env 与 hooks 保持。@return None。"""
        row = self.runtime._row("synthetic", 1)
        settings = self.runtime._root(row) / "home/.claude/settings.json"
        original = {"model": "sonnet", "env": {"CLAUDE_CODE_EFFORT_LEVEL": "xhigh", "DISABLE_AUTOUPDATER": "0",
            "TZ": "Asia/Tokyo", "LANG": "ja_JP.UTF-8", "LC_ALL": "ja_JP.UTF-8"},
            "hooks": {"UserPromptSubmit": []}}
        atomic_json(settings, original)
        container = Mock()
        job = {"row": row, "token": "synthetic-token"}
        self.runtime.jobs[row["environment_id"]] = job
        with patch.object(self.runtime, "ensure", return_value=(row, container)), \
                patch.object(self.runtime, "claim", return_value=job), \
                patch.object(self.runtime, "check_system_profile"), \
                patch.object(self.runtime, "_ensure_version"):
            with self.runtime._cli_setup({"id": 1, "name": "synthetic"}, "run:test", "2.1.293"):
                current = json.loads(settings.read_text())
        self.assertEqual("1", current["env"]["DISABLE_AUTOUPDATER"])
        self.assertEqual("UTC", current["env"]["TZ"])
        self.assertEqual("en_US.UTF-8", current["env"]["LANG"])
        self.assertEqual("en_US.UTF-8", current["env"]["LC_ALL"])
        self.assertEqual(original["env"]["CLAUDE_CODE_EFFORT_LEVEL"], current["env"]["CLAUDE_CODE_EFFORT_LEVEL"])
        self.assertEqual(original["model"], current["model"])
        self.assertEqual(original["hooks"], current["hooks"])

    def test_cli_setup_and_interactive_exec_apply_telemetry_policy(self) -> None:
        """实际准备入口和交互 exec 一致应用开关并清理旧设置。@return None。"""
        row = self.runtime._row("synthetic", 1)
        settings = self.runtime._root(row) / "home/.claude/settings.json"
        container = Mock()
        job = {"row": row, "token": "synthetic-token"}
        self.runtime.jobs[row["environment_id"]] = job
        for mode in ("off", "on"):
            for source in ("run:test", "warmup:test", "projects:test", "login:test"):
                with self.subTest(mode=mode, source=source), patch.dict(os.environ, {"V3_CLI_TELEMETRY": mode}), \
                        patch.object(self.runtime, "ensure", return_value=(row, container)), \
                        patch.object(self.runtime, "claim", return_value=job), \
                        patch.object(self.runtime, "check_system_profile"), \
                        patch.object(self.runtime, "_ensure_version"), \
                        patch.object(self.runtime, "job_for_container", return_value=job), \
                        patch.object(self.runtime, "_container", return_value=container):
                    atomic_json(settings, {"model": "sonnet", "env": {"DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1"}})
                    with self.runtime._cli_setup({"id": 1, "name": "synthetic"}, source, "2.1.293"):
                        current = json.loads(settings.read_text())
                        self.runtime.exec_cli("synthetic-token", ["claude", "auth", "status"], "/home/node", "2.1.293")
                    executed = container.exec_run.call_args.kwargs["environment"]
                    for key in ("DISABLE_TELEMETRY", "DISABLE_ERROR_REPORTING"):
                        if mode == "off":
                            self.assertEqual("1", current["env"][key])
                            self.assertEqual("1", executed[key])
                        else:
                            self.assertNotIn(key, current["env"])
                            self.assertNotIn(key, executed)
                    self.assertEqual("sonnet", current["model"])
                    self.assertEqual("1", current["env"]["DISABLE_AUTOUPDATER"])

    def test_reprofile_rejects_existing_task_history(self) -> None:
        """已有任务历史时不能旋转画像。@return None。"""
        with self.database() as connection:
            connection.execute("UPDATE accounts SET cc2api_account_id=NULL WHERE id=1")
            connection.execute("CREATE TABLE tasks(id INTEGER PRIMARY KEY,account_id INTEGER)")
            connection.execute("CREATE TABLE runs(id TEXT PRIMARY KEY,account_id INTEGER)")
            connection.execute("INSERT INTO tasks(account_id) VALUES(1)")
        row = self.runtime._row("synthetic", 1)
        legacy = json.loads(row["fingerprint_json"])
        legacy.pop("profile_version")
        self.runtime._update(row, fingerprint_json=json.dumps(legacy))
        with self.assertRaisesRegex(ValueError, "任务或运行历史"):
            self.runtime.maintenance(row["environment_id"], "reprofile")

    def test_environment_api_checks_reprofile_before_redacting_fingerprint_json(self) -> None:
        """环境响应先完成画像门禁判断，再移除内部 JSON 字段。@return None。"""
        self.runtime._row("synthetic", 1)
        with patch.object(main, "get_db", self.database), patch.object(main, "account_runtime", self.runtime):
            environment = main.v3_environments()[0]
        self.assertIn("fingerprint", environment)
        self.assertNotIn("fingerprint_json", environment)
        self.assertFalse(environment["can_reprofile"])
        self.assertIn("profile v2", environment["reprofile_message"])

    def test_environment_api_hides_deleted_accounts_and_preserves_history(self) -> None:
        """隐藏已删除账号，保留停用账号、登录草稿及历史数据。@return None。"""
        with closing(self.database()) as connection, connection:
            connection.executemany("INSERT INTO accounts(id,name,enabled,deleted_at) VALUES(?,?,?,?)", [
                (2, "disabled", 0, None),
                (3, "deleted", 0, 1.0),
                (4, "removed", 1, None),
            ])
            connection.execute("CREATE TABLE runs(id TEXT PRIMARY KEY,account_id INTEGER,environment_id TEXT)")
        self.runtime._row("synthetic", 1)
        self.runtime._row("disabled", 2)
        deleted = self.runtime._row("deleted", 3)
        self.runtime._row("removed", 4)
        self.runtime._row("pending")
        evidence = self.runtime._root(deleted) / "flows" / "history.txt"
        evidence.parent.mkdir(parents=True)
        evidence.write_text("历史证据")
        with closing(self.database()) as connection, connection:
            connection.execute("DELETE FROM accounts WHERE id=4")
            connection.execute("INSERT INTO runs VALUES(?,?,?)", ("historical-run", 3, deleted["environment_id"]))
        with patch.object(main, "get_db", self.database), patch.object(main, "account_runtime", self.runtime):
            environments = main.v3_environments()
        self.assertEqual(["disabled", "pending", "synthetic"], [row["name"] for row in environments])
        with closing(self.database()) as connection:
            self.assertEqual(5, connection.execute("SELECT COUNT(*) FROM account_environments").fetchone()[0])
            self.assertEqual(1.0, connection.execute("SELECT deleted_at FROM accounts WHERE id=3").fetchone()[0])
            history = connection.execute("SELECT account_id,environment_id FROM runs WHERE id='historical-run'").fetchone()
        self.assertEqual((3, deleted["environment_id"]), tuple(history))
        self.assertEqual("历史证据", evidence.read_text())

    def test_legacy_reprofile_gate_is_removed_on_restart_reconcile(self) -> None:
        """管理服务重启迁回正常生命周期，画像与凭据保持。@return None。"""
        with self.database() as connection:
            connection.execute("UPDATE accounts SET cc2api_account_id=NULL WHERE id=1")
        row = self.runtime._row("synthetic", 1)
        self.runtime._update(row, state="profile_reauth")
        self.runtime.reconcile()
        current = self.runtime._row("synthetic", 1)
        self.assertEqual("stopped", current["state"])
        self.assertEqual(row["fingerprint_json"], current["fingerprint_json"])

    def test_reprofile_reconcile_failure_keeps_separate_gate(self) -> None:
        """遗留登录无法收口时保留画像门禁，并阻止直接开始新登录。@return None。"""
        with self.database() as connection:
            connection.execute("UPDATE accounts SET cc2api_account_id=NULL WHERE id=1")
        row = self.runtime._row("synthetic", 1)
        self.runtime._update(row, container_id="legacy-container", generation=1, state="profile_reauth")
        atomic_json(self.runtime._root(row) / "runtime" / "execution.json", {
            "source": "login:old", "lease": None,
        })
        container = Mock()
        container.stop.side_effect = ValueError("synthetic stop failure")
        with patch.object(self.runtime, "_container", return_value=container):
            self.runtime.reconcile()
        current = self.runtime._row("synthetic", 1)
        self.assertEqual("reconcile", current["state"])
        self.assertTrue((self.runtime._root(row) / "runtime" / "execution.json").exists())
        self.runtime._update(current, state="profile_reauth_reconcile")
        with patch.object(self.runtime, "_container", return_value=container):
            with self.assertRaisesRegex(ValueError, "对账未完成"):
                self.runtime.maintenance(current["environment_id"], "reconcile")

    def test_reprofile_active_login_is_cleaned_without_losing_gate(self) -> None:
        """重启收口遗留登录后仍回到画像重授权门禁。@return None。"""
        with self.database() as connection:
            connection.execute("UPDATE accounts SET cc2api_account_id=NULL WHERE id=1")
        row = self.runtime._row("synthetic", 1)
        self.runtime._update(row, container_id="legacy-container", generation=1, state="profile_reauth")
        atomic_json(self.runtime._root(row) / "runtime" / "execution.json", {
            "source": "login:old", "lease": None,
        })
        container = Mock(status="running")
        with patch.object(self.runtime, "_container", return_value=container):
            self.runtime.reconcile()
        container.stop.assert_called_once_with(timeout=5)
        self.assertEqual("stopped", self.runtime._row("synthetic", 1)["state"])
        self.assertFalse((self.runtime._root(row) / "runtime" / "execution.json").exists())

    def test_ram_and_swap_limits_remain_frozen_when_global_budget_changes(self) -> None:
        """新账号使用选定总额度，后续全局预算不能改变既有身份或限额。

        :return: None
        """
        with patch.dict(os.environ, {"V3_ACCOUNT_MEMORY": "1536m", "V3_ACCOUNT_SWAP": "2048m"}):
            row = self.runtime._row("synthetic", 1)
        self._isolated_docker()
        with patch.object(self.runtime, "_make_room"), patch.object(self.runtime, "_sender_active", return_value=0), patch.object(self.runtime, "_ensure_version"):
            current, _ = self.runtime.ensure({"id": 1, "name": "synthetic", "upstream_socks5_host": "192.0.2.2", "upstream_socks5_port": 1080}, "2.1.280")
        limits = [call.kwargs for call in self.client.containers.run.call_args_list]
        self.assertEqual(sum(item["mem_limit"] for item in limits), 1536 * 1024**2)
        self.assertEqual(sum(item["memswap_limit"] for item in limits), 3584 * 1024**2)
        self.assertEqual(json.loads(row["fingerprint_json"]),
            {key: value for key, value in json.loads(current["fingerprint_json"]).items()
                if key not in ("system_profile", "computer_profile")})

    def test_old_fingerprint_missing_swap_preserves_no_swap(self) -> None:
        """已有记录缺 swap 时不能随新全局配置开放额外额度。

        :return: None
        """
        row = self.runtime._row("synthetic", 1)
        fingerprint = json.loads(row["fingerprint_json"])
        del fingerprint["swap"]
        self.runtime._update(row, fingerprint_json=json.dumps(fingerprint))
        self._isolated_docker()
        with patch.dict(os.environ, {"V3_ACCOUNT_SWAP": "2048m"}), patch.object(self.runtime, "_make_room"), patch.object(self.runtime, "_sender_active", return_value=0), patch.object(self.runtime, "_ensure_version"):
            self.runtime.ensure({"id": 1, "name": "synthetic", "upstream_socks5_host": "192.0.2.2", "upstream_socks5_port": 1080}, "2.1.280")
        limits = [call.kwargs for call in self.client.containers.run.call_args_list]
        self.assertEqual(sum(item["mem_limit"] for item in limits), 4 * 1024**3)
        self.assertTrue(all(item["memswap_limit"] == item["mem_limit"] for item in limits))

    def test_unlimited_swap_is_rejected_before_account_registration(self) -> None:
        """非法预算不能留下新账号环境记录。

        :return: None
        """
        with patch.dict(os.environ, {"V3_ACCOUNT_SWAP": "-1"}):
            with self.assertRaisesRegex(ValueError, "无限额"):
                self.runtime._row("synthetic", 1)
        with self.database() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM account_environments").fetchone()[0], 0)

    def test_quota_resume_preserves_evidence_and_aggregates_run_once(self) -> None:
        """两代 run 统计累加一次，抓包保留各代文件，续聊不污染 run 统计。

        :return: None
        """
        account = {"id": 1, "name": "synthetic"}
        flows = self.root / "flows" / "synthetic" / "1" / "resumed-run"
        old = self.runtime.execution_flows(account, "run:resumed-run:0", flows)
        (old / "stats.jsonl").write_text(json.dumps({"phase": "response", "flow_id": "old", "usage": {"input_tokens": 10, "output_tokens": 2}}) + "\n")
        (old / "capture.flow").write_bytes(b"old flow")
        atomic_json(old / "capture_index.json", {"entries": [{"flow_id": "old"}], "cc_versions": ["9.9.9"]})
        before = {path.name: path.read_bytes() for path in old.iterdir()}
        target = flows.resolve()
        new = self.runtime.execution_flows(account, "run:resumed-run:1", flows)
        self.assertEqual(target, flows.resolve())
        self.assertNotEqual(old, new)
        (new / "stats.jsonl").write_text(json.dumps({"phase": "response", "flow_id": "new", "usage": {"input_tokens": 20, "output_tokens": 3}}) + "\n")
        (new / "capture.flow").write_bytes(b"new flow")
        atomic_json(new / "capture_index.json", {"entries": [{"flow_id": "new"}], "cc_versions": ["9.9.9"]})
        continuation = self.runtime.execution_flows(account, "continue:sid:0", flows / "continue-sid")
        (continuation / "stats.jsonl").write_text(json.dumps({"flow_id": "continue", "usage": {"input_tokens": 1000}}) + "\n")
        atomic_json(continuation / "capture_index.json", {"entries": [{"flow_id": "continue"}]})
        with self.database() as connection:
            connection.execute("CREATE TABLE runs(id TEXT, deleted_at REAL, run_kind TEXT, flows_dir TEXT, capture_summary_path TEXT)")
            connection.execute("INSERT INTO runs VALUES('resumed-run',NULL,'capture',?,?)", (str(flows), str(flows / "capture_index.json")))
        with patch.object(main, "FLOWS_DIR", self.root / "flows"), patch.object(main, "get_db", self.database):
            stats = main.get_stats("resumed-run")
            capture = main.get_capture("resumed-run")
        self.assertEqual((30, 5, 2), (stats["tokens_in"], stats["tokens_out"], stats["requests"]))
        self.assertEqual(3, capture["index"]["total_flows"])
        self.assertEqual(2, len([item for item in capture["files"] if item["path"].endswith("capture.flow")]))
        self.assertEqual(before, {path.name: path.read_bytes() for path in old.iterdir()})

    def test_execution_flows_preserves_flat_history_and_rejects_wrong_binding(self) -> None:
        """迁入平铺证据不删除历史，跨目录链接继续拒绝。

        :return: None
        """
        account = {"id": 1, "name": "synthetic"}
        flows = self.root / "flows" / "synthetic" / "1" / "history-run"
        flows.mkdir(parents=True)
        (flows / "capture.flow").write_bytes(b"history")
        self.runtime.execution_flows(account, "run:history-run:0", flows)
        self.assertEqual(b"history", (flows / "capture.flow").read_bytes())
        wrong = flows.parent / "other-run"
        wrong.symlink_to(flows.resolve(), target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "绑定冲突"):
            self.runtime.execution_flows(account, "run:other-run:0", wrong)

    def test_quota_cursor_tracks_each_execution_file(self) -> None:
        """生产额度登记使用实际分代路径，同一续聊恢复保留旧游标。

        :return: None
        """
        account = {"id": 1, "name": "synthetic"}
        with self.database() as connection:
            connection.execute("CREATE TABLE quota_observation_cursors(source TEXT PRIMARY KEY,account_id INTEGER,identity TEXT,path TEXT,byte_offset INTEGER)")
        guard = main.QuotaGuard(Mock())
        flows = self.root / "flows" / "synthetic" / "1" / "run" / "continue-sid"
        runner = main.Runner.__new__(main.Runner)
        with patch.object(main, "account_runtime", self.runtime), patch.object(main, "quota_guard", guard), patch.object(main, "get_db", self.database), patch.object(main, "BENCH_DATA", self.root), patch.object(main, "HOST_BENCH_DATA", self.root), patch.object(guard, "_publish", return_value={"identity": "test-identity"}):
            for generation in range(2):
                runner._quota_mounts(account, "run", f"continue:sid:{generation}", flows)
        with self.database() as connection:
            cursors = [dict(row) for row in connection.execute("SELECT * FROM quota_observation_cursors ORDER BY source")]
        self.assertEqual(4, len(cursors))
        self.assertEqual(4, len({row["path"] for row in cursors}))
        for row in cursors:
            path = Path(row["path"])
            self.assertTrue((path.parent.parent if row["source"].startswith("cli:") else path.parent).is_dir())

    def test_stale_cleanup_cannot_stop_new_execution_in_same_container(self) -> None:
        """固定容器 ID 相同仍须匹配执行来源。@return None。"""
        row = self.runtime._row("synthetic", 1)
        row["container_id"] = "same-container"
        self.runtime.jobs[row["environment_id"]] = {"row": row, "token": "same-container:new"}
        self.runtime.cleanup("same-container:old")
        self.client.containers.get.assert_not_called()
        self.assertIn(row["environment_id"], self.runtime.jobs)

    def test_quota_cleanup_snapshot_cannot_stop_replacement_job(self) -> None:
        """实际 Runner 旧快照清理不得回退到容器 ID 并停止新代。@return None。"""
        row = self.runtime._row("synthetic", 1)
        row["container_id"] = "same-container"
        old = {"row": row, "token": "same-container:old", "run_id": "old-run"}
        new = {"row": row, "token": "same-container:new", "run_id": "new-run"}
        self.runtime.jobs[row["environment_id"]] = old

        class SwapLock:
            """在快照锁释放时模拟新执行注册。"""

            def __enter__(lock):
                """返回测试锁，参数为锁对象。"""
                return lock

            def __exit__(lock, *args):
                """替换执行；返回 False 以保留测试异常。"""
                self.runtime.jobs[row["environment_id"]] = new
                return False

        runner = main.Runner.__new__(main.Runner)
        with patch.object(self.runtime, "lock", SwapLock()), patch.object(main, "account_runtime", self.runtime):
            runner.cleanup_quota_run("old-run")
        self.client.containers.get.assert_not_called()
        self.assertIs(self.runtime.jobs[row["environment_id"]], new)
        self.runtime.cleanup("same-container")
        self.client.containers.get.assert_not_called()

    def test_repeated_rebuild_without_container_is_idempotent(self) -> None:
        """已移除的固定容器仍能重复维护，不能使用空容器 ID 生成句柄。@return None。"""
        row = self.runtime._row("synthetic", 1)
        with self.database() as connection:
            connection.execute("UPDATE accounts SET cc2api_account_id=NULL WHERE id=1")
        self.runtime.maintenance(row["environment_id"], "rebuild")
        self.runtime.maintenance(row["environment_id"], "rebuild")
        self.client.containers.get.assert_not_called()
        self.assertFalse(self.runtime.jobs)
        self.assertIsNone(self.runtime._row("synthetic", 1)["container_id"])

    def test_proxy_edit_replaces_stopped_container_without_resetting_home(self) -> None:
        """cc2api 编辑代理后自动同步并替换停止实例，持久身份不变。@return None。"""
        with self.database() as connection:
            for field in ("upstream_proxy_scheme", "upstream_socks5_host", "upstream_socks5_port", "upstream_socks5_user", "upstream_socks5_pass"):
                connection.execute(f"ALTER TABLE accounts ADD COLUMN {field} TEXT")
        containers = self._isolated_docker()
        row = self.runtime._row("synthetic", 1)
        self.runtime._update(row, generation=3, isolation_version=2,
            **{column: "old-" + role for role, column in ROLE_COLUMNS.items()})
        root = self.runtime._root(row)
        (root / "home").mkdir(parents=True)
        (root / "home/marker").write_text("preserved")
        atomic_json(self.runtime._sender_config(row), {"proxy_url": "http://old.invalid:80", "binding": {}})
        for role, column in ROLE_COLUMNS.items():
            containers[row[column]] = Mock(id=row[column], status="exited", labels=role_labels(self.runtime, row, role),
                attrs={"Mounts": [{"Type": "bind", "Source": str(self.root / "quota/1"),
                    "Destination": "/quota-accounts/1", "RW": False}] if role == "network" else []})
        old = list(containers.values())
        self.gateway._request.return_value = {"proxy_url": "http://u%40name:p%3Aword@new.invalid:8080", "auth_type": "oauth", "status": "active"}
        account = {"id": 1, "name": "synthetic", "cc2api_account_id": 7, "upstream_socks5_host": "old.invalid"}
        with patch("account_isolation.socket.getaddrinfo", return_value=[(None,None,None,None,("192.0.2.3",8080))]), patch.object(self.runtime, "_make_room"), patch.object(self.runtime, "_sender_active", return_value=0), patch.object(self.runtime, "_ensure_version"):
            current, _ = self.runtime.ensure(account, "2.1.280")
        for container in old:
            container.remove.assert_called_once_with()
        self.assertEqual(current["generation"], 4)
        self.assertEqual(json.loads(row["fingerprint_json"]),
            {key: value for key, value in json.loads(current["fingerprint_json"]).items()
                if key not in ("system_profile", "computer_profile")})
        self.assertEqual((root / "home" / "marker").read_text(), "preserved")
        self.assertEqual(self.client.containers.run.call_args_list[0].kwargs["environment"]["UPSTREAM_SOCKS5_USER"], "u@name")
        with self.database() as connection:
            saved = dict(connection.execute("SELECT * FROM accounts WHERE id=1").fetchone())
        self.assertEqual(self.runtime._proxy(saved), self.gateway._request.return_value["proxy_url"])

    def test_slow_other_account_setup_does_not_block_lease_heartbeat(self) -> None:
        """实际 ensure 在等待容器时，另一个账号仍能在正常周期续租。@return None。"""
        with self.database() as connection:
            connection.execute("INSERT INTO accounts(id,name,cc2api_account_id) VALUES(2,'other',NULL)")
        self.runtime.release_id = "test"
        self.client.images.get.return_value.attrs = {"Config": {"Labels": {"vibebench.product": "v3", "vibebench.role": "account", "vibebench.release": "test"}}}
        entered, finish, renewed = threading.Event(), threading.Event(), threading.Event()
        errors = []
        container = Mock(id="other-container", status="running")

        def exec_run(command):
            """模拟容器准备缓慢，最长等待十秒防止测试残留。"""
            entered.set()
            finish.wait(10)
            return SimpleNamespace(exit_code=0)

        container.exec_run.side_effect = exec_run
        self._isolated_docker(container)
        row = self.runtime._row("synthetic", 1)
        job = {"row": row, "account": {"cc2api_account_id": 7}, "claimed": True,
            "lease": {"owner": "run:healthy", "generation": "same-lease"}}
        self.runtime.jobs[row["environment_id"]] = job

        def heartbeat(*args):
            """成功续期并通知主测试。"""
            renewed.set()
            return {"lease": {"owner": "run:healthy", "generation": "same-lease", "expires_at": 9999999999}}

        self.gateway._request.side_effect = heartbeat

        def setup_other():
            """执行真实环境准备，记录线程异常。"""
            try:
                self.runtime.ensure({"id": 2, "name": "other", "upstream_socks5_host": "192.0.2.2", "upstream_socks5_port": 1080}, "2.1.280")
            except Exception as error:
                errors.append(error)

        with patch.object(self.runtime, "_make_room"), patch.object(self.runtime, "_sender_active", return_value=0), patch.object(self.runtime, "_ensure_version"):
            setup = threading.Thread(target=setup_other)
            setup.start()
            try:
                self.assertTrue(entered.wait(2))
                self.runtime.start()
                self.assertTrue(renewed.wait(6), "其它账号慢启动阻塞了心跳")
                self.assertFalse(job.get("heartbeat_failed"))
            finally:
                self.runtime.stopping.set()
                self.runtime.heartbeat.join(timeout=2)
                finish.set()
                setup.join(timeout=2)
        self.assertFalse(errors)

    def test_startup_prewarm_uses_enabled_binding_and_never_evicts(self) -> None:
        """预启动只选择启用账号，资源不足时保留其他账号。"""
        self.runtime.native_prewarm_account_id = 7
        self.runtime.limit = 1
        other = Mock()
        other.labels = {"vibebench.role": "account", "vibebench.environment": "other"}
        self.client.containers.list.return_value = [other]
        with patch.object(self.runtime, "ensure", side_effect=lambda *args, **kwargs:
                self.runtime._make_room({"environment_id": "target"}, allow_eviction=not kwargs["startup_prewarm"])) as ensure:
            self.runtime._prewarm_startup()
        ensure.assert_called_once()
        self.assertEqual(ensure.call_args.args[0]["cc2api_account_id"], 7)
        self.assertTrue(ensure.call_args.kwargs["startup_prewarm"])
        self.assertFalse(ensure.call_args.kwargs["require_quota_mount"])
        other.stop.assert_not_called()
        with self.runtime.database() as connection:
            connection.execute("UPDATE accounts SET enabled=0 WHERE id=1")
        with patch.object(self.runtime, "ensure") as ensure:
            self.runtime._prewarm_startup()
        ensure.assert_not_called()

    def test_drain_timeout_releases_gate_without_stopping_accepted_api(self) -> None:
        """排空失败时 CLI 未启动，不得截断已接受的流。@return None。"""
        row = self.runtime._row("synthetic", 1)
        row["container_id"] = "accepted-api-container"
        lease = {"owner": "run:test", "generation": "lease-generation"}
        self.gateway._request.return_value = {"active": 1, "lease": lease}
        with patch("account_runtime.time.monotonic", side_effect=[0, 0, 121]):
            with self.assertRaisesRegex(ValueError, "既有请求未完成"):
                self.runtime.claim(row, {"id": 1, "name": "synthetic", "cc2api_account_id": 7}, "run:test", exclusive=True)
        self.client.containers.get.assert_not_called()
        self.assertEqual(self.gateway._request.call_args.args[2]["operation"], "release")
        self.assertFalse(self.runtime.jobs)

    def test_shared_warmup_claims_while_api_is_active_and_waiting(self) -> None:
        """养号与 API 独立，认领与释放均不检查发送器空闲。@return None。"""
        row = self.runtime._row("synthetic", 1)
        row["container_id"] = "container"
        lease = {"owner": "warmup:test", "generation": "shared", "exclusive": False}
        self.gateway._request.side_effect = lambda method, path, *args: {
            "active": 2, "waiting": 1, "lease": None if method == "GET" else lease}
        with patch.object(self.runtime, "_running_sender_active") as sender:
            job = self.runtime.claim(row, {"cc2api_account_id": 7}, "warmup:test", idle_only=True)
            self.assertFalse(job["exclusive"])
            self.assertFalse(json.loads((self.runtime._root(row) / "runtime" / "execution.json").read_text())["exclusive"])
            with self.assertRaisesRegex(ValueError, "其它工作"):
                self.runtime.claim(row, {"cc2api_account_id": 7}, "run:other")
            self.runtime.release(job)
            sender.assert_not_called()
        self.assertIn("prepare-cli", [call.args[2]["operation"] for call in self.gateway._request.call_args_list if len(call.args) > 2])
        self.client.containers.get.assert_not_called()
        self.assertFalse(self.runtime.jobs)

    def _shared_gateway(self) -> dict:
        """模拟按来源更新的共享租约，返回全量 holder 而非任意首项。@return 租约登记。"""
        holders = {}

        def request(method, path, body=None):
            """保留兄弟租约用于核对释放和续期。@return 全量门禁快照。"""
            if body:
                owner = body['owner']
                if body['operation'] == 'prepare-cli-shared':
                    holders[owner] = {'owner':owner, 'generation':'generation-'+owner,
                        'exclusive':False, 'shared_cli':True, 'expires_at':9999999999, 'phase':'prepared'}
                else:
                    self.assertEqual(holders[owner]['generation'], body['generation'])
                    if body['operation'] == 'release':
                        del holders[owner]
                    elif body['operation'] == 'claim':
                        holders[owner]['phase'] = 'claimed'
            return {'lease':next(iter(holders.values()), None), 'holders':list(holders.values()), 'active':2}

        self.gateway._request.side_effect = request
        return holders

    def test_parallel_cli_claims_share_capacity_and_release_the_exact_holder(self) -> None:
        """第二个作业取得自己的租约，释放第一个不会删除第二个或放大容量。@return None。"""
        holders = self._shared_gateway()
        row = self.runtime._row('synthetic', 1)
        row['container_id'] = 'container'
        account = {'id':1, 'name':'synthetic', 'cc2api_account_id':7}
        first = self.runtime.claim(row, account, 'run:first', shared_cli=True)
        second = self.runtime.claim(row, account, 'run:second', shared_cli=True)
        self.assertEqual('run:second', second['lease']['owner'])
        self.assertEqual(2, len(self.runtime.environment_jobs(row['environment_id'])))
        self.assertFalse((self.runtime._root(row)/'runtime/execution.json').exists())
        with self.assertRaisesRegex(ValueError, '槽位已满'):
            self.runtime.claim(row, account, 'run:third', shared_cli=True)
        with self.assertRaisesRegex(ValueError, '其它工作'):
            self.runtime.claim(row, account, 'login:exclusive', exclusive=True)
        self.runtime.release(first)
        self.assertEqual({'run:second'}, set(holders))
        self.assertEqual([second], self.runtime.environment_jobs(row['environment_id']))
        self.runtime._lease(second, 'heartbeat')
        self.runtime.release(second)
        self.assertFalse(self.runtime.jobs)
        self.assertFalse(self.runtime._execution_records(row))

    def test_parallel_cli_quota_overrides_preserve_shared_home_and_each_other(self) -> None:
        """两条采集命令各写自己的会话覆盖文件，不互相恢复或改写账号设置。@return None。"""
        self._shared_gateway()
        row = self.runtime._row('synthetic', 1)
        account = {'id':1, 'name':'synthetic', 'cc2api_account_id':7}
        root = self.runtime._root(row)
        original = {'statusLine':{'type':'command','command':'printf original'}, 'model':'unchanged'}
        atomic_json(root/'home/.claude/settings.json', original)
        jobs = []
        for name in ('first', 'second'):
            job = self.runtime.claim(row, account, 'run:'+name, shared_cli=True)
            job['settings_override'] = 'runtime/jobs/'+name+'/settings.json'
            atomic_json(root/job['settings_override'], original)
            flow = root/'flows'/name
            flow.mkdir(parents=True)
            self.runtime._install_cli_quota(job, '/home/node/projects/'+name, flow, 'identity')
            jobs.append(job)
        first_path = root/jobs[0]['settings_override']
        saved = first_path.read_bytes()
        self.assertNotEqual(json.loads(saved)['statusLine']['command'],
            json.loads((root/jobs[1]['settings_override']).read_text())['statusLine']['command'])
        self.runtime.release(jobs[1])
        self.assertEqual(saved, first_path.read_bytes())
        self.assertEqual(original, json.loads((root/'home/.claude/settings.json').read_text()))
        self.runtime.release(jobs[0])

    def test_parallel_cli_reconcile_reads_and_releases_all_persisted_sources(self) -> None:
        """重启对账遍历两个来源，不能只收口首个 lease 或忽略第二个登记。@return None。"""
        holders = self._shared_gateway()
        row = self.runtime._row('synthetic', 1)
        row['container_id'] = 'container'
        account = {'id':1, 'name':'synthetic', 'cc2api_account_id':7}
        self.runtime.claim(row, account, 'run:first', shared_cli=True)
        self.runtime.claim(row, account, 'run:second', shared_cli=True)
        self.runtime.jobs.clear()
        container = Mock(status='running')
        seen = []

        def cleanup(token):
            """仅替换已由独立 Docker 实验覆盖的进程控制。@param token 执行 token。@return None。"""
            job = self.runtime.job_for_container(token)
            seen.append(job['source'])
            self.runtime.release(job)

        with patch.object(self.runtime, 'cleanup', side_effect=cleanup):
            self.runtime._reconcile_shared_executions(row, container)
        self.assertEqual({'run:first','run:second'}, set(seen))
        self.assertFalse(holders)
        self.assertFalse(self.runtime.jobs)
        self.assertFalse(self.runtime._execution_records(row))

    def test_unregistered_persisted_cli_prevents_new_shared_admission(self) -> None:
        """遗留文件不能因为内存登记丢失而被当成空闲槽位。@return None。"""
        self._shared_gateway()
        row = self.runtime._row('synthetic', 1)
        account = {'id':1, 'name':'synthetic', 'cc2api_account_id':7}
        first = self.runtime.claim(row, account, 'run:first', shared_cli=True)
        self.runtime._remove_job(first)
        with self.assertRaisesRegex(ValueError, '遗留共享执行'):
            self.runtime.claim(row, account, 'run:next', shared_cli=True)

    def test_idle_maintenance_refuses_api_waiting(self) -> None:
        """停机仍不能排空低优先级之前的 API 等待请求。@return None。"""
        row = self.runtime._row("synthetic", 1)
        self.gateway._request.return_value = {"active": 0, "waiting": 1, "lease": None}
        with self.assertRaisesRegex(ValueError, "顺延"):
            self.runtime.claim(row, {"cc2api_account_id": 7}, "idle:test", idle_only=True, exclusive=True)
        self.gateway._request.assert_called_once_with("GET", "/admin/runtime/accounts/7/lease")
        self.assertFalse(self.runtime.jobs)

    def test_shared_cleanup_and_restart_leave_api_container_running(self) -> None:
        """重启通过持久执行句柄只收口 CLI，不能停止独立 API。@return None。"""
        row = self.runtime._row("synthetic", 1)
        self.runtime._update(row, container_id="container", generation=4, state="ready")
        lease = {"owner": "run:shared", "generation": "shared", "exclusive": False}
        self.gateway._request.return_value = {"active": 3, "waiting": 1, "lease": lease}
        job = self.runtime.claim(row, {"cc2api_account_id": 7}, "run:shared")
        job["handle"] = "synthetic-handle"
        self.runtime.register_exec(job["token"], "old-cli-exec")
        (self.runtime._root(row) / "runtime" / "job-synthetic-handle.pid").write_text("200")
        container = Mock(status="running")
        container.exec_run.return_value = SimpleNamespace(exit_code=1)
        self.client.api.exec_inspect.side_effect = [{"Running": True}] + [{"Running": False}] * 6
        self.runtime.jobs.clear()
        with patch.object(self.runtime, "_container", return_value=container), patch.object(self.runtime, "_configure_network_context"), patch.object(self.runtime, "_running_sender_active") as sender:
            self.runtime.reconcile()
            sender.assert_not_called()
        container.stop.assert_not_called()
        container.exec_run.assert_any_call(["kill", "-TERM", "--", "-200"])
        self.assertEqual(self.runtime._row("synthetic", 1)["state"], "ready")
        self.assertFalse((self.runtime._root(row) / "runtime" / "execution.json").exists())

    def test_shared_heartbeat_failure_blocks_cli_without_stopping_api(self) -> None:
        """租约失联后只隔离 CLI，旧心跳不能收口替代作业。@return None。"""
        row = self.runtime._row("synthetic", 1)
        self.runtime._update(row, container_id="container", state="ready")
        lease = {"owner": "run:shared", "generation": "shared", "exclusive": False}
        self.gateway._request.return_value = {"active": 1, "lease": lease}
        job = self.runtime.claim(row, {"cc2api_account_id": 7}, "run:shared")
        container = Mock(status="running")
        container.exec_run.return_value = SimpleNamespace(exit_code=1)
        self.gateway._request.side_effect = OSError("synthetic unavailable")
        with patch.object(self.runtime, "_container", return_value=container), patch.object(self.runtime, "_configure_network_context"):
            self.runtime._renew_job(job)
        container.stop.assert_not_called()
        self.assertEqual(self.runtime._row("synthetic", 1)["state"], "cli_reconcile")
        self.assertTrue((self.runtime._root(row) / "runtime" / "execution.json").exists())
        with self.assertRaisesRegex(ValueError, "对账"):
            self.runtime.claim(row, {"cc2api_account_id": 7}, "run:new")
        replacement = {"row": row, "token": "container:new"}
        self.runtime.jobs[row["environment_id"]] = replacement
        with patch.object(self.runtime, "cleanup") as cleanup:
            self.runtime._renew_job(job)
            cleanup.assert_not_called()
        self.assertIs(self.runtime.jobs[row["environment_id"]], replacement)

    def test_shared_recorder_failure_preserves_api_and_fences_next_cli(self) -> None:
        """诊断撤销失败不得停止账号发送器或放行下一 CLI。@return None。"""
        row = self.runtime._row("synthetic", 1)
        row["container_id"] = "container"
        self.gateway._request.return_value = {"active": 1, "lease": {"owner": "run:shared", "generation": "shared"}}
        job = self.runtime.claim(row, {"cc2api_account_id": 7}, "run:shared")
        container = Mock()
        container.exec_run.return_value = SimpleNamespace(exit_code=1)
        with patch.object(self.runtime, "_container", return_value=container), patch.object(self.runtime, "_configure_network_context", side_effect=ValueError("synthetic network failure")):
            with self.assertRaisesRegex(ValueError, "network failure"):
                self.runtime.cleanup(job["token"])
        container.stop.assert_not_called()
        self.assertEqual(row["state"], "cli_reconcile")
        self.assertFalse(self.runtime.jobs)

    def test_stale_persistent_shared_execution_cannot_stop_current_container(self) -> None:
        """旧落盘代次不得清理新容器上的 CLI 或 API。@return None。"""
        row = self.runtime._row("synthetic", 1)
        self.runtime._update(row, container_id="new-container", generation=2, state="ready")
        atomic_json(self.runtime._root(row) / "runtime" / "execution.json", {
            "source": "run:old", "exclusive": False, "container_id": "old-container", "generation": 1})
        container = Mock(status="running")
        with patch.object(self.runtime, "_container", return_value=container):
            self.runtime.reconcile()
        container.stop.assert_not_called()
        container.exec_run.assert_not_called()
        self.assertEqual(self.runtime._row("synthetic", 1)["state"], "cli_reconcile")

    def test_legacy_execution_recovery_retains_exclusive_behavior(self) -> None:
        """旧记录没有模式，仍按排他执行保守收口。@return None。"""
        row = self.runtime._row("synthetic", 1)
        self.runtime._update(row, container_id="legacy-container", generation=1, state="ready")
        atomic_json(self.runtime._root(row) / "runtime" / "execution.json", {"source": "login:old", "lease": None})
        container = Mock(status="running")
        with patch.object(self.runtime, "_container", return_value=container):
            self.runtime.reconcile()
        container.stop.assert_called_once_with(timeout=5)
        self.assertEqual(self.runtime._row("synthetic", 1)["state"], "stopped")

    def test_api_transport_never_installs_cli_and_preserves_cli_reconciliation(self) -> None:
        """CLI 安装失败或待对账不应阻止健康发送器。@return None。"""
        containers = self._isolated_docker()
        row = self.runtime._row("synthetic", 1)
        self.runtime._update(row, isolation_version=2, generation=1, state="cli_reconcile",
            **{column: role for role, column in ROLE_COLUMNS.items()})
        configuration = {"proxy_url": "", "binding": {"account_id": 7}, "quota_identity": ""}
        atomic_json(self.runtime._sender_config(row), configuration)
        for role in ROLE_COLUMNS:
            container = Mock(status="running", labels=role_labels(self.runtime, row, role),
                attrs={"Mounts": [{"Type": "bind", "Source": str(self.root / "quota/1"),
                    "Destination": "/quota-accounts/1", "RW": False}] if role == "network" else []})
            container.exec_run.return_value = SimpleNamespace(exit_code=0)
            containers[role] = container
        self.gateway._request.return_value = {"proxy_url": "", "auth_type": "oauth", "status": "active"}
        account = {"id": 1, "name": "synthetic", "cc2api_account_id": 7,
            "upstream_proxy_scheme": "socks5", "upstream_socks5_host": "", "upstream_socks5_port": 1080,
            "upstream_socks5_user": "", "upstream_socks5_pass": ""}
        with patch.object(self.runtime, "_sender_active", return_value=2), patch.object(self.runtime, "_ensure_version", side_effect=ValueError("CLI unavailable")) as installer:
            self.assertEqual(self.runtime.transport(account, "9.9.9"), configuration["binding"])
            # V2 路由也用本账号的 sender。准备传输时应保留其独立的事件源配置。
            configuration["tui_v2"] = {"max_reservations": 2}
            atomic_json(self.runtime._sender_config(row), configuration)
            self.gateway._request.return_value["request_backend"] = "tui_v2"
            self.assertEqual(self.runtime.transport(account, "9.9.9"), configuration["binding"])
            self.assertEqual(json.loads(self.runtime._sender_config(row).read_text()), configuration)
            installer.assert_not_called()
        self.assertEqual(self.runtime._row("synthetic", 1)["state"], "cli_reconcile")

    def test_compatible_rollout_binding_initializes_the_quota_identity(self) -> None:
        """旧账号首次接单同步原额度身份，保持已核验的发送器与代次。@return 无。"""
        row = self.runtime._row("synthetic", 1)
        self.runtime._update(row, isolation_version=2, generation=3, state="ready",
            **{column: role for role, column in ROLE_COLUMNS.items()})
        binding = {"account_id": 7, "environment_id": row["environment_id"], "generation": 3, "release_id": "ci-1-1"}
        configuration = {"proxy_url": "", "binding": binding, "quota_identity": ""}
        self.runtime._write_sender_config(row, configuration)
        self.runtime.quota_identity = lambda account: "synthetic-quota-owner"
        self.gateway._request.return_value = {"proxy_url": "", "auth_type": "oauth", "status": "active"}
        account = {"id": 1, "name": "synthetic", "cc2api_account_id": 7,
            "upstream_socks5_host": "", "upstream_socks5_port": 1080}
        with (
            patch.dict(os.environ, {"V3_UPDATE_GATE_DIR": str(self.root)}),
            patch("account_runtime.compatible_account_origin", return_value={"release": "ci-1-1"}),
            patch("account_runtime.role_container", return_value=Mock(status="running")),
            patch("account_runtime.role_release", return_value="ci-1-1"),
            patch.object(self.runtime, "ensure") as ensure,
        ):
            self.assertEqual(binding, self.runtime.transport(account, "1.0.0"))
            self.assertEqual("synthetic-quota-owner", self.runtime.read_sender_configuration(row)["quota_identity"])
            ensure.assert_not_called()

    def test_default_memory_is_unlimited_for_missing_and_empty_configuration(self) -> None:
        """默认及空部署值创建无限角色，身份与CPU/PID保持有效。@return None。"""
        self._isolated_docker()
        with patch.dict(os.environ, {'V3_ACCOUNT_MEMORY': ''}), \
                patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sender_active', return_value=0):
            row, _ = self.runtime.ensure({'id': 1, 'name': 'synthetic',
                'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080})
        self.assertEqual(json.loads(row['fingerprint_json'])['mem'], 'unlimited')
        for item in self.client.containers.run.call_args_list:
            self.assertEqual((item.kwargs['mem_limit'], item.kwargs['memswap_limit']), (0, -1))
        with patch.dict(os.environ):
            os.environ.pop('V3_ACCOUNT_MEMORY', None)
            self.assertEqual(json.loads(self.runtime._row('second')['fingerprint_json'])['mem'], 'unlimited')

    def test_unlimited_policy_migrates_idle_native_and_preserves_applied_identity(self) -> None:
        """有限native空闲重建后取消内存上限，CPU策略及HOME保持。@return None。"""
        self._isolated_docker()
        self.client.images.get.return_value.attrs['Config']['Labels']['vibebench.native-runtime'] = '293-raw-1'
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7,
            'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080}
        configuration = {'auth_type': 'oauth', 'status': 'active', 'proxy_url': '',
            'request_backend': 'native293', 'concurrency': 2}
        self.gateway._request.return_value = configuration
        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sync_proxy'), \
                patch.object(self.runtime, '_sender_active', return_value=0), \
                patch.object(self.runtime, '_notify_native_preparation'), \
                patch.dict(os.environ, {'V3_NATIVE_SENDER_MEMORY': '1024m'}):
            original, _ = self.runtime.ensure(account)
            before = json.loads(original['fingerprint_json'])
            marker = self.runtime._root(original) / 'home/preserved-session'
            marker.write_text('original-session')
            saved = self.runtime._root(original) / 'runtime/cpu-resources.json'
            atomic_json(saved, {'schema_version': 1, 'environment_id': original['environment_id'],
                'account_id': 1, 'revision': str(uuid.uuid4()),
                'nano_cpus': {'cli': 1200000000, 'sender': 1700000000, 'network': 400000000}})
            cpu_bytes = saved.read_bytes()
            # 合成网关提供真实维护claim/release所需的租约合同。
            lease = {'owner': None, 'generation': 'lease-generation'}
            def gateway(method, path, payload=None, **kwargs):
                """维护期间返回原账号配置和唯一租约。@return 当前合同对象。"""
                if path.endswith('/config'):
                    return configuration
                if method == 'POST':
                    lease['owner'] = payload['owner']
                return {'active': 0, 'waiting': 0, 'lease': dict(lease) if lease['owner'] else None}
            self.gateway._request.side_effect = gateway
            with patch.dict(os.environ, {'V3_ACCOUNT_MEMORY': 'unlimited', 'V3_NATIVE_SENDER_MEMORY': ''}):
                current, _ = self.runtime.ensure(account, prepare_sender=False)
            self.assertEqual(current['environment_id'], original['environment_id'])
            self.assertGreater(current['generation'], original['generation'])
            expected = {**before, 'mem': 'unlimited', 'native_sender_memory': 'unlimited'}
            self.assertEqual(json.loads(current['fingerprint_json']), expected)
            native = json.loads(self.runtime._sender_config(current).read_text())['native']
            self.assertEqual((native['memory_mib'], native['max_workers']), (0, 4))
            self.assertEqual(marker.read_text(), 'original-session')
            self.assertEqual(saved.read_bytes(), cpu_bytes)
            created = self.client.containers.run.call_args_list[-3:]
            self.assertTrue(all((x.kwargs['mem_limit'], x.kwargs['memswap_limit']) == (0, -1) for x in created))
            self.assertEqual({x.kwargs['labels']['vibebench.role']: x.kwargs['nano_cpus'] for x in created},
                {'account': 1200000000, 'account-sender': 1700000000, 'account-network': 400000000})

    def test_memory_migration_defers_cli_api_and_background_activity(self) -> None:
        """活动CLI/API和预启动均保留有限角色，原执行记录保持。@return None。"""
        containers = self._isolated_docker()
        account = {'id': 1, 'name': 'synthetic', 'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080}
        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sender_active', return_value=0):
            row, _ = self.runtime.ensure(account, prepare_sender=False)
            before = row['fingerprint_json']
            with patch.dict(os.environ, {'V3_ACCOUNT_MEMORY': 'unlimited'}):
                self.runtime.jobs[row['environment_id']] = {'row': row, 'source': 'original-work'}
                current, _ = self.runtime.ensure(account, prepare_sender=False)
                self.assertEqual(current['fingerprint_json'], before)
                self.runtime.jobs.clear()
                with patch.object(self.runtime, '_running_sender_active', return_value=1):
                    current, _ = self.runtime.ensure(account, prepare_sender=False)
                    self.assertEqual(current['fingerprint_json'], before)
                with patch('account_runtime.update_open', return_value=False):
                    current, _ = self.runtime.ensure(account, prepare_sender=False)
                    self.assertEqual(current['fingerprint_json'], before)
                with self.assertRaises(RuntimeBusy):
                    self.runtime.ensure(account, startup_prewarm=True)
                self.assertEqual(self.runtime._row('synthetic', 1)['fingerprint_json'], before)
        self.assertEqual(self.client.containers.run.call_count, 3)
        for container in containers.values():
            container.stop.assert_not_called()

    def test_memory_migration_failure_retains_budget_and_requires_reconciliation(self) -> None:
        """旧角色移除中断时保留有限画像及明确对账状态。@return None。"""
        self._isolated_docker()
        account = {'id': 1, 'name': 'synthetic', 'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080}
        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sender_active', return_value=0):
            row, _ = self.runtime.ensure(account, prepare_sender=False)
            with patch.dict(os.environ, {'V3_ACCOUNT_MEMORY': 'unlimited'}), \
                    patch.object(self.runtime, 'maintenance', side_effect=OSError('合成移除中断')):
                with self.assertRaises(OSError):
                    self.runtime.ensure(account, prepare_sender=False)
        saved = self.runtime._row('synthetic', 1)
        self.assertEqual(saved['fingerprint_json'], row['fingerprint_json'])
        self.assertEqual(saved['state'], 'reconcile')
        self.assertEqual(self.client.containers.run.call_count, 3)

    def test_cli_prepares_finite_native_selection_without_sender_budget(self) -> None:
        """有限账号首次与停止布局能准备CLI，API仍在投递前拒绝缺失预算。@return None。"""
        containers = self._isolated_docker()
        row = self.runtime._row('synthetic', 1)
        self.runtime._update(row, fingerprint_json=json.dumps({**json.loads(row['fingerprint_json']), 'mem': '1536m'}))
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7,
            'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080}
        self.gateway._request.return_value = {'auth_type': 'oauth', 'status': 'active', 'proxy_url': '',
            'request_backend': 'native293', 'concurrency': 4}
        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sync_proxy'), \
                patch.object(self.runtime, '_sender_active', return_value=0), \
                patch.object(self.runtime, '_notify_native_preparation') as notify, \
                patch.dict(os.environ, {'V3_NATIVE_SENDER_MEMORY': ''}):
            with self.assertRaises(NativePreparationBlocked) as raised:
                self.runtime.transport(account, '2.1.293')
            self.assertEqual('native_sender_budget_missing', raised.exception.reason)
            self.client.containers.run.assert_not_called()
            prepared, _ = self.runtime.ensure(account, prepare_sender=False)
            initial = {key: prepared[column] for key, column in ROLE_COLUMNS.items()}
            configuration = json.loads(self.runtime._sender_config(prepared).read_text())
            self.assertIsNone(configuration['native'])
            self.assertEqual(7, configuration['binding']['account_id'])
            limits = {item.kwargs['labels']['vibebench.role']: item.kwargs['mem_limit'] // 1024 ** 2
                for item in self.client.containers.run.call_args_list}
            self.assertEqual({'account-network': 256, 'account-sender': 128, 'account': 1152}, limits)
            for container in containers.values():
                container.status = 'exited'
                container.start.side_effect = lambda target=container: setattr(target, 'status', 'running')
            self.runtime._update(prepared, state='stopped')
            restored, _ = self.runtime.ensure(account, prepare_sender=False)
            self.assertEqual(initial, {key: restored[column] for key, column in ROLE_COLUMNS.items()})
            self.assertEqual(prepared['generation'] + 1, restored['generation'])
            with self.assertRaises(NativePreparationBlocked):
                self.runtime.transport(account, '2.1.293')
            notify.assert_not_called()
        self.assertEqual(3, self.client.containers.run.call_count)

    def test_cli_keeps_running_layout_when_sender_exceeds_account_total(self) -> None:
        """API活动中CLI保持原布局，目标发送器侵占角色预算时独立拒绝。@return None。"""
        containers = self._isolated_docker()
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7,
            'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080}
        self.gateway._request.return_value = {'auth_type': 'oauth', 'status': 'active', 'proxy_url': '',
            'request_backend': 'native293', 'concurrency': 4}
        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sync_proxy'), \
                patch.object(self.runtime, '_sender_active', return_value=2), \
                patch.dict(os.environ, {'V3_NATIVE_SENDER_MEMORY': '4g'}):
            row, _ = self.runtime.ensure(account, prepare_sender=False)
            original = self.runtime._sender_config(row).read_bytes()
            repeated, _ = self.runtime.ensure(account, prepare_sender=False)
            self.assertEqual(row['generation'], repeated['generation'])
            self.assertEqual(original, self.runtime._sender_config(repeated).read_bytes())
            with self.assertRaises(NativePreparationBlocked) as raised:
                self.runtime.transport(account, '2.1.293')
            self.assertEqual('account_memory_insufficient', raised.exception.reason)
        for container in containers.values():
            container.stop.assert_not_called()
            container.remove.assert_not_called()
        self.assertEqual(3, self.client.containers.run.call_count)

    def test_review_reaches_cli_handoff_with_native_selection_and_no_sender_budget(self) -> None:
        """真实评审入口先准备基础CLI，发送器预算不会阻断串行资源交接。@return None。"""
        self._isolated_docker()
        row = self.runtime._row('synthetic', 1)
        self.runtime._update(row, fingerprint_json=json.dumps({**json.loads(row['fingerprint_json']), 'mem': '1536m'}))
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7,
            'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080}
        self.gateway._request.return_value = {'auth_type': 'oauth', 'status': 'active', 'proxy_url': '',
            'request_backend': 'native293', 'concurrency': 4}
        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sync_proxy'), \
                patch.object(self.runtime, '_sender_active', return_value=0), \
                patch.object(self.runtime.reviews, 'serial_layout', side_effect=RuntimeBusy('已进入CLI资源交接')) as handoff, \
                patch.dict(os.environ, {'V3_NATIVE_SENDER_MEMORY': ''}):
            with self.assertRaisesRegex(RuntimeBusy, '已进入CLI资源交接'):
                self.runtime.reviews.start_run(account, {}, 'review-proof', {'QUOTA_SOURCE': 'review:proof'}, {})
        self.assertEqual(3, self.client.containers.run.call_count)
        self.assertEqual('ready', self.runtime._row('synthetic', 1)['state'])
        handoff.assert_called_once()

    def test_cli_preserves_applied_native_budget_flags_and_workers(self) -> None:
        """部署预算和并发变化不经CLI改动已生效原生池或补位开关。@return None。"""
        containers = self._isolated_docker()
        self.runtime.native_prewarm_account_id = 7
        self.client.images.get.return_value.attrs['Config']['Labels']['vibebench.native-runtime'] = '293-raw-1'
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7,
            'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080}
        configuration = {'auth_type': 'oauth', 'status': 'active', 'proxy_url': '',
            'request_backend': 'native293', 'concurrency': 3}
        self.gateway._request.return_value = configuration
        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sync_proxy'), \
                patch.object(self.runtime, '_sender_active', return_value=1), \
                patch.object(self.runtime, '_notify_native_preparation'), \
                patch.dict(os.environ, {'V3_NATIVE_SENDER_MEMORY': '1536m'}):
            row, _ = self.runtime.ensure(account)
            original, fingerprint = self.runtime._sender_config(row).read_bytes(), row['fingerprint_json']
            configuration['concurrency'] = 4
            with patch.dict(os.environ, {'V3_NATIVE_SENDER_MEMORY': ''}):
                preserved, _ = self.runtime.ensure(account, prepare_sender=False)
                self.assertEqual(row['generation'], preserved['generation'])
                self.assertEqual(fingerprint, preserved['fingerprint_json'])
                self.assertEqual(original, self.runtime._sender_config(preserved).read_bytes())
                with self.assertRaises(NativePreparationBlocked):
                    self.runtime.ensure(account)
        for container in containers.values():
            container.stop.assert_not_called()
        self.assertEqual(3, self.client.containers.run.call_count)

    def test_cli_rejects_corrupt_or_missing_applied_sender_configuration(self) -> None:
        """现有角色缺配置或冻结预算矛盾时拒绝，不能借CLI准备重写现场。@return None。"""
        self._isolated_docker()
        row = self.runtime._row('synthetic', 1)
        self.runtime._update(row, isolation_version=2, container_id='missing-role')
        with self.assertRaisesRegex(ValueError, '配置缺失'):
            self.runtime._applied_native_sender(row)
        atomic_json(self.runtime._sender_config(row), {'native': {'binary_path': '/usr/local/bin/ccrb-runtime',
            'work_root': '/native', 'memory_mib': 1536, 'max_workers': 6}})
        with self.assertRaisesRegex(ValueError, '冻结预算'):
            self.runtime._applied_native_sender(row)
        self.client.containers.run.assert_not_called()

    def test_foreign_terminal_kernel_record_blocks_layout_rebuild_before_stop(self) -> None:
        """另一个账号的已完成记录在任何角色停止之前被拒绝。@return None。"""
        self._isolated_docker()
        labels = self.client.images.get.return_value.attrs['Config']['Labels']
        labels['vibebench.native-runtime'] = '293-raw-1'
        account = {'id':1,'name':'synthetic','cc2api_account_id':7,
            'upstream_socks5_host':'192.0.2.2','upstream_socks5_port':1080}
        self.gateway._request.return_value = {'auth_type':'oauth','status':'active','proxy_url':'',
            'request_backend':'native293','concurrency':3}
        with patch.object(self.runtime,'_make_room'), patch.object(self.runtime,'_sync_proxy'), \
                patch.object(self.runtime,'_sender_active',return_value=0), \
                patch.object(self.runtime,'_notify_native_preparation'), \
                patch.dict(os.environ,{'V3_NATIVE_SENDER_MEMORY':'1536m'}):
            row, _ = self.runtime.ensure(account)
            original = row['generation']
            path = self.runtime._root(row) / 'runtime/native-kernel-upgrade.json'
            atomic_json(path, {'state':'active','account_id':8,'current':{'release':'v0.1.0-beta.6'}})
            labels['vibebench.native-runtime-versions'] = '2.1.280,2.1.293'
            with patch.object(self.runtime,'_stop_environment') as stop:
                with self.assertRaisesRegex(ValueError,'归属不符'):
                    self.runtime.ensure(account)
                stop.assert_not_called()
            self.assertEqual(self.runtime._row('synthetic',1)['generation'], original)
            self.assertEqual(json.loads(path.read_text())['account_id'],8)

    def test_stopped_choices_migrate_without_start_and_next_cli_gets_target_layout(self) -> None:
        """停止时清除历史双版选择，后续 CLI 唤醒使用单 293 布局。@return None。"""
        containers = self._isolated_docker()
        labels = self.client.images.get.return_value.attrs['Config']['Labels']
        labels['vibebench.native-runtime'] = '293-raw-1'
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7,
            'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080}
        def gateway(method, path, body=None):
            """提供固定后端及空闲门禁。@return 权威配置或租约。"""
            return {'active':0,'waiting':0,'lease':None} if path.endswith('/lease') else {
                'auth_type':'oauth','status':'active','proxy_url':'','request_backend':'native293','concurrency':3}
        self.gateway._request.side_effect = gateway
        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sync_proxy'), \
                patch.object(self.runtime, '_sender_active', return_value=0), \
                patch.object(self.runtime, '_notify_native_preparation'), \
                patch.dict(os.environ, {'V3_NATIVE_SENDER_MEMORY':'1536m'}):
            row, _ = self.runtime.ensure(account)
            for container in containers.values():
                container.status = 'exited'
            self.runtime._update(row, state='stopped')
            config = json.loads(self.runtime._sender_config(row).read_text())
            config['native']['runtimes'] = {'2.1.280': {'binary_path': '/usr/local/bin/ccrb-runtime-280'}}
            config['native'].update(release={'release':'v0.1.0-beta.6','launcher_sha256':'a'*64}, kernel_generation='old')
            atomic_json(self.runtime._sender_config(row), config)
            record = self.runtime._root(row) / 'runtime/native-kernel-upgrade.json'
            atomic_json(record, {'account_id':7,'state':'active','current':config['native']['release']})
            self.runtime._migrate_stopped_native(row)
            self.assertEqual(row['state'], 'stopped')
            self.assertEqual(self.client.containers.run.call_count, 3)
            self.assertIsNone(json.loads(record.read_text())['current'])
            self.assertNotIn('release', json.loads(self.runtime._sender_config(row).read_text())['native'])
            labels['vibebench.native-runtime-versions'] = '2.1.280,2.1.293'
            resumed, _ = self.runtime.ensure(account, prepare_sender=False)
            self.assertEqual(resumed['state'], 'ready')
            self.assertEqual(self.client.containers.run.call_count, 3)
            self.assertNotIn('runtimes', json.loads(self.runtime._sender_config(resumed).read_text())['native'])

    def test_platform_upgrade_retires_dual_layout_before_warmup_and_first_api(self) -> None:
        """历史双版账号在节点升级时归一。两个版本的客户端使用同一已验收的 293。@return None。"""
        self._isolated_docker()
        labels = self.client.images.get.return_value.attrs['Config']['Labels']
        labels['vibebench.native-runtime'] = '293-raw-1'
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7,
            'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080}
        self.gateway._request.return_value = {'auth_type': 'oauth', 'status': 'active', 'proxy_url': '',
            'request_backend': 'native293', 'concurrency': 3}
        def verified(request, timeout):
            """使用实际身份返回目标发送器的固定制品核验结果。@return HTTP响应。"""
            self.assertTrue(request.full_url.endswith('/internal/native/status'))
            row = self.runtime._row('synthetic', 1)
            return io.BytesIO(json.dumps({'environment_id': row['environment_id'], 'generation': row['generation'],
                'versions': {'2.1.293': {'available': True, 'version': '2.1.293'}}}).encode())
        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sync_proxy'), \
                patch.object(self.runtime, '_sender_active', return_value=0), \
                patch.object(self.runtime, '_notify_native_preparation'), \
                patch.dict(os.environ, {'V3_NATIVE_SENDER_MEMORY': '1536m'}):
            original, _ = self.runtime.ensure(account)
            config = json.loads(self.runtime._sender_config(original).read_text())
            config['native']['runtimes'] = {'2.1.280': {'binary_path': '/usr/local/bin/ccrb-runtime-280'}}
            atomic_json(self.runtime._sender_config(original), config)
            self.runtime._stop_environment(original, remove=True)
            self.runtime._update(original, state='stopped')
            labels.update({'vibebench.native-runtime-versions': '2.1.293', 'vibebench.native-platform-managed': '1'})
            with patch('account_runtime.urllib.request.build_opener') as opener:
                opener.return_value.open.side_effect = verified
                upgraded, _ = self.runtime.ensure(account, prepare_sender=False)
                self.assertEqual(upgraded['state'], 'ready')
                opener.return_value.open.assert_called_once()
            installed = json.loads(self.runtime._sender_config(upgraded).read_text())['native']
            self.assertNotIn('runtimes', installed)
            self.assertEqual(installed['binary_path'], '/usr/local/bin/ccrb-runtime')
            self.assertEqual(installed['memory_mib'], 1536)
            generation, roles = upgraded['generation'], {role: upgraded[column] for role,column in ROLE_COLUMNS.items()}
            with patch.object(self.runtime, 'environment_jobs', return_value=[{'source': 'warmup:synthetic'}]), \
                    patch.object(self.runtime, '_stop_environment', side_effect=AssertionError('养号期间禁止布局重建')):
                for version in ('2.1.293', '2.1.280'):
                    binding = self.runtime.transport(account, version)
                    self.assertEqual(binding['generation'], generation)
                    current = self.runtime._row('synthetic', 1)
                    self.assertEqual({role: current[column] for role,column in ROLE_COLUMNS.items()}, roles)
            self.assertEqual(self.client.containers.run.call_count, 6)

    def test_native_layout_rebuild_after_quiesce_keeps_busy_sender_protected(self) -> None:
        """忙时保护原角色，空闲重建允许低额度并落实到实际sender。@return None。"""
        containers = self._isolated_docker()
        self.client.images.get.return_value.attrs['Config']['Labels']['vibebench.native-runtime'] = '293-raw-1'
        account = {'id': 1, 'name': 'synthetic', 'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080}
        activity = 0

        def sender_active(row):
            """模拟真实 HTTP 状态入口，停止的实例查询立即失败。@param row 环境行。@return 活动数。"""
            self.assertEqual(containers[row['sender_container_id']].status, 'running')
            return activity

        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sync_proxy'), \
                patch.object(self.runtime, '_sender_active', side_effect=sender_active), \
                patch.dict(os.environ, {'V3_NATIVE_SENDER_MEMORY': '128m'}):
            row, _ = self.runtime.ensure(account)
            old_roles = list(containers.values())
            self.gateway._request.return_value = {'auth_type': 'oauth', 'status': 'active', 'proxy_url': '',
                'request_backend': 'native293', 'concurrency': 3}
            account['cc2api_account_id'] = 7
            activity = 1
            with self.assertRaisesRegex(ValueError, '活动作业'):
                self.runtime.ensure(account)
            for container in old_roles:
                container.stop.assert_not_called()
                container.status = 'exited'
            activity = 0
            self.runtime._update(row, state='stopped')
            rebuilt, _ = self.runtime.ensure(account)
        configuration = json.loads(self.runtime._sender_config(rebuilt).read_text())
        self.assertEqual(configuration['native']['max_workers'], 6)
        self.assertEqual(configuration['native']['memory_mib'], 128)
        self.assertEqual(json.loads(rebuilt['fingerprint_json'])['native_sender_memory'], '128m')
        sender_calls = [call for call in self.client.containers.run.call_args_list
            if call.kwargs['labels']['vibebench.role'] == 'account-sender']
        self.assertEqual(sender_calls[-1].kwargs['mem_limit'], 128 * 1024 ** 2)
        self.assertEqual(rebuilt['generation'], row['generation'] + 1)
        for container in old_roles:
            container.remove.assert_called_once()

    def test_content_capture_uses_real_lifecycle_and_preserves_identity(self) -> None:
        """真实维护链重建采集配置，身份与内核选择沿用。@return None。"""
        self._isolated_docker()
        self.client.images.get.return_value.attrs['Config']['Labels']['vibebench.native-runtime'] = '293-raw-1'
        self.client.images.get.return_value.attrs['Config']['Labels']['vibebench.native-tls-observer'] = '1'
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7,
            'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080}
        lease = None

        def gateway(method, path, body=None):
            """模拟唯一账号的配置与维护租约，业务发送入口保持关闭。@return 合成回执。"""
            nonlocal lease
            if path.endswith('/config'):
                return {'auth_type': 'oauth', 'status': 'active', 'proxy_url': self.runtime._proxy(account),
                    'request_backend': 'native293', 'concurrency': 2}
            self.assertTrue(path.endswith('/7/lease'))
            if method == 'POST':
                lease = None if body['operation'] == 'release' else {'owner': body['owner'], 'generation': 1}
            return {'lease': lease, 'active': 0, 'waiting': 0}

        self.gateway._request.side_effect = gateway
        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sync_proxy'), \
                patch.object(self.runtime, '_sender_active', return_value=0), \
                patch.dict(os.environ, {'V3_NATIVE_SENDER_MEMORY': '1536m'}):
            row, _ = self.runtime.ensure(account)
            row['gateway_account_id'] = 7
            original = json.loads(row['fingerprint_json'])
            kernel = json.loads(self.runtime._sender_config(row).read_text())['native'].get('release')
            self.assertTrue(read_content_capture(self.runtime, row)['enabled'])
            sender = next(call.kwargs for call in self.client.containers.run.call_args_list
                if call.kwargs['labels']['vibebench.role'] == 'account-sender')
            self.assertEqual(sender['user'], '0:0')
            self.assertEqual(sender['cap_add'], ['SYS_ADMIN', 'SETUID', 'SETGID'])
            self.assertEqual(sender['environment']['CCRB_TLS_OBSERVER'], '/opt/ccrb-tls-observer/client.py')
            self.assertEqual(sender['security_opt'][0], 'no-new-privileges:true')
            self.assertTrue(sender['security_opt'][1].startswith('seccomp={'))
            for enabled in [False, True]:
                before = read_content_capture(self.runtime, row)
                result = set_content_capture(self.runtime, row, account, enabled, before['generation'], before['revision'])
                self.assertEqual(result['enabled'], enabled)
                self.assertTrue(result['applied'])
                configuration = json.loads(self.runtime._sender_config(row).read_text())
                self.assertEqual(configuration['native_capture_dir'], '/flows/api/cc-prepared' if enabled else None)
                self.assertEqual(configuration['native'].get('release'), kernel)
                current = json.loads(row['fingerprint_json'])
                self.assertEqual({key: current[key] for key in original}, original)
                self.assertEqual(self.runtime.environment_jobs(row['environment_id']), [])
                self.assertIsNone(lease)

    def test_saved_role_cpu_policy_is_used_when_recreating_containers(self) -> None:
        """实际三角色创建沿私有CPU策略，重建代次保持原策略。@return None。"""
        self._isolated_docker()
        row = self.runtime._row('synthetic', 1)
        limits = {'cli': 2000000000, 'sender': 1000000000, 'network': 500000000}
        atomic_json(self.runtime._root(row) / 'runtime/cpu-resources.json', {
            'schema_version': 1, 'environment_id': row['environment_id'], 'account_id': 1,
            'revision': str(uuid.uuid4()), 'nano_cpus': limits})
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7,
            'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080}
        self.gateway._request.return_value = {'auth_type': 'oauth', 'status': 'active', 'proxy_url': '', 'request_backend': 'legacy'}
        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sync_proxy'), patch.object(self.runtime, '_sender_active', return_value=0):
            self.runtime.ensure(account)
        actual = {call.kwargs['labels']['vibebench.role']: call.kwargs['nano_cpus']
            for call in self.client.containers.run.call_args_list}
        self.assertEqual(actual, {'account': limits['cli'], 'account-sender': limits['sender'], 'account-network': limits['network']})

    def test_default_criu_entry_and_independent_cpu_limits(self) -> None:
        """无限原生账号缺省选择恢复器与新角色CPU。@return 无。"""
        self._isolated_docker()
        self.client.images.get.return_value.attrs['Config']['Labels'].update({
            'vibebench.native-runtime': '293-raw-1', 'vibebench.native-criu': '1'})
        row = self.runtime._row('synthetic', 1)
        self.runtime._update(row, fingerprint_json=json.dumps({**json.loads(row['fingerprint_json']), 'mem': 'unlimited'}))
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7,
            'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080}
        self.gateway._request.return_value = {'auth_type': 'oauth', 'status': 'active', 'proxy_url': '',
            'request_backend': 'native293', 'concurrency': 4}
        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sync_proxy'), \
                patch.object(self.runtime, '_sender_active', return_value=0), patch.dict(os.environ, {
                    'V3_NATIVE_CRIU': '', 'V3_NATIVE_SENDER_MEMORY': '', 'V3_ACCOUNT_CPUS': '2'}):
            row, _ = self.runtime.ensure(account)
        sender = next(call.kwargs for call in self.client.containers.run.call_args_list
            if call.kwargs['labels']['vibebench.role'] == 'account-sender')
        self.assertEqual(sender['entrypoint'], ['/usr/local/bin/python3', '-E', '-s', '/opt/ccrb-criu/entry.py'])
        self.assertEqual(sender['security_opt'], ['no-new-privileges:true', 'seccomp=unconfined', 'apparmor=unconfined'])
        self.assertEqual(sender['nano_cpus'], 1500000000)
        self.assertTrue(json.loads(self.runtime._sender_config(row).read_text())['native_criu_enabled'])
        for call in self.client.containers.run.call_args_list:
            if call.kwargs['labels']['vibebench.role'] != 'account-sender':
                self.assertEqual(call.kwargs['security_opt'], ['no-new-privileges:true'])

    def test_criu_disabled_sender_omits_apparmor_unconfined(self) -> None:
        """账号关闭 CRIU 时发送器不附加 apparmor=unconfined 放宽策略。:return: None。"""
        self._isolated_docker()
        self.client.images.get.return_value.attrs['Config']['Labels'].update({
            'vibebench.native-runtime': '293-raw-1', 'vibebench.native-criu': '1'})
        row = self.runtime._row('synthetic', 1)
        self.runtime._update(row, fingerprint_json=json.dumps({
            **json.loads(row['fingerprint_json']), 'mem': 'unlimited', 'native_criu_enabled': False}))
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7,
            'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080}
        self.gateway._request.return_value = {'auth_type': 'oauth', 'status': 'active', 'proxy_url': '',
            'request_backend': 'native293', 'concurrency': 4}
        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sync_proxy'), \
                patch.object(self.runtime, '_sender_active', return_value=0), patch.dict(os.environ, {
                    'V3_NATIVE_CRIU': '', 'V3_NATIVE_SENDER_MEMORY': ''}):
            row, _ = self.runtime.ensure(account)
        sender = next(call.kwargs for call in self.client.containers.run.call_args_list
            if call.kwargs['labels']['vibebench.role'] == 'account-sender')
        self.assertEqual(sender['security_opt'], ['no-new-privileges:true'])
        self.assertFalse(json.loads(self.runtime._sender_config(row).read_text())['native_criu_enabled'])

    def test_native_unlimited_layout_and_capture_are_frozen_per_account(self) -> None:
        """无限账号省略 sender 预算，三角色与私有采集合同保持一致。@return None。"""
        self._isolated_docker()
        self.client.images.get.return_value.attrs['Config']['Labels']['vibebench.native-runtime'] = '293-raw-1'
        row = self.runtime._row('synthetic', 1)
        fingerprint = {**json.loads(row['fingerprint_json']), 'mem': 'unlimited', 'native_capture_enabled': True}
        self.runtime._update(row, fingerprint_json=json.dumps(fingerprint))
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7, 'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080}
        self.gateway._request.return_value = {'auth_type': 'oauth', 'status': 'active', 'proxy_url': '', 'request_backend': 'native293', 'concurrency': 2}
        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sync_proxy'), patch.object(self.runtime, '_sender_active', return_value=0), patch.dict(os.environ, {'V3_NATIVE_SENDER_MEMORY': ''}):
            row, _ = self.runtime.ensure(account)
        configuration = json.loads(self.runtime._sender_config(row).read_text())
        self.assertEqual(configuration['native']['memory_mib'], 0)
        self.assertEqual(configuration['native']['max_workers'], 4)
        self.assertEqual(configuration['native_capture_dir'], '/flows/api/cc-prepared')
        self.assertEqual(json.loads(row['fingerprint_json'])['native_sender_memory'], 'unlimited')
        created = self.client.containers.run.call_args_list
        self.assertEqual(len(created), 3)
        self.assertTrue(all(item.kwargs['mem_limit'] == 0 and item.kwargs['memswap_limit'] == -1 for item in created))
        self.assertTrue(all(item.kwargs['nano_cpus'] > 0 and item.kwargs['pids_limit'] > 0 for item in created))

    def test_platform_builtin_sender_is_independent_of_release_mount_for_two_accounts(self) -> None:
        """两个原生环境均使用内置程序，历史公钥配置保持兼容。@return None。"""
        self._isolated_docker()
        self.client.images.get.return_value.attrs['Config']['Labels']['vibebench.native-runtime'] = '293-raw-1'
        self.gateway._request.return_value = {'auth_type': 'oauth', 'status': 'active', 'proxy_url': '',
            'request_backend': 'native293', 'concurrency': 4}
        with self.database() as connection:
            connection.execute("INSERT INTO accounts(id,name,cc2api_account_id) VALUES(2,'second',8)")
        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sync_proxy'), \
                patch.object(self.runtime, '_sender_active', return_value=0), patch.dict(os.environ, {
                    'V3_NATIVE_RELEASE_PUBLIC_KEY': 'b' * 64,
                    'V3_NATIVE_RELEASE_PILOT_ENVIRONMENT': '0' * 32, 'V3_NATIVE_SENDER_MEMORY': ''}):
            for account_id, name, remote_id in ((1, 'synthetic', 7), (2, 'second', 8)):
                row = self.runtime._row(name, account_id)
                fingerprint = json.loads(row['fingerprint_json']); fingerprint['mem'] = 'unlimited'
                self.runtime._update(row, fingerprint_json=json.dumps(fingerprint))
                self.runtime.ensure({'id': account_id, 'name': name, 'cc2api_account_id': remote_id,
                    'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080})
        calls = self.client.containers.run.call_args_list
        senders = [item.kwargs for item in calls if item.kwargs['labels']['vibebench.role'] == 'account-sender']
        self.assertEqual(len(senders), 2)
        for sender in senders:
            self.assertNotIn('V3_NATIVE_RELEASE_PUBLIC_KEY', sender['environment'])
            self.assertNotIn(str(self.root / 'native-releases'), sender['volumes'])
        for item in calls:
            if item.kwargs['labels']['vibebench.role'] != 'account-sender':
                self.assertNotIn('V3_NATIVE_RELEASE_PUBLIC_KEY', item.kwargs['environment'])
                self.assertNotIn(str(self.root / 'native-releases'), item.kwargs['volumes'])

    def test_native_startup_prewarm_configures_sender_before_notification(self) -> None:
        """三角色就绪后写入补位开关，再通知网关预热首个 worker。"""
        self._isolated_docker()
        self.runtime.native_prewarm_account_id = 7
        self.client.images.get.return_value.attrs["Config"]["Labels"]["vibebench.native-runtime"] = "293-raw-1"
        account = {"id": 1, "name": "synthetic", "cc2api_account_id": 7,
            "upstream_socks5_host": "192.0.2.2", "upstream_socks5_port": 1080}
        self.gateway._request.return_value = {"auth_type": "oauth", "status": "active",
            "proxy_url": self.runtime._proxy(account), "request_backend": "native293", "concurrency": 2}

        def notify(_, row):
            self.assertEqual(row["state"], "ready")
            self.assertTrue(json.loads(self.runtime._sender_config(row).read_text())["native_adaptive_prewarm"])

        with (
            patch.object(self.runtime, "_sender_active", return_value=0),
            patch.object(self.runtime, "_notify_native_preparation", side_effect=notify) as preparation,
            patch.dict(os.environ, {"V3_NATIVE_SENDER_MEMORY": "1024m"}),
        ):
            self.runtime.ensure(account, preserve_proxy=True, require_quota_mount=False, startup_prewarm=True)
        preparation.assert_called_once()
        self.assertEqual(self.client.containers.run.call_count, 3)

    def test_three_role_permissions_and_secret_mount_boundaries(self) -> None:
        """普通角色不携带网络权限或其他角色秘密，配额合计保持。@return None。"""
        self._isolated_docker()
        account = {"id": 1, "name": "synthetic", "upstream_socks5_host": "192.0.2.2", "upstream_socks5_port": 1080,
            "upstream_socks5_user": "synthetic-user", "upstream_socks5_pass": "synthetic-password"}
        with patch.object(self.runtime, "_make_room"), patch.object(self.runtime, "_sender_active", return_value=0):
            row, _ = self.runtime.ensure(account)
        roles = {call.kwargs["labels"]["vibebench.role"]: call.kwargs for call in self.client.containers.run.call_args_list}
        self.assertEqual(3, len(roles))
        for role, uid in (("account", "1000:1000"), ("account-sender", "1001:1001")):
            options = roles[role]
            self.assertEqual(uid, options["user"])
            self.assertEqual(["ALL"], options["cap_drop"])
            self.assertTrue(options["read_only"])
            self.assertEqual(["no-new-privileges:true"], options["security_opt"])
            self.assertNotIn("devices", options)
            self.assertNotIn("UPSTREAM_SOCKS5_PASS", options["environment"])
        cli = roles["account"]
        mounted = {value["bind"]: value["mode"] for value in cli["volumes"].values()}
        self.assertEqual("ro", mounted["/flows/api"])
        self.assertNotIn("/ca", mounted)
        self.assertNotIn(str(self.runtime._sender_config(row).parent), cli["volumes"])
        self.assertEqual({'account': 1500000000, 'account-sender': 1500000000, 'account-network': 500000000},
            {name: value['nano_cpus'] for name, value in roles.items()})
        network = roles["account-network"]
        self.assertNotIn("/home/node", {value["bind"] for value in network["volumes"].values()})
        self.assertNotIn("mac_address", network)
        self.assertEqual(json.loads(row["fingerprint_json"])["mac"],
            network["networking_config"][self.runtime.network]["MacAddress"])

    def test_tui_transport_uses_private_sender_directory_and_bound_account_capacity(self) -> None:
        """检查 V2 传输目录、绑定前发现和已选账号更新后的预留额度。@return 无。"""
        self._isolated_docker()
        self.client.images.get.return_value.attrs['Config']['Labels']['vibebench.tui-sender-protocol'] = '1'
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7,
            'upstream_proxy_scheme': 'socks5', 'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080,
            'upstream_socks5_user': '', 'upstream_socks5_pass': ''}
        config = {'auth_type': 'oauth', 'status': 'active', 'proxy_url': 'socks5://192.0.2.2:1080',
            'request_backend': 'legacy', 'concurrency': 1}
        self.gateway._request.return_value = config
        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sender_active', return_value=0):
            row, _ = self.runtime.ensure(account)
            generation = row['generation']
            role_options = {call.kwargs['labels']['vibebench.role']: call.kwargs
                            for call in self.client.containers.run.call_args_list}
            path = self.runtime._sender_config(row)
            socket_dir = path.parent / 'tui-v2'
            self.assertEqual((1001, 1001, 0o700), (socket_dir.stat().st_uid, socket_dir.stat().st_gid,
                                                  socket_dir.stat().st_mode & 0o777))
            for role, options in role_options.items():
                volumes = options.get('volumes', {})
                if role == 'account-sender':
                    self.assertEqual(options['environment']['V3_DEPLOYMENT_ID'], self.runtime.deployment)
                    self.assertEqual(volumes[str(socket_dir)], {'bind': '/run/v3/tui-v2', 'mode': 'rw'})
                    self.assertEqual(volumes[str(path.parent)], {'bind': '/run/v3', 'mode': 'ro'})
                else:
                    self.assertNotIn(str(socket_dir), volumes)
            before = json.loads(path.read_text())
            self.assertEqual({'max_reservations': 2}, before['tui_v2'])
            self.assertIsNone(before['native'])
            self.assertFalse((socket_dir / 'events.sock').exists())
            config.update(request_backend='tui_v2', concurrency=3)
            current, _ = self.runtime.ensure(account)
            self.assertEqual(generation, current['generation'])
            after = json.loads(path.read_text())
            self.assertEqual({'max_reservations': 6}, after['tui_v2'])
            self.assertEqual(before['binding'], after['binding'])
            self.assertIsNone(after['native'])
            config['concurrency'] = 64
            self.runtime.ensure(account)
            capped = json.loads(path.read_text())
            self.assertEqual({'max_reservations': 64}, capped['tui_v2'])
            self.assertEqual(capped['tui_request_concurrency'], 64)

    def test_bound_tui_host_only_mounts_managed_cli_programs(self) -> None:
        """新 sender 看到受管 CLI 的原子安装，账号登录和用户项目仍由原角色持有。@return 无。"""
        self._isolated_docker()
        self.client.images.get.return_value.attrs['Config']['Labels'].update({
            'vibebench.tui-sender-protocol': '1', 'vibebench.tui-session-host': '1',
            'vibebench.native-runtime': '293-raw-1',
        })
        # 安装首包后，只有具有对应 ABI 且符合受管 V2 条件的 sender 才取得节点只读目录。
        kernels = self.runtime.data / 'v2-kernels'
        kernels.mkdir()
        (kernels / 'catalog.json').write_text(json.dumps({
            'abi': 'flower-v2-source/1', 'versions': ['a' * 64], 'default': 'a' * 64,
        }))
        self.client.images.get.return_value.attrs['Config']['Labels']['vibebench.tui-kernel-abi'] = 'flower-v2-source/1'
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7,
            'upstream_proxy_scheme': 'socks5', 'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080,
            'upstream_socks5_user': '', 'upstream_socks5_pass': ''}
        configuration = {'auth_type': 'oauth', 'status': 'active', 'proxy_url': 'socks5://192.0.2.2:1080',
                         'request_backend': 'legacy', 'concurrency': 1}
        self.gateway._request.return_value = configuration

        def latest_sender():
            return next(item.kwargs for item in reversed(self.client.containers.run.call_args_list)
                        if item.kwargs['labels']['vibebench.role'] == 'account-sender')

        with (patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sender_active', return_value=0),
              patch.object(self.runtime, '_ensure_version') as install,
              patch.object(self.client, 'info', return_value={'MemTotal': 8 * 1024 ** 3})):
            row, _ = self.runtime.ensure(account)
            self.assertNotIn('V3_TUI_SESSION_HOST', latest_sender()['environment'])
            self.assertNotIn(str(self.runtime.host_data / 'v2-kernels'), latest_sender()['volumes'])
            self.assertEqual(latest_sender()['mem_limit'], 128 * 1024 ** 2)
            install.assert_not_called()
            provider = self.runtime._sender_config(row).with_name('tui-local-provider.json')
            provider.write_text('{"base_url":"http://127.0.0.1:18153","local_bearer":"synthetic-local-client"}')
            provider.chmod(0o640)
            os.chown(provider, 0, 1001)
            before = row['generation']
            row, _ = self.runtime.ensure(account)
            self.assertGreater(row['generation'], before)
            self.assertEqual(install.call_args.args[1], '2.1.293')
            sender = latest_sender()
            self.assertEqual(sender['environment']['V3_TUI_SESSION_HOST'], '1')
            self.assertEqual(sender['environment']['V3_TUI_LOCAL_PROVIDER_CONFIG'], '/run/v3/tui-local-provider.json')
            self.assertEqual(sender['mem_limit'], 1280 * 1024 ** 2)
            self.assertEqual(sender['memswap_limit'], sender['mem_limit'])
            self.assertEqual(sender['pids_limit'], 256)
            sender_config = json.loads(self.runtime._sender_config(row).read_text())
            self.assertEqual(sender_config['tui_v2'], {'max_reservations': 2})
            self.assertEqual(sender_config['tui_request_concurrency'], 1)
            destinations = {volume['bind']: volume['mode'] for volume in sender['volumes'].values()}
            self.assertEqual(destinations['/cli'], 'ro')
            self.assertEqual(sender['volumes'][str(self.runtime.host_data / 'v2-kernels')],
                             {'bind': '/run/flower/v2-kernels', 'mode': 'ro'})
            self.assertEqual(sender['volumes'][str(self.runtime.host_data / 'v2-cli-room')],
                             {'bind': '/run/flower/v2-cli-room', 'mode': 'ro'})
            self.assertTrue({'/home/node', '/home/node/projects', '/run/v3/access'}.isdisjoint(destinations))
            configuration['request_backend'] = 'tui_v2'
            selected, _ = self.runtime.ensure(account)
            self.assertEqual(selected['generation'], row['generation'])
            self.assertIsNone(self.runtime._applied_native_sender(selected))
            provider.unlink()
            restored, _ = self.runtime.ensure(account)
            self.assertGreater(restored['generation'], selected['generation'])
            self.assertNotIn('V3_TUI_SESSION_HOST', latest_sender()['environment'])
            self.assertEqual(latest_sender()['mem_limit'], 128 * 1024 ** 2)
            with (patch.dict(os.environ, {'V3_NATIVE_SENDER_MEMORY': '128m'}),
                  patch.object(self.runtime, '_notify_native_preparation')):
                configuration['request_backend'] = 'native293'
                inactive, _ = self.runtime.ensure(account)
                self.assertEqual(latest_sender()['mem_limit'], 128 * 1024 ** 2)
                provider.write_text('{"base_url":"http://127.0.0.1:18153","local_bearer":"synthetic-local-client"}')
                provider.chmod(0o640)
                os.chown(provider, 0, 1001)
                dual, _ = self.runtime.ensure(account)
                self.assertGreater(dual['generation'], inactive['generation'])
                self.assertEqual(latest_sender()['mem_limit'], 1280 * 1024 ** 2)
                self.assertEqual(self.runtime._applied_native_sender(dual)['memory_mib'], 128)
                configuration['request_backend'] = 'tui_v2'
                selected, _ = self.runtime.ensure(account)
                self.assertIsNone(self.runtime._applied_native_sender(selected))
                self.assertEqual(latest_sender()['mem_limit'], 1280 * 1024 ** 2)

    def test_managed_oauth_tui_starts_without_local_provider_file(self) -> None:
        """受管 V2 使用原并发配置送入容量并调整发送器的物理预算。@return 无。"""
        self._isolated_docker()
        kernels = self.runtime.data / 'v2-kernels'
        kernels.mkdir()
        (kernels / 'catalog.json').write_text(json.dumps({
            'abi': 'flower-v2-source/1', 'versions': ['a' * 64], 'default': 'a' * 64,
        }))
        self.client.images.get.return_value.attrs['Config']['Labels'].update({
            'vibebench.tui-sender-protocol': '1',
            'vibebench.tui-session-host': '1',
            'vibebench.tui-managed-oauth': '1',
        })
        self.gateway._request.return_value = {
            'auth_type': 'oauth', 'status': 'active', 'proxy_url': 'socks5://192.0.2.2:1080',
            'request_backend': 'tui_v2', 'concurrency': 4,
        }
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7,
            'upstream_proxy_scheme': 'socks5', 'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080,
            'upstream_socks5_user': '', 'upstream_socks5_pass': ''}
        with (patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sender_active', return_value=0),
              patch.object(self.runtime, '_ensure_version') as install,
              patch.object(self.client, 'info', return_value={'MemTotal': 16 * 1024 ** 3})):
            row, _ = self.runtime.ensure(account)
            installation = self.runtime._root(row) / 'cli/2.1.293'
            installation.mkdir(parents=True)
            (installation / '.ready').touch()
            receipt = installation / '.v3-cli-install.json'
            receipt.write_text('{}')
            receipt.chmod(0o600)
            previous = install.call_count
            self.runtime.ensure(account)
            self.assertEqual(install.call_count, previous + 1)
            receipt.chmod(0o644)
            self.runtime.ensure(account)
            self.assertEqual(install.call_count, previous + 1)
        sender = next(item.kwargs for item in self.client.containers.run.call_args_list
                      if item.kwargs['labels']['vibebench.role'] == 'account-sender')
        config = self.runtime._sender_config(row)
        prepared = json.loads(config.read_text())
        self.assertIs(prepared['tui_managed_oauth'], True)
        self.assertEqual(prepared['tui_v2'], {'max_reservations': 8})
        self.assertEqual(prepared['tui_request_concurrency'], 4)
        self.assertEqual(sender['pids_limit'], 448)
        self.assertFalse(config.with_name('tui-local-provider.json').exists())
        self.assertEqual(sender['environment']['V3_TUI_SESSION_HOST'], '1')
        self.assertEqual(sender['environment']['V3_TUI_MANAGED_OAUTH'], '1')
        self.assertNotIn('V3_TUI_LOCAL_PROVIDER_CONFIG', sender['environment'])
        destinations = {volume['bind']: volume['mode'] for volume in sender['volumes'].values()}
        self.assertEqual(destinations['/cli'], 'ro')
        self.assertNotIn('/run/flower/v2-kernels', destinations)
        self.assertNotIn('/home/node', destinations)
        self.assertEqual(install.call_args.args[1], '2.1.293')

    def test_admin_managed_policy_changes_only_stopped_bound_account(self) -> None:
        """保留账号代理和原后端。托管策略只由已排空的原账号装入或撤销。@return 无。"""
        containers = self._isolated_docker()
        self.client.images.get.return_value.attrs['Config']['Labels'].update({
            'vibebench.tui-sender-protocol': '1', 'vibebench.tui-session-host': '1',
            'vibebench.tui-managed-oauth': '1', 'vibebench.tui-managed-policy': '1', 'vibebench.native-runtime': '293-raw-1',
            'vibebench.tui-direct-protocol': '1',
        })
        proxy = 'socks5://192.0.2.2:1080'
        self.gateway._request.return_value = {'auth_type': 'oauth', 'status': 'active', 'proxy_url': proxy,
                                              'request_backend': 'native293', 'concurrency': 1}
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7, 'upstream_proxy_scheme': 'socks5',
                   'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080,
                   'upstream_socks5_user': '', 'upstream_socks5_pass': ''}

        def stop_roles(row):
            for column in ROLE_COLUMNS.values():
                containers[row[column]].status = 'exited'

        with (patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sender_active', return_value=0),
              patch.object(self.runtime, '_running_sender_active', return_value=False),
              patch.object(self.runtime, '_ensure_version') as install, patch.dict(os.environ, {'V3_NATIVE_SENDER_MEMORY': '128m'})):
            before, _ = self.runtime.ensure(account)
            environment = before['environment_id']
            bundle = self.root / POLICY_DIRECTORY / environment
            market = bundle / 'marketplace'
            (market / '.claude-plugin').mkdir(parents=True)
            (market / 'guard/.claude-plugin').mkdir(parents=True)
            policy = {'account_id': 8, 'environment_id': environment, 'plugin': 'guard@approved'}
            atomic_json(bundle / 'binding.json', policy)
            atomic_json(bundle / 'managed-settings.json', {'enabledPlugins': {'guard@approved': True},
                'extraKnownMarketplaces': {'approved': {'source': {'source': 'directory', 'path': MANAGED_MARKETPLACE_PATH}}}}, 0o444)
            atomic_json(market / '.claude-plugin/marketplace.json', {'name': 'approved',
                'plugins': [{'name': 'guard', 'source': './guard'}]}, 0o444)
            atomic_json(market / 'guard/.claude-plugin/plugin.json', {'name': 'guard'}, 0o444)
            self.assertIsNone(managed_policy(self.root, account_id=8, environment_id='b' * 32))
            with self.assertRaisesRegex(ValueError, '账号环境的绑定不符'):
                self.runtime.ensure(account)
            atomic_json(bundle / 'binding.json', {**policy, 'account_id': 7})
            untrusted = market / 'guard' / 'unexpected'
            untrusted.symlink_to(bundle / 'binding.json')
            with self.assertRaisesRegex(ValueError, '管理员拥有'):
                self.runtime.ensure(account)
            untrusted.unlink()
            with self.assertRaisesRegex(RuntimeBusy, '排空并停止当前账号环境'):
                self.runtime.ensure(account)
            self.assertEqual(self.client.containers.run.call_count, 3)

            stop_roles(before)
            enabled, _ = self.runtime.ensure(account)
            self.assertEqual(enabled['generation'], before['generation'] + 1)
            config = json.loads(self.runtime._sender_config(enabled).read_bytes())
            self.assertEqual(config['tui_managed_policy']['plugin'], 'guard@approved')
            self.assertEqual(config['binding']['account_id'], 7)
            self.assertEqual(config['proxy_source'], proxy)
            self.assertIsNotNone(config['native'])
            self.assertEqual(self.gateway._request.return_value['request_backend'], 'native293')
            for role, column in ROLE_COLUMNS.items():
                destinations = {volume['Destination']: volume for volume in containers[enabled[column]].attrs['Mounts']}
                for path, source in ((MANAGED_SETTINGS_PATH, 'managed-settings.json'), (MANAGED_MARKETPLACE_PATH, 'marketplace')):
                    if role == 'sender':
                        self.assertEqual(destinations[path], {'Type': 'bind', 'Source': str(bundle / source),
                                                             'Destination': path, 'RW': False})
                    else:
                        self.assertNotIn(path, destinations)
            sender = self.client.containers.run.call_args.kwargs
            self.assertEqual(sender['environment']['V3_TUI_MANAGED_POLICY'], '1')
            self.assertNotIn('V3_TUI_LOCAL_PROVIDER_CONFIG', sender['environment'])

            selector = self.root / DIRECT_DIRECTORY / 'account.json'
            selector.parent.mkdir(mode=0o755)
            atomic_json(selector, {'account_id': 7, 'environment_id': environment}, 0o444)
            hooks = market / 'guard/hooks'
            hooks.mkdir()
            atomic_json(hooks / 'hooks.json', {'modules': ['./engine.js']}, 0o444)
            (hooks / 'engine.js').write_text('export function register() {}\n')
            with self.assertRaisesRegex(RuntimeBusy, '排空并停止当前账号环境'):
                self.runtime.ensure(account)
            settings = json.loads((bundle / 'managed-settings.json').read_bytes())
            settings['appendPlugins'] = ['guard@approved']
            settings['prependPlugins'] = []
            atomic_json(bundle / 'managed-settings.json', settings, 0o444)
            with self.assertRaisesRegex(RuntimeBusy, '排空并停止当前账号环境'):
                self.runtime.ensure(account)
            self.assertFalse(managed_policy(self.root, account_id=7, environment_id=environment)['managed_order'])
            settings.pop('prependPlugins')
            atomic_json(bundle / 'managed-settings.json', settings, 0o444)
            self.assertTrue(managed_policy(self.root, account_id=7, environment_id=environment)['managed_order'])
            settings['prependPlugins'] = ['sec-default@builtin']
            atomic_json(bundle / 'managed-settings.json', settings, 0o444)
            with self.assertRaisesRegex(RuntimeBusy, '排空并停止当前账号环境'):
                self.runtime.ensure(account)
            stop_roles(enabled)
            labels = self.client.images.get.return_value.attrs['Config']['Labels']
            labels[DEFAULT_DIRECT_LABEL] = '1'
            before_direct_installs = len(install.call_args_list)
            direct, _ = self.runtime.ensure(account, prepare_tui=True)
            self.assertEqual(direct['generation'], enabled['generation'] + 1)
            sender = self.client.containers.run.call_args.kwargs
            self.assertEqual(sender['environment']['V3_TUI_DIRECT'], '1')
            self.assertNotIn(str(selector.parent), sender['volumes'])
            direct_installed = [item.args[1] for item in install.call_args_list[before_direct_installs:]]
            self.assertEqual(direct_installed, ['2.1.293', '2.1.354'])
            self.assertNotIn('2.1.321', [item.args[1] for item in install.call_args_list])

            selector.unlink()
            labels.pop(DEFAULT_DIRECT_LABEL)
            bundle.rename(self.root / 'released-policy')
            with self.assertRaisesRegex(RuntimeBusy, '排空并停止当前账号环境'):
                self.runtime.ensure(account)
            stop_roles(direct)
            disabled, _ = self.runtime.ensure(account)
        self.assertEqual(disabled['generation'], direct['generation'] + 1)
        config = json.loads(self.runtime._sender_config(disabled).read_bytes())
        self.assertNotIn('tui_managed_policy', config)
        self.assertEqual(config['proxy_source'], proxy)
        sender = self.client.containers.run.call_args.kwargs
        self.assertNotIn('V3_TUI_MANAGED_POLICY', sender['environment'])
        self.assertNotIn('V3_TUI_DIRECT', sender['environment'])
        self.assertFalse({MANAGED_SETTINGS_PATH, MANAGED_MARKETPLACE_PATH}.intersection(
            volume['bind'] for volume in sender['volumes'].values()))

    @unittest.skipUnless(os.geteuid() == 0, '管理员选择器测试需要 root')
    def test_direct_policy_rebuilds_only_the_drained_account(self) -> None:
        """同节点两个账号独立受管，旧选择器的变化与当前环境准备无关。@return 无。"""
        containers = self._isolated_docker(unique_roles=True)
        labels = self.client.images.get.return_value.attrs['Config']['Labels']
        labels.update({
            'vibebench.tui-sender-protocol': '1', 'vibebench.tui-session-host': '1',
            'vibebench.tui-managed-oauth': '1', 'vibebench.tui-managed-policy': '1',
            'vibebench.tui-direct-protocol': '1', 'vibebench.native-runtime': '293-raw-1', DEFAULT_DIRECT_LABEL: '1',
        })

        with self.database() as connection:
            connection.executemany("INSERT INTO accounts(id,name,cc2api_account_id,enabled) VALUES(?,?,?,?)",
                                   ((2, 'second', 8, 1), (3, 'disabled', 9, 0)))
        accounts = []
        environments = {}
        gateway = {}
        for application_id, name, gateway_id in ((1, 'synthetic', 7), (2, 'second', 8), (3, 'disabled', 9)):
            host = f'192.0.2.{gateway_id}'
            path = f'/admin/runtime/accounts/{gateway_id}/config'
            gateway[path] = {'auth_type': 'oauth', 'status': 'disabled' if application_id == 3 else 'active',
                             'proxy_url': f'socks5://{host}:1080', 'request_backend': 'native293', 'concurrency': 1}
            accounts.append({'id': application_id, 'name': name, 'cc2api_account_id': gateway_id, 'upstream_proxy_scheme': 'socks5',
                             'upstream_socks5_host': host, 'upstream_socks5_port': 1080,
                             'upstream_socks5_user': '', 'upstream_socks5_pass': ''})
            environment = self.runtime._row(name, application_id)['environment_id']
            environments[gateway_id] = environment
            bundle = self.root / POLICY_DIRECTORY / environment
            market = bundle / 'marketplace'
            (market / '.claude-plugin').mkdir(parents=True)
            (market / 'guard/.claude-plugin').mkdir(parents=True)
            (market / 'guard/hooks').mkdir()
            atomic_json(bundle / 'binding.json', {'account_id': gateway_id, 'environment_id': environment,
                                                 'plugin': 'guard@approved'})
            atomic_json(bundle / 'managed-settings.json', {'enabledPlugins': {'guard@approved': True},
                'extraKnownMarketplaces': {'approved': {'source': {'source': 'directory', 'path': MANAGED_MARKETPLACE_PATH}}},
                'appendPlugins': ['guard@approved']}, 0o444)
            atomic_json(market / '.claude-plugin/marketplace.json', {'name': 'approved',
                'plugins': [{'name': 'guard', 'source': './guard'}]}, 0o444)
            atomic_json(market / 'guard/.claude-plugin/plugin.json', {'name': 'guard'}, 0o444)
            atomic_json(market / 'guard/hooks/hooks.json', {'modules': ['./engine.js']}, 0o444)
            (market / 'guard/hooks/engine.js').write_text('export function register() {}\n')
            update_binding(self.root, account_id=gateway_id, environment_id=environment, publish=True)
        self.gateway._request.side_effect = lambda method, path: gateway[path]

        def sender_config(row):
            return json.loads(self.runtime._sender_config(row).read_bytes())

        first, second, disabled = accounts
        with (patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sender_active', return_value=0),
              patch.object(self.runtime, '_running_sender_active', return_value=False),
              patch.object(self.runtime, '_ensure_version'), patch.dict(os.environ, {'V3_NATIVE_SENDER_MEMORY': '128m'})):
            with self.assertRaisesRegex(ValueError, '认证类型或状态不可用'):
                self.runtime.ensure(disabled)
            login, _ = self.runtime.ensure(disabled, allow_inactive_login=True)
            self.assertNotIn('tui_direct', sender_config(login))
            a, _ = self.runtime.ensure(first)
            b, _ = self.runtime.ensure(second)
            for row, gateway_id in ((a, 7), (b, 8)):
                config = sender_config(row)
                self.assertTrue(config['tui_direct'])
                self.assertEqual(config['binding']['account_id'], gateway_id)
                self.assertEqual(config['binding']['environment_id'], environments[gateway_id])
                self.assertEqual(config['tui_managed_policy']['account_id'], gateway_id)
                self.assertEqual(config['proxy_source'], f'socks5://192.0.2.{gateway_id}:1080')
                self.assertFalse(any(mount['Destination'] == DIRECT_ACCOUNT_PATH
                                     for mount in containers[row['sender_container_id']].attrs['Mounts']))
            update_binding(self.root, account_id=7, environment_id=environments[7], publish=False)
            self.assertEqual(self.runtime.ensure(first)[0]['generation'], a['generation'])
            settings_path = self.root / POLICY_DIRECTORY / environments[7] / 'managed-settings.json'
            settings = json.loads(settings_path.read_bytes())
            settings['appendPlugins'] = []
            atomic_json(settings_path, settings, 0o444)
            with self.assertRaisesRegex(RuntimeBusy, '排空并停止当前账号环境'):
                self.runtime.ensure(first)
            for column in ROLE_COLUMNS.values():
                containers[a[column]].status = 'exited'
            reverted, _ = self.runtime.ensure(first)
            self.assertEqual(reverted['generation'], a['generation'] + 1)
            self.assertNotIn('tui_direct', sender_config(reverted))
            second_after, _ = self.runtime.ensure(second)
            self.assertEqual(second_after['generation'], b['generation'])
            self.assertEqual(second_after['sender_container_id'], b['sender_container_id'])
            self.assertTrue(sender_config(second_after)['tui_direct'])
            self.assertEqual(self.client.containers.run.call_count, 12)

    @unittest.skipUnless(os.geteuid() == 0, '发行托管策略权限测试需要 root')
    def test_release_direct_prepares_on_v2_selection_without_an_account_list(self) -> None:
        """SSH 私有掩码下发布可读策略。V2 准备按账号共享策略并独立绑定。@return 无。"""
        self.addCleanup(os.umask, os.umask(0o077))
        containers = self._isolated_docker(unique_roles=True)
        labels = self.client.images.get.return_value.attrs['Config']['Labels']
        labels.update({
            DEFAULT_DIRECT_LABEL: '1', 'vibebench.tui-sender-protocol': '1',
            'vibebench.tui-session-host': '1', 'vibebench.tui-managed-oauth': '1',
            'vibebench.tui-managed-policy': '1', 'vibebench.tui-direct-protocol': '1',
            'vibebench.native-runtime': '293-raw-1',
        })
        proxy = 'socks5://192.0.2.7:1080'
        self.gateway._request.return_value = {'auth_type': 'oauth', 'status': 'active', 'proxy_url': proxy,
                                              'request_backend': 'native293', 'concurrency': 1}
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7, 'upstream_proxy_scheme': 'socks5',
                   'upstream_socks5_host': '192.0.2.7', 'upstream_socks5_port': 1080,
                   'upstream_socks5_user': '', 'upstream_socks5_pass': ''}
        with self.database() as connection:
            connection.execute("INSERT INTO accounts(id,name,cc2api_account_id) VALUES(2,'second',8)")
        second = {**account, 'id': 2, 'name': 'second', 'cc2api_account_id': 8, 'upstream_socks5_host': '192.0.2.8'}
        mod = Path(__file__).resolve().parents[2] / 'images/account/tui-direct-mod'
        with (patch('tui_managed_policy.DEFAULT_MOD', mod),
              patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sender_active', return_value=0),
              patch.object(self.runtime, '_running_sender_active', return_value=False),
              patch.object(self.runtime, '_ensure_version') as install,
              patch.dict(os.environ, {'V3_NATIVE_SENDER_MEMORY': '128m'})):
            row, _ = self.runtime.ensure(account)
            config = json.loads(self.runtime._sender_config(row).read_bytes())
            policy = config['tui_managed_policy']
            self.assertTrue(config['tui_direct_from_release'])
            self.assertEqual((policy['account_id'], policy['environment_id']), (7, row['environment_id']))
            self.assertEqual(config['proxy_source'], proxy)
            self.assertIsNotNone(config['native'])
            self.assertFalse((self.root / DIRECT_DIRECTORY).exists())
            self.assertFalse((self.root / POLICY_DIRECTORY).exists())
            self.assertEqual([item.args[1] for item in install.call_args_list], ['2.1.293'])
            policy_root = self.root / DEFAULT_POLICY_DIRECTORY
            mount = policy_root / policy['release_bundle'] / 'marketplace'
            self.assertEqual(policy_root.stat().st_mode & 0o777, 0o700)
            self.assertEqual(mount.stat().st_mode & 0o777, 0o755)
            for entry in mount.rglob('*'):
                self.assertEqual(entry.stat().st_mode & 0o777, 0o755 if entry.is_dir() else 0o444)
            self.assertIn({'Type': 'bind', 'Source': str(mount), 'Destination': MANAGED_MARKETPLACE_PATH, 'RW': False},
                          containers[row['sender_container_id']].attrs['Mounts'])
            before_transport_installs = len(install.call_args_list)
            binding = self.runtime.transport(account, '', prepare_tui=True)
            self.assertEqual(binding, config['binding'])
            transport_installed = [item.args[1] for item in install.call_args_list[before_transport_installs:]]
            self.assertEqual(transport_installed, ['2.1.293', '2.1.354'])
            self.assertNotIn('2.1.321', [item.args[1] for item in install.call_args_list])
            self.assertEqual(self.client.containers.run.call_count, 3)
            self.assertEqual(self.gateway._request.return_value['request_backend'], 'native293')
            self.gateway._request.return_value['proxy_url'] = 'socks5://192.0.2.8:1080'
            other_binding = self.runtime.transport(second, '', prepare_tui=True)
            other_row = self.runtime._row('second', 2)
            other = json.loads(self.runtime._sender_config(other_row).read_bytes())
            self.assertEqual(other['binding'], other_binding)
            self.assertEqual(other['tui_managed_policy']['release_bundle'], policy['release_bundle'])
            self.assertEqual((other_binding['account_id'], other_binding['environment_id']), (8, other_row['environment_id']))
            self.assertNotEqual(other_binding['environment_id'], binding['environment_id'])
            self.assertEqual(other['proxy_source'], 'socks5://192.0.2.8:1080')
            self.assertEqual(json.loads(self.runtime._sender_config(row).read_bytes()), config)
            self.assertEqual(self.client.containers.run.call_count, 6)

    def test_tui_single_model_slot_borrows_only_from_available_ram(self) -> None:
        """保留各角色预算及已冻结 sender 上限，只有确定的余量计入额外驻留位。@return 无。"""
        mib = 1024 ** 2
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            provider = root / 'runtime/sender/tui-local-provider.json'
            provider.parent.mkdir(parents=True)
            provider.touch(mode=0o640)
            os.chown(provider, 0, 1001)
            transport = {'max_reservations': 2}
            for total, sender in ((1280, 512), (1536, 768), (1792, 768)):
                with self.subTest(total=total):
                    ram = f'{total}m'
                    for native in (None, {'memory_mib': 128}):
                        budget = tui_host_memory(root, {'mem': ram}, transport, native)
                        self.assertEqual(budget, f'{sender}m')
                        limits = isolated_account_limits(ram, '0', budget)
                        self.assertEqual(limits['network'], (256 * mib, 256 * mib))
                        self.assertGreaterEqual(limits['cli'][0], 512 * mib)
                        self.assertEqual(limits['sender'], (sender * mib, sender * mib))
                        self.assertEqual(sum(memory for memory, _ in limits.values()), total * mib)
            self.assertEqual(tui_host_memory(root, {'mem': '4g', 'native_sender_memory': '512m'},
                                            transport, None), '512m')
            self.assertEqual(tui_host_memory(root, {'mem': '4g', 'native_sender_memory': '1g'},
                                            transport, None), '1g')
            with self.assertRaises(ValueError):
                tui_host_memory(root, {'mem': '1g'}, transport, None)

    def test_tui_runtime_summary_uses_current_sender_observation(self) -> None:
        """V2 状态只来自原账号、当前代次的发送器。@return 无。"""
        row = {'gateway_account_id': 12, 'environment_id': 'a' * 32, 'generation': 4,
               'role_status': {'sender': 'running'}}
        live = {'account_id': 12, 'protocol': 1, 'ready': True, 'idle': False, 'direct_https_protocol': 1}
        with patch.object(self.runtime, '_sender_status', return_value={'tui_v2': live}) as status:
            self.assertEqual(self.runtime.tui_runtime_summary(row), {'ready': True, 'idle': False, 'direct': True})
            status.assert_called_once_with(row, timeout=1)
            status.return_value = {'tui_v2': {**live, 'direct_https_protocol': None}}
            self.assertEqual(self.runtime.tui_runtime_summary(row), {'ready': True, 'idle': False, 'direct': False})
            status.return_value = {'tui_v2': {**live, 'ready': False}}
            self.assertEqual(self.runtime.tui_runtime_summary(row), {'ready': False, 'idle': None, 'direct': None})
            status.return_value = {'tui_v2': {**live, 'account_id': 21}}
            self.assertIsNone(self.runtime.tui_runtime_summary(row))
            status.side_effect = ValueError('发送器代次不一致')
            self.assertIsNone(self.runtime.tui_runtime_summary(row))
            status.reset_mock()
            self.assertIsNone(self.runtime.tui_runtime_summary({**row, 'role_status': {'sender': 'exited'}}))
            status.assert_not_called()

    def test_scratchpad_mount_and_copy_failure_protect_all_original_roles(self) -> None:
        """新CLI接收专有挂载，转存失败时三个原角色都保留。:return: None。"""
        containers = self._isolated_docker()
        self.client.images.get.return_value.attrs['Config']['Labels']['vibebench.cli-scratchpad-protocol'] = '1'
        account = {'id': 1, 'name': 'synthetic', 'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080}
        mount = Mount('/tmp/claude-1000', 'owned-scratchpad', no_copy=True)
        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sender_active', return_value=0), \
                patch('account_isolation.prepare_scratchpad_mount', return_value=mount), \
                patch('account_isolation.restore_cli_scratchpad') as restore:
            row, cli = self.runtime.ensure(account)
        options = next(item.kwargs for item in self.client.containers.run.call_args_list
            if item.kwargs['labels']['vibebench.role'] == 'account')
        self.assertIn(mount, options['mounts'])
        self.assertEqual(2, len(options['mounts']))
        restore.assert_called_once_with(self.runtime, row, cli, fresh=True)
        with patch('account_runtime.preserve_cli_scratchpad', side_effect=ValueError('合成转存失败')), \
                self.assertRaisesRegex(ValueError, '合成转存失败'):
            self.runtime._stop_environment(row, remove=True)
        for container in containers.values():
            container.stop.assert_not_called()
            container.remove.assert_not_called()

    def test_existing_api_evidence_keeps_content_and_moves_to_sender(self) -> None:
        """旧 root 证据交接给普通发送器，历史和轮换文件均保留。@return None。"""
        self._isolated_docker()
        row = self.runtime._row("synthetic", 1)
        directory = self.runtime._root(row) / "flows/api"
        directory.mkdir(parents=True)
        for name in ("observations.jsonl", "observations.jsonl.previous"):
            path = directory / name
            path.write_bytes(b'{"legacy":true}\n')
            path.chmod(0o600)
        account = {"id": 1, "name": "synthetic", "upstream_socks5_host": "192.0.2.2", "upstream_socks5_port": 1080}
        with patch.object(self.runtime, "_make_room"), patch.object(self.runtime, "_sender_active", return_value=0):
            self.runtime.ensure(account)
        for path in directory.iterdir():
            self.assertEqual(b'{"legacy":true}\n', path.read_bytes())
            self.assertEqual((1001, 1001, 0o600), (path.stat().st_uid, path.stat().st_gid, path.stat().st_mode & 0o777))

    def test_system_profile_is_added_once_and_survives_rebuild_and_rename(self) -> None:
        """旧身份只增补一次系统画像，改名及空闲重建保留同一对象。@return None。"""
        self._isolated_docker()
        with self.database() as connection:
            connection.execute("UPDATE accounts SET cc2api_account_id=NULL WHERE id=1")
        account = {"id": 1, "name": "synthetic", "upstream_socks5_host": "192.0.2.2", "upstream_socks5_port": 1080}
        initial = self.runtime._row(account["name"], 1)
        original = json.loads(initial["fingerprint_json"])
        with patch.object(self.runtime, "_make_room"), patch.object(self.runtime, "_sender_active", return_value=0), \
                patch('account_runtime.generate_system_profile', wraps=generate_system_profile) as generate:
            row, _ = self.runtime.ensure(account)
            saved = json.loads(row["fingerprint_json"])
            self.runtime.maintenance(row["environment_id"], "rebuild")
            rebuilt, _ = self.runtime.ensure({**account, "name": "renamed"})
        self.assertEqual(saved, json.loads(rebuilt["fingerprint_json"]))
        self.assertEqual(original, {key: value for key, value in saved.items()
            if key not in ("system_profile", "computer_profile")})
        generate.assert_called_once()
        path = self.runtime._root(row) / "runtime/system-profile"
        self.assertEqual(0o755, path.stat().st_mode & 0o777)
        self.assertTrue(all(value.stat().st_uid == 0 and value.stat().st_mode & 0o777 == 0o444
            for value in path.rglob('*') if value.is_file()))
        self.assertEqual(0o755, (path / 'dmi').stat().st_mode & 0o777)
        roles = {call.kwargs["labels"]["vibebench.role"]: call.kwargs for call in self.client.containers.run.call_args_list}
        for role, options in roles.items():
            destinations = {value['bind']: value['mode'] for value in options['volumes'].values()}
            if role == 'account':
                self.assertEqual('ro', destinations['/etc/ld.so.preload'])
                self.assertEqual('ro', destinations['/proc/cpuinfo'])
            else:
                self.assertNotIn('/etc/ld.so.preload', destinations)

    def test_system_profile_bad_record_and_active_run_never_regenerate(self) -> None:
        """坏记录和活动作业保持拒绝，不能以重新抽签替代修复。@return None。"""
        self._isolated_docker()
        row = self.runtime._row('synthetic', 1)
        fingerprint = json.loads(row['fingerprint_json'])
        fingerprint['system_profile'] = None
        self.runtime._update(row, fingerprint_json=json.dumps(fingerprint))
        network = Mock()
        network.exec_run.return_value = SimpleNamespace(exit_code=0, output=self._cpuinfo().encode())
        with patch('account_runtime.generate_system_profile') as generate:
            with self.assertRaisesRegex(ValueError, '禁止重新随机'):
                self.runtime.prepare_system_profile(row, network)
            self.runtime.jobs[row['environment_id']] = {'source': 'run:active'}
            with self.assertRaisesRegex(ValueError, '活动执行'):
                self.runtime.prepare_system_profile(row, network)
            generate.assert_not_called()
        self.assertEqual(fingerprint, json.loads(self.runtime._row('synthetic', 1)['fingerprint_json']))

    def test_computer_identity_is_published_once_across_two_runtime_instances(self) -> None:
        """两个独立运行时并发初始化同一 SQLite 环境，也只发布一套身份。@return None。"""
        initial = self.runtime._row('synthetic', 1)
        other = AccountRuntime(self.client, self.root, self.root, self.database, self.fingerprint, self.gateway)
        self.addCleanup(other.heartbeat_pool.shutdown)
        self.addCleanup(other.stopping.set)
        barrier = threading.Barrier(2)
        network = Mock()
        network.exec_run.return_value = SimpleNamespace(exit_code=0, output=self._cpuinfo().encode())

        def prepare(runtime):
            """让两个调用同时持有首次读取的旧行，验证事务内重读。"""
            row = dict(initial)
            barrier.wait(timeout=5)
            with runtime.environment_lock(row['environment_id']):
                runtime.prepare_system_profile(row, network)
            return json.loads(row['fingerprint_json'])

        with patch('account_runtime.generate_computer_profile', wraps=generate_computer_profile) as generate:
            with ThreadPoolExecutor(max_workers=2) as pool:
                saved = list(pool.map(prepare, (self.runtime, other)))
        self.assertEqual(saved[0], saved[1])
        self.assertEqual(saved[0], json.loads(self.runtime._row('synthetic', 1)['fingerprint_json']))
        generate.assert_called_once()

    def test_profile_render_failure_keeps_committed_identity_for_stale_retry(self) -> None:
        """数据库已提交而文件发布失败时，旧行重试必须复用已保存身份。@return None。"""
        row = self.runtime._row('synthetic', 1)
        stale = dict(row)
        network = Mock()
        network.exec_run.return_value = SimpleNamespace(exit_code=0, output=self._cpuinfo().encode())
        with patch('account_runtime.generate_computer_profile', wraps=generate_computer_profile) as generate:
            with patch('account_runtime.atomic_text', side_effect=OSError('synthetic write failure')):
                with self.assertRaises(OSError):
                    self.runtime.prepare_system_profile(row, network)
            committed = json.loads(self.runtime._row('synthetic', 1)['fingerprint_json'])
            self.runtime.prepare_system_profile(stale, network)
            generate.assert_called_once()
        self.assertEqual(committed, json.loads(stale['fingerprint_json']))
        actual = self.runtime._root(row) / 'runtime/system-profile/dmi/product_uuid'
        self.assertEqual(committed['computer_profile']['dmi']['uuid'] + '\n', actual.read_text())

    def test_saved_bad_computer_profile_never_rotates_or_rewrites_identity(self) -> None:
        """显式空计算机画像是坏记录，不能当作未初始化再次抽取。@return None。"""
        row = self.runtime._row('synthetic', 1)
        saved = json.loads(row['fingerprint_json'])
        saved.update(system_profile=generate_system_profile(self._cpuinfo()), computer_profile=None)
        self.runtime._update(row, fingerprint_json=json.dumps(saved))
        network = Mock()
        network.exec_run.return_value = SimpleNamespace(exit_code=0, output=self._cpuinfo().encode())
        with patch('account_runtime.generate_computer_profile') as generate:
            with self.assertRaisesRegex(ValueError, '禁止重新随机'):
                self.runtime.prepare_system_profile(row, network)
            generate.assert_not_called()
        self.assertEqual(saved, json.loads(self.runtime._row('synthetic', 1)['fingerprint_json']))

    def test_new_uuid_collision_retries_only_the_unpublished_profile(self) -> None:
        """首次随机 UUID 碰撞只重试未发布值，另一账号的保存身份保持不变。@return None。"""
        row = self.runtime._row('synthetic', 1)
        other = self.runtime._row('other', 2)
        system = generate_system_profile(self._cpuinfo())
        occupied, fresh = generate_computer_profile(system), generate_computer_profile(system)
        original = {**json.loads(other['fingerprint_json']), 'system_profile': system, 'computer_profile': occupied}
        self.runtime._update(other, fingerprint_json=json.dumps(original))
        network = Mock()
        network.exec_run.return_value = SimpleNamespace(exit_code=0, output=self._cpuinfo().encode())
        with patch('account_runtime.generate_computer_profile', side_effect=[occupied, fresh]) as generate:
            self.runtime.prepare_system_profile(row, network)
        self.assertEqual(2, generate.call_count)
        self.assertEqual(fresh, json.loads(row['fingerprint_json'])['computer_profile'])
        self.assertEqual(original, json.loads(self.runtime._row('other', 2)['fingerprint_json']))

    def test_old_cli_requires_explicit_rebuild_while_api_remains_available(self) -> None:
        """旧 CLI 不静默套用新画像，健康 API 不因该门禁中断。@return None。"""
        self._isolated_docker()
        with self.database() as connection:
            for field in ('upstream_proxy_scheme', 'upstream_socks5_host', 'upstream_socks5_port',
                    'upstream_socks5_user', 'upstream_socks5_pass'):
                connection.execute(f'ALTER TABLE accounts ADD COLUMN {field} TEXT')
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7,
            'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080}
        self.gateway._request.return_value = {'auth_type': 'oauth', 'status': 'active',
            'proxy_url': 'socks5://192.0.2.2:1080'}
        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sender_active', return_value=0):
            row, container = self.runtime.ensure(account)
            container.labels.pop(SYSTEM_PROFILE_LABEL)
            for _ in range(2):
                self.assertEqual(7, self.runtime.transport(account, '2.1.293')['account_id'])
            with self.assertRaisesRegex(ValueError, '空闲重建'):
                self.runtime.ensure(account, '2.1.293')
            container.stop.assert_not_called()
            self.assertEqual('cli_reconcile', self.runtime._row('synthetic', 1)['state'])

            def gateway(method, path, payload=None):
                """维护时提供已排空的远端租约，其余返回原配置。"""
                if path.endswith('/lease'):
                    lease = None if method == 'GET' or payload['operation'] == 'release' else {
                        'owner': payload.get('owner', 'maintenance'), 'generation': 1}
                    return {'active': 0, 'waiting': 0, 'lease': lease}
                return {'auth_type': 'oauth', 'status': 'active', 'proxy_url': 'socks5://192.0.2.2:1080'}

            self.gateway._request.side_effect = gateway
            self.runtime.maintenance(row['environment_id'], 'rebuild')
            recovered, _ = self.runtime.ensure(account, '2.1.293')
            self.assertEqual(json.loads(row['fingerprint_json']), json.loads(recovered['fingerprint_json']))
            self.assertEqual('ready', recovered['state'])

    def test_api_evidence_handoff_rejects_links_and_special_files(self) -> None:
        """旧证据交接不能越过链接或修改非普通文件。@return None。"""
        row = self.runtime._row("synthetic", 1)
        directory = self.runtime._root(row) / "flows/api"
        directory.mkdir(parents=True)
        target = self.root / "external-evidence"
        target.write_bytes(b"unchanged")
        before = target.stat()
        evidence = directory / "observations.jsonl"
        for kind in ("symlink", "hardlink", "fifo"):
            with self.subTest(kind=kind):
                if kind == "symlink":
                    evidence.symlink_to(target)
                elif kind == "hardlink":
                    os.link(target, evidence)
                else:
                    os.mkfifo(evidence)
                try:
                    with self.assertRaises((ValueError, OSError)):
                        self.runtime._adopt_sender_evidence(row)
                    self.assertEqual((before.st_uid, before.st_gid, before.st_mode),
                        (target.stat().st_uid, target.stat().st_gid, target.stat().st_mode))
                    self.assertEqual(b"unchanged", target.read_bytes())
                finally:
                    evidence.unlink()
        directory.rmdir()
        external = self.root / "external-directory"
        external.mkdir()
        before = external.stat()
        directory.symlink_to(external, target_is_directory=True)
        with self.assertRaises(OSError):
            self.runtime._adopt_sender_evidence(row)
        self.assertEqual((before.st_uid, before.st_gid, before.st_mode),
            (external.stat().st_uid, external.stat().st_gid, external.stat().st_mode))

    def test_partial_creation_retains_evidence_and_stops_known_roles(self) -> None:
        """发送器创建失败不能留下可运行业务或假报 ready。@return None。"""
        containers = self._isolated_docker()
        original = self.client.containers.run.side_effect

        def fail_sender(image, **options):
            """只在第三角色注入 Docker 创建故障。"""
            if options["labels"]["vibebench.role"] == "account-sender":
                raise RuntimeError("synthetic create failure")
            return original(image, **options)

        self.client.containers.run.side_effect = fail_sender
        with patch.object(self.runtime, "_make_room"), self.assertRaisesRegex(RuntimeError, "create failure"):
            self.runtime.ensure({"id": 1, "name": "synthetic", "upstream_socks5_host": "192.0.2.2", "upstream_socks5_port": 1080})
        row = self.runtime._row("synthetic", 1)
        self.assertEqual("reconcile", row["state"])
        self.assertIsNone(row["sender_container_id"])
        self.assertEqual(2, len(containers))
        for container in containers.values():
            container.stop.assert_called_once_with(timeout=5)
        # 先核对所有归属再执行停止，避免一半已停、另一半其实属于其他部署。
        containers[row["container_id"]].labels["vibebench.deployment"] = "foreign"
        for container in containers.values():
            container.stop.reset_mock()
        with self.assertRaisesRegex(ValueError, "归属"):
            self.runtime._stop_environment(row, remove=True)
        for container in containers.values():
            container.stop.assert_not_called()

    def test_rebuild_collects_exact_orphan_after_create_registration_gap(self) -> None:
        """创建后登记前中断的角色可按精确标签收口，不漏预算或留下名称冲突。@return None。"""
        self._isolated_docker()
        row = self.runtime._row("synthetic", 1)
        self.runtime._update(row, isolation_version=2, state="reconcile")
        orphan = Mock(id="orphan", labels=role_labels(self.runtime, row, "network"))
        self.client.containers.list.return_value = [orphan]
        self.runtime._stop_environment(row, remove=True)
        orphan.stop.assert_called_once_with(timeout=5)
        orphan.remove.assert_called_once_with()
        self.assertTrue(all(row[column] is None for column in ROLE_COLUMNS.values()))

    def test_legacy_upgrade_requires_explicit_rebuild_and_preserves_latest_home(self) -> None:
        """旧环境只在显式排空重建升级，备份不回写凭据。@return None。"""
        self._isolated_docker()
        with self.database() as connection:
            connection.execute("UPDATE accounts SET cc2api_account_id=NULL WHERE id=1")
        row = self.runtime._row("synthetic", 1)
        self.runtime._update(row, generation=8, container_id="legacy", state="stopped")
        root = self.runtime._root(row)
        atomic_json(root / "home/.claude.json", {"userID": "d" * 64})
        atomic_json(root / "home/.claude/.credentials.json", {"latest": "synthetic-latest-rotation"})
        before = (root / "home/.claude/.credentials.json").read_bytes()
        old = Mock(id="legacy", labels=self.runtime._labels(row), status="exited")
        self.client.containers.get.side_effect = lambda identifier: old
        with self.assertRaisesRegex(ValueError, "空闲重建"):
            self.runtime.ensure({"id": 1, "name": "synthetic"})
        self.runtime.maintenance(row["environment_id"], "rebuild")
        current = self.runtime._row("synthetic", 1)
        self.assertEqual(2, current["isolation_version"])
        self.assertEqual(8, current["generation"])
        self.assertEqual(row["fingerprint_json"], current["fingerprint_json"])
        self.assertEqual(before, (root / "home/.claude/.credentials.json").read_bytes())
        self.assertTrue((root / "runtime/isolation-upgrade/before.sqlite").is_file())
        self.assertIsNone(current["container_id"])
        old.remove.assert_called_once_with()

    def test_atomic_json_and_identity_reject_link_parent_escape(self) -> None:
        """JSON 读写不能沿业务链接访问宿主其他目录，最终文件替换不改变链接目标。@return None。"""
        outside = self.root / "private-other"
        outside.mkdir()
        target = outside / "identity.json"
        atomic_json(target, {"userID": "e" * 64})
        before = target.read_bytes()
        link = self.root / "account-link"
        link.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            atomic_json(link / "identity.json", {"bad": True})
        self.assertEqual(before, target.read_bytes())
        row, home, _ = self._identity_configuration()
        home.unlink()
        home.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "缺失或损坏"):
            self.runtime.read_cli_identity(row, "2.1.293")
        atomic_json(home, {"local": True})
        self.assertFalse(home.is_symlink())
        self.assertEqual(before, target.read_bytes())

    def test_atomic_json_concurrent_writers_leave_complete_private_document(self) -> None:
        """凭据写入并发时不得共用临时文件或留下半个 JSON。@return None。"""
        path = self.root / "private" / "credentials.json"
        errors = []

        def write(index):
            """模拟独立发布者并记录实际错误。"""
            try:
                atomic_json(path, {"version": index, "payload": "x" * 2000})
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=write, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertFalse(errors)
        self.assertEqual(json.loads(path.read_text())["payload"], "x" * 2000)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual([item.name for item in path.parent.iterdir()], ["credentials.json"])

    def test_owner_transition_fences_both_bindings_until_transaction_finishes(self) -> None:
        """改绑写库前停止旧实例，写库后才释放两端入场门禁。@return None。"""
        row = self.runtime._row("synthetic", 1)
        self.runtime._update(row, container_id="old-instance")
        lease = {"owner": "binding:test", "generation": "synthetic-generation"}
        self.gateway._request.return_value = {"active": 0, "waiting": 0, "lease": lease}
        # GET 空闲后 prepare 原子设门禁，事务中的 lease 一直存在。
        self.gateway._request.side_effect = lambda method, path, *args: {"active": 0, "waiting": 0, "lease": None if method == "GET" else lease}
        container = Mock()
        with patch.object(self.runtime, "_container", return_value=container), patch.object(self.runtime, "_running_sender_active", return_value=0):
            with self.runtime.owner_transition({"id": 1, "name": "synthetic", "cc2api_account_id": 7}, 8):
                container.stop.assert_called_once()
                self.assertFalse(any(call.args[2].get("operation") == "release" for call in self.gateway._request.call_args_list if len(call.args) > 2))
                with self.database() as connection:
                    connection.execute("UPDATE accounts SET cc2api_account_id=8 WHERE id=1")
        released = [call.args[1] for call in self.gateway._request.call_args_list if len(call.args) > 2 and call.args[2].get("operation") == "release"]
        self.assertEqual(released, ["/admin/runtime/accounts/8/lease", "/admin/runtime/accounts/7/lease"])

    def test_owner_transition_busy_refuses_before_stopping_container(self) -> None:
        """API 活动状态不能被绑定操作截断。@return None。"""
        self.gateway._request.return_value = {"active": 1, "waiting": 0, "lease": None}
        with self.assertRaisesRegex(ValueError, "活动"):
            with self.runtime.owner_transition({"id": 1, "name": "synthetic", "cc2api_account_id": 7}, None):
                self.fail("不得进入绑定事务")
        self.client.containers.get.assert_not_called()

    def test_owner_transition_archives_kernel_history_before_new_native_transport(self) -> None:
        """合法改绑归档旧选择后，新账号经真实ensure和transport取得当前绑定。@return None。"""
        containers = self._isolated_docker()
        self.client.images.get.return_value.attrs['Config']['Labels']['vibebench.native-runtime'] = '293-raw-1'
        account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7,
            'upstream_socks5_host': '192.0.2.2', 'upstream_socks5_port': 1080}
        leases = {}
        def gateway(method, path, body=None):
            """提供原生配置并按归属保持两端绑定门禁。@return 配置或租约。"""
            if path.endswith('/config'):
                return {'auth_type': 'oauth', 'status': 'active', 'proxy_url': '',
                    'request_backend': 'native293', 'concurrency': 3}
            if method == 'POST':
                if body['operation'] == 'release':
                    self.assertEqual(leases[path]['owner'], body['owner'])
                    leases.pop(path)
                else:
                    leases[path] = {'owner': body['owner'], 'generation': path}
            return {'active': 0, 'waiting': 0, 'lease': leases.get(path)}
        self.gateway._request.side_effect = gateway
        with patch.object(self.runtime, '_make_room'), patch.object(self.runtime, '_sync_proxy'), \
                patch.object(self.runtime, '_sender_active', return_value=0), \
                patch.object(self.runtime, '_notify_native_preparation'), \
                patch.dict(os.environ, {'V3_NATIVE_SENDER_MEMORY': '1536m'}):
            row, _ = self.runtime.ensure(account)
            for container in containers.values():
                container.stop.side_effect = lambda *args, current=container, **kwargs: setattr(current, 'status', 'exited')
                container.start.side_effect = lambda current=container: setattr(current, 'status', 'running')
            path = self.runtime._root(row) / 'runtime/native-kernel-upgrade.json'
            original = {'state': 'restored', 'management': 'platform', 'account_id': 7, 'current': None}
            atomic_json(path, original)
            with self.runtime.owner_transition(account, 8):
                self.assertEqual(len(leases), 2)
                self.assertFalse(path.exists())
                with self.database() as connection:
                    connection.execute('UPDATE accounts SET cc2api_account_id=8 WHERE id=1')
            binding = self.runtime.transport({**account, 'cc2api_account_id': 8}, '2.1.293')
            self.assertEqual(binding['account_id'], 8)
            self.assertGreater(binding['generation'], row['generation'])
            self.assertEqual(json.loads(path.with_name('native-kernel-upgrade.account-7.json').read_text()), original)
            self.assertEqual(leases, {})

    def test_binding_archive_survives_interrupted_transaction_and_detach_rebind(self) -> None:
        """交接前中断保留归档，重试、解绑及首次再绑定均通过历史归属门禁。@return None。"""
        row = self.runtime._row('synthetic', 1)
        path = self.runtime._root(row) / 'runtime/native-kernel-upgrade.json'
        atomic_json(path, {'state': 'active', 'account_id': 7, 'current': {'release': 'v0.1.0-beta.6'}})
        self.gateway._request.side_effect = lambda method, path, *args: {'active': 0, 'waiting': 0,
            'lease': None if method == 'GET' else {'owner': 'binding:synthetic', 'generation': 'synthetic'}}
        profile = self.root / 'profiles/synthetic/.credentials.json'
        atomic_json(profile, {})
        with patch.object(self.runtime, '_stop_environment'), \
                patch.object(self.runtime, '_running_sender_active', return_value=0), \
                patch.object(self.runtime, '_local_credentials', return_value={}), \
                patch.object(self.runtime, 'sync_credentials'):
            account = {'id': 1, 'name': 'synthetic', 'cc2api_account_id': 7}
            with self.assertRaisesRegex(OSError, '合成交接中断'):
                with self.runtime.owner_transition(account, 8):
                    raise OSError('合成交接中断')
            validate_records(self.runtime._root(row), 7)
            for previous, target in ((7, 8), (8, None), (None, 9)):
                if previous is not None:
                    atomic_json(path, {'state': 'restored', 'management': 'platform', 'account_id': previous})
                with self.runtime.owner_transition({**account, 'cc2api_account_id': previous}, target):
                    with self.database() as connection:
                        connection.execute('UPDATE accounts SET cc2api_account_id=? WHERE id=1', (target,))
                validate_records(self.runtime._root(row), target)
                self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
