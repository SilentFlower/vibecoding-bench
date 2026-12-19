"""系统更新排空、滚动更新与重建对凭据归属静态待重授权态的放行与安全红线验证。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from fastapi import FastAPI

from credential_ownership import (
    is_static_gateway_reconcile,
    ownership_blocks_maintenance,
    remote_matches_static_gateway_reconcile,
)
from system_updates import (
    AccountRolloutWaiting,
    EnvironmentUpdate,
    _rollout_lease,
    rollout_account,
    runtime_snapshot,
    system_updates_router,
)


def _static_reconcile_record(account_id: int = 16, remote_id: int = 13,
                             environment_id: str | None = None) -> dict:
    """构造与真实 ``CredentialOwnership`` 结构一致的静态网关待重授权记录。

    :param account_id: 本地账号 ID。
    :param remote_id: 绑定网关账号 ID。
    :param environment_id: 固定环境 ID，省略时按账号 ID 生成 32 位十六进制值。
    :return: 完整的静态网关待重授权记录字典。
    """
    eid = environment_id or f'{account_id:032x}'
    return {
        'schema': 1,
        'account_id': account_id,
        'remote_id': remote_id,
        'owner': 'gateway',
        'phase': 'reconcile',
        'stage': 'ready',
        'generation': 'a' * 32,
        'gateway_refresh_pending': True,
        'refresh_pending': False,
        'retired': False,
        'input': {
            'protocol': 1,
            'operation_id': 'b' * 32,
            'action': 'prepare',
            'direction': 'attach',
            'identity': {
                'deployment_id': 'synthetic',
                'environment_id': eid,
                'bench_account_id': account_id,
                'device_id': 'c' * 64,
                'email': 'reconcile@example.test',
                'account_uuid': 'acct-uuid-16',
                'organization_uuid': 'org-uuid-16',
            },
            'expected_generation': None,
            'source_refresh_sha256': 'd' * 64,
            'lease_owner': None,
        },
        'original_binding': None,
        'original_action': 'bind',
        'created': False,
    }


def _http_503(path: str) -> ConnectionError:
    """构造与 ``cc2api_client._request`` 一致的 503 包装异常。

    :param path: 触发 503 的网关请求路径。
    :return: 以 ``HTTPError(503)`` 为 ``__cause__`` 的 ``ConnectionError``。
    """
    cause = HTTPError(f'http://gateway{path}', 503, 'Service Unavailable', {}, None)
    error = ConnectionError('cc2api 请求失败：账号凭据正在交接或需要核对，不能启动普通 CLI 作业')
    error.__cause__ = cause
    return error


class CredentialOwnershipMaintenanceHelperTests(unittest.TestCase):
    """逐项核对静态网关待重授权放行条件与所有必须拦截的边界状态。"""

    def test_static_gateway_reconcile_helper_matches_only_exact_static_state(self) -> None:
        """仅精确匹配静态网关待重授权态，其余所有危险状态均严格拦截。:return: None。"""
        base = _static_reconcile_record()
        self.assertTrue(is_static_gateway_reconcile(base))
        self.assertFalse(ownership_blocks_maintenance(base))

        # 真实落库记录中未写入 refresh_pending 键时同样属于静态网关待重授权态。
        without_refresh_key = {key: value for key, value in base.items() if key != 'refresh_pending'}
        self.assertTrue(is_static_gateway_reconcile(without_refresh_key))
        self.assertFalse(ownership_blocks_maintenance(without_refresh_key))

        # 空记录与正常 ready 记录不阻塞维护。
        self.assertFalse(ownership_blocks_maintenance(None))
        ready = {**base, 'phase': 'ready', 'gateway_refresh_pending': False}
        self.assertFalse(is_static_gateway_reconcile(ready))
        self.assertFalse(ownership_blocks_maintenance(ready))

        blocked_cases = [
            ('refresh_pending_true', {**base, 'refresh_pending': True}),
            ('phase_handoff', {**base, 'phase': 'handoff'}),
            ('phase_reauth', {**base, 'phase': 'reauth'}),
            ('local_reconcile', {**base, 'owner': 'local'}),
            ('local_refresh_pending', {**base, 'owner': 'local', 'gateway_refresh_pending': False, 'refresh_pending': True}),
            ('stage_prepared', {**base, 'stage': 'prepared'}),
            ('stage_importing', {**base, 'stage': 'importing'}),
            ('stage_mirrored', {**base, 'stage': 'mirrored'}),
            ('stage_none', {**base, 'stage': None}),
            ('stage_missing', {key: value for key, value in base.items() if key != 'stage'}),
            ('gateway_refresh_pending_false', {**base, 'gateway_refresh_pending': False}),
            ('gateway_refresh_pending_non_bool', {**base, 'gateway_refresh_pending': 1}),
            ('retired_true', {**base, 'retired': True}),
            ('ready_with_gateway_refresh_pending', {**base, 'phase': 'ready', 'gateway_refresh_pending': True}),
            ('ready_with_stage_prepared', {**base, 'phase': 'ready', 'gateway_refresh_pending': False, 'stage': 'prepared'}),
        ]
        for label, state in blocked_cases:
            with self.subTest(case=label):
                self.assertFalse(is_static_gateway_reconcile(state))
                self.assertTrue(ownership_blocks_maintenance(state))

    def test_remote_matches_static_gateway_reconcile_requires_exact_identity_and_generation(self) -> None:
        """网关远端归属响应必须同时匹配协议、所有者、阶段、代次和身份证明。:return: None。"""
        local = _static_reconcile_record()
        remote_ok = {
            'protocol': 1,
            'ownership': {
                'owner': 'gateway',
                'phase': 'reconcile',
                'generation': local['generation'],
                'identity': local['input']['identity'],
            },
        }
        self.assertTrue(remote_matches_static_gateway_reconcile(local, remote_ok))

        for label, bad in [
            ('wrong_protocol', {**remote_ok, 'protocol': 2}),
            ('remote_reauth', {'protocol': 1, 'ownership': {**remote_ok['ownership'], 'phase': 'reauth'}}),
            ('remote_ready', {'protocol': 1, 'ownership': {**remote_ok['ownership'], 'phase': 'ready'}}),
            ('remote_local', {'protocol': 1, 'ownership': {**remote_ok['ownership'], 'owner': 'local'}}),
            ('wrong_generation', {'protocol': 1, 'ownership': {**remote_ok['ownership'], 'generation': 'f' * 32}}),
            ('wrong_identity', {'protocol': 1, 'ownership': {**remote_ok['ownership'], 'identity': {'email': 'other'}}}),
            ('missing_ownership', {'protocol': 1, 'ownership': None}),
        ]:
            with self.subTest(case=label):
                self.assertFalse(remote_matches_static_gateway_reconcile(local, bad))


class SystemUpdatesStaticReconcileTests(unittest.TestCase):
    """验证系统更新快照、滚动更新与重建对静态待重授权账号的行为与安全边界。"""

    def setUp(self) -> None:
        """构造含绑定 CC 账号的独立 SQLite 与运行时替身。:return: None。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'runtime').mkdir(parents=True)
        self.eid = f'{16:032x}'
        self.database = self.root / 'bench.sqlite'
        with sqlite3.connect(self.database) as connection:
            connection.executescript(
                'CREATE TABLE accounts(id INTEGER,name TEXT,cc2api_account_id INTEGER,enabled INTEGER);'
                'CREATE TABLE account_environments(environment_id TEXT,generation INTEGER,state TEXT,name TEXT,'
                'account_id INTEGER,fingerprint_json TEXT,container_id TEXT,sender_container_id TEXT,network_container_id TEXT);'
                "INSERT INTO accounts VALUES(16,'acct-16',13,1);"
                f"INSERT INTO account_environments VALUES('{self.eid}',7,'stopped','acct-16',16,'{{}}',NULL,NULL,NULL);"
            )

        def connect():
            """返回独立数据库连接。:return: SQLite 连接。"""
            connection = sqlite3.connect(self.database)
            connection.row_factory = sqlite3.Row
            return connection

        self.connect = connect
        self.ownership_record = _static_reconcile_record(16, 13, self.eid)
        self.ownership = SimpleNamespace(
            state=lambda account_id: dict(self.ownership_record) if account_id == 16 and self.ownership_record else None,
            guard=Mock(side_effect=ValueError('账号凭据正在交接、重授权或需要对账，请先完成原操作')),
        )
        self.lease_snapshot = {
            'active': 0,
            'waiting': 0,
            'importing': 0,
            'lease': None,
            'holders': [],
            'tui_pending': False,
        }
        self.gateway = SimpleNamespace(_request=Mock(side_effect=self._gateway_request))
        self.runtime = SimpleNamespace(
            deployment='synthetic',
            database=connect,
            environment_lock=lambda identifier: threading.RLock(),
            environment_jobs=lambda identifier: [],
            _execution_records=lambda row: [],
            _root=lambda row: self.root,
            _running_sender_active=lambda row: 0,
            credential_ownership=self.ownership,
            gateway=self.gateway,
        )
        gate = patch('system_updates.UPDATE_GATE', SimpleNamespace(state=lambda: {'phase': 'blocked', 'active': 0}))
        pending = patch('system_updates.pending_upgrade', return_value=None)
        gate.start()
        pending.start()
        self.addCleanup(gate.stop)
        self.addCleanup(pending.stop)

    def _gateway_request(self, method: str, path: str, body: dict | None = None, **kwargs):
        """默认返回空闲租约快照，模拟处于静态对账态的网关账号。:return: 合成网关响应。"""
        if method == 'GET' and path == '/admin/runtime/accounts/13/lease':
            return dict(self.lease_snapshot)
        raise AssertionError(f'意外网关请求 {method} {path}')

    def test_runtime_snapshot_allows_static_gateway_reconcile_without_mutating_state(self) -> None:
        """静态网关待重授权态且无在途租约时，系统更新快照放行且不修改归属状态。:return: None。"""
        before = json.dumps(self.ownership_record, sort_keys=True)
        snapshot = runtime_snapshot(self.runtime)
        self.assertTrue(snapshot['ready'])
        self.assertEqual([], snapshot['blockers'])
        self.assertEqual(before, json.dumps(self.ownership_record, sort_keys=True))

    def test_runtime_snapshot_still_blocks_static_reconcile_when_lease_or_activity_present(self) -> None:
        """即使处于静态网关待重授权态，任何活跃流、等待、导入或租约仍严格阻断系统更新。:return: None。"""
        for label, override in [
            ('active', {'active': 1}),
            ('waiting', {'waiting': 1}),
            ('importing', {'importing': 1}),
            ('lease', {'lease': {'owner': 'login:sid', 'generation': 'g1'}}),
            ('holders', {'holders': [{'owner': 'other', 'generation': 'g1'}]}),
            ('tui_pending', {'tui_pending': True}),
        ]:
            with self.subTest(case=label):
                self.lease_snapshot = {
                    'active': 0, 'waiting': 0, 'importing': 0,
                    'lease': None, 'holders': [], 'tui_pending': False, **override,
                }
                snapshot = runtime_snapshot(self.runtime)
                self.assertFalse(snapshot['ready'])
                self.assertTrue(any('账号 API 或运行租约尚未收口' in item for item in snapshot['blockers']))

    def test_runtime_snapshot_strictly_blocks_all_non_static_ownership_states(self) -> None:
        """本地刷新、交接、重授权、本地待对账及未落地 stage 在系统更新快照中继续严格拦截。:return: None。"""
        base = _static_reconcile_record(16, 13, self.eid)
        blocked = [
            ('refresh_pending', {**base, 'refresh_pending': True}),
            ('handoff', {**base, 'phase': 'handoff'}),
            ('reauth', {**base, 'phase': 'reauth'}),
            ('local_reconcile', {**base, 'owner': 'local'}),
            ('stage_prepared', {**base, 'stage': 'prepared'}),
            ('stage_importing', {**base, 'stage': 'importing'}),
            ('stage_mirrored', {**base, 'stage': 'mirrored'}),
            ('stage_missing', {k: v for k, v in base.items() if k != 'stage'}),
            ('gateway_refresh_pending_false', {**base, 'gateway_refresh_pending': False}),
            ('retired', {**base, 'retired': True}),
        ]
        for label, state in blocked:
            with self.subTest(case=label):
                self.ownership_record = state
                snapshot = runtime_snapshot(self.runtime)
                self.assertFalse(snapshot['ready'])
                self.assertTrue(any('凭据交接或刷新结果尚未确认' in item for item in snapshot['blockers']))

    def test_rollout_account_safely_stops_static_gateway_reconcile_under_gateway_503(self) -> None:
        """滚动更新遇到静态待重授权本机账号且网关拒绝租约(503)时，安全移除旧容器并停机退场，不唤醒容器也不修改对账态。:return: None。"""
        old_image = 'sha256:' + '1' * 64
        new_image = 'sha256:' + '2' * 64
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "UPDATE account_environments SET state='ready',container_id='cli-1',sender_container_id='snd-1',network_container_id='net-1' WHERE environment_id=?",
                (self.eid,),
            )

        def gateway_request(method: str, path: str, body: dict | None = None, **kwargs):
            if path == '/admin/runtime/accounts/13/lease':
                if method == 'GET':
                    return dict(self.lease_snapshot)
                if method == 'POST' and body and body.get('operation') == 'prepare':
                    raise _http_503(path)
            if method == 'GET' and path == '/admin/accounts/13/oauth-ownership':
                return {
                    'protocol': 1,
                    'ownership': {
                        'owner': 'gateway',
                        'phase': 'reconcile',
                        'generation': self.ownership_record['generation'],
                        'identity': self.ownership_record['input']['identity'],
                    },
                }
            if method == 'GET' and path == '/admin/accounts/13/work-control':
                return {'work_enabled': True}
            if method == 'GET' and path == '/admin/runtime/accounts/13/config':
                return {'account_id': 13, 'auth_type': 'oauth', 'status': 'active', 'proxy_url': ''}
            raise AssertionError(f'意外网关请求 {method} {path} {body}')

        self.gateway._request.side_effect = gateway_request
        stopped_calls = []

        def update_row(row, **fields):
            row.update(fields)
            with sqlite3.connect(self.database) as connection:
                for key, value in fields.items():
                    connection.execute(f'UPDATE account_environments SET {key}=? WHERE environment_id=?', (value, row['environment_id']))

        self.runtime.owns_environment = lambda row: True
        self.runtime._check_node_fence = lambda row: None
        self.runtime._stop_environment = Mock(side_effect=lambda row, remove=False: stopped_calls.append(remove))
        self.runtime._update = update_row
        self.runtime.ensure = Mock(side_effect=AssertionError('静态待重授权账号不应被唤醒'))
        self.runtime.rollout_capacity = lambda row: threading.RLock()

        origin = {'release': 'old-account', 'image_id': old_image}
        body = EnvironmentUpdate(
            operation_id='op-1', epoch='ep-1', environment_id=self.eid, generation=7, action='rollout',
        )
        record = {
            'target_image_id': new_image,
            'account_release': 'new-account',
            'environments': {
                self.eid: {
                    'account_id': 16,
                    'gateway_account_id': 13,
                    'generation': 7,
                    'origin': origin,
                    'roles': {'cli': 'cli-1', 'sender': 'snd-1', 'network': 'net-1'},
                },
            },
        }
        before = json.dumps(self.ownership_record, sort_keys=True)
        with patch('system_updates.image_origin', return_value=origin), \
                patch('system_updates.sender_install_busy', return_value=False), \
                patch('system_updates.partial_restore_ready') as partial, \
                patch('system_updates.validate_records'), \
                patch('system_updates.migrate_records'), \
                patch('system_updates.read_resources', return_value={'cpus': {}, 'persisted_cpus': False}):
            state = rollout_account(self.runtime, body, record)
        self.assertEqual('stopped', state)
        self.assertEqual([True], stopped_calls)
        self.runtime.ensure.assert_not_called()
        self.ownership.guard.assert_not_called()
        self.assertIsNone(partial.call_args.kwargs['lease_proof'])
        self.assertEqual(before, json.dumps(self.ownership_record, sort_keys=True))

        # 若静态待重授权账号存在活跃流量，_rollout_lease 必须继续等待。
        self.lease_snapshot['active'] = 1
        with self.assertRaises(AccountRolloutWaiting):
            with _rollout_lease(self.runtime, 13, 'maintenance:system-update:op-1:env',
                                static_reconcile_account={'id': 16}):
                self.fail('存在活跃流量时不应放行滚动停机')

        # 若变为本地 refresh_pending 等危险态，rollout_account 必须交由 guard 严格阻断。
        self.lease_snapshot['active'] = 0
        self.ownership_record = {**self.ownership_record, 'refresh_pending': True}
        with self.assertRaisesRegex(ValueError, '凭据正在交接'):
            rollout_account(self.runtime, body, record)

    def test_environment_rebuild_keeps_static_gateway_reconcile_stopped_without_ensure(self) -> None:
        """全量重建/恢复入口对静态网关待重授权账号只停机移除旧角色并保持 stopped，不触发 ensure 抛错。:return: None。"""
        with sqlite3.connect(self.database) as connection:
            connection.execute("UPDATE account_environments SET state='ready' WHERE environment_id=?", (self.eid,))

        self.runtime._stop_environment = Mock()
        self.runtime._update = lambda row, **fields: row.update(fields)
        self.runtime.ensure = Mock(side_effect=AssertionError('静态待重授权账号不应调用 ensure'))
        evidence = {'ready': True, 'active': 0, 'environments': []}
        gate = {'phase': 'blocked', 'operation_id': 'op-rebuild', 'epoch': 'ep-rebuild'}
        with patch('system_updates.UPDATE_GATE', SimpleNamespace(state=lambda: gate)), \
                patch('system_updates.update_token', return_value='synthetic-token'), \
                patch('system_updates.runtime_snapshot', return_value=evidence), \
                patch('system_updates.validate_records'), \
                patch('system_updates.migrate_records'):
            app = FastAPI()
            app.include_router(system_updates_router(lambda: self.runtime))

            async def post(payload: dict):
                messages = []

                async def receive():
                    return {'type': 'http.request', 'body': json.dumps(payload).encode(), 'more_body': False}

                async def send(message):
                    messages.append(message)

                path = '/internal/v3/system-updates/environment'
                scope = {
                    'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1',
                    'method': 'POST', 'scheme': 'http', 'path': path, 'raw_path': path.encode(),
                    'query_string': b'', 'root_path': '', 'server': ('test', 80), 'client': ('test', 1),
                    'headers': [(b'content-type', b'application/json'), (b'x-v3-update-token', b'synthetic-token')],
                }
                await app(scope, receive, send)
                status = next(item['status'] for item in messages if item['type'] == 'http.response.start')
                data = json.loads(b''.join(item.get('body', b'') for item in messages if item['type'] == 'http.response.body'))
                return status, data

            status, data = asyncio.run(post({
                'operation_id': gate['operation_id'], 'epoch': gate['epoch'],
                'environment_id': self.eid, 'generation': 7, 'action': 'rebuild',
            }))
        self.assertEqual(200, status)
        self.assertEqual('stopped', data['state'])
        self.assertIsNone(data['origin'])
        self.runtime._stop_environment.assert_called_once()
        self.runtime.ensure.assert_not_called()


class SystemUpdateEventsBridgeTests(unittest.TestCase):
    """验证编排器 /api/system-updates/events 透传宿主 SSE 流、游标与旧宿主 404。"""

    def _run_get(self, app: FastAPI, path: str, *, query: str = '', headers: dict | None = None):
        async def execute():
            messages = []

            async def receive():
                await asyncio.Event().wait()

            async def send(message):
                messages.append(message)

            scope = {
                'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1',
                'method': 'GET', 'scheme': 'http', 'path': path, 'raw_path': path.encode(),
                'query_string': query.encode(), 'root_path': '', 'server': ('test', 80), 'client': ('test', 1),
                'headers': [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
            }
            await app(scope, receive, send)
            start = next(m for m in messages if m['type'] == 'http.response.start')
            body = b''.join(m.get('body', b'') for m in messages if m['type'] == 'http.response.body')
            return start['status'], dict(start['headers']), body

        return asyncio.run(execute())

    def test_events_endpoint_streams_sse_cursor_and_passes_through_404(self) -> None:
        """真实 Unix socket 转发 Last-Event-ID 与 SSE 块，旧宿主 404 原样返回供前端降级。"""
        import os
        import socketserver
        from http.server import BaseHTTPRequestHandler

        seen_requests = []
        mode = {'status': 200}

        class FakeUpdater(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen_requests.append((self.path, self.headers.get('Last-Event-ID'), self.headers.get('Authorization')))
                if mode['status'] == 404:
                    raw = json.dumps({'detail': '更新接口不存在'}).encode()
                    self.send_response(404)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.end_headers()
                self.wfile.write(b'id: 7\nevent: update\ndata: {"id":7,"step":"download","level":"info","message":"ok"}\n\n')
                self.wfile.flush()

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        with tempfile.TemporaryDirectory() as folder:
            sock_dir = Path(folder)
            token = 'a' * 64
            (sock_dir / 'token').write_text(token)
            os.chmod(sock_dir / 'token', 0o600)
            sock_path = sock_dir / 'updater.sock'
            server = Server(str(sock_path), FakeUpdater)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            app = FastAPI()
            app.include_router(system_updates_router(lambda: None))
            try:
                with patch.dict(os.environ, {'V3_UPDATE_SOCKET_DIR': str(sock_dir)}):
                    status, headers, body = self._run_get(app, '/api/system-updates/events',
                        headers={'Last-Event-ID': '6'})
                    self.assertEqual(status, 200)
                    self.assertIn(b'text/event-stream', headers[b'content-type'])
                    self.assertIn(b'id: 7', body)
                    self.assertEqual(seen_requests[-1][0], '/events?after=6')
                    self.assertEqual(seen_requests[-1][1], '6')
                    self.assertEqual(seen_requests[-1][2], 'Bearer ' + token)

                    mode['status'] = 404
                    status_404, _, _ = self._run_get(app, '/api/system-updates/events')
                    self.assertEqual(status_404, 404)

                    status_bad, _, _ = self._run_get(app, '/api/system-updates/events', query='after=bad')
                    self.assertEqual(status_bad, 400)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(2)

    def test_events_disconnect_during_idle_read_does_not_block_event_loop(self) -> None:
        """SSE 空闲阻塞读取期间客户端断开时，事件循环零阻塞且并发 /version 毫秒级返回。"""
        import os
        import select as py_select
        import socket as py_socket
        import socketserver
        import time
        from http.server import BaseHTTPRequestHandler

        peer_closed = threading.Event()
        release_server = threading.Event()

        class IdleStreamUpdater(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.send_header('X-V3-Event-Stream-Id', 'stream-idle-1')
                self.end_headers()
                self.wfile.write(b': connected\n\n')
                self.wfile.flush()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not release_server.is_set():
                    ready, _, _ = py_select.select([self.connection], [], [], 0.05)
                    if ready and not self.connection.recv(1, py_socket.MSG_PEEK):
                        peer_closed.set()
                        return

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        with tempfile.TemporaryDirectory() as folder:
            sock_dir = Path(folder)
            token = 'c' * 64
            (sock_dir / 'token').write_text(token)
            os.chmod(sock_dir / 'token', 0o600)
            sock_path = sock_dir / 'updater.sock'
            server = Server(str(sock_path), IdleStreamUpdater)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            app = FastAPI()
            app.include_router(system_updates_router(lambda: None))
            try:
                async def exercise():
                    disconnect = asyncio.Event()
                    first_chunk = asyncio.Event()
                    stream_headers = {}

                    async def stream_receive():
                        await disconnect.wait()
                        return {'type': 'http.disconnect'}

                    async def stream_send(message):
                        if message['type'] == 'http.response.start':
                            stream_headers.update(dict(message['headers']))
                        elif message['type'] == 'http.response.body' and message.get('body'):
                            first_chunk.set()

                    stream_scope = {
                        'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1',
                        'method': 'GET', 'scheme': 'http', 'path': '/api/system-updates/events',
                        'raw_path': b'/api/system-updates/events', 'query_string': b'', 'root_path': '',
                        'server': ('test', 80), 'client': ('test', 1), 'headers': [],
                    }
                    stream_task = asyncio.create_task(app(stream_scope, stream_receive, stream_send))
                    await asyncio.wait_for(first_chunk.wait(), timeout=2.0)
                    self.assertEqual(stream_headers.get(b'x-v3-event-stream-id'), b'stream-idle-1')
                    # 客户端断连并取消空闲流，同时立即并发调用 /version 验证事件循环零阻塞。
                    disconnect.set()
                    stream_task.cancel()
                    started = time.monotonic()
                    version_msgs = []
                    sent = False

                    async def v_receive():
                        nonlocal sent
                        if not sent:
                            sent = True
                            return {'type': 'http.request', 'body': b'', 'more_body': False}
                        await asyncio.Event().wait()

                    async def v_send(message):
                        version_msgs.append(message)

                    v_scope = {
                        'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1',
                        'method': 'GET', 'scheme': 'http', 'path': '/api/system-updates/version',
                        'raw_path': b'/api/system-updates/version', 'query_string': b'', 'root_path': '',
                        'server': ('test', 80), 'client': ('test', 1), 'headers': [],
                    }
                    await asyncio.wait_for(app(v_scope, v_receive, v_send), timeout=1.0)
                    elapsed = time.monotonic() - started
                    try:
                        await asyncio.wait_for(stream_task, timeout=1.0)
                    except asyncio.CancelledError:
                        pass
                    return elapsed, next(m['status'] for m in version_msgs if m['type'] == 'http.response.start')

                with patch.dict(os.environ, {'V3_UPDATE_SOCKET_DIR': str(sock_dir)}):
                    elapsed, version_status = asyncio.run(exercise())
                self.assertEqual(version_status, 200)
                self.assertLess(elapsed, 0.5, '空闲 SSE 断连阻塞了事件循环')
                self.assertTrue(peer_closed.wait(2.0), '服务端未迅速感知断连释放订阅名额')
            finally:
                release_server.set()
                server.shutdown()
                server.server_close()
                thread.join(2)


if __name__ == '__main__':
    unittest.main()
