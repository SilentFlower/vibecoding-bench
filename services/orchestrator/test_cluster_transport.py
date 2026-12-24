"""以回环 HTTP 和进程内 ASGI 验证节点转接的流、取消及权限边界。"""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import tempfile
import threading
import unittest
import uuid
import time
from base64 import b64encode
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import FastAPI, Request
from httpx import (ASGITransport, AsyncBaseTransport, AsyncByteStream, AsyncClient, ByteStream, ConnectError,
                   MockTransport, ReadTimeout, RemoteProtocolError, WriteTimeout, create_ssl_context)
from httpx import Response as SenderResponse
from starlette.responses import Response, StreamingResponse
from uvicorn import Config, Server

from cluster_service import ClusterService
from cluster_store import ClusterStore
from cluster_transport import NodeTransport, NodeTransports, node_transport_router
from database_migrations import apply_migrations
from system_update_gate import DeploymentGate
from runtime_files import atomic_json
from system_update_rollout import rollout_path
import test_cluster_ssh as ssh_fixture


async def _chunked(payload: bytes):
    yield payload


class _ClusterTransportFixture(unittest.IsolatedAsyncioTestCase):
    """共用真实回环与进程内回归的中央数据库和转发路由。"""

    def setUp(self) -> None:
        """建立隔离账号、节点归属及转发应用。:return: None。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database_path = self.root / 'bench.sqlite'
        connection = self.database()
        try:
            apply_migrations(connection)
            with connection:
                connection.execute("INSERT INTO accounts(id,name,profile_path) VALUES(1,'synthetic','profiles/synthetic')")
                connection.execute("INSERT INTO account_environments(environment_id,name,account_id,fingerprint_json,generation) VALUES(?, 'synthetic',1,'{}',2)", ('e' * 32,))
                self.node_id = connection.execute("INSERT INTO cluster_nodes(node_key,name,kind,config_json,created_at) VALUES(?,'节点','ssh','{}',0)", ('a' * 32,)).lastrowid
                connection.execute('UPDATE account_node_assignments SET node_id=? WHERE account_id=1', (self.node_id,))
        finally:
            connection.close()
        self.store = ClusterStore(self.database, threading.Lock())
        self.registry = NodeTransports(self.store)
        self.socket_path = self.root / 'sender.sock'
        self.secret = 'synthetic-sender-token-' * 3
        self.entry = NodeTransport(self.node_id, 'a' * 32, 1, 'e' * 32, 1, 2, self.socket_path, self.secret)
        self.registry.register(self.entry)
        self.gate = DeploymentGate()
        self.gate_patch = patch('cluster_transport.UPDATE_GATE', self.gate)
        self.gate_patch.start()
        self.addCleanup(self.gate_patch.stop)
        self.environment_patch = patch.dict(os.environ, {'V3_DEPLOYMENT_ID': 'synthetic'})
        self.environment_patch.start()
        self.addCleanup(self.environment_patch.stop)
        self.app = FastAPI()
        self.app.include_router(node_transport_router(lambda: self.registry))
        key = hashlib.sha256(b'synthetic').hexdigest()[:12]
        self.path = f'/cluster-transports/v2/{key}/{"a" * 32}/{"e" * 32}/1/internal/send'

    def database(self):
        """打开隔离 SQLite。:return: 待关闭的连接。"""
        connection = sqlite3.connect(self.database_path)
        connection.row_factory = sqlite3.Row
        return connection

    def headers(self) -> dict:
        """生成仅在测试中使用的合成私有认证。:return: 请求头。"""
        return {'authorization': 'Bearer ' + self.secret, 'x-v3-relay-token': 'central-private-token',
            'connection': 'keep-alive, x-private-hop', 'x-private-hop': 'hidden'}


class ClusterTransportTests(_ClusterTransportFixture):
    """使用独立数据库和真实流式服务器核对转发结果。"""

    async def asyncSetUp(self) -> None:
        """启动发送器和中央转接两端回环服务。:return: None。"""
        self.requests = []
        self.stream_closed = asyncio.Event()
        self.compressed = gzip.compress('节点原始响应'.encode())
        sender = FastAPI()

        @sender.api_route('/internal/{path:path}', methods=['GET', 'POST'])
        async def receive(path: str, request: Request):
            self.requests.append((path, dict(request.headers), await request.body()))
            if request.headers.get('x-synthetic-mode') == 'stream':
                async def events():
                    try:
                        while True:
                            yield b'data: synthetic\n\n'
                            await asyncio.sleep(0.05)
                    finally:
                        self.stream_closed.set()
                return StreamingResponse(events(), media_type='text/event-stream')
            return Response(self.compressed, status_code=201, headers={'content-encoding': 'gzip',
                'content-type': 'application/json', 'connection': 'close, x-node-private', 'x-node-private': 'hidden'})

        self.servers = []
        unix = socket.socket(socket.AF_UNIX)
        unix.bind(str(self.socket_path))
        self.addCleanup(unix.close)
        await self.start_server(sender, unix)
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        self.addCleanup(listener.close)
        self.base = f'http://127.0.0.1:{listener.getsockname()[1]}'
        await self.start_server(self.app, listener)
        self.client = AsyncClient(base_url=self.base, trust_env=False, timeout=5)

    async def start_server(self, app, listener) -> None:
        """启动真实 ASGI HTTP 服务。:param app: 应用。:param listener: 监听套接字。:return: None。"""
        server = Server(Config(app, log_level='error', lifespan='off', ws='none'))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        self.servers.append((server, task))
        for _ in range(200):
            if server.started:
                return
            if task.done():
                await task
                self.fail('回环服务提前结束')
            await asyncio.sleep(0.01)
        self.fail('回环服务启动超时')

    async def asyncTearDown(self) -> None:
        """释放客户端及服务器，检查流式计数归零。:return: None。"""
        await self.client.aclose()
        for server, task in reversed(self.servers):
            server.should_exit = True
            await asyncio.wait_for(task, timeout=5)
        self.assertEqual({}, self.registry.active)
        self.assertEqual({}, self.gate.active)

    async def test_raw_compressed_response_and_input_survive_relay(self) -> None:
        """压缩响应、请求原字节和sender认证保持一致，中央秘密在转接处移除。:return: None。"""
        body = b'{"synthetic":"\x00\xff"}'
        async with self.client.stream('POST', self.path, content=body, headers=self.headers()) as response:
            actual = b''.join([chunk async for chunk in response.aiter_raw()])
            self.assertEqual(201, response.status_code)
            self.assertEqual(self.compressed, actual)
            self.assertEqual('gzip', response.headers['content-encoding'])
            self.assertNotIn('x-node-private', response.headers)
        path, headers, received = self.requests[0]
        self.assertEqual('send', path)
        self.assertEqual(body, received)
        self.assertEqual('Bearer ' + self.secret, headers['authorization'])
        self.assertNotIn('x-v3-relay-token', headers)
        self.assertNotIn('x-private-hop', headers)

    async def test_search_relay_requires_an_agy_binding_and_post(self) -> None:
        """用真实节点归属验证搜索按 AGY 账号和 HTTP 方法准入。@return 无。"""
        agy_environment = 'd' * 32
        agy_account = 7
        with closing(self.database()) as connection, connection:
            connection.execute('INSERT INTO account_environments(environment_id,name,fingerprint_json,generation) '
                "VALUES(?,'agy:7','{}',2)", (agy_environment,))
            connection.execute('INSERT INTO platform_api_environments(gateway_account_id,environment_id,platform) '
                "VALUES(?,?,'antigravity')", (agy_account, agy_environment))
            connection.execute('UPDATE agy_node_assignments SET node_id=? WHERE account_id=?',
                (self.node_id, agy_account))
        self.registry.register(replace(self.entry, account_id=agy_account, environment_id=agy_environment, agy=True))
        cc_path = self.path.replace('/internal/send', '/internal/agy/search')
        agy_path = cc_path.replace(self.entry.environment_id, agy_environment)
        body = b'{"query":"synthetic","previous_request_id":null}'

        cc = await self.client.post(cc_path, content=body, headers=self.headers())
        wrong_method = await self.client.get(agy_path, headers=self.headers())
        for rejected in (cc, wrong_method):
            self.assertEqual(404, rejected.status_code)
            self.assertEqual('before-send', rejected.headers['x-v3-transport-error'])
        self.assertEqual([], self.requests)

        response = await self.client.post(agy_path, content=body, headers=self.headers())
        self.assertEqual(201, response.status_code)
        self.assertEqual('节点原始响应'.encode(), response.content)
        path, headers, received = self.requests[0]
        self.assertEqual(1, len(self.requests))
        self.assertEqual('agy/search', path)
        self.assertEqual('Bearer ' + self.secret, headers['authorization'])
        self.assertEqual(body, received)

    async def test_status_relay_reuses_ssl_context_and_releases_each_stream(self) -> None:
        """同一路由连续转发时复用证书上下文，并按次释放原节点活动。:return: None。"""
        path = self.path.rsplit('/', 1)[0] + '/status'
        with patch('cluster_transport.create_ssl_context', wraps=create_ssl_context) as context:
            first = await self.client.get(path, headers=self.headers())
            second = await self.client.get(path, headers=self.headers())
            self.assertEqual([201, 201], [first.status_code, second.status_code])
            self.assertEqual(first.content, second.content)
            self.assertEqual(['status', 'status'], [request[0] for request in self.requests])
            self.assertEqual({}, self.registry.active)
            self.assertEqual({}, self.gate.active)
            context.assert_called_once_with()

    async def test_system_install_cancels_original_stream_and_rejects_late_dispatch(self) -> None:
        """安装只停止已授权节点的旧流，后续流在进入旧 sender 之前拒绝。@return 无。"""
        self.registry.register(replace(self.entry, release_id='ci-41-1'))
        route = self.path.replace('/internal/send', '/internal/tui-v2/send')
        headers = {**self.headers(), 'x-synthetic-mode': 'stream'}
        atomic_json(self.root / 'admission.json', {'schema_version': 1, 'deployment': 'synthetic',
            'phase': 'idle', 'operation_id': None, 'target_release': None, 'epoch': str(uuid.uuid4()),
            'revision': str(uuid.uuid4()), 'created_at': 'synthetic'})
        with patch.dict(os.environ, {'V3_RELEASE': 'ci-42-1', 'V3_ACCOUNT_RELEASE': 'ci-42-1',
                                    'V3_UPDATE_GATE_DIR': str(self.root)}):
            async with self.client.stream('POST', route, headers=headers, content=b'{}') as response:
                self.assertEqual(200, response.status_code)
                events = response.aiter_lines()
                self.assertEqual('data: synthetic', await anext(events))
                self.assertEqual(1, self.registry.account_streams(1))
                rollout = {
                    'schema_version': 1, 'deployment': 'synthetic', 'control_release': 'ci-42-1',
                    'account_release': 'ci-42-1', 'environments': {},
                    'tui_install_nodes': {str(self.node_id): {'node_key': self.entry.node_key,
                        'revision': 1, 'release': 'ci-41-1'}},
                }
                path = rollout_path(self.root, 'ci-42-1')
                atomic_json(path, rollout)
                blocked = await self.client.post(route, headers=self.headers(), content=b'{}')
                self.assertEqual(503, blocked.status_code)
                self.assertEqual('before-send', blocked.headers['x-v3-transport-error'])
                atomic_json(path, {**rollout, 'account_release': 'ci-41-1'})
                with patch.dict(os.environ, {'V3_ACCOUNT_RELEASE': 'ci-41-1'}):
                    reused = await self.client.post(route, headers=self.headers(), content=b'{}')
                    self.assertEqual(503, reused.status_code)
                    self.assertEqual('before-send', reused.headers['x-v3-transport-error'])
                atomic_json(path, rollout)
                self.assertEqual(1, len(self.requests))
                self.registry.cancel_install_inference(self.node_id + 1, 'ci-41-1')
                self.registry.cancel_install_inference(self.node_id, 'ci-40-1')
                self.assertEqual('', await anext(events))
                self.assertFalse(self.stream_closed.is_set())
                self.registry.cancel_install_inference(self.node_id, 'ci-41-1')
                self.registry.cancel_install_inference(self.node_id, 'ci-41-1')
                with self.assertRaises(RemoteProtocolError):
                    async for _ in events:
                        pass
            await asyncio.wait_for(self.stream_closed.wait(), timeout=5)
            self.assertEqual(0, self.registry.account_streams(1))

    async def test_tui_control_frames_are_reencoded_by_relay(self) -> None:
        """真实中继重建分块边界并保留数据。:return: None。"""
        for action in ('prepare', 'send', 'repair', 'cancel'):
            path = f'internal/tui-v2/{action}'
            route = self.path.replace('internal/send', path)
            request_headers = self.headers()
            if action == 'repair':
                request_headers['x-v3-tui-repair-attempt'] = str(uuid.uuid4())
            for payload in (b'', b'x'):
                response = await self.client.post(route, headers=request_headers, content=_chunked(payload))
                self.assertEqual(201, response.status_code)
                received_path, headers, received = self.requests[-1]
                self.assertEqual(f'tui-v2/{action}', received_path)
                self.assertEqual('chunked', headers.get('transfer-encoding'))
                self.assertEqual(payload, received)
                self.assertEqual('Bearer ' + self.secret, headers['authorization'])
                self.assertNotIn('x-v3-relay-token', headers)
                self.assertEqual(request_headers.get('x-v3-tui-repair-attempt'),
                                 headers.get('x-v3-tui-repair-attempt'))
            other_method = await self.client.get(route, headers=self.headers())
            self.assertEqual(404, other_method.status_code)
        self.assertEqual(8, len(self.requests))

    async def test_original_tui_relay_closes_when_source_is_fenced(self) -> None:
        """排空只保留同账号的 V2 路由；隔离源后不再转发。:return: None。"""
        operation = 'a' * 32
        with closing(self.database()) as connection, connection:
            connection.execute("UPDATE account_node_assignments SET phase='maintenance' WHERE account_id=1")
            target = connection.execute("SELECT id FROM cluster_nodes WHERE node_key='local'").fetchone()['id']
            connection.execute("INSERT INTO node_migrations VALUES(?,1,?,?,'requested',?,0,0)",
                (operation, self.node_id, target, json.dumps({'last_confirmed_phase': 'requested', 'source_revision': 1})))
        for action in ('prepare', 'send', 'repair', 'cancel'):
            route = self.path.replace('internal/send', f'internal/tui-v2/{action}')
            self.assertEqual(503, (await self.client.post(route, headers={'authorization': 'Bearer wrong'})).status_code)
            self.assertEqual(201, (await self.client.post(route, headers=self.headers())).status_code)
        status = self.path.replace('internal/send', 'internal/status')
        self.assertEqual(201, (await self.client.get(status, headers=self.headers())).status_code)
        self.assertEqual(503, (await self.client.post(self.path, headers=self.headers())).status_code)
        with closing(self.database()) as connection, connection:
            connection.execute("UPDATE node_migrations SET phase='source_fenced' WHERE operation_id=?", (operation,))
        self.assertEqual(503, (await self.client.get(status, headers=self.headers())).status_code)
        for action in ('prepare', 'send', 'repair', 'cancel'):
            route = self.path.replace('internal/send', f'internal/tui-v2/{action}')
            self.assertEqual(503, (await self.client.post(route, headers=self.headers())).status_code)
        self.assertEqual(5, len(self.requests))

    @unittest.skipUnless(os.environ.get('FLOWER_TUI_RELAY_TEST_SENDER') and shutil.which('socat'),
                         '需要通过 FLOWER_TUI_RELAY_TEST_SENDER 指定已构建的 sender，并安装 socat')
    async def test_tui_control_frames_reach_real_sender_through_relay(self) -> None:
        """经仓库中继和 Unix 套接字验证真实 sender 的空体边界。:return: None。"""
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            address = f'127.0.0.1:{listener.getsockname()[1]}'
        config = self.root / 'tui-sender.json'
        atomic_json(config, {'binding': {'account_id': 1, 'environment_id': 'e' * 32,
            'generation': 2, 'endpoint': f'http://{address}', 'secret': self.secret,
            'release_id': 'synthetic'}, 'proxy_url': '', 'allowed_origin': 'http://127.0.0.1'})

        async def stop(process):
            if process.returncode is None:
                process.terminate()
                await asyncio.wait_for(process.wait(), timeout=5)

        sender = await asyncio.create_subprocess_exec(os.environ['FLOWER_TUI_RELAY_TEST_SENDER'],
            env={'V3_SENDER_CONFIG': str(config), 'V3_SENDER_LISTEN': address, 'RUST_LOG': 'warn'})
        self.addAsyncCleanup(stop, sender)
        async with AsyncClient(trust_env=False, timeout=1) as client:
            for _ in range(100):
                if sender.returncode is not None:
                    self.fail(f'sender 启动退出 {sender.returncode}')
                try:
                    response = await client.get(f'http://{address}/internal/status', headers=self.headers())
                    self.assertEqual(200, response.status_code)
                    break
                except ConnectError:
                    await asyncio.sleep(0.02)
            else:
                self.fail('sender 启动超时')
        endpoint = self.root / 'tui-real-sender.sock'
        bridge = await asyncio.create_subprocess_exec('socat', f'UNIX-LISTEN:{endpoint},fork', f'TCP:{address}')
        self.addAsyncCleanup(stop, bridge)
        for _ in range(100):
            if endpoint.is_socket():
                break
            await asyncio.sleep(0.02)
        else:
            self.fail('Unix 转接套接字启动超时')
        self.registry.register(replace(self.entry, socket_path=endpoint))
        for action, bad_body in (('send', 'V2 发送只接收原预留信封'),
                                 ('repair', 'V2 签名修复只接收原预留信封'),
                                 ('cancel', 'V2 取消只接收原预留信封')):
            path = f'internal/tui-v2/{action}'
            route = self.path.replace('internal/send', path)
            for payload, expected in ((b'', 'V2 预留身份或正文不匹配'), (b'x', bad_body)):
                response = await self.client.post(route, headers=self.headers(), content=_chunked(payload))
                self.assertEqual(400, response.status_code)
                # 预留信封特意省略。错误类别区分已进入身份校验与正文入口拒绝。
                self.assertIn(expected, response.json()['error'])
        # 过期信封可幂等取消，整个用例无需挂载账号持久卷。
        expired = b64encode(json.dumps({'account_id': 1, 'environment_id': 'e' * 32, 'generation': 2,
            'principal_id': 1, 'session_id': 'synthetic', 'reservation_id': str(uuid.uuid4()),
            'deadline_unix_ms': 1, 'continuation_only': False}).encode()).decode()
        cancel = 'internal/tui-v2/cancel'
        response = await self.client.post(self.path.replace('internal/send', cancel),
            headers={**self.headers(), 'x-v3-tui-reservation': expired},
            content=_chunked(b''))
        self.assertEqual(204, response.status_code)

    async def test_stream_cancel_closes_sender_and_releases_activity(self) -> None:
        """客户端取消真实 SSE 后关闭上游，活动覆盖流生命周期。:return: None。"""
        headers = {**self.headers(), 'x-synthetic-mode': 'stream'}
        async with self.client.stream('POST', self.path, content=b'{}', headers=headers) as response:
            chunk = await anext(response.aiter_raw())
            self.assertIn(b'data: synthetic', chunk)
            self.assertEqual({self.node_id: 1}, self.registry.active)
        await asyncio.wait_for(self.stream_closed.wait(), timeout=3)
        for _ in range(100):
            if not self.registry.active:
                break
            await asyncio.sleep(0.01)
        self.assertEqual({}, self.registry.active)

    async def test_changed_assignment_and_authentication_stop_before_sender(self) -> None:
        """认证错误和人工归属版本变化在发送前拒绝。:return: None。"""
        response = await self.client.post(self.path, content=b'{}', headers={'authorization': 'Bearer wrong'})
        self.assertEqual(503, response.status_code)
        self.assertEqual('before-send', response.headers['x-v3-transport-error'])
        connection = self.database()
        try:
            with connection:
                connection.execute('UPDATE account_node_assignments SET revision=revision+1 WHERE account_id=1')
        finally:
            connection.close()
        response = await self.client.post(self.path, content=b'{}', headers=self.headers())
        self.assertEqual(503, response.status_code)
        self.assertEqual([], self.requests)

    async def test_database_admission_failure_releases_enabled_update_gate(self) -> None:
        """准入查询异常也释放实际平台活动，数据库故障保持发送前拒绝。:return: None。"""
        directory = self.root / 'update-gate'
        atomic_json(directory / 'admission.json', {'schema_version': 1, 'deployment': 'synthetic',
            'operation_id': None, 'epoch': str(uuid.uuid4()), 'phase': 'idle', 'target_release': None,
            'revision': str(uuid.uuid4()), 'created_at': time.time()})
        gate = DeploymentGate(directory, 'synthetic')
        with patch('cluster_transport.UPDATE_GATE', gate), patch.object(self.registry, 'acquire',
                side_effect=sqlite3.OperationalError('合成数据库占用')):
            response = await self.client.post(self.path, content=b'{}', headers=self.headers())
        self.assertEqual(503, response.status_code)
        self.assertEqual('before-send', response.headers['x-v3-transport-error'])
        self.assertEqual({}, gate.active)
        self.assertEqual([], self.requests)

    async def test_path_whitelist_blocks_other_deployment_and_operations(self) -> None:
        """错误部署、查询参数和非白名单操作不会到达sender。:return: None。"""
        for path in (self.path.replace('/v2/', '/v2/other-'), self.path + '?unexpected=1',
                self.path.replace('/internal/send', '/admin/shell')):
            response = await self.client.post(path, content=b'{}', headers=self.headers())
            self.assertEqual(404, response.status_code)
        self.assertEqual([], self.requests)

    async def test_unavailable_socket_is_conservative_and_never_retried(self) -> None:
        """通道中断返回需核对的提交状态，保持一次发送边界。:return: None。"""
        self.socket_path.unlink()
        response = await self.client.post(self.path, content=b'{}', headers=self.headers())
        self.assertEqual(502, response.status_code)
        self.assertEqual('submitted', response.headers['x-v3-transport-error'])
        self.assertEqual([], self.requests)

    @unittest.skipUnless(os.geteuid() == 0 and shutil.which('sshd'), 'SSH回环需要sshd和root')
    async def test_stream_bytes_cross_real_ssh_business_tunnel(self) -> None:
        """节点转发HTTP经独立真实SSH业务连接到达指定发送器。:return: None。"""
        fixture = ssh_fixture.ClusterSshTests(methodName='runTest')
        await asyncio.to_thread(fixture.setUp)
        self.addCleanup(fixture.doCleanups)
        path = await asyncio.to_thread(fixture.node._forward, 'e' * 32, str(self.socket_path))
        self.registry.register(NodeTransport(self.node_id, 'a' * 32, 1, 'e' * 32, 1, 2, path, self.secret))
        self.assertEqual({'e' * 32}, set(fixture.node.processes))
        response = await self.client.post(self.path, content=b'cross-ssh', headers=self.headers())
        self.assertEqual(201, response.status_code)
        self.assertEqual('节点原始响应', response.text)
        self.assertEqual(b'cross-ssh', self.requests[0][2])


class ClusterTransportRecoveryTests(_ClusterTransportFixture):
    """通过进程内 ASGI 注入隧道故障，保留真实的归属和活动门禁。"""

    async def asyncSetUp(self) -> None:
        """接入合成节点和已启用的更新门禁。:return: None。"""
        self.client = AsyncClient(transport=ASGITransport(app=self.app), base_url='http://orchestrator')
        self.addAsyncCleanup(self.client.aclose)
        self.node = Mock(spec=ssh_fixture.SshNode)
        self.node.tunnel_alive.return_value = True
        self.node.tunnel_pid.return_value = 123
        self.registry.connection = Mock(return_value=self.node)
        self.entry = replace(self.entry, gateway_account_id=17, release_id='synthetic')
        self.registry.register(self.entry)
        self.gate.directory = self.root
        atomic_json(self.root / 'admission.json', {'schema_version': 1, 'deployment': 'synthetic',
            'operation_id': None, 'epoch': str(uuid.uuid4()), 'phase': 'idle', 'target_release': None,
            'revision': str(uuid.uuid4()), 'created_at': time.time()})

    async def test_dead_tunnel_is_rebuilt_before_forwarding(self) -> None:
        """读绑定时识别死隧道并在第一次实际发送前重建。:return: None。"""
        self.node.tunnel_alive.return_value = False
        self.node.ensure_tunnel.return_value = self.socket_path
        entry = self.entry

        def connection(node_id: int):
            self.assertEqual(entry.node_id, node_id)
            self.assertFalse(self.store.lock.locked())
            return self.node

        self.registry.connection.side_effect = connection
        self.assertIsNone(self.registry.existing_cc(entry.node_key, entry.environment_id,
            entry.assignment_revision, entry.generation, entry.gateway_account_id))

        def respond(request):
            self.node.ensure_tunnel.assert_called_once_with(entry.environment_id)
            self.node.tunnel_pid.assert_called_once_with(entry.environment_id)
            self.assertEqual(b'original', request.content)
            return SenderResponse(201, stream=ByteStream(b'recovered'))

        sender = Mock(side_effect=respond)
        with patch('cluster_transport.AsyncHTTPTransport', return_value=MockTransport(sender)):
            response = await self.client.post(self.path, content=b'original', headers=self.headers())
        self.assertEqual(201, response.status_code)
        self.assertEqual(b'recovered', response.content)
        sender.assert_called_once()

    def test_existing_remote_transport_reuses_the_registered_tunnel_target(self) -> None:
        """已登记的 CC 绑定通过原隧道目标恢复并再次核对归属。:return: None。"""
        with closing(self.database()) as connection, connection:
            connection.execute("UPDATE account_environments SET state='ready' WHERE account_id=1")
        self.node.tunnel_alive.side_effect = [False, True]
        self.node.ensure_tunnel.return_value = self.socket_path
        with patch.object(ClusterService, 'connection', return_value=self.node):
            service = ClusterService(self.store, self.root, None, self.root)
            service.transports.register(self.entry)
            binding = service.existing_remote_transport({'id': 1, 'cc2api_account_id': 17},
                SimpleNamespace(deployment='synthetic', release_id='synthetic'))
        self.assertEqual(self.entry.environment_id, binding['environment_id'])
        self.assertEqual(self.entry.generation, binding['generation'])
        self.node.ensure_tunnel.assert_called_once_with(self.entry.environment_id)
        self.node.prepare_environment.assert_not_called()

    async def test_failed_tunnel_recovery_releases_admission_before_send(self) -> None:
        """隧道未恢复时用发送前错误结束请求并归还活动许可。:return: None。"""
        self.node.tunnel_alive.return_value = False
        self.node.ensure_tunnel.side_effect = [None, ValueError('合成重建失败'), OSError('合成文件错误')]
        with patch('cluster_transport.AsyncHTTPTransport') as transport:
            for _ in range(3):
                response = await self.client.post(self.path, content=b'original', headers=self.headers())
                self.assertEqual(502, response.status_code)
                self.assertEqual('before-send', response.headers['x-v3-transport-error'])
                self.assertEqual(0, self.registry.account_streams(1))
                self.assertEqual({}, self.gate.active)
        transport.assert_not_called()

    async def test_connect_error_invalidates_attempted_pid_without_retry(self) -> None:
        """发送失败保留已提交语义，下一次请求按原目标恢复。:return: None。"""
        def mark_dead(name: str, *, pid: int | None = None) -> None:
            self.node.tunnel_alive.return_value = False

        self.node.invalidate_tunnel.side_effect = mark_dead
        self.node.ensure_tunnel.return_value = self.socket_path
        sender = Mock(side_effect=[ConnectError('合成连接失败'), SenderResponse(201, stream=ByteStream(b'recovered'))])
        with patch('cluster_transport.AsyncHTTPTransport', return_value=MockTransport(sender)):
            failed = await self.client.post(self.path, content=b'original', headers=self.headers())
            self.assertEqual(502, failed.status_code)
            self.assertEqual('submitted', failed.headers['x-v3-transport-error'])
            sender.assert_called_once()
            self.node.invalidate_tunnel.assert_called_once_with(self.entry.environment_id, pid=123)
            self.node.ensure_tunnel.assert_not_called()
            recovered = await self.client.post(self.path, content=b'next', headers=self.headers())
        self.assertEqual(201, recovered.status_code)
        self.assertEqual(b'recovered', recovered.content)
        self.assertEqual(2, sender.call_count)
        self.node.ensure_tunnel.assert_called_once_with(self.entry.environment_id)

    async def test_response_stream_disconnect_finishes_and_releases_admission(self) -> None:
        """响应发送一帧后中断时记录脱敏告警并正常结束 ASGI 流。:return: None。"""
        registry, gate, secret = self.registry, self.gate, self.secret
        active = []

        class InterruptedStream(AsyncByteStream):
            """在第一帧之后模拟上游断连。"""

            async def __aiter__(self):
                """先交付首帧，再报告协议中断。:return: 响应字节流。"""
                yield b'data: synthetic\n\n'
                active.append((registry.account_streams(1), len(gate.active)))
                raise RemoteProtocolError(secret)

        upstream = SenderResponse(200, stream=InterruptedStream())
        with patch('cluster_transport.AsyncHTTPTransport', return_value=MockTransport(lambda _: upstream)), \
                self.assertLogs('cluster_transport', level='WARNING') as logs:
            response = await self.client.post(self.path, content=b'original', headers=self.headers())
        self.assertEqual(200, response.status_code)
        self.assertEqual(b'data: synthetic\n\n', response.content)
        self.assertEqual([(1, 1)], active)
        self.assertEqual([f'节点传输响应流中断 node_key={self.entry.node_key} '
            f'environment_id={self.entry.environment_id} path=internal/send error_type=RemoteProtocolError'],
            [record.getMessage() for record in logs.records])
        self.node.invalidate_tunnel.assert_called_once_with(self.entry.environment_id)
        self.assertTrue(upstream.is_closed)
        self.assertEqual(0, self.registry.account_streams(1))
        self.assertEqual({}, self.gate.active)

    async def test_update_gate_draining_allows_cancel_endpoints_and_blocks_inference(self) -> None:
        """更新门禁进入排空/阻断期时放行取消端点透传，同时严格拒绝正常生成与流式准入。:return: None。"""
        agy_eid = 'f' * 32
        with closing(self.database()) as connection, connection:
            connection.execute(
                "INSERT INTO account_environments(environment_id,name,account_id,fingerprint_json,generation,state) "
                "VALUES(?,'agy:17',NULL,'{}',2,'ready')", (agy_eid,))
            connection.execute(
                "INSERT INTO platform_api_environments(gateway_account_id,environment_id,platform) "
                "VALUES(17,?,'antigravity')", (agy_eid,))
            connection.execute(
                "UPDATE agy_node_assignments SET node_id=?,revision=1,phase='ready' WHERE account_id=17",
                (self.node_id,))
        agy_entry = NodeTransport(self.node_id, 'a' * 32, 17, agy_eid, 1, 2,
            self.socket_path, self.secret, agy=True, gateway_account_id=17, release_id='synthetic')
        self.registry.register(agy_entry)
        agy_base = self.path.replace('/' + 'e' * 32 + '/1/internal/send', '/' + agy_eid + '/1')
        cc_base = self.path.removesuffix('/internal/send')

        # 将真实部署门禁切入 blocked（排空期），reserve() 对所有新作业抛 RuntimeError。
        atomic_json(self.root / 'admission.json', {'schema_version': 1, 'deployment': 'synthetic',
            'operation_id': str(uuid.uuid4()), 'epoch': str(uuid.uuid4()), 'phase': 'blocked',
            'target_release': 'ci-next-1', 'revision': str(uuid.uuid4()), 'created_at': time.time()})

        seen = []
        sender = Mock(side_effect=lambda req: seen.append((req.method, req.url.path))
            or SenderResponse(204, stream=ByteStream(b'')))
        with patch('cluster_transport.AsyncHTTPTransport', return_value=MockTransport(sender)):
            # 1. AGY / TUI-v2 / native-prepare 取消端点均放行透传
            for url in (
                f'{agy_base}/internal/agy/cancel',
                f'{cc_base}/internal/tui-v2/cancel',
                f'{cc_base}/internal/native/prepare/cancel',
            ):
                response = await self.client.post(url, content=b'{}', headers=self.headers())
                self.assertEqual(204, response.status_code, url)
            self.assertEqual([
                ('POST', '/internal/agy/cancel'),
                ('POST', '/internal/tui-v2/cancel'),
                ('POST', '/internal/native/prepare/cancel'),
            ], seen)

            # 2. 正常生成、流式与状态端点仍严格拦截返回 503
            for method, url in (
                ('POST', f'{agy_base}/internal/agy/generate'),
                ('POST', f'{agy_base}/internal/agy/search'),
                ('POST', f'{agy_base}/internal/agy/tools'),
                ('POST', f'{agy_base}/internal/agy/prepare'),
                ('POST', f'{cc_base}/internal/send'),
                ('POST', f'{cc_base}/internal/tui-v2/send'),
                ('POST', f'{cc_base}/internal/tui-v2/prepare'),
                ('POST', f'{cc_base}/internal/native/messages'),
                ('GET', f'{cc_base}/internal/status'),
            ):
                response = await self.client.request(method, url, content=b'{}' if method == 'POST' else None,
                    headers=self.headers())
                self.assertEqual(503, response.status_code, url)
                self.assertEqual('before-send', response.headers['x-v3-transport-error'])

            # 3. 取消端点在排空期仍严格保留认证、方法与域隔离校验
            bad_auth = await self.client.post(f'{agy_base}/internal/agy/cancel', content=b'{}',
                headers={'authorization': 'Bearer wrong'})
            self.assertEqual(503, bad_auth.status_code)
            wrong_domain = await self.client.post(f'{cc_base}/internal/agy/cancel', content=b'{}',
                headers=self.headers())
            self.assertEqual(404, wrong_domain.status_code)
            wrong_method = await self.client.get(f'{agy_base}/internal/agy/cancel', headers=self.headers())
            self.assertEqual(404, wrong_method.status_code)

        self.assertEqual(3, len(seen))
        self.assertEqual({}, self.registry.active)
        self.assertEqual({}, self.registry.account_active)
        self.assertEqual({}, self.gate.active)

    async def test_bluegreen_slot_drain_allows_node_stream_relay_while_standby_blocks(self) -> None:
        """蓝绿槽位排空期（phase=idle）继续放行数据面远端中继且不抬升 control_active；standby 阶段严格拦截。:return: None。"""
        agy_eid = 'f' * 32
        with closing(self.database()) as connection, connection:
            connection.execute(
                "INSERT INTO account_environments(environment_id,name,account_id,fingerprint_json,generation,state) "
                "VALUES(?,'agy:17',NULL,'{}',2,'ready')", (agy_eid,))
            connection.execute(
                "INSERT INTO platform_api_environments(gateway_account_id,environment_id,platform) "
                "VALUES(17,?,'antigravity')", (agy_eid,))
            connection.execute(
                "UPDATE agy_node_assignments SET node_id=?,revision=1,phase='ready' WHERE account_id=17",
                (self.node_id,))
        agy_entry = NodeTransport(self.node_id, 'a' * 32, 17, agy_eid, 1, 2,
            self.socket_path, self.secret, agy=True, gateway_account_id=17, release_id='synthetic')
        self.registry.register(agy_entry)
        agy_base = self.path.replace('/' + 'e' * 32 + '/1/internal/send', '/' + agy_eid + '/1')
        cc_base = self.path.removesuffix('/internal/send')

        # 1. 蓝绿切前静止/排空态（admission.json 仍为 idle，仅本槽进入 slot-drain）：数据面中继应全部 200 放行且 control_active=0。
        self.gate.enter_slot_drain(drain_hold_ms=15000, persistent=False)
        observed_control_active: list[int] = []

        def handle_sender(req):
            observed_control_active.append(self.gate.state()['control_active'])
            return SenderResponse(200, stream=ByteStream(b'ok'))

        with patch('cluster_transport.AsyncHTTPTransport', return_value=MockTransport(handle_sender)):
            for method, url in (
                ('POST', f'{agy_base}/internal/agy/tools'),
                ('POST', f'{agy_base}/internal/agy/generate'),
                ('POST', f'{cc_base}/internal/send'),
                ('GET', f'{cc_base}/internal/status'),
            ):
                response = await self.client.request(
                    method, url, content=b'{}' if method == 'POST' else None, headers=self.headers(),
                )
                self.assertEqual(200, response.status_code, url)
                self.assertEqual(b'ok', response.content, url)
        self.assertEqual([0, 0, 0, 0], observed_control_active)

        # 2. standby 阶段必须严格拒绝一切非取消中继端点。
        self.gate.set_slot_stage('standby')
        try:
            with patch('cluster_transport.AsyncHTTPTransport', return_value=MockTransport(handle_sender)):
                for method, url in (
                    ('POST', f'{agy_base}/internal/agy/tools'),
                    ('POST', f'{agy_base}/internal/agy/generate'),
                    ('POST', f'{cc_base}/internal/send'),
                ):
                    response = await self.client.request(
                        method, url, content=b'{}', headers=self.headers(),
                    )
                    self.assertEqual(503, response.status_code, url)
                    self.assertEqual('before-send', response.headers['x-v3-transport-error'])
        finally:
            self.gate.set_slot_stage('active')
            self.gate.resume_slot()

        self.assertEqual({}, self.registry.active)
        self.assertEqual({}, self.registry.account_active)
        self.assertEqual({}, self.gate.active)

    async def test_read_timeout_invalidates_attempted_pid_while_remote_protocol_error_preserves_live_tunnel(self) -> None:
        """短控制端点 ReadTimeout 按本次隧道 pid 失效并重建；单流 RemoteProtocolError 仅传 pid=None 不误杀并发活隧道。:return: None。"""
        status_path = self.path.replace('/internal/send', '/internal/status')
        for error, method, url, expected_pid in (
            (ReadTimeout('合成读超时'), 'GET', status_path, 123),
            (RemoteProtocolError('合成远端单连接复位'), 'POST', self.path, None),
        ):
            with self.subTest(error_type=type(error).__name__):
                self.node.reset_mock()
                self.node.tunnel_alive.return_value = True
                self.node.tunnel_pid.return_value = 123
                self.node.ensure_tunnel.return_value = self.socket_path

                def mark_dead(name: str, *, pid: int | None = None) -> None:
                    if pid == 123:
                        self.node.tunnel_alive.return_value = False

                self.node.invalidate_tunnel.side_effect = mark_dead
                sender = Mock(side_effect=[error, SenderResponse(201, stream=ByteStream(b'recovered'))])
                with patch('cluster_transport.AsyncHTTPTransport', return_value=MockTransport(sender)):
                    failed = await self.client.request(method, url, content=b'original' if method == 'POST' else None,
                        headers=self.headers())
                    self.assertEqual(502, failed.status_code)
                    self.assertEqual('submitted', failed.headers['x-v3-transport-error'])
                    sender.assert_called_once()
                    self.node.invalidate_tunnel.assert_called_once_with(self.entry.environment_id, pid=expected_pid)
                    self.node.ensure_tunnel.assert_not_called()
                    recovered = await self.client.request(method, url, content=b'next' if method == 'POST' else None,
                        headers=self.headers())
                self.assertEqual(201, recovered.status_code)
                self.assertEqual(b'recovered', recovered.content)
                self.assertEqual(2, sender.call_count)
                if expected_pid is not None:
                    self.node.ensure_tunnel.assert_called_once_with(self.entry.environment_id)
                else:
                    self.node.ensure_tunnel.assert_not_called()
                self.assertEqual(0, self.registry.account_streams(1))
                self.assertEqual({}, self.gate.active)

    async def test_response_body_read_timeout_invalidates_attempted_pid(self) -> None:
        """控制端点读取响应体时遇 ReadTimeout 按当前隧道 pid 失效僵死隧道并释放活动计数。:return: None。"""
        status_path = self.path.replace('/internal/send', '/internal/status')

        class StalledStream(AsyncByteStream):
            """首帧之后模拟黑洞读超时。"""

            async def __aiter__(self):
                """输出首帧后抛出 ReadTimeout。:return: 响应字节流。"""
                yield b'{"ok":'
                raise ReadTimeout('合成响应体超时')

        upstream = SenderResponse(200, stream=StalledStream())
        with patch('cluster_transport.AsyncHTTPTransport', return_value=MockTransport(lambda _: upstream)), \
                self.assertLogs('cluster_transport', level='WARNING') as logs:
            response = await self.client.get(status_path, headers=self.headers())
        self.assertEqual(200, response.status_code)
        self.assertEqual(b'{"ok":', response.content)
        self.assertIn('error_type=ReadTimeout', logs.records[0].getMessage())
        self.node.invalidate_tunnel.assert_called_once_with(self.entry.environment_id, pid=123)
        self.assertTrue(upstream.is_closed)
        self.assertEqual(0, self.registry.account_streams(1))
        self.assertEqual({}, self.gate.active)

    async def test_control_endpoints_bound_read_timeout_and_streaming_keeps_none(self) -> None:
        """短控制端点施加 15s 有界读超时，长流式生成与长准备端点严格保持 read=None。:return: None。"""
        agy_eid = 'f' * 32
        with closing(self.database()) as connection, connection:
            connection.execute(
                "INSERT INTO account_environments(environment_id,name,account_id,fingerprint_json,generation,state) "
                "VALUES(?,'agy:17',NULL,'{}',2,'ready')", (agy_eid,))
            connection.execute(
                "INSERT INTO platform_api_environments(gateway_account_id,environment_id,platform) "
                "VALUES(17,?,'antigravity')", (agy_eid,))
            connection.execute(
                "UPDATE agy_node_assignments SET node_id=?,revision=1,phase='ready' WHERE account_id=17",
                (self.node_id,))
        self.registry.register(NodeTransport(self.node_id, 'a' * 32, 17, agy_eid, 1, 2,
            self.socket_path, self.secret, agy=True, gateway_account_id=17, release_id='synthetic'))
        cc_base = self.path.removesuffix('/internal/send')
        agy_base = self.path.replace('/' + 'e' * 32 + '/1/internal/send', '/' + agy_eid + '/1')

        observed: list[tuple[str, float | None]] = []
        real_async_client = AsyncClient

        def record_client(*args, **kwargs):
            observed.append((kwargs['timeout'].connect, kwargs['timeout'].read))
            return real_async_client(*args, **kwargs)

        sender = Mock(side_effect=lambda _: SenderResponse(200, stream=ByteStream(b'ok')))
        with patch('cluster_transport.AsyncHTTPTransport', return_value=MockTransport(sender)), \
                patch('cluster_transport.AsyncClient', side_effect=record_client):
            control_cases = (
                ('GET', f'{cc_base}/internal/status'),
                ('GET', f'{cc_base}/internal/native/status'),
                ('POST', f'{cc_base}/internal/native/readiness'),
                ('POST', f'{cc_base}/internal/native/idle-policy'),
                ('POST', f'{cc_base}/internal/native/prepare/cancel'),
                ('POST', f'{cc_base}/internal/tui-v2/cancel'),
                ('GET', f'{agy_base}/internal/status'),
                ('POST', f'{agy_base}/internal/agy/cancel'),
            )
            for method, url in control_cases:
                observed.clear()
                response = await self.client.request(method, url, content=b'{}' if method == 'POST' else None,
                    headers=self.headers())
                self.assertEqual(200, response.status_code, url)
                self.assertEqual([(8, 15)], observed, url)

            unbounded_cases = (
                ('POST', f'{cc_base}/internal/send'),
                ('POST', f'{cc_base}/internal/native/messages'),
                ('POST', f'{cc_base}/internal/native/prepare'),
                ('POST', f'{cc_base}/internal/native/prepare-switch'),
                ('POST', f'{cc_base}/internal/tui-v2/prepare'),
                ('POST', f'{cc_base}/internal/tui-v2/send'),
                ('POST', f'{cc_base}/internal/tui-v2/repair'),
                ('POST', f'{agy_base}/internal/agy/prepare'),
                ('POST', f'{agy_base}/internal/agy/generate'),
                ('POST', f'{agy_base}/internal/agy/search'),
                ('POST', f'{agy_base}/internal/agy/tools'),
                ('POST', f'{agy_base}/internal/agy/warm'),
            )
            for method, url in unbounded_cases:
                observed.clear()
                response = await self.client.request(method, url, content=b'{}', headers=self.headers())
                self.assertEqual(200, response.status_code, url)
                self.assertEqual([(8, None)], observed, url)
        self.assertEqual({}, self.registry.active)
        self.assertEqual({}, self.gate.active)

    async def test_send_request_error_logs_sanitized_warning_and_returns_502(self) -> None:
        """发送阶段抛出 RequestError 时输出脱敏结构化告警日志并维持 502 与已提交头部。:return: None。"""
        tui_send_path = self.path.replace('/internal/send', '/internal/tui-v2/send')
        status_path = self.path.replace('/internal/send', '/internal/status')
        for error, method, url, expected_path, expected_pid in (
            # RemoteProtocolError 与 WriteTimeout 均不按 pid 强杀仍在存活的共享 SSH 隧道（传 pid=None 仅清理已退出进程），避免连坐并发活流。
            (RemoteProtocolError(self.secret), 'POST', tui_send_path, 'internal/tui-v2/send', None),
            (ReadTimeout(self.secret), 'GET', status_path, 'internal/status', 123),
            (WriteTimeout(self.secret), 'POST', tui_send_path, 'internal/tui-v2/send', None),
        ):
            error_type = type(error).__name__
            with self.subTest(error_type=error_type):
                self.node.reset_mock()
                self.node.tunnel_alive.return_value = True
                self.node.tunnel_pid.return_value = 123
                sender = Mock(side_effect=error)
                with patch('cluster_transport.AsyncHTTPTransport', return_value=MockTransport(sender)), \
                        self.assertLogs('cluster_transport', level='WARNING') as logs:
                    response = await self.client.request(method, url,
                        content=b'{"secret_payload":"sensitive"}' if method == 'POST' else None,
                        headers=self.headers())
                self.assertEqual(502, response.status_code)
                self.assertEqual('submitted', response.headers['x-v3-transport-error'])
                self.assertEqual('节点传输中断，提交结果需要核对', response.json()['detail'])
                self.assertEqual([
                    f'节点传输发送中断 node_key={self.entry.node_key} '
                    f'environment_id={self.entry.environment_id} path={expected_path} '
                    f'error_type={error_type} tunnel_pid=123'
                ], [record.getMessage() for record in logs.records])
                self.assertNotIn(self.secret, logs.records[0].getMessage())
                self.assertNotIn('sensitive', logs.records[0].getMessage())
                self.assertNotIn('central-private-token', logs.records[0].getMessage())
                self.node.invalidate_tunnel.assert_called_once_with(self.entry.environment_id, pid=expected_pid)
                self.assertEqual(0, self.registry.account_streams(1))
                self.assertEqual({}, self.gate.active)

    async def test_client_disconnect_during_request_stream_returns_499_without_invalidating_tunnel(self) -> None:
        """发送器消费请求体流期间调用方断开时返回 499、释放资源且不失效隧道。:return: None。"""
        received: list[bytes] = []
        sent_messages: list[dict] = []
        # 阻塞断连监听协程，确保由 sending.result() 抛出 ClientDisconnect 命中显式捕获分支。
        hold_watcher = asyncio.Event()
        calls = 0

        async def receive() -> dict:
            nonlocal calls
            calls += 1
            if calls == 1:
                return {'type': 'http.request', 'body': b'partial', 'more_body': True}
            if calls == 2:
                return {'type': 'http.disconnect'}
            await hold_watcher.wait()
            return {'type': 'http.disconnect'}

        async def send(message: dict) -> None:
            sent_messages.append(message)

        class StreamingTransport(AsyncBaseTransport):
            """逐块消费转发请求体，复现 UDS 传输流中途收到 ClientDisconnect 的路径。"""

            async def handle_async_request(self, request) -> SenderResponse:
                """按块迭代请求体流以触发 Starlette 的 ClientDisconnect。:param request: 转发请求。:return: 响应。"""
                async for chunk in request.stream:
                    received.append(chunk)
                return SenderResponse(200, stream=ByteStream(b'unexpected'))

        scope = {
            'type': 'http',
            'asgi': {'version': '3.0'},
            'http_version': '1.1',
            'method': 'POST',
            'scheme': 'http',
            'path': self.path,
            'raw_path': self.path.encode(),
            'query_string': b'',
            'headers': [(key.encode(), value.encode()) for key, value in self.headers().items()],
            'client': ('127.0.0.1', 12345),
            'server': ('orchestrator', 80),
        }
        try:
            with patch('cluster_transport.AsyncHTTPTransport', return_value=StreamingTransport()):
                await self.app(scope, receive, send)
        finally:
            hold_watcher.set()

        start = next(message for message in sent_messages if message['type'] == 'http.response.start')
        body = b''.join(message.get('body', b'') for message in sent_messages if message['type'] == 'http.response.body')
        self.assertEqual([b'partial'], received)
        self.assertEqual(499, start['status'])
        self.assertEqual('调用方已断开', json.loads(body)['detail'])
        self.node.invalidate_tunnel.assert_not_called()
        self.assertEqual(0, self.registry.account_streams(1))
        self.assertEqual({}, self.registry.active)
        self.assertEqual({}, self.gate.active)